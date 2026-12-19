#!/usr/bin/env python3
"""One-off import of ČHMÚ's verified historical archive (OpenISKO, 1969 onwards) into small
per-station files with monthly and yearly averages for today's stations.

Download first (about 900 MB):
  curl -o OpenISKO.zip https://opendata.chmi.cz/air_quality/historical/OpenISKO_1969_2025.zip
Then:
  python3 scripts/import_isko.py OpenISKO.zip --out archive/longterm

Output archive/longterm/<station>.json:
  {comp: {"m": {"YYYY-MM": [mean, lowest daily mean, highest daily mean]}, "y": {"YYYY": [mean, exceedances or null]}}}
Exceedances: PM10/SO2 days over the 24 h limit, NO2 hours over the 1 h limit, O3 days over the 8 h target.
"""

import argparse
import csv
import io
import json
import os
import sys
import urllib.request
import zipfile

METADATA_URL = "https://opendata.chmi.cz/air_quality/now/metadata/metadata.json"
COMPONENTS = {"PM10": "PM10", "PM2,5": "PM2_5", "NO2": "NO2", "NOx": "NOx", "O3": "O3", "SO2": "SO2", "CO": "CO"}
UNIT_FACTOR = {"ug/m^3": 1.0, "mg/m^3": 1000.0, "ng/m^3": 0.001}
# Aggregation type ids (see AggregType.csv in the archive)
MONTHLY_MEAN, YEARLY_MEAN = 61, 64
EXCEEDANCE_AGG = {"PM10": 67, "SO2": 67, "NO2": 83, "O3": 98}
# Archive locality code (first 4 letters of KMPL) -> current locality code, where they differ.
ALIASES = {"PPLL": "PPLI"}


def read_csv(inner, name):
    try:
        text = inner.read(name).decode("utf-8-sig")
    except KeyError:
        return []
    return list(csv.DictReader(io.StringIO(text)))


def daily_range_per_month(inner, factor):
    """Lowest and highest daily mean per month from the raw data (hourly or daily values).
    A day needs 18 valid hours (or one daily value) to count."""
    per_day = {}
    for r in read_csv(inner, "data.csv"):
        try:
            vtype, value = int(r["ID_VALUE_TYPE"]), float(r["VALUE"])
        except (KeyError, TypeError, ValueError):
            continue
        if vtype not in (8, 9, 10, 11):
            continue
        per_day.setdefault(r["START_TIME"][:10], []).append(value * factor)
    months = {}
    for day, v in per_day.items():
        if len(v) >= 18 or len(v) == 1:
            months.setdefault(day[:7], []).append(sum(v) / len(v))
    return {m: (round(min(v), 1), round(max(v), 1)) for m, v in months.items() if len(v) >= 10}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("zip")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    meta = json.loads(urllib.request.urlopen(METADATA_URL, timeout=60).read())
    current = {l["LocalityCode"] for l in meta["data"]["Localities"]}

    # (station, comp, year) -> best candidate registration
    best = {}
    outer = zipfile.ZipFile(args.zip)
    for name in outer.namelist():
        if not name.endswith(".zip"):
            continue
        year = name[:4]
        inner = zipfile.ZipFile(io.BytesIO(outer.read(name)))
        reg = read_csv(inner, "registration.csv")
        if not reg:
            continue
        reg = reg[0]
        comp = COMPONENTS.get(reg["VELICINA_ZKRATKA"])
        code = reg["KMPL"][:4]
        code = ALIASES.get(code, code)
        if comp is None or code not in current:
            continue
        factor = UNIT_FACTOR.get(reg["JEDNOTKA_ZKRATKA"])
        if factor is None:
            continue
        aggs = {}
        for agg in [MONTHLY_MEAN, YEARLY_MEAN] + ([EXCEEDANCE_AGG[comp]] if comp in EXCEEDANCE_AGG else []):
            rows = read_csv(inner, f"agg_{agg}.csv")
            aggs[agg] = [(r["START_TIME"], float(r["VALUE"])) for r in rows if r.get("VALUE") not in (None, "")]
        months = {t[:7]: round(v * factor, 1) for t, v in aggs[MONTHLY_MEAN] if t[:4] == year}
        if not months:
            continue
        rng = daily_range_per_month(inner, factor)
        months = {m: [v, *rng.get(m, (None, None))] for m, v in months.items()}
        yearly = [v * factor for t, v in aggs[YEARLY_MEAN] if t[:4] == year]
        exc = [v for t, v in aggs.get(EXCEEDANCE_AGG.get(comp), []) if t[:4] == year]
        cand = {
            "m": months,
            "y": [round(yearly[0], 1) if yearly else None, int(exc[0]) if exc else None],
            # prefer continuous automatic measurement, not a parallel instrument, with most months
            "rank": (reg["DATA_INTERVAL"] in ("0000-00-00 01:00:00", "0000-00-00 00:30:00", "0000-00-00 00:10:00"),
                     reg["PARALELNI"] in ("0", "false", "False", ""), len(months)),
        }
        key = (code, comp, year)
        if key not in best or cand["rank"] > best[key]["rank"]:
            best[key] = cand

    out = {}
    for (code, comp, year), c in best.items():
        d = out.setdefault(code, {}).setdefault(comp, {"m": {}, "y": {}})
        d["m"].update(c["m"])
        d["y"][year] = c["y"]
    os.makedirs(args.out, exist_ok=True)
    for code, comps in out.items():
        data = {comp: {"m": dict(sorted(v["m"].items())), "y": dict(sorted(v["y"].items()))}
                for comp, v in sorted(comps.items())}
        with open(os.path.join(args.out, f"{code}.json"), "w") as f:
            json.dump(data, f, separators=(",", ":"))
            f.write("\n")
    years = sorted({k[2] for k in best})
    print(f"stations: {len(out)}, series-years: {len(best)}, years {years[0]}-{years[-1]}", file=sys.stderr)


if __name__ == "__main__":
    main()
