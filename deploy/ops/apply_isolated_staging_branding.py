#!/usr/bin/env python3
"""Provision public HRPARTNER logo/favicon assets and Website/FCRM Settings onto an isolated Staging stack.

Synchronized between local Ops (`deploy/ops/apply_isolated_staging_branding.py`) and VPS
(`/opt/crm-cskh-ops-branding/apply_isolated_staging_branding.py`).

Guarantees:
  1. Copies ONLY the 2 public branding image files (`hrp-logo72b4d0.webp` and
     `hrpartner-favicon3c2529.ico`, plus their canonical aliases `hrp-logo.webp` and
     `hrpartner-favicon.ico`) verified by exact SHA-256 checksums.
  2. Configures `Website Settings` (`app_name`, `app_logo`, `splash_image`, `favicon`,
     `banner_image`, `brand_html`, `head_html` logo dimension styles, `home_page="login"`,
     `disable_signup=1`, and `favicon.ico` route redirect) and `FCRM Settings` (`brand_name`,
     `brand_logo`, `favicon`), plus public `tabFile` records (`is_private=0`).
  3. Zero secrets, credentials, `site_config.json` keys, or private files are ever copied.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import subprocess
from typing import Any

DEFAULT_BRAND_DIR = pathlib.Path("/opt/crm-cskh-ops-branding/files")

EXPECTED_PUBLIC_BRANDING_SHA256: dict[str, str] = {
    "hrp-logo72b4d0.webp": "ccd84c87b91b74aa3991013ba11cf6a715afdfa88d62961c4e4fc9b84faaff2d",
    "hrp-logo.webp": "ccd84c87b91b74aa3991013ba11cf6a715afdfa88d62961c4e4fc9b84faaff2d",
    "hrpartner-favicon3c2529.ico": "042ebc6a9fcffcd0d4df27b26ed0467af6db00d85c7ae0e7e3621dd1bdab40ed",
    "hrpartner-favicon.ico": "042ebc6a9fcffcd0d4df27b26ed0467af6db00d85c7ae0e7e3621dd1bdab40ed",
}

EXPECTED_PUBLIC_BRANDING_BYTES: dict[str, int] = {
    "hrp-logo72b4d0.webp": 52334,
    "hrp-logo.webp": 52334,
    "hrpartner-favicon3c2529.ico": 15086,
    "hrpartner-favicon.ico": 15086,
}

HRPARTNER_BRAND_HTML = (
    '<span class="hrpartner-brand-mark">'
    '<img src="/files/hrp-logo72b4d0.webp" alt="CRM HRPARTNER" width="80" height="63">'
    "</span>"
)

HRPARTNER_HEAD_HTML = """
<style id="hrpartner-branding">
.page-card-head img.app-logo[src="/files/hrp-logo72b4d0.webp"] {
 width: 168px !important; height: auto !important; max-height: 133px !important;
 object-fit: contain; border-radius: 0 !important; box-shadow: none !important;
}
.navbar-brand .hrpartner-brand-mark {
 display: inline-flex; width: 80px; height: 48px; overflow: hidden;
 align-items: flex-start; vertical-align: middle;
}
.navbar-brand .hrpartner-brand-mark img {
 width: 80px !important; height: auto !important; max-height: none !important;
 max-width: none !important; object-fit: contain;
}
@media (max-width: 575.98px) {
 .page-card-head img.app-logo[src="/files/hrp-logo72b4d0.webp"] { width: 144px !important; }
}
</style>
<style id="hrpartner-splash-branding">
.splash img[src="/files/hrp-logo72b4d0.webp"] {
 width: 168px !important; height: auto !important;
 max-width: min(168px, 60vw) !important; max-height: 133px !important;
 object-fit: contain; border-radius: 0; box-shadow: none;
}
</style>""".strip()

WEBSITE_SETTINGS_BRANDING_SPEC: dict[str, Any] = {
    "app_name": "CRM HRPARTNER",
    "app_logo": "/files/hrp-logo72b4d0.webp",
    "splash_image": "/files/hrp-logo72b4d0.webp",
    "favicon": "/files/hrpartner-favicon3c2529.ico",
    "banner_image": "/files/hrp-logo72b4d0.webp",
    "brand_html": HRPARTNER_BRAND_HTML,
    "head_html": HRPARTNER_HEAD_HTML,
    "home_page": "login",
    "disable_signup": 1,
}

FCRM_SETTINGS_BRANDING_SPEC: dict[str, str] = {
    "brand_name": "CRM HRPARTNER",
    "brand_logo": "/files/hrp-logo72b4d0.webp",
    "favicon": "/files/hrpartner-favicon3c2529.ico",
}

INNER_PROVISION_PY = "\n".join(
    [
        "import hashlib, json, os, pathlib, frappe",
        "payload = json.loads(os.environ['BRAND_PAYLOAD'])",
        "site = payload['site']",
        "ws_updates = payload['website_settings']",
        "fcrm_updates = payload['fcrm_settings']",
        "os.chdir('/home/frappe/frappe-bench/sites')",
        "frappe.init(site=site, sites_path='.')",
        "frappe.connect()",
        "try:",
        "    for k, v in ws_updates.items():",
        "        frappe.db.set_single_value('Website Settings', k, v)",
        "    ws_doc = frappe.get_single('Website Settings')",
        "    has_fav_redirect = any(",
        "        getattr(r, 'source', None) in ('favicon.ico', '/favicon.ico')",
        "        for r in (ws_doc.get('route_redirects') or [])",
        "    )",
        "    if not has_fav_redirect:",
        "        ws_doc.append('route_redirects', {",
        "            'source': 'favicon.ico',",
        "            'target': '/files/hrpartner-favicon3c2529.ico',",
        "            'redirect_http_status': '302',",
        "        })",
        "        ws_doc.save(ignore_permissions=True)",
        "    if frappe.db.exists('DocType', 'FCRM Settings'):",
        "        for k, v in fcrm_updates.items():",
        "            frappe.db.set_single_value('FCRM Settings', k, v)",
        "    file_specs = [",
        "        ('hrp-logo72b4d0.webp', '/files/hrp-logo72b4d0.webp', 'Website Settings', 'app_logo'),",
        "        ('hrp-logo72b4d0.webp', '/files/hrp-logo72b4d0.webp', 'Website Settings', 'splash_image'),",
        "        ('hrp-logo72b4d0.webp', '/files/hrp-logo72b4d0.webp', 'Website Settings', 'banner_image'),",
        "        ('hrpartner-favicon3c2529.ico', '/files/hrpartner-favicon3c2529.ico', 'Website Settings', 'favicon'),",
        "        ('hrp-logo72b4d0.webp', '/files/hrp-logo72b4d0.webp', 'FCRM Settings', 'brand_logo'),",
        "        ('hrpartner-favicon3c2529.ico', '/files/hrpartner-favicon3c2529.ico', 'FCRM Settings', 'favicon'),",
        "    ]",
        "    for fname, furl, dt, df in file_specs:",
        "        exists = frappe.db.exists('File', {'file_url': furl, 'is_private': 0, 'attached_to_doctype': dt, 'attached_to_field': df})",
        "        if not exists:",
        "            doc = frappe.get_doc({'doctype': 'File', 'file_name': fname, 'file_url': furl, 'is_private': 0, 'attached_to_doctype': dt, 'attached_to_name': dt, 'attached_to_field': df})",
        "            doc.insert(ignore_permissions=True)",
        "    frappe.clear_cache()",
        "    try:",
        "        from frappe.website.utils import clear_cache as clear_website_cache",
        "        clear_website_cache()",
        "    except Exception:",
        "        pass",
        "    try:",
        "        from crm_cskh.services import runtime_cache",
        "        if hasattr(runtime_cache, 'bump_domain_epoch') and hasattr(runtime_cache, 'DOMAIN_BRANDING'):",
        "            runtime_cache.bump_domain_epoch(runtime_cache.DOMAIN_BRANDING)",
        "    except Exception:",
        "        pass",
        "    frappe.db.commit()",
        "    ws = frappe.get_single('Website Settings')",
        "    fc = frappe.get_single('FCRM Settings') if frappe.db.exists('DocType', 'FCRM Settings') else None",
        "    pub_dir = pathlib.Path(site) / 'public' / 'files'",
        "    files_verified = {}",
        "    for fn in ('hrp-logo72b4d0.webp', 'hrp-logo.webp', 'hrpartner-favicon3c2529.ico', 'hrpartner-favicon.ico'):",
        "        p = pub_dir / fn",
        "        files_verified[fn] = {'exists': p.is_file(), 'size': p.stat().st_size if p.is_file() else 0, 'sha256': hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None}",
        "    head_val = (ws.get('head_html') or '').strip()",
        "    print(json.dumps({",
        "        'site': site,",
        "        'website_settings': {",
        "            'app_name': ws.get('app_name'),",
        "            'app_logo': ws.get('app_logo'),",
        "            'splash_image': ws.get('splash_image'),",
        "            'favicon': ws.get('favicon'),",
        "            'banner_image': ws.get('banner_image'),",
        "            'brand_html': ws.get('brand_html'),",
        "            'head_html_has_hrpartner_branding': 'hrpartner-branding' in head_val,",
        "            'head_html_has_splash_branding': 'hrpartner-splash-branding' in head_val,",
        "            'head_html_sha256': hashlib.sha256(head_val.encode('utf-8')).hexdigest(),",
        "            'home_page': ws.get('home_page'),",
        "            'disable_signup': ws.get('disable_signup'),",
        "            'favicon_route_redirect_present': any(getattr(r, 'source', None) in ('favicon.ico', '/favicon.ico') for r in (ws.get('route_redirects') or [])),",
        "        },",
        "        'fcrm_settings': {k: fc.get(k) for k in ('brand_name', 'brand_logo', 'favicon')} if fc else {},",
        "        'files_on_disk': files_verified,",
        "    }))",
        "finally:",
        "    frappe.destroy()",
    ]
)


def stage_from_live(
    brand_dir: pathlib.Path = DEFAULT_BRAND_DIR,
    live_backend_container: str = "crm-cskh-vps-staging-backend-1",
    live_site_name: str = "crm-staging.localhost",
) -> dict[str, str]:
    brand_dir.mkdir(parents=True, exist_ok=True)
    verified: dict[str, str] = {}
    for fn, exp_hash in EXPECTED_PUBLIC_BRANDING_SHA256.items():
        dst = brand_dir / fn
        if (
            not dst.is_file()
            or hashlib.sha256(dst.read_bytes()).hexdigest() != exp_hash
        ):
            subprocess.run(
                [
                    "docker",
                    "cp",
                    f"{live_backend_container}:/home/frappe/frappe-bench/sites/{live_site_name}/public/files/{fn}",
                    str(dst),
                ],
                check=True,
            )
        actual = hashlib.sha256(dst.read_bytes()).hexdigest()
        if actual != exp_hash:
            raise RuntimeError(f"Checksum mismatch for {fn}: {actual} != {exp_hash}")
        verified[fn] = actual
    sums = "\n".join(f"{h}  {fn}" for fn, h in sorted(verified.items())) + "\n"
    (brand_dir.parent / "SHA256SUMS.txt").write_text(sums, encoding="utf-8")
    return verified


def provision_stack(
    project_name: str,
    site_name: str,
    *,
    brand_dir: pathlib.Path = DEFAULT_BRAND_DIR,
) -> dict[str, Any]:
    if project_name.strip() == "crm-cskh-vps-staging" or site_name.strip() in {
        "crm.hrpartner.vn",
        "crm-staging.localhost",
    }:
        raise ValueError(
            "Refusing to mutate Owner live stack in apply_isolated_staging_branding.py"
        )

    stage_from_live(brand_dir=brand_dir)
    backend_c = f"{project_name}-backend-1"
    frontend_c = f"{project_name}-frontend-1"

    target_containers = [backend_c]
    fe_probe = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", frontend_c],
        capture_output=True,
        text=True,
        check=False,
    )
    if fe_probe.returncode == 0 and fe_probe.stdout.strip() == "true":
        target_containers.append(frontend_c)

    for c in target_containers:
        subprocess.run(
            [
                "docker",
                "exec",
                c,
                "mkdir",
                "-p",
                f"/home/frappe/frappe-bench/sites/{site_name}/public/files",
            ],
            check=True,
        )
        for fn in EXPECTED_PUBLIC_BRANDING_SHA256:
            subprocess.run(
                [
                    "docker",
                    "cp",
                    str(brand_dir / fn),
                    f"{c}:/home/frappe/frappe-bench/sites/{site_name}/public/files/{fn}",
                ],
                check=True,
            )
        subprocess.run(
            [
                "docker",
                "exec",
                "-u",
                "root",
                c,
                "chown",
                "-R",
                "frappe:root",
                f"/home/frappe/frappe-bench/sites/{site_name}/public/files",
            ],
            check=True,
        )

    payload = {
        "site": site_name,
        "website_settings": WEBSITE_SETTINGS_BRANDING_SPEC,
        "fcrm_settings": FCRM_SETTINGS_BRANDING_SPEC,
    }
    p = subprocess.run(
        [
            "docker",
            "exec",
            "-e",
            f"BRAND_PAYLOAD={json.dumps(payload)}",
            backend_c,
            "/home/frappe/frappe-bench/env/bin/python",
            "-c",
            INNER_PROVISION_PY,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(p.stdout.strip().splitlines()[-1])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project_name", help="Isolated Docker Compose project name")
    parser.add_argument("site_name", help="Isolated Frappe site directory name")
    parser.add_argument(
        "--brand-dir",
        type=pathlib.Path,
        default=DEFAULT_BRAND_DIR,
        help="Host directory holding public branding files",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    res = provision_stack(args.project_name, args.site_name, brand_dir=args.brand_dir)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
