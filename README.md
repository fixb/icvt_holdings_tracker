# ICVT holdings tracker (iShares Convertible Bond ETF)

Live report: https://fixb.github.io/icvt_holdings_tracker/

- `icvt.py`: downloads the iShares holdings file, stores it in a SQLite database (`icvt.db`, not versioned) and generates `index.html`.
- `raw/`: one gzipped raw CSV per business day since the fund's inception (Jun 2, 2015). The database can be rebuilt from them with `python3 icvt.py rebuild`.
- `run_daily.sh`: run every weekday at 7:15 by launchd, with a 13:00 catch-up run; fills any missed days of the last 10, commits the CSVs and publishes the report to the `gh-pages` branch.

The report shows daily data for the last 12 months and month-end data before that; the full daily history is in the database.

Price = market value / par × 100 (implied price, % of par).

Exposure by issuer: lines are grouped by issuer using the 6-character CUSIP prefix (issuer code) and the name without "144A", so 144A/registered lines and renamed issuers (e.g. MicroStrategy → Strategy) are added up.

Known gap: BlackRock has no holdings files from Jan 2 to Jul 4, 2017.

Data: © BlackRock / iShares.
