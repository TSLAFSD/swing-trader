"""Checks for the US runner's existing sparse checkout. Never repair state implicitly."""

import json
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq


def _require(ok):
    if not ok:
        raise ValueError("Unverified market or simulation state")


def _read(path):
    _require(path.is_file() and not path.is_symlink())
    return json.loads(path.read_text(encoding="utf-8"))


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


@dataclass
class Archive:
    latest: date
    feed: dict
    sizes: dict[str, int]
    open_ids: set[str]
    closed_ids: set[str]

    def check_successor(self, new, target):
        """An open virtual position must be preserved or accounted for by its exit."""
        _require(new.latest == target and new.feed.get("last_scan_session") == str(target))
        _require(all(new.sizes.get(key, -1) >= n for key, n in self.sizes.items()))
        _require(self.closed_ids <= new.closed_ids)
        _require(self.open_ids <= new.open_ids | new.closed_ids)


def inspect_checkout(root: Path) -> Archive:
    """Validate before the first mutation and again before allowing publication."""
    from exchange_calendars import get_calendar

    prices = sorted((root / "us").glob("[0-9][0-9][0-9][0-9].parquet"))
    _require(prices)
    sizes = {}
    for path in prices:
        _require(not path.is_symlink())
        meta = pq.read_metadata(path)
        _require(meta.num_rows and {"ticker", "date", "open", "high", "low", "close", "volume"} <= set(meta.schema.names))
        sizes[path.name] = meta.num_rows
    latest = max(pq.read_table(prices[-1], columns=["date"]).column("date").to_pylist())
    _require(type(latest) is date and str(latest.year) == prices[-1].stem)
    _require(get_calendar("XNYS").is_session(latest.isoformat()))

    feed = _read(root / "app/feed.json")
    _require(isinstance(feed, dict) and feed.get("schema_version") == 1 and isinstance(feed.get("signals"), list))
    _require(feed.get("last_scan_session", str(latest)) == str(latest))
    breakers = _read(root / "state/circuit_breaker.json")
    _require(isinstance(breakers, dict) and breakers and all(
        isinstance(state, dict) and isinstance(state.get("suspended"), bool) for state in breakers.values()
    ))
    cutoff = _read(root / "state/acceptance_cutoff.json")
    _require(isinstance(cutoff, dict) and _positive(cutoff.get("cutoff")))
    rebuy = _read(root / "state/rebuy.json")
    _require(isinstance(rebuy, dict))
    for removed in rebuy.values():
        date.fromisoformat(removed)

    opened = _read(root / "paper/open.json")
    _require(isinstance(opened, list))
    open_ids = set()
    for row in opened:
        _require(row["trade_id"] and row["ticker"] and row["market"] and _positive(row["entry_price"]))
        _require(_positive(row["entry_fill"]) and row["trade_id"] not in open_ids)
        if row["market"] == "us":
            _require(date.fromisoformat(row["entry_date"]) <= latest)
        open_ids.add(row["trade_id"])

    trades = pd.read_parquet(root / "paper/trades.parquet")
    _require(not trades.empty and {"trade_id", "market", "ticker", "exit_date", "return_pct", "pnl"} <= set(trades))
    _require(trades["trade_id"].notna().all() and trades["trade_id"].is_unique)
    closed_ids = set(trades["trade_id"])
    _require(not (open_ids & closed_ids))
    sizes["paper"] = len(trades)

    signals = pd.read_parquet(root / "signals/signals.parquet")
    _require(not signals.empty and {"market", "ticker", "signal_date", "strategy_id", "price"} <= set(signals))
    sizes["signals"] = len(signals)
    us = signals.loc[signals["market"].eq("us")]
    days = pd.to_datetime(us["signal_date"]).dt.date
    _require(days.notna().all() and days.le(latest).all())
    issued = {}
    for row in us.loc[days.eq(latest)].itertuples():
        key = (row.ticker, row.strategy_id)
        _require(key not in issued and _positive(row.price))
        issued[key] = round(row.price, 2)
    for card in feed["signals"]:
        _require(card["ticker"] and card["strategy_id"] and card["market"])
        if card["market"] == "us":
            day = date.fromisoformat(card["signal_date"])
            _require(day <= latest)
            if day == latest:
                _require(_positive(card["price"]) and issued.get((card["ticker"], card["strategy_id"])) == card["price"])
    return Archive(latest, feed, sizes, open_ids, closed_ids)
