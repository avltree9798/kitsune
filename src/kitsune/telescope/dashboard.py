from __future__ import annotations

from typing import Any

from kitsune.http.exceptions import AuthorisationException, HttpException
from kitsune.http.response import HTMLResponse, JsonResponse

TYPES = ["request", "query", "exception", "log", "job", "batch", "mail", "notification", "cache", "event", "model", "schedule", "gate", "command", "client_request", "view", "redis", "dump"]

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Telescope</title>
<style>body{font-family:system-ui,sans-serif;margin:0;display:flex;min-height:100vh;color:#222}nav{width:12rem;background:#f4f4f6;padding:1rem;border-right:1px solid #ddd}
nav a{display:block;padding:.3rem .5rem;color:#333;text-decoration:none;cursor:pointer;border-radius:4px}nav a.active{background:#dde3ff}main{flex:1;padding:1rem 1.5rem}
table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #eee;padding:.35rem .5rem;text-align:left;font-size:.85rem;vertical-align:top}
pre{background:#fafafa;border:1px solid #eee;padding:.7rem;overflow:auto;max-height:24rem}.tag{background:#eef;border-radius:3px;padding:0 .3rem;margin-right:.2rem;font-size:.75rem}</style></head>
<body><nav id="nav"><b>Telescope</b></nav><main><h2 id="title">Requests</h2><table id="entries"><tbody></tbody></table><div id="detail"></div></main>
<script>
const base = "__BASE__"; const types = __TYPES__; let current = "request";
const el = (tag, text) => { const e = document.createElement(tag); if (text !== undefined) e.appendChild(document.createTextNode(String(text))); return e; };
async function api(path) { const r = await fetch(base + "/api/" + path, {headers: {Accept: "application/json"}}); return r.ok ? r.json() : null; }
function summary(e) { const c = e.content; return c.uri || c.sql || c.message || c.name || c.subject || c.command || c.key || c.ability || c.action || c["class"] || ""; }
async function load() {
  document.getElementById("title").textContent = current;
  const rows = await api("entries?type=" + encodeURIComponent(current)) || [];
  const body = document.querySelector("#entries tbody"); body.replaceChildren();
  rows.forEach(e => { const tr = el("tr"); tr.appendChild(el("td", e.created_at)); tr.appendChild(el("td", summary(e)));
    const t = el("td"); (e.tags || []).forEach(g => { const s = el("span", g); s.className = "tag"; t.appendChild(s); }); tr.appendChild(t);
    tr.style.cursor = "pointer"; tr.onclick = async () => { const d = await api("entries/" + e.uuid); const box = document.getElementById("detail"); box.replaceChildren(el("h3", "Entry " + e.uuid));
      const pre = el("pre", JSON.stringify(d, null, 2)); box.appendChild(pre); }; body.appendChild(tr); });
}
const nav = document.getElementById("nav");
types.forEach(t => { const a = el("a", t); a.onclick = () => { current = t; document.querySelectorAll("nav a").forEach(x => x.classList.remove("active")); a.classList.add("active"); load(); }; nav.appendChild(a); });
load();
</script></body></html>
"""


class TelescopeController:
    def __init__(self, app: Any) -> None:
        self.app = app

    @property
    def telescope(self) -> Any:
        return self.app.make("telescope")

    async def _authorise(self, request: Any) -> None:
        if not await self.telescope.authorised(await request.user()):
            raise AuthorisationException("Telescope is not available to you.")

    async def index(self, request: Any) -> Any:
        import json

        await self._authorise(request)
        base = "/" + str(self.telescope.setting("path", "telescope")).strip("/")
        return HTMLResponse(PAGE.replace("__BASE__", base).replace("__TYPES__", json.dumps(TYPES)))

    async def entries(self, request: Any) -> Any:
        await self._authorise(request)
        before = request.query("before")
        return await self.telescope.storage().get(request.query("type"), request.query("tag"), int(before) if before else None, min(int(request.query("take", 50)), 200),
                                                  request.query("batch_id"), request.query("family_hash"))

    async def entry(self, request: Any, entry_uuid: str) -> Any:
        await self._authorise(request)
        entry = await self.telescope.storage().find(entry_uuid)
        if entry is None:
            raise HttpException(404, "Entry not found.")
        return entry

    async def batch(self, request: Any, batch_id: str) -> Any:
        await self._authorise(request)
        return await self.telescope.storage().get(None, None, None, 200, batch_id)

    async def clear(self, request: Any) -> Any:
        await self._authorise(request)
        await self.telescope.storage().clear()
        return JsonResponse(None, 204)

    async def toggle(self, request: Any) -> Any:
        await self._authorise(request)
        cache = self.app.make("cache").store()
        if await self.telescope.paused():
            await cache.forget("telescope:paused")
        else:
            await cache.forever("telescope:paused", "1")
        return {"recording": not await self.telescope.paused()}

    async def monitoring(self, request: Any) -> Any:
        await self._authorise(request)
        return await self.telescope.storage().monitoring()

    async def monitor(self, request: Any) -> Any:
        await self._authorise(request)
        await self.telescope.storage().monitor([str(request.input("tag", ""))])
        return JsonResponse({"monitoring": request.input("tag")}, 201)

    async def stop_monitoring(self, request: Any, tag: str) -> Any:
        await self._authorise(request)
        await self.telescope.storage().stop_monitoring(tag)
        return JsonResponse(None, 204)


def register_routes(app: Any) -> None:
    config = app.make("config")
    controller, router = TelescopeController(app), app.make("router")
    prefix = "/" + str(config.get("telescope.path", "telescope")).strip("/")
    with router.prefix(prefix).middleware(*list(config.get("telescope.middleware", ["web"]))):
        router.get("", controller.index).name("telescope.index")
        router.get("/api/entries", controller.entries).name("telescope.entries")
        router.get("/api/entries/{entry_uuid}", controller.entry).name("telescope.entry")
        router.get("/api/batches/{batch_id}", controller.batch).name("telescope.batch")
        router.delete("/api/entries", controller.clear).name("telescope.clear")
        router.post("/api/toggle-recording", controller.toggle).name("telescope.toggle")
        router.get("/api/monitoring", controller.monitoring).name("telescope.monitoring")
        router.post("/api/monitoring", controller.monitor).name("telescope.monitoring.store")
        router.delete("/api/monitoring/{tag}", controller.stop_monitoring).name("telescope.monitoring.destroy")
