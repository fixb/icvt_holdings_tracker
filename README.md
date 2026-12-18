# ICVT holdings tracker (iShares Convertible Bond ETF)

Live report: https://fixb.github.io/icvt_holdings_tracker/

- `icvt.py`: downloads the iShares holdings file, stores it in a SQLite database (`icvt.db`, not versioned) and generates `index.html`.
- `raw/`: the daily raw CSV files (the database can be rebuilt from them with `python3 icvt.py rebuild`).
- `run_daily.sh`: run every weekday at 7:15 by launchd, with a 13:00 catch-up run; fills any missed days of the last 10, commits the CSVs and publishes the report to the `gh-pages` branch.

Price = market value / par × 100 (implied price, % of par).

Data: © BlackRock / iShares.
