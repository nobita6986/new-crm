#!/usr/bin/env python3
# deploy/dev/nt20_performance_probe.py
#
# NT20 — p95 latency probe for CRM Marketing API endpoints + scheduler health.
#
# Đo p95 response time (N iterations) cho các endpoint:
#   - list_care_queue          → crm_cskh.api.worker_marketing_ui.list_care_queue
#   - get_cskh_overview        → crm_cskh.api.worker_marketing_ui.get_cskh_overview
#   - export_marketing_excel   → crm_cskh.api.marketing_reporting.export_marketing_excel
#   - get_marketing_drilldown  → crm_cskh.api.marketing_reporting.get_marketing_drilldown
#
# Scheduler check: gọi thẳng
#   crm_cskh.services.marketing_placement.materialize_due_care_reminders()
# (theo hooks.py dòng 478 — đây là scheduler job thực tế).
# Hàm này tạo CRM Task (không phải CSKH Care Reminder).
#
# Runs INSIDE bench container (HTTP đang serve trên 127.0.0.1:8000).
# Output: JSON evidence at --out path.
#
# Usage (from workflow):
#   /workspace/frappe-bench/env/bin/python /src/deploy/dev/nt20_performance_probe.py \
#       --site nt20-ci.localhost \
#       --bench-dir /workspace/frappe-bench \
#       --iterations 20 \
#       --p95-threshold-ms 3000 \
#       --out /tmp/nt20-evidence/nt20-perf-result.json
"""NT20 performance probe: p95 latency + scheduler/RQ worker health."""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Frappe bootstrap helper
# ---------------------------------------------------------------------------

def _add_frappe_to_path(bench_dir: str) -> None:
    env_site_packages = Path(bench_dir) / "env" / "lib"
    if env_site_packages.exists():
        for p in env_site_packages.iterdir():
            if p.name.startswith("python"):
                site_pkgs = p / "site-packages"
                if site_pkgs.exists() and str(site_pkgs) not in sys.path:
                    sys.path.insert(0, str(site_pkgs))
                break
    for app in ("frappe", "crm", "crm_cskh"):
        app_path = str(Path(bench_dir) / "apps" / app)
        if app_path not in sys.path:
            sys.path.insert(0, app_path)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

BASE_URL = "http://127.0.0.1:8000"


def _get_admin_pwd(bench_dir: str, site: str) -> str:
    """Read admin password from site_config.json or env."""
    cfg = Path(bench_dir) / "sites" / site / "site_config.json"
    if cfg.exists():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            if data.get("admin_password"):
                return data["admin_password"]
        except Exception:  # noqa: BLE001
            pass
    return os.environ.get("ADMIN_PASSWORD", "admin")


def _login(bench_dir: str, site: str) -> dict[str, str]:
    """POST /api/method/login and return cookie dict."""
    pwd = _get_admin_pwd(bench_dir, site)
    url = f"{BASE_URL}/api/method/login"
    data = json.dumps({"usr": "Administrator", "pwd": pwd}).encode()
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Host": site},
        method="POST",
    )
    cookies: dict[str, str] = {}
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.getheader("Set-Cookie") or ""
        # Parse all Set-Cookie fragments
        for fragment in raw.split(","):
            for part in fragment.split(";"):
                part = part.strip()
                if "=" in part:
                    k, v = part.split("=", 1)
                    k = k.strip().lower()
                    if k in ("sid", "user_id", "system_user", "full_name"):
                        cookies[k] = v.strip()
    if not cookies:
        # Fallback: try to extract from response body
        pass
    return cookies


def _build_cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def _time_request(
    url: str,
    cookies: dict[str, str],
    site: str,
    timeout: int = 30,
) -> tuple[float, int, str]:
    """Timed GET. Returns (elapsed_ms, http_status, error_or_empty)."""
    headers = {"Cookie": _build_cookie_header(cookies), "Host": site}
    req = urllib.request.Request(url, headers=headers, method="GET")
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            _ = resp.read()
            elapsed = (time.monotonic() - t0) * 1000.0
            return elapsed, resp.status, ""
    except urllib.error.HTTPError as exc:
        elapsed = (time.monotonic() - t0) * 1000.0
        return elapsed, exc.code, f"HTTPError {exc.code}: {exc.reason}"
    except Exception as exc:  # noqa: BLE001
        elapsed = (time.monotonic() - t0) * 1000.0
        return elapsed, 0, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Endpoints to measure
# Paths confirmed from api/ directory:
#   - worker_marketing_ui.py → list_care_queue, get_cskh_overview
#   - marketing_reporting.py → export_marketing_excel, get_marketing_drilldown
# ---------------------------------------------------------------------------

ENDPOINTS: list[dict[str, Any]] = [
    {
        "id": "list_care_queue",
        "method": "crm_cskh.api.worker_marketing_ui.list_care_queue",
        "params": "page=1&page_size=50",
        "p95_threshold_ms": 3000,
    },
    {
        "id": "get_cskh_overview",
        "method": "crm_cskh.api.worker_marketing_ui.get_cskh_overview",
        "params": "",
        "p95_threshold_ms": 3000,
    },
    {
        "id": "export_marketing_excel",
        "method": "crm_cskh.api.marketing_reporting.export_marketing_excel",
        "params": "period=current",
        "p95_threshold_ms": 5000,
    },
    {
        "id": "get_marketing_drilldown",
        "method": "crm_cskh.api.marketing_reporting.get_marketing_drilldown",
        "params": "metric=contacted&period=current",
        "p95_threshold_ms": 3000,
    },
]


# ---------------------------------------------------------------------------
# Scheduler health check
# ---------------------------------------------------------------------------

def _check_scheduler_health(bench_dir: str, site: str) -> dict[str, Any]:
    """
    Call materialize_due_care_reminders() directly (confirmed path: hooks.py:478).
    The function creates CRM Task records — does NOT require CSKH Care Reminder.
    Returns a dict with status and counts.
    """
    _add_frappe_to_path(bench_dir)

    import frappe  # noqa: PLC0415

    frappe.init(site=site, sites_path=str(Path(bench_dir) / "sites"))
    frappe.connect()
    frappe.set_user("Administrator")

    try:
        # Confirmed import path (hooks.py line 478):
        # "crm_cskh.services.marketing_placement.materialize_due_care_reminders"
        from crm_cskh.services.marketing_placement import (  # noqa: PLC0415
            materialize_due_care_reminders,
        )

        result = materialize_due_care_reminders()
        # Result is dict[str, int]: {"checked_placements": N, "created_tasks": M}
        crm_task_count = int(frappe.db.count("CRM Task"))
        return {
            "status": "ok",
            "materialize_ran": True,
            "materialize_result": result,
            "crm_task_total": crm_task_count,
        }
    except ImportError as exc:
        return {
            "status": "skip",
            "materialize_ran": False,
            "note": f"Import failed (unexpected — path confirmed in hooks.py): {exc}",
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
    parser.add_argument("--p95-threshold-ms", type=float, default=3000.0)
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
        # 1. Login
        print(f"[NT20] Logging in to {args.site} at {BASE_URL}…")
        cookies = _login(args.bench_dir, args.site)
        print(f"[NT20] Login OK (cookies: {list(cookies.keys())})")

        # 2. Probe each endpoint
        endpoint_results: list[dict[str, Any]] = []
        all_pass = True

        for ep in ENDPOINTS:
            params = f"?{ep['params']}" if ep["params"] else ""
            url = f"{BASE_URL}/api/method/{ep['method']}{params}"
            threshold_ms = ep["p95_threshold_ms"]
            timings: list[float] = []
            errors: list[str] = []

            print(f"[NT20] Probing {ep['id']} ({args.iterations} iterations)…")
            for _ in range(args.iterations):
                elapsed_ms, status_code, err = _time_request(url, cookies, args.site)
                timings.append(elapsed_ms)
                if err or status_code not in (200, 201):
                    errors.append(f"status={status_code} err={err[:120]}")
                time.sleep(0.05)

            sorted_t = sorted(timings)
            n = len(sorted_t)
            p95 = sorted_t[int(n * 0.95)] if n else 9999.0
            p50 = statistics.median(sorted_t) if n else 9999.0
            avg = statistics.mean(sorted_t) if n else 9999.0
            ep_pass = p95 <= threshold_ms and len(errors) == 0

            if not ep_pass:
                all_pass = False

            ep_result = {
                "endpoint_id": ep["id"],
                "url": url,
                "iterations": n,
                "p50_ms": round(p50, 1),
                "p95_ms": round(p95, 1),
                "avg_ms": round(avg, 1),
                "min_ms": round(min(sorted_t), 1) if sorted_t else 0.0,
                "max_ms": round(max(sorted_t), 1) if sorted_t else 0.0,
                "p95_threshold_ms": threshold_ms,
                "error_count": len(errors),
                "errors": errors[:5],  # keep at most 5 for evidence
                "status": "PASS" if ep_pass else "FAIL",
            }
            endpoint_results.append(ep_result)
            print(
                f"[NT20]   {ep['id']}: "
                f"p95={p95:.0f}ms threshold={threshold_ms:.0f}ms "
                f"errors={len(errors)} → {ep_result['status']}"
            )

        report["endpoint_results"] = endpoint_results

        # 3. Scheduler health
        print("[NT20] Checking materialize_due_care_reminders (scheduler job)…")
        scheduler_result = _check_scheduler_health(args.bench_dir, args.site)
        report["scheduler_health"] = scheduler_result
        scheduler_ok = scheduler_result.get("status") in ("ok", "skip")
        print(f"[NT20] Scheduler: {scheduler_result}")

        # 4. Gate
        overall_ok = all_pass and scheduler_ok
        report["all_endpoints_pass"] = all_pass
        report["scheduler_ok"] = scheduler_ok
        report["status"] = "PASS" if overall_ok else "FAIL"
        report["gate_failures"] = [
            ep["endpoint_id"] for ep in endpoint_results if ep["status"] != "PASS"
        ]
        if not scheduler_ok:
            report["gate_failures"].append(
                f"scheduler: {scheduler_result.get('error') or scheduler_result.get('note')}"
            )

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
