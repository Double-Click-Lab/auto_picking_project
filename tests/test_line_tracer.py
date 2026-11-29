import asyncio
from contextlib import asynccontextmanager, suppress
import sqlite3
import time
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest

from app.main import create_app
from tools.test_client import Client
from tools.picking_diagnose import collect


APP_HEADERS = {'X-API-Key': 'tracer-admin-test'}
DEVICE_HEADERS = {'X-Device-Key': 'tracer-device-test'}
NEXT = '/devices/tracer/commands/next'


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv('API_KEY', APP_HEADERS['X-API-Key'])
    monkeypatch.setenv('DEVICE_KEY', DEVICE_HEADERS['X-Device-Key'])
    monkeypatch.setenv('USE_LINE_TRACER', 'true')
    monkeypatch.setenv('CLEAR_ORDERS_ON_START', 'false')
    monkeypatch.setenv('REQUIRE_BOX_CONFIRMATION', 'true')
    monkeypatch.setenv('DEVICE_TRANSPORT', 'http')
    return tmp_path / 'tracer.sqlite3'


@asynccontextmanager
async def client_for(app):
    async with app.router.lifespan_context(app):
        # A LAN client, not loopback: no IP-based exception to device auth.
        transport = httpx.ASGITransport(app=app, client=('172.20.10.99', 12345))
        async with httpx.AsyncClient(transport=transport, base_url='http://test',
                                     headers=APP_HEADERS) as client:
            yield client


async def submit(client, start=True, quantity=1):
    response = await client.post('/orders/app-inventor', json={
        'request_id': str(uuid4()),
        'orders': [['tracer-customer', {'A': quantity}, {'B': 0}, {'C': 0}, {'D': 0}]],
    })
    assert response.status_code == 202, response.text
    order = response.json()['orders'][0]
    assert order['status'] == 'waiting'
    if start:
        response = await client.post(f'/orders/{order["order_id"]}/start')
        assert response.status_code == 200, response.text
    return order['order_id']


async def wait_for(client, order_id, status):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        order = (await client.get(f'/orders/{order_id}')).json()
        if order['status'] == status:
            return order
        await asyncio.sleep(.01)
    raise AssertionError(order)


async def tracer_command(client, path=NEXT):
    response = await client.get(path, headers=DEVICE_HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


async def report(client, command, success=True, message='returned', device='tracer'):
    return await client.post(f'/devices/{device}/commands/{command["command_id"]}/complete',
                             headers=DEVICE_HEADERS, json={'success': success, 'message': message})


@pytest.mark.parametrize('required,expected', [(True, 'waiting_box'), (False, 'completed')])
def test_disabled_retains_legacy_box_confirmation(server, monkeypatch, required, expected):
    monkeypatch.setenv('USE_LINE_TRACER', 'false')
    monkeypatch.setenv('REQUIRE_BOX_CONFIRMATION', str(required).lower())

    async def check():
        async with client_for(create_app(server, True)) as client:
            order = await wait_for(client, await submit(client), expected)
            assert order['tracer_commands'] == []
            assert [c['device'] for c in order['commands']] == ['motor', 'camera', 'robot']
            assert await tracer_command(client) == {'command_id': None}
            assert (await client.get('/health')).json()['use_line_tracer'] is False
    asyncio.run(check())


@pytest.mark.parametrize('require_box', ['true', 'false'])
def test_enabled_single_command_and_flat_poll_contract(server, monkeypatch, require_box):
    monkeypatch.setenv('REQUIRE_BOX_CONFIRMATION', require_box)

    async def check():
        async with client_for(create_app(server, True)) as client:
            assert await tracer_command(client) == {'command_id': None}
            oid = await submit(client, quantity=2)
            order = await wait_for(client, oid, 'box_moving')
            assert order['status_text'] == order['progress']['status_text'] == '라인트레이서 운반 중'
            assert not order['box_replacement_required']
            assert [c['device'] for c in order['commands']] == ['motor', 'camera', 'robot', 'robot']
            command = await tracer_command(client)
            assert set(command) == {'command_id', 'order_id', 'action', 'issued_at', 'expires_at'}
            assert command['order_id'] == oid and command['action'] == 'deliver_box'
            assert command['expires_at'] - command['issued_at'] == 600
            for _ in range(3):
                assert await tracer_command(client) == command
            await asyncio.sleep(.25)
            assert len((await client.get(f'/orders/{oid}')).json()['tracer_commands']) == 1
            assert (await client.post(f'/orders/{oid}/box-ready')).status_code == 409
            assert (await client.post(f'/orders/{oid}/start')).status_code == 409
            listed = (await client.get('/orders?limit=100')).json()['orders']
            assert listed[0]['order_id'] == oid and listed[0]['status'] == 'box_moving'
            monitor = (await client.get('/monitor/events')).json()
            assert monitor['orders'][0]['status'] == 'box_moving'
            assert len([e for e in monitor['events'] if e['kind'] == 'tracer_delivered']) == 1
    asyncio.run(check())


def test_success_idempotent_shared_completion_and_no_automatic_next_start(server):
    async def check():
        async with client_for(create_app(server, True)) as client:
            oid = await submit(client)
            next_order = await submit(client, start=False)
            await wait_for(client, oid, 'box_moving')
            command = await tracer_command(client)
            assert (await report(client, command)).json() == {'ack': True}
            completed = await wait_for(client, oid, 'completed')
            assert completed['box_ready_at'] is not None
            response = await report(client, command)
            assert response.status_code == 200 and response.json() == {'ack': True}
            assert (await client.get(f'/orders/{oid}')).json()['box_ready_at'] == completed['box_ready_at']
            assert (await report(client, command, False, 'conflict')).status_code == 409
            assert await tracer_command(client) == {'command_id': None}
            events = (await client.get('/monitor/events')).json()['events']
            assert len([e for e in events if e['kind'] == 'box_ready']) == 1
            await asyncio.sleep(.25)
            assert (await client.get(f'/orders/{next_order}')).json()['status'] == 'waiting'
            assert (await client.post(f'/orders/{next_order}/start')).status_code == 200
    asyncio.run(check())


def test_failure_falls_back_without_fault_and_manual_recovery_is_idempotent(server):
    async def check():
        async with client_for(create_app(server, True)) as client:
            oid = await submit(client)
            await wait_for(client, oid, 'box_moving')
            command = await tracer_command(client)
            response = await report(client, command, False, 'line lost')
            assert response.status_code == 200 and response.json() == {'ack': True}
            assert (await report(client, command, False, 'line lost')).json() == {'ack': True}
            order = await wait_for(client, oid, 'waiting_box')
            assert order['error'] == 'line lost'
            assert order['box_replacement_required']
            assert order['tracer_commands'][0]['result'] == {'success': False, 'message': 'line lost'}
            assert (await client.get('/health')).json()['fault'] is None
            for _ in range(2):
                response = await client.post(f'/orders/{oid}/box-ready')
                assert response.status_code == 200 and response.json()['status'] == 'completed'
    asyncio.run(check())


def test_timeout_worker_and_late_success_never_change_manual_completion(server, monkeypatch):
    monkeypatch.setenv('TRACER_TIMEOUT_SECONDS', '.15')

    async def check():
        async with client_for(create_app(server, True)) as client:
            oid = await submit(client)
            await wait_for(client, oid, 'box_moving')
            command = await tracer_command(client)
            order = await wait_for(client, oid, 'waiting_box')
            assert order['error'] == 'line tracer timeout'
            assert order['tracer_commands'][0]['status'] == 'expired'
            assert (await client.get('/health')).json()['fault'] is None
            assert await tracer_command(client) == {'command_id': None}
            for _ in range(2):
                response = await report(client, command)
                assert response.status_code == 200 and response.json() == {'ack': True, 'late': True}
                assert (await client.get(f'/orders/{oid}')).json()['status'] == 'waiting_box'
            # All expired-command reports are ACKed, even if a later report
            # differs; preserve both as evidence without changing the order.
            assert (await report(client, command, False, 'deadline stop')).json() == {'ack': True, 'late': True}
            overdue = (await client.get(f'/orders/{oid}')).json()['tracer_commands'][0]
            assert len(overdue['late_reports']) == 2
            assert (await client.post(f'/orders/{oid}/box-ready')).status_code == 200
            completed = (await client.get(f'/orders/{oid}')).json()
            assert (await report(client, command)).json() == {'ack': True, 'late': True}
            after = (await client.get(f'/orders/{oid}')).json()
            assert after['status'] == 'completed' and after['box_ready_at'] == completed['box_ready_at']
            assert after['tracer_commands'][0]['late_result'] == {'success': True, 'message': 'returned'}
    asyncio.run(check())


@pytest.mark.parametrize('operation', ['poll', 'report'])
def test_http_expiry_does_not_depend_on_worker(server, operation):
    async def check():
        app = create_app(server, True)
        async with client_for(app) as client:
            oid = await submit(client)
            await wait_for(client, oid, 'box_moving')
            command = await tracer_command(client)
            app.state.worker.cancel()
            with suppress(asyncio.CancelledError):
                await app.state.worker
            with sqlite3.connect(server) as db:
                db.execute('UPDATE tracer_commands SET expires_at=?', (time.time() - 1,))
            if operation == 'poll':
                assert await tracer_command(client) == {'command_id': None}
            else:
                assert (await report(client, command)).json() == {'ack': True, 'late': True}
            order = (await client.get(f'/orders/{oid}')).json()
            assert order['status'] == 'waiting_box' and order['error'] == 'line tracer timeout'
            assert (await client.get('/health')).json()['fault'] is None
    asyncio.run(check())


def test_box_moving_blocks_start_configuration_and_reset(server):
    async def check():
        async with client_for(create_app(server, True)) as client:
            oid = await submit(client)
            other = await submit(client, start=False)
            await wait_for(client, oid, 'box_moving')
            assert (await client.get('/health')).json()['tracer_online'] is False
            assert (await client.post(f'/orders/{other}/start')).status_code == 409
            config = (await client.get('/configuration')).json()
            assert (await client.put('/configuration', json=config)).status_code == 409
            assert (await client.post('/system/reset')).status_code == 409
            saved = collect(server, server.parent / 'absent-relay.sqlite3')['server']
            assert saved['active'] == [{'id': oid, 'status': 'box_moving'}]
            assert saved['tracer_pending'] == 1
    asyncio.run(check())


@pytest.mark.parametrize('headers', [{}, {'X-Device-Key': 'wrong'}, APP_HEADERS,
                                      {'X-Device-Key': APP_HEADERS['X-API-Key']}])
def test_device_key_required_for_both_endpoints(server, headers):
    async def check():
        async with client_for(create_app(server, True)) as client:
            assert (await client.get(NEXT, headers=headers)).status_code == 401
            response = await client.post('/devices/tracer/commands/missing/complete',
                                         headers=headers, json={'success': True, 'message': 'returned'})
            assert response.status_code == 401
            assert (await client.get('/health')).json()['tracer_last_seen'] is None
    asyncio.run(check())


def test_last_seen_online_stale_and_missing_command(server):
    async def check():
        async with client_for(create_app(server, True)) as client:
            health = (await client.get('/health')).json()
            assert health['use_line_tracer'] is True
            assert health['tracer_last_seen'] is None and health['tracer_online'] is False
            assert await tracer_command(client) == {'command_id': None}
            health = (await client.get('/health')).json()
            assert isinstance(health['tracer_last_seen'], float) and health['tracer_online'] is True
            with sqlite3.connect(server) as db:
                db.execute('UPDATE tracer_devices SET last_seen=?', (time.time() - 6,))
            assert (await client.get('/health')).json()['tracer_online'] is False
            assert (await report(client, {'command_id': 'missing'})).status_code == 404
    asyncio.run(check())


def test_restart_keeps_original_command_and_expiry(server):
    async def check():
        async with client_for(create_app(server, True)) as client:
            oid = await submit(client)
            await wait_for(client, oid, 'box_moving')
            command = await tracer_command(client)
        async with client_for(create_app(server, True)) as client:
            assert await tracer_command(client) == command
            assert (await client.get('/health')).json()['fault'] is None
            assert len((await client.get(f'/orders/{oid}')).json()['tracer_commands']) == 1
            assert (await report(client, command)).json() == {'ack': True}
    asyncio.run(check())


def test_restart_cleanup_removes_tracer_commands_and_preserves_configuration(server, monkeypatch):
    async def check():
        async with client_for(create_app(server, True)) as client:
            config = (await client.get('/configuration')).json()
            oid = await submit(client)
            await wait_for(client, oid, 'box_moving')
            command = await tracer_command(client)
        monkeypatch.setenv('CLEAR_ORDERS_ON_START', 'true')
        async with client_for(create_app(server, True)) as client:
            assert (await client.get('/orders')).json()['total'] == 0
            assert await tracer_command(client) == {'command_id': None}
            assert (await report(client, command)).status_code == 404
            assert (await client.get('/configuration')).json() == config
    asyncio.run(check())


def test_late_report_cannot_complete_a_different_order(server):
    async def check():
        async with client_for(create_app(server, True)) as client:
            first = await submit(client)
            await wait_for(client, first, 'box_moving')
            old_command = await tracer_command(client)
            with sqlite3.connect(server) as db:
                db.execute('UPDATE tracer_commands SET expires_at=?', (time.time() - 1,))
            await wait_for(client, first, 'waiting_box')
            assert (await client.post(f'/orders/{first}/box-ready')).status_code == 200
            second = await submit(client)
            await wait_for(client, second, 'box_moving')
            new_command = await tracer_command(client)
            assert (await report(client, old_command)).json() == {'ack': True, 'late': True}
            assert (await client.get(f'/orders/{second}')).json()['status'] == 'box_moving'
            assert await tracer_command(client) == new_command
    asyncio.run(check())


def test_concurrent_duplicate_success_reports_complete_once(server):
    async def check():
        async with client_for(create_app(server, True)) as client:
            oid = await submit(client)
            await wait_for(client, oid, 'box_moving')
            command = await tracer_command(client)
            responses = await asyncio.gather(report(client, command), report(client, command))
            assert [r.status_code for r in responses] == [200, 200]
            assert all(r.json() == {'ack': True} for r in responses)
            events = (await client.get('/monitor/events')).json()['events']
            assert len([e for e in events if e['kind'] == 'box_ready']) == 1
    asyncio.run(check())


def test_simulator_without_configured_device_key_does_not_expose_tracer_api(server, monkeypatch):
    monkeypatch.delenv('DEVICE_KEY', raising=False)

    async def check():
        async with client_for(create_app(server, True)) as client:
            assert (await client.get(NEXT, headers=DEVICE_HEADERS)).status_code == 401
            assert (await client.get('/health')).json()['tracer_last_seen'] is None
    asyncio.run(check())


def test_custom_device_name(server, monkeypatch):
    monkeypatch.setenv('TRACER_DEVICE_NAME', 'carrier-1')

    async def check():
        async with client_for(create_app(server, True)) as client:
            oid = await submit(client)
            await wait_for(client, oid, 'box_moving')
            command = await tracer_command(client, '/devices/carrier-1/commands/next')
            assert (await report(client, command, device='carrier-1')).json() == {'ack': True}
    asyncio.run(check())


@pytest.mark.parametrize('simulation', [True, False])
def test_ros_topics_and_command_timeout_are_independent(server, monkeypatch, simulation):
    monkeypatch.setenv('DEVICE_TRANSPORT', 'topics')
    monkeypatch.setenv('COMMAND_TIMEOUT', '2')
    monkeypatch.setenv('TRACER_TIMEOUT_SECONDS', '10')

    async def check():
        async with client_for(create_app(server, simulation)) as client:
            # No tracer polling/readiness is needed to begin the normal stages.
            oid = await submit(client)
            for device in ('motor', 'camera', 'robot'):
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    response = await client.get(f'/devices/{device}/commands/next', headers=DEVICE_HEADERS)
                    command = response.json()['command']
                    if command:
                        break
                    await asyncio.sleep(.01)
                assert command and command['expires_at'] == command['created'] + 2
                assert (await client.get(f'/orders/{oid}')).json()['status'] == 'running'
                response = await client.post(f'/devices/{device}/commands/{command["id"]}/complete',
                                             headers=DEVICE_HEADERS, json={'success': True, 'detail': 'peer'})
                assert response.status_code == 200 and response.json() == {'accepted': True}
            order = await wait_for(client, oid, 'box_moving')
            assert len(order['commands']) == 3
            trace = await tracer_command(client)
            assert trace['expires_at'] - trace['issued_at'] == 10
            # Exceed the ROS command budget while still inside tracer's budget.
            with sqlite3.connect(server) as db:
                db.execute('UPDATE tracer_commands SET issued_at=?', (time.time() - 3,))
            await asyncio.sleep(.2)
            assert (await client.get(f'/orders/{oid}')).json()['status'] == 'box_moving'
            assert (await client.get('/health')).json()['fault'] is None
            assert (await report(client, trace)).json() == {'ack': True}
    asyncio.run(check())


@pytest.mark.parametrize('endpoint', ['/orders', '/orders/batch'])
def test_legacy_submissions_require_start_when_tracer_enabled(server, endpoint):
    async def check():
        async with client_for(create_app(server, True)) as client:
            body = {'request_id': 'legacy', 'customer_id': 'legacy',
                    'items': [{'item_id': 'ITEM-001', 'quantity': 1}]}
            response = await client.post(endpoint, json=body if endpoint == '/orders' else {'orders': [body]})
            assert response.status_code == 202
            order = response.json() if endpoint == '/orders' else response.json()['orders'][0]
            assert order['status'] == 'waiting'
            await asyncio.sleep(.2)
            assert (await client.get(f'/orders/{order["order_id"]}')).json()['commands'] == []
    asyncio.run(check())


@pytest.mark.parametrize('name', ['motor', 'camera', 'robot', '../tracer', '{tracer}', ''])
def test_invalid_device_names_rejected(server, monkeypatch, name):
    monkeypatch.setenv('TRACER_DEVICE_NAME', name)
    with pytest.raises(ValueError, match='TRACER_DEVICE_NAME'):
        create_app(server, True)


@pytest.mark.parametrize('timeout', ['0', '-1', 'nan', 'inf'])
def test_invalid_timeout_rejected(server, monkeypatch, timeout):
    monkeypatch.setenv('TRACER_TIMEOUT_SECONDS', timeout)
    with pytest.raises(ValueError, match='TRACER_TIMEOUT_SECONDS'):
        create_app(server, True)


def test_cli_waits_through_box_moving_without_manual_confirmation(capsys):
    client = Client('http://test', '')
    states = iter([{'customer_id': 'test', 'status': state, 'items': [], 'progress': {'events': []}}
                   for state in ('box_moving', 'completed')])
    with patch.object(client, 'get_order', side_effect=lambda _: next(states)), \
         patch.object(client, 'confirm_box') as confirm, patch('tools.test_client.time.sleep'):
        assert client.watch('test-order', interactive=True) is True
        confirm.assert_not_called()
    assert '라인트레이서 운반 중' in capsys.readouterr().out
