#!/usr/bin/env python3
"""Pure-Python regression tests for BG-01/BG-02 worklist query & BG-03 streaming KPI parity.

Verifies without requiring a live Frappe/Docker stack:
  1. `p2_permissions.{staff,leader}_authorized_work_item_sql` branch pruning (`include_active` /
     `include_closed`) preserves backward-compatible defaults while eliminating impossible `OR`
     disjuncts and correlated subqueries on active worklist queries.
  2. `read_model.list_work_items` eliminates uncached `frappe.db.has_column`/`table_exists` calls,
     drops the no-op `tabCSKH Campaign` join from `COUNT(*)`, uses deferred-join pagination, and
     enforces identical RBAC (Staff, Leader, unbounded Leader, Admin, BOD/Guest Forbidden, L-23/SEC2-07
     closed-item revocation) and filter/sort results.
  3. `calendar.WorkingCalendarSpec` cached hashing and `business_minutes_between` exact microsecond
     arithmetic across overnight shifts, holidays, clipping, and timezone offsets.
  4. `kpi_calculator.compute_period_snapshots` streaming single-pass accumulator matches the
     reference `load_period_raw_dataset` + `_aggregate_bucket` + `_build_trend_series` pipeline
     bit-for-bit across approved corrections (`correct`/`void`/`restore`/post-`as_of`), `A->B->A`
     multi-owner items, multi-team transfers (`employee` vs `employee_team`), DNC violations,
     `UNKNOWN_HISTORICAL`, QA enabled/disabled, `as_of < start_dt`, campaign/source filters, and
     yearly monthly-bucket trends.
"""

from __future__ import annotations

import ast
import json
import sqlite3
import sys
import types
import unittest
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_PKG_DIR = REPO_ROOT / "apps" / "crm_cskh"
APP_ROOT = APP_PKG_DIR / "crm_cskh"


class _AttrDict(dict):
    def __getattr__(self, key):
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key, val):
        self[key] = val


def _cint(val, default=0):
    try:
        return int(float(val))
    except Exception:
        return default


def _flt(val, default=0.0):
    try:
        return float(val)
    except Exception:
        return default


def _get_datetime(val=None):
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val
    if isinstance(val, date):
        return datetime(val.year, val.month, val.day)
    s = str(val).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")


def _getdate(val=None):
    if val is None:
        return date(2026, 10, 28)
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    return _get_datetime(val).date()


class _SQLiteFrappeDB:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.sql_log: list[str] = []
        self._table_cols: dict[str, set[str]] = {}
        self.after_commit = types.SimpleNamespace(add=lambda fn: None)
        self.after_rollback = types.SimpleNamespace(add=lambda fn: None)

    def refresh_schema(self) -> None:
        self._table_cols.clear()
        for (tname,) in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall():
            cols = {
                r[1]
                for r in self.conn.execute(f'PRAGMA table_info("{tname}")').fetchall()
            }
            self._table_cols[tname] = cols

    def table_exists(self, doctype: str) -> bool:
        return f"tab{doctype}" in self._table_cols

    def has_column(self, doctype: str, col: str) -> bool:
        return col in self._table_cols.get(f"tab{doctype}", set())

    def escape(self, val, percent: bool = True) -> str:
        if val is None:
            return "NULL"
        if isinstance(val, (int, float)):
            return str(val)
        return "'" + str(val).replace("'", "''") + "'"

    def _adapt_sql(self, query: str, values):
        q = query.replace("USE INDEX (idx_cskh_attempt_ownevt_occ)", "").replace(
            "binary `name`", "`name`"
        )
        if values is None:
            return q.replace("%%", "%"), ()
        if isinstance(values, (list, tuple)):
            out: list[str] = []
            i = 0
            n = len(q)
            while i < n:
                if q[i] == "%" and i + 1 < n:
                    nxt = q[i + 1]
                    if nxt == "s":
                        out.append("?")
                        i += 2
                        continue
                    if nxt == "%":
                        out.append("%")
                        i += 2
                        continue
                out.append(q[i])
                i += 1
            adapted = tuple(
                v.isoformat(sep=" ")
                if isinstance(v, datetime)
                else (v.isoformat() if isinstance(v, date) else v)
                for v in values
            )
            return "".join(out), adapted
        return q.replace("%%", "%"), (values,)

    def sql(self, query: str, values=None, as_dict: bool = False, pluck: bool = False):
        q_sql, params = self._adapt_sql(query, values)
        cur = self.conn.execute(q_sql, params)
        rows = cur.fetchall()
        self.sql_log.append(" ".join(q_sql.split()))
        if pluck:
            return [r[0] for r in rows]
        if as_dict:
            cols = [d[0] for d in cur.description] if cur.description else []
            return [_AttrDict(zip(cols, r)) for r in rows]
        return rows

    def get_all(
        self, doctype: str, filters=None, fields=None, order_by=None, limit=None
    ):
        tname = f"tab{doctype}"
        if tname not in self._table_cols:
            return []
        existing = self._table_cols[tname]
        cols = fields or ["name"]
        col_sql = ", ".join(
            f"`{c}`" if c in existing else f"NULL as `{c}`" for c in cols
        )
        clauses = ["1=1"]
        params: list = []
        if isinstance(filters, dict):
            for k, v in filters.items():
                if k not in existing:
                    continue
                if isinstance(v, list) and len(v) == 2 and v[0].lower() == "in":
                    if not v[1]:
                        return []
                    ph = ", ".join(["%s"] * len(v[1]))
                    clauses.append(f"`{k}` in ({ph})")
                    params.extend(v[1])
                else:
                    clauses.append(f"`{k}` = %s")
                    params.append(v)
        q = f"select {col_sql} from `{tname}` where " + " and ".join(clauses)
        if order_by:
            ob_parts = [
                p.strip()
                for p in order_by.split(",")
                if p.strip().split()[0].strip("`") in existing
            ]
            if ob_parts:
                q += " order by " + ", ".join(ob_parts)
        if limit:
            q += f" limit {int(limit)}"
        return self.sql(q, tuple(params), as_dict=True)

    def get_value(self, doctype: str, filters, fieldname="name", as_dict: bool = False):
        fdict = {"name": filters} if isinstance(filters, str) else (filters or {})
        fields = [fieldname] if isinstance(fieldname, str) else list(fieldname)
        rows = self.get_all(doctype, filters=fdict, fields=fields, limit=1)
        if not rows:
            return None
        if as_dict:
            return rows[0]
        if isinstance(fieldname, str):
            return rows[0][fieldname]
        return tuple(rows[0][f] for f in fields)

    def exists(self, doctype: str, filters=None):
        fdict = {"name": filters} if isinstance(filters, str) else (filters or {})
        rows = self.get_all(doctype, filters=fdict, fields=["name"], limit=1)
        return rows[0]["name"] if rows else None

    def commit(self) -> None:
        self.conn.commit()


def _install_frappe_shim(db: _SQLiteFrappeDB, roles_by_user: dict[str, list[str]]):
    frappe_mod = types.ModuleType("frappe")
    frappe_mod.__path__ = []
    frappe_utils = types.ModuleType("frappe.utils")
    frappe_model = types.ModuleType("frappe.model")
    frappe_model.__path__ = []
    frappe_model_doc = types.ModuleType("frappe.model.document")
    frappe_model_doc.Document = type("Document", (object,), {})
    frappe_custom = types.ModuleType("frappe.custom")
    frappe_custom.__path__ = []
    frappe_custom_dt = types.ModuleType("frappe.custom.doctype")
    frappe_custom_dt.__path__ = []
    frappe_custom_cf = types.ModuleType("frappe.custom.doctype.custom_field")
    frappe_custom_cf.__path__ = []
    frappe_custom_cf_mod = types.ModuleType(
        "frappe.custom.doctype.custom_field.custom_field"
    )
    frappe_custom_cf_mod.create_custom_fields = lambda *a, **kw: None
    frappe_exceptions = types.ModuleType("frappe.exceptions")
    frappe_exceptions.QueryDeadlockError = type("QueryDeadlockError", (Exception,), {})
    frappe_exceptions.QueryTimeoutError = type("QueryTimeoutError", (Exception,), {})
    frappe_exceptions.TimestampMismatchError = type(
        "TimestampMismatchError", (Exception,), {}
    )

    frappe_mod._dict = _AttrDict
    frappe_mod.db = db
    frappe_mod.get_all = db.get_all
    frappe_mod.local = types.SimpleNamespace(site="bg01-bg03-unit.localhost")
    frappe_mod.flags = types.SimpleNamespace(in_test=False)
    frappe_mod.session = types.SimpleNamespace(user="Administrator")
    frappe_mod.get_roles = lambda u=None: list(
        roles_by_user.get(u or frappe_mod.session.user, ["Sales User"])
    )
    frappe_mod.cache = types.SimpleNamespace(
        make_key=lambda k: k,
        get_value=lambda k: None,
        set_value=lambda k, v: None,
        hgetall=lambda k: {},
    )
    frappe_mod.ValidationError = type("ValidationError", (Exception,), {})
    frappe_mod.PermissionError = type("PermissionError", (Exception,), {})
    frappe_mod.DoesNotExistError = type("DoesNotExistError", (Exception,), {})
    frappe_mod.DuplicateEntryError = type("DuplicateEntryError", (Exception,), {})
    frappe_mod.throw = lambda msg, exc=None: (_ for _ in ()).throw(
        (exc or frappe_mod.ValidationError)(msg)
    )
    frappe_mod._ = lambda s: s
    frappe_mod.whitelist = lambda *a, **kw: (lambda fn: fn)

    frappe_utils.cint = _cint
    frappe_utils.flt = _flt
    frappe_utils.get_datetime = _get_datetime
    frappe_utils.getdate = _getdate
    frappe_utils.now_datetime = lambda: datetime(2026, 10, 28, 12, 0, 0)
    frappe_utils.get_system_timezone = lambda: "Asia/Ho_Chi_Minh"
    frappe_utils.add_days = lambda d, n: _getdate(d) + timedelta(days=int(n))
    frappe_utils.add_to_date = lambda d, **kw: _get_datetime(d) + timedelta(
        days=kw.get("days", 0),
        minutes=kw.get("minutes", 0),
        seconds=kw.get("seconds", 0),
    )
    frappe_utils.nowdate = lambda: "2026-10-28"
    frappe_mod.utils = frappe_utils

    sys.modules["frappe"] = frappe_mod
    sys.modules["frappe.utils"] = frappe_utils
    sys.modules["frappe.model"] = frappe_model
    sys.modules["frappe.model.document"] = frappe_model_doc
    sys.modules["frappe.custom"] = frappe_custom
    sys.modules["frappe.custom.doctype"] = frappe_custom_dt
    sys.modules["frappe.custom.doctype.custom_field"] = frappe_custom_cf
    sys.modules["frappe.custom.doctype.custom_field.custom_field"] = (
        frappe_custom_cf_mod
    )
    sys.modules["frappe.exceptions"] = frappe_exceptions
    return frappe_mod


def _seed_parity_sqlite():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE `tabUser` (name TEXT PRIMARY KEY, full_name TEXT, enabled INTEGER, time_zone TEXT, user_image TEXT);
        CREATE TABLE `tabHas Role` (name TEXT PRIMARY KEY, parent TEXT, parenttype TEXT, role TEXT);
        CREATE TABLE `tabCRM Sales Hierarchy` (name TEXT PRIMARY KEY, user TEXT, full_name TEXT, reports_to TEXT, is_group INTEGER, lft INTEGER, rgt INTEGER);
        CREATE TABLE `tabCSKH Team Membership History` (name TEXT PRIMARY KEY, user TEXT, team_node TEXT, team_name_snapshot TEXT, effective_from TEXT, effective_to TEXT, creation TEXT);
        CREATE TABLE `tabCSKH Policy` (name TEXT PRIMARY KEY, scope_type TEXT, team TEXT, campaign TEXT, enabled INTEGER, qa_enabled INTEGER, min_attempts_enabled INTEGER, min_exposure_business_minutes INTEGER, working_calendar TEXT, weight_first_attempt_sla INTEGER, weight_eligible_coverage INTEGER, weight_data_hygiene INTEGER, weight_followup_sla INTEGER, weight_qa_quality INTEGER, min_valid_score_weight INTEGER, min_eligible_events_for_score INTEGER, min_qa_sample_size INTEGER);
        CREATE TABLE `tabCSKH Outcome Code` (name TEXT PRIMARY KEY, code TEXT, requires_note INTEGER, is_conversion INTEGER, is_invalid_phone INTEGER);
        CREATE TABLE `tabCSKH Working Calendar` (name TEXT PRIMARY KEY, calendar_code TEXT, timezone TEXT, holiday_list TEXT, enabled INTEGER, is_default INTEGER);
        CREATE TABLE `tabCSKH Working Shift` (name TEXT PRIMARY KEY, parent TEXT, parenttype TEXT, idx INTEGER, workday TEXT, start_time TEXT, end_time TEXT, is_overnight INTEGER);
        CREATE TABLE `tabCRM Holiday List` (name TEXT PRIMARY KEY);
        CREATE TABLE `tabCRM Holiday` (name TEXT PRIMARY KEY, parent TEXT, parenttype TEXT, date TEXT);
        CREATE TABLE `tabCSKH Campaign` (name TEXT PRIMARY KEY, title TEXT, code TEXT, team_scope TEXT, conversion_outcome_codes TEXT, factory_name TEXT, industrial_zone TEXT, target_workdays INTEGER);
        CREATE TABLE `tabCRM Lead` (name TEXT PRIMARY KEY, lead_name TEXT, first_name TEXT, mobile_no TEXT, source TEXT, status TEXT, lead_owner TEXT, cskh_do_not_contact INTEGER, cskh_dnc_at TEXT, modified TEXT, cskh_birth_year INTEGER, cskh_gender TEXT, cskh_current_area TEXT, cskh_id_card_status TEXT, cskh_worker_tags TEXT, cskh_zalo_phone TEXT);
        CREATE TABLE `tabCSKH Work Item` (name TEXT PRIMARY KEY, creation TEXT, modified TEXT, lead TEXT, campaign TEXT, status TEXT, revision INTEGER, assigned_to TEXT, assigned_at TEXT, closed_by TEXT, owner_at_close TEXT, closed_at TEXT, last_activity_by TEXT, attempt_count INTEGER, connected_attempt_count INTEGER, first_attempt_at TEXT, last_attempt_at TEXT, last_outcome_code TEXT, last_outcome_label TEXT, last_connected_at TEXT, open_callback_task TEXT, next_action_due TEXT, worker_stage TEXT, source_type TEXT, target_factory TEXT, target_industrial_zone TEXT, interview_date TEXT, onboard_date TEXT, workdays_completed INTEGER, target_workdays INTEGER, last_workday_logged_on TEXT, completed_7d_at TEXT, legacy_7d_rule INTEGER);
        CREATE TABLE `tabCSKH Active Claim` (name TEXT PRIMARY KEY, lead TEXT, campaign TEXT, work_item TEXT);
        CREATE TABLE `tabCSKH Assignment History` (name TEXT PRIMARY KEY, work_item TEXT, action TEXT, to_user TEXT, event_at TEXT, ownership_start TEXT, ownership_end TEXT, creation TEXT, modified TEXT, team_at_assignment TEXT, attribution_status TEXT);
        CREATE TABLE `tabCSKH Contact Attempt` (name TEXT PRIMARY KEY, work_item TEXT, lead TEXT, campaign TEXT, ownership_event TEXT, owner_at_attempt TEXT, performed_by TEXT, occurred_at TEXT, recorded_at TEXT, channel TEXT, outcome_code TEXT, outcome_label_snapshot TEXT, outcome_group_snapshot TEXT, outcome_version_snapshot INTEGER, contact_attempt_snapshot INTEGER, connected_snapshot INTEGER, interested_snapshot INTEGER, terminal_snapshot INTEGER, dnc_snapshot INTEGER, conversion_snapshot INTEGER, invalid_phone_snapshot INTEGER, complete_fields INTEGER, note TEXT, call_log TEXT, callback_task TEXT, resolved_callback_task TEXT, verification_status TEXT, policy_name_snapshot TEXT, policy_version_snapshot INTEGER, creation TEXT, modified TEXT);
        CREATE TABLE `tabCSKH Attempt Correction` (name TEXT PRIMARY KEY, work_item TEXT, attempt TEXT, action TEXT, status TEXT, requested_by TEXT, requested_at TEXT, reason TEXT, original_snapshot_json TEXT, corrected_fields_json TEXT, reviewed_by TEXT, reviewed_at TEXT, review_note TEXT, creation TEXT, modified TEXT);
        CREATE TABLE `tabCSKH SLA Obligation` (name TEXT PRIMARY KEY, obligation_type TEXT, work_item TEXT, lead TEXT, campaign TEXT, interval_event TEXT, owner_user TEXT, team_at_obligation TEXT, attribution_status TEXT, followup_task TEXT, status TEXT, informational_only INTEGER, is_recovery_obligation INTEGER, reschedule_seq INTEGER, started_at TEXT, original_due_at TEXT, effective_due_at TEXT, is_paused INTEGER, paused_at TEXT, fulfilled_at TEXT, fulfilled_by_attempt TEXT, breached_at TEXT, closed_at TEXT, waived_by TEXT, waived_at TEXT, evaluation_anchor_at TEXT, modified TEXT);
        CREATE TABLE `tabCSKH QA Review` (name TEXT PRIMARY KEY, contact_attempt TEXT, work_item TEXT, campaign TEXT, reviewed_staff TEXT, team_at_review TEXT, reviewer TEXT, status TEXT, cohort_type TEXT, points_achieved REAL, max_points REAL, passed INTEGER, reviewed_at TEXT, modified TEXT);
        CREATE INDEX cskh_wi_status_owner_due_idx ON `tabCSKH Work Item` (status, assigned_to, next_action_due);
        CREATE INDEX cskh_wi_lead_idx ON `tabCSKH Work Item` (lead, status);
        CREATE INDEX cskh_ac_lead_idx ON `tabCSKH Active Claim` (lead);
        """
    )

    users = [
        ("Administrator", "Administrator", ["System Manager"]),
        ("admin.cskh@dev.local", "CSKH Admin", ["CSKH CRM Admin"]),
        ("bod.viewer@dev.local", "BOD Viewer", ["CSKH BOD Viewer"]),
        ("leader.t1@dev.local", "Leader T1", ["Sales Manager"]),
        ("leader.t2@dev.local", "Leader T2", ["Sales Manager"]),
        ("leader.nobound@dev.local", "Leader NoBound", ["Sales Manager"]),
        ("staff.a@dev.local", "Staff A", ["Sales User"]),
        ("staff.b@dev.local", "Staff B", ["Sales User"]),
        ("staff.moved@dev.local", "Staff Moved", ["Sales User"]),
        ("staff.nohist@dev.local", "Staff NoHist", ["Sales User"]),
    ]
    roles_by_user = {"Guest": ["Guest"]}
    for uname, fname, roles in users:
        roles_by_user[uname] = roles
        conn.execute(
            "INSERT INTO `tabUser` VALUES (?, ?, 1, 'Asia/Ho_Chi_Minh', NULL)",
            (uname, fname),
        )
        for r in roles:
            conn.execute(
                "INSERT INTO `tabHas Role` VALUES (?, ?, 'User', ?)",
                (f"HR-{uname}-{r}", uname, r),
            )

    conn.executemany(
        "INSERT INTO `tabCRM Sales Hierarchy` VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("TEAM-1", "leader.t1@dev.local", "Team One", None, 1, 1, 4),
            ("H-A", "staff.a@dev.local", "Staff A", "TEAM-1", 0, 2, 3),
            ("TEAM-2", "leader.t2@dev.local", "Team Two", None, 1, 5, 10),
            ("H-B", "staff.b@dev.local", "Staff B", "TEAM-2", 0, 6, 7),
            ("H-M", "staff.moved@dev.local", "Staff Moved", "TEAM-2", 0, 8, 9),
        ],
    )
    conn.executemany(
        "INSERT INTO `tabCSKH Team Membership History` VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "TMH-1",
                "staff.a@dev.local",
                "TEAM-1",
                "Team One",
                "2026-01-01 00:00:00",
                None,
                "2026-01-01 00:00:00",
            ),
            (
                "TMH-2",
                "staff.b@dev.local",
                "TEAM-2",
                "Team Two",
                "2026-01-01 00:00:00",
                None,
                "2026-01-01 00:00:00",
            ),
            (
                "TMH-3",
                "staff.moved@dev.local",
                "TEAM-1",
                "Team One",
                "2026-01-01 00:00:00",
                "2026-10-15 00:00:00",
                "2026-01-01 00:00:00",
            ),
            (
                "TMH-4",
                "staff.moved@dev.local",
                "TEAM-2",
                "Team Two",
                "2026-10-15 00:00:00",
                None,
                "2026-10-15 00:00:00",
            ),
        ],
    )
    conn.executemany(
        "INSERT INTO `tabCSKH Campaign` VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "CAMP-1",
                "Campaign One",
                "C1",
                None,
                "special_conv",
                "Factory A",
                "IZ A",
                8,
            ),
            (
                "CAMP-PRIV-T2",
                "Private T2",
                "C2",
                "TEAM-2",
                None,
                "Factory B",
                "IZ B",
                10,
            ),
        ],
    )
    conn.execute(
        "INSERT INTO `tabCSKH Policy` VALUES ('GLOBAL-DEFAULT','Global',NULL,NULL,1,0,1,60,'VN-OFFICE-DEFAULT',25,20,20,20,15,60,1,2)"
    )
    conn.executemany(
        "INSERT INTO `tabCSKH Outcome Code` VALUES (?, ?, ?, ?, ?)",
        [
            ("connected_interested", "connected_interested", 0, 0, 0),
            ("no_answer", "no_answer", 0, 0, 0),
            ("converted", "converted", 0, 1, 0),
            ("special_conv", "special_conv", 0, 0, 0),
            ("wrong_number", "wrong_number", 0, 0, 1),
            ("other", "other", 1, 0, 0),
            ("dnc_optout", "dnc_optout", 0, 0, 0),
        ],
    )
    conn.executemany(
        "INSERT INTO `tabCRM Lead` VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                "L-01",
                "Nguyen Van A",
                "A",
                "+84911111111",
                "Facebook",
                "Open",
                "staff.a@dev.local",
                0,
                None,
                "2026-10-01 08:00:00",
                1994,
                "Nam",
                "HN",
                "ok",
                "tag1",
                "0911111111",
            ),
            (
                "L-02",
                "Tran Thi B",
                "B",
                "+84922222222",
                "Zalo",
                "Open",
                "staff.b@dev.local",
                0,
                None,
                "2026-10-01 08:00:00",
                1996,
                "Nu",
                "BN",
                "ok",
                "",
                "",
            ),
            (
                "L-03",
                "DNC Lead",
                "C",
                "+84933333333",
                "Facebook",
                "Open",
                None,
                1,
                "2026-10-05 10:00:00",
                "2026-10-05 10:00:00",
                1990,
                "Nam",
                "HP",
                "ok",
                "",
                "",
            ),
            (
                "L-04",
                "Moved Lead",
                "D",
                "+84944444444",
                "TikTok",
                "Open",
                "staff.b@dev.local",
                0,
                None,
                "2026-10-10 08:00:00",
                1992,
                "Nam",
                "HN",
                "ok",
                "",
                "",
            ),
            (
                "L-05",
                "Closed Readable",
                "E",
                "+84955555555",
                "Facebook",
                "Open",
                None,
                0,
                None,
                "2026-10-10 08:00:00",
                1993,
                "Nu",
                "HN",
                "ok",
                "",
                "",
            ),
            (
                "L-06",
                "Closed Claimed",
                "F",
                "+84966666666",
                "Zalo",
                "Open",
                None,
                0,
                None,
                "2026-10-10 08:00:00",
                1991,
                "Nam",
                "HN",
                "ok",
                "",
                "",
            ),
            (
                "L-07",
                "Queued Lead",
                "G",
                "+84977777777",
                "Referral",
                "Open",
                None,
                0,
                None,
                "2026-10-10 08:00:00",
                1997,
                "Nu",
                "HN",
                "ok",
                "",
                "",
            ),
            (
                "L-08",
                "Unknown Hist",
                "H",
                "+84988888888",
                "Facebook",
                "Open",
                None,
                0,
                None,
                "2026-10-10 08:00:00",
                1998,
                "Nam",
                "HN",
                "ok",
                "",
                "",
            ),
            (
                "L-09",
                "MultiTeam Lead",
                "I",
                "+84999999999",
                "Zalo",
                "Open",
                "staff.moved@dev.local",
                0,
                None,
                "2026-10-10 08:00:00",
                1995,
                "Nam",
                "HN",
                "ok",
                "",
                "",
            ),
            (
                "L-10",
                "Unattr WI Lead",
                "J",
                "+84900000010",
                "Facebook",
                "Open",
                None,
                0,
                None,
                "2026-10-10 08:00:00",
                1995,
                "Nu",
                "HN",
                "ok",
                "",
                "",
            ),
        ],
    )
    conn.executemany(
        "INSERT INTO `tabCSKH Work Item` VALUES (" + ",".join(["?"] * 33) + ")",
        [
            (
                "WI-01",
                "2026-10-01 08:00:00",
                "2026-10-20 10:00:00",
                "L-01",
                "CAMP-1",
                "in_progress",
                3,
                "staff.a@dev.local",
                "2026-10-12 09:00:00",
                None,
                None,
                None,
                "staff.a@dev.local",
                4,
                2,
                "2026-10-02 08:20:00",
                "2026-10-20 10:00:00",
                "special_conv",
                "Special Conv",
                "2026-10-20 10:00:00",
                None,
                None,
                "consulting",
                "company_assigned",
                None,
                None,
                None,
                None,
                0,
                8,
                None,
                None,
                0,
            ),
            (
                "WI-02",
                "2026-10-02 08:00:00",
                "2026-10-20 10:00:00",
                "L-02",
                "CAMP-1",
                "on_hold",
                2,
                "staff.a@dev.local",
                "2026-10-02 08:00:00",
                None,
                None,
                None,
                "staff.a@dev.local",
                1,
                0,
                "2026-10-02 08:20:00",
                "2026-10-02 08:20:00",
                "no_answer",
                "No Answer",
                None,
                "CB-1",
                "2026-10-27 10:00:00",
                "consulting",
                "company_assigned",
                None,
                None,
                None,
                None,
                0,
                8,
                None,
                None,
                0,
            ),
            (
                "WI-03",
                "2026-10-04 08:00:00",
                "2026-10-06 10:00:00",
                "L-03",
                "CAMP-1",
                "assigned",
                1,
                "staff.a@dev.local",
                "2026-10-04 08:00:00",
                None,
                None,
                None,
                "staff.a@dev.local",
                2,
                0,
                "2026-10-05 10:00:00",
                "2026-10-06 10:00:00",
                "no_answer",
                "No Answer",
                None,
                None,
                None,
                "consulting",
                "company_assigned",
                None,
                None,
                None,
                None,
                0,
                8,
                None,
                None,
                0,
            ),
            (
                "WI-04",
                "2026-10-03 08:00:00",
                "2026-10-04 10:00:00",
                "L-04",
                "CAMP-1",
                "closed",
                2,
                None,
                "2026-10-03 08:00:00",
                "staff.a@dev.local",
                "staff.a@dev.local",
                "2026-10-04 10:00:00",
                "staff.a@dev.local",
                1,
                0,
                "2026-10-03 08:15:00",
                "2026-10-03 08:15:00",
                "wrong_number",
                "Wrong Number",
                None,
                None,
                None,
                "stopped",
                "company_assigned",
                None,
                None,
                None,
                None,
                0,
                8,
                None,
                None,
                0,
            ),
            (
                "WI-04B",
                "2026-10-10 08:00:00",
                "2026-10-10 09:00:00",
                "L-04",
                "CAMP-PRIV-T2",
                "assigned",
                1,
                "staff.b@dev.local",
                "2026-10-10 08:00:00",
                None,
                None,
                None,
                "staff.b@dev.local",
                0,
                0,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                "consulting",
                "company_assigned",
                None,
                None,
                None,
                None,
                0,
                8,
                None,
                None,
                0,
            ),
            (
                "WI-05",
                "2026-10-05 08:00:00",
                "2026-10-05 11:00:00",
                "L-05",
                "CAMP-1",
                "closed",
                2,
                None,
                "2026-10-05 08:00:00",
                "leader.t1@dev.local",
                "staff.a@dev.local",
                "2026-10-05 11:00:00",
                "staff.a@dev.local",
                1,
                1,
                "2026-10-05 08:10:00",
                "2026-10-05 08:10:00",
                "converted",
                "Converted",
                "2026-10-05 08:10:00",
                None,
                None,
                "completed_7_days",
                "company_assigned",
                None,
                None,
                None,
                None,
                8,
                8,
                None,
                None,
                0,
            ),
            (
                "WI-06",
                "2026-10-06 08:00:00",
                "2026-10-06 11:00:00",
                "L-06",
                "CAMP-1",
                "closed",
                2,
                None,
                "2026-10-06 08:00:00",
                "staff.a@dev.local",
                "staff.a@dev.local",
                "2026-10-06 11:00:00",
                "staff.a@dev.local",
                1,
                0,
                "2026-10-06 08:15:00",
                "2026-10-06 08:15:00",
                "no_answer",
                "No Answer",
                None,
                None,
                None,
                "stopped",
                "company_assigned",
                None,
                None,
                None,
                None,
                0,
                8,
                None,
                None,
                0,
            ),
            (
                "WI-07Q",
                "2026-10-07 08:00:00",
                "2026-10-07 08:00:00",
                "L-07",
                "CAMP-1",
                "queued",
                1,
                None,
                None,
                None,
                None,
                None,
                None,
                0,
                0,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                "consulting",
                "company_assigned",
                None,
                None,
                None,
                None,
                0,
                8,
                None,
                None,
                0,
            ),
            (
                "WI-08",
                "2026-10-08 08:00:00",
                "2026-10-08 10:00:00",
                "L-08",
                "CAMP-1",
                "on_hold",
                1,
                "staff.nohist@dev.local",
                "2026-10-08 08:00:00",
                None,
                None,
                None,
                "staff.nohist@dev.local",
                1,
                0,
                "2026-10-08 09:00:00",
                "2026-10-08 09:00:00",
                "other",
                "Other",
                None,
                "CB-2",
                "2026-10-28 16:00:00",
                "consulting",
                "company_assigned",
                None,
                None,
                None,
                None,
                0,
                8,
                None,
                None,
                0,
            ),
            (
                "WI-09",
                "2026-10-10 08:00:00",
                "2026-10-20 10:00:00",
                "L-09",
                "CAMP-1",
                "on_hold",
                1,
                "staff.moved@dev.local",
                "2026-10-20 08:00:00",
                None,
                None,
                None,
                "staff.moved@dev.local",
                2,
                1,
                "2026-10-10 08:20:00",
                "2026-10-20 08:20:00",
                "connected_interested",
                "Connected",
                "2026-10-20 08:20:00",
                "CB-3",
                "2026-10-30 10:00:00",
                "consulting",
                "company_assigned",
                None,
                None,
                None,
                None,
                0,
                8,
                None,
                None,
                0,
            ),
            (
                "WI-10",
                "2026-10-11 08:00:00",
                "2026-10-11 08:00:00",
                "L-10",
                "CAMP-1",
                "assigned",
                1,
                "leader.nobound@dev.local",
                "2026-10-11 08:00:00",
                None,
                None,
                None,
                None,
                0,
                0,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                "consulting",
                "company_assigned",
                None,
                None,
                None,
                None,
                0,
                8,
                None,
                None,
                0,
            ),
        ],
    )
    conn.execute(
        "INSERT INTO `tabCSKH Active Claim` VALUES ('AC-1', 'L-06', 'CAMP-PRIV-T2', 'WI-04B')"
    )
    conn.executemany(
        "INSERT INTO `tabCSKH Assignment History` VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                "AH-00",
                "WI-02",
                "assign",
                "staff.a@dev.local",
                "2026-09-25 09:00:00",
                "2026-09-25 09:00:00",
                None,
                "2026-09-25 09:00:00",
                "2026-09-25 09:00:00",
                "TEAM-1",
                "authoritative",
            ),
            (
                "AH-OLD",
                "WI-05",
                "assign",
                "staff.a@dev.local",
                "2026-09-28 17:00:00",
                "2026-09-28 17:00:00",
                "2026-09-29 10:00:00",
                "2026-09-28 17:00:00",
                "2026-09-29 10:00:00",
                "TEAM-1",
                "authoritative",
            ),
            (
                "AH-01A",
                "WI-01",
                "assign",
                "staff.a@dev.local",
                "2026-10-02 08:00:00",
                "2026-10-02 08:00:00",
                "2026-10-05 08:00:00",
                "2026-10-02 08:00:00",
                "2026-10-05 08:00:00",
                "TEAM-1",
                "authoritative",
            ),
            (
                "AH-01B",
                "WI-01",
                "reassign",
                "staff.b@dev.local",
                "2026-10-05 08:00:00",
                "2026-10-05 08:00:00",
                "2026-10-12 09:00:00",
                "2026-10-05 08:00:00",
                "2026-10-12 09:00:00",
                "TEAM-2",
                "authoritative",
            ),
            (
                "AH-01C",
                "WI-01",
                "reassign",
                "staff.a@dev.local",
                "2026-10-12 09:00:00",
                "2026-10-12 09:00:00",
                None,
                "2026-10-12 09:00:00",
                "2026-10-12 09:00:00",
                "TEAM-1",
                "authoritative",
            ),
            (
                "AH-03",
                "WI-03",
                "assign",
                "staff.a@dev.local",
                "2026-10-04 08:00:00",
                "2026-10-04 08:00:00",
                None,
                "2026-10-04 08:00:00",
                "2026-10-04 08:00:00",
                "TEAM-1",
                "authoritative",
            ),
            (
                "AH-04",
                "WI-04",
                "assign",
                "staff.a@dev.local",
                "2026-10-03 08:00:00",
                "2026-10-03 08:00:00",
                "2026-10-04 10:00:00",
                "2026-10-03 08:00:00",
                "2026-10-04 10:00:00",
                "TEAM-1",
                "authoritative",
            ),
            (
                "AH-04B",
                "WI-04B",
                "assign",
                "staff.b@dev.local",
                "2026-10-10 08:00:00",
                "2026-10-10 08:00:00",
                None,
                "2026-10-10 08:00:00",
                "2026-10-10 08:00:00",
                "TEAM-2",
                "authoritative",
            ),
            (
                "AH-05",
                "WI-05",
                "assign",
                "staff.a@dev.local",
                "2026-10-05 08:00:00",
                "2026-10-05 08:00:00",
                "2026-10-05 11:00:00",
                "2026-10-05 08:00:00",
                "2026-10-05 11:00:00",
                "TEAM-1",
                "authoritative",
            ),
            (
                "AH-08",
                "WI-08",
                "assign",
                "staff.nohist@dev.local",
                "2026-10-08 08:00:00",
                "2026-10-08 08:00:00",
                None,
                "2026-10-08 08:00:00",
                "2026-10-08 08:00:00",
                None,
                "unknown_historical",
            ),
            (
                "AH-09A",
                "WI-09",
                "assign",
                "staff.moved@dev.local",
                "2026-10-10 08:00:00",
                "2026-10-10 08:00:00",
                "2026-10-14 17:00:00",
                "2026-10-10 08:00:00",
                "2026-10-14 17:00:00",
                None,
                None,
            ),
            (
                "AH-09B",
                "WI-09",
                "reopen",
                "staff.moved@dev.local",
                "2026-10-20 08:00:00",
                "2026-10-20 08:00:00",
                None,
                "2026-10-20 08:00:00",
                "2026-10-20 08:00:00",
                None,
                None,
            ),
        ],
    )
    conn.executemany(
        "INSERT INTO `tabCSKH Contact Attempt` VALUES (" + ",".join(["?"] * 31) + ")",
        [
            (
                "ATT-1",
                "WI-01",
                "L-01",
                "CAMP-1",
                "AH-01A",
                "staff.a@dev.local",
                "staff.a@dev.local",
                "2026-10-02 08:20:00",
                "2026-10-02 08:20:00",
                "phone_call",
                "connected_interested",
                "Connected",
                "pos",
                1,
                1,
                1,
                1,
                0,
                0,
                0,
                0,
                1,
                "Good",
                None,
                None,
                None,
                "verified",
                "GLOBAL-DEFAULT",
                1,
                "2026-10-02 08:20:00",
                "2026-10-02 08:20:00",
            ),
            (
                "ATT-2",
                "WI-01",
                "L-01",
                "CAMP-1",
                "AH-01B",
                "staff.b@dev.local",
                "staff.b@dev.local",
                "2026-10-05 08:15:00",
                "2026-10-05 08:15:00",
                "phone_call",
                "no_answer",
                "No Answer",
                "unr",
                1,
                1,
                0,
                0,
                0,
                0,
                0,
                0,
                1,
                "NA",
                None,
                None,
                None,
                "self_reported",
                "GLOBAL-DEFAULT",
                1,
                "2026-10-05 08:15:00",
                "2026-10-05 08:15:00",
            ),
            (
                "ATT-3",
                "WI-01",
                "L-01",
                "CAMP-1",
                "AH-01C",
                "staff.a@dev.local",
                "staff.a@dev.local",
                "2026-10-12 09:10:00",
                "2026-10-12 09:10:00",
                "phone_call",
                "no_answer",
                "No Answer",
                "unr",
                1,
                1,
                0,
                0,
                0,
                0,
                0,
                0,
                1,
                "Converted later",
                None,
                None,
                None,
                "verified",
                "GLOBAL-DEFAULT",
                1,
                "2026-10-12 09:10:00",
                "2026-10-12 09:10:00",
            ),
            (
                "ATT-4",
                "WI-05",
                "L-05",
                "CAMP-1",
                "AH-05",
                "staff.a@dev.local",
                "staff.a@dev.local",
                "2026-09-30 23:00:00",
                "2026-10-01 08:00:00",
                "phone_call",
                "converted",
                "Converted",
                "pos",
                1,
                1,
                1,
                1,
                1,
                0,
                1,
                0,
                1,
                "Moved into Oct",
                None,
                None,
                None,
                "verified",
                "GLOBAL-DEFAULT",
                1,
                "2026-10-01 08:00:00",
                "2026-10-01 08:00:00",
            ),
            (
                "ATT-5",
                "WI-05",
                "L-05",
                "CAMP-1",
                "AH-05",
                "staff.a@dev.local",
                "staff.a@dev.local",
                "2026-10-05 09:00:00",
                "2026-10-05 09:00:00",
                "phone_call",
                "no_answer",
                "No Answer",
                "unr",
                1,
                1,
                0,
                0,
                0,
                0,
                0,
                0,
                1,
                "To void",
                None,
                None,
                None,
                "self_reported",
                "GLOBAL-DEFAULT",
                1,
                "2026-10-05 09:00:00",
                "2026-10-05 09:00:00",
            ),
            (
                "ATT-6",
                "WI-05",
                "L-05",
                "CAMP-1",
                "AH-05",
                "staff.a@dev.local",
                "staff.a@dev.local",
                "2026-10-05 09:30:00",
                "2026-10-05 09:30:00",
                "phone_call",
                "connected_interested",
                "Connected",
                "pos",
                1,
                1,
                1,
                1,
                0,
                0,
                0,
                0,
                1,
                "Post-as-of",
                None,
                None,
                None,
                "self_reported",
                "GLOBAL-DEFAULT",
                1,
                "2026-10-05 09:30:00",
                "2026-10-05 09:30:00",
            ),
            (
                "ATT-7",
                "WI-03",
                "L-03",
                "CAMP-1",
                "AH-03",
                "staff.a@dev.local",
                "staff.a@dev.local",
                "2026-10-05 10:00:00",
                "2026-10-05 10:00:00",
                "phone_call",
                "dnc_optout",
                "DNC",
                "neg",
                1,
                1,
                1,
                0,
                1,
                1,
                0,
                0,
                1,
                "Opt out",
                None,
                None,
                None,
                "self_reported",
                "GLOBAL-DEFAULT",
                1,
                "2026-10-05 10:00:00",
                "2026-10-05 10:00:00",
            ),
            (
                "ATT-8",
                "WI-03",
                "L-03",
                "CAMP-1",
                "AH-03",
                "staff.a@dev.local",
                "staff.a@dev.local",
                "2026-10-06 10:00:00",
                "2026-10-06 10:00:00",
                "phone_call",
                "no_answer",
                "No Answer",
                "unr",
                1,
                1,
                0,
                0,
                0,
                0,
                0,
                0,
                1,
                "Violation!",
                None,
                None,
                None,
                "self_reported",
                "GLOBAL-DEFAULT",
                1,
                "2026-10-06 10:00:00",
                "2026-10-06 10:00:00",
            ),
            (
                "ATT-9",
                "WI-04",
                "L-04",
                "CAMP-1",
                "AH-04",
                "staff.a@dev.local",
                "staff.a@dev.local",
                "2026-10-03 08:15:00",
                "2026-10-03 08:15:00",
                "phone_call",
                "wrong_number",
                "Wrong",
                "neg",
                1,
                1,
                0,
                0,
                1,
                0,
                0,
                1,
                1,
                "Bad phone",
                None,
                None,
                None,
                "self_reported",
                "GLOBAL-DEFAULT",
                1,
                "2026-10-03 08:15:00",
                "2026-10-03 08:15:00",
            ),
            (
                "ATT-10",
                "WI-08",
                "L-08",
                "CAMP-1",
                "AH-08",
                "staff.nohist@dev.local",
                "staff.nohist@dev.local",
                "2026-10-08 09:00:00",
                "2026-10-08 09:00:00",
                "phone_call",
                "other",
                "Other",
                "other",
                1,
                1,
                0,
                0,
                0,
                0,
                0,
                0,
                1,
                "",
                None,
                None,
                None,
                "disputed",
                "GLOBAL-DEFAULT",
                1,
                "2026-10-08 09:00:00",
                "2026-10-08 09:00:00",
            ),
            (
                "ATT-11",
                "WI-09",
                "L-09",
                "CAMP-1",
                "AH-09A",
                "staff.moved@dev.local",
                "staff.moved@dev.local",
                "2026-10-10 08:20:00",
                "2026-10-10 08:20:00",
                "phone_call",
                "no_answer",
                "No Answer",
                "unr",
                1,
                1,
                0,
                0,
                0,
                0,
                0,
                0,
                1,
                "In T1",
                None,
                None,
                None,
                "self_reported",
                "GLOBAL-DEFAULT",
                1,
                "2026-10-10 08:20:00",
                "2026-10-10 08:20:00",
            ),
            (
                "ATT-12",
                "WI-09",
                "L-09",
                "CAMP-1",
                "AH-09B",
                "staff.moved@dev.local",
                "staff.moved@dev.local",
                "2026-10-20 08:20:00",
                "2026-10-20 08:20:00",
                "phone_call",
                "connected_interested",
                "Connected",
                "pos",
                1,
                1,
                1,
                1,
                0,
                0,
                0,
                0,
                1,
                "In T2",
                None,
                None,
                None,
                "verified",
                "GLOBAL-DEFAULT",
                1,
                "2026-10-20 08:20:00",
                "2026-10-20 08:20:00",
            ),
            (
                "ATT-13",
                "WI-05",
                "L-05",
                "CAMP-1",
                "AH-OLD",
                "staff.a@dev.local",
                "staff.a@dev.local",
                "2026-09-29 08:30:00",
                "2026-09-29 08:30:00",
                "phone_call",
                "no_answer",
                "No Answer",
                "unr",
                1,
                1,
                0,
                0,
                0,
                0,
                0,
                0,
                1,
                "Pre-period",
                None,
                None,
                None,
                "self_reported",
                "GLOBAL-DEFAULT",
                1,
                "2026-09-29 08:30:00",
                "2026-09-29 08:30:00",
            ),
            (
                "ATT-14",
                "WI-01",
                "L-01",
                "CAMP-1",
                "AH-01A",
                "staff.a@dev.local",
                "staff.a@dev.local",
                "2026-10-02 08:25:00",
                "2026-10-02 08:25:00",
                "note",
                "no_answer",
                "No Answer",
                "unr",
                1,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                1,
                "Non-contact",
                None,
                None,
                None,
                "self_reported",
                "GLOBAL-DEFAULT",
                1,
                "2026-10-02 08:25:00",
                "2026-10-02 08:25:00",
            ),
        ],
    )
    conn.executemany(
        "INSERT INTO `tabCSKH Attempt Correction` VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                "CORR-1",
                "WI-01",
                "ATT-2",
                "void",
                "approved",
                "staff.b@dev.local",
                "2026-10-05 09:00:00",
                "mistake",
                "{}",
                "{}",
                "admin.cskh@dev.local",
                "2026-10-05 09:05:00",
                "ok",
                "2026-10-05 09:00:00",
                "2026-10-05 09:05:00",
            ),
            (
                "CORR-2",
                "WI-01",
                "ATT-2",
                "restore",
                "approved",
                "staff.b@dev.local",
                "2026-10-05 09:10:00",
                "restore",
                "{}",
                "{}",
                "admin.cskh@dev.local",
                "2026-10-05 09:15:00",
                "ok",
                "2026-10-05 09:10:00",
                "2026-10-05 09:15:00",
            ),
            (
                "CORR-3",
                "WI-01",
                "ATT-3",
                "correct",
                "approved",
                "staff.a@dev.local",
                "2026-10-12 10:00:00",
                "fix outcome",
                "{}",
                json.dumps({"outcome_code": "special_conv", "is_connected": 1}),
                "admin.cskh@dev.local",
                "2026-10-12 10:05:00",
                "ok",
                "2026-10-12 10:00:00",
                "2026-10-12 10:05:00",
            ),
            (
                "CORR-4",
                "WI-05",
                "ATT-4",
                "correct",
                "approved",
                "staff.a@dev.local",
                "2026-10-05 08:12:00",
                "fix time",
                "{}",
                json.dumps({"occurred_at": "2026-10-05 08:10:00"}),
                "admin.cskh@dev.local",
                "2026-10-05 08:15:00",
                "ok",
                "2026-10-05 08:12:00",
                "2026-10-05 08:15:00",
            ),
            (
                "CORR-5",
                "WI-05",
                "ATT-5",
                "void",
                "approved",
                "staff.a@dev.local",
                "2026-10-05 09:05:00",
                "dup",
                "{}",
                "{}",
                "admin.cskh@dev.local",
                "2026-10-05 09:10:00",
                "ok",
                "2026-10-05 09:05:00",
                "2026-10-05 09:10:00",
            ),
            (
                "CORR-6",
                "WI-05",
                "ATT-6",
                "void",
                "approved",
                "staff.a@dev.local",
                "2026-10-28 11:00:00",
                "post-as-of",
                "{}",
                "{}",
                "admin.cskh@dev.local",
                "2026-10-29 09:00:00",
                "future",
                "2026-10-28 11:00:00",
                "2026-10-29 09:00:00",
            ),
        ],
    )
    conn.executemany(
        "INSERT INTO `tabCSKH SLA Obligation` VALUES (" + ",".join(["?"] * 27) + ")",
        [
            (
                "OB-1",
                "FIRST_ATTEMPT",
                "WI-01",
                "L-01",
                "CAMP-1",
                "AH-01A",
                "staff.a@dev.local",
                "TEAM-1",
                "authoritative",
                None,
                "fulfilled_on_time",
                0,
                0,
                0,
                "2026-10-02 08:00:00",
                "2026-10-02 08:30:00",
                "2026-10-02 08:30:00",
                0,
                None,
                "2026-10-02 08:20:00",
                "ATT-1",
                None,
                None,
                None,
                None,
                "2026-10-02 08:30:00",
                "2026-10-02 08:30:00",
            ),
            (
                "OB-2",
                "FIRST_ATTEMPT",
                "WI-01",
                "L-01",
                "CAMP-1",
                "AH-01B",
                "staff.b@dev.local",
                "TEAM-2",
                "authoritative",
                None,
                "fulfilled_late",
                0,
                0,
                0,
                "2026-10-05 08:00:00",
                "2026-10-05 08:10:00",
                "2026-10-05 08:10:00",
                0,
                None,
                "2026-10-05 08:15:00",
                "ATT-2",
                "2026-10-05 08:10:00",
                None,
                None,
                None,
                "2026-10-05 08:10:00",
                "2026-10-05 08:15:00",
            ),
            (
                "OB-3",
                "FOLLOWUP",
                "WI-02",
                "L-02",
                "CAMP-1",
                "AH-00",
                "staff.a@dev.local",
                "TEAM-1",
                "authoritative",
                "CB-1",
                "breached_open",
                0,
                0,
                1,
                "2026-10-20 08:00:00",
                "2026-10-27 10:00:00",
                "2026-10-27 10:00:00",
                0,
                None,
                None,
                None,
                "2026-10-27 10:00:00",
                None,
                None,
                None,
                "2026-10-27 10:00:00",
                "2026-10-27 10:00:00",
            ),
            (
                "OB-4",
                "FOLLOWUP",
                "WI-02",
                "L-02",
                "CAMP-1",
                "AH-00",
                "staff.a@dev.local",
                "TEAM-1",
                "authoritative",
                "CB-1",
                "superseded",
                0,
                0,
                0,
                "2026-10-18 08:00:00",
                "2026-10-22 10:00:00",
                "2026-10-22 10:00:00",
                0,
                None,
                None,
                None,
                None,
                "2026-10-20 08:00:00",
                None,
                None,
                "2026-10-22 10:00:00",
                "2026-10-20 08:00:00",
            ),
            (
                "OB-5",
                "FIRST_ATTEMPT",
                "WI-04B",
                "L-04",
                "CAMP-PRIV-T2",
                "AH-04B",
                "staff.b@dev.local",
                "TEAM-2",
                "authoritative",
                None,
                "breached_open",
                0,
                0,
                0,
                "2026-10-10 08:00:00",
                "2026-10-10 08:30:00",
                "2026-10-10 08:30:00",
                0,
                None,
                None,
                None,
                "2026-10-10 08:30:00",
                None,
                None,
                None,
                "2026-10-10 08:30:00",
                "2026-10-10 08:30:00",
            ),
            (
                "OB-6",
                "FIRST_ATTEMPT",
                "WI-05",
                "L-05",
                "CAMP-1",
                "AH-OLD",
                "staff.a@dev.local",
                "TEAM-1",
                "authoritative",
                None,
                "fulfilled_on_time",
                0,
                0,
                0,
                "2026-09-28 17:00:00",
                "2026-10-02 09:00:00",
                "2026-10-02 09:00:00",
                0,
                None,
                "2026-09-29 08:30:00",
                "ATT-13",
                None,
                None,
                None,
                None,
                "2026-10-02 09:00:00",
                "2026-10-02 09:00:00",
            ),
            (
                "OB-7",
                "FIRST_CONNECTED",
                "WI-01",
                "L-01",
                "CAMP-1",
                "AH-01A",
                "staff.b@dev.local",
                "TEAM-1",
                "authoritative",
                None,
                "fulfilled_on_time",
                1,
                0,
                0,
                "2026-10-02 08:00:00",
                "2026-10-05 12:00:00",
                "2026-10-05 12:00:00",
                0,
                None,
                "2026-10-02 08:20:00",
                "ATT-1",
                None,
                None,
                None,
                None,
                "2026-10-05 12:00:00",
                "2026-10-05 12:00:00",
            ),
            (
                "OB-8",
                "MIN_ATTEMPTS",
                "WI-05",
                "L-05",
                "CAMP-1",
                "AH-05",
                "staff.a@dev.local",
                "TEAM-1",
                "authoritative",
                None,
                "waived",
                0,
                0,
                0,
                "2026-10-05 08:00:00",
                "2026-10-06 12:00:00",
                "2026-10-06 12:00:00",
                0,
                None,
                None,
                None,
                None,
                None,
                "admin.cskh@dev.local",
                "2026-10-06 10:00:00",
                "2026-10-06 12:00:00",
                "2026-10-06 10:00:00",
            ),
            (
                "OB-9",
                "MIN_ATTEMPTS",
                "WI-09",
                "L-09",
                "CAMP-1",
                "AH-09A",
                "staff.moved@dev.local",
                None,
                None,
                None,
                "fulfilled_on_time",
                0,
                0,
                0,
                "2026-10-10 08:00:00",
                "2026-10-14 12:00:00",
                "2026-10-14 12:00:00",
                0,
                None,
                "2026-10-10 08:20:00",
                None,
                None,
                None,
                None,
                None,
                "2026-10-14 12:00:00",
                "2026-10-14 12:00:00",
            ),
            (
                "OB-10",
                "FIRST_ATTEMPT",
                "WI-08",
                "L-08",
                "CAMP-1",
                "AH-08",
                "staff.nohist@dev.local",
                None,
                "unknown_historical",
                None,
                "canceled_validly",
                0,
                0,
                0,
                "2026-10-08 08:00:00",
                "2026-10-08 10:00:00",
                "2026-10-08 10:00:00",
                0,
                None,
                None,
                None,
                None,
                "2026-10-08 08:30:00",
                None,
                None,
                "2026-10-08 10:00:00",
                "2026-10-08 08:30:00",
            ),
            (
                "OB-11",
                "FIRST_ATTEMPT",
                "WI-09",
                "L-09",
                "CAMP-1",
                "AH-09B",
                "staff.moved@dev.local",
                None,
                None,
                None,
                "fulfilled_on_time",
                0,
                0,
                0,
                "2026-10-20 08:00:00",
                "2026-10-20 08:30:00",
                "2026-10-20 08:30:00",
                0,
                None,
                "2026-10-20 08:20:00",
                "ATT-12",
                None,
                None,
                None,
                None,
                "2026-10-20 08:30:00",
                "2026-10-20 08:30:00",
            ),
        ],
    )
    conn.executemany(
        "INSERT INTO `tabCSKH QA Review` VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                "QA-1",
                "ATT-1",
                "WI-01",
                "CAMP-1",
                "staff.a@dev.local",
                "TEAM-1",
                "admin.cskh@dev.local",
                "approved",
                "random_sample",
                90.0,
                100.0,
                1,
                "2026-10-03 10:00:00",
                "2026-10-03 10:00:00",
            ),
            (
                "QA-2",
                "ATT-3",
                "WI-01",
                "CAMP-1",
                "staff.a@dev.local",
                "TEAM-1",
                "admin.cskh@dev.local",
                "published",
                "random_sample",
                70.0,
                100.0,
                0,
                "2026-10-13 10:00:00",
                "2026-10-13 10:00:00",
            ),
            (
                "QA-3",
                "ATT-12",
                "WI-09",
                "CAMP-1",
                "staff.moved@dev.local",
                "TEAM-2",
                "admin.cskh@dev.local",
                "approved",
                "risk_targeted",
                95.0,
                100.0,
                1,
                "2026-10-21 10:00:00",
                "2026-10-21 10:00:00",
            ),
            (
                "QA-4",
                "ATT-10",
                "WI-08",
                "CAMP-1",
                "staff.nohist@dev.local",
                None,
                "admin.cskh@dev.local",
                "disputed",
                "random_sample",
                50.0,
                100.0,
                0,
                "2026-10-09 10:00:00",
                "2026-10-09 10:00:00",
            ),
        ],
    )
    conn.commit()
    return conn, roles_by_user


def _reference_compute_period_snapshots(
    kc, period, as_of, *, campaign_filter: str = "", lead_source_filter: str = ""
) -> dict:
    """Reference multi-pass implementation via `load_period_raw_dataset` + `_aggregate_bucket`."""
    ds = kc.load_period_raw_dataset(
        period,
        as_of=as_of,
        campaign_filter=campaign_filter,
        lead_source_filter=lead_source_filter,
    )
    attempts = ds["attempts"]
    obligations = ds["obligations"]
    intervals = ds["intervals"]
    qa_reviews = ds["qa_reviews"]
    dnc_map = ds["dnc_since_by_lead"]
    pol_cfg = ds["policy_cfg"]
    qa_on = ds["qa_enabled"]
    min_on = ds["min_attempts_enabled"]
    team_labels = ds["team_labels"]
    staff_counts = ds["active_staff_by_team"]
    user_primary_team = ds["user_primary_team"]
    camp_titles = ds["campaign_titles"]
    camp_sources = ds["campaign_lead_sources"]
    user_labels = ds["user_labels"]
    unattributed_wi_cnt = int(ds.get("unattributed_work_items_count", 0))

    unknown_ob_cnt = sum(
        1
        for ob in obligations
        if ob["in_deadline_cohort"]
        and ob["resolved_attribution"] == kc.UNKNOWN_HISTORICAL
    )
    unknown_iv_cnt = sum(
        1
        for iv in intervals
        if iv.get("in_assigned_window")
        and iv["resolved_attribution"] == kc.UNKNOWN_HISTORICAL
    )
    unknown_att_cnt = sum(
        1
        for a in attempts
        if a["in_effective_window"]
        and not a["is_voided"]
        and a["resolved_attribution"] == kc.UNKNOWN_HISTORICAL
    )
    total_unknown_events = unattributed_wi_cnt or (
        unknown_ob_cnt + unknown_iv_cnt + unknown_att_cnt
    )

    snapshots = []
    comp_snap = kc._aggregate_bucket(
        scope_type="company",
        scope_id=kc.COMPANY_SCOPE_ID,
        scope_label=kc.COMPANY_SCOPE_LABEL,
        attempts=attempts,
        obligations=obligations,
        intervals=intervals,
        qa_reviews=qa_reviews,
        dnc_since_by_lead=dnc_map,
        policy_cfg=pol_cfg,
        qa_enabled=qa_on,
        min_attempts_enabled=min_on,
        unknown_team_exclusions=total_unknown_events,
    )
    comp_snap["trend_series"] = kc._build_trend_series(
        period, attempts, obligations, intervals
    )
    snapshots.append(comp_snap)

    att_by_team, ob_by_team, iv_by_team, qa_by_team = (
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
    )
    for a in attempts:
        tk = (
            a["resolved_team"]
            if (a["resolved_team"] and a["resolved_attribution"] == kc.AUTHORITATIVE)
            else kc.UNATTRIBUTED_TEAM_ID
        )
        att_by_team[tk].append(a)
    for ob in obligations:
        tk = (
            ob["resolved_team"]
            if (ob["resolved_team"] and ob["resolved_attribution"] == kc.AUTHORITATIVE)
            else kc.UNATTRIBUTED_TEAM_ID
        )
        ob_by_team[tk].append(ob)
    for iv in intervals:
        tk = (
            iv["resolved_team"]
            if (iv["resolved_team"] and iv["resolved_attribution"] == kc.AUTHORITATIVE)
            else kc.UNATTRIBUTED_TEAM_ID
        )
        iv_by_team[tk].append(iv)
    for qr in qa_reviews:
        qa_by_team[qr.team_at_review or kc.UNATTRIBUTED_TEAM_ID].append(qr)

    all_team_ids = sorted(
        (
            set(team_labels.keys())
            | set(att_by_team.keys())
            | set(ob_by_team.keys())
            | set(iv_by_team.keys())
            | set(qa_by_team.keys())
        )
        - {kc.UNATTRIBUTED_TEAM_ID}
    )
    for tid in all_team_ids:
        t_snap = kc._aggregate_bucket(
            scope_type="team",
            scope_id=tid,
            scope_label=team_labels.get(tid, tid),
            attempts=att_by_team.get(tid, []),
            obligations=ob_by_team.get(tid, []),
            intervals=iv_by_team.get(tid, []),
            qa_reviews=qa_by_team.get(tid, []),
            dnc_since_by_lead=dnc_map,
            policy_cfg=pol_cfg,
            qa_enabled=qa_on,
            min_attempts_enabled=min_on,
            unknown_team_exclusions=0,
            active_staff_count=staff_counts.get(tid, 0),
        )
        t_snap["trend_series"] = kc._build_trend_series(
            period,
            att_by_team.get(tid, []),
            ob_by_team.get(tid, []),
            iv_by_team.get(tid, []),
        )
        snapshots.append(t_snap)

    if (
        total_unknown_events > 0
        or att_by_team.get(kc.UNATTRIBUTED_TEAM_ID)
        or ob_by_team.get(kc.UNATTRIBUTED_TEAM_ID)
        or iv_by_team.get(kc.UNATTRIBUTED_TEAM_ID)
    ):
        u_snap = kc._aggregate_bucket(
            scope_type="team",
            scope_id=kc.UNATTRIBUTED_TEAM_ID,
            scope_label=kc.UNATTRIBUTED_TEAM_LABEL,
            attempts=att_by_team.get(kc.UNATTRIBUTED_TEAM_ID, []),
            obligations=ob_by_team.get(kc.UNATTRIBUTED_TEAM_ID, []),
            intervals=iv_by_team.get(kc.UNATTRIBUTED_TEAM_ID, []),
            qa_reviews=qa_by_team.get(kc.UNATTRIBUTED_TEAM_ID, []),
            dnc_since_by_lead=dnc_map,
            policy_cfg=pol_cfg,
            qa_enabled=qa_on,
            min_attempts_enabled=min_on,
            unknown_team_exclusions=total_unknown_events,
            active_staff_count=0,
        )
        u_snap["trend_series"] = kc._build_trend_series(
            period,
            att_by_team.get(kc.UNATTRIBUTED_TEAM_ID, []),
            ob_by_team.get(kc.UNATTRIBUTED_TEAM_ID, []),
            iv_by_team.get(kc.UNATTRIBUTED_TEAM_ID, []),
        )
        snapshots.append(u_snap)

    att_by_emp, ob_by_emp, iv_by_emp, qa_by_emp = (
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
    )
    att_by_et, ob_by_et, iv_by_et, qa_by_et = (
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
    )
    for a in attempts:
        uid = a.get("actor_user")
        if uid:
            att_by_emp[uid].append(a)
            if (
                a.get("resolved_team")
                and a.get("resolved_attribution") == kc.AUTHORITATIVE
            ):
                att_by_et[(uid, a["resolved_team"])].append(a)
    for ob in obligations:
        uid = ob.get("owner_user")
        if uid:
            ob_by_emp[uid].append(ob)
            if (
                ob.get("resolved_team")
                and ob.get("resolved_attribution") == kc.AUTHORITATIVE
            ):
                ob_by_et[(uid, ob["resolved_team"])].append(ob)
    for iv in intervals:
        uid = iv.get("to_user")
        if uid:
            iv_by_emp[uid].append(iv)
            if (
                iv.get("resolved_team")
                and iv.get("resolved_attribution") == kc.AUTHORITATIVE
            ):
                iv_by_et[(uid, iv["resolved_team"])].append(iv)
    for qr in qa_reviews:
        uid = qr.get("reviewed_staff")
        if uid:
            qa_by_emp[uid].append(qr)
            if qr.get("team_at_review"):
                qa_by_et[(uid, qr["team_at_review"])].append(qr)

    all_emp_ids = sorted(
        set(user_primary_team.keys())
        | set(att_by_emp.keys())
        | set(ob_by_emp.keys())
        | set(iv_by_emp.keys())
        | set(qa_by_emp.keys())
    )
    for uid in all_emp_ids:
        emp_team = user_primary_team.get(uid, "")
        if not emp_team:
            for iv in reversed(iv_by_emp.get(uid, [])):
                if (
                    iv.get("resolved_team")
                    and iv.get("resolved_attribution") == kc.AUTHORITATIVE
                ):
                    emp_team = iv["resolved_team"]
                    break
        if not emp_team:
            for ob in reversed(ob_by_emp.get(uid, [])):
                if (
                    ob.get("resolved_team")
                    and ob.get("resolved_attribution") == kc.AUTHORITATIVE
                ):
                    emp_team = ob["resolved_team"]
                    break
        e_snap = kc._aggregate_bucket(
            scope_type="employee",
            scope_id=uid,
            scope_label=user_labels.get(uid, uid),
            attempts=att_by_emp.get(uid, []),
            obligations=ob_by_emp.get(uid, []),
            intervals=iv_by_emp.get(uid, []),
            qa_reviews=qa_by_emp.get(uid, []),
            dnc_since_by_lead=dnc_map,
            policy_cfg=pol_cfg,
            qa_enabled=qa_on,
            min_attempts_enabled=min_on,
            unknown_team_exclusions=0,
            parent_team_id=emp_team,
            parent_team_label=team_labels.get(emp_team, emp_team) if emp_team else "",
        )
        e_snap["trend_series"] = []
        snapshots.append(e_snap)

    et_pairs = (
        set(att_by_et.keys())
        | set(ob_by_et.keys())
        | set(iv_by_et.keys())
        | set(qa_by_et.keys())
    )
    for uid, tid in user_primary_team.items():
        if uid and tid:
            et_pairs.add((uid, tid))
    for uid, tid in sorted(et_pairs):
        et_snap = kc._aggregate_bucket(
            scope_type="employee_team",
            scope_id=uid,
            scope_label=user_labels.get(uid, uid),
            attempts=att_by_et.get((uid, tid), []),
            obligations=ob_by_et.get((uid, tid), []),
            intervals=iv_by_et.get((uid, tid), []),
            qa_reviews=qa_by_et.get((uid, tid), []),
            dnc_since_by_lead=dnc_map,
            policy_cfg=pol_cfg,
            qa_enabled=qa_on,
            min_attempts_enabled=min_on,
            unknown_team_exclusions=0,
            parent_team_id=tid,
            parent_team_label=team_labels.get(tid, tid),
            team_filter=tid,
        )
        et_snap["trend_series"] = []
        snapshots.append(et_snap)

    att_by_c, ob_by_c, iv_by_c, qa_by_c = (
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
    )
    for a in attempts:
        if a.get("campaign"):
            att_by_c[a["campaign"]].append(a)
    for ob in obligations:
        if ob.get("campaign"):
            ob_by_c[ob["campaign"]].append(ob)
    for iv in intervals:
        if iv.get("campaign"):
            iv_by_c[iv["campaign"]].append(iv)
    for qr in qa_reviews:
        if qr.get("campaign"):
            qa_by_c[qr["campaign"]].append(qr)

    all_camp_ids = sorted(
        set(camp_titles.keys())
        | set(att_by_c.keys())
        | set(ob_by_c.keys())
        | set(iv_by_c.keys())
    )
    if campaign_filter and campaign_filter not in all_camp_ids:
        all_camp_ids.append(campaign_filter)
    for cid in all_camp_ids:
        c_obs = ob_by_c.get(cid, [])
        c_snap = kc._aggregate_bucket(
            scope_type="campaign",
            scope_id=cid,
            scope_label=camp_titles.get(cid, cid),
            attempts=att_by_c.get(cid, []),
            obligations=c_obs,
            intervals=iv_by_c.get(cid, []),
            qa_reviews=qa_by_c.get(cid, []),
            dnc_since_by_lead=dnc_map,
            policy_cfg=pol_cfg,
            qa_enabled=qa_on,
            min_attempts_enabled=min_on,
            unknown_team_exclusions=sum(
                1
                for ob in c_obs
                if ob["in_deadline_cohort"]
                and ob["resolved_attribution"] == kc.UNKNOWN_HISTORICAL
            ),
            lead_source_label=camp_sources.get(cid, ""),
        )
        c_snap["trend_series"] = kc._build_trend_series(
            period, att_by_c.get(cid, []), c_obs, iv_by_c.get(cid, [])
        )
        snapshots.append(c_snap)

    reconciliation = kc.verify_snapshot_reconciliation(ds, snapshots)
    return {
        "period": period,
        "as_of": ds["as_of"],
        "source_watermark": ds["source_watermark"],
        "metric_version": kc.METRIC_VERSION,
        "qa_enabled": qa_on,
        "campaign_filter": campaign_filter or "",
        "snapshots": snapshots,
        "reconciliation": reconciliation,
    }


class TestBg01Bg03PerfAndParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if str(APP_PKG_DIR) not in sys.path:
            sys.path.insert(0, str(APP_PKG_DIR))
        cls._saved_modules = {
            k: v
            for k, v in sys.modules.items()
            if k == "frappe"
            or k.startswith("frappe.")
            or k == "crm_cskh"
            or k.startswith("crm_cskh.")
        }
        for k in list(cls._saved_modules):
            sys.modules.pop(k, None)
        cls.conn, cls.roles = _seed_parity_sqlite()
        cls.db = _SQLiteFrappeDB(cls.conn)
        cls.db.refresh_schema()
        cls.frappe_mod = _install_frappe_shim(cls.db, cls.roles)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()
        for k in list(sys.modules):
            if (
                k == "frappe"
                or k.startswith("frappe.")
                or k == "crm_cskh"
                or k.startswith("crm_cskh.")
            ):
                sys.modules.pop(k, None)
        sys.modules.update(cls._saved_modules)

    def test_list_work_items_uses_runtime_cache_not_direct_schema_probes(self) -> None:
        src = (APP_ROOT / "services" / "read_model.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(
            n
            for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "list_work_items"
        )
        fn_src = ast.get_source_segment(src, fn) or ""
        self.assertNotIn("frappe.db.has_column(", fn_src)
        self.assertNotIn("frappe.db.table_exists(", fn_src)
        self.assertIn("runtime_cache.has_column(", fn_src)
        self.assertIn(") page_wi", fn_src)

    def test_auth_sql_pruning_eliminates_closed_or_branch_on_active_queries(
        self,
    ) -> None:
        from crm_cskh.p2_permissions import (
            leader_authorized_work_item_sql,
            staff_authorized_work_item_sql,
        )

        # Default preserves both active & closed branches
        staff_full = staff_authorized_work_item_sql("staff.a@dev.local", "wi")
        self.assertIn(" or ", staff_full)
        self.assertIn("`wi`.`status` = 'closed'", staff_full)
        self.assertIn("not exists (select 1 from `tabCSKH Active Claim`", staff_full)

        # Active-only omits closed OR branch and all correlated subqueries
        staff_active = staff_authorized_work_item_sql(
            "staff.a@dev.local", "wi", include_active=True, include_closed=False
        )
        self.assertNotIn(" or ", staff_active)
        self.assertNotIn("closed", staff_active)
        self.assertNotIn("exists", staff_active)
        self.assertIn("`wi`.`assigned_to` = 'staff.a@dev.local'", staff_active)

        # Closed-only omits outer active disjunct while keeping L-23/SEC2-07 guards
        staff_closed = staff_authorized_work_item_sql(
            "staff.a@dev.local", "wi", include_active=False, include_closed=True
        )
        self.assertIn("`wi`.`status` = 'closed'", staff_closed)
        self.assertIn("not exists (select 1 from `tabCSKH Active Claim`", staff_closed)
        self.assertNotIn("`wi`.`assigned_to` = 'staff.a@dev.local'", staff_closed)

        self.assertEqual(
            staff_authorized_work_item_sql(
                "staff.a@dev.local", "wi", include_active=False, include_closed=False
            ),
            "1=0",
        )

        leader_active = leader_authorized_work_item_sql(
            "leader.t1@dev.local", "wi", include_active=True, include_closed=False
        )
        self.assertNotIn("closed", leader_active)
        self.assertNotIn("exists", leader_active)
        self.assertIn("`wi`.`assigned_to` in (select `m`.`user`", leader_active)

        self.assertEqual(
            leader_authorized_work_item_sql(
                "leader.t1@dev.local", "wi", include_active=False, include_closed=False
            ),
            "1=0",
        )
        # Leader without hierarchy bounds preserves exact fallback
        self.assertEqual(
            leader_authorized_work_item_sql(
                "leader.nobound@dev.local",
                "wi",
                include_active=True,
                include_closed=False,
            ),
            "`wi`.`assigned_to` = 'leader.nobound@dev.local'",
        )

    def test_list_work_items_rbac_revocation_and_explain_plan(self) -> None:
        from crm_cskh.services import read_model
        from crm_cskh.services.errors import Forbidden

        # BOD & Guest strictly forbidden
        for denied in ("bod.viewer@dev.local", "Guest"):
            with self.assertRaises(Forbidden):
                read_model.list_work_items(actor=denied)

        # Staff active worklist: sees WI-01, WI-02 (excludes DNC WI-03, closed WI-05, other team WI-04B)
        self.db.sql_log.clear()
        res_active = read_model.list_work_items(actor="staff.a@dev.local")
        self.assertEqual(
            {it["work_item"] for it in res_active["items"]}, {"WI-01", "WI-02"}
        )
        # Verify COUNT(*) drops Campaign LEFT JOIN and active SQL has zero correlated subqueries
        wi_sqls = [q for q in self.db.sql_log if "`tabCSKH Work Item` wi" in q]
        self.assertGreaterEqual(len(wi_sqls), 2)
        self.assertNotIn("tabCSKH Campaign", wi_sqls[0])
        self.assertNotIn("not exists", wi_sqls[0].lower())
        self.assertNotIn(" or ", wi_sqls[0].lower())

        # Staff closed worklist: sees ONLY WI-05; L-23/SEC2-07 revokes WI-04 (lead moved) and WI-06 (active claim)
        res_closed = read_model.list_work_items(
            actor="staff.a@dev.local", status="closed"
        )
        self.assertEqual([it["work_item"] for it in res_closed["items"]], ["WI-05"])

        # Leader T1 closed worklist: sees ONLY WI-05; WI-04 & WI-06 revoked
        res_l1_closed = read_model.list_work_items(
            actor="leader.t1@dev.local", status="closed"
        )
        self.assertEqual([it["work_item"] for it in res_l1_closed["items"]], ["WI-05"])

        # Staff cannot read queued items; Admin can
        self.assertEqual(
            read_model.list_work_items(actor="staff.a@dev.local", status="queued")[
                "total"
            ],
            0,
        )
        self.assertEqual(
            [
                it["work_item"]
                for it in read_model.list_work_items(
                    actor="admin.cskh@dev.local", status="queued"
                )["items"]
            ],
            ["WI-07Q"],
        )

        # Explicit DNC query shows WI-03 for staff.a
        res_dnc = read_model.list_work_items(
            actor="staff.a@dev.local", care_state="do_not_contact"
        )
        self.assertEqual([it["work_item"] for it in res_dnc["items"]], ["WI-03"])

    def test_calendar_fast_path_exactness_and_cached_hash(self) -> None:
        from crm_cskh.services.calendar import (
            _day_working_segments,
            build_calendar_spec,
            business_minutes_between,
            default_vn_office_calendar,
            normalize_to_calendar_local,
        )

        def _ref_biz_mins(start, end, cal) -> float:
            s_dt = normalize_to_calendar_local(start, cal)
            e_dt = normalize_to_calendar_local(end, cal)
            if e_dt <= s_dt:
                return 0.0
            total = 0.0
            cur = s_dt.date()
            while cur <= e_dt.date():
                for seg_s, seg_e in _day_working_segments(cur, cal):
                    os_dt = max(s_dt, seg_s)
                    oe_dt = min(e_dt, seg_e)
                    if oe_dt > os_dt:
                        total += (oe_dt - os_dt).total_seconds()
                cur += timedelta(days=1)
            return round(total / 60.0, 6)

        vn_cal = default_vn_office_calendar(holidays=["2026-10-10", "2026-10-12"])
        night_clip = build_calendar_spec(
            calendar_code="NIGHT-CLIP",
            timezone="Asia/Ho_Chi_Minh",
            shifts=[
                {
                    "workday": "Monday",
                    "start_time": "22:00:00",
                    "end_time": "06:00:00",
                    "is_overnight": True,
                },
                {
                    "workday": "Tuesday",
                    "start_time": "22:00:00",
                    "end_time": "06:00:00",
                    "is_overnight": True,
                },
                {
                    "workday": "Wednesday",
                    "start_time": "09:00:00",
                    "end_time": "17:00:00",
                    "is_overnight": False,
                },
            ],
            holidays=["2026-10-06"],
            clip_overnight_on_holiday=True,
        )
        self.assertEqual(hash(vn_cal), vn_cal._cached_hash)
        for s, e, cal in (
            (
                datetime(2026, 10, 5, 8, 15, 30, 500000),
                datetime(2026, 10, 5, 14, 20, 45, 250000),
                vn_cal,
            ),
            (
                datetime(2026, 10, 9, 16, 0, 0),
                datetime(2026, 10, 13, 10, 30, 15),
                vn_cal,
            ),
            ("2026-10-05T01:30:00Z", "2026-10-05T07:45:00Z", vn_cal),
            (datetime(2026, 10, 5, 10, 0), datetime(2026, 10, 5, 9, 0), vn_cal),
            (datetime(2026, 10, 5, 21, 0), datetime(2026, 10, 7, 12, 0), night_clip),
        ):
            self.assertEqual(
                business_minutes_between(s, e, cal),
                _ref_biz_mins(s, e, cal),
            )

    def test_streaming_compute_period_snapshots_matches_reference_bit_for_bit(
        self,
    ) -> None:
        from crm_cskh.services import kpi_calculator as kc
        from crm_cskh.services.kpi_periods import resolve_period_spec

        p_oct = resolve_period_spec(period_type="monthly", period_key="2026-10")
        p_year = resolve_period_spec(period_type="yearly", period_key="2026")
        as_of_dt = datetime(2026, 10, 28, 12, 0, 0)

        cases = [
            ("monthly_qa_off", p_oct, as_of_dt, "", "", 0),
            ("monthly_camp_filter", p_oct, as_of_dt, "CAMP-1", "", 0),
            ("monthly_src_filter", p_oct, as_of_dt, "", "Zalo", 0),
            (
                "empty_as_of_before_start",
                p_oct,
                datetime(2026, 9, 15, 0, 0, 0),
                "",
                "",
                0,
            ),
            ("yearly_monthly_buckets", p_year, as_of_dt, "", "", 0),
            ("monthly_qa_on", p_oct, as_of_dt, "", "", 1),
        ]
        try:
            for label, period, as_of_val, camp_f, src_f, qa_flag in cases:
                self.conn.execute(
                    "UPDATE `tabCSKH Policy` SET qa_enabled = ? WHERE name = 'GLOBAL-DEFAULT'",
                    (qa_flag,),
                )
                self.conn.commit()
                fast_res = kc.compute_period_snapshots(
                    period,
                    as_of=as_of_val,
                    campaign_filter=camp_f,
                    lead_source_filter=src_f,
                )
                ref_res = _reference_compute_period_snapshots(
                    kc,
                    period,
                    as_of=as_of_val,
                    campaign_filter=camp_f,
                    lead_source_filter=src_f,
                )
                self.assertEqual(
                    fast_res, ref_res, f"Mismatch on KPI parity case {label}"
                )
        finally:
            self.conn.execute(
                "UPDATE `tabCSKH Policy` SET qa_enabled = 0 WHERE name = 'GLOBAL-DEFAULT'"
            )
            self.conn.commit()


if __name__ == "__main__":
    unittest.main()
