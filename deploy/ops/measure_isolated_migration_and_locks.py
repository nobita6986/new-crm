#!/usr/bin/env python3
"""Isolated Staging Migration Index-Creation Timing & MariaDB Lock Telemetry Probe (`P4` `G18`).

Hard safety & governance invariants:
1. Refuses fail-closed to target Owner live/staging/prod projects (`crm-cskh-vps-staging`,
   `crm-staging.localhost`, `crm.hrpartner.vn`, `crm-cskh-prod`).
2. Enforces strict per-digest Owner SLO approval (`deploy/release/p4-s1-slo-approval.json`) +
   T1C candidate confirmation (`deploy/release/t1c-candidate-confirmation-receipt.json`) unless
   `--pre-measurement-isolated-rehearsal` is explicitly passed for pre-traffic isolated Staging
   migration & index DDL rehearsal (which still enforces `assert_isolated_from_owner_stack`).
3. Captures wall-clock `migrator` / `bench migrate` Run 1 & Run 2 durations, pre-traffic gate
   verification (`proxy` / `frontend` stopped), `tabCSKH Contact Attempt` index verification
   (`idx_cskh_attempt_ownevt_cover`), optional cold `250,000`-row synthetic DDL index creation
   timing, and 150ms-interval MariaDB metadata/row lock telemetry (`SHOW FULL PROCESSLIST`,
   `information_schema.INNODB_TRX`, `Innodb_row_lock_*`, `Slow_queries`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OPS_DIR = Path(__file__).resolve().parent
REPO_ROOT = OPS_DIR.parents[1]
RELEASE_DIR = REPO_ROOT / "deploy" / "release"
for _p in (str(OPS_DIR), str(RELEASE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import evaluate_s1_slo as slo_eval  # noqa: E402
import manage_isolated_staging_dr as dr_mod  # noqa: E402


EXPECTED_COVER_INDEX_COLS = [
    "ownership_event",
    "occurred_at",
    "recorded_at",
    "contact_attempt_snapshot",
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_digest_bound_governance(
    *,
    expected_image_digest: str,
    profile: str,
    slo_spec_path: Path,
    expected_slo_sha256: str,
    approval_doc_path: Path,
    t1c_receipt_path: Path,
) -> dict[str, Any]:
    """Fail-closed check ensuring <digest + profile + slo_spec_sha256> are all aligned & approved."""
    errors: list[str] = []
    actual_slo_sha = slo_eval.compute_normalized_sha256(slo_spec_path)
    if actual_slo_sha.lower() != expected_slo_sha256.lower():
        errors.append(
            f"SLO spec SHA-256 mismatch: actual {actual_slo_sha} != expected {expected_slo_sha256}"
        )

    spec_doc = json.loads(slo_spec_path.read_text(encoding="utf-8"))
    if not approval_doc_path.is_file():
        errors.append(f"Missing Owner SLO approval file: {approval_doc_path}")
        approval_meta: dict[str, Any] = {}
    else:
        app_doc = json.loads(approval_doc_path.read_text(encoding="utf-8"))
        app_errs, approval_meta = slo_eval.validate_slo_approval_document(
            app_doc,
            spec=spec_doc,
            actual_slo_sha256=actual_slo_sha,
            target_image_digest=expected_image_digest,
            profile=profile,
            require_owner_approved=True,
        )
        errors.extend(app_errs)
        if profile in dr_mod.STAGING_VPS_RESOURCE_PROFILES:
            exp_cfg_sha = dr_mod.get_staging_resource_profile_spec(profile)[
                "config_spec_sha256"
            ]
            prof_map = app_doc.get("approved_profile_config_spec_sha256")
            got_cfg_sha = (
                str(prof_map.get(profile) or "").strip()
                if (isinstance(prof_map, dict) and profile in prof_map)
                else str(app_doc.get("approved_config_spec_sha256") or "").strip()
            )
            if (
                expected_image_digest != dr_mod.CURRENT_CANDIDATE_DIGEST
                and not got_cfg_sha
            ):
                errors.append(
                    "Missing approved_config_spec_sha256 in Owner SLO approval document"
                )
            elif got_cfg_sha and got_cfg_sha != exp_cfg_sha:
                errors.append(
                    f"Owner approval config_spec_sha256 mismatch: expected={exp_cfg_sha} got={got_cfg_sha}"
                )

    t1c_doc: dict[str, Any] = {}
    if not t1c_receipt_path.is_file():
        errors.append(f"Missing T1C confirmation receipt: {t1c_receipt_path}")
    else:
        t1c_doc = json.loads(t1c_receipt_path.read_text(encoding="utf-8"))
        if t1c_doc.get("confirmed") is not True:
            errors.append("T1C confirmation receipt `confirmed` is not true")
        if str(t1c_doc.get("app_image_digest") or "").strip() != expected_image_digest:
            errors.append(
                f"T1C receipt app_image_digest ({t1c_doc.get('app_image_digest')!r}) "
                f"!= expected_image_digest ({expected_image_digest!r})"
            )

    return {
        "allowed": len(errors) == 0,
        "expected_image_digest": expected_image_digest,
        "profile": profile,
        "slo_spec_sha256": actual_slo_sha,
        "t1c_receipt_confirmed": t1c_doc.get("confirmed") is True
        and str(t1c_doc.get("app_image_digest") or "").strip() == expected_image_digest,
        "t1c_receipt_digest": t1c_doc.get("app_image_digest"),
        "approval_verification": approval_meta,
        "errors": errors,
    }


def _query_isolated_mariadb(
    compose_base: list[str], site: str, sql: str, timeout: int = 120
) -> list[dict[str, Any]]:
    py_snippet = (
        "import json, os, frappe; "
        "os.chdir('/home/frappe/frappe-bench/sites'); "
        f"frappe.init(site={site!r}, sites_path='.'); "
        "frappe.connect(); "
        f"rows = frappe.db.sql({sql!r}, as_dict=True); "
        "print(json.dumps(rows, default=str)); "
        "frappe.destroy()"
    )
    cp = subprocess.run(
        compose_base
        + [
            "exec",
            "-T",
            "backend",
            "/home/frappe/frappe-bench/env/bin/python",
            "-c",
            py_snippet,
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if cp.returncode != 0:
        raise RuntimeError(
            f"Isolated MariaDB query failed ({cp.returncode}): {cp.stderr.strip()}"
        )
    lines = [ln.strip() for ln in cp.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1]) if lines else []


def _mariadb_lock_status_snapshot(compose_base: list[str], site: str) -> dict[str, Any]:
    rows = _query_isolated_mariadb(
        compose_base,
        site,
        (
            "SHOW GLOBAL STATUS WHERE Variable_name IN ("
            "'Innodb_row_lock_waits','Innodb_row_lock_time',"
            "'Innodb_row_lock_time_avg','Innodb_row_lock_time_max',"
            "'Slow_queries','Threads_connected','Max_used_connections')"
        ),
    )
    return {str(r["Variable_name"]): r["Value"] for r in rows}


def _inspect_index_columns(
    compose_base: list[str], site: str, index_name: str
) -> list[str]:
    rows = _query_isolated_mariadb(
        compose_base,
        site,
        f"SHOW INDEX FROM `tabCSKH Contact Attempt` WHERE Key_name = {index_name!r}",
    )
    rows_sorted = sorted(rows, key=lambda r: int(r.get("Seq_in_index") or 0))
    return [str(r.get("Column_name")) for r in rows_sorted]


def _seed_250k_synthetic_attempts_and_measure_cold_ddl(
    *,
    env_file: Path,
    compose_base: list[str],
    site: str,
    target_rows: int = 250000,
    index_name: str = "idx_cskh_attempt_ownevt_cover",
    poll_interval_sec: float = 0.15,
) -> dict[str, Any]:
    """Seed synthetic zero-PII Contact Attempt rows up to `target_rows`, drop cover index, and measure cold migrator DDL + locks."""
    seed_py = f"""
import json, os, time, frappe
os.chdir('/home/frappe/frappe-bench/sites')
frappe.init(site={site!r}, sites_path='.')
frappe.connect()
try:
    t0 = time.perf_counter()
    cur_cnt = int(frappe.db.sql("SELECT COUNT(*) FROM `tabCSKH Contact Attempt`")[0][0])
    needed = max(0, {int(target_rows)} - cur_cnt)
    batch_size = 5000
    inserted = 0
    while inserted < needed:
        n = min(batch_size, needed - inserted)
        base = cur_cnt + inserted
        vals = []
        for i in range(n):
            seq = base + i + 1
            name = f"SYN-ATT-{{seq:07d}}"
            own_evt = f"SYN-OWNEVT-{{(seq % 50000):06d}}"
            occ = f"2026-11-{{1 + (seq % 14):02d}} {{8 + (seq % 10):02d}}:{{seq % 60:02d}}:00"
            snap = 1 if (seq % 10 != 0) else 0
            vals.append(
                f"({{frappe.db.escape(name)}}, NOW(), NOW(), 'Administrator', 'Administrator', 0, "
                f"{{frappe.db.escape(own_evt)}}, {{frappe.db.escape(occ)}}, {{frappe.db.escape(occ)}}, {{snap}})"
            )
        sql = (
            "INSERT INTO `tabCSKH Contact Attempt` "
            "(`name`, `creation`, `modified`, `modified_by`, `owner`, `docstatus`, "
            "`ownership_event`, `occurred_at`, `recorded_at`, `contact_attempt_snapshot`) VALUES "
            + ",".join(vals)
        )
        frappe.db.sql(sql)
        frappe.db.commit()
        inserted += n
    final_cnt = int(frappe.db.sql("SELECT COUNT(*) FROM `tabCSKH Contact Attempt`")[0][0])
    idx_exists = bool(
        frappe.db.sql("SHOW INDEX FROM `tabCSKH Contact Attempt` WHERE Key_name = %s", ({index_name!r},))
    )
    if idx_exists:
        frappe.db.sql_ddl(f"ALTER TABLE `tabCSKH Contact Attempt` DROP INDEX `{index_name}`")
    idx_after_drop = bool(
        frappe.db.sql("SHOW INDEX FROM `tabCSKH Contact Attempt` WHERE Key_name = %s", ({index_name!r},))
    )
    print(json.dumps({{
        "initial_rows": cur_cnt,
        "inserted_synthetic_rows": inserted,
        "rows_before_cold_ddl": final_cnt,
        "seed_elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "index_dropped_cleanly": not idx_after_drop,
    }}))
finally:
    frappe.destroy()
"""
    seed_cp = subprocess.run(
        compose_base
        + [
            "exec",
            "-T",
            "backend",
            "/home/frappe/frappe-bench/env/bin/python",
            "-c",
            seed_py,
        ],
        capture_output=True,
        text=True,
        timeout=900,
    )
    if seed_cp.returncode != 0:
        raise RuntimeError(
            f"Synthetic 250k row preparation failed ({seed_cp.returncode}): {seed_cp.stderr.strip()}"
        )
    seed_meta = json.loads(
        [ln.strip() for ln in seed_cp.stdout.splitlines() if ln.strip()][-1]
    )

    status_before = _mariadb_lock_status_snapshot(compose_base, site)
    samples: list[dict[str, Any]] = []
    ddl_states_seen: set[str] = set()
    stop_evt = threading.Event()

    def _sampler() -> None:
        while not stop_evt.is_set():
            try:
                plist = _query_isolated_mariadb(
                    compose_base, site, "SHOW FULL PROCESSLIST", timeout=30
                )
                mdl_waiters = []
                active_ddl = []
                for p in plist:
                    st = str(p.get("State") or "")
                    info = str(p.get("Info") or "")
                    if "lock" in st.lower():
                        mdl_waiters.append(
                            {
                                "id": p.get("Id"),
                                "command": p.get("Command"),
                                "time": p.get("Time"),
                                "state": st,
                            }
                        )
                    if (
                        "alter table" in info.lower()
                        or "create index" in info.lower()
                        or "add index" in info.lower()
                    ):
                        ddl_states_seen.add(st or "executing_ddl")
                        active_ddl.append(
                            {
                                "id": p.get("Id"),
                                "time": p.get("Time"),
                                "state": st,
                                "info_prefix": info[:160],
                            }
                        )
                trx = _query_isolated_mariadb(
                    compose_base,
                    site,
                    "SELECT trx_id, trx_state, trx_wait_started, trx_rows_locked FROM information_schema.INNODB_TRX",
                    timeout=30,
                )
                samples.append(
                    {
                        "ts_utc": utc_now_iso(),
                        "process_count": len(plist),
                        "lock_wait_processes": mdl_waiters,
                        "active_ddl_processes": active_ddl,
                        "active_innodb_trx_count": len(trx),
                    }
                )
            except Exception:
                pass
            stop_evt.wait(poll_interval_sec)

    sampler_thread = threading.Thread(target=_sampler, daemon=True)
    sampler_thread.start()
    mig_env = dict(os.environ, MIGRATE_SITES="true")
    try:
        t0 = time.perf_counter()
        mig1 = subprocess.run(
            dr_mod.compose_cmd(
                env_file,
                ["run", "--rm", "-e", "MIGRATE_SITES=true", "migrator"],
                profile_migrate=True,
            ),
            env=mig_env,
            capture_output=True,
            text=True,
            timeout=1800,
        )
        cold_ddl_migrator_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        t1 = time.perf_counter()
        mig2 = subprocess.run(
            dr_mod.compose_cmd(
                env_file,
                ["run", "--rm", "-e", "MIGRATE_SITES=true", "migrator"],
                profile_migrate=True,
            ),
            env=mig_env,
            capture_output=True,
            text=True,
            timeout=1800,
        )
        warm_idempotent_migrator_ms = round((time.perf_counter() - t1) * 1000.0, 3)
    finally:
        stop_evt.set()
        sampler_thread.join(timeout=5.0)

    status_after = _mariadb_lock_status_snapshot(compose_base, site)
    recreated_cols = _inspect_index_columns(compose_base, site, index_name)
    table_stats = _query_isolated_mariadb(
        compose_base,
        site,
        (
            "SELECT TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH "
            "FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tabCSKH Contact Attempt'"
        ),
    )

    ok = (
        mig1.returncode == 0
        and mig2.returncode == 0
        and recreated_cols == EXPECTED_COVER_INDEX_COLS
    )
    return {
        "status": "PASS" if ok else "FAIL",
        "target_synthetic_rows": target_rows,
        "seed_preparation": seed_meta,
        "cold_ddl_migrator_exit_code": mig1.returncode,
        "cold_ddl_migrator_wall_ms": cold_ddl_migrator_ms,
        "warm_idempotent_migrator_exit_code": mig2.returncode,
        "warm_idempotent_migrator_wall_ms": warm_idempotent_migrator_ms,
        "index_name": index_name,
        "index_recreated": recreated_cols == EXPECTED_COVER_INDEX_COLS,
        "index_columns_verified": recreated_cols,
        "table_storage_after_bytes": table_stats[0] if table_stats else {},
        "mariadb_status_before": status_before,
        "mariadb_status_after": status_after,
        "innodb_row_lock_waits_delta": int(status_after.get("Innodb_row_lock_waits", 0))
        - int(status_before.get("Innodb_row_lock_waits", 0)),
        "innodb_row_lock_time_ms_delta": int(
            status_after.get("Innodb_row_lock_time", 0)
        )
        - int(status_before.get("Innodb_row_lock_time", 0)),
        "slow_queries_delta": int(status_after.get("Slow_queries", 0))
        - int(status_before.get("Slow_queries", 0)),
        "lock_sampler_summary": {
            "sample_count": len(samples),
            "ddl_processlist_states_observed": sorted(ddl_states_seen),
            "max_lock_wait_processes": max(
                (len(s["lock_wait_processes"]) for s in samples), default=0
            ),
            "max_active_innodb_trx": max(
                (int(s["active_innodb_trx_count"]) for s in samples), default=0
            ),
            "ddl_Observed_samples": [s for s in samples if s["active_ddl_processes"]][
                :25
            ],
            "samples_head": samples[:25],
        },
    }


def run_isolated_migration_probe(
    *,
    env_file: Path,
    site: str,
    profile: str | None = None,
    require_traffic_closed: bool = False,
    required_index: str | None = "idx_cskh_attempt_ownevt_cover",
    measure_250k_cover_index_ddl: bool = False,
    poll_interval_sec: float = 0.20,
) -> dict[str, Any]:
    env_map = dr_mod.p403_tool.parse_env_file(env_file)
    env_map["SITE_NAME"] = site
    dr_mod.assert_isolated_from_owner_stack(env_map, env_file)
    project_name = str(env_map.get("COMPOSE_PROJECT_NAME") or "").strip()
    compose_base = dr_mod.p403_tool._compose_cmd(env_file, "dr-https")
    cap_keys = (
        "BACKEND_CPUS",
        "BACKEND_MEM_LIMIT",
        "GUNICORN_WORKERS",
        "GUNICORN_THREADS",
        "DB_CPUS",
        "DB_MEM_LIMIT",
        "QUEUE_SHORT_CPUS",
        "QUEUE_SHORT_MEM_LIMIT",
        "QUEUE_LONG_CPUS",
        "QUEUE_LONG_MEM_LIMIT",
    )
    env_resource_caps = {k: env_map[k] for k in cap_keys if k in env_map}
    profile_cfg_sha = (
        dr_mod.get_staging_resource_profile_spec(profile)["config_spec_sha256"]
        if (profile and profile in dr_mod.STAGING_VPS_RESOURCE_PROFILES)
        else None
    )

    running_traffic = dr_mod._list_running_traffic_services(project_name)
    if require_traffic_closed and running_traffic:
        raise RuntimeError(
            f"--require-traffic-closed violated on isolated project {project_name!r}: "
            f"traffic containers still running: {running_traffic}"
        )

    status_before = _mariadb_lock_status_snapshot(compose_base, site)
    indexes_before = _query_isolated_mariadb(
        compose_base, site, "SHOW INDEX FROM `tabCSKH Contact Attempt`"
    )
    attempt_count_rows = _query_isolated_mariadb(
        compose_base, site, "SELECT COUNT(*) AS cnt FROM `tabCSKH Contact Attempt`"
    )
    attempt_rows = int(attempt_count_rows[0]["cnt"]) if attempt_count_rows else 0

    samples: list[dict[str, Any]] = []
    stop_evt = threading.Event()

    def _sampler() -> None:
        while not stop_evt.is_set():
            try:
                plist = _query_isolated_mariadb(
                    compose_base, site, "SHOW FULL PROCESSLIST", timeout=30
                )
                mdl_waiters = [
                    {
                        "id": p.get("Id"),
                        "command": p.get("Command"),
                        "time": p.get("Time"),
                        "state": p.get("State"),
                    }
                    for p in plist
                    if "lock" in str(p.get("State") or "").lower()
                ]
                trx = _query_isolated_mariadb(
                    compose_base,
                    site,
                    "SELECT trx_id, trx_state, trx_wait_started, trx_rows_locked FROM information_schema.INNODB_TRX",
                    timeout=30,
                )
                samples.append(
                    {
                        "ts_utc": utc_now_iso(),
                        "process_count": len(plist),
                        "lock_wait_processes": mdl_waiters,
                        "active_innodb_trx_count": len(trx),
                    }
                )
            except Exception:
                pass
            stop_evt.wait(poll_interval_sec)

    sampler_thread = threading.Thread(target=_sampler, daemon=True)
    sampler_thread.start()
    try:
        t0 = time.perf_counter()
        cp1 = subprocess.run(
            compose_base
            + ["exec", "-T", "backend", "bench", "--site", site, "migrate"],
            capture_output=True,
            text=True,
            timeout=1800,
        )
        migrate_run1_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        t1 = time.perf_counter()
        cp2 = subprocess.run(
            compose_base
            + ["exec", "-T", "backend", "bench", "--site", site, "migrate"],
            capture_output=True,
            text=True,
            timeout=1800,
        )
        migrate_run2_ms = round((time.perf_counter() - t1) * 1000.0, 3)
    finally:
        stop_evt.set()
        sampler_thread.join(timeout=5.0)

    status_after = _mariadb_lock_status_snapshot(compose_base, site)
    var_rows = _query_isolated_mariadb(
        compose_base,
        site,
        "SHOW GLOBAL VARIABLES WHERE Variable_name IN ("
        "'innodb_buffer_pool_size',"
        "'innodb_log_file_size',"
        "'innodb_log_buffer_size',"
        "'innodb_flush_log_at_trx_commit',"
        "'innodb_flush_method',"
        "'innodb_io_capacity',"
        "'innodb_io_capacity_max',"
        "'max_connections',"
        "'character_set_server',"
        "'collation_server'"
        ")",
    )
    mariadb_runtime_vars = {
        str(r.get("Variable_name")): r.get("Value")
        for r in var_rows
        if r.get("Variable_name") is not None
    }
    indexes_after = _query_isolated_mariadb(
        compose_base, site, "SHOW INDEX FROM `tabCSKH Contact Attempt`"
    )
    before_names = sorted({str(r.get("Key_name")) for r in indexes_before})
    after_names = sorted({str(r.get("Key_name")) for r in indexes_after})

    req_idx_cols: list[str] = []
    req_idx_ok = True
    if required_index:
        req_idx_cols = _inspect_index_columns(compose_base, site, required_index)
        if required_index == "idx_cskh_attempt_ownevt_cover":
            req_idx_ok = req_idx_cols == EXPECTED_COVER_INDEX_COLS
        else:
            req_idx_ok = len(req_idx_cols) > 0

    ddl_250k_report: dict[str, Any] | None = None
    if measure_250k_cover_index_ddl:
        ddl_250k_report = _seed_250k_synthetic_attempts_and_measure_cold_ddl(
            env_file=env_file,
            compose_base=compose_base,
            site=site,
            target_rows=250000,
            index_name=required_index or "idx_cskh_attempt_ownevt_cover",
        )

    overall_ok = (
        cp1.returncode == 0
        and cp2.returncode == 0
        and req_idx_ok
        and (ddl_250k_report is None or ddl_250k_report.get("status") == "PASS")
    )

    result: dict[str, Any] = {
        "schema_version": "cskh-p4-isolated-migration-and-lock-report-v1",
        "measured_at_utc": utc_now_iso(),
        "isolated_project": project_name,
        "isolated_site": site,
        "app_image": env_map.get("APP_IMAGE"),
        "configured_resource_profile": {
            "profile_id": profile,
            "config_spec_sha256": profile_cfg_sha,
            "env_resource_caps": env_resource_caps,
        },
        "traffic_closed_verified": len(running_traffic) == 0,
        "running_traffic_services": running_traffic,
        "contact_attempt_row_count_initial": attempt_rows,
        "migrate_run1_exit_code": cp1.returncode,
        "migrate_run1_wall_ms": migrate_run1_ms,
        "migrate_run2_idempotent_exit_code": cp2.returncode,
        "migrate_run2_idempotent_wall_ms": migrate_run2_ms,
        "contact_attempt_indexes_before": before_names,
        "contact_attempt_indexes_after": after_names,
        "newly_created_indexes": sorted(set(after_names) - set(before_names)),
        "required_index_verification": {
            "index_name": required_index,
            "exists_and_columns_match": req_idx_ok,
            "columns": req_idx_cols,
        },
        "mariadb_runtime_variables": mariadb_runtime_vars,
        "mariadb_status_before": status_before,
        "mariadb_status_after": status_after,
        "innodb_row_lock_waits_delta": int(status_after.get("Innodb_row_lock_waits", 0))
        - int(status_before.get("Innodb_row_lock_waits", 0)),
        "innodb_row_lock_time_ms_delta": int(
            status_after.get("Innodb_row_lock_time", 0)
        )
        - int(status_before.get("Innodb_row_lock_time", 0)),
        "slow_queries_delta": int(status_after.get("Slow_queries", 0))
        - int(status_before.get("Slow_queries", 0)),
        "lock_sampler_summary": {
            "sample_count": len(samples),
            "max_lock_wait_processes": max(
                (len(s["lock_wait_processes"]) for s in samples), default=0
            ),
            "max_active_innodb_trx": max(
                (int(s["active_innodb_trx_count"]) for s in samples), default=0
            ),
            "samples": samples[:40],
        },
        "status": "PASS" if overall_ok else "FAIL",
    }
    if ddl_250k_report is not None:
        result["cold_250k_cover_index_ddl_rehearsal"] = ddl_250k_report
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-image-digest", required=True)
    parser.add_argument("--profile", default="s1_canonical_4x4")
    parser.add_argument(
        "--slo-spec",
        type=Path,
        default=REPO_ROOT / "deploy" / "release" / "p4-s1-slo-spec.json",
    )
    parser.add_argument(
        "--expected-slo-sha256",
        default="ccd8f83c97f4ef9fa92cffa08c6811c2119b6bc582a02f78c8bd0ef802cab34d",
    )
    parser.add_argument(
        "--owner-approval-json",
        type=Path,
        default=REPO_ROOT / "deploy" / "release" / "p4-s1-slo-approval.json",
    )
    parser.add_argument(
        "--t1c-confirmation-json",
        type=Path,
        default=REPO_ROOT
        / "deploy"
        / "release"
        / "t1c-candidate-confirmation-receipt.json",
    )
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--site", default=dr_mod.DEFAULT_DR_SITE)
    parser.add_argument("--gate-check-only", action="store_true")
    parser.add_argument(
        "--pre-measurement-isolated-rehearsal",
        action="store_true",
        help="Execute migration & DDL lock probe on isolated Staging prior to Owner load-benchmark approval",
    )
    parser.add_argument("--require-traffic-closed", action="store_true")
    parser.add_argument("--require-index", default="idx_cskh_attempt_ownevt_cover")
    parser.add_argument("--measure-250k-cover-index-ddl", action="store_true")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    gate = validate_digest_bound_governance(
        expected_image_digest=args.expected_image_digest,
        profile=args.profile,
        slo_spec_path=args.slo_spec,
        expected_slo_sha256=args.expected_slo_sha256,
        approval_doc_path=args.owner_approval_json,
        t1c_receipt_path=args.t1c_confirmation_json,
    )
    if args.gate_check_only or (
        not gate["allowed"] and not args.pre_measurement_isolated_rehearsal
    ):
        payload: dict[str, Any] = {
            "schema_version": "cskh-p4-isolated-migration-gate-check-v1",
            "checked_at_utc": utc_now_iso(),
            "gate": gate,
            "migration_executed": False,
            "status": "READY_FOR_ISOLATED_MIGRATION"
            if gate["allowed"]
            else "BLOCKED_GOVERNANCE_GATE",
        }
        rendered = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_bytes(rendered.replace("\r\n", "\n").encode("utf-8"))
        sys.stdout.write(rendered)
        return 0 if gate["allowed"] else 2

    if args.env_file is None:
        raise SystemExit("--env-file is required when running isolated migration probe")

    res = run_isolated_migration_probe(
        env_file=args.env_file,
        site=args.site,
        profile=args.profile,
        require_traffic_closed=args.require_traffic_closed,
        required_index=args.require_index,
        measure_250k_cover_index_ddl=args.measure_250k_cover_index_ddl,
    )
    res["execution_mode"] = (
        "PRE_MEASUREMENT_ISOLATED_STAGING_REHEARSAL"
        if args.pre_measurement_isolated_rehearsal and not gate["allowed"]
        else "GOVERNANCE_APPROVED_ISOLATED_STAGING"
    )
    res["governance_gate"] = gate
    res["report_sha256_self_excluded"] = hashlib.sha256(
        json.dumps(res, sort_keys=True).encode("utf-8")
    ).hexdigest()
    rendered = json.dumps(res, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_bytes(rendered.replace("\r\n", "\n").encode("utf-8"))
    sys.stdout.write(rendered)
    return 0 if res["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
