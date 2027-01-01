"""Send-only Telegram client (Bot API over HTTPS).

No long-polling, no webhook handling here — inbound commands go through the
Cloudflare Worker (Phase 6). Restricted to TELEGRAM_CHAT_ID.
"""

import json
import logging

from config import settings

logger = logging.getLogger(__name__)

MAX_LEN = 4096  # Telegram hard limit per message


def _post(token, body):
    """Keep failure alerts usable if the workflow could not install packages."""
    from http.client import HTTPSConnection
    connection = HTTPSConnection("api.telegram.org", timeout=15)
    try:
        connection.request(
            "POST", f"/bot{token}/sendMessage", json.dumps(body).encode(),
            {"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        return response.status == 200 and json.load(response).get("ok") is True
    finally:
        connection.close()


def send_message(text: str, disable_preview: bool = True) -> bool:
    """Send a message to the owner's chat; split if over the length limit.

    Args:
        text: Message body (plain text; Telegram HTML disabled to avoid
            escaping pitfalls with tickers like <AAPL>).
        disable_preview: Suppress link previews (keeps scan messages compact).

    Returns:
        True if every chunk was accepted; False on any failure (logged, never
        raises — alerts must not crash the pipeline).
    """
    token, chat_id = settings.TELEGRAM_BOT_TOKEN, settings.TELEGRAM_CHAT_ID
    if not token or not chat_id:
        logger.error("telegram: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set — message dropped")
        return False
    ok = True
    chunks = [text[i : i + MAX_LEN] for i in range(0, len(text), MAX_LEN)] or [""]
    for chunk in chunks:
        try:
            body = {"chat_id": chat_id, "text": chunk, "disable_web_page_preview": disable_preview}
            if not _post(token, body):
                logger.error("telegram: message rejected")
                ok = False
        except Exception:
            logger.error("telegram: message delivery failed")
            ok = False
    return ok
