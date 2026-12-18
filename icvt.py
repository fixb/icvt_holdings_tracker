#!/usr/bin/env python3
"""Daily tracker for the holdings of the iShares Convertible Bond ETF (ICVT).

Usage:
  python3 icvt.py fetch                # download the latest holdings file
  python3 icvt.py fetch --date 20261210
  python3 icvt.py backfill --days 90   # fill in history (business days)
  python3 icvt.py backfill --since 2015-06-01   # full history since inception
  python3 icvt.py report               # generate index.html
  python3 icvt.py daily                # fetch + report (for the morning job)
  python3 icvt.py rebuild              # rebuild icvt.db from raw/

Price: the iShares file has no price column. We compute an implied price
= Market Value / Par Value x 100 (% of par) for bonds,
and Market Value / quantity for equity lines (preferreds, warrants).
"""
import argparse
import csv
import gzip
import datetime as dt
import io
import json
import re
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB = HERE / "icvt.db"
REPORT = HERE / "index.html"
RAW = HERE / "raw"

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")
LATEST_URL = ("https://www.ishares.com/us/products/272819/"
              "ishares-convertible-bond-etf/latest-holdings.csv")
DATED_URL = ("https://www.blackrock.com/varnish-api/blk-one01-product-data/product-data/"
             "api/v1/get-fund-document?appType=PRODUCT_PAGE&appSubType=ISHARES"
             "&targetSite=us-ishares&locale=en_US&portfolioId=272819&userType=individual"
             "&asOfDate={d}&component=holdings")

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
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/csv,*/*"})
    with urllib.request.urlopen(req, timeout=60) as r:
        text = r.read().decode("utf-8-sig", errors="replace")
    if text.lstrip().startswith("<"):
        raise RuntimeError("iShares returned an HTML page instead of the CSV (URL changed?)")
    return text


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


def connect():
    con = sqlite3.connect(DB)
    con.executescript(SCHEMA)
    return con


def store(con, text):
    as_of, shares, rows = parse(text)
    if not as_of:
        raise RuntimeError("'Fund Holdings as of' date not found")
    exists = con.execute("SELECT 1 FROM snapshots WHERE as_of=?", (as_of,)).fetchone()
    RAW.mkdir(exist_ok=True)
    data = gzip.compress(text.encode("utf-8"), mtime=0)  # deterministic: same content, same bytes
    path = RAW / f"ICVT_{as_of}.csv.gz"
    if not path.exists() or path.read_bytes() != data:
        path.write_bytes(data)
    (RAW / f"ICVT_{as_of}.csv").unlink(missing_ok=True)  # old uncompressed copy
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
    con = connect()
    url = DATED_URL.format(d=args.date) if args.date else LATEST_URL
    as_of, n, existed = store(con, download(url))
    print(f"{as_of}: {n} lines {'(updated)' if existed else '(new)'}")


def cmd_backfill(args):
    con = connect()
    have = {r[0] for r in con.execute("SELECT as_of FROM snapshots")}
    day = dt.date.today()
    start = (dt.date.fromisoformat(args.since) if args.since
             else day - dt.timedelta(days=args.days))
    while day > start:
        day -= dt.timedelta(days=1)
        if day.weekday() >= 5 or day.isoformat() in have:
            continue
        try:
            text = download(DATED_URL.format(d=day.strftime("%Y%m%d")))
            as_of, n, _ = store(con, text)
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


def group_issuers(info, ids, series):
    """Group lines by issuer: same 6-character CUSIP prefix (issuer code) or same name
    once '144A' is stripped. Cash and money-market lines are left out.
    Returns ({key: issuer index}, [issuer names])."""
    parent = {}

    def find(a):
        while parent.setdefault(a, a) != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    keys = [k for k in info if info[k]["ac"] not in ("Cash", "Money Market")]
    for k in keys:
        tags = {t if t.startswith("#") else "n:" + clean_issuer_name(t).upper() for t in ids[k]}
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


def build_data(con):
    all_dates = [r[0] for r in con.execute("SELECT as_of FROM snapshots ORDER BY as_of")]
    dates = report_dates(all_dates)
    idx = {d: i for i, d in enumerate(dates)}
    snaps = {r[0]: dict(shares=r[1], n=r[2], mv=r[3])
             for r in con.execute("SELECT as_of, shares_outstanding, n_lines, total_mv FROM snapshots")}
    con.execute("CREATE TEMP TABLE IF NOT EXISTS rd(as_of TEXT PRIMARY KEY)")
    con.execute("DELETE FROM rd")
    con.executemany("INSERT INTO rd VALUES (?)", [(d,) for d in dates])
    series, info, ids = {}, {}, {}
    for (as_of, key, name, sector, ac, w, par, price, isin, cusip, coupon, mat, ytw, loc) in con.execute(
            "SELECT h.as_of,key,name,sector,asset_class,weight,par,price,isin,cusip,coupon,"
            "maturity,ytw,location FROM holdings h JOIN rd USING(as_of) ORDER BY h.as_of"):
        series.setdefault(key, {})[idx[as_of]] = (price, par, w)
        info[key] = dict(name=name, sector=sector, ac=ac, isin=isin, coupon=coupon,
                         maturity=mat, ytw=ytw, loc=loc)
        ids.setdefault(key, set()).add(name)
        if cusip and len(cusip) >= 6 and cusip != "-":
            ids[key].add("#" + cusip[:6])
    iss_of, issuers = group_issuers(info, ids, series)
    r2 = lambda x, k: None if x is None else round(x, k)
    out = []
    for key, s in series.items():
        lo, hi = min(s), max(s)
        rng = range(lo, hi + 1)
        out.append(dict(key=key, **info[key], s=lo, iss=iss_of.get(key),
                        p=[r2(s[i][0], 3) if i in s else None for i in rng],
                        q=[None if i not in s or s[i][1] is None else int(round(s[i][1])) for i in rng],
                        w=[r2(s[i][2], 3) if i in s else None for i in rng]))
    return dict(dates=dates, snaps=[snaps[d] for d in dates], lines=out, issuers=issuers,
                first=all_dates[0], ndays=len(all_dates),
                daily_from=next((d for d in dates if d >= (dt.date.fromisoformat(dates[-1]) - dt.timedelta(days=365)).isoformat()), dates[0]),
                generated=dt.datetime.now().isoformat(timespec="minutes"))


def cmd_report(args):
    con = connect()
    data = build_data(con)
    if not data["dates"]:
        sys.exit("Empty database: run fetch or backfill first")
    tpl = (HERE / "report_template.html").read_text(encoding="utf-8")
    html = tpl.replace("/*__DATA__*/null", json.dumps(data, separators=(",", ":")))
    REPORT.write_text(html, encoding="utf-8")
    print(f"Report: {REPORT} ({len(data['dates'])} dates, {len(data['lines'])} lines)")


def cmd_rebuild(args):
    con = connect()
    for f in sorted(RAW.glob("ICVT_*.csv*")):
        if f.suffix == ".gz":
            with gzip.open(f, "rt", encoding="utf-8") as fh:
                text = fh.read()
        else:
            text = f.read_text(encoding="utf-8")
        as_of, n, _ = store(con, text)
        print(f"{as_of}: {n} lines")


def cmd_daily(args):
    args.date = None
    try:
        cmd_fetch(args)
    except Exception as e:
        print(f"Download failed: {e}", file=sys.stderr)
    cmd_report(args)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = p.add_subparsers(dest="cmd", required=True)
    f = sp.add_parser("fetch"); f.add_argument("--date", help="YYYYMMDD"); f.set_defaults(fn=cmd_fetch)
    b = sp.add_parser("backfill"); b.add_argument("--days", type=int, default=90)
    b.add_argument("--since", help="YYYY-MM-DD, e.g. 2015-06-01 for the full history"); b.set_defaults(fn=cmd_backfill)
    sp.add_parser("report").set_defaults(fn=cmd_report)
    sp.add_parser("daily").set_defaults(fn=cmd_daily)
    sp.add_parser("rebuild", help="rebuild icvt.db from raw/").set_defaults(fn=cmd_rebuild)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
