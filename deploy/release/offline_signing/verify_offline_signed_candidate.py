#!/usr/bin/env python3
"""Read-only offline-signing verifier for integrated branch candidate d99c0bfb / ed8b69c2.

Supports two strict, honest modes:
1. `--mode official` (default):
   Fails closed unless ALL 12 core bundle artifacts (`9` public inputs +
   `release-manifest.json` + `release-manifest.json.sig` +
   `release-manifest.envelope.json`) AND ALL 4 sealed governance annex records
   (`owner-offline-signing-approval.json`, `custody-and-operator-acceptance.json`,
   `ceremony-execution-receipt.json`, `t1c-independent-ceremony-verification.json`)
   are present, match out-of-band pinned SHA-256 trust anchors, verify
   cryptographically against the official Ed25519 public key
   `b1ed6b9e26baa2ef6e415e96a99456d59020111c434c70a7bb73b96ca0627931`, and
   satisfy 3-party pre-signing approval + custody + ceremony provenance + `deploy_to_staging=false`.
2. `--mode public-inputs`:
   Pre-signing readiness verifier for the 9 public inputs in `bundles/ed8b69c2/`,
   `P4-ADR-03-AMENDMENT-ED8B69C2-PROPOSAL.md`, `policy_metadata.json`, and the
   staged pre-ceremony dossier + unexecuted templates in `pre_ceremony_staging/ed8b69c2/`.
   Generates a dry-run unsigned manifest in a temporary directory without touching
   any private key, and explicitly reports `status = INPUTS_VALIDATED_NOT_SIGNED`
   (`signed = false`).
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Callable
import urllib.request

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from ceremony_provenance import (  # noqa: E402
    STAGE_1_PHASE,
    STAGE_2_PHASE,
    STAGE_3_UNANCHORED_STATUS,
    CandidateBinding,
    GovernanceTrustAnchors,
    validate_policy_metadata_and_amendment,
    validate_pre_ceremony_staging_dossier,
    validate_stage3_unanchored_ceremony,
    verify_official_governance_and_ceremony,
)

# Exact candidate provenance for integrated branch SHA d99c0bfb / GHCR digest ed8b69c2 (Run 47825734847)
CANDIDATE_SHA = "d99c0bfbbccc1b2f0dc751660e611e9e9b2a7ee8"
ROOT_TREE_SHA = "443e311508c097f898d42125303ef12ad19d7e68"
APPS_TREE_SHA = "846816fc6147489147b89b0c1f9df0233cb80630"
CSKH_TREE_SHA = "15a425d463fe221090ae527ed35435a57a5434c4"

IMAGE = (
    "ghcr.io/nobita6986/crm-cskh"
    "@sha256:ed8b69c25a96b6a6b07ab265db75ee79caa50847062c26e8deac53157df9f4e3"
)
IMAGE_MANIFEST_SHA = (
    "sha256:ed8b69c25a96b6a6b07ab265db75ee79caa50847062c26e8deac53157df9f4e3"
)
IMAGE_ID = "sha256:361e8b1bd7d2ce4c1dd4fe037e806f3c09bfdfa0cd2b19598833436d2fbb1e22"

OFFICIAL_FP = "b1ed6b9e26baa2ef6e415e96a99456d59020111c434c70a7bb73b96ca0627931"
OFFICIAL_PUB_PEM_SHA = (
    "6354f031f1128495f06227e21a0afe9bdba7d33c6f42487841ba7e6b53edd308"
)
EXPECTED_KEY_ID = "cskh-prod-ed25519-20261119"

# Proposed release metadata for d99c0bfb / ed8b69c2 (PROPOSED status awaiting Owner/T0 decision)
PROPOSED_RELEASE_ID = "crm-cskh-20261207-001"
PROPOSED_PREVIOUS_RELEASE_ID_INPUT = ""
EXPECTED_MIGRATION_REVISION = "crm_cskh.patches.v6_0.marketing_crm_lifecycle"
EXPECTED_KPI_VERSION = "cskh-metrics-v2"
CANDIDATE_BUILD_RUN_URL = (
    "https://github.com/nobita6986/new-crm/actions/runs/47825734847"
)

CANDIDATE_BINDING = CandidateBinding(
    source_commit_sha=CANDIDATE_SHA,
    root_tree_sha=ROOT_TREE_SHA,
    apps_tree_sha=APPS_TREE_SHA,
    crm_cskh_tree_sha=CSKH_TREE_SHA,
    image=IMAGE,
    oci_config_image_id=IMAGE_ID,
    key_id=EXPECTED_KEY_ID,
    official_public_key_der_spki_sha256=OFFICIAL_FP,
    official_public_key_pem_sha256=OFFICIAL_PUB_PEM_SHA,
)

# Pinned SHA-256 digests of the 9 public inputs from Run 47825734847
PINNED_PUBLIC_INPUT_SHAS: dict[str, str] = {
    "build-manifest.json": "4629583805fcfb9480a0ce231759975439f38975d0741bed990061360da789ed",
    "cve-exceptions.json": "2e00aa50e874968800238413568a691c8f21f33d2a29c41123ab475acac6eacd",
    "image-inspect-summary.json": "8e01e54331a711ce9409c340f4aab789d42e0261ef174b6eef6a967acdffd858",
    "official-release-signing.pub": OFFICIAL_PUB_PEM_SHA,
    "pyjwt-METADATA.txt": "1ea0c9f139b8c928276b3628af165955f6f764491448a6ad8f103cdcbb382da3",
    "sbom.cyclonedx.json": "160afb2ec83745ea2951b450a3301b20b5b07745b39b61094bbd895b7cc7ec9f",
    "sbom.spdx.json": "e811f0f4cdc1c9ce30c29d449d3fccd310fb86fddb6182a1ef7f3c1a814d733c",
    "security-scan-strict.json": "57306224e89e6597c5ccc15b6c3a1563b730c489ce4cc5e0f19db17027f51c9e",
    "trivy-image.json": "e77b8cd9088c1e1335cfefa7f15d203b81d196a39cb4d2ec21d3ce6e4329f593",
}
EXCEPTIONS_SHA = PINNED_PUBLIC_INPUT_SHAS["cve-exceptions.json"]
PYJWT_METADATA_SHA = PINNED_PUBLIC_INPUT_SHAS["pyjwt-METADATA.txt"]

PUBLIC_INPUTS_SUMS_FILE = "PUBLIC_INPUTS_SHA256SUMS.txt"
PUBLIC_INPUTS_SUMS_SHA = (
    "5253b0b1c06c92a2c3d41b91372a5bd80f1b4c34a443de7ab1ceef6d2c9bb898"
)

SIGNED_CEREMONY_FILES = (
    "release-manifest.json",
    "release-manifest.json.sig",
    "release-manifest.envelope.json",
)
FINAL_BUNDLE_SUMS_FILE = "SHA256SUMS.txt"


# Out-of-band trust anchors pinned after T0-approved ceremony & independent T1C verification (Stage 4).
# Any unset/drifted override MUST still fail closed in `--mode official` and `SIGNED_AND_SEALED` verification!
FINAL_BUNDLE_SUMS_SHA: str | None = None
PINNED_GOVERNANCE_ANNEX_SUMS_SHA: str | None = None
PINNED_OWNER_APPROVAL_SHA256: str | None = None
PINNED_T1C_VERIFICATION_SHA256: str | None = None
PINNED_AUTHORIZED_OWNER_IDENTITY: str | None = None
PINNED_AUTHORIZED_OPERATOR_IDENTITY: str | None = None

DEFAULT_TOOLING_DIR = _THIS_DIR
DEFAULT_BUNDLE_DIR = _THIS_DIR / "bundles" / "ed8b69c2"
DEFAULT_ANNEX_DIR = _THIS_DIR / "governance" / "ed8b69c2"
DEFAULT_STAGING_DIR = _THIS_DIR / "pre_ceremony_staging" / "ed8b69c2"

SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

FORBIDDEN_ENV = (
    "RELEASE_SIGNING_PRIVATE_KEY",
    "COSIGN_PRIVATE_KEY",
    "REGISTRY_PUSH_TOKEN",
    "REGISTRY_PUSH_PASSWORD",
    "REGISTRY_PULL_TOKEN",
    "REGISTRY_PULL_PASSWORD",
    "STAGING_SSH_PRIVATE_KEY",
    "STAGING_DEPLOY_TOKEN",
    "STAGING_DB_ROOT_PASSWORD",
    "PROD_SSH_PRIVATE_KEY",
    "PROD_DEPLOY_TOKEN",
    "PROD_DB_ROOT_PASSWORD",
    "BACKUP_ENCRYPTION_PASSPHRASE",
    "OFFSITE_STORAGE_SECRET_KEY",
    "SSH_AUTH_SOCK",
)

FORBIDDEN_PRIVATE_KEY_MARKERS = (
    b"-----BEGIN " + b"PRIVATE KEY-----",
    b"-----BEGIN OPENSSH " + b"PRIVATE KEY-----",
    b"-----BEGIN RSA " + b"PRIVATE KEY-----",
    b"-----BEGIN EC " + b"PRIVATE KEY-----",
)

ACCEPT_MANIFEST_HEADERS = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


def require(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def public_key_der_fp(pem_text: str) -> str:
    pub = serialization.load_pem_public_key(pem_text.strip().encode("ascii"))
    require(
        isinstance(pub, Ed25519PublicKey),
        "Public key is not an Ed25519 SubjectPublicKeyInfo key",
    )
    der = pub.public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return hashlib.sha256(der).hexdigest()


def check_zero_privileged_env(environ: dict[str, str] | None = None) -> list[str]:
    env_map = os.environ if environ is None else environ
    leaked = [k for k in FORBIDDEN_ENV if env_map.get(k, "").strip()]
    require(
        not leaked,
        f"Verifier invoked with forbidden privileged/secret environment variables: {leaked}",
    )
    return leaked


def verify_source_checkout(source_root: Path) -> dict[str, str]:
    require(source_root.is_dir(), f"Candidate source root not found: {source_root}")

    def git_out(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(source_root), *args],
            text=True,
        ).strip()

    head_sha = git_out("rev-parse", "HEAD")
    root_tree = git_out("rev-parse", "HEAD^{tree}")
    apps_tree = git_out("rev-parse", "HEAD:apps")
    cskh_tree = git_out("rev-parse", "HEAD:apps/crm_cskh")
    dirty_tracked = git_out("status", "--porcelain", "--untracked-files=no")

    require(
        head_sha == CANDIDATE_SHA,
        f"Candidate checkout HEAD mismatch: {head_sha} != {CANDIDATE_SHA}",
    )
    require(
        root_tree == ROOT_TREE_SHA,
        f"Candidate root tree mismatch: {root_tree} != {ROOT_TREE_SHA}",
    )
    require(
        apps_tree == APPS_TREE_SHA,
        f"Candidate apps tree mismatch: {apps_tree} != {APPS_TREE_SHA}",
    )
    require(
        cskh_tree == CSKH_TREE_SHA,
        f"Candidate apps/crm_cskh tree mismatch: {cskh_tree} != {CSKH_TREE_SHA}",
    )
    require(
        dirty_tracked == "",
        f"Candidate checkout has tracked modifications:\n{dirty_tracked}",
    )
    return {
        "head_sha": head_sha,
        "root_tree_sha": root_tree,
        "apps_tree_sha": apps_tree,
        "crm_cskh_tree_sha": cskh_tree,
    }


def _scan_no_private_keys_or_crlf(path: Path) -> None:
    raw = path.read_bytes()
    require(b"\r\n" not in raw, f"CRLF line endings forbidden in {path.name}")
    for marker in FORBIDDEN_PRIVATE_KEY_MARKERS:
        require(
            marker not in raw,
            f"Forbidden private-key marker detected inside {path.name}",
        )


def _read_and_verify_sums_file(
    bundle_dir: Path, sums_filename: str, expected_sums_sha: str
) -> dict[str, str]:
    sums_path = bundle_dir / sums_filename
    require(sums_path.is_file(), f"Missing checksum manifest: {sums_path}")
    _scan_no_private_keys_or_crlf(sums_path)
    actual_sums_sha = file_sha(sums_path)
    require(
        actual_sums_sha == expected_sums_sha,
        f"{sums_filename} SHA-256 mismatch: {actual_sums_sha} != {expected_sums_sha}",
    )

    entries: dict[str, str] = {}
    for line in sums_path.read_text(encoding="ascii").splitlines():
        require("  " in line, f"Malformed SHA256SUMS line in {sums_filename}: {line!r}")
        digest, name = line.split("  ", 1)
        require(
            bool(SHA256_HEX_RE.match(digest)),
            f"Invalid SHA-256 hex digest in {sums_filename}: {digest!r}",
        )
        require(
            "/" not in name and "\\" not in name and ".." not in name,
            f"Nested or traversal path forbidden in {sums_filename}: {name!r}",
        )
        require(name not in entries, f"Duplicate filename in {sums_filename}: {name!r}")
        entries[name] = digest

    for name, expected_digest in entries.items():
        target = bundle_dir / name
        require(
            target.is_file(), f"Missing bundle file listed in {sums_filename}: {name}"
        )
        _scan_no_private_keys_or_crlf(target)
        actual_digest = file_sha(target)
        require(
            actual_digest == expected_digest,
            f"Bundle checksum mismatch for {name}: {actual_digest} != {expected_digest}",
        )
    return entries


def _verify_pinned_9_public_inputs(
    bundle_dir: Path,
    entries: dict[str, str],
    *,
    expected_public_key_fp: str,
    environ: dict[str, str],
) -> str:
    for name, pinned_sha in PINNED_PUBLIC_INPUT_SHAS.items():
        require(name in entries, f"Missing required public input in bundle: {name}")
        expected_sha = (
            pinned_sha
            if name != "official-release-signing.pub"
            or expected_public_key_fp == OFFICIAL_FP
            else entries[name]
        )
        require(
            entries[name] == expected_sha,
            f"Pinned public input {name} drifted: {entries[name]} != {expected_sha}",
        )

    pub_pem = (bundle_dir / "official-release-signing.pub").read_text(encoding="ascii")
    pub_fp = public_key_der_fp(pub_pem)
    require(
        pub_fp == expected_public_key_fp,
        f"Bundle official-release-signing.pub fingerprint mismatch: {pub_fp} != {expected_public_key_fp}",
    )

    repo_pub = environ.get("RELEASE_SIGNING_PUBLIC_KEY", "").strip()
    if repo_pub:
        var_fp = public_key_der_fp(repo_pub)
        require(
            var_fp == expected_public_key_fp,
            f"vars.RELEASE_SIGNING_PUBLIC_KEY fingerprint mismatch: {var_fp} != {expected_public_key_fp}",
        )
    return pub_fp


def _verify_candidate_artifact_contents(
    source_root: Path, bundle_dir: Path, out_dir: Path
) -> dict[str, Any]:
    build_manifest = json.loads(
        (bundle_dir / "build-manifest.json").read_text(encoding="utf-8")
    )
    cskh_meta = build_manifest.get("apps", {}).get("crm_cskh", {})
    require(
        cskh_meta.get("source_commit_sha") == CANDIDATE_SHA,
        f"build-manifest source_commit_sha mismatch: {cskh_meta.get('source_commit_sha')!r}",
    )
    require(
        cskh_meta.get("apps_tree_sha") == APPS_TREE_SHA,
        f"build-manifest apps_tree_sha mismatch: {cskh_meta.get('apps_tree_sha')!r}",
    )
    require(
        cskh_meta.get("crm_cskh_tree_sha") == CSKH_TREE_SHA,
        f"build-manifest crm_cskh_tree_sha mismatch: {cskh_meta.get('crm_cskh_tree_sha')!r}",
    )

    inspect_summary = json.loads(
        (bundle_dir / "image-inspect-summary.json").read_text(encoding="utf-8")
    )
    require(
        inspect_summary.get("local_image_id") == IMAGE_ID,
        f"image-inspect-summary local_image_id mismatch: {inspect_summary.get('local_image_id')!r}",
    )
    reg_ver = inspect_summary.get("registry_verification", {})
    require(
        reg_ver.get("status") == "VERIFIED"
        and reg_ver.get("approved_registry_repo_digest") == IMAGE,
        f"image-inspect-summary registry_verification mismatch: {reg_ver!r}",
    )
    labels = inspect_summary.get("labels", {})
    require(
        labels.get("org.opencontainers.image.revision") == CANDIDATE_SHA,
        "image-inspect-summary label revision mismatch",
    )
    require(
        labels.get("io.cskh.apps_tree_sha") == APPS_TREE_SHA,
        "image-inspect-summary label apps_tree_sha mismatch",
    )
    require(
        labels.get("io.cskh.crm_cskh_tree_sha") == CSKH_TREE_SHA,
        "image-inspect-summary label crm_cskh_tree_sha mismatch",
    )

    source_exc = source_root / "deploy/release/cve-exceptions.json"
    require(
        file_sha(source_exc) == EXCEPTIONS_SHA,
        "Candidate source cve-exceptions.json does not match pinned EXCEPTIONS_SHA",
    )
    exc_doc = json.loads(
        (bundle_dir / "cve-exceptions.json").read_text(encoding="utf-8")
    )
    require(
        exc_doc.get("exceptions") == [],
        "cve-exceptions.json must have empty CVE exceptions list",
    )

    recomputed_scan = out_dir / "recomputed-security-scan-strict.json"
    subprocess.run(
        [
            sys.executable,
            "-B",
            str(source_root / "deploy/release/evaluate_security_scan.py"),
            "--strict",
            "--expected-image",
            IMAGE,
            "--exceptions",
            str(bundle_dir / "cve-exceptions.json"),
            "--trivy-json",
            str(bundle_dir / "trivy-image.json"),
            "--pyjwt-metadata-file",
            str(bundle_dir / "pyjwt-METADATA.txt"),
            "--out",
            str(recomputed_scan),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    scan_doc = json.loads(recomputed_scan.read_text(encoding="utf-8"))
    require(scan_doc.get("status") == "PASS", "Recomputed strict security scan != PASS")
    require(
        scan_doc.get("severity_counts", {}).get("CRITICAL") == 0,
        "Recomputed strict security scan CRITICAL count != 0",
    )
    require(
        scan_doc.get("secret_findings_count") == 0,
        "Recomputed strict security scan secret_findings_count != 0",
    )
    require(
        scan_doc.get("rejected_exceptions_count") == 0,
        "Recomputed strict security scan rejected_exceptions_count != 0",
    )

    bundled_scan = json.loads(
        (bundle_dir / "security-scan-strict.json").read_text(encoding="utf-8")
    )
    for k in (
        "gate_mode",
        "artifact_name",
        "severity_counts",
        "unique_critical_counts",
        "secret_findings_count",
        "excepted_secret_false_positives_count",
        "rejected_exceptions_count",
        "gate_failures",
        "status",
    ):
        require(
            bundled_scan.get(k) == scan_doc.get(k),
            f"Bundled security-scan-strict.json differs from recomputed evaluation on key {k!r}",
        )

    return {
        "strict_scan_status": scan_doc["status"],
        "severity_counts": scan_doc["severity_counts"],
        "secret_findings_count": scan_doc["secret_findings_count"],
    }


def _http_get_bytes(
    url: str,
    headers: dict[str, str],
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[bytes, dict[str, str]]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urlopen_fn(req, timeout=30) as resp:
        body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        return body, resp_headers


def verify_registry(
    out_dir: Path,
    *,
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any]:
    """Read-only anonymous GHCR pull verification of OCI index/manifest, config digest, and labels."""
    out_dir.mkdir(parents=True, exist_ok=True)
    token_bytes, _ = _http_get_bytes(
        "https://ghcr.io/token?service=ghcr.io&scope=repository:nobita6986/crm-cskh:pull",
        {"Accept": "application/json"},
        urlopen_fn=urlopen_fn,
    )
    token = json.loads(token_bytes.decode("utf-8")).get("token", "")
    require(bool(token), "Failed to obtain anonymous pull token from ghcr.io")
    auth_hdr = {"Authorization": f"Bearer {token}"}

    top_bytes, _ = _http_get_bytes(
        f"https://ghcr.io/v2/nobita6986/crm-cskh/manifests/{IMAGE_MANIFEST_SHA}",
        {**auth_hdr, "Accept": ACCEPT_MANIFEST_HEADERS},
        urlopen_fn=urlopen_fn,
    )
    actual_top_sha = "sha256:" + hashlib.sha256(top_bytes).hexdigest()
    require(
        actual_top_sha == IMAGE_MANIFEST_SHA,
        f"GHCR top-level manifest digest mismatch: {actual_top_sha} != {IMAGE_MANIFEST_SHA}",
    )
    (out_dir / "ghcr-top-manifest.json").write_bytes(top_bytes)
    top_doc = json.loads(top_bytes.decode("utf-8"))

    if isinstance(top_doc.get("manifests"), list):
        amd64_entries = [
            m
            for m in top_doc["manifests"]
            if m.get("platform", {}).get("os") == "linux"
            and m.get("platform", {}).get("architecture") == "amd64"
        ]
        require(
            len(amd64_entries) == 1,
            f"Expected exactly 1 linux/amd64 platform manifest in OCI index, found {len(amd64_entries)}",
        )
        plat_digest = str(amd64_entries[0]["digest"])
        plat_bytes, _ = _http_get_bytes(
            f"https://ghcr.io/v2/nobita6986/crm-cskh/manifests/{plat_digest}",
            {
                **auth_hdr,
                "Accept": "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json",
            },
            urlopen_fn=urlopen_fn,
        )
        actual_plat_sha = "sha256:" + hashlib.sha256(plat_bytes).hexdigest()
        require(
            actual_plat_sha == plat_digest,
            f"GHCR linux/amd64 manifest digest mismatch: {actual_plat_sha} != {plat_digest}",
        )
        (out_dir / "ghcr-linux-amd64-manifest.json").write_bytes(plat_bytes)
        img_manifest = json.loads(plat_bytes.decode("utf-8"))
    else:
        plat_digest = IMAGE_MANIFEST_SHA
        img_manifest = top_doc

    cfg_digest = str(img_manifest.get("config", {}).get("digest") or "")
    require(
        cfg_digest == IMAGE_ID,
        f"Registry OCI config digest mismatch: {cfg_digest!r} != {IMAGE_ID!r}",
    )

    cfg_bytes, _ = _http_get_bytes(
        f"https://ghcr.io/v2/nobita6986/crm-cskh/blobs/{cfg_digest}",
        {**auth_hdr, "Accept": "application/vnd.oci.image.config.v1+json"},
        urlopen_fn=urlopen_fn,
    )
    actual_cfg_sha = "sha256:" + hashlib.sha256(cfg_bytes).hexdigest()
    require(
        actual_cfg_sha == IMAGE_ID,
        f"GHCR OCI config blob SHA-256 mismatch: {actual_cfg_sha} != {IMAGE_ID}",
    )
    (out_dir / "ghcr-oci-config.json").write_bytes(cfg_bytes)
    cfg_doc = json.loads(cfg_bytes.decode("utf-8"))
    labels = cfg_doc.get("config", {}).get("Labels") or {}
    require(
        labels.get("org.opencontainers.image.revision") == CANDIDATE_SHA,
        f"GHCR OCI config revision label mismatch: {labels.get('org.opencontainers.image.revision')!r}",
    )
    require(
        labels.get("io.cskh.apps_tree_sha") == APPS_TREE_SHA,
        f"GHCR OCI config apps_tree_sha label mismatch: {labels.get('io.cskh.apps_tree_sha')!r}",
    )
    require(
        labels.get("io.cskh.crm_cskh_tree_sha") == CSKH_TREE_SHA,
        f"GHCR OCI config crm_cskh_tree_sha label mismatch: {labels.get('io.cskh.crm_cskh_tree_sha')!r}",
    )

    return {
        "status": "VERIFIED",
        "image": IMAGE,
        "top_manifest_digest": actual_top_sha,
        "platform_manifest_digest": plat_digest,
        "oci_config_digest": actual_cfg_sha,
        "labels": {
            "org.opencontainers.image.revision": labels[
                "org.opencontainers.image.revision"
            ],
            "io.cskh.apps_tree_sha": labels["io.cskh.apps_tree_sha"],
            "io.cskh.crm_cskh_tree_sha": labels["io.cskh.crm_cskh_tree_sha"],
        },
    }


def _validate_signed_manifest_and_envelope(
    *,
    source_root: Path,
    bundle_dir: Path,
    pub_fp: str,
) -> dict[str, Any]:
    """Verifies signed core bundle manifest fields, envelope consistency, and canonical Ed25519 signature."""
    sig_b64 = (
        (bundle_dir / "release-manifest.json.sig").read_text(encoding="ascii").strip()
    )
    require(bool(sig_b64), "Empty release-manifest.json.sig")
    raw_sig = base64.b64decode(sig_b64.encode("ascii"), validate=True)
    require(
        len(raw_sig) == 64,
        f"Ed25519 signature must be exact 64 bytes, got {len(raw_sig)}",
    )
    require(
        raw_sig != bytes(64),
        "Placeholder all-zero Ed25519 signature rejected",
    )

    manifest_path = bundle_dir / "release-manifest.json"
    manifest_bytes = manifest_path.read_bytes()
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    manifest_doc = json.loads(manifest_bytes.decode("utf-8"))

    require(
        manifest_doc.get("schema_version") == "cskh-p4-release-manifest-v1",
        "Unexpected release-manifest schema_version",
    )
    require(
        manifest_doc.get("release_id") == PROPOSED_RELEASE_ID,
        f"Manifest release_id mismatch: {manifest_doc.get('release_id')!r} != {PROPOSED_RELEASE_ID!r}",
    )
    require(
        manifest_doc.get("previous_release_id") is None,
        f"Manifest previous_release_id must be null, got {manifest_doc.get('previous_release_id')!r}",
    )
    require(
        manifest_doc.get("environment_scope") == "production_candidate",
        f"Manifest environment_scope mismatch: {manifest_doc.get('environment_scope')!r}",
    )
    require(
        manifest_doc.get("git_sha") == CANDIDATE_SHA,
        f"Manifest git_sha mismatch: {manifest_doc.get('git_sha')!r}",
    )
    require(
        manifest_doc.get("apps_tree_sha") == APPS_TREE_SHA,
        "Manifest apps_tree_sha mismatch",
    )
    require(
        manifest_doc.get("crm_cskh_tree_sha") == CSKH_TREE_SHA,
        "Manifest crm_cskh_tree_sha mismatch",
    )
    require(
        manifest_doc.get("image") == IMAGE,
        f"Manifest image digest mismatch: {manifest_doc.get('image')!r}",
    )
    require(
        manifest_doc.get("image_id") == IMAGE_ID,
        f"Manifest image_id mismatch: {manifest_doc.get('image_id')!r}",
    )
    require(
        manifest_doc.get("migration_revision") == EXPECTED_MIGRATION_REVISION,
        "Manifest migration_revision mismatch",
    )
    require(
        manifest_doc.get("kpi_formula_version") == EXPECTED_KPI_VERSION,
        "Manifest kpi_formula_version mismatch",
    )
    require(
        manifest_doc.get("build_url") == CANDIDATE_BUILD_RUN_URL
        and manifest_doc.get("test_report_url") == CANDIDATE_BUILD_RUN_URL,
        "Manifest build_url / test_report_url mismatch",
    )

    art_hashes = manifest_doc.get("artifacts", {})
    expected_art_map = {
        "build_manifest_sha256": PINNED_PUBLIC_INPUT_SHAS["build-manifest.json"],
        "image_inspect_summary_sha256": PINNED_PUBLIC_INPUT_SHAS[
            "image-inspect-summary.json"
        ],
        "sbom_cyclonedx_sha256": PINNED_PUBLIC_INPUT_SHAS["sbom.cyclonedx.json"],
        "sbom_spdx_sha256": PINNED_PUBLIC_INPUT_SHAS["sbom.spdx.json"],
        "security_scan_sha256": PINNED_PUBLIC_INPUT_SHAS["security-scan-strict.json"],
        "cve_exceptions_sha256": PINNED_PUBLIC_INPUT_SHAS["cve-exceptions.json"],
    }
    for k, exp_h in expected_art_map.items():
        require(
            art_hashes.get(k) == exp_h,
            f"Manifest artifacts.{k} mismatch: {art_hashes.get(k)!r} != {exp_h!r}",
        )

    envelope_path = bundle_dir / "release-manifest.envelope.json"
    envelope_sha = file_sha(envelope_path)
    envelope = json.loads(envelope_path.read_text(encoding="utf-8"))
    require(
        envelope.get("schema_version") == "cskh-p4-signed-manifest-envelope-v1"
        and envelope.get("signature_algorithm") == "ed25519"
        and envelope.get("payload_sha256") == manifest_sha
        and envelope.get("public_key_fingerprint_sha256") == pub_fp
        and envelope.get("signature_base64") == sig_b64
        and public_key_der_fp(str(envelope.get("public_key_pem") or "")) == pub_fp,
        "Signed manifest envelope consistency verification failed",
    )

    pub_obj = serialization.load_pem_public_key(
        (bundle_dir / "official-release-signing.pub").read_bytes()
    )
    assert isinstance(pub_obj, Ed25519PublicKey)
    pub_obj.verify(raw_sig, manifest_bytes)

    verify_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(source_root / "deploy/release/release_manifest.py"),
            "verify",
            "--manifest",
            str(manifest_path),
            "--sig",
            str(bundle_dir / "release-manifest.json.sig"),
            "--public-key-file",
            str(bundle_dir / "official-release-signing.pub"),
            "--lock",
            str(source_root / "deploy/images/release-lock.json"),
            "--expected-image",
            IMAGE,
            "--expected-scope",
            "production_candidate",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    require(
        verify_proc.returncode == 0,
        f"release_manifest.py verify failed (rc={verify_proc.returncode}): "
        f"{verify_proc.stderr.strip() or verify_proc.stdout.strip()}",
    )

    return {
        "manifest_doc": manifest_doc,
        "envelope": envelope,
        "manifest_sha": manifest_sha,
        "signature_sha": file_sha(bundle_dir / "release-manifest.json.sig"),
        "envelope_sha": envelope_sha,
    }


def _verify_core_bundle_12_and_signature(
    *,
    source_root: Path,
    bundle_dir: Path,
    expected_sums_sha: str,
    expected_public_key_fp: str,
    environ: dict[str, str],
) -> dict[str, Any]:
    """Verifies the 12-file sealed core bundle SHA256SUMS.txt, 9 pinned inputs, and Ed25519 signature."""
    entries = _read_and_verify_sums_file(
        bundle_dir, FINAL_BUNDLE_SUMS_FILE, expected_sums_sha
    )
    expected_12 = {*PINNED_PUBLIC_INPUT_SHAS.keys(), *SIGNED_CEREMONY_FILES}
    require(
        set(entries.keys()) == expected_12,
        f"Official core bundle SHA256SUMS.txt must list exact 12 files, got {sorted(entries.keys())}",
    )
    actual_files = sorted(
        p.name
        for p in bundle_dir.iterdir()
        if p.is_file()
        and p.name not in (FINAL_BUNDLE_SUMS_FILE, PUBLIC_INPUTS_SUMS_FILE)
    )
    require(
        actual_files == sorted(expected_12),
        f"Official core bundle directory must contain exact 12 verified files, got {actual_files}",
    )
    pub_fp = _verify_pinned_9_public_inputs(
        bundle_dir,
        entries,
        expected_public_key_fp=expected_public_key_fp,
        environ=environ,
    )
    sig_res = _validate_signed_manifest_and_envelope(
        source_root=source_root,
        bundle_dir=bundle_dir,
        pub_fp=pub_fp,
    )
    return {
        "entries": entries,
        "pub_fp": pub_fp,
        **sig_res,
    }


def verify_public_inputs(
    source_root: Path,
    bundle_dir: Path,
    out_dir: Path,
    *,
    tooling_dir: Path = DEFAULT_TOOLING_DIR,
    staging_dir: Path = DEFAULT_STAGING_DIR,
    annex_dir: Path = DEFAULT_ANNEX_DIR,
    environ: dict[str, str] | None = None,
    do_verify_registry: bool = False,
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any]:
    """Validates public inputs, pre-ceremony staging dossier, and Stage 3 unanchored ceremony bundle."""
    env_map = dict(os.environ if environ is None else environ)
    check_zero_privileged_env(env_map)
    out_dir.mkdir(parents=True, exist_ok=True)

    expected_art_map = {
        "build_manifest_sha256": PINNED_PUBLIC_INPUT_SHAS["build-manifest.json"],
        "image_inspect_summary_sha256": PINNED_PUBLIC_INPUT_SHAS[
            "image-inspect-summary.json"
        ],
        "sbom_cyclonedx_sha256": PINNED_PUBLIC_INPUT_SHAS["sbom.cyclonedx.json"],
        "sbom_spdx_sha256": PINNED_PUBLIC_INPUT_SHAS["sbom.spdx.json"],
        "security_scan_sha256": PINNED_PUBLIC_INPUT_SHAS["security-scan-strict.json"],
        "cve_exceptions_sha256": PINNED_PUBLIC_INPUT_SHAS["cve-exceptions.json"],
    }

    git_state = verify_source_checkout(source_root)
    pol_check = validate_policy_metadata_and_amendment(
        source_root=source_root,
        tooling_dir=tooling_dir,
        expected=CANDIDATE_BINDING,
        expected_release_id=PROPOSED_RELEASE_ID,
        expected_migration_revision=EXPECTED_MIGRATION_REVISION,
        expected_kpi_version=EXPECTED_KPI_VERSION,
        expected_build_url=CANDIDATE_BUILD_RUN_URL,
        expected_public_inputs_sums_sha=PUBLIC_INPUTS_SUMS_SHA,
        mode="public-inputs",
    )
    pol_doc = pol_check["policy_doc"]
    policy_status = str(pol_doc.get("status") or "")
    staging_state = pol_doc.get("pre_ceremony_staging_state")
    require(
        isinstance(staging_state, dict)
        and staging_state.get("staged_files_present") is True,
        "policy_metadata must declare the pre-ceremony staging dossier",
    )
    staging_report = validate_pre_ceremony_staging_dossier(
        tooling_dir=tooling_dir,
        staging_dir=staging_dir,
        expected=CANDIDATE_BINDING,
        expected_release_id=PROPOSED_RELEASE_ID,
        expected_migration_revision=EXPECTED_MIGRATION_REVISION,
        expected_kpi_version=EXPECTED_KPI_VERSION,
        expected_build_url=CANDIDATE_BUILD_RUN_URL,
        expected_manifest_artifacts=expected_art_map,
    )
    staging_phase = staging_report["staging_phase"]
    require(
        staging_state.get("staging_phase") == staging_phase,
        "policy_metadata.staging_phase does not match the staged dossier",
    )
    if staging_phase == STAGE_1_PHASE:
        require(
            policy_status == "INPUTS_VALIDATED_NOT_SIGNED"
            and all(
                staging_state.get(name) is False
                for name in (
                    "deploy_to_staging",
                    "owner_decision_issued",
                    "human_role_confirmation_issued",
                    "key_access_authorized_now",
                    "signing_authorized_now",
                    "authority_anchors_self_asserted",
                )
            ),
            "Stage 1 policy_metadata must keep approval, key access, signing, and staging authority false",
        )
    if policy_status in (STAGE_3_UNANCHORED_STATUS, "SIGNED_AND_SEALED"):
        require(
            staging_phase == STAGE_2_PHASE,
            "Signed policy requires a Stage 2 pre-ceremony dossier",
        )

    entries = _read_and_verify_sums_file(
        bundle_dir, PUBLIC_INPUTS_SUMS_FILE, PUBLIC_INPUTS_SUMS_SHA
    )
    require(
        set(entries.keys()) == set(PINNED_PUBLIC_INPUT_SHAS.keys()),
        f"{PUBLIC_INPUTS_SUMS_FILE} must list exact 9 public inputs, got {sorted(entries.keys())}",
    )

    actual_files = sorted(p.name for p in bundle_dir.iterdir() if p.is_file())
    allowed_unsigned = sorted(
        [*PINNED_PUBLIC_INPUT_SHAS.keys(), PUBLIC_INPUTS_SUMS_FILE]
    )
    allowed_post_ceremony = sorted(
        [
            *PINNED_PUBLIC_INPUT_SHAS.keys(),
            PUBLIC_INPUTS_SUMS_FILE,
            *SIGNED_CEREMONY_FILES,
            FINAL_BUNDLE_SUMS_FILE,
        ]
    )
    allowed_files = (
        allowed_unsigned
        if policy_status == "INPUTS_VALIDATED_NOT_SIGNED"
        else allowed_post_ceremony
    )
    require(
        actual_files == allowed_files,
        f"{policy_status} bundle directory contains unexpected/placeholder files: {actual_files}",
    )

    pub_fp = _verify_pinned_9_public_inputs(
        bundle_dir,
        entries,
        expected_public_key_fp=OFFICIAL_FP,
        environ=env_map,
    )
    scan_summary = _verify_candidate_artifact_contents(source_root, bundle_dir, out_dir)

    # Dry-run unsigned manifest generation in a scratch temp dir (never touches keys or repo!)
    with tempfile.TemporaryDirectory() as tmp:
        dry_manifest_path = Path(tmp) / "dryrun-unsigned-release-manifest.json"
        subprocess.run(
            [
                sys.executable,
                "-B",
                str(source_root / "deploy/release/release_manifest.py"),
                "generate",
                "--release-id",
                PROPOSED_RELEASE_ID,
                "--previous-release-id",
                PROPOSED_PREVIOUS_RELEASE_ID_INPUT,
                "--environment-scope",
                "production_candidate",
                "--lock",
                str(source_root / "deploy/images/release-lock.json"),
                "--build-manifest",
                str(bundle_dir / "build-manifest.json"),
                "--image-inspect",
                str(bundle_dir / "image-inspect-summary.json"),
                "--sbom-cyclonedx",
                str(bundle_dir / "sbom.cyclonedx.json"),
                "--sbom-spdx",
                str(bundle_dir / "sbom.spdx.json"),
                "--security-scan",
                str(bundle_dir / "security-scan-strict.json"),
                "--exceptions",
                str(bundle_dir / "cve-exceptions.json"),
                "--build-url",
                CANDIDATE_BUILD_RUN_URL,
                "--test-report-url",
                CANDIDATE_BUILD_RUN_URL,
                "--out",
                str(dry_manifest_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        dry_doc = json.loads(dry_manifest_path.read_text(encoding="utf-8"))
        require(
            dry_doc.get("git_sha") == CANDIDATE_SHA, "Dry-run manifest git_sha mismatch"
        )
        require(dry_doc.get("image") == IMAGE, "Dry-run manifest image mismatch")
        require(
            dry_doc.get("image_id") == IMAGE_ID, "Dry-run manifest image_id mismatch"
        )
        require(
            dry_doc.get("release_id") == PROPOSED_RELEASE_ID,
            "Dry-run manifest release_id mismatch",
        )
        require(
            dry_doc.get("previous_release_id") is None,
            "Dry-run manifest previous_release_id must be null",
        )
        require(
            dry_doc.get("migration_revision") == EXPECTED_MIGRATION_REVISION,
            "Dry-run manifest migration_revision mismatch",
        )
        require(
            dry_doc.get("kpi_formula_version") == EXPECTED_KPI_VERSION,
            "Dry-run manifest kpi_formula_version mismatch",
        )

    reg_report: dict[str, Any] = {"status": "SKIPPED"}
    if do_verify_registry:
        reg_report = verify_registry(out_dir / "registry", urlopen_fn=urlopen_fn)

    stage3_report: dict[str, Any] | None = None
    gov_report: dict[str, Any] | None = None
    final_sums_path = bundle_dir / FINAL_BUNDLE_SUMS_FILE
    rel_meta = pol_doc["proposed_release_metadata"]
    if policy_status in (STAGE_3_UNANCHORED_STATUS, "SIGNED_AND_SEALED"):
        require(
            actual_files == allowed_post_ceremony and final_sums_path.is_file(),
            f"{policy_status} policy_metadata requires exact 12-file sealed core bundle and SHA256SUMS.txt",
        )
        if policy_status == STAGE_3_UNANCHORED_STATUS:
            actual_core_sums_sha = file_sha(final_sums_path)
        else:
            require(
                bool(
                    FINAL_BUNDLE_SUMS_SHA and SHA256_HEX_RE.match(FINAL_BUNDLE_SUMS_SHA)
                ),
                "Official bundle verification failed closed: FINAL_BUNDLE_SUMS_SHA is unset",
            )
            assert FINAL_BUNDLE_SUMS_SHA is not None
            actual_core_sums_sha = FINAL_BUNDLE_SUMS_SHA

        core_res = _verify_core_bundle_12_and_signature(
            source_root=source_root,
            bundle_dir=bundle_dir,
            expected_sums_sha=actual_core_sums_sha,
            expected_public_key_fp=OFFICIAL_FP,
            environ=env_map,
        )
        sig_res = core_res
        if staging_dir.is_dir():
            st_manifest = staging_dir / "release-manifest.json"
            require(
                st_manifest.is_file()
                and file_sha(st_manifest) == sig_res["manifest_sha"],
                "Core bundle release-manifest.json drifted from Stage 2 unsigned manifest",
            )
        if policy_status == STAGE_3_UNANCHORED_STATUS:
            stage3_report = validate_stage3_unanchored_ceremony(
                tooling_dir=tooling_dir,
                annex_dir=annex_dir,
                staging_dir=staging_dir,
                expected=CANDIDATE_BINDING,
                expected_release_id=PROPOSED_RELEASE_ID,
                expected_core_bundle_sums_sha=actual_core_sums_sha,
                manifest_doc=sig_res["manifest_doc"],
                envelope_doc=sig_res["envelope"],
                manifest_sha=sig_res["manifest_sha"],
                signature_sha=sig_res["signature_sha"],
                envelope_sha=sig_res["envelope_sha"],
            )
        else:
            anchors = GovernanceTrustAnchors(
                governance_annex_sums_sha256=PINNED_GOVERNANCE_ANNEX_SUMS_SHA,
                owner_approval_sha256=PINNED_OWNER_APPROVAL_SHA256,
                t1c_verification_sha256=PINNED_T1C_VERIFICATION_SHA256,
                authorized_owner_identity=PINNED_AUTHORIZED_OWNER_IDENTITY,
                authorized_operator_identity=PINNED_AUTHORIZED_OPERATOR_IDENTITY,
            )
            gov_report = verify_official_governance_and_ceremony(
                source_root=source_root,
                tooling_dir=tooling_dir,
                annex_dir=annex_dir,
                expected=CANDIDATE_BINDING,
                expected_release_id=PROPOSED_RELEASE_ID,
                expected_migration_revision=EXPECTED_MIGRATION_REVISION,
                expected_kpi_version=EXPECTED_KPI_VERSION,
                expected_build_url=CANDIDATE_BUILD_RUN_URL,
                expected_public_inputs_sums_sha=PUBLIC_INPUTS_SUMS_SHA,
                expected_core_bundle_sums_sha=actual_core_sums_sha,
                manifest_doc=sig_res["manifest_doc"],
                envelope_doc=sig_res["envelope"],
                manifest_sha=sig_res["manifest_sha"],
                signature_sha=sig_res["signature_sha"],
                envelope_sha=sig_res["envelope_sha"],
                anchors=anchors,
            )

    if gov_report is not None:
        report_status = "SIGNED_AND_SEALED"
    elif stage3_report is not None:
        report_status = STAGE_3_UNANCHORED_STATUS
    else:
        report_status = "INPUTS_VALIDATED_NOT_SIGNED"

    report = {
        "schema_version": "cskh-p4-offline-signing-verification-v2",
        "mode": "public-inputs",
        "status": report_status,
        "signed": gov_report is not None or stage3_report is not None,
        "official_signature_verified": gov_report is not None,
        "trust_anchors_pinned": gov_report is not None,
        "deploy_to_staging": False,
        "verified_at_utc": datetime.now(timezone.utc).isoformat(),
        "candidate_git_sha": CANDIDATE_SHA,
        "git_trees": git_state,
        "image": IMAGE,
        "image_id": IMAGE_ID,
        "official_public_key_der_spki_sha256": pub_fp,
        "proposed_release_id": PROPOSED_RELEASE_ID,
        "proposed_release_id_status": str(rel_meta["release_id_status"]),
        "proposed_previous_release_id": None,
        "proposed_previous_release_id_status": str(
            rel_meta["previous_release_id_status"]
        ),
        "adr_amendment": pol_check["amendment"],
        "policy_metadata_sha256": pol_check["policy_metadata_sha256"],
        "public_inputs_verified": len(entries),
        "public_inputs_sums_sha256": PUBLIC_INPUTS_SUMS_SHA,
        "security_scan": scan_summary,
        "pre_ceremony_staging_precheck": staging_report,
        "stage3_ceremony_precheck": stage3_report,
        "governance_and_ceremony": gov_report,
        "registry": reg_report,
        "g04_status_changed": False,
        "g23_verdict": "NO-GO",
    }
    (out_dir / "public-inputs-verification-report.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    return report


def verify_official_bundle(
    source_root: Path,
    bundle_dir: Path,
    out_dir: Path,
    *,
    tooling_dir: Path = DEFAULT_TOOLING_DIR,
    annex_dir: Path = DEFAULT_ANNEX_DIR,
    environ: dict[str, str] | None = None,
    do_verify_registry: bool = False,
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
    eval_now: datetime | None = None,
    _expected_bundle_sums_sha: str | None = FINAL_BUNDLE_SUMS_SHA,
    _expected_public_key_fp: str = OFFICIAL_FP,
    _governance_anchors: GovernanceTrustAnchors | None = None,
) -> dict[str, Any]:
    """Fail-closed verifier for the final 12-file Ed25519-signed bundle + 4-file governance annex."""
    env_map = dict(os.environ if environ is None else environ)
    check_zero_privileged_env(env_map)
    out_dir.mkdir(parents=True, exist_ok=True)

    require(
        bool(
            _expected_bundle_sums_sha and SHA256_HEX_RE.match(_expected_bundle_sums_sha)
        ),
        "Official bundle verification failed closed: FINAL_BUNDLE_SUMS_SHA is unset "
        "(candidate ed8b69c2 has NOT been signed yet)",
    )
    assert _expected_bundle_sums_sha is not None

    for req_name in (*PINNED_PUBLIC_INPUT_SHAS.keys(), *SIGNED_CEREMONY_FILES):
        p = bundle_dir / req_name
        require(
            p.is_file() and p.stat().st_size > 0,
            f"Missing or empty required ceremony file: {req_name}",
        )

    git_state = verify_source_checkout(source_root)
    core_res = _verify_core_bundle_12_and_signature(
        source_root=source_root,
        bundle_dir=bundle_dir,
        expected_sums_sha=_expected_bundle_sums_sha,
        expected_public_key_fp=_expected_public_key_fp,
        environ=env_map,
    )
    entries = core_res["entries"]
    pub_fp = core_res["pub_fp"]
    scan_summary = _verify_candidate_artifact_contents(source_root, bundle_dir, out_dir)
    manifest_doc = core_res["manifest_doc"]
    manifest_sha = core_res["manifest_sha"]
    envelope = core_res["envelope"]
    envelope_sha = core_res["envelope_sha"]
    signature_sha = core_res["signature_sha"]

    effective_anchors = _governance_anchors or GovernanceTrustAnchors(
        governance_annex_sums_sha256=PINNED_GOVERNANCE_ANNEX_SUMS_SHA,
        owner_approval_sha256=PINNED_OWNER_APPROVAL_SHA256,
        t1c_verification_sha256=PINNED_T1C_VERIFICATION_SHA256,
        authorized_owner_identity=PINNED_AUTHORIZED_OWNER_IDENTITY,
        authorized_operator_identity=PINNED_AUTHORIZED_OPERATOR_IDENTITY,
    )
    effective_binding = CandidateBinding(
        source_commit_sha=CANDIDATE_SHA,
        root_tree_sha=ROOT_TREE_SHA,
        apps_tree_sha=APPS_TREE_SHA,
        crm_cskh_tree_sha=CSKH_TREE_SHA,
        image=IMAGE,
        oci_config_image_id=IMAGE_ID,
        key_id=EXPECTED_KEY_ID,
        official_public_key_der_spki_sha256=_expected_public_key_fp,
        official_public_key_pem_sha256=entries["official-release-signing.pub"],
    )
    gov_report = verify_official_governance_and_ceremony(
        source_root=source_root,
        tooling_dir=tooling_dir,
        annex_dir=annex_dir,
        expected=effective_binding,
        expected_release_id=PROPOSED_RELEASE_ID,
        expected_migration_revision=EXPECTED_MIGRATION_REVISION,
        expected_kpi_version=EXPECTED_KPI_VERSION,
        expected_build_url=CANDIDATE_BUILD_RUN_URL,
        expected_public_inputs_sums_sha=(
            PUBLIC_INPUTS_SUMS_SHA
            if _expected_public_key_fp == OFFICIAL_FP
            else json.loads(
                (tooling_dir / "policy_metadata.json").read_text(encoding="utf-8")
            )["bundle_state"]["public_inputs_sums_sha256"]
        ),
        expected_core_bundle_sums_sha=_expected_bundle_sums_sha,
        manifest_doc=manifest_doc,
        envelope_doc=envelope,
        manifest_sha=manifest_sha,
        signature_sha=signature_sha,
        envelope_sha=envelope_sha,
        anchors=effective_anchors,
        eval_now=eval_now,
    )

    reg_report: dict[str, Any] = {"status": "SKIPPED"}
    if do_verify_registry:
        reg_report = verify_registry(out_dir / "registry", urlopen_fn=urlopen_fn)

    report = {
        "schema_version": "cskh-p4-offline-signing-verification-v2",
        "mode": "official",
        "status": "PASS",
        "signed": True,
        "official_signature_verified": True,
        "deploy_to_staging": False,
        "verified_at_utc": datetime.now(timezone.utc).isoformat(),
        "candidate_git_sha": CANDIDATE_SHA,
        "git_trees": git_state,
        "image": IMAGE,
        "image_id": IMAGE_ID,
        "release_id": manifest_doc["release_id"],
        "previous_release_id": manifest_doc["previous_release_id"],
        "key_id": EXPECTED_KEY_ID,
        "official_public_key_der_spki_sha256": pub_fp,
        "manifest_sha256": manifest_sha,
        "signature_sha256": file_sha(bundle_dir / "release-manifest.json.sig"),
        "envelope_sha256": envelope_sha,
        "bundle_sums_sha256": _expected_bundle_sums_sha,
        "bundle_files_verified": len(entries),
        "governance_and_ceremony": gov_report,
        "security_scan": scan_summary,
        "registry": reg_report,
        "g23_verdict": "NO-GO",
    }
    (out_dir / "official-bundle-verification-report.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only offline-signing verifier for candidate d99c0bfb / ed8b69c2."
    )
    parser.add_argument(
        "--mode",
        choices=("official", "public-inputs"),
        default="official",
        help="Verification mode: 'official' (default, fails closed unless signed & T1C-anchored) or 'public-inputs'.",
    )
    parser.add_argument(
        "--source-root",
        type=Path,
        required=True,
        help="Clean git checkout of candidate SHA d99c0bfbbccc1b2f0dc751660e611e9e9b2a7ee8.",
    )
    parser.add_argument(
        "--bundle-dir",
        type=Path,
        default=DEFAULT_BUNDLE_DIR,
        help="Path to candidate bundle directory (default: deploy/release/offline_signing/bundles/ed8b69c2).",
    )
    parser.add_argument(
        "--annex-dir",
        type=Path,
        default=DEFAULT_ANNEX_DIR,
        help="Path to governance annex directory (default: deploy/release/offline_signing/governance/ed8b69c2).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        required=True,
        help="Directory for verification report outputs.",
    )
    parser.add_argument(
        "--verify-registry",
        action="store_true",
        help="Perform anonymous read-only GHCR manifest, config blob, and label verification.",
    )
    args = parser.parse_args()

    try:
        if args.mode == "public-inputs":
            report = verify_public_inputs(
                args.source_root.resolve(),
                args.bundle_dir.resolve(),
                args.out_dir.resolve(),
                do_verify_registry=args.verify_registry,
            )
        else:
            report = verify_official_bundle(
                args.source_root.resolve(),
                args.bundle_dir.resolve(),
                args.out_dir.resolve(),
                annex_dir=args.annex_dir.resolve(),
                do_verify_registry=args.verify_registry,
            )
    except Exception as exc:
        err_payload = {
            "mode": args.mode,
            "status": "FAIL",
            "error": str(exc),
        }
        print(json.dumps(err_payload, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
