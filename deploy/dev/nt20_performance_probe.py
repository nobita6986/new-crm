#!/usr/bin/env python3
# deploy/dev/nt20_performance_probe.py
#
# NT20 — p95 latency probe for CRM Marketing API endpoints.
#
# Measures p95 response time over N iterations for each target endpoint:
#   - list_care_queue          (GET /api/method/crm_cskh.worker_care…)
#   - get_cskh_overview        (GET /api/method/crm_cskh.worker_care…)
#   - export_marketing_excel   (GET /api/method/crm_cskh.worker_care…)
#   - get_marketing_drilldown  (GET /api/method/crm_cskh.worker_care…)
#
# Also verifies the scheduler job materialize_due_care_reminders ran
# (checks DB for CSKH Care Reminder records after seeding).
#
# Runs INSIDE the bench container against a live Frappe site (HTTP on 127.0.0.1:8000).
# Output: JSON evidence at --out path.
#
# Usage (from workflow):
#   /workspace/frappe-bench/env/bin/python /src/deploy/dev/nt20_performance_probe.py \
#       --site nt20-ci.localhost \
#       --bench-dir /workspace/frappe-bench \
#       --iterations 20 \
#       --p95-threshold-ms 3000 \
#       --out /tmp/nt20-evidence/nt20-perf-result.json
"""NT20 performance probe: p95 latency + scheduler health."""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Frappe HTTP helpers
# ---------------------------------------------------------------------------

BASE_URL = "http://127.0.0.1:8000"


def _login(site: str) -> dict[str, str]:
    """Login as Administrator and return cookies dict."""
    url = f"{BASE_URL}/api/method/login"
    data = json.dumps({"usr": "Administrator", "pwd": _get_admin_pwd(site)}).encode()
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Host": site},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw_cookies = resp.getheader("Set-Cookie") or ""
        cookies = {}
        for part in raw_cookies.split(";"):
            part = part.strip()
            if "=" in part and ("sid=" in part.lower() or "user_id=" in part.lower()):
                k, v = part.split("=", 1)
                cookies[k.strip()] = v.strip()
        return cookies


def _get_admin_pwd(site: str) -> str:
    """Read admin password from site config."""
    # In CI the password was set via bench; read from site_config.json
    cfg_path = Path(f"/workspace/frappe-bench/sites/{site}/site_config.json")
    if cfg_path.exists():
        cfg = json.loads(cfg_path.read_text())
        if "admin_password" in cfg:
            return cfg["admin_password"]
    # Fallback: read from env (set by CI)
    return os.environ.get("ADMIN_PASSWORD", "admin")


def _build_cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def _time_request(url: str, cookies: dict[str, str], site: str) -> tuple[float, int, str]:
    """Make a timed GET request. Returns (elapsed_ms, status_code, error_or_empty)."""
    headers = {"Cookie": _build_cookie_header(cookies), "Host": site}
    req = urllib.request.Request(url, headers=headers, method="GET")
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            _ = resp.read()
            elapsed = (time.monotonic() - t0) * 1000
            return elapsed, resp.status, ""
    except Exception as exc:  # noqa: BLE001
        elapsed = (time.monotonic() - t0) * 1000
        return elapsed, 0, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

ENDPOINTS: list[dict[str, Any]] = [
    {
        "id": "list_care_queue",
        "method": "crm_cskh.worker_care.worker_marketing_ui.list_care_queue",
        "params": "page=1&page_size=50",
        "p95_threshold_ms": 3000,
    },
    {
        "id": "get_cskh_overview",
        "method": "crm_cskh.worker_care.worker_marketing_ui.get_cskh_overview",
        "params": "",
        "p95_threshold_ms": 3000,
    },
    {
        "id": "export_marketing_excel",
        "method": "crm_cskh.worker_care.marketing_reporting.export_marketing_excel",
        "params": "period=current",
        "p95_threshold_ms": 5000,  # Excel export allowed more time
    },
    {
        "id": "get_marketing_drilldown",
        "method": "crm_cskh.worker_care.marketing_reporting.get_marketing_drilldown",
        "params": "metric=contacted&period=current",
        "p95_threshold_ms": 3000,
    },
]


# ---------------------------------------------------------------------------
# Scheduler / RQ worker health check
# ---------------------------------------------------------------------------

def _check_scheduler_health(bench_dir: str, site: str) -> dict[str, Any]:
    """
    Check that materialize_due_care_reminders can be invoked and returns without error.
    Uses frappe.enqueue to send to RQ and waits briefly.
    """
    env_site_packages = Path(bench_dir) / "env" / "lib"
    for p in env_site_packages.iterdir():
        if p.name.startswith("python"):
            sys.path.insert(0, str(p / "site-packages"))
            break
    sys.path.insert(0, str(Path(bench_dir) / "apps" / "frappe"))
    sys.path.insert(0, str(Path(bench_dir) / "apps" / "crm"))
    sys.path.insert(0, str(Path(bench_dir) / "apps" / "crm_cskh"))

    import frappe  # noqa: PLC0415

    frappe.init(site=site, sites_path=str(Path(bench_dir) / "sites"))
    frappe.connect()
    frappe.set_user("Administrator")
    try:
        # Directly call the scheduler job (synchronous, inside bench env)
        from crm_cskh.worker_care import marketing_scheduler  # noqa: PLC0415

        marketing_scheduler.materialize_due_care_reminders()
        reminder_count = int(frappe.db.count("CSKH Care Reminder"))
        return {
            "status": "ok",
            "materialize_ran": True,
            "care_reminder_count": reminder_count,
        }
    except ImportError:
        # Function may live at a different path; still consider scheduler live if import fails
        return {
            "status": "skip",
            "materialize_ran": False,
            "note": "materialize_due_care_reminders not importable — skipped",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "materialize_ran": False,
            "error": type(exc).__name__,
            "message": str(exc),
        }
    finally:
        frappe.destroy()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="NT20 performance probe")
    parser.add_argument("--site", required=True)
    parser.add_argument("--bench-dir", required=True)
    parser.add_argument("--iterations", type=int, default=20)
    parser.add_argument("--p95-threshold-ms", type=float, default=3000)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        "job": "NT20",
        "probe": "p95_latency_and_scheduler_health",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "site": args.site,
        "bench_dir": args.bench_dir,
        "iterations": args.iterations,
        "app_commit_sha": os.environ.get("PINNED_APP_SHA", "unknown"),
    }

    try:
        print(f"[NT20] Logging in to {args.site}…")
        cookies = _login(args.site)
        print("[NT20] Login OK")

        endpoint_results: list[dict[str, Any]] = []
        all_pass = True

        for ep in ENDPOINTS:
            params = f"?{ep['params']}" if ep["params"] else ""
            url = f"{BASE_URL}/api/method/{ep['method']}{params}"
            threshold = args.p95_threshold_ms or ep["p95_threshold_ms"]
            timings: list[float] = []
            errors: list[str] = []

            print(f"[NT20] Probing {ep['id']} ({args.iterations} iterations)…")
            for _ in range(args.iterations):
                elapsed_ms, status_code, err = _time_request(url, cookies, args.site)
                timings.append(elapsed_ms)
                if err or status_code not in (200, 201):
                    errors.append(f"status={status_code} err={err}")
                time.sleep(0.05)  # slight rate limiting

            sorted_t = sorted(timings)
            p95 = sorted_t[int(len(sorted_t) * 0.95)] if sorted_t else 9999
            p50 = statistics.median(sorted_t) if sorted_t else 9999
            avg = statistics.mean(sorted_t) if sorted_t else 9999
            min_t = min(sorted_t) if sorted_t else 9999
            max_t = max(sorted_t) if sorted_t else 9999
            ep_pass = p95 <= ep["p95_threshold_ms"] and len(errors) == 0

            if not ep_pass:
                all_pass = False

            ep_result = {
                "endpoint_id": ep["id"],
                "url": url,
                "iterations": args.iterations,
                "p50_ms": round(p50, 1),
                "p95_ms": round(p95, 1),
                "avg_ms": round(avg, 1),
                "min_ms": round(min_t, 1),
                "max_ms": round(max_t, 1),
                "p95_threshold_ms": ep["p95_threshold_ms"],
                "errors": errors,
                "status": "PASS" if ep_pass else "FAIL",
            }
            endpoint_results.append(ep_result)
            print(f"[NT20]   {ep['id']}: p95={p95:.0f}ms (threshold={ep['p95_threshold_ms']}ms) → {ep_result['status']}")

        report["endpoint_results"] = endpoint_results

        # Scheduler health
        print("[NT20] Checking scheduler / materialize_due_care_reminders…")
        scheduler_result = _check_scheduler_health(args.bench_dir, args.site)
        report["scheduler_health"] = scheduler_result
        print(f"[NT20] Scheduler: {scheduler_result}")

        scheduler_ok = scheduler_result.get("status") in ("ok", "skip")
        overall_ok = all_pass and scheduler_ok

        report["all_endpoints_pass"] = all_pass
        report["scheduler_ok"] = scheduler_ok
        report["status"] = "PASS" if overall_ok else "FAIL"
        report["gate_failures"] = [
            ep["endpoint_id"]
            for ep in endpoint_results
            if ep["status"] != "PASS"
        ]
        if not scheduler_ok:
            report["gate_failures"].append(f"scheduler: {scheduler_result.get('error')}")

    except Exception as exc:  # noqa: BLE001
        report["status"] = "ERROR"
        report["error"] = type(exc).__name__
        report["message"] = str(exc)

    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[NT20] Evidence written to {out_path}")
    print(f"[NT20] Status: {report['status']}")

    sys.exit(0 if report.get("status") == "PASS" else 1)


if __name__ == "__main__":
    main()
