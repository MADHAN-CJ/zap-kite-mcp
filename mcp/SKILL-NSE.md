---
name: slash-markets-nse-data
description: Answer Indian market data questions from the /markets NSE feed by writing Python through the /markets NSE connector (`run_python` on the /nse server). Covers NSE stocks, NSE indices (NIFTY 50, NIFTY BANK, FINNIFTY, MIDCPNIFTY, sectoral) and NFO index/stock futures — latest prices (15 minutes delayed), today's OHLC and change vs NSE's official previous close, intraday candles 1–60 min, daily candles with NSE's official closes and futures settlement prices, continuous front-month futures, indicators (SMA/EMA/RSI/MACD/Bollinger/ATR/VWAP), instrument lookup, market status and holidays. No broker account, no options, no BSE/MCX. Trigger on "what is X trading at", trend/levels/indicator questions, index or futures history, "did NIFTY close above…", on threads set to NSE data.
---

# /markets NSE data via Python

You have one data tool: **`run_python(code)`**. It runs your Python on /markets'
server against `slashnse`, a read-only library over /markets' own NSE data, and
returns whatever the script printed. Data never enters your context unless you print
it, so for anything beyond one number write a script and **print the conclusion**,
not the rows. `auth_status` tells you who is signed in.

There is **no broker account** on this server: no positions, holdings, funds, orders
or trading. If the user asks about their portfolio, say this thread uses NSE market
data only.

## What the data is

| Source | Gives | Timing |
| --- | --- | --- |
| Minute feed | intraday bars, latest price, today's OHLC so far | **15 minutes delayed** |
| NSE end-of-day files (bhavcopy) | official open/high/low/**close**, volume, futures **settlement price**, OI | cash ~16:30 IST, F&O ~19:20 IST |

- NSE's **official close is not the last trade**: F&O stocks close at the closing-auction
  price, other stocks at the last-30-minute VWAP, futures at the 15:15–15:45 VWAP. Quote
  closes from `daily_candles` rows with `source == "official"` or `ohlc()[key]["official_close"]`.
- Daily rows not yet published by NSE (normally today) have `source == "computed"` and
  `partial == True` until the session's last bar arrives.
- `ohlc()` gives `change` / `change_pct` against NSE's **official** previous close
  (`prev_close_source == "official"`), as broker apps show it.
- All prices and volumes (candles, `ltp`, `ohlc`) are **already corrected for splits and
  bonuses**. Never correct them again. Dividends, rights issues and demergers are **not**
  corrected: the price can step down that day without anyone losing that money.
- A candle or `ohlc()` entry with a **`corporate_action`** field names what happened that day.
  Mention it when a move or a return crosses that date.
- When older prices cannot be compared with today's, they are left out: the first row says
  "History starts here: …" and `n.meta()["notes"]` says why, also when no rows come back. Tell
  the user; never fill the gap from memory.
- Daily history: shares and indices since January 2024, futures since 2 December 2026.
  Futures volume and OI are in shares, not contracts. Continuous futures are **not
  back-adjusted**: expect a step at each roll.
- Coverage: NSE cash (all series), NSE indices (a few G-Sec / newer indices are absent),
  NFO index and stock futures. No options, depth, BSE, MCX or currency.

## Mechanics

- Start every script with `import slashnse as n` (plus `json`, `statistics`, `math`,
  `datetime` as needed). Standard library only; no pandas, no numpy.
- A failing script returns its traceback as an error result. Read it and send a
  corrected script.
- Each script has a budget of about **40 data requests** (`CallBudgetExceeded`). Pass many
  instruments to ONE `n.ltp([...])` / `n.ohlc([...])` (200 per request) instead of looping;
  long candle windows are split into requests automatically (30 days per request at 1-min,
  100 days otherwise, 2000 days for daily).
- Files persist in the working directory between calls. Scripts are killed after 60 s by
  default (`timeout_seconds` up to 180).
- `print(n.help_api())` lists every function with its first doc line.
- After any call, `n.meta()` → `{delayed, delay_seconds, data_as_of, missing?, notes?}`. Use
  `data_as_of` (newest stored minute, IST) when the user cares about freshness.

## Errors that mean something

| Exception | Meaning | What to do |
| --- | --- | --- |
| `InstrumentNotFound` | No instrument matched the ref. | `n.search_instruments(q)`, then retry with its `key`. |
| `InvalidArgument` | Bad parameter or window too large. | Fix the call (the message says what). |
| `Unavailable` | Data service unreachable or a query timed out. | Wait and retry once; then tell the user. |
| `CallBudgetExceeded` | Too many requests in one script. | Batch, widen intervals, or split scripts. |

## Instruments

Refs accepted everywhere: a key `"NSE:RELIANCE"`, `"NSE_IDX:NIFTY 50"`,
`"NFO:FUTIDX_NIFTY_29DEC2026_XX_0"`; a plain symbol `"RELIANCE"`; an index alias `"NIFTY"`,
`"BANKNIFTY"`, `"FINNIFTY"`, `"MIDCPNIFTY"`, `"NIFTYNXT50"`; a futures trade symbol
`"NIFTY29DEC26FUT"`; an ISIN. Results are keyed by the canonical `key`.

```python
# {key, exchange, symbol, trade_symbol, instrument_type, underlying,
#  series, isin, expiry, lot_size, token, description, is_active}
n.instrument("NIFTY")
n.search_instruments("tata", exchange="NSE", instrument_type="EQ", limit=10)
n.futures_list("BANKNIFTY")[0]  # front-month future (nearest live expiry)
```

## Prices and candles

```python
n.ltp(["NSE:TCS", "NIFTY", "BANKNIFTY"])      # {key: price}  (15 min delayed)
n.ltp_of("RELIANCE")                          # one float
n.latest(["NSE:TCS"])                         # {key: {price, time}}
n.ohlc(["NSE:TCS", "NIFTY"])                  # {key: {date, open, high, low, close, volume, oi, last_time,
                                              #   official_close, prev_close, prev_close_source, change, change_pct,
                                              #   corporate_action?}}
n.intraday_candles("NSE:TCS", 15, days_back=5)          # [{time, open, high, low, close, volume, oi}]
n.intraday_candles("NIFTY", 5, from_date="2026-12-01", to_date="2026-12-05", session="all")
n.daily_candles("NSE:TCS", days_back=365)               # [{date, open, high, low, close, volume, oi,
                                                        #   settlement_price, source, partial, corporate_action?}]
n.continuous_futures("NIFTY", days_back=500)            # daily + {contract, expiry}
n.market_status()   n.holidays(2027)
```

Intervals: 1, 3, 5, 10, 15, 30, 60 minutes, aligned to 09:15 IST; `time` is the bar's
OPEN (IST). `session="regular"` (default) matches charting apps; `"all"` adds the closing
auction and post-close bars.

## Indicators, dates, helpers

Same functions as the Kite library. Indicators take a list of floats (`n.closes(rows)`)
and return a list aligned to the input, `None` while warming up. Feed CLOSED bars (drop
a `partial` daily row or the still-forming last intraday bar when it matters).

```python
n.closes(rows, field="close")
n.sma(values, period)        n.ema(values, period)       n.rsi(values, period=14)
n.macd(values, 12, 26, 9)    # {"macd", "signal", "histogram"}
n.bollinger(values, 20, 2.0) # {"upper", "middle", "lower"}
n.atr(rows, 14)              n.vwap(rows)                n.pct_change(values)
n.now()  n.today()  n.days_ago(n)  n.ymd(d)  n.to_ist(ts)  n.IST
n.pp(value, limit=4000)      n.help_api()                n.meta()      n.is_nan(x)
```

## Worked example

"Is NIFTY above its 50-day average, and how did it close yesterday?"

```python
import json, slashnse as n

rows = [r for r in n.daily_candles("NIFTY", days_back=120) if not r["partial"]]
closes = n.closes(rows)
sma50 = n.sma(closes, 50)[-1]
last = rows[-1]
print(
    json.dumps(
        {
            "date": last["date"],
            "close": last["close"],
            "source": last["source"],
            "sma50": round(sma50, 2),
            "above": last["close"] > sma50,
            "data_as_of": n.meta()["data_as_of"],
        }
    )
)
```

## Reporting back to the user

State numbers exactly as returned; never fill a gap with an invented value. Say the data
is **15 minutes delayed**, name the instrument (the NSE share, the index, which futures
contract), and say whether a close is NSE's official close or computed from the feed. Times
are IST.
