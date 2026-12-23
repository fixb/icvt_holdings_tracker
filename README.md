# Convertible bond fund tracker

Daily holdings of six convertible bond ETFs:

- **ICVT** – iShares Convertible Bond ETF: https://fixb.github.io/icvt_holdings_tracker/
- **GCVU** – SPDR FTSE Global Convertible Bond USD Hdg UCITS ETF: https://fixb.github.io/icvt_holdings_tracker/gcvu.html
- **CWB** – SPDR Bloomberg Convertible Securities ETF: https://fixb.github.io/icvt_holdings_tracker/cwb.html
- **FCVT** – First Trust SSI Strategic Convertible Securities ETF: https://fixb.github.io/icvt_holdings_tracker/fcvt.html
- **ACVT** – Advent Convertible Bond ETF: https://fixb.github.io/icvt_holdings_tracker/acvt.html
- **CVRT** – Calamos Convertible Equity Alternative ETF: https://fixb.github.io/icvt_holdings_tracker/cvrt.html
- **Comparison** of any two of them: https://fixb.github.io/icvt_holdings_tracker/compare.html (overlap, issuer weights side by side, sector/country/currency/maturity breakdowns, same bonds and their prices)

Month-end performance of convertible bond funds against their reference index, EUR-hedged and USD shares: https://fixb.github.io/icvt_holdings_tracker/funds.html

- `icvt.py`: downloads the holdings files, stores them in one SQLite database per fund (`icvt.db`, `gcvu.db`…, not versioned) and generates the reports (`index.html`, `gcvu.html`…, and `compare.html` with `python3 icvt.py compare`). Commands take `--fund ICVT|GCVU|CWB|FCVT|ACVT|CVRT` (default ICVT); `daily` does all funds and the comparison.
- `funds.py`: reads the month-end figures in the managers' letters and fund pages (`python3 funds.py fetch`), keeps them in `raw/funds_monthly.csv` and generates `funds.html`. A document whose ISIN or date can't be found is refused. Documents without a stable official address are loaded by hand: `python3 funds.py load ID FILE`. The Boussard & Gavaudan letter covers three shares: `load bg FILE`. Needs Ghostscript (`gs`). The documents themselves are not published.
- `nport.py`: quarterly holdings of ten U.S. mutual funds from the SEC (form N-PORT), saved in `raw/nport/`. Runs only if the `SEC_CONTACT` environment variable is set (e.g. in `~/.config/icvt/env`); it is sent to www.sec.gov only.
- `raw/`: the raw files, one per business day: `ICVT_<date>.csv.gz` since the fund's inception (Jun 2, 2015), the other ETFs since December 2026. A database can be rebuilt from them with `python3 icvt.py rebuild [--fund GCVU]`.
- `run_daily.sh`: run every weekday at 7:15 by launchd, with a 13:00 catch-up run; fills any missed ICVT days of the last 10, fetches all ETFs and (morning run) the funds' month-end figures, commits the raw files and publishes the reports to the `gh-pages` branch.

Fund assets: `funds.py fetch` also updates `raw/funds_aum.csv`, one row per fund and month (its last known point). Net flows are the daily change in shares outstanding × NAV for ICVT, CWB, the SPDR global ETF and Ecofi; for the other funds the page estimates them as the change in assets not explained by the month's return. `python3 funds.py backfill` loads the past letters of CM-AM, Amundi and DNCA.

In `funds.html`, 1-month to 1-year returns are cumulative, 3- and 5-year returns annualised. ICVT's are compounded from iShares' monthly NAV returns.

`NYSE_CLOSED` in `icvt.py` (used to date the ACVT file) lists the holidays until 2027: extend it every year.

GCVU: State Street only publishes the latest file (no dated URL), so a day nobody fetches is lost for good. Backup: a Claude Code cloud scheduled task (Mon–Sat 17:37 London) runs `python3 icvt.py fetchraw --fund GCVU` on a fresh clone and pushes any new `raw/GCVU_<date>.xlsx` to `main`; `run_daily.sh` pulls first and loads those files into the database with `python3 icvt.py sync`. The file has no sector column: the report shows countries instead. Prices are State Street's (% of par, in the bond's currency); market values are in USD.

The report shows daily data for the last 12 months and month-end data before that; the full daily history is in the database.

ICVT price = market value / par × 100 (implied price, % of par).

ICVT month-to-date performance, bond by bond: change in the implied price (which includes accrued interest) plus the coupon paid, estimated from the coupon rate and maturity date (semi-annual). Contributions are compounded over the month; over Jan–Nov 2026 their monthly sum is within 0.16 point of the fund's official return.

Exposure by issuer: lines are grouped by issuer using the 6-character CUSIP prefix (issuer code), the ISIN (across funds) and the name without "144A" and legal suffixes (Inc, Ltd, Corp…), so 144A/registered lines and renamed issuers (e.g. MicroStrategy → Strategy) are added up.

Known ICVT gap: BlackRock has no holdings files from Jan 2 to Jul 4, 2017.

Data: © BlackRock / iShares; © State Street Global Advisors.
