#!/usr/bin/env python3
"""Month-end performance of convertible bond funds, read from the managers' letters and fund pages.

  python3 funds.py fetch            # download the official documents, extract the figures, write funds.html
  python3 funds.py fetch --only ID  # one source
  python3 funds.py load ID FILE     # extract from a document already on disk
  python3 funds.py backfill         # past letters of the managers whose address contains the date
  python3 funds.py report           # only regenerate funds.html

Extracted figures go to raw/funds_monthly.csv (one row per share and month-end, versioned).
The documents themselves stay in docs_cache/ (not versioned: they belong to the managers).
PDFs are converted to text with Ghostscript (gs).

3-year and 5-year returns are annualised; shorter periods are cumulative. Each fund is compared with
the benchmark printed in its own document. Fund assets and net flows go to raw/funds_aum.csv. A document whose ISIN or date can't be found is refused.
"""
import argparse
import csv
import datetime as dt
import html
import json
import re
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path

import icvt

HERE = Path(__file__).resolve().parent
CSV = HERE / "raw" / "funds_monthly.csv"
CACHE = HERE / "docs_cache"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")
PERIODS = ["r1m", "r3m", "ytd", "r1y", "r3y", "r5y"]
FIELDS = (["id", "date"] + PERIODS + ["b_" + p for p in PERIODS]
          + ["nav", "aum_m", "aum_ccy", "delta", "b_delta", "duration", "b_duration", "yield", "premium", "top"])

NUM = r"[-+−]?\d{1,3}(?:[  ]\d{3})+(?:[.,]\d+)?|[-+−]?\d+(?:[.,]\d+)?"


def f(s):
    s = re.sub(r"[  %]", "", s).replace("−", "-")
    return float(s.replace(",", "." if "." not in s else ""))


def pcts(s):
    """Numbers of a table row, in order (no thousands separator: '1 234' is two numbers)."""
    return [f(x) for x in re.findall(r"(?<![\w.,])[-+−]?\d+(?:[.,]\d+)?(?![\d.,]*\w)", s.replace("%", " "))]


def ann(cum, years):
    return None if cum is None else round(((1 + cum / 100) ** (1 / years) - 1) * 100, 2)


def one(pattern, t, flags=re.S):
    m = re.search(pattern, t, flags)
    if not m:
        raise ValueError(f"not found: {pattern[:60]}")
    return m.group(1)


def opt(pattern, t):
    m = re.search(pattern, t, re.S)
    return f(m.group(1)) if m else None


def row(t, start, label, n):
    """Numbers of the first line beginning with `label` after the `start` text; at least n of them."""
    i = t.find(start)
    if i < 0:
        raise ValueError(f"section not found: {start}")
    for ln in t[i:].split("\n"):
        ln = ln.strip()
        if ln.startswith(label):
            v = pcts(ln[len(label):])
            if len(v) >= n:
                return v
    raise ValueError(f"row not found: {label}")


def perf(fund, bench, order, cumulative=False):
    out = {}
    for pre, vals in (("", fund), ("b_", bench)):
        for name, v in zip(order, vals or []):
            if name:
                if cumulative and name in ("r3y", "r5y"):
                    v = ann(v, int(name[1]))
                out[pre + name] = v
    return out


def date_dmy(s):
    d, m, y = re.split(r"[./]", s)
    return f"{y}-{int(m):02d}-{int(d):02d}"


MONTHS = {m: i % 12 + 1 for i, m in enumerate(
    "january february march april may june july august september october november december "
    "janvier février mars avril mai juin juillet août septembre octobre novembre décembre "
    "januar februar märz april mai juni juli august september oktober november dezember".split())}


def month_end(text):
    """'30 Novembre 2026', '30. November 2026', 'November 2026' -> last day of that month."""
    m = re.search(r"([A-Za-zéûä]+)\s+(20\d\d)", text)
    y, mo = int(m.group(2)), MONTHS[m.group(1).lower()]
    return (dt.date(y + mo // 12, mo % 12 + 1, 1) - dt.timedelta(days=1)).isoformat()


# ------------------------------------------------------------- one parser per document layout

def ecofi(t):
    o = ["ytd", "r1m", "r3m", None, "r1y", "r3y", "r5y"]
    s = t[t.index("Performances ne", t.index("calendaires")):]
    rows = [pcts(x) for x in re.findall(r"\n *Performance ([-+\d][^\n]*)", s)]
    return dict(perf(rows[0], rows[1], o, True), date=month_end(one(r"Reporting \S*nancier\s+(\w+ 20\d\d)", t)),
                nav=opt(r"Valeur liquidative \(€\) ([\d ,]+)", t), aum_m=opt(r"Actif net du fonds \(en M€\) ([\d ,]+)", t),
                aum_ccy="EUR", delta=opt(r"\n *([\d,]+) *\n *Delta ", t), duration=opt(r"Sensibilité Taux ([\d,]+)", t))


def groupama(t):
    o = ["ytd", "r1m", "r3m", "r1y", "r3y", "r5y"]
    k = "Net cumulative returns"
    m = re.search(r"([\d ]+,\d+) M € +([\d ]+,\d+) €", t)
    two = lambda label: [f(x) for x in re.search(label + r" ([-\d,]+)%? ([-\d,]+)", t).groups()]
    de, du = two("Equity sensitivity"), two("Modified duration")
    return dict(perf(row(t, k, "Fund", 6), row(t, k, "Benchmark", 6), o, True),
                date=date_dmy(one(r"Data as of (\d\d/\d\d/20\d\d)", t)), aum_m=f(m.group(1)), aum_ccy="EUR",
                nav=f(m.group(2)), delta=de[0], b_delta=de[1], duration=du[0], b_duration=du[1],
                **{"yield": two("Average yield")[0]})


def cmam(t):
    o = ["r1m", "r3m", None, "ytd", "r1y", "r3y", "r5y"]
    s = t[t.index("Cumulées 1 mois"):]
    return dict(perf(pcts(one(r"Fonds ([-\d][^\n]*)", s)), pcts(one(r"Référence ([-\d][^\n]*)", s)), o, True),
                date=month_end(one(r"Reporting Mensuel - \d+ (\w+ 20\d\d)", t)),
                nav=opt(r"Valeur liquidative : ([\d,]+)", t), aum_m=opt(r"Actif sous gestion : ([\d ,]+)M", t),
                aum_ccy="EUR", duration=opt(r"Sensibilité taux ([\d,]+)", t))


def ofi(t):
    lines = {"1 mois": "r1m", "3 mois": "r3m", "Da*": "ytd", "1 an": "r1y", "3 ans": "r3y", "5 ans": "r5y"}
    v = {p: row(t, "Performances cumul", k, 2) for k, p in lines.items()}
    return dict(perf([x[0] for x in v.values()], [x[1] for x in v.values()], list(v), True),
                date=date_dmy(one(r"(\d\d/\d\d/20\d\d)", t)), nav=opt(r"Valeur liquidative ([\d ]+,\d+)", t),
                aum_m=opt(r"Actif net du fonds ([\d ]+,\d+)", t), aum_ccy="EUR",
                duration=opt(r"Sensibilité taux ([\d,]+)", t))


def amundi(t):
    o = ["ytd", "r1m", "r3m", "r1y", "r3y", "r5y"]
    k = "Performances glissantes"
    d = re.search(r"Delta action \(1%\) \S+ ([\d,]+)% ([\d,]+)%", t)
    s = re.search(r"\n *Sensibilité \S+ ([\d,]+) ([\d,]+)", t)
    return dict(perf(row(t, k, "Portefeuille", 6), row(t, k, "Indice", 6), o, True),
                date=date_dmy(one(r"(\d\d/\d\d/20\d\d)", t)), nav=opt(r"\(C\) ([\d ,]+) \(", t),
                aum_m=opt(r"Actif géré :\s+([\d ,]+) \( millions", t), aum_ccy="EUR",
                delta=f(d.group(1)), b_delta=f(d.group(2)), duration=f(s.group(1)), b_duration=f(s.group(2)))


def dnca(t):
    o = ["r1m", "ytd", "r1y", "r3y", "r5y"]
    k = "Cumulative performances"
    top = re.findall(r"\n *([A-Z][^\n%]+ [\d.]+% 20\d\d CV) ([\d.]+)%", t[t.index("Main positions"):])[:10]
    return dict(perf(row(t, k, "I Share", 5), row(t, k, "Reference Index", 5), o, True),
                date=month_end(one(r"Data as of \d+ (\w+ 20\d\d)", t)), nav=opt(r"NAV \(EUR\) ([\d.]+)", t),
                aum_m=opt(r"Net assets \(€M\) ([\d,.]+)", t), aum_ccy="EUR", delta=opt(r"\n *Delta (\d+)%", t),
                duration=opt(r"Average modified duration ([\d.]+)", t), premium=opt(r"Average premium ([\d.]+)%", t),
                top=json.dumps([[a, f(b)] for a, b in top]), **{"yield": opt(r"Average yield ([-\d.]+)%", t)})


def schelcher(t):
    lines = {"1 Mois": "r1m", "Début de l'année": "ytd", "1 an": "r1y", "3 ans": "r3y", "5 ans": "r5y"}
    v = {p: row(t, "Cumulées", k, 2) for k, p in lines.items()}
    two = lambda label: [f(x) for x in re.search(label + r" ([-\d,]+)%? ([-\d,]+)", t).groups()]
    de, du = two("Sensibilité Actions"), two("Sensibilité Taux")
    return dict(perf([x[0] for x in v.values()], [x[1] for x in v.values()], list(v), True),
                date=month_end(one(r"REPORTING \d+ (\w+ 20\d\d)", t)), nav=opt(r"VL: ([\d ]+,\d+)", t),
                delta=de[0], b_delta=de[1], duration=du[0], b_duration=du[1],
                **{"yield": two("Taux Actuariel")[0]})


def lazard(t):
    # 1 month, YTD, 1, 3 and 5 years and since inception, cumulative; then annualised
    s = t[t.index("Cumulative Annualized"):]
    rows = [pcts(x) for x in re.findall(r"\n *((?:[-+]?\d+\.\d+% *){8,})", s)]
    c = re.search(r"\n *([\d.]+) ([\d.]+) [A-D]+[-+]?\s*\n *Fund\b.*?\n *([\d.]+) ([\d.]+) [A-D]+", t, re.S)
    m, y = one(r"(\d\d-20\d\d)", t).split("-")
    end = (dt.date(int(y) + int(m) // 12, int(m) % 12 + 1, 1) - dt.timedelta(days=1)).isoformat()
    return dict(perf(rows[0], rows[1], ["r1m", "ytd", "r1y", "r3y", "r5y"], True), date=end,
                nav=opt(r"ISIN Code\s+([\d.]+)", t), aum_m=opt(r"([\d.]+) M[^\n]*\n *Total net assets", t),
                aum_ccy="EUR", duration=f(c.group(1)), delta=f(c.group(2)), b_duration=f(c.group(3)),
                b_delta=f(c.group(4)))


def lfde(t):
    o = ["ytd", "r1m", "r1y", "r3y", "r5y"]
    s = t[t.index("PERFORMANCES CUMUL"):]
    return dict(perf(pcts(one(r"OPC ([-\d][^\n]*)", s)), pcts(one(r"Indicateur de référence ([-\d][^\n]*)", s)), o, True),
                date=month_end(one(r"FINANCIER AU \d+ (\w+ 20\d\d)", t)), nav=opt(r"VL part I ([\d ]+,\d+)", t),
                aum_m=opt(r"Actif net global ([\d ]+,\d+)", t), aum_ccy="EUR", delta=opt(r"Delta \* ([\d,]+)%", t),
                duration=opt(r"Sensibilité taux \* ([\d,]+)", t))


def bantleon(t):
    o = ["r1m", "r3m", "r1y", "r3y", "r5y"]  # 3 and 5 years already annualised
    k, y = "Rolling returns", t[t.index("Overview of returns - Annual"):]
    p = perf(row(t, k, "Net portfolio", 5), row(t, k, "Benchmark", 5), o)
    p.update(ytd=pcts(one(r"Net portfolio ([^\n]*)", y))[-1], b_ytd=pcts(one(r"Benchmark ([^\n]*)", y))[-1])
    two = lambda label: [f(x) for x in re.search(label + r" ([-\d.]+)%? ([-\d.]+)", t).groups()]
    de, du = two(r"\bDelta"), two("Ø Duration")
    return dict(p, date=month_end(one(r"Factsheet \d+ (\w+ 20\d\d)", t)), nav=opt(r"Net asset value ([\d.]+)", t),
                aum_m=opt(r"Fund volume ([\d.]+) m USD", t), aum_ccy="USD", delta=de[0], b_delta=de[1],
                duration=du[0], b_duration=du[1])


def ubam(t):
    # only 12-month periods, most recent first: compounded into 3 and 5 years
    a = pcts(one(r"UBAM - GLOBAL CONVERTIBLE BOND ((?:[-\d,]+ % *){5})", t))
    b = pcts(one(r"RI - H - EUR ((?:[-\d,]+ % *){5})", t))

    def comp(v, n):
        x = 1
        for r in v[:n]:
            x *= 1 + r / 100
        return round((x ** (1 / n) - 1) * 100, 2)
    return dict(r1y=a[0], b_r1y=b[0], r3y=comp(a, 3), b_r3y=comp(b, 3), r5y=comp(a, 5), b_r5y=comp(b, 5),
                date=month_end(one(r"Factsheet \| \d+\. (\w+ 20\d\d)", t)), nav=opt(r"\(NIW\) ([\d.,]+)", t),
                aum_m=opt(r"Fondsvermögen EUR ([\d,]+)", t), aum_ccy="EUR", delta=opt(r"Aktiensensitivität ([\d,]+)", t),
                duration=opt(r"\n *Duration ([\d,]+)", t))


def ubs(t):
    # 2022 to 2025, YTD, latest month, 5 years cumulative, 5 years annualised
    a, b = pcts(one(r"Fonds \((?:EUR|USD)\) ([-\d][^\n]*)", t)), pcts(one(r"\n *Benchmark ([-\d][^\n]*)", t))
    ccy, aum = re.search(r"Gesamtfondsvermögen \((\w+) in Mio\.\) ([\d ]+\.\d+)", t).groups()
    return dict(perf(a[4:], b[4:], ["ytd", "r1m", None, "r5y5"]), r5y=a[7], b_r5y=b[7],
                date=month_end(one(r"Ende (\w+ 20\d\d)", t)), nav=opt(r"Inventarwert \([^)]*\) ([\d ]+\.\d+)", t),
                aum_m=f(aum), aum_ccy=ccy, delta=opt(r"\(Delta in %\) ([\d.]+)", t),
                duration=opt(r"ektive Duration ([\d.]+)", t), **{"yield": opt(r"Yield-to-worst ([-\d.]+)%", t)})


def schroder(label):
    """German factsheet copy. Its only date is the header of the 12-month table ('Nov. 25 - Nov. 26')."""
    def parse(t):
        order = ["r1m", "r3m", "ytd", "r1y", "r3y", "r5y"]
        head = t[t.index("Ziel-Referenzindex"):t.index("Kalenderjahr")]
        abbr = re.findall(r"\b(Jan|Feb|Mär|Mrz|Apr|Mai|Jun|Jul|Aug|Sep|Okt|Nov|Dez)", head)
        if len(set(abbr)) != 1:
            raise ValueError(f"month of the document unclear: {sorted(set(abbr))}")
        mo = {"Jan": 1, "Feb": 2, "Mär": 3, "Mrz": 3, "Apr": 4, "Mai": 5, "Jun": 6, "Jul": 7, "Aug": 8, "Sep": 9,
              "Okt": 10, "Nov": 11, "Dez": 12}[abbr[0]]
        years = [m for m in re.findall(r"\b(\d\d) (\d\d) (\d\d)\s*$", head, re.M) if int(m[2]) == int(m[1]) + 1 == int(m[0]) + 2]
        y = 2000 + int(years[-1][2])
        one_year = row(t, "Lfd. Jahr", label, 6)[3]
        if not any(v[-1:] == [one_year] and len(v) == 10 for v in map(pcts, head.split("\n"))):
            raise ValueError("the last 12-month period doesn't match the 1-year return")
        de = lambda x: float(x.replace(".", "").replace(",", "."))
        return dict(perf(row(t, "Lfd. Jahr", label, 6), row(t, "Lfd. Jahr", "Ziel-Referenzindex", 6), order, cumulative=True),
                    date=(dt.date(y + mo // 12, mo % 12 + 1, 1) - dt.timedelta(days=1)).isoformat(),
                    nav=de(one(r"Nettoinventarwert pro (?:EUR|USD) ([\d.,]+)", t)),
                    aum_m=de(one(r"Fondsvolumen \(in USD ([\d.,]+)", t)), aum_ccy="USD")
    return parse


def lombard_odier(t):
    v = {}
    for label, p in (("YTD", "ytd"), ("1 month", "r1m"), ("3 months", "r3m"), ("1 year", "r1y"), ("3 years", "r3y"), ("5 years", "r5y")):
        m = re.search(rf"\n *{label} (-?[\d.]+)% (-?[\d.]+)% (?:- -|(-?[\d.]+)% (-?[\d.]+)%)", t)  # cumulative, then annualised
        v[p], v["b_" + p] = (float(x) for x in (m.group(3, 4) if p in ("r3y", "r5y") else m.group(1, 2)))
    return dict(v, date=month_end(one(r"Convertibles (\d+ \w+ 20\d\d)", t)), nav=opt(r"\n *NAV (?:EUR|USD) ([\d.]+)", t),
                delta=opt(r"\n *Delta ([\d.]+)%", t), premium=opt(r"\n *Prime ([\d.]+)%", t),
                **{"yield": opt(r"Yield to maturity (-?[\d.]+)%", t)})


def alken(t):
    n = r" (-?[\d.]+)%"
    a = t[t.index("Annualised (p.a.)"):]  # 3Y and 5Y are printed twice: cumulative, then annualised
    return dict(r1m=f(one(r"\n *MTD" + n, t)), ytd=f(one(r"\n *YTD" + n, t)), r1y=f(one(r"\n *1Y" + n, a)), r3y=opt(r"\n *3Y" + n, a), r5y=opt(r"\n *5Y" + n, a),
                date=month_end(one(r"Factsheet as at \d+ (\w+ 20\d\d)", t)), nav=opt(r"NAV\s[^$€]*[$€] ?([\d.]+)", t),
                aum_m=f(one(r"FUND AUM\s+\$([\d.]+)m", t)), aum_ccy="USD", delta=opt(r"\n *Equity Sensi\S+" + n, t),
                premium=opt("Conversion Premium" + n, t), duration=opt(r"Dura\S+ \(yrs\) ([\d.]+)", t), **{"yield": opt("Yield to Maturity" + n, t)})


def calamos_ucits(t):
    v = {}
    for label, p in (("1 Year", "r1y"), ("3 Year", "r3y"), ("5 Year", "r5y"), ("YTD 20\\d\\d", "ytd")):
        v[p], v["b_" + p] = (f(x) for x in re.search(label + r" ([-\d.]+) ([-\d.]+)", t).groups())
    return dict(v, date=date_dmy(re.sub(r"/(\d\d)$", r"/20\1", one(r"As of (\d\d/\d\d/\d\d)\b", t))))


def us_date(s):
    m, d, y = s.split("/")
    return f"{int(y) % 100 + 2000}-{int(m):02d}-{int(d):02d}"


def calamos_us(t):
    """Fund page: quarter-end table (with YTD) then month-end table; the latter is the more recent."""
    q, mth = re.search(r"Annualized Total Returns As of (\S+) As of (\S+)", t).groups()
    blocks = re.findall(r"1 Year ([-\d.]+) ([-\d.]+).*?3 Year ([-\d.]+) ([-\d.]+).*?5 Year ([-\d.]+) ([-\d.]+)", t, re.S)
    y = [f(x) for x in re.search(r"YTD 20\d\d ([-\d.]+) ([-\d.]+)", t).groups()]
    out = []
    for d, b in ((q, blocks[0]), (mth, blocks[1])):
        b = [f(x) for x in b]
        out.append(dict(perf(b[0::2], b[1::2], ["r1y", "r3y", "r5y"]), date=us_date(d)))
    out[0].update(ytd=y[0], b_ytd=y[1])
    return out


def ssga(names):
    def parse(t):
        s = t[t.index(names["start"]):]
        d = re.search(names["fund"] + r" (?:\w+ )?(\d+ \w+|\w+ \d+) 20\d\d", s).group(1)
        num = r"((?:[-+]?\d+[.,]\d+% ?){7,8})"
        a = pcts(one(names["fund"] + r" (?:\d+ \w+|\w+ \d+) 20\d\d " + num, s))
        b = pcts(one(names["bench"] + r" (?:\d+ \w+|\w+ \d+) 20\d\d " + num, s))
        y = one(names["fund"] + r" (?:\d+ \w+|\w+ \d+) (20\d\d)", s)
        mon = re.search(r"[A-Za-z]{3}", d).group(0).lower()
        mo = 1 + ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"].index(
            {"mär": "mar", "mai": "may", "okt": "oct", "dez": "dec"}.get(mon, mon))
        return dict(perf(a, b, names["order"]), date=f"{y}-{mo:02d}-{int(re.search(r'[0-9]+', d).group(0)):02d}")
    return parse


def ishares(t):
    """Fund download (XML workbook): monthly total returns on NAV, compounded into each period; last 12 month-ends."""
    def sheet(name):
        x = one(rf'<ss:Worksheet ss:Name="{name}">(.*?)</ss:Worksheet>', t)
        for r in re.findall(r"<ss:Row.*?</ss:Row>", x, re.S):
            yield [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<ss:Data[^>]*>(.*?)</ss:Data>", r, re.S)]

    def day(x):
        try:
            return dt.datetime.strptime(x, "%b %d, %Y").date()
        except ValueError:
            return None
    ret = [(day(r[0]), float(r[1])) for r in sheet("Performance") if len(r) == 2 and day(r[0]) and r[1] != "--"]
    months = [d.year * 12 + d.month for d, _ in ret]
    if months != list(range(months[0], months[0] + len(months))):
        raise ValueError("a month is missing in the monthly returns")
    navs = sorted((day(r[0]), f(r[1]), f(r[3])) for r in sheet("Historical") if len(r) == 4 and day(r[0]) and "--" not in (r[1], r[3]))
    out = []
    for i in range(len(ret) - 12, len(ret)):
        def comp(n):
            if i + 1 < n:
                return None
            x = 1
            for _, r in ret[i + 1 - n:i + 1]:
                x *= 1 + r / 100
            return round((x ** (12 / n if n > 12 else 1) - 1) * 100, 2)
        d = ret[i][0]
        _, nav, shares = [x for x in navs if x[0] <= d][-1]
        out.append(dict(date=d.isoformat(), r1m=comp(1), r3m=comp(3), ytd=comp(d.month), r1y=comp(12), r3y=comp(36), r5y=comp(60),
                        nav=round(nav, 2), aum_m=round(nav * shares / 1e6, 1), aum_ccy="USD"))
    return out


def ishares_page(t):
    """Fund page: quarter-end figures, the only ones with the index."""
    d = dt.datetime.strptime(one(r"Average Annual Cumulative Calendar Year As of Dates (\w+ \d+, \d+)", t), "%b %d, %Y").date()
    n = r"((?:-?[\d.]+ ){%d})"
    annual = re.search(r"1y 3y 5y 10y Incept\. " + n % 5 + n % 5 + n % 5, t[t.index("Total Return (%) Market Price (%) Benchmark (%)"):])
    cumul = re.search(r"YTD 1m 3m 6m 1y 3y 5y 10y Incept\. " + n % 9 + n % 9, t[t.index("Total Return (%) Benchmark (%) Market Price (%)"):])
    a, b = pcts(annual.group(1)), pcts(annual.group(3))
    c, e = pcts(cumul.group(1)), pcts(cumul.group(2))
    return dict(perf(c, e, ["ytd", "r1m", "r3m"]), date=d.isoformat(), **perf(a, b, ["r1y", "r3y", "r5y"]))


def bg(share):
    """Newsletter: table of monthly returns since inception, compounded into each period; last 12 month-ends."""
    def parse(t):
        table = one(rf"\n *{share} Share Class\s*\n(.*?)(?:Share Class|Page \d)", t)
        years = {int(y): pcts(v) for y, v in re.findall(r"^ *(20\d\d) ([^\n]+)", table, re.M)}
        end = dt.date.fromisoformat(month_end(one(r"\n *([A-Z]+ 20\d\d)\s*\n", t)))
        ret, first = [], min(years)
        for y in range(first, end.year + 1):
            *months, ytd, itd = years[y]  # the first year starts late, the last one ends early
            n = end.month if y == end.year else 12
            if len(months) > n or (y > first and len(months) != n):
                raise ValueError(f"{y}: {len(months)} months, expected {n}")
            x = 1
            for r in months:
                x *= 1 + r / 100
            if abs((x - 1) * 100 - ytd) > 0.1:
                raise ValueError(f"{y}: months compound to {(x - 1) * 100:.2f}, printed {ytd}")
            ret += [(y * 12 + n - len(months) + i, r) for i, r in enumerate(months)]
        nav = f(dict(zip(re.findall(r"Performance \(([\w-]+)\)", t), re.findall(r"NAV per Share \D{1,3}([\d,]+\.\d+)", t)))[share].replace(",", ""))
        if abs(nav / 10 - 100 - itd) > 0.02:  # shares were launched at 1,000
            raise ValueError(f"NAV {nav} doesn't match the return since inception, {itd}%")
        out = []
        for i in range(max(0, len(ret) - 12), len(ret)):
            def comp(n):
                if i + 1 < n:
                    return None
                x = 1
                for _, r in ret[i + 1 - n:i + 1]:
                    x *= 1 + r / 100
                return round((x ** (12 / n if n > 12 else 1) - 1) * 100, 2)
            y, m = divmod(ret[i][0], 12)
            d = dt.date(y + (m + 1) // 12, (m + 1) % 12 + 1, 1) - dt.timedelta(days=1)
            out.append(dict(date=d.isoformat(), r1m=comp(1), r3m=comp(3), ytd=comp(m + 1), r1y=comp(12), r3y=comp(36), r5y=comp(60)))
        out[-1].update(ytd=years[end.year][-2], nav=nav, aum_m=f(one(r"Fund Assets € ([\d.]+)M", t)), aum_ccy="EUR",
                       delta=opt(r"\n *Delta ([\d.]+)%", t), **{"yield": opt(r"Yield to maturity ([-\d.]+)%", t)})
        return out
    return parse


def mirabaud(t):
    """Factsheet: monthly returns of the fund and of its index, compounded into each period; last 12 month-ends."""
    s, end = t[t.index("Monthly & yearly performances"):], dt.date.fromisoformat(month_end(one(r"\n *\d+ (\w+ 20\d\d)", t)))
    fund, bench = {}, {}
    for y, a, b in re.findall(r"^ *Fund (20\d\d) ([^\n]+)\n *Benchmark ([^\n]+)", s, re.M):
        y, n = int(y), end.month if int(y) == end.year else 12
        for ret, line in ((fund, a), (bench, b)):
            *months, year = [f(v) for v in line.split()]
            if len(months) > n or (y == end.year and len(months) != n):
                raise ValueError(f"{y}: {len(months)} months, expected {n}")
            x = 1
            for i, r in enumerate(months):  # the first year may start late
                ret[y * 12 + n - len(months) + i] = r
                x *= 1 + r / 100
            if abs((x - 1) * 100 - year) > (0.1 if ret is fund else 0.2):  # the mid cap index is 0.12 off in 2022
                raise ValueError(f"{y}: months compound to {(x - 1) * 100:.2f}, printed {year}")

    def comp(ret, i, n):
        x = 1
        for k in range(i + 1 - n, i + 1):
            if k not in ret:
                return None
            x *= 1 + ret[k] / 100
        return round((x ** (12 / n if n > 12 else 1) - 1) * 100, 2)
    out, last = [], end.year * 12 + end.month - 1
    for i in range(last - 11, last + 1):
        if i in fund:
            y, m = divmod(i, 12)
            d = dt.date(y + (m + 1) // 12, (m + 1) % 12 + 1, 1) - dt.timedelta(days=1)
            out.append(dict({p + k: comp(ret, i, n) for p, ret in (("", fund), ("b_", bench))
                             for k, n in (("r1m", 1), ("r3m", 3), ("ytd", m + 1), ("r1y", 12), ("r3y", 36), ("r5y", 60))}, date=d.isoformat()))
    two = lambda label: [f(v) for v in re.search(r"\n *" + label + r" (-?[\d.]+) (-?[\d.]+)", t).groups()]
    for label, k in (("Last month return \\(%\\)", "r1m"), ("Last 3 months return \\(%\\)", "r3m"), ("YTD return \\(%\\)", "ytd")):
        printed = [f(v) for v in re.search(label + r" (-?[\d.]+) (-?[\d.]+)", t).groups()]
        if any(abs(a - b) > 0.05 for a, b in zip(printed, (out[-1][k], out[-1]["b_" + k]))):
            raise ValueError(f"{k}: computed {out[-1][k]}, printed {printed}")
        out[-1].update({k: printed[0], "b_" + k: printed[1]})
    de, du = two("Delta"), two("Effective duration")
    size = re.search(r"Fund size \(in share class ccy\) ([\d.,']+) million (\w+)", t)
    out[-1].update(nav=opt(r"\bNAV ([\d.]+)", t), aum_m=f(size[1].replace("'", "").replace(",", "")), aum_ccy=size[2], delta=de[0], b_delta=de[1],
                   duration=du[0], b_duration=du[1], premium=opt(r"Conversion premium ([\d.]+)", t), **{"yield": opt(r"Yield to maturity \(%\) (-?[\d.]+)", t)})
    return out


def fcvt(t):
    s = t[t.index("Month End Performance"):]
    o = ["r3m", "ytd", "r1y", "r3y", "r5y"]
    return dict(perf(pcts(one(r"Net Asset Value \(NAV\) ([^A-Z]*)", s)),
                     pcts(one(r"ICE BofA US Convertible Index ([^A-Z]*)", s)), o),
                date=us_date(one(r"as of (\d+/\d+/20\d\d)", s)))


def lord_abbett(t):
    d = json.loads(t)
    r, c = d["performance"]["returnsWithoutSalesCharge"], d["overview"]["fundFacts"]
    return dict(ytd=r["ytd"], r1y=r["oneYear"], r3y=r["threeYear"], r5y=r["fiveYear"],
                date=us_date(d["performance"]["asOfDate"]), aum_m=round(float(c["totalNetAssets"]) / 1e6, 2), aum_ccy="USD")


def us_table(label, bench, order, date, aum=None, start=""):
    """U.S. fact sheets: returns over one year or more are annualised."""
    def parse(t):
        return dict(perf(row(t, start, label, len(order)), row(t, start, bench, len(order)), order),
                    date=us_date(one(date, t)) if "/" in one(date, t)
                    else dt.datetime.strptime(one(date, t), "%B %d, %Y").date().isoformat(),
                    **({"aum_m": float(one(aum[0], t).replace(",", "")) * aum[1], "aum_ccy": "USD"} if aum else {}))
    return parse


def franklin(label):
    def parse(t):
        a = "Without Sales Charges"
        c = "Cumulative Total Returns"
        p = perf(row(t, a, label, 4), row(t, a, "Benchmark", 4), ["r1y", "r3y", "r5y"])
        p.update(perf(row(t, c, label, 4), row(t, c, "Benchmark", 4), ["r3m", "ytd"]))
        m = re.search(r"Total Net Assets \$([\d.]+) (Billion|Million)", t)
        return dict(p, date=dt.datetime.strptime(one(r"as of (\w+ \d+, 20\d\d)", re.sub(r"\s+", " ", t)), "%B %d, %Y")
                    .date().isoformat(), aum_m=f(m.group(1)) * (1000 if m.group(2) == "Billion" else 1), aum_ccy="USD")
    return parse


# ------------------------------------------------------------- sources

ICE = "ICE BofA US Convertible"
SRC = {}


def add(id, fund, region, share, ccy, hedge, bench, kind, parse, url, isin=None, **kw):
    SRC[id] = dict(fund=fund, region=region, share=share, ccy=ccy, hedge=hedge, bench=bench, kind=kind,
                   parse=parse, url=url, isin=isin, **kw)


MIRROR = "https://assets.finanzfluss.de/hippoverse/documents/{}-factsheet.pdf"
LAZ = "https://www.lazardassetmanagement.com/uk/en_gb/investment-solutions/how-to-invest/16/1241"
FOCUS = "FTSE Global Focus Convertible"
add("lazard_heur", "Lazard Convertible Global", "Global", "PC H-EUR", "EUR", "hedged", FOCUS + " Hedged EUR", "pdf", lazard, LAZ, "FR0013185535")
add("lazard_husd", "Lazard Convertible Global", "Global", "PC H-USD", "USD", "hedged", FOCUS + " Hedged USD", "pdf", lazard, LAZ, "FR0013429446")
add("lfde_eur", "LFDE World Convertibles SRI (ex LBPAM)", "Global", "I", "EUR", "hedged", FOCUS + " Hedged EUR", "pdf", lfde,
    "https://www.lbpam.com/publication/FundDoc/RGG/FR0014004IU7/French", "FR0014004IU7")
LO = "https://myfunds.lombardodier.com/FirmGateway/api/v1/documents/LL/LL_{}_CH_EN.PDF"
LO_BENCH = "FTSE Global Focus (LO-linked) Hedged "
LO_PAGE = "https://am.lombardodier.com/professional/investment-funds/fund/1003/{}.html"
add("lo_eur", "Lombard Odier Convertible Bond", "Global", "M A", "EUR", "base", LO_BENCH + "EUR", "pdf", lombard_odier, LO.format(10030), "LU0866416075", page=LO_PAGE.format(10030), note="Index as printed by Lombard Odier: over 3 and 5 years it differs from the same index in the Lazard and Schroder documents.")
add("lo_usd", "Lombard Odier Convertible Bond", "Global", "M A USD", "USD", "hedged", LO_BENCH + "USD", "pdf", lombard_odier, LO.format(13340), "LU0988721758", page=LO_PAGE.format(13340), note="Index as printed by Lombard Odier: over 3 and 5 years it differs from the same index in the Lazard and Schroder documents.")
MIR = "https://www.mirabaud-am.com/uploads/tx_mirabaudmam/funds/marketing/Monthly-Factsheet/MF_EN_Mirabaud---{}.pdf"
MIR_PAGE = "https://www.mirabaud-am.com/en/funds/share-class/mirabaud-{}"
MIDCAP = "FTSE All Cap Focus Mid Cap Hedged "
MIR_NOTE = "1Y, 3Y and 5Y (and past months) compounded from the monthly returns in the factsheet."
for _id, _fund, _share, _ccy, _hedge, _isin, _file, _page, _bench in (
        ("mirabaud_eur", "Mirabaud Convertibles Global", "IH", "EUR", "hedged", "LU0963989560", "Convertibles-Global-IH-cap--EUR", "sustainable-convertibles-global-ih-cap-eur", FOCUS + " Hedged EUR"),
        ("mirabaud_usd", "Mirabaud Convertibles Global", "I", "USD", "base", "LU0963989487", "Convertibles-Global-I-cap--USD", "sustainable-convertibles-global-i-cap-usd", FOCUS + " Hedged USD"),
        ("mirabaud_disc_eur", "Mirabaud Discovery Convertibles", "IH", "EUR", "hedged", "LU2387355642", "Discovery-Convertibles-Global-IH-cap-EUR", "discovery-convertibles-global-ih-cap-eur", MIDCAP + "EUR"),
        ("mirabaud_disc_usd", "Mirabaud Discovery Convertibles", "I", "USD", "base", "LU2387355568", "Discovery-Convertibles-Global-I-cap-USD", "discovery-convertibles-global-i-cap-usd", MIDCAP + "USD")):
    add(_id, _fund, "Global", _share, _ccy, _hedge, _bench, "pdf", mirabaud, MIR.format(_file), _isin, page=MIR_PAGE.format(_page), note=MIR_NOTE)
ALKEN = "https://www.affm.lu/Factsheets/Factsheet_AFGC_{}_EN.pdf"
add("alken_seuh", "Alken Global Convertible", "Global", "SEUh", "EUR", "hedged", "none in the document", "pdf", alken, ALKEN.format("SEUH"), "LU1864133423")
add("alken_eu1h", "Alken Global Convertible", "Global", "EU1h", "EUR", "hedged", "none in the document", "pdf", alken, ALKEN.format("EU1H"), "LU1864133696")
add("alken_sus", "Alken Global Convertible", "Global", "SUS", "USD", "base", "none in the document", "pdf", alken, ALKEN.format("SUS"), "LU1864133001")
for _id, _share, _ccy, _isin, _note in (
        ("bg_peur", "P-EUR", "EUR", "LU1209144648", ""), ("bg_ieur", "I-EUR", "EUR", "LU1209143830", ""),
        ("bg_iusd", "I-USD", "USD", "LU1209144564", " The letter only names the EUR-hedged index; this share is compared with the USD-hedged version.")):
    add(_id, "Boussard & Gavaudan Convertible", "Global", _share, _ccy, "hedged", FOCUS + f" Hedged {_ccy}", "pdf", bg(_share), "", _isin,
        doc="bg", page="https://www.boussard-gavaudan.com",
        note="Compounded from the monthly returns in the letter; index figures from another manager's document." + _note)
CAL = "https://www.calamosglobal.com/ucits/global-convertible-fund-i-{}-acc/"
add("calamos_ucits_eur", "Calamos Global Convertible UCITS", "Global", "I EUR Acc", "EUR", "hedged", "FTSE Global Convertible (USD)",
    "html", calamos_ucits, CAL.format("eur"), note="The index is in USD while the share is hedged to EUR: the gap includes the hedging cost.")
add("calamos_ucits_usd", "Calamos Global Convertible UCITS", "Global", "I USD Acc", "USD", "base", "FTSE Global Convertible (USD)",
    "html", calamos_ucits, CAL.format("usd"))
SCH = FOCUS + " Hedged USD"
add("schroder_eur", "Schroder ISF Global Convertible Bond", "Global", "C EUR hedged", "EUR", "hedged", SCH, "pdf", schroder("EUR abgesichert"), MIRROR.format("LU0352097942"), "LU0352097942",
    mirror=True, note="The index is in USD while the share is hedged to EUR: the gap includes the hedging cost.")
add("schroder_usd", "Schroder ISF Global Convertible Bond", "Global", "C", "USD", "base", SCH, "pdf", schroder("Anteilsklasse (netto)"), MIRROR.format("LU0351442933"), "LU0351442933", mirror=True)
add("ubs_eur", "UBS Convert Global", "Global", "F-acc", "EUR", "hedged", "FTSE Global Convertible Vanilla Hedged EUR", "pdf", ubs, MIRROR.format("LU0949706013"), "LU0949706013", mirror=True)
add("ubs_usd", "UBS Convert Global", "Global", "F-acc USD hedged", "USD", "hedged", "FTSE Global Convertible Vanilla Hedged USD", "pdf", ubs, MIRROR.format("LU1255922012"), "LU1255922012", mirror=True)
add("ubam_eur", "UBAM Global Convertible Bond", "Global", "UC", "EUR", "hedged", "FTSE Global Hedged Convertible EUR", "pdf", ubam, MIRROR.format("LU0940718447"), "LU0940718447", mirror=True)
BAN = "https://www.bantleon.com/fileadmin/Redaktion/Reports/{0}/DE/en/Factsheet_Monthly/{{YYYYMMDD}}_{0}_{1}_Factsheet_Monthly_DE_en.pdf"
BAN_PAGE = "https://www.bantleon.com/en/retailfunds/institutional-investors/detailsite/"
for _id, _fund, _share, _ccy, _isin, _code, _bench in (
        ("bantleon_eur", "Bantleon Global Convertibles IG", "IMT", "EUR", "LU0324197390", "BGCIGIMTHEUR", "FTSE Global Investment Grade Convertible (hedged)"),
        ("bantleon_usd", "Bantleon Global Convertibles IG", "IMT USD", "USD", "LU0324196665", "BGCIGIMT", "FTSE Global Investment Grade Convertible (hedged)"),
        ("bantleon_gc_eur", "Bantleon Global Convertibles", "IMT", "EUR", "LU2320773794", "BGCIMTHEUR", "FTSE Global Convertible (hedged)"),
        ("bantleon_gc_usd", "Bantleon Global Convertibles", "IXT", "USD", "LU2279743467", "BGCIXTHUSD", "FTSE Global Convertible (hedged)")):
    add(_id, _fund, "Global", _share, _ccy, "hedged", _bench, "pdf", bantleon, BAN.format(_isin, _code), _isin, page=BAN_PAGE + _isin)
add("zprc", "SPDR FTSE Global Convertible (ETF)", "Global", "ZPRC", "USD", "unhedged", "FTSE Qualified Global Convertible", "html",
    ssga(dict(start="Annualisiert Kumuliert", fund=r"Fonds nach Kosten \(netto\)", bench="Index FTSE Qualified Global Convertible Index",
              order=["r1m", "r3m", "ytd", "r1y", "r3y", "r5y"])),
    "https://www.ssga.com/at/de/individual/etfs/state-street-spdr-ftse-global-convertible-bond-ucits-etf-dist-zprc-gy", "IE00BNH72088")

EF = "FTSE Europe Focus Hedged EUR"
add("ecofi", "Ecofi Convertibles Europe", "Europe", "C", "EUR", "base", "Bloomberg EMEA Convertible Eurozone Select", "pdf", ecofi, "https://www.ecofi.fr/telecharger/FR0010191908/reporting", check="ECOFI CONVERTIBLES EUROPE - C")
add("groupama", "Groupama Europe Convertible", "Europe", "NC", "EUR", "base", "FTSE Europe Convertible", "pdf", groupama, "https://documentation.groupama-am.fr/eng/reportings/ENGLU0571100824.pdf", "LU0571100824")
add("cmam", "CM-AM Convertibles Europe", "Europe", "IC", "EUR", "base", "FTSE Europe Convertible", "pdf", cmam, "https://doc.la-francaise.com/documents/lt/FR0013384617/reporting-fonds/fr/", "FR0013384617")
add("ofi", "Ofi Invest European Convertible", "Europe", "IC", "EUR", "base", EF, "pdf", ofi, "https://funds.ofi-invest.com/FR0000011074?pays=FRANCE&profil=INSTITUTIONNEL", "FR0000011074")
add("amundi", "Amundi European Convertible", "Europe", "A", "EUR", "base", EF, "pdf", amundi, "https://funds.amundi.com/dl/doc/monthly-factsheet/LU0568615057/FRA/FRA/RETAIL/AMUNDI", "LU0568615057")
add("dnca", "DNCA Invest Convertibles", "Europe", "I", "EUR", "base", EF, "pdf", dnca, "https://www.im.natixis.com/content/dam/natixis/products/international/fund-documents/intl/en/FACSHT-EN-00-LU0401808935-IN-DNCA%20INVEST%20CONVERTIBLES-{DDMMYYYY}.pdf", "LU0401808935")
add("schelcher_eur", "Schelcher Convertible", "Europe", "P", "EUR", "base", "FTSE Europe Hedged EUR", "pdf", schelcher, "https://www.arkea-am.com/docs/web/fr/rg_FR0010771055.pdf", "FR0010771055")
add("schelcher_usd", "Schelcher Convertible", "Europe", "U", "USD", "hedged", "FTSE Europe Hedged EUR", "pdf", schelcher, "https://www.arkea-am.com/docs/web/fr/rg_FR0013279593.pdf", "FR0013279593", check="Classe U",
    note="The index is hedged to EUR while the share is hedged to USD: the gap includes the hedging gain.")

add("icvt", "iShares Convertible Bond (ETF)", "US", "ICVT", "USD", "base", "Bloomberg US Convertible Cash Pay Bond > $250MM", "xls", ishares,
    "https://www.blackrock.com/varnish-api/blk-one01-product-data/product-data/api/v1/get-fund-document?appType=PRODUCT_PAGE"
    "&appSubType=ISHARES&targetSite=us-ishares&locale=en_US&portfolioId=272819&component=fundDownload&userType=individual",
    check="iShares Convertible Bond ETF", page="https://www.ishares.com/us/products/272819/ishares-convertible-bond-etf",
    note="Compounded from iShares monthly NAV returns. iShares only publishes the index at quarter-ends.")
add("icvt_index", "iShares Convertible Bond (ETF)", "US", "ICVT", "USD", "base", "", "html", ishares_page,
    "https://www.ishares.com/us/products/272819/ishares-convertible-bond-etf", check="ICVT", into="icvt")  # adds the index to icvt's rows
add("cwb", "SPDR Bloomberg Convertible (ETF)", "US", "CWB", "USD", "base", "Bloomberg US Convertible Liquid Bond", "html",
    ssga(dict(start="Month End Quarter End", fund="Fund Before Tax NAV", bench="Benchmark Bloomberg U.S. Convertible Liquid Bond Index",
              order=["r1m", None, "ytd", "r1y", "r3y", "r5y"])),
    "https://www.ssga.com/us/en/intermediary/etfs/state-street-spdr-bloomberg-convertible-securities-etf-cwb")
add("fcvt", "First Trust SSI Convertible (ETF)", "US", "FCVT", "USD", "base", ICE, "html", fcvt, "https://www.ftportfolios.com/Retail/Etf/EtfSummary.aspx?Ticker=FCVT")
add("calamos_cv", "Calamos Convertible", "US", "I (CICVX)", "USD", "base", "ICE BofA All US Convertibles", "html", calamos_us, "https://www.calamos.com/funds/mutual/convertible-cicvx/")
add("calamos_gc", "Calamos Global Convertible", "Global", "I (CXGCX)", "USD", "base", "FTSE Global Convertible (USD)", "html", calamos_us, "https://www.calamos.com/funds/mutual/global-convertible-cxgcx/")
add("lord_abbett", "Lord Abbett Convertible", "US", "I (LCFYX)", "USD", "base", ICE, "json", lord_abbett, "")
add("franklin", "Franklin Convertible Securities", "US", "Adv (FCSZX)", "USD", "base", "ICE BofA Convertibles TR Alternatives", "pdf", franklin("Advisor Class"), "https://www.franklintempleton.com/forms-literature/download/637-FF")
add("putnam", "Putnam Convertible Securities", "US", "Y (PCGYX)", "USD", "base", ICE, "pdf", franklin("Class Y"), "https://www.franklintempleton.com/forms-literature/download/38903-FFYA")
O = ["r3m", "ytd", "r1y", "r3y", "r5y"]
add("harbor", "Harbor Ares Systematic Convertible", "US", "Inst (HACSX)", "USD", "base", ICE, "pdf",
    us_table("Institutional HACSX 411512734", "ICE BofA US Convertible Index", O, r"As of (\d+/\d+/20\d\d)", start="Fund Share Class Ticker", aum=(r"\$([\d.]+)M\s+Net Assets", 1)),
    "https://www.harborcapital.com/static/d9ed493669011ac33dac0235ed9fb757/Ares_Systematic_Convertible_Securities_Fund_Fact_Sheet.pdf")
add("nylim", "NYLIM MacKay Convertible", "US", "I (MCNVX)", "USD", "base", ICE, "pdf",
    us_table("Class I (no load)", "ICE BofA U.S. Convertible Index", O, r"(?:as of|As of) (\w+ \d+, 20\d\d|0?9/30/\d+)", start="Average Annual Total Returns", aum=(r"Total Net Assets \(all classes\) \$([\d.]+) B", 1000)),
    "https://www.nylim.com/assets/documents/fact-sheets/nylim-mackay-convertible-fund-fs.pdf")
add("virtus", "Virtus Convertible", "US", "Inst (ANNPX)", "USD", "base", ICE, "pdf",
    us_table("Class INST", "Index", O, r"RETURNS \(%\) as of (\d+/\d+/20\d\d)", start="AVERAGE ANNUAL TOTAL RETURNS", aum=(r"AUM \(\$ millions\) ([\d,]+\.\d)", 1)),
    "https://www.virtus.com/assets/files/62n/virtus_virtus_convertible_fund_factsheet_1443.pdf")
add("columbia", "Columbia Convertible Securities", "US", "Inst (NCIAX)", "USD", "base", ICE, "pdf",
    us_table("Institutional Class", "ICE BofA US Convertible Index", ["r3m", "r1y", "r3y", "r5y"], r"returns \(%\) as of (\w+ \d+, 20\d\d)", start="Average annual total returns"),
    "")

PENDING = [  # tracked, but no usable month-end figures yet
    dict(fund="SPDR FTSE Global Convertible USD Hedged (ETF)", region="Global", shares="GCVU IE000W566ZX2",
         why="Launched in June 2026: State Street shows no performance during the first year."),
    dict(fund="Advent Convertible (ETF)", region="US", shares="ACVT", why="Holdings are tracked daily; no performance figures in the fund page's text."),
    dict(fund="Calamos Convertible Equity Alternative (ETF)", region="US", shares="CVRT", why="Holdings are tracked daily; no performance figures in the fund page's text."),
    dict(fund="Generali Euro Convertibles", region="Europe", shares="FR0010034892", why="Monthly document behind a protected interface."),
    dict(fund="Médi-Convertibles", region="Europe", shares="FR0000297939", why="No monthly letter: to be computed from saved NAVs."),
    dict(fund="Fidelity Convertible Securities", region="US", shares="FCVSX", why="The site refuses automated downloads."),
]


# ------------------------------------------------------------- documents

def pdf_text(path):
    out = subprocess.run(["gs", "-q", "-dSAFER", "-dNOPAUSE", "-dBATCH", "-sDEVICE=txtwrite", "-sOutputFile=-", str(path)],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=180, check=True).stdout
    t = out.decode("utf-8", errors="replace").replace("\xad", "")
    return "\n".join(re.sub(r"[ \t\u200b]+", " ", x) for x in t.split("\n") if x.strip())


def page_text(data):
    s = re.sub(r"(?s)<(script|style).*?</\1>", " ", data.decode("utf-8", errors="replace"))
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s)).replace("\ufeff", ""))


def document_text(id, path):
    S, data = SRC[id], Path(path).read_bytes()
    if S["kind"] == "pdf":
        if not data.startswith(b"%PDF"):
            raise ValueError("not a PDF")
        t = pdf_text(path)
    else:
        t = data.decode("utf-8", errors="replace") if S["kind"] in ("json", "xls") else page_text(data)
    return t


def extract(id, path):
    """Rows (one per date) read from a document; refuses one that isn't the expected share."""
    S, t = SRC[id], document_text(id, path)
    for must in (S["isin"], S.get("check")):
        if must and must not in t:
            raise ValueError(f"{must} not found in the document: wrong share or layout changed")
    rows = S["parse"](t)
    rows = rows if isinstance(rows, list) else [rows]
    for r in rows:
        if not "2020" < r["date"][:4] < "2100" or r["date"] > dt.date.today().isoformat():
            raise ValueError(f"unexpected date {r['date']}")
        for k in PERIODS + ["b_" + p for p in PERIODS]:
            if r.get(k) is not None and abs(r[k]) > 100:
                raise ValueError(f"unexpected {k}: {r[k]}")
        if not any(r.get(p) is not None for p in PERIODS):
            raise ValueError("no performance found")
    return rows


def download(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def last_business_days(n=3):
    """Last weekday of the n latest complete months, most recent first."""
    d, out = dt.date.today().replace(day=1), []
    for _ in range(n):
        d -= dt.timedelta(days=1)
        b = d
        while b.weekday() >= 5:
            b -= dt.timedelta(days=1)
        out.append(b)
        d = d.replace(day=1)
    return out


def get_document(id):
    S = SRC[id]
    url = S["url"]
    if id.startswith("lazard"):  # the page lists the current document of every share
        page = html.unescape(download(url).decode("utf-8", errors="replace")).replace("\\/", "/")
        i = page.index(f"{S['isin']}_Factsheet_English (UK).pdf")
        links = re.findall(r"/content/dam/[^\"' ]+?\.pdf", page[max(0, i - 1500):i + 1500])
        mid = [m.start() for m in re.finditer(r"/content/dam/[^\"' ]+?\.pdf", page[max(0, i - 1500):i + 1500])]
        near = min(range(len(links)), key=lambda k: abs(mid[k] - min(i, 1500)))
        return download("https://www.lazardassetmanagement.com" + links[near])
    if id == "ofi":
        page = download(url).decode("utf-8", errors="replace")
        m = re.search(r'href="([^"]*/document/[0-9a-f]{40,}[^"]*)"(?:(?!</a>).)*?Reporting mensuel', page, re.S)
        if not m:
            raise ValueError("'Reporting mensuel' link not found")
        link = html.unescape(m.group(1))
        return download(link if link.startswith("http") else "https://funds.ofi-invest.com" + link)
    if "{DDMMYYYY}" in url:
        for d in last_business_days():
            try:
                data = download(url.replace("{DDMMYYYY}", d.strftime("%d%m%Y")))
                if data.startswith(b"%PDF"):
                    return data
            except OSError:
                pass
        raise ValueError("no document for the last three months")
    if "{YYYYMMDD}" in url:
        for d in last_business_days():
            end = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
            for day in dict.fromkeys((end, d)):
                try:
                    data = download(url.replace("{YYYYMMDD}", day.strftime("%Y%m%d")))
                    if data.startswith(b"%PDF"):
                        return data
                except OSError:
                    pass
        raise ValueError("no document for the last three months")
    return download(url)


# ------------------------------------------------------------- fund assets

AUM_CSV = HERE / "raw" / "funds_aum.csv"
FX_CSV = HERE / "raw" / "eurusd.csv"
AUM_FIELDS = ["id", "date", "aum_m", "ccy", "flow_m"]
NAVHIST = "https://www.ssga.com/{}library-content/products/fund-data/etfs/{}/navhist-{}.xlsx"
SERIES = {  # assets with their own source; every other fund: the assets printed in its letter
    "icvt": dict(fund="iShares Convertible Bond (ETF)", region="US"),
    "cwb": dict(fund="SPDR Bloomberg Convertible (ETF)", region="US"),
    "fcvt": dict(fund="First Trust SSI Convertible (ETF)", region="US"),
    "acvt": dict(fund="Advent Convertible (ETF)", region="US"),
    "cvrt": dict(fund="Calamos Convertible Equity Alternative (ETF)", region="US"),
    "zprc": dict(fund="SPDR FTSE Global Convertible (ETF)", region="Global", label="ZPRC"),
    "gcvu": dict(fund="SPDR FTSE Global Convertible USD Hedged (ETF)", region="Global", label="GCVU"),
    "spdr_global": dict(fund="SPDR FTSE Global Convertible (ETF)", region="Global", label="all share classes"),
    "lo": dict(fund="Lombard Odier Convertible Bond", region="Global"),
    "ecofi": dict(fund="Ecofi Convertibles Europe", region="Europe"),
    "calamos_cv": dict(fund="Calamos Convertible", region="US"),
    "calamos_gc": dict(fund="Calamos Global Convertible", region="Global"),
    "calamos_ucits": dict(fund="Calamos Global Convertible UCITS", region="Global"),
}


def monthly(id, points, ccy):
    """Daily (date, assets, shares, NAV) -> last point of each month. Net flow = daily change in shares x NAV."""
    out, prev = {}, None
    for d, assets, shares, nav in sorted(points):
        m = d.isoformat()[:7]
        r = out.setdefault(m, dict(id=id, ccy=ccy, flow=0.0 if prev and shares is not None else None))
        if r["flow"] is not None and prev and shares is not None:
            r["flow"] += (shares - prev) * nav
        r.update(date=d.isoformat(), aum_m=round(assets / 1e6, 2))
        prev = shares
    for r in out.values():
        r["flow_m"] = "" if r["flow"] is None else round(r.pop("flow") / 1e6, 2)
    return list(out.values())


def ssga_assets(region, name, share_id, total_id=None):
    rows = icvt.xlsx_rows(download(NAVHIST.format("us/en/intermediary/" if region == "us" else "", region, name)))
    head = next(i for i, r in enumerate(rows) if r.get("A") == "Date")
    pts, total = [], []
    for r in rows[head + 1:]:
        try:
            d = dt.datetime.strptime(r.get("A", ""), "%d-%b-%Y").date()
        except ValueError:
            continue
        pts.append((d, float(r["D"]), float(r["C"]), float(r["B"])))
        if total_id and r.get("E", "-") != "-":
            total.append((d, float(r["E"]), None, None))
    return monthly(share_id, pts, "USD") + (monthly(total_id, total, "USD") if total_id else [])


def ishares_assets():
    x = one(r'<ss:Worksheet ss:Name="Historical">(.*?)</ss:Worksheet>', download(SRC["icvt"]["url"]).decode("utf-8", errors="replace"))
    pts = []
    for r in re.findall(r"<ss:Row.*?</ss:Row>", x, re.S)[1:]:
        c = [re.sub(r"<[^>]+>", "", v).strip() for v in re.findall(r"<ss:Data[^>]*>(.*?)</ss:Data>", r, re.S)]
        if len(c) == 4 and "--" not in (c[1], c[3]):
            nav, shares = float(c[1].replace(",", "")), float(c[3].replace(",", ""))
            pts.append((dt.datetime.strptime(c[0], "%b %d, %Y").date(), nav * shares, shares, nav))
    return monthly("icvt", pts, "USD")


def ecofi_assets():
    page = html.unescape(download("https://www.ecofi.fr/fonds/22/ecofi-convertibles-europe").decode("utf-8", errors="replace"))
    for u in re.findall(r'href="(https://www\.ecofi\.fr/telecharger/\d+\?[^"]+)"', page):  # signed links: one is the NAV file
        data = download(u)
        if data.lstrip(b"\xef\xbb\xbf").startswith(b"CODE ISIN,DATE VALORISATION"):
            pts = []
            for r in csv.DictReader(data.decode("utf-8-sig").splitlines()):
                d = dt.datetime.strptime(r["DATE VALORISATION"], "%d/%m/%y").date()
                if r["CODE ISIN"] == "FR0010191908" and r["ACTIF NET"] and 2015 <= d.year <= dt.date.today().year:
                    a, nav = float(r["ACTIF NET"]), float(r["VALEUR LIQUIDATIVE"])
                    pts.append((d, a, a / nav, nav))
            return monthly("ecofi", pts, "EUR")
    raise ValueError("NAV file not found on the page")


def database_assets(id):
    """ETFs followed daily by icvt.py: total of the holdings file (flows only when it gives the shares outstanding)."""
    db = HERE / f"{id}.db"
    if not db.exists():
        return []
    con = sqlite3.connect(db)
    rows = con.execute("SELECT as_of, total_mv, shares_outstanding FROM snapshots").fetchall()
    con.close()
    return monthly(id, [(dt.date.fromisoformat(d), mv, sh, mv / sh if sh else None) for d, mv, sh in rows], "USD")


def calamos_assets(id, src, european=False):
    t = page_text(download(SRC[src]["url"]))
    v, unit, d = re.search(r"Total Net Assets \$([\d.,]+) (Million|Billion) As of (\d+/\d+/\d+)", t).groups()
    d = date_dmy(re.sub(r"/(\d\d)$", r"/20\1", d)) if european else us_date(d)
    return [dict(id=id, date=d, aum_m=float(v.replace(",", "")) * (1000 if unit == "Billion" else 1), ccy="USD", flow_m="")]


def lombard_odier_assets():
    t = page_text(download(LO_PAGE.format(10030)))
    v, d = re.search(r"Total Assets \(all classes\) in mn EUR ([\d.,]+) (\d\d\.\d\d\.20\d\d)", t).groups()
    return [dict(id="lo", date=date_dmy(d), aum_m=float(v.replace(",", "")), ccy="EUR", flow_m="")]


ASSETS = {
    "Lombard Odier": lombard_odier_assets,
    "ICVT": ishares_assets,
    "CWB": lambda: ssga_assets("us", "us-en-cwb", "cwb"),
    "ZPRC": lambda: ssga_assets("emea", "emea-en-zprc-gy", "zprc", "spdr_global"),
    "GCVU": lambda: ssga_assets("emea", "emea-en-gcvux-i2", "gcvu"),
    "FCVT": lambda: database_assets("fcvt"), "ACVT": lambda: database_assets("acvt"), "CVRT": lambda: database_assets("cvrt"),
    "Ecofi": ecofi_assets,
    "Calamos Convertible": lambda: calamos_assets("calamos_cv", "calamos_cv"),
    "Calamos Global Convertible": lambda: calamos_assets("calamos_gc", "calamos_gc"),
    "Calamos UCITS": lambda: calamos_assets("calamos_ucits", "calamos_ucits_usd", True),
}


def read_csv(path):
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def fetch_assets():
    """Update raw/funds_aum.csv (one row per fund and month: its last known point) and the EUR/USD month-end rates."""
    failed, store = [], {(r["id"], r["date"][:7]): r for r in read_csv(AUM_CSV)}
    for name, fn in ASSETS.items():
        try:
            for r in fn():
                if not 0 <= float(r["aum_m"]) < 1e5:
                    raise ValueError(f"unexpected assets {r}")
                old = store.get((r["id"], r["date"][:7]))
                if not old or r["date"] >= old["date"]:
                    store[(r["id"], r["date"][:7])] = r
        except Exception as e:
            failed.append(name)
            print(f"{name}: assets failed: {e}", file=sys.stderr)
    with open(AUM_CSV, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, AUM_FIELDS, lineterminator="\n", extrasaction="ignore")
        w.writeheader()
        w.writerows(store[k] for k in sorted(store))
    try:
        data = download("https://data-api.ecb.europa.eu/service/data/EXR/D.USD.EUR.SP00.A?startPeriod=2009-01-01&format=csvdata&detail=dataonly")
        fx = {}
        for r in csv.DictReader(data.decode("utf-8").splitlines()):
            if r["OBS_VALUE"]:
                fx[r["TIME_PERIOD"][:7]] = r["OBS_VALUE"]
        with open(FX_CSV, "w", newline="", encoding="utf-8") as fh:
            csv.writer(fh, lineterminator="\n").writerows([("month", "usd_per_eur")] + sorted(fx.items()))
    except Exception as e:
        failed.append("ECB")
        print(f"EUR/USD failed: {e}", file=sys.stderr)
    print(f"Fund assets: {len(store)} monthly points")
    return failed


def backfill(store, months):
    """Past letters of the three managers whose address contains the date."""
    ends, d = [], dt.date.today().replace(day=1)
    for _ in range(months):
        d -= dt.timedelta(days=1)
        ends.append(d)
        d = d.replace(day=1)
    for id in ("cmam", "amundi", "dnca"):
        for end in ends:
            b = end
            while b.weekday() >= 5:
                b -= dt.timedelta(days=1)
            u = SRC[id]["url"]
            u = u.replace("{DDMMYYYY}", b.strftime("%d%m%Y")) if id == "dnca" else f"{u.rstrip('/')}/{end:%Y%m%d}"
            path = CACHE / f"{id}_{end}.pdf"
            try:
                if not path.exists():
                    path.write_bytes(download(u))
                rows = extract(id, path)
                if rows[-1]["date"][:7] != end.isoformat()[:7]:
                    raise ValueError(f"document dated {rows[-1]['date']}")
                save(store, id, rows)
            except Exception as e:
                path.unlink(missing_ok=True)
                print(f"{id} {end}: skipped: {e}", file=sys.stderr)


def month_before(m, n=1):
    k = int(m[:4]) * 12 + int(m[5:]) - 1 - n
    return f"{k // 12}-{k % 12 + 1:02d}"


def assets_data(rows):
    """One series of monthly assets per fund for the page: [date, assets, net flow, 1 if the flow is estimated]."""
    out = {}
    for r in read_csv(AUM_CSV):
        S = SERIES[r["id"]]
        x = out.setdefault(r["id"], dict(id=r["id"], fund=S["fund"], region=S["region"], label=S.get("label", ""), ccy=r["ccy"], pts={}))
        x["pts"][r["date"][:7]] = [r["date"], float(r["aum_m"]), float(r["flow_m"]) if r["flow_m"] else None, 0]
    known = {S["fund"] for S in SERIES.values()}
    for r in rows:  # assets printed in the letters; a fund's shares all give the same total: keep the first currency met
        if r["aum_m"] is None or r["fund"] in known:
            continue
        x = out.setdefault(r["fund"], dict(id=r["id"], fund=r["fund"], region=r["region"], label="", ccy=r["aum_ccy"], pts={}))
        if x["ccy"] == r["aum_ccy"]:
            x["pts"].setdefault(r["date"][:7], [r["date"], r["aum_m"], None, 0])
    ret = {(r["fund"], r["ccy"], r["date"][:7]): r["r1m"] for r in rows if r["r1m"] is not None}
    for x in out.values():
        for m, p in x["pts"].items():  # no share count: flow = change in assets not explained by the month's return
            prev, r = x["pts"].get(month_before(m)), ret.get((x["fund"], x["ccy"], m))
            if p[2] is None and prev and r is not None and not x["label"]:
                p[2], p[3] = round(p[1] - prev[1] * (1 + r / 100), 2), 1
        x["pts"] = [x["pts"][m] for m in sorted(x["pts"])]
    return sorted(out.values(), key=lambda x: x["fund"])


# ------------------------------------------------------------- store and report

def read_store():
    if not CSV.exists():
        return {}
    with open(CSV, newline="", encoding="utf-8") as fh:
        return {(r["id"], r["date"]): r for r in csv.DictReader(fh)}


def write_store(store):
    CSV.parent.mkdir(exist_ok=True)
    with open(CSV, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, FIELDS, lineterminator="\n", extrasaction="ignore")
        w.writeheader()
        for k in sorted(store):
            w.writerow(store[k])


def save(store, id, rows):
    id = SRC[id].get("into", id)
    for r in rows:
        d = dt.date.fromisoformat(r["date"])  # last business day -> calendar month-end
        end = (dt.date(d.year + d.month // 12, d.month % 12 + 1, 1) - dt.timedelta(days=1))
        if (end - d).days > 5:
            raise ValueError(f"{r['date']} is not a month-end")
        r = {k: "" if r.get(k) is None else r[k] for k in FIELDS}
        r.update(id=id, date=end.isoformat())
        old = store.get((id, r["date"]), {})
        store[(id, r["date"])] = {k: r[k] if r[k] != "" else old.get(k, "") for k in FIELDS}
        print(f"{id} {r['date']}: 1M {r['r1m']} YTD {r['ytd']} 1Y {r['r1y']} | index {r['b_r1m']} {r['b_ytd']} {r['b_r1y']}")


def report(store):
    num = lambda v: None if v in ("", None) else float(v)
    rows = []
    for (id, date), r in store.items():
        if id not in SRC:
            continue
        S = SRC[id]
        rows.append(dict({k: num(r[k]) for k in FIELDS if k not in ("id", "date", "aum_ccy", "top")}, id=id, date=date,
                         aum_ccy=r["aum_ccy"], top=json.loads(r["top"]) if r["top"] else [],
                         **{k: S.get(k) for k in ("fund", "region", "share", "ccy", "hedge", "bench", "isin", "note", "mirror")},
                         url=S.get("page") or (S["url"] if S["url"].startswith("http") and "{" not in S["url"] else None)))
    for r in rows:  # benchmark missing in the document: take the same index, same date, from another fund's
        if all(r["b_" + p] is None for p in PERIODS):
            same = [x for x in rows if x["bench"] == r["bench"] and x["date"] == r["date"] and x["b_r1y"] is not None]
            if same:
                r.update({"b_" + p: same[0]["b_" + p] for p in PERIODS})
    data = dict(rows=rows, pending=PENDING, assets=assets_data(rows), fx={r["month"]: float(r["usd_per_eur"]) for r in read_csv(FX_CSV)}, generated=dt.datetime.now().isoformat(timespec="minutes"))
    tpl = (HERE / "funds_template.html").read_text(encoding="utf-8")
    (HERE / "funds.html").write_text(
        tpl.replace("/*__DATA__*/null", json.dumps(data, separators=(",", ":")).replace("</", "<\\/")), encoding="utf-8")
    print(f"Report: {HERE / 'funds.html'} ({len(rows)} rows)")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = p.add_subparsers(dest="cmd", required=True)
    a = sp.add_parser("fetch")
    a.add_argument("--only", choices=list(SRC))
    b = sp.add_parser("load")
    b.add_argument("id", choices=list(SRC) + sorted({S["doc"] for S in SRC.values() if S.get("doc")}))
    b.add_argument("file")
    sp.add_parser("report")
    c = sp.add_parser("backfill")
    c.add_argument("--months", type=int, default=13)
    args = p.parse_args()
    store, failed = read_store(), []
    if args.cmd == "load":
        for id in [i for i, S in SRC.items() if args.id in (i, S.get("doc"))]:  # one letter can cover several shares
            save(store, id, extract(id, args.file))
        write_store(store)
    elif args.cmd == "backfill":
        CACHE.mkdir(exist_ok=True)
        backfill(store, args.months)
        write_store(store)
    elif args.cmd == "fetch":
        CACHE.mkdir(exist_ok=True)
        for id, S in SRC.items():
            # third-party copies (mirror) and sources without a stable address are loaded by hand
            if (args.only and id != args.only) or not S["url"] or S.get("mirror"):
                continue
            try:
                path = CACHE / f"{id}.{S['kind']}"
                path.write_bytes(get_document(id))
                rows = extract(id, path)
                save(store, id, rows)
                path.replace(CACHE / f"{id}_{rows[-1]['date']}.{S['kind']}")
            except Exception as e:
                failed.append(id)
                print(f"{id}: failed: {e}", file=sys.stderr)
        write_store(store)
        if not args.only:
            failed += fetch_assets()
    report(store)
    if failed:
        print("failed: " + ", ".join(failed), file=sys.stderr)


if __name__ == "__main__":
    main()
