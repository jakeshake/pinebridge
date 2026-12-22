"""Timed entries: announced early, released on time, never doubled."""
import threading
import time

import pytest

from app import reports, server
from app.parser import parse_alert
from app.store import Store
from app.timed import Timed
from app.translate import translate

EARLY = ("signal=short,symbol=USDJPY,strategy=combo-v5,qty=6000,entry_price=161.500,sl_price=162.000,"
         "once=G-20261230,execute_at={at}")
NORMAL = ("signal=short,symbol=USDJPY,strategy=combo-v5,qty=6000,entry_price=161.450,sl_price=161.950,"
          "once=g-20261230,tv_price=161.450")


class Rig:
    """A bridge without Flask or MT5, on a clock we move by hand."""

    def __init__(self, path):
        self.path, self.t, self.sent, self.report_age, self.outcome = path, 1_800_000_000.0, [], 5.0, None
        self.store = Store(path)
        self.n = 0
        self.boot()

    def boot(self):
        self.timed = Timed(self.store, self.dispatch,
                           lambda: None if self.report_age is None else self.t - self.report_age, now=lambda: self.t)

    def dispatch(self, sid, parsed, sig):
        self.store.record_signal(sid, parsed, sig, "received")
        self.sent.append((self.t, sid, sig))
        self.store.mark_sent(sid, True)
        if self.outcome == "ok":
            self.ack(sid)
        elif self.outcome == "fail":
            self.store.apply_ack({"signal_id": sid, "ok": False, "detail": "spread"})
        return True, 0.1, ""

    def ack(self, sid, ticket=77):
        self.store.apply_ack({"signal_id": sid, "ok": True, "order": ticket, "fill_price": 161.48, "volume": 0.06})

    def alert(self, body, **kw):
        """What the webhook does with an entry. Returns 'held', 'covered' or 'sent'."""
        self.n += 1
        sid, p = f"s{self.n}", parse_alert(body.format(**kw))
        sig = translate(p)
        if "execute_at" in p:
            self.store.record_signal(sid, p, sig, "held")
            self.timed.schedule(sid, p, sig)
            return "held"
        if self.timed.covers(sid, p):
            return "covered"
        self.timed.cancel_for(sig)
        self.dispatch(sid, p, sig)
        return "sent"

    def go(self, seconds, step=0.5):
        end = self.t + seconds
        while self.t < end:
            self.t += step
            self.timed.tick()

    def heartbeat(self, tickets):
        self.store.add_account({"balance": 1, "equity": 1, "positions": [
            {"ticket": t, "symbol": "USDJPY", "side": "sell", "volume": 0.06, "comment": "combo-v5"} for t in tickets]})


@pytest.fixture
def rig(tmp_path):
    return Rig(str(tmp_path / "t.db"))


def status(rig, sid):
    return rig.store._rows("SELECT * FROM signals WHERE signal_id=?", (sid,))[0]


@pytest.mark.parametrize("ms", [1, 1000])
def test_released_on_time_and_normal_alert_covered(rig, ms):
    rig.outcome, start = "ok", rig.t
    at = int((start + 270) * ms)
    assert rig.alert(EARLY, at=at) == "held"
    rig.go(269)
    assert not rig.sent
    rig.go(2)
    assert len(rig.sent) == 1 and rig.sent[0][0] == start + 270
    assert rig.sent[0][2]["sl_pips"] == pytest.approx(50) and rig.sent[0][2]["size"] == pytest.approx(0.06)
    rig.go(33)
    assert rig.alert(NORMAL) == "covered"
    rig.heartbeat([77])
    rig.go(1000)
    assert len(rig.sent) == 1                               # confirmed: no safety close
    assert status(rig, "s1")["tv_price"] == 161.45          # measured against TradingView's entry
    assert rig.alert(NORMAL) == "covered"                   # a repeated delivery changes nothing


def test_refused_by_mt5_lets_the_normal_alert_trade_once(rig):
    rig.outcome = "fail"
    rig.alert(EARLY, at=rig.t + 270)
    rig.go(300)
    rig.outcome = "ok"
    assert rig.alert(NORMAL) == "sent"
    assert rig.alert(NORMAL) == "covered"


def test_unknown_result_never_doubles(rig):
    rig.alert(EARLY, at=rig.t + 270)     # sent, no ack
    rig.go(300)
    assert rig.alert(NORMAL) == "covered"


def test_early_alert_never_came(rig):
    at = rig.t + 270
    rig.go(300)
    assert rig.alert(NORMAL) == "sent"
    with pytest.raises(ValueError, match="too late"):
        rig.alert(EARLY, at=at)
    assert len(rig.sent) == 1


def test_early_alert_after_the_normal_one_is_refused(rig):
    assert rig.alert(NORMAL) == "sent"
    with pytest.raises(ValueError, match="already used"):
        rig.alert(EARLY, at=rig.t + 10)


def test_slightly_late_early_alert_still_goes(rig):
    rig.alert(EARLY, at=rig.t - 15)
    rig.timed.tick()
    assert len(rig.sent) == 1


@pytest.mark.parametrize("body", [
    EARLY.replace("once=G-20261230,", ""), EARLY.replace("{at}", "soon"), EARLY.replace("{at}", "1800007200"),
])
def test_bad_timed_entries_refused(rig, body):
    with pytest.raises(ValueError):
        rig.alert(body, at=rig.t + 60)
    rig.go(400)
    assert not rig.sent


def test_never_confirmed_is_closed_once(rig):
    rig.outcome = "ok"
    rig.alert(EARLY, at=rig.t + 270)
    rig.go(280)
    rig.heartbeat([77])
    rig.go(285)
    assert len(rig.sent) == 1
    rig.go(20)
    assert len(rig.sent) == 2
    close = rig.sent[1][2]
    assert close["action"] == "CLOSESHORT" and close["close_lots"] == pytest.approx(0.06)
    rig.go(1000)
    assert len(rig.sent) == 2
    assert rig.alert(NORMAL) == "covered"                   # far too late to start now


def test_never_confirmed_but_already_stopped_out(rig):
    rig.outcome = "ok"
    rig.alert(EARLY, at=rig.t + 270)
    rig.go(280)
    rig.heartbeat([99])                                     # someone else's position
    rig.go(400)
    assert len(rig.sent) == 1


def test_mt5_silent_leaves_it_to_the_normal_alert(rig):
    rig.report_age = 500
    rig.alert(EARLY, at=rig.t + 270)
    rig.go(300)
    assert not rig.sent and status(rig, "s1")["status"] == "missed"
    assert rig.alert(NORMAL) == "sent"


def test_restart_while_held(rig):
    start = rig.t
    rig.alert(EARLY, at=start + 270)
    rig.go(100)
    rig.boot()
    rig.go(200)
    assert [round(s[0] - start) for s in rig.sent] == [270]


def test_restart_across_the_moment(rig):
    rig.alert(EARLY, at=rig.t + 270)
    rig.t += 295
    rig.boot()
    rig.timed.tick()
    assert not rig.sent and status(rig, "s1")["status"] == "missed"
    assert rig.alert(NORMAL) == "sent"


def test_restart_after_release_still_covers(rig):
    rig.outcome = "ok"
    rig.alert(EARLY, at=rig.t + 270)
    rig.go(275)
    rig.boot()
    assert rig.alert(NORMAL) == "covered" and len(rig.sent) == 1


def test_exit_cancels_a_held_entry(rig):
    rig.alert(EARLY, at=rig.t + 270)
    rig.timed.cancel_for({"action": "CLOSELONG", "symbol": "USDJPY"})
    rig.timed.cancel_for({"action": "CLOSESHORT", "symbol": "EURUSD"})
    assert next(iter(rig.timed.items.values()))["state"] == "held"
    rig.timed.cancel_for({"action": "CLOSESHORT", "symbol": "USDJPY"})
    rig.go(300)
    assert not rig.sent


def test_entries_without_the_new_fields_are_untouched(rig):
    plain = "signal=short,symbol=USDJPY,strategy=combo-v4,qty=6000,entry_price=161.5,sl_price=162"
    assert rig.alert(plain) == rig.alert(plain) == "sent"
    assert not rig.timed.items


def test_storage_failure_does_not_block_the_normal_entry(rig, monkeypatch):
    monkeypatch.setattr(rig.store, "_write", lambda *a: (_ for _ in ()).throw(RuntimeError("disk full")))
    assert rig.timed.covers("x", parse_alert(NORMAL)) is None


def test_through_the_webhook_on_the_real_clock(monkeypatch):
    got, hit = [], threading.Event()
    monkeypatch.setattr(server.zmq_client, "send", lambda s: (got.append((time.time(), s)), hit.set(), (True, 0.1))[2])
    monkeypatch.setattr(reports, "last_report_at", time.time())
    server.timed.start()
    c = server.app.test_client()
    post = lambda body: c.post("/webhook?secret=test-secret", data=body).get_json()["status"]   # noqa: E731
    at = time.time() + 1.5
    body = EARLY.replace("G-2026", "web-2026")
    assert post(body.format(at=int(at * 1000))) == "held" and not got
    assert hit.wait(4)
    assert abs(got[0][0] - at) < 0.1
    assert "execute_at" not in got[0][1] and got[0][1]["action"] == "SELL"
    assert post(NORMAL.replace("g-2026", "web-2026")) == "covered" and len(got) == 1
    assert post("signal=closeshort,symbol=USDJPY,qty=3000,strategy=combo-v5") == "success" and len(got) == 2
    assert post(body.format(at=int(at - 300))) == "error" and len(got) == 2
    o = server.store.overview(server.store.filters(None, None, "combo-v5"))
    assert {"covered", "sent", "rejected"} <= {s["status"] for s in o["signals"]}


def test_paused_strategy_is_not_released(monkeypatch):
    got = []
    monkeypatch.setattr(server.zmq_client, "send", lambda s: (got.append(s), (True, 0.1))[1])
    monkeypatch.setattr(reports, "last_report_at", time.time())
    server.guard.update({"enabled": True, "strategy": "combo-v5", "action": "pause"})
    try:
        c = server.app.test_client()
        r = c.post("/webhook?secret=test-secret", data=EARLY.replace("G-2026", "gp-2026").format(at=int(time.time())))
        assert r.get_json()["status"] == "held"
        server.timed.tick()
        r = c.post("/webhook?secret=test-secret", data=NORMAL.replace("g-2026", "gp-2026"))
        assert r.get_json()["status"] == "blocked" and not got
    finally:
        server.guard.update({"enabled": False, "strategy": "combo-v5", "action": "resume"})
