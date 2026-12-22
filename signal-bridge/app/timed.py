"""Timed entries: hold an entry and release it to MT5 at an exact time.

A bar-close alert can't fire before the bar closes, and TradingView then needs
a few seconds to deliver it. When a script knows in advance when it will trade
(a fix, a session open), it can announce the entry early:

    signal=short,symbol=USDJPY,qty=6000,...,strategy=combo-v5,
    execute_at=<epoch s/ms or ISO time>,once=g-20261230

The bridge holds it and sends it at `execute_at`. The script still sends its
normal entry when its own order fills, with the same `once` key and without
`execute_at`. That second message is the confirmation:

- the timed entry traded, or its result isn't known -> the normal one is not
  sent ("covered"), so there is never a second position;
- it never arrived, came too late, or MT5 refused it -> the normal one trades;
- the normal one never comes (the script changed its mind, or its bar is
  missing) -> the timed position is closed after `confirm_within` seconds,
  because no exit alert would ever come for it.

Everything is kept in the database, so a restart in between loses nothing.
"""
import json
import logging
import threading
import time

from . import metrics
from .translate import CLOSE_ACTIONS, normalize_strategy

logger = logging.getLogger(__name__)

STATE_KEY = "timed_entries"
MAX_AHEAD = 3600.0       # refuse to hold an order longer than this
MAX_LATE = 20.0          # release this late at most; after that the normal alert trades
CONFIRM_WITHIN = 300.0   # default wait for the normal alert, counted from the release
REPORT_FRESH = 120.0     # the EA must have reported this recently to be sent a timed order
KEEP = 7 * 86400.0
PRICE_KEYS = ("tv_price", "entry_price", "limit_price", "close_price", "tv_time")
REFUSED = {"failed", "not delivered", "blocked"}


def once_key(parsed):
    """`once=<key>`, made unique per strategy and symbol. None when absent."""
    raw = parsed.get("once")
    if raw is None or str(raw).strip() == "":
        return None
    return "|".join([normalize_strategy(parsed.get("strategy")) or "", str(parsed.get("symbol", "")).upper(),
                     str(raw).strip().lower()[:40]])


class Timed:
    """`dispatch(signal_id, parsed, ea_signal) -> (sent, latency, note)` runs the
    risk guard, records the signal and hands it to MT5. `last_report()` is when
    the EA last reported (epoch seconds or None)."""

    def __init__(self, store, dispatch, last_report, now=time.time):
        self.store, self.dispatch, self.last_report, self.now = store, dispatch, last_report, now
        self.lock = threading.RLock()
        self._wake = threading.Event()
        self.items = self._load()

    # ---- storage ---------------------------------------------------------

    def _load(self):
        if self.store is None:
            return {}
        try:
            rows = self.store._rows("SELECT value FROM state WHERE key=?", (STATE_KEY,))
            return json.loads(rows[0]["value"]) if rows else {}
        except Exception:
            logger.exception("Can't read timed entries; starting without them")
            return {}

    def _save(self):
        old = self.now() - KEEP
        self.items = {k: v for k, v in self.items.items() if v["at"] > old}
        self.store._write("INSERT OR REPLACE INTO state VALUES (?, ?)", (STATE_KEY, json.dumps(self.items)))

    def _try_save(self):
        """For the webhook path, where a storage problem must not stop a trade."""
        try:
            self._save()
        except Exception:
            logger.exception("Timed entries: can't save")

    def _status(self, signal_id):
        rows = self.store._rows("SELECT status FROM signals WHERE signal_id=?", (signal_id,))
        return rows[0]["status"] if rows else None

    # ---- webhook side ----------------------------------------------------

    def schedule(self, signal_id, parsed, ea_signal):
        """Take an entry that carries execute_at. Returns a note for the log.
        Raises ValueError when it can't be held; the normal alert then trades."""
        if self.store is None:
            raise ValueError("timed entry refused: no database to keep it in")
        if ea_signal.get("action") not in ("BUY", "SELL"):
            raise ValueError("execute_at only works on long/short entries")
        key = once_key(parsed)
        if key is None:
            raise ValueError("a timed entry needs once=<key>, repeated on the normal entry alert")
        at = metrics.parse_tv_time(parsed.get("execute_at"))
        if at is None:
            raise ValueError(f"can't read execute_at={parsed.get('execute_at')!r}")
        wait = at - self.now()
        if wait > MAX_AHEAD:
            raise ValueError(f"execute_at is {wait / 60:.0f} minutes ahead; the limit is {MAX_AHEAD / 60:.0f}")
        if wait < -MAX_LATE:
            raise ValueError(f"timed entry arrived {-wait:.0f} s too late; leaving it to the normal alert")
        try:
            confirm = float(parsed.get("confirm_within", CONFIRM_WITHIN))
        except (TypeError, ValueError):
            confirm = CONFIRM_WITHIN
        confirm = min(max(confirm, 30.0), 3600.0)
        with self.lock:
            if key in self.items:
                raise ValueError(f"once={parsed.get('once')} was already used")
            self.items[key] = {"at": at, "state": "held", "signal_id": signal_id, "confirm": confirm,
                               "parsed": {k: v for k, v in parsed.items() if k != "secret"}, "signal": ea_signal}
            try:
                self._save()
            except Exception:
                del self.items[key]
                raise ValueError("timed entry refused: it couldn't be saved") from None
        self._wake.set()
        return f"timed: goes to MT5 at {time.strftime('%H:%M:%S', time.localtime(at))}"

    def covers(self, signal_id, parsed):
        """The normal entry with a `once` key. Returns a note when it must NOT be
        sent, or None when it should trade as usual."""
        key = once_key(parsed)
        if key is None or self.store is None:
            return None
        with self.lock:
            item = self.items.get(key)
            if item is None or item["state"] in ("held", "missed", "cancelled"):
                # Not traded early: the normal entry takes over, and the key is
                # used up so a late or repeated message can't trade it again.
                self.items[key] = {"at": self.now(), "state": "done", "signal_id": signal_id}
                self._try_save()
                return None
            if item["state"] == "sent":
                try:
                    refused = self._status(item["signal_id"]) in REFUSED
                except Exception:   # can't tell: never risk a second position
                    logger.exception("Timed entries: can't read the result")
                    refused = False
                if refused:
                    self.items[key] = {"at": self.now(), "state": "done", "signal_id": signal_id}
                    self._try_save()
                    return None
                item["state"] = "done"
                self._try_save()
                # Measure the early fill against TradingView's own entry price.
                try:
                    self.store.set_tv_price(item["signal_id"], parsed)
                except Exception:
                    logger.exception("Timed entries: can't store TradingView's price")
                return "covered: the timed entry already traded this"
            return f"covered: once={parsed.get('once')} was already used"

    def cancel_for(self, ea_signal):
        """An exit on the symbol also drops entries still waiting for it."""
        if ea_signal.get("action") not in CLOSE_ACTIONS or self.store is None:
            return
        with self.lock:
            hit = [i for i in self.items.values() if i["state"] == "held"
                   and i["signal"].get("symbol") == ea_signal.get("symbol")
                   and ea_signal["action"] in ("CLOSE", "CLOSELONG" if i["signal"]["action"] == "BUY" else "CLOSESHORT")]
            for i in hit:
                i["state"] = "cancelled"
                logger.info(f"Timed entry {i['signal_id']} cancelled: an exit came first")
            if hit:
                self._try_save()
                try:
                    for i in hit:
                        self.store.set_status(i["signal_id"], "cancelled", "an exit came before its time")
                except Exception:
                    logger.exception("Timed entries: can't store the cancellation")

    # ---- the clock -------------------------------------------------------

    def tick(self):
        """Do whatever is due. Returns seconds until the next thing to do."""
        nxt = 5.0
        with self.lock:
            now = self.now()
            for key, item in list(self.items.items()):
                if item["state"] == "held":
                    left = item["at"] - now
                    if left <= 0:
                        self._release(key, item, -left)
                    else:
                        nxt = min(nxt, left)
                elif item["state"] == "sent" and now >= item["sent_at"] + item["confirm"]:
                    self._unconfirmed(item)
        return nxt

    def _release(self, key, item, late):
        seen = self.last_report()
        why = None
        if late > MAX_LATE:
            why = f"missed: {late:.0f} s late (bridge was down?)"
        elif seen is None or self.now() - seen > REPORT_FRESH:
            why = "missed: MT5 isn't reporting"
        if why:
            item["state"] = "missed"
            self._save()
            self.store.set_status(item["signal_id"], "missed", why + "; the normal alert will trade")
            logger.warning(f"Timed entry {key} {why}")
            return
        # Saved before sending: after a crash in between, the worst case is a
        # skipped trade, never a second one.
        item.update(state="sent", sent_at=self.now())
        self._save()
        # The price it was announced at is minutes old: leave TradingView's price
        # empty until the normal alert brings the one to measure against.
        parsed = {k: v for k, v in item["parsed"].items() if k not in PRICE_KEYS}
        sent, _latency, note = self.dispatch(item["signal_id"], parsed, item["signal"])
        logger.info(f"Timed entry {key} released {late * 1000:.0f} ms after its time: {'sent' if sent else 'NOT sent'} {note}")

    def _unconfirmed(self, item):
        item["state"] = "done"
        self._save()
        row = self.store._rows("SELECT order_ticket FROM signals WHERE signal_id=?", (item["signal_id"],))
        ticket = row[0]["order_ticket"] if row else None
        sig = item["signal"]
        side = "buy" if sig["action"] == "BUY" else "sell"

        def ours(p):
            if ticket:
                return str(p.get("ticket")) == str(ticket)
            # The EA's result never arrived: go by symbol, side and strategy tag.
            return (str(p.get("symbol") or "").upper() == sig["symbol"] and p.get("side") == side
                    and sig.get("strategy") and p.get("comment") == sig["strategy"])
        open_now = [p for p in (self.store.ea_status() or {}).get("positions") or [] if ours(p)]
        if not open_now:
            return
        action = "CLOSELONG" if sig["action"] == "BUY" else "CLOSESHORT"
        close = {"action": action, "symbol": sig["symbol"], "size": sig["size"], "close_lots": sig["size"],
                 "sl_pips": 0.0, "tp_pips": 0.0, "comment": "timed entry not confirmed"}
        if sig.get("strategy"):
            close["strategy"] = sig["strategy"]
        logger.warning(f"Timed entry {item['signal_id']} was never confirmed by the strategy; closing it")
        self.dispatch(item["signal_id"] + "-x", {"signal": action.lower(), "reason": "unconfirmed",
                                                 "strategy": sig.get("strategy")}, close)

    def run(self):
        while True:
            try:
                wait = self.tick()
            except Exception:
                logger.exception("Timed entries: error, carrying on")
                wait = 1.0
            self._wake.wait(timeout=max(wait, 0.001))
            self._wake.clear()

    def start(self):
        if self.store is not None:
            threading.Thread(target=self.run, name="timed-entries", daemon=True).start()
