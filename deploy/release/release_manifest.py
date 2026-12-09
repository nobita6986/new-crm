#!/usr/bin/env python3
"""Canonical release manifest generation and verification (P4-02 / G04).

Production candidates require a strict PASS scan for their exact immutable OCI
digest. Active releases verify a manifest hash from a trusted workflow artifact.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

RELEASE_DIR = Path(__file__).resolve().parent
if str(RELEASE_DIR) not in sys.path:
    sys.path.insert(0, str(RELEASE_DIR))

from evaluate_security_scan import (  # noqa: E402
    DEFAULT_EXCEPTIONS_FILE,
    _match_scoped_cve_rule,
    load_active_exceptions,
)

REPO_ROOT = RELEASE_DIR.parents[1]
DEFAULT_LOCK_PATH = REPO_ROOT / "deploy" / "images" / "release-lock.json"
PATCHES_TXT_PATH = REPO_ROOT / "apps" / "crm_cskh" / "crm_cskh" / "patches.txt"
KPI_CALC_PATH = (
    REPO_ROOT / "apps" / "crm_cskh" / "crm_cskh" / "services" / "kpi_calculator.py"
)

REGISTRY_DIGEST_RE = re.compile(
    r"\A[^/@\s:<>]+(?::[0-9]+)?(?:/[^/@\s:<>]+)+(?::[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}\Z"
)
IMAGE_ID_RE = re.compile(r"\Asha256:[0-9a-f]{64}\Z")
SHA40_RE = re.compile(r"\A[0-9a-f]{40}\Z")
SHA64_RE = re.compile(r"\A[0-9a-f]{64}\Z")
ZERO_DIGEST_SUFFIX = "@sha256:" + ("0" * 64)
ALLOWED_SCOPES = ("production_candidate", "ci_ephemeral_rehearsal")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def read_latest_migration_revision(patches_path: Path = PATCHES_TXT_PATH) -> str:
    lines = [
        ln.strip()
        for ln in patches_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
        and not ln.strip().startswith("#")
        and not ln.strip().startswith("[")
    ]
    if not lines:
        raise ValueError(f"No migration patches found in {patches_path}")
    return lines[-1]


def read_kpi_formula_version(kpi_calc_path: Path = KPI_CALC_PATH) -> str:
    tree = ast.parse(
        kpi_calc_path.read_text(encoding="utf-8"), filename=str(kpi_calc_path)
    )
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "METRIC_VERSION":
                    value = ast.literal_eval(node.value)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
    raise ValueError(f"METRIC_VERSION constant not found in {kpi_calc_path}")


def validate_registry_digest(image_ref: str) -> None:
    if not image_ref or not isinstance(image_ref, str):
        raise ValueError("Image digest reference is empty or missing")
    if (
        "BLOCKED" in image_ref.upper()
        or "ACTUAL_DIGEST" in image_ref
        or "<" in image_ref
    ):
        raise ValueError(
            f"Refusing placeholder or BLOCKED image reference: {image_ref!r}"
        )
    if image_ref.endswith(ZERO_DIGEST_SUFFIX):
        raise ValueError(f"Refusing all-zero placeholder digest: {image_ref!r}")
    if not REGISTRY_DIGEST_RE.match(image_ref):
        raise ValueError(
            f"Image reference {image_ref!r} must match '<registry>/<repo>@sha256:<64-hex>'"
        )


def verify_security_scan_for_manifest(
    scan_doc: dict[str, object],
    *,
    environment_scope: str,
    expected_image: str,
    exceptions_path: Path | None = DEFAULT_EXCEPTIONS_FILE,
    reference_date: date | None = None,
) -> None:
    """Enforces fail-closed scan, same-digest & 5-tuple CVE exception scope invariants before manifest generation and release validation."""
    if (
        scan_doc.get("status") != "PASS"
        or int(scan_doc.get("secret_findings_count", -1)) != 0
    ):
        raise ValueError(
            f"Refusing security scan with non-PASS status or secret findings "
            f"(status={scan_doc.get('status')!r}, secrets={scan_doc.get('secret_findings_count')!r})"
        )
    if scan_doc.get("gate_failures"):
        raise ValueError(
            f"Refusing security scan with non-empty gate_failures: {scan_doc.get('gate_failures')!r}"
        )
    if int(scan_doc.get("rejected_exceptions_count", 0)) != 0 or scan_doc.get(
        "exception_validation_errors"
    ):
        raise ValueError(
            "Refusing security scan containing rejected or invalid CVE exceptions: "
            f"{scan_doc.get('exception_validation_errors') or scan_doc.get('rejected_exceptions')!r}"
        )

    scanned_artifact = str(scan_doc.get("artifact_name") or "").strip()
    if scanned_artifact != expected_image:
        raise ValueError(
            "Security scan digest mismatch (cross-image scan extrapolation forbidden): "
            f"scan artifact_name={scanned_artifact!r} != manifest image={expected_image!r}"
        )

    is_prod = environment_scope == "production_candidate"
    crit_counts = scan_doc.get("unique_critical_counts")
    if is_prod:
        gate_mode = scan_doc.get("gate_mode")
        if gate_mode != "strict":
            raise ValueError(
                "production_candidate release-manifest.json requires explicit security scan "
                f"gate_mode='strict', got {gate_mode!r}"
            )
        if isinstance(crit_counts, dict):
            fixable_unapproved = int(crit_counts.get("fixable_unapproved", 0))
            unfixed_unapproved = int(
                crit_counts.get("unfixed_upstream_os_unapproved", 0)
            )
            if fixable_unapproved != 0 or unfixed_unapproved != 0:
                raise ValueError(
                    "production_candidate manifest cannot be accepted while "
                    f"unapproved Critical CVEs remain (fixable={fixable_unapproved}, "
                    f"unfixed_os={unfixed_unapproved})"
                )
        if scan_doc.get("fixable_critical_unapproved") or scan_doc.get(
            "unfixed_critical_upstream_os"
        ):
            raise ValueError(
                "production_candidate manifest cannot be accepted while "
                "unapproved Critical CVE lists are non-empty"
            )

    today = reference_date or datetime.now(timezone.utc).date()
    if exceptions_path is None:
        raise ValueError("CVE exceptions_path is required for manifest verification")
    if not exceptions_path.is_file():
        raise ValueError(
            f"Missing required CVE exceptions file for manifest verification: {exceptions_path}"
        )

    valid_cve_rules, _, _, exc_errors = load_active_exceptions(
        exceptions_path,
        reference_date=today,
        expected_image_digest=expected_image,
        enforce_digest_match=is_prod or bool(scan_doc.get("excepted_critical")),
    )
    if exc_errors:
        raise ValueError(
            "Invalid, out-of-scope, or expired CVE exception(s) blocked manifest operation: "
            + "; ".join(exc_errors)
        )

    raw_excepted = scan_doc.get("excepted_critical")
    if raw_excepted is not None and not isinstance(raw_excepted, list):
        raise ValueError("security-scan 'excepted_critical' field must be a JSON array")
    excepted_rows: list[object] = raw_excepted or []

    unique_excepted_keys: set[tuple[str, str, str]] = set()
    observed_scope_tuples: set[tuple[str, str, str, str]] = set()
    for idx, row in enumerate(excepted_rows):
        if not isinstance(row, dict):
            raise ValueError(f"excepted_critical[{idx}] must be a JSON object")
        cve_id = str(row.get("cve_id") or "").strip()
        pkg = str(row.get("package") or "").strip()
        installed = str(row.get("installed_version") or "").strip()
        if not cve_id or not pkg or not installed:
            raise ValueError(
                f"excepted_critical[{idx}] missing cve_id/package/installed_version: {row!r}"
            )

        row_digest = str(row.get("approved_image_digest") or "").strip()
        if not row_digest or row_digest != expected_image:
            raise ValueError(
                f"excepted_critical[{idx}] ({cve_id}) approved_image_digest mismatch: "
                f"{row_digest!r} != {expected_image!r}"
            )
        row_approver = str(row.get("approved_by") or "").strip()
        if not row_approver:
            raise ValueError(
                f"excepted_critical[{idx}] ({cve_id}) missing required approved_by authority"
            )
        row_exp = str(row.get("expires_on") or "").strip()
        if not row_exp:
            raise ValueError(
                f"excepted_critical[{idx}] ({cve_id}) missing required expires_on date"
            )
        try:
            row_exp_date = date.fromisoformat(row_exp)
        except ValueError as exc:
            raise ValueError(
                f"excepted_critical[{idx}] ({cve_id}) has invalid expires_on {row_exp!r}"
            ) from exc
        if row_exp_date < today:
            raise ValueError(
                f"excepted_critical[{idx}] ({cve_id}) expired on {row_exp} "
                f"(reference_date={today.isoformat()})"
            )

        matched = _match_scoped_cve_rule(
            artifact_name=expected_image,
            cve_id=cve_id,
            package=pkg,
            installed_version=installed,
            reference_date=today,
            valid_rules=valid_cve_rules,
        )
        if matched is None:
            raise ValueError(
                "Security scan contains excepted Critical CVE without a valid active "
                f"5-tuple exception rule for {expected_image}: {cve_id} ({pkg}@{installed})"
            )
        unique_excepted_keys.add((cve_id, pkg, installed))
        observed_scope_tuples.add((expected_image, cve_id, pkg, installed))

    if isinstance(crit_counts, dict) and "excepted" in crit_counts:
        reported_excepted = int(crit_counts.get("excepted", 0))
        if reported_excepted != len(unique_excepted_keys):
            raise ValueError(
                "Security scan excepted Critical CVE count mismatch: "
                f"unique_critical_counts.excepted={reported_excepted} != "
                f"deduplicated excepted_critical={len(unique_excepted_keys)}"
            )

    if is_prod:
        for rule in valid_cve_rules:
            pkgs = rule["packages"]
            assert isinstance(pkgs, list)
            for pkg in pkgs:
                key = (
                    str(rule["image_digest"]),
                    str(rule["cve_id"]),
                    pkg,
                    str(rule["installed_version"]),
                )
                if key not in observed_scope_tuples:
                    raise ValueError(
                        f"Out-of-scope or unmatched CVE exception {rule['id']} "
                        f"({rule['cve_id']} {pkg}@{rule['installed_version']}) does not match "
                        f"any verified excepted_critical finding on {expected_image}"
                    )


def build_manifest_dict(
    *,
    release_id: str,
    environment_scope: str,
    lock_path: Path,
    build_manifest_path: Path,
    image_inspect_path: Path,
    sbom_cyclonedx_path: Path,
    sbom_spdx_path: Path | None,
    security_scan_path: Path,
    build_url: str,
    test_report_url: str,
    previous_release_id: str | None,
    approved_by: list[str],
    exceptions_path: Path = DEFAULT_EXCEPTIONS_FILE,
    reference_date: date | None = None,
) -> dict[str, object]:
    if environment_scope not in ALLOWED_SCOPES:
        raise ValueError(
            f"environment_scope must be one of {ALLOWED_SCOPES}, got {environment_scope!r}"
        )
    if not release_id or not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{2,80}$", release_id):
        raise ValueError(f"Invalid release_id: {release_id!r}")

    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    build_meta = json.loads(build_manifest_path.read_text(encoding="utf-8"))
    inspect_meta = json.loads(image_inspect_path.read_text(encoding="utf-8"))

    reg_ver = inspect_meta.get("registry_verification") or {}
    reg_status = reg_ver.get("status")
    reg_digest = reg_ver.get("approved_registry_repo_digest")
    if reg_status != "VERIFIED" or not reg_digest:
        raise ValueError(
            f"Cannot generate release-manifest.json while registry_verification.status={reg_status!r} "
            f"(approved_registry_repo_digest={reg_digest!r})"
        )
    validate_registry_digest(reg_digest)

    image_id = str(inspect_meta.get("local_image_id") or "")
    if not IMAGE_ID_RE.match(image_id):
        raise ValueError(
            f"Invalid local_image_id in image-inspect-summary.json: {image_id!r}"
        )

    frappe_meta = build_meta["apps"]["frappe"]
    crm_meta = build_meta["apps"]["crm"]
    cskh_meta = build_meta["apps"]["crm_cskh"]

    if frappe_meta["commit_sha"] != lock["apps"]["frappe"]["commit_sha"]:
        raise ValueError(
            "Frappe commit_sha mismatch between build-manifest.json and release-lock.json"
        )
    if crm_meta["commit_sha"] != lock["apps"]["crm"]["commit_sha"]:
        raise ValueError(
            "CRM commit_sha mismatch between build-manifest.json and release-lock.json"
        )
    if cskh_meta["apps_tree_sha"] != lock["apps_tree_sha"]:
        raise ValueError(
            "apps_tree_sha mismatch between build-manifest.json and release-lock.json"
        )
    if cskh_meta["crm_cskh_tree_sha"] != lock["crm_cskh_tree_sha"]:
        raise ValueError(
            "crm_cskh_tree_sha mismatch between build-manifest.json and release-lock.json"
        )

    git_sha = str(cskh_meta["source_commit_sha"])
    if not SHA40_RE.match(git_sha):
        raise ValueError(
            f"source_commit_sha must be 40-char lowercase hex, got {git_sha!r}"
        )

    if not sbom_cyclonedx_path.is_file() or sbom_cyclonedx_path.stat().st_size == 0:
        raise ValueError(f"Missing or empty CycloneDX SBOM: {sbom_cyclonedx_path}")
    if not security_scan_path.is_file() or security_scan_path.stat().st_size == 0:
        raise ValueError(f"Missing or empty security scan report: {security_scan_path}")
    scan_doc = json.loads(security_scan_path.read_text(encoding="utf-8"))
    verify_security_scan_for_manifest(
        scan_doc,
        environment_scope=environment_scope,
        expected_image=reg_digest,
        exceptions_path=exceptions_path,
        reference_date=reference_date,
    )

    migration_rev = read_latest_migration_revision()
    kpi_version = read_kpi_formula_version()

    artifacts: dict[str, str] = {
        "build_manifest_sha256": sha256_file(build_manifest_path),
        "image_inspect_summary_sha256": sha256_file(image_inspect_path),
        "sbom_cyclonedx_sha256": sha256_file(sbom_cyclonedx_path),
        "security_scan_sha256": sha256_file(security_scan_path),
    }
    if sbom_spdx_path and sbom_spdx_path.is_file():
        artifacts["sbom_spdx_sha256"] = sha256_file(sbom_spdx_path)
    if exceptions_path.is_file():
        artifacts["cve_exceptions_sha256"] = sha256_file(exceptions_path)

    return {
        "schema_version": "cskh-p4-release-manifest-v1",
        "release_id": release_id,
        "environment_scope": environment_scope,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "git_sha": git_sha,
        "apps_tree_sha": cskh_meta["apps_tree_sha"],
        "crm_cskh_tree_sha": cskh_meta["crm_cskh_tree_sha"],
        "frappe_framework_ref": f"{frappe_meta['tag']}@{frappe_meta['commit_sha']}",
        "frappe_crm_ref": f"{crm_meta['tag']}@{crm_meta['commit_sha']}",
        "crm_cskh_ref": f"{git_sha} (tree:{cskh_meta['crm_cskh_tree_sha']})",
        "image": reg_digest,
        "image_id": image_id,
        "migration_revision": migration_rev,
        "kpi_formula_version": kpi_version,
        "previous_release_id": previous_release_id,
        "build_url": build_url,
        "test_report_url": test_report_url,
        "approved_by": approved_by,
        "artifacts": artifacts,
    }


def validate_manifest_dict(
    manifest: dict[str, object],
    *,
    lock_path: Path = DEFAULT_LOCK_PATH,
    expected_image: str | None = None,
    expected_scope: str | None = None,
) -> None:
    if manifest.get("schema_version") != "cskh-p4-release-manifest-v1":
        raise ValueError(
            f"Unsupported schema_version: {manifest.get('schema_version')!r}"
        )

    scope = str(manifest.get("environment_scope") or "")
    if scope not in ALLOWED_SCOPES:
        raise ValueError(f"Invalid environment_scope: {scope!r}")
    if expected_scope and scope != expected_scope:
        raise ValueError(
            f"Manifest environment_scope mismatch: actual={scope!r}, expected={expected_scope!r}"
        )

    image_ref = str(manifest.get("image") or "")
    validate_registry_digest(image_ref)
    if expected_image and image_ref != expected_image:
        raise ValueError(
            f"Manifest image digest drift: manifest={image_ref!r} != expected={expected_image!r}"
        )

    image_id = str(manifest.get("image_id") or "")
    if not IMAGE_ID_RE.match(image_id):
        raise ValueError(f"Invalid image_id in manifest: {image_id!r}")

    git_sha = str(manifest.get("git_sha") or "")
    if not SHA40_RE.match(git_sha):
        raise ValueError(f"Invalid 40-char git_sha in manifest: {git_sha!r}")

    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    expected_frappe_ref = (
        f"{lock['apps']['frappe']['tag']}@{lock['apps']['frappe']['commit_sha']}"
    )
    expected_crm_ref = (
        f"{lock['apps']['crm']['tag']}@{lock['apps']['crm']['commit_sha']}"
    )

    if manifest.get("frappe_framework_ref") != expected_frappe_ref:
        raise ValueError(
            f"frappe_framework_ref {manifest.get('frappe_framework_ref')!r} != lock {expected_frappe_ref!r}"
        )
    if manifest.get("frappe_crm_ref") != expected_crm_ref:
        raise ValueError(
            f"frappe_crm_ref {manifest.get('frappe_crm_ref')!r} != lock {expected_crm_ref!r}"
        )
    if manifest.get("apps_tree_sha") != lock["apps_tree_sha"]:
        raise ValueError("apps_tree_sha in manifest does not match release-lock.json")
    if manifest.get("crm_cskh_tree_sha") != lock["crm_cskh_tree_sha"]:
        raise ValueError(
            "crm_cskh_tree_sha in manifest does not match release-lock.json"
        )

    expected_mig = read_latest_migration_revision()
    expected_kpi = read_kpi_formula_version()
    if manifest.get("migration_revision") != expected_mig:
        raise ValueError(
            f"migration_revision {manifest.get('migration_revision')!r} != patches.txt {expected_mig!r}"
        )
    if manifest.get("kpi_formula_version") != expected_kpi:
        raise ValueError(
            f"kpi_formula_version {manifest.get('kpi_formula_version')!r} != source {expected_kpi!r}"
        )

    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict):
        raise ValueError("Manifest missing `artifacts` checksum dictionary")
    for req_key in (
        "build_manifest_sha256",
        "sbom_cyclonedx_sha256",
        "security_scan_sha256",
    ):
        val = str(artifacts.get(req_key) or "")
        if not SHA64_RE.match(val):
            raise ValueError(
                f"Invalid SHA-256 checksum for artifacts.{req_key}: {val!r}"
            )
    if "cve_exceptions_sha256" in artifacts:
        exc_sha = str(artifacts.get("cve_exceptions_sha256") or "")
        if not SHA64_RE.match(exc_sha):
            raise ValueError(
                f"Invalid SHA-256 checksum for artifacts.cve_exceptions_sha256: {exc_sha!r}"
            )


def cmd_generate(args: argparse.Namespace) -> int:
    approved_by = [x.strip() for x in (args.approved_by or "").split(",") if x.strip()]
    ref_date = (
        date.fromisoformat(args.reference_date.strip())
        if getattr(args, "reference_date", "").strip()
        else None
    )
    manifest = build_manifest_dict(
        release_id=args.release_id,
        environment_scope=args.environment_scope,
        lock_path=Path(args.lock),
        build_manifest_path=Path(args.build_manifest),
        image_inspect_path=Path(args.image_inspect),
        sbom_cyclonedx_path=Path(args.sbom_cyclonedx),
        sbom_spdx_path=Path(args.sbom_spdx) if args.sbom_spdx else None,
        security_scan_path=Path(args.security_scan),
        build_url=args.build_url,
        test_report_url=args.test_report_url,
        previous_release_id=args.previous_release_id or None,
        approved_by=approved_by,
        exceptions_path=Path(args.exceptions),
        reference_date=ref_date,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    out_path.write_bytes(rendered)
    print(
        json.dumps(
            {
                "status": "GENERATED",
                "manifest_path": str(out_path),
                "manifest_sha256": sha256_bytes(rendered),
                "image": manifest["image"],
                "environment_scope": manifest["environment_scope"],
            }
        )
    )
    return 0


def load_pinned_manifest(
    manifest_path: Path,
    *,
    manifest_sha256: str,
    lock_path: Path = DEFAULT_LOCK_PATH,
    expected_image: str | None = None,
    expected_scope: str | None = None,
    expected_git_sha: str | None = None,
) -> dict[str, object]:
    """Load a manifest whose hash comes from a trusted release or deploy input."""
    if not SHA64_RE.fullmatch(manifest_sha256):
        raise ValueError(
            "Expected manifest SHA-256 must be 64 lowercase hexadecimal characters"
        )
    payload = manifest_path.read_bytes()
    if sha256_bytes(payload) != manifest_sha256:
        raise ValueError("Release manifest SHA-256 mismatch")
    manifest = json.loads(payload)
    validate_manifest_dict(
        manifest,
        lock_path=lock_path,
        expected_image=expected_image,
        expected_scope=expected_scope,
    )
    if expected_git_sha and manifest["git_sha"] != expected_git_sha:
        raise ValueError(
            "Release manifest git_sha does not match the trusted release run"
        )
    return manifest


def cmd_check(args: argparse.Namespace) -> int:
    manifest = load_pinned_manifest(
        Path(args.manifest),
        manifest_sha256=args.manifest_sha256,
        lock_path=Path(args.lock),
        expected_image=args.expected_image,
        expected_scope=args.expected_scope,
        expected_git_sha=args.expected_git_sha,
    )
    scope = str(manifest["environment_scope"])
    artifacts = manifest["artifacts"]
    if scope == "production_candidate":
        if not args.security_scan or not args.exceptions:
            raise ValueError(
                "Production candidates require the strict scan and CVE exception policy"
            )
        if sha256_file(Path(args.exceptions)) != artifacts.get("cve_exceptions_sha256"):
            raise ValueError("CVE exceptions SHA-256 mismatch")
    if args.security_scan:
        scan_bytes = Path(args.security_scan).read_bytes()
        if sha256_bytes(scan_bytes) != artifacts["security_scan_sha256"]:
            raise ValueError("Security scan SHA-256 mismatch")
        verify_security_scan_for_manifest(
            json.loads(scan_bytes),
            environment_scope=scope,
            expected_image=str(manifest["image"]),
            exceptions_path=Path(args.exceptions) if args.exceptions else None,
        )
    print(
        json.dumps(
            {
                "status": "VERIFIED",
                "image": manifest["image"],
                "git_sha": manifest["git_sha"],
                "release_id": manifest["release_id"],
                "environment_scope": scope,
                "payload_sha256": args.manifest_sha256,
            }
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="Generate canonical release-manifest.json")
    gen.add_argument("--release-id", required=True)
    gen.add_argument(
        "--environment-scope",
        default="production_candidate",
        choices=list(ALLOWED_SCOPES),
    )
    gen.add_argument("--lock", default=str(DEFAULT_LOCK_PATH))
    gen.add_argument("--build-manifest", required=True)
    gen.add_argument("--image-inspect", required=True)
    gen.add_argument("--sbom-cyclonedx", required=True)
    gen.add_argument("--sbom-spdx", default="")
    gen.add_argument("--security-scan", required=True)
    gen.add_argument(
        "--exceptions",
        default=str(DEFAULT_EXCEPTIONS_FILE),
        help="Path to cve-exceptions.json enforced against manifest.image and excepted_critical before generation",
    )
    gen.add_argument(
        "--reference-date",
        default="",
        help="Optional ISO YYYY-MM-DD reference date for deterministic exception expiry verification",
    )
    gen.add_argument("--build-url", required=True)
    gen.add_argument("--test-report-url", required=True)
    gen.add_argument("--previous-release-id", default="")
    gen.add_argument("--approved-by", default="")
    gen.add_argument("--out", required=True)
    gen.set_defaults(func=cmd_generate)

    check = sub.add_parser(
        "check", help="Verify a manifest pinned by a trusted SHA-256"
    )
    check.add_argument("--manifest", required=True)
    check.add_argument("--manifest-sha256", required=True)
    check.add_argument("--lock", default=str(DEFAULT_LOCK_PATH))
    check.add_argument("--expected-image", default="")
    check.add_argument("--expected-scope", required=True, choices=ALLOWED_SCOPES)
    check.add_argument("--expected-git-sha", default="")
    check.add_argument("--security-scan", default="")
    check.add_argument("--exceptions", default="")
    check.set_defaults(func=cmd_check)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
