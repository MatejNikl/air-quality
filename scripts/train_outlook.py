#!/usr/bin/env python3
"""Fit the "rise / fall / no clear change" outlook model and write scripts/outlook_model.json.

Run by hand (needs numpy), e.g. once a year or after changing the features:
    python3 scripts/train_outlook.py --raw raw-year --wind wind-year

--raw   folder with a long run of hourly air quality CSVs (scripts/build.py --archive-from downloads them)
--wind  folder for ČHMÚ's measured 10-minute wind, downloaded here if missing

For every lead time h (1-24 hours) a linear regression predicts how far ln(value + OFFSET) will be from its
usual level at that hour (mean of the previous 30 days), from:
    1, anomaly now (last 3 h), anomaly over the last 24 h,
    ln(wind + 0.5) now (last 3 h), at t+h, and averaged over the last min(h, 6) hours before t+h
All stations are pooled. The page applies the same formula with ČHMÚ's forecast wind (outlookFor in index.html).
"""

import argparse
import concurrent.futures
import json
import os

import numpy as np

import build

WIND_URL = "https://opendata.chmi.cz/meteorology/climate/recent/data/10min/"
WIND_META_URL = "https://opendata.chmi.cz/meteorology/climate/recent/metadata/meta1-{day}.json"
WIND_STATIONS = ["11414", "11450", "11502", "11518", "11519", "11520", "11546", "11567", "11603",
                 "11652", "11698", "11710", "11723", "11782"]
MAX_WIND_KM = 30
OFFSET, LEADS = 2, 24
# A change counts only if it is at least this many µg/m³ and 25 % of the current value.
MIN_CHANGE = {"NO2": 5, "PM2_5": 3, "PM10": 5}
HOUR = np.timedelta64(1, "h")


def load_air(raw, series):
    names = sorted(n[:-4] for n in os.listdir(raw) if n.endswith(".csv"))
    to64 = lambda s: np.datetime64(f"{s[:4]}-{s[4:6]}-{s[6:8]}T{s[8:10]}", "h")
    t0 = to64(names[0])
    n = int((to64(names[-1]) - t0) / HOUR) + 1
    air = {}
    for name in names:
        with open(os.path.join(raw, name + ".csv"), encoding="utf-8-sig") as f:
            for reg, hour, v in build.parse_csv(f.read()):
                s = series.get(reg)
                i = int((np.datetime64(hour.replace(tzinfo=None), "h") - t0) / HOUR)
                if s and s[1] in MIN_CHANGE and 0 <= i < n:
                    air.setdefault((s[0], s[1]), np.full(n, np.nan))[i] = v
    return t0, n, air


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


def features(value, wind):
    """Return usual level per hour and the predictors for each lead (list of arrays n x 6)."""
    x, w = np.log(np.maximum(value, 0) + OFFSET), np.log(wind + 0.5)
    usual = mean_of([shift(x, -24 * d) for d in range(1, 31)], 15)
    anomaly = x - usual
    a3 = mean_of([shift(anomaly, -k) for k in range(3)], 2)
    a24 = mean_of([shift(anomaly, -k) for k in range(24)], 16)
    w3 = mean_of([shift(w, -k) for k in range(3)], 1)
    rows = [np.column_stack([np.ones(len(x)), a3, a24, w3, shift(w, h),
                             mean_of([shift(w, h - k) for k in range(min(h, 6))], 1)])
            for h in range(1, LEADS + 1)]
    return x, usual, rows


def fit(xs, ys):
    x, y = np.vstack(xs), np.concatenate(ys)
    ok = np.isfinite(x).all(1) & np.isfinite(y)
    return np.linalg.lstsq(x[ok], y[ok], rcond=None)[0]


def night_leads(hour):
    """Leads covering the coming night 22-06 (or the rest of it) for a local start hour."""
    return range(22 - hour, 30 - hour) if 5 <= hour < 22 else range(1, (30 - hour) % 24)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True)
    ap.add_argument("--wind", required=True)
    ap.add_argument("--meta-day", required=True, help="YYYYMMDD of a recent day, for wind station positions")
    args = ap.parse_args()

    stations, series = build.load_stations(json.loads(build.fetch(build.METADATA_URL)))
    t0, n, air = load_air(args.raw, series)
    wind = load_wind(args.wind, t0, n)
    rows = json.loads(build.fetch(WIND_META_URL.format(day=args.meta_day)))["data"]["data"]["values"]
    place = {r[0][-5:]: (r[4], r[3]) for r in rows}
    near = {}
    for st in stations:
        d, s = min((np.hypot((st["lat"] - place[s][0]) * 111, (st["lon"] - place[s][1]) * 71), s) for s in wind)
        if d <= MAX_WIND_KM:
            near[st["code"]] = s

    utc = [build.dt.datetime.fromisoformat(str(t0 + i * HOUR) + ":00+00:00") for i in range(n)]
    hour = np.array([t.astimezone(build.LOCAL_TZ).hour for t in utc])
    fold = np.arange(n) // 168 % 5   # whole weeks are held out together
    model = {"offset": OFFSET, "minChange": MIN_CHANGE, "coef": {}}
    for comp, least in MIN_CHANGE.items():
        data = [(v, *features(v, wind[near[code]])) for (code, c), v in air.items()
                if c == comp and code in near and np.isfinite(v).sum() > n / 2]
        target = [[shift(x - usual, h) for h in range(1, LEADS + 1)] for _, x, usual, _ in data]
        coef = np.array([fit([d[3][h] for d in data], [y[h] for y in target]) for h in range(LEADS)])
        model["coef"][comp] = coef.round(3).tolist()

        # Check on weeks the fit has not seen: coming night's average against the value now.
        held = [np.array([fit([d[3][h][fold != f] for d in data], [y[h][fold != f] for y in target])
                          for h in range(LEADS)]) for f in range(5)]
        for label, hours in (("9-20", range(9, 21)), ("21-23", range(21, 24))):
            hit, stay, said, base = [], [], [], 0
            for value, x, usual, rows_ in data:
                now = mean_of([shift(value, -k) for k in range(3)], 2)
                pred = np.array([np.exp(np.einsum("ij,ij->i", rows_[h], np.array([held[f][h] for f in range(5)])[fold])
                                        + shift(usual, h + 1)) - OFFSET for h in range(LEADS)])
                future = np.array([shift(value, h + 1) for h in range(LEADS)])
                for hr in hours:
                    leads = [h - 1 for h in night_leads(hr)]
                    at = hour == hr
                    p, o = mean_of(pred[leads][:, at], 1), mean_of(future[leads][:, at], len(leads) * .7)
                    limit = np.maximum(least, .25 * now[at])
                    ok = np.isfinite(p) & np.isfinite(o) & np.isfinite(now[at])
                    side = lambda z: np.where(np.abs(z) > limit, np.sign(z), 0)[ok]
                    P, T = side(p - now[at]), side(o - now[at])
                    hit += list(P == T)
                    stay += list(T == 0)
                    said += list((P == T)[P != 0])
            print(f"{comp:6} {len(data)} stations, at {label} h: right {np.mean(hit):.0%} "
                  f"(always 'no change' {np.mean(stay):.0%}); when a change was predicted {np.mean(said):.0%} of {len(said)}")

    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "outlook_model.json")
    with open(path, "w") as f:
        json.dump(model, f, separators=(",", ":"))
        f.write("\n")


if __name__ == "__main__":
    main()
