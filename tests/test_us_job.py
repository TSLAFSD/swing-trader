"""Offline regression checks for the US workflow, using synthetic files only."""

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
import yaml

import main
import us_job
from config import settings
from src.adaptive import audit, cutoff
from src.analysis import indicators, regime, signal_engine
from src.backtest import tracker
from src.commands import positions_cmd
from src.data import close_checks, universe, us_fetcher
from src.data.store import ParquetStore
from src.notify import telegram
from src.paper import portfolio
from src.report import feed
from src.risk import circuit_breaker, distribution, gap_guard, positions
from tests.test_paper_portfolio import make_ohlcv, make_signal


LAST = date(2027, 1, 7)
CLOSE = date(2027, 1, 8)


def _put(file, payload):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(payload))


def _quote(symbol, day=LAST):
    return make_ohlcv(symbol, [100.0], start=day.isoformat())


@pytest.fixture
def runner(tmp_path, monkeypatch):
    """Recreate only the files fetched by the public workflow."""
    root = tmp_path / "data"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "DATA_ROOT", root)
    monkeypatch.setattr(settings, "PAPER_OPEN_FILE", root / "paper/open.json")
    monkeypatch.setattr(settings, "PAPER_TRADES_FILE", root / "paper/trades.parquet")
    monkeypatch.setattr(settings, "FEED_FILE", root / "app/feed.json")
    monkeypatch.setattr(settings, "POSITIONS_FILE", tmp_path / "empty-synthetic.yaml")
    monkeypatch.setattr(settings, "FEED_RETENTION_DAYS", 9000)
    monkeypatch.setattr(tracker, "SIGNALS_FILE", root / "signals/signals.parquet")
    monkeypatch.setattr(positions_cmd, "REBUY_STATE_FILE", root / "state/rebuy.json")
    monkeypatch.setattr(cutoff, "STATE_FILE", root / "state/acceptance_cutoff.json")
    monkeypatch.setattr(circuit_breaker, "STATE_FILE", root / "state/circuit_breaker.json")
    monkeypatch.setattr(audit, "AUDIT_FILE", root / "state/adaptive_audit.json")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("US_ISSUE_COUNT", "0")
    monkeypatch.setattr(us_fetcher.yf, "Ticker", lambda *a, **kw: pytest.fail("No providers"))
    monkeypatch.setattr(us_fetcher.yf, "download", lambda *a, **kw: pytest.fail("No providers"))
    messages = []
    monkeypatch.setattr(telegram, "send_message", lambda text: messages.append(text) or True)
    monkeypatch.setattr(us_job, "session", lambda job, now: LAST)
    _put(settings.FEED_FILE, {"schema_version": 1, "signals": []})
    _put(settings.PAPER_OPEN_FILE, [])
    _put(positions_cmd.REBUY_STATE_FILE, {})
    _put(cutoff.STATE_FILE, {"cutoff": 20.0})
    _put(circuit_breaker.STATE_FILE, {"breakout": {"suspended": False}})
    ParquetStore().upsert(_quote("TST"), "us")
    tracker.record_signals([make_signal(signal_date=LAST)])
    pd.DataFrame([{
        "trade_id": "old", "market": "us", "ticker": "FIRST", "return_pct": 3.0, "pnl": 10.0,
        "entry_date": "2026-12-31", "exit_date": "2027-01-05", "holding_days": 5, "grade": "A",
    }]).to_parquet(settings.PAPER_TRADES_FILE)
    return SimpleNamespace(root=root, messages=messages, output=tmp_path / "output")


@pytest.mark.parametrize(("job", "stamp", "expected"), [
    ("close", "2027-01-09T07:07:00+09:00", None),
    ("close", "2027-01-10T23:59:00+09:00", None),
    ("close", "2027-01-11T07:07:00+09:00", CLOSE),
    ("close", "2027-01-04T07:07:00+09:00", date(2026, 12, 31)),
    ("gap", "2027-01-11T18:07:00+09:00", CLOSE),
    ("gap", "2027-01-11T17:59:00+09:00", None),
    ("gap", "2027-01-11T23:30:00+09:00", None),
    ("gap", "2027-01-18T18:07:00+09:00", None),
    ("gap", "2027-07-12T18:07:00+09:00", date(2027, 7, 9)),
])
def test_calendar(job, stamp, expected):
    assert us_job.session(job, datetime.fromisoformat(stamp)) == expected


def test_legacy_archive_zero_or_matching_cards_never_reissues_a_close(runner, monkeypatch):
    original = settings.FEED_FILE.read_bytes()
    monkeypatch.setattr(main, "_scan", lambda *a, **kw: pytest.fail("already processed"))
    seen = []
    monkeypatch.setattr(gap_guard, "_premarket_price", lambda ticker: seen.append(ticker) or 104.0)
    us_job.run("close")
    us_job.run("gap")
    assert not seen and not runner.messages and not runner.output.exists()
    assert settings.FEED_FILE.read_bytes() == original
    feed.build_feed([make_signal(signal_date=LAST)])
    assert "last_scan_session" not in json.loads(settings.FEED_FILE.read_text())
    existing = settings.FEED_FILE.read_bytes()
    us_job.run("gap")
    assert seen == ["TST"] and len(runner.messages) == 1
    assert settings.FEED_FILE.read_bytes() == existing


@pytest.mark.parametrize("damage", [
    "json", "null", "open_unknown", "lost_trade", "unknown_signal", "cutoff", "breaker", "date", "price",
])
def test_malformed_checkout_stops_before_mutating_data(runner, monkeypatch, damage):
    if damage == "json":
        settings.PAPER_OPEN_FILE.write_text("not json")
    elif damage == "null":
        _put(settings.PAPER_OPEN_FILE, None)
    elif damage == "open_unknown":
        _put(settings.PAPER_OPEN_FILE, [{}])
    elif damage == "lost_trade":
        pd.DataFrame({"ticker": ["TST"]}).to_parquet(settings.PAPER_TRADES_FILE)
    elif damage == "unknown_signal":
        tracker.SIGNALS_FILE.write_bytes(b"not parquet")
    elif damage == "cutoff":
        _put(cutoff.STATE_FILE, {"cutoff": float("nan")})
    elif damage == "breaker":
        _put(circuit_breaker.STATE_FILE, {})
    elif damage == "date":
        _put(settings.FEED_FILE, {"schema_version": 1, "signals": [], "last_scan_session": str(CLOSE)})
    elif damage == "price":
        feed.build_feed([make_signal(price=90.0, signal_date=LAST)])
    original = {p: p.read_bytes() for p in runner.root.rglob("*") if p.is_file()}
    monkeypatch.setattr(us_job, "session", lambda *a: CLOSE)
    monkeypatch.setattr(main, "_scan", lambda *a, **kw: pytest.fail("must not scan"))
    with pytest.raises((ValueError, KeyError, OSError)):
        us_job.run("close")
    assert all(p.read_bytes() == data for p, data in original.items())
    assert not runner.messages and not runner.output.exists()


def test_silent_disappearance_of_open_or_closed_records_blocks_publication(runner):
    row = portfolio._open_position(make_signal(signal_date=LAST), "us")
    _put(settings.PAPER_OPEN_FILE, [row])
    before = close_checks.inspect_checkout(runner.root)
    _put(settings.PAPER_OPEN_FILE, [])
    _put(settings.FEED_FILE, {"last_scan_session": str(LAST), "schema_version": 1, "signals": []})
    with pytest.raises(ValueError):
        before.check_successor(close_checks.inspect_checkout(runner.root), LAST)
    _put(settings.PAPER_OPEN_FILE, [row])
    pd.read_parquet(settings.PAPER_TRADES_FILE).assign(trade_id="different").to_parquet(settings.PAPER_TRADES_FILE)
    with pytest.raises(ValueError):
        before.check_successor(close_checks.inspect_checkout(runner.root), LAST)


@pytest.mark.parametrize("column,value", [
    ("low", 103), ("high", 90), ("close", float("inf")), ("open", -1), ("volume", float("nan")), ("volume", 0),
])
def test_invalid_current_candles_do_not_enter_the_scan(column, value):
    invalid = _quote("BAD", CLOSE).assign(**{column: value})
    with pytest.raises(RuntimeError):
        us_fetcher.checked_batch(invalid, CLOSE)
    valid = us_fetcher.checked_batch(pd.concat([invalid, _quote("GOOD", CLOSE)]), CLOSE)
    assert valid["ticker"].tolist() == ["GOOD"]


def test_unidentified_batch_duplicate_or_future_bar_is_not_used(runner, monkeypatch):
    price = _quote("TST", CLOSE)
    with pytest.raises(RuntimeError):
        us_fetcher.checked_batch(pd.concat([price, price]), CLOSE)
    with pytest.raises(RuntimeError):
        us_fetcher.checked_batch(price, LAST)
    monkeypatch.setattr(us_fetcher.yf, "download", lambda *a, **kw: price)
    with pytest.raises(RuntimeError, match="Unidentified"):
        us_fetcher.fetch_us_ohlcv(["TST", "OTHER"], required_day=CLOSE)


def test_market_context_is_bounded_to_the_completed_close(runner, monkeypatch):
    def downloaded(*a, **kw):
        assert kw["end"] == CLOSE + timedelta(days=1)
        return pd.DataFrame({"Close": [10, 20, 999]}, index=pd.DatetimeIndex([LAST, CLOSE, "2027-01-11"]))

    monkeypatch.setattr(us_fetcher.yf, "download", downloaded)
    assert regime._fetch_index_series("us", CLOSE).tolist() == [10, 20]
    assert regime._fetch_vix(CLOSE) == 20
    stale = pd.Series([1], index=pd.DatetimeIndex([LAST]))
    with pytest.raises(ValueError):
        regime._as_of(stale, CLOSE)


def test_republished_feed_has_no_holding_tags_or_non_us_paper_aggregates(runner):
    old = make_signal(signal_date=LAST)
    old.tags = ["⚠️ 보유 중인 SYNTHETIC-TEST과(와) 상관 높음", "⚠️ 슬롯 가득 (5/5)", "시장 경고"]
    feed.build_feed([old], {"TST": "https://example.invalid/old"})
    previous = json.loads(settings.FEED_FILE.read_text())
    previous["signals"][0]["quantity"] = "SYNTHETIC-TEST"
    _put(settings.FEED_FILE, previous)
    trades = pd.read_parquet(settings.PAPER_TRADES_FILE)
    inactive = trades.assign(ticker="000000", market="kr", pnl=1000, trade_id="legacy")
    pd.concat([trades, inactive]).to_parquet(settings.PAPER_TRADES_FILE)
    dormant = portfolio._open_position(make_signal(ticker="000000", market="kr", signal_date=LAST), "kr")
    _put(settings.PAPER_OPEN_FILE, [dormant])
    feed.build_feed([make_signal(ticker="NEW", signal_date=CLOSE, tags=old.tags)], us_only=True)
    raw = settings.FEED_FILE.read_text()
    assert all(s not in raw for s in ("SYNTHETIC-TEST", "슬롯 가득", "example.invalid", "000000"))
    visible = json.loads(raw)
    assert all(s["tags"] == ["시장 경고"] for s in visible["signals"])
    assert visible["paper"]["summary"]["n_open"] == 0
    assert visible["paper"]["summary"]["realized_pnl"] == 10.0
    assert portfolio.load_open() == [dormant] and len(portfolio.load_trades()) == 2


def test_unpriced_paper_positions_unchanged_without_filling_inactive_slots(runner, monkeypatch):
    monkeypatch.setattr(settings, "MAX_POSITION_SLOTS", 2)
    stale = portfolio._open_position(make_signal(signal_date=LAST), "us")
    dormant = portfolio._open_position(make_signal(ticker="000000", market="kr", signal_date=LAST), "kr")
    _put(settings.PAPER_OPEN_FILE, [dormant, stale])
    ParquetStore().upsert(_quote("NEW", CLOSE), "us")
    monkeypatch.setattr(portfolio, "_indicator_frame", lambda *args: pytest.fail("stale ticker"))
    report = portfolio.update_paper_portfolio(
        "us", [make_signal(ticker="NEW", signal_date=CLOSE)], ParquetStore(), session=CLOSE,
    )
    assert report["unpriced"] == 1 and report["n_opened"] == 1 and not report["closed"]
    assert report["open_total"] == 2
    assert portfolio.load_open()[:2] == [dormant, stale]


def test_close_then_notification_then_duplicate(runner, monkeypatch):
    prior_ledger = tracker.SIGNALS_FILE.read_bytes()
    monkeypatch.setattr(us_job, "session", lambda *a: CLOSE)
    monkeypatch.setattr(positions, "load_positions", lambda: pytest.fail("No positions during publication"))
    monkeypatch.setattr(universe, "load_us_universe", lambda **kw: pd.DataFrame([{"ticker": "TST", "name": "TST"}]))
    monkeypatch.setattr(us_fetcher, "fetch_us_ohlcv", lambda *a, **kw: _quote("TST", CLOSE))
    monkeypatch.setattr(signal_engine, "scan_market", lambda *a: signal_engine.ScanResult(
        "us", CLOSE, [], 1, anomalies=["TST"]
    ))
    us_job.run("close")
    assert not runner.messages and runner.output.read_text() == "issue_count=1\n"
    assert tracker.SIGNALS_FILE.read_bytes() == prior_ledger
    assert close_checks.inspect_checkout(runner.root).latest == CLOSE
    monkeypatch.setattr(positions, "load_positions", lambda: [])
    us_job.run("notify")
    assert not runner.messages  # no warnings or regular summary when issue_count is zero
    monkeypatch.setenv("US_ISSUE_COUNT", "1")
    us_job.run("notify")
    assert len(runner.messages) == 1 and "데이터 이상" in runner.messages[0]
    us_job.run("close")
    assert len(runner.messages) == 1 and runner.output.read_text() == "issue_count=1\n"


def test_unpriced_holdings_never_produce_sell_or_distribution_alerts(runner, monkeypatch):
    position = SimpleNamespace(ticker="TST", market="us", entry_date=LAST)
    monkeypatch.setattr(positions, "load_positions", lambda: [position])
    monkeypatch.setattr(indicators, "compute_indicators", lambda *a: pytest.fail("no stale calculations"))
    us_job.notify_close(CLOSE, 0)
    assert len(runner.messages) == 1 and "시세 미확인" in runner.messages[0]
    assert "매도" not in runner.messages[0]


def test_existing_sell_and_distribution_warnings_preserved(runner, monkeypatch):
    position = SimpleNamespace(ticker="TST", market="us", entry_date=LAST, entry_price=100.0)
    monkeypatch.setattr(positions, "load_positions", lambda: [position])
    monkeypatch.setattr(indicators, "compute_indicators", lambda data: data)
    monkeypatch.setattr(positions, "evaluate_position", lambda *a: ("test sell", {"current": 95}))
    monkeypatch.setattr(distribution, "check_distribution", lambda *a: "test distribution")
    us_job.notify_close(LAST, 0)
    assert len(runner.messages) == 1
    assert "test sell" in runner.messages[0] and "test distribution" in runner.messages[0]


def test_failed_alert_fails_the_step_without_logging_its_contents(monkeypatch, caplog):
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "TEST-ONLY")
    monkeypatch.setattr(settings, "TELEGRAM_CHAT_ID", "DUMMY-CHAT")

    def reject(*a):
        raise OSError("SYNTHETIC-RESPONSE")

    monkeypatch.setattr(telegram, "_post", reject)
    with pytest.raises(RuntimeError) as error:
        us_job.deliver("SYNTHETIC-CONTENT")
    assert "SYNTHETIC" not in caplog.text + str(error.value)


def test_workflow_only_delivers_after_a_confirmed_push():
    path = Path(__file__).resolve().parents[1] / ".github/workflows/us-close.yml"
    steps = yaml.safe_load(path.read_text())["jobs"]["scan"]["steps"]
    collect = next(s for s in steps if s.get("id") == "collect")
    publish = next(s for s in steps if s.get("id") == "publish")
    notify = next(s for s in steps if s.get("run", "").endswith("us_job.py notify"))
    assert "TELEGRAM" not in str(collect)
    assert publish["run"].index("git push") < publish["run"].index("published=true")
    assert notify["if"] == "steps.publish.outputs.published == 'true'"
    assert steps.index(collect) < steps.index(publish) < steps.index(notify)


def test_bot_response_verified_without_any_network(monkeypatch, caplog):
    import http.client
    from io import BytesIO

    requests = []

    class MockConnection:
        def __init__(self, host, timeout):
            assert host == "api.telegram.org" and timeout > 0

        def request(self, method, path, data, headers):
            assert method == "POST" and path.endswith("/sendMessage")
            requests.append(json.loads(data))

        def getresponse(self):
            response = BytesIO(json.dumps({"ok": len(requests) == 1}).encode())
            response.status = 200
            return response

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", MockConnection)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "TEST-ONLY")
    monkeypatch.setattr(settings, "TELEGRAM_CHAT_ID", "DUMMY-CHAT")
    assert telegram.send_message("SYNTHETIC-CONTENT")
    assert not telegram.send_message("SYNTHETIC-CONTENT")
    assert len(requests) == 2 and requests[0]["disable_web_page_preview"]
    assert all(text not in caplog.text for text in ("SYNTHETIC-CONTENT", "TEST-ONLY", "DUMMY-CHAT"))


@pytest.mark.parametrize(("request_symbol", "expected"), [
    ("aapl", "AAPL"), ("BRK.B", "BRK-B"), ("BTC-USD", None), ("005930", None),
    ("ABC.KQ", None), ("EURUSD", None),
])
def test_manual_analysis_only_requests_us_equity_symbols(runner, monkeypatch, request_symbol, expected):
    from src.commands import analyze_cmd

    seen = []
    path = runner.root.parent / "event.json"
    _put(path, {"client_payload": {"command": "/analyze", "args": [request_symbol]}})
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(path))
    monkeypatch.setattr(analyze_cmd, "analyze", lambda code, publish: seen.append((code, publish)))
    us_job.run("command")
    assert seen == ([] if expected is None else [(expected, False)])
    assert bool(runner.messages) == (expected is None)
