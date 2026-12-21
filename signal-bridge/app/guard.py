"""Risk guard: optional per-strategy limits checked before an entry reaches MT5.

Off until you switch it on in the dashboard (Risk guard panel). Everything it
knows comes from the trade record Pinebridge already keeps: the EA's deal
reports (so broker SL/TP closes count), the stop each entry asked for, and the
EA's heartbeat of open positions.

Per strategy:

- **Drawdown in R.** A closed trade's R is its net PnL divided by the money it
  risked: the entry's stop distance x pip value x lots. Entries without a stop
  use the strategy's "R unit" (money) instead, or are left out and counted as
  "no R". At *review R* of drawdown from the peak the panel flags the strategy
  (it keeps trading). At *pause R* new entries are blocked until you press
  Resume. Exits, modifies and cancels always go through.
- **Same-direction exposure.** With *overlap* set to skip or half, an entry
  that would add same-direction exposure to a currency that an open Pinebridge
  position already carries (long USDJPY and long EURJPY are both short JPY) is
  skipped, or sent at half size. Adding to the same symbol is the strategy's own
  pyramid and always goes through. *Currency* limits the check to one currency.
- **Low-volatility alert.** If the strategy's stop is a fixed multiple of ATR,
  set *stop = N x ATR*. The panel then estimates ATR from the last 60 entries
  per symbol and flags it when the median falls below *ATR alert* pips. Alert
  only: it never blocks.
"""
import json
import logging
import re
import statistics
import threading
import time

from .translate import ENTRY_ACTIONS, UNTAGGED, normalize_strategy

logger = logging.getLogger(__name__)

STATE_KEY = "guard"
LEVERS = {   # name: (default, type)
    "review_r": (10.0, float),
    "pause_r": (13.0, float),
    "r_unit_money": (0.0, float),
    "overlap": ("off", str),        # off | skip | half
    "overlap_ccy": ("", str),       # "" = any currency, or e.g. "JPY"
    "stop_atr": (0.0, float),       # 0 = no ATR alert
    "atr_alert": (0.0, float),
}
OVERLAP_MODES = ("off", "skip", "half")
PENDING_TTL = 120.0      # seconds an approved entry counts as open before the heartbeat shows it
STATS_TTL = 3.0


def _legs(symbol, side):
    """{currency: +1 long / -1 short} for a 6-letter pair like USDJPY or EURUSD.m."""
    letters = re.sub(r"[^A-Z]", "", str(symbol).upper())
    if len(letters) < 6:
        return {}
    base, quote = letters[:3], letters[3:6]
    return {base: side, quote: -side}


def _clean_levers(raw):
    out = {}
    for k, v in (raw or {}).items():
        if k not in LEVERS:
            raise ValueError(f"unknown setting: {k}")
        default, typ = LEVERS[k]
        if typ is float:
            v = float(v)
            if v < 0 or v != v:
                raise ValueError(f"{k} must be 0 or more")
        else:
            v = str(v).strip().lower() if k == "overlap" else str(v).strip().upper()[:3]
            if k == "overlap" and v not in OVERLAP_MODES:
                raise ValueError(f"overlap must be one of {', '.join(OVERLAP_MODES)}")
        out[k] = v
    if out.get("pause_r") and out.get("review_r") and out["review_r"] > out["pause_r"]:
        raise ValueError("review R must not be above pause R")
    return out


class Guard:
    def __init__(self, store):
        self.store = store
        self.lock = threading.RLock()
        self.pending = []          # (time, symbol, side) approved but not yet in a heartbeat
        self._stats_cache = (0.0, None)

    # ---- settings ------------------------------------------------------------

    def settings(self):
        rows = self.store._rows("SELECT value FROM state WHERE key=?", (STATE_KEY,))
        s = json.loads(rows[0]["value"]) if rows else {}
        s.setdefault("enabled", False)
        s.setdefault("defaults", {k: d for k, (d, _t) in LEVERS.items()})
        s.setdefault("strategies", {})
        return s

    def _save(self, s):
        self.store._write("INSERT OR REPLACE INTO state VALUES (?, ?)", (STATE_KEY, json.dumps(s)))
        self._stats_cache = (0.0, None)

    def levers_for(self, s, tag):
        own = s["strategies"].get(tag, {})
        return {k: own.get(k, s["defaults"].get(k, d)) for k, (d, _t) in LEVERS.items()}

    def update(self, body):
        """Dashboard changes: {"enabled": bool} | {"defaults": {...}} |
        {"strategy": tag, "set": {...}} | {"strategy": tag, "action": "pause"|"resume"|"reset"}."""
        with self.lock:
            s = self.settings()
            if "enabled" in body:
                s["enabled"] = bool(body["enabled"])
                logger.warning(f"Risk guard {'ENABLED' if s['enabled'] else 'disabled'} from the dashboard")
            if "defaults" in body:
                s["defaults"].update(_clean_levers(body["defaults"]))
            tag = body.get("strategy")
            if tag is not None:
                tag = normalize_strategy(tag) or UNTAGGED
                st = s["strategies"].setdefault(tag, {})
                if "set" in body:
                    st.update(_clean_levers(body["set"]))
                action = body.get("action")
                if action == "pause":
                    st.update(paused=True, paused_reason="paused by hand", paused_at=time.time())
                elif action in ("resume", "reset"):
                    # Resume also restarts the drawdown count, otherwise the
                    # next small loss would pause it again straight away.
                    st.update(paused=False, paused_reason="", review=False, since=time.time())
                elif action == "hide":
                    # Display only: a hidden strategy is still guarded, and it
                    # shows again by itself if it sends a new alert.
                    st["hidden_at"] = time.time()
                elif action == "unhide":
                    st.pop("hidden_at", None)
                elif action is not None:
                    raise ValueError("action must be pause, resume, reset, hide or unhide")
            self._save(s)
            return self.status()

    # ---- R accounting ----------------------------------------------------------

    def _trade_r(self):
        """Closed trades per strategy with their R, oldest first (cached briefly)."""
        now = time.time()
        # Recompute when a deal or signal arrives, and at most every STATS_TTL otherwise.
        key = tuple(self.store._rows("SELECT (SELECT COUNT(*) FROM deals) d, (SELECT COUNT(*) FROM signals) s")[0].values())
        at, cached = self._stats_cache
        if cached is not None and cached[0] == key and now - at < STATS_TTL:
            return cached[1]
        sig = {r["signal_id"]: r for r in self.store._rows(
            "SELECT signal_id, sl_pips, tick_size, tick_value, pip_size, fill_volume, volume, symbol"
            " FROM signals WHERE action IN ('BUY','SELL','ARM_LONG','ARM_SHORT')")}
        s = self.settings()
        out = {}
        for t in self.store.positions():
            if not t["closed"]:
                continue
            tag = t["strategy"]
            e = sig.get(t["entry_signal_id"]) or {}
            risk = None
            if e.get("sl_pips") and e.get("tick_size") and e.get("tick_value") and e.get("pip_size"):
                per_pip_lot = e["tick_value"] / e["tick_size"] * e["pip_size"]
                risk = e["sl_pips"] * per_pip_lot * (t["lots"] or e.get("fill_volume") or e.get("volume") or 0)
            if not risk:
                unit = self.levers_for(s, tag)["r_unit_money"]
                risk = unit or None
            out.setdefault(tag, []).append({
                "closed_at": t["closed_at"] or 0, "net_pnl": t["net_pnl"],
                "r": t["net_pnl"] / risk if risk else None, "symbol": t["symbol"],
            })
        for v in out.values():
            v.sort(key=lambda x: x["closed_at"])
        self._stats_cache = (now, (key, out))
        return out

    def _atr_medians(self, tag, stop_atr):
        if not stop_atr:
            return {}
        rows = self.store._rows(
            "SELECT symbol, sl_pips FROM signals WHERE strategy=? AND action IN ('BUY','SELL')"
            " AND sl_pips > 0 ORDER BY received_at DESC LIMIT 600", (tag,))
        by = {}
        for r in rows:
            lst = by.setdefault(r["symbol"], [])
            if len(lst) < 60:
                lst.append(r["sl_pips"] / stop_atr)
        return {k: round(statistics.median(v), 1) for k, v in by.items() if len(v) >= 10}

    def _strategy_status(self, s, tag, trades):
        lv = self.levers_for(s, tag)
        st = s["strategies"].get(tag, {})
        since = st.get("since", 0)
        eq = peak = 0.0
        n = unknown = 0
        for t in trades:
            if t["closed_at"] < since:
                continue
            if t["r"] is None:
                unknown += 1
                continue
            n += 1
            eq += t["r"]
            peak = max(peak, eq)
        atr = self._atr_medians(tag, lv["stop_atr"])
        low = sorted(k for k, v in atr.items() if lv["atr_alert"] and v < lv["atr_alert"])
        return {
            "strategy": tag, "levers": lv, "trades": n, "no_r_trades": unknown,
            "equity_r": round(eq, 2), "drawdown_r": round(peak - eq, 2),
            "paused": bool(st.get("paused")), "paused_reason": st.get("paused_reason", ""),
            "review": bool(st.get("review")), "since": since or None,
            "atr_median": atr, "low_vol": low,
        }

    def _evaluate(self, s):
        """Apply review/pause transitions. Returns per-strategy status."""
        trades = self._trade_r()
        last = {r["strategy"]: r["t"] for r in self.store._rows(
            "SELECT strategy, MAX(received_at) t FROM signals WHERE strategy IS NOT NULL GROUP BY strategy")}
        tags = set(trades) | set(s["strategies"]) | set(last)
        changed = False
        out = []
        for tag in sorted(tags):
            stt = self._strategy_status(s, tag, trades.get(tag, []))
            lv, st = stt["levers"], s["strategies"].setdefault(tag, {})
            dd = stt["drawdown_r"]
            if s["enabled"] and lv["pause_r"] and dd >= lv["pause_r"] and not st.get("paused"):
                st.update(paused=True, paused_at=time.time(),
                          paused_reason=f"drawdown {dd:.1f}R reached the {lv['pause_r']:g}R pause level")
                logger.warning(f"Risk guard PAUSED {tag}: {st['paused_reason']}")
                changed = True
            if s["enabled"] and lv["review_r"] and dd >= lv["review_r"] and not st.get("review"):
                st["review"] = True
                logger.warning(f"Risk guard REVIEW {tag}: drawdown {dd:.1f}R")
                changed = True
            stt.update(paused=bool(st.get("paused")), paused_reason=st.get("paused_reason", ""),
                       review=bool(st.get("review")), last_signal=last.get(tag),
                       hidden=bool(st.get("hidden_at")) and (last.get(tag) or 0) <= st["hidden_at"])
            out.append(stt)
        # Most recently active first; strategies that never sent an alert last.
        out.sort(key=lambda x: -(x["last_signal"] or 0))
        if changed:
            self._save(s)
        return out

    def status(self):
        with self.lock:
            s = self.settings()
            return {"enabled": s["enabled"], "defaults": s["defaults"], "strategies": self._evaluate(s),
                    "open_exposure": self._exposure(), "levers": list(LEVERS), "overlap_modes": OVERLAP_MODES}

    # ---- exposure ---------------------------------------------------------------

    def _open(self):
        """(symbol, side) of open Pinebridge positions plus entries approved moments ago."""
        ea = self.store.ea_status() or {}
        seen_at = ea.get("seen_at") or 0
        now = time.time()
        held = [(str(p.get("symbol") or "").upper(), 1 if p.get("side") == "buy" else -1)
                for p in ea.get("positions") or []]
        # Keep a pending entry until a heartbeat newer than it has had time to include it.
        self.pending = [p for p in self.pending if now - p[0] < PENDING_TTL and seen_at < p[0] + 5]
        return held + [(sym, side) for _t, sym, side in self.pending]

    def _exposure(self):
        tot = {}
        for sym, side in self._open():
            for c, sgn in _legs(sym, side).items():
                tot[c] = tot.get(c, 0) + sgn
        return {c: v for c, v in sorted(tot.items()) if v}

    # ---- the gate ---------------------------------------------------------------

    def check(self, ea_signal):
        """Called for every translated signal before it goes to MT5.
        Returns (send: bool, ea_signal, note). Never raises."""
        try:
            return self._check(ea_signal)
        except Exception:
            logger.exception("Risk guard error; letting the signal through")
            return True, ea_signal, ""

    def _check(self, ea_signal):
        action = ea_signal.get("action")
        if action not in ENTRY_ACTIONS:
            return True, ea_signal, ""
        with self.lock:
            s = self.settings()
            if not s["enabled"]:
                return True, ea_signal, ""
            tag = ea_signal.get("strategy") or UNTAGGED
            status = {x["strategy"]: x for x in self._evaluate(s)}.get(tag)
            lv = self.levers_for(s, tag)
            if status and status["paused"]:
                return False, ea_signal, f"risk guard: {tag} paused ({status['paused_reason']})"
            symbol = str(ea_signal.get("symbol") or "").upper()
            side = 1 if action in ("BUY", "ARM_LONG") else -1
            note = ""
            if lv["overlap"] != "off":
                mine = _legs(symbol, side)
                if lv["overlap_ccy"]:
                    mine = {c: v for c, v in mine.items() if c == lv["overlap_ccy"]}
                clash = sorted({osym for osym, oside in self._open() if osym != symbol
                                for c, v in _legs(osym, oside).items() if mine.get(c) == v})
                if clash:
                    what = f"same-direction exposure with {', '.join(clash)}"
                    if lv["overlap"] == "skip":
                        return False, ea_signal, f"risk guard: skipped, {what}"
                    size = ea_signal.get("size")
                    if size:
                        ea_signal = {**ea_signal, "size": max(0.01, round(float(size) / 2, 2))}
                    note = f"risk guard: half size, {what}"
            if action in ("BUY", "SELL"):
                self.pending.append((time.time(), symbol, side))
            return True, ea_signal, note


_instances = {}
_instances_lock = threading.Lock()


def for_store(store):
    """One Guard per store, shared by the webhook and the dashboard threads."""
    with _instances_lock:
        g = _instances.get(id(store))
        if g is None or g.store is not store:
            g = _instances[id(store)] = Guard(store)
        return g
