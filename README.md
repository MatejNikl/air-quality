# Air quality near me

A small web page showing the **raw hourly measurements** (PM10, PM2.5, NO₂, NOₓ, O₃, SO₂, CO)
from the Czech Hydrometeorological Institute (ČHMÚ) station nearest to you, plus the last 31 days of history.
The measurements are shown as they are; the only modelled part is the short outlook, marked as a forecast.

Live page: https://matejnikl.github.io/air-quality/

## How it works

- ČHMÚ publishes open data at <https://opendata.chmi.cz/air_quality/> (CC BY 4.0):
  - `now/metadata/metadata.json`: stations, coordinates and which pollutants each measures
  - `recent/data/airquality_1h_avg_CZ_YYYYMMDDHH.csv`: one file per hour (UTC), all stations
  - `now/data/airquality_1h_avg_CZ.csv`: the newest hour
- ČHMÚ's server does not allow browsers to fetch these files from another site (no CORS headers),
  so a GitHub Actions workflow (`.github/workflows/deploy.yml`) runs every hour, downloads the data with
  `scripts/build.py`, turns it into small JSON files and deploys them with the page to GitHub Pages.
- 27 stations of other owners (cities, health institutes, companies; `scripts/extra_stations.json`) are only on ČHMÚ's
  website, [CC BY 4.0](https://www.chmi.cz/vylou%C4%8Den%C3%AD-odpov%C4%9Bdnosti) too. The build reads the feed behind the
  website's charts, which holds the last 48 hours, and keeps the history from 2026-12-23 on. The feed is undocumented: if it
  changes, only these stations drop out. It labels hours by their end, the open data by their start.
- The page (`site/index.html`, no dependencies) uses your phone's location to pick the nearest station.
  Places saved with ☆ (and the last location) are kept only in the browser on that device.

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
It also relays the newest values and last 48 hours of the 27 extra stations (`/web/` routes). Without those routes
(an older `worker.js`) these stations are only as new as the last GitHub run, and the page says so.
Deploy it (Cloudflare dashboard → Workers & Pages → Create → Hello World → Edit code → paste → Deploy),
then put its URL into `LIVE_URL` in `site/index.html`. With `LIVE_URL` empty the page works as before.

## Outlook

- `scripts/aladin.py` reads the wind and ventilation index forecast (72 hours) at each station from ČHMÚ's ALADIN
  weather model, <https://opendata.chmi.cz/meteorology/weather/nwp_aladin/CZ_1km/>, during the hourly build. It needs
  `pip install eccodes numpy`; without them the page is built without the outlook.
- `scripts/openmeteo.py` reads how well the air mixes (height of the mixed layer × wind at 80 m) from
  [Open-Meteo](https://open-meteo.com/) (CC BY 4.0, free for non-commercial use), once per ALADIN run. The page itself never
  asks Open-Meteo. If it fails, the last forecast is used, and after 3 days the page does without.
- `scripts/train_outlook.py` fits a small regression (`scripts/outlook_model.json`) that predicts NO₂, NOₓ and PM for the
  next 24 hours from recent readings, the usual level (see Typical day), the wind, also over the last two days, the mixing,
  darkness and the time of day; for PM also from up to 8 stations nearby and the station's other pollutants. A second, simpler
  set of weights works without the inputs added last (from the mixing on). `scripts/outlook.py` writes what the page needs. The outlook averages the coming night's
  hours for NO₂ and PM2.5 (or PM10) and compares them with the last 3 hours; the 24 h charts draw the first 6 hours.
- Checked on December 2025 to November 2026, on weeks left out of the fit and with *measured* wind: "rise / fall / no clear
  change" was right 76–79 % of the time for NO₂ (always saying "no change": 53–64 %) and 63–67 % for PM2.5 (45–60 %).
  With forecast wind it will be somewhat worse. Compared with the simpler weights, both with forecast wind, the average
  error 3 to 12 hours ahead was 3–5 % lower.
- `archive/forecast/`: every ALADIN run the page used (kept only by us; ČHMÚ deletes them after about 3 days). The
  build takes the wind of the last two days from them, and they allow comparing the outlooks with what was then measured.
  `archive/mixing/`: the same for Open-Meteo's mixing.
- Ventilation classes (1700 / 2800 / 8600 m²/s) are ČHMÚ's, valid since 2025.

## Typical day

- The 24 h charts show, as a dashed line, what is usual at each hour and in the next 6: the average for that hour on
  weekdays, or on weekends and Czech public holidays, without the highest and lowest tenth of values. `scripts/build.py` computes it into `data/typical/`.
- For NO₂, NOₓ and PM, a dotted line shows what we expect in those 6 hours (see Outlook). On weeks left out of the fit and with *measured* wind,
  its error was 43–52 % of the usual line's 1 hour ahead and 69–74 % 6 hours ahead. For O₃ it hardly helped.
- The usual level uses the last 61 days plus 46 days either side of today's date in each of the two years before. Tested on Prague
  stations by predicting each following week from January 2025 to December 2026, this beat the last 1, 2, 3, 6 or 12
  months alone (error 6–20 % lower than with the last 3 months). Separate lines for Saturday and Sunday, or for Friday,
  made no difference.
- `archive/hourly/`: hourly values by month, for that. 2024 and 2025 come from ČHMÚ's verified archive
  (`scripts/import_hourly.py`), 2026 from its open data; the build adds each finished month.
- For 15 stations of other owners, 2024 and 2025 (and for 7 of them also January to November 2026) come from the European
  Environment Agency (`scripts/import_extra.py eea-hourly`). The other 12 get the typical day once enough days have been
  collected (20 weekdays or 10 free days).

## Long-term history

- `archive/daily/`: daily mean/min/max per station since 2026-01-01, built from ČHMÚ's hourly files;
  the hourly workflow commits each finished day.
- `archive/longterm/`: verified monthly and yearly averages since each station started (as far back as 1969),
  imported from ČHMÚ's `historical/OpenISKO_1969_<year>.zip` with `scripts/import_isko.py`.
  `.github/workflows/verified.yml` checks monthly for a newer one and imports it.
- For the stations of other owners, `scripts/import_extra.py` imported on 2026-12-26:
  - into `archive/longterm/`: averages from ČHMÚ's tabular yearbooks (`products/yearbooks/tab_yearbook_YYYY.zip`), 2003–2025.
    Jablunkov and Ostrava Jih aren't in them. No exceedance counts for NO₂ and O₃, which would need hourly values.
    Re-run it with all the years when a new yearbook appears; the monthly workflow doesn't do it.
  - into `archive/daily/`: January to 14 December 2026 for the 7 stations whose hourly data the
    [European Environment Agency](https://www.eea.europa.eu/en/datahub/datahubitem-view/778ef9f5-6293-4846-badd-56a29c70880d) has.
