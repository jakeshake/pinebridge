"""docs/ai-prompt.md must stay true: every sample message in it goes through the
real parser, and the example script may only use fields the bridge knows."""
import os
import re

import pytest

from app import server, translate
from app.parser import parse_alert

DOCS = os.path.join(os.path.dirname(__file__), "..", "..", "docs")
PAGE = open(os.path.join(DOCS, "ai-prompt.md"), encoding="utf-8").read()
PINE = open(os.path.join(DOCS, "examples", "pinebridge-example.pine"), encoding="utf-8").read()
FIELDS = {"signal", "symbol", "strategy", "qty", "entry_price", "sl_price", "tp_price", "reason", "pips"}
SAMPLES = re.findall(r"signal=\w+,[^\s\"]+", PAGE.replace(PINE, ""))

# Built by the example in a TradingView backtest (OANDA, 15m, Dec 2026).
FROM_TRADINGVIEW = [
    ("signal=long,symbol=USDJPY,strategy=example-v1,qty=2000,entry_price=161.836,sl_price=161.750,tp_price=162.007",
     {"action": "BUY", "size": 0.02, "sl_pips": 8.6, "tp_pips": 17.1}),
    ("signal=short,symbol=EURUSD,strategy=example-v1,qty=2000,entry_price=1.15996,sl_price=1.16178,tp_price=1.15632",
     {"action": "SELL", "size": 0.02, "sl_pips": 18.2, "tp_pips": 36.4}),
    ("signal=closelong,symbol=USDJPY,strategy=example-v1,qty=1000,reason=tp1,pips=8.6",
     {"action": "CLOSELONG", "close_lots": 0.01}),
    ("signal=closeshort,symbol=EURUSD,strategy=example-v1,reason=reverse,pips=-7.4", {"action": "CLOSESHORT"}),
]


def test_page_contains_the_example_file():
    assert PINE in PAGE


def test_page_has_a_sample_of_every_kind():
    assert {parse_alert(s)["signal"] for s in SAMPLES} >= {"long", "closelong", "modify"}


@pytest.mark.parametrize("message", SAMPLES)
def test_samples_are_understood(message):
    parsed = parse_alert(message)
    assert set(parsed) <= FIELDS
    ea = translate.translate(parsed)
    assert ea["action"] in translate.VALID_ACTIONS and ea["strategy"] == "my-tag-v1"
    if ea["action"] in translate.ENTRY_ACTIONS:
        assert ea["size"] == 0.02 and ea["sl_pips"] == 50 and ea["tp_pips"] == 100
    if ea["action"] in translate.CLOSE_ACTIONS:
        assert ("close_lots" in ea) == ("qty" in parsed)


@pytest.mark.parametrize("message,expected", FROM_TRADINGVIEW)
def test_messages_built_on_tradingview(message, expected):
    ea = translate.translate(parse_alert(message))
    assert {k: ea[k] for k in expected} == expected
    assert ea["strategy"] == "example-v1"
    if "qty" not in message:
        assert "close_lots" not in ea


def test_example_uses_known_fields_and_signals_only():
    strings = "\n".join(re.findall(r'"([^"]*)"', PINE))
    assert set(re.findall(r"(\w+)=", strings)) == FIELDS
    for signal in re.findall(r'(?:entryMsg|exitMsg)\("(\w+)"', PINE):
        assert signal in translate.ACTION_MAP


def test_every_order_in_the_example_has_a_message():
    calls = re.findall(r"strategy\.(entry|exit|close|close_all)\((.*?)\)\n(?=\S|\n|    strategy|$)", PINE, re.S)
    assert len(calls) == 8
    for kind, args in calls:
        assert ("alert_profit" in args and "alert_loss" in args) if kind == "exit" else "alert_message" in args


def test_the_check_on_the_page_works():
    r = server.app.test_client().post("/test?secret=test-secret", data=SAMPLES[0])
    assert r.status_code == 200 and '"sl_pips"' in r.get_data(as_text=True)
