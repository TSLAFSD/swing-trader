"""Run the existing close/gap jobs once per eligible exchange session."""
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")
UTC = timezone.utc


def session(job, now):
    if job not in {"close", "gap"} or now.utcoffset() is None:
        raise ValueError("Unsupported task or time")
    local = now.astimezone(KST)
    if local.weekday() >= 5:
        return None

    from exchange_calendars import get_calendar
    market = get_calendar("XNYS")
    eastern = now.astimezone(ET).date()
    if job == "gap" and (local.date() != eastern or now.astimezone(ET).hour < 4 or
                         not market.is_session(str(eastern)) or
                         now >= market.session_open(str(eastern))):
        return None
    latest = market.date_to_session(str(eastern), direction="previous")
    if now < market.session_close(latest):
        latest = market.previous_session(latest)
    return latest.date()


def previous(root):
    import pyarrow.parquet as pq

    paths = sorted((root / "us").glob("????.parquet"))
    if not paths:
        raise RuntimeError("Missing US history")
    last = max(pq.read_table(paths[-1], columns=["date"]).column("date").to_pylist())
    feed = json.loads((root / "app/feed.json").read_text())
    if feed.get("schema_version") != 1 or not isinstance(feed.get("signals"), list):
        raise ValueError("Missing previous feed")
    if feed.get("last_scan_session", str(last)) != str(last):
        raise ValueError("Price and feed session mismatch")
    return last


def run(job):
    if job == "command":
        # Never pass free-form input to a shell or echo it to a public log.
        import os
        import re
        from src.notify import telegram

        payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["client_payload"]
        command, args = payload.get("command"), payload.get("args", [])
        if command == "/scan" and args == ["us"]:
            feed = json.loads(Path("data/app/feed.json").read_text())
            last = str(previous(Path("data")))
            count = sum(c["market"] == "us" and c["signal_date"] == last for c in feed["signals"])
            telegram.send_message(f"미국 {last} 마감 · 발행 신호 {count}건. 마지막 저장 결과입니다.")
        elif command == "/positions" and not args:
            from src.commands.positions_cmd import positions_report
            positions_report()
        elif command == "/analyze" and len(args) == 1 and len(args[0]) <= 18 and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9]*(?:-[a-zA-Z0-9]+|\.[a-zA-Z])?", args[0]):
            from src.commands.analyze_cmd import analyze
            analyze(args[0], publish=False)
        elif command == "/feedback" and not args:
            from main import _feedback
            _feedback(publish=False)
        elif command in ("/add", "/remove"):
            telegram.send_message("보유 정보 보호를 위해 기존 공개 실행기에서는 변경을 저장하지 않습니다.")
        else:
            telegram.send_message("미국주식 조회 명령만 사용할 수 있습니다.")
        return
    if job == "check":
        assert session("close", datetime.fromisoformat("2027-01-09T07:07:00+09:00")) is None
        assert str(session("close", datetime.fromisoformat("2027-01-11T07:07:00+09:00"))) == "2027-01-08"
        assert session("gap", datetime.fromisoformat("2027-01-01T18:07:00+09:00")) is None
        assert str(session("gap", datetime.fromisoformat("2027-01-11T18:07:00+09:00"))) == "2027-01-08"
        import main
        print("Previous US close", previous(Path("data")))
        return
    if job == "failure":
        from src.notify import telegram
        telegram.send_message("미국주식 스캔 또는 프리마켓 확인에 실패했습니다. 마지막 정상 결과를 유지합니다.")
        return
    target = session(job, datetime.now(UTC))
    if not target:
        return
    root = Path("data")
    for path in ["paper/open.json", "paper/trades.parquet", "signals/signals.parquet",
                 "state/circuit_breaker.json", "state/rebuy.json", "state/acceptance_cutoff.json"]:
        if not (root / path).is_file():
            raise RuntimeError("Incomplete data checkout")
    last = previous(root)
    if job == "close" and last == target:
        print("Already complete:", last)
        return
    if last > target or (job == "gap" and last != target):
        raise ValueError("Unexpected previous close")
    if job == "gap":
        from src.risk.gap_guard import check_us_gaps
        from src.notify import messages, telegram
        feed = json.loads((root / "app/feed.json").read_text())
        if feed.get("last_scan_session") != target.isoformat():
            return
        keys = {(item["ticker"], item["strategy_id"]) for item in feed["signals"]
                if item.get("market") == "us" and item.get("signal_date") == target.isoformat()}
        if not keys:
            return
        warnings = [item for item in check_us_gaps(today=target, published=keys)
                    if item.get("above_zone") or item["gap_pct"] <= -item["threshold"]]
        if warnings and session(job, datetime.now(UTC)) == target:
            telegram.send_message(messages.gap_guard_message(warnings))
        return
    from main import _scan
    from config import settings
    settings.HOLDINGS_REPORT_ENABLED = False
    _scan("us", publish=False, session=target)
    print("US market feed ready:", target)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)  # No account, symbol or provider details in public logs.
    try:
        run(sys.argv[1])
    except Exception:
        raise SystemExit("US market job failed. No new snapshot will be published.") from None
