#!/usr/bin/env python3
"""Fail-closed governance, pre-signing dossier, template, and ceremony provenance verifier for candidate ed8b69c2.

Enforces for integrated branch candidate d99c0bfb / ghcr.io/nobita6986/crm-cskh@sha256:ed8b69c2...:
1. Strict candidate-scoped binding (source_commit_sha, root/apps/crm_cskh tree SHAs, GHCR digest,
   OCI config ImageID, official Ed25519 public key fingerprint, deploy_to_staging=false).
2. Proposed release metadata validation in preparation mode (`release_id = crm-cskh-20261207-001`
   and `previous_release_id = null` explicitly recorded as `PROPOSED` with 3-layer factual basis)
   and locked approval enforcement in `official` mode (`APPROVED_AND_LOCKED`).
3. Two-stage pre-ceremony staging validation (`pre_ceremony_staging/ed8b69c2/`):
   - Stage 1 (`STAGE_1_PRE_SIGNING_DOSSIER_AND_TEMPLATES`): validates `pre-ceremony-dossier.json`,
     unsigned `release-manifest.json`, `owner-offline-signing-approval.template.json`, and
     `custody-and-operator-acceptance.template.json`, ensuring templates remain unexecuted (`is_unexecuted_template=true`,
     `human_acceptance_confirmed=false`, `key_access_authorized_now=false`, `signing_authorized_now=false`).
   - Stage 2 (`STAGE_2_POPULATED_PRE_CEREMONY`): validates populated `owner-offline-signing-approval.json`
     and `custody-and-operator-acceptance.json` prior to T1C trust-anchor pinning.
4. Anti-self-anchoring 3-party separation in `--mode official` (Owner/T0 pre-signing approval,
   Custodian/Operator role confirmation & ceremony receipt, and independent T1C verification
   pinned out-of-band in code).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any

SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
ISO_UTC_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|\+00:00)$"
)
CONCRETE_IDENTITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{2,127}$")

ADR_AMENDMENT_DOC_ID = "P4-ADR-03-AMENDMENT-ED8B69C2"
ADR_AMENDMENT_FILENAME = "P4-ADR-03-AMENDMENT-ED8B69C2-PROPOSAL.md"
NORMATIVE_ADR_RELPATH = "docs/p4/P4-ADR-03-ci-registry-and-promotion.md"

POLICY_METADATA_SCHEMA = "cskh-p4-offline-signing-prep-metadata-v2"
PRE_CEREMONY_DOSSIER_SCHEMA = "cskh-p4-offline-pre-ceremony-staging-dossier-v2"
OWNER_TEMPLATE_SCHEMA = "cskh-p4-offline-signing-owner-approval-template-v1"
CUSTODY_TEMPLATE_SCHEMA = "cskh-p4-offline-signing-custody-acceptance-template-v1"
OWNER_APPROVAL_SCHEMA = "cskh-p4-offline-signing-owner-approval-v1"
CUSTODY_ACCEPTANCE_SCHEMA = "cskh-p4-offline-signing-custody-acceptance-v1"
CEREMONY_RECEIPT_SCHEMA = "cskh-p4-offline-signing-ceremony-receipt-v1"
T1C_VERIFICATION_SCHEMA = "cskh-p4-offline-signing-t1c-verification-v1"

STAGE_1_PHASE = "STAGE_1_PRE_SIGNING_DOSSIER_AND_TEMPLATES"
STAGE_2_PHASE = "STAGE_2_POPULATED_PRE_CEREMONY"
STAGE_3_UNANCHORED_STATUS = "CEREMONY_EXECUTED_AWAITING_T1C_POST_VERIFICATION"
STAGE_3_POLICY_APPROVAL_STATUS = (
    "PRE_CEREMONY_APPROVED_BY_T0_AWAITING_T1C_POST_VERIFICATION"
)

OWNER_TEMPLATE_FILE = "owner-offline-signing-approval.template.json"
CUSTODY_TEMPLATE_FILE = "custody-and-operator-acceptance.template.json"
OWNER_APPROVAL_FILE = "owner-offline-signing-approval.json"
CUSTODY_ACCEPTANCE_FILE = "custody-and-operator-acceptance.json"
CEREMONY_RECEIPT_FILE = "ceremony-execution-receipt.json"
T1C_VERIFICATION_FILE = "t1c-independent-ceremony-verification.json"
GOVERNANCE_ANNEX_SUMS_FILE = "GOVERNANCE_ANNEX_SHA256SUMS.txt"

GOVERNANCE_ANNEX_JSON_FILES = (
    OWNER_APPROVAL_FILE,
    CUSTODY_ACCEPTANCE_FILE,
    CEREMONY_RECEIPT_FILE,
    T1C_VERIFICATION_FILE,
)

STAGE_1_STAGING_FILES = (
    "pre-ceremony-dossier.json",
    "release-manifest.json",
    OWNER_TEMPLATE_FILE,
    CUSTODY_TEMPLATE_FILE,
)

STAGE_2_STAGING_FILES = (
    "pre-ceremony-dossier.json",
    "release-manifest.json",
    OWNER_APPROVAL_FILE,
    CUSTODY_ACCEPTANCE_FILE,
)

ALLOWED_CUSTODY_MODES = (
    "independent_owner_offline_backup_verified",
    "owner_accepted_same_machine_dpapi_custody",
)

ALLOWED_OWNER_DECISIONS = (
    "APPROVED",
    "METHOD_AND_CUSTODY_RISK_SELECTED_GATED_ON_ACCEPTANCE_AND_T1C",
)

ALLOWED_APPROVER_ROLES = (
    "System_Owner",
    "T0_Delegated_Project_Owner",
)

# Known same-machine DPAPI ciphertext hash on DUONGPC\Admin — NEVER accepted as off-host backup.
KNOWN_SAME_MACHINE_DPAPI_SHA256 = (
    "69ac1b17990da7f34ba9b19bd35f398ef3f1d0d4d31f42ba3deac823c9794bd8"
)
FORBIDDEN_WORKSTATION_BACKUP_SUBSTRINGS = (
    ".cskh-release-secrets",
    "dpapi",
    "users\\admin",
    "users/admin",
    "duongpc",
)

FORBIDDEN_IDENTITY_TOKENS = frozenset(
    {
        "tbd",
        "todo",
        "pending",
        "placeholder",
        "unknown",
        "none",
        "null",
        "n/a",
        "na",
        "system_owner",
        "system-owner",
        "owner",
        "operator",
        "custodian",
        "release_operator",
        "t1a",
        "t1b",
        "t1c",
        "t0",
        "admin",
        "root",
        "example",
        "test",
    }
)

# Floor timestamp from the ed8b69c2 candidate-provenance record in Run 47825734847 (2026-12-07T13:07:15Z).
# Any approval, acceptance, or ceremony record dated earlier than this floor is a cross-candidate replay!
CANDIDATE_ED8B69C2_FLOOR_UTC = datetime(2026, 12, 7, 13, 7, 15, tzinfo=timezone.utc)
FUTURE_CLOCK_SKEW_SECONDS = 300.0

FORBIDDEN_KEY_MARKERS = (
    b"-----BEGIN " + b"PRIVATE KEY-----",
    b"-----BEGIN OPENSSH " + b"PRIVATE KEY-----",
    b"-----BEGIN RSA " + b"PRIVATE KEY-----",
    b"-----BEGIN EC " + b"PRIVATE KEY-----",
    b"ghp_",
    b"github_pat_",
)


@dataclass(frozen=True)
class CandidateBinding:
    source_commit_sha: str
    root_tree_sha: str
    apps_tree_sha: str
    crm_cskh_tree_sha: str
    image: str
    oci_config_image_id: str
    key_id: str
    official_public_key_der_spki_sha256: str
    official_public_key_pem_sha256: str


@dataclass(frozen=True)
class GovernanceTrustAnchors:
    """Out-of-band trust anchors pinned in code AFTER ceremony & independent T1C verification."""

    governance_annex_sums_sha256: str | None
    owner_approval_sha256: str | None
    t1c_verification_sha256: str | None
    authorized_owner_identity: str | None
    authorized_operator_identity: str | None


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def _file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _no_duplicate_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"Duplicate JSON key rejected: {key!r}")
        out[key] = value
    return out


def load_strict_json_object(path: Path, label: str) -> dict[str, Any]:
    _require(path.is_file(), f"Missing required {label} file: {path}")
    raw = path.read_bytes()
    _require(len(raw) > 0, f"Empty {label} file: {path}")
    _require(b"\r\n" not in raw, f"CRLF line endings forbidden in {label}: {path.name}")
    for marker in FORBIDDEN_KEY_MARKERS:
        _require(
            marker not in raw,
            f"Forbidden secret/private-key marker found in {path.name}",
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} ({path.name}) is not valid UTF-8: {exc}") from exc
    try:
        doc = json.loads(text, object_pairs_hook=_no_duplicate_object_pairs)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} ({path.name}) invalid JSON: {exc}") from exc
    _require(isinstance(doc, dict), f"{label} ({path.name}) root must be a JSON object")
    return doc


def parse_strict_utc_timestamp(raw: Any, field_name: str) -> datetime:
    _require(
        isinstance(raw, str) and bool(raw.strip()),
        f"{field_name} must be a non-empty UTC ISO-8601 string",
    )
    text = raw.strip()
    match = ISO_UTC_RE.match(text)
    _require(
        match is not None,
        f"{field_name} must be explicit UTC ISO-8601 (ending in Z or +00:00): {raw!r}",
    )
    assert match is not None
    base, frac, _tz = match.groups()
    micro = (frac[:6].ljust(6, "0")) if frac else "000000"
    dt = datetime.fromisoformat(f"{base}.{micro}+00:00").astimezone(timezone.utc)
    _require(
        dt >= CANDIDATE_ED8B69C2_FLOOR_UTC,
        f"{field_name} ({text}) predates candidate ed8b69c2 creation floor "
        f"({CANDIDATE_ED8B69C2_FLOOR_UTC.isoformat()}); cross-candidate replay rejected",
    )
    return dt


def validate_concrete_human_identity(raw: Any, field_name: str) -> str:
    _require(
        isinstance(raw, str) and bool(raw.strip()),
        f"{field_name} must be a non-empty concrete human identity",
    )
    ident = raw.strip()
    _require(
        CONCRETE_IDENTITY_RE.match(ident) is not None,
        f"{field_name} has invalid identity syntax: {ident!r}",
    )
    lowered = ident.lower()
    _require(
        lowered not in FORBIDDEN_IDENTITY_TOKENS,
        f"{field_name} uses forbidden role-only or placeholder token: {ident!r}",
    )
    for bad_prefix in (
        "placeholder",
        "pending",
        "todo",
        "tbd",
        "unknown",
        "unassigned",
    ):
        _require(
            not lowered.startswith(bad_prefix),
            f"{field_name} uses placeholder prefix: {ident!r}",
        )
    return ident


def _require_sha256_hex(raw: Any, field_name: str) -> str:
    _require(
        isinstance(raw, str) and SHA256_HEX_RE.match(raw) is not None,
        f"{field_name} must be a 64-char lowercase hex SHA-256, got {raw!r}",
    )
    return str(raw)


def _validate_candidate_block(
    block: Any, expected: CandidateBinding, label: str
) -> None:
    _require(isinstance(block, dict), f"{label}.candidate must be a JSON object")
    expected_map = {
        "source_commit_sha": expected.source_commit_sha,
        "root_tree_sha": expected.root_tree_sha,
        "apps_tree_sha": expected.apps_tree_sha,
        "crm_cskh_tree_sha": expected.crm_cskh_tree_sha,
        "image": expected.image,
        "oci_config_image_id": expected.oci_config_image_id,
        "key_id": expected.key_id,
        "official_public_key_der_spki_sha256": expected.official_public_key_der_spki_sha256,
        "official_public_key_pem_sha256": expected.official_public_key_pem_sha256,
    }
    _require(
        set(block.keys()) == set(expected_map.keys()),
        f"{label}.candidate keys mismatch: got {sorted(block.keys())}, expected {sorted(expected_map.keys())}",
    )
    for k, exp_val in expected_map.items():
        _require(
            block.get(k) == exp_val,
            f"{label}.candidate.{k} mismatch: {block.get(k)!r} != {exp_val!r}",
        )


def _validate_previous_release_id_basis(basis: Any, label: str) -> None:
    _require(
        isinstance(basis, dict),
        f"{label}.previous_release_id_basis must be a JSON object",
    )
    _require(
        basis.get("repository") == "nobita6986/new-crm",
        f"{label}.previous_release_id_basis.repository must be 'nobita6986/new-crm'",
    )
    for count_key in (
        "git_tags_count",
        "github_releases_count",
        "p4_release_workflow_runs_count",
        "p4_production_workflow_runs_count",
    ):
        _require(
            basis.get(count_key) == 0,
            f"{label}.previous_release_id_basis.{count_key} must be 0",
        )
    _require(
        basis.get("prior_signed_p4_production_candidate_exists") is True,
        f"{label}.previous_release_id_basis.prior_signed_p4_production_candidate_exists must be true",
    )
    _require(
        basis.get("prior_production_promoted_signed_p4_release_exists") is False,
        f"{label}.previous_release_id_basis.prior_production_promoted_signed_p4_release_exists must be false",
    )
    summary = str(basis.get("summary") or "").strip()
    _require(
        len(summary) >= 40,
        f"{label}.previous_release_id_basis.summary must be non-empty",
    )


def validate_adr_amendment_file(
    source_root: Path,
    tooling_dir: Path,
    expected: CandidateBinding,
) -> dict[str, str]:
    """Verifies P4-ADR-03-AMENDMENT-ED8B69C2-PROPOSAL.md exists, links normative ADR, and binds candidate."""
    normative_adr = source_root / NORMATIVE_ADR_RELPATH
    _require(
        normative_adr.is_file(),
        f"Normative ADR missing from candidate source tree: {NORMATIVE_ADR_RELPATH}",
    )

    amendment_path = tooling_dir / ADR_AMENDMENT_FILENAME
    _require(
        amendment_path.is_file(),
        f"Missing required policy amendment document: {amendment_path}",
    )
    raw = amendment_path.read_bytes()
    _require(b"\r\n" not in raw, f"CRLF forbidden in {ADR_AMENDMENT_FILENAME}")
    for marker in FORBIDDEN_KEY_MARKERS:
        _require(
            marker not in raw,
            f"Forbidden secret marker in {ADR_AMENDMENT_FILENAME}",
        )
    text = raw.decode("utf-8")
    for token in (
        ADR_AMENDMENT_DOC_ID,
        NORMATIVE_ADR_RELPATH,
        expected.source_commit_sha,
        expected.root_tree_sha,
        expected.apps_tree_sha,
        expected.crm_cskh_tree_sha,
        expected.image,
        expected.oci_config_image_id,
        expected.official_public_key_der_spki_sha256,
        "crm-cskh-20261207-001",
        "deploy_to_staging = false",
        "PROPOSED",
    ):
        _require(
            token in text,
            f"{ADR_AMENDMENT_FILENAME} missing required binding token: {token!r}",
        )

    return {
        "document_id": ADR_AMENDMENT_DOC_ID,
        "filename": ADR_AMENDMENT_FILENAME,
        "sha256": _file_sha(amendment_path),
    }


def validate_policy_metadata_and_amendment(
    *,
    source_root: Path,
    tooling_dir: Path,
    expected: CandidateBinding,
    expected_release_id: str,
    expected_migration_revision: str,
    expected_kpi_version: str,
    expected_build_url: str,
    expected_public_inputs_sums_sha: str,
    mode: str,
) -> dict[str, Any]:
    amend_info = validate_adr_amendment_file(source_root, tooling_dir, expected)
    pol_path = tooling_dir / "policy_metadata.json"
    pol = load_strict_json_object(pol_path, "policy_metadata")
    _require(
        pol.get("schema_version") == POLICY_METADATA_SCHEMA,
        f"Unexpected policy_metadata.json schema_version: {pol.get('schema_version')!r}",
    )
    _require(
        pol.get("official_repository") == "nobita6986/new-crm",
        "policy_metadata.official_repository must be 'nobita6986/new-crm'",
    )
    _require(
        pol.get("deploy_to_staging") is False,
        "policy_metadata.deploy_to_staging must be false",
    )

    adr_ref = pol.get("adr_amendment_reference")
    _require(
        isinstance(adr_ref, dict),
        "policy_metadata.adr_amendment_reference must be an object",
    )
    _require(
        adr_ref.get("document_id") == ADR_AMENDMENT_DOC_ID,
        "policy_metadata.adr_amendment_reference.document_id mismatch",
    )
    _require(
        adr_ref.get("relpath")
        == f"deploy/release/offline_signing/{ADR_AMENDMENT_FILENAME}",
        "policy_metadata.adr_amendment_reference.relpath mismatch",
    )
    _require(
        adr_ref.get("sha256") == amend_info["sha256"],
        f"policy_metadata.adr_amendment_reference.sha256 ({adr_ref.get('sha256')!r}) "
        f"!= actual {ADR_AMENDMENT_FILENAME} sha256 ({amend_info['sha256']!r})",
    )
    _require(
        adr_ref.get("links_normative_adr_relpath") == NORMATIVE_ADR_RELPATH,
        "policy_metadata.adr_amendment_reference.links_normative_adr_relpath mismatch",
    )

    _validate_candidate_block(pol.get("candidate"), expected, "policy_metadata")

    rel_meta = pol.get("proposed_release_metadata")
    _require(
        isinstance(rel_meta, dict),
        "policy_metadata.proposed_release_metadata must be an object",
    )
    _require(
        rel_meta.get("release_id") == expected_release_id,
        "policy_metadata.proposed_release_metadata.release_id mismatch",
    )
    _require(
        rel_meta.get("previous_release_id_input") == "",
        "policy_metadata.proposed_release_metadata.previous_release_id_input must be ''",
    )
    _require(
        rel_meta.get("previous_release_id_manifest") is None,
        "policy_metadata.proposed_release_metadata.previous_release_id_manifest must be null",
    )
    _require(
        rel_meta.get("previous_production_release_status")
        == "PREVIOUS_PRODUCTION_RELEASE_UNRESOLVED",
        "policy_metadata.proposed_release_metadata.previous_production_release_status mismatch",
    )
    _require(
        rel_meta.get("initial_go_live_asserted") is False,
        "policy_metadata.proposed_release_metadata.initial_go_live_asserted must be false",
    )
    _require(
        rel_meta.get("deploy_to_staging") is False,
        "policy_metadata.proposed_release_metadata.deploy_to_staging must be false",
    )
    _require(
        rel_meta.get("environment_scope") == "production_candidate",
        "policy_metadata.proposed_release_metadata.environment_scope must be 'production_candidate'",
    )
    _require(
        rel_meta.get("migration_revision") == expected_migration_revision,
        "policy_metadata.proposed_release_metadata.migration_revision mismatch",
    )
    _require(
        rel_meta.get("kpi_formula_version") == expected_kpi_version,
        "policy_metadata.proposed_release_metadata.kpi_formula_version mismatch",
    )
    _require(
        rel_meta.get("build_url") == expected_build_url,
        "policy_metadata.proposed_release_metadata.build_url mismatch",
    )
    _require(
        rel_meta.get("test_report_url") == expected_build_url,
        "policy_metadata.proposed_release_metadata.test_report_url mismatch",
    )
    _validate_previous_release_id_basis(
        rel_meta.get("previous_release_id_basis"),
        "policy_metadata.proposed_release_metadata",
    )

    b_state = pol.get("bundle_state")
    _require(
        isinstance(b_state, dict), "policy_metadata.bundle_state must be an object"
    )
    _require(
        b_state.get("core_files_expected_when_signed") == 12,
        "policy_metadata.bundle_state.core_files_expected_when_signed must be 12",
    )
    _require(
        b_state.get("public_inputs_count") == 9,
        "policy_metadata.bundle_state.public_inputs_count must be 9",
    )
    _require(
        b_state.get("public_inputs_sums_sha256") == expected_public_inputs_sums_sha,
        "policy_metadata.bundle_state.public_inputs_sums_sha256 mismatch",
    )

    g_state = pol.get("governance_annex_state")
    _require(
        isinstance(g_state, dict),
        "policy_metadata.governance_annex_state must be an object",
    )
    _require(
        g_state.get("annex_json_files_expected_when_sealed") == 4,
        "policy_metadata.governance_annex_state.annex_json_files_expected_when_sealed must be 4",
    )

    disclosures = pol.get("custody_and_isolation_disclosures")
    _require(
        isinstance(disclosures, dict),
        "policy_metadata.custody_and_isolation_disclosures must be an object",
    )
    _require(
        disclosures.get("same_machine_acl_or_dpapi_is_independent_backup") is False,
        "policy_metadata must disclose same_machine_acl_or_dpapi_is_independent_backup == false",
    )
    _require(
        disclosures.get("local_acl_signing_equals_hsm_or_registry_build") is False,
        "policy_metadata must disclose local_acl_signing_equals_hsm_or_registry_build == false",
    )
    _require(
        disclosures.get("deploy_to_staging") is False,
        "policy_metadata.custody_and_isolation_disclosures.deploy_to_staging must be false",
    )
    _require(
        disclosures.get("g23_verdict") == "NO-GO",
        "policy_metadata.custody_and_isolation_disclosures.g23_verdict must remain 'NO-GO'",
    )

    _require(
        disclosures.get("previous_b0089dd3_authorization_reused") is False,
        "A prior candidate authorization cannot be reused for ed8b69c2",
    )

    status = pol.get("status")
    approval_status = pol.get("policy_approval_status")
    unanchored_governance = g_state.get("annex_sealed") is False and all(
        name in g_state and g_state[name] is None
        for name in (
            "governance_annex_sums_sha256",
            "owner_approval_sha256",
            "custody_acceptance_sha256",
            "ceremony_receipt_sha256",
            "t1c_verification_sha256",
            "authorized_owner_identity",
            "authorized_operator_identity",
        )
    )

    if mode == "public-inputs":
        _require(
            status
            in (
                "INPUTS_VALIDATED_NOT_SIGNED",
                STAGE_3_UNANCHORED_STATUS,
                "SIGNED_AND_SEALED",
            ),
            f"Unexpected policy_metadata.status in public-inputs mode: {status!r}",
        )
        if status == "INPUTS_VALIDATED_NOT_SIGNED":
            _require(
                approval_status == "PROPOSED_NOT_APPROVED",
                "Unsigned policy_metadata must have policy_approval_status == 'PROPOSED_NOT_APPROVED'",
            )
            _require(
                rel_meta.get("proposal_status") == "PROPOSED"
                and rel_meta.get("release_id_status") == "PROPOSED"
                and rel_meta.get("previous_release_id_status") == "PROPOSED",
                "Unsigned policy_metadata must keep release_id and previous_release_id in 'PROPOSED' status",
            )
            _require(
                b_state.get("signed_ceremony_files_present") is False,
                "Unsigned policy_metadata must have signed_ceremony_files_present == false",
            )
            _require(
                b_state.get("final_signed_bundle_sums_sha256") is None,
                "Unsigned policy_metadata must have final_signed_bundle_sums_sha256 == null",
            )
            _require(
                unanchored_governance,
                "Unsigned policy_metadata must keep annex_sealed=false and all T1C trust-anchor slots null",
            )
        elif status == STAGE_3_UNANCHORED_STATUS:
            _require(
                approval_status == STAGE_3_POLICY_APPROVAL_STATUS,
                f"Stage 3 policy_metadata must have policy_approval_status == {STAGE_3_POLICY_APPROVAL_STATUS!r}",
            )
            _require(
                b_state.get("signed_ceremony_files_present") is True
                and b_state.get("final_signed_bundle_sums_sha256") is None,
                "Stage 3 policy_metadata must record signed_ceremony_files_present=true "
                "while keeping final_signed_bundle_sums_sha256=null until T1C post-verification",
            )
            _require(
                unanchored_governance,
                "Stage 3 policy_metadata must keep annex_sealed=false and all T1C trust-anchor slots null",
            )
        else:
            _validate_signed_and_sealed_policy_fields(
                status=status,
                approval_status=approval_status,
                rel_meta=rel_meta,
                b_state=b_state,
                g_state=g_state,
            )
    elif mode == "official":
        _validate_signed_and_sealed_policy_fields(
            status=status,
            approval_status=approval_status,
            rel_meta=rel_meta,
            b_state=b_state,
            g_state=g_state,
        )
    else:
        raise ValueError(f"Unsupported policy validation mode: {mode!r}")

    return {
        "policy_metadata_sha256": _file_sha(pol_path),
        "policy_doc": pol,
        "amendment": amend_info,
    }


def _validate_signed_and_sealed_policy_fields(
    *,
    status: Any,
    approval_status: Any,
    rel_meta: dict[str, Any],
    b_state: dict[str, Any],
    g_state: dict[str, Any],
) -> None:
    _require(
        status == "SIGNED_AND_SEALED" and approval_status == "APPROVED_BY_SYSTEM_OWNER",
        f"Official mode requires approved/signed policy_metadata, got status={status!r}, "
        f"policy_approval_status={approval_status!r}",
    )
    _require(
        rel_meta.get("proposal_status") == "APPROVED_AND_LOCKED"
        and rel_meta.get("release_id_status") == "APPROVED_AND_LOCKED"
        and rel_meta.get("previous_release_id_status") == "APPROVED_AND_LOCKED",
        "Official mode requires proposed_release_metadata statuses == 'APPROVED_AND_LOCKED'",
    )
    _require(
        b_state.get("signed_ceremony_files_present") is True,
        "Official mode requires policy_metadata.bundle_state.signed_ceremony_files_present == true",
    )
    _require(
        g_state.get("annex_sealed") is True,
        "Official mode requires policy_metadata.governance_annex_state.annex_sealed == true",
    )


def _read_and_verify_annex_sums(
    annex_dir: Path, expected_sums_sha: str
) -> dict[str, str]:
    sums_path = annex_dir / GOVERNANCE_ANNEX_SUMS_FILE
    _require(
        sums_path.is_file(),
        f"Missing required governance annex checksum file: {sums_path}",
    )
    raw = sums_path.read_bytes()
    _require(b"\r\n" not in raw, f"CRLF forbidden in {GOVERNANCE_ANNEX_SUMS_FILE}")
    actual_sums_sha = hashlib.sha256(raw).hexdigest()
    _require(
        actual_sums_sha == expected_sums_sha,
        f"{GOVERNANCE_ANNEX_SUMS_FILE} SHA-256 mismatch: {actual_sums_sha} != {expected_sums_sha}",
    )

    entries: dict[str, str] = {}
    for line in raw.decode("ascii").splitlines():
        _require(
            "  " in line, f"Malformed checksum line in {GOVERNANCE_ANNEX_SUMS_FILE}"
        )
        digest, name = line.split("  ", 1)
        _require(
            SHA256_HEX_RE.match(digest) is not None,
            f"Invalid SHA-256 digest in {GOVERNANCE_ANNEX_SUMS_FILE}: {digest!r}",
        )
        _require(
            "/" not in name and "\\" not in name and ".." not in name,
            f"Path traversal forbidden in {GOVERNANCE_ANNEX_SUMS_FILE}: {name!r}",
        )
        _require(
            name not in entries,
            f"Duplicate entry in {GOVERNANCE_ANNEX_SUMS_FILE}: {name!r}",
        )
        entries[name] = digest

    actual_files = sorted(
        p.name
        for p in annex_dir.iterdir()
        if p.is_file() and p.name != GOVERNANCE_ANNEX_SUMS_FILE
    )
    _require(
        set(entries.keys()) == set(GOVERNANCE_ANNEX_JSON_FILES),
        f"Governance annex must contain exact 4 JSON files {list(GOVERNANCE_ANNEX_JSON_FILES)}, "
        f"sums listed {sorted(entries.keys())}",
    )
    _require(
        actual_files == sorted(GOVERNANCE_ANNEX_JSON_FILES),
        f"Governance annex directory must contain exact 4 JSON files + {GOVERNANCE_ANNEX_SUMS_FILE}, "
        f"found {actual_files}",
    )

    for name, expected_digest in entries.items():
        fp = annex_dir / name
        actual_digest = _file_sha(fp)
        _require(
            actual_digest == expected_digest,
            f"Governance annex checksum mismatch for {name}: {actual_digest} != {expected_digest}",
        )
    return entries


def _validate_custody_mode_and_backup(
    custody_mode: Any,
    doc: dict[str, Any],
    label: str,
) -> dict[str, Any]:
    _require(
        custody_mode in ALLOWED_CUSTODY_MODES,
        f"{label} custody mode must be one of {ALLOWED_CUSTODY_MODES}, got {custody_mode!r}",
    )
    _require(
        doc.get("same_machine_acl_or_dpapi_is_independent_backup") is False,
        f"{label}.same_machine_acl_or_dpapi_is_independent_backup must be false",
    )

    if custody_mode == "independent_owner_offline_backup_verified":
        bkp = doc.get("independent_backup_evidence")
        _require(
            isinstance(bkp, dict),
            f"{label}.independent_backup_evidence required when custody_mode == {custody_mode!r}",
        )
        medium = str(bkp.get("storage_medium_description") or "").strip()
        _require(
            len(medium) >= 12,
            f"{label}.independent_backup_evidence.storage_medium_description too short/empty",
        )
        lowered_medium = medium.lower()
        for bad_sub in FORBIDDEN_WORKSTATION_BACKUP_SUBSTRINGS:
            _require(
                bad_sub not in lowered_medium,
                f"{label}.independent_backup_evidence cannot reference workstation/DPAPI path ({bad_sub!r})",
            )
        _require(
            bkp.get("stored_outside_signing_workstation") is True,
            f"{label}.independent_backup_evidence.stored_outside_signing_workstation must be true",
        )
        bkp_sha = _require_sha256_hex(
            bkp.get("backup_ciphertext_sha256"),
            f"{label}.independent_backup_evidence.backup_ciphertext_sha256",
        )
        _require(
            bkp_sha != KNOWN_SAME_MACHINE_DPAPI_SHA256,
            f"{label} cannot claim same-machine DPAPI backup ({KNOWN_SAME_MACHINE_DPAPI_SHA256[:12]}...) "
            "as an independent off-host backup",
        )
        restore_dt = parse_strict_utc_timestamp(
            bkp.get("restore_verified_at_utc"),
            f"{label}.independent_backup_evidence.restore_verified_at_utc",
        )
        return {
            "custody_mode": custody_mode,
            "backup_ciphertext_sha256": bkp_sha,
            "restore_verified_at_utc": restore_dt,
            "authorize_delete_plaintext_release_signing_key": bool(
                bkp.get("authorize_delete_plaintext_release_signing_key", False)
            ),
        }

    risk = doc.get("same_machine_dpapi_risk_acceptance")
    _require(
        isinstance(risk, dict),
        f"{label}.same_machine_dpapi_risk_acceptance required when custody_mode == {custody_mode!r}",
    )
    _require(
        risk.get("single_host_profile_loss_risk_accepted") is True,
        f"{label}.same_machine_dpapi_risk_acceptance.single_host_profile_loss_risk_accepted must be true",
    )
    _require(
        risk.get("off_host_backup_required_for_selected_mode") is False,
        f"{label}.same_machine_dpapi_risk_acceptance.off_host_backup_required_for_selected_mode must be false",
    )
    _require(
        risk.get("independent_off_host_backup_verified") is False,
        f"{label}.same_machine_dpapi_risk_acceptance.independent_off_host_backup_verified must be false",
    )
    _require(
        risk.get("retain_existing_key_material") is True,
        f"{label}.same_machine_dpapi_risk_acceptance.retain_existing_key_material must be true",
    )
    _require(
        risk.get("authorize_delete_plaintext_release_signing_key") is False,
        f"{label}.same_machine_dpapi_risk_acceptance.authorize_delete_plaintext_release_signing_key must be false",
    )
    host_principal = str(risk.get("host_principal") or "").strip()
    _require(
        len(host_principal) >= 3,
        f"{label}.same_machine_dpapi_risk_acceptance.host_principal must be non-empty",
    )
    disclosure = str(risk.get("risk_disclosure") or "").strip()
    _require(
        len(disclosure) >= 24,
        f"{label}.same_machine_dpapi_risk_acceptance.risk_disclosure must be explicit",
    )
    return {
        "custody_mode": custody_mode,
        "host_principal": host_principal,
        "retain_existing_key_material": True,
        "authorize_delete_plaintext_release_signing_key": False,
    }


def _validate_owner_approval_record(
    *,
    owner_doc: dict[str, Any],
    amend_sha: str,
    expected: CandidateBinding,
    expected_release_id: str,
) -> dict[str, Any]:
    _require(
        owner_doc.get("schema_version") == OWNER_APPROVAL_SCHEMA,
        f"Unexpected {OWNER_APPROVAL_FILE} schema_version: {owner_doc.get('schema_version')!r}",
    )
    _require(
        owner_doc.get("is_unexecuted_template") is not True,
        f"{OWNER_APPROVAL_FILE} cannot be an unexecuted template",
    )
    approval_id = str(owner_doc.get("approval_id") or "").strip()
    _require(len(approval_id) >= 6, "owner_approval.approval_id must be non-empty")
    _require(
        owner_doc.get("decision") in ALLOWED_OWNER_DECISIONS,
        f"owner_approval.decision must be one of {ALLOWED_OWNER_DECISIONS}, got {owner_doc.get('decision')!r}",
    )
    _require(
        owner_doc.get("approval_timing") == "PRE_SIGNING_APPROVAL",
        "owner_approval.approval_timing must be 'PRE_SIGNING_APPROVAL' (POST_SIGNING_APPROVAL forbidden)",
    )
    _require(
        owner_doc.get("approved_by_role") in ALLOWED_APPROVER_ROLES,
        f"owner_approval.approved_by_role must be one of {ALLOWED_APPROVER_ROLES}, "
        f"got {owner_doc.get('approved_by_role')!r}",
    )
    _require(
        owner_doc.get("deploy_to_staging") is False,
        "owner_approval.deploy_to_staging must be false",
    )
    owner_ident = validate_concrete_human_identity(
        owner_doc.get("approved_by_identity"), "owner_approval.approved_by_identity"
    )
    owner_dt = parse_strict_utc_timestamp(
        owner_doc.get("decided_at_utc"), "owner_approval.decided_at_utc"
    )
    _require(
        owner_doc.get("adr_amendment_document_id") == ADR_AMENDMENT_DOC_ID,
        "owner_approval.adr_amendment_document_id mismatch",
    )
    _require(
        owner_doc.get("adr_amendment_sha256") == amend_sha,
        "owner_approval.adr_amendment_sha256 does not match P4-ADR-03-AMENDMENT-ED8B69C2-PROPOSAL.md",
    )
    _validate_candidate_block(owner_doc.get("candidate"), expected, "owner_approval")
    _require(
        owner_doc.get("release_id") == expected_release_id,
        "owner_approval.release_id mismatch",
    )
    _require(
        owner_doc.get("previous_release_id") is None,
        "owner_approval.previous_release_id must be null",
    )
    _require(
        owner_doc.get("previous_production_release_status")
        == "PREVIOUS_PRODUCTION_RELEASE_UNRESOLVED",
        "owner_approval.previous_production_release_status mismatch",
    )
    authorized_operator = validate_concrete_human_identity(
        owner_doc.get("authorized_operator_identity"),
        "owner_approval.authorized_operator_identity",
    )
    appointed_custodian = validate_concrete_human_identity(
        owner_doc.get("appointed_custodian_identity"),
        "owner_approval.appointed_custodian_identity",
    )
    owner_custody_info = _validate_custody_mode_and_backup(
        owner_doc.get("accepted_custody_mode"), owner_doc, "owner_approval"
    )
    raw_stmt = owner_doc.get("raw_owner_statement")
    _require(
        isinstance(raw_stmt, dict),
        "owner_approval.raw_owner_statement must be an object",
    )
    stmt_channel = str(raw_stmt.get("channel_or_medium") or "").strip()
    _require(
        len(stmt_channel) >= 4,
        "owner_approval.raw_owner_statement.channel_or_medium must be non-empty",
    )
    stmt_sha = _require_sha256_hex(
        raw_stmt.get("statement_sha256"),
        "owner_approval.raw_owner_statement.statement_sha256",
    )
    return {
        "approval_id": approval_id,
        "decision": str(owner_doc.get("decision")),
        "approved_by_role": str(owner_doc.get("approved_by_role")),
        "owner_ident": owner_ident,
        "owner_dt": owner_dt,
        "authorized_operator": authorized_operator,
        "appointed_custodian": appointed_custodian,
        "custody_info": owner_custody_info,
        "stmt_sha": stmt_sha,
    }


def _validate_custody_acceptance_record(
    *,
    custody_doc: dict[str, Any],
    owner_sha: str,
    amend_sha: str,
    expected: CandidateBinding,
    expected_release_id: str,
    appointed_custodian: str,
    authorized_operator: str,
    owner_custody_mode: str,
    owner_dt: datetime,
) -> dict[str, Any]:
    _require(
        custody_doc.get("schema_version") == CUSTODY_ACCEPTANCE_SCHEMA,
        f"Unexpected {CUSTODY_ACCEPTANCE_FILE} schema_version: {custody_doc.get('schema_version')!r}",
    )
    _require(
        custody_doc.get("is_unexecuted_template") is not True,
        f"{CUSTODY_ACCEPTANCE_FILE} cannot be an unexecuted template",
    )
    acceptance_id = str(custody_doc.get("acceptance_id") or "").strip()
    _require(
        len(acceptance_id) >= 6, "custody_acceptance.acceptance_id must be non-empty"
    )
    _require(
        custody_doc.get("human_acceptance_confirmed") is True,
        "custody_acceptance.human_acceptance_confirmed must be true",
    )
    _require(
        custody_doc.get("deploy_to_staging") is False,
        "custody_acceptance.deploy_to_staging must be false",
    )
    custodian_ident = validate_concrete_human_identity(
        custody_doc.get("custodian_identity"), "custody_acceptance.custodian_identity"
    )
    operator_ident = validate_concrete_human_identity(
        custody_doc.get("operator_identity"), "custody_acceptance.operator_identity"
    )
    _require(
        custodian_ident == appointed_custodian,
        f"Custodian identity ({custodian_ident!r}) != Owner-appointed custodian ({appointed_custodian!r})",
    )
    _require(
        operator_ident == authorized_operator,
        f"Operator identity ({operator_ident!r}) != Owner-authorized operator ({authorized_operator!r})",
    )
    custody_dt = parse_strict_utc_timestamp(
        custody_doc.get("accepted_at_utc"), "custody_acceptance.accepted_at_utc"
    )
    _require(
        owner_dt <= custody_dt,
        f"Chronology violation: custody_acceptance.accepted_at_utc ({custody_dt.isoformat()}) "
        f"predates owner_approval.decided_at_utc ({owner_dt.isoformat()})",
    )
    _require(
        custody_doc.get("owner_approval_sha256") == owner_sha,
        "custody_acceptance.owner_approval_sha256 mismatch",
    )
    _require(
        custody_doc.get("adr_amendment_document_id") == ADR_AMENDMENT_DOC_ID,
        "custody_acceptance.adr_amendment_document_id mismatch",
    )
    _require(
        custody_doc.get("adr_amendment_sha256") == amend_sha,
        "custody_acceptance.adr_amendment_sha256 mismatch",
    )
    _validate_candidate_block(
        custody_doc.get("candidate"), expected, "custody_acceptance"
    )
    _require(
        custody_doc.get("release_id") == expected_release_id,
        "custody_acceptance.release_id mismatch",
    )
    _require(
        custody_doc.get("accepted_custody_mode") == owner_custody_mode,
        "custody_acceptance.accepted_custody_mode must match owner_approval.accepted_custody_mode",
    )
    custody_info = _validate_custody_mode_and_backup(
        custody_doc.get("accepted_custody_mode"), custody_doc, "custody_acceptance"
    )
    return {
        "acceptance_id": acceptance_id,
        "custodian_ident": custodian_ident,
        "operator_ident": operator_ident,
        "custody_dt": custody_dt,
        "custody_info": custody_info,
    }


def _validate_stage1_templates(
    *,
    staging_dir: Path,
    dossier_doc: dict[str, Any],
    amend_sha: str,
    expected: CandidateBinding,
    expected_release_id: str,
) -> dict[str, Any]:
    owner_tpl_path = staging_dir / OWNER_TEMPLATE_FILE
    custody_tpl_path = staging_dir / CUSTODY_TEMPLATE_FILE
    owner_tpl = load_strict_json_object(owner_tpl_path, "owner_approval_template")
    custody_tpl = load_strict_json_object(
        custody_tpl_path, "custody_acceptance_template"
    )

    _require(
        owner_tpl.get("schema_version") == OWNER_TEMPLATE_SCHEMA,
        f"Unexpected {OWNER_TEMPLATE_FILE} schema_version: {owner_tpl.get('schema_version')!r}",
    )
    _require(
        owner_tpl.get("target_executed_schema_version") == OWNER_APPROVAL_SCHEMA,
        f"{OWNER_TEMPLATE_FILE} target_executed_schema_version mismatch",
    )
    _require(
        owner_tpl.get("is_unexecuted_template") is True,
        f"{OWNER_TEMPLATE_FILE} must keep is_unexecuted_template == true",
    )
    _require(
        owner_tpl.get("decision") == "PENDING_NOT_ISSUED",
        f"{OWNER_TEMPLATE_FILE} must keep decision == 'PENDING_NOT_ISSUED'",
    )
    _require(
        owner_tpl.get("key_access_authorized_now") is False
        and owner_tpl.get("signing_authorized_now") is False
        and owner_tpl.get("deploy_to_staging") is False,
        f"{OWNER_TEMPLATE_FILE} must keep key_access_authorized_now/signing_authorized_now/deploy_to_staging == false",
    )
    _require(
        owner_tpl.get("adr_amendment_document_id") == ADR_AMENDMENT_DOC_ID
        and owner_tpl.get("adr_amendment_sha256") == amend_sha,
        f"{OWNER_TEMPLATE_FILE} ADR amendment binding mismatch",
    )
    _validate_candidate_block(owner_tpl.get("candidate"), expected, OWNER_TEMPLATE_FILE)
    owner_prop = owner_tpl.get("proposed_release_metadata")
    _require(
        isinstance(owner_prop, dict),
        f"{OWNER_TEMPLATE_FILE} missing proposed_release_metadata",
    )
    _require(
        owner_prop.get("release_id") == expected_release_id
        and owner_prop.get("release_id_status") == "PROPOSED"
        and owner_prop.get("previous_release_id_manifest") is None
        and owner_prop.get("previous_release_id_status") == "PROPOSED"
        and owner_prop.get("deploy_to_staging") is False,
        f"{OWNER_TEMPLATE_FILE} proposed_release_metadata mismatch",
    )
    _validate_previous_release_id_basis(
        owner_prop.get("previous_release_id_basis"),
        f"{OWNER_TEMPLATE_FILE}.proposed_release_metadata",
    )

    _require(
        custody_tpl.get("schema_version") == CUSTODY_TEMPLATE_SCHEMA,
        f"Unexpected {CUSTODY_TEMPLATE_FILE} schema_version: {custody_tpl.get('schema_version')!r}",
    )
    _require(
        custody_tpl.get("target_executed_schema_version") == CUSTODY_ACCEPTANCE_SCHEMA,
        f"{CUSTODY_TEMPLATE_FILE} target_executed_schema_version mismatch",
    )
    _require(
        custody_tpl.get("is_unexecuted_template") is True,
        f"{CUSTODY_TEMPLATE_FILE} must keep is_unexecuted_template == true",
    )
    _require(
        custody_tpl.get("human_acceptance_confirmed") is False,
        f"{CUSTODY_TEMPLATE_FILE} must NOT pre-assert human_acceptance_confirmed == true",
    )
    _require(
        custody_tpl.get("key_access_authorized_now") is False
        and custody_tpl.get("signing_authorized_now") is False
        and custody_tpl.get("deploy_to_staging") is False,
        f"{CUSTODY_TEMPLATE_FILE} must keep key_access_authorized_now/signing_authorized_now/deploy_to_staging == false",
    )
    _require(
        custody_tpl.get("adr_amendment_document_id") == ADR_AMENDMENT_DOC_ID
        and custody_tpl.get("adr_amendment_sha256") == amend_sha,
        f"{CUSTODY_TEMPLATE_FILE} ADR amendment binding mismatch",
    )
    _validate_candidate_block(
        custody_tpl.get("candidate"), expected, CUSTODY_TEMPLATE_FILE
    )
    cust_prop = custody_tpl.get("proposed_release_metadata")
    _require(
        isinstance(cust_prop, dict),
        f"{CUSTODY_TEMPLATE_FILE} missing proposed_release_metadata",
    )
    _require(
        cust_prop.get("release_id") == expected_release_id
        and cust_prop.get("release_id_status") == "PROPOSED"
        and cust_prop.get("previous_release_id") is None
        and cust_prop.get("previous_release_id_status") == "PROPOSED"
        and cust_prop.get("deploy_to_staging") is False,
        f"{CUSTODY_TEMPLATE_FILE} proposed_release_metadata mismatch",
    )
    _validate_previous_release_id_basis(
        cust_prop.get("previous_release_id_basis"),
        f"{CUSTODY_TEMPLATE_FILE}.proposed_release_metadata",
    )
    role_fields = custody_tpl.get("role_confirmation_fields_to_populate_by_human")
    _require(
        isinstance(role_fields, dict)
        and role_fields.get("human_acceptance_confirmed") is False
        and role_fields.get("key_custodian_role_confirmed") is False
        and role_fields.get("offline_signer_role_confirmed") is False,
        f"{CUSTODY_TEMPLATE_FILE} role_confirmation_fields_to_populate_by_human must remain false until executed by human",
    )

    owner_tpl_sha = _file_sha(owner_tpl_path)
    custody_tpl_sha = _file_sha(custody_tpl_path)
    staged_arts = dossier_doc.get("staged_artifacts")
    _require(
        isinstance(staged_arts, dict),
        "pre_ceremony_dossier.staged_artifacts must be an object",
    )
    _require(
        staged_arts.get("owner_approval_template_sha256_integrity_only")
        == owner_tpl_sha,
        "pre_ceremony_dossier owner_approval_template_sha256_integrity_only mismatch",
    )
    _require(
        staged_arts.get("custody_acceptance_template_sha256_integrity_only")
        == custody_tpl_sha,
        "pre_ceremony_dossier custody_acceptance_template_sha256_integrity_only mismatch",
    )

    return {
        "owner_approval_template_sha256": owner_tpl_sha,
        "custody_acceptance_template_sha256": custody_tpl_sha,
    }


def validate_pre_ceremony_staging_dossier(
    *,
    tooling_dir: Path,
    staging_dir: Path,
    expected: CandidateBinding,
    expected_release_id: str,
    expected_migration_revision: str,
    expected_kpi_version: str,
    expected_build_url: str,
    expected_manifest_artifacts: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Validates staged pre-ceremony artifacts (Stage 1 templates OR Stage 2 populated records)."""
    _require(
        staging_dir.is_dir(),
        f"Missing pre-ceremony staging directory: {staging_dir}",
    )
    amend_sha = _file_sha(tooling_dir / ADR_AMENDMENT_FILENAME)

    dossier_path = staging_dir / "pre-ceremony-dossier.json"
    dossier_doc = load_strict_json_object(dossier_path, "pre_ceremony_dossier")
    _require(
        dossier_doc.get("schema_version") == PRE_CEREMONY_DOSSIER_SCHEMA,
        f"Unexpected pre-ceremony-dossier.json schema_version: {dossier_doc.get('schema_version')!r}",
    )
    _require(
        dossier_doc.get("transport_integrity_only_not_authority_anchor") is True,
        "pre-ceremony-dossier.json must declare transport_integrity_only_not_authority_anchor == true",
    )
    _require(
        dossier_doc.get("adr_amendment_document_id") == ADR_AMENDMENT_DOC_ID
        and dossier_doc.get("adr_amendment_sha256") == amend_sha,
        "pre-ceremony-dossier.json ADR amendment binding mismatch",
    )
    _validate_candidate_block(
        dossier_doc.get("candidate"), expected, "pre_ceremony_dossier"
    )

    prop_meta = dossier_doc.get("proposed_release_metadata")
    _require(
        isinstance(prop_meta, dict),
        "pre-ceremony-dossier.proposed_release_metadata must be an object",
    )
    _require(
        prop_meta.get("release_id") == expected_release_id
        and prop_meta.get("previous_release_id_manifest") is None,
        "pre-ceremony-dossier.proposed_release_metadata release_id/previous_release_id mismatch",
    )
    _require(
        prop_meta.get("deploy_to_staging") is False,
        "pre-ceremony-dossier.proposed_release_metadata.deploy_to_staging must be false",
    )
    _validate_previous_release_id_basis(
        prop_meta.get("previous_release_id_basis"),
        "pre_ceremony_dossier.proposed_release_metadata",
    )

    non_inh = dossier_doc.get("non_inheritance_attestation")
    _require(
        isinstance(non_inh, dict)
        and non_inh.get("pr_18_used_as_reference_only") is True
        and non_inh.get("old_candidate_bundles_carried_over") is False
        and non_inh.get("old_authorizations_carried_over") is False
        and non_inh.get("old_pinned_hashes_carried_over") is False,
        "pre-ceremony-dossier.non_inheritance_attestation invalid",
    )

    gate_state = dossier_doc.get("execution_gate_state")
    _require(
        isinstance(gate_state, dict),
        "pre-ceremony-dossier.execution_gate_state missing",
    )
    _require(
        gate_state.get("deploy_to_staging") is False
        and gate_state.get("key_access_performed") is False
        and gate_state.get("signing_performed") is False
        and gate_state.get("push_performed") is False
        and gate_state.get("pem_disposal_authorized") is False
        and gate_state.get("pem_disposal_performed") is False
        and gate_state.get("verifier_trust_anchors_populated") is False
        and gate_state.get("G23") == "NO-GO",
        "pre-ceremony-dossier.execution_gate_state violates pre-signing safety invariants",
    )

    # Validate unsigned release-manifest.json
    manifest_path = staging_dir / "release-manifest.json"
    manifest_doc = load_strict_json_object(manifest_path, "staged_unsigned_manifest")
    manifest_sha = _file_sha(manifest_path)
    _require(
        manifest_doc.get("schema_version") == "cskh-p4-release-manifest-v1"
        and manifest_doc.get("release_id") == expected_release_id
        and manifest_doc.get("previous_release_id") is None
        and manifest_doc.get("environment_scope") == "production_candidate"
        and manifest_doc.get("git_sha") == expected.source_commit_sha
        and manifest_doc.get("apps_tree_sha") == expected.apps_tree_sha
        and manifest_doc.get("crm_cskh_tree_sha") == expected.crm_cskh_tree_sha
        and manifest_doc.get("image") == expected.image
        and manifest_doc.get("image_id") == expected.oci_config_image_id
        and manifest_doc.get("migration_revision") == expected_migration_revision
        and manifest_doc.get("kpi_formula_version") == expected_kpi_version
        and manifest_doc.get("build_url") == expected_build_url
        and manifest_doc.get("test_report_url") == expected_build_url,
        "Staged unsigned release-manifest.json fields do not match candidate ed8b69c2 constants",
    )
    parse_strict_utc_timestamp(
        manifest_doc.get("created_at_utc"), "staged_unsigned_manifest.created_at_utc"
    )
    if expected_manifest_artifacts is not None:
        art_hashes = manifest_doc.get("artifacts") or {}
        for k, exp_h in expected_manifest_artifacts.items():
            _require(
                art_hashes.get(k) == exp_h,
                f"Staged unsigned manifest artifacts.{k} mismatch: {art_hashes.get(k)!r} != {exp_h!r}",
            )
    staged_arts = dossier_doc.get("staged_artifacts")
    _require(
        isinstance(staged_arts, dict), "pre_ceremony_dossier.staged_artifacts missing"
    )
    _require(
        staged_arts.get("unsigned_release_manifest_sha256_integrity_only")
        == manifest_sha,
        "pre-ceremony-dossier unsigned_release_manifest_sha256_integrity_only mismatch",
    )

    phase = dossier_doc.get("staging_phase")
    actual_files = sorted(p.name for p in staging_dir.iterdir() if p.is_file())

    if phase == STAGE_1_PHASE:
        _require(
            actual_files == sorted(STAGE_1_STAGING_FILES),
            f"Stage 1 pre-ceremony staging directory must contain exact 4 files "
            f"{sorted(STAGE_1_STAGING_FILES)}, found {actual_files}",
        )
        _require(
            prop_meta.get("proposal_status") == "PROPOSED"
            and prop_meta.get("release_id_status") == "PROPOSED"
            and prop_meta.get("previous_release_id_status") == "PROPOSED",
            "Stage 1 pre-ceremony dossier must keep release_id and previous_release_id in 'PROPOSED' status",
        )
        tpl_res = _validate_stage1_templates(
            staging_dir=staging_dir,
            dossier_doc=dossier_doc,
            amend_sha=amend_sha,
            expected=expected,
            expected_release_id=expected_release_id,
        )
        return {
            "status": "TEMPLATES_AND_UNSIGNED_DOSSIER_PREPARED_NOT_SIGNED",
            "staging_phase": STAGE_1_PHASE,
            "deploy_to_staging": False,
            "proposed_release_id": expected_release_id,
            "proposed_release_id_status": "PROPOSED",
            "proposed_previous_release_id": None,
            "proposed_previous_release_id_status": "PROPOSED",
            "unsigned_manifest_sha256_integrity_only": manifest_sha,
            "owner_approval_template_sha256_integrity_only": tpl_res[
                "owner_approval_template_sha256"
            ],
            "custody_acceptance_template_sha256_integrity_only": tpl_res[
                "custody_acceptance_template_sha256"
            ],
            "dossier_sha256_integrity_only": _file_sha(dossier_path),
            "authority_anchors_self_asserted": False,
            "key_access_performed": False,
            "signing_performed": False,
            "push_performed": False,
        }

    if phase == STAGE_2_PHASE:
        _require(
            actual_files == sorted(STAGE_2_STAGING_FILES),
            f"Stage 2 pre-ceremony staging directory must contain exact 4 files "
            f"{sorted(STAGE_2_STAGING_FILES)}, found {actual_files}",
        )
        owner_path = staging_dir / OWNER_APPROVAL_FILE
        custody_path = staging_dir / CUSTODY_ACCEPTANCE_FILE
        owner_sha = _file_sha(owner_path)
        custody_sha = _file_sha(custody_path)
        owner_doc = load_strict_json_object(owner_path, "staged_owner_approval")
        custody_doc = load_strict_json_object(custody_path, "staged_custody_acceptance")

        owner_res = _validate_owner_approval_record(
            owner_doc=owner_doc,
            amend_sha=amend_sha,
            expected=expected,
            expected_release_id=expected_release_id,
        )
        custody_res = _validate_custody_acceptance_record(
            custody_doc=custody_doc,
            owner_sha=owner_sha,
            amend_sha=amend_sha,
            expected=expected,
            expected_release_id=expected_release_id,
            appointed_custodian=owner_res["appointed_custodian"],
            authorized_operator=owner_res["authorized_operator"],
            owner_custody_mode=str(owner_doc.get("accepted_custody_mode")),
            owner_dt=owner_res["owner_dt"],
        )
        _require(
            staged_arts.get("normalized_owner_approval_sha256_integrity_only")
            == owner_sha
            and staged_arts.get("normalized_custody_acceptance_sha256_integrity_only")
            == custody_sha,
            "Stage 2 pre-ceremony dossier integrity hashes do not match staged approval/acceptance files",
        )

        # Cross-verify raw source operational evidence references & byte-for-byte SHA-256 on disk when present
        repo_root = tooling_dir.parents[2] if len(tooling_dir.parents) >= 3 else None
        raw_stmt_sha = owner_res["stmt_sha"]
        src_dec_ref = owner_doc.get("source_decision_reference")
        if isinstance(src_dec_ref, dict):
            _require(
                src_dec_ref.get("source_record_sha256") == raw_stmt_sha,
                "owner_approval.source_decision_reference.source_record_sha256 != raw_owner_statement.statement_sha256",
            )
            rel_dec = str(src_dec_ref.get("source_record_relpath") or "")
            if repo_root is not None and rel_dec and (repo_root / rel_dec).is_file():
                _require(
                    _file_sha(repo_root / rel_dec) == raw_stmt_sha,
                    f"Raw T0 decision file on disk drifted from statement_sha256: {rel_dec}",
                )

        src_acc_ref = custody_doc.get("source_acceptance_reference")
        if isinstance(src_acc_ref, dict):
            _require(
                src_acc_ref.get("related_t0_decision_sha256") == raw_stmt_sha,
                "custody_acceptance.source_acceptance_reference.related_t0_decision_sha256 mismatch",
            )
            if "normalized_owner_approval_sha256" in src_acc_ref:
                _require(
                    src_acc_ref.get("normalized_owner_approval_sha256") == owner_sha,
                    "custody_acceptance.source_acceptance_reference.normalized_owner_approval_sha256 mismatch",
                )
            rel_acc = str(src_acc_ref.get("source_record_relpath") or "")
            exp_acc_sha = str(src_acc_ref.get("source_record_sha256") or "")
            if repo_root is not None and rel_acc and (repo_root / rel_acc).is_file():
                _require(
                    _file_sha(repo_root / rel_acc) == exp_acc_sha,
                    f"Raw human confirmation file on disk drifted from source_record_sha256: {rel_acc}",
                )

        src_ev_refs = dossier_doc.get("source_evidence_references")
        if isinstance(src_ev_refs, dict):
            t0_ref = src_ev_refs.get("t0_scoped_decision")
            if isinstance(t0_ref, dict):
                _require(
                    t0_ref.get("sha256") == raw_stmt_sha
                    and t0_ref.get("original_bytes_modified") is False,
                    "pre-ceremony-dossier.source_evidence_references.t0_scoped_decision mismatch",
                )
            hu_ref = src_ev_refs.get("human_operator_acceptance")
            if isinstance(hu_ref, dict) and isinstance(src_acc_ref, dict):
                _require(
                    hu_ref.get("sha256") == src_acc_ref.get("source_record_sha256")
                    and hu_ref.get("original_bytes_modified") is False,
                    "pre-ceremony-dossier.source_evidence_references.human_operator_acceptance mismatch",
                )

        return {
            "status": "STAGED_UNANCHORED_AWAITING_T1C",
            "staging_phase": STAGE_2_PHASE,
            "deploy_to_staging": False,
            "approval_id": owner_res["approval_id"],
            "approved_by_role": owner_res["approved_by_role"],
            "approved_by_identity": owner_res["owner_ident"],
            "acceptance_id": custody_res["acceptance_id"],
            "operator_identity": custody_res["operator_ident"],
            "custodian_identity": custody_res["custodian_ident"],
            "accepted_custody_mode": str(owner_doc.get("accepted_custody_mode")),
            "plaintext_pem_deletion_authorized": bool(
                owner_res["custody_info"].get(
                    "authorize_delete_plaintext_release_signing_key", False
                )
            ),
            "owner_approval_sha256_integrity_only": owner_sha,
            "custody_acceptance_sha256_integrity_only": custody_sha,
            "unsigned_manifest_sha256_integrity_only": manifest_sha,
            "dossier_sha256_integrity_only": _file_sha(dossier_path),
            "authority_anchors_self_asserted": False,
            "key_access_performed": False,
            "signing_performed": False,
            "push_performed": False,
        }

    raise ValueError(f"Unsupported pre-ceremony dossier staging_phase: {phase!r}")


def _validate_ceremony_execution_receipt(
    *,
    ceremony_doc: dict[str, Any],
    owner_sha: str,
    custody_sha: str,
    amend_sha: str,
    expected: CandidateBinding,
    expected_release_id: str,
    expected_core_bundle_sums_sha: str,
    manifest_doc: dict[str, Any],
    envelope_doc: dict[str, Any],
    manifest_sha: str,
    signature_sha: str,
    envelope_sha: str,
    operator_ident: str,
    owner_dt: datetime,
    custody_dt: datetime,
    owner_custody_info: dict[str, Any],
) -> dict[str, Any]:
    _require(
        ceremony_doc.get("schema_version") == CEREMONY_RECEIPT_SCHEMA,
        f"Unexpected {CEREMONY_RECEIPT_FILE} schema_version: {ceremony_doc.get('schema_version')!r}",
    )
    ceremony_id = str(ceremony_doc.get("ceremony_id") or "").strip()
    _require(len(ceremony_id) >= 6, "ceremony_receipt.ceremony_id must be non-empty")
    ceremony_operator = validate_concrete_human_identity(
        ceremony_doc.get("executed_by_operator_identity"),
        "ceremony_receipt.executed_by_operator_identity",
    )
    _require(
        ceremony_operator == operator_ident,
        f"Ceremony operator ({ceremony_operator!r}) != authorized operator ({operator_ident!r})",
    )
    _require(
        ceremony_doc.get("deploy_to_staging") is False,
        "ceremony_receipt.deploy_to_staging must be false",
    )
    _require(
        ceremony_doc.get("owner_approval_sha256") == owner_sha,
        "ceremony_receipt.owner_approval_sha256 mismatch",
    )
    _require(
        ceremony_doc.get("custody_acceptance_sha256") == custody_sha,
        "ceremony_receipt.custody_acceptance_sha256 mismatch",
    )
    _require(
        ceremony_doc.get("adr_amendment_document_id") == ADR_AMENDMENT_DOC_ID,
        "ceremony_receipt.adr_amendment_document_id mismatch",
    )
    _require(
        ceremony_doc.get("adr_amendment_sha256") == amend_sha,
        "ceremony_receipt.adr_amendment_sha256 mismatch",
    )
    _validate_candidate_block(
        ceremony_doc.get("candidate"), expected, "ceremony_receipt"
    )
    _require(
        ceremony_doc.get("release_id") == expected_release_id,
        "ceremony_receipt.release_id mismatch",
    )
    _require(
        ceremony_doc.get("previous_release_id") is None,
        "ceremony_receipt.previous_release_id must be null",
    )

    ceremony_start_dt = parse_strict_utc_timestamp(
        ceremony_doc.get("ceremony_started_at_utc"),
        "ceremony_receipt.ceremony_started_at_utc",
    )
    manifest_created_dt = parse_strict_utc_timestamp(
        manifest_doc.get("created_at_utc"), "release-manifest.created_at_utc"
    )
    receipt_manifest_dt = parse_strict_utc_timestamp(
        ceremony_doc.get("manifest_created_at_utc"),
        "ceremony_receipt.manifest_created_at_utc",
    )
    envelope_signed_dt = parse_strict_utc_timestamp(
        envelope_doc.get("signed_at_utc"), "release-manifest.envelope.signed_at_utc"
    )
    receipt_signed_dt = parse_strict_utc_timestamp(
        ceremony_doc.get("signed_at_utc"), "ceremony_receipt.signed_at_utc"
    )
    ceremony_done_dt = parse_strict_utc_timestamp(
        ceremony_doc.get("ceremony_completed_at_utc"),
        "ceremony_receipt.ceremony_completed_at_utc",
    )

    _require(
        receipt_manifest_dt == manifest_created_dt,
        "ceremony_receipt.manifest_created_at_utc != release-manifest.created_at_utc",
    )
    _require(
        receipt_signed_dt == envelope_signed_dt,
        "ceremony_receipt.signed_at_utc != release-manifest.envelope.signed_at_utc",
    )
    _require(
        owner_dt < ceremony_start_dt,
        f"Chronology violation: owner_approval.decided_at_utc ({owner_dt.isoformat()}) "
        f"must strictly precede ceremony_started_at_utc ({ceremony_start_dt.isoformat()})",
    )
    _require(
        custody_dt <= ceremony_start_dt,
        f"Chronology violation: custody_acceptance.accepted_at_utc ({custody_dt.isoformat()}) "
        f"must precede or equal ceremony_started_at_utc ({ceremony_start_dt.isoformat()})",
    )
    _require(
        manifest_created_dt <= envelope_signed_dt <= ceremony_done_dt,
        "Chronology violation: manifest_created_at_utc <= signed_at_utc <= ceremony_completed_at_utc violated",
    )
    _require(
        ceremony_start_dt <= envelope_signed_dt,
        "Chronology violation: ceremony_started_at_utc must precede or equal signed_at_utc",
    )
    if (
        owner_custody_info["custody_mode"]
        == "independent_owner_offline_backup_verified"
    ):
        _require(
            owner_custody_info["restore_verified_at_utc"] <= ceremony_start_dt,
            "Chronology violation: independent backup restore_verified_at_utc must precede ceremony_started_at_utc",
        )

    _require(
        ceremony_doc.get("environment_scrubbed") is True,
        "ceremony_receipt.environment_scrubbed must be true",
    )
    _require(
        ceremony_doc.get("network_isolated") is True,
        "ceremony_receipt.network_isolated must be true",
    )
    _require(
        ceremony_doc.get("private_key_written_to_logs_or_repo") is False,
        "ceremony_receipt.private_key_written_to_logs_or_repo must be false",
    )
    if not owner_custody_info.get(
        "authorize_delete_plaintext_release_signing_key", False
    ):
        _require(
            ceremony_doc.get("plaintext_pem_deleted") is False,
            "ceremony_receipt.plaintext_pem_deleted cannot be true when PEM deletion was not authorized by Owner/T0",
        )
    _require(
        ceremony_doc.get("manifest_sha256") == manifest_sha,
        "ceremony_receipt.manifest_sha256 mismatch",
    )
    _require(
        ceremony_doc.get("signature_sha256") == signature_sha,
        "ceremony_receipt.signature_sha256 mismatch",
    )
    _require(
        ceremony_doc.get("envelope_sha256") == envelope_sha,
        "ceremony_receipt.envelope_sha256 mismatch",
    )
    _require(
        ceremony_doc.get("core_bundle_sums_sha256") == expected_core_bundle_sums_sha,
        "ceremony_receipt.core_bundle_sums_sha256 mismatch",
    )

    return {
        "ceremony_id": ceremony_id,
        "ceremony_start_dt": ceremony_start_dt,
        "ceremony_done_dt": ceremony_done_dt,
    }


def validate_stage3_unanchored_ceremony(
    *,
    tooling_dir: Path,
    annex_dir: Path,
    staging_dir: Path,
    expected: CandidateBinding,
    expected_release_id: str,
    expected_core_bundle_sums_sha: str,
    manifest_doc: dict[str, Any],
    envelope_doc: dict[str, Any],
    manifest_sha: str,
    signature_sha: str,
    envelope_sha: str,
) -> dict[str, Any]:
    """Validates Stage 3 sealed core bundle + 3 governance records awaiting independent T1C post-verification."""
    _require(
        annex_dir.is_dir(),
        f"Stage 3 governance directory missing: {annex_dir}",
    )
    actual_files = sorted(p.name for p in annex_dir.iterdir() if p.is_file())
    expected_stage3_files = sorted(
        [OWNER_APPROVAL_FILE, CUSTODY_ACCEPTANCE_FILE, CEREMONY_RECEIPT_FILE]
    )
    _require(
        actual_files == expected_stage3_files,
        f"Unanchored Stage 3 governance directory must contain exact 3 files "
        f"{expected_stage3_files} (T1C post-verification & annex sums must remain absent), found {actual_files}",
    )

    amend_sha = _file_sha(tooling_dir / ADR_AMENDMENT_FILENAME)
    owner_path = annex_dir / OWNER_APPROVAL_FILE
    custody_path = annex_dir / CUSTODY_ACCEPTANCE_FILE
    receipt_path = annex_dir / CEREMONY_RECEIPT_FILE

    owner_sha = _file_sha(owner_path)
    custody_sha = _file_sha(custody_path)
    receipt_sha = _file_sha(receipt_path)

    # Enforce byte-identical preservation of Stage 2 authorization & role-acceptance records
    if staging_dir.is_dir():
        st_owner = staging_dir / OWNER_APPROVAL_FILE
        st_custody = staging_dir / CUSTODY_ACCEPTANCE_FILE
        _require(
            st_owner.is_file() and _file_sha(st_owner) == owner_sha,
            "Governance owner-offline-signing-approval.json differs from Stage 2 pre-ceremony record",
        )
        _require(
            st_custody.is_file() and _file_sha(st_custody) == custody_sha,
            "Governance custody-and-operator-acceptance.json differs from Stage 2 pre-ceremony record",
        )

    owner_doc = load_strict_json_object(owner_path, "governance_owner_approval")
    custody_doc = load_strict_json_object(custody_path, "governance_custody_acceptance")
    ceremony_doc = load_strict_json_object(receipt_path, "governance_ceremony_receipt")

    owner_res = _validate_owner_approval_record(
        owner_doc=owner_doc,
        amend_sha=amend_sha,
        expected=expected,
        expected_release_id=expected_release_id,
    )
    custody_res = _validate_custody_acceptance_record(
        custody_doc=custody_doc,
        owner_sha=owner_sha,
        amend_sha=amend_sha,
        expected=expected,
        expected_release_id=expected_release_id,
        appointed_custodian=owner_res["appointed_custodian"],
        authorized_operator=owner_res["authorized_operator"],
        owner_custody_mode=str(owner_doc.get("accepted_custody_mode")),
        owner_dt=owner_res["owner_dt"],
    )
    receipt_res = _validate_ceremony_execution_receipt(
        ceremony_doc=ceremony_doc,
        owner_sha=owner_sha,
        custody_sha=custody_sha,
        amend_sha=amend_sha,
        expected=expected,
        expected_release_id=expected_release_id,
        expected_core_bundle_sums_sha=expected_core_bundle_sums_sha,
        manifest_doc=manifest_doc,
        envelope_doc=envelope_doc,
        manifest_sha=manifest_sha,
        signature_sha=signature_sha,
        envelope_sha=envelope_sha,
        operator_ident=custody_res["operator_ident"],
        owner_dt=owner_res["owner_dt"],
        custody_dt=custody_res["custody_dt"],
        owner_custody_info=owner_res["custody_info"],
    )

    return {
        "status": STAGE_3_UNANCHORED_STATUS,
        "core_bundle_files_verified": 12,
        "core_bundle_sums_sha256_integrity_only": expected_core_bundle_sums_sha,
        "governance_files_present": 3,
        "governance_owner_approval_sha256_integrity_only": owner_sha,
        "governance_custody_acceptance_sha256_integrity_only": custody_sha,
        "governance_ceremony_receipt_sha256_integrity_only": receipt_sha,
        "ceremony_id": receipt_res["ceremony_id"],
        "operator_identity": custody_res["operator_ident"],
        "custodian_identity": custody_res["custodian_ident"],
        "ceremony_started_at_utc": receipt_res["ceremony_start_dt"].isoformat(),
        "ceremony_completed_at_utc": receipt_res["ceremony_done_dt"].isoformat(),
        "plaintext_pem_deleted": False,
        "deploy_to_staging": False,
        "authority_anchors_pinned": False,
        "t1c_post_verification_status": "PENDING",
    }


def verify_official_governance_and_ceremony(
    *,
    source_root: Path,
    tooling_dir: Path,
    annex_dir: Path,
    expected: CandidateBinding,
    expected_release_id: str,
    expected_migration_revision: str,
    expected_kpi_version: str,
    expected_build_url: str,
    expected_public_inputs_sums_sha: str,
    expected_core_bundle_sums_sha: str,
    manifest_doc: dict[str, Any],
    envelope_doc: dict[str, Any],
    manifest_sha: str,
    signature_sha: str,
    envelope_sha: str,
    anchors: GovernanceTrustAnchors,
    eval_now: datetime | None = None,
) -> dict[str, Any]:
    """Fail-closed 3-party governance & ceremony provenance check for `--mode official`."""
    now_utc = eval_now or datetime.now(timezone.utc)

    _require(
        bool(
            anchors.governance_annex_sums_sha256
            and SHA256_HEX_RE.match(anchors.governance_annex_sums_sha256)
        ),
        "Official governance fails closed: PINNED_GOVERNANCE_ANNEX_SUMS_SHA is unset",
    )
    _require(
        bool(
            anchors.owner_approval_sha256
            and SHA256_HEX_RE.match(anchors.owner_approval_sha256)
        ),
        "Official governance fails closed: PINNED_OWNER_APPROVAL_SHA256 is unset",
    )
    _require(
        bool(
            anchors.t1c_verification_sha256
            and SHA256_HEX_RE.match(anchors.t1c_verification_sha256)
        ),
        "Official governance fails closed: PINNED_T1C_VERIFICATION_SHA256 is unset "
        "(independent T1C provenance verification required; self-anchoring forbidden)",
    )
    pinned_owner_ident = validate_concrete_human_identity(
        anchors.authorized_owner_identity, "PINNED_AUTHORIZED_OWNER_IDENTITY"
    )
    pinned_operator_ident = validate_concrete_human_identity(
        anchors.authorized_operator_identity, "PINNED_AUTHORIZED_OPERATOR_IDENTITY"
    )
    assert anchors.governance_annex_sums_sha256 is not None
    assert anchors.owner_approval_sha256 is not None
    assert anchors.t1c_verification_sha256 is not None

    pol_check = validate_policy_metadata_and_amendment(
        source_root=source_root,
        tooling_dir=tooling_dir,
        expected=expected,
        expected_release_id=expected_release_id,
        expected_migration_revision=expected_migration_revision,
        expected_kpi_version=expected_kpi_version,
        expected_build_url=expected_build_url,
        expected_public_inputs_sums_sha=expected_public_inputs_sums_sha,
        mode="official",
    )
    pol_doc = pol_check["policy_doc"]
    amend_sha = pol_check["amendment"]["sha256"]

    annex_hashes = _read_and_verify_annex_sums(
        annex_dir, anchors.governance_annex_sums_sha256
    )
    _require(
        annex_hashes[OWNER_APPROVAL_FILE] == anchors.owner_approval_sha256,
        f"{OWNER_APPROVAL_FILE} SHA-256 ({annex_hashes[OWNER_APPROVAL_FILE]}) does not match "
        f"pinned Owner approval anchor ({anchors.owner_approval_sha256})",
    )
    _require(
        annex_hashes[T1C_VERIFICATION_FILE] == anchors.t1c_verification_sha256,
        f"{T1C_VERIFICATION_FILE} SHA-256 ({annex_hashes[T1C_VERIFICATION_FILE]}) does not match "
        f"pinned independent T1C verification anchor ({anchors.t1c_verification_sha256})",
    )

    b_state = pol_doc["bundle_state"]
    g_state = pol_doc["governance_annex_state"]
    _require(
        b_state.get("final_signed_bundle_sums_sha256") == expected_core_bundle_sums_sha,
        "policy_metadata.bundle_state.final_signed_bundle_sums_sha256 mismatch",
    )
    _require(
        g_state.get("governance_annex_sums_sha256")
        == anchors.governance_annex_sums_sha256,
        "policy_metadata.governance_annex_state.governance_annex_sums_sha256 mismatch",
    )
    _require(
        g_state.get("owner_approval_sha256") == anchors.owner_approval_sha256,
        "policy_metadata.governance_annex_state.owner_approval_sha256 mismatch",
    )
    _require(
        g_state.get("custody_acceptance_sha256")
        == annex_hashes[CUSTODY_ACCEPTANCE_FILE],
        "policy_metadata.governance_annex_state.custody_acceptance_sha256 mismatch",
    )
    _require(
        g_state.get("ceremony_receipt_sha256") == annex_hashes[CEREMONY_RECEIPT_FILE],
        "policy_metadata.governance_annex_state.ceremony_receipt_sha256 mismatch",
    )
    _require(
        g_state.get("t1c_verification_sha256") == anchors.t1c_verification_sha256,
        "policy_metadata.governance_annex_state.t1c_verification_sha256 mismatch",
    )
    _require(
        g_state.get("authorized_owner_identity") == pinned_owner_ident,
        "policy_metadata.governance_annex_state.authorized_owner_identity mismatch",
    )
    _require(
        g_state.get("authorized_operator_identity") == pinned_operator_ident,
        "policy_metadata.governance_annex_state.authorized_operator_identity mismatch",
    )

    owner_doc = load_strict_json_object(
        annex_dir / OWNER_APPROVAL_FILE, "owner_approval"
    )
    custody_doc = load_strict_json_object(
        annex_dir / CUSTODY_ACCEPTANCE_FILE, "custody_acceptance"
    )
    ceremony_doc = load_strict_json_object(
        annex_dir / CEREMONY_RECEIPT_FILE, "ceremony_receipt"
    )
    t1c_doc = load_strict_json_object(
        annex_dir / T1C_VERIFICATION_FILE, "t1c_verification"
    )

    owner_res = _validate_owner_approval_record(
        owner_doc=owner_doc,
        amend_sha=amend_sha,
        expected=expected,
        expected_release_id=expected_release_id,
    )
    approval_id = owner_res["approval_id"]
    owner_ident = owner_res["owner_ident"]
    owner_dt = owner_res["owner_dt"]
    authorized_operator = owner_res["authorized_operator"]
    appointed_custodian = owner_res["appointed_custodian"]
    owner_custody_info = owner_res["custody_info"]
    stmt_sha = owner_res["stmt_sha"]

    _require(
        owner_ident == pinned_owner_ident,
        f"owner_approval.approved_by_identity ({owner_ident!r}) != pinned authorized Owner ({pinned_owner_ident!r})",
    )
    _require(
        authorized_operator == pinned_operator_ident,
        f"owner_approval.authorized_operator_identity ({authorized_operator!r}) != "
        f"pinned authorized operator ({pinned_operator_ident!r})",
    )

    custody_res = _validate_custody_acceptance_record(
        custody_doc=custody_doc,
        owner_sha=annex_hashes[OWNER_APPROVAL_FILE],
        amend_sha=amend_sha,
        expected=expected,
        expected_release_id=expected_release_id,
        appointed_custodian=appointed_custodian,
        authorized_operator=authorized_operator,
        owner_custody_mode=str(owner_doc.get("accepted_custody_mode")),
        owner_dt=owner_dt,
    )
    acceptance_id = custody_res["acceptance_id"]
    custodian_ident = custody_res["custodian_ident"]
    operator_ident = custody_res["operator_ident"]
    custody_dt = custody_res["custody_dt"]

    receipt_res = _validate_ceremony_execution_receipt(
        ceremony_doc=ceremony_doc,
        owner_sha=annex_hashes[OWNER_APPROVAL_FILE],
        custody_sha=annex_hashes[CUSTODY_ACCEPTANCE_FILE],
        amend_sha=amend_sha,
        expected=expected,
        expected_release_id=expected_release_id,
        expected_core_bundle_sums_sha=expected_core_bundle_sums_sha,
        manifest_doc=manifest_doc,
        envelope_doc=envelope_doc,
        manifest_sha=manifest_sha,
        signature_sha=signature_sha,
        envelope_sha=envelope_sha,
        operator_ident=operator_ident,
        owner_dt=owner_dt,
        custody_dt=custody_dt,
        owner_custody_info=owner_custody_info,
    )
    ceremony_id = receipt_res["ceremony_id"]
    ceremony_start_dt = receipt_res["ceremony_start_dt"]
    ceremony_done_dt = receipt_res["ceremony_done_dt"]

    _require(
        t1c_doc.get("schema_version") == T1C_VERIFICATION_SCHEMA,
        f"Unexpected {T1C_VERIFICATION_FILE} schema_version: {t1c_doc.get('schema_version')!r}",
    )
    _require(
        t1c_doc.get("verifier_role") == "T1C",
        "t1c_verification.verifier_role must be 'T1C'",
    )
    t1c_ident = validate_concrete_human_identity(
        t1c_doc.get("verifier_identity"), "t1c_verification.verifier_identity"
    )
    _require(
        t1c_ident != operator_ident and t1c_ident != custodian_ident,
        f"3-party independence violation: T1C verifier ({t1c_ident!r}) cannot be the operator/custodian",
    )
    _require(
        t1c_ident != owner_ident,
        f"3-party independence violation: T1C verifier ({t1c_ident!r}) cannot be the Owner approver",
    )
    _require(
        t1c_doc.get("verifier_independence_confirmed") is True,
        "t1c_verification.verifier_independence_confirmed must be true",
    )
    _require(
        t1c_doc.get("verification_status")
        == "VERIFIED_AUTHENTIC_PRE_SIGNING_AND_CEREMONY",
        "t1c_verification.verification_status must be 'VERIFIED_AUTHENTIC_PRE_SIGNING_AND_CEREMONY'",
    )
    for flag_key in (
        "owner_approval_authenticity_verified",
        "owner_authority_verified",
        "custody_acceptance_authenticity_verified",
        "ceremony_provenance_verified",
    ):
        _require(
            t1c_doc.get(flag_key) is True,
            f"t1c_verification.{flag_key} must be true",
        )
    _require(
        t1c_doc.get("deploy_to_staging") is False,
        "t1c_verification.deploy_to_staging must be false",
    )

    t1c_pre_dt = parse_strict_utc_timestamp(
        t1c_doc.get("t1c_pre_signing_verified_at_utc"),
        "t1c_verification.t1c_pre_signing_verified_at_utc",
    )
    t1c_post_dt = parse_strict_utc_timestamp(
        t1c_doc.get("verified_at_utc"), "t1c_verification.verified_at_utc"
    )
    _require(
        owner_dt <= custody_dt <= t1c_pre_dt <= ceremony_start_dt,
        f"Chronology violation: owner_approval ({owner_dt.isoformat()}) <= custody_acceptance "
        f"({custody_dt.isoformat()}) <= t1c_pre_signing_verified_at_utc ({t1c_pre_dt.isoformat()}) "
        f"<= ceremony_started_at_utc ({ceremony_start_dt.isoformat()}) violated",
    )
    _require(
        ceremony_done_dt <= t1c_post_dt,
        f"Chronology violation: t1c_verification.verified_at_utc ({t1c_post_dt.isoformat()}) "
        f"must follow or equal ceremony_completed_at_utc ({ceremony_done_dt.isoformat()})",
    )
    _require(
        (t1c_post_dt - now_utc).total_seconds() <= FUTURE_CLOCK_SKEW_SECONDS,
        f"t1c_verification.verified_at_utc ({t1c_post_dt.isoformat()}) is in the future relative to {now_utc.isoformat()}",
    )

    _require(
        t1c_doc.get("verified_owner_identity") == owner_ident,
        "t1c_verification.verified_owner_identity mismatch",
    )
    _require(
        t1c_doc.get("verified_operator_identity") == operator_ident,
        "t1c_verification.verified_operator_identity mismatch",
    )
    _require(
        t1c_doc.get("verified_custodian_identity") == custodian_ident,
        "t1c_verification.verified_custodian_identity mismatch",
    )
    _require(
        t1c_doc.get("verified_accepted_custody_mode")
        == owner_doc.get("accepted_custody_mode"),
        "t1c_verification.verified_accepted_custody_mode mismatch",
    )
    _require(
        t1c_doc.get("verified_adr_amendment_document_id") == ADR_AMENDMENT_DOC_ID,
        "t1c_verification.verified_adr_amendment_document_id mismatch",
    )
    _require(
        t1c_doc.get("verified_adr_amendment_sha256") == amend_sha,
        "t1c_verification.verified_adr_amendment_sha256 mismatch",
    )
    _require(
        t1c_doc.get("verified_owner_approval_sha256")
        == annex_hashes[OWNER_APPROVAL_FILE],
        "t1c_verification.verified_owner_approval_sha256 mismatch",
    )
    _require(
        t1c_doc.get("verified_custody_acceptance_sha256")
        == annex_hashes[CUSTODY_ACCEPTANCE_FILE],
        "t1c_verification.verified_custody_acceptance_sha256 mismatch",
    )
    _require(
        t1c_doc.get("verified_ceremony_receipt_sha256")
        == annex_hashes[CEREMONY_RECEIPT_FILE],
        "t1c_verification.verified_ceremony_receipt_sha256 mismatch",
    )
    _require(
        t1c_doc.get("verified_raw_owner_statement_sha256") == stmt_sha,
        "t1c_verification.verified_raw_owner_statement_sha256 mismatch",
    )
    _validate_candidate_block(
        t1c_doc.get("verified_candidate"), expected, "t1c_verification"
    )
    _require(
        t1c_doc.get("verified_release_id") == expected_release_id,
        "t1c_verification.verified_release_id mismatch",
    )
    _require(
        t1c_doc.get("verified_previous_release_id") is None,
        "t1c_verification.verified_previous_release_id must be null",
    )
    _require(
        t1c_doc.get("verified_manifest_sha256") == manifest_sha,
        "t1c_verification.verified_manifest_sha256 mismatch",
    )
    _require(
        t1c_doc.get("verified_signature_sha256") == signature_sha,
        "t1c_verification.verified_signature_sha256 mismatch",
    )
    _require(
        t1c_doc.get("verified_envelope_sha256") == envelope_sha,
        "t1c_verification.verified_envelope_sha256 mismatch",
    )
    _require(
        t1c_doc.get("verified_core_bundle_sums_sha256")
        == expected_core_bundle_sums_sha,
        "t1c_verification.verified_core_bundle_sums_sha256 mismatch",
    )

    disclosures = pol_doc["custody_and_isolation_disclosures"]
    _require(
        disclosures.get("selected_custody_mode")
        == owner_doc.get("accepted_custody_mode"),
        "policy_metadata.custody_and_isolation_disclosures.selected_custody_mode mismatch",
    )

    return {
        "status": "VERIFIED",
        "adr_amendment_document_id": ADR_AMENDMENT_DOC_ID,
        "adr_amendment_sha256": amend_sha,
        "governance_annex_files_verified": 4,
        "governance_annex_sums_sha256": anchors.governance_annex_sums_sha256,
        "owner_approval_id": approval_id,
        "owner_identity": owner_ident,
        "owner_decided_at_utc": owner_dt.isoformat(),
        "custody_acceptance_id": acceptance_id,
        "custodian_identity": custodian_ident,
        "operator_identity": operator_ident,
        "accepted_custody_mode": owner_doc.get("accepted_custody_mode"),
        "deploy_to_staging": False,
        "ceremony_id": ceremony_id,
        "ceremony_started_at_utc": ceremony_start_dt.isoformat(),
        "ceremony_completed_at_utc": ceremony_done_dt.isoformat(),
        "t1c_verifier_identity": t1c_ident,
        "t1c_pre_signing_verified_at_utc": t1c_pre_dt.isoformat(),
        "t1c_post_ceremony_verified_at_utc": t1c_post_dt.isoformat(),
    }
