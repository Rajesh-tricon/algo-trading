"""A review-first Upstox trading research platform.

Commands:
  python3 trading_platform.py buy-scan
  python3 trading_platform.py sell-scan
  python3 trading_platform.py place-order --side BUY --symbol SYMBOL \
      --quantity 1 --order-type LIMIT --price 100

Scans only create reports. Order placement is a separate command, checks the
latest relevant report, displays the full order, and requires an exact typed
confirmation before it sends anything to Upstox.
"""

import argparse
import csv
import gzip
from html.parser import HTMLParser
import io
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from urllib.parse import quote, urljoin
from zoneinfo import ZoneInfo

import pandas as pd
import requests


ROOT = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(ROOT, ".env")
CONFIG_FILE = os.path.join(ROOT, "strategy_config.json")

NIFTY100_CSV_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty100list.csv"
NSE_INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
UPSTOX_API = "https://api.upstox.com"
UPSTOX_ORDER_API = "https://api-hft.upstox.com/v3/order/place"
NSE_INDEX_PAGE = "https://www.nseindia.in/market-data/live-equity-market?symbol=NIFTY%20100"
NSE_INDEX_DATA = "https://www.nseindia.in/api/equity-stock-indices"
SCREENER_FILTER_URL = "https://www.screener.in/screens/2139952/roceroepeg/"
SCREENER_FILTER_QUERY = (
    "Sales growth >10% AND Sales growth 10Years > 10% AND Return on equity >15% "
    "AND Average return on capital employed 10Years > 15% AND Market Capitalization > 5000 "
    "AND 100*((High price - Current price )/High price) <15 AND PEG Ratio <=2"
)

BUY_REPORT = os.path.join(ROOT, "buy_recommendations.csv")
BUY_SCAN_LATEST = os.path.join(ROOT, "nifty100_scan_latest.csv")
BUY_SCAN_HISTORY = os.path.join(ROOT, "nifty100_scan_history.csv")
SELL_REPORT = os.path.join(ROOT, "sell_review.csv")
ORDER_LOG = os.path.join(ROOT, "order_log.csv")
CALENDAR_DAYS_HISTORY = 400  # enough calendar days for 252 trading sessions (52 weeks)
TIMEZONE = ZoneInfo("Asia/Kolkata")


def read_env_file():
    """Read simple KEY=value entries from .env without printing secrets."""
    if not os.path.exists(ENV_FILE):
        raise FileNotFoundError(f"Missing .env file: {ENV_FILE}")
    values = {}
    with open(ENV_FILE, "r", encoding="utf-8") as env_file:
        for line in env_file:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("\"'")
    return values


def get_access_token():
    token = read_env_file().get("UPSTOX_ACCESS_TOKEN")
    if not token:
        raise ValueError("Add a current UPSTOX_ACCESS_TOKEN to .env")
    return token


def load_strategy_config():
    with open(CONFIG_FILE, "r", encoding="utf-8") as config_file:
        return json.load(config_file)


def upstox_get(path, token, params=None):
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    response = requests.get(
        f"{UPSTOX_API}{path}", headers=headers, params=params, timeout=30
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("status") == "error":
        raise RuntimeError(payload.get("errors", payload))
    return payload.get("data", {})


def load_nse_instruments():
    """Read Upstox's daily instrument master for NSE cash equities."""
    response = requests.get(NSE_INSTRUMENTS_URL, timeout=60)
    response.raise_for_status()
    records = json.loads(gzip.decompress(response.content).decode("utf-8"))
    by_symbol = {}
    for row in records:
        if row.get("segment") != "NSE_EQ" or row.get("instrument_type") != "EQ":
            continue
        symbol = str(row.get("trading_symbol", "")).strip().upper()
        if symbol and row.get("instrument_key"):
            by_symbol.setdefault(symbol, row)
    return records, by_symbol


def fetch_nifty100_constituents():
    """Download the current NIFTY 100 constituents and industry labels."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; TradingResearch/1.0)"}
    response = requests.get(NIFTY100_CSV_URL, headers=headers, timeout=30)
    response.raise_for_status()
    constituents = pd.read_csv(io.BytesIO(response.content))
    lookup = {str(col).strip().lower(): col for col in constituents.columns}
    required = {"symbol": "symbol", "company name": "company", "industry": "industry", "isin code": "isin"}
    rename = {}
    for source, target in required.items():
        if source not in lookup:
            raise ValueError(
                "NIFTY 100 CSV is missing expected columns. "
                f"Found: {list(constituents.columns)}"
            )
        rename[lookup[source]] = target
    constituents = constituents.rename(columns=rename)
    constituents = constituents[["symbol", "company", "industry", "isin"]].copy()
    constituents = constituents.dropna(subset=["symbol", "company", "industry", "isin"])
    for column in constituents.columns:
        constituents[column] = constituents[column].astype(str).str.strip()
    return constituents.drop_duplicates(subset="symbol")


def fetch_market_caps():
    """Fetch free-float market caps from NSE's current NIFTY 100 endpoint.

    Upstox's quote API does not provide individual-company market cap, so this
    uses NSE's public NIFTY 100 index snapshot for the market-cap ranking only.
    NSE supplies ffmc in rupees; convert it to crore rupees before reporting.
    """
    session = requests.Session()
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Referer": NSE_INDEX_PAGE,
        "Origin": "https://www.nseindia.in",
    }
    session.get(NSE_INDEX_PAGE, headers=headers, timeout=30)
    response = session.get(
        NSE_INDEX_DATA,
        params={"index": "NIFTY 100"},
        headers=headers,
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("data", [])
    caps = {}
    market_cap_basis = {}
    for row in rows:
        symbol = str(row.get("symbol", "")).strip().upper()
        value = None
        basis = None
        for field, label in (
            ("marketCap", "total market cap (INR crore)"),
            ("totalMarketCap", "total market cap (INR crore)"),
            ("ffmc", "free-float market cap (INR crore)"),
        ):
            if row.get(field) is not None:
                value = row[field]
                basis = label
                break
        if symbol and value is not None:
            try:
                cap_value = float(str(value).replace(",", ""))
                if field == "ffmc":
                    cap_value /= 10_000_000
                caps[symbol] = cap_value
                market_cap_basis[symbol] = basis
            except (TypeError, ValueError):
                continue
    if not caps:
        raise RuntimeError(
            "NSE did not return market-cap values. The NSE endpoint may be "
            "unavailable or may have changed its response format."
        )
    return caps, market_cap_basis


def normalize_company_name(value):
    """Normalize company labels for matching Screener rows to NSE constituents."""
    value = str(value).upper().replace("&", " AND ")
    value = re.sub(r"\b(LIMITED|LTD|COMPANY|CO|CORPORATION|CORP)\b", "", value)
    return re.sub(r"[^A-Z0-9]", "", value)


class ScreenerTableParser(HTMLParser):
    """Read public Screener result rows and pagination without extra packages."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_results = False
        self.in_row = False
        self.in_cell = False
        self.cell_text = []
        self.row = []
        self.rows = []
        self.company_href = ""
        self.row_links = []
        self.next_page = None
        self.page_links = []
        self.query_text = []
        self.in_query = False
        self.full_text = []
        self.response_text = ""

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("value"):
            self.full_text.append(attrs["value"])
        classes = attrs.get("class", "").split()
        if tag == "table" and (
            attrs.get("id") == "results-table" or "data-table" in classes
        ):
            self.in_results = True
        if tag == "tr" and self.in_results:
            self.in_row, self.row, self.row_links = True, [], []
        if tag in ("td", "th") and self.in_row:
            self.in_cell, self.cell_text = True, []
        if tag == "a":
            href = attrs.get("href", "")
            if self.in_row and href.startswith("/company/"):
                self.company_href = href
            if ("/screens/2139952/" in href or href.startswith("?")) and ("page=" in href or "/page/" in href):
                page_match = re.search(r"[?&]page=(\d+)", href) or re.search(r"/page/(\d+)", href)
                if page_match:
                    self.page_links.append((int(page_match.group(1)), href))
        if tag in ("p", "div", "span") and "query" in classes:
            self.in_query = True

    def handle_data(self, data):
        self.full_text.append(data)
        if self.in_cell:
            self.cell_text.append(data)
        if self.in_query:
            self.query_text.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.in_cell:
            self.row.append(" ".join(" ".join(self.cell_text).split()))
            self.in_cell = False
            self.cell_text = []
        elif tag == "tr" and self.in_row:
            if self.row:
                self.rows.append((self.row, self.company_href))
            self.row, self.row_links = [], []
            self.company_href = ""
            self.in_row = False
        elif tag == "table" and self.in_results:
            self.in_results = False
        elif tag in ("p", "div", "span") and self.in_query:
            self.in_query = False


def parse_screener_results(url):
    """Fetch one public result page and return rows and its next-page link."""
    response = requests.get(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; TradingResearch/1.0)"},
        timeout=30,
    )
    response.raise_for_status()
    parser = ScreenerTableParser()
    parser.feed(response.text)
    parser.response_text = " ".join(parser.full_text)
    current_match = re.search(r"[?&]page=(\d+)", url) or re.search(r"/page/(\d+)", url)
    current_page = int(current_match.group(1)) if current_match else 1
    later_pages = [item for item in parser.page_links if item[0] > current_page]
    if later_pages:
        parser.next_page = min(later_pages)[1]
    return parser


def fetch_screener_filtered_stocks(stocks):
    """Use the public Screener query as the authoritative fundamentals filter.

    The public screen applies all seven fundamental/valuation filters. We
    match its passing rows to the NSE constituent list; missing or ambiguous
    matches are never treated as passes.
    """
    first = parse_screener_results(SCREENER_FILTER_URL)
    normalize_query = lambda value: re.sub(r"\s+", " ", value).strip().lower()
    if normalize_query(SCREENER_FILTER_QUERY) not in normalize_query(first.response_text):
        raise RuntimeError(
            "The public Screener page no longer contains the configured filter query; "
            "no latest scan file was replaced."
        )

    parsers = [first]
    next_url = first.next_page
    seen_pages = {SCREENER_FILTER_URL}
    while next_url and len(parsers) < 20:
        next_url = urljoin(SCREENER_FILTER_URL, next_url)
        if next_url in seen_pages:
            break
        seen_pages.add(next_url)
        page = parse_screener_results(next_url)
        parsers.append(page)
        next_url = page.next_page

    screener_rows = []
    for parser in parsers:
        for cells, href in parser.rows:
            if not href or len(cells) < 14:
                continue
            ticker_match = re.search(r"/company/([^/]+)/", href)
            if not ticker_match:
                continue
            screener_rows.append({
                "screener_symbol": ticker_match.group(1).upper(),
                "screener_company": cells[1],
                "screener_price": cells[2],
                "screener_pe": cells[3],
                "screener_market_cap_cr": cells[4],
                "screener_sales_growth_pct": cells[11],
                "screener_sales_growth_10y_pct": cells[12],
                "screener_roe_pct": cells[13],
                "screener_url": "https://www.screener.in" + href,
            })
    if not screener_rows:
        raise RuntimeError(
            "Screener returned no matching result rows; no latest scan file was replaced."
        )

    # Exact trading-symbol match first, then a conservative company-name match.
    by_symbol = {row["screener_symbol"]: row for row in screener_rows}
    by_name = {}
    for row in screener_rows:
        by_name.setdefault(normalize_company_name(row["screener_company"]), []).append(row)
    matched = {}
    for stock in stocks.itertuples(index=False):
        row = by_symbol.get(stock.symbol_key)
        if row is None:
            name = normalize_company_name(stock.company)
            choices = [candidate for key, items in by_name.items()
                       if key and (key in name or name in key) for candidate in items]
            if len(choices) == 1:
                row = choices[0]
        if row is not None:
            matched[stock.symbol_key] = row
    return matched


def parse_screener_number(value):
    """Convert a Screener table cell to a number, or None if unavailable."""
    try:
        return float(str(value).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None


def save_scan_history(scan_rows):
    """Append a scan while upgrading older history rows to the current schema."""
    columns = list(scan_rows.columns)
    prior_rows = []
    if os.path.exists(BUY_SCAN_HISTORY) and os.path.getsize(BUY_SCAN_HISTORY) > 0:
        with open(BUY_SCAN_HISTORY, "r", newline="", encoding="utf-8") as history_file:
            reader = csv.reader(history_file)
            old_columns = next(reader, [])
            for row_number, row in enumerate(reader, start=2):
                if len(row) == len(old_columns):
                    prior_rows.append(dict(zip(old_columns, row)))
                elif len(row) == len(columns):
                    # Recover rows appended by the first run after the report
                    # schema changed but before its header was upgraded.
                    prior_rows.append(dict(zip(columns, row)))
                else:
                    raise RuntimeError(
                        f"Cannot safely migrate scan history row {row_number}: "
                        f"found {len(row)} columns, expected {len(old_columns)} or {len(columns)}."
                    )
    prior = pd.DataFrame(prior_rows).reindex(columns=columns)
    combined = pd.concat([prior, scan_rows.reindex(columns=columns)], ignore_index=True)
    combined.to_csv(BUY_SCAN_HISTORY, index=False)


def fetch_history(instrument_key, token, from_date, to_date):
    """Fetch daily OHLCV candles using Upstox Historical Candle Data V3."""
    path_key = quote(instrument_key, safe="")
    url = (
        f"{UPSTOX_API}/v3/historical-candle/{path_key}/days/1/"
        f"{to_date.isoformat()}/{from_date.isoformat()}"
    )
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    response = requests.get(url, headers=headers, timeout=30)
    response.raise_for_status()
    candles = response.json().get("data", {}).get("candles", [])
    history = pd.DataFrame(
        candles,
        columns=["date", "open", "high", "low", "close", "volume", "open_interest"],
    )
    if history.empty:
        return history
    history["date"] = pd.to_datetime(history["date"], utc=True).dt.tz_convert(TIMEZONE).dt.date
    history = history.sort_values("date").drop_duplicates("date").reset_index(drop=True)

    # Ignore today's unfinished daily candle when the market is still open.
    now = datetime.now(TIMEZONE)
    if now.time() < datetime.strptime("15:30", "%H:%M").time() and history.iloc[-1]["date"] == now.date():
        history = history.iloc[:-1].reset_index(drop=True)
    return history


def add_indicators(history, config):
    frame = history.copy()
    close = pd.to_numeric(frame["close"], errors="coerce")
    delta = close.diff()
    gains = delta.clip(lower=0)
    losses = -delta.clip(upper=0)
    period = config["rsi_period"]
    average_gain = gains.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    average_loss = losses.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    relative_strength = average_gain / average_loss.replace(0, float("nan"))
    frame["rsi"] = 100 - (100 / (1 + relative_strength))
    frame.loc[(average_loss == 0) & (average_gain > 0), "rsi"] = 100
    frame["sma_50"] = close.rolling(config["sell_sma_period"]).mean()
    frame["prior_breakout_high"] = (
        pd.to_numeric(frame["high"], errors="coerce")
        .shift(1)
        .rolling(config["breakout_period"])
        .max()
    )
    frame["prior_average_volume"] = (
        pd.to_numeric(frame["volume"], errors="coerce")
        .shift(1)
        .rolling(config["breakout_period"])
        .mean()
    )
    frame["return_20d"] = close.pct_change(config["sector_lookback_days"])
    return frame


def fetch_buy_universe():
    constituents = fetch_nifty100_constituents()
    _, instruments_by_symbol = load_nse_instruments()
    market_caps, market_cap_basis = fetch_market_caps()
    constituents["symbol_key"] = constituents["symbol"].str.upper()
    constituents["instrument_key"] = constituents["symbol_key"].map(
        lambda symbol: instruments_by_symbol.get(symbol, {}).get("instrument_key")
    )
    constituents["market_cap_cr"] = constituents["symbol_key"].map(market_caps)
    constituents["market_cap_basis"] = constituents["symbol_key"].map(market_cap_basis)
    constituents = constituents.dropna(subset=["instrument_key", "market_cap_cr"]).copy()
    if constituents.empty:
        raise RuntimeError("No NIFTY 100 names could be matched to Upstox/NSE data.")
    return constituents


def run_buy_scan():
    token = get_access_token()
    config = load_strategy_config()
    stocks = fetch_buy_universe()
    print("Checking current fundamentals against the public Screener filter...")
    screener_matches = fetch_screener_filtered_stocks(stocks)
    print(f"Screener matched {len(screener_matches)} NIFTY 100 constituent(s).")
    scan_time = datetime.now(TIMEZONE)
    today = scan_time.date()
    from_date = today - timedelta(days=CALENDAR_DAYS_HISTORY)
    print(f"Scanning {len(stocks)} NIFTY 100 constituents...")

    histories = {}
    issues = []
    issue_by_symbol = {}
    for number, stock in enumerate(stocks.itertuples(index=False), start=1):
        try:
            history = fetch_history(stock.instrument_key, token, from_date, today)
            if len(history) >= max(config["sell_sma_period"], config["rsi_period"] + 2, config["breakout_period"] + 1):
                histories[stock.symbol_key] = add_indicators(history, config)
            else:
                message = "not enough daily candles"
                issues.append(f"{stock.symbol_key}: {message}")
                issue_by_symbol[stock.symbol_key] = message
        except (requests.RequestException, ValueError, KeyError) as error:
            issue_by_symbol[stock.symbol_key] = str(error)
            issues.append(f"{stock.symbol_key}: {error}")
        if number % 10 == 0 or number == len(stocks):
            print(f"Fetched history for {number}/{len(stocks)} stocks")
        time.sleep(0.08)

    performance = []
    for stock in stocks.itertuples(index=False):
        frame = histories.get(stock.symbol_key)
        if frame is not None and len(frame) > config["sector_lookback_days"]:
            performance.append(
                {
                    "industry": stock.industry,
                    "symbol": stock.symbol_key,
                    "return_20d": float(frame.iloc[-1]["return_20d"]),
                }
            )
    sector_rows = pd.DataFrame(performance)
    if sector_rows.empty:
        raise RuntimeError("Could not calculate industry-group performance.")
    sector_stats = (
        sector_rows.groupby("industry")["return_20d"]
        .agg(sector_return="mean", stock_count="count")
        .reset_index()
    )
    sector_stats = sector_stats[sector_stats["stock_count"] >= config["min_sector_members"]]
    if sector_stats.empty:
        raise RuntimeError("No industry group had enough usable stock history.")
    sector_stats = sector_stats.sort_values("sector_return", ascending=False).reset_index(drop=True)
    sector_stats["sector_rank"] = range(1, len(sector_stats) + 1)
    positive_count = int((sector_stats["sector_return"] > 0).sum())
    sector_cutoff = max(1, int(positive_count * config["sector_top_fraction"])) if positive_count else 0
    strong_sectors = set(
        sector_stats.loc[
            (sector_stats["sector_return"] > 0) & (sector_stats["sector_rank"] <= sector_cutoff),
            "industry",
        ]
    )

    stocks = stocks.merge(sector_stats, on="industry", how="left")
    stocks = stocks.sort_values(["industry", "market_cap_cr"], ascending=[True, False])
    stocks["market_cap_rank"] = stocks.groupby("industry").cumcount() + 1
    eligible = stocks[
        stocks["industry"].isin(strong_sectors)
        & (stocks["market_cap_rank"] <= config["max_market_cap_per_sector"])
    ]

    scan_rows = []
    candidates = []
    for stock in stocks.itertuples(index=False):
        frame = histories.get(stock.symbol_key)
        sector_return = (
            float(stock.sector_return)
            if pd.notna(stock.sector_return) else None
        )
        sector_rank = int(stock.sector_rank) if pd.notna(stock.sector_rank) else None
        sector_is_strong = stock.industry in strong_sectors
        market_cap_rank = int(stock.market_cap_rank)
        within_market_cap_limit = market_cap_rank <= config["max_market_cap_per_sector"]
        current = frame.iloc[-1] if frame is not None and not frame.empty else None
        previous = frame.iloc[-2] if frame is not None and len(frame) >= 2 else None

        rsi_bullish = bool(
            previous is not None
            and current is not None
            and pd.notna(previous["rsi"])
            and pd.notna(current["rsi"])
            and previous["rsi"] <= config["rsi_trigger"]
            and config["rsi_trigger"] < current["rsi"] < config["rsi_max"]
        )
        breakout = bool(
            current is not None
            and pd.notna(current["prior_breakout_high"])
            and pd.notna(current["prior_average_volume"])
            and current["close"] > current["prior_breakout_high"]
            and current["volume"] >= current["prior_average_volume"] * config["breakout_volume_multiple"]
        )
        screener = screener_matches.get(stock.symbol_key)
        screener_sales_growth = parse_screener_number(screener["screener_sales_growth_pct"]) if screener else None
        screener_sales_growth_10y = parse_screener_number(screener["screener_sales_growth_10y_pct"]) if screener else None
        screener_roe = parse_screener_number(screener["screener_roe_pct"]) if screener else None
        screener_market_cap = parse_screener_number(screener["screener_market_cap_cr"]) if screener else None
        # Screener's displayed table rounds these values (often to whole
        # percentages), so use membership in the exact, query-verified result
        # set as the authoritative pass for all fundamental predicates.
        sales_growth_pass = bool(screener)
        sales_growth_10y_pass = bool(screener)
        roe_pass = bool(screener)
        market_cap_filter_pass = bool(screener)
        screener_other_filters_pass = bool(screener)

        # Match Screener's "High price" screen field with the highest daily high
        # in the last 252 completed sessions and the most recent completed close.
        last_252 = frame.tail(252) if frame is not None else pd.DataFrame()
        high_52w = (
            float(pd.to_numeric(last_252["high"], errors="coerce").max())
            if len(last_252) >= 252 else None
        )
        below_52w_high_pct = (
            100 * (high_52w - float(current["close"])) / high_52w
            if high_52w and current is not None else None
        )
        price_high_pass = below_52w_high_pct is not None and below_52w_high_pct < 15
        fundamentals_pass = bool(
            sales_growth_pass and sales_growth_10y_pass and roe_pass
            and market_cap_filter_pass and screener_other_filters_pass
        )
        all_screen_filters_pass = bool(fundamentals_pass and price_high_pass)
        buy_candidate = bool(
            sector_is_strong and within_market_cap_limit and rsi_bullish and breakout
            and all_screen_filters_pass
        )

        reasons = []
        if not sector_is_strong:
            reasons.append("industry group is not in the strong-sector set")
        if not within_market_cap_limit:
            reasons.append("market-cap rank is outside the configured limit")
        if not rsi_bullish:
            reasons.append("RSI bullish cross not present")
        if not breakout:
            reasons.append("breakout with volume confirmation not present")
        if not screener:
            reasons.append("not present in the public Screener result set (fundamental filters not passed)")
        else:
            if not sales_growth_pass:
                reasons.append("Screener sales growth is not greater than 10%")
            if not sales_growth_10y_pass:
                reasons.append("Screener 10-year sales growth is not greater than 10%")
            if not roe_pass:
                reasons.append("Screener ROE is not greater than 15%")
            if not market_cap_filter_pass:
                reasons.append("Screener market capitalization is not greater than ₹5,000 crore")
        if not screener_other_filters_pass:
            reasons.append("10-year average ROCE and PEG are not confirmed by a matching Screener result")
        if not price_high_pass:
            reasons.append("distance from 52-week high is not below 15% or 252 sessions unavailable")
        scan_status = "BUY_CANDIDATE" if buy_candidate else "NO_BUY_SIGNAL"
        issue = issue_by_symbol.get(stock.symbol_key, "")
        if issue:
            scan_status = "DATA_UNAVAILABLE"
            reasons = [issue]

        scan_row = {
            "scan_timestamp": scan_time.isoformat(timespec="seconds"),
            "scan_date": today.isoformat(),
            "symbol": stock.symbol_key,
            "company": stock.company,
            "industry": stock.industry,
            "sector_return_20d_pct": round(sector_return * 100, 2) if sector_return is not None else None,
            "sector_rank": sector_rank,
            "sector_is_strong": sector_is_strong,
            "market_cap_cr": round(float(stock.market_cap_cr), 2),
            "market_cap_basis": stock.market_cap_basis,
            "screener_market_cap_cr": round(screener_market_cap, 2) if screener_market_cap is not None else None,
            "screener_sales_growth_pct": screener_sales_growth,
            "screener_sales_growth_10y_pct": screener_sales_growth_10y,
            "screener_roe_pct": screener_roe,
            "screener_symbol": screener["screener_symbol"] if screener else "",
            "screener_url": screener["screener_url"] if screener else SCREENER_FILTER_URL,
            "sales_growth_pass": sales_growth_pass,
            "sales_growth_10y_pass": sales_growth_10y_pass,
            "roe_pass": roe_pass,
            "market_cap_filter_pass": market_cap_filter_pass,
            "screener_10y_roce_and_peg_pass": screener_other_filters_pass,
            "high_52w": round(high_52w, 2) if high_52w is not None else None,
            "below_52w_high_pct": round(below_52w_high_pct, 2) if below_52w_high_pct is not None else None,
            "within_15pct_of_52w_high": price_high_pass,
            "fundamental_filters_pass": fundamentals_pass,
            "all_requested_filters_pass": all_screen_filters_pass,
            "market_cap_rank_in_industry": market_cap_rank,
            "within_market_cap_limit": within_market_cap_limit,
            "previous_rsi_14": round(float(previous["rsi"]), 2) if previous is not None and pd.notna(previous["rsi"]) else None,
            "rsi_14": round(float(current["rsi"]), 2) if current is not None and pd.notna(current["rsi"]) else None,
            "rsi_bullish_cross": rsi_bullish,
            "close": round(float(current["close"]), 2) if current is not None else None,
            "prior_20d_high": round(float(current["prior_breakout_high"]), 2) if current is not None and pd.notna(current["prior_breakout_high"]) else None,
            "volume": int(current["volume"]) if current is not None and pd.notna(current["volume"]) else None,
            "prior_avg_volume_20d": round(float(current["prior_average_volume"]), 2) if current is not None and pd.notna(current["prior_average_volume"]) else None,
            "breakout_confirmed": breakout,
            "buy_candidate": buy_candidate and not issue,
            "signal_date": str(current["date"]) if current is not None else "",
            "scan_status": scan_status,
            "notes": "; ".join(reasons),
        }
        scan_rows.append(scan_row)

        if scan_row["buy_candidate"]:
            candidates.append(
                {
                    "scan_date": today.isoformat(),
                    "symbol": stock.symbol_key,
                    "company": stock.company,
                    "industry": stock.industry,
                    "sector_return_20d_pct": scan_row["sector_return_20d_pct"],
                    "market_cap_cr": scan_row["market_cap_cr"],
                    "market_cap_basis": stock.market_cap_basis,
                    "screener_market_cap_cr": scan_row["screener_market_cap_cr"],
                    "sales_growth_pct": scan_row["screener_sales_growth_pct"],
                    "sales_growth_10y_pct": scan_row["screener_sales_growth_10y_pct"],
                    "roe_pct": scan_row["screener_roe_pct"],
                    "below_52w_high_pct": scan_row["below_52w_high_pct"],
                    "screener_url": scan_row["screener_url"],
                    "market_cap_rank_in_industry": market_cap_rank,
                    "signal_type": "RSI bullish cross + 20-day breakout",
                    "close": scan_row["close"],
                    "rsi_14": scan_row["rsi_14"],
                    "breakout_high": scan_row["prior_20d_high"],
                    "volume": scan_row["volume"],
                    "prior_avg_volume": scan_row["prior_avg_volume_20d"],
                    "signal_date": scan_row["signal_date"],
                }
            )

    scan_columns = [
        "scan_timestamp", "scan_date", "symbol", "company", "industry",
        "sector_return_20d_pct", "sector_rank", "sector_is_strong", "market_cap_cr",
        "market_cap_basis", "screener_market_cap_cr", "screener_sales_growth_pct",
        "screener_sales_growth_10y_pct", "screener_roe_pct", "screener_symbol", "screener_url",
        "sales_growth_pass", "sales_growth_10y_pass", "roe_pass", "market_cap_filter_pass",
        "screener_10y_roce_and_peg_pass", "high_52w", "below_52w_high_pct",
        "within_15pct_of_52w_high", "fundamental_filters_pass", "all_requested_filters_pass",
        "market_cap_rank_in_industry", "within_market_cap_limit",
        "previous_rsi_14", "rsi_14", "rsi_bullish_cross", "close", "prior_20d_high",
        "volume", "prior_avg_volume_20d", "breakout_confirmed", "buy_candidate",
        "signal_date", "scan_status", "notes",
    ]
    all_results = pd.DataFrame(scan_rows, columns=scan_columns)
    latest_filtered = all_results[all_results["all_requested_filters_pass"]].copy()
    latest_filtered.to_csv(BUY_SCAN_LATEST, index=False)
    save_scan_history(all_results)

    columns = [
        "rank", "scan_date", "symbol", "company", "industry", "sector_return_20d_pct",
        "market_cap_cr", "market_cap_basis", "screener_market_cap_cr", "sales_growth_pct",
        "sales_growth_10y_pct", "roe_pct", "below_52w_high_pct", "screener_url",
        "market_cap_rank_in_industry", "signal_type", "close", "rsi_14",
        "breakout_high", "volume", "prior_avg_volume", "signal_date",
    ]
    report = pd.DataFrame(candidates, columns=columns)
    if not report.empty:
        report = report.sort_values(
            ["sector_return_20d_pct", "market_cap_cr"], ascending=[False, False]
        ).reset_index(drop=True)
        report.insert(0, "rank", range(1, len(report) + 1))
    report.to_csv(BUY_REPORT, index=False)

    print("\nBuy candidates (review only; no orders sent):")
    print(report.to_string(index=False) if not report.empty else "No stocks matched all buy rules today.")
    print(f"\nSaved report: {BUY_REPORT}")
    print(f"Saved {len(latest_filtered)} stock(s) passing every requested filter: {BUY_SCAN_LATEST}")
    print(f"Appended {len(all_results)} stock row(s) to scan history: {BUY_SCAN_HISTORY}")
    if issues:
        print(f"\n{len(issues)} history issue(s); see below:")
        for issue in issues:
            print(f"- {issue}")
    print("\nSector performance uses the equal-weight 20-day return of NIFTY 100 members in each industry group.")


def get_portfolio_stocks(token):
    holdings = upstox_get("/v2/portfolio/long-term-holdings", token)
    positions = upstox_get("/v2/portfolio/short-term-positions", token)
    all_stocks = []
    seen = set()

    for source, rows in (("holding", holdings), ("position", positions)):
        if not isinstance(rows, list):
            continue
        for row in rows:
            instrument_key = row.get("instrument_token", "")
            if not instrument_key.startswith("NSE_EQ|"):
                continue
            symbol = row.get("trading_symbol") or row.get("tradingsymbol") or ""
            quantity = row.get("quantity")
            if quantity is None:
                quantity = row.get("net_quantity", row.get("overnight_quantity", 0))
            try:
                quantity = int(quantity)
            except (TypeError, ValueError):
                continue
            if not symbol or quantity <= 0:
                continue
            key = (instrument_key, row.get("product", "D"), source)
            if key in seen:
                continue
            seen.add(key)
            all_stocks.append(
                {
                    "source": source,
                    "symbol": symbol,
                    "company": row.get("company_name", symbol),
                    "instrument_key": instrument_key,
                    "quantity": quantity,
                    "product": row.get("product", "D"),
                    "average_price": row.get("average_price", 0),
                }
            )
    return all_stocks


def run_sell_scan():
    token = get_access_token()
    config = load_strategy_config()
    portfolio = get_portfolio_stocks(token)
    if not portfolio:
        print("No long NSE equity holdings or long NSE equity positions were returned.")
        pd.DataFrame().to_csv(SELL_REPORT, index=False)
        return

    today = datetime.now(TIMEZONE).date()
    from_date = today - timedelta(days=CALENDAR_DAYS_HISTORY)
    rows = []
    problems = []
    for number, stock in enumerate(portfolio, start=1):
        try:
            history = fetch_history(stock["instrument_key"], token, from_date, today)
            if len(history) < config["sell_sma_period"]:
                problems.append(f"{stock['symbol']}: not enough daily candles")
                continue
            frame = add_indicators(history, config)
            current = frame.iloc[-1]
            high_120 = float(frame["high"].tail(config["sell_high_period"]).max())
            drawdown = (float(current["close"]) / high_120 - 1) * 100
            recent_close = float(current["close"])
            ret20 = float(current["return_20d"]) * 100 if pd.notna(current["return_20d"]) else None
            below_sma = pd.notna(current["sma_50"]) and recent_close < float(current["sma_50"])
            market_bearish = bool(below_sma and ret20 is not None and ret20 < 0)
            review_signal = bool(
                drawdown <= -config["sell_drawdown_pct"] and below_sma
            )
            rows.append(
                {
                    "scan_date": today.isoformat(),
                    "symbol": stock["symbol"],
                    "company": stock["company"],
                    "portfolio_source": stock["source"],
                    "product": stock["product"],
                    "quantity": stock["quantity"],
                    "average_price": stock["average_price"],
                    "close": round(recent_close, 2),
                    "high_120d": round(high_120, 2),
                    "drawdown_from_120d_high_pct": round(drawdown, 2),
                    "sma_50": round(float(current["sma_50"]), 2) if pd.notna(current["sma_50"]) else None,
                    "return_20d_pct": round(ret20, 2) if ret20 is not None else None,
                    "rsi_14": round(float(current["rsi"]), 2) if pd.notna(current["rsi"]) else None,
                    "market_bearish": market_bearish,
                    "sell_review": review_signal,
                    "review_reason": (
                        "At least 8% below 120-day high and below 50-day average"
                        if review_signal else "No sell review trigger"
                    ),
                }
            )
        except (requests.RequestException, ValueError, KeyError) as error:
            problems.append(f"{stock['symbol']}: {error}")
        print(f"Checked {number}/{len(portfolio)}: {stock['symbol']}")
        time.sleep(0.08)

    columns = [
        "scan_date", "symbol", "company", "portfolio_source", "product", "quantity",
        "average_price", "close", "high_120d", "drawdown_from_120d_high_pct", "sma_50",
        "return_20d_pct", "rsi_14", "market_bearish", "sell_review", "review_reason",
    ]
    report = pd.DataFrame(rows, columns=columns)
    if not report.empty:
        report = report.sort_values(
            ["sell_review", "drawdown_from_120d_high_pct"], ascending=[False, True]
        ).reset_index(drop=True)
    report.to_csv(SELL_REPORT, index=False)

    print("\nPortfolio sell review (review only; no orders sent):")
    print(report.to_string(index=False) if not report.empty else "No portfolio prices were available.")
    print(f"\nSaved report: {SELL_REPORT}")
    if problems:
        print("\nStocks with scan issues:")
        for problem in problems:
            print(f"- {problem}")


def require_current_report(path, symbol, side, product):
    if not os.path.exists(path):
        raise FileNotFoundError("Run the corresponding scan before requesting an order.")
    report = pd.read_csv(path)
    if report.empty or "scan_date" not in report.columns:
        raise ValueError("The latest scan report is empty or invalid.")
    if not (report["scan_date"].astype(str) == datetime.now(TIMEZONE).date().isoformat()).any():
        raise ValueError("The scan report is not from today. Run a fresh scan first.")
    matching = report[report["symbol"].astype(str).str.upper() == symbol.upper()]
    if side == "BUY":
        if matching.empty:
            raise ValueError(f"{symbol} is not in today's buy recommendations.")
    else:
        matching = matching[matching["product"].astype(str) == product]
        if matching.empty:
            raise ValueError(
                f"{symbol} has no reviewed position using product {product}."
            )
        sell_review = matching.iloc[0].get("sell_review", False)
        if isinstance(sell_review, str):
            sell_review = sell_review.strip().lower() in {"true", "1", "yes"}
        if not bool(sell_review):
            raise ValueError(f"{symbol} has no sell-review signal in today's report.")
        review_row = matching.iloc[0]
        return review_row
    return matching.iloc[0]


def place_approved_order(args):
    side = args.side.upper()
    symbol = args.symbol.upper()
    report_path = BUY_REPORT if side == "BUY" else SELL_REPORT
    review_row = require_current_report(report_path, symbol, side, args.product)
    quantity = args.quantity
    if quantity < 1:
        raise ValueError("Quantity must be at least 1.")
    if side == "SELL" and quantity > int(review_row["quantity"]):
        raise ValueError(
            f"Quantity {quantity} exceeds the reviewed available quantity "
            f"({int(review_row['quantity'])})."
        )

    _, instruments_by_symbol = load_nse_instruments()
    instrument = instruments_by_symbol.get(symbol)
    if not instrument or not instrument.get("instrument_key", "").startswith("NSE_EQ|"):
        raise ValueError(f"Could not resolve {symbol} to an NSE equity instrument.")

    order_type = args.order_type.upper()
    if order_type == "LIMIT" and (args.price is None or args.price <= 0):
        raise ValueError("A positive --price is required for a LIMIT order.")
    if order_type == "MARKET" and args.price is not None:
        raise ValueError("Do not pass --price for a MARKET order.")

    price = float(args.price) if order_type == "LIMIT" else 0
    confirmation = f"PLACE {side} {symbol} {quantity} {order_type}"
    if order_type == "LIMIT":
        confirmation += f" {price:.2f}"
    print("\nOrder to be sent to Upstox:")
    print(f"  Side: {side}\n  Symbol: {symbol}\n  Quantity: {quantity}")
    print(f"  Product: {args.product}\n  Type: {order_type}\n  Price: {price if order_type == 'LIMIT' else 'market'}")
    print("  This will submit a live order if Upstox accepts the request.")
    typed = input(f"\nTo submit, type exactly: {confirmation}\n> ").strip()
    if typed != confirmation:
        print("Confirmation did not match. No order was sent.")
        return

    token = get_access_token()
    payload = {
        "quantity": quantity,
        "product": args.product,
        "validity": "DAY",
        "price": price,
        "instrument_token": instrument["instrument_key"],
        "order_type": order_type,
        "transaction_type": side,
        "disclosed_quantity": 0,
        "trigger_price": 0,
        "is_amo": False,
        "market_protection": -1 if order_type == "MARKET" else 0,
        "slice": False,
    }
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }
    response = requests.post(UPSTOX_ORDER_API, json=payload, headers=headers, timeout=30)
    response.raise_for_status()
    result = response.json()
    order_id = result.get("data", {}).get("order_id", "")
    log_row = {
        "timestamp": datetime.now(TIMEZONE).isoformat(),
        "side": side,
        "symbol": symbol,
        "quantity": quantity,
        "product": args.product,
        "order_type": order_type,
        "price": price,
        "order_id": order_id,
        "response_status": result.get("status", "unknown"),
    }
    log = pd.DataFrame([log_row])
    log.to_csv(ORDER_LOG, mode="a", header=not os.path.exists(ORDER_LOG), index=False)
    print(f"Order request accepted by Upstox. Order ID: {order_id}")
    print(f"Logged to: {ORDER_LOG}")


def build_parser():
    parser = argparse.ArgumentParser(description="Upstox buy/sell research and execution tool")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("buy-scan", help="Scan NIFTY 100 for reviewed buy candidates")
    commands.add_parser("sell-scan", help="Review Upstox holdings and positions for sell risk")

    order = commands.add_parser("place-order", help="Submit one approved live BUY or SELL order")
    order.add_argument("--side", choices=["BUY", "SELL"], required=True)
    order.add_argument("--symbol", required=True)
    order.add_argument("--quantity", type=int, required=True)
    order.add_argument("--product", choices=["D", "I", "MTF"], default="D")
    order.add_argument("--order-type", choices=["MARKET", "LIMIT"], required=True)
    order.add_argument("--price", type=float)
    return parser


def main():
    args = build_parser().parse_args()
    if args.command == "buy-scan":
        run_buy_scan()
    elif args.command == "sell-scan":
        run_sell_scan()
    elif args.command == "place-order":
        place_approved_order(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nOperation cancelled.")
        sys.exit(1)
    except Exception as error:
        print(f"\nStopped: {error}")
        sys.exit(1)
