"""Print saved picking state once. Read-only SQLite access; no device/network calls."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3


ROOT = Path(__file__).resolve().parents[1]


def readonly(path):
    path = Path(path).expanduser().resolve()
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def obj(raw):
    try:
        parsed = json.loads(raw) if raw else {}
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def collect(server_path, journal_path, limit=6):
    report = {"server": {}, "relay": {}}
    server, relay = report["server"], report["relay"]
    try:
        with closing(readonly(server_path)) as db:
            row = db.execute("SELECT fault FROM system").fetchone()
            server["fault"] = row[0] if row else None
            server["counts"] = dict(db.execute("SELECT status,count(*) FROM orders GROUP BY status"))
            server["active"] = [dict(r) for r in db.execute(
                "SELECT id,status FROM orders WHERE status IN ('queued','running','box_moving')")]
            server["pending"] = db.execute(
                "SELECT count(*) FROM commands WHERE status='pending'").fetchone()[0]
            server["orders"] = [dict(r) for r in db.execute(
                "SELECT id,status,item_index,picked,stage,error FROM orders ORDER BY rowid DESC LIMIT ?",
                (limit,))]
            commands = []
            for row in db.execute(
                    "SELECT id,order_id,device,status,created,completed_at,payload,result "
                    "FROM commands ORDER BY rowid DESC LIMIT ?", (limit,)):
                item = dict(row)
                payload, outcome = obj(item.pop("payload")), obj(item.pop("result"))
                item["item_id"] = payload.get("item_id")
                item["success"] = outcome.get("success")
                item["detail"] = outcome.get("detail", "")
                item["recorded_seconds"] = (
                    round(item["completed_at"] - item["created"], 2)
                    if item["completed_at"] is not None else None)
                commands.append(item)
            server["commands"] = commands
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tracer_commands'").fetchone():
                server['tracer_pending'] = db.execute(
                    "SELECT count(*) FROM tracer_commands WHERE status='pending'").fetchone()[0]
                server['tracer_commands'] = [dict(r) for r in db.execute(
                    'SELECT id,order_id,device,status,issued_at,expires_at,failure_reason '
                    'FROM tracer_commands ORDER BY rowid DESC LIMIT ?', (limit,))]
    except (OSError, sqlite3.Error) as exc:
        server["read_error"] = str(exc)

    try:
        with closing(readonly(journal_path)) as db:
            row = db.execute("SELECT value FROM relay_meta WHERE key='fault'").fetchone()
            relay["fault"] = row[0] if row else None
            relay["unreported"] = db.execute(
                "SELECT count(*) FROM relay_commands WHERE posted=0").fetchone()[0]
            relay["unfinished"] = db.execute(
                "SELECT count(*) FROM relay_commands WHERE result IS NULL").fetchone()[0]
            commands = []
            for row in db.execute(
                    "SELECT id,body,result,event,posted FROM relay_commands ORDER BY rowid DESC LIMIT ?",
                    (limit,)):
                command, outcome = obj(row["body"]), obj(row["result"])
                payload = command.get("payload")
                payload = payload if isinstance(payload, dict) else {}
                commands.append({
                    "id": row["id"], "device": command.get("device"),
                    "marker_id": payload.get("marker_id"),
                    "success": outcome.get("success"),
                    "has_device_event": row["event"] is not None,
                    "posted": row["posted"],
                })
            relay["commands"] = commands
    except (OSError, sqlite3.Error) as exc:
        relay["read_error"] = str(exc)
    return report


def summarize(report):
    server, relay = report["server"], report["relay"]
    if server.get("read_error") or relay.get("read_error"):
        return "일부 기록을 읽지 못했습니다. 아래 읽기 오류를 확인하세요."
    if server.get("fault") or relay.get("fault"):
        return "현재 오류가 남아 있습니다. 재접수·재시작 전에 기록을 보관하세요."
    if relay.get("unreported") or relay.get("unfinished"):
        return "오류 표시는 없지만 미보고/미완료 명령 기록을 확인해야 합니다."
    if server.get("counts", {}).get("waiting_box", 0):
        return "정상 대기: 장치 공정 후 상자 준비 확인을 기다리는 주문이 있습니다."
    if server.get("active") or server.get("pending"):
        return "처리 중인 기록이 있습니다. 진행 로그를 확인하세요."
    return "저장된 현재 오류는 없습니다. 실시간 ROS 연결·실물 상태 확인은 별도입니다."


def print_report(report):
    server, relay = report["server"], report["relay"]
    print("=== 저장 기록 진단 (조회 전용 / 장치 명령 없음) ===")
    print(summarize(report))
    print("[서버]")
    if server.get("read_error"):
        print("읽기 오류:", server["read_error"])
    else:
        print("현재 fault:", server.get("fault"))
        print("주문 수:", json.dumps(server.get("counts", {}), ensure_ascii=False))
        print("진행 주문:", len(server.get("active", [])), "/ 대기 장치 명령:", server.get("pending"))
        for order in server.get("orders", []):
            print("주문:", order["id"], order["status"], "error=", order["error"])
        for command in server.get("commands", []):
            print("명령:", command["id"], command["item_id"], command["device"], command["status"],
                  "기록 경과초=", command["recorded_seconds"], "detail=", command["detail"])
        if 'tracer_pending' in server:
            print('라인트레이서 대기 명령:', server['tracer_pending'])
            for command in server['tracer_commands']:
                print('라인트레이서:', json.dumps(command, ensure_ascii=False))
    print("[릴레이]")
    if relay.get("read_error"):
        print("읽기 오류:", relay["read_error"])
    else:
        print("현재 fault:", relay.get("fault"))
        print("미보고:", relay.get("unreported"), "/ 미완료:", relay.get("unfinished"))
        for command in relay.get("commands", []):
            print("기록:", json.dumps(command, ensure_ascii=False))
    print("※ 경과초는 대기·통신을 포함한 서버 기록 시간이며 실제 모터 이동 시간 측정값이 아닙니다.")
    print("※ 과거 failed 기록과 현재 fault는 구분하세요. 실제 전원·정지·배선 상태는 판정하지 않습니다.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "warehouse.sqlite3")
    parser.add_argument("--journal", type=Path,
                        default=Path.home() / ".local/state/picking_server/relay.sqlite3")
    parser.add_argument("--limit", type=int, default=6)
    args = parser.parse_args()
    if not 1 <= args.limit <= 20:
        parser.error("--limit은 1~20이어야 합니다.")
    report = collect(args.db, args.journal, args.limit)
    print_report(report)
    return 1 if any(section.get("read_error") for section in report.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
