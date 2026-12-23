#!/usr/bin/env python3
"""Quarterly full holdings of U.S. convertible mutual funds, from SEC form N-PORT.

  python3 nport.py          # download the latest public filing of each fund into raw/nport/

The SEC asks automated clients for a contact: it is read from the SEC_CONTACT environment
variable, set by the person running the tracker, and is only ever sent to www.sec.gov.
Filings are public about two months after the end of each fiscal quarter.
"""
import gzip
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent / "raw" / "nport"
SEC = "https://www.sec.gov/"
SERIES = {  # share class ticker -> SEC series id
    "FCSZX": "S000006851",  # Franklin Convertible Securities
    "FCVSX": "S000006969",  # Fidelity Convertible Securities
    "NCIAX": "S000010789",  # Columbia Convertible Securities
    "LCFYX": "S000007276",  # Lord Abbett Convertible
    "PCGYX": "S000005511",  # Putnam Convertible Securities
    "HACSX": "S000032104",  # Harbor Ares Systematic Convertible Securities
    "CICVX": "S000004060",  # Calamos Convertible
    "CXGCX": "S000047913",  # Calamos Global Convertible
    "ANNPX": "S000028359",  # Virtus Convertible
    "MCNVX": "S000006899",  # NYLIM MacKay Convertible
}


def get(url, contact):
    if not url.startswith(SEC):
        raise ValueError(f"not an SEC address: {url}")
    time.sleep(0.3)  # the SEC allows 10 requests per second
    req = urllib.request.Request(url, headers={"User-Agent": f"convertible-funds-tracker {contact}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def tag(xml, name):
    m = re.search(rf"<{name}>(.*?)</{name}>", xml)
    return m.group(1) if m else None


def fetch(ticker, series, contact):
    feed = get(f"{SEC}cgi-bin/browse-edgar?action=getcompany&CIK={series}&type=NPORT-P&count=10&output=atom",
               contact).decode(errors="replace")
    m = re.search(r"<filing-href>[^<]*/data/(\d+)/(\d+)/", feed)
    if not m:
        raise RuntimeError("no N-PORT filing listed")
    data = get(f"{SEC}Archives/edgar/data/{m.group(1)}/{m.group(2)}/primary_doc.xml", contact)
    xml = data.decode(errors="replace")
    if tag(xml, "seriesId") != series:
        raise RuntimeError(f"filing is for series {tag(xml, 'seriesId')}, expected {series}")
    period = tag(xml, "repPdDate")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", period or ""):
        raise RuntimeError("report date not found")
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{ticker}_{period}.xml.gz"
    new = not path.exists()
    if new:
        path.write_bytes(gzip.compress(data, mtime=0))
    print(f"{ticker} {period}: {xml.count('<invstOrSec>')} lines, net assets {tag(xml, 'netAssets')} "
          f"({'new' if new else 'already saved'})")


def main():
    contact = os.environ.get("SEC_CONTACT", "").strip()
    if not contact:
        sys.exit("SEC_CONTACT is not set: N-PORT download skipped")
    failed = False
    for ticker, series in SERIES.items():
        try:
            fetch(ticker, series, contact)
        except Exception as e:
            print(f"{ticker}: N-PORT failed: {e}", file=sys.stderr)
            failed = True
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
