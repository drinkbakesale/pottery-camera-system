"""Local dashboard (FastAPI, server-rendered HTML, no build chain).

Security model: loopback only by default; every request must carry a trusted
``Host`` (blocks DNS rebinding); state-changing requests must be same-origin
(``Origin``/``Sec-Fetch-Site``) *and* carry the per-process CSRF token.  No CORS
headers are ever emitted, so other origins cannot read responses either.
"""

from __future__ import annotations

import hmac
import html
import json
import secrets
from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from .config import WEEKDAYS, Config, ConfigError
from .service import Service

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
DAY_LABEL = dict(zip(WEEKDAYS, ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]))


def _host_only(value: str) -> str:
    value = value.strip().lower()
    if value.startswith("["):
        return value[: value.find("]") + 1]
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def create_app(service: Service, *, extra_hosts: set[str] | None = None) -> FastAPI:
    app = FastAPI(title="Pottery studio recorder", docs_url=None, redoc_url=None, openapi_url=None)
    token = secrets.token_urlsafe(32)
    trusted = LOOPBACK_HOSTS | {h.lower() for h in (extra_hosts or set())}
    app.state.csrf_token = token
    app.state.service = service
    flash: list[str] = []

    @app.middleware("http")
    async def guard(request: Request, call_next):  # type: ignore[no-untyped-def]
        host = request.headers.get("host", "")
        if _host_only(host) not in trusted:
            return PlainReject(f"untrusted Host header {host!r}", 400)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin is not None:
                o = urlparse(origin)
                if origin == "null" or o.netloc.lower() != host.lower() or _host_only(o.netloc) not in trusted:
                    return PlainReject("cross-origin request refused", 403)
            site = request.headers.get("sec-fetch-site")
            if site is not None and site not in ("same-origin", "none"):
                return PlainReject("cross-site request refused", 403)
            body = await request.body()
            supplied = request.headers.get("x-csrf-token") or _form(body).get("csrf_token", "")
            if not hmac.compare_digest(supplied.encode(), token.encode()):
                return PlainReject("missing or invalid CSRF token", 403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "connect-src 'self'; form-action 'self'; frame-ancestors 'none'")
        return response

    def respond(request: Request, payload: dict[str, Any], status: int = 200, message: str | None = None):
        if message:
            flash.append(message)
        if "application/json" in request.headers.get("accept", ""):
            return JSONResponse(payload, status_code=status)
        if status >= 400:
            return HTMLResponse(render_page(service, token, flash=flash_pop(flash), error=payload.get("error")),
                                status_code=status)
        return RedirectResponse("/", status_code=303)

    # ------------------------------------------------------------------ views
    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(render_page(service, token, flash=flash_pop(flash)))

    @app.get("/fragment/status", response_class=HTMLResponse)
    def fragment() -> HTMLResponse:
        return HTMLResponse(render_status(service.snapshot(), service.ctx.cfg))

    @app.get("/api/status")
    def api_status() -> JSONResponse:
        return JSONResponse(service.snapshot())

    @app.get("/api/config")
    def api_config() -> JSONResponse:
        return JSONResponse(service.ctx.cfg_mgr.raw())

    # --------------------------------------------------------------- commands
    @app.post("/api/cameras/{camera_id}/{action}")
    async def camera_action(request: Request, camera_id: str, action: str):  # type: ignore[no-untyped-def]
        if action not in ("start", "stop"):
            return respond(request, {"error": "unknown action"}, 404)
        known = {c.id for c in service.ctx.cfg.enabled_cameras}
        if camera_id != "all" and camera_id not in known:
            return respond(request, {"error": f"unknown or disabled camera {camera_id!r}"}, 404)
        ids = None if camera_id == "all" else [camera_id]
        state = "recording" if action == "start" else "idle"
        results = await run_in_threadpool(service.controller.manual, ids, state)
        summary = ", ".join(f"{k}: {'confirmed ' + state if v.get('confirmed') else 'NOT confirmed (' + str(v.get('error') or v.get('skipped') or 'pending') + ')'}"
                            for k, v in results.items())
        return respond(request, {"requested": state, "results": results}, 200,
                       f"Requested {state} -> {summary or 'no cameras'}")

    @app.post("/api/override/reset")
    async def reset_override(request: Request):  # type: ignore[no-untyped-def]
        service.controller.reset_override()
        return respond(request, {"ok": True}, 200, "Manual overrides cleared; schedule applies again.")

    # --------------------------------------------------------------- settings
    async def apply(request: Request, patch_builder):  # type: ignore[no-untyped-def]
        body = await request.body()
        try:
            if request.headers.get("content-type", "").startswith("application/json"):
                patch = json.loads(body or b"{}")
                if not isinstance(patch, dict):
                    raise ConfigError("settings patch must be a JSON object")
            else:
                patch = patch_builder(_form(body), service.ctx.cfg_mgr.raw(), service.ctx.cfg)
            cfg = await run_in_threadpool(service.ctx.cfg_mgr.update, patch)
        except (ConfigError, ValueError) as exc:
            return respond(request, {"error": str(exc)}, 400)
        return respond(request, {"ok": True, "version": service.ctx.cfg_mgr.version}, 200, "Settings saved.")

    @app.post("/api/settings")
    async def settings_json(request: Request):  # type: ignore[no-untyped-def]
        return await apply(request, lambda *_: {})

    @app.post("/settings/schedule")
    async def settings_schedule(request: Request):  # type: ignore[no-untyped-def]
        return await apply(request, _schedule_patch)

    @app.post("/settings/cameras")
    async def settings_cameras(request: Request):  # type: ignore[no-untyped-def]
        return await apply(request, _cameras_patch)

    @app.post("/settings/processing")
    async def settings_processing(request: Request):  # type: ignore[no-untyped-def]
        return await apply(request, _processing_patch)

    @app.post("/settings/storage")
    async def settings_storage(request: Request):  # type: ignore[no-untyped-def]
        return await apply(request, _storage_patch)

    return app


def PlainReject(message: str, status: int) -> Response:
    return Response(message, status_code=status, media_type="text/plain")


def flash_pop(flash: list[str]) -> list[str]:
    out = list(flash)
    flash.clear()
    return out


def _form(body: bytes) -> dict[str, str]:
    return {k: v[-1] for k, v in parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True).items()}


def _flt(form: dict[str, str], key: str) -> float:
    try:
        return float(form[key])
    except (KeyError, ValueError) as exc:
        raise ConfigError(f"{key} must be a number") from exc


def _schedule_patch(form: dict[str, str], raw: dict, cfg: Config) -> dict:
    sched = {}
    for day in WEEKDAYS:
        windows = []
        for part in filter(None, (p.strip() for p in form.get(f"sched_{day}", "").split(","))):
            start, sep, end = part.partition("-")
            if not sep:
                raise ConfigError(f"{DAY_LABEL[day]}: use HH:MM-HH:MM, got {part!r}")
            windows.append({"start": start.strip(), "end": end.strip()})
        sched[day] = windows
    return {"timezone": form.get("timezone", cfg.timezone).strip(), "schedule": sched,
            "automatic_recording": form.get("automatic_recording") == "on"}


def _cameras_patch(form: dict[str, str], raw: dict, cfg: Config) -> dict:
    cams = []
    for c in raw.get("cameras", []):
        cid = c["id"]
        c = dict(c)
        c["name"] = form.get(f"cam_{cid}_name", c.get("name", cid)).strip()
        c["enabled"] = form.get(f"cam_{cid}_enabled") == "on"
        c["sensitivity"] = _flt(form, f"cam_{cid}_sensitivity")
        parts = [p.strip() for p in form.get(f"cam_{cid}_roi", "0,0,1,1").split(",")]
        try:
            c["roi"] = [float(p) for p in parts]
        except ValueError as exc:
            raise ConfigError(f"{cid}: ROI must be four numbers x0,y0,x1,y1") from exc
        cams.append(c)
    return {"cameras": cams}


def _processing_patch(form: dict[str, str], raw: dict, cfg: Config) -> dict:
    return {"clips": {"minimum_s": _flt(form, "minimum_s"), "pre_s": _flt(form, "pre_s"),
                      "post_s": _flt(form, "post_s"), "merge_gap_s": _flt(form, "merge_gap_s")},
            "motion": {"sample_fps": _flt(form, "sample_fps")}}


def _storage_patch(form: dict[str, str], raw: dict, cfg: Config) -> dict:
    return {"retention_days": _flt(form, "retention_days"), "reserve_free_gb": _flt(form, "reserve_free_gb"),
            "cleanup_enabled": form.get("cleanup_enabled") == "on"}


# ------------------------------------------------------------------ rendering

def e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _gb(kb: int | None) -> str:
    return "unknown" if kb is None else f"{kb / 1024 / 1024:.1f} GB"


def render_status(snap: dict[str, Any], cfg: Config) -> str:
    rows = []
    for c in snap["cameras"]:
        observed = c["observed"]
        if c["stale"] and observed != "unknown":
            age = "never" if c["age_s"] is None else f"{c['age_s']:.0f}s ago"
            observed_txt = f"{observed} (STALE, last seen {age})"
        else:
            observed_txt = observed
        therm = {True: "OVERHEATING", False: "ok", None: "unknown"}[c["overheating"]]
        cr = c["command_result"] or {}
        pending = (f"awaiting confirmation ({cr.get('error')})" if cr and not cr.get("confirmed") and cr.get("error")
                   else "")
        match = "match" if (c["requested"] == "recording") == (observed == "recording") else "MISMATCH"
        controls = "".join(
            f'<form method="post" action="/api/cameras/{e(c["id"])}/{act}" class="inline">'
            f'<input type="hidden" name="csrf_token" value="{{TOKEN}}">'
            f'<button type="submit" aria-label="{lbl} {e(c["name"])}">{lbl}</button></form>'
            for act, lbl in (("start", "Start"), ("stop", "Stop")))
        rows.append(
            f"<tr><th scope=\"row\">{e(c['name'])}{'' if c['enabled'] else ' (disabled)'}</th>"
            f"<td>{e(c['requested'])} <small>({e(c['requested_reason'])})</small></td>"
            f"<td><strong>{e(observed_txt)}</strong> <small>{match}</small> {e(pending)}</td>"
            f"<td>{e(c['observed_at'] or 'never')}</td><td>{_gb(c['sd_remaining_kb'])} free of "
            f"{_gb(c['sd_capacity_kb'])}</td><td>{therm}</td>"
            f"<td>{c['pending_downloads']} file(s), {c['pending_bytes'] / 1e9:.2f} GB</td>"
            f"<td>{e(c['error'] or '')}{' <b>(auto-recovery paused)</b>' if c['escalated'] else ''}</td>"
            f"<td>{controls}</td></tr>")
    alerts = "".join(f"<li class=\"{e(a['severity'])}\"><strong>{e(a['severity'])}</strong>: {e(a['message'])} "
                     f"<small>(since {e(a['first_seen'])}, seen {a['count']}x)</small></li>" for a in snap["alerts"]) \
        or "<li>No errors requiring attention.</li>"
    dls = "".join(f"<li>{e(k.split(':', 1)[1])}: {v.get('bytes', 0) / 1e6:.1f} / {v.get('total', 0) / 1e6:.1f} MB"
                  f" ({v.get('rate_bps', 0) / 1e6:.1f} MB/s)</li>" for k, v in snap["downloads"].items()) \
        or "<li>No download in progress.</li>"
    ans = "".join(f"<li>{e(k.split(':', 1)[1])}: {v.get('fraction', 0) * 100:.0f}%</li>"
                  for k, v in snap["analysis"].items()) or "<li>No analysis running.</li>"
    clips = snap["clips"]
    warn = ("<p role=\"note\"><strong>Warning:</strong> original and backup roots are on the same volume; "
            "that does not protect against disk failure.</p>") if snap["backup_same_volume_warning"] else ""
    return (
        f"<section aria-labelledby=\"h-cams\"><h2 id=\"h-cams\">Cameras</h2>"
        f"<p>Automatic recording: <strong>{'ON' if snap['automatic_recording'] else 'OFF'}</strong> &middot; "
        f"timezone {e(snap['timezone'])} &middot; page time {e(snap['now'])}. "
        "<em>Requested</em> is what the schedule or a button asked for; <em>observed</em> is what the camera "
        "reported. A button press is not success until the camera is observed recording.</p>"
        "<table><caption>Camera status</caption><thead><tr><th scope=\"col\">Camera</th>"
        "<th scope=\"col\">Requested</th><th scope=\"col\">Observed</th><th scope=\"col\">Last observed (UTC)</th>"
        "<th scope=\"col\">SD space</th><th scope=\"col\">Temperature</th><th scope=\"col\">Awaiting download</th>"
        "<th scope=\"col\">Last error</th><th scope=\"col\">Controls</th></tr></thead><tbody>"
        + "".join(rows) + "</tbody></table></section>"
        f"<section aria-labelledby=\"h-proc\"><h2 id=\"h-proc\">Storage and processing</h2>"
        f"<p>Useful clips: <strong>{clips['count']}</strong>, total {clips['duration_s'] / 60:.1f} min. "
        f"Media by state: {e(json.dumps(snap['media_counts']))}. Jobs: {e(json.dumps(snap['jobs']))}. "
        f"Camera cleanup: <strong>{'ENABLED' if snap['cleanup_enabled'] else 'disabled'}</strong>.</p>{warn}"
        f"<h3>Download progress</h3><ul>{dls}</ul><h3>Motion-analysis progress</h3><ul>{ans}</ul></section>"
        f"<section aria-labelledby=\"h-err\"><h2 id=\"h-err\">Errors requiring attention</h2><ul>{alerts}</ul></section>")


def render_page(service: Service, token: str, flash: list[str] | None = None, error: str | None = None) -> str:
    cfg = service.ctx.cfg
    snap = service.snapshot()
    status = render_status(snap, cfg).replace("{TOKEN}", e(token))
    tok = f'<input type="hidden" name="csrf_token" value="{e(token)}">'
    msgs = "".join(f"<p role=\"status\" class=\"flash\">{e(m)}</p>" for m in (flash or []))
    if error:
        msgs += f"<p role=\"alert\" class=\"error\"><strong>Not saved:</strong> {e(error)} (previous settings kept)</p>"
    sched = "".join(
        f'<p><label for="sched_{d}">{DAY_LABEL[d]} windows (HH:MM-HH:MM, comma separated; blank = off)</label> '
        f'<input id="sched_{d}" name="sched_{d}" value="{e(", ".join(w.start + "-" + w.end for w in cfg.schedule.get(d, ())))}"></p>'
        for d in WEEKDAYS)
    cams = "".join(
        f'<fieldset><legend>{e(c.name)} ({e(c.id)})</legend>'
        f'<p><label for="cam_{c.id}_name">Name</label> <input id="cam_{c.id}_name" name="cam_{c.id}_name" value="{e(c.name)}"></p>'
        f'<p><label><input type="checkbox" name="cam_{c.id}_enabled" {"checked" if c.enabled else ""}> Enabled</label></p>'
        f'<p><label for="cam_{c.id}_sensitivity">Motion sensitivity (1 low - 10 high)</label> '
        f'<input id="cam_{c.id}_sensitivity" name="cam_{c.id}_sensitivity" type="number" step="0.5" min="1" max="10" value="{c.sensitivity}"></p>'
        f'<p><label for="cam_{c.id}_roi">Region of interest (x0,y0,x1,y1 as fractions)</label> '
        f'<input id="cam_{c.id}_roi" name="cam_{c.id}_roi" value="{e(",".join(str(v) for v in c.roi))}"></p></fieldset>'
        for c in cfg.cameras)
    clipc = cfg.clips
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Pottery studio recorder</title>
<style>body{{font-family:system-ui,sans-serif;margin:1.5rem;max-width:80rem}}table{{border-collapse:collapse;width:100%}}
th,td{{border:1px solid #888;padding:.35rem;text-align:left;vertical-align:top}}form.inline{{display:inline}}
button{{padding:.4rem .8rem;margin:.1rem}}label{{display:inline-block;min-width:22rem}}.error{{color:#900}}.flash{{color:#063}}
fieldset{{margin:.5rem 0}}a:focus,button:focus,input:focus{{outline:3px solid #05f}}</style></head><body>
<header><h1>Pottery studio recorder</h1><p>Local dashboard. Offline-capable; loopback only.</p></header><main>
{msgs}
<section aria-labelledby="h-ctl"><h2 id="h-ctl">Recording controls</h2>
<form method="post" action="/api/cameras/all/start" class="inline">{tok}<button type="submit">Start all cameras</button></form>
<form method="post" action="/api/cameras/all/stop" class="inline">{tok}<button type="submit">Stop all cameras</button></form>
<form method="post" action="/api/override/reset" class="inline">{tok}<button type="submit">Return to schedule (clear manual overrides)</button></form>
<p>Manual start/stop lasts until the next scheduled start or end, and works even when automatic recording is off.</p></section>
<div id="status" aria-live="polite">{status}</div>
<section aria-labelledby="h-set"><h2 id="h-set">Settings</h2>
<form method="post" action="/settings/schedule"><fieldset><legend>Recording schedule</legend>{tok}
<p><label for="timezone">Studio timezone (IANA name)</label> <input id="timezone" name="timezone" value="{e(cfg.timezone)}"></p>
<p><label><input type="checkbox" name="automatic_recording" {"checked" if cfg.automatic_recording else ""}> Automatic recording enabled</label></p>
{sched}<button type="submit">Save schedule</button></fieldset></form>
<form method="post" action="/settings/cameras"><fieldset><legend>Cameras: names, enable, motion sensitivity, region</legend>{tok}{cams}
<button type="submit">Save cameras</button></fieldset></form>
<form method="post" action="/settings/processing"><fieldset><legend>Motion detection and clips</legend>{tok}
<p><label for="minimum_s">Minimum activity duration (s)</label> <input id="minimum_s" name="minimum_s" type="number" step="0.1" min="0" value="{clipc.minimum_s}"></p>
<p><label for="pre_s">Padding before activity (s)</label> <input id="pre_s" name="pre_s" type="number" step="0.5" min="0" value="{clipc.pre_s}"></p>
<p><label for="post_s">Padding after activity (s)</label> <input id="post_s" name="post_s" type="number" step="0.5" min="0" value="{clipc.post_s}"></p>
<p><label for="merge_gap_s">Merge activity closer than (s)</label> <input id="merge_gap_s" name="merge_gap_s" type="number" step="0.5" min="0" value="{clipc.merge_gap_s}"></p>
<p><label for="sample_fps">Analysis sample rate (frames/s)</label> <input id="sample_fps" name="sample_fps" type="number" step="0.1" min="0.2" max="10" value="{cfg.motion.sample_fps}"></p>
<button type="submit">Save processing settings</button></fieldset></form>
<form method="post" action="/settings/storage"><fieldset><legend>Storage, retention and camera cleanup</legend>{tok}
<p><label for="retention_days">Keep verified originals and backups for (days)</label> <input id="retention_days" name="retention_days" type="number" step="1" min="0" value="{cfg.retention_days:g}"></p>
<p><label for="reserve_free_gb">Free disk reserve (GB)</label> <input id="reserve_free_gb" name="reserve_free_gb" type="number" step="1" min="0" value="{cfg.reserve_free_gb:g}"></p>
<p><label><input type="checkbox" name="cleanup_enabled" {"checked" if cfg.cleanup_enabled else ""}> Automatically delete camera files after verified download, backup and clips (leave OFF until hardware validation is complete)</label></p>
<button type="submit">Save storage settings</button></fieldset></form>
<p>Folders (ingest, backup, clips, state) and retry limits are set in the validated config file
<code>{e(service.ctx.cfg_mgr.path)}</code>; they are shown here read-only:
ingest <code>{e(service.ctx.paths['ingest_root'])}</code>, backup <code>{e(service.ctx.paths['backup_root'])}</code>,
clips <code>{e(service.ctx.paths['clips_root'])}</code>.</p></section></main>
<script>setInterval(function(){{fetch('/fragment/status',{{headers:{{'Accept':'text/html'}}}}).then(function(r){{return r.text();}}).then(function(t){{document.getElementById('status').innerHTML=t.split('{{TOKEN}}').join({json.dumps(token)});}}).catch(function(){{}});}},5000);</script>
</body></html>"""
