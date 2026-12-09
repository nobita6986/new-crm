"""CRM Marketing & Worker Care UI Service (`T1A` + `T1B` coordinated implementation).

Implements the complete end-to-end phone-driven worker care lifecycle, profile/cycle/transfer
history view, strict `> 7 days` (`>= 8` confirmed actual workdays with evidence) milestone rule,
13-metric per-CSKH-staff overview table, 7-dimension filtering, constituent record drill-down,
and period-flow (`Trong kỳ`) vs. current-stock (`Hiện tại / Tồn`) separation.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import cint, get_datetime, getdate, now_datetime

from crm_cskh.api._params import parse_bool, parse_int, parse_optional_str, parse_pagination
from crm_cskh.p1_models import ACTIVE_WORK_ITEM_STATES, OWNED_ACTIVE_WORK_ITEM_STATES
from crm_cskh.p2_permissions import (
	ROLE_ADMIN,
	ROLE_BOD,
	_in_team,
	_is_leader,
	_is_staff,
	_is_system,
	_roles,
)
from crm_cskh.services import (
	bod_anonymizer,
	contact_attempt,
	followup,
	lead_sources,
	ownership,
	reporting,
	runtime_cache,
)
from crm_cskh.services import worker_intake as intake_svc
from crm_cskh.services.errors import (
	Conflict,
	DoNotContact,
	Forbidden,
	InvalidPhoneError,
	InvalidRequest,
	NotFound,
	OwnershipChanged,
	WorkItemNotActive,
)
from crm_cskh.services.import_service import looks_like_formula, sanitize_cell
from crm_cskh.services.phone_identity import InvalidPhone, normalize_vn_phone
from crm_cskh.services.sanitizer import sanitize_note_text

# Strict "> 7 days" rule: more than 7 actual workdays means at least 8 integer workdays.
MIN_WORKDAYS_FOR_OVER_7_DAYS = 8
DEFAULT_MILESTONE_CHECK_OFFSET_DAYS = 8

VALID_CONFIRMATION_SOURCES = (
	"worker",
	"coordinator",
	"factory_hr",
	"attendance_sheet",
	"other",
	"worker_self_report",
	"coordinator_confirm",
	"factory_attendance_list",
	"manager_audit",
)

CONFIRMATION_SOURCE_LABELS = {
	"worker": "Người lao động xác nhận",
	"worker_self_report": "Người lao động cung cấp",
	"coordinator": "Điều phối / Quản lý tại đơn vị",
	"coordinator_confirm": "Điều phối đơn vị xác nhận",
	"factory_hr": "Nhân sự đơn vị tiếp nhận",
	"attendance_sheet": "Bảng chấm công / Đối soát công",
	"factory_attendance_list": "Đối chiếu danh sách điểm danh",
	"manager_audit": "Quản lý xác minh",
	"other": "Nguồn xác minh khác",
}

INTERVIEW_STATUSES = (
	"none",
	"pending",
	"passed",
	"failed",
	"no_show",
	"rescheduled",
	"cancelled",
	"skipped",
)

JOINING_STATUSES = (
	"none",
	"pending",
	"joined",
	"no_show",
	"rescheduled",
	"cancelled",
)

WORKING_STATUSES = (
	"not_started",
	"working",
	"left_before_over_7d",
	"left_after_over_7d",
)

STAGE_LABELS_VI = {
	"new_contact": "Mới tiếp nhận",
	"consulting": "Đang chăm sóc",
	"interview_scheduled": "Hẹn phỏng vấn",
	"interview_passed": "Đạt phỏng vấn",
	"joining_scheduled": "Hẹn nhận việc",
	"working_care": "Đã nhận việc - Đang theo dõi",
	"completed_7_days": "Đã đạt trên 7 ngày (≥ 8 ngày)",
	"achieved_over_7_days": "Đã đạt trên 7 ngày (≥ 8 ngày)",
	"dropped_early": "Nghỉ trước mốc > 7 ngày",
	"stopped": "Kết thúc đợt",
}

_IN_MEMORY_CYCLE_META: dict[str, dict] = {}
_IN_MEMORY_LEAD_META: dict[str, dict] = {}
_META_TABLE_READY = False


def reset_in_memory_marketing_meta_for_test() -> None:
	"""Clear in-memory fallback metadata store between unit tests."""
	_IN_MEMORY_CYCLE_META.clear()
	_IN_MEMORY_LEAD_META.clear()


def _ensure_meta_table_if_real_db(*, allow_ddl: bool = False) -> bool:
	"""Read-only probe for pre-existing `tabCSKH Marketing Cycle Meta` (F-MKT-01: never creates or mutates table)."""
	del allow_ddl
	try:
		if not hasattr(frappe, "db") or not hasattr(frappe.db, "table_exists"):
			return False
		return bool(frappe.db.table_exists("CSKH Marketing Cycle Meta"))
	except Exception:
		return False


def _load_raw_meta(key: str) -> dict:
	cached = _IN_MEMORY_CYCLE_META.get(key)
	if not _has_v6_marketing_tables() and isinstance(cached, dict):
		return dict(cached)
	if _ensure_meta_table_if_real_db(allow_ddl=False):
		try:
			rows = frappe.db.sql(
				"select `meta_json` from `tabCSKH Marketing Cycle Meta` where `name` = %s limit 1",
				(key,),
			)
			if rows and rows[0] and rows[0][0]:
				parsed = json.loads(rows[0][0])
				if isinstance(parsed, dict):
					return dict(parsed)
		except Exception:
			pass
	return dict(cached) if isinstance(cached, dict) else {}


def _save_raw_meta(key: str, lead: str | None, meta: dict) -> None:
	"""F-MKT-01: Deprecated — canonical v6 DocTypes own all persistent state; zero writes to `tabCSKH Marketing Cycle Meta`."""
	del lead
	if not _has_v6_marketing_tables():
		_IN_MEMORY_CYCLE_META[key] = dict(meta)


def _load_lead_origin_meta(lead_name: str, lead_row: dict | None = None) -> dict:
	key = f"LEAD:{lead_name}"
	meta = _load_raw_meta(key)
	if not _has_v6_marketing_tables() and lead_name in _IN_MEMORY_LEAD_META:
		meta.update(_IN_MEMORY_LEAD_META[lead_name])
	eff_lead = dict(lead_row) if isinstance(lead_row, dict) else {}
	if hasattr(frappe, "db"):
		try:
			opt_cols = [
				col
				for col in (
					"source",
					"cskh_initial_source_group",
					"cskh_initial_source_detail",
					"cskh_initial_referrer",
				)
				if col not in eff_lead and frappe.db.has_column("CRM Lead", col)
			]
			if opt_cols:
				fetched = frappe.db.get_value("CRM Lead", lead_name, opt_cols, as_dict=True) or {}
				if isinstance(fetched, dict):
					eff_lead.update(fetched)
		except Exception:
			pass
	if eff_lead:
		for col_key, meta_key in (
			("cskh_initial_source_detail", "original_source"),
			("cskh_initial_source_group", "original_source"),
			("source", "original_source"),
			("cskh_original_source", "original_source"),
			("cskh_initial_referrer", "original_referrer"),
			("cskh_original_referrer", "original_referrer"),
			("cskh_referrer", "original_referrer"),
			("cskh_desired_area", "desired_area"),
			("cskh_desired_job", "desired_job"),
		):
			if eff_lead.get(col_key) and not meta.get(meta_key):
				meta[meta_key] = str(eff_lead.get(col_key))
	return meta


def _save_lead_origin_meta(lead_name: str, updates: dict) -> dict:
	cur = _load_lead_origin_meta(lead_name)
	for k, v in updates.items():
		if v is not None:
			cur[k] = v
	if _has_v6_marketing_tables():
		lead_updates: dict[str, str] = {}
		if updates.get("original_source") and frappe.db.has_column("CRM Lead", "cskh_initial_source_detail"):
			existing_src = frappe.db.get_value("CRM Lead", lead_name, "cskh_initial_source_detail")
			if not existing_src:
				lead_updates["cskh_initial_source_detail"] = str(updates["original_source"])[:140]
		if updates.get("original_referrer") and frappe.db.has_column("CRM Lead", "cskh_initial_referrer"):
			existing_ref = frappe.db.get_value("CRM Lead", lead_name, "cskh_initial_referrer")
			if not existing_ref:
				lead_updates["cskh_initial_referrer"] = str(updates["original_referrer"])[:140]
		if lead_updates:
			frappe.db.set_value("CRM Lead", lead_name, lead_updates, update_modified=False)
	else:
		_IN_MEMORY_LEAD_META[lead_name] = dict(cur)
	return cur


def _parse_iso_date(raw_val: str | date | datetime | None, field_label: str) -> date | None:
	if raw_val is None or raw_val == "":
		return None
	if isinstance(raw_val, datetime):
		return raw_val.date()
	if isinstance(raw_val, date):
		return raw_val
	cleaned = parse_optional_str(str(raw_val), f"{field_label} không hợp lệ.")
	if not cleaned:
		return None
	try:
		return date.fromisoformat(cleaned[:10])
	except ValueError as exc:
		raise InvalidRequest(f"{field_label} phải có định dạng YYYY-MM-DD.") from exc


def _today_in_site_tz() -> date:
	return getdate(now_datetime())


def _has_v6_marketing_tables() -> bool:
	try:
		return bool(
			hasattr(frappe, "db")
			and hasattr(frappe.db, "table_exists")
			and frappe.db.table_exists("CSKH Placement")
			and frappe.db.table_exists("CSKH Milestone Event")
		)
	except Exception:
		return False


def _overlay_v6_canonical_records(wi_row: dict, meta: dict) -> dict:
	"""Overlay canonical `marketing_crm` DocTypes (`CSKH Interview Appointment`, `CSKH Joining Appointment`, `CSKH Placement`, `CSKH Workday Confirmation`, `CSKH Milestone Event`) onto `meta`."""
	if not _has_v6_marketing_tables():
		return meta
	wi_name = str(wi_row.get("work_item") or wi_row.get("work_item_id") or wi_row.get("name") or "")
	if not wi_name:
		return meta
	merged = dict(meta)
	try:
		if wi_row.get("cycle_number"):
			merged["cycle_number"] = cint(wi_row.get("cycle_number"))
		if wi_row.get("previous_work_item"):
			merged["previous_cycle"] = str(wi_row.get("previous_work_item"))
		if wi_row.get("acquisition_channel"):
			merged["cycle_source"] = str(wi_row.get("acquisition_channel"))
		elif wi_row.get("cycle_source_group"):
			merged.setdefault("cycle_source", str(wi_row.get("cycle_source_group")))
		if wi_row.get("cycle_source_group"):
			merged["cycle_source_group"] = str(wi_row.get("cycle_source_group"))
		if wi_row.get("referrer"):
			merged["referrer"] = str(wi_row.get("referrer"))
		if wi_row.get("open_callback_task") and frappe.db.table_exists("CRM Task"):
			t_title = frappe.db.get_value("CRM Task", wi_row.get("open_callback_task"), "title")
			if t_title:
				merged.setdefault("next_action_text", str(t_title))

		if frappe.db.table_exists("CSKH Interview Appointment"):
			ivs = frappe.db.get_all(
				"CSKH Interview Appointment",
				filters={"work_item": wi_name},
				fields=[
					"name",
					"receiving_company",
					"industrial_zone",
					"location",
					"scheduled_at",
					"attended_at",
					"status",
					"reschedule_count",
					"outcome_reason",
				],
				order_by="scheduled_at desc, creation desc",
			)
			if ivs:
				latest_iv = ivs[0]
				merged["interview_appointment_id"] = str(latest_iv["name"])
				sched_str = str(latest_iv.get("scheduled_at") or "")
				if sched_str:
					merged["interview_date"] = sched_str[:10]
					if len(sched_str) >= 16:
						merged["interview_time"] = sched_str[11:16]
				if latest_iv.get("location"):
					merged["interview_location"] = str(latest_iv["location"])
				st_iv = str(latest_iv.get("status") or "pending")
				merged["interview_status"] = "cancelled" if st_iv == "canceled" else st_iv
				if latest_iv.get("attended_at"):
					merged["actual_interview_date"] = str(latest_iv["attended_at"])[:10]
				merged["interview_reschedule_count"] = cint(latest_iv.get("reschedule_count") or 0)
				if latest_iv.get("outcome_reason"):
					merged.setdefault("interview_note", str(latest_iv["outcome_reason"]))

		if frappe.db.table_exists("CSKH Joining Appointment"):
			jas = frappe.db.get_all(
				"CSKH Joining Appointment",
				filters={"work_item": wi_name},
				fields=[
					"name",
					"receiving_company",
					"industrial_zone",
					"position_shift",
					"expected_start_date",
					"status",
					"reschedule_count",
					"skip_interview_reason",
					"outcome_reason",
				],
				order_by="expected_start_date desc, creation desc",
			)
			if jas:
				latest_ja = jas[0]
				merged["joining_appointment_id"] = str(latest_ja["name"])
				if latest_ja.get("expected_start_date"):
					merged["expected_join_date"] = str(latest_ja["expected_start_date"])[:10]
				st_ja = str(latest_ja.get("status") or "pending")
				merged["joining_status"] = "cancelled" if st_ja == "canceled" else st_ja
				if latest_ja.get("skip_interview_reason"):
					merged["skip_interview_reason"] = str(latest_ja["skip_interview_reason"])
				if latest_ja.get("position_shift"):
					merged.setdefault("target_position", str(latest_ja["position_shift"]))

		plcs = frappe.db.get_all(
			"CSKH Placement",
			filters={"work_item": wi_name},
			fields=[
				"name",
				"receiving_company",
				"industrial_zone",
				"position_shift",
				"actual_start_date",
				"owner_at_placement",
				"employment_status",
				"latest_confirmed_days",
				"latest_check_date",
				"expected_milestone_check_date",
				"has_effective_milestone",
				"resigned_date",
				"resignation_reason",
				"closure_type",
				"recare_eligible_from",
			],
			order_by="actual_start_date desc, creation desc",
		)
		if plcs:
			plc = plcs[0]
			plc_id = str(plc["name"])
			merged["placement_id"] = plc_id
			if plc.get("receiving_company"):
				merged["target_factory"] = str(plc["receiving_company"])
			if plc.get("industrial_zone"):
				merged["target_industrial_zone"] = str(plc["industrial_zone"])
			if plc.get("position_shift"):
				merged["actual_position"] = str(plc["position_shift"])
				merged.setdefault("target_position", str(plc["position_shift"]))
			if plc.get("actual_start_date"):
				merged["actual_start_date"] = str(plc["actual_start_date"])[:10]
			if plc.get("owner_at_placement"):
				merged["owner_at_placement"] = str(plc["owner_at_placement"])
			if plc.get("expected_milestone_check_date"):
				merged["expected_milestone_check_date"] = str(plc["expected_milestone_check_date"])[:10]
			merged["confirmed_workdays"] = cint(plc.get("latest_confirmed_days") or 0)
			if plc.get("latest_check_date"):
				merged["workday_check_date"] = str(plc["latest_check_date"])[:10]
			if plc.get("resigned_date"):
				merged["leave_date"] = str(plc["resigned_date"])[:10]
			if plc.get("resignation_reason"):
				merged["leave_reason"] = str(plc["resignation_reason"])
			if plc.get("recare_eligible_from"):
				merged["recare_eligible_date"] = str(plc["recare_eligible_from"])[:10]

			if frappe.db.table_exists("CSKH Workday Confirmation"):
				confs = frappe.db.get_all(
					"CSKH Workday Confirmation",
					filters={"placement": plc_id},
					fields=[
						"name",
						"check_date",
						"confirmed_days",
						"previous_confirmed_days",
						"correction_reason",
						"employment_status",
						"verified_by",
						"verified_at",
						"source_type",
						"basis_note",
					],
					order_by="check_date asc, creation asc",
				)
				if confs:
					mapped_confs = []
					for cf in confs:
						st_src = str(cf.get("source_type") or "worker_self_report")
						mapped_confs.append(
							{
								"confirmation_id": str(cf["name"]),
								"check_date": str(cf.get("check_date") or "")[:10],
								"confirmed_workdays": cint(cf.get("confirmed_days") or 0),
								"previous_workdays": cint(cf.get("previous_confirmed_days") or 0),
								"confirmation_source": st_src,
								"confirmation_source_label": CONFIRMATION_SOURCE_LABELS.get(st_src, st_src),
								"evidence_note": str(cf.get("basis_note") or ""),
								"decrease_reason": str(cf.get("correction_reason") or ""),
								"confirmed_by": str(cf.get("verified_by") or ""),
								"confirmed_at": str(cf.get("verified_at") or ""),
								"over_7_days_qualified": cint(cf.get("confirmed_days") or 0)
								>= MIN_WORKDAYS_FOR_OVER_7_DAYS,
							}
						)
					merged["workday_confirmations"] = mapped_confs
					last_cf = mapped_confs[-1]
					merged["confirmation_source"] = last_cf["confirmation_source"]
					merged["evidence_note"] = last_cf["evidence_note"]

			ms_rows = frappe.db.get_all(
				"CSKH Milestone Event",
				filters={"placement": plc_id},
				fields=[
					"name",
					"status",
					"confirmed_days_at_milestone",
					"achieved_date",
					"confirmed_at",
					"confirmed_by",
					"credited_owner",
					"void_or_adjust_reason",
				],
				order_by="confirmed_at desc, creation desc",
			)
			merged["milestone_events"] = ms_rows
			eff_ms = next((m for m in ms_rows if m.get("status") == "effective"), None)
			if eff_ms and cint(plc.get("has_effective_milestone")):
				merged["milestone_event_id"] = str(eff_ms["name"])
				merged["over_7_days_achieved"] = True
				merged["over_7d_achieved_at"] = str(
					eff_ms.get("confirmed_at") or eff_ms.get("achieved_date") or ""
				)
				merged["over_7d_confirmed_by"] = str(eff_ms.get("confirmed_by") or "")
				if not merged.get("over_7d_evidence"):
					merged["over_7d_evidence"] = merged.get("evidence_note") or "Đã xác minh mốc >= 8 ngày"
			else:
				merged["over_7_days_achieved"] = False
				merged["over_7d_achieved_at"] = None
				if ms_rows:
					merged["milestone_event_id"] = str(ms_rows[0]["name"])
					merged["milestone_voided"] = True

			if str(plc.get("employment_status") or "") == "resigned":
				merged["working_status"] = (
					"left_after_over_7d" if merged.get("over_7_days_achieved") else "left_before_over_7d"
				)
			else:
				merged["working_status"] = "working"
	except Exception:
		pass
	return merged


def _compute_cycle_derived_state(wi_row: dict, meta: dict, today: date | None = None) -> dict:
	"""Reconcile expected vs actual dates, confirmed workdays, and strict `> 7 days` (`>= 8` days) status."""
	today = today or _today_in_site_tz()
	meta = _overlay_v6_canonical_records(wi_row, meta)
	wi_status = str(wi_row.get("status") or "assigned")

	raw_stage = str(meta.get("worker_stage") or wi_row.get("worker_stage") or "new_contact")
	interview_date = str(meta.get("interview_date") or wi_row.get("interview_date") or "")[:10] or None
	actual_interview_date = str(meta.get("actual_interview_date") or "")[:10] or None
	interview_status = str(meta.get("interview_status") or "")
	if not interview_status:
		if raw_stage == "interview_passed":
			interview_status = "passed"
		elif interview_date or raw_stage == "interview_scheduled":
			interview_status = "pending"
		else:
			interview_status = "none"

	expected_join_date = str(meta.get("expected_join_date") or "")[:10] or None
	actual_start_date = str(meta.get("actual_start_date") or wi_row.get("onboard_date") or "")[:10] or None
	joining_status = str(meta.get("joining_status") or "")
	if not joining_status:
		if actual_start_date:
			joining_status = "joined"
		elif expected_join_date or raw_stage == "joining_scheduled":
			joining_status = "pending"
		else:
			joining_status = "none"

	confirmed_workdays = cint(
		meta.get("confirmed_workdays")
		if meta.get("confirmed_workdays") is not None
		else (wi_row.get("workdays_completed") or 0)
	)
	workday_check_date = (
		str(meta.get("workday_check_date") or wi_row.get("last_workday_logged_on") or "")[:10] or None
	)
	confirmations = meta.get("workday_confirmations")
	if not isinstance(confirmations, list):
		confirmations = []

	has_valid_evidence = bool(
		meta.get("over_7d_evidence")
		or meta.get("evidence_note")
		or any(
			cint(entry.get("confirmed_workdays") or 0) >= MIN_WORKDAYS_FOR_OVER_7_DAYS
			and bool(entry.get("evidence_note"))
			and bool(entry.get("confirmation_source"))
			for entry in confirmations
			if isinstance(entry, dict)
		)
	)

	# Strict "> 7 days" rule: ONLY achieved when confirmed_workdays >= 8 (`> 7`) with valid evidence!
	# 7 workdays (`confirmed_workdays == 7`) NEVER qualifies as "Trên 7 ngày".
	over_7_days_achieved = bool(
		not meta.get("milestone_voided")
		and confirmed_workdays >= MIN_WORKDAYS_FOR_OVER_7_DAYS
		and (has_valid_evidence or bool(meta.get("over_7_days_achieved")))
	)

	calendar_days_since_start = None
	expected_milestone_check_date = str(meta.get("expected_milestone_check_date") or "")[:10] or None
	if actual_start_date:
		try:
			start_d = date.fromisoformat(actual_start_date)
			calendar_days_since_start = max(0, (today - start_d).days + 1)
			if not expected_milestone_check_date:
				expected_milestone_check_date = (
					start_d + timedelta(days=DEFAULT_MILESTONE_CHECK_OFFSET_DAYS)
				).isoformat()
		except ValueError:
			pass

	leave_date = str(meta.get("leave_date") or "")[:10] or None
	leave_reason = str(meta.get("leave_reason") or wi_row.get("dropout_reason") or "")
	working_status = str(meta.get("working_status") or "")
	if not working_status:
		if leave_date or raw_stage == "dropped_early":
			working_status = "left_after_over_7d" if over_7_days_achieved else "left_before_over_7d"
		elif actual_start_date:
			working_status = "working"
		else:
			working_status = "not_started"

	# Determine post-placement tracking group (Cohort A / B / C / D)
	tracking_group = None
	over_7_days_status = "not_placed"
	if actual_start_date:
		if over_7_days_achieved:
			tracking_group = "A"
			over_7_days_status = "achieved_over_7_days"
		elif working_status == "left_before_over_7d" or raw_stage == "dropped_early":
			if leave_date and leave_reason:
				tracking_group = "B"
				over_7_days_status = "left_before_over_7_days"
			else:
				tracking_group = "D"
				over_7_days_status = "due_unverified"
		else:
			is_due_for_check = False
			if expected_milestone_check_date:
				try:
					is_due_for_check = today >= date.fromisoformat(expected_milestone_check_date)
				except ValueError:
					is_due_for_check = False
			if is_due_for_check:
				tracking_group = "D"
				over_7_days_status = "due_unverified"
			else:
				tracking_group = "C"
				over_7_days_status = "tracking_not_due"

	# Effective stage label & code
	effective_stage = raw_stage
	if over_7_days_achieved:
		effective_stage = "completed_7_days"
	elif working_status == "left_before_over_7d":
		effective_stage = "dropped_early"
	elif actual_start_date and effective_stage not in ("completed_7_days", "dropped_early", "stopped"):
		# Even if DB worker_stage was set to completed_7_days at 7 days in legacy data,
		# if confirmed_workdays < 8, keep stage as working_care so 7 days is NOT shown as > 7 days!
		effective_stage = "working_care"
	elif raw_stage == "completed_7_days" and not over_7_days_achieved:
		effective_stage = "working_care" if actual_start_date else "consulting"
	elif joining_status in ("pending", "rescheduled") and not actual_start_date:
		effective_stage = "joining_scheduled"
	elif interview_status in ("passed", "skipped") and not expected_join_date and not actual_start_date:
		effective_stage = "interview_passed"
	elif interview_status in ("pending", "rescheduled") and not actual_start_date:
		effective_stage = "interview_scheduled"
	elif wi_status == "closed" and not over_7_days_achieved and effective_stage != "dropped_early":
		effective_stage = "stopped"
	elif cint(wi_row.get("attempt_count") or 0) > 0 and effective_stage == "new_contact":
		effective_stage = "consulting"

	owner_at_placement = (
		meta.get("owner_at_placement")
		or (
			wi_row.get("assigned_to") or wi_row.get("owner_at_close") or wi_row.get("closed_by")
			if actual_start_date
			else None
		)
		or ""
	)

	milestone_hint = ""
	if actual_start_date:
		if over_7_days_achieved:
			milestone_hint = f"Đã đạt mốc Trên 7 ngày ({confirmed_workdays} ngày đi làm thực tế đã xác nhận, yêu cầu ≥ 8 ngày)."
		elif confirmed_workdays == 7:
			milestone_hint = "Đã xác nhận 7 ngày thực tế — Chưa đạt mốc Trên 7 ngày (yêu cầu > 7 ngày, tức từ 8 ngày thực tế trở lên)."
		elif working_status == "left_before_over_7d":
			milestone_hint = f"Đã nghỉ việc trước mốc Trên 7 ngày ({confirmed_workdays} ngày thực tế; lý do: {leave_reason or '—'})."
		elif over_7_days_status == "due_unverified":
			milestone_hint = f"Đã đến hạn kiểm tra mốc Trên 7 ngày (dự kiến {expected_milestone_check_date}) — hiện xác nhận {confirmed_workdays} ngày thực tế, cần xác minh ≥ 8 ngày."
		else:
			milestone_hint = f"Đang theo dõi sau nhận việc ({confirmed_workdays} ngày thực tế đã xác nhận / cần ≥ 8 ngày để đạt mốc Trên 7 ngày)."

	return {
		"worker_stage": effective_stage,
		"worker_stage_label": STAGE_LABELS_VI.get(effective_stage, effective_stage),
		"interview_date": interview_date,
		"interview_time": meta.get("interview_time") or "",
		"interview_location": meta.get("interview_location") or "",
		"interview_status": interview_status,
		"actual_interview_date": actual_interview_date,
		"interview_note": meta.get("interview_note") or "",
		"skip_interview_reason": meta.get("skip_interview_reason") or "",
		"interview_reschedule_count": cint(meta.get("interview_reschedule_count") or 0),
		"expected_join_date": expected_join_date,
		"joining_status": joining_status,
		"joining_note": meta.get("joining_note") or "",
		"target_position": meta.get("target_position") or "",
		"actual_start_date": actual_start_date,
		"actual_position": meta.get("actual_position") or meta.get("target_position") or "",
		"owner_at_placement": owner_at_placement,
		"expected_milestone_check_date": expected_milestone_check_date,
		"calendar_days_since_start": calendar_days_since_start,
		"confirmed_workdays": confirmed_workdays,
		"required_over_7_workdays": MIN_WORKDAYS_FOR_OVER_7_DAYS,
		"workday_check_date": workday_check_date,
		"confirmation_source": meta.get("over_7d_source") or meta.get("confirmation_source") or "",
		"confirmation_source_label": CONFIRMATION_SOURCE_LABELS.get(
			str(meta.get("over_7d_source") or meta.get("confirmation_source") or ""),
			str(meta.get("over_7d_source") or meta.get("confirmation_source") or ""),
		),
		"evidence_note": meta.get("over_7d_evidence") or meta.get("evidence_note") or "",
		"over_7_days_achieved": over_7_days_achieved,
		"over_7_days_status": over_7_days_status,
		"over_7d_achieved_at": meta.get("over_7d_achieved_at")
		or (wi_row.get("completed_7d_at") if over_7_days_achieved else None),
		"over_7d_confirmed_by": meta.get("over_7d_confirmed_by") or "",
		"tracking_group": tracking_group,
		"working_status": working_status,
		"leave_date": leave_date,
		"leave_reason": leave_reason,
		"recare_eligible_date": str(meta.get("recare_eligible_date") or "")[:10] or None,
		"workday_confirmations": confirmations,
		"interview_appointment_id": meta.get("interview_appointment_id") or "",
		"joining_appointment_id": meta.get("joining_appointment_id") or "",
		"placement_id": meta.get("placement_id") or "",
		"milestone_event_id": meta.get("milestone_event_id") or "",
		"milestone_events": meta.get("milestone_events") or [],
		"milestone_voided": bool(meta.get("milestone_voided")),
		"cycle_number": cint(meta.get("cycle_number") or 1),
		"previous_cycle": meta.get("previous_cycle") or "",
		"cycle_source": meta.get("cycle_source")
		or wi_row.get("acquisition_channel")
		or wi_row.get("source_type")
		or "company_assigned",
		"cycle_source_group": meta.get("cycle_source_group") or wi_row.get("cycle_source_group") or "",
		"referrer": meta.get("referrer") or "",
		"next_action_text": meta.get("next_action_text") or "",
		"milestone_hint": milestone_hint,
	}


def enrich_work_item_dict(wi_row: dict, lead_row: dict | None = None, today: date | None = None) -> dict:
	"""Attach marketing care cycle metadata and strict `> 7 days` fields onto a Work Item dictionary."""
	wi_name = str(wi_row.get("work_item") or wi_row.get("work_item_id") or wi_row.get("name") or "")
	lead_name = str(wi_row.get("lead") or (lead_row.get("name") if isinstance(lead_row, dict) else "") or "")
	meta = _load_raw_meta(wi_name) if wi_name else {}
	derived = _compute_cycle_derived_state(wi_row, meta, today=today)
	lead_origin = _load_lead_origin_meta(lead_name, lead_row) if lead_name else {}

	out = dict(wi_row)
	out.update(derived)
	out["workdays_completed"] = derived["confirmed_workdays"]
	out["target_workdays"] = MIN_WORKDAYS_FOR_OVER_7_DAYS
	out["onboard_date"] = derived["actual_start_date"]
	out["original_source"] = (
		lead_origin.get("original_source")
		or (lead_row.get("source") if isinstance(lead_row, dict) else None)
		or wi_row.get("source")
		or derived["cycle_source"]
		or ""
	)
	out["original_referrer"] = lead_origin.get("original_referrer") or ""
	out["desired_area"] = lead_origin.get("desired_area") or ""
	out["desired_job"] = lead_origin.get("desired_job") or ""
	return out


def _assert_read_access(actor: str | None = None, *, allow_bod: bool = True) -> tuple[str, dict]:
	actor = actor or frappe.session.user
	if not actor or actor == "Guest":
		raise Forbidden("Bạn cần đăng nhập để truy cập chức năng này.")
	roles = _roles(actor)
	is_sys_or_admin = _is_system(actor) or ROLE_ADMIN in roles
	is_bod = ROLE_BOD in roles
	is_leader = _is_leader(actor)
	is_staff = _is_staff(actor)
	if not (is_sys_or_admin or is_bod or is_leader or is_staff):
		raise Forbidden("Tài khoản không có quyền truy cập phân hệ CSKH Marketing.")
	if is_bod and not (is_sys_or_admin or is_leader or is_staff) and not allow_bod:
		raise Forbidden("Vai trò Ban Giám đốc chỉ xem báo cáo tổng hợp (0 PII), không mở hồ sơ cá nhân.")
	scope = reporting._scope(actor)
	return actor, scope


def _can_access_work_item_row(wi_row: dict, actor: str, scope: dict) -> bool:
	roles = _roles(actor)
	if _is_system(actor) or ROLE_ADMIN in roles:
		return True
	owner = wi_row.get("assigned_to") or wi_row.get("owner_at_close") or wi_row.get("closed_by") or ""
	if owner == actor:
		return True
	if scope["scope"] in ("system", "all"):
		return True
	if scope["scope"] == "team" and owner and _in_team(actor, owner):
		return True
	return False


def _can_mutate_work_item_row(wi_row: dict, actor: str) -> tuple[bool, bool, bool]:
	"""Return `(can_mutate, is_admin, is_leader_in_scope)`."""
	roles = _roles(actor)
	is_admin = _is_system(actor) or ROLE_ADMIN in roles
	if is_admin:
		return True, True, True
	assigned_to = wi_row.get("assigned_to") or ""
	scope = reporting._scope(actor)
	is_leader_in_scope = bool(
		scope.get("scope") == "team"
		and _is_leader(actor)
		and assigned_to
		and (assigned_to == actor or _in_team(actor, assigned_to))
	)
	is_owner = bool((_is_staff(actor) or _is_leader(actor)) and assigned_to == actor)
	return bool(is_owner or is_leader_in_scope), False, is_leader_in_scope


def _fetch_lead_work_items(lead_name: str) -> list[dict]:
	cols = [
		"name",
		"campaign",
		"lead",
		"status",
		"revision",
		"assigned_to",
		"assigned_at",
		"attempt_count",
		"connected_attempt_count",
		"open_callback_task",
		"next_action_due",
		"owner_at_close",
		"closed_at",
		"closed_by",
		"completion_reason",
		"reopened_at",
		"reopened_by",
		"reopen_reason",
		"creation",
		"modified",
	]
	for opt in (
		"source_type",
		"acquisition_channel",
		"target_factory",
		"target_industrial_zone",
		"worker_stage",
		"interview_date",
		"onboard_date",
		"workdays_completed",
		"target_workdays",
		"last_workday_logged_on",
		"completed_7d_at",
		"dropout_reason",
		"cycle_number",
		"previous_work_item",
		"cycle_source_group",
		"referrer",
		"has_gt7d_milestone",
		"legacy_7d_rule",
	):
		if frappe.db.has_column("CSKH Work Item", opt):
			cols.append(opt)

	rows = frappe.db.get_all(
		"CSKH Work Item",
		filters={"lead": lead_name},
		fields=cols,
	)
	rows.sort(key=lambda r: (str(r.get("creation") or r.get("assigned_at") or ""), str(r.get("name") or "")))
	return rows


def lookup_worker_by_phone(phone: str | None, actor: str | None = None) -> dict:
	"""Phone search & duplicate check returning worker profile, current cycle, and historical cycles."""
	actor, scope = _assert_read_access(actor, allow_bod=False)
	raw_phone = parse_optional_str(phone, "Số điện thoại không hợp lệ.")
	if not raw_phone:
		raise InvalidPhoneError("Vui lòng nhập số điện thoại người lao động.")
	try:
		normalized = normalize_vn_phone(raw_phone)
	except InvalidPhone as exc:
		raise InvalidPhoneError(
			"Số điện thoại không đúng chuẩn di động Việt Nam (10 số bắt đầu bằng 03, 05, 07, 08, 09)."
		) from exc

	national = intake_svc.to_national_phone(normalized)
	lead_name = intake_svc.identity_service.find_by_phone(
		normalized
	) or intake_svc.identity_service.find_lead_by_phone(normalized)
	if not lead_name and hasattr(frappe, "db") and frappe.db.table_exists("CSKH Worker Phone"):
		wp_lead = frappe.db.get_value(
			"CSKH Worker Phone",
			{"normalized_phone": normalized, "is_active": 1},
			"lead",
		)
		if wp_lead:
			lead_name = str(wp_lead)
	if not lead_name:
		return {
			"valid": True,
			"found": False,
			"exists": False,
			"status": "available",
			"can_claim": True,
			"can_open_new_cycle": True,
			"normalized_phone": normalized,
			"national_phone": national,
			"message": "Chưa có hồ sơ với số điện thoại này — có thể tạo hồ sơ & mở đợt chăm sóc mới ngay.",
			"worker": None,
			"current_cycle": None,
			"cycle_history": [],
		}

	lead_cols = ["name", "lead_name", "first_name", "mobile_no", "source", "status"]
	for opt_l in (
		"cskh_worker_code",
		"cskh_raw_phone_initial",
		"cskh_initial_source_group",
		"cskh_initial_source_detail",
		"cskh_initial_referrer",
		"cskh_is_placeholder_name",
		"cskh_do_not_contact",
		"cskh_dnc_reason",
		"cskh_dnc_at",
		"cskh_birth_year",
		"cskh_gender",
		"cskh_current_area",
		"cskh_id_card_status",
		"cskh_worker_tags",
		"cskh_zalo_phone",
	):
		if frappe.db.has_column("CRM Lead", opt_l):
			lead_cols.append(opt_l)
	lead_row = frappe.db.get_value("CRM Lead", lead_name, lead_cols, as_dict=True) or frappe._dict(
		name=lead_name
	)
	dnc_flag = bool(cint(lead_row.get("cskh_do_not_contact") or 0))
	all_cycles = _fetch_lead_work_items(lead_name)
	active_wi = next((w for w in reversed(all_cycles) if w.get("status") in ACTIVE_WORK_ITEM_STATES), None)

	roles = _roles(actor)
	is_admin = _is_system(actor) or ROLE_ADMIN in roles

	if active_wi and not _can_access_work_item_row(active_wi, actor, scope):
		# Protected by another staff member outside caller's scope -> 0 PII leaked!
		return {
			"valid": True,
			"found": True,
			"exists": True,
			"status": "protected_other",
			"can_claim": False,
			"can_open_new_cycle": False,
			"normalized_phone": normalized,
			"national_phone": national,
			"message": "Trùng bảo hộ: Số điện thoại này đang có đợt chăm sóc đang mở do nhân viên khác phụ trách.",
			"worker": None,
			"current_cycle": None,
			"cycle_history": [],
		}

	if not active_wi and _has_v6_marketing_tables():
		from crm_cskh import v6_permissions

		if not v6_permissions.is_worker_lead_readable(str(lead_name), user=actor):
			can_reopen = False if dnc_flag else True
			return {
				"valid": True,
				"found": True,
				"exists": True,
				"status": "do_not_contact" if dnc_flag else "reusable",
				"can_claim": can_reopen,
				"can_open_new_cycle": can_reopen,
				"normalized_phone": normalized,
				"national_phone": national,
				"message": (
					"Hồ sơ đang gắn cờ Không liên hệ lại (DNC)."
					if dnc_flag
					else "Hồ sơ lịch sử đã đóng thuộc nhóm khác — có thể mở đợt chăm sóc lại; thông tin cá nhân lịch sử được ẩn theo phạm vi quyền."
				),
				"worker": None,
				"current_cycle": None,
				"cycle_history": [],
			}

	# Authorized to view existing worker profile & cycle history (either owned by caller, in team/admin scope, or all cycles are closed)
	today = _today_in_site_tz()
	enriched_cycles = []
	for idx, cyc in enumerate(all_cycles, start=1):
		camp_title = (
			frappe.db.get_value("CSKH Campaign", cyc.get("campaign"), "title") if cyc.get("campaign") else ""
		) or ""
		cyc_copy = dict(cyc)
		cyc_copy["work_item"] = cyc["name"]
		cyc_copy["campaign_title"] = camp_title
		enriched = enrich_work_item_dict(cyc_copy, lead_row=lead_row, today=today)
		enriched["cycle_number"] = cint(cyc.get("cycle_number") or idx)
		enriched_cycles.append(enriched)

	current_cycle = next(
		(c for c in reversed(enriched_cycles) if c.get("status") in ACTIVE_WORK_ITEM_STATES),
		enriched_cycles[-1] if enriched_cycles else None,
	)

	lead_origin = dict(_load_lead_origin_meta(lead_name, lead_row))
	if not lead_origin.get("original_source") and enriched_cycles:
		lead_origin["original_source"] = (
			lead_row.get("cskh_initial_source_detail")
			or lead_row.get("cskh_initial_source_group")
			or lead_row.get("source")
			or enriched_cycles[0].get("cycle_source")
			or enriched_cycles[0].get("acquisition_channel")
			or "company_assigned"
		)
		lead_origin.setdefault("original_referrer", enriched_cycles[0].get("referrer") or "")

	if dnc_flag:
		status = "do_not_contact"
		can_open_new = bool(is_admin)
		msg = "Hồ sơ đang gắn cờ Không liên hệ lại (DNC). Chỉ Quản trị viên mới được phép mở khóa kèm lý do."
	elif active_wi:
		if active_wi.get("assigned_to") == actor:
			status = "owned_by_me"
			msg = f"Hồ sơ đang do bạn phụ trách (Đợt #{current_cycle['cycle_number']} — {current_cycle['worker_stage_label']})."
		else:
			status = "active_in_scope"
			msg = f"Hồ sơ đang có đợt chăm sóc mở thuộc {active_wi.get('assigned_to')} (Đợt #{current_cycle['cycle_number']})."
		can_open_new = False
	else:
		status = "reusable"
		can_open_new = True
		msg = f"Hồ sơ đã có trong hệ thống ({len(enriched_cycles)} đợt lịch sử, hiện đã đóng) — có thể mở đợt chăm sóc lại."

	worker_code_lookup = (
		lead_row.get("cskh_worker_code") if frappe.db.has_column("CRM Lead", "cskh_worker_code") else None
	) or f"WKR-{lead_name}"
	worker_info = {
		"lead": lead_name,
		"worker_code": worker_code_lookup,
		"display_name": lead_row.get("lead_name") or lead_row.get("first_name") or lead_name,
		"normalized_phone": normalized,
		"national_phone": national,
		"zalo_phone": lead_row.get("cskh_zalo_phone") or "",
		"birth_year": cint(lead_row.get("cskh_birth_year")) if lead_row.get("cskh_birth_year") else None,
		"gender": lead_row.get("cskh_gender") or "",
		"current_area": lead_row.get("cskh_current_area") or "",
		"desired_area": lead_origin.get("desired_area") or "",
		"desired_job": lead_origin.get("desired_job") or "",
		"id_card_status": lead_row.get("cskh_id_card_status") or "",
		"worker_tags": lead_row.get("cskh_worker_tags") or "",
		"original_source": lead_origin.get("original_source") or lead_row.get("source") or "",
		"initial_source_group": lead_row.get("cskh_initial_source_group")
		or lead_origin.get("original_source")
		or "",
		"original_referrer": lead_origin.get("original_referrer") or "",
		"do_not_contact": dnc_flag,
		"dnc_reason": lead_row.get("cskh_dnc_reason") or "",
		"total_cycles": len(enriched_cycles),
	}

	return {
		"valid": True,
		"found": True,
		"exists": True,
		"status": status,
		"can_claim": can_open_new,
		"can_open_new_cycle": can_open_new,
		"work_item": current_cycle["work_item"] if current_cycle else None,
		"campaign": current_cycle.get("campaign") if current_cycle else None,
		"campaign_title": current_cycle.get("campaign_title") if current_cycle else "",
		"worker_stage": current_cycle.get("worker_stage") if current_cycle else "new_contact",
		"normalized_phone": normalized,
		"national_phone": national,
		"message": msg,
		"worker": worker_info,
		"current_cycle": current_cycle,
		"cycle_history": list(reversed(enriched_cycles)),
	}


def get_worker_care_profile(
	*,
	work_item: str | None = None,
	lead: str | None = None,
	phone: str | None = None,
	actor: str | None = None,
) -> dict:
	"""Return complete worker record view: current cycle, all historical cycles, contact history, transfer history, and expected/actual/confirmed dates."""
	actor, scope = _assert_read_access(actor, allow_bod=False)
	wi_id = parse_optional_str(work_item, "Mã đợt chăm sóc không hợp lệ.")
	lead_id = parse_optional_str(lead, "Mã hồ sơ người lao động không hợp lệ.")
	phone_val = parse_optional_str(phone, "Số điện thoại không hợp lệ.")

	if phone_val and not wi_id and not lead_id:
		lookup = lookup_worker_by_phone(phone_val, actor=actor)
		if not lookup.get("found") or not lookup.get("worker"):
			raise NotFound("Không tìm thấy hồ sơ người lao động theo số điện thoại này.")
		lead_id = lookup["worker"]["lead"]
		wi_id = lookup.get("work_item")

	if wi_id and not lead_id:
		lead_id = frappe.db.get_value("CSKH Work Item", wi_id, "lead")
		if not lead_id:
			raise NotFound("Không tìm thấy đợt chăm sóc.")

	if not lead_id:
		raise InvalidRequest("Cần cung cấp mã đợt chăm sóc (work_item), mã hồ sơ (lead) hoặc số điện thoại.")

	all_cycles = _fetch_lead_work_items(lead_id)
	if not all_cycles:
		raise NotFound("Không tìm thấy đợt chăm sóc nào cho hồ sơ người lao động này.")

	target_wi = None
	if wi_id:
		target_wi = next((w for w in all_cycles if w["name"] == wi_id), None)
	if not target_wi:
		target_wi = next(
			(w for w in reversed(all_cycles) if w.get("status") in ACTIVE_WORK_ITEM_STATES),
			all_cycles[-1],
		)

	if not _can_access_work_item_row(target_wi, actor, scope):
		raise Forbidden("Bạn không có quyền truy cập hồ sơ người lao động này.")
	if _has_v6_marketing_tables():
		from crm_cskh import v6_permissions

		if not v6_permissions.is_worker_lead_readable(str(lead_id), user=actor):
			raise Forbidden(
				"Hồ sơ người lao động này đã bàn giao hoặc thuộc nhóm khác; bạn không có quyền xem thông tin cá nhân."
			)

	lead_cols = ["name", "lead_name", "first_name", "mobile_no", "source", "status"]
	for opt_l in (
		"cskh_worker_code",
		"cskh_raw_phone_initial",
		"cskh_initial_source_group",
		"cskh_initial_source_detail",
		"cskh_initial_referrer",
		"cskh_is_placeholder_name",
		"cskh_do_not_contact",
		"cskh_dnc_reason",
		"cskh_dnc_at",
		"cskh_birth_year",
		"cskh_gender",
		"cskh_current_area",
		"cskh_id_card_status",
		"cskh_worker_tags",
		"cskh_zalo_phone",
	):
		if frappe.db.has_column("CRM Lead", opt_l):
			lead_cols.append(opt_l)
	lead_row = frappe.db.get_value("CRM Lead", lead_id, lead_cols, as_dict=True) or frappe._dict(name=lead_id)

	today = _today_in_site_tz()
	enriched_cycles = []
	for idx, cyc in enumerate(all_cycles, start=1):
		camp_title = (
			frappe.db.get_value("CSKH Campaign", cyc.get("campaign"), "title") if cyc.get("campaign") else ""
		) or ""
		cyc_copy = dict(cyc)
		cyc_copy["work_item"] = cyc["name"]
		cyc_copy["campaign_title"] = camp_title
		enriched = enrich_work_item_dict(cyc_copy, lead_row=lead_row, today=today)
		enriched["cycle_number"] = cint(cyc.get("cycle_number") or idx)
		enriched_cycles.append(enriched)

	selected_cycle = next(
		(c for c in enriched_cycles if c["work_item"] == target_wi["name"]),
		enriched_cycles[-1],
	)

	# Transfer / ownership history across the selected cycle (and all cycles of this worker)
	transfer_history = []
	for cyc in enriched_cycles:
		hist_rows = frappe.db.get_all(
			"CSKH Assignment History",
			filters={"work_item": cyc["work_item"]},
			fields=[
				f
				for f in (
					"name",
					"event_id",
					"work_item",
					"action",
					"from_user",
					"to_user",
					"actor",
					"event_at",
					"ownership_start",
					"ownership_end",
					"reason",
				)
				if frappe.db.has_column("CSKH Assignment History", f)
				or f in ("name", "work_item", "action", "from_user", "to_user", "actor", "event_at", "reason")
			],
		)
		for h in hist_rows:
			transfer_history.append(
				{
					"event_id": h.get("event_id") or h.get("name"),
					"work_item": cyc["work_item"],
					"cycle_number": cyc["cycle_number"],
					"action": h.get("action") or "assign",
					"from_user": h.get("from_user") or "",
					"to_user": h.get("to_user") or "",
					"actor": h.get("actor") or "",
					"event_at": h.get("event_at") or h.get("ownership_start"),
					"ownership_start": h.get("ownership_start"),
					"ownership_end": h.get("ownership_end"),
					"reason": ownership.display_history_reason(dict(h))
					if hasattr(ownership, "display_history_reason")
					else (h.get("reason") or ""),
				}
			)
	transfer_history.sort(key=lambda item: str(item.get("event_at") or ""), reverse=True)

	# Contact history for the selected cycle
	contact_history = []
	att_rows = frappe.db.get_all(
		"CSKH Contact Attempt",
		filters={"work_item": selected_cycle["work_item"]},
		fields=[
			f
			for f in (
				"name",
				"work_item",
				"performed_by",
				"owner_at_attempt",
				"occurred_at",
				"recorded_at",
				"channel",
				"outcome_code",
				"outcome_label_snapshot",
				"connected_snapshot",
				"contact_attempt_snapshot",
				"verification_status",
				"note",
				"creation",
			)
			if frappe.db.has_column("CSKH Contact Attempt", f)
			or f in ("name", "work_item", "performed_by", "channel", "outcome_code", "note", "creation")
		],
	)
	for att in att_rows:
		contact_history.append(
			{
				"attempt_id": att.get("name"),
				"work_item": att.get("work_item"),
				"performed_by": att.get("performed_by") or "",
				"owner_at_attempt": att.get("owner_at_attempt") or "",
				"occurred_at": att.get("occurred_at") or att.get("creation"),
				"recorded_at": att.get("recorded_at") or att.get("creation"),
				"channel": att.get("channel") or "phone_call",
				"outcome_code": att.get("outcome_code") or "",
				"outcome_label": att.get("outcome_label_snapshot") or att.get("outcome_code") or "",
				"is_connected": bool(cint(att.get("connected_snapshot") or 0)),
				"verification_status": att.get("verification_status") or "self_reported",
				"note": att.get("note") or "",
			}
		)
	contact_history.sort(key=lambda item: str(item.get("occurred_at") or ""), reverse=True)

	can_mutate, is_admin, is_leader_in_scope = _can_mutate_work_item_row(selected_cycle, actor)
	is_active_cycle = selected_cycle.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES
	dnc_flag = bool(cint(lead_row.get("cskh_do_not_contact") or 0))
	has_any_active_cycle = any(c.get("status") in ACTIVE_WORK_ITEM_STATES for c in enriched_cycles)

	lead_origin = _load_lead_origin_meta(lead_id, lead_row)
	worker_code_val = (
		lead_row.get("cskh_worker_code") if frappe.db.has_column("CRM Lead", "cskh_worker_code") else None
	) or f"WKR-{lead_id}"
	worker_info = {
		"lead": lead_id,
		"worker_code": worker_code_val,
		"display_name": lead_row.get("lead_name") or lead_row.get("first_name") or lead_id,
		"full_name": lead_row.get("lead_name") or lead_row.get("first_name") or lead_id,
		"phone": lead_row.get("mobile_no") or "",
		"national_phone": intake_svc.to_national_phone(lead_row.get("mobile_no")),
		"primary_phone": intake_svc.to_national_phone(lead_row.get("mobile_no")),
		"zalo_phone": lead_row.get("cskh_zalo_phone") or "",
		"birth_year": cint(lead_row.get("cskh_birth_year")) if lead_row.get("cskh_birth_year") else None,
		"gender": lead_row.get("cskh_gender") or "",
		"current_area": lead_row.get("cskh_current_area") or "",
		"desired_area": lead_origin.get("desired_area") or "",
		"desired_job": lead_origin.get("desired_job") or "",
		"id_card_status": lead_row.get("cskh_id_card_status") or "",
		"worker_tags": lead_row.get("cskh_worker_tags") or "",
		"original_source": selected_cycle.get("original_source") or lead_row.get("source") or "",
		"initial_source_group": (
			lead_row.get("cskh_initial_source_group")
			if frappe.db.has_column("CRM Lead", "cskh_initial_source_group")
			else None
		)
		or selected_cycle.get("original_source")
		or "",
		"original_referrer": selected_cycle.get("original_referrer") or "",
		"do_not_contact": dnc_flag,
		"dnc_reason": lead_row.get("cskh_dnc_reason") or "",
	}

	v6_dossier: dict = {}
	if _has_v6_marketing_tables():
		try:
			from crm_cskh.services import marketing_placement

			v6_dossier = marketing_placement.get_worker_dossier(
				lead=lead_id, work_item=selected_cycle["work_item"], actor=actor
			)
		except Exception:
			v6_dossier = {}

	return {
		"worker": {**worker_info, **(v6_dossier.get("worker") or {})},
		"current_cycle": selected_cycle,
		"active_cycle": v6_dossier.get("active_cycle") or (selected_cycle if is_active_cycle else None),
		"cycle_history": list(reversed(enriched_cycles)),
		"cycles": v6_dossier.get("cycles") or list(reversed(enriched_cycles)),
		"interviews": v6_dossier.get("interviews") or [],
		"joining_appointments": v6_dossier.get("joining_appointments") or [],
		"placements": v6_dossier.get("placements") or [],
		"workday_confirmations": v6_dossier.get("workday_confirmations")
		or selected_cycle.get("workday_confirmations")
		or [],
		"milestones": v6_dossier.get("milestones") or selected_cycle.get("milestone_events") or [],
		"audit_events": v6_dossier.get("audit_events") or [],
		"contact_history": contact_history,
		"transfer_history": transfer_history,
		"assignment_history": v6_dossier.get("assignment_history") or transfer_history,
		"dates_summary": {
			"expected": {
				"interview_date": selected_cycle.get("interview_date"),
				"interview_time": selected_cycle.get("interview_time"),
				"expected_join_date": selected_cycle.get("expected_join_date"),
				"expected_milestone_check_date": selected_cycle.get("expected_milestone_check_date"),
				"next_action_due": selected_cycle.get("next_action_due"),
			},
			"actual": {
				"actual_interview_date": selected_cycle.get("actual_interview_date"),
				"interview_status": selected_cycle.get("interview_status"),
				"actual_start_date": selected_cycle.get("actual_start_date"),
				"leave_date": selected_cycle.get("leave_date"),
				"over_7d_achieved_at": selected_cycle.get("over_7d_achieved_at"),
			},
			"confirmed_workdays": {
				"confirmed_workdays": selected_cycle.get("confirmed_workdays", 0),
				"required_over_7_workdays": MIN_WORKDAYS_FOR_OVER_7_DAYS,
				"calendar_days_since_start": selected_cycle.get("calendar_days_since_start"),
				"workday_check_date": selected_cycle.get("workday_check_date"),
				"confirmation_source": selected_cycle.get("confirmation_source"),
				"confirmation_source_label": selected_cycle.get("confirmation_source_label"),
				"evidence_note": selected_cycle.get("evidence_note"),
				"over_7_days_achieved": selected_cycle.get("over_7_days_achieved", False),
				"over_7_days_status": selected_cycle.get("over_7_days_status"),
				"tracking_group": selected_cycle.get("tracking_group"),
				"milestone_hint": selected_cycle.get("milestone_hint"),
				"placement_id": selected_cycle.get("placement_id") or "",
				"milestone_event_id": selected_cycle.get("milestone_event_id") or "",
				"milestone_events": selected_cycle.get("milestone_events") or [],
				"milestone_voided": bool(selected_cycle.get("milestone_voided")),
			},
		},
		"capabilities": {
			"can_record_attempt": bool(can_mutate and is_active_cycle and not dnc_flag),
			"can_update_lifecycle": bool(can_mutate and is_active_cycle and not dnc_flag),
			"can_confirm_workdays": bool(
				can_mutate
				and (is_active_cycle or is_admin or is_leader_in_scope)
				and bool(selected_cycle.get("actual_start_date"))
			),
			"can_adjust_milestone": bool(is_admin or is_leader_in_scope),
			"can_open_new_cycle": bool(
				(not has_any_active_cycle and (not dnc_flag or is_admin))
				or (is_active_cycle and can_mutate and (not dnc_flag or is_admin))
			),
			"can_override_dnc": bool(is_admin or is_leader_in_scope),
			"can_transfer_owner": bool(
				(
					is_admin
					and (
						selected_cycle.get("status") == "queued"
						or (
							selected_cycle.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES
							and bool(selected_cycle.get("assigned_to"))
						)
					)
				)
				or (
					is_leader_in_scope
					and selected_cycle.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES
					and bool(selected_cycle.get("assigned_to"))
					and bool(ownership.get_manager_hierarchy_bounds(actor))
				)
			),
		},
		"as_of": now_datetime(),
	}


def execute_lifecycle_action(
	*,
	work_item: str | None = None,
	action_type: str | None = None,
	interview_date: str | None = None,
	interview_time: str | None = None,
	interview_location: str | None = None,
	interview_status: str | None = None,
	actual_interview_date: str | None = None,
	skip_interview_reason: str | None = None,
	reschedule_reason: str | None = None,
	expected_join_date: str | None = None,
	joining_status: str | None = None,
	target_factory: str | None = None,
	target_industrial_zone: str | None = None,
	target_position: str | None = None,
	actual_start_date: str | None = None,
	actual_position: str | None = None,
	check_date: str | None = None,
	confirmed_workdays=None,
	confirmation_source: str | None = None,
	evidence_note: str | None = None,
	decrease_reason: str | None = None,
	working_status: str | None = None,
	leave_date: str | None = None,
	leave_reason: str | None = None,
	recare_eligible_date: str | None = None,
	close_cycle=False,
	next_action_due: str | None = None,
	next_action_text: str | None = None,
	cycle_source: str | None = None,
	source_group: str | None = None,
	source_detail: str | None = None,
	lead_source: str | None = None,
	campaign: str | None = None,
	referrer: str | None = None,
	target_assignee: str | None = None,
	override_dnc=False,
	milestone_event_id: str | None = None,
	milestone_action: str | None = None,
	new_achieved_date: str | None = None,
	note: str | None = None,
	idempotency_key: str | None = None,
	actor: str | None = None,
) -> dict:
	"""Execute a worker care lifecycle step WITHOUT inflating contact attempt counts.

	Supported `action_type`:
	  - `update_cycle_info`: update cycle source, referrer (CTV), factory, KCN, desired area/job, next action
	  - `schedule_callback`: schedule/reschedule follow-up reminder (`next_action_due`, `next_action_text`)
	  - `schedule_interview`: set/reschedule expected interview appointment (`interview_date`, `target_factory`, etc.)
	  - `record_interview_result`: record actual interview attendance & result (`passed` | `failed` | `no_show` | `cancelled` | `skipped`)
	  - `schedule_joining`: set/update expected joining appointment (`expected_join_date`, `joining_status`) — never counted as actual placement
	  - `record_actual_start`: confirm actual start date at factory (`actual_start_date <= today`), stamp `owner_at_placement`
	  - `confirm_workdays`: record evidence-backed actual workdays completed (`>= 8` required for `> 7 days` milestone; `7` does NOT qualify)
	  - `record_resignation`: record resignation (`leave_date`, `leave_reason`, preserve `> 7 days` if already achieved)
	  - `adjust_milestone`: Manager/Admin milestone correction with reason (`void` | `reinstate` | `update_achieved_date`)
	  - `reopen_new_cycle` / `switch_factory_new_cycle`: close old cycle if active and open a new care cycle with `0` carried-over workdays
	"""
	actor, scope = _assert_read_access(actor, allow_bod=False)
	act_key = (parse_optional_str(action_type, "Loại thao tác không hợp lệ.") or "").strip().lower()
	valid_actions = (
		"update_cycle_info",
		"schedule_callback",
		"schedule_interview",
		"record_interview_result",
		"schedule_joining",
		"record_actual_start",
		"confirm_workdays",
		"record_resignation",
		"adjust_milestone",
		"reopen_new_cycle",
		"switch_factory_new_cycle",
	)
	if act_key not in valid_actions:
		raise InvalidRequest(f"Loại thao tác tiến trình không hợp lệ: {act_key}.")

	wi_id = parse_optional_str(work_item, "Mã đợt chăm sóc không hợp lệ.")
	if not wi_id:
		raise InvalidRequest("Mã đợt chăm sóc (work_item) là bắt buộc.")

	wi_cols = [
		"name",
		"lead",
		"campaign",
		"status",
		"revision",
		"assigned_to",
		"assigned_at",
		"attempt_count",
		"connected_attempt_count",
		"open_callback_task",
		"next_action_due",
		"owner_at_close",
		"closed_by",
		"closed_at",
	]
	for opt in (
		"source_type",
		"acquisition_channel",
		"target_factory",
		"target_industrial_zone",
		"worker_stage",
		"interview_date",
		"onboard_date",
		"workdays_completed",
		"target_workdays",
		"last_workday_logged_on",
		"completed_7d_at",
		"dropout_reason",
		"cycle_number",
		"previous_work_item",
		"cycle_source_group",
		"referrer",
		"has_gt7d_milestone",
		"legacy_7d_rule",
	):
		if frappe.db.has_column("CSKH Work Item", opt):
			wi_cols.append(opt)

	wi = frappe.db.get_value("CSKH Work Item", wi_id, wi_cols, as_dict=True)
	if not wi:
		raise NotFound("Không tìm thấy đợt chăm sóc.")

	can_mutate, is_admin, is_leader_in_scope = _can_mutate_work_item_row(wi, actor)
	if act_key in ("reopen_new_cycle", "switch_factory_new_cycle"):
		if not (can_mutate or is_admin or is_leader_in_scope or _can_access_work_item_row(wi, actor, scope)):
			raise Forbidden("Bạn không có quyền mở đợt chăm sóc lại trên hồ sơ này.")
	else:
		if not can_mutate:
			if wi.get("assigned_to") and wi.get("assigned_to") != actor and _is_staff(actor):
				raise OwnershipChanged(
					"Hồ sơ người lao động này không thuộc quyền phụ trách hiện tại của bạn."
				)
			raise Forbidden(
				"Chỉ người phụ trách hiện tại, Trưởng nhóm hoặc Quản trị viên mới được cập nhật tiến trình."
			)
		if wi.get("status") not in OWNED_ACTIVE_WORK_ITEM_STATES and not (
			act_key in ("confirm_workdays", "adjust_milestone") and (is_admin or is_leader_in_scope)
		):
			raise WorkItemNotActive(
				"Đợt chăm sóc này đã kết thúc, không thể cập nhật trực tiếp. Hãy mở đợt chăm sóc lại nếu cần."
			)

	today = _today_in_site_tz()
	now_dt = now_datetime()
	meta = _load_raw_meta(wi.name)
	cur_state = _compute_cycle_derived_state(wi, meta, today=today)
	clean_note = sanitize_note_text(parse_optional_str(note, "Ghi chú không hợp lệ."), max_length=2000)
	fac_val = sanitize_cell(parse_optional_str(target_factory, "Đơn vị tiếp nhận không hợp lệ.") or "")[:140]
	iz_val = sanitize_cell(parse_optional_str(target_industrial_zone, "Khu công nghiệp không hợp lệ.") or "")[
		:140
	]
	pos_val = sanitize_cell(
		parse_optional_str(actual_position or target_position, "Vị trí công việc không hợp lệ.") or ""
	)[:140]

	# Preserve original worker source on Lead BEFORE mutating `meta` with new cycle parameters
	lead_origin = _load_lead_origin_meta(wi.lead)
	if not lead_origin.get("original_source"):
		orig_src = (
			frappe.db.get_value("CRM Lead", wi.lead, "source")
			or wi.get("acquisition_channel")
			or wi.get("source_type")
			or "company_assigned"
		)
		_save_lead_origin_meta(
			wi.lead,
			{
				"original_source": orig_src,
				"original_referrer": meta.get("referrer") or wi.get("referrer") or "",
			},
		)

	wi_updates: dict = {}
	if fac_val:
		wi_updates["target_factory"] = fac_val
		meta["target_factory"] = fac_val
	if iz_val:
		wi_updates["target_industrial_zone"] = iz_val
		meta["target_industrial_zone"] = iz_val
	if pos_val:
		meta["target_position"] = pos_val
		meta["actual_position"] = pos_val
	if referrer is not None:
		clean_ref_val = sanitize_cell(parse_optional_str(referrer, "CTV không hợp lệ.") or "")[:100]
		meta["referrer"] = clean_ref_val
		wi_updates["referrer"] = clean_ref_val
	clean_cycle_src_param = ""
	raw_cycle_det = (
		parse_optional_str(source_detail, "Tên nguồn đợt không hợp lệ.")
		or parse_optional_str(lead_source, "Tên nguồn đợt không hợp lệ.")
		or parse_optional_str(cycle_source, "Nguồn đợt không hợp lệ.")
	)
	raw_cycle_grp = parse_optional_str(source_group, "Nhóm nguồn báo cáo không hợp lệ.")
	if raw_cycle_det or raw_cycle_grp:
		cycle_src_binding = lead_sources.resolve_source_binding(
			raw_source_group=raw_cycle_grp,
			raw_source_detail=raw_cycle_det,
			default_group="other",
			fallback_detail_if_empty=raw_cycle_grp or "other",
			strict_group=bool(raw_cycle_grp and raw_cycle_det),
		)
		clean_src = str(cycle_src_binding["source_detail"])[:140]
		clean_cycle_src_param = clean_src
		meta["cycle_source"] = clean_src
		wi_updates["acquisition_channel"] = clean_src
		if frappe.db.has_column("CSKH Work Item", "cycle_source_group"):
			wi_updates["cycle_source_group"] = str(cycle_src_binding["source_group"])
	if next_action_text is not None:
		meta["next_action_text"] = sanitize_note_text(
			parse_optional_str(next_action_text, "Việc tiếp theo không hợp lệ."),
			max_length=500,
		)
	if next_action_due is not None and str(next_action_due).strip():
		wi_updates["next_action_due"] = str(next_action_due).strip()

	if act_key == "update_cycle_info":
		pass

	elif act_key == "schedule_callback":
		due_raw = parse_optional_str(next_action_due, "Thời hạn gọi lại không hợp lệ.")
		if not due_raw:
			raise InvalidRequest("Vui lòng chọn ngày giờ hẹn gọi lại / hạn xử lý tiếp theo.")
		wi_updates["next_action_due"] = due_raw
		if clean_note and not meta.get("next_action_text"):
			meta["next_action_text"] = clean_note
		if cur_state["worker_stage"] == "new_contact":
			meta["worker_stage"] = "consulting"
			wi_updates["worker_stage"] = "consulting"

	elif act_key == "schedule_interview":
		iv_d = _parse_iso_date(interview_date, "Ngày phỏng vấn dự kiến")
		if not iv_d:
			raise InvalidRequest("Vui lòng chọn ngày phỏng vấn dự kiến.")
		was_scheduled = bool(
			cur_state.get("interview_date")
			and cur_state.get("interview_status") in ("pending", "rescheduled")
		)
		resched_reason = sanitize_note_text(
			parse_optional_str(reschedule_reason, "Lý do dời lịch không hợp lệ."),
			max_length=500,
		)
		if was_scheduled and str(iv_d) != str(cur_state.get("interview_date")):
			if not resched_reason and not clean_note:
				raise InvalidRequest("Vui lòng nhập lý do dời lịch phỏng vấn.")
			meta["interview_reschedule_count"] = cint(meta.get("interview_reschedule_count") or 0) + 1
			meta["interview_status"] = "pending"
			iv_hist = meta.get("interview_history") if isinstance(meta.get("interview_history"), list) else []
			iv_hist.append(
				{
					"action": "reschedule",
					"from_date": cur_state.get("interview_date"),
					"to_date": iv_d.isoformat(),
					"reason": resched_reason or clean_note,
					"actor": actor,
					"at": str(now_dt),
				}
			)
			meta["interview_history"] = iv_hist
		else:
			meta["interview_status"] = "pending"

		meta["interview_date"] = iv_d.isoformat()
		if interview_time is not None:
			meta["interview_time"] = sanitize_cell(
				parse_optional_str(interview_time, "Giờ phỏng vấn không hợp lệ.") or ""
			)[:20]
		if interview_location is not None:
			meta["interview_location"] = sanitize_cell(
				parse_optional_str(interview_location, "Địa điểm phỏng vấn không hợp lệ.") or ""
			)[:200]
		if clean_note:
			meta["interview_note"] = clean_note
		if not cur_state.get("actual_start_date"):
			meta["worker_stage"] = "interview_scheduled"
			wi_updates["worker_stage"] = "interview_scheduled"
		wi_updates["interview_date"] = iv_d

	elif act_key == "record_interview_result":
		st_val = (
			(parse_optional_str(interview_status, "Kết quả phỏng vấn không hợp lệ.") or "").strip().lower()
		)
		if st_val not in ("passed", "failed", "no_show", "cancelled", "skipped"):
			raise InvalidRequest(
				"Kết quả phỏng vấn phải là: passed (Đạt), failed (Không đạt), no_show (Không đến), cancelled (Hủy) hoặc skipped (Tuyển thẳng)."
			)
		act_iv_d = _parse_iso_date(actual_interview_date or interview_date, "Ngày phỏng vấn thực tế") or today
		if st_val in ("passed", "failed") and act_iv_d > today:
			raise InvalidRequest("Ngày phỏng vấn thực tế không được lớn hơn ngày hiện tại.")
		if st_val == "skipped":
			skip_reason = sanitize_note_text(
				parse_optional_str(skip_interview_reason, "Lý do bỏ qua phỏng vấn không hợp lệ.")
				or clean_note,
				max_length=500,
			)
			if not skip_reason:
				raise InvalidRequest("Vui lòng nhập lý do bỏ qua bước phỏng vấn (đơn vị tuyển thẳng).")
			meta["skip_interview_reason"] = skip_reason

		meta["interview_status"] = st_val
		if st_val in ("passed", "failed"):
			meta["actual_interview_date"] = act_iv_d.isoformat()
		if clean_note:
			meta["interview_note"] = clean_note

		if not cur_state.get("actual_start_date"):
			if st_val in ("passed", "skipped"):
				meta["worker_stage"] = "interview_passed"
				wi_updates["worker_stage"] = "interview_passed"
			else:
				meta["worker_stage"] = "consulting"
				wi_updates["worker_stage"] = "consulting"

	elif act_key == "schedule_joining":
		join_d = _parse_iso_date(expected_join_date, "Ngày hẹn nhận việc dự kiến")
		j_status = (
			(parse_optional_str(joining_status, "Trạng thái hẹn nhận việc không hợp lệ.") or "pending")
			.strip()
			.lower()
		)
		if j_status not in ("pending", "no_show", "rescheduled", "cancelled"):
			raise InvalidRequest(
				"Trạng thái hẹn nhận việc chỉ chấp nhận: pending, no_show, rescheduled, cancelled."
			)
		if j_status in ("pending", "rescheduled") and not join_d:
			raise InvalidRequest("Vui lòng chọn ngày hẹn nhận việc dự kiến.")
		if j_status in ("no_show", "cancelled") and not clean_note:
			raise InvalidRequest("Vui lòng nhập lý do không đến nhận việc hoặc hủy hẹn nhận việc.")

		if join_d:
			meta["expected_join_date"] = join_d.isoformat()
		meta["joining_status"] = j_status
		if clean_note:
			meta["joining_note"] = clean_note

		if not cur_state.get("actual_start_date"):
			if j_status in ("pending", "rescheduled"):
				meta["worker_stage"] = "joining_scheduled"
				wi_updates["worker_stage"] = "joining_scheduled"
			else:
				meta["worker_stage"] = "consulting"
				wi_updates["worker_stage"] = "consulting"

	elif act_key == "record_actual_start":
		start_d = _parse_iso_date(actual_start_date, "Ngày bắt đầu đi làm thực tế")
		if not start_d:
			raise InvalidRequest("Vui lòng nhập ngày bắt đầu đi làm thực tế.")
		if start_d > today:
			raise InvalidRequest(
				"Ngày bắt đầu đi làm thực tế không được lớn hơn ngày hiện tại. Nếu là ngày dự kiến trong tương lai, vui lòng chọn bước Hẹn nhận việc."
			)
		eff_factory = fac_val or cur_state.get("target_factory") or wi.get("target_factory") or ""
		if not eff_factory and wi.get("campaign"):
			eff_factory = frappe.db.get_value("CSKH Campaign", wi.get("campaign"), "title") or ""
		if not eff_factory:
			raise InvalidRequest(
				"Vui lòng nhập Đơn vị tiếp nhận / Nhà máy khi xác nhận bắt đầu đi làm thực tế."
			)

		meta["actual_start_date"] = start_d.isoformat()
		meta["joining_status"] = "joined"
		meta["working_status"] = "working"
		if not meta.get("owner_at_placement"):
			meta["owner_at_placement"] = wi.get("assigned_to") or actor
		check_due_d = start_d + timedelta(days=DEFAULT_MILESTONE_CHECK_OFFSET_DAYS)
		meta["expected_milestone_check_date"] = check_due_d.isoformat()

		# Do not auto-confirm >7 days on start date; initialize confirmed_workdays to 0 (or explicit valid integer)
		if confirmed_workdays is not None and str(confirmed_workdays).strip() != "":
			init_days = parse_int(confirmed_workdays, minimum=0, field="confirmed_workdays")
			max_cal_days = (today - start_d).days + 1
			if init_days > max_cal_days:
				raise InvalidRequest(
					f"Số ngày đi làm thực tế ({init_days}) không được vượt quá số ngày lịch kể từ ngày bắt đầu ({max_cal_days} ngày)."
				)
			meta["confirmed_workdays"] = init_days
		elif meta.get("confirmed_workdays") is None:
			meta["confirmed_workdays"] = 0

		meta["worker_stage"] = "working_care"
		if not meta.get("next_action_text"):
			meta["next_action_text"] = (
				f"Theo dõi sau nhận việc (+1/+3/+8 ngày, hạn xác minh mốc > 7 ngày: {check_due_d.strftime('%d/%m/%Y')})"
			)
		wi_updates["onboard_date"] = start_d
		wi_updates["worker_stage"] = "working_care"
		wi_updates["workdays_completed"] = cint(meta.get("confirmed_workdays") or 0)
		wi_updates["target_workdays"] = MIN_WORKDAYS_FOR_OVER_7_DAYS

	elif act_key == "confirm_workdays":
		start_str = cur_state.get("actual_start_date")
		if not start_str:
			raise InvalidRequest(
				"Chưa có ngày bắt đầu đi làm thực tế. Vui lòng ghi nhận ngày bắt đầu đi làm trước khi xác nhận số ngày công."
			)
		start_d = date.fromisoformat(start_str)
		chk_d = _parse_iso_date(check_date, "Ngày kiểm tra số ngày làm") or today
		if chk_d > today:
			raise InvalidRequest("Ngày kiểm tra số ngày đi làm không được lớn hơn ngày hiện tại.")
		if chk_d < start_d:
			raise InvalidRequest(
				"Ngày kiểm tra số ngày đi làm không được nhỏ hơn ngày bắt đầu đi làm thực tế."
			)

		if confirmed_workdays is None or str(confirmed_workdays).strip() == "":
			raise InvalidRequest("Vui lòng nhập số ngày đi làm thực tế đã xác nhận (số nguyên ≥ 0).")
		days_val = parse_int(confirmed_workdays, minimum=0, field="confirmed_workdays")
		max_possible_days = (chk_d - start_d).days + 1
		if days_val > max_possible_days:
			raise InvalidRequest(
				f"Số ngày đi làm thực tế ({days_val} ngày) không thể lớn hơn khoảng ngày lịch từ ngày bắt đầu ({start_d.isoformat()}) đến ngày kiểm tra ({chk_d.isoformat()}) là {max_possible_days} ngày."
			)

		prev_days = cint(cur_state.get("confirmed_workdays") or 0)
		dec_reason = sanitize_note_text(
			parse_optional_str(decrease_reason, "Lý do điều chỉnh giảm không hợp lệ."),
			max_length=500,
		)
		if days_val < prev_days and not dec_reason:
			raise InvalidRequest(
				f"Số ngày xác nhận mới ({days_val} ngày) thấp hơn số ngày đã xác nhận trước đó ({prev_days} ngày). Vui lòng nhập lý do điều chỉnh giảm."
			)

		src_val = (
			(parse_optional_str(confirmation_source, "Nguồn xác nhận không hợp lệ.") or "worker")
			.strip()
			.lower()
		)
		if src_val not in VALID_CONFIRMATION_SOURCES:
			raise InvalidRequest("Nguồn xác nhận số ngày đi làm không hợp lệ.")
		ev_note = sanitize_note_text(
			parse_optional_str(evidence_note, "Căn cứ xác nhận không hợp lệ.") or clean_note,
			max_length=1000,
		)
		if days_val >= MIN_WORKDAYS_FOR_OVER_7_DAYS and not ev_note:
			raise InvalidRequest(
				"Để công nhận đạt mốc Trên 7 ngày (≥ 8 ngày đi làm thực tế), bắt buộc nhập ghi chú căn cứ xác minh (bảng công / nhân sự / điều phối / NLĐ xác nhận)."
			)

		wk_st = (
			(parse_optional_str(working_status, "Trạng thái làm việc không hợp lệ.") or "").strip().lower()
		)
		cur_wk_st = cur_state.get("working_status") or "working"
		if wk_st in ("left", "left_before_over_7d", "left_after_over_7d") or cur_wk_st.startswith("left"):
			# If worker already left, confirming >= 8 days requires Manager/Leader or Admin role + evidence
			if days_val >= MIN_WORKDAYS_FOR_OVER_7_DAYS and not (is_admin or is_leader_in_scope):
				raise Forbidden(
					"Hồ sơ đã ghi nhận nghỉ việc: việc xác nhận đạt mốc Trên 7 ngày (≥ 8 ngày thực tế trước khi nghỉ) cần Trưởng nhóm hoặc Quản trị viên xác minh."
				)

		confirmations = (
			list(meta.get("workday_confirmations"))
			if isinstance(meta.get("workday_confirmations"), list)
			else []
		)
		snapshot_entry = {
			"check_date": chk_d.isoformat(),
			"confirmed_workdays": days_val,
			"previous_workdays": prev_days,
			"confirmation_source": src_val,
			"confirmation_source_label": CONFIRMATION_SOURCE_LABELS.get(src_val, src_val),
			"evidence_note": ev_note,
			"decrease_reason": dec_reason if days_val < prev_days else "",
			"confirmed_by": actor,
			"confirmed_at": str(now_dt),
			"over_7_days_qualified": bool(days_val >= MIN_WORKDAYS_FOR_OVER_7_DAYS and bool(ev_note)),
		}
		confirmations.append(snapshot_entry)
		meta["workday_confirmations"] = confirmations
		meta["confirmed_workdays"] = days_val
		meta["workday_check_date"] = chk_d.isoformat()
		meta["confirmation_source"] = src_val
		meta["evidence_note"] = ev_note

		wi_updates["workdays_completed"] = days_val
		wi_updates["last_workday_logged_on"] = chk_d
		wi_updates["target_workdays"] = MIN_WORKDAYS_FOR_OVER_7_DAYS

		if days_val >= MIN_WORKDAYS_FOR_OVER_7_DAYS and ev_note:
			meta["over_7_days_achieved"] = True
			meta["over_7d_achieved_at"] = meta.get("over_7d_achieved_at") or str(now_dt)
			meta["over_7d_confirmed_by"] = actor
			meta["over_7d_source"] = src_val
			meta["over_7d_evidence"] = ev_note
			if cur_wk_st.startswith("left"):
				meta["working_status"] = "left_after_over_7d"
			else:
				meta["working_status"] = "working"
			meta["worker_stage"] = "completed_7_days"
			wi_updates["worker_stage"] = "completed_7_days"
			wi_updates["completed_7d_at"] = wi.get("completed_7d_at") or now_dt
		else:
			# Strictly < 8 days (including 7 days!): NOT achieved!
			meta["over_7_days_achieved"] = False
			meta["over_7d_achieved_at"] = None
			wi_updates["completed_7d_at"] = None
			if not cur_wk_st.startswith("left"):
				meta["working_status"] = "working"
				meta["worker_stage"] = "working_care"
				wi_updates["worker_stage"] = "working_care"

	elif act_key == "record_resignation":
		start_str = cur_state.get("actual_start_date")
		if not start_str:
			raise InvalidRequest(
				"Hồ sơ chưa có ngày bắt đầu đi làm thực tế. Nếu ứng viên từ chối trước khi nhận việc, hãy đóng đợt hoặc cập nhật trạng thái hẹn nhận việc."
			)
		start_d = date.fromisoformat(start_str)
		lv_d = _parse_iso_date(leave_date, "Ngày nghỉ việc thực tế")
		if not lv_d:
			raise InvalidRequest("Vui lòng nhập ngày nghỉ việc thực tế.")
		if lv_d < start_d:
			raise InvalidRequest("Ngày nghỉ việc thực tế không được nhỏ hơn ngày bắt đầu đi làm thực tế.")
		if lv_d > today:
			raise InvalidRequest("Ngày nghỉ việc thực tế không được lớn hơn ngày hiện tại.")

		lv_reason = sanitize_note_text(
			parse_optional_str(leave_reason, "Lý do nghỉ việc không hợp lệ.") or clean_note,
			max_length=1000,
		)
		if not lv_reason:
			raise InvalidRequest("Vui lòng nhập lý do nghỉ việc.")

		days_val = cur_state.get("confirmed_workdays", 0)
		if confirmed_workdays is not None and str(confirmed_workdays).strip() != "":
			days_val = parse_int(confirmed_workdays, minimum=0, field="confirmed_workdays")
			max_days = (lv_d - start_d).days + 1
			if days_val > max_days:
				raise InvalidRequest(
					f"Số ngày đi làm thực tế khi nghỉ ({days_val} ngày) không thể lớn hơn số ngày từ lúc bắt đầu đến ngày nghỉ ({max_days} ngày)."
				)
			meta["confirmed_workdays"] = days_val
			meta["workday_check_date"] = lv_d.isoformat()
			wi_updates["workdays_completed"] = days_val
			wi_updates["last_workday_logged_on"] = lv_d

		recare_d = _parse_iso_date(recare_eligible_date, "Ngày đủ điều kiện chăm sóc lại")
		if recare_d:
			meta["recare_eligible_date"] = recare_d.isoformat()

		meta["leave_date"] = lv_d.isoformat()
		meta["leave_reason"] = lv_reason
		wi_updates["dropout_reason"] = lv_reason

		already_over_7 = bool(cur_state.get("over_7_days_achieved"))
		if already_over_7 or (
			days_val >= MIN_WORKDAYS_FOR_OVER_7_DAYS
			and (is_admin or is_leader_in_scope)
			and bool(evidence_note or meta.get("over_7d_evidence"))
		):
			# Preserve > 7 days achievement even when worker resigns later (NT15)!
			meta["over_7_days_achieved"] = True
			meta["over_7d_achieved_at"] = meta.get("over_7d_achieved_at") or str(now_dt)
			meta["working_status"] = "left_after_over_7d"
			meta["worker_stage"] = "completed_7_days"
			wi_updates["worker_stage"] = "completed_7_days"
			wi_updates["completed_7d_at"] = wi.get("completed_7d_at") or now_dt
		else:
			meta["over_7_days_achieved"] = False
			meta["working_status"] = "left_before_over_7d"
			meta["worker_stage"] = "dropped_early"
			wi_updates["worker_stage"] = "dropped_early"

		if parse_bool(close_cycle, default=False, field="close_cycle"):
			old_owner = wi.get("assigned_to") or actor
			wi_updates["status"] = "closed"
			wi_updates["owner_at_close"] = old_owner
			wi_updates["closed_by"] = actor
			wi_updates["closed_at"] = now_dt
			wi_updates["completion_reason"] = f"Nghỉ việc ngày {lv_d.isoformat()}: {lv_reason}"
			wi_updates["assigned_to"] = None
			if frappe.db.has_column("CSKH Work Item", "active_lead_lock"):
				wi_updates["active_lead_lock"] = None
			frappe.db.delete("CSKH Active Claim", {"work_item": wi.name})
			ownership._close_open_interval(wi.name, now_dt)

	elif act_key == "adjust_milestone":
		if not (is_admin or is_leader_in_scope):
			raise Forbidden("Chỉ Trưởng nhóm hoặc Quản trị viên mới được phép đính chính mốc Trên 7 ngày.")
		ms_act = (
			(parse_optional_str(milestone_action, "Hành động đính chính mốc không hợp lệ.") or "")
			.strip()
			.lower()
		)
		if ms_act not in ("void", "reinstate", "update_achieved_date"):
			raise InvalidRequest(
				"Tham số milestone_action chỉ chấp nhận: void, reinstate, update_achieved_date."
			)
		adj_reason = clean_note or sanitize_note_text(
			parse_optional_str(evidence_note or decrease_reason, "Lý do đính chính không hợp lệ."),
			max_length=1000,
		)
		if not adj_reason or len(adj_reason.strip()) < 3:
			raise InvalidRequest("Đính chính mốc Trên 7 ngày bắt buộc phải nhập lý do rõ ràng.")
		if _has_v6_marketing_tables():
			from crm_cskh.services import marketing_placement

			ms_id = parse_optional_str(milestone_event_id, "Mã sự kiện mốc không hợp lệ.") or cur_state.get(
				"milestone_event_id"
			)
			if not ms_id:
				raise InvalidRequest(
					"Không tìm thấy sự kiện mốc Trên 7 ngày để đính chính trên đợt chăm sóc này."
				)
			marketing_placement.adjust_milestone(
				milestone_event_id=str(ms_id),
				action=ms_act,
				reason=adj_reason,
				new_achieved_date=new_achieved_date,
				actor=actor,
			)
		if ms_act == "void":
			meta["over_7_days_achieved"] = False
			meta["milestone_voided"] = True
			meta["milestone_adjust_reason"] = adj_reason
			wi_updates["completed_7d_at"] = None
			if not str(cur_state.get("working_status") or "").startswith("left"):
				meta["worker_stage"] = "working_care"
				wi_updates["worker_stage"] = "working_care"
		elif ms_act == "reinstate":
			if cint(cur_state.get("confirmed_workdays") or 0) < MIN_WORKDAYS_FOR_OVER_7_DAYS:
				raise InvalidRequest(
					"Không thể khôi phục mốc Trên 7 ngày khi số ngày công xác nhận dưới 8 ngày."
				)
			meta["over_7_days_achieved"] = True
			meta["milestone_voided"] = False
			meta["milestone_adjust_reason"] = adj_reason
			meta["worker_stage"] = "completed_7_days"
			wi_updates["worker_stage"] = "completed_7_days"
		elif ms_act == "update_achieved_date":
			ach_d = _parse_iso_date(new_achieved_date, "Ngày thực tế đạt mốc")
			if not ach_d:
				raise InvalidRequest("Vui lòng chọn ngày thực tế đạt mốc (>= 8 ngày).")
			meta["over_7d_achieved_at"] = ach_d.isoformat()
			meta["milestone_adjust_reason"] = adj_reason

	elif act_key in ("reopen_new_cycle", "switch_factory_new_cycle"):
		default_reason = (
			"Đổi đơn vị tiếp nhận" if act_key == "switch_factory_new_cycle" else "Mở đợt chăm sóc lại"
		)
		reason_txt = clean_note or leave_reason or default_reason
		eff_cycle_src = clean_cycle_src_param or default_reason
		if _has_v6_marketing_tables():
			from crm_cskh.services import contact_attempt, marketing_placement

			dnc_flag = bool(
				frappe.db.has_column("CRM Lead", "cskh_do_not_contact")
				and cint(frappe.db.get_value("CRM Lead", wi.lead, "cskh_do_not_contact") or 0)
			)
			if dnc_flag:
				if not (is_admin or is_leader_in_scope) or not parse_bool(
					override_dnc, default=False, field="override_dnc"
				):
					raise DoNotContact(
						"Hồ sơ người lao động đang gắn cờ Không liên hệ lại (DNC). Chỉ Quản lý hoặc Quản trị viên mới được phép mở khóa kèm lý do."
					)
				marketing_placement.reopen_dnc_worker(
					lead=wi.lead,
					reason=reason_txt,
					new_basis=reason_txt,
					open_new_cycle=False,
					actor=actor,
				)

			if act_key == "switch_factory_new_cycle":
				rtype = "factory_transfer"
			else:
				open_wi = frappe.db.get_value(
					"CSKH Work Item",
					{"lead": wi.lead, "status": ["in", list(ACTIVE_WORK_ITEM_STATES)]},
					["name", "assigned_to", "status", "worker_stage"],
					as_dict=True,
				)
				if open_wi:
					open_plc_status = frappe.db.get_value(
						"CSKH Placement", {"work_item": open_wi["name"]}, "employment_status"
					)
					if open_plc_status == "working":
						rtype = "factory_transfer"
					else:
						prev_wi_id = str(open_wi["name"])
						prev_stage = str(open_wi.get("worker_stage") or "")
						marketing_placement._cancel_all_open_cycle_tasks_in_tx(
							prev_wi_id,
							actor=actor,
							reason=f"Đóng đợt cũ để mở đợt chăm sóc lại: {reason_txt}",
						)
						if open_wi.get("status") == "queued" or not open_wi.get("assigned_to"):
							close_vals: dict[str, object] = {
								"status": "closed",
								"closed_by": actor,
								"closed_at": now_dt,
								"completion_reason": f"Đóng đợt cũ để mở đợt chăm sóc lại: {reason_txt}",
								"assigned_to": None,
							}
							if frappe.db.has_column("CSKH Work Item", "active_lead_lock"):
								close_vals["active_lead_lock"] = None
							frappe.db.set_value(
								"CSKH Work Item", prev_wi_id, close_vals, update_modified=True
							)
							frappe.db.delete("CSKH Active Claim", {"work_item": prev_wi_id})
						else:
							prev_lc = getattr(frappe.flags, "cskh_allow_lifecycle_close", False)
							frappe.flags.cskh_allow_lifecycle_close = True
							try:
								contact_attempt.close_work_item(
									work_item=prev_wi_id,
									completion_reason=f"Đóng đợt cũ để mở đợt chăm sóc lại: {reason_txt}",
									close_category="normal",
									idempotency_key=f"recare-close:{prev_wi_id}",
									actor=actor,
								)
							finally:
								frappe.flags.cskh_allow_lifecycle_close = prev_lc
						if prev_stage not in ("completed_7_days", "dropped_early"):
							frappe.db.set_value(
								"CSKH Work Item",
								prev_wi_id,
								"worker_stage",
								"cycle_closed",
								update_modified=False,
							)
						rtype = "resigned_recare"
				else:
					rtype = "resigned_recare"

			v6_reopen = marketing_placement.open_new_care_cycle(
				lead=wi.lead,
				reason_type=rtype,
				reason=reason_txt,
				campaign=campaign,
				source_group=raw_cycle_grp or eff_cycle_src,
				source_detail=clean_cycle_src_param or eff_cycle_src,
				lead_source=lead_source,
				referrer=referrer,
				assigned_to=target_assignee or wi.get("assigned_to") or actor,
				target_factory=fac_val,
				target_industrial_zone=iz_val,
				actor=actor,
			)
			new_wi_name = str(v6_reopen["work_item"])
			new_wi_row = frappe.db.get_value("CSKH Work Item", new_wi_name, wi_cols, as_dict=True) or {
				"name": new_wi_name,
				"work_item": new_wi_name,
				"lead": wi.lead,
			}
			new_wi_row["work_item"] = new_wi_name
			return {
				"status": "reopened_new_cycle",
				"action_type": act_key,
				"reason_type": rtype,
				"worker_code": v6_reopen.get("worker_code"),
				"previous_work_item": v6_reopen.get("previous_work_item") or wi.name,
				"work_item": new_wi_name,
				"lead": wi.lead,
				"campaign": v6_reopen.get("campaign"),
				"cycle_number": cint(v6_reopen.get("cycle_number") or 2),
				"cycle_source": v6_reopen.get("cycle_source") or eff_cycle_src,
				"cycle_source_detail": v6_reopen.get("cycle_source_detail") or eff_cycle_src,
				"cycle_source_group": v6_reopen.get("cycle_source_group") or "",
				"confirmed_workdays": 0,
				"over_7_days_achieved": False,
				"cycle": enrich_work_item_dict(new_wi_row, today=today),
			}
		return _open_new_care_cycle_from_existing(
			source_wi=wi,
			act_key=act_key,
			actor=actor,
			is_admin=is_admin,
			is_leader_in_scope=is_leader_in_scope,
			cycle_source=eff_cycle_src,
			source_group=raw_cycle_grp,
			campaign=campaign,
			referrer=referrer,
			target_factory=fac_val,
			target_industrial_zone=iz_val,
			target_position=pos_val,
			target_assignee=target_assignee,
			override_dnc=parse_bool(override_dnc, default=False, field="override_dnc"),
			reason=reason_txt,
			now_dt=now_dt,
		)

	if _has_v6_marketing_tables():
		_sync_v6_canonical_lifecycle(
			wi=wi,
			act_key=act_key,
			cur_state=cur_state,
			meta=meta,
			fac_val=fac_val,
			iz_val=iz_val,
			pos_val=pos_val,
			interview_date=interview_date,
			interview_time=interview_time,
			interview_location=interview_location,
			interview_status=interview_status,
			actual_interview_date=actual_interview_date,
			skip_interview_reason=skip_interview_reason,
			reschedule_reason=reschedule_reason,
			expected_join_date=expected_join_date,
			joining_status=joining_status,
			actual_start_date=actual_start_date,
			check_date=check_date,
			confirmed_workdays=confirmed_workdays,
			confirmation_source=confirmation_source,
			evidence_note=evidence_note,
			decrease_reason=decrease_reason,
			working_status=working_status,
			leave_date=leave_date,
			leave_reason=leave_reason,
			recare_eligible_date=recare_eligible_date,
			close_cycle=close_cycle,
			clean_note=clean_note,
			idempotency_key=idempotency_key,
			actor=actor,
			today=today,
		)

	_save_raw_meta(wi.name, wi.lead, meta)

	valid_wi_updates = {
		col: val
		for col, val in wi_updates.items()
		if frappe.db.has_column("CSKH Work Item", col)
		or col in ("status", "assigned_to", "closed_at", "closed_by", "owner_at_close", "completion_reason")
	}
	if valid_wi_updates:
		valid_wi_updates["last_activity_by"] = actor
		frappe.db.set_value("CSKH Work Item", wi.name, valid_wi_updates, update_modified=True)
		runtime_cache.bump_cache_domain(runtime_cache.DOMAIN_WORK_ITEM)

	refreshed_wi = frappe.db.get_value("CSKH Work Item", wi.name, wi_cols, as_dict=True) or wi
	refreshed_wi["work_item"] = wi.name
	enriched = enrich_work_item_dict(refreshed_wi, today=today)
	return {
		"status": "updated",
		"action_type": act_key,
		"work_item": wi.name,
		"lead": wi.lead,
		"work_item_status": refreshed_wi.get("status"),
		"attempt_count": cint(refreshed_wi.get("attempt_count") or 0),
		"connected_attempt_count": cint(refreshed_wi.get("connected_attempt_count") or 0),
		"cycle": enriched,
		"over_7_days_achieved": enriched["over_7_days_achieved"],
		"confirmed_workdays": enriched["confirmed_workdays"],
		"required_over_7_workdays": MIN_WORKDAYS_FOR_OVER_7_DAYS,
		"milestone_hint": enriched["milestone_hint"],
	}


def _sync_v6_canonical_lifecycle(
	*,
	wi: dict,
	act_key: str,
	cur_state: dict,
	meta: dict,
	fac_val: str,
	iz_val: str,
	pos_val: str,
	interview_date: str | None,
	interview_time: str | None,
	interview_location: str | None,
	interview_status: str | None,
	actual_interview_date: str | None,
	skip_interview_reason: str | None,
	reschedule_reason: str | None,
	expected_join_date: str | None,
	joining_status: str | None,
	actual_start_date: str | None,
	check_date: str | None,
	confirmed_workdays,
	confirmation_source: str | None,
	evidence_note: str | None,
	decrease_reason: str | None,
	working_status: str | None,
	leave_date: str | None,
	leave_reason: str | None,
	recare_eligible_date: str | None,
	close_cycle,
	clean_note: str,
	idempotency_key: str | None,
	actor: str,
	today: date,
) -> None:
	"""Synchronize lifecycle actions into the canonical `marketing_crm` DocTypes (`CSKH Interview Appointment`, `CSKH Joining Appointment`, `CSKH Placement`, `CSKH Workday Confirmation`, `CSKH Milestone Event`)."""
	from crm_cskh.services import marketing_placement

	eff_company = (
		fac_val
		or cur_state.get("target_factory")
		or wi.get("target_factory")
		or (frappe.db.get_value("CSKH Campaign", wi.get("campaign"), "title") if wi.get("campaign") else "")
		or "Nhà máy KCN"
	)
	eff_iz = iz_val or cur_state.get("target_industrial_zone") or wi.get("target_industrial_zone") or ""

	if act_key == "schedule_interview":
		iv_d = _parse_iso_date(interview_date, "Ngày phỏng vấn dự kiến")
		if not iv_d:
			return
		t_part = (interview_time or meta.get("interview_time") or "08:30").strip()[:5]
		if len(t_part) != 5 or ":" not in t_part:
			t_part = "08:30"
		sched_dt_str = f"{iv_d.isoformat()} {t_part}:00"
		existing_iv = frappe.db.get_all(
			"CSKH Interview Appointment",
			filters={"work_item": wi["name"], "status": "pending"},
			fields=["name", "scheduled_at"],
			order_by="scheduled_at desc, creation desc",
			limit_page_length=1,
		)
		if existing_iv and str(existing_iv[0].get("scheduled_at") or "")[:10] != iv_d.isoformat():
			marketing_placement.reschedule_interview(
				appointment_id=str(existing_iv[0]["name"]),
				new_scheduled_at=sched_dt_str,
				reason=reschedule_reason or clean_note or "Dời lịch phỏng vấn",
				actor=actor,
			)
		elif not existing_iv:
			res_iv = marketing_placement.schedule_interview(
				work_item=wi["name"],
				scheduled_at=sched_dt_str,
				receiving_company=eff_company,
				industrial_zone=eff_iz,
				location=interview_location or meta.get("interview_location") or "",
				idempotency_key=idempotency_key,
				actor=actor,
			)
			meta["interview_appointment_id"] = res_iv.get("appointment_id")

	elif act_key == "record_interview_result":
		st_val = (interview_status or "").strip().lower()
		if st_val == "skipped":
			return
		v6_st = "canceled" if st_val == "cancelled" else st_val
		if v6_st not in ("passed", "failed", "no_show", "canceled"):
			return
		ivs = frappe.db.get_all(
			"CSKH Interview Appointment",
			filters={"work_item": wi["name"]},
			fields=["name", "status", "scheduled_at"],
			order_by="scheduled_at desc, creation desc",
			limit_page_length=1,
		)
		act_iv_d = _parse_iso_date(actual_interview_date or interview_date, "Ngày phỏng vấn thực tế") or today
		if not ivs:
			created_iv = marketing_placement.schedule_interview(
				work_item=wi["name"],
				scheduled_at=f"{act_iv_d.isoformat()} 08:30:00",
				receiving_company=eff_company,
				industrial_zone=eff_iz,
				actor=actor,
			)
			iv_id = str(created_iv["appointment_id"])
		else:
			iv_id = str(ivs[0]["name"])
		if not ivs or ivs[0].get("status") == "pending":
			marketing_placement.record_interview_outcome(
				appointment_id=iv_id,
				status=v6_st,
				attended_at=f"{act_iv_d.isoformat()} 10:00:00" if v6_st in ("passed", "failed") else None,
				reason=clean_note or "Ghi nhận kết quả phỏng vấn",
				actor=actor,
			)

	elif act_key == "schedule_joining":
		join_d = _parse_iso_date(expected_join_date, "Ngày hẹn nhận việc dự kiến")
		j_status = (joining_status or "pending").strip().lower()
		jas = frappe.db.get_all(
			"CSKH Joining Appointment",
			filters={"work_item": wi["name"], "status": "pending"},
			fields=["name", "expected_start_date"],
			order_by="expected_start_date desc, creation desc",
			limit_page_length=1,
		)
		if jas and j_status in ("no_show", "cancelled", "canceled", "rescheduled"):
			act_ja = (
				"cancel"
				if j_status in ("cancelled", "canceled")
				else ("no_show" if j_status == "no_show" else "reschedule")
			)
			marketing_placement.update_joining_appointment(
				joining_appointment_id=str(jas[0]["name"]),
				action=act_ja,
				new_expected_start_date=join_d.isoformat() if join_d else None,
				reason=clean_note or "Cập nhật lịch hẹn nhận việc",
				actor=actor,
			)
		elif join_d and not jas and j_status in ("pending", "rescheduled"):
			passed_ivs = frappe.db.get_all(
				"CSKH Interview Appointment",
				filters={"work_item": wi["name"], "status": "passed"},
				fields=["name"],
				order_by="scheduled_at desc, creation desc",
				limit_page_length=1,
			)
			passed_iv_id = str(passed_ivs[0]["name"]) if passed_ivs else None
			skip_reason = (
				None
				if passed_iv_id
				else (
					skip_interview_reason
					or meta.get("skip_interview_reason")
					or clean_note
					or "Đơn vị tiếp nhận hẹn nhận việc trực tiếp"
				)
			)
			res_ja = marketing_placement.schedule_joining_appointment(
				work_item=wi["name"],
				expected_start_date=join_d.isoformat(),
				receiving_company=eff_company,
				industrial_zone=eff_iz,
				position_shift=pos_val or meta.get("target_position") or "",
				interview_appointment=passed_iv_id,
				skip_interview_reason=skip_reason,
				idempotency_key=idempotency_key,
				actor=actor,
			)
			meta["joining_appointment_id"] = res_ja.get("joining_appointment_id")

	elif act_key == "record_actual_start":
		start_d = _parse_iso_date(actual_start_date, "Ngày bắt đầu đi làm thực tế")
		if not start_d:
			return
		existing_plc = frappe.db.get_value("CSKH Placement", {"work_item": wi["name"]}, "name")
		if not existing_plc:
			jas = frappe.db.get_all(
				"CSKH Joining Appointment",
				filters={"work_item": wi["name"], "status": "pending"},
				fields=["name"],
				order_by="expected_start_date desc, creation desc",
				limit_page_length=1,
			)
			ja_id = str(jas[0]["name"]) if jas else None
			init_days = cint(meta.get("confirmed_workdays") or 0)
			res_plc = marketing_placement.confirm_actual_placement(
				work_item=wi["name"],
				actual_start_date=start_d.isoformat(),
				joining_appointment=ja_id,
				receiving_company=eff_company,
				industrial_zone=eff_iz,
				position_shift=pos_val or meta.get("actual_position") or "",
				worked_day_one=(init_days == 1),
				day_one_source_type="worker_self_report",
				day_one_basis_note="Đi làm ngày đầu tiên" if init_days == 1 else None,
				idempotency_key=idempotency_key,
				actor=actor,
			)
			meta["placement_id"] = res_plc.get("placement_id")

	elif act_key == "confirm_workdays":
		plc_id = frappe.db.get_value("CSKH Placement", {"work_item": wi["name"]}, "name")
		if not plc_id and cur_state.get("actual_start_date"):
			created_plc = marketing_placement.confirm_actual_placement(
				work_item=wi["name"],
				actual_start_date=str(cur_state["actual_start_date"]),
				receiving_company=eff_company,
				industrial_zone=eff_iz,
				position_shift=pos_val or meta.get("actual_position") or "",
				worked_day_one=False,
				actor=actor,
			)
			plc_id = created_plc.get("placement_id")
		if plc_id:
			chk_d = _parse_iso_date(check_date, "Ngày kiểm tra số ngày làm") or today
			days_val = parse_int(confirmed_workdays, minimum=0, field="confirmed_workdays")
			src_raw = (confirmation_source or "worker_self_report").strip().lower()
			src_map = {
				"worker": "worker_self_report",
				"coordinator": "coordinator_confirm",
				"factory_hr": "factory_attendance_list",
				"attendance_sheet": "factory_attendance_list",
				"other": "worker_self_report",
			}
			v6_src = src_map.get(src_raw, src_raw)
			ev_txt = (
				sanitize_note_text(evidence_note or clean_note, max_length=1000)
				or f"Xác nhận {days_val} ngày đi làm thực tế"
			)
			plc_emp_st = frappe.db.get_value("CSKH Placement", plc_id, "employment_status") or "working"
			wk_raw = (working_status or "").strip().lower()
			emp_st = "resigned" if (plc_emp_st == "resigned" or wk_raw.startswith("left")) else "working"
			res_cf = marketing_placement.record_workday_confirmation(
				placement=str(plc_id),
				check_date=chk_d.isoformat(),
				confirmed_days=days_val,
				employment_status=emp_st,
				source_type=v6_src,
				basis_note=ev_txt,
				correction_reason=decrease_reason or ev_txt,
				resigned_date=cur_state.get("leave_date") if emp_st == "resigned" else None,
				resignation_reason=cur_state.get("leave_reason") if emp_st == "resigned" else None,
				achieved_before_resignation_basis=ev_txt
				if (emp_st == "resigned" and days_val >= MIN_WORKDAYS_FOR_OVER_7_DAYS)
				else None,
				idempotency_key=idempotency_key,
				actor=actor,
			)
			if res_cf.get("milestone_event"):
				meta["milestone_event_id"] = res_cf.get("milestone_event")

	elif act_key == "record_resignation":
		plc_id = frappe.db.get_value("CSKH Placement", {"work_item": wi["name"]}, "name")
		if not plc_id and cur_state.get("actual_start_date"):
			created_plc = marketing_placement.confirm_actual_placement(
				work_item=wi["name"],
				actual_start_date=str(cur_state["actual_start_date"]),
				receiving_company=eff_company,
				industrial_zone=eff_iz,
				worked_day_one=False,
				actor=actor,
			)
			plc_id = created_plc.get("placement_id")
		if plc_id:
			lv_d = _parse_iso_date(leave_date, "Ngày nghỉ việc thực tế")
			recare_d = _parse_iso_date(recare_eligible_date, "Ngày đủ điều kiện chăm sóc lại")
			if lv_d:
				marketing_placement.record_resignation(
					placement=str(plc_id),
					resigned_date=lv_d.isoformat(),
					reason=leave_reason or clean_note or "Nghỉ việc",
					conclusive_early_resignation=True,
					recare_eligible_from=recare_d.isoformat() if recare_d else None,
					close_cycle=parse_bool(close_cycle, default=False, field="close_cycle"),
					actor=actor,
				)


def _open_new_care_cycle_from_existing(
	*,
	source_wi: dict,
	act_key: str = "reopen_new_cycle",
	actor: str,
	is_admin: bool,
	is_leader_in_scope: bool,
	cycle_source: str | None,
	source_group: str | None = None,
	campaign: str | None,
	referrer: str | None,
	target_factory: str,
	target_industrial_zone: str,
	target_position: str,
	target_assignee: str | None,
	override_dnc: bool,
	reason: str,
	now_dt: datetime,
) -> dict:
	"""Close any active cycle on the lead and open a linked new care cycle with 0 carried-over workdays (NT16, NT17)."""
	lead_id = source_wi["lead"]
	dnc_flag = bool(
		frappe.db.has_column("CRM Lead", "cskh_do_not_contact")
		and cint(frappe.db.get_value("CRM Lead", lead_id, "cskh_do_not_contact") or 0)
	)
	if dnc_flag:
		if not is_admin or not override_dnc:
			raise DoNotContact(
				"Hồ sơ người lao động đang gắn cờ Không liên hệ lại (DNC). Chỉ Quản trị viên mới được phép mở khóa kèm lý do."
			)
		if not reason or len(reason.strip()) < 3:
			raise InvalidRequest("Quản trị viên mở khóa DNC bắt buộc phải nhập lý do rõ ràng.")
		frappe.db.set_value(
			"CRM Lead",
			lead_id,
			{"cskh_do_not_contact": 0, "cskh_dnc_reason": f"Admin mở khóa DNC: {reason}"},
			update_modified=True,
		)

	all_cycles = _fetch_lead_work_items(lead_id)
	prev_count = len(all_cycles)
	new_assignee = parse_optional_str(target_assignee, "Người phụ trách mới không hợp lệ.") or (
		source_wi.get("assigned_to") or actor
	)
	if new_assignee != actor and not (is_admin or is_leader_in_scope):
		raise Forbidden("Nhân viên chỉ được mở đợt chăm sóc lại cho chính mình phụ trách.")

	# Close any currently active cycle on this lead first
	for active_c in [w for w in all_cycles if w.get("status") in ACTIVE_WORK_ITEM_STATES]:
		old_owner = active_c.get("assigned_to") or actor
		close_updates: dict[str, object] = {
			"status": "closed",
			"owner_at_close": old_owner,
			"closed_by": actor,
			"closed_at": now_dt,
			"completion_reason": f"Kết thúc để mở đợt chăm sóc mới #{prev_count + 1}: {reason}",
			"assigned_to": None,
		}
		if frappe.db.has_column("CSKH Work Item", "active_lead_lock"):
			close_updates["active_lead_lock"] = None
		frappe.db.set_value(
			"CSKH Work Item",
			active_c["name"],
			close_updates,
			update_modified=True,
		)
		old_meta = _load_raw_meta(active_c["name"])
		if not old_meta.get("over_7_days_achieved") and old_meta.get("worker_stage") != "dropped_early":
			old_meta["worker_stage"] = "stopped"
		old_meta["closure_note"] = reason
		_save_raw_meta(active_c["name"], lead_id, old_meta)
		frappe.db.delete("CSKH Active Claim", {"work_item": active_c["name"]})
		ownership._close_open_interval(active_c["name"], now_dt)

	# Determine optional target campaign for the new cycle (campaign-free supported cleanly!)
	from crm_cskh.p1_models import assert_campaign_allows_new_cycle

	target_camp = parse_optional_str(campaign, "Mã chiến dịch không hợp lệ.")
	eff_camp_tw = assert_campaign_allows_new_cycle(target_camp, allow_empty=True)

	cycle_binding = lead_sources.resolve_source_binding(
		raw_source_group=source_group,
		raw_source_detail=cycle_source,
		default_group="resigned_recare",
		fallback_detail_if_empty="Chăm sóc lại",
		strict_group=False,
	)
	clean_src = str(cycle_binding["source_detail"])[:140]
	clean_src_grp = str(cycle_binding["source_group"])
	clean_ref = sanitize_cell(parse_optional_str(referrer, "CTV không hợp lệ.") or "")[:100]

	new_wi_payload = {
		"doctype": "CSKH Work Item",
		"campaign": target_camp,
		"lead": lead_id,
		"status": "assigned",
		"revision": 1,
		"assigned_to": new_assignee,
		"assigned_at": now_dt,
		"attempt_count": 0,
		"connected_attempt_count": 0,
		"last_activity_by": actor,
		"policy_version": 1,
	}
	for col, val in (
		("source_type", "self_sourced" if clean_src else "company_assigned"),
		("acquisition_channel", clean_src),
		("cycle_source_group", clean_src_grp),
		("cycle_number", prev_count + 1),
		("active_lead_lock", lead_id),
		("previous_work_item", source_wi["name"]),
		("target_factory", target_factory or None),
		("target_industrial_zone", target_industrial_zone or None),
		("worker_stage", "new_contact"),
		("interview_date", None),
		("onboard_date", None),
		("workdays_completed", 0),
		("target_workdays", eff_camp_tw),
		("last_workday_logged_on", None),
		("completed_7d_at", None),
		("dropout_reason", None),
	):
		if frappe.db.has_column("CSKH Work Item", col):
			new_wi_payload[col] = val

	new_wi_doc = frappe.get_doc(new_wi_payload).insert(ignore_permissions=True)
	new_wi_name = str(new_wi_doc.name)
	if frappe.db.has_column("CSKH Work Item", "owner"):
		frappe.db.set_value("CSKH Work Item", new_wi_name, "owner", actor, update_modified=False)

	frappe.db.delete("CSKH Active Claim", {"lead": lead_id})
	frappe.get_doc(
		{
			"doctype": "CSKH Active Claim",
			"lead": lead_id,
			"campaign": target_camp,
			"work_item": new_wi_name,
		}
	).insert(ignore_permissions=True)

	ev_id = f"recare:{new_wi_name}:{new_assignee}:{frappe.generate_hash(length=8)}"
	ownership._insert_history(
		{
			"doctype": "CSKH Assignment History",
			"work_item": new_wi_name,
			"action": "assign",
			"from_user": source_wi.get("assigned_to"),
			"to_user": new_assignee,
			"actor": actor,
			"event_at": now_dt,
			"reason": f"Mở đợt chăm sóc mới #{prev_count + 1}: {reason}",
			"ownership_start": now_dt,
			"ownership_end": None,
			"event_id": ev_id,
		}
	)
	ownership._sync_lead_owner(lead_id, new_assignee)
	ownership._cancel_stale_lead_todos(lead_id, keep_user=new_assignee)
	if not ownership._todo_for(lead_id, new_assignee):
		ownership._create_todo(lead_id, new_assignee, f"CSKH assignment ({new_wi_name})")
	ownership._sync_docshares(lead_id, [new_assignee])

	new_meta = {
		"cycle_number": prev_count + 1,
		"previous_cycle": source_wi["name"],
		"cycle_source": clean_src,
		"referrer": clean_ref,
		"target_factory": target_factory,
		"target_industrial_zone": target_industrial_zone,
		"target_position": target_position,
		"worker_stage": "new_contact",
		"confirmed_workdays": 0,
		"over_7_days_achieved": False,
		"workday_confirmations": [],
		"reopen_reason": reason,
	}
	_save_raw_meta(new_wi_name, lead_id, new_meta)
	runtime_cache.bump_cache_domain(runtime_cache.DOMAIN_WORK_ITEM)

	enriched_new = enrich_work_item_dict(
		{
			**new_wi_payload,
			"name": new_wi_name,
			"work_item": new_wi_name,
		},
		today=_today_in_site_tz(),
	)
	return {
		"status": "reopened_new_cycle",
		"action_type": act_key,
		"reason_type": "factory_transfer" if act_key == "switch_factory_new_cycle" else "resigned_recare",
		"previous_work_item": source_wi["name"],
		"work_item": new_wi_name,
		"lead": lead_id,
		"cycle_number": prev_count + 1,
		"cycle_source": clean_src,
		"confirmed_workdays": 0,
		"over_7_days_achieved": False,
		"cycle": enriched_new,
	}


# ---------------------------------------------------------------------------
# Detailed Per-CSKH Staff Overview, 7 Filters & Constituent Record Drill-down
# ---------------------------------------------------------------------------


def _resolve_team_map() -> tuple[dict[str, str], list[dict]]:
	"""Return `(user_to_team_map, teams_list)` using `CRM Sales Hierarchy` if present."""
	user_team: dict[str, str] = {}
	teams: list[dict] = []
	try:
		if frappe.db.table_exists("CRM Sales Hierarchy"):
			rows = frappe.db.get_all(
				"CRM Sales Hierarchy",
				fields=["name", "user", "parent_crm_sales_hierarchy", "is_group"],
			)
			for r in rows:
				u = r.get("user")
				grp = r.get("parent_crm_sales_hierarchy") or (
					r.get("name") if cint(r.get("is_group")) else ""
				)
				if cint(r.get("is_group")):
					teams.append({"team": r.get("name"), "label": r.get("name")})
				if u and grp:
					user_team[u] = grp
	except Exception:
		pass
	return user_team, teams


def _in_date_range(val: str | date | datetime | None, d_from: date, d_to: date) -> bool:
	if not val:
		return False
	try:
		if isinstance(val, datetime):
			d = val.date()
		elif isinstance(val, date):
			d = val
		else:
			d = date.fromisoformat(str(val)[:10])
		return d_from <= d <= d_to
	except ValueError:
		return False


def _matches_7_filters(
	cyc: dict,
	*,
	team_filter: str,
	staff_filter: str,
	source_filter: str,
	source_mode: str,
	campaign_filter: str,
	referrer_filter: str,
	company_filter: str,
	user_team_map: dict[str, str],
	staff_field: str = "effective_owner",
) -> bool:
	owner_val = str(cyc.get(staff_field) or cyc.get("effective_owner") or "")
	if staff_filter and owner_val != staff_filter:
		return False
	if team_filter:
		u_team = user_team_map.get(owner_val, "")
		if u_team != team_filter:
			return False
	if campaign_filter and str(cyc.get("campaign") or "") != campaign_filter:
		return False
	if source_filter:
		kind, norm_val = lead_sources.classify_source_filter_value(source_filter)
		src_target = (
			str(cyc.get("original_source") or "")
			if source_mode == "original"
			else str(
				cyc.get("cycle_source") or cyc.get("acquisition_channel") or cyc.get("source_type") or ""
			)
		)
		grp_target = (
			str(cyc.get("initial_source_group") or "")
			if source_mode == "original"
			else str(cyc.get("cycle_source_group") or "")
		)
		if not grp_target and src_target:
			grp_target = str(
				lead_sources.resolve_source_binding(raw_source_detail=src_target)["source_group"]
			)
		if kind == "group" and norm_val:
			if grp_target != norm_val and source_filter.lower() not in src_target.lower():
				return False
		else:
			if source_filter.lower() not in src_target.lower() and (
				not norm_val or norm_val.casefold() != src_target.strip().casefold()
			):
				return False
	if referrer_filter:
		ref_target = (
			str(cyc.get("original_referrer") or "")
			if source_mode == "original"
			else str(cyc.get("referrer") or cyc.get("original_referrer") or "")
		)
		if referrer_filter.lower() not in ref_target.lower():
			return False
	if company_filter:
		comp_target = " ".join(
			filter(
				None,
				[
					str(cyc.get("target_factory") or ""),
					str(cyc.get("target_industrial_zone") or ""),
					str(cyc.get("campaign_title") or ""),
				],
			)
		)
		if company_filter.lower() not in comp_target.lower():
			return False
	return True


def _collect_scoped_enriched_dataset(
	*,
	actor: str,
	scope: dict,
	d_from: date,
	d_to: date,
) -> tuple[list[dict], list[dict], dict[str, str], list[dict]]:
	"""Load and enrich all scoped Work Items and Contact Attempts for overview & drill-down parity."""
	today = _today_in_site_tz()
	user_team_map, teams_list = _resolve_team_map()

	wi_cols = [
		"name",
		"lead",
		"campaign",
		"status",
		"revision",
		"assigned_to",
		"assigned_at",
		"attempt_count",
		"connected_attempt_count",
		"first_attempt_at",
		"last_attempt_at",
		"last_outcome_code",
		"last_outcome_label",
		"open_callback_task",
		"next_action_due",
		"owner_at_close",
		"closed_at",
		"closed_by",
		"completion_reason",
		"creation",
		"modified",
	]
	for opt in (
		"source_type",
		"acquisition_channel",
		"target_factory",
		"target_industrial_zone",
		"worker_stage",
		"interview_date",
		"onboard_date",
		"workdays_completed",
		"target_workdays",
		"last_workday_logged_on",
		"completed_7d_at",
		"dropout_reason",
		"cycle_number",
		"previous_work_item",
		"cycle_source_group",
		"referrer",
		"has_gt7d_milestone",
		"legacy_7d_rule",
	):
		if frappe.db.has_column("CSKH Work Item", opt):
			wi_cols.append(opt)

	all_wis = frappe.db.get_all("CSKH Work Item", fields=wi_cols)
	lead_cols = ["name", "lead_name", "first_name", "mobile_no", "source"]
	for opt_l in (
		"cskh_do_not_contact",
		"cskh_birth_year",
		"cskh_gender",
		"cskh_current_area",
		"cskh_id_card_status",
		"cskh_worker_tags",
	):
		if frappe.db.has_column("CRM Lead", opt_l):
			lead_cols.append(opt_l)
	all_leads = {r["name"]: r for r in frappe.db.get_all("CRM Lead", fields=lead_cols)}
	camp_cols = ["name", "code", "title"]
	for opt_c in ("factory_name", "industrial_zone"):
		if frappe.db.has_column("CSKH Campaign", opt_c):
			camp_cols.append(opt_c)
	all_camps = {r["name"]: r for r in frappe.db.get_all("CSKH Campaign", fields=camp_cols)}

	scoped_cycles: list[dict] = []
	scoped_wi_by_name: dict[str, dict] = {}
	for w in all_wis:
		if not _can_access_work_item_row(w, actor, scope):
			continue
		lead_row = all_leads.get(w.get("lead")) or {}
		camp_row = all_camps.get(w.get("campaign")) or {}
		w_copy = dict(w)
		w_copy["work_item"] = w["name"]
		w_copy["display_name"] = (
			lead_row.get("lead_name") or lead_row.get("first_name") or w.get("lead") or ""
		)
		w_copy["phone"] = lead_row.get("mobile_no") or ""
		w_copy["national_phone"] = intake_svc.to_national_phone(lead_row.get("mobile_no"))
		w_copy["source"] = lead_row.get("source") or ""
		w_copy["do_not_contact"] = bool(cint(lead_row.get("cskh_do_not_contact") or 0))
		w_copy["campaign_title"] = camp_row.get("title") or camp_row.get("code") or w.get("campaign") or ""
		w_copy["target_factory"] = w.get("target_factory") or camp_row.get("factory_name") or ""
		w_copy["target_industrial_zone"] = (
			w.get("target_industrial_zone") or camp_row.get("industrial_zone") or ""
		)

		enriched = enrich_work_item_dict(w_copy, lead_row=lead_row, today=today)
		eff_owner = (
			enriched.get("assigned_to") or enriched.get("owner_at_close") or enriched.get("closed_by") or ""
		)
		enriched["effective_owner"] = eff_owner
		enriched["placement_owner"] = enriched.get("owner_at_placement") or eff_owner
		enriched["team"] = user_team_map.get(eff_owner, "")

		# Classify due / overdue task state
		next_due = enriched.get("next_action_due")
		due_state = ""
		if enriched.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES and next_due:
			try:
				due_dt = get_datetime(next_due)
				now_dt = now_datetime()
				if due_dt < now_dt:
					due_state = "overdue"
				elif due_dt.date() <= today:
					due_state = "due_today"
				else:
					due_state = "upcoming"
			except Exception:
				due_state = ""
		elif enriched.get("over_7_days_status") == "due_unverified":
			due_state = "overdue"
		enriched["due_state"] = due_state

		scoped_cycles.append(enriched)
		scoped_wi_by_name[enriched["work_item"]] = enriched

	# Load contact attempts in period
	att_cols = ["name", "work_item", "lead", "campaign", "performed_by", "creation"]
	for opt_a in (
		"owner_at_attempt",
		"occurred_at",
		"channel",
		"outcome_code",
		"outcome_label_snapshot",
		"connected_snapshot",
		"contact_attempt_snapshot",
		"verification_status",
		"note",
	):
		if frappe.db.has_column("CSKH Contact Attempt", opt_a):
			att_cols.append(opt_a)
	raw_attempts = frappe.db.get_all("CSKH Contact Attempt", fields=att_cols)
	voided_attempt_ids: set[str] = set()
	if frappe.db.table_exists("CSKH Attempt Correction"):
		for corr in frappe.db.get_all(
			"CSKH Attempt Correction",
			filters={"status": "approved"},
			fields=["attempt", "action"],
		):
			if corr.get("action") == "void":
				voided_attempt_ids.add(str(corr.get("attempt")))
			elif corr.get("action") == "restore":
				voided_attempt_ids.discard(str(corr.get("attempt")))

	scoped_attempts: list[dict] = []
	for att in raw_attempts:
		if str(att.get("name")) in voided_attempt_ids:
			continue
		if att.get("contact_attempt_snapshot") is not None and not cint(att.get("contact_attempt_snapshot")):
			continue
		wi_ref = scoped_wi_by_name.get(str(att.get("work_item") or ""))
		if not wi_ref:
			continue
		occ = att.get("occurred_at") or att.get("creation")
		if not _in_date_range(occ, d_from, d_to):
			continue
		actor_user = (
			att.get("performed_by") or att.get("owner_at_attempt") or wi_ref.get("effective_owner") or ""
		)
		is_conn = bool(
			cint(att.get("connected_snapshot") or 0)
			if att.get("connected_snapshot") is not None
			else str(att.get("outcome_code") or "")
			not in ("no_answer", "busy", "unreachable", "message_sent_no_reply", "wrong_number")
		)
		scoped_attempts.append(
			{
				"attempt_id": att.get("name"),
				"work_item": wi_ref["work_item"],
				"lead": wi_ref.get("lead"),
				"staff_user": actor_user,
				"occurred_at": occ,
				"channel": att.get("channel") or "phone_call",
				"outcome_code": att.get("outcome_code") or "",
				"is_connected": is_conn,
				"cycle_ref": wi_ref,
			}
		)

	return scoped_cycles, scoped_attempts, user_team_map, teams_list


def _check_cycle_matches_metric(
	cyc: dict,
	metric_key: str,
	*,
	d_from: date,
	d_to: date,
	contacted_leads_by_staff: dict[str, set[str]],
	attempts_by_wi: dict[str, list[dict]],
	connected_attempts_by_wi: dict[str, list[dict]],
	staff_context: str = "",
) -> bool:
	is_active = cyc.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES
	eff_owner = cyc.get("effective_owner") or ""
	place_owner = cyc.get("placement_owner") or eff_owner

	if metric_key == "active_cycles":
		return bool(is_active and (not staff_context or eff_owner == staff_context))
	if metric_key == "uncontacted_cycles":
		return bool(
			is_active
			and cint(cyc.get("attempt_count") or 0) == 0
			and not cyc.get("do_not_contact")
			and (not staff_context or eff_owner == staff_context)
		)
	if metric_key == "distinct_workers_contacted":
		if staff_context:
			return str(cyc.get("lead") or "") in contacted_leads_by_staff.get(staff_context, set())
		all_contacted = set().union(*contacted_leads_by_staff.values()) if contacted_leads_by_staff else set()
		return str(cyc.get("lead") or "") in all_contacted
	if metric_key == "recorded_attempts":
		atts = attempts_by_wi.get(cyc["work_item"], [])
		if staff_context:
			atts = [a for a in atts if a["staff_user"] == staff_context]
		return len(atts) > 0
	if metric_key == "connected_attempts":
		atts = connected_attempts_by_wi.get(cyc["work_item"], [])
		if staff_context:
			atts = [a for a in atts if a["staff_user"] == staff_context]
		return len(atts) > 0
	if metric_key == "due_overdue_tasks":
		return bool(
			is_active
			and cyc.get("due_state") in ("due_today", "overdue")
			and (not staff_context or eff_owner == staff_context)
		)
	if metric_key == "interviews_scheduled":
		return bool(
			cyc.get("interview_date")
			and _in_date_range(cyc.get("interview_date"), d_from, d_to)
			and (not staff_context or eff_owner == staff_context)
		)
	if metric_key == "interviews_actual":
		iv_d = cyc.get("actual_interview_date") or cyc.get("interview_date")
		return bool(
			cyc.get("interview_status") in ("passed", "failed")
			and _in_date_range(iv_d, d_from, d_to)
			and (not staff_context or eff_owner == staff_context)
		)
	if metric_key == "joining_scheduled":
		# Expected joining appointment in period (or currently pending joining appointment)
		has_join_sched = bool(
			(cyc.get("expected_join_date") and _in_date_range(cyc.get("expected_join_date"), d_from, d_to))
			or (is_active and cyc.get("worker_stage") == "joining_scheduled")
		)
		return bool(has_join_sched and (not staff_context or eff_owner == staff_context))
	if metric_key == "placements_actual":
		return bool(
			cyc.get("actual_start_date")
			and _in_date_range(cyc.get("actual_start_date"), d_from, d_to)
			and (not staff_context or place_owner == staff_context)
		)
	if metric_key in ("tracking_active", "cohort_c"):
		return bool(
			cyc.get("actual_start_date")
			and cyc.get("tracking_group") == "C"
			and (not staff_context or place_owner == staff_context)
		)
	if metric_key in ("due_unverified", "cohort_d"):
		return bool(
			cyc.get("actual_start_date")
			and cyc.get("tracking_group") == "D"
			and (not staff_context or place_owner == staff_context)
		)
	if metric_key in ("achieved_over_7_days", "cohort_a"):
		# Strictly >= 8 confirmed actual workdays with evidence!
		if (
			not cyc.get("over_7_days_achieved")
			or cint(cyc.get("confirmed_workdays") or 0) < MIN_WORKDAYS_FOR_OVER_7_DAYS
		):
			return False
		achieved_dt = (
			cyc.get("over_7d_achieved_at") or cyc.get("workday_check_date") or cyc.get("actual_start_date")
		)
		in_window = _in_date_range(achieved_dt, d_from, d_to) or _in_date_range(
			cyc.get("actual_start_date"), d_from, d_to
		)
		return bool(in_window and (not staff_context or place_owner == staff_context))
	if metric_key in ("dropped_before_over_7_days", "cohort_b"):
		return bool(
			cyc.get("actual_start_date")
			and cyc.get("tracking_group") == "B"
			and (not staff_context or place_owner == staff_context)
		)
	return True


def get_marketing_overview(
	*,
	date_from: str | None = None,
	date_to: str | None = None,
	target_date: str | None = None,
	team: str | None = None,
	staff: str | None = None,
	source: str | None = None,
	source_mode: str | None = None,
	campaign: str | None = None,
	referrer: str | None = None,
	receiving_company: str | None = None,
	actor: str | None = None,
) -> dict:
	"""Compute the full Marketing Worker Care Overview, 13-column per-CSKH-staff table, and Cohort A/B/C/D retention."""
	actor, scope = _assert_read_access(actor, allow_bod=True)
	roles = _roles(actor)
	is_sys_or_admin = _is_system(actor) or ROLE_ADMIN in roles
	is_bod_only = (ROLE_BOD in roles) and not (is_sys_or_admin or _is_leader(actor) or _is_staff(actor))
	allow_pii = not is_bod_only

	today = _today_in_site_tz()
	anchor_d = _parse_iso_date(target_date, "Ngày xem") or today
	d_from = _parse_iso_date(date_from, "Từ ngày") or anchor_d
	d_to = _parse_iso_date(date_to, "Đến ngày") or anchor_d
	if d_from > d_to:
		raise InvalidRequest("Từ ngày không được lớn hơn Đến ngày.")

	team_f = (parse_optional_str(team, "Nhóm không hợp lệ.") or "").strip()
	staff_f_raw = (parse_optional_str(staff, "Nhân viên không hợp lệ.") or "").strip()
	staff_f = staff_f_raw
	staff_f_display = staff_f_raw
	if is_bod_only and staff_f_raw:
		staff_f_display = bod_anonymizer.normalize_anonymous_staff_code(staff_f_raw)
		matched_bod_u = bod_anonymizer.resolve_bod_staff_users(staff_f_display)
		staff_f = next(iter(sorted(matched_bod_u))) if matched_bod_u else "__bod_unmatched__"
	source_f = (parse_optional_str(source, "Nguồn không hợp lệ.") or "").strip()
	src_mode = (parse_optional_str(source_mode, "Chế độ lọc nguồn không hợp lệ.") or "cycle").strip().lower()
	if src_mode not in ("cycle", "original"):
		src_mode = "cycle"
	camp_f = (parse_optional_str(campaign, "Chiến dịch không hợp lệ.") or "").strip()
	ref_f = (parse_optional_str(referrer, "CTV không hợp lệ.") or "").strip()
	comp_f = (parse_optional_str(receiving_company, "Đơn vị tiếp nhận không hợp lệ.") or "").strip()

	all_cycles, all_attempts, user_team_map, teams_list = _collect_scoped_enriched_dataset(
		actor=actor,
		scope=scope,
		d_from=d_from,
		d_to=d_to,
	)

	# Build available filter options from scoped cycles before applying active filter selection
	opt_staff_set: set[str] = set()
	opt_sources: set[str] = set()
	opt_campaigns: dict[str, str] = {}
	opt_referrers: set[str] = set()
	opt_companies: set[str] = set()
	for c in all_cycles:
		if c.get("effective_owner"):
			opt_staff_set.add(c["effective_owner"])
		if c.get("placement_owner"):
			opt_staff_set.add(c["placement_owner"])
		s_val = c.get("original_source") if src_mode == "original" else c.get("cycle_source")
		if s_val:
			opt_sources.add(str(s_val))
		if c.get("campaign"):
			opt_campaigns[str(c["campaign"])] = str(c.get("campaign_title") or c["campaign"])
		r_val = (
			c.get("original_referrer")
			if src_mode == "original"
			else (c.get("referrer") or c.get("original_referrer"))
		)
		if r_val:
			opt_referrers.add(str(r_val))
		if c.get("target_factory"):
			opt_companies.add(str(c["target_factory"]))

	filtered_cycles = [
		c
		for c in all_cycles
		if _matches_7_filters(
			c,
			team_filter=team_f,
			staff_filter=staff_f,
			source_filter=source_f,
			source_mode=src_mode,
			campaign_filter=camp_f,
			referrer_filter=ref_f,
			company_filter=comp_f,
			user_team_map=user_team_map,
		)
	]
	filtered_wi_set = {c["work_item"] for c in filtered_cycles}
	filtered_attempts = [
		a
		for a in all_attempts
		if a["work_item"] in filtered_wi_set
		and (not staff_f or a["staff_user"] == staff_f)
		and (not team_f or user_team_map.get(a["staff_user"], "") == team_f)
	]

	contacted_leads_by_staff: dict[str, set[str]] = {}
	attempts_by_wi: dict[str, list[dict]] = {}
	connected_attempts_by_wi: dict[str, list[dict]] = {}
	for a in filtered_attempts:
		su = a["staff_user"]
		if su and a.get("lead"):
			contacted_leads_by_staff.setdefault(su, set()).add(str(a["lead"]))
		attempts_by_wi.setdefault(a["work_item"], []).append(a)
		if a["is_connected"]:
			connected_attempts_by_wi.setdefault(a["work_item"], []).append(a)

	# Staff universe to populate per_staff rows
	staff_users: set[str] = set()
	for c in filtered_cycles:
		if c.get("effective_owner"):
			staff_users.add(c["effective_owner"])
		if c.get("placement_owner"):
			staff_users.add(c["placement_owner"])
	for a in filtered_attempts:
		if a.get("staff_user"):
			staff_users.add(a["staff_user"])
	if (
		staff_f
		and staff_f != "__bod_unmatched__"
		and (scope["scope"] in ("system", "all") or staff_f == actor or _in_team(actor, staff_f))
	):
		staff_users.add(staff_f)
	if not staff_users and _is_staff(actor) and not is_bod_only:
		staff_users.add(actor)

	per_staff: list[dict] = []
	for u in sorted(staff_users):
		if staff_f and u != staff_f:
			continue
		if team_f and user_team_map.get(u, "") != team_f:
			continue
		if is_bod_only:
			pub_u, pub_name = bod_anonymizer.anonymize_staff_identity(u)
		else:
			pub_u = u
			pub_name = frappe.db.get_value("User", u, "full_name") or u
		u_cycles = [c for c in filtered_cycles if c.get("effective_owner") == u]
		u_place_cycles = [c for c in filtered_cycles if c.get("placement_owner") == u]
		u_attempts = [a for a in filtered_attempts if a.get("staff_user") == u]
		u_conn_attempts = [a for a in u_attempts if a["is_connected"]]
		u_contacted_leads = contacted_leads_by_staff.get(u, set())

		active_cnt = sum(1 for c in u_cycles if c.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES)
		uncontacted_cnt = sum(
			1
			for c in u_cycles
			if c.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES
			and cint(c.get("attempt_count") or 0) == 0
			and not c.get("do_not_contact")
		)
		due_today_cnt = sum(
			1
			for c in u_cycles
			if c.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES and c.get("due_state") == "due_today"
		)
		overdue_cnt = sum(
			1
			for c in u_cycles
			if c.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES and c.get("due_state") == "overdue"
		)
		iv_sched_cnt = sum(
			1
			for c in u_cycles
			if c.get("interview_date") and _in_date_range(c.get("interview_date"), d_from, d_to)
		)
		iv_passed_cnt = sum(
			1
			for c in u_cycles
			if c.get("interview_status") == "passed"
			and _in_date_range(c.get("actual_interview_date") or c.get("interview_date"), d_from, d_to)
		)
		iv_failed_cnt = sum(
			1
			for c in u_cycles
			if c.get("interview_status") == "failed"
			and _in_date_range(c.get("actual_interview_date") or c.get("interview_date"), d_from, d_to)
		)
		iv_actual_cnt = iv_passed_cnt + iv_failed_cnt
		join_sched_cnt = sum(
			1
			for c in u_cycles
			if (c.get("expected_join_date") and _in_date_range(c.get("expected_join_date"), d_from, d_to))
			or (
				c.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES
				and c.get("worker_stage") == "joining_scheduled"
			)
		)
		place_actual_cnt = sum(
			1
			for c in u_place_cycles
			if c.get("actual_start_date") and _in_date_range(c.get("actual_start_date"), d_from, d_to)
		)
		tracking_cnt = sum(
			1 for c in u_place_cycles if c.get("actual_start_date") and c.get("tracking_group") == "C"
		)
		due_unver_cnt = sum(
			1 for c in u_place_cycles if c.get("actual_start_date") and c.get("tracking_group") == "D"
		)
		achieved_over_7_cnt = sum(
			1
			for c in u_place_cycles
			if _check_cycle_matches_metric(
				c,
				"achieved_over_7_days",
				d_from=d_from,
				d_to=d_to,
				contacted_leads_by_staff=contacted_leads_by_staff,
				attempts_by_wi=attempts_by_wi,
				connected_attempts_by_wi=connected_attempts_by_wi,
				staff_context=u,
			)
		)
		dropped_before_7_cnt = sum(
			1 for c in u_place_cycles if c.get("actual_start_date") and c.get("tracking_group") == "B"
		)
		self_sourced_cnt = sum(
			1
			for c in u_cycles
			if c.get("source_type") == "self_sourced" and _in_date_range(c.get("creation"), d_from, d_to)
		)

		per_staff.append(
			{
				"user": pub_u,
				"full_name": pub_name,
				"is_anonymized": is_bod_only,
				"team": user_team_map.get(u, ""),
				# 13 required metrics for per-CSKH-staff overview:
				"active_cycles": active_cnt,
				"uncontacted_cycles": uncontacted_cnt,
				"distinct_workers_contacted": len(u_contacted_leads),
				"recorded_attempts": len(u_attempts),
				"connected_attempts": len(u_conn_attempts),
				"due_overdue_tasks": due_today_cnt + overdue_cnt,
				"due_today_tasks": due_today_cnt,
				"overdue_tasks": overdue_cnt,
				"interviews_scheduled": iv_sched_cnt,
				"interviews_actual": iv_actual_cnt,
				"interviews_passed": iv_passed_cnt,
				"interviews_failed": iv_failed_cnt,
				"joining_scheduled": join_sched_cnt,
				"placements_actual": place_actual_cnt,
				"tracking_active": tracking_cnt,
				"due_unverified": due_unver_cnt,
				"achieved_over_7_days": achieved_over_7_cnt,
				"dropped_before_over_7_days": dropped_before_7_cnt,
				# Backward-compatible aliases for legacy callers/tests
				"self_sourced_period": self_sourced_cnt,
				"active_protected": active_cnt,
				"interview_scheduled": iv_sched_cnt,
				"working_1_to_6": tracking_cnt + due_unver_cnt,
				"completed_7_days_today": achieved_over_7_cnt,
				"completed_7_days_period": achieved_over_7_cnt,
				"dropped_period": dropped_before_7_cnt,
			}
		)

	per_staff.sort(
		key=lambda item: (
			-item["achieved_over_7_days"],
			-item["placements_actual"],
			-item["active_cycles"],
			item["user"],
		)
	)

	# Aggregate current stock vs in-period flow vs cohort retention (A + B + C + D = N)
	all_contacted_leads = (
		set().union(*contacted_leads_by_staff.values()) if contacted_leads_by_staff else set()
	)
	stock_active = sum(1 for c in filtered_cycles if c.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES)
	stock_uncontacted = sum(
		1
		for c in filtered_cycles
		if c.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES
		and cint(c.get("attempt_count") or 0) == 0
		and not c.get("do_not_contact")
	)
	stock_due_today = sum(
		1
		for c in filtered_cycles
		if c.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES and c.get("due_state") == "due_today"
	)
	stock_overdue = sum(
		1
		for c in filtered_cycles
		if c.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES and c.get("due_state") == "overdue"
	)
	stock_tracking_c = sum(
		1 for c in filtered_cycles if c.get("actual_start_date") and c.get("tracking_group") == "C"
	)
	stock_due_unverified_d = sum(
		1 for c in filtered_cycles if c.get("actual_start_date") and c.get("tracking_group") == "D"
	)

	flow_new_cycles = sum(
		1 for c in filtered_cycles if _in_date_range(c.get("creation") or c.get("assigned_at"), d_from, d_to)
	)
	flow_distinct_contacted = len(all_contacted_leads)
	flow_recorded_attempts = len(filtered_attempts)
	flow_connected_attempts = sum(1 for a in filtered_attempts if a["is_connected"])
	flow_iv_scheduled = sum(
		1
		for c in filtered_cycles
		if c.get("interview_date") and _in_date_range(c.get("interview_date"), d_from, d_to)
	)
	flow_iv_passed = sum(
		1
		for c in filtered_cycles
		if c.get("interview_status") == "passed"
		and _in_date_range(c.get("actual_interview_date") or c.get("interview_date"), d_from, d_to)
	)
	flow_iv_failed = sum(
		1
		for c in filtered_cycles
		if c.get("interview_status") == "failed"
		and _in_date_range(c.get("actual_interview_date") or c.get("interview_date"), d_from, d_to)
	)
	flow_iv_actual = flow_iv_passed + flow_iv_failed
	flow_joining_scheduled = sum(
		1
		for c in filtered_cycles
		if (c.get("expected_join_date") and _in_date_range(c.get("expected_join_date"), d_from, d_to))
		or (c.get("status") in OWNED_ACTIVE_WORK_ITEM_STATES and c.get("worker_stage") == "joining_scheduled")
	)

	cohort_cycles = [
		c
		for c in filtered_cycles
		if c.get("actual_start_date") and _in_date_range(c.get("actual_start_date"), d_from, d_to)
	]
	cohort_n = len(cohort_cycles)
	cohort_a = sum(1 for c in cohort_cycles if c.get("tracking_group") == "A")
	cohort_b = sum(1 for c in cohort_cycles if c.get("tracking_group") == "B")
	cohort_c = sum(1 for c in cohort_cycles if c.get("tracking_group") == "C")
	cohort_d = sum(1 for c in cohort_cycles if c.get("tracking_group") == "D")

	flow_achieved_over_7 = sum(
		1
		for c in filtered_cycles
		if _check_cycle_matches_metric(
			c,
			"achieved_over_7_days",
			d_from=d_from,
			d_to=d_to,
			contacted_leads_by_staff=contacted_leads_by_staff,
			attempts_by_wi=attempts_by_wi,
			connected_attempts_by_wi=connected_attempts_by_wi,
		)
	)

	verified_total = cohort_a + cohort_b
	verification_coverage_pct = round((verified_total / cohort_n) * 100, 1) if cohort_n > 0 else None
	over_7_rate_on_verified = round((cohort_a / verified_total) * 100, 1) if verified_total > 0 else None
	over_7_rate_on_total = round((cohort_a / cohort_n) * 100, 1) if cohort_n > 0 else None

	if is_bod_only:
		anon_opt_map: dict[str, dict[str, object]] = {}
		for u in opt_staff_set:
			code, lbl = bod_anonymizer.anonymize_staff_identity(u)
			if code and code not in anon_opt_map:
				anon_opt_map[code] = {"user": code, "full_name": lbl, "is_anonymized": True}
		staff_opt_list = [anon_opt_map[c] for c in sorted(anon_opt_map)]
	else:
		staff_opt_list = [
			{
				"user": u,
				"full_name": frappe.db.get_value("User", u, "full_name") or u,
				"is_anonymized": False,
			}
			for u in sorted(opt_staff_set)
		]

	return {
		"scope": "all" if scope["scope"] in ("system", "all") else scope["scope"],
		"allow_pii": allow_pii,
		"pii_redacted": not allow_pii,
		"period": {
			"from": d_from.isoformat(),
			"to": d_to.isoformat(),
		},
		"filters": {
			"date_from": d_from.isoformat(),
			"date_to": d_to.isoformat(),
			"team": team_f,
			"staff": staff_f_display if is_bod_only else staff_f,
			"source": source_f,
			"source_mode": src_mode,
			"campaign": camp_f,
			"referrer": "" if is_bod_only else ref_f,
			"receiving_company": comp_f,
		},
		"filter_options": {
			"teams": teams_list,
			"staff": staff_opt_list,
			"sources": sorted(opt_sources),
			"campaigns": [
				{"campaign": k, "title": v}
				for k, v in sorted(opt_campaigns.items(), key=lambda pair: pair[1])
			],
			"referrers": [] if is_bod_only else sorted(opt_referrers),
			"receiving_companies": sorted(opt_companies),
		},
		"current_stock": {
			"label": "Số tồn hiện tại (tại thời điểm xem)",
			"active_cycles": stock_active,
			"uncontacted_cycles": stock_uncontacted,
			"due_overdue_tasks": stock_due_today + stock_overdue,
			"due_today_tasks": stock_due_today,
			"overdue_tasks": stock_overdue,
			"tracking_active": stock_tracking_c,
			"due_unverified": stock_due_unverified_d,
		},
		"in_period": {
			"label": f"Phát sinh trong kỳ ({d_from.isoformat()} → {d_to.isoformat()})",
			"new_cycles": flow_new_cycles,
			"distinct_workers_contacted": flow_distinct_contacted,
			"recorded_attempts": flow_recorded_attempts,
			"connected_attempts": flow_connected_attempts,
			"interviews_scheduled": flow_iv_scheduled,
			"interviews_actual": flow_iv_actual,
			"interviews_passed": flow_iv_passed,
			"interviews_failed": flow_iv_failed,
			"joining_scheduled": flow_joining_scheduled,
			"placements_actual": cohort_n,
			"achieved_over_7_days": flow_achieved_over_7,
		},
		"cohort_retention": {
			"label": f"Theo tập nhận việc thực tế trong kỳ (A + B + C + D = {cohort_n})",
			"total_placed_n": cohort_n,
			"group_a_achieved_over_7_days": cohort_a,
			"group_b_left_before_over_7_days": cohort_b,
			"group_c_tracking_not_due": cohort_c,
			"group_d_due_unverified": cohort_d,
			"verification_coverage_pct": verification_coverage_pct,
			"over_7_rate_on_verified_pct": over_7_rate_on_verified,
			"over_7_rate_on_total_pct": over_7_rate_on_total,
			"required_workdays_rule": "Mốc Trên 7 ngày chỉ đạt khi số ngày đi làm thực tế đã xác nhận ≥ 8 ngày (> 7 ngày) có căn cứ.",
		},
		"per_staff": per_staff,
		"as_of": now_datetime(),
	}


def list_constituent_records(
	*,
	metric_key: str | None = None,
	date_from: str | None = None,
	date_to: str | None = None,
	target_date: str | None = None,
	team: str | None = None,
	staff: str | None = None,
	source: str | None = None,
	source_mode: str | None = None,
	campaign: str | None = None,
	referrer: str | None = None,
	receiving_company: str | None = None,
	page=1,
	page_size=20,
	actor: str | None = None,
) -> dict:
	"""Return constituent worker care cycle records for any clicked metric card or per-staff cell."""
	actor, scope = _assert_read_access(actor, allow_bod=True)
	roles = _roles(actor)
	is_sys_or_admin = _is_system(actor) or ROLE_ADMIN in roles
	is_bod_only = (ROLE_BOD in roles) and not (is_sys_or_admin or _is_leader(actor) or _is_staff(actor))
	allow_pii = not is_bod_only

	m_key = (parse_optional_str(metric_key, "Mã chỉ số drill-down không hợp lệ.") or "active_cycles").strip()
	page_num, limit, offset = parse_pagination(page, page_size)

	today = _today_in_site_tz()
	anchor_d = _parse_iso_date(target_date, "Ngày xem") or today
	d_from = _parse_iso_date(date_from, "Từ ngày") or anchor_d
	d_to = _parse_iso_date(date_to, "Đến ngày") or anchor_d
	if d_from > d_to:
		raise InvalidRequest("Từ ngày không được lớn hơn Đến ngày.")

	team_f = (parse_optional_str(team, "Nhóm không hợp lệ.") or "").strip()
	staff_f_raw = (parse_optional_str(staff, "Nhân viên không hợp lệ.") or "").strip()
	staff_f = staff_f_raw
	if is_bod_only and staff_f_raw:
		anon_code = bod_anonymizer.normalize_anonymous_staff_code(staff_f_raw)
		matched_bod_u = bod_anonymizer.resolve_bod_staff_users(anon_code)
		staff_f = next(iter(sorted(matched_bod_u))) if matched_bod_u else "__bod_unmatched__"
	source_f = (parse_optional_str(source, "Nguồn không hợp lệ.") or "").strip()
	src_mode = (parse_optional_str(source_mode, "Chế độ lọc nguồn không hợp lệ.") or "cycle").strip().lower()
	if src_mode not in ("cycle", "original"):
		src_mode = "cycle"
	camp_f = (parse_optional_str(campaign, "Chiến dịch không hợp lệ.") or "").strip()
	ref_f = (parse_optional_str(referrer, "CTV không hợp lệ.") or "").strip()
	comp_f = (parse_optional_str(receiving_company, "Đơn vị tiếp nhận không hợp lệ.") or "").strip()

	all_cycles, all_attempts, user_team_map, _ = _collect_scoped_enriched_dataset(
		actor=actor,
		scope=scope,
		d_from=d_from,
		d_to=d_to,
	)

	placement_bound_metrics = {
		"placements_actual",
		"tracking_active",
		"due_unverified",
		"achieved_over_7_days",
		"dropped_before_over_7_days",
		"cohort_a",
		"cohort_b",
		"cohort_c",
		"cohort_d",
	}
	staff_field_name = "placement_owner" if m_key in placement_bound_metrics else "effective_owner"

	filtered_cycles = [
		c
		for c in all_cycles
		if _matches_7_filters(
			c,
			team_filter=team_f,
			staff_filter=staff_f,
			source_filter=source_f,
			source_mode=src_mode,
			campaign_filter=camp_f,
			referrer_filter=ref_f,
			company_filter=comp_f,
			user_team_map=user_team_map,
			staff_field=staff_field_name,
		)
	]
	filtered_wi_set = {c["work_item"] for c in filtered_cycles}
	filtered_attempts = [
		a
		for a in all_attempts
		if a["work_item"] in filtered_wi_set
		and (not staff_f or a["staff_user"] == staff_f)
		and (not team_f or user_team_map.get(a["staff_user"], "") == team_f)
	]

	contacted_leads_by_staff: dict[str, set[str]] = {}
	attempts_by_wi: dict[str, list[dict]] = {}
	connected_attempts_by_wi: dict[str, list[dict]] = {}
	for a in filtered_attempts:
		su = a["staff_user"]
		if su and a.get("lead"):
			contacted_leads_by_staff.setdefault(su, set()).add(str(a["lead"]))
		attempts_by_wi.setdefault(a["work_item"], []).append(a)
		if a["is_connected"]:
			connected_attempts_by_wi.setdefault(a["work_item"], []).append(a)

	matched = [
		c
		for c in filtered_cycles
		if _check_cycle_matches_metric(
			c,
			m_key,
			d_from=d_from,
			d_to=d_to,
			contacted_leads_by_staff=contacted_leads_by_staff,
			attempts_by_wi=attempts_by_wi,
			connected_attempts_by_wi=connected_attempts_by_wi,
			staff_context=staff_f,
		)
	]
	total = len(matched)
	page_slice = matched[offset : offset + limit]

	items = []
	for idx, c in enumerate(page_slice, start=offset + 1):
		if not allow_pii:
			# BOD 0-PII redaction: no worker names, phones, lead IDs, or work_item IDs
			items.append(
				{
					"row_index": idx,
					"worker_stage": c.get("worker_stage"),
					"worker_stage_label": c.get("worker_stage_label"),
					"cycle_source": c.get("cycle_source"),
					"original_source": c.get("original_source"),
					"target_factory": c.get("target_factory"),
					"target_industrial_zone": c.get("target_industrial_zone"),
					"interview_date": c.get("interview_date"),
					"actual_interview_date": c.get("actual_interview_date"),
					"interview_status": c.get("interview_status"),
					"expected_join_date": c.get("expected_join_date"),
					"actual_start_date": c.get("actual_start_date"),
					"confirmed_workdays": c.get("confirmed_workdays", 0),
					"required_over_7_workdays": MIN_WORKDAYS_FOR_OVER_7_DAYS,
					"over_7_days_achieved": c.get("over_7_days_achieved", False),
					"over_7_days_status": c.get("over_7_days_status"),
					"tracking_group": c.get("tracking_group"),
					"attempt_count": c.get("attempt_count", 0),
					"connected_attempt_count": c.get("connected_attempt_count", 0),
					"due_state": c.get("due_state"),
				}
			)
		else:
			items.append(
				{
					"row_index": idx,
					"work_item": c["work_item"],
					"lead": c.get("lead"),
					"display_name": c.get("display_name"),
					"national_phone": c.get("national_phone"),
					"assigned_to": c.get("effective_owner"),
					"owner_at_placement": c.get("placement_owner"),
					"team": c.get("team"),
					"campaign": c.get("campaign"),
					"campaign_title": c.get("campaign_title"),
					"cycle_number": c.get("cycle_number", 1),
					"cycle_source": c.get("cycle_source"),
					"original_source": c.get("original_source"),
					"referrer": c.get("referrer"),
					"target_factory": c.get("target_factory"),
					"target_industrial_zone": c.get("target_industrial_zone"),
					"worker_stage": c.get("worker_stage"),
					"worker_stage_label": c.get("worker_stage_label"),
					"interview_date": c.get("interview_date"),
					"actual_interview_date": c.get("actual_interview_date"),
					"interview_status": c.get("interview_status"),
					"expected_join_date": c.get("expected_join_date"),
					"joining_status": c.get("joining_status"),
					"actual_start_date": c.get("actual_start_date"),
					"expected_milestone_check_date": c.get("expected_milestone_check_date"),
					"workday_check_date": c.get("workday_check_date"),
					"confirmed_workdays": c.get("confirmed_workdays", 0),
					"required_over_7_workdays": MIN_WORKDAYS_FOR_OVER_7_DAYS,
					"over_7_days_achieved": c.get("over_7_days_achieved", False),
					"over_7_days_status": c.get("over_7_days_status"),
					"tracking_group": c.get("tracking_group"),
					"milestone_hint": c.get("milestone_hint"),
					"attempt_count": c.get("attempt_count", 0),
					"connected_attempt_count": c.get("connected_attempt_count", 0),
					"next_action_due": c.get("next_action_due"),
					"next_action_text": c.get("next_action_text"),
					"due_state": c.get("due_state"),
				}
			)

	return {
		"metric_key": m_key,
		"allow_pii": allow_pii,
		"total": total,
		"page": page_num,
		"page_size": limit,
		"filters": {
			"date_from": d_from.isoformat(),
			"date_to": d_to.isoformat(),
			"team": team_f,
			"staff": staff_f,
			"source": source_f,
			"source_mode": src_mode,
			"campaign": camp_f,
			"referrer": ref_f,
			"receiving_company": comp_f,
		},
		"items": items,
		"as_of": now_datetime(),
	}
