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
import tempfile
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

from crm_cskh.api import campaigns as campaigns_api
from crm_cskh.api import marketing_crm as mkt_rpc
from crm_cskh.api import ownership as ownership_api
from crm_cskh.p1_models import Campaign, WorkItem
from crm_cskh.services import (
	contact_attempt,
	correction,
	followup,
	lead_sources,
	marketing_import,
	marketing_placement,
	marketing_reporting,
	ownership,
	read_model,
	runtime_cache,
	source_assignment,
	worker_intake,
	worker_lifecycle,
)
from crm_cskh.services.errors import (
	Conflict,
	DoNotContact,
	Forbidden,
	InvalidRequest,
	NoteRequired,
	NotFound,
	OutcomeNotCompatible,
)
from crm_cskh.services.phone_identity import parse_marketing_phone_cell


class _SqliteFrappeHarness:
	"""Relational SQLite adapter implementing Frappe's `frappe.db` + `Document` API with real SQL constraints."""

	SCHEMA_DDL = """
	CREATE TABLE `tabUser` (
		`name` TEXT PRIMARY KEY, `full_name` TEXT, `enabled` INTEGER DEFAULT 1,
		`time_zone` TEXT DEFAULT 'Asia/Ho_Chi_Minh', `user_image` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabHas Role` (
		`name` TEXT PRIMARY KEY, `parent` TEXT, `parenttype` TEXT DEFAULT 'User', `role` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCRM Sales Hierarchy` (
		`name` TEXT PRIMARY KEY, `user` TEXT, `full_name` TEXT, `reports_to` TEXT, `parent_crm_sales_hierarchy` TEXT,
		`is_group` INTEGER DEFAULT 0, `lft` INTEGER, `rgt` INTEGER, `enabled` INTEGER DEFAULT 1,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCRM Lead Source` (
		`name` TEXT PRIMARY KEY, `source_name` TEXT UNIQUE,
		`cskh_source_group` TEXT, `cskh_normalized_name_key` TEXT UNIQUE,
		`owner` TEXT, `modified_by` TEXT, `creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Distribution Run` (
		`name` TEXT PRIMARY KEY, `campaign` TEXT, `idempotency_key` TEXT UNIQUE,
		`rule_version` INTEGER DEFAULT 1, `selection_fingerprint` TEXT,
		`status` TEXT DEFAULT 'planned', `preview_json` TEXT, `actual_json` TEXT,
		`state_json` TEXT, `expires_at` TEXT, `started_at` TEXT, `finished_at` TEXT,
		`error` TEXT, `lease_expires_at` TEXT, `progress` INTEGER DEFAULT 0,
		`source_group` TEXT, `source_detail` TEXT, `import_batch` TEXT,
		`assignment_mode` TEXT, `requested_by` TEXT, `team_scope` TEXT,
		`owner` TEXT, `modified_by` TEXT, `creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCRM Lead` (
		`name` TEXT PRIMARY KEY, `first_name` TEXT, `last_name` TEXT, `lead_name` TEXT,
		`mobile_no` TEXT, `phone` TEXT, `email` TEXT, `source` TEXT, `status` TEXT DEFAULT 'New', `lead_owner` TEXT,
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
		`name` TEXT PRIMARY KEY, `code` TEXT UNIQUE, `title` TEXT, `description` TEXT,
		`status` TEXT DEFAULT 'Active', `team_scope` TEXT, `rule_version` INTEGER DEFAULT 1,
		`selection_json` TEXT, `started_at` TEXT, `ended_at` TEXT,
		`factory_name` TEXT, `industrial_zone` TEXT, `recruitment_criteria` TEXT,
		`target_workdays` INTEGER DEFAULT 8, `allow_self_sourced` INTEGER DEFAULT 1,
		`conversion_outcome_codes` TEXT, `creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Assignment Rule` (
		`name` TEXT PRIMARY KEY, `campaign` TEXT, `user` TEXT, `team` TEXT,
		`weight` INTEGER DEFAULT 1, `capacity_limit` INTEGER DEFAULT 0,
		`enabled` INTEGER DEFAULT 1, `version` INTEGER DEFAULT 1,
		`effective_from` TEXT, `effective_to` TEXT,
		`creation` TEXT, `modified` TEXT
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
		`p3_enabled` INTEGER DEFAULT 1,
		`p3_reporting_enabled` INTEGER DEFAULT 1,
		`p3_sla_enabled` INTEGER DEFAULT 1,
		`qa_enabled` INTEGER DEFAULT 0,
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
		`attribution_status` TEXT DEFAULT 'authoritative',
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
		`cskh_work_item` TEXT, `cskh_is_followup` INTEGER DEFAULT 0,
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
		`attached_to_doctype` TEXT, `attached_to_name` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH KPI Run` (
		`name` TEXT PRIMARY KEY, `period_type` TEXT, `period_key` TEXT,
		`from_date` TEXT, `to_date` TEXT, `campaign_filter` TEXT DEFAULT '',
		`scope_type` TEXT DEFAULT 'all', `scope_id` TEXT,
		`run_mode` TEXT DEFAULT 'full', `status` TEXT DEFAULT 'completed',
		`metric_version` TEXT DEFAULT 'cskh-metrics-v2', `as_of` TEXT,
		`source_watermark` TEXT, `is_latest_published` INTEGER DEFAULT 1,
		`is_restated` INTEGER DEFAULT 0, `restated_from_run` TEXT,
		`requested_by` TEXT, `creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH KPI Snapshot` (
		`name` TEXT PRIMARY KEY, `kpi_run` TEXT, `period_type` TEXT, `period_key` TEXT,
		`from_date` TEXT, `to_date` TEXT, `campaign_filter` TEXT DEFAULT '',
		`lead_source_filter` TEXT DEFAULT '',
		`scope_type` TEXT, `scope_id` TEXT, `scope_label` TEXT,
		`parent_team_id` TEXT, `parent_team_label` TEXT,
		`metric_version` TEXT DEFAULT 'cskh-metrics-v2', `is_latest_published` INTEGER DEFAULT 1,
		`active_staff_count` INTEGER DEFAULT 0, `distinct_work_items` INTEGER DEFAULT 0,
		`ownership_intervals_count` INTEGER DEFAULT 0, `work_items_touched` INTEGER DEFAULT 0,
		`contact_attempt_count` INTEGER DEFAULT 0, `connected_attempt_count` INTEGER DEFAULT 0,
		`metrics_json` TEXT, `attempt_breakdown_json` TEXT, `exclusion_counts_json` TEXT,
		`score_components_json` TEXT, `trend_series_json` TEXT, `extra_json` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Dirty Scope` (
		`name` TEXT PRIMARY KEY, `period_month` TEXT, `campaign` TEXT DEFAULT '',
		`status` TEXT DEFAULT 'pending', `reason` TEXT, `trigger_reference` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH SLA Obligation` (
		`name` TEXT PRIMARY KEY, `obligation_type` TEXT, `work_item` TEXT, `lead` TEXT,
		`campaign` TEXT, `owner_user` TEXT, `team_at_obligation` TEXT,
		`attribution_status` TEXT DEFAULT 'authoritative', `status` TEXT DEFAULT 'open',
		`started_at` TEXT, `original_due_at` TEXT, `effective_due_at` TEXT,
		`fulfilled_at` TEXT, `breached_at` TEXT, `is_paused` INTEGER DEFAULT 0,
		`informational_only` INTEGER DEFAULT 0, `followup_task` TEXT, `reschedule_seq` INTEGER DEFAULT 0,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH QA Review` (
		`name` TEXT PRIMARY KEY, `work_item` TEXT, `campaign` TEXT, `reviewed_staff` TEXT,
		`team_at_review` TEXT, `status` TEXT DEFAULT 'draft', `cohort_type` TEXT DEFAULT 'random_sample',
		`passed` INTEGER DEFAULT 0, `reviewed_at` TEXT, `feedback_summary` TEXT,
		`creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Working Calendar` (
		`name` TEXT PRIMARY KEY, `title` TEXT, `timezone` TEXT DEFAULT 'Asia/Ho_Chi_Minh',
		`enabled` INTEGER DEFAULT 1, `is_default` INTEGER DEFAULT 1,
		`workdays_json` TEXT, `holidays_json` TEXT, `creation` TEXT, `modified` TEXT
	);
	CREATE TABLE `tabCSKH Team Membership History` (
		`name` TEXT PRIMARY KEY, `user` TEXT, `team_node` TEXT,
		`effective_from` TEXT, `effective_to` TEXT, `creation` TEXT, `modified` TEXT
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
		self.validate_models = False
		self._refresh_schema_cache()
		self._seed_base_records()

	_JSON_COLS_CACHE: dict[str, list[str]] | None = None
	_CF_SELECT_CACHE: dict[tuple[str, str], set[str]] | None = None

	def _refresh_schema_cache(self) -> None:
		# Sync every real DocType JSON & custom_field.json column into SQLite so schema drift is impossible!
		import glob

		if _SqliteFrappeHarness._JSON_COLS_CACHE is None or _SqliteFrappeHarness._CF_SELECT_CACHE is None:
			doctype_glob = os.path.join(_APP_ROOT, "crm_cskh", "crm_cskh", "doctype", "*", "*.json")
			parsed_cols: dict[str, list[str]] = {}
			parsed_selects: dict[tuple[str, str], set[str]] = {}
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
						if cf.get("fieldtype") == "Select" and cf.get("options") is not None:
							parsed_selects[(dt_name, fname)] = set(str(cf["options"]).split("\n"))
			_SqliteFrappeHarness._JSON_COLS_CACHE = parsed_cols
			_SqliteFrappeHarness._CF_SELECT_CACHE = parsed_selects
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
		for u, rset in self.roles_by_user.items():
			self.make_doc({"doctype": "User", "name": u, "full_name": f"User {u}", "enabled": 1}).insert()
			for rname in sorted(rset):
				self.make_doc(
					{"doctype": "Has Role", "parent": u, "parenttype": "User", "role": rname}
				).insert()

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
		q = re.sub(r"\b(?:use|force)\s+index\s*\([^)]+\)", "", q, flags=re.IGNORECASE)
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
		self,
		doctype: str,
		filters,
		fieldname="name",
		as_dict: bool = False,
		order_by: str | None = None,
		cache: bool = False,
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
				if is_existing:
					object.__setattr__(self, "_doc_before_save", frappe._dict(init_d))

			def __getattr__(self, key):
				try:
					return super().__getattr__(key)
				except AttributeError:
					dt_name = self.get("doctype")
					if dt_name and key in harness._cols_cache.get(dt_name, ()):
						return None
					raise

			def set(self, k, v):
				self[k] = v

			def is_new(self) -> bool:
				return bool(self.get("__islocal"))

			def get_doc_before_save(self):
				return getattr(self, "_doc_before_save", None)

			def _validate_custom_selects(self):
				dt_name = self.get("doctype")
				if not dt_name or not _SqliteFrappeHarness._CF_SELECT_CACHE:
					return
				for (sel_dt, fname), allowed in _SqliteFrappeHarness._CF_SELECT_CACHE.items():
					if sel_dt != dt_name:
						continue
					val = self.get(fname)
					if val is not None and str(val) not in allowed:
						raise frappe.ValidationError(
							f"{dt_name}.{fname}: giá trị Select không hợp lệ {val!r} (cho phép: {sorted(allowed)})"
						)

			def _run_model_validate(self):
				self._validate_custom_selects()
				if not harness.validate_models:
					return
				dt_name = self.get("doctype")
				if dt_name == "CSKH Campaign":
					Campaign.validate(self)
				elif dt_name == "CSKH Work Item":
					WorkItem.validate(self)

			def set_new_name(self):
				if not self.get("name"):
					dt = self["doctype"]
					if dt == "CSKH Referrer" and self.get("referrer_code"):
						self["name"] = str(self["referrer_code"])
					elif dt == "CSKH Receiving Unit" and self.get("unit_code"):
						self["name"] = str(self["unit_code"])
					elif dt == "CSKH Outcome Code" and self.get("code"):
						self["name"] = str(self["code"])
					elif dt == "CSKH Campaign" and self.get("code"):
						self["name"] = str(self["code"])
					elif dt == "CRM Lead Source" and self.get("source_name"):
						self["name"] = str(self["source_name"])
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
				self.pop("__islocal", None)
				return self

			def insert(self, ignore_permissions: bool = False, ignore_links: bool = False):
				if self.get("doctype") == "CRM Lead Source":
					from crm_cskh.v6_models import validate_crm_lead_source

					validate_crm_lead_source(self)
				self._validate_custom_selects()
				return self.db_insert()

			def save(self, ignore_permissions: bool = False):
				self._run_model_validate()
				if self.is_new():
					return self.db_insert()
				dt = self["doctype"]
				valid_cols = [c for c in self.keys() if c != "name" and harness.has_column(dt, c)]
				updates = {c: self[c] for c in valid_cols}
				harness.set_value(dt, self["name"], updates, update_modified=True)
				return self

			def get_content(self):
				if self["doctype"] == "File" and self["name"] in harness.file_blobs:
					return harness.file_blobs[self["name"]]
				return self.get("content")

			def as_dict(self):
				return dict(self)

			def reload(self):
				fresh = harness.get_doc(self["doctype"], self["name"])
				self.update(fresh)
				return self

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
			get_single_value=lambda dt, field: (
				1 if (dt, field) == ("FCRM Settings", "enable_sales_hierarchy") else None
			),
			get_all=self.h.get_all,
			count=lambda dt, filters=None: len(self.h.get_all(dt, filters=filters))
			if self.h.table_exists(dt)
			else 0,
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
				mock.patch.object(frappe, "message_log", [], create=True),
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
			ownership,
			read_model,
			followup,
			contact_attempt,
			correction,
			lead_sources,
			source_assignment,
			worker_intake,
			worker_lifecycle,
		):
			if hasattr(mod, "now_datetime"):
				self.patchers.append(mock.patch.object(mod, "now_datetime", lambda: self.h.now))
		for p in self.patchers:
			p.start()
		self.h.validate_models = True

	def _as_user(self, user: str) -> None:
		frappe.session.user = user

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

	def _seed_dev_demo_accounts(self) -> None:
		"""Seed exact DEV accounts & hierarchy from `deploy/dev/seed/seed_demo.py` plus an unscoped Sales Manager."""
		dev_users = {
			"bod.viewer@dev.local": ("BOD Viewer", {"CSKH BOD Viewer"}),
			"crm.admin@dev.local": ("CRM Admin", {"CSKH CRM Admin"}),
			"team1.leader@dev.local": ("Team1 Leader", {"Sales Manager", "Sales User"}),
			"staff.a@dev.local": ("Staff A", {"Sales User"}),
			"staff.b@dev.local": ("Staff B", {"Sales User"}),
			"team2.leader@dev.local": ("Team2 Leader", {"Sales Manager", "Sales User"}),
			"staff.c@dev.local": ("Staff C", {"Sales User"}),
			"unscoped.mgr@dev.local": ("Unscoped Manager", {"Sales Manager", "Sales User"}),
		}
		for email, (fname, role_set) in dev_users.items():
			self.h.roles_by_user[email] = set(role_set)
			if not self.h.exists("User", email):
				self.h.make_doc({"doctype": "User", "name": email, "full_name": fname, "enabled": 1}).insert()
			for rname in sorted(role_set):
				if not self.h.exists("Has Role", {"parent": email, "role": rname}):
					self.h.make_doc(
						{"doctype": "Has Role", "parent": email, "parenttype": "User", "role": rname}
					).insert()

		# Disjoint nested-set intervals for Team 1 (20..25) and Team 2 (26..29)
		for h_node in (
			{
				"name": "Team1 Leader",
				"full_name": "Team1 Leader",
				"user": "team1.leader@dev.local",
				"is_group": 1,
				"lft": 20,
				"rgt": 25,
				"enabled": 1,
			},
			{
				"name": "Staff A",
				"full_name": "Staff A",
				"user": "staff.a@dev.local",
				"parent_crm_sales_hierarchy": "Team1 Leader",
				"reports_to": "Team1 Leader",
				"is_group": 0,
				"lft": 21,
				"rgt": 22,
				"enabled": 1,
			},
			{
				"name": "Staff B",
				"full_name": "Staff B",
				"user": "staff.b@dev.local",
				"parent_crm_sales_hierarchy": "Team1 Leader",
				"reports_to": "Team1 Leader",
				"is_group": 0,
				"lft": 23,
				"rgt": 24,
				"enabled": 1,
			},
			{
				"name": "Team2 Leader",
				"full_name": "Team2 Leader",
				"user": "team2.leader@dev.local",
				"is_group": 1,
				"lft": 26,
				"rgt": 29,
				"enabled": 1,
			},
			{
				"name": "Staff C",
				"full_name": "Staff C",
				"user": "staff.c@dev.local",
				"parent_crm_sales_hierarchy": "Team2 Leader",
				"reports_to": "Team2 Leader",
				"is_group": 0,
				"lft": 27,
				"rgt": 28,
				"enabled": 1,
			},
		):
			if not self.h.exists("CRM Sales Hierarchy", h_node["name"]):
				self.h.make_doc({"doctype": "CRM Sales Hierarchy", **h_node}).insert()

	def test_f_mkt_01_shared_v6_source_zero_cycle_meta_writes_and_idempotent_migration(self) -> None:
		"""F-MKT-01: Zero DDL/writes to `CSKH Marketing Cycle Meta`, idempotent migration, and historical 7d preservation."""
		from crm_cskh.patches.v6_0.marketing_crm_lifecycle import reconcile_and_migrate_legacy_cycle_meta
		from crm_cskh.v6_models import ensure_v6_indexes

		self._seed_dev_demo_accounts()
		self.assertFalse(self.h.table_exists("CSKH Marketing Cycle Meta"))
		ensure_v6_indexes()
		self.assertFalse(self.h.table_exists("CSKH Marketing Cycle Meta"))

		# UI/RPC lifecycle actions must NEVER create `tabCSKH Marketing Cycle Meta`
		frappe.session.user = "staff.a@dev.local"
		intake = worker_intake.add_self_sourced_worker(
			phone="0917000111",
			full_name="Nguyễn Văn Chuẩn V6",
			acquisition_channel="Facebook Ads",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
			request_id="req-fmkt01-live",
			actor="staff.a@dev.local",
		)
		mkt_rpc.lifecycle_action(
			work_item=intake["work_item"],
			action_type="schedule_interview",
			interview_date="2026-11-20",
			interview_time="08:30",
			target_factory="Canon Quế Võ",
		)
		self.assertFalse(self.h.table_exists("CSKH Marketing Cycle Meta"))

		# Now simulate a pre-existing legacy `tabCSKH Marketing Cycle Meta` table with:
		# (a) LEAD:* origin record, (b) >=8d cycle, and (c) historical 7-day rule cycle (`confirmed_workdays=7`).
		self.h.conn.execute(
			"""
			CREATE TABLE `tabCSKH Marketing Cycle Meta` (
				`name` TEXT PRIMARY KEY,
				`lead` TEXT,
				`meta_json` TEXT,
				`modified` TEXT
			)
			"""
		)
		self.h._refresh_schema_cache()

		for lid, lname, phone in (
			("LEAD-MCM-8D", "Trần Văn Tám Công", "+84917000222"),
			("LEAD-MCM-7D", "Lê Thị Bảy Công Cũ", "+84917000333"),
		):
			self.h.make_doc(
				{
					"doctype": "CRM Lead",
					"name": lid,
					"first_name": lname,
					"lead_name": lname,
					"mobile_no": phone,
					"lead_owner": "staff.a@dev.local",
				}
			).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-MCM-8D",
				"campaign": "CAMP-KCN-01",
				"lead": "LEAD-MCM-8D",
				"status": "in_progress",
				"worker_stage": "completed_7_days",
				"assigned_to": "staff.a@dev.local",
				"workdays_completed": 8,
				"cycle_number": 1,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-MCM-7D",
				"campaign": "CAMP-KCN-01",
				"lead": "LEAD-MCM-7D",
				"status": "closed",
				"worker_stage": "completed_7_days",
				"owner_at_close": "staff.a@dev.local",
				"workdays_completed": 7,
				"completed_7d_at": "2026-11-09 17:00:00",
				"cycle_number": 1,
			}
		).insert()

		legacy_rows = [
			(
				"LEAD:LEAD-MCM-8D",
				"LEAD-MCM-8D",
				json.dumps({"original_source": "TikTok Tuyển Dụng", "original_referrer": "CTV-HOA"}),
				"2026-11-02 09:00:00",
			),
			(
				"WI-MCM-8D",
				"LEAD-MCM-8D",
				json.dumps(
					{
						"cycle_number": 1,
						"cycle_source": "TikTok Ads",
						"referrer": "CTV-HOA",
						"target_factory": "Canon Quế Võ",
						"target_industrial_zone": "KCN Quế Võ",
						"interview_date": "2026-11-04",
						"interview_time": "09:00",
						"interview_status": "passed",
						"actual_interview_date": "2026-11-04",
						"expected_join_date": "2026-11-05",
						"joining_status": "joined",
						"actual_start_date": "2026-11-05",
						"owner_at_placement": "staff.a@dev.local",
						"confirmed_workdays": 8,
						"workday_check_date": "2026-11-14",
						"confirmation_source": "attendance_sheet",
						"evidence_note": "Bảng công chuyền lắp ráp xác nhận đủ 8 công",
						"over_7_days_achieved": True,
						"over_7d_achieved_at": "2026-11-14 16:00:00",
						"over_7d_confirmed_by": "staff.a@dev.local",
					}
				),
				"2026-11-14 16:00:00",
			),
			(
				"WI-MCM-7D",
				"LEAD-MCM-7D",
				json.dumps(
					{
						"cycle_number": 1,
						"cycle_source": "Facebook Ads",
						"target_factory": "Foxconn Bắc Giang",
						"actual_start_date": "2026-11-01",
						"owner_at_placement": "staff.a@dev.local",
						"confirmed_workdays": 7,
						"workday_check_date": "2026-11-09",
						"confirmation_source": "worker",
						"evidence_note": "Mốc 7 ngày cũ trước v6",
						"over_7_days_achieved": True,
						"worker_stage": "completed_7_days",
					}
				),
				"2026-11-09 17:00:00",
			),
		]
		self.h.conn.executemany(
			"INSERT INTO `tabCSKH Marketing Cycle Meta` (`name`, `lead`, `meta_json`, `modified`) VALUES (?, ?, ?, ?)",
			legacy_rows,
		)

		# Staff denied on admin audit RPC; pure CRM Admin allowed
		frappe.session.user = "staff.a@dev.local"
		with self.assertRaises(Forbidden):
			mkt_rpc.inspect_legacy_cycle_meta()

		frappe.session.user = "crm.admin@dev.local"
		dry_report = mkt_rpc.inspect_legacy_cycle_meta()
		self.assertTrue(dry_report["table_exists"])
		self.assertTrue(dry_report["dry_run"])
		self.assertEqual(dry_report["total_rows"], 3)
		self.assertEqual(dry_report["preserved_legacy_7d"], 1)
		self.assertEqual(dry_report["migrated_milestones"], 1)
		self.assertIsNone(self.h.get_value("CSKH Placement", {"work_item": "WI-MCM-8D"}, "name"))

		# Execute migration TWICE to prove idempotent re-run safety (0 duplicate rows)
		run1 = reconcile_and_migrate_legacy_cycle_meta(dry_run=False)
		run2 = reconcile_and_migrate_legacy_cycle_meta(dry_run=False)
		self.assertEqual(run1["migrated_placements"], 2)
		self.assertEqual(run2["migrated_placements"], 0)
		self.assertEqual(run2["migrated_milestones"], 0)

		# 8-day cycle has 1 Placement + 1 effective Milestone Event
		plc_8d = self.h.get_value(
			"CSKH Placement",
			{"work_item": "WI-MCM-8D"},
			["name", "latest_confirmed_days", "has_effective_milestone"],
			as_dict=True,
		)
		self.assertEqual(int(plc_8d["latest_confirmed_days"]), 8)
		self.assertEqual(int(plc_8d["has_effective_milestone"]), 1)
		self.assertEqual(
			len(self.h.get_all("CSKH Milestone Event", filters={"placement": plc_8d["name"]})),
			1,
		)

		# Historical 7-day cycle preserves 7 days + `legacy_7d_rule=1`, with ZERO `>=8d` Milestone Event!
		plc_7d = self.h.get_value(
			"CSKH Placement",
			{"work_item": "WI-MCM-7D"},
			["name", "latest_confirmed_days", "has_effective_milestone"],
			as_dict=True,
		)
		self.assertEqual(int(plc_7d["latest_confirmed_days"]), 7)
		self.assertEqual(int(plc_7d["has_effective_milestone"]), 0)
		self.assertEqual(
			len(self.h.get_all("CSKH Milestone Event", filters={"placement": plc_7d["name"]})),
			0,
		)
		wi_7d_flags = self.h.get_value(
			"CSKH Work Item", "WI-MCM-7D", ["legacy_7d_rule", "has_gt7d_milestone"], as_dict=True
		)
		self.assertEqual(int(wi_7d_flags["legacy_7d_rule"]), 1)
		self.assertEqual(int(wi_7d_flags["has_gt7d_milestone"]), 0)

		# Raw legacy table preserved intact (3 rows), and new UI lifecycle actions write ZERO rows into it
		mkt_rpc.lifecycle_action(
			work_item=intake["work_item"],
			action_type="record_actual_start",
			actual_start_date="2026-11-20",
			target_factory="Canon Quế Võ",
		)
		raw_cnt = self.h.sql("SELECT COUNT(*) FROM `tabCSKH Marketing Cycle Meta`")[0][0]
		self.assertEqual(int(raw_cnt), 3)

	def test_f_mkt_02_and_03_permissions_no_500_pure_crm_admin_dev_accounts_and_post_transfer_redaction(
		self,
	) -> None:
		"""F-MKT-02 & F-MKT-03: Zero HTTP 500s on dossier/phone permissions, pure CSKH CRM Admin parity, cross-team block, and post-transfer PII redaction."""
		from crm_cskh import permissions as lead_perms
		from crm_cskh import v6_permissions

		self._seed_dev_demo_accounts()

		# 1. Pure `crm.admin@dev.local` (ONLY `CSKH CRM Admin`, NO `System Manager`) vs Unscoped Manager vs Leaders vs Staff vs BOD
		frappe.session.user = "crm.admin@dev.local"
		cat_admin = mkt_rpc.get_status_catalog()
		self.assertEqual(cat_admin["role_profile"], "system")
		for cap in (
			"can_manage_team",
			"can_import_company",
			"can_import_self_sourced",
			"can_resolve_conflict",
			"can_adjust_milestone",
			"can_reopen_dnc",
			"can_manage_catalog",
			"can_export",
			"allow_pii",
		):
			self.assertTrue(cat_admin["permissions"][cap], f"Expected {cap}=True for pure CSKH CRM Admin")

		# Pure CRM Admin can manage catalog (`save_referrer`, `save_receiving_unit`)
		ref_saved = mkt_rpc.save_referrer(
			referrer_code="CTV-DEV-01",
			full_name="CTV Nguyễn Văn Dev",
			phone="0918111222",
		)
		self.assertEqual(ref_saved["referrer_code"], "CTV-DEV-01")
		unit_saved = mkt_rpc.save_receiving_unit(
			unit_code="UNIT-CANON-QV",
			unit_name="Canon Quế Võ",
			industrial_zone="KCN Quế Võ",
		)
		self.assertEqual(unit_saved["unit_code"], "UNIT-CANON-QV")

		# Unscoped Sales Manager fails closed to `self` in both `get_status_catalog` and backend mutations
		frappe.session.user = "unscoped.mgr@dev.local"
		cat_unscoped = mkt_rpc.get_status_catalog()
		self.assertEqual(cat_unscoped["role_profile"], "self")
		self.assertFalse(cat_unscoped["permissions"]["can_manage_team"])
		self.assertFalse(cat_unscoped["permissions"]["can_import_company"])

		# 2. Pure CRM Admin imports company list assigned to Team 1 (`staff.a@dev.local`) and Team 2 (`staff.c@dev.local`)
		import base64

		csv_company = (
			"SĐT,Họ tên,Đơn vị tiếp nhận\n"
			"0918200001,Vũ Văn Nhóm Một,Canon Quế Võ\n"
			"0918200002,Đặng Thị Nhóm Hai,Canon Quế Võ\n"
		)
		frappe.session.user = "unscoped.mgr@dev.local"
		up_unscoped = mkt_rpc.upload_marketing_import_file(
			file_name="company.csv",
			content_base64=base64.b64encode(csv_company.encode("utf-8")).decode("ascii"),
		)
		with self.assertRaises(Forbidden):
			mkt_rpc.preview_marketing_import(
				file_name=up_unscoped["file_id"],
				mapping={"phone": 0, "full_name": 1, "target_factory": 2},
				source_group="facebook_ads",
				campaign="CAMP-KCN-01",
				assignment_mode="unassigned_pool",
			)

		frappe.session.user = "crm.admin@dev.local"
		prev_a = mkt_rpc.preview_marketing_import(
			file_name=up_unscoped["file_id"],
			mapping={"phone": 0, "full_name": 1, "target_factory": 2},
			source_group="facebook_ads",
			campaign="CAMP-KCN-01",
			referrer="CTV-DEV-01",
			assignment_mode="round_robin",
			assignment_targets=["staff.a@dev.local", "staff.c@dev.local"],
		)
		conf_a = mkt_rpc.confirm_marketing_import(batch_id=prev_a["batch_id"])
		self.assertEqual(conf_a["reconciliation"]["new_created"], 2)

		wi_team1 = self.h.get_value(
			"CSKH Work Item", {"assigned_to": "staff.a@dev.local", "campaign": "CAMP-KCN-01"}, "name"
		)
		lead_team1 = self.h.get_value("CSKH Work Item", wi_team1, "lead")
		wp_team1 = self.h.get_value("CSKH Worker Phone", {"lead": lead_team1}, "name")

		wi_team2 = self.h.get_value(
			"CSKH Work Item", {"assigned_to": "staff.c@dev.local", "campaign": "CAMP-KCN-01"}, "name"
		)
		lead_team2 = self.h.get_value("CSKH Work Item", wi_team2, "lead")
		wp_team2 = self.h.get_value("CSKH Worker Phone", {"lead": lead_team2}, "name")

		# 3. F-MKT-02: Test `permissions` & `v6_permissions` hooks directly on None, str, dict AND caller-frame SQL conditions!
		for actor_u in (
			"staff.a@dev.local",
			"team1.leader@dev.local",
			"team2.leader@dev.local",
			"crm.admin@dev.local",
			"bod.viewer@dev.local",
		):
			# Simulate Frappe DatabaseQuery("CSKH Worker Phone") local variables `doctype` + `conditions`
			doctype = "CSKH Worker Phone"  # noqa: F841
			conditions = ["`tabCSKH Worker Phone`.`is_active` = 1"]
			wp_sql_cond = v6_permissions.worker_phone_query_conditions(actor_u)
			self.assertEqual(
				conditions,
				["`tabCSKH Worker Phone`.`is_active` = 1"],
				"Caller conditions list on CSKH Worker Phone must never be mutated with tabCRM Lead columns!",
			)
			where_clause = f"({wp_sql_cond})" if wp_sql_cond else "1=1"
			rows_wp = self.h.sql(
				f"SELECT `name`, `lead` FROM `tabCSKH Worker Phone` WHERE {where_clause}",
				as_dict=True,
			)
			if actor_u == "bod.viewer@dev.local":
				self.assertEqual(rows_wp, [])
			elif actor_u in ("staff.a@dev.local", "team1.leader@dev.local"):
				self.assertIn(wp_team1, [r["name"] for r in rows_wp])
				self.assertNotIn(wp_team2, [r["name"] for r in rows_wp])
			elif actor_u == "team2.leader@dev.local":
				self.assertIn(wp_team2, [r["name"] for r in rows_wp])
				self.assertNotIn(wp_team1, [r["name"] for r in rows_wp])
			elif actor_u == "crm.admin@dev.local":
				self.assertIn(wp_team1, [r["name"] for r in rows_wp])
				self.assertIn(wp_team2, [r["name"] for r in rows_wp])

			# None (DocType-level) & str (docname) must NEVER raise AttributeError / TypeError (HTTP 500)
			dt_perm = v6_permissions.worker_phone_has_permission(None, "read", user=actor_u)
			str_perm_1 = v6_permissions.worker_phone_has_permission(wp_team1, "read", user=actor_u)
			str_perm_2 = v6_permissions.worker_phone_has_permission(wp_team2, "read", user=actor_u)
			lead_str_1 = lead_perms.lead_has_permission(lead_team1, "read", user=actor_u)
			lead_dt_perm = lead_perms.lead_has_permission(None, "read", user=actor_u)
			self.assertIn(lead_dt_perm, (True, False, None))
			if actor_u == "bod.viewer@dev.local":
				self.assertIs(dt_perm, False)
				self.assertIs(str_perm_1, False)
				self.assertIs(lead_str_1, False)
			elif actor_u in ("staff.a@dev.local", "team1.leader@dev.local"):
				self.assertIsNone(dt_perm)
				self.assertIsNone(str_perm_1)
				self.assertIs(str_perm_2, False)
				self.assertIs(lead_str_1, True)
			elif actor_u == "team2.leader@dev.local":
				self.assertIsNone(dt_perm)
				self.assertIs(str_perm_1, False)
				self.assertIsNone(str_perm_2)
				self.assertIs(lead_str_1, False)
			elif actor_u == "crm.admin@dev.local":
				self.assertIsNone(dt_perm)
				self.assertIsNone(str_perm_1)
				self.assertIsNone(str_perm_2)
				self.assertTrue(v6_permissions.is_worker_lead_readable(lead_team1, user=actor_u))

		# 4. Cross-team isolation (`Team 1` denied `403` on `Team 2` dossier/profile/export; `BOD` denied `403` on dossier & referrer PII)
		frappe.session.user = "team1.leader@dev.local"
		dos_ok_t1 = mkt_rpc.get_worker_dossier(lead=lead_team1)
		self.assertEqual(dos_ok_t1["worker"]["lead"], lead_team1)
		with self.assertRaises(Forbidden):
			mkt_rpc.get_worker_dossier(lead=lead_team2)
		with self.assertRaises(Forbidden):
			mkt_rpc.worker_profile(work_item=wi_team2)
		with self.assertRaises(Forbidden):
			mkt_rpc.export_marketing_excel(
				export_target="drilldown",
				metric_key="active_cycles_now",
				staff="staff.c@dev.local",
				date_from="2026-11-01",
				date_to="2026-11-30",
			)

		frappe.session.user = "bod.viewer@dev.local"
		with self.assertRaises(Forbidden):
			mkt_rpc.get_worker_dossier(lead=lead_team1)
		bod_refs = mkt_rpc.list_referrers()
		self.assertGreaterEqual(bod_refs["total"], 1)
		self.assertIsNone(bod_refs["items"][0]["phone"])
		self.assertEqual(bod_refs["items"][0]["full_name"], "CTV-DEV-01")

		# 5. Post-transfer PII redaction: `staff.a@dev.local` places `lead_team1`, then `crm.admin@dev.local` transfers cycle to `staff.c@dev.local` (Team 2)
		self.h.now = datetime(2026, 11, 12, 9, 0, 0)
		frappe.session.user = "staff.a@dev.local"
		plc_t1 = mkt_rpc.confirm_actual_placement(
			work_item=wi_team1,
			actual_start_date="2026-11-12",
			receiving_unit="UNIT-CANON-QV",
			receiving_company="Canon Quế Võ",
		)
		self.assertEqual(plc_t1["owner_at_placement"], "staff.a@dev.local")

		frappe.session.user = "crm.admin@dev.local"
		mkt_rpc.transfer_care_cycle(
			work_item=wi_team1,
			to_user="staff.c@dev.local",
			reason="Điều chuyển sang Nhóm 2 theo ca nhà máy",
		)

		# Former owner (`staff.a@dev.local`) and former leader (`team1.leader@dev.local`) are now denied dossier & profile
		for former_u in ("staff.a@dev.local", "team1.leader@dev.local"):
			frappe.session.user = former_u
			with self.assertRaises(Forbidden):
				mkt_rpc.get_worker_dossier(lead=lead_team1)
			with self.assertRaises(Forbidden):
				mkt_rpc.worker_profile(work_item=wi_team1)
			self.assertIs(v6_permissions.worker_phone_has_permission(wp_team1, "read", user=former_u), False)

			# Yet Cohort & Placement Drilldown still credit `owner_at_placement = staff.a@dev.local` WITH redacted PII and search-oracle protection!
			coh_t1 = mkt_rpc.get_placement_cohort_report(
				date_from="2026-11-01", date_to="2026-11-30", as_of="2026-11-15"
			)
			self.assertEqual(coh_t1["cohort_totals"]["N"], 1)
			dd_t1 = mkt_rpc.get_marketing_drilldown(
				metric_key="new_placements_in_period",
				date_from="2026-11-01",
				date_to="2026-11-30",
				as_of="2026-11-15",
			)
			self.assertEqual(dd_t1["total"], 1)
			self.assertTrue(dd_t1["items"][0]["pii_redacted_due_to_transfer"])
			self.assertEqual(dd_t1["items"][0]["full_name"], "[Đã ẩn PII sau bàn giao]")
			self.assertEqual(dd_t1["items"][0]["primary_phone"], "[Đã ẩn PII]")

			# Probing transferred worker's phone or name via `search` returns 0 rows
			for secret_probe in ("0918200001", "Vũ Văn Nhóm Một"):
				dd_probe = mkt_rpc.get_marketing_drilldown(
					metric_key="new_placements_in_period",
					search=secret_probe,
					date_from="2026-11-01",
					date_to="2026-11-30",
					as_of="2026-11-15",
				)
				self.assertEqual(dd_probe["total"], 0)

		# New team (`team2.leader@dev.local`, `staff.c@dev.local`) and pure `crm.admin@dev.local` CAN read full dossier
		for new_owner_u in ("staff.c@dev.local", "team2.leader@dev.local", "crm.admin@dev.local"):
			frappe.session.user = new_owner_u
			dos_t2 = mkt_rpc.get_worker_dossier(lead=lead_team1)
			self.assertEqual(dos_t2["worker"]["full_name"], "Vũ Văn Nhóm Một")

		# Pure `crm.admin@dev.local` can also resolve phone conflict, adjust milestone, and reopen DNC
		frappe.session.user = "staff.c@dev.local"
		self.h.now = datetime(2026, 11, 20, 14, 0, 0)
		cf_ok = mkt_rpc.record_workday_confirmation(
			placement=plc_t1["placement_id"],
			check_date="2026-11-20",
			confirmed_days=8,
			source_type="factory_attendance_list",
			basis_note="Bảng chấm công Canon 8 ngày",
		)
		self.assertTrue(cf_ok["milestone_achieved"])
		frappe.session.user = "crm.admin@dev.local"
		adj_admin = mkt_rpc.adjust_milestone(
			milestone_event_id=cf_ok["milestone_event"],
			action="update_achieved_date",
			new_achieved_date="2026-11-19",
			reason="Đối soát bảng công ngày đạt công thứ 8 là 19/11",
		)
		self.assertEqual(adj_admin["achieved_date"], "2026-11-19")

		mkt_rpc.record_contact_log(
			work_item=wi_team2,
			channel="phone_call",
			outcome_code="do_not_contact",
			note="NLĐ báo tạm ngừng liên hệ",
		)
		reopen_admin = mkt_rpc.reopen_dnc_worker(
			lead=lead_team2,
			reason="NLĐ chủ động gọi lại đăng ký đợt mới",
			new_basis="Tin nhắn Zalo xác nhận của NLĐ ngày 20/11",
			open_new_cycle=True,
			campaign="CAMP-KCN-01",
			assigned_to="staff.c@dev.local",
		)
		self.assertTrue(reopen_admin["new_work_item"])

	def test_f_mkt_04_headerless_csv_auto_and_positional_mapping_plus_cccd_cmnd_warnings(self) -> None:
		"""F-MKT-04: Headerless CSV preserves row 1 on auto-detect & positional mapping; CCCD/CMND columns trigger structured warnings."""
		import base64

		self._seed_dev_demo_accounts()
		frappe.session.user = "staff.a@dev.local"

		# Row 1 IS real worker data (no header!), Col 3 has 12-digit CCCD & 9-digit CMND
		raw_csv = (
			"0916222333,Phạm Văn Dòng Đầu,001095012345,Canon Quế Võ\n"
			"0916222444,Lê Thị Dòng Hai,012345678,Foxconn Bắc Giang\n"
		)
		up = mkt_rpc.upload_marketing_import_file(
			file_name="headerless_workers.csv",
			content_base64=base64.b64encode(raw_csv.encode("utf-8")).decode("ascii"),
		)

		# 1. Auto-detect (`header_row` omitted!) detects `has_header=False`, `suggested_header_row=0`, and flags CCCD/CMND column 2
		insp = mkt_rpc.inspect_import_file(file_name=up["file_id"])
		self.assertFalse(insp["has_header"])
		self.assertEqual(insp["suggested_header_row"], 0)
		self.assertIn(2, insp["id_confusion_columns"])
		warn_codes = {w["code"] for w in insp["warnings"]}
		self.assertIn("ID_COLUMN_CONFUSION_RISK", warn_codes)
		self.assertIn("HEADERLESS_FILE_DETECTED", warn_codes)
		self.assertEqual(insp["columns"][0]["sample_values"][0], "0916222333")

		# 2. Selecting the CCCD/CMND column (`col 2` / `"C"`) as `phone` emits `SELECTED_PHONE_COLUMN_IS_ID_SUSPECT`
		prev_bad_col = mkt_rpc.preview_marketing_import(
			file_name=up["file_id"],
			mapping={"phone": "C", "full_name": "B"},
			source_group="self_sourced",
			assignment_mode="self_sourced",
		)
		bad_warn_codes = {w["code"] for w in prev_bad_col["warnings"]}
		self.assertIn("SELECTED_PHONE_COLUMN_IS_ID_SUSPECT", bad_warn_codes)
		self.assertEqual(prev_bad_col["reconciliation"]["total_data_rows"], 2)
		self.assertEqual(prev_bad_col["reconciliation"]["error"], 2)

		# 3. Previewing WITHOUT `header_row` using positional descriptors (`"Cột 1"`, `"B"`, `"col_3"`) preserves row 1!
		prev_ok = mkt_rpc.preview_marketing_import(
			file_name=up["file_id"],
			mapping={"phone": "Cột 1", "full_name": "B", "target_factory": "col_3"},
			source_group="self_sourced",
			assignment_mode="self_sourced",
		)
		self.assertFalse(prev_ok["has_header"])
		self.assertEqual(prev_ok["header_row"], 0)
		self.assertEqual(prev_ok["reconciliation"]["total_data_rows"], 2)
		self.assertEqual(prev_ok["reconciliation"]["new_created"], 2)

		conf_ok = mkt_rpc.confirm_marketing_import(batch_id=prev_ok["batch_id"])
		self.assertEqual(conf_ok["reconciliation"]["new_created"], 2)

		# Verify row 1 (`0916222333` — `Phạm Văn Dòng Đầu`) was imported intact
		lk_row1 = mkt_rpc.lookup_phone(phone="0916222333")
		self.assertTrue(lk_row1["exists"])
		self.assertEqual(lk_row1["worker"]["display_name"], "Phạm Văn Dòng Đầu")

	def test_f_mkt_05_and_06_sql_pushdown_pagination_batched_xlsx_and_1_to_1_parity(self) -> None:
		"""F-MKT-05 & F-MKT-06: SQL pushdown (no full-table scan), server pagination, batched .xlsx export, and 1:1 Overview/Cohort/Drilldown/Excel parity."""
		import base64

		self._seed_dev_demo_accounts()
		self.h.now = datetime(2026, 11, 20, 15, 0, 0)

		# Import 5 workers across `staff.a@dev.local` (4 workers -> Cohort A, B, C, D) and `staff.c@dev.local` (1 worker -> Cohort A)
		csv_five = (
			"SĐT,Họ tên,Nhà máy\n"
			"0919300001,NLĐ Nhóm A Đạt Mốc,Canon Quế Võ\n"
			"0919300002,NLĐ Nhóm B Nghỉ Sớm,Canon Quế Võ\n"
			"0919300003,NLĐ Nhóm C Đang Làm,Canon Quế Võ\n"
			"0919300004,NLĐ Nhóm D Chờ Xác Minh,Foxconn Bắc Giang\n"
			"0919300005,NLĐ Đội Hai Đạt Mốc,Luxshare Vân Trung\n"
		)
		frappe.session.user = "crm.admin@dev.local"
		up = mkt_rpc.upload_marketing_import_file(
			file_name="cohort5.csv",
			content_base64=base64.b64encode(csv_five.encode("utf-8")).decode("ascii"),
		)
		prev = mkt_rpc.preview_marketing_import(
			file_name=up["file_id"],
			mapping={"phone": 0, "full_name": 1, "target_factory": 2},
			source_group="facebook_ads",
			campaign="CAMP-KCN-01",
			assignment_mode="explicit_user",
			assignment_targets=["staff.a@dev.local"],
		)
		mkt_rpc.confirm_marketing_import(batch_id=prev["batch_id"])

		wis = [
			r["name"]
			for r in self.h.sql(
				"SELECT `name` FROM `tabCSKH Work Item` WHERE `import_batch` = %s ORDER BY `name` ASC",
				(prev["batch_id"],),
				as_dict=True,
			)
		]
		self.assertEqual(len(wis), 5)
		mkt_rpc.transfer_care_cycle(
			work_item=wis[4], to_user="staff.c@dev.local", reason="Giao Đội 2 phụ trách"
		)

		# Worker 0 (`wis[0]`, staff.a): placed 2026-11-10, confirmed 8 days -> Bucket A
		frappe.session.user = "staff.a@dev.local"
		mkt_rpc.record_contact_log(
			work_item=wis[0],
			channel="phone_call",
			outcome_code="interested_callback",
			next_followup_at="2026-11-21 09:00:00",
			note="Tư vấn thành công",
		)
		iv0 = mkt_rpc.schedule_interview(
			work_item=wis[0], scheduled_at="2026-11-09 08:30:00", receiving_company="Canon Quế Võ"
		)
		mkt_rpc.record_interview_outcome(
			appointment_id=iv0["appointment_id"], status="passed", attended_at="2026-11-09 10:00:00"
		)
		ja0 = mkt_rpc.schedule_joining_appointment(
			work_item=wis[0],
			expected_start_date="2026-11-10",
			receiving_company="Canon Quế Võ",
			interview_appointment=iv0["appointment_id"],
		)
		plc0 = mkt_rpc.confirm_actual_placement(
			work_item=wis[0],
			actual_start_date="2026-11-10",
			joining_appointment=ja0["joining_appointment_id"],
			receiving_company="Canon Quế Võ",
		)
		mkt_rpc.record_workday_confirmation(
			placement=plc0["placement_id"],
			check_date="2026-11-19",
			confirmed_days=8,
			source_type="factory_attendance_list",
			basis_note="Bảng công Canon 8 ngày",
		)

		# Transfer `wis[0]` AFTER placement to `staff.b@dev.local` to prove `owner_at_placement` stays `staff.a@dev.local`!
		frappe.session.user = "team1.leader@dev.local"
		mkt_rpc.transfer_care_cycle(
			work_item=wis[0],
			to_user="staff.b@dev.local",
			reason="Chuyển theo dõi sau nhận việc trong Nhóm 1",
		)

		# Worker 1 (`wis[1]`, staff.a): placed 2026-11-11, resigned early 2026-11-14 -> Bucket B
		frappe.session.user = "staff.a@dev.local"
		plc1 = mkt_rpc.confirm_actual_placement(
			work_item=wis[1], actual_start_date="2026-11-11", receiving_company="Canon Quế Võ"
		)
		mkt_rpc.record_resignation(
			placement=plc1["placement_id"],
			resigned_date="2026-11-14",
			reason="Việc gia đình nghỉ sớm",
			conclusive_early_resignation=True,
		)

		# Worker 2 (`wis[2]`, staff.a): placed 2026-11-18 (check due 2026-11-26 > as_of 2026-11-20) -> Bucket C
		mkt_rpc.confirm_actual_placement(
			work_item=wis[2], actual_start_date="2026-11-18", receiving_company="Canon Quế Võ"
		)

		# Worker 3 (`wis[3]`, staff.a): placed 2026-11-10 (check due 2026-11-18 <= as_of 2026-11-20), 7 days confirmed -> Bucket D
		plc3 = mkt_rpc.confirm_actual_placement(
			work_item=wis[3], actual_start_date="2026-11-10", receiving_company="Foxconn Bắc Giang"
		)
		mkt_rpc.record_workday_confirmation(
			placement=plc3["placement_id"],
			check_date="2026-11-19",
			confirmed_days=7,
			source_type="worker_self_report",
			basis_note="Mới đủ 7 công, chưa đủ 8 công",
		)

		# Worker 4 (`wis[4]`, staff.c): placed 2026-11-11, confirmed 8 days -> Bucket A for Team 2
		frappe.session.user = "staff.c@dev.local"
		plc4 = mkt_rpc.confirm_actual_placement(
			work_item=wis[4], actual_start_date="2026-11-11", receiving_company="Luxshare Vân Trung"
		)
		mkt_rpc.record_workday_confirmation(
			placement=plc4["placement_id"],
			check_date="2026-11-20",
			confirmed_days=8,
			source_type="coordinator_confirm",
			basis_note="Điều phối Luxshare xác nhận 8 công",
		)

		# Instrument SQL queries executed during Overview, Cohort, Paginated Drilldown, and Batched Excel Export
		executed_sql: list[str] = []
		orig_sql = self.h.sql

		def _recording_sql(query: str, params=(), as_dict: bool = False, pluck: bool = False):
			executed_sql.append(" ".join(query.strip().split()).lower())
			return orig_sql(query, params, as_dict=as_dict, pluck=pluck)

		frappe.session.user = "team1.leader@dev.local"
		frappe.db["sql"] = _recording_sql
		try:
			ov_t1 = mkt_rpc.get_cskh_overview(
				date_from="2026-11-01", date_to="2026-11-20", as_of="2026-11-20"
			)
			coh_t1 = mkt_rpc.get_placement_cohort_report(
				date_from="2026-11-01", date_to="2026-11-20", as_of="2026-11-20"
			)
			dd_p1 = mkt_rpc.get_marketing_drilldown(
				metric_key="new_placements_in_period",
				date_from="2026-11-01",
				date_to="2026-11-20",
				as_of="2026-11-20",
				page=1,
				page_size=2,
			)
			dd_p2 = mkt_rpc.get_marketing_drilldown(
				metric_key="new_placements_in_period",
				date_from="2026-11-01",
				date_to="2026-11-20",
				as_of="2026-11-20",
				page=2,
				page_size=2,
			)
			exp_drill = mkt_rpc.export_marketing_excel(
				export_target="drilldown",
				metric_key="new_placements_in_period",
				date_from="2026-11-01",
				date_to="2026-11-20",
				as_of="2026-11-20",
				batch_size=2,
			)
		finally:
			frappe.db["sql"] = orig_sql

		# Verify SQL pushdown: every query against Work Item / Placement / Contact Attempt has a `where` clause,
		# and paginated drilldown uses `limit ? offset ?` / `limit %s offset %s`!
		for q in executed_sql:
			for fact_tbl in ("`tabcskh work item`", "`tabcskh placement`", "`tabcskh contact attempt`"):
				if f"from {fact_tbl}" in q:
					self.assertIn(" where ", q, f"Unfiltered full-table query detected: {q}")
		self.assertTrue(any("limit %s offset %s" in q for q in executed_sql))

		# Verify server-side pagination (`page_size=2` across 4 Team 1 placements -> 2 + 2 disjoint rows)
		self.assertEqual(dd_p1["total"], 4)
		self.assertEqual(len(dd_p1["items"]), 2)
		self.assertTrue(dd_p1["has_more"])
		self.assertEqual(dd_p2["total"], 4)
		self.assertEqual(len(dd_p2["items"]), 2)
		self.assertFalse(dd_p2["has_more"])
		self.assertEqual(
			len({r["work_item"] for r in dd_p1["items"]} | {r["work_item"] for r in dd_p2["items"]}),
			4,
		)

		# Verify batched Excel streaming (`batch_size=2` for 4 rows -> `batches_processed == 2`)
		self.assertEqual(exp_drill["row_count"], 4)
		self.assertGreaterEqual(exp_drill["batches_processed"], 2)

		# Verify Cohort `A + B + C + D = N` AND `owner_at_placement` attribution (`staff.a@dev.local` gets all 4 even after `wis[0]` transferred to `staff.b`)
		ct = coh_t1["cohort_totals"]
		self.assertEqual((ct["N"], ct["A"], ct["B"], ct["C"], ct["D"]), (4, 1, 1, 1, 1))
		self.assertTrue(ct["reconciled"])
		row_staff_a = next(
			r for r in coh_t1["per_cskh_cohort_rows"] if r["staff_user"] == "staff.a@dev.local"
		)
		self.assertEqual(
			(row_staff_a["N"], row_staff_a["A"], row_staff_a["B"], row_staff_a["C"], row_staff_a["D"]),
			(4, 1, 1, 1, 1),
		)

		# Verify strict 1:1 parity across Overview == Cohort == Drilldown == Excel `.xlsx`!
		dl_drill = mkt_rpc.download_marketing_export(job_id=exp_drill["job_id"])
		wb_drill = openpyxl.load_workbook(io.BytesIO(dl_drill["content"]))
		self.assertEqual(len(list(wb_drill.active.iter_rows(values_only=True))) - 1, dd_p1["total"])

		exp_ov = mkt_rpc.export_marketing_excel(
			export_target="overview_per_cskh",
			date_from="2026-11-01",
			date_to="2026-11-20",
			as_of="2026-11-20",
		)
		dl_ov = mkt_rpc.download_marketing_export(job_id=exp_ov["job_id"])
		wb_ov = openpyxl.load_workbook(io.BytesIO(dl_ov["content"]))
		self.assertEqual(
			len(list(wb_ov.active.iter_rows(values_only=True))) - 1,
			len(ov_t1["per_cskh_rows"]),
		)

		exp_coh = mkt_rpc.export_marketing_excel(
			export_target="placement_cohort",
			date_from="2026-11-01",
			date_to="2026-11-20",
			as_of="2026-11-20",
		)
		dl_coh = mkt_rpc.download_marketing_export(job_id=exp_coh["job_id"])
		wb_coh = openpyxl.load_workbook(io.BytesIO(dl_coh["content"]))
		self.assertEqual(
			len(list(wb_coh.active.iter_rows(values_only=True))) - 1,
			len(coh_t1["per_cskh_cohort_rows"]),
		)

		for check_metric, expected_val in (
			("active_cycles_now", ov_t1["summary_cards"]["active_cycles_now"]["value"]),
			("contact_logs_in_period", ov_t1["summary_cards"]["contact_logs_in_period"]["value"]),
			(
				"interviews_scheduled_in_period",
				ov_t1["summary_cards"]["interviews_scheduled_in_period"]["value"],
			),
			(
				"joining_appointments_in_period",
				ov_t1["summary_cards"]["joining_appointments_in_period"]["value"],
			),
			("new_placements_in_period", ov_t1["summary_cards"]["new_placements_in_period"]["value"]),
			(
				"milestones_confirmed_in_period",
				ov_t1["summary_cards"]["milestones_confirmed_in_period"]["value"],
			),
			("cohort:A", ct["A"]),
			("cohort:B", ct["B"]),
			("cohort:C", ct["C"]),
			("cohort:D", ct["D"]),
		):
			dd_m = mkt_rpc.get_marketing_drilldown(
				metric_key=check_metric,
				date_from="2026-11-01",
				date_to="2026-11-20",
				as_of="2026-11-20",
			)
			self.assertEqual(dd_m["total"], expected_val, f"1:1 parity mismatch on {check_metric}")

	def test_f_mkt_07_nt07_nt12_reopen_and_switch_factory_preserve_worker_code_origin_history_and_independent_workdays(
		self,
	) -> None:
		"""F-MKT-07 (`NT07`, `NT12`): Verify `reopen_new_cycle` and `switch_factory_new_cycle` with `cycle_source` on v6 tables preserve fixed worker_code, initial source, historical cycle/placement records, and count workdays strictly per new placement."""
		import base64

		from crm_cskh.api import marketing_crm as mkt_rpc

		# --- Part A (`NT07`): Re-care cycle (`reopen_new_cycle`) with `cycle_source` after >=8d & resignation ---
		self.h.now = datetime(2026, 11, 10, 8, 30, 0)
		frappe.session.user = "staff.a@crm.vn"
		csv_nt07 = "SĐT,Họ tên,Nguồn chi tiết,Nhà máy\n0916888999,Trần Văn Hồi Quy NT07,Facebook Ads Chiến Dịch 1,Canon Quế Võ\n"
		up_a = mkt_rpc.upload_marketing_import_file(
			file_name="nt07.csv",
			content_base64=base64.b64encode(csv_nt07.encode("utf-8")).decode("ascii"),
		)
		prev_a = mkt_rpc.preview_marketing_import(
			file_name=up_a["file_id"],
			header_row=1,
			mapping={
				"phone": "SĐT",
				"full_name": "Họ tên",
				"source": "Nguồn chi tiết",
				"target_factory": "Nhà máy",
			},
			source_group="facebook_ads",
			assignment_mode="self_sourced",
		)
		mkt_rpc.confirm_marketing_import(batch_id=prev_a["batch_id"])

		lk_a1 = mkt_rpc.lookup_phone(phone="0916 888 999")
		wi_a1 = lk_a1["work_item"]
		lead_a = lk_a1["worker"]["lead"]
		fixed_worker_code_a = lk_a1["worker"]["worker_code"]
		self.assertTrue(fixed_worker_code_a.startswith("WKR-"))
		self.assertEqual(lk_a1["worker"]["initial_source_group"], "facebook_ads")
		self.assertEqual(lk_a1["worker"]["original_source"], "Facebook Ads Chiến Dịch 1")

		# Log 1 contact attempt, place at Canon Quế Võ, confirm 8 workdays (achieves >= 8d milestone), then resign (without close_cycle=True, matching UI button)
		mkt_rpc.record_contact_log(
			work_item=wi_a1,
			channel="phone_call",
			outcome_code="interested_callback",
			note="Đã tư vấn đơn Canon Quế Võ",
			next_followup_at="2026-11-10 14:00:00",
		)
		mkt_rpc.lifecycle_action(
			work_item=wi_a1,
			action_type="record_actual_start",
			actual_start_date="2026-11-10",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
		)
		self.h.now = datetime(2026, 11, 18, 17, 0, 0)
		res_a8 = mkt_rpc.lifecycle_action(
			work_item=wi_a1,
			action_type="confirm_workdays",
			check_date="2026-11-18",
			confirmed_workdays=8,
			confirmation_source="attendance_sheet",
			evidence_note="Bảng công Canon xác nhận đủ 8 công",
		)
		self.assertTrue(res_a8["over_7_days_achieved"])

		self.h.now = datetime(2026, 11, 20, 10, 0, 0)
		mkt_rpc.lifecycle_action(
			work_item=wi_a1,
			action_type="record_resignation",
			leave_date="2026-11-20",
			leave_reason="Nghỉ việc về quê giải quyết việc riêng",
		)

		# Open Cycle #2 via `reopen_new_cycle` passing `cycle_source` (F-MKT-07 regression: must NOT raise AttributeError on `normalize_source_group`)
		self.h.now = datetime(2026, 11, 22, 9, 0, 0)
		reopen_a = mkt_rpc.lifecycle_action(
			work_item=wi_a1,
			action_type="reopen_new_cycle",
			cycle_source="TikTok Tuyển Dụng Đợt 2",
			referrer="CTV Lan",
			target_factory="Luxshare Vân Trung",
			target_industrial_zone="KCN Vân Trung",
			note="Mở đợt chăm sóc lại cho ứng viên cũ",
		)
		self.assertEqual(reopen_a["status"], "reopened_new_cycle")
		self.assertEqual(reopen_a["action_type"], "reopen_new_cycle")
		self.assertEqual(reopen_a["reason_type"], "resigned_recare")
		self.assertEqual(reopen_a["worker_code"], fixed_worker_code_a)
		self.assertEqual(reopen_a["cycle_number"], 2)
		self.assertEqual(reopen_a["previous_work_item"], wi_a1)
		self.assertEqual(reopen_a["cycle_source"], "TikTok Tuyển Dụng Đợt 2")
		self.assertEqual(reopen_a["cycle_source_group"], "tiktok_ads")
		self.assertEqual(reopen_a["confirmed_workdays"], 0)
		self.assertFalse(reopen_a["over_7_days_achieved"])

		wi_a2 = reopen_a["work_item"]
		prof_a2 = mkt_rpc.worker_profile(work_item=wi_a2)
		self.assertEqual(prof_a2["worker"]["worker_code"], fixed_worker_code_a)
		self.assertEqual(prof_a2["worker"]["initial_source_group"], "facebook_ads")
		self.assertEqual(prof_a2["worker"]["original_source"], "Facebook Ads Chiến Dịch 1")
		self.assertEqual(prof_a2["current_cycle"]["cycle_source"], "TikTok Tuyển Dụng Đợt 2")
		self.assertEqual(prof_a2["current_cycle"]["cycle_source_group"], "tiktok_ads")
		self.assertEqual(prof_a2["current_cycle"]["confirmed_workdays"], 0)
		self.assertFalse(prof_a2["current_cycle"]["over_7_days_achieved"])

		# Historical Cycle #1 & Placement #1 remain 100% preserved (8 days, effective milestone, closure_type='resigned_after_milestone', 1 attempt)
		hist_a1 = next(c for c in prof_a2["cycle_history"] if c["work_item"] == wi_a1)
		self.assertEqual(hist_a1["confirmed_workdays"], 8)
		self.assertTrue(hist_a1["over_7_days_achieved"])
		self.assertEqual(hist_a1["attempt_count"], 1)
		dos_a = mkt_rpc.get_worker_dossier(lead=lead_a)
		self.assertEqual(dos_a["worker"]["worker_code"], fixed_worker_code_a)
		self.assertEqual(dos_a["placements"][0]["closure_type"], "resigned_after_milestone")
		self.assertEqual(dos_a["placements"][0]["latest_confirmed_days"], 8)
		self.assertEqual(len(dos_a["milestones"]), 1)
		self.assertEqual(dos_a["milestones"][0]["status"], "effective")

		# --- Part B (`NT12`): Switch receiving unit (`switch_factory_new_cycle`) with `cycle_source` & zero workday carry-over ---
		self.h.now = datetime(2026, 11, 5, 8, 30, 0)
		intake_b = worker_intake.add_self_sourced_worker(
			phone="0916777888",
			full_name="Lê Thị Chuyển Đơn Vị NT12",
			acquisition_channel="Zalo Tuyển Dụng Gốc",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
			actor="staff.a@crm.vn",
		)
		wi_b1 = intake_b["work_item"]
		lead_b = intake_b["lead"]
		fixed_worker_code_b = self.h.get_value("CRM Lead", lead_b, "cskh_worker_code")

		# Place at Factory A (Canon Quế Võ) on 2026-11-05 and confirm 5 workdays on 2026-11-10
		mkt_rpc.lifecycle_action(
			work_item=wi_b1,
			action_type="record_actual_start",
			actual_start_date="2026-11-05",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
		)
		self.h.now = datetime(2026, 11, 10, 17, 0, 0)
		res_b5 = mkt_rpc.lifecycle_action(
			work_item=wi_b1,
			action_type="confirm_workdays",
			check_date="2026-11-10",
			confirmed_workdays=5,
			confirmation_source="worker",
			evidence_note="NLĐ báo đã làm 5 công tại Canon",
		)
		self.assertEqual(res_b5["confirmed_workdays"], 5)
		self.assertFalse(res_b5["over_7_days_achieved"])

		# Switch receiving unit via `switch_factory_new_cycle` with `cycle_source`
		self.h.now = datetime(2026, 11, 11, 9, 0, 0)
		sw_b = mkt_rpc.lifecycle_action(
			work_item=wi_b1,
			action_type="switch_factory_new_cycle",
			cycle_source="CTV Hùng giới thiệu đổi xưởng",
			referrer="CTV Hùng",
			target_factory="Goertek Vina",
			target_industrial_zone="KCN Quế Võ",
			note="Đổi đơn vị tiếp nhận sang Goertek Vina",
		)
		self.assertEqual(sw_b["status"], "reopened_new_cycle")
		self.assertEqual(sw_b["action_type"], "switch_factory_new_cycle")
		self.assertEqual(sw_b["reason_type"], "factory_transfer")
		self.assertEqual(sw_b["worker_code"], fixed_worker_code_b)
		self.assertEqual(sw_b["cycle_number"], 2)
		self.assertEqual(sw_b["previous_work_item"], wi_b1)
		self.assertEqual(sw_b["cycle_source"], "CTV Hùng giới thiệu đổi xưởng")
		self.assertEqual(sw_b["cycle_source_group"], "ctv_referral")
		self.assertEqual(sw_b["confirmed_workdays"], 0)
		self.assertFalse(sw_b["over_7_days_achieved"])
		wi_b2 = sw_b["work_item"]

		# Place at Factory B (Goertek Vina) on 2026-11-12 and confirm 3 workdays on 2026-11-15:
		# Total across Factory A (5) + Factory B (3) = 8, MUST NOT achieve >=8d because Factory B only has 3 days (`NT12`)!
		self.h.now = datetime(2026, 11, 12, 8, 30, 0)
		mkt_rpc.lifecycle_action(
			work_item=wi_b2,
			action_type="record_actual_start",
			actual_start_date="2026-11-12",
			target_factory="Goertek Vina",
			target_industrial_zone="KCN Quế Võ",
		)
		self.h.now = datetime(2026, 11, 15, 17, 0, 0)
		res_b2_3d = mkt_rpc.lifecycle_action(
			work_item=wi_b2,
			action_type="confirm_workdays",
			check_date="2026-11-15",
			confirmed_workdays=3,
			confirmation_source="worker",
			evidence_note="Làm 3 ngày tại Goertek Vina (không được cộng dồn 5 ngày Canon)",
		)
		self.assertEqual(res_b2_3d["confirmed_workdays"], 3)
		self.assertFalse(res_b2_3d["over_7_days_achieved"])

		# Confirm 7 days at Factory B -> still False (`NT13`); confirm 8 days at Factory B -> True (`NT14`)
		self.h.now = datetime(2026, 11, 19, 17, 0, 0)
		res_b2_7d = mkt_rpc.lifecycle_action(
			work_item=wi_b2,
			action_type="confirm_workdays",
			check_date="2026-11-19",
			confirmed_workdays=7,
			confirmation_source="coordinator",
			evidence_note="7 ngày tại Goertek",
		)
		self.assertFalse(res_b2_7d["over_7_days_achieved"])

		self.h.now = datetime(2026, 11, 20, 17, 0, 0)
		res_b2_8d = mkt_rpc.lifecycle_action(
			work_item=wi_b2,
			action_type="confirm_workdays",
			check_date="2026-11-20",
			confirmed_workdays=8,
			confirmation_source="attendance_sheet",
			evidence_note="Bảng công Goertek đủ 8 ngày riêng biệt",
		)
		self.assertTrue(res_b2_8d["over_7_days_achieved"])

		dos_b = mkt_rpc.get_worker_dossier(lead=lead_b)
		self.assertEqual(dos_b["worker"]["worker_code"], fixed_worker_code_b)
		self.assertEqual(dos_b["worker"]["initial_source_group"], "self_sourced")
		self.assertEqual(len(dos_b["placements"]), 2)
		plc_by_wi = {p["work_item"]: p for p in dos_b["placements"]}
		self.assertEqual(plc_by_wi[wi_b1]["closure_type"], "transferred_factory")
		self.assertEqual(plc_by_wi[wi_b1]["latest_confirmed_days"], 5)
		self.assertEqual(plc_by_wi[wi_b1]["has_effective_milestone"], 0)
		self.assertEqual(plc_by_wi[wi_b2]["receiving_company"], "Goertek Vina")
		self.assertEqual(plc_by_wi[wi_b2]["latest_confirmed_days"], 8)
		self.assertEqual(plc_by_wi[wi_b2]["has_effective_milestone"], 1)

	def test_f_mkt_09_nt07_vietnamese_diacritic_source_normalization_ui_default_recare_dashboard_drilldown_excel_and_other_audit(
		self,
	) -> None:
		"""F-MKT-09 (`NT07`): Verify accented/unaccented Vietnamese `normalize_source_group`, default UI `'Chăm sóc lại'` reopen -> Dashboard/Drilldown/Excel under filter `'NLĐ cũ chăm lại'`, and read-only audit + evidence-backed remediation of misclassified `'other'` rows."""
		import base64
		import io

		import openpyxl

		from crm_cskh.api import marketing_crm as mkt_rpc
		from crm_cskh.patches.v6_0.marketing_crm_lifecycle import (
			audit_and_remediate_misclassified_other_source_groups,
		)
		from crm_cskh.services.marketing_import import normalize_source_group

		# 1. Regression matrix for accented & unaccented Vietnamese labels (preserving canonical codes)
		for raw_label, expected_code in (
			("Chăm sóc lại", "resigned_recare"),
			("Cham soc lai", "resigned_recare"),
			("CHĂM SÓC LẠI", "resigned_recare"),
			("NLĐ cũ chăm lại", "resigned_recare"),
			("NLD cu cham lai", "resigned_recare"),
			("Nguồn: NLĐ cũ chăm lại", "resigned_recare"),
			("Lao động đã nghỉ chăm lại", "resigned_recare"),
			("Cộng tác viên", "ctv_referral"),
			("Cong tac vien", "ctv_referral"),
			("CỘNG TÁC VIÊN (CTV)", "ctv_referral"),
			("CTV giới thiệu", "ctv_referral"),
			("Công nhân giới thiệu", "ctv_referral"),
			("Gioi thieu", "ctv_referral"),
			("Tự khai thác", "self_sourced"),
			("Tu khai thac", "self_sourced"),
			("TỰ KHAI THÁC", "self_sourced"),
			("CSKH tự khai thác", "self_sourced"),
			("Facebook Ads", "facebook_ads"),
			("Quảng cáo Facebook", "facebook_ads"),
			("TikTok Ads", "tiktok_ads"),
			("Quảng cáo TikTok", "tiktok_ads"),
			("Zalo", "other"),
			("Website tuyển dụng", "other"),
			("Nguồn khác", "other"),
			("Đổi đơn vị tiếp nhận", "other"),
		):
			self.assertEqual(
				normalize_source_group(None, raw_label),
				expected_code,
				f"normalize_source_group(None, {raw_label!r}) failed",
			)
			self.assertEqual(
				normalize_source_group(raw_label, raw_label),
				expected_code,
				f"normalize_source_group({raw_label!r}, {raw_label!r}) failed",
			)
			# Also verify per-row source overrides fallback batch `source_group='other'`
			self.assertEqual(
				normalize_source_group("other", raw_label),
				expected_code,
				f"normalize_source_group('other', {raw_label!r}) failed",
			)

		# 2. UI Reopen with default label `"Chăm sóc lại"` -> preserves worker_code & initial source,
		#    and SAME worker record appears 1:1 on Dashboard, Drilldown, and Excel under `"NLĐ cũ chăm lại"`!
		self.h.now = datetime(2026, 11, 10, 9, 0, 0)
		frappe.session.user = "staff.a@crm.vn"
		csv_init = "SĐT,Họ tên,Nguồn\n0917222333,Nguyễn Thị NT07 Chuẩn,Facebook Ads Chiến Dịch Tháng 11\n"
		up = mkt_rpc.upload_marketing_import_file(
			file_name="nt07_init.csv",
			content_base64=base64.b64encode(csv_init.encode("utf-8")).decode("ascii"),
		)
		prev = mkt_rpc.preview_marketing_import(
			file_name=up["file_id"],
			header_row=1,
			mapping={"phone": "SĐT", "full_name": "Họ tên", "source": "Nguồn"},
			source_group="facebook_ads",
			assignment_mode="self_sourced",
		)
		mkt_rpc.confirm_marketing_import(batch_id=prev["batch_id"])

		lk1 = mkt_rpc.lookup_phone(phone="0917222333")
		wi_1 = lk1["work_item"]
		lead_id = lk1["worker"]["lead"]
		fixed_wcode = lk1["worker"]["worker_code"]

		# Complete Cycle #1 (place & resign)
		mkt_rpc.lifecycle_action(
			work_item=wi_1,
			action_type="record_actual_start",
			actual_start_date="2026-11-10",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
		)
		self.h.now = datetime(2026, 11, 14, 17, 0, 0)
		mkt_rpc.lifecycle_action(
			work_item=wi_1,
			action_type="record_resignation",
			leave_date="2026-11-14",
			leave_reason="Nghỉ phép cá nhân",
		)

		# Reopen Cycle #2 from UI using the exact default UI label `"Chăm sóc lại"`
		self.h.now = datetime(2026, 11, 20, 9, 30, 0)
		reop = mkt_rpc.lifecycle_action(
			work_item=wi_1,
			action_type="reopen_new_cycle",
			cycle_source="Chăm sóc lại",
			target_factory="Luxshare Vân Trung",
			target_industrial_zone="KCN Vân Trung",
			note="Mở đợt chăm sóc lại",
		)
		wi_2 = reop["work_item"]
		self.assertEqual(reop["lead"], lead_id)
		self.assertEqual(reop["worker_code"], fixed_wcode)
		self.assertEqual(reop["cycle_number"], 2)
		self.assertEqual(reop["cycle_source"], "Chăm sóc lại")
		self.assertEqual(reop["cycle_source_group"], "resigned_recare")

		prof2 = mkt_rpc.worker_profile(work_item=wi_2)
		self.assertEqual(prof2["worker"]["worker_code"], fixed_wcode)
		self.assertEqual(prof2["worker"]["initial_source_group"], "facebook_ads")
		self.assertEqual(prof2["worker"]["original_source"], "Facebook Ads Chiến Dịch Tháng 11")
		self.assertEqual(prof2["current_cycle"]["cycle_source"], "Chăm sóc lại")
		self.assertEqual(prof2["current_cycle"]["cycle_source_group"], "resigned_recare")

		# Filter Dashboard, Drilldown, and Excel by BOTH `"NLĐ cũ chăm lại"` (UI label) AND `"resigned_recare"` (select value)
		for filter_val in ("NLĐ cũ chăm lại", "resigned_recare"):
			ov = mkt_rpc.get_cskh_overview(
				date_from="2026-11-01",
				date_to="2026-11-30",
				as_of="2026-11-20 12:00:00",
				source=filter_val,
				source_mode="cycle",
			)
			self.assertEqual(ov["filter_echo"]["cycle_source_group"], "resigned_recare")
			self.assertEqual(ov["summary_cards"]["cycles_opened_in_period"]["value"], 1)
			self.assertEqual(ov["summary_cards"]["active_cycles_now"]["value"], 1)
			src_map = {r["source_group"]: r for r in ov["by_source_rows"]}
			self.assertIn("resigned_recare", src_map)
			self.assertEqual(src_map["resigned_recare"]["label_vi"], "NLĐ cũ chăm lại")
			self.assertEqual(src_map["resigned_recare"]["cycles_opened"], 1)

			dd = mkt_rpc.get_marketing_drilldown(
				metric_key="cycles_opened_in_period",
				date_from="2026-11-01",
				date_to="2026-11-30",
				as_of="2026-11-20 12:00:00",
				source=filter_val,
				source_mode="cycle",
			)
			self.assertEqual(dd["total"], 1)
			self.assertEqual(dd["items"][0]["worker_code"], fixed_wcode)
			self.assertEqual(dd["items"][0]["work_item"], wi_2)
			self.assertEqual(dd["items"][0]["initial_source_group"], "facebook_ads")
			self.assertEqual(dd["items"][0]["cycle_source_group"], "resigned_recare")
			self.assertEqual(dd["items"][0]["cycle_source_label_vi"], "NLĐ cũ chăm lại")
			self.assertEqual(dd["items"][0]["cycle_source_detail"], "Chăm sóc lại")

			exp_dd = mkt_rpc.export_marketing_excel(
				export_target="drilldown",
				metric_key="cycles_opened_in_period",
				date_from="2026-11-01",
				date_to="2026-11-30",
				as_of="2026-11-20 12:00:00",
				source=filter_val,
				source_mode="cycle",
			)
			self.assertEqual(exp_dd["row_count"], 1)
			dl_dd = mkt_rpc.download_marketing_export(job_id=exp_dd["job_id"])
			wb_dd = openpyxl.load_workbook(io.BytesIO(dl_dd["content"]))
			ws_dd = wb_dd["Danh_Sach_Chi_Tiet"]
			dd_rows = list(ws_dd.iter_rows(values_only=True))
			self.assertEqual(len(dd_rows), 2)
			row_strs = [str(c or "") for c in dd_rows[1]]
			self.assertIn(fixed_wcode, row_strs)
			self.assertIn(wi_2, row_strs)
			self.assertIn("facebook_ads", row_strs)
			self.assertIn("resigned_recare", row_strs)
			self.assertIn("NLĐ cũ chăm lại (Chăm sóc lại)", row_strs)

			exp_ov = mkt_rpc.export_marketing_excel(
				export_target="overview_per_cskh",
				date_from="2026-11-01",
				date_to="2026-11-30",
				as_of="2026-11-20 12:00:00",
				source=filter_val,
				source_mode="cycle",
			)
			dl_ov = mkt_rpc.download_marketing_export(job_id=exp_ov["job_id"])
			wb_ov = openpyxl.load_workbook(io.BytesIO(dl_ov["content"]))
			src_sheet_cells = [
				str(c or "") for r in wb_ov["Theo_Nguon"].iter_rows(values_only=True) for c in r
			]
			self.assertIn("resigned_recare", src_sheet_cells)
			self.assertIn("NLĐ cũ chăm lại", src_sheet_cells)

		# Verify `source_mode='original'` still attributes this worker's origin to `facebook_ads` (NOT `resigned_recare`)
		dd_orig_fb = mkt_rpc.get_marketing_drilldown(
			metric_key="cycles_opened_in_period",
			date_from="2026-11-01",
			date_to="2026-11-30",
			as_of="2026-11-20 12:00:00",
			source="Facebook Ads",
			source_mode="original",
		)
		self.assertEqual(dd_orig_fb["total"], 2)  # Cycle #1 and Cycle #2 of the same Facebook-origin worker
		dd_orig_recare = mkt_rpc.get_marketing_drilldown(
			metric_key="cycles_opened_in_period",
			date_from="2026-11-01",
			date_to="2026-11-30",
			as_of="2026-11-20 12:00:00",
			source="NLĐ cũ chăm lại",
			source_mode="original",
		)
		self.assertEqual(dd_orig_recare["total"], 0)

		# 3. Read-only audit (`apply=False`) & controlled remediation (`apply=True`) for DEV rows misclassified as `'other'`
		# Seed 3 misclassified Work Items + 1 Lead (with clear accented evidence) and 3 legitimate `'other'` Work Items + 1 Lead
		for suffix, isg, isd, wi_acq, rrt in (
			("MIS-RECARE", "facebook_ads", "Facebook", "Chăm sóc lại", "resigned_recare"),
			("MIS-CTV", "other", "Cộng tác viên giới thiệu", "Cộng tác viên", "new_intake"),
			("MIS-SELF", "self_sourced", "Tự khai thác", "Tự khai thác", "new_intake"),
			("LEGIT-ZALO", "other", "Website tuyển dụng", "Zalo", "new_intake"),
			("LEGIT-OTHER", "facebook_ads", "Facebook", "Nguồn khác", "new_intake"),
			("LEGIT-XFER", "facebook_ads", "Facebook", "Đổi đơn vị tiếp nhận", "factory_transfer"),
		):
			lid_x = f"LEAD-F09-{suffix}"
			wid_x = f"WI-F09-{suffix}"
			self.h.make_doc(
				{
					"doctype": "CRM Lead",
					"name": lid_x,
					"first_name": f"Ứng viên {suffix}",
					"lead_name": f"Ứng viên {suffix}",
					"mobile_no": f"+84971000{len(suffix):03d}",
					"cskh_worker_code": f"WKR-{suffix}",
					"cskh_initial_source_group": isg,
					"cskh_initial_source_detail": isd,
					"source": isd,
				}
			).insert()
			self.h.make_doc(
				{
					"doctype": "CSKH Work Item",
					"name": wid_x,
					"campaign": "CAMP-KCN-01",
					"lead": lid_x,
					"status": "closed",
					"cycle_number": 2 if rrt != "new_intake" else 1,
					"cycle_source_group": "other",
					"acquisition_channel": wi_acq,
					"reopen_reason_type": rrt,
				}
			).insert()

		# Attach a Placement with `cycle_source_group='other'` to `WI-F09-MIS-RECARE` to verify placement sync on `apply=True`
		self.h.make_doc(
			{
				"doctype": "CSKH Placement",
				"name": "PLC-F09-MIS-RECARE",
				"work_item": "WI-F09-MIS-RECARE",
				"lead": "LEAD-F09-MIS-RECARE",
				"campaign": "CAMP-KCN-01",
				"cycle_source_group": "other",
				"receiving_company": "Luxshare Vân Trung",
				"actual_start_date": "2026-11-20",
				"owner_at_placement": "staff.a@crm.vn",
				"employment_status": "working",
			}
		).insert()

		# Step 3a: Read-only audit (`apply=False` default) -> ZERO DB mutations!
		audit_ro = audit_and_remediate_misclassified_other_source_groups(apply=False)
		self.assertEqual(audit_ro["mode"], "read_only_audit")
		self.assertEqual(audit_ro["work_items_other_total"], 6)
		self.assertEqual(audit_ro["work_items_remediable_count"], 3)
		self.assertEqual(audit_ro["work_items_legitimate_other_preserved_count"], 3)
		self.assertEqual(
			audit_ro["work_items_by_proposed_group"],
			{"ctv_referral": 1, "resigned_recare": 1, "self_sourced": 1},
		)
		self.assertEqual(audit_ro["leads_other_total"], 2)
		self.assertEqual(audit_ro["leads_remediable_count"], 1)
		self.assertEqual(audit_ro["leads_legitimate_other_preserved_count"], 1)
		self.assertEqual(audit_ro["audit_events_logged_count"], 0)
		# Verify DB was NOT modified in read-only mode
		self.assertEqual(
			self.h.get_value("CSKH Work Item", "WI-F09-MIS-RECARE", "cycle_source_group"), "other"
		)
		self.assertEqual(
			self.h.get_value("CRM Lead", "LEAD-F09-MIS-CTV", "cskh_initial_source_group"), "other"
		)

		# Step 3b: Controlled remediation (`apply=True`) -> fixes ONLY evidence-backed rows & preserves legitimate `'other'`!
		rem = audit_and_remediate_misclassified_other_source_groups(apply=True, actor="mgr.north@crm.vn")
		self.assertEqual(rem["mode"], "applied")
		self.assertEqual(rem["work_items_remediable_count"], 3)
		self.assertEqual(rem["placements_synced_count"], 1)
		self.assertEqual(rem["audit_events_logged_count"], 4)

		self.assertEqual(
			self.h.get_value("CSKH Work Item", "WI-F09-MIS-RECARE", "cycle_source_group"), "resigned_recare"
		)
		self.assertEqual(
			self.h.get_value("CSKH Work Item", "WI-F09-MIS-RECARE", "acquisition_channel"), "Chăm sóc lại"
		)
		self.assertEqual(
			self.h.get_value("CSKH Placement", "PLC-F09-MIS-RECARE", "cycle_source_group"), "resigned_recare"
		)
		self.assertEqual(
			self.h.get_value("CSKH Work Item", "WI-F09-MIS-CTV", "cycle_source_group"), "ctv_referral"
		)
		self.assertEqual(
			self.h.get_value("CSKH Work Item", "WI-F09-MIS-SELF", "cycle_source_group"), "self_sourced"
		)
		self.assertEqual(
			self.h.get_value("CRM Lead", "LEAD-F09-MIS-CTV", "cskh_initial_source_group"), "ctv_referral"
		)

		# Legitimate `'other'` records MUST remain `'other'`!
		for legit_wi in ("WI-F09-LEGIT-ZALO", "WI-F09-LEGIT-OTHER", "WI-F09-LEGIT-XFER"):
			self.assertEqual(self.h.get_value("CSKH Work Item", legit_wi, "cycle_source_group"), "other")
		self.assertEqual(
			self.h.get_value("CRM Lead", "LEAD-F09-LEGIT-ZALO", "cskh_initial_source_group"), "other"
		)

	def test_f_ci_21_xlsx_save_flow_and_empty_db_content_private_storage_recovery(self) -> None:
		"""F-CI-21: `_save_private_export_xlsx` uses single Frappe write and download never accepts `content=b\"\"`."""
		self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "LEAD-FCI21-01",
				"first_name": "Nguyễn Thị Thúy",
				"lead_name": "Nguyễn Thị Thúy",
				"mobile_no": "0969111222",
				"cskh_worker_code": "WKR-FCI21-01",
				"cskh_initial_source_group": "facebook_ads",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-FCI21-01",
				"campaign": "CAMP-KCN-01",
				"lead": "LEAD-FCI21-01",
				"status": "in_progress",
				"assigned_to": "staff.a@crm.vn",
				"cycle_number": 1,
				"cycle_source_group": "facebook_ads",
			}
		).insert()

		with tempfile.TemporaryDirectory() as tmpdir:
			priv_dir = os.path.join(tmpdir, "private", "files")
			os.makedirs(priv_dir, exist_ok=True)
			captured_file_payloads: list[dict] = []
			disk_preexists_on_insert: list[bool] = []
			orig_get_doc = self.h.get_doc

			def _site_path(*parts: str) -> str:
				return os.path.join(tmpdir, *parts)

			def _spying_get_doc(arg1, arg2=None):
				doc = orig_get_doc(arg1, arg2)
				if isinstance(arg1, dict) and arg1.get("doctype") == "File":
					captured_file_payloads.append(dict(arg1))
					orig_insert = doc.insert

					def _checked_insert(*args, **kwargs):
						fname = str(arg1.get("file_name") or "")
						disk_preexists_on_insert.append(os.path.exists(os.path.join(priv_dir, fname)))
						res_doc = orig_insert(*args, **kwargs)
						# Flush `.xlsx` to site private storage just like Frappe's real `File.save_file()`.
						if fname and isinstance(arg1.get("content"), (bytes, bytearray)):
							with open(os.path.join(priv_dir, fname), "wb") as fh:
								fh.write(bytes(arg1["content"]))
						return res_doc

					object.__setattr__(doc, "insert", _checked_insert)
				return doc

			with (
				mock.patch.object(frappe, "get_site_path", side_effect=_site_path, create=True),
				mock.patch.object(frappe, "get_doc", side_effect=_spying_get_doc, create=True),
			):
				exp = marketing_reporting.export_marketing_excel(
					export_target="drilldown",
					metric_key="active_cycles_now",
					date_from="2026-11-01",
					date_to="2026-11-30",
					actor="mgr.north@crm.vn",
				)

				self.assertEqual(len(captured_file_payloads), 1)
				self.assertNotIn("file_url", captured_file_payloads[0])
				self.assertEqual(captured_file_payloads[0]["is_private"], 1)
				self.assertEqual(captured_file_payloads[0]["owner"], "Administrator")
				self.assertEqual(disk_preexists_on_insert, [False])

				job_row = self.h.get_value(
					"CSKH Export Job",
					exp["job_id"],
					["file_doc", "file_url"],
					as_dict=True,
				)
				file_id = str(job_row["file_doc"])
				file_url = str(job_row["file_url"])
				self.assertTrue(file_url.startswith("/private/files/"))
				priv_disk_files = os.listdir(priv_dir)
				self.assertEqual(priv_disk_files, [os.path.basename(file_url)])

				# Case 1: Persisted DB row has `content=b""` AND `fdoc.get_content()` returns `b""`;
				# real `.xlsx` bytes are stored only in private storage on disk.
				self.h.file_blobs.pop(file_id, None)
				self.h.set_value("File", file_id, "content", b"", update_modified=False)

				frappe.session.user = "mgr.north@crm.vn"
				dl_disk = mkt_rpc.download_marketing_export(job_id=exp["job_id"])
				self.assertIsInstance(dl_disk["content"], bytes)
				self.assertTrue(dl_disk["content"].startswith(b"PK\x03\x04"))
				self.assertEqual(frappe.response.get("type"), "download")
				self.assertEqual(frappe.response.get("filecontent"), dl_disk["content"])
				wb = openpyxl.load_workbook(io.BytesIO(dl_disk["content"]))
				ws_text = " ".join(
					str(c or "") for r in wb["Danh_Sach_Chi_Tiet"].iter_rows(values_only=True) for c in r
				)
				self.assertIn("Nguyễn Thị Thúy", ws_text)

				# Case 2: ORM `File.content` returns `b""`, while `File.get_content()` reads private storage.
				disk_path = os.path.join(priv_dir, os.path.basename(file_url))
				with open(disk_path, "rb") as fh:
					disk_bytes = fh.read()
				frappe_like_file = frappe._dict(
					name=file_id,
					file_name=os.path.basename(file_url),
					file_url=file_url,
					is_private=1,
					content=b"",
					get_content=lambda: disk_bytes,
					get_full_path=lambda: disk_path,
				)
				with mock.patch.object(
					frappe,
					"get_doc",
					side_effect=lambda dt, dn=None: (
						frappe_like_file if (dt == "File" and dn == file_id) else orig_get_doc(dt, dn)
					),
					create=True,
				):
					dl_via_api = marketing_reporting.download_marketing_export(
						job_id=exp["job_id"], actor="mgr.north@crm.vn"
					)
				self.assertEqual(dl_via_api["content"], disk_bytes)

				# Case 3: Empty 0-byte or missing private file must raise NotFound instead of serving `b""`.
				with open(disk_path, "wb") as fh:
					fh.write(b"")
				with self.assertRaises(NotFound):
					marketing_reporting.download_marketing_export(
						job_id=exp["job_id"], actor="mgr.north@crm.vn"
					)
				os.remove(disk_path)
				with self.assertRaises(NotFound):
					marketing_reporting.download_marketing_export(
						job_id=exp["job_id"], actor="mgr.north@crm.vn"
					)

				# Case 4: Traversal / non-private URLs and `is_private=0` File records are rejected.
				outside_secret = os.path.join(tmpdir, "site_config.json")
				with open(outside_secret, "wb") as fh:
					fh.write(b"PK\x03\x04secret")
				self.h.set_value(
					"File",
					file_id,
					{"file_url": "/private/files/../../site_config.json"},
					update_modified=False,
				)
				self.h.set_value(
					"CSKH Export Job",
					exp["job_id"],
					{"file_url": "/private/files/../../site_config.json"},
					update_modified=False,
				)
				with self.assertRaises(NotFound):
					marketing_reporting.download_marketing_export(
						job_id=exp["job_id"], actor="mgr.north@crm.vn"
					)

				self.h.set_value("File", file_id, "is_private", 0, update_modified=False)
				with self.assertRaises(Forbidden):
					marketing_reporting.download_marketing_export(
						job_id=exp["job_id"], actor="mgr.north@crm.vn"
					)

	def test_f_ci_21_team_leader_and_bod_xlsx_download_zero_pii_and_acl(self) -> None:
		"""F-CI-21: Team Leader & BOD download valid `.xlsx` from persisted private files with 0 PII & File ACL."""
		from crm_cskh import permissions

		for idx, (uid, wname, phone) in enumerate(
			(
				("staff.a@crm.vn", "Trần Thị Thu Hà", "0969222333"),
				("staff.other@crm.vn", "Lê Văn Ngoài Nhóm", "0969444555"),
			),
			start=1,
		):
			lid = f"LEAD-FCI21-ACL-{idx}"
			wid = f"WI-FCI21-ACL-{idx}"
			self.h.make_doc(
				{
					"doctype": "CRM Lead",
					"name": lid,
					"first_name": wname,
					"lead_name": wname,
					"mobile_no": phone,
					"cskh_worker_code": f"WKR-ACL-{idx}",
					"cskh_initial_source_group": "tiktok_ads",
				}
			).insert()
			self.h.make_doc(
				{
					"doctype": "CSKH Work Item",
					"name": wid,
					"campaign": "CAMP-KCN-01",
					"lead": lid,
					"status": "in_progress",
					"assigned_to": uid,
					"cycle_number": 1,
					"cycle_source_group": "tiktok_ads",
				}
			).insert()

		with tempfile.TemporaryDirectory() as tmpdir:
			priv_dir = os.path.join(tmpdir, "private", "files")
			os.makedirs(priv_dir, exist_ok=True)
			orig_get_doc = self.h.get_doc

			def _site_path(*parts: str) -> str:
				return os.path.join(tmpdir, *parts)

			def _persisting_get_doc(arg1, arg2=None):
				doc = orig_get_doc(arg1, arg2)
				if isinstance(arg1, dict) and arg1.get("doctype") == "File":
					orig_insert = doc.insert

					def _flush_insert(*args, **kwargs):
						res_doc = orig_insert(*args, **kwargs)
						fname = os.path.basename(
							str(res_doc.get("file_url") or res_doc.get("file_name") or "")
						)
						raw_b = self.h.file_blobs.pop(res_doc["name"], b"")
						if fname and raw_b:
							with open(os.path.join(priv_dir, fname), "wb") as fh:
								fh.write(raw_b)
						self.h.set_value("File", res_doc["name"], "content", b"", update_modified=False)
						return res_doc

					object.__setattr__(doc, "insert", _flush_insert)
				return doc

			with (
				mock.patch.object(frappe, "get_site_path", side_effect=_site_path, create=True),
				mock.patch.object(frappe, "get_doc", side_effect=_persisting_get_doc, create=True),
			):
				# 1. Team Leader exports PII drilldown & downloads persisted private `.xlsx`
				frappe.session.user = "mgr.north@crm.vn"
				exp_leader = mkt_rpc.export_marketing_excel(
					export_target="drilldown",
					metric_key="active_cycles_now",
					date_from="2026-11-01",
					date_to="2026-11-30",
				)
				self.assertTrue(exp_leader["includes_pii"])
				dl_leader = mkt_rpc.download_marketing_export(job_id=exp_leader["job_id"])
				self.assertTrue(dl_leader["content"].startswith(b"PK\x03\x04"))
				wb_leader = openpyxl.load_workbook(io.BytesIO(dl_leader["content"]))
				leader_text = " ".join(
					str(c or "")
					for sheet in wb_leader.worksheets
					for row in sheet.iter_rows(values_only=True)
					for c in row
				)
				self.assertIn("Trần Thị Thu Hà", leader_text)
				self.assertIn("0969222333", leader_text)
				self.assertNotIn("Lê Văn Ngoài Nhóm", leader_text)
				self.assertNotIn("0969444555", leader_text)

				# 2. BOD exports `overview_per_cskh`, `placement_cohort` & `drilldown` -> 0 PII everywhere
				frappe.session.user = "bod@crm.vn"
				for bod_target, mkey in (
					("overview_per_cskh", None),
					("placement_cohort", None),
					("drilldown", "active_cycles_now"),
				):
					exp_bod = mkt_rpc.export_marketing_excel(
						export_target=bod_target,
						metric_key=mkey,
						date_from="2026-11-01",
						date_to="2026-11-30",
					)
					self.assertFalse(exp_bod["includes_pii"])
					dl_bod = mkt_rpc.download_marketing_export(job_id=exp_bod["job_id"])
					self.assertTrue(dl_bod["content"].startswith(b"PK\x03\x04"))
					self.assertEqual(frappe.response.get("type"), "download")
					wb_bod = openpyxl.load_workbook(io.BytesIO(dl_bod["content"]))
					bod_text = " ".join(
						str(c or "")
						for sheet in wb_bod.worksheets
						for row in sheet.iter_rows(values_only=True)
						for c in row
					)
					for pii_tok in (
						"Trần Thị Thu Hà",
						"Lê Văn Ngoài Nhóm",
						"0969222333",
						"0969444555",
						"84969222333",
						"84969444555",
					):
						self.assertNotIn(pii_tok, bod_text)

				# 3. Cross-role ACL checks & direct private `File` permission denial
				with self.assertRaises(Forbidden):
					marketing_reporting.download_marketing_export(
						job_id=exp_leader["job_id"], actor="bod@crm.vn"
					)
				with self.assertRaises(Forbidden):
					marketing_reporting.download_marketing_export(
						job_id=exp_leader["job_id"], actor="staff.a@crm.vn"
					)
				with self.assertRaises(Forbidden):
					marketing_reporting.download_marketing_export(
						job_id=exp_leader["job_id"], actor="staff.other@crm.vn"
					)
				with self.assertRaises(Forbidden):
					marketing_reporting.download_marketing_export(
						job_id=exp_bod["job_id"], actor="mgr.north@crm.vn"
					)

				# Inspect private `File` ACL directly via `crm_cskh.permissions.linked_lead_has_permission`
				leader_file_id = self.h.get_value("CSKH Export Job", exp_leader["job_id"], "file_doc")
				bod_file_id = self.h.get_value("CSKH Export Job", exp_bod["job_id"], "file_doc")
				for fid in (leader_file_id, bod_file_id):
					fdoc = self.h.get_doc("File", fid)
					self.assertEqual(int(fdoc.get("is_private") or 0), 1)
					self.assertEqual(fdoc.get("owner"), "Administrator")
					self.assertTrue(str(fdoc.get("file_url") or "").startswith("/private/files/"))
					for non_sys_user in (
						"bod@crm.vn",
						"mgr.north@crm.vn",
						"staff.a@crm.vn",
						"staff.other@crm.vn",
					):
						self.assertFalse(
							permissions.linked_lead_has_permission(fdoc, "read", user=non_sys_user)
						)
					self.assertIsNone(
						permissions.linked_lead_has_permission(fdoc, "read", user="Administrator")
					)

	def test_f_ci_23_overview_single_pass_sql_budget_and_exact_parity(self) -> None:
		"""F-CI-23: Verify single-pass Overview query consolidation, ZERO `att2` subqueries, and 1:1 parity across edge cases."""
		camp = self.h.make_doc(
			{"doctype": "CSKH Campaign", "name": "CMP-FCI23", "title": "Chiến dịch F-CI-23", "code": "FCI23"}
		).insert()

		# Worker 1: Assigned NULL (`assigned_at` fallback -> `creation`), contacted by Staff A (connected) then Staff B (unconnected)
		l1 = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "LEAD-FCI23-1",
				"lead_name": "Nguyễn Văn An",
				"mobile_no": "+84911000111",
				"cskh_worker_code": "WKR-FCI23-1",
				"cskh_initial_source_group": "facebook_ads",
				"creation": "2026-11-05 08:00:00",
			}
		).insert()
		w1 = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-FCI23-1",
				"lead": l1.name,
				"campaign": camp.name,
				"cycle_number": 1,
				"cycle_source_group": "facebook_ads",
				"status": "in_progress",
				"assigned_to": "staff.b@crm.vn",
				"assigned_at": None,
				"creation": "2026-11-05 09:00:00",
				"referrer": "REF-A",
				"target_factory": "Nhà máy Alpha",
				"attempt_count": 2,
			}
		).insert()
		# Earlier connected attempt by Staff A -> credits `distinct_connected_workers_in_period`
		self.h.make_doc(
			{
				"doctype": "CSKH Contact Attempt",
				"name": "ATT-FCI23-1",
				"work_item": w1.name,
				"lead": l1.name,
				"performed_by": "staff.a@crm.vn",
				"occurred_at": "2026-11-06 10:00:00",
				"contact_attempt_snapshot": 1,
				"connected_snapshot": 1,
				"outcome_code": "answered",
				"channel": "call",
			}
		).insert()
		# Later unconnected attempt by Staff B -> `distinct_workers_contacted_in_period` attributes to Staff B
		self.h.make_doc(
			{
				"doctype": "CSKH Contact Attempt",
				"name": "ATT-FCI23-2",
				"work_item": w1.name,
				"lead": l1.name,
				"performed_by": "staff.b@crm.vn",
				"occurred_at": "2026-11-07 11:00:00",
				"contact_attempt_snapshot": 1,
				"connected_snapshot": 0,
				"outcome_code": "no_answer",
				"channel": "call",
			}
		).insert()
		# Voided attempt by Staff A -> must be excluded from all metrics & distinct counts
		att_void = self.h.make_doc(
			{
				"doctype": "CSKH Contact Attempt",
				"name": "ATT-FCI23-VOID",
				"work_item": w1.name,
				"lead": l1.name,
				"performed_by": "staff.a@crm.vn",
				"occurred_at": "2026-11-08 12:00:00",
				"contact_attempt_snapshot": 1,
				"connected_snapshot": 1,
				"outcome_code": "answered",
				"channel": "call",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Attempt Correction",
				"name": "AC-FCI23-VOID",
				"attempt": att_void.name,
				"action": "void",
				"status": "approved",
			}
		).insert()

		# Worker 2: Unassigned (`assigned_to=''`) cycle & attempt & placement -> must count in Admin/BOD totals, not per_cskh_rows
		l2 = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "LEAD-FCI23-2",
				"lead_name": "Trần Văn Bình",
				"mobile_no": "+84911000222",
				"cskh_worker_code": "WKR-FCI23-2",
				"cskh_initial_source_group": "tiktok_ads",
				"creation": "2026-11-09 08:00:00",
			}
		).insert()
		w2 = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-FCI23-2",
				"lead": l2.name,
				"campaign": camp.name,
				"cycle_number": 1,
				"cycle_source_group": "tiktok_ads",
				"status": "completed",
				"assigned_to": "",
				"assigned_at": "2026-11-09 09:00:00",
				"creation": "2026-11-09 09:00:00",
				"has_gt7d_milestone": 1,
			}
		).insert()
		p2 = self.h.make_doc(
			{
				"doctype": "CSKH Placement",
				"name": "PLC-FCI23-2",
				"work_item": w2.name,
				"lead": l2.name,
				"owner_at_placement": "",
				"actual_start_date": "2026-11-10",
				"employment_status": "working",
				"has_effective_milestone": 1,
				"receiving_company": "Nhà máy Beta",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Milestone Event",
				"name": "MS-FCI23-2",
				"placement": p2.name,
				"work_item": w2.name,
				"status": "effective",
				"achieved_date": "2026-11-17",
				"confirmed_at": "2026-11-17 15:00:00",
				"credited_owner": "",
			}
		).insert()

		# Worker 3: October Lead reopened in Nov; Follow-up tasks (overdue + on-time + late), interviews, joining, placement Cohort A (for Staff A)
		l3 = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "LEAD-FCI23-3",
				"lead_name": "Lê Thị Cúc",
				"mobile_no": "+84911000333",
				"cskh_worker_code": "WKR-FCI23-3",
				"cskh_initial_source_group": "facebook_ads",
				"creation": "2026-10-01 07:00:00",
			}
		).insert()
		w3 = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-FCI23-3",
				"lead": l3.name,
				"campaign": camp.name,
				"cycle_number": 2,
				"cycle_source_group": "facebook_ads",
				"status": "completed",
				"assigned_to": "staff.a@crm.vn",
				"assigned_at": "2026-11-02 10:00:00",
				"creation": "2026-10-01 08:00:00",
				"referrer": "REF-A",
				"target_factory": "Nhà máy Alpha",
				"has_gt7d_milestone": 1,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CRM Task",
				"name": "TASK-FCI23-ON",
				"cskh_is_followup": 1,
				"cskh_work_item": w3.name,
				"assigned_to": "staff.a@crm.vn",
				"due_date": "2026-11-12 17:00:00",
				"modified": "2026-11-12 16:00:00",
				"status": "Done",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CRM Task",
				"name": "TASK-FCI23-OD",
				"cskh_is_followup": 1,
				"cskh_work_item": w1.name,
				"assigned_to": "staff.b@crm.vn",
				"due_date": "2026-11-15 17:00:00",
				"modified": "2026-11-16 09:00:00",
				"status": "Todo",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Interview Appointment",
				"name": "IV-FCI23-3",
				"work_item": w3.name,
				"owner_user": "staff.a@crm.vn",
				"result_owner": "staff.a@crm.vn",
				"status": "passed",
				"creation": "2026-11-03 09:00:00",
				"scheduled_at": "2026-11-04 10:00:00",
				"attended_at": "2026-11-04 10:30:00",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Joining Appointment",
				"name": "JA-FCI23-3",
				"work_item": w3.name,
				"owner_user": "staff.a@crm.vn",
				"status": "scheduled",
				"expected_start_date": "2026-11-06",
			}
		).insert()
		p3 = self.h.make_doc(
			{
				"doctype": "CSKH Placement",
				"name": "PLC-FCI23-3",
				"work_item": w3.name,
				"lead": l3.name,
				"owner_at_placement": "staff.a@crm.vn",
				"actual_start_date": "2026-11-06",
				"employment_status": "working",
				"has_effective_milestone": 1,
				"receiving_company": "Nhà máy Alpha",
				"referrer": "REF-A",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Milestone Event",
				"name": "MS-FCI23-3",
				"placement": p3.name,
				"work_item": w3.name,
				"status": "effective",
				"achieved_date": "2026-11-14",
				"confirmed_at": "2026-11-14 11:00:00",
				"credited_owner": "staff.a@crm.vn",
			}
		).insert()

		# Capture every SQL executed inside Admin `get_cskh_overview`
		ov_sql: list[str] = []
		orig_sql = frappe.db.sql

		def _trace_sql(query, values=None, **kwargs):
			ov_sql.append(str(query).lower())
			return orig_sql(query, values, **kwargs)

		frappe.db["sql"] = _trace_sql
		try:
			frappe.session.user = "admin@crm.vn"
			ov_admin = mkt_rpc.get_cskh_overview(
				date_from="2026-11-01",
				date_to="2026-11-20",
				as_of="2026-11-20 10:00:00",
			)
		finally:
			frappe.db["sql"] = orig_sql

		# Assert F-CI-23 SQL discipline: NO `att2`/`wi2` correlated subqueries, all fact queries have WHERE, bounded count
		self.assertFalse(any("att2" in q for q in ov_sql), f"Correlated `att2` subquery found in: {ov_sql}")
		self.assertFalse(any("wi_d" in q for q in ov_sql), f"Correlated `wi_d` subquery found in: {ov_sql}")
		self.assertLessEqual(len(ov_sql), 32, f"Expected <=32 SQL queries in Overview, got {len(ov_sql)}")
		for q in ov_sql:
			q_norm = " ".join(q.split())
			for fact_tbl in ("`tabcskh work item`", "`tabcskh placement`", "`tabcskh contact attempt`"):
				if f"from {fact_tbl}" in q_norm:
					self.assertIn(" where ", q_norm, f"Unfiltered full-table query detected: {q}")
		att_queries = [q for q in ov_sql if "from `tabcskh contact attempt`" in " ".join(q.split())]
		self.assertLessEqual(
			len(att_queries), 3, f"Expected <=3 queries hitting Contact Attempt, got {len(att_queries)}"
		)

		# Verify Admin Overview cards match individual drilldown totals 1:1 (including empty-owner & void exclusion & NULL assigned_at!)
		cards = ov_admin["summary_cards"]
		self.assertEqual(
			cards["new_workers_in_period"]["value"], 2
		)  # L1 (NULL assigned_at->creation) + L2; L3 lead created Oct 1
		self.assertEqual(cards["cycles_opened_in_period"]["value"], 3)
		self.assertEqual(
			cards["distinct_workers_contacted_in_period"]["value"], 1
		)  # L1 via Staff B (voided ATT ignored)
		self.assertEqual(
			cards["distinct_connected_workers_in_period"]["value"], 1
		)  # L1 had Staff A connected!
		self.assertEqual(cards["contact_logs_in_period"]["value"], 2)  # ATT-1 + ATT-2 (void excluded)
		self.assertEqual(cards["connected_logs_in_period"]["value"], 1)  # ATT-1 only
		self.assertEqual(cards["tasks_due_in_period"]["value"], 2)
		self.assertEqual(cards["tasks_overdue_now"]["value"], 1)
		self.assertEqual(cards["on_time_task_completion_rate"]["value"]["pct"], 50.0)
		self.assertEqual(cards["new_placements_in_period"]["value"], 2)  # PLC-3 + empty-owner PLC-2
		self.assertEqual(cards["ever_gt7d_historical"]["value"], 2)  # WI-2 + WI-3

		row_map = {r["staff"]: r for r in ov_admin["per_cskh_rows"]}
		self.assertNotIn("", row_map)
		self.assertEqual(row_map["staff.b@crm.vn"]["distinct_workers_contacted_in_period"], 1)
		self.assertEqual(row_map["staff.a@crm.vn"]["distinct_workers_contacted_in_period"], 0)
		self.assertEqual(row_map["staff.a@crm.vn"]["connected_logs_in_period"], 1)

		for mk in (
			"new_workers_in_period",
			"cycles_opened_in_period",
			"active_cycles_now",
			"distinct_workers_contacted_in_period",
			"distinct_connected_workers_in_period",
			"contact_logs_in_period",
			"connected_logs_in_period",
			"tasks_due_in_period",
			"tasks_overdue_now",
			"new_placements_in_period",
			"ever_gt7d_historical",
		):
			dd = mkt_rpc.get_marketing_drilldown(
				metric_key=mk, date_from="2026-11-01", date_to="2026-11-20", as_of="2026-11-20 10:00:00"
			)
			self.assertEqual(
				cards[mk]["value"], dd["total"], f"Overview card vs Drilldown mismatch for `{mk}`"
			)

		# Verify Team, Staff, BOD (0-PII), Dimension filters & Excel export parity
		for actor_u, filt in (
			(
				"admin@crm.vn",
				{
					"source_group": "facebook_ads",
					"campaign": camp.name,
					"referrer": "REF-A",
					"receiving_company": "Alpha",
				},
			),
			("mgr.north@crm.vn", {}),
			("staff.a@crm.vn", {}),
			("bod@crm.vn", {"source_group": "facebook_ads"}),
		):
			frappe.session.user = actor_u
			ov_f = mkt_rpc.get_cskh_overview(
				date_from="2026-11-01", date_to="2026-11-20", as_of="2026-11-20 10:00:00", **filt
			)
			if actor_u == "bod@crm.vn":
				self.assertFalse(ov_f["allow_pii"])
				self.assertEqual(ov_f["actor_scope"], "bod")
			coh_f = marketing_reporting.get_placement_cohort_report(
				date_from="2026-11-01", date_to="2026-11-20", as_of="2026-11-20 10:00:00", **filt
			)
			self.assertEqual(
				sum(r["cohort_n"] for r in ov_f["per_cskh_rows"]),
				coh_f["cohort_totals"]["N"],
			)
			exp_f = mkt_rpc.export_marketing_excel(
				export_target="overview_per_cskh",
				date_from="2026-11-01",
				date_to="2026-11-20",
				as_of="2026-11-20 10:00:00",
				**filt,
			)
			self.assertEqual(exp_f["row_count"], len(ov_f["per_cskh_rows"]))

		# Verify MariaDB SQL dialect helper avoids `!= ''` / `nullif(..., '')` on DATETIME columns
		orig_db_type = getattr(frappe.db, "db_type", None)
		frappe.db["db_type"] = "mariadb"
		try:
			plan_nw = marketing_reporting._build_metric_sql_plan(
				"new_workers_in_period",
				marketing_reporting.build_filter_spec(
					date_from="2026-11-01", date_to="2026-11-20", actor="admin@crm.vn"
				),
			)
			self.assertIn("`wi`.`assigned_at` is null", plan_nw.where_sql.lower())
			self.assertNotIn("nullif(`wi`.`assigned_at`, '')", plan_nw.where_sql.lower())
		finally:
			frappe.db["db_type"] = orig_db_type

	def test_f_nt22_campaign_new_requires_min_8_and_defaults_to_8(self) -> None:
		"""F-NT22-PREP-01 (New campaign): DocType metadata, server API, and models enforce `target_workdays >= 8` (default `8`) on new campaigns and cycles."""
		from crm_cskh.patches.v5_0.kcn_worker_care_7days import ensure_self_sourced_default_campaign

		self._seed_dev_demo_accounts()
		self.h.now = datetime(2026, 12, 1, 9, 0, 0)

		for dt_path in (
			os.path.join(_APP_ROOT, "crm_cskh", "crm_cskh", "doctype", "cskh_campaign", "cskh_campaign.json"),
			os.path.join(
				_APP_ROOT, "crm_cskh", "crm_cskh", "doctype", "cskh_work_item", "cskh_work_item.json"
			),
		):
			with open(dt_path, encoding="utf-8") as fh:
				meta = json.load(fh)
			tw_field = next(f for f in meta["fields"] if f.get("fieldname") == "target_workdays")
			self.assertEqual(str(tw_field.get("default")), "8")

		frappe.session.user = "crm.admin@dev.local"
		created = campaigns_api.save(
			code="CAMP-NT22-DEFAULT8",
			title="Chiến dịch mặc định >= 8 công",
			status="Active",
			allow_self_sourced=1,
		)
		self.assertEqual(
			self.h.get_value("CSKH Campaign", created["campaign"], "target_workdays"),
			8,
		)
		listed = campaigns_api.list(campaign=created["campaign"])["items"][0]
		self.assertEqual(listed["target_workdays"], 8)

		for bad_days in (7, 5, 0, -1):
			with self.assertRaises(InvalidRequest):
				campaigns_api.save(
					code=f"CAMP-BAD-{bad_days}",
					title="Invalid target_workdays",
					status="Draft",
					target_workdays=bad_days,
				)
			with self.assertRaises(frappe.ValidationError):
				doc_bad = self.h.make_doc(
					{
						"doctype": "CSKH Campaign",
						"code": f"CAMP-MODEL-BAD-{bad_days}",
						"title": "Model Invalid",
						"status": "Draft",
						"target_workdays": bad_days,
					}
				)
				Campaign.validate(doc_bad)

		bad_lead = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"first_name": "NLĐ Kiểm Thử Mốc",
				"lead_name": "NLĐ Kiểm Thử Mốc",
				"mobile_no": "+84917777001",
			}
		).insert()
		with self.assertRaises(frappe.ValidationError):
			wi_bad = self.h.make_doc(
				{
					"doctype": "CSKH Work Item",
					"campaign": created["campaign"],
					"lead": bad_lead.name,
					"status": "queued",
					"target_workdays": 7,
					"legacy_7d_rule": 0,
				}
			)
			WorkItem.validate(wi_bad)

		ok_wi = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"campaign": created["campaign"],
				"lead": bad_lead.name,
				"status": "queued",
				"target_workdays": None,
				"legacy_7d_rule": 0,
			}
		)
		WorkItem.validate(ok_wi)
		ok_wi.insert()
		self.assertEqual(ok_wi.target_workdays, 8)

		def_camp_name = ensure_self_sourced_default_campaign()
		self.assertGreaterEqual(
			int(self.h.get_value("CSKH Campaign", def_camp_name, "target_workdays") or 0),
			8,
		)
		intake = worker_intake.add_self_sourced_worker(
			phone="0917777002",
			full_name="Nguyễn Tự Khai Thác Tám Ngày",
			actor="staff.a@dev.local",
		)
		self.assertGreaterEqual(
			int(self.h.get_value("CSKH Work Item", intake["work_item"], "target_workdays") or 0),
			8,
		)
		detail = read_model.get_work_item_detail(intake["work_item"], actor="staff.a@dev.local")
		self.assertGreaterEqual(detail["work_item"]["target_workdays"], 8)

	def test_f_nt22_campaign_legacy_7d_field_edit_preserves_7_no_silent_migration_and_blocks_new_cycles(
		self,
	) -> None:
		"""F-NT22-PREP-01 (Legacy unchanged): Historical 7-day campaigns are NOT silently upgraded by migrations or non-threshold field edits, and cannot open new cycles while `< 8`."""
		from crm_cskh.api import workflow as workflow_api
		from crm_cskh.patches.v5_0.kcn_worker_care_7days import ensure_self_sourced_default_campaign
		from crm_cskh.patches.v6_0.marketing_crm_lifecycle import backfill_v6_worker_and_cycle_metadata

		self._seed_dev_demo_accounts()
		self.h.now = datetime(2026, 12, 1, 9, 15, 0)
		frappe.session.user = "crm.admin@dev.local"

		# Seed historical 7-day Active campaign + historical closed 7-day Work Item
		self.h.conn.execute(
			"""
			INSERT INTO `tabCSKH Campaign` (`name`, `code`, `title`, `description`, `status`, `target_workdays`, `allow_self_sourced`, `creation`, `modified`)
			VALUES ('CAMP-LEGACY-7D', 'CAMP-LEGACY-7D', 'Legacy 7d Campaign', 'Mô tả cũ', 'Active', 7, 1, '2026-09-01 08:00:00', '2026-09-01 08:00:00')
			"""
		)
		# Also simulate a pre-existing default self-sourced campaign with `target_workdays=7` AND a valid `>= 8` active campaign
		def_camp = ensure_self_sourced_default_campaign()
		self.h.set_value("CSKH Campaign", def_camp, "target_workdays", 7, update_modified=False)
		active_8d = campaigns_api.save(
			code="CAMP-ACTIVE-8D",
			title="Chiến dịch mới 8 ngày",
			status="Active",
			target_workdays=8,
			allow_self_sourced=1,
		)

		leg_lead = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"first_name": "NLĐ Legacy 7 Công",
				"lead_name": "NLĐ Legacy 7 Công",
				"mobile_no": "+84917777003",
			}
		).insert()
		leg_wi = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"campaign": "CAMP-LEGACY-7D",
				"lead": leg_lead.name,
				"status": "closed",
				"owner_at_close": "staff.a@dev.local",
				"closed_by": "staff.a@dev.local",
				"worker_stage": "completed_7_days",
				"workdays_completed": 7,
				"target_workdays": 7,
				"legacy_7d_rule": 1,
			}
		).insert()

		# 1. Migration backfill MUST NOT silently upgrade legacy `< 8` campaigns!
		backfill_v6_worker_and_cycle_metadata()
		self.assertEqual(self.h.get_value("CSKH Campaign", "CAMP-LEGACY-7D", "target_workdays"), 7)
		self.assertEqual(self.h.get_value("CSKH Campaign", def_camp, "target_workdays"), 7)
		self.assertEqual(self.h.get_value("CSKH Work Item", leg_wi.name, "target_workdays"), 7)

		# 2. Editing non-threshold fields (`title`, `description`, `factory_name`, `status`) keeps `target_workdays == 7`!
		edited = campaigns_api.save(
			campaign="CAMP-LEGACY-7D",
			code="CAMP-LEGACY-7D",
			title="Legacy 7d Campaign (Sửa mô tả)",
			description="Đã cập nhật ghi chú chiến dịch cũ",
			factory_name="Canon Quế Võ",
			status="Active",
		)
		self.assertEqual(edited["target_workdays"], 7)
		self.assertEqual(self.h.get_value("CSKH Campaign", "CAMP-LEGACY-7D", "target_workdays"), 7)
		self.assertEqual(
			campaigns_api.list(campaign="CAMP-LEGACY-7D")["items"][0]["target_workdays"],
			7,
		)

		# Explicitly submitting `< 8` via API is still rejected
		with self.assertRaises(InvalidRequest):
			campaigns_api.save(
				campaign="CAMP-LEGACY-7D",
				title="Legacy 7d Explicit 7",
				status="Active",
				target_workdays=7,
			)

		# 3. Selectable intake campaigns exclude `< 8` legacy campaigns and switch default to valid `>= 8` campaign
		intake_list = worker_intake.list_intake_campaigns(actor="staff.a@dev.local")
		listed_ids = {c["campaign"] for c in intake_list["items"]}
		self.assertNotIn("CAMP-LEGACY-7D", listed_ids)
		self.assertNotIn(def_camp, listed_ids)
		self.assertIn(active_8d["campaign"], listed_ids)
		self.assertEqual(intake_list["default_campaign"], active_8d["campaign"])

		# 4. Creating or opening ANY new CareCycle on `CAMP-LEGACY-7D` while `< 8` is strictly blocked!
		with self.assertRaises(InvalidRequest):
			worker_intake.add_self_sourced_worker(
				phone="0917777004",
				full_name="NLĐ Bị Chặn Do Legacy 7d",
				campaign="CAMP-LEGACY-7D",
				actor="staff.a@dev.local",
			)
		with self.assertRaises(InvalidRequest):
			mkt_rpc.open_new_care_cycle(
				lead=leg_lead.name,
				reason_type="resigned_recare",
				reason="Thử mở chu kỳ mới trên campaign legacy 7d",
				campaign="CAMP-LEGACY-7D",
				assigned_to="staff.a@dev.local",
			)
		with self.assertRaises(InvalidRequest):
			workflow_api.reopen_work_item(
				work_item=leg_wi.name,
				target_user="staff.a@dev.local",
				reason="Thử reopen trực tiếp Work Item legacy 7d",
				idempotency_key="reopen-leg-7d-blocked",
			)

	def test_f_nt22_campaign_legacy_7d_intentional_upgrade_to_8_unlocks_new_cycles(self) -> None:
		"""F-NT22-PREP-01 (Legacy intentionally upgraded): Upgrading a legacy 7-day campaign to `>= 8` preserves closed 7-day cycles and unlocks new `>= 8` cycles."""
		self._seed_dev_demo_accounts()
		self.h.now = datetime(2026, 12, 1, 9, 30, 0)
		frappe.session.user = "crm.admin@dev.local"

		self.h.conn.execute(
			"""
			INSERT INTO `tabCSKH Campaign` (`name`, `code`, `title`, `status`, `target_workdays`, `allow_self_sourced`, `creation`, `modified`)
			VALUES ('CAMP-LEGACY-UPG', 'CAMP-LEGACY-UPG', 'Legacy 7d To Upgrade', 'Active', 7, 1, '2026-08-15 08:00:00', '2026-08-15 08:00:00')
			"""
		)
		hist_lead = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"first_name": "NLĐ Lịch Sử Giữ Nguyên",
				"lead_name": "NLĐ Lịch Sử Giữ Nguyên",
				"mobile_no": "+84917777009",
			}
		).insert()
		hist_wi = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"campaign": "CAMP-LEGACY-UPG",
				"lead": hist_lead.name,
				"status": "closed",
				"owner_at_close": "staff.a@dev.local",
				"closed_by": "staff.a@dev.local",
				"worker_stage": "completed_7_days",
				"workdays_completed": 7,
				"target_workdays": 7,
				"legacy_7d_rule": 1,
				"cycle_number": 1,
			}
		).insert()

		# Intentional upgrade from 7 -> 8
		upgraded = campaigns_api.save(
			campaign="CAMP-LEGACY-UPG",
			code="CAMP-LEGACY-UPG",
			title="Chiến dịch đã nâng lên 8 ngày công",
			status="Active",
			target_workdays=8,
			allow_self_sourced=1,
		)
		self.assertEqual(upgraded["target_workdays"], 8)
		self.assertEqual(self.h.get_value("CSKH Campaign", "CAMP-LEGACY-UPG", "target_workdays"), 8)

		# Closed historical cycle stays intact (`legacy_7d_rule=1`, `target_workdays=7`)
		self.assertEqual(self.h.get_value("CSKH Work Item", hist_wi.name, "legacy_7d_rule"), 1)
		self.assertEqual(self.h.get_value("CSKH Work Item", hist_wi.name, "target_workdays"), 7)

		# New intake & new recare cycles on `CAMP-LEGACY-UPG` now succeed with `target_workdays == 8`!
		new_intake = worker_intake.add_self_sourced_worker(
			phone="0917777010",
			full_name="NLĐ Mới Sau Nâng Cấp 8 Ngày",
			campaign="CAMP-LEGACY-UPG",
			actor="staff.a@dev.local",
		)
		self.assertEqual(
			int(self.h.get_value("CSKH Work Item", new_intake["work_item"], "target_workdays") or 0),
			8,
		)
		recare = mkt_rpc.open_new_care_cycle(
			lead=hist_lead.name,
			reason_type="resigned_recare",
			reason="Chăm sóc lại sau khi nâng cấp chiến dịch lên 8 ngày công",
			campaign="CAMP-LEGACY-UPG",
			assigned_to="staff.b@dev.local",
		)
		self.assertEqual(
			int(self.h.get_value("CSKH Work Item", recare["work_item"], "target_workdays") or 0),
			8,
		)
		self.assertEqual(
			int(self.h.get_value("CSKH Work Item", recare["work_item"], "legacy_7d_rule") or 0),
			0,
		)

	def test_f_nt22_prep_02_transfer_rbac_tasks_appointments_immutability_and_revoke_admin_only(
		self,
	) -> None:
		"""F-NT22-PREP-02: Hierarchy RBAC on transfer, full open task + pending appointment move, immutability, owner_changed audit & Admin-only revoke."""
		self._seed_dev_demo_accounts()
		self.h.now = datetime(2026, 12, 1, 10, 0, 0)

		# Create active CareCycle in Team 1 (`staff.a@dev.local`), opened 2026-11-15
		self.h.now = datetime(2026, 11, 15, 9, 0, 0)
		intake = worker_intake.add_self_sourced_worker(
			phone="0918888101",
			full_name="Phạm Thị Chuyển Giao",
			target_factory="Canon Quế Võ",
			actor="staff.a@dev.local",
		)
		wi_id = intake["work_item"]
		lead_id = intake["lead"]
		orig_worker_code = self.h.get_value("CRM Lead", lead_id, "cskh_worker_code")
		orig_init_source = self.h.get_value("CRM Lead", lead_id, "cskh_initial_source_group")
		orig_cycle_source = self.h.get_value("CSKH Work Item", wi_id, "cycle_source_group")
		orig_assigned_at = self.h.get_value("CSKH Work Item", wi_id, "assigned_at")

		frappe.session.user = "staff.a@dev.local"
		self.h.now = datetime(2026, 11, 16, 10, 0, 0)
		att = mkt_rpc.record_contact_log(
			work_item=wi_id,
			channel="phone_call",
			outcome_code="interested_callback",
			next_followup_at="2026-12-03 09:00:00",
			note="Đã trao đổi lịch phỏng vấn Canon",
		)
		# Add an unlinked lead open CRM Task (`status='Open'`) + a reminder task (`status='In Progress'`) + a completed historical task (`status='Done'`)
		orphan_open_task = self.h.make_doc(
			{
				"doctype": "CRM Task",
				"title": "Việc mở gắn trực tiếp Lead",
				"status": "Open",
				"due_date": "2026-12-04 10:00:00",
				"assigned_to": "staff.a@dev.local",
				"reference_doctype": "CRM Lead",
				"reference_docname": lead_id,
				"cskh_work_item": "",
				"cskh_is_followup": 0,
			}
		).insert()
		prog_task = self.h.make_doc(
			{
				"doctype": "CRM Task",
				"title": "Nhắc chuẩn bị hồ sơ",
				"status": "In Progress",
				"due_date": "2026-12-02 14:00:00",
				"assigned_to": "staff.a@dev.local",
				"reference_doctype": "CRM Lead",
				"reference_docname": lead_id,
				"cskh_work_item": wi_id,
				"cskh_is_followup": 1,
			}
		).insert()
		done_task = self.h.make_doc(
			{
				"doctype": "CRM Task",
				"title": "Tác vụ lịch sử đã xong",
				"status": "Done",
				"due_date": "2026-11-16 09:00:00",
				"assigned_to": "staff.a@dev.local",
				"reference_doctype": "CRM Lead",
				"reference_docname": lead_id,
				"cskh_work_item": wi_id,
				"cskh_is_followup": 1,
			}
		).insert()

		# Appointments:
		# - 1 concluded (`passed`) interview by `staff.a@dev.local` (historical owner & result_owner MUST stay immutable!)
		# - 1 pending interview (`pending`) + 1 scheduled interview (`scheduled`) -> MUST transfer `owner_user`!
		# - 1 pending joining (`pending`) -> MUST transfer `owner_user`!
		iv_passed = mkt_rpc.schedule_interview(
			work_item=wi_id,
			scheduled_at="2026-11-17 08:30:00",
			receiving_company="Canon Quế Võ",
		)
		self.h.now = datetime(2026, 11, 17, 11, 0, 0)
		mkt_rpc.record_interview_outcome(
			appointment_id=iv_passed["appointment_id"],
			status="passed",
			attended_at="2026-11-17 10:00:00",
		)
		iv_pending = mkt_rpc.schedule_interview(
			work_item=wi_id,
			scheduled_at="2026-12-05 08:30:00",
			receiving_company="Foxconn Bắc Giang",
		)
		iv_sched = self.h.make_doc(
			{
				"doctype": "CSKH Interview Appointment",
				"work_item": wi_id,
				"lead": lead_id,
				"campaign": intake["campaign"],
				"receiving_company": "Luxshare Vân Trung",
				"scheduled_at": "2026-12-06 08:30:00",
				"status": "scheduled",
				"owner_user": "staff.a@dev.local",
			}
		).insert()
		ja_pending = mkt_rpc.schedule_joining_appointment(
			work_item=wi_id,
			expected_start_date="2026-12-05",
			receiving_company="Canon Quế Võ",
			interview_appointment=iv_passed["appointment_id"],
		)

		self.h.now = datetime(2026, 12, 1, 10, 30, 0)

		# 1. Negative RBAC checks:
		#    - `staff.a` (Sales User), `bod@crm.vn` (BOD), `unscoped.mgr@dev.local` (Sales Manager without CRM Sales Hierarchy) -> Forbidden!
		#    - `team1.leader@dev.local` transferring to out-of-subtree `staff.c@dev.local` -> Forbidden!
		#    - `team2.leader@dev.local` transferring Team 1's item -> Forbidden!
		for denied_actor, target_u in (
			("staff.a@dev.local", "staff.b@dev.local"),
			("bod@crm.vn", "staff.b@dev.local"),
			("unscoped.mgr@dev.local", "staff.b@dev.local"),
			("team1.leader@dev.local", "staff.c@dev.local"),
			("team2.leader@dev.local", "staff.c@dev.local"),
			("team2.leader@dev.local", "staff.b@dev.local"),
		):
			frappe.session.user = denied_actor
			with self.assertRaises(Forbidden):
				mkt_rpc.transfer_care_cycle(
					work_item=wi_id,
					to_user=target_u,
					reason="Thử chuyển ngoài quyền hoặc ngoài nhánh",
				)
			with self.assertRaises(Forbidden):
				ownership_api.reassign(
					work_item=wi_id,
					expected_owner="staff.a@dev.local",
					target_user=target_u,
					reason="Thử reassign ngoài quyền hoặc ngoài nhánh",
					request_id=f"deny-{denied_actor}-{target_u}",
				)

		# Revoke is STRICTLY Admin-only: Team1 Leader, Team2 Leader, Unscoped Manager, Staff, BOD ALL get Forbidden!
		for non_admin in (
			"team1.leader@dev.local",
			"team2.leader@dev.local",
			"unscoped.mgr@dev.local",
			"staff.a@dev.local",
			"bod@crm.vn",
		):
			frappe.session.user = non_admin
			with self.assertRaises(Forbidden):
				ownership_api.revoke(
					work_item=wi_id,
					expected_owner="staff.a@dev.local",
					reason="Không phải Admin thử revoke",
					request_id=f"deny-revoke-{non_admin}",
				)
			with self.assertRaises(Forbidden):
				ownership.revoke(
					wi_id,
					expected_owner="staff.a@dev.local",
					actor=non_admin,
					reason="Không phải Admin gọi service revoke",
					request_id=f"deny-svc-revoke-{non_admin}",
				)
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_id, "assigned_to"), "staff.a@dev.local")

		# 2. Scoped `Sales Manager` (`team1.leader@dev.local`) transfers intra-team `staff.a -> staff.b` via `transfer_care_cycle`
		frappe.session.user = "team1.leader@dev.local"
		xfer1 = mkt_rpc.transfer_care_cycle(
			work_item=wi_id,
			to_user="staff.b@dev.local",
			reason="Điều phối trong Nhóm 1 sang Nhân viên B",
		)
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_id, "assigned_to"), "staff.b@dev.local")
		self.assertEqual(self.h.get_value("CRM Lead", lead_id, "lead_owner"), "staff.b@dev.local")
		# Open callback + In Progress + orphan Lead Open CRM Task ALL moved; historical Done task untouched
		open_task_ids = {att["callback_task"], prog_task.name, orphan_open_task.name}
		self.assertTrue(open_task_ids.issubset(set(xfer1["transferred_open_tasks"])))
		for tid in open_task_ids:
			self.assertEqual(self.h.get_value("CRM Task", tid, "assigned_to"), "staff.b@dev.local")
			self.assertEqual(self.h.get_value("CRM Task", tid, "cskh_work_item"), wi_id)
		self.assertEqual(self.h.get_value("CRM Task", done_task.name, "assigned_to"), "staff.a@dev.local")

		# Pending/scheduled interviews & pending joining moved to `staff.b`; concluded `iv_passed` stays `staff.a`!
		self.assertEqual(
			set(xfer1["transferred_pending_interviews"]),
			{iv_pending["appointment_id"], iv_sched.name},
		)
		self.assertEqual(xfer1["transferred_pending_joinings"], [ja_pending["joining_appointment_id"]])
		self.assertEqual(
			self.h.get_value("CSKH Interview Appointment", iv_pending["appointment_id"], "owner_user"),
			"staff.b@dev.local",
		)
		self.assertEqual(
			self.h.get_value("CSKH Interview Appointment", iv_sched.name, "owner_user"),
			"staff.b@dev.local",
		)
		self.assertEqual(
			self.h.get_value("CSKH Interview Appointment", iv_passed["appointment_id"], "owner_user"),
			"staff.a@dev.local",
		)
		self.assertEqual(
			self.h.get_value("CSKH Interview Appointment", iv_passed["appointment_id"], "result_owner"),
			"staff.a@dev.local",
		)
		self.assertEqual(
			self.h.get_value("CSKH Joining Appointment", ja_pending["joining_appointment_id"], "owner_user"),
			"staff.b@dev.local",
		)

		# Immutable fields check
		self.assertEqual(self.h.get_value("CRM Lead", lead_id, "cskh_worker_code"), orig_worker_code)
		self.assertEqual(self.h.get_value("CRM Lead", lead_id, "cskh_initial_source_group"), orig_init_source)
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_id, "lead"), lead_id)
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_id, "cycle_source_group"), orig_cycle_source)
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_id, "assigned_at"), orig_assigned_at)
		self.assertEqual(
			self.h.get_value("CSKH Contact Attempt", att["attempt_id"], "performed_by"),
			"staff.a@dev.local",
		)

		# Audit `owner_changed` recorded
		aud1 = self.h.get_value(
			"CSKH Audit Event",
			{"work_item": wi_id, "event_type": "owner_changed", "name": xfer1["audit_event"]},
			["actor", "before_json", "after_json"],
			as_dict=True,
		)
		self.assertIsNotNone(aud1)
		self.assertEqual(aud1["actor"], "team1.leader@dev.local")
		self.assertEqual(json.loads(aud1["before_json"])["assigned_to"], "staff.a@dev.local")
		after1 = json.loads(aud1["after_json"])
		self.assertEqual(after1["assigned_to"], "staff.b@dev.local")
		self.assertEqual(set(after1["transferred_pending_joinings"]), {ja_pending["joining_appointment_id"]})

		# 3. Scoped `Sales Manager` transfers back `staff.b -> staff.a` via `ownership_api.reassign`
		self.h.now = datetime(2026, 12, 1, 11, 0, 0)
		reasg = ownership_api.reassign(
			work_item=wi_id,
			expected_owner="staff.b@dev.local",
			target_user="staff.a@dev.local",
			reason="Chuyển trả lại Nhân viên A qua ownership.reassign",
			request_id="nt22-mgr-reasg-1",
		)
		self.assertEqual(reasg["status"], "reassigned")
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_id, "assigned_to"), "staff.a@dev.local")
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_id, "assigned_at"), orig_assigned_at)
		self.assertEqual(self.h.get_value("CRM Lead", lead_id, "lead_owner"), "staff.a@dev.local")
		for tid in open_task_ids:
			self.assertEqual(self.h.get_value("CRM Task", tid, "assigned_to"), "staff.a@dev.local")
		self.assertEqual(
			self.h.get_value("CSKH Interview Appointment", iv_pending["appointment_id"], "owner_user"),
			"staff.a@dev.local",
		)
		self.assertEqual(
			self.h.get_value("CSKH Joining Appointment", ja_pending["joining_appointment_id"], "owner_user"),
			"staff.a@dev.local",
		)
		self.assertIsNotNone(reasg["audit_event"])
		aud2 = self.h.get_value(
			"CSKH Audit Event",
			{"name": reasg["audit_event"], "event_type": "owner_changed"},
			["actor", "before_json", "after_json"],
			as_dict=True,
		)
		self.assertIsNotNone(aud2)
		self.assertEqual(json.loads(aud2["before_json"])["assigned_to"], "staff.b@dev.local")
		self.assertEqual(json.loads(aud2["after_json"])["assigned_to"], "staff.a@dev.local")

		# 4. System-wide Admin cross-team transfer (`staff.a` Team 1 -> `staff.c` Team 2) + placement/milestone immutability
		frappe.session.user = "staff.a@dev.local"
		self.h.now = datetime(2026, 12, 5, 10, 0, 0)
		plc = mkt_rpc.confirm_actual_placement(
			work_item=wi_id,
			actual_start_date="2026-12-05",
			receiving_company="Canon Quế Võ",
			joining_appointment=ja_pending["joining_appointment_id"],
		)
		self.h.now = datetime(2026, 12, 13, 10, 0, 0)
		ms_conf = mkt_rpc.record_workday_confirmation(
			placement=plc["placement_id"],
			check_date="2026-12-13",
			confirmed_days=8,
			source_type="factory_attendance_list",
			basis_note="Bảng chấm công 8 ngày",
		)
		frappe.session.user = "crm.admin@dev.local"
		cross_xfer = mkt_rpc.transfer_care_cycle(
			work_item=wi_id,
			to_user="staff.c@dev.local",
			reason="Admin chuyển chéo đội sang Nhóm 2",
		)
		self.assertEqual(cross_xfer["to_user"], "staff.c@dev.local")
		self.assertEqual(
			self.h.get_value("CSKH Placement", plc["placement_id"], "owner_at_placement"), "staff.a@dev.local"
		)
		self.assertEqual(
			self.h.get_value("CSKH Milestone Event", ms_conf["milestone_event"], "credited_owner"),
			"staff.a@dev.local",
		)
		self.assertEqual(
			self.h.get_value("CSKH Joining Appointment", ja_pending["joining_appointment_id"], "owner_user"),
			"staff.a@dev.local",
		)

		# 5. Admin `revoke` succeeds system-wide!
		rev = ownership_api.revoke(
			work_item=wi_id,
			expected_owner="staff.c@dev.local",
			reason="Admin thu hồi phân công về hàng đợi",
			request_id="nt22-admin-revoke-1",
		)
		self.assertEqual(rev["status"], "queued")
		self.assertIsNone(self.h.get_value("CSKH Work Item", wi_id, "assigned_to"))
		self.assertIsNone(self.h.get_value("CRM Lead", lead_id, "lead_owner"))

		# 6. Multi-node `Sales Manager` in `CRM Sales Hierarchy` covers BOTH assigned hierarchy subtrees (Team 1 + Team 2)
		self.h.roles_by_user["multi.mgr@dev.local"] = {"Sales Manager", "Sales User"}
		self.h.make_doc(
			{"doctype": "User", "name": "multi.mgr@dev.local", "full_name": "Multi Team Mgr", "enabled": 1}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CRM Sales Hierarchy",
				"name": "Multi-Node-T1",
				"user": "multi.mgr@dev.local",
				"lft": 20,
				"rgt": 25,
				"enabled": 1,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CRM Sales Hierarchy",
				"name": "Multi-Node-T2",
				"user": "multi.mgr@dev.local",
				"lft": 26,
				"rgt": 29,
				"enabled": 1,
			}
		).insert()
		frappe.session.user = "crm.admin@dev.local"
		re_asg = ownership_api.assign(
			work_item=wi_id,
			target_user="staff.a@dev.local",
			reason="Giao lại Team 1",
			request_id="nt22-admin-reassg-multi",
		)
		self.assertEqual(re_asg["status"], "assigned")
		frappe.session.user = "multi.mgr@dev.local"
		multi_res = ownership_api.reassign(
			work_item=wi_id,
			expected_owner="staff.a@dev.local",
			target_user="staff.c@dev.local",
			reason="Quản lý đa nhánh chuyển từ Team 1 sang Team 2",
			request_id="nt22-multi-mgr-1",
		)
		self.assertEqual(multi_res["status"], "reassigned")
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_id, "assigned_to"), "staff.c@dev.local")

	def test_f_nt22_prep_03_revoke_cleans_all_tasks_todos_pending_appointments_audits_and_clean_reassign_to_new_staff(
		self,
	) -> None:
		"""F-NT22-PREP-03: `revoke` cancels ALL open tasks (follow-up + normal + orphan lead tasks) & Open ToDos, cancels pending/scheduled appointments clearing `owner_user`, logs `owner_revoked` audit, and leaves 0 stale state on old owner after assigning to a new employee."""
		self._seed_dev_demo_accounts()
		self.h.now = datetime(2026, 11, 20, 9, 0, 0)

		intake = worker_intake.add_self_sourced_worker(
			phone="0918888303",
			full_name="Lê Văn Thu Hồi Sạch",
			target_factory="Canon Quế Võ",
			actor="staff.a@dev.local",
		)
		wi_id = intake["work_item"]
		lead_id = intake["lead"]

		# 1. Create open follow-up CRM Task + normal CRM Task on Work Item + orphan normal CRM Task on Lead + Open ToDos + DocShares
		frappe.session.user = "staff.a@dev.local"
		self.h.now = datetime(2026, 11, 20, 10, 0, 0)
		att = mkt_rpc.record_contact_log(
			work_item=wi_id,
			channel="phone_call",
			outcome_code="interested_callback",
			next_followup_at="2026-12-03 09:00:00",
			note="Hẹn gọi lại kiểm tra giấy tờ",
		)
		fu_task_id = att["callback_task"]

		normal_wi_task = self.h.make_doc(
			{
				"doctype": "CRM Task",
				"title": "Task thường chuẩn bị hồ sơ (cskh_is_followup=0)",
				"status": "In Progress",
				"due_date": "2026-12-03 14:00:00",
				"assigned_to": "staff.a@dev.local",
				"reference_doctype": "CRM Lead",
				"reference_docname": lead_id,
				"cskh_work_item": wi_id,
				"cskh_is_followup": 0,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "ToDo",
				"reference_type": "CRM Task",
				"reference_name": normal_wi_task.name,
				"allocated_to": "staff.a@dev.local",
				"status": "Open",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "DocShare",
				"share_doctype": "CRM Task",
				"share_name": normal_wi_task.name,
				"user": "staff.a@dev.local",
				"read": 1,
				"write": 1,
			}
		).insert()

		orphan_lead_task = self.h.make_doc(
			{
				"doctype": "CRM Task",
				"title": "Task thường gắn trực tiếp Lead",
				"status": "Open",
				"due_date": "2026-12-04 10:00:00",
				"assigned_to": "staff.a@dev.local",
				"reference_doctype": "CRM Lead",
				"reference_docname": lead_id,
				"cskh_work_item": "",
				"cskh_is_followup": 0,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "ToDo",
				"reference_type": "CRM Task",
				"reference_name": orphan_lead_task.name,
				"allocated_to": "staff.a@dev.local",
				"status": "Open",
			}
		).insert()
		wi_todo = self.h.make_doc(
			{
				"doctype": "ToDo",
				"reference_type": "CSKH Work Item",
				"reference_name": wi_id,
				"allocated_to": "staff.a@dev.local",
				"status": "Open",
			}
		).insert()

		# 2. Appointments: 1 concluded (`passed`), 1 `pending` + 1 `scheduled` interview, 1 `pending` + 1 `scheduled` joining
		iv_passed = mkt_rpc.schedule_interview(
			work_item=wi_id,
			scheduled_at="2026-11-21 08:30:00",
			receiving_company="Canon Quế Võ",
		)
		self.h.now = datetime(2026, 11, 21, 11, 0, 0)
		mkt_rpc.record_interview_outcome(
			appointment_id=iv_passed["appointment_id"],
			status="passed",
			attended_at="2026-11-21 10:00:00",
		)
		iv_pending = mkt_rpc.schedule_interview(
			work_item=wi_id,
			scheduled_at="2026-12-05 08:30:00",
			receiving_company="Foxconn Bắc Giang",
		)
		rem_task_id = self.h.get_value(
			"CRM Task", {"cskh_dedup_key": f"iv-rem:{iv_pending['appointment_id']}"}, "name"
		)
		iv_scheduled = self.h.make_doc(
			{
				"doctype": "CSKH Interview Appointment",
				"work_item": wi_id,
				"lead": lead_id,
				"campaign": intake["campaign"],
				"receiving_company": "Luxshare Vân Trung",
				"scheduled_at": "2026-12-06 08:30:00",
				"status": "scheduled",
				"owner_user": "staff.a@dev.local",
			}
		).insert()
		ja_pending = mkt_rpc.schedule_joining_appointment(
			work_item=wi_id,
			expected_start_date="2026-12-07",
			receiving_company="Canon Quế Võ",
			interview_appointment=iv_passed["appointment_id"],
		)
		ja_scheduled = self.h.make_doc(
			{
				"doctype": "CSKH Joining Appointment",
				"work_item": wi_id,
				"lead": lead_id,
				"campaign": intake["campaign"],
				"receiving_company": "Goertek Quế Võ",
				"expected_start_date": "2026-12-08",
				"status": "scheduled",
				"owner_user": "staff.a@dev.local",
			}
		).insert()

		# 3. Admin revokes `wi_id` back to pool (`return_to_pool=True`)
		self.h.now = datetime(2026, 12, 1, 14, 0, 0)
		frappe.session.user = "crm.admin@dev.local"
		rev = ownership_api.revoke(
			work_item=wi_id,
			expected_owner="staff.a@dev.local",
			reason="Thu hồi toàn bộ về kho chờ để giao nhân viên mới",
			request_id="f-nt22-prep-03-revoke",
			return_to_pool=True,
		)
		self.assertEqual(rev["status"], "queued")
		self.assertIsNone(self.h.get_value("CSKH Work Item", wi_id, "assigned_to"))
		self.assertIsNone(self.h.get_value("CSKH Work Item", wi_id, "open_callback_task"))

		# Verify ALL open tasks (follow-up, interview reminder, normal WI task, orphan Lead task) are Canceled & unowned
		all_expected_tasks = {fu_task_id, normal_wi_task.name, orphan_lead_task.name}
		if rem_task_id:
			all_expected_tasks.add(rem_task_id)
		self.assertTrue(all_expected_tasks.issubset(set(rev["canceled_open_tasks"])))
		for tid in all_expected_tasks:
			self.assertEqual(self.h.get_value("CRM Task", tid, "status"), "Canceled")
			self.assertIsNone(self.h.get_value("CRM Task", tid, "assigned_to"))

		# Verify ALL Open ToDos (Lead, Task, Work Item) are Cancelled and 0 DocShares remain
		open_todos_left = self.h.sql(
			"SELECT `name`, `reference_type`, `allocated_to` FROM `tabToDo` WHERE `status` = 'Open'",
			as_dict=True,
		)
		self.assertEqual(open_todos_left, [])
		self.assertEqual(self.h.get_value("ToDo", wi_todo.name, "status"), "Cancelled")
		shares_left = self.h.sql("SELECT `name`, `user` FROM `tabDocShare`", as_dict=True)
		self.assertEqual(shares_left, [])

		# Verify pending/scheduled Interview & Joining appointments are canceled with `owner_user = None`
		for iv_id in (iv_pending["appointment_id"], iv_scheduled.name):
			self.assertEqual(self.h.get_value("CSKH Interview Appointment", iv_id, "status"), "canceled")
			self.assertIsNone(self.h.get_value("CSKH Interview Appointment", iv_id, "owner_user"))
		for ja_id in (ja_pending["joining_appointment_id"], ja_scheduled.name):
			self.assertEqual(self.h.get_value("CSKH Joining Appointment", ja_id, "status"), "canceled")
			self.assertIsNone(self.h.get_value("CSKH Joining Appointment", ja_id, "owner_user"))
		# Historical `passed` interview remains untouched
		self.assertEqual(
			self.h.get_value("CSKH Interview Appointment", iv_passed["appointment_id"], "status"),
			"passed",
		)
		self.assertEqual(
			self.h.get_value("CSKH Interview Appointment", iv_passed["appointment_id"], "result_owner"),
			"staff.a@dev.local",
		)

		# Verify `CSKH Audit Event` (`owner_revoked`) recorded
		self.assertIsNotNone(rev["audit_event"])
		aud = self.h.get_value(
			"CSKH Audit Event",
			{"name": rev["audit_event"], "event_type": "owner_revoked"},
			["actor", "before_json", "after_json"],
			as_dict=True,
		)
		self.assertIsNotNone(aud)
		self.assertEqual(aud["actor"], "crm.admin@dev.local")
		self.assertEqual(json.loads(aud["before_json"])["assigned_to"], "staff.a@dev.local")
		aud_after = json.loads(aud["after_json"])
		self.assertIsNone(aud_after["assigned_to"])
		self.assertEqual(
			set(aud_after["canceled_pending_interviews"]), {iv_pending["appointment_id"], iv_scheduled.name}
		)
		self.assertEqual(
			set(aud_after["canceled_pending_joinings"]),
			{ja_pending["joining_appointment_id"], ja_scheduled.name},
		)

		# 4. Re-assign from pool (`ownership_api.assign`) to another employee (`staff.c@dev.local`) -> verify ZERO tasks/appointments hang on `staff.a@dev.local`!
		self.h.now = datetime(2026, 12, 1, 15, 0, 0)
		asg_new = ownership_api.assign(
			work_item=wi_id,
			target_user="staff.c@dev.local",
			reason="Giao mới từ kho chờ cho nhân viên C",
			request_id="f-nt22-prep-03-assign-c",
		)
		self.assertEqual(asg_new["status"], "assigned")
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_id, "assigned_to"), "staff.c@dev.local")
		self.assertEqual(self.h.get_value("CRM Lead", lead_id, "lead_owner"), "staff.c@dev.local")

		stale_tasks_on_old = self.h.sql(
			"SELECT `name` FROM `tabCRM Task` WHERE `assigned_to` = 'staff.a@dev.local' AND `status` IN ('Backlog', 'Todo', 'In Progress', 'Open')",
			as_dict=True,
		)
		self.assertEqual(stale_tasks_on_old, [])
		stale_todos_on_old = self.h.sql(
			"SELECT `name` FROM `tabToDo` WHERE `allocated_to` = 'staff.a@dev.local' AND `status` = 'Open'",
			as_dict=True,
		)
		self.assertEqual(stale_todos_on_old, [])
		stale_iv_on_old = self.h.sql(
			"SELECT `name` FROM `tabCSKH Interview Appointment` WHERE `work_item` = %s AND `status` IN ('pending', 'scheduled')",
			(wi_id,),
			as_dict=True,
		)
		self.assertEqual(stale_iv_on_old, [])
		stale_ja_on_old = self.h.sql(
			"SELECT `name` FROM `tabCSKH Joining Appointment` WHERE `work_item` = %s AND `status` IN ('pending', 'scheduled')",
			(wi_id,),
			as_dict=True,
		)
		self.assertEqual(stale_ja_on_old, [])

	def test_f_nt22_prep_04_transfer_care_cycle_direct_api_assign_admin_only_team_scope_dnc_closed_and_capacity(
		self,
	) -> None:
		"""F-NT22-PREP-04: Direct API tests proving `assign` is Admin-only, `Sales Manager` requires BOTH `CRM Sales Hierarchy` AND `team_scope`, and DNC / Closed campaign / capacity_limit / out-of-scope are rejected."""
		self._seed_dev_demo_accounts()
		self.h.now = datetime(2026, 12, 1, 10, 0, 0)

		# Create a broader parent region hierarchy (`Region-North`: lft=30..39) containing two subteams:
		# - `Subteam-N1` (lft=31..34): `n1.staff1@dev.local`, `n1.staff2@dev.local`
		# - `Subteam-N2` (lft=35..38): `n2.staff1@dev.local`
		for uid, fname, roles in (
			("region.mgr@dev.local", "Region North Mgr", {"Sales Manager", "Sales User"}),
			("n1.staff1@dev.local", "Subteam N1 Staff 1", {"Sales User"}),
			("n1.staff2@dev.local", "Subteam N1 Staff 2", {"Sales User"}),
			("n2.staff1@dev.local", "Subteam N2 Staff 1", {"Sales User"}),
		):
			self.h.roles_by_user[uid] = roles
			self.h.make_doc({"doctype": "User", "name": uid, "full_name": fname, "enabled": 1}).insert()

		for h_name, h_user, lft, rgt, is_grp, parent in (
			("Region-North", "region.mgr@dev.local", 30, 39, 1, None),
			("Subteam-N1", None, 31, 34, 1, "Region-North"),
			("Node-N1-S1", "n1.staff1@dev.local", 32, 32, 0, "Subteam-N1"),
			("Node-N1-S2", "n1.staff2@dev.local", 33, 33, 0, "Subteam-N1"),
			("Subteam-N2", None, 35, 38, 1, "Region-North"),
			("Node-N2-S1", "n2.staff1@dev.local", 36, 36, 0, "Subteam-N2"),
		):
			self.h.make_doc(
				{
					"doctype": "CRM Sales Hierarchy",
					"name": h_name,
					"user": h_user,
					"lft": lft,
					"rgt": rgt,
					"is_group": is_grp,
					"parent_crm_sales_hierarchy": parent,
					"enabled": 1,
				}
			).insert()

		frappe.session.user = "crm.admin@dev.local"
		camp_n1 = campaigns_api.save(
			code="CAMP-SUBTEAM-N1",
			title="Chiến dịch Tổ Bắc 1",
			status="Active",
			team_scope="Subteam-N1",
			target_workdays=8,
			allow_self_sourced=1,
		)["campaign"]

		# 1. `queued` Work Item (`assign` action): `Sales Manager` MUST be rejected (`Forbidden`); `Admin` is allowed!
		lead_q = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"first_name": "NLĐ Hàng Đợi",
				"lead_name": "NLĐ Hàng Đợi",
				"mobile_no": "+84918888401",
			}
		).insert()
		wi_q = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"campaign": camp_n1,
				"lead": lead_q.name,
				"status": "queued",
				"assigned_to": None,
				"target_workdays": 8,
			}
		).insert()

		frappe.session.user = "region.mgr@dev.local"
		with self.assertRaises(Forbidden):
			mkt_rpc.transfer_care_cycle(
				work_item=wi_q.name,
				to_user="n1.staff1@dev.local",
				reason="Trưởng vùng thử assign từ queued (phải bị từ chối)",
			)

		frappe.session.user = "crm.admin@dev.local"
		adm_asg = mkt_rpc.transfer_care_cycle(
			work_item=wi_q.name,
			to_user="n1.staff1@dev.local",
			reason="Admin phân công từ hàng đợi cho nhân viên N1-1",
		)
		self.assertEqual(adm_asg["to_user"], "n1.staff1@dev.local")
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_q.name, "status"), "assigned")
		self.assertEqual(self.h.get_value("CSKH Active Claim", {"lead": lead_q.name}, "work_item"), wi_q.name)

		# 2. `Sales Manager` transfer within `CRM Sales Hierarchy` AND within `team_scope` (`Subteam-N1`) -> ALLOWED;
		#    transfer to `n2.staff1@dev.local` (inside `Region-North` hierarchy, OUTSIDE `Subteam-N1` `team_scope`) -> Forbidden;
		#    transfer by `team2.leader@dev.local` (outside hierarchy) -> Forbidden!
		frappe.session.user = "region.mgr@dev.local"
		mgr_ok = mkt_rpc.transfer_care_cycle(
			work_item=wi_q.name,
			to_user="n1.staff2@dev.local",
			reason="Trưởng vùng điều phối trong cùng Subteam-N1",
		)
		self.assertEqual(mgr_ok["to_user"], "n1.staff2@dev.local")

		with self.assertRaises(Forbidden):
			mkt_rpc.transfer_care_cycle(
				work_item=wi_q.name,
				to_user="n2.staff1@dev.local",
				reason="Trong cây Region-North nhưng ngoài team_scope Subteam-N1",
			)
		with self.assertRaises(Forbidden):
			ownership_api.reassign(
				work_item=wi_q.name,
				expected_owner="n1.staff2@dev.local",
				target_user="n2.staff1@dev.local",
				reason="Trong cây Region-North nhưng ngoài team_scope Subteam-N1",
				request_id="deny-out-of-team-scope",
			)

		frappe.session.user = "team2.leader@dev.local"
		with self.assertRaises(Forbidden):
			mkt_rpc.transfer_care_cycle(
				work_item=wi_q.name,
				to_user="staff.c@dev.local",
				reason="Trưởng nhóm khác thử chuyển hồ sơ ngoài nhánh",
			)

		# 3. DNC Lead -> rejected (`DoNotContact`) for BOTH `Sales Manager` and `Admin`!
		self.h.set_value("CRM Lead", lead_q.name, "cskh_do_not_contact", 1, update_modified=False)
		for actor_u in ("region.mgr@dev.local", "crm.admin@dev.local"):
			frappe.session.user = actor_u
			with self.assertRaises(DoNotContact):
				mkt_rpc.transfer_care_cycle(
					work_item=wi_q.name,
					to_user="n1.staff1@dev.local",
					reason="Thử chuyển hồ sơ đang gắn cờ DNC",
				)
			with self.assertRaises(DoNotContact):
				ownership_api.reassign(
					work_item=wi_q.name,
					expected_owner="n1.staff2@dev.local",
					target_user="n1.staff1@dev.local",
					reason="Thử reassign hồ sơ DNC",
					request_id=f"deny-dnc-{actor_u}",
				)
		self.h.set_value("CRM Lead", lead_q.name, "cskh_do_not_contact", 0, update_modified=False)

		# 4. Campaign `Closed` -> rejected (`Conflict`) for BOTH `Sales Manager` and `Admin`!
		self.h.set_value("CSKH Campaign", camp_n1, "status", "Closed", update_modified=False)
		for actor_u in ("region.mgr@dev.local", "crm.admin@dev.local"):
			frappe.session.user = actor_u
			with self.assertRaises(Conflict):
				mkt_rpc.transfer_care_cycle(
					work_item=wi_q.name,
					to_user="n1.staff1@dev.local",
					reason="Thử chuyển khi chiến dịch đã Closed",
				)
			with self.assertRaises(Conflict):
				ownership_api.reassign(
					work_item=wi_q.name,
					expected_owner="n1.staff2@dev.local",
					target_user="n1.staff1@dev.local",
					reason="Thử reassign khi chiến dịch đã Closed",
					request_id=f"deny-closed-{actor_u}",
				)
		self.h.set_value("CSKH Campaign", camp_n1, "status", "Active", update_modified=False)

		# 5. Exceeding `capacity_limit` -> rejected (`Conflict(code="CAPACITY_EXCEEDED")`)!
		self.h.make_doc(
			{
				"doctype": "CSKH Assignment Rule",
				"campaign": camp_n1,
				"user": "n1.staff2@dev.local",
				"team": "Subteam-N1",
				"weight": 1,
				"capacity_limit": 1,  # Already holding `wi_q` -> 1/1 full!
				"enabled": 1,
				"version": 1,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Assignment Rule",
				"campaign": camp_n1,
				"user": "n1.staff1@dev.local",
				"team": "Subteam-N1",
				"weight": 1,
				"capacity_limit": 2,
				"enabled": 1,
				"version": 1,
			}
		).insert()
		w2 = worker_intake.add_self_sourced_worker(
			phone="0918888402",
			full_name="NLĐ Kiểm Thử Vượt Capacity",
			campaign=camp_n1,
			actor="n1.staff1@dev.local",
		)
		frappe.session.user = "region.mgr@dev.local"
		with self.assertRaises(Conflict) as cap_ctx:
			mkt_rpc.transfer_care_cycle(
				work_item=w2["work_item"],
				to_user="n1.staff2@dev.local",
				reason="Thử chuyển cho nhân viên đã đầy capacity (1/1)",
			)
		self.assertEqual(cap_ctx.exception.code, "CAPACITY_EXCEEDED")

		# Raising `capacity_limit` to 2 immediately allows the transfer
		rule_s2 = self.h.get_value(
			"CSKH Assignment Rule", {"campaign": camp_n1, "user": "n1.staff2@dev.local"}, "name"
		)
		self.h.set_value("CSKH Assignment Rule", rule_s2, "capacity_limit", 2, update_modified=False)
		cap_ok = mkt_rpc.transfer_care_cycle(
			work_item=w2["work_item"],
			to_user="n1.staff2@dev.local",
			reason="Chuyển hợp lệ sau khi mở rộng capacity lên 2",
		)
		self.assertEqual(cap_ok["to_user"], "n1.staff2@dev.local")

	def test_f_nt22_prep_05_normal_task_never_pollutes_open_callback_task_and_followup_filter_parity(
		self,
	) -> None:
		"""F-NT22-PREP-05: Normal tasks (`cskh_is_followup=0`) NEVER populate `open_callback_task`, preserving `list_work_items(followup_filter='none'|'has_open')` before and after `reassign` / `transfer_care_cycle`."""
		from crm_cskh.api import workflow as workflow_api

		self._seed_dev_demo_accounts()
		self.h.now = datetime(2026, 12, 1, 9, 0, 0)

		# Work Item A: ONLY normal tasks (`cskh_is_followup=0`), NO follow-up callback task
		wi_a_res = worker_intake.add_self_sourced_worker(
			phone="0918888501",
			full_name="NLĐ Chỉ Có Task Thường",
			actor="staff.a@dev.local",
		)
		wi_normal = wi_a_res["work_item"]
		lead_normal = wi_a_res["lead"]
		norm_task_1 = self.h.make_doc(
			{
				"doctype": "CRM Task",
				"title": "Việc nội bộ kiểm tra hồ sơ gốc",
				"status": "Todo",
				"due_date": "2026-12-03 10:00:00",
				"assigned_to": "staff.a@dev.local",
				"reference_doctype": "CRM Lead",
				"reference_docname": lead_normal,
				"cskh_work_item": wi_normal,
				"cskh_is_followup": 0,
			}
		).insert()
		norm_task_2 = self.h.make_doc(
			{
				"doctype": "CRM Task",
				"title": "Việc thường gắn trực tiếp Lead",
				"status": "Open",
				"due_date": "2026-12-04 15:00:00",
				"assigned_to": "staff.a@dev.local",
				"reference_doctype": "CRM Lead",
				"reference_docname": lead_normal,
				"cskh_work_item": "",
				"cskh_is_followup": 0,
			}
		).insert()

		# Work Item B: Has an open follow-up task (`cskh_is_followup=1`, `status='on_hold'`) PLUS a newer normal task (`cskh_is_followup=0`)
		wi_b_res = worker_intake.add_self_sourced_worker(
			phone="0918888502",
			full_name="NLĐ Có Lịch Gọi Lại",
			actor="staff.a@dev.local",
		)
		wi_fu = wi_b_res["work_item"]
		lead_fu = wi_b_res["lead"]
		frappe.session.user = "staff.a@dev.local"
		att_b = mkt_rpc.record_contact_log(
			work_item=wi_fu,
			channel="phone_call",
			outcome_code="interested_callback",
			next_followup_at="2026-12-03 09:30:00",
			note="Hẹn gọi lại chốt ca ngày",
		)
		fu_task_id = att_b["callback_task"]
		self.h.now = datetime(2026, 12, 1, 9, 30, 0)
		norm_on_b = self.h.make_doc(
			{
				"doctype": "CRM Task",
				"title": "Ghi chú việc thường mới hơn follow-up",
				"status": "Todo",
				"due_date": "2026-12-02 08:00:00",
				"assigned_to": "staff.a@dev.local",
				"reference_doctype": "CRM Lead",
				"reference_docname": lead_fu,
				"cskh_work_item": wi_fu,
				"cskh_is_followup": 0,
			}
		).insert()

		def _assert_filter_membership(stage_label: str) -> None:
			frappe.session.user = "team1.leader@dev.local"
			none_items = {
				r["work_item"]
				for r in workflow_api.list_work_items(followup_filter="none", page=1, page_size=50)["items"]
			}
			open_items = {
				r["work_item"]
				for r in workflow_api.list_work_items(followup_filter="has_open", page=1, page_size=50)[
					"items"
				]
			}
			self.assertIn(wi_normal, none_items, stage_label)
			self.assertNotIn(wi_normal, open_items, stage_label)
			self.assertIn(wi_fu, open_items, stage_label)
			self.assertNotIn(wi_fu, none_items, stage_label)

		# 1. Verify BEFORE reassign
		self.assertIsNone(self.h.get_value("CSKH Work Item", wi_normal, "open_callback_task"))
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_fu, "open_callback_task"), fu_task_id)
		_assert_filter_membership("before_reassign")

		# 2. Reassign via `ownership_api.reassign` (`staff.a -> staff.b`)
		frappe.session.user = "team1.leader@dev.local"
		r_norm = ownership_api.reassign(
			work_item=wi_normal,
			expected_owner="staff.a@dev.local",
			target_user="staff.b@dev.local",
			reason="Chuyển hồ sơ chỉ có task thường sang nhân viên B",
			request_id="prep05-reasg-norm",
		)
		self.assertIsNone(r_norm["transferred_callback_task"])
		self.assertEqual(set(r_norm["transferred_open_tasks"]), {norm_task_1.name, norm_task_2.name})
		self.assertIsNone(self.h.get_value("CSKH Work Item", wi_normal, "open_callback_task"))
		self.assertEqual(self.h.get_value("CRM Task", norm_task_1.name, "assigned_to"), "staff.b@dev.local")
		self.assertEqual(self.h.get_value("CRM Task", norm_task_2.name, "assigned_to"), "staff.b@dev.local")

		r_fu = ownership_api.reassign(
			work_item=wi_fu,
			expected_owner="staff.a@dev.local",
			target_user="staff.b@dev.local",
			reason="Chuyển hồ sơ có cả follow-up và task thường sang nhân viên B",
			request_id="prep05-reasg-fu",
		)
		self.assertEqual(r_fu["transferred_callback_task"], fu_task_id)
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_fu, "open_callback_task"), fu_task_id)
		self.assertEqual(self.h.get_value("CRM Task", norm_on_b.name, "assigned_to"), "staff.b@dev.local")
		_assert_filter_membership("after_ownership_reassign")

		# 3. Transfer back via `mkt_rpc.transfer_care_cycle` (`staff.b -> staff.a`)
		mkt_rpc.transfer_care_cycle(
			work_item=wi_normal,
			to_user="staff.a@dev.local",
			reason="Chuyển ngược qua transfer_care_cycle",
		)
		mkt_rpc.transfer_care_cycle(
			work_item=wi_fu,
			to_user="staff.a@dev.local",
			reason="Chuyển ngược qua transfer_care_cycle",
		)
		self.assertIsNone(self.h.get_value("CSKH Work Item", wi_normal, "open_callback_task"))
		self.assertEqual(self.h.get_value("CSKH Work Item", wi_fu, "open_callback_task"), fu_task_id)
		_assert_filter_membership("after_transfer_care_cycle")

	def test_f_pilot_s1_01_sales_user_add_worker_validates_active_care_select(self) -> None:
		from crm_cskh.api import worker_intake as intake_api

		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "CRM Lead",
					"first_name": "Probe Invalid",
					"lead_name": "Probe Invalid",
					"mobile_no": "+84919000111",
					"cskh_lifecycle_state": "in_care",
				}
			).insert(ignore_permissions=True)

		frappe.session.user = "staff.a@crm.vn"
		res = intake_api.add_worker(
			phone="0919888777",
			full_name="Nguyễn Văn Pilot S1",
			campaign="CAMP-KCN-01",
			acquisition_channel="Facebook KCN",
			birth_year=1998,
			gender="Nam",
			id_card_status="Có CCCD gốc",
			request_id="pilot-s1-unit-1",
		)
		self.assertEqual(res["status"], "claimed")
		self.assertTrue(res["created_lead"])
		self.assertEqual(
			self.h.get_value("CRM Lead", res["lead"], "cskh_lifecycle_state"),
			"active_care",
		)
		self.assertEqual(
			self.h.get_value("CSKH Work Item", res["work_item"], "assigned_to"), "staff.a@crm.vn"
		)

	def test_f_p4_wc_dom_02_and_03_dnc_kpi_reconciliation_and_bod_record_id_redaction(self) -> None:
		"""F-P4-WC-DOM-02 & F-P4-WC-DOM-03: Verify DNC exclusion in v6 KPIs vs raw counts, and server-side BOD redaction of Lead ID, stored/fallback worker_code, and operational record IDs across all shared serializers."""
		from crm_cskh.api import marketing_crm as mkt_rpc
		from crm_cskh.services import contact_attempt, followup, marketing_placement, marketing_reporting

		self.h.now = datetime(2026, 11, 20, 10, 0, 0)
		camp = "CAMP-KCN-01"

		# 1. Lead WITH explicit `cskh_worker_code`
		self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "LEAD-DOM03-WCODE",
				"first_name": "Phạm Văn Có Mã",
				"lead_name": "Phạm Văn Có Mã",
				"mobile_no": "0978111001",
				"cskh_worker_code": "WKR-CUSTOM-888",
				"cskh_initial_source_group": "facebook_ads",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-DOM03-WCODE",
				"campaign": camp,
				"lead": "LEAD-DOM03-WCODE",
				"status": "in_progress",
				"assigned_to": "staff.a@crm.vn",
				"assigned_at": "2026-11-05 09:00:00",
				"cycle_number": 1,
				"cycle_source_group": "facebook_ads",
			}
		).insert()

		# 2. Lead WITHOUT `cskh_worker_code` (`None` -> fallback `WKR-LEAD-DOM03-NOWCODE` for non-BOD)
		self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "LEAD-DOM03-NOWCODE",
				"first_name": "Trần Thị Chưa Mã",
				"lead_name": "Trần Thị Chưa Mã",
				"mobile_no": "0978111002",
				"cskh_worker_code": None,
				"cskh_initial_source_group": "tiktok_ads",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-DOM03-NOWCODE",
				"campaign": camp,
				"lead": "LEAD-DOM03-NOWCODE",
				"status": "assigned",
				"assigned_to": "staff.a@crm.vn",
				"assigned_at": "2026-11-06 09:00:00",
				"cycle_number": 1,
				"cycle_source_group": "tiktok_ads",
			}
		).insert()

		# 3. DNC Lead with 1 uncontacted active cycle (`cskh_do_not_contact = 1`) -> excluded from v6 active & uncontacted
		self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "LEAD-DOM02-DNC",
				"first_name": "Lê Văn Từ Chối",
				"lead_name": "Lê Văn Từ Chối",
				"mobile_no": "0978111003",
				"cskh_do_not_contact": 1,
				"cskh_initial_source_group": "facebook_ads",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-DOM02-DNC",
				"campaign": camp,
				"lead": "LEAD-DOM02-DNC",
				"status": "assigned",
				"assigned_to": "staff.a@crm.vn",
				"assigned_at": "2026-11-07 09:00:00",
				"attempt_count": 0,
				"cycle_number": 1,
				"cycle_source_group": "facebook_ads",
			}
		).insert()

		for wi_hist, start_ts in (
			("WI-DOM03-WCODE", "2026-11-05 09:00:00"),
			("WI-DOM03-NOWCODE", "2026-11-06 09:00:00"),
		):
			self.h.make_doc(
				{
					"doctype": "CSKH Assignment History",
					"work_item": wi_hist,
					"action": "assign",
					"to_user": "staff.a@crm.vn",
					"actor": "admin@crm.vn",
					"event_at": start_ts,
					"ownership_start": start_ts,
					"ownership_end": None,
					"event_id": f"ev-{wi_hist}",
				}
			).insert()

		# Record contact attempts on BOTH `WI-DOM03-WCODE` and `WI-DOM03-NOWCODE`, plus overdue task, interview & placement
		att_1 = contact_attempt.record_attempt(
			work_item="WI-DOM03-WCODE",
			channel="phone_call",
			outcome_code="working_elsewhere",
			note="Ghi chú nội bộ có mã hồ sơ",
			idempotency_key="dom03-att-1",
			actor="staff.a@crm.vn",
		)
		att_2 = contact_attempt.record_attempt(
			work_item="WI-DOM03-NOWCODE",
			channel="phone_call",
			outcome_code="no_answer",
			note="Ghi chú nội bộ chưa có mã hồ sơ",
			followup_due_at="2026-11-21 09:00:00",
			followup_title="Gọi lại xác nhận",
			idempotency_key="dom03-att-2",
			actor="staff.a@crm.vn",
		)
		overdue_task_id = str(att_2["callback_task"])
		self.h.set_value(
			"CRM Task", overdue_task_id, "due_date", "2026-11-18 09:00:00", update_modified=False
		)
		self.assertIsNotNone(followup)

		iv_res = marketing_placement.schedule_interview(
			work_item="WI-DOM03-WCODE",
			scheduled_at="2026-11-19 08:30:00",
			receiving_company="Canon Bắc Ninh",
			industrial_zone="KCN Quế Võ",
			actor="staff.a@crm.vn",
		)
		marketing_placement.record_interview_outcome(
			appointment_id=iv_res["appointment_id"],
			status="passed",
			attended_at="2026-11-19 10:00:00",
			reason="Đạt phỏng vấn",
			actor="staff.a@crm.vn",
		)
		plc_res = marketing_placement.confirm_actual_placement(
			work_item="WI-DOM03-WCODE",
			actual_start_date="2026-11-10",
			receiving_company="Canon Bắc Ninh",
			industrial_zone="KCN Quế Võ",
			worked_day_one=True,
			day_one_source_type="worker_self_report",
			day_one_basis_note="Đi làm ngày đầu",
			actor="staff.a@crm.vn",
		)
		self.assertTrue(plc_res["placement_id"])

		# --- F-P4-WC-DOM-02: Independent SQL check (raw active = 3, DNC = 1 -> v6 active_cycles_now = 2, uncontacted = 0) ---
		raw_active_sql = int(
			self.h.conn.execute(
				"SELECT COUNT(*) FROM `tabCSKH Work Item` WHERE status IN ('queued','assigned','in_progress','on_hold')"
			).fetchone()[0]
		)
		v6_active_sql = int(
			self.h.conn.execute(
				"""SELECT COUNT(*) FROM `tabCSKH Work Item` wi
				   LEFT JOIN `tabCRM Lead` l ON l.name = wi.lead
				   WHERE wi.status IN ('queued','assigned','in_progress','on_hold')
				     AND COALESCE(l.cskh_do_not_contact, 0) = 0"""
			).fetchone()[0]
		)
		v6_uncontacted_sql = int(
			self.h.conn.execute(
				"""SELECT COUNT(*) FROM `tabCSKH Work Item` wi
				   LEFT JOIN `tabCRM Lead` l ON l.name = wi.lead
				   WHERE wi.status IN ('queued','assigned','in_progress','on_hold')
				     AND COALESCE(wi.attempt_count, 0) = 0
				     AND COALESCE(l.cskh_do_not_contact, 0) = 0"""
			).fetchone()[0]
		)
		self.assertEqual(raw_active_sql, 3)
		self.assertEqual(v6_active_sql, 2)
		self.assertEqual(v6_uncontacted_sql, 0)

		for actor_u in ("staff.a@crm.vn", "mgr.north@crm.vn", "admin@crm.vn", "bod@crm.vn"):
			frappe.session.user = actor_u
			ov = mkt_rpc.get_cskh_overview(
				date_from="2026-11-01",
				date_to="2026-11-20",
				as_of="2026-11-20 12:00:00",
			)
			self.assertEqual(ov["summary_cards"]["active_cycles_now"]["value"], v6_active_sql)
			self.assertEqual(
				ov["summary_cards"]["uncontacted_active_cycles_now"]["value"], v6_uncontacted_sql
			)

		# --- F-P4-WC-DOM-03: Authorized staff/leader/admin keep full worker_code (stored + fallback) & operational IDs ---
		for auth_u in ("staff.a@crm.vn", "mgr.north@crm.vn", "admin@crm.vn"):
			dd_auth = marketing_reporting.get_marketing_drilldown(
				metric_key="contact_logs_in_period",
				date_from="2026-11-01",
				date_to="2026-11-20",
				as_of="2026-11-20 12:00:00",
				actor=auth_u,
			)
			self.assertTrue(dd_auth["allow_pii"])
			by_wi = {r["work_item"]: r for r in dd_auth["items"]}
			self.assertEqual(by_wi["WI-DOM03-WCODE"]["worker_code"], "WKR-CUSTOM-888")
			self.assertEqual(by_wi["WI-DOM03-WCODE"]["lead"], "LEAD-DOM03-WCODE")
			self.assertEqual(by_wi["WI-DOM03-WCODE"]["attempt_id"], att_1["attempt_id"])
			self.assertEqual(by_wi["WI-DOM03-NOWCODE"]["worker_code"], "WKR-LEAD-DOM03-NOWCODE")
			self.assertEqual(by_wi["WI-DOM03-NOWCODE"]["lead"], "LEAD-DOM03-NOWCODE")
			self.assertEqual(by_wi["WI-DOM03-NOWCODE"]["attempt_id"], att_2["attempt_id"])

		# --- F-P4-WC-DOM-03: BOD server response strips Lead ID, stored & fallback worker_code, and operational IDs ---
		frappe.session.user = "bod@crm.vn"
		ov_bod = mkt_rpc.get_cskh_overview(
			date_from="2026-11-01",
			date_to="2026-11-20",
			as_of="2026-11-20 12:00:00",
		)
		self.assertFalse(ov_bod["allow_pii"])
		# Deduplicated `workday_monitoring_list` still preserves row count (1 due placement in Cohort D) for BOD!
		self.assertEqual(len(ov_bod["upcoming_interviews"]), 1)
		self.assertEqual(len(ov_bod["workday_monitoring_list"]), 1)
		self.assertEqual(len(ov_bod["recent_contact_logs"]), 2)

		bod_dds = {
			mk: mkt_rpc.get_marketing_drilldown(
				metric_key=mk,
				date_from="2026-11-01",
				date_to="2026-11-20",
				as_of="2026-11-20 12:00:00",
			)
			for mk in ("active_cycles_now", "contact_logs_in_period", "tasks_overdue_now")
		}
		self.assertEqual(bod_dds["active_cycles_now"]["total"], 2)
		self.assertEqual(bod_dds["contact_logs_in_period"]["total"], 2)
		self.assertGreaterEqual(bod_dds["tasks_overdue_now"]["total"], 1)
		self.assertEqual(
			bod_dds["tasks_overdue_now"]["total"],
			ov_bod["summary_cards"]["tasks_overdue_now"]["value"],
		)

		all_bod_rows = [
			*ov_bod["upcoming_interviews"],
			*ov_bod["workday_monitoring_list"],
			*ov_bod["recent_contact_logs"],
			*bod_dds["active_cycles_now"]["items"],
			*bod_dds["contact_logs_in_period"]["items"],
			*bod_dds["tasks_overdue_now"]["items"],
		]
		for r_bod in all_bod_rows:
			self.assertIsNone(r_bod.get("worker_code"))
			self.assertIsNone(r_bod.get("lead"))
			self.assertIsNone(r_bod.get("work_item"))
			self.assertIsNone(r_bod.get("attempt_id"))
			self.assertIsNone(r_bod.get("task_id"))
			self.assertIsNone(r_bod.get("worker_name"))
			self.assertIsNone(r_bod.get("primary_phone"))

		bod_json = json.dumps({"ov": ov_bod, "dd": bod_dds}, ensure_ascii=False)
		for leaked_tok in (
			"LEAD-DOM03-WCODE",
			"LEAD-DOM03-NOWCODE",
			"LEAD-DOM02-DNC",
			"WKR-CUSTOM-888",
			"WKR-LEAD-DOM03-NOWCODE",
			"WKR-",
			"WI-DOM03-WCODE",
			"WI-DOM03-NOWCODE",
			"WI-DOM02-DNC",
			str(att_1["attempt_id"]),
			str(att_2["attempt_id"]),
			overdue_task_id,
			"Phạm Văn Có Mã",
			"Trần Thị Chưa Mã",
			"0978111",
		):
			self.assertNotIn(leaked_tok, bod_json)

		# BOD search-oracle probe by hidden worker_code / lead / work_item returns 0 rows
		for q_secret in ("WKR-CUSTOM-888", "LEAD-DOM03-NOWCODE", "WI-DOM03-WCODE"):
			dd_probe = mkt_rpc.get_marketing_drilldown(
				metric_key="active_cycles_now",
				date_from="2026-11-01",
				date_to="2026-11-20",
				as_of="2026-11-20 12:00:00",
				search=q_secret,
			)
			self.assertEqual(dd_probe["total"], 0)
			# Whereas searching by non-PII receiving company still works for BOD
		dd_canon = mkt_rpc.get_marketing_drilldown(
			metric_key="active_cycles_now",
			date_from="2026-11-01",
			date_to="2026-11-20",
			as_of="2026-11-20 12:00:00",
			search="Canon",
		)
		self.assertEqual(dd_canon["total"], 1)

		# BOD drilldown `.xlsx` export also strips worker_code & work_item cleanly (writes "" not "None")
		with tempfile.TemporaryDirectory() as tmpdir:
			priv_dir = os.path.join(tmpdir, "private", "files")
			os.makedirs(priv_dir, exist_ok=True)
			with mock.patch.object(
				frappe, "get_site_path", side_effect=lambda *parts: os.path.join(tmpdir, *parts), create=True
			):
				exp_bod = mkt_rpc.export_marketing_excel(
					export_target="drilldown",
					metric_key="contact_logs_in_period",
					date_from="2026-11-01",
					date_to="2026-11-20",
					as_of="2026-11-20 12:00:00",
				)
				dl_bod = mkt_rpc.download_marketing_export(job_id=exp_bod["job_id"])
				wb_bod = openpyxl.load_workbook(io.BytesIO(dl_bod["content"]))
				bod_xlsx_text = " ".join(
					str(c or "")
					for sheet in wb_bod.worksheets
					for row in sheet.iter_rows(values_only=True)
					for c in row
				)
				for leaked_tok in (
					"WKR-CUSTOM-888",
					"WKR-LEAD-DOM03-NOWCODE",
					"LEAD-DOM03",
					"WI-DOM03",
					"None",
				):
					self.assertNotIn(leaked_tok, bod_xlsx_text)

	def test_manual_lead_source_catalog_normalization_concurrency_dedup_rbac_and_bod_zero_pii(
		self,
	) -> None:
		"""Manual `CRM Lead Source` CRUD: normalization, concurrent duplicate 409, migration backfill, RBAC & BOD 0-PII."""
		from crm_cskh.patches.v6_0.marketing_crm_lifecycle import backfill_lead_source_catalog_metadata
		from crm_cskh.v6_models import validate_crm_lead_source
		from crm_cskh.v6_permissions import lead_source_has_permission

		# 1. Pure CSKH CRM Admin (`can_manage_catalog=True`) creates manual source with whitespace & NFD normalization
		self._as_user("admin@crm.vn")
		cat_admin = mkt_rpc.get_status_catalog()
		self.assertTrue(cat_admin["permissions"]["can_manage_catalog"])
		self.assertTrue(cat_admin["permissions"]["can_assign_by_source"])

		nfd_raw = "  Ho\u0323\u0302i   cho\u031b\u0323\tvie\u0323\u0302c la\u0300m   VSIP  "
		created = mkt_rpc.create_lead_source(source_name=nfd_raw, source_group="facebook_ads")
		self.assertTrue(created["created"])
		self.assertEqual(created["source_name"], "Hội chợ việc làm VSIP")
		self.assertEqual(created["source_group"], "facebook_ads")
		self.assertFalse(created["is_default_group_source"])
		self.assertEqual(
			self.h.get_value("CRM Lead Source", "Hội chợ việc làm VSIP", "cskh_normalized_name_key"),
			"hội chợ việc làm vsip",
		)

		# Audit event recorded durably
		audit_ev = self.h.get_all(
			"CSKH Audit Event",
			filters={"entity_type": "CRM Lead Source", "entity_name": "Hội chợ việc làm VSIP"},
			fields=["event_type", "actor"],
		)
		self.assertEqual(len(audit_ev), 1)
		self.assertEqual(audit_ev[0]["event_type"], "lead_source_created")
		self.assertEqual(audit_ev[0]["actor"], "admin@crm.vn")

		# 2. Validation: empty, whitespace-only, control char, >140 chars, invalid source_group rejected (400)
		for bad_name in ("", "   \t\n ", "abc\x07def", "A" * 141):
			with self.assertRaises(InvalidRequest):
				mkt_rpc.create_lead_source(source_name=bad_name)
		with self.assertRaises(InvalidRequest):
			mkt_rpc.create_lead_source(source_name="Nguồn Hợp Lệ", source_group="invalid_group")

		# 3. Duplicate prevention (case/whitespace variants -> 409 DUPLICATE)
		with self.assertRaises(Conflict) as dup_ctx:
			mkt_rpc.create_lead_source(source_name="HỘI   CHỢ VIỆC LÀM vsip", source_group="other")
		self.assertEqual(dup_ctx.exception.code, "DUPLICATE")

		# 4. Simulated concurrent duplicate race bypassing pre-check -> hits SQLite UNIQUE index -> 409 DUPLICATE
		with mock.patch.object(
			lead_sources,
			"lookup_lead_source",
			side_effect=[None, {"source_name": "Hội chợ việc làm VSIP", "source_group": "facebook_ads"}],
		):
			with self.assertRaises(Conflict) as race_ctx:
				mkt_rpc.create_lead_source(source_name="hội chợ việc làm vsip", source_group="facebook_ads")
			self.assertEqual(race_ctx.exception.code, "DUPLICATE")

		# 5. Migration backfill on pre-existing legacy rows (including pre-existing case collision) stays collision-safe
		self.h.conn.execute(
			"INSERT INTO `tabCRM Lead Source` (`name`, `source_name`, `creation`, `modified`) "
			"VALUES ('Facebook Ads', 'Facebook Ads', '2026-10-01 00:00:00', '2026-10-01 00:00:00')"
		)
		self.h.conn.execute(
			"INSERT INTO `tabCRM Lead Source` (`name`, `source_name`, `creation`, `modified`) "
			"VALUES ('facebook ads', 'facebook ads', '2026-10-02 00:00:00', '2026-10-02 00:00:00')"
		)
		bf1 = backfill_lead_source_catalog_metadata()
		self.assertEqual(bf1["collision_rows_skipped"], 1)
		self.assertEqual(
			self.h.get_value("CRM Lead Source", "Facebook Ads", "cskh_source_group"), "facebook_ads"
		)
		self.assertEqual(
			self.h.get_value("CRM Lead Source", "Facebook Ads", "cskh_normalized_name_key"), "facebook ads"
		)
		# Second run is idempotent
		bf2 = backfill_lead_source_catalog_metadata()
		self.assertEqual(bf2["updated"], 0)

		# 6. RBAC matrix on create_lead_source & Desk/REST write guard
		for denied_u in ("mgr.north@crm.vn", "staff.a@crm.vn", "bod@crm.vn"):
			self._as_user(denied_u)
			with self.assertRaises(Forbidden):
				mkt_rpc.create_lead_source(source_name=f"Nguồn Trái Phép {denied_u}")
			self.assertIs(lead_source_has_permission(None, ptype="create", user=denied_u), False)
			self.assertIs(lead_source_has_permission(None, ptype="write", user=denied_u), False)
			self.assertIsNone(lead_source_has_permission(None, ptype="read", user=denied_u))
			with self.assertRaises((Forbidden, frappe.PermissionError)):
				validate_crm_lead_source(frappe._dict({"source_name": "Bypass Desk"}))
		self.assertIs(lead_source_has_permission(None, ptype="read", user="Guest"), False)

		# 7. BOD receives strictly 0-PII catalog metadata (no worker/CTV/email PII)
		self._as_user("bod@crm.vn")
		bod_ls = mkt_rpc.list_lead_sources(search="vsip")
		self.assertEqual(bod_ls["role_profile"], "bod")
		self.assertFalse(bod_ls["can_manage_catalog"])
		self.assertFalse(bod_ls["allow_pii"])
		self.assertTrue(bod_ls["pii_redacted"])
		self.assertEqual(bod_ls["total"], 1)
		self.assertEqual(bod_ls["items"][0]["source_name"], "Hội chợ việc làm VSIP")
		bod_cat = mkt_rpc.get_status_catalog()
		self.assertFalse(bod_cat["permissions"]["can_manage_catalog"])
		self.assertFalse(bod_cat["permissions"]["can_assign_by_source"])
		self.assertFalse(bod_cat["permissions"]["allow_pii"])
		self.assertIn("Hội chợ việc làm VSIP", [x["source_name"] for x in bod_cat["lead_sources"]])
		bod_dump = json.dumps({"ls": bod_ls, "cat": bod_cat}, ensure_ascii=False)
		self.assertNotIn("admin@crm.vn", bod_dump)
		self.assertNotIn("staff.a@crm.vn", bod_dump)

	def test_campaign_free_intake_import_and_new_cycle_preserve_initial_vs_cycle_source_with_zero_campaigns(
		self,
	) -> None:
		"""Zero campaigns in DB: intake, file import preview/confirm, recare cycle, contact & >=8d milestone all run cleanly without auto-creating campaigns."""
		# Delete ALL campaigns so `tabCSKH Campaign` is completely empty!
		self.h.conn.execute("DELETE FROM `tabCSKH Campaign`")
		self.assertEqual(self.h.sql("SELECT COUNT(*) FROM `tabCSKH Campaign`")[0][0], 0)

		self._as_user("admin@crm.vn")
		mkt_rpc.create_lead_source(source_name="Hội chợ việc làm VSIP", source_group="facebook_ads")
		mkt_rpc.create_lead_source(source_name="Zalo Tuyển Dụng Bắc Ninh", source_group="self_sourced")

		# 1. `list_intake_campaigns` does NOT auto-create a default campaign when none exist
		self._as_user("staff.a@crm.vn")
		camp_list = worker_intake.list_intake_campaigns(actor="staff.a@crm.vn")
		self.assertIsNone(camp_list["default_campaign"])
		self.assertEqual(camp_list["total"], 0)
		self.assertEqual(self.h.sql("SELECT COUNT(*) FROM `tabCSKH Campaign`")[0][0], 0)

		# 2. Worker intake & bulk intake with manual source and NO campaign
		intake1 = worker_intake.add_self_sourced_worker(
			phone="0919001101",
			full_name="Nguyễn Văn Không Chiến Dịch",
			source_detail="Zalo Tuyển Dụng Bắc Ninh",
			target_factory="Canon Quế Võ",
			actor="staff.a@crm.vn",
		)
		self.assertIsNone(intake1["campaign"])
		self.assertEqual(intake1["source_group"], "self_sourced")
		self.assertEqual(intake1["source_detail"], "Zalo Tuyển Dụng Bắc Ninh")
		self.assertEqual(self.h.get_value("CRM Lead", intake1["lead"], "source"), "Zalo Tuyển Dụng Bắc Ninh")
		self.assertEqual(
			self.h.get_value("CRM Lead", intake1["lead"], "cskh_initial_source_group"), "self_sourced"
		)
		self.assertEqual(
			self.h.get_value("CRM Lead", intake1["lead"], "cskh_initial_source_detail"),
			"Zalo Tuyển Dụng Bắc Ninh",
		)
		self.assertIsNone(self.h.get_value("CSKH Work Item", intake1["work_item"], "campaign"))

		bulk_res = worker_intake.bulk_add_self_sourced_workers(
			lines_text="0919001102 | Trần Thị Dán Nhanh | 2000 | VSIP",
			source_detail="Zalo Tuyển Dụng Bắc Ninh",
			actor="staff.a@crm.vn",
		)
		self.assertIsNone(bulk_res["campaign"])
		self.assertEqual(bulk_res["protected_count"], 1)
		self.assertEqual(self.h.sql("SELECT COUNT(*) FROM `tabCSKH Campaign`")[0][0], 0)

		# 3. File import preview + confirm WITHOUT campaign (`assignment_mode="unassigned_pool"`)
		self._as_user("mgr.north@crm.vn")
		csv_bytes = (
			"Họ tên,Số điện thoại,Nguồn,Nhà máy\n"
			"Lê Văn Nhập File 1,0919001201,,Samsung Bắc Ninh\n"
			"Lê Văn Nhập File 2,0919001202,Kênh Tự Do Chưa Đăng Ký,Foxconn\n"
		).encode()
		up = mkt_rpc.upload_marketing_import_file(
			file_name="no_camp_import.csv",
			content_base64=__import__("base64").b64encode(csv_bytes).decode("ascii"),
		)
		prev = mkt_rpc.preview_marketing_import(
			file_name=up["file_id"],
			mapping={
				"full_name": "Họ tên",
				"phone": "Số điện thoại",
				"source": "Nguồn",
				"target_factory": "Nhà máy",
			},
			source_detail="Hội chợ việc làm VSIP",
			assignment_mode="unassigned_pool",
		)
		self.assertIsNone(prev["campaign"])
		self.assertEqual(prev["source_group"], "facebook_ads")
		self.assertEqual(prev["source_detail"], "Hội chợ việc làm VSIP")
		conf = mkt_rpc.confirm_marketing_import(batch_id=prev["batch_id"])
		self.assertIsNone(conf["campaign"])
		self.assertEqual(conf["queued_unassigned_count"], 2)
		self.assertEqual(conf["source_detail"], "Hội chợ việc làm VSIP")
		# Non-admin import MUST NOT auto-create `CRM Lead Source` for unregistered text
		self.assertIsNone(self.h.exists("CRM Lead Source", {"source_name": "Kênh Tự Do Chưa Đăng Ký"}))
		# ZERO campaigns created across intake + import!
		self.assertEqual(self.h.sql("SELECT COUNT(*) FROM `tabCSKH Campaign`")[0][0], 0)

		# 4. Campaign-free contact log -> close -> open new CareCycle with DIFFERENT manual source
		#    Verify immutable initial Lead source vs per-cycle source + full placement & >=8d milestone without campaign!
		self._as_user("staff.a@crm.vn")
		mkt_rpc.record_contact_log(
			work_item=intake1["work_item"],
			channel="phone_call",
			outcome_code="not_suitable",
			note="Đợt 1 chưa phù hợp",
			close_cycle=True,
			completion_reason="Chưa phù hợp ca làm",
			request_id="cf-close-1",
		)
		cycle2 = mkt_rpc.open_new_care_cycle(
			lead=intake1["lead"],
			reason_type="resigned_recare",
			reason="NLĐ chủ động liên hệ lại qua Hội chợ VSIP",
			source_detail="Hội chợ việc làm VSIP",
			assigned_to="staff.a@crm.vn",
			target_factory="Canon Quế Võ",
		)
		self.assertIsNone(cycle2["campaign"])
		self.assertEqual(cycle2["cycle_source_detail"], "Hội chợ việc làm VSIP")
		self.assertEqual(cycle2["cycle_source_group"], "facebook_ads")
		# Immutable initial worker source strictly preserved!
		self.assertEqual(cycle2["initial_source_group_preserved"], "self_sourced")
		self.assertEqual(cycle2["initial_source_detail_preserved"], "Zalo Tuyển Dụng Bắc Ninh")
		self.assertEqual(
			self.h.get_value("CRM Lead", intake1["lead"], "cskh_initial_source_detail"),
			"Zalo Tuyển Dụng Bắc Ninh",
		)

		plc = mkt_rpc.confirm_actual_placement(
			work_item=cycle2["work_item"],
			actual_start_date="2026-11-10",
			receiving_company="Canon Quế Võ",
			industrial_zone="KCN Quế Võ",
			idempotency_key="cf-plc-1",
		)
		wd = mkt_rpc.record_workday_confirmation(
			placement=plc["placement_id"],
			check_date="2026-11-18",
			confirmed_days=8,
			employment_status="working",
			source_type="factory_attendance_list",
			basis_note="Xác nhận bảng chấm công đủ 8 ngày công không cần chiến dịch",
			idempotency_key="cf-wd-8",
		)
		self.assertTrue(wd["milestone_created_now"])
		self.assertTrue(wd["milestone_achieved"])
		# Still ZERO campaigns in DB!
		self.assertEqual(self.h.sql("SELECT COUNT(*) FROM `tabCSKH Campaign`")[0][0], 0)

	def test_source_based_selection_and_explicit_vs_round_robin_assignment_rbac_and_audit(self) -> None:
		"""Source-based selection & explicit/round-robin assignment without campaign, team isolation, audit trail & BOD 0-PII."""
		# Keep one historical legacy 7d campaign to verify it stays untouched and protected!
		self.h.conn.execute("DELETE FROM `tabCSKH Campaign`")
		self.h.conn.execute(
			"INSERT INTO `tabCSKH Campaign` (`name`, `code`, `title`, `status`, `target_workdays`, `allow_self_sourced`, `creation`, `modified`) "
			"VALUES ('CAMP-HIST-7D', 'CAMP-HIST-7D', 'Chiến dịch lịch sử 7 ngày', 'Active', 7, 1, '2026-08-01 00:00:00', '2026-08-01 00:00:00')"
		)
		# Add an unscoped Sales Manager (not in `CRM Sales Hierarchy`) for fail-closed RBAC verification
		self.h.roles_by_user["mgr.unscoped@crm.vn"] = {"Sales Manager", "Sales User"}
		self.h.make_doc(
			{"doctype": "User", "name": "mgr.unscoped@crm.vn", "full_name": "Unscoped Mgr", "enabled": 1}
		).insert()
		for rname in ("Sales Manager", "Sales User"):
			self.h.make_doc(
				{"doctype": "Has Role", "parent": "mgr.unscoped@crm.vn", "parenttype": "User", "role": rname}
			).insert()

		self._as_user("admin@crm.vn")
		mkt_rpc.create_lead_source(source_name="Sự kiện KCN Quế Võ", source_group="other")
		mkt_rpc.create_lead_source(source_name="Fanpage Tuyển Dụng Bắc Ninh", source_group="facebook_ads")

		# Team North manager imports 6 workers into unassigned pool (NO campaign)
		self._as_user("mgr.north@crm.vn")
		north_csv = "\n".join(
			[
				"Họ tên,Số điện thoại",
				*[f"NLĐ Sự Kiện {i},091910000{i}" for i in range(1, 7)],
			]
		).encode("utf-8")
		up_n = mkt_rpc.upload_marketing_import_file(
			file_name="team_north_event.csv",
			content_base64=__import__("base64").b64encode(north_csv).decode("ascii"),
		)
		prev_n = mkt_rpc.preview_marketing_import(
			file_name=up_n["file_id"],
			mapping={"full_name": "Họ tên", "phone": "Số điện thoại"},
			source_detail="Sự kiện KCN Quế Võ",
			assignment_mode="unassigned_pool",
		)
		conf_n = mkt_rpc.confirm_marketing_import(batch_id=prev_n["batch_id"])
		self.assertEqual(conf_n["queued_unassigned_count"], 6)

		# Admin imports 2 workers into global unassigned pool (NO campaign)
		self._as_user("admin@crm.vn")
		adm_csv = ("Họ tên,Số điện thoại\nNLĐ Fanpage 1,0919200001\nNLĐ Fanpage 2,0919200002\n").encode()
		up_a = mkt_rpc.upload_marketing_import_file(
			file_name="admin_fanpage.csv",
			content_base64=__import__("base64").b64encode(adm_csv).decode("ascii"),
		)
		prev_a = mkt_rpc.preview_marketing_import(
			file_name=up_a["file_id"],
			mapping={"full_name": "Họ tên", "phone": "Số điện thoại"},
			source_detail="Fanpage Tuyển Dụng Bắc Ninh",
			assignment_mode="unassigned_pool",
		)
		conf_a = mkt_rpc.confirm_marketing_import(batch_id=prev_a["batch_id"])
		self.assertEqual(conf_a["queued_unassigned_count"], 2)
		admin_wis = [
			r["work_item"] for r in mkt_rpc.list_assignable_records(import_batch=prev_a["batch_id"])["items"]
		]

		# 1. Team North Manager sees ONLY Team North's 6 records; cannot access Admin's batch or cross-team target
		self._as_user("mgr.north@crm.vn")
		north_pool = mkt_rpc.list_assignable_records(source="Sự kiện KCN Quế Võ")
		self.assertEqual(north_pool["total"], 6)
		self.assertEqual(north_pool["source_summary"][0]["source_detail"], "Sự kiện KCN Quế Võ")
		eligible_u = {t["user"] for t in north_pool["eligible_targets"]}
		self.assertIn("staff.a@crm.vn", eligible_u)
		self.assertIn("staff.b@crm.vn", eligible_u)
		self.assertNotIn("staff.other@crm.vn", eligible_u)

		with self.assertRaises(Forbidden):
			mkt_rpc.list_assignable_records(import_batch=prev_a["batch_id"])
		with self.assertRaises(Forbidden):
			mkt_rpc.assign_by_source(
				assignment_mode="explicit_user",
				target_user="staff.other@crm.vn",
				source="Sự kiện KCN Quế Võ",
			)
		with self.assertRaises(Forbidden):
			mkt_rpc.assign_by_source(
				assignment_mode="explicit_user",
				target_user="staff.a@crm.vn",
				work_items=admin_wis,
			)

		# 2. Team North Manager dry_run + explicit assignment of 2 selected Work Items (idempotent + conflict check)
		first_two = [north_pool["items"][0]["work_item"], north_pool["items"][1]["work_item"]]
		dry = mkt_rpc.assign_by_source(
			assignment_mode="explicit_user",
			target_user="staff.a@crm.vn",
			work_items=first_two,
			dry_run=True,
		)
		self.assertTrue(dry["dry_run"])
		self.assertEqual(dry["total_matched"], 2)
		self.assertEqual(dry["per_user_counts"], {"staff.a@crm.vn": 2})
		# DB still untouched after dry_run
		self.assertEqual(self.h.get_value("CSKH Work Item", first_two[0], "status"), "queued")

		exp_res = mkt_rpc.assign_by_source(
			assignment_mode="explicit_user",
			target_user="staff.a@crm.vn",
			work_items=first_two,
			reason="Giao 2 hồ sơ ưu tiên cho Staff A",
			idempotency_key="src-exp-north-01",
		)
		self.assertFalse(exp_res["idempotent_replay"])
		self.assertEqual(exp_res["assigned_count"], 2)
		self.assertIsNone(exp_res["campaign"])
		# Verify audit trail + ownership sync
		run_id_1 = exp_res["run_id"]
		self.assertEqual(self.h.get_value("CSKH Distribution Run", run_id_1, "status"), "completed")
		self.assertIsNone(self.h.get_value("CSKH Distribution Run", run_id_1, "campaign"))
		self.assertEqual(self.h.get_value("CSKH Work Item", first_two[0], "allocation_run"), run_id_1)
		lead_0 = north_pool["items"][0]["lead"]
		self.assertEqual(self.h.get_value("CRM Lead", lead_0, "lead_owner"), "staff.a@crm.vn")
		self.assertEqual(
			self.h.get_value("CRM Lead", lead_0, "cskh_initial_source_detail"), "Sự kiện KCN Quế Võ"
		)
		self.assertTrue(
			self.h.exists(
				"CSKH Assignment History", {"work_item": first_two[0], "distribution_run": run_id_1}
			)
		)
		self.assertTrue(
			self.h.exists(
				"CSKH Audit Event", {"work_item": first_two[0], "event_type": "source_assignment_assigned"}
			)
		)

		# Idempotent replay + conflict on different payload
		replay = mkt_rpc.assign_by_source(
			assignment_mode="explicit_user",
			target_user="staff.a@crm.vn",
			work_items=first_two,
			reason="Giao 2 hồ sơ ưu tiên cho Staff A",
			idempotency_key="src-exp-north-01",
		)
		self.assertTrue(replay["idempotent_replay"])
		self.assertEqual(replay["run_id"], run_id_1)
		with self.assertRaises(Conflict) as idem_ctx:
			mkt_rpc.assign_by_source(
				assignment_mode="explicit_user",
				target_user="staff.b@crm.vn",
				work_items=first_two,
				idempotency_key="src-exp-north-01",
			)
		self.assertEqual(idem_ctx.exception.code, "IDEMPOTENCY_CONFLICT")

		# 3. Team North Manager round-robin distributes remaining 4 records by source evenly (2 / 2)
		rr_res = mkt_rpc.assign_by_source(
			assignment_mode="round_robin",
			assignment_targets=["staff.a@crm.vn", "staff.b@crm.vn"],
			source="Sự kiện KCN Quế Võ",
			reason="Chia đều 4 hồ sơ còn lại từ nguồn Sự kiện KCN Quế Võ",
		)
		self.assertEqual(rr_res["assigned_count"], 4)
		self.assertEqual(rr_res["per_user_counts"], {"staff.a@crm.vn": 2, "staff.b@crm.vn": 2})
		self.assertEqual(mkt_rpc.list_assignable_records(source="Sự kiện KCN Quế Võ")["total"], 0)

		# 4. RBAC blocks Staff, unscoped Manager, and BOD on assignment actions; BOD gets 0-PII run summaries
		for blocked_u in ("staff.a@crm.vn", "mgr.unscoped@crm.vn", "bod@crm.vn"):
			self._as_user(blocked_u)
			with self.assertRaises(Forbidden):
				mkt_rpc.list_assignable_records(source="Sự kiện KCN Quế Võ")
			with self.assertRaises(Forbidden):
				mkt_rpc.assign_by_source(
					assignment_mode="explicit_user",
					target_user="staff.a@crm.vn",
					source="Sự kiện KCN Quế Võ",
				)

		self._as_user("bod@crm.vn")
		bod_runs = mkt_rpc.list_source_assignment_runs()
		self.assertFalse(bod_runs["allow_pii"])
		self.assertTrue(bod_runs["pii_redacted"])
		self.assertGreaterEqual(bod_runs["total"], 2)
		bod_runs_json = json.dumps(bod_runs, ensure_ascii=False)
		self.assertNotIn("mgr.north@crm.vn", bod_runs_json)
		self.assertNotIn("staff.a@crm.vn", bod_runs_json)
		self.assertNotIn("requested_by", bod_runs_json)
		self.assertNotIn("per_user_counts", bod_runs_json)

		# 5. Admin assigns global batch evenly across teams (`staff.a` + `staff.other`) & historical 7d campaign stays protected
		self._as_user("admin@crm.vn")
		adm_rr = mkt_rpc.assign_by_source(
			assignment_mode="round_robin",
			assignment_targets=["staff.a@crm.vn", "staff.other@crm.vn"],
			import_batch=prev_a["batch_id"],
		)
		self.assertEqual(adm_rr["assigned_count"], 2)
		self.assertEqual(adm_rr["per_user_counts"], {"staff.a@crm.vn": 1, "staff.other@crm.vn": 1})
		# Historical 7-day campaign preserved intact and still rejected when explicitly passed
		self.assertEqual(self.h.get_value("CSKH Campaign", "CAMP-HIST-7D", "target_workdays"), 7)
		with self.assertRaises(InvalidRequest):
			mkt_rpc.assign_by_source(
				assignment_mode="explicit_user",
				target_user="staff.a@crm.vn",
				source="Fanpage Tuyển Dụng Bắc Ninh",
				campaign="CAMP-HIST-7D",
			)

	def test_manual_source_reporting_reconciliation_dashboard_cohort_drilldown_excel_cycle_vs_original(
		self,
	) -> None:
		"""1:1 Dashboard-Cohort-Drilldown-Excel parity when filtering by canonical group vs detailed manual source in cycle & original modes."""
		self.h.conn.execute("DELETE FROM `tabCSKH Campaign`")
		self._as_user("admin@crm.vn")
		mkt_rpc.create_lead_source(source_name="Fanpage Bắc Ninh", source_group="facebook_ads")
		mkt_rpc.create_lead_source(source_name="Hội chợ việc làm VSIP", source_group="facebook_ads")
		mkt_rpc.create_lead_source(source_name="Tờ rơi KCN Quế Võ", source_group="other")

		# Worker 1: Fanpage Bắc Ninh (facebook_ads) -> placed & reached 8 days (Cohort A)
		self._as_user("staff.a@crm.vn")
		w1 = worker_intake.add_self_sourced_worker(
			phone="0919300001",
			full_name="NLĐ Fanpage BN",
			source_detail="Fanpage Bắc Ninh",
			target_factory="Canon Quế Võ",
			actor="staff.a@crm.vn",
		)
		p1 = mkt_rpc.confirm_actual_placement(
			work_item=w1["work_item"],
			actual_start_date="2026-11-05",
			receiving_company="Canon Quế Võ",
			industrial_zone="KCN Quế Võ",
			idempotency_key="rep-p1",
		)
		mkt_rpc.record_workday_confirmation(
			placement=p1["placement_id"],
			check_date="2026-11-15",
			confirmed_days=8,
			employment_status="working",
			source_type="factory_attendance_list",
			basis_note="Đủ 8 công",
			idempotency_key="rep-wd1",
		)

		# Worker 2: Hội chợ việc làm VSIP (facebook_ads) -> placed & reached 8 days (Cohort A)
		self._as_user("staff.b@crm.vn")
		w2 = worker_intake.add_self_sourced_worker(
			phone="0919300002",
			full_name="NLĐ Hội Chợ VSIP",
			source_detail="Hội chợ việc làm VSIP",
			target_factory="Foxconn",
			actor="staff.b@crm.vn",
		)
		p2 = mkt_rpc.confirm_actual_placement(
			work_item=w2["work_item"],
			actual_start_date="2026-11-06",
			receiving_company="Foxconn",
			industrial_zone="KCN Quang Châu",
			idempotency_key="rep-p2",
		)
		mkt_rpc.record_workday_confirmation(
			placement=p2["placement_id"],
			check_date="2026-11-16",
			confirmed_days=9,
			employment_status="working",
			source_type="factory_attendance_list",
			basis_note="Đủ 9 công",
			idempotency_key="rep-wd2",
		)

		# Worker 3: Initial source = "Tờ rơi KCN Quế Võ" (`other`), Cycle #1 closed,
		#           Cycle #2 opened via "Hội chợ việc làm VSIP" (`facebook_ads`) -> placed & resigned early (Cohort B)
		self._as_user("staff.a@crm.vn")
		w3_c1 = worker_intake.add_self_sourced_worker(
			phone="0919300003",
			full_name="NLĐ Gốc Tờ Rơi Đợt 2 VSIP",
			source_detail="Tờ rơi KCN Quế Võ",
			target_factory="Samsung",
			actor="staff.a@crm.vn",
		)
		mkt_rpc.record_contact_log(
			work_item=w3_c1["work_item"],
			channel="phone_call",
			outcome_code="not_suitable",
			note="Đợt 1 chưa đi",
			close_cycle=True,
			completion_reason="Chưa đi đợt 1",
			request_id="rep-w3-close1",
		)
		w3_c2 = mkt_rpc.open_new_care_cycle(
			lead=w3_c1["lead"],
			reason_type="resigned_recare",
			reason="Chăm lại qua Hội chợ việc làm VSIP",
			source_detail="Hội chợ việc làm VSIP",
			assigned_to="staff.a@crm.vn",
			target_factory="Foxconn",
		)
		p3 = mkt_rpc.confirm_actual_placement(
			work_item=w3_c2["work_item"],
			actual_start_date="2026-11-08",
			receiving_company="Foxconn",
			industrial_zone="KCN Quang Châu",
			idempotency_key="rep-p3",
		)
		mkt_rpc.record_resignation(
			placement=p3["placement_id"],
			resigned_date="2026-11-12",
			reason="Nghỉ sớm sau 4 ngày",
			conclusive_early_resignation=True,
			close_cycle=True,
		)

		# 1. Group filter `source="facebook_ads"` rolls up BOTH "Fanpage Bắc Ninh" (1) + "Hội chợ việc làm VSIP" (2) = 3 cycles / 3 placements
		self._as_user("admin@crm.vn")
		common_dates = {
			"date_from": "2026-11-01",
			"date_to": "2026-11-20",
			"as_of": "2026-11-20 12:00:00",
		}
		ov_grp = mkt_rpc.get_cskh_overview(source="facebook_ads", **common_dates)
		coh_grp = mkt_rpc.get_placement_cohort_report(source="facebook_ads", **common_dates)
		dd_grp = mkt_rpc.get_marketing_drilldown(
			metric_key="cycles_opened_in_period", source="facebook_ads", **common_dates
		)
		self.assertEqual(ov_grp["summary_cards"]["cycles_opened_in_period"]["value"], 3)
		self.assertEqual(ov_grp["summary_cards"]["new_placements_in_period"]["value"], 3)
		self.assertEqual(coh_grp["cohort_totals"]["N"], 3)
		self.assertEqual(coh_grp["cohort_totals"]["A"], 2)
		self.assertEqual(coh_grp["cohort_totals"]["B"], 1)
		self.assertEqual(dd_grp["total"], 3)
		# Verify `by_source_detail_rows` distinguishes both manual channels under `facebook_ads`
		det_map = {r["source_detail"]: r["cycles_opened"] for r in ov_grp["by_source_detail_rows"]}
		self.assertEqual(det_map.get("Fanpage Bắc Ninh"), 1)
		self.assertEqual(det_map.get("Hội chợ việc làm VSIP"), 2)

		# 2. Detailed manual source filter `source="Hội chợ việc làm VSIP"` in `cycle` mode -> ONLY 2 cycles / 2 placements (1 A, 1 B)
		ov_det = mkt_rpc.get_cskh_overview(
			source="Hội chợ việc làm VSIP", source_mode="cycle", **common_dates
		)
		coh_det = mkt_rpc.get_placement_cohort_report(
			source="Hội chợ việc làm VSIP", source_mode="cycle", **common_dates
		)
		dd_det = mkt_rpc.get_marketing_drilldown(
			metric_key="new_placements_in_period",
			source="Hội chợ việc làm VSIP",
			source_mode="cycle",
			**common_dates,
		)
		self.assertEqual(ov_det["filter_echo"]["cycle_source_detail"], "Hội chợ việc làm VSIP")
		self.assertEqual(ov_det["summary_cards"]["cycles_opened_in_period"]["value"], 2)
		self.assertEqual(ov_det["summary_cards"]["new_placements_in_period"]["value"], 2)
		self.assertEqual(coh_det["cohort_totals"]["N"], 2)
		self.assertEqual(coh_det["cohort_totals"]["A"], 1)
		self.assertEqual(coh_det["cohort_totals"]["B"], 1)
		self.assertEqual(dd_det["total"], 2)

		# 3. Initial vs Cycle distinction (`source_mode="original"` vs `source_mode="cycle"`) for `"Tờ rơi KCN Quế Võ"`
		ov_orig = mkt_rpc.get_cskh_overview(
			source="Tờ rơi KCN Quế Võ", source_mode="original", **common_dates
		)
		coh_orig = mkt_rpc.get_placement_cohort_report(
			source="Tờ rơi KCN Quế Võ", source_mode="original", **common_dates
		)
		ov_cyc_tr = mkt_rpc.get_cskh_overview(source="Tờ rơi KCN Quế Võ", source_mode="cycle", **common_dates)
		# Original mode captures BOTH Cycle #1 and Cycle #2 (including Cycle #2's placement!) of Worker 3
		self.assertEqual(ov_orig["summary_cards"]["cycles_opened_in_period"]["value"], 2)
		self.assertEqual(ov_orig["summary_cards"]["new_placements_in_period"]["value"], 1)
		self.assertEqual(coh_orig["cohort_totals"]["N"], 1)
		self.assertEqual(coh_orig["cohort_totals"]["B"], 1)
		# Cycle mode captures ONLY Cycle #1 (0 placements)
		self.assertEqual(ov_cyc_tr["summary_cards"]["cycles_opened_in_period"]["value"], 1)
		self.assertEqual(ov_cyc_tr["summary_cards"]["new_placements_in_period"]["value"], 0)

		# 4. Excel export 1:1 parity on detailed source filter (overview, cohort, drilldown) + BOD 0-PII check
		with tempfile.TemporaryDirectory() as tmpdir:
			os.makedirs(os.path.join(tmpdir, "private", "files"), exist_ok=True)
			with mock.patch.object(
				frappe, "get_site_path", side_effect=lambda *parts: os.path.join(tmpdir, *parts), create=True
			):
				exp_ov = mkt_rpc.export_marketing_excel(
					export_target="overview_per_cskh",
					source="Hội chợ việc làm VSIP",
					source_mode="cycle",
					**common_dates,
				)
				dl_ov = mkt_rpc.download_marketing_export(job_id=exp_ov["job_id"])
				wb_ov = openpyxl.load_workbook(io.BytesIO(dl_ov["content"]))
				ws_ov = wb_ov["Tong_Quan_CSKH"]
				ov_excel_rows = list(ws_ov.iter_rows(min_row=2, values_only=True))
				self.assertEqual(sum(int(r[5] or 0) for r in ov_excel_rows), 2)
				self.assertEqual(sum(int(r[11] or 0) for r in ov_excel_rows), 2)

				exp_coh = mkt_rpc.export_marketing_excel(
					export_target="placement_cohort",
					source="Hội chợ việc làm VSIP",
					source_mode="cycle",
					**common_dates,
				)
				dl_coh = mkt_rpc.download_marketing_export(job_id=exp_coh["job_id"])
				wb_coh = openpyxl.load_workbook(io.BytesIO(dl_coh["content"]))
				coh_excel_rows = list(wb_coh["Cohort_Giu_Chan_7Ngay"].iter_rows(min_row=2, values_only=True))
				self.assertEqual(sum(int(r[2] or 0) for r in coh_excel_rows), 2)
				self.assertEqual(sum(int(r[3] or 0) for r in coh_excel_rows), 1)
				self.assertEqual(sum(int(r[4] or 0) for r in coh_excel_rows), 1)

				exp_dd = mkt_rpc.export_marketing_excel(
					export_target="drilldown",
					metric_key="new_placements_in_period",
					source="Hội chợ việc làm VSIP",
					source_mode="cycle",
					**common_dates,
				)
				dl_dd = mkt_rpc.download_marketing_export(job_id=exp_dd["job_id"])
				wb_dd = openpyxl.load_workbook(io.BytesIO(dl_dd["content"]))
				dd_excel_rows = list(wb_dd["Danh_Sach_Chi_Tiet"].iter_rows(min_row=2, values_only=True))
				self.assertEqual(len(dd_excel_rows), 2)
				self.assertTrue(all("Hội chợ việc làm VSIP" in str(r[7]) for r in dd_excel_rows))

		# BOD overview on detailed manual source: exact numbers, 0 PII
		self._as_user("bod@crm.vn")
		ov_bod = mkt_rpc.get_cskh_overview(
			source="Hội chợ việc làm VSIP", source_mode="cycle", **common_dates
		)
		self.assertFalse(ov_bod["allow_pii"])
		self.assertEqual(ov_bod["summary_cards"]["cycles_opened_in_period"]["value"], 2)
		self.assertEqual(ov_bod["summary_cards"]["new_placements_in_period"]["value"], 2)
		self.assertIn(
			"Hội chợ việc làm VSIP",
			[x["source_name"] for x in ov_bod["filter_options"]["lead_sources"]],
		)
		bod_txt = json.dumps(ov_bod, ensure_ascii=False)
		self.assertNotIn("NLĐ Hội Chợ VSIP", bod_txt)
		self.assertNotIn("0919300002", bod_txt)

	def test_m3_01_unified_group_and_detail_source_filter_admin_manager_scope_and_dedup(self) -> None:
		"""M3-01: Shared group/detail filter rule for `list_assignable_records` & `assign_by_source` across Admin & Sales Manager with scope & dedup guards."""
		self.h.conn.execute("DELETE FROM `tabCSKH Campaign`")
		self._as_user("admin@crm.vn")
		mkt_rpc.create_lead_source(source_name="Fanpage KCN VSIP", source_group="facebook_ads")
		mkt_rpc.create_lead_source(source_name="Facebook Tuyển Gấp Bắc Ninh", source_group="facebook_ads")
		mkt_rpc.create_lead_source(source_name="Sự kiện KCN Quế Võ", source_group="other")

		# Team North imports 2 detailed `facebook_ads` sources + 1 `other` source into unassigned pool
		self._as_user("mgr.north@crm.vn")
		north_wis_fb: list[str] = []
		for idx, (src_name, phone) in enumerate(
			(
				("Fanpage KCN VSIP", "0919500001"),
				("Facebook Tuyển Gấp Bắc Ninh", "0919500002"),
				("Sự kiện KCN Quế Võ", "0919500003"),
			),
			start=1,
		):
			csv_bytes = f"Họ tên,Số điện thoại\nNLĐ M3 Bắc {idx},{phone}\n".encode()
			up = mkt_rpc.upload_marketing_import_file(
				file_name=f"m3_north_{idx}.csv",
				content_base64=__import__("base64").b64encode(csv_bytes).decode("ascii"),
			)
			prev = mkt_rpc.preview_marketing_import(
				file_name=up["file_id"],
				mapping={"full_name": "Họ tên", "phone": "Số điện thoại"},
				source_detail=src_name,
				assignment_mode="unassigned_pool",
			)
			conf = mkt_rpc.confirm_marketing_import(batch_id=prev["batch_id"])
			self.assertEqual(conf["queued_unassigned_count"], 1)
			if src_name != "Sự kiện KCN Quế Võ":
				listed = mkt_rpc.list_assignable_records(import_batch=prev["batch_id"])
				north_wis_fb.append(str(listed["items"][0]["work_item"]))

		# Admin imports 2 detailed `facebook_ads` records (outside Team North scope!)
		self._as_user("admin@crm.vn")
		adm_csv = ("Họ tên,Số điện thoại\nNLĐ M3 Admin 1,0919500011\nNLĐ M3 Admin 2,0919500012\n").encode()
		up_a = mkt_rpc.upload_marketing_import_file(
			file_name="m3_admin_fb.csv",
			content_base64=__import__("base64").b64encode(adm_csv).decode("ascii"),
		)
		prev_a = mkt_rpc.preview_marketing_import(
			file_name=up_a["file_id"],
			mapping={"full_name": "Họ tên", "phone": "Số điện thoại"},
			source_detail="Fanpage KCN VSIP",
			assignment_mode="unassigned_pool",
		)
		mkt_rpc.confirm_marketing_import(batch_id=prev_a["batch_id"])
		admin_fb_wis = [
			str(r["work_item"])
			for r in mkt_rpc.list_assignable_records(import_batch=prev_a["batch_id"])["items"]
		]
		self.assertEqual(len(admin_fb_wis), 2)

		# 1. Verify ALL group-filter representations match identically between `list_assignable_records` & `assign_by_source(dry_run=True)`
		group_filter_variants = (
			{"source": "facebook_ads"},
			{"source": "Facebook Ads"},
			{"source": "Quảng cáo Facebook"},
			{"source": "Facebook Ads", "source_group": "facebook_ads", "source_detail": "Facebook Ads"},
		)
		for actor_u, target_u, expected_cnt in (
			("mgr.north@crm.vn", "staff.a@crm.vn", 2),
			("admin@crm.vn", "staff.a@crm.vn", 4),
		):
			self._as_user(actor_u)
			for filt in group_filter_variants:
				listed = mkt_rpc.list_assignable_records(record_type="all_unassigned", **filt)
				dry = mkt_rpc.assign_by_source(
					assignment_mode="explicit_user",
					target_user=target_u,
					record_type="all_unassigned",
					dry_run=True,
					**filt,
				)
				self.assertEqual(listed["total"], expected_cnt, f"{actor_u} list mismatch for {filt}")
				self.assertEqual(dry["total_matched"], expected_cnt, f"{actor_u} dry_run mismatch for {filt}")
				self.assertEqual(listed["filters"]["source_group"], "facebook_ads")
				self.assertIsNone(listed["filters"]["source_detail"])
				self.assertEqual(
					[r["work_item"] for r in listed["items"]],
					[p["work_item"] for p in dry["planned_items"]],
				)

		# 2. Sales Manager assigns detailed-source records while filtering by group (explicit selection + group batch),
		#    still blocked (`403`) on cross-team IDs and protected against duplicate assignment!
		self._as_user("mgr.north@crm.vn")
		with self.assertRaises(Forbidden):
			mkt_rpc.assign_by_source(
				assignment_mode="explicit_user",
				target_user="staff.a@crm.vn",
				work_items=[admin_fb_wis[0]],
				source="Facebook Ads",
				source_group="facebook_ads",
				source_detail="Facebook Ads",
			)

		# Explicit detailed-source record under group filter succeeds for Sales Manager
		mgr_exp = mkt_rpc.assign_by_source(
			assignment_mode="explicit_user",
			target_user="staff.a@crm.vn",
			work_items=[north_wis_fb[0]],
			source="Facebook Ads",
			source_group="facebook_ads",
			source_detail="Facebook Ads",
			reason="M3-01 Sales Manager giao nguồn chi tiết khi lọc theo nhóm",
		)
		self.assertEqual(mgr_exp["total_matched"], 1)
		self.assertEqual(mgr_exp["assigned_count"], 1)
		self.assertEqual(self.h.get_value("CSKH Work Item", north_wis_fb[0], "assigned_to"), "staff.a@crm.vn")

		# Duplicate assignment guard: re-assigning the already-assigned record under `queued` assigns 0 & never duplicates claim/history!
		dup_res = mkt_rpc.assign_by_source(
			assignment_mode="explicit_user",
			target_user="staff.b@crm.vn",
			work_items=[north_wis_fb[0]],
			record_type="queued",
			source="facebook_ads",
		)
		self.assertEqual(dup_res["total_matched"], 0)
		self.assertEqual(dup_res["assigned_count"], 0)
		self.assertEqual(self.h.get_value("CSKH Work Item", north_wis_fb[0], "assigned_to"), "staff.a@crm.vn")
		self.assertEqual(
			self.h.sql(
				"SELECT COUNT(*) FROM `tabCSKH Assignment History` WHERE `work_item` = %s AND `action` = 'assign'",
				(north_wis_fb[0],),
			)[0][0],
			1,
		)

		# Remaining detailed-source record in Team North under group filter assigns cleanly
		mgr_grp_rem = mkt_rpc.assign_by_source(
			assignment_mode="explicit_user",
			target_user="staff.b@crm.vn",
			source="Facebook Ads",
			source_group="facebook_ads",
			source_detail="Facebook Ads",
		)
		self.assertEqual(mgr_grp_rem["assigned_count"], 1)
		self.assertEqual(self.h.get_value("CSKH Work Item", north_wis_fb[1], "assigned_to"), "staff.b@crm.vn")
		self.assertEqual(mkt_rpc.list_assignable_records(source="facebook_ads")["total"], 0)

		# 3. Admin assigns remaining 2 detailed-source records while filtering by group (`Facebook Ads`)
		self._as_user("admin@crm.vn")
		adm_grp_res = mkt_rpc.assign_by_source(
			assignment_mode="round_robin",
			assignment_targets=["staff.a@crm.vn", "staff.other@crm.vn"],
			source="Facebook Ads",
			source_group="facebook_ads",
			source_detail="Facebook Ads",
		)
		self.assertEqual(adm_grp_res["total_matched"], 2)
		self.assertEqual(adm_grp_res["assigned_count"], 2)
		self.assertEqual(adm_grp_res["per_user_counts"], {"staff.a@crm.vn": 1, "staff.other@crm.vn": 1})
		self.assertEqual(mkt_rpc.list_assignable_records(source="facebook_ads")["total"], 0)

	def test_m4_01_run_history_campaign_free_manager_scope_total_matched_legacy_compat_and_bod_redaction(
		self,
	) -> None:
		"""M4-01: Sales Manager sees own-team campaign-free runs, `total_matched` & legacy runs reconcile, BOD hides IDs & emails across new and legacy APIs."""
		from crm_cskh.api import distribution as distribution_api
		from crm_cskh.api import run_history as run_history_api

		self.h.conn.execute("DELETE FROM `tabCSKH Campaign`")
		# Seed Team South manager (`mgr.south@crm.vn`) in `CRM Sales Hierarchy` above `NODE-OTHER`
		self.h.roles_by_user["mgr.south@crm.vn"] = {"Sales Manager", "Sales User"}
		self.h.make_doc(
			{"doctype": "User", "name": "mgr.south@crm.vn", "full_name": "Quản lý Miền Nam", "enabled": 1}
		).insert()
		for rname in ("Sales Manager", "Sales User"):
			self.h.make_doc(
				{"doctype": "Has Role", "parent": "mgr.south@crm.vn", "parenttype": "User", "role": rname}
			).insert()
		self.h.conn.execute("UPDATE `tabCRM Sales Hierarchy` SET `rgt` = 12 WHERE `name` = 'NODE-ROOT'")
		self.h.conn.execute(
			"UPDATE `tabCRM Sales Hierarchy` SET `lft` = 9, `rgt` = 10 WHERE `name` = 'NODE-OTHER'"
		)
		self.h.make_doc(
			{
				"doctype": "CRM Sales Hierarchy",
				"name": "NODE-MGR-S",
				"user": "mgr.south@crm.vn",
				"lft": 8,
				"rgt": 11,
				"enabled": 1,
			}
		).insert()

		self._as_user("admin@crm.vn")
		mkt_rpc.create_lead_source(source_name="Fanpage Miền Bắc M4", source_group="facebook_ads")
		mkt_rpc.create_lead_source(source_name="Fanpage Miền Nam M4", source_group="facebook_ads")

		# 1. Team North Manager runs a campaign-free assignment (`total_matched = 3`)
		self._as_user("mgr.north@crm.vn")
		n_csv = (
			"Họ tên,Số điện thoại\n"
			"NLĐ M4 Bắc 1,0919600001\nNLĐ M4 Bắc 2,0919600002\nNLĐ M4 Bắc 3,0919600003\n"
		).encode()
		up_n = mkt_rpc.upload_marketing_import_file(
			file_name="m4_north.csv",
			content_base64=__import__("base64").b64encode(n_csv).decode("ascii"),
		)
		prev_n = mkt_rpc.preview_marketing_import(
			file_name=up_n["file_id"],
			mapping={"full_name": "Họ tên", "phone": "Số điện thoại"},
			source_detail="Fanpage Miền Bắc M4",
			assignment_mode="unassigned_pool",
		)
		mkt_rpc.confirm_marketing_import(batch_id=prev_n["batch_id"])
		north_run = mkt_rpc.assign_by_source(
			assignment_mode="round_robin",
			assignment_targets=["staff.a@crm.vn", "staff.b@crm.vn"],
			import_batch=prev_n["batch_id"],
		)
		north_run_id = str(north_run["run_id"])
		self.assertEqual(north_run["total_matched"], 3)

		# 2. Team South Manager runs a separate campaign-free assignment (`total_matched = 2`)
		self._as_user("mgr.south@crm.vn")
		s_csv = "Họ tên,Số điện thoại\nNLĐ M4 Nam 1,0919600011\nNLĐ M4 Nam 2,0919600012\n".encode()
		up_s = mkt_rpc.upload_marketing_import_file(
			file_name="m4_south.csv",
			content_base64=__import__("base64").b64encode(s_csv).decode("ascii"),
		)
		prev_s = mkt_rpc.preview_marketing_import(
			file_name=up_s["file_id"],
			mapping={"full_name": "Họ tên", "phone": "Số điện thoại"},
			source_detail="Fanpage Miền Nam M4",
			assignment_mode="unassigned_pool",
		)
		mkt_rpc.confirm_marketing_import(batch_id=prev_s["batch_id"])
		south_run = mkt_rpc.assign_by_source(
			assignment_mode="explicit_user",
			target_user="staff.other@crm.vn",
			import_batch=prev_s["batch_id"],
		)
		south_run_id = str(south_run["run_id"])

		# 3. Seed a legacy shared-campaign distribution run with legacy `eligible_count`/`assigned`/`created`/`errors`/`skipped`
		self._as_user("admin@crm.vn")
		legacy_camp = self.h.make_doc(
			{
				"doctype": "CSKH Campaign",
				"code": "CAMP-M4-LEGACY",
				"title": "Chiến dịch lịch sử M4",
				"status": "Active",
				"target_workdays": 8,
				"team_scope": None,
			}
		).insert()
		legacy_run = self.h.make_doc(
			{
				"doctype": "CSKH Distribution Run",
				"campaign": legacy_camp.name,
				"status": "completed_with_errors",
				"rule_version": 2,
				"idempotency_key": "m4-legacy-idem-secret",
				"selection_fingerprint": "m4-legacy-fp-secret",
				"progress": 4,
				"preview_json": json.dumps(
					{
						"eligible_count": 4,
						"excluded_count": 1,
						"targets": [
							{"user": "staff.a@crm.vn", "weight": 50, "planned": 2},
							{"user": "staff.other@crm.vn", "weight": 50, "planned": 2},
						],
						"simulated": {"staff.a@crm.vn": 2, "staff.other@crm.vn": 2},
						"excluded_assignees": [{"user": "staff.b@crm.vn", "reason": "capacity_full"}],
					}
				),
				"actual_json": json.dumps(
					{
						"total": 4,
						"created": 3,
						"errors": 1,
						"assigned": {"staff.a@crm.vn": 2, "staff.other@crm.vn": 1},
						"skipped": [{"lead": "LEAD-M4-SKIP-SECRET", "reason": "capacity_full"}],
					}
				),
			}
		).insert()
		legacy_run_id = str(legacy_run.name)

		# 4. Sales Manager (`mgr.north@crm.vn`) sees own-team campaign-free run + scoped legacy run, NEVER Team South's run!
		self._as_user("mgr.north@crm.vn")
		mgr_src_runs = mkt_rpc.list_source_assignment_runs()
		mgr_src_ids = {r["run_id"] for r in mgr_src_runs["items"]}
		self.assertIn(north_run_id, mgr_src_ids)
		self.assertNotIn(south_run_id, mgr_src_ids)

		mgr_legacy_runs = run_history_api.runs()
		mgr_by_id = {r["run_id"]: r for r in mgr_legacy_runs["items"]}
		self.assertIn(north_run_id, mgr_by_id)
		self.assertNotIn(south_run_id, mgr_by_id)
		self.assertIn(legacy_run_id, mgr_by_id)
		# Verify `total_matched` & counts on campaign-free run in legacy `run_history.runs`
		mgr_cf_row = mgr_by_id[north_run_id]
		self.assertIsNone(mgr_cf_row["campaign"])
		self.assertEqual(mgr_cf_row["total"], 3)
		self.assertEqual(mgr_cf_row["total_matched"], 3)
		self.assertEqual(mgr_cf_row["created"], 3)
		self.assertEqual(mgr_cf_row["assigned"], {"staff.a@crm.vn": 2, "staff.b@crm.vn": 1})
		# Verify legacy shared-campaign run preserves team-scoped counts & excludes `staff.other`
		mgr_leg_row = mgr_by_id[legacy_run_id]
		self.assertEqual(mgr_leg_row["assigned"], {"staff.a@crm.vn": 2})
		self.assertEqual(mgr_leg_row["created"], 2)
		self.assertNotIn("staff.other@crm.vn", json.dumps(mgr_legacy_runs, ensure_ascii=False, default=str))

		# 5. Admin sees BOTH new (`total_matched = 3`) & legacy (`total = 4, created = 3, errors = 1`) accurately across all APIs
		self._as_user("admin@crm.vn")
		adm_hist = run_history_api.runs()
		adm_by_id = {r["run_id"]: r for r in adm_hist["items"]}
		self.assertEqual(adm_by_id[north_run_id]["total"], 3)
		self.assertEqual(adm_by_id[north_run_id]["total_matched"], 3)
		self.assertEqual(adm_by_id[north_run_id]["created"], 3)
		self.assertEqual(adm_by_id[legacy_run_id]["total"], 4)
		self.assertEqual(adm_by_id[legacy_run_id]["created"], 3)
		self.assertEqual(adm_by_id[legacy_run_id]["errors"], 1)
		adm_get_new = distribution_api.get_run(run_id=north_run_id)
		self.assertEqual(adm_get_new["total"], 3)
		self.assertEqual(adm_get_new["total_matched"], 3)
		self.assertEqual(adm_get_new["created"], 3)

		# 6. BOD receives exact aggregate counts with ALL identifiers & assignee emails hidden across ALL THREE history APIs!
		self._as_user("bod@crm.vn")
		bod_new_runs = mkt_rpc.list_source_assignment_runs()
		bod_legacy_runs = run_history_api.runs()
		bod_get_new = distribution_api.get_run(run_id=north_run_id)
		bod_get_leg = distribution_api.get_run(run_id=legacy_run_id)

		self.assertFalse(bod_new_runs["allow_pii"])
		self.assertTrue(bod_new_runs["pii_redacted"])
		self.assertFalse(bod_legacy_runs["allow_pii"])
		self.assertTrue(bod_legacy_runs["pii_redacted"])
		self.assertEqual(bod_get_new["total"], 3)
		self.assertEqual(bod_get_new["total_matched"], 3)
		self.assertEqual(bod_get_new["created"], 3)
		self.assertEqual(bod_get_new["assigned"], {})
		self.assertEqual(bod_get_leg["total"], 4)
		self.assertEqual(bod_get_leg["created"], 3)
		self.assertEqual(bod_get_leg["errors"], 1)
		self.assertEqual(bod_get_leg["assigned"], {})
		self.assertEqual(bod_get_leg["skipped"], [])
		self.assertEqual(bod_get_leg["excluded_assignees"], [])

		for item in (*bod_new_runs["items"], *bod_legacy_runs["items"]):
			self.assertIsNone(item.get("run_id"))
			self.assertIsNone(item.get("import_batch"))
			self.assertIsNone(item.get("campaign"))
		for item in bod_legacy_runs["items"]:
			self.assertIsNone(item.get("idempotency_key"))
			self.assertIsNone(item.get("selection_fingerprint"))
			self.assertEqual(item.get("assigned"), {})
			self.assertEqual(item.get("active_owned"), {})
			self.assertEqual(item.get("skipped"), [])
			self.assertEqual(item["preview"]["targets"], [])
			self.assertEqual(item["preview"]["simulated"], {})
			self.assertEqual(item["preview"]["excluded_assignees"], [])

		bod_all_dump = json.dumps(
			{
				"new_runs": bod_new_runs,
				"legacy_runs": bod_legacy_runs,
				"get_new": bod_get_new,
				"get_leg": bod_get_leg,
			},
			ensure_ascii=False,
			default=str,
		)
		for secret_tok in (
			north_run_id,
			south_run_id,
			legacy_run_id,
			prev_n["batch_id"],
			prev_s["batch_id"],
			"m4-legacy-idem-secret",
			"m4-legacy-fp-secret",
			"LEAD-M4-SKIP-SECRET",
			"staff.a@crm.vn",
			"staff.b@crm.vn",
			"staff.other@crm.vn",
			"mgr.north@crm.vn",
			"mgr.south@crm.vn",
			"@crm.vn",
		):
			self.assertNotIn(secret_tok, bod_all_dump)

	def test_m4_02_and_m4_03_excel_theo_nguon_detail_breakdown_and_role_payload_reconciliation(
		self,
	) -> None:
		"""M4-02/M4-03: Excel `Theo_Nguon` includes detailed source breakdown, Overview-Drilldown-Excel reconcile per role, and BOD individual rows strip IDs/emails."""
		self.h.conn.execute("DELETE FROM `tabCSKH Campaign`")
		self._as_user("admin@crm.vn")
		mkt_rpc.create_lead_source(source_name="Fanpage Bắc Ninh M4", source_group="facebook_ads")
		mkt_rpc.create_lead_source(source_name="Hội chợ VSIP M4", source_group="facebook_ads")
		mkt_rpc.create_lead_source(source_name="Sự kiện KCN Nam M4", source_group="facebook_ads")

		# Seed 3 workers across Team North (`staff.a`, `staff.b`) & Team South (`staff.other`)
		seeded = [
			(
				"staff.a@crm.vn",
				"0919700001",
				"NLĐ Bắc Fanpage",
				"Fanpage Bắc Ninh M4",
				"Canon Bắc Ninh",
				"CTV-B1",
			),
			(
				"staff.b@crm.vn",
				"0919700002",
				"NLĐ Bắc VSIP",
				"Hội chợ VSIP M4",
				"Foxconn Bắc Giang",
				"CTV-B2",
			),
			(
				"staff.other@crm.vn",
				"0919700003",
				"NLĐ Nam Sự Kiện",
				"Sự kiện KCN Nam M4",
				"Samsung Thái Nguyên",
				"CTV-N1",
			),
		]
		for staff_u, phone, fname, src_det, factory, ref_code in seeded:
			self._as_user(staff_u)
			w = worker_intake.add_self_sourced_worker(
				phone=phone,
				full_name=fname,
				source_detail=src_det,
				target_factory=factory,
				actor=staff_u,
			)
			self.h.set_value("CSKH Work Item", w["work_item"], "referrer", ref_code, update_modified=False)
			mkt_rpc.schedule_interview(
				work_item=w["work_item"],
				scheduled_at="2026-11-06 09:00:00",
				receiving_company=factory,
				industrial_zone="KCN Quế Võ",
			)
			plc = mkt_rpc.confirm_actual_placement(
				work_item=w["work_item"],
				actual_start_date="2026-11-07",
				receiving_company=factory,
				industrial_zone="KCN Quế Võ",
				idempotency_key=f"m402-plc-{phone}",
			)
			mkt_rpc.record_workday_confirmation(
				placement=plc["placement_id"],
				check_date="2026-11-16",
				confirmed_days=8,
				employment_status="working",
				source_type="factory_attendance_list",
				basis_note="Đủ 8 công M4-02",
				idempotency_key=f"m402-wd-{phone}",
			)

		common_dates = {
			"date_from": "2026-11-01",
			"date_to": "2026-11-20",
			"as_of": "2026-11-20 12:00:00",
		}

		# 1. Legacy/mixed caller passing manual detailed source in `cycle_source_group` MUST NOT collapse to `'other'`
		self._as_user("admin@crm.vn")
		ov_compat = mkt_rpc.get_cskh_overview(
			source="Hội chợ VSIP M4",
			source_mode="cycle",
			cycle_source_group="Hội chợ VSIP M4",
			**common_dates,
		)
		self.assertEqual(ov_compat["summary_cards"]["cycles_opened_in_period"]["value"], 1)
		self.assertEqual(ov_compat["filter_echo"]["cycle_source_detail"], "Hội chợ VSIP M4")
		self.assertIsNone(ov_compat["filter_echo"]["cycle_source_group"])

		# 2. Verify Overview - Drilldown - Excel `Theo_Nguon` 1:1 reconciliation across ALL 4 roles
		role_expectations = [
			("admin@crm.vn", {"Fanpage Bắc Ninh M4", "Hội chợ VSIP M4", "Sự kiện KCN Nam M4"}, 3),
			("mgr.north@crm.vn", {"Fanpage Bắc Ninh M4", "Hội chợ VSIP M4"}, 2),
			("staff.a@crm.vn", {"Fanpage Bắc Ninh M4"}, 1),
			("bod@crm.vn", {"Fanpage Bắc Ninh M4", "Hội chợ VSIP M4", "Sự kiện KCN Nam M4"}, 3),
		]
		with tempfile.TemporaryDirectory() as tmpdir:
			os.makedirs(os.path.join(tmpdir, "private", "files"), exist_ok=True)
			with mock.patch.object(
				frappe, "get_site_path", side_effect=lambda *parts: os.path.join(tmpdir, *parts), create=True
			):
				for actor_u, expected_details, expected_total in role_expectations:
					self._as_user(actor_u)
					ov = mkt_rpc.get_cskh_overview(source="facebook_ads", **common_dates)
					dd_cyc = mkt_rpc.get_marketing_drilldown(
						metric_key="cycles_opened_in_period", source="facebook_ads", **common_dates
					)
					dd_plc = mkt_rpc.get_marketing_drilldown(
						metric_key="new_placements_in_period", source="facebook_ads", **common_dates
					)
					self.assertEqual(ov["summary_cards"]["cycles_opened_in_period"]["value"], expected_total)
					self.assertEqual(ov["summary_cards"]["new_placements_in_period"]["value"], expected_total)
					self.assertEqual(dd_cyc["total"], expected_total)
					self.assertEqual(dd_plc["total"], expected_total)

					exp_ov = mkt_rpc.export_marketing_excel(
						export_target="overview_per_cskh",
						source="facebook_ads",
						**common_dates,
					)
					dl_ov = mkt_rpc.download_marketing_export(job_id=exp_ov["job_id"])
					wb_ov = openpyxl.load_workbook(io.BytesIO(dl_ov["content"]))
					ws_src = wb_ov["Theo_Nguon"]
					src_rows = list(ws_src.iter_rows(min_row=2, values_only=True))
					grp_rows = [r for r in src_rows if r[0] == "Nhóm nguồn"]
					det_rows = [r for r in src_rows if r[0] == "Nguồn chi tiết"]
					self.assertEqual(len(grp_rows), 1)
					self.assertEqual({str(r[3]) for r in det_rows}, expected_details)
					self.assertEqual(sum(int(r[4] or 0) for r in grp_rows), expected_total)
					self.assertEqual(sum(int(r[4] or 0) for r in det_rows), expected_total)
					self.assertEqual(sum(int(r[5] or 0) for r in det_rows), expected_total)
					self.assertEqual(sum(int(r[6] or 0) for r in det_rows), expected_total)
					self.assertEqual(sum(int(r[7] or 0) for r in det_rows), expected_total)

					# For BOD, verify individual drilldown JSON, overview feed rows & Drilldown Excel strip ALL IDs, CTV & owner emails
					if actor_u == "bod@crm.vn":
						self.assertFalse(ov["allow_pii"])
						for row_b in (
							*ov["upcoming_interviews"],
							*ov["workday_monitoring_list"],
							*ov["recent_contact_logs"],
							*dd_cyc["items"],
							*dd_plc["items"],
						):
							for hidden_k in (
								"worker_code",
								"lead",
								"work_item",
								"worker_name",
								"primary_phone",
								"campaign",
								"referrer",
								"current_owner",
								"assigned_to",
								"owner_at_placement",
								"attributed_user",
							):
								self.assertIsNone(row_b.get(hidden_k), f"BOD row leaked {hidden_k}")
						dd_dump = json.dumps(dd_cyc, ensure_ascii=False, default=str)
						for bad_tok in (
							"staff.a@crm.vn",
							"staff.b@crm.vn",
							"staff.other@crm.vn",
							"CTV-B1",
							"CTV-B2",
							"CTV-N1",
							"NLĐ Bắc",
							"0919700001",
							"WKR-",
						):
							self.assertNotIn(bad_tok, dd_dump)

						exp_dd_bod = mkt_rpc.export_marketing_excel(
							export_target="drilldown",
							metric_key="new_placements_in_period",
							source="facebook_ads",
							**common_dates,
						)
						dl_dd_bod = mkt_rpc.download_marketing_export(job_id=exp_dd_bod["job_id"])
						wb_dd_bod = openpyxl.load_workbook(io.BytesIO(dl_dd_bod["content"]))
						bod_dd_rows = list(
							wb_dd_bod["Danh_Sach_Chi_Tiet"].iter_rows(min_row=2, values_only=True)
						)
						self.assertEqual(len(bod_dd_rows), 3)
						bod_dd_text = " ".join(str(c or "") for r in bod_dd_rows for c in r)
						for bad_tok in (
							"staff.a@crm.vn",
							"staff.b@crm.vn",
							"staff.other@crm.vn",
							"CTV-B1",
							"NLĐ Bắc",
							"0919700001",
							"WKR-",
							"None",
						):
							self.assertNotIn(bad_tok, bod_dd_text)

	def test_defect_m4_03_residual_bod_anonymous_staff_api_excel_filter_and_distribution_parity(
		self,
	) -> None:
		"""DEFECT-M4-03-RESIDUAL: Backend BOD anonymization across Overview, Cohort, Drilldown, dashboard.distribution & XLSX (`Tong_Quan_CSKH`, `Cohort_Giu_Chan_7Ngay`) with consistent filterable codes."""
		import io
		import re

		import openpyxl

		from crm_cskh.api import dashboard as dashboard_api
		from crm_cskh.api import marketing_crm as mkt_rpc
		from crm_cskh.services import bod_anonymizer, worker_intake

		# Ensure distinct real full names for staff and mark `NODE-MGR-N` as a team group node
		self.h.set_value("User", "staff.a@crm.vn", "full_name", "Nguyễn Thị Ánh CSKH")
		self.h.set_value("User", "staff.b@crm.vn", "full_name", "Trần Văn Bình CSKH")
		self.h.set_value("User", "staff.other@crm.vn", "full_name", "Lê Văn Cường Nam")
		self.h.conn.execute(
			"UPDATE `tabCRM Sales Hierarchy` SET `is_group` = 1, `full_name` = 'Đội Miền Bắc' WHERE `name` = 'NODE-MGR-N'"
		)

		self.h.now = datetime(2026, 12, 10, 9, 0, 0)
		self._as_user("admin@crm.vn")
		mkt_rpc.create_lead_source(source_name="Fanpage KCN BOD", source_group="facebook_ads")

		# Create a legacy campaign rule for `staff.a@crm.vn` (to verify weight/capacity preservation in `dashboard.distribution`)
		self.h.make_doc(
			{
				"doctype": "CSKH Campaign",
				"name": "CAMP-BOD-ANON",
				"code": "CAMP-BOD-ANON",
				"title": "Chiến dịch Kiểm định BOD",
				"status": "Active",
				"target_workdays": 8,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Assignment Rule",
				"name": "RULE-BOD-A",
				"campaign": "CAMP-BOD-ANON",
				"user": "staff.a@crm.vn",
				"weight": 60,
				"capacity_limit": 20,
				"enabled": 1,
				"version": 1,
			}
		).insert()

		# Seed 3 workers across 2 teams: 2 for `staff.a@crm.vn` (1 campaign-bound + 1 campaign-free) and 1 for `staff.other@crm.vn`
		seeded_meta = [
			("staff.a@crm.vn", "0919800001", "NLĐ Ánh Một", "CTV-ANON-A", "CAMP-BOD-ANON", 8),
			("staff.a@crm.vn", "0919800002", "NLĐ Ánh Hai", "CTV-ANON-A2", None, 4),
			("staff.other@crm.vn", "0919800003", "NLĐ Cường Một", "CTV-ANON-C", None, 8),
		]
		for owner_u, phone, wname, ref_code, camp_id, days in seeded_meta:
			self._as_user(owner_u)
			add_r = worker_intake.add_self_sourced_worker(
				phone=phone,
				full_name=wname,
				source_group="facebook_ads",
				source_detail="Fanpage KCN BOD",
				campaign=camp_id,
				target_factory="Canon Quế Võ",
				target_industrial_zone="KCN Quế Võ",
				actor=owner_u,
			)
			wi_id = add_r["work_item"]
			self.h.set_value("CSKH Work Item", wi_id, "referrer", ref_code)
			plc_r = mkt_rpc.confirm_actual_placement(
				work_item=wi_id,
				actual_start_date="2026-12-01",
				receiving_company="Canon Quế Võ",
				industrial_zone="KCN Quế Võ",
				idempotency_key=f"bod-anon-plc-{phone}",
			)
			mkt_rpc.record_workday_confirmation(
				placement=plc_r["placement_id"],
				check_date="2026-12-09",
				confirmed_days=days,
				employment_status="working",
				source_type="attendance_sheet",
				basis_note="Đối soát bảng công kiểm định BOD",
				idempotency_key=f"bod-anon-wd-{phone}",
			)

		common_dates = {
			"date_from": "2026-12-01",
			"date_to": "2026-12-31",
			"as_of": "2026-12-10 12:00:00",
		}
		anon_a = bod_anonymizer.anonymize_staff_user("staff.a@crm.vn")
		anon_other = bod_anonymizer.anonymize_staff_user("staff.other@crm.vn")
		self.assertRegex(anon_a, r"^CSKH-[0-9A-F]{8}$")
		self.assertRegex(anon_other, r"^CSKH-[0-9A-F]{8}$")
		self.assertNotEqual(anon_a, anon_other)

		forbidden_pii_tokens = (
			"staff.a@crm.vn",
			"staff.b@crm.vn",
			"staff.other@crm.vn",
			"mgr.north@crm.vn",
			"admin@crm.vn",
			"Nguyễn Thị Ánh CSKH",
			"Trần Văn Bình CSKH",
			"Lê Văn Cường Nam",
			"CTV-ANON-A",
			"CTV-ANON-A2",
			"CTV-ANON-C",
			"NLĐ Ánh Một",
			"NLĐ Ánh Hai",
			"NLĐ Cường Một",
			"0919800001",
			"0919800002",
			"0919800003",
			"@",
		)

		# 1. BOD calls `get_cskh_overview`, `get_placement_cohort_report`, and `dashboard.distribution`
		self._as_user("bod@crm.vn")
		ov_bod = mkt_rpc.get_cskh_overview(**common_dates)
		coh_bod = mkt_rpc.get_placement_cohort_report(**common_dates)
		dist_bod = dashboard_api.distribution()

		self.assertFalse(ov_bod["allow_pii"])
		self.assertTrue(ov_bod["pii_redacted"])
		self.assertFalse(coh_bod["allow_pii"])
		self.assertTrue(coh_bod["pii_redacted"])
		self.assertFalse(dist_bod["allow_pii"])
		self.assertTrue(dist_bod["pii_redacted"])
		self.assertEqual(ov_bod["filter_options"]["referrers"], [])

		# Zero raw emails / real names / CTVs / worker PII anywhere in API JSON responses
		for label, payload in (
			("get_cskh_overview", ov_bod),
			("get_placement_cohort_report", coh_bod),
			("dashboard.distribution", dist_bod),
		):
			dumped = json.dumps(payload, ensure_ascii=False, default=str)
			for tok in forbidden_pii_tokens:
				self.assertNotIn(tok, dumped, f"BOD {label} leaked forbidden token '{tok}'")

		# Consistent anonymous codes across `per_cskh_rows`, `filter_options.staff`, `per_cskh_cohort_rows`, `dashboard.distribution.per_user`
		ov_staff_map = {r["staff"]: r for r in ov_bod["per_cskh_rows"]}
		opt_staff_map = {s["user"]: s for s in ov_bod["filter_options"]["staff"]}
		coh_staff_map = {r["owner_at_placement"]: r for r in coh_bod["per_cskh_cohort_rows"]}
		dist_staff_map = {r["user"]: r for r in dist_bod["per_user"]}

		self.assertEqual(set(ov_staff_map.keys()), {anon_a, anon_other})
		self.assertTrue({anon_a, anon_other}.issubset(set(opt_staff_map.keys())))
		self.assertEqual(set(coh_staff_map.keys()), {anon_a, anon_other})
		self.assertEqual(set(dist_staff_map.keys()), {anon_a, anon_other})

		# Verify numeric metrics, labels & capacity preserved accurately under anonymous codes
		self.assertEqual(ov_staff_map[anon_a]["staff_user"], anon_a)
		self.assertEqual(ov_staff_map[anon_a]["staff_name"], f"Nhân sự {anon_a}")
		self.assertTrue(ov_staff_map[anon_a]["is_anonymized"])
		self.assertEqual(ov_staff_map[anon_a]["cycles_opened_in_period"], 2)
		self.assertEqual(ov_staff_map[anon_a]["new_placements_in_period"], 2)
		self.assertEqual(ov_staff_map[anon_a]["milestones_confirmed_in_period"], 1)
		self.assertEqual(ov_staff_map[anon_other]["cycles_opened_in_period"], 1)
		self.assertEqual(ov_staff_map[anon_other]["milestones_confirmed_in_period"], 1)

		self.assertEqual(opt_staff_map[anon_a]["full_name"], f"Nhân sự {anon_a}")
		self.assertTrue(opt_staff_map[anon_a]["is_anonymized"])

		self.assertEqual(coh_staff_map[anon_a]["staff_name"], f"Nhân sự {anon_a}")
		self.assertEqual((coh_staff_map[anon_a]["N"], coh_staff_map[anon_a]["A"]), (2, 1))
		self.assertEqual((coh_staff_map[anon_other]["N"], coh_staff_map[anon_other]["A"]), (1, 1))

		self.assertEqual(dist_staff_map[anon_a]["display_name"], f"Nhân sự {anon_a}")
		self.assertTrue(dist_staff_map[anon_a]["is_anonymized"])
		self.assertEqual(dist_staff_map[anon_a]["current_total"], 2)
		self.assertEqual(dist_staff_map[anon_a]["weight"], 60)
		self.assertEqual(dist_staff_map[anon_other]["current_total"], 1)
		self.assertEqual(dist_bod["cards"]["assigned_work_items"], 3)

		# 2. BOD exports `overview_per_cskh` (`Tong_Quan_CSKH`) & `placement_cohort` (`Cohort_Giu_Chan_7Ngay`) -> exact API == XLSX parity & 0 leaks
		exp_ov_bod = mkt_rpc.export_marketing_excel(export_target="overview_per_cskh", **common_dates)
		dl_ov_bod = mkt_rpc.download_marketing_export(job_id=exp_ov_bod["job_id"])
		wb_ov_bod = openpyxl.load_workbook(io.BytesIO(dl_ov_bod["content"]))
		tq_rows = list(wb_ov_bod["Tong_Quan_CSKH"].iter_rows(min_row=2, values_only=True))
		self.assertEqual(len(tq_rows), 2)
		tq_by_code = {str(r[0]): r for r in tq_rows}
		self.assertEqual(set(tq_by_code.keys()), {anon_a, anon_other})
		self.assertEqual(str(tq_by_code[anon_a][1]), f"Nhân sự {anon_a}")
		self.assertEqual(int(tq_by_code[anon_a][5]), 2)  # cycles_opened_in_period
		self.assertEqual(int(tq_by_code[anon_a][11]), 2)  # new_placements_in_period
		self.assertEqual(int(tq_by_code[anon_a][14]), 1)  # milestones_confirmed_in_period

		exp_coh_bod = mkt_rpc.export_marketing_excel(export_target="placement_cohort", **common_dates)
		dl_coh_bod = mkt_rpc.download_marketing_export(job_id=exp_coh_bod["job_id"])
		wb_coh_bod = openpyxl.load_workbook(io.BytesIO(dl_coh_bod["content"]))
		cg_rows = list(wb_coh_bod["Cohort_Giu_Chan_7Ngay"].iter_rows(min_row=2, values_only=True))
		self.assertEqual(len(cg_rows), 2)
		cg_by_code = {str(r[0]): r for r in cg_rows}
		self.assertEqual(set(cg_by_code.keys()), {anon_a, anon_other})
		self.assertEqual(str(cg_by_code[anon_a][1]), f"Nhân sự {anon_a}")
		self.assertEqual((int(cg_by_code[anon_a][2]), int(cg_by_code[anon_a][3])), (2, 1))
		self.assertEqual((int(cg_by_code[anon_other][2]), int(cg_by_code[anon_other][3])), (1, 1))

		for wb_label, wb_obj in (("Tong_Quan_CSKH", wb_ov_bod), ("Cohort_Giu_Chan_7Ngay", wb_coh_bod)):
			all_cells_text = " ".join(
				str(c or "")
				for sheet in wb_obj.worksheets
				for row in sheet.iter_rows(values_only=True)
				for c in row
			)
			for tok in forbidden_pii_tokens:
				self.assertNotIn(tok, all_cells_text, f"BOD XLSX {wb_label} leaked '{tok}'")
			for r_code in (anon_a, anon_other):
				self.assertIn(r_code, all_cells_text)

		# 3. BOD filters by anonymous staff code (`staff=anon_a` / `staff_row=anon_a`) across Overview, Cohort, Drilldown & XLSX!
		ov_filt = mkt_rpc.get_cskh_overview(staff=anon_a, **common_dates)
		self.assertEqual(ov_filt["filter_echo"]["staff"], anon_a)
		self.assertEqual(ov_filt["summary_cards"]["cycles_opened_in_period"]["value"], 2)
		self.assertEqual([r["staff"] for r in ov_filt["per_cskh_rows"]], [anon_a])
		# Dropdown still exposes both anonymous staff codes so BOD can switch filters directly
		self.assertTrue(
			{anon_a, anon_other}.issubset({s["user"] for s in ov_filt["filter_options"]["staff"]})
		)

		coh_filt = mkt_rpc.get_placement_cohort_report(staff=anon_a, **common_dates)
		self.assertEqual(coh_filt["filter_echo"]["staff"], anon_a)
		self.assertEqual(coh_filt["cohort_totals"]["N"], 2)
		self.assertEqual([r["owner_at_placement"] for r in coh_filt["per_cskh_cohort_rows"]], [anon_a])

		dd_filt = mkt_rpc.get_marketing_drilldown(
			metric_key="cycles_opened_in_period", staff_row=anon_a, **common_dates
		)
		self.assertEqual(dd_filt["staff_row"], anon_a)
		self.assertEqual(dd_filt["total"], 2)
		self.assertNotIn("@", json.dumps(dd_filt, ensure_ascii=False, default=str))

		# Team + staff intersection works cleanly for BOD (`NODE-MGR-N` contains `staff.a`, NOT `staff.other`)
		ov_team_hit = mkt_rpc.get_cskh_overview(team="NODE-MGR-N", staff=anon_a, **common_dates)
		self.assertEqual(ov_team_hit["summary_cards"]["cycles_opened_in_period"]["value"], 2)
		ov_team_miss = mkt_rpc.get_cskh_overview(team="NODE-MGR-N", staff=anon_other, **common_dates)
		self.assertEqual(ov_team_miss["summary_cards"]["cycles_opened_in_period"]["value"], 0)
		self.assertEqual(ov_team_miss["per_cskh_rows"], [])

		# Unknown valid-format anonymous code returns clean empty result (no error)
		ov_unknown = mkt_rpc.get_cskh_overview(staff="CSKH-00000000", **common_dates)
		self.assertEqual(ov_unknown["summary_cards"]["cycles_opened_in_period"]["value"], 0)
		self.assertEqual(ov_unknown["filter_echo"]["staff"], "CSKH-00000000")

		# Filtered BOD XLSX exports & `CSKH Export Job` metadata contain ZERO raw emails
		exp_ov_filt = mkt_rpc.export_marketing_excel(
			export_target="overview_per_cskh", staff=anon_a, **common_dates
		)
		exp_coh_filt = mkt_rpc.export_marketing_excel(
			export_target="placement_cohort", staff=anon_a, **common_dates
		)
		exp_dd_filt = mkt_rpc.export_marketing_excel(
			export_target="drilldown",
			metric_key="cycles_opened_in_period",
			staff_row=anon_a,
			**common_dates,
		)
		self.assertEqual(exp_ov_filt["row_count"], 1)
		self.assertEqual(exp_coh_filt["row_count"], 1)
		self.assertEqual(exp_dd_filt["row_count"], 2)
		for job_res in (exp_ov_filt, exp_coh_filt, exp_dd_filt):
			j_scope = str(self.h.get_value("CSKH Export Job", job_res["job_id"], "scope_id") or "")
			j_payload = str(
				self.h.get_value("CSKH Export Job", job_res["job_id"], "filter_payload_json") or ""
			)
			self.assertNotIn("staff.a@crm.vn", j_scope + j_payload)
			self.assertNotIn("@", j_scope + j_payload)

		# 4. BOD probing raw staff email is rejected fail-closed (`InvalidRequest`) across all endpoints (zero oracle)
		with self.assertRaises(InvalidRequest):
			mkt_rpc.get_cskh_overview(staff="staff.a@crm.vn", **common_dates)
		with self.assertRaises(InvalidRequest):
			mkt_rpc.get_placement_cohort_report(staff="staff.a@crm.vn", **common_dates)
		with self.assertRaises(InvalidRequest):
			mkt_rpc.get_marketing_drilldown(
				metric_key="cycles_opened_in_period", staff_row="staff.a@crm.vn", **common_dates
			)
		with self.assertRaises(InvalidRequest):
			mkt_rpc.export_marketing_excel(
				export_target="overview_per_cskh", staff="staff.a@crm.vn", **common_dates
			)

		# 5. Non-BOD roles (`Admin`, `Sales Manager`, `Sales User`) preserve real staff identities & exact RBAC scopes
		self._as_user("admin@crm.vn")
		ov_adm = mkt_rpc.get_cskh_overview(**common_dates)
		dist_adm = dashboard_api.distribution()
		self.assertTrue(ov_adm["allow_pii"])
		self.assertFalse(ov_adm["pii_redacted"])
		self.assertEqual(
			{r["staff"] for r in ov_adm["per_cskh_rows"]}, {"staff.a@crm.vn", "staff.other@crm.vn"}
		)
		self.assertEqual({r["user"] for r in dist_adm["per_user"]}, {"staff.a@crm.vn", "staff.other@crm.vn"})
		self.assertTrue(all(not r["is_anonymized"] for r in ov_adm["per_cskh_rows"]))

		self._as_user("mgr.north@crm.vn")
		ov_mgr = mkt_rpc.get_cskh_overview(**common_dates)
		dist_mgr = dashboard_api.distribution()
		self.assertEqual({r["staff"] for r in ov_mgr["per_cskh_rows"]}, {"staff.a@crm.vn"})
		self.assertEqual({r["user"] for r in dist_mgr["per_user"]}, {"staff.a@crm.vn"})
		self.assertTrue(re.match(r".+@.+", ov_mgr["per_cskh_rows"][0]["staff"]))

		self._as_user("staff.a@crm.vn")
		ov_staff = mkt_rpc.get_cskh_overview(**common_dates)
		self.assertEqual({r["staff"] for r in ov_staff["per_cskh_rows"]}, {"staff.a@crm.vn"})
		with self.assertRaises(Forbidden):
			mkt_rpc.get_cskh_overview(staff="staff.other@crm.vn", **common_dates)

	def test_m4_03_residual_b1_b2_b3_b4_bod_anonymization_csv_and_4role_rbac(self) -> None:
		"""M4-03-RESIDUAL-B1..B4:
		- B1: `workflow.progress_summary` uses `bod_anonymizer` matching Overview 1:1 & redacts `team` for BOD.
		- B2/B3: `worker_intake.acceptance_board` & `export_acceptance_csv` share exact anonymized data for BOD.
		- B4: `campaigns.rules` revokes BOD at server (403 Forbidden) while preserving Admin & scoped Sales Manager.
		- Full 4-role RBAC regression (`Admin`, `BOD`, `Sales Manager`, `Sales User`) + `Guest`.
		"""
		import csv as _csv
		import io as _io
		import re

		from crm_cskh.api import campaigns as campaigns_api
		from crm_cskh.api import worker_intake as worker_intake_api
		from crm_cskh.api import workflow as workflow_api
		from crm_cskh.p1_permissions import campaign_has_permission
		from crm_cskh.services import bod_anonymizer

		# Ensure hierarchy names explicitly test both personal leaf node & leader node leak vectors
		self.h.conn.execute(
			"UPDATE `tabCRM Sales Hierarchy` SET `full_name` = 'Nguyễn Văn A (Staff A)' WHERE `user` = 'staff.a@crm.vn'"
		)
		self.h.conn.execute(
			"UPDATE `tabCRM Sales Hierarchy` SET `full_name` = 'Trần Thị Khác (Staff Other)' WHERE `user` = 'staff.other@crm.vn'"
		)
		self.h.conn.execute(
			"UPDATE `tabUser` SET `full_name` = 'Nguyễn Văn A' WHERE `name` = 'staff.a@crm.vn'"
		)
		self.h.conn.execute(
			"UPDATE `tabUser` SET `full_name` = 'Trần Thị Khác' WHERE `name` = 'staff.other@crm.vn'"
		)

		# Pure Sales Manager (without Sales User) for strict 4-role RBAC checks
		self.h.roles_by_user["mgr.pure@crm.vn"] = {"Sales Manager"}
		self.h.make_doc(
			{"doctype": "User", "name": "mgr.pure@crm.vn", "full_name": "Quản lý Thuần", "enabled": 1}
		).insert()

		# Seed 2 campaigns (Team North + Foreign Team B + Shared) & assignment rules for B4
		camp_north = (
			self.h.make_doc(
				{
					"doctype": "CSKH Campaign",
					"name": "CAMP-B4-NORTH",
					"code": "CAMP-B4-NORTH",
					"title": "Đơn hàng Miền Bắc",
					"status": "Active",
					"team_scope": "NODE-MGR-N",
					"rule_version": 1,
				}
			)
			.insert()
			.name
		)
		camp_other = (
			self.h.make_doc(
				{
					"doctype": "CSKH Campaign",
					"name": "CAMP-B4-OTHER",
					"code": "CAMP-B4-OTHER",
					"title": "Đơn hàng Nhóm Khác",
					"status": "Active",
					"team_scope": "NODE-OTHER",
					"rule_version": 1,
				}
			)
			.insert()
			.name
		)
		camp_shared = (
			self.h.make_doc(
				{
					"doctype": "CSKH Campaign",
					"name": "CAMP-B4-SHARED",
					"code": "CAMP-B4-SHARED",
					"title": "Đơn hàng Dùng Chung",
					"status": "Active",
					"team_scope": None,
					"rule_version": 1,
				}
			)
			.insert()
			.name
		)
		for c_name, u_name, t_node in (
			(camp_north, "staff.a@crm.vn", "NODE-MGR-N"),
			(camp_other, "staff.other@crm.vn", "NODE-OTHER"),
			(camp_shared, "staff.a@crm.vn", "NODE-MGR-N"),
			(camp_shared, "staff.other@crm.vn", "NODE-OTHER"),
		):
			self.h.make_doc(
				{
					"doctype": "CSKH Assignment Rule",
					"campaign": c_name,
					"user": u_name,
					"team": t_node,
					"weight": 50,
					"capacity_limit": 20,
					"enabled": 1,
					"version": 1,
				}
			).insert()

		# Seed workers, work items, contact attempts, follow-up task, and 7-day completion
		self._as_user("staff.a@crm.vn")
		w_a = worker_intake.add_self_sourced_worker(
			phone="0914555001",
			full_name="=SUM(1,2)",
			source_group="facebook_ads",
			source_detail="TikTok",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
			actor="staff.a@crm.vn",
		)
		wi_a = w_a["work_item"]
		lead_a = w_a["lead"]
		contact_attempt.record_attempt(
			work_item=wi_a,
			channel="phone_call",
			outcome_code="working_elsewhere",
			note="Đã trao đổi B1 với ứng viên A",
			idempotency_key="b14-att-a",
			actor="staff.a@crm.vn",
		)
		self.h.make_doc(
			{
				"doctype": "CRM Task",
				"title": "Gọi lại B1",
				"status": "Todo",
				"due_date": "2026-10-16 10:00:00",
				"assigned_to": "staff.a@crm.vn",
				"reference_doctype": "CRM Lead",
				"reference_docname": lead_a,
				"cskh_work_item": wi_a,
				"cskh_is_followup": 1,
			}
		).insert()

		# Second worker achieved >= 8 workdays milestone for `staff.a@crm.vn` (B2/B3)
		w_a2 = worker_intake.add_self_sourced_worker(
			phone="0914555002",
			full_name="=CMD|' /C calc'!A0",
			source_group="self_sourced",
			source_detail="Tự khai thác",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
			actor="staff.a@crm.vn",
		)
		wi_a2 = w_a2["work_item"]
		lead_a2 = w_a2["lead"]
		self.h.set_value(
			"CSKH Work Item",
			wi_a2,
			{
				"status": "closed",
				"worker_stage": "completed_7_days",
				"workdays_completed": 8,
				"has_gt7d_milestone": 1,
				"completed_7d_at": "2026-10-15 11:00:00",
				"owner_at_close": "staff.a@crm.vn",
				"closed_by": "staff.a@crm.vn",
				"closed_at": "2026-10-15 11:00:00",
				"assigned_to": None,
			},
			update_modified=False,
		)

		self._as_user("staff.other@crm.vn")
		w_o = worker_intake.add_self_sourced_worker(
			phone="0914555003",
			full_name="Lê Minh Đội Khác",
			source_group="facebook_ads",
			source_detail="Facebook Ads",
			target_factory="Samsung Bắc Ninh",
			target_industrial_zone="KCN Yên Phong",
			actor="staff.other@crm.vn",
		)
		wi_o = w_o["work_item"]
		lead_o = w_o["lead"]
		contact_attempt.record_attempt(
			work_item=wi_o,
			channel="zalo",
			outcome_code="no_answer",
			note="Không nghe máy đội khác",
			idempotency_key="b14-att-o",
			actor="staff.other@crm.vn",
		)
		self.h.set_value(
			"CSKH Work Item",
			wi_o,
			{
				"worker_stage": "working_care",
				"workdays_completed": 3,
				"onboard_date": "2026-10-13",
			},
			update_modified=False,
		)

		code_a, label_a = bod_anonymizer.anonymize_staff_identity("staff.a@crm.vn")
		code_o, label_o = bod_anonymizer.anonymize_staff_identity("staff.other@crm.vn")

		# ------------------------------------------------------------------
		# B1: `workflow.progress_summary` parity with Overview & zero-leak BOD
		# ------------------------------------------------------------------
		self._as_user("bod@crm.vn")
		ov_bod = mkt_rpc.get_cskh_overview(date_from="2026-10-01", date_to="2026-10-31")
		ov_codes = {r["staff"] for r in ov_bod["per_cskh_rows"]}
		self.assertEqual(ov_codes, {code_a, code_o})

		with (
			mock.patch("crm_cskh.services.read_model.get_system_timezone", return_value="Asia/Ho_Chi_Minh"),
			mock.patch("frappe.utils.get_system_timezone", return_value="Asia/Ho_Chi_Minh"),
			mock.patch("frappe.get_system_settings", return_value="Asia/Ho_Chi_Minh", create=True),
		):
			prog_bod = workflow_api.progress_summary()
			self.assertEqual(prog_bod["scope"], "all")
			self.assertFalse(prog_bod["allow_pii"])
			self.assertTrue(prog_bod["pii_redacted"])
			self.assertEqual(prog_bod["cards"]["effective_attempts"], 2)
			self.assertEqual(prog_bod["cards"]["connected_attempts"], 1)
			self.assertEqual(prog_bod["cards"]["open_followups"], 1)
			prog_by_user = {r["user"]: r for r in prog_bod["per_user"]}
			self.assertEqual(set(prog_by_user), ov_codes)
			self.assertEqual([r["user"] for r in prog_bod["per_user"]], sorted([code_a, code_o]))
			self.assertEqual(prog_by_user[code_a]["display_name"], label_a)
			self.assertTrue(prog_by_user[code_a]["is_anonymized"])
			self.assertIsNone(prog_by_user[code_a]["team"])
			self.assertEqual(prog_by_user[code_a]["effective_attempts"], 1)
			self.assertEqual(prog_by_user[code_a]["connected_attempts"], 1)
			self.assertEqual(prog_by_user[code_a]["open_followups"], 1)
			self.assertEqual(prog_by_user[code_a]["closed"], 1)
			self.assertEqual(prog_by_user[code_o]["display_name"], label_o)
			self.assertTrue(prog_by_user[code_o]["is_anonymized"])
			self.assertIsNone(prog_by_user[code_o]["team"])
			self.assertEqual(prog_by_user[code_o]["effective_attempts"], 1)
			self.assertEqual(prog_by_user[code_o]["connected_attempts"], 0)
			prog_bod_json = json.dumps(prog_bod, ensure_ascii=False, default=str)
			for secret_tok in (
				"staff.a@crm.vn",
				"staff.other@crm.vn",
				"Nguyễn Văn A",
				"Trần Thị Khác",
				"NODE-STAFF-A",
				"NODE-OTHER",
				"NODE-MGR-N",
				"0914555001",
				"0914555002",
				"0914555003",
				lead_a,
				lead_a2,
				lead_o,
				wi_a,
				wi_a2,
				wi_o,
				"@",
			):
				self.assertNotIn(secret_tok, prog_bod_json)

			# 4-role RBAC regression on `workflow.progress_summary`
			self._as_user("admin@crm.vn")
			prog_adm = workflow_api.progress_summary()
			self.assertEqual(prog_adm["scope"], "all")
			self.assertTrue(prog_adm["allow_pii"])
			self.assertFalse(prog_adm["pii_redacted"])
			self.assertEqual(
				{r["user"] for r in prog_adm["per_user"]}, {"staff.a@crm.vn", "staff.other@crm.vn"}
			)
			self.assertEqual(
				{r["user"]: r["team"] for r in prog_adm["per_user"]}["staff.a@crm.vn"], "NODE-STAFF-A"
			)

			self._as_user("mgr.north@crm.vn")
			prog_mgr = workflow_api.progress_summary()
			self.assertEqual(prog_mgr["scope"], "team")
			self.assertTrue(prog_mgr["allow_pii"])
			self.assertEqual({r["user"] for r in prog_mgr["per_user"]}, {"staff.a@crm.vn"})

			self._as_user("staff.a@crm.vn")
			prog_staff = workflow_api.progress_summary()
			self.assertEqual(prog_staff["scope"], "self")
			self.assertTrue(prog_staff["allow_pii"])
			self.assertEqual({r["user"] for r in prog_staff["per_user"]}, {"staff.a@crm.vn"})

			self._as_user("Guest")
			with self.assertRaises(Forbidden):
				workflow_api.progress_summary()

			# ------------------------------------------------------------------
			# B2 & B3: `worker_intake.acceptance_board` & `export_acceptance_csv`
			# ------------------------------------------------------------------
			self._as_user("bod@crm.vn")
			board_bod = worker_intake_api.acceptance_board(
				target_date="2026-10-15", date_from="2026-10-01", date_to="2026-10-31"
			)
			csv_bod = worker_intake_api.export_acceptance_csv(date_from="2026-10-01", date_to="2026-10-31")
			self.assertFalse(board_bod["allow_pii"])
			self.assertTrue(board_bod["pii_redacted"])
			self.assertEqual(board_bod["pending_interviews"], [])
			self.assertEqual(board_bod["pending_workdays"], [])
			self.assertEqual(board_bod["completed_7d_items"], [])
			self.assertEqual(board_bod["summary"]["completed_7_days_period"], 1)
			self.assertEqual(board_bod["summary"]["working_1_to_6"], 1)
			board_staff_map = {r["user"]: r for r in board_bod["per_staff"]}
			self.assertEqual(set(board_staff_map), {code_a, code_o})
			self.assertEqual(board_staff_map[code_a]["full_name"], label_a)
			self.assertEqual(board_staff_map[code_a]["display_name"], label_a)
			self.assertTrue(board_staff_map[code_a]["is_anonymized"])
			self.assertEqual(board_staff_map[code_a]["completed_7_days_period"], 1)
			self.assertEqual(board_staff_map[code_o]["full_name"], label_o)
			self.assertEqual(board_staff_map[code_o]["working_1_to_6"], 1)

			self.assertFalse(csv_bod["allow_pii"])
			self.assertTrue(csv_bod["pii_redacted"])
			self.assertEqual(csv_bod["row_count"], len(board_bod["per_staff"]))
			csv_rows = list(_csv.reader(_io.StringIO(csv_bod["csv_content"].lstrip("\ufeff"))))
			self.assertEqual(csv_rows[0][0], "Mã nhân sự (ẩn danh)")
			self.assertEqual(csv_rows[0][1], "Nhân sự CSKH")
			csv_data_rows = csv_rows[1:]
			self.assertEqual([r[0] for r in csv_data_rows], [r["user"] for r in board_bod["per_staff"]])
			self.assertEqual(
				[r[1] for r in csv_data_rows], [r["display_name"] for r in board_bod["per_staff"]]
			)
			for r_csv, r_json in zip(csv_data_rows, board_bod["per_staff"], strict=True):
				self.assertTrue(re.match(r"^CSKH-[0-9A-F]{8}$", r_csv[0]))
				self.assertEqual(int(r_csv[2]), r_json["self_sourced_period"])
				self.assertEqual(int(r_csv[3]), r_json["active_protected"])
				self.assertEqual(int(r_csv[5]), r_json["working_1_to_6"])
				self.assertEqual(int(r_csv[7]), r_json["completed_7_days_period"])

			board_bod_json = json.dumps(board_bod, ensure_ascii=False, default=str)
			for payload_text in (board_bod_json, csv_bod["csv_content"]):
				for secret_tok in (
					"staff.a@crm.vn",
					"staff.other@crm.vn",
					"Nguyễn Văn A",
					"Trần Thị Khác",
					"Lê Minh Đội Khác",
					"=SUM",
					"=CMD",
					"0914555001",
					"0914555002",
					"0914555003",
					lead_a,
					lead_a2,
					lead_o,
					wi_a,
					wi_a2,
					wi_o,
					"@",
				):
					self.assertNotIn(secret_tok, payload_text)

			# 4-role RBAC regression on `acceptance_board` & `export_acceptance_csv`
			self._as_user("admin@crm.vn")
			board_adm = worker_intake_api.acceptance_board(
				target_date="2026-10-15", date_from="2026-10-01", date_to="2026-10-31"
			)
			csv_adm = worker_intake_api.export_acceptance_csv(date_from="2026-10-01", date_to="2026-10-31")
			self.assertTrue(board_adm["allow_pii"])
			self.assertEqual(
				{r["user"] for r in board_adm["per_staff"]}, {"staff.a@crm.vn", "staff.other@crm.vn"}
			)
			self.assertIn("'=CMD|' /C calc'!A0", csv_adm["csv_content"])

			self._as_user("mgr.pure@crm.vn")
			board_mgr_pure = worker_intake_api.acceptance_board(
				target_date="2026-10-15", date_from="2026-10-01", date_to="2026-10-31"
			)
			self.assertTrue(board_mgr_pure["allow_pii"])

			self._as_user("staff.a@crm.vn")
			board_staff = worker_intake_api.acceptance_board(
				target_date="2026-10-15", date_from="2026-10-01", date_to="2026-10-31"
			)
			self.assertEqual(board_staff["scope"], "self")
			self.assertTrue(board_staff["allow_pii"])
			self.assertEqual(len(board_staff["completed_7d_items"]), 1)

			self._as_user("Guest")
			with self.assertRaises(Forbidden):
				worker_intake_api.acceptance_board(target_date="2026-10-15")
			with self.assertRaises(Forbidden):
				worker_intake_api.export_acceptance_csv(date_from="2026-10-01", date_to="2026-10-31")

		# ------------------------------------------------------------------
		# B4: `campaigns.rules` revokes BOD (403 Forbidden), preserves Admin & Sales Manager
		# ------------------------------------------------------------------
		def _fake_has_perm(doctype, ptype="read", doc=None, user=None, throw=False):
			if doctype == "CSKH Campaign":
				return campaign_has_permission(doc, ptype=ptype, user=user) is not False
			return True

		def _fake_get_list_rules(doctype, filters=None, fields=None, order_by=None, limit_page_length=0):
			rows = self.h.get_all(doctype, filters=filters, fields=fields, order_by=order_by)
			if doctype == "CSKH Assignment Rule":
				actor = frappe.session.user
				roles = self.h.roles_by_user.get(actor, set())
				if actor != "Administrator" and "CSKH CRM Admin" not in roles and "Sales Manager" in roles:
					team_u = {"staff.a@crm.vn", "mgr.north@crm.vn"} if actor == "mgr.north@crm.vn" else set()
					rows = [r for r in rows if r.get("user") in team_u]
			return rows

		with (
			mock.patch.object(frappe, "has_permission", side_effect=_fake_has_perm, create=True),
			mock.patch.object(frappe, "get_list", side_effect=_fake_get_list_rules, create=True),
		):
			# BOD denied on valid, shared, AND nonexistent campaign (no existence oracle), while `campaigns.list` remains allowed
			self._as_user("bod@crm.vn")
			for target_camp in (camp_north, camp_shared, "CAMP-NONEXISTENT"):
				with self.assertRaises(Forbidden) as bod_ctx:
					campaigns_api.rules(campaign=target_camp)
				self.assertEqual(bod_ctx.exception.code, "FORBIDDEN")
				self.assertEqual(bod_ctx.exception.http_status, 403)
			bod_camps = campaigns_api.list()
			self.assertGreaterEqual(bod_camps["total"], 3)

			# Sales User & Guest denied (403 Forbidden)
			for denied_actor in ("staff.a@crm.vn", "Guest"):
				self._as_user(denied_actor)
				with self.assertRaises(Forbidden) as denied_ctx:
					campaigns_api.rules(campaign=camp_north)
				self.assertEqual(denied_ctx.exception.code, "FORBIDDEN")
				self.assertEqual(denied_ctx.exception.http_status, 403)

			# CSKH CRM Admin & Administrator allowed across all campaigns
			for adm_actor in ("admin@crm.vn", "Administrator"):
				self._as_user(adm_actor)
				adm_rules = campaigns_api.rules(campaign=camp_shared)
				self.assertEqual(adm_rules["campaign"], camp_shared)
				self.assertEqual(
					{r["user"] for r in adm_rules["eligible"]}, {"staff.a@crm.vn", "staff.other@crm.vn"}
				)

			# Sales Manager allowed on own-team & shared (filtered to own team), denied on foreign team
			self._as_user("mgr.north@crm.vn")
			mgr_own = campaigns_api.rules(campaign=camp_north)
			self.assertEqual([r["user"] for r in mgr_own["eligible"]], ["staff.a@crm.vn"])
			mgr_shared = campaigns_api.rules(campaign=camp_shared)
			self.assertEqual([r["user"] for r in mgr_shared["eligible"]], ["staff.a@crm.vn"])
			with self.assertRaises(Forbidden) as mgr_foreign_ctx:
				campaigns_api.rules(campaign=camp_other)
			self.assertEqual(mgr_foreign_ctx.exception.code, "FORBIDDEN")
			self.assertEqual(mgr_foreign_ctx.exception.http_status, 403)

	def test_s1_s2_s3_s4_bod_blocks_desk_rest_p3_modes_and_prepatch_export_guard(self) -> None:
		"""S1-S4: Block BOD on ownership_ui/ownership.history/workflow.reconcile + Desk/REST DocTypes;
		anonymize P3 employee_quality/filter_options/aggregate CSV consistently with Overview;
		block BOD on get_metric_drilldown & detailed CSV (primary + alias + pre-patch re-download);
		verify P3 default/enabled/disabled modes and 4-role RBAC scopes.
		"""
		import csv as _csv
		import io as _io
		import json as _json
		from pathlib import Path as _Path

		from crm_cskh import p1_permissions, p3_permissions
		from crm_cskh.api import ownership as ownership_api
		from crm_cskh.api import ownership_ui, p3_reporting
		from crm_cskh.api import reporting as reporting_alias
		from crm_cskh.api import workflow as workflow_api
		from crm_cskh.services import bod_anonymizer, p3_export
		from crm_cskh.services.errors import ForbiddenScope, P3DisabledError

		self.h.now = datetime(2026, 10, 15, 10, 0, 0)
		self.h.roles_by_user.update(
			{
				"mgr.north@crm.vn": {"Sales Manager", "Sales User"},
				"mgr.other@crm.vn": {"Sales Manager", "Sales User"},
				"staff.other@crm.vn": {"Sales User"},
				"bod@crm.vn": {"CSKH BOD Viewer"},
				"Guest": set(),
			}
		)
		for u_id, u_name in (
			("mgr.north@crm.vn", "Quản Lý Nhóm Bắc"),
			("mgr.other@crm.vn", "Quản Lý Nhóm Khác"),
			("staff.other@crm.vn", "Trần Thị Khác"),
			("bod@crm.vn", "Giám Đốc BOD"),
		):
			if not self.h.exists("User", u_id):
				self.h.conn.execute(
					"INSERT INTO `tabUser` (`name`, `full_name`, `enabled`) VALUES (?, ?, 1)",
					(u_id, u_name),
				)

		self.h.conn.execute("DELETE FROM `tabCRM Sales Hierarchy`")
		for node_name, user_id, rep_to, is_grp, lft, rgt in (
			("NODE-ROOT", "admin@crm.vn", None, 1, 1, 10),
			("NODE-MGR-N", "mgr.north@crm.vn", "NODE-ROOT", 1, 2, 5),
			("NODE-STAFF-A", "staff.a@crm.vn", "NODE-MGR-N", 0, 3, 4),
			("NODE-MGR-O", "mgr.other@crm.vn", "NODE-ROOT", 1, 6, 9),
			("NODE-OTHER", "staff.other@crm.vn", "NODE-MGR-O", 0, 7, 8),
		):
			self.h.conn.execute(
				"""
				INSERT INTO `tabCRM Sales Hierarchy` (`name`, `user`, `reports_to`, `is_group`, `lft`, `rgt`)
				VALUES (?, ?, ?, ?, ?, ?)
				""",
				(node_name, user_id, rep_to, is_grp, lft, rgt),
			)
		self.h.conn.commit()

		# Seed 2 campaigns (Team North + Team Other) and 2 Work Items + Assignment History + Attempts
		camp_north = (
			self.h.make_doc(
				{
					"doctype": "CSKH Campaign",
					"code": "CAMP-S14-N",
					"title": "Chiến dịch S1-S4 Bắc",
					"status": "Active",
					"team_scope": "NODE-MGR-N",
				}
			)
			.insert()
			.name
		)
		camp_other = (
			self.h.make_doc(
				{
					"doctype": "CSKH Campaign",
					"code": "CAMP-S14-O",
					"title": "Chiến dịch S1-S4 Khác",
					"status": "Active",
					"team_scope": "NODE-MGR-O",
				}
			)
			.insert()
			.name
		)
		lead_a = (
			self.h.make_doc(
				{
					"doctype": "CRM Lead",
					"first_name": "Nguyễn",
					"last_name": "Văn Bắc",
					"lead_name": "Nguyễn Văn Bắc",
					"mobile_no": "0914999001",
					"source": "Facebook Ads",
					"lead_owner": "staff.a@crm.vn",
				}
			)
			.insert()
			.name
		)
		lead_o = (
			self.h.make_doc(
				{
					"doctype": "CRM Lead",
					"first_name": "Lê",
					"last_name": "Thị Khác",
					"lead_name": "Lê Thị Khác",
					"mobile_no": "0914999002",
					"source": "Zalo OA",
					"lead_owner": "staff.other@crm.vn",
				}
			)
			.insert()
			.name
		)
		wi_a = (
			self.h.make_doc(
				{
					"doctype": "CSKH Work Item",
					"campaign": camp_north,
					"lead": lead_a,
					"status": "assigned",
					"assigned_to": "staff.a@crm.vn",
					"assigned_at": "2026-10-05 09:00:00",
					"cycle_source_group": "facebook_ads",
					"active_lead_lock": lead_a,
				}
			)
			.insert()
			.name
		)
		wi_o = (
			self.h.make_doc(
				{
					"doctype": "CSKH Work Item",
					"campaign": camp_other,
					"lead": lead_o,
					"status": "assigned",
					"assigned_to": "staff.other@crm.vn",
					"assigned_at": "2026-10-05 09:30:00",
					"cycle_source_group": "zalo_ads",
					"active_lead_lock": lead_o,
				}
			)
			.insert()
			.name
		)
		ah_a = (
			self.h.make_doc(
				{
					"doctype": "CSKH Assignment History",
					"work_item": wi_a,
					"action": "assign",
					"to_user": "staff.a@crm.vn",
					"actor": "admin@crm.vn",
					"event_at": "2026-10-05 09:00:00",
					"ownership_start": "2026-10-05 09:00:00",
					"reason": "Phân công Bắc",
					"team_at_assignment": "NODE-MGR-N",
					"attribution_status": "authoritative",
				}
			)
			.insert()
			.name
		)
		ah_o = (
			self.h.make_doc(
				{
					"doctype": "CSKH Assignment History",
					"work_item": wi_o,
					"action": "assign",
					"to_user": "staff.other@crm.vn",
					"actor": "admin@crm.vn",
					"event_at": "2026-10-05 09:30:00",
					"ownership_start": "2026-10-05 09:30:00",
					"reason": "Phân công Khác",
					"team_at_assignment": "NODE-MGR-O",
					"attribution_status": "authoritative",
				}
			)
			.insert()
			.name
		)
		self.h.make_doc(
			{
				"doctype": "CSKH Contact Attempt",
				"work_item": wi_a,
				"lead": lead_a,
				"campaign": camp_north,
				"ownership_event": ah_a,
				"owner_at_attempt": "staff.a@crm.vn",
				"performed_by": "staff.a@crm.vn",
				"occurred_at": "2026-10-06 10:00:00",
				"recorded_at": "2026-10-06 10:00:00",
				"channel": "phone_call",
				"outcome_code": "connected_interested",
				"contact_attempt_snapshot": 1,
				"connected_snapshot": 1,
				"complete_fields": 1,
				"note": "Ghi chú riêng miền Bắc",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Contact Attempt",
				"work_item": wi_o,
				"lead": lead_o,
				"campaign": camp_other,
				"ownership_event": ah_o,
				"owner_at_attempt": "staff.other@crm.vn",
				"performed_by": "staff.other@crm.vn",
				"occurred_at": "2026-10-06 11:00:00",
				"recorded_at": "2026-10-06 11:00:00",
				"channel": "phone_call",
				"outcome_code": "no_answer",
				"contact_attempt_snapshot": 1,
				"connected_snapshot": 0,
				"complete_fields": 1,
				"note": "Ghi chú riêng miền Khác",
			}
		).insert()

		# ------------------------------------------------------------------
		# S1: `ownership_ui.assigned_list` blocks BOD & Guest; preserves Admin/Leader/Staff
		# ------------------------------------------------------------------
		for denied_u in ("bod@crm.vn", "Guest"):
			self._as_user(denied_u)
			with self.assertRaises(Forbidden) as s1_ctx:
				ownership_ui.assigned_list(page=1, page_size=50)
			self.assertEqual(s1_ctx.exception.http_status, 403)

		self._as_user("admin@crm.vn")
		adm_asg = ownership_ui.assigned_list(page=1, page_size=50)
		self.assertIn(adm_asg["scope"], ("all", "system"))
		self.assertTrue(adm_asg["can_manage"])
		self.assertEqual({r["work_item"] for r in adm_asg["items"]}, {wi_a, wi_o})

		self._as_user("mgr.north@crm.vn")
		mgr_asg = ownership_ui.assigned_list(page=1, page_size=50)
		self.assertEqual(mgr_asg["scope"], "team")
		self.assertEqual({r["work_item"] for r in mgr_asg["items"]}, {wi_a})

		self._as_user("staff.a@crm.vn")
		stf_asg = ownership_ui.assigned_list(page=1, page_size=50)
		self.assertEqual(stf_asg["scope"], "self")
		self.assertEqual({r["work_item"] for r in stf_asg["items"]}, {wi_a})

		# ------------------------------------------------------------------
		# S2: `ownership.history` blocks BOD & Guest (zero existence oracle); preserves Admin/Leader/Staff
		# ------------------------------------------------------------------
		def _fake_wi_has_perm(doctype, ptype="read", doc=None, user=None, throw=False):
			if doctype == "CSKH Work Item":
				return p1_permissions.work_item_has_permission(doc, ptype=ptype, user=user) is not False
			if doctype == "CSKH Assignment History":
				return (
					p1_permissions.assignment_history_has_permission(doc, ptype=ptype, user=user) is not False
				)
			return True

		def _fake_get_list_hist(
			doctype, filters=None, fields=None, order_by=None, limit_start=0, limit_page_length=50
		):
			actor_u = frappe.session.user
			if doctype == "CSKH Assignment History":
				cond = p1_permissions.assignment_history_query_conditions(actor_u)
				if cond == "1=0":
					raise frappe.PermissionError("Denied")
				rows = self.h.get_all(doctype, filters=filters, fields=fields, order_by=order_by)
				return [
					r
					for r in rows
					if p1_permissions.assignment_history_has_permission(r["name"], "read", user=actor_u)
					is not False
				]
			return self.h.get_all(doctype, filters=filters, fields=fields, order_by=order_by)

		with (
			mock.patch.object(frappe, "has_permission", side_effect=_fake_wi_has_perm, create=True),
			mock.patch.object(frappe, "get_list", side_effect=_fake_get_list_hist, create=True),
		):
			for denied_u in ("bod@crm.vn", "Guest"):
				self._as_user(denied_u)
				for target_wi in (wi_a, wi_o, "WI-NONEXISTENT-999"):
					with self.assertRaises(Forbidden) as s2_ctx:
						ownership_api.history(work_item=target_wi)
					self.assertEqual(s2_ctx.exception.http_status, 403)

			self._as_user("admin@crm.vn")
			self.assertGreaterEqual(ownership_api.history(work_item=wi_a)["total"], 1)
			self.assertGreaterEqual(ownership_api.history(work_item=wi_o)["total"], 1)

			self._as_user("mgr.north@crm.vn")
			self.assertGreaterEqual(ownership_api.history(work_item=wi_a)["total"], 1)
			with self.assertRaises(Forbidden):
				ownership_api.history(work_item=wi_o)

			self._as_user("staff.a@crm.vn")
			self.assertGreaterEqual(ownership_api.history(work_item=wi_a)["total"], 1)
			with self.assertRaises(Forbidden):
				ownership_api.history(work_item=wi_o)

		# ------------------------------------------------------------------
		# S3: `workflow.reconcile` blocks BOD, Sales Manager, Sales User, Guest; allows Admin/System
		# ------------------------------------------------------------------
		for denied_u in ("bod@crm.vn", "mgr.north@crm.vn", "staff.a@crm.vn", "Guest"):
			self._as_user(denied_u)
			with self.assertRaises(Forbidden) as s3_ctx:
				workflow_api.reconcile()
			self.assertEqual(s3_ctx.exception.http_status, 403)

		for ok_u in ("admin@crm.vn", "Administrator"):
			self._as_user(ok_u)
			rec = workflow_api.reconcile()
			self.assertIsInstance(rec, dict)
			self.assertIn("ok", rec)

		# ------------------------------------------------------------------
		# Desk/REST direct DocType alignment: `CSKH Work Item` & `CSKH Assignment History`
		# ------------------------------------------------------------------
		app_root = _Path(__file__).resolve().parents[1] / "crm_cskh" / "doctype"
		for dt_slug in ("cskh_work_item", "cskh_assignment_history"):
			dt_json = _json.loads((app_root / dt_slug / f"{dt_slug}.json").read_text(encoding="utf-8"))
			dt_roles = [p.get("role") for p in dt_json.get("permissions") or []]
			self.assertNotIn(
				"CSKH BOD Viewer", dt_roles, f"BOD must not have direct DocType read on {dt_slug}"
			)
			self.assertIn("CSKH CRM Admin", dt_roles)
			self.assertIn("Sales Manager", dt_roles)
			self.assertIn("Sales User", dt_roles)

		self.assertEqual(p1_permissions.work_item_query_conditions("bod@crm.vn"), "1=0")
		self.assertEqual(p1_permissions.assignment_history_query_conditions("bod@crm.vn"), "1=0")
		self.assertIs(p1_permissions.work_item_has_permission(None, "read", user="bod@crm.vn"), False)
		self.assertIs(p1_permissions.work_item_has_permission(wi_a, "read", user="bod@crm.vn"), False)
		self.assertIs(
			p1_permissions.assignment_history_has_permission(None, "read", user="bod@crm.vn"), False
		)
		self.assertIs(
			p1_permissions.assignment_history_has_permission(ah_a, "read", user="bod@crm.vn"), False
		)

		# Operational roles keep exact Desk/REST DocType scopes (`None` = allowed, `False` = denied)
		self.assertEqual(p1_permissions.work_item_query_conditions("admin@crm.vn"), "")
		self.assertIsNot(p1_permissions.work_item_has_permission(wi_a, "read", user="admin@crm.vn"), False)
		self.assertIsNot(
			p1_permissions.work_item_has_permission(wi_a, "read", user="mgr.north@crm.vn"), False
		)
		self.assertIs(p1_permissions.work_item_has_permission(wi_o, "read", user="mgr.north@crm.vn"), False)
		self.assertIsNot(p1_permissions.work_item_has_permission(wi_a, "read", user="staff.a@crm.vn"), False)
		self.assertIs(p1_permissions.work_item_has_permission(wi_o, "read", user="staff.a@crm.vn"), False)
		self.assertIsNot(
			p1_permissions.assignment_history_has_permission(ah_a, "read", user="mgr.north@crm.vn"), False
		)
		self.assertIs(
			p1_permissions.assignment_history_has_permission(ah_o, "read", user="mgr.north@crm.vn"), False
		)
		self.assertIsNot(
			p1_permissions.assignment_history_has_permission(ah_a, "read", user="staff.a@crm.vn"), False
		)
		self.assertIs(
			p1_permissions.assignment_history_has_permission(ah_o, "read", user="staff.a@crm.vn"), False
		)

		# ------------------------------------------------------------------
		# S4: Seed published P3 KPI Run & Snapshots + verify consistency with Overview,
		#     anonymized employee_quality/filter_options/CSV, drilldown/detailed CSV blocks,
		#     pre-patch export re-download guard, and P3 default/enabled/disabled modes!
		# ------------------------------------------------------------------
		self._as_user("bod@crm.vn")
		ov_mkt = mkt_rpc.get_cskh_overview(date_from="2026-10-01", date_to="2026-10-31")
		ov_codes = {r["staff"] for r in ov_mkt["per_cskh_rows"]}
		code_a, label_a = bod_anonymizer.anonymize_staff_identity("staff.a@crm.vn")
		code_o, label_o = bod_anonymizer.anonymize_staff_identity("staff.other@crm.vn")
		self.assertEqual(ov_codes, {code_a, code_o})

		run_doc = self.h.make_doc(
			{
				"doctype": "CSKH KPI Run",
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"campaign_filter": "",
				"scope_type": "all",
				"scope_id": "__company__",
				"target_scope_type": "all",
				"target_scope_id": "__company__",
				"run_mode": "full",
				"status": "completed",
				"metric_version": "cskh-metrics-v2",
				"as_of": "2026-10-15 10:00:00",
				"is_latest_published": 1,
				"is_restated": 0,
				"requested_by": "admin@crm.vn",
			}
		).insert()

		def _snap_metrics(attempts: int, connected: int, score: float) -> str:
			return _json.dumps(
				{
					"PROCESS_SCORE": {
						"value": score,
						"numerator": int(score),
						"denominator": 100,
						"unit": "score",
						"status": "provisional",
					},
					"FIRST_ATTEMPT_SLA_RATE": {
						"value": 100.0,
						"numerator": 1,
						"denominator": 1,
						"unit": "percent",
						"status": "ok",
					},
					"FOLLOWUP_SLA_RATE": {
						"value": None,
						"numerator": 0,
						"denominator": 0,
						"unit": "percent",
						"status": "na",
					},
					"CONNECTED_RATE": {
						"value": round((connected / attempts) * 100.0, 2) if attempts else None,
						"numerator": connected,
						"denominator": attempts,
						"unit": "percent",
						"status": "ok" if attempts else "na",
					},
					"CONTACT_ATTEMPT_COUNT": {
						"value": attempts,
						"numerator": attempts,
						"denominator": attempts,
						"unit": "count",
						"status": "ok",
					},
					"CONNECTED_ATTEMPT_COUNT": {
						"value": connected,
						"numerator": connected,
						"denominator": attempts,
						"unit": "count",
						"status": "ok",
					},
				},
				ensure_ascii=False,
			)

		abd_a = _json.dumps(
			{"attempted": 1, "connected": 1, "self_reported": 1, "verified": 0, "disputed": 0}
		)
		abd_o = _json.dumps(
			{"attempted": 1, "connected": 0, "self_reported": 1, "verified": 0, "disputed": 0}
		)
		abd_all = _json.dumps(
			{"attempted": 2, "connected": 1, "self_reported": 2, "verified": 0, "disputed": 0}
		)
		excl_zero = _json.dumps(
			{
				"historical_attribution_unknown": 0,
				"waived_obligations": 0,
				"canceled_validly_dnc": 0,
				"voided_attempts": 0,
			}
		)

		snap_company = self.h.make_doc(
			{
				"doctype": "CSKH KPI Snapshot",
				"kpi_run": run_doc.name,
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"campaign_filter": "",
				"scope_type": "company",
				"scope_id": "__company__",
				"scope_label": "Toàn công ty",
				"metric_version": "cskh-metrics-v2",
				"is_latest_published": 1,
				"active_staff_count": 2,
				"distinct_work_items": 2,
				"ownership_intervals_count": 2,
				"work_items_touched": 2,
				"contact_attempt_count": 2,
				"connected_attempt_count": 1,
				"metrics_json": _snap_metrics(2, 1, 88.5),
				"attempt_breakdown_json": abd_all,
				"exclusion_counts_json": excl_zero,
			}
		).insert()
		snap_emp_a = self.h.make_doc(
			{
				"doctype": "CSKH KPI Snapshot",
				"kpi_run": run_doc.name,
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"campaign_filter": "",
				"scope_type": "employee",
				"scope_id": "staff.a@crm.vn",
				"scope_label": "Nguyễn Văn A",
				"parent_team_id": "NODE-MGR-N",
				"parent_team_label": "Nhóm Miền Bắc",
				"metric_version": "cskh-metrics-v2",
				"is_latest_published": 1,
				"ownership_intervals_count": 1,
				"work_items_touched": 1,
				"contact_attempt_count": 1,
				"connected_attempt_count": 1,
				"metrics_json": _snap_metrics(1, 1, 92.0),
				"attempt_breakdown_json": abd_a,
				"exclusion_counts_json": excl_zero,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH KPI Snapshot",
				"kpi_run": run_doc.name,
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"campaign_filter": "",
				"scope_type": "employee",
				"scope_id": "staff.other@crm.vn",
				"scope_label": "Trần Thị Khác",
				"parent_team_id": "NODE-MGR-O",
				"parent_team_label": "mgr.other@crm.vn",
				"metric_version": "cskh-metrics-v2",
				"is_latest_published": 1,
				"ownership_intervals_count": 1,
				"work_items_touched": 1,
				"contact_attempt_count": 1,
				"connected_attempt_count": 0,
				"metrics_json": _snap_metrics(1, 0, 74.0),
				"attempt_breakdown_json": abd_o,
				"exclusion_counts_json": excl_zero,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH KPI Snapshot",
				"kpi_run": run_doc.name,
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"campaign_filter": "",
				"scope_type": "employee_team",
				"scope_id": "staff.a@crm.vn::NODE-MGR-N",
				"scope_label": "Nguyễn Văn A",
				"parent_team_id": "NODE-MGR-N",
				"parent_team_label": "Nhóm Miền Bắc",
				"metric_version": "cskh-metrics-v2",
				"is_latest_published": 1,
				"ownership_intervals_count": 1,
				"work_items_touched": 1,
				"contact_attempt_count": 1,
				"connected_attempt_count": 1,
				"metrics_json": _snap_metrics(1, 1, 92.0),
				"attempt_breakdown_json": abd_a,
				"exclusion_counts_json": excl_zero,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH KPI Snapshot",
				"kpi_run": run_doc.name,
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"campaign_filter": "",
				"scope_type": "team",
				"scope_id": "NODE-MGR-N",
				"scope_label": "Nhóm Miền Bắc",
				"metric_version": "cskh-metrics-v2",
				"is_latest_published": 1,
				"active_staff_count": 1,
				"distinct_work_items": 1,
				"ownership_intervals_count": 1,
				"contact_attempt_count": 1,
				"metrics_json": _snap_metrics(1, 1, 92.0),
				"attempt_breakdown_json": abd_a,
				"exclusion_counts_json": excl_zero,
			}
		).insert()

		# Direct `CSKH KPI Snapshot` ORM permission: BOD sees `company`, blocked on `employee` snapshots!
		self.assertTrue(p3_permissions.kpi_snapshot_has_permission(snap_company, "read", user="bod@crm.vn"))
		self.assertFalse(p3_permissions.kpi_snapshot_has_permission(snap_emp_a, "read", user="bod@crm.vn"))
		self.assertIn(
			"('company', 'team', 'campaign')", p3_permissions.kpi_snapshot_query_conditions("bod@crm.vn")
		)

		# Seed pre-patch BOD export jobs BEFORE running mode checks:
		# (1) pre-patch `metric_drilldown` (`includes_pii=0`, completed, file on disk)
		# (2) pre-patch `employee_quality` (NO `bod_staff_anonymized` marker, completed, un-anonymized CSV on disk)
		# (3) pre-patch `metric_drilldown` (queued)
		f_leg_dd = self.h.make_doc(
			{
				"doctype": "File",
				"file_name": "legacy_dd.csv",
				"is_private": 1,
				"owner": "Administrator",
				"content": b"lead,owner_user\nLEAD-1,staff.a@crm.vn\n",
				"attached_to_doctype": "CSKH Export Job",
			}
		).insert()
		f_leg_eq = self.h.make_doc(
			{
				"doctype": "File",
				"file_name": "legacy_eq.csv",
				"is_private": 1,
				"owner": "Administrator",
				"content": "employee_id,employee_name\nstaff.a@crm.vn,Nguyễn Văn A\n".encode(),
				"attached_to_doctype": "CSKH Export Job",
			}
		).insert()
		from frappe.utils import add_to_date as _add_to_date
		from frappe.utils import now_datetime as _now_dt

		future_exp = _add_to_date(_now_dt(), seconds=3600).strftime("%Y-%m-%d %H:%M:%S")
		legacy_dd_job = self.h.make_doc(
			{
				"doctype": "CSKH Export Job",
				"report_type": "metric_drilldown",
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"scope_type": "company",
				"scope_id": "__company__",
				"metric_code": "CONTACT_ATTEMPT_COUNT",
				"export_format": "csv",
				"includes_pii": 0,
				"requested_by": "bod@crm.vn",
				"status": "completed",
				"row_count": 1,
				"requested_at": "2026-10-15 09:00:00",
				"completed_at": "2026-10-15 09:01:00",
				"expires_at": future_exp,
				"file_doc": f_leg_dd.name,
				"file_url": f_leg_dd.file_url,
				"filter_payload_json": _json.dumps({"report_type": "metric_drilldown", "include_pii": False}),
			}
		).insert()
		legacy_eq_job = self.h.make_doc(
			{
				"doctype": "CSKH Export Job",
				"report_type": "employee_quality",
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"scope_type": "company",
				"scope_id": "__company__",
				"export_format": "csv",
				"includes_pii": 0,
				"requested_by": "bod@crm.vn",
				"status": "completed",
				"row_count": 1,
				"requested_at": "2026-10-15 09:00:00",
				"completed_at": "2026-10-15 09:01:00",
				"expires_at": future_exp,
				"file_doc": f_leg_eq.name,
				"file_url": f_leg_eq.file_url,
				"filter_payload_json": _json.dumps({"report_type": "employee_quality", "include_pii": False}),
			}
		).insert()
		legacy_queued_dd = self.h.make_doc(
			{
				"doctype": "CSKH Export Job",
				"report_type": "metric_drilldown",
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"scope_type": "company",
				"scope_id": "__company__",
				"metric_code": "CONTACT_ATTEMPT_COUNT",
				"export_format": "csv",
				"includes_pii": 0,
				"requested_by": "bod@crm.vn",
				"status": "queued",
				"row_count": 0,
				"requested_at": "2026-10-15 09:50:00",
				"expires_at": future_exp,
				"filter_payload_json": _json.dumps({"report_type": "metric_drilldown", "include_pii": False}),
			}
		).insert()

		def _assert_p3_active_contract(mode_label: str) -> str:
			self._as_user("bod@crm.vn")
			for api_mod in (p3_reporting, reporting_alias):
				# 1. `get_employee_quality` returns consistent anonymized codes & zero staff/customer PII
				eq_bod = api_mod.get_employee_quality(period_type="monthly", period_key="2026-10")
				self.assertTrue(eq_bod["ok"], mode_label)
				self.assertFalse(eq_bod["allow_pii"], mode_label)
				self.assertTrue(eq_bod["pii_redacted"], mode_label)
				self.assertFalse(eq_bod["actor_scope"]["drilldown_allowed"], mode_label)
				eq_by_id = {r["employee_id"]: r for r in eq_bod["rows"]}
				self.assertEqual(set(eq_by_id), {code_a, code_o}, mode_label)
				self.assertEqual(eq_by_id[code_a]["employee_name"], label_a)
				self.assertTrue(eq_by_id[code_a]["is_anonymized"])
				self.assertEqual(eq_by_id[code_a]["team_name"], "Nhóm Miền Bắc")
				self.assertEqual(eq_by_id[code_o]["employee_name"], label_o)
				self.assertIsNone(eq_by_id[code_o]["team_name"])  # email-shaped team label stripped!

				# Filter by anonymous code succeeds; raw email rejected with 400 InvalidRequest
				eq_filt = api_mod.get_employee_quality(
					period_type="monthly", period_key="2026-10", employee=code_a.lower()
				)
				self.assertEqual([r["employee_id"] for r in eq_filt["rows"]], [code_a])
				with self.assertRaises(InvalidRequest):
					api_mod.get_employee_quality(
						period_type="monthly", period_key="2026-10", employee="staff.a@crm.vn"
					)

				# 2. `get_filter_options` returns anonymized `employees` matching Overview & zero emails/real names
				opts_bod = api_mod.get_filter_options(period_type="monthly", period_key="2026-10")
				self.assertFalse(opts_bod["allow_pii"])
				self.assertTrue(opts_bod["pii_redacted"])
				opt_ids = {e["employee_id"] for e in opts_bod["employees"]}
				self.assertIn(code_a, opt_ids)
				self.assertIn(code_o, opt_ids)
				for e in opts_bod["employees"]:
					self.assertTrue(e["is_anonymized"])
					self.assertTrue(str(e["employee_id"]).startswith("CSKH-"))
					self.assertTrue(str(e["label"]).startswith("Nhân sự CSKH-"))

				dump_bod = _json.dumps([eq_bod, opts_bod], ensure_ascii=False, default=str)
				for secret_tok in (
					"staff.a@crm.vn",
					"staff.other@crm.vn",
					"mgr.north@crm.vn",
					"mgr.other@crm.vn",
					"Nguyễn Văn A",
					"Trần Thị Khác",
					"Quản Lý Nhóm Bắc",
					"Quản Lý Nhóm Khác",
					"Nguyễn Văn Bắc",
					"0914999001",
				):
					self.assertNotIn(secret_tok, dump_bod, f"{mode_label}: leaked {secret_tok!r}")
				# Data payloads (excluding caller's own `actor_scope.user`) must contain ZERO `@`
				data_only_dump = _json.dumps(
					{
						"rows": eq_bod["rows"],
						"teams": opts_bod["teams"],
						"employees": opts_bod["employees"],
						"campaigns": opts_bod["campaigns"],
						"lead_sources": opts_bod["lead_sources"],
					},
					ensure_ascii=False,
					default=str,
				)
				self.assertNotIn("@", data_only_dump, f"{mode_label}: leaked email in P3 data payload")

				# 3. `get_metric_drilldown` & detailed CSV `request_export` strictly blocked (403 ForbiddenScope)
				for pii_arg in (None, 0, 1):
					with self.assertRaises(ForbiddenScope):
						api_mod.get_metric_drilldown(
							metric_code="CONTACT_ATTEMPT_COUNT",
							period_type="monthly",
							period_key="2026-10",
							scope_type="company",
							include_pii=pii_arg,
						)
					with self.assertRaises(ForbiddenScope):
						api_mod.request_export(
							report_type="metric_drilldown",
							metric_code="CONTACT_ATTEMPT_COUNT",
							period_type="monthly",
							period_key="2026-10",
							include_pii=pii_arg,
						)

			# 4. Aggregate `employee_quality` CSV export works for BOD with anonymized staff rows & rejects raw email scope_id
			with self.assertRaises(InvalidRequest):
				p3_reporting.request_export(
					report_type="employee_quality",
					period_type="monthly",
					period_key="2026-10",
					scope_type="employee",
					scope_id="staff.a@crm.vn",
				)
			exp_req = p3_reporting.request_export(
				report_type="employee_quality",
				period_type="monthly",
				period_key="2026-10",
				scope_type="company",
			)
			self._as_user("Administrator")
			exec_res = p3_export.execute_export_job_now(exp_req["export_id"])
			self.assertTrue(exec_res["ok"], exec_res)
			self.assertEqual(exec_res["status"], "completed")

			self._as_user("bod@crm.vn")
			self.assertTrue(
				p3_permissions.is_export_file_downloadable(exp_req["export_id"], user="bod@crm.vn")
			)
			st_ok = reporting_alias.get_export_status(export_id=exp_req["export_id"])
			self.assertEqual(st_ok["status"], "completed")
			frappe.local.response = frappe._dict()
			dl_res = reporting_alias.download_export(export_id=exp_req["export_id"])
			self.assertTrue(dl_res["ok"])
			csv_text = frappe.local.response["filecontent"].decode("utf-8")
			csv_rows = list(_csv.reader(_io.StringIO(csv_text)))
			self.assertEqual(csv_rows[0][:2], ["employee_id", "employee_name"])
			self.assertEqual({r[0] for r in csv_rows[1:]}, {code_a, code_o})
			for secret_tok in ("staff.a@crm.vn", "staff.other@crm.vn", "Nguyễn Văn A", "Trần Thị Khác", "@"):
				self.assertNotIn(secret_tok, csv_text)
			return exp_req["export_id"]

		# Mode 1: P3 DEFAULT (no `frappe.conf` overrides; `CSKH Policy` default enabled=1)
		with mock.patch.object(frappe, "set_user", side_effect=self._as_user):
			frappe.conf = frappe._dict()
			valid_postpatch_jid = _assert_p3_active_contract("default")

			# Pre-patch export re-download & worker execution guard checks!
			self._as_user("Administrator")
			rev_queued = p3_export.execute_export_job_now(legacy_queued_dd.name)
			self.assertFalse(rev_queued["ok"])
			self.assertEqual(rev_queued["status"], "revoked")

			self._as_user("bod@crm.vn")
			for legacy_jid in (legacy_dd_job.name, legacy_eq_job.name):
				self.assertFalse(p3_permissions.is_export_file_downloadable(legacy_jid, user="bod@crm.vn"))
				self.assertFalse(
					p3_permissions.export_job_has_permission(legacy_jid, "read", user="bod@crm.vn")
				)
				for api_mod in (p3_reporting, reporting_alias):
					with self.assertRaises(ForbiddenScope):
						api_mod.get_export_status(export_id=legacy_jid)
					with self.assertRaises(ForbiddenScope):
						api_mod.download_export(export_id=legacy_jid)
				self.assertEqual(self.h.get_value("CSKH Export Job", legacy_jid, "status"), "revoked")

			# Operational roles retain full scoped P3 reporting + drilldown + export!
			self._as_user("admin@crm.vn")
			eq_adm = p3_reporting.get_employee_quality(period_type="monthly", period_key="2026-10")
			self.assertTrue(eq_adm["allow_pii"])
			self.assertTrue(eq_adm["actor_scope"]["drilldown_allowed"])
			self.assertEqual(
				{r["employee_id"] for r in eq_adm["rows"]}, {"staff.a@crm.vn", "staff.other@crm.vn"}
			)
			dd_adm = p3_reporting.get_metric_drilldown(
				metric_code="CONTACT_ATTEMPT_COUNT",
				period_type="monthly",
				period_key="2026-10",
				scope_type="company",
			)
			self.assertTrue(dd_adm["ok"])
			self.assertEqual(dd_adm["pagination"]["total"], 2)

			self._as_user("mgr.north@crm.vn")
			eq_mgr = p3_reporting.get_employee_quality(period_type="monthly", period_key="2026-10")
			self.assertTrue(eq_mgr["allow_pii"])
			mgr_emp_ids = {r["employee_id"] for r in eq_mgr["rows"]}
			self.assertIn("staff.a@crm.vn", mgr_emp_ids)
			self.assertNotIn("staff.other@crm.vn", mgr_emp_ids)
			self.assertNotIn("mgr.other@crm.vn", mgr_emp_ids)
			dd_mgr = p3_reporting.get_metric_drilldown(
				metric_code="CONTACT_ATTEMPT_COUNT",
				period_type="monthly",
				period_key="2026-10",
				scope_type="team",
				scope_id="NODE-MGR-N",
			)
			self.assertTrue(dd_mgr["ok"])
			self.assertEqual(dd_mgr["pagination"]["total"], 1)
			with self.assertRaises(ForbiddenScope):
				p3_reporting.get_metric_drilldown(
					metric_code="CONTACT_ATTEMPT_COUNT",
					period_type="monthly",
					period_key="2026-10",
					scope_type="team",
					scope_id="NODE-MGR-O",
				)

			self._as_user("staff.a@crm.vn")
			eq_stf = p3_reporting.get_employee_quality(period_type="monthly", period_key="2026-10")
			self.assertEqual({r["employee_id"] for r in eq_stf["rows"]}, {"staff.a@crm.vn"})
			dd_stf = p3_reporting.get_metric_drilldown(
				metric_code="CONTACT_ATTEMPT_COUNT",
				period_type="monthly",
				period_key="2026-10",
				scope_type="employee",
				scope_id="staff.a@crm.vn",
			)
			self.assertTrue(dd_stf["ok"])
			self.assertEqual(dd_stf["pagination"]["total"], 1)
			with self.assertRaises(ForbiddenScope):
				p3_reporting.get_employee_quality(
					period_type="monthly", period_key="2026-10", employee="staff.other@crm.vn"
				)

			# Mode 2: P3 EXPLICITLY ENABLED via `frappe.conf`
			frappe.conf = frappe._dict(
				cskh_p3_enabled=True,
				cskh_p3_reporting_enabled=True,
				cskh_p3_export_enabled=True,
				cskh_p3_sla_enabled=True,
			)
			_assert_p3_active_contract("enabled")

			# Mode 3: P3 DISABLED via `frappe.conf` (and via DB `CSKH Policy.p3_reporting_enabled=0`),
			# verified under BOTH direct Python AND simulated HTTP `frappe.local.request`!
			prev_local_flags = getattr(frappe.local, "flags", None)
			prev_local_req = getattr(frappe.local, "request", None)
			frappe.local.flags = frappe._dict(in_test=True)
			frappe.conf = frappe._dict(cskh_p3_enabled=False, cskh_p3_reporting_enabled=False)
			try:
				self._as_user("bod@crm.vn")
				# RBAC denial on drilldown & detailed CSV MUST STILL return `403 ForbiddenScope` even when P3 is disabled!
				for api_mod in (p3_reporting, reporting_alias):
					with self.assertRaises(ForbiddenScope):
						api_mod.get_metric_drilldown(
							metric_code="CONTACT_ATTEMPT_COUNT",
							period_type="monthly",
							period_key="2026-10",
							include_pii=0,
						)
					with self.assertRaises(ForbiddenScope):
						api_mod.request_export(
							report_type="metric_drilldown",
							metric_code="CONTACT_ATTEMPT_COUNT",
							period_type="monthly",
							period_key="2026-10",
							include_pii=0,
						)

				# Aggregate read endpoints return `disabled_by_policy` in direct Python & raise `P3DisabledError` (503) over HTTP
				frappe.local.request = None
				eq_dis = p3_reporting.get_employee_quality(period_type="monthly", period_key="2026-10")
				self.assertFalse(eq_dis["reporting_enabled"])
				self.assertEqual(eq_dis["status"], "disabled_by_policy")
				opts_dis = reporting_alias.get_filter_options(period_type="monthly", period_key="2026-10")
				self.assertFalse(opts_dis["reporting_enabled"])
				self.assertEqual(opts_dis["status"], "disabled_by_policy")

				frappe.local.request = frappe._dict(method="POST")
				with self.assertRaises(P3DisabledError) as dis_http_ctx:
					p3_reporting.get_employee_quality(period_type="monthly", period_key="2026-10")
				self.assertEqual(dis_http_ctx.exception.http_status, 503)
				with self.assertRaises(P3DisabledError):
					reporting_alias.get_filter_options(period_type="monthly", period_key="2026-10")
				with self.assertRaises(P3DisabledError):
					p3_reporting.request_export(
						report_type="executive_overview", period_type="monthly", period_key="2026-10"
					)
				with self.assertRaises(P3DisabledError):
					p3_reporting.download_export(export_id=valid_postpatch_jid)
				self.assertFalse(
					p3_permissions.is_export_file_downloadable(valid_postpatch_jid, user="bod@crm.vn")
				)

				# Also verify DB `CSKH Policy.p3_reporting_enabled = 0` without `frappe.conf` overrides
				frappe.conf = frappe._dict()
				self.h.conn.execute("UPDATE `tabCSKH Policy` SET `p3_reporting_enabled` = 0")
				frappe.local.request = None
				eq_pol_dis = p3_reporting.get_employee_quality(period_type="monthly", period_key="2026-10")
				self.assertFalse(eq_pol_dis["reporting_enabled"])
				self.assertEqual(eq_pol_dis["status"], "disabled_by_policy")
				with self.assertRaises(ForbiddenScope):
					p3_reporting.get_metric_drilldown(
						metric_code="CONTACT_ATTEMPT_COUNT",
						period_type="monthly",
						period_key="2026-10",
						include_pii=0,
					)
			finally:
				self.h.conn.execute("UPDATE `tabCSKH Policy` SET `p3_reporting_enabled` = 1")
				frappe.local.request = prev_local_req
				frappe.local.flags = prev_local_flags
				frappe.conf = frappe._dict()

	def test_r1_to_r5_export_isolation_kpi_run_sync_rule_referrer_blocks_and_permlevel_protection(
		self,
	) -> None:
		"""R1-R5 E2E regression across test accounts (legacy & new exports, KPI Run sync, Rule/Referrer Desk/REST blocks, permlevel=1 protection & BOD aggregate health)."""
		import hashlib
		import io
		import json as _json
		import tempfile
		from unittest import mock

		import openpyxl

		from crm_cskh import hooks as cskh_hooks
		from crm_cskh import p1_permissions, p3_permissions, permissions, v6_permissions
		from crm_cskh.api import dashboard as dashboard_api
		from crm_cskh.api import distribution as distribution_api
		from crm_cskh.api import guarded_crm, p3_reporting
		from crm_cskh.api import reporting as reporting_alias
		from crm_cskh.api import run_history as run_history_api
		from crm_cskh.api import worker_intake as worker_intake_api
		from crm_cskh.api import workflow as workflow_api
		from crm_cskh.services import bod_anonymizer, kpi_runs, p3_export
		from crm_cskh.services.errors import Forbidden, ForbiddenScope

		# Ensure standard P3 policy is enabled and seed clean test dataset
		self.h.conn.execute("UPDATE `tabCSKH Policy` SET `p3_reporting_enabled` = 1")
		frappe.conf = frappe._dict()
		self.h.now = datetime(2026, 10, 20, 10, 0, 0)

		# Seed 2 workers (team north: staff.a, outside team: staff.other), 1 Referrer (PII), 1 Rule, 1 Distribution Run
		ref_doc = self.h.make_doc(
			{
				"doctype": "CSKH Referrer",
				"referrer_code": "CTV-R4-01",
				"full_name": "Nguyễn CTV Bí Mật R4",
				"phone": "+84988777666",
				"active": 1,
			}
		).insert()
		rule_doc = self.h.make_doc(
			{
				"doctype": "CSKH Assignment Rule",
				"campaign": "CAMP-KCN-01",
				"user": "staff.a@crm.vn",
				"team": "NODE-MGR-N",
				"weight": 50,
				"capacity_limit": 20,
				"enabled": 1,
			}
		).insert()
		imp_batch = self.h.make_doc(
			{
				"doctype": "CSKH Import Batch",
				"file_name": "r5-secret-batch.xlsx",
				"status": "completed",
			}
		).insert()
		dist_run = self.h.make_doc(
			{
				"doctype": "CSKH Distribution Run",
				"campaign": "CAMP-KCN-01",
				"idempotency_key": "r5-dist-run-01",
				"rule_version": 1,
				"selection_fingerprint": "fp-r5-01",
				"status": "completed",
				"progress": 2,
				"requested_by": "admin@crm.vn",
				"import_batch": imp_batch.name,
				"team_scope": "NODE-MGR-N",
				"preview_json": _json.dumps({"total_matched": 2, "eligible_count": 2}),
				"actual_json": _json.dumps(
					{
						"total_matched": 2,
						"created": 2,
						"assigned": {"staff.a@crm.vn": 1, "staff.other@crm.vn": 1},
					}
				),
				"state_json": _json.dumps({"offset": 2}),
			}
		).insert()

		for idx, (uid, wname, phone) in enumerate(
			(
				("staff.a@crm.vn", "Lê Công Nhân R1A", "0912000101"),
				("staff.other@crm.vn", "Phạm Công Nhân R1B", "0912000102"),
			),
			start=1,
		):
			lid = f"LEAD-R1R5-{idx}"
			wid = f"WI-R1R5-{idx}"
			self.h.make_doc(
				{
					"doctype": "CRM Lead",
					"name": lid,
					"first_name": wname,
					"lead_name": wname,
					"mobile_no": phone,
					"lead_owner": uid,
					"cskh_worker_code": f"WKR-R1R5-{idx}",
					"cskh_initial_source_group": "facebook_ads",
					"cskh_initial_source_detail": "Fanpage VSIP",
				}
			).insert()
			self.h.make_doc(
				{
					"doctype": "CSKH Work Item",
					"name": wid,
					"campaign": "CAMP-KCN-01",
					"lead": lid,
					"status": "in_progress",
					"assigned_to": uid,
					"assigned_at": "2026-10-10 08:00:00",
					"cycle_number": 1,
					"cycle_source_group": "facebook_ads",
					"acquisition_channel": "Fanpage VSIP",
					"referrer": ref_doc.name,
					"worker_stage": "new_contact",
					"attempt_count": 1,
					"connected_attempt_count": 1,
				}
			).insert()

		# Seed KPI Runs for R2 & P3 aggregate exports
		run_pub_all = self.h.make_doc(
			{
				"doctype": "CSKH KPI Run",
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"campaign_filter": "",
				"target_scope_type": "all",
				"target_scope_id": "__company__",
				"run_mode": "full",
				"status": "completed",
				"metric_version": "cskh-metrics-v2",
				"as_of": "2026-10-20 09:00:00",
				"is_latest_published": 1,
				"requested_by": "admin@crm.vn",
			}
		).insert()
		run_pub_team = self.h.make_doc(
			{
				"doctype": "CSKH KPI Run",
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"campaign_filter": "",
				"target_scope_type": "team",
				"target_scope_id": "NODE-MGR-N",
				"run_mode": "incremental",
				"status": "completed",
				"metric_version": "cskh-metrics-v2",
				"as_of": "2026-10-20 09:05:00",
				"is_latest_published": 1,
				"requested_by": "mgr.north@crm.vn",
			}
		).insert()
		run_old_superseded = self.h.make_doc(
			{
				"doctype": "CSKH KPI Run",
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"campaign_filter": "",
				"target_scope_type": "all",
				"target_scope_id": "__company__",
				"run_mode": "full",
				"status": "completed",
				"metric_version": "cskh-metrics-v2",
				"as_of": "2026-10-19 09:00:00",
				"is_latest_published": 0,
				"requested_by": "admin@crm.vn",
			}
		).insert()
		run_queued = self.h.make_doc(
			{
				"doctype": "CSKH KPI Run",
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"campaign_filter": "",
				"target_scope_type": "all",
				"target_scope_id": "__company__",
				"run_mode": "full",
				"status": "queued",
				"metric_version": "cskh-metrics-v2",
				"is_latest_published": 1,
				"requested_by": "admin@crm.vn",
			}
		).insert()
		run_failed = self.h.make_doc(
			{
				"doctype": "CSKH KPI Run",
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"campaign_filter": "",
				"target_scope_type": "all",
				"target_scope_id": "__company__",
				"run_mode": "full",
				"status": "failed",
				"metric_version": "cskh-metrics-v2",
				"is_latest_published": 1,
				"requested_by": "admin@crm.vn",
			}
		).insert()
		run_emp_pub = self.h.make_doc(
			{
				"doctype": "CSKH KPI Run",
				"period_type": "monthly",
				"period_key": "2026-10",
				"from_date": "2026-10-01",
				"to_date": "2026-10-31",
				"campaign_filter": "",
				"target_scope_type": "employee",
				"target_scope_id": "staff.a@crm.vn",
				"run_mode": "incremental",
				"status": "completed",
				"metric_version": "cskh-metrics-v2",
				"as_of": "2026-10-20 09:10:00",
				"is_latest_published": 1,
				"requested_by": "mgr.north@crm.vn",
			}
		).insert()

		snap_metrics_json = _json.dumps(
			{
				"PROCESS_SCORE": {
					"value": 88.0,
					"numerator": 88,
					"denominator": 100,
					"unit": "score",
					"status": "provisional",
				},
				"CONTACT_ATTEMPT_COUNT": {
					"value": 2,
					"numerator": 2,
					"denominator": 2,
					"unit": "count",
					"status": "ok",
				},
			}
		)
		for stype, sid, slabel, pteam, plabel in (
			("company", "__company__", "Toàn công ty", None, None),
			("team", "NODE-MGR-N", "Nhóm Miền Bắc", None, None),
			("employee", "staff.a@crm.vn", "Staff A", "NODE-MGR-N", "Nhóm Miền Bắc"),
			("employee", "staff.other@crm.vn", "Staff Other", "NODE-OTHER", "Nhóm Miền Nam"),
		):
			self.h.make_doc(
				{
					"doctype": "CSKH KPI Snapshot",
					"kpi_run": run_pub_all.name,
					"period_type": "monthly",
					"period_key": "2026-10",
					"from_date": "2026-10-01",
					"to_date": "2026-10-31",
					"campaign_filter": "",
					"lead_source_filter": "",
					"scope_type": stype,
					"scope_id": sid,
					"scope_label": slabel,
					"parent_team_id": pteam,
					"parent_team_label": plabel,
					"metric_version": "cskh-metrics-v2",
					"is_latest_published": 1,
					"active_staff_count": 2 if stype == "company" else 1,
					"distinct_work_items": 2 if stype == "company" else 1,
					"work_items_touched": 2 if stype == "company" else 1,
					"contact_attempt_count": 2 if stype == "company" else 1,
					"connected_attempt_count": 2 if stype == "company" else 1,
					"metrics_json": snap_metrics_json,
					"attempt_breakdown_json": _json.dumps({"total": 2, "verified": 1, "self_reported": 1}),
					"exclusion_counts_json": _json.dumps({}),
					"score_components_json": _json.dumps({}),
					"trend_series_json": _json.dumps([]),
					"extra_json": _json.dumps({}),
				}
			).insert()

		code_a, label_a = bod_anonymizer.anonymize_staff_identity("staff.a@crm.vn")
		code_o, label_o = bod_anonymizer.anonymize_staff_identity("staff.other@crm.vn")

		# ==================================================================
		# R1: Export API isolation, file ownership/binding & legacy BOD proof
		# ==================================================================
		with tempfile.TemporaryDirectory() as tmpdir:
			priv_dir = os.path.join(tmpdir, "private", "files")
			os.makedirs(priv_dir, exist_ok=True)
			with (
				mock.patch.object(
					frappe,
					"get_site_path",
					side_effect=lambda *parts: os.path.join(tmpdir, *parts),
					create=True,
				),
				mock.patch.object(frappe, "set_user", side_effect=self._as_user),
			):
				# 1a. Valid NEW Marketing XLSX exports for BOD, Manager & Staff
				self._as_user("bod@crm.vn")
				bod_ov_exp = mkt_rpc.export_marketing_excel(
					export_target="overview_per_cskh", date_from="2026-10-01", date_to="2026-10-31"
				)
				bod_coh_exp = mkt_rpc.export_marketing_excel(
					export_target="placement_cohort", date_from="2026-10-01", date_to="2026-10-31"
				)
				bod_dd_exp = mkt_rpc.export_marketing_excel(
					export_target="drilldown",
					metric_key="active_cycles_now",
					date_from="2026-10-01",
					date_to="2026-10-31",
				)
				# Verify File binding & BOD anonymization proof persisted on job + File
				bod_job_row = self.h.get_value(
					"CSKH Export Job",
					bod_ov_exp["job_id"],
					["report_type", "export_format", "file_doc", "filter_payload_json"],
					as_dict=True,
				)
				self.assertEqual(bod_job_row["report_type"], "marketing_cskh_overview")
				self.assertEqual(bod_job_row["export_format"], "xlsx")
				bod_payload = _json.loads(bod_job_row["filter_payload_json"])
				self.assertTrue(bod_payload["bod_staff_anonymized"])
				self.assertGreaterEqual(bod_payload["bod_export_policy_version"], 2)
				self.assertIs(bod_payload["allow_pii"], False)
				self.assertEqual(bod_payload["actor_role_profile"], "bod")
				self.assertTrue(bod_payload.get("sha256"))
				bod_file_row = self.h.get_value(
					"File",
					bod_job_row["file_doc"],
					["owner", "is_private", "attached_to_doctype", "attached_to_name"],
					as_dict=True,
				)
				self.assertEqual(bod_file_row["owner"], "Administrator")
				self.assertEqual(bod_file_row["is_private"], 1)
				self.assertEqual(bod_file_row["attached_to_doctype"], "CSKH Export Job")
				self.assertEqual(bod_file_row["attached_to_name"], bod_ov_exp["job_id"])

				# BOD downloads all 3 new valid Marketing XLSX files cleanly via download_marketing_export
				for valid_bod_exp in (bod_ov_exp, bod_coh_exp, bod_dd_exp):
					dl_ok = mkt_rpc.download_marketing_export(job_id=valid_bod_exp["job_id"])
					self.assertTrue(dl_ok["content"].startswith(b"PK\x03\x04"))
					wb = openpyxl.load_workbook(io.BytesIO(dl_ok["content"]))
					all_text = " ".join(
						str(c or "")
						for ws in wb.worksheets
						for row in ws.iter_rows(values_only=True)
						for c in row
					)
					for secret in (
						"staff.a@crm.vn",
						"staff.other@crm.vn",
						"Lê Công Nhân R1A",
						"Phạm Công Nhân R1B",
						"0912000101",
						"0912000102",
						"Nguyễn CTV Bí Mật R4",
						"0988777666",
					):
						self.assertNotIn(secret, all_text)
				wb_ov = openpyxl.load_workbook(
					io.BytesIO(mkt_rpc.download_marketing_export(job_id=bod_ov_exp["job_id"])["content"])
				)
				ov_txt = " ".join(
					str(c or "") for r in wb_ov["Tong_Quan_CSKH"].iter_rows(values_only=True) for c in r
				)
				self.assertIn(code_a, ov_txt)
				self.assertIn(label_a, ov_txt)
				self.assertIn(code_o, ov_txt)
				self.assertIn(label_o, ov_txt)

				# Raw `/private/files/...` ACL must still block Marketing XLSX for ALL non-system roles
				bod_fdoc = self.h.get_doc("File", bod_job_row["file_doc"])
				for non_sys in ("bod@crm.vn", "mgr.north@crm.vn", "staff.a@crm.vn", "admin@crm.vn"):
					self.assertFalse(permissions.linked_lead_has_permission(bod_fdoc, "read", user=non_sys))
					self.assertFalse(
						p3_permissions.is_export_file_downloadable(bod_ov_exp["job_id"], user=non_sys)
					)
				self.assertIsNone(
					permissions.linked_lead_has_permission(bod_fdoc, "read", user="Administrator")
				)

				# Operational roles download their own valid Marketing XLSX cleanly
				self._as_user("mgr.north@crm.vn")
				mgr_ov_exp = mkt_rpc.export_marketing_excel(
					export_target="overview_per_cskh", date_from="2026-10-01", date_to="2026-10-31"
				)
				self.assertTrue(
					mkt_rpc.download_marketing_export(job_id=mgr_ov_exp["job_id"])["content"].startswith(
						b"PK\x03\x04"
					)
				)
				self._as_user("staff.a@crm.vn")
				staff_ov_exp = mkt_rpc.export_marketing_excel(
					export_target="overview_per_cskh", date_from="2026-10-01", date_to="2026-10-31"
				)
				self.assertTrue(
					mkt_rpc.download_marketing_export(job_id=staff_ov_exp["job_id"])["content"].startswith(
						b"PK\x03\x04"
					)
				)

				# 1b. Valid NEW P3 aggregate CSV exports for BOD & Manager on P3 APIs (primary & alias)
				self._as_user("bod@crm.vn")
				p3_bod_eq = p3_reporting.request_export(
					report_type="employee_quality", period_type="monthly", period_key="2026-10"
				)
				p3_bod_exec = p3_reporting.request_export(
					report_type="executive_overview", period_type="monthly", period_key="2026-10"
				)
				self.assertEqual(
					p3_export.execute_export_job_now(p3_bod_eq["export_id"])["status"], "completed"
				)
				self.assertEqual(
					p3_export.execute_export_job_now(p3_bod_exec["export_id"])["status"], "completed"
				)
				self._as_user("bod@crm.vn")
				frappe.local.response = frappe._dict()
				dl_p3_eq = p3_reporting.download_export(export_id=p3_bod_eq["export_id"])
				self.assertTrue(dl_p3_eq["ok"])
				csv_eq_text = frappe.local.response["filecontent"].decode("utf-8")
				self.assertIn(code_a, csv_eq_text)
				self.assertNotIn("staff.a@crm.vn", csv_eq_text)
				self.assertTrue(reporting_alias.download_export(export_id=p3_bod_exec["export_id"])["ok"])

				self._as_user("mgr.north@crm.vn")
				p3_mgr_tc = p3_reporting.request_export(
					report_type="team_comparison",
					period_type="monthly",
					period_key="2026-10",
					scope_type="team",
					scope_id="NODE-MGR-N",
				)
				self.assertEqual(
					p3_export.execute_export_job_now(p3_mgr_tc["export_id"])["status"], "completed"
				)
				self._as_user("mgr.north@crm.vn")
				self.assertTrue(p3_reporting.download_export(export_id=p3_mgr_tc["export_id"])["ok"])

				# 1c. Cross-API isolation: P3 CSV job rejected on download_marketing_export; Marketing XLSX job rejected on P3 download_export/get_export_status!
				for cross_actor, p3_jid, mkt_jid in (
					("bod@crm.vn", p3_bod_eq["export_id"], bod_ov_exp["job_id"]),
					("bod@crm.vn", p3_bod_exec["export_id"], bod_coh_exp["job_id"]),
					("admin@crm.vn", p3_bod_eq["export_id"], bod_ov_exp["job_id"]),
					("mgr.north@crm.vn", p3_mgr_tc["export_id"], mgr_ov_exp["job_id"]),
				):
					self._as_user(cross_actor)
					with self.assertRaises(Forbidden):
						mkt_rpc.download_marketing_export(job_id=p3_jid)
					for p3_mod in (p3_reporting, reporting_alias):
						with self.assertRaises(ForbiddenScope):
							p3_mod.download_export(export_id=mkt_jid)
						with self.assertRaises(ForbiddenScope):
							p3_mod.get_export_status(export_id=mkt_jid)

				# 1d. Legacy / pre-patch BOD Marketing XLSX files MUST be blocked & revoked!
				self._as_user("bod@crm.vn")
				valid_xlsx_bytes = mkt_rpc.download_marketing_export(job_id=bod_ov_exp["job_id"])["content"]
				valid_sha = hashlib.sha256(valid_xlsx_bytes).hexdigest()

				def _seed_bod_mkt_job(
					tag: str,
					*,
					payload_obj: dict,
					file_bytes: bytes = valid_xlsx_bytes,
					file_name: str | None = None,
					file_owner: str = "Administrator",
					is_private: int = 1,
					attach_dt: str | None = "CSKH Export Job",
					attach_dn: str | None = "__SELF__",
					job_file_url_override: str | None = None,
					scope_type: str = "company",
					scope_id: str = "",
					includes_pii: int = 0,
					export_format: str = "xlsx",
					report_type: str = "marketing_cskh_overview",
				) -> str:
					fn = file_name or f"cskh-marketing-legacy-{tag}.xlsx"
					furl = f"/private/files/{fn}"
					fdoc_rec = self.h.make_doc(
						{
							"doctype": "File",
							"file_name": fn,
							"file_url": furl,
							"is_private": is_private,
							"owner": file_owner,
							"content": file_bytes,
						}
					).insert()
					self.h.file_blobs[fdoc_rec.name] = file_bytes
					jdoc_rec = self.h.make_doc(
						{
							"doctype": "CSKH Export Job",
							"report_type": report_type,
							"export_format": export_format,
							"scope_type": scope_type,
							"scope_id": scope_id,
							"includes_pii": includes_pii,
							"requested_by": "bod@crm.vn",
							"status": "completed",
							"row_count": 2,
							"expires_at": "2026-10-21 10:00:00",
							"file_doc": fdoc_rec.name,
							"file_url": job_file_url_override or furl,
							"filter_payload_json": _json.dumps(payload_obj, ensure_ascii=False),
						}
					).insert()
					eff_dn = jdoc_rec.name if attach_dn == "__SELF__" else attach_dn
					self.h.set_value(
						"File",
						fdoc_rec.name,
						{"attached_to_doctype": attach_dt, "attached_to_name": eff_dn},
						update_modified=False,
					)
					return str(jdoc_rec.name)

				legacy_no_proof = _seed_bod_mkt_job(
					"no-proof",
					payload_obj={
						"export_target": "overview_per_cskh",
						"allow_pii": False,
						"sha256": valid_sha,
					},
				)
				legacy_old_ver = _seed_bod_mkt_job(
					"old-ver",
					payload_obj={
						"actor_role_profile": "bod",
						"allow_pii": False,
						"bod_staff_anonymized": True,
						"bod_export_policy_version": 1,
						"sha256": valid_sha,
					},
				)
				legacy_raw_emp_scope = _seed_bod_mkt_job(
					"raw-emp",
					scope_type="employee",
					scope_id="staff.a@crm.vn",
					payload_obj={
						"actor_role_profile": "bod",
						"allow_pii": False,
						"bod_staff_anonymized": True,
						"bod_export_policy_version": 2,
						"sha256": valid_sha,
					},
				)
				legacy_no_sha = _seed_bod_mkt_job(
					"no-sha",
					payload_obj={
						"actor_role_profile": "bod",
						"allow_pii": False,
						"bod_staff_anonymized": True,
						"bod_export_policy_version": 2,
					},
				)

				self._as_user("bod@crm.vn")
				for legacy_jid in (legacy_no_proof, legacy_old_ver, legacy_raw_emp_scope, legacy_no_sha):
					with self.assertRaises(Forbidden):
						mkt_rpc.download_marketing_export(job_id=legacy_jid)
					self.assertEqual(
						self.h.get_value("CSKH Export Job", legacy_jid, "status"),
						"revoked",
					)

				# 1e. File ownership, attachment binding, privacy, format & SHA-256 tamper rejections
				good_bod_payload = {
					"actor_role_profile": "bod",
					"allow_pii": False,
					"bod_staff_anonymized": True,
					"bod_export_policy_version": 2,
					"sha256": valid_sha,
				}
				bad_owner_jid = _seed_bod_mkt_job(
					"bad-owner", payload_obj=good_bod_payload, file_owner="staff.a@crm.vn"
				)
				unbound_file_jid = _seed_bod_mkt_job(
					"unbound", payload_obj=good_bod_payload, attach_dt=None, attach_dn=None
				)
				wrong_job_attach_jid = _seed_bod_mkt_job(
					"wrong-attach",
					payload_obj=good_bod_payload,
					attach_dt="CSKH Export Job",
					attach_dn="OTHER-JOB-ID",
				)
				public_file_jid = _seed_bod_mkt_job("public", payload_obj=good_bod_payload, is_private=0)
				url_mismatch_jid = _seed_bod_mkt_job(
					"url-mismatch",
					payload_obj=good_bod_payload,
					job_file_url_override="/private/files/other.xlsx",
				)
				csv_disguised_jid = _seed_bod_mkt_job(
					"csv-bytes",
					payload_obj={
						**good_bod_payload,
						"sha256": hashlib.sha256(b"col1,col2\n1,2\n").hexdigest(),
					},
					file_bytes=b"col1,col2\n1,2\n",
				)
				tampered_sha_jid = _seed_bod_mkt_job(
					"tampered-sha",
					payload_obj=good_bod_payload,
					file_bytes=valid_xlsx_bytes + b"TAMPER",
				)
				bad_ext_jid = _seed_bod_mkt_job(
					"bad-ext", payload_obj=good_bod_payload, file_name="cskh-marketing-bad.csv"
				)
				for bad_jid in (
					bad_owner_jid,
					unbound_file_jid,
					wrong_job_attach_jid,
					public_file_jid,
					url_mismatch_jid,
					csv_disguised_jid,
					tampered_sha_jid,
					bad_ext_jid,
					mgr_ov_exp["job_id"],
				):
					with self.assertRaises(Forbidden):
						mkt_rpc.download_marketing_export(job_id=bad_jid)

		# ==================================================================
		# R2: Synchronize get_kpi_run_status with CSKH KPI Run read perms
		# ==================================================================
		self._as_user("bod@crm.vn")
		bod_cond_sql = p3_permissions.kpi_run_query_conditions(user="bod@crm.vn")
		visible_bod_runs = {
			str(r["name"])
			for r in self.h.sql(f"SELECT `name` FROM `tabCSKH KPI Run` WHERE {bod_cond_sql}", as_dict=True)
		}
		self.assertEqual(visible_bod_runs, {run_pub_all.name, run_pub_team.name})

		# Allowed latest published aggregate runs across primary API, alias & has_permission
		for ok_rid in (run_pub_all.name, run_pub_team.name):
			self.assertTrue(
				p3_permissions.kpi_run_has_permission(doc=ok_rid, ptype="read", user="bod@crm.vn")
			)
			st1 = p3_reporting.get_run_status(run_id=ok_rid)
			st2 = reporting_alias.get_run_status(run_id=ok_rid)
			self.assertEqual(st1["run_id"], ok_rid)
			self.assertEqual(st2["run_id"], ok_rid)
			self.assertNotIn("requested_by", st1)

		# Denied runs (superseded, queued, failed, employee-scoped, nonexistent) with identical zero-oracle message
		oracle_msgs: set[str] = set()
		for denied_rid in (
			run_old_superseded.name,
			run_queued.name,
			run_failed.name,
			run_emp_pub.name,
			"KPI-RUN-DOES-NOT-EXIST",
		):
			if denied_rid != "KPI-RUN-DOES-NOT-EXIST":
				self.assertFalse(
					p3_permissions.kpi_run_has_permission(doc=denied_rid, ptype="read", user="bod@crm.vn")
				)
			for p3_mod in (p3_reporting, reporting_alias):
				with self.assertRaises(ForbiddenScope) as r2_ctx:
					p3_mod.get_run_status(run_id=denied_rid)
				oracle_msgs.add(str(r2_ctx.exception))
		self.assertEqual(len(oracle_msgs), 1, f"R2 zero-oracle violation: {oracle_msgs}")

		# `get_filter_options` revisions for BOD also restricted to latest published aggregate runs only!
		bod_opts = p3_reporting.get_filter_options(period_type="monthly", period_key="2026-10")
		bod_rev_ids = {r["run_id"] for r in bod_opts["revisions"]}
		self.assertEqual(bod_rev_ids, {run_pub_all.name, run_pub_team.name})

		# Operational roles preserved: Admin reads ALL 6 runs; Manager reads own team & employee runs, denied company run; Staff denied all!
		self._as_user("admin@crm.vn")
		for any_rid in (
			run_pub_all.name,
			run_pub_team.name,
			run_old_superseded.name,
			run_queued.name,
			run_failed.name,
			run_emp_pub.name,
		):
			self.assertTrue(
				p3_permissions.kpi_run_has_permission(doc=any_rid, ptype="read", user="admin@crm.vn")
			)
			self.assertEqual(kpi_runs.get_kpi_run_status(any_rid, actor="admin@crm.vn")["run_id"], any_rid)

		self._as_user("mgr.north@crm.vn")
		self.assertEqual(
			kpi_runs.get_kpi_run_status(run_pub_team.name, actor="mgr.north@crm.vn")["run_id"],
			run_pub_team.name,
		)
		self.assertEqual(
			kpi_runs.get_kpi_run_status(run_emp_pub.name, actor="mgr.north@crm.vn")["run_id"],
			run_emp_pub.name,
		)
		with self.assertRaises(ForbiddenScope):
			kpi_runs.get_kpi_run_status(run_pub_all.name, actor="mgr.north@crm.vn")

		self._as_user("staff.a@crm.vn")
		with self.assertRaises(ForbiddenScope):
			kpi_runs.get_kpi_run_status(run_emp_pub.name, actor="staff.a@crm.vn")

		# ==================================================================
		# R3 & R4: Block BOD on CSKH Assignment Rule & CSKH Referrer Desk/REST
		# ==================================================================
		dt_root = os.path.join(_APP_ROOT, "crm_cskh", "crm_cskh", "doctype")
		with open(
			os.path.join(dt_root, "cskh_assignment_rule", "cskh_assignment_rule.json"), encoding="utf-8"
		) as fh:
			rule_meta = _json.load(fh)
		with open(os.path.join(dt_root, "cskh_referrer", "cskh_referrer.json"), encoding="utf-8") as fh:
			ref_meta = _json.load(fh)

		rule_read_roles = {p["role"] for p in rule_meta.get("permissions", []) if p.get("read")}
		ref_read_roles = {p["role"] for p in ref_meta.get("permissions", []) if p.get("read")}
		self.assertNotIn("CSKH BOD Viewer", rule_read_roles)
		self.assertEqual(rule_read_roles, {"System Manager", "CSKH CRM Admin", "Sales Manager"})
		self.assertNotIn("CSKH BOD Viewer", ref_read_roles)
		self.assertEqual(ref_read_roles, {"System Manager", "CSKH CRM Admin", "Sales Manager", "Sales User"})

		# Hooks & GUARDED_SEARCH_DOCTYPES synchronized
		self.assertEqual(
			cskh_hooks.permission_query_conditions["CSKH Assignment Rule"],
			"crm_cskh.p1_permissions.rule_query_conditions",
		)
		self.assertEqual(
			cskh_hooks.has_permission["CSKH Assignment Rule"],
			"crm_cskh.p1_permissions.rule_has_permission",
		)
		self.assertEqual(
			cskh_hooks.permission_query_conditions["CSKH Referrer"],
			"crm_cskh.v6_permissions.referrer_query_conditions",
		)
		self.assertEqual(
			cskh_hooks.has_permission["CSKH Referrer"],
			"crm_cskh.v6_permissions.referrer_has_permission",
		)
		self.assertIn("CSKH Assignment Rule", guarded_crm.GUARDED_SEARCH_DOCTYPES)
		self.assertIn("CSKH Referrer", guarded_crm.GUARDED_SEARCH_DOCTYPES)

		# Hook evaluation for BOD & Guest: 1=0 for list queries (WITHOUT passing `doctype`!), False for doc=None, docname, and Document!
		for denied_u in ("bod@crm.vn", "Guest"):
			self.assertEqual(p1_permissions.rule_query_conditions(user=denied_u), "1=0")
			self.assertFalse(p1_permissions.rule_has_permission(None, "read", user=denied_u))
			self.assertFalse(p1_permissions.rule_has_permission(rule_doc.name, "read", user=denied_u))
			self.assertFalse(p1_permissions.rule_has_permission(rule_doc, "read", user=denied_u))
			self.assertEqual(v6_permissions.referrer_query_conditions(user=denied_u), "1=0")
			self.assertFalse(v6_permissions.referrer_has_permission(None, "read", user=denied_u))
			self.assertFalse(v6_permissions.referrer_has_permission(ref_doc.name, "read", user=denied_u))
			self.assertFalse(v6_permissions.referrer_has_permission(ref_doc, "read", user=denied_u))

		# Operational roles preserved on Assignment Rule & Referrer
		for op_rule_u in ("Administrator", "admin@crm.vn"):
			self.assertEqual(p1_permissions.rule_query_conditions(user=op_rule_u), "")
			self.assertIsNone(p1_permissions.rule_has_permission(rule_doc, "read", user=op_rule_u))
		self.assertNotEqual(p1_permissions.rule_query_conditions(user="mgr.north@crm.vn"), "1=0")
		self.assertIsNone(p1_permissions.rule_has_permission(rule_doc, "read", user="mgr.north@crm.vn"))
		self.assertEqual(p1_permissions.rule_query_conditions(user="staff.a@crm.vn"), "1=0")
		self.assertFalse(p1_permissions.rule_has_permission(rule_doc, "read", user="staff.a@crm.vn"))

		for op_ref_u in ("Administrator", "admin@crm.vn", "mgr.north@crm.vn", "staff.a@crm.vn"):
			self.assertEqual(v6_permissions.referrer_query_conditions(user=op_ref_u), "")
			self.assertIsNone(v6_permissions.referrer_has_permission(None, "read", user=op_ref_u))
			self.assertIsNone(v6_permissions.referrer_has_permission(ref_doc, "read", user=op_ref_u))

		# ==================================================================
		# R5: Protect requested_by (Distribution Run, KPI Run) & import_batch (Distribution Run)
		# ==================================================================
		with open(
			os.path.join(dt_root, "cskh_distribution_run", "cskh_distribution_run.json"), encoding="utf-8"
		) as fh:
			dist_meta = _json.load(fh)
		with open(os.path.join(dt_root, "cskh_kpi_run", "cskh_kpi_run.json"), encoding="utf-8") as fh:
			kpi_meta = _json.load(fh)

		dist_fields = {f["fieldname"]: f for f in dist_meta.get("fields", [])}
		kpi_fields = {f["fieldname"]: f for f in kpi_meta.get("fields", [])}
		self.assertEqual(dist_fields["requested_by"].get("permlevel"), 1)
		self.assertEqual(dist_fields["import_batch"].get("permlevel"), 1)
		self.assertEqual(kpi_fields["requested_by"].get("permlevel"), 1)

		self.assertIn("requested_by", p1_permissions.PERMLEVEL_PROTECTED_FIELDS["CSKH Distribution Run"])
		self.assertIn("import_batch", p1_permissions.PERMLEVEL_PROTECTED_FIELDS["CSKH Distribution Run"])
		self.assertIn("requested_by", p1_permissions.PERMLEVEL_PROTECTED_FIELDS["CSKH KPI Run"])

		for dt_check, fld_check in (
			("CSKH Distribution Run", "requested_by"),
			("CSKH Distribution Run", "import_batch"),
			("CSKH KPI Run", "requested_by"),
		):
			self.assertTrue(p1_permissions.can_read_protected_field(dt_check, fld_check, "Administrator"))
			self.assertTrue(p1_permissions.can_read_protected_field(dt_check, fld_check, "admin@crm.vn"))
			for restricted_u in ("bod@crm.vn", "mgr.north@crm.vn", "staff.a@crm.vn", "Guest"):
				self.assertFalse(p1_permissions.can_read_protected_field(dt_check, fld_check, restricted_u))
				with self.assertRaises(frappe.PermissionError):
					p1_permissions.validate_p1_filter_fields(
						dt_check, filters={fld_check: "admin@crm.vn"}, user=restricted_u
					)
				with self.assertRaises(frappe.PermissionError):
					p1_permissions.validate_p1_filter_fields(
						dt_check, filters=[[fld_check, "like", "%"]], user=restricted_u
					)

		# Verify guarded_crm.client_get_value & validate_link strip protected fields for BOD while keeping them for Admin
		def _fake_get_attr(path: str):
			if path == "frappe.client.get_value":
				return lambda dt, fn, **kw: frappe._dict(
					name=dist_run.name,
					status="completed",
					requested_by="admin@crm.vn",
					import_batch=imp_batch.name,
				)
			return lambda dt, dn, fields=None: frappe._dict(
				name=dn,
				status="completed",
				requested_by="admin@crm.vn",
				import_batch=imp_batch.name,
			)

		self._as_user("bod@crm.vn")
		with mock.patch.object(frappe, "get_attr", side_effect=_fake_get_attr, create=True):
			bod_gv = guarded_crm.client_get_value(
				"CSKH Distribution Run",
				["name", "status", "requested_by", "import_batch"],
				filters=dist_run.name,
			)
			self.assertEqual(bod_gv.get("status"), "completed")
			self.assertNotIn("requested_by", bod_gv)
			self.assertNotIn("import_batch", bod_gv)
			bod_gv_only_secret = guarded_crm.client_get_value(
				"CSKH KPI Run", ["requested_by"], filters=run_pub_all.name
			)
			self.assertEqual(bod_gv_only_secret, {})
			with mock.patch.object(frappe, "has_permission", return_value=True, create=True):
				bod_vl = guarded_crm.validate_link(
					"CSKH Distribution Run", dist_run.name, fields=["status", "requested_by", "import_batch"]
				)
			self.assertEqual(bod_vl.get("status"), "completed")
			self.assertNotIn("requested_by", bod_vl)
			self.assertNotIn("import_batch", bod_vl)
			# Admin CAN still read protected fields through `guarded_crm.client_get_value`
			self._as_user("admin@crm.vn")
			adm_gv = guarded_crm.client_get_value(
				"CSKH Distribution Run",
				["name", "status", "requested_by", "import_batch"],
				filters=dist_run.name,
			)
			self.assertEqual(adm_gv.get("requested_by"), "admin@crm.vn")
			self.assertEqual(adm_gv.get("import_batch"), imp_batch.name)

		# Verify ALL BOD aggregate dashboards/summaries STILL work cleanly with 0 PII & no requested_by/import_batch leaks!
		self._as_user("bod@crm.vn")
		bod_mkt_ov = mkt_rpc.get_cskh_overview(date_from="2026-10-01", date_to="2026-10-31")
		bod_mkt_coh = mkt_rpc.get_placement_cohort_report(date_from="2026-10-01", date_to="2026-10-31")
		bod_dash_dist = dashboard_api.distribution()
		with mock.patch.object(frappe, "get_system_settings", return_value="Asia/Ho_Chi_Minh", create=True):
			bod_prog = workflow_api.progress_summary()
			bod_acc = worker_intake_api.acceptance_board(date_from="2026-10-01", date_to="2026-10-31")
		bod_rh = run_history_api.runs()
		bod_dr = distribution_api.get_run(run_id=dist_run.name)
		bod_p3_exec = p3_reporting.get_executive_overview(period_type="monthly", period_key="2026-10")
		bod_p3_team = p3_reporting.get_team_comparison(period_type="monthly", period_key="2026-10")
		bod_p3_emp = p3_reporting.get_employee_quality(period_type="monthly", period_key="2026-10")

		self.assertFalse(bod_mkt_ov["allow_pii"])
		self.assertEqual({r["staff"] for r in bod_mkt_ov["per_cskh_rows"]}, {code_a, code_o})
		self.assertFalse(bod_mkt_coh["allow_pii"])
		self.assertFalse(bod_dash_dist["allow_pii"])
		self.assertFalse(bod_prog["allow_pii"])
		self.assertFalse(bod_acc["allow_pii"])
		self.assertGreaterEqual(len(bod_rh["items"]), 1)
		for rh_item in bod_rh["items"]:
			self.assertIsNone(rh_item.get("import_batch"))
			self.assertNotIn("requested_by", rh_item)
		self.assertIsNone(bod_dr["run_id"])
		self.assertNotIn("requested_by", bod_dr)
		self.assertNotIn("import_batch", bod_dr)
		self.assertTrue(bod_p3_exec["ok"])
		self.assertTrue(bod_p3_team["ok"])
		self.assertTrue(bod_p3_emp["ok"])
		self.assertEqual({r["employee_id"] for r in bod_p3_emp["rows"]}, {code_a, code_o})

		bod_agg_dump = _json.dumps(
			[
				bod_mkt_ov,
				bod_mkt_coh,
				bod_dash_dist,
				bod_prog,
				bod_acc,
				bod_rh,
				bod_dr,
				bod_p3_exec,
				bod_p3_team,
				bod_p3_emp,
			],
			ensure_ascii=False,
			default=str,
		)
		for forbidden_str in (
			"admin@crm.vn",
			"staff.a@crm.vn",
			"staff.other@crm.vn",
			"mgr.north@crm.vn",
			imp_batch.name,
			"Lê Công Nhân R1A",
			"Phạm Công Nhân R1B",
			"Nguyễn CTV Bí Mật R4",
			"0912000101",
			"0988777666",
		):
			self.assertNotIn(forbidden_str, bod_agg_dump)

	def test_bod_filter_options_teams_anonymizes_hierarchy_full_name_from_user_and_preserves_team_filtering(
		self,
	) -> None:
		"""Regression: Frappe auto-fetches `CRM Sales Hierarchy.full_name` from `User.full_name`.

		For pure BOD:
		  * `filter_options.teams` must sanitize both `label` and filter value `team` using the P3 rule
		    whenever either contains a staff email or `User.full_name`, falling back to a safe team code.
		  * Safe non-PII organizational labels (e.g. `Đội Miền Nam`) stay intact.
		  * Filtering Overview / Cohort / Drilldown / Excel by each safe team code returns exact per-team
		    metrics matching Admin, while raw email/name probes fail closed (`InvalidRequest`).
		  * Admin and Sales Manager preserve their existing scope and display labels.
		"""
		# Simulate real Frappe `User.full_name` + auto-fetched `CRM Sales Hierarchy.full_name`
		from crm_cskh.services import bod_anonymizer

		self.h.roles_by_user["mgr.mock@crm.vn"] = {"Sales Manager", "Sales User"}
		self.h.roles_by_user["leader.email@crm.vn"] = {"Sales Manager", "Sales User"}
		self.h.roles_by_user["staff.emailteam@crm.vn"] = {"Sales User"}
		self.h.roles_by_user["mgr.org@crm.vn"] = {"Sales Manager", "Sales User"}
		for u_id, full_nm, roles in (
			("mgr.mock@crm.vn", "[DỮ LIỆU GIẢ LẬP] Trưởng nhóm Marketing A", ("Sales Manager", "Sales User")),
			("leader.email@crm.vn", "Đội trưởng Lê Thị Bình", ("Sales Manager", "Sales User")),
			("staff.emailteam@crm.vn", "Nhân viên Email Team", ("Sales User",)),
			("mgr.org@crm.vn", "Trần Quản Lý Miền Nam", ("Sales Manager", "Sales User")),
		):
			self.h.make_doc({"doctype": "User", "name": u_id, "full_name": full_nm, "enabled": 1}).insert()
			for rname in roles:
				self.h.make_doc(
					{"doctype": "Has Role", "parent": u_id, "parenttype": "User", "role": rname}
				).insert()

		# 1) Update existing `mgr.north@crm.vn` & `NODE-MGR-N` to simulate Frappe `fetch_from: user.full_name`
		self.h.conn.execute(
			"update `tabUser` set `full_name` = ? where `name` = ?",
			("Trưởng nhóm Nguyễn Văn An", "mgr.north@crm.vn"),
		)
		self.h.conn.execute(
			"update `tabCRM Sales Hierarchy` set `is_group` = 1, `full_name` = ? where `name` = ?",
			("Trưởng nhóm Nguyễn Văn An", "NODE-MGR-N"),
		)
		# 2) Group node with bracketed real Frappe mock name
		self.h.make_doc(
			{
				"doctype": "CRM Sales Hierarchy",
				"name": "NODE-MOCK-A",
				"user": "mgr.mock@crm.vn",
				"is_group": 1,
				"full_name": "[DỮ LIỆU GIẢ LẬP] Trưởng nhóm Marketing A",
				"lft": 11,
				"rgt": 12,
				"enabled": 1,
			}
		).insert()
		# 3) Group node whose OWN primary key `name` is an email AND `full_name` is a personal name
		self.h.make_doc(
			{
				"doctype": "CRM Sales Hierarchy",
				"name": "leader.email@crm.vn",
				"user": "leader.email@crm.vn",
				"is_group": 1,
				"full_name": "Đội trưởng Lê Thị Bình",
				"lft": 13,
				"rgt": 16,
				"enabled": 1,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CRM Sales Hierarchy",
				"name": "NODE-STAFF-EMAILTEAM",
				"user": "staff.emailteam@crm.vn",
				"is_group": 0,
				"full_name": "Nhân viên Email Team",
				"lft": 14,
				"rgt": 15,
				"enabled": 1,
			}
		).insert()
		# 4) Group node with safe non-PII organizational label (`Đội Miền Nam`)
		self.h.make_doc(
			{
				"doctype": "CRM Sales Hierarchy",
				"name": "NODE-ORG-SAFE",
				"user": "mgr.org@crm.vn",
				"is_group": 1,
				"full_name": "Đội Miền Nam",
				"lft": 17,
				"rgt": 18,
				"enabled": 1,
			}
		).insert()

		# Seed 2 active work items in Team North (`staff.a@crm.vn`) and 1 in Email Team (`staff.emailteam@crm.vn`)
		self._as_user("admin@crm.vn")
		for idx, (phone, assignee) in enumerate(
			(
				("0914111001", "staff.a@crm.vn"),
				("0914111002", "staff.a@crm.vn"),
				("0914111003", "staff.emailteam@crm.vn"),
			),
			start=1,
		):
			lead_doc = self.h.make_doc(
				{
					"doctype": "CRM Lead",
					"lead_name": f"NLĐ Kiểm Thử Team {idx}",
					"first_name": f"NLĐ {idx}",
					"mobile_no": phone,
					"lead_owner": assignee,
					"cskh_initial_source_group": "facebook_ads",
					"cskh_initial_source_detail": "Facebook Ads",
					"cskh_worker_code": f"WKR-TM-{idx:03d}",
				}
			).insert()
			self.h.make_doc(
				{
					"doctype": "CSKH Work Item",
					"lead": lead_doc.name,
					"campaign": "CAMP-KCN-01",
					"cycle_number": 1,
					"status": "assigned",
					"worker_stage": "new_contact",
					"assigned_to": assignee,
					"assigned_at": self.h.now,
					"source_type": "company_data",
					"cycle_source_group": "facebook_ads",
					"acquisition_channel": "Facebook Ads",
				}
			).insert()

		d_from = self.h.now.date().isoformat()
		d_to = d_from

		# 1. Pure BOD overview: verify `filter_options.teams` sanitizes both values & labels
		self._as_user("bod@crm.vn")
		bod_ov = mkt_rpc.get_cskh_overview(date_from=d_from, date_to=d_to)
		self.assertFalse(bod_ov["allow_pii"])
		bod_teams = bod_ov["filter_options"]["teams"]
		bod_teams_map = {t["team"]: t["label"] for t in bod_teams}

		expected_email_team_code = bod_anonymizer.anonymize_team_id("leader.email@crm.vn")
		self.assertTrue(bod_anonymizer.is_anonymous_team_code(expected_email_team_code))
		# Opaque safe node IDs keep their safe code and replace personal-name labels with safe team code
		self.assertEqual(bod_teams_map.get("NODE-MGR-N"), "NODE-MGR-N")
		self.assertEqual(bod_teams_map.get("NODE-MOCK-A"), "NODE-MOCK-A")
		# Email-named node anonymizes BOTH filter value `team` AND `label` to `TEAM-XXXXXXXX`
		self.assertEqual(bod_teams_map.get(expected_email_team_code), expected_email_team_code)
		self.assertNotIn("leader.email@crm.vn", bod_teams_map)
		# Non-PII organizational label is preserved just like P3
		self.assertEqual(bod_teams_map.get("NODE-ORG-SAFE"), "Đội Miền Nam")

		bod_dump = json.dumps(bod_ov, ensure_ascii=False)
		self.assertNotIn("@", bod_dump)
		for bad_identity in (
			"Trưởng nhóm Nguyễn Văn An",
			"Trưởng nhóm Marketing A",
			"Đội trưởng Lê Thị Bình",
			"Trần Quản Lý Miền Nam",
			"mgr.north@crm.vn",
			"mgr.mock@crm.vn",
			"leader.email@crm.vn",
			"mgr.org@crm.vn",
			"staff.a@crm.vn",
			"staff.emailteam@crm.vn",
		):
			self.assertNotIn(bad_identity, bod_dump)

		# 2. Verify BOD team filtering works accurately on BOTH opaque code & anonymized `TEAM-XXXXXXXX`
		self._as_user("admin@crm.vn")
		adm_north = mkt_rpc.get_cskh_overview(date_from=d_from, date_to=d_to, team="NODE-MGR-N")
		adm_email_team = mkt_rpc.get_cskh_overview(date_from=d_from, date_to=d_to, team="leader.email@crm.vn")
		self.assertEqual(adm_north["summary_cards"]["active_cycles_now"]["value"], 2)
		self.assertEqual(adm_email_team["summary_cards"]["active_cycles_now"]["value"], 1)

		self._as_user("bod@crm.vn")
		bod_north = mkt_rpc.get_cskh_overview(date_from=d_from, date_to=d_to, team="NODE-MGR-N")
		self.assertEqual(bod_north["filter_echo"]["team"], "NODE-MGR-N")
		self.assertEqual(bod_north["summary_cards"]["active_cycles_now"]["value"], 2)
		self.assertEqual(bod_north["summary_cards"]["cycles_opened_in_period"]["value"], 2)
		self.assertEqual(len(bod_north["per_cskh_rows"]), 1)
		self.assertEqual(
			bod_north["per_cskh_rows"][0]["staff"], bod_anonymizer.anonymize_staff_user("staff.a@crm.vn")
		)

		bod_email_team = mkt_rpc.get_cskh_overview(
			date_from=d_from, date_to=d_to, team=expected_email_team_code
		)
		self.assertEqual(bod_email_team["filter_echo"]["team"], expected_email_team_code)
		self.assertEqual(bod_email_team["summary_cards"]["active_cycles_now"]["value"], 1)
		self.assertEqual(bod_email_team["summary_cards"]["cycles_opened_in_period"]["value"], 1)
		self.assertEqual(len(bod_email_team["per_cskh_rows"]), 1)
		self.assertEqual(
			bod_email_team["per_cskh_rows"][0]["staff"],
			bod_anonymizer.anonymize_staff_user("staff.emailteam@crm.vn"),
		)
		self.assertNotIn("@", json.dumps(bod_email_team, ensure_ascii=False))
		self.assertNotIn("Đội trưởng Lê Thị Bình", json.dumps(bod_email_team, ensure_ascii=False))

		# Cohort, Drilldown & Excel accept the safe anonymized team code and match counts
		bod_coh_et = mkt_rpc.get_placement_cohort_report(
			date_from=d_from, date_to=d_to, team=expected_email_team_code
		)
		self.assertEqual(bod_coh_et["filter_echo"]["team"], expected_email_team_code)
		bod_dd_et = mkt_rpc.get_marketing_drilldown(
			metric_key="cycles_opened_in_period",
			date_from=d_from,
			date_to=d_to,
			team=expected_email_team_code,
		)
		self.assertEqual(bod_dd_et["total"], 1)
		self.assertEqual(bod_dd_et["filter_echo"]["team"], expected_email_team_code)
		bod_xl_et = marketing_reporting.export_marketing_excel(
			export_target="overview_per_cskh",
			date_from=d_from,
			date_to=d_to,
			team=expected_email_team_code,
			actor="bod@crm.vn",
		)
		xl_job = self.h.get_doc("CSKH Export Job", bod_xl_et["job_id"])
		self.assertEqual(xl_job.scope_id, expected_email_team_code)
		xl_payload = json.loads(xl_job.filter_payload_json)
		self.assertEqual(xl_payload["team"], expected_email_team_code)
		self.assertNotIn("leader.email@crm.vn", xl_job.filter_payload_json)
		self.assertNotIn("Đội trưởng Lê Thị Bình", xl_job.filter_payload_json)
		xl_dl = marketing_reporting.download_marketing_export(job_id=bod_xl_et["job_id"], actor="bod@crm.vn")
		self.assertTrue(xl_dl["content"].startswith(b"PK\x03\x04"))

		# Raw email / personal-name team filter probes by BOD fail closed
		for bad_team_probe in (
			"leader.email@crm.vn",
			"Trưởng nhóm Nguyễn Văn An",
			"Đội trưởng Lê Thị Bình",
		):
			with self.assertRaises(InvalidRequest):
				mkt_rpc.get_cskh_overview(date_from=d_from, date_to=d_to, team=bad_team_probe)

		# 3. Admin and Sales Manager preserve existing permissions & display labels
		self._as_user("admin@crm.vn")
		adm_ov = mkt_rpc.get_cskh_overview(date_from=d_from, date_to=d_to)
		adm_teams_map = {t["team"]: t["label"] for t in adm_ov["filter_options"]["teams"]}
		self.assertEqual(adm_teams_map.get("NODE-MGR-N"), "Trưởng nhóm Nguyễn Văn An")
		self.assertEqual(adm_teams_map.get("NODE-MOCK-A"), "[DỮ LIỆU GIẢ LẬP] Trưởng nhóm Marketing A")
		self.assertEqual(adm_teams_map.get("leader.email@crm.vn"), "Đội trưởng Lê Thị Bình")
		self.assertEqual(adm_teams_map.get("NODE-ORG-SAFE"), "Đội Miền Nam")

		self._as_user("mgr.north@crm.vn")
		mgr_ov = mkt_rpc.get_cskh_overview(date_from=d_from, date_to=d_to)
		mgr_teams_map = {t["team"]: t["label"] for t in mgr_ov["filter_options"]["teams"]}
		self.assertEqual(mgr_teams_map, {"NODE-MGR-N": "Trưởng nhóm Nguyễn Văn An"})
		self.assertEqual(mgr_ov["summary_cards"]["active_cycles_now"]["value"], 2)

	def test_customers_my_list_blocks_pure_bod_before_query_and_preserves_valid_roles(self) -> None:
		"""Tighten `customers.my_list` so pure BOD (and Guest/unprivileged) fail with 403 BEFORE querying DB while valid roles keep access."""
		from crm_cskh.api import customers as customers_api
		from crm_cskh.services import reporting

		# Add extra role fixtures: System Manager, dual-role BOD+Sales User, and unprivileged Desk User
		extra_users = [
			("sys.mgr@crm.vn", "Quản trị Hệ thống", ["System Manager"]),
			("bod.sales@crm.vn", "BOD kiêm Sales", ["CSKH BOD Viewer", "Sales User"]),
			("plain.desk@crm.vn", "Người dùng thường", ["Desk User"]),
		]
		for u_email, u_name, u_roles in extra_users:
			self.h.roles_by_user[u_email] = set(u_roles)
			self.h.make_doc({"doctype": "User", "name": u_email, "full_name": u_name, "enabled": 1}).insert()
			for r in u_roles:
				self.h.make_doc(
					{"doctype": "Has Role", "parent": u_email, "parenttype": "User", "role": r}
				).insert()

		# Seed work items including a stale assignment on pure BOD (must NEVER be queried or returned!)
		wi_by_owner: dict[str, str] = {}
		for idx, owner in enumerate(
			(
				"bod@crm.vn",
				"staff.a@crm.vn",
				"mgr.north@crm.vn",
				"admin@crm.vn",
				"sys.mgr@crm.vn",
				"bod.sales@crm.vn",
				"Administrator",
			),
			start=1,
		):
			ld = self.h.make_doc(
				{
					"doctype": "CRM Lead",
					"lead_name": f"NLĐ Quyền MyList {idx}",
					"first_name": f"NLĐ Quyền MyList {idx}",
					"mobile_no": f"+8491977700{idx}",
					"source": "Facebook Ads",
					"status": "New",
				}
			).insert()
			wi = self.h.make_doc(
				{
					"doctype": "CSKH Work Item",
					"lead": ld.name,
					"status": "assigned",
					"assigned_to": owner,
					"assigned_at": "2026-10-15 09:00:00",
				}
			).insert()
			wi_by_owner[owner] = wi.name

		# 1. Pure BOD, Guest, and unprivileged users MUST be rejected BEFORE `reporting.my_list` or SQL runs
		for denied_user in ("bod@crm.vn", "Guest", "plain.desk@crm.vn"):
			self._as_user(denied_user)
			with (
				mock.patch.object(
					reporting,
					"my_list",
					side_effect=AssertionError(f"reporting.my_list must not be queried for {denied_user}"),
				),
				mock.patch.object(
					self.h,
					"sql",
					side_effect=AssertionError(f"DB SQL must not run for denied actor {denied_user}"),
				),
			):
				with self.assertRaises(Forbidden):
					customers_api.my_list(page=1, page_size=20)

		# 2. Valid operational roles keep self-scoped access without regression
		for allowed_user in (
			"staff.a@crm.vn",
			"mgr.north@crm.vn",
			"admin@crm.vn",
			"sys.mgr@crm.vn",
			"bod.sales@crm.vn",
			"Administrator",
		):
			self._as_user(allowed_user)
			res = customers_api.my_list(page=1, page_size=20)
			self.assertEqual(res["scope"], "self", f"Unexpected scope for {allowed_user}")
			self.assertEqual(res["total"], 1, f"Expected 1 own item for {allowed_user}")
			self.assertEqual(res["items"][0]["work_item"], wi_by_owner[allowed_user])

		# 3. `customers.pool_list` remains accessible to BOD with 0-PII (not broken by tightening `my_list`)
		self._as_user("bod@crm.vn")
		pool_res = customers_api.pool_list(page=1, page_size=20)
		self.assertIn("items", pool_res)
		for row in pool_res["items"]:
			self.assertIsNone(row.get("phone"))
			self.assertEqual(row.get("display_name"), "")

	def test_worker_lifecycle_and_read_model_v6_7d_vs_8d_parity_and_legacy_7d_rule(self) -> None:
		"""Align `worker_lifecycle.py` & `read_model.py` with v6 (7d NOT achieved, 8d achieved), day-7 resignation, `working_monitoring`, and `legacy_7d_rule`."""
		import csv as _csv
		import io as _io

		from crm_cskh.api import worker_intake as worker_intake_api
		from crm_cskh.services import bod_anonymizer, read_model

		now_ref = marketing_placement.now_datetime()
		today_d = marketing_placement.getdate(now_ref)
		start_d = (today_d - timedelta(days=12)).isoformat()
		chk_d = today_d.isoformat()

		def _make_placed(phone: str, name: str, owner: str) -> tuple[str, str, str]:
			ld = self.h.make_doc(
				{
					"doctype": "CRM Lead",
					"lead_name": name,
					"first_name": name,
					"mobile_no": phone,
					"source": "Facebook Ads",
					"cskh_initial_source_group": "facebook_ads",
				}
			).insert()
			wi = self.h.make_doc(
				{
					"doctype": "CSKH Work Item",
					"lead": ld.name,
					"status": "assigned",
					"assigned_to": owner,
					"worker_stage": "new_contact",
					"source_type": "company_assigned",
					"cycle_source_group": "facebook_ads",
				}
			).insert()
			plc = marketing_placement.confirm_actual_placement(
				work_item=wi.name,
				actual_start_date=start_d,
				receiving_company="Nhà máy Foxconn QV",
				industrial_zone="KCN Quế Võ",
				worked_day_one=False,
				actor=owner,
			)
			return ld.name, wi.name, plc["placement_id"]

		# 1. Worker A: v6 `working_monitoring` at EXACTLY 7 confirmed workdays (NOT achieved!)
		_, wi_a, plc_a = _make_placed("+84905100001", "NLĐ Đang Làm 7 Công", "staff.a@crm.vn")
		r_a7 = marketing_placement.record_workday_confirmation(
			placement=plc_a,
			check_date=chk_d,
			confirmed_days=7,
			employment_status="working",
			source_type="coordinator_confirm",
			basis_note="Xác nhận 7 ngày công thực tế — chưa đạt mốc",
			actor="staff.a@crm.vn",
		)
		self.assertFalse(r_a7["milestone_achieved"])

		# 2. Worker B: v6 placed -> 7 confirmed workdays -> RESIGNED at day 7 (`cycle_closed` + `resigned_before_milestone`)
		_, wi_b, plc_b = _make_placed("+84905100002", "NLĐ Nghỉ Đúng Ngày 7", "staff.a@crm.vn")
		r_b7 = marketing_placement.record_workday_confirmation(
			placement=plc_b,
			check_date=chk_d,
			confirmed_days=7,
			employment_status="working",
			source_type="coordinator_confirm",
			basis_note="Đi làm được 7 ngày công rồi xin nghỉ",
			actor="staff.a@crm.vn",
		)
		self.assertFalse(r_b7["milestone_achieved"])
		r_b_res = marketing_placement.record_resignation(
			placement=plc_b,
			resigned_date=chk_d,
			reason="Nghỉ việc sau đúng 7 ngày công",
			conclusive_early_resignation=True,
			close_cycle=True,
			actor="staff.a@crm.vn",
		)
		self.assertEqual(r_b_res["closure_type"], "resigned_before_milestone")

		# 3. Worker C: v6 reached 8 confirmed workdays (ACHIEVED, active `working_monitoring`, `has_gt7d_milestone=1`)
		_, wi_c, plc_c = _make_placed("+84905100003", "NLĐ Đạt Mốc 8 Công", "staff.a@crm.vn")
		r_c8 = marketing_placement.record_workday_confirmation(
			placement=plc_c,
			check_date=chk_d,
			confirmed_days=8,
			employment_status="working",
			source_type="factory_attendance_list",
			basis_note="Bảng công nhà máy xác nhận đủ 8 ngày công thực tế",
			actor="staff.a@crm.vn",
		)
		self.assertTrue(r_c8["milestone_achieved"])

		# 4. Worker C2: v6 reached 8 confirmed workdays THEN resigned (`resigned_after_milestone` -> keeps milestone, NOT dropped!)
		_, wi_c2, plc_c2 = _make_placed("+84905100004", "NLĐ Đạt 8 Công Rồi Nghỉ", "staff.a@crm.vn")
		r_c2_8 = marketing_placement.record_workday_confirmation(
			placement=plc_c2,
			check_date=chk_d,
			confirmed_days=8,
			employment_status="working",
			source_type="factory_attendance_list",
			basis_note="Đã đạt 8 ngày công trước khi nghỉ",
			actor="staff.a@crm.vn",
		)
		self.assertTrue(r_c2_8["milestone_achieved"])
		r_c2_res = marketing_placement.record_resignation(
			placement=plc_c2,
			resigned_date=chk_d,
			reason="Chuyển công việc sau khi đạt mốc 8 công",
			conclusive_early_resignation=True,
			close_cycle=True,
			actor="staff.a@crm.vn",
		)
		self.assertEqual(r_c2_res["closure_type"], "resigned_after_milestone")

		# 5. Worker D: non-legacy `stopped` at 7 workdays (no Placement row -> still counted as `< 8` dropped_early)
		ld_d = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"lead_name": "NLĐ Stopped 7 Công",
				"first_name": "NLĐ Stopped 7 Công",
				"mobile_no": "+84905100005",
				"source": "Facebook Ads",
			}
		).insert()
		wi_d = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"lead": ld_d.name,
				"status": "closed",
				"assigned_to": None,
				"owner_at_close": "staff.a@crm.vn",
				"closed_by": "staff.a@crm.vn",
				"closed_at": now_ref,
				"worker_stage": "stopped",
				"workdays_completed": 7,
				"has_gt7d_milestone": 0,
				"legacy_7d_rule": 0,
			}
		).insert()

		# 6. Worker E: historical legacy 7-day record (`legacy_7d_rule=1`, `worker_stage='completed_7_days'`, `workdays_completed=7`)
		ld_e = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"lead_name": "NLĐ Legacy 7 Công",
				"first_name": "NLĐ Legacy 7 Công",
				"mobile_no": "+84905100006",
				"source": "Facebook Ads",
			}
		).insert()
		wi_e = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"lead": ld_e.name,
				"status": "closed",
				"assigned_to": None,
				"owner_at_close": "staff.a@crm.vn",
				"closed_by": "staff.a@crm.vn",
				"closed_at": now_ref,
				"worker_stage": "completed_7_days",
				"workdays_completed": 7,
				"target_workdays": 7,
				"completed_7d_at": now_ref,
				"has_gt7d_milestone": 0,
				"legacy_7d_rule": 1,
			}
		).insert()

		# 7. Worker F: non-legacy closed with empty `worker_stage`, `workdays_completed=7`, `legacy_7d_rule=0`
		ld_f = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"lead_name": "NLĐ Fallback 7 Công Mới",
				"first_name": "NLĐ Fallback 7 Công Mới",
				"mobile_no": "+84905100007",
				"source": "Facebook Ads",
			}
		).insert()
		wi_f = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"lead": ld_f.name,
				"status": "closed",
				"assigned_to": None,
				"owner_at_close": "staff.a@crm.vn",
				"closed_by": "staff.a@crm.vn",
				"closed_at": now_ref,
				"worker_stage": "",
				"workdays_completed": 7,
				"has_gt7d_milestone": 0,
				"legacy_7d_rule": 0,
			}
		).insert()

		# 8. Worker G: non-legacy errant `worker_stage='completed_7_days'` with `workdays_completed=7`, `legacy_7d_rule=0`, `has_gt7d_milestone=0`
		ld_g = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"lead_name": "NLĐ Sai Stage 7 Công",
				"first_name": "NLĐ Sai Stage 7 Công",
				"mobile_no": "+84905100008",
				"source": "Facebook Ads",
			}
		).insert()
		wi_g = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"lead": ld_g.name,
				"status": "closed",
				"assigned_to": None,
				"owner_at_close": "staff.a@crm.vn",
				"closed_by": "staff.a@crm.vn",
				"closed_at": now_ref,
				"worker_stage": "completed_7_days",
				"workdays_completed": 7,
				"completed_7d_at": now_ref,
				"has_gt7d_milestone": 0,
				"legacy_7d_rule": 0,
			}
		).insert()

		# 9. Worker H: legacy closed with empty `worker_stage`, `workdays_completed=7`, `legacy_7d_rule=1`
		ld_h = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"lead_name": "NLĐ Legacy Fallback 7 Công",
				"first_name": "NLĐ Legacy Fallback 7 Công",
				"mobile_no": "+84905100009",
				"source": "Facebook Ads",
			}
		).insert()
		wi_h = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"lead": ld_h.name,
				"status": "closed",
				"assigned_to": None,
				"owner_at_close": "staff.a@crm.vn",
				"closed_by": "staff.a@crm.vn",
				"closed_at": now_ref,
				"worker_stage": "",
				"workdays_completed": 7,
				"target_workdays": None,
				"has_gt7d_milestone": 0,
				"legacy_7d_rule": 1,
			}
		).insert()

		# --- Verify `worker_lifecycle.get_daily_acceptance_board` & `export_acceptance_csv` ---
		# Expected achieved (3): Worker C (8d active), Worker C2 (8d resigned_after_milestone), Worker E (legacy_7d_rule=1)
		# Excluded from achieved: Worker A (7d working), Worker B (7d resigned), Worker D (7d stopped), Worker F (7d empty), Worker G (non-legacy 7d errant)
		# Expected working_1_to_6 (1): ONLY Worker A (7d working_monitoring; Worker C already achieved >=8d -> NOT double-counted!)
		# Expected dropped_early (2): Worker B (v6 resigned at day 7) + Worker D (stopped at day 7)
		#   (Worker C2 resigned AFTER milestone -> NOT dropped_early!)
		with (
			mock.patch("frappe.utils.get_system_timezone", return_value="Asia/Ho_Chi_Minh"),
			mock.patch("crm_cskh.services.worker_lifecycle.now_datetime", return_value=now_ref),
		):
			self._as_user("admin@crm.vn")
			board_adm = worker_intake_api.acceptance_board(
				target_date=chk_d, date_from=start_d, date_to=chk_d
			)
			self.assertEqual(board_adm["summary"]["working_1_to_6"], 1)
			self.assertEqual(board_adm["summary"]["completed_7_days_today"], 3)
			self.assertEqual(board_adm["summary"]["completed_7_days_period"], 3)
			self.assertEqual(board_adm["summary"]["dropped_early"], 2)

			self.assertEqual([x["work_item"] for x in board_adm["pending_workdays"]], [wi_a])
			self.assertEqual(board_adm["pending_workdays"][0]["workdays_completed"], 7)
			self.assertEqual(board_adm["pending_workdays"][0]["target_workdays"], 8)
			self.assertFalse(board_adm["pending_workdays"][0]["legacy_7d_rule"])

			comp_by_wi = {x["work_item"]: x for x in board_adm["completed_7d_items"]}
			self.assertEqual(set(comp_by_wi), {wi_c, wi_c2, wi_e.name})
			self.assertEqual(comp_by_wi[wi_c]["workdays_completed"], 8)
			self.assertFalse(comp_by_wi[wi_c]["legacy_7d_rule"])
			self.assertEqual(comp_by_wi[wi_c2]["workdays_completed"], 8)
			self.assertFalse(comp_by_wi[wi_c2]["legacy_7d_rule"])
			self.assertEqual(comp_by_wi[wi_e.name]["workdays_completed"], 7)
			self.assertTrue(comp_by_wi[wi_e.name]["legacy_7d_rule"])
			self.assertNotIn(wi_a, comp_by_wi)
			self.assertNotIn(wi_b, comp_by_wi)
			self.assertNotIn(wi_d.name, comp_by_wi)
			self.assertNotIn(wi_f.name, comp_by_wi)
			self.assertNotIn(wi_g.name, comp_by_wi)

			# Per-staff 1:1 parity with summary
			self.assertEqual(len(board_adm["per_staff"]), 1)
			ps = board_adm["per_staff"][0]
			self.assertEqual(ps["user"], "staff.a@crm.vn")
			self.assertEqual(ps["working_1_to_6"], 1)
			self.assertEqual(ps["completed_7_days_today"], 3)
			self.assertEqual(ps["completed_7_days_period"], 3)
			self.assertEqual(ps["dropped_period"], 2)

			# Admin CSV export includes 8d v6 milestones + legacy 7d row, excludes non-legacy 7d
			csv_adm = worker_intake_api.export_acceptance_csv(date_from=start_d, date_to=chk_d)
			adm_rows = list(_csv.reader(_io.StringIO(csv_adm["csv_content"].lstrip("\ufeff"))))
			self.assertEqual(adm_rows[0][8], "Thời điểm đạt mốc > 7 ngày (≥ 8 công)")
			adm_csv_by_wi = {r[0]: r for r in adm_rows[1:]}
			self.assertEqual(set(adm_csv_by_wi), {wi_c, wi_c2, wi_e.name})
			self.assertEqual(adm_csv_by_wi[wi_c][7], "8")
			self.assertEqual(adm_csv_by_wi[wi_c2][7], "8")
			self.assertEqual(adm_csv_by_wi[wi_e.name][7], "7")

			# Staff self-scope sees active 8d v6 milestone, day-7 working_monitoring, and day-7 dropout!
			self._as_user("staff.a@crm.vn")
			board_stf = worker_intake_api.acceptance_board(
				target_date=chk_d, date_from=start_d, date_to=chk_d
			)
			self.assertEqual(board_stf["scope"], "self")
			self.assertEqual(board_stf["summary"]["working_1_to_6"], 1)
			self.assertEqual(board_stf["summary"]["completed_7_days_period"], 3)
			self.assertEqual(board_stf["summary"]["dropped_early"], 2)
			self.assertEqual(
				{x["work_item"] for x in board_stf["completed_7d_items"]}, {wi_c, wi_c2, wi_e.name}
			)

			# BOD 0-PII board & CSV reconcile 1:1 with Admin totals without leaking PII
			self._as_user("bod@crm.vn")
			board_bod = worker_intake_api.acceptance_board(
				target_date=chk_d, date_from=start_d, date_to=chk_d
			)
			csv_bod = worker_intake_api.export_acceptance_csv(date_from=start_d, date_to=chk_d)
			self.assertFalse(board_bod["allow_pii"])
			self.assertEqual(board_bod["summary"]["working_1_to_6"], 1)
			self.assertEqual(board_bod["summary"]["completed_7_days_period"], 3)
			self.assertEqual(board_bod["summary"]["dropped_early"], 2)
			bod_rows = list(_csv.reader(_io.StringIO(csv_bod["csv_content"].lstrip("\ufeff"))))
			self.assertEqual(bod_rows[0][5], "Đang đi làm (1-7 công)")
			self.assertEqual(bod_rows[0][7], "Đạt mốc > 7 ngày (≥ 8 công) trong kỳ")
			self.assertEqual(bod_rows[0][8], "Nghỉ trước mốc > 7 ngày (< 8 công)")
			self.assertEqual(len(bod_rows), 2)
			expected_code, _ = bod_anonymizer.anonymize_staff_identity("staff.a@crm.vn")
			self.assertEqual(bod_rows[1][0], expected_code)
			self.assertEqual(int(bod_rows[1][5]), 1)  # working 1-7
			self.assertEqual(int(bod_rows[1][7]), 3)  # achieved >=8d + legacy_7d_rule
			self.assertEqual(int(bod_rows[1][8]), 2)  # resigned/dropped <8d (Worker B + Worker D)
			for tok in ("staff.a@crm.vn", "0905100001", "NLĐ Đạt Mốc 8 Công", wi_c, "@"):
				self.assertNotIn(tok, csv_bod["csv_content"])

		# --- Verify `read_model.get_work_item_detail` & `list_work_items` v6 + legacy parity ---
		self._as_user("admin@crm.vn")
		det_a = read_model.get_work_item_detail(wi_a, actor="admin@crm.vn")
		self.assertEqual(det_a["work_item"]["worker_stage"], "working_monitoring")
		self.assertFalse(det_a["work_item"]["has_gt7d_milestone"])
		self.assertEqual(det_a["work_item"]["target_workdays"], 8)

		det_c = read_model.get_work_item_detail(wi_c, actor="admin@crm.vn")
		self.assertEqual(det_c["work_item"]["worker_stage"], "completed_7_days")
		self.assertTrue(det_c["work_item"]["has_gt7d_milestone"])
		self.assertFalse(det_c["work_item"]["legacy_7d_rule"])

		det_f = read_model.get_work_item_detail(wi_f.name, actor="admin@crm.vn")
		self.assertEqual(det_f["work_item"]["worker_stage"], "stopped")
		self.assertEqual(det_f["work_item"]["target_workdays"], 8)
		self.assertFalse(det_f["work_item"]["legacy_7d_rule"])

		det_g = read_model.get_work_item_detail(wi_g.name, actor="admin@crm.vn")
		self.assertEqual(det_g["work_item"]["worker_stage"], "stopped")
		self.assertFalse(det_g["work_item"]["has_gt7d_milestone"])

		det_h = read_model.get_work_item_detail(wi_h.name, actor="admin@crm.vn")
		self.assertEqual(det_h["work_item"]["worker_stage"], "completed_7_days")
		self.assertEqual(det_h["work_item"]["target_workdays"], 7)
		self.assertTrue(det_h["work_item"]["legacy_7d_rule"])

		# `list_work_items` `care_state` filters align with v6 + legacy_7d_rule
		q_working = read_model.list_work_items(care_state="working_care", page_size=50, actor="admin@crm.vn")
		self.assertEqual({x["work_item"] for x in q_working["items"]}, {wi_a})

		q_completed = read_model.list_work_items(
			care_state="completed_7_days", page_size=50, actor="admin@crm.vn"
		)
		self.assertEqual({x["work_item"] for x in q_completed["items"]}, {wi_c, wi_c2, wi_e.name})

		q_dropped = read_model.list_work_items(care_state="dropped_early", page_size=50, actor="admin@crm.vn")
		dropped_ids = {x["work_item"] for x in q_dropped["items"]}
		self.assertIn(wi_b, dropped_ids)
		self.assertIn(wi_d.name, dropped_ids)
		self.assertNotIn(wi_c2, dropped_ids)
		self.assertNotIn(wi_e.name, dropped_ids)


def test_phone_cell_parser_unit_cases() -> None:
	p = parse_marketing_phone_cell("912345678", accept_missing_zero=False)
	assert not p["ok"] and p["error_code"] == "MISSING_LEADING_ZERO_UNCONFIRMED"
	p_ok = parse_marketing_phone_cell("912345678", accept_missing_zero=True)
	assert p_ok["ok"] and p_ok["primary_e164"] == "+84912345678"


if __name__ == "__main__":
	unittest.main()
