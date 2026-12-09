#!/usr/bin/env python3
"""End-to-end real-Frappe + real-Vue integration verifier for the Worker Care transition.

Executes against an immutable production `APP_IMAGE` (`@sha256` digest) booted via
`deploy/images/compose.verify.yaml` (`--no-build`, zero host code bind-mounts):

1. Real Frappe Migration & Test Suites (`worker-care-suites.localhost`):
   - Verifies clean upstream `apps/frappe` & `apps/crm`.
   - Verifies fresh-install `CRM Form Script` `"CSKH - Open CSKH Page from Deal"` has `enabled == 0`.
   - Simulates pre-upgrade site (`enabled = 1` + stale Redis cache key), runs `bench migrate`
     TWICE, confirms `enabled == 0` in MariaDB, Lead scripts remain `enabled == 1`, and cache cleared.
   - Executes `bench run-tests` with JUnit XML verification for:
     * `crm_cskh.tests.test_worker_overview`
     * `crm_cskh.tests.test_ui_p1_endpoints`
     * `crm_cskh.tests.test_ui_p2_pages_and_context`
     * `crm_cskh.tests.test_ui_p3_pages_and_context`

2. MariaDB-to-Overview Data & Permission Reconciliation (`worker-care-e2e.localhost`):
   - Seeds >70 synthetic `[DỮ LIỆU GIẢ LẬP]` records across Team A (`staff.a`, `staff.b`, `leader.a`),
     Team B (`staff.c`, `leader.b`), `crm.admin`, and `bod.viewer`:
     * >60 active Work Items for `staff.a` across 55 distinct worker Leads (`active > contact_records`,
       exceeding 20/50 page sizes).
     * Multi-campaign DNC Lead, `converted=1` Lead, legacy `CRM Deal`, pinned Deal & Lead views,
       `Contact`, `CRM Organization`, overdue/today/tomorrow/Done/Cancelled callbacks.
   - Reconciles live HTTP `get_overview` JSON 1:1 against raw MariaDB SQL for `Staff`, `Leader`,
     `CRM Admin`, and `BOD` (verifying 0 PII and 0 sales/hiring fields), plus live `reassign` and
     `Asia/Ho_Chi_Minh` vs `Asia/Tokyo` day-boundary shifts.

3. Real Built Vue Bundle Browser Verification (Playwright Chromium Desktop 1440x900 & Mobile 390x844):
   - Tests `Staff`, `Leader`, `CRM Admin` (+ `System Manager` for Settings/Onboarding/Import), and `BOD`:
     * `/login` -> `/cskh`, App Switcher, old sales URLs (`/crm`, `/crm/dashboard`, `/crm/deals`,
       `/crm/forecast`, `/crm/revenue`, `/crm/data-import/doctype/CRM Deal`) -> `/cskh`,
       refresh, Back/Forward, SPA `pushState` guard.
     * Desktop & Mobile `/crm/leads` & `/crm/leads/<id>` sidebars, `Ctrl+K` Command Palette +
       `ArrowDown` / `ArrowUp` / `Enter` keyboard guards + Lead search vs Deal exclusion.
     * Absence of `Convert to Deal`, Mobile `Convert`, Contact/Organization `Deals` tabs,
       pinned `CRM Deal` views, Settings `Dashboard`, and Onboarding Deal steps.
     * Honest API error (non-zero status never renders fake `0`s) and stale snapshot states on `/cskh`.
     * Valid workflows intact: Lead field `Save` on `/crm/leads/<id>`, native Call Log access, and
       recording a contact attempt + scheduling a follow-up callback on `/cskh/work-item`.
     * Captures synthetic-data watermarked Desktop & Mobile PNG screenshots and asserts zero uncaught
       Vue / browser `pageerror` exceptions.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parents[2]
IMAGES_DIR = REPO_ROOT / "deploy" / "images"
LOCK_FILE = IMAGES_DIR / "release-lock.json"
COMPOSE_FILE = IMAGES_DIR / "compose.verify.yaml"

SUITE_MODULES: tuple[tuple[str, str], ...] = (
    ("crm_cskh.tests.test_worker_overview", "junit"),
    ("crm_cskh.tests.test_ui_p1_endpoints", "junit"),
    ("crm_cskh.tests.test_ui_p2_pages_and_context", "junit"),
    ("crm_cskh.tests.test_ui_p3_pages_and_context", "junit-ui"),
)

BOD_REDACTED_TASK_FIELDS: frozenset[str] = frozenset(
    {
        "task_id",
        "open_callback_task",
        "callback_task",
        "followup_task",
        "cskh_completed_attempt",
        "task",
        "crm_task",
        "todo",
        "todo_id",
    }
)

BOD_REDACTED_RECORD_ID_FIELDS: frozenset[str] = frozenset(
    {
        "worker_code",
        "lead",
        "lead_id",
        "work_item",
        "work_item_id",
        "attempt_id",
        "worker_name",
        "display_name",
        "primary_phone",
        "national_phone",
        "mobile_no",
        "phone",
        *BOD_REDACTED_TASK_FIELDS,
    }
)

BOD_FORBIDDEN_DOM_DATA_ATTRS: tuple[str, ...] = (
    "data-task-id",
    "data-task",
    "data-callback-task",
    "data-followup-task",
    "data-open-callback-task",
    "data-todo-id",
    "data-work-item",
    "data-work-item-id",
    "data-lead",
    "data-lead-id",
    "data-attempt-id",
    "data-worker-code",
)

BOD_FORBIDDEN_HREF_PREFIXES: tuple[str, ...] = (
    "/cskh/callbacks",
    "/cskh/my-customers",
    "/cskh/work-item",
    "/crm",
    "/app/crm-task",
    "/app/todo",
    "/desk",
)

BOD_FORBIDDEN_TASK_LINK_RE = re.compile(
    r"(?i)(?:"
    r"/crm/tasks(?:/|\?|#|$|[\"'&\s])"
    r"|/app/(?:crm-task|todo)(?:/|\?|#|$|[\"'&\s])"
    r"|/cskh/(?:callbacks|my-customers|work-item)(?:/|\?|#|$|[\"'&\s])"
    r"|(?:[?&]|&amp;)(?:task_id|callback_task|followup_task|open_callback_task|todo_id|work_item|work_item_id|lead|lead_id|worker_code|attempt_id)="
    r"|\bdoctype=(?:crm(?:\+|%20|\s+)task|todo)\b"
    r"|\bdata-(?:task-id|task|callback-task|followup-task|open-callback-task|todo-id|work-item|work-item-id|lead|lead-id|attempt-id|worker-code)\s*="
    r")"
)

BOD_ANON_STAFF_CODE_RE = re.compile(r"^CSKH-[0-9A-F]{8}$")
BOD_FORBIDDEN_STAFF_EMAILS: tuple[str, ...] = (
    "staff.a@mock.local",
    "staff.b@mock.local",
    "staff.c@mock.local",
    "leader.a@mock.local",
    "leader.b@mock.local",
    "crm.admin@mock.local",
    "crm.sysadmin@mock.local",
)
BOD_FORBIDDEN_STAFF_NAMES: tuple[str, ...] = (
    "Nhân viên Marketing A",
    "Nhân viên Marketing B",
    "Nhân viên Marketing C",
    "Trưởng nhóm Marketing A",
    "Trưởng nhóm Marketing B",
    "Quản trị Chăm sóc NLĐ",
    "Quản trị Hệ thống CSKH",
)

BOD_DOM_AUDIT_JS = """
() => {
  const root = document.querySelector('#care-overview') || document.body;
  const hrefs = Array.from(document.querySelectorAll('a[href], area[href]'))
    .map(el => el.getAttribute('href') || '');
  const dataAttrs = [
    'data-task-id',
    'data-task',
    'data-callback-task',
    'data-followup-task',
    'data-open-callback-task',
    'data-todo-id',
    'data-work-item',
    'data-work-item-id',
    'data-lead',
    'data-lead-id',
    'data-attempt-id',
    'data-worker-code',
  ];
  const navAttrs = ['href', 'data-href', 'data-url', 'data-route', 'formaction', 'onclick'];
  const navAndDataAttrs = [];
  for (const el of Array.from(root.querySelectorAll('*'))) {
    for (const attr of dataAttrs) {
      if (el.hasAttribute(attr)) {
        navAndDataAttrs.push({
          tag: el.tagName.toLowerCase(),
          attr,
          value: el.getAttribute(attr) || '',
          isNav: false,
        });
      }
    }
    for (const navAttr of navAttrs) {
      const val = el.getAttribute(navAttr);
      if (val !== null && val !== '') {
        navAndDataAttrs.push({
          tag: el.tagName.toLowerCase(),
          attr: navAttr,
          value: val,
          isNav: true,
        });
      }
    }
  }
  return { hrefs, navAndDataAttrs };
}
"""


def _assert_non_numeric_bod_tokens(
    forbidden_tokens: tuple[str, ...] | list[str],
) -> list[str]:
    cleaned: list[str] = []
    for raw_tok in forbidden_tokens:
        tok = str(raw_tok)
        assert tok != "", "Forbidden BOD token must not be empty"
        assert not (tok.isdigit() and len(tok) < 8), (
            f"Short numeric token {tok!r} collides with valid dates/counts; "
            "verify record/task IDs via structured fields and links instead"
        )
        cleaned.append(tok)
    return cleaned


def _assert_url_free_of_bod_record_links(raw_url: str, *, context: str) -> None:
    val = str(raw_url or "").strip()
    if not val:
        return
    parsed = urllib.parse.urlsplit(val)
    norm_path = parsed.path or ""
    for prefix in BOD_FORBIDDEN_HREF_PREFIXES:
        assert not val.startswith(prefix) and not norm_path.startswith(prefix), (
            f"{context} leaked forbidden route {val!r} (matched {prefix!r})"
        )
    match = BOD_FORBIDDEN_TASK_LINK_RE.search(val)
    assert match is None, (
        f"{context} leaked forbidden task/record link {val!r} (matched {match.group(0)!r})"
    )
    if parsed.query:
        q_keys = set(urllib.parse.parse_qs(parsed.query, keep_blank_values=True))
        leaked_q = sorted(q_keys & BOD_REDACTED_RECORD_ID_FIELDS)
        assert not leaked_q, (
            f"{context} leaked record/task query parameters {leaked_q} in {val!r}"
        )


def assert_bod_v6_payload_zero_task_and_record_leaks(
    payload_bundle: object,
    *,
    sample_task_id: str,
    forbidden_tokens: tuple[str, ...] | list[str],
) -> None:
    """F-P4-WC-TASKID-01 (Phase B): Verify BOD server payloads via structured fields & links."""
    task_id_str = str(sample_task_id or "").strip()
    assert task_id_str != "", "sample_task_id must be non-empty"
    tokens = _assert_non_numeric_bod_tokens(forbidden_tokens)

    def _walk(node: object, path: str) -> None:
        if isinstance(node, dict):
            if "allow_pii" in node:
                assert node["allow_pii"] is False, (
                    f"BOD payload allow_pii must be False at {path}: {node['allow_pii']!r}"
                )
            for key, val in node.items():
                key_s = str(key)
                child_path = f"{path}.{key_s}"
                if key_s in BOD_REDACTED_RECORD_ID_FIELDS:
                    assert val is None, (
                        f"BOD v6 server payload leaked field {child_path}={val!r} "
                        f"(sample_task_id={task_id_str!r})"
                    )
                key_match = BOD_FORBIDDEN_TASK_LINK_RE.search(key_s)
                assert key_match is None, (
                    f"BOD v6 server payload leaked task/record link key {child_path}"
                )
                _walk(val, child_path)
        elif isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")
        elif isinstance(node, str):
            match = BOD_FORBIDDEN_TASK_LINK_RE.search(node)
            assert match is None, (
                f"BOD v6 server payload leaked task/record link at {path}: {node!r}"
            )
            if node.startswith(("/", "http://", "https://")) or "?" in node:
                _assert_url_free_of_bod_record_links(
                    node, context=f"BOD v6 server payload ({path})"
                )

    _walk(payload_bundle, "$")

    bod_v6_dump = json.dumps(payload_bundle, ensure_ascii=False)
    for bod_forbidden in tokens:
        assert bod_forbidden not in bod_v6_dump, (
            f"BOD v6 server payload leaked {bod_forbidden!r}"
        )


def assert_bod_dom_zero_task_and_record_leaks(
    *,
    dom_text: str,
    overview_html: str,
    hrefs: list[str] | tuple[str, ...],
    nav_and_data_attrs: list[dict[str, object]] | tuple[dict[str, object], ...] = (),
    sample_task_id: str,
    forbidden_tokens: tuple[str, ...] | list[str],
) -> None:
    """F-P4-WC-TASKID-01 (Phase C): Verify BOD DOM via links/data-attributes & non-numeric tokens."""
    task_id_str = str(sample_task_id or "").strip()
    assert task_id_str != "", "sample_task_id must be non-empty"
    tokens = _assert_non_numeric_bod_tokens(forbidden_tokens)

    for href in hrefs:
        _assert_url_free_of_bod_record_links(str(href or ""), context="BOD DOM a[href]")

    forbidden_data_attr_set = frozenset(BOD_FORBIDDEN_DOM_DATA_ATTRS)
    for entry in nav_and_data_attrs:
        attr_name = str(entry.get("attr") or "").lower()
        attr_val = str(entry.get("value") or "")
        tag_name = str(entry.get("tag") or "element")
        if attr_name in forbidden_data_attr_set or not entry.get("isNav", True):
            raise AssertionError(
                f"BOD DOM leaked forbidden record/task attribute <{tag_name} {attr_name}={attr_val!r}> "
                f"(sample_task_id={task_id_str!r})"
            )
        _assert_url_free_of_bod_record_links(
            attr_val, context=f"BOD DOM <{tag_name} {attr_name}>"
        )

    for label, surface in (("BOD DOM text", dom_text), ("BOD DOM HTML", overview_html)):
        link_match = BOD_FORBIDDEN_TASK_LINK_RE.search(surface)
        assert link_match is None, (
            f"{label} leaked task/record link or attribute {link_match.group(0)!r}"
        )
        for forbidden_bod_tok in tokens:
            assert forbidden_bod_tok not in surface, (
                f"{label} leaked {forbidden_bod_tok!r}"
            )


def run_cmd(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: int = 900,
) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    try:
        return subprocess.run(
            args,
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=merged,
            check=True,
            timeout=timeout,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"Command {args[:6]} failed (rc={exc.returncode}):\n"
            f"STDOUT:\n{(exc.stdout or '')[-2500:]}\n"
            f"STDERR:\n{(exc.stderr or '')[-2500:]}"
        ) from exc


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HttpActorSession:
    def __init__(self, base_url: str, site_host: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.site_host = site_host
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar),
            NoRedirectHandler(),
        )
        self.csrf_token = ""

    def request(
        self,
        method: str,
        path: str,
        *,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 25,
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs = {"Host": self.site_host, "Accept-Language": "vi-VN,vi;q=0.9"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=hdrs,
            method=method.upper(),
        )
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                return (
                    resp.status,
                    {k.lower(): v for k, v in resp.headers.items()},
                    resp.read(),
                )
        except urllib.error.HTTPError as exc:
            raw = exc.read() if exc.fp else b""
            hdr_map = (
                {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            )
            return exc.code, hdr_map, raw

    def login_raw(self, usr: str, pwd: str) -> tuple[int, dict[str, object]]:
        body = urllib.parse.urlencode({"usr": usr, "pwd": pwd}).encode("utf-8")
        st, _, raw = self.request(
            "POST",
            "/api/method/login",
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
        )
        parsed: dict[str, object] = {}
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            parsed = {"raw": raw[:200].decode("utf-8", errors="replace")}
        return st, parsed

    def follow_redirects(
        self, start_path: str, max_hops: int = 10
    ) -> dict[str, object]:
        cur = start_path
        hops: list[dict[str, object]] = []
        seen_paths: set[str] = set()
        loop_detected = False
        visited_cskh = False
        final_status = 0
        for _ in range(max_hops + 1):
            norm_path = urllib.parse.urlsplit(cur).path or "/"
            if norm_path == "/cskh" or norm_path.startswith("/cskh/"):
                visited_cskh = True
            if cur in seen_paths:
                loop_detected = True
                break
            seen_paths.add(cur)
            st, hdrs, _ = self.request(
                "GET",
                cur,
                headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
            )
            final_status = st
            loc = hdrs.get("location")
            hops.append({"path": cur, "status": st, "location": loc})
            if st in (301, 302, 303, 307, 308) and loc:
                resolved = urllib.parse.urljoin(f"http://{self.site_host}{cur}", loc)
                parsed_loc = urllib.parse.urlsplit(resolved)
                next_target = parsed_loc.path or "/"
                if parsed_loc.query:
                    next_target = f"{next_target}?{parsed_loc.query}"
                cur = next_target
                continue
            break
        else:
            loop_detected = True
        redirect_count = sum(
            1
            for h in hops
            if int(h["status"]) in (301, 302, 303, 307, 308)  # type: ignore[arg-type]
        )
        return {
            "start_path": start_path,
            "final_path": urllib.parse.urlsplit(cur).path or "/",
            "final_status": final_status,
            "redirect_count": redirect_count,
            "loop_detected": loop_detected,
            "visited_cskh": visited_cskh,
            "hops": hops,
        }

    def login(self, usr: str, pwd: str) -> None:
        st, parsed = self.login_raw(usr, pwd)
        if st != 200:
            raise RuntimeError(f"Login failed for {usr} (HTTP {st}): {parsed!r}")
        st_html, _, html_bytes = self.request("GET", "/cskh")
        if st_html == 200:
            html_txt = html_bytes.decode("utf-8", errors="replace")
            m = re.search(
                r'(?:X-Frappe-CSRF-Token|csrf_token)["\']?\s*[:=]\s*["\']([0-9a-fA-F\-]{16,})["\']',
                html_txt,
            )
            if m:
                self.csrf_token = m.group(1)

    def get_json(self, path: str) -> tuple[int, dict[str, object]]:
        st, _, raw = self.request("GET", path, headers={"Accept": "application/json"})
        return st, json.loads(raw.decode("utf-8", errors="replace"))

    def post_json(
        self, path: str, payload: dict[str, object]
    ) -> tuple[int, dict[str, object]]:
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.csrf_token:
            hdrs["X-Frappe-CSRF-Token"] = self.csrf_token
        st, _, raw = self.request(
            "POST",
            path,
            data=json.dumps(payload).encode("utf-8"),
            headers=hdrs,
        )
        return st, json.loads(raw.decode("utf-8", errors="replace"))


def wait_for_ping(port: int, site_name: str, timeout_sec: int = 90) -> None:
    sess = HttpActorSession(f"http://127.0.0.1:{port}", site_name)
    deadline = time.monotonic() + timeout_sec
    last_err = "not ready"
    while time.monotonic() < deadline:
        try:
            st, _, raw = sess.request("GET", "/api/method/ping", timeout=5)
            if st == 200 and b"pong" in raw:
                return
            last_err = f"HTTP {st}: {raw[:120]!r}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(2)
    raise RuntimeError(
        f"Timed out waiting for /api/method/ping on {site_name}:{port}: {last_err}"
    )


def parse_junit_counts(xml_path: Path) -> dict[str, int]:
    root_el = ET.parse(xml_path).getroot()
    suites = (
        [root_el]
        if root_el.tag == "testsuite"
        else list(root_el.findall(".//testsuite"))
    )
    tests = sum(int(s.attrib.get("tests", 0)) for s in suites)
    failures = sum(int(s.attrib.get("failures", 0)) for s in suites)
    errors = sum(int(s.attrib.get("errors", 0)) for s in suites)
    skipped = sum(int(s.attrib.get("skipped", 0)) for s in suites)
    return {"tests": tests, "failures": failures, "errors": errors, "skipped": skipped}


STAGE_PRE_MIGRATE_LOGIN_PY = r"""
import json, os, sys
import frappe

cfg = json.loads(sys.stdin.read())
site = cfg["site_name"]
actor_pw = cfg["actor_pw"]

os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=site, sites_path=".")
frappe.connect()
frappe.set_user("Administrator")
try:
    fresh_enabled = int(
        frappe.db.get_value("CRM Form Script", "CSKH - Open CSKH Page from Deal", "enabled") or 0
    )
    frappe.db.set_single_value("System Settings", "setup_complete", 1)
    frappe.db.set_single_value("System Settings", "language", "vi")
    frappe.db.set_single_value("System Settings", "time_zone", "Asia/Ho_Chi_Minh")
    frappe.db.set_single_value("System Settings", "default_app", "crm")
    frappe.db.set_single_value("Website Settings", "app_name", "[DỮ LIỆU GIẢ LẬP] Cổng Nhân Lực")
    frappe.db.set_single_value("Portal Settings", "default_portal_home", "/me")
    frappe.db.set_value("CRM Form Script", "CSKH - Open CSKH Page from Deal", "enabled", 1)
    frappe.db.sql(
        "DELETE FROM `tabPatch Log` WHERE patch = 'crm_cskh.patches.v4_0.worker_care_workspace'"
    )
    frappe.cache.set_value("wc_migrate_cache_probe", "stale-before-migrate")

    for rname, desk_flag in (
        ("Internal Backoffice User", 1),
        ("Sales User", 1),
    ):
        if not frappe.db.exists("Role", rname):
            frappe.get_doc(
                {"doctype": "Role", "role_name": rname, "desk_access": desk_flag}
            ).insert(ignore_permissions=True)

    user_specs = [
        (
            "outsider.sys@mock.local",
            "[DỮ LIỆU GIẢ LẬP] Nhân sự Hành chính (System User ngoài CSKH)",
            "System User",
            ["Internal Backoffice User"],
            "",
        ),
        (
            "outsider.web@mock.local",
            "[DỮ LIỆU GIẢ LẬP] Tài khoản Cổng Web (Website User ngoài CSKH)",
            "Website User",
            [],
            "",
        ),
        (
            "personal.desk@mock.local",
            "[DỮ LIỆU GIẢ LẬP] User có default_app hợp lệ khác (frappe)",
            "System User",
            ["Sales User"],
            "frappe",
        ),
        (
            "outsider.frappe@mock.local",
            "[DỮ LIỆU GIẢ LẬP] User ngoài nhóm có default_app hợp lệ khác (frappe)",
            "System User",
            ["Internal Backoffice User"],
            "frappe",
        ),
        (
            "outsider.legacycrm@mock.local",
            "[DỮ LIỆU GIẢ LẬP] User ngoài nhóm có default_app cũ là crm",
            "System User",
            ["Internal Backoffice User"],
            "crm",
        ),
        (
            "care.legacycrm@mock.local",
            "[DỮ LIỆU GIẢ LẬP] Nhân viên CSKH có default_app cũ là crm",
            "System User",
            ["Sales User"],
            "crm",
        ),
    ]

    created_types = {}
    for email, fname, expected_utype, uroles, def_app in user_specs:
        if not frappe.db.exists("User", email):
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": email,
                    "first_name": fname,
                    "enabled": 1,
                    "language": "vi",
                    "time_zone": "Asia/Ho_Chi_Minh",
                    "send_welcome_email": 0,
                    "user_type": expected_utype,
                }
            ).insert(ignore_permissions=True)
        u = frappe.get_doc("User", email)
        u.enabled = 1
        u.new_password = actor_pw
        u.roles = []
        for rn in uroles:
            u.append("roles", {"role": rn})
        u.save(ignore_permissions=True)
        frappe.db.set_value("User", email, "default_app", def_app, update_modified=False)
        actual_utype = str(frappe.db.get_value("User", email, "user_type") or "")
        assert actual_utype == expected_utype, (email, actual_utype, expected_utype)
        created_types[email] = {
            "user_type": actual_utype,
            "roles": uroles,
            "default_app": str(frappe.db.get_value("User", email, "default_app") or ""),
        }

    frappe.db.commit()
    frappe.clear_cache()
    print(json.dumps({
        "fresh_install_deal_script_enabled": fresh_enabled,
        "system_default_app_before": str(frappe.db.get_single_value("System Settings", "default_app") or ""),
        "website_app_name_before": str(frappe.db.get_single_value("Website Settings", "app_name") or ""),
        "portal_home_before": str(frappe.db.get_single_value("Portal Settings", "default_portal_home") or ""),
        "users_before": created_types,
    }, ensure_ascii=False))
finally:
    frappe.destroy()
"""

INSPECT_POST_MIGRATE_CONFIG_PY = r"""
import json, os, subprocess, sys
import frappe
from crm_cskh.patches.v4_0 import worker_care_workspace

cfg = json.loads(sys.stdin.read())
site = cfg["site_name"]
emails = cfg["emails"]

os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=site, sites_path=".")
frappe.connect()
try:
    users_after = {}
    for email in emails:
        users_after[email] = {
            "user_type": str(frappe.db.get_value("User", email, "user_type") or ""),
            "default_app": str(frappe.db.get_value("User", email, "default_app") or ""),
        }
    sys_default_after = str(frappe.db.get_single_value("System Settings", "default_app") or "")
    web_app_name_after = str(frappe.db.get_single_value("Website Settings", "app_name") or "")
    portal_home_after = str(frappe.db.get_single_value("Portal Settings", "default_portal_home") or "")

    # Verify unrelated System Settings.default_app ('frappe') AND admin-cleared ('') survive migrate!
    frappe.db.set_single_value("System Settings", "default_app", "frappe")
    worker_care_workspace.execute()
    frappe.db.commit()
    preserved_frappe_after_patch = str(frappe.db.get_single_value("System Settings", "default_app") or "")

    frappe.db.set_single_value("System Settings", "default_app", "")
    frappe.db.commit()
    frappe.destroy()

    subprocess.run(
        ["bench", "--site", site, "migrate"],
        cwd="/home/frappe/frappe-bench",
        capture_output=True,
        text=True,
        check=True,
    )

    frappe.init(site=site, sites_path=".")
    frappe.connect()
    preserved_empty_after_migrate = str(frappe.db.get_single_value("System Settings", "default_app") or "")
    # Restore canonical site default_app='crm_cskh' for downstream JUnit suites
    frappe.db.set_single_value("System Settings", "default_app", "crm_cskh")
    frappe.db.commit()
    frappe.clear_cache()

    print(json.dumps({
        "system_default_app_after": sys_default_after,
        "website_app_name_after": web_app_name_after,
        "portal_home_after": portal_home_after,
        "users_after": users_after,
        "preserved_other_system_default_app_frappe": preserved_frappe_after_patch,
        "preserved_admin_cleared_default_app_across_migrate": preserved_empty_after_migrate,
    }, ensure_ascii=False))
finally:
    frappe.destroy()
"""


def probe_http_login_matrix(
    base_http: str,
    site_name: str,
    actor_pw: str,
    emails: list[str],
) -> dict[str, dict[str, object]]:
    results: dict[str, dict[str, object]] = {}
    for email in emails:
        sess = HttpActorSession(base_http, site_name)
        st_login, body_login = sess.login_raw(email, actor_pw)
        assert st_login == 200, (email, st_login, body_login)
        home_page = str(body_login.get("home_page") or "")
        assert home_page.startswith("/"), (email, body_login)

        home_chain = sess.follow_redirects(home_page)
        login_route_chain = sess.follow_redirects("/login")
        st_direct_cskh, hdrs_direct_cskh, _ = sess.request(
            "GET", "/cskh", headers={"Accept": "text/html"}
        )
        st_direct_crm, hdrs_direct_crm, _ = sess.request(
            "GET", "/crm", headers={"Accept": "text/html"}
        )
        results[email] = {
            "login_post_status": st_login,
            "login_message": body_login.get("message"),
            "home_page": home_page,
            "home_page_chain": home_chain,
            "authenticated_login_page_chain": login_route_chain,
            "direct_cskh_status": st_direct_cskh,
            "direct_cskh_location": hdrs_direct_cskh.get("location"),
            "direct_crm_status": st_direct_crm,
            "direct_crm_location": hdrs_direct_crm.get("location"),
        }
    return results


def run_phase_a_migrate_and_suites(
    *,
    app_image: str,
    lock: dict[str, object],
    out_dir: Path,
    port: int,
) -> dict[str, object]:
    """Boots clean Frappe stack #1, proves double-migrate, non-care login matrix & JUnit suites."""
    project = f"cskh-wc-suites-{secrets.token_hex(4)}"
    site_name = "worker-care-suites.localhost"
    db_pw = secrets.token_hex(24)
    adm_pw = f"WcSuites#{secrets.token_hex(12)}"
    actor_pw = f"WcLoginMat#{secrets.token_hex(12)}"
    junit_dir = out_dir / "junit"
    junit_ui_dir = out_dir / "junit-ui"
    junit_dir.mkdir(parents=True, exist_ok=True)
    junit_ui_dir.mkdir(parents=True, exist_ok=True)

    matrix_emails = [
        "outsider.sys@mock.local",
        "outsider.web@mock.local",
        "personal.desk@mock.local",
        "outsider.frappe@mock.local",
        "outsider.legacycrm@mock.local",
        "care.legacycrm@mock.local",
    ]

    with tempfile.TemporaryDirectory(prefix="cskh-wc-suites-") as td:
        sec_file = Path(td) / "db_pw.txt"
        sec_file.write_text(db_pw + "\n", encoding="utf-8")
        compose_env = {
            "COMPOSE_PROJECT_NAME": project,
            "APP_IMAGE": app_image,
            "PULL_POLICY": "never",
            "SITE_NAME": site_name,
            "VERIFY_HTTP_PORT": str(port),
            "DB_PASSWORD_SECRETS_FILE": str(sec_file),
            "MARIADB_IMAGE": str(lock["infra_images"]["mariadb"]),  # type: ignore[index]
            "REDIS_IMAGE": str(lock["infra_images"]["redis"]),  # type: ignore[index]
        }
        compose_base = ["docker", "compose", "-f", str(COMPOSE_FILE), "-p", project]
        try:
            run_cmd(
                [
                    *compose_base,
                    "up",
                    "-d",
                    "--no-build",
                    "db",
                    "redis-cache",
                    "redis-queue",
                    "configurator",
                    "backend",
                    "websocket",
                    "frontend",
                ],
                env=compose_env,
            )

            init_cmd = (
                "set -euo pipefail; cd /home/frappe/frappe-bench; "
                "bench new-site --no-mariadb-socket --mariadb-user-host-login-scope=% "
                '--db-root-password "$DB_PW" --admin-password "$ADM_PW" '
                '--install-app crm --install-app crm_cskh "$SITE"; '
                'bench --site "$SITE" set-config allow_tests true; '
                "mkdir -p /tmp/wc-junit /tmp/wc-junit-ui"
            )
            run_cmd(
                [
                    *compose_base,
                    "exec",
                    "-T",
                    "-e",
                    f"DB_PW={db_pw}",
                    "-e",
                    f"ADM_PW={adm_pw}",
                    "-e",
                    f"SITE={site_name}",
                    "backend",
                    "bash",
                    "-lc",
                    init_cmd,
                ],
                env=compose_env,
                timeout=900,
            )

            # Pre-seed legacy enabled=1 state + non-care & personal default_app synthetic users BEFORE migrate
            pre_res = run_cmd(
                [
                    *compose_base,
                    "exec",
                    "-T",
                    "backend",
                    "/home/frappe/frappe-bench/env/bin/python",
                    "-c",
                    STAGE_PRE_MIGRATE_LOGIN_PY,
                ],
                env=compose_env,
                input_text=json.dumps({"site_name": site_name, "actor_pw": actor_pw}),
            )
            pre_info = json.loads(pre_res.stdout.strip().splitlines()[-1])

            run_cmd(
                [*compose_base, "restart", "backend", "websocket"],
                env=compose_env,
                timeout=120,
            )
            wait_for_ping(port, site_name, timeout_sec=90)
            base_http = f"http://127.0.0.1:{port}"

            # 1. Real Frappe HTTP login & redirect audit BEFORE migration
            login_before = probe_http_login_matrix(
                base_http=base_http,
                site_name=site_name,
                actor_pw=actor_pw,
                emails=matrix_emails,
            )

            # 2. Execute upgrade migration + double `bench migrate`
            upg_py = (
                "import json, os, subprocess, frappe; "
                "from crm_cskh.patches.v4_0 import worker_care_workspace; "
                "os.chdir('/home/frappe/frappe-bench/sites'); "
                f"site = {site_name!r}; "
                "m1 = subprocess.run(['bench', '--site', site, 'migrate'], cwd='/home/frappe/frappe-bench', capture_output=True, text=True, check=True); "
                "frappe.init(site=site, sites_path='.'); frappe.connect(); "
                "after_m1_enabled = int(frappe.db.get_value('CRM Form Script', 'CSKH - Open CSKH Page from Deal', 'enabled') or 0); "
                "cache_after_m1 = frappe.cache.get_value('wc_migrate_cache_probe'); "
                "frappe.destroy(); "
                "m2 = subprocess.run(['bench', '--site', site, 'migrate'], cwd='/home/frappe/frappe-bench', capture_output=True, text=True, check=True); "
                "frappe.init(site=site, sites_path='.'); frappe.connect(); "
                "after_m2_enabled = int(frappe.db.get_value('CRM Form Script', 'CSKH - Open CSKH Page from Deal', 'enabled') or 0); "
                "default_app_after_m2 = str(frappe.db.get_single_value('System Settings', 'default_app') or ''); "
                "lead_list_enabled = int(frappe.db.get_value('CRM Form Script', 'CSKH - Open CSKH Page', 'enabled') or 0); "
                "lead_form_enabled = int(frappe.db.get_value('CRM Form Script', 'CSKH - Open Lead CSKH Workspace', 'enabled') or 0); "
                "patch_logged = bool(frappe.db.exists('Patch Log', {'patch': 'crm_cskh.patches.v4_0.worker_care_workspace'})); "
                "worker_care_workspace.execute(); "
                "frappe.db.commit(); frappe.destroy(); "
                "print(json.dumps({"
                "'migrate_1_rc': m1.returncode, "
                "'migrate_2_rc': m2.returncode, "
                "'after_migrate_1_deal_script_enabled': after_m1_enabled, "
                "'cache_probe_after_migrate_1': cache_after_m1, "
                "'after_migrate_2_deal_script_enabled': after_m2_enabled, "
                "'default_app_after_migrate_2': default_app_after_m2, "
                "'lead_list_script_enabled': lead_list_enabled, "
                "'lead_form_script_enabled': lead_form_enabled, "
                "'patch_logged': patch_logged"
                "}))"
            )
            upg_res = run_cmd(
                [
                    *compose_base,
                    "exec",
                    "-T",
                    "backend",
                    "/home/frappe/frappe-bench/env/bin/python",
                    "-c",
                    upg_py,
                ],
                env=compose_env,
                timeout=600,
            )
            migrate_info = {
                "fresh_install_deal_script_enabled": pre_info[
                    "fresh_install_deal_script_enabled"
                ],
                **json.loads(upg_res.stdout.strip().splitlines()[-1]),
            }
            assert migrate_info["fresh_install_deal_script_enabled"] == 0, migrate_info
            assert migrate_info["after_migrate_1_deal_script_enabled"] == 0, (
                migrate_info
            )
            assert migrate_info["after_migrate_2_deal_script_enabled"] == 0, (
                migrate_info
            )
            assert migrate_info["default_app_after_migrate_2"] == "crm_cskh", (
                migrate_info
            )
            assert migrate_info["cache_probe_after_migrate_1"] is None, migrate_info
            assert migrate_info["lead_list_script_enabled"] == 1, migrate_info
            assert migrate_info["lead_form_script_enabled"] == 1, migrate_info
            assert migrate_info["patch_logged"] is True, migrate_info

            # Restart Gunicorn workers so post-migrate HTTP requests see fresh worker caches
            run_cmd(
                [*compose_base, "restart", "backend", "websocket"],
                env=compose_env,
                timeout=120,
            )
            wait_for_ping(port, site_name, timeout_sec=90)

            # 3. Real Frappe HTTP login & redirect audit AFTER migration
            login_after = probe_http_login_matrix(
                base_http=base_http,
                site_name=site_name,
                actor_pw=actor_pw,
                emails=matrix_emails,
            )

            post_cfg_res = run_cmd(
                [
                    *compose_base,
                    "exec",
                    "-T",
                    "backend",
                    "/home/frappe/frappe-bench/env/bin/python",
                    "-c",
                    INSPECT_POST_MIGRATE_CONFIG_PY,
                ],
                env=compose_env,
                input_text=json.dumps(
                    {"site_name": site_name, "emails": matrix_emails}
                ),
                timeout=300,
            )
            post_cfg = json.loads(post_cfg_res.stdout.strip().splitlines()[-1])

            # Strict assertions across BEFORE and AFTER migration for all 4 non-care cases + care control:
            for phase_name, phase_map in (
                ("before_migration", login_before),
                ("after_migration", login_after),
            ):
                # (a) System User without care roles -> /app (200), 0 loops, never /cskh, direct /cskh == 403
                sys_out = phase_map["outsider.sys@mock.local"]
                assert sys_out["home_page"] == "/app", (phase_name, sys_out)
                assert sys_out["home_page_chain"]["final_path"] == "/app", (
                    phase_name,
                    sys_out,
                )
                assert sys_out["home_page_chain"]["final_status"] == 200, (
                    phase_name,
                    sys_out,
                )
                assert sys_out["home_page_chain"]["redirect_count"] == 0, (
                    phase_name,
                    sys_out,
                )
                assert sys_out["home_page_chain"]["loop_detected"] is False, (
                    phase_name,
                    sys_out,
                )
                assert sys_out["home_page_chain"]["visited_cskh"] is False, (
                    phase_name,
                    sys_out,
                )
                assert (
                    sys_out["authenticated_login_page_chain"]["final_path"] == "/app"
                ), (phase_name, sys_out)
                assert (
                    sys_out["authenticated_login_page_chain"]["final_status"] == 200
                ), (phase_name, sys_out)
                assert (
                    sys_out["authenticated_login_page_chain"]["redirect_count"] == 1
                ), (phase_name, sys_out)
                assert (
                    sys_out["authenticated_login_page_chain"]["loop_detected"] is False
                ), (phase_name, sys_out)
                assert (
                    sys_out["authenticated_login_page_chain"]["visited_cskh"] is False
                ), (phase_name, sys_out)
                assert sys_out["direct_cskh_status"] == 403, (phase_name, sys_out)
                assert sys_out["direct_crm_status"] == 403, (phase_name, sys_out)

                # (b) Website User without care roles -> /me (200), 0 loops, never /cskh, direct /cskh == 403
                web_out = phase_map["outsider.web@mock.local"]
                assert web_out["home_page"] == "/me", (phase_name, web_out)
                assert web_out["home_page_chain"]["final_path"] == "/me", (
                    phase_name,
                    web_out,
                )
                assert web_out["home_page_chain"]["final_status"] == 200, (
                    phase_name,
                    web_out,
                )
                assert web_out["home_page_chain"]["loop_detected"] is False, (
                    phase_name,
                    web_out,
                )
                assert web_out["home_page_chain"]["visited_cskh"] is False, (
                    phase_name,
                    web_out,
                )
                assert (
                    web_out["authenticated_login_page_chain"]["final_path"] == "/me"
                ), (phase_name, web_out)
                assert (
                    web_out["authenticated_login_page_chain"]["final_status"] == 200
                ), (phase_name, web_out)
                assert (
                    web_out["authenticated_login_page_chain"]["redirect_count"] == 1
                ), (phase_name, web_out)
                assert (
                    web_out["authenticated_login_page_chain"]["loop_detected"] is False
                ), (phase_name, web_out)
                assert (
                    web_out["authenticated_login_page_chain"]["visited_cskh"] is False
                ), (phase_name, web_out)
                assert web_out["direct_cskh_status"] == 403, (phase_name, web_out)
                assert web_out["direct_crm_status"] == 403, (phase_name, web_out)

                # (c) Personal default_app='frappe' (both care-role user & non-care user) -> /app (200), preserved!
                pers_care = phase_map["personal.desk@mock.local"]
                assert pers_care["home_page"] == "/app", (phase_name, pers_care)
                assert pers_care["home_page_chain"]["final_path"] == "/app", (
                    phase_name,
                    pers_care,
                )
                assert pers_care["home_page_chain"]["final_status"] == 200, (
                    phase_name,
                    pers_care,
                )
                assert (
                    pers_care["authenticated_login_page_chain"]["final_path"] == "/app"
                ), (phase_name, pers_care)
                assert (
                    pers_care["authenticated_login_page_chain"]["redirect_count"] == 1
                ), (phase_name, pers_care)
                assert pers_care["direct_cskh_status"] == 200, (phase_name, pers_care)

                pers_out = phase_map["outsider.frappe@mock.local"]
                assert pers_out["home_page"] == "/app", (phase_name, pers_out)
                assert pers_out["home_page_chain"]["final_path"] == "/app", (
                    phase_name,
                    pers_out,
                )
                assert pers_out["home_page_chain"]["final_status"] == 200, (
                    phase_name,
                    pers_out,
                )
                assert pers_out["home_page_chain"]["visited_cskh"] is False, (
                    phase_name,
                    pers_out,
                )
                assert pers_out["direct_cskh_status"] == 403, (phase_name, pers_out)

                # (d) Outsider with legacy default_app='crm' -> /app (200), 0 loops, never /cskh, direct /cskh == 403
                leg_out = phase_map["outsider.legacycrm@mock.local"]
                assert leg_out["home_page"] == "/app", (phase_name, leg_out)
                assert leg_out["home_page_chain"]["final_path"] == "/app", (
                    phase_name,
                    leg_out,
                )
                assert leg_out["home_page_chain"]["final_status"] == 200, (
                    phase_name,
                    leg_out,
                )
                assert leg_out["home_page_chain"]["redirect_count"] == 0, (
                    phase_name,
                    leg_out,
                )
                assert leg_out["home_page_chain"]["loop_detected"] is False, (
                    phase_name,
                    leg_out,
                )
                assert leg_out["home_page_chain"]["visited_cskh"] is False, (
                    phase_name,
                    leg_out,
                )
                assert (
                    leg_out["authenticated_login_page_chain"]["final_path"] == "/app"
                ), (phase_name, leg_out)
                assert (
                    leg_out["authenticated_login_page_chain"]["redirect_count"] == 1
                ), (phase_name, leg_out)
                assert (
                    leg_out["authenticated_login_page_chain"]["visited_cskh"] is False
                ), (phase_name, leg_out)
                assert leg_out["direct_cskh_status"] == 403, (phase_name, leg_out)
                assert leg_out["direct_crm_status"] == 403, (phase_name, leg_out)

            # Care-role user with legacy default_app='crm': before='/crm' (302->/cskh), after='/cskh' (200 direct)
            assert login_before["care.legacycrm@mock.local"]["home_page"] == "/crm", (
                login_before["care.legacycrm@mock.local"]
            )
            assert (
                login_before["care.legacycrm@mock.local"]["home_page_chain"][
                    "final_path"
                ]
                == "/cskh"
            ), login_before["care.legacycrm@mock.local"]
            assert (
                login_before["care.legacycrm@mock.local"]["home_page_chain"][
                    "final_status"
                ]
                == 200
            ), login_before["care.legacycrm@mock.local"]
            assert login_after["care.legacycrm@mock.local"]["home_page"] == "/cskh", (
                login_after["care.legacycrm@mock.local"]
            )
            assert (
                login_after["care.legacycrm@mock.local"]["home_page_chain"][
                    "final_path"
                ]
                == "/cskh"
            ), login_after["care.legacycrm@mock.local"]
            assert (
                login_after["care.legacycrm@mock.local"]["home_page_chain"][
                    "final_status"
                ]
                == 200
            ), login_after["care.legacycrm@mock.local"]
            assert (
                login_after["care.legacycrm@mock.local"]["home_page_chain"][
                    "redirect_count"
                ]
                == 0
            ), login_after["care.legacycrm@mock.local"]
            assert (
                login_after["care.legacycrm@mock.local"][
                    "authenticated_login_page_chain"
                ]["final_path"]
                == "/cskh"
            ), login_after["care.legacycrm@mock.local"]
            assert (
                login_after["care.legacycrm@mock.local"][
                    "authenticated_login_page_chain"
                ]["redirect_count"]
                == 1
            ), login_after["care.legacycrm@mock.local"]

            # Verify DB config preservation across migration
            assert (
                post_cfg["website_app_name_after"] == "[DỮ LIỆU GIẢ LẬP] Cổng Nhân Lực"
            ), post_cfg
            assert post_cfg["portal_home_after"] == "/me", post_cfg
            assert (
                post_cfg["users_after"]["personal.desk@mock.local"]["default_app"]
                == "frappe"
            ), post_cfg
            assert (
                post_cfg["users_after"]["outsider.frappe@mock.local"]["default_app"]
                == "frappe"
            ), post_cfg
            assert (
                post_cfg["users_after"]["outsider.legacycrm@mock.local"]["default_app"]
                == "crm"
            ), post_cfg
            assert (
                post_cfg["users_after"]["care.legacycrm@mock.local"]["default_app"]
                == "crm_cskh"
            ), post_cfg
            assert post_cfg["preserved_other_system_default_app_frappe"] == "frappe", (
                post_cfg
            )
            assert (
                post_cfg["preserved_admin_cleared_default_app_across_migrate"] == ""
            ), post_cfg

            non_care_login_report = {
                "status": "PASS",
                "is_synthetic": True,
                "site_name": site_name,
                "before_migration_config": {
                    "system_default_app": pre_info["system_default_app_before"],
                    "website_app_name": pre_info["website_app_name_before"],
                    "portal_home": pre_info["portal_home_before"],
                    "users": pre_info["users_before"],
                },
                "after_migration_config": post_cfg,
                "http_login_before_migration": login_before,
                "http_login_after_migration": login_after,
            }
            (out_dir / "non-care-login-migration-report.json").write_text(
                json.dumps(non_care_login_report, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

            suite_results: dict[str, dict[str, int]] = {}
            for mod, bucket in SUITE_MODULES:
                slug = mod.rsplit(".", 1)[-1]
                c_dir = "/tmp/wc-junit-ui" if bucket == "junit-ui" else "/tmp/wc-junit"
                run_cmd(
                    [
                        *compose_base,
                        "exec",
                        "-T",
                        "-e",
                        "CI=true",
                        "backend",
                        "bash",
                        "-lc",
                        (
                            f"cd /home/frappe/frappe-bench && "
                            f"bench --site {site_name} --verbose run-tests "
                            f"--module '{mod}' --junit-xml-output '{c_dir}/{slug}.junit.xml'"
                        ),
                    ],
                    env=compose_env,
                    timeout=600,
                )

            cid = run_cmd(
                [*compose_base, "ps", "-q", "backend"], env=compose_env
            ).stdout.strip()
            run_cmd(
                ["docker", "cp", f"{cid}:/tmp/wc-junit/.", str(junit_dir)],
                env=compose_env,
            )
            run_cmd(
                ["docker", "cp", f"{cid}:/tmp/wc-junit-ui/.", str(junit_ui_dir)],
                env=compose_env,
            )

            for mod, bucket in SUITE_MODULES:
                slug = mod.rsplit(".", 1)[-1]
                xml_file = (
                    junit_ui_dir if bucket == "junit-ui" else junit_dir
                ) / f"{slug}.junit.xml"
                counts = parse_junit_counts(xml_file)
                if (
                    counts["tests"] <= 0
                    or counts["failures"] > 0
                    or counts["errors"] > 0
                    or counts["skipped"] > 0
                ):
                    raise AssertionError(
                        f"Frappe suite {mod} failed or skipped tests: {counts}"
                    )
                suite_results[mod] = counts

            # Also gate p3_ui against canonical inventory
            run_cmd(
                [
                    sys.executable,
                    str(REPO_ROOT / "deploy" / "dev" / "seed" / "ci_junit_gate.py"),
                    "--inventory",
                    str(REPO_ROOT / "deploy" / "p3" / "ui_test_inventory.json"),
                    "--xml-dir",
                    str(junit_ui_dir),
                    "--out",
                    str(out_dir / "p3-ui-junit-gate.json"),
                ]
            )
            return {
                "status": "PASS",
                "site_name": site_name,
                "double_migrate_and_deal_script_audit": migrate_info,
                "non_care_login_and_migration_matrix": non_care_login_report,
                "frappe_test_suites": suite_results,
            }
        finally:
            subprocess.run(
                [*compose_base, "down", "-v", "--remove-orphans"],
                env={**os.environ, **compose_env},
                capture_output=True,
                check=False,
                timeout=180,
            )


SEED_SYNTHETIC_E2E_PY = r"""
import json, os, sys
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo
import frappe
from frappe.utils import add_to_date, now_datetime
from crm_cskh.patches.v2_0 import p2_schema_and_seeds
from crm_cskh.patches.v3_0 import p3_schema_and_seeds
from crm_cskh.services import bod_anonymizer
from crm_cskh.services import identity as identity_service
from crm_cskh.services import ownership
from crm_cskh.services.phone_identity import normalize_vn_phone
from crm_cskh.v6_models import authorized_v6_write
from crm_cskh.api import workflow as wf_api

cfg = json.loads(sys.stdin.read())
site = cfg["site_name"]
actor_pw = cfg["actor_pw"]

os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=site, sites_path=".")
frappe.connect()
frappe.set_user("Administrator")
try:
    frappe.db.set_single_value("System Settings", "language", "vi")
    frappe.db.set_single_value("System Settings", "time_zone", "Asia/Ho_Chi_Minh")
    frappe.db.set_single_value("System Settings", "country", "Vietnam")
    frappe.db.set_single_value("System Settings", "setup_complete", 1)
    frappe.db.set_value("User", "Administrator", {"language": "vi", "time_zone": "Asia/Ho_Chi_Minh"})
    frappe.db.set_single_value("FCRM Settings", "enable_sales_hierarchy", 1)

    p2_schema_and_seeds.execute()
    p3_schema_and_seeds.execute()

    for rname in ("CSKH BOD Viewer", "CSKH CRM Admin", "Sales Manager", "Sales User", "System Manager"):
        if not frappe.db.exists("Role", rname):
            frappe.get_doc({"doctype": "Role", "role_name": rname, "desk_access": 1}).insert(ignore_permissions=True)

    actors = [
        ("staff.a@mock.local", "[DỮ LIỆU GIẢ LẬP] Nhân viên Marketing A", ["Sales User"]),
        ("staff.b@mock.local", "[DỮ LIỆU GIẢ LẬP] Nhân viên Marketing B", ["Sales User"]),
        ("staff.c@mock.local", "[DỮ LIỆU GIẢ LẬP] Nhân viên Marketing C", ["Sales User"]),
        ("leader.a@mock.local", "[DỮ LIỆU GIẢ LẬP] Trưởng nhóm Marketing A", ["Sales Manager", "Sales User"]),
        ("leader.b@mock.local", "[DỮ LIỆU GIẢ LẬP] Trưởng nhóm Marketing B", ["Sales Manager", "Sales User"]),
        ("crm.admin@mock.local", "[DỮ LIỆU GIẢ LẬP] Quản trị Chăm sóc NLĐ", ["CSKH CRM Admin"]),
        (
            "crm.sysadmin@mock.local",
            "[DỮ LIỆU GIẢ LẬP] Quản trị Hệ thống CSKH",
            ["CSKH CRM Admin", "Sales Manager", "Sales User", "System Manager"],
        ),
        ("bod.viewer@mock.local", "[DỮ LIỆU GIẢ LẬP] Ban Giám đốc (0 PII)", ["CSKH BOD Viewer"]),
    ]
    for email, fname, uroles in actors:
        if not frappe.db.exists("User", email):
            frappe.get_doc({
                "doctype": "User",
                "email": email,
                "first_name": fname,
                "enabled": 1,
                "language": "vi",
                "time_zone": "Asia/Ho_Chi_Minh",
                "send_welcome_email": 0,
                "user_type": "System User",
            }).insert(ignore_permissions=True)
        u = frappe.get_doc("User", email)
        u.enabled = 1
        u.language = "vi"
        u.time_zone = "Asia/Ho_Chi_Minh"
        u.new_password = actor_pw
        u.roles = []
        for rn in uroles:
            u.append("roles", {"role": rn})
        u.save(ignore_permissions=True)

    # Hierarchy: Team A (leader.a -> staff.a, staff.b), Team B (leader.b -> staff.c)
    nodes = {}
    for label, uemail, is_grp, parent_label in (
        ("Team A", "leader.a@mock.local", 1, None),
        ("Staff A", "staff.a@mock.local", 0, "Team A"),
        ("Staff B", "staff.b@mock.local", 0, "Team A"),
        ("Team B", "leader.b@mock.local", 1, None),
        ("Staff C", "staff.c@mock.local", 0, "Team B"),
    ):
        existing = frappe.db.get_value("CRM Sales Hierarchy", {"user": uemail}, "name")
        if existing:
            nodes[label] = existing
        else:
            h_payload = {
                "doctype": "CRM Sales Hierarchy",
                "is_group": is_grp,
                "user": uemail,
                "reports_to": nodes.get(parent_label) if parent_label else None,
            }
            if frappe.db.has_column("CRM Sales Hierarchy", "full_name"):
                h_payload["full_name"] = label
            d = frappe.get_doc(h_payload).insert(ignore_permissions=True)
            nodes[label] = d.name

    frappe.db.sql(
        "UPDATE `tabCSKH Team Membership History` SET effective_from = '2026-01-01 00:00:00' WHERE effective_to IS NULL"
    )

    camp_a1 = frappe.get_doc({
        "doctype": "CSKH Campaign",
        "code": "CAMP-MOCK-A1",
        "title": "[DỮ LIỆU GIẢ LẬP] Chiến dịch Tuyển NLĐ Bắc Ninh",
        "status": "Active",
        "team_scope": nodes["Team A"],
    }).insert(ignore_permissions=True).name

    camp_a2 = frappe.get_doc({
        "doctype": "CSKH Campaign",
        "code": "CAMP-MOCK-A2",
        "title": "[DỮ LIỆU GIẢ LẬP] Chiến dịch Chăm sóc NLĐ Điện tử",
        "status": "Active",
        "team_scope": nodes["Team A"],
    }).insert(ignore_permissions=True).name

    camp_b1 = frappe.get_doc({
        "doctype": "CSKH Campaign",
        "code": "CAMP-MOCK-B1",
        "title": "[DỮ LIỆU GIẢ LẬP] Chiến dịch Đội B Hải Phòng",
        "status": "Active",
        "team_scope": nodes["Team B"],
    }).insert(ignore_permissions=True).name

    for camp_id, user_email, team_id in (
        (camp_a1, "staff.a@mock.local", nodes["Team A"]),
        (camp_a1, "staff.b@mock.local", nodes["Team A"]),
        (camp_a2, "staff.a@mock.local", nodes["Team A"]),
        (camp_b1, "staff.c@mock.local", nodes["Team B"]),
    ):
        frappe.get_doc({
            "doctype": "CSKH Assignment Rule",
            "campaign": camp_id,
            "user": user_email,
            "weight": 50,
            "capacity_limit": 0,
            "version": 1,
            "enabled": 1,
            "team": team_id,
        }).insert(ignore_permissions=True)

    seq = [1000]
    def make_worker_lead(name_label: str, owner_email: str) -> tuple[str, str]:
        seq[0] += 1
        phone = f"0917{seq[0]:06d}"
        norm = normalize_vn_phone(phone)
        lead_doc = frappe.get_doc({
            "doctype": "CRM Lead",
            "first_name": name_label,
            "lead_name": name_label,
            "mobile_no": phone,
            "status": "New",
            "lead_owner": owner_email,
        }).insert(ignore_permissions=True)
        identity_service.claim_canonical_identity(norm, lead_doc.name)
        return lead_doc.name, phone

    def assign_item(camp_id: str, lead_id: str, target_email: str, tag: str) -> str:
        wi = frappe.get_doc({
            "doctype": "CSKH Work Item",
            "campaign": camp_id,
            "lead": lead_id,
            "status": "queued",
        }).insert(ignore_permissions=True)
        if not frappe.db.exists("CSKH Active Claim", {"lead": lead_id}):
            frappe.get_doc({
                "doctype": "CSKH Active Claim",
                "lead": lead_id,
                "campaign": camp_id,
                "work_item": wi.name,
            }).insert(ignore_permissions=True)
        ownership.assign(
            wi.name,
            target_email,
            reason=f"[DỮ LIỆU GIẢ LẬP] Phân công {tag}",
            request_id=f"seed-{tag}-{wi.name}",
            actor="crm.admin@mock.local",
        )
        return wi.name

    # 55 distinct worker Leads for staff.a in camp_a1 + 6 shared Leads in camp_a2 => 61 Work Items / 55 distinct workers
    staff_a_leads = []
    staff_a_wis = []
    for idx in range(1, 56):
        lbl = (
            "[DỮ LIỆU GIẢ LẬP] Công nhân Đặc Biệt 01"
            if idx == 1
            else f"[DỮ LIỆU GIẢ LẬP] Người lao động Mẫu A{idx:02d}"
        )
        lid, ph = make_worker_lead(lbl, "staff.a@mock.local")
        wi_name = assign_item(camp_a1, lid, "staff.a@mock.local", f"a1-{idx}")
        staff_a_leads.append((lid, ph))
        staff_a_wis.append(wi_name)

    # Simulate 6 pre-v6 historical multi-campaign active rows (`active_lead_lock` NULL on historical
    # secondary row, keeping canonical `camp_a1` Active Claim row locked under `UNIQUE(active_lead_lock)`).
    for idx in range(6):
        shared_lid = staff_a_leads[idx][0]
        if frappe.db.has_column("CSKH Work Item", "active_lead_lock"):
            frappe.db.set_value(
                "CSKH Work Item",
                staff_a_wis[idx],
                "active_lead_lock",
                None,
                update_modified=False,
            )
        wi_dup = frappe.get_doc({
            "doctype": "CSKH Work Item",
            "campaign": camp_a2,
            "lead": shared_lid,
            "status": "assigned",
            "assigned_to": "staff.a@mock.local",
            "assigned_at": now_datetime(),
        }).insert(ignore_permissions=True)
        if frappe.db.has_column("CSKH Work Item", "active_lead_lock"):
            frappe.db.set_value(
                "CSKH Work Item",
                wi_dup.name,
                "active_lead_lock",
                None,
                update_modified=False,
            )
            frappe.db.set_value(
                "CSKH Work Item",
                staff_a_wis[idx],
                "active_lead_lock",
                shared_lid,
                update_modified=False,
            )
        staff_a_wis.append(wi_dup.name)

    # 8 worker Leads for staff.b in camp_a1
    staff_b_wis = []
    for idx in range(1, 9):
        lid, _ = make_worker_lead(f"[DỮ LIỆU GIẢ LẬP] Người lao động Mẫu B{idx:02d}", "staff.b@mock.local")
        staff_b_wis.append(assign_item(camp_a1, lid, "staff.b@mock.local", f"b1-{idx}"))

    # 5 worker Leads for staff.c in camp_b1
    for idx in range(1, 6):
        lid, _ = make_worker_lead(f"[DỮ LIỆU GIẢ LẬP] Người lao động Đội B C{idx:02d}", "staff.c@mock.local")
        assign_item(camp_b1, lid, "staff.c@mock.local", f"c1-{idx}")

    # Record real attempts & callbacks for staff.a
    ict = ZoneInfo("Asia/Ho_Chi_Minh")
    now_naive = now_datetime()
    now_local = now_naive.replace(tzinfo=ict) if now_naive.tzinfo is None else now_naive.astimezone(ict)
    end_of_today_naive = datetime.combine(now_local.date(), dtime(23, 55, 0))
    if end_of_today_naive <= now_naive:
        end_of_today_naive = add_to_date(now_naive, minutes=2)
    tomorrow_naive = datetime.combine(now_local.date() + timedelta(days=1), dtime(10, 0, 0))
    yesterday_naive = add_to_date(now_naive, hours=-26)

    frappe.set_user("staff.a@mock.local")
    # 4 connected attempts (without follow-up)
    conn_attempt_ids = []
    for wi_conn in staff_a_wis[10:14]:
        res_conn = wf_api.record_attempt(
            work_item=wi_conn,
            channel="phone_call",
            outcome_code="connected_interested",
            note="[DỮ LIỆU GIẢ LẬP] Người lao động quan tâm đơn hàng lắp ráp điện tử",
            idempotency_key=f"seed-conn-{wi_conn}",
        )
        conn_attempt_ids.append(res_conn["attempt_id"])

    # 3 attempted-unconnected with callbacks due today (2 future today + 1 earlier today/overdue)
    for idx, wi_td in enumerate(staff_a_wis[14:16]):
        wf_api.record_attempt(
            work_item=wi_td,
            channel="phone_call",
            outcome_code="no_answer",
            note=f"[DỮ LIỆU GIẢ LẬP] Chưa bắt máy - hẹn gọi lại trong ngày ({idx + 1})",
            followup_due_at=str(end_of_today_naive),
            followup_title="[DỮ LIỆU GIẢ LẬP] Lịch hẹn chăm sóc hôm nay",
            idempotency_key=f"seed-today-{wi_td}",
        )

    # 2 overdue callbacks (yesterday)
    frappe.set_user("Administrator")
    overdue_task_ids = []
    for idx, wi_od in enumerate(staff_a_wis[16:18]):
        frappe.set_user("staff.a@mock.local")
        res_od = wf_api.record_attempt(
            work_item=wi_od,
            channel="phone_call",
            outcome_code="no_answer",
            note=f"[DỮ LIỆU GIẢ LẬP] Hẹn gọi lại quá hạn ({idx + 1})",
            followup_due_at=str(tomorrow_naive),
            followup_title="[DỮ LIỆU GIẢ LẬP] Lịch hẹn quá hạn",
            idempotency_key=f"seed-od-{wi_od}",
        )
        frappe.set_user("Administrator")
        frappe.db.set_value("CRM Task", res_od["callback_task"], "due_date", str(yesterday_naive), update_modified=False)
        overdue_task_ids.append(res_od["callback_task"])

    # 1 open callback tomorrow
    frappe.set_user("staff.a@mock.local")
    wf_api.record_attempt(
        work_item=staff_a_wis[18],
        channel="zalo",
        outcome_code="message_sent_no_reply",
        note="[DỮ LIỆU GIẢ LẬP] Đã nhắn Zalo thông tin ca làm việc",
        followup_due_at=str(tomorrow_naive),
        followup_title="[DỮ LIỆU GIẢ LẬP] Hẹn kiểm tra phản hồi ngày mai",
        idempotency_key=f"seed-tmr-{staff_a_wis[18]}",
    )

    # 1 Done callback & 1 Cancelled callback -> must be excluded from open/today/overdue
    res_done = wf_api.record_attempt(
        work_item=staff_a_wis[19],
        channel="phone_call",
        outcome_code="no_answer",
        note="[DỮ LIỆU GIẢ LẬP] Lịch hẹn đã hoàn tất",
        followup_due_at=str(end_of_today_naive),
        followup_title="[DỮ LIỆU GIẢ LẬP] Lịch đã hoàn thành",
        idempotency_key=f"seed-done-{staff_a_wis[19]}",
    )
    res_cancel = wf_api.record_attempt(
        work_item=staff_a_wis[20],
        channel="phone_call",
        outcome_code="no_answer",
        note="[DỮ LIỆU GIẢ LẬP] Lịch hẹn đã hủy",
        followup_due_at=str(end_of_today_naive),
        followup_title="[DỮ LIỆU GIẢ LẬP] Lịch đã hủy",
        idempotency_key=f"seed-cancel-{staff_a_wis[20]}",
    )
    frappe.set_user("Administrator")
    frappe.db.set_value("CRM Task", res_done["callback_task"], "status", "Done", update_modified=False)
    frappe.db.set_value("CRM Task", res_cancel["callback_task"], "status", "Canceled", update_modified=False)

    # Mark 2 worker Leads DNC (staff_a_leads[0] has 2 Work Items across camp_a1 + camp_a2!)
    for dnc_lead in (staff_a_leads[0][0], staff_a_leads[25][0]):
        frappe.db.set_value(
            "CRM Lead",
            dnc_lead,
            {"cskh_do_not_contact": 1, "cskh_dnc_reason": "[DỮ LIỆU GIẢ LẬP] Không muốn nhận cuộc gọi"},
            update_modified=False,
        )

    # Set converted=1 on 2 Leads + create 1 legacy CRM Deal (with matching keyword 'Đặc Biệt')
    if frappe.db.has_column("CRM Lead", "converted"):
        frappe.db.set_value("CRM Lead", staff_a_leads[10][0], "converted", 1, update_modified=False)
        frappe.db.set_value("CRM Lead", staff_a_leads[11][0], "converted", 1, update_modified=False)

    org_doc = frappe.get_doc({
        "doctype": "CRM Organization",
        "organization_name": "[DỮ LIỆU GIẢ LẬP] Nhà máy Điện tử Bắc Ninh",
        "annual_revenue": 120000000,
    }).insert(ignore_permissions=True)

    deal_org_doc = frappe.get_doc({
        "doctype": "CRM Organization",
        "organization_name": "[DỮ LIỆU GIẢ LẬP] Đối tác Giao dịch Đặc Biệt 01",
        "annual_revenue": 120000000,
    }).insert(ignore_permissions=True)

    contact_doc = frappe.get_doc({
        "doctype": "Contact",
        "first_name": "[DỮ LIỆU GIẢ LẬP] Liên hệ Nhân sự",
        "company_name": org_doc.name,
    }).insert(ignore_permissions=True)

    deal_status = "Qualification"
    if not frappe.db.exists("CRM Deal Status", deal_status):
        deal_status = (
            frappe.db.get_value(
                "CRM Deal Status", {"type": ["not in", ["Lost", "Won"]]}, "name"
            )
            or frappe.db.get_value(
                "CRM Deal Status", {"name": ["!=", "Lost"]}, "name"
            )
        )
    deal_payload = {
        "doctype": "CRM Deal",
        "deal_owner": "staff.a@mock.local",
        "annual_revenue": 120000000,
    }
    if deal_status:
        deal_payload["status"] = deal_status
    if frappe.db.has_column("CRM Deal", "organization"):
        deal_payload["organization"] = deal_org_doc.name
    if frappe.db.has_column("CRM Deal", "organization_name"):
        deal_payload["organization_name"] = deal_org_doc.organization_name
    if frappe.db.has_column("CRM Deal", "lead_name"):
        deal_payload["lead_name"] = "[DỮ LIỆU GIẢ LẬP] Giao dịch Đặc Biệt 01"
    legacy_deal = frappe.get_doc(deal_payload).insert(ignore_permissions=True)

    # Native Call Log on primary test Lead
    primary_lead_id, primary_phone = staff_a_leads[1]
    primary_wi_id = staff_a_wis[1]
    call_log_doc = frappe.get_doc({
        "doctype": "CRM Call Log",
        "id": f"MOCK-CL-{frappe.generate_hash(length=8)}",
        "type": "Outgoing",
        "status": "Completed",
        "from": "+842473008899",
        "to": primary_phone,
        "duration": 52,
        "start_time": add_to_date(now_naive, minutes=-15),
        "end_time": add_to_date(now_naive, minutes=-14),
        "caller": "staff.a@mock.local",
        "reference_doctype": "CRM Lead",
        "reference_docname": primary_lead_id,
    }).insert(ignore_permissions=True)

    # Seed real CSKH SLA Obligations on staff.a active Work Items (1 extra open + 1 breached overdue;
    # plus 1 paused, 1 informational_only, and 1 mismatched-owner obligation that must be excluded)
    if frappe.db.exists("DocType", "CSKH SLA Obligation"):
        from crm_cskh.p3_models import authorized_sla_write
        sla_wi_open = staff_a_wis[3]
        sla_lead_open = frappe.db.get_value("CSKH Work Item", sla_wi_open, "lead")
        sla_wi_over = staff_a_wis[4]
        sla_lead_over = frappe.db.get_value("CSKH Work Item", sla_wi_over, "lead")
        past_sla_due = add_to_date(now_naive, hours=-3)
        fut_sla_due = add_to_date(now_naive, hours=4)
        with authorized_sla_write():
            frappe.get_doc({
                "doctype": "CSKH SLA Obligation",
                "obligation_type": "FIRST_ATTEMPT",
                "work_item": sla_wi_open,
                "lead": sla_lead_open,
                "campaign": camp_a1,
                "owner_user": "staff.a@mock.local",
                "attribution_status": "authoritative",
                "status": "open",
                "started_at": add_to_date(now_naive, hours=-1),
                "original_due_at": fut_sla_due,
                "effective_due_at": fut_sla_due,
                "idempotency_key": f"seed-sla-open-{sla_wi_open}",
            }).insert(ignore_permissions=True)
            frappe.get_doc({
                "doctype": "CSKH SLA Obligation",
                "obligation_type": "FIRST_ATTEMPT",
                "work_item": sla_wi_over,
                "lead": sla_lead_over,
                "campaign": camp_a1,
                "owner_user": "staff.a@mock.local",
                "attribution_status": "authoritative",
                "status": "breached_open",
                "started_at": add_to_date(now_naive, hours=-5),
                "original_due_at": past_sla_due,
                "effective_due_at": past_sla_due,
                "breached_at": past_sla_due,
                "idempotency_key": f"seed-sla-over-{sla_wi_over}",
            }).insert(ignore_permissions=True)
            for sla_idx, extra_sla in enumerate((
                {"is_paused": 1, "owner_user": "staff.a@mock.local"},
                {"informational_only": 1, "owner_user": "staff.a@mock.local"},
                {"owner_user": "staff.b@mock.local"},
            )):
                frappe.get_doc({
                    "doctype": "CSKH SLA Obligation",
                    "obligation_type": "FIRST_CONNECTED",
                    "work_item": sla_wi_open,
                    "lead": sla_lead_open,
                    "campaign": camp_a1,
                    "attribution_status": "authoritative",
                    "status": "open",
                    "started_at": add_to_date(now_naive, hours=-2),
                    "original_due_at": past_sla_due,
                    "effective_due_at": past_sla_due,
                    "idempotency_key": f"seed-sla-excl-{sla_idx}-{sla_wi_open}",
                    **extra_sla,
                }).insert(ignore_permissions=True)

    # Saved/pinned CRM View Settings: 1 for CRM Deal (must be filtered out) + 1 for CRM Lead (must stay)
    assert frappe.db.exists("DocType", "CRM View Settings"), "CRM View Settings DocType missing"
    lv = frappe.get_doc({
        "doctype": "CRM View Settings",
        "label": "[Giả lập] NLĐ Ưu tiên",
        "dt": "CRM Lead",
        "type": "list",
        "route_name": "Leads",
        "public": 1,
        "pinned": 1,
        "user": "staff.a@mock.local",
    }).insert(ignore_permissions=True)
    dv = frappe.get_doc({
        "doctype": "CRM View Settings",
        "label": "[Giả lập] Deal Doanh thu Cũ",
        "dt": "CRM Deal",
        "type": "list",
        "route_name": "Deals",
        "public": 1,
        "pinned": 1,
        "user": "staff.a@mock.local",
    }).insert(ignore_permissions=True)
    pinned_lead_view = lv.name
    pinned_deal_view = dv.name

    # F-P4-WC-DOM-03 fixture coverage: exercise BOTH Leads WITH explicit `cskh_worker_code`
    # AND Leads WITHOUT `cskh_worker_code` (`NULL`, triggering fallback `WKR-{lead_id}`).
    seeded_wcode_lead_id = staff_a_leads[10][0]
    seeded_wcode_val = f"WKR-SEED-{seeded_wcode_lead_id}"
    null_wcode_lead_id = staff_a_leads[11][0]
    if frappe.db.has_column("CRM Lead", "cskh_worker_code"):
        for explicit_lid in (staff_a_leads[2][0], seeded_wcode_lead_id):
            frappe.db.set_value(
                "CRM Lead",
                explicit_lid,
                "cskh_worker_code",
                f"WKR-SEED-{explicit_lid}",
                update_modified=False,
            )
        for null_lid in (primary_lead_id, null_wcode_lead_id):
            frappe.db.set_value(
                "CRM Lead",
                null_lid,
                "cskh_worker_code",
                None,
                update_modified=False,
            )

    # Pure BOD role verification (never coupled with CRM Admin / System Manager / operational roles)
    bod_roles = sorted(frappe.get_roles("bod.viewer@mock.local"))
    assert "CSKH BOD Viewer" in bod_roles, bod_roles
    for forbidden_bod_role in ("CSKH CRM Admin", "System Manager", "Sales Manager", "Sales User"):
        assert forbidden_bod_role not in bod_roles, (forbidden_bod_role, bod_roles)

    # Deterministic site-scoped BOD anonymous codes for 1:1 MariaDB SQL <-> API/DOM reconciliation
    bod_staff_alias_map = {
        su: bod_anonymizer.anonymize_staff_user(su)
        for su in ("staff.a@mock.local", "staff.b@mock.local", "staff.c@mock.local")
    }
    assert len(set(bod_staff_alias_map.values())) == 3, bod_staff_alias_map

    # R4 synthetic `CSKH Referrer` record for live Desk/REST RBAC verification
    sample_referrer_code = "REF-MOCK-R4-01"
    if not frappe.db.exists("CSKH Referrer", sample_referrer_code):
        with authorized_v6_write():
            frappe.get_doc({
                "doctype": "CSKH Referrer",
                "referrer_code": sample_referrer_code,
                "full_name": "[DỮ LIỆU GIẢ LẬP] CTV Kiểm Thử R4",
                "phone": "0917999888",
                "normalized_phone": normalize_vn_phone("0917999888"),
                "status": "Active",
            }).insert(ignore_permissions=True)

    frappe.db.commit()
    frappe.clear_cache()
    print(json.dumps({
        "special_search_lead_id": staff_a_leads[0][0],
        "primary_lead_id": primary_lead_id,
        "primary_phone": primary_phone,
        "primary_work_item_id": primary_wi_id,
        "reassign_work_item_id": staff_a_wis[6],
        "staff_b_sample_wi_id": staff_b_wis[0],
        "seeded_worker_code_lead_id": seeded_wcode_lead_id,
        "seeded_worker_code_value": seeded_wcode_val,
        "seeded_worker_code_wi_id": staff_a_wis[10],
        "null_worker_code_lead_id": null_wcode_lead_id,
        "null_worker_code_fallback": f"WKR-{null_wcode_lead_id}",
        "null_worker_code_wi_id": staff_a_wis[11],
        "sample_attempt_id": conn_attempt_ids[0],
        "sample_overdue_task_id": overdue_task_ids[0],
        "sample_referrer_id": sample_referrer_code,
        "bod_roles": bod_roles,
        "bod_staff_alias_map": bod_staff_alias_map,
        "organization_id": org_doc.name,
        "contact_id": contact_doc.name,
        "legacy_deal_id": legacy_deal.name,
        "call_log_id": call_log_doc.name,
        "pinned_lead_view": pinned_lead_view,
        "pinned_deal_view": pinned_deal_view,
        "campaigns": [camp_a1, camp_a2, camp_b1],
    }, ensure_ascii=False))
finally:
    frappe.destroy()
"""


RAW_SQL_RECONCILE_PY = r"""
import json, os, sys
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo
import frappe
from frappe.utils import get_datetime, now_datetime

req = json.loads(sys.stdin.read())
site = req["site_name"]
os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=site, sites_path=".")
frappe.connect()
try:
    ict = ZoneInfo("Asia/Ho_Chi_Minh")
    now_val = now_datetime()
    aware = get_datetime(now_val)
    if aware.tzinfo is None:
        aware = aware.replace(tzinfo=ict)
    day_start = datetime.combine(aware.date(), dtime.min)
    day_end = datetime.combine(aware.date() + timedelta(days=1), dtime.min)

    def query_expected(users: list[str] | None, is_all: bool = False) -> dict[str, object]:
        where = "wi.status in ('assigned', 'in_progress', 'on_hold')"
        params: tuple = ()
        if not is_all:
            placeholders = ", ".join(["%s"] * len(users))
            where += f" and wi.assigned_to in ({placeholders})"
            params = tuple(users)
        w = frappe.db.sql(
            f'''SELECT COUNT(*) AS active,
                       COUNT(DISTINCT wi.lead) AS contact_records,
                       SUM(CASE WHEN COALESCE(wi.attempt_count, 0) = 0 THEN 1 ELSE 0 END) AS unattempted,
                       SUM(CASE WHEN COALESCE(wi.attempt_count, 0) > 0 THEN 1 ELSE 0 END) AS attempted,
                       SUM(CASE WHEN COALESCE(wi.connected_attempt_count, 0) > 0 THEN 1 ELSE 0 END) AS connected,
                       SUM(CASE WHEN wi.status = 'on_hold' THEN 1 ELSE 0 END) AS on_hold,
                       COUNT(DISTINCT CASE WHEN COALESCE(wi.assigned_to, '') != '' THEN wi.assigned_to END) AS active_assignees,
                       COUNT(DISTINCT CASE WHEN COALESCE(wi.attempt_count, 0) = 0 AND COALESCE(wi.assigned_to, '') != '' THEN wi.assigned_to END) AS assignees_with_unattempted
                FROM `tabCSKH Work Item` wi
                WHERE {where}''',
            params,
            as_dict=True,
        )[0]
        cb = frappe.db.sql(
            f'''SELECT COUNT(*) AS open,
                       SUM(CASE WHEN t.due_date < %s THEN 1 ELSE 0 END) AS overdue,
                       SUM(CASE WHEN t.due_date >= %s AND t.due_date < %s THEN 1 ELSE 0 END) AS today,
                       COUNT(DISTINCT CASE WHEN t.due_date < %s AND COALESCE(wi.assigned_to, '') != '' THEN wi.assigned_to END) AS assignees_with_overdue
                FROM `tabCRM Task` t
                INNER JOIN `tabCSKH Work Item` wi
                  ON wi.name = t.cskh_work_item AND wi.open_callback_task = t.name
                WHERE COALESCE(t.cskh_is_followup, 0) = 1
                  AND t.status IN ('Backlog', 'Todo', 'In Progress')
                  AND {where}''',
            (now_val, day_start, day_end, now_val, *params),
            as_dict=True,
        )[0]
        if is_all:
            dnc_cnt = int(frappe.db.count("CRM Lead", {"cskh_do_not_contact": 1}))
        else:
            placeholders = ", ".join(["%s"] * len(users))
            dnc_cnt = int(
                frappe.db.sql(
                    f'''SELECT COUNT(DISTINCT wi.lead)
                        FROM `tabCSKH Work Item` wi
                        INNER JOIN `tabCRM Lead` l ON l.name = wi.lead
                        WHERE COALESCE(l.cskh_do_not_contact, 0) = 1
                          AND (
                            wi.assigned_to IN ({placeholders})
                            OR (wi.status = 'closed' AND wi.owner_at_close IN ({placeholders}))
                          )''',
                    tuple(users) + tuple(users),
                )[0][0]
                or 0
            )
        from crm_cskh.services.p3_flags import is_p3_sla_enabled
        sla_expected = None
        if is_p3_sla_enabled() and frappe.db.table_exists("CSKH SLA Obligation"):
            s_row = frappe.db.sql(
                f'''SELECT COUNT(*) AS pending,
                           SUM(CASE WHEN o.effective_due_at < %s THEN 1 ELSE 0 END) AS overdue
                    FROM `tabCSKH SLA Obligation` o
                    INNER JOIN `tabCSKH Work Item` wi
                      ON wi.name = o.work_item AND o.owner_user = wi.assigned_to
                    WHERE o.status IN ('open', 'breached_open')
                      AND COALESCE(o.is_paused, 0) = 0
                      AND COALESCE(o.informational_only, 0) = 0
                      AND {where}''',
                (now_val, *params),
                as_dict=True,
            )[0]
            sla_expected = {
                "pending": int(s_row["pending"] or 0),
                "overdue": int(s_row["overdue"] or 0),
            }
        active = int(w["active"] or 0)
        attempted = int(w["attempted"] or 0)
        connected = int(w["connected"] or 0)
        return {
            "workload": {
                "active": active,
                "contact_records": int(w["contact_records"] or 0),
                "unattempted": int(w["unattempted"] or 0),
                "attempted": attempted,
                "connected": connected,
                "attempted_unconnected": max(attempted - connected, 0),
            },
            "callbacks": {
                "open": int(cb["open"] or 0),
                "overdue": int(cb["overdue"] or 0),
                "today": int(cb["today"] or 0),
            },
            "bottlenecks": {
                "on_hold": int(w["on_hold"] or 0),
                "active_assignees": int(w["active_assignees"] or 0),
                "assignees_with_unattempted": int(w["assignees_with_unattempted"] or 0),
                "assignees_with_overdue": int(cb["assignees_with_overdue"] or 0),
            },
            "do_not_contact": dnc_cnt,
            "sla": sla_expected,
        }

    print(json.dumps({
        "staff_a": query_expected(["staff.a@mock.local"]),
        "staff_b": query_expected(["staff.b@mock.local"]),
        "leader_a": query_expected(["leader.a@mock.local", "staff.a@mock.local", "staff.b@mock.local"]),
        "all": query_expected(None, is_all=True),
    }))
finally:
    frappe.destroy()
"""


V6_SQL_RECONCILE_PY = r"""
import json, os, sys
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo
import frappe
from frappe.utils import get_datetime, now_datetime

req = json.loads(sys.stdin.read())
site = req["site_name"]
os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=site, sites_path=".")
frappe.connect()
try:
    ict = ZoneInfo("Asia/Ho_Chi_Minh")
    now_val = now_datetime()
    aware = get_datetime(now_val)
    if aware.tzinfo is None:
        aware = aware.replace(tzinfo=ict)
    else:
        aware = aware.astimezone(ict)
    today_d = aware.date()
    d_from = date.fromisoformat(req["date_from"]) if req.get("date_from") else (today_d - timedelta(days=29))
    d_to = date.fromisoformat(req["date_to"]) if req.get("date_to") else today_d
    p_start = datetime.combine(d_from, dtime.min).strftime("%Y-%m-%d %H:%M:%S")
    p_end = datetime.combine(d_to + timedelta(days=1), dtime.min).strftime("%Y-%m-%d %H:%M:%S")
    d_from_s = d_from.isoformat()
    d_to_s = d_to.isoformat()
    as_of_s = now_val.strftime("%Y-%m-%d %H:%M:%S")

    def query_v6_expected(users: list[str] | None, is_all: bool = False) -> dict[str, int]:
        u_tuple = () if is_all else tuple(users or [])
        u_ph = "" if is_all else ", ".join(["%s"] * len(u_tuple))

        # 1. Active & uncontacted cycles in v6 strictly exclude DNC (`coalesce(l.cskh_do_not_contact, 0) = 0`)
        wi_owner_sql = "" if is_all else f" AND COALESCE(wi.assigned_to, '') IN ({u_ph})"
        stock_row = frappe.db.sql(
            f'''SELECT
                    SUM(CASE WHEN COALESCE(l.cskh_do_not_contact, 0) = 0 THEN 1 ELSE 0 END) AS active_cycles_now,
                    SUM(CASE WHEN COALESCE(l.cskh_do_not_contact, 0) = 0 AND COALESCE(wi.attempt_count, 0) = 0 THEN 1 ELSE 0 END) AS uncontacted_active_cycles_now,
                    SUM(CASE WHEN COALESCE(l.cskh_do_not_contact, 0) = 1 THEN 1 ELSE 0 END) AS dnc_excluded_active_cycles,
                    SUM(CASE WHEN COALESCE(l.cskh_do_not_contact, 0) = 1 AND COALESCE(wi.attempt_count, 0) = 0 THEN 1 ELSE 0 END) AS dnc_excluded_uncontacted_cycles
                FROM `tabCSKH Work Item` wi
                LEFT JOIN `tabCRM Lead` l ON l.name = wi.lead
                WHERE wi.status IN ('queued', 'assigned', 'in_progress', 'on_hold'){wi_owner_sql}''',
            u_tuple,
            as_dict=True,
        )[0]

        # 2. Cycles opened in period
        hist_owner_expr = "COALESCE(NULLIF(wi.assigned_to, ''), NULLIF(wi.owner_at_close, ''), NULLIF(wi.closed_by, ''), '')"
        hist_owner_sql = "" if is_all else f" AND {hist_owner_expr} IN ({u_ph})"
        cycles_opened = int(
            frappe.db.sql(
                f'''SELECT COUNT(*)
                    FROM `tabCSKH Work Item` wi
                    WHERE ((wi.assigned_at IS NOT NULL AND wi.assigned_at >= %s AND wi.assigned_at < %s)
                           OR (wi.assigned_at IS NULL AND wi.creation >= %s AND wi.creation < %s)){hist_owner_sql}''',
                (p_start, p_end, p_start, p_end, *u_tuple),
            )[0][0]
            or 0
        )

        # 3. Contact attempts & distinct contacted workers in period
        att_owner_sql = "" if is_all else f" AND COALESCE(att.performed_by, '') IN ({u_ph})"
        void_sql = (
            " AND NOT EXISTS (SELECT 1 FROM `tabCSKH Attempt Correction` ac_v "
            "WHERE ac_v.attempt = att.name AND ac_v.action = 'void' AND ac_v.status = 'approved')"
            if frappe.db.table_exists("CSKH Attempt Correction")
            else ""
        )
        att_row = frappe.db.sql(
            f'''SELECT COUNT(*) AS contact_logs_in_period,
                       SUM(CASE WHEN COALESCE(att.connected_snapshot, 0) = 1 THEN 1 ELSE 0 END) AS connected_logs_in_period,
                       COUNT(DISTINCT wi.lead) AS distinct_workers_contacted_in_period
                FROM `tabCSKH Contact Attempt` att
                INNER JOIN `tabCSKH Work Item` wi ON wi.name = att.work_item
                WHERE COALESCE(att.contact_attempt_snapshot, 1) = 1
                  AND att.occurred_at >= %s AND att.occurred_at < %s{void_sql}{att_owner_sql}''',
            (p_start, p_end, *u_tuple),
            as_dict=True,
        )[0]

        # 4. Overdue follow-up tasks now (excludes DNC)
        task_owner_expr = "COALESCE(NULLIF(t.assigned_to, ''), NULLIF(wi.assigned_to, ''), '')"
        task_owner_sql = "" if is_all else f" AND {task_owner_expr} IN ({u_ph})"
        tasks_overdue_now = int(
            frappe.db.sql(
                f'''SELECT COUNT(*)
                    FROM `tabCRM Task` t
                    INNER JOIN `tabCSKH Work Item` wi ON wi.name = t.cskh_work_item
                    LEFT JOIN `tabCRM Lead` l ON l.name = wi.lead
                    WHERE COALESCE(t.cskh_is_followup, 0) = 1
                      AND t.due_date IS NOT NULL
                      AND t.status IN ('Backlog', 'Todo', 'In Progress')
                      AND COALESCE(l.cskh_do_not_contact, 0) = 0
                      AND t.due_date < %s{task_owner_sql}''',
                (as_of_s, *u_tuple),
            )[0][0]
            or 0
        )

        # 5. Interviews, joinings, placements & >=8d milestones in period
        iv_sched = 0
        if frappe.db.table_exists("CSKH Interview Appointment"):
            iv_owner_expr = "COALESCE(NULLIF(iv.owner_user, ''), NULLIF(wi.assigned_to, ''), '')"
            iv_owner_sql = "" if is_all else f" AND {iv_owner_expr} IN ({u_ph})"
            iv_sched = int(
                frappe.db.sql(
                    f'''SELECT COUNT(*)
                        FROM `tabCSKH Interview Appointment` iv
                        INNER JOIN `tabCSKH Work Item` wi ON wi.name = iv.work_item
                        WHERE COALESCE(iv.status, '') != 'canceled'
                          AND iv.scheduled_at >= %s AND iv.scheduled_at < %s{iv_owner_sql}''',
                    (p_start, p_end, *u_tuple),
                )[0][0]
                or 0
            )

        join_sched = 0
        if frappe.db.table_exists("CSKH Joining Appointment"):
            ja_owner_expr = "COALESCE(NULLIF(ja.owner_user, ''), NULLIF(wi.assigned_to, ''), '')"
            ja_owner_sql = "" if is_all else f" AND {ja_owner_expr} IN ({u_ph})"
            join_sched = int(
                frappe.db.sql(
                    f'''SELECT COUNT(*)
                        FROM `tabCSKH Joining Appointment` ja
                        INNER JOIN `tabCSKH Work Item` wi ON wi.name = ja.work_item
                        WHERE COALESCE(ja.status, '') != 'canceled'
                          AND ja.expected_start_date >= %s AND ja.expected_start_date <= %s{ja_owner_sql}''',
                    (d_from_s, d_to_s, *u_tuple),
                )[0][0]
                or 0
            )

        new_placements = 0
        resigned_before = 0
        if frappe.db.table_exists("CSKH Placement"):
            plc_owner_sql = "" if is_all else f" AND COALESCE(p.owner_at_placement, '') IN ({u_ph})"
            new_placements = int(
                frappe.db.sql(
                    f'''SELECT COUNT(*)
                        FROM `tabCSKH Placement` p
                        INNER JOIN `tabCSKH Work Item` wi ON wi.name = p.work_item
                        WHERE p.actual_start_date >= %s AND p.actual_start_date <= %s{plc_owner_sql}''',
                    (d_from_s, d_to_s, *u_tuple),
                )[0][0]
                or 0
            )
            resigned_before = int(
                frappe.db.sql(
                    f'''SELECT COUNT(*)
                        FROM `tabCSKH Placement` p
                        INNER JOIN `tabCSKH Work Item` wi ON wi.name = p.work_item
                        WHERE COALESCE(p.closure_type, '') = 'resigned_before_milestone'
                          AND p.resigned_date >= %s AND p.resigned_date <= %s{plc_owner_sql}''',
                    (d_from_s, d_to_s, *u_tuple),
                )[0][0]
                or 0
            )

        milestones_confirmed = 0
        if frappe.db.table_exists("CSKH Milestone Event") and frappe.db.table_exists("CSKH Placement"):
            ms_owner_expr = "COALESCE(NULLIF(ms.credited_owner, ''), NULLIF(p.owner_at_placement, ''), '')"
            ms_owner_sql = "" if is_all else f" AND {ms_owner_expr} IN ({u_ph})"
            milestones_confirmed = int(
                frappe.db.sql(
                    f'''SELECT COUNT(*)
                        FROM `tabCSKH Milestone Event` ms
                        INNER JOIN `tabCSKH Placement` p ON p.name = ms.placement
                        WHERE ms.status = 'effective'
                          AND ms.confirmed_at >= %s AND ms.confirmed_at < %s{ms_owner_sql}''',
                    (p_start, p_end, *u_tuple),
                )[0][0]
                or 0
            )

        return {
            "active_cycles_now": int(stock_row["active_cycles_now"] or 0),
            "uncontacted_active_cycles_now": int(stock_row["uncontacted_active_cycles_now"] or 0),
            "dnc_excluded_active_cycles": int(stock_row["dnc_excluded_active_cycles"] or 0),
            "dnc_excluded_uncontacted_cycles": int(stock_row["dnc_excluded_uncontacted_cycles"] or 0),
            "cycles_opened_in_period": cycles_opened,
            "distinct_workers_contacted_in_period": int(att_row["distinct_workers_contacted_in_period"] or 0),
            "contact_logs_in_period": int(att_row["contact_logs_in_period"] or 0),
            "connected_logs_in_period": int(att_row["connected_logs_in_period"] or 0),
            "tasks_overdue_now": tasks_overdue_now,
            "interviews_scheduled_in_period": iv_sched,
            "joining_appointments_in_period": join_sched,
            "new_placements_in_period": new_placements,
            "milestones_confirmed_in_period": milestones_confirmed,
            "resigned_before_milestone_in_period": resigned_before,
        }

    print(json.dumps({
        "date_from": d_from_s,
        "date_to": d_to_s,
        "scopes": {
            "staff_a": query_v6_expected(["staff.a@mock.local"]),
            "staff_b": query_v6_expected(["staff.b@mock.local"]),
            "staff_c": query_v6_expected(["staff.c@mock.local"]),
            "leader_a": query_v6_expected(["leader.a@mock.local", "staff.a@mock.local", "staff.b@mock.local"]),
            "all": query_v6_expected(None, is_all=True),
        },
        "per_staff": {
            "staff.a@mock.local": query_v6_expected(["staff.a@mock.local"]),
            "staff.b@mock.local": query_v6_expected(["staff.b@mock.local"]),
            "staff.c@mock.local": query_v6_expected(["staff.c@mock.local"]),
        },
    }))
finally:
    frappe.destroy()
"""


TZ_PROBE_PY = r"""
import json, os, sys
from datetime import datetime
from unittest import mock
import frappe
from frappe.utils import add_to_date, now_datetime
from crm_cskh.services import runtime_cache, worker_overview
from crm_cskh.api import workflow as wf_api

req = json.loads(sys.stdin.read())
site = req["site_name"]
wi = req["work_item"]

os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=site, sites_path=".")
frappe.connect()
try:
    frappe.set_user("staff.b@mock.local")
    att = wf_api.record_attempt(
        work_item=wi,
        channel="phone_call",
        outcome_code="no_answer",
        note="[DỮ LIỆU GIẢ LẬP] Kiểm tra biên ngày TZ",
        followup_due_at=str(add_to_date(now_datetime(), hours=2)),
        followup_title="[DỮ LIỆU GIẢ LẬP] Hẹn cuối ngày",
        idempotency_key="tz-boundary-b1",
    )
    frappe.set_user("Administrator")
    frappe.db.set_value(
        "CRM Task",
        att["callback_task"],
        "due_date",
        "2026-11-26 23:30:00",
        update_modified=False,
    )
    fixed_now = datetime(2026, 11, 26, 12, 0, 0)
    with mock.patch.object(worker_overview, "now_datetime", return_value=fixed_now):
        frappe.db.set_value(
            "User",
            "staff.b@mock.local",
            "time_zone",
            "Asia/Ho_Chi_Minh",
            update_modified=False,
        )
        runtime_cache.clear_all_local_caches()
        ict_today = worker_overview.get_overview("staff.b@mock.local")["callbacks"]["today"]

        frappe.db.set_value(
            "User",
            "staff.b@mock.local",
            "time_zone",
            "Asia/Tokyo",
            update_modified=False,
        )
        runtime_cache.clear_all_local_caches()
        tokyo_today = worker_overview.get_overview("staff.b@mock.local")["callbacks"]["today"]

    frappe.db.set_value(
        "User",
        "staff.b@mock.local",
        "time_zone",
        "Asia/Ho_Chi_Minh",
        update_modified=False,
    )
    frappe.db.set_value(
        "CRM Task", att["callback_task"], "status", "Done", update_modified=False
    )
    runtime_cache.clear_all_local_caches()
    frappe.db.commit()
    print(json.dumps({"ict_today": ict_today, "tokyo_today": tokyo_today}))
finally:
    frappe.destroy()
"""


POST_BROWSER_PY = r"""
import json, os, sys
import frappe

req = json.loads(sys.stdin.read())
site = req["site_name"]
wi = req["work_item"]
lead = req["lead_id"]

os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=site, sites_path=".")
frappe.connect()
try:
    att_cnt = frappe.db.count("CSKH Contact Attempt", {"work_item": wi})
    open_cb = frappe.db.get_value("CSKH Work Item", wi, "open_callback_task")
    job_title = frappe.db.get_value("CRM Lead", lead, "job_title")
    print(
        json.dumps(
            {
                "attempt_count": att_cnt,
                "open_callback_task": open_cb,
                "lead_job_title": job_title,
            },
            ensure_ascii=False,
        )
    )
finally:
    frappe.destroy()
"""


WATERMARK_JS = """
(label) => {
  let el = document.getElementById('cskh-synthetic-watermark');
  if (!el) {
    el = document.createElement('div');
    el.id = 'cskh-synthetic-watermark';
    el.style.cssText = [
      'position:fixed',
      'bottom:10px',
      'right:10px',
      'z-index:2147483647',
      'background:rgba(15,23,42,0.86)',
      'color:#f8fafc',
      'padding:5px 10px',
      'border-radius:6px',
      'font:600 11px/1.35 system-ui,sans-serif',
      'pointer-events:none',
      'box-shadow:0 2px 8px rgba(0,0,0,0.2)'
    ].join(';');
    document.body.appendChild(el);
  }
  el.textContent = label;
}
"""


def run_playwright_browser_e2e(
    *,
    port: int,
    site_name: str,
    actor_pw: str,
    seeded: dict[str, object],
    screenshots_dir: Path,
    query_v6_sql_fn,
) -> dict[str, object]:
    """Executes real Playwright Chromium verification against the compiled Frappe + Vue bundle."""
    from playwright.sync_api import sync_playwright

    screenshots_dir.mkdir(parents=True, exist_ok=True)
    base_url = f"http://{site_name}:{port}"
    primary_lead_id = str(seeded["primary_lead_id"])
    primary_wi_id = str(seeded["primary_work_item_id"])
    org_id = str(seeded["organization_id"])
    contact_id = str(seeded["contact_id"])
    legacy_deal_id = str(seeded["legacy_deal_id"])
    primary_phone = str(seeded["primary_phone"])
    seeded_wcode_lead_id = str(seeded["seeded_worker_code_lead_id"])
    seeded_wcode_val = str(seeded["seeded_worker_code_value"])
    seeded_wcode_wi_id = str(seeded["seeded_worker_code_wi_id"])
    null_wcode_lead_id = str(seeded["null_worker_code_lead_id"])
    null_wcode_fallback = str(seeded["null_worker_code_fallback"])
    null_wcode_wi_id = str(seeded["null_worker_code_wi_id"])
    sample_attempt_id = str(seeded["sample_attempt_id"])
    sample_overdue_task_id = str(seeded["sample_overdue_task_id"])

    captured_shots: list[dict[str, str]] = []
    uncaught_page_errors: list[str] = []
    checks: dict[str, object] = {}

    def snap(page, filename: str, watermark: str) -> str:
        page.evaluate(WATERMARK_JS, watermark)
        dest = screenshots_dir / filename
        page.screenshot(path=str(dest), full_page=False)
        captured_shots.append(
            {"file": filename, "watermark": watermark, "url": page.url}
        )
        return filename

    def login_via_browser(context, email: str) -> tuple[object, str]:
        page = context.new_page()
        page.on(
            "pageerror",
            lambda exc: uncaught_page_errors.append(f"[{email} @ {page.url}] {exc}"),
        )
        page.goto(f"{base_url}/login", wait_until="networkidle", timeout=30000)
        page.locator("#login_email").wait_for(state="visible", timeout=20000)
        page.locator("#login_email").fill(email)
        page.locator("#login_password").fill(actor_pw)
        page.locator("button.btn-login").click()
        try:
            page.wait_for_url("**/cskh**", timeout=30000)
        except Exception as exc:
            raise RuntimeError(
                f"Login for {email} landed on {page.url!r} instead of /cskh"
            ) from exc
        return page, urllib.parse.urlsplit(page.url).path

    def wait_for_v6_dashboard_ready(page) -> dict[str, object]:
        page.locator("#care-acceptance-card").wait_for(state="visible", timeout=20000)
        page.locator(
            "#care-accept-summary #mkt-top-6-cards .mkt-kpi-card"
        ).first.wait_for(state="visible", timeout=20000)
        page.wait_for_function(
            "() => document.getElementById('care-overview')?.getAttribute('aria-busy') === 'false'",
            timeout=20000,
        )
        kpi_count = page.locator(
            "#care-accept-summary #mkt-top-6-cards .mkt-kpi-card"
        ).count()
        assert kpi_count == 6, (
            f"Expected 6 v6 KPI cards in #care-accept-summary, got {kpi_count}"
        )
        # Legacy blocks must preserve their `hidden` attribute and remain hidden
        for legacy_sel in (
            "#care-metrics",
            "#care-overview .care-columns",
            "#care-bottlenecks-card",
            "#care-overview .care-bottom",
        ):
            assert page.locator(legacy_sel).is_hidden(), (
                f"Legacy block {legacy_sel} must remain hidden in v6 dashboard"
            )
        snap_state = page.evaluate(
            """() => {
              const cards = Array.from(
                document.querySelectorAll('#care-accept-summary #mkt-top-6-cards .mkt-kpi-card')
              ).map(c => ({
                label: (c.querySelector('.mkt-kpi-label')?.textContent || '').trim(),
                val: (c.querySelector('.mkt-kpi-val')?.textContent || '').trim(),
                denom: (c.querySelector('.mkt-kpi-denom')?.textContent || '').trim(),
                foot: (c.querySelector('.mkt-kpi-foot')?.innerText || '').replace(/\\s+/g, ' ').trim(),
              }));
              const staffBox = document.getElementById('care-accept-staff');
              const staffRows = Array.from(
                document.querySelectorAll('#care-accept-staff table.mkt-staff-table tbody tr[data-staff-user]')
              ).map(tr => ({
                user: tr.getAttribute('data-staff-user') || '',
                text: (tr.innerText || '').replace(/\\s+/g, ' ').trim(),
                cellButtons: Array.from(tr.querySelectorAll('td')).map(td =>
                  Array.from(td.querySelectorAll('button')).map(b => (b.textContent || '').trim())
                ),
              }));
              return {
                dateFrom: document.getElementById('mkt-date-from')?.value || '',
                dateTo: document.getElementById('mkt-date-to')?.value || '',
                cards,
                staffTableVisible: Boolean(staffBox && !staffBox.hidden && staffBox.offsetParent !== null),
                staffUsers: staffRows.map(r => r.user),
                staffRows,
                funnelStepsCount: document.querySelectorAll('#mkt-funnel-box .mkt-funnel-step').length,
                hasSourceChartSvg: Boolean(document.querySelector('#mkt-source-chart-box svg')),
                bottomFeedCardsCount: document.querySelectorAll('#mkt-bottom-operational-grid .mkt-feed-card').length,
                roleText: (document.getElementById('care-role')?.textContent || '').trim(),
                scopeText: (document.getElementById('care-scope')?.textContent || '').trim(),
              };
            }"""
        )
        assert snap_state["staffTableVisible"] is True, snap_state
        assert snap_state["funnelStepsCount"] == 5, snap_state
        assert snap_state["hasSourceChartSvg"] is True, snap_state
        assert snap_state["bottomFeedCardsCount"] == 3, snap_state
        return snap_state

    bod_staff_alias_map: dict[str, str] = {
        str(k): str(v)
        for k, v in (seeded.get("bod_staff_alias_map") or {}).items()  # type: ignore[union-attr]
    }

    def assert_v6_dom_matches_sql(
        dom_snap: dict[str, object],
        v6_sql: dict[str, object],
        scope_key: str,
        expected_staff_users: list[str],
        role_tag: str,
        *,
        anonymized_bod: bool = False,
    ) -> None:
        inv_alias_map: dict[str, str] = {}
        if anonymized_bod:
            assert bod_staff_alias_map, (
                "bod_staff_alias_map required for BOD DOM verification"
            )
            expected_codes = sorted(
                bod_staff_alias_map[u] for u in expected_staff_users
            )
            inv_alias_map = {bod_staff_alias_map[u]: u for u in expected_staff_users}
            got_codes = list(dom_snap["staffUsers"])  # type: ignore[arg-type]
            for code in got_codes:
                assert BOD_ANON_STAFF_CODE_RE.match(str(code)), (
                    f"BOD DOM staff_user must match CSKH-XXXXXXXX, got {code!r}"
                )
            assert got_codes == expected_codes, (
                role_tag,
                got_codes,
                expected_codes,
            )
            for row in dom_snap["staffRows"]:  # type: ignore[index]
                row_text = str(row.get("text") or "")
                assert "@" not in row_text, (
                    f"BOD DOM staff row leaked email address: {row_text!r}"
                )
                for bad_tok in (
                    *BOD_FORBIDDEN_STAFF_EMAILS,
                    *BOD_FORBIDDEN_STAFF_NAMES,
                ):
                    assert bad_tok not in row_text, (
                        f"BOD DOM staff row leaked {bad_tok!r}: {row_text!r}"
                    )
        else:
            assert dom_snap["staffUsers"] == expected_staff_users, (
                role_tag,
                dom_snap["staffUsers"],
                expected_staff_users,
            )
        exp = v6_sql["scopes"][scope_key]  # type: ignore[index]
        cards = dom_snap["cards"]  # type: ignore[assignment]
        assert cards[0]["val"] == str(exp["distinct_workers_contacted_in_period"]), (
            role_tag,
            cards[0],
            exp,
        )
        assert cards[0]["denom"] == f"/ {exp['cycles_opened_in_period']}", (
            role_tag,
            cards[0],
            exp,
        )
        assert f"Tồn mới: {exp['uncontacted_active_cycles_now']}" in cards[0]["foot"], (
            role_tag,
            cards[0],
            exp,
        )
        assert cards[1]["val"] == str(exp["contact_logs_in_period"]), (
            role_tag,
            cards[1],
            exp,
        )
        assert f"Đang chăm: {exp['active_cycles_now']}" in cards[1]["foot"], (
            role_tag,
            cards[1],
            exp,
        )
        assert f"Trễ hẹn: {exp['tasks_overdue_now']}" in cards[1]["foot"], (
            role_tag,
            cards[1],
            exp,
        )
        assert cards[2]["val"] == str(exp["interviews_scheduled_in_period"]), (
            role_tag,
            cards[2],
            exp,
        )
        assert cards[3]["val"] == str(exp["new_placements_in_period"]), (
            role_tag,
            cards[3],
            exp,
        )
        assert cards[4]["val"] == str(exp["milestones_confirmed_in_period"]), (
            role_tag,
            cards[4],
            exp,
        )
        assert cards[5]["val"] == str(exp["resigned_before_milestone_in_period"]), (
            role_tag,
            cards[5],
            exp,
        )

        per_staff_sql = v6_sql["per_staff"]  # type: ignore[index]
        for row in dom_snap["staffRows"]:  # type: ignore[index]
            u_dom = str(row["user"])
            u_sql = inv_alias_map[u_dom] if anonymized_bod else u_dom
            p_exp = per_staff_sql[u_sql]
            btns = row["cellButtons"]
            assert btns[1] == [
                str(p_exp["cycles_opened_in_period"]),
                f"Tồn: {p_exp['active_cycles_now']}",
            ], (role_tag, u_dom, u_sql, btns[1], p_exp)
            assert btns[2] == [str(p_exp["distinct_workers_contacted_in_period"])], (
                role_tag,
                u_dom,
                u_sql,
                btns[2],
                p_exp,
            )
            assert btns[3] == [str(p_exp["uncontacted_active_cycles_now"])], (
                role_tag,
                u_dom,
                u_sql,
                btns[3],
                p_exp,
            )
            assert btns[4] == [
                f"{p_exp['contact_logs_in_period']} lượt",
                f"Kết nối: {p_exp['connected_logs_in_period']}",
            ], (role_tag, u_dom, u_sql, btns[4], p_exp)
            expected_overdue_btn = (
                f"⚠️ {p_exp['tasks_overdue_now']} trễ"
                if p_exp["tasks_overdue_now"] > 0
                else "0"
            )
            assert btns[5][0] == expected_overdue_btn, (
                role_tag,
                u_dom,
                u_sql,
                btns[5],
                p_exp,
            )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=[f"--host-resolver-rules=MAP {site_name} 127.0.0.1"],
        )
        try:
            # =================================================================
            # 1. STAFF DESKTOP (1440x900): Login, Overview, Error/Stale, CRM Vue Bundle,
            #    Command Palette, Contact/Org Tabs, Lead Save, Call Log & Care Workspace
            # =================================================================
            staff_ctx = browser.new_context(
                viewport={"width": 1440, "height": 900}, locale="vi-VN"
            )
            staff_page, staff_login_landing = login_via_browser(
                staff_ctx, "staff.a@mock.local"
            )
            staff_v6 = wait_for_v6_dashboard_ready(staff_page)
            v6_sql_pre_browser = query_v6_sql_fn(
                str(staff_v6["dateFrom"]), str(staff_v6["dateTo"])
            )
            # F-P4-WC-DOM-02: Verify DNC exclusion (3 DNC active unattempted cycles excluded on staff.a)
            assert (
                v6_sql_pre_browser["scopes"]["staff_a"]["dnc_excluded_active_cycles"]
                == 3
            ), v6_sql_pre_browser["scopes"]["staff_a"]
            assert (
                v6_sql_pre_browser["scopes"]["staff_a"][
                    "dnc_excluded_uncontacted_cycles"
                ]
                == 3
            ), v6_sql_pre_browser["scopes"]["staff_a"]
            assert (
                v6_sql_pre_browser["scopes"]["staff_a"]["active_cycles_now"] == 57
                and v6_sql_pre_browser["scopes"]["staff_a"][
                    "uncontacted_active_cycles_now"
                ]
                == 46
            ), v6_sql_pre_browser["scopes"]["staff_a"]
            assert_v6_dom_matches_sql(
                staff_v6,
                v6_sql_pre_browser,
                "staff_a",
                ["staff.a@mock.local"],
                "staff_desktop",
            )

            overview_text = staff_page.locator("#care-overview").inner_text()
            assert "₫" not in overview_text and "$" not in overview_text, overview_text
            for sales_word in ("Forecast", "Dự báo", "Revenue", "Doanh thu", "Deal"):
                assert sales_word not in overview_text, (
                    f"Unexpected {sales_word!r} in Staff overview"
                )
            assert staff_page.locator("#care-bottlenecks-card").is_hidden()
            snap(
                staff_page,
                "01-frappe-real-desktop-staff-overview.png",
                "DỮ LIỆU GIẢ LẬP — TÍCH HỢP FRAPPE THỰC (Nhân viên Marketing · Desktop 1440x900)",
            )

            prev_summary_text = staff_page.locator("#care-accept-summary").inner_text()
            prev_staff_table_text = staff_page.locator(
                "#care-accept-staff"
            ).inner_text()
            exp_staff_active_now = v6_sql_pre_browser["scopes"]["staff_a"][
                "active_cycles_now"
            ]
            assert f"Đang chăm: {exp_staff_active_now}" in prev_summary_text, (
                prev_summary_text
            )

            def _fail_overview(route):
                route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "exc_type": "ServerError",
                            "message": "Simulated refresh outage",
                        }
                    ),
                )

            def _invalid_marketing_fallback(route):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"message": {}}),
                )

            # (A) Marketing-only API failure while `worker_overview.get_overview` still returns real HTTP 200:
            # 1) Refresh must retain previous v6 numbers + mark `data-stale="1"` + show `is-error`
            mkt_refresh_wo_statuses: list[int] = []

            def _track_wo_refresh(resp) -> None:
                if "crm_cskh.api.worker_overview.get_overview" in resp.url:
                    mkt_refresh_wo_statuses.append(resp.status)

            staff_page.on("response", _track_wo_refresh)
            staff_page.route(
                "**/api/method/crm_cskh.api.marketing_crm.get_cskh_overview*",
                _fail_overview,
            )
            staff_page.route(
                "**/api/method/crm_cskh.api.worker_marketing_ui.marketing_overview*",
                _invalid_marketing_fallback,
            )
            staff_page.locator("#care-refresh").click()
            staff_page.wait_for_function(
                "() => document.getElementById('care-data')?.getAttribute('data-stale') === '1' && document.getElementById('care-overview')?.getAttribute('aria-busy') === 'false'",
                timeout=10000,
            )
            staff_page.remove_listener("response", _track_wo_refresh)
            marketing_only_stale_verified = (
                200 in mkt_refresh_wo_statuses
                and staff_page.locator("#care-data").is_visible()
                and staff_page.locator("#care-acceptance-card").is_visible()
                and staff_page.locator(
                    "#care-accept-summary #mkt-top-6-cards .mkt-kpi-card"
                ).count()
                == 6
                and staff_page.locator("#care-accept-summary").inner_text()
                == prev_summary_text
                and staff_page.locator("#care-accept-staff").inner_text()
                == prev_staff_table_text
                and staff_page.locator("#care-data").get_attribute("data-stale") == "1"
                and "is-error"
                in (staff_page.locator("#care-status").get_attribute("class") or "")
            )
            assert marketing_only_stale_verified, mkt_refresh_wo_statuses

            # 2) Initial load on fresh tab when only Marketing APIs fail (Worker Overview returns 200):
            #    must report `is-error` and NEVER show fake `0` cards
            mkt_init_wo_statuses: list[int] = []
            mkt_err_page = staff_ctx.new_page()
            mkt_err_page.on(
                "response",
                lambda r: mkt_init_wo_statuses.append(r.status)
                if "crm_cskh.api.worker_overview.get_overview" in r.url
                else None,
            )
            mkt_err_page.route(
                "**/api/method/crm_cskh.api.marketing_crm.get_cskh_overview*",
                _fail_overview,
            )
            mkt_err_page.route(
                "**/api/method/crm_cskh.api.worker_marketing_ui.marketing_overview*",
                _fail_overview,
            )
            mkt_err_page.goto(
                f"{base_url}/cskh", wait_until="domcontentloaded", timeout=20000
            )
            mkt_err_page.wait_for_function(
                "() => (document.getElementById('care-status')?.className || '').includes('is-error') && document.getElementById('care-overview')?.getAttribute('aria-busy') === 'false'",
                timeout=10000,
            )
            marketing_only_initial_error_honest = (
                200 in mkt_init_wo_statuses
                and mkt_err_page.locator("#care-data").is_hidden()
                and mkt_err_page.locator("#care-acceptance-card").is_hidden()
                and mkt_err_page.locator("#care-accept-summary .mkt-kpi-card").count()
                == 0
                and mkt_err_page.locator("#care-metrics .care-metric").count() == 0
            )
            assert marketing_only_initial_error_honest, mkt_init_wo_statuses
            mkt_err_page.close()

            staff_page.unroute(
                "**/api/method/crm_cskh.api.marketing_crm.get_cskh_overview*"
            )
            staff_page.unroute(
                "**/api/method/crm_cskh.api.worker_marketing_ui.marketing_overview*"
            )
            staff_page.locator("#care-refresh").click()
            staff_page.wait_for_function(
                "() => !document.getElementById('care-data')?.hasAttribute('data-stale') && document.getElementById('care-overview')?.getAttribute('aria-busy') === 'false'",
                timeout=10000,
            )

            # (B) Full overview outage check on refresh & initial load
            staff_page.route(
                "**/api/method/crm_cskh.api.worker_overview.get_overview*",
                _fail_overview,
            )
            staff_page.route(
                "**/api/method/crm_cskh.api.marketing_crm.get_cskh_overview*",
                _fail_overview,
            )
            staff_page.locator("#care-refresh").click()
            staff_page.wait_for_function(
                "() => document.getElementById('care-data')?.getAttribute('data-stale') === '1'",
                timeout=10000,
            )
            stale_verified = (
                staff_page.locator("#care-data").is_visible()
                and staff_page.locator("#care-acceptance-card").is_visible()
                and staff_page.locator(
                    "#care-accept-summary #mkt-top-6-cards .mkt-kpi-card"
                ).count()
                == 6
                and staff_page.locator("#care-accept-summary").inner_text()
                == prev_summary_text
                and staff_page.locator("#care-accept-staff").inner_text()
                == prev_staff_table_text
                and staff_page.locator("#care-data").get_attribute("data-stale") == "1"
                and "is-error"
                in (staff_page.locator("#care-status").get_attribute("class") or "")
            )
            assert stale_verified

            # Initial load failure check on fresh tab: must NEVER render fake 0 metric cards
            err_page = staff_ctx.new_page()
            err_page.route(
                "**/api/method/crm_cskh.api.worker_overview.get_overview*",
                _fail_overview,
            )
            err_page.route(
                "**/api/method/crm_cskh.api.marketing_crm.get_cskh_overview*",
                _fail_overview,
            )
            err_page.goto(
                f"{base_url}/cskh", wait_until="domcontentloaded", timeout=20000
            )
            err_page.wait_for_function(
                "() => (document.getElementById('care-status')?.className || '').includes('is-error')",
                timeout=10000,
            )
            initial_error_honest = (
                err_page.locator("#care-data").is_hidden()
                and err_page.locator("#care-acceptance-card").is_hidden()
                and err_page.locator("#care-accept-summary .mkt-kpi-card").count() == 0
                and err_page.locator("#care-metrics .care-metric").count() == 0
            )
            assert initial_error_honest
            err_page.close()
            staff_page.unroute(
                "**/api/method/crm_cskh.api.worker_overview.get_overview*"
            )
            staff_page.unroute(
                "**/api/method/crm_cskh.api.marketing_crm.get_cskh_overview*"
            )
            staff_page.locator("#care-refresh").click()
            staff_page.wait_for_function(
                "() => !document.getElementById('care-data')?.hasAttribute('data-stale') && document.getElementById('care-overview')?.getAttribute('aria-busy') === 'false'",
                timeout=10000,
            )

            # Authorized Staff drilldown DOM check: preserves full PII & record workspace links
            staff_page.locator(
                "#care-accept-summary #mkt-top-6-cards .mkt-kpi-card"
            ).nth(1).click()
            staff_page.locator("#mkt-drilldown-card tbody tr").first.wait_for(
                state="visible", timeout=15000
            )
            staff_drill_html = staff_page.locator("#mkt-drilldown-card").inner_html()
            assert "Người lao động Mẫu" in staff_drill_html, staff_drill_html
            assert "0917" in staff_drill_html, staff_drill_html
            assert "/cskh/work-item?id=" in staff_drill_html, staff_drill_html

            # Old sales URLs redirect to /cskh
            redirected_sales_urls: dict[str, str] = {}
            for old_path in (
                "/crm",
                "/crm/dashboard",
                "/crm/deals",
                f"/crm/deals/{legacy_deal_id}",
                "/crm/forecast",
                "/crm/revenue",
                "/crm/data-import/doctype/CRM Deal",
            ):
                staff_page.goto(
                    f"{base_url}{old_path}",
                    wait_until="domcontentloaded",
                    timeout=20000,
                )
                staff_page.wait_for_url("**/cskh**", timeout=15000)
                redirected_sales_urls[old_path] = urllib.parse.urlsplit(
                    staff_page.url
                ).path
                assert redirected_sales_urls[old_path] == "/cskh", (
                    old_path,
                    staff_page.url,
                )

            # Real Vue Bundle on /crm/leads: sidebar, App Switcher API, pinned views, Refresh & Back/Forward
            staff_page.goto(
                f"{base_url}/crm/leads", wait_until="domcontentloaded", timeout=30000
            )
            staff_page.locator('[data-cskh-sidebar-item="1"]').first.wait_for(
                state="visible", timeout=30000
            )
            # Allow views.get_views & sidebar Vue reactivity to settle
            staff_page.wait_for_timeout(1200)

            sidebar_audit = staff_page.evaluate(
                """() => {
                  const item = document.querySelector('[data-cskh-sidebar-item="1"]');
                  const nav = item ? item.parentElement : null;
                  const firstIsCskh = !!(nav && nav.firstElementChild === item);
                  const visibleSalesLinks = Array.from(document.querySelectorAll('a[href]')).filter(a => {
                    if (a.offsetParent === null) return false;
                    const h = a.getAttribute('href') || '';
                    return /\\/crm\\/(dashboard|deals|forecast|forecasts|revenue)(\\/|\\?|$)/.test(h);
                  }).map(a => a.getAttribute('href'));
                  const bodyText = document.body.innerText || '';
                  return {
                    firstIsCskh,
                    cskhHref: item?.querySelector('a')?.getAttribute('href') || '',
                    cskhText: (item?.innerText || '').trim(),
                    visibleSalesLinks,
                    hasPinnedLeadView: bodyText.includes('[Giả lập] NLĐ Ưu tiên'),
                    hasPinnedDealView: bodyText.includes('[Giả lập] Deal Doanh thu Cũ'),
                  };
                }"""
            )
            assert sidebar_audit["firstIsCskh"] is True, sidebar_audit
            assert sidebar_audit["cskhHref"] == "/cskh", sidebar_audit
            assert sidebar_audit["visibleSalesLinks"] == [], sidebar_audit
            assert sidebar_audit["hasPinnedLeadView"] is True, sidebar_audit
            assert sidebar_audit["hasPinnedDealView"] is False, sidebar_audit

            apps_switcher = staff_page.evaluate(
                """async () => {
                  const r = await fetch('/api/method/frappe.apps.get_apps', { headers: { Accept: 'application/json' } });
                  const j = await r.json();
                  return (j.message || []).map(a => ({ name: a.name, title: a.title, route: a.route }));
                }"""
            )
            cskh_app_entry = next(
                (a for a in apps_switcher if a["name"] == "crm_cskh"), None
            )
            assert cskh_app_entry and cskh_app_entry["route"] == "/cskh", apps_switcher

            # Refresh, Sidebar click -> /cskh, Back/Forward & SPA pushState guard
            staff_page.reload(wait_until="domcontentloaded", timeout=30000)
            staff_page.locator('[data-cskh-sidebar-item="1"]').first.wait_for(
                state="visible", timeout=30000
            )
            assert urllib.parse.urlsplit(staff_page.url).path.startswith(
                "/crm/leads"
            ), staff_page.url

            staff_page.locator('a[data-cskh-nav-link="1"]').first.click()
            staff_page.wait_for_url("**/cskh**", timeout=20000)
            assert urllib.parse.urlsplit(staff_page.url).path == "/cskh", staff_page.url

            staff_page.go_back(wait_until="domcontentloaded", timeout=20000)
            staff_page.locator('[data-cskh-sidebar-item="1"]').first.wait_for(
                state="visible", timeout=30000
            )
            assert urllib.parse.urlsplit(staff_page.url).path.startswith(
                "/crm/leads"
            ), staff_page.url

            staff_page.go_forward(wait_until="domcontentloaded", timeout=20000)
            staff_page.wait_for_url("**/cskh**", timeout=20000)
            assert urllib.parse.urlsplit(staff_page.url).path == "/cskh", staff_page.url

            staff_page.go_back(wait_until="domcontentloaded", timeout=20000)
            staff_page.locator('[data-cskh-sidebar-item="1"]').first.wait_for(
                state="visible", timeout=30000
            )

            # SPA pushState to /crm/deals must redirect to /cskh
            staff_page.evaluate(
                "() => window.setTimeout(() => window.history.pushState({}, '', '/crm/deals'), 10)"
            )
            staff_page.wait_for_url("**/cskh**", timeout=15000)
            assert urllib.parse.urlsplit(staff_page.url).path == "/cskh"

            # Real Vue Lead Detail (/crm/leads/<id>): Convert to Deal absent, Command Palette Ctrl+K, Lead Save
            staff_page.goto(
                f"{base_url}/crm/leads/{primary_lead_id}",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            staff_page.locator('[data-cskh-sidebar-item="1"]').first.wait_for(
                state="visible", timeout=30000
            )
            staff_page.wait_for_timeout(1500)

            visible_convert_btns = staff_page.evaluate(
                """() => Array.from(document.querySelectorAll('button, a, [role="menuitem"]'))
                  .filter(el => el.offsetParent !== null)
                  .map(el => (el.innerText || el.getAttribute('aria-label') || '').trim())
                  .filter(t => /convert to deal|chuyển thành giao dịch crm|create deal|tạo giao dịch crm/i.test(t))"""
            )
            assert visible_convert_btns == [], visible_convert_btns
            lead_page_visible_text = staff_page.evaluate(
                "() => document.body.innerText || ''"
            )
            for forbidden_onboarding_step in (
                "Chuyển hồ sơ liên hệ thành Giao dịch CRM",
                "Thay đổi trạng thái Giao dịch CRM",
                "Tạo Giao dịch CRM đầu tiên",
                "Convert lead to deal",
                "Change deal status",
                "Create your first deal",
            ):
                assert forbidden_onboarding_step not in lead_page_visible_text, (
                    f"Onboarding Deal step still visible: {forbidden_onboarding_step}"
                )
            snap(
                staff_page,
                "02-frappe-real-desktop-crm-lead-detail.png",
                "DỮ LIỆU GIẢ LẬP — TÍCH HỢP VUE BUNDLE THỰC (Hồ sơ NLĐ /crm/leads · Không có Convert to Deal)",
            )

            # Command Palette (Ctrl+K) + ArrowDown/ArrowUp + Search Lead vs Deal
            palette_input = staff_page.locator(
                '.crm-command-palette input, [role="dialog"] [role="combobox"], [role="dialog"] input'
            ).first
            staff_page.keyboard.press("Control+k")
            try:
                palette_input.wait_for(state="visible", timeout=3500)
            except Exception:
                staff_page.keyboard.press("Meta+k")
                palette_input.wait_for(state="visible", timeout=10000)
            staff_page.wait_for_timeout(500)

            palette_initial = staff_page.evaluate(
                """() => {
                  const root = document.querySelector('.crm-command-palette') || document.querySelector('[role="dialog"]');
                  if (!root) return [];
                  return Array.from(root.querySelectorAll('[role="option"]'))
                    .filter(o => !o.hasAttribute('hidden') && o.offsetParent !== null)
                    .map(o => (o.innerText || '').replace(/\\s+/g, ' ').trim());
                }"""
            )
            for opt_txt in palette_initial:
                low = opt_txt.lower()
                assert (
                    "convert to deal" not in low and "chuyển thành giao dịch" not in low
                ), opt_txt
                assert low not in (
                    "dashboard",
                    "trang tổng quan",
                    "deals",
                    "giao dịch crm",
                    "create deal",
                ), opt_txt

            def read_palette_active_state() -> dict[str, object]:
                return staff_page.evaluate(
                    """() => {
                      const root = document.querySelector('.crm-command-palette') || document.querySelector('[role="dialog"]');
                      if (!root) return { hasRoot: false };
                      const input = root.querySelector('[role="combobox"]') || root.querySelector('input');
                      const activeId = (input && input.getAttribute('aria-activedescendant')) || '';
                      const opts = Array.from(root.querySelectorAll('[role="option"]'));
                      const activeOpt = opts.find(o =>
                        (activeId && o.id === activeId) ||
                        o.getAttribute('aria-selected') === 'true' ||
                        (o.getAttribute('data-headlessui-state') || '').split(/\\s+/).includes('active')
                      );
                      return {
                        hasRoot: true,
                        focusInside: !!(document.activeElement && root.contains(document.activeElement)),
                        activeFound: !!activeOpt,
                        activeBlocked: activeOpt ? activeOpt.getAttribute('data-cskh-sales-blocked') === '1' : false,
                        activeHidden: activeOpt ? (activeOpt.hasAttribute('hidden') || activeOpt.offsetParent === null) : false,
                        activeText: activeOpt ? (activeOpt.innerText || '').replace(/\\s+/g, ' ').trim() : '',
                      };
                    }"""
                )

            initial_active = read_palette_active_state()
            assert initial_active.get("focusInside") is True, initial_active
            if initial_active.get("activeFound"):
                assert initial_active["activeBlocked"] is False, initial_active
                assert initial_active["activeHidden"] is False, initial_active

            staff_page.keyboard.press("ArrowDown")
            staff_page.wait_for_timeout(120)
            after_down_1 = read_palette_active_state()
            staff_page.keyboard.press("ArrowDown")
            staff_page.wait_for_timeout(120)
            after_down_2 = read_palette_active_state()
            staff_page.keyboard.press("ArrowUp")
            staff_page.wait_for_timeout(120)
            after_up = read_palette_active_state()

            for st_snap in (after_down_1, after_down_2, after_up):
                assert st_snap.get("focusInside") is True, st_snap
                assert st_snap.get("activeFound") is True, st_snap
                assert st_snap.get("activeBlocked") is False, st_snap
                assert st_snap.get("activeHidden") is False, st_snap

            palette_input.fill("Đặc Biệt")
            staff_page.wait_for_function(
                """() => {
                  const root = document.querySelector('.crm-command-palette') || document.querySelector('[role="dialog"]');
                  return !!(root && (root.innerText || '').includes('Công nhân Đặc Biệt 01'));
                }""",
                timeout=15000,
            )
            staff_page.wait_for_timeout(400)
            palette_search_opts = staff_page.evaluate(
                """() => {
                  const root = document.querySelector('.crm-command-palette') || document.querySelector('[role="dialog"]');
                  if (!root) return [];
                  return Array.from(root.querySelectorAll('[role="option"]'))
                    .filter(o => !o.hasAttribute('hidden') && o.offsetParent !== null)
                    .map(o => (o.innerText || '').replace(/\\s+/g, ' ').trim());
                }"""
            )
            assert any("Công nhân Đặc Biệt 01" in t for t in palette_search_opts), (
                palette_search_opts
            )
            assert not any(
                legacy_deal_id in t
                or t.endswith("Deal")
                or t.endswith("CRM Deal")
                or t.endswith("Giao dịch CRM")
                for t in palette_search_opts
            ), palette_search_opts
            snap(
                staff_page,
                "03-frappe-real-desktop-command-palette.png",
                "DỮ LIỆU GIẢ LẬP — COMMAND PALETTE VUE THỰC (Đã lọc Deal & Convert to deal)",
            )
            staff_page.keyboard.press("Escape")
            staff_page.wait_for_timeout(300)

            # Verify valid Lead field Save from browser context (and UI Save button not blocked)
            lead_save_res = staff_page.evaluate(
                """async (leadName) => {
                  let csrf = window.csrf_token || (window.frappe && window.frappe.csrf_token) || '';
                  if (!csrf) {
                    const htmlRes = await fetch('/cskh', { headers: { Accept: 'text/html' } });
                    const htmlTxt = await htmlRes.text();
                    const m = htmlTxt.match(/(?:X-Frappe-CSRF-Token|csrf_token)["']?\\s*[:=]\\s*["']([0-9a-fA-F\\-]{16,})["']/);
                    if (m) csrf = m[1];
                  }
                  const r = await fetch('/api/method/frappe.client.set_value', {
                    method: 'POST',
                    headers: {
                      'Content-Type': 'application/json',
                      'Accept': 'application/json',
                      'X-Frappe-CSRF-Token': csrf,
                    },
                    body: JSON.stringify({
                      doctype: 'CRM Lead',
                      name: leadName,
                      fieldname: { job_title: '[DỮ LIỆU GIẢ LẬP] Công nhân lắp ráp ca ngày' },
                    }),
                  });
                  const j = await r.json();
                  return { status: r.status, job_title: j?.message?.job_title || '' };
                }""",
                primary_lead_id,
            )
            assert (
                lead_save_res["status"] == 200
                and "Công nhân lắp ráp ca ngày" in lead_save_res["job_title"]
            ), lead_save_res

            # Verify Contact (/crm/contacts/<id>) & Organization (/crm/organizations/<id>) Deals tabs
            staff_page.goto(
                f"{base_url}/crm/contacts/{urllib.parse.quote(contact_id)}",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            staff_page.locator('[data-cskh-sidebar-item="1"]').first.wait_for(
                state="visible", timeout=30000
            )
            staff_page.wait_for_timeout(1800)
            contact_tabs_audit = staff_page.evaluate(
                """() => {
                  const visibleDealTabs = Array.from(document.querySelectorAll('[role="tab"]'))
                    .filter(t => !t.hasAttribute('hidden') && t.offsetParent !== null)
                    .map(t => (t.innerText || '').trim())
                    .filter(txt => /^(Deals|Giao dịch CRM)(\\s+\\d+)?$/i.test(txt));
                  const visibleOtherTabs = Array.from(document.querySelectorAll('[role="tab"]'))
                    .filter(t => !t.hasAttribute('hidden') && t.offsetParent !== null)
                    .map(t => (t.innerText || '').trim());
                  const carePanel = document.querySelector('[data-cskh-contact-care-panel="1"]');
                  return {
                    visibleDealTabs,
                    visibleOtherTabs,
                    carePanelVisible: !!(carePanel && carePanel.offsetParent !== null),
                  };
                }"""
            )
            assert contact_tabs_audit["visibleDealTabs"] == [], contact_tabs_audit
            assert (
                contact_tabs_audit["carePanelVisible"] is True
                or len(contact_tabs_audit["visibleOtherTabs"]) > 0
            ), contact_tabs_audit

            staff_page.goto(
                f"{base_url}/crm/organizations/{urllib.parse.quote(org_id)}",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            staff_page.locator('[data-cskh-sidebar-item="1"]').first.wait_for(
                state="visible", timeout=30000
            )
            staff_page.wait_for_timeout(1500)
            org_tabs_audit = staff_page.evaluate(
                """() => {
                  const visibleDealTabs = Array.from(document.querySelectorAll('[role="tab"]'))
                    .filter(t => !t.hasAttribute('hidden') && t.offsetParent !== null)
                    .map(t => (t.innerText || '').trim())
                    .filter(txt => /^(Deals|Giao dịch CRM)(\\s+\\d+)?$/i.test(txt));
                  const visibleTabs = Array.from(document.querySelectorAll('[role="tab"]'))
                    .filter(t => !t.hasAttribute('hidden') && t.offsetParent !== null)
                    .map(t => ({ text: (t.innerText || '').trim(), selected: t.getAttribute('aria-selected') }));
                  return { visibleDealTabs, visibleTabs };
                }"""
            )
            assert org_tabs_audit["visibleDealTabs"] == [], org_tabs_audit

            # Verify Call Logs helper route (/crm/call-logs) works cleanly
            staff_page.goto(
                f"{base_url}/crm/call-logs",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            staff_page.locator('[data-cskh-sidebar-item="1"]').first.wait_for(
                state="visible", timeout=30000
            )
            assert urllib.parse.urlsplit(staff_page.url).path.startswith(
                "/crm/call-logs"
            ), staff_page.url

            # Verify Care Workspace (/cskh/work-item): record contact outcome + schedule follow-up callback
            staff_page.goto(
                f"{base_url}/cskh/work-item?id={urllib.parse.quote(primary_wi_id)}",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            staff_page.locator("#wi-btn-record").wait_for(
                state="visible", timeout=20000
            )
            staff_page.locator("#wi-btn-record").click()
            staff_page.locator("#cskh-att-outcome").wait_for(
                state="visible", timeout=10000
            )
            staff_page.locator("#cskh-att-outcome").select_option("no_answer")
            staff_page.locator("#cskh-att-note").fill(
                "[DỮ LIỆU GIẢ LẬP] Đã gọi điện cho người lao động — hẹn gọi lại xác nhận hồ sơ"
            )
            if not staff_page.locator("#cskh-att-has-followup").is_checked():
                staff_page.locator("#cskh-att-has-followup").check()
            staff_page.locator("#cskh-att-followup-title").fill(
                "[DỮ LIỆU GIẢ LẬP] Hẹn gọi lại người lao động ca chiều"
            )
            staff_page.locator("#cskh-att-submit").click()
            staff_page.wait_for_function(
                "() => (document.getElementById('wi-timeline-list')?.innerText || '').includes('Đã gọi điện cho người lao động')",
                timeout=20000,
            )
            snap(
                staff_page,
                "04-frappe-real-desktop-work-item-care-flow.png",
                "DỮ LIỆU GIẢ LẬP — HỒ SƠ CHĂM SÓC THỰC (Ghi kết quả liên hệ & đặt lịch hẹn lại)",
            )
            staff_ctx.close()

            # Re-query independent v6 MariaDB SQL snapshot AFTER browser attempt on `primary_wi_id`
            v6_sql_post_attempt = query_v6_sql_fn(
                str(staff_v6["dateFrom"]), str(staff_v6["dateTo"])
            )
            assert (
                v6_sql_post_attempt["scopes"]["staff_a"][
                    "uncontacted_active_cycles_now"
                ]
                == v6_sql_pre_browser["scopes"]["staff_a"][
                    "uncontacted_active_cycles_now"
                ]
                - 1
            ), (
                v6_sql_pre_browser["scopes"]["staff_a"],
                v6_sql_post_attempt["scopes"]["staff_a"],
            )
            assert (
                v6_sql_post_attempt["scopes"]["staff_a"]["contact_logs_in_period"]
                == v6_sql_pre_browser["scopes"]["staff_a"]["contact_logs_in_period"] + 1
            ), (
                v6_sql_pre_browser["scopes"]["staff_a"],
                v6_sql_post_attempt["scopes"]["staff_a"],
            )

            # =================================================================
            # 2. STAFF MOBILE (390x844): Overview + Mobile Lead Detail (no Convert) + Mobile Sidebar
            # =================================================================
            mob_ctx = browser.new_context(
                viewport={"width": 390, "height": 844},
                is_mobile=True,
                has_touch=True,
                locale="vi-VN",
            )
            mob_page, mob_landing = login_via_browser(mob_ctx, "staff.a@mock.local")
            mob_v6 = wait_for_v6_dashboard_ready(mob_page)
            assert_v6_dom_matches_sql(
                mob_v6,
                v6_sql_post_attempt,
                "staff_a",
                ["staff.a@mock.local"],
                "staff_mobile_post_attempt",
            )
            mob_overflow = mob_page.evaluate(
                "() => document.documentElement.scrollWidth <= window.innerWidth + 2"
            )
            assert mob_overflow is True
            snap(
                mob_page,
                "05-frappe-real-mobile-staff-overview.png",
                "DỮ LIỆU GIẢ LẬP — MOBILE 390x844 (Tổng quan Chăm sóc NLĐ)",
            )

            mob_page.goto(
                f"{base_url}/crm/leads/{primary_lead_id}",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            mob_page.wait_for_timeout(2000)
            mob_convert_buttons = mob_page.evaluate(
                """() => Array.from(document.querySelectorAll('button, a'))
                  .filter(el => el.offsetParent !== null)
                  .map(el => (el.innerText || el.getAttribute('aria-label') || '').trim())
                  .filter(t => /^(Convert|Chuyển đổi|Convert to Deal|Chuyển thành Giao dịch CRM)$/i.test(t))"""
            )
            assert mob_convert_buttons == [], mob_convert_buttons
            snap(
                mob_page,
                "06-frappe-real-mobile-crm-lead-detail.png",
                "DỮ LIỆU GIẢ LẬP — MOBILE 390x844 (/crm/leads · Đã gỡ nút Convert)",
            )
            mob_ctx.close()

            # =================================================================
            # 3. LEADER DESKTOP (1440x900): Team Scope Overview & Bottlenecks
            # =================================================================
            leader_ctx = browser.new_context(
                viewport={"width": 1440, "height": 900}, locale="vi-VN"
            )
            leader_page, leader_landing = login_via_browser(
                leader_ctx, "leader.a@mock.local"
            )
            leader_v6 = wait_for_v6_dashboard_ready(leader_page)
            assert leader_page.locator("#care-bottlenecks-card").is_hidden()
            assert "staff.c@mock.local" not in leader_v6["staffUsers"], leader_v6
            assert_v6_dom_matches_sql(
                leader_v6,
                v6_sql_post_attempt,
                "leader_a",
                ["staff.a@mock.local", "staff.b@mock.local"],
                "leader_desktop",
            )
            snap(
                leader_page,
                "07-frappe-real-desktop-leader-overview.png",
                "DỮ LIỆU GIẢ LẬP — TRƯỞNG NHÓM MARKETING (Phạm vi Đội A & Điểm nghẽn)",
            )
            leader_ctx.close()

            # =================================================================
            # 4. CRM ADMIN + SYSADMIN DESKTOP (1440x900): Settings, Onboarding & Data Import
            # =================================================================
            admin_ctx = browser.new_context(
                viewport={"width": 1440, "height": 900}, locale="vi-VN"
            )
            admin_page, admin_landing = login_via_browser(
                admin_ctx, "crm.admin@mock.local"
            )
            admin_v6 = wait_for_v6_dashboard_ready(admin_page)
            assert_v6_dom_matches_sql(
                admin_v6,
                v6_sql_post_attempt,
                "all",
                ["staff.a@mock.local", "staff.b@mock.local", "staff.c@mock.local"],
                "crm_admin_desktop",
            )
            # Pure CSKH CRM Admin (without Sales User / System Manager) gets 403 from Frappe CRM
            # on /crm/* and cskh_sidebar preserves non-200 error pages without false redirect.
            adm_deal_resp = admin_page.goto(
                f"{base_url}/crm/data-import/doctype/CRM Deal",
                wait_until="domcontentloaded",
                timeout=20000,
            )
            adm_deal_status = adm_deal_resp.status if adm_deal_resp else 0
            adm_deal_path = urllib.parse.urlsplit(admin_page.url).path
            assert (
                adm_deal_status == 403
                and adm_deal_path != "/cskh"
                and admin_page.locator("#app").count() == 0
            ), (adm_deal_status, admin_page.url)
            admin_ctx.close()

            sys_ctx = browser.new_context(
                viewport={"width": 1440, "height": 900}, locale="vi-VN"
            )
            sys_page, _ = login_via_browser(sys_ctx, "crm.sysadmin@mock.local")
            # /crm/data-import/doctype/CRM Deal (and percent-encoded /crm/%64eals, /crm/%64ashboard) redirect to /cskh while CRM Lead import stays 200
            for sales_variant in (
                "/crm/data-import/doctype/CRM Deal",
                "/crm/data-import/doctype/CRM%20Deal",
                "/crm/%64eals",
                "/crm/%64ashboard",
            ):
                sys_page.goto(
                    f"{base_url}{sales_variant}",
                    wait_until="domcontentloaded",
                    timeout=20000,
                )
                sys_page.wait_for_url("**/cskh**", timeout=15000)
                assert urllib.parse.urlsplit(sys_page.url).path == "/cskh", (
                    sales_variant,
                    sys_page.url,
                )

            lead_imp_resp = sys_page.goto(
                f"{base_url}/crm/data-import/doctype/CRM Lead",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            sys_page.wait_for_timeout(1200)
            assert lead_imp_resp is not None and lead_imp_resp.status == 200, (
                lead_imp_resp.status if lead_imp_resp else None,
                sys_page.url,
            )
            assert urllib.parse.urlsplit(sys_page.url).path.startswith(
                "/crm/data-import"
            ), sys_page.url
            assert sys_page.locator("#app").count() == 1, sys_page.url

            # SPA pushState with repeated slashes (/crm//deals) must also redirect to /cskh
            sys_page.evaluate(
                "() => window.setTimeout(() => window.history.pushState({}, '', '/crm//deals'), 10)"
            )
            sys_page.wait_for_url("**/cskh**", timeout=15000)
            assert urllib.parse.urlsplit(sys_page.url).path == "/cskh", sys_page.url

            # Open Settings modal in /crm/leads via Command Palette -> Settings -> General (non-vacuous!)
            sys_page.goto(
                f"{base_url}/crm/leads", wait_until="domcontentloaded", timeout=30000
            )
            sys_page.locator('[data-cskh-sidebar-item="1"]').first.wait_for(
                state="visible", timeout=30000
            )
            sys_page.wait_for_timeout(1000)
            sys_palette_input = sys_page.locator(
                '.crm-command-palette input, [role="dialog"] [role="combobox"], [role="dialog"] input'
            ).first
            sys_page.keyboard.press("Control+k")
            try:
                sys_palette_input.wait_for(state="visible", timeout=3500)
            except Exception:
                sys_page.keyboard.press("Meta+k")
                sys_palette_input.wait_for(state="visible", timeout=10000)
            sys_page.wait_for_timeout(300)
            sys_palette_input.fill("Settings")
            sys_page.wait_for_timeout(300)
            sys_page.keyboard.press("Enter")
            sys_page.wait_for_timeout(400)
            palette_settings_children = sys_page.evaluate(
                """() => {
                  const root = document.querySelector('.crm-command-palette');
                  if (!root) return [];
                  return Array.from(root.querySelectorAll('[role="option"]'))
                    .filter(o => !o.hasAttribute('hidden') && o.offsetParent !== null)
                    .map(o => (o.innerText || '').replace(/\\s+/g, ' ').trim());
                }"""
            )
            for child_txt in palette_settings_children:
                assert child_txt.lower() not in (
                    "dashboard",
                    "trang tổng quan",
                    "bảng điều khiển",
                ), palette_settings_children
            sys_palette_input.fill("General")
            sys_page.wait_for_timeout(300)
            sys_page.keyboard.press("Enter")
            sys_page.locator("[data-page]").first.wait_for(
                state="visible", timeout=15000
            )
            sys_page.wait_for_timeout(500)
            settings_audit = sys_page.evaluate(
                """() => {
                  const allPages = Array.from(document.querySelectorAll('[data-page]'));
                  const dashItems = allPages.filter(el => {
                    const p = (el.getAttribute('data-page') || '').trim();
                    return p === 'Dashboard' || p === 'Trang tổng quan' || p === 'Bảng điều khiển';
                  });
                  return {
                    totalPages: allPages.length,
                    dashCount: dashItems.length,
                    allDashHidden: dashItems.length >= 1 && dashItems.every(el => el.hasAttribute('hidden') || el.offsetParent === null),
                  };
                }"""
            )
            assert settings_audit["totalPages"] >= 2, settings_audit
            assert settings_audit["dashCount"] >= 1, settings_audit
            assert settings_audit["allDashHidden"] is True, settings_audit
            settings_dashboard_hidden = settings_audit["allDashHidden"]
            sys_ctx.close()

            # =================================================================
            # 5. BOD DESKTOP (1440x900): Zero-PII Banner, Zero PII/IDs in DOM & Drilldown, Sales Redirects
            # =================================================================
            bod_ctx = browser.new_context(
                viewport={"width": 1440, "height": 900}, locale="vi-VN"
            )
            bod_page, bod_landing = login_via_browser(bod_ctx, "bod.viewer@mock.local")
            bod_v6 = wait_for_v6_dashboard_ready(bod_page)
            assert bod_page.locator("#care-bod-banner").is_visible()
            assert_v6_dom_matches_sql(
                bod_v6,
                v6_sql_post_attempt,
                "all",
                ["staff.a@mock.local", "staff.b@mock.local", "staff.c@mock.local"],
                "bod_desktop",
                anonymized_bod=True,
            )
            bod_overview_text_init = bod_page.locator("#care-overview").inner_text()
            assert "@" not in bod_overview_text_init, (
                f"BOD #care-overview leaked email address: {bod_overview_text_init!r}"
            )
            for exp_anon_code in bod_staff_alias_map.values():
                assert exp_anon_code in bod_overview_text_init, (
                    exp_anon_code,
                    bod_overview_text_init,
                )

            # Open drilldown on Card 1 (`contact_logs_in_period`, containing BOTH stored-worker_code
            # and null-worker_code Leads) to verify BOD DOM renders anonymous `#1, #2, ...` and 0 IDs/PII
            bod_page.locator("#care-accept-summary #mkt-top-6-cards .mkt-kpi-card").nth(
                1
            ).click()
            bod_page.locator("#mkt-drilldown-card tbody tr").first.wait_for(
                state="visible", timeout=15000
            )
            bod_drill_first_cols = bod_page.evaluate(
                """() => Array.from(document.querySelectorAll('#mkt-drilldown-card tbody tr'))
                  .map(tr => (tr.querySelector('td')?.textContent || '').trim())"""
            )
            assert len(bod_drill_first_cols) >= 2, bod_drill_first_cols
            for idx_pos, first_cell in enumerate(bod_drill_first_cols, start=1):
                assert first_cell == f"#{idx_pos}", (
                    idx_pos,
                    first_cell,
                    bod_drill_first_cols,
                )

            bod_forbidden_dom_tokens = (
                primary_phone,
                "09170010",
                "+849170010",
                primary_lead_id,
                seeded_wcode_lead_id,
                seeded_wcode_val,
                null_wcode_lead_id,
                null_wcode_fallback,
                "CRM-LEAD-",
                "WKR-",
                primary_wi_id,
                seeded_wcode_wi_id,
                null_wcode_wi_id,
                sample_attempt_id,
                "Công nhân Đặc Biệt",
                "Người lao động Mẫu",
                "/cskh/work-item",
                *BOD_FORBIDDEN_STAFF_EMAILS,
                *BOD_FORBIDDEN_STAFF_NAMES,
            )
            bod_dom_audit_logs = bod_page.evaluate(BOD_DOM_AUDIT_JS)
            assert_bod_dom_zero_task_and_record_leaks(
                dom_text=bod_page.locator("body").inner_text(),
                overview_html=bod_page.locator("#care-overview").inner_html(),
                hrefs=bod_dom_audit_logs["hrefs"],
                nav_and_data_attrs=bod_dom_audit_logs["navAndDataAttrs"],
                sample_task_id=sample_overdue_task_id,
                forbidden_tokens=bod_forbidden_dom_tokens,
            )

            # Switch BOD drilldown directly to `tasks_overdue_now` (`Trễ hẹn gọi lại`) and verify
            # anonymous `#1, #2, ...` rows plus zero task_id attributes/links in live DOM (F-P4-WC-TASKID-01)
            bod_page.locator(
                "#mkt-drilldown-card .mkt-drill-pill", has_text="Trễ hẹn gọi lại"
            ).click()
            bod_page.locator(
                "#mkt-drilldown-card .mkt-drill-pill.is-active",
                has_text="Trễ hẹn gọi lại",
            ).wait_for(state="visible", timeout=15000)
            bod_page.locator("#mkt-drilldown-card tbody tr").first.wait_for(
                state="visible", timeout=15000
            )
            bod_overdue_first_cols = bod_page.evaluate(
                """() => Array.from(document.querySelectorAll('#mkt-drilldown-card tbody tr'))
                  .map(tr => (tr.querySelector('td')?.textContent || '').trim())"""
            )
            assert len(bod_overdue_first_cols) >= 2, bod_overdue_first_cols
            for idx_pos, first_cell in enumerate(bod_overdue_first_cols, start=1):
                assert first_cell == f"#{idx_pos}", (
                    idx_pos,
                    first_cell,
                    bod_overdue_first_cols,
                )
            bod_dom_audit_overdue = bod_page.evaluate(BOD_DOM_AUDIT_JS)
            assert_bod_dom_zero_task_and_record_leaks(
                dom_text=bod_page.locator("body").inner_text(),
                overview_html=bod_page.locator("#care-overview").inner_html(),
                hrefs=bod_dom_audit_overdue["hrefs"],
                nav_and_data_attrs=bod_dom_audit_overdue["navAndDataAttrs"],
                sample_task_id=sample_overdue_task_id,
                forbidden_tokens=bod_forbidden_dom_tokens,
            )
            snap(
                bod_page,
                "08-frappe-real-desktop-bod-overview.png",
                "DỮ LIỆU GIẢ LẬP — BAN GIÁM ĐỐC (Tổng hợp Toàn hệ thống · 0 PII)",
            )
            bod_deal_resp = bod_page.goto(
                f"{base_url}/crm/deals", wait_until="domcontentloaded", timeout=20000
            )
            bod_deal_status = bod_deal_resp.status if bod_deal_resp else 0
            bod_deal_path = urllib.parse.urlsplit(bod_page.url).path
            assert (
                bod_deal_status == 403
                and bod_deal_path != "/cskh"
                and bod_page.locator("#app").count() == 0
            ), (bod_deal_status, bod_page.url)
            bod_ctx.close()
        finally:
            browser.close()

    assert uncaught_page_errors == [], (
        f"Uncaught Vue/browser page errors: {uncaught_page_errors}"
    )

    checks.update(
        {
            "login_landings": {
                "staff": staff_login_landing,
                "mobile_staff": mob_landing,
                "leader": leader_landing,
                "crm_admin": admin_landing,
                "bod": bod_landing,
            },
            "v6_dashboard_snapshots": {
                "staff_desktop": staff_v6,
                "staff_mobile": mob_v6,
                "leader_desktop": leader_v6,
                "admin_desktop": admin_v6,
                "bod_desktop": bod_v6,
            },
            "v6_sql_reconciliation_browser": {
                "pre_browser_attempt": v6_sql_pre_browser,
                "post_browser_attempt": v6_sql_post_attempt,
            },
            "redirected_sales_urls": redirected_sales_urls,
            "sidebar_audit": sidebar_audit,
            "apps_switcher": apps_switcher,
            "palette_search_options": palette_search_opts,
            "contact_tabs_audit": contact_tabs_audit,
            "organization_tabs_audit": org_tabs_audit,
            "lead_save_result": lead_save_res,
            "marketing_only_stale_snapshot_verified": marketing_only_stale_verified,
            "marketing_only_initial_error_verified": marketing_only_initial_error_honest,
            "stale_snapshot_verified": stale_verified,
            "initial_error_zero_fake_metrics_verified": initial_error_honest,
            "bod_drilldown_anonymous_indices": bod_drill_first_cols,
            "settings_dashboard_hidden": settings_dashboard_hidden,
            "uncaught_page_errors": uncaught_page_errors,
            "screenshots": captured_shots,
        }
    )
    return {"status": "PASS", **checks}


def run_phase_b_and_c_reconcile_and_browser(
    *,
    app_image: str,
    lock: dict[str, object],
    out_dir: Path,
    port: int,
) -> dict[str, object]:
    """Boots clean Frappe stack #2, reconciles DB vs `get_overview`, and runs Playwright E2E."""
    project = f"cskh-wc-e2e-{secrets.token_hex(4)}"
    site_name = "worker-care-e2e.localhost"
    db_pw = secrets.token_hex(24)
    adm_pw = f"WcE2eAdm#{secrets.token_hex(12)}"
    actor_pw = f"WcActor#{secrets.token_hex(12)}"

    with tempfile.TemporaryDirectory(prefix="cskh-wc-e2e-") as td:
        sec_file = Path(td) / "db_pw.txt"
        sec_file.write_text(db_pw + "\n", encoding="utf-8")
        compose_env = {
            "COMPOSE_PROJECT_NAME": project,
            "APP_IMAGE": app_image,
            "PULL_POLICY": "never",
            "SITE_NAME": site_name,
            "VERIFY_HTTP_PORT": str(port),
            "DB_PASSWORD_SECRETS_FILE": str(sec_file),
            "MARIADB_IMAGE": str(lock["infra_images"]["mariadb"]),  # type: ignore[index]
            "REDIS_IMAGE": str(lock["infra_images"]["redis"]),  # type: ignore[index]
        }
        compose_base = ["docker", "compose", "-f", str(COMPOSE_FILE), "-p", project]
        try:
            run_cmd(
                [*compose_base, "up", "-d", "--no-build"], env=compose_env, timeout=300
            )
            run_cmd(
                [
                    *compose_base,
                    "exec",
                    "-T",
                    "-e",
                    f"DB_PW={db_pw}",
                    "-e",
                    f"ADM_PW={adm_pw}",
                    "-e",
                    f"SITE={site_name}",
                    "backend",
                    "bash",
                    "-lc",
                    (
                        "set -euo pipefail; cd /home/frappe/frappe-bench; "
                        "bench new-site --no-mariadb-socket --mariadb-user-host-login-scope=% "
                        '--db-root-password "$DB_PW" --admin-password "$ADM_PW" '
                        '--install-app crm --install-app crm_cskh "$SITE"; '
                        'bench --site "$SITE" migrate; '
                        'bench --site "$SITE" migrate'
                    ),
                ],
                env=compose_env,
                timeout=900,
            )

            seed_res = run_cmd(
                [
                    *compose_base,
                    "exec",
                    "-T",
                    "backend",
                    "/home/frappe/frappe-bench/env/bin/python",
                    "-c",
                    SEED_SYNTHETIC_E2E_PY,
                ],
                env=compose_env,
                input_text=json.dumps({"site_name": site_name, "actor_pw": actor_pw}),
                timeout=600,
            )
            seeded = json.loads(seed_res.stdout.strip().splitlines()[-1])

            run_cmd(
                [
                    *compose_base,
                    "restart",
                    "backend",
                    "websocket",
                    "queue-short",
                    "scheduler",
                ],
                env=compose_env,
                timeout=120,
            )
            wait_for_ping(port, site_name, timeout_sec=90)

            # Query raw MariaDB expected metrics (Phase B `worker_overview.get_overview` raw counts)
            sql_res = run_cmd(
                [
                    *compose_base,
                    "exec",
                    "-T",
                    "backend",
                    "/home/frappe/frappe-bench/env/bin/python",
                    "-c",
                    RAW_SQL_RECONCILE_PY,
                ],
                env=compose_env,
                input_text=json.dumps({"site_name": site_name}),
            )
            sql_expected = json.loads(sql_res.stdout.strip().splitlines()[-1])

            def query_v6_sql_snapshot(
                date_from: str | None = None, date_to: str | None = None
            ) -> dict[str, object]:
                v6_in: dict[str, object] = {"site_name": site_name}
                if date_from:
                    v6_in["date_from"] = date_from
                if date_to:
                    v6_in["date_to"] = date_to
                v6_res = run_cmd(
                    [
                        *compose_base,
                        "exec",
                        "-T",
                        "backend",
                        "/home/frappe/frappe-bench/env/bin/python",
                        "-c",
                        V6_SQL_RECONCILE_PY,
                    ],
                    env=compose_env,
                    input_text=json.dumps(v6_in),
                )
                return json.loads(v6_res.stdout.strip().splitlines()[-1])

            v6_sql_before_reassign = query_v6_sql_snapshot()
            v6_d_from = str(v6_sql_before_reassign["date_from"])
            v6_d_to = str(v6_sql_before_reassign["date_to"])

            bod_staff_alias_map_http: dict[str, str] = {
                str(k): str(v)
                for k, v in (seeded.get("bod_staff_alias_map") or {}).items()  # type: ignore[union-attr]
            }

            def assert_v6_api_matches_sql(
                v6_api_msg: dict[str, object],
                v6_sql_doc: dict[str, object],
                scope_key: str,
                expected_staff_users: list[str],
                label: str,
                *,
                anonymized_bod: bool = False,
            ) -> None:
                exp_s = v6_sql_doc["scopes"][scope_key]  # type: ignore[index]
                cards = v6_api_msg["summary_cards"]  # type: ignore[index]
                for metric_k in (
                    "active_cycles_now",
                    "uncontacted_active_cycles_now",
                    "cycles_opened_in_period",
                    "distinct_workers_contacted_in_period",
                    "contact_logs_in_period",
                    "connected_logs_in_period",
                    "tasks_overdue_now",
                    "interviews_scheduled_in_period",
                    "joining_appointments_in_period",
                    "new_placements_in_period",
                    "milestones_confirmed_in_period",
                    "resigned_before_milestone_in_period",
                ):
                    got_v = int(cards[metric_k]["value"])
                    exp_v = int(exp_s[metric_k])
                    assert got_v == exp_v, (
                        f"v6 API mismatch [{label}] {metric_k}: api={got_v} != sql={exp_v}"
                    )
                per_cskh_rows = list(v6_api_msg.get("per_cskh_rows") or [])  # type: ignore[arg-type]
                rows_by_u = {str(r["staff_user"]): r for r in per_cskh_rows}
                per_staff_sql = v6_sql_doc["per_staff"]  # type: ignore[index]
                if anonymized_bod:
                    assert bod_staff_alias_map_http, (
                        "bod_staff_alias_map required for BOD API verification"
                    )
                    expected_codes = sorted(
                        bod_staff_alias_map_http[u] for u in expected_staff_users
                    )
                    inv_map = {
                        bod_staff_alias_map_http[u]: u for u in expected_staff_users
                    }
                    got_codes = [str(r["staff_user"]) for r in per_cskh_rows]
                    for code in got_codes:
                        assert BOD_ANON_STAFF_CODE_RE.match(code), (
                            f"BOD API staff_user must match CSKH-XXXXXXXX [{label}], got {code!r}"
                        )
                    assert got_codes == expected_codes, (
                        label,
                        got_codes,
                        expected_codes,
                    )
                    for r_got in per_cskh_rows:
                        code = str(r_got["staff_user"])
                        assert r_got.get("is_anonymized") is True, (label, r_got)
                        assert (
                            str(r_got.get("staff_name") or "") == f"Nhân sự {code}"
                        ), (
                            label,
                            r_got,
                        )
                    filter_staff = list(
                        (v6_api_msg.get("filter_options") or {}).get("staff") or []  # type: ignore[union-attr]
                    )
                    for fs in filter_staff:
                        f_code = str(fs.get("user") or "")
                        assert BOD_ANON_STAFF_CODE_RE.match(f_code), (label, fs)
                        assert fs.get("is_anonymized") is True, (label, fs)
                    filter_teams = list(
                        (v6_api_msg.get("filter_options") or {}).get("teams") or []  # type: ignore[union-attr]
                    )
                    assert len(filter_teams) >= 2, (label, filter_teams)
                    for ft in filter_teams:
                        ft_val = str(ft.get("team") or "").strip()
                        ft_lbl = str(ft.get("label") or "").strip()
                        assert ft_val and ft_lbl, (label, ft)
                        assert "@" not in ft_val and "@" not in ft_lbl, (label, ft)
                        for bad_tok in (
                            *BOD_FORBIDDEN_STAFF_EMAILS,
                            *BOD_FORBIDDEN_STAFF_NAMES,
                        ):
                            assert bad_tok not in ft_val and bad_tok not in ft_lbl, (
                                f"BOD filter_options.teams leaked {bad_tok!r} [{label}]: {ft!r}"
                            )
                    bod_api_dump = json.dumps(v6_api_msg, ensure_ascii=False)
                    assert "@" not in bod_api_dump, (
                        f"BOD get_cskh_overview leaked '@' [{label}]"
                    )
                    for bad_tok in (
                        *BOD_FORBIDDEN_STAFF_EMAILS,
                        *BOD_FORBIDDEN_STAFF_NAMES,
                    ):
                        assert bad_tok not in bod_api_dump, (
                            f"BOD get_cskh_overview leaked {bad_tok!r} [{label}]"
                        )
                    for code in expected_codes:
                        su = inv_map[code]
                        r_got = rows_by_u[code]
                        r_exp = per_staff_sql[su]
                        for staff_mk in (
                            "active_cycles_now",
                            "uncontacted_active_cycles_now",
                            "cycles_opened_in_period",
                            "distinct_workers_contacted_in_period",
                            "contact_logs_in_period",
                            "connected_logs_in_period",
                            "tasks_overdue_now",
                        ):
                            assert int(r_got[staff_mk]) == int(r_exp[staff_mk]), (
                                f"v6 BOD per_cskh mismatch [{label}:{code}->{su}] {staff_mk}: api={r_got[staff_mk]} != sql={r_exp[staff_mk]}"
                            )
                else:
                    assert sorted(rows_by_u.keys()) == sorted(expected_staff_users), (
                        label,
                        sorted(rows_by_u.keys()),
                        expected_staff_users,
                    )
                    for su in expected_staff_users:
                        r_got = rows_by_u[su]
                        r_exp = per_staff_sql[su]
                        for staff_mk in (
                            "active_cycles_now",
                            "uncontacted_active_cycles_now",
                            "cycles_opened_in_period",
                            "distinct_workers_contacted_in_period",
                            "contact_logs_in_period",
                            "connected_logs_in_period",
                            "tasks_overdue_now",
                        ):
                            assert int(r_got[staff_mk]) == int(r_exp[staff_mk]), (
                                f"v6 per_cskh mismatch [{label}:{su}] {staff_mk}: api={r_got[staff_mk]} != sql={r_exp[staff_mk]}"
                            )

            # Explicitly verify separation between Phase B raw counts and v6 DNC-filtered KPI counts
            for cmp_key, exp_dnc_excl in (
                ("staff_a", 3),
                ("staff_b", 0),
                ("leader_a", 3),
                ("all", 3),
            ):
                raw_act = int(sql_expected[cmp_key]["workload"]["active"])
                v6_act = int(
                    v6_sql_before_reassign["scopes"][cmp_key]["active_cycles_now"]  # type: ignore[index]
                )
                dnc_act = int(
                    v6_sql_before_reassign["scopes"][cmp_key][  # type: ignore[index]
                        "dnc_excluded_active_cycles"
                    ]
                )
                raw_unatt = int(sql_expected[cmp_key]["workload"]["unattempted"])
                v6_unatt = int(
                    v6_sql_before_reassign["scopes"][cmp_key][  # type: ignore[index]
                        "uncontacted_active_cycles_now"
                    ]
                )
                dnc_unatt = int(
                    v6_sql_before_reassign["scopes"][cmp_key][  # type: ignore[index]
                        "dnc_excluded_uncontacted_cycles"
                    ]
                )
                assert dnc_act == exp_dnc_excl and dnc_unatt == exp_dnc_excl, (
                    cmp_key,
                    dnc_act,
                    dnc_unatt,
                    exp_dnc_excl,
                )
                assert raw_act - v6_act == dnc_act, (cmp_key, raw_act, v6_act, dnc_act)
                assert raw_unatt - v6_unatt == dnc_unatt, (
                    cmp_key,
                    raw_unatt,
                    v6_unatt,
                    dnc_unatt,
                )

            base_http = f"http://127.0.0.1:{port}"
            sessions: dict[str, HttpActorSession] = {}
            api_overviews: dict[str, dict[str, object]] = {}
            v6_api_overviews_before: dict[str, dict[str, object]] = {}
            v6_qs = urllib.parse.urlencode({"date_from": v6_d_from, "date_to": v6_d_to})
            for role_key, email in (
                ("staff_a", "staff.a@mock.local"),
                ("staff_b", "staff.b@mock.local"),
                ("leader_a", "leader.a@mock.local"),
                ("crm_admin", "crm.admin@mock.local"),
                ("bod", "bod.viewer@mock.local"),
            ):
                s = HttpActorSession(base_http, site_name)
                s.login(email, actor_pw)
                sessions[role_key] = s
                st_ov, body_ov = s.get_json(
                    "/api/method/crm_cskh.api.worker_overview.get_overview"
                )
                assert st_ov == 200, (role_key, st_ov, body_ov)
                api_overviews[role_key] = body_ov["message"]  # type: ignore[assignment]

                st_v6, body_v6 = s.get_json(
                    f"/api/method/crm_cskh.api.marketing_crm.get_cskh_overview?{v6_qs}"
                )
                assert st_v6 == 200, (role_key, st_v6, body_v6)
                v6_api_overviews_before[role_key] = body_v6["message"]  # type: ignore[assignment]

            for actor_key, v6_scope_k, exp_staff_list in (
                ("staff_a", "staff_a", ["staff.a@mock.local"]),
                ("staff_b", "staff_b", ["staff.b@mock.local"]),
                ("leader_a", "leader_a", ["staff.a@mock.local", "staff.b@mock.local"]),
                (
                    "crm_admin",
                    "all",
                    ["staff.a@mock.local", "staff.b@mock.local", "staff.c@mock.local"],
                ),
                (
                    "bod",
                    "all",
                    ["staff.a@mock.local", "staff.b@mock.local", "staff.c@mock.local"],
                ),
            ):
                assert_v6_api_matches_sql(
                    v6_api_overviews_before[actor_key],
                    v6_sql_before_reassign,
                    v6_scope_k,
                    exp_staff_list,
                    f"before_reassign:{actor_key}",
                    anonymized_bod=(actor_key == "bod"),
                )
                if actor_key == "bod":
                    # Verify BOD team filtering works using the sanitized `filter_options.teams` values
                    # and reconciles 1:1 against MariaDB Team A (`leader_a`) & Team B (`staff_c`) SQL scopes.
                    bod_team_opts = list(
                        (
                            (
                                v6_api_overviews_before["bod"].get("filter_options")
                                or {}
                            ).get(  # type: ignore[union-attr]
                                "teams"
                            )
                            or []
                        )
                    )
                    observed_team_active_pairs: list[tuple[int, int]] = []
                    for ft_opt in bod_team_opts:
                        ft_val = str(ft_opt["team"])
                        st_tm, body_tm = sessions["bod"].get_json(
                            f"/api/method/crm_cskh.api.marketing_crm.get_cskh_overview"
                            f"?date_from={v6_d_from}&date_to={v6_d_to}&team={urllib.parse.quote(ft_val, safe='')}"
                        )
                        assert st_tm == 200 and isinstance(
                            body_tm.get("message"), dict
                        ), (ft_val, st_tm, body_tm)
                        tm_msg = body_tm["message"]
                        assert (tm_msg.get("filter_echo") or {}).get(
                            "team"
                        ) == ft_val, (ft_val, tm_msg.get("filter_echo"))
                        tm_dump = json.dumps(tm_msg, ensure_ascii=False)
                        assert "@" not in tm_dump, (ft_val, tm_dump)
                        for bad_tok in (
                            *BOD_FORBIDDEN_STAFF_EMAILS,
                            *BOD_FORBIDDEN_STAFF_NAMES,
                        ):
                            assert bad_tok not in tm_dump, (ft_val, bad_tok)
                        tm_cards = tm_msg["summary_cards"]
                        observed_team_active_pairs.append(
                            (
                                int(tm_cards["active_cycles_now"]["value"]),
                                int(tm_cards["cycles_opened_in_period"]["value"]),
                            )
                        )
                    expected_team_active_pairs = sorted(
                        [
                            (
                                int(
                                    v6_sql_before_reassign["scopes"]["leader_a"][  # type: ignore[index]
                                        "active_cycles_now"
                                    ]
                                ),
                                int(
                                    v6_sql_before_reassign["scopes"]["leader_a"][  # type: ignore[index]
                                        "cycles_opened_in_period"
                                    ]
                                ),
                            ),
                            (
                                int(
                                    v6_sql_before_reassign["scopes"]["staff_c"][  # type: ignore[index]
                                        "active_cycles_now"
                                    ]
                                ),
                                int(
                                    v6_sql_before_reassign["scopes"]["staff_c"][  # type: ignore[index]
                                        "cycles_opened_in_period"
                                    ]
                                ),
                            ),
                        ]
                    )
                    assert (
                        sorted(observed_team_active_pairs) == expected_team_active_pairs
                    ), (observed_team_active_pairs, expected_team_active_pairs)

            # R4 live Frappe Desk/REST verification on `CSKH Referrer`:
            # pure BOD denied (403) across resource/client/getdoc/reportview while operational roles read (200)
            sample_ref_id = str(seeded["sample_referrer_id"])
            ref_q = urllib.parse.quote(sample_ref_id, safe="")
            for bod_ref_path in (
                "/api/resource/CSKH%20Referrer",
                f"/api/resource/CSKH%20Referrer/{ref_q}",
                "/api/method/frappe.client.get_list?doctype=CSKH+Referrer",
                f"/api/method/frappe.client.get?doctype=CSKH+Referrer&name={ref_q}",
                f"/api/method/frappe.desk.form.load.getdoc?doctype=CSKH+Referrer&name={ref_q}",
                "/api/method/frappe.desk.reportview.get_list?doctype=CSKH+Referrer",
            ):
                st_r4_bod, b_r4_bod = sessions["bod"].get_json(bod_ref_path)
                assert st_r4_bod == 403, (bod_ref_path, st_r4_bod, b_r4_bod)
                assert sample_ref_id not in json.dumps(b_r4_bod, ensure_ascii=False), (
                    bod_ref_path,
                    b_r4_bod,
                )
            for auth_ref_role in ("crm_admin", "leader_a", "staff_a"):
                st_r4_list, b_r4_list = sessions[auth_ref_role].get_json(
                    "/api/resource/CSKH%20Referrer"
                )
                assert st_r4_list == 200, (auth_ref_role, st_r4_list, b_r4_list)
                ref_names = {
                    str(it.get("name"))
                    for it in (b_r4_list.get("data") or [])  # type: ignore[union-attr]
                }
                assert sample_ref_id in ref_names, (auth_ref_role, ref_names)
                st_r4_doc, b_r4_doc = sessions[auth_ref_role].get_json(
                    f"/api/resource/CSKH%20Referrer/{ref_q}"
                )
                assert st_r4_doc == 200 and (
                    (b_r4_doc.get("data") or {}).get("name") == sample_ref_id  # type: ignore[union-attr]
                ), (auth_ref_role, st_r4_doc, b_r4_doc)
                st_r4_cli, b_r4_cli = sessions[auth_ref_role].get_json(
                    f"/api/method/frappe.client.get?doctype=CSKH+Referrer&name={ref_q}"
                )
                assert st_r4_cli == 200 and (
                    (b_r4_cli.get("message") or {}).get("name") == sample_ref_id  # type: ignore[union-attr]
                ), (auth_ref_role, st_r4_cli, b_r4_cli)

            # F-P4-WC-DOM-03 server-side payload verification:
            # 1) Authorized non-BOD (`staff_a` & `crm_admin`) retain full access to both stored `worker_code`
            #    and fallback `WKR-{lead_id}` + `lead` + `work_item` + `attempt_id` + `task_id`
            seeded_wcode_lead_id = str(seeded["seeded_worker_code_lead_id"])
            seeded_wcode_val = str(seeded["seeded_worker_code_value"])
            seeded_wcode_wi_id = str(seeded["seeded_worker_code_wi_id"])
            null_wcode_lead_id = str(seeded["null_worker_code_lead_id"])
            null_wcode_fallback = str(seeded["null_worker_code_fallback"])
            null_wcode_wi_id = str(seeded["null_worker_code_wi_id"])
            sample_attempt_id = str(seeded["sample_attempt_id"])
            sample_overdue_task_id = str(seeded["sample_overdue_task_id"])

            for auth_role in ("staff_a", "crm_admin"):
                st_dd_logs, b_dd_logs = sessions[auth_role].get_json(
                    "/api/method/crm_cskh.api.marketing_crm.get_marketing_drilldown?"
                    + urllib.parse.urlencode(
                        {
                            "metric_key": "contact_logs_in_period",
                            "date_from": v6_d_from,
                            "date_to": v6_d_to,
                            "page_size": 100,
                        }
                    )
                )
                assert st_dd_logs == 200 and b_dd_logs["message"]["allow_pii"] is True
                by_wi = {
                    str(it.get("work_item")): it for it in b_dd_logs["message"]["items"]
                }
                assert by_wi[seeded_wcode_wi_id]["worker_code"] == seeded_wcode_val
                assert by_wi[seeded_wcode_wi_id]["lead"] == seeded_wcode_lead_id
                assert bool(by_wi[seeded_wcode_wi_id]["attempt_id"])
                assert bool(by_wi[seeded_wcode_wi_id]["worker_name"])
                assert bool(by_wi[seeded_wcode_wi_id]["primary_phone"])
                assert by_wi[null_wcode_wi_id]["worker_code"] == null_wcode_fallback
                assert by_wi[null_wcode_wi_id]["lead"] == null_wcode_lead_id
                assert bool(by_wi[null_wcode_wi_id]["attempt_id"])
                assert bool(by_wi[null_wcode_wi_id]["worker_name"])
                assert bool(by_wi[null_wcode_wi_id]["primary_phone"])

            # 2) BOD (`bod.viewer@mock.local`) server response strips raw Lead IDs, stored & fallback
            #    `worker_code`, and operational record IDs (`work_item`, `attempt_id`, `task_id`) while preserving totals
            bod_v6_ov = v6_api_overviews_before["bod"]
            assert bod_v6_ov["allow_pii"] is False and bod_v6_ov["actor_scope"] == "bod"
            bod_drill_payloads: dict[str, dict[str, object]] = {}
            for mkey_check in (
                "active_cycles_now",
                "contact_logs_in_period",
                "tasks_overdue_now",
            ):
                st_bdd, b_bdd = sessions["bod"].get_json(
                    "/api/method/crm_cskh.api.marketing_crm.get_marketing_drilldown?"
                    + urllib.parse.urlencode(
                        {
                            "metric_key": mkey_check,
                            "date_from": v6_d_from,
                            "date_to": v6_d_to,
                            "page_size": 100,
                        }
                    )
                )
                assert st_bdd == 200, (mkey_check, st_bdd, b_bdd)
                msg_bdd = b_bdd["message"]
                assert msg_bdd["allow_pii"] is False
                assert int(msg_bdd["total"]) == int(
                    v6_sql_before_reassign["scopes"]["all"][mkey_check]  # type: ignore[index]
                )
                assert len(msg_bdd["items"]) >= 2, (mkey_check, msg_bdd)
                bod_drill_payloads[mkey_check] = msg_bdd

            all_bod_serialized_rows = [
                *(bod_v6_ov.get("upcoming_interviews") or []),  # type: ignore[misc]
                *(bod_v6_ov.get("workday_monitoring_list") or []),  # type: ignore[misc]
                *(bod_v6_ov.get("recent_contact_logs") or []),  # type: ignore[misc]
                *bod_drill_payloads["active_cycles_now"]["items"],  # type: ignore[misc]
                *bod_drill_payloads["contact_logs_in_period"]["items"],  # type: ignore[misc]
                *bod_drill_payloads["tasks_overdue_now"]["items"],  # type: ignore[misc]
            ]
            assert len(bod_v6_ov.get("recent_contact_logs") or []) >= 2  # type: ignore[arg-type]
            for bod_item in all_bod_serialized_rows:
                assert bod_item.get("worker_code") is None, bod_item
                assert bod_item.get("lead") is None, bod_item
                assert bod_item.get("work_item") is None, bod_item
                assert bod_item.get("attempt_id") is None, bod_item
                assert bod_item.get("task_id") is None, bod_item
                assert bod_item.get("worker_name") is None, bod_item
                assert bod_item.get("primary_phone") is None, bod_item

            assert_bod_v6_payload_zero_task_and_record_leaks(
                {"overview": bod_v6_ov, "drilldowns": bod_drill_payloads},
                sample_task_id=sample_overdue_task_id,
                forbidden_tokens=(
                    "CRM-LEAD-",
                    "WKR-",
                    seeded_wcode_lead_id,
                    seeded_wcode_val,
                    seeded_wcode_wi_id,
                    null_wcode_lead_id,
                    null_wcode_fallback,
                    null_wcode_wi_id,
                    str(seeded["primary_lead_id"]),
                    str(seeded["primary_work_item_id"]),
                    str(seeded["primary_phone"]),
                    sample_attempt_id,
                    "09170010",
                    "+849170010",
                    "Công nhân Đặc Biệt",
                    "Người lao động Mẫu",
                    "/cskh/work-item",
                    *BOD_FORBIDDEN_STAFF_EMAILS,
                    *BOD_FORBIDDEN_STAFF_NAMES,
                ),
            )

            # BOD search-oracle probe by hidden IDs must return 0 matches
            for probe_q in (
                seeded_wcode_val,
                null_wcode_lead_id,
                str(seeded["primary_work_item_id"]),
            ):
                st_pr, b_pr = sessions["bod"].get_json(
                    "/api/method/crm_cskh.api.marketing_crm.get_marketing_drilldown?"
                    + urllib.parse.urlencode(
                        {
                            "metric_key": "active_cycles_now",
                            "date_from": v6_d_from,
                            "date_to": v6_d_to,
                            "search": probe_q,
                        }
                    )
                )
                assert st_pr == 200 and int(b_pr["message"]["total"]) == 0, (
                    probe_q,
                    b_pr,
                )

            # Assert >50 full-dataset counts & distinct workers < Work Items & exact SQL match
            assert api_overviews["staff_a"]["workload"]["active"] == 61, api_overviews[
                "staff_a"
            ]
            assert api_overviews["staff_a"]["workload"]["contact_records"] == 55, (
                api_overviews["staff_a"]
            )
            assert api_overviews["leader_a"]["workload"]["active"] == 69, api_overviews[
                "leader_a"
            ]
            assert api_overviews["leader_a"]["workload"]["contact_records"] == 63, (
                api_overviews["leader_a"]
            )
            assert api_overviews["bod"]["workload"]["active"] == 74, api_overviews[
                "bod"
            ]
            assert api_overviews["bod"]["workload"]["contact_records"] == 68, (
                api_overviews["bod"]
            )

            for actor_key, sql_key, exp_scope in (
                ("staff_a", "staff_a", "self"),
                ("staff_b", "staff_b", "self"),
                ("leader_a", "leader_a", "team"),
                ("crm_admin", "all", "all"),
                ("bod", "all", "all"),
            ):
                got = api_overviews[actor_key]
                exp = sql_expected[sql_key]
                assert got["scope"] == exp_scope, (actor_key, got["scope"], exp_scope)
                for section in (
                    "workload",
                    "callbacks",
                    "bottlenecks",
                    "do_not_contact",
                    "sla",
                ):
                    assert got[section] == exp[section], (
                        f"DB mismatch for {actor_key}.{section}: api={got[section]} != sql={exp[section]}"
                    )
            assert (
                api_overviews["staff_a"]["sla"]["pending"] >= 50  # type: ignore[index]
                and api_overviews["staff_a"]["sla"]["overdue"] == 1  # type: ignore[index]
            ), api_overviews["staff_a"]

            # BOD zero-PII & zero-sales/converted-as-hired check
            bod_raw = json.dumps(api_overviews["bod"], ensure_ascii=False)
            for secret_tok in (
                str(seeded["primary_lead_id"]),
                str(seeded["primary_phone"]),
                str(seeded["primary_work_item_id"]),
                "staff.a@mock.local",
                "CAMP-MOCK-A1",
                "Công nhân Đặc Biệt",
            ):
                assert secret_tok not in bod_raw, (
                    f"PII/ID leaked in BOD overview: {secret_tok}"
                )
            for forbidden_field in (
                "revenue",
                "deal_value",
                "forecast",
                "hired",
                "placed",
                "d7",
                "d30",
            ):
                assert forbidden_field not in bod_raw

            # Reassign 1 Work Item from staff.a -> staff.b via live HTTP & re-reconcile
            st_ra, body_ra = sessions["crm_admin"].post_json(
                "/api/method/crm_cskh.api.ownership.reassign",
                {
                    "work_item": seeded["reassign_work_item_id"],
                    "expected_owner": "staff.a@mock.local",
                    "target_user": "staff.b@mock.local",
                    "reason": "[DỮ LIỆU GIẢ LẬP] Điều phối tải nhóm A",
                    "request_id": f"e2e-reassign-{secrets.token_hex(4)}",
                },
            )
            assert st_ra == 200, (st_ra, body_ra)
            _, post_a_ov = sessions["staff_a"].get_json(
                "/api/method/crm_cskh.api.worker_overview.get_overview"
            )
            _, post_b_ov = sessions["staff_b"].get_json(
                "/api/method/crm_cskh.api.worker_overview.get_overview"
            )
            _, post_l_ov = sessions["leader_a"].get_json(
                "/api/method/crm_cskh.api.worker_overview.get_overview"
            )
            assert post_a_ov["message"]["workload"]["active"] == 60  # type: ignore[index]
            assert post_b_ov["message"]["workload"]["active"] == 9  # type: ignore[index]
            assert post_l_ov["message"]["workload"]["active"] == 69  # type: ignore[index]

            # Timezone midnight boundary check on staff.b (23:30 ICT vs 01:30 next day Asia/Tokyo)
            tz_res = run_cmd(
                [
                    *compose_base,
                    "exec",
                    "-T",
                    "backend",
                    "/home/frappe/frappe-bench/env/bin/python",
                    "-c",
                    TZ_PROBE_PY,
                ],
                env=compose_env,
                input_text=json.dumps(
                    {
                        "site_name": site_name,
                        "work_item": seeded["staff_b_sample_wi_id"],
                    }
                ),
            )
            tz_boundary = json.loads(tz_res.stdout.strip().splitlines()[-1])
            assert tz_boundary["ict_today"] - tz_boundary["tokyo_today"] == 1, (
                tz_boundary
            )

            # Re-reconcile v6 MariaDB SQL vs API after reassign + TZ probe across all roles
            v6_sql_after_reassign = query_v6_sql_snapshot(v6_d_from, v6_d_to)
            for actor_key, v6_scope_k, exp_staff_list in (
                ("staff_a", "staff_a", ["staff.a@mock.local"]),
                ("staff_b", "staff_b", ["staff.b@mock.local"]),
                ("leader_a", "leader_a", ["staff.a@mock.local", "staff.b@mock.local"]),
                (
                    "crm_admin",
                    "all",
                    ["staff.a@mock.local", "staff.b@mock.local", "staff.c@mock.local"],
                ),
                (
                    "bod",
                    "all",
                    ["staff.a@mock.local", "staff.b@mock.local", "staff.c@mock.local"],
                ),
            ):
                st_v6_post, body_v6_post = sessions[actor_key].get_json(
                    f"/api/method/crm_cskh.api.marketing_crm.get_cskh_overview?{v6_qs}"
                )
                assert st_v6_post == 200, (actor_key, st_v6_post, body_v6_post)
                assert_v6_api_matches_sql(
                    body_v6_post["message"],
                    v6_sql_after_reassign,
                    v6_scope_k,
                    exp_staff_list,
                    f"after_reassign:{actor_key}",
                    anonymized_bod=(actor_key == "bod"),
                )

            reconciliation_report = {
                "status": "PASS",
                "synthetic_dataset": {
                    "is_synthetic": True,
                    "marker": "[DỮ LIỆU GIẢ LẬP]",
                    "staff_a_initial_work_items": 61,
                    "staff_a_distinct_workers": 55,
                    "leader_a_team_work_items": 69,
                    "company_total_work_items": 74,
                    "company_distinct_workers": 68,
                    "dnc_active_unattempted_work_items": 3,
                },
                "sql_vs_api_exact_match": {
                    "staff_a": True,
                    "staff_b": True,
                    "leader_a": True,
                    "crm_admin": True,
                    "bod_zero_pii": True,
                },
                "v6_marketing_sql_vs_api_exact_match": {
                    "before_reassign": v6_sql_before_reassign,
                    "after_reassign": v6_sql_after_reassign,
                    "bod_pure_roles_verified": seeded.get("bod_roles"),
                    "bod_staff_anonymization_reconciled_1to1": True,
                    "bod_server_record_id_redaction_verified": True,
                    "r4_referrer_rest_desk_rbac_verified": True,
                },
                "post_reassign_counts": {
                    "staff_a_active": post_a_ov["message"]["workload"]["active"],  # type: ignore[index]
                    "staff_b_active": post_b_ov["message"]["workload"]["active"],  # type: ignore[index]
                    "leader_a_active": post_l_ov["message"]["workload"]["active"],  # type: ignore[index]
                    "v6_staff_a_active_non_dnc": v6_sql_after_reassign["scopes"][  # type: ignore[index]
                        "staff_a"
                    ]["active_cycles_now"],
                    "v6_leader_a_active_non_dnc": v6_sql_after_reassign["scopes"][  # type: ignore[index]
                        "leader_a"
                    ]["active_cycles_now"],
                    "v6_company_active_non_dnc": v6_sql_after_reassign["scopes"][  # type: ignore[index]
                        "all"
                    ]["active_cycles_now"],
                },
                "timezone_boundary_2330_ict_vs_tokyo": tz_boundary,
                "api_snapshots_before_reassign": api_overviews,
            }
            (out_dir / "db-overview-reconciliation.json").write_text(
                json.dumps(reconciliation_report, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

            # Phase C: Real Playwright Browser Verification against the same live stack
            browser_report = run_playwright_browser_e2e(
                port=port,
                site_name=site_name,
                actor_pw=actor_pw,
                seeded=seeded,
                screenshots_dir=out_dir / "screenshots",
                query_v6_sql_fn=query_v6_sql_snapshot,
            )

            # Confirm browser-created attempt & Lead field update persisted in MariaDB
            pb_res = run_cmd(
                [
                    *compose_base,
                    "exec",
                    "-T",
                    "backend",
                    "/home/frappe/frappe-bench/env/bin/python",
                    "-c",
                    POST_BROWSER_PY,
                ],
                env=compose_env,
                input_text=json.dumps(
                    {
                        "site_name": site_name,
                        "work_item": seeded["primary_work_item_id"],
                        "lead_id": seeded["primary_lead_id"],
                    }
                ),
            )
            post_browser_db = json.loads(pb_res.stdout.strip().splitlines()[-1])
            assert post_browser_db["attempt_count"] >= 1, post_browser_db
            assert bool(post_browser_db["open_callback_task"]), post_browser_db
            assert "Công nhân lắp ráp ca ngày" in str(
                post_browser_db["lead_job_title"]
            ), post_browser_db
            browser_report["post_browser_db_persistence"] = post_browser_db

            (out_dir / "playwright-browser-report.json").write_text(
                json.dumps(browser_report, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            return {
                "reconciliation": reconciliation_report,
                "browser_e2e": browser_report,
            }
        finally:
            subprocess.run(
                [*compose_base, "down", "-v", "--remove-orphans"],
                env={**os.environ, **compose_env},
                capture_output=True,
                check=False,
                timeout=180,
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--app-image", required=True, help="Pulled immutable APP_IMAGE (@sha256)"
    )
    parser.add_argument("--out-dir", required=True, help="Evidence output directory")
    parser.add_argument("--suites-port", type=int, default=18782)
    parser.add_argument("--e2e-port", type=int, default=18784)
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    lock = json.loads(LOCK_FILE.read_text(encoding="utf-8"))

    started_utc = datetime.now(timezone.utc).isoformat()
    phase_a = run_phase_a_migrate_and_suites(
        app_image=args.app_image,
        lock=lock,
        out_dir=out_dir,
        port=args.suites_port,
    )
    phase_bc = run_phase_b_and_c_reconcile_and_browser(
        app_image=args.app_image,
        lock=lock,
        out_dir=out_dir,
        port=args.e2e_port,
    )

    summary = {
        "schema_version": "cskh-worker-care-integration-verify-v1",
        "started_at_utc": started_utc,
        "completed_at_utc": datetime.now(timezone.utc).isoformat(),
        "status": "PASS",
        "app_image_tested": args.app_image,
        "phase_a_frappe_migrate_and_suites": phase_a,
        "phase_b_db_reconciliation": phase_bc["reconciliation"],
        "phase_c_real_vue_browser_e2e": phase_bc["browser_e2e"],
    }
    (out_dir / "worker-care-integration-report.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    sums: list[str] = []
    for fpath in sorted(out_dir.rglob("*")):
        if not fpath.is_file() or fpath.name == "SHA256SUMS.txt":
            continue
        digest = hashlib.sha256(fpath.read_bytes()).hexdigest()
        sums.append(f"{digest}  {fpath.relative_to(out_dir).as_posix()}")
    (out_dir / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")

    print(
        json.dumps(
            {
                "status": "PASS",
                "app_image": args.app_image,
                "screenshots_count": len(phase_bc["browser_e2e"]["screenshots"]),  # type: ignore[index]
                "out_dir": str(out_dir),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
