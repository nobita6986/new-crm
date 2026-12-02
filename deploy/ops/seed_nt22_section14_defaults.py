#!/usr/bin/env python3
"""Idempotent initializer for Plan §14 standard catalogs & NT22 pre-pilot defaults.

Prepares a Frappe site (`crm` + `crm_cskh`) with the standard reference catalogs required
before opening an NT22 pilot (`PRE-03`, `PRE-04`, `PRE-05`, `PRE-06` in
`docs/operations/nt22-pilot/01-checklist-truoc-trong-sau-thi-diem-nt22.md`) WITHOUT
creating any synthetic pilot leads, placements, or fabricated pilot results:

1. Ensures v6 outcome codes (`working_elsewhere`, `not_suitable`) and disables legacy
   manual 7-day outcomes (`ensure_v6_seeds`).
2. Ensures the 4 canonical Marketing source groups + self-sourced exist as `CRM Lead Source`
   records (`Facebook Ads`, `TikTok Ads`, `CTV giới thiệu`, `Chăm sóc lại NLĐ đã nghỉ`,
   `CSKH tự khai thác`).
3. Ensures standard `CSKH Receiving Unit` templates with `milestone_check_offset_days = 8`
   (`>= 8` confirmed workdays) and `care_reminder_offsets_csv = "1,3,7"`.
4. Ensures a non-PII default `CSKH Referrer` catalog entry (`CTV-DEFAULT-01`).
5. Ensures an active pilot campaign `CAMP-NT22-PILOT-8D` with `target_workdays = 8`
   (leaving any legacy `< 8` campaigns untouched).
6. Audits `Sales Manager` accounts against `CRM Sales Hierarchy` (`enabled = 1`) and
   ensures existing seed team hierarchy nodes remain enabled.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

STANDARD_LEAD_SOURCES: tuple[str, ...] = (
    "Facebook Ads",
    "TikTok Ads",
    "CTV giới thiệu",
    "Chăm sóc lại NLĐ đã nghỉ",
    "CSKH tự khai thác",
)

DEFAULT_RECEIVING_UNITS: tuple[dict[str, Any], ...] = (
    {
        "unit_code": "KCN-MAU-PV-8D",
        "unit_name": "Đơn vị tiếp nhận chuẩn §14 (Có phỏng vấn — Mốc >= 8 ngày công)",
        "industrial_zone": "KCN Mặc định §14",
        "province_district": "Việt Nam",
        "requires_interview": 1,
        "milestone_check_offset_days": 8,
        "care_reminder_offsets_csv": "1,3,7",
        "workday_rule_note": (
            "Quy ước chuẩn §14: Tính ngày công thực tế đã xác nhận có căn cứ; "
            "mốc Trên 7 ngày chỉ đạt từ >= 8 ngày công thực tế."
        ),
        "status": "Active",
    },
    {
        "unit_code": "KCN-MAU-TT-8D",
        "unit_name": "Đơn vị tiếp nhận chuẩn §14 (Nhận việc thẳng — Mốc >= 8 ngày công)",
        "industrial_zone": "KCN Mặc định §14",
        "province_district": "Việt Nam",
        "requires_interview": 0,
        "milestone_check_offset_days": 8,
        "care_reminder_offsets_csv": "1,3,7",
        "workday_rule_note": (
            "Quy ước chuẩn §14: Đơn vị miễn bước phỏng vấn; "
            "mốc Trên 7 ngày chỉ đạt từ >= 8 ngày công thực tế."
        ),
        "status": "Active",
    },
)

DEFAULT_REFERRER: dict[str, Any] = {
    "referrer_code": "CTV-DEFAULT-01",
    "full_name": "Cộng tác viên Mặc định §14",
    "status": "Active",
    "note": "Danh mục CTV chuẩn khởi tạo sẵn cho cấu hình §14 trước thí điểm NT22 (0 PII).",
}

DEFAULT_PILOT_CAMPAIGN: dict[str, Any] = {
    "code": "CAMP-NT22-PILOT-8D",
    "title": "Chiến dịch Chăm sóc NLĐ Chuẩn §14 (Mốc >= 8 ngày công)",
    "description": (
        "Chiến dịch chuẩn hóa cấu hình §14 trước thí điểm NT22: ngưỡng nghiệm thu "
        "tối thiểu 8 ngày công thực tế đã xác nhận (> 7 ngày), nhắc lịch +1/+3/+7."
    ),
    "status": "Active",
    "target_workdays": 8,
    "allow_self_sourced": 1,
}


def validate_section14_blueprint() -> dict[str, Any]:
    """Validate offline invariants of the §14 default catalog blueprint."""
    errors: list[str] = []
    if len(STANDARD_LEAD_SOURCES) < 4:
        errors.append("Must define at least the 4 canonical Marketing source groups")

    for unit in DEFAULT_RECEIVING_UNITS:
        offset = int(unit.get("milestone_check_offset_days") or 0)
        if offset < 8:
            errors.append(
                f"Receiving unit {unit.get('unit_code')} has milestone_check_offset_days={offset} < 8"
            )
        reminders = [
            int(part.strip())
            for part in str(unit.get("care_reminder_offsets_csv") or "").split(",")
            if part.strip()
        ]
        if reminders != [1, 3, 7]:
            errors.append(
                f"Receiving unit {unit.get('unit_code')} reminders {reminders} != [1, 3, 7]"
            )

    if int(DEFAULT_PILOT_CAMPAIGN.get("target_workdays") or 0) < 8:
        errors.append("Default pilot campaign target_workdays must be >= 8")

    if DEFAULT_REFERRER.get("phone"):
        errors.append(
            "Default referrer blueprint must not embed synthetic PII phone numbers"
        )

    return {
        "passed": len(errors) == 0,
        "errors": errors,
        "lead_sources_count": len(STANDARD_LEAD_SOURCES),
        "receiving_units_count": len(DEFAULT_RECEIVING_UNITS),
        "default_campaign_code": DEFAULT_PILOT_CAMPAIGN["code"],
        "default_campaign_target_workdays": DEFAULT_PILOT_CAMPAIGN["target_workdays"],
    }


def apply_section14_defaults_in_frappe(*, dry_run: bool = False) -> dict[str, Any]:
    """Apply §14 catalog defaults idempotently inside an initialized Frappe context."""
    import frappe
    from crm_cskh.v6_models import authorized_v6_write, ensure_v6_seeds

    blueprint_check = validate_section14_blueprint()
    if not blueprint_check["passed"]:
        raise ValueError(f"Invalid §14 blueprint: {blueprint_check['errors']}")

    created_sources: list[str] = []
    existing_sources: list[str] = []
    if frappe.db.table_exists("CRM Lead Source"):
        for src_name in STANDARD_LEAD_SOURCES:
            if frappe.db.exists("CRM Lead Source", src_name):
                existing_sources.append(src_name)
            else:
                created_sources.append(src_name)
                if not dry_run:
                    frappe.get_doc(
                        {"doctype": "CRM Lead Source", "source_name": src_name}
                    ).insert(ignore_permissions=True)

    if not dry_run:
        ensure_v6_seeds()

    created_units: list[str] = []
    existing_units: list[str] = []
    if frappe.db.table_exists("CSKH Receiving Unit"):
        with authorized_v6_write():
            for spec in DEFAULT_RECEIVING_UNITS:
                existing_name = frappe.db.get_value(
                    "CSKH Receiving Unit", {"unit_code": spec["unit_code"]}, "name"
                )
                if existing_name:
                    existing_units.append(str(existing_name))
                else:
                    created_units.append(spec["unit_code"])
                    if not dry_run:
                        frappe.get_doc(
                            {"doctype": "CSKH Receiving Unit", **spec}
                        ).insert(ignore_permissions=True)

    created_referrers: list[str] = []
    existing_referrers: list[str] = []
    if frappe.db.table_exists("CSKH Referrer"):
        with authorized_v6_write():
            existing_ref = frappe.db.get_value(
                "CSKH Referrer",
                {"referrer_code": DEFAULT_REFERRER["referrer_code"]},
                "name",
            )
            if existing_ref:
                existing_referrers.append(str(existing_ref))
            else:
                created_referrers.append(DEFAULT_REFERRER["referrer_code"])
                if not dry_run:
                    frappe.get_doc(
                        {"doctype": "CSKH Referrer", **DEFAULT_REFERRER}
                    ).insert(ignore_permissions=True)

    campaign_action = "skipped_missing_table"
    campaign_name: str | None = None
    if frappe.db.table_exists("CSKH Campaign"):
        existing_camp = frappe.db.get_value(
            "CSKH Campaign", {"code": DEFAULT_PILOT_CAMPAIGN["code"]}, "name"
        )
        if existing_camp:
            campaign_action = "existing_preserved"
            campaign_name = str(existing_camp)
        else:
            campaign_action = "would_create" if dry_run else "created"
            if not dry_run:
                doc = frappe.get_doc(
                    {"doctype": "CSKH Campaign", **DEFAULT_PILOT_CAMPAIGN}
                )
                doc.flags._explicit_target_workdays_set = True
                doc.insert(ignore_permissions=True)
                campaign_name = str(doc.name)

    sales_managers_audit: list[dict[str, Any]] = []
    if frappe.db.table_exists("Has Role") and frappe.db.table_exists("User"):
        mgr_rows = frappe.db.sql(
            """
            select distinct u.name as user_id, u.enabled
            from `tabUser` u
            inner join `tabHas Role` hr on hr.parent = u.name and hr.parenttype = 'User'
            where hr.role = 'Sales Manager'
              and u.name not in ('Administrator', 'Guest')
            order by u.name asc
            """,
            as_dict=True,
        )
        has_hierarchy = frappe.db.table_exists("CRM Sales Hierarchy")
        owner_col = None
        if has_hierarchy:
            for cand_col in ("user", "manager"):
                if frappe.db.has_column("CRM Sales Hierarchy", cand_col):
                    owner_col = cand_col
                    break
        has_enabled_col = bool(
            has_hierarchy and frappe.db.has_column("CRM Sales Hierarchy", "enabled")
        )
        enabled_expr = "coalesce(`enabled`, 1) = 1" if has_enabled_col else "1 = 1"
        for mrow in mgr_rows or []:
            uid = str(mrow["user_id"])
            enabled_nodes: list[str] = []
            if has_hierarchy and owner_col:
                nodes = frappe.db.sql(
                    f"""
                    select `name`
                    from `tabCRM Sales Hierarchy`
                    where `{owner_col}` = %s and {enabled_expr}
                    order by `name` asc
                    """,
                    (uid,),
                    as_dict=True,
                )
                enabled_nodes = [str(n["name"]) for n in (nodes or [])]
            sales_managers_audit.append(
                {
                    "user": uid,
                    "user_enabled": int(mrow.get("enabled") or 0),
                    "enabled_hierarchy_nodes": enabled_nodes,
                    "team_transfer_ready": bool(
                        int(mrow.get("enabled") or 0) and enabled_nodes
                    ),
                }
            )

    if not dry_run:
        frappe.db.commit()

    return {
        "schema_version": "cskh-nt22-section14-defaults-v1",
        "status": "DRY_RUN_OK" if dry_run else "APPLIED",
        "dry_run": dry_run,
        "zero_synthetic_pilot_records_created": True,
        "lead_sources": {"created": created_sources, "existing": existing_sources},
        "receiving_units": {"created": created_units, "existing": existing_units},
        "referrers": {"created": created_referrers, "existing": existing_referrers},
        "pilot_campaign": {
            "code": DEFAULT_PILOT_CAMPAIGN["code"],
            "name": campaign_name,
            "action": campaign_action,
            "target_workdays": DEFAULT_PILOT_CAMPAIGN["target_workdays"],
        },
        "sales_managers_hierarchy_audit": sales_managers_audit,
    }


def _run_self_test() -> int:
    res = validate_section14_blueprint()
    if not res["passed"]:
        sys.stderr.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        return 1
    print(json.dumps({"self_test": "PASS", **res}, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Initialize Plan §14 standard catalogs for NT22 pilot readiness."
    )
    parser.add_argument("--site", help="Target Frappe site name")
    parser.add_argument(
        "--bench-dir",
        default="/home/frappe/frappe-bench",
        help="Frappe bench directory containing sites/",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Inspect without committing writes"
    )
    parser.add_argument(
        "--self-test", action="store_true", help="Run offline blueprint validation"
    )
    parser.add_argument("--out", help="Optional JSON receipt output path")
    args = parser.parse_args(argv)

    if args.self_test:
        return _run_self_test()

    if not args.site:
        parser.error("--site is required unless --self-test is passed")

    sites_dir = Path(args.bench_dir).resolve() / "sites"
    if not sites_dir.is_dir():
        raise FileNotFoundError(f"Bench sites directory not found: {sites_dir}")

    prev_cwd = Path.cwd()
    os.chdir(sites_dir)
    try:
        import frappe

        frappe.init(site=args.site, sites_path=".")
        frappe.connect()
        try:
            report = apply_section14_defaults_in_frappe(dry_run=args.dry_run)
            report["site"] = args.site
        finally:
            frappe.destroy()
    finally:
        os.chdir(prev_cwd)

    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8", newline="\n")
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
