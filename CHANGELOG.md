# Changelog

## Unreleased

- Shadow scoring: set `SHADOW_URL` and each entry alert is also sent to an outside model, whose score is stored and never changes the trade. New read-only `/api/feed` for a model container. See [docs/shadow-scoring.md](docs/shadow-scoring.md).

- New [AI prompt](docs/ai-prompt.md) and [example strategy](docs/examples/pinebridge-example.pine) for writing Pine scripts whose alerts work with Pinebridge.

### Order safety

- **An entry no longer fills late.** While MT5 was closed or restarting, ZeroMQ
  kept entry orders and delivered them when it came back, minutes or hours
  later. The bridge now sees whether the EA is attached and drops an entry when
  it isn't, or when MT5 has stopped reporting. It shows as **not delivered** with
  the reason. Exits still wait for MT5, as before. A timed entry still falls
  back to the normal alert.
- **A repeated alert trades once.** TradingView resends an alert up to three
  times when it gets a server error, even if the first one got through. The same
  text within 30 seconds is now shown as **repeated** and not sent. Covers
  entries and partial closes. **On by default**; set it to 0 to turn it off, for
  example if two charts send identical untagged alerts on purpose.
- **Account limits**, a new dashboard panel: a button that stops all new
  entries, a maximum size per entry and a daily loss limit. The last two are off
  until you set them. They work whether or not the risk guard is on. See
  [docs/risk-guard.md](docs/risk-guard.md#account-limits).
- `/health` has a new `ea_attached` field.
- No EA update needed.

### Timed entries

- **An entry can be announced early and sent at an exact second:** add
  `execute_at` and `once` to a `long`/`short` alert. The bridge holds it and
  hands it to MT5 at that moment, so TradingView's delivery delay no longer
  matters. The script's normal entry, with the same `once`, then acts as the
  confirmation and is not traded twice. No EA update needed. See
  [docs/tradingview-alert-format.md](docs/tradingview-alert-format.md#timed-entries).
- Alerts without these fields behave exactly as before.

### Close by quantity

- **Exits can carry a size:** `qty` (units) or `size` (lots) on a
  `closelong` / `closeshort` / `close` closes only that much, oldest
  position first (FIFO). Where the amount ends inside a position, EA v3.9
  closes part of it; the rest keeps its own SL/TP. Lets a strategy hold two
  legs on one symbol and close them separately.
- **Unchanged without a size:** an exit with no `qty`/`size` still closes
  every matching position on the symbol. The bridge only sends the new
  `close_lots` field when the alert has a size.
- **EA v3.9:** recompile, then remove the EA from the chart and attach it
  again. A failed partial close is not queued for retry (the queue closes
  whole tickets); it logs and sends a push notification instead.
- **Check before updating:** if your alerts already send `qty`, `size` or
  `risk_lots` on an exit, that exit now closes only that amount. Remove the
  field if you want it to close everything.
- **Dashboard:** a position closed in parts counts as one trade once the last
  part is closed, and its expected PnL uses every exit's TradingView price.

## 1.0.0 (2026-12-15)

First tagged release. Images: `ghcr.io/jakeshake/pinebridge-bridge:1.0.0` and `pinebridge-mt5:1.0.0`.

### Risk guard

- **Risk guard** (off by default): a dashboard panel that checks every entry
  before it reaches MT5. Per strategy: drawdown in R with a *review* flag and
  a *pause* that blocks new entries until you resume (exits always pass); an
  optional same-direction currency exposure cap (skip or half size); and a
  low-volatility alert estimated from the strategy's stops. R comes from each
  entry's stop and MT5's tick value, so broker SL/TP closes count. Blocked
  entries show as **blocked** in Recent signals. See
  [docs/risk-guard.md](docs/risk-guard.md).
- Strategies you no longer use can be hidden from the panel (*Show hidden*
  brings them back; a new alert unhides one by itself). The list is sorted by
  most recent alert.
- The bridge now stores each entry's stop distance (`sl_pips`), added to an
  existing database in place on start.

### Pinebridge and MT5 history in sync

- **Times:** MT5 stamps deals in the trade server's time zone, not UTC, so
  closed trades showed the server's offset late (e.g. +3 h on Forex.com).
  The bridge now measures the offset from when each live deal report
  arrives and converts to UTC. Trades already stored are corrected from
  their entry acks. Run membership, durations and CSV exports use the
  corrected times.
- **Swap:** brokers such as Forex.com book overnight swap as a separate
  balance deal (`>Swap #<position>`), which never reached the dashboard, so
  "Comm + swap" read 0.00. EA v3.8 reports those deals against their
  position. Swap counts in net PnL but not in the expected-vs-actual
  "cost of execution", since it's carry, not execution.
- **EA v3.8:** on start it re-sends the last `ReportHistoryDays` (30) of
  deals, and every `HistoryResyncMin` (30) minutes the last 3 days, so
  history missed while the bridge was down, and swap already charged,
  fills in. Reports and the heartbeat carry `server_offset`. Recompile, then
  remove the EA from the chart and attach it again.
- **"No position" status:** a close that found nothing to close is no
  longer shown as "executed". It means TradingView and MT5 disagreed about
  the position.
- **Exit reasons:** an optional `reason=<word>` on an exit alert (e.g.
  `reason=time`) shows in "Closed by" as "signal · time".

### Runs, per-trade PnL and strategy attribution

- **Runs:** "Start new run" (named, confirmed) resets the dashboard to a new
  test without deleting anything. The Run menu switches to earlier runs or
  All time. A trade belongs to the run it was opened in.
- **Signals and deals are never deleted any more.** `RETENTION_DAYS` now
  only prunes the account heartbeats behind the equity chart.
- **Closed trades table** from MT5's deal history, grouped by position:
  open/close time, symbol, strategy, side, lots, entry, exit, pips, gross,
  commission + swap, net (green/red), duration and what closed it. Broker
  SL/TP closes are included.
- **New tiles:** expectancy (money and pips), average win and loss, profit
  factor, largest win and loss, max drawdown.
- **By pair / by strategy** tables and **filter chips** that filter the
  whole dashboard.
- **Download CSV:** `/api/export` gives `trades.csv` and `signals.csv` for
  the current run, pair and strategy.
- **Strategy attribution:** the bridge stores each alert's `strategy=<tag>`
  ("untagged" without one), puts the tag in the MT5 order comment, and asks
  the EA for a per-strategy magic number. `python -m app.backfill
  SYMBOL=tag` attributes older, untagged trades by pair.
- **EA v3.7:** tagged entries open with magic `MagicNumber × 1000 + slot`.
  The EA treats that whole family as its own (closes, modify, limit orders,
  reports), closes with the position's own magic, and adds magic and order
  comment to deal reports and the heartbeat. Untagged signals behave as
  before. Recompile, then remove the EA from the chart and attach it again.
  Older EAs ignore the new fields; attribution then relies on the entry
  signal and the order comment.

### Dashboard follow-ups

- **EA v3.6:** close acks report the exit fill (volume-weighted across the
  closed legs) and the quote at send, so exits show fill price and slippage
  (closing a long: lower is adverse). Recompile the EA, then remove it from
  the chart and attach it again. Compiling alone doesn't reload an EA that's
  already running.
- **Equity chart:** the y-axis has a minimum span of 0.5% of equity,
  centred on the data.

### Pinebridge Dashboard

- **Dashboard** on the bridge's new LAN-only port 8081 (`DASHBOARD_PORT`,
  optional `DASHBOARD_PASSWORD`). It shows signals, fills, slippage against
  TradingView's price and the broker's quote, latency, win rate, net and
  expected PnL, and the equity curve. See [docs/dashboard.md](docs/dashboard.md).
- **EA v3.5**: execution reports back to the bridge on port 5556: a
  per-signal ack with `signal_id`, every deal (including broker SL/TP
  closes), and an account heartbeat. New inputs: `EnableReports`,
  `ReportAddress`, `HeartbeatSec`.
- **Bridge:** every webhook gets a `signal_id`, and signals, reports and
  account snapshots are stored in SQLite in `/config` (`RETENTION_DAYS`).
- **`/health`** adds `ea_last_report_seconds_ago`, `broker_connected` and
  `algo_trading_allowed`.
- **Optional `tv_price` / `tv_time` alert fields** for slippage and latency.

## EA v3.4

- Failed closes are retried after broker disconnects.
- Broker disconnect/reconnect notifications.
- Oldest-first (FIFO) closing.
- Readable text for errors 10045/10046.
- `modify` updates every position leg.
