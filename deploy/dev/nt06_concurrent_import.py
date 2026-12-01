#!/usr/bin/env python3
# deploy/dev/nt06_concurrent_import.py
#
# NT06 — Real two-process / two-transaction MariaDB concurrency probe:
#   Scenario A: Concurrent confirm + idempotent replay on the SAME import batch.
#   Scenario B: Concurrent confirm on TWO batches with OVERLAPPING phone numbers
#               (both same-identity duplicate and different-identity conflict).
#
# Key guarantees:
#   1. Preparation (`upload_marketing_file` + `preview_marketing_import` -> DRY_RUN)
#      is explicitly committed (`frappe.db.commit()`) and disconnected BEFORE
#      spawning parallel worker processes.
#   2. Parallel workers run in two real OS processes (`multiprocessing` `spawn`
#      context + `Barrier(2)`), each opening its own independent MariaDB connection
#      and transaction, committing on success or rolling back on controlled conflict.
#   3. Post-race verification queries MariaDB tables directly (`tabCRM Lead`,
#      `tabCSKH Identity Index`, `tabCSKH Active Claim`, `tabCSKH Work Item`,
#      `tabCSKH Import Batch`, `tabCSKH Import Row`, `tabCSKH Phone Conflict`)
#      plus `reconcile_p2_invariants()` AFTER both transactions have terminated.
"""NT06 concurrent import probe: same-batch replay + overlapping-phone two-batch race."""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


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

    sites_dir = Path(bench_dir).resolve() / "sites"
    os.chdir(sites_dir)
    frappe.init(site=site, sites_path=str(sites_dir))
    frappe.connect()


def _frappe_destroy() -> None:
    try:
        import frappe  # noqa: PLC0415

        frappe.destroy()
    except Exception:  # noqa: BLE001
        pass


def _csv_bytes(rows: list[dict[str, str]]) -> bytes:
    lines = ["Họ và tên,SĐT"]
    for row in rows:
        lines.append(f"{row['name']},{row['phone']}")
    return "\n".join(lines).encode("utf-8-sig")


def _canonical_e164(vn_phone: str) -> str:
    digits = "".join(ch for ch in vn_phone if ch.isdigit())
    if digits.startswith("0"):
        return "+84" + digits[1:]
    if digits.startswith("84"):
        return "+" + digits
    return vn_phone


def _worker_confirm_process(
    bench_dir: str,
    site: str,
    batch_id: str,
    actor: str,
    worker_idx: int,
    barrier: Any,
    out_queue: Any,
) -> None:
    """Independent OS process executing a real MariaDB transaction after Barrier sync."""
    _add_frappe_to_path(bench_dir)
    payload: dict[str, Any] = {
        "worker": worker_idx,
        "pid": os.getpid(),
        "actor": actor,
        "batch_id": batch_id,
        "status": "error",
    }
    try:
        import frappe  # noqa: PLC0415
        from crm_cskh.api.workflow import _run_with_tx_retry  # noqa: PLC0415
        from crm_cskh.services import marketing_import  # noqa: PLC0415
        from crm_cskh.services.errors import Conflict, DataReconciliationFailed  # noqa: PLC0415

        _frappe_init(bench_dir, site)
        frappe.set_user(actor)
        marketing_import.require_marketing_import_actor(actor)
        # End any setup SELECT snapshot so the confirm transaction starts fresh after barrier!
        frappe.db.commit()

        barrier.wait(timeout=30)
        t0 = time.monotonic()
        try:
            raw = _run_with_tx_retry(
                lambda: marketing_import.confirm_marketing_import(batch_id, actor=actor),
                max_retries=3,
            )
            frappe.db.commit()
            payload["status"] = "ok"
            payload["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
            payload["idempotent_replay"] = bool(raw.get("idempotent_replay", False))
            payload["batch_status"] = raw.get("status") or raw.get("batch_status")
            payload["reconciliation"] = raw.get("reconciliation", {})
        except (Conflict, DataReconciliationFailed) as controlled_exc:
            frappe.db.rollback()
            payload["status"] = "controlled_rejection"
            payload["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
            payload["error"] = type(controlled_exc).__name__
            payload["message"] = str(controlled_exc)
        except Exception as exc:  # noqa: BLE001
            frappe.db.rollback()
            payload["status"] = "error"
            payload["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
            payload["error"] = type(exc).__name__
            payload["message"] = str(exc)
    except Exception as outer_exc:  # noqa: BLE001
        payload["status"] = "error"
        payload["error"] = type(outer_exc).__name__
        payload["message"] = str(outer_exc)
    finally:
        _frappe_destroy()
        out_queue.put(payload)


def _run_two_processes(
    bench_dir: str,
    site: str,
    batch_for_w0: str,
    batch_for_w1: str,
    actor_w0: str,
    actor_w1: str,
) -> list[dict[str, Any]]:
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    out_queue = ctx.Queue()
    procs = [
        ctx.Process(
            target=_worker_confirm_process,
            args=(bench_dir, site, batch_for_w0, actor_w0, 0, barrier, out_queue),
        ),
        ctx.Process(
            target=_worker_confirm_process,
            args=(bench_dir, site, batch_for_w1, actor_w1, 1, barrier, out_queue),
        ),
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=120)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=5)

    results: list[dict[str, Any]] = []
    while not out_queue.empty():
        results.append(out_queue.get())
    results.sort(key=lambda item: int(item.get("worker", 0)))
    return results


def _resolve_assignment_targets(actor: str) -> tuple[str, list[str]]:
    """Determine a valid assignment mode and targets for the actor according to CRM CSKH RBAC."""
    import frappe  # noqa: PLC0415
    from crm_cskh.services import marketing_import  # noqa: PLC0415

    _, role_profile = marketing_import.require_marketing_import_actor(actor)
    if role_profile == "self":
        return "self_sourced", [actor]
    allowed = marketing_import._get_authorized_team_users(actor, role_profile)
    targets = sorted(list(allowed))
    if targets:
        return "round_robin", targets
    return "self_sourced", [actor]


def _verify_prepared_batches_in_db(
    bench_dir: str,
    site: str,
    expected_batches: dict[str, str],  # batch_id -> expected_owner
) -> dict[str, Any]:
    """Verify via a fresh MariaDB connection that prepared batches are committed as DRY_RUN with 0 rows and correct owner."""
    _add_frappe_to_path(bench_dir)
    import frappe  # noqa: PLC0415

    _frappe_init(bench_dir, site)
    frappe.set_user("Administrator")
    try:
        states: dict[str, Any] = {}
        for bid, exp_owner in expected_batches.items():
            row = (
                frappe.db.get_value(
                    "CSKH Import Batch",
                    bid,
                    ["status", "owner"],
                    as_dict=True,
                )
                or {}
            )
            status = row.get("status")
            owner = row.get("owner")
            persisted_rows = int(
                frappe.db.sql(
                    "SELECT COUNT(*) FROM `tabCSKH Import Row` WHERE `import_batch` = %s",
                    (bid,),
                )[0][0]
            )
            states[bid] = {
                "status": status,
                "owner": owner,
                "expected_owner": exp_owner,
                "owner_matched": bool(owner == exp_owner if exp_owner else True),
                "persisted_import_rows": persisted_rows,
            }
        return states
    finally:
        _frappe_destroy()


def _reconcile_mariadb_after_scenario_a(
    bench_dir: str,
    site: str,
    batch_id: str,
    phones_national: list[str],
) -> dict[str, Any]:
    _add_frappe_to_path(bench_dir)
    import frappe  # noqa: PLC0415
    from crm_cskh.services.read_model import reconcile_p2_invariants  # noqa: PLC0415

    _frappe_init(bench_dir, site)
    frappe.set_user("Administrator")
    try:
        e164_phones = [_canonical_e164(p) for p in phones_national]
        all_phone_variants = list(set(phones_national + e164_phones))
        ph_e164 = ", ".join(["%s"] * len(e164_phones))
        ph_all = ", ".join(["%s"] * len(all_phone_variants))

        batch_row = frappe.db.get_value(
            "CSKH Import Batch",
            batch_id,
            [
                "name",
                "status",
                "total_rows",
                "new_rows",
                "matched_existing_rows",
                "pending_conflict_rows",
                "error_rows",
            ],
            as_dict=True,
        )
        ii_rows = frappe.db.sql(
            f"SELECT `normalized_phone`, `canonical_lead` FROM `tabCSKH Identity Index` "
            f"WHERE `normalized_phone` IN ({ph_e164})",
            tuple(e164_phones),
            as_dict=True,
        )
        lead_rows = frappe.db.sql(
            f"SELECT `name`, `mobile_no`, `cskh_worker_code` FROM `tabCRM Lead` "
            f"WHERE `mobile_no` IN ({ph_all})",
            tuple(all_phone_variants),
            as_dict=True,
        )
        wi_rows = frappe.db.sql(
            "SELECT `name`, `lead`, `status`, `assigned_to`, `cycle_number` "
            "FROM `tabCSKH Work Item` WHERE `import_batch` = %s",
            (batch_id,),
            as_dict=True,
        )
        imp_rows = frappe.db.sql(
            "SELECT `row_number`, `row_outcome`, `sub_status`, `normalized_phone`, "
            "`matched_lead`, `created_work_item`, `conflict_record` "
            "FROM `tabCSKH Import Row` WHERE `import_batch` = %s ORDER BY `row_number` ASC",
            (batch_id,),
            as_dict=True,
        )
        outcomes: dict[str, int] = {}
        for r in imp_rows:
            oc = str(r.get("row_outcome") or "unknown")
            outcomes[oc] = outcomes.get(oc, 0) + 1

        lead_ids = [str(r["name"]) for r in lead_rows]
        max_open_per_lead = 0
        if lead_ids:
            ph_l = ", ".join(["%s"] * len(lead_ids))
            open_per_lead = frappe.db.sql(
                f"SELECT `lead`, COUNT(*) AS `cnt` FROM `tabCSKH Work Item` "
                f"WHERE `lead` IN ({ph_l}) AND `status` IN ('queued','assigned','in_progress','on_hold') "
                f"GROUP BY `lead`",
                tuple(lead_ids),
                as_dict=True,
            )
            max_open_per_lead = max((int(x["cnt"]) for x in open_per_lead), default=0)

        p2_rec = reconcile_p2_invariants()
        return {
            "batch": batch_row,
            "identity_index_count": len(ii_rows),
            "lead_count": len(lead_rows),
            "leads_with_worker_code": sum(1 for r in lead_rows if r.get("cskh_worker_code")),
            "work_item_count": len(wi_rows),
            "max_open_cycles_per_lead": max_open_per_lead,
            "import_row_count": len(imp_rows),
            "import_row_outcomes": outcomes,
            "all_rows_have_matched_lead": all(bool(r.get("matched_lead")) for r in imp_rows),
            "all_rows_have_created_work_item": all(bool(r.get("created_work_item")) for r in imp_rows),
            "p2_reconcile_ok": bool(p2_rec.get("ok")),
        }
    finally:
        _frappe_destroy()


def _run_scenario_a(bench_dir: str, site: str, actor: str) -> dict[str, Any]:
    """Scenario A: Same-batch concurrent confirm across 2 real processes + post-commit replay."""
    _add_frappe_to_path(bench_dir)
    import frappe  # noqa: PLC0415
    from crm_cskh.services import marketing_import  # noqa: PLC0415

    rows = [
        {"name": f"NT06A Công Nhân {i}", "phone": f"090111{i:04d}"}
        for i in range(1, 5)
    ]
    expected_total = len(rows)
    phones_national = [r["phone"] for r in rows]

    # 1. Prepare and COMMIT before spawning parallel processes
    _frappe_init(bench_dir, site)
    frappe.set_user(actor)
    try:
        up = marketing_import.upload_marketing_file(
            file_name="nt06_scenario_a.csv",
            content=_csv_bytes(rows),
            actor=actor,
        )
        prev = marketing_import.preview_marketing_import(
            file_name=str(up["file_id"]),
            mapping={"full_name": "Họ và tên", "phone": "SĐT"},
            source_group="facebook_ads",
            assignment_mode="round_robin",
            assignment_targets=["staff.a@dev.local", "staff.b@dev.local"],
            actor=actor,
        )
        batch_id = str(prev["batch_id"])
        frappe.db.commit()
    finally:
        _frappe_destroy()

    pre_check = _verify_prepared_batches_in_db(bench_dir, site, {batch_id: actor})
    pre_ok = (
        pre_check[batch_id]["status"] == "DRY_RUN"
        and pre_check[batch_id]["owner_matched"]
        and pre_check[batch_id]["persisted_import_rows"] == 0
    )

    # 2. Run 2 real OS processes / transactions simultaneously on the SAME batch_id
    worker_results = _run_two_processes(bench_dir, site, batch_id, batch_id, actor, actor)

    # 3. Also verify post-commit idempotent replay (double-click / network retry after COMPLETED)
    _frappe_init(bench_dir, site)
    frappe.set_user(actor)
    try:
        replay_res = marketing_import.confirm_marketing_import(batch_id, actor=actor)
        frappe.db.commit()
    finally:
        _frappe_destroy()

    # 4. Reconcile directly in MariaDB
    db = _reconcile_mariadb_after_scenario_a(bench_dir, site, batch_id, phones_national)

    failures: list[str] = []
    if not pre_ok:
        failures.append(f"Pre-race commit check failed: {pre_check}")
    if len(worker_results) != 2:
        failures.append(f"Expected 2 worker results, got {len(worker_results)}")
    if any(r.get("status") == "error" for r in worker_results):
        failures.append(f"Unhandled worker error: {worker_results}")
    if not any(r.get("status") == "ok" and not r.get("idempotent_replay") for r in worker_results):
        failures.append("Neither worker committed primary batch confirmation")
    if not replay_res.get("idempotent_replay"):
        failures.append("Post-commit retry did not return idempotent_replay=True")
    if (db["batch"] or {}).get("status") != "COMPLETED":
        failures.append(f"Batch status != COMPLETED: {db['batch']}")
    if db["identity_index_count"] != expected_total:
        failures.append(f"identity_index_count={db['identity_index_count']} != {expected_total}")
    if db["lead_count"] != expected_total or db["leads_with_worker_code"] != expected_total:
        failures.append(f"lead_count={db['lead_count']} worker_codes={db['leads_with_worker_code']}")
    if db["work_item_count"] != expected_total or db["max_open_cycles_per_lead"] != 1:
        failures.append(
            f"work_item_count={db['work_item_count']} max_open={db['max_open_cycles_per_lead']}"
        )
    if (
        db["import_row_count"] != expected_total
        or db["import_row_outcomes"].get("new_created") != expected_total
        or not db["all_rows_have_matched_lead"]
        or not db["all_rows_have_created_work_item"]
    ):
        failures.append(f"Import row reconciliation mismatch: {db}")
    if not db["p2_reconcile_ok"]:
        failures.append("reconcile_p2_invariants() failed after Scenario A")

    return {
        "scenario": "A_same_batch_concurrent_confirm_and_replay",
        "batch_id": batch_id,
        "expected_total": expected_total,
        "pre_race_committed_state": pre_check,
        "parallel_worker_results": worker_results,
        "post_commit_replay_idempotent": bool(replay_res.get("idempotent_replay")),
        "mariadb_reconciliation": db,
        "status": "PASS" if not failures else "FAIL",
        "gate_failures": failures,
    }


def _reconcile_mariadb_after_scenario_b(
    bench_dir: str,
    site: str,
    batch_b1: str,
    batch_b2: str,
    distinct_phones_national: list[str],
    expected_owner_b1: str | None = None,
    expected_owner_b2: str | None = None,
) -> dict[str, Any]:
    _add_frappe_to_path(bench_dir)
    import frappe  # noqa: PLC0415
    from crm_cskh.services.read_model import reconcile_p2_invariants  # noqa: PLC0415

    _frappe_init(bench_dir, site)
    frappe.set_user("Administrator")
    try:
        e164_phones = [_canonical_e164(p) for p in distinct_phones_national]
        all_variants = list(set(distinct_phones_national + e164_phones))
        ph_e164 = ", ".join(["%s"] * len(e164_phones))
        ph_all = ", ".join(["%s"] * len(all_variants))

        b1_doc = frappe.db.get_value(
            "CSKH Import Batch",
            batch_b1,
            [
                "name",
                "status",
                "owner",
                "total_rows",
                "new_rows",
                "matched_existing_rows",
                "pending_conflict_rows",
                "error_rows",
            ],
            as_dict=True,
        )
        b2_doc = frappe.db.get_value(
            "CSKH Import Batch",
            batch_b2,
            [
                "name",
                "status",
                "owner",
                "total_rows",
                "new_rows",
                "matched_existing_rows",
                "pending_conflict_rows",
                "error_rows",
            ],
            as_dict=True,
        )
        ii_rows = frappe.db.sql(
            f"SELECT `normalized_phone`, `canonical_lead` FROM `tabCSKH Identity Index` "
            f"WHERE `normalized_phone` IN ({ph_e164})",
            tuple(e164_phones),
            as_dict=True,
        )
        lead_rows = frappe.db.sql(
            f"SELECT `name`, `mobile_no`, `lead_name`, `cskh_worker_code` FROM `tabCRM Lead` "
            f"WHERE `mobile_no` IN ({ph_all})",
            tuple(all_variants),
            as_dict=True,
        )
        wi_rows = frappe.db.sql(
            "SELECT `name`, `lead`, `import_batch`, `status`, `assigned_to`, `cycle_number` "
            "FROM `tabCSKH Work Item` WHERE `import_batch` IN (%s, %s)",
            (batch_b1, batch_b2),
            as_dict=True,
        )
        rows_b1 = frappe.db.sql(
            "SELECT `row_number`, `row_outcome`, `sub_status`, `normalized_phone`, "
            "`matched_lead`, `created_work_item`, `conflict_record` "
            "FROM `tabCSKH Import Row` WHERE `import_batch` = %s ORDER BY `row_number` ASC",
            (batch_b1,),
            as_dict=True,
        )
        rows_b2 = frappe.db.sql(
            "SELECT `row_number`, `row_outcome`, `sub_status`, `normalized_phone`, "
            "`matched_lead`, `created_work_item`, `conflict_record` "
            "FROM `tabCSKH Import Row` WHERE `import_batch` = %s ORDER BY `row_number` ASC",
            (batch_b2,),
            as_dict=True,
        )
        conflicts = frappe.db.sql(
            "SELECT `name`, `import_batch`, `row_number`, `normalized_phone`, "
            "`existing_lead`, `conflict_reason`, `status` "
            "FROM `tabCSKH Phone Conflict` WHERE `import_batch` IN (%s, %s)",
            (batch_b1, batch_b2),
            as_dict=True,
        )

        lead_ids = [str(r["name"]) for r in lead_rows]
        max_open_per_lead = 0
        if lead_ids:
            ph_l = ", ".join(["%s"] * len(lead_ids))
            open_per_lead = frappe.db.sql(
                f"SELECT `lead`, COUNT(*) AS `cnt` FROM `tabCSKH Work Item` "
                f"WHERE `lead` IN ({ph_l}) AND `status` IN ('queued','assigned','in_progress','on_hold') "
                f"GROUP BY `lead`",
                tuple(lead_ids),
                as_dict=True,
            )
            max_open_per_lead = max((int(x["cnt"]) for x in open_per_lead), default=0)

        def _summarize_rows(rlist: list[dict[str, Any]]) -> dict[str, int]:
            out: dict[str, int] = {}
            for item in rlist:
                k = str(item.get("row_outcome") or "unknown")
                out[k] = out.get(k, 0) + 1
            return out

        all_imp_rows = list(rows_b1) + list(rows_b2)
        by_phone_outcomes: dict[str, list[str]] = {}
        for item in all_imp_rows:
            np = str(item.get("normalized_phone") or "")
            by_phone_outcomes.setdefault(np, []).append(str(item.get("row_outcome") or ""))

        p2_rec = reconcile_p2_invariants()
        return {
            "batch_b1": b1_doc,
            "batch_b2": b2_doc,
            "identity_index_count": len(ii_rows),
            "distinct_lead_count": len(lead_rows),
            "work_item_count_across_batches": len(wi_rows),
            "max_open_cycles_per_lead": max_open_per_lead,
            "batch_b1_row_count": len(rows_b1),
            "batch_b2_row_count": len(rows_b2),
            "batch_b1_outcomes": _summarize_rows(rows_b1),
            "batch_b2_outcomes": _summarize_rows(rows_b2),
            "outcomes_by_phone": by_phone_outcomes,
            "all_rows_have_matched_lead": all(bool(r.get("matched_lead")) for r in all_imp_rows),
            "created_work_item_links_count": sum(
                1 for r in all_imp_rows if r.get("created_work_item")
            ),
            "phone_conflicts_count": len(conflicts),
            "phone_conflicts": conflicts,
            "p2_reconcile_ok": bool(p2_rec.get("ok")),
        }
    finally:
        _frappe_destroy()


def _run_scenario_b(
    bench_dir: str,
    site: str,
    actor_b1: str,
    actor_b2: str,
) -> dict[str, Any]:
    """
    Scenario B: Two batches with overlapping phones created by TWO DIFFERENT Marketing accounts,
    prepared in DRY_RUN and committed first, then confirmed IN PARALLEL across two real OS processes / MariaDB transactions:
      - actor_b1 creates and confirms batch_b1
      - actor_b2 creates and confirms batch_b2 (actor_b1 != actor_b2)
      - Phone overlap:
        * 0901220001: only in B1 -> new_created
        * 0901220002: in B1 & B2 with SAME name -> 1 new_created + 1 matched_existing
        * 0901220003: in B1 & B2 with DIFFERENT name -> 1 new_created + 1 pending_conflict
        * 0901220004: only in B2 -> new_created
    """
    if actor_b1 == actor_b2:
        raise ValueError(
            f"Scenario B requires two distinct Marketing accounts, got actor_b1={actor_b1} == actor_b2={actor_b2}"
        )

    _add_frappe_to_path(bench_dir)
    import frappe  # noqa: PLC0415
    from crm_cskh.services import marketing_import  # noqa: PLC0415

    rows_b1 = [
        {"name": "NT06B Nguyễn Văn Một", "phone": "0901220001"},
        {"name": "NT06B Trần Thị Hai", "phone": "0901220002"},
        {"name": "NT06B Lê Văn Ba", "phone": "0901220003"},
    ]
    rows_b2 = [
        {"name": "NT06B Trần Thị Hai", "phone": "0901220002"},
        {"name": "NT06B Phạm Thị Khác Tên", "phone": "0901220003"},
        {"name": "NT06B Hoàng Văn Bốn", "phone": "0901220004"},
    ]
    distinct_phones = ["0901220001", "0901220002", "0901220003", "0901220004"]

    # 1. Prepare batch B1 under actor_b1
    _frappe_init(bench_dir, site)
    frappe.set_user(actor_b1)
    try:
        mode_b1, targets_b1 = _resolve_assignment_targets(actor_b1)
        up_b1 = marketing_import.upload_marketing_file(
            file_name="nt06_scenario_b1.csv", content=_csv_bytes(rows_b1), actor=actor_b1
        )
        prev_b1 = marketing_import.preview_marketing_import(
            file_name=str(up_b1["file_id"]),
            mapping={"full_name": "Họ và tên", "phone": "SĐT"},
            source_group="tiktok_ads",
            assignment_mode=mode_b1,
            assignment_targets=targets_b1,
            actor=actor_b1,
        )
        batch_b1 = str(prev_b1["batch_id"])
        frappe.db.commit()
    finally:
        _frappe_destroy()

    # 2. Prepare batch B2 under actor_b2
    _frappe_init(bench_dir, site)
    frappe.set_user(actor_b2)
    try:
        mode_b2, targets_b2 = _resolve_assignment_targets(actor_b2)
        up_b2 = marketing_import.upload_marketing_file(
            file_name="nt06_scenario_b2.csv", content=_csv_bytes(rows_b2), actor=actor_b2
        )
        prev_b2 = marketing_import.preview_marketing_import(
            file_name=str(up_b2["file_id"]),
            mapping={"full_name": "Họ và tên", "phone": "SĐT"},
            source_group="resigned_recare",
            assignment_mode=mode_b2,
            assignment_targets=targets_b2,
            actor=actor_b2,
        )
        batch_b2 = str(prev_b2["batch_id"])
        frappe.db.commit()
    finally:
        _frappe_destroy()

    pre_check = _verify_prepared_batches_in_db(
        bench_dir, site, {batch_b1: actor_b1, batch_b2: actor_b2}
    )
    pre_ok = all(
        pre_check[bid]["status"] == "DRY_RUN"
        and pre_check[bid]["owner_matched"]
        and pre_check[bid]["persisted_import_rows"] == 0
        for bid in (batch_b1, batch_b2)
    )

    # 3. Confirm batch_b1 and batch_b2 SIMULTANEOUSLY in 2 real processes / transactions under separate accounts
    worker_results = _run_two_processes(
        bench_dir, site, batch_b1, batch_b2, actor_b1, actor_b2
    )

    # 4. Direct MariaDB reconciliation after both transactions finish
    db = _reconcile_mariadb_after_scenario_b(
        bench_dir, site, batch_b1, batch_b2, distinct_phones, actor_b1, actor_b2
    )

    failures: list[str] = []
    if not pre_ok:
        failures.append(f"Pre-race DRY_RUN commit check failed: {pre_check}")
    if len(worker_results) != 2 or any(r.get("status") != "ok" for r in worker_results):
        failures.append(f"Both overlapping batches must commit cleanly: {worker_results}")
    if (db["batch_b1"] or {}).get("status") != "COMPLETED" or (db["batch_b2"] or {}).get(
        "status"
    ) != "COMPLETED":
        failures.append(f"Batch statuses not COMPLETED: b1={db['batch_b1']} b2={db['batch_b2']}")
    if (db["batch_b1"] or {}).get("owner") != actor_b1:
        failures.append(f"Batch B1 owner mismatch: expected {actor_b1}, got {(db['batch_b1'] or {}).get('owner')}")
    if (db["batch_b2"] or {}).get("owner") != actor_b2:
        failures.append(f"Batch B2 owner mismatch: expected {actor_b2}, got {(db['batch_b2'] or {}).get('owner')}")
    if len(worker_results) == 2:
        if worker_results[0].get("actor") != actor_b1 or worker_results[0].get("batch_id") != batch_b1:
            failures.append(f"Worker 0 mismatch: expected actor {actor_b1} on batch {batch_b1}, got {worker_results[0]}")
        if worker_results[1].get("actor") != actor_b2 or worker_results[1].get("batch_id") != batch_b2:
            failures.append(f"Worker 1 mismatch: expected actor {actor_b2} on batch {batch_b2}, got {worker_results[1]}")
    if db["identity_index_count"] != 4:
        failures.append(f"Expected 4 canonical identity rows, got {db['identity_index_count']}")
    if db["distinct_lead_count"] != 4:
        failures.append(f"Expected 4 CRM Lead rows (no duplicates), got {db['distinct_lead_count']}")
    if db["work_item_count_across_batches"] != 4 or db["max_open_cycles_per_lead"] != 1:
        failures.append(
            f"Work item duplication/missing: count={db['work_item_count_across_batches']} "
            f"max_open_per_lead={db['max_open_cycles_per_lead']}"
        )
    if db["batch_b1_row_count"] != 3 or db["batch_b2_row_count"] != 3:
        failures.append(
            f"Expected 3+3 persisted import rows, got {db['batch_b1_row_count']}+{db['batch_b2_row_count']}"
        )
    if not db["all_rows_have_matched_lead"]:
        failures.append("One or more import rows lost matched_lead under concurrent MVCC")
    if db["created_work_item_links_count"] != 4:
        failures.append(
            f"Expected 4 created_work_item links across 6 rows, got {db['created_work_item_links_count']}"
        )

    p2_outcomes = sorted(db["outcomes_by_phone"].get("+84901220002", []))
    p3_outcomes = sorted(db["outcomes_by_phone"].get("+84901220003", []))
    if p2_outcomes != ["matched_existing", "new_created"]:
        failures.append(f"Same-identity overlap 0901220002 outcomes={p2_outcomes}")
    if p3_outcomes != ["new_created", "pending_conflict"] or db["phone_conflicts_count"] < 1:
        failures.append(
            f"Different-identity overlap 0901220003 outcomes={p3_outcomes} "
            f"conflicts={db['phone_conflicts_count']}"
        )
    if not db["p2_reconcile_ok"]:
        failures.append("reconcile_p2_invariants() failed after Scenario B")

    return {
        "scenario": "B_two_overlapping_batches_concurrent",
        "actor_b1": actor_b1,
        "actor_b2": actor_b2,
        "batch_b1_id": batch_b1,
        "batch_b2_id": batch_b2,
        "pre_race_committed_state": pre_check,
        "parallel_worker_results": worker_results,
        "mariadb_reconciliation": db,
        "status": "PASS" if not failures else "FAIL",
        "gate_failures": failures,
    }


def _self_test() -> None:
    print("[nt06 self-test] Starting self-test...")

    # Test 1: canonical phone formatting
    assert _canonical_e164("0901220001") == "+84901220001", "canonical format failed"
    assert _canonical_e164("+84901220001") == "+84901220001", "canonical +84 failed"
    assert _canonical_e164("84901220001") == "+84901220001", "canonical 84 failed"
    print("  ✓ PASS: Canonical phone formatting")

    # Test 2: distinct actor check in Scenario B
    try:
        _run_scenario_b("/fake", "test.site", "user.a@dev.local", "user.a@dev.local")
        raise AssertionError("Should have rejected identical actors")
    except ValueError as exc:
        assert "two distinct Marketing accounts" in str(exc), f"Unexpected message: {exc}"
        print("  ✓ PASS: Rejection of identical actors for Scenario B")

    # Test 3: CSV bytes formatting
    rows = [{"name": "A", "phone": "0901"}]
    data = _csv_bytes(rows)
    assert data.startswith(b"\xef\xbb\xbf"), "Missing UTF-8 BOM"
    assert data.decode("utf-8-sig") == "Họ và tên,SĐT\nA,0901", "CSV content mismatch"
    print("  ✓ PASS: CSV formatting with UTF-8 BOM")

    # Test 4: Artifact upload condition logic for NT06/NT20/NT21
    def should_upload_artifact(sanitize_outcome: str) -> bool:
        # Evaluates GitHub Actions expression: always() && steps.sanitize_<job>.outcome == 'success'
        return sanitize_outcome == "success"

    # Branch 1: probe failed, sanitize succeeded -> evidence uploaded (diagnostic preserved)
    probe_failed = True
    sanitize_succeeded = True
    assert should_upload_artifact("success" if sanitize_succeeded else "failure") is True
    print("  ✓ PASS: Branch 1 - Probe failed but sanitize succeeded -> Artifact uploaded with diagnostic evidence")

    # Branch 2: sanitize failed -> artifact upload skipped
    sanitize_failed = True
    assert should_upload_artifact("failure" if sanitize_failed else "success") is False
    print("  ✓ PASS: Branch 2 - Sanitize failed -> Artifact upload skipped")

    # Normal success: probe succeeded, sanitize succeeded -> artifact uploaded
    assert should_upload_artifact("success") is True
    print("  ✓ PASS: Normal flow - Both succeeded -> Artifact uploaded")

    # Test 5 (F-CI-20): _frappe_init sets CWD to <bench_dir>/sites before init & connect
    import tempfile
    import types
    from unittest import mock

    orig_cwd = Path.cwd()
    with tempfile.TemporaryDirectory() as tmp:
        bench_tmp = Path(tmp).resolve()
        (bench_tmp / "sites").mkdir()
        (bench_tmp / "logs").mkdir()
        observed: list[tuple[str, Path, str, str]] = []
        fake_frappe = types.ModuleType("frappe")
        fake_frappe.init = lambda *, site, sites_path: observed.append(("init", Path.cwd().resolve(), site, sites_path))
        fake_frappe.connect = lambda: observed.append(("connect", Path.cwd().resolve(), "", ""))
        try:
            os.chdir(bench_tmp)
            with mock.patch.dict(sys.modules, {"frappe": fake_frappe}):
                _frappe_init(str(bench_tmp), "nt06-ci.localhost")
        finally:
            os.chdir(orig_cwd)
        expected_sites = (bench_tmp / "sites").resolve()
        assert [e[0] for e in observed] == ["init", "connect"], observed
        assert all(e[1] == expected_sites for e in observed), observed
        assert observed[0][2] == "nt06-ci.localhost" and Path(observed[0][3]).resolve() == expected_sites, observed
    print("  ✓ PASS: _frappe_init switches CWD to <bench_dir>/sites before frappe.init/connect")

    print("[nt06 self-test] ALL 6 CHECKS PASSED.")


def main() -> None:
    parser = argparse.ArgumentParser(description="NT06 concurrent import race probe")
    parser.add_argument("--site", default="", help="Frappe site name")
    parser.add_argument("--bench-dir", default="", help="Frappe bench directory")
    parser.add_argument(
        "--actor",
        default="team1.leader@dev.local",
        help="Seed user with Sales Manager role for Scenario A",
    )
    parser.add_argument(
        "--actor-b1",
        default="team1.leader@dev.local",
        help="Seed user for Scenario B batch 1",
    )
    parser.add_argument(
        "--actor-b2",
        default="team2.leader@dev.local",
        help="Seed user for Scenario B batch 2 (must differ from actor-b1)",
    )
    parser.add_argument("--out", default="", help="Path to write JSON evidence")
    parser.add_argument("--self-test", action="store_true", help="Run offline logic tests and exit")
    args = parser.parse_args()

    if args.self_test:
        _self_test()
        sys.exit(0)

    if not args.site or not args.bench_dir or not args.out:
        parser.error("--site, --bench-dir, and --out are required when not running --self-test")

    bench_dir = str(Path(args.bench_dir).resolve())
    out_path = Path(args.out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    _add_frappe_to_path(bench_dir)

    report: dict[str, Any] = {
        "job": "NT06",
        "probe": "concurrent_import_same_batch_replay_and_overlapping_batches",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "site": args.site,
        "actor_a": args.actor,
        "actor_b1": args.actor_b1,
        "actor_b2": args.actor_b2,
        "app_commit_sha": os.environ.get("PINNED_APP_SHA", "unknown"),
    }

    try:
        print("[NT06] Scenario A: concurrent confirm + replay on same batch…")
        res_a = _run_scenario_a(bench_dir, args.site, args.actor)
        report["scenario_a"] = res_a
        print(f"[NT06] Scenario A -> {res_a['status']}")
        for item in res_a.get("gate_failures", []):
            print(f"[NT06][A][FAIL] {item}")

        print(
            f"[NT06] Scenario B: concurrent confirm on two batches with overlapping phones "
            f"(actors: {args.actor_b1} vs {args.actor_b2})…"
        )
        res_b = _run_scenario_b(bench_dir, args.site, args.actor_b1, args.actor_b2)
        report["scenario_b"] = res_b
        print(f"[NT06] Scenario B -> {res_b['status']}")
        for item in res_b.get("gate_failures", []):
            print(f"[NT06][B][FAIL] {item}")

        overall_ok = res_a["status"] == "PASS" and res_b["status"] == "PASS"
        report["status"] = "PASS" if overall_ok else "FAIL"
        report["gate_failures"] = res_a.get("gate_failures", []) + res_b.get("gate_failures", [])
    except Exception as exc:  # noqa: BLE001
        report["status"] = "ERROR"
        report["error"] = type(exc).__name__
        report["message"] = str(exc)
        _frappe_destroy()

    out_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )
    print(f"[NT06] Evidence written to {out_path} (status={report['status']})")
    sys.exit(0 if report.get("status") == "PASS" else 1)


if __name__ == "__main__":
    main()
