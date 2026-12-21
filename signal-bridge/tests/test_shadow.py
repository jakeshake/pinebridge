import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app import reports
from app.dashboard import create_app
from app.shadow import Shadow
from app.store import Store
from tests.test_guard import _trade


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "s.db"))


@pytest.fixture
def scorer():
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((body, self.headers.get("Authorization")))
            out = json.dumps({"score": 0.37, "model": "test-v1"}).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/score", seen
    srv.shutdown()


def _wait(cond, t=5):
    end = time.time() + t
    while time.time() < end and not cond():
        time.sleep(0.05)
    return cond()


def test_entry_is_scored_and_stored_without_secret(store, scorer):
    url, seen = scorer
    sh = Shadow(store, url=url, token="tok", timeout=2)
    store.record_signal("a1", {"signal": "long", "symbol": "EURJPY"}, {"action": "BUY", "symbol": "EURJPY"})
    assert sh.submit("a1", {"signal": "long", "f": "1;2;3", "secret": "x"},
                     {"action": "BUY", "symbol": "EURJPY", "size": 0.01, "sl_pips": 10, "strategy": "g"})
    assert _wait(lambda: store._rows("SELECT * FROM shadow_scores"))
    row = store._rows("SELECT * FROM shadow_scores")[0]
    assert row["score"] == pytest.approx(0.37) and row["model"] == "test-v1" and row["error"] is None
    body, auth = seen[0]
    assert auth == "Bearer tok" and body["fields"]["f"] == "1;2;3" and "secret" not in body["fields"]


def test_exits_are_not_scored(store, scorer):
    sh = Shadow(store, url=scorer[0])
    assert not sh.submit("a2", {}, {"action": "CLOSELONG", "symbol": "EURJPY"})


def test_dead_scorer_is_recorded_not_raised(store):
    sh = Shadow(store, url="http://127.0.0.1:9/none", timeout=0.5)
    assert sh.submit("a3", {"signal": "long"}, {"action": "SELL", "symbol": "EURJPY"})   # returns at once
    assert _wait(lambda: store._rows("SELECT * FROM shadow_scores"))
    row = store._rows("SELECT * FROM shadow_scores")[0]
    assert row["score"] is None and row["error"]


def test_off_by_default(store):
    assert not Shadow(store, url="").submit("a4", {}, {"action": "BUY"})


def test_feed_joins_score_features_and_outcome(store):
    _trade(store, "g", 12.0, symbol="EURJPY")
    sid = store._rows("SELECT signal_id FROM signals WHERE strategy='g' ORDER BY received_at DESC")[0]["signal_id"]
    store.record_shadow(sid, 0.61, "m", 5.0, None, json.dumps({"fields": {"f": "1;2"}}))
    c = create_app(store).test_client()
    r = c.get("/api/feed").get_json()
    t = [x for x in r["trades"] if x["entry_signal_id"] == sid][0]
    assert t["score"] == pytest.approx(0.61) and t["features"] == {"f": "1;2"} and t["pips"] is not None
    assert r["scores"][0]["signal_id"] == sid
    assert c.get("/api/feed?since=" + str(time.time() + 10)).get_json()["trades"] == []
    assert c.get("/api/feed?since=abc").status_code == 400
