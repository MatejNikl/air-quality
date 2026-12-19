#!/usr/bin/env python3
"""Download ČHMÚ hourly air quality open data and build the static JSON files
the web page reads.

Source: https://opendata.chmi.cz/air_quality/ (CC BY 4.0, Czech Hydrometeorological Institute)

Usage: python3 scripts/build.py --raw raw --out _site [--days 31]

--raw  folder where downloaded hourly CSV files are kept between runs (cached in CI),
       so each run only downloads the hours it does not have yet.
--out  site folder; static files from ./site are copied there and data/ is written into it.
"""

import argparse
import concurrent.futures
import csv
import datetime as dt
import io
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request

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

COMMUNITY_URL = "https://data.sensor.community/static/v2/data.{period}.json"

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
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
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


def build_community(path):
    """Write 1 h and 24 h PM averages of outdoor sensor.community sensors in Czechia.

    The page fetches the live 5-minute values itself (that API allows browser access);
    the averages only exist in large worldwide files, so they are cut down here.
    """
    sensors = {}
    for period in ("1h", "24h"):
        try:
            body = fetch(COMMUNITY_URL.format(period=period))
        except RuntimeError as e:
            print(f"community {period}: {e}", file=sys.stderr)
            continue
        for r in json.loads(body or b"[]"):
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
    generated = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(path, "w") as f:
        json.dump({"generated": generated, "sensors": sensors}, f, separators=(",", ":"))
    print(f"community sensors: {len(sensors)}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=int, default=31)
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

    todo = []
    for h in hours:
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

    # Drop raw files older than the window so the cache does not grow forever.
    oldest = start.strftime("%Y%m%d%H")
    for name in os.listdir(args.raw):
        if name.endswith(".csv") and name[:-4] < oldest:
            os.remove(os.path.join(args.raw, name))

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

    for h in hours:
        path = os.path.join(args.raw, h.strftime("%Y%m%d%H") + ".csv")
        if os.path.exists(path):
            with open(path, encoding="utf-8-sig") as f:
                for row in parse_csv(f.read()):
                    add(*row)
    # The "now" file sometimes has the newest hour before its own hourly file exists.
    now_body = fetch(NOW_URL)
    if now_body:
        for row in parse_csv(now_body.decode("utf-8-sig")):
            add(*row)

    units = {comp: unit for _, comp, unit in series.values()}
    latest = {}
    for st in stations:
        code = st["code"]
        comps = data.get(code, {})
        out = {}
        for comp in st["comps"]:
            vals = comps.get(comp, {})
            out[comp] = [vals.get(i) for i in range(len(hours))]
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
        json.dump({"generated": generated, "units": units, "stations": stations,
                   "series": {str(k): [v[0], v[1]] for k, v in series.items()}}, f,
                  ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(data_dir, "latest.json"), "w") as f:
        json.dump({"generated": generated, "latest": latest}, f, separators=(",", ":"))

    build_community(os.path.join(data_dir, "community.json"))

    print(f"stations: {len(stations)}, hours: {len(hours)}, downloaded: {downloaded}, "
          f"stations with data: {len(latest)}", file=sys.stderr)


if __name__ == "__main__":
    main()
