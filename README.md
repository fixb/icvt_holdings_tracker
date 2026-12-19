# Convertible bond ETF holdings tracker

Daily holdings of two convertible bond ETFs:

- **ICVT** – iShares Convertible Bond ETF: https://fixb.github.io/icvt_holdings_tracker/
- **GCVU** – SPDR FTSE Global Convertible Bond USD Hdg UCITS ETF: https://fixb.github.io/icvt_holdings_tracker/gcvu.html
- **Comparison** of the two: https://fixb.github.io/icvt_holdings_tracker/compare.html (overlap, issuer weights side by side, sector/country/currency/maturity breakdowns, same bonds and their prices)

- `icvt.py`: downloads the holdings files, stores them in one SQLite database per fund (`icvt.db`, `gcvu.db`, not versioned) and generates the reports (`index.html`, `gcvu.html`, and `compare.html` from `compare_template.html` with `python3 icvt.py compare`). Commands take `--fund ICVT|GCVU` (default ICVT); `daily` does all funds and the comparison.
- `raw/`: the raw files, one per business day: `ICVT_<date>.csv.gz` since the fund's inception (Jun 2, 2015), `GCVU_<date>.xlsx` since Dec 17, 2026. A database can be rebuilt from them with `python3 icvt.py rebuild [--fund GCVU]`.
- `run_daily.sh`: run every weekday at 7:15 by launchd, with a 13:00 catch-up run; fills any missed ICVT days of the last 10, fetches both funds, commits the raw files and publishes the reports to the `gh-pages` branch.

GCVU: State Street only publishes the latest file (no dated URL), so a day nobody fetches is lost for good. Backup: a Claude Code cloud scheduled task (Mon–Sat 17:37 London) runs `python3 icvt.py fetchraw --fund GCVU` on a fresh clone and pushes any new `raw/GCVU_<date>.xlsx` to `main`; `run_daily.sh` pulls first and loads those files into the database with `python3 icvt.py sync`. The file has no sector column: the report shows countries instead. Prices are State Street's (% of par, in the bond's currency); market values are in USD.

The report shows daily data for the last 12 months and month-end data before that; the full daily history is in the database.

ICVT price = market value / par × 100 (implied price, % of par).

Exposure by issuer: lines are grouped by issuer using the 6-character CUSIP prefix (issuer code), the ISIN (across funds) and the name without "144A" and legal suffixes (Inc, Ltd, Corp…), so 144A/registered lines and renamed issuers (e.g. MicroStrategy → Strategy) are added up.

Known ICVT gap: BlackRock has no holdings files from Jan 2 to Jul 4, 2017.

Data: © BlackRock / iShares; © State Street Global Advisors.
