# Build a Pinebridge strategy with AI

Copy the prompt below into Claude, ChatGPT or another AI, describe your
strategy at the end, and it has the rules and a working example for alerts
that Pinebridge understands.

**This makes alerts compatible, not strategies profitable.** Check what the AI
wrote, then run it on a demo account.

1. Copy the whole prompt and fill in the last section.
2. Paste the script into TradingView's Pine Editor and add it to a chart.
3. [Check the messages](#check-before-you-trade), then create the alert.

The prompt matches the current [alert format](tradingview-alert-format.md).
Half-closes need EA v3.9 or later. The example is also a
[separate file](examples/pinebridge-example.pine).

## The prompt

````text
Write (or convert) a TradingView Pine Script v6 STRATEGY whose alerts are
executed by Pinebridge, a bridge that turns TradingView webhooks into MetaTrader 5
orders. Follow these rules exactly. If my request conflicts with a rule, tell me
instead of working around it. Do not invent message fields.

MESSAGE FORMAT
- One line of key=value pairs separated by commas, no spaces around "=" or ",".
- Entry:
  signal=long,symbol=EURUSD,strategy=my-tag-v1,qty=2000,entry_price=1.08500,sl_price=1.08000,tp_price=1.09500
  signal=short is the other side.
- Close part of a position, oldest first:
  signal=closelong,symbol=EURUSD,strategy=my-tag-v1,qty=1000,reason=tp1
- Close everything:
  signal=closelong,symbol=EURUSD,strategy=my-tag-v1,reason=stop
  Use closeshort for a short.
- Move the stop or target of the open position. Send only what changes:
  signal=modify,symbol=EURUSD,strategy=my-tag-v1,sl_price=1.08500

FIELDS
- symbol: syminfo.ticker. It must equal the MT5 symbol name.
- strategy: on every message. Unique per script and per chart, lowercase
  a-z 0-9 . _ - only, at most 16 characters.
- qty: units, not lots (100000 = 1 lot, 1000 = 0.01 lot). Round to 1000.
  A partial close must also be at least 1000.
- entry_price: required whenever sl_price or tp_price is sent on an entry,
  because the distance is measured from it. Use the signal bar's close.
- sl_price, tp_price: absolute prices. Give every entry an sl_price.
- reason: optional on closes, one lowercase word, at most 16 characters.
- pips: optional on closes, for reading only. An estimate; Pinebridge ignores it.
- Never send na or NaN. A misspelled or NaN stop means a trade with NO stop.
- Format prices with format.mintick and quantities as whole numbers.

ORDERS
- Every strategy.entry, strategy.exit, strategy.close and strategy.close_all call
  needs its own alert_message (strategy.exit: alert_profit, alert_loss and, if it
  trails, alert_trailing). An order without one sends an alert that is rejected.
- Never reverse with a single order. Pinebridge does not close the other side
  first, and US accounts do not allow hedging. Close, then enter when flat.
- A close without qty closes EVERY Pinebridge position on that symbol, from every
  strategy. Closes go oldest first, whatever the tag. Tell me if I plan to run
  more than one strategy on a symbol.
- With several exit levels, put qty on the partial ones and leave it off the last
  one. Set the entry's tp_price to the furthest target.
- The broker holds the entry's stop and target. Send the exit message as well; it
  does nothing if the position is already closed.
- An alert with exactly the same text within 30 seconds is dropped as a repeat.
- Decide on closed bars: calc_on_every_tick = false, no lookahead, no repainting.
- Set currency = currency.USD (or my account currency) in strategy().
- Forex pairs only: pip and lot sizes for other markets are not handled.

SECRET AND ALERT SETUP
- Never put a webhook secret in the script or ask me for it.
- End your answer with these steps: create one alert on the strategy; set it to
  "Order fills and alert() function calls"; make the Message exactly
  {{strategy.order.alert_message}} ; put the secret in the webhook URL, as in
  https://my-host/webhook?secret=...
- modify messages are not orders. Send them with alert(message,
  alert.freq_once_per_bar_close). They work with that same alert.

ALSO GIVE ME
- One sample of every message the script can send, with realistic numbers, so I
  can test each one before trading.
- A list of anything in my request you could not do, or had to assume.

WORKING EXAMPLE (copy its message functions and order structure, not its idea)

//@version=6
// Pinebridge example: shows working alert messages, not a profitable strategy.
// EMA cross, ATR stop, half off at the first target, the rest at the second
// target, the stop or an opposite cross.
strategy("Pinebridge example", overlay = true, initial_capital = 10000, currency = currency.USD, default_qty_type = strategy.fixed,
     default_qty_value = 2000, pyramiding = 0, process_orders_on_close = false, calc_on_every_tick = false)

tag     = input.string("example-v1", "Strategy tag (unique, a-z 0-9 . _ -, max 16)")
units   = input.int(2000, "Size in units (1000 = 0.01 lot)", minval = 2000, step = 2000)
fastLen = input.int(20, "Fast EMA", minval = 1)
slowLen = input.int(50, "Slow EMA", minval = 2)
stopAtr = input.float(2.0, "Stop (x ATR)", minval = 0.1, step = 0.1)
tp1R    = input.float(1.0, "First target (x stop distance)", minval = 0.1, step = 0.1)
tp2R    = input.float(2.0, "Second target (x stop distance)", minval = 0.1, step = 0.1)

if barstate.isfirst and syminfo.type != "forex"
    runtime.error("This example sizes and measures pips for forex pairs only.")

// ---- Pinebridge messages ----------------------------------------------------
pip  = str.contains(syminfo.ticker, "JPY") ? 0.01 : 0.0001
half = math.floor(units / 2 / 1000) * 1000   // brokers trade in steps of 1000 units

px(float p) => str.tostring(math.round_to_mintick(p), format.mintick)
base(string signal) => "signal=" + signal + ",symbol=" + syminfo.ticker + ",strategy=" + tag

entryMsg(string signal, float sl, float tp) =>
    base(signal) + ",qty=" + str.tostring(units, "#") + ",entry_price=" + px(close) +
     ",sl_price=" + px(sl) + ",tp_price=" + px(tp)

// qty 0 = close everything Pinebridge holds on this symbol.
exitMsg(string signal, int qty, string reason, float pips) =>
    base(signal) + (qty > 0 ? ",qty=" + str.tostring(qty, "#") : "") + ",reason=" + reason +
     ",pips=" + str.tostring(pips, "0.0")

// ---- signals: all from closed bars --------------------------------------------
fast = ta.ema(close, fastLen)
slow = ta.ema(close, slowLen)
atr  = ta.atr(14)
up   = ta.crossover(fast, slow)
down = ta.crossunder(fast, slow)
flat = strategy.position_size == 0

var float entry = na
var float sl    = na
var float tp1   = na
var float tp2   = na

// Only enter when flat: an entry never closes the other side in MT5.
goLong  = up and flat and not na(atr)
goShort = down and flat and not na(atr)
if goLong or goShort
    dir  = goLong ? 1 : -1
    dist = stopAtr * atr
    entry := close
    sl    := close - dir * dist
    tp1   := close + dir * dist * tp1R
    tp2   := close + dir * dist * tp2R
if goLong
    strategy.entry("Long", strategy.long, qty = units, alert_message = entryMsg("long", sl, tp2))
if goShort
    strategy.entry("Short", strategy.short, qty = units, alert_message = entryMsg("short", sl, tp2))

// ---- exits: every order call carries its own message ----------------------------
avg    = flat ? entry : strategy.position_avg_price
lSl    = (sl - avg) / pip
lTp1   = (tp1 - avg) / pip
lTp2   = (tp2 - avg) / pip
if goLong or strategy.position_size > 0
    strategy.exit("L half", "Long", qty = half, limit = tp1, stop = sl,
         alert_profit = exitMsg("closelong", half, "tp1", lTp1), alert_loss = exitMsg("closelong", half, "stop", lSl))
    strategy.exit("L rest", "Long", limit = tp2, stop = sl,
         alert_profit = exitMsg("closelong", 0, "tp2", lTp2), alert_loss = exitMsg("closelong", 0, "stop", lSl))
if goShort or strategy.position_size < 0
    strategy.exit("S half", "Short", qty = half, limit = tp1, stop = sl,
         alert_profit = exitMsg("closeshort", half, "tp1", -lTp1), alert_loss = exitMsg("closeshort", half, "stop", -lSl))
    strategy.exit("S rest", "Short", limit = tp2, stop = sl,
         alert_profit = exitMsg("closeshort", 0, "tp2", -lTp2), alert_loss = exitMsg("closeshort", 0, "stop", -lSl))
if strategy.position_size > 0 and down
    strategy.close("Long", alert_message = exitMsg("closelong", 0, "reverse", (close - avg) / pip))
if strategy.position_size < 0 and up
    strategy.close("Short", alert_message = exitMsg("closeshort", 0, "reverse", (avg - close) / pip))

plot(fast, "Fast EMA", color.teal)
plot(slow, "Slow EMA", color.orange)

MY STRATEGY
- What it should do, or the script to convert:
- Pair and timeframe:
- Size in units:
- Stop, targets, and any partial close:
- Strategy tag:
````

## Check before you trade

Send each sample message to the bridge's test route. It reads the message
and shows the result, and trades nothing:

```bash
curl -X POST "https://your-tunnel-hostname/test?secret=YOUR_SECRET" \
  -d "signal=long,symbol=EURUSD,strategy=my-tag-v1,qty=2000,entry_price=1.08500,sl_price=1.08000,tp_price=1.09500"
```

In the answer, check that:

- `action` is right: `BUY`, `SELL`, `CLOSELONG`, `CLOSESHORT` or `MODIFY`.
- `size` is the lots you expect. 2,000 units is `0.02`.
- `sl_pips` is **not 0** on an entry. 0 means no stop.
- a partial close has `close_lots`, and a full close doesn't.

Then run it on a demo account, and compare the first trades on the
[dashboard](dashboard.md) with TradingView's list of trades.

## Not in the prompt

[Timed entries](tradingview-alert-format.md#timed-entries) and
[resting limit orders](tradingview-alert-format.md#resting-limit-orders) need
more care. If you want them, paste that section after the prompt.
