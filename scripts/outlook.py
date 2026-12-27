"""What the page needs for its outlook: the fitted model, and for each station the weather and the usual level around it."""

import datetime as dt
import json
import math
import os
import shutil

import aladin
import build
import openmeteo

PAST_HOURS = 60   # wind before the run's start that the page gets too: it needs the last 48 h before the newest reading
# Pollutants whose outlook also looks at the stations around: the nearest MAX_NEAR within NEAR_KM.
NEARBY = ["PM2_5", "PM10"]
MAX_NEAR, NEAR_KM = 8, 100
# Hours around the build that the page gets the mixing and the nearby stations' usual level for. The next build may take
# several hours; past the end, the page does without.
MIXING_HOURS = range(-30, 48)
USUAL_HOURS = range(-3, 21)
MIXING_KEPT = 48   # hours of each mixing forecast saved for checking the outlook later
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def nearest(station, stations):
    """Codes of the stations around the given one that its outlook looks at, nearest first."""
    distance = lambda st: math.hypot((st["lat"] - station["lat"]) * 111, (st["lon"] - station["lon"]) * 71)
    around = sorted((distance(st), st["code"]) for st in stations if st["code"] != station["code"])
    return [code for km, code in around if km <= NEAR_KM][:MAX_NEAR]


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


def usual_values(typical, comp, hours):
    """The usual value (data/typical) at each hour, or None."""
    lines = typical["series"][comp]
    local = [h.astimezone(build.LOCAL_TZ) for h in hours]
    return [(lines.get("free" if build.is_free_day(t.date()) else "weekday") or [None] * 24)[t.hour] for t in local]


def keep(path, data):
    """Save data at path unless it is there already. "saved": from when on the page used it."""
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"saved": dt.datetime.now(dt.timezone.utc).strftime(STAMP), **data}, f, separators=(",", ":"))
            f.write("\n")


def write_outlook(raw_dir, data_dir, stations, archive_dir, now):
    """Write the fitted model to model.json and each station's forecast to forecast/<station>.json in data_dir.

    Every weather forecast the page used is also saved in archive_dir (committed), because nobody else keeps them for long
    and they are needed for the wind of the past days and to check later how good the outlook was."""
    run = aladin.load_run(raw_dir, stations)
    start = dt.datetime.strptime(run["run"] + "+0000", "%Y%m%d%H%z")
    keep(os.path.join(archive_dir, "forecast", run["run"] + ".json"), run)
    past = past_wind(os.path.join(archive_dir, "forecast"), run["run"])
    out = {code: {"start": start.strftime(STAMP), **st, "past": past.get(code, [])} for code, st in run["stations"].items()}

    hours_from = lambda first, hours: [first + dt.timedelta(hours=h) for h in hours]
    mixing = openmeteo.load_mixing(raw_dir, run["run"], stations)
    if mixing:
        mixing_start = dt.datetime.fromisoformat(mixing["start"].replace("Z", "+00:00"))

        def part(hours):
            at = [round((h - mixing_start).total_seconds() / 3600) for h in hours]
            return {"start": hours[0].strftime(STAMP), "stations": {
                code: [v[i] if 0 <= i < len(v) else None for i in at] for code, v in mixing["stations"].items()}}

        if mixing["run"] == run["run"]:
            keep(os.path.join(archive_dir, "mixing", run["run"] + ".json"), part(hours_from(start, range(MIXING_KEPT))))
        page = part(hours_from(now, MIXING_HOURS))
        for code in out.keys() & page["stations"].keys():   # an older forecast may lack a new station
            values = page["stations"][code]
            out[code]["mix"] = {"start": page["start"], "values": values}

    typical = {}
    for st in stations:
        path = os.path.join(data_dir, "typical", st["code"] + ".json")
        if not st.get("extra") and os.path.exists(path):   # the page may not have the extra stations' newest values yet
            with open(path) as f:
                typical[st["code"]] = json.load(f)
    hours = hours_from(now, USUAL_HOURS)
    for comp in NEARBY:
        usable = [st for st in stations if comp in typical.get(st["code"], {"series": {}})["series"]]
        usual = {st["code"]: usual_values(typical[st["code"]], comp, hours) for st in usable}
        for st in stations:
            if comp in st["comps"] and st["code"] in out:
                near = out[st["code"]].setdefault("near", {"start": hours[0].strftime(STAMP)})
                near[comp] = {code: usual[code] for code in nearest(st, usable)}

    out_dir = os.path.join(data_dir, "forecast")
    os.makedirs(out_dir, exist_ok=True)
    for code, station in out.items():
        with open(os.path.join(out_dir, code + ".json"), "w") as f:
            json.dump(station, f, separators=(",", ":"))
    shutil.copy(os.path.join(os.path.dirname(os.path.abspath(__file__)), "outlook_model.json"),
                os.path.join(data_dir, "model.json"))
