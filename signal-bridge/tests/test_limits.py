"""Account limits, repeated alerts, and entries that must not fill late."""
import json
import os
import subprocess
import sys
import textwrap
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app import reports, server
from app.dashboard import create_app
from app.limits import Limits, day_start
from app.store import Store

NY = ZoneInfo("America/New_York")
BUY = {"action": "BUY", "symbol": "USDJPY", "size": 0.05}
LONG = "signal=long,symbol=USDJPY,qty=5000,entry_price=151.0,sl_price=150.0,strategy="


def ny(*a):
    return datetime(*a, tzinfo=NY).timestamp()


class Clock:
    t = ny(2026, 12, 28, 20, 0)

    def __call__(self):
        return self.t


@pytest.fixture
def lim(tmp_path):
    clock = Clock()
    x = Limits(Store(str(tmp_path / "l.db")), now=clock)
    x.clock = clock
    return x


def equity(lim, ts, value):
    lim.store._write("INSERT INTO account VALUES (?,?,?,?,?)", (ts, value, value, 0, value))


# ---- the trading day ---------------------------------------------------------------

@pytest.mark.parametrize("now,start", [
    (ny(2026, 12, 28, 16, 59, 59), ny(2026, 12, 27, 17)),
    (ny(2026, 12, 28, 17, 0, 0), ny(2026, 12, 28, 17)),
    (ny(2026, 12, 29, 3, 0), ny(2026, 12, 28, 17)),
    (ny(2026, 7, 1, 18, 0), ny(2026, 7, 1, 17)),
    (ny(2026, 3, 8, 12, 0), ny(2026, 3, 7, 17)),     # clocks went forward that night
    (ny(2026, 11, 1, 12, 0), ny(2026, 10, 31, 17)),  # and back
])
def test_day_starts_at_17_new_york(now, start):
    assert day_start(now) == start


# ---- limits --------------------------------------------------------------------------

def test_defaults_block_nothing(lim):
    assert lim.check({**BUY, "size": 500}) == (True, "")


def test_max_lots_blocks_larger_entries_only(lim):
    lim.update({"set": {"max_lots": 0.2}})
    assert lim.check({**BUY, "size": 0.2})[0]
    assert lim.check({**BUY, "size": 0.1 + 0.1})[0]
    ok, note = lim.check({**BUY, "size": 5})
    assert not ok and "5 lots" in note
    assert not lim.check({"action": "ARM_SHORT", "symbol": "USDJPY", "size": 5})[0]
    assert lim.check({"action": "CLOSE", "symbol": "USDJPY", "size": 5})[0]


def test_stop_all_blocks_entries_until_resumed_and_survives_a_restart(lim):
    lim.update({"action": "stop"})
    assert not lim.check(BUY)[0]
    for a in ("CLOSE", "CLOSELONG", "MODIFY", "CANCEL_LONG"):
        assert lim.check({"action": a, "symbol": "USDJPY"})[0]
    assert not Limits(lim.store, now=lim.clock).check(BUY)[0]
    lim.update({"action": "resume"})
    assert lim.check(BUY)[0]


def test_stop_all_holds_when_the_database_fails(lim, monkeypatch):
    lim.update({"action": "stop"})
    monkeypatch.setattr(lim.store, "_rows", lambda *a: 1 / 0)
    assert not lim.check(BUY)[0]


def test_database_failure_does_not_block_otherwise(lim, monkeypatch):
    lim.update({"set": {"day_loss": 100}})
    monkeypatch.setattr(lim.store, "_rows", lambda *a: 1 / 0)
    assert lim.check(BUY)[0]


def test_daily_loss_blocks_until_the_next_day(lim):
    lim.update({"set": {"day_loss": 100}})
    start = day_start(lim.clock.t)
    equity(lim, start - 20, 10_000)
    equity(lim, start + 60, 9_950)
    assert lim.check(BUY)[0] and lim.status()["day"]["loss"] == 50
    equity(lim, start + 90, 9_900)
    ok, note = lim.check(BUY)
    assert not ok and "daily loss 100.00" in note
    equity(lim, start + 120, 10_200)        # recovered: still blocked today
    assert not lim.check(BUY)[0]
    assert lim.check({"action": "CLOSE", "symbol": "USDJPY"})[0]
    lim.clock.t = start + 86400 + 60
    equity(lim, start + 86400 - 10, 10_200)
    equity(lim, start + 86400 + 30, 10_190)
    assert lim.check(BUY)[0]


def test_resume_restarts_the_daily_count(lim):
    lim.update({"set": {"day_loss": 100}})
    start = day_start(lim.clock.t)
    equity(lim, start + 10, 10_000)
    equity(lim, lim.clock.t - 30, 9_800)
    assert not lim.check(BUY)[0]
    lim.update({"action": "resume"})
    assert lim.check(BUY)[0]
    lim.clock.t += 60
    equity(lim, lim.clock.t - 5, 9_750)
    assert lim.check(BUY)[0]
    equity(lim, lim.clock.t - 1, 9_690)
    assert not lim.check(BUY)[0]


def test_zero_equity_before_login_is_not_a_loss(lim):
    lim.update({"set": {"day_loss": 100}})
    start = day_start(lim.clock.t)
    equity(lim, start + 10, 0)
    equity(lim, start + 40, 10_000)
    equity(lim, start + 70, 0)
    equity(lim, start + 100, 9_990)
    assert lim.check(BUY)[0] and lim.status()["day"]["loss"] == 10


def test_no_account_report_means_unknown_not_blocked(lim):
    lim.update({"set": {"day_loss": 100}})
    assert lim.check(BUY)[0] and lim.status()["day"]["loss"] is None


@pytest.mark.parametrize("body", [{"set": {"max_lots": -1}}, {"set": {"max_lots": "x"}}, {"set": {"nope": 1}},
                                  {"set": {"day_loss": float("nan")}}, {"set": {"repeat_s": 1e9}}, {"action": "boom"}])
def test_bad_settings_refused(lim, body):
    before = lim.status()
    with pytest.raises((ValueError, TypeError)):
        lim.update(body)
    assert lim.status() == before


def test_dashboard_api(tmp_path):
    c = create_app(Store(str(tmp_path / "d.db"))).test_client()
    assert c.get("/api/limits").get_json()["repeat_s"] == 30
    assert c.post("/api/limits", json={"set": {"max_lots": 0.2}}).get_json()["max_lots"] == 0.2
    assert c.post("/api/limits", json={"action": "stop"}).get_json()["blocked"]
    assert c.post("/api/limits", json={"set": {"max_lots": -1}}).status_code == 400
    assert c.post("/api/limits", json={"set": 5}).status_code == 400
    assert c.post("/api/limits", data="x").status_code == 415
    assert c.post("/api/limits", json={"action": "resume"}, headers={"Origin": "http://evil"}).status_code == 403


# ---- repeats, through the webhook ------------------------------------------------------

@pytest.fixture
def hook(monkeypatch):
    sent = []
    monkeypatch.setattr(server.zmq_client, "send", lambda s: (sent.append(s), (True, 0.1))[1])
    monkeypatch.setattr(server.limits, "_seen", {})
    monkeypatch.setattr(reports, "last_report_at", None)
    client = server.app.test_client()

    def post(body):
        return client.post("/webhook?secret=test-secret", data=body).get_json()["status"]
    post.sent = sent
    yield post
    server.limits.update({"set": {"max_lots": 0, "day_loss": 0, "repeat_s": 30}, "action": "resume"})


def test_same_alert_twice_trades_once(hook):
    assert [hook(LONG + "rep1") for _ in range(4)] == ["success"] + ["repeated"] * 3
    assert hook(LONG + "rep2") == "success"
    assert len(hook.sent) == 2


def test_repeat_is_allowed_after_the_window(hook, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(server.limits, "now", lambda: t[0])
    assert hook(LONG + "rep3") == "success"
    t[0] += 29
    assert hook(LONG + "rep3") == "repeated"
    t[0] += 2
    assert hook(LONG + "rep3") == "success"


def test_partial_close_repeats_once_and_full_close_always_passes(hook):
    part = "signal=closelong,symbol=USDJPY,qty=3000,strategy=rep4"
    assert [hook(part), hook(part)] == ["success", "repeated"]
    full = "signal=closelong,symbol=USDJPY,strategy=rep4"
    assert [hook(full), hook(full)] == ["success", "success"]


def test_a_failed_send_can_be_tried_again(hook, monkeypatch):
    ok = server.zmq_client.send
    monkeypatch.setattr(server.zmq_client, "send", lambda s: (False, 0))
    assert hook(LONG + "rep5") == "not delivered"
    monkeypatch.setattr(server.zmq_client, "send", ok)
    assert hook(LONG + "rep5") == "success"


def test_repeat_check_can_be_switched_off(hook):
    server.limits.update({"set": {"repeat_s": 0}})
    assert [hook(LONG + "rep6") for _ in range(2)] == ["success"] * 2


def test_webhook_blocks_oversize_and_stopped(hook):
    server.limits.update({"set": {"max_lots": 0.2}})
    assert hook((LONG + "big").replace("qty=5000", "qty=500000")) == "blocked"
    server.limits.update({"action": "stop"})
    assert hook(LONG + "halt") == "blocked"
    assert hook("signal=close,symbol=USDJPY,strategy=halt") == "success"
    assert [s["action"] for s in hook.sent] == ["CLOSE"]


# ---- MT5 away ------------------------------------------------------------------------------

def test_silent_mt5_gets_no_entries_but_gets_exits(hook, monkeypatch):
    monkeypatch.setattr(reports, "last_report_at", time.time() - 500)
    monkeypatch.setattr(reports, "_gaps", [30.0, 30.0])
    monkeypatch.setattr(server.zmq_client, "ea_attached", lambda: True)   # connected, but frozen
    monkeypatch.setattr(server.zmq_client, "attached_at", None)
    assert hook(LONG + "sil") == "not delivered"
    row = server.store._rows("SELECT status, detail FROM signals WHERE strategy='sil'")[0]
    assert row["status"] == "not delivered" and "no report" in row["detail"]
    assert hook("signal=close,symbol=USDJPY,strategy=sil") == "success"


@pytest.mark.parametrize("age,gaps,attached,silent", [
    (100, [30], None, False), (130, [30], None, True),
    (500, [300], None, False), (1000, [300], None, True),     # HeartbeatSec raised to 300
    (500, [30, 7200], None, True),                             # one long outage doesn't stretch it
    (500, [30], 100, False), (500, [30], 900, True),           # reattached since the last report
])
def test_silence(monkeypatch, age, gaps, attached, silent):
    monkeypatch.setattr(reports, "last_report_at", time.time() - age)
    monkeypatch.setattr(reports, "_gaps", gaps)
    assert bool(reports.silent_for(time.time() - attached if attached else None)) is silent


def test_never_reported_is_not_silent(monkeypatch):
    monkeypatch.setattr(reports, "last_report_at", None)
    assert reports.silent_for() is None


def test_entry_sent_while_mt5_is_down_never_arrives_late():
    """The real sockets, in a process of its own."""
    code = textwrap.dedent("""
        import json, os, socket, time
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        os.environ.update(ZMQ_HOST="127.0.0.1", ZMQ_PORT=str(port))
        import zmq
        from app import zmq_client as z
        def mt5():
            p = zmq.Context.instance().socket(zmq.PULL); p.setsockopt(zmq.RCVTIMEO, 1500)
            p.bind(f"tcp://127.0.0.1:{port}"); return p
        def until(state):
            end = time.time() + 5
            while z.ea_attached() is not state and time.time() < end: time.sleep(0.02)
            assert z.ea_attached() is state
        def got(p):
            out = []
            try:
                while True: out.append(json.loads(p.recv())["n"])
            except zmq.Again: return out
        z.connect()
        assert z.send({"action": "BUY", "n": 1})[0] is False          # MT5 never seen
        p = mt5(); until(True)
        assert z.send({"action": "BUY", "n": 2})[0] is True
        assert got(p) == [2]
        p.close(0); until(False)
        assert z.send({"action": "SELL", "n": 3})[0] is False
        assert z.send({"action": "ARM_LONG", "n": 4})[0] is False
        assert z.send({"action": "CLOSELONG", "n": 5})[0] is True     # an exit waits
        p = mt5(); until(True)
        assert z.send({"action": "BUY", "n": 6})[0] is True
        assert got(p) == [5, 6]
        print("ok")
    """)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                       cwd=os.path.join(os.path.dirname(__file__), ".."))
    assert r.stdout.strip().endswith("ok"), r.stderr[-1500:]


def test_reports_measure_the_heartbeat_interval(tmp_path, monkeypatch):
    monkeypatch.setattr(reports, "_last_heartbeat", None)
    monkeypatch.setattr(reports, "last_report_at", None)
    reports._gaps.clear()
    st = Store(str(tmp_path / "r.db"))
    for _ in range(3):
        reports.handle(st, json.dumps({"type": "account", "balance": 1, "equity": 1}))
    assert len(reports._gaps) == 2
    reports._gaps.clear()
