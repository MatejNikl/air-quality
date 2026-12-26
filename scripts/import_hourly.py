#!/usr/bin/env python3
"""One-off import of hourly values of past years from ČHMÚ's verified archive (OpenISKO), for the typical day.

Download first (about 900 MB):
  curl -o OpenISKO.zip https://opendata.chmi.cz/air_quality/historical/OpenISKO_1969_2025.zip
Then:
  python3 scripts/import_hourly.py OpenISKO.zip 2024 2025

Writes archive/hourly/YYYY-MM.json.xz (see write_hourly_month in build.py). Later months are saved by build.py itself.
"""

import argparse
import datetime as dt
import io
import json
import os
import zipfile

import build
from import_isko import ALIASES, COMPONENTS, METADATA_URL, UNIT_FACTOR, read_csv


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("zip")
    ap.add_argument("years", nargs="+", type=int)
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "archive", "hourly"))
    args = ap.parse_args()
    current = {s["code"] for s in build.load_stations(json.loads(build.fetch(METADATA_URL)))[0]}

    outer = zipfile.ZipFile(args.zip)
    for year in args.years:
        best = {}   # (station, comp) -> (rank, values); some stations have parallel instruments
        for name in outer.namelist():
            if not (name.startswith(f"{year}/") and name.endswith(".zip")):
                continue
            inner = zipfile.ZipFile(io.BytesIO(outer.read(name)))
            reg = read_csv(inner, "registration.csv")
            if not reg:
                continue
            reg = reg[0]
            comp, factor = COMPONENTS.get(reg["VELICINA_ZKRATKA"]), UNIT_FACTOR.get(reg["JEDNOTKA_ZKRATKA"])
            code = ALIASES.get(reg["KMPL"][:4], reg["KMPL"][:4])
            if comp is None or factor is None or code not in current or reg["DATA_INTERVAL"] != "0000-00-00 01:00:00":
                continue
            values = {dt.datetime.fromisoformat(r["START_TIME"].replace("Z", "+00:00")): float(r["VALUE"]) * factor
                      for r in read_csv(inner, "data.csv")
                      if r["VALUE"] and int(r["ID_VALUE_TYPE"]) in build.VALID_VALUE_TYPES}
            rank = (reg["PARALELNI"] in ("0", "false", "False", ""), len(values))
            if values and ((code, comp) not in best or rank > best[code, comp][0]):
                best[code, comp] = (rank, values)
        for month in range(1, 13):
            build.write_hourly_month(args.out, build.month_hours(dt.date(year, month, 1)), {k: v for k, (_, v) in best.items()})
        print(f"{year}: {len(best)} series")


if __name__ == "__main__":
    main()
