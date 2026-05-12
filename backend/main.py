"""
ZEDEDA ZEDCloud Quality Dashboard — Backend
FastAPI server that polls Jira every 20 minutes and serves cached metrics.
Stores historical snapshots in SQLite keyed by (product, period).
"""

import os
import json
import sqlite3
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

DB_PATH = Path("/tmp/quality_dashboard.db")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("quality-dashboard")

app = FastAPI(title="ZEDCloud Quality Dashboard API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

# ── SQLite ────────────────────────────────────────────────────────────────────

def db_init():
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS snapshots (
                product     TEXT NOT NULL,
                period      TEXT NOT NULL,
                data        TEXT NOT NULL,
                captured_at TEXT NOT NULL,
                PRIMARY KEY (product, period)
            )
        """)


def db_save(product: str, period: str, data: dict):
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO snapshots (product, period, data, captured_at) VALUES (?,?,?,?)",
            (product, period, json.dumps(data), data["refreshed_at"]),
        )


def db_load(product: str, period: str) -> Optional[dict]:
    with sqlite3.connect(str(DB_PATH)) as conn:
        row = conn.execute(
            "SELECT data FROM snapshots WHERE product=? AND period=?",
            (product, period),
        ).fetchone()
    return json.loads(row[0]) if row else None


def db_periods(product: str) -> list[str]:
    with sqlite3.connect(str(DB_PATH)) as conn:
        rows = conn.execute(
            "SELECT period FROM snapshots WHERE product=? ORDER BY period",
            (product,),
        ).fetchall()
    return [r[0] for r in rows]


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

def quarter_bounds(label: Optional[str] = None) -> tuple[str, str]:
    """Parse 'Q2 2026' → ('2026-04-01', '2026-07-01'). None = current quarter."""
    if label:
        q_str, year_str = label.split()
        q_num = int(q_str[1])
        year  = int(year_str)
    else:
        now   = datetime.now(timezone.utc)
        q_num = (now.month - 1) // 3 + 1
        year  = now.year
    q_month   = (q_num - 1) * 3 + 1
    start     = datetime(year, q_month, 1, tzinfo=timezone.utc)
    end_month = q_month + 3
    end_year  = year + (1 if end_month > 12 else 0)
    end_month = end_month if end_month <= 12 else end_month - 12
    end       = datetime(end_year, end_month, 1, tzinfo=timezone.utc)
    return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")


def quarter_label(label: Optional[str] = None) -> str:
    if label:
        return label
    now = datetime.now(timezone.utc)
    q   = (now.month - 1) // 3 + 1
    return f"Q{q} {now.year}"


# ── Data refresh ─────────────────────────────────────────────────────────────

async def refresh_metrics(period: Optional[str] = None) -> dict:
    label = quarter_label(period)
    qs, qe = quarter_bounds(period)
    log.info(f"Refreshing ZC metrics for {label}…")

    try:
        async with httpx.AsyncClient() as client:
            (
                feat_result,
                exec_result,
                test_result,
                bug_ci_result,
                bug_csd_result,
                bug_zc_result,
                all_exec_result,
            ) = await asyncio.gather(
                jql_issues(client,
                    f"project = ZEDCLOUD AND issuetype = Story AND created >= '{qs}' AND created < '{qe}' ORDER BY created DESC",
                    ["summary", "status", "fixVersions", "priority", "created"],
                    max_results=100),
                jql_issues(client,
                    f"project = SYSTEST AND issuetype = 'Test Execution' AND created >= '{qs}' AND created < '{qe}' ORDER BY created DESC",
                    ["summary", "status", "created", "assignee"],
                    max_results=100),
                jql_count(client,
                    f"project = SYSTEST AND issuetype = 'Test' AND created >= '{qs}' AND created < '{qe}'"),
                jql_issues(client,
                    f"project = CI AND created >= '{qs}' AND created < '{qe}' ORDER BY priority ASC",
                    ["summary", "status", "priority", "created"],
                    max_results=100),
                jql_issues(client,
                    f"project = CSD AND created >= '{qs}' AND created < '{qe}' ORDER BY priority ASC",
                    ["summary", "status", "priority", "created"],
                    max_results=100),
                jql_issues(client,
                    f"project = ZEDCLOUD AND issuetype = Bug AND created >= '{qs}' AND created < '{qe}' ORDER BY priority ASC",
                    ["summary", "status", "priority", "created"],
                    max_results=100),
                jql_issues(client,
                    f"project = SYSTEST AND issuetype = 'Test Execution' AND created >= '{qs}' AND created < '{qe}' ORDER BY created ASC",
                    ["summary", "status", "created"],
                    max_results=100),
            )
    except httpx.HTTPStatusError as e:
        log.error(f"Jira API error: {e.response.status_code} — {e.response.text[:200]}")
        raise
    except Exception as e:
        log.error(f"Error fetching from Jira: {e}")
        raise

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

    ci_total, ci_issues         = bug_ci_result
    csd_total, csd_issues       = bug_csd_result
    zc_bug_total, zc_bug_issues = bug_zc_result

    all_bugs  = ci_issues + csd_issues + zc_bug_issues
    bug_total = ci_total + csd_total + zc_bug_total
    bug_by_priority: dict[str, int] = {}
    bug_by_status: dict[str, int]   = {}
    bug_list = []

    for issue in all_bugs:
        f        = issue.get("fields", {})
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

    _, all_exec      = all_exec_result
    regression_trend = _build_weekly_trend(all_exec)

    metrics = {
        "period":       label,
        "quarter":      label,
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

    db_save("zc", label, metrics)
    log.info(f"ZC {label}: Features={feat_total}, TestExec={exec_total}, Bugs={bug_total}")
    return metrics


async def refresh_eve_metrics(period: Optional[str] = None) -> dict:
    label = quarter_label(period)
    qs, qe = quarter_bounds(period)
    log.info(f"Refreshing EVE metrics for {label}…")

    try:
        async with httpx.AsyncClient() as client:
            (
                feat_result,
                exec_result,
                vuln_result,
                bug_result,
            ) = await asyncio.gather(
                jql_issues(client,
                    f"project = EV AND issuetype = Story AND created >= '{qs}' AND created < '{qe}' ORDER BY created DESC",
                    ["summary", "status", "priority", "created"],
                    max_results=100),
                jql_issues(client,
                    f"project = SYSTEST AND issuetype = 'Test Execution' AND summary ~ 'EVE' AND created >= '{qs}' AND created < '{qe}' ORDER BY created DESC",
                    ["summary", "status", "created", "assignee"],
                    max_results=100),
                jql_issues(client,
                    f"project = EVM AND created >= '{qs}' AND created < '{qe}' ORDER BY priority ASC",
                    ["summary", "status", "priority", "created"],
                    max_results=100),
                jql_issues(client,
                    f"project = EV AND issuetype = Bug AND created >= '{qs}' AND created < '{qe}' ORDER BY priority ASC",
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
    bug_total,  bug_issues  = bug_result

    def proc_items(issues: list[dict]) -> tuple[list[dict], dict, dict]:
        result, by_status, by_priority = [], {}, {}
        for issue in issues:
            f        = issue.get("fields", {})
            status   = f.get("status", {}).get("name", "Unknown")
            priority = (f.get("priority") or {}).get("name", "Unknown")
            by_status[status]     = by_status.get(status, 0) + 1
            by_priority[priority] = by_priority.get(priority, 0) + 1
            result.append({
                "key":      issue["key"],
                "summary":  f.get("summary", ""),
                "status":   status,
                "priority": priority,
                "created":  f.get("created", ""),
                "url":      f"{JIRA_BASE_URL}/browse/{issue['key']}",
            })
        return result, by_status, by_priority

    feat_list, feat_by_s, _         = proc_items(feat_issues)
    exec_list, exec_by_s, _         = proc_items(exec_issues)
    vuln_list, vuln_by_s, vuln_by_p = proc_items(vuln_issues)
    bug_list,  bug_by_s,  bug_by_p  = proc_items(bug_issues)

    eve_metrics = {
        "period":       label,
        "quarter":      label,
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
        "features": {
            "total":     feat_total,
            "by_status": feat_by_s,
            "items":     feat_list[:50],
        },
        "test_executions": {
            "total":     exec_total,
            "by_status": exec_by_s,
            "items":     exec_list[:50],
        },
        "vulnerabilities": {
            "total":       vuln_total,
            "by_status":   vuln_by_s,
            "by_priority": vuln_by_p,
            "items":       vuln_list[:50],
        },
        "bugs": {
            "total":       bug_total,
            "by_status":   bug_by_s,
            "by_priority": bug_by_p,
            "items":       bug_list[:50],
        },
    }

    db_save("eve", label, eve_metrics)
    log.info(f"EVE {label}: Features={feat_total}, TestExec={exec_total}, Vulns={vuln_total}, Bugs={bug_total}")
    return eve_metrics


def _build_weekly_trend(exec_issues: list[dict]) -> list[dict]:
    from collections import defaultdict
    weeks: dict[str, dict] = defaultdict(lambda: {"done": 0, "in_progress": 0, "other": 0})
    for issue in exec_issues:
        created = issue.get("fields", {}).get("created", "")
        if not created:
            continue
        try:
            dt       = datetime.fromisoformat(created.replace("Z", "+00:00"))
            week_key = dt.strftime("%Y-W%V")
            status   = (issue.get("fields", {}).get("status", {}).get("name", "") or "").lower()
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
    db_init()
    if not JIRA_EMAIL or not JIRA_API_TOKEN:
        log.warning("JIRA_EMAIL or JIRA_API_TOKEN not set — API calls will fail.")
    else:
        try:
            await asyncio.gather(
                refresh_metrics(),
                refresh_eve_metrics(),
                return_exceptions=True,
            )
        except Exception as e:
            log.error(f"Initial metrics refresh failed: {e}")

    scheduler.add_job(refresh_metrics,     "interval", minutes=REFRESH_MIN, id="refresh_zc",  replace_existing=True)
    scheduler.add_job(refresh_eve_metrics, "interval", minutes=REFRESH_MIN, id="refresh_eve", replace_existing=True)
    scheduler.start()
    log.info(f"Scheduler started — refreshing every {REFRESH_MIN} minutes.")


@app.on_event("shutdown")
async def shutdown():
    scheduler.shutdown(wait=False)


# ── API Routes ────────────────────────────────────────────────────────────────

@app.get("/api/metrics")
async def get_metrics(period: Optional[str] = None):
    label  = quarter_label(period)
    cached = db_load("zc", label)
    if cached:
        return cached
    try:
        return await refresh_metrics(period)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Jira unavailable: {e}")


@app.get("/api/eve-metrics")
async def get_eve_metrics(period: Optional[str] = None):
    label  = quarter_label(period)
    cached = db_load("eve", label)
    if cached:
        return cached
    try:
        return await refresh_eve_metrics(period)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Jira unavailable: {e}")


@app.post("/api/refresh")
async def trigger_refresh(period: Optional[str] = None):
    try:
        zc, _ = await asyncio.gather(
            refresh_metrics(period),
            refresh_eve_metrics(period),
        )
        return {"status": "ok", "period": quarter_label(period), "refreshed_at": zc["refreshed_at"]}
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.get("/api/periods")
async def get_periods():
    """List all quarters with stored data, plus the current quarter."""
    current     = quarter_label()
    zc_periods  = db_periods("zc")
    eve_periods = db_periods("eve")
    if current not in zc_periods:
        zc_periods.append(current)
    if current not in eve_periods:
        eve_periods.append(current)
    return {"zc": sorted(zc_periods), "eve": sorted(eve_periods)}


@app.get("/api/health")
async def health():
    current = quarter_label()
    cached  = db_load("zc", current)
    cache_age_s: Optional[float] = None
    if cached:
        try:
            captured    = datetime.fromisoformat(cached["refreshed_at"])
            cache_age_s = (datetime.now(timezone.utc) - captured).total_seconds()
        except Exception:
            pass
    return {
        "status":          "ok",
        "jira_configured": bool(JIRA_EMAIL and JIRA_API_TOKEN),
        "current_period":  current,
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

    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="static")
else:
    @app.get("/")
    async def serve_index_fallback():
        return {"message": "Frontend not found. Place HTML files in the ../frontend/ directory."}


# ── Entry point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=PORT, reload=False)
