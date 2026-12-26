#!/usr/bin/env python3
"""Pinebridge bridge: TradingView webhook -> MT5 over ZeroMQ.

Architecture:
    TradingView Alert -> POST /webhook -> Flask -> ZeroMQ PUSH -> MT5 EA (PULL)
"""
import hmac
import logging
import os
import sys
import time
import uuid
from logging.handlers import TimedRotatingFileHandler

from flask import Flask, jsonify, request

from . import config, reports, translate, zmq_client
from .store import Store
from .parser import parse_alert


def setup_logging():
    formatter = logging.Formatter(
        "[%(asctime)s] %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    logger = logging.getLogger()
    logger.setLevel(config.LOG_LEVEL)
    logger.addHandler(console_handler)

    # Host-mounted log dirs (e.g. Unraid appdata, owned by nobody:users) are
    # often not writable by this container's non-root user; don't die over it.
    try:
        os.makedirs(config.LOG_DIR, exist_ok=True)
        file_handler = TimedRotatingFileHandler(
            os.path.join(config.LOG_DIR, "webhook.log"),
            when="midnight",
            interval=1,
            backupCount=30,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except OSError as exc:
        logger.warning(f"File logging disabled ({config.LOG_DIR} not writable: {exc}); logging to console only")

    return logger


logger = setup_logging()

config.load_or_create_secret()
problems = config.validate()
for problem in problems:
    logger.error(f"CONFIG ERROR: {problem}")
if problems:
    logger.error("Refusing to start with invalid configuration. See errors above.")
    sys.exit(1)

def _open_store():
    try:
        os.makedirs(config.DATA_DIR, exist_ok=True)
        store = Store(config.DB_PATH)
        store.prune(config.RETENTION_DAYS)
        return store
    except Exception as exc:
        logger.warning(f"Dashboard storage disabled ({config.DB_PATH}: {exc}); trading is unaffected")
        return None


store = _open_store()

from .guard import for_store  # noqa: E402

guard = for_store(store) if store is not None else None
from .limits import for_store as limits_for_store  # noqa: E402

limits = limits_for_store(store)
from .shadow import Shadow  # noqa: E402

shadow = Shadow(store)
from .timed import Timed  # noqa: E402


def _store_call(method, *args, **kwargs):
    """Storage is for the dashboard only: never let it break a trade."""
    if store is None:
        return
    try:
        getattr(store, method)(*args, **kwargs)
    except Exception:
        logger.exception(f"Dashboard storage error in {method}")


app = Flask(__name__)
logging.getLogger("werkzeug").setLevel(logging.WARNING)

zmq_client.connect()


def _raw_body():
    # request.data is empty for form-encoded bodies (curl -d's default), so
    # read the raw bytes whatever the Content-Type is.
    return request.get_data()


def _redact(text):
    if config.WEBHOOK_SECRET:
        text = text.replace(config.WEBHOOK_SECRET, "<secret>")
    return text


def _without_secret(parsed_data):
    return {k: v for k, v in parsed_data.items() if k != "secret"}


def _secret_ok(parsed_data):
    """Accepts the secret either in the alert body (`secret=...`) or in the
    webhook URL (`/webhook?secret=...`). The URL form is the only one that
    works for Pine `alert()` calls: TradingView sends their message exactly
    as the script built it, so nothing can be appended in the alert dialog."""
    if not config.REQUIRE_SECRET:
        return True
    supplied = str(parsed_data.get("secret", "")) or request.args.get("secret", "")
    return hmac.compare_digest(supplied.encode(), config.WEBHOOK_SECRET.encode())


def _mt5_away():
    """Why an entry must not be sent now, or "" when MT5 is there. An order that
    waits for MT5 would fill late, at a price the strategy never saw."""
    if zmq_client.ea_attached() is False:
        return "MT5 isn't connected"
    silent = reports.silent_for(zmq_client.attached_at)
    return f"MT5 has sent no report for {silent:.0f} s" if silent else ""


def _dispatch(signal_id, parsed, ea_signal):
    """Limits, risk guard, record, send to MT5. Returns (sent, latency_ms, note);
    sent is None when a limit or the guard blocked it, False when MT5 wasn't there."""
    send_it, note = limits.check(ea_signal)
    checked = ea_signal
    if send_it:
        send_it, checked, note = guard.check(ea_signal) if guard else (True, ea_signal, "")
    if not send_it:
        logger.warning(f"BLOCKED - {note} (signal {signal_id})")
        _store_call("record_signal", signal_id, parsed, checked, "blocked", note)
        return None, 0, note
    if note:
        logger.warning(f"{note} (signal {signal_id})")
        ea_signal.update(checked)   # e.g. half size
    ea_signal["signal_id"] = signal_id
    _store_call("record_signal", signal_id, parsed, ea_signal, "received", note)
    is_entry = ea_signal.get("action") in translate.ENTRY_ACTIONS
    silent = is_entry and reports.silent_for(zmq_client.attached_at)
    success, latency = (False, 0) if silent else zmq_client.send(ea_signal)
    _store_call("mark_sent", signal_id, success)
    if is_entry and not success:
        note = f"{_mt5_away() or 'MT5 did not take it'}; entry dropped so it can't fill late"
        logger.warning(f"NOT SENT - {note} (signal {signal_id})")
        _store_call("set_status", signal_id, "not delivered", note)
        return False, 0, note
    shadow.submit(signal_id, parsed, ea_signal)  # observe only, background
    logger.info(f"{'OK' if success else 'BUFFERED'} - ZMQ latency: {latency:.3f}ms (signal {signal_id})")
    return success, latency, note


timed = Timed(store, _dispatch, lambda: reports.last_report_at)


@app.route("/health", methods=["GET"])
def health_check():
    # Public (reachable through the tunnel): booleans and ages only, never
    # account data -- that lives on the LAN-only dashboard port.
    ea = None
    if store is not None:
        try:
            ea = store.ea_status()
        except Exception:
            ea = None
    last = reports.last_report_at
    return jsonify(
        {
            "status": "healthy",
            "zmq_address": zmq_client.ADDRESS,
            "zmq_connected": zmq_client.is_connected(),
            "ea_attached": zmq_client.ea_attached(),
            "ea_last_report_seconds_ago": round(time.time() - last, 1) if last else None,
            "broker_connected": ea.get("connected") if ea else None,
            "algo_trading_allowed": (ea.get("terminal_trade_allowed") and ea.get("ea_trade_allowed"))
            if ea else None,
        }
    )


@app.route("/webhook", methods=["POST"])
def webhook():
    raw_data = _raw_body()
    logger.info("=" * 60)
    logger.info(f"Webhook received. Raw: {_redact(raw_data.decode('utf-8', 'replace'))}")

    if b"{{" in raw_data:
        # TradingView only fills {{...}} placeholders for order-fill alerts
        # on a strategy; anywhere else they arrive literally.
        logger.error("Rejected alert: it contains an unfilled {{...}} placeholder. " + translate.NOT_A_SIGNAL_HINT)
        return jsonify({"status": "error", "message": translate.NOT_A_SIGNAL_HINT}), 400

    try:
        parsed_data = parse_alert(raw_data)
    except Exception as exc:
        logger.error(f"Parse error: {exc}")
        return jsonify({"status": "error", "message": f"Parse error: {exc}"}), 400

    if not _secret_ok(parsed_data):
        logger.warning("Rejected webhook: missing or invalid secret")
        return jsonify({"status": "error", "message": "Invalid or missing secret"}), 401

    signal_id = uuid.uuid4().hex[:12]
    try:
        ea_signal = translate.translate(parsed_data)
    except ValueError as exc:
        logger.error(f"Translate error: {exc}")
        _store_call("record_signal", signal_id, _without_secret(parsed_data), None, "rejected", str(exc))
        return jsonify({"status": "error", "message": str(exc)}), 400
    ea_signal["signal_id"] = signal_id

    logger.info(f"Signal: {translate.describe(ea_signal)}")

    if ea_signal["action"] not in translate.VALID_ACTIONS:
        logger.error(f"Invalid action: {ea_signal['action']}")
        _store_call("record_signal", signal_id, _without_secret(parsed_data), ea_signal, "rejected",
                    f"Invalid action: {ea_signal['action']}")
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"Invalid action: {ea_signal['action']}. "
                    f"Valid: {sorted(translate.VALID_ACTIONS)}",
                }
            ),
            400,
        )

    if "execute_at" in parsed_data:
        # Announced early: held here and sent at that moment (see timed.py).
        # Recorded first, so a release that is due at once finds its row.
        _store_call("record_signal", signal_id, _without_secret(parsed_data), ea_signal, "held", "")
        try:
            note = timed.schedule(signal_id, parsed_data, ea_signal)
        except ValueError as exc:
            logger.warning(f"Timed entry not held: {exc}")
            _store_call("record_signal", signal_id, _without_secret(parsed_data), None, "rejected", str(exc))
            return jsonify({"status": "error", "message": str(exc)}), 400
        logger.info(f"HELD - {note} (signal {signal_id})")
        return jsonify({"status": "held", "message": note, "signal": ea_signal})

    if ea_signal["action"] in translate.ENTRY_ACTIONS:
        note = timed.covers(signal_id, parsed_data)
        if note:
            logger.info(f"NOT SENT - {note} (signal {signal_id})")
            _store_call("record_signal", signal_id, _without_secret(parsed_data), ea_signal, "covered", note)
            return jsonify({"status": "covered", "message": note, "signal": ea_signal})
    claimed, note = limits.claim(parsed_data, ea_signal)
    if note:
        logger.warning(f"NOT SENT - {note} (signal {signal_id})")
        _store_call("record_signal", signal_id, _without_secret(parsed_data), ea_signal, "repeated", note)
        return jsonify({"status": "repeated", "message": note, "signal": ea_signal})
    timed.cancel_for(ea_signal)

    success, latency, guard_note = _dispatch(signal_id, _without_secret(parsed_data), ea_signal)
    if not success:
        limits.release(claimed)
    if success is None:
        return jsonify({"status": "blocked", "message": guard_note, "signal": ea_signal})
    if not success and ea_signal["action"] in translate.ENTRY_ACTIONS:
        return jsonify({"status": "not delivered", "message": guard_note, "signal": ea_signal})
    logger.info("=" * 60)

    return jsonify(
        {
            "status": "success" if success else "buffered",
            "signal": ea_signal,
            "zmq_latency_ms": round(latency, 3),
        }
    )


@app.route("/test", methods=["GET", "POST"])
def test_endpoint():
    if request.method == "GET":
        return jsonify(
            {
                "status": "ready",
                "zmq_address": zmq_client.ADDRESS,
                "zmq_connected": zmq_client.is_connected(),
                "supported_signals": {
                    "entry": ["long", "short", "buy", "sell"],
                    "exit": [
                        "closelong",
                        "closeshort",
                        "closealllong",
                        "closeallshort",
                        "close",
                        "closeall",
                        "exitlong",
                        "exitshort",
                        "exit",
                    ],
                    "modify": ["modify"],
                    "limit_orders": ["armlong", "armshort", "cancellong", "cancelshort"],
                },
                "example": (
                    "signal=long,symbol=EURUSD,qty=100000,entry_price=1.0850,"
                    "sl_price=1.0800,tp_price=1.0950,secret=YOUR_SECRET"
                ),
            }
        )

    raw_data = _raw_body()
    send_it = request.args.get("send", "0") == "1"

    try:
        parsed = parse_alert(raw_data)
        if not _secret_ok(parsed):
            return jsonify({"status": "error", "message": "Invalid or missing secret"}), 401
        translated = translate.translate(parsed)

        zmq_result = None
        if send_it:
            success, latency = zmq_client.send(translated)
            zmq_result = {"sent": success, "latency_ms": latency}

        return jsonify(
            {"status": "success", "parsed": _without_secret(parsed), "translated": translated, "zmq": zmq_result}
        )
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400


def _log_tradingview_setup():
    source = config.SECRET_SOURCE
    if source == "generated":
        logger.info(f"Generated a webhook secret and saved it to {config.SECRET_FILE}")
    elif source == "ephemeral":
        logger.warning(
            f"Generated a webhook secret but couldn't save it to {config.SECRET_FILE}; "
            "it will CHANGE on every restart and break your TradingView alerts. "
            "Map a writable /config path or set WEBHOOK_SECRET."
        )
    elif source == "file":
        logger.info(f"Webhook secret loaded from {config.SECRET_FILE}")
    # The full secret is printed only on the start that created it, so it
    # can be copied from the first log; afterwards read it from the file.
    show = source in ("generated", "ephemeral")
    logger.info("TradingView alert setup:")
    logger.info(f"  Webhook URL: {config.webhook_url(show)}")
    if not show and config.REQUIRE_SECRET:
        where = config.SECRET_FILE if source == "file" else "the WEBHOOK_SECRET setting"
        logger.info(f"  (your secret is in {where})")
    if not config.PUBLIC_URL:
        logger.info("  Set PUBLIC_URL to your tunnel's https address to print the exact URL.")
    logger.info("  Message:     {{strategy.order.alert_message}}")
    logger.info('  Condition:   your strategy, "Order fills and alert() function calls"')


def _start_dashboard():
    """The dashboard is optional: if its ports are busy, log it and keep the
    webhook running rather than taking trading down with it."""
    if store is None:
        return
    if config.REPORT_PORT:
        reports.start(store, config.REPORT_PORT)
    if config.DASHBOARD_PORT:
        import threading

        from werkzeug.serving import make_server

        from .dashboard import create_app

        try:
            server = make_server(config.FLASK_HOST, config.DASHBOARD_PORT, create_app(store), threaded=True)
        except (OSError, SystemExit) as exc:  # werkzeug sys.exit()s on a busy port
            logger.error(f"Dashboard disabled: can't listen on port {config.DASHBOARD_PORT} ({exc!r}); "
                         "the webhook keeps working")
            return
        threading.Thread(target=server.serve_forever, name="dashboard", daemon=True).start()
        logger.info(
            f"Dashboard: http://<this-server>:{config.DASHBOARD_PORT}/ (LAN only -- "
            f"{'password protected' if config.DASHBOARD_PASSWORD else 'no password set'})"
        )


def main():
    logger.info("=" * 60)
    logger.info("Pinebridge bridge: TradingView alerts -> MT5")
    logger.info(f"Flask:  http://{config.FLASK_HOST}:{config.FLASK_PORT}")
    logger.info(f"ZeroMQ: {zmq_client.ADDRESS} (PUSH -> MT5 PULL)")
    logger.info(f"Webhook secret required: {config.REQUIRE_SECRET}")
    _log_tradingview_setup()
    _start_dashboard()
    timed.start()
    logger.info("=" * 60)
    app.run(host=config.FLASK_HOST, port=config.FLASK_PORT, threaded=True, debug=False)


if __name__ == "__main__":
    main()
