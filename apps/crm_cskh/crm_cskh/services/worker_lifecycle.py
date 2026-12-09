"""KCN Worker Profile updates, > 7-Workday (>= 8 confirmed days) Lifecycle, and End-of-Day Acceptance Board.

Implements the locked KCN Marketing workflow:
  * Marketing staff (`assigned_to == actor`) or `CSKH CRM Admin` updates worker screening
    profile fields (`full_name`, `birth_year`, `gender`, `current_area`, `id_card_status`,
    `worker_tags`, `zalo_phone`, `target_factory`, `target_industrial_zone`) directly.
  * Under v6 rules, milestone achievement strictly requires **> 7 workdays (`>= 8` verified
    actual workdays)** via `CSKH Workday Confirmation` / `CSKH Milestone Event` (`7` days is
    NOT achieved). Historical pre-v6 records explicitly marked `legacy_7d_rule = 1` retain
    their legacy 7-day interpretation.
  * End-of-Day Acceptance Board (`get_daily_acceptance_board`) surfaces pending end-of-day
    confirmations for Marketing staff and aggregate/verifiable acceptance tables for Admin/BOD
    (`0 PII` strictly enforced for `CSKH BOD Viewer`).
"""

from __future__ import annotations

import csv
import io
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import cint, get_datetime, getdate, now_datetime

from crm_cskh.api._params import parse_bool, parse_int, parse_optional_str
from crm_cskh.p1_models import OWNED_ACTIVE_WORK_ITEM_STATES
from crm_cskh.p2_permissions import ROLE_ADMIN, ROLE_BOD, _is_staff, _is_system, _roles
from crm_cskh.services import bod_anonymizer, contact_attempt, reporting, runtime_cache
from crm_cskh.services.errors import (
	Conflict,
	Forbidden,
	InvalidRequest,
	NotFound,
	OwnershipChanged,
	WorkItemNotActive,
)
from crm_cskh.services.import_service import looks_like_formula
from crm_cskh.services.sanitizer import sanitize_note_text
from crm_cskh.services.worker_intake import (
	_apply_lead_profile_fields,
	_clean_profile_inputs,
	to_national_phone,
)

WORKER_STAGES = (
	"new_contact",
	"consulting",
	"interview_scheduled",
	"working_care",
	"completed_7_days",
	"dropped_early",
	"stopped",
)

DEFAULT_TARGET_WORKDAYS = 8


def _assert_owner_or_admin_mutation(work_item: str, actor: str | None = None) -> tuple[str, dict]:
	"""Enforce 2-tier mutation rule: ONLY current `assigned_to` (`Sales User`) or `CSKH CRM Admin` / `System Manager`."""
	actor = actor or frappe.session.user
	if not actor or actor == "Guest":
		raise Forbidden("Bạn cần đăng nhập để thực hiện thao tác này.")

	roles = _roles(actor)
	is_admin = _is_system(actor) or ROLE_ADMIN in roles
	if not is_admin and not _is_staff(actor):
		raise Forbidden("Chỉ Nhân viên Marketing phụ trách hoặc Quản trị viên mới được cập nhật kết quả.")

	cols = [
		"name",
		"lead",
		"campaign",
		"status",
		"revision",
		"assigned_to",
		"open_callback_task",
	]
	for opt in (
		"worker_stage",
		"interview_date",
		"onboard_date",
		"workdays_completed",
		"target_workdays",
		"last_workday_logged_on",
		"target_factory",
		"target_industrial_zone",
	):
		if frappe.db.has_column("CSKH Work Item", opt):
			cols.append(opt)

	wi = frappe.db.get_value("CSKH Work Item", work_item, cols, as_dict=True)
	if not wi:
		if is_admin:
			raise NotFound("Không tìm thấy hồ sơ chăm sóc.")
		raise Forbidden("Bạn không có quyền truy cập hồ sơ chăm sóc này.")

	if wi.status not in OWNED_ACTIVE_WORK_ITEM_STATES or not wi.assigned_to:
		if is_admin or wi.get("assigned_to") == actor:
			raise WorkItemNotActive("Hồ sơ chăm sóc đã đóng hoặc thu hồi, không thể cập nhật thêm.")
		raise Forbidden("Bạn không có quyền thao tác trên hồ sơ chăm sóc này.")

	if not is_admin and wi.assigned_to != actor:
		raise OwnershipChanged("Hồ sơ người lao động này không thuộc quyền phụ trách hiện tại của bạn.")

	return actor, wi


def _parse_iso_date(raw_val: str | None, field_label: str) -> date | None:
	cleaned = parse_optional_str(raw_val, f"{field_label} không hợp lệ.")
	if not cleaned:
		return None
	try:
		return date.fromisoformat(cleaned[:10])
	except ValueError as exc:
		raise InvalidRequest(f"{field_label} phải có định dạng YYYY-MM-DD.") from exc


def update_worker_profile(
	*,
	work_item: str | None,
	full_name: str | None = None,
	birth_year=None,
	gender: str | None = None,
	current_area: str | None = None,
	id_card_status: str | None = None,
	worker_tags: str | None = None,
	zalo_phone: str | None = None,
	target_factory: str | None = None,
	target_industrial_zone: str | None = None,
	campaign: str | None = None,
	actor: str | None = None,
) -> dict:
	"""Allow the assigned Marketing staff (or Admin) to update worker KCN screening details inline."""
	wi_id = parse_optional_str(work_item, "Mã hồ sơ chăm sóc không hợp lệ.")
	if not wi_id:
		raise InvalidRequest("Mã hồ sơ chăm sóc (work_item) là bắt buộc.")
	actor, wi = _assert_owner_or_admin_mutation(wi_id, actor=actor)

	cleaned = _clean_profile_inputs(
		full_name=full_name,
		birth_year=birth_year,
		gender=gender,
		current_area=current_area,
		id_card_status=id_card_status,
		worker_tags=worker_tags,
		zalo_phone=zalo_phone,
		target_factory=target_factory,
		target_industrial_zone=target_industrial_zone,
	)

	_apply_lead_profile_fields(wi.lead, cleaned, overwrite_existing=True)

	# Clear empty optional fields if explicitly passed as empty string by user
	explicit_clears: dict = {}
	for param_val, db_col in (
		(gender, "cskh_gender"),
		(current_area, "cskh_current_area"),
		(id_card_status, "cskh_id_card_status"),
		(worker_tags, "cskh_worker_tags"),
		(zalo_phone, "cskh_zalo_phone"),
	):
		if (
			param_val is not None
			and str(param_val).strip() == ""
			and frappe.db.has_column("CRM Lead", db_col)
		):
			explicit_clears[db_col] = None
	if birth_year == "" and frappe.db.has_column("CRM Lead", "cskh_birth_year"):
		explicit_clears["cskh_birth_year"] = None
	if explicit_clears:
		frappe.db.set_value("CRM Lead", wi.lead, explicit_clears, update_modified=True)

	wi_updates: dict = {}
	if target_factory is not None and frappe.db.has_column("CSKH Work Item", "target_factory"):
		wi_updates["target_factory"] = cleaned["target_factory"] or None
	if target_industrial_zone is not None and frappe.db.has_column(
		"CSKH Work Item", "target_industrial_zone"
	):
		wi_updates["target_industrial_zone"] = cleaned["target_industrial_zone"] or None

	camp_val = parse_optional_str(campaign, "Mã đơn hàng KCN không hợp lệ.")
	if camp_val and camp_val != wi.campaign and frappe.db.exists("CSKH Campaign", camp_val):
		camp_row = frappe.db.get_value(
			"CSKH Campaign",
			camp_val,
			[
				c
				for c in ("name", "title", "factory_name", "industrial_zone")
				if frappe.db.has_column("CSKH Campaign", c) or c == "name"
			],
			as_dict=True,
		)
		if camp_row:
			if (
				target_factory is None
				and camp_row.get("factory_name")
				and frappe.db.has_column("CSKH Work Item", "target_factory")
			):
				wi_updates["target_factory"] = camp_row.get("factory_name")
			if (
				target_industrial_zone is None
				and camp_row.get("industrial_zone")
				and frappe.db.has_column("CSKH Work Item", "target_industrial_zone")
			):
				wi_updates["target_industrial_zone"] = camp_row.get("industrial_zone")

	if wi_updates:
		wi_updates["last_activity_by"] = actor
		frappe.db.set_value("CSKH Work Item", wi.name, wi_updates, update_modified=True)
		runtime_cache.bump_cache_domain(runtime_cache.DOMAIN_WORK_ITEM)

	lead_row = (
		frappe.db.get_value(
			"CRM Lead",
			wi.lead,
			["lead_name", "first_name", "mobile_no"],
			as_dict=True,
		)
		or {}
	)
	return {
		"status": "updated",
		"work_item": wi.name,
		"lead": wi.lead,
		"display_name": lead_row.get("lead_name") or lead_row.get("first_name") or wi.lead,
		"national_phone": to_national_phone(lead_row.get("mobile_no")),
		"target_factory": wi_updates.get("target_factory", wi.get("target_factory")) or "",
		"target_industrial_zone": wi_updates.get("target_industrial_zone", wi.get("target_industrial_zone"))
		or "",
	}


def sync_stage_after_attempt_in_tx(
	*,
	work_item: str,
	outcome_code: str,
	should_close: bool,
	now_dt: datetime,
) -> dict:
	"""Keep `CSKH Work Item.worker_stage` consistent when `record_attempt` runs directly.

	Legacy 7-day auto-stamping (`completed_7_days`) is permanently locked (`v6` / `NT13` / `NT14`):
	new milestones ONLY arise from verified `>= 8` actual workdays on `CSKH Workday Confirmation`.
	"""
	if not frappe.db.has_column("CSKH Work Item", "worker_stage"):
		return {}

	code = (outcome_code or "").strip().lower()
	cur = (
		frappe.db.get_value(
			"CSKH Work Item",
			work_item,
			[
				c
				for c in (
					"worker_stage",
					"workdays_completed",
					"target_workdays",
					"interview_date",
					"onboard_date",
					"completed_7d_at",
					"has_gt7d_milestone",
					"legacy_7d_rule",
				)
				if frappe.db.has_column("CSKH Work Item", c)
			],
			as_dict=True,
		)
		or {}
	)

	cur_stage = cur.get("worker_stage") or "new_contact"
	has_gt7d = bool(cint(cur.get("has_gt7d_milestone") or 0))
	is_legacy_7d = bool(cint(cur.get("legacy_7d_rule") or 0))
	updates: dict = {}

	if should_close:
		if has_gt7d or is_legacy_7d:
			updates["worker_stage"] = "completed_7_days"
		elif cur_stage not in ("dropped_early", "resigned_before_milestone", "cycle_closed"):
			updates["worker_stage"] = "stopped"
	elif code in ("interview_no_show", "interview_failed_switch"):
		updates["worker_stage"] = "consulting"
	elif cur_stage == "new_contact":
		updates["worker_stage"] = "consulting"

	if updates:
		frappe.db.set_value("CSKH Work Item", work_item, updates, update_modified=False)
	return updates


def record_worker_progress(
	*,
	work_item: str | None,
	action_type: str | None,
	channel: str = "zalo",
	note: str | None = None,
	interview_date: str | None = None,
	onboard_date: str | None = None,
	workdays_completed=None,
	increment_workday=False,
	target_factory: str | None = None,
	target_industrial_zone: str | None = None,
	followup_due_at: str | None = None,
	dropout_reason: str | None = None,
	close_after_dropout=False,
	idempotency_key: str | None = None,
	actor: str | None = None,
) -> dict:
	"""Locked legacy KCN progress endpoint (`v6` / `2019a3a` remediation).

	- `increment_workday=True` and all 7-day milestone write paths are permanently rejected (`NT13`, `NT14`).
	- Lifecycle events no longer fabricate synthetic `CSKH Contact Attempt` rows (`NT09`).
	"""
	wi_id = parse_optional_str(work_item, "Mã hồ sơ chăm sóc không hợp lệ.")
	if not wi_id:
		raise InvalidRequest("Mã hồ sơ chăm sóc (work_item) là bắt buộc.")
	act_key = (parse_optional_str(action_type, "Loại cập nhật không hợp lệ.") or "").strip().lower()
	if act_key not in (
		"schedule_interview",
		"interview_no_show",
		"switch_factory",
		"onboard",
		"checkin_workday",
		"dropout",
	):
		raise InvalidRequest("Loại cập nhật tiến độ người lao động không hợp lệ.")

	actor, wi = _assert_owner_or_admin_mutation(wi_id, actor=actor)
	if parse_bool(increment_workday, default=False, field="increment_workday"):
		raise InvalidRequest(
			"Cơ chế cộng công tự động (increment_workday) đã ngừng sử dụng theo quy chế mới: "
			"mốc Trên 7 ngày chỉ ghi nhận từ >= 8 ngày đi làm thực tế có căn cứ xác nhận."
		)
	if act_key in ("onboard", "checkin_workday"):
		raise InvalidRequest(
			"Đường ghi tiến độ 7 ngày cũ (onboard / checkin_workday) đã khóa; "
			"vui lòng sử dụng API xác nhận nhận việc thực tế (confirm_actual_placement) "
			"và xác nhận ngày đi làm thực tế >= 8 ngày có căn cứ (record_workday_confirmation)."
		)

	clean_note = sanitize_note_text(parse_optional_str(note, "Ghi chú không hợp lệ."), max_length=2000)
	fac_val = parse_optional_str(target_factory, "Nhà máy không hợp lệ.")
	iz_val = parse_optional_str(target_industrial_zone, "Khu công nghiệp không hợp lệ.")
	now_dt = now_datetime()
	today = getdate(now_dt)
	cur_days = cint(wi.get("workdays_completed") or 0)

	extra_wi_updates: dict = {}
	if fac_val is not None and str(fac_val).strip():
		extra_wi_updates["target_factory"] = str(fac_val).strip()[:140]
	if iz_val is not None and str(iz_val).strip():
		extra_wi_updates["target_industrial_zone"] = str(iz_val).strip()[:140]

	should_close = False
	if act_key == "schedule_interview":
		iv_date = _parse_iso_date(interview_date, "Ngày phỏng vấn") or (today + timedelta(days=1))
		extra_wi_updates["worker_stage"] = "interview_scheduled"
		extra_wi_updates["interview_date"] = iv_date
	elif act_key in ("interview_no_show", "switch_factory"):
		extra_wi_updates["worker_stage"] = "consulting"
	else:
		close_flag = parse_bool(close_after_dropout, default=False, field="close_after_dropout")
		reason_clean = sanitize_note_text(
			parse_optional_str(dropout_reason, "Lý do nghỉ không hợp lệ.") or clean_note,
			max_length=1000,
		)
		if not reason_clean:
			raise InvalidRequest("Vui lòng nhập lý do người lao động nghỉ việc.")
		extra_wi_updates["dropout_reason"] = reason_clean
		extra_wi_updates["worker_stage"] = "stopped" if close_flag else "dropped_early"
		should_close = close_flag
		if should_close:
			prev_lc = getattr(frappe.flags, "cskh_allow_lifecycle_close", False)
			frappe.flags.cskh_allow_lifecycle_close = True
			try:
				contact_attempt.close_work_item(
					work_item=wi.name,
					completion_reason=f"Nghỉ sớm: {reason_clean}",
					close_category="normal",
					idempotency_key=parse_optional_str(idempotency_key, "Khóa idempotency không hợp lệ.")
					or f"wdrop-{frappe.generate_hash(length=12)}",
					actor=actor,
				)
			finally:
				frappe.flags.cskh_allow_lifecycle_close = prev_lc

	valid_wi_updates = {
		col: val for col, val in extra_wi_updates.items() if frappe.db.has_column("CSKH Work Item", col)
	}
	if valid_wi_updates:
		frappe.db.set_value("CSKH Work Item", wi.name, valid_wi_updates, update_modified=True)
		frappe.db.commit()
		runtime_cache.bump_cache_domain(runtime_cache.DOMAIN_WORK_ITEM)

	return {
		"status": "updated",
		"work_item": wi.name,
		"work_item_status": "closed" if should_close else (wi.get("status") or "in_progress"),
		"attempt_count": cint(wi.get("attempt_count") or 0),
		"connected_attempt_count": cint(wi.get("connected_attempt_count") or 0),
		"worker_stage": extra_wi_updates.get("worker_stage") or wi.get("worker_stage") or "consulting",
		"workdays_completed": cur_days,
		"target_workdays": 8,
		"interview_date": str(extra_wi_updates["interview_date"])
		if extra_wi_updates.get("interview_date")
		else (str(wi.get("interview_date")) if wi.get("interview_date") else None),
		"onboard_date": str(wi.get("onboard_date")) if wi.get("onboard_date") else None,
		"completed_7_days": False,
	}


def _day_bounds_in_site_tz(target_date_str: str | None = None) -> tuple[date, datetime, datetime, str]:
	site_tz_name = runtime_cache.get_cached_system_timezone() or "Asia/Ho_Chi_Minh"
	try:
		tz = ZoneInfo(site_tz_name)
	except Exception:
		site_tz_name = "Asia/Ho_Chi_Minh"
		tz = ZoneInfo("Asia/Ho_Chi_Minh")

	if target_date_str:
		d = _parse_iso_date(target_date_str, "Ngày nghiệm thu")
	else:
		now_aware = datetime.now(tz)
		d = now_aware.date()

	assert d is not None
	start_dt = datetime.combine(d, time.min)
	end_dt = datetime.combine(d + timedelta(days=1), time.min)
	return d, start_dt, end_dt, site_tz_name


def _acceptance_sql_clauses(
	*,
	has_gt7d_col: bool,
	has_legacy_7d_col: bool,
	has_placement_tbl: bool,
	has_milestone_tbl: bool,
) -> dict[str, str]:
	"""Build consistent v6 (7d NOT achieved, >=8d achieved) + `legacy_7d_rule` SQL fragments."""
	legacy_expr = "coalesce(wi.legacy_7d_rule, 0) = 1" if has_legacy_7d_col else "0 = 1"
	gt7d_col_expr = "coalesce(wi.has_gt7d_milestone, 0) = 1" if has_gt7d_col else "0 = 1"
	eff_ms_exists = (
		"exists (select 1 from `tabCSKH Milestone Event` me "
		"where me.work_item = wi.name and me.status = 'effective')"
		if has_milestone_tbl
		else "0 = 1"
	)

	if has_milestone_tbl or has_gt7d_col or has_legacy_7d_col:
		achieved_terms = [
			f"({eff_ms_exists})" if has_milestone_tbl else None,
			f"({gt7d_col_expr})" if has_gt7d_col else None,
			f"(({legacy_expr}) and wi.worker_stage = 'completed_7_days')" if has_legacy_7d_col else None,
			"(wi.worker_stage = 'completed_7_days' and coalesce(wi.workdays_completed, 0) >= 8)",
		]
		achieved_sql = "(" + " or ".join(t for t in achieved_terms if t) + ")"
	else:
		achieved_sql = "(wi.worker_stage = 'completed_7_days')"

	at_candidates: list[str] = []
	if has_milestone_tbl:
		at_candidates.append(
			"(select max(me.confirmed_at) from `tabCSKH Milestone Event` me "
			"where me.work_item = wi.name and me.status = 'effective')"
		)
	at_candidates.append("wi.completed_7d_at")
	if has_gt7d_col:
		at_candidates.append(
			"case when coalesce(wi.has_gt7d_milestone, 0) = 1 then wi.modified else null end"
		)
	achieved_at_sql = f"coalesce({', '.join(at_candidates)})"

	not_resigned_plc = (
		" and not exists (select 1 from `tabCSKH Placement` pl_w "
		"where pl_w.work_item = wi.name and pl_w.employment_status = 'resigned')"
		if has_placement_tbl
		else ""
	)
	working_sql = (
		f"(wi.worker_stage in ('working_care', 'working_monitoring') "
		f"and not {achieved_sql}{not_resigned_plc})"
	)

	drop_limit_expr = (
		"case when coalesce(wi.legacy_7d_rule, 0) = 1 then 7 else 8 end" if has_legacy_7d_col else "8"
	)
	plc_resigned_before_sql = (
		"exists (select 1 from `tabCSKH Placement` pl_rb "
		"where pl_rb.work_item = wi.name "
		"and pl_rb.closure_type = 'resigned_before_milestone' "
		"and coalesce(pl_rb.has_effective_milestone, 0) = 0)"
		if has_placement_tbl
		else "0 = 1"
	)
	dropped_active_sql = (
		f"(not {achieved_sql} and ("
		f"wi.worker_stage in ('dropped_early', 'resigned_before_milestone')"
		+ (f" or {plc_resigned_before_sql}" if has_placement_tbl else "")
		+ "))"
	)

	stage_drop_closed = (
		f"(wi.closed_at >= %s and wi.closed_at < %s and ("
		f"(wi.worker_stage in ('dropped_early', 'resigned_before_milestone') "
		f"and coalesce(wi.workdays_completed, 0) < ({drop_limit_expr})) "
		f"or (wi.worker_stage in ('stopped', 'cycle_closed') "
		f"and coalesce(wi.workdays_completed, 0) > 0 "
		f"and coalesce(wi.workdays_completed, 0) < ({drop_limit_expr}))"
		f"))"
	)
	if has_placement_tbl:
		plc_drop_closed = (
			"exists (select 1 from `tabCSKH Placement` pl_dc "
			"where pl_dc.work_item = wi.name "
			"and pl_dc.closure_type = 'resigned_before_milestone' "
			"and coalesce(pl_dc.has_effective_milestone, 0) = 0 "
			"and ((wi.closed_at >= %s and wi.closed_at < %s) "
			"or (pl_dc.resigned_date is not null and pl_dc.resigned_date >= %s and pl_dc.resigned_date <= %s)))"
		)
		dropped_closed_sql = (
			f"(wi.status = 'closed' and not {achieved_sql} and ({stage_drop_closed} or {plc_drop_closed}))"
		)
	else:
		dropped_closed_sql = f"(wi.status = 'closed' and not {achieved_sql} and {stage_drop_closed})"

	ms_owner_sel = (
		"(select me.credited_owner from `tabCSKH Milestone Event` me "
		"where me.work_item = wi.name and me.status = 'effective' "
		"order by me.confirmed_at desc, me.creation desc limit 1)"
		if has_milestone_tbl
		else "null"
	)
	owner_expr = (
		f"coalesce(nullif({ms_owner_sel}, ''), nullif(wi.owner_at_close, ''), nullif(wi.closed_by, ''), wi.assigned_to)"
		if has_milestone_tbl
		else "coalesce(nullif(wi.owner_at_close, ''), nullif(wi.closed_by, ''), wi.assigned_to)"
	)
	per_staff_owner_expr = (
		f"coalesce(nullif({ms_owner_sel}, ''), nullif(wi.assigned_to, ''), nullif(wi.owner_at_close, ''), wi.closed_by)"
		if has_milestone_tbl
		else "coalesce(nullif(wi.assigned_to, ''), nullif(wi.owner_at_close, ''), wi.closed_by)"
	)
	ms_days_sel = (
		"(select max(me.confirmed_days_at_milestone) from `tabCSKH Milestone Event` me "
		"where me.work_item = wi.name and me.status = 'effective')"
		if has_milestone_tbl
		else "null"
	)
	fallback_days_expr = (
		"case when coalesce(wi.legacy_7d_rule, 0) = 1 then 7 else 8 end" if has_legacy_7d_col else "8"
	)
	achieved_days_sel = f"coalesce(nullif(wi.workdays_completed, 0), {ms_days_sel}, {fallback_days_expr})"

	return {
		"achieved_sql": achieved_sql,
		"achieved_at_sql": achieved_at_sql,
		"working_sql": working_sql,
		"dropped_active_sql": dropped_active_sql,
		"dropped_closed_sql": dropped_closed_sql,
		"owner_expr": owner_expr,
		"per_staff_owner_expr": per_staff_owner_expr,
		"achieved_days_sel": achieved_days_sel,
		"legacy_sel": "coalesce(wi.legacy_7d_rule, 0) as legacy_7d_rule"
		if has_legacy_7d_col
		else "0 as legacy_7d_rule",
	}


def get_daily_acceptance_board(
	*,
	target_date: str | None = None,
	date_from: str | None = None,
	date_to: str | None = None,
	campaign: str | None = None,
	actor: str | None = None,
) -> dict:
	"""End-of-Day Acceptance Board & 7-Workday Funnel for Marketing Staff, Admin, and BOD (0-PII)."""
	actor = actor or frappe.session.user
	if not actor or actor == "Guest":
		raise Forbidden("Bạn cần đăng nhập để xem bảng nghiệm thu.")

	roles = _roles(actor)
	is_sys_or_admin = _is_system(actor) or ROLE_ADMIN in roles
	is_manager = "Sales Manager" in roles
	is_staff = _is_staff(actor)
	is_bod_only = (ROLE_BOD in roles) and not is_sys_or_admin and not is_staff and not is_manager
	if not (is_sys_or_admin or is_bod_only or is_staff or is_manager):
		raise Forbidden("Tài khoản không có quyền xem bảng nghiệm thu chăm sóc người lao động.")

	scope = reporting._scope(actor)
	allow_pii = bool(
		(is_sys_or_admin or ((is_staff or is_manager) and not is_bod_only)) and scope.get("pii", True)
	)
	camp_val = parse_optional_str(campaign, "Mã đơn hàng KCN không hợp lệ.")

	day_date, day_start, day_end, site_tz = _day_bounds_in_site_tz(target_date)
	if date_from or date_to:
		p_from = _parse_iso_date(date_from, "Từ ngày") or day_date
		p_to = _parse_iso_date(date_to, "Đến ngày") or day_date
		if p_from > p_to:
			raise InvalidRequest("Từ ngày không được lớn hơn Đến ngày.")
		period_start = datetime.combine(p_from, time.min)
		period_end = datetime.combine(p_to + timedelta(days=1), time.min)
	else:
		p_from = day_date
		p_to = day_date
		period_start = day_start
		period_end = day_end

	has_stage = frappe.db.has_column("CSKH Work Item", "worker_stage")
	if not has_stage:
		return {
			"scope": "all" if (is_sys_or_admin or is_bod_only) else "self",
			"allow_pii": allow_pii,
			"pii_redacted": not allow_pii,
			"date": day_date.isoformat(),
			"period": {"from": p_from.isoformat(), "to": p_to.isoformat()},
			"timezone": site_tz,
			"summary": {},
			"pending_interviews": [],
			"pending_workdays": [],
			"completed_7d_items": [],
			"per_staff": [],
			"as_of": now_datetime(),
		}

	is_global = scope["scope"] in ("system", "all")
	has_gt7d_col = frappe.db.has_column("CSKH Work Item", "has_gt7d_milestone")
	has_legacy_7d_col = frappe.db.has_column("CSKH Work Item", "legacy_7d_rule")
	has_placement_tbl = frappe.db.table_exists("CSKH Placement")
	has_milestone_tbl = frappe.db.table_exists("CSKH Milestone Event")
	sql_parts = _acceptance_sql_clauses(
		has_gt7d_col=has_gt7d_col,
		has_legacy_7d_col=has_legacy_7d_col,
		has_placement_tbl=has_placement_tbl,
		has_milestone_tbl=has_milestone_tbl,
	)
	achieved_sql = sql_parts["achieved_sql"]
	achieved_at_sql = sql_parts["achieved_at_sql"]
	working_sql = sql_parts["working_sql"]
	dropped_active_sql = sql_parts["dropped_active_sql"]
	dropped_closed_sql = sql_parts["dropped_closed_sql"]
	owner_expr = sql_parts["owner_expr"]
	per_staff_owner_expr = sql_parts["per_staff_owner_expr"]
	achieved_days_sel = sql_parts["achieved_days_sel"]
	legacy_sel = sql_parts["legacy_sel"]

	drop_closed_params = (
		(period_start, period_end, period_start, period_end, p_from, p_to)
		if has_placement_tbl
		else (period_start, period_end)
	)

	camp_sql = " and wi.campaign = %s" if camp_val else ""
	camp_params = (camp_val,) if camp_val else ()

	if is_global:
		active_owner_sql = ""
		active_owner_params: tuple = ()
		closed_owner_sql = ""
		closed_owner_params: tuple = ()
	else:
		# Marketing staff strict self scope (covers both closed items and active v6 8d milestones)
		active_owner_sql = " and wi.assigned_to = %s"
		active_owner_params = (actor,)
		closed_owner_sql = f" and {owner_expr} = %s"
		closed_owner_params = (actor,)

	# 1. Aggregate summary across scope
	active_agg = frappe.db.sql(
		f"""
		select
			count(*) as active_total,
			sum(case when coalesce(wi.attempt_count, 0) = 0 then 1 else 0 end) as unattempted,
			sum(case when wi.worker_stage = 'consulting' then 1 else 0 end) as consulting,
			sum(case when wi.worker_stage = 'interview_scheduled' then 1 else 0 end) as interview_scheduled,
			sum(case when wi.worker_stage = 'interview_scheduled' and wi.interview_date <= %s then 1 else 0 end) as interview_due_today,
			sum(case when {working_sql} then 1 else 0 end) as working_1_to_6,
			sum(case when {working_sql} and (wi.last_workday_logged_on is null or wi.last_workday_logged_on < %s) then 1 else 0 end) as workday_unlogged_today,
			sum(case when {dropped_active_sql} then 1 else 0 end) as dropped_active
		from `tabCSKH Work Item` wi
		where wi.status in ('assigned', 'in_progress', 'on_hold'){camp_sql}{active_owner_sql}
		""",
		(day_date, day_date, *camp_params, *active_owner_params),
		as_dict=True,
	)[0]

	period_agg = frappe.db.sql(
		f"""
		select
			sum(case when wi.creation >= %s and wi.creation < %s and wi.source_type = 'self_sourced' then 1 else 0 end) as self_sourced_period,
			sum(case when wi.creation >= %s and wi.creation < %s then 1 else 0 end) as intake_period,
			sum(case when {achieved_at_sql} >= %s and {achieved_at_sql} < %s and {achieved_sql} then 1 else 0 end) as completed_7d_period,
			sum(case when {achieved_at_sql} >= %s and {achieved_at_sql} < %s and {achieved_sql} then 1 else 0 end) as completed_7d_today,
			sum(case when {dropped_closed_sql} then 1 else 0 end) as dropped_closed_period
		from `tabCSKH Work Item` wi
		where 1=1{camp_sql}{closed_owner_sql if not is_global else ""}
		""",
		(
			period_start,
			period_end,
			period_start,
			period_end,
			period_start,
			period_end,
			day_start,
			day_end,
			*drop_closed_params,
			*camp_params,
			*(closed_owner_params if not is_global else ()),
		),
		as_dict=True,
	)[0]
	if not is_global:
		# For staff, `intake_period` / `self_sourced_period` includes both still-active (`assigned_to = actor`) and closed (`owner_at_close = actor`).
		staff_intake_row = frappe.db.sql(
			f"""
			select
				sum(case when wi.source_type = 'self_sourced' then 1 else 0 end) as self_cnt,
				count(*) as total_cnt
			from `tabCSKH Work Item` wi
			where wi.creation >= %s and wi.creation < %s
			  and (wi.assigned_to = %s or coalesce(nullif(wi.owner_at_close, ''), wi.closed_by) = %s){camp_sql}
			""",
			(period_start, period_end, actor, actor, *camp_params),
			as_dict=True,
		)[0]
		period_agg["self_sourced_period"] = int(staff_intake_row.get("self_cnt") or 0)
		period_agg["intake_period"] = int(staff_intake_row.get("total_cnt") or 0)

	summary = {
		"active_protected": int(active_agg.get("active_total") or 0),
		"unattempted": int(active_agg.get("unattempted") or 0),
		"consulting": int(active_agg.get("consulting") or 0),
		"interview_scheduled": int(active_agg.get("interview_scheduled") or 0),
		"interview_due_today": int(active_agg.get("interview_due_today") or 0),
		"working_1_to_6": int(active_agg.get("working_1_to_6") or 0),
		"workday_unlogged_today": int(active_agg.get("workday_unlogged_today") or 0),
		"intake_period": int(period_agg.get("intake_period") or 0),
		"self_sourced_period": int(period_agg.get("self_sourced_period") or 0),
		"completed_7_days_today": int(period_agg.get("completed_7d_today") or 0),
		"completed_7_days_period": int(period_agg.get("completed_7d_period") or 0),
		"dropped_early": int(active_agg.get("dropped_active") or 0)
		+ int(period_agg.get("dropped_closed_period") or 0),
	}

	pending_interviews = []
	pending_workdays = []
	completed_7d_items = []

	if allow_pii:
		iv_rows = frappe.db.sql(
			f"""
			select wi.name as work_item, wi.lead, wi.campaign, wi.assigned_to,
			       wi.target_factory, wi.target_industrial_zone, wi.interview_date,
			       c.title as campaign_title, c.factory_name, c.industrial_zone,
			       l.lead_name, l.first_name, l.mobile_no
			from `tabCSKH Work Item` wi
			inner join `tabCRM Lead` l on l.name = wi.lead
			left join `tabCSKH Campaign` c on c.name = wi.campaign
			where wi.status in ('assigned', 'in_progress', 'on_hold')
			  and wi.worker_stage = 'interview_scheduled'
			  and (wi.interview_date is null or wi.interview_date <= %s){camp_sql}{active_owner_sql}
			order by coalesce(wi.interview_date, %s) asc, wi.modified desc
			limit 50
			""",
			(day_date, *camp_params, *active_owner_params, day_date),
			as_dict=True,
		)
		for r in iv_rows:
			pending_interviews.append(
				{
					"work_item": r.work_item,
					"lead": r.lead,
					"display_name": r.lead_name or r.first_name or r.lead,
					"national_phone": to_national_phone(r.mobile_no),
					"assigned_to": r.assigned_to,
					"factory": r.target_factory or r.factory_name or r.campaign_title or "",
					"industrial_zone": r.target_industrial_zone or r.industrial_zone or "",
					"interview_date": str(r.interview_date) if r.interview_date else day_date.isoformat(),
				}
			)

		wd_rows = frappe.db.sql(
			f"""
			select wi.name as work_item, wi.lead, wi.campaign, wi.assigned_to,
			       wi.target_factory, wi.target_industrial_zone, wi.onboard_date,
			       coalesce(wi.workdays_completed, 0) as workdays_completed,
			       wi.target_workdays, {legacy_sel},
			       wi.last_workday_logged_on,
			       c.title as campaign_title, c.factory_name, c.industrial_zone,
			       l.lead_name, l.first_name, l.mobile_no
			from `tabCSKH Work Item` wi
			inner join `tabCRM Lead` l on l.name = wi.lead
			left join `tabCSKH Campaign` c on c.name = wi.campaign
			where wi.status in ('assigned', 'in_progress', 'on_hold')
			  and {working_sql}{camp_sql}{active_owner_sql}
			order by case when wi.last_workday_logged_on is null or wi.last_workday_logged_on < %s then 0 else 1 end asc,
			         coalesce(wi.workdays_completed, 0) desc, wi.modified desc
			limit 50
			""",
			(*camp_params, *active_owner_params, day_date),
			as_dict=True,
		)
		for r in wd_rows:
			logged_today = bool(r.last_workday_logged_on and getdate(r.last_workday_logged_on) >= day_date)
			is_leg = bool(int(r.get("legacy_7d_rule") or 0))
			eff_target = (
				max(int(r.target_workdays or 7), 1) if is_leg else max(int(r.target_workdays or 8), 8)
			)
			pending_workdays.append(
				{
					"work_item": r.work_item,
					"lead": r.lead,
					"display_name": r.lead_name or r.first_name or r.lead,
					"national_phone": to_national_phone(r.mobile_no),
					"assigned_to": r.assigned_to,
					"factory": r.target_factory or r.factory_name or r.campaign_title or "",
					"industrial_zone": r.target_industrial_zone or r.industrial_zone or "",
					"onboard_date": str(r.onboard_date) if r.onboard_date else "",
					"workdays_completed": int(r.workdays_completed or 0),
					"target_workdays": eff_target,
					"legacy_7d_rule": is_leg,
					"logged_today": logged_today,
				}
			)

		c7_rows = frappe.db.sql(
			f"""
			select wi.name as work_item, wi.lead, wi.campaign,
			       {owner_expr} as owner_user,
			       wi.target_factory, wi.target_industrial_zone, wi.onboard_date,
			       {achieved_days_sel} as workdays_completed,
			       {achieved_at_sql} as completed_7d_at,
			       {legacy_sel},
			       c.title as campaign_title, c.factory_name, c.industrial_zone,
			       l.lead_name, l.first_name, l.mobile_no
			from `tabCSKH Work Item` wi
			inner join `tabCRM Lead` l on l.name = wi.lead
			left join `tabCSKH Campaign` c on c.name = wi.campaign
			where {achieved_sql}
			  and {achieved_at_sql} >= %s and {achieved_at_sql} < %s{camp_sql}{closed_owner_sql}
			order by {achieved_at_sql} desc
			limit 50
			""",
			(period_start, period_end, *camp_params, *closed_owner_params),
			as_dict=True,
		)
		for r in c7_rows:
			is_leg = bool(int(r.get("legacy_7d_rule") or 0))
			completed_7d_items.append(
				{
					"work_item": r.work_item,
					"lead": r.lead,
					"display_name": r.lead_name or r.first_name or r.lead,
					"national_phone": to_national_phone(r.mobile_no),
					"owner_user": r.owner_user,
					"factory": r.target_factory or r.factory_name or r.campaign_title or "",
					"industrial_zone": r.target_industrial_zone or r.industrial_zone or "",
					"onboard_date": str(r.onboard_date) if r.onboard_date else "",
					"workdays_completed": int(
						r.workdays_completed if r.workdays_completed is not None else (7 if is_leg else 8)
					),
					"legacy_7d_rule": is_leg,
					"completed_7d_at": r.completed_7d_at,
				}
			)

	# 2. Per-Marketing-Staff breakdown for Admin / BOD (BOD receives anonymized `CSKH-XXXXXXXX` codes, 0 PII)
	per_staff = []
	if is_global:
		staff_map: dict[str, dict] = {}
		bod_anon = not allow_pii

		def _slot(u: str) -> dict:
			if bod_anon:
				pub_code, pub_label = bod_anonymizer.anonymize_staff_identity(u)
				if pub_code not in staff_map:
					staff_map[pub_code] = {
						"user": pub_code,
						"full_name": pub_label,
						"display_name": pub_label,
						"is_anonymized": True,
						"self_sourced_period": 0,
						"active_protected": 0,
						"connected_active": 0,
						"interview_scheduled": 0,
						"working_1_to_6": 0,
						"completed_7_days_today": 0,
						"completed_7_days_period": 0,
						"dropped_period": 0,
					}
				return staff_map[pub_code]

			if u not in staff_map:
				full_n = frappe.db.get_value("User", u, "full_name") or u
				staff_map[u] = {
					"user": u,
					"full_name": full_n,
					"display_name": full_n,
					"is_anonymized": False,
					"self_sourced_period": 0,
					"active_protected": 0,
					"connected_active": 0,
					"interview_scheduled": 0,
					"working_1_to_6": 0,
					"completed_7_days_today": 0,
					"completed_7_days_period": 0,
					"dropped_period": 0,
				}
			return staff_map[u]

		for r in frappe.db.sql(
			f"""
			select wi.assigned_to as u,
			       count(*) as active_cnt,
			       sum(case when coalesce(wi.connected_attempt_count, 0) > 0 then 1 else 0 end) as conn_cnt,
			       sum(case when wi.worker_stage = 'interview_scheduled' then 1 else 0 end) as iv_cnt,
			       sum(case when {working_sql} then 1 else 0 end) as wk_cnt,
			       sum(case when {dropped_active_sql} then 1 else 0 end) as drop_act_cnt
			from `tabCSKH Work Item` wi
			where wi.status in ('assigned', 'in_progress', 'on_hold')
			  and wi.assigned_to is not null and wi.assigned_to != ''{camp_sql}
			group by wi.assigned_to
			""",
			camp_params,
			as_dict=True,
		):
			s = _slot(r.u)
			s["active_protected"] += int(r.active_cnt or 0)
			s["connected_active"] += int(r.conn_cnt or 0)
			s["interview_scheduled"] += int(r.iv_cnt or 0)
			s["working_1_to_6"] += int(r.wk_cnt or 0)
			s["dropped_period"] += int(r.get("drop_act_cnt") or 0)

		for r in frappe.db.sql(
			f"""
			select
				t.u as u,
				sum(t.is_self) as self_cnt,
				sum(t.is_c7_today) as c7_today,
				sum(t.is_c7_period) as c7_period,
				sum(t.is_drop) as drop_cnt
			from (
				select
					{per_staff_owner_expr} as u,
					case when wi.creation >= %s and wi.creation < %s and wi.source_type = 'self_sourced' then 1 else 0 end as is_self,
					case when {achieved_at_sql} >= %s and {achieved_at_sql} < %s and {achieved_sql} then 1 else 0 end as is_c7_today,
					case when {achieved_at_sql} >= %s and {achieved_at_sql} < %s and {achieved_sql} then 1 else 0 end as is_c7_period,
					case when {dropped_closed_sql} then 1 else 0 end as is_drop
				from `tabCSKH Work Item` wi
				where 1=1{camp_sql}
			) t
			where t.u is not null and t.u != ''
			group by t.u
			""",
			(
				period_start,
				period_end,
				day_start,
				day_end,
				period_start,
				period_end,
				*drop_closed_params,
				*camp_params,
			),
			as_dict=True,
		):
			if not r.u:
				continue
			s = _slot(r.u)
			s["self_sourced_period"] += int(r.self_cnt or 0)
			s["completed_7_days_today"] += int(r.c7_today or 0)
			s["completed_7_days_period"] += int(r.c7_period or 0)
			s["dropped_period"] += int(r.drop_cnt or 0)

		per_staff = sorted(
			staff_map.values(),
			key=lambda item: (
				-item["completed_7_days_period"],
				-item["working_1_to_6"],
				-item["active_protected"],
				item["user"],
			),
		)

	return {
		"scope": "all" if is_global else "self",
		"allow_pii": allow_pii,
		"pii_redacted": not allow_pii,
		"date": day_date.isoformat(),
		"period": {"from": p_from.isoformat(), "to": p_to.isoformat()},
		"timezone": site_tz,
		"summary": summary,
		"pending_interviews": pending_interviews,
		"pending_workdays": pending_workdays,
		"completed_7d_items": completed_7d_items,
		"per_staff": per_staff,
		"as_of": now_datetime(),
	}


def _csv_safe(val) -> str:
	text = "" if val is None else str(val)
	if looks_like_formula(text):
		return "'" + text
	return text


def export_acceptance_csv(
	*,
	date_from: str | None = None,
	date_to: str | None = None,
	campaign: str | None = None,
	actor: str | None = None,
) -> dict:
	"""Generate lightweight, formula-safe CSV export of the End-of-Day & 7-Workday Funnel (replaces heavy PDF)."""
	board = get_daily_acceptance_board(
		date_from=date_from,
		date_to=date_to,
		campaign=campaign,
		actor=actor,
	)
	buf = io.StringIO()
	buf.write("\ufeff")
	writer = csv.writer(buf)

	if not board["allow_pii"]:
		# BOD 0-PII aggregate CSV (shares the exact anonymized `board["per_staff"]` data)
		writer.writerow(
			[
				"Mã nhân sự (ẩn danh)",
				"Nhân sự CSKH",
				"Tự khai thác trong kỳ",
				"Đang bảo hộ chăm sóc",
				"Hẹn phỏng vấn KCN",
				"Đang đi làm (1-7 công)",
				"Đạt mốc > 7 ngày (≥ 8 công) hôm nay",
				"Đạt mốc > 7 ngày (≥ 8 công) trong kỳ",
				"Nghỉ trước mốc > 7 ngày (< 8 công)",
			]
		)
		for row in board["per_staff"]:
			writer.writerow(
				[
					_csv_safe(row["user"]),
					_csv_safe(row.get("display_name") or row["full_name"]),
					row["self_sourced_period"],
					row["active_protected"],
					row["interview_scheduled"],
					row["working_1_to_6"],
					row["completed_7_days_today"],
					row["completed_7_days_period"],
					row["dropped_period"],
				]
			)
	else:
		writer.writerow(
			[
				"Mã hồ sơ",
				"Tên người lao động",
				"Số điện thoại",
				"Nhân viên Marketing",
				"Nhà máy",
				"Khu công nghiệp",
				"Ngày vào xưởng",
				"Số ngày công",
				"Thời điểm đạt mốc > 7 ngày (≥ 8 công)",
			]
		)
		for item in board["completed_7d_items"]:
			writer.writerow(
				[
					_csv_safe(item["work_item"]),
					_csv_safe(item["display_name"]),
					_csv_safe(item["national_phone"]),
					_csv_safe(item["owner_user"]),
					_csv_safe(item["factory"]),
					_csv_safe(item["industrial_zone"]),
					_csv_safe(item["onboard_date"]),
					item["workdays_completed"],
					_csv_safe(item["completed_7d_at"]),
				]
			)

	p = board["period"]
	filename = f"nghiem-thu-7-cong-{p['from']}-{p['to']}.csv"
	return {
		"filename": filename,
		"csv_content": buf.getvalue(),
		"row_count": len(board["per_staff"]) if not board["allow_pii"] else len(board["completed_7d_items"]),
		"allow_pii": board["allow_pii"],
		"pii_redacted": not board["allow_pii"],
	}
