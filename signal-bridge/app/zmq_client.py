"""ZeroMQ PUSH socket wrapper.

Pattern: this service PUSHes, the MT5 EA PULLs and BINDs. That way MT5 can
restart without breaking this side's connection.

A PUSH socket queues what it can't deliver and hands it over when the other
side returns. That's right for an exit (the position must still be closed) and
wrong for an entry (it would open a trade hours late at another price). So this
module watches whether the EA is attached, and refuses entries while it isn't.
"""
import json
import logging
import threading
import time
from datetime import datetime

import zmq
from zmq.utils.monitor import recv_monitor_message

from . import config
from .translate import ENTRY_ACTIONS

logger = logging.getLogger(__name__)

_context = zmq.Context()
_socket = _context.socket(zmq.PUSH)
_connected = False
_lock = threading.Lock()          # webhook threads and the timed-entry thread share the socket
_attached = threading.Event()     # the EA completed the ZeroMQ handshake and is still there
_watching = False                 # False: attachment unknown, entries are sent as before
attached_at = None                # when the EA last attached (epoch seconds)

ADDRESS = f"tcp://{config.ZMQ_HOST}:{config.ZMQ_PORT}"
ATTACH_WAIT = 1.5    # seconds an entry waits for a reconnect in progress (TradingView gives up at 3)

_DOWN = (zmq.EVENT_DISCONNECTED | zmq.EVENT_CLOSED | zmq.EVENT_CONNECT_RETRIED | zmq.EVENT_HANDSHAKE_FAILED_NO_DETAIL
         | zmq.EVENT_HANDSHAKE_FAILED_PROTOCOL | zmq.EVENT_HANDSHAKE_FAILED_AUTH)


def _watch(monitor):
    global attached_at, _watching
    try:
        while True:
            event = recv_monitor_message(monitor)["event"]
            if event == zmq.EVENT_HANDSHAKE_SUCCEEDED:
                attached_at = time.time()
                _attached.set()
                logger.info("MT5 EA attached")
            elif event & _DOWN and _attached.is_set():
                _attached.clear()
                logger.warning("MT5 EA detached: entries are refused until it's back, exits are kept for it")
    except Exception:
        logger.exception("Can't watch the MT5 connection any more; entries are sent without that check")
        _watching = False


def connect():
    global _connected, _watching
    try:
        _socket.setsockopt(zmq.LINGER, 1000)
        _socket.setsockopt(zmq.SNDHWM, 100)
        _socket.setsockopt(zmq.SNDTIMEO, 1000)
        # Notice a machine that vanished without closing the connection
        # (VM paused or powered off), and don't keep retrying into it.
        _socket.setsockopt(zmq.TCP_KEEPALIVE, 1)
        _socket.setsockopt(zmq.TCP_KEEPALIVE_IDLE, 10)
        _socket.setsockopt(zmq.TCP_KEEPALIVE_INTVL, 5)
        _socket.setsockopt(zmq.TCP_KEEPALIVE_CNT, 3)
        _socket.setsockopt(zmq.TCP_MAXRT, 15000)
        try:
            monitor = _socket.get_monitor_socket(zmq.EVENT_HANDSHAKE_SUCCEEDED | _DOWN)
            _watching = True
            threading.Thread(target=_watch, args=(monitor,), name="mt5-watch", daemon=True).start()
        except Exception:
            logger.exception("Can't watch the MT5 connection; entries are sent without that check")
        _socket.connect(ADDRESS)
        _connected = True
        logger.info(f"ZeroMQ PUSH socket connected to {ADDRESS}")
        return True
    except Exception as exc:
        logger.error(f"ZeroMQ connection failed: {exc}")
        _connected = False
        return False


def is_connected():
    return _connected


def ea_attached():
    """True/False, or None when it can't be told."""
    return _attached.is_set() if _watching else None


def send(signal_data):
    """Returns (success, latency_ms). An entry is refused (never queued) while
    the EA isn't attached; everything else waits for it."""
    start = datetime.now()
    if signal_data.get("action") in ENTRY_ACTIONS and _watching and not _attached.wait(ATTACH_WAIT):
        logger.warning("Entry NOT sent: the MT5 EA isn't attached")
        return False, 0
    try:
        message = json.dumps(signal_data)
        with _lock:
            _socket.send_string(message, zmq.NOBLOCK)
        latency = (datetime.now() - start).total_seconds() * 1000
        logger.info(f"Signal pushed to MT5 in {latency:.3f}ms")
        return True, latency
    except zmq.Again:
        logger.warning("ZMQ send would block -- MT5 may not be connected or buffer is full")
        return False, 0
    except zmq.ZMQError as exc:
        logger.error(f"ZMQ error: {exc}")
        return False, 0
