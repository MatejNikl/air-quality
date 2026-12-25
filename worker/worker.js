// Cloudflare Worker: relays ČHMÚ's hourly air quality files to the web page,
// adding the CORS header that opendata.chmi.cz does not send.
//   /now                -> newest hour
//   /hour/YYYYMMDDHH    -> one recent hour (UTC), used by the page to fill hours the hourly build missed
//   /web/now            -> the air quality table of www.chmi.cz, which also has stations missing from the open data
//   /web/station/CODE   -> the last 48 hours of one station from the same website
// Only fetches upstream when someone opens the page (cached for 2 minutes at Cloudflare).

const SOURCE = "https://opendata.chmi.cz/air_quality/now/data/airquality_1h_avg_CZ.csv";
const HOUR_SOURCE = (h) => `https://opendata.chmi.cz/air_quality/recent/data/airquality_1h_avg_CZ_${h}.csv`;
const WEB_TABLE = "https://data-provider.chmi.cz/api/data/tab/ovzdusi.stanice.kvalita.grouped";
const WEB_STATION = (code) => `https://data-provider.chmi.cz/api/graphs/graf.ovzdusi-kvalita/${code}`;
const ALLOWED_ORIGINS = ["https://matejnikl.github.io", "http://localhost:8000"];

// Cloudflare doesn't cache POST requests, so the table is kept in memory for 2 minutes.
let table = { at: 0, body: "" };
async function webTable() {
  if (Date.now() - table.at > 120e3) {
    const r = await fetch(WEB_TABLE, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: '{"paging":{"page":0,"size":300}}',
    });
    if (!r.ok) return r;
    table = { at: Date.now(), body: await r.text() };
  }
  return new Response(table.body);
}

const cached = (url, seconds) => fetch(url, { cf: { cacheTtl: seconds, cacheEverything: true } });

export default {
  async fetch(request) {
    const origin = request.headers.get("Origin") || "";
    const cors = {
      "Access-Control-Allow-Origin": ALLOWED_ORIGINS.includes(origin) ? origin : ALLOWED_ORIGINS[0],
      "Access-Control-Allow-Methods": "GET, OPTIONS",
      "Vary": "Origin",
    };
    if (request.method === "OPTIONS") return new Response(null, { headers: cors });
    if (request.method !== "GET") return new Response("Method not allowed", { status: 405, headers: cors });

    const path = new URL(request.url).pathname;
    const hour = path.match(/^\/hour\/(\d{10})$/);
    const station = path.match(/^\/web\/station\/([A-Z0-9]{4})$/);
    let upstream;
    if (path === "/" || path === "/now") upstream = await cached(SOURCE, 120);
    else if (hour) upstream = await cached(HOUR_SOURCE(hour[1]), 600);
    else if (path === "/web/now") upstream = await webTable();
    else if (station) upstream = await cached(WEB_STATION(station[1]), 180);
    else return new Response("Not found", { status: 404, headers: cors });
    if (!upstream.ok) return new Response("ČHMÚ returned " + upstream.status, { status: 502, headers: cors });
    return new Response(upstream.body, {
      headers: { ...cors, "Content-Type": path.startsWith("/web/") ? "application/json" : "text/csv; charset=utf-8", "Cache-Control": "public, max-age=60" },
    });
  },
};
