"""
ZEDEDA ZEDCloud Quality Dashboard — Backend
FastAPI server that polls Jira every 20 minutes and serves cached metrics.
"""

import os
import json
import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# ── Config ────────────────────────────────────────────────────────────────────
JIRA_BASE_URL  = os.environ.get("JIRA_BASE_URL", "https://zededa.atlassian.net")
JIRA_EMAIL     = os.environ.get("JIRA_EMAIL", "")
JIRA_API_TOKEN = os.environ.get("JIRA_API_TOKEN", "")
REFRESH_MIN    = int(os.environ.get("REFRESH_MINUTES", "20"))
PORT           = int(os.environ.get("PORT", "8080"))

CACHE_PATH     = Path("/tmp/quality_cache.json")
EVE_CACHE_PATH = Path("/tmp/eve_quality_cache.json")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("quality-dashboard")

app = FastAPI(title="ZEDCloud Quality Dashboard API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

# ── Jira helpers ─────────────────────────────────────────────────────────────

def jira_headers():
    import base64
    creds = base64.b64encode(f"{JIRA_EMAIL}:{JIRA_API_TOKEN}".encode()).decode()
    return {
        "Authorization": f"Basic {creds}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


async def jql_count(client: httpx.AsyncClient, jql: str) -> int:
    """Return total issue count for a JQL without fetching all issues."""
    resp = await client.post(
        f"{JIRA_BASE_URL}/rest/api/3/search",
        headers=jira_headers(),
        json={"jql": jql, "maxResults": 0, "fields": []},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json().get("total", 0)


async def jql_issues(
    client: httpx.AsyncClient,
    jql: str,
    fields: list[str],
    max_results: int = 100,
) -> tuple[int, list[dict]]:
    """Return (total, issues[]) for a JQL query."""
    resp = await client.post(
        f"{JIRA_BASE_URL}/rest/api/3/search",
        headers=jira_headers(),
        json={"jql": jql, "maxResults": max_results, "fields": fields},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    return data.get("total", 0), data.get("issues", [])


# ── Quarter helpers ───────────────────────────────────────────────────────────

def quarter_start() -> str:
    """Returns ISO date string for start of current quarter."""
    now = datetime.now(timezone.utc)
    q_month = ((now.month - 1) // 3) * 3 + 1
    return datetime(now.year, q_month, 1, tzinfo=timezone.utc).strftime("%Y-%m-%d")


def quarter_label() -> str:
    now = datetime.now(timezone.utc)
    q = (now.month - 1) // 3 + 1
    return f"Q{q} {now.year}"


# ── Data refresh ─────────────────────────────────────────────────────────────

async def refresh_metrics() -> dict:
    log.info("Refreshing metrics from Jira…")
    qs = quarter_start()

    try:
        async with httpx.AsyncClient() as client:
            # Run all queries concurrently
            (
                feat_result,
                exec_result,
                test_result,
                bug_ci_result,
                bug_csd_result,
                bug_zc_result,
                all_exec_result,
            ) = await asyncio.gather(
                # 1. Stories in ZEDCLOUD this quarter
                jql_issues(client,
                    f"project = ZEDCLOUD AND issuetype = Story AND created >= '{qs}' ORDER BY created DESC",
                    ["summary", "status", "fixVersions", "priority", "created"],
                    max_results=100),

                # 2. Test Executions in SYSTEST this quarter
                jql_issues(client,
                    f"project = SYSTEST AND issuetype = 'Test Execution' AND created >= '{qs}' ORDER BY created DESC",
                    ["summary", "status", "created", "assignee"],
                    max_results=100),

                # 3. Test Cases total count this quarter
                jql_count(client,
                    f"project = SYSTEST AND issuetype = 'Test' AND created >= '{qs}'"),

                # 4. Bugs – Escaped Defects (CI)
                jql_issues(client,
                    f"project = CI AND created >= '{qs}' ORDER BY priority ASC",
                    ["summary", "status", "priority", "created"],
                    max_results=100),

                # 5. Bugs – Internally Discovered (CSD)
                jql_issues(client,
                    f"project = CSD AND created >= '{qs}' ORDER BY priority ASC",
                    ["summary", "status", "priority", "created"],
                    max_results=100),

                # 6. Bugs – ZEDCLOUD project
                jql_issues(client,
                    f"project = ZEDCLOUD AND issuetype = Bug AND created >= '{qs}' ORDER BY priority ASC",
                    ["summary", "status", "priority", "created"],
                    max_results=100),

                # 7. All Test Executions ever (for regression trend - last 90 days)
                jql_issues(client,
                    "project = SYSTEST AND issuetype = 'Test Execution' AND created >= -90d ORDER BY created ASC",
                    ["summary", "status", "created"],
                    max_results=100),
            )

    except httpx.HTTPStatusError as e:
        log.error(f"Jira API error: {e.response.status_code} — {e.response.text[:200]}")
        raise
    except Exception as e:
        log.error(f"Error fetching from Jira: {e}")
        raise

    # ── Process features ──────────────────────────────────────────────────────
    feat_total, feat_issues = feat_result
    feat_by_status: dict[str, int] = {}
    feat_list = []
    for issue in feat_issues:
        f = issue.get("fields", {})
        status_name = f.get("status", {}).get("name", "Unknown")
        feat_by_status[status_name] = feat_by_status.get(status_name, 0) + 1
        feat_list.append({
            "key":     issue["key"],
            "summary": f.get("summary", ""),
            "status":  status_name,
            "created": f.get("created", ""),
            "url":     f"{JIRA_BASE_URL}/browse/{issue['key']}",
        })

    # ── Process test executions ───────────────────────────────────────────────
    exec_total, exec_issues = exec_result
    exec_by_status: dict[str, int] = {}
    exec_list = []
    for issue in exec_issues:
        f = issue.get("fields", {})
        status_name = f.get("status", {}).get("name", "Unknown")
        exec_by_status[status_name] = exec_by_status.get(status_name, 0) + 1
        assignee = f.get("assignee") or {}
        exec_list.append({
            "key":      issue["key"],
            "summary":  f.get("summary", ""),
            "status":   status_name,
            "assignee": assignee.get("displayName", "—"),
            "created":  f.get("created", ""),
            "url":      f"{JIRA_BASE_URL}/browse/{issue['key']}",
        })

    # ── Process bugs ──────────────────────────────────────────────────────────
    ci_total, ci_issues   = bug_ci_result
    csd_total, csd_issues = bug_csd_result
    zc_bug_total, zc_bug_issues = bug_zc_result

    all_bugs = ci_issues + csd_issues + zc_bug_issues
    bug_total = ci_total + csd_total + zc_bug_total
    bug_by_priority: dict[str, int] = {}
    bug_by_status: dict[str, int]   = {}
    bug_list = []

    for issue in all_bugs:
        f = issue.get("fields", {})
        priority = (f.get("priority") or {}).get("name", "Unknown")
        status   = f.get("status", {}).get("name", "Unknown")
        bug_by_priority[priority] = bug_by_priority.get(priority, 0) + 1
        bug_by_status[status]     = bug_by_status.get(status, 0) + 1
        bug_list.append({
            "key":      issue["key"],
            "summary":  f.get("summary", ""),
            "status":   status,
            "priority": priority,
            "created":  f.get("created", ""),
            "url":      f"{JIRA_BASE_URL}/browse/{issue['key']}",
        })

    # ── Regression trend (last 90 days, by week) ──────────────────────────────
    _, all_exec = all_exec_result
    regression_trend = _build_weekly_trend(all_exec)

    metrics = {
        "quarter":      quarter_label(),
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
        "features": {
            "total":     feat_total,
            "by_status": feat_by_status,
            "items":     feat_list[:50],
        },
        "test_executions": {
            "total":     exec_total,
            "by_status": exec_by_status,
            "items":     exec_list[:50],
        },
        "test_cases": {
            "total_new_this_quarter": test_result,
        },
        "bugs": {
            "total":       bug_total,
            "escaped":     ci_total,
            "internal":    csd_total,
            "zedcloud":    zc_bug_total,
            "by_priority": bug_by_priority,
            "by_status":   bug_by_status,
            "items":       bug_list[:50],
        },
        "regression_trend": regression_trend,
    }

    # Save to cache
    CACHE_PATH.write_text(json.dumps(metrics, indent=2))
    log.info(f"ZC metrics refreshed. Features={feat_total}, TestExec={exec_total}, Bugs={bug_total}")
    return metrics


async def refresh_eve_metrics() -> dict:
    """Refresh EVE-OS quality metrics from Jira."""
    log.info("Refreshing EVE metrics from Jira…")
    qs = quarter_start()

    try:
        async with httpx.AsyncClient() as client:
            (
                feat_result,
                exec_result,
                vuln_result,
                bug_result,
            ) = await asyncio.gather(
                # 1. EVE feature stories (EV project)
                jql_issues(client,
                    f"project = EV AND issuetype = Story AND created >= '{qs}' ORDER BY created DESC",
                    ["summary", "status", "priority", "created"],
                    max_results=100),

                # 2. EVE test executions (SYSTEST with EVE in summary)
                jql_issues(client,
                    f"project = SYSTEST AND issuetype = 'Test Execution' AND summary ~ 'EVE' AND created >= '{qs}' ORDER BY created DESC",
                    ["summary", "status", "created", "assignee"],
                    max_results=100),

                # 3. EVE vulnerabilities (EVM project)
                jql_issues(client,
                    f"project = EVM AND created >= '{qs}' ORDER BY priority ASC",
                    ["summary", "status", "priority", "created"],
                    max_results=100),

                # 4. EVE bugs (EV project bugs)
                jql_issues(client,
                    f"project = EV AND issuetype = Bug AND created >= '{qs}' ORDER BY priority ASC",
                    ["summary", "status", "priority", "created"],
                    max_results=100),
            )
    except httpx.HTTPStatusError as e:
        log.error(f"Jira API error (EVE): {e.response.status_code} — {e.response.text[:200]}")
        raise
    except Exception as e:
        log.error(f"Error fetching EVE metrics from Jira: {e}")
        raise

    feat_total, feat_issues = feat_result
    exec_total, exec_issues = exec_result
    vuln_total, vuln_issues = vuln_result
    bug_total, bug_issues   = bug_result

    eve_metrics = {
        "quarter":      quarter_label(),
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
        "features": {
            "total":     feat_total,
            "items":     feat_issues[:50],
        },
        "test_executions": {
            "total":     exec_total,
            "items":     exec_issues[:50],
        },
        "vulnerabilities": {
            "total":     vuln_total,
            "items":     vuln_issues[:50],
        },
        "bugs": {
            "total":     bug_total,
            "items":     bug_issues[:50],
        },
    }

    EVE_CACHE_PATH.write_text(json.dumps(eve_metrics, indent=2))
    log.info(f"EVE metrics refreshed. Features={feat_total}, TestExec={exec_total}, Vulns={vuln_total}, Bugs={bug_total}")
    return eve_metrics


def _build_weekly_trend(exec_issues: list[dict]) -> list[dict]:
    """Group test executions by week and count done/in-progress/backlog."""
    from collections import defaultdict
    weeks: dict[str, dict] = defaultdict(lambda: {"done": 0, "in_progress": 0, "other": 0})
    for issue in exec_issues:
        created = issue.get("fields", {}).get("created", "")
        if not created:
            continue
        try:
            dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            # ISO week key
            week_key = dt.strftime("%Y-W%V")
            status = (issue.get("fields", {}).get("status", {}).get("name", "") or "").lower()
            if status == "done":
                weeks[week_key]["done"] += 1
            elif "progress" in status:
                weeks[week_key]["in_progress"] += 1
            else:
                weeks[week_key]["other"] += 1
        except Exception:
            continue
    return [{"week": k, **v} for k, v in sorted(weeks.items())]


# ── Scheduler ─────────────────────────────────────────────────────────────────
scheduler = AsyncIOScheduler()


@app.on_event("startup")
async def startup():
    if not JIRA_EMAIL or not JIRA_API_TOKEN:
        log.warning("JIRA_EMAIL or JIRA_API_TOKEN not set — API calls will fail.")
    else:
        # Initial refresh — both ZC and EVE metrics in parallel
        try:
            await asyncio.gather(
                refresh_metrics(),
                refresh_eve_metrics(),
                return_exceptions=True,
            )
        except Exception as e:
            log.error(f"Initial metrics refresh failed: {e}")

    # Schedule periodic refresh
    scheduler.add_job(
        refresh_metrics,
        "interval",
        minutes=REFRESH_MIN,
        id="refresh_metrics",
        replace_existing=True,
    )
    scheduler.add_job(
        refresh_eve_metrics,
        "interval",
        minutes=REFRESH_MIN,
        id="refresh_eve_metrics",
        replace_existing=True,
    )
    scheduler.start()
    log.info(f"Scheduler started — refreshing every {REFRESH_MIN} minutes.")


@app.on_event("shutdown")
async def shutdown():
    scheduler.shutdown(wait=False)


# ── API Routes ────────────────────────────────────────────────────────────────

@app.get("/api/metrics")
async def get_metrics():
    """Return cached metrics (fast — served from file cache)."""
    if CACHE_PATH.exists():
        return json.loads(CACHE_PATH.read_text())
    # No cache yet — do a live fetch
    try:
        return await refresh_metrics()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Jira unavailable: {e}")


@app.get("/api/eve-metrics")
async def get_eve_metrics():
    """Return cached EVE-OS quality metrics."""
    if EVE_CACHE_PATH.exists():
        return json.loads(EVE_CACHE_PATH.read_text())
    try:
        return await refresh_eve_metrics()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Jira unavailable: {e}")


@app.post("/api/refresh")
async def trigger_refresh():
    """Manually trigger a full data refresh (ZC + EVE)."""
    try:
        zc, eve = await asyncio.gather(
            refresh_metrics(),
            refresh_eve_metrics(),
        )
        return {"status": "ok", "refreshed_at": zc["refreshed_at"]}
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.get("/api/health")
async def health():
    cache_age_s: Optional[float] = None
    if CACHE_PATH.exists():
        mtime = CACHE_PATH.stat().st_mtime
        cache_age_s = (datetime.now().timestamp() - mtime)
    return {
        "status": "ok",
        "jira_configured": bool(JIRA_EMAIL and JIRA_API_TOKEN),
        "cache_age_seconds": cache_age_s,
    }


# ── Static frontend ───────────────────────────────────────────────────────────
FRONTEND_DIR = Path(__file__).parent.parent / "frontend"

if FRONTEND_DIR.exists():
    @app.get("/")
    async def serve_index():
        return FileResponse(str(FRONTEND_DIR / "index.html"))

    @app.get("/zedcloud.html")
    async def serve_zedcloud():
        return FileResponse(str(FRONTEND_DIR / "zedcloud.html"))

    @app.get("/eve.html")
    async def serve_eve():
        return FileResponse(str(FRONTEND_DIR / "eve.html"))

    # Serve other static assets (JS, CSS if any)
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="static")
else:
    @app.get("/")
    async def serve_index_fallback():
        return {"message": "Frontend not found. Place HTML files in the ../frontend/ directory."}


# ── Entry point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=PORT, reload=False)
