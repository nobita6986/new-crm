#!/usr/bin/env python3
# deploy/dev/nt21_backup_restore_verify.py
#
# NT21 — Backup with files -> clean-site restore -> migrate -> data, file & RBAC verification.
#
# Modes:
#   - `--mode prepare-source` : Populates `src-site` BEFORE `bench backup --with-files` with
#                               complete CRM Marketing domain records (Team 1 & Team 2 imports,
#                               contact logs, interview, joining appointment, actual placement,
#                               `>= 8`-day milestone, post-transfer cycle `staff.a -> staff.b`,
#                               PII & 0-PII `.xlsx` exports, and both private & public files),
#                               saving pre-backup counts and SHA-256 file manifest.
#   - `--mode verify`         : Verifies on `dst-site` AFTER `bench restore` + `bench migrate`:
#                               1. Exact 23-DocType row-count parity (`src == dst`) + non-zero
#                                  Marketing counts + `reconcile_p2_invariants()["ok"] == True`.
#                               2. Exact `public/files` & `private/files` byte-level SHA-256
#                                  parity + `.xlsx` download check.
#                               3. Mandatory RBAC verification using real seed accounts
#                                  (`crm.admin@dev.local`, `team1.leader@dev.local`,
#                                  `staff.a@dev.local`, `staff.b@dev.local`, `staff.c@dev.local`,
#                                  `bod.viewer@dev.local`) via `frappe.get_list`,
#                                  `frappe.has_permission`, and `crm_cskh.api.marketing_crm.*`.
#                               4. STRICT FAIL-CLOSED RULE: any mandatory RBAC check with
#                                  `status != "PASS"` (including `"SKIP"`) FAILS the gate.
#   - `--self-test`           : Offline unit check verifying `evaluate_mandatory_rbac_gate`
#                               treats `"SKIP"` as a hard gate failure.
"""NT21 backup-restore-migrate data, file, and mandatory seed-RBAC verification."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DOCTYPES: tuple[str, ...] = (
    "CRM Lead",
    "CSKH Worker Phone",
    "CSKH Identity Index",
    "CSKH Active Claim",
    "CSKH Campaign",
    "CSKH Work Item",
    "CSKH Assignment History",
    "CSKH Contact Attempt",
    "CSKH Interview Appointment",
    "CSKH Joining Appointment",
    "CSKH Placement",
    "CSKH Workday Confirmation",
    "CSKH Milestone Event",
    "CSKH Import Batch",
    "CSKH Import Row",
    "CSKH Phone Conflict",
    "CSKH Receiving Unit",
    "CSKH Referrer",
    "CSKH Outcome Code",
    "CSKH Policy",
    "CSKH Working Calendar",
    "CSKH Export Job",
    "File",
)

MIN_COUNTS_DST: dict[str, int] = {
    "CRM Lead": 19,
    "CSKH Work Item": 4,
    "CSKH Contact Attempt": 1,
    "CSKH Interview Appointment": 1,
    "CSKH Joining Appointment": 1,
    "CSKH Placement": 1,
    "CSKH Workday Confirmation": 1,
    "CSKH Milestone Event": 1,
    "CSKH Import Batch": 2,
    "CSKH Import Row": 4,
    "CSKH Receiving Unit": 1,
    "CSKH Referrer": 1,
    "CSKH Working Calendar": 1,
    "CSKH Export Job": 2,
    "File": 4,
}

MANDATORY_RBAC_KEYS: tuple[str, ...] = (
    "seed_accounts_present_and_roles_intact",
    "crm_admin_capabilities_and_read_scope",
    "team1_leader_team_isolation_l23",
    "staff_a_row_scope_and_post_transfer_redaction",
    "staff_b_current_owner_access",
    "bod_viewer_zero_pii_and_export_block",
)


def evaluate_mandatory_rbac_gate(checks: dict[str, dict[str, Any]]) -> tuple[bool, list[str]]:
    """
    Enforce strict fail-closed RBAC evaluation:
    Every key in `MANDATORY_RBAC_KEYS` MUST exist and carry `status == "PASS"`.
    `"SKIP"`, `"FAIL"`, `"ERROR"`, or missing keys strictly fail the gate.
    """
    failures: list[str] = []
    for key in MANDATORY_RBAC_KEYS:
        entry = checks.get(key)
        if not isinstance(entry, dict):
            failures.append(f"{key}:MISSING")
            continue
        st = str(entry.get("status") or "").upper()
        if st != "PASS":
            failures.append(f"{key}:{st or 'EMPTY'}")
    for extra_key, entry in checks.items():
        if extra_key in MANDATORY_RBAC_KEYS or not isinstance(entry, dict):
            continue
        st = str(entry.get("status") or "").upper()
        if st != "PASS":
            failures.append(f"{extra_key}:{st or 'EMPTY'}")
    return (len(failures) == 0), failures


def resolve_single_batch_work_item(
    frappe_mod: Any,
    batch_id: str,
    raw_phone: str,
    *,
    expected_row_number: int | None = None,
    expected_assignee: str | None = None,
) -> str:
    """
    Resolve the exact `CSKH Work Item` created for `(batch_id, normalized_phone)`.
    In a headered CSV (`header_row = 1`), data rows start at `row_number = 2` (NOT 1).
    Fails closed unless EXACTLY ONE row matches and points to a valid `CSKH Work Item`.
    """
    from crm_cskh.services.phone_identity import normalize_vn_phone  # noqa: PLC0415

    norm_phone = normalize_vn_phone(raw_phone)
    rows = frappe_mod.db.sql(
        "SELECT `name`, `row_number`, `row_outcome`, `normalized_phone`, `created_work_item` "
        "FROM `tabCSKH Import Row` "
        "WHERE `import_batch` = %s AND `normalized_phone` = %s",
        (batch_id, norm_phone),
        as_dict=True,
    )
    if len(rows) != 1:
        raise RuntimeError(
            f"Expected exactly 1 CSKH Import Row for batch={batch_id!r}, "
            f"normalized_phone={norm_phone!r}; found {len(rows)}: {rows}"
        )
    row = rows[0]
    if expected_row_number is not None and int(row.get("row_number") or 0) != expected_row_number:
        raise RuntimeError(
            f"Headered CSV row_number mismatch for batch={batch_id!r}, phone={norm_phone!r}: "
            f"expected row_number={expected_row_number}, got {row.get('row_number')}"
        )
    wi_id = str(row.get("created_work_item") or "").strip()
    if not wi_id or wi_id == "None" or not frappe_mod.db.exists("CSKH Work Item", wi_id):
        raise RuntimeError(
            f"Import row {row.get('name')!r} did not yield a valid single CSKH Work Item: {row}"
        )
    if expected_assignee is not None:
        actual_owner = frappe_mod.db.get_value("CSKH Work Item", wi_id, "assigned_to")
        if actual_owner != expected_assignee:
            raise RuntimeError(
                f"Work Item {wi_id!r} assignee={actual_owner!r} != expected {expected_assignee!r}"
            )
    return wi_id


def evaluate_bod_worker_phone_access(
    frappe_mod: Any, forbidden_cls: type[BaseException]
) -> dict[str, Any]:
    """
    Verify BOD Viewer is strictly denied access to `CSKH Worker Phone` without altering app perms:
      - PASS if `has_permission(..., ptype='read')` is False AND `frappe.get_list('CSKH Worker Phone')`
        raises `PermissionError` / `Forbidden` (or returns 0 rows when read perm is False).
      - FAIL if `get_list` returns ANY rows (`len > 0`) OR `has_permission` grants read access.
    """
    has_read_perm = bool(
        frappe_mod.has_permission("CSKH Worker Phone", ptype="read", user="bod.viewer@dev.local")
    )
    perm_err_cls = getattr(frappe_mod, "PermissionError", PermissionError)
    try:
        rows = frappe_mod.get_list("CSKH Worker Phone", limit_page_length=20)
    except (perm_err_cls, forbidden_cls) as exc:
        return {
            "denied_correctly": (not has_read_perm),
            "denial_mode": type(exc).__name__,
            "rows_returned": 0,
            "has_read_perm": has_read_perm,
        }
    rows_cnt = len(rows or [])
    denied_ok = (rows_cnt == 0) and (not has_read_perm)
    return {
        "denied_correctly": denied_ok,
        "denial_mode": "empty_list_no_read_perm" if denied_ok else "DATA_RETURNED_OR_PERMITTED",
        "rows_returned": rows_cnt,
        "has_read_perm": has_read_perm,
    }


def _run_self_test() -> int:
    sample_pass = {k: {"status": "PASS"} for k in MANDATORY_RBAC_KEYS}
    ok1, fail1 = evaluate_mandatory_rbac_gate(sample_pass)
    assert ok1 and fail1 == [], f"Expected PASS, got {fail1}"

    sample_skip = dict(sample_pass)
    sample_skip["bod_viewer_zero_pii_and_export_block"] = {"status": "SKIP", "note": "missing"}
    ok2, fail2 = evaluate_mandatory_rbac_gate(sample_skip)
    assert not ok2 and "bod_viewer_zero_pii_and_export_block:SKIP" in fail2, (
        f"SKIP must fail mandatory RBAC gate, got ok={ok2} fail={fail2}"
    )

    sample_missing = {k: {"status": "PASS"} for k in MANDATORY_RBAC_KEYS[:-1]}
    ok3, fail3 = evaluate_mandatory_rbac_gate(sample_missing)
    assert not ok3 and f"{MANDATORY_RBAC_KEYS[-1]}:MISSING" in fail3

    # Verify BOD CSKH Worker Phone access evaluator: PermissionError -> PASS; returned rows -> FAIL
    class _DummyPermErr(Exception):
        pass

    class _DummyForbidden(Exception):
        pass

    class _DeniedFrappe:
        PermissionError = _DummyPermErr

        @staticmethod
        def has_permission(*_a: Any, **_k: Any) -> bool:
            return False

        @staticmethod
        def get_list(*_a: Any, **_k: Any) -> list[Any]:
            raise _DummyPermErr("No permission for CSKH Worker Phone")

    class _LeakingFrappe:
        PermissionError = _DummyPermErr

        @staticmethod
        def has_permission(*_a: Any, **_k: Any) -> bool:
            return False

        @staticmethod
        def get_list(*_a: Any, **_k: Any) -> list[Any]:
            return [{"name": "WP-LEAK-01"}]

    denied_res = evaluate_bod_worker_phone_access(_DeniedFrappe, _DummyForbidden)
    assert denied_res["denied_correctly"] is True and denied_res["rows_returned"] == 0, denied_res

    leaked_res = evaluate_bod_worker_phone_access(_LeakingFrappe, _DummyForbidden)
    assert leaked_res["denied_correctly"] is False and leaked_res["rows_returned"] == 1, leaked_res

    # F-CI-20: Verify _frappe_init chdirs to <bench_dir>/sites before frappe.init/connect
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
                _frappe_init(str(bench_tmp), "nt21-src.localhost")
        finally:
            os.chdir(orig_cwd)
        expected_sites = (bench_tmp / "sites").resolve()
        assert [e[0] for e in observed] == ["init", "connect"], observed
        assert all(e[1] == expected_sites for e in observed), observed
        assert observed[0][2] == "nt21-src.localhost" and Path(observed[0][3]).resolve() == expected_sites, observed

    print(
        "[NT21][self-test] PASS — SKIP/MISSING/FAIL rejected; BOD Worker Phone PermissionError->PASS & data->FAIL verified; _frappe_init CWD verified."
    )
    return 0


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


def _snap_counts(bench_dir: str, site: str) -> dict[str, int]:
    import frappe  # noqa: PLC0415

    _frappe_init(bench_dir, site)
    frappe.set_user("Administrator")
    try:
        counts: dict[str, int] = {}
        for dt in DOCTYPES:
            try:
                counts[dt] = int(frappe.db.count(dt))
            except Exception:  # noqa: BLE001
                counts[dt] = -1
        return counts
    finally:
        _frappe_destroy()


def _snap_site_files(bench_dir: str, site: str) -> dict[str, dict[str, str]]:
    """Return `{ 'public/files': {rel: sha256}, 'private/files': {rel: sha256} }`."""
    out: dict[str, dict[str, str]] = {}
    for folder in ("public/files", "private/files"):
        base = Path(bench_dir) / "sites" / site / folder
        mapping: dict[str, str] = {}
        if base.is_dir():
            for fpath in sorted(base.rglob("*")):
                if fpath.is_file():
                    rel = fpath.relative_to(base).as_posix()
                    mapping[rel] = hashlib.sha256(fpath.read_bytes()).hexdigest()
        out[folder] = mapping
    return out


# ---------------------------------------------------------------------------
# Mode: prepare-source (runs BEFORE `bench backup --with-files`)
# ---------------------------------------------------------------------------

def run_prepare_source(bench_dir: str, src_site: str, manifest_out: Path) -> int:
    _add_frappe_to_path(bench_dir)
    import frappe  # noqa: PLC0415
    from frappe.utils import getdate, now_datetime  # noqa: PLC0415
    from crm_cskh.services import (  # noqa: PLC0415
        marketing_import,
        marketing_placement,
        marketing_reporting,
    )
    from crm_cskh.services.read_model import reconcile_p2_invariants  # noqa: PLC0415

    _frappe_init(bench_dir, src_site)
    try:
        # 1. Catalog items as CRM Admin
        frappe.set_user("crm.admin@dev.local")
        marketing_placement.save_receiving_unit(
            unit_code="UNIT-NT21-01",
            unit_name="Công ty Điện tử NT21",
            industrial_zone="KCN Quế Võ",
            province_district="Bắc Ninh",
            requires_interview=True,
            milestone_check_offset_days=8,
            care_reminder_offsets_csv="1,3,7",
            actor="crm.admin@dev.local",
        )
        marketing_placement.save_referrer(
            referrer_code="CTV-NT21-01",
            full_name="CTV Nguyễn Văn Giới",
            phone="0904440099",
            actor="crm.admin@dev.local",
        )

        # 2. Team 1 import (3 workers: 2 assigned to staff.a, 1 assigned to staff.b)
        frappe.set_user("team1.leader@dev.local")
        csv_t1 = (
            "Họ và tên,SĐT\n"
            "NT21 Công Nhân Chuyển Giao,0904440001\n"
            "NT21 Công Nhân B,0904440002\n"
            "NT21 Công Nhân Đang Mở A,0904440004\n"
        ).encode("utf-8-sig")
        up_t1 = marketing_import.upload_marketing_file(
            file_name="nt21_team1_import.csv",
            content=csv_t1,
            actor="team1.leader@dev.local",
        )
        prev_t1 = marketing_import.preview_marketing_import(
            file_name=str(up_t1["file_id"]),
            mapping={"full_name": "Họ và tên", "phone": "SĐT"},
            source_group="ctv_referral",
            referrer="CTV-NT21-01",
            assignment_mode="round_robin",
            assignment_targets=["staff.a@dev.local", "staff.b@dev.local"],
            actor="team1.leader@dev.local",
        )
        batch_t1_id = str(prev_t1["batch_id"])
        marketing_import.confirm_marketing_import(
            batch_t1_id, actor="team1.leader@dev.local"
        )
        # Header is row 1 -> data rows are rows 2, 3, 4; resolve by (batch, normalized_phone) & assert exact 1
        wi_t1_a_transferred = resolve_single_batch_work_item(
            frappe,
            batch_t1_id,
            "0904440001",
            expected_row_number=2,
            expected_assignee="staff.a@dev.local",
        )
        _wi_t1_b_second = resolve_single_batch_work_item(
            frappe,
            batch_t1_id,
            "0904440002",
            expected_row_number=3,
            expected_assignee="staff.b@dev.local",
        )
        wi_t1_a_active = resolve_single_batch_work_item(
            frappe,
            batch_t1_id,
            "0904440004",
            expected_row_number=4,
            expected_assignee="staff.a@dev.local",
        )

        # 3. Team 2 import (1 worker assigned to staff.c — foreign team to Team 1)
        frappe.set_user("team2.leader@dev.local")
        csv_t2 = "Họ và tên,SĐT\nNT21 Công Nhân Nhóm 2,0904440003\n".encode("utf-8-sig")
        up_t2 = marketing_import.upload_marketing_file(
            file_name="nt21_team2_import.csv",
            content=csv_t2,
            actor="team2.leader@dev.local",
        )
        prev_t2 = marketing_import.preview_marketing_import(
            file_name=str(up_t2["file_id"]),
            mapping={"full_name": "Họ và tên", "phone": "SĐT"},
            source_group="facebook_ads",
            assignment_mode="explicit_user",
            assignment_targets=["staff.c@dev.local"],
            actor="team2.leader@dev.local",
        )
        batch_t2_id = str(prev_t2["batch_id"])
        marketing_import.confirm_marketing_import(
            batch_t2_id, actor="team2.leader@dev.local"
        )
        wi_t2_c = resolve_single_batch_work_item(
            frappe,
            batch_t2_id,
            "0904440003",
            expected_row_number=2,
            expected_assignee="staff.c@dev.local",
        )

        # 4. Full lifecycle on wi_t1_a_transferred as staff.a@dev.local:
        #    contact log (with required pause_reason + pause_review_date per Plan §5.4)
        #    -> interview passed -> joining -> placement -> >=8d milestone
        today_d = getdate(now_datetime())
        frappe.set_user("staff.a@dev.local")
        marketing_placement.record_contact_log(
            work_item=wi_t1_a_transferred,
            channel="phone_call",
            outcome_code="connected_interested",
            note="Ứng viên đồng ý phỏng vấn NT21",
            pause_reason="Chờ điều phối nhà máy xác nhận ca phỏng vấn",
            pause_review_date=(today_d + timedelta(days=1)).isoformat(),
            actor="staff.a@dev.local",
        )
        iv_dt_str = f"{(today_d - timedelta(days=11)).isoformat()} 09:00:00"
        iv = marketing_placement.schedule_interview(
            work_item=wi_t1_a_transferred,
            scheduled_at=iv_dt_str,
            receiving_unit="UNIT-NT21-01",
            receiving_company="Công ty Điện tử NT21",
            industrial_zone="KCN Quế Võ",
            actor="staff.a@dev.local",
        )
        marketing_placement.record_interview_outcome(
            appointment_id=str(iv["appointment_id"]),
            status="passed",
            attended_at=iv_dt_str,
            actor="staff.a@dev.local",
        )
        ja = marketing_placement.schedule_joining_appointment(
            work_item=wi_t1_a_transferred,
            expected_start_date=(today_d - timedelta(days=10)).isoformat(),
            receiving_unit="UNIT-NT21-01",
            receiving_company="Công ty Điện tử NT21",
            industrial_zone="KCN Quế Võ",
            interview_appointment=str(iv["appointment_id"]),
            actor="staff.a@dev.local",
        )
        plc = marketing_placement.confirm_actual_placement(
            work_item=wi_t1_a_transferred,
            actual_start_date=(today_d - timedelta(days=10)).isoformat(),
            joining_appointment=str(ja["joining_appointment_id"]),
            receiving_unit="UNIT-NT21-01",
            receiving_company="Công ty Điện tử NT21",
            industrial_zone="KCN Quế Võ",
            actor="staff.a@dev.local",
        )
        plc_id = str(plc["placement_id"])

        wd_conf = marketing_placement.record_workday_confirmation(
            placement=plc_id,
            check_date=today_d.isoformat(),
            confirmed_days=8,
            employment_status="working",
            source_type="factory_attendance_list",
            basis_note="Bảng chấm công nhà máy xác nhận đủ 8 ngày đi làm thực tế",
            actor="staff.a@dev.local",
        )
        milestone_id = str(
            wd_conf.get("milestone_event_id")
            or wd_conf.get("milestone_event")
            or frappe.db.get_value("CSKH Placement", plc_id, "effective_milestone")
            or ""
        ).strip()
        if not milestone_id or not frappe.db.exists("CSKH Milestone Event", milestone_id):
            raise RuntimeError(f"Expected >=8d CSKH Milestone Event to be created: {wd_conf}")

        # Mark historical post-join d1/d3/d7 check-in tasks Done so P2 single-open-callback invariant holds
        frappe.set_user("Administrator")
        prev_f = getattr(frappe.flags, "cskh_in_followup_service", False)
        frappe.flags.cskh_in_followup_service = True
        try:
            open_rem_tasks = frappe.db.get_all(
                "CRM Task",
                filters={
                    "cskh_work_item": wi_t1_a_transferred,
                    "status": ["in", ["Backlog", "Todo", "In Progress"]],
                },
                pluck="name",
            )
            for tname in open_rem_tasks:
                frappe.db.set_value(
                    "CRM Task",
                    tname,
                    {"status": "Done", "cskh_completion_reason": "Đã hoàn tất hỏi thăm d1/d3/d7"},
                    update_modified=False,
                )
            marketing_placement._sync_work_item_next_due_in_tx(wi_t1_a_transferred)
        finally:
            frappe.flags.cskh_in_followup_service = prev_f

        # 5. Transfer wi_t1_a_transferred from staff.a -> staff.b (post-transfer PII redaction test)
        frappe.set_user("team1.leader@dev.local")
        marketing_placement.transfer_care_cycle(
            work_item=wi_t1_a_transferred,
            to_user="staff.b@dev.local",
            reason="Bàn giao theo dõi sau mốc sang Staff B",
            actor="team1.leader@dev.local",
        )

        # 6. Exports (1 PII drilldown export + 1 BOD 0-PII overview export) + 1 public File
        exp_pii = marketing_reporting.export_marketing_excel(
            export_target="drilldown",
            metric_key="active_cycles_now",
            actor="team1.leader@dev.local",
        )
        frappe.set_user("bod.viewer@dev.local")
        exp_bod = marketing_reporting.export_marketing_excel(
            export_target="overview_per_cskh",
            actor="bod.viewer@dev.local",
        )
        frappe.set_user("Administrator")
        if not frappe.db.exists("File", {"file_name": "nt21-public-handbook.txt", "is_private": 0}):
            frappe.get_doc(
                {
                    "doctype": "File",
                    "file_name": "nt21-public-handbook.txt",
                    "is_private": 0,
                    "content": b"Tai lieu huong dan cong khai NT21 (khong chua PII).\n",
                }
            ).insert(ignore_permissions=True)

        p2_rec = reconcile_p2_invariants()
        frappe.db.commit()
        if not p2_rec.get("ok"):
            raise RuntimeError(f"Source site failed reconcile_p2_invariants before backup: {p2_rec}")

        fixtures = {
            "wi_t1_a_transferred": wi_t1_a_transferred,
            "wi_t1_a_active": wi_t1_a_active,
            "wi_t2_c": wi_t2_c,
            "placement_id": plc_id,
            "milestone_id": milestone_id,
            "export_job_pii": str(exp_pii["job_id"]),
            "export_job_bod": str(exp_bod["job_id"]),
        }
    finally:
        _frappe_destroy()

    manifest = {
        "prepared_at_utc": datetime.now(timezone.utc).isoformat(),
        "src_site": src_site,
        "fixtures": fixtures,
        "src_counts": _snap_counts(bench_dir, src_site),
        "src_files": _snap_site_files(bench_dir, src_site),
    }
    manifest_out.parent.mkdir(parents=True, exist_ok=True)
    manifest_out.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"[NT21][prepare-source] Source site prepared -> {manifest_out}")
    return 0


# ---------------------------------------------------------------------------
# Mode: verify (runs AFTER `bench restore` + `bench migrate` × 2)
# ---------------------------------------------------------------------------

def _verify_files(
    bench_dir: str,
    src_site: str,
    dst_site: str,
    src_files_snap: dict[str, dict[str, str]],
) -> dict[str, Any]:
    dst_files_snap = _snap_site_files(bench_dir, dst_site)
    details: dict[str, Any] = {}
    all_ok = True

    for folder in ("public/files", "private/files"):
        src_map = src_files_snap.get(folder) or {}
        dst_map = dst_files_snap.get(folder) or {}
        missing = sorted(set(src_map) - set(dst_map))
        corrupted = sorted(
            rel for rel, sha in src_map.items() if rel in dst_map and dst_map[rel] != sha
        )
        folder_ok = len(src_map) >= 1 and not missing and not corrupted
        if not folder_ok:
            all_ok = False
        details[folder.replace("/", "_")] = {
            "status": "PASS" if folder_ok else "FAIL",
            "src_file_count": len(src_map),
            "dst_file_count": len(dst_map),
            "missing_in_dst": missing,
            "sha256_mismatches": corrupted,
        }

    details["overall_status"] = "PASS" if all_ok else "FAIL"
    return details


def _verify_mandatory_seed_rbac(
    bench_dir: str,
    dst_site: str,
    fixtures: dict[str, str],
) -> dict[str, dict[str, Any]]:
    import frappe  # noqa: PLC0415
    from crm_cskh.api import marketing_crm  # noqa: PLC0415
    from crm_cskh.services import marketing_placement, marketing_reporting, read_model  # noqa: PLC0415
    from crm_cskh.services.errors import Forbidden  # noqa: PLC0415

    _frappe_init(bench_dir, dst_site)
    checks: dict[str, dict[str, Any]] = {}

    wi_t1_transferred = fixtures["wi_t1_a_transferred"]
    wi_t1_active = fixtures["wi_t1_a_active"]
    wi_t2_c = fixtures["wi_t2_c"]
    job_pii_id = fixtures["export_job_pii"]
    job_bod_id = fixtures["export_job_bod"]

    try:
        # 1. Seed accounts & non-System-Manager guard
        frappe.set_user("Administrator")
        expected_users = (
            "crm.admin@dev.local",
            "bod.viewer@dev.local",
            "team1.leader@dev.local",
            "team2.leader@dev.local",
            "staff.a@dev.local",
            "staff.b@dev.local",
            "staff.c@dev.local",
        )
        missing_users = [u for u in expected_users if not frappe.db.exists("User", u)]
        admin_roles = set(frappe.get_roles("crm.admin@dev.local"))
        bod_roles = set(frappe.get_roles("bod.viewer@dev.local"))
        roles_ok = (
            not missing_users
            and "CSKH CRM Admin" in admin_roles
            and "System Manager" not in admin_roles
            and "CSKH BOD Viewer" in bod_roles
            and "System Manager" not in bod_roles
        )
        checks["seed_accounts_present_and_roles_intact"] = {
            "status": "PASS" if roles_ok else "FAIL",
            "missing_users": missing_users,
            "crm_admin_has_no_sysmgr": "System Manager" not in admin_roles,
            "bod_viewer_has_no_sysmgr": "System Manager" not in bod_roles,
        }

        # 2. Pure CSKH CRM Admin (`crm.admin@dev.local`)
        frappe.set_user("crm.admin@dev.local")
        cat_admin = marketing_crm.get_status_catalog()
        # `frappe.get_list` enforces `permission_query_conditions` (unlike `get_all`!)
        admin_wis = set(frappe.get_list("CSKH Work Item", pluck="name", limit_page_length=100))
        dos_admin = marketing_placement.get_worker_dossier(
            work_item=wi_t2_c, actor="crm.admin@dev.local"
        )
        raw_write_denied = not bool(
            frappe.has_permission("CSKH Work Item", ptype="write", user="crm.admin@dev.local")
        )
        admin_ok = (
            cat_admin.get("role_profile") == "system"
            and cat_admin.get("permissions", {}).get("allow_pii") is True
            and wi_t1_active in admin_wis
            and wi_t2_c in admin_wis
            and bool(dos_admin.get("worker"))
            and raw_write_denied
        )
        checks["crm_admin_capabilities_and_read_scope"] = {
            "status": "PASS" if admin_ok else "FAIL",
            "role_profile": cat_admin.get("role_profile"),
            "sees_both_teams": wi_t1_active in admin_wis and wi_t2_c in admin_wis,
            "raw_doctype_write_denied": raw_write_denied,
        }

        # 3. Team 1 Leader (`team1.leader@dev.local`) — cross-team isolation (`L-23`)
        frappe.set_user("team1.leader@dev.local")
        t1_wis = set(frappe.get_list("CSKH Work Item", pluck="name", limit_page_length=100))
        foreign_dossier_blocked = False
        try:
            marketing_placement.get_worker_dossier(
                work_item=wi_t2_c, actor="team1.leader@dev.local"
            )
        except Forbidden:
            foreign_dossier_blocked = True

        dl_pii = marketing_reporting.download_marketing_export(
            job_id=job_pii_id, actor="team1.leader@dev.local"
        )
        xlsx_ok = isinstance(dl_pii.get("content"), bytes) and dl_pii["content"].startswith(
            b"PK\x03\x04"
        )
        leader_ok = (
            wi_t1_active in t1_wis
            and wi_t1_transferred in t1_wis
            and wi_t2_c not in t1_wis
            and foreign_dossier_blocked
            and xlsx_ok
        )
        checks["team1_leader_team_isolation_l23"] = {
            "status": "PASS" if leader_ok else "FAIL",
            "sees_team1": wi_t1_active in t1_wis and wi_t1_transferred in t1_wis,
            "excludes_team2": wi_t2_c not in t1_wis,
            "foreign_dossier_forbidden": foreign_dossier_blocked,
            "restored_xlsx_download_ok": xlsx_ok,
        }

        # 4. Staff A (`staff.a@dev.local`) — row scope + post-transfer PII redaction
        frappe.set_user("staff.a@dev.local")
        sa_wis = set(frappe.get_list("CSKH Work Item", pluck="name", limit_page_length=100))
        transferred_dossier_blocked = False
        try:
            marketing_placement.get_worker_dossier(
                work_item=wi_t1_transferred, actor="staff.a@dev.local"
            )
        except Forbidden:
            transferred_dossier_blocked = True

        from frappe.utils import getdate, now_datetime  # noqa: PLC0415

        today_ref = getdate(now_datetime())
        today_s = today_ref.isoformat()
        from_s = (today_ref - timedelta(days=30)).isoformat()
        dd_sa = marketing_reporting.get_marketing_drilldown(
            metric_key="contact_logs_in_period",
            date_from=from_s,
            date_to=today_s,
            actor="staff.a@dev.local",
        )
        transferred_rows = [
            r for r in (dd_sa.get("items") or []) if r.get("work_item") == wi_t1_transferred
        ]
        redacted_after_transfer = bool(transferred_rows) and all(
            r.get("worker_name") == "[Đã ẩn PII sau bàn giao]"
            and r.get("primary_phone") == "[Đã ẩn PII]"
            for r in transferred_rows
        )
        sa_ok = (
            wi_t1_active in sa_wis
            and wi_t1_transferred not in sa_wis
            and wi_t2_c not in sa_wis
            and transferred_dossier_blocked
            and redacted_after_transfer
        )
        checks["staff_a_row_scope_and_post_transfer_redaction"] = {
            "status": "PASS" if sa_ok else "FAIL",
            "sees_own_active": wi_t1_active in sa_wis,
            "excludes_transferred_and_foreign": (
                wi_t1_transferred not in sa_wis and wi_t2_c not in sa_wis
            ),
            "transferred_dossier_forbidden": transferred_dossier_blocked,
            "historical_drilldown_pii_redacted": redacted_after_transfer,
        }

        # 5. Staff B (`staff.b@dev.local`) — new owner after transfer can access dossier
        frappe.set_user("staff.b@dev.local")
        dos_sb = marketing_placement.get_worker_dossier(
            work_item=wi_t1_transferred, actor="staff.b@dev.local"
        )
        sb_ok = bool(dos_sb.get("worker")) and len(dos_sb.get("placements") or []) == 1
        checks["staff_b_current_owner_access"] = {
            "status": "PASS" if sb_ok else "FAIL",
            "can_read_transferred_dossier": bool(dos_sb.get("worker")),
            "placement_preserved": len(dos_sb.get("placements") or []) == 1,
        }

        # 6. BOD Viewer (`bod.viewer@dev.local`) — strict 0-PII across APIs, DocTypes, and exports
        frappe.set_user("bod.viewer@dev.local")
        cat_bod = marketing_crm.get_status_catalog()
        ov_bod = marketing_reporting.get_cskh_overview(
            date_from=from_s, date_to=today_s, actor="bod.viewer@dev.local"
        )
        dd_bod = marketing_reporting.get_marketing_drilldown(
            metric_key="new_placements_in_period",
            date_from=from_s,
            date_to=today_s,
            actor="bod.viewer@dev.local",
        )
        bod_serialized = json.dumps({"ov": ov_bod, "dd": dd_bod}, ensure_ascii=False)
        zero_raw_phones_in_bod = all(
            ph not in bod_serialized
            for ph in ("0904440001", "0904440002", "0904440003", "0904440004")
        )

        queue_blocked = False
        try:
            read_model.list_work_items(actor="bod.viewer@dev.local")
        except Forbidden:
            queue_blocked = True

        dossier_blocked = False
        try:
            marketing_placement.get_worker_dossier(
                work_item=wi_t1_active, actor="bod.viewer@dev.local"
            )
        except Forbidden:
            dossier_blocked = True

        bod_wp_eval = evaluate_bod_worker_phone_access(frappe, Forbidden)
        bod_no_wi_export = not bool(
            frappe.has_permission("CSKH Work Item", ptype="export", user="bod.viewer@dev.local")
        )

        pii_export_dl_blocked = False
        try:
            marketing_reporting.download_marketing_export(
                job_id=job_pii_id, actor="bod.viewer@dev.local"
            )
        except Forbidden:
            pii_export_dl_blocked = True

        dl_bod = marketing_reporting.download_marketing_export(
            job_id=job_bod_id, actor="bod.viewer@dev.local"
        )
        bod_own_0pii_dl_ok = isinstance(dl_bod.get("content"), bytes) and dl_bod[
            "content"
        ].startswith(b"PK\x03\x04")

        bod_ok = (
            cat_bod.get("role_profile") == "bod"
            and cat_bod.get("permissions", {}).get("allow_pii") is False
            and zero_raw_phones_in_bod
            and queue_blocked
            and dossier_blocked
            and bod_wp_eval["denied_correctly"] is True
            and bod_wp_eval["rows_returned"] == 0
            and bod_no_wi_export
            and pii_export_dl_blocked
            and bod_own_0pii_dl_ok
        )
        checks["bod_viewer_zero_pii_and_export_block"] = {
            "status": "PASS" if bod_ok else "FAIL",
            "role_profile": cat_bod.get("role_profile"),
            "zero_raw_phones_in_reports": zero_raw_phones_in_bod,
            "care_queue_forbidden": queue_blocked,
            "worker_dossier_forbidden": dossier_blocked,
            "worker_phone_access_check": bod_wp_eval,
            "work_item_export_perm_false": bod_no_wi_export,
            "pii_export_download_forbidden": pii_export_dl_blocked,
            "own_0pii_export_download_ok": bod_own_0pii_dl_ok,
        }
    finally:
        _frappe_destroy()

    return checks


def run_verify(
    bench_dir: str,
    src_site: str,
    dst_site: str,
    manifest_in: Path,
    out_path: Path,
) -> int:
    _add_frappe_to_path(bench_dir)
    import frappe  # noqa: PLC0415
    from crm_cskh.services.read_model import reconcile_p2_invariants  # noqa: PLC0415

    report: dict[str, Any] = {
        "job": "NT21",
        "probe": "backup_restore_migrate_data_files_and_seed_rbac",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "src_site": src_site,
        "dst_site": dst_site,
        "app_commit_sha": os.environ.get("PINNED_APP_SHA", "unknown"),
        "skip_equals_fail": True,
        "mandatory_rbac_keys": list(MANDATORY_RBAC_KEYS),
    }

    try:
        manifest = json.loads(manifest_in.read_text(encoding="utf-8"))
        fixtures = manifest["fixtures"]
        src_counts = manifest["src_counts"]
        dst_counts = _snap_counts(bench_dir, dst_site)

        mismatched = [
            {"doctype": dt, "src": src_counts.get(dt, -1), "dst": dst_counts.get(dt, -2)}
            for dt in DOCTYPES
            if src_counts.get(dt, -1) < 0 or src_counts.get(dt) != dst_counts.get(dt)
        ]
        counts_match = len(mismatched) == 0
        min_shortfalls = {
            dt: {"actual": dst_counts.get(dt, -1), "min_expected": min_v}
            for dt, min_v in MIN_COUNTS_DST.items()
            if dst_counts.get(dt, -1) < min_v
        }
        min_ok = len(min_shortfalls) == 0

        # P2+v6 relational invariants on restored site
        _frappe_init(bench_dir, dst_site)
        frappe.set_user("Administrator")
        try:
            p2_rec = reconcile_p2_invariants()
            plc_row = frappe.db.get_value(
                "CSKH Placement",
                fixtures["placement_id"],
                ["owner_at_placement", "latest_confirmed_days", "has_effective_milestone"],
                as_dict=True,
            )
            ms_exists = bool(frappe.db.exists("CSKH Milestone Event", fixtures["milestone_id"]))
        finally:
            _frappe_destroy()

        invariants_ok = (
            bool(p2_rec.get("ok"))
            and bool(plc_row)
            and plc_row.get("owner_at_placement") == "staff.a@dev.local"
            and int(plc_row.get("latest_confirmed_days") or 0) == 8
            and int(plc_row.get("has_effective_milestone") or 0) == 1
            and ms_exists
        )

        # File parity (`public/files` + `private/files`)
        file_integrity = _verify_files(bench_dir, src_site, dst_site, manifest["src_files"])
        files_ok = file_integrity.get("overall_status") == "PASS"

        # Mandatory seed-account RBAC (`SKIP` == `FAIL`)
        rbac_checks = _verify_mandatory_seed_rbac(bench_dir, dst_site, fixtures)
        rbac_ok, rbac_failures = evaluate_mandatory_rbac_gate(rbac_checks)

        report["src_counts"] = src_counts
        report["dst_counts"] = dst_counts
        report["counts_match"] = counts_match
        report["mismatched_doctypes"] = mismatched
        report["min_count_ok"] = min_ok
        report["min_count_shortfalls"] = min_shortfalls
        report["invariants_ok"] = invariants_ok
        report["p2_reconcile"] = p2_rec
        report["restored_placement_check"] = plc_row
        report["restored_milestone_exists"] = ms_exists
        report["file_integrity"] = file_integrity
        report["rbac_checks"] = rbac_checks
        report["rbac_ok"] = rbac_ok
        report["rbac_failures"] = rbac_failures

        gate_failures: list[str] = []
        if not counts_match:
            gate_failures.append(f"DocType count mismatch: {mismatched}")
        if not min_ok:
            gate_failures.append(f"Minimum count shortfalls on restored site: {min_shortfalls}")
        if not invariants_ok:
            gate_failures.append(f"Relational/milestone invariants failed: p2={p2_rec} plc={plc_row}")
        if not files_ok:
            gate_failures.append(f"File integrity mismatch: {file_integrity}")
        if not rbac_ok:
            gate_failures.append(f"Mandatory RBAC failed (SKIP=FAIL): {rbac_failures}")

        report["gate_failures"] = gate_failures
        report["status"] = "PASS" if not gate_failures else "FAIL"
    except Exception as exc:  # noqa: BLE001
        report["status"] = "ERROR"
        report["error"] = type(exc).__name__
        report["message"] = str(exc)
        _frappe_destroy()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )
    print(f"[NT21][verify] Evidence -> {out_path} (status={report.get('status')})")
    return 0 if report.get("status") == "PASS" else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="NT21 backup-restore-migrate verifier")
    parser.add_argument("--self-test", action="store_true", help="Run offline SKIP=FAIL unit test")
    parser.add_argument("--mode", choices=["prepare-source", "verify"], default="verify")
    parser.add_argument("--src-site", default="")
    parser.add_argument("--dst-site", default="")
    parser.add_argument("--bench-dir", default="/workspace/frappe-bench")
    parser.add_argument("--manifest", default="/tmp/nt21-evidence/nt21-src-manifest.json")
    parser.add_argument("--out", default="/tmp/nt21-evidence/nt21-verify-result.json")
    args = parser.parse_args()

    if args.self_test:
        sys.exit(_run_self_test())

    bench_dir = str(Path(args.bench_dir).resolve())
    manifest_path = Path(args.manifest).resolve()
    out_path = Path(args.out).resolve()

    if args.mode == "prepare-source":
        if not args.src_site:
            raise SystemExit("--src-site is required for --mode prepare-source")
        sys.exit(run_prepare_source(bench_dir, args.src_site, manifest_path))

    if not args.src_site or not args.dst_site:
        raise SystemExit("--src-site and --dst-site are required for --mode verify")
    sys.exit(
        run_verify(
            bench_dir,
            args.src_site,
            args.dst_site,
            manifest_path,
            out_path,
        )
    )


if __name__ == "__main__":
    main()
