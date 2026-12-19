# Air quality near me

A small web page showing the **raw hourly measurements** (PM10, PM2.5, NO₂, NOₓ, O₃, SO₂, CO)
from the Czech Hydrometeorological Institute (ČHMÚ) station nearest to you, plus the last 31 days of history.
No air quality index, no modelling: just what the stations measured.

Live page: https://matejnikl.github.io/air-quality/

## How it works

- ČHMÚ publishes open data at <https://opendata.chmi.cz/air_quality/> (CC BY 4.0):
  - `now/metadata/metadata.json`: stations, coordinates and which pollutants each measures
  - `recent/data/airquality_1h_avg_CZ_YYYYMMDDHH.csv`: one file per hour (UTC), all stations
  - `now/data/airquality_1h_avg_CZ.csv`: the newest hour
- ČHMÚ's server does not allow browsers to fetch these files from another site (no CORS headers),
  so a GitHub Actions workflow (`.github/workflows/deploy.yml`) runs every hour, downloads the data with
  `scripts/build.py`, turns it into small JSON files and deploys them with the page to GitHub Pages.
- The page (`site/index.html`, no dependencies) uses your phone's location to pick the nearest station.

## Run locally

```sh
python3 scripts/build.py --raw /tmp/aq-raw --out _site   # first run downloads ~31 days, takes a few minutes
python3 -m http.server -d _site 8000
```

## Setup (once)

1. Repository must be public for free GitHub Pages.
2. Settings → Pages → Build and deployment → Source: **GitHub Actions**.
3. Actions → "Update data and deploy" → Run workflow (or push to `main`).

## Optional: live relay (Cloudflare Worker)

`worker/worker.js` relays ČHMÚ's newest hourly file to the page with the CORS header ČHMÚ lacks,
so the page shows a new hour as soon as ČHMÚ publishes it, without waiting for the next GitHub run.
Deploy it (Cloudflare dashboard → Workers & Pages → Create → Hello World → Edit code → paste → Deploy),
then put its URL into `LIVE_URL` in `site/index.html`. With `LIVE_URL` empty the page works as before.

## Long-term history

- `archive/daily/`: daily mean/min/max per station since 2026-01-01, built from ČHMÚ's hourly files;
  the hourly workflow commits each finished day.
- `archive/longterm/`: verified monthly and yearly averages since each station started (as far back as 1969),
  imported once from ČHMÚ's `historical/OpenISKO_1969_2025.zip` with `scripts/import_isko.py`.
  Re-run the import when ČHMÚ publishes the next year's verified archive.
