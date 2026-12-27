"""Forecast of how well the air near the ground mixes, from Open-Meteo (CC BY 4.0, free for non-commercial use).

"Mixing" (m²/s) is the height of the mixed layer times the wind 80 m above the ground. ČHMÚ's ventilation index is a
similar number but about four times higher, and there is no archive of it to fit the outlook on, so the two can't be swapped.
"""

import json
import os
import sys
import urllib.parse

import build

URL = "https://api.open-meteo.com/v1/forecast"
FIELDS = ["boundary_layer_height", "wind_speed_80m"]


def query(url, places, **more):
    """Address of a request for the hourly FIELDS at places [(lat, lon)], in UTC and m/s."""
    lats, lons = zip(*places)
    return url + "?" + urllib.parse.urlencode({
        "latitude": ",".join(f"{v:.4f}" for v in lats), "longitude": ",".join(f"{v:.4f}" for v in lons),
        "hourly": ",".join(FIELDS), "wind_speed_unit": "ms", "timezone": "GMT", **more}, safe=",")


def mixing(height, wind):
    return height * max(wind, 0.3)


def read_mixing(stations):
    """Return {"start": first hour, "stations": {code: [mixing per hour]}} from 2 days ago to 3 days ahead."""
    # each place counts as one request against the free daily limit of 10,000
    body = build.fetch(query(URL, [(st["lat"], st["lon"]) for st in stations], past_days=2, forecast_days=4))
    places = json.loads(body)
    if len(places) != len(stations):
        raise ValueError(f"{len(places)} places instead of {len(stations)}")
    out = {}
    for st, place in zip(stations, places):
        hours = zip(*(place["hourly"][name] for name in FIELDS))
        out[st["code"]] = [None if None in pair else round(mixing(*pair)) for pair in hours]
    return {"start": places[0]["hourly"]["time"][0] + ":00Z", "stations": out}


def load_mixing(raw_dir, run, stations):
    """The mixing forecast fetched for this ALADIN run (so about four times a day), kept in raw_dir between builds.

    When Open-Meteo fails, the last one is used, or None; each reaches 3 days ahead."""
    cache = os.path.join(raw_dir, "open-meteo.json")
    data = None
    if os.path.exists(cache):
        with open(cache) as f:
            data = json.load(f)
    if data is None or data["run"] != run or set(data["stations"]) != {st["code"] for st in stations}:
        try:
            data = {"run": run, **read_mixing(stations)}
            with open(cache, "w") as f:
                json.dump(data, f, separators=(",", ":"))
        except Exception as e:   # the page then uses the formula without it
            print(f"Open-Meteo: ...{str(e)[-80:]}, using {'the one for run ' + data['run'] if data else 'none'}", file=sys.stderr)
    return data
