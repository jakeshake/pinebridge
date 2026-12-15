import json
import time

import pytest

from app import reports, server
from app.dashboard import create_app
from app.guard import Guard, _legs
from app.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "g.db"))


_n = [0]


def _trade(store, strategy, pips, sl_pips=25.0, symbol="USDJPY", side="buy", lots=0.01):
    """A complete entry -> fill -> close with the R the guard should compute:
    USDJPY pip = 0.01, tick 0.001, tick value 0.65 per lot -> 6.5 per pip per lot."""
    _n[0] += 1
    k = _n[0]
    sid, pos = f"e{k}", 1000 + k
    store.record_signal(sid, {"signal": "long" if side == "buy" else "short", "symbol": symbol,
                              "strategy": strategy, "entry_price": 150.0},
                        {"action": "BUY" if side == "buy" else "SELL", "symbol": symbol, "size": lots,
                         "sl_pips": sl_pips, "strategy": strategy})
    store.mark_sent(sid, True)
    reports.handle(store, json.dumps({"type": "ack", "signal_id": sid, "ok": True, "order": pos,
                                      "fill_price": 150.0, "volume": lots, "tick_size": 0.001,
                                      "tick_value": 0.65}))
    sgn = 1 if side == "buy" else -1
    profit = pips * 6.5 * lots
    for d in ({"deal": 2 * k, "order": pos, "entry": "in", "price": 150.0, "profit": 0, "time": k * 10.0},
              {"deal": 2 * k + 1, "order": pos + 50000, "entry": "out", "price": 150.0 + sgn * pips * 0.01,
               "profit": profit, "time": k * 10.0 + 5, "reason": "sl"}):
        reports.handle(store, json.dumps({"type": "deal", "symbol": symbol, "side": side, "position_id": pos,
                                          "volume": lots, "commission": 0, "swap": 0, **d}))


def test_legs():
    assert _legs("USDJPY", 1) == {"USD": 1, "JPY": -1}
    assert _legs("EURJPY.m", -1) == {"EUR": -1, "JPY": 1}
    assert _legs("US30", 1) == {}


def test_r_drawdown_review_then_pause_blocks_entries_only(store):
    g = Guard(store)
    g.update({"enabled": True, "strategy": "kxf", "set": {"review_r": 2, "pause_r": 3}})
    _trade(store, "kxf", 25)          # +1R
    for _ in range(3):
        _trade(store, "kxf", -25)     # -1R each -> drawdown 3R from the +1R peak
    st = {s["strategy"]: s for s in g.status()["strategies"]}["kxf"]
    assert st["equity_r"] == pytest.approx(-2) and st["drawdown_r"] == pytest.approx(3)
    assert st["review"] and st["paused"] and "3R pause" in st["paused_reason"]
    ok, _sig, note = g.check({"action": "BUY", "symbol": "USDJPY", "size": 0.01, "strategy": "kxf"})
    assert not ok and "paused" in note
    assert g.check({"action": "CLOSELONG", "symbol": "USDJPY", "strategy": "kxf"})[0]   # exits pass
    assert g.check({"action": "BUY", "symbol": "USDJPY", "size": 0.01, "strategy": "other"})[0]
    st = {s["strategy"]: s for s in g.update({"strategy": "kxf", "action": "resume"})["strategies"]}["kxf"]
    assert not st["paused"] and st["drawdown_r"] == 0 and st["trades"] == 0
    assert g.check({"action": "BUY", "symbol": "USDJPY", "size": 0.01, "strategy": "kxf"})[0]


def test_guard_off_by_default_never_blocks(store):
    g = Guard(store)
    for _ in range(20):
        _trade(store, "kxf", -25)
    assert g.check({"action": "BUY", "symbol": "USDJPY", "size": 0.01, "strategy": "kxf"})[0]
    assert not {s["strategy"]: s for s in g.status()["strategies"]}["kxf"]["paused"]


def test_no_stop_uses_r_unit_or_counts_as_unknown(store):
    g = Guard(store)
    _trade(store, "nostop", -25, sl_pips=0)
    st = {s["strategy"]: s for s in g.status()["strategies"]}["nostop"]
    assert st["no_r_trades"] == 1 and st["trades"] == 0
    g.update({"strategy": "nostop", "set": {"r_unit_money": 0.8125}})   # 25 pips x 6.5 x 0.01 / 2
    st = {s["strategy"]: s for s in g.status()["strategies"]}["nostop"]
    assert st["equity_r"] == pytest.approx(-2)


def test_overlap_skip_and_half_with_pending_entries(store):
    g = Guard(store)
    g.update({"enabled": True, "strategy": "kxf", "set": {"overlap": "skip", "overlap_ccy": "JPY"}})
    assert g.check({"action": "BUY", "symbol": "USDJPY", "size": 0.02, "strategy": "kxf"})[0]
    # Same bar, before any heartbeat: the approved USDJPY long still counts.
    ok, _s, note = g.check({"action": "BUY", "symbol": "EURJPY", "size": 0.02, "strategy": "kxf"})
    assert not ok and "USDJPY" in note
    assert g.check({"action": "SELL", "symbol": "EURJPY", "size": 0.02, "strategy": "kxf"})[0]  # opposite: fine
    assert g.check({"action": "BUY", "symbol": "USDJPY", "size": 0.02, "strategy": "kxf"})[0]   # own pyramid
    g.update({"strategy": "kxf", "set": {"overlap": "half"}})
    store.add_account({"balance": 1, "equity": 1, "positions": [{"symbol": "GBPJPY", "side": "buy", "volume": 0.02}]})
    g.pending.clear()
    ok, sig, note = g.check({"action": "BUY", "symbol": "CADJPY", "size": 0.02, "strategy": "kxf"})
    assert ok and sig["size"] == 0.01 and "half" in note and "GBPJPY" in note


def test_bad_levers_rejected(store):
    g = Guard(store)
    for bad in ({"overlap": "maybe"}, {"pause_r": -1}, {"review_r": 9, "pause_r": 5}, {"bogus": 1}):
        with pytest.raises(ValueError):
            g.update({"strategy": "kxf", "set": bad})


def test_dashboard_guard_api(store):
    c = create_app(store, password="").test_client()
    assert c.get("/api/guard").get_json()["enabled"] is False
    r = c.post("/api/guard", json={"enabled": True, "strategy": "kxf", "set": {"pause_r": 12}})
    assert r.status_code == 200 and r.get_json()["enabled"] is True
    assert c.post("/api/guard", json={"strategy": "kxf", "set": {"overlap": "x"}}).status_code == 400
    assert c.post("/api/guard", json={"enabled": False}, headers={"Origin": "http://evil.example"}).status_code == 403
    page = c.get("/").data
    assert b"Risk guard" in page


def test_webhook_blocks_paused_strategy(monkeypatch):
    sent = []
    monkeypatch.setattr(server.zmq_client, "send", lambda s: (sent.append(s), (True, 0.1))[1])
    server.guard.update({"enabled": True, "strategy": "pz", "action": "pause"})
    try:
        c = server.app.test_client()
        r = c.post("/webhook?secret=test-secret",
                   data="signal=long,symbol=USDJPY,qty=1000,entry_price=150,sl_price=149.75,strategy=pz")
        assert r.status_code == 200 and r.get_json()["status"] == "blocked" and not sent
        r = c.post("/webhook?secret=test-secret", data="signal=closelong,symbol=USDJPY,strategy=pz")
        assert r.get_json()["status"] == "success" and len(sent) == 1
        rows = server.store.overview()["signals"]
        assert any(s["status"] == "blocked" and "paused" in (s["detail"] or "") for s in rows)
    finally:
        server.guard.update({"enabled": False, "strategy": "pz", "action": "resume"})


def test_hide_is_display_only_and_new_alert_unhides(store):
    g = Guard(store)
    _trade(store, "old", -25)
    _trade(store, "new", 25)
    by = lambda: {s["strategy"]: s for s in g.status()["strategies"]}
    assert not by()["old"]["hidden"]
    time.sleep(0.01)
    assert {s["strategy"]: s for s in g.update({"strategy": "old", "action": "hide"})["strategies"]}["old"]["hidden"]
    # still guarded while hidden
    g.update({"enabled": True, "strategy": "old", "action": "pause"})
    assert not g.check({"action": "BUY", "symbol": "USDJPY", "size": 0.01, "strategy": "old"})[0]
    # a new alert from it brings it back
    time.sleep(0.01)
    store.record_signal("x1", {"signal": "long", "symbol": "USDJPY", "strategy": "old"},
                        {"action": "BUY", "symbol": "USDJPY", "size": 0.01, "strategy": "old"})
    assert not by()["old"]["hidden"]
    g.update({"strategy": "new", "action": "hide"})
    g.update({"strategy": "new", "action": "unhide"})
    assert not by()["new"]["hidden"]
    order = [s["strategy"] for s in g.status()["strategies"]]
    assert order.index("old") < order.index("new")     # most recent alert first
