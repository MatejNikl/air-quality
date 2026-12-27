"""Wind and ventilation forecast at the stations, from ČHMÚ's ALADIN weather model (open data).

The ventilation index (m²/s) is the depth of the mixed layer times the mean wind in it: how well the
air near the ground gets diluted. Needs the eccodes package to read the GRIB files.
"""

import bz2
import concurrent.futures
import datetime as dt
import json
import os
import re
import sys
import tempfile

import build

BASE = "https://opendata.chmi.cz/meteorology/weather/nwp_aladin/CZ_1km/"
FILE_URL = BASE + "{hh}/ALADCZ1K4opendata_{run}_{field}.grb.bz2"
FIELDS = {"wind": "CLSWIND_SPEED", "vent": "CLPVEIND_MOD_XFU"}
PAST_HOURS = 60   # wind before the run's start that the page gets too: it needs the last 48 h before the newest reading
BOX = 3   # average over (2 * BOX + 1)² grid points, ~7 km: single points are too noisy


def newest_run():
    """Return 'YYYYMMDDHH' of the newest model run with all needed files."""
    runs = []
    for hh in ("00", "06", "12", "18"):
        names = (build.fetch(f"{BASE}{hh}/") or b"").decode()
        found = [set(re.findall(rf'href="ALADCZ1K4opendata_(\d{{10}})_{f}\.grb\.bz2"', names)) for f in FIELDS.values()]
        runs += set.intersection(*found)
    return max(runs) if runs else None


def read_field(body, stations):
    """Return {station code: [value per forecast hour]}, one list entry per hour from the run's start."""
    import eccodes
    import numpy as np

    out = {st["code"]: [] for st in stations}
    with tempfile.TemporaryFile() as f:
        f.write(bz2.decompress(body))
        f.seek(0)
        step = 0
        while (g := eccodes.codes_grib_new_from_file(f)) is not None:
            get = lambda k: eccodes.codes_get(g, k)
            if get("endStep") != step:
                raise ValueError(f"expected forecast hour {step}, got {get('endStep')}")
            grid = eccodes.codes_get_array(g, "values").reshape(get("Nj"), get("Ni"))
            lat0, lon0 = get("latitudeOfFirstGridPointInDegrees"), get("longitudeOfFirstGridPointInDegrees")
            dlat, dlon = get("jDirectionIncrementInDegrees"), get("iDirectionIncrementInDegrees")
            for st in stations:
                j, i = round((st["lat"] - lat0) / dlat), round((st["lon"] - lon0) / dlon)
                box = grid[max(0, j - BOX):j + BOX + 1, max(0, i - BOX):i + BOX + 1]
                out[st["code"]].append(float(np.mean(box)) if box.size else None)
            eccodes.codes_release(g)
            step += 1
    return out


def read_run(run, stations):
    with concurrent.futures.ThreadPoolExecutor() as pool:   # ~15 MB each, ČHMÚ's server can be slow
        bodies = pool.map(lambda f: build.fetch(FILE_URL.format(hh=run[8:], run=run, field=f)), FIELDS.values())
        wind, vent = [read_field(body, stations) for body in bodies]
    tidy = lambda values, digits: [None if v is None else round(v, digits) for v in values]
    return {"run": run, "stations": {code: {"wind": tidy(wind[code], 1), "vent": tidy(vent[code], None)} for code in wind}}


def past_wind(keep_dir, run):
    """Return {station code: [wind for each of the PAST_HOURS before the run]}, each hour from the newest run covering it."""
    start = dt.datetime.strptime(run, "%Y%m%d%H")
    out = {}
    for name in sorted(os.listdir(keep_dir)):   # oldest first, so newer runs overwrite
        i0 = PAST_HOURS + round((dt.datetime.strptime(name[:10], "%Y%m%d%H") - start).total_seconds() / 3600)
        if not -72 <= i0 < PAST_HOURS:
            continue
        with open(os.path.join(keep_dir, name)) as f:
            for code, st in json.load(f)["stations"].items():
                past = out.setdefault(code, [None] * PAST_HOURS)
                for i, v in enumerate(st["wind"], i0):
                    if 0 <= i < PAST_HOURS:
                        past[i] = v
    return out


def write_outlook(raw_dir, path, stations, keep_dir):
    """Write the fitted model to path and each station's forecast to forecast/<station>.json next to it.

    The newest run is kept in raw_dir between builds.

    Every run the page used is also saved in keep_dir (committed), because ČHMÚ deletes them after about 3 days
    and they are needed for the wind of the past days and to check later how good the outlook was."""
    cache = os.path.join(raw_dir, "aladin.json")
    data = None
    if os.path.exists(cache):
        with open(cache) as f:
            data = json.load(f)
    try:
        run = newest_run()
        if run and (data is None or data["run"] != run or set(data["stations"]) != {s["code"] for s in stations}):
            data = read_run(run, stations)
            with open(cache, "w") as f:
                json.dump(data, f, separators=(",", ":"))
    except Exception as e:
        if data is None:
            raise
        print(f"keeping the earlier ALADIN run {data['run']}: {e!r}", file=sys.stderr)   # each run covers 72 hours
    if data is None:
        raise RuntimeError("no ALADIN run available")
    kept = os.path.join(keep_dir, data["run"] + ".json")
    if not os.path.exists(kept):
        os.makedirs(keep_dir, exist_ok=True)
        with open(kept, "w") as f:   # "saved": from when on the page showed this run
            json.dump({"saved": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **data}, f, separators=(",", ":"))
            f.write("\n")
    start = dt.datetime.strptime(data["run"], "%Y%m%d%H").strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "outlook_model.json")) as f:
        model = json.load(f)
    past = past_wind(keep_dir, data["run"])
    out_dir = os.path.join(os.path.dirname(path), "forecast")
    os.makedirs(out_dir, exist_ok=True)
    for code, st in data["stations"].items():
        with open(os.path.join(out_dir, code + ".json"), "w") as f:
            json.dump({"start": start, **st, "past": past.get(code, [])}, f, separators=(",", ":"))
    with open(path, "w") as f:
        json.dump(model, f, separators=(",", ":"))
