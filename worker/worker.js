// Cloudflare Worker: relays ČHMÚ's hourly air quality files to the web page,
// adding the CORS header that opendata.chmi.cz does not send.
//   /now                -> newest hour
//   /hour/YYYYMMDDHH    -> one recent hour (UTC), used by the page to fill hours the hourly build missed
// Only fetches upstream when someone opens the page (cached for 2 minutes at Cloudflare).

const SOURCE = "https://opendata.chmi.cz/air_quality/now/data/airquality_1h_avg_CZ.csv";
const HOUR_SOURCE = (h) => `https://opendata.chmi.cz/air_quality/recent/data/airquality_1h_avg_CZ_${h}.csv`;
const ALLOWED_ORIGINS = ["https://matejnikl.github.io", "http://localhost:8000"];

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
    if (path !== "/" && path !== "/now" && !hour) return new Response("Not found", { status: 404, headers: cors });

    const upstream = hour
      ? await fetch(HOUR_SOURCE(hour[1]), { cf: { cacheTtl: 600, cacheEverything: true } })
      : await fetch(SOURCE, { cf: { cacheTtl: 120, cacheEverything: true } });
    if (!upstream.ok) return new Response("ČHMÚ returned " + upstream.status, { status: 502, headers: cors });
    return new Response(upstream.body, {
      headers: { ...cors, "Content-Type": "text/csv; charset=utf-8", "Cache-Control": "public, max-age=60" },
    });
  },
};
