#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
state="$root/runtime-rpi"
image="auto-picking-server:humble"
api="picking-http"
relay="picking-relay"
cd "$root"

require_env() {
    if [[ ! -f "$root/.env" ]]; then
        echo "설정 파일이 없습니다: $root/.env" >&2
        exit 1
    fi
}

running() {
    [[ $(docker inspect --format '{{.State.Running}}' "$1" 2>/dev/null || true) == true ]]
}

remove_stopped() {
    if docker container inspect "$1" >/dev/null 2>&1; then
        if running "$1"; then
            echo "이미 실행 중입니다: $1 (docker logs -f $1 로 조회)" >&2
            exit 1
        fi
        docker rm "$1" >/dev/null
    fi
}

case "${1:-help}" in
    build)
        # A tiny build context excludes credentials, state, and unrelated files.
        tar -cf - requirements.txt deploy/rpi/Dockerfile |
            docker build -t "$image" -f deploy/rpi/Dockerfile -
        ;;
    api)
        require_env
        remove_stopped "$api"
        mkdir -p "$state"
        if [[ ! -f "$state/warehouse.sqlite3" && -f "$root/deploy/rpi/configuration-only.sqlite3" ]]; then
            cp -- "$root/deploy/rpi/configuration-only.sqlite3" "$state/warehouse.sqlite3"
            chmod 600 "$state/warehouse.sqlite3"
        fi
        docker run -d --name "$api" --network host --ipc host \
            --user "$(id -u):$(id -g)" --init --stop-timeout 20 \
            --env-file "$root/.env" \
            -e SIMULATION=false -e DEVICE_TRANSPORT=topics \
            -e CLEAR_ORDERS_ON_START=true -e REQUIRE_BOX_CONFIRMATION=true \
            -e DB_PATH=/data/warehouse.sqlite3 \
            -e CATALOG_PATH=/workspace/catalog.json \
            -v "$root:/workspace:ro" -v "$state:/data" \
            "$image" python tools/run_server.py --port 18000
        ;;
    relay)
        require_env
        if ! running "$api"; then
            echo "먼저 bash deploy/rpi/manage.sh api 를 실행하세요." >&2
            exit 1
        fi
        # Do not clear faults, discard results, or change recovery state here.
        docker exec "$api" python -c 'import json,urllib.request; h=json.load(urllib.request.urlopen("http://127.0.0.1:18000/health",timeout=3)); assert h.get("mode")=="real" and h.get("device_transport")=="topics" and not h.get("fault") and h.get("worker_alive"), h; print("HTTP ready")'
        remove_stopped "$relay"
        mkdir -p "$state"
        docker run -d --name "$relay" --network host --ipc host \
            --user "$(id -u):$(id -g)" --init --stop-timeout 20 \
            -e ROS_DOMAIN_ID=7 -e ROS_LOCALHOST_ONLY=0 \
            -e RMW_IMPLEMENTATION=rmw_fastrtps_cpp -e HOME=/tmp \
            -v "$root:/workspace:ro" -v "$state:/data" \
            "$image" /usr/bin/python3 tools/picking_server.py \
            --mode real --url http://127.0.0.1:18000 --env-file /workspace/.env \
            --mapping /workspace/config/picking_items.example.json \
            --journal /data/relay.sqlite3
        ;;
    check)
        docker exec "$relay" bash -c \
            'source /opt/ros/humble/setup.bash; exec /usr/bin/python3 tools/picking_check.py --mode real --url http://127.0.0.1:18000 --env-file /workspace/.env'
        ;;
    logs)
        case "${2:-api}" in
            api) target="$api" ;;
            relay) target="$relay" ;;
            *) echo "logs api 또는 logs relay 를 사용하세요." >&2; exit 2 ;;
        esac
        docker logs --tail 80 -f "$target"
        ;;
    status)
        docker ps -a --filter "name=^/picking-(http|relay)$" \
            --format 'table {{.Names}}\t{{.Status}}'
        ;;
    stop)
        # Stop the relay before the HTTP server so shutdown can report results.
        for name in "$relay" "$api"; do
            if running "$name"; then docker stop --time 20 "$name"; fi
        done
        ;;
    *)
        echo "사용법: bash deploy/rpi/manage.sh {build|api|relay|check|status|logs [api|relay]|stop}"
        ;;
esac
