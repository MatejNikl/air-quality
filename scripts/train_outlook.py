#!/usr/bin/env python3
"""Fit the model behind the page's forecasts and write scripts/outlook_model.json.

Run by hand (needs numpy), e.g. once a year or after changing the features:
    python3 scripts/train_outlook.py --wind wind-year --mixing mixing-year.csv --meta-day 20261220

--wind    folder for ČHMÚ's measured 10-minute wind, downloaded here if missing
--mixing  file for a year of Open-Meteo's archived forecasts at the wind stations, downloaded here if missing

For every lead time h (1-24 hours) a linear regression predicts how far ln(value + OFFSET) will be from the page's
usual line (typical day in build.py), from:
    1, anomaly now (last 3 h), in the newest hour, and over the last 24 h,
    ln(wind + 0.5) now (last 3 h), over the last 48 h, at t+h, and averaged over the last min(h, 6) hours before t+h
These weights are "coef" in the model. "full" adds further inputs behind them (see more_features): how well the air mixes,
darkness, the time of day and, for PM, the stations nearby and the station's other pollutants. The page uses "coef" when
Open-Meteo's forecast is missing.
All stations are pooled, using the last year of the saved months. The page applies the same formula with ČHMÚ's forecast
wind (expectedHours in index.html): the first 6 hours are the "expected" line of the 24 h charts, and the average of the
night hours decides between "rise", "fall" and "no clear change" in the outlook.
"""

import argparse
import concurrent.futures
import csv
import json
import lzma
import os

import numpy as np

import build
import openmeteo
import outlook

WIND_URL = "https://opendata.chmi.cz/meteorology/climate/recent/data/10min/"
WIND_META_URL = "https://opendata.chmi.cz/meteorology/climate/recent/metadata/meta1-{day}.json"
WIND_STATIONS = ["11414", "11450", "11502", "11518", "11519", "11520", "11546", "11567", "11603",
                 "11652", "11698", "11710", "11723", "11782"]
MAX_WIND_KM = 30
MIXING_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"
OFFSET, LEADS = 2, 24
# A change counts only if it is at least this many µg/m³ and 25 % of the current value.
MIN_CHANGE = {"NO2": 5, "PM2_5": 3, "PM10": 5}
HOUR = np.timedelta64(1, "h")
# O3 is left out: beyond a few hours its forecast is hardly better than the usual line.
EXPECTED = ["NO2", "NOx", "PM2_5", "PM10"]


def load_wind(folder, t0, n):
    """Hourly mean wind speed per synoptic station."""
    os.makedirs(folder, exist_ok=True)
    months = sorted({str(t0 + i * HOUR)[:7] for i in range(0, n, 24)})
    out = {}

    def one(job):
        station, month = job
        path = os.path.join(folder, f"{station}-{month}.json")
        if not os.path.exists(path):
            body = build.fetch(f"{WIND_URL}{month[5:]}/10m-0-20000-0-{station}-{month.replace('-', '')}.json")
            if body is None:  # ČHMÚ publishes a month after it ends
                return
            with open(path, "wb") as f:
                f.write(body)
        total, count = np.zeros(n), np.zeros(n)
        with open(path) as f:
            for _, element, when, value, *_ in json.load(f)["data"]["data"]["values"]:
                if element == "Fprum" and value != "":
                    i = int((np.datetime64(when[:13], "h") - t0) / HOUR)
                    if 0 <= i < n:
                        total[i] += value
                        count[i] += 1
        with np.errstate(invalid="ignore"):
            return station, total / count

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for res in pool.map(one, [(s, m) for s in WIND_STATIONS for m in months]):
            if res:
                old = out.get(res[0])
                out[res[0]] = res[1] if old is None else np.where(np.isnan(old), res[1], old)
    return out


def load_mixing(path, place, t0, n):
    """Hourly mixing (m²/s) per synoptic station, from Open-Meteo's archived forecasts."""
    if not os.path.exists(path):
        body = build.fetch(openmeteo.query(MIXING_URL, [place[s] for s in WIND_STATIONS], format="csv",
                                           start_date=str(t0)[:10], end_date=str(t0 + (n - 1) * HOUR)[:10]))
        with open(path, "wb") as f:
            f.write(body)
    out = {s: np.full(n, np.nan) for s in WIND_STATIONS}
    with open(path, encoding="utf-8-sig") as f:
        header = None
        for row in csv.reader(f):   # a table of the places comes first, then the hours
            if row and row[0] == "location_id":
                header = [name.split(" (")[0] for name in row]
            elif row and "time" in header:
                r = dict(zip(header, row))
                i = int((np.datetime64(r["time"], "h") - t0) / HOUR)
                if 0 <= i < n:
                    out[WIND_STATIONS[int(r["location_id"])]][i] = openmeteo.mixing(
                        *(float(r[name] or "nan") for name in openmeteo.FIELDS))
    return out


def shift(x, k):
    """x moved k hours back in time (k > 0: the value k hours later)."""
    out = np.full(len(x), np.nan)
    if k > 0:
        out[:-k] = x[k:]
    elif k < 0:
        out[-k:] = x[:k]
    else:
        out[:] = x
    return out


def mean_of(parts, need):
    a = np.array(parts)
    ok = np.isfinite(a)
    with np.errstate(invalid="ignore"):
        return np.where(ok.sum(0) >= need, np.where(ok, a, 0).sum(0) / ok.sum(0), np.nan)


def features(value, usual, wind):
    """Return ln(value) and ln(usual) per hour, and the predictors for each lead (list of arrays n x 8)."""
    x, level, w = np.log(np.maximum(value, 0) + OFFSET), np.log(np.maximum(usual, 0) + OFFSET), np.log(wind + 0.5)
    anomaly = x - level
    a3 = mean_of([shift(anomaly, -k) for k in range(3)], 2)
    newest = np.where(np.isfinite(anomaly), anomaly, shift(anomaly, -1))   # one of the two is there whenever a3 is
    a24 = mean_of([shift(anomaly, -k) for k in range(24)], 16)
    w3 = mean_of([shift(w, -k) for k in range(3)], 1)
    w48 = mean_of([shift(w, -k) for k in range(48)], 29)
    rows = [np.column_stack([np.ones(len(x)), a3, newest, a24, w3, w48, shift(w, h),
                             mean_of([shift(w, h - k) for k in range(min(h, 6))], 1)])
            for h in range(1, LEADS + 1)]
    return x, level, rows


def darkness(lat, lon, t0, n):
    """0 with the sun more than 10° above the horizon, 1 from 5° below it, in between linear; at the middle of each hour."""
    t = t0 + np.arange(n) * HOUR
    day = (t.astype("datetime64[D]") - t.astype("datetime64[Y]")).astype(int)
    tilt = np.radians(-23.44 * np.cos(2 * np.pi * (day + 10) / 365))
    turn, lat = np.radians((t.astype(int) % 24 + 0.5 + lon / 15 - 12) * 15), np.radians(lat)
    height = np.degrees(np.arcsin(np.sin(lat) * np.sin(tilt) + np.cos(lat) * np.cos(tilt) * np.cos(turn)))
    return np.clip((10 - height) / 15, 0, 1)


def more_features(wind, mixing, dark, hour, others):
    """The further predictors for each lead: ln(mixing + 50) now (last 3 h), over the last 24 h, at t+h and averaged over
    the last min(h, 6) hours before t+h; darkness at t+h, alone and times the mixing and wind then; the local hour of t+h
    as two waves; and "others", which don't depend on the lead."""
    w, m = np.log(wind + 0.5), np.log(mixing + 50)
    m3 = mean_of([shift(m, -k) for k in range(3)], 1)
    m24 = mean_of([shift(m, -k) for k in range(24)], 16)
    rows = []
    for h in range(1, LEADS + 1):
        d, angle = shift(dark, h), 2 * np.pi * shift(hour.astype(float), h) / 24
        rows.append(np.column_stack([m3, m24, shift(m, h), mean_of([shift(m, h - k) for k in range(min(h, 6))], 1),
                                     d, d * shift(m, h), d * shift(w, h),
                                     np.sin(angle), np.cos(angle), np.sin(2 * angle), np.cos(2 * angle), *others]))
    return rows


def fit(xs, ys):
    x, y = np.vstack(xs), np.concatenate(ys)
    ok = np.isfinite(x).all(1) & np.isfinite(y)
    return np.linalg.lstsq(x[ok], y[ok], rcond=None)[0]


def night_leads(hour):
    """Leads covering the coming night 22-06 (or the rest of it) for a local start hour."""
    return range(22 - hour, 30 - hour) if 5 <= hour < 22 else range(1, (30 - hour) % 24)


def load_hourly(folder):
    """The saved months (archive/hourly) as {(station, comp): values}, with the UTC time of the first one."""
    names = sorted(os.listdir(folder))
    t0 = np.datetime64(names[0][:7] + "-01T00", "h")
    end = (np.datetime64(names[-1][:7], "M") + np.timedelta64(1, "M")).astype("datetime64[h]")
    n = int((end - t0) / HOUR)
    out = {}
    for name in names:
        i = int((np.datetime64(name[:7] + "-01T00", "h") - t0) / HOUR)
        with lzma.open(os.path.join(folder, name), "rt") as f:
            for code, comps in json.load(f).items():
                for comp in EXPECTED:
                    if comp in comps:
                        vals = np.array(comps[comp], dtype=float)
                        out.setdefault((code, comp), np.full(n, np.nan))[i:i + len(vals)] = vals
    return t0, out


def usual_line(values, days, hours, free, first_day):
    """The page's usual value for every hour from first_day on, recomputed weekly from what was known by then."""
    table = np.full((days[-1] + 1, 24), np.nan)
    table[days, hours] = values
    out = np.full(len(values), np.nan)
    half = build.TYPICAL_HALF_SEASON
    for day in range(first_day, len(table), 7):
        window = [np.arange(day - build.TYPICAL_DAYS, day)]
        for years in range(1, build.TYPICAL_YEARS + 1):
            middle = day + 3 - round(365.25 * years)
            window.append(np.arange(middle - half, middle + half))
        window = np.concatenate(window)
        window = window[(window >= 0) & (window < len(table))]
        line = {}
        for kind, is_free in (("weekday", False), ("free", True)):
            part = np.sort(table[window[free[window] == is_free]], axis=0)   # missing values go last
            count = np.isfinite(part).sum(0)
            line[is_free] = [part[c // 10:c - c // 10, h].mean() if c >= build.TYPICAL_MIN_DAYS[kind] else np.nan
                             for h, c in enumerate(count)]
        at = np.flatnonzero((days >= day) & (days < day + 7))
        out[at] = [line[bool(free[d])][h] for d, h in zip(days[at], hours[at])]
    return out


def check_night(comp, data, predicted, hour):
    """Print how often "rise / fall / no clear change" for the coming night was right, against its measured average."""
    for label, hours in (("9-20", range(9, 21)), ("21-23", range(21, 24))):
        hit, stay, said = [], [], []
        for (value, *_), pred in zip(data, predicted):
            now = mean_of([shift(value, -k) for k in range(3)], 2)
            future = np.array([shift(value, h) for h in range(1, LEADS + 1)])
            for hr in hours:
                leads, at = [h - 1 for h in night_leads(hr)], hour == hr
                p, o = mean_of(pred[leads][:, at], 1), mean_of(future[leads][:, at], len(leads) * .7)
                limit = np.maximum(MIN_CHANGE[comp], .25 * now[at])
                ok = np.isfinite(p) & np.isfinite(o) & np.isfinite(now[at])
                side = lambda z: np.where(np.abs(z) > limit, np.sign(z), 0)[ok]
                P, T = side(p - now[at]), side(o - now[at])
                hit += list(P == T)
                stay += list(T == 0)
                said += list((P == T)[P != 0])
        print(f"  night, at {label} h: right {np.mean(hit):.0%} (always 'no change' {np.mean(stay):.0%}); "
              f"when a change was predicted {np.mean(said):.0%} of {len(said)}")


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser()
    ap.add_argument("--wind", required=True)
    ap.add_argument("--mixing", required=True)
    ap.add_argument("--meta-day", required=True, help="YYYYMMDD of a recent day, for wind station positions")
    ap.add_argument("--hourly", default=os.path.join(here, "..", "archive", "hourly"))
    args = ap.parse_args()

    t0, air = load_hourly(args.hourly)
    n = len(next(iter(air.values())))
    local = [build.dt.datetime.fromisoformat(str(t0 + i * HOUR) + ":00+00:00").astimezone(build.LOCAL_TZ) for i in range(n)]
    day0 = local[0].date()
    days, hours = np.array([(t.date() - day0).days for t in local]), np.array([t.hour for t in local])
    free = np.array([build.is_free_day(day0 + build.dt.timedelta(days=int(d))) for d in range(days[-1] + 1)])
    start = n - 365 * 24   # the years before only feed the usual line
    wind = load_wind(args.wind, t0 + start * HOUR, n - start)

    stations, _ = build.load_stations(json.loads(build.fetch(build.METADATA_URL)))
    rows = json.loads(build.fetch(WIND_META_URL.format(day=args.meta_day)))["data"]["data"]["values"]
    place = {r[0][-5:]: (r[4], r[3]) for r in rows}
    near = {}
    for st in stations:
        d, s = min((np.hypot((st["lat"] - place[s][0]) * 111, (st["lon"] - place[s][1]) * 71), s) for s in wind)
        if d <= MAX_WIND_KM:
            near[st["code"]] = s

    mixing = load_mixing(args.mixing, place, t0 + start * HOUR, n - start)

    fold = np.arange(n - start) // 168 % 5   # whole weeks are held out together
    where = {st["code"]: st for st in stations}
    data = {comp: {} for comp in EXPECTED}
    for (code, comp), v in air.items():
        if code in near and np.isfinite(v[start:]).sum() >= (n - start) / 2:
            usual = usual_line(v, days, hours, free, days[start])[start:]
            data[comp][code] = (v[start:], usual, *features(v[start:], usual, wind[near[code]]))

    model = {"offset": OFFSET, "minChange": MIN_CHANGE, "coef": {}, "full": {}}
    for comp in EXPECTED:
        full = {}
        for code, (v, usual, _, _, rows) in data[comp].items():
            st, others = where[code], []
            if comp in outlook.NEARBY:
                own = rows[0][:, 1]   # columns 1 and 2: the anomaly over the last 3 h and in the newest hour
                or_own = lambda a: np.where(np.isfinite(a), a, own)
                around = [data[comp][c][4][0][:, 2] for c in outlook.nearest(st, [where[c] for c in data[comp]])]
                others = [or_own(mean_of(around, 1)) if around else own]
                for c in EXPECTED:
                    if c != comp:
                        others.append(or_own(data[c][code][4][0][:, 1]) if code in data[c] else own)
            dark = darkness(st["lat"], st["lon"], t0 + start * HOUR, n - start)
            more = more_features(wind[near[code]], mixing[near[code]], dark, hours[start:], others)
            full[code] = [np.column_stack(pair) for pair in zip(rows, more)]
        for name, rows_of in (("coef", {code: d[4] for code, d in data[comp].items()}), ("full", full)):
            coef, report, predicted = [], [], np.full((len(full), LEADS, n - start), np.nan)
            for h in range(1, LEADS + 1):
                xs = [rows_of[code][h - 1] for code in full]
                ys = [shift(x - level, h) for _, _, x, level, _ in data[comp].values()]
                coef.append(fit(xs, ys).round(3).tolist())
                # the checks use weeks the fit has not seen
                held = np.array([fit([x[fold != f] for x in xs], [y[fold != f] for y in ys]) for f in range(5)])[fold]
                ratio = []
                for i, ((v, usual, _, level, _), x) in enumerate(zip(data[comp].values(), xs)):
                    p = predicted[i, h - 1] = np.exp((x * held).sum(1) + shift(level, h)) - OFFSET
                    u, o = shift(usual, h), shift(v, h)
                    ok = np.isfinite(p) & np.isfinite(o)
                    ratio.append(np.abs(p - o)[ok].mean() / np.abs(u - o)[ok].mean())
                report.append(f"{np.mean(ratio):.0%}")
            model[name][comp] = coef
            print(f"{comp} {name}, {len(full)} stations, error against the usual line 1-{LEADS} h ahead: {' '.join(report)}")
            if comp in MIN_CHANGE:
                check_night(comp, list(data[comp].values()), predicted, hours[start:])

    with open(os.path.join(here, "outlook_model.json"), "w") as f:
        json.dump(model, f, separators=(",", ":"))
        f.write("\n")


if __name__ == "__main__":
    main()
