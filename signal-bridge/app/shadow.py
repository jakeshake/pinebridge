"""Shadow scoring: show each entry alert to an external model and record its
answer, without ever touching the trade.

Set SHADOW_URL to a service that accepts a JSON POST and replies
{"score": <number>, "model": "<name>"}. The call runs on a background thread
after the order has been handed over, so a slow, broken or missing scorer can
neither delay nor change a trade. Errors are stored next to the signal.
"""
import json
import logging
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import config, translate

logger = logging.getLogger(__name__)
_SECRET_KEYS = {"secret", "key", "token", "password"}


class Shadow:
    def __init__(self, store, url=None, token=None, timeout=None):
        self.store = store
        self.url = config.SHADOW_URL if url is None else url
        self.token = config.SHADOW_TOKEN if token is None else token
        self.timeout = config.SHADOW_TIMEOUT_S if timeout is None else timeout
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="shadow")

    @property
    def enabled(self):
        return bool(self.url and self.store is not None)

    def submit(self, signal_id, parsed, ea_signal):
        """Queue one entry for scoring; returns at once."""
        if not self.enabled or ea_signal.get("action") not in translate.ENTRY_ACTIONS:
            return False
        fields = {k: v for k, v in parsed.items() if str(k).lower() not in _SECRET_KEYS}
        payload = {
            "signal_id": signal_id, "received_at": time.time(), "strategy": ea_signal.get("strategy"),
            "symbol": ea_signal.get("symbol"), "action": ea_signal.get("action"),
            "size": ea_signal.get("size"), "sl_pips": ea_signal.get("sl_pips"), "fields": fields,
        }
        self._pool.submit(self._run, signal_id, payload)
        return True

    def _run(self, signal_id, payload):
        body = json.dumps(payload, default=str)
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        t0 = time.time()
        score = model = error = None
        try:
            req = urllib.request.Request(self.url, data=body.encode(), headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                reply = json.loads(r.read(65536).decode("utf-8", "replace"))
            score = float(reply["score"])
            model = str(reply.get("model", ""))[:60] or None
        except Exception as exc:  # never let the scorer's problems reach the trade
            error = f"{type(exc).__name__}: {exc}"[:200]
            logger.warning(f"shadow scorer failed for {signal_id}: {error}")
        try:
            self.store.record_shadow(signal_id, score, model, round((time.time() - t0) * 1000, 1), error, body)
        except Exception as exc:
            logger.warning(f"shadow record failed for {signal_id}: {exc}")
