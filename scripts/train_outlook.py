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

"hourly" in the model is the same regression for the "expected" line of the 24 h charts (expectedValues in index.html):
the next EXPECTED_LEADS hours, with the page's usual line (typical day in build.py) as the usual level.
"""

import argparse
import concurrent.futures
import json
import lzma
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
# O3 is left out: beyond a few hours its forecast is hardly better than the usual line.
EXPECTED = ["NO2", "NOx", "PM2_5", "PM10"]
EXPECTED_LEADS = 6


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


def features(value, wind, usual=None, leads=LEADS):
    """Return usual level per hour (by default the mean of the previous 30 days) and the predictors for each lead
    (list of arrays n x 6)."""
    x, w = np.log(np.maximum(value, 0) + OFFSET), np.log(wind + 0.5)
    if usual is None:
        usual = mean_of([shift(x, -24 * d) for d in range(1, 31)], 15)
    anomaly = x - usual
    a3 = mean_of([shift(anomaly, -k) for k in range(3)], 2)
    a24 = mean_of([shift(anomaly, -k) for k in range(24)], 16)
    w3 = mean_of([shift(w, -k) for k in range(3)], 1)
    rows = [np.column_stack([np.ones(len(x)), a3, a24, w3, shift(w, h),
                             mean_of([shift(w, h - k) for k in range(min(h, 6))], 1)])
            for h in range(1, leads + 1)]
    return x, usual, rows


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


def fit_expected(folder, wind_folder, near):
    """Fit the coefficients of the "expected" line on the last year of the saved months and print its error."""
    t0, air = load_hourly(folder)
    n = len(next(iter(air.values())))
    local = [build.dt.datetime.fromisoformat(str(t0 + i * HOUR) + ":00+00:00").astimezone(build.LOCAL_TZ) for i in range(n)]
    day0 = local[0].date()
    days, hours = np.array([(t.date() - day0).days for t in local]), np.array([t.hour for t in local])
    free = np.array([build.is_free_day(day0 + build.dt.timedelta(days=int(d))) for d in range(days[-1] + 1)])
    start = n - 365 * 24
    wind = load_wind(wind_folder, t0 + start * HOUR, n - start)
    fold = np.arange(n - start) // 168 % 5
    model = {}
    for comp in EXPECTED:
        data = []
        for (code, c), v in air.items():
            if c != comp or near.get(code) not in wind or np.isfinite(v[start:]).sum() < (n - start) / 2:
                continue
            usual = usual_line(v, days, hours, free, days[start])[start:]
            v = v[start:]
            data.append((v, usual, *features(v, wind[near[code]], np.log(np.maximum(usual, 0) + OFFSET), EXPECTED_LEADS)))
        coef, report = [], []
        for h in range(1, EXPECTED_LEADS + 1):
            xs, ys = [d[4][h - 1] for d in data], [shift(d[2] - d[3], h) for d in data]
            coef.append(fit(xs, ys).round(3).tolist())
            held = np.array([fit([x[fold != f] for x in xs], [y[fold != f] for y in ys]) for f in range(5)])[fold]
            ratio = []
            for (v, usual, _, level, _), x in zip(data, xs):
                p, u, o = np.exp((x * held).sum(1) + shift(level, h)) - OFFSET, shift(usual, h), shift(v, h)
                ok = np.isfinite(p) & np.isfinite(o)
                ratio.append(np.abs(p - o)[ok].mean() / np.abs(u - o)[ok].mean())
            report.append(f"{np.mean(ratio):.0%}")
        model[comp] = coef
        print(f"expected {comp:6} {len(data)} stations, error against the usual line 1-{EXPECTED_LEADS} h ahead: {' '.join(report)}")
    return model


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True)
    ap.add_argument("--wind", required=True)
    ap.add_argument("--meta-day", required=True, help="YYYYMMDD of a recent day, for wind station positions")
    ap.add_argument("--hourly", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "archive", "hourly"))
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

    model["hourly"] = fit_expected(args.hourly, args.wind, near)
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "outlook_model.json")
    with open(path, "w") as f:
        json.dump(model, f, separators=(",", ":"))
        f.write("\n")


if __name__ == "__main__":
    main()
