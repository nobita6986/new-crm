"""CRM Marketing per-CSKH Overview, Placement Retention Cohort (A/B/C/D), Constituent Drilldown & .xlsx Export.

Implements Plan §8, §9 and Acceptance Criteria NT16-NT19:
- Shared filter parser, RBAC scope resolver (`system | team | self | bod`), and unified item-set builders
  guaranteeing 1:1 count parity between summary cards, per-CSKH rows, Cohort A/B/C/D, constituent drilldown,
  and `.xlsx` Excel exports.
- Strict rate semantics (`NT16`):
  * Denominator == 0 -> `value = None, pct = None, status = "insufficient_data", display_vi = "Chưa xác định"`
    (never `0%`).
  * Cycle conversion (`Plan §9.4A`): `cycles_reached_gt7d / total_cycles_opened`, always accompanied by
    `still_in_progress_cycles` (e.g. `14 / 200 = 7.0%`).
  * Placement retention cohort (`Plan §9.4B`): `N = A + B + C + D` grouped by `Placement.actual_start_date`
    and attributed **uniformly to `owner_at_placement`** even after CareCycle transfer (`NT17`);
    `concluded_coverage_rate = (A + B) / N`;
    `pass_rate_among_concluded = A / (A + B)` (e.g. `14 / 20 = 70.0%`);
    `full_cohort_retention_rate = A / N` with `is_finalized = (N > 0 and C == 0 and D == 0)`
    (`status = "provisional_unconcluded"` whenever `C > 0` or `D > 0`).
- Live PII redaction (`NT18`):
  * `CSKH BOD Viewer` receives `0 PII` (`allow_pii = False`) across all endpoints and exports.
  * When a CareCycle is transferred from `Staff A` to `Staff B`, `Staff A` retains Cohort attribution via
    `owner_at_placement`, while constituent drilldown and export redact worker name/phone (`pii_redacted = True`)
    **before** applying `search` so `Staff A` cannot probe post-transfer PII.
- Excel `.xlsx` export (`NT19`):
  * Built with `openpyxl` (`write_only=True`), neutralizing formula-injection prefixes (`=`, `+`, `-`, `@`,
    `\t`, `\r`, `\n`, including leading whitespace) with explicit string data type (`data_type='s'`).
  * Persists an immutable `CSKH Export Job` (`export_format='xlsx'`, `filter_payload_json`, `row_count`,
    `requested_by`, `requested_at`), stores private `File` with `owner='Administrator'`, and enforces
    3-stage RBAC on download.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

import frappe
from frappe.utils import cint, get_datetime, getdate, now_datetime

from crm_cskh.api._params import parse_optional_str, parse_pagination
from crm_cskh.p1_models import ACTIVE_WORK_ITEM_STATES
from crm_cskh.p1_permissions import (
	ROLE_ADMIN,
	_is_leader,
	_is_staff,
	_is_system,
	_roles,
	_team_bounds,
)
from crm_cskh.p2_permissions import ROLE_BOD
from crm_cskh.p3_models import authorized_export_write
from crm_cskh.services.errors import Conflict, Forbidden, InvalidRequest, NotFound
from crm_cskh.services.marketing_import import (
	_get_authorized_team_users,
	neutralize_spreadsheet_text,
	normalize_source_group,
)
from crm_cskh.services.phone_identity import to_national_vn_phone
from crm_cskh.v6_models import MIN_MILESTONE_CONFIRMED_WORKDAYS

REDACTED_NAME_AFTER_TRANSFER = "[Đã ẩn PII sau bàn giao]"
REDACTED_PHONE_AFTER_TRANSFER = "[Đã ẩn PII]"


@dataclass(frozen=True)
class MarketingFilterSpec:
	date_from: date
	date_to: date
	period_start_dt: datetime
	period_end_dt_exclusive: datetime
	as_of_dt: datetime
	as_of_date: date
	team: str | None
	staff: str | None
	cycle_source_group: str | None
	initial_source_group: str | None
	campaign: str | None
	referrer: str | None
	receiving_unit: str | None
	receiving_company: str | None
	industrial_zone: str | None
	actor: str
	role_profile: str  # system | team | self | bod
	allow_pii: bool
	allowed_users: set[str] | None  # None means company-wide (`system` or `bod`)


def _resolve_reporting_actor(actor: str | None = None) -> tuple[str, str, bool, set[str] | None]:
	user = actor or frappe.session.user
	if not user or user == "Guest":
		raise Forbidden("Bạn cần đăng nhập để xem báo cáo CRM Marketing.")
	roles = _roles(user)
	if _is_system(user) or ROLE_ADMIN in roles:
		return user, "system", True, None
	if _is_leader(user):
		team_users = set(_get_authorized_team_users(user, "team")) | {user}
		return user, "team", True, team_users
	if _is_staff(user):
		return user, "self", True, {user}
	if ROLE_BOD in roles:
		return user, "bod", False, None
	raise Forbidden("Tài khoản không có quyền truy cập báo cáo CRM Marketing.")


def _parse_iso_date_param(raw_val: object, field_name: str, default_val: date) -> date:
	if raw_val is None or str(raw_val).strip() == "":
		return default_val
	if isinstance(raw_val, datetime):
		return raw_val.date()
	if isinstance(raw_val, date):
		return raw_val
	s = str(raw_val).strip()[:10]
	try:
		return date.fromisoformat(s)
	except ValueError as exc:
		raise InvalidRequest(f"Tham số '{field_name}' phải có định dạng YYYY-MM-DD.") from exc


def build_filter_spec(
	*,
	date_from: str | None = None,
	date_to: str | None = None,
	as_of: str | None = None,
	team: str | None = None,
	staff: str | None = None,
	cycle_source_group: str | None = None,
	source_group: str | None = None,
	initial_source_group: str | None = None,
	campaign: str | None = None,
	referrer: str | None = None,
	receiving_unit: str | None = None,
	receiving_company: str | None = None,
	industrial_zone: str | None = None,
	actor: str | None = None,
) -> MarketingFilterSpec:
	user, role_profile, allow_pii, allowed_users = _resolve_reporting_actor(actor)
	now_dt = now_datetime()
	if as_of and str(as_of).strip():
		try:
			as_of_dt = get_datetime(str(as_of).strip())
		except Exception as exc:
			raise InvalidRequest("Tham số 'as_of' không đúng định dạng ngày giờ.") from exc
		if as_of_dt is None:
			raise InvalidRequest("Tham số 'as_of' không hợp lệ.")
	else:
		as_of_dt = now_dt

	as_of_d = getdate(as_of_dt)
	default_from = as_of_d.replace(day=1)
	d_from = _parse_iso_date_param(date_from, "date_from", default_from)
	d_to = _parse_iso_date_param(date_to, "date_to", as_of_d)
	if d_from > d_to:
		raise InvalidRequest("Khoảng thời gian không hợp lệ: date_from không được lớn hơn date_to.")

	team_val = parse_optional_str(team, "Tham số team không hợp lệ.")
	staff_val = parse_optional_str(staff, "Tham số staff không hợp lệ.")
	cyc_src = parse_optional_str(cycle_source_group or source_group, "Tham số nguồn đợt không hợp lệ.")
	init_src = parse_optional_str(initial_source_group, "Tham số nguồn gốc ban đầu không hợp lệ.")
	camp_val = parse_optional_str(campaign, "Tham số chiến dịch không hợp lệ.")
	ref_val = parse_optional_str(referrer, "Tham số CTV không hợp lệ.")
	unit_val = parse_optional_str(receiving_unit, "Tham số đơn vị tiếp nhận không hợp lệ.")
	comp_val = parse_optional_str(receiving_company, "Tham số công ty tiếp nhận không hợp lệ.")
	iz_val = parse_optional_str(industrial_zone, "Tham số khu công nghiệp không hợp lệ.")

	# Enforce team filter narrowing
	eff_allowed = set(allowed_users) if allowed_users is not None else None
	if team_val:
		if frappe.db.table_exists("CRM Sales Hierarchy") and frappe.db.exists(
			"CRM Sales Hierarchy", team_val
		):
			bounds = frappe.db.get_value("CRM Sales Hierarchy", team_val, ["lft", "rgt"], as_dict=True)
			if bounds:
				h_rows = frappe.db.sql(
					"""
					select distinct `user`
					from `tabCRM Sales Hierarchy`
					where `lft` >= %s and `rgt` <= %s and `enabled` = 1 and coalesce(`user`, '') != ''
					""",
					(bounds["lft"], bounds["rgt"]),
					as_dict=True,
				)
				team_member_set = {str(r["user"]) for r in (h_rows or []) if r.get("user")}
			else:
				team_member_set = set()
		else:
			team_member_set = set()
		eff_allowed = team_member_set if eff_allowed is None else (eff_allowed & team_member_set)

	if role_profile == "self":
		if staff_val and staff_val != user:
			raise Forbidden("Nhân viên CSKH chỉ được xem số liệu của chính mình.")
		staff_val = user
		eff_allowed = {user}
	elif staff_val:
		if eff_allowed is not None and staff_val not in eff_allowed:
			eff_allowed = set()
		else:
			eff_allowed = {staff_val}

	return MarketingFilterSpec(
		date_from=d_from,
		date_to=d_to,
		period_start_dt=datetime.combine(d_from, time.min),
		period_end_dt_exclusive=datetime.combine(d_to + timedelta(days=1), time.min),
		as_of_dt=as_of_dt,
		as_of_date=as_of_d,
		team=team_val,
		staff=staff_val,
		cycle_source_group=normalize_source_group(cyc_src) if cyc_src else None,
		initial_source_group=normalize_source_group(init_src) if init_src else None,
		campaign=camp_val,
		referrer=ref_val,
		receiving_unit=unit_val,
		receiving_company=comp_val,
		industrial_zone=iz_val,
		actor=user,
		role_profile=role_profile,
		allow_pii=allow_pii,
		allowed_users=eff_allowed,
	)


def _filter_echo(spec: MarketingFilterSpec) -> dict[str, object]:
	return {
		"date_from": spec.date_from.isoformat(),
		"date_to": spec.date_to.isoformat(),
		"as_of": spec.as_of_dt.isoformat(sep=" "),
		"team": spec.team,
		"staff": spec.staff,
		"cycle_source_group": spec.cycle_source_group,
		"initial_source_group": spec.initial_source_group,
		"campaign": spec.campaign,
		"referrer": spec.referrer,
		"receiving_unit": spec.receiving_unit,
		"receiving_company": spec.receiving_company,
		"industrial_zone": spec.industrial_zone,
	}


def _rate_metric(
	numerator: int,
	denominator: int,
	*,
	is_finalized: bool = True,
	provisional_status: str = "provisional_unconcluded",
) -> dict[str, object]:
	"""Canonical rate metric (`NT16`): denominator == 0 NEVER returns 0%."""
	num = int(numerator or 0)
	den = int(denominator or 0)
	if den <= 0:
		return {
			"numerator": num,
			"denominator": 0,
			"value": None,
			"pct": None,
			"is_finalized": False,
			"status": "insufficient_data",
			"display_vi": "Chưa xác định",
		}
	ratio = round(num / den, 6)
	pct = round((num * 100.0) / den, 2)
	status = "ok" if is_finalized else provisional_status
	display = f"{pct:.1f}%" if is_finalized else f"{pct:.1f}% (Tạm tính)"
	return {
		"numerator": num,
		"denominator": den,
		"value": ratio,
		"pct": pct,
		"is_finalized": bool(is_finalized),
		"status": status,
		"display_vi": display,
	}


def _user_in_scope(user_id: str | None, spec: MarketingFilterSpec) -> bool:
	if not user_id:
		return spec.allowed_users is None
	if spec.allowed_users is None:
		return True
	return str(user_id) in spec.allowed_users


def _dt_in_period(val: object, spec: MarketingFilterSpec) -> bool:
	if not val:
		return False
	try:
		dt = get_datetime(val) if not isinstance(val, datetime) else val
	except Exception:
		return False
	if dt is None:
		return False
	return spec.period_start_dt <= dt < spec.period_end_dt_exclusive


def _date_in_period(val: object, spec: MarketingFilterSpec) -> bool:
	if not val:
		return False
	try:
		d = getdate(val)
	except Exception:
		return False
	if d is None:
		return False
	return spec.date_from <= d <= spec.date_to


def _load_marketing_dataset(spec: MarketingFilterSpec) -> dict[str, object]:
	"""Load relational tables for unified filtering across Overview, Cohort, Drilldown, and Export."""
	lead_cols = ["name", "lead_name", "first_name", "mobile_no", "source", "creation"]
	for c in (
		"cskh_worker_code",
		"cskh_initial_source_group",
		"cskh_initial_source_detail",
		"cskh_initial_referrer",
		"cskh_do_not_contact",
	):
		if frappe.db.has_column("CRM Lead", c):
			lead_cols.append(c)
	leads_raw = frappe.db.get_all("CRM Lead", fields=lead_cols) if frappe.db.table_exists("CRM Lead") else []
	leads_by_id = {str(r["name"]): r for r in (leads_raw or [])}

	wi_cols = [
		"name",
		"lead",
		"campaign",
		"status",
		"assigned_to",
		"assigned_at",
		"owner_at_close",
		"closed_by",
		"closed_at",
		"attempt_count",
		"connected_attempt_count",
		"next_action_due",
		"creation",
	]
	for c in (
		"cycle_number",
		"cycle_source_group",
		"source_type",
		"acquisition_channel",
		"referrer",
		"receiving_unit",
		"target_factory",
		"target_industrial_zone",
		"worker_stage",
		"placement",
		"has_gt7d_milestone",
		"legacy_7d_rule",
		"workdays_completed",
	):
		if frappe.db.has_column("CSKH Work Item", c):
			wi_cols.append(c)
	wis_raw = (
		frappe.db.get_all("CSKH Work Item", fields=wi_cols)
		if frappe.db.table_exists("CSKH Work Item")
		else []
	)
	wis_by_id = {str(r["name"]): r for r in (wis_raw or [])}

	placements_raw = (
		frappe.db.get_all(
			"CSKH Placement",
			fields=[
				"name",
				"work_item",
				"lead",
				"campaign",
				"cycle_source_group",
				"referrer",
				"joining_appointment",
				"receiving_unit",
				"receiving_company",
				"industrial_zone",
				"position_shift",
				"actual_start_date",
				"owner_at_placement",
				"team_at_placement",
				"employment_status",
				"latest_confirmed_days",
				"latest_check_date",
				"expected_milestone_check_date",
				"has_effective_milestone",
				"effective_milestone",
				"resigned_date",
				"resignation_reason",
				"closure_type",
				"creation",
			],
		)
		if frappe.db.table_exists("CSKH Placement")
		else []
	)
	placements_by_id = {str(r["name"]): r for r in (placements_raw or [])}
	placement_by_wi = {str(r["work_item"]): r for r in (placements_raw or []) if r.get("work_item")}

	milestones_raw = (
		frappe.db.get_all(
			"CSKH Milestone Event",
			filters={"status": "effective"},
			fields=[
				"name",
				"placement",
				"work_item",
				"lead",
				"confirmed_days_at_milestone",
				"achieved_date",
				"confirmed_at",
				"confirmed_by",
				"credited_owner",
				"is_late_post_resignation",
			],
		)
		if frappe.db.table_exists("CSKH Milestone Event")
		else []
	)
	milestone_by_placement = {str(r["placement"]): r for r in (milestones_raw or []) if r.get("placement")}

	interviews_raw = (
		frappe.db.get_all(
			"CSKH Interview Appointment",
			fields=[
				"name",
				"work_item",
				"lead",
				"campaign",
				"receiving_unit",
				"receiving_company",
				"industrial_zone",
				"scheduled_at",
				"attended_at",
				"status",
				"owner_user",
				"result_owner",
				"reschedule_count",
				"creation",
			],
		)
		if frappe.db.table_exists("CSKH Interview Appointment")
		else []
	)

	joinings_raw = (
		frappe.db.get_all(
			"CSKH Joining Appointment",
			fields=[
				"name",
				"work_item",
				"lead",
				"campaign",
				"receiving_unit",
				"receiving_company",
				"industrial_zone",
				"expected_start_date",
				"status",
				"owner_user",
				"placement",
				"creation",
			],
		)
		if frappe.db.table_exists("CSKH Joining Appointment")
		else []
	)

	att_cols = [
		"name",
		"work_item",
		"lead",
		"campaign",
		"performed_by",
		"owner_at_attempt",
		"occurred_at",
		"recorded_at",
		"channel",
		"outcome_code",
		"connected_snapshot",
		"contact_attempt_snapshot",
	]
	attempts_raw = (
		frappe.db.get_all("CSKH Contact Attempt", fields=att_cols)
		if frappe.db.table_exists("CSKH Contact Attempt")
		else []
	)
	# Exclude voided attempts if `CSKH Attempt Correction` exists
	voided_attempts: set[str] = set()
	if frappe.db.table_exists("CSKH Attempt Correction"):
		void_rows = frappe.db.get_all(
			"CSKH Attempt Correction",
			filters={"action": "void", "status": "approved"},
			pluck="attempt",
		)
		voided_attempts = {str(a) for a in (void_rows or []) if a}
	effective_attempts = [a for a in (attempts_raw or []) if str(a["name"]) not in voided_attempts]

	task_cols = ["name", "status", "due_date", "assigned_to", "modified", "creation"]
	for c in ("cskh_work_item", "cskh_is_followup", "cskh_task_type", "cskh_completed_attempt"):
		if frappe.db.has_column("CRM Task", c):
			task_cols.append(c)
	tasks_raw = (
		frappe.db.get_all("CRM Task", filters={"cskh_is_followup": 1}, fields=task_cols)
		if frappe.db.table_exists("CRM Task") and frappe.db.has_column("CRM Task", "cskh_is_followup")
		else []
	)

	user_names: dict[str, str] = {}
	if frappe.db.table_exists("User"):
		for u in frappe.db.get_all("User", fields=["name", "full_name", "enabled"]):
			user_names[str(u["name"])] = str(u.get("full_name") or u["name"])

	return {
		"leads_by_id": leads_by_id,
		"wis_by_id": wis_by_id,
		"placements_by_id": placements_by_id,
		"placement_by_wi": placement_by_wi,
		"milestones": milestones_raw or [],
		"milestone_by_placement": milestone_by_placement,
		"interviews": interviews_raw or [],
		"joinings": joinings_raw or [],
		"attempts": effective_attempts,
		"tasks": tasks_raw or [],
		"user_names": user_names,
	}


def _cycle_matches_dimension_filters(
	wi: dict,
	lead: dict | None,
	plc: dict | None,
	spec: MarketingFilterSpec,
) -> bool:
	if spec.campaign and str(wi.get("campaign") or "") != spec.campaign:
		return False
	eff_cyc_src = normalize_source_group(
		wi.get("cycle_source_group") or wi.get("source_type"),
		wi.get("acquisition_channel"),
	)
	if spec.cycle_source_group and eff_cyc_src != spec.cycle_source_group:
		return False
	if spec.initial_source_group:
		init_raw = (lead or {}).get("cskh_initial_source_group") or (lead or {}).get("source")
		eff_init_src = normalize_source_group(init_raw)
		if eff_init_src != spec.initial_source_group:
			return False
	if spec.referrer:
		wi_ref = str(wi.get("referrer") or (plc or {}).get("referrer") or "")
		if wi_ref != spec.referrer:
			return False
	if spec.receiving_unit:
		u = str((plc or {}).get("receiving_unit") or wi.get("receiving_unit") or "")
		if u != spec.receiving_unit:
			return False
	if spec.receiving_company:
		comp = str((plc or {}).get("receiving_company") or wi.get("target_factory") or "").strip().lower()
		if spec.receiving_company.strip().lower() not in comp:
			return False
	if spec.industrial_zone:
		iz = str((plc or {}).get("industrial_zone") or wi.get("target_industrial_zone") or "").strip().lower()
		if spec.industrial_zone.strip().lower() not in iz:
			return False
	return True


def _classify_placement_cohort_bucket(
	plc: dict,
	eff_ms: dict | None,
	as_of_date: date,
) -> str:
	"""Classify a `CSKH Placement` into mutually exclusive Cohort buckets `A | B | C | D` (`Plan §9.4B`)."""
	has_ms = bool(eff_ms) or bool(cint(plc.get("has_effective_milestone")))
	if has_ms:
		return "A"
	emp_st = str(plc.get("employment_status") or "working")
	c_type = str(plc.get("closure_type") or "")
	if emp_st == "resigned" and c_type in ("resigned_before_milestone", "transferred_factory"):
		return "B"
	if c_type == "resigned_unverified":
		return "D"
	exp_chk = plc.get("expected_milestone_check_date")
	if exp_chk:
		try:
			if as_of_date >= getdate(exp_chk):
				return "D"
		except Exception:
			pass
	return "C"


def _can_actor_see_live_pii(wi: dict | None, spec: MarketingFilterSpec) -> bool:
	"""Enforce `0 PII` for BOD and post-transfer PII redaction for former owners (`NT18`, `§9.6`)."""
	if not spec.allow_pii or spec.role_profile == "bod":
		return False
	if spec.role_profile == "system":
		return True
	if not wi:
		return False
	cur_owner = str(wi.get("assigned_to") or "")
	close_owner = str(wi.get("owner_at_close") or wi.get("closed_by") or "")
	if spec.role_profile == "team":
		# Team leader sees PII while current owner (or closed owner if closed) is in their team
		effective_holder = (
			cur_owner if wi.get("status") in ACTIVE_WORK_ITEM_STATES else (cur_owner or close_owner)
		)
		return bool(
			effective_holder and (spec.allowed_users is None or effective_holder in spec.allowed_users)
		)
	# `self` (Staff): ONLY sees PII if currently assigned (`assigned_to == actor`), or if closed and they were `owner_at_close`!
	# If the CareCycle was transferred to Staff B (`cur_owner == Staff B`), Staff A (`owner_at_placement == Staff A`) CANNOT see PII!
	if wi.get("status") in ACTIVE_WORK_ITEM_STATES:
		return cur_owner == spec.actor
	return close_owner == spec.actor


def _serialize_constituent_row(
	*,
	wi: dict,
	lead: dict | None,
	plc: dict | None,
	eff_ms: dict | None,
	spec: MarketingFilterSpec,
	attributed_user: str | None = None,
	cohort_bucket: str | None = None,
	extra: dict | None = None,
) -> dict[str, object]:
	show_pii = _can_actor_see_live_pii(wi, spec)
	lead_id = str((lead or {}).get("name") or wi.get("lead") or "")
	worker_code = str((lead or {}).get("cskh_worker_code") or (f"WKR-{lead_id}" if lead_id else ""))

	if not spec.allow_pii or spec.role_profile == "bod":
		worker_name = None
		primary_phone = None
		pii_redacted = True
	elif not show_pii:
		worker_name = REDACTED_NAME_AFTER_TRANSFER
		primary_phone = REDACTED_PHONE_AFTER_TRANSFER
		pii_redacted = True
	else:
		worker_name = str((lead or {}).get("lead_name") or (lead or {}).get("first_name") or "")
		primary_phone = to_national_vn_phone((lead or {}).get("mobile_no"))
		pii_redacted = False

	eff_cyc_src = normalize_source_group(
		wi.get("cycle_source_group") or wi.get("source_type"),
		wi.get("acquisition_channel"),
	)
	eff_init_src = normalize_source_group(
		(lead or {}).get("cskh_initial_source_group") or (lead or {}).get("source")
	)
	confirmed_days = (
		cint(plc.get("latest_confirmed_days")) if plc is not None else cint(wi.get("workdays_completed") or 0)
	)
	has_ms = (
		bool(eff_ms)
		or bool(cint((plc or {}).get("has_effective_milestone")))
		or bool(cint(wi.get("has_gt7d_milestone")))
	)

	row = {
		"work_item": str(wi.get("name") or ""),
		"lead": lead_id if not (spec.role_profile == "bod") else None,
		"worker_code": worker_code,
		"worker_name": worker_name,
		"primary_phone": primary_phone,
		"pii_redacted": pii_redacted,
		"cycle_number": cint(wi.get("cycle_number") or 1),
		"cycle_status": str(wi.get("status") or ""),
		"worker_stage": str(wi.get("worker_stage") or ""),
		"campaign": str(wi.get("campaign") or ""),
		"initial_source_group": eff_init_src,
		"cycle_source_group": eff_cyc_src,
		"referrer": str(wi.get("referrer") or (plc or {}).get("referrer") or ""),
		"current_owner": str(wi.get("assigned_to") or ""),
		"owner_at_placement": str((plc or {}).get("owner_at_placement") or ""),
		"attributed_user": str(attributed_user or ""),
		"placement": str((plc or {}).get("name") or "") or None,
		"receiving_company": str((plc or {}).get("receiving_company") or wi.get("target_factory") or ""),
		"industrial_zone": str((plc or {}).get("industrial_zone") or wi.get("target_industrial_zone") or ""),
		"actual_start_date": str((plc or {}).get("actual_start_date") or "") or None,
		"expected_milestone_check_date": str((plc or {}).get("expected_milestone_check_date") or "") or None,
		"confirmed_workdays": confirmed_days,
		"required_milestone_days": MIN_MILESTONE_CONFIRMED_WORKDAYS,
		"milestone_achieved": has_ms,
		"milestone_confirmed_at": str((eff_ms or {}).get("confirmed_at") or "") or None,
		"credited_owner": str((eff_ms or {}).get("credited_owner") or ""),
		"employment_status": str((plc or {}).get("employment_status") or ""),
		"closure_type": str((plc or {}).get("closure_type") or ""),
		"resigned_date": str((plc or {}).get("resigned_date") or "") or None,
		"cohort_bucket": cohort_bucket,
		"legacy_7d_rule": bool(cint(wi.get("legacy_7d_rule") or 0)),
	}
	if extra:
		row.update(extra)
	return row


def _collect_metric_constituents(
	data: dict[str, object],
	spec: MarketingFilterSpec,
	*,
	staff_override: str | None = None,
) -> dict[str, list[dict[str, object]]]:
	"""Build canonical constituent record lists for every metric key (`Plan §9.3-§9.7`)."""
	eff_spec = spec
	if staff_override:
		if spec.allowed_users is not None and staff_override not in spec.allowed_users:
			eff_spec = MarketingFilterSpec(
				**{**spec.__dict__, "staff": staff_override, "allowed_users": set()}
			)
		else:
			eff_spec = MarketingFilterSpec(
				**{**spec.__dict__, "staff": staff_override, "allowed_users": {staff_override}}
			)

	leads_by_id: dict[str, dict] = data["leads_by_id"]  # type: ignore[assignment]
	wis_by_id: dict[str, dict] = data["wis_by_id"]  # type: ignore[assignment]
	placements_by_id: dict[str, dict] = data["placements_by_id"]  # type: ignore[assignment]
	placement_by_wi: dict[str, dict] = data["placement_by_wi"]  # type: ignore[assignment]
	milestone_by_plc: dict[str, dict] = data["milestone_by_placement"]  # type: ignore[assignment]
	milestones: list[dict] = data["milestones"]  # type: ignore[assignment]
	interviews: list[dict] = data["interviews"]  # type: ignore[assignment]
	joinings: list[dict] = data["joinings"]  # type: ignore[assignment]
	attempts: list[dict] = data["attempts"]  # type: ignore[assignment]
	tasks: list[dict] = data["tasks"]  # type: ignore[assignment]

	buckets: dict[str, list[dict[str, object]]] = {
		"new_workers_in_period": [],
		"cycles_opened_in_period": [],
		"active_cycles_now": [],
		"uncontacted_active_cycles_now": [],
		"distinct_workers_contacted_in_period": [],
		"contact_logs_in_period": [],
		"connected_logs_in_period": [],
		"distinct_connected_workers_in_period": [],
		"tasks_due_in_period": [],
		"tasks_overdue_now": [],
		"tasks_completed_on_time_in_period": [],
		"interviews_created_in_period": [],
		"interviews_scheduled_in_period": [],
		"interviews_attended_passed_in_period": [],
		"interviews_attended_failed_in_period": [],
		"joining_appointments_in_period": [],
		"new_placements_in_period": [],
		"monitoring_milestone_now": [],
		"verification_due_now": [],
		"milestones_confirmed_in_period": [],
		"resigned_before_milestone_in_period": [],
		"active_working_gt7d_now": [],
		"ever_gt7d_historical": [],
		"cycle_conversion:total": [],
		"cycle_conversion:placed": [],
		"cycle_conversion:gt7d": [],
		"cycle_conversion:in_progress": [],
		"cycle_conversion:closed_without_gt7d": [],
		"cohort:N": [],
		"cohort:A": [],
		"cohort:B": [],
		"cohort:C": [],
		"cohort:D": [],
		"cohort:concluded": [],
	}

	# 1. CareCycle-anchored metrics
	seen_new_leads: set[str] = set()
	for wi in wis_by_id.values():
		lead = leads_by_id.get(str(wi.get("lead") or ""))
		plc = placement_by_wi.get(str(wi["name"]))
		eff_ms = milestone_by_plc.get(str(plc["name"])) if plc else None
		if not _cycle_matches_dimension_filters(wi, lead, plc, eff_spec):
			continue

		dnc_on = bool(cint((lead or {}).get("cskh_do_not_contact") or 0))
		cur_owner = str(wi.get("assigned_to") or "")
		hist_owner = str(wi.get("assigned_to") or wi.get("owner_at_close") or wi.get("closed_by") or "")
		opened_dt = wi.get("assigned_at") or wi.get("creation")

		if _dt_in_period(opened_dt, eff_spec) and _user_in_scope(hist_owner, eff_spec):
			row_ser = _serialize_constituent_row(
				wi=wi, lead=lead, plc=plc, eff_ms=eff_ms, spec=eff_spec, attributed_user=hist_owner
			)
			buckets["cycles_opened_in_period"].append(row_ser)
			buckets["cycle_conversion:total"].append(row_ser)
			if plc:
				buckets["cycle_conversion:placed"].append(row_ser)
			has_gt7d = bool(eff_ms) or bool(cint((plc or {}).get("has_effective_milestone")))
			if has_gt7d:
				buckets["cycle_conversion:gt7d"].append(row_ser)
			elif wi.get("status") in ACTIVE_WORK_ITEM_STATES and (
				plc is None or str(plc.get("employment_status") or "working") == "working"
			):
				buckets["cycle_conversion:in_progress"].append(row_ser)
			else:
				buckets["cycle_conversion:closed_without_gt7d"].append(row_ser)

			if (
				lead
				and str(lead["name"]) not in seen_new_leads
				and _dt_in_period(lead.get("creation"), eff_spec)
			):
				seen_new_leads.add(str(lead["name"]))
				buckets["new_workers_in_period"].append(row_ser)

		# Point-in-time active cycle stock (excludes DNC)
		if wi.get("status") in ACTIVE_WORK_ITEM_STATES and not dnc_on and _user_in_scope(cur_owner, eff_spec):
			row_active = _serialize_constituent_row(
				wi=wi, lead=lead, plc=plc, eff_ms=eff_ms, spec=eff_spec, attributed_user=cur_owner
			)
			buckets["active_cycles_now"].append(row_active)
			if cint(wi.get("attempt_count") or 0) == 0:
				buckets["uncontacted_active_cycles_now"].append(row_active)

		if (bool(eff_ms) or bool(cint(wi.get("has_gt7d_milestone")))) and _user_in_scope(
			(eff_ms or {}).get("credited_owner") or (plc or {}).get("owner_at_placement") or hist_owner,
			eff_spec,
		):
			buckets["ever_gt7d_historical"].append(
				_serialize_constituent_row(
					wi=wi, lead=lead, plc=plc, eff_ms=eff_ms, spec=eff_spec, attributed_user=hist_owner
				)
			)

	# 2. Contact Attempts in period (attributed to `performed_by`)
	contacted_leads_seen: set[str] = set()
	connected_leads_seen: set[str] = set()
	for att in attempts:
		if not cint(att.get("contact_attempt_snapshot", 1)):
			continue
		if not _dt_in_period(att.get("occurred_at"), eff_spec):
			continue
		perf = str(att.get("performed_by") or "")
		if not _user_in_scope(perf, eff_spec):
			continue
		wi = wis_by_id.get(str(att.get("work_item") or ""))
		if not wi:
			continue
		lead = leads_by_id.get(str(wi.get("lead") or ""))
		plc = placement_by_wi.get(str(wi["name"]))
		eff_ms = milestone_by_plc.get(str(plc["name"])) if plc else None
		if not _cycle_matches_dimension_filters(wi, lead, plc, eff_spec):
			continue
		ser = _serialize_constituent_row(
			wi=wi,
			lead=lead,
			plc=plc,
			eff_ms=eff_ms,
			spec=eff_spec,
			attributed_user=perf,
			extra={"attempt_id": str(att["name"]), "occurred_at": str(att.get("occurred_at") or "")},
		)
		buckets["contact_logs_in_period"].append(ser)
		lid = str(wi.get("lead") or "")
		if lid and lid not in contacted_leads_seen:
			contacted_leads_seen.add(lid)
			buckets["distinct_workers_contacted_in_period"].append(ser)
		if cint(att.get("connected_snapshot") or 0):
			buckets["connected_logs_in_period"].append(ser)
			if lid and lid not in connected_leads_seen:
				connected_leads_seen.add(lid)
				buckets["distinct_connected_workers_in_period"].append(ser)

	# 3. Follow-up & Care Tasks (`CRM Task`)
	for t in tasks:
		wi = wis_by_id.get(str(t.get("cskh_work_item") or ""))
		if not wi:
			continue
		lead = leads_by_id.get(str(wi.get("lead") or ""))
		plc = placement_by_wi.get(str(wi["name"]))
		eff_ms = milestone_by_plc.get(str(plc["name"])) if plc else None
		if not _cycle_matches_dimension_filters(wi, lead, plc, eff_spec):
			continue
		dnc_on = bool(cint((lead or {}).get("cskh_do_not_contact") or 0))
		t_owner = str(t.get("assigned_to") or wi.get("assigned_to") or "")
		if not _user_in_scope(t_owner, eff_spec):
			continue
		t_due = t.get("due_date")
		is_open_t = str(t.get("status") or "") in ("Backlog", "Todo", "In Progress")
		if is_open_t and not dnc_on and t_due:
			try:
				if get_datetime(t_due) < eff_spec.as_of_dt:
					buckets["tasks_overdue_now"].append(
						_serialize_constituent_row(
							wi=wi,
							lead=lead,
							plc=plc,
							eff_ms=eff_ms,
							spec=eff_spec,
							attributed_user=t_owner,
							extra={"task_id": str(t["name"]), "due_date": str(t_due)},
						)
					)
			except Exception:
				pass
		if t_due and _dt_in_period(t_due, eff_spec):
			ser_t = _serialize_constituent_row(
				wi=wi,
				lead=lead,
				plc=plc,
				eff_ms=eff_ms,
				spec=eff_spec,
				attributed_user=t_owner,
				extra={
					"task_id": str(t["name"]),
					"due_date": str(t_due),
					"task_status": str(t.get("status") or ""),
				},
			)
			buckets["tasks_due_in_period"].append(ser_t)
			if str(t.get("status") or "") == "Done":
				try:
					done_ts = get_datetime(t.get("modified") or t_due)
					if done_ts <= get_datetime(t_due):
						buckets["tasks_completed_on_time_in_period"].append(ser_t)
				except Exception:
					pass

	# 4. Interview Appointments (separate from Joining & Placement — `NT11`)
	for iv in interviews:
		wi = wis_by_id.get(str(iv.get("work_item") or ""))
		if not wi:
			continue
		lead = leads_by_id.get(str(wi.get("lead") or ""))
		plc = placement_by_wi.get(str(wi["name"]))
		eff_ms = milestone_by_plc.get(str(plc["name"])) if plc else None
		if not _cycle_matches_dimension_filters(wi, lead, plc, eff_spec):
			continue
		iv_owner = str(iv.get("owner_user") or wi.get("assigned_to") or "")
		res_owner = str(iv.get("result_owner") or iv_owner)
		if _dt_in_period(iv.get("creation"), eff_spec) and _user_in_scope(iv_owner, eff_spec):
			buckets["interviews_created_in_period"].append(
				_serialize_constituent_row(
					wi=wi, lead=lead, plc=plc, eff_ms=eff_ms, spec=eff_spec, attributed_user=iv_owner
				)
			)
		if (
			str(iv.get("status") or "") != "canceled"
			and _dt_in_period(iv.get("scheduled_at"), eff_spec)
			and _user_in_scope(iv_owner, eff_spec)
		):
			buckets["interviews_scheduled_in_period"].append(
				_serialize_constituent_row(
					wi=wi, lead=lead, plc=plc, eff_ms=eff_ms, spec=eff_spec, attributed_user=iv_owner
				)
			)
		if (
			str(iv.get("status") or "") == "passed"
			and iv.get("attended_at")
			and _dt_in_period(iv.get("attended_at"), eff_spec)
			and _user_in_scope(res_owner, eff_spec)
		):
			buckets["interviews_attended_passed_in_period"].append(
				_serialize_constituent_row(
					wi=wi, lead=lead, plc=plc, eff_ms=eff_ms, spec=eff_spec, attributed_user=res_owner
				)
			)
		elif (
			str(iv.get("status") or "") == "failed"
			and iv.get("attended_at")
			and _dt_in_period(iv.get("attended_at"), eff_spec)
			and _user_in_scope(res_owner, eff_spec)
		):
			buckets["interviews_attended_failed_in_period"].append(
				_serialize_constituent_row(
					wi=wi, lead=lead, plc=plc, eff_ms=eff_ms, spec=eff_spec, attributed_user=res_owner
				)
			)

	# 5. Joining Appointments (NEVER counted as actual placement — `NT11`)
	for ja in joinings:
		wi = wis_by_id.get(str(ja.get("work_item") or ""))
		if not wi:
			continue
		lead = leads_by_id.get(str(wi.get("lead") or ""))
		plc = placement_by_wi.get(str(wi["name"]))
		eff_ms = milestone_by_plc.get(str(plc["name"])) if plc else None
		if not _cycle_matches_dimension_filters(wi, lead, plc, eff_spec):
			continue
		ja_owner = str(ja.get("owner_user") or wi.get("assigned_to") or "")
		if (
			str(ja.get("status") or "") != "canceled"
			and _date_in_period(ja.get("expected_start_date"), eff_spec)
			and _user_in_scope(ja_owner, eff_spec)
		):
			buckets["joining_appointments_in_period"].append(
				_serialize_constituent_row(
					wi=wi, lead=lead, plc=plc, eff_ms=eff_ms, spec=eff_spec, attributed_user=ja_owner
				)
			)

	# 6. Actual Placements & Placement Retention Cohort A / B / C / D (`NT16`, `NT17`)
	for plc in placements_by_id.values():
		wi = wis_by_id.get(str(plc.get("work_item") or ""))
		if not wi:
			continue
		lead = leads_by_id.get(str(plc.get("lead") or wi.get("lead") or ""))
		eff_ms = milestone_by_plc.get(str(plc["name"]))
		if not _cycle_matches_dimension_filters(wi, lead, plc, eff_spec):
			continue

		plc_owner = str(plc.get("owner_at_placement") or "")
		cur_wi_owner = str(wi.get("assigned_to") or plc_owner)
		c_bucket = _classify_placement_cohort_bucket(plc, eff_ms, eff_spec.as_of_date)

		# Cohort & new placements in period: uniformly attributed to `owner_at_placement` (`NT17`)!
		if _date_in_period(plc.get("actual_start_date"), eff_spec) and _user_in_scope(plc_owner, eff_spec):
			ser_coh = _serialize_constituent_row(
				wi=wi,
				lead=lead,
				plc=plc,
				eff_ms=eff_ms,
				spec=eff_spec,
				attributed_user=plc_owner,
				cohort_bucket=c_bucket,
			)
			buckets["new_placements_in_period"].append(ser_coh)
			buckets["cohort:N"].append(ser_coh)
			buckets[f"cohort:{c_bucket}"].append(ser_coh)
			if c_bucket in ("A", "B"):
				buckets["cohort:concluded"].append(ser_coh)

		# Point-in-time monitoring queues: attributed to current CareCycle owner
		if _user_in_scope(cur_wi_owner, eff_spec):
			if str(plc.get("employment_status") or "") == "working" and c_bucket in ("C", "D"):
				buckets["monitoring_milestone_now"].append(
					_serialize_constituent_row(
						wi=wi,
						lead=lead,
						plc=plc,
						eff_ms=eff_ms,
						spec=eff_spec,
						attributed_user=cur_wi_owner,
						cohort_bucket=c_bucket,
					)
				)
			if c_bucket == "D":
				buckets["verification_due_now"].append(
					_serialize_constituent_row(
						wi=wi,
						lead=lead,
						plc=plc,
						eff_ms=eff_ms,
						spec=eff_spec,
						attributed_user=cur_wi_owner,
						cohort_bucket="D",
					)
				)
			if str(plc.get("employment_status") or "") == "working" and c_bucket == "A":
				buckets["active_working_gt7d_now"].append(
					_serialize_constituent_row(
						wi=wi,
						lead=lead,
						plc=plc,
						eff_ms=eff_ms,
						spec=eff_spec,
						attributed_user=cur_wi_owner,
						cohort_bucket="A",
					)
				)

		if (
			str(plc.get("closure_type") or "") == "resigned_before_milestone"
			and _date_in_period(plc.get("resigned_date"), eff_spec)
			and _user_in_scope(plc_owner, eff_spec)
		):
			buckets["resigned_before_milestone_in_period"].append(
				_serialize_constituent_row(
					wi=wi,
					lead=lead,
					plc=plc,
					eff_ms=eff_ms,
					spec=eff_spec,
					attributed_user=plc_owner,
					cohort_bucket="B",
				)
			)

	# 7. Effective Milestones confirmed in period (attributed to `credited_owner` — `Plan §9.3, §9.6`)
	for ms in milestones:
		plc = placements_by_id.get(str(ms.get("placement") or ""))
		wi = wis_by_id.get(str(ms.get("work_item") or (plc or {}).get("work_item") or ""))
		if not wi or not plc:
			continue
		lead = leads_by_id.get(str(plc.get("lead") or wi.get("lead") or ""))
		if not _cycle_matches_dimension_filters(wi, lead, plc, eff_spec):
			continue
		cred_owner = str(ms.get("credited_owner") or plc.get("owner_at_placement") or "")
		if _dt_in_period(ms.get("confirmed_at"), eff_spec) and _user_in_scope(cred_owner, eff_spec):
			buckets["milestones_confirmed_in_period"].append(
				_serialize_constituent_row(
					wi=wi,
					lead=lead,
					plc=plc,
					eff_ms=ms,
					spec=eff_spec,
					attributed_user=cred_owner,
					cohort_bucket="A",
				)
			)

	return buckets


def _card_spec(
	key: str,
	label_vi: str,
	value: object,
	*,
	time_mode: str,
	unit: str,
	attribution_rule: str,
) -> dict[str, object]:
	return {
		"metric_key": key,
		"drilldown_key": key,
		"label_vi": label_vi,
		"value": value,
		"time_mode": time_mode,
		"unit": unit,
		"attribution_rule": attribution_rule,
	}


def get_cskh_overview(
	*,
	date_from: str | None = None,
	date_to: str | None = None,
	as_of: str | None = None,
	team: str | None = None,
	staff: str | None = None,
	cycle_source_group: str | None = None,
	source_group: str | None = None,
	initial_source_group: str | None = None,
	campaign: str | None = None,
	referrer: str | None = None,
	receiving_unit: str | None = None,
	receiving_company: str | None = None,
	industrial_zone: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Per-CSKH Marketing Overview (`Plan §9.2-§9.6`, `NT16-NT18`)."""
	spec = build_filter_spec(
		date_from=date_from,
		date_to=date_to,
		as_of=as_of,
		team=team,
		staff=staff,
		cycle_source_group=cycle_source_group,
		source_group=source_group,
		initial_source_group=initial_source_group,
		campaign=campaign,
		referrer=referrer,
		receiving_unit=receiving_unit,
		receiving_company=receiving_company,
		industrial_zone=industrial_zone,
		actor=actor,
	)
	data = _load_marketing_dataset(spec)
	buckets = _collect_metric_constituents(data, spec)

	on_time_rate = _rate_metric(
		len(buckets["tasks_completed_on_time_in_period"]),
		len(buckets["tasks_due_in_period"]),
		is_finalized=True,
	)

	summary_cards = {
		"new_workers_in_period": _card_spec(
			"new_workers_in_period",
			"Hồ sơ mới tiếp nhận trong kỳ",
			len(buckets["new_workers_in_period"]),
			time_mode="in_period",
			unit="worker",
			attribution_rule="cycle_owner",
		),
		"cycles_opened_in_period": _card_spec(
			"cycles_opened_in_period",
			"Đợt chăm sóc mở trong kỳ",
			len(buckets["cycles_opened_in_period"]),
			time_mode="in_period",
			unit="care_cycle",
			attribution_rule="cycle_owner",
		),
		"active_cycles_now": _card_spec(
			"active_cycles_now",
			"Đợt chăm sóc đang mở hiện tại",
			len(buckets["active_cycles_now"]),
			time_mode="point_in_time",
			unit="care_cycle",
			attribution_rule="current_owner",
		),
		"uncontacted_active_cycles_now": _card_spec(
			"uncontacted_active_cycles_now",
			"Đợt đang mở chưa liên hệ",
			len(buckets["uncontacted_active_cycles_now"]),
			time_mode="point_in_time",
			unit="care_cycle",
			attribution_rule="current_owner",
		),
		"distinct_workers_contacted_in_period": _card_spec(
			"distinct_workers_contacted_in_period",
			"Số người được liên hệ trong kỳ",
			len(buckets["distinct_workers_contacted_in_period"]),
			time_mode="in_period",
			unit="worker",
			attribution_rule="performed_by",
		),
		"contact_logs_in_period": _card_spec(
			"contact_logs_in_period",
			"Tổng lượt liên hệ trong kỳ",
			len(buckets["contact_logs_in_period"]),
			time_mode="in_period",
			unit="contact_attempt",
			attribution_rule="performed_by",
		),
		"connected_logs_in_period": _card_spec(
			"connected_logs_in_period",
			"Lượt kết nối thành công trong kỳ",
			len(buckets["connected_logs_in_period"]),
			time_mode="in_period",
			unit="contact_attempt",
			attribution_rule="performed_by",
		),
		"distinct_connected_workers_in_period": _card_spec(
			"distinct_connected_workers_in_period",
			"Số người kết nối thành công trong kỳ",
			len(buckets["distinct_connected_workers_in_period"]),
			time_mode="in_period",
			unit="worker",
			attribution_rule="performed_by",
		),
		"tasks_due_in_period": _card_spec(
			"tasks_due_in_period",
			"Việc đến hạn trong kỳ",
			len(buckets["tasks_due_in_period"]),
			time_mode="in_period",
			unit="task",
			attribution_rule="task_owner",
		),
		"tasks_overdue_now": _card_spec(
			"tasks_overdue_now",
			"Việc đang quá hạn hiện tại",
			len(buckets["tasks_overdue_now"]),
			time_mode="point_in_time",
			unit="task",
			attribution_rule="current_owner",
		),
		"on_time_task_completion_rate": _card_spec(
			"on_time_task_completion_rate",
			"Tỷ lệ xử lý việc đúng hạn",
			on_time_rate,
			time_mode="in_period",
			unit="rate",
			attribution_rule="task_owner",
		),
		"interviews_created_in_period": _card_spec(
			"interviews_created_in_period",
			"Lịch phỏng vấn tạo mới trong kỳ",
			len(buckets["interviews_created_in_period"]),
			time_mode="in_period",
			unit="interview_appointment",
			attribution_rule="owner_user",
		),
		"interviews_scheduled_in_period": _card_spec(
			"interviews_scheduled_in_period",
			"Lịch hẹn phỏng vấn diễn ra trong kỳ",
			len(buckets["interviews_scheduled_in_period"]),
			time_mode="in_period",
			unit="interview_appointment",
			attribution_rule="owner_user",
		),
		"interviews_attended_passed_in_period": _card_spec(
			"interviews_attended_passed_in_period",
			"Phỏng vấn đạt trong kỳ",
			len(buckets["interviews_attended_passed_in_period"]),
			time_mode="in_period",
			unit="interview_appointment",
			attribution_rule="result_owner",
		),
		"interviews_attended_failed_in_period": _card_spec(
			"interviews_attended_failed_in_period",
			"Phỏng vấn trượt trong kỳ",
			len(buckets["interviews_attended_failed_in_period"]),
			time_mode="in_period",
			unit="interview_appointment",
			attribution_rule="result_owner",
		),
		"joining_appointments_in_period": _card_spec(
			"joining_appointments_in_period",
			"Lịch hẹn nhận việc dự kiến trong kỳ",
			len(buckets["joining_appointments_in_period"]),
			time_mode="in_period",
			unit="joining_appointment",
			attribution_rule="owner_user",
		),
		"new_placements_in_period": _card_spec(
			"new_placements_in_period",
			"Nhận việc thực tế mới trong kỳ",
			len(buckets["new_placements_in_period"]),
			time_mode="in_period",
			unit="placement",
			attribution_rule="owner_at_placement",
		),
		"monitoring_milestone_now": _card_spec(
			"monitoring_milestone_now",
			"Đang làm & đang theo dõi mốc >7 ngày",
			len(buckets["monitoring_milestone_now"]),
			time_mode="point_in_time",
			unit="placement",
			attribution_rule="current_owner",
		),
		"verification_due_now": _card_spec(
			"verification_due_now",
			"Đến hạn cần xác minh mốc >=8 ngày",
			len(buckets["verification_due_now"]),
			time_mode="point_in_time",
			unit="placement",
			attribution_rule="current_owner",
		),
		"milestones_confirmed_in_period": _card_spec(
			"milestones_confirmed_in_period",
			"Xác nhận đạt trên 7 ngày (>=8 ngày) trong kỳ",
			len(buckets["milestones_confirmed_in_period"]),
			time_mode="in_period",
			unit="milestone_event",
			attribution_rule="credited_owner",
		),
		"active_working_gt7d_now": _card_spec(
			"active_working_gt7d_now",
			"Đang làm & đã đạt >=8 ngày hiện tại",
			len(buckets["active_working_gt7d_now"]),
			time_mode="point_in_time",
			unit="placement",
			attribution_rule="current_owner",
		),
		"ever_gt7d_historical": _card_spec(
			"ever_gt7d_historical",
			"Lũy kế các đợt đã đạt >=8 ngày",
			len(buckets["ever_gt7d_historical"]),
			time_mode="point_in_time",
			unit="care_cycle",
			attribution_rule="historical",
		),
	}

	total_opened = len(buckets["cycle_conversion:total"])
	placed_cnt = len(buckets["cycle_conversion:placed"])
	gt7d_cnt = len(buckets["cycle_conversion:gt7d"])
	in_prog_cnt = len(buckets["cycle_conversion:in_progress"])
	closed_no_gt7d_cnt = len(buckets["cycle_conversion:closed_without_gt7d"])

	cycle_conversion = {
		"total_cycles_opened": total_opened,
		"placed_count": placed_cnt,
		"cycles_reached_gt7d": gt7d_cnt,
		"still_in_progress_cycles": in_prog_cnt,
		"closed_without_gt7d_cycles": closed_no_gt7d_cnt,
		"cycle_to_placement_rate": _rate_metric(placed_cnt, total_opened, is_finalized=(in_prog_cnt == 0)),
		"conversion_rate": _rate_metric(gt7d_cnt, total_opened, is_finalized=(in_prog_cnt == 0)),
	}

	# Per-CSKH table (`Plan §9.6`)
	staff_candidates: set[str] = set()
	for rows in buckets.values():
		for r in rows:
			u = str(r.get("attributed_user") or "")
			if u and _user_in_scope(u, spec):
				staff_candidates.add(u)
	if spec.staff and _user_in_scope(spec.staff, spec):
		staff_candidates.add(spec.staff)

	user_names: dict[str, str] = data["user_names"]  # type: ignore[assignment]
	per_cskh_rows: list[dict[str, object]] = []
	for u in sorted(staff_candidates):
		u_buckets = _collect_metric_constituents(data, spec, staff_override=u)
		u_opened = len(u_buckets["cycles_opened_in_period"])
		u_plc = len(u_buckets["new_placements_in_period"])
		u_ms = len(u_buckets["milestones_confirmed_in_period"])
		u_coh_a = len(u_buckets["cohort:A"])
		u_coh_b = len(u_buckets["cohort:B"])
		u_coh_c = len(u_buckets["cohort:C"])
		u_coh_d = len(u_buckets["cohort:D"])
		per_cskh_rows.append(
			{
				"staff": u,
				"staff_name": user_names.get(u, u),
				"active_cycles_now": len(u_buckets["active_cycles_now"]),
				"uncontacted_active_cycles_now": len(u_buckets["uncontacted_active_cycles_now"]),
				"tasks_overdue_now": len(u_buckets["tasks_overdue_now"]),
				"cycles_opened_in_period": u_opened,
				"contact_logs_in_period": len(u_buckets["contact_logs_in_period"]),
				"connected_logs_in_period": len(u_buckets["connected_logs_in_period"]),
				"interviews_scheduled_in_period": len(u_buckets["interviews_scheduled_in_period"]),
				"interviews_attended_passed_in_period": len(
					u_buckets["interviews_attended_passed_in_period"]
				),
				"joining_appointments_in_period": len(u_buckets["joining_appointments_in_period"]),
				"new_placements_in_period": u_plc,
				"monitoring_milestone_now": len(u_buckets["monitoring_milestone_now"]),
				"verification_due_now": len(u_buckets["verification_due_now"]),
				"milestones_confirmed_in_period": u_ms,
				"resigned_before_milestone_in_period": len(u_buckets["resigned_before_milestone_in_period"]),
				"cohort_pass_rate_among_concluded": _rate_metric(
					u_coh_a, u_coh_a + u_coh_b, is_finalized=True
				),
				"cohort_full_retention_rate": _rate_metric(
					u_coh_a, u_plc, is_finalized=(u_plc > 0 and u_coh_c == 0 and u_coh_d == 0)
				),
			}
		)

	# By-source breakdown (`Plan §9.5`)
	source_groups: dict[str, dict[str, int]] = {}
	for r in buckets["cycles_opened_in_period"]:
		sg = str(r.get("cycle_source_group") or "other")
		entry = source_groups.setdefault(sg, {"cycles_opened": 0, "placements": 0, "milestones_gt7d": 0})
		entry["cycles_opened"] += 1
	for r in buckets["new_placements_in_period"]:
		sg = str(r.get("cycle_source_group") or "other")
		entry = source_groups.setdefault(sg, {"cycles_opened": 0, "placements": 0, "milestones_gt7d": 0})
		entry["placements"] += 1
		if r.get("cohort_bucket") == "A":
			entry["milestones_gt7d"] += 1
	by_source_rows = [
		{
			"source_group": sg,
			**vals,
			"cycle_to_placement_rate": _rate_metric(vals["placements"], vals["cycles_opened"]),
		}
		for sg, vals in sorted(source_groups.items())
	]

	funnel_steps = [
		{"step": "cycles_opened", "label_vi": "Đợt chăm sóc mở trong kỳ", "count": total_opened},
		{
			"step": "connected_workers",
			"label_vi": "Người kết nối thành công",
			"count": len(buckets["distinct_connected_workers_in_period"]),
		},
		{
			"step": "interviews_passed",
			"label_vi": "Phỏng vấn đạt",
			"count": len(buckets["interviews_attended_passed_in_period"]),
		},
		{
			"step": "joining_appointments",
			"label_vi": "Lịch hẹn nhận việc dự kiến",
			"count": len(buckets["joining_appointments_in_period"]),
		},
		{
			"step": "actual_placements",
			"label_vi": "Nhận việc thực tế",
			"count": len(buckets["new_placements_in_period"]),
		},
		{
			"step": "milestones_gt7d",
			"label_vi": "Đạt trên 7 ngày (>= 8 ngày)",
			"count": len(buckets["milestones_confirmed_in_period"]),
		},
	]

	trend_map: dict[str, dict[str, int]] = {}
	cur_d = spec.date_from
	while cur_d <= spec.date_to:
		trend_map[cur_d.isoformat()] = {
			"contact_logs": 0,
			"connected_logs": 0,
			"placements": 0,
			"milestones_gt7d": 0,
		}
		cur_d += timedelta(days=1)
	for r in buckets["contact_logs_in_period"]:
		dk = str(r.get("occurred_at") or "")[:10]
		if dk in trend_map:
			trend_map[dk]["contact_logs"] += 1
	for r in buckets["connected_logs_in_period"]:
		dk = str(r.get("occurred_at") or "")[:10]
		if dk in trend_map:
			trend_map[dk]["connected_logs"] += 1
	for r in buckets["new_placements_in_period"]:
		dk = str(r.get("actual_start_date") or "")[:10]
		if dk in trend_map:
			trend_map[dk]["placements"] += 1
	for r in buckets["milestones_confirmed_in_period"]:
		dk = str(r.get("milestone_confirmed_at") or "")[:10]
		if dk in trend_map:
			trend_map[dk]["milestones_gt7d"] += 1
	daily_activity_trend = [{"date": k, **v} for k, v in sorted(trend_map.items())]

	return {
		"filter_echo": _filter_echo(spec),
		"actor_scope": spec.role_profile,
		"allow_pii": spec.allow_pii,
		"as_of": spec.as_of_dt.isoformat(sep=" "),
		"summary_cards": summary_cards,
		"cycle_conversion": cycle_conversion,
		"per_cskh_rows": per_cskh_rows,
		"by_source_rows": by_source_rows,
		"funnel_steps": funnel_steps,
		"daily_activity_trend": daily_activity_trend,
	}


def get_placement_cohort_report(
	*,
	date_from: str | None = None,
	date_to: str | None = None,
	as_of: str | None = None,
	team: str | None = None,
	staff: str | None = None,
	cycle_source_group: str | None = None,
	source_group: str | None = None,
	initial_source_group: str | None = None,
	campaign: str | None = None,
	referrer: str | None = None,
	receiving_unit: str | None = None,
	receiving_company: str | None = None,
	industrial_zone: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Placement Retention Cohort `N = A + B + C + D` attributed uniformly to `owner_at_placement` (`Plan §9.4B`, `NT16`, `NT17`)."""
	spec = build_filter_spec(
		date_from=date_from,
		date_to=date_to,
		as_of=as_of,
		team=team,
		staff=staff,
		cycle_source_group=cycle_source_group,
		source_group=source_group,
		initial_source_group=initial_source_group,
		campaign=campaign,
		referrer=referrer,
		receiving_unit=receiving_unit,
		receiving_company=receiving_company,
		industrial_zone=industrial_zone,
		actor=actor,
	)
	data = _load_marketing_dataset(spec)
	buckets = _collect_metric_constituents(data, spec)

	n_cnt = len(buckets["cohort:N"])
	a_cnt = len(buckets["cohort:A"])
	b_cnt = len(buckets["cohort:B"])
	c_cnt = len(buckets["cohort:C"])
	d_cnt = len(buckets["cohort:D"])
	concluded_cnt = a_cnt + b_cnt
	reconciled = (a_cnt + b_cnt + c_cnt + d_cnt) == n_cnt
	is_cohort_finalized = bool(n_cnt > 0 and c_cnt == 0 and d_cnt == 0)

	rates = {
		"concluded_coverage_rate": _rate_metric(concluded_cnt, n_cnt, is_finalized=True),
		"pass_rate_among_concluded": {
			**_rate_metric(a_cnt, concluded_cnt, is_finalized=True),
			"label_vi": "Tỷ lệ đạt trong nhóm đã có kết luận",
			"concluded_count": concluded_cnt,
		},
		"full_cohort_retention_rate": {
			**_rate_metric(
				a_cnt,
				n_cnt,
				is_finalized=is_cohort_finalized,
				provisional_status="provisional_unconcluded",
			),
			"label_vi": "Tỷ lệ giữ chân trên 7 ngày toàn nhóm nhận việc",
			"unconcluded_count": c_cnt + d_cnt,
		},
	}

	staff_set = {
		str(r.get("owner_at_placement") or "") for r in buckets["cohort:N"] if r.get("owner_at_placement")
	}
	if spec.staff and _user_in_scope(spec.staff, spec):
		staff_set.add(spec.staff)
	user_names: dict[str, str] = data["user_names"]  # type: ignore[assignment]

	per_cskh_cohort_rows: list[dict[str, object]] = []
	for u in sorted(staff_set):
		u_rows = [r for r in buckets["cohort:N"] if str(r.get("owner_at_placement") or "") == u]
		un = len(u_rows)
		ua = sum(1 for r in u_rows if r.get("cohort_bucket") == "A")
		ub = sum(1 for r in u_rows if r.get("cohort_bucket") == "B")
		uc = sum(1 for r in u_rows if r.get("cohort_bucket") == "C")
		ud = sum(1 for r in u_rows if r.get("cohort_bucket") == "D")
		u_conc = ua + ub
		u_fin = bool(un > 0 and uc == 0 and ud == 0)
		per_cskh_cohort_rows.append(
			{
				"owner_at_placement": u,
				"staff_name": user_names.get(u, u),
				"N": un,
				"A": ua,
				"B": ub,
				"C": uc,
				"D": ud,
				"concluded_count": u_conc,
				"reconciled": (ua + ub + uc + ud) == un,
				"concluded_coverage_rate": _rate_metric(u_conc, un, is_finalized=True),
				"pass_rate_among_concluded": _rate_metric(ua, u_conc, is_finalized=True),
				"full_cohort_retention_rate": _rate_metric(
					ua, un, is_finalized=u_fin, provisional_status="provisional_unconcluded"
				),
			}
		)

	return {
		"filter_echo": _filter_echo(spec),
		"actor_scope": spec.role_profile,
		"allow_pii": spec.allow_pii,
		"as_of": spec.as_of_dt.isoformat(sep=" "),
		"attribution_rule": "owner_at_placement",
		"cohort_totals": {
			"N": n_cnt,
			"A": a_cnt,
			"B": b_cnt,
			"C": c_cnt,
			"D": d_cnt,
			"concluded_count": concluded_cnt,
			"reconciled": reconciled,
		},
		"rates": rates,
		"per_cskh_cohort_rows": per_cskh_cohort_rows,
	}


def _apply_redacted_search(rows: list[dict[str, object]], search: str | None) -> list[dict[str, object]]:
	"""Apply search strictly AFTER PII redaction (`NT18`) so redacted names/phones can NEVER be probed via search."""
	q = (parse_optional_str(search, "Tham số search không hợp lệ.") or "").strip().lower()
	if not q:
		return rows
	matched: list[dict[str, object]] = []
	for r in rows:
		searchable_tokens = [
			str(r.get("work_item") or ""),
			str(r.get("worker_code") or ""),
			str(r.get("placement") or ""),
			str(r.get("receiving_company") or ""),
			str(r.get("industrial_zone") or ""),
			str(r.get("campaign") or ""),
		]
		if not r.get("pii_redacted"):
			searchable_tokens.extend(
				[
					str(r.get("worker_name") or ""),
					str(r.get("primary_phone") or ""),
					str(r.get("lead") or ""),
				]
			)
		if any(q in tok.lower() for tok in searchable_tokens if tok):
			matched.append(r)
	return matched


def get_marketing_drilldown(
	*,
	metric_key: str,
	staff_row: str | None = None,
	search: str | None = None,
	page: int = 1,
	page_size: int = 20,
	date_from: str | None = None,
	date_to: str | None = None,
	as_of: str | None = None,
	team: str | None = None,
	staff: str | None = None,
	cycle_source_group: str | None = None,
	source_group: str | None = None,
	initial_source_group: str | None = None,
	campaign: str | None = None,
	referrer: str | None = None,
	receiving_unit: str | None = None,
	receiving_company: str | None = None,
	industrial_zone: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Constituent record drilldown matching 1:1 with Overview & Cohort counts (`Plan §9.7`, `NT17`, `NT18`)."""
	mkey = (parse_optional_str(metric_key, "Tham số metric_key không hợp lệ.") or "").strip()
	if not mkey:
		raise InvalidRequest("Tham số metric_key là bắt buộc.")
	page_num, limit, offset = parse_pagination(page, page_size)
	staff_row_val = parse_optional_str(staff_row, "Tham số staff_row không hợp lệ.")

	spec = build_filter_spec(
		date_from=date_from,
		date_to=date_to,
		as_of=as_of,
		team=team,
		staff=staff,
		cycle_source_group=cycle_source_group,
		source_group=source_group,
		initial_source_group=initial_source_group,
		campaign=campaign,
		referrer=referrer,
		receiving_unit=receiving_unit,
		receiving_company=receiving_company,
		industrial_zone=industrial_zone,
		actor=actor,
	)
	data = _load_marketing_dataset(spec)
	buckets = _collect_metric_constituents(data, spec, staff_override=staff_row_val)

	alias_map = {
		"on_time_task_completion_rate": "tasks_completed_on_time_in_period",
		"conversion_rate": "cycle_conversion:gt7d",
	}
	resolved_key = alias_map.get(mkey, mkey)
	if resolved_key not in buckets:
		raise InvalidRequest(f"Mã chỉ số drilldown '{mkey}' không hợp lệ.")

	constituent_rows = _apply_redacted_search(buckets[resolved_key], search)
	total = len(constituent_rows)
	paged = constituent_rows[offset : offset + limit]

	return {
		"metric_key": mkey,
		"staff_row": staff_row_val,
		"filter_echo": _filter_echo(spec),
		"actor_scope": spec.role_profile,
		"allow_pii": spec.allow_pii,
		"total": total,
		"page": page_num,
		"page_size": limit,
		"items": paged,
	}


def _build_xlsx_bytes(sheets: list[tuple[str, list[str], list[list[object]]]]) -> bytes:
	"""Render real `.xlsx` workbook via `openpyxl` (`write_only=True`) with formula neutralization (`NT19`)."""
	import openpyxl
	from openpyxl.cell import WriteOnlyCell

	wb = openpyxl.Workbook(write_only=True)
	for sheet_title, headers, rows in sheets:
		ws = wb.create_sheet(title=str(sheet_title or "Du_Lieu")[:31])
		header_cells = []
		for h in headers:
			c = WriteOnlyCell(ws, value=neutralize_spreadsheet_text(h))
			c.data_type = "s"
			header_cells.append(c)
		ws.append(header_cells)

		for row in rows:
			out_cells = []
			for val in row:
				if val is None:
					c = WriteOnlyCell(ws, value="")
					c.data_type = "s"
				elif isinstance(val, bool):
					c = WriteOnlyCell(ws, value="Có" if val else "Không")
					c.data_type = "s"
				elif isinstance(val, (int, float)):
					c = WriteOnlyCell(ws, value=val)
				else:
					c = WriteOnlyCell(ws, value=neutralize_spreadsheet_text(str(val)))
					c.data_type = "s"
				out_cells.append(c)
			ws.append(out_cells)

	buf = io.BytesIO()
	wb.save(buf)
	return buf.getvalue()


def _save_private_export_xlsx(file_name: str, content: bytes) -> tuple[str, str]:
	"""Persist private `.xlsx` file with `owner='Administrator'` so Frappe File list does not leak across staff."""
	file_url = f"/private/files/{file_name}"
	if hasattr(frappe, "get_site_path"):
		try:
			abs_dir = frappe.get_site_path("private", "files")
			os.makedirs(abs_dir, exist_ok=True)
			with open(os.path.join(abs_dir, file_name), "wb") as fh:
				fh.write(content)
		except Exception:
			pass

	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"file_url": file_url,
			"is_private": 1,
			"content": content,
			"owner": "Administrator",
		}
	)
	file_doc.insert(ignore_permissions=True)
	if frappe.db.has_column("File", "owner"):
		frappe.db.set_value("File", file_doc.name, "owner", "Administrator", update_modified=False)
	return str(file_doc.name), str(getattr(file_doc, "file_url", None) or file_url)


def export_marketing_excel(
	*,
	export_target: str = "overview_per_cskh",
	metric_key: str | None = None,
	staff_row: str | None = None,
	search: str | None = None,
	date_from: str | None = None,
	date_to: str | None = None,
	as_of: str | None = None,
	team: str | None = None,
	staff: str | None = None,
	cycle_source_group: str | None = None,
	source_group: str | None = None,
	initial_source_group: str | None = None,
	campaign: str | None = None,
	referrer: str | None = None,
	receiving_unit: str | None = None,
	receiving_company: str | None = None,
	industrial_zone: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Export `.xlsx` from the exact same filter/RBAC/formula engine & log `CSKH Export Job` (`Plan §8`, `NT19`)."""
	target = (
		(parse_optional_str(export_target, "Tham số export_target không hợp lệ.") or "overview_per_cskh")
		.strip()
		.lower()
	)
	if target not in ("overview_per_cskh", "placement_cohort", "drilldown"):
		raise InvalidRequest(
			"Tham số export_target chỉ chấp nhận overview_per_cskh | placement_cohort | drilldown."
		)

	spec = build_filter_spec(
		date_from=date_from,
		date_to=date_to,
		as_of=as_of,
		team=team,
		staff=staff,
		cycle_source_group=cycle_source_group,
		source_group=source_group,
		initial_source_group=initial_source_group,
		campaign=campaign,
		referrer=referrer,
		receiving_unit=receiving_unit,
		receiving_company=receiving_company,
		industrial_zone=industrial_zone,
		actor=actor,
	)

	sheets: list[tuple[str, list[str], list[list[object]]]] = []
	total_rows = 0
	includes_pii = 0
	report_type_val = "marketing_cskh_overview"

	if target == "overview_per_cskh":
		ov = get_cskh_overview(
			date_from=spec.date_from.isoformat(),
			date_to=spec.date_to.isoformat(),
			as_of=spec.as_of_dt.isoformat(sep=" "),
			team=spec.team,
			staff=spec.staff,
			cycle_source_group=spec.cycle_source_group,
			initial_source_group=spec.initial_source_group,
			campaign=spec.campaign,
			referrer=spec.referrer,
			receiving_unit=spec.receiving_unit,
			receiving_company=spec.receiving_company,
			industrial_zone=spec.industrial_zone,
			actor=spec.actor,
		)
		headers = [
			"Mã nhân viên",
			"Họ tên CSKH",
			"Đợt đang mở (Hiện tại)",
			"Chưa liên hệ (Hiện tại)",
			"Việc quá hạn (Hiện tại)",
			"Đợt mở mới (Trong kỳ)",
			"Lượt liên hệ (Trong kỳ)",
			"Lượt kết nối (Trong kỳ)",
			"Hẹn phỏng vấn (Trong kỳ)",
			"Phỏng vấn đạt (Trong kỳ)",
			"Hẹn nhận việc dự kiến (Trong kỳ)",
			"Nhận việc thực tế mới (Trong kỳ)",
			"Đang theo dõi mốc >7 ngày",
			"Đến hạn cần xác minh >=8 ngày",
			"Xác nhận đạt >=8 ngày (Trong kỳ)",
			"Nghỉ trước mốc (Trong kỳ)",
			"Tỷ lệ đạt trong nhóm có kết luận",
			"Tỷ lệ giữ chân toàn cohort",
		]
		rows = [
			[
				r["staff"],
				r["staff_name"],
				r["active_cycles_now"],
				r["uncontacted_active_cycles_now"],
				r["tasks_overdue_now"],
				r["cycles_opened_in_period"],
				r["contact_logs_in_period"],
				r["connected_logs_in_period"],
				r["interviews_scheduled_in_period"],
				r["interviews_attended_passed_in_period"],
				r["joining_appointments_in_period"],
				r["new_placements_in_period"],
				r["monitoring_milestone_now"],
				r["verification_due_now"],
				r["milestones_confirmed_in_period"],
				r["resigned_before_milestone_in_period"],
				r["cohort_pass_rate_among_concluded"]["display_vi"],
				r["cohort_full_retention_rate"]["display_vi"],
			]
			for r in ov["per_cskh_rows"]  # type: ignore[index]
		]
		sheets.append(("Tong_Quan_CSKH", headers, rows))
		src_headers = [
			"Nhóm nguồn đợt",
			"Đợt mở trong kỳ",
			"Nhận việc thực tế",
			"Đạt >=8 ngày",
			"Tỷ lệ nhận việc/đợt",
		]
		src_rows = [
			[
				s["source_group"],
				s["cycles_opened"],
				s["placements"],
				s["milestones_gt7d"],
				s["cycle_to_placement_rate"]["display_vi"],
			]
			for s in ov["by_source_rows"]  # type: ignore[index]
		]
		sheets.append(("Theo_Nguon", src_headers, src_rows))
		total_rows = len(rows)
	elif target == "placement_cohort":
		report_type_val = "marketing_placement_cohort"
		coh = get_placement_cohort_report(
			date_from=spec.date_from.isoformat(),
			date_to=spec.date_to.isoformat(),
			as_of=spec.as_of_dt.isoformat(sep=" "),
			team=spec.team,
			staff=spec.staff,
			cycle_source_group=spec.cycle_source_group,
			initial_source_group=spec.initial_source_group,
			campaign=spec.campaign,
			referrer=spec.referrer,
			receiving_unit=spec.receiving_unit,
			receiving_company=spec.receiving_company,
			industrial_zone=spec.industrial_zone,
			actor=spec.actor,
		)
		headers = [
			"CSKH lúc nhận việc (owner_at_placement)",
			"Họ tên CSKH",
			"Tổng nhận việc (N)",
			"Nhóm A (Đạt >=8 ngày)",
			"Nhóm B (Nghỉ trước mốc đã chốt)",
			"Nhóm C (Đang làm chưa tới hạn)",
			"Nhóm D (Tới hạn/chưa xác minh)",
			"Đã có kết luận (A+B)",
			"Độ phủ kết luận (A+B)/N",
			"Tỷ lệ đạt nhóm đã kết luận A/(A+B)",
			"Tỷ lệ giữ chân toàn cohort A/N",
		]
		rows = [
			[
				r["owner_at_placement"],
				r["staff_name"],
				r["N"],
				r["A"],
				r["B"],
				r["C"],
				r["D"],
				r["concluded_count"],
				r["concluded_coverage_rate"]["display_vi"],
				r["pass_rate_among_concluded"]["display_vi"],
				r["full_cohort_retention_rate"]["display_vi"],
			]
			for r in coh["per_cskh_cohort_rows"]  # type: ignore[index]
		]
		sheets.append(("Cohort_Giu_Chan_7Ngay", headers, rows))
		total_rows = len(rows)
	else:
		report_type_val = "marketing_drilldown"
		mkey = (parse_optional_str(metric_key, "Tham số metric_key không hợp lệ.") or "").strip()
		if not mkey:
			raise InvalidRequest("Xuất chi tiết (drilldown) bắt buộc truyền tham số metric_key.")
		staff_row_val = parse_optional_str(staff_row, "Tham số staff_row không hợp lệ.")
		data = _load_marketing_dataset(spec)
		buckets = _collect_metric_constituents(data, spec, staff_override=staff_row_val)
		alias_map = {
			"on_time_task_completion_rate": "tasks_completed_on_time_in_period",
			"conversion_rate": "cycle_conversion:gt7d",
		}
		resolved_key = alias_map.get(mkey, mkey)
		if resolved_key not in buckets:
			raise InvalidRequest(f"Mã chỉ số drilldown '{mkey}' không hợp lệ.")
		dd_items = _apply_redacted_search(buckets[resolved_key], search)
		includes_pii = 1 if spec.allow_pii else 0
		headers = [
			"Mã hồ sơ cố định",
			"Mã đợt chăm sóc",
			"Đợt thứ",
			"Họ tên người lao động",
			"Số điện thoại",
			"Nguồn gốc ban đầu",
			"Nguồn đợt hiện tại",
			"CTV giới thiệu",
			"Đơn vị tiếp nhận",
			"Khu công nghiệp",
			"CSKH hiện tại",
			"CSKH lúc nhận việc",
			"Ngày nhận việc thực tế",
			"Số ngày đi làm đã xác nhận",
			"Đạt trên 7 ngày (>=8 ngày)",
			"Nhóm Cohort",
		]
		rows = [
			[
				item["worker_code"],
				item["work_item"],
				item["cycle_number"],
				item["worker_name"] or "",
				item["primary_phone"] or "",
				item["initial_source_group"],
				item["cycle_source_group"],
				item["referrer"],
				item["receiving_company"],
				item["industrial_zone"],
				item["current_owner"],
				item["owner_at_placement"],
				item["actual_start_date"] or "",
				item["confirmed_workdays"],
				item["milestone_achieved"],
				item["cohort_bucket"] or "",
			]
			for item in dd_items
		]
		sheets.append(("Danh_Sach_Chi_Tiet", headers, rows))
		total_rows = len(rows)

	xlsx_bytes = _build_xlsx_bytes(sheets)
	now_ts = now_datetime()
	fname = f"cskh-marketing-{target}-{now_ts.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}.xlsx"
	file_doc_id, file_url = _save_private_export_xlsx(fname, xlsx_bytes)

	scope_type = (
		"employee" if spec.staff else ("team" if spec.team or spec.role_profile == "team" else "company")
	)
	filter_payload = {
		**_filter_echo(spec),
		"export_target": target,
		"metric_key": metric_key,
		"staff_row": staff_row,
		"search": search,
		"actor_role_profile": spec.role_profile,
		"allow_pii": spec.allow_pii,
		"sha256": hashlib.sha256(xlsx_bytes).hexdigest(),
	}

	with authorized_export_write():
		job_doc = frappe.get_doc(
			{
				"doctype": "CSKH Export Job",
				"report_type": report_type_val,
				"period_type": "custom",
				"period_key": f"{spec.date_from.isoformat()}_{spec.date_to.isoformat()}",
				"from_date": spec.date_from,
				"to_date": spec.date_to,
				"scope_type": scope_type,
				"scope_id": spec.staff or spec.team or "",
				"campaign_filter": spec.campaign or "",
				"metric_code": metric_key or target,
				"export_format": "xlsx",
				"includes_pii": includes_pii,
				"requested_by": spec.actor,
				"status": "completed",
				"row_count": total_rows,
				"requested_at": now_ts,
				"completed_at": now_ts,
				"expires_at": now_ts + timedelta(hours=24),
				"file_doc": file_doc_id,
				"file_url": file_url,
				"filter_payload_json": json.dumps(filter_payload, ensure_ascii=False),
			}
		)
		job_doc.insert(ignore_permissions=True)

	return {
		"job_id": str(job_doc.name),
		"export_format": "xlsx",
		"file_name": fname,
		"row_count": total_rows,
		"includes_pii": bool(includes_pii),
		"download_url": f"/api/method/crm_cskh.api.marketing_crm.download_marketing_export?job_id={job_doc.name}",
		"xlsx_bytes_for_internal_use": xlsx_bytes,
	}


def download_marketing_export(*, job_id: str, actor: str | None = None) -> dict[str, object]:
	"""3-stage RBAC verification before serving `.xlsx` bytes (`NT18`, `NT19`)."""
	user, role_profile, allow_pii, allowed_users = _resolve_reporting_actor(actor)
	jid = (parse_optional_str(job_id, "Mã job xuất Excel không hợp lệ.") or "").strip()
	if not jid or not frappe.db.exists("CSKH Export Job", jid):
		if role_profile == "system":
			raise NotFound("Không tìm thấy yêu cầu xuất Excel.")
		raise Forbidden("Bạn không có quyền tải tệp xuất Excel này.")

	job = frappe.db.get_value(
		"CSKH Export Job",
		jid,
		[
			"name",
			"requested_by",
			"status",
			"expires_at",
			"includes_pii",
			"file_doc",
			"file_url",
		],
		as_dict=True,
	)
	if not job or job.get("status") != "completed":
		raise Conflict("Tệp xuất Excel chưa sẵn sàng hoặc đã bị thu hồi.")
	if job.get("expires_at") and get_datetime(job["expires_at"]) < now_datetime():
		raise Forbidden("Liên kết tải tệp xuất Excel đã hết hạn.")

	# Stage 1: BOD 0-PII guard — BOD can NEVER download a job containing PII!
	if not allow_pii and cint(job.get("includes_pii")):
		raise Forbidden("Vai trò Ban Giám đốc (0 PII) không được tải tệp có chứa thông tin cá nhân.")

	# Stage 2: Requester / Team / Admin ownership check
	req_by = str(job.get("requested_by") or "")
	if role_profile == "self" and req_by != user:
		raise Forbidden("Nhân viên CSKH chỉ được tải tệp do chính mình yêu cầu xuất.")
	if role_profile == "team" and allowed_users is not None and req_by not in allowed_users:
		raise Forbidden("Tệp xuất Excel thuộc ngoài phạm vi nhóm quản lý của bạn.")
	if role_profile == "bod" and req_by != user:
		raise Forbidden("Chỉ được tải tệp xuất báo cáo do chính tài khoản của bạn khởi tạo.")

	# Stage 3: Load private File bytes
	content: bytes | None = None
	file_name = f"export-{jid}.xlsx"
	if job.get("file_doc") and frappe.db.exists("File", job["file_doc"]):
		fdoc = frappe.get_doc("File", job["file_doc"])
		file_name = str(getattr(fdoc, "file_name", None) or file_name)
		raw_c = getattr(fdoc, "content", None)
		if isinstance(raw_c, bytes):
			content = raw_c
		elif hasattr(fdoc, "get_content"):
			loaded = fdoc.get_content()
			content = loaded.encode("utf-8") if isinstance(loaded, str) else loaded
	if content is None and hasattr(frappe, "get_site_path") and job.get("file_url"):
		rel = str(job["file_url"]).lstrip("/")
		abs_p = frappe.get_site_path(*rel.split("/"))
		if os.path.isfile(abs_p):
			with open(abs_p, "rb") as fh:
				content = fh.read()
	if content is None:
		raise NotFound("Không tìm thấy dữ liệu tệp xuất trên máy chủ.")

	return {
		"job_id": jid,
		"file_name": file_name,
		"content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
		"content": content,
	}
