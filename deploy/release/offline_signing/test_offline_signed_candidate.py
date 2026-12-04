#!/usr/bin/env python3
"""Unit and negative security tests for candidate cca2d911 / b0089dd3 offline-signing suite."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import unittest
from unittest import mock

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from ceremony_provenance import (  # noqa: E402
    ADR_AMENDMENT_DOC_ID,
    ADR_AMENDMENT_FILENAME,
    CEREMONY_RECEIPT_FILE,
    CEREMONY_RECEIPT_SCHEMA,
    CUSTODY_ACCEPTANCE_FILE,
    CUSTODY_ACCEPTANCE_SCHEMA,
    CUSTODY_TEMPLATE_FILE,
    GOVERNANCE_ANNEX_SUMS_FILE,
    KNOWN_SAME_MACHINE_DPAPI_SHA256,
    OWNER_APPROVAL_FILE,
    OWNER_APPROVAL_SCHEMA,
    OWNER_TEMPLATE_FILE,
    STAGE_1_PHASE,
    STAGE_2_PHASE,
    STAGE_3_POLICY_APPROVAL_STATUS,
    STAGE_3_UNANCHORED_STATUS,
    T1C_VERIFICATION_FILE,
    T1C_VERIFICATION_SCHEMA,
    GovernanceTrustAnchors,
    validate_pre_ceremony_staging_dossier,
)
from verify_live_trivy_freshness import (  # noqa: E402
    EXPECTED_TRIVY_VERSION,
    TRIVY_IMAGE,
    evaluate_live_trivy_freshness,
    run_live_docker_trivy_scan,
    verify_pulled_image_provenance,
)
from verify_offline_signed_candidate import (  # noqa: E402
    APPS_TREE_SHA,
    CANDIDATE_BUILD_RUN_URL,
    CANDIDATE_SHA,
    CSKH_TREE_SHA,
    DEFAULT_ANNEX_DIR,
    DEFAULT_BUNDLE_DIR,
    DEFAULT_STAGING_DIR,
    DEFAULT_TOOLING_DIR,
    EXPECTED_KPI_VERSION,
    EXPECTED_MIGRATION_REVISION,
    FINAL_BUNDLE_SUMS_FILE,
    FINAL_BUNDLE_SUMS_SHA,
    FORBIDDEN_ENV,
    IMAGE,
    IMAGE_ID,
    IMAGE_MANIFEST_SHA,
    OFFICIAL_FP,
    PINNED_AUTHORIZED_OPERATOR_IDENTITY,
    PINNED_AUTHORIZED_OWNER_IDENTITY,
    PINNED_GOVERNANCE_ANNEX_SUMS_SHA,
    PINNED_OWNER_APPROVAL_SHA256,
    PINNED_PUBLIC_INPUT_SHAS,
    PINNED_T1C_VERIFICATION_SHA256,
    PROPOSED_PREVIOUS_RELEASE_ID_INPUT,
    PROPOSED_RELEASE_ID,
    PUBLIC_INPUTS_SUMS_FILE,
    ROOT_TREE_SHA,
    SIGNED_CEREMONY_FILES,
    file_sha,
    public_key_der_fp,
    verify_official_bundle,
    verify_public_inputs,
    verify_registry,
)

REPO_ROOT = _THIS_DIR.parents[2]
PARENT_MAIN_SHA = "6b2067996fec1993f32bb58cc5117330f88d1b0a"


class _FakeHttpResponse(io.BytesIO):
    def __init__(self, body: bytes, headers: dict[str, str] | None = None) -> None:
        super().__init__(body)
        self.headers = headers or {"Content-Type": "application/json"}

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _make_mock_ghcr_urlopen(
    *,
    corrupt_config_blob: bool = False,
    wrong_manifest_config_digest: str | None = None,
    config_labels_override: dict[str, str] | None = None,
) -> tuple[Any, str, str]:
    labels = {
        "org.opencontainers.image.revision": CANDIDATE_SHA,
        "io.cskh.apps_tree_sha": APPS_TREE_SHA,
        "io.cskh.crm_cskh_tree_sha": CSKH_TREE_SHA,
    }
    if config_labels_override:
        labels.update(config_labels_override)

    cfg_bytes = json.dumps({"config": {"Labels": labels}}).encode("utf-8")
    cfg_digest = "sha256:" + hashlib.sha256(cfg_bytes).hexdigest()
    manifest_cfg_digest = wrong_manifest_config_digest or cfg_digest

    plat_bytes = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {"digest": manifest_cfg_digest, "size": len(cfg_bytes)},
        }
    ).encode("utf-8")
    plat_digest = "sha256:" + hashlib.sha256(plat_bytes).hexdigest()

    idx_bytes = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {
                    "digest": plat_digest,
                    "size": len(plat_bytes),
                    "platform": {"os": "linux", "architecture": "amd64"},
                }
            ],
        }
    ).encode("utf-8")
    idx_digest = "sha256:" + hashlib.sha256(idx_bytes).hexdigest()

    served_cfg = (cfg_bytes + b"corrupt") if corrupt_config_blob else cfg_bytes

    def _urlopen(req: Any, timeout: int = 30) -> _FakeHttpResponse:
        del timeout
        url = req.full_url
        if url.startswith("https://ghcr.io/token?"):
            return _FakeHttpResponse(json.dumps({"token": "anon-tok"}).encode("utf-8"))
        if url.endswith(f"/manifests/{idx_digest}"):
            return _FakeHttpResponse(idx_bytes)
        if url.endswith(f"/manifests/{plat_digest}"):
            return _FakeHttpResponse(plat_bytes)
        if f"/blobs/{manifest_cfg_digest}" in url:
            return _FakeHttpResponse(served_cfg)
        raise AssertionError(f"Unexpected URL in mock GHCR client: {url}")

    return _urlopen, idx_digest, cfg_digest


class OfflineSignedCandidateB0089dd3Tests(unittest.TestCase):
    candidate_wt_root: Path
    source_root: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls.candidate_wt_root = Path(
            tempfile.mkdtemp(prefix="cand-cca2d911-wt-")
        ).resolve()
        cls.source_root = cls.candidate_wt_root / "src"
        subprocess.run(
            [
                "git",
                "-C",
                str(REPO_ROOT),
                "worktree",
                "add",
                "--detach",
                str(cls.source_root),
                CANDIDATE_SHA,
            ],
            check=True,
            capture_output=True,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        subprocess.run(
            [
                "git",
                "-C",
                str(REPO_ROOT),
                "worktree",
                "remove",
                "--force",
                str(cls.source_root),
            ],
            check=False,
            capture_output=True,
        )
        shutil.rmtree(cls.candidate_wt_root, ignore_errors=True)

    @staticmethod
    def _copy_public_inputs_only(src_bundle: Path, dst_bundle: Path) -> None:
        dst_bundle.mkdir(parents=True, exist_ok=True)
        for name in (*PINNED_PUBLIC_INPUT_SHAS.keys(), PUBLIC_INPUTS_SUMS_FILE):
            shutil.copyfile(src_bundle / name, dst_bundle / name)

    @staticmethod
    def _recompute_core_sums(bundle_copy: Path) -> str:
        lines = []
        for name in sorted((*PINNED_PUBLIC_INPUT_SHAS.keys(), *SIGNED_CEREMONY_FILES)):
            p = bundle_copy / name
            if p.is_file():
                lines.append(f"{file_sha(p)}  {name}")
        sums_path = bundle_copy / FINAL_BUNDLE_SUMS_FILE
        sums_path.write_bytes(("\n".join(lines) + "\n").encode("ascii"))
        return file_sha(sums_path)

    @staticmethod
    def _recompute_annex_and_policy(
        *,
        tooling_dir: Path,
        annex_dir: Path,
        core_sums_sha: str,
        owner_ident: str,
        operator_ident: str,
        policy_status: str = "SIGNED_AND_SEALED",
        policy_approval_status: str = "APPROVED_BY_SYSTEM_OWNER",
        proposal_status: str = "APPROVED_AND_LOCKED",
        annex_sealed: bool = True,
        signed_present: bool = True,
    ) -> GovernanceTrustAnchors:
        json_files = sorted(
            p.name
            for p in annex_dir.iterdir()
            if p.is_file() and p.name != GOVERNANCE_ANNEX_SUMS_FILE
        )
        lines = [f"{file_sha(annex_dir / n)}  {n}" for n in json_files]
        sums_path = annex_dir / GOVERNANCE_ANNEX_SUMS_FILE
        sums_path.write_bytes(("\n".join(lines) + "\n").encode("ascii"))
        annex_sums_sha = file_sha(sums_path)

        owner_sha = (
            file_sha(annex_dir / OWNER_APPROVAL_FILE)
            if (annex_dir / OWNER_APPROVAL_FILE).is_file()
            else None
        )
        custody_sha = (
            file_sha(annex_dir / CUSTODY_ACCEPTANCE_FILE)
            if (annex_dir / CUSTODY_ACCEPTANCE_FILE).is_file()
            else None
        )
        ceremony_sha = (
            file_sha(annex_dir / CEREMONY_RECEIPT_FILE)
            if (annex_dir / CEREMONY_RECEIPT_FILE).is_file()
            else None
        )
        t1c_sha = (
            file_sha(annex_dir / T1C_VERIFICATION_FILE)
            if (annex_dir / T1C_VERIFICATION_FILE).is_file()
            else None
        )

        selected_mode = "independent_owner_offline_backup_verified"
        if (annex_dir / OWNER_APPROVAL_FILE).is_file():
            try:
                od = json.loads(
                    (annex_dir / OWNER_APPROVAL_FILE).read_text(encoding="utf-8")
                )
                if isinstance(od.get("accepted_custody_mode"), str):
                    selected_mode = od["accepted_custody_mode"]
            except Exception:
                pass

        pol_path = tooling_dir / "policy_metadata.json"
        pol_doc = json.loads(pol_path.read_text(encoding="utf-8"))
        pol_doc["status"] = policy_status
        pol_doc["policy_approval_status"] = policy_approval_status
        pol_doc["proposed_release_metadata"]["proposal_status"] = proposal_status
        pol_doc["proposed_release_metadata"]["release_id_status"] = proposal_status
        pol_doc["proposed_release_metadata"]["previous_release_id_status"] = (
            proposal_status
        )
        pol_doc["bundle_state"]["signed_ceremony_files_present"] = signed_present
        pol_doc["bundle_state"]["final_signed_bundle_sums_sha256"] = core_sums_sha
        pol_doc["governance_annex_state"].update(
            {
                "annex_sealed": annex_sealed,
                "governance_annex_sums_sha256": annex_sums_sha,
                "owner_approval_sha256": owner_sha,
                "custody_acceptance_sha256": custody_sha,
                "ceremony_receipt_sha256": ceremony_sha,
                "t1c_verification_sha256": t1c_sha,
                "authorized_owner_identity": owner_ident,
                "authorized_operator_identity": operator_ident,
            }
        )
        pol_doc["custody_and_isolation_disclosures"]["selected_custody_mode"] = (
            selected_mode
        )
        pol_path.write_bytes((json.dumps(pol_doc, indent=2) + "\n").encode("utf-8"))

        return GovernanceTrustAnchors(
            governance_annex_sums_sha256=annex_sums_sha,
            owner_approval_sha256=owner_sha,
            t1c_verification_sha256=t1c_sha,
            authorized_owner_identity=owner_ident,
            authorized_operator_identity=operator_ident,
        )

    def _build_ephemeral_signed_fixture(
        self,
        root: Path,
        *,
        owner_ident: str = "owner.approver@hrpartner.vn",
        operator_ident: str = "release.operator@hrpartner.vn",
        custodian_ident: str | None = None,
        t1c_ident: str = "t1c.auditor@hrpartner.vn",
        custody_mode: str = "independent_owner_offline_backup_verified",
    ) -> dict[str, Any]:
        """Builds a complete 12-core + 4-annex signed fixture in TempDir using an ephemeral key."""
        eff_custodian = custodian_ident or operator_ident
        tooling_dir = root / "tooling"
        tooling_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(
            DEFAULT_TOOLING_DIR / "policy_metadata.json",
            tooling_dir / "policy_metadata.json",
        )
        shutil.copyfile(
            DEFAULT_TOOLING_DIR / ADR_AMENDMENT_FILENAME,
            tooling_dir / ADR_AMENDMENT_FILENAME,
        )

        bundle_copy = tooling_dir / "bundles" / "b0089dd3"
        self._copy_public_inputs_only(DEFAULT_BUNDLE_DIR, bundle_copy)

        annex_dir = tooling_dir / "governance" / "b0089dd3"
        annex_dir.mkdir(parents=True, exist_ok=True)

        priv_path = root / "ephemeral-ceremony.key"
        pub_path = bundle_copy / "official-release-signing.pub"
        subprocess.run(
            [
                sys.executable,
                "-B",
                str(self.source_root / "deploy/release/release_manifest.py"),
                "keygen",
                "--private-key-out",
                str(priv_path),
                "--public-key-out",
                str(pub_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        pub_bytes = (
            pub_path.read_text(encoding="ascii").replace("\r\n", "\n").encode("ascii")
        )
        pub_path.write_bytes(pub_bytes)
        eph_fp = public_key_der_fp(pub_bytes.decode("ascii"))
        eph_pub_sha = file_sha(pub_path)

        # Recompute PUBLIC_INPUTS_SHA256SUMS.txt for ephemeral pubkey
        pub_lines = [
            f"{file_sha(bundle_copy / name)}  {name}"
            for name in sorted(PINNED_PUBLIC_INPUT_SHAS.keys())
        ]
        pub_sums_path = bundle_copy / PUBLIC_INPUTS_SUMS_FILE
        pub_sums_path.write_bytes(("\n".join(pub_lines) + "\n").encode("ascii"))
        eph_pub_sums_sha = file_sha(pub_sums_path)

        amend_path = tooling_dir / ADR_AMENDMENT_FILENAME
        amend_bytes = (
            amend_path.read_text(encoding="utf-8")
            .replace(OFFICIAL_FP, eph_fp)
            .replace("\r\n", "\n")
            .encode("utf-8")
        )
        amend_path.write_bytes(amend_bytes)
        amend_sha = hashlib.sha256(amend_bytes).hexdigest()

        pol_doc = json.loads(
            (tooling_dir / "policy_metadata.json").read_text(encoding="utf-8")
        )
        pol_doc["adr_amendment_reference"]["sha256"] = amend_sha
        pol_doc["candidate"]["official_public_key_der_spki_sha256"] = eph_fp
        pol_doc["candidate"]["official_public_key_pem_sha256"] = eph_pub_sha
        pol_doc["bundle_state"]["public_inputs_sums_sha256"] = eph_pub_sums_sha
        (tooling_dir / "policy_metadata.json").write_bytes(
            (json.dumps(pol_doc, indent=2) + "\n").encode("utf-8")
        )

        manifest_out = bundle_copy / "release-manifest.json"
        subprocess.run(
            [
                sys.executable,
                "-B",
                str(self.source_root / "deploy/release/release_manifest.py"),
                "generate",
                "--release-id",
                PROPOSED_RELEASE_ID,
                "--previous-release-id",
                PROPOSED_PREVIOUS_RELEASE_ID_INPUT,
                "--environment-scope",
                "production_candidate",
                "--lock",
                str(self.source_root / "deploy/images/release-lock.json"),
                "--build-manifest",
                str(bundle_copy / "build-manifest.json"),
                "--image-inspect",
                str(bundle_copy / "image-inspect-summary.json"),
                "--sbom-cyclonedx",
                str(bundle_copy / "sbom.cyclonedx.json"),
                "--sbom-spdx",
                str(bundle_copy / "sbom.spdx.json"),
                "--security-scan",
                str(bundle_copy / "security-scan-strict.json"),
                "--exceptions",
                str(bundle_copy / "cve-exceptions.json"),
                "--build-url",
                CANDIDATE_BUILD_RUN_URL,
                "--test-report-url",
                CANDIDATE_BUILD_RUN_URL,
                "--out",
                str(manifest_out),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        manifest_out.write_bytes(
            manifest_out.read_text(encoding="utf-8")
            .replace("\r\n", "\n")
            .encode("utf-8")
        )
        subprocess.run(
            [
                sys.executable,
                "-B",
                str(self.source_root / "deploy/release/release_manifest.py"),
                "sign",
                "--manifest",
                str(manifest_out),
                "--lock",
                str(self.source_root / "deploy/images/release-lock.json"),
                "--security-scan",
                str(bundle_copy / "security-scan-strict.json"),
                "--exceptions",
                str(bundle_copy / "cve-exceptions.json"),
                "--private-key-file",
                str(priv_path),
                "--sig-out",
                str(bundle_copy / "release-manifest.json.sig"),
                "--envelope-out",
                str(bundle_copy / "release-manifest.envelope.json"),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        for sf in SIGNED_CEREMONY_FILES:
            sp = bundle_copy / sf
            sp.write_bytes(
                sp.read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8")
            )

        m_doc = json.loads(manifest_out.read_text(encoding="utf-8"))
        e_doc = json.loads(
            (bundle_copy / "release-manifest.envelope.json").read_text(encoding="utf-8")
        )
        m_dt = datetime.fromisoformat(m_doc["created_at_utc"]).astimezone(timezone.utc)
        s_dt = datetime.fromisoformat(e_doc["signed_at_utc"]).astimezone(timezone.utc)

        t_ceremony_start = m_dt - timedelta(seconds=5)
        t_t1c_pre = t_ceremony_start - timedelta(minutes=2)
        t_custody = t_t1c_pre - timedelta(minutes=2)
        t_owner = t_custody - timedelta(minutes=5)
        t_backup = t_owner - timedelta(minutes=5)
        t_ceremony_done = s_dt + timedelta(seconds=10)
        t_t1c_post = t_ceremony_done + timedelta(minutes=1)
        eval_now = t_t1c_post + timedelta(minutes=1)

        core_sums_sha = self._recompute_core_sums(bundle_copy)
        manifest_sha = file_sha(manifest_out)
        sig_sha = file_sha(bundle_copy / "release-manifest.json.sig")
        env_sha = file_sha(bundle_copy / "release-manifest.envelope.json")

        candidate_block = {
            "source_commit_sha": CANDIDATE_SHA,
            "root_tree_sha": ROOT_TREE_SHA,
            "apps_tree_sha": APPS_TREE_SHA,
            "crm_cskh_tree_sha": CSKH_TREE_SHA,
            "image": IMAGE,
            "oci_config_image_id": IMAGE_ID,
            "key_id": "cskh-prod-ed25519-20261119",
            "official_public_key_der_spki_sha256": eph_fp,
            "official_public_key_pem_sha256": eph_pub_sha,
        }
        stmt_sha = hashlib.sha256(
            b"owner-signed-written-directive-b0089dd3"
        ).hexdigest()
        bkp_sha = hashlib.sha256(b"external-encrypted-hardware-usb-backup").hexdigest()

        custody_payload: dict[str, Any] = {}
        if custody_mode == "independent_owner_offline_backup_verified":
            custody_payload["independent_backup_evidence"] = {
                "storage_medium_description": "Offline FIPS-140 hardware encrypted USB vault in Owner safe",
                "stored_outside_signing_workstation": True,
                "backup_ciphertext_sha256": bkp_sha,
                "restore_verified_at_utc": t_backup.isoformat(),
                "authorize_delete_plaintext_release_signing_key": False,
            }
        else:
            custody_payload["same_machine_dpapi_risk_acceptance"] = {
                "single_host_profile_loss_risk_accepted": True,
                "host_principal": "DUONGPC\\Admin",
                "off_host_backup_required_for_selected_mode": False,
                "independent_off_host_backup_verified": False,
                "retain_existing_key_material": True,
                "authorize_delete_plaintext_release_signing_key": False,
                "risk_disclosure": "Owner accepts single-host/profile loss risk for same-user Windows DPAPI key custody.",
            }

        owner_doc = {
            "schema_version": OWNER_APPROVAL_SCHEMA,
            "approval_id": "OWN-APR-B0089DD3-20261203-01",
            "decision": "APPROVED",
            "approval_timing": "PRE_SIGNING_APPROVAL",
            "approved_by_role": "System_Owner",
            "approved_by_identity": owner_ident,
            "decided_at_utc": t_owner.isoformat(),
            "deploy_to_staging": False,
            "adr_amendment_document_id": ADR_AMENDMENT_DOC_ID,
            "adr_amendment_sha256": amend_sha,
            "candidate": candidate_block,
            "release_id": PROPOSED_RELEASE_ID,
            "previous_release_id": None,
            "previous_production_release_status": "PREVIOUS_PRODUCTION_RELEASE_UNRESOLVED",
            "authorized_operator_identity": operator_ident,
            "appointed_custodian_identity": eff_custodian,
            "accepted_custody_mode": custody_mode,
            "same_machine_acl_or_dpapi_is_independent_backup": False,
            **custody_payload,
            "raw_owner_statement": {
                "channel_or_medium": "Signed Owner directive memo #B0089DD3-01",
                "statement_sha256": stmt_sha,
            },
        }
        (annex_dir / OWNER_APPROVAL_FILE).write_bytes(
            (json.dumps(owner_doc, indent=2) + "\n").encode("utf-8")
        )
        owner_sha = file_sha(annex_dir / OWNER_APPROVAL_FILE)

        custody_doc = {
            "schema_version": CUSTODY_ACCEPTANCE_SCHEMA,
            "acceptance_id": "CUST-ACC-B0089DD3-20261203-01",
            "human_acceptance_confirmed": True,
            "deploy_to_staging": False,
            "custodian_identity": eff_custodian,
            "operator_identity": operator_ident,
            "accepted_at_utc": t_custody.isoformat(),
            "owner_approval_sha256": owner_sha,
            "adr_amendment_document_id": ADR_AMENDMENT_DOC_ID,
            "adr_amendment_sha256": amend_sha,
            "candidate": candidate_block,
            "release_id": PROPOSED_RELEASE_ID,
            "accepted_custody_mode": custody_mode,
            "same_machine_acl_or_dpapi_is_independent_backup": False,
            **custody_payload,
        }
        (annex_dir / CUSTODY_ACCEPTANCE_FILE).write_bytes(
            (json.dumps(custody_doc, indent=2) + "\n").encode("utf-8")
        )
        custody_sha = file_sha(annex_dir / CUSTODY_ACCEPTANCE_FILE)

        ceremony_doc = {
            "schema_version": CEREMONY_RECEIPT_SCHEMA,
            "ceremony_id": "CER-B0089DD3-20261203-01",
            "executed_by_operator_identity": operator_ident,
            "deploy_to_staging": False,
            "owner_approval_sha256": owner_sha,
            "custody_acceptance_sha256": custody_sha,
            "adr_amendment_document_id": ADR_AMENDMENT_DOC_ID,
            "adr_amendment_sha256": amend_sha,
            "candidate": candidate_block,
            "release_id": PROPOSED_RELEASE_ID,
            "previous_release_id": None,
            "ceremony_started_at_utc": t_ceremony_start.isoformat(),
            "manifest_created_at_utc": m_doc["created_at_utc"],
            "signed_at_utc": e_doc["signed_at_utc"],
            "ceremony_completed_at_utc": t_ceremony_done.isoformat(),
            "environment_scrubbed": True,
            "network_isolated": True,
            "private_key_written_to_logs_or_repo": False,
            "plaintext_pem_deleted": False,
            "manifest_sha256": manifest_sha,
            "signature_sha256": sig_sha,
            "envelope_sha256": env_sha,
            "core_bundle_sums_sha256": core_sums_sha,
        }
        (annex_dir / CEREMONY_RECEIPT_FILE).write_bytes(
            (json.dumps(ceremony_doc, indent=2) + "\n").encode("utf-8")
        )
        ceremony_sha = file_sha(annex_dir / CEREMONY_RECEIPT_FILE)

        t1c_doc = {
            "schema_version": T1C_VERIFICATION_SCHEMA,
            "verification_id": "T1C-VER-B0089DD3-20261203-01",
            "verifier_role": "T1C",
            "verifier_identity": t1c_ident,
            "verifier_independence_confirmed": True,
            "verification_status": "VERIFIED_AUTHENTIC_PRE_SIGNING_AND_CEREMONY",
            "owner_approval_authenticity_verified": True,
            "owner_authority_verified": True,
            "custody_acceptance_authenticity_verified": True,
            "ceremony_provenance_verified": True,
            "deploy_to_staging": False,
            "t1c_pre_signing_verified_at_utc": t1c_pre.isoformat()
            if (t1c_pre := t_t1c_pre)
            else "",
            "verified_at_utc": t_t1c_post.isoformat(),
            "verified_owner_identity": owner_ident,
            "verified_operator_identity": operator_ident,
            "verified_custodian_identity": eff_custodian,
            "verified_accepted_custody_mode": custody_mode,
            "verified_adr_amendment_document_id": ADR_AMENDMENT_DOC_ID,
            "verified_adr_amendment_sha256": amend_sha,
            "verified_owner_approval_sha256": owner_sha,
            "verified_custody_acceptance_sha256": custody_sha,
            "verified_ceremony_receipt_sha256": ceremony_sha,
            "verified_raw_owner_statement_sha256": stmt_sha,
            "verified_candidate": candidate_block,
            "verified_release_id": PROPOSED_RELEASE_ID,
            "verified_previous_release_id": None,
            "verified_manifest_sha256": manifest_sha,
            "verified_signature_sha256": sig_sha,
            "verified_envelope_sha256": env_sha,
            "verified_core_bundle_sums_sha256": core_sums_sha,
        }
        (annex_dir / T1C_VERIFICATION_FILE).write_bytes(
            (json.dumps(t1c_doc, indent=2) + "\n").encode("utf-8")
        )

        anchors = self._recompute_annex_and_policy(
            tooling_dir=tooling_dir,
            annex_dir=annex_dir,
            core_sums_sha=core_sums_sha,
            owner_ident=owner_ident,
            operator_ident=operator_ident,
        )
        return {
            "tooling_dir": tooling_dir,
            "bundle_dir": bundle_copy,
            "annex_dir": annex_dir,
            "core_sums_sha": core_sums_sha,
            "eph_fp": eph_fp,
            "amend_sha": amend_sha,
            "anchors": anchors,
            "owner_ident": owner_ident,
            "operator_ident": operator_ident,
            "eval_now": eval_now,
        }

    def test_bundle_staging_and_policy_metadata_invariants(self) -> None:
        self.assertEqual(
            FINAL_BUNDLE_SUMS_SHA,
            "726846723855a2ebf5a3faa4d81d4eaf0fa481cdd984140550f251a1f327d7e5",
        )
        self.assertEqual(
            PINNED_GOVERNANCE_ANNEX_SUMS_SHA,
            "78850c7b122ef004ebb630f9fd7674bbcc228e34d94bcb57b67800e2f2fe4148",
        )
        self.assertEqual(
            PINNED_OWNER_APPROVAL_SHA256,
            "356438bfb1152587be1e72d7960fd2bbfc2b19788e8424d931d8d4208a9452d0",
        )
        self.assertEqual(
            PINNED_T1C_VERIFICATION_SHA256,
            "e525e7e964101406a66524dd4d3aa23b4321a7cd273ca53f033727ff8cbbf675",
        )
        self.assertEqual(
            PINNED_AUTHORIZED_OWNER_IDENTITY, "T0:delegated-project-owner-session"
        )
        self.assertEqual(PINNED_AUTHORIZED_OPERATOR_IDENTITY, "duongltvp95-lang")

        bundle_files = {p.name for p in DEFAULT_BUNDLE_DIR.iterdir() if p.is_file()}
        expected_bundle_files = {
            *PINNED_PUBLIC_INPUT_SHAS.keys(),
            PUBLIC_INPUTS_SUMS_FILE,
            *SIGNED_CEREMONY_FILES,
            FINAL_BUNDLE_SUMS_FILE,
        }
        self.assertEqual(bundle_files, expected_bundle_files)
        self.assertEqual(len(bundle_files), 14)

        self.assertEqual(
            file_sha(DEFAULT_BUNDLE_DIR / FINAL_BUNDLE_SUMS_FILE),
            FINAL_BUNDLE_SUMS_SHA,
        )
        core_sums_lines = (
            (DEFAULT_BUNDLE_DIR / FINAL_BUNDLE_SUMS_FILE)
            .read_text(encoding="ascii")
            .splitlines()
        )
        self.assertEqual(len(core_sums_lines), 12)
        for line in core_sums_lines:
            exp_h, fname = line.split("  ", 1)
            self.assertEqual(file_sha(DEFAULT_BUNDLE_DIR / fname), exp_h)

        # Governance holds 4 sealed Stage-4 annex JSONs + GOVERNANCE_ANNEX_SHA256SUMS.txt
        self.assertTrue(DEFAULT_ANNEX_DIR.is_dir())
        annex_files = {p.name for p in DEFAULT_ANNEX_DIR.iterdir() if p.is_file()}
        self.assertEqual(
            annex_files,
            {
                OWNER_APPROVAL_FILE,
                CUSTODY_ACCEPTANCE_FILE,
                CEREMONY_RECEIPT_FILE,
                T1C_VERIFICATION_FILE,
                GOVERNANCE_ANNEX_SUMS_FILE,
            },
        )
        self.assertEqual(
            file_sha(DEFAULT_ANNEX_DIR / GOVERNANCE_ANNEX_SUMS_FILE),
            PINNED_GOVERNANCE_ANNEX_SUMS_SHA,
        )
        annex_sums_lines = (
            (DEFAULT_ANNEX_DIR / GOVERNANCE_ANNEX_SUMS_FILE)
            .read_text(encoding="ascii")
            .splitlines()
        )
        self.assertEqual(len(annex_sums_lines), 4)
        for line in annex_sums_lines:
            exp_h, fname = line.split("  ", 1)
            self.assertEqual(file_sha(DEFAULT_ANNEX_DIR / fname), exp_h)

        self.assertEqual(
            file_sha(DEFAULT_ANNEX_DIR / OWNER_APPROVAL_FILE),
            file_sha(DEFAULT_STAGING_DIR / OWNER_APPROVAL_FILE),
        )
        self.assertEqual(
            file_sha(DEFAULT_ANNEX_DIR / CUSTODY_ACCEPTANCE_FILE),
            file_sha(DEFAULT_STAGING_DIR / CUSTODY_ACCEPTANCE_FILE),
        )
        self.assertEqual(
            file_sha(DEFAULT_BUNDLE_DIR / "release-manifest.json"),
            file_sha(DEFAULT_STAGING_DIR / "release-manifest.json"),
        )

        staging_files = {p.name for p in DEFAULT_STAGING_DIR.iterdir() if p.is_file()}
        self.assertEqual(
            staging_files,
            {
                "pre-ceremony-dossier.json",
                "release-manifest.json",
                OWNER_APPROVAL_FILE,
                CUSTODY_ACCEPTANCE_FILE,
            },
        )

        pol_doc = json.loads(
            (DEFAULT_TOOLING_DIR / "policy_metadata.json").read_text(encoding="utf-8")
        )
        self.assertFalse(pol_doc["deploy_to_staging"])
        self.assertEqual(pol_doc["status"], "SIGNED_AND_SEALED")
        self.assertEqual(pol_doc["policy_approval_status"], "APPROVED_BY_SYSTEM_OWNER")
        self.assertTrue(pol_doc["bundle_state"]["signed_ceremony_files_present"])
        self.assertTrue(pol_doc["bundle_state"]["core_bundle_sealed"])
        self.assertEqual(
            pol_doc["bundle_state"]["final_signed_bundle_sums_sha256"],
            FINAL_BUNDLE_SUMS_SHA,
        )

        gov_state = pol_doc["governance_annex_state"]
        self.assertTrue(gov_state["annex_sealed"])
        self.assertEqual(
            gov_state["governance_annex_sums_sha256"], PINNED_GOVERNANCE_ANNEX_SUMS_SHA
        )
        self.assertEqual(
            gov_state["owner_approval_sha256"], PINNED_OWNER_APPROVAL_SHA256
        )
        self.assertEqual(
            gov_state["custody_acceptance_sha256"],
            file_sha(DEFAULT_ANNEX_DIR / CUSTODY_ACCEPTANCE_FILE),
        )
        self.assertEqual(
            gov_state["ceremony_receipt_sha256"],
            file_sha(DEFAULT_ANNEX_DIR / CEREMONY_RECEIPT_FILE),
        )
        self.assertEqual(
            gov_state["t1c_verification_sha256"], PINNED_T1C_VERIFICATION_SHA256
        )
        self.assertEqual(
            gov_state["authorized_owner_identity"], PINNED_AUTHORIZED_OWNER_IDENTITY
        )
        self.assertEqual(
            gov_state["authorized_operator_identity"],
            PINNED_AUTHORIZED_OPERATOR_IDENTITY,
        )

        prop = pol_doc["proposed_release_metadata"]
        self.assertEqual(prop["proposal_status"], "APPROVED_AND_LOCKED")
        self.assertEqual(prop["release_id"], PROPOSED_RELEASE_ID)
        self.assertEqual(prop["release_id_status"], "APPROVED_AND_LOCKED")
        self.assertIsNone(prop["previous_release_id_manifest"])
        self.assertEqual(prop["previous_release_id_status"], "APPROVED_AND_LOCKED")
        self.assertFalse(prop["deploy_to_staging"])
        basis = prop["previous_release_id_basis"]
        self.assertEqual(basis["git_tags_count"], 0)
        self.assertEqual(basis["github_releases_count"], 0)
        self.assertEqual(basis["p4_release_workflow_runs_count"], 0)
        self.assertEqual(basis["p4_production_workflow_runs_count"], 0)
        self.assertFalse(basis["prior_signed_p4_production_candidate_exists"])

        st_state = pol_doc["pre_ceremony_staging_state"]
        self.assertEqual(st_state["staging_phase"], STAGE_2_PHASE)
        self.assertTrue(st_state["owner_decision_issued"])
        self.assertTrue(st_state["human_role_confirmation_issued"])
        self.assertFalse(st_state["authority_anchors_self_asserted"])
        self.assertFalse(st_state["key_access_authorized_now"])
        self.assertFalse(st_state["signing_authorized_now"])
        self.assertFalse(st_state["awaiting_t1c_independent_verification_and_anchors"])

        s4_state = pol_doc["stage4_local_sealing_state"]
        self.assertEqual(
            s4_state["stage3_commit_sha"], "8d96575ffec36769f68692c950b8679abe2a82a0"
        )
        self.assertEqual(
            s4_state["t1c_verification_id"], "T1C-VER-B0089DD3-20261204-01"
        )
        self.assertTrue(s4_state["authority_anchors_pinned"])
        self.assertFalse(s4_state["push_performed"])
        self.assertFalse(s4_state["deploy_to_staging"])
        self.assertFalse(s4_state["g04_status_changed"])
        self.assertEqual(s4_state["g23_verdict"], "NO-GO")

        disc = pol_doc["custody_and_isolation_disclosures"]
        self.assertEqual(
            disc["selected_custody_mode"], "owner_accepted_same_machine_dpapi_custody"
        )
        self.assertTrue(disc["same_machine_dpapi_with_accepted_risk_allowed"])
        self.assertFalse(disc["off_host_backup_required_for_selected_dpapi_mode"])
        self.assertFalse(disc["plaintext_pem_deletion_authorized"])
        self.assertTrue(disc["retain_existing_key_material"])
        self.assertFalse(disc["g04_status_changed"])
        self.assertEqual(disc["g23_verdict"], "NO-GO")

        # Both raw operational evidence directories match byte-for-byte
        for ev_rel, expected_count in (
            ("p4-t0-signing-authorization-b0089dd3-20261203", 2),
            ("p4-ceremony-execution-b0089dd3-20261204", 4),
        ):
            ev_dir = REPO_ROOT / "deploy" / "release" / "evidence" / ev_rel
            sums_lines = (
                (ev_dir / "SHA256SUMS.txt").read_text(encoding="ascii").splitlines()
            )
            self.assertEqual(len(sums_lines), expected_count)
            for line in sums_lines:
                exp_h, fname = line.split("  ", 1)
                self.assertEqual(file_sha(ev_dir / fname), exp_h)

    def test_public_inputs_mode_and_stage3_and_prior_stage_guards(self) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k not in FORBIDDEN_ENV}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Real Stage 4 repository check via `--mode public-inputs`
            report = verify_public_inputs(
                self.source_root,
                DEFAULT_BUNDLE_DIR,
                root / "out",
                environ=clean_env,
            )
            self.assertEqual(report["status"], "SIGNED_AND_SEALED")
            self.assertTrue(report["signed"])
            self.assertTrue(report["official_signature_verified"])
            self.assertTrue(report["trust_anchors_pinned"])
            self.assertFalse(report["deploy_to_staging"])
            self.assertEqual(report["candidate_git_sha"], CANDIDATE_SHA)
            self.assertEqual(report["image"], IMAGE)
            self.assertEqual(report["image_id"], IMAGE_ID)
            self.assertEqual(report["proposed_release_id"], PROPOSED_RELEASE_ID)
            self.assertEqual(
                report["proposed_release_id_status"], "APPROVED_AND_LOCKED"
            )
            self.assertIsNone(report["proposed_previous_release_id"])
            self.assertEqual(
                report["proposed_previous_release_id_status"], "APPROVED_AND_LOCKED"
            )
            self.assertFalse(report["g04_status_changed"])
            self.assertEqual(report["g23_verdict"], "NO-GO")

            st_rep = report["pre_ceremony_staging_precheck"]
            self.assertEqual(st_rep["status"], "STAGED_UNANCHORED_AWAITING_T1C")
            self.assertEqual(st_rep["staging_phase"], STAGE_2_PHASE)
            self.assertEqual(st_rep["operator_identity"], "duongltvp95-lang")
            self.assertEqual(st_rep["custodian_identity"], "duongltvp95-lang")
            self.assertEqual(
                st_rep["accepted_custody_mode"],
                "owner_accepted_same_machine_dpapi_custody",
            )
            self.assertFalse(st_rep["plaintext_pem_deletion_authorized"])
            self.assertFalse(st_rep["authority_anchors_self_asserted"])
            self.assertFalse(st_rep["deploy_to_staging"])
            self.assertFalse(st_rep["key_access_performed"])
            self.assertFalse(st_rep["signing_performed"])
            self.assertFalse(st_rep["push_performed"])

            gov_rep = report["governance_and_ceremony"]
            self.assertEqual(gov_rep["status"], "VERIFIED")
            self.assertEqual(gov_rep["governance_annex_files_verified"], 4)
            self.assertEqual(gov_rep["ceremony_id"], "CER-B0089DD3-20261204-01")

            # Stage 4 negative: tampering T1C verification file in annex MUST FAIL in public-inputs too
            bad_s4_annex = root / "bad-s4-annex"
            shutil.copytree(DEFAULT_ANNEX_DIR, bad_s4_annex)
            t1c_p = bad_s4_annex / T1C_VERIFICATION_FILE
            t1c_doc = json.loads(t1c_p.read_text(encoding="utf-8"))
            t1c_doc["verification_id"] = "TAMPERED-STAGE4"
            t1c_p.write_bytes((json.dumps(t1c_doc, indent=2) + "\n").encode("utf-8"))
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                verify_public_inputs(
                    self.source_root,
                    DEFAULT_BUNDLE_DIR,
                    root / "out-bad-s4",
                    annex_dir=bad_s4_annex,
                    environ=clean_env,
                )

            # 2. Simulated Stage 3 unanchored regression check + negatives in TempDir
            s3_tooling = root / "s3-tooling"
            s3_tooling.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(
                DEFAULT_TOOLING_DIR / ADR_AMENDMENT_FILENAME,
                s3_tooling / ADR_AMENDMENT_FILENAME,
            )
            s3_pol = json.loads(
                (DEFAULT_TOOLING_DIR / "policy_metadata.json").read_text(
                    encoding="utf-8"
                )
            )
            s3_pol["status"] = STAGE_3_UNANCHORED_STATUS
            s3_pol["policy_approval_status"] = STAGE_3_POLICY_APPROVAL_STATUS
            s3_pol["proposed_release_metadata"]["proposal_status"] = "PROPOSED"
            s3_pol["proposed_release_metadata"]["release_id_status"] = "PROPOSED"
            s3_pol["proposed_release_metadata"]["previous_release_id_status"] = (
                "PROPOSED"
            )
            s3_pol["bundle_state"]["final_signed_bundle_sums_sha256"] = None
            s3_pol["governance_annex_state"].update(
                {
                    "annex_sealed": False,
                    "governance_annex_sums_sha256": None,
                    "owner_approval_sha256": None,
                    "custody_acceptance_sha256": None,
                    "ceremony_receipt_sha256": None,
                    "t1c_verification_sha256": None,
                    "authorized_owner_identity": None,
                    "authorized_operator_identity": None,
                }
            )
            (s3_tooling / "policy_metadata.json").write_bytes(
                (json.dumps(s3_pol, indent=2) + "\n").encode("utf-8")
            )
            s3_annex = root / "s3-annex"
            s3_annex.mkdir(parents=True, exist_ok=True)
            for fname in (
                OWNER_APPROVAL_FILE,
                CUSTODY_ACCEPTANCE_FILE,
                CEREMONY_RECEIPT_FILE,
            ):
                shutil.copyfile(DEFAULT_ANNEX_DIR / fname, s3_annex / fname)

            s3_report = verify_public_inputs(
                self.source_root,
                DEFAULT_BUNDLE_DIR,
                root / "out-s3",
                tooling_dir=s3_tooling,
                annex_dir=s3_annex,
                environ=clean_env,
            )
            self.assertEqual(s3_report["status"], STAGE_3_UNANCHORED_STATUS)
            s3_rep = s3_report["stage3_ceremony_precheck"]
            self.assertEqual(s3_rep["core_bundle_files_verified"], 12)
            self.assertEqual(s3_rep["governance_files_present"], 3)
            self.assertEqual(s3_rep["t1c_post_verification_status"], "PENDING")

            # Stage 3 negative 1: Injecting 4th T1C file into unanchored Stage 3 annex MUST FAIL
            bad_annex = root / "bad-annex-extra"
            shutil.copytree(s3_annex, bad_annex)
            (bad_annex / T1C_VERIFICATION_FILE).write_bytes(b"{}\n")
            with self.assertRaisesRegex(ValueError, "must contain exact 3 files"):
                verify_public_inputs(
                    self.source_root,
                    DEFAULT_BUNDLE_DIR,
                    root / "out-bad-annex-extra",
                    tooling_dir=s3_tooling,
                    annex_dir=bad_annex,
                    environ=clean_env,
                )

            # Stage 3 negative 2: Drift between Stage 2 owner approval and promoted governance copy MUST FAIL
            bad_owner_annex = root / "bad-annex-owner-drift"
            shutil.copytree(s3_annex, bad_owner_annex)
            oa_p = bad_owner_annex / OWNER_APPROVAL_FILE
            oa_doc = json.loads(oa_p.read_text(encoding="utf-8"))
            oa_doc["approval_id"] = "MODIFIED-AFTER-STAGE2"
            oa_p.write_bytes((json.dumps(oa_doc, indent=2) + "\n").encode("utf-8"))
            with self.assertRaisesRegex(
                ValueError, "differs from Stage 2 pre-ceremony"
            ):
                verify_public_inputs(
                    self.source_root,
                    DEFAULT_BUNDLE_DIR,
                    root / "out-bad-owner-drift",
                    tooling_dir=s3_tooling,
                    annex_dir=bad_owner_annex,
                    environ=clean_env,
                )

            # Guard 1: Breaking owner_approval_sha256 link in custody acceptance MUST FAIL
            bad_link = root / "bad-staging-link"
            shutil.copytree(DEFAULT_STAGING_DIR, bad_link)
            ca_path = bad_link / CUSTODY_ACCEPTANCE_FILE
            ca_doc = json.loads(ca_path.read_text(encoding="utf-8"))
            ca_doc["owner_approval_sha256"] = "0" * 64
            ca_path.write_bytes((json.dumps(ca_doc, indent=2) + "\n").encode("utf-8"))
            with self.assertRaisesRegex(
                ValueError, "custody_acceptance.owner_approval_sha256 mismatch"
            ):
                verify_public_inputs(
                    self.source_root,
                    DEFAULT_BUNDLE_DIR,
                    root / "out-bad-link",
                    staging_dir=bad_link,
                    environ=clean_env,
                )

            # Guard 2: Flipping deploy_to_staging=True in dossier MUST FAIL
            bad_deploy = root / "bad-staging-deploy"
            shutil.copytree(DEFAULT_STAGING_DIR, bad_deploy)
            ds_path = bad_deploy / "pre-ceremony-dossier.json"
            ds_doc = json.loads(ds_path.read_text(encoding="utf-8"))
            ds_doc["proposed_release_metadata"]["deploy_to_staging"] = True
            ds_path.write_bytes((json.dumps(ds_doc, indent=2) + "\n").encode("utf-8"))
            with self.assertRaisesRegex(ValueError, "deploy_to_staging"):
                verify_public_inputs(
                    self.source_root,
                    DEFAULT_BUNDLE_DIR,
                    root / "out-bad-deploy",
                    staging_dir=bad_deploy,
                    environ=clean_env,
                )

            # Guard 3: Synthetic Stage 1 template pre-asserting human_acceptance_confirmed=True MUST FAIL
            s1_bad = root / "stage1-bad-template"
            s1_bad.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(
                DEFAULT_STAGING_DIR / "release-manifest.json",
                s1_bad / "release-manifest.json",
            )
            amend_sha = file_sha(DEFAULT_TOOLING_DIR / ADR_AMENDMENT_FILENAME)
            base_dossier = json.loads(
                (DEFAULT_STAGING_DIR / "pre-ceremony-dossier.json").read_text(
                    encoding="utf-8"
                )
            )
            owner_tpl = {
                "schema_version": "cskh-p4-offline-signing-owner-approval-template-v1",
                "target_executed_schema_version": OWNER_APPROVAL_SCHEMA,
                "is_unexecuted_template": True,
                "decision": "PENDING_NOT_ISSUED",
                "key_access_authorized_now": False,
                "signing_authorized_now": False,
                "deploy_to_staging": False,
                "adr_amendment_document_id": ADR_AMENDMENT_DOC_ID,
                "adr_amendment_sha256": amend_sha,
                "candidate": base_dossier["candidate"],
                "proposed_release_metadata": base_dossier["proposed_release_metadata"],
            }
            cust_tpl = {
                "schema_version": "cskh-p4-offline-signing-custody-acceptance-template-v1",
                "target_executed_schema_version": CUSTODY_ACCEPTANCE_SCHEMA,
                "is_unexecuted_template": True,
                "human_acceptance_confirmed": True,
                "key_access_authorized_now": False,
                "signing_authorized_now": False,
                "deploy_to_staging": False,
                "adr_amendment_document_id": ADR_AMENDMENT_DOC_ID,
                "adr_amendment_sha256": amend_sha,
                "candidate": base_dossier["candidate"],
                "proposed_release_metadata": {
                    "release_id": PROPOSED_RELEASE_ID,
                    "release_id_status": "PROPOSED",
                    "previous_release_id": None,
                    "previous_release_id_status": "PROPOSED",
                    "previous_release_id_basis": base_dossier[
                        "proposed_release_metadata"
                    ]["previous_release_id_basis"],
                    "deploy_to_staging": False,
                },
                "role_confirmation_fields_to_populate_by_human": {
                    "human_acceptance_confirmed": False,
                    "key_custodian_role_confirmed": False,
                    "offline_signer_role_confirmed": False,
                },
            }
            (s1_bad / OWNER_TEMPLATE_FILE).write_bytes(
                (json.dumps(owner_tpl, indent=2) + "\n").encode("utf-8")
            )
            (s1_bad / CUSTODY_TEMPLATE_FILE).write_bytes(
                (json.dumps(cust_tpl, indent=2) + "\n").encode("utf-8")
            )
            base_dossier["staging_phase"] = STAGE_1_PHASE
            base_dossier["staged_artifacts"] = {
                "unsigned_release_manifest_sha256_integrity_only": file_sha(
                    s1_bad / "release-manifest.json"
                ),
                "owner_approval_template_sha256_integrity_only": file_sha(
                    s1_bad / OWNER_TEMPLATE_FILE
                ),
                "custody_acceptance_template_sha256_integrity_only": file_sha(
                    s1_bad / CUSTODY_TEMPLATE_FILE
                ),
            }
            (s1_bad / "pre-ceremony-dossier.json").write_bytes(
                (json.dumps(base_dossier, indent=2) + "\n").encode("utf-8")
            )
            with self.assertRaisesRegex(
                ValueError, "must NOT pre-assert human_acceptance_confirmed"
            ):
                verify_public_inputs(
                    self.source_root,
                    DEFAULT_BUNDLE_DIR,
                    root / "out-bad-s1",
                    staging_dir=s1_bad,
                    environ=clean_env,
                )

    def test_stage2_dossier_and_dpapi_promotion_with_pem_deletion_guard(self) -> None:
        """Promotes the real staged Stage 2 files in TempDir with an ephemeral key and tests PEM-deletion guard."""
        clean_env = {k: v for k, v in os.environ.items() if k not in FORBIDDEN_ENV}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Direct Stage 2 validation on actual repo staging dir
            s2_res = validate_pre_ceremony_staging_dossier(
                tooling_dir=DEFAULT_TOOLING_DIR,
                staging_dir=DEFAULT_STAGING_DIR,
                expected=verify_public_inputs.__globals__["CANDIDATE_BINDING"],
                expected_release_id=PROPOSED_RELEASE_ID,
                expected_migration_revision=EXPECTED_MIGRATION_REVISION,
                expected_kpi_version=EXPECTED_KPI_VERSION,
                expected_build_url=CANDIDATE_BUILD_RUN_URL,
            )
            self.assertEqual(s2_res["status"], "STAGED_UNANCHORED_AWAITING_T1C")
            self.assertEqual(s2_res["operator_identity"], "duongltvp95-lang")
            self.assertEqual(s2_res["custodian_identity"], "duongltvp95-lang")

            # 2. Promote REAL staged owner-offline-signing-approval.json + custody-and-operator-acceptance.json + release-manifest.json
            tooling_dir = root / "tooling"
            tooling_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(
                DEFAULT_TOOLING_DIR / "policy_metadata.json",
                tooling_dir / "policy_metadata.json",
            )
            shutil.copyfile(
                DEFAULT_TOOLING_DIR / ADR_AMENDMENT_FILENAME,
                tooling_dir / ADR_AMENDMENT_FILENAME,
            )
            bundle_copy = tooling_dir / "bundles" / "b0089dd3"
            self._copy_public_inputs_only(DEFAULT_BUNDLE_DIR, bundle_copy)
            annex_dir = tooling_dir / "governance" / "b0089dd3"
            annex_dir.mkdir(parents=True, exist_ok=True)

            priv_path = root / "eph.key"
            pub_path = bundle_copy / "official-release-signing.pub"
            subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(self.source_root / "deploy/release/release_manifest.py"),
                    "keygen",
                    "--private-key-out",
                    str(priv_path),
                    "--public-key-out",
                    str(pub_path),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            pub_bytes = (
                pub_path.read_text(encoding="ascii")
                .replace("\r\n", "\n")
                .encode("ascii")
            )
            pub_path.write_bytes(pub_bytes)
            eph_fp = public_key_der_fp(pub_bytes.decode("ascii"))
            eph_pub_sha = file_sha(pub_path)

            pub_lines = [
                f"{file_sha(bundle_copy / name)}  {name}"
                for name in sorted(PINNED_PUBLIC_INPUT_SHAS.keys())
            ]
            pub_sums_path = bundle_copy / PUBLIC_INPUTS_SUMS_FILE
            pub_sums_path.write_bytes(("\n".join(pub_lines) + "\n").encode("ascii"))
            eph_pub_sums_sha = file_sha(pub_sums_path)

            amend_path = tooling_dir / ADR_AMENDMENT_FILENAME
            amend_bytes = (
                amend_path.read_text(encoding="utf-8")
                .replace(OFFICIAL_FP, eph_fp)
                .replace("\r\n", "\n")
                .encode("utf-8")
            )
            amend_path.write_bytes(amend_bytes)
            amend_sha = hashlib.sha256(amend_bytes).hexdigest()

            pol_doc = json.loads(
                (tooling_dir / "policy_metadata.json").read_text(encoding="utf-8")
            )
            pol_doc["adr_amendment_reference"]["sha256"] = amend_sha
            pol_doc["candidate"]["official_public_key_der_spki_sha256"] = eph_fp
            pol_doc["candidate"]["official_public_key_pem_sha256"] = eph_pub_sha
            pol_doc["bundle_state"]["public_inputs_sums_sha256"] = eph_pub_sums_sha
            (tooling_dir / "policy_metadata.json").write_bytes(
                (json.dumps(pol_doc, indent=2) + "\n").encode("utf-8")
            )

            shutil.copyfile(
                DEFAULT_STAGING_DIR / "release-manifest.json",
                bundle_copy / "release-manifest.json",
            )
            apr_doc = json.loads(
                (DEFAULT_STAGING_DIR / OWNER_APPROVAL_FILE).read_text(encoding="utf-8")
            )
            apr_doc["adr_amendment_sha256"] = amend_sha
            apr_doc["candidate"]["official_public_key_der_spki_sha256"] = eph_fp
            apr_doc["candidate"]["official_public_key_pem_sha256"] = eph_pub_sha
            (annex_dir / OWNER_APPROVAL_FILE).write_bytes(
                (json.dumps(apr_doc, indent=2) + "\n").encode("utf-8")
            )
            owner_sha = file_sha(annex_dir / OWNER_APPROVAL_FILE)

            cust_doc = json.loads(
                (DEFAULT_STAGING_DIR / CUSTODY_ACCEPTANCE_FILE).read_text(
                    encoding="utf-8"
                )
            )
            cust_doc["owner_approval_sha256"] = owner_sha
            cust_doc["adr_amendment_sha256"] = amend_sha
            cust_doc["candidate"]["official_public_key_der_spki_sha256"] = eph_fp
            cust_doc["candidate"]["official_public_key_pem_sha256"] = eph_pub_sha
            (annex_dir / CUSTODY_ACCEPTANCE_FILE).write_bytes(
                (json.dumps(cust_doc, indent=2) + "\n").encode("utf-8")
            )
            custody_sha = file_sha(annex_dir / CUSTODY_ACCEPTANCE_FILE)

            subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(self.source_root / "deploy/release/release_manifest.py"),
                    "sign",
                    "--manifest",
                    str(bundle_copy / "release-manifest.json"),
                    "--lock",
                    str(self.source_root / "deploy/images/release-lock.json"),
                    "--security-scan",
                    str(bundle_copy / "security-scan-strict.json"),
                    "--exceptions",
                    str(bundle_copy / "cve-exceptions.json"),
                    "--private-key-file",
                    str(priv_path),
                    "--sig-out",
                    str(bundle_copy / "release-manifest.json.sig"),
                    "--envelope-out",
                    str(bundle_copy / "release-manifest.envelope.json"),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            for sf in SIGNED_CEREMONY_FILES:
                sp = bundle_copy / sf
                sp.write_bytes(
                    sp.read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8")
                )

            m_doc = json.loads(
                (bundle_copy / "release-manifest.json").read_text(encoding="utf-8")
            )
            e_doc = json.loads(
                (bundle_copy / "release-manifest.envelope.json").read_text(
                    encoding="utf-8"
                )
            )
            t_signed = datetime.fromisoformat(e_doc["signed_at_utc"]).astimezone(
                timezone.utc
            )
            t_start = t_signed - timedelta(seconds=2)
            t_t1c_pre = t_start - timedelta(seconds=5)
            t_done = t_signed + timedelta(seconds=5)
            t_t1c_post = t_done + timedelta(seconds=30)
            eval_now = t_t1c_post + timedelta(seconds=30)

            core_sums_sha = self._recompute_core_sums(bundle_copy)
            manifest_sha = file_sha(bundle_copy / "release-manifest.json")
            sig_sha = file_sha(bundle_copy / "release-manifest.json.sig")
            env_sha = file_sha(bundle_copy / "release-manifest.envelope.json")

            ceremony_doc = {
                "schema_version": CEREMONY_RECEIPT_SCHEMA,
                "ceremony_id": "CER-B0089DD3-DPAPI-TEST-01",
                "executed_by_operator_identity": "duongltvp95-lang",
                "deploy_to_staging": False,
                "owner_approval_sha256": owner_sha,
                "custody_acceptance_sha256": custody_sha,
                "adr_amendment_document_id": ADR_AMENDMENT_DOC_ID,
                "adr_amendment_sha256": amend_sha,
                "candidate": apr_doc["candidate"],
                "release_id": PROPOSED_RELEASE_ID,
                "previous_release_id": None,
                "ceremony_started_at_utc": t_start.isoformat(),
                "manifest_created_at_utc": m_doc["created_at_utc"],
                "signed_at_utc": e_doc["signed_at_utc"],
                "ceremony_completed_at_utc": t_done.isoformat(),
                "environment_scrubbed": True,
                "network_isolated": True,
                "private_key_written_to_logs_or_repo": False,
                "plaintext_pem_deleted": False,
                "manifest_sha256": manifest_sha,
                "signature_sha256": sig_sha,
                "envelope_sha256": env_sha,
                "core_bundle_sums_sha256": core_sums_sha,
            }
            (annex_dir / CEREMONY_RECEIPT_FILE).write_bytes(
                (json.dumps(ceremony_doc, indent=2) + "\n").encode("utf-8")
            )
            ceremony_sha = file_sha(annex_dir / CEREMONY_RECEIPT_FILE)

            t1c_doc = {
                "schema_version": T1C_VERIFICATION_SCHEMA,
                "verification_id": "T1C-VER-B0089DD3-DPAPI-TEST-01",
                "verifier_role": "T1C",
                "verifier_identity": "t1c.independent.auditor@example.org",
                "verifier_independence_confirmed": True,
                "verification_status": "VERIFIED_AUTHENTIC_PRE_SIGNING_AND_CEREMONY",
                "owner_approval_authenticity_verified": True,
                "owner_authority_verified": True,
                "custody_acceptance_authenticity_verified": True,
                "ceremony_provenance_verified": True,
                "deploy_to_staging": False,
                "t1c_pre_signing_verified_at_utc": t_t1c_pre.isoformat(),
                "verified_at_utc": t_t1c_post.isoformat(),
                "verified_owner_identity": apr_doc["approved_by_identity"],
                "verified_operator_identity": "duongltvp95-lang",
                "verified_custodian_identity": "duongltvp95-lang",
                "verified_accepted_custody_mode": "owner_accepted_same_machine_dpapi_custody",
                "verified_adr_amendment_document_id": ADR_AMENDMENT_DOC_ID,
                "verified_adr_amendment_sha256": amend_sha,
                "verified_owner_approval_sha256": owner_sha,
                "verified_custody_acceptance_sha256": custody_sha,
                "verified_ceremony_receipt_sha256": ceremony_sha,
                "verified_raw_owner_statement_sha256": apr_doc["raw_owner_statement"][
                    "statement_sha256"
                ],
                "verified_candidate": apr_doc["candidate"],
                "verified_release_id": PROPOSED_RELEASE_ID,
                "verified_previous_release_id": None,
                "verified_manifest_sha256": manifest_sha,
                "verified_signature_sha256": sig_sha,
                "verified_envelope_sha256": env_sha,
                "verified_core_bundle_sums_sha256": core_sums_sha,
            }
            (annex_dir / T1C_VERIFICATION_FILE).write_bytes(
                (json.dumps(t1c_doc, indent=2) + "\n").encode("utf-8")
            )
            anchors = self._recompute_annex_and_policy(
                tooling_dir=tooling_dir,
                annex_dir=annex_dir,
                core_sums_sha=core_sums_sha,
                owner_ident=apr_doc["approved_by_identity"],
                operator_ident="duongltvp95-lang",
            )

            ok_rep = verify_official_bundle(
                self.source_root,
                bundle_copy,
                root / "out-ok",
                tooling_dir=tooling_dir,
                annex_dir=annex_dir,
                environ=clean_env,
                eval_now=eval_now,
                _expected_bundle_sums_sha=core_sums_sha,
                _expected_public_key_fp=eph_fp,
                _governance_anchors=anchors,
            )
            self.assertEqual(ok_rep["status"], "PASS")
            self.assertFalse(ok_rep["deploy_to_staging"])

            ceremony_doc["plaintext_pem_deleted"] = True
            (annex_dir / CEREMONY_RECEIPT_FILE).write_bytes(
                (json.dumps(ceremony_doc, indent=2) + "\n").encode("utf-8")
            )
            t1c_doc["verified_ceremony_receipt_sha256"] = file_sha(
                annex_dir / CEREMONY_RECEIPT_FILE
            )
            (annex_dir / T1C_VERIFICATION_FILE).write_bytes(
                (json.dumps(t1c_doc, indent=2) + "\n").encode("utf-8")
            )
            bad_pem_anchors = self._recompute_annex_and_policy(
                tooling_dir=tooling_dir,
                annex_dir=annex_dir,
                core_sums_sha=core_sums_sha,
                owner_ident=apr_doc["approved_by_identity"],
                operator_ident="duongltvp95-lang",
            )
            with self.assertRaisesRegex(ValueError, "PEM deletion was not authorized"):
                verify_official_bundle(
                    self.source_root,
                    bundle_copy,
                    root / "out-bad-pem",
                    tooling_dir=tooling_dir,
                    annex_dir=annex_dir,
                    environ=clean_env,
                    eval_now=eval_now,
                    _expected_bundle_sums_sha=core_sums_sha,
                    _expected_public_key_fp=eph_fp,
                    _governance_anchors=bad_pem_anchors,
                )

    def test_official_verifier_stage4_pass_and_fail_closed_when_unanchored_or_missing(
        self,
    ) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k not in FORBIDDEN_ENV}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Real Stage 4 official verification (API + CLI `--mode official`) MUST PASS
            off_rep = verify_official_bundle(
                self.source_root,
                DEFAULT_BUNDLE_DIR,
                root / "out-official-real",
                environ=clean_env,
            )
            self.assertEqual(off_rep["status"], "PASS")
            self.assertTrue(off_rep["signed"])
            self.assertTrue(off_rep["official_signature_verified"])
            self.assertFalse(off_rep["deploy_to_staging"])
            self.assertEqual(off_rep["bundle_files_verified"], 12)
            self.assertEqual(off_rep["bundle_sums_sha256"], FINAL_BUNDLE_SUMS_SHA)
            self.assertEqual(off_rep["release_id"], PROPOSED_RELEASE_ID)
            self.assertIsNone(off_rep["previous_release_id"])
            self.assertEqual(off_rep["g23_verdict"], "NO-GO")
            gov_rep = off_rep["governance_and_ceremony"]
            self.assertEqual(gov_rep["status"], "VERIFIED")
            self.assertEqual(gov_rep["governance_annex_files_verified"], 4)
            self.assertEqual(
                gov_rep["governance_annex_sums_sha256"],
                PINNED_GOVERNANCE_ANNEX_SUMS_SHA,
            )
            self.assertEqual(
                gov_rep["owner_identity"], PINNED_AUTHORIZED_OWNER_IDENTITY
            )
            self.assertEqual(
                gov_rep["operator_identity"], PINNED_AUTHORIZED_OPERATOR_IDENTITY
            )
            self.assertEqual(
                gov_rep["t1c_verifier_identity"],
                "antigravity-t1c:7221202e-7ced-4391-b1f1-015142938603",
            )

            cli_res = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(_THIS_DIR / "verify_offline_signed_candidate.py"),
                    "--mode",
                    "official",
                    "--source-root",
                    str(self.source_root),
                    "--out-dir",
                    str(root / "out-cli"),
                ],
                text=True,
                capture_output=True,
                check=False,
                env=clean_env,
            )
            self.assertEqual(cli_res.returncode, 0, cli_res.stderr)
            cli_payload = json.loads(cli_res.stdout)
            self.assertEqual(cli_payload["status"], "PASS")
            self.assertTrue(cli_payload["official_signature_verified"])

            # 2. Fail-closed checks MUST still reject unset trust anchors or missing files
            with self.assertRaisesRegex(ValueError, "FINAL_BUNDLE_SUMS_SHA is unset"):
                verify_official_bundle(
                    self.source_root,
                    DEFAULT_BUNDLE_DIR,
                    root / "out1",
                    environ=clean_env,
                    _expected_bundle_sums_sha=None,
                )

            with self.assertRaisesRegex(
                ValueError, "PINNED_GOVERNANCE_ANNEX_SUMS_SHA is unset"
            ):
                verify_official_bundle(
                    self.source_root,
                    DEFAULT_BUNDLE_DIR,
                    root / "out-no-annex-anchor",
                    environ=clean_env,
                    _governance_anchors=GovernanceTrustAnchors(
                        governance_annex_sums_sha256=None,
                        owner_approval_sha256=PINNED_OWNER_APPROVAL_SHA256,
                        t1c_verification_sha256=PINNED_T1C_VERIFICATION_SHA256,
                        authorized_owner_identity=PINNED_AUTHORIZED_OWNER_IDENTITY,
                        authorized_operator_identity=PINNED_AUTHORIZED_OPERATOR_IDENTITY,
                    ),
                )

            fx = self._build_ephemeral_signed_fixture(root / "missing-case")
            (Path(fx["bundle_dir"]) / "release-manifest.json.sig").unlink()
            with self.assertRaisesRegex(ValueError, "Missing or empty required"):
                verify_official_bundle(
                    self.source_root,
                    Path(fx["bundle_dir"]),
                    root / "out2",
                    tooling_dir=Path(fx["tooling_dir"]),
                    annex_dir=Path(fx["annex_dir"]),
                    environ=clean_env,
                    eval_now=fx["eval_now"],
                    _expected_bundle_sums_sha=str(fx["core_sums_sha"]),
                    _expected_public_key_fp=str(fx["eph_fp"]),
                    _governance_anchors=fx["anchors"],
                )

    def test_placeholder_signature_and_wrong_public_key_are_rejected(self) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k not in FORBIDDEN_ENV}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fx = self._build_ephemeral_signed_fixture(root / "pk-case")
            bundle_copy = Path(fx["bundle_dir"])
            tooling_dir = Path(fx["tooling_dir"])
            annex_dir = Path(fx["annex_dir"])
            sums_sha = str(fx["core_sums_sha"])
            eph_fp = str(fx["eph_fp"])
            anchors = fx["anchors"]
            eval_now = fx["eval_now"]

            with self.assertRaisesRegex(
                ValueError, "Pinned public input official-release-signing.pub drifted"
            ):
                verify_official_bundle(
                    self.source_root,
                    bundle_copy,
                    root / "out-wrong-fp",
                    tooling_dir=tooling_dir,
                    annex_dir=annex_dir,
                    environ=clean_env,
                    eval_now=eval_now,
                    _expected_bundle_sums_sha=sums_sha,
                    _expected_public_key_fp=OFFICIAL_FP,
                    _governance_anchors=anchors,
                )

            forged_bundle = root / "forged-with-real-pub"
            shutil.copytree(bundle_copy, forged_bundle)
            shutil.copyfile(
                DEFAULT_BUNDLE_DIR / "official-release-signing.pub",
                forged_bundle / "official-release-signing.pub",
            )
            forged_sums_sha = self._recompute_core_sums(forged_bundle)
            with self.assertRaisesRegex(
                ValueError, "Signed manifest envelope consistency verification failed"
            ):
                verify_official_bundle(
                    self.source_root,
                    forged_bundle,
                    root / "out-forged",
                    tooling_dir=tooling_dir,
                    annex_dir=annex_dir,
                    environ=clean_env,
                    eval_now=eval_now,
                    _expected_bundle_sums_sha=forged_sums_sha,
                    _expected_public_key_fp=OFFICIAL_FP,
                    _governance_anchors=anchors,
                )

            ok_report = verify_official_bundle(
                self.source_root,
                bundle_copy,
                root / "out-ok",
                tooling_dir=tooling_dir,
                annex_dir=annex_dir,
                environ=clean_env,
                eval_now=eval_now,
                _expected_bundle_sums_sha=sums_sha,
                _expected_public_key_fp=eph_fp,
                _governance_anchors=anchors,
            )
            self.assertEqual(ok_report["status"], "PASS")
            self.assertEqual(ok_report["bundle_files_verified"], 12)
            self.assertEqual(
                ok_report["governance_and_ceremony"]["governance_annex_files_verified"],
                4,
            )

            bad_env = {
                **clean_env,
                "RELEASE_SIGNING_PUBLIC_KEY": (
                    DEFAULT_BUNDLE_DIR / "official-release-signing.pub"
                ).read_text(encoding="ascii"),
            }
            with self.assertRaisesRegex(
                ValueError, "vars.RELEASE_SIGNING_PUBLIC_KEY fingerprint mismatch"
            ):
                verify_official_bundle(
                    self.source_root,
                    bundle_copy,
                    root / "out-var-mismatch",
                    tooling_dir=tooling_dir,
                    annex_dir=annex_dir,
                    environ=bad_env,
                    eval_now=eval_now,
                    _expected_bundle_sums_sha=sums_sha,
                    _expected_public_key_fp=eph_fp,
                    _governance_anchors=anchors,
                )

            zero_sig_b64 = base64.b64encode(bytes(64)).decode("ascii")
            (bundle_copy / "release-manifest.json.sig").write_bytes(
                (zero_sig_b64 + "\n").encode("ascii")
            )
            zero_sums_sha = self._recompute_core_sums(bundle_copy)
            with self.assertRaisesRegex(ValueError, "all-zero Ed25519 signature"):
                verify_official_bundle(
                    self.source_root,
                    bundle_copy,
                    root / "out-zero",
                    tooling_dir=tooling_dir,
                    annex_dir=annex_dir,
                    environ=clean_env,
                    eval_now=eval_now,
                    _expected_bundle_sums_sha=zero_sums_sha,
                    _expected_public_key_fp=eph_fp,
                    _governance_anchors=anchors,
                )

    def test_ceremony_provenance_anti_self_anchoring_and_chronology_negatives(
        self,
    ) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k not in FORBIDDEN_ENV}

        # 1. Pending PROPOSED release_id status in official mode MUST FAIL
        with tempfile.TemporaryDirectory() as tmp:
            fx = self._build_ephemeral_signed_fixture(Path(tmp))
            anchors = self._recompute_annex_and_policy(
                tooling_dir=Path(fx["tooling_dir"]),
                annex_dir=Path(fx["annex_dir"]),
                core_sums_sha=str(fx["core_sums_sha"]),
                owner_ident=str(fx["owner_ident"]),
                operator_ident=str(fx["operator_ident"]),
                proposal_status="PROPOSED",
            )
            with self.assertRaisesRegex(ValueError, "APPROVED_AND_LOCKED"):
                verify_official_bundle(
                    self.source_root,
                    Path(fx["bundle_dir"]),
                    Path(tmp) / "out",
                    tooling_dir=Path(fx["tooling_dir"]),
                    annex_dir=Path(fx["annex_dir"]),
                    environ=clean_env,
                    eval_now=fx["eval_now"],
                    _expected_bundle_sums_sha=str(fx["core_sums_sha"]),
                    _expected_public_key_fp=str(fx["eph_fp"]),
                    _governance_anchors=anchors,
                )

        # 2. Missing T1C anchor or self-recomputed Owner approval hash MUST FAIL
        with tempfile.TemporaryDirectory() as tmp:
            fx = self._build_ephemeral_signed_fixture(Path(tmp))
            annex_dir = Path(fx["annex_dir"])
            tooling_dir = Path(fx["tooling_dir"])

            unanchored = GovernanceTrustAnchors(
                governance_annex_sums_sha256=fx["anchors"].governance_annex_sums_sha256,
                owner_approval_sha256=fx["anchors"].owner_approval_sha256,
                t1c_verification_sha256=None,
                authorized_owner_identity=str(fx["owner_ident"]),
                authorized_operator_identity=str(fx["operator_ident"]),
            )
            with self.assertRaisesRegex(
                ValueError, "PINNED_T1C_VERIFICATION_SHA256 is unset"
            ):
                verify_official_bundle(
                    self.source_root,
                    Path(fx["bundle_dir"]),
                    Path(tmp) / "out-unanchored",
                    tooling_dir=tooling_dir,
                    annex_dir=annex_dir,
                    environ=clean_env,
                    eval_now=fx["eval_now"],
                    _expected_bundle_sums_sha=str(fx["core_sums_sha"]),
                    _expected_public_key_fp=str(fx["eph_fp"]),
                    _governance_anchors=unanchored,
                )

            apr_file = annex_dir / OWNER_APPROVAL_FILE
            apr_doc = json.loads(apr_file.read_text(encoding="utf-8"))
            apr_doc["approval_id"] = "APR-SELF-SIGNED-BY-OPERATOR"
            apr_file.write_bytes((json.dumps(apr_doc, indent=2) + "\n").encode("utf-8"))
            self_recomputed = self._recompute_annex_and_policy(
                tooling_dir=tooling_dir,
                annex_dir=annex_dir,
                core_sums_sha=str(fx["core_sums_sha"]),
                owner_ident=str(fx["owner_ident"]),
                operator_ident=str(fx["operator_ident"]),
            )
            stale_pinned = GovernanceTrustAnchors(
                governance_annex_sums_sha256=self_recomputed.governance_annex_sums_sha256,
                owner_approval_sha256=fx["anchors"].owner_approval_sha256,
                t1c_verification_sha256=self_recomputed.t1c_verification_sha256,
                authorized_owner_identity=str(fx["owner_ident"]),
                authorized_operator_identity=str(fx["operator_ident"]),
            )
            with self.assertRaisesRegex(
                ValueError, "does not match pinned Owner approval anchor"
            ):
                verify_official_bundle(
                    self.source_root,
                    Path(fx["bundle_dir"]),
                    Path(tmp) / "out-self-hash",
                    tooling_dir=tooling_dir,
                    annex_dir=annex_dir,
                    environ=clean_env,
                    eval_now=fx["eval_now"],
                    _expected_bundle_sums_sha=str(fx["core_sums_sha"]),
                    _expected_public_key_fp=str(fx["eph_fp"]),
                    _governance_anchors=stale_pinned,
                )

        # 3. Pre-floor timestamp replay, 3-party collusion, role-only identity, duplicate JSON key -> FAIL
        with tempfile.TemporaryDirectory() as tmp:
            fx_replay = self._build_ephemeral_signed_fixture(Path(tmp) / "replay")
            apr_r = Path(fx_replay["annex_dir"]) / OWNER_APPROVAL_FILE
            apr_rd = json.loads(apr_r.read_text(encoding="utf-8"))
            apr_rd["decided_at_utc"] = "2026-11-28T13:07:24Z"
            apr_r.write_bytes((json.dumps(apr_rd, indent=2) + "\n").encode("utf-8"))
            rep_anchors = self._recompute_annex_and_policy(
                tooling_dir=Path(fx_replay["tooling_dir"]),
                annex_dir=Path(fx_replay["annex_dir"]),
                core_sums_sha=str(fx_replay["core_sums_sha"]),
                owner_ident=str(fx_replay["owner_ident"]),
                operator_ident=str(fx_replay["operator_ident"]),
            )
            with self.assertRaisesRegex(ValueError, "cross-candidate replay rejected"):
                verify_official_bundle(
                    self.source_root,
                    Path(fx_replay["bundle_dir"]),
                    Path(tmp) / "out-replay",
                    tooling_dir=Path(fx_replay["tooling_dir"]),
                    annex_dir=Path(fx_replay["annex_dir"]),
                    environ=clean_env,
                    eval_now=fx_replay["eval_now"],
                    _expected_bundle_sums_sha=str(fx_replay["core_sums_sha"]),
                    _expected_public_key_fp=str(fx_replay["eph_fp"]),
                    _governance_anchors=rep_anchors,
                )

            with self.assertRaisesRegex(ValueError, "3-party independence violation"):
                fx_collude = self._build_ephemeral_signed_fixture(
                    Path(tmp) / "collude",
                    operator_ident="same.person@hrpartner.vn",
                    t1c_ident="same.person@hrpartner.vn",
                )
                verify_official_bundle(
                    self.source_root,
                    Path(fx_collude["bundle_dir"]),
                    Path(tmp) / "out-collude",
                    tooling_dir=Path(fx_collude["tooling_dir"]),
                    annex_dir=Path(fx_collude["annex_dir"]),
                    environ=clean_env,
                    eval_now=fx_collude["eval_now"],
                    _expected_bundle_sums_sha=str(fx_collude["core_sums_sha"]),
                    _expected_public_key_fp=str(fx_collude["eph_fp"]),
                    _governance_anchors=fx_collude["anchors"],
                )

            with self.assertRaisesRegex(ValueError, "forbidden role-only"):
                fx_role = self._build_ephemeral_signed_fixture(
                    Path(tmp) / "role-id",
                    owner_ident="System_Owner",
                )
                verify_official_bundle(
                    self.source_root,
                    Path(fx_role["bundle_dir"]),
                    Path(tmp) / "out-role",
                    tooling_dir=Path(fx_role["tooling_dir"]),
                    annex_dir=Path(fx_role["annex_dir"]),
                    environ=clean_env,
                    eval_now=fx_role["eval_now"],
                    _expected_bundle_sums_sha=str(fx_role["core_sums_sha"]),
                    _expected_public_key_fp=str(fx_role["eph_fp"]),
                    _governance_anchors=fx_role["anchors"],
                )

            fx_dup = self._build_ephemeral_signed_fixture(Path(tmp) / "dup-key")
            apr_p = Path(fx_dup["annex_dir"]) / OWNER_APPROVAL_FILE
            raw_txt = apr_p.read_text(encoding="utf-8").replace(
                '"decision": "APPROVED",',
                '"decision": "REJECTED",\n  "decision": "APPROVED",',
                1,
            )
            apr_p.write_bytes(raw_txt.encode("utf-8"))
            dup_anchors = self._recompute_annex_and_policy(
                tooling_dir=Path(fx_dup["tooling_dir"]),
                annex_dir=Path(fx_dup["annex_dir"]),
                core_sums_sha=str(fx_dup["core_sums_sha"]),
                owner_ident=str(fx_dup["owner_ident"]),
                operator_ident=str(fx_dup["operator_ident"]),
            )
            with self.assertRaisesRegex(ValueError, "Duplicate JSON key"):
                verify_official_bundle(
                    self.source_root,
                    Path(fx_dup["bundle_dir"]),
                    Path(tmp) / "out-dup",
                    tooling_dir=Path(fx_dup["tooling_dir"]),
                    annex_dir=Path(fx_dup["annex_dir"]),
                    environ=clean_env,
                    eval_now=fx_dup["eval_now"],
                    _expected_bundle_sums_sha=str(fx_dup["core_sums_sha"]),
                    _expected_public_key_fp=str(fx_dup["eph_fp"]),
                    _governance_anchors=dup_anchors,
                )

        # 4. File-count drift, DPAPI disguised as off-host backup, & chronology violation -> FAIL
        with tempfile.TemporaryDirectory() as tmp:
            fx_cnt = self._build_ephemeral_signed_fixture(Path(tmp) / "cnt")
            (Path(fx_cnt["bundle_dir"]) / "extra-annex.json").write_bytes(b"{}\n")
            bad_core_sums = self._recompute_core_sums(Path(fx_cnt["bundle_dir"]))
            with self.assertRaisesRegex(
                ValueError, "must contain exact 12 verified files"
            ):
                verify_official_bundle(
                    self.source_root,
                    Path(fx_cnt["bundle_dir"]),
                    Path(tmp) / "out-13",
                    tooling_dir=Path(fx_cnt["tooling_dir"]),
                    annex_dir=Path(fx_cnt["annex_dir"]),
                    environ=clean_env,
                    eval_now=fx_cnt["eval_now"],
                    _expected_bundle_sums_sha=bad_core_sums,
                    _expected_public_key_fp=str(fx_cnt["eph_fp"]),
                    _governance_anchors=fx_cnt["anchors"],
                )

            fx_dpapi = self._build_ephemeral_signed_fixture(Path(tmp) / "dpapi-fake")
            apr_p2 = Path(fx_dpapi["annex_dir"]) / OWNER_APPROVAL_FILE
            apr_d2 = json.loads(apr_p2.read_text(encoding="utf-8"))
            apr_d2["independent_backup_evidence"]["backup_ciphertext_sha256"] = (
                KNOWN_SAME_MACHINE_DPAPI_SHA256
            )
            apr_p2.write_bytes((json.dumps(apr_d2, indent=2) + "\n").encode("utf-8"))
            dp_anchors = self._recompute_annex_and_policy(
                tooling_dir=Path(fx_dpapi["tooling_dir"]),
                annex_dir=Path(fx_dpapi["annex_dir"]),
                core_sums_sha=str(fx_dpapi["core_sums_sha"]),
                owner_ident=str(fx_dpapi["owner_ident"]),
                operator_ident=str(fx_dpapi["operator_ident"]),
            )
            with self.assertRaisesRegex(
                ValueError, "cannot claim same-machine DPAPI backup"
            ):
                verify_official_bundle(
                    self.source_root,
                    Path(fx_dpapi["bundle_dir"]),
                    Path(tmp) / "out-dpapi",
                    tooling_dir=Path(fx_dpapi["tooling_dir"]),
                    annex_dir=Path(fx_dpapi["annex_dir"]),
                    environ=clean_env,
                    eval_now=fx_dpapi["eval_now"],
                    _expected_bundle_sums_sha=str(fx_dpapi["core_sums_sha"]),
                    _expected_public_key_fp=str(fx_dpapi["eph_fp"]),
                    _governance_anchors=dp_anchors,
                )

            fx_time = self._build_ephemeral_signed_fixture(Path(tmp) / "bad-time")
            cer_pt = Path(fx_time["annex_dir"]) / CEREMONY_RECEIPT_FILE
            cer_dt_doc = json.loads(cer_pt.read_text(encoding="utf-8"))
            apr_pt = Path(fx_time["annex_dir"]) / OWNER_APPROVAL_FILE
            apr_dt_doc = json.loads(apr_pt.read_text(encoding="utf-8"))
            bad_start = (
                datetime.fromisoformat(apr_dt_doc["decided_at_utc"])
                - timedelta(minutes=2)
            ).isoformat()
            cer_dt_doc["ceremony_started_at_utc"] = bad_start
            cer_pt.write_bytes(
                (json.dumps(cer_dt_doc, indent=2) + "\n").encode("utf-8")
            )
            t1c_pt = Path(fx_time["annex_dir"]) / T1C_VERIFICATION_FILE
            t1c_dt_doc = json.loads(t1c_pt.read_text(encoding="utf-8"))
            t1c_dt_doc["verified_ceremony_receipt_sha256"] = file_sha(cer_pt)
            t1c_pt.write_bytes(
                (json.dumps(t1c_dt_doc, indent=2) + "\n").encode("utf-8")
            )
            time_anchors = self._recompute_annex_and_policy(
                tooling_dir=Path(fx_time["tooling_dir"]),
                annex_dir=Path(fx_time["annex_dir"]),
                core_sums_sha=str(fx_time["core_sums_sha"]),
                owner_ident=str(fx_time["owner_ident"]),
                operator_ident=str(fx_time["operator_ident"]),
            )
            with self.assertRaisesRegex(
                ValueError, "must strictly precede ceremony_started_at_utc"
            ):
                verify_official_bundle(
                    self.source_root,
                    Path(fx_time["bundle_dir"]),
                    Path(tmp) / "out-time",
                    tooling_dir=Path(fx_time["tooling_dir"]),
                    annex_dir=Path(fx_time["annex_dir"]),
                    environ=clean_env,
                    eval_now=fx_time["eval_now"],
                    _expected_bundle_sums_sha=str(fx_time["core_sums_sha"]),
                    _expected_public_key_fp=str(fx_time["eph_fp"]),
                    _governance_anchors=time_anchors,
                )

    def test_wrong_source_commit_and_dirty_checkout_are_rejected(self) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k not in FORBIDDEN_ENV}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wrong_wt = root / "wrong-sha-wt"
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(REPO_ROOT),
                    "worktree",
                    "add",
                    "--detach",
                    str(wrong_wt),
                    PARENT_MAIN_SHA,
                ],
                check=True,
                capture_output=True,
            )
            try:
                with self.assertRaisesRegex(ValueError, "Candidate checkout HEAD"):
                    verify_public_inputs(
                        wrong_wt,
                        DEFAULT_BUNDLE_DIR,
                        root / "out-wrong-sha",
                        environ=clean_env,
                    )
            finally:
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(REPO_ROOT),
                        "worktree",
                        "remove",
                        "--force",
                        str(wrong_wt),
                    ],
                    check=False,
                    capture_output=True,
                )

            dirty_wt = root / "dirty-wt"
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(REPO_ROOT),
                    "worktree",
                    "add",
                    "--detach",
                    str(dirty_wt),
                    CANDIDATE_SHA,
                ],
                check=True,
                capture_output=True,
            )
            try:
                target_file = dirty_wt / "deploy/images/release-lock.json"
                target_file.write_bytes(target_file.read_bytes() + b"\n")
                with self.assertRaisesRegex(ValueError, "tracked modifications"):
                    verify_public_inputs(
                        dirty_wt,
                        DEFAULT_BUNDLE_DIR,
                        root / "out-dirty",
                        environ=clean_env,
                    )
            finally:
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(REPO_ROOT),
                        "worktree",
                        "remove",
                        "--force",
                        str(dirty_wt),
                    ],
                    check=False,
                    capture_output=True,
                )

    def test_wrong_digest_and_checksum_tampering_are_rejected(self) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k not in FORBIDDEN_ENV}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tampered_pub = root / "pub-tampered"
            self._copy_public_inputs_only(DEFAULT_BUNDLE_DIR, tampered_pub)
            bm = tampered_pub / "build-manifest.json"
            bm.write_bytes(bm.read_bytes() + b" ")
            with self.assertRaisesRegex(ValueError, "Bundle checksum mismatch"):
                verify_public_inputs(
                    self.source_root,
                    tampered_pub,
                    root / "out1",
                    environ=clean_env,
                )

            extra_pub = root / "pub-placeholder"
            self._copy_public_inputs_only(DEFAULT_BUNDLE_DIR, extra_pub)
            (extra_pub / "release-manifest.json.sig").write_bytes(b"placeholder\n")
            with self.assertRaisesRegex(ValueError, "unexpected/placeholder files"):
                verify_public_inputs(
                    self.source_root,
                    extra_pub,
                    root / "out2",
                    environ=clean_env,
                )

            fx = self._build_ephemeral_signed_fixture(root / "bad-digest")
            bundle_copy = Path(fx["bundle_dir"])
            manifest_file = bundle_copy / "release-manifest.json"
            m_doc = json.loads(manifest_file.read_text(encoding="utf-8"))
            m_doc["image"] = "ghcr.io/nobita6986/crm-cskh@sha256:" + ("f" * 64)
            manifest_file.write_bytes(
                (json.dumps(m_doc, indent=2) + "\n").encode("utf-8")
            )
            bad_sums = self._recompute_core_sums(bundle_copy)
            with self.assertRaisesRegex(ValueError, "Manifest image digest mismatch"):
                verify_official_bundle(
                    self.source_root,
                    bundle_copy,
                    root / "out3",
                    tooling_dir=Path(fx["tooling_dir"]),
                    annex_dir=Path(fx["annex_dir"]),
                    environ=clean_env,
                    eval_now=fx["eval_now"],
                    _expected_bundle_sums_sha=bad_sums,
                    _expected_public_key_fp=str(fx["eph_fp"]),
                    _governance_anchors=fx["anchors"],
                )

    def test_forbidden_secret_env_and_private_key_in_bundle_fail_closed(self) -> None:
        base_env = {k: v for k, v in os.environ.items() if k not in FORBIDDEN_ENV}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for secret_var in (
                "RELEASE_SIGNING_PRIVATE_KEY",
                "REGISTRY_PUSH_TOKEN",
                "REGISTRY_PULL_TOKEN",
                "STAGING_SSH_PRIVATE_KEY",
                "PROD_SSH_PRIVATE_KEY",
                "SSH_AUTH_SOCK",
            ):
                contaminated = {**base_env, secret_var: "non-empty-secret"}
                with self.assertRaisesRegex(ValueError, "forbidden privileged"):
                    verify_public_inputs(
                        self.source_root,
                        DEFAULT_BUNDLE_DIR,
                        root / f"out-{secret_var}",
                        environ=contaminated,
                    )
                with self.assertRaisesRegex(ValueError, "forbidden privileged"):
                    verify_official_bundle(
                        self.source_root,
                        DEFAULT_BUNDLE_DIR,
                        root / f"off-{secret_var}",
                        environ=contaminated,
                    )

            leaked_bundle = root / "leaked-bundle"
            self._copy_public_inputs_only(DEFAULT_BUNDLE_DIR, leaked_bundle)
            marker = b"-----BEGIN " + b"PRIVATE KEY-----\nREDACTED\n"
            (leaked_bundle / "pyjwt-METADATA.txt").write_bytes(marker)
            sums_lines = [
                f"{file_sha(p)}  {p.name}"
                for p in sorted(leaked_bundle.iterdir(), key=lambda x: x.name)
                if p.is_file() and p.name != PUBLIC_INPUTS_SUMS_FILE
            ]
            (leaked_bundle / PUBLIC_INPUTS_SUMS_FILE).write_bytes(
                ("\n".join(sums_lines) + "\n").encode("ascii")
            )
            from verify_offline_signed_candidate import _read_and_verify_sums_file

            with self.assertRaisesRegex(ValueError, "Forbidden private-key marker"):
                _read_and_verify_sums_file(
                    leaked_bundle,
                    PUBLIC_INPUTS_SUMS_FILE,
                    file_sha(leaked_bundle / PUBLIC_INPUTS_SUMS_FILE),
                )

    def test_registry_oci_manifest_config_and_label_verification(self) -> None:
        import verify_offline_signed_candidate as mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            urlopen_ok, idx_digest, cfg_digest = _make_mock_ghcr_urlopen()
            orig_manifest, orig_id, orig_img = (
                mod.IMAGE_MANIFEST_SHA,
                mod.IMAGE_ID,
                mod.IMAGE,
            )
            try:
                mod.IMAGE_MANIFEST_SHA = idx_digest
                mod.IMAGE_ID = cfg_digest
                mod.IMAGE = f"ghcr.io/nobita6986/crm-cskh@{idx_digest}"
                res = verify_registry(root / "reg-ok", urlopen_fn=urlopen_ok)
                self.assertEqual(res["status"], "VERIFIED")
                self.assertEqual(res["oci_config_digest"], cfg_digest)

                wrong_cfg_urlopen, idx_w, cfg_w = _make_mock_ghcr_urlopen(
                    wrong_manifest_config_digest="sha256:" + ("0" * 64)
                )
                mod.IMAGE_MANIFEST_SHA = idx_w
                mod.IMAGE_ID = cfg_w
                with self.assertRaisesRegex(
                    ValueError, "Registry OCI config digest mismatch"
                ):
                    verify_registry(
                        root / "reg-wrong-cfg", urlopen_fn=wrong_cfg_urlopen
                    )

                bad_urlopen, idx2, cfg2 = _make_mock_ghcr_urlopen(
                    corrupt_config_blob=True
                )
                mod.IMAGE_MANIFEST_SHA = idx2
                mod.IMAGE_ID = cfg2
                with self.assertRaisesRegex(
                    ValueError, "OCI config blob SHA-256 mismatch"
                ):
                    verify_registry(root / "reg-corrupt", urlopen_fn=bad_urlopen)

                lbl_urlopen, idx3, cfg3 = _make_mock_ghcr_urlopen(
                    config_labels_override={
                        "org.opencontainers.image.revision": PARENT_MAIN_SHA
                    }
                )
                mod.IMAGE_MANIFEST_SHA = idx3
                mod.IMAGE_ID = cfg3
                with self.assertRaisesRegex(
                    ValueError, "OCI config revision label mismatch"
                ):
                    verify_registry(root / "reg-bad-label", urlopen_fn=lbl_urlopen)
            finally:
                mod.IMAGE_MANIFEST_SHA = orig_manifest
                mod.IMAGE_ID = orig_id
                mod.IMAGE = orig_img

    def test_live_trivy_freshness_and_containerd_config_digest_guards(self) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k not in FORBIDDEN_ENV}

        base_inspect = {
            "Id": IMAGE_MANIFEST_SHA,
            "RepoDigests": [IMAGE],
            "Config": {
                "Labels": {
                    "org.opencontainers.image.revision": CANDIDATE_SHA,
                    "io.cskh.apps_tree_sha": APPS_TREE_SHA,
                    "io.cskh.crm_cskh_tree_sha": CSKH_TREE_SHA,
                }
            },
        }
        prov = verify_pulled_image_provenance(
            base_inspect, verified_oci_config_digest=IMAGE_ID
        )
        self.assertEqual(prov["daemon_store_mode"], "containerd")
        self.assertEqual(prov["verified_oci_config_digest"], IMAGE_ID)

        with self.assertRaisesRegex(ValueError, "OCI config digest mismatch"):
            verify_pulled_image_provenance(
                base_inspect, verified_oci_config_digest=IMAGE_MANIFEST_SHA
            )

        eval_now = datetime(2026, 12, 3, 9, 30, 0, tzinfo=timezone.utc)
        omit_sentinel = object()

        def seed_scan(
            out_dir: Path,
            *,
            db_age_hours: float = 2.0,
            inject_critical: bool = False,
            trivy_image_id: str = IMAGE_ID,
            ver_cfg_digest: object = IMAGE_ID,
        ) -> None:
            out_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(
                DEFAULT_BUNDLE_DIR / "pyjwt-METADATA.txt",
                out_dir / "pyjwt-METADATA.txt",
            )
            scan_dt = eval_now - timedelta(minutes=3)
            db_dt = scan_dt - timedelta(hours=db_age_hours)
            ver_payload: dict[str, object] = {
                "Version": EXPECTED_TRIVY_VERSION,
                "PinnedTrivyImage": TRIVY_IMAGE,
                "PulledTrivyImageID": "sha256:" + ("a" * 64),
            }
            if ver_cfg_digest is not omit_sentinel:
                ver_payload["VerifiedCandidateOciConfigDigest"] = ver_cfg_digest
            (out_dir / "trivy-version.json").write_bytes(
                (json.dumps(ver_payload) + "\n").encode("utf-8")
            )
            (out_dir / "trivy-db-metadata.json").write_bytes(
                (
                    json.dumps(
                        {
                            "Version": 2,
                            "UpdatedAt": db_dt.strftime("%Y-%m-%dT%H:%M:%S.123456Z"),
                            "NextUpdate": (db_dt + timedelta(hours=12)).strftime(
                                "%Y-%m-%dT%H:%M:%SZ"
                            ),
                            "DownloadedAt": scan_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
            trivy_doc = json.loads(
                (DEFAULT_BUNDLE_DIR / "trivy-image.json").read_text(encoding="utf-8")
            )
            trivy_doc["CreatedAt"] = scan_dt.strftime("%Y-%m-%dT%H:%M:%S.654321Z")
            trivy_doc["ArtifactName"] = IMAGE
            trivy_doc.setdefault("Metadata", {})["ImageID"] = trivy_image_id
            trivy_doc["Metadata"]["RepoDigests"] = [IMAGE]
            if inject_critical:
                trivy_doc["Results"][0].setdefault("Vulnerabilities", []).append(
                    {
                        "VulnerabilityID": "CVE-2026-99999",
                        "PkgName": "openssl",
                        "InstalledVersion": "3.5.4-1",
                        "FixedVersion": "3.5.4-2",
                        "Severity": "CRITICAL",
                    }
                )
            (out_dir / "trivy-image-fresh.json").write_bytes(
                (json.dumps(trivy_doc) + "\n").encode("utf-8")
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seed_scan(root / "fresh", db_age_hours=2.5)
            rep_ok = evaluate_live_trivy_freshness(
                self.source_root,
                root / "fresh",
                eval_now=eval_now,
                environ=clean_env,
            )
            self.assertEqual(rep_ok["status"], "PASS")
            self.assertTrue(rep_ok["bundle_untouched"])

            for idx, bad_val in enumerate(
                (omit_sentinel, None, "", "   ", IMAGE_MANIFEST_SHA)
            ):
                case_dir = root / f"bad-ver-cfg-{idx}"
                seed_scan(case_dir, db_age_hours=2.0, ver_cfg_digest=bad_val)
                with self.assertRaisesRegex(
                    ValueError, "VerifiedCandidateOciConfigDigest"
                ):
                    evaluate_live_trivy_freshness(
                        self.source_root,
                        case_dir,
                        eval_now=eval_now,
                        environ=clean_env,
                    )

            seed_scan(
                root / "bad-meta-id",
                db_age_hours=2.0,
                ver_cfg_digest=IMAGE_ID,
                trivy_image_id=IMAGE_MANIFEST_SHA,
            )
            with self.assertRaisesRegex(
                ValueError, "Trivy OCI config ImageID mismatch"
            ):
                evaluate_live_trivy_freshness(
                    self.source_root,
                    root / "bad-meta-id",
                    eval_now=eval_now,
                    environ=clean_env,
                )

            seed_scan(root / "stale", db_age_hours=26.0)
            rep_stale = evaluate_live_trivy_freshness(
                self.source_root,
                root / "stale",
                eval_now=eval_now,
                environ=clean_env,
            )
            self.assertEqual(rep_stale["status"], "FAIL")

            seed_scan(root / "crit", db_age_hours=1.0, inject_critical=True)
            rep_crit = evaluate_live_trivy_freshness(
                self.source_root,
                root / "crit",
                eval_now=eval_now,
                environ=clean_env,
            )
            self.assertEqual(rep_crit["status"], "FAIL")

            with self.assertRaisesRegex(ValueError, "strictly separate"):
                evaluate_live_trivy_freshness(
                    self.source_root,
                    DEFAULT_BUNDLE_DIR,
                    eval_now=eval_now,
                    environ=clean_env,
                )

    def test_live_trivy_in_container_cache_artifact_export_and_fail_closed_guards(
        self,
    ) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k not in FORBIDDEN_ENV}
        eval_now = datetime.now(timezone.utc)
        scan_dt = eval_now - timedelta(minutes=2)
        db_dt = scan_dt - timedelta(hours=1.5)
        pyjwt_bytes = (DEFAULT_BUNDLE_DIR / "pyjwt-METADATA.txt").read_bytes()
        base_trivy_doc = json.loads(
            (DEFAULT_BUNDLE_DIR / "trivy-image.json").read_text(encoding="utf-8")
        )
        base_trivy_doc["CreatedAt"] = scan_dt.strftime("%Y-%m-%dT%H:%M:%S.123456Z")
        base_trivy_doc["ArtifactName"] = IMAGE
        base_trivy_doc.setdefault("Metadata", {})["ImageID"] = IMAGE_ID
        base_trivy_doc["Metadata"]["RepoDigests"] = [IMAGE]
        db_meta_payload = {
            "Version": 2,
            "UpdatedAt": db_dt.strftime("%Y-%m-%dT%H:%M:%S.123456Z"),
            "NextUpdate": (db_dt + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "DownloadedAt": scan_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        inspect_json = json.dumps(
            [
                {
                    "Id": IMAGE_ID,
                    "RepoDigests": [IMAGE],
                    "Config": {
                        "Labels": {
                            "org.opencontainers.image.revision": CANDIDATE_SHA,
                            "io.cskh.apps_tree_sha": APPS_TREE_SHA,
                            "io.cskh.crm_cskh_tree_sha": CSKH_TREE_SHA,
                        }
                    },
                }
            ]
        )
        trivy_ver_json = json.dumps({"Version": EXPECTED_TRIVY_VERSION})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Positive regression: cache stays inside Trivy container (no host :/root/.cache mount)
            #    and both trivy-image-fresh.json + trivy-db-metadata.json are exported in one scan.
            out_ok = root / "scan-ok"
            out_ok.mkdir(parents=True, exist_ok=True)
            (out_ok / "trivy-db-metadata.json").write_bytes(b'{"stale":true}\n')
            captured_cmds: list[list[str]] = []

            def fake_run_ok(
                cmd: list[str], **_kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                captured_cmds.append(cmd)
                if len(cmd) >= 2 and cmd[0] == "docker" and cmd[1] == "run":
                    (out_ok / "trivy-image-fresh.json").write_bytes(
                        (json.dumps(base_trivy_doc) + "\n").encode("utf-8")
                    )
                    (out_ok / "trivy-db-metadata.json").write_bytes(
                        (json.dumps(db_meta_payload) + "\n").encode("utf-8")
                    )
                return subprocess.CompletedProcess(cmd, 0)

            def fake_check_output(cmd: list[str], **_kwargs: object) -> object:
                if cmd[:3] == ["docker", "image", "inspect"] and "-f" in cmd:
                    return "sha256:" + ("a" * 64) + "\n"
                if cmd[:3] == ["docker", "image", "inspect"]:
                    return inspect_json
                if cmd[:3] == ["docker", "run", "--rm"] and "version" in cmd:
                    return trivy_ver_json
                if cmd[:3] == ["docker", "run", "--rm"]:
                    return pyjwt_bytes
                raise AssertionError(f"Unexpected check_output cmd: {cmd}")

            with (
                mock.patch(
                    "verify_live_trivy_freshness.verify_registry",
                    return_value={"status": "VERIFIED", "oci_config_digest": IMAGE_ID},
                ),
                mock.patch(
                    "verify_live_trivy_freshness.subprocess.run",
                    side_effect=fake_run_ok,
                ),
                mock.patch(
                    "verify_live_trivy_freshness.subprocess.check_output",
                    side_effect=fake_check_output,
                ),
            ):
                run_live_docker_trivy_scan(out_ok, environ=clean_env)

            docker_run_cmds = [c for c in captured_cmds if c[:2] == ["docker", "run"]]
            self.assertEqual(len(docker_run_cmds), 1)
            run_cmd = docker_run_cmds[0]
            self.assertNotIn("/root/.cache", " ".join(run_cmd))
            self.assertIn("--entrypoint", run_cmd)
            self.assertIn("/bin/sh", run_cmd)
            self.assertIn("--cache-dir /tmp/trivy-cache", " ".join(run_cmd))
            self.assertIn("/scan-out/trivy-db-metadata.json", " ".join(run_cmd))
            self.assertEqual(
                json.loads((out_ok / "trivy-db-metadata.json").read_text("utf-8"))[
                    "UpdatedAt"
                ],
                db_meta_payload["UpdatedAt"],
            )

            rep_ok = evaluate_live_trivy_freshness(
                self.source_root,
                out_ok,
                eval_now=eval_now,
                environ=clean_env,
            )
            self.assertEqual(rep_ok["status"], "PASS")
            self.assertTrue(rep_ok["db_freshness"]["within_threshold"])
            self.assertEqual(rep_ok["strict_security_gate"]["status"], "PASS")

            # 2. Failed container scan (e.g., scan error or missing DB metadata inside container)
            #    MUST purge stale files and raise CalledProcessError.
            out_fail = root / "scan-fail"
            out_fail.mkdir(parents=True, exist_ok=True)
            stale_meta = out_fail / "trivy-db-metadata.json"
            stale_meta.write_bytes(b'{"stale":true}\n')

            def fake_run_fail(
                cmd: list[str], **_kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                if cmd[:2] == ["docker", "run"]:
                    raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with (
                mock.patch(
                    "verify_live_trivy_freshness.verify_registry",
                    return_value={"status": "VERIFIED", "oci_config_digest": IMAGE_ID},
                ),
                mock.patch(
                    "verify_live_trivy_freshness.subprocess.run",
                    side_effect=fake_run_fail,
                ),
                mock.patch(
                    "verify_live_trivy_freshness.subprocess.check_output",
                    side_effect=fake_check_output,
                ),
            ):
                with self.assertRaises(subprocess.CalledProcessError):
                    run_live_docker_trivy_scan(out_fail, environ=clean_env)
            self.assertFalse(stale_meta.exists())

            # 3. Missing trivy-db-metadata.json even when container exits 0 MUST fail closed
            out_missing_meta = root / "scan-missing-meta"
            out_missing_meta.mkdir(parents=True, exist_ok=True)

            def fake_run_no_meta(
                cmd: list[str], **_kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                if cmd[:2] == ["docker", "run"]:
                    (out_missing_meta / "trivy-image-fresh.json").write_bytes(
                        (json.dumps(base_trivy_doc) + "\n").encode("utf-8")
                    )
                return subprocess.CompletedProcess(cmd, 0)

            with (
                mock.patch(
                    "verify_live_trivy_freshness.verify_registry",
                    return_value={"status": "VERIFIED", "oci_config_digest": IMAGE_ID},
                ),
                mock.patch(
                    "verify_live_trivy_freshness.subprocess.run",
                    side_effect=fake_run_no_meta,
                ),
                mock.patch(
                    "verify_live_trivy_freshness.subprocess.check_output",
                    side_effect=fake_check_output,
                ),
            ):
                with self.assertRaisesRegex(
                    ValueError, "Missing or empty Trivy DB metadata.json"
                ):
                    run_live_docker_trivy_scan(out_missing_meta, environ=clean_env)

            # 4. evaluate_live_trivy_freshness & CLI MUST FAIL when metadata or scan JSON is missing
            with self.assertRaisesRegex(
                ValueError, "Missing or empty Trivy DB metadata file"
            ):
                evaluate_live_trivy_freshness(
                    self.source_root,
                    out_missing_meta,
                    eval_now=eval_now,
                    environ=clean_env,
                )

            out_missing_scan = root / "scan-missing-report"
            shutil.copytree(out_ok, out_missing_scan)
            (out_missing_scan / "trivy-image-fresh.json").unlink()
            with self.assertRaisesRegex(
                ValueError, "Missing or empty Trivy scan report file"
            ):
                evaluate_live_trivy_freshness(
                    self.source_root,
                    out_missing_scan,
                    eval_now=eval_now,
                    environ=clean_env,
                )

            cli_fail = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(_THIS_DIR / "verify_live_trivy_freshness.py"),
                    "--source-root",
                    str(self.source_root),
                    "--out-dir",
                    str(out_missing_meta),
                ],
                text=True,
                capture_output=True,
                check=False,
                env=clean_env,
            )
            self.assertEqual(cli_fail.returncode, 1)
            self.assertEqual(json.loads(cli_fail.stderr)["status"], "FAIL")


if __name__ == "__main__":
    unittest.main()
