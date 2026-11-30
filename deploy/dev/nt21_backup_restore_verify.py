#!/usr/bin/env python3
# deploy/dev/nt21_backup_restore_verify.py
#
# NT21 — Backup-restore-migrate data integrity and RBAC verification.
#
# DocTypes xác nhận từ crm_cskh/crm_cskh/doctype/ (thực tế, không giả định):
#   CRM Lead, CSKH Campaign, CSKH Work Item, CSKH Outcome Code,
#   CSKH Policy, CSKH Contact Attempt, CSKH Team Membership History,
#   CSKH Working Calendar, CSKH SLA Obligation, CSKH KPI Run,
#   CSKH KPI Snapshot, CSKH Export Job, CSKH Placement,
#   CSKH Import Batch, CSKH Receiving Unit.
#
# Nếu một DocType chưa tồn tại (count=-1), probe ghi nhận nhưng không fail ngay
# — chỉ fail nếu count src != count dst (mismatch).
#
# RBAC: kiểm Admin readable + BOD Viewer không có export perm + reconcile_p2_invariants.
#
# Runs INSIDE bench container. Both sites must exist and be migrated.
# Output: JSON evidence at --out path.
#
# Usage (from workflow):
#   /workspace/frappe-bench/env/bin/python /src/deploy/dev/nt21_backup_restore_verify.py \
#       --src-site nt21-src.localhost \
#       --dst-site nt21-restore.localhost \
#       --bench-dir /workspace/frappe-bench \
#       --out /tmp/nt21-evidence/nt21-verify-result.json
"""NT21 backup-restore data integrity and RBAC verification."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# DocTypes — confirmed from actual doctype/ directory listing
# ---------------------------------------------------------------------------
# Note: "CSKH Marketing DocType v6" does NOT exist as a registered DocType.
# The v6 marketing data lives in: CSKH Campaign, CSKH Work Item, CSKH Placement,
#   CSKH Import Batch, CSKH Import Batch Lead, CSKH Import Row, etc.
# ---------------------------------------------------------------------------

DOCTYPES: tuple[str, ...] = (
    "CRM Lead",
    "CSKH Campaign",
    "CSKH Work Item",
    "CSKH Outcome Code",
    "CSKH Policy",
    "CSKH Contact Attempt",
    "CSKH Team Membership History",
    "CSKH Working Calendar",
    "CSKH SLA Obligation",
    "CSKH KPI Run",
    "CSKH KPI Snapshot",
    "CSKH Export Job",
    "CSKH Placement",
    "CSKH Import Batch",
    "CSKH Receiving Unit",
)

# Minimum expected counts after seed (from seed_demo.py analysis)
MIN_COUNTS_DST: dict[str, int] = {
    "CSKH Working Calendar": 1,  # VN-OFFICE-DEFAULT seeded by bootstrap
}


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


def _snap_counts(bench_dir: str, site: str, doctypes: tuple[str, ...]) -> dict[str, int]:
    """Record count snapshot for each DocType. Returns -1 if table does not exist."""
    import frappe  # noqa: PLC0415

    frappe.init(site=site, sites_path=str(Path(bench_dir) / "sites"))
    frappe.connect()
    frappe.set_user("Administrator")
    try:
        counts: dict[str, int] = {}
        for dt in doctypes:
            try:
                counts[dt] = int(frappe.db.count(dt))
            except Exception:  # noqa: BLE001
                counts[dt] = -1  # table missing or query failed
        return counts
    finally:
        frappe.destroy()


def _check_rbac(bench_dir: str, site: str) -> dict[str, Any]:
    """
    RBAC probe on the restored site:
      1. Admin can read CSKH Work Item.
      2. CSKH BOD Viewer role has no export permission on CSKH Work Item.
      3. reconcile_p2_invariants() passes (if available).
    """
    import frappe  # noqa: PLC0415

    frappe.init(site=site, sites_path=str(Path(bench_dir) / "sites"))
    frappe.connect()
    checks: dict[str, Any] = {}

    try:
        # 1. Admin readable
        frappe.set_user("Administrator")
        witem_count = int(frappe.db.count("CSKH Work Item"))
        checks["admin_work_item_readable"] = {
            "status": "PASS",
            "count": witem_count,
        }

        # 2. BOD Viewer role check
        bod_role = "CSKH BOD Viewer"
        role_exists = bool(frappe.db.exists("Role", bod_role))
        checks["bod_viewer_role_exists"] = {
            "status": "PASS" if role_exists else "SKIP",
            "role": bod_role,
        }

        if role_exists:
            perm_docs = frappe.get_all(
                "DocPerm",
                filters={"parent": "CSKH Work Item", "role": bod_role},
                fields=["read", "write", "export", "if_owner"],
            )
            if perm_docs:
                bod_has_export = any(p.get("export") == 1 for p in perm_docs)
                checks["bod_viewer_no_export_perm"] = {
                    "status": "PASS" if not bod_has_export else "FAIL",
                    "perms_found": len(perm_docs),
                    "has_export": bod_has_export,
                }
            else:
                # No explicit DocPerm row — relies on field-level perm or no access at all
                checks["bod_viewer_no_export_perm"] = {
                    "status": "SKIP",
                    "note": "No explicit DocPerm row for BOD Viewer on CSKH Work Item",
                }

        # 3. P2 reconcile invariants
        try:
            from crm_cskh.services.read_model import reconcile_p2_invariants  # noqa: PLC0415

            frappe.set_user("Administrator")
            rec = reconcile_p2_invariants()
            checks["p2_reconcile"] = {
                "status": "PASS" if rec.get("ok") else "FAIL",
                "result": rec,
            }
        except ImportError:
            checks["p2_reconcile"] = {
                "status": "SKIP",
                "note": "reconcile_p2_invariants not importable",
            }
        except Exception as exc:  # noqa: BLE001
            checks["p2_reconcile"] = {
                "status": "FAIL",
                "error": type(exc).__name__,
                "message": str(exc),
            }

    except Exception as exc:  # noqa: BLE001
        checks["rbac_error"] = {
            "status": "ERROR",
            "error": type(exc).__name__,
            "message": str(exc),
        }
    finally:
        frappe.destroy()

    return checks


def main() -> None:
    parser = argparse.ArgumentParser(description="NT21 backup-restore verification")
    parser.add_argument("--src-site", required=True)
    parser.add_argument("--dst-site", required=True)
    parser.add_argument("--bench-dir", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    _add_frappe_to_path(args.bench_dir)

    report: dict[str, Any] = {
        "job": "NT21",
        "probe": "backup_restore_data_integrity_and_rbac",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "src_site": args.src_site,
        "dst_site": args.dst_site,
        "bench_dir": args.bench_dir,
        "app_commit_sha": os.environ.get("PINNED_APP_SHA", "unknown"),
        "checked_doctypes": list(DOCTYPES),
    }

    try:
        print(f"[NT21] Snapping source site ({args.src_site})…")
        src_counts = _snap_counts(args.bench_dir, args.src_site, DOCTYPES)
        print(f"[NT21] Snapping restored site ({args.dst_site})…")
        dst_counts = _snap_counts(args.bench_dir, args.dst_site, DOCTYPES)

        report["src_counts"] = src_counts
        report["dst_counts"] = dst_counts

        # Match check: src == dst for every doctype where src >= 0
        mismatched = [
            {"doctype": dt, "src": src_counts[dt], "dst": dst_counts[dt]}
            for dt in DOCTYPES
            if src_counts.get(dt, -1) >= 0 and src_counts[dt] != dst_counts.get(dt, -2)
        ]
        counts_match = len(mismatched) == 0
        report["counts_match"] = counts_match
        report["mismatched_doctypes"] = mismatched
        print(f"[NT21] Counts match: {counts_match}, mismatched: {mismatched}")

        # Minimum counts on dst
        min_ok = all(
            dst_counts.get(dt, -1) >= min_v
            for dt, min_v in MIN_COUNTS_DST.items()
        )
        report["min_count_ok"] = min_ok

        # RBAC
        print(f"[NT21] Running RBAC checks on {args.dst_site}…")
        rbac_checks = _check_rbac(args.bench_dir, args.dst_site)
        report["rbac_checks"] = rbac_checks
        rbac_ok = all(
            v.get("status") in ("PASS", "SKIP")
            for v in rbac_checks.values()
            if isinstance(v, dict)
        )
        report["rbac_ok"] = rbac_ok
        print(f"[NT21] RBAC ok: {rbac_ok}")

        # Gate
        gate_ok = counts_match and min_ok and rbac_ok
        report["status"] = "PASS" if gate_ok else "FAIL"
        report["gate_failures"] = []
        if not counts_match:
            report["gate_failures"].append(f"Count mismatch in {len(mismatched)} DocType(s): {mismatched}")
        if not min_ok:
            report["gate_failures"].append(
                f"Minimum count not met: {MIN_COUNTS_DST}"
            )
        if not rbac_ok:
            failed_rbac = [
                k for k, v in rbac_checks.items()
                if isinstance(v, dict) and v.get("status") == "FAIL"
            ]
            report["gate_failures"].append(f"RBAC failures: {failed_rbac}")

    except Exception as exc:  # noqa: BLE001
        report["status"] = "ERROR"
        report["error"] = type(exc).__name__
        report["message"] = str(exc)

    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[NT21] Evidence written to {out_path}")
    print(f"[NT21] Status: {report['status']}")

    sys.exit(0 if report.get("status") == "PASS" else 1)


if __name__ == "__main__":
    main()
