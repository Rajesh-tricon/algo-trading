# Upstox Algo Trading Platform

This is a command-line, review-first prototype for the two workflows discussed:

1. Find NIFTY 100 buy candidates.
2. Review Upstox holdings and open equity positions for sell risk.

Scans only create reports. They do not place orders. A separate `place-order`
command checks the latest report, displays the proposed order and waits for an
exact typed confirmation before sending a live order request.

## Requirements

- Python 3.11 or newer
- `pandas`
- `requests`
- A current Upstox access token in `.env` as `UPSTOX_ACCESS_TOKEN=...`

Install the packages if needed:

```bash
python3 -m pip install pandas requests
```

## Configure the Upstox token

Run the local setup page:

```bash
python3 home_page.py
```

Open `http://127.0.0.1:8765`, enter the access token, and select **Save token**.
The page writes `UPSTOX_ACCESS_TOKEN` to the project `.env` file, preserves
other entries, and restricts the file to the current user. It listens only on
the local computer and does not display or log the token. A running options
scheduler picks up the new token on its next Upstox request. The page also
shows the latest options scheduler console output and refreshes
it every three seconds. Start or restart the scheduler to capture output in
`options_scheduler.log`; the log is stored with owner-only file permissions.
The scheduler clears this console log on its first write of each new IST day.
The dashboard shows only the current IST day's output.
Press Ctrl-C in the terminal to stop the setup page.

## Scan for buy candidates

```bash
python3 trading_platform.py buy-scan
```

The scan downloads the current NIFTY 100 constituents, matches the NSE symbols
to Upstox instrument keys, fetches daily candles, ranks NIFTY 100 industry groups
by their equal-weight 20-trading-day return, and ranks companies in each group
by current market capitalisation. It only recommends a stock when both the RSI
and breakout rules match.

The report is written to `buy_recommendations.csv`.

Before producing a recommendation, the scan also checks the public Screener
screen configured in `trading_platform.py` for sales growth above 10%, 10-year
sales growth above 10%, ROE above 15%, 10-year average ROCE above 15%, market
capitalization above ₹5,000 crore, and PEG at or below 2. It calculates the
distance from the highest daily high in the last 252 completed sessions and
requires that distance to be below 15%. The public screen must still show the
same query; if it is unavailable or has changed, the scan stops without
replacing the latest CSV.

`nifty100_scan_latest.csv` contains only constituents passing every requested
fundamental and price filter. `nifty100_scan_history.csv` appends all scanned
constituents, including each visible filter result, source link, technical
signal, and reason for exclusion.

## Review holdings and positions

```bash
python3 trading_platform.py sell-scan
```

The scan reads long-term holdings and short-term positions from Upstox, fetches
daily candles, and writes one row per long NSE equity holding or position to
`sell_review.csv`. A stock is marked for human review when it is at least 8%
below its highest daily high over the latest 120 trading sessions and below its
50-day simple moving average. The report also shows whether its 20-day return is
negative and it is below its 50-day average.

## Place an order after review

Only symbols in today's matching report can be ordered. For example:

```bash
python3 trading_platform.py place-order --side BUY --symbol RELIANCE --quantity 1 --product D --order-type LIMIT --price 1500
```

For a sell, run `sell-scan` first and use a symbol marked `sell_review=True`:

```bash
python3 trading_platform.py place-order --side SELL --symbol RELIANCE --quantity 1 --product D --order-type LIMIT --price 1500
```

The command verifies a sell quantity does not exceed the reviewed quantity.
It then prints the full order and requires you to type the exact confirmation
phrase. If the phrase does not match, it sends no order. Successful order
requests are logged to `order_log.csv`.

For a market order, use `--order-type MARKET` and omit `--price`. The limit or
market order can still be rejected, partially filled, or filled at a different
price than expected. Upstox may also restrict API order placement for some
accounts; follow the account-specific requirements in the current Upstox docs.

## Monitor BANKNIFTY, NIFTY, and SENSEX options

`options_scheduler.py` polls the indices enabled in its `UNDERLYINGS` map every three seconds and reads
the current session's one-minute underlying candles for Wilder RSI(14). It
uses RSI below 45 for a bearish ATM put candidate and RSI above 50 for a
bullish ATM call candidate. RSI from 45 through 50, including both boundaries,
is treated as sideways/neutral and cannot open a position. Candidate signals
must also pass the confirmation rules below and ADX(14) must be at least 18.
New entries are blocked if ADX is below 18 or unavailable. Existing positions
continue to be managed. ADX period and minimum are configurable from the CLI.
The scheduler uses the nearest unexpired expiry and reads the selected option's
live quote.

It seeds RSI with previous trading-session one-minute candles, so the
observation window can begin near the market open instead of waiting for 15
new candles. Upstox's [Historical Candle Data V3 API](https://upstox.com/developer/api-documentation/v3/get-historical-candle-data/)
provides that prior-session history; live session candles are then added from
its [Intraday Candle Data V3 API](https://upstox.com/developer/api-documentation/v3/get-intra-day-candle-data/).

The first confirmation window for each index in a session is two minutes;
subsequent windows are one minute. It enters
only when RSI persistence is at least 70% and the index moves at least 0.05%
in the same direction, or when a volume spike and price-action breakout both
confirm the current RSI direction and the index also moves at least 0.05% that
way. The volume fast-track requires the latest completed one-minute candle's
volume to reach the configured multiple of the previous 20 completed candles'
average, and that candle must close above the previous candle's high for a
bullish signal or below its low for a bearish signal. The applicable window and
non-neutral RSI direction apply to both confirmation paths. The initial and
subsequent window lengths, minimum move, persistence, and volume multiple can
be changed with CLI options. Volume
fast-track requires 20 baseline candles and usable volume values from the index
candle feed; otherwise the normal 70% persistence rule remains in effect. The
first window starts at 09:15 when candle data is available and ADX passes the
minimum. New entries are
disabled from 09:15 through 09:19:59 IST to avoid the opening volatility, but
the scheduler continues observing during this pause. Any already-open position
continues to be monitored. A completed first window is remembered for the rest
of that session. A window remains full while waiting for the price-move
condition; it restarts if RSI direction changes or observations are interrupted
for more than 30 seconds. The scheduler samples on weekdays between 09:15 and
15:30 IST when Upstox reports `NORMAL_OPEN` for the index exchange. If the
status is unavailable, it blocks new entries and continues managing any tracked
position. Weekend special sessions are excluded by the weekday filter.

Start in paper mode:

```bash
python3 options_scheduler.py
```

To exercise the full paper signal and exit path outside market hours, run the
built-in synthetic replay:

```bash
python3 options_scheduler.py --demo
```

It simulates eight market minutes for both bearish-to-put and bullish-to-call
signals, then raises each option premium and pulls it back through the trailing
stop. It needs no access token and writes separate state and signal logs to a
unique folder under `demo_runs/`. It never submits orders.

Paper mode simulates one position per index. The 10% initial stop remains in
place until the option gains 5%. At that point, a trailing stop activates and
follows the highest LTP at 5% below its peak by default. For example, with
a ₹100 entry, the initial stop is ₹90; at ₹105 the trailing stop activates at
₹99.75. If LTP later reaches ₹120, it moves to ₹114. The stop only moves
upward after activation. Change the activation and distance with
`--trailing-activation-pct` and `--trailing-stop-pct`.

At 15:20 IST, the scheduler stops opening new positions and begins closing any
open position. Paper mode records an EOD exit at the current option LTP. Live
mode requests cancellation of the protective stop, waits for cancellation
confirmation, then submits a market sell. It retries rejected/cancelled EOD
sell orders through 15:25 and logs an alert if it cannot confirm the exit by
then. It continues checking pending exit status through 15:30. A market exit
can still be rejected or remain unfilled, so check Upstox if the cutoff alert
appears.

Decisions are appended to `option_signals.csv`; open positions and peak prices
are stored in `option_scheduler_state.json`. Use `python3 options_scheduler.py
--help` to change the interval, enabled indices, RSI period/thresholds, trend
confirmation, volume-spike multiple, stop percentages, or lot count.

The console and signal log record each trend observation with index LTP, RSI
direction, candidate option symbol/type, expiry, strike, option LTP,
confirmation progress, price change, and current volume versus the average of
the previous 20 completed one-minute candles, plus whether a volume spike and
price-action breakout were confirmed. Entry records include whether the
volume fast-track threshold was met, selected contract details, option
percentage move from entry, and gross P&L estimate. Exit rows include exit
price and realized percentage move.
P&L is gross and excludes fees and slippage; live entry and exit values use
Upstox average fill prices when available.

Live order submission is opt-in with `--live`. It sends a market buy and then
an Upstox SL-M sell for the configured initial stop. As the option makes new
highs, it raises the broker stop using Upstox's [Modify Order V3 API](https://upstox.com/developer/api-documentation/v3/modify-order/),
so a 5% pullback from the peak can lock in gains after the 5% activation gain
by default.
The scheduler checks the stop order status and clears its tracked position
after Upstox reports it filled.
If the stop is cancelled, rejected, or expires, it keeps the position tracked
and prints an alert. Check the entry and stop order IDs and statuses in Upstox:
the entry may fill at a different price than the quote used for the initial
stop, and stop execution can slip.

## Initial strategy rules

The editable defaults are in `strategy_config.json`:

- Sector strength: equal-weight average 20-day return of each industry's NIFTY
  100 constituents. Consider positive-return industries in the top half.
- Stock size: consider up to the five highest market-cap stocks per strong
  industry.
- RSI: Wilder RSI(14) crosses above 50 and remains below 70.
- Breakout: today's close is above the previous 20-session high and today's
  volume is at least 1.5 times the previous 20-session average volume.
- Buy signal: both RSI and breakout conditions must match.
- Sell review: price is at least 8% below the highest high of the last 120
  sessions and below its 50-day SMA.

These are screening rules for human review; they do not predict returns or
guarantee a profitable trade.

## Data sources

- NIFTY 100 membership and industry labels: NSE Indices constituent CSV.
- NSE free-float market-cap values: NSE's NIFTY 100 market snapshot, converted
  to crore rupees for ranking and reporting.
- Historical prices, holdings, positions, and order requests: Upstox APIs.

The NSE snapshot is used because Upstox's public quote response does not
include individual-company market capitalisation. If NSE changes or blocks its
public endpoint, the buy scan stops instead of ranking stocks using stale
market-cap data.
