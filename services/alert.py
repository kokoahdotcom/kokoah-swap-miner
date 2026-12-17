"""The services' alerts: what an operator must see soon. Each one is logged with ALERT and, when
KOKOAH_SWAP_ALERT_URL is set, posted to that webhook as JSON: {"content": text} to a Discord webhook,
{"text": text} to a Slack one, and both to any other. It is sent with its own User-Agent (Discord
refuses Python's default one). The URL is a secret: it comes from the environment only, and is
never logged."""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request

from common import log

URL_ENV = "KOKOAH_SWAP_ALERT_URL"
USER_AGENT = "kokoah-swap-alert/1"
MAX_CHARS = 1900  # Discord takes up to 2000 characters


def body(url: str, text: str) -> dict:
    """The JSON the webhook at `url` takes."""
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host in ("discord.com", "discordapp.com") or host.endswith((".discord.com", ".discordapp.com")):
        return {"content": text}
    if host == "hooks.slack.com":
        return {"text": text}
    return {"content": text, "text": text}


def alert(name: str, msg: str) -> None:
    """Logs the alert and posts it to the webhook, if one is set. Never raises."""
    log(name, f"ALERT {msg}")
    url = os.environ.get(URL_ENV)
    if not url:
        return
    try:
        data = json.dumps(body(url, f"[{name}] {msg}"[:MAX_CHARS])).encode()
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
        urllib.request.urlopen(req, timeout=10).close()  # the operator's own webhook
    except Exception as e:  # an alert that cannot be sent must not stop the service
        log(name, f"the alert could not be sent ({type(e).__name__})")
