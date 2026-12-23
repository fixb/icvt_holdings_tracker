#!/usr/bin/env python3
"""Daily tracker for the holdings of convertible bond ETFs: ICVT (iShares), GCVU (SPDR Global UCITS),
CWB (SPDR Bloomberg U.S.), FCVT (First Trust SSI), ACVT (Advent) and CVRT (Calamos).

Usage (--fund defaults to ICVT):
  python3 icvt.py fetch [--fund GCVU]  # download the latest holdings file
  python3 icvt.py fetch --date 20261210          # ICVT only: a past date
  python3 icvt.py backfill --days 90             # ICVT only: fill in history (business days)
  python3 icvt.py backfill --since 2015-06-01    # ICVT only: full history since inception
  python3 icvt.py report [--fund GCVU] # generate the fund's report page
  python3 icvt.py daily                # fetch + report, all funds, + comparison (for the morning job)
  python3 icvt.py compare              # generate compare.html (any two funds)
  python3 icvt.py rebuild [--fund GCVU] # rebuild the fund's database from raw/
  python3 icvt.py fetchraw --fund GCVU  # latest file into raw/ only (cloud backup job)
  python3 icvt.py sync                  # load raw/ files missing from the databases

ICVT price: the iShares file has no price column. We compute an implied price
= Market Value / Par Value x 100 (% of par) for bonds,
and Market Value / quantity for equity lines (preferreds, warrants).
GCVU: State Street gives the price (% of par, local currency) and the market value in USD;
it only publishes the latest file, so its history starts on Dec 17, 2026.
CWB, FCVT, ACVT, CVRT: implied price like ICVT; only the latest holdings are published (history from Dec 21, 2026).
"""
import argparse
import collections
import csv
import gzip
import html
import datetime as dt
import io
import json
import re
import sqlite3
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RAW = HERE / "raw"

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")
LATEST_URL = ("https://www.ishares.com/us/products/272819/"
              "ishares-convertible-bond-etf/latest-holdings.csv")
DATED_URL = ("https://www.blackrock.com/varnish-api/blk-one01-product-data/product-data/"
             "api/v1/get-fund-document?appType=PRODUCT_PAGE&appSubType=ISHARES"
             "&targetSite=us-ishares&locale=en_US&portfolioId=272819&userType=individual"
             "&asOfDate={d}&component=holdings")
CWB_URL = ("https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/etfs/us/"
           "holdings-daily-us-en-cwb.xlsx")
FCVT_URL = "https://www.ftportfolios.com/Retail/Etf/EtfHoldings.aspx?Ticker=FCVT"
ACVT_URL = "https://www.adventetf.com/assets/data/FilepointAdvent.40D2.D2_ETF_Holdings.csv"
CVRT_URL = "https://www.calamos.com/downloadHoldings/F87/CVRTHoldings.csv"
GCVU_URL = ("https://www.ssga.com/library-content/products/fund-data/etfs/emea/"
            "holdings-daily-emea-en-gcvux-i2.xlsx")

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
  as_of TEXT PRIMARY KEY,
  shares_outstanding REAL,
  n_lines INTEGER,
  total_mv REAL,
  fetched_at TEXT
);
CREATE TABLE IF NOT EXISTS holdings (
  as_of TEXT NOT NULL,
  key TEXT NOT NULL,
  name TEXT, sector TEXT, asset_class TEXT,
  market_value REAL, weight REAL, par REAL, price REAL,
  cusip TEXT, isin TEXT, location TEXT, currency TEXT,
  coupon REAL, maturity TEXT, ytm REAL, ytw REAL, duration REAL,
  PRIMARY KEY (as_of, key)
);
CREATE INDEX IF NOT EXISTS ix_holdings_key ON holdings(key, as_of);
"""


def num(s):
    s = (s or "").strip().replace(",", "")
    if s in ("", "-"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_date(s):
    s = (s or "").strip()
    if s in ("", "-"):
        return None
    try:
        return dt.datetime.strptime(s, "%b %d, %Y").date().isoformat()
    except ValueError:
        return s


def download(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def parse_ishares(data):
    text = data.decode("utf-8-sig", errors="replace")
    if text.lstrip().startswith("<"):
        raise RuntimeError("iShares returned an HTML page instead of the CSV (URL changed?)")
    return parse(text)


def parse(text):
    lines = text.splitlines()
    meta, header_idx = {}, None
    for i, line in enumerate(lines):
        if line.startswith("Name,Sector"):
            header_idx = i
            break
        row = next(csv.reader([line]), [])
        if len(row) >= 2:
            meta[row[0].strip()] = row[1].strip()
    if header_idx is None:
        raise RuntimeError("Holdings header not found")
    as_of = parse_date(meta.get("Fund Holdings as of"))
    shares = num(meta.get("Shares Outstanding"))
    rows = []
    reader = csv.DictReader(io.StringIO("\n".join(lines[header_idx:])))
    for r in reader:
        name = (r.get("Name") or "").strip()
        if not name or r.get("Asset Class") is None:
            break  # end of table (legal text)
        mv, par = num(r.get("Market Value")), num(r.get("Par Value"))
        ac = (r.get("Asset Class") or "").strip()
        price = None
        if mv is not None and par:
            price = mv / par * (100 if ac == "Fixed Income" else 1)
        isin, cusip = r.get("ISIN", "-").strip(), r.get("CUSIP", "-").strip()
        key = isin if isin not in ("", "-") else (cusip if cusip not in ("", "-") else name)
        rows.append(dict(
            key=key, name=name, sector=r.get("Sector", "").strip(), asset_class=ac,
            market_value=mv, weight=num(r.get("Weight (%)")), par=par, price=price,
            cusip=cusip, isin=isin, location=r.get("Location", "").strip(),
            currency=r.get("Currency", "").strip(), coupon=num(r.get("Coupon (%)")),
            maturity=parse_date(r.get("Maturity")), ytm=num(r.get("YTM (%)")),
            ytw=num(r.get("Yield to Worst (%)")), duration=num(r.get("Duration")),
        ))
    # Aggregate any duplicate keys (e.g. several cash lines)
    agg = {}
    for r in rows:
        if r["key"] in agg:
            a = agg[r["key"]]
            for f in ("market_value", "weight", "par"):
                if r[f] is not None:
                    a[f] = (a[f] or 0) + r[f]
        else:
            agg[r["key"]] = r
    return as_of, shares, list(agg.values())


def xlsx_rows(data):
    """First sheet of an .xlsx as a list of {column letter: text} (stdlib only)."""
    m = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    z = zipfile.ZipFile(io.BytesIO(data))
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        shared = ["".join(t.text or "" for t in si.iter(m + "t"))
                  for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall(m + "si")]
    rows = []
    for r in ET.fromstring(z.read("xl/worksheets/sheet1.xml")).iter(m + "row"):
        out = {}
        for c in r.findall(m + "c"):
            col = re.match(r"[A-Z]+", c.get("r")).group()
            v, t = c.find(m + "v"), c.get("t")
            if t == "inlineStr":
                out[col] = "".join(x.text or "" for x in c.iter(m + "t"))
            elif v is not None:
                out[col] = shared[int(v.text)] if t == "s" else v.text
        rows.append(out)
    return rows


def parse_ssga(data):
    """State Street daily holdings .xlsx (SPDR UCITS ETFs)."""
    if not data.startswith(b"PK"):
        raise RuntimeError("State Street returned something else than an .xlsx (URL changed?)")
    rows = xlsx_rows(data)
    meta, header, out = {}, None, []
    for r in rows:
        if header is None:
            if r.get("A") == "ISIN" and r.get("C") == "Security Name":
                header = {v: k for k, v in r.items()}
            elif r.get("A", "").endswith(":"):
                meta[r["A"][:-1].strip()] = r.get("B", "")
            continue
        g = lambda f: (r.get(header.get(f, "?")) or "").strip()
        name = g("Security Name")
        if not name or not g("Percent of Fund"):
            break  # end of table (legal text)
        isin = g("ISIN")
        cash = isin in ("", "-") and name.lower().startswith("cash")
        # "ALIBABA GROUP HOLDING 0.5 06/01/2031" -> "ALIBABA GROUP HOLDING"
        short = re.sub(r"\s+[\d.]+\s+\d{2}/\d{2}/\d{4}$", "", name)
        key = isin if isin not in ("", "-") else name
        cusip = isin[2:11] if isin.startswith("US") and len(isin) == 12 else "-"
        out.append(dict(
            key=key, name=short, sector="", asset_class="Cash" if cash else "Fixed Income",
            market_value=num(g("Base Market Value")), weight=num(g("Percent of Fund")),
            par=num(g("PAR Value Local")), price=None if cash else num(g("Local Price")),
            cusip=cusip, isin=isin, location=g("Country of Issue"), currency=g("Currency Local"),
            coupon=num(g("Interest Rate")), maturity=parse_dmy(g("Maturity Date")),
            ytm=None, ytw=None, duration=None))
    agg = {}
    for r in out:  # aggregate duplicate keys
        if r["key"] in agg:
            a = agg[r["key"]]
            for f in ("market_value", "weight", "par"):
                if r[f] is not None:
                    a[f] = (a[f] or 0) + r[f]
        else:
            agg[r["key"]] = r
    return parse_dmy(meta.get("Holdings As Of")), None, list(agg.values())


def aggregate(rows):
    """Add up lines with the same key (e.g. several cash lines)."""
    agg = {}
    for r in rows:
        if r["key"] in agg:
            a = agg[r["key"]]
            for f in ("market_value", "weight", "par"):
                if r[f] is not None:
                    a[f] = (a[f] or 0) + r[f]
        else:
            agg[r["key"]] = r
    return list(agg.values())


def us_isin(cusip):
    """ISIN of a CUSIP: 'US' + CUSIP + check digit; '-' for CINS (foreign) or non-CUSIP codes."""
    if not re.fullmatch(r"\d[0-9A-Z]{8}", cusip or ""):
        return "-"
    digits = "".join(str(int(c, 36)) for c in "US" + cusip)
    total = sum(sum(divmod(int(d) * (2 if i % 2 == 0 else 1), 10))
                for i, d in enumerate(reversed(digits)))
    return f"US{cusip}{-total % 10}"


def line(name, asset_class, mv, weight, par, cusip, isin, currency="USD", coupon=None, maturity=None):
    """A holdings row whose price is implied from the market value (% of par, or per share)."""
    price = mv / par * (100 if asset_class == "Fixed Income" else 1) if mv is not None and par else None
    return dict(key=isin if isin != "-" else cusip if cusip != "-" else name, name=name, sector="",
                asset_class=asset_class, market_value=mv, weight=weight, par=par, price=price,
                cusip=cusip, isin=isin, location="", currency=currency, coupon=coupon,
                maturity=maturity, ytm=None, ytw=None, duration=None)


def mdy(s):
    try:
        return dt.datetime.strptime((s or "").strip(), "%m/%d/%Y").date().isoformat()
    except ValueError:
        return None


def parse_ssga_us(data):
    """State Street daily holdings .xlsx (U.S. SPDR ETFs): no price, no country."""
    if not data.startswith(b"PK"):
        raise RuntimeError("State Street returned something else than an .xlsx (URL changed?)")
    as_of, header, out = None, None, []
    for r in xlsx_rows(data):
        if header is None:
            if r.get("A") == "Name" and r.get("B") == "Identifier":
                header = {v: k for k, v in r.items()}
            elif r.get("A") == "Holdings:":
                as_of = parse_dmy(r.get("B", "").replace("As of", ""))
            continue
        g = lambda f: (r.get(header.get(f, "?")) or "").strip()
        if not g("Name") or not g("Weight"):
            break  # end of table (legal text)
        code, maturity = g("Identifier"), mdy(g("Maturity"))
        isin = code if re.fullmatch(r"[A-Z]{2}[0-9A-Z]{9}\d", code) else "-"
        cusip = isin[2:11] if isin[:2] in ("US", "CA") else code if len(code) == 9 else "-"
        if "MONEY MARKET" in g("Name").upper():
            ac, maturity = "Money Market", None
        elif isin == "-" and cusip == "-":
            ac = "Cash"
        else:
            ac = "Fixed Income" if maturity else "Equity"  # mandatory/perpetual preferreds: no maturity
        # "SNOWFLAKE INC SR UNSECURED 144A 10/29 0.0000" -> "SNOWFLAKE INC"
        name = re.sub(r"\s+((SR|JR|1ST|2ND|SUB\w*)\s.*|COMPANY GUAR.*|SECURED.*|UNSECURED.*|BANK GUARANT.*|"
                      r"\d\d/\d\d [\d.]+)$", "", g("Name"))
        out.append(line(name, ac, num(g("Market Value")), num(g("Weight")), num(g("Par Value")), cusip, isin,
                        g("Local Currency"), num(g("Coupon")) if ac == "Fixed Income" else None, maturity))
    if header is None or not out:
        raise RuntimeError("State Street: holdings table not found")
    return as_of, None, aggregate(out)


FT_COLS = ["Security Name", "Identifier", "CUSIP", "Shares / Quantity", "Market Value", "Weighting"]


def ftportfolios_csv(data):
    """First Trust holdings page -> CSV (date line, header, table), the raw file we keep."""
    page = data.decode("utf-8", errors="replace")
    text = lambda c: re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", c))).strip()
    rows = [[text(c) for c in re.findall(r"(?s)<td[^>]*>(.*?)</td>", r)]
            for r in re.findall(r"(?s)<tr[^>]*>(.*?)</tr>", page)]
    date = re.search(r"as of\s*(\d{1,2}/\d{1,2}/\d{4})", text(page))
    if FT_COLS not in rows or not date:
        raise RuntimeError("First Trust: holdings table or date not found (page changed?)")
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["Holdings as of", date.group(1)])
    w.writerows([r for r in rows[rows.index(FT_COLS):] if len(r) == len(FT_COLS)])
    return out.getvalue().encode()


def parse_ftportfolios(data):
    rows = list(csv.reader(io.StringIO(data.decode())))
    out = []
    for name, ident, cusip, qty, mv, weight in rows[2:]:
        cusip = cusip or "-"
        maturity = re.search(r"due (\d{2}/\d{2}/\d{4})", name, re.I)
        coupon = re.search(r"([\d.]+)%", name)
        if ident.startswith("$") or cusip == "-":
            ac = "Cash"
        else:  # bonds have no ticker; preferreds and shares do
            ac = "Equity" if ident else "Fixed Income"
        short = re.sub(r",?\s+(Convertible,|Series \w+,|[\d.]+%).*$", "", name)
        out.append(line(short, ac, num(mv.replace("$", "")), num(weight.replace("%", "")), num(qty), cusip,
                        us_isin(cusip), "USD", float(coupon.group(1)) if coupon else None,
                        mdy(maturity.group(1)) if maturity else None))
    return mdy(rows[0][1]), None, aggregate(out)


NYSE_CLOSED = {  # weekday holidays, to date the Advent file: extend every year
    "2026-12-25", "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
    "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24"}


def previous_session(day):
    d = dt.date.fromisoformat(day) - dt.timedelta(days=1)
    while d.weekday() >= 5 or d.isoformat() in NYSE_CLOSED:
        d -= dt.timedelta(days=1)
    return d.isoformat()


def parse_advent(data):
    """Advent ETF holdings .csv. The file is dated the coming session and published before it opens:
    its prices are the previous close, so it is stored under the previous session (as the other funds)."""
    rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
    if not rows or "SecurityName" not in rows[0]:
        raise RuntimeError("Advent: holdings table not found (URL changed?)")
    out = []
    for r in rows:
        code, name = r["CUSIP"].strip(), r["SecurityName"].strip()
        m = re.match(r"(.+?)\s+([\d.]+)%\s+(\d{2}/\d{2}/\d{4})$", name)
        if r["MoneyMarketFlag"] == "Y":
            ac = "Cash" if code.startswith("Cash") else "Money Market"
        else:  # a bond's issue code has a letter (02079KAB1), a share's or preferred's is all digits
            ac = "Fixed Income" if re.search(r"[A-Z]", code[6:8]) else "Equity"
        cusip = code if re.fullmatch(r"[0-9A-Z]{9}", code) else "-"
        out.append(line(m.group(1) if m else name, ac, num(r["MarketValue"]), num(r["Weightings"].replace("%", "")),
                        num(r["Shares"]), cusip, us_isin(cusip), "USD",
                        float(m.group(2)) if m else None, mdy(m.group(3)) if m else None))
    return previous_session(mdy(rows[0]["Date"])), num(rows[0]["SharesOutstanding"]), aggregate(out)


def parse_calamos(data):
    """Calamos ETF holdings .csv: no coupon, maturity or price."""
    rows = [r for r in csv.DictReader(io.StringIO(data.decode("utf-8-sig"))) if r.get("Weight %")]
    if not rows:
        raise RuntimeError("Calamos: holdings table not found (URL changed?)")
    out = []
    for r in rows:
        name = re.sub(r"\s+", " ", r["Security Description"]).strip()
        cusip, isin = r["CUSIP"].strip() or "-", r["ISIN"].strip() or "-"
        if isin == "-":
            ac = "Cash"
        else:
            ac = "Fixed Income" if re.search(r"[A-Z]", cusip[6:8]) else "Equity"
        ccy = {"United States dollar": "USD"}.get(r["Local Currency"].strip(), r["Local Currency"].strip())
        out.append(line(name, ac, num(r["Market Value Base (USD)"]), num(r["Weight %"]), num(r["Shares"]),
                        cusip, isin, ccy))
    return rows[0]["As of Date (YYYY-M-D)"].strip(), None, aggregate(out)


def parse_dmy(s):
    s = (s or "").strip()
    try:
        return dt.datetime.strptime(s, "%d-%b-%Y").date().isoformat()
    except ValueError:
        return None


FUNDS = {
    "ICVT": dict(
        parse=parse_ishares, latest=LATEST_URL, dated=DATED_URL,
        db="icvt.db", report="index.html", raw="ICVT_{d}.csv.gz",
        pack=lambda data: gzip.compress(data, mtime=0),  # deterministic: same content, same bytes
        unpack=gzip.decompress,
        page=dict(
            ticker="ICVT", name="iShares Convertible Bond ETF",
            about="ICVT is a passive iShares (BlackRock) ETF that tracks an index of U.S. dollar-denominated "
                  "convertible bonds with more than $250 million outstanding. Convertibles are corporate bonds "
                  "the holder can exchange for the issuer's shares: they pay a coupon like a bond and gain value "
                  "when the stock rises, so the fund sits between equities and fixed income.",
            facts=[["Benchmark", "Bloomberg U.S. Convertible Cash Pay Bond >$250MM Index", "(BCT5TRUU)"],
                   ["Expense ratio", "0.20%"], ["Inception", "Jun 2, 2015"], ["Exchange", "Cboe BZX"],
                   ["Distributions", "Monthly"]],
            url="https://www.ishares.com/us/products/272819/ishares-convertible-bond-etf",
            link="iShares fund page", price_note="Price = market value / par × 100 (implied price, % of par, accrued interest included)",
            mtd=True, source="Data: © BlackRock / iShares.")),
    "GCVU": dict(
        parse=parse_ssga, latest=GCVU_URL, dated=None,
        db="gcvu.db", report="gcvu.html", raw="GCVU_{d}.xlsx",
        pack=lambda data: data, unpack=lambda data: data,
        page=dict(
            ticker="GCVU", name="SPDR FTSE Global Convertible Bond USD Hdg UCITS ETF",
            about="GCVU is a passive State Street SPDR UCITS ETF (Irish-domiciled, accumulating) that tracks the "
                  "global convertible bond market: U.S., European and Asian convertibles in a dozen currencies, "
                  "with the currency risk hedged back to U.S. dollars. It holds a sample of the index rather than "
                  "every bond.",
            facts=[["Benchmark", "FTSE Qualified Global Convertible Monthly Hedged (USD) Index"],
                   ["TER", "0.55%"], ["Inception", "Jun 9, 2026"], ["Exchange", "London (GCVU LN)"],
                   ["Income", "Accumulating"], ["Domicile", "Ireland"]],
            url="https://www.ssga.com/uk/en_gb/institutional/etfs/"
                "state-street-spdr-ftse-global-convertible-bond-usd-hdg-ucits-etf-acc-gcvux-i2",
            link="State Street fund page",
            price_note="Price = State Street price, % of par in the bond's currency · market values in USD",
            source="Data: © State Street Global Advisors. State Street only publishes the latest file: "
                   "history starts Dec 17, 2026. No sector data: countries are shown instead.")),
    "CWB": dict(
        parse=parse_ssga_us, latest=CWB_URL, dated=None,
        db="cwb.db", report="cwb.html", raw="CWB_{d}.xlsx",
        pack=lambda data: data, unpack=lambda data: data,
        page=dict(
            ticker="CWB", name="State Street SPDR Bloomberg Convertible Securities ETF",
            about="CWB is a passive State Street ETF that tracks U.S. dollar convertible securities. Unlike ICVT it "
                  "also holds convertible preferred shares (mandatory and perpetual).",
            facts=[["Benchmark", "Bloomberg U.S. Convertible Liquid Bond Index"], ["Expense ratio", "0.40%"],
                   ["Inception", "Apr 14, 2009"], ["Exchange", "NYSE Arca"], ["Distributions", "Monthly"]],
            url="https://www.ssga.com/us/en/intermediary/etfs/state-street-spdr-bloomberg-convertible-securities-etf-cwb",
            link="State Street fund page",
            price_note="Price = market value / par × 100 for bonds (implied, % of par), market value / share for preferreds",
            source="Data: © State Street Global Advisors. Only the latest file is published: history starts "
                   "Dec 21, 2026. No sector or country in the file.")),
    "FCVT": dict(
        parse=parse_ftportfolios, latest=FCVT_URL, dated=None, prepare=ftportfolios_csv,
        db="fcvt.db", report="fcvt.html", raw="FCVT_{d}.csv.gz",
        pack=lambda data: gzip.compress(data, mtime=0), unpack=gzip.decompress,
        page=dict(
            ticker="FCVT", name="First Trust SSI Strategic Convertible Securities ETF",
            about="FCVT is an actively managed U.S. ETF holding convertible bonds and convertible preferred shares, "
                  "sub-advised by SSI. It has no index to replicate.",
            facts=[["Management", "Active"], ["Reference index", "ICE BofA US Convertible Index"],
                   ["Expense ratio", "0.95%"], ["Inception", "Nov 3, 2015"], ["Exchange", "Nasdaq"]],
            url="https://www.ftportfolios.com/Retail/Etf/EtfSummary.aspx?Ticker=FCVT",
            link="First Trust fund page",
            price_note="Price = market value / par × 100 for bonds (implied, % of par), market value / share for preferreds",
            source="Data: © First Trust. Only the latest list is published: history starts Dec 21, 2026. ISINs are "
                   "derived from CUSIPs. No sector or country on the page.")),
    "ACVT": dict(
        parse=parse_advent, latest=ACVT_URL, dated=None,
        db="acvt.db", report="acvt.html", raw="ACVT_{d}.csv.gz",
        pack=lambda data: gzip.compress(data, mtime=0), unpack=gzip.decompress,
        page=dict(
            ticker="ACVT", name="Advent Convertible Bond ETF",
            about="ACVT is an actively managed U.S. ETF run by Advent Capital Management, invested mainly in "
                  "convertible bonds of U.S. companies.",
            facts=[["Management", "Active"], ["Reference index", "ICE BofA Yield Alternative US Convertible Index", "(VYLD)"],
                   ["Expense ratio", "0.65%"], ["Inception", "Apr 30, 2025"], ["Exchange", "NYSE Arca"]],
            url="https://www.adventetf.com/", link="Advent fund page",
            price_note="Price = market value / par × 100 for bonds (implied, % of par), market value / share for preferreds",
            source="Data: © Advent Capital Management. Only the latest file is published: history starts "
                   "Dec 22, 2026. The file is dated the coming session; it is shown at the previous close, "
                   "whose prices it uses. No sector or country in the file.")),
    "CVRT": dict(
        parse=parse_calamos, latest=CVRT_URL, dated=None,
        db="cvrt.db", report="cvrt.html", raw="CVRT_{d}.csv.gz",
        pack=lambda data: gzip.compress(data, mtime=0), unpack=gzip.decompress,
        page=dict(
            ticker="CVRT", name="Calamos Convertible Equity Alternative ETF",
            about="CVRT is an actively managed U.S. ETF run by Calamos that holds equity-sensitive convertible "
                  "bonds and convertible preferred shares.",
            facts=[["Management", "Active"], ["Reference index", "ICE BofA All US Convertibles Index", "(VXA0)"]],
            url="https://www.calamos.com/funds/etf/", link="Calamos ETFs",
            price_note="Price = market value / par × 100 for bonds (implied, % of par), market value / share for preferreds",
            source="Data: © Calamos. Only the latest file is published: history starts Dec 21, 2026. "
                   "No sector, country, coupon or maturity in the file.")),
}


def fetch(fund, url):
    """Download a holdings file, reduced to the holdings table when the source is a web page."""
    return FUNDS[fund].get("prepare", lambda data: data)(download(url))


def connect(fund):
    con = sqlite3.connect(HERE / FUNDS[fund]["db"])
    con.executescript(SCHEMA)
    return con


def save_raw(fund, data, as_of, rows):
    """Write raw/<fund>_<as_of>; True if the file is new or its content changed."""
    F = FUNDS[fund]
    RAW.mkdir(exist_ok=True)
    path = RAW / F["raw"].format(d=as_of)
    # keep the existing raw file if its content is the same (no churn in git)
    changed = not path.exists() or F["parse"](F["unpack"](path.read_bytes()))[2] != rows
    if changed:
        path.write_bytes(F["pack"](data))
    if fund == "ICVT":
        (RAW / f"ICVT_{as_of}.csv").unlink(missing_ok=True)  # old uncompressed copy
    return changed


def store(con, fund, data):
    """data: the file as downloaded (bytes)."""
    F = FUNDS[fund]
    as_of, shares, rows = F["parse"](data)
    if not as_of:
        raise RuntimeError("holdings date not found in the file")
    exists = con.execute("SELECT 1 FROM snapshots WHERE as_of=?", (as_of,)).fetchone()
    save_raw(fund, data, as_of, rows)
    con.execute("DELETE FROM holdings WHERE as_of=?", (as_of,))
    cols = ["key", "name", "sector", "asset_class", "market_value", "weight", "par", "price",
            "cusip", "isin", "location", "currency", "coupon", "maturity", "ytm", "ytw", "duration"]
    con.executemany(
        f"INSERT INTO holdings (as_of,{','.join(cols)}) VALUES (?{',?' * len(cols)})",
        [[as_of] + [r[c] for c in cols] for r in rows])
    total = sum(r["market_value"] or 0 for r in rows)
    con.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?)",
                (as_of, shares, len(rows), total, dt.datetime.now().isoformat(timespec="seconds")))
    con.commit()
    return as_of, len(rows), bool(exists)


def cmd_fetch(args):
    F = FUNDS[args.fund]
    if args.date and not F["dated"]:
        sys.exit(f"{args.fund}: only the latest file is published")
    con = connect(args.fund)
    url = F["dated"].format(d=args.date) if args.date else F["latest"]
    as_of, n, existed = store(con, args.fund, fetch(args.fund, url))
    print(f"{args.fund} {as_of}: {n} lines {'(updated)' if existed else '(new)'}")


def cmd_backfill(args):
    if not FUNDS[args.fund]["dated"]:
        sys.exit(f"{args.fund}: only the latest file is published, no history to backfill")
    con = connect(args.fund)
    have = {r[0] for r in con.execute("SELECT as_of FROM snapshots")}
    day = dt.date.today()
    start = (dt.date.fromisoformat(args.since) if args.since
             else day - dt.timedelta(days=args.days))
    while day > start:
        day -= dt.timedelta(days=1)
        if day.weekday() >= 5 or day.isoformat() in have:
            continue
        try:
            data = download(FUNDS[args.fund]["dated"].format(d=day.strftime("%Y%m%d")))
            as_of, n, _ = store(con, args.fund, data)
            have.add(as_of)
            print(f"{day} -> {as_of}: {n} lines")
        except Exception as e:  # holidays, missing files…
            print(f"{day}: skipped ({e})")
        time.sleep(0.4)


# ---------------------------------------------------------------- report

def report_dates(all_dates, daily_days=365):
    """Daily dates for the last year, plus the last date of each earlier month."""
    if not all_dates:
        return []
    cutoff = (dt.date.fromisoformat(all_dates[-1]) - dt.timedelta(days=daily_days)).isoformat()
    month_end = {}
    for d in all_dates:
        month_end[d[:7]] = d  # sorted, so the last one wins
    keep = set(d for d in all_dates if d >= cutoff) | set(month_end.values())
    return [d for d in all_dates if d in keep]


def clean_issuer_name(name):
    return re.sub(r"\s+(144A|REG ?S)$", "", name.strip(), flags=re.I)


SUFFIXES = {"INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LIMITED", "PLC",
            "SA", "AG", "NV", "SE", "LLC", "LP", "THE", "NEW", "HLDGS", "HOLDINGS", "HOLDING"}


def name_key(name):
    """Issuer name reduced for matching: 'SOUTHERN COMPANY (THE) 144A' and 'SOUTHERN CO' -> 'SOUTHERN'."""
    words = re.sub(r"[^A-Z0-9 ]", " ", clean_issuer_name(name).upper().replace(".", "")).split()
    while len(words) > 1 and words[-1] in SUFFIXES:
        words.pop()
    return " ".join(words)


def group_issuers(info, ids, series):
    """Group lines by issuer: same 6-character CUSIP prefix (issuer code, tag '#xxxxxx'),
    same ISIN (tag '@isin', across funds) or same name once '144A' and legal suffixes
    (Inc, Ltd, Corp…) are stripped. Cash and money-market lines are left out.
    Returns ({key: issuer index}, [issuer names])."""
    parent = {}

    def find(a):
        while parent.setdefault(a, a) != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    keys = [k for k in info if info[k]["ac"] not in ("Cash", "Money Market")]
    for k in keys:
        tags = {t if t[:1] in "#@" else "n:" + name_key(t) for t in ids[k]}
        for t in tags:
            parent[find(t)] = find("k:" + k)
    groups = {}
    for k in keys:
        groups.setdefault(find("k:" + k), []).append(k)
    iss_of, names = {}, []
    for members in groups.values():
        # display name: the largest line on the most recent date any member is held
        best = max(members, key=lambda k: (max(series[k]), series[k][max(series[k])][2] or 0))
        for k in members:
            iss_of[k] = len(names)
        names.append(clean_issuer_name(info[best]["name"]))
    return iss_of, names


def accrual_dates(all_dates):
    """ICVT: {key: date interest starts to accrue}, from the raw files (last one of each of the last 13 months).
    Needed for the first coupon of recent issues; the date isn't in the database."""
    last, out = {}, {}
    for d in all_dates:
        last[d[:7]] = d
    for d in [last[m] for m in sorted(last)[-13:]]:
        path = RAW / f"ICVT_{d}.csv.gz"
        if not path.exists():
            continue
        text = gzip.decompress(path.read_bytes()).decode("utf-8-sig", errors="replace")
        for r in csv.DictReader(io.StringIO(text[text.index("Name,Sector"):])):
            acc = parse_date(r.get("Accrual Date") or "")
            if acc:
                out[(r.get("ISIN") or "").strip()] = acc
    return out


def build_data(con, fund):
    all_dates = [r[0] for r in con.execute("SELECT as_of FROM snapshots ORDER BY as_of")]
    dates = report_dates(all_dates)
    idx = {d: i for i, d in enumerate(dates)}
    snaps = {r[0]: dict(shares=r[1], n=r[2], mv=r[3])
             for r in con.execute("SELECT as_of, shares_outstanding, n_lines, total_mv FROM snapshots")}
    con.execute("CREATE TEMP TABLE IF NOT EXISTS rd(as_of TEXT PRIMARY KEY)")
    con.execute("DELETE FROM rd")
    con.executemany("INSERT INTO rd VALUES (?)", [(d,) for d in dates])
    series, info, ids = {}, {}, {}
    for (as_of, key, name, sector, ac, w, par, price, mv, isin, cusip, coupon, mat, ytw, loc, ccy) in con.execute(
            "SELECT h.as_of,key,name,sector,asset_class,weight,par,price,market_value,isin,cusip,coupon,"
            "maturity,ytw,location,currency FROM holdings h JOIN rd USING(as_of) ORDER BY h.as_of"):
        series.setdefault(key, {})[idx[as_of]] = (price, par, w, mv)
        info[key] = dict(name=name, sector=sector, ac=ac, isin=isin, coupon=coupon,
                         maturity=mat, ytw=ytw, loc=loc, ccy=ccy)
        ids.setdefault(key, set()).add(name)
        if cusip and len(cusip) >= 6 and cusip != "-":
            ids[key].add("#" + cusip[:6])
    iss_of, issuers = group_issuers(info, ids, series)
    r2 = lambda x, k: None if x is None else round(x, k)
    with_mv = fund != "ICVT"
    accrual = accrual_dates(all_dates) if fund == "ICVT" else {}
    out = []
    for key, s in series.items():
        lo, hi = min(s), max(s)
        rng = range(lo, hi + 1)
        out.append(dict(key=key, **info[key], s=lo, iss=iss_of.get(key),
                        p=[r2(s[i][0], 3) if i in s else None for i in rng],
                        q=[None if i not in s or s[i][1] is None else int(round(s[i][1])) for i in rng],
                        w=[r2(s[i][2], 3) if i in s else None for i in rng]))
        if info[key]["isin"] in accrual:
            out[-1]["acc"] = accrual[info[key]["isin"]]
        if with_mv:  # par is in local currency: ship the USD market value
            out[-1]["m"] = [None if i not in s or s[i][3] is None else int(round(s[i][3])) for i in rng]
    return dict(fund=FUNDS[fund]["page"], funds=[[k, f["report"]] for k, f in FUNDS.items()] + [["Compare", "compare.html"], ["Funds (monthly)", "funds.html"]],
                dates=dates, snaps=[snaps[d] for d in dates], lines=out, issuers=issuers,
                first=all_dates[0], ndays=len(all_dates),
                daily_from=next((d for d in dates if d >= (dt.date.fromisoformat(dates[-1]) - dt.timedelta(days=365)).isoformat()), dates[0]),
                generated=dt.datetime.now().isoformat(timespec="minutes"))


def cmd_report(args):
    con = connect(args.fund)
    if not con.execute("SELECT 1 FROM snapshots").fetchone():
        sys.exit(f"{args.fund}: empty database, run fetch first")
    data = build_data(con, args.fund)
    tpl = (HERE / "report_template.html").read_text(encoding="utf-8")
    html = tpl.replace("/*__DATA__*/null", json.dumps(data, separators=(",", ":")))
    out = HERE / FUNDS[args.fund]["report"]
    out.write_text(html, encoding="utf-8")
    print(f"Report: {out} ({len(data['dates'])} dates, {len(data['lines'])} lines)")


def build_compare():
    """All funds on the dates at least two of them have, with issuers matched across funds.
    The page compares any two funds, on the dates both have."""
    funds, cons, have = [], {}, {}
    for f in FUNDS:
        con = connect(f)
        days = {r[0] for r in con.execute("SELECT as_of FROM snapshots")}
        if days:
            funds.append(f)
            cons[f], have[f] = con, days
    count = collections.Counter(d for days in have.values() for d in days)
    dates = report_dates(sorted(d for d, k in count.items() if k >= 2))
    if not dates:
        return None
    idx = {d: i for i, d in enumerate(dates)}
    series, info, ids = {}, {}, {}
    for fi, fund in enumerate(funds):
        con = cons[fund]
        con.execute("CREATE TEMP TABLE IF NOT EXISTS rd(as_of TEXT PRIMARY KEY)")
        con.execute("DELETE FROM rd")
        con.executemany("INSERT INTO rd VALUES (?)", [(d,) for d in dates])
        for (as_of, key, name, sector, ac, w, price, mv, isin, cusip, coupon, mat, loc, ccy) in con.execute(
                "SELECT h.as_of,key,name,sector,asset_class,weight,price,market_value,isin,cusip,coupon,"
                "maturity,location,currency FROM holdings h JOIN rd USING(as_of) ORDER BY h.as_of"):
            k = f"{fi}:{key}"
            series.setdefault(k, {})[idx[as_of]] = (price, None, w, mv)
            info[k] = dict(f=fi, key=key, name=name, sector=sector, ac=ac, isin=isin, coupon=coupon,
                           maturity=mat, loc=loc, ccy=ccy)
            t = ids.setdefault(k, set())
            t.add(name)
            if cusip and len(cusip) >= 6 and cusip != "-":
                t.add("#" + cusip[:6])
            if isin and len(isin) == 12:
                t.add("@" + isin)
    # display name across funds: ICVT's first (cleaner names), else the other funds'
    iss_of, names = group_issuers(info, ids, {k: {i + (0 if info[k]["f"] == 0 else -len(dates)): v
                                                    for i, v in s_.items()} for k, s_ in series.items()})
    # only ICVT gives sectors, and CWB/FCVT give no country: borrow the issuer's when another fund has it
    borrowed = {"sector": {}, "loc": {}}
    for k, x in info.items():
        for field, known in borrowed.items():
            if x[field] and k in iss_of:
                known.setdefault(iss_of[k], x[field])
    r2 = lambda x, n: None if x is None else round(x, n)
    lines = []
    for k, s_ in series.items():
        x = info[k]
        lo, hi = min(s_), max(s_)
        rng = range(lo, hi + 1)
        lines.append(dict(f=x["f"], key=x["key"], name=clean_issuer_name(x["name"]), isin=x["isin"], ac=x["ac"],
                          sector=x["sector"] or borrowed["sector"].get(iss_of.get(k)) or "",
                          loc=x["loc"] or borrowed["loc"].get(iss_of.get(k)) or "", ccy=x["ccy"],
                          coupon=x["coupon"], maturity=x["maturity"], iss=iss_of.get(k), s=lo,
                          p=[r2(s_[i][0], 3) if i in s_ else None for i in rng],
                          w=[r2(s_[i][2], 4) if i in s_ else None for i in rng],
                          m=[None if i not in s_ or s_[i][3] is None else int(round(s_[i][3])) for i in rng]))
    return dict(dates=dates, issuers=names, lines=lines,
                funds=[dict(ticker=f, name=FUNDS[f]["page"]["name"], report=FUNDS[f]["report"],
                            has=[int(d in have[f]) for d in dates]) for f in funds],
                generated=dt.datetime.now().isoformat(timespec="minutes"))


def cmd_compare(args):
    data = build_compare()
    if not data:
        sys.exit("compare: no two funds have a date in common yet")
    tpl = (HERE / "compare_template.html").read_text(encoding="utf-8")
    out = HERE / "compare.html"
    out.write_text(tpl.replace("/*__DATA__*/null", json.dumps(data, separators=(",", ":"))), encoding="utf-8")
    print(f"Comparison: {out} ({len(data['dates'])} dates, {len(data['issuers'])} issuers)")


def cmd_fetchraw(args):
    """Download the latest file into raw/ only (no database): used by the cloud backup job."""
    F = FUNDS[args.fund]
    data = fetch(args.fund, F["latest"])
    as_of, _, rows = F["parse"](data)
    if not as_of:
        raise RuntimeError("holdings date not found in the file")
    changed = save_raw(args.fund, data, as_of, rows)
    print(f"{args.fund} {as_of}: {len(rows)} lines {'(saved)' if changed else '(already in raw/)'}")


def cmd_sync(args):
    """Load into each database the raw files it doesn't have yet (e.g. pushed by the cloud job)."""
    for fund, F in FUNDS.items():
        con = connect(fund)
        have = {r[0] for r in con.execute("SELECT as_of FROM snapshots")}
        for f in sorted(RAW.glob(F["raw"].format(d="*"))):
            if f.name[len(fund) + 1:len(fund) + 11] not in have:
                as_of, n, _ = store(con, fund, F["unpack"](f.read_bytes()))
                print(f"{fund} {as_of}: {n} lines (from raw/)")


def cmd_rebuild(args):
    F = FUNDS[args.fund]
    con = connect(args.fund)
    for f in sorted(RAW.glob(F["raw"].format(d="*"))):
        as_of, n, _ = store(con, args.fund, F["unpack"](f.read_bytes()))
        print(f"{as_of}: {n} lines")


def cmd_daily(args):
    args.date = None
    failed = False
    for fund in FUNDS:
        args.fund = fund
        try:
            cmd_fetch(args)
        except Exception as e:
            print(f"{fund}: download failed: {e}", file=sys.stderr)
        try:
            cmd_report(args)
        except (Exception, SystemExit) as e:
            print(f"{fund}: report failed: {e}", file=sys.stderr)
            failed = True
    try:
        cmd_compare(args)
    except (Exception, SystemExit) as e:
        print(f"compare failed: {e}", file=sys.stderr)
        failed = True
    if failed:
        sys.exit(1)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    fp = argparse.ArgumentParser(add_help=False)
    fp.add_argument("--fund", default="ICVT", type=str.upper, choices=list(FUNDS))
    sp = p.add_subparsers(dest="cmd", required=True)
    f = sp.add_parser("fetch", parents=[fp]); f.add_argument("--date", help="YYYYMMDD"); f.set_defaults(fn=cmd_fetch)
    b = sp.add_parser("backfill", parents=[fp]); b.add_argument("--days", type=int, default=90)
    b.add_argument("--since", help="YYYY-MM-DD, e.g. 2015-06-01 for the full history"); b.set_defaults(fn=cmd_backfill)
    sp.add_parser("report", parents=[fp]).set_defaults(fn=cmd_report)
    sp.add_parser("daily", help="fetch + report, all funds, + comparison").set_defaults(fn=cmd_daily)
    sp.add_parser("compare", help="generate compare.html (any two funds)").set_defaults(fn=cmd_compare)
    sp.add_parser("fetchraw", parents=[fp], help="download the latest file into raw/ only").set_defaults(fn=cmd_fetchraw)
    sp.add_parser("sync", help="load raw/ files missing from the databases").set_defaults(fn=cmd_sync)
    sp.add_parser("rebuild", parents=[fp], help="rebuild the fund's database from raw/").set_defaults(fn=cmd_rebuild)
    a = p.parse_args()
    a.fn(a)

if __name__ == "__main__":
    main()
