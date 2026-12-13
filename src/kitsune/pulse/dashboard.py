from __future__ import annotations

import json
from typing import Any

from kitsune.http.exceptions import AuthorisationException, HttpException
from kitsune.http.response import HTMLResponse
from kitsune.pulse.cards import CARDS
from kitsune.pulse.storage import INTERVALS

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Pulse</title>
<style>body{font-family:system-ui,sans-serif;margin:0;background:#f6f7fb;color:#222}header{display:flex;justify-content:space-between;align-items:center;padding:.8rem 1.5rem;background:#fff;border-bottom:1px solid #ddd}
main{display:grid;grid-template-columns:repeat(auto-fill,minmax(26rem,1fr));gap:1rem;padding:1rem 1.5rem}section{background:#fff;border:1px solid #e3e3ea;border-radius:8px;padding:.8rem 1rem;overflow:auto;max-height:26rem}
h2{font-size:1rem;margin:.1rem 0 .6rem}table{border-collapse:collapse;width:100%}td,th{padding:.25rem .4rem;text-align:left;font-size:.8rem;border-bottom:1px solid #eee;vertical-align:top}
.bar{height:.5rem;background:#dde3ff;border-radius:3px}.bar i{display:block;height:100%;background:#5b6bff;border-radius:3px}svg{width:100%;height:4rem}.muted{color:#777}</style></head>
<body><header><b>Pulse</b><span>Period <select id="interval"></select></span></header><main id="cards"></main>
<script>
const base = "__BASE__"; const intervals = __INTERVALS__; const titles = __TITLES__;
const el = (tag, text) => { const e = document.createElement(tag); if (text !== undefined && text !== null) e.appendChild(document.createTextNode(String(text))); return e; };
async function api(path) { const r = await fetch(base + "/api/" + path, {headers: {Accept: "application/json"}}); return r.ok ? r.json() : null; }
const SVG = "http://www.w3.org/2000/svg";
function spark(points, max) { const s = document.createElementNS(SVG, "svg"); s.setAttribute("viewBox", "0 0 100 30"); s.setAttribute("preserveAspectRatio", "none");
  const top = max || Math.max(1, ...points.map(p => p.value)); const path = document.createElementNS(SVG, "polyline");
  path.setAttribute("fill", "none"); path.setAttribute("stroke", "#5b6bff"); path.setAttribute("stroke-width", "1");
  path.setAttribute("points", points.map((p, i) => (points.length > 1 ? i * 100 / (points.length - 1) : 0) + "," + (30 - p.value / top * 28)).join(" ")); s.appendChild(path); return s; }
function table(headers, rows) { const t = el("table"); const h = el("tr"); headers.forEach(x => h.appendChild(el("th", x))); t.appendChild(h);
  rows.forEach(r => { const tr = el("tr"); r.forEach(c => tr.appendChild(el("td", c))); t.appendChild(tr); }); return t; }
const renderers = {
  servers: d => { const w = el("div"); d.servers.forEach(s => { w.appendChild(el("b", s.name)); w.appendChild(el("div", "CPU " + s.cpu + "%  Memory " + s.memory_used + "/" + s.memory_total + " MB"));
      w.appendChild(spark(s.series.cpu, 100)); (s.storage || []).forEach(x => w.appendChild(el("div", x.directory + " " + x.used + "/" + x.total + " MB"))); }); return w; },
  usage: d => table(["User", "Requests"], d.users.map(u => [u.name, u.count])),
  queues: d => { const w = el("div"); Object.keys(d.totals).forEach(k => { w.appendChild(el("div", k + ": " + d.totals[k])); w.appendChild(spark(d.series[k])); }); return w; },
  cache: d => { const w = el("div"); w.appendChild(el("div", "Hits " + d.hits + "  Misses " + d.misses + (d.rate === null ? "" : "  Hit rate " + Math.round(d.rate * 100) + "%")));
      w.appendChild(table(["Key", "Hits", "Misses"], d.keys.map(k => [k.key, k.hits, k.misses]))); return w; },
  slow_queries: d => table(["SQL", "Count", "Slowest (ms)", "Where"], d.queries.map(q => [q.sql, q.count, q.slowest, q.location])),
  exceptions: d => table(["Exception", "Count", "Where"], d.exceptions.map(e => [e["class"], e.count, e.location])),
  slow_requests: d => table(["Route", "Count", "Slowest (ms)"], d.requests.map(r => [r.method + " " + r.uri, r.count, r.slowest])),
  slow_jobs: d => table(["Job", "Count", "Slowest (ms)"], d.jobs.map(j => [j.job, j.count, j.slowest])),
  slow_outgoing_requests: d => table(["Request", "Count", "Slowest (ms)"], d.requests.map(r => [r.method + " " + r.uri, r.count, r.slowest])),
};
const select = document.getElementById("interval");
Object.keys(intervals).forEach(k => { const o = el("option", k.replace("_", " ")); o.value = k; select.appendChild(o); });
async function load() { const main = document.getElementById("cards"); main.replaceChildren();
  for (const name of Object.keys(titles)) { const box = el("section"); box.appendChild(el("h2", titles[name])); main.appendChild(box);
    const data = await api("cards/" + name + "?interval=" + select.value); box.appendChild(data ? renderers[name](data) : el("p", "Unavailable")); } }
select.onchange = load; load();
</script></body></html>
"""

TITLES = {"servers": "Servers", "usage": "Application usage", "queues": "Queues", "cache": "Cache", "slow_queries": "Slow queries", "exceptions": "Exceptions",
          "slow_requests": "Slow requests", "slow_jobs": "Slow jobs", "slow_outgoing_requests": "Slow outgoing requests"}


class PulseController:
    def __init__(self, app: Any) -> None:
        self.app = app

    @property
    def pulse(self) -> Any:
        return self.app.make("pulse")

    async def _authorise(self, request: Any) -> None:
        if not await self.pulse.authorised(await request.user()):
            raise AuthorisationException("Pulse is not available to you.")

    async def index(self, request: Any) -> Any:
        await self._authorise(request)
        base = "/" + str(self.pulse.setting("path", "pulse")).strip("/")
        return HTMLResponse(PAGE.replace("__BASE__", base).replace("__INTERVALS__", json.dumps(INTERVALS)).replace("__TITLES__", json.dumps(TITLES)))

    async def card(self, request: Any, name: str) -> Any:
        await self._authorise(request)
        if name not in CARDS:
            raise HttpException(404, f"There is no [{name}] card.")
        interval = request.query("interval", "1_hour")
        if interval not in INTERVALS:
            raise HttpException(422, f"The interval must be one of: {', '.join(INTERVALS)}.")
        extra = {}
        if name == "usage":
            extra["kind"] = request.query("kind", "requests")
            if extra["kind"] not in ("requests", "slow_requests", "jobs"):
                raise HttpException(422, "The kind must be requests, slow_requests or jobs.")
        elif name not in ("servers", "queues", "cache"):
            extra["order"] = request.query("order", "max" if name != "exceptions" else "count")
            if extra["order"] not in ("count", "max"):
                raise HttpException(422, "The order must be count or max.")
        return await CARDS[name](self.pulse, INTERVALS[interval], **extra)


def register_routes(app: Any) -> None:
    config = app.make("config")
    controller, router = PulseController(app), app.make("router")
    prefix = "/" + str(config.get("pulse.path", "pulse")).strip("/")
    with router.prefix(prefix).middleware(*list(config.get("pulse.middleware", ["web"]))):
        router.get("", controller.index).name("pulse.index")
        router.get("/api/cards/{name}", controller.card).name("pulse.card")
