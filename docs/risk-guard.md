# Risk guard

An optional check that runs on every alert before it reaches MT5. It's **off
until you switch it on** in the dashboard's *Risk guard* panel, and while it's
off nothing changes. All of its settings live in that panel; there's nothing to
add to the container.

It works from the trade record Pinebridge already keeps: the EA's deal reports
(so trades the broker closed at its own SL/TP count), the stop each entry asked
for, and the EA's heartbeat of open positions.

## What it can do, per strategy

| Setting | Default | Effect |
|---|---|---|
| Review R | 10 | At this drawdown (in R, from the strategy's peak) the strategy is flagged *review*. It keeps trading. |
| Pause R | 13 | At this drawdown new entries are **blocked** until you press *Resume*. Exits, modifies and cancels always go through. |
| Overlap | off | `skip` or `half` an entry that adds same-direction exposure to a currency an open Pinebridge position already carries. Long USDJPY and long EURJPY are both short JPY. Adding to the *same* symbol (a pyramid) always goes through. |
| Ccy | any | Limit the overlap check to one currency, e.g. `JPY`. |
| Stop×ATR | 0 (off) | If your strategy's stop is a fixed multiple of ATR, enter it here. The panel then estimates ATR from the last 60 entries per symbol. |
| ATR alert | 0 (off) | Flag the strategy *low vol* when that ATR estimate drops below this many pips. Alert only. |
| R unit | 0 | Money that counts as 1R for entries sent **without** a stop. |

**R** for a closed trade = its net PnL ÷ the money it risked (the entry's stop
distance × pip value × lots, using the tick value MT5 reported for the fill).
Send `sl_price` (or `sl_pips`) on entries so every trade has an R. Trades
without one use *R unit*, or show as "without R" and don't count.

*Resume* restarts the strategy's drawdown count from that moment, so the next
small loss doesn't pause it again straight away. *Pause* stops a strategy by
hand.

Blocked entries show in *Recent signals* with status **blocked** and the
reason. The bridge answers TradingView with `"status": "blocked"`.

## Old strategies

Every strategy that ever sent an alert is listed, most recent first, with
when it last sent one. *Hide* takes a strategy off the list, and *Show hidden*
brings the hidden ones back into view. Hiding only changes the list: a
hidden strategy keeps its settings and is still guarded. It reappears by
itself if it sends a new alert.

## Choosing levels

Set *Pause R* from your own backtest rather than a round number. Bootstrap a
year of the strategy's trades and take the drawdown it reaches in about 1 year
in 20 (the 95th percentile). A level that normal bad luck reaches every few
years will stop a strategy that's still working. A drawdown pause is a
backstop, though: it can't spot a regime change early. That's what the ATR
alert is for, if your edge depends on volatility.

The overlap rule caps risk but isn't free. Two pairs firing on the same bar is
often one big move in a shared currency, and those can be a strategy's best
trades. Backtest it before you turn it on.

## Account limits

A separate panel above the risk guard, for the account as a whole. It works
whether or not the risk guard is on. Only new entries are blocked; exits always
go through.

| Setting | Default | Effect |
|---|---|---|
| Stop all new entries | – | One button. Every entry from every strategy is blocked until you press *Resume*. |
| Max lots per entry | 0 (off) | A larger entry is blocked, not cut down. Set it a little above your biggest normal order. |
| Daily loss | 0 (off) | Blocks new entries once equity has fallen this much, in account currency, since the day began at 17:00 New York. Clears by itself at the next 17:00. |
| Repeats (s) | 30 | The same alert, word for word, is not sent twice within this time. Covers entries and partial closes. |

- **They don't close anything.** Open positions stay open, and limit orders
  already resting at the broker can still fill.
- **Daily loss reads the EA's heartbeats** (every 30 seconds), so it includes
  floating losses and trades made outside Pinebridge, and it remembers a dip that
  has since recovered. It needs *EnableReports* on the EA. A withdrawal, or
  logging in to a smaller account, looks like a loss: press *Resume*, which
  restarts the count from now.
- **It isn't a stop loss.** One trade can lose more than the limit; the limit
  only prevents the next one.

## When MT5 isn't there

An entry is dropped, and shown as **not delivered**, when the EA isn't attached
or when it used to report and has been silent for two minutes (longer if you
raised *HeartbeatSec*). Otherwise it would wait and fill whenever MT5 came back.
Exits do wait, because the position still has to be closed.

One gap remains: if MT5 freezes without closing, an entry sent in the first two
minutes can still be waiting inside it.
