#!/usr/bin/env python3
"""Unit tests for `manage_isolated_staging_dr` G18 preflight sizing & SLO v1 reconcile guards."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

OPS_DIR = Path(__file__).resolve().parent
REPO_ROOT = OPS_DIR.parents[1]
RELEASE_DIR = REPO_ROOT / "deploy" / "release"
for p in (str(OPS_DIR), str(RELEASE_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import g18_resource_profiles as g18_prof  # noqa: E402
import manage_isolated_staging_dr as misd  # noqa: E402

CANDIDATE_B0089DD3_COMMIT = "cca2d911d3e4903c84052870c46dacbc333daa51"
CANDIDATE_B0089DD3_DIGEST = (
    "ghcr.io/nobita6986/crm-cskh@sha256:"
    "b0089dd37ebebfdb142335298304c653e80e9be43d53c0ce4fc9c6318818684e"
)
CONFIG_B_SHA256 = "7cbc282ff2c380b145a21c494dbf06c9249d08bd6ec75234f8f4dbc332ccc906"
CANONICAL_4X4_SHA256 = "683bc830dc7542c381fe2fb9016389a1d919c2b518f211cfe3ff5de5ff8324fe"
LEGACY_2X4_SHA256 = "31cf8567ff3b58168670a4f265b2194baf13203d6af27065ffc4ff1cd9eace2e"
SLO_SPEC_PATH = RELEASE_DIR / "p4-s1-slo-spec.json"
LEGACY_V14_THRESHOLDS_PATH = OPS_DIR / "g18_slo_thresholds_v1_4.json"


def _set_dotted(doc: dict, dotted_path: str, val: object) -> None:
    cur = doc
    parts = dotted_path.split(".")
    for seg in parts[:-1]:
        cur = cur.setdefault(seg, {})
    cur[parts[-1]] = val


def _make_passing_s1_slo_v1_report(
    *,
    profile: str = "staging_vps_capped",
    digest: str = CANDIDATE_B0089DD3_DIGEST,
    config_spec_sha256: str | None = None,
    runtime_snapshot: dict | None = None,
) -> dict:
    spec = json.loads(SLO_SPEC_PATH.read_text(encoding="utf-8"))
    prof_spec = g18_prof.get_g18_resource_profile_spec(profile)
    eff_cfg_sha = (
        prof_spec["config_spec_sha256"]
        if config_spec_sha256 is None
        else config_spec_sha256
    )
    eff_snap = (
        {
            "schema_version": "cskh-p4-pre-acceptance-runtime-snapshot-v1",
            "captured_at_utc": "2026-12-05T02:00:00Z",
            "profile_key": profile,
            "profile_id": profile,
            "config_spec_sha256": prof_spec["config_spec_sha256"],
            "verify_9_service_config_spec_sha256": prof_spec[
                "verify_9_service_config_spec_sha256"
            ],
            "verification_verdict": {
                "verified": True,
                "profile_key": profile,
                "profile_id": profile,
                "config_spec_sha256": prof_spec["config_spec_sha256"],
                "verify_9_service_config_spec_sha256": prof_spec[
                    "verify_9_service_config_spec_sha256"
                ],
            },
        }
        if runtime_snapshot is None
        else runtime_snapshot
    )

    report: dict = {
        "schema_version": "cskh-p4-isolated-benchmark-v2",
        "app_image_tested": digest,
        "resource_profile": profile,
        "config_spec_sha256": eff_cfg_sha,
        "pre_acceptance_runtime_config_snapshot": eff_snap,
        "isolation_guard": {
            "verified_isolated": True,
            "owner_vps_touched": False,
            "compose_project": f"cskh-vps-dr-bench-{profile}",
        },
        "published_dataset_and_load": {
            "pii_policy": "ZERO_REAL_PII_SYNTHETIC_ONLY",
        },
        "worklist_ssr_acceptance_and_separation": {
            "execution_mode": (
                "BUILT_INTO_OFFICIAL_COMMIT_AND_IMAGE_DIGEST_NO_IN_CONTAINER_PATCHING"
            ),
        },
        "live_resource_headroom_precheck": {"headroom_ok": True},
        "overall_summary": {
            "requests_total": 1920,
            "error_rate_pct": 0.0,
        },
        "s1_domain_and_database_benchmark": {
            "runner_hardware": {
                "platform": "Linux-6.8.0-generic-x86_64",
                "cpu_count": 6,
            },
            "s1_seeded_counts": dict(misd.S1_EXPECTED_SEEDED_COUNTS),
            "mariadb_explain_plans": {
                pkey: [{"key": idx_name}]
                for pkey, idx_name in misd.S1_EXPECTED_EXPLAIN_KEYS_V2.items()
            },
            "kpi_recompute_s1": {
                "daily_incremental_ms": 1200.0,
                "monthly_full_75k_wi_250k_att_ms": 14000.0,
                "background_queue_long_recompute": {
                    "atomic_publish_verified": True,
                    "concurrent_ui_overview_reads": {"p95_ms": 150.0},
                },
            },
        },
        "s1_http_acceptance_and_mixed_waves": {
            "distinct_authenticated_sessions_created": 80,
            "concurrent_mixed_session_waves_20_40_80": {
                wname: {"overall_summary": {"requests_total": 200, "error_rate_pct": 0.0}}
                for wname in ("sessions_20", "sessions_40", "sessions_80")
            },
        },
        "p4_9_2_acceptance_matrix": {
            "all_passed": True,
            "items": {
                key: {"passed": True}
                for key in (
                    "staff_my_customers_p95_le_1500ms",
                    "open_lead_and_history_p95_le_2000ms",
                    "record_attempt_and_callback_p95_le_2000ms_zero_dup",
                    "bod_overview_snapshot_p95_le_3000ms",
                    "kpi_drilldown_paginated_p95_le_3000ms",
                    "preview_weighted_distribution_10000_items",
                    "execute_weighted_distribution_10000_items",
                    "import_50000_csv_rows",
                    "recompute_kpi_non_blocking_atomic_publish",
                    "concurrent_20_40_80_mixed_user_sessions",
                    "telesale_worklist_ssr_zero_errors_c12_and_c40",
                )
            },
        },
    }

    for rule in spec["rules"]:
        thr = rule["proposed_thresholds"][profile]
        if rule.get("rule_type", "http_summary") == "http_summary":
            p95_val = round(float(thr["max_p95_ms"]) * 0.65, 2)
            p99_val = round(float(thr["max_p99_ms"]) * 0.65, 2)
            node = {
                "requests_total": 240,
                "ok_count": 240,
                "error_count": 0,
                "error_rate_pct": 0.0,
                "timeout_count": 0,
                "client_error_count": 0,
                "http_4xx_count": 0,
                "http_5xx_count": 0,
                "p50_ms": round(p95_val * 0.5, 2),
                "p95_ms": p95_val,
                "p99_ms": p99_val,
            }
            _set_dotted(report, rule["report_json_path"], node)
        for inv in thr.get("invariants") or []:
            val = inv["expected"]
            if inv["op"] == "le" and isinstance(val, (int, float)):
                val = round(float(val) * 0.5, 2)
            _set_dotted(report, inv["report_json_path"], val)

    def _p95(dotted: str) -> float:
        cur = report
        for seg in dotted.split("."):
            cur = cur[seg]
        return float(cur["p95_ms"])

    matrix_items = report["p4_9_2_acceptance_matrix"]["items"]
    matrix_items["staff_my_customers_p95_le_1500ms"]["measured_http_p95_ms"] = _p95(
        "s1_http_acceptance_and_mixed_waves.staff_my_customers_http"
    )
    matrix_items["open_lead_and_history_p95_le_2000ms"]["measured_http_p95_ms"] = _p95(
        "s1_http_acceptance_and_mixed_waves.lead_detail_and_history_http"
    )
    matrix_items["record_attempt_and_callback_p95_le_2000ms_zero_dup"][
        "measured_http_p95_ms"
    ] = _p95("s1_http_acceptance_and_mixed_waves.record_attempt_and_callback_http")
    matrix_items["bod_overview_snapshot_p95_le_3000ms"]["measured_http_p95_ms"] = _p95(
        "s1_http_acceptance_and_mixed_waves.bod_overview_and_drilldown_http.bod_executive_overview_role_api"
    )
    matrix_items["kpi_drilldown_paginated_p95_le_3000ms"][
        "measured_daily_campaign_http_p95_ms"
    ] = _p95(
        "s1_http_acceptance_and_mixed_waves.bod_overview_and_drilldown_http.kpi_drilldown_daily_campaign_role_api"
    )
    matrix_items["kpi_drilldown_paginated_p95_le_3000ms"][
        "measured_monthly_company_250k_http_p95_ms"
    ] = _p95(
        "s1_http_acceptance_and_mixed_waves.bod_overview_and_drilldown_http.kpi_drilldown_monthly_company_role_api"
    )
    return report


def _make_valid_vps_receipts_and_approvals(
    *,
    profile: str = "staging_vps_capped",
    digest: str = CANDIDATE_B0089DD3_DIGEST,
) -> tuple[dict, dict, dict]:
    cfg_block = misd.build_target_staging_configuration_block(profile)
    spec_sha = misd.LOCKED_P4_S1_SLO_SPEC_SHA256
    preflight = misd.determine_safe_staging_vps_configuration(
        cpu_cores=6,
        mem_available_mib=12288.0,
        loadavg_1m=0.6,
        free_disk_gib=40.0,
        loopback_ports_free=True,
        live_stack_running=True,
    )
    vps_receipts = {
        "summary": {
            "schema_version": "cskh-p4-vps-g03-g05-bundle-v1",
            "status": "PASS",
            "app_image": digest,
            "zero_live_mutation": True,
            "isolated_project_name": "crm-cskh-staging-dr-https",
            "inspected_app_services": list(misd.p403_tool.APP_SERVICES),
            "staging_resource_configuration": cfg_block,
        },
        "readonly_vps_preflight": {
            "schema_version": "cskh-p4-readonly-vps-preflight-v1",
            "status": "PASS",
            "mode": "READ_ONLY_ZERO_MUTATION",
            "checks": {
                "cpu_cores_ge_2": True,
                "available_ram_sufficient": True,
                "free_disk_sufficient": True,
                "planned_loopback_ports_free": True,
                "live_stack_running_untouched": True,
            },
            "host_identity": {
                "hostname": "vps-staging-isolated-01",
                "platform": "Linux-6.8.0-generic-x86_64",
            },
            "safe_staging_allocation": preflight,
        },
        "candidate_pull_inspect_receipt": {
            "schema_version": "cskh-p4-candidate-registry-receipt-v1",
            "status": "PASS",
            "requested_registry_digest": digest,
            "inspected_repo_digests": [digest],
            "inspected_user": "frappe",
            "owner_live_site_touched": False,
            "promoted_to_production": False,
        },
        "runtime_isolation_audit_g03": {
            "schema_version": "cskh-p4-staging-dr-runtime-audit-v1",
            "status": "PASS",
            "app_image": digest,
            "project_name": "crm-cskh-staging-dr-https",
            "owner_live_site_touched": False,
            "staging_resource_configuration": cfg_block,
            "resource_limits": {
                "total_capped_cpus": cfg_block["total_capped_cpus"],
                "total_capped_ram_mib": cfg_block["total_capped_ram_mib"],
            },
            "container_digest_parity": {
                "pass": True,
                "expected_app_image": digest,
                "missing_services": [],
                "mismatches": [],
                "inspected_services": {
                    svc: {
                        "matched": True,
                        "repo_digests": [digest],
                        "container": f"crm-cskh-staging-dr-https-{svc}-1",
                    }
                    for svc in misd.p403_tool.APP_SERVICES
                },
            },
        },
        "https_wss_smoke_g05": {
            "status": "PASS",
            "mode": "dr-https",
            "app_image": digest,
            "checks": {
                "container_digest_parity": {"pass": True},
                "http_to_https_redirect": {"pass": True},
                "tls_certificate": {"expiry_ok": True},
                "login_and_sid_cookie": {"pass": True},
                "vi_ui_and_csrf": {"pass": True},
                "wss_websocket": {"pass": True, "switched_protocols_101": True},
            },
        },
        "live_preservation_before_after": {
            "schema_version": "cskh-p4-live-preservation-before-after-v1",
            "status": "PASS",
            "zero_live_mutation": True,
            "deltas": [],
            "container_count_before": 10,
            "container_count_after": 10,
        },
    }
    t1c_receipt = {
        "confirmed": True,
        "confirmed_by": "T1C Release Auditor",
        "confirmed_at": "2026-12-05T01:00:00Z",
        "candidate_commit_sha": CANDIDATE_B0089DD3_COMMIT,
        "app_image_digest": digest,
        "verification_scope": misd.STAGING_CANDIDATE_SCOPE,
        "g04_status": "PASS",
        "production_candidate_status": "READY",
    }
    owner_approval = {
        "schema_version": "cskh-p4-s1-slo-approval-v1",
        "slo_bundle_id": "cskh-p4-g18-s1-endpoint-slo",
        "slo_version": "1.0.0",
        "slo_spec_path": "deploy/release/p4-s1-slo-spec.json",
        "slo_spec_sha256": spec_sha,
        "approved_image_digest": digest,
        "approved_profile_config_spec_sha256": {
            "staging_vps_capped": CONFIG_B_SHA256,
            "s1_canonical_4x4": CANONICAL_4X4_SHA256,
        },
        "approved_profiles": [profile],
        "approval_status": "OWNER_APPROVED",
        "owner_signoff": {
            "approved_by": "Owner Signer",
            "approved_at_utc": "2026-12-05T01:30:00Z",
            "decision_reference": "OWNER-G18-SIM-01",
        },
    }
    return vps_receipts, t1c_receipt, owner_approval


class TestG18PreflightAndReconcile(unittest.TestCase):
    def test_preflight_uses_only_supported_profiles_preserves_order_and_blocks_low_headroom(
        self,
    ) -> None:
        self.assertEqual(
            set(misd.STAGING_VPS_RESOURCE_PROFILES.keys()),
            {"s1_canonical_4x4", "staging_vps_capped", "staging_dr_smoke_only"},
        )

        # 1. Track calls to get_staging_resource_profile_spec -> only supported keys
        called_pids: list[str] = []
        orig_getter = misd.get_staging_resource_profile_spec

        def _spy_getter(pid: str) -> dict:
            called_pids.append(pid)
            return orig_getter(pid)

        with mock.patch.object(
            misd, "get_staging_resource_profile_spec", side_effect=_spy_getter
        ):
            res_high = misd.determine_safe_staging_vps_configuration(
                cpu_cores=6,
                mem_available_mib=10240.0,
                loadavg_1m=1.2,
                free_disk_gib=30.0,
                loopback_ports_free=True,
                live_stack_running=True,
            )
        self.assertTrue(
            set(called_pids).issubset(set(misd.STAGING_VPS_RESOURCE_PROFILES.keys()))
        )
        self.assertEqual(
            called_pids[:3],
            ["s1_canonical_4x4", "staging_vps_capped", "staging_dr_smoke_only"],
        )
        self.assertEqual(called_pids[3:], ["s1_canonical_4x4"])
        self.assertEqual(
            list(res_high["profile_evaluations"].keys()),
            ["s1_canonical_4x4", "staging_vps_capped", "staging_dr_smoke_only"],
        )
        self.assertEqual(res_high["status"], "SAFE_FOR_G03_G05_AND_G18")
        self.assertEqual(res_high["recommended_g18_profile"], "s1_canonical_4x4")
        self.assertEqual(
            res_high["safe_profiles_allowed"],
            ["s1_canonical_4x4", "staging_vps_capped", "staging_dr_smoke_only"],
        )

        # 2. 4-core host with 4096 MiB free prefers staging_vps_capped (s1_canonical_4x4 disqualified)
        res_4c = misd.determine_safe_staging_vps_configuration(
            cpu_cores=4,
            mem_available_mib=4096.0,
            loadavg_1m=1.0,
            free_disk_gib=15.0,
            loopback_ports_free=True,
            live_stack_running=True,
        )
        self.assertEqual(res_4c["status"], "SAFE_FOR_G03_G05_AND_G18")
        self.assertEqual(res_4c["recommended_g18_profile"], "staging_vps_capped")
        self.assertEqual(res_4c["recommended_config_spec_sha256"], CONFIG_B_SHA256)

        # 3. Smoke-only host (2048 MiB avail < 3072 MiB) blocks G18, allows smoke only
        res_smoke = misd.determine_safe_staging_vps_configuration(
            cpu_cores=4,
            mem_available_mib=2048.0,
            loadavg_1m=0.8,
            free_disk_gib=15.0,
            loopback_ports_free=True,
            live_stack_running=True,
        )
        self.assertEqual(res_smoke["status"], "SAFE_FOR_G03_G05_SMOKE_ONLY_G18_BLOCKED")
        self.assertIsNone(res_smoke["recommended_g18_profile"])
        self.assertEqual(res_smoke["recommended_g03_g05_profile"], "staging_dr_smoke_only")

        # 4. Low headroom / overloaded / unhealthy live blocks allocation cleanly
        for bad_kwargs, exp_reason in (
            (
                {
                    "cpu_cores": 2,
                    "mem_available_mib": 1024.0,
                    "loadavg_1m": 0.4,
                    "free_disk_gib": 15.0,
                    "loopback_ports_free": True,
                    "live_stack_running": True,
                },
                "mem_available_mib=1024.0<1536.0",
            ),
            (
                {
                    "cpu_cores": 6,
                    "mem_available_mib": 12288.0,
                    "loadavg_1m": 6.0,
                    "free_disk_gib": 30.0,
                    "loopback_ports_free": True,
                    "live_stack_running": True,
                },
                "load_per_cpu=1.0>0.85",
            ),
            (
                {
                    "cpu_cores": 6,
                    "mem_available_mib": 12288.0,
                    "loadavg_1m": 0.5,
                    "free_disk_gib": 10.0,
                    "loopback_ports_free": True,
                    "live_stack_running": True,
                },
                "free_disk_gib=10.0<12.0",
            ),
            (
                {
                    "cpu_cores": 6,
                    "mem_available_mib": 12288.0,
                    "loadavg_1m": 0.5,
                    "free_disk_gib": 30.0,
                    "loopback_ports_free": False,
                    "live_stack_running": True,
                },
                "planned_loopback_ports_occupied",
            ),
            (
                {
                    "cpu_cores": 6,
                    "mem_available_mib": 12288.0,
                    "loadavg_1m": 0.5,
                    "free_disk_gib": 30.0,
                    "loopback_ports_free": True,
                    "live_stack_running": False,
                },
                "live_stack_not_running_healthy",
            ),
        ):
            res_low = misd.determine_safe_staging_vps_configuration(**bad_kwargs)
            self.assertEqual(res_low["status"], "UNSAFE_INSUFFICIENT_LIVE_HEADROOM")
            self.assertFalse(res_low["g18_acceptance_safe"])
            self.assertFalse(res_low["g03_g05_smoke_safe"])
            self.assertIsNone(res_low["recommended_g18_profile"])
            self.assertIn(
                exp_reason,
                res_low["profile_evaluations"]["staging_dr_smoke_only"][
                    "disqualification_reasons"
                ],
            )

    def test_readonly_vps_preflight_cli_returns_report_instead_of_value_error(
        self,
    ) -> None:
        live_ok = {"all_running": True, "containers": []}
        du_ok = SimpleNamespace(total=100 * (1024**3), used=50 * (1024**3), free=50 * (1024**3))
        with (
            mock.patch.object(misd.os, "cpu_count", return_value=4),
            mock.patch.object(
                misd,
                "_read_linux_meminfo_mib",
                return_value={
                    "mem_total_mib": 16384.0,
                    "mem_available_mib": 4096.0,
                    "swap_total_mib": 0.0,
                    "swap_free_mib": 0.0,
                },
            ),
            mock.patch.object(
                misd,
                "_read_linux_loadavg",
                return_value={"loadavg_1m": 1.0, "loadavg_5m": 1.0, "loadavg_15m": 1.0},
            ),
            mock.patch.object(misd.shutil, "disk_usage", return_value=du_ok),
            mock.patch.object(misd, "_check_loopback_port_free", return_value=True),
            mock.patch.object(misd, "capture_readonly_live_stack_snapshot", return_value=live_ok),
            tempfile.TemporaryDirectory() as td,
        ):
            out_ok = Path(td) / "preflight-ok.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = misd.main(["readonly-vps-preflight", "--out", str(out_ok)])
            self.assertEqual(rc, 0)
            rep = json.loads(out_ok.read_text(encoding="utf-8"))
            self.assertEqual(rep["status"], "PASS")
            self.assertEqual(
                rep["safe_staging_allocation"]["recommended_g18_profile"],
                "staging_vps_capped",
            )

        # Insufficient headroom returns exit 2 and blocks cleanly without crashing
        with (
            mock.patch.object(misd.os, "cpu_count", return_value=2),
            mock.patch.object(
                misd,
                "_read_linux_meminfo_mib",
                return_value={
                    "mem_total_mib": 4096.0,
                    "mem_available_mib": 512.0,
                    "swap_total_mib": 0.0,
                    "swap_free_mib": 0.0,
                },
            ),
            mock.patch.object(
                misd,
                "_read_linux_loadavg",
                return_value={"loadavg_1m": 0.4, "loadavg_5m": 0.4, "loadavg_15m": 0.4},
            ),
            mock.patch.object(misd.shutil, "disk_usage", return_value=du_ok),
            mock.patch.object(misd, "_check_loopback_port_free", return_value=True),
            mock.patch.object(misd, "capture_readonly_live_stack_snapshot", return_value=live_ok),
        ):
            buf_fail = io.StringIO()
            with redirect_stdout(buf_fail):
                rc_fail = misd.main(["readonly-vps-preflight"])
            self.assertEqual(rc_fail, 2)
            rep_fail = json.loads(buf_fail.getvalue())
            self.assertEqual(rep_fail["status"], "FAIL")
            self.assertEqual(
                rep_fail["safe_staging_allocation"]["status"],
                "UNSAFE_INSUFFICIENT_LIVE_HEADROOM",
            )

    def test_reconcile_slo_v1_accepts_config_b_and_canonical_4x4(self) -> None:
        for profile, expected_hash in (
            ("staging_vps_capped", CONFIG_B_SHA256),
            ("s1_canonical_4x4", CANONICAL_4X4_SHA256),
        ):
            bench_doc = _make_passing_s1_slo_v1_report(profile=profile)
            vps_receipts, t1c_receipt, owner_approval = (
                _make_valid_vps_receipts_and_approvals(profile=profile)
            )
            res = misd.reconcile_g18_benchmark_with_v1_4_slos(
                bench_doc,
                owner_slo_approval=owner_approval,
                vps_receipts=vps_receipts,
                thresholds_path=SLO_SPEC_PATH,
                expected_digest=CANDIDATE_B0089DD3_DIGEST,
                target_configuration_profile=profile,
                t1c_confirmation=t1c_receipt,
                require_t1c_confirmation=True,
            )
            self.assertEqual(res["status"], "PASS", res)
            self.assertTrue(res["configuration_matches"])
            self.assertEqual(res["configuration_validation_errors"], [])
            self.assertEqual(res["expected_config_spec_sha256"], expected_hash)
            self.assertEqual(res["benchmark_config_spec_sha256"], expected_hash)
            self.assertTrue(res["runtime_config_snapshot_verified"])

            # Also verify auto profile resolution (target_configuration_profile=None) passes
            res_auto = misd.reconcile_g18_benchmark_with_v1_4_slos(
                bench_doc,
                owner_slo_approval=owner_approval,
                vps_receipts=vps_receipts,
                thresholds_path=SLO_SPEC_PATH,
                expected_digest=CANDIDATE_B0089DD3_DIGEST,
                target_configuration_profile=None,
                t1c_confirmation=t1c_receipt,
                require_t1c_confirmation=True,
            )
            self.assertEqual(res_auto["status"], "PASS", res_auto)
            self.assertEqual(res_auto["target_configuration_profile"], profile)

    def test_reconcile_slo_v1_rejects_legacy_2x4_hash_missing_hash_and_invalid_snapshots(
        self,
    ) -> None:
        base_bench = _make_passing_s1_slo_v1_report(profile="staging_vps_capped")
        vps_receipts, t1c_receipt, owner_approval = (
            _make_valid_vps_receipts_and_approvals(profile="staging_vps_capped")
        )

        # 1. Old 2x4 hash (31cf8567...)
        bad_legacy_hash = copy.deepcopy(base_bench)
        bad_legacy_hash["config_spec_sha256"] = LEGACY_2X4_SHA256

        # 2. Missing config_spec_sha256
        bad_missing_hash = copy.deepcopy(base_bench)
        del bad_missing_hash["config_spec_sha256"]

        bad_empty_hash = copy.deepcopy(base_bench)
        bad_empty_hash["config_spec_sha256"] = ""

        # 3. Missing snapshot / missing verdict
        bad_missing_snap = copy.deepcopy(base_bench)
        del bad_missing_snap["pre_acceptance_runtime_config_snapshot"]

        bad_empty_snap = copy.deepcopy(base_bench)
        bad_empty_snap["pre_acceptance_runtime_config_snapshot"] = {}

        # 4. Snapshot verdict unverified (False, None, "true", or only all_passed=True)
        bad_unverified_false = copy.deepcopy(base_bench)
        bad_unverified_false["pre_acceptance_runtime_config_snapshot"][
            "verification_verdict"
        ]["verified"] = False

        bad_unverified_str = copy.deepcopy(base_bench)
        bad_unverified_str["pre_acceptance_runtime_config_snapshot"][
            "verification_verdict"
        ]["verified"] = "true"

        bad_only_all_passed = copy.deepcopy(base_bench)
        bad_only_all_passed["pre_acceptance_runtime_config_snapshot"][
            "verification_verdict"
        ] = {"all_passed": True}

        # 5. Inner snapshot hash mismatches Config B (even with verified=True and top-level Config B)
        bad_inner_snap_hash = copy.deepcopy(base_bench)
        bad_inner_snap_hash["pre_acceptance_runtime_config_snapshot"][
            "config_spec_sha256"
        ] = LEGACY_2X4_SHA256

        cases = [
            ("legacy_2x4_hash", bad_legacy_hash, "benchmark_config_spec_sha256_mismatch"),
            ("missing_hash", bad_missing_hash, "missing_config_spec_sha256_in_benchmark_report"),
            ("empty_hash", bad_empty_hash, "missing_config_spec_sha256_in_benchmark_report"),
            (
                "missing_snapshot",
                bad_missing_snap,
                "missing_pre_acceptance_runtime_config_snapshot_in_benchmark_report",
            ),
            (
                "missing_verdict",
                bad_empty_snap,
                "missing_pre_acceptance_runtime_config_snapshot_verification_verdict",
            ),
            (
                "unverified_false",
                bad_unverified_false,
                "pre_acceptance_runtime_config_snapshot_not_verified",
            ),
            (
                "unverified_str",
                bad_unverified_str,
                "pre_acceptance_runtime_config_snapshot_not_verified",
            ),
            (
                "only_all_passed",
                bad_only_all_passed,
                "pre_acceptance_runtime_config_snapshot_not_verified",
            ),
            (
                "inner_snap_2x4_hash",
                bad_inner_snap_hash,
                "pre_acceptance_runtime_config_snapshot_config_spec_sha256_mismatch",
            ),
        ]
        for label, doc, err_prefix in cases:
            with self.subTest(case=label):
                res = misd.reconcile_g18_benchmark_with_v1_4_slos(
                    doc,
                    owner_slo_approval=owner_approval,
                    vps_receipts=vps_receipts,
                    thresholds_path=SLO_SPEC_PATH,
                    expected_digest=CANDIDATE_B0089DD3_DIGEST,
                    target_configuration_profile="staging_vps_capped",
                    t1c_confirmation=t1c_receipt,
                    require_t1c_confirmation=True,
                )
                self.assertEqual(res["status"], "FAIL_CONFIGURATION_MISMATCH", res)
                self.assertFalse(res["configuration_matches"])
                self.assertFalse(
                    res["g18_pass_requirements"][
                        "benchmark_and_slo_bound_to_safe_staging_configuration"
                    ]
                )
                self.assertTrue(
                    any(err_prefix in e for e in res["configuration_validation_errors"]),
                    res["configuration_validation_errors"],
                )
                res_auto_bad = misd.reconcile_g18_benchmark_with_v1_4_slos(
                    doc,
                    owner_slo_approval=owner_approval,
                    vps_receipts=vps_receipts,
                    thresholds_path=SLO_SPEC_PATH,
                    expected_digest=CANDIDATE_B0089DD3_DIGEST,
                    target_configuration_profile=None,
                    t1c_confirmation=t1c_receipt,
                    require_t1c_confirmation=True,
                )
                self.assertEqual(
                    res_auto_bad["status"], "FAIL_CONFIGURATION_MISMATCH", res_auto_bad
                )
                self.assertFalse(res_auto_bad["configuration_matches"])
                self.assertTrue(
                    any(
                        err_prefix in e
                        for e in res_auto_bad["configuration_validation_errors"]
                    ),
                    res_auto_bad["configuration_validation_errors"],
                )

    def test_reconcile_g18_slo_cli_end_to_end_pass_and_reject(self) -> None:
        base_bench = _make_passing_s1_slo_v1_report(profile="staging_vps_capped")
        vps_receipts, t1c_receipt, owner_approval = (
            _make_valid_vps_receipts_and_approvals(profile="staging_vps_capped")
        )
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            vps_dir = td_p / "vps-receipts"
            vps_dir.mkdir(parents=True)
            file_map = {
                "summary": "vps-g03-g05-summary.json",
                "readonly_vps_preflight": "readonly-vps-preflight.json",
                "candidate_pull_inspect_receipt": "candidate-registry-pull-inspect-receipt.json",
                "runtime_isolation_audit_g03": "staging-dr-runtime-isolation-audit.json",
                "https_wss_smoke_g05": "https-wss-smoke-receipt.json",
                "live_preservation_before_after": "live-preservation-before-after.json",
            }
            for k, fname in file_map.items():
                (vps_dir / fname).write_text(
                    json.dumps(vps_receipts[k]), encoding="utf-8"
                )
            t1c_p = td_p / "t1c.json"
            t1c_p.write_text(json.dumps(t1c_receipt), encoding="utf-8")
            owner_p = td_p / "owner.json"
            owner_p.write_text(json.dumps(owner_approval), encoding="utf-8")

            bench_ok_p = td_p / "bench-ok.json"
            bench_ok_p.write_text(json.dumps(base_bench), encoding="utf-8")
            out_ok_p = td_p / "reconcile-ok.json"

            buf_ok = io.StringIO()
            with redirect_stdout(buf_ok):
                rc_ok = misd.main(
                    [
                        "reconcile-g18-slo",
                        "--benchmark-json",
                        str(bench_ok_p),
                        "--thresholds-json",
                        str(SLO_SPEC_PATH),
                        "--owner-approval-json",
                        str(owner_p),
                        "--vps-receipt-dir",
                        str(vps_dir),
                        "--t1c-confirmation-json",
                        str(t1c_p),
                        "--expected-digest",
                        CANDIDATE_B0089DD3_DIGEST,
                        "--target-config-profile",
                        "staging_vps_capped",
                        "--require-t1c-confirmation",
                        "--out",
                        str(out_ok_p),
                    ]
                )
            self.assertEqual(rc_ok, 0)
            rep_ok = json.loads(out_ok_p.read_text(encoding="utf-8"))
            self.assertEqual(rep_ok["status"], "PASS")

            # CLI rejects legacy 2x4 hash with non-zero exit code 2
            bad_2x4 = copy.deepcopy(base_bench)
            bad_2x4["config_spec_sha256"] = LEGACY_2X4_SHA256
            bench_bad_p = td_p / "bench-bad.json"
            bench_bad_p.write_text(json.dumps(bad_2x4), encoding="utf-8")
            out_bad_p = td_p / "reconcile-bad.json"
            buf_bad = io.StringIO()
            with redirect_stdout(buf_bad):
                rc_bad = misd.main(
                    [
                        "reconcile-g18-slo",
                        "--benchmark-json",
                        str(bench_bad_p),
                        "--thresholds-json",
                        str(SLO_SPEC_PATH),
                        "--owner-approval-json",
                        str(owner_p),
                        "--vps-receipt-dir",
                        str(vps_dir),
                        "--t1c-confirmation-json",
                        str(t1c_p),
                        "--expected-digest",
                        CANDIDATE_B0089DD3_DIGEST,
                        "--target-config-profile",
                        "staging_vps_capped",
                        "--require-t1c-confirmation",
                        "--out",
                        str(out_bad_p),
                    ]
                )
            self.assertEqual(rc_bad, 2)
            rep_bad = json.loads(out_bad_p.read_text(encoding="utf-8"))
            self.assertEqual(rep_bad["status"], "FAIL_CONFIGURATION_MISMATCH")

    def test_legacy_v1_4_reports_outside_slo_v1_remain_compatible(self) -> None:
        v14_spec = json.loads(LEGACY_V14_THRESHOLDS_PATH.read_text(encoding="utf-8"))
        # Construct minimal legacy v1.4 report WITHOUT config_spec_sha256 or pre_acceptance_runtime_config_snapshot
        legacy_report = {
            "schema_version": "cskh-p4-isolated-benchmark-v2",
            "app_image_tested": v14_spec["locked_candidate_digest"],
            "isolation_guard": {"verified_isolated": True, "owner_vps_touched": False},
            "s1_domain_and_database_benchmark": {
                "runner_hardware": {"platform": "Linux-6.8.0-generic-x86_64"},
                "kpi_recompute_s1": {"daily_incremental_ms": 1000.0},
            },
            "overall_summary": {"requests_total": 100, "error_rate_pct": 0.0},
            "p4_9_2_acceptance_matrix": {
                "all_passed": True,
                "items": {
                    k: {"passed": True}
                    for k in (
                        "staff_my_customers_p95_le_1500ms",
                        "open_lead_and_history_p95_le_2000ms",
                        "record_attempt_and_callback_p95_le_2000ms_zero_dup",
                        "bod_overview_snapshot_p95_le_3000ms",
                        "kpi_drilldown_paginated_p95_le_3000ms",
                        "preview_weighted_distribution_10000_items",
                        "execute_weighted_distribution_10000_items",
                        "import_50000_csv_rows",
                        "recompute_kpi_non_blocking_atomic_publish",
                        "concurrent_20_40_80_mixed_user_sessions",
                        "telesale_worklist_ssr_zero_errors_c12_and_c40",
                    )
                },
            },
        }
        res_v14 = misd.reconcile_g18_benchmark_with_v1_4_slos(
            legacy_report,
            thresholds_path=LEGACY_V14_THRESHOLDS_PATH,
            expected_digest=v14_spec["locked_candidate_digest"],
        )
        self.assertFalse(res_v14["config_bound_mode"])
        self.assertEqual(res_v14["slo_spec_schema_version"], "cskh-p4-g18-slo-thresholds-v1.4")
        self.assertIsNone(res_v14["runtime_config_snapshot_verified"])
        self.assertTrue(res_v14["configuration_matches"])
        self.assertEqual(res_v14["configuration_validation_errors"], [])
        self.assertNotEqual(res_v14["status"], "FAIL_CONFIGURATION_MISMATCH")

        # Also check config-bound v1.4 spec (NOT SLO v1) with legacy 2x4 hash and no snapshot
        cfg_v14_spec = misd.build_config_bound_g18_thresholds_spec(
            v14_spec,
            target_configuration_profile="staging_vps_capped",
            candidate_digest=v14_spec["locked_candidate_digest"],
        )
        legacy_cfg_report = {
            **legacy_report,
            "resource_profile": "staging_vps_capped",
            "config_spec_sha256": LEGACY_2X4_SHA256,
        }
        res_cfg_v14 = misd.reconcile_g18_benchmark_with_v1_4_slos(
            legacy_cfg_report,
            thresholds_spec=cfg_v14_spec,
            expected_digest=v14_spec["locked_candidate_digest"],
            target_configuration_profile="staging_vps_capped",
        )
        self.assertTrue(res_cfg_v14["config_bound_mode"])
        self.assertIsNone(res_cfg_v14["runtime_config_snapshot_verified"])
        self.assertTrue(res_cfg_v14["configuration_matches"])
        self.assertEqual(res_cfg_v14["configuration_validation_errors"], [])
        self.assertNotEqual(res_cfg_v14["status"], "FAIL_CONFIGURATION_MISMATCH")

        # Simulate legacy v1.4 technical evaluation reaching PASS without SLO v1 snapshot/hash
        with (
            mock.patch.object(
                misd,
                "evaluate_precheck_7_metrics",
                return_value={
                    "all_7_metrics_within_v1_4_thresholds": True,
                    "metric_comparisons": {},
                },
            ),
            mock.patch.object(
                misd, "evaluate_section_3_2_a_b_c", return_value={"all_passed": True}
            ),
            mock.patch.object(
                misd,
                "_validate_owner_slo_approval_document",
                return_value=(True, misd.LOCKED_G18_THRESHOLDS_V1_4_SHA256, []),
            ),
            mock.patch.object(
                misd, "verify_staging_vps_receipts_for_g18", return_value=(True, [])
            ),
        ):
            res_v14_pass = misd.reconcile_g18_benchmark_with_v1_4_slos(
                legacy_report,
                thresholds_path=LEGACY_V14_THRESHOLDS_PATH,
                expected_digest=v14_spec["locked_candidate_digest"],
                vps_receipts={"dummy": True},
                owner_slo_approval={"dummy": True},
            )
            res_cfg_v14_pass = misd.reconcile_g18_benchmark_with_v1_4_slos(
                legacy_cfg_report,
                thresholds_spec=cfg_v14_spec,
                expected_digest=v14_spec["locked_candidate_digest"],
                target_configuration_profile="staging_vps_capped",
                vps_receipts={"dummy": True},
                owner_slo_approval={"dummy": True},
            )
        self.assertEqual(res_v14_pass["status"], "PASS", res_v14_pass)
        self.assertTrue(res_v14_pass["configuration_matches"])
        self.assertEqual(res_v14_pass["configuration_validation_errors"], [])
        self.assertEqual(res_cfg_v14_pass["status"], "PASS", res_cfg_v14_pass)
        self.assertTrue(res_cfg_v14_pass["configuration_matches"])
        self.assertEqual(res_cfg_v14_pass["configuration_validation_errors"], [])

    def test_runner_sha256_locked_in_sync_with_disk_and_ab_evaluator(self) -> None:
        import evaluate_vps_ab_and_g18 as ab_eval

        runner_path = RELEASE_DIR / "benchmark_p4_isolated.py"
        actual_sha = hashlib.sha256(
            runner_path.read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest()
        self.assertEqual(misd.LOCKED_P4_BENCHMARK_RUNNER_SHA256, actual_sha)
        self.assertEqual(ab_eval.LOCKED_RUNNER_SHA256, actual_sha)

    def test_bug3_missing_602eb0e_baseline_files_never_crash_wrapper_and_preserve_status_and_evidence(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            missing_dir = td_path / "nonexistent-baseline-evidence"
            missing_602_raw = missing_dir / "06-g18-official-s1-benchmark-raw.json"
            missing_602_slo = missing_dir / "08c-evaluate-s1-slo-35-rules.json"
            missing_23_raw = missing_dir / "23-06-g18-official-s1-benchmark-raw.json"
            missing_23_slo = missing_dir / "23-08c-evaluate-s1-slo-35-rules.json"

            passing_rep = _make_passing_s1_slo_v1_report(
                profile="staging_vps_capped", digest=CANDIDATE_B0089DD3_DIGEST
            )
            failed_exec_rep = {
                "schema_version": "cskh-p4-isolated-benchmark-v2",
                "status": "EXECUTION_ERROR",
                "failed_stage": "pre_acceptance_runtime_config_verification",
                "error_code": "RUNTIME_WORKER_COUNT_MISMATCH",
                "error_message": "simulated runtime mismatch",
                "app_image_tested": CANDIDATE_B0089DD3_DIGEST,
                "resource_profile": "staging_vps_capped",
                "config_spec_sha256": CONFIG_B_SHA256,
            }

            with (
                mock.patch.object(
                    misd, "BASELINE_602EB0E_G18_RAW_JSON_PATH", missing_602_raw
                ),
                mock.patch.object(
                    misd, "BASELINE_602EB0E_SLO_35_EVAL_JSON_PATH", missing_602_slo
                ),
                mock.patch.object(
                    misd, "BASELINE_23FD5E4_G18_RAW_JSON_PATH", missing_23_raw
                ),
                mock.patch.object(
                    misd, "BASELINE_23FD5E4_SLO_35_EVAL_JSON_PATH", missing_23_slo
                ),
            ):
                cmp_602 = misd.build_baseline_602eb0e_before_after_comparison(
                    passing_rep, resolved_profile="staging_vps_capped"
                )
                self.assertFalse(cmp_602["latest_baseline_available"])
                self.assertFalse(cmp_602["latest_baseline_sha256_verified"])
                self.assertFalse(cmp_602["latest_baseline_slo_35_eval_sha256_verified"])
                self.assertEqual(len(cmp_602["latest_baseline_missing_files"]), 2)

                tbl_23 = misd.build_t1b_focused_comparison_table_vs_23fd5e4(
                    passing_rep, resolved_profile="staging_vps_capped"
                )
                self.assertEqual(
                    tbl_23["after_candidate_digest"], CANDIDATE_B0089DD3_DIGEST
                )

                # End-to-end `run-staging-vps-g18` CLI when baseline 602eb0e is missing:
                # 1) Failing benchmark (rc=1 -> CLI rc=2) still persists enriched summary + stdout JSON
                # 2) Passing benchmark (rc=0 -> CLI rc=0) still persists enriched summary + stdout JSON
                vps_receipts, t1c_doc, owner_doc = (
                    _make_valid_vps_receipts_and_approvals(
                        profile="staging_vps_capped", digest=CANDIDATE_B0089DD3_DIGEST
                    )
                )
                receipts_dir = td_path / "receipts"
                receipts_dir.mkdir()
                file_map = {
                    "summary": "vps-g03-g05-summary.json",
                    "readonly_vps_preflight": "readonly-vps-preflight.json",
                    "candidate_pull_inspect_receipt": "candidate-registry-pull-inspect-receipt.json",
                    "runtime_isolation_audit_g03": "staging-dr-runtime-isolation-audit.json",
                    "https_wss_smoke_g05": "https-wss-smoke-receipt.json",
                    "live_preservation_before_after": "live-preservation-before-after.json",
                }
                for rk, rfname in file_map.items():
                    (receipts_dir / rfname).write_text(
                        json.dumps(vps_receipts[rk]), encoding="utf-8"
                    )
                (receipts_dir / "t1c-candidate-confirmation-receipt.json").write_text(
                    json.dumps(t1c_doc), encoding="utf-8"
                )
                owner_path = td_path / "owner-approval.json"
                owner_path.write_text(json.dumps(owner_doc), encoding="utf-8")

                for label, payload, bench_rc, exp_cli_rc, exp_status in (
                    (
                        "fail",
                        failed_exec_rep,
                        1,
                        2,
                        "FAIL_MISSING_MEASUREMENTS",
                    ),
                    (
                        "pass",
                        passing_rep,
                        0,
                        0,
                        "PASS",
                    ),
                ):
                    bench_out = td_path / f"bench-{label}.json"
                    rec_out = td_path / f"rec-{label}.json"

                    def _fake_bench_run(cmd, *args, _pl=payload, _rc=bench_rc, _bo=bench_out, **kwargs):
                        _bo.write_text(json.dumps(_pl), encoding="utf-8")
                        return SimpleNamespace(returncode=_rc, stdout="", stderr="bench stderr\n")

                    fake_live_snap = {
                        "status": "CAPTURED",
                        "project_name": "crm-cskh-vps-staging",
                        "all_running": True,
                        "container_count": 10,
                        "containers": [],
                    }
                    fake_live_cmp = {
                        "status": "PASS",
                        "zero_live_mutation": True,
                        "deltas": [],
                    }
                    buf = io.StringIO()
                    with (
                        mock.patch.object(
                            misd, "run_sub", side_effect=_fake_bench_run
                        ),
                        mock.patch.object(
                            misd,
                            "capture_readonly_live_stack_snapshot",
                            return_value=fake_live_snap,
                        ),
                        mock.patch.object(
                            misd,
                            "compare_live_stack_preservation",
                            return_value=fake_live_cmp,
                        ),
                        redirect_stdout(buf),
                    ):
                        cli_rc = misd.main(
                            [
                                "run-staging-vps-g18",
                                "--vps-receipt-dir",
                                str(receipts_dir),
                                "--expected-digest",
                                CANDIDATE_B0089DD3_DIGEST,
                                "--target-config-profile",
                                "staging_vps_capped",
                                "--thresholds-json",
                                str(SLO_SPEC_PATH),
                                "--owner-approval-json",
                                str(owner_path),
                                "--t1c-confirmation-json",
                                str(receipts_dir / "t1c-candidate-confirmation-receipt.json"),
                                "--benchmark-out",
                                str(bench_out),
                                "--reconcile-out",
                                str(rec_out),
                            ]
                        )
                    self.assertEqual(cli_rc, exp_cli_rc, label)
                    stdout_doc = json.loads(buf.getvalue())
                    saved_doc = json.loads(rec_out.read_text(encoding="utf-8"))
                    for doc in (stdout_doc, saved_doc):
                        self.assertEqual(doc["status"], exp_status)
                        self.assertTrue(doc["benchmark_executed"])
                        self.assertEqual(doc["benchmark_exit_code"], bench_rc)
                        self.assertTrue(doc["benchmark_runner_sha256_verified"])
                        self.assertEqual(
                            doc["g18_live_preservation_before_after"]["status"], "PASS"
                        )
                        self.assertFalse(
                            doc["baseline_602eb0e_before_after_comparison"][
                                "latest_baseline_available"
                            ]
                        )


if __name__ == "__main__":
    unittest.main()
