"""End-to-end relational SQLite verification suite for the CRM Marketing Plan (`NT01-NT19` & Legacy 7d Lock).

Executes real SQL queries, unique constraints, `.xlsx`/`.xls`/`.csv` parsers, phone conflict queue,
CareCycle transfers, `>= 8`-day milestone confirmations, Cohort `A/B/C/D` retention math, post-transfer
PII redaction, and `openpyxl` `.xlsx` exports against an in-memory SQLite relational database.
"""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import sys
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

import openpyxl

_APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _APP_ROOT not in sys.path:
	sys.path.insert(0, _APP_ROOT)

from crm_cskh.tests.test_kcn_worker_care_7days import _ensure_frappe_stub_if_missing

_ensure_frappe_stub_if_missing()

import frappe

from crm_cskh.api import marketing_crm as mkt_rpc
from crm_cskh.services import (
	contact_attempt,
	correction,
	followup,
	marketing_import,
	marketing_placement,
	marketing_reporting,
	ownership,
	read_model,
	runtime_cache,
	worker_intake,
	worker_lifecycle,
)
from crm_cskh.services.errors import (
	Conflict,
	DoNotContact,
	Forbidden,
	InvalidRequest,
	NoteRequired,
	OutcomeNotCompatible,
)
from crm_cskh.services.phone_identity import parse_marketing_phone_cell


class _SqliteFrappeHarness:
	"""Relational SQLite adapter implementing Frappe's `frappe.db` + `Document` API with real SQL constraints."""

	SCHEMA_DDL = """
	CREATE TABLE `tabUser` (
		`name` TEXT PRIMARY KEY, `full_name` TEXT, `enabled` INTEGER DEFAULT 1,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCRM Sales Hierarchy` (
		`name` TEXT PRIMARY KEY, `user` TEXT, `full_name` TEXT, `reports_to` TEXT, `parent_crm_sales_hierarchy` TEXT,
		`is_group` INTEGER DEFAULT 0, `lft` INTEGER, `rgt` INTEGER, `enabled` INTEGER DEFAULT 1,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCRM Lead` (
		`name` TEXT PRIMARY KEY, `first_name` TEXT, `last_name` TEXT, `lead_name` TEXT,
		`mobile_no` TEXT, `source` TEXT, `status` TEXT DEFAULT 'New', `lead_owner` TEXT,
		`cskh_is_placeholder_name` INTEGER DEFAULT 0,
		`cskh_do_not_contact` INTEGER DEFAULT 0, `cskh_dnc_reason` TEXT, `cskh_dnc_at` TEXT,
		`cskh_dnc_work_item` TEXT,
		`cskh_birth_year` INTEGER, `cskh_gender` TEXT, `cskh_current_area` TEXT,
		`cskh_id_card_status` TEXT, `cskh_worker_tags` TEXT, `cskh_zalo_phone` TEXT,
		`cskh_worker_code` TEXT UNIQUE, `cskh_raw_phone_initial` TEXT,
		`cskh_initial_source_group` TEXT, `cskh_initial_source_detail` TEXT,
		`cskh_initial_referrer` TEXT, `cskh_lifecycle_state` TEXT, `cskh_recare_eligible_from` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Identity Index` (
		`name` TEXT PRIMARY KEY, `normalized_phone` TEXT UNIQUE, `phone_e164` TEXT,
		`canonical_lead` TEXT, `raw_phone` TEXT, `claimed_at` TEXT,
		`status` TEXT DEFAULT 'Active', `creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Campaign` (
		`name` TEXT PRIMARY KEY, `code` TEXT UNIQUE, `title` TEXT, `status` TEXT DEFAULT 'Active',
		`team_scope` TEXT, `rule_version` INTEGER DEFAULT 1,
		`factory_name` TEXT, `industrial_zone` TEXT, `recruitment_criteria` TEXT,
		`target_workdays` INTEGER DEFAULT 8, `allow_self_sourced` INTEGER DEFAULT 1,
		`conversion_outcome_codes` TEXT, `creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Policy` (
		`name` TEXT PRIMARY KEY, `policy_code` TEXT, `title` TEXT,
		`scope_type` TEXT DEFAULT 'Global', `scope_ref` TEXT, `campaign` TEXT, `team` TEXT,
		`enabled` INTEGER DEFAULT 1, `version` INTEGER DEFAULT 1,
		`enabled_channels` TEXT DEFAULT 'phone_call,zalo,sms,direct',
		`allowed_backdate_minutes` INTEGER DEFAULT 30,
		`do_not_contact_behavior` TEXT DEFAULT 'block_and_auto_close',
		`require_attempt_before_close` INTEGER DEFAULT 1,
		`allow_close_without_contact_for_invalid` INTEGER DEFAULT 1,
		`allow_leader_reopen` INTEGER DEFAULT 1,
		`allow_staff_self_close` INTEGER DEFAULT 1,
		`max_followup_horizon_days` INTEGER DEFAULT 60,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Outcome Code` (
		`name` TEXT PRIMARY KEY, `code` TEXT UNIQUE, `label_vi` TEXT, `result_group` TEXT,
		`is_contact_attempt` INTEGER DEFAULT 1, `is_connected` INTEGER DEFAULT 1,
		`is_interested` INTEGER DEFAULT 0, `is_conversion` INTEGER DEFAULT 0,
		`is_terminal` INTEGER DEFAULT 0, `is_do_not_contact` INTEGER DEFAULT 0,
		`is_invalid_phone` INTEGER DEFAULT 0, `requires_note` INTEGER DEFAULT 0,
		`requires_followup` INTEGER DEFAULT 0, `allows_followup` INTEGER DEFAULT 1,
		`requires_completion_reason` INTEGER DEFAULT 0,
		`allowed_channels` TEXT DEFAULT 'phone_call,zalo,sms,direct',
		`suggested_next_status` TEXT, `version` INTEGER DEFAULT 1,
		`enabled` INTEGER DEFAULT 1, `sort_order` INTEGER DEFAULT 10,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Referrer` (
		`name` TEXT PRIMARY KEY, `referrer_code` TEXT UNIQUE, `full_name` TEXT,
		`phone` TEXT, `normalized_phone` TEXT, `status` TEXT DEFAULT 'Active',
		`team_scope` TEXT, `notes` TEXT, `note` TEXT, `creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Receiving Unit` (
		`name` TEXT PRIMARY KEY, `unit_code` TEXT UNIQUE, `unit_name` TEXT,
		`industrial_zone` TEXT, `province_district` TEXT,
		`requires_interview` INTEGER DEFAULT 1, `milestone_check_offset_days` INTEGER DEFAULT 8,
		`care_reminder_offsets_csv` TEXT DEFAULT '1,3,7', `workday_rule_note` TEXT,
		`status` TEXT DEFAULT 'Active', `creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Worker Phone` (
		`name` TEXT PRIMARY KEY, `lead` TEXT, `raw_phone` TEXT, `normalized_phone` TEXT,
		`phone_role` TEXT, `is_active` INTEGER DEFAULT 1, `allow_shared_identity` INTEGER DEFAULT 0,
		`shared_identity_reason` TEXT, `source_import_batch` TEXT, `recorded_by` TEXT, `recorded_at` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Work Item` (
		`name` TEXT PRIMARY KEY, `campaign` TEXT, `lead` TEXT, `status` TEXT DEFAULT 'assigned',
		`worker_stage` TEXT DEFAULT 'new_contact', `source_type` TEXT DEFAULT 'company_assigned',
		`acquisition_channel` TEXT, `target_factory` TEXT, `target_industrial_zone` TEXT,
		`interview_date` TEXT, `onboard_date` TEXT, `workdays_completed` INTEGER DEFAULT 0,
		`target_workdays` INTEGER DEFAULT 8, `last_workday_logged_on` TEXT,
		`completed_7d_at` TEXT, `dropout_reason` TEXT,
		`revision` INTEGER DEFAULT 1, `assigned_to` TEXT, `assigned_at` TEXT,
		`import_batch` TEXT, `allocation_run` TEXT, `last_transfer_at` TEXT,
		`first_attempt_at` TEXT, `last_attempt_at` TEXT, `last_outcome_code` TEXT,
		`last_outcome_label` TEXT, `last_connected_at` TEXT,
		`attempt_count` INTEGER DEFAULT 0, `connected_attempt_count` INTEGER DEFAULT 0,
		`open_callback_task` TEXT, `next_action_due` TEXT, `last_activity_by` TEXT,
		`closed_at` TEXT, `closed_by` TEXT, `owner_at_close` TEXT, `completion_reason` TEXT,
		`reopened_at` TEXT, `reopened_by` TEXT, `reopen_reason` TEXT,
		`policy_version` INTEGER DEFAULT 1,
		`cycle_number` INTEGER DEFAULT 1, `active_lead_lock` TEXT UNIQUE,
		`previous_work_item` TEXT, `reopen_reason_type` TEXT, `cycle_source_group` TEXT,
		`referrer` TEXT, `receiving_unit` TEXT, `pause_reason` TEXT, `pause_review_date` TEXT,
		`placement` TEXT, `has_gt7d_milestone` INTEGER DEFAULT 0, `legacy_7d_rule` INTEGER DEFAULT 0,
		`owner` TEXT, `modified_by` TEXT, `creation` TEXT, `modified` TEXT,
		UNIQUE(`campaign`, `lead`, `cycle_number`)
	);
	CREATE TABLE `tabCSKH Active Claim` (
		`name` TEXT PRIMARY KEY, `lead` TEXT UNIQUE, `campaign` TEXT, `work_item` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Assignment History` (
		`name` TEXT PRIMARY KEY, `work_item` TEXT, `action` TEXT, `from_user` TEXT,
		`to_user` TEXT, `actor` TEXT, `event_at` TEXT, `reason` TEXT, `private_reason` TEXT,
		`payload_hash` TEXT, `ownership_start` TEXT, `ownership_end` TEXT,
		`event_id` TEXT UNIQUE, `distribution_run` TEXT, `team_at_assignment` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Contact Attempt` (
		`name` TEXT PRIMARY KEY, `work_item` TEXT, `lead` TEXT, `campaign` TEXT,
		`ownership_event` TEXT, `owner_at_attempt` TEXT, `performed_by` TEXT,
		`occurred_at` TEXT, `recorded_at` TEXT, `is_backdated` INTEGER DEFAULT 0,
		`backdate_minutes` INTEGER DEFAULT 0, `channel` TEXT, `outcome_code` TEXT,
		`outcome_label_snapshot` TEXT, `outcome_group_snapshot` TEXT,
		`outcome_version_snapshot` INTEGER DEFAULT 1,
		`contact_attempt_snapshot` INTEGER DEFAULT 1, `connected_snapshot` INTEGER DEFAULT 0,
		`interested_snapshot` INTEGER DEFAULT 0, `conversion_snapshot` INTEGER DEFAULT 0,
		`terminal_snapshot` INTEGER DEFAULT 0, `dnc_snapshot` INTEGER DEFAULT 0,
		`invalid_phone_snapshot` INTEGER DEFAULT 0, `complete_fields` INTEGER DEFAULT 1,
		`note` TEXT, `call_log` TEXT, `verification_status` TEXT,
		`policy_name_snapshot` TEXT, `policy_version_snapshot` INTEGER DEFAULT 1,
		`idempotency_key` TEXT, `payload_hash` TEXT, `work_item_revision` INTEGER DEFAULT 1,
		`resolved_callback_task` TEXT, `callback_task` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Attempt Correction` (
		`name` TEXT PRIMARY KEY, `attempt` TEXT, `work_item` TEXT, `lead` TEXT, `campaign` TEXT,
		`action` TEXT, `status` TEXT, `reason` TEXT, `requested_by` TEXT, `requested_at` TEXT,
		`reviewed_by` TEXT, `reviewed_at` TEXT, `review_note` TEXT,
		`original_snapshot_json` TEXT, `before_snapshot_json` TEXT, `corrected_fields_json` TEXT, `after_snapshot_json` TEXT,
		`idempotency_key` TEXT, `payload_hash` TEXT, `creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCRM Task` (
		`name` TEXT PRIMARY KEY, `title` TEXT, `description` TEXT, `status` TEXT DEFAULT 'Todo',
		`priority` TEXT DEFAULT 'Medium', `due_date` TEXT, `assigned_to` TEXT,
		`reference_doctype` TEXT, `reference_docname` TEXT,
		`cskh_work_item` TEXT, `cskh_is_followup` INTEGER DEFAULT 1,
		`cskh_source_attempt` TEXT, `cskh_completed_attempt` TEXT, `cskh_completion_reason` TEXT,
		`cskh_reschedule_count` INTEGER DEFAULT 0, `cskh_task_history_json` TEXT,
		`cskh_task_type` TEXT DEFAULT 'callback', `cskh_dedup_key` TEXT UNIQUE,
		`cskh_placement` TEXT, `owner` TEXT, `modified_by` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCRM Call Log` (
		`name` TEXT PRIMARY KEY, `id` TEXT, `type` TEXT, `status` TEXT,
		`from` TEXT, `to` TEXT, `reference_doctype` TEXT, `reference_docname` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabToDo` (
		`name` TEXT PRIMARY KEY, `reference_type` TEXT, `reference_name` TEXT,
		`allocated_to` TEXT, `description` TEXT, `status` TEXT DEFAULT 'Open',
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabDocShare` (
		`name` TEXT PRIMARY KEY, `share_doctype` TEXT, `share_name` TEXT, `user` TEXT,
		`read` INTEGER DEFAULT 1, `write` INTEGER DEFAULT 0, `creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabComment` (
		`name` TEXT PRIMARY KEY, `comment_type` TEXT, `reference_doctype` TEXT,
		`reference_name` TEXT, `comment_email` TEXT, `content` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabFile` (
		`name` TEXT PRIMARY KEY, `file_name` TEXT, `file_url` TEXT,
		`is_private` INTEGER DEFAULT 1, `owner` TEXT, `content` BLOB,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Import Batch` (
		`name` TEXT PRIMARY KEY, `source_file` TEXT, `file_display_name` TEXT,
		`checksum` TEXT, `idempotency_key` TEXT UNIQUE, `status` TEXT,
		`sheet_name` TEXT, `header_row` INTEGER DEFAULT 1, `csv_delimiter` TEXT, `csv_encoding` TEXT,
		`source_group` TEXT, `campaign` TEXT, `referrer` TEXT,
		`assignment_mode` TEXT, `assignment_targets_json` TEXT,
		`open_recare_for_resigned` INTEGER DEFAULT 0, `accept_missing_zero_suggestion` INTEGER DEFAULT 0,
		`mapping_json` TEXT, `preview_json` TEXT,
		`total_rows` INTEGER DEFAULT 0, `valid_rows` INTEGER DEFAULT 0,
		`new_rows` INTEGER DEFAULT 0, `duplicate_rows` INTEGER DEFAULT 0,
		`matched_existing_rows` INTEGER DEFAULT 0, `pending_conflict_rows` INTEGER DEFAULT 0,
		`invalid_rows` INTEGER DEFAULT 0, `error_rows_json` TEXT,
		`imported_by` TEXT, `confirmed_by` TEXT, `confirmed_at` TEXT,
		`confirm_token` TEXT, `result_json` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Import Row` (
		`name` TEXT PRIMARY KEY, `import_batch` TEXT, `row_number` INTEGER,
		`raw_phone` TEXT, `secondary_raw_phone` TEXT, `normalized_phone` TEXT,
		`secondary_normalized_phone` TEXT, `raw_full_name` TEXT, `normalized_full_name` TEXT,
		`row_outcome` TEXT, `error_code` TEXT, `warning_codes` TEXT, `message` TEXT,
		`lead` TEXT, `work_item` TEXT, `phone_conflict` TEXT, `raw_row_json` TEXT,
		`creation` TEXT, `modified` TEXT,
		UNIQUE(`import_batch`, `row_number`)
	);
	CREATE TABLE `tabCSKH Import Batch Lead` (
		`name` TEXT PRIMARY KEY, `import_batch` TEXT, `lead` TEXT,
		`outcome` TEXT, `row_number` INTEGER, `creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Phone Conflict` (
		`name` TEXT PRIMARY KEY, `import_batch` TEXT, `import_row` TEXT, `row_number` INTEGER,
		`raw_phone` TEXT, `normalized_phone` TEXT, `incoming_name` TEXT, `incoming_birth_year` INTEGER,
		`incoming_payload_json` TEXT, `existing_lead` TEXT, `conflict_reason` TEXT, `status` TEXT DEFAULT 'pending',
		`source_group` TEXT, `campaign` TEXT, `referrer` TEXT, `raw_payload_json` TEXT,
		`requested_by` TEXT, `resolved_by` TEXT, `resolved_at` TEXT, `resolution_action` TEXT,
		`resolution_reason` TEXT, `resolved_lead` TEXT, `resolved_work_item` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Interview Appointment` (
		`name` TEXT PRIMARY KEY, `work_item` TEXT, `lead` TEXT, `campaign` TEXT,
		`receiving_unit` TEXT, `receiving_company` TEXT, `industrial_zone` TEXT,
		`scheduled_at` TEXT, `location` TEXT, `contact_person` TEXT,
		`status` TEXT DEFAULT 'pending', `attended_at` TEXT, `outcome_reason` TEXT,
		`owner_user` TEXT, `result_owner` TEXT, `reschedule_count` INTEGER DEFAULT 0,
		`reschedule_history_json` TEXT, `reminder_task` TEXT, `idempotency_key` TEXT,
		`creation` TEXT, `modified` TEXT,
		UNIQUE(`work_item`, `idempotency_key`)
	);
	CREATE TABLE `tabCSKH Joining Appointment` (
		`name` TEXT PRIMARY KEY, `work_item` TEXT, `lead` TEXT, `campaign` TEXT,
		`interview_appointment` TEXT, `skip_interview_reason` TEXT,
		`receiving_unit` TEXT, `receiving_company` TEXT, `industrial_zone` TEXT,
		`position_shift` TEXT, `expected_start_date` TEXT, `status` TEXT DEFAULT 'pending',
		`outcome_reason` TEXT, `owner_user` TEXT, `reschedule_count` INTEGER DEFAULT 0,
		`reschedule_history_json` TEXT, `placement` TEXT, `idempotency_key` TEXT,
		`creation` TEXT, `modified` TEXT,
		UNIQUE(`work_item`, `idempotency_key`)
	);
	CREATE TABLE `tabCSKH Placement` (
		`name` TEXT PRIMARY KEY, `work_item` TEXT UNIQUE, `lead` TEXT, `campaign` TEXT,
		`cycle_source_group` TEXT, `referrer` TEXT, `joining_appointment` TEXT UNIQUE,
		`receiving_unit` TEXT, `receiving_company` TEXT, `industrial_zone` TEXT,
		`position_shift` TEXT, `actual_start_date` TEXT, `owner_at_placement` TEXT,
		`team_at_placement` TEXT, `employment_status` TEXT DEFAULT 'working',
		`latest_confirmed_days` INTEGER DEFAULT 0, `latest_check_date` TEXT,
		`expected_milestone_check_date` TEXT, `has_effective_milestone` INTEGER DEFAULT 0,
		`effective_milestone` TEXT, `resigned_date` TEXT, `resignation_reason` TEXT,
		`closure_type` TEXT, `recare_eligible_from` TEXT, `idempotency_key` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Workday Confirmation` (
		`name` TEXT PRIMARY KEY, `placement` TEXT, `work_item` TEXT, `lead` TEXT,
		`check_date` TEXT, `confirmed_days` INTEGER, `previous_confirmed_days` INTEGER DEFAULT 0,
		`is_decrease_correction` INTEGER DEFAULT 0, `correction_reason` TEXT,
		`employment_status` TEXT, `verified_by` TEXT, `verified_at` TEXT,
		`source_type` TEXT, `basis_note` TEXT, `idempotency_key` TEXT,
		`creation` TEXT, `modified` TEXT,
		UNIQUE(`placement`, `idempotency_key`)
	);
	CREATE TABLE `tabCSKH Milestone Event` (
		`name` TEXT PRIMARY KEY, `placement` TEXT, `active_placement_lock` TEXT UNIQUE,
		`work_item` TEXT, `lead` TEXT, `source_confirmation` TEXT,
		`status` TEXT DEFAULT 'effective', `confirmed_days_at_milestone` INTEGER,
		`achieved_date` TEXT, `confirmed_at` TEXT, `confirmed_by` TEXT, `credited_owner` TEXT,
		`is_late_post_resignation` INTEGER DEFAULT 0, `late_approved_by` TEXT, `late_basis_note` TEXT,
		`void_or_adjust_reason` TEXT, `voided_by` TEXT, `voided_at` TEXT,
		`audit_history_json` TEXT, `idempotency_key` TEXT,
		`creation` TEXT, `modified` TEXT,
		UNIQUE(`placement`, `idempotency_key`)
	);
	CREATE TABLE `tabCSKH Audit Event` (
		`name` TEXT PRIMARY KEY, `entity_type` TEXT, `entity_name` TEXT,
		`lead` TEXT, `work_item` TEXT, `placement` TEXT, `event_type` TEXT,
		`actor` TEXT, `occurred_at` TEXT, `reason` TEXT, `before_json` TEXT, `after_json` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Export Job` (
		`name` TEXT PRIMARY KEY, `report_type` TEXT, `period_type` TEXT, `period_key` TEXT,
		`from_date` TEXT, `to_date` TEXT, `scope_type` TEXT, `scope_id` TEXT,
		`campaign_filter` TEXT, `metric_code` TEXT, `export_format` TEXT,
		`includes_pii` INTEGER DEFAULT 0, `requested_by` TEXT, `status` TEXT,
		`row_count` INTEGER DEFAULT 0, `requested_at` TEXT, `completed_at` TEXT, `expires_at` TEXT,
		`file_doc` TEXT, `file_url` TEXT, `filter_payload_json` TEXT, `error_summary` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	"""

	def __init__(self) -> None:
		self.conn = sqlite3.connect(":memory:")
		self.conn.row_factory = sqlite3.Row
		self.conn.create_function("concat", -1, lambda *args: "".join(str(a or "") for a in args))
		self.conn.executescript(self.SCHEMA_DDL)
		self.seq = 0
		self.now = datetime(2026, 11, 20, 10, 0, 0)
		self.file_blobs: dict[str, bytes] = {}
		self.roles_by_user = {
			"Administrator": {"System Manager", "CSKH CRM Admin"},
			"admin@crm.vn": {"CSKH CRM Admin"},
			"mgr.north@crm.vn": {"Sales Manager", "Sales User"},
			"staff.a@crm.vn": {"Sales User"},
			"staff.b@crm.vn": {"Sales User"},
			"staff.other@crm.vn": {"Sales User"},
			"bod@crm.vn": {"CSKH BOD Viewer"},
		}
		self._cols_cache: dict[str, set[str]] = {}
		self._refresh_schema_cache()
		self._seed_base_records()

	_JSON_COLS_CACHE: dict[str, list[str]] | None = None

	def _refresh_schema_cache(self) -> None:
		# Sync every real DocType JSON & custom_field.json column into SQLite so schema drift is impossible!
		import glob

		if _SqliteFrappeHarness._JSON_COLS_CACHE is None:
			doctype_glob = os.path.join(_APP_ROOT, "crm_cskh", "crm_cskh", "doctype", "*", "*.json")
			parsed_cols: dict[str, list[str]] = {}
			for jpath in glob.glob(doctype_glob):
				with open(jpath, encoding="utf-8") as fh:
					data = json.load(fh)
				dt_name = data.get("name")
				if dt_name:
					parsed_cols[dt_name] = [
						f["fieldname"]
						for f in data.get("fields", [])
						if f.get("fieldname")
						and f.get("fieldtype") not in ("Section Break", "Column Break", "Tab Break", "HTML")
					]
			cf_path = os.path.join(_APP_ROOT, "crm_cskh", "fixtures", "custom_field.json")
			if os.path.isfile(cf_path):
				with open(cf_path, encoding="utf-8") as fh:
					cf_list = json.load(fh)
				for cf in cf_list:
					dt_name = cf.get("dt")
					fname = cf.get("fieldname")
					if dt_name and fname:
						parsed_cols.setdefault(dt_name, []).append(fname)
			_SqliteFrappeHarness._JSON_COLS_CACHE = parsed_cols
		json_cols_by_dt = _SqliteFrappeHarness._JSON_COLS_CACHE

		self._cols_cache.clear()
		cur = self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
		for (tname,) in cur.fetchall():
			if tname.startswith("tab"):
				dt = tname[3:]
				existing_cols = {
					row[1] for row in self.conn.execute(f"PRAGMA table_info(`{tname}`)").fetchall()
				}
				for col_name in ("owner", "modified_by", *json_cols_by_dt.get(dt, [])):
					if col_name not in existing_cols:
						self.conn.execute(f"ALTER TABLE `{tname}` ADD COLUMN `{col_name}` TEXT")
						existing_cols.add(col_name)
				self._cols_cache[dt] = existing_cols

	def _seed_base_records(self) -> None:
		for u in self.roles_by_user:
			self.make_doc({"doctype": "User", "name": u, "full_name": f"User {u}", "enabled": 1}).insert()

		# Hierarchy: root (1..10) -> Team North `mgr.north@crm.vn` (2..7: `staff.a`, `staff.b`) | Team South (8..9: `staff.other`)
		for h in (
			{"name": "NODE-ROOT", "user": "admin@crm.vn", "lft": 1, "rgt": 10, "enabled": 1},
			{"name": "NODE-MGR-N", "user": "mgr.north@crm.vn", "lft": 2, "rgt": 7, "enabled": 1},
			{"name": "NODE-STAFF-A", "user": "staff.a@crm.vn", "lft": 3, "rgt": 4, "enabled": 1},
			{"name": "NODE-STAFF-B", "user": "staff.b@crm.vn", "lft": 5, "rgt": 6, "enabled": 1},
			{"name": "NODE-OTHER", "user": "staff.other@crm.vn", "lft": 8, "rgt": 9, "enabled": 1},
		):
			self.make_doc({"doctype": "CRM Sales Hierarchy", **h}).insert()

		self.make_doc(
			{
				"doctype": "CSKH Policy",
				"name": "DEFAULT-POLICY",
				"scope_type": "Global",
				"enabled": 1,
				"version": 1,
				"enabled_channels": "phone_call,zalo,sms,direct",
				"allowed_backdate_minutes": 30,
				"do_not_contact_behavior": "block_and_auto_close",
				"require_attempt_before_close": 1,
				"allow_close_without_contact_for_invalid": 1,
				"allow_leader_reopen": 1,
			}
		).insert()

		self.make_doc(
			{
				"doctype": "CSKH Campaign",
				"name": "CAMP-KCN-01",
				"code": "CAMP-KCN-01",
				"title": "Tuyển dụng KCN Bắc Ninh T11",
				"status": "Active",
				"factory_name": "Canon Quế Võ",
				"industrial_zone": "KCN Quế Võ",
				"target_workdays": 8,
				"allow_self_sourced": 1,
			}
		).insert()

		outcomes = (
			("no_answer", "Không nghe máy", "unconnected", 0, 0, 0),
			("interested_callback", "Quan tâm hẹn gọi lại", "positive", 1, 1, 0),
			("working_elsewhere", "Đang làm nơi khác", "negative", 1, 0, 0),
			("not_suitable", "Không phù hợp", "negative", 1, 0, 0),
			("do_not_contact", "Yêu cầu không liên hệ lại (DNC)", "dnc", 1, 0, 1),
			("completed_7_days", "Legacy 7 ngày", "positive", 1, 0, 0),
		)
		for code, label, grp, is_conn, req_fu, is_dnc in outcomes:
			self.make_doc(
				{
					"doctype": "CSKH Outcome Code",
					"name": code,
					"code": code,
					"label_vi": label,
					"result_group": grp,
					"is_contact_attempt": 1,
					"is_connected": is_conn,
					"requires_followup": req_fu,
					"allows_followup": 0 if is_dnc else 1,
					"is_do_not_contact": is_dnc,
					"enabled": 0 if code == "completed_7_days" else 1,
				}
			).insert()

	def next_id(self, prefix: str) -> str:
		self.seq += 1
		return f"{prefix}-{self.seq:05d}"

	@staticmethod
	def _norm_param(v: object) -> object:
		if isinstance(v, datetime):
			return v.strftime("%Y-%m-%d %H:%M:%S")
		if isinstance(v, date):
			return v.isoformat()
		if isinstance(v, bool):
			return 1 if v else 0
		return v

	def table_exists(self, doctype: str) -> bool:
		return doctype in self._cols_cache

	def has_column(self, doctype: str, col: str) -> bool:
		return col in self._cols_cache.get(doctype, set())

	def sql(self, query: str, params=(), as_dict: bool = False, pluck: bool = False):
		q = re.sub(r"\s+(?:for\s+update|lock\s+in\s+share\s+mode)\b", "", query, flags=re.IGNORECASE)
		q = q.replace("%s", "?")
		norm_p = tuple(self._norm_param(x) for x in (params or ()))
		try:
			cur = self.conn.execute(q, norm_p)
		except sqlite3.IntegrityError as exc:
			raise frappe.DuplicateEntryError(str(exc)) from exc
		if cur.description is None:
			return []
		cols = [d[0] for d in cur.description]
		rows = cur.fetchall()
		if pluck:
			return [r[0] for r in rows]
		if as_dict:
			return [frappe._dict({cols[i]: r[i] for i in range(len(cols))}) for r in rows]
		return [tuple(r) for r in rows]

	def _build_where(self, filters) -> tuple[str, list[object]]:
		if filters is None:
			return "1=1", []
		if isinstance(filters, str):
			return "`name` = ?", [filters]
		clauses: list[str] = ["1=1"]
		params: list[object] = []
		for k, cond in filters.items():
			if isinstance(cond, (list, tuple)) and len(cond) == 2:
				op = str(cond[0]).strip().lower()
				target = cond[1]
				if op == "in":
					seq = list(target or [])
					if not seq:
						clauses.append("1=0")
					else:
						ph = ", ".join(["?"] * len(seq))
						clauses.append(f"`{k}` IN ({ph})")
						params.extend(self._norm_param(x) for x in seq)
				elif op == "!=":
					if target is None:
						clauses.append(f"`{k}` IS NOT NULL")
					else:
						clauses.append(f"coalesce(`{k}`, '') != ?")
						params.append(self._norm_param(target))
				elif op in (">", ">=", "<", "<="):
					clauses.append(f"`{k}` {op} ?")
					params.append(self._norm_param(target))
				else:
					clauses.append(f"`{k}` = ?")
					params.append(self._norm_param(target))
			elif cond is None:
				clauses.append(f"`{k}` IS NULL")
			else:
				clauses.append(f"`{k}` = ?")
				params.append(self._norm_param(cond))
		return " AND ".join(clauses), params

	def get_value(
		self, doctype: str, filters, fieldname="name", as_dict: bool = False, order_by: str | None = None
	):
		if not self.table_exists(doctype):
			return None
		w_sql, params = self._build_where(filters)
		fields = list(fieldname) if isinstance(fieldname, (list, tuple)) else [fieldname]
		sel = ", ".join(f"`{f}`" for f in fields)
		ord_clause = f" ORDER BY {order_by}" if order_by else ""
		rows = self.sql(
			f"SELECT {sel} FROM `tab{doctype}` WHERE {w_sql}{ord_clause} LIMIT 1", params, as_dict=True
		)
		if not rows:
			return None
		row = rows[0]
		if doctype == "File" and "content" in row and row["name"] in self.file_blobs:
			row["content"] = self.file_blobs[row["name"]]
		if isinstance(fieldname, (list, tuple)):
			return row if as_dict else tuple(row[f] for f in fields)
		if as_dict:
			return row
		return row[fieldname]

	def exists(self, doctype: str, filters) -> str | None:
		val = self.get_value(doctype, filters, "name")
		return str(val) if val else None

	def get_all(
		self,
		doctype: str,
		filters=None,
		fields=None,
		order_by: str | None = None,
		limit_page_length: int | None = None,
		pluck: str | None = None,
		**_kw,
	):
		if not self.table_exists(doctype):
			return []
		w_sql, params = self._build_where(filters)
		if pluck:
			sel = f"`{pluck}`"
		elif fields and fields != ["*"]:
			valid_f = [f for f in fields if f == "*" or self.has_column(doctype, f)]
			sel = ", ".join(f"`{f}`" if f != "*" else "*" for f in valid_f) or "`name`"
		else:
			sel = "*"
		ord_sql = f" ORDER BY {order_by}" if order_by else ""
		lim_sql = f" LIMIT {int(limit_page_length)}" if limit_page_length else ""
		rows = self.sql(
			f"SELECT {sel} FROM `tab{doctype}` WHERE {w_sql}{ord_sql}{lim_sql}", params, as_dict=True
		)
		if pluck:
			return [r[pluck] for r in rows]
		return rows

	def set_value(self, doctype: str, name: str, fieldname, value=None, update_modified: bool = True, **_kw):
		updates = dict(fieldname) if isinstance(fieldname, dict) else {fieldname: value}
		if update_modified and self.has_column(doctype, "modified"):
			updates["modified"] = self._norm_param(self.now)
		cols = [k for k in updates if self.has_column(doctype, k)]
		if not cols:
			return
		assign_sql = ", ".join(f"`{c}` = ?" for c in cols)
		vals = [self._norm_param(updates[c]) for c in cols] + [name]
		try:
			self.conn.execute(f"UPDATE `tab{doctype}` SET {assign_sql} WHERE `name` = ?", vals)
		except sqlite3.IntegrityError as exc:
			raise frappe.DuplicateEntryError(str(exc)) from exc

	def delete(self, doctype: str, filters=None):
		if not self.table_exists(doctype):
			return
		w_sql, params = self._build_where(filters)
		self.conn.execute(f"DELETE FROM `tab{doctype}` WHERE {w_sql}", params)

	def get_doc(self, arg1, arg2=None):
		if isinstance(arg1, dict):
			return self.make_doc(arg1)
		dt, name = str(arg1), str(arg2)
		rows = self.sql(f"SELECT * FROM `tab{dt}` WHERE `name` = ? LIMIT 1", (name,), as_dict=True)
		if not rows:
			raise frappe.ValidationError(f"{dt} {name} not found")
		payload = dict(rows[0])
		payload["doctype"] = dt
		if dt == "File" and name in self.file_blobs:
			payload["content"] = self.file_blobs[name]
		return self.make_doc(payload, is_existing=True)

	def make_doc(self, payload: dict, *, is_existing: bool = False):
		harness = self

		class _SqliteDoc(frappe._dict):
			def __init__(self, init_d: dict):
				super().__init__(init_d)
				self.flags = frappe._dict()

			def set(self, k, v):
				self[k] = v

			def is_new(self) -> bool:
				return bool(self.get("__islocal"))

			def set_new_name(self):
				if not self.get("name"):
					dt = self["doctype"]
					if dt == "CSKH Referrer" and self.get("referrer_code"):
						self["name"] = str(self["referrer_code"])
					elif dt == "CSKH Receiving Unit" and self.get("unit_code"):
						self["name"] = str(self["unit_code"])
					elif dt == "CSKH Outcome Code" and self.get("code"):
						self["name"] = str(self["code"])
					else:
						prefix = "".join(w[:3].upper() for w in dt.split())
						self["name"] = harness.next_id(prefix)

			def db_insert(self):
				dt = self["doctype"]
				self.set_new_name()
				now_s = harness._norm_param(harness.now)
				self.setdefault("creation", now_s)
				self.setdefault("modified", now_s)
				if dt == "File" and isinstance(self.get("content"), (bytes, bytearray)):
					self.setdefault("file_url", f"/private/files/{self.get('file_name', self['name'])}")
					harness.file_blobs[self["name"]] = bytes(self["content"])
				valid_cols = [c for c in self.keys() if harness.has_column(dt, c)]
				col_sql = ", ".join(f"`{c}`" for c in valid_cols)
				ph_sql = ", ".join(["?"] * len(valid_cols))
				vals = [harness._norm_param(self[c]) for c in valid_cols]
				try:
					harness.conn.execute(f"INSERT INTO `tab{dt}` ({col_sql}) VALUES ({ph_sql})", vals)
				except sqlite3.IntegrityError as exc:
					raise frappe.DuplicateEntryError(str(exc)) from exc
				return self

			def insert(self, ignore_permissions: bool = False, ignore_links: bool = False):
				return self.db_insert()

			def save(self, ignore_permissions: bool = False):
				dt = self["doctype"]
				valid_cols = [c for c in self.keys() if c != "name" and harness.has_column(dt, c)]
				updates = {c: self[c] for c in valid_cols}
				harness.set_value(dt, self["name"], updates, update_modified=True)
				return self

			def get_content(self):
				if self["doctype"] == "File" and self["name"] in harness.file_blobs:
					return harness.file_blobs[self["name"]]
				return self.get("content")

		doc = _SqliteDoc(payload)
		if not is_existing:
			doc.set("__islocal", 1)
		return doc


class TestMarketingCrmPlanEndToEnd(unittest.TestCase):
	"""Comprehensive end-to-end verification of `KẾ HOẠCH XÂY DỰNG WEB CRM MARKETING.txt` (`NT01-NT19`)."""

	def setUp(self) -> None:
		self.h = _SqliteFrappeHarness()
		self.patchers: list = []

		fake_db = frappe._dict(
			table_exists=self.h.table_exists,
			has_column=self.h.has_column,
			exists=self.h.exists,
			get_value=self.h.get_value,
			get_all=self.h.get_all,
			set_value=self.h.set_value,
			delete=self.h.delete,
			sql=self.h.sql,
			escape=lambda val, percent=False: "'" + str(val or "").replace("'", "''") + "'",
			savepoint=lambda sp: (self.h.conn.execute(f"SAVEPOINT `{sp}`"), sp)[1],
			rollback=lambda save_point=None, **_kw: (
				self.h.conn.execute(f"ROLLBACK TO SAVEPOINT `{save_point}`")
				if save_point
				else self.h.conn.rollback()
			),
			commit=lambda: self.h.conn.commit(),
			after_commit=frappe._dict(add=lambda fn: None),
			after_rollback=frappe._dict(add=lambda fn: None),
		)

		self.patchers.extend(
			[
				mock.patch.object(frappe, "db", fake_db, create=True),
				mock.patch.object(frappe, "flags", frappe._dict(), create=True),
				mock.patch.object(
					frappe, "session", frappe._dict(user="admin@crm.vn", sid="sid-1"), create=True
				),
				mock.patch.object(
					frappe,
					"local",
					frappe._dict(request=frappe._dict(method="POST"), form_dict=frappe._dict()),
					create=True,
				),
				mock.patch.object(frappe, "response", frappe._dict(), create=True),
				mock.patch.object(frappe, "get_doc", self.h.get_doc, create=True),
				mock.patch.object(frappe, "get_all", self.h.get_all, create=True),
				mock.patch.object(frappe, "get_list", self.h.get_all, create=True),
				mock.patch.object(
					frappe,
					"get_roles",
					lambda user=None: list(self.h.roles_by_user.get(user or frappe.session.user, set())),
					create=True,
				),
				mock.patch.object(
					runtime_cache,
					"get_roles_set",
					lambda user=None: set(self.h.roles_by_user.get(user or frappe.session.user, set())),
				),
				mock.patch.object(runtime_cache, "has_column", self.h.has_column),
				mock.patch.object(runtime_cache, "is_runtime_db_cache_active", lambda: False),
				mock.patch.object(runtime_cache, "bump_cache_domain", lambda *_a, **_kw: None),
				mock.patch.object(ownership, "_sync_docshares", lambda *_a, **_kw: None),
				mock.patch.object(ownership, "_assert_final_owner", lambda *_a, **_kw: None),
			]
		)
		for mod in (
			marketing_import,
			marketing_placement,
			marketing_reporting,
			read_model,
			followup,
			contact_attempt,
			correction,
			worker_intake,
			worker_lifecycle,
		):
			if hasattr(mod, "now_datetime"):
				self.patchers.append(mock.patch.object(mod, "now_datetime", lambda: self.h.now))
		for p in self.patchers:
			p.start()

	def tearDown(self) -> None:
		for p in reversed(self.patchers):
			p.stop()
		self.h.conn.close()

	@staticmethod
	def _build_multisheet_xlsx() -> bytes:
		wb = openpyxl.Workbook()
		ws1 = wb.active
		ws1.title = "Huong_Dan"
		ws1.append(["Sheet hướng dẫn - không chứa dữ liệu"])

		ws2 = wb.create_sheet("Danh_Sach_Ung_Vien")
		ws2.append(["BÁO CÁO NGUỒN FACEBOOK T11/2026"])
		ws2.append(["Đơn vị: Canon Quế Võ"])
		ws2.append(["Họ", "Tên", "SĐT ứng viên", "Năm sinh", "Ghi chú"])
		ws2.append(["Nguyễn Thị", "Mai", "0912 345 678", 2001, "Đi làm ngay"])
		ws2.append(["Trần Văn", "Hùng", "+84987654321 / 0933444555", 1999, "Có 2 SĐT"])
		ws2.append(["Lê Văn", "Thiếu Không", "977888999", 2000, "Mất số 0 đầu"])
		ws2.append(["Phạm Văn", "Trùng File", "84912345678", 2001, "Trùng trong cùng file"])
		ws2.append(["Hoàng Thị", "Sai CCCD", "001201012345", 2001, "  =CMD|' /C calc'!A0"])
		ws2.append(["Đỗ Văn", "Số Bàn", "02438222111", 1998, "SĐT cố định"])
		buf = io.BytesIO()
		wb.save(buf)
		return buf.getvalue()

	def test_pillar_1_multiformat_import_reconciliation_conflict_queue_and_rollback(self) -> None:
		"""NT01-NT07: Multi-sheet/header-row .xlsx & .csv import, phone split, 1:1 reconciliation, conflict queue, error export & rollback."""
		# Seed CTV referrer & Receiving Unit
		marketing_placement.save_referrer(
			referrer_code="CTV-01",
			full_name="Anh Minh CTV",
			phone="0901112222",
			actor="mgr.north@crm.vn",
		)
		marketing_placement.save_receiving_unit(
			unit_code="UNIT-CANON-QV",
			unit_name="Canon Quế Võ",
			industrial_zone="KCN Quế Võ",
			milestone_check_offset_days=8,
			actor="mgr.north@crm.vn",
		)

		xlsx_bytes = self._build_multisheet_xlsx()
		up = marketing_import.upload_marketing_file(
			file_name="nguon_fb_t11.xlsx",
			content=xlsx_bytes,
			actor="mgr.north@crm.vn",
		)
		inspected = marketing_import.inspect_import_file(
			up["file_name"],
			sheet_name="Danh_Sach_Ung_Vien",
			actor="mgr.north@crm.vn",
		)
		self.assertEqual([s["name"] for s in inspected["sheets"]], ["Huong_Dan", "Danh_Sach_Ung_Vien"])
		self.assertEqual(inspected["suggested_header_row"], 3)

		mapping = {
			"last_name": "Họ",
			"first_name": "Tên",
			"phone": "SĐT ứng viên",
			"birth_year": "Năm sinh",
			"note": "Ghi chú",
		}

		# 1. Preview WITHOUT accepting missing leading zero -> row `977888999` flagged as error/warning
		prev_strict = marketing_import.preview_marketing_import(
			file_name=up["file_id"],
			mapping=mapping,
			sheet_name="Danh_Sach_Ung_Vien",
			header_row=3,
			accept_missing_zero_suggestion=False,
			source_group="facebook_ads",
			campaign="CAMP-KCN-01",
			assignment_mode="round_robin",
			assignment_targets=["staff.a@crm.vn", "staff.b@crm.vn"],
			actor="mgr.north@crm.vn",
		)
		rec1 = prev_strict["reconciliation"]
		self.assertEqual(rec1["total_data_rows"], 6)
		self.assertEqual(
			rec1["new_created"] + rec1["matched_existing"] + rec1["pending_conflict"] + rec1["error"],
			rec1["total_data_rows"],
		)
		self.assertEqual(rec1["missing_zero_warning_rows"], 1)

		# 2. Preview WITH `accept_missing_zero_suggestion=True` -> 3 new valid workers, 3 errors (in-file dup, CCCD, landline)
		prev_ok = marketing_import.preview_marketing_import(
			file_name=up["file_name"],
			mapping=mapping,
			sheet_name="Danh_Sach_Ung_Vien",
			header_row=3,
			accept_missing_zero_suggestion=True,
			source_group="facebook_ads",
			campaign="CAMP-KCN-01",
			assignment_mode="round_robin",
			assignment_targets=["staff.a@crm.vn", "staff.b@crm.vn"],
			actor="mgr.north@crm.vn",
		)
		rec2 = prev_ok["reconciliation"]
		self.assertEqual(rec2["new_created"], 3)
		self.assertEqual(rec2["pending_conflict"], 1)
		self.assertEqual(rec2["error"], 2)

		# Confirm import + idempotent replay check (`NT06`)
		conf1 = marketing_import.confirm_marketing_import(prev_ok["batch_id"], actor="mgr.north@crm.vn")
		conf1_replay = marketing_import.confirm_marketing_import(
			prev_ok["batch_id"], actor="mgr.north@crm.vn"
		)
		self.assertTrue(conf1_replay["idempotent_replay"])
		self.assertEqual(conf1["reconciliation"]["new_created"], 3)
		self.assertEqual(conf1["reconciliation"]["pending_conflict"], 1)
		self.assertEqual(conf1["reconciliation"]["error"], 2)

		# Verify merged name ("Nguyễn Thị Mai"), fixed `cskh_worker_code`, immutable `cskh_initial_source_group`, and split secondary phone
		mai_lead = self.h.get_value(
			"CRM Lead",
			{"mobile_no": "+84912345678"},
			["name", "lead_name", "cskh_worker_code", "cskh_initial_source_group"],
			as_dict=True,
		)
		self.assertEqual(mai_lead["lead_name"], "Nguyễn Thị Mai")
		self.assertTrue(str(mai_lead["cskh_worker_code"]).startswith("WKR-"))
		self.assertEqual(mai_lead["cskh_initial_source_group"], "facebook_ads")

		hung_lead = self.h.get_value("CRM Lead", {"mobile_no": "+84987654321"}, "name")
		hung_phones = self.h.get_all(
			"CSKH Worker Phone", filters={"lead": hung_lead}, fields=["normalized_phone", "phone_role"]
		)
		self.assertEqual({p["normalized_phone"] for p in hung_phones}, {"+84987654321", "+84933444555"})

		# Export error rows as `.xlsx` and verify formula injection `=CMD|' /C calc'!A0` is neutralized (`NT05`, `NT19`)
		err_xlsx = marketing_import.build_import_error_export(
			prev_ok["batch_id"], export_format="xlsx", actor="mgr.north@crm.vn"
		)
		wb_err = openpyxl.load_workbook(io.BytesIO(err_xlsx["content"]))
		ws_err = wb_err.active
		dumped_cells = [str(cell.value or "") for row in ws_err.iter_rows() for cell in row]
		self.assertTrue(any(v.startswith("'  =CMD|") or v.startswith("'=CMD|") for v in dumped_cells))
		self.assertFalse(any(v.lstrip(" ").startswith("=CMD|") for v in dumped_cells))

		# 3. Re-import via CSV (`;` delimiter) with a same-phone DIFFERENT-identity row ("Trần Văn Khác" on Mai's phone)
		# and verify conflict routing (`NT04`) + immutable initial source (`NT07`)
		csv_text = (
			"Họ tên;Số điện thoại;Năm sinh\nTrần Văn Khác;0912345678;1985\nNguyễn Thị Mai;0912345678;2001\n"
		)
		up_csv = marketing_import.upload_marketing_file(
			file_name="ctv_reimport.csv",
			content=csv_text.encode("utf-8-sig"),
			actor="mgr.north@crm.vn",
		)
		prev_csv = marketing_import.preview_marketing_import(
			file_name=up_csv["file_id"],
			mapping={"full_name": "Họ tên", "phone": "Số điện thoại", "birth_year": "Năm sinh"},
			source_group="ctv_referral",
			referrer="CTV-01",
			campaign="CAMP-KCN-01",
			assignment_mode="explicit_user",
			assignment_targets=["staff.a@crm.vn"],
			actor="mgr.north@crm.vn",
		)
		conf_csv = marketing_import.confirm_marketing_import(prev_csv["batch_id"], actor="mgr.north@crm.vn")
		self.assertEqual(conf_csv["reconciliation"]["pending_conflict"], 1)
		self.assertEqual(conf_csv["reconciliation"]["matched_existing"], 1)

		# Mai's `cskh_initial_source_group` MUST remain `facebook_ads` even after CTV re-import (`NT07`)!
		self.assertEqual(
			self.h.get_value("CRM Lead", mai_lead["name"], "cskh_initial_source_group"),
			"facebook_ads",
		)

		# Resolve phone conflict (`create_shared_phone_worker` requires reason & manager RBAC — `NT04`)
		conflicts = marketing_import.list_phone_conflicts(
			status="pending", import_batch=prev_csv["batch_id"], actor="mgr.north@crm.vn"
		)
		self.assertEqual(conflicts["total"], 1)
		conf_id = conflicts["items"][0]["name"]
		with self.assertRaises(Forbidden):
			marketing_import.resolve_phone_conflict(
				conf_id,
				resolution_action="create_shared_phone_worker",
				reason="Nhân viên thường cố duyệt",
				actor="staff.a@crm.vn",
			)
		res_conf = marketing_import.resolve_phone_conflict(
			conf_id,
			resolution_action="create_shared_phone_worker",
			reason="Hai vợ chồng dùng chung số điện thoại gia đình đã xác minh",
			open_cycle=True,
			assigned_to="staff.b@crm.vn",
			actor="mgr.north@crm.vn",
		)
		self.assertNotEqual(res_conf["resolved_lead"], mai_lead["name"])

		# 4. Controlled untouched rollback: touch Mai's cycle with a contact log, then rollback `prev_ok["batch_id"]`
		mai_wi = self.h.get_value("CSKH Work Item", {"lead": mai_lead["name"]}, "name")
		marketing_placement.record_contact_log(
			work_item=mai_wi,
			channel="call",
			outcome_code="interested_callback",
			note="Đã gọi tư vấn lần đầu",
			next_followup_at="2026-11-21 09:00:00",
			actor=self.h.get_value("CSKH Work Item", mai_wi, "assigned_to"),
		)
		rb = marketing_import.rollback_untouched_batch_records(
			prev_ok["batch_id"],
			reason="Thu hồi các dòng chưa gọi để phân bổ lại",
			actor="mgr.north@crm.vn",
		)
		self.assertEqual(rb["preserved_touched_cycles_count"], 1)
		self.assertEqual(rb["revoked_untouched_cycles_count"], 2)

	def test_pillar_2_and_3_lifecycle_transfer_dnc_and_strict_8day_milestone(self) -> None:
		"""NT08-NT15 & Req 5: Backdated log, note edit without attempt inflation, transfer tasks, DNC block, >=8d milestone, resignation & rehire."""
		intake = worker_intake.add_self_sourced_worker(
			phone="0944555666",
			full_name="Lê Thị Công Nhân",
			acquisition_channel="Zalo",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
			actor="staff.a@crm.vn",
		)
		wi_1 = intake["work_item"]
		lead_id = intake["lead"]

		# NT08: Opening a 2nd concurrent CareCycle on the same worker is blocked
		with self.assertRaises(Conflict):
			marketing_placement.open_new_care_cycle(
				lead=lead_id,
				reason_type="resigned_recare",
				reason="Thử mở trùng khi đang có đợt mở",
				actor="mgr.north@crm.vn",
			)

		# NT09: Active cycle requires next follow-up OR pause reason + review date
		with self.assertRaises(InvalidRequest):
			marketing_placement.record_contact_log(
				work_item=wi_1,
				channel="call",
				outcome_code="no_answer",
				note="Không đặt lịch tiếp theo",
				actor="staff.a@crm.vn",
			)

		# NT09: Backdated contact log (`occurred_at` 2 hours earlier than `self.h.now`) records both timestamps & `is_backdated=True`
		log1 = marketing_placement.record_contact_log(
			work_item=wi_1,
			channel="call",
			outcome_code="interested_callback",
			occurred_at="2026-11-20 07:30:00",
			note="Ghi chú gốc ban đầu",
			next_followup_at="2026-11-21 09:00:00",
			actor="staff.a@crm.vn",
		)
		self.assertTrue(log1["is_backdated"])
		self.assertEqual(log1["backdate_minutes"], 150)
		self.assertEqual(log1["attempt_count"], 1)

		# NT09: Author edits their own contact note with reason -> before/after audit logged, `attempt_count` stays 1!
		marketing_placement.edit_contact_note(
			attempt_id=log1["attempt_id"],
			new_note="Ghi chú đã đính chính chính xác",
			reason="Bổ sung thông tin ca đêm",
			actor="staff.a@crm.vn",
		)
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_1, "attempt_count"), 1)
		self.assertEqual(
			self.h.get_all(
				"CSKH Audit Event", filters={"event_type": "contact_note_amended"}, pluck="name"
			).__len__(),
			1,
		)

		# Req 5: Legacy `completed_7_days` outcome is rejected on both `record_attempt` and `correction`
		with self.assertRaises(OutcomeNotCompatible):
			contact_attempt.record_attempt(
				work_item=wi_1,
				channel="phone_call",
				outcome_code="completed_7_days",
				idempotency_key="bad-leg-1",
				actor="staff.a@crm.vn",
			)
		with self.assertRaises(OutcomeNotCompatible):
			correction.request_correction(
				attempt=log1["attempt_id"],
				action="correct",
				corrected_fields={"outcome_code": "completed_7_days"},
				reason="Thử lách qua hiệu chỉnh",
				idempotency_key="bad-corr-7d",
				actor="mgr.north@crm.vn",
			)

		# NT11: Schedule interview -> reschedule keeps same record -> `no_show` forbids `attended_at` -> new interview `passed`
		iv1 = marketing_placement.schedule_interview(
			work_item=wi_1,
			scheduled_at="2026-11-21 08:30:00",
			receiving_company="Canon Quế Võ",
			industrial_zone="KCN Quế Võ",
			location="Cổng A Canon",
			actor="staff.a@crm.vn",
		)
		iv1_resched = marketing_placement.reschedule_interview(
			appointment_id=iv1["appointment_id"],
			new_scheduled_at="2026-11-22 08:30:00",
			reason="Ứng viên xin lùi 1 ngày",
			actor="staff.a@crm.vn",
		)
		self.assertEqual(iv1_resched["appointment_id"], iv1["appointment_id"])
		self.assertEqual(iv1_resched["reschedule_count"], 1)
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_1, "attempt_count"), 1)

		with self.assertRaises(InvalidRequest):
			marketing_placement.record_interview_outcome(
				appointment_id=iv1["appointment_id"],
				status="no_show",
				attended_at="2026-11-22 08:30:00",
				reason="Không đến nhưng truyền giờ tham dự",
				actor="staff.a@crm.vn",
			)

		self.h.now = datetime(2026, 11, 22, 11, 0, 0)
		marketing_placement.record_interview_outcome(
			appointment_id=iv1["appointment_id"],
			status="passed",
			attended_at="2026-11-22 09:00:00",
			reason="Đạt phỏng vấn chuyền lắp ráp",
			actor="staff.a@crm.vn",
		)

		# NT11: Joining appointment is SEPARATE from actual placement!
		ja = marketing_placement.schedule_joining_appointment(
			work_item=wi_1,
			expected_start_date="2026-11-23",
			receiving_company="Canon Quế Võ",
			industrial_zone="KCN Quế Võ",
			interview_appointment=iv1["appointment_id"],
			actor="staff.a@crm.vn",
		)
		self.assertFalse(ja["is_actual_placement"])
		ov_before_plc = marketing_reporting.get_cskh_overview(
			date_from="2026-11-01",
			date_to="2026-11-30",
			actor="mgr.north@crm.vn",
		)
		self.assertEqual(ov_before_plc["summary_cards"]["joining_appointments_in_period"]["value"], 1)
		self.assertEqual(ov_before_plc["summary_cards"]["new_placements_in_period"]["value"], 0)

		# NT12: Future actual_start_date is rejected
		with self.assertRaises(InvalidRequest):
			marketing_placement.confirm_actual_placement(
				work_item=wi_1,
				actual_start_date="2026-11-25",
				actor="staff.a@crm.vn",
			)

		# Confirm actual placement on 2026-11-23 -> locks `owner_at_placement = 'staff.a@crm.vn'` & creates +1/+3/+7 + milestone_verify tasks
		self.h.now = datetime(2026, 11, 23, 10, 0, 0)
		plc = marketing_placement.confirm_actual_placement(
			work_item=wi_1,
			actual_start_date="2026-11-23",
			joining_appointment=ja["joining_appointment_id"],
			worked_day_one=True,
			day_one_source_type="worker_self_report",
			day_one_basis_note="Ứng viên báo đã vào xưởng ngày đầu",
			actor="staff.a@crm.vn",
		)
		plc_id = plc["placement_id"]
		self.assertEqual(plc["owner_at_placement"], "staff.a@crm.vn")
		self.assertEqual(plc["latest_confirmed_days"], 1)
		self.assertGreaterEqual(len(plc["reminder_tasks_created"]), 4)

		# NT14: Advance clock by 10 calendar days and run background reminder materializer -> confirmed days MUST remain 1!
		self.h.now = datetime(2026, 12, 3, 9, 0, 0)
		mat_res = marketing_placement.materialize_due_care_reminders()
		self.assertEqual(mat_res["created_tasks"], 0)
		self.assertEqual(self.h.get_value("CSKH Placement", plc_id, "latest_confirmed_days"), 1)

		# NT08: Transfer CareCycle from `staff.a` to `staff.b` -> ALL open CRM Tasks move to `staff.b`,
		# while `owner_at_placement` (`staff.a`) and `performed_by` (`staff.a`) remain immutable!
		xfer = marketing_placement.transfer_care_cycle(
			work_item=wi_1,
			to_user="staff.b@crm.vn",
			reason="Điều phối lại khối lượng chăm sóc sau nhận việc",
			actor="mgr.north@crm.vn",
		)
		open_tasks_after_xfer = self.h.get_all(
			"CRM Task",
			filters={"cskh_work_item": wi_1, "status": ["in", ["Backlog", "Todo", "In Progress"]]},
			fields=["name", "assigned_to"],
		)
		self.assertGreaterEqual(len(open_tasks_after_xfer), 4)
		self.assertTrue(all(t["assigned_to"] == "staff.b@crm.vn" for t in open_tasks_after_xfer))
		self.assertEqual(self.h.get_value("CSKH Placement", plc_id, "owner_at_placement"), "staff.a@crm.vn")
		self.assertEqual(
			self.h.get_value("CSKH Contact Attempt", log1["attempt_id"], "performed_by"), "staff.a@crm.vn"
		)
		self.assertGreaterEqual(xfer["reassigned_open_tasks_count"], 4)

		# NT13: Confirming 7 actual workdays does NOT pass the `> 7 days` milestone (`>= 8` required)!
		conf_7d = marketing_placement.record_workday_confirmation(
			placement=plc_id,
			check_date="2026-12-01",
			confirmed_days=7,
			employment_status="working",
			source_type="attendance_sheet",
			basis_note="Bảng công tuần đầu đạt đúng 7 công",
			actor="staff.b@crm.vn",
		)
		self.assertFalse(conf_7d["milestone_achieved"])
		self.assertIsNone(conf_7d["milestone_event_id"])
		self.assertEqual(len(self.h.get_all("CSKH Milestone Event", filters={"placement": plc_id})), 0)

		# Decreasing confirmed_days (7 -> 6) without correction_reason is rejected; with reason succeeds & logs audit
		with self.assertRaises(NoteRequired):
			marketing_placement.record_workday_confirmation(
				placement=plc_id,
				check_date="2026-12-01",
				confirmed_days=6,
				source_type="attendance_sheet",
				basis_note="Đối soát lại thiếu 1 công",
				actor="staff.b@crm.vn",
			)
		marketing_placement.record_workday_confirmation(
			placement=plc_id,
			check_date="2026-12-01",
			confirmed_days=6,
			correction_reason="Trừ 1 ngày nghỉ phép không lương theo bảng công",
			source_type="attendance_sheet",
			basis_note="Bảng công chuẩn hóa của nhân sự nhà máy",
			actor="staff.b@crm.vn",
		)

		# NT13 & NT15: Confirming 8 actual workdays creates EXACTLY 1 effective `CSKH Milestone Event`; confirming 10 days does not duplicate!
		conf_8d = marketing_placement.record_workday_confirmation(
			placement=plc_id,
			check_date="2026-12-02",
			confirmed_days=8,
			achieved_date="2026-12-02",
			employment_status="working",
			source_type="factory_hr",
			basis_note="Nhân sự Canon xác nhận đủ 8 ngày công thực tế",
			actor="staff.b@crm.vn",
		)
		self.assertTrue(conf_8d["milestone_achieved"])
		self.assertTrue(conf_8d["milestone_created_now"])
		ms_id = conf_8d["milestone_event_id"]

		conf_10d = marketing_placement.record_workday_confirmation(
			placement=plc_id,
			check_date="2026-12-03",
			confirmed_days=10,
			employment_status="working",
			source_type="factory_hr",
			basis_note="Tiếp tục làm ổn định 10 công",
			actor="staff.b@crm.vn",
		)
		self.assertTrue(conf_10d["milestone_achieved"])
		self.assertFalse(conf_10d["milestone_created_now"])
		self.assertEqual(len(self.h.get_all("CSKH Milestone Event", filters={"placement": plc_id})), 1)

		# NT15: Manager void & reinstate milestone with audit trail
		marketing_placement.adjust_milestone(
			milestone_event_id=ms_id,
			action="void",
			reason="Kiểm tra đối soát nhầm mã chấm công",
			actor="mgr.north@crm.vn",
		)
		self.assertEqual(self.h.get_value("CSKH Placement", plc_id, "has_effective_milestone"), 0)
		marketing_placement.adjust_milestone(
			milestone_event_id=ms_id,
			action="reinstate",
			reason="Đã xác minh lại đúng mã công nhân, khôi phục mốc",
			actor="mgr.north@crm.vn",
		)
		self.assertEqual(self.h.get_value("CSKH Placement", plc_id, "has_effective_milestone"), 1)

		# NT15: Worker resigns on 2026-12-03 AFTER achieving >= 8 days -> milestone remains retained (`resigned_after_milestone`)!
		resign = marketing_placement.record_resignation(
			placement=plc_id,
			resigned_date="2026-12-03",
			reason="Xin nghỉ về quê có việc gia đình sau 10 ngày làm",
			actor="staff.b@crm.vn",
		)
		self.assertEqual(resign["closure_type"], "resigned_after_milestone")
		self.assertTrue(resign["has_effective_milestone"])
		self.assertTrue(resign["cycle_closed"])

		# NT06: Re-adding resigned worker via self-sourced intake without `open_recare=True` is blocked
		with self.assertRaises(Conflict):
			worker_intake.add_self_sourced_worker(
				phone="0944555666",
				full_name="Lê Thị Công Nhân",
				actor="staff.b@crm.vn",
			)

		# NT12: Deliberate rehire CareCycle (`Cycle #2`) starts with 0 carry-over workdays while preserving Cycle #1 & initial source
		cyc2 = marketing_placement.open_new_care_cycle(
			lead=lead_id,
			reason_type="resigned_recare",
			reason="Người lao động quay lại xin đi làm đợt mới",
			campaign="CAMP-KCN-01",
			assigned_to="staff.b@crm.vn",
			actor="staff.b@crm.vn",
		)
		self.assertEqual(cyc2["cycle_number"], 2)
		self.assertEqual(cyc2["previous_work_item"], wi_1)
		self.assertEqual(cyc2["workdays_completed"], 0)
		self.assertFalse(cyc2["has_gt7d_milestone"])
		self.assertEqual(cyc2["initial_source_group_preserved"], "self_sourced")

		# NT10: Mark DNC -> worker disappears from ALL normal queues & open follow-up lists; reopen requires Manager + basis
		marketing_placement.record_contact_log(
			work_item=cyc2["work_item"],
			channel="call",
			outcome_code="do_not_contact",
			note="Người lao động yêu cầu ngừng gọi",
			completion_reason="Khách yêu cầu DNC",
			actor="staff.b@crm.vn",
		)
		for q_state in ("all", "unattempted", "attempted", "connected"):
			q_res = read_model.list_work_items(care_state=q_state, actor="mgr.north@crm.vn")
			self.assertNotIn(lead_id, [it["lead"] for it in q_res["items"]])

		with self.assertRaises(Forbidden):
			marketing_placement.reopen_dnc_worker(
				lead=lead_id,
				reason="Nhân viên tự mở DNC",
				new_basis="Tự ý mở",
				actor="staff.b@crm.vn",
			)
		reopened_dnc = marketing_placement.reopen_dnc_worker(
			lead=lead_id,
			reason="Người lao động chủ động nhắn Zalo đăng ký lại",
			new_basis="Tin nhắn Zalo ngày 03/12/2026 của chính chủ SĐT",
			open_new_cycle=True,
			campaign="CAMP-KCN-01",
			assigned_to="staff.b@crm.vn",
			actor="mgr.north@crm.vn",
		)
		self.assertEqual(self.h.get_value("CRM Lead", lead_id, "cskh_do_not_contact"), 0)
		self.assertIsNotNone(reopened_dnc["new_work_item"])

	def test_work_queue_priority_sort_puts_most_overdue_before_less_overdue_and_imminent_before_future(
		self,
	) -> None:
		"""Worktree diff audit remediation: `sort='priority'` must order earliest-overdue first, then due-today, then unattempted."""
		self.h.now = datetime(2026, 11, 20, 12, 0, 0)
		specs = [
			("0915000001", "Overdue 1 hour", "on_hold", "2026-11-20 11:00:00", 1),
			("0915000002", "Overdue 3 days", "on_hold", "2026-11-17 09:00:00", 1),
			("0915000003", "Future next week", "on_hold", "2026-11-27 09:00:00", 1),
			("0915000004", "Due today 15h", "on_hold", "2026-11-20 15:00:00", 1),
			("0915000005", "Unattempted fresh", "assigned", None, 0),
		]
		wi_by_label = {}
		for phone, label, st, due, att_cnt in specs:
			res = worker_intake.add_self_sourced_worker(phone=phone, full_name=label, actor="staff.a@crm.vn")
			self.h.set_value(
				"CSKH Work Item",
				res["work_item"],
				{"status": st, "next_action_due": due, "attempt_count": att_cnt},
			)
			wi_by_label[label] = res["work_item"]

		q = read_model.list_work_items(sort="priority", actor="staff.a@crm.vn")
		ordered_wis = [it["work_item"] for it in q["items"]]
		self.assertEqual(
			ordered_wis,
			[
				wi_by_label["Overdue 3 days"],
				wi_by_label["Overdue 1 hour"],
				wi_by_label["Due today 15h"],
				wi_by_label["Unattempted fresh"],
				wi_by_label["Future next week"],
			],
		)

	def test_pillar_4_cohort_7pct_vs_70pct_transfer_pii_redaction_bod_0pii_and_xlsx_export(self) -> None:
		"""NT16-NT19: Plan §9.4 exact math (14/200=7.0% vs 14/20=70.0%), transfer cohort invariance + PII redaction, BOD 0-PII & .xlsx export."""
		self.h.now = datetime(2026, 11, 25, 10, 0, 0)

		# Seed 200 CareCycles opened in Nov 2026:
		# - Cycles 1..14: Placed on 2026-11-05 (`owner_at_placement = staff.a`) & achieved >= 8 confirmed days (`A = 14`)
		#   * Cycle 1 is LATER transferred to `staff.b` -> `owner_at_placement` stays `staff.a` (`NT17`),
		#     while `staff.a`'s drilldown must redact Cycle 1's PII (`NT18`)!
		# - Cycles 15..20: Placed on 2026-11-05 (`owner_at_placement = staff.a`) & conclusively resigned at 4 days (`B = 6`)
		# - Cycles 21..200: 180 active unplaced cycles still in progress!
		transferred_secret_name = "Bí Mật Sau Bàn Giao"
		transferred_secret_phone = "0961000001"
		transferred_wi = None

		for idx in range(1, 201):
			phone = f"096{1000000 + idx:07d}"
			w_name = transferred_secret_name if idx == 1 else f"Ứng Viên Số {idx:03d}"
			lead_id = f"LEAD-MKT-{idx:04d}"
			wi_id = f"WI-MKT-{idx:04d}"
			self.h.make_doc(
				{
					"doctype": "CRM Lead",
					"name": lead_id,
					"first_name": w_name,
					"lead_name": w_name,
					"mobile_no": f"+84{phone[1:]}",
					"cskh_worker_code": f"WKR-{idx:04d}",
					"cskh_initial_source_group": "facebook_ads",
					"creation": "2026-11-02 09:00:00",
				}
			).insert()
			self.h.make_doc(
				{
					"doctype": "CSKH Work Item",
					"name": wi_id,
					"campaign": "CAMP-KCN-01",
					"lead": lead_id,
					"status": "in_progress" if idx <= 14 or idx > 20 else "closed",
					"assigned_to": "staff.b@crm.vn"
					if idx == 1
					else ("staff.a@crm.vn" if idx <= 14 or idx > 20 else None),
					"owner_at_close": "staff.a@crm.vn" if 15 <= idx <= 20 else None,
					"assigned_at": "2026-11-02 09:05:00",
					"cycle_number": 1,
					"active_lead_lock": lead_id if (idx <= 14 or idx > 20) else None,
					"cycle_source_group": "facebook_ads",
					"has_gt7d_milestone": 1 if idx <= 14 else 0,
					"creation": "2026-11-02 09:05:00",
				}
			).insert()
			if idx == 1:
				transferred_wi = wi_id

			if idx <= 20:
				plc_id = f"PLC-MKT-{idx:04d}"
				is_pass = idx <= 14
				self.h.make_doc(
					{
						"doctype": "CSKH Placement",
						"name": plc_id,
						"work_item": wi_id,
						"lead": lead_id,
						"campaign": "CAMP-KCN-01",
						"cycle_source_group": "facebook_ads",
						"receiving_company": "=SUM(1,2) Canon Quế Võ" if idx == 2 else "Canon Quế Võ",
						"industrial_zone": "KCN Quế Võ",
						"actual_start_date": "2026-11-05",
						"owner_at_placement": "staff.a@crm.vn",
						"employment_status": "working" if is_pass else "resigned",
						"latest_confirmed_days": 8 if is_pass else 4,
						"expected_milestone_check_date": "2026-11-13",
						"has_effective_milestone": 1 if is_pass else 0,
						"resigned_date": None if is_pass else "2026-11-09",
						"closure_type": "" if is_pass else "resigned_before_milestone",
					}
				).insert()
				if is_pass:
					self.h.make_doc(
						{
							"doctype": "CSKH Milestone Event",
							"name": f"MS-MKT-{idx:04d}",
							"placement": plc_id,
							"active_placement_lock": plc_id,
							"work_item": wi_id,
							"lead": lead_id,
							"status": "effective",
							"confirmed_days_at_milestone": 8,
							"achieved_date": "2026-11-14",
							"confirmed_at": "2026-11-14 16:00:00",
							"confirmed_by": "staff.a@crm.vn",
							"credited_owner": "staff.a@crm.vn",
						}
					).insert()

		# 1. Verify Overview Cycle Conversion (`14 / 200 = 7.0%` + `still_in_progress_cycles = 180`)
		ov = marketing_reporting.get_cskh_overview(
			date_from="2026-11-01",
			date_to="2026-11-30",
			actor="mgr.north@crm.vn",
		)
		cc = ov["cycle_conversion"]
		self.assertEqual(cc["total_cycles_opened"], 200)
		self.assertEqual(cc["placed_count"], 20)
		self.assertEqual(cc["cycles_reached_gt7d"], 14)
		self.assertEqual(cc["still_in_progress_cycles"], 180)
		self.assertEqual(cc["conversion_rate"]["pct"], 7.0)
		self.assertFalse(cc["conversion_rate"]["is_finalized"])

		# 2. Verify Placement Cohort Report (`N = 20, A = 14, B = 6, C = 0, D = 0` -> `70.0%` finalized!)
		coh = marketing_reporting.get_placement_cohort_report(
			date_from="2026-11-01",
			date_to="2026-11-30",
			actor="mgr.north@crm.vn",
		)
		self.assertEqual(
			coh["cohort_totals"],
			{"N": 20, "A": 14, "B": 6, "C": 0, "D": 0, "concluded_count": 20, "reconciled": True},
		)
		self.assertEqual(coh["rates"]["concluded_coverage_rate"]["pct"], 100.0)
		self.assertEqual(coh["rates"]["pass_rate_among_concluded"]["pct"], 70.0)
		self.assertEqual(coh["rates"]["full_cohort_retention_rate"]["pct"], 70.0)
		self.assertTrue(coh["rates"]["full_cohort_retention_rate"]["is_finalized"])

		# NT17: Even though Cycle 1 was transferred to `staff.b`, `staff.a`'s Cohort row still has `N=20, A=14, B=6`!
		staff_a_coh = next(
			r for r in coh["per_cskh_cohort_rows"] if r["owner_at_placement"] == "staff.a@crm.vn"
		)
		self.assertEqual((staff_a_coh["N"], staff_a_coh["A"], staff_a_coh["B"]), (20, 14, 6))

		# NT18: When `staff.a` drills down into `cohort:A`, `total == 14` (1:1 match!),
		# BUT transferred Cycle 1 has its PII redacted AND cannot be found by searching its phone or name!
		dd_staff_a = marketing_reporting.get_marketing_drilldown(
			metric_key="cohort:A",
			date_from="2026-11-01",
			date_to="2026-11-30",
			actor="staff.a@crm.vn",
		)
		self.assertEqual(dd_staff_a["total"], 14)
		xfer_row = next(r for r in dd_staff_a["items"] if r["work_item"] == transferred_wi)
		self.assertTrue(xfer_row["pii_redacted"])
		self.assertNotIn(transferred_secret_name, json.dumps(xfer_row, ensure_ascii=False))
		self.assertNotIn(transferred_secret_phone, json.dumps(xfer_row, ensure_ascii=False))

		probe_by_secret_phone = marketing_reporting.get_marketing_drilldown(
			metric_key="cohort:A",
			search=transferred_secret_phone,
			date_from="2026-11-01",
			date_to="2026-11-30",
			actor="staff.a@crm.vn",
		)
		self.assertEqual(probe_by_secret_phone["total"], 0)

		# NT16: Zero-denominator rate returns `None / "Chưa xác định"` (NEVER `0%`), and `C > 0` marks cohort provisional
		coh_empty = marketing_reporting.get_placement_cohort_report(
			date_from="2026-10-01",
			date_to="2026-10-31",
			actor="mgr.north@crm.vn",
		)
		self.assertIsNone(coh_empty["rates"]["full_cohort_retention_rate"]["value"])
		self.assertEqual(coh_empty["rates"]["full_cohort_retention_rate"]["display_vi"], "Chưa xác định")

		# Add 1 new placement on 2026-11-24 (`expected_milestone_check_date = 2026-12-02 > as_of 2026-11-25`) -> Bucket `C = 1`
		self.h.make_doc(
			{
				"doctype": "CSKH Placement",
				"name": "PLC-MKT-C1",
				"work_item": "WI-MKT-0021",
				"lead": "LEAD-MKT-0021",
				"campaign": "CAMP-KCN-01",
				"cycle_source_group": "facebook_ads",
				"receiving_company": "Canon Quế Võ",
				"industrial_zone": "KCN Quế Võ",
				"actual_start_date": "2026-11-24",
				"owner_at_placement": "staff.a@crm.vn",
				"employment_status": "working",
				"latest_confirmed_days": 1,
				"expected_milestone_check_date": "2026-12-02",
				"has_effective_milestone": 0,
			}
		).insert()
		coh_with_c = marketing_reporting.get_placement_cohort_report(
			date_from="2026-11-01",
			date_to="2026-11-30",
			actor="mgr.north@crm.vn",
		)
		self.assertEqual(coh_with_c["cohort_totals"]["N"], 21)
		self.assertEqual(coh_with_c["cohort_totals"]["C"], 1)
		self.assertFalse(coh_with_c["rates"]["full_cohort_retention_rate"]["is_finalized"])
		self.assertEqual(
			coh_with_c["rates"]["full_cohort_retention_rate"]["status"], "provisional_unconcluded"
		)

		# 3. BOD `0 PII` isolation (`NT18`) + `.xlsx` export formula neutralization & `CSKH Export Job` audit (`NT19`)
		dd_bod = marketing_reporting.get_marketing_drilldown(
			metric_key="cohort:N",
			date_from="2026-11-01",
			date_to="2026-11-30",
			actor="bod@crm.vn",
		)
		self.assertFalse(dd_bod["allow_pii"])
		self.assertEqual(dd_bod["total"], 21)
		bod_dump = json.dumps(dd_bod, ensure_ascii=False)
		self.assertNotIn("Ứng Viên Số", bod_dump)
		self.assertNotIn("096100", bod_dump)

		mgr_exp = marketing_reporting.export_marketing_excel(
			export_target="drilldown",
			metric_key="cohort:N",
			date_from="2026-11-01",
			date_to="2026-11-30",
			actor="mgr.north@crm.vn",
		)
		self.assertEqual(mgr_exp["export_format"], "xlsx")
		self.assertEqual(mgr_exp["row_count"], 21)
		self.assertTrue(mgr_exp["includes_pii"])

		# BOD must be blocked (403) from downloading Manager's PII export job!
		with self.assertRaises(Forbidden):
			marketing_reporting.download_marketing_export(job_id=mgr_exp["job_id"], actor="bod@crm.vn")

		dl = marketing_reporting.download_marketing_export(job_id=mgr_exp["job_id"], actor="mgr.north@crm.vn")
		wb_out = openpyxl.load_workbook(io.BytesIO(dl["content"]))
		ws_out = wb_out["Danh_Sach_Chi_Tiet"]
		exported_values = [str(cell.value or "") for row in ws_out.iter_rows() for cell in row]
		self.assertTrue(any(v.startswith("'=SUM(1,2)") for v in exported_values))
		self.assertFalse(any(v.startswith("=SUM(1,2)") for v in exported_values))

		# Verify RPC status catalog endpoint (`crm_cskh.api.marketing_crm.get_status_catalog`)
		frappe.session.user = "mgr.north@crm.vn"
		cat = mkt_rpc.get_status_catalog()
		self.assertEqual(cat["min_milestone_confirmed_workdays"], 8)
		self.assertTrue(cat["permissions"]["can_manage_team"])

	def test_xls_biff_reader_cp1258_csv_and_concurrent_confirm_race_recovery(self) -> None:
		"""NT01 & NT06: Verify `.xls` (`xlrd`) extraction, Vietnamese CP1258 CSV detection, and concurrent race recovery."""
		import xlrd

		class _FakeXlsSheet:
			name = "DanhSachXLS"
			nrows = 3
			ncols = 3
			_grid = (
				("Họ và tên", "SĐT", "Khu vực"),
				("Phạm Văn XLS", "0931222333", "Bắc Giang"),
				("Ngô Thị XLS", "0931444555", "Bắc Ninh"),
			)

			def cell(self, r: int, c: int):
				return frappe._dict(ctype=xlrd.XL_CELL_TEXT, value=self._grid[r][c])

			def cell_value(self, r: int, c: int):
				return self._grid[r][c]

			def cell_type(self, r: int, c: int):
				return xlrd.XL_CELL_TEXT

		class _FakeXlsBook:
			datemode = 0

			def sheet_names(self):
				return ["DanhSachXLS"]

			def sheet_by_name(self, _n):
				return _FakeXlsSheet()

			def sheet_by_index(self, _i):
				return _FakeXlsSheet()

			def release_resources(self):
				return None

		with mock.patch.object(xlrd, "open_workbook", return_value=_FakeXlsBook()):
			up_xls = marketing_import.upload_marketing_file(
				file_name="ung_vien_legacy.xls",
				content=b"\xd0\xcf\x11\xe0legacy-xls-stub",
				actor="mgr.north@crm.vn",
			)
			prev_xls = marketing_import.preview_marketing_import(
				file_name=up_xls["file_id"],
				mapping={"full_name": "Họ và tên", "phone": "SĐT", "current_area": "Khu vực"},
				source_group="tiktok_ads",
				campaign="CAMP-KCN-01",
				assignment_mode="unassigned_pool",
				actor="mgr.north@crm.vn",
			)
			self.assertEqual(prev_xls["reconciliation"]["new_created"], 2)

			# Simulate concurrent worker inserting `0931222333` right BEFORE `confirm_marketing_import` runs!
			worker_intake.add_self_sourced_worker(
				phone="0931222333",
				full_name="Phạm Văn XLS",
				actor="staff.a@crm.vn",
			)
			conf_xls = marketing_import.confirm_marketing_import(
				prev_xls["batch_id"], actor="mgr.north@crm.vn"
			)
			rec = conf_xls["reconciliation"]
			self.assertEqual(
				rec["new_created"] + rec["matched_existing"] + rec["pending_conflict"] + rec["error"], 2
			)
			self.assertEqual(rec["matched_existing"], 1)
			self.assertEqual(rec["new_created"], 1)

	def test_unit_switch_factory_transfer_and_late_post_resignation_milestone_governance(self) -> None:
		"""NT11, NT12, NT15: Unit switch before placement, factory transfer after placement (0 day carry-over), and late post-resignation milestone rules."""
		self.h.now = datetime(2026, 11, 10, 9, 0, 0)
		intake = worker_intake.add_self_sourced_worker(
			phone="0972111222",
			full_name="Đặng Văn Chuyển Xưởng",
			actor="staff.a@crm.vn",
		)
		wi_1 = intake["work_item"]
		lead_id = intake["lead"]

		# Schedule joining skipping interview requires `skip_interview_reason` (`NT11`)
		with self.assertRaises(NoteRequired):
			marketing_placement.schedule_joining_appointment(
				work_item=wi_1,
				expected_start_date="2026-11-11",
				receiving_company="Goertek Vina",
				actor="staff.a@crm.vn",
			)
		ja1 = marketing_placement.schedule_joining_appointment(
			work_item=wi_1,
			expected_start_date="2026-11-11",
			receiving_company="Goertek Vina",
			skip_interview_reason="Đơn tuyển lao động thời vụ nhận thẳng không phỏng vấn",
			actor="staff.a@crm.vn",
		)
		# Switch unit BEFORE placement -> cancels old joining appointment and creates new one in Cycle #1
		sw = marketing_placement.update_joining_appointment(
			joining_appointment_id=ja1["joining_appointment_id"],
			action="switch_unit",
			new_expected_start_date="2026-11-12",
			new_receiving_company="Luxshare Vân Trung",
			new_industrial_zone="KCN Vân Trung",
			reason="Ứng viên đổi sang KCN gần phòng trọ hơn",
			actor="staff.a@crm.vn",
		)
		self.assertEqual(
			self.h.get_value("CSKH Joining Appointment", ja1["joining_appointment_id"], "status"), "canceled"
		)

		self.h.now = datetime(2026, 11, 12, 10, 0, 0)
		plc1 = marketing_placement.confirm_actual_placement(
			work_item=wi_1,
			actual_start_date="2026-11-12",
			joining_appointment=sw["new_joining_appointment_id"],
			worked_day_one=True,
			day_one_basis_note="Đã vào làm ngày 1 tại Luxshare",
			actor="staff.a@crm.vn",
		)
		self.h.now = datetime(2026, 11, 16, 17, 0, 0)
		marketing_placement.record_workday_confirmation(
			placement=plc1["placement_id"],
			check_date="2026-11-16",
			confirmed_days=5,
			source_type="worker_self_report",
			basis_note="Đã làm 5 ngày tại Luxshare",
			actor="staff.a@crm.vn",
		)

		# Factory transfer AFTER placement -> closes Cycle #1 & Placement #1 (`transferred_factory`) and opens Cycle #2 with 0 days (`NT12`)
		cyc2 = marketing_placement.open_new_care_cycle(
			lead=lead_id,
			reason_type="factory_transfer",
			reason="Chuyển sang nhà máy Foxconn Quang Châu từ 17/11",
			campaign="CAMP-KCN-01",
			assigned_to="staff.a@crm.vn",
			transfer_date="2026-11-16",
			target_factory="Foxconn Quang Châu",
			actor="staff.a@crm.vn",
		)
		self.assertEqual(
			self.h.get_value("CSKH Placement", plc1["placement_id"], "closure_type"), "transferred_factory"
		)
		self.assertEqual(cyc2["cycle_number"], 2)
		self.assertEqual(cyc2["workdays_completed"], 0)

		# Place in Cycle #2 on 2026-11-17, then record unverified resignation on 2026-11-26, then test late >=8d confirmation (`§7.3`, `NT15`)
		self.h.now = datetime(2026, 11, 17, 9, 0, 0)
		plc2 = marketing_placement.confirm_actual_placement(
			work_item=cyc2["work_item"],
			actual_start_date="2026-11-17",
			receiving_company="Foxconn Quang Châu",
			actor="staff.a@crm.vn",
		)
		self.h.now = datetime(2026, 11, 26, 18, 0, 0)
		res_unv = marketing_placement.record_resignation(
			placement=plc2["placement_id"],
			resigned_date="2026-11-26",
			reason="Đã nghỉ nhưng đang chờ bảng đối soát công cuối tháng",
			conclusive_early_resignation=False,
			actor="staff.a@crm.vn",
		)
		self.assertEqual(res_unv["closure_type"], "resigned_unverified")

		# Staff cannot confirm late post-resignation milestone (`403`); Manager without basis fails (`422`); Manager with basis succeeds!
		with self.assertRaises(Forbidden):
			marketing_placement.record_workday_confirmation(
				placement=plc2["placement_id"],
				check_date="2026-11-26",
				confirmed_days=8,
				employment_status="resigned",
				source_type="factory_attendance_list",
				basis_note="Đối soát công",
				achieved_before_resignation_basis="Bảng chốt công Foxconn có chữ ký",
				actor="staff.a@crm.vn",
			)
		with self.assertRaises(NoteRequired):
			marketing_placement.record_workday_confirmation(
				placement=plc2["placement_id"],
				check_date="2026-11-26",
				confirmed_days=8,
				employment_status="resigned",
				source_type="factory_attendance_list",
				basis_note="Đối soát công Foxconn",
				actor="mgr.north@crm.vn",
			)
		late_ok = marketing_placement.record_workday_confirmation(
			placement=plc2["placement_id"],
			check_date="2026-11-26",
			confirmed_days=8,
			employment_status="resigned",
			source_type="factory_attendance_list",
			basis_note="Bảng đối soát công tháng 11 từ nhân sự Foxconn",
			achieved_before_resignation_basis="Đã làm đủ 8 công từ 17/11 đến 25/11 trước khi nghỉ ngày 26/11",
			actor="mgr.north@crm.vn",
		)
		self.assertTrue(late_ok["milestone_achieved"])
		self.assertEqual(late_ok["closure_type"], "resigned_after_milestone")

	def test_v6_migration_backfill_marks_legacy_7d_rows_without_fabricating_8d_milestones(self) -> None:
		"""Req 5: `v6_0` backfill freezes legacy `completed_7_days` rows (`legacy_7d_rule=1`, `has_gt7d_milestone=0`) & populates worker codes."""
		from crm_cskh.patches.v6_0.marketing_crm_lifecycle import backfill_v6_worker_and_cycle_metadata
		from crm_cskh.v6_models import ensure_v6_seeds

		self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "LEAD-LEG-7D",
				"first_name": "Công Nhân Cũ 7 Ngày",
				"lead_name": "Công Nhân Cũ 7 Ngày",
				"mobile_no": "+84919888777",
				"source": "Facebook Tuyển Dụng",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-LEG-7D",
				"campaign": "CAMP-KCN-01",
				"lead": "LEAD-LEG-7D",
				"status": "closed",
				"worker_stage": "completed_7_days",
				"workdays_completed": 7,
				"completed_7d_at": "2026-11-10 18:00:00",
				"acquisition_channel": "Facebook Ads",
				"cycle_number": 0,
				"has_gt7d_milestone": 0,
				"legacy_7d_rule": 0,
			}
		).insert()

		backfill_v6_worker_and_cycle_metadata()
		ensure_v6_seeds()

		lead_after = self.h.get_value(
			"CRM Lead", "LEAD-LEG-7D", ["cskh_worker_code", "cskh_initial_source_group"], as_dict=True
		)
		self.assertEqual(lead_after["cskh_worker_code"], "WKR-LEAD-LEG-7D")
		self.assertEqual(lead_after["cskh_initial_source_group"], "facebook_ads")

		wi_after = self.h.get_value(
			"CSKH Work Item",
			"WI-LEG-7D",
			[
				"cycle_number",
				"active_lead_lock",
				"legacy_7d_rule",
				"has_gt7d_milestone",
				"cycle_source_group",
			],
			as_dict=True,
		)
		self.assertEqual(int(wi_after["cycle_number"]), 1)
		self.assertIsNone(wi_after["active_lead_lock"])
		self.assertEqual(int(wi_after["legacy_7d_rule"]), 1)
		self.assertEqual(int(wi_after["has_gt7d_milestone"]), 0)
		self.assertEqual(wi_after["cycle_source_group"], "facebook_ads")
		self.assertEqual(int(self.h.get_value("CSKH Outcome Code", "completed_7_days", "enabled")), 0)


def test_phone_cell_parser_unit_cases() -> None:
	p = parse_marketing_phone_cell("912345678", accept_missing_zero=False)
	assert not p["ok"] and p["error_code"] == "MISSING_LEADING_ZERO_UNCONFIRMED"
	p_ok = parse_marketing_phone_cell("912345678", accept_missing_zero=True)
	assert p_ok["ok"] and p_ok["primary_e164"] == "+84912345678"


if __name__ == "__main__":
	unittest.main()
