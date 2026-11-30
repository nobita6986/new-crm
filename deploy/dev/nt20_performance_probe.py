#!/usr/bin/env python3
# deploy/dev/nt20_performance_probe.py
#
# NT20 — CRM Marketing API latency & background scheduler/RQ worker verification:
#   - `--mode smoke`     : Small-dataset HTTP contract & latency smoke check on real
#                          `crm_cskh.api.marketing_crm.*` endpoints (including BOD 0-PII check).
#   - `--mode seed-load` : Bulk-seeds >= 100,000 worker dossiers (`CRM Lead` + `CSKH Work Item`)
#                          and >= 1,000,000 contact logs (`CSKH Contact Attempt`) across 20
#                          operational CSKH accounts, then runs `reconcile_p2_invariants()`
#                          and `ANALYZE TABLE`.
#   - `--mode load`      : Opens 20 genuinely independent authenticated HTTP sessions (20 `sid`
#                          cookies + 20 CSRF tokens) against multi-worker Gunicorn and measures
#                          concurrent latency (p50/p95/p99) against Plan §11 targets:
#                            * list / search / drilldown p95 <= 3,000 ms
#                            * dashboard overview / Excel export p95 <= 5,000 ms
#   - `--mode scheduler` : Separates a quick direct sanity call (`is_gate=False`) from the real
#                          background gate where `bench schedule` + `bench worker` (Redis/RQ)
#                          must autonomously process due placement care reminders into `CRM Task`
#                          while no HTTP/foreground session touches that placement.
"""NT20 performance & background scheduler/RQ probe."""

from __future__ import annotations

import argparse
import ast
import http.cookiejar
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE_URL = os.environ.get("NT20_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
TARGET_MIN_LEADS = 100_000
TARGET_MIN_ATTEMPTS = 1_000_000
TARGET_CONCURRENT_SESSIONS = 20


def _add_frappe_to_path(bench_dir: str) -> None:
    lib = Path(bench_dir) / "env" / "lib"
    if lib.exists():
        for p in lib.iterdir():
            if p.name.startswith("python"):
                sp = p / "site-packages"
                if sp.exists() and str(sp) not in sys.path:
                    sys.path.insert(0, str(sp))
                break
    for app in ("frappe", "crm", "crm_cskh"):
        app_path = str(Path(bench_dir) / "apps" / app)
        if app_path not in sys.path:
            sys.path.insert(0, app_path)


def _frappe_init(bench_dir: str, site: str) -> None:
    import frappe  # noqa: PLC0415

    frappe.init(site=site, sites_path=str(Path(bench_dir) / "sites"))
    frappe.connect()


def _frappe_destroy() -> None:
    try:
        import frappe  # noqa: PLC0415

        frappe.destroy()
    except Exception:  # noqa: BLE001
        pass


def _host_specs() -> dict[str, Any]:
    mem_total_mib = 0.0
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        for ln in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ln.startswith("MemTotal:"):
                mem_total_mib = round(int(ln.split()[1]) / 1024.0, 1)
                break
    return {
        "cpu_count": os.cpu_count() or 1,
        "mem_total_mib": mem_total_mib,
        "gunicorn_workers": int(os.environ.get("GUNICORN_WORKERS", "4")),
        "gunicorn_threads": int(os.environ.get("GUNICORN_THREADS", "4")),
    }


def _load_seed_password() -> str:
    candidates = [
        Path("/src/deploy/dev/seed/seed_demo.py"),
        Path(__file__).resolve().parent / "seed" / "seed_demo.py",
    ]
    for path in candidates:
        if path.is_file():
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in tree.body:
                if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "SEED_PASSWORD" for t in node.targets
                ):
                    val = ast.literal_eval(node.value)
                    if isinstance(val, str) and val:
                        return val
    raise RuntimeError("Could not read SEED_PASSWORD from seed_demo.py")


def _get_admin_pwd(bench_dir: str, site: str) -> str:
    env_pwd = os.environ.get("ADMIN_PASSWORD", "").strip()
    if env_pwd:
        return env_pwd
    cfg = Path(bench_dir) / "sites" / site / "site_config.json"
    if cfg.is_file():
        data = json.loads(cfg.read_text(encoding="utf-8"))
        if data.get("admin_password"):
            return str(data["admin_password"])
    raise RuntimeError("ADMIN_PASSWORD not available in env or site_config.json")


class _HttpSession:
    """Isolated HTTP client holding its own CookieJar (`sid`) and `X-Frappe-CSRF-Token`."""

    def __init__(self, site: str, username: str) -> None:
        self.site = site
        self.username = username
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.csrf_token = ""
        self.sid = ""

    def login(self, password: str) -> None:
        body = urllib.parse.urlencode({"usr": self.username, "pwd": password}).encode("utf-8")
        req = urllib.request.Request(
            f"{BASE_URL}/api/method/login",
            data=body,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "Host": self.site,
                "X-Frappe-Site-Name": self.site,
            },
            method="POST",
        )
        with self.opener.open(req, timeout=30) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Login HTTP {resp.status} for {self.username}")
            _ = resp.read()

        for cookie in self.jar:
            if cookie.name.lower() == "sid" and cookie.value and cookie.value != "Guest":
                self.sid = cookie.value
                break
        if not self.sid:
            raise RuntimeError(f"No authenticated sid cookie issued for {self.username}")

        # Fetch CSRF token from /app (required by Frappe for authenticated POST endpoints)
        app_req = urllib.request.Request(
            f"{BASE_URL}/app",
            headers={
                "Accept": "text/html",
                "Host": self.site,
                "X-Frappe-Site-Name": self.site,
            },
            method="GET",
        )
        with self.opener.open(app_req, timeout=30) as app_resp:
            html = app_resp.read().decode("utf-8", errors="replace")
        m = re.search(r'["\']X-Frappe-CSRF-Token["\']\s*:\s*["\']([^"\']+)["\']', html)
        if not m:
            m = re.search(r'csrf_token\s*[:=]\s*["\']([^"\']+)["\']', html)
        if not m or not m.group(1):
            raise RuntimeError(f"CSRF token not found in /app for {self.username}")
        self.csrf_token = m.group(1)

    def call_json(
        self,
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
        timeout: int = 60,
    ) -> tuple[float, int, dict[str, Any] | None, str]:
        headers = {
            "Accept": "application/json",
            "Host": self.site,
            "X-Frappe-Site-Name": self.site,
        }
        data_bytes: bytes | None = None
        if method.upper() == "POST":
            headers["Content-Type"] = "application/json"
            headers["X-Frappe-CSRF-Token"] = self.csrf_token
            data_bytes = json.dumps(json_body or {}).encode("utf-8")

        req = urllib.request.Request(
            f"{BASE_URL}{path}",
            data=data_bytes,
            headers=headers,
            method=method.upper(),
        )
        t0 = time.monotonic()
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                elapsed = (time.monotonic() - t0) * 1000.0
                parsed = json.loads(raw) if raw else {}
                return elapsed, resp.status, parsed, ""
        except urllib.error.HTTPError as exc:
            elapsed = (time.monotonic() - t0) * 1000.0
            err_body = exc.read().decode("utf-8", errors="replace")[:200]
            return elapsed, exc.code, None, f"HTTPError {exc.code}: {err_body}"
        except Exception as exc:  # noqa: BLE001
            elapsed = (time.monotonic() - t0) * 1000.0
            return elapsed, 0, None, f"{type(exc).__name__}: {exc}"

    def call_bytes(self, path: str, timeout: int = 60) -> tuple[int, bytes, str]:
        req = urllib.request.Request(
            f"{BASE_URL}{path}",
            headers={"Host": self.site, "X-Frappe-Site-Name": self.site},
            method="GET",
        )
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read(), ""
        except urllib.error.HTTPError as exc:
            return exc.code, b"", f"HTTPError {exc.code}"
        except Exception as exc:  # noqa: BLE001
            return 0, b"", f"{type(exc).__name__}: {exc}"


# Canonical endpoints in `crm_cskh.api.marketing_crm` with exact HTTP verbs & Plan §11 SLOs
ENDPOINTS: list[dict[str, Any]] = [
    {
        "id": "list_care_queue",
        "http_method": "GET",
        "path": "/api/method/crm_cskh.api.marketing_crm.list_care_queue?queue_key=all&page=1&page_size=20",
        "post_body": None,
        "expected_key": "items",
        "load_p95_ms": 3_000.0,
    },
    {
        "id": "list_care_queue_search",
        "http_method": "GET",
        "path": "/api/method/crm_cskh.api.marketing_crm.list_care_queue?queue_key=all&search=09100&page=1&page_size=20",
        "post_body": None,
        "expected_key": "items",
        "load_p95_ms": 3_000.0,
    },
    {
        "id": "get_marketing_drilldown",
        "http_method": "GET",
        "path": "/api/method/crm_cskh.api.marketing_crm.get_marketing_drilldown?metric_key=contact_logs_in_period&page=1&page_size=20",
        "post_body": None,
        "expected_key": "items",
        "load_p95_ms": 3_000.0,
    },
    {
        "id": "get_cskh_overview",
        "http_method": "GET",
        "path": "/api/method/crm_cskh.api.marketing_crm.get_cskh_overview",
        "post_body": None,
        "expected_key": "summary_cards",
        "load_p95_ms": 5_000.0,
    },
    {
        "id": "export_marketing_excel",
        "http_method": "POST",
        "path": "/api/method/crm_cskh.api.marketing_crm.export_marketing_excel",
        "post_body": {"export_target": "overview_per_cskh"},
        "expected_key": "job_id",
        "load_p95_ms": 5_000.0,
    },
]


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 9_999.0
    idx = min(len(sorted_vals) - 1, max(0, int(round((pct / 100.0) * (len(sorted_vals) - 1)))))
    return sorted_vals[idx]


def _validate_envelope(payload: dict[str, Any] | None, expected_key: str) -> str:
    if not isinstance(payload, dict):
        return "invalid_json_envelope"
    if payload.get("exc") or payload.get("exc_type"):
        return f"frappe_exc:{payload.get('exc_type')}"
    msg = payload.get("message")
    if not isinstance(msg, dict) or expected_key not in msg:
        return f"missing_message_key:{expected_key}"
    return ""


def _probe_one_call(session: _HttpSession, ep: dict[str, Any]) -> tuple[float, int, str, dict[str, Any] | None]:
    elapsed, status, parsed, err = session.call_json(
        ep["http_method"], ep["path"], json_body=ep["post_body"]
    )
    if err:
        return elapsed, status, err, None
    if status != 200:
        return elapsed, status, f"HTTP {status}", parsed
    env_err = _validate_envelope(parsed, ep["expected_key"])
    return elapsed, status, env_err, parsed


# ---------------------------------------------------------------------------
# Mode 1: SMOKE (small dataset, before 100k/1M bulk seed)
# ---------------------------------------------------------------------------

def run_smoke(args: argparse.Namespace, report: dict[str, Any]) -> bool:
    seed_pwd = _load_seed_password()
    leader_sess = _HttpSession(args.site, "team1.leader@dev.local")
    leader_sess.login(seed_pwd)

    results: list[dict[str, Any]] = []
    all_pass = True
    sample_export_job_id = ""

    for ep in ENDPOINTS:
        timings: list[float] = []
        errors: list[str] = []
        for _ in range(args.iterations):
            elapsed, status, err, parsed = _probe_one_call(leader_sess, ep)
            timings.append(elapsed)
            if err:
                errors.append(f"status={status} {err}")
            elif ep["id"] == "export_marketing_excel" and not sample_export_job_id and parsed:
                sample_export_job_id = str(parsed["message"].get("job_id") or "")

        sorted_t = sorted(timings)
        p95 = _percentile(sorted_t, 95.0)
        ep_ok = len(errors) == 0 and p95 <= args.p95_threshold_ms
        if not ep_ok:
            all_pass = False
        results.append(
            {
                "endpoint_id": ep["id"],
                "http_method": ep["http_method"],
                "path": ep["path"],
                "iterations": len(sorted_t),
                "p50_ms": round(statistics.median(sorted_t), 2),
                "p95_ms": round(p95, 2),
                "max_ms": round(sorted_t[-1], 2) if sorted_t else 0.0,
                "threshold_ms": args.p95_threshold_ms,
                "error_count": len(errors),
                "errors": errors[:5],
                "status": "PASS" if ep_ok else "FAIL",
            }
        )

    # Verify exported .xlsx download magic bytes
    xlsx_download_ok = False
    if sample_export_job_id:
        dl_status, dl_bytes, dl_err = leader_sess.call_bytes(
            f"/api/method/crm_cskh.api.marketing_crm.download_marketing_export?job_id={sample_export_job_id}"
        )
        xlsx_download_ok = dl_status == 200 and dl_bytes.startswith(b"PK\x03\x04") and not dl_err
    if not xlsx_download_ok:
        all_pass = False

    # Verify BOD 0-PII HTTP behavior on smoke dataset
    bod_sess = _HttpSession(args.site, "bod.viewer@dev.local")
    bod_sess.login(seed_pwd)
    _, bod_ov_status, _, bod_ov_err = bod_sess.call_json(
        "GET", "/api/method/crm_cskh.api.marketing_crm.get_cskh_overview"
    )
    _, bod_q_status, _, _ = bod_sess.call_json(
        "GET", "/api/method/crm_cskh.api.marketing_crm.list_care_queue?queue_key=all"
    )
    bod_smoke_ok = (bod_ov_status == 200 and not bod_ov_err and bod_q_status == 403)
    if not bod_smoke_ok:
        all_pass = False

    _add_frappe_to_path(args.bench_dir)
    import frappe  # noqa: PLC0415

    _frappe_init(args.bench_dir, args.site)
    try:
        smoke_counts = {
            "crm_lead": int(frappe.db.count("CRM Lead")),
            "cskh_work_item": int(frappe.db.count("CSKH Work Item")),
            "cskh_contact_attempt": int(frappe.db.count("CSKH Contact Attempt")),
        }
    finally:
        _frappe_destroy()

    report["dataset_counts"] = smoke_counts
    report["endpoint_results"] = results
    report["xlsx_download_verified"] = xlsx_download_ok
    report["bod_0pii_http_smoke_verified"] = bod_smoke_ok
    report["status"] = "PASS" if all_pass else "FAIL"
    report["gate_failures"] = [
        *[r["endpoint_id"] for r in results if r["status"] != "PASS"],
        *(["xlsx_download_failed"] if not xlsx_download_ok else []),
        *(["bod_0pii_smoke_failed"] if not bod_smoke_ok else []),
    ]
    return all_pass


# ---------------------------------------------------------------------------
# Mode 2: SEED-LOAD (100,000 leads/cycles + 1,000,000 contact logs + 20 users)
# ---------------------------------------------------------------------------

def _get_20_session_users() -> list[str]:
    base_users = [
        "crm.admin@dev.local",
        "team1.leader@dev.local",
        "team2.leader@dev.local",
        "staff.a@dev.local",
        "staff.b@dev.local",
        "staff.c@dev.local",
    ]
    extra_staff = [f"staff.nt20.{i:02d}@dev.local" for i in range(1, 15)]
    return base_users + extra_staff  # Exact 20 distinct users


def run_seed_load(args: argparse.Namespace, report: dict[str, Any]) -> bool:
    _add_frappe_to_path(args.bench_dir)
    import frappe  # noqa: PLC0415
    from frappe.utils.password import update_password  # noqa: PLC0415
    from crm_cskh.p2_models import ensure_p2_indexes, ensure_p2_seeds  # noqa: PLC0415
    from crm_cskh.p3_models import ensure_p3_indexes, ensure_p3_seeds  # noqa: PLC0415
    from crm_cskh.services.read_model import reconcile_p2_invariants  # noqa: PLC0415
    from crm_cskh.v6_models import (  # noqa: PLC0415
        ensure_v6_custom_fields,
        ensure_v6_indexes,
        ensure_v6_seeds,
    )

    seed_pwd = _load_seed_password()
    t0 = time.monotonic()

    _frappe_init(args.bench_dir, args.site)
    frappe.set_user("Administrator")
    try:
        ensure_p2_custom_ok = True
        ensure_v6_custom_fields()
        ensure_p2_indexes()
        ensure_p2_seeds()
        ensure_p3_indexes()
        ensure_p3_seeds()
        ensure_v6_indexes()
        ensure_v6_seeds()
        frappe.db.commit()

        # Ensure 14 extra staff accounts so we have 20 real operational accounts (17 staff + 2 leaders + 1 admin)
        t1_node = frappe.db.get_value("CRM Sales Hierarchy", {"full_name": "Team1 Leader"}, "name")
        t2_node = frappe.db.get_value("CRM Sales Hierarchy", {"full_name": "Team2 Leader"}, "name")
        staff_pool = ["staff.a@dev.local", "staff.b@dev.local", "staff.c@dev.local"]
        staff_team_map: dict[str, str] = {
            "staff.a@dev.local": str(t1_node),
            "staff.b@dev.local": str(t1_node),
            "staff.c@dev.local": str(t2_node),
        }

        for idx in range(1, 15):
            email = f"staff.nt20.{idx:02d}@dev.local"
            parent_node = str(t1_node if idx <= 7 else t2_node)
            if not frappe.db.exists("User", email):
                u = frappe.get_doc(
                    {
                        "doctype": "User",
                        "email": email,
                        "first_name": f"Staff NT20 {idx:02d}",
                        "enabled": 1,
                        "language": "vi",
                        "send_welcome_email": 0,
                        "user_type": "System User",
                    }
                )
                u.insert(ignore_permissions=True)
                u.add_roles("Sales User")
            update_password(email, seed_pwd)
            if not frappe.db.exists("CRM Sales Hierarchy", {"user": email}):
                frappe.get_doc(
                    {
                        "doctype": "CRM Sales Hierarchy",
                        "full_name": f"Staff NT20 {idx:02d}",
                        "is_group": 0,
                        "user": email,
                        "reports_to": parent_node,
                    }
                ).insert(ignore_permissions=True)
            staff_pool.append(email)
            staff_team_map[email] = parent_node

        frappe.db.sql(
            "UPDATE `tabCSKH Team Membership History` SET `effective_from` = '2025-01-01 00:00:00'"
        )

        # Ensure 2 campaigns (Team 1 and Team 2)
        campaigns: dict[str, str] = {}
        for code, title, scope in (
            ("NT20-CAMP-T1", "Chiến dịch Tải NT20 Nhóm 1", t1_node),
            ("NT20-CAMP-T2", "Chiến dịch Tải NT20 Nhóm 2", t2_node),
        ):
            existing_c = frappe.db.get_value("CSKH Campaign", {"code": code}, "name")
            if not existing_c:
                cdoc = frappe.get_doc(
                    {
                        "doctype": "CSKH Campaign",
                        "code": code,
                        "title": title,
                        "status": "Active",
                        "team_scope": scope,
                        "rule_version": 1,
                    }
                ).insert(ignore_permissions=True)
                existing_c = cdoc.name
            campaigns[str(scope)] = str(existing_c)

        policy_name = (
            frappe.db.get_value("CSKH Policy", {"enabled": 1}, "name") or "GLOBAL-DEFAULT"
        )
        frappe.db.commit()

        existing_nt20_leads = int(
            frappe.db.sql("SELECT COUNT(*) FROM `tabCRM Lead` WHERE `name` LIKE 'NT20-L-%'")[0][0]
        )
        if existing_nt20_leads < TARGET_MIN_LEADS:
            print(
                f"[NT20][seed-load] Bulk-seeding {TARGET_MIN_LEADS:,} leads/cycles and "
                f"{TARGET_MIN_ATTEMPTS:,} contact logs into MariaDB…"
            )
            now_dt = datetime.now()
            today_d = now_dt.date()
            first_of_month = today_d.replace(day=1)

            lead_sql = (
                "INSERT INTO `tabCRM Lead` "
                "(`name`,`creation`,`modified`,`modified_by`,`owner`,`docstatus`,`idx`,"
                "`naming_series`,`first_name`,`lead_name`,`mobile_no`,`status`,`lead_owner`,"
                "`cskh_do_not_contact`,`cskh_worker_code`,`cskh_initial_source_group`) "
                "VALUES (%s,%s,%s,'Administrator','Administrator',0,0,"
                "'CRM-LEAD-',%s,%s,%s,%s,%s,0,%s,%s)"
            )
            ii_sql = (
                "INSERT INTO `tabCSKH Identity Index` "
                "(`name`,`creation`,`modified`,`modified_by`,`owner`,`docstatus`,`idx`,"
                "`normalized_phone`,`canonical_lead`) "
                "VALUES (%s,%s,%s,'Administrator','Administrator',0,0,%s,%s)"
            )
            wi_sql = (
                "INSERT INTO `tabCSKH Work Item` "
                "(`name`,`creation`,`modified`,`modified_by`,`owner`,`docstatus`,`idx`,"
                "`lead`,`campaign`,`status`,`worker_stage`,`source_type`,`acquisition_channel`,"
                "`cycle_source_group`,`cycle_number`,`active_lead_lock`,`assigned_to`,`assigned_at`,"
                "`owner_at_close`,`closed_by`,`closed_at`,`attempt_count`,`connected_attempt_count`,"
                "`first_attempt_at`,`last_attempt_at`,`last_outcome_code`,`last_outcome_label`,`revision`) "
                "VALUES (%s,%s,%s,'Administrator','Administrator',0,0,"
                "%s,%s,%s,%s,'company_assigned',%s,%s,1,%s,%s,%s,%s,%s,%s,10,3,%s,%s,"
                "'connected_interested','Đã trao đổi — Có quan tâm',2)"
            )
            ah_sql = (
                "INSERT INTO `tabCSKH Assignment History` "
                "(`name`,`creation`,`modified`,`modified_by`,`owner`,`docstatus`,`idx`,"
                "`work_item`,`action`,`from_user`,`to_user`,`actor`,`event_at`,"
                "`ownership_start`,`ownership_end`,`event_id`,`team_at_assignment`,"
                "`attribution_status`,`reason`) "
                "VALUES (%s,%s,%s,'Administrator','Administrator',0,0,"
                "%s,'assign',NULL,%s,'Administrator',%s,%s,%s,%s,%s,'authoritative','Phân bổ tải NT20')"
            )
            claim_sql = (
                "INSERT INTO `tabCSKH Active Claim` "
                "(`name`,`creation`,`modified`,`modified_by`,`owner`,`docstatus`,`idx`,"
                "`lead`,`campaign`,`work_item`) "
                "VALUES (%s,%s,%s,'Administrator','Administrator',0,0,%s,%s,%s)"
            )
            att_sql = (
                "INSERT INTO `tabCSKH Contact Attempt` "
                "(`name`,`creation`,`modified`,`modified_by`,`owner`,`docstatus`,`idx`,"
                "`work_item`,`lead`,`campaign`,`ownership_event`,`owner_at_attempt`,`performed_by`,"
                "`occurred_at`,`recorded_at`,`channel`,`outcome_code`,`outcome_label_snapshot`,"
                "`outcome_group_snapshot`,`outcome_version_snapshot`,`contact_attempt_snapshot`,"
                "`connected_snapshot`,`interested_snapshot`,`terminal_snapshot`,`dnc_snapshot`,"
                "`note`,`verification_status`,`policy_name_snapshot`,`policy_version_snapshot`,"
                "`idempotency_key`,`payload_hash`,`work_item_revision`) "
                "VALUES (%s,%s,%s,%s,%s,0,0,"
                "%s,%s,%s,%s,%s,%s,%s,%s,'phone_call',%s,%s,%s,1,1,%s,%s,0,0,"
                "%s,'self_reported',%s,1,%s,%s,2)"
            )

            sources = ("facebook_ads", "tiktok_ads", "ctv_referral", "resigned_recare")
            num_staff = len(staff_pool)
            cur = frappe.db._cursor

            cur.execute("SET unique_checks = 0")
            cur.execute("SET foreign_key_checks = 0")
            try:
                # 100,000 leads & work items in 20 chunks of 5,000:
                #   - Indices 0..98,999: historical closed cycles across past 330..32 days
                #   - Indices 99,000..99,599: closed cycles in current month
                #   - Indices 99,600..99,999 (400 cycles): currently OPEN cycles across 17 staff
                chunk_sz = 2_500
                for start_i in range(0, TARGET_MIN_LEADS, chunk_sz):
                    end_i = min(start_i + chunk_sz, TARGET_MIN_LEADS)
                    l_batch, ii_batch, wi_batch, ah_batch, clm_batch, att_batch = (
                        [], [], [], [], [], []
                    )
                    for i in range(start_i, end_i):
                        staff_u = staff_pool[i % num_staff]
                        team_node = staff_team_map[staff_u]
                        camp_id = campaigns[team_node]
                        src_grp = sources[i % 4]
                        is_open = i >= 99_600
                        in_curr_month = i >= 99_000

                        if in_curr_month:
                            base_d = first_of_month
                            base_dt = datetime(
                                base_d.year, base_d.month, base_d.day, 8 + (i % 6), i % 50, 0
                            )
                        else:
                            days_ago = 35 + (i % 300)
                            d_hist = today_d - timedelta(days=days_ago)
                            base_dt = datetime(
                                d_hist.year, d_hist.month, d_hist.day, 8 + (i % 8), i % 50, 0
                            )

                        base_str = base_dt.strftime("%Y-%m-%d %H:%M:%S")
                        last_att_dt = base_dt + timedelta(minutes=95)
                        last_att_str = last_att_dt.strftime("%Y-%m-%d %H:%M:%S")
                        close_str = (
                            None
                            if is_open
                            else (last_att_dt + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
                        )

                        lead_id = f"NT20-L-{i:06d}"
                        wi_id = f"NT20-WI-{i:06d}"
                        ah_id = f"NT20-AH-{i:06d}"
                        phone_nat = f"091{i:07d}"
                        phone_e164 = f"+8491{i:07d}"
                        w_name = f"Công nhân NT20 {i:06d}"

                        l_batch.append(
                            (
                                lead_id, base_str, base_str, w_name, w_name, phone_nat,
                                "Contacted" if is_open else "Converted",
                                staff_u if is_open else None,
                                f"WKR-NT20-{i:06d}", src_grp,
                            )
                        )
                        ii_batch.append((f"NT20-II-{i:06d}", base_str, base_str, phone_e164, lead_id))
                        wi_batch.append(
                            (
                                wi_id, base_str, last_att_str, lead_id, camp_id,
                                "in_progress" if is_open else "closed",
                                "consulting" if is_open else "cycle_closed",
                                src_grp, src_grp,
                                lead_id if is_open else None,
                                staff_u if is_open else None, base_str,
                                None if is_open else staff_u,
                                None if is_open else staff_u,
                                close_str,
                                base_str, last_att_str,
                            )
                        )
                        ah_batch.append(
                            (
                                ah_id, base_str, close_str or base_str, wi_id, staff_u,
                                base_str, base_str, close_str, f"nt20-ev-{i:06d}", team_node,
                            )
                        )
                        if is_open:
                            clm_batch.append(
                                (f"NT20-CLM-{i:06d}", base_str, base_str, lead_id, camp_id, wi_id)
                            )

                        # 10 contact attempts per work item -> 100,000 * 10 = 1,000,000 logs
                        for a_idx in range(10):
                            occ_str = (base_dt + timedelta(minutes=5 + a_idx * 10)).strftime(
                                "%Y-%m-%d %H:%M:%S"
                            )
                            if a_idx >= 7:
                                oc, olbl, ogrp, is_c, is_int = (
                                    "connected_interested",
                                    "Đã trao đổi — Có quan tâm",
                                    "positive",
                                    1,
                                    1,
                                )
                            elif a_idx % 2 == 0:
                                oc, olbl, ogrp, is_c, is_int = (
                                    "no_answer", "Không nghe máy", "unreached", 0, 0
                                )
                            else:
                                oc, olbl, ogrp, is_c, is_int = (
                                    "busy", "Máy bận", "unreached", 0, 0
                                )
                            att_id = f"NT20-A-{i:06d}-{a_idx}"
                            att_batch.append(
                                (
                                    att_id, occ_str, occ_str, staff_u, staff_u,
                                    wi_id, lead_id, camp_id, ah_id, staff_u, staff_u,
                                    occ_str, occ_str, oc, olbl, ogrp, is_c, is_int,
                                    f"Nhật ký tải NT20 #{i}-{a_idx}", policy_name,
                                    att_id, att_id,
                                )
                            )

                    cur.executemany(lead_sql, l_batch)
                    cur.executemany(ii_sql, ii_batch)
                    cur.executemany(wi_sql, wi_batch)
                    cur.executemany(ah_sql, ah_batch)
                    if clm_batch:
                        cur.executemany(claim_sql, clm_batch)
                    cur.executemany(att_sql, att_batch)
                    frappe.db.commit()
                    if (end_i % 20_000) == 0:
                        print(
                            f"[NT20][seed-load]   inserted {end_i:,}/{TARGET_MIN_LEADS:,} leads "
                            f"({end_i * 10:,} logs)…"
                        )
            finally:
                cur.execute("SET foreign_key_checks = 1")
                cur.execute("SET unique_checks = 1")
                frappe.db.commit()

        for tbl in (
            "tabCRM Lead",
            "tabCSKH Identity Index",
            "tabCSKH Work Item",
            "tabCSKH Assignment History",
            "tabCSKH Active Claim",
            "tabCSKH Contact Attempt",
        ):
            frappe.db.sql(f"ANALYZE TABLE `{tbl}`")
        frappe.db.commit()

        counts = {
            "crm_lead": int(frappe.db.count("CRM Lead")),
            "cskh_work_item": int(frappe.db.count("CSKH Work Item")),
            "cskh_contact_attempt": int(frappe.db.count("CSKH Contact Attempt")),
            "cskh_active_claim": int(frappe.db.count("CSKH Active Claim")),
            "operational_session_users": len(_get_20_session_users()),
        }
        p2_rec = reconcile_p2_invariants()
        elapsed_s = round(time.monotonic() - t0, 2)

        ok = (
            ensure_p2_custom_ok
            and counts["crm_lead"] >= TARGET_MIN_LEADS
            and counts["cskh_work_item"] >= TARGET_MIN_LEADS
            and counts["cskh_contact_attempt"] >= TARGET_MIN_ATTEMPTS
            and counts["operational_session_users"] >= TARGET_CONCURRENT_SESSIONS
            and bool(p2_rec.get("ok"))
        )
        report["seed_elapsed_seconds"] = elapsed_s
        report["dataset_counts"] = counts
        report["p2_reconcile_ok"] = bool(p2_rec.get("ok"))
        report["status"] = "PASS" if ok else "FAIL"
        report["gate_failures"] = [] if ok else [f"Seed counts or invariants failed: {counts} / {p2_rec}"]
        return ok
    finally:
        _frappe_destroy()


# ---------------------------------------------------------------------------
# Mode 3: LOAD (100,000 leads, 1,000,000 logs, 20 distinct concurrent sessions)
# ---------------------------------------------------------------------------

def run_load(args: argparse.Namespace, report: dict[str, Any]) -> bool:
    _add_frappe_to_path(args.bench_dir)
    import frappe  # noqa: PLC0415

    _frappe_init(args.bench_dir, args.site)
    try:
        db_counts = {
            "crm_lead": int(frappe.db.count("CRM Lead")),
            "cskh_work_item": int(frappe.db.count("CSKH Work Item")),
            "cskh_contact_attempt": int(frappe.db.count("CSKH Contact Attempt")),
        }
    finally:
        _frappe_destroy()

    report["host_specs"] = _host_specs()
    report["dataset_counts"] = db_counts
    if (
        db_counts["crm_lead"] < TARGET_MIN_LEADS
        or db_counts["cskh_contact_attempt"] < TARGET_MIN_ATTEMPTS
    ):
        report["status"] = "FAIL"
        report["gate_failures"] = [
            f"Load dataset below 100k/1M scale requirement: {db_counts}"
        ]
        return False

    seed_pwd = _load_seed_password()
    user_list = _get_20_session_users()[: args.concurrent_sessions]
    if len(user_list) < TARGET_CONCURRENT_SESSIONS:
        report["status"] = "FAIL"
        report["gate_failures"] = [
            f"Need {TARGET_CONCURRENT_SESSIONS} distinct users, got {len(user_list)}"
        ]
        return False

    # Authenticate 20 genuinely separate sessions (20 distinct `sid` cookies in Redis)
    print(f"[NT20][load] Authenticating {len(user_list)} independent HTTP sessions…")
    sessions: list[_HttpSession] = []
    with ThreadPoolExecutor(max_workers=len(user_list)) as login_pool:
        fut_map = {}
        for u in user_list:
            sess = _HttpSession(args.site, u)
            fut_map[login_pool.submit(sess.login, seed_pwd)] = sess
        for fut in as_completed(fut_map):
            fut.result()
            sessions.append(fut_map[fut])

    distinct_sids = len({s.sid for s in sessions})
    report["distinct_authenticated_sids"] = distinct_sids
    if distinct_sids != len(user_list):
        report["status"] = "FAIL"
        report["gate_failures"] = [
            f"Expected {len(user_list)} distinct session SIDs, got {distinct_sids}"
        ]
        return False

    # Warm Gunicorn worker threads once before timed measurement
    with ThreadPoolExecutor(max_workers=len(sessions)) as warm_pool:
        list(
            warm_pool.map(
                lambda s: _probe_one_call(s, ENDPOINTS[0]),
                sessions,
            )
        )

    calls_per_session = max(1, args.iterations)
    endpoint_results: list[dict[str, Any]] = []
    all_pass = True

    for ep in ENDPOINTS:
        threshold_ms = float(ep["load_p95_ms"])
        timings: list[float] = []
        errors: list[str] = []
        print(
            f"[NT20][load] Measuring {ep['id']} ({ep['http_method']}) across "
            f"{len(sessions)} concurrent sessions × {calls_per_session} rounds…"
        )
        t_wall0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=len(sessions)) as pool:
            futures = [
                pool.submit(_probe_one_call, sess, ep)
                for _ in range(calls_per_session)
                for sess in sessions
            ]
            for fut in as_completed(futures):
                elapsed, status, err, _ = fut.result()
                timings.append(elapsed)
                if err:
                    errors.append(f"status={status} {err}")
        wall_s = max(0.001, time.monotonic() - t_wall0)

        sorted_t = sorted(timings)
        p50 = statistics.median(sorted_t) if sorted_t else 9_999.0
        p95 = _percentile(sorted_t, 95.0)
        p99 = _percentile(sorted_t, 99.0)
        ep_ok = (len(errors) == 0) and (p95 <= threshold_ms)
        if not ep_ok:
            all_pass = False

        ep_entry = {
            "endpoint_id": ep["id"],
            "http_method": ep["http_method"],
            "path": ep["path"],
            "concurrent_sessions": len(sessions),
            "distinct_sids": distinct_sids,
            "total_requests": len(sorted_t),
            "throughput_rps": round(len(sorted_t) / wall_s, 2),
            "p50_ms": round(p50, 2),
            "p95_ms": round(p95, 2),
            "p99_ms": round(p99, 2),
            "avg_ms": round(statistics.mean(sorted_t), 2) if sorted_t else 0.0,
            "max_ms": round(sorted_t[-1], 2) if sorted_t else 0.0,
            "p95_threshold_ms": threshold_ms,
            "error_count": len(errors),
            "errors": errors[:5],
            "status": "PASS" if ep_ok else "FAIL",
        }
        endpoint_results.append(ep_entry)
        print(
            f"[NT20][load]   {ep['id']}: n={len(sorted_t)} p50={p50:.1f}ms "
            f"p95={p95:.1f}ms (<= {threshold_ms:.0f}ms) errors={len(errors)} -> {ep_entry['status']}"
        )

    report["endpoint_results"] = endpoint_results
    report["status"] = "PASS" if all_pass else "FAIL"
    report["gate_failures"] = [r["endpoint_id"] for r in endpoint_results if r["status"] != "PASS"]
    return all_pass


# ---------------------------------------------------------------------------
# Mode 4: SCHEDULER + RQ WORKER (real background daemon processing)
# ---------------------------------------------------------------------------

def _create_placement_with_zero_tasks(
    bench_dir: str, site: str, tag: str, phone: str
) -> dict[str, str]:
    """Create a fresh active CareCycle + CSKH Placement, then delete its initial CRM Tasks (0 tasks)."""
    _add_frappe_to_path(bench_dir)
    import frappe  # noqa: PLC0415
    from crm_cskh.services import marketing_import, marketing_placement  # noqa: PLC0415

    _frappe_init(bench_dir, site)
    actor = "team1.leader@dev.local"
    frappe.set_user(actor)
    try:
        csv_raw = f"Họ và tên,SĐT\nNT20 Scheduler {tag},{phone}\n".encode("utf-8-sig")
        up = marketing_import.upload_marketing_file(
            file_name=f"nt20_sched_{tag}.csv", content=csv_raw, actor=actor
        )
        prev = marketing_import.preview_marketing_import(
            file_name=str(up["file_id"]),
            mapping={"full_name": "Họ và tên", "phone": "SĐT"},
            source_group="facebook_ads",
            assignment_mode="explicit_user",
            assignment_targets=["staff.a@dev.local"],
            actor=actor,
        )
        marketing_import.confirm_marketing_import(str(prev["batch_id"]), actor=actor)
        wi_id = str(
            frappe.db.get_value(
                "CSKH Import Row",
                {"import_batch": prev["batch_id"], "row_number": 1},
                "created_work_item",
            )
        )
        start_d = (date.today() - timedelta(days=8)).isoformat()
        plc = marketing_placement.confirm_actual_placement(
            work_item=wi_id,
            actual_start_date=start_d,
            receiving_company="Công ty Điện tử NT20",
            industrial_zone="KCN Yên Phong",
            actor=actor,
        )
        plc_id = str(plc["placement_id"])

        # Remove synchronously created tasks so ONLY the background job can recreate them
        frappe.set_user("Administrator")
        frappe.db.sql("DELETE FROM `tabCRM Task` WHERE `cskh_placement` = %s", (plc_id,))
        frappe.db.commit()

        rem = int(
            frappe.db.sql(
                "SELECT COUNT(*) FROM `tabCRM Task` WHERE `cskh_placement` = %s", (plc_id,)
            )[0][0]
        )
        if rem != 0:
            raise RuntimeError(f"Expected 0 tasks after reset for {plc_id}, got {rem}")
        return {"work_item": wi_id, "placement_id": plc_id, "actual_start_date": start_d}
    finally:
        _frappe_destroy()


def run_scheduler(args: argparse.Namespace, report: dict[str, Any]) -> bool:
    """
    1. Quick sanity check (`is_gate=False`): direct call on `plc_quick`, then close `plc_quick`.
    2. Real Gate (`is_gate=True`): create `plc_bg` with 0 `CRM Task`s, mark the hourly
       `Scheduled Job Type` (`materialize_due_care_reminders`) due, disconnect completely,
       and verify that the live `bench schedule` daemon + `bench worker` RQ consumer
       autonomously materialize all 4 reminder tasks (`post_join_d1`, `post_join_d3`,
       `post_join_d7`, `milestone_verify`) in MariaDB without touching `latest_confirmed_days`.
    """
    _add_frappe_to_path(args.bench_dir)
    import frappe  # noqa: PLC0415
    from frappe.utils.scheduler import enable_scheduler  # noqa: PLC0415
    from crm_cskh.services import marketing_placement  # noqa: PLC0415

    method_path = "crm_cskh.services.marketing_placement.materialize_due_care_reminders"

    # --- Step A: Non-gated quick direct sanity check ---
    quick_meta = _create_placement_with_zero_tasks(
        args.bench_dir, args.site, "quick", "0903330001"
    )
    _frappe_init(args.bench_dir, args.site)
    frappe.set_user("Administrator")
    try:
        direct_out = marketing_placement.materialize_due_care_reminders()
        quick_tasks = int(
            frappe.db.sql(
                "SELECT COUNT(*) FROM `tabCRM Task` WHERE `cskh_placement` = %s",
                (quick_meta["placement_id"],),
            )[0][0]
        )
        # Mark quick placement resigned so it doesn't interfere with background count
        frappe.db.set_value(
            "CSKH Placement", quick_meta["placement_id"], "employment_status", "resigned"
        )
        frappe.db.commit()
    finally:
        _frappe_destroy()

    report["direct_call_quick_check"] = {
        "is_gate": False,
        "note": "Quick foreground sanity check only; does NOT satisfy NT20 background gate.",
        "placement_id": quick_meta["placement_id"],
        "result": direct_out,
        "tasks_created_for_quick_placement": quick_tasks,
    }

    # --- Step B: Real background Scheduler + RQ Worker Gate ---
    bg_meta = _create_placement_with_zero_tasks(
        args.bench_dir, args.site, "bg", "0903330002"
    )
    plc_bg = bg_meta["placement_id"]

    _frappe_init(args.bench_dir, args.site)
    frappe.set_user("Administrator")
    try:
        enable_scheduler()
        if hasattr(frappe.local, "conf"):
            frappe.db.set_global("enable_scheduler", 1)

        # Ensure Scheduled Job Type record exists (synced from hooks.py) and is due right now
        sjt_name = frappe.db.get_value("Scheduled Job Type", {"method": method_path}, "name")
        if not sjt_name:
            from frappe.core.doctype.scheduled_job_type.scheduled_job_type import (  # noqa: PLC0415
                sync_jobs,
            )

            sync_jobs()
            sjt_name = frappe.db.get_value("Scheduled Job Type", {"method": method_path}, "name")
        if not sjt_name:
            raise RuntimeError(f"Scheduled Job Type not registered for {method_path}")

        before_log_count = (
            int(
                frappe.db.sql(
                    "SELECT COUNT(*) FROM `tabScheduled Job Log` "
                    "WHERE `scheduled_job_type` = %s AND `status` = 'Complete'",
                    (sjt_name,),
                )[0][0]
            )
            if frappe.db.table_exists("Scheduled Job Log")
            else 0
        )
        stale_exec = (datetime.now() - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        frappe.db.set_value(
            "Scheduled Job Type",
            sjt_name,
            {"stopped": 0, "last_execution": stale_exec},
            update_modified=False,
        )
        frappe.db.commit()
    finally:
        _frappe_destroy()

    print(
        f"[NT20][scheduler] Placement {plc_bg} has 0 tasks; waiting up to 75 s for live "
        f"`bench schedule` + `bench worker` to process `{method_path}`…"
    )
    deadline = time.monotonic() + 75.0
    bg_tasks: list[dict[str, Any]] = []
    after_log_count = before_log_count
    last_exec_after = ""
    confirmed_days_after = -1

    while time.monotonic() < deadline:
        time.sleep(3)
        _frappe_init(args.bench_dir, args.site)
        frappe.set_user("Administrator")
        try:
            bg_tasks = frappe.db.sql(
                "SELECT `name`, `cskh_task_type`, `cskh_dedup_key`, `status` "
                "FROM `tabCRM Task` WHERE `cskh_placement` = %s ORDER BY `cskh_task_type` ASC",
                (plc_bg,),
                as_dict=True,
            )
            last_exec_after = str(
                frappe.db.get_value("Scheduled Job Type", sjt_name, "last_execution") or ""
            )
            if frappe.db.table_exists("Scheduled Job Log"):
                after_log_count = int(
                    frappe.db.sql(
                        "SELECT COUNT(*) FROM `tabScheduled Job Log` "
                        "WHERE `scheduled_job_type` = %s AND `status` = 'Complete'",
                        (sjt_name,),
                    )[0][0]
                )
            confirmed_days_after = int(
                frappe.db.get_value("CSKH Placement", plc_bg, "latest_confirmed_days") or 0
            )
        finally:
            _frappe_destroy()

        if len(bg_tasks) == 4 and (after_log_count > before_log_count or last_exec_after > stale_exec):
            break

    task_types = sorted(str(t.get("cskh_task_type") or "") for t in bg_tasks)
    expected_types = ["milestone_verify", "post_join_d1", "post_join_d3", "post_join_d7"]
    scheduler_dispatched = (after_log_count > before_log_count) or (last_exec_after > stale_exec)
    rq_worker_materialized = task_types == expected_types
    no_workday_auto_increment = confirmed_days_after == 0

    gate_ok = scheduler_dispatched and rq_worker_materialized and no_workday_auto_increment
    failures: list[str] = []
    if not scheduler_dispatched:
        failures.append(
            f"Scheduler did not dispatch job (logs {before_log_count}->{after_log_count}, "
            f"last_execution={last_exec_after!r})"
        )
    if not rq_worker_materialized:
        failures.append(f"RQ worker did not materialize expected 4 tasks: got {task_types}")
    if not no_workday_auto_increment:
        failures.append(f"NT14 violated: latest_confirmed_days={confirmed_days_after} != 0")

    report["background_scheduler_and_rq_gate"] = {
        "is_gate": True,
        "scheduled_job_type": sjt_name,
        "method": method_path,
        "placement_id": plc_bg,
        "tasks_before_background": 0,
        "tasks_after_background": len(bg_tasks),
        "materialized_task_types": task_types,
        "scheduled_job_complete_logs_before": before_log_count,
        "scheduled_job_complete_logs_after": after_log_count,
        "last_execution_before": stale_exec,
        "last_execution_after": last_exec_after,
        "latest_confirmed_days_after": confirmed_days_after,
        "scheduler_dispatched": scheduler_dispatched,
        "rq_worker_materialized": rq_worker_materialized,
        "status": "PASS" if gate_ok else "FAIL",
    }
    report["status"] = "PASS" if gate_ok else "FAIL"
    report["gate_failures"] = failures
    return gate_ok


def main() -> None:
    parser = argparse.ArgumentParser(description="NT20 performance and RQ scheduler probe")
    parser.add_argument("--site", required=True)
    parser.add_argument("--bench-dir", required=True)
    parser.add_argument(
        "--mode",
        choices=["smoke", "seed-load", "load", "scheduler"],
        required=True,
    )
    parser.add_argument("--iterations", type=int, default=5)
    parser.add_argument("--concurrent-sessions", type=int, default=20)
    parser.add_argument("--p95-threshold-ms", type=float, default=10_000.0)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        "job": "NT20",
        "probe": f"nt20_{args.mode.replace('-', '_')}",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "site": args.site,
        "mode": args.mode,
        "app_commit_sha": os.environ.get("PINNED_APP_SHA", "unknown"),
    }

    try:
        if args.mode == "smoke":
            run_smoke(args, report)
        elif args.mode == "seed-load":
            run_seed_load(args, report)
        elif args.mode == "load":
            run_load(args, report)
        elif args.mode == "scheduler":
            run_scheduler(args, report)
    except Exception as exc:  # noqa: BLE001
        report["status"] = "ERROR"
        report["error"] = type(exc).__name__
        report["message"] = str(exc)
        _frappe_destroy()

    out_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )
    print(f"[NT20][{args.mode}] Evidence -> {out_path} (status={report.get('status')})")
    sys.exit(0 if report.get("status") == "PASS" else 1)


if __name__ == "__main__":
    main()
