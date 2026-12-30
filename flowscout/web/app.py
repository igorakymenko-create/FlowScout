"""Local operator UI: FastAPI backend + a static vanilla-JS frontend.

Run with: python -m flowscout.web  (or: uvicorn flowscout.web.app:app)
Then open http://127.0.0.1:8787

No auth, no hosted secret storage -- this reads/writes the same
.env.local and configs/*.json already used by the CLI. Deliberate
scope: a local tool for one operator on their own machine, not a
hosted multi-tenant product (see ROADMAP.md).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, UploadFile, Form
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import assemble, credentials
from . import runs as runs_module
from .. import project_state as project_state_module
from .. import defaults
from ..api_calls import DEFAULT_IGNORED_CONTENT_TYPES
from ..dotenv import load_dotenv, reload_dotenv
from .. import embeddings
from ..tcms import TcmsFileError, load_tcms_csv
from ..field_detect import detect_fields
from ..gap_analysis import DEFAULT_THRESHOLD

load_dotenv(".env.local", ".env")

app = FastAPI(title="FlowScout Operator UI")
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "testserver"}


@app.middleware("http")
async def own_page_only(request: Request, call_next):
    """Another site open in the same browser must not reach this server: it could start a crawl of its own pages with
    the operator's variables as passwords. A request with a foreign Origin is refused, and one that came to a name
    that is not this machine (a rebound DNS name). `serve --host` with another address lifts the second check."""
    host = urlsplit("//" + request.headers.get("host", "")).hostname or ""
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        return JSONResponse({"detail": "refused: the request comes from another site"}, status_code=403)
    if host not in _LOCAL_HOSTS and not os.environ.get("FLOWSCOUT_ANY_HOST"):
        return JSONResponse({"detail": f"refused: open the UI as http://127.0.0.1, not {host}"}, status_code=403)
    if request.url.path.startswith("/api/"):
        reload_dotenv(".env.local", ".env")          # a variable added while the server runs counts from now
    return await call_next(request)

_STATIC_DIR = Path(__file__).parent / "static"


def form_defaults() -> dict:
    """What the page's fields hold when a config does not say: from the code, never typed into the page."""
    return {"max_depth": defaults.MAX_DEPTH, "max_states": defaults.MAX_STATES, "max_flows": defaults.MAX_FLOWS,
            "max_breadth_per_state": defaults.MAX_BREADTH_PER_STATE, "max_action_repeat": defaults.MAX_ACTION_REPEAT,
            "action_timeout": defaults.ACTION_TIMEOUT_MS / 1000, "api_wait": defaults.API_WAIT_MS / 1000,
            "stable_quiet": defaults.STABLE_QUIET_MS / 1000, "max_seed_urls": defaults.MAX_SEED_URLS,
            "excursion_depth": defaults.EXCURSION_MAX_DEPTH, "excursion_breadth": defaults.EXCURSION_MAX_BREADTH,
            "similar_level": defaults.SEMANTIC_THRESHOLD, "record_api_calls": True, "otel_kind": "tempo",
            "ignore_types": list(DEFAULT_IGNORED_CONTENT_TYPES)}


@app.get("/api/status")
def status():
    # gap_default_threshold is served rather than duplicated in the UI:
    # it's been recalibrated once already (0.75 -> 0.74, when gap matching
    # moved from flow-level to action-level), and a hardcoded copy in the
    # form silently disagreed with the CLI until it was caught by hand.
    #
    # embeddings_providers (Aug 2026): one row per known provider, not
    # just Gemini -- see embeddings.py's module docstring for why
    # (Gemini isn't the only key an operator might have; Anthropic users
    # in particular have no Gemini key by default and would reach for
    # Voyage AI, Anthropic's own recommended embeddings partner, instead).
    # gemini_key_configured kept alongside for anything still reading the
    # old field name.
    providers = embeddings.provider_status()
    return {"gemini_key_configured": providers["gemini"]["configured"],
            "embeddings_providers": providers,
            "default_max_depth": defaults.MAX_DEPTH, "defaults": form_defaults(), "secret_field": credentials.SECRET_FIELD, "plain_field": credentials.PLAIN_FIELD,
            "kept_value": credentials.KEPT,
            "gap_default_threshold": DEFAULT_THRESHOLD}


@app.get("/api/env")
def env_set(name: str):
    """Whether a variable is set, never its value."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise HTTPException(400, "not a variable name")
    return {"set": bool(os.environ.get(name))}


@app.get("/api/configs")
def list_configs():
    """Saved run configs (configs/*.json) -- lets the UI offer 'load a
    previous config' instead of everyone typing limits/domains from
    scratch every time. No cap on how many -- it's just files in a
    directory; a long list is a UI-polish problem to revisit if it ever
    actually happens, not something worth pre-solving."""
    out = []
    if assemble.CONFIGS_DIR.exists():
        for p in sorted(assemble.CONFIGS_DIR.glob("*.json")):
            try:
                config, kept = credentials.for_page(json.loads(p.read_text(encoding="utf-8")))
                out.append({"name": p.stem, "config": config, "kept": kept, "rev": _revision(p)})
            except Exception:
                continue
    return out


def _revision(path: Path) -> str:
    """Which text of a settings file a page was given; "" when there is no file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16] if path.exists() else ""


@app.put("/api/configs/{name}")
async def save_config(name: str, config: dict, rev: str | None = None):
    """`rev` is what the page opened ("" for a new name): another tab or an editor that has written the file since is
    never overwritten unnoticed. Without `rev` (a script, the previous page) the file is written as before."""
    try:
        if rev is not None and rev != _revision(assemble.config_path(name)):
            raise HTTPException(409, "the settings file is not the one this page opened")
        saved = assemble.save_config(name, config)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"name": saved, "rev": _revision(assemble.config_path(saved))}


@app.delete("/api/configs/{name}")
def delete_config(name: str):
    try:
        return {"deleted": assemble.delete_config(name)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except FileNotFoundError:
        raise HTTPException(404, "config not found") from None


@app.post("/api/detect-fields")
async def post_detect_fields(body: dict):
    """Read-only visit to `start_url` (see field_detect.py) so an
    operator filling in Credentials can see the site's own field
    name/id/placeholder instead of guessing what a config key needs to
    match. Runs sync Playwright in a worker thread -- short enough
    (one page load, at most one click) to await directly rather than
    needing the background-run + poll pattern runs.py uses for full
    crawls."""
    start_url = (body or {}).get("start_url", "").strip()
    if not start_url:
        raise HTTPException(400, "start_url is required")
    result = await asyncio.to_thread(detect_fields, start_url)
    return result


@app.post("/api/runs")
async def create_run(request: Request, saved: str = "", baseline: str = "record"):
    """Two request shapes, both supported: a plain JSON body (the
    original contract -- kept working unchanged so nothing that already
    calls this breaks), or multipart/form-data with a `config` field
    (the same JSON, as a string) plus an optional `tcms` file and
    `gap_threshold` -- attaching a TCMS export at crawl-creation time
    (Aug 2026) so one request produces one report with flows AND gap
    analysis already in it. This is the step that makes a crawl usable
    from CI without a human in the loop afterward: the alternative is
    "start a crawl, poll for it, then make a second call and poll for
    that too" (still available -- see POST /api/runs/{id}/gap -- for a
    run that didn't have a TCMS attached up front)."""
    content_type = request.headers.get("content-type", "")
    tcms_path = None
    gap_threshold = None
    tcms_encoding = None

    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        raw_config = form.get("config")
        if raw_config is None:
            raise HTTPException(400, "config field is required")
        try:
            config = json.loads(raw_config)
        except json.JSONDecodeError as exc:
            raise HTTPException(400, f"config must be valid JSON: {exc}") from None
        gap_threshold = form.get("gap_threshold")
        tcms_encoding = str(form.get("tcms_encoding") or "").strip() or None
        tcms_file = form.get("tcms")
        if tcms_file is not None and getattr(tcms_file, "filename", ""):
            with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as tmp:
                shutil.copyfileobj(tcms_file.file, tmp)
                tcms_path = tmp.name
            try:
                load_tcms_csv(tcms_path, tcms_encoding)   # told now, not after the crawl
            except TcmsFileError as exc:
                Path(tcms_path).unlink(missing_ok=True)
                raise HTTPException(400, str(exc).replace(tcms_path, tcms_file.filename)) from None
    else:
        config = await request.json()

    try:
        run_id = assemble.create_run(config, saved=saved, baseline=baseline, tcms_path=tcms_path,
                                     gap_threshold=gap_threshold, tcms_encoding=tcms_encoding)
    except assemble.AlreadyRunning:
        raise                                # 409, below
    except ValueError as exc:                # and which setting it is, for the page's own words
        return JSONResponse({"detail": str(exc), **runs_module.reason(None, str(exc))}, status_code=400)
    return {"run_id": run_id}


@app.exception_handler(assemble.AlreadyRunning)
async def already_running(request: Request, exc: assemble.AlreadyRunning):
    return JSONResponse({"detail": str(exc), "run_id": exc.run_id}, status_code=409)


@app.get("/api/active")
def active():
    return runs_module.active()


@app.post("/api/runs/{run_id}/stop")
def stop_run(run_id: str):
    accepted = assemble.request_stop(run_id)
    if accepted is None:
        raise HTTPException(404, "nothing of this run is going on")
    if not accepted:
        raise HTTPException(409, "the run is already writing its result")
    return {"stopping": run_id}


@app.post("/api/runs/{run_id}/save-baseline")
def save_baseline(run_id: str):
    try:
        assemble.save_as_baseline(run_id)
    except FileNotFoundError:
        raise HTTPException(404, "run not found") from None
    except assemble.AlreadyRunning:
        raise
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"saved": run_id}


@app.get("/api/runs/{run_id}/found")
def get_found(run_id: str):
    result = runs_module.found(run_id)
    if result is None:
        raise HTTPException(404, "no result for this run")
    return result


@app.get("/api/runs")
def list_runs():
    return runs_module.list_runs()


@app.get("/api/runs/{run_id}")
def get_run(run_id: str):
    info = runs_module.get_run_status(run_id)
    if info is None:
        raise HTTPException(404, "run not found")
    return info


@app.delete("/api/runs/{run_id}")
def delete_run(run_id: str):
    try:
        runs_module.delete_run(run_id)
    except FileNotFoundError:
        raise HTTPException(404, "run not found") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"deleted": run_id}


@app.get("/api/runs/{run_id}/report", response_class=HTMLResponse)
def get_report(run_id: str):
    path = runs_module.get_run_dir(run_id) / "report.html"
    if not path.exists():
        raise HTTPException(404, "report not ready yet")
    # no-store (Aug 2026): found live -- resume_flow's own
    # window.location.reload() (see report.py's _resume_script_html)
    # re-navigated to this exact URL after a real, confirmed-on-disk
    # update (flows.json genuinely had the new flows), but the browser
    # served a cached copy of the OLD report anyway, since this
    # endpoint's response carried no cache directive at all and this
    # content genuinely changes underneath the same URL over a run's
    # lifetime (gap uploads, and now resume). Every consumer of this
    # endpoint needs a fresh copy every time, not just this one caller.
    return HTMLResponse(content=path.read_text(encoding="utf-8"),
                         headers={"Cache-Control": "no-store"})


@app.get("/api/runs/{run_id}/report/download")
def download_report(run_id: str):
    try:
        name, html = assemble.download_report(run_id)
    except FileNotFoundError:
        raise HTTPException(404, "report not ready yet") from None
    return HTMLResponse(content=html, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                               "Cache-Control": "no-store"})


@app.get("/api/runs/{run_id}/map", response_class=HTMLResponse)
def get_map(run_id: str):
    try:
        return HTMLResponse(content=assemble.map_page(run_id), headers={"Cache-Control": "no-store"})
    except FileNotFoundError:
        raise HTTPException(404, "run not found") from None
    except ValueError as exc:                  # flow_map.MapError: nothing to draw
        raise HTTPException(400, str(exc)) from None


@app.get("/api/runs/{run_id}/flows")
def get_flows(run_id: str):
    path = runs_module.get_run_dir(run_id) / "flows.json"
    if not path.exists():
        raise HTTPException(404, "flows.json not found")
    return JSONResponse(json.loads(path.read_text(encoding="utf-8")))


@app.get("/api/runs/{run_id}/gap")
def get_gap(run_id: str):
    path = runs_module.get_run_dir(run_id) / "gap_analysis.json"
    if not path.exists():
        raise HTTPException(404, "no gap analysis for this run yet")
    return JSONResponse(json.loads(path.read_text(encoding="utf-8")))


@app.get("/api/runs/{run_id}/changes")
def get_changes(run_id: str):
    """Longitudinal diff against this project's previous run -- see
    change_detection.py. Written automatically at crawl time (not on
    demand like gap analysis), so 404 here means either this run is the
    project's first (a baseline, not a missing feature) or it simply
    hasn't finished yet."""
    path = runs_module.get_run_dir(run_id) / "change_report.json"
    if not path.exists():
        raise HTTPException(404, "no change report for this run")
    return JSONResponse(json.loads(path.read_text(encoding="utf-8")))


@app.post("/api/runs/{run_id}/gap")
async def post_gap(run_id: str, tcms: UploadFile, threshold: float | None = Form(None),
                   tcms_encoding: str = Form("")):
    if not (runs_module.get_run_dir(run_id) / "flows.json").exists():
        raise HTTPException(404, "run not found or not completed yet")
    with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as tmp:
        shutil.copyfileobj(tcms.file, tmp)
        tmp_path = tmp.name
    try:
        gap = assemble.run_gap_analysis(run_id, tmp_path, threshold=DEFAULT_THRESHOLD if threshold is None else threshold,
                                        tcms_encoding=tcms_encoding or None)
    except Exception as exc:
        raise HTTPException(400, f"gap analysis failed: {exc}") from None
    finally:
        Path(tmp_path).unlink(missing_ok=True)
    return gap.to_json()


def _delta(result: dict) -> dict:
    return {**result["delta"], "stopped": True} if result.get("stopped") else result["delta"]


@app.post("/api/runs/{run_id}/resume")
async def resume_flow(run_id: str, body: dict):
    """Continue exploring from one specific BLOCKED (resumable) flow
    with adjusted limits, instead of re-crawling the whole config --
    see crawler.resume_flow()'s own docstring for exactly which BLOCKED
    reasons this applies to. `body`: {"flow_id": int, "limits": {...}}
    -- `limits` is a partial override (e.g. just {"max_depth": 12}),
    merged over the run's own original limits; an "allow_mutating" key
    inside it is accepted too, applied as a top-level override the same
    way (not nested under limits in the config schema)."""
    flow_id = body.get("flow_id")
    if flow_id is None:
        raise HTTPException(400, "flow_id is required")
    limit_overrides = body.get("limits") or {}
    try:
        result = await asyncio.to_thread(assemble.resume_flow_in_run, run_id, int(flow_id), limit_overrides)
    except FileNotFoundError:
        raise HTTPException(404, "run not found") from None
    except assemble.AlreadyRunning:
        raise                                # 409, below
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"summary": result["run"].summary(), "delta": _delta(result)}


@app.post("/api/runs/{run_id}/resume-all")
async def resume_all_endpoint(run_id: str, body: dict):
    """Resumes EVERY currently-resumable flow in this run, one at a
    time (see assemble.resume_all_blocked_in_run's own docstring for
    why this can't be parallel) -- automates clicking "Resume this
    flow" once per blocked flow. `body`: {"depth_increment": int,
    "allow_mutating": bool | null} -- depth_increment (default 5) is
    added to EACH flow's own current depth, not one shared max_depth;
    allow_mutating, when given, applies uniformly to every flow in the
    batch. Response includes a per-flow {flow_id, status, detail?}
    breakdown alongside the run summary, so a partial failure (one
    genuinely errored site interaction) doesn't read as the whole
    batch having silently done nothing."""
    depth_increment = int(body.get("depth_increment", 5))
    allow_mutating = body.get("allow_mutating")
    if allow_mutating is not None:
        allow_mutating = bool(allow_mutating)
    try:
        result = await asyncio.to_thread(
            assemble.resume_all_blocked_in_run, run_id, depth_increment, allow_mutating)
    except FileNotFoundError:
        raise HTTPException(404, "run not found") from None
    except assemble.AlreadyRunning:
        raise                                # 409, below
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"summary": result["run"].summary(), "results": result["results"], "delta": _delta(result)}


@app.post("/api/runs/{run_id}/explore-combination")
async def explore_combination_endpoint(run_id: str, body: dict):
    """Apply several is_choice candidates from one already-known state
    TOGETHER, then keep exploring normally from wherever that lands --
    see crawler.explore_combination()'s own docstring for why this
    exists (a page gated behind several parameters set at once is
    invisible to the crawler's own one-action-at-a-time DFS; a human
    who knows the right combination hands it over directly instead of
    FlowScout guessing at it). `body`: {"state_fp": str,
    "candidate_indices": [int, ...], "limits": {...}} -- `limits`
    same partial-override shape as /resume above."""
    state_fp = body.get("state_fp")
    if not state_fp:
        raise HTTPException(400, "state_fp is required")
    candidate_indices = body.get("candidate_indices") or []
    if not candidate_indices:
        raise HTTPException(400, "candidate_indices must be a non-empty list")
    limit_overrides = body.get("limits") or {}
    try:
        result = await asyncio.to_thread(
            assemble.explore_combination_in_run, run_id, state_fp,
            [int(i) for i in candidate_indices], limit_overrides)
    except FileNotFoundError:
        raise HTTPException(404, "run not found") from None
    except assemble.AlreadyRunning:
        raise                                # 409, below
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(422, str(exc)) from None
    return {"summary": result["run"].summary(), "delta": _delta(result)}


@app.post("/api/runs/{run_id}/explore-combinations-pairwise")
async def explore_combinations_pairwise_endpoint(run_id: str, body: dict):
    """Automatically generate and apply a PAIRWISE covering set of
    combinations across every is_choice group at one already-known
    state, instead of a human hand-picking one set at a time via
    /explore-combination above -- see
    crawler.explore_combinations_pairwise()'s own docstring. `body`:
    {"state_fp": str, "limits": {...}} -- no candidate_indices; the
    combination plan is generated automatically from the state's own
    choice groups."""
    state_fp = body.get("state_fp")
    if not state_fp:
        raise HTTPException(400, "state_fp is required")
    limit_overrides = body.get("limits") or {}
    try:
        result = await asyncio.to_thread(
            assemble.explore_combinations_pairwise_in_run, run_id, state_fp, limit_overrides)
    except FileNotFoundError:
        raise HTTPException(404, "run not found") from None
    except assemble.AlreadyRunning:
        raise                                # 409, below
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(422, str(exc)) from None
    return {"summary": result["run"].summary(), "delta": _delta(result), "pairwise": result["pairwise"]}


@app.get("/api/projects/{project}/state")
def get_project_state(project: str, variant: str = ""):
    """The durable cross-run record (identity.py + project_state.py) --
    what flows have been seen, and what an operator has confirmed about
    them. Separate from any single run's flows.json.

    `variant` scopes it to one configuration of the project (a customer
    tenant, a feature-flag set, an environment) -- see
    project_state.state_path. Omitted means the unscoped state file,
    which is what every project written before variants existed uses."""
    from dataclasses import asdict
    state = project_state_module.load(project, variant)
    return {"project": state.project, "start_url": state.start_url, "variant": state.variant,
            "flows": {k: asdict(v) for k, v in state.flows.items()}}


@app.post("/api/projects/{project}/confirm")
async def confirm_link(project: str, body: dict):
    identity = body.get("identity")
    tcms_id = body.get("tcms_id")
    if not identity or not tcms_id:
        raise HTTPException(400, "identity and tcms_id are required")
    assemble.confirm_tcms_link(project, identity, tcms_id, str(body.get("variant") or "").strip())
    return {"ok": True}


@app.post("/api/projects/{project}/approve")
async def approve_flow(project: str, body: dict):
    identity = body.get("identity")
    if not identity:
        raise HTTPException(400, "identity is required")
    assemble.set_approved(project, identity, bool(body.get("approved", True)),
                              str(body.get("variant") or "").strip())
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index():
    return (_STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/old", response_class=HTMLResponse)
def previous_page():
    """The page before this one: what is not yet on the new page is done here."""
    return (_STATIC_DIR / "old.html").read_text(encoding="utf-8")


app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
