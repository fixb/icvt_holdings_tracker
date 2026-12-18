#!/usr/bin/env python3
"""Suivi quotidien des holdings de l'ETF iShares Convertible Bond (ICVT).

Usage :
  python3 icvt.py fetch                # récupère le dernier fichier de holdings
  python3 icvt.py fetch --date 20261210
  python3 icvt.py backfill --days 90   # remplit l'historique (jours ouvrés)
  python3 icvt.py report               # génère index.html
  python3 icvt.py daily                # fetch + report (pour la tâche du matin)
  python3 icvt.py rebuild              # reconstruit icvt.db depuis raw/

Prix : le fichier iShares ne donne pas de prix. On calcule un prix implicite
= Market Value / Par Value x 100 (en % du nominal) pour les obligations,
et Market Value / quantité pour les lignes actions (préférentielles, warrants).
"""
import argparse
import csv
import datetime as dt
import io
import json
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
        raise RuntimeError("iShares a renvoyé une page HTML au lieu du CSV (URL changée ?)")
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
        raise RuntimeError("En-tête des holdings introuvable")
    as_of = parse_date(meta.get("Fund Holdings as of"))
    shares = num(meta.get("Shares Outstanding"))
    rows = []
    reader = csv.DictReader(io.StringIO("\n".join(lines[header_idx:])))
    for r in reader:
        name = (r.get("Name") or "").strip()
        if not name or r.get("Asset Class") is None:
            break  # fin du tableau (texte légal)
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
    # Agréger d'éventuels doublons de clé (ex. plusieurs lignes de cash)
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
        raise RuntimeError("Date 'Fund Holdings as of' introuvable")
    exists = con.execute("SELECT 1 FROM snapshots WHERE as_of=?", (as_of,)).fetchone()
    RAW.mkdir(exist_ok=True)
    (RAW / f"ICVT_{as_of}.csv").write_text(text, encoding="utf-8")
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
    print(f"{as_of}: {n} lignes {'(mis à jour)' if existed else '(nouveau)'}")


def cmd_backfill(args):
    con = connect()
    have = {r[0] for r in con.execute("SELECT as_of FROM snapshots")}
    day = dt.date.today()
    for _ in range(args.days):
        day -= dt.timedelta(days=1)
        if day.weekday() >= 5 or day.isoformat() in have:
            continue
        try:
            text = download(DATED_URL.format(d=day.strftime("%Y%m%d")))
            as_of, n, _ = store(con, text)
            have.add(as_of)
            print(f"{day} -> {as_of}: {n} lignes")
        except Exception as e:  # jours fériés, fichiers manquants…
            print(f"{day}: ignoré ({e})")
        time.sleep(0.4)


# ---------------------------------------------------------------- rapport

def build_data(con):
    dates = [r[0] for r in con.execute("SELECT as_of FROM snapshots ORDER BY as_of")]
    snaps = {r[0]: dict(shares=r[1], n=r[2], mv=r[3])
             for r in con.execute("SELECT as_of, shares_outstanding, n_lines, total_mv FROM snapshots")}
    series = {}
    info = {}
    for (as_of, key, name, sector, ac, mv, w, par, price, isin, coupon, mat, ytw, loc) in con.execute(
            "SELECT as_of,key,name,sector,asset_class,market_value,weight,par,price,isin,coupon,"
            "maturity,ytw,location FROM holdings ORDER BY as_of"):
        series.setdefault(key, {})[as_of] = [price, par, w, mv]
        info[key] = dict(name=name, sector=sector, ac=ac, isin=isin, coupon=coupon,
                         maturity=mat, ytw=ytw, loc=loc)
    idx = {d: i for i, d in enumerate(dates)}
    out = []
    for key, s in series.items():
        arr = [None] * len(dates)
        for d, v in s.items():
            arr[idx[d]] = [None if x is None else round(x, 4) for x in v]
        out.append(dict(key=key, **info[key], h=arr))
    return dict(dates=dates, snaps=[snaps[d] for d in dates], lines=out,
                generated=dt.datetime.now().isoformat(timespec="minutes"))


def cmd_report(args):
    con = connect()
    data = build_data(con)
    if not data["dates"]:
        sys.exit("Base vide : lancez d'abord fetch ou backfill")
    tpl = (HERE / "report_template.html").read_text(encoding="utf-8")
    html = tpl.replace("/*__DATA__*/null", json.dumps(data, separators=(",", ":")))
    REPORT.write_text(html, encoding="utf-8")
    print(f"Rapport : {REPORT} ({len(data['dates'])} dates, {len(data['lines'])} lignes)")


def cmd_rebuild(args):
    con = connect()
    for f in sorted(RAW.glob("ICVT_*.csv")):
        as_of, n, _ = store(con, f.read_text(encoding="utf-8"))
        print(f"{as_of}: {n} lignes")


def cmd_daily(args):
    args.date = None
    try:
        cmd_fetch(args)
    except Exception as e:
        print(f"Échec du téléchargement : {e}", file=sys.stderr)
    cmd_report(args)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = p.add_subparsers(dest="cmd", required=True)
    f = sp.add_parser("fetch"); f.add_argument("--date", help="AAAAMMJJ"); f.set_defaults(fn=cmd_fetch)
    b = sp.add_parser("backfill"); b.add_argument("--days", type=int, default=90); b.set_defaults(fn=cmd_backfill)
    sp.add_parser("report").set_defaults(fn=cmd_report)
    sp.add_parser("daily").set_defaults(fn=cmd_daily)
    sp.add_parser("rebuild", help="reconstruit icvt.db depuis raw/").set_defaults(fn=cmd_rebuild)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
