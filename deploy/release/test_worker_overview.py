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


if __name__ == "__main__":
    unittest.main()
