"""Run the existing close/gap jobs once per eligible exchange session."""
import json
import logging
import os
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


def deliver(message):
    """Treat failed operational alerts as failures, without logging the body."""
    from src.notify.telegram import send_message
    if not send_message(message):
        raise RuntimeError("Unable to deliver alert")


def notify_close(target, issue_count):
    """Read holdings only after a successful push. Never stage alerts as files."""
    from src.analysis.indicators import compute_indicators
    from src.data.store import ParquetStore
    from src.notify import messages
    from src.risk.distribution import check_distribution
    from src.risk.positions import evaluate_position, load_positions

    store = ParquetStore()
    warnings, nearby = [], []
    for pos in load_positions():
        if pos.market != "us" or pos.entry_date > target:
            continue
        frame = store.load("us", tickers=[pos.ticker], end=target)
        if frame.empty or frame["date"].iloc[-1].date() != target:
            issue_count += 1
            continue
        indicators = compute_indicators(frame)
        reason, row = evaluate_position(pos, indicators)
        if reason:
            warnings.append(messages.sell_alert(
                pos.ticker, pos.ticker, "us", reason, pos.entry_price, row["current"]
            ))
        distribution = check_distribution(indicators, pos.ticker, pos.ticker)
        if distribution:
            warnings.append(distribution)
        if row.get("near_stop"):
            nearby.append(row)
    if nearby:
        warnings.append(messages.holdings_summary(nearby))
    if issue_count:
        warnings.append(f"⚠️ 미국 {target} 마감 데이터 이상 또는 시세 미확인 {issue_count}건. 해당 시세는 확인이 필요합니다.")
    if warnings:
        deliver("\n\n".join(warnings))


def run(job):
    if job == "command":
        # Never pass free-form input to a shell or echo it to a public log.
        import re
        from src.notify import telegram

        payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["client_payload"]
        command, args = payload.get("command"), payload.get("args", [])
        if command == "/scan" and args == ["us"]:
            from src.data.close_checks import inspect_checkout
            archive = inspect_checkout(Path("data"))
            feed, last = archive.feed, str(archive.latest)
            count = sum(c["market"] == "us" and c["signal_date"] == last for c in feed["signals"])
            telegram.send_message(f"미국 {last} 마감 · 발행 신호 {count}건. 마지막 저장 결과입니다.")
        elif command == "/positions" and not args:
            from src.commands.positions_cmd import positions_report
            positions_report(market="us")
        elif command == "/analyze" and len(args) == 1 and isinstance(args[0], str) and re.fullmatch(r"[a-zA-Z]{1,5}(?:[.-][a-zA-Z])?", args[0]):
            from src.commands.analyze_cmd import analyze
            analyze(args[0].upper().replace(".", "-"), publish=False)
        elif command == "/feedback" and not args:
            from main import _feedback
            _feedback(publish=False, existing_us=True)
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
        from src.data.close_checks import inspect_checkout
        print("Previous US close", inspect_checkout(Path("data")).latest)
        return
    if job == "failure":
        deliver("미국주식 작업 중 오류가 발생했습니다. 최신 저장 결과와 경보 전달 상태를 확인해 주세요.")
        return
    target = session("close" if job == "notify" else job, datetime.now(UTC))
    if not target:
        return
    from src.data.close_checks import inspect_checkout
    root = Path("data")
    before = inspect_checkout(root)
    last = before.latest
    if job == "close" and last == target:
        print("Already complete:", last)
        return
    if last > target or (job != "close" and last != target):
        raise ValueError("Unexpected previous close")
    if job == "notify":
        if before.feed.get("last_scan_session") != str(target):
            raise ValueError("Unverified publication")
        notify_close(target, int(os.environ["US_ISSUE_COUNT"]))
        return
    if job == "gap":
        from src.risk.gap_guard import check_us_gaps
        from src.notify import messages

        # Earlier feeds had no completion marker. Require exactly matched issued
        # cards and ledger rows even for those feeds. Never regenerate old cards.
        keys = {(item["ticker"], item["strategy_id"]) for item in before.feed["signals"]
                if item.get("market") == "us" and item.get("signal_date") == target.isoformat()}
        if not keys:
            return
        warnings = [item for item in check_us_gaps(today=target, published=keys)
                    if item.get("above_zone") or item["gap_pct"] <= -item["threshold"]]
        if warnings and session(job, datetime.now(UTC)) == target:
            deliver(messages.gap_guard_message(warnings))
        return
    from main import _scan
    count = _scan("us", publish=False, session=target)
    before.check_successor(inspect_checkout(root), target)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"issue_count={int(count)}\n")
    print("US market feed ready:", target)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)  # No account, symbol or provider details in public logs.
    try:
        run(sys.argv[1])
    except Exception:
        raise SystemExit("US market job failed. Check the publication and alert steps.") from None
