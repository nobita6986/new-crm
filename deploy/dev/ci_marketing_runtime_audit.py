#!/usr/bin/env python3
"""Runtime container digest, label, mount, and baked-manifest auditor for Marketing CI."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

FORBIDDEN_BIND_DESTINATIONS: tuple[str, ...] = (
    "/src",
    "/workspace",
    "/home/frappe/frappe-bench",
    "/home/frappe/frappe-bench/apps",
)


def _run_json_cmd(args: list[str]) -> Any:
    res = subprocess.run(args, capture_output=True, text=True, check=True)
    return json.loads(res.stdout)


def _is_forbidden_mount(
    mount: dict[str, Any],
    *,
    service: str,
    allow_ci_probes_mount: bool,
) -> str | None:
    mtype = str(mount.get("Type") or "").strip().lower()
    dest = str(mount.get("Destination") or "").rstrip("/") or "/"
    rw = bool(mount.get("RW", True))
    if mtype == "volume":
        return None
    if mtype != "bind":
        return None
    if allow_ci_probes_mount and service == "backend" and dest == "/ci-probes":
        if rw:
            return f"Mount {dest!r} on {service!r} must be read-only (:ro)"
        return None
    if any(dest == pfx or dest.startswith(pfx + "/") for pfx in FORBIDDEN_BIND_DESTINATIONS):
        return f"Forbidden host bind mount {dest!r} on service {service!r}"
    if dest == "/ci-probes":
        return f"Disallowed /ci-probes mount on service {service!r}"
    return f"Unexpected bind mount {dest!r} on service {service!r}"


def evaluate_runtime_audit(
    *,
    image_inspect: dict[str, Any],
    container_inspects: list[dict[str, Any]],
    expected_image: str,
    expected_source_sha: str,
    expected_apps_tree: str,
    expected_cskh_tree: str,
    expected_oci_config_digest: str = "",
    allow_ci_probes_mount: bool = False,
    expected_services: tuple[str, ...] = (),
    baked_manifest: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Audit pulled image and live runtime containers without side effects."""
    errors: list[str] = []
    pulled_id = str(image_inspect.get("Id") or "").strip()
    repo_digests = list(image_inspect.get("RepoDigests") or [])
    img_labels = dict((image_inspect.get("Config") or {}).get("Labels") or {})

    if expected_image not in repo_digests:
        errors.append(
            f"Pulled image RepoDigests {repo_digests!r} missing expected {expected_image!r}"
        )
    if expected_oci_config_digest and pulled_id and pulled_id != expected_oci_config_digest:
        # Containerd-backed Docker daemons report manifest digest in `.Id`; verify either config or manifest digest.
        manifest_digest = "@" in expected_image and expected_image.split("@", 1)[1] or ""
        if pulled_id != manifest_digest:
            errors.append(
                f"Pulled image Id {pulled_id!r} matches neither config {expected_oci_config_digest!r} nor manifest {manifest_digest!r}"
            )

    label_checks = {
        "org.opencontainers.image.revision": expected_source_sha,
        "io.cskh.apps_tree_sha": expected_apps_tree,
        "io.cskh.crm_cskh_tree_sha": expected_cskh_tree,
    }
    for k, exp_v in label_checks.items():
        actual_v = str(img_labels.get(k) or "").strip()
        if actual_v != exp_v:
            errors.append(f"Image label {k}={actual_v!r} != {exp_v!r}")

    if not container_inspects:
        errors.append("No runtime containers inspected")

    containers_summary: list[dict[str, Any]] = []
    seen_services: set[str] = set()
    for ctr in container_inspects:
        cid = str(ctr.get("Id") or "")
        cfg = ctr.get("Config") or {}
        labels = dict(cfg.get("Labels") or {})
        service = str(labels.get("com.docker.compose.service") or ctr.get("Name") or "standalone").lstrip("/")
        seen_services.add(service)

        ctr_image_id = str(ctr.get("Image") or "").strip()
        if pulled_id and ctr_image_id != pulled_id:
            errors.append(
                f"Container {service} image ID {ctr_image_id!r} != pulled {pulled_id!r}"
            )

        for k, exp_v in label_checks.items():
            actual_v = str(labels.get(k) or "").strip()
            if actual_v != exp_v:
                errors.append(
                    f"Container {service} label {k}={actual_v!r} != {exp_v!r}"
                )

        state = ctr.get("State") or {}
        running = bool(state.get("Running"))
        status_str = str(state.get("Status") or "")
        exit_code = int(state.get("ExitCode", -1)) if state.get("ExitCode") is not None else -1
        if service == "configurator":
            if not (status_str == "exited" and exit_code == 0):
                errors.append(
                    f"Configurator container invalid state: status={status_str!r}, exit_code={exit_code}"
                )
        elif not running:
            errors.append(
                f"Daemon container {service!r} is not running: status={status_str!r}"
            )

        mounts = list(ctr.get("Mounts") or [])
        mount_records: list[dict[str, Any]] = []
        for m in mounts:
            err = _is_forbidden_mount(
                m, service=service, allow_ci_probes_mount=allow_ci_probes_mount
            )
            if err:
                errors.append(err)
            mount_records.append(
                {
                    "type": m.get("Type"),
                    "destination": m.get("Destination"),
                    "rw": m.get("RW"),
                }
            )

        containers_summary.append(
            {
                "service": service,
                "container_id": cid[:12],
                "runtime_image_id": ctr_image_id,
                "status": status_str,
                "running": running,
                "exit_code": exit_code,
                "labels_verified": all(
                    str(labels.get(k) or "").strip() == exp_v
                    for k, exp_v in label_checks.items()
                ),
                "mounts": mount_records,
            }
        )

    for req_svc in expected_services:
        if req_svc not in seen_services:
            errors.append(f"Expected compose service missing from runtime inspect: {req_svc!r}")

    manifest_summary: dict[str, Any] | None = None
    if baked_manifest is not None:
        cskh_meta = ((baked_manifest.get("apps") or {}).get("crm_cskh")) or {}
        actual_src = str(cskh_meta.get("source_commit_sha") or "").strip()
        actual_apps = str(cskh_meta.get("apps_tree_sha") or "").strip()
        actual_cskh = str(cskh_meta.get("crm_cskh_tree_sha") or "").strip()
        if actual_src != expected_source_sha:
            errors.append(f"Baked build-manifest source_commit_sha={actual_src!r} != {expected_source_sha!r}")
        if actual_apps != expected_apps_tree:
            errors.append(f"Baked build-manifest apps_tree_sha={actual_apps!r} != {expected_apps_tree!r}")
        if actual_cskh != expected_cskh_tree:
            errors.append(f"Baked build-manifest crm_cskh_tree_sha={actual_cskh!r} != {expected_cskh_tree!r}")
        manifest_summary = {
            "schema_version": baked_manifest.get("schema_version"),
            "source_commit_sha": actual_src,
            "apps_tree_sha": actual_apps,
            "crm_cskh_tree_sha": actual_cskh,
            "files_manifest_sha256": cskh_meta.get("files_manifest_sha256"),
        }

    report = {
        "schema_version": "cskh-p4-marketing-runtime-digest-v1",
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
        "expected_image": expected_image,
        "oci_config_digest": expected_oci_config_digest or None,
        "pulled_image_id": pulled_id,
        "repo_digests": repo_digests,
        "expected_source_sha": expected_source_sha,
        "expected_apps_tree_sha": expected_apps_tree,
        "expected_cskh_tree_sha": expected_cskh_tree,
        "allow_ci_probes_mount": allow_ci_probes_mount,
        "containers": containers_summary,
        "baked_build_manifest": manifest_summary,
        "errors": errors,
        "status": "PASS" if not errors else "FAIL",
    }
    return len(errors) == 0, report


def _self_test() -> int:
    img = {
        "Id": "sha256:ab0406865f0d3d2aa37e6c1a79cb8e28a896bd50bc1192fa1d571e8400e8bd78",
        "RepoDigests": [
            "ghcr.io/nobita6986/crm-cskh@sha256:b0089dd37ebebfdb142335298304c653e80e9be43d53c0ce4fc9c6318818684e"
        ],
        "Config": {
            "Labels": {
                "org.opencontainers.image.revision": "cca2d911d3e4903c84052870c46dacbc333daa51",
                "io.cskh.apps_tree_sha": "9ef72338137eea0b5842a532a230feee86e8332b",
                "io.cskh.crm_cskh_tree_sha": "320a84f3d972d89d8f89336984db93790c88e01c",
            }
        },
    }
    ctr_backend = {
        "Id": "1111111111111111",
        "Image": img["Id"],
        "State": {"Running": True, "Status": "running", "ExitCode": 0},
        "Config": {"Labels": {**img["Config"]["Labels"], "com.docker.compose.service": "backend"}},
        "Mounts": [
            {"Type": "volume", "Destination": "/home/frappe/frappe-bench/sites", "RW": True},
            {"Type": "bind", "Destination": "/ci-probes", "RW": False},
        ],
    }
    manifest = {
        "schema_version": "cskh-image-build-manifest-v1",
        "apps": {
            "crm_cskh": {
                "source_commit_sha": "cca2d911d3e4903c84052870c46dacbc333daa51",
                "apps_tree_sha": "9ef72338137eea0b5842a532a230feee86e8332b",
                "crm_cskh_tree_sha": "320a84f3d972d89d8f89336984db93790c88e01c",
                "files_manifest_sha256": "e0042f",
            }
        },
    }
    ok, rep = evaluate_runtime_audit(
        image_inspect=img,
        container_inspects=[ctr_backend],
        expected_image=img["RepoDigests"][0],
        expected_source_sha="cca2d911d3e4903c84052870c46dacbc333daa51",
        expected_apps_tree="9ef72338137eea0b5842a532a230feee86e8332b",
        expected_cskh_tree="320a84f3d972d89d8f89336984db93790c88e01c",
        expected_oci_config_digest=img["Id"],
        allow_ci_probes_mount=True,
        expected_services=("backend",),
        baked_manifest=manifest,
    )
    assert ok and rep["status"] == "PASS", rep

    # Negative: forbidden /src mount
    bad_src = dict(ctr_backend, Mounts=[{"Type": "bind", "Destination": "/src", "RW": False}])
    ok_src, rep_src = evaluate_runtime_audit(
        image_inspect=img,
        container_inspects=[bad_src],
        expected_image=img["RepoDigests"][0],
        expected_source_sha="cca2d911d3e4903c84052870c46dacbc333daa51",
        expected_apps_tree="9ef72338137eea0b5842a532a230feee86e8332b",
        expected_cskh_tree="320a84f3d972d89d8f89336984db93790c88e01c",
    )
    assert not ok_src and any("/src" in e for e in rep_src["errors"]), rep_src

    # Negative: /ci-probes writable or when disallowed
    ok_rw, _ = evaluate_runtime_audit(
        image_inspect=img,
        container_inspects=[
            dict(ctr_backend, Mounts=[{"Type": "bind", "Destination": "/ci-probes", "RW": True}])
        ],
        expected_image=img["RepoDigests"][0],
        expected_source_sha="cca2d911d3e4903c84052870c46dacbc333daa51",
        expected_apps_tree="9ef72338137eea0b5842a532a230feee86e8332b",
        expected_cskh_tree="320a84f3d972d89d8f89336984db93790c88e01c",
        allow_ci_probes_mount=True,
    )
    assert not ok_rw
    print("[ci_marketing_runtime_audit self-test] ALL CHECKS PASSED.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--expected-image", default="")
    parser.add_argument("--expected-oci-config-digest", default="")
    parser.add_argument("--expected-source-sha", default="")
    parser.add_argument("--expected-apps-tree", default="")
    parser.add_argument("--expected-cskh-tree", default="")
    parser.add_argument("--container", default="")
    parser.add_argument("--compose-project", default="")
    parser.add_argument("--services", default="")
    parser.add_argument("--allow-ci-probes-mount", action="store_true")
    parser.add_argument("--exec-container", default="")
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    if args.self_test:
        return _self_test()

    if not args.expected_image or not args.expected_source_sha or not args.out:
        parser.error("--expected-image, --expected-source-sha, and --out are required")

    img_list = _run_json_cmd(["docker", "image", "inspect", args.expected_image])
    image_inspect = img_list[0]

    target_ids: list[str] = []
    if args.container:
        target_ids.append(args.container)
    elif args.compose_project:
        req_services = [s.strip() for s in args.services.split(",") if s.strip()]
        for svc in req_services:
            res = subprocess.run(
                [
                    "docker",
                    "ps",
                    "-aq",
                    "--filter",
                    f"label=com.docker.compose.project={args.compose_project}",
                    "--filter",
                    f"label=com.docker.compose.service={svc}",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            for line in res.stdout.splitlines():
                if line.strip():
                    target_ids.append(line.strip())
    else:
        parser.error("Provide --container or --compose-project")

    ctr_inspects = _run_json_cmd(["docker", "inspect", *target_ids]) if target_ids else []
    exec_target = args.exec_container or (args.container if args.container else "")
    if not exec_target and args.compose_project:
        res_b = subprocess.run(
            [
                "docker",
                "ps",
                "-q",
                "--filter",
                f"label=com.docker.compose.project={args.compose_project}",
                "--filter",
                "label=com.docker.compose.service=backend",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        exec_target = res_b.stdout.strip().splitlines()[0] if res_b.stdout.strip() else ""

    baked_manifest: dict[str, Any] | None = None
    if exec_target:
        m_res = subprocess.run(
            [
                "docker",
                "exec",
                exec_target,
                "cat",
                "/home/frappe/frappe-bench/release-metadata/build-manifest.json",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        baked_manifest = json.loads(m_res.stdout)

    expected_services = tuple(s.strip() for s in args.services.split(",") if s.strip())
    ok, report = evaluate_runtime_audit(
        image_inspect=image_inspect,
        container_inspects=ctr_inspects,
        expected_image=args.expected_image,
        expected_source_sha=args.expected_source_sha,
        expected_apps_tree=args.expected_apps_tree,
        expected_cskh_tree=args.expected_cskh_tree,
        expected_oci_config_digest=args.expected_oci_config_digest,
        allow_ci_probes_mount=args.allow_ci_probes_mount,
        expected_services=expected_services,
        baked_manifest=baked_manifest,
    )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"[runtime-audit] status={report['status']} image={args.expected_image} -> {out_path}")
    if not ok:
        print(f"[runtime-audit] ERRORS: {report['errors']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
