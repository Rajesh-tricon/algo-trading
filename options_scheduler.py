"""Three-second Upstox index-options RSI monitor.

Paper mode is the default. Live mode sends a market entry and a broker-side
SL-M exit; supervise live use and confirm fills/stop coverage in Upstox.
"""

import argparse
import csv
import contextlib
import io
import json
import math
import os
import re
import sys
import time
from datetime import datetime, time as clock_time, timedelta
from zoneinfo import ZoneInfo

import requests

ROOT = os.path.dirname(os.path.abspath(__file__))
IST = ZoneInfo("Asia/Kolkata")
API = "https://api.upstox.com"
ORDER_API = "https://api-hft.upstox.com/v3/order/place"
STATE_FILE = os.path.join(ROOT, "option_scheduler_state.json")
LOG_FILE = os.path.join(ROOT, "option_signals.csv")
CONSOLE_LOG_FILE = os.path.join(ROOT, "options_scheduler.log")
_LOG_HEADERS = {}
_MARKET_STATUS_MESSAGES = {}
ANSI_BLUE = "\033[94m"
ANSI_GREEN = "\033[92m"
ANSI_RED = "\033[91m"
ANSI_RESET = "\033[0m"
UNDERLYINGS = {
   # "BANKNIFTY": {"key": "NSE_INDEX|Nifty Bank", "option_key": "NSE_INDEX|Nifty Bank"},
    #"NIFTY": {"key": "NSE_INDEX|Nifty 50", "option_key": "NSE_INDEX|Nifty 50"},
    "SENSEX": {"key": "BSE_INDEX|SENSEX", "option_key": "BSE_INDEX|SENSEX"},
}


def console_color(message, color):
    """Add ANSI color for interactive console output; files stay uncolored."""
    if not sys.stdout.isatty():
        return message
    return f"{color}{message}{ANSI_RESET}"


def pnl_color(gross_pnl):
    try:
        return ANSI_GREEN if float(gross_pnl) > 0 else ANSI_RED
    except (TypeError, ValueError):
        return ANSI_RED


class DailyConsoleLog:
    """Keep only the current IST day's console output."""

    def __init__(self, path):
        self.path = path
        self.day = datetime.now(IST).date()
        try:
            file_day = datetime.fromtimestamp(os.path.getmtime(path), IST).date()
        except FileNotFoundError:
            file_day = self.day
        self.handle = open(path, "a" if file_day == self.day else "w", encoding="utf-8", buffering=1)
        os.chmod(path, 0o600)

    def write(self, value):
        today = datetime.now(IST).date()
        if today != self.day:
            self.handle.close()
            self.handle = open(self.path, "w", encoding="utf-8", buffering=1)
            self.day = today
        return self.handle.write(value)

    def flush(self):
        self.handle.flush()


class ConsoleTee:
    """Mirror scheduler output to the terminal and a browser-readable log."""

    ANSI_PATTERN = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

    def __init__(self, terminal, log_file):
        self.terminal = terminal
        self.log_file = log_file

    def write(self, value):
        self.terminal.write(value)
        self.log_file.write(self.ANSI_PATTERN.sub("", value))
        self.flush()

    def flush(self):
        self.terminal.flush()
        self.log_file.flush()

    def isatty(self):
        return self.terminal.isatty()

    @property
    def encoding(self):
        return self.terminal.encoding


def capture_console_output():
    log_handle = DailyConsoleLog(CONSOLE_LOG_FILE)
    sys.stdout = ConsoleTee(sys.stdout, log_handle)
    sys.stderr = ConsoleTee(sys.stderr, log_handle)


def token_from_env():
    env_path = os.path.join(ROOT, ".env")
    values = {}
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8") as handle:
            for line in handle:
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.strip().split("=", 1)
                    values[k.strip()] = v.strip().strip("\"'")
    token = values.get("UPSTOX_ACCESS_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN")
    if not token:
        raise ValueError("Set UPSTOX_ACCESS_TOKEN in .env or the environment")
    return token


class Upstox:
    def __init__(self, token):
        self.headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
        self.order_headers = {**self.headers, "Content-Type": "application/json"}
        self.candle_seed = {}
        self.option_contract_cache = {}
        self.volume_context = {}
        self.ohlc_context = {}

    def _refresh_token(self):
        """Pick up tokens saved to .env while the scheduler is running."""
        token = token_from_env()
        authorization = f"Bearer {token}"
        self.headers["Authorization"] = authorization
        self.order_headers["Authorization"] = authorization

    def get(self, path, params=None):
        self._refresh_token()
        response = requests.get(API + path, headers=self.headers, params=params, timeout=15)
        response.raise_for_status()
        body = response.json()
        if body.get("status") == "error":
            raise RuntimeError(str(body.get("errors", body)))
        return body.get("data", {})

    def quote(self, key):
        data = self.get("/v2/market-quote/quotes", {"instrument_key": key})
        if not data:
            raise RuntimeError(f"No quote returned for {key}")
        row = next(iter(data.values()))
        return float(row["last_price"])

    def market_status(self, exchange):
        data = self.get(f"/v2/market/status/{exchange}")
        return data.get("status") or "UNKNOWN"

    def candles(self, key):
        data = self.get(f"/v3/historical-candle/intraday/{key}/minutes/1")
        current_candles = data.get("candles", [])
        if key not in self.candle_seed:
            today = datetime.now(IST).date()
            to_date = today - timedelta(days=1)
            from_date = to_date - timedelta(days=10)
            history = self.get(
                f"/v3/historical-candle/{key}/minutes/1/{to_date.isoformat()}/{from_date.isoformat()}"
            )
            self.candle_seed[key] = history.get("candles", [])
        combined = {candle[0]: candle for candle in self.candle_seed[key]}
        combined.update({candle[0]: candle for candle in current_candles})
        timestamps = sorted(combined)
        rows = [combined[timestamp] for timestamp in timestamps]
        closes = [float(row[4]) for row in rows]
        self.ohlc_context[key] = rows
        active_timestamp = max((candle[0] for candle in current_candles), default=None)
        completed_candles = [combined[timestamp] for timestamp in timestamps
                             if timestamp != active_timestamp and len(combined[timestamp]) > 5]
        signal_candle = completed_candles[-1] if completed_candles else None
        baseline = completed_candles[-21:-1]
        average_volume = (sum(float(candle[5]) for candle in baseline) / len(baseline)
                          if baseline else 0.0)
        signal_volume = float(signal_candle[5]) if signal_candle else 0.0
        volume_ratio = signal_volume / average_volume if average_volume > 0 else 0.0
        previous_candle = completed_candles[-2] if len(completed_candles) >= 2 else None
        self.volume_context[key] = {
            "current": signal_volume, "average": average_volume, "ratio": volume_ratio,
            "baseline_count": len(baseline),
            "signal_close": float(signal_candle[4]) if signal_candle else 0.0,
            "previous_high": float(previous_candle[2]) if previous_candle else 0.0,
            "previous_low": float(previous_candle[3]) if previous_candle else 0.0,
        }
        if len(closes) < 16:
            return None
        return closes

    def volume_signal(self, key, multiplier):
        context = self.volume_context.get(key, {})
        return {**context, "spike": context.get("baseline_count", 0) >= 20
                and context.get("ratio", 0.0) >= multiplier}

    def adx(self, key, period):
        rows = self.ohlc_context.get(key, [])
        highs = [float(row[2]) for row in rows]
        lows = [float(row[3]) for row in rows]
        closes = [float(row[4]) for row in rows]
        return calculate_adx(highs, lows, closes, period)

    def options(self, key):
        if key in self.option_contract_cache:
            return self.option_contract_cache[key]
        data = self.get("/v2/option/contract", {"instrument_key": key})
        contracts = data if isinstance(data, list) else []
        self.option_contract_cache[key] = contracts
        return contracts

    def order(self, payload):
        self._refresh_token()
        response = requests.post(ORDER_API, headers=self.order_headers, json=payload, timeout=15)
        self._raise_for_order_http_error(response)
        result = response.json()
        if result.get("status") == "error":
            raise RuntimeError(str(result.get("errors", result)))
        data = result.get("data", {})
        order_ids = data.get("order_ids", [])
        if not data.get("order_id") and len(order_ids) == 1:
            data["order_id"] = order_ids[0]
        return data

    def modify_order(self, payload):
        self._refresh_token()
        response = requests.put("https://api-hft.upstox.com/v3/order/modify",
                                headers=self.order_headers, json=payload, timeout=15)
        self._raise_for_order_http_error(response)
        result = response.json()
        if result.get("status") == "error":
            raise RuntimeError(str(result.get("errors", result)))
        return result.get("data", {})

    def order_details(self, order_id):
        return self.get("/v2/order/details", {"order_id": order_id})

    def cancel_order(self, order_id):
        self._refresh_token()
        response = requests.delete(
            "https://api-hft.upstox.com/v3/order/cancel",
            headers=self.order_headers,
            params={"order_id": order_id},
            timeout=15,
        )
        self._raise_for_order_http_error(response)
        result = response.json()
        if result.get("status") == "error":
            raise RuntimeError(str(result.get("errors", result)))
        return result.get("data", {})

    def _raise_for_order_http_error(self, response):
        """Keep Upstox's error code/message visible without exposing credentials."""
        if response.ok:
            return
        try:
            details = response.json()
        except ValueError:
            details = response.text.strip()
        if isinstance(details, (dict, list)):
            details = json.dumps(details, ensure_ascii=False)
        details = str(details)[:1000]
        token = self.order_headers.get("Authorization", "").removeprefix("Bearer ")
        if token:
            details = details.replace(token, "[REDACTED]")
        raise RuntimeError(f"Upstox order API HTTP {response.status_code}: {details or 'no response body'}")


def rsi(values, period):
    changes = [current - previous for previous, current in zip(values, values[1:])]
    if len(changes) < period:
        raise ValueError("Not enough candles to calculate RSI")
    avg_gain = sum(max(change, 0) for change in changes[:period]) / period
    avg_loss = sum(max(-change, 0) for change in changes[:period]) / period
    for change in changes[period:]:
        avg_gain = (avg_gain * (period - 1) + max(change, 0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-change, 0)) / period
    if avg_loss == 0:
        return 100.0 if avg_gain else 50.0
    return 100 - (100 / (1 + avg_gain / avg_loss))


def calculate_adx(highs, lows, closes, period):
    """Calculate Wilder ADX from ordered OHLC candles."""
    if len(highs) != len(lows) or len(highs) != len(closes) or len(closes) < period * 2 + 1:
        return None
    tr_values, plus_values, minus_values = [], [], []
    for index in range(1, len(closes)):
        up_move = highs[index] - highs[index - 1]
        down_move = lows[index - 1] - lows[index]
        tr_values.append(max(highs[index] - lows[index],
                             abs(highs[index] - closes[index - 1]),
                             abs(lows[index] - closes[index - 1])))
        plus_values.append(up_move if up_move > down_move and up_move > 0 else 0.0)
        minus_values.append(down_move if down_move > up_move and down_move > 0 else 0.0)

    smooth_tr = sum(tr_values[:period])
    smooth_plus = sum(plus_values[:period])
    smooth_minus = sum(minus_values[:period])

    def dx(tr, plus, minus):
        if tr <= 0:
            return 0.0
        plus_di = 100 * plus / tr
        minus_di = 100 * minus / tr
        total = plus_di + minus_di
        return 100 * abs(plus_di - minus_di) / total if total else 0.0

    dx_values = [dx(smooth_tr, smooth_plus, smooth_minus)]
    for index in range(period, len(tr_values)):
        smooth_tr = smooth_tr - smooth_tr / period + tr_values[index]
        smooth_plus = smooth_plus - smooth_plus / period + plus_values[index]
        smooth_minus = smooth_minus - smooth_minus / period + minus_values[index]
        dx_values.append(dx(smooth_tr, smooth_plus, smooth_minus))
    if len(dx_values) < period:
        return None
    adx_value = sum(dx_values[:period]) / period
    for value in dx_values[period:]:
        adx_value = (adx_value * (period - 1) + value) / period
    return adx_value


def floor_to_tick(price, tick_size):
    tick = float(tick_size or 0.05)
    return round(math.floor((price / tick) + 1e-9) * tick, 6)


def select_contract(api, market, spot, option_type):
    contracts = [c for c in api.options(market["option_key"])
                 if c.get("instrument_type") == option_type and c.get("expiry")]
    today = datetime.now(IST).date().isoformat()
    contracts = [c for c in contracts if c["expiry"] >= today]
    if not contracts:
        raise RuntimeError(f"No current {option_type} contracts for {market['option_key']}")
    expiry = min(c["expiry"] for c in contracts)
    contracts = [c for c in contracts if c["expiry"] == expiry]
    return min(contracts, key=lambda c: abs(float(c["strike_price"]) - spot))


def load_state():
    if not os.path.exists(STATE_FILE):
        return {"positions": {}}
    with open(STATE_FILE, encoding="utf-8") as handle:
        return json.load(handle)


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2)


def log_row(row):
    exists = os.path.exists(LOG_FILE)
    fields = _LOG_HEADERS.get(LOG_FILE)
    if fields is None:
        if exists:
            with open(LOG_FILE, newline="", encoding="utf-8") as handle:
                fields = next(csv.reader(handle), list(row))
        else:
            fields = list(row)
        _LOG_HEADERS[LOG_FILE] = fields
    added_fields = [field for field in row if field not in fields]
    if added_fields:
        fields = fields + added_fields
        _LOG_HEADERS[LOG_FILE] = fields
        if exists:
            with open(LOG_FILE, newline="", encoding="utf-8") as handle:
                old_rows = list(csv.DictReader(handle))
            temporary = LOG_FILE + ".tmp"
            with open(temporary, "w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields)
                writer.writeheader()
                writer.writerows(old_rows)
            os.replace(temporary, LOG_FILE)
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        if not exists:
            writer.writeheader()
        writer.writerow(row)


def finish_live_eod_exit(name, position, state, details, stamp, current):
    entry_price = float(position.get("entry_price", 0))
    exit_price = float(details.get("average_price") or 0)
    filled_quantity = int(details.get("filled_quantity") or position.get("quantity", 0))
    move_pct = ((exit_price / entry_price) - 1) * 100 if exit_price > 0 and entry_price > 0 else ""
    gross_pnl = (exit_price - entry_price) * filled_quantity if exit_price > 0 else ""
    cumulative_gross_pnl = float(position.get("realized_exit_pnl", 0.0))
    cumulative_pnl_known = position.get("realized_exit_pnl_known", True)
    if gross_pnl != "":
        cumulative_gross_pnl += float(gross_pnl)
    else:
        cumulative_pnl_known = False
    position["realized_exit_pnl"] = cumulative_gross_pnl
    position["realized_exit_pnl_known"] = cumulative_pnl_known
    position["quantity"] = max(0, int(position.get("quantity", 0)) - filled_quantity)
    event = {"timestamp": stamp, "index": name, "event": "LIVE_EOD_EXIT_FILLED",
             "instrument_key": position["instrument_key"], "option_symbol": position.get("option_symbol", ""),
             "option_type": position.get("option_type", ""), "expiry": position.get("expiry", ""),
             "entry_price": entry_price, "exit_price": exit_price, "position_ltp": current,
             "option_move_pct": move_pct, "gross_pnl": gross_pnl, "quantity": filled_quantity,
             "exit_order_id": details.get("order_id", position.get("eod_exit_order_id", ""))}
    log_row(event)
    if position["quantity"] <= 0:
        state["positions"].pop(name, None)
        message = (f"{stamp} {name}: EOD sell filled, exit={exit_price:.2f}, "
                   f"move={move_pct if move_pct != '' else 'n/a'}%, gross P&L={cumulative_gross_pnl:+.2f}")
        print(console_color(message, pnl_color(cumulative_gross_pnl)))
    else:
        # Partial fills leave a smaller position to retry before the cutoff.
        position["eod_exit_order_id"] = None
        position["eod_stop_cancelled"] = True
        message = (f"{stamp} {name}: EOD sell partially filled at {exit_price:.2f}; "
                   f"move={move_pct if move_pct != '' else 'n/a'}%, gross P&L={gross_pnl}; "
                   f"remaining quantity={position['quantity']}")
        print(console_color(message, pnl_color(gross_pnl)))
    save_state(state)


def run_live_eod_exit(api, name, position, state, now, current, entry_price):
    """Cancel the protective stop, then submit/retry a market sell through 15:25."""
    stamp = now.isoformat(timespec="seconds")
    retry_cutoff = clock_time(15, 25)
    may_submit = now.time() <= retry_cutoff

    exit_order_id = position.get("eod_exit_order_id")
    if exit_order_id:
        exit_details = api.order_details(exit_order_id)
        exit_status = str(exit_details.get("status", "")).lower()
        if exit_status in {"complete", "filled"}:
            finish_live_eod_exit(name, position, state, exit_details, stamp, current)
            return True
        if exit_status in {"rejected", "cancelled", "canceled", "expired"}:
            filled = int(exit_details.get("filled_quantity") or 0)
            if filled:
                position["quantity"] = max(0, int(position.get("quantity", 0)) - filled)
            position["eod_exit_order_id"] = None
            save_state(state)
            if position.get("quantity", 0) <= 0:
                state["positions"].pop(name, None)
                log_row({"timestamp": stamp, "index": name, "event": "LIVE_EOD_EXIT_FILLED",
                         "exit_order_id": exit_order_id, "quantity": filled,
                         "option_symbol": position.get("option_symbol", ""),
                         "expiry": position.get("expiry", "")})
                save_state(state)
                return True
            if not may_submit:
                print(f"{stamp} {name}: EOD cutoff passed; exit order {exit_status}, "
                      f"{position['quantity']} unit(s) remain open")
                return True
        else:
            if not may_submit and not position.get("eod_cutoff_alerted"):
                print(f"{stamp} {name}: ALERT EOD sell not confirmed by 15:25; "
                      f"order status={exit_status or 'unknown'}, check Upstox")
                position["eod_cutoff_alerted"] = True
                save_state(state)
            else:
                print(f"{stamp} {name}: EOD market sell pending, order={exit_order_id}, status={exit_status}")
            return True

    if not may_submit:
        if not position.get("eod_cutoff_alerted"):
            print(f"{stamp} {name}: ALERT could not confirm EOD exit by 15:25; "
                  f"{position.get('quantity', 0)} unit(s) may remain open; check Upstox")
            position["eod_cutoff_alerted"] = True
            save_state(state)
        return True

    stop_order_id = position.get("stop_order_id")
    if stop_order_id and not position.get("eod_stop_cancelled"):
        stop_details = api.order_details(stop_order_id)
        stop_status = str(stop_details.get("status", "")).lower()
        if stop_status in {"complete", "filled"}:
            finish_live_eod_exit(name, position, state, stop_details, stamp, current)
            return True
        if stop_status in {"cancelled", "canceled", "rejected", "expired"}:
            position["eod_stop_cancelled"] = True
            save_state(state)
        elif not position.get("eod_stop_cancel_requested"):
            api.cancel_order(stop_order_id)
            position["eod_stop_cancel_requested"] = True
            save_state(state)
            log_row({"timestamp": stamp, "index": name, "event": "EOD_STOP_CANCEL_REQUESTED",
                     "stop_order_id": stop_order_id, "option_symbol": position.get("option_symbol", ""),
                     "expiry": position.get("expiry", "")})
            print(f"{stamp} {name}: requested cancellation of protective stop before EOD market sell")
            return True
        else:
            print(f"{stamp} {name}: waiting for protective stop cancellation, status={stop_status}")
            return True
    elif stop_order_id and position.get("eod_stop_cancel_requested") and not position.get("eod_stop_cancelled"):
        stop_details = api.order_details(stop_order_id)
        stop_status = str(stop_details.get("status", "")).lower()
        if stop_status in {"complete", "filled"}:
            finish_live_eod_exit(name, position, state, stop_details, stamp, current)
            return True
        if stop_status in {"cancelled", "canceled", "rejected", "expired"}:
            position["eod_stop_cancelled"] = True
            save_state(state)
        else:
            print(f"{stamp} {name}: waiting for protective stop cancellation, status={stop_status}")
            return True

    quantity = int(position.get("quantity", 0))
    if quantity <= 0:
        state["positions"].pop(name, None)
        save_state(state)
        return True
    order = api.order({"quantity": quantity, "product": position.get("product", "D"), "validity": "DAY",
        "price": 0, "instrument_token": position["instrument_key"], "order_type": "MARKET",
        "transaction_type": "SELL", "disclosed_quantity": 0, "trigger_price": 0,
        "is_amo": False, "market_protection": -1, "slice": False})
    position["eod_exit_order_id"] = order.get("order_id")
    position["eod_cutoff_alerted"] = False
    save_state(state)
    log_row({"timestamp": stamp, "index": name, "event": "LIVE_EOD_EXIT_SUBMITTED",
             "exit_order_id": position["eod_exit_order_id"], "quantity": quantity,
             "option_symbol": position.get("option_symbol", ""), "option_type": position.get("option_type", ""),
             "expiry": position.get("expiry", ""), "entry_price": entry_price, "position_ltp": current})
    print(f"{stamp} {name}: submitted EOD market sell for {quantity} unit(s), "
          f"order={position['eod_exit_order_id']}")
    return True


def run_cycle(api, args, state, now=None):
    now = now or datetime.now(IST)
    if now.weekday() >= 5 and not getattr(api, "is_demo", False):
        if _MARKET_STATUS_MESSAGES.get("weekend") != now.date():
            print(f"{now:%Y-%m-%d %H:%M:%S} weekend; market scheduler waiting")
            _MARKET_STATUS_MESSAGES["weekend"] = now.date()
        return
    if not (clock_time(9, 15) <= now.time() <= clock_time(15, 30)):
        print(f"{now:%H:%M:%S} outside regular market hours; waiting")
        return
    trend_state = state.setdefault("trend_observations", {})
    trend_started = state.setdefault("trend_started_at", {})
    exchange_statuses = {}
    for name in args.indices:
        market = UNDERLYINGS[name]
        try:
            position = state["positions"].get(name)
            exchange = market["key"].split("_", 1)[0]
            if exchange not in exchange_statuses:
                try:
                    exchange_statuses[exchange] = api.market_status(exchange)
                except (requests.RequestException, ValueError, RuntimeError, KeyError) as exc:
                    exchange_statuses[exchange] = "UNAVAILABLE"
                    print(f"{now:%H:%M:%S} {exchange}: market status unavailable: {exc}")
            status = exchange_statuses[exchange]
            if status != "NORMAL_OPEN":
                if _MARKET_STATUS_MESSAGES.get(exchange) != status:
                    print(f"{now:%H:%M:%S} {exchange}: market status={status}; new entries paused")
                    _MARKET_STATUS_MESSAGES[exchange] = status
                # Keep managing an existing position if the status API is unavailable.
                if not position or status != "UNAVAILABLE":
                    if name in trend_state or name in trend_started:
                        trend_state.pop(name, None)
                        trend_started.pop(name, None)
                        save_state(state)
                    continue
            elif _MARKET_STATUS_MESSAGES.get(exchange) != status:
                print(f"{now:%H:%M:%S} {exchange}: market status={status}; scheduler active")
                _MARKET_STATUS_MESSAGES[exchange] = status
            if position and args.live and (not position.get("entry_order_id") or not position.get("stop_order_id")):
                if not position.get("missing_order_ids_alerted"):
                    print(f"{now:%H:%M:%S} {name}: ALERT live position is missing broker order ID(s); "
                          "scheduler cannot safely monitor it. Check Upstox orders and positions, then manage it manually.")
                    position["missing_order_ids_alerted"] = True
                    save_state(state)
                continue
            opening_pause = position is None and now.time() < clock_time(9, 20)
            if position and now.time() >= clock_time(15, 20):
                current = api.quote(position["instrument_key"])
                if args.live:
                    if position.get("entry_order_id"):
                        entry_details = api.order_details(position["entry_order_id"])
                        average_entry = float(entry_details.get("average_price") or 0)
                        if average_entry > 0:
                            position["entry_price"] = average_entry
                            position["entry_price_source"] = "ORDER_AVERAGE"
                    entry_price = float(position.get("entry_price", current))
                    run_live_eod_exit(api, name, position, state, now, current, entry_price)
                else:
                    entry_price = float(position.get("entry_price", current))
                    quantity = int(position.get("quantity", 1))
                    peak = max(float(position.get("peak_ltp", entry_price)), current)
                    move_pct = ((current / entry_price) - 1) * 100 if entry_price > 0 else 0.0
                    gross_pnl = (current - entry_price) * quantity
                    detail = {"timestamp": now.isoformat(timespec="seconds"), "index": name,
                        "event": "PAPER_EOD_EXIT", "instrument_key": position["instrument_key"],
                        "option_symbol": position.get("option_symbol", ""), "option_type": position.get("option_type", ""),
                        "expiry": position.get("expiry", ""), "strike": position.get("strike", ""),
                        "entry_price": entry_price, "exit_price": current, "option_ltp": current,
                        "peak_ltp": peak, "option_move_pct": round(move_pct, 2),
                        "pnl_per_unit": round(current - entry_price, 2), "gross_pnl": round(gross_pnl, 2),
                        "quantity": quantity, "exit_reason": "EOD_15:20"}
                    log_row(detail)
                    state["positions"].pop(name, None)
                    save_state(state)
                    message = (f"{now:%Y-%m-%dT%H:%M:%S%z} {name}: paper EOD exit at {current:.2f}; "
                               f"move={move_pct:+.2f}%, gross P&L={gross_pnl:+.2f}")
                    print(console_color(message, pnl_color(gross_pnl)))
                continue

            frame = api.candles(market["key"])
            if frame is None:
                print(f"{name}: waiting for at least 15 one-minute candles")
                continue
            value = rsi(frame, args.rsi_period)
            adx_value = api.adx(market["key"], args.adx_period)
            volume = api.volume_signal(market["key"], args.volume_spike_multiplier)
            spot = api.quote(market["key"])
            stamp = now.isoformat(timespec="seconds")
            position = state["positions"].get(name)
            if position:
                current = api.quote(position["instrument_key"])
                if args.live and position.get("entry_order_id"):
                    entry_details = api.order_details(position["entry_order_id"])
                    average_entry = float(entry_details.get("average_price") or 0)
                    if average_entry > 0:
                        position["entry_price"] = average_entry
                        position["entry_price_source"] = "ORDER_AVERAGE"
                entry_price = float(position.get("entry_price", current))
                option_move_pct = ((current / entry_price) - 1) * 100 if entry_price > 0 else 0.0
                pnl_per_unit = current - entry_price
                gross_pnl = pnl_per_unit * int(position.get("quantity", 1))
                old_peak = float(position.get("peak_ltp", entry_price))
                peak = max(old_peak, current)
                initial_stop = entry_price * (1 - args.stop_loss_pct / 100)
                trailing_activation_price = entry_price * (1 + args.trailing_activation_pct / 100)
                trailing_active = peak >= trailing_activation_price
                trailing_stop = (peak * (1 - args.trailing_stop_pct / 100)
                                 if trailing_active else initial_stop)
                tick_size = float(position.get("tick_size", 0.05))
                proposed_stop = floor_to_tick(max(float(position["stop_price"]), initial_stop, trailing_stop), tick_size)
                position["peak_ltp"] = peak
                position["trailing_active"] = trailing_active
                stop_updated = False

                if args.live:
                    details = api.order_details(position["stop_order_id"])
                    status = str(details.get("status", "")).lower()
                    if status in {"complete", "filled"}:
                        exit_price = float(details.get("average_price") or 0)
                        filled_quantity = int(details.get("filled_quantity") or position.get("quantity", 0))
                        realized_pct = ((exit_price / entry_price) - 1) * 100 if exit_price > 0 and entry_price > 0 else ""
                        realized_gross = (exit_price - entry_price) * filled_quantity if exit_price > 0 else ""
                        state["positions"].pop(name)
                        detail = {"timestamp": stamp, "index": name, "instrument_key": position["instrument_key"],
                                  "position_ltp": current, "peak_ltp": peak, "stop_price": position["stop_price"],
                                  "entry_price": entry_price, "exit_price": exit_price,
                                  "option_move_pct": realized_pct, "gross_pnl": realized_gross,
                                  "quantity": filled_quantity, "option_symbol": position.get("option_symbol", ""),
                                  "expiry": position.get("expiry", ""), "option_type": position.get("option_type", ""),
                                  "exit_order_id": position["stop_order_id"], "event": "LIVE_STOP_EXIT_FILLED"}
                        log_row(detail)
                        save_state(state)
                        message = (f"{stamp} {name}: stop filled, entry={entry_price:.2f}, exit={exit_price:.2f}, "
                                   f"move={realized_pct if realized_pct != '' else 'n/a'}%, gross P&L={realized_gross}")
                        print(console_color(message, pnl_color(realized_gross)))
                        continue
                    if status in {"rejected", "cancelled", "canceled", "expired"}:
                        position["stop_status"] = status
                        save_state(state)
                        print(f"{stamp} {name}: ALERT stop order is {status}; position still tracked")
                        continue
                    if proposed_stop > float(position["stop_price"]) and current > proposed_stop:
                        api.modify_order({"order_id": position["stop_order_id"], "quantity": position["quantity"],
                            "validity": "DAY", "price": 0, "order_type": "SL-M", "disclosed_quantity": 0,
                            "trigger_price": proposed_stop, "market_protection": -1})
                        position["stop_price"] = proposed_stop
                        position["stop_status"] = status
                        stop_updated = True
                    elif current <= float(position["stop_price"]):
                        position["stop_status"] = status or "unknown"
                        save_state(state)
                        print(f"{stamp} {name}: option touched trailing stop; waiting for broker order execution (status={status})")
                        continue
                else:
                    position["stop_price"] = proposed_stop
                    if current <= position["stop_price"]:
                        state["positions"].pop(name)
                        detail = {"timestamp": stamp, "index": name, "rsi_1m": round(value, 2),
                                  "instrument_key": position["instrument_key"], "position_ltp": current,
                                  "entry_price": entry_price, "peak_ltp": peak, "stop_price": position["stop_price"],
                                  "exit_price": current, "option_ltp": current,
                                  "option_move_pct": round(option_move_pct, 2),
                                  "pnl_per_unit": round(pnl_per_unit, 2), "gross_pnl": round(gross_pnl, 2),
                                  "quantity": position.get("quantity", 1),
                                  "option_symbol": position.get("option_symbol", ""),
                                  "expiry": position.get("expiry", ""), "option_type": position.get("option_type", ""),
                                  "event": "PAPER_TRAILING_STOP_EXIT" if peak > entry_price else "PAPER_STOP_LOSS_EXIT"}
                        log_row(detail)
                        save_state(state)
                        message = (f"{stamp} {name}: paper exit at {current:.2f}; entry={entry_price:.2f}, "
                                   f"move={option_move_pct:+.2f}%, gross P&L={gross_pnl:+.2f}, "
                                   f"peak={peak:.2f}, stop={position['stop_price']:.2f}")
                        print(console_color(message, pnl_color(gross_pnl)))
                        continue

                event = "LIVE_TRAILING_STOP_UPDATED" if stop_updated else "POSITION_OPEN"
                save_state(state)
                option_symbol = position.get("option_symbol", "")
                expiry = position.get("expiry", "")
                monitor_row = {"timestamp": stamp, "index": name, "event": event, "index_ltp": spot,
                    "option_type": position.get("option_type", ""), "option_side": "BUY",
                    "option_symbol": option_symbol, "expiry": expiry, "strike": position.get("strike", ""),
                    "instrument_key": position["instrument_key"], "option_ltp": current,
                    "entry_price": entry_price, "peak_ltp": peak, "stop_price": position["stop_price"],
                    "option_move_pct": round(option_move_pct, 2), "pnl_per_unit": round(pnl_per_unit, 2),
                    "gross_pnl": round(gross_pnl, 2), "entry_price_source": position.get("entry_price_source", ""),
                    "trailing_active": trailing_active,
                    "trend_direction": position.get("trend_direction", "")}
                log_row(monitor_row)
                print(f"{stamp} {name}: position open, index LTP={spot:.2f}, {option_symbol} expiry={expiry}, "
                      f"option LTP={current:.2f}, move={option_move_pct:+.2f}%, gross P&L={gross_pnl:+.2f}, "
                      f"peak={peak:.2f}, stop={position['stop_price']:.2f}, "
                      f"trailing={'active' if trailing_active else 'waiting'}, {event}")
                continue
            if now.time() >= clock_time(15, 20):
                print(f"{stamp} {name}: new entries disabled after 15:20 IST")
                continue
            if adx_value is None or adx_value < args.adx_min:
                had_observations = trend_state.pop(name, None) is not None
                had_start_time = trend_started.pop(name, None) is not None
                if had_observations or had_start_time:
                    save_state(state)
                adx_text = f"{adx_value:.2f}" if adx_value is not None else "unavailable"
                reason = "unavailable" if adx_value is None else f"below {args.adx_min:.2f}"
                log_row({"timestamp": stamp, "index": name, "event": "RISK_FILTER_BLOCK",
                         "rsi_1m": round(value, 2), "adx": adx_value, "adx_period": args.adx_period,
                         "adx_min": args.adx_min, "reason": f"ADX {reason}"})
                print(f"{stamp} {name}: no new entry; ADX({args.adx_period})={adx_text} {reason}")
                continue
            direction = ("BEARISH" if value < args.rsi_bearish_below
                         else "BULLISH" if value > args.rsi_bullish_above else "NEUTRAL")
            # Follow the confirmed market direction: bullish buys calls, bearish buys puts.
            option_type = "CE" if direction == "BULLISH" else "PE" if direction == "BEARISH" else None
            candidate_contract = select_contract(api, market, spot, option_type) if option_type else None
            candidate_option_ltp = api.quote(candidate_contract["instrument_key"]) if candidate_contract else None
            sampled_at = now.timestamp()
            samples = trend_state.setdefault(name, [])
            if samples:
                gap = sampled_at - float(samples[-1]["time"])
                direction_changed = samples[-1]["direction"] != direction
                if direction_changed or gap > max(args.interval * 3, 30):
                    samples.clear()
                    trend_started[name] = sampled_at
            if name not in trend_started:
                trend_started[name] = sampled_at
            samples.append({"time": sampled_at, "spot": spot, "direction": direction})
            initial_windows = state.setdefault("initial_confirmation_done", {})
            session_date = now.date().isoformat()
            market_open = now.replace(hour=9, minute=15, second=0, microsecond=0)
            initial_window_done = (initial_windows.get(name) == session_date
                                   or now >= market_open + timedelta(minutes=args.initial_confirmation_minutes))
            window_minutes = (args.confirmation_minutes if initial_window_done
                              else args.initial_confirmation_minutes)
            # Keep one polling interval beyond the nominal window so the
            # first sample is not discarded before elapsed can reach the gate.
            cutoff = sampled_at - window_minutes * 60 - args.interval
            samples[:] = [sample for sample in samples if float(sample["time"]) >= cutoff]

            raw_elapsed = max(0.0, sampled_at - float(trend_started[name]))
            elapsed = min(window_minutes * 60, raw_elapsed)
            if initial_window_done and initial_windows.get(name) != session_date:
                initial_windows[name] = session_date
                save_state(state)
            spot_change_pct = ((spot / float(samples[0]["spot"])) - 1) * 100 if samples[0]["spot"] else 0.0
            same_direction = sum(sample["direction"] == direction for sample in samples) / len(samples)
            persistence_agrees = same_direction >= args.confirmation_rsi_fraction
            price_action_agrees = (
                (direction == "BULLISH" and volume.get("signal_close", 0) > volume.get("previous_high", 0))
                or (direction == "BEARISH" and volume.get("signal_close", 0) < volume.get("previous_low", 0))
            )
            volume_spike = bool(volume.get("spike"))
            volume_fast_track = volume_spike and price_action_agrees
            price_agrees = ((direction == "BEARISH" and spot_change_pct <= -args.min_trend_pct)
                            or (direction == "BULLISH" and spot_change_pct >= args.min_trend_pct))
            confirmed = (direction != "NEUTRAL" and elapsed >= window_minutes * 60
                         and (persistence_agrees or volume_fast_track) and price_agrees)
            if not confirmed or opening_pause:
                candidate_side = "CALL" if option_type == "CE" else "PUT" if option_type == "PE" else "NONE"
                candidate_symbol = candidate_contract.get("trading_symbol", "") if candidate_contract else ""
                candidate_expiry = candidate_contract.get("expiry", "") if candidate_contract else ""
                candidate_strike = candidate_contract.get("strike_price", "") if candidate_contract else ""
                candidate_ltp = candidate_option_ltp if candidate_option_ltp is not None else ""
                log_row({"timestamp": stamp, "index": name, "event": "TREND_OBSERVATION", "index_ltp": spot,
                    "rsi_1m": round(value, 2), "trend_direction": direction,
                    "adx": round(adx_value, 2), "adx_period": args.adx_period,
                    "candidate_option_type": option_type or "", "candidate_option": candidate_side,
                    "option_symbol": candidate_symbol, "expiry": candidate_expiry,
                    "strike": candidate_strike, "option_ltp": candidate_ltp,
                    "confirmation_elapsed_seconds": round(elapsed, 1),
                    "confirmation_required_seconds": window_minutes * 60,
                    "spot_change_pct": round(spot_change_pct, 4),
                    "rsi_persistence_pct": round(same_direction * 100, 1),
                    "volume_current": volume.get("current", 0),
                    "volume_average_20": volume.get("average", 0),
                    "volume_baseline_count": volume.get("baseline_count", 0),
                    "volume_ratio": round(volume.get("ratio", 0), 2),
                    "volume_spike": volume_spike, "price_action_confirmed": price_action_agrees,
                    "price_action_close": volume.get("signal_close", 0),
                    "previous_candle_high": volume.get("previous_high", 0),
                    "previous_candle_low": volume.get("previous_low", 0),
                    "volume_fast_track": volume_fast_track, "confirmation_ready": confirmed,
                    "entry_blocked_reason": "OPENING_PAUSE" if opening_pause else "",
                    "trend_confirmed": False})
                save_state(state)
                message = (f"{stamp} {name}: observing index LTP={spot:.2f}, RSI={value:.2f}, "
                           f"ADX({args.adx_period})={adx_value:.2f}, direction={direction}, "
                           f"candidate={candidate_side}")
                if candidate_contract:
                    message += (f", option={candidate_symbol} expiry={candidate_expiry} "
                                f"strike={candidate_strike} option_LTP={candidate_option_ltp:.2f}")
                message += (f", spot_change={spot_change_pct:+.3f}%, "
                            f"RSI_persistence={same_direction:.0%}, "
                            f"volume={volume.get('current', 0):.0f}/avg20="
                            f"{volume.get('average', 0):.0f} ({volume.get('ratio', 0):.2f}x, "
                            f"baseline={volume.get('baseline_count', 0)}/20), "
                            f"volume_spike={'YES' if volume_spike else 'no'}, "
                            f"price_action={'YES' if price_action_agrees else 'no'} "
                            f"(close={volume.get('signal_close', 0):.2f}, "
                            f"prior_H/L={volume.get('previous_high', 0):.2f}/"
                            f"{volume.get('previous_low', 0):.2f}), "
                            f"volume_fast_track={'YES' if volume_fast_track else 'no'}, "
                            f"window={elapsed:.0f}/{window_minutes * 60:.0f}s, "
                            f"confirmation_ready={'YES' if confirmed else 'no'}")
                if opening_pause:
                    message += ", entry_blocked=opening_pause until 09:20 IST"
                print(message)
                continue
            trend_state.pop(name, None)
            trend_started.pop(name, None)
            contract = candidate_contract
            option_ltp = candidate_option_ltp
            detail = {"timestamp": stamp, "index": name, "spot": spot, "index_ltp": spot, "rsi_1m": round(value, 2),
                      "adx": round(adx_value, 2), "adx_period": args.adx_period, "adx_min": args.adx_min,
                      "signal": "BULLISH_BUY_CALL" if option_type == "CE" else "BEARISH_BUY_PUT",
                      "option_type": option_type, "option_side": "BUY", "trend_direction": direction,
                      "trend_confirmed": True, "spot_change_pct": round(spot_change_pct, 4),
                      "rsi_persistence_pct": round(same_direction * 100, 1),
                      "confirmation_elapsed_seconds": round(elapsed, 1),
                      "confirmation_required_seconds": window_minutes * 60,
                      "volume_current": volume.get("current", 0),
                      "volume_average_20": volume.get("average", 0),
                      "volume_baseline_count": volume.get("baseline_count", 0),
                      "volume_ratio": round(volume.get("ratio", 0), 2),
                      "volume_spike": volume_spike,
                      "price_action_confirmed": price_action_agrees,
                      "price_action_close": volume.get("signal_close", 0),
                      "previous_candle_high": volume.get("previous_high", 0),
                      "previous_candle_low": volume.get("previous_low", 0),
                      "volume_fast_track": volume_fast_track,
                      "option_symbol": contract.get("trading_symbol"), "instrument_key": contract["instrument_key"],
                      "expiry": contract["expiry"], "strike": contract["strike_price"], "option_ltp": option_ltp,
                      "entry_price": option_ltp, "option_move_pct": 0.0, "gross_pnl": 0.0}
            if args.live:
                quantity = int(contract.get("lot_size", 0)) * args.lots
                if quantity <= 0:
                    raise RuntimeError("Invalid contract lot_size")
                entry = api.order({"quantity": quantity, "product": "D", "validity": "DAY", "price": 0,
                    "instrument_token": contract["instrument_key"], "order_type": "MARKET", "transaction_type": "BUY",
                    "disclosed_quantity": 0, "trigger_price": 0, "is_amo": False, "market_protection": -1, "slice": False})
                tick_size = float(contract.get("tick_size", 0.05))
                stop = floor_to_tick(option_ltp * (1 - args.stop_loss_pct / 100), tick_size)
                exit_order = api.order({"quantity": quantity, "product": "D", "validity": "DAY", "price": 0,
                    "instrument_token": contract["instrument_key"], "order_type": "SL-M", "transaction_type": "SELL",
                    "disclosed_quantity": 0, "trigger_price": stop, "is_amo": False, "market_protection": -1, "slice": False})
                state["positions"][name] = {"instrument_key": contract["instrument_key"], "stop_price": stop,
                    "entry_price": option_ltp, "peak_ltp": option_ltp, "tick_size": tick_size, "quantity": quantity,
                    "trailing_active": False,
                    "product": "D",
                    "entry_order_id": entry.get("order_id"), "stop_order_id": exit_order.get("order_id"),
                    "option_type": option_type, "option_symbol": contract.get("trading_symbol"),
                    "expiry": contract["expiry"], "strike": contract["strike_price"],
                    "trend_direction": direction, "entry_price_source": "QUOTE_ESTIMATE"}
                detail.update({"event": "LIVE_ORDERS_SUBMITTED", "entry_order_id": entry.get("order_id"),
                               "stop_order_id": exit_order.get("order_id"), "stop_price": stop, "quantity": quantity})
            else:
                detail["event"] = "PAPER_ENTRY"
                tick_size = float(contract.get("tick_size", 0.05))
                detail["stop_price"] = floor_to_tick(option_ltp * (1 - args.stop_loss_pct / 100), tick_size)
                state["positions"][name] = {"instrument_key": contract["instrument_key"],
                    "stop_price": detail["stop_price"], "entry_price": option_ltp, "peak_ltp": option_ltp,
                    "tick_size": tick_size, "quantity": int(contract.get("lot_size", 0)) * args.lots,
                    "trailing_active": False,
                    "product": "D",
                    "option_type": option_type, "option_symbol": contract.get("trading_symbol"),
                    "expiry": contract["expiry"], "strike": contract["strike_price"],
                    "trend_direction": direction, "entry_price_source": "PAPER_ENTRY_LTP"}
            log_row(detail)
            message = (f"{stamp} {name}: {detail['signal']} index LTP={spot:.2f}, RSI={value:.2f}, "
                       f"option={contract.get('trading_symbol')} type={option_type} expiry={contract['expiry']} "
                       f"strike={contract['strike_price']} option LTP={option_ltp:.2f}, "
                       f"RSI_persistence={same_direction:.0%}, "
                       f"volume={volume.get('ratio', 0):.2f}x avg20 "
                       f"baseline={volume.get('baseline_count', 0)}/20, "
                       f"price_action={'YES' if price_action_agrees else 'no'}, "
                       f"fast_track={'YES' if volume_fast_track else 'no'}, "
                       f"confirmation_window={window_minutes:.0f}m {detail['event']}")
            print(console_color(message, ANSI_BLUE))
            save_state(state)
        except (requests.RequestException, KeyError, ValueError, RuntimeError) as exc:
            print(f"{now:%H:%M:%S} {name}: cycle failed: {exc}")


class DemoUpstox:
    """Synthetic quote and candle source for offline strategy replay."""

    UNDERLYING_KEY = "BSE_INDEX|SENSEX"
    is_demo = True
    CALL_KEY = "DEMO|SENSEX_CE"
    PUT_KEY = "DEMO|SENSEX_PE"

    def __init__(self, direction):
        self.tick = None
        self.direction = direction

    def set_tick(self, tick):
        self.tick = tick

    def candles(self, key):
        spot = float(self.tick["spot"])
        offset = 1 if self.direction == "BEARISH" else -1
        return [spot + offset * (14 - index) * 2 for index in range(15)]

    def volume_signal(self, key, multiplier):
        current = float(self.tick.get("volume", 1000))
        average = float(self.tick.get("average_volume", 1000))
        ratio = current / average if average > 0 else 0.0
        return {"current": current, "average": average, "ratio": ratio,
                "baseline_count": 20,
                "spike": ratio >= multiplier}

    def adx(self, key, period):
        return 25.0

    def market_status(self, exchange):
        return "NORMAL_OPEN"

    def quote(self, key):
        if key == self.UNDERLYING_KEY:
            return float(self.tick["spot"])
        if key == self.CALL_KEY:
            return float(self.tick["call_ltp"])
        if key == self.PUT_KEY:
            return float(self.tick["put_ltp"])
        raise KeyError(f"Unknown demo instrument: {key}")

    def options(self, key):
        expiry = (datetime.now(IST).date() + timedelta(days=14)).isoformat()
        return [
            {"instrument_type": "CE", "expiry": expiry, "strike_price": 85000,
             "instrument_key": self.CALL_KEY, "trading_symbol": "DEMO SENSEX 85000 CE",
             "lot_size": 1, "tick_size": 0.05},
            {"instrument_type": "PE", "expiry": expiry, "strike_price": 85000,
             "instrument_key": self.PUT_KEY, "trading_symbol": "DEMO SENSEX 85000 PE",
             "lot_size": 1, "tick_size": 0.05},
        ]


def run_demo(args):
    """Replay synthetic market data through the regular paper strategy path."""
    global STATE_FILE, LOG_FILE
    run_id = datetime.now(IST).strftime("%Y%m%d_%H%M%S_%f")
    output_dir = os.path.join(ROOT, "demo_runs", run_id)
    os.makedirs(output_dir, exist_ok=False)
    simulated_open = datetime.now(IST).replace(hour=9, minute=15, second=0, microsecond=0)
    total_seconds = 8 * 60
    tick_count = int(total_seconds / args.interval)
    results = []
    for scenario, direction in (("bearish_put", "BEARISH"), ("bullish_call", "BULLISH")):
        scenario_dir = os.path.join(output_dir, scenario)
        os.makedirs(scenario_dir, exist_ok=False)
        STATE_FILE = os.path.join(scenario_dir, "option_scheduler_state.json")
        LOG_FILE = os.path.join(scenario_dir, "option_signals.csv")
        state = {"positions": {}, "trend_observations": {}}
        api = DemoUpstox(direction)
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            for tick_number in range(tick_count + 1):
                elapsed = tick_number * args.interval
                trend_sign = -1 if direction == "BEARISH" else 1
                spot = 85000 * (1 + trend_sign * 0.003 * elapsed / 300)
                # Premium rises after confirmation, reaches a peak, then
                # falls through the configured trailing stop.
                premium_rise = min(max(elapsed - 300, 0), 120) / 6
                premium_fall = max(elapsed - 420, 0) * 0.3
                api.set_tick({"spot": spot, "call_ltp": 100 + premium_rise - premium_fall,
                              "put_ltp": 100 + premium_rise - premium_fall})
                run_cycle(api, args, state, now=simulated_open + timedelta(seconds=elapsed))
        events = [line for line in captured.getvalue().splitlines()
                  if "PAPER_ENTRY" in line or "paper exit at" in line or "cycle failed" in line]
        results.append((scenario, events))

    print("Offline paper replay finished; no Upstox connection or orders were used.")
    print(f"Simulated market period: 09:15 to 09:23 IST; interval={args.interval:g}s")
    print(f"Replay outputs: {output_dir}")
    for scenario, events in results:
        print(f"{scenario}:")
        for line in events:
            print(f"- {line}")
        if not events:
            print("- No entry or exit occurred; check confirmation settings.")


def main():
    capture_console_output()
    parser = argparse.ArgumentParser(description="Upstox 3-second index option RSI scheduler")
    parser.add_argument("--indices", nargs="+", choices=UNDERLYINGS, default=list(UNDERLYINGS))
    parser.add_argument("--interval", type=float, default=3.0, help="Polling interval in seconds")
    parser.add_argument("--rsi-period", type=int, default=14)
    parser.add_argument("--rsi-bearish-below", type=float, default=45.0,
                        help="RSI below this is bearish; default 45")
    parser.add_argument("--rsi-bullish-above", type=float, default=50.0,
                        help="RSI above this is bullish; default 50")
    parser.add_argument("--adx-period", type=int, default=14,
                        help="ADX lookback period for new-entry trend-strength filtering")
    parser.add_argument("--adx-min", type=float, default=18.0,
                        help="Block new entries when ADX is below this value")
    parser.add_argument("--stop-loss-pct", type=float, default=10.0)
    parser.add_argument("--trailing-stop-pct", type=float, default=5.0,
                        help="Exit after option LTP falls this percentage from its peak")
    parser.add_argument("--trailing-activation-pct", type=float, default=5.0,
                        help="Activate trailing stop after the option gains this percentage")
    parser.add_argument("--initial-confirmation-minutes", type=float, default=2.0,
                        help="First confirmation window per index in the session")
    parser.add_argument("--confirmation-minutes", type=float, default=1.0,
                        help="Confirmation window after the initial window per index")
    parser.add_argument("--min-trend-pct", type=float, default=0.05,
                        help="Minimum index move in the RSI direction during confirmation")
    parser.add_argument("--confirmation-rsi-fraction", type=float, default=0.7,
                        help="Required share of confirmation samples with the same RSI direction")
    parser.add_argument("--volume-spike-multiplier", type=float, default=2.0,
                        help="Volume fast-track threshold versus the previous 20 completed 1-minute candles")
    parser.add_argument("--lots", type=int, default=1)
    parser.add_argument("--live", action="store_true", help="Submit live market entries and broker SL-M exits")
    parser.add_argument("--demo", action="store_true",
                        help="Replay synthetic sample data offline in paper mode")
    args = parser.parse_args()
    if (args.interval <= 0 or args.rsi_period < 2 or args.adx_period < 2 or args.lots < 1
            or not 0 <= args.rsi_bearish_below < args.rsi_bullish_above <= 100
            or not 0 <= args.adx_min <= 100
            or not 0 < args.stop_loss_pct < 100 or not 0 < args.trailing_stop_pct < 100
            or not 0 <= args.trailing_activation_pct < 100
            or args.initial_confirmation_minutes <= 0 or args.confirmation_minutes <= 0
            or args.min_trend_pct < 0
            or args.volume_spike_multiplier <= 0
            or not 0 < args.confirmation_rsi_fraction <= 1):
        parser.error("interval, RSI period, lots, stop settings, or trend confirmation settings are invalid")
    if args.demo:
        if args.live:
            parser.error("--demo cannot be combined with --live")
        run_demo(args)
        return
    api = Upstox(token_from_env())
    state = load_state()
    # Require a full fresh observation window after each scheduler start.
    state["trend_observations"] = {}
    state["trend_started_at"] = {}
    save_state(state)
    print(f"Starting {'LIVE' if args.live else 'PAPER'} scheduler; interval={args.interval:g}s; Ctrl-C to stop")
    while True:
        started = time.monotonic()
        run_cycle(api, args, state)
        time.sleep(max(0, args.interval - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
