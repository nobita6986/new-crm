"""Host regressions: execute the real aggregate SQL against isolated synthetic rows.

Frappe and the existing permission resolver are stubbed at the boundary. The
separate site tests exercise real Frappe authorization and ownership services.
Run: python -m unittest discover -s deploy/release -p test_worker_overview.py -v
"""

import importlib.util
import json
import sqlite3
import sys
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

SOURCE = (
    Path(__file__).resolve().parents[2]
    / "apps/crm_cskh/crm_cskh/services/worker_overview.py"
)


class SqliteDB:
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.queries = []
        self.connection.executescript("""
		create table `tabCSKH Work Item` (name text, lead text, status text,
		 assigned_to text, attempt_count int, connected_attempt_count int, open_callback_task text);
		create table `tabCRM Task` (name text, cskh_work_item text, cskh_is_followup int, status text, due_date text);
		create table `tabCRM Lead` (name text, cskh_do_not_contact int);
		create table `tabCSKH SLA Obligation` (work_item text, owner_user text,
		 status text, is_paused int, informational_only int, effective_due_at text);
		""")

    def sql(self, query, params=(), as_dict=False):
        self.queries.append((query, params))
        bound = tuple(
            str(value) if isinstance(value, datetime) else value
            for value in (params or ())
        )
        rows = self.connection.execute(query.replace("%s", "?"), bound).fetchall()
        return [dict(row) if as_dict else tuple(row) for row in rows]

    def count(self, doctype, filters):
        return self.connection.execute(
            "select count(*) from `tabCRM Lead` where cskh_do_not_contact=1"
        ).fetchone()[0]

    def work(self, name, user, attempts=0, connected=0, status="assigned", dnc=0):
        self.connection.execute(
            "insert into `tabCSKH Work Item` values (?,?,?,?,?,?,null)",
            (name, "lead-" + name, status, user, attempts, connected),
        )
        self.connection.execute(
            "insert into `tabCRM Lead` values (?,?)", ("lead-" + name, dnc)
        )

    def callback(self, work, name, due, status="Todo", current=True):
        self.connection.execute(
            "insert into `tabCRM Task` values (?,?,1,?,?)",
            (name, work, status, str(due)),
        )
        if current:
            self.connection.execute(
                "update `tabCSKH Work Item` set open_callback_task=? where name=?",
                (name, work),
            )


class WorkerOverviewHostTests(unittest.TestCase):
    def setUp(self):
        self.db = SqliteDB()
        self.now = datetime(2026, 11, 26, 0, 5)
        self.scope = "self"
        self.user_timezone = "Asia/Ho_Chi_Minh"
        self.sla_enabled = True
        frappe = types.ModuleType("frappe")
        frappe.db = self.db
        utils = types.ModuleType("frappe.utils")
        utils.get_datetime = (
            lambda value: value
            if isinstance(value, datetime)
            else datetime.fromisoformat(str(value))
        )
        utils.now_datetime = lambda: self.now
        permissions = types.ModuleType("crm_cskh.p2_permissions")

        def authorize(actor, allow_bod=False):
            if actor in ("Guest", "outsider"):
                raise PermissionError("Forbidden")
            return actor

        permissions.assert_workflow_actor = authorize
        permissions.leader_authorized_work_item_sql = (
            lambda actor, alias: f"{alias}.assigned_to in ('staff-a','staff-b')"
        )
        permissions.staff_authorized_work_item_sql = (
            lambda actor, alias: f"{alias}.assigned_to = 'staff-a'"
        )
        reporting = types.SimpleNamespace(
            _scope=lambda actor: {"scope": self.scope, "user": actor}
        )
        reporting._user_filter = (
            lambda scope, column: ("", [])
            if scope["scope"] in ("all", "system")
            else (
                (column + " in (%s,%s)", ["staff-a", "staff-b"])
                if scope["scope"] == "team"
                else (column + " = %s", [scope["user"]])
            )
        )
        cache = types.SimpleNamespace(
            get_cached_system_timezone=lambda: "Asia/Ho_Chi_Minh",
            get_user_auth_profile=lambda actor: {"time_zone": self.user_timezone},
            has_column=lambda *args: True,
            table_exists=lambda *args: True,
        )
        services = types.ModuleType("crm_cskh.services")
        services.reporting = reporting
        services.runtime_cache = cache
        flags = types.ModuleType("crm_cskh.services.p3_flags")
        flags.is_p3_sla_enabled = lambda: self.sla_enabled
        spec = importlib.util.spec_from_file_location(
            "worker_overview_under_test", SOURCE
        )
        self.module = importlib.util.module_from_spec(spec)
        with patch.dict(
            sys.modules,
            {
                "frappe": frappe,
                "frappe.utils": utils,
                "crm_cskh": types.ModuleType("crm_cskh"),
                "crm_cskh.p2_permissions": permissions,
                "crm_cskh.services": services,
                "crm_cskh.services.p3_flags": flags,
            },
        ):
            spec.loader.exec_module(self.module)

    def tearDown(self):
        self.db.connection.close()

    def test_full_totals_are_not_limited_to_first_fifty_records_and_team_scope(self):
        for index in range(61):
            self.db.work(f"a{index}", "staff-a", int(index > 39), int(index > 49))
        for index in range(3):
            self.db.work(f"b{index}", "staff-b")
        for index in range(8):
            self.db.work(f"foreign{index}", "staff-c")
        self.db.work("closed", "staff-a", status="closed")
        own = self.module.get_overview("staff-a")
        self.assertEqual(
            own["workload"],
            {
                "active": 61,
                "contact_records": 61,
                "unattempted": 40,
                "attempted": 21,
                "connected": 11,
                "attempted_unconnected": 10,
            },
        )
        self.scope = "team"
        self.assertEqual(self.module.get_overview("leader-a")["workload"]["active"], 64)
        self.scope = "all"
        self.assertEqual(self.module.get_overview("bod")["workload"]["active"], 72)

    def test_day_start_included_next_day_excluded_and_overdue_overlap_explicit(self):
        start = self.now.replace(hour=0, minute=0)
        for name, due in (
            ("old", start - timedelta(seconds=1)),
            ("start", start),
            ("end", start + timedelta(days=1)),
        ):
            self.db.work(name, "staff-a")
            self.db.callback(name, "task-" + name, due)
        self.db.callback("start", "canceled", start, status="Canceled", current=False)
        self.db.callback("start", "stale-open", start, current=False)
        result = self.module.get_overview("staff-a")
        self.assertEqual(result["callbacks"], {"open": 3, "today": 1, "overdue": 2})
        self.assertTrue(result["definitions"]["callbacks_today_includes_overdue_today"])

    def test_user_timezone_day_is_converted_to_site_database_time(self):
        self.user_timezone = "America/Los_Angeles"
        result = self.module.get_overview("staff-a")
        self.assertEqual(result["day"]["date"], "2026-11-25")
        self.assertEqual(result["day"]["from"], "2026-11-25T15:00:00")
        self.assertEqual(result["day"]["to_exclusive"], "2026-11-26T15:00:00")

    def test_dst_day_has_twenty_three_hours(self):
        start, end, local = self.module.day_window(
            datetime(2026, 3, 8, 18), "Asia/Ho_Chi_Minh", "America/New_York"
        )
        self.assertEqual((end - start).total_seconds(), 23 * 3600)
        self.assertEqual(str(local.date()), "2026-03-08")

    def test_bod_payload_is_aggregate_only_and_dnc_is_distinct(self):
        self.scope = "all"
        self.db.work("PRIVATE-WORK-RECORD", "staff-a", dnc=1)
        result = self.module.get_overview("bod")
        self.assertEqual(result["do_not_contact"], 1)
        serialized = json.dumps(result)
        for secret in (
            "PRIVATE-WORK-RECORD",
            "staff-a",
            "lead-",
            "mobile_no",
            "display_name",
        ):
            self.assertNotIn(secret, serialized)

    def test_dnc_contact_count_is_distinct_and_foreign_scope_excluded(self):
        self.db.work("own", "staff-a", dnc=1)
        self.db.work("foreign", "staff-c", dnc=1)
        self.db.connection.execute(
            "insert into `tabCSKH Work Item` values ('old','lead-own','closed','staff-a',1,1,null)"
        )
        self.assertEqual(self.module.get_overview("staff-a")["do_not_contact"], 1)

    def test_sla_excludes_paused_informational_foreign_and_previous_owner(self):
        self.db.work("a", "staff-a")
        self.db.work("c", "staff-c")
        for work, owner, paused, info in (
            ("a", "staff-a", 0, 0),
            ("a", "staff-a", 1, 0),
            ("a", "staff-a", 0, 1),
            ("a", "previous-owner", 0, 0),
            ("c", "staff-c", 0, 0),
        ):
            self.db.connection.execute(
                "insert into `tabCSKH SLA Obligation` values (?,?,'open',?,?,?)",
                (work, owner, paused, info, str(self.now - timedelta(minutes=1))),
            )
        self.assertEqual(
            self.module.get_overview("staff-a")["sla"], {"pending": 1, "overdue": 1}
        )
        self.sla_enabled = False
        self.assertIsNone(self.module.get_overview("staff-a")["sla"])

    def test_guest_and_unauthorized_roles_fail_before_any_query(self):
        for actor in ("Guest", "outsider"):
            with self.assertRaises(PermissionError):
                self.module.get_overview(actor)
        self.assertEqual(self.db.queries, [])

    def test_distinct_worker_records_separated_from_work_items_and_scoped_bottlenecks(
        self,
    ):
        self.db.work("w1", "staff-a", attempts=0, status="assigned")
        # Second active work item pointing to the same canonical worker lead
        self.db.connection.execute(
            "insert into `tabCSKH Work Item` values ('w1-second','lead-w1','on_hold','staff-a',1,0,null)"
        )
        self.db.work("w2", "staff-b", attempts=0, status="assigned")
        self.db.callback(
            "w1-second", "task-overdue-a", self.now - timedelta(minutes=10)
        )
        self.db.work("w-foreign", "staff-c", attempts=0, status="on_hold")
        self.db.callback(
            "w-foreign", "task-overdue-c", self.now - timedelta(minutes=10)
        )

        own = self.module.get_overview("staff-a")
        self.assertEqual(own["workload"]["active"], 2)
        self.assertEqual(own["workload"]["contact_records"], 1)
        self.assertEqual(
            own["bottlenecks"],
            {
                "on_hold": 1,
                "active_assignees": 1,
                "assignees_with_unattempted": 1,
                "assignees_with_overdue": 1,
            },
        )

        self.scope = "team"
        team = self.module.get_overview("leader-a")
        self.assertEqual(team["workload"]["active"], 3)
        self.assertEqual(team["workload"]["contact_records"], 2)
        self.assertEqual(
            team["bottlenecks"],
            {
                "on_hold": 1,
                "active_assignees": 2,
                "assignees_with_unattempted": 2,
                "assignees_with_overdue": 1,
            },
        )
        self.assertNotIn("staff-a", json.dumps(team))

    def test_verify_worker_care_integration_seed_preserves_unique_active_lead_lock_and_overview_counts(
        self,
    ):
        """Reconstruct Run 46836354536 `active_lead_lock` collision and verify the minimal seed fix."""
        import ast

        verifier_path = (
            Path(__file__).resolve().parent / "verify_worker_care_integration.py"
        )
        spec_v = importlib.util.spec_from_file_location(
            "verify_worker_care_integration", verifier_path
        )
        mod_v = importlib.util.module_from_spec(spec_v)
        assert spec_v.loader is not None
        spec_v.loader.exec_module(mod_v)

        seed_src = mod_v.SEED_SYNTHETIC_E2E_PY
        seed_ast = ast.parse(seed_src, filename="SEED_SYNTHETIC_E2E_PY")
        try_node = next(n for n in seed_ast.body if isinstance(n, ast.Try))
        dup_loop_node = next(
            n
            for n in try_node.body
            if isinstance(n, ast.For)
            and isinstance(n.iter, ast.Call)
            and getattr(n.iter.func, "id", "") == "range"
            and len(n.iter.args) == 1
            and isinstance(n.iter.args[0], ast.Constant)
            and n.iter.args[0].value == 6
        )
        dup_loop_module = ast.Module(body=[dup_loop_node], type_ignores=[])
        ast.fix_missing_locations(dup_loop_module)
        dup_loop_code = compile(
            dup_loop_module, "SEED_SYNTHETIC_E2E_PY:range(6)", "exec"
        )

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE `tabCSKH Work Item` (
                name TEXT PRIMARY KEY,
                campaign TEXT NOT NULL,
                lead TEXT NOT NULL,
                status TEXT NOT NULL,
                assigned_to TEXT,
                active_lead_lock TEXT UNIQUE,
                attempt_count INT DEFAULT 0,
                connected_attempt_count INT DEFAULT 0,
                open_callback_task TEXT
            );
        """)

        def orm_insert_work_item(
            name: str, campaign: str, lead: str, status: str, assigned_to: str
        ) -> None:
            # Mirror `p1_models.WorkItem.validate`: owned active states always set `active_lead_lock = lead`
            active_lock = (
                lead if status in ("assigned", "in_progress", "on_hold") else None
            )
            conn.execute(
                """INSERT INTO `tabCSKH Work Item`
                   (name, campaign, lead, status, assigned_to, active_lead_lock)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (name, campaign, lead, status, assigned_to, active_lock),
            )

        # 1. Reconstruct exact pre-fix failure on `CRM-LEAD-2026-00001`
        orm_insert_work_item(
            "WI-ORIG-01",
            "CAMP-MOCK-A1",
            "CRM-LEAD-2026-00001",
            "assigned",
            "staff.a@mock.local",
        )
        with self.assertRaises(sqlite3.IntegrityError):
            orm_insert_work_item(
                "WI-DUP-UNPATCHED",
                "CAMP-MOCK-A2",
                "CRM-LEAD-2026-00001",
                "assigned",
                "staff.a@mock.local",
            )
        conn.execute("DELETE FROM `tabCSKH Work Item`")

        # 2. Execute exact patched seed topology (55 + 6 shared for staff.a, 8 staff.b, 5 staff.c)
        staff_a_leads = [f"CRM-LEAD-2026-{idx:05d}" for idx in range(1, 56)]
        staff_a_wis = []
        for idx, lid in enumerate(staff_a_leads, start=1):
            wi_name = f"WI-A1-{idx:02d}"
            orm_insert_work_item(
                wi_name, "CAMP-MOCK-A1", lid, "assigned", "staff.a@mock.local"
            )
            staff_a_wis.append(wi_name)

        # Execute the ACTUAL `for idx in range(6):` AST node extracted from `SEED_SYNTHETIC_E2E_PY`
        dup_seq = [0]

        class _SeedDoc(dict):
            @property
            def name(self) -> str:
                return str(self["name"])

            def insert(self, ignore_permissions: bool = False):
                dup_seq[0] += 1
                self["name"] = f"WI-A2-DUP-{dup_seq[0]:02d}"
                orm_insert_work_item(
                    self["name"],
                    str(self["campaign"]),
                    str(self["lead"]),
                    str(self["status"]),
                    str(self["assigned_to"]),
                )
                return self

        seed_db = types.SimpleNamespace(
            has_column=lambda dt, col: dt == "CSKH Work Item"
            and col == "active_lead_lock",
            set_value=lambda dt,
            doc_name,
            field,
            val,
            update_modified=True: conn.execute(
                f"UPDATE `tab{dt}` SET `{field}` = ? WHERE name = ?",
                (val, doc_name),
            ),
        )
        seed_ns = {
            "frappe": types.SimpleNamespace(
                db=seed_db, get_doc=lambda payload: _SeedDoc(payload)
            ),
            "now_datetime": lambda: self.now,
            "camp_a2": "CAMP-MOCK-A2",
            "staff_a_leads": [
                (lid, f"091700{i:04d}") for i, lid in enumerate(staff_a_leads, 1)
            ],
            "staff_a_wis": staff_a_wis,
        }
        exec(dup_loop_code, seed_ns)

        for idx in range(1, 9):
            orm_insert_work_item(
                f"WI-B1-{idx:02d}",
                "CAMP-MOCK-A1",
                f"CRM-LEAD-B-{idx:02d}",
                "assigned",
                "staff.b@mock.local",
            )
        for idx in range(1, 6):
            orm_insert_work_item(
                f"WI-C1-{idx:02d}",
                "CAMP-MOCK-B1",
                f"CRM-LEAD-C-{idx:02d}",
                "assigned",
                "staff.c@mock.local",
            )

        # Unique constraint remains active: non-simulated duplicate active insert MUST still fail
        with self.assertRaises(sqlite3.IntegrityError):
            orm_insert_work_item(
                "WI-UNAUTHORIZED-DUP",
                "CAMP-MOCK-B1",
                "CRM-LEAD-2026-00001",
                "assigned",
                "staff.c@mock.local",
            )

        # Extract the exact `reassign_work_item_id` expression from `SEED_SYNTHETIC_E2E_PY` output JSON
        print_expr = next(
            n.value.args[0].args[0]
            for n in try_node.body
            if isinstance(n, ast.Expr)
            and isinstance(n.value, ast.Call)
            and getattr(n.value.func, "id", "") == "print"
            and n.value.args
            and isinstance(n.value.args[0], ast.Call)
        )
        assert isinstance(print_expr, ast.Dict)
        reassign_val_node = next(
            val
            for k, val in zip(print_expr.keys, print_expr.values, strict=True)
            if isinstance(k, ast.Constant) and k.value == "reassign_work_item_id"
        )
        reassign_expr = ast.Expression(body=reassign_val_node)
        ast.fix_missing_locations(reassign_expr)
        reassign_wi_name = eval(
            compile(
                reassign_expr, "SEED_SYNTHETIC_E2E_PY:reassign_work_item_id", "eval"
            ),
            {"staff_a_wis": staff_a_wis},
        )

        # `reassign_work_item_id` MUST belong to a dedicated Lead with ONLY 1 active Work Item
        # (disjoint from the 6 Leads with historical duplicate Work Items)!
        reassign_row = conn.execute(
            "SELECT lead, active_lead_lock, assigned_to FROM `tabCSKH Work Item` WHERE name = ?",
            (reassign_wi_name,),
        ).fetchone()
        self.assertEqual(reassign_row["active_lead_lock"], reassign_row["lead"])
        reassign_lead_wi_cnt = conn.execute(
            "SELECT COUNT(*) FROM `tabCSKH Work Item` WHERE lead = ?",
            (reassign_row["lead"],),
        ).fetchone()[0]
        self.assertEqual(
            reassign_lead_wi_cnt,
            1,
            "reassign_work_item_id must use a dedicated Lead with strictly 1 active Work Item before transfer",
        )

        # Verify all 6 historical multi-campaign Leads remain intact (`COUNT(*) == 2` on 6 Leads)
        dup_lead_cnt = conn.execute(
            "SELECT COUNT(*) FROM (SELECT lead FROM `tabCSKH Work Item` GROUP BY lead HAVING COUNT(*) = 2)"
        ).fetchone()[0]
        self.assertEqual(dup_lead_cnt, 6)

        # Canonical primary_wi (`staff_a_wis[1]`) and `reassign_wi_name` survive ORM save/update & transfer
        for wi_target in (staff_a_wis[1], reassign_wi_name):
            row = conn.execute(
                "SELECT lead, active_lead_lock FROM `tabCSKH Work Item` WHERE name = ?",
                (wi_target,),
            ).fetchone()
            self.assertEqual(row["active_lead_lock"], row["lead"])
            conn.execute(
                "UPDATE `tabCSKH Work Item` SET status = 'in_progress', active_lead_lock = ? WHERE name = ?",
                (row["lead"], wi_target),
            )

        counts = conn.execute("""
            SELECT COUNT(*) AS total_wi,
                   COUNT(DISTINCT lead) AS distinct_leads,
                   COUNT(active_lead_lock) AS non_null_locks,
                   SUM(CASE WHEN active_lead_lock IS NULL THEN 1 ELSE 0 END) AS null_locks
            FROM `tabCSKH Work Item`
        """).fetchone()
        self.assertEqual(counts["total_wi"], 74)
        self.assertEqual(counts["distinct_leads"], 68)
        self.assertEqual(counts["non_null_locks"], 68)
        self.assertEqual(counts["null_locks"], 6)

        # Simulate reassign of `reassign_wi_name` (`staff.a` -> `staff.b`) and verify post-transfer counts
        conn.execute(
            "UPDATE `tabCSKH Work Item` SET assigned_to = 'staff.b@mock.local' WHERE name = ?",
            (reassign_wi_name,),
        )
        post_a = conn.execute(
            "SELECT COUNT(*) AS active, COUNT(DISTINCT lead) AS contacts FROM `tabCSKH Work Item` WHERE assigned_to = 'staff.a@mock.local'"
        ).fetchone()
        post_b = conn.execute(
            "SELECT COUNT(*) AS active, COUNT(DISTINCT lead) AS contacts FROM `tabCSKH Work Item` WHERE assigned_to = 'staff.b@mock.local'"
        ).fetchone()
        self.assertEqual((post_a["active"], post_a["contacts"]), (60, 54))
        self.assertEqual((post_b["active"], post_b["contacts"]), (9, 9))
        self.assertEqual(post_a["active"] + post_b["active"], 69)

    def test_verify_worker_care_integration_v6_dashboard_dom_and_stale_contracts(self):
        """F-P4-WC-DOM-01: verify v6 dashboard selectors, hidden legacy blocks, stale/error & role scopes."""
        import subprocess

        repo_root = Path(__file__).resolve().parents[2]
        verify_py = (
            Path(__file__).resolve().parent / "verify_worker_care_integration.py"
        ).read_text(encoding="utf-8")
        index_html = (
            repo_root / "apps/crm_cskh/crm_cskh/www/cskh/index.html"
        ).read_text(encoding="utf-8")
        overview_js_path = (
            repo_root / "apps/crm_cskh/crm_cskh/public/cskh/worker-overview.js"
        )

        # 1. `www/cskh/index.html` preserves legacy `hidden` attributes untouched
        self.assertIn('id="care-metrics" hidden', index_html)
        self.assertIn('class="care-columns" hidden', index_html)
        self.assertIn('id="care-bottlenecks-card"', index_html)
        self.assertIn('class="care-bottom" hidden', index_html)
        self.assertIn('id="care-acceptance-card"', index_html)
        self.assertIn('id="care-accept-summary"', index_html)

        # 2. `verify_worker_care_integration.py` never waits for hidden `#care-metrics .care-metric` to be visible
        self.assertNotIn(
            'locator("#care-metrics .care-metric").first.wait_for', verify_py
        )
        self.assertNotIn('locator("#care-bottlenecks-card").is_visible()', verify_py)
        for required_tok in (
            "#care-acceptance-card",
            "#care-accept-summary #mkt-top-6-cards .mkt-kpi-card",
            "#care-accept-staff table.mkt-staff-table tbody tr[data-staff-user]",
            "assert_v6_dom_matches_sql(",
            "assert_bod_v6_payload_zero_task_and_record_leaks(",
            "assert_bod_dom_zero_task_and_record_leaks(",
            "marketing_only_stale_verified",
            "marketing_only_initial_error_honest",
        ):
            self.assertIn(required_tok, verify_py)

        # 3. Execute real `worker-overview.js` in Node across Staff/Leader/BOD + Refresh Stale + Initial Error
        node_script = r"""
const fs = require('fs');
const vm = require('vm');
const overviewJs = fs.readFileSync(process.argv[1], 'utf8');

function makeNode(tag, attrs = {}) {
  const classes = new Set(String(attrs.class || '').split(/\s+/).filter(Boolean));
  const attributes = {};
  if (attrs.id) attributes.id = String(attrs.id);
  for (const [k, v] of Object.entries(attrs)) {
    if (k !== 'class' && k !== 'text' && k !== 'onclick' && k !== 'hidden' && v !== null && v !== undefined) {
      attributes[k] = String(v);
    }
  }
  const node = {
    tagName: String(tag || 'div').toUpperCase(),
    id: attrs.id || '',
    hidden: Boolean(attrs.hidden),
    disabled: Boolean(attrs.disabled),
    value: attrs.value !== undefined ? String(attrs.value) : '',
    textContent: attrs.text !== undefined ? String(attrs.text) : '',
    style: {},
    children: [],
    listeners: {},
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
    },
    get className() { return Array.from(classes).join(' '); },
    set className(v) {
      classes.clear();
      String(v || '').split(/\s+/).filter(Boolean).forEach(c => classes.add(c));
    },
    get innerText() {
      if (this.hidden) return '';
      const childTxt = this.children.map(c => c.innerText || '').filter(Boolean).join(' ');
      return [this.textContent, childTxt].filter(Boolean).join(' ').trim();
    },
    setAttribute(k, v) {
      attributes[k] = String(v);
      if (k === 'hidden') this.hidden = true;
    },
    getAttribute(k) {
      if (k === 'class') return this.className;
      return Object.prototype.hasOwnProperty.call(attributes, k) ? attributes[k] : null;
    },
    removeAttribute(k) {
      delete attributes[k];
      if (k === 'hidden') this.hidden = false;
    },
    appendChild(child) {
      if (child) this.children.push(child);
      return child;
    },
    remove() {},
    scrollIntoView() {},
    addEventListener(ev, fn) {
      (this.listeners[ev] = this.listeners[ev] || []).push(fn);
    },
    async click() {
      if (typeof this.onclick === 'function') await this.onclick({ stopPropagation() {}, preventDefault() {} });
      for (const fn of (this.listeners.click || [])) await fn({ stopPropagation() {}, preventDefault() {} });
    },
    findAll(pred, out = []) {
      if (pred(this)) out.push(this);
      for (const c of this.children) if (c && c.findAll) c.findAll(pred, out);
      return out;
    },
  };
  if (typeof attrs.onclick === 'function') node.onclick = attrs.onclick;
  return node;
}

async function runScenario({ caps, failInitial, failMarketingInitial, fallbackModeInitial, summaryCards, perStaffRows, bodCheck }) {
  const byId = {};
  const addEl = (tag, id, hidden = false) => {
    const n = makeNode(tag, { id, hidden });
    byId[id] = n;
    return n;
  };
  const root = addEl('section', 'care-overview', false);
  root.setAttribute('aria-busy', 'true');
  root.appendChild(addEl('div', 'care-status', false));
  const dataWrap = root.appendChild(addEl('div', 'care-data', true));
  dataWrap.appendChild(addEl('div', 'care-bod-banner', true));
  const accCard = dataWrap.appendChild(addEl('section', 'care-acceptance-card', false));
  accCard.appendChild(addEl('button', 'care-refresh', false));
  accCard.appendChild(addEl('div', 'care-accept-alert', false));
  accCard.appendChild(addEl('div', 'care-accept-summary', false));
  accCard.appendChild(addEl('div', 'care-accept-staff', true));
  accCard.appendChild(addEl('div', 'mkt-drilldown-card', true));
  accCard.appendChild(addEl('div', 'mkt-record-drawer', true));
  accCard.appendChild(addEl('div', 'mkt-funnel-box', false));
  accCard.appendChild(addEl('div', 'mkt-cohort-summary', false));
  accCard.appendChild(addEl('div', 'mkt-source-chart-box', false));
  accCard.appendChild(addEl('div', 'mkt-bottom-operational-grid', false));
  accCard.appendChild(addEl('div', 'care-accept-lists', true));
  for (const id of ['care-role', 'care-scope', 'care-day', 'care-updated']) {
    dataWrap.appendChild(addEl('span', id, false));
  }
  dataWrap.appendChild(addEl('p', 'care-tz-note', true));
  dataWrap.appendChild(addEl('div', 'care-empty', true));
  dataWrap.appendChild(addEl('div', 'care-metrics', true));
  const cols = dataWrap.appendChild(makeNode('div', { class: 'care-columns', hidden: true }));
  cols.appendChild(addEl('p', 'care-priority-eyebrow', false));
  cols.appendChild(addEl('h2', 'care-priority-title', false));
  cols.appendChild(addEl('p', 'care-open-summary', false));
  cols.appendChild(addEl('div', 'care-priorities', false));
  cols.appendChild(addEl('div', 'care-coverage', false));
  const bnCard = dataWrap.appendChild(addEl('section', 'care-bottlenecks-card', true));
  bnCard.appendChild(addEl('div', 'care-bottlenecks', false));
  const bottom = dataWrap.appendChild(makeNode('div', { class: 'care-bottom', hidden: true }));
  bottom.appendChild(addEl('p', 'care-dnc', false));
  bottom.appendChild(addEl('p', 'care-sla', false));

  let failMode = Boolean(failInitial);
  let failMarketingPrimary = Boolean(failMarketingInitial);
  let failMarketingFallback = fallbackModeInitial || false;
  let workerOverview200Count = 0;
  const cskh = {
    capabilities: () => caps,
    t: (s) => s,
    el: (tag, attrs, children) => {
      const n = makeNode(tag, attrs || {});
      if (n.id) byId[n.id] = n;
      (children || []).forEach(c => {
        if (c === null || c === undefined) return;
        if (typeof c === 'string' || typeof c === 'number') n.appendChild(makeNode('span', { text: String(c) }));
        else n.appendChild(c);
      });
      return n;
    },
    clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
    formatNumber: (v) => String(v || 0),
    formatDate: (d) => String(d || '2026-12-02 23:00'),
    formatDateOnly: (d) => String(d || '2026-12-02'),
    scopeLabel: (s) => s,
    errorText: (c) => c,
    serverNow: () => new Date('2026-12-02T16:00:00Z'),
    dateKeyInTz: () => '2026-12-02',
    loadPersistedFilters: (_k, def) => Object.assign({}, def),
    savePersistedFilters: () => {},
    get: async (ep) => {
      if (failMode) {
        const err = new Error('Simulated outage');
        err.status = 500;
        throw err;
      }
      if (ep === 'crm_cskh.api.worker_overview.get_overview') {
        workerOverview200Count += 1;
        return {
          scope: caps.bod || caps.admin ? 'all' : (caps.leader ? 'team' : 'self'),
          as_of: '2026-12-02T23:00:00+07:00',
          timezone: { site: 'Asia/Ho_Chi_Minh', effective: 'Asia/Ho_Chi_Minh' },
          day: { date: '2026-12-02' },
          workload: { active: summaryCards.active_cycles_now, contact_records: 54, unattempted: summaryCards.uncontacted_active_cycles_now, attempted: 11, connected: 4 },
          callbacks: { open: 5, overdue: 2, today: 2 },
          bottlenecks: { on_hold: 7, active_assignees: 2, assignees_with_unattempted: 2, assignees_with_overdue: 1 },
          do_not_contact: 2,
          sla: { pending: 52, overdue: 1 },
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.get_cskh_overview') {
        if (failMarketingPrimary) {
          const err = new Error('Simulated marketing primary outage');
          err.status = 500;
          throw err;
        }
        return {
          allow_pii: Boolean(caps.pii),
          summary_cards: Object.fromEntries(Object.entries(summaryCards).map(([k, v]) => [k, { value: v }])),
          cycle_conversion: { total_cycles_opened: summaryCards.cycles_opened_in_period, placed_count: 0, cycles_reached_gt7d: 0, still_in_progress_cycles: summaryCards.active_cycles_now },
          per_cskh_rows: perStaffRows,
          by_source_rows: [{ source_group: 'facebook_ads', cycles_opened: 10, interviews_scheduled: 0, placements: 0, milestones_gt7d: 0 }],
          upcoming_interviews: [],
          workday_monitoring_list: [],
          recent_contact_logs: bodCheck
            ? [
                { row_index: 1, worker_code: null, lead: null, work_item: null, attempt_id: null, worker_name: null, primary_phone: null, attempt_note: null, attributed_user: 'staff.a@mock.local', worker_stage: 'consulting' },
                { row_index: 2, worker_code: null, lead: null, work_item: null, attempt_id: null, worker_name: null, primary_phone: null, attempt_note: null, attributed_user: 'staff.a@mock.local', worker_stage: 'new_contact' },
              ]
            : [],
        };
      }
      if (ep === 'crm_cskh.api.worker_marketing_ui.marketing_overview') {
        if (failMarketingFallback === 'throw') {
          const err = new Error('Simulated marketing fallback outage');
          err.status = 500;
          throw err;
        }
        if (failMarketingFallback === 'invalid') {
          return {};
        }
        return {
          allow_pii: Boolean(caps.pii),
          current_stock: { active_cycles: summaryCards.active_cycles_now, uncontacted_cycles: summaryCards.uncontacted_active_cycles_now, due_overdue_tasks: summaryCards.tasks_overdue_now || 0 },
          in_period: { cycles_opened_in_period: summaryCards.cycles_opened_in_period, distinct_workers_contacted: summaryCards.distinct_workers_contacted_in_period || 0, recorded_attempts: summaryCards.contact_logs_in_period || 0 },
          cohort_retention: { total_placed_n: 0 },
          per_staff: (perStaffRows || []).map(r => ({ user: r.staff_user, full_name: r.staff_name || r.staff_user, active_cycles: r.active_cycles_now, uncontacted_cycles: r.uncontacted_active_cycles_now || 0, cycles_opened: r.cycles_opened_in_period || 0, recorded_attempts: r.contact_logs_in_period || 0 })),
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.get_marketing_drilldown') {
        return {
          allow_pii: Boolean(caps.pii),
          total: 2,
          page: 1,
          page_size: 20,
          items: bodCheck
            ? [
                { row_index: 1, worker_code: null, lead: null, work_item: null, attempt_id: null, worker_stage: 'consulting', cycle_source_group: 'facebook_ads', confirmed_workdays: 0 },
                { row_index: 2, worker_code: null, lead: null, work_item: null, attempt_id: null, worker_stage: 'new_contact', cycle_source_group: 'tiktok_ads', confirmed_workdays: 0 },
              ]
            : [],
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.get_placement_cohort_report') {
        return { cohort_totals: { N: 0, A: 0, B: 0, C: 0, D: 0, reconciled: true }, rates: {}, per_cskh_cohort_rows: [] };
      }
      return null;
    },
  };

  const documentObj = {
    hidden: false,
    body: root,
    getElementById: (id) => byId[id] || null,
    createElement: (t) => makeNode(t),
    createElementNS: (_ns, t) => makeNode(t),
    addEventListener: () => {},
  };
  const windowObj = {
    location: { href: 'http://worker-care-e2e.localhost/cskh', pathname: '/cskh', search: '' },
    history: { replaceState: () => {} },
    setInterval: () => 1,
    addEventListener: () => {},
  };
  vm.runInNewContext(overviewJs, {
    window: windowObj,
    document: documentObj,
    URL,
    URLSearchParams,
    cskh,
    Promise,
    Date,
    Math,
    Number,
    String,
    Boolean,
    Object,
    Array,
  });
  await new Promise(r => setTimeout(r, 30));
  return {
    byId,
    root,
    getWorkerOverview200Count: () => workerOverview200Count,
    setFail: (v) => { failMode = v; },
    setMarketingFail: (p, fb) => { failMarketingPrimary = p; failMarketingFallback = fb; },
  };
}

(async () => {
  // 1. Staff desktop (DNC-filtered v6 numbers: 57 active, 46 uncontacted) + Marketing-only refresh failure + Full refresh failure
  const st = await runScenario({
    caps: { pii: true, staff: true },
    failInitial: false,
    summaryCards: { active_cycles_now: 57, uncontacted_active_cycles_now: 46, cycles_opened_in_period: 60, distinct_workers_contacted_in_period: 11, contact_logs_in_period: 11, tasks_overdue_now: 2 },
    perStaffRows: [{ staff_user: 'staff.a@mock.local', staff_name: 'Staff A', active_cycles_now: 57, uncontacted_active_cycles_now: 46, cycles_opened_in_period: 60, contact_logs_in_period: 11, tasks_overdue_now: 2 }],
  });
  const kpiCards = st.byId['care-accept-summary'].findAll(n => n.classList.contains('mkt-kpi-card'));
  const staffTrs = st.byId['care-accept-staff'].findAll(n => n.getAttribute('data-staff-user') !== null);
  const prevSummaryText = st.byId['care-accept-summary'].innerText;
  const prevStaffText = st.byId['care-accept-staff'].innerText;

  // 1a. Marketing-only refresh failure (Worker Overview returns 200, primary throws 500, fallback returns invalid `{}`)
  const woBeforeMktFail = st.getWorkerOverview200Count();
  st.setMarketingFail(true, 'invalid');
  await st.byId['care-refresh'].click();
  await new Promise(r => setTimeout(r, 20));
  const mktOnlyRefreshWo200 = st.getWorkerOverview200Count() === woBeforeMktFail + 1;
  const mktOnlyStaleAttr = st.byId['care-data'].getAttribute('data-stale');
  const mktOnlyStatusClass = st.byId['care-status'].className;
  const mktOnlyRetained = (
    st.byId['care-accept-summary'].innerText === prevSummaryText &&
    st.byId['care-accept-staff'].innerText === prevStaffText &&
    prevSummaryText.includes('Đang chăm: 57') &&
    prevSummaryText.includes('Tồn mới: 46')
  );

  // Recover cleanly, then test full outage refresh
  st.setMarketingFail(false, false);
  await st.byId['care-refresh'].click();
  await new Promise(r => setTimeout(r, 20));
  st.setFail(true);
  await st.byId['care-refresh'].click();
  await new Promise(r => setTimeout(r, 20));

  // 2. Initial load failure: both full outage AND Marketing-only outage (Worker Overview returns 200)
  const initErr = await runScenario({
    caps: { pii: true, staff: true },
    failInitial: true,
    summaryCards: { active_cycles_now: 57 },
    perStaffRows: [],
  });
  const initErrCards = initErr.byId['care-accept-summary'].findAll(n => n.classList.contains('mkt-kpi-card'));

  const mktOnlyInitErr = await runScenario({
    caps: { pii: true, staff: true },
    failInitial: false,
    failMarketingInitial: true,
    fallbackModeInitial: 'throw',
    summaryCards: { active_cycles_now: 57 },
    perStaffRows: [],
  });
  const mktOnlyInitCards = mktOnlyInitErr.byId['care-accept-summary'].findAll(n => n.classList.contains('mkt-kpi-card'));

  // 2b. Primary Marketing fails, but fallback `worker_marketing_ui.marketing_overview` returns valid data -> succeeds!
  const fbOk = await runScenario({
    caps: { pii: true, staff: true },
    failInitial: false,
    failMarketingInitial: true,
    fallbackModeInitial: false,
    summaryCards: { active_cycles_now: 57, uncontacted_active_cycles_now: 46, cycles_opened_in_period: 60, distinct_workers_contacted_in_period: 11, contact_logs_in_period: 11, tasks_overdue_now: 2 },
    perStaffRows: [{ staff_user: 'staff.a@mock.local', staff_name: 'Staff A', active_cycles_now: 57, uncontacted_active_cycles_now: 46, cycles_opened_in_period: 60 }],
  });

  // 3. Leader scope (Team A: staff.a + staff.b, no staff.c, legacy bottlenecks hidden, DNC-filtered 66)
  const ld = await runScenario({
    caps: { pii: true, leader: true },
    failInitial: false,
    summaryCards: { active_cycles_now: 66, uncontacted_active_cycles_now: 52, cycles_opened_in_period: 69, distinct_workers_contacted_in_period: 13, contact_logs_in_period: 13, tasks_overdue_now: 2 },
    perStaffRows: [
      { staff_user: 'staff.a@mock.local', active_cycles_now: 57 },
      { staff_user: 'staff.b@mock.local', active_cycles_now: 9 },
    ],
  });
  const ldUsers = ld.byId['care-accept-staff'].findAll(n => n.getAttribute('data-staff-user') !== null).map(n => n.getAttribute('data-staff-user'));

  // 4. BOD 0-PII banner, redacted null worker_code/work_item/lead, drilldown anonymous `#1, #2`
  const bod = await runScenario({
    caps: { pii: false, bod: true },
    failInitial: false,
    bodCheck: true,
    summaryCards: { active_cycles_now: 71, uncontacted_active_cycles_now: 57, cycles_opened_in_period: 74, distinct_workers_contacted_in_period: 13, contact_logs_in_period: 13, tasks_overdue_now: 2 },
    perStaffRows: [
      { staff_user: 'staff.a@mock.local', active_cycles_now: 57 },
      { staff_user: 'staff.b@mock.local', active_cycles_now: 9 },
      { staff_user: 'staff.c@mock.local', active_cycles_now: 5 },
    ],
  });
  const bodCards = bod.byId['care-accept-summary'].findAll(n => n.classList.contains('mkt-kpi-card'));
  await bodCards[1].click();
  await new Promise(r => setTimeout(r, 20));
  const bodDrillRows = bod.byId['mkt-drilldown-card'].findAll(n => n.tagName === 'TR');
  const bodFullText = bod.root.innerText;

  console.log(JSON.stringify({
    staffKpiCount: kpiCards.length,
    staffUsers: staffTrs.map(n => n.getAttribute('data-staff-user')),
    staffLegacyMetricsHidden: st.byId['care-metrics'].hidden,
    staffLegacyBottlenecksHidden: st.byId['care-bottlenecks-card'].hidden,
    mktOnlyRefreshWo200,
    mktOnlyStaleAttr,
    mktOnlyStatusClass,
    mktOnlyRetained,
    staleAttr: st.byId['care-data'].getAttribute('data-stale'),
    staleStatusClass: st.byId['care-status'].className,
    staleRetainedSummary: st.byId['care-accept-summary'].innerText === prevSummaryText && prevSummaryText.includes('Đang chăm: 57'),
    initErrDataHidden: initErr.byId['care-data'].hidden,
    initErrKpiCount: initErrCards.length,
    initErrStatusClass: initErr.byId['care-status'].className,
    mktOnlyInitWo200: mktOnlyInitErr.getWorkerOverview200Count() === 1,
    mktOnlyInitDataHidden: mktOnlyInitErr.byId['care-data'].hidden,
    mktOnlyInitKpiCount: mktOnlyInitCards.length,
    mktOnlyInitStatusClass: mktOnlyInitErr.byId['care-status'].className,
    fbOkVisible: !fbOk.byId['care-data'].hidden && fbOk.byId['care-accept-summary'].innerText.includes('Đang chăm: 57'),
    leaderUsers: ldUsers,
    leaderLegacyBottlenecksHidden: ld.byId['care-bottlenecks-card'].hidden,
    leaderSummaryHas66: ld.byId['care-accept-summary'].innerText.includes('Đang chăm: 66'),
    bodBannerVisible: !bod.byId['care-bod-banner'].hidden,
    bodSummaryHas71: bod.byId['care-accept-summary'].innerText.includes('Đang chăm: 71'),
    bodDrillHasAnonIndices: bodDrillRows.length === 3 && bod.byId['mkt-drilldown-card'].innerText.includes('#1') && bod.byId['mkt-drilldown-card'].innerText.includes('#2'),
    bodZeroWkrOrLeadIds: !bodFullText.includes('WKR-') && !bodFullText.includes('CRM-LEAD-') && !bodFullText.includes('WI-'),
  }));
})().catch(e => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", node_script, str(overview_js_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        res = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(res["staffKpiCount"], 6)
        self.assertEqual(res["staffUsers"], ["staff.a@mock.local"])
        self.assertTrue(res["staffLegacyMetricsHidden"])
        self.assertTrue(res["staffLegacyBottlenecksHidden"])
        self.assertTrue(res["mktOnlyRefreshWo200"])
        self.assertEqual(res["mktOnlyStaleAttr"], "1")
        self.assertIn("is-error", res["mktOnlyStatusClass"])
        self.assertTrue(res["mktOnlyRetained"])
        self.assertEqual(res["staleAttr"], "1")
        self.assertIn("is-error", res["staleStatusClass"])
        self.assertTrue(res["staleRetainedSummary"])
        self.assertTrue(res["initErrDataHidden"])
        self.assertEqual(res["initErrKpiCount"], 0)
        self.assertIn("is-error", res["initErrStatusClass"])
        self.assertTrue(res["mktOnlyInitWo200"])
        self.assertTrue(res["mktOnlyInitDataHidden"])
        self.assertEqual(res["mktOnlyInitKpiCount"], 0)
        self.assertIn("is-error", res["mktOnlyInitStatusClass"])
        self.assertTrue(res["fbOkVisible"])
        self.assertEqual(
            res["leaderUsers"], ["staff.a@mock.local", "staff.b@mock.local"]
        )
        self.assertTrue(res["leaderLegacyBottlenecksHidden"])
        self.assertTrue(res["leaderSummaryHas66"])
        self.assertTrue(res["bodBannerVisible"])
        self.assertTrue(res["bodSummaryHas71"])
        self.assertTrue(res["bodDrillHasAnonIndices"])
        self.assertTrue(res["bodZeroWkrOrLeadIds"])

    def test_v6_sql_reconcile_script_separates_dnc_from_raw_phase_b_counts(self):
        """F-P4-WC-DOM-02: Execute `V6_SQL_RECONCILE_PY` query logic on DNC fixture and verify exact separation from Phase B raw counts."""
        verifier_path = (
            Path(__file__).resolve().parent / "verify_worker_care_integration.py"
        )
        spec_v = importlib.util.spec_from_file_location(
            "verify_worker_care_integration", verifier_path
        )
        mod_v = importlib.util.module_from_spec(spec_v)
        assert spec_v.loader is not None
        spec_v.loader.exec_module(mod_v)
        self.assertIn(
            "COALESCE(l.cskh_do_not_contact, 0) = 0", mod_v.V6_SQL_RECONCILE_PY
        )
        self.assertIn("dnc_excluded_active_cycles", mod_v.V6_SQL_RECONCILE_PY)

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE `tabCRM Lead` (
                name TEXT PRIMARY KEY,
                cskh_do_not_contact INT DEFAULT 0
            );
            CREATE TABLE `tabCSKH Work Item` (
                name TEXT PRIMARY KEY,
                lead TEXT NOT NULL,
                status TEXT NOT NULL,
                assigned_to TEXT,
                assigned_at TEXT,
                owner_at_close TEXT,
                closed_by TEXT,
                creation TEXT,
                attempt_count INT DEFAULT 0
            );
            CREATE TABLE `tabCSKH Contact Attempt` (
                name TEXT PRIMARY KEY,
                work_item TEXT NOT NULL,
                performed_by TEXT,
                occurred_at TEXT,
                contact_attempt_snapshot INT DEFAULT 1,
                connected_snapshot INT DEFAULT 0
            );
            CREATE TABLE `tabCRM Task` (
                name TEXT PRIMARY KEY,
                cskh_work_item TEXT,
                cskh_is_followup INT DEFAULT 1,
                assigned_to TEXT,
                status TEXT,
                due_date TEXT
            );
        """)
        # Seed 55 Leads for staff.a (Leads 1 and 26 are DNC; Lead 1 has 2 active WIs -> 3 DNC active unattempted WIs)
        for idx in range(1, 56):
            lid = f"CRM-LEAD-2026-{idx:05d}"
            dnc = 1 if idx in (1, 26) else 0
            conn.execute("INSERT INTO `tabCRM Lead` VALUES (?, ?)", (lid, dnc))
            att_cnt = 1 if 11 <= idx <= 21 else 0
            # Reassign WI #7 (idx == 7) to staff.b
            owner = "staff.b@mock.local" if idx == 7 else "staff.a@mock.local"
            conn.execute(
                "INSERT INTO `tabCSKH Work Item` VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    f"WI-A1-{idx:02d}",
                    lid,
                    "assigned",
                    owner,
                    "2026-12-01 09:00:00",
                    None,
                    None,
                    "2026-12-01 09:00:00",
                    att_cnt,
                ),
            )
            if idx <= 6:
                conn.execute(
                    "INSERT INTO `tabCSKH Work Item` VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        f"WI-A2-{idx:02d}",
                        lid,
                        "assigned",
                        "staff.a@mock.local",
                        "2026-12-01 09:00:00",
                        None,
                        None,
                        "2026-12-01 09:00:00",
                        0,
                    ),
                )
        for idx in range(1, 9):
            lid = f"CRM-LEAD-B-{idx:02d}"
            conn.execute("INSERT INTO `tabCRM Lead` VALUES (?, 0)", (lid,))
            conn.execute(
                "INSERT INTO `tabCSKH Work Item` VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    f"WI-B1-{idx:02d}",
                    lid,
                    "assigned",
                    "staff.b@mock.local",
                    "2026-12-01 09:00:00",
                    None,
                    None,
                    "2026-12-01 09:00:00",
                    1 if idx == 1 else 0,
                ),
            )
        for idx in range(1, 6):
            lid = f"CRM-LEAD-C-{idx:02d}"
            conn.execute("INSERT INTO `tabCRM Lead` VALUES (?, 0)", (lid,))
            conn.execute(
                "INSERT INTO `tabCSKH Work Item` VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    f"WI-C1-{idx:02d}",
                    lid,
                    "assigned",
                    "staff.c@mock.local",
                    "2026-12-01 09:00:00",
                    None,
                    None,
                    "2026-12-01 09:00:00",
                    0,
                ),
            )

        raw_staff_a = conn.execute(
            "SELECT COUNT(*) AS active, SUM(CASE WHEN attempt_count = 0 THEN 1 ELSE 0 END) AS unattempted FROM `tabCSKH Work Item` WHERE assigned_to = 'staff.a@mock.local'"
        ).fetchone()
        v6_staff_a = conn.execute(
            """SELECT SUM(CASE WHEN COALESCE(l.cskh_do_not_contact, 0) = 0 THEN 1 ELSE 0 END) AS active_now,
                      SUM(CASE WHEN COALESCE(l.cskh_do_not_contact, 0) = 0 AND COALESCE(wi.attempt_count, 0) = 0 THEN 1 ELSE 0 END) AS uncontacted_now,
                      SUM(CASE WHEN COALESCE(l.cskh_do_not_contact, 0) = 1 THEN 1 ELSE 0 END) AS dnc_excl
               FROM `tabCSKH Work Item` wi
               LEFT JOIN `tabCRM Lead` l ON l.name = wi.lead
               WHERE wi.assigned_to = 'staff.a@mock.local'"""
        ).fetchone()
        self.assertEqual(raw_staff_a["active"], 60)
        self.assertEqual(raw_staff_a["unattempted"], 49)
        self.assertEqual(v6_staff_a["active_now"], 57)
        self.assertEqual(v6_staff_a["uncontacted_now"], 46)
        self.assertEqual(v6_staff_a["dnc_excl"], 3)

    def test_f_p4_wc_taskid_01_field_and_link_checks_accept_dates_counts_and_reject_task_leaks(
        self,
    ):
        """F-P4-WC-TASKID-01: Phase B & Phase C verify BOD zero-leak via structured fields/links, accepting valid dates & counts."""
        import copy

        verifier_path = (
            Path(__file__).resolve().parent / "verify_worker_care_integration.py"
        )
        spec_v = importlib.util.spec_from_file_location(
            "verify_worker_care_integration", verifier_path
        )
        mod_v = importlib.util.module_from_spec(spec_v)
        assert spec_v.loader is not None
        spec_v.loader.exec_module(mod_v)

        forbidden_tokens = (
            "CRM-LEAD-",
            "WKR-",
            "09170010",
            "+849170010",
            "a1b2c3d4e5",
            "Công nhân Đặc Biệt",
            "Người lao động Mẫu",
            "/cskh/work-item",
        )

        # 1. Valid BOD payload & DOM with autoincrement `sample_task_id == "3"` and matching dates/counts MUST PASS
        valid_payload = {
            "overview": {
                "allow_pii": False,
                "as_of": "2026-12-03 03:17:03",
                "filters": {"date_from": "2026-11-04", "date_to": "2026-12-03"},
                "summary_cards": {
                    "active_cycles_now": {"value": 71},
                    "uncontacted_active_cycles_now": {"value": 57},
                    "contact_logs_in_period": {"value": 13},
                    "tasks_overdue_now": {"value": 3},
                },
                "per_cskh_rows": [
                    {
                        "staff_user": "staff.a@mock.local",
                        "active_cycles_now": 57,
                        "tasks_overdue_now": 3,
                    }
                ],
                "recent_contact_logs": [
                    {
                        "row_index": 1,
                        "worker_code": None,
                        "lead": None,
                        "work_item": None,
                        "attempt_id": None,
                        "task_id": None,
                        "worker_name": None,
                        "primary_phone": None,
                        "occurred_at": "2026-12-03 02:30:03",
                    },
                    {
                        "row_index": 3,
                        "worker_code": None,
                        "lead": None,
                        "work_item": None,
                        "attempt_id": None,
                        "task_id": None,
                        "worker_name": None,
                        "primary_phone": None,
                        "occurred_at": "2026-12-03 03:00:00",
                    },
                ],
            },
            "drilldowns": {
                "tasks_overdue_now": {
                    "allow_pii": False,
                    "total": 3,
                    "items": [
                        {
                            "row_index": 1,
                            "worker_code": None,
                            "lead": None,
                            "work_item": None,
                            "attempt_id": None,
                            "task_id": None,
                            "due_date": "2026-12-02 01:03:00",
                            "task_status": "Todo",
                            "confirmed_workdays": 0,
                        },
                        {
                            "row_index": 3,
                            "worker_code": None,
                            "lead": None,
                            "work_item": None,
                            "attempt_id": None,
                            "task_id": None,
                            "due_date": "2026-12-03 00:03:00",
                            "task_status": "Todo",
                            "confirmed_workdays": 3,
                        },
                    ],
                }
            },
        }
        mod_v.assert_bod_v6_payload_zero_task_and_record_leaks(
            valid_payload,
            sample_task_id="3",
            forbidden_tokens=forbidden_tokens,
        )

        valid_dom_text = (
            "Ngày lịch: 03/12/2026 · Cập nhật: 2026-12-03 10:17:03 · "
            "Đang chăm: 71 · Lượt chăm sóc: 13 · Trễ hẹn: 3 · #1 · #2 · #3 · 3 ngày công"
        )
        valid_overview_html = (
            '<div id="care-acceptance-card">'
            '<svg viewBox="0 0 640 250"><line stroke-dasharray="3 3" x1="42" y1="205"></line></svg>'
            '<table><tbody><tr><td class="cskh-mono">#1</td><td>3 ngày công</td></tr>'
            '<tr><td class="cskh-mono">#3</td><td>2026-12-03</td></tr></tbody></table>'
            '<a href="/cskh/sla-operations">Xem báo cáo SLA</a>'
            '<a href="/cskh/progress">Xem tiến độ</a>'
            "</div>"
        )
        valid_hrefs = ["/cskh", "/cskh/sla-operations", "/cskh/progress"]
        valid_attrs = [
            {
                "tag": "a",
                "attr": "href",
                "value": "/cskh/sla-operations",
                "isNav": True,
            },
            {"tag": "a", "attr": "href", "value": "/cskh/progress", "isNav": True},
        ]
        mod_v.assert_bod_dom_zero_task_and_record_leaks(
            dom_text=valid_dom_text,
            overview_html=valid_overview_html,
            hrefs=valid_hrefs,
            nav_and_data_attrs=valid_attrs,
            sample_task_id="3",
            forbidden_tokens=forbidden_tokens,
        )

        # 2. Phase B MUST detect any `task_id` / callback-task field or task route leaked to BOD
        for field_name, leaked_val in (
            ("task_id", "3"),
            ("task_id", 3),
            ("open_callback_task", "3"),
            ("callback_task", "3"),
            ("followup_task", "TASK-99"),
        ):
            bad_payload = copy.deepcopy(valid_payload)
            bad_payload["drilldowns"]["tasks_overdue_now"]["items"][0][field_name] = (
                leaked_val
            )
            with self.assertRaises(
                AssertionError, msg=f"Missed {field_name}={leaked_val!r}"
            ):
                mod_v.assert_bod_v6_payload_zero_task_and_record_leaks(
                    bad_payload,
                    sample_task_id="3",
                    forbidden_tokens=forbidden_tokens,
                )

        for leaked_link in (
            "/crm/tasks/3",
            "/crm/tasks",
            "/app/crm-task/3",
            "/app/todo/3",
            "/cskh/callbacks?task_id=3",
            "/cskh?callback_task=3",
        ):
            bad_link_payload = copy.deepcopy(valid_payload)
            bad_link_payload["drilldowns"]["tasks_overdue_now"]["items"][0][
                "action_url"
            ] = leaked_link
            with self.assertRaises(
                AssertionError, msg=f"Missed payload link {leaked_link!r}"
            ):
                mod_v.assert_bod_v6_payload_zero_task_and_record_leaks(
                    bad_link_payload,
                    sample_task_id="3",
                    forbidden_tokens=forbidden_tokens,
                )

        # 3. Phase C MUST detect any task link, query param, or data-task attribute leaked in BOD DOM
        for bad_href in (
            "/crm/tasks/3",
            "/crm/tasks",
            "http://worker-care-e2e.localhost:18080/crm/tasks/3",
            "/app/crm-task/3",
            "/app/todo/3",
            "/cskh/callbacks",
            "/cskh?task_id=3",
        ):
            with self.assertRaises(AssertionError, msg=f"Missed DOM href {bad_href!r}"):
                mod_v.assert_bod_dom_zero_task_and_record_leaks(
                    dom_text=valid_dom_text,
                    overview_html=valid_overview_html,
                    hrefs=[*valid_hrefs, bad_href],
                    nav_and_data_attrs=valid_attrs,
                    sample_task_id="3",
                    forbidden_tokens=forbidden_tokens,
                )

        with self.assertRaises(AssertionError):
            mod_v.assert_bod_dom_zero_task_and_record_leaks(
                dom_text=valid_dom_text,
                overview_html=valid_overview_html,
                hrefs=valid_hrefs,
                nav_and_data_attrs=[
                    *valid_attrs,
                    {
                        "tag": "tr",
                        "attr": "data-task-id",
                        "value": "3",
                        "isNav": False,
                    },
                ],
                sample_task_id="3",
                forbidden_tokens=forbidden_tokens,
            )

        with self.assertRaises(AssertionError):
            mod_v.assert_bod_dom_zero_task_and_record_leaks(
                dom_text=valid_dom_text,
                overview_html=valid_overview_html
                + '<tr data-task-id="3"><td>#3</td></tr>',
                hrefs=valid_hrefs,
                nav_and_data_attrs=valid_attrs,
                sample_task_id="3",
                forbidden_tokens=forbidden_tokens,
            )

        with self.assertRaises(AssertionError):
            mod_v.assert_bod_dom_zero_task_and_record_leaks(
                dom_text=valid_dom_text,
                overview_html=valid_overview_html,
                hrefs=valid_hrefs,
                nav_and_data_attrs=[
                    *valid_attrs,
                    {
                        "tag": "button",
                        "attr": "onclick",
                        "value": "window.location.href='/crm/tasks/3'",
                        "isNav": True,
                    },
                ],
                sample_task_id="3",
                forbidden_tokens=forbidden_tokens,
            )

        # 4. Guardrail: short numeric tokens (`"3"`, `"0917"`) are rejected as substring probes
        for bad_numeric_tok in ("3", "0917"):
            with self.assertRaises(AssertionError):
                mod_v.assert_bod_v6_payload_zero_task_and_record_leaks(
                    valid_payload,
                    sample_task_id="3",
                    forbidden_tokens=(*forbidden_tokens, bad_numeric_tok),
                )


if __name__ == "__main__":
    unittest.main()
