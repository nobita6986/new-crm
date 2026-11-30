#!/usr/bin/env python3
# deploy/dev/nt06_concurrent_import.py
#
# NT06 — Concurrent duplicate-import race recovery probe.
#
# Simulates two workers calling `confirm_marketing_import` on the SAME
# batch_id concurrently.  Verifies:
#   1. Total imported rows matches the batch (no duplication).
#   2. Both callers receive an idempotent / success result (no unhandled crash).
#   3. CSKH Work Item count in DB equals expected unique rows.
#
# Runs INSIDE the bench container against a live Frappe site.
# Output: JSON evidence file at --out path.
#
# Usage (from workflow):
#   /workspace/frappe-bench/env/bin/python /src/deploy/dev/nt06_concurrent_import.py \
#       --site nt06-ci.localhost \
#       --bench-dir /workspace/frappe-bench \
#       --out /tmp/nt06-evidence/nt06-race-result.json
"""NT06 concurrent import race recovery probe."""

import argparse
import json
import multiprocessing
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


def _worker_confirm(args_tuple):
    """Worker function: runs in a separate process to call confirm_marketing_import."""
    bench_dir, site, batch_id, worker_index, result_queue = args_tuple
    # Add frappe to path
    env_site_packages = Path(bench_dir) / "env" / "lib"
    for p in env_site_packages.iterdir():
        if p.name.startswith("python"):
            sys.path.insert(0, str(p / "site-packages"))
            break
    sys.path.insert(0, str(Path(bench_dir) / "apps" / "frappe"))
    sys.path.insert(0, str(Path(bench_dir) / "apps" / "crm"))
    sys.path.insert(0, str(Path(bench_dir) / "apps" / "crm_cskh"))

    try:
        import frappe  # noqa: PLC0415

        frappe.init(site=site, sites_path=str(Path(bench_dir) / "sites"))
        frappe.connect()
        frappe.set_user("Administrator")

        from crm_cskh.worker_care.marketing_import import (  # noqa: PLC0415
            confirm_marketing_import,
        )

        result = confirm_marketing_import(batch_id=batch_id)
        return {
            "worker": worker_index,
            "status": "ok",
            "result": result if isinstance(result, dict) else {"raw": str(result)},
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "worker": worker_index,
            "status": "error",
            "error": type(exc).__name__,
            "message": str(exc),
        }
    finally:
        try:
            frappe.destroy()
        except Exception:  # noqa: BLE001
            pass


def _prepare_batch(bench_dir: str, site: str) -> dict:
    """Create a minimal marketing import batch with known row count."""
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
        from crm_cskh.worker_care.marketing_import import (  # noqa: PLC0415
            prepare_marketing_import_batch,
        )

        # 5 unique rows that should NOT be duplicated
        rows = [
            {
                "worker_code": f"NT06-TEST-{i:03d}",
                "phone": f"090000{i:04d}",
                "source": "Chăm sóc lại",
                "unit": "NT06-Unit",
            }
            for i in range(1, 6)
        ]
        batch = prepare_marketing_import_batch(rows=rows, source_label="Chăm sóc lại")
        return {
            "batch_id": batch.get("batch_id") or batch.get("name"),
            "expected_rows": len(rows),
        }
    finally:
        frappe.destroy()


def _count_work_items(bench_dir: str, site: str, batch_id: str) -> int:
    """Count CSKH Work Items produced for the batch."""
    import frappe  # noqa: PLC0415

    frappe.init(site=site, sites_path=str(Path(bench_dir) / "sites"))
    frappe.connect()
    frappe.set_user("Administrator")
    try:
        return int(
            frappe.db.count(
                "CSKH Work Item",
                filters={"import_batch_id": batch_id},
            )
        )
    except Exception:  # noqa: BLE001
        return -1
    finally:
        frappe.destroy()


def main() -> None:
    parser = argparse.ArgumentParser(description="NT06 concurrent import race probe")
    parser.add_argument("--site", required=True, help="Frappe site name")
    parser.add_argument("--bench-dir", required=True, help="Frappe bench root")
    parser.add_argument("--out", required=True, help="Output JSON file path")
    args = parser.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "job": "NT06",
        "probe": "concurrent_import_race_recovery",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "site": args.site,
        "bench_dir": args.bench_dir,
        "app_commit_sha": os.environ.get("PINNED_APP_SHA", "unknown"),
    }

    try:
        # 1. Prepare batch on main process
        print("[NT06] Preparing import batch…")
        batch_info = _prepare_batch(args.bench_dir, args.site)
        batch_id = batch_info["batch_id"]
        expected_rows = batch_info["expected_rows"]
        print(f"[NT06] batch_id={batch_id}, expected_rows={expected_rows}")
        report["batch_id"] = batch_id
        report["expected_rows"] = expected_rows

        # 2. Launch two concurrent confirm calls
        print("[NT06] Launching 2 concurrent confirm workers…")
        worker_args = [
            (args.bench_dir, args.site, batch_id, 0, None),
            (args.bench_dir, args.site, batch_id, 1, None),
        ]

        with multiprocessing.Pool(processes=2) as pool:
            results = pool.map(_worker_confirm, worker_args)

        report["worker_results"] = results
        print(f"[NT06] Worker results: {json.dumps(results, indent=2)}")

        # 3. Count actual Work Items
        print("[NT06] Counting CSKH Work Items in DB…")
        time.sleep(1)  # allow any in-flight commits to settle
        actual_count = _count_work_items(args.bench_dir, args.site, batch_id)
        report["actual_work_item_count"] = actual_count

        # 4. Gate: no duplicates; both workers returned ok or idempotent
        no_duplication = actual_count == expected_rows
        no_crash = all(r.get("status") in ("ok", "idempotent") for r in results)
        gate_ok = no_duplication and no_crash

        report["no_duplication"] = no_duplication
        report["no_crash"] = no_crash
        report["status"] = "PASS" if gate_ok else "FAIL"
        report["gate_failures"] = []
        if not no_duplication:
            report["gate_failures"].append(
                f"Duplicate rows: expected {expected_rows}, actual {actual_count}"
            )
        if not no_crash:
            crashed = [r for r in results if r.get("status") not in ("ok", "idempotent")]
            report["gate_failures"].append(f"Worker crash: {crashed}")

    except Exception as exc:  # noqa: BLE001
        report["status"] = "ERROR"
        report["error"] = type(exc).__name__
        report["message"] = str(exc)

    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[NT06] Evidence written to {out_path}")
    print(f"[NT06] Status: {report['status']}")

    sys.exit(0 if report.get("status") == "PASS" else 1)


if __name__ == "__main__":
    main()
