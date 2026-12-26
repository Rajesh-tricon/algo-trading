"""Download daily historical candles for the first 10 supplied symbols.

Requirements: pandas and requests

Input:  springpad-alpha-investing.csv (must contain a "symbol" column)
Config: UPSTOX_ACCESS_TOKEN in the .env file beside this script
Output: springpad-alpha-investing-historical.csv

Upstox access tokens expire each day. Generate a current token in Upstox and
put it in .env as UPSTOX_ACCESS_TOKEN=your_token before running this script.
"""

import gzip
import json
import os
import sys
import time
from datetime import date, timedelta
from urllib.parse import quote

import pandas as pd
import requests


SCRIPT_FOLDER = os.path.dirname(os.path.abspath(__file__))
INPUT_FILE = os.path.join(SCRIPT_FOLDER, "springpad-alpha-investing.csv")
OUTPUT_FILE = os.path.join(SCRIPT_FOLDER, "springpad-alpha-investing-historical.csv")
ENV_FILE = os.path.join(SCRIPT_FOLDER, ".env")

# Upstox publishes the NSE instrument master as a compressed JSON file.
NSE_INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
HISTORICAL_CANDLE_URL = "https://api.upstox.com/v3/historical-candle"
LOOKBACK_DAYS = 180
MAX_STOCKS = 10


def read_env_file(path):
    """Read basic KEY=value entries without adding a dotenv dependency."""
    if not os.path.exists(path):
        raise FileNotFoundError(f"Could not find .env file: {path}")

    values = {}
    with open(path, "r", encoding="utf-8") as env_file:
        for line in env_file:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("\"'")
    return values


def load_nse_equity_instruments():
    """Download instrument keys and trading symbols for NSE equities."""
    response = requests.get(NSE_INSTRUMENTS_URL, timeout=60)
    response.raise_for_status()
    instruments = json.loads(gzip.decompress(response.content).decode("utf-8"))
    return {
        str(item.get("trading_symbol", "")).strip().upper(): item["instrument_key"]
        for item in instruments
        if item.get("segment") == "NSE_EQ"
        and item.get("instrument_type") == "EQ"
        and item.get("trading_symbol")
        and item.get("instrument_key")
    }


def get_daily_candles(instrument_key, from_date, to_date, access_token):
    """Call Upstox Historical Candle Data V3 for one NSE instrument."""
    encoded_key = quote(instrument_key, safe="")
    url = (
        f"{HISTORICAL_CANDLE_URL}/{encoded_key}/days/1/"
        f"{to_date.isoformat()}/{from_date.isoformat()}"
    )
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {access_token}",
    }
    response = requests.get(url, headers=headers, timeout=30)
    response.raise_for_status()
    payload = response.json()
    return payload.get("data", {}).get("candles", [])


def main():
    if not os.path.exists(INPUT_FILE):
        raise FileNotFoundError(
            f"Could not find {INPUT_FILE}. Create it with a 'symbol' column "
            "containing the 10 stock symbols."
        )

    env_values = read_env_file(ENV_FILE)
    access_token = env_values.get("UPSTOX_ACCESS_TOKEN")
    if not access_token:
        raise ValueError(
            "Add a current Upstox access token to .env as "
            "UPSTOX_ACCESS_TOKEN=your_token"
        )

    stocks = pd.read_csv(INPUT_FILE)
    symbol_column = next(
        (column for column in stocks.columns if str(column).strip().lower() == "symbol"),
        None,
    )
    if symbol_column is None:
        raise ValueError("The input CSV must contain a column named 'symbol'.")

    symbols = (
        stocks[symbol_column]
        .dropna()
        .astype(str)
        .str.strip()
        .str.upper()
        .drop_duplicates()
        .head(MAX_STOCKS)
        .tolist()
    )
    if not symbols:
        raise ValueError("No stock symbols were found in the input CSV.")

    print("Downloading Upstox NSE instrument list...")
    instrument_keys = load_nse_equity_instruments()
    to_date = date.today()
    from_date = to_date - timedelta(days=LOOKBACK_DAYS)
    rows = []
    problems = []

    for index, symbol in enumerate(symbols, start=1):
        instrument_key = instrument_keys.get(symbol)
        if not instrument_key:
            problems.append(f"{symbol}: no NSE equity instrument key found")
            continue

        try:
            candles = get_daily_candles(
                instrument_key, from_date, to_date, access_token
            )
            for candle in candles:
                # Upstox candle format: timestamp, open, high, low, close,
                # volume, open interest.
                rows.append(
                    {
                        "symbol": symbol,
                        "date": pd.to_datetime(candle[0]).date(),
                        "open": candle[1],
                        "high": candle[2],
                        "low": candle[3],
                        "close": candle[4],
                        "volume": candle[5],
                        "open_interest": candle[6],
                    }
                )
            print(f"Downloaded {index}/{len(symbols)}: {symbol}")
        except (requests.RequestException, KeyError, IndexError, ValueError) as error:
            problems.append(f"{symbol}: {error}")

        time.sleep(0.3)

    columns = [
        "symbol",
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "open_interest",
    ]
    history = pd.DataFrame(rows, columns=columns)
    if not history.empty:
        history = history.sort_values(["symbol", "date"]).reset_index(drop=True)
        history.to_csv(OUTPUT_FILE, index=False)
        print(f"\nSaved {len(history)} candle row(s) to: {OUTPUT_FILE}")
    else:
        print("\nNo candle data was returned; no output CSV was created.")

    if problems:
        print("\nSymbols with issues:")
        for problem in problems:
            print(f"- {problem}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nDownload cancelled.")
        sys.exit(1)
    except Exception as error:
        print(f"\nDownload stopped: {error}")
        sys.exit(1)
