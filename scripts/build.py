#!/usr/bin/env python3
"""Download ČHMÚ hourly air quality open data and build the static JSON files
the web page reads.

Source: https://opendata.chmi.cz/air_quality/ (CC BY 4.0, Czech Hydrometeorological Institute);
for the stations of other owners in extra_stations.json, the feed behind the charts on www.chmi.cz (CC BY 4.0).

Usage: python3 scripts/build.py --raw raw --out _site [--days 31]

--raw  folder where downloaded hourly CSV files are kept between runs (cached in CI),
       so each run only downloads the hours it does not have yet.
--out  site folder; static files from ./site are copied there and data/ is written into it.
"""

import argparse
import concurrent.futures
import csv
import datetime as dt
import http.client
import io
import itertools
import json
import lzma
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
import zoneinfo

BASE = "https://opendata.chmi.cz/air_quality"
METADATA_URL = f"{BASE}/now/metadata/metadata.json"
NOW_URL = f"{BASE}/now/data/airquality_1h_avg_CZ.csv"
HOUR_URL = BASE + "/recent/data/airquality_1h_avg_CZ_{stamp}.csv"

# idValueType codes from now/metadata/ValueType.csv that are real measured values:
# 8 = operative data, 9 = verified data, 10/11 = value below detection limit (substituted).
VALID_VALUE_TYPES = {8, 9, 10, 11}
# Hours this recent are downloaded again on every run, in case ČHMÚ amends them.
REFRESH_HOURS = 3
COMPONENT_ORDER = ["PM10", "PM2_5", "NO2", "NOx", "O3", "SO2", "CO"]

# Stations of other owners (cities, health institutes, companies) are only on ČHMÚ's website, not in the open data.
# This feed behind the website's charts holds a station's last 48 hours. It is undocumented and may change any time.
EXTRA_URL = "https://data-provider.chmi.cz/api/graphs/graf.ovzdusi-kvalita/{code}"
EXTRA_STATIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "extra_stations.json")

COMMUNITY_URL = "https://data.sensor.community/static/v2/data.{period}.json"

LOCAL_TZ = zoneinfo.ZoneInfo("Europe/Prague")
# Days shown in the long-term (daily average) charts.
DAILY_SITE_DAYS = 400
# A day needs at least this many valid hours to get a daily average.
MIN_HOURS_PER_DAY = 18

# The typical day: average of each hour, weekdays apart from weekends and holidays, over the last TYPICAL_DAYS and the
# same season (TYPICAL_HALF_SEASON days either side) of the TYPICAL_YEARS before. In a test on Prague stations this
# predicted the coming week best; recent days alone hold too few weekends or lag behind the season.
TYPICAL_DAYS = 61
TYPICAL_HALF_SEASON = 46
TYPICAL_YEARS = 2
# An hour needs values from this many weekdays / free days to get an average.
TYPICAL_MIN_DAYS = {"weekday": 20, "free": 10}

UA = "air-quality-page/1.0 (+https://github.com/MatejNikl/air-quality)"


def fetch(url, retries=3):
    """Return the body as bytes, or None on 404."""
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            err = e
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as e:
            err = e
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"failed to download {url}: {err}")


def parse_csv(text):
    """Yield (idRegistration, hour datetime UTC, value) for valid rows."""
    reader = csv.reader(io.StringIO(text))
    next(reader, None)  # header
    for row in reader:
        if len(row) < 4:
            continue
        try:
            reg = int(row[0])
            vtype = int(row[2])
            value = float(row[3])
        except ValueError:
            continue
        if vtype not in VALID_VALUE_TYPES:
            continue
        hour = dt.datetime.strptime(row[1].strip(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        yield reg, hour, value


def load_stations(meta):
    """Return (stations list, {idRegistration: (stationCode, component, unit)})."""
    stations, series = [], {}
    for loc in meta["data"]["Localities"]:
        if not loc.get("Active", True):
            continue
        info = loc.get("BasicInfo") or {}
        pos = loc.get("Localization") or {}
        cls = loc.get("Classification") or {}
        lat, lon = pos.get("LatAsNumber"), pos.get("LonAsNumber")
        if lat is None or lon is None:
            continue
        comps = set()
        for prog in loc.get("MeasuringPrograms") or []:
            for m in prog.get("Measurements") or []:
                comp = m.get("ComponentCode")
                if comp not in COMPONENT_ORDER:
                    continue
                series[m["IdRegistration"]] = (loc["LocalityCode"], comp, m.get("UnitAsUNICODE") or "")
                comps.add(comp)
        if not comps:
            continue
        stations.append({
            "code": loc["LocalityCode"],
            "name": loc.get("Name") or info.get("LocalityName"),
            "region": info.get("Region"),
            "owner": info.get("Owner"),
            "lat": round(lat, 5),
            "lon": round(lon, 5),
            "alt": pos.get("Alt"),
            "type": " ".join(x for x in [cls.get("EOI_zone_type"), cls.get("EOI_station_type")] if x),
            "description": info.get("DescriptionWeb"),
            "comps": [c for c in COMPONENT_ORDER if c in comps],
        })
    return stations, series


# Hourly PM from some instruments is mostly noise (it only averages out over a day). Real pollution
# changes gradually, so its hour-to-hour (lag-1) correlation is high (typically ~0.8 for PM, ~0.9 for NO2);
# below this threshold over the last two weeks, the page smooths the series with a 3-hour average.
NOISE_COMPONENTS = ("PM10", "PM2_5")
NOISE_MIN_CORRELATION = 0.6
NOISE_WINDOW_HOURS = 14 * 24


def lag1_correlation(values):
    """Pearson correlation between consecutive hours, or None if too little data."""
    pairs = [(a, b) for a, b in zip(values, values[1:]) if a is not None and b is not None]
    if len(pairs) < 100:
        return None
    xs, ys = [p[0] for p in pairs], [p[1] for p in pairs]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    cov = sum((x - mx) * (y - my) for x, y in pairs)
    vx, vy = sum((x - mx) ** 2 for x in xs), sum((y - my) ** 2 for y in ys)
    return cov / (vx * vy) ** 0.5 if vx and vy else None


def build_community(path):
    """Write 1 h and 24 h PM averages of outdoor sensor.community sensors in Czechia.

    The page fetches the live 5-minute values itself (that API allows browser access);
    the averages only exist in large worldwide files, so they are cut down here.
    """
    sensors = {}
    for period in ("1h", "24h"):
        try:
            rows = json.loads(fetch(COMMUNITY_URL.format(period=period)) or b"null")
        except (RuntimeError, ValueError) as e:
            print(f"community {period}: {e}", file=sys.stderr)
            continue
        if not isinstance(rows, list):   # the server sometimes answers with just "null"
            print(f"community {period}: no list in the answer", file=sys.stderr)
            continue
        for r in rows:
            loc = r.get("location") or {}
            if loc.get("country") != "CZ" or loc.get("indoor"):
                continue
            vals = {}
            for v in r.get("sensordatavalues") or []:
                if v.get("value_type") in ("P1", "P2"):
                    try:
                        vals[v["value_type"]] = round(float(v["value"]), 1)
                    except (TypeError, ValueError):
                        pass
            if "P2" not in vals:
                continue
            sid = str(r["sensor"]["id"])
            s = sensors.setdefault(sid, {
                "lat": round(float(loc["latitude"]), 5),
                "lon": round(float(loc["longitude"]), 5),
                "type": r["sensor"]["sensor_type"]["name"],
            })
            s[period] = vals
    if not sensors:
        raise RuntimeError("no community averages available")
    generated = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(path, "w") as f:
        json.dump({"generated": generated, "sensors": sensors}, f, separators=(",", ":"))
    print(f"community sensors: {len(sensors)}", file=sys.stderr)


def is_free_day(day):
    """Whether a date is a weekend or a Czech public holiday."""
    if day.weekday() >= 5 or (day.month, day.day) in {
            (1, 1), (5, 1), (5, 8), (7, 5), (7, 6), (9, 28), (10, 28), (11, 17), (12, 24), (12, 25), (12, 26)}:
        return True
    # Easter Sunday (Gregorian computus); Good Friday and Easter Monday are holidays
    a, b, c = day.year % 19, day.year // 100, day.year % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    k = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * k) // 451
    n = h + k - 7 * m + 114
    easter = dt.date(day.year, n // 31, n % 31 + 1)
    return (day - easter).days in (-2, 1)


def month_hours(month):
    """All hours (UTC) of the month a date lies in."""
    start = dt.datetime(month.year, month.month, 1, tzinfo=dt.timezone.utc)
    end = (start + dt.timedelta(days=32)).replace(day=1)
    return [start + dt.timedelta(hours=i) for i in range((end - start) // dt.timedelta(hours=1))]


def write_hourly_month(hourly_dir, hours, data):
    """Save one month of hourly values as {station: {comp: [value per hour]}}; data: {(code, comp): {hour: value}}."""
    out = {}
    for (code, comp), by_hour in sorted(data.items()):
        out.setdefault(code, {})[comp] = [None if by_hour.get(h) is None else round(by_hour[h], 1) for h in hours]
    os.makedirs(hourly_dir, exist_ok=True)
    with lzma.open(os.path.join(hourly_dir, f"{hours[0]:%Y-%m}.json.xz"), "wt") as f:
        json.dump(out, f, separators=(",", ":"))


def update_hourly_archive(hourly_dir, values, first_hour, now):
    """Save each finished month between first_hour and now that isn't saved yet, for the typical day of later years."""
    month = first_hour
    while month < now:
        hours = month_hours(month)
        path = os.path.join(hourly_dir, f"{hours[0]:%Y-%m}.json.xz")
        # a few days' wait, because ČHMÚ sometimes publishes hours late
        if hours[0] >= first_hour and hours[-1] < now - dt.timedelta(days=3) and not os.path.exists(path):
            data = {}
            for code, comp, hour, value in values:
                if hours[0] <= hour <= hours[-1]:
                    data.setdefault((code, comp), {})[hour] = value
            # the file is written only once, so not while the downloads have big gaps
            if len({h for by_hour in data.values() for h in by_hour}) >= 0.95 * len(hours):
                write_hourly_month(hourly_dir, hours, data)
        month = hours[-1] + dt.timedelta(hours=1)


def earlier_seasons(hourly_dir, now):
    """Yield (station code, component, hour, value) around today's date in the years before."""
    for years in range(1, TYPICAL_YEARS + 1):
        # centred on the coming week, as in the test
        middle = now + dt.timedelta(days=3 - round(365.25 * years))
        first, last = (middle + dt.timedelta(days=d) for d in (-TYPICAL_HALF_SEASON, TYPICAL_HALF_SEASON))
        month = first.replace(day=1)
        while month <= last:
            path = os.path.join(hourly_dir, f"{month:%Y-%m}.json.xz")
            hours = month_hours(month)
            if os.path.exists(path):
                with lzma.open(path, "rt") as f:
                    data = json.load(f)
                for code, comps in data.items():
                    for comp, vals in comps.items():
                        for hour, value in zip(hours, vals):
                            if value is not None and first <= hour < last:
                                yield code, comp, hour, value
            month = (month + dt.timedelta(days=32)).replace(day=1)


def trimmed_mean(values):
    """Average without the highest and lowest tenth, so that a single faulty or extreme hour doesn't shape the typical day."""
    cut = len(values) // 10
    kept = sorted(values)[cut:len(values) - cut]
    return round(sum(kept) / len(kept), 1)


def write_typical_site(values, out_dir, now):
    """Write data/typical/<station>.json: {comp: {"weekday": [24 averages], "free": [24 averages]}} by local hour.
    values: iterable of (station code, component, hour datetime UTC, value)."""
    os.makedirs(out_dir, exist_ok=True)
    local, found = {}, {}
    for code, comp, hour, value in values:
        if hour not in local:
            t = hour.astimezone(LOCAL_TZ)
            local[hour] = ("free" if is_free_day(t.date()) else "weekday", t.hour)
        kind, i = local[hour]
        found.setdefault(code, {}).setdefault(comp, {}).setdefault(kind, [[] for _ in range(24)])[i].append(value)
    today = now.astimezone(LOCAL_TZ).date()
    # the page may be opened some days after the build, so it gets the coming holidays too
    free = [d.isoformat() for d in (today + dt.timedelta(days=i) for i in range(8)) if is_free_day(d)]
    for code, comps in found.items():
        series = {}
        for comp, kinds in comps.items():
            lines = {kind: [trimmed_mean(v) if len(v) >= TYPICAL_MIN_DAYS[kind] else None for v in hours]
                     for kind, hours in kinds.items()}
            lines = {kind: line for kind, line in lines.items() if any(v is not None for v in line)}
            if lines:
                series[comp] = lines
        with open(os.path.join(out_dir, f"{code}.json"), "w") as f:
            json.dump({"free": free, "series": series}, f, separators=(",", ":"))


def update_extra_history(code, path, oldest):
    """Merge the station's last 48 hours into path, the history kept between runs, and return the hours since
    oldest as {component: {hour datetime UTC: value}}."""
    history = {}
    if os.path.exists(path):
        with open(path) as f:
            history = json.load(f)
    try:
        for point in json.loads(fetch(EXTRA_URL.format(code=code)) or b"{}")["dataPoints"]:
            # this feed labels an hour by its end, the open data (and this page) by its start
            hour = dt.datetime.fromisoformat(point["timestamp"].replace("Z", "+00:00")) - dt.timedelta(hours=1)
            for comp in COMPONENT_ORDER:
                value = point["values"].get(f"{comp}_1H")
                if value is not None:
                    history.setdefault(comp, {})[hour.isoformat()] = float(value)
    except Exception as e:   # an extra: without the feed, the page keeps what was saved before
        print(f"extra station {code}: {e!r}", file=sys.stderr)
    history = {comp: {h: v for h, v in hours.items() if h >= oldest.isoformat()} for comp, hours in history.items()}
    history = {comp: hours for comp, hours in history.items() if hours}
    with open(path, "w") as f:
        json.dump(history, f, separators=(",", ":"))
    return {comp: {dt.datetime.fromisoformat(h): v for h, v in hours.items()} for comp, hours in history.items()}


def load_extra_stations(raw_dir, oldest, known):
    """Return (stations, {code: history}) of the extra stations with any data, leaving out the known codes."""
    with open(EXTRA_STATIONS) as f:
        stations = [s for s in json.load(f) if s["code"] not in known]
    folder = os.path.join(raw_dir, "extra")
    os.makedirs(folder, exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        histories = list(pool.map(lambda s: update_extra_history(
            s["code"], os.path.join(folder, s["code"] + ".json"), oldest), stations))
    found = [(s, h) for s, h in zip(stations, histories) if h]
    print(f"extra stations: {len(found)} of {len(stations)} with data", file=sys.stderr)
    return ([{**s, "extra": True, "comps": [c for c in COMPONENT_ORDER if c in h]} for s, h in found],
            {s["code"]: h for s, h in found})


def update_daily_archive(archive_dir, raw_dir, series, extra, first_hour, last_complete_hour):
    """Compute daily mean/min/max per station and pollutant for every local (Prague) day whose
    hours all lie between first_hour and last_complete_hour, and merge them into
    archive_dir/<station>.json as {comp: {"YYYY-MM-DD": [mean, min, max, hours]}}.
    The archive is committed to the repository, so it keeps growing after ČHMÚ drops old files."""
    os.makedirs(archive_dir, exist_ok=True)
    day = first_hour.astimezone(LOCAL_TZ).date()
    days = []
    while True:
        start = dt.datetime.combine(day, dt.time(), LOCAL_TZ).astimezone(dt.timezone.utc)
        end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), LOCAL_TZ).astimezone(dt.timezone.utc)
        if end - dt.timedelta(hours=1) > last_complete_hour:
            break
        if start >= first_hour:
            days.append((day, start, end))
        day += dt.timedelta(days=1)

    archive = {}
    for name in os.listdir(archive_dir):
        if name.endswith(".json"):
            with open(os.path.join(archive_dir, name)) as f:
                archive[name[:-5]] = json.load(f)
    changed = set()
    for day, start, end in days:
        vals = {}
        h = start
        while h < end:
            path = os.path.join(raw_dir, h.strftime("%Y%m%d%H") + ".csv")
            if os.path.exists(path):
                with open(path, encoding="utf-8-sig") as f:
                    for reg, hour, value in parse_csv(f.read()):
                        s = series.get(reg)
                        if s and hour == h:
                            vals.setdefault((s[0], s[1]), []).append(value)
            for code, comps in extra.items():
                for comp, by_hour in comps.items():
                    if h in by_hour:
                        vals.setdefault((code, comp), []).append(by_hour[h])
            h += dt.timedelta(hours=1)
        key = day.isoformat()
        for (code, comp), v in vals.items():
            if len(v) < MIN_HOURS_PER_DAY:
                continue
            entry = [round(sum(v) / len(v), 1), round(min(v), 1), round(max(v), 1), len(v)]
            per = archive.setdefault(code, {}).setdefault(comp, {})
            if per.get(key) != entry:
                per[key] = entry
                changed.add(code)
    for code in changed:
        data = {comp: dict(sorted(d.items())) for comp, d in sorted(archive[code].items())}
        with open(os.path.join(archive_dir, f"{code}.json"), "w") as f:
            json.dump(data, f, separators=(",", ":"), sort_keys=False)
            f.write("\n")
    print(f"daily archive: {len(days)} days checked, {len(changed)} station files updated", file=sys.stderr)
    return archive


def write_daily_site(archive, out_dir, today):
    """Write data/daily/<station>.json with the last DAILY_SITE_DAYS days as dense arrays."""
    os.makedirs(out_dir, exist_ok=True)
    first = today - dt.timedelta(days=DAILY_SITE_DAYS)
    n = (today - first).days
    for code, comps in archive.items():
        out = {}
        for comp, d in comps.items():
            arr = []
            for i in range(n):
                e = d.get((first + dt.timedelta(days=i)).isoformat())
                arr.append(e[:3] if e else None)
            out[comp] = arr
        with open(os.path.join(out_dir, f"{code}.json"), "w") as f:
            json.dump({"start": first.isoformat(), "series": out}, f, separators=(",", ":"))


def write_longterm_site(longterm_dir, archive, out_dir, today):
    """Merge the verified historical monthly/yearly averages (archive/longterm, from
    import_isko.py) with this year's months computed from the daily archive."""
    os.makedirs(out_dir, exist_ok=True)
    codes = set(archive)
    if os.path.isdir(longterm_dir):
        codes |= {n[:-5] for n in os.listdir(longterm_dir) if n.endswith(".json")}
    for code in codes:
        data = {}
        path = os.path.join(longterm_dir, f"{code}.json")
        if os.path.exists(path):
            with open(path) as f:
                data = json.load(f)
        verified = max((int(y) for d in data.values() for y in d["y"]), default=None)
        for comp, days in archive.get(code, {}).items():
            d = data.setdefault(comp, {"m": {}, "y": {}})
            by_month, by_year = {}, {}
            for day, e in days.items():
                by_month.setdefault(day[:7], []).append(e[0])
                by_year.setdefault(day[:4], []).append(e[0])
            for month, v in by_month.items():
                if month not in d["m"] and len(v) >= 10:
                    d["m"][month] = [round(sum(v) / len(v), 1), round(min(v), 1), round(max(v), 1)]
            for year, v in by_year.items():
                if year in d["y"]:
                    continue
                exc = sum(1 for x in v if x > 50) if comp == "PM10" else None
                partial = year == str(today.year)
                d["y"][year] = [round(sum(v) / len(v), 1) if len(v) >= 30 else None, exc] + ([1] if partial else [])
            d["m"] = dict(sorted(d["m"].items()))
            d["y"] = dict(sorted(d["y"].items()))
        if verified:
            data["verifiedTo"] = verified   # for the note under the charts
        with open(os.path.join(out_dir, f"{code}.json"), "w") as f:
            json.dump(data, f, separators=(",", ":"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=int, default=31)
    ap.add_argument("--archive", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "archive", "daily"),
                    help="folder with the committed daily averages")
    ap.add_argument("--archive-from", help="YYYY-MM-DD: also download hours back to this date to backfill the daily archive")
    args = ap.parse_args()

    os.makedirs(args.raw, exist_ok=True)
    here = os.path.dirname(os.path.abspath(__file__))
    site_src = os.path.join(here, "..", "site")
    if os.path.exists(args.out):
        shutil.rmtree(args.out)
    shutil.copytree(site_src, args.out)
    data_dir = os.path.join(args.out, "data")
    hist_dir = os.path.join(data_dir, "history")
    os.makedirs(hist_dir, exist_ok=True)

    meta = json.loads(fetch(METADATA_URL))
    stations, series = load_stations(meta)

    # Which hours to cover: from (now - days) up to the current hour.
    now = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = now - dt.timedelta(days=args.days)
    hours = []
    h = start
    while h <= now:
        hours.append(h)
        h += dt.timedelta(hours=1)

    # The typical day needs a longer window than the charts.
    typical_start = min(start, now - dt.timedelta(days=TYPICAL_DAYS))
    fetch_hours = [typical_start + dt.timedelta(hours=i) for i in range((start - typical_start) // dt.timedelta(hours=1))] + hours
    archive_start = start
    if args.archive_from:
        h = archive_start = dt.datetime.combine(dt.date.fromisoformat(args.archive_from), dt.time(), LOCAL_TZ).astimezone(dt.timezone.utc)
        h = min(h, typical_start)
        fetch_hours = []
        while h <= now:
            fetch_hours.append(h)
            h += dt.timedelta(hours=1)

    todo = []
    for h in fetch_hours:
        stamp = h.strftime("%Y%m%d%H")
        path = os.path.join(args.raw, f"{stamp}.csv")
        fresh = h >= now - dt.timedelta(hours=REFRESH_HOURS)
        if not os.path.exists(path) or fresh:
            todo.append((stamp, path))

    def download(item):
        stamp, path = item
        body = fetch(HOUR_URL.format(stamp=stamp))
        if body is not None:
            with open(path, "wb") as f:
                f.write(body)

    # A few parallel downloads; only the first run (empty cache) fetches the whole window.
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(download, todo))
    downloaded = len(todo)

    extra_stations, extra = load_extra_stations(args.raw, typical_start, {s["code"] for s in stations})
    stations += extra_stations

    # Daily averages for all complete days we have raw files for (ČHMÚ publishes ~30 min after the hour).
    archive = update_daily_archive(args.archive, args.raw, series, extra, archive_start, now - dt.timedelta(hours=2))
    write_daily_site(archive, os.path.join(data_dir, "daily"), now.astimezone(LOCAL_TZ).date())
    write_longterm_site(os.path.join(os.path.dirname(os.path.abspath(args.archive)), "longterm"), archive,
                        os.path.join(data_dir, "longterm"), now.astimezone(LOCAL_TZ).date())

    # Merge everything into {station: {comp: {hour_index: value}}}.
    index = {h: i for i, h in enumerate(hours)}
    data = {}

    def add(reg, hour, value):
        s = series.get(reg)
        i = index.get(hour)
        if s is None or i is None:
            return
        code, comp, _ = s
        data.setdefault(code, {}).setdefault(comp, {})[i] = value

    measured = []
    for h in fetch_hours:
        path = os.path.join(args.raw, h.strftime("%Y%m%d%H") + ".csv")
        if os.path.exists(path):
            with open(path, encoding="utf-8-sig") as f:
                for reg, hour, value in parse_csv(f.read()):
                    add(reg, hour, value)
                    if reg in series:
                        measured.append((*series[reg][:2], hour, value))
    # Drop raw files older than the window so the cache does not grow forever.
    oldest = typical_start.strftime("%Y%m%d%H")
    for name in os.listdir(args.raw):
        if name.endswith(".csv") and name[:-4] < oldest:
            os.remove(os.path.join(args.raw, name))

    # The "now" file sometimes has the newest hour before its own hourly file exists.
    now_body = fetch(NOW_URL)
    if now_body:
        for row in parse_csv(now_body.decode("utf-8-sig")):
            add(*row)

    measured += [(code, comp, h, v) for code, comps in extra.items() for comp, by_hour in comps.items() for h, v in by_hour.items()]
    hourly_dir = os.path.join(os.path.dirname(os.path.abspath(args.archive)), "hourly")
    update_hourly_archive(hourly_dir, measured, fetch_hours[0], now)
    recent = (v for v in measured if v[2] >= typical_start)
    write_typical_site(itertools.chain(recent, earlier_seasons(hourly_dir, now)), os.path.join(data_dir, "typical"), now)

    for code, comps in extra.items():
        data[code] = {comp: {index[h]: v for h, v in by_hour.items() if h in index} for comp, by_hour in comps.items()}

    latest = {}
    for st in stations:
        code = st["code"]
        comps = data.get(code, {})
        out = {}
        for comp in st["comps"]:
            vals = comps.get(comp, {})
            out[comp] = [vals.get(i) for i in range(len(hours))]
            if comp in NOISE_COMPONENTS:
                r = lag1_correlation(out[comp][-NOISE_WINDOW_HOURS:])
                if r is not None and r < NOISE_MIN_CORRELATION:
                    st.setdefault("noisy", []).append(comp)
            if vals:
                last = max(vals)
                latest.setdefault(code, {})[comp] = {
                    "v": vals[last],
                    "t": hours[last].strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
        with open(os.path.join(hist_dir, f"{code}.json"), "w") as f:
            json.dump({
                "start": hours[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
                "stepHours": 1,
                "series": out,
            }, f, separators=(",", ":"))

    generated = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(os.path.join(data_dir, "stations.json"), "w") as f:
        # series: idRegistration -> [station code, component], so the page can read the raw
        # ČHMÚ CSV it gets live through the Cloudflare Worker.
        json.dump({"generated": generated, "stations": stations,
                   "series": {str(k): [v[0], v[1]] for k, v in series.items()}}, f,
                  ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(data_dir, "latest.json"), "w") as f:
        json.dump({"generated": generated, "latest": latest}, f, separators=(",", ":"))

    # The averages are an extra: without them the page shows only the sensors' live values.
    try:
        build_community(os.path.join(data_dir, "community.json"))
    except Exception as e:
        print(f"community averages skipped: {e!r}", file=sys.stderr)

    # The outlook is an extra: without it the page just doesn't show that part.
    try:
        import aladin
        aladin.write_outlook(args.raw, os.path.join(data_dir, "outlook.json"), stations,
                             os.path.join(os.path.dirname(os.path.abspath(args.archive)), "forecast"))
    except Exception as e:
        print(f"outlook skipped: {e!r}", file=sys.stderr)

    print(f"stations: {len(stations)}, hours: {len(hours)}, downloaded: {downloaded}, "
          f"stations with data: {len(latest)}", file=sys.stderr)


if __name__ == "__main__":
    main()
