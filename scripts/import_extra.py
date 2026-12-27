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
It also has verified hourly values of earlier years, for the typical day:
  python3 scripts/import_extra.py eea-hourly 2024 2025 2026
This replaces these stations' values in archive/hourly/YYYY-MM.json.xz, in the months already saved there.
"""

import argparse
import datetime as dt
import html
import io
import json
import lzma
import os
import re
import sys
import urllib.request
import zipfile

from build import COMPONENT_ORDER, EXTRA_STATIONS, LOCAL_TZ, MIN_HOURS_PER_DAY, UA, month_hours, write_hourly_month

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
EEA_UNVERIFIED, EEA_VERIFIED = 1, 2   # the data set with the current year, and the one with the years before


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


def eea_series(dataset):
    """Yield (station, component, {hour datetime UTC: value}); a pair can come more than once (other instruments)."""
    import pyarrow.parquet as pq

    def fetch(url, body=None):
        headers = {"User-Agent": UA, "Content-Type": "application/json"}
        with urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=120) as r:
            return r.read()

    query = {"countries": ["CZ"], "cities": [], "pollutants": EEA_POLLUTANTS, "dataset": dataset, "source": "API"}
    codes = set(extra_codes())
    for url in fetch(EEA_URLS, json.dumps(query).encode()).decode("utf-8-sig").split():
        m = re.search(r"/SPO\.CZ_(\w{4})\w_(\w+)_\d+\.parquet$", url)
        if not m or m[1] not in codes or m[2] not in COMPONENT_ORDER:
            continue
        by_hour = {}
        for r in pq.read_table(io.BytesIO(fetch(url))).to_pylist():
            if r["Validity"] <= 0 or r["AggType"] != "hour":   # manual samplers have daily values
                continue
            factor = {"ug.m-3": 1, "mg.m-3": 1000}[r["Unit"]]
            # hours are labelled by their start, in Central European Time without daylight saving
            start = r["Start"].replace(tzinfo=dt.timezone(dt.timedelta(hours=1)))
            by_hour[start.astimezone(dt.timezone.utc)] = float(r["Value"]) * factor
        yield m[1], m[2], by_hour


def import_eea(year):
    added = {}
    for code, comp, by_hour in eea_series(EEA_UNVERIFIED):
        by_day = {}
        for hour, value in by_hour.items():
            by_day.setdefault(hour.astimezone(LOCAL_TZ).date(), []).append(value)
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


def import_eea_hourly(years):
    found = {}
    for dataset in (EEA_UNVERIFIED, EEA_VERIFIED):   # verified values replace the others
        for code, comp, by_hour in eea_series(dataset):
            found.setdefault((code, comp), {}).update((h, v) for h, v in by_hour.items() if h.year in years)
    folder = os.path.join(ARCHIVE, "hourly")
    for name in sorted(os.listdir(folder)):
        if int(name[:4]) not in years:
            continue
        hours = month_hours(dt.date.fromisoformat(name[:7] + "-01"))
        with lzma.open(os.path.join(folder, name), "rt") as f:
            data = {(code, comp): dict(zip(hours, values)) for code, comps in json.load(f).items() for comp, values in comps.items()}
        new = {key: by_hour for key, by_hour in found.items() if any(h in by_hour for h in hours)}
        write_hourly_month(folder, hours, {**data, **new})
        print(f"{name[:7]}: {len(new)} series", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="source", required=True)
    sub.add_parser("yearbooks").add_argument("zips", nargs="+")
    sub.add_parser("eea").add_argument("year", type=int)
    sub.add_parser("eea-hourly").add_argument("years", nargs="+", type=int)
    args = ap.parse_args()
    if args.source == "yearbooks":
        import_yearbooks(args.zips)
    elif args.source == "eea":
        import_eea(args.year)
    else:
        import_eea_hourly(args.years)


if __name__ == "__main__":
    main()
