"""US Gap Guard (spec §11.1): pre-market price re-check of the morning's signals.

Re-checks prices only — NEVER recomputes signals. No US signals that morning
= no message (this job is exempt from the health-check rule).
"""

import logging
from datetime import date

import pandas as pd

from config import settings
from src.backtest.tracker import load_signals

logger = logging.getLogger(__name__)


def _latest_price(ticker: str) -> float | None:
    """Best-available current quote (pre/post market when exposed)."""
    try:
        import yfinance as yf

        info = yf.Ticker(ticker).fast_info
        for attr in ("pre_market_price", "post_market_price", "last_price"):
            value = getattr(info, attr, None)
            if value:
                return float(value)
    except Exception:
        logger.exception("gap guard: quote failed for %s", ticker)
    return None


def _premarket_price(ticker):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import math
    import yfinance as yf

    eastern = ZoneInfo("America/New_York")
    try:
        bars = yf.Ticker(ticker).history(period="1d", interval="1m", prepost=True, auto_adjust=False)
        now = datetime.now(eastern)
        stamp = bars.index[-1].to_pydatetime()
        if stamp.utcoffset() is None:
            return None
        when = stamp.astimezone(eastern)
        price = float(bars["Close"].iloc[-1])
        if (when.date() == now.date() and when <= now and 4 <= when.hour and
                (when.hour, when.minute) < (9, 30) and math.isfinite(price) and price > 0):
            return price
    except Exception:
        pass
    return None


def check_us_gaps(today: date | None = None, *, published: set[tuple[str, str]] | None = None) -> list[dict]:
    """Compare this morning's US BUY signals against current quotes.

    Returns:
        Items for messages.gap_guard_message(); empty list = send nothing.
    """
    today = today or date.today()
    signals = load_signals()
    if signals.empty:
        return []
    todays = signals[
        (signals["market"] == "us")
        & (pd.to_datetime(signals["signal_date"]).dt.date >= today)
    ]
    # The us-close scan stamps the previous US trading day's date; also accept
    # signals logged within the last calendar day.
    if published is not None:
        todays = todays[pd.to_datetime(todays["signal_date"]).dt.date == today]
        todays = todays.loc[[(t, strategy) in published for t, strategy in
                             zip(todays["ticker"], todays["strategy_id"])]]
    elif todays.empty:
        recent_cut = pd.Timestamp(today) - pd.Timedelta(days=1)
        todays = signals[
            (signals["market"] == "us")
            & (pd.to_datetime(signals["signal_date"]) >= recent_cut)
        ]
    items: list[dict] = []
    threshold = settings.GAP_ALERT_PCT
    prices = {}
    for _, row in todays.iterrows():
        ticker = row["ticker"]
        if ticker not in prices:
            prices[ticker] = _premarket_price(ticker) if published is not None else _latest_price(ticker)
        current = prices[ticker]
        if current is None:
            continue
        sig_price = float(row["price"])
        gap = (current / sig_price - 1) * 100
        # U4: judgments unified on the ENTRY ZONE (signal price ~ zone top).
        zone_top = row.get("entry_zone_top")
        zone_top = float(zone_top) if pd.notna(zone_top) else sig_price * (1 + threshold / 100)
        item = {
            "ticker": row["ticker"],
            "signal_price": sig_price,
            "current_price": current,
            "gap_pct": gap,
            "threshold": threshold,
            "zone_top": zone_top,
            "above_zone": current > zone_top,
        }
        if item["above_zone"]:
            # Re-anchor the signal's risk distances to the live quote (§11.1).
            ratio = current / sig_price
            stop = row.get("stop_loss")
            target = row.get("take_profit")
            item["new_stop"] = round(float(stop) * ratio, 2) if pd.notna(stop) else round(current * 0.95, 2)
            item["new_target"] = round(float(target) * ratio, 2) if pd.notna(target) else None
        items.append(item)
    return items
