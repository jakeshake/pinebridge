"""Account limits: checks on the account as a whole, next to the per-strategy
risk guard and independent of its on/off switch. 0 turns a limit off.

- **Stop all new entries.** One button. Blocks every entry until you resume.
- **Max lots.** An entry larger than this is blocked, not cut down: a size that
  far off means something is wrong with the alert.
- **Daily loss.** Blocks new entries once equity has fallen this much (account
  currency) since the day began. The day runs from 17:00 to 17:00 New York, the
  forex day. Read from the EA's heartbeats, so floating losses count, and so
  does a dip nobody was watching.
- **Repeats.** The same alert, word for word, within this many seconds is not
  sent again. TradingView resends an alert up to three times, five seconds
  apart, when it gets a server error, even if the first one got through.

Exits always go through. The one exception is a repeated *partial* close, which
would close a second part of the position.
"""
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from .translate import ENTRY_ACTIONS

logger = logging.getLogger(__name__)

STATE_KEY = "limits"
DEFAULTS = {"max_lots": 0.0, "day_loss": 0.0, "repeat_s": 30.0}
CEILING = {"max_lots": 1e6, "day_loss": 1e12, "repeat_s": 3600.0}
NEAR = 900.0       # a heartbeat at most this long before the day began still gives its opening equity

try:
    from zoneinfo import ZoneInfo
    NEW_YORK = ZoneInfo("America/New_York")
except Exception:   # no time zone data: 22:00 UTC, right in winter and an hour late in summer
    NEW_YORK = None


def day_start(now):
    """Epoch seconds of the last 17:00 New York."""
    tz = NEW_YORK or timezone(timedelta(hours=-5))
    local = datetime.fromtimestamp(now, tz)
    start = local.replace(hour=17, minute=0, second=0, microsecond=0)
    if local < start:
        start = (start - timedelta(days=1)).replace(hour=17)
    return start.timestamp()


class Limits:
    def __init__(self, store, now=time.time):
        self.store, self.now = store, now
        self.lock = threading.RLock()
        self._seen = {}            # alert text -> when it was sent
        self._last = None          # last settings read, for when the database can't be

    # ---- settings ------------------------------------------------------------

    def settings(self):
        s = {}
        if self.store is not None:
            rows = self.store._rows("SELECT value FROM state WHERE key=?", (STATE_KEY,))
            s = json.loads(rows[0]["value"]) if rows else {}
        self._last = {**DEFAULTS, "stopped": False, "stopped_at": None, "resumed_at": None, **s}
        return dict(self._last)

    def update(self, body):
        """{"set": {"max_lots": 0.2, ...}} and/or {"action": "stop"|"resume"}."""
        with self.lock:
            s = self.settings()
            for k, v in (body.get("set") or {}).items():
                if k not in DEFAULTS:
                    raise ValueError(f"unknown setting: {k}")
                v = float(v)
                if not 0 <= v <= CEILING[k]:
                    raise ValueError(f"{k} must be between 0 and {CEILING[k]:g}")
                s[k] = v
            action = body.get("action")
            if action == "stop":
                s.update(stopped=True, stopped_at=self.now())
                logger.warning("Account limits: ALL NEW ENTRIES STOPPED from the dashboard")
            elif action == "resume":
                # Also restarts today's loss count, or the limit would stop
                # everything again at once.
                s.update(stopped=False, stopped_at=None, resumed_at=self.now())
                logger.warning("Account limits: new entries resumed from the dashboard")
            elif action is not None:
                raise ValueError("action must be stop or resume")
            self.store._write("INSERT OR REPLACE INTO state VALUES (?, ?)", (STATE_KEY, json.dumps(s)))
            self._last = s
            return self.status()

    # ---- today's result --------------------------------------------------------

    def _day(self, s):
        """{"since", "start_equity", "lowest", "now", "loss"}: loss is the
        deepest fall below the opening equity so far (0 when never below).
        Values are None when MT5 has reported nothing since the day began."""
        now = self.now()
        since = max(day_start(now), s.get("resumed_at") or 0)
        # MT5 reports 0 until it has logged in to the broker: not a loss.
        q = "SELECT equity FROM account WHERE equity > 0 AND ts "
        first = (self.store._rows(q + "BETWEEN ? AND ? ORDER BY ts DESC LIMIT 1", (since - NEAR, since))
                 or self.store._rows(q + "> ? ORDER BY ts LIMIT 1", (since,)))
        low = self.store._rows("SELECT MIN(equity) e FROM account WHERE equity > 0 AND ts > ?", (since,))[0]["e"]
        last = self.store._rows(q + "> ? ORDER BY ts DESC LIMIT 1", (since,))
        start = first[0]["equity"] if first else None
        known = start is not None and low is not None
        return {"since": since, "start_equity": start, "lowest": low,
                "now": last[0]["equity"] if last else None,
                "loss": round(max(0.0, start - low), 2) if known else None}

    def _why_blocked(self, s, day):
        if s["stopped"]:
            return "all new entries are stopped"
        if s["day_loss"] and day and day["loss"] is not None and day["loss"] >= s["day_loss"]:
            return f"daily loss {day['loss']:.2f} reached the {s['day_loss']:g} limit"
        return ""

    def status(self):
        with self.lock:
            s = self.settings()
            day = self._day(s) if self.store is not None else None
            return {**s, "day": day, "blocked": self._why_blocked(s, day)}

    # ---- the gate ----------------------------------------------------------------

    def check(self, ea_signal):
        """(send, note) for every signal on its way to MT5. Never raises."""
        if ea_signal.get("action") not in ENTRY_ACTIONS:
            return True, ""
        try:
            with self.lock:
                s = self.settings()
                size = float(ea_signal.get("size") or 0)
                if s["max_lots"] and size > s["max_lots"] + 1e-9:
                    return False, f"account limit: {size:g} lots is over the {s['max_lots']:g} lot maximum"
                day = self._day(s) if s["day_loss"] and not s["stopped"] else None
                why = self._why_blocked(s, day)
                return (False, f"account limit: {why}") if why else (True, "")
        except Exception:
            if self._last and self._last["stopped"]:
                logger.exception("Account limits error; entries stay stopped")
                return False, "account limit: all new entries are stopped"
            logger.exception("Account limits error; letting the signal through")
            return True, ""

    # ---- repeats -------------------------------------------------------------------

    def claim(self, parsed, ea_signal):
        """Take this alert's text. Returns (key, note): a note means it was sent
        moments ago and must not be sent again. Call release(key) if it then
        doesn't reach MT5, so that a genuine second try isn't lost."""
        if ea_signal.get("action") not in ENTRY_ACTIONS and "close_lots" not in ea_signal:
            return None, ""
        try:
            with self.lock:
                window = (self._last or self.settings())["repeat_s"]
                if not window:
                    return None, ""
                now = self.now()
                self._seen = {k: t for k, t in self._seen.items() if 0 <= now - t < window}
                key = json.dumps({k: v for k, v in parsed.items() if k != "secret"}, sort_keys=True, default=str)
                if key in self._seen:
                    return None, f"repeat of an alert sent {now - self._seen[key]:.0f} s ago"
                self._seen[key] = now
                return key, ""
        except Exception:
            logger.exception("Repeat check error; letting the signal through")
            return None, ""

    def release(self, key):
        if key is not None:
            with self.lock:
                self._seen.pop(key, None)


_instances = {}
_instances_lock = threading.Lock()


def for_store(store):
    """One Limits per store, shared by the webhook and the dashboard threads."""
    with _instances_lock:
        found = _instances.get(id(store))
        if found is None or found.store is not store:
            found = _instances[id(store)] = Limits(store)
        return found
