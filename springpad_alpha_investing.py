"""Save the first 10 rows from the public Springpads Screener page.

Requirements: pandas and requests

Run with: python3 springpad_alpha_investing.py
The CSV is saved beside this script as springpad-alpha-investing.csv.
"""

import io
import os

import pandas as pd
import requests


SCREENER_URL = (
    "https://www.screener.in/screens/2126909/"
    "springpads-alpha-investing-screener/?sort=market+capitalization&order=desc"
)
OUTPUT_FILE = "springpad-alpha-investing.csv"


def main():
    # This request is anonymous: no login, cookies, or credentials are used.
    headers = {"User-Agent": "Mozilla/5.0 (compatible; SpringpadsStockList/1.0)"}
    response = requests.get(SCREENER_URL, headers=headers, timeout=30)
    response.raise_for_status()

    final_url = response.url.lower()
    if "/register/" in final_url or "/login/" in final_url:
        raise RuntimeError(
            "Screener redirected this anonymous request to its registration/login "
            "page, so the stock rows are not publicly available from this link. "
            "The CSV was not created."
        )

    try:
        tables = pd.read_html(io.StringIO(response.text))
    except ValueError as error:
        raise RuntimeError(
            "No readable stock table was found on the Screener page."
        ) from error

    # Choose the first table with at least 10 rows. This keeps the page's own
    # displayed order (the URL sorts by market capitalization, descending).
    stock_table = next((table for table in tables if len(table) >= 10), None)
    if stock_table is None:
        raise RuntimeError(
            "The page did not contain a table with at least 10 stock rows. "
            "The CSV was not created."
        )

    top_ten = stock_table.head(10).copy().reset_index(drop=True)
    top_ten.insert(0, "Rank", range(1, len(top_ten) + 1))
    output_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), OUTPUT_FILE)
    top_ten.to_csv(output_path, index=False)

    print("First 10 stocks from the Screener page:")
    print(top_ten.to_string(index=False))
    print(f"\nSaved to: {output_path}")


if __name__ == "__main__":
    main()
