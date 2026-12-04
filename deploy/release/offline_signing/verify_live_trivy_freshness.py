#!/usr/bin/env python3
"""Run or evaluate a read-only live Trivy DB freshness scan on accepted candidate b0089dd3 (DK-03).

Outputs a standalone freshness evidence bundle strictly separate from `bundles/b0089dd3/`.
Never modifies `release-manifest.json`, signatures, or sealed bundle files, and fails
closed if Trivy DB age > 24 hours or if `evaluate_security_scan.py --strict` reports any
CRITICAL CVE, unapproved secret, or PyJWT 2.15.1 metadata drift.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
import urllib.request

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from verify_offline_signed_candidate import (  # noqa: E402
    APPS_TREE_SHA,
    CANDIDATE_SHA,
    CSKH_TREE_SHA,
    DEFAULT_BUNDLE_DIR,
    EXCEPTIONS_SHA,
    IMAGE,
    IMAGE_ID,
    IMAGE_MANIFEST_SHA,
    PUBLIC_INPUTS_SUMS_FILE,
    PUBLIC_INPUTS_SUMS_SHA,
    PYJWT_METADATA_SHA,
    check_zero_privileged_env,
    file_sha,
    require,
    verify_registry,
    verify_source_checkout,
)

# Pinned Trivy scanner matching .github/workflows/p4-candidate-verify.yml & p4-release.yml on main
TRIVY_IMAGE = (
    "aquasec/trivy:0.58.2"
    "@sha256:665030f4d33a82c1e8d9d5e0453365842236723c1ee5cc3becca698268e66a56"
)
EXPECTED_TRIVY_VERSION = "0.58.2"
TRIVY_DB_REPOSITORIES = (
    "public.ecr.aws/aquasecurity/trivy-db:2,ghcr.io/aquasecurity/trivy-db:2"
)
PYJWT_DIST_INFO_GLOB = "[Pp]y[Jj][Ww][Tt]-2.15.1.dist-info/METADATA"
CLOCK_SKEW_TOLERANCE_SECONDS = 300.0
ISO_FRAC_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$"
)


def parse_iso_utc(raw: str) -> datetime:
    text = (raw or "").strip()
    match = ISO_FRAC_RE.match(text)
    require(match is not None, f"Invalid ISO-8601 UTC timestamp: {raw!r}")
    assert match is not None
    base, frac, tz_part = match.groups()
    micro = (frac[:6].ljust(6, "0")) if frac else "000000"
    tz_norm = "+00:00" if tz_part == "Z" else tz_part
    return datetime.fromisoformat(f"{base}.{micro}{tz_norm}").astimezone(timezone.utc)


def _ensure_separate_out_dir(out_dir: Path, bundle_dir: Path) -> None:
    out_res = out_dir.resolve()
    bun_res = bundle_dir.resolve()
    require(
        out_res != bun_res
        and bun_res not in out_res.parents
        and out_res not in bun_res.parents,
        f"Freshness output directory ({out_res}) must be strictly separate from bundle directory ({bun_res})",
    )


def verify_pulled_image_provenance(
    inspect_doc: dict[str, Any],
    *,
    verified_oci_config_digest: str,
) -> dict[str, Any]:
    """Verifies pulled candidate image on both classic graphdriver (overlay2) and containerd stores."""
    local_id = str(inspect_doc.get("Id") or "")
    repo_digests = list(inspect_doc.get("RepoDigests") or [])
    labels = (inspect_doc.get("Config") or {}).get("Labels") or {}

    require(
        IMAGE in repo_digests,
        f"Pulled image RepoDigests {repo_digests!r} missing canonical {IMAGE!r}",
    )
    require(
        verified_oci_config_digest == IMAGE_ID,
        f"Verified OCI config digest mismatch: {verified_oci_config_digest!r} != {IMAGE_ID!r}",
    )

    if local_id == IMAGE_ID:
        store_mode = "classic_graphdriver"
    elif local_id == IMAGE_MANIFEST_SHA:
        store_mode = "containerd"
    else:
        raise ValueError(
            f"Pulled image .Id ({local_id!r}) matches neither OCI config digest ({IMAGE_ID!r}) "
            f"nor OCI manifest/index digest ({IMAGE_MANIFEST_SHA!r})"
        )

    require(
        labels.get("org.opencontainers.image.revision") == CANDIDATE_SHA,
        f"Pulled image revision label mismatch: {labels.get('org.opencontainers.image.revision')!r}",
    )
    require(
        labels.get("io.cskh.apps_tree_sha") == APPS_TREE_SHA,
        f"Pulled image apps_tree_sha label mismatch: {labels.get('io.cskh.apps_tree_sha')!r}",
    )
    require(
        labels.get("io.cskh.crm_cskh_tree_sha") == CSKH_TREE_SHA,
        f"Pulled image crm_cskh_tree_sha label mismatch: {labels.get('io.cskh.crm_cskh_tree_sha')!r}",
    )

    return {
        "local_inspect_id": local_id,
        "daemon_store_mode": store_mode,
        "verified_oci_config_digest": verified_oci_config_digest,
        "repo_digests": repo_digests,
    }


def run_live_docker_trivy_scan(
    out_dir: Path,
    *,
    bundle_dir: Path = DEFAULT_BUNDLE_DIR,
    environ: dict[str, str] | None = None,
    urlopen_fn: Any = urllib.request.urlopen,
) -> dict[str, Any]:
    """Pulls immutable @sha256 candidate & pinned Trivy 0.58.2, runs fresh vuln+secret scan."""
    check_zero_privileged_env(environ)
    _ensure_separate_out_dir(out_dir, bundle_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    reg_info = verify_registry(out_dir / "registry-provenance", urlopen_fn=urlopen_fn)
    verified_cfg_digest = str(reg_info["oci_config_digest"])

    subprocess.run(["docker", "pull", IMAGE], check=True)
    raw_inspect = subprocess.check_output(
        ["docker", "image", "inspect", IMAGE], text=True
    )
    inspect_list = json.loads(raw_inspect)
    require(
        isinstance(inspect_list, list) and len(inspect_list) == 1,
        "Unexpected docker image inspect output",
    )
    pulled_prov = verify_pulled_image_provenance(
        inspect_list[0],
        verified_oci_config_digest=verified_cfg_digest,
    )

    pyjwt_out = subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "/home/frappe/frappe-bench/env/bin/python",
            IMAGE,
            "-c",
            "from pathlib import Path; "
            "matches = sorted(Path('/home/frappe/frappe-bench/env/lib/python3.11/site-packages')"
            f".glob('{PYJWT_DIST_INFO_GLOB}')); "
            "assert len(matches) == 1, matches; "
            "print(matches[0].read_text(encoding='utf-8'), end='')",
        ]
    )
    pyjwt_path = out_dir / "pyjwt-METADATA.txt"
    pyjwt_path.write_bytes(pyjwt_out)
    require(
        file_sha(pyjwt_path) == PYJWT_METADATA_SHA,
        "Extracted PyJWT 2.15.1 METADATA SHA-256 mismatch against pinned candidate artifact",
    )

    subprocess.run(["docker", "pull", TRIVY_IMAGE], check=True)
    pulled_trivy_id = subprocess.check_output(
        ["docker", "image", "inspect", "-f", "{{ .Id }}", TRIVY_IMAGE],
        text=True,
    ).strip()

    ver_raw = subprocess.check_output(
        ["docker", "run", "--rm", TRIVY_IMAGE, "version", "--format", "json"],
        text=True,
    )
    ver_doc = json.loads(ver_raw)
    ver_doc["PinnedTrivyImage"] = TRIVY_IMAGE
    ver_doc["PulledTrivyImageID"] = pulled_trivy_id
    ver_doc["CandidatePulledInspectId"] = pulled_prov["local_inspect_id"]
    ver_doc["CandidateDaemonStoreMode"] = pulled_prov["daemon_store_mode"]
    ver_doc["VerifiedCandidateOciConfigDigest"] = verified_cfg_digest
    (out_dir / "trivy-version.json").write_text(
        json.dumps(ver_doc, indent=2) + "\n", encoding="utf-8"
    )

    fresh_report_path = out_dir / "trivy-image-fresh.json"
    db_meta_path = out_dir / "trivy-db-metadata.json"
    for stale_path in (fresh_report_path, db_meta_path):
        if stale_path.exists():
            stale_path.unlink()

    owner_args = (
        [str(os.getuid()), str(os.getgid())]
        if hasattr(os, "getuid") and hasattr(os, "getgid")
        else []
    )
    shell_script = (
        "set -eu; "
        "trivy image --cache-dir /tmp/trivy-cache --image-src docker "
        '--db-repository "$1" --scanners vuln,secret --format json '
        '--timeout 15m --output /scan-out/trivy-image-fresh.json "$2"; '
        "if [ -s /tmp/trivy-cache/db/metadata.json ]; then "
        "cp /tmp/trivy-cache/db/metadata.json /scan-out/trivy-db-metadata.json; "
        "elif [ -s /tmp/trivy-cache/trivy/db/metadata.json ]; then "
        "cp /tmp/trivy-cache/trivy/db/metadata.json /scan-out/trivy-db-metadata.json; "
        "else "
        'echo "Trivy DB metadata.json not found or empty in container cache" >&2; exit 1; '
        "fi; "
        "chmod 0644 /scan-out/trivy-image-fresh.json /scan-out/trivy-db-metadata.json; "
        'if [ -n "${3:-}" ] && [ -n "${4:-}" ]; then '
        'chown "$3:$4" /scan-out/trivy-image-fresh.json /scan-out/trivy-db-metadata.json; '
        "fi"
    )
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "/bin/sh",
            "-v",
            "/var/run/docker.sock:/var/run/docker.sock",
            "-v",
            f"{out_dir.resolve()}:/scan-out",
            TRIVY_IMAGE,
            "-c",
            shell_script,
            "trivy-live-scan",
            TRIVY_DB_REPOSITORIES,
            IMAGE,
            *owner_args,
        ],
        check=True,
    )
    require(
        fresh_report_path.is_file() and fresh_report_path.stat().st_size > 0,
        f"Missing or empty Trivy scan report after live scan: {fresh_report_path}",
    )
    require(
        db_meta_path.is_file() and db_meta_path.stat().st_size > 0,
        f"Missing or empty Trivy DB metadata.json after live scan: {db_meta_path}",
    )

    return pulled_prov


def evaluate_live_trivy_freshness(
    source_root: Path,
    scan_dir: Path,
    *,
    bundle_dir: Path = DEFAULT_BUNDLE_DIR,
    max_db_age_hours: float = 24.0,
    eval_now: datetime | None = None,
    environ: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Evaluates Trivy DB freshness <= max_db_age_hours and strict CVE/secret gate."""
    check_zero_privileged_env(environ)
    _ensure_separate_out_dir(scan_dir, bundle_dir)
    require(
        max_db_age_hours > 0,
        f"max_db_age_hours must be positive, got {max_db_age_hours}",
    )

    verify_source_checkout(source_root)
    require(
        file_sha(bundle_dir / PUBLIC_INPUTS_SUMS_FILE) == PUBLIC_INPUTS_SUMS_SHA,
        "Bundle PUBLIC_INPUTS_SHA256SUMS.txt was modified during freshness evaluation",
    )

    exceptions_path = source_root / "deploy/release/cve-exceptions.json"
    require(
        file_sha(exceptions_path) == EXCEPTIONS_SHA,
        "Candidate cve-exceptions.json SHA-256 mismatch",
    )

    pyjwt_path = scan_dir / "pyjwt-METADATA.txt"
    require(pyjwt_path.is_file(), f"Missing {pyjwt_path}")
    require(
        file_sha(pyjwt_path) == PYJWT_METADATA_SHA,
        "Scan pyjwt-METADATA.txt SHA-256 mismatch",
    )

    ver_doc = json.loads((scan_dir / "trivy-version.json").read_text(encoding="utf-8"))
    require(
        ver_doc.get("Version") == EXPECTED_TRIVY_VERSION,
        f"Unexpected Trivy scanner version: {ver_doc.get('Version')!r} != {EXPECTED_TRIVY_VERSION!r}",
    )
    require(
        ver_doc.get("PinnedTrivyImage") == TRIVY_IMAGE,
        f"Unexpected PinnedTrivyImage: {ver_doc.get('PinnedTrivyImage')!r}",
    )
    require(
        "VerifiedCandidateOciConfigDigest" in ver_doc,
        "trivy-version.json missing required VerifiedCandidateOciConfigDigest",
    )
    raw_ver_cfg = ver_doc.get("VerifiedCandidateOciConfigDigest")
    require(
        isinstance(raw_ver_cfg, str) and bool(raw_ver_cfg.strip()),
        f"trivy-version.json VerifiedCandidateOciConfigDigest must be a non-empty string, got {raw_ver_cfg!r}",
    )
    ver_cfg_digest = raw_ver_cfg.strip()
    require(
        ver_cfg_digest == IMAGE_ID,
        f"trivy-version.json VerifiedCandidateOciConfigDigest mismatch: {ver_cfg_digest!r} != {IMAGE_ID!r}",
    )

    db_meta_path = scan_dir / "trivy-db-metadata.json"
    require(
        db_meta_path.is_file() and db_meta_path.stat().st_size > 0,
        f"Missing or empty Trivy DB metadata file: {db_meta_path}",
    )
    db_meta = json.loads(db_meta_path.read_text(encoding="utf-8"))
    trivy_path = scan_dir / "trivy-image-fresh.json"
    require(
        trivy_path.is_file() and trivy_path.stat().st_size > 0,
        f"Missing or empty Trivy scan report file: {trivy_path}",
    )
    trivy_doc = json.loads(trivy_path.read_text(encoding="utf-8"))

    require(
        trivy_doc.get("ArtifactName") == IMAGE,
        f"Trivy ArtifactName mismatch: {trivy_doc.get('ArtifactName')!r} != {IMAGE!r}",
    )
    meta = trivy_doc.get("Metadata") or {}
    trivy_img_id = str(meta.get("ImageID") or "")
    repo_digests = list(meta.get("RepoDigests") or [])
    require(
        IMAGE in repo_digests,
        f"Trivy Metadata.RepoDigests {repo_digests!r} missing {IMAGE!r}",
    )
    require(
        trivy_img_id == IMAGE_ID,
        f"Trivy OCI config ImageID mismatch: {trivy_img_id!r} != {IMAGE_ID!r}",
    )

    now_utc = eval_now or datetime.now(timezone.utc)
    scan_created_dt = parse_iso_utc(str(trivy_doc.get("CreatedAt") or ""))
    db_updated_dt = parse_iso_utc(str(db_meta.get("UpdatedAt") or ""))
    db_downloaded_raw = str(db_meta.get("DownloadedAt") or "").strip()
    db_downloaded_dt = parse_iso_utc(db_downloaded_raw) if db_downloaded_raw else None
    db_next_raw = str(db_meta.get("NextUpdate") or "").strip()
    db_next_dt = parse_iso_utc(db_next_raw) if db_next_raw else None

    age_at_scan_s = (scan_created_dt - db_updated_dt).total_seconds()
    age_at_eval_s = (now_utc - db_updated_dt).total_seconds()

    freshness_failures: list[str] = []
    if age_at_scan_s < -CLOCK_SKEW_TOLERANCE_SECONDS:
        freshness_failures.append(
            f"Trivy DB UpdatedAt ({db_updated_dt.isoformat()}) is newer than scan CreatedAt ({scan_created_dt.isoformat()})"
        )
    if age_at_eval_s < -CLOCK_SKEW_TOLERANCE_SECONDS:
        freshness_failures.append(
            f"Trivy DB UpdatedAt ({db_updated_dt.isoformat()}) is in the future relative to eval_now ({now_utc.isoformat()})"
        )
    if (scan_created_dt - now_utc).total_seconds() > CLOCK_SKEW_TOLERANCE_SECONDS:
        freshness_failures.append(
            f"Scan CreatedAt ({scan_created_dt.isoformat()}) is in the future relative to eval_now ({now_utc.isoformat()})"
        )

    age_at_scan_h = max(0.0, age_at_scan_s) / 3600.0
    age_at_eval_h = max(0.0, age_at_eval_s) / 3600.0
    if age_at_scan_h > max_db_age_hours:
        freshness_failures.append(
            f"Trivy DB age at scan ({age_at_scan_h:.2f}h) exceeds max {max_db_age_hours:.2f}h"
        )
    if age_at_eval_h > max_db_age_hours:
        freshness_failures.append(
            f"Trivy DB age at evaluation ({age_at_eval_h:.2f}h) exceeds max {max_db_age_hours:.2f}h"
        )

    strict_out = scan_dir / "security-scan-strict-fresh.json"
    strict_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(source_root / "deploy/release/evaluate_security_scan.py"),
            "--strict",
            "--expected-image",
            IMAGE,
            "--exceptions",
            str(exceptions_path),
            "--trivy-json",
            str(trivy_path),
            "--pyjwt-metadata-file",
            str(pyjwt_path),
            "--out",
            str(strict_out),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    strict_doc = (
        json.loads(strict_out.read_text(encoding="utf-8"))
        if strict_out.is_file()
        else {"status": "FAIL", "error": strict_proc.stderr.strip()}
    )
    if strict_proc.returncode != 0 or strict_doc.get("status") != "PASS":
        freshness_failures.append(
            f"evaluate_security_scan.py --strict failed (rc={strict_proc.returncode}, status={strict_doc.get('status')!r})"
        )

    require(
        file_sha(bundle_dir / PUBLIC_INPUTS_SUMS_FILE) == PUBLIC_INPUTS_SUMS_SHA,
        "Bundle PUBLIC_INPUTS_SHA256SUMS.txt changed after freshness evaluation",
    )

    overall_status = "PASS" if not freshness_failures else "FAIL"
    report = {
        "schema_version": "cskh-p4-live-trivy-freshness-v2",
        "status": overall_status,
        "evaluated_at_utc": now_utc.isoformat(),
        "candidate_git_sha": CANDIDATE_SHA,
        "image": IMAGE,
        "expected_oci_config_digest": IMAGE_ID,
        "trivy_metadata_image_id": trivy_img_id,
        "scanner": {
            "pinned_image": TRIVY_IMAGE,
            "version": ver_doc.get("Version"),
            "pulled_image_id": ver_doc.get("PulledTrivyImageID"),
        },
        "db_freshness": {
            "max_db_age_hours": max_db_age_hours,
            "db_updated_at_utc": db_updated_dt.isoformat(),
            "db_downloaded_at_utc": (
                db_downloaded_dt.isoformat() if db_downloaded_dt else None
            ),
            "db_next_update_utc": db_next_dt.isoformat() if db_next_dt else None,
            "scan_created_at_utc": scan_created_dt.isoformat(),
            "age_at_scan_hours": round(age_at_scan_h, 4),
            "age_at_eval_hours": round(age_at_eval_h, 4),
            "within_threshold": len(freshness_failures) == 0,
        },
        "strict_security_gate": {
            "status": strict_doc.get("status"),
            "severity_counts": strict_doc.get("severity_counts"),
            "secret_findings_count": strict_doc.get("secret_findings_count"),
            "excepted_secret_false_positives_count": strict_doc.get(
                "excepted_secret_false_positives_count"
            ),
            "rejected_exceptions_count": strict_doc.get("rejected_exceptions_count"),
        },
        "bundle_untouched": True,
        "failures": freshness_failures,
    }
    (scan_dir / "trivy-freshness-report.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only live Trivy DB freshness verifier (<=24h) for candidate b0089dd3."
    )
    parser.add_argument(
        "--source-root",
        type=Path,
        required=True,
        help="Clean checkout of candidate SHA cca2d911d3e4903c84052870c46dacbc333daa51.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        required=True,
        help="Output directory for freshness artifacts (strictly outside bundles/b0089dd3).",
    )
    parser.add_argument(
        "--run-docker-scan",
        action="store_true",
        help="Pull immutable @sha256 candidate + pinned Trivy 0.58.2 and execute live scan before evaluating.",
    )
    parser.add_argument(
        "--max-db-age-hours",
        type=float,
        default=24.0,
        help="Maximum allowed Trivy vulnerability DB age in hours (default: 24.0).",
    )
    args = parser.parse_args()

    try:
        out_dir = args.out_dir.resolve()
        src_root = args.source_root.resolve()
        if args.run_docker_scan:
            run_live_docker_trivy_scan(out_dir)
        report = evaluate_live_trivy_freshness(
            src_root,
            out_dir,
            max_db_age_hours=args.max_db_age_hours,
        )
    except Exception as exc:
        print(
            json.dumps({"status": "FAIL", "error": str(exc)}, indent=2),
            file=sys.stderr,
        )
        return 1

    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
