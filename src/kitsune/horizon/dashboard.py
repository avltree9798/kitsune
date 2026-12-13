from __future__ import annotations

from typing import Any

from kitsune.http.exceptions import AuthorisationException, HttpException
from kitsune.http.response import HTMLResponse, JsonResponse

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Horizon</title>
<style>body{font-family:system-ui,sans-serif;margin:2rem;color:#222}h1{margin:0 0 1rem}table{border-collapse:collapse;margin:.5rem 0 1.5rem;width:100%}
td,th{border-bottom:1px solid #ddd;padding:.35rem .6rem;text-align:left;font-size:.9rem}.cards{display:flex;gap:1rem;flex-wrap:wrap}
.card{border:1px solid #ddd;border-radius:6px;padding:.7rem 1rem;min-width:9rem}.card b{display:block;font-size:1.5rem}.running{color:#1a7f37}.paused{color:#9a6700}.inactive{color:#cf222e}
button{cursor:pointer}</style></head>
<body><h1>Horizon <small id="status" class="inactive">inactive</small></h1>
<div class="cards" id="cards"></div>
<h2>Workload</h2><table id="workload"><thead><tr><th>Queue</th><th>Jobs</th><th>Processes</th><th>Wait (s)</th></tr></thead><tbody></tbody></table>
<h2>Recent jobs</h2><table id="recent"><thead><tr><th>Job</th><th>Queue</th><th>Status</th><th>Runtime (ms)</th><th>Tags</th></tr></thead><tbody></tbody></table>
<h2>Failed jobs</h2><table id="failed"><thead><tr><th>Job</th><th>Queue</th><th>Failed at</th><th>Exception</th><th></th></tr></thead><tbody></tbody></table>
<script>
const base = "__BASE__";
const text = (value) => document.createTextNode(value === null || value === undefined ? "" : String(value));
function cell(row, value) { const td = document.createElement("td"); td.appendChild(text(value)); row.appendChild(td); return td; }
function fill(id, rows, builder) { const body = document.querySelector("#" + id + " tbody"); body.replaceChildren(); rows.forEach(r => body.appendChild(builder(r))); }
async function get(path) { const r = await fetch(base + "/api/" + path, {headers: {Accept: "application/json"}}); return r.ok ? r.json() : null; }
async function refresh() {
  const stats = await get("stats"); if (!stats) return;
  const s = document.getElementById("status"); s.textContent = stats.status; s.className = stats.status;
  const cards = document.getElementById("cards"); cards.replaceChildren();
  [["Jobs per minute", stats.jobs_per_minute], ["Jobs past hour", stats.jobs_past_hour], ["Failed jobs", stats.failed_jobs], ["Processes", stats.processes], ["Max wait (s)", stats.max_wait_seconds]]
    .forEach(([label, value]) => { const d = document.createElement("div"); d.className = "card"; const b = document.createElement("b"); b.appendChild(text(value)); d.appendChild(b); d.appendChild(text(label)); cards.appendChild(d); });
  fill("workload", await get("workload") || [], w => { const tr = document.createElement("tr"); [w.queue, w.length, w.processes, w.wait].forEach(v => cell(tr, v)); return tr; });
  fill("recent", await get("jobs/recent") || [], j => { const tr = document.createElement("tr"); [j.name, j.queue, j.status, j.runtime_ms, (j.tags || []).join(", ")].forEach(v => cell(tr, v)); return tr; });
  fill("failed", await get("jobs/failed") || [], j => { const tr = document.createElement("tr"); [j.name, j.queue, j.failed_at, j.exception].forEach(v => cell(tr, v));
    const td = document.createElement("td"); const btn = document.createElement("button"); btn.appendChild(text("Retry"));
    btn.onclick = async () => { await fetch(base + "/api/jobs/retry/" + encodeURIComponent(j.id), {method: "POST", headers: {Accept: "application/json"}}); refresh(); }; td.appendChild(btn); tr.appendChild(td); return tr; });
}
refresh(); setInterval(refresh, 5000);
</script></body></html>
"""


class DashboardController:
    def __init__(self, app: Any) -> None:
        self.app = app

    @property
    def horizon(self) -> Any:
        return self.app.make("horizon")

    async def _authorise(self, request: Any) -> None:
        user = await request.user()
        if not await self.horizon.authorised(user):
            raise AuthorisationException("This Horizon dashboard is not available to you.")

    async def index(self, request: Any) -> Any:
        await self._authorise(request)
        base = "/" + str(self.app.make("config").get("horizon.path", "horizon")).strip("/")
        return HTMLResponse(PAGE.replace("__BASE__", base))

    async def stats(self, request: Any) -> Any:
        await self._authorise(request)
        return await self.horizon.stats()

    async def masters(self, request: Any) -> Any:
        await self._authorise(request)
        return await self.horizon.masters()

    async def workload(self, request: Any) -> Any:
        await self._authorise(request)
        return await self.horizon.workload()

    async def recent(self, request: Any) -> Any:
        await self._authorise(request)
        return await self.horizon.recent_jobs(request.query("status"), request.query("tag"), int(request.query("limit", 50)))

    async def failed(self, request: Any) -> Any:
        await self._authorise(request)
        return await self.horizon.failed_jobs()

    async def job(self, request: Any, job_id: str) -> Any:
        await self._authorise(request)
        record = await self.horizon.recorder.get_job(job_id)
        if record is None:
            raise HttpException(404, "Job not found.")
        return record

    async def retry(self, request: Any, job_id: str) -> Any:
        await self._authorise(request)
        if not await self.horizon.retry(job_id):
            raise HttpException(404, "Failed job not found.")
        return JsonResponse({"retried": job_id})

    async def metrics(self, request: Any, kind: str) -> Any:
        await self._authorise(request)
        if kind not in ("jobs", "queues"):
            raise HttpException(404, "Unknown metric.")
        return await self.horizon.metrics(kind, int(request.query("minutes", 60)))

    async def monitoring(self, request: Any) -> Any:
        await self._authorise(request)
        return await self.horizon.monitored_tags()

    async def monitor(self, request: Any) -> Any:
        await self._authorise(request)
        await self.horizon.monitor(str(request.input("tag", "")))
        return JsonResponse({"monitoring": request.input("tag")}, 201)

    async def stop_monitoring(self, request: Any, tag: str) -> Any:
        await self._authorise(request)
        await self.horizon.stop_monitoring(tag)
        return JsonResponse(None, 204)
