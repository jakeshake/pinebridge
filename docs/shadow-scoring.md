# Shadow scoring and the model feed

Pinebridge can show every **entry** alert to an outside model and record its answer, without the answer ever touching the trade. It is meant for trying out a model (for example a neural net in its own container) on live signals before it is allowed to do anything.

## Turn it on

Set these on the bridge container. Leave `SHADOW_URL` empty and the feature is off.

| Variable | Default | Meaning |
|---|---|---|
| `SHADOW_URL` | empty | Where to POST each entry alert, e.g. `http://192.168.1.50:8200/score` |
| `SHADOW_TOKEN` | empty | Sent as `Authorization: Bearer <token>` |
| `SHADOW_TIMEOUT_S` | 3 | How long to wait for the scorer |

After the order has been handed to MT5, the bridge POSTs this JSON on a background thread:

```json
{"signal_id": "ab12cd34ef56", "received_at": 1765900000.0, "strategy": "gann5", "symbol": "EURJPY",
 "action": "BUY", "size": 0.01, "sl_pips": 12.0, "fields": {"signal": "long", "f": "…your alert fields…"}}
```

`fields` is the alert as parsed, minus the secret, so a strategy that puts feature values in its alert text hands them to the model unchanged. The scorer replies `{"score": 0.0-1.0, "model": "name"}`. The score is stored with the signal. A slow, failing or missing scorer cannot delay or change a trade; the error is stored instead.

Exits are not scored. Blocked entries are not scored.

## Read the data back

`GET /api/feed?since=<unix time>&limit=<n>` (LAN dashboard port, same login as the dashboard) returns JSON:

- `trades`: closed trades after `since`, each with `pips`, `net_pnl`, `entry_slip_tv_pips`, `exit_reason`, plus the `score`, `model` and `features` the scorer saw. This is real broker data, so a model can learn from actual fills and costs rather than a backtest.
- `scores`: recent scorer answers, including errors.

It is read only. The existing `/api/export` zip is still there for spreadsheets.

## What it does not do yet

Nothing here lets a score change a trade. If a model earns it, the natural next step is a size multiplier in the risk guard (reduce size only, fail open), added as a separate change.
