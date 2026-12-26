#!/usr/bin/env python3
"""One-off import of older data for the stations of other owners (extra_stations.json), which ČHMÚ's
historical archive (see import_isko.py) leaves out.

ČHMÚ's tabular yearbooks have their daily averages (2003 onwards in this layout). Download first (1.2 GB):
  curl --remote-name-all "https://opendata.chmi.cz/air_quality/products/yearbooks/tab_yearbook_[2003-2025].zip"
Then:
  python3 scripts/import_extra.py yearbooks tab_yearbook_*.zip
Each run rewrites archive/longterm/<station>.json (same format as import_isko.py), so pass all the years.

The European Environment Agency has hourly values of some of these stations for the current year, which the
yearbooks don't cover yet (needs pip install pyarrow):
  python3 scripts/import_extra.py eea 2026
This adds the days missing in archive/daily/<station>.json (same format as build.py) and changes no others.
"""

import argparse
import datetime as dt
import html
import io
import json
import os
import re
import sys
import urllib.request
import zipfile

from build import COMPONENT_ORDER, EXTRA_STATIONS, LOCAL_TZ, MIN_HOURS_PER_DAY, UA

ARCHIVE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "archive")
# Current station code -> its code in the yearbooks, where they differ (same place, same name).
YEARBOOK_CODES = {"TORD": "TORE"}
# Daily limits (µg/m³). The NO2 and O3 limits need hourly values, which the yearbooks don't have.
DAILY_LIMIT = {"PM10": 50, "SO2": 125}
# Fewer days than this give no yearly average; ČHMÚ's archive draws the line at about the same place.
MIN_DAYS_PER_YEAR = 325
# Last letter of a measuring programme: automatic and combined ones are preferred to manual ones.
AUTOMATIC = ("A", "K")

EEA_URLS = "https://eeadmz1-downloads-api-appservice.azurewebsites.net/ParquetFile/urls"
EEA_POLLUTANTS = ["PM10", "PM2.5", "NO2", "O3", "SO2", "CO"]
EEA_UNVERIFIED = 1   # the data set with the current year


def extra_codes():
    with open(EXTRA_STATIONS) as f:
        return [s["code"] for s in json.load(f)]


def write_archive(folder, code, data):
    with open(os.path.join(ARCHIVE, folder, f"{code}.json"), "w") as f:
        json.dump(data, f, separators=(",", ":"))
        f.write("\n")


def yearbook_page(name):
    """Return (station, programme letter, component) of a yearbook page with daily averages, or None."""
    m = (re.search(r"pollution_overview/mp_(?P<code>\w{4})(?P<prog>\w)_(?P<comp>\w+)_(?:CZ|GB)\.html$", name)
         or re.search(r"pollution_overview/overview_(?P<comp>\w+?)_(?P<code>[A-Z]\w{3})(?P<prog>\w)_\d+\.html$", name))
    if not m:
        return None
    comp = "PM2_5" if m["comp"] == "PM25" else m["comp"]
    return (m["code"], m["prog"], comp) if comp in COMPONENT_ORDER else None


def parse_yearbook_page(text):
    """Return {month number: ([daily averages], monthly average or None)} in µg/m³."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", text))
    unit = re.search(r"(?:Jednotka|Unit)\s*:\s*([µm]g)", plain)
    if not unit:
        raise ValueError("unexpected unit")
    factor = 1000 if unit[1] == "mg" else 1   # CO in some years

    def number(cell):
        return round(float(cell.replace(",", ".")) * factor, 1) if cell else None

    months = {}
    for row in re.findall(r"<tr\b.*?</tr>", text, re.S):
        cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
                 for c in re.findall(r"<t[dh]\b[^>]*?(?:/>|>(.*?)</t[dh]>)", row, re.S)]
        # month, 31 days, average, maximum, number of days
        if len(cells) != 35 or not cells[0].isdigit():
            continue
        days = [number(c) for c in cells[1:32] if c]
        if len(days) != int(cells[34] or 0):
            raise ValueError(f"month {cells[0]}: {len(days)} days read, {cells[34]} stated")
        if days:
            months[int(cells[0])] = (days, number(cells[32]))
    return months


def import_yearbooks(paths):
    current = {YEARBOOK_CODES.get(c, c): c for c in extra_codes()}
    best = {}   # (station, component, year) -> (rank, months)
    for path in paths:
        year = re.search(r"(\d{4})\.zip$", path)[1]
        book = zipfile.ZipFile(path)
        for name in book.namelist():
            page = yearbook_page(name)
            if not page or page[0] not in current:
                continue
            code, prog, comp = page
            raw = book.read(name)
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("cp1250", "replace")
            try:
                months = parse_yearbook_page(text)
            except ValueError as e:
                raise ValueError(f"{path} {name}: {e}") from e
            rank = (prog in AUTOMATIC, sum(len(days) for days, _ in months.values()))
            key = (current[code], comp, year)
            if months and (key not in best or rank > best[key][0]):
                best[key] = (rank, months)

    out = {}
    for (code, comp, year), (_, months) in sorted(best.items()):
        d = out.setdefault(code, {}).setdefault(comp, {"m": {}, "y": {}})
        for month, (days, mean) in sorted(months.items()):
            if mean is not None:
                d["m"][f"{year}-{month:02}"] = [mean, min(days), max(days)]
        if not any(month.startswith(year) for month in d["m"]):
            continue
        values = [v for days, _ in months.values() for v in days]
        enough = len(values) >= MIN_DAYS_PER_YEAR
        limit = DAILY_LIMIT.get(comp)
        d["y"][year] = [round(sum(values) / len(values), 1) if enough else None,
                        sum(v > limit for v in values) if limit else None]
    for code, comps in out.items():
        write_archive("longterm", code, comps)
    print(f"stations: {len(out)}, series-years: {len(best)}, none: {sorted(set(extra_codes()) - set(out))}",
          file=sys.stderr)


def import_eea(year):
    import pyarrow.parquet as pq

    def fetch(url, body=None):
        headers = {"User-Agent": UA, "Content-Type": "application/json"}
        with urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=120) as r:
            return r.read()

    query = {"countries": ["CZ"], "cities": [], "pollutants": EEA_POLLUTANTS, "dataset": EEA_UNVERIFIED, "source": "API"}
    urls = fetch(EEA_URLS, json.dumps(query).encode()).decode("utf-8-sig").split()
    codes = set(extra_codes())
    added = {}
    for url in urls:
        m = re.search(r"/SPO\.CZ_(\w{4})\w_(\w+)_\d+\.parquet$", url)
        if not m or m[1] not in codes or m[2] not in COMPONENT_ORDER:
            continue
        code, comp = m.groups()
        by_day = {}
        for r in pq.read_table(io.BytesIO(fetch(url))).to_pylist():
            if r["Validity"] <= 0:
                continue
            if r["Unit"] != "ug.m-3" or r["AggType"] != "hour":
                raise ValueError(f"{url}: unexpected {r['Unit']}, {r['AggType']}")
            # hours are labelled by their start, in Central European Time without daylight saving
            start = r["Start"].replace(tzinfo=dt.timezone(dt.timedelta(hours=1)))
            by_day.setdefault(start.astimezone(LOCAL_TZ).date(), []).append(float(r["Value"]))
        path = os.path.join(ARCHIVE, "daily", f"{code}.json")
        with open(path) as f:
            data = json.load(f)
        days = data.setdefault(comp, {})
        for day, v in by_day.items():
            if day.year == year and len(v) >= MIN_HOURS_PER_DAY and day.isoformat() not in days:
                days[day.isoformat()] = [round(sum(v) / len(v), 1), round(min(v), 1), round(max(v), 1), len(v)]
                added[code, comp] = added.get((code, comp), 0) + 1
        write_archive("daily", code, {c: dict(sorted(d.items())) for c, d in sorted(data.items()) if d})
    for (code, comp), n in sorted(added.items()):
        print(f"{code} {comp}: {n} days added", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="source", required=True)
    sub.add_parser("yearbooks").add_argument("zips", nargs="+")
    sub.add_parser("eea").add_argument("year", type=int)
    args = ap.parse_args()
    if args.source == "yearbooks":
        import_yearbooks(args.zips)
    else:
        import_eea(args.year)


if __name__ == "__main__":
    main()
