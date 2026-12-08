"""CRM Marketing care-cycle, contact log, transfer, DNC, appointments, placement & >=8-day milestone service.

Implements Plan §3, §4, §5, §7, §10 and Acceptance Criteria NT07-NT15:
- Strict separation between `CSKH Interview Appointment`, `CSKH Joining Appointment`, and actual
  `CSKH Placement` (max 1 actual placement per CareCycle; `owner_at_placement` immutable).
- Point-in-time `CSKH Workday Confirmation` snapshots with `check_date`, `confirmed_days`,
  `employment_status`, `verified_by`, `source_type`, `basis_note`, calendar upper-bound validation,
  and mandatory `correction_reason` + `CSKH Audit Event` when decreasing confirmed days.
- Zero calendar auto-increment (`NT14`).
- `CSKH Milestone Event` (`> 7` workdays = **`>= 8` integer confirmed actual workdays**, `7` days never
  creates a milestone — `NT13`), max 1 effective milestone per placement (`active_placement_lock` unique),
  post-resignation retention (`NT15`), late post-resignation manager verification rule (`§7.3`), and
  audited manager adjustment/void (`NT15`).
- Separate placement & CareCycle instances on rehire or factory transfer with zero day carry-over (`NT12`).
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import date, datetime, timedelta

import frappe
from frappe.utils import add_to_date, cint, get_datetime, getdate, now_datetime

from crm_cskh.api._params import parse_bool, parse_int, parse_optional_str, parse_pagination
from crm_cskh.p1_models import ACTIVE_WORK_ITEM_STATES
from crm_cskh.p1_permissions import ROLE_ADMIN, _is_leader, _is_staff, _is_system, _roles, _team_bounds
from crm_cskh.p2_models import set_lead_dnc_fields
from crm_cskh.services import contact_attempt, followup, lead_sources, ownership
from crm_cskh.services.errors import (
	Conflict,
	DoNotContact,
	Forbidden,
	InvalidFollowupTime,
	InvalidOutcome,
	InvalidRequest,
	NoteRequired,
	NotFound,
	OutcomeNotCompatible,
	OwnershipChanged,
)
from crm_cskh.services.import_service import sanitize_cell
from crm_cskh.services.marketing_import import (
	_get_authorized_team_users,
	_open_care_cycle_in_tx,
	_resolve_or_default_campaign,
	normalize_source_group,
)
from crm_cskh.services.phone_identity import to_national_vn_phone
from crm_cskh.services.sanitizer import sanitize_note_text
from crm_cskh.v6_models import (
	LEGACY_DISABLED_MANUAL_OUTCOME_CODES,
	MIN_MILESTONE_CONFIRMED_WORKDAYS,
	authorized_v6_write,
)

VALID_INTERVIEW_STATUSES = ("pending", "passed", "failed", "no_show", "canceled")
VALID_JOINING_STATUSES = ("pending", "joined", "no_show", "canceled")
VALID_CONFIRMATION_SOURCES = (
	"worker_self_report",
	"coordinator_confirm",
	"factory_attendance_list",
	"manager_audit",
)
_CONFIRMATION_SOURCE_ALIASES = {
	"worker": "worker_self_report",
	"coordinator": "coordinator_confirm",
	"factory_hr": "factory_attendance_list",
	"attendance_sheet": "factory_attendance_list",
}
VALID_TASK_TYPES = (
	"callback",
	"interview_reminder",
	"joining_reminder",
	"post_join_d1",
	"post_join_d3",
	"post_join_d7",
	"milestone_verify",
)


def _actor_and_role(actor: str | None = None, *, allow_bod: bool = False) -> tuple[str, str]:
	user = actor or frappe.session.user
	if not user or user == "Guest":
		raise Forbidden("Yêu cầu đăng nhập.")
	roles = _roles(user)
	if _is_system(user) or ROLE_ADMIN in roles:
		return user, "system"
	if "CSKH BOD Viewer" in roles and not (_is_leader(user) or _is_staff(user)):
		if allow_bod:
			return user, "bod"
		raise Forbidden("Tài khoản Ban Giám đốc chỉ có quyền xem báo cáo tổng hợp.")
	if _is_leader(user):
		if _team_bounds(user) is not None:
			return user, "team"
		return user, "self"
	if _is_staff(user):
		return user, "self"
	raise Forbidden("Tài khoản không có quyền thao tác nghiệp vụ CSKH.")


def _assert_work_item_write_access(
	work_item_id: str, actor: str, role_profile: str, *, lock: bool = True
) -> dict[str, object]:
	sql = "select * from `tabCSKH Work Item` where `name` = %s" + (" for update" if lock else "")
	rows = frappe.db.sql(sql, (work_item_id,), as_dict=True)
	if not rows:
		if role_profile == "system":
			raise NotFound("Không tìm thấy đợt chăm sóc.")
		raise Forbidden("Bạn không có quyền thao tác đợt chăm sóc này.")
	wi = rows[0]
	if role_profile == "system":
		return wi
	if role_profile == "team":
		allowed = _get_authorized_team_users(actor, role_profile) | {actor}
		st = str(wi.get("status") or "")
		if st in ("assigned", "in_progress", "on_hold"):
			if wi.get("assigned_to") in allowed:
				return wi
			raise OwnershipChanged("Đợt chăm sóc nằm ngoài phạm vi nhóm quản lý của bạn.")
		if st == "closed":
			owner_candidate = wi.get("owner_at_close") or wi.get("closed_by")
			if owner_candidate in allowed:
				lead_id = wi.get("lead")
				if lead_id:
					active_rows = frappe.db.sql(
						"""
						select `assigned_to`
						from `tabCSKH Work Item`
						where `lead` = %s and `status` in ('queued', 'assigned', 'in_progress', 'on_hold')
						""",
						(lead_id,),
						as_dict=True,
					)
					if any((r.get("assigned_to") or "") not in allowed for r in (active_rows or [])):
						raise OwnershipChanged("Hồ sơ đã chuyển sang nhóm khác phụ trách.")
				return wi
		if st == "queued" and wi.get("campaign"):
			t_scope = frappe.db.get_value("CSKH Campaign", wi["campaign"], "team_scope")
			bounds = _team_bounds(actor)
			if (
				t_scope
				and bounds
				and frappe.db.sql(
					"select 1 from `tabCRM Sales Hierarchy` where `name` = %s and `lft` >= %s and `rgt` <= %s",
					(t_scope, bounds[0], bounds[1]),
				)
			):
				return wi
		raise OwnershipChanged("Đợt chăm sóc nằm ngoài phạm vi nhóm quản lý của bạn.")
	# role_profile == "self"
	if wi.get("assigned_to") != actor or wi.get("status") not in ("assigned", "in_progress", "on_hold"):
		raise OwnershipChanged("Bạn không phải là nhân viên hiện đang phụ trách đợt chăm sóc này.")
	return wi


def _log_audit_event(
	*,
	entity_type: str,
	entity_name: str,
	event_type: str,
	actor: str,
	reason: str,
	before_obj: object,
	after_obj: object,
	lead: str | None = None,
	work_item: str | None = None,
	placement: str | None = None,
) -> str:
	return str(
		ownership.record_audit_event_in_tx(
			entity_type=entity_type,
			entity_name=entity_name,
			event_type=event_type,
			actor=actor,
			reason=reason,
			before_obj=before_obj,
			after_obj=after_obj,
			lead=lead,
			work_item=work_item,
			placement=placement,
			occurred_at=now_datetime(),
		)
		or ""
	)


def _sync_work_item_next_due_in_tx(work_item_id: str) -> None:
	if (
		not frappe.db.table_exists("CRM Task")
		or not frappe.db.has_column("CRM Task", "cskh_work_item")
		or not frappe.db.has_column("CRM Task", "cskh_is_followup")
	):
		return
	open_tasks = frappe.db.sql(
		"""
		select `name`, `due_date`
		from `tabCRM Task`
		where `cskh_work_item` = %s
		  and coalesce(`cskh_is_followup`, 0) = 1
		  and `status` in ('Backlog', 'Todo', 'In Progress', 'Open')
		order by (`due_date` is null) asc, `due_date` asc, `creation` asc
		""",
		(work_item_id,),
		as_dict=True,
	)
	if open_tasks:
		first = open_tasks[0]
		frappe.db.set_value(
			"CSKH Work Item",
			work_item_id,
			{
				"open_callback_task": first["name"],
				"next_action_due": first["due_date"],
			},
			update_modified=False,
		)
	else:
		frappe.db.set_value(
			"CSKH Work Item",
			work_item_id,
			{"open_callback_task": None, "next_action_due": None},
			update_modified=False,
		)


def _ensure_typed_reminder_task_in_tx(
	*,
	work_item_id: str,
	lead_id: str,
	assignee: str | None,
	task_type: str,
	title: str,
	due_dt: datetime,
	dedup_key: str,
	placement_id: str | None = None,
) -> str | None:
	"""Create a deduplicated `CRM Task` reminder (`cskh_dedup_key` unique) without touching workdays (`NT10`, `NT14`)."""
	if not assignee or not frappe.db.table_exists("CRM Task"):
		return None
	if frappe.db.has_column("CRM Task", "cskh_dedup_key"):
		existing = frappe.db.get_value("CRM Task", {"cskh_dedup_key": dedup_key}, "name")
		if existing:
			return str(existing)

	prev_flag = getattr(frappe.flags, "cskh_in_followup_service", False)
	frappe.flags.cskh_in_followup_service = True
	try:
		payload: dict[str, object] = {
			"doctype": "CRM Task",
			"title": title[:140],
			"status": "Todo",
			"assigned_to": assignee,
			"due_date": due_dt,
			"reference_doctype": "CRM Lead",
			"reference_docname": lead_id,
			"cskh_work_item": work_item_id,
			"cskh_is_followup": 1,
			"cskh_reschedule_count": 0,
			"cskh_task_history_json": json.dumps(
				[{"action": "create", "task_type": task_type, "due_date": str(due_dt)}],
				ensure_ascii=False,
			),
		}
		if frappe.db.has_column("CRM Task", "cskh_task_type"):
			payload["cskh_task_type"] = task_type
		if placement_id and frappe.db.has_column("CRM Task", "cskh_placement"):
			payload["cskh_placement"] = placement_id
		if frappe.db.has_column("CRM Task", "cskh_dedup_key"):
			payload["cskh_dedup_key"] = dedup_key

		doc = frappe.get_doc(payload).insert(ignore_permissions=True)
		followup._ensure_task_todo(doc.name, assignee, title[:140])
		_sync_work_item_next_due_in_tx(work_item_id)
		return str(doc.name)
	finally:
		frappe.flags.cskh_in_followup_service = prev_flag


def _cancel_all_open_cycle_tasks_in_tx(
	work_item_id: str, *, actor: str, reason: str, task_types: tuple[str, ...] | None = None
) -> int:
	if not frappe.db.table_exists("CRM Task"):
		return 0
	type_clause = ""
	params: list[object] = [work_item_id]
	if task_types and frappe.db.has_column("CRM Task", "cskh_task_type"):
		ph = ", ".join(["%s"] * len(task_types))
		type_clause = f" and `cskh_task_type` in ({ph})"
		params.extend(task_types)

	open_rows = frappe.db.sql(
		f"""
		select `name`, `assigned_to`, `cskh_task_history_json`
		from `tabCRM Task`
		where `cskh_work_item` = %s
		  and `status` in ('Backlog', 'Todo', 'In Progress')
		  {type_clause}
		for update
		""",
		tuple(params),
		as_dict=True,
	)
	if not open_rows:
		return 0

	now_dt = now_datetime()
	clean_reason = sanitize_note_text(reason, max_length=500) or "Dừng công việc do kết thúc giai đoạn"
	prev_flag = getattr(frappe.flags, "cskh_in_followup_service", False)
	frappe.flags.cskh_in_followup_service = True
	try:
		for r in open_rows:
			hist = followup._parse_history(r.get("cskh_task_history_json"))
			hist.append({"action": "cancel", "actor": actor, "at": str(now_dt), "reason": clean_reason})
			frappe.db.set_value(
				"CRM Task",
				r["name"],
				{
					"status": "Canceled",
					"cskh_completion_reason": clean_reason,
					"cskh_task_history_json": json.dumps(hist, ensure_ascii=False),
				},
				update_modified=False,
			)
			followup._cancel_task_todos(r["name"], allocated_to=r.get("assigned_to"))
		_sync_work_item_next_due_in_tx(work_item_id)
		return len(open_rows)
	finally:
		frappe.flags.cskh_in_followup_service = prev_flag


# ---------------------------------------------------------------------------
# Catalogs: Referrer (CTV) & Receiving Unit (Nhà máy / KCN)
# ---------------------------------------------------------------------------


def save_referrer(
	*,
	referrer_code: str,
	full_name: str,
	phone: str | None = None,
	status: str = "Active",
	team_scope: str | None = None,
	notes: str | None = None,
	note: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	_user, role_profile = _actor_and_role(actor)
	if role_profile not in ("system", "team"):
		raise Forbidden("Chỉ Quản lý hoặc Quản trị viên mới được cập nhật danh mục CTV.")
	code = str(referrer_code or "").strip().upper()
	if not code or not str(full_name or "").strip():
		raise InvalidRequest("Mã CTV và Họ tên CTV là bắt buộc.")
	if status not in ("Active", "Inactive"):
		raise InvalidRequest("Trạng thái CTV không hợp lệ.")
	from crm_cskh.services.phone_identity import parse_marketing_phone_cell

	norm_p = None
	if phone and str(phone).strip():
		parsed_p = parse_marketing_phone_cell(phone, accept_missing_zero=True)
		if parsed_p["ok"]:
			norm_p = parsed_p["primary_canonical"]
	clean_notes = sanitize_note_text((notes if notes is not None else note) or "", max_length=1000)

	with authorized_v6_write():
		if frappe.db.exists("CSKH Referrer", code):
			doc = frappe.get_doc("CSKH Referrer", code)
			doc.full_name = str(full_name).strip()
			doc.phone = phone or ""
			doc.normalized_phone = norm_p
			doc.status = status
			doc.team_scope = team_scope or None
			doc.notes = clean_notes
			doc.save(ignore_permissions=True)
		else:
			doc = frappe.get_doc(
				{
					"doctype": "CSKH Referrer",
					"referrer_code": code,
					"full_name": str(full_name).strip(),
					"phone": phone or "",
					"normalized_phone": norm_p,
					"status": status,
					"team_scope": team_scope or None,
					"notes": clean_notes,
				}
			).insert(ignore_permissions=True)
	return {
		"referrer_code": doc.referrer_code,
		"full_name": doc.full_name,
		"phone": to_national_vn_phone(doc.get("normalized_phone")) or doc.get("phone"),
		"status": doc.status,
		"team_scope": doc.team_scope,
	}


def list_referrers(
	*,
	status: str | None = "Active",
	search: str | None = None,
	page: int = 1,
	page_size: int = 50,
	actor: str | None = None,
) -> dict[str, object]:
	_user, role_profile = _actor_and_role(actor, allow_bod=True)
	page_num, limit, offset = parse_pagination(page, page_size)
	if not frappe.db.table_exists("CSKH Referrer"):
		return {"items": [], "total": 0, "page": page_num, "page_size": limit}

	clauses: list[str] = ["1=1"]
	params: list[object] = []
	if status and status != "all":
		clauses.append("`status` = %s")
		params.append(status)
	if search and str(search).strip():
		like_q = f"%{str(search).strip().lower()}%"
		if role_profile == "bod":
			clauses.append("lower(coalesce(`referrer_code`, '')) like %s")
			params.append(like_q)
		else:
			clauses.append(
				"(lower(coalesce(`referrer_code`, '')) like %s "
				"or lower(coalesce(`full_name`, '')) like %s "
				"or lower(coalesce(`phone`, '')) like %s)"
			)
			params.extend([like_q, like_q, like_q])

	where_sql = " and ".join(clauses)
	total = cint(
		frappe.db.sql(f"select count(*) from `tabCSKH Referrer` where {where_sql}", tuple(params))[0][0]
	)
	rows = frappe.db.sql(
		f"""
		select `referrer_code`, `full_name`, `phone`, `normalized_phone`, `status`, `team_scope`, `notes`
		from `tabCSKH Referrer`
		where {where_sql}
		order by `referrer_code` asc
		limit %s offset %s
		""",
		(*tuple(params), limit, offset),
		as_dict=True,
	)
	if role_profile == "bod":
		# 0 PII for BOD: expose only anonymous code & operational status
		items = [
			{
				"referrer_code": r.get("referrer_code"),
				"full_name": r.get("referrer_code"),
				"phone": None,
				"normalized_phone": None,
				"status": r.get("status"),
				"team_scope": r.get("team_scope"),
				"notes": None,
				"pii_redacted": True,
			}
			for r in (rows or [])
		]
	else:
		items = list(rows or [])
	return {"items": items, "total": total, "page": page_num, "page_size": limit}


def save_receiving_unit(
	*,
	unit_code: str,
	unit_name: str,
	industrial_zone: str | None = None,
	province_district: str | None = None,
	requires_interview: bool = True,
	milestone_check_offset_days: int = 8,
	care_reminder_offsets_csv: str = "1,3,7",
	workday_rule_note: str | None = None,
	status: str = "Active",
	actor: str | None = None,
) -> dict[str, object]:
	_user, role_profile = _actor_and_role(actor)
	if role_profile not in ("system", "team"):
		raise Forbidden(
			"Chỉ Quản lý hoặc Quản trị viên mới được quản lý danh mục đơn vị tiếp nhận / nhà máy."
		)
	code = str(unit_code or "").strip().upper()
	offset_i = parse_int(
		milestone_check_offset_days,
		default=8,
		minimum=MIN_MILESTONE_CONFIRMED_WORKDAYS,
		maximum=60,
		field="milestone_check_offset_days",
	)
	req_iv = 1 if parse_bool(requires_interview, default=True, field="requires_interview") else 0

	with authorized_v6_write():
		if frappe.db.exists("CSKH Receiving Unit", code):
			doc = frappe.get_doc("CSKH Receiving Unit", code)
			doc.unit_name = str(unit_name or "").strip()
			doc.industrial_zone = str(industrial_zone or "").strip()
			if province_district is not None and hasattr(doc, "province_district"):
				doc.province_district = str(province_district).strip()
			doc.requires_interview = req_iv
			doc.milestone_check_offset_days = offset_i
			doc.care_reminder_offsets_csv = str(care_reminder_offsets_csv or "1,3,7").strip()
			doc.workday_rule_note = sanitize_note_text(workday_rule_note or "", max_length=1000)
			doc.status = status
			doc.save(ignore_permissions=True)
		else:
			payload = {
				"doctype": "CSKH Receiving Unit",
				"unit_code": code,
				"unit_name": str(unit_name or "").strip(),
				"industrial_zone": str(industrial_zone or "").strip(),
				"requires_interview": req_iv,
				"milestone_check_offset_days": offset_i,
				"care_reminder_offsets_csv": str(care_reminder_offsets_csv or "1,3,7").strip(),
				"workday_rule_note": sanitize_note_text(workday_rule_note or "", max_length=1000),
				"status": status,
			}
			if province_district is not None and frappe.db.has_column(
				"CSKH Receiving Unit", "province_district"
			):
				payload["province_district"] = str(province_district).strip()
			doc = frappe.get_doc(payload).insert(ignore_permissions=True)
	return {
		"unit_code": doc.unit_code,
		"unit_name": doc.unit_name,
		"industrial_zone": doc.industrial_zone,
		"requires_interview": bool(cint(doc.requires_interview)),
		"milestone_check_offset_days": cint(doc.milestone_check_offset_days),
		"care_reminder_offsets_csv": doc.care_reminder_offsets_csv,
		"status": doc.status,
	}


def list_receiving_units(
	*,
	status: str | None = "Active",
	search: str | None = None,
	page: int = 1,
	page_size: int = 50,
	actor: str | None = None,
) -> dict[str, object]:
	_actor_and_role(actor, allow_bod=True)
	page_num, limit, offset = parse_pagination(page, page_size)
	if not frappe.db.table_exists("CSKH Receiving Unit"):
		return {"items": [], "total": 0, "page": page_num, "page_size": limit}

	clauses: list[str] = ["1=1"]
	params: list[object] = []
	if status and status != "all":
		clauses.append("`status` = %s")
		params.append(status)
	if search and str(search).strip():
		like_q = f"%{str(search).strip().lower()}%"
		clauses.append(
			"(lower(coalesce(`unit_code`, '')) like %s "
			"or lower(coalesce(`unit_name`, '')) like %s "
			"or lower(coalesce(`industrial_zone`, '')) like %s)"
		)
		params.extend([like_q, like_q, like_q])

	where_sql = " and ".join(clauses)
	total = cint(
		frappe.db.sql(f"select count(*) from `tabCSKH Receiving Unit` where {where_sql}", tuple(params))[0][0]
	)
	rows = frappe.db.sql(
		f"""
		select `unit_code`, `unit_name`, `industrial_zone`, `requires_interview`,
		       `milestone_check_offset_days`, `care_reminder_offsets_csv`, `workday_rule_note`, `status`
		from `tabCSKH Receiving Unit`
		where {where_sql}
		order by `unit_code` asc
		limit %s offset %s
		""",
		(*tuple(params), limit, offset),
		as_dict=True,
	)
	return {"items": list(rows or []), "total": total, "page": page_num, "page_size": limit}


# ---------------------------------------------------------------------------
# Pillar 2: Contact Log, Self-Author Note Edit, Cycle Transfer & DNC Reopen
# ---------------------------------------------------------------------------


def record_contact_log(
	*,
	work_item: str,
	channel: str = "phone_call",
	outcome_code: str,
	occurred_at: str | None = None,
	note: str | None = None,
	next_followup_at: str | None = None,
	next_task_type: str = "callback",
	pause_reason: str | None = None,
	pause_review_date: str | None = None,
	close_cycle: bool = False,
	completion_reason: str | None = None,
	request_id: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Record self-reported contact log preserving both `occurred_at` and `recorded_at`, blocking legacy 7d spoofing."""
	user, role_profile = _actor_and_role(actor)
	code = str(outcome_code or "").strip().lower()
	if code in LEGACY_DISABLED_MANUAL_OUTCOME_CODES:
		raise OutcomeNotCompatible(
			f"Mã '{code}' thuộc sự kiện vòng đời/mốc cũ đã khóa trên nhật ký liên hệ; "
			"vui lòng sử dụng đúng API lịch phỏng vấn, nhận việc thực tế hoặc xác nhận ngày đi làm."
		)

	ch_map = {"call": "phone_call", "phone": "phone_call"}
	eff_channel = ch_map.get(
		str(channel or "phone_call").strip().lower(), str(channel or "phone_call").strip().lower()
	)
	close_b = parse_bool(close_cycle, default=False, field="close_cycle")
	is_dnc_code = code == "do_not_contact"

	_assert_work_item_write_access(work_item, user, role_profile, lock=False)
	has_existing_open_task = bool(
		frappe.db.sql(
			"""
			select 1 from `tabCRM Task`
			where `cskh_work_item` = %s and `status` in ('Backlog', 'Todo', 'In Progress')
			limit 1
			""",
			(work_item,),
		)
	)
	clean_pause_reason = sanitize_note_text(pause_reason or "", max_length=500)
	parsed_pause_date = getdate(pause_review_date) if pause_review_date else None

	# Plan §5.4: Every active CareCycle must have either a next follow-up task or a pause reason + review date!
	if not close_b and not is_dnc_code and not next_followup_at and not has_existing_open_task:
		if not (clean_pause_reason and parsed_pause_date):
			raise InvalidRequest(
				"Đợt chăm sóc đang mở bắt buộc phải có lịch việc tiếp theo (next_followup_at) "
				"hoặc lý do tạm dừng kèm ngày xem xét lại (pause_reason + pause_review_date)."
			)

	prev_backdate_flag = getattr(frappe.flags, "cskh_allow_marketing_backdate", False)
	frappe.flags.cskh_allow_marketing_backdate = True
	try:
		res = contact_attempt.record_attempt(
			work_item=work_item,
			channel=eff_channel,
			outcome_code=code,
			occurred_at=occurred_at,
			note=note,
			followup_due_at=next_followup_at,
			followup_note=note if next_followup_at else None,
			complete_open_followup=True,
			close_work_item=close_b,
			completion_reason=completion_reason,
			idempotency_key=request_id or f"mkt-log:{work_item}:{secrets.token_hex(8)}",
			actor=user,
		)
	finally:
		frappe.flags.cskh_allow_marketing_backdate = prev_backdate_flag

	new_cb_task = res.get("callback_task") or res.get("followup_task")
	if next_followup_at and new_cb_task and frappe.db.has_column("CRM Task", "cskh_task_type"):
		t_type = next_task_type if next_task_type in VALID_TASK_TYPES else "callback"
		frappe.db.set_value("CRM Task", new_cb_task, "cskh_task_type", t_type, update_modified=False)

	if clean_pause_reason and parsed_pause_date and frappe.db.has_column("CSKH Work Item", "pause_reason"):
		frappe.db.set_value(
			"CSKH Work Item",
			work_item,
			{"pause_reason": clean_pause_reason, "pause_review_date": parsed_pause_date},
			update_modified=False,
		)

	att_id = res.get("attempt_id") or res.get("attempt")
	att_meta = {}
	if att_id:
		cols = ["occurred_at", "recorded_at"]
		for c in ("is_backdated", "backdate_minutes"):
			if frappe.db.has_column("CSKH Contact Attempt", c):
				cols.append(c)
		att_meta = frappe.db.get_value("CSKH Contact Attempt", att_id, cols, as_dict=True) or {}

	return {
		**res,
		"occurred_at": str(att_meta.get("occurred_at") or ""),
		"recorded_at": str(att_meta.get("recorded_at") or ""),
		"is_backdated": bool(cint(att_meta.get("is_backdated"))),
		"backdate_minutes": cint(att_meta.get("backdate_minutes")),
	}


def edit_contact_note(
	*,
	attempt_id: str,
	new_note: str,
	reason: str,
	request_id: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Edit/correct a contact log's note with before/after audit without increasing attempt count (`NT09`, `§3.4`)."""
	user, role_profile = _actor_and_role(actor)
	clean_new_note = sanitize_note_text(new_note or "", max_length=4000)
	clean_reason = sanitize_note_text(reason or "", max_length=1000)
	if not clean_reason:
		raise NoteRequired("Đính chính ghi chú liên hệ bắt buộc có lý do.")

	att = frappe.db.get_value(
		"CSKH Contact Attempt",
		attempt_id,
		["name", "work_item", "lead", "performed_by", "note"],
		as_dict=True,
	)
	if not att:
		if role_profile == "system":
			raise NotFound("Không tìm thấy nhật ký liên hệ.")
		raise Forbidden("Bạn không có quyền sửa nhật ký liên hệ này.")

	if role_profile == "self" and att["performed_by"] != user:
		raise Forbidden("Nhân viên CSKH không được sửa ghi chú lịch sử của người khác.")
	if role_profile == "team":
		_assert_work_item_write_access(att["work_item"], user, role_profile, lock=False)

	from crm_cskh.services import correction

	idem = request_id or (
		f"note-edit:{attempt_id}:{hashlib.sha256((clean_new_note + clean_reason).encode('utf-8')).hexdigest()[:12]}"
	)

	if role_profile in ("system", "team"):
		corr_res = correction.request_correction(
			attempt=attempt_id,
			action="correct",
			corrected_fields={"note": clean_new_note},
			reason=clean_reason,
			auto_approve=True,
			idempotency_key=idem,
			actor=user,
		)
	else:
		# Author editing ONLY their own note: create & approve audited overlay without incrementing attempt_count (`NT09`)
		corr_res = correction.request_correction(
			attempt=attempt_id,
			action="correct",
			corrected_fields={"note": clean_new_note},
			reason=clean_reason,
			auto_approve=False,
			idempotency_key=idem,
			actor=user,
		)
		corr_name = corr_res.get("correction_id") or corr_res.get("correction") or corr_res.get("name")
		if corr_name and corr_res.get("status") == "pending":
			now_dt = now_datetime()
			prev_cf = getattr(frappe.flags, "cskh_in_correction_service", False)
			frappe.flags.cskh_in_correction_service = True
			try:
				frappe.db.set_value(
					"CSKH Attempt Correction",
					corr_name,
					{
						"status": "approved",
						"reviewed_by": user,
						"reviewed_at": now_dt,
						"review_note": "Tác giả tự đính chính ghi chú có lưu dấu vết trước/sau",
					},
					update_modified=False,
				)
			finally:
				frappe.flags.cskh_in_correction_service = prev_cf
			corr_res["status"] = "approved"

	_log_audit_event(
		entity_type="CSKH Contact Attempt",
		entity_name=attempt_id,
		lead=att["lead"],
		work_item=att["work_item"],
		event_type="contact_note_amended",
		actor=user,
		reason=clean_reason,
		before_obj={"note": att.get("note")},
		after_obj={"note": clean_new_note},
	)
	wi_cnt = cint(frappe.db.get_value("CSKH Work Item", att["work_item"], "attempt_count"))
	return {
		"attempt_id": attempt_id,
		"work_item": att["work_item"],
		"status": "approved",
		"effective_note": clean_new_note,
		"work_item_attempt_count": wi_cnt,
		"correction": corr_res.get("correction") or corr_res.get("name"),
	}


def transfer_care_cycle(
	*,
	work_item: str,
	to_user: str,
	reason: str,
	request_id: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Transfer CareCycle owner (`Sales Manager` per CRM Sales Hierarchy / `Admin` system-wide)."""
	user = actor or frappe.session.user
	if not user or user == "Guest":
		raise Forbidden("Yêu cầu đăng nhập.")
	is_admin = ownership.is_admin_actor(user)
	mgr_bounds: list[tuple[int, int]] = []
	allowed_all: set[str] = set()
	allowed_enabled: set[str] = set()
	if not is_admin:
		if not _is_leader(user):
			raise Forbidden("Chỉ Quản lý hoặc Quản trị viên mới được chuyển người phụ trách hồ sơ.")
		mgr_bounds, allowed_all = ownership.get_manager_hierarchy_users(user, enabled_only=False)
		_, allowed_enabled = ownership.get_manager_hierarchy_users(user, enabled_only=True)
		if not mgr_bounds:
			raise Forbidden(
				"Tài khoản Quản lý chưa được gán vào cây CRM Sales Hierarchy nên không thể chuyển phụ trách."
			)

	target = str(to_user or "").strip()
	clean_reason = sanitize_note_text(reason or "", max_length=1000)
	if len(clean_reason) < 3:
		raise NoteRequired("Chuyển người phụ trách bắt buộc có lý do.")
	if not target or not frappe.db.get_value("User", target, "enabled"):
		raise InvalidRequest("Người nhận bàn giao phải là tài khoản nhân viên đang hoạt động.")
	if "Sales User" not in _roles(target):
		raise InvalidRequest("Người nhận bàn giao phải có vai trò Nhân viên CSKH (Sales User).")

	rows = frappe.db.sql(
		"select * from `tabCSKH Work Item` where `name` = %s for update",
		(work_item,),
		as_dict=True,
	)
	if not rows:
		if is_admin:
			raise NotFound("Không tìm thấy đợt chăm sóc.")
		raise Forbidden("Đợt chăm sóc nằm ngoài phạm vi cây CRM Sales Hierarchy của bạn.")
	wi = rows[0]

	st = str(wi.get("status") or "")
	if st not in ACTIVE_WORK_ITEM_STATES:
		if not is_admin:
			scope_owner = wi.get("assigned_to") or wi.get("owner_at_close") or wi.get("closed_by")
			if not scope_owner or scope_owner not in allowed_all:
				raise Forbidden("Đợt chăm sóc nằm ngoài phạm vi cây CRM Sales Hierarchy của bạn.")
		raise Conflict("Chỉ được chuyển người phụ trách đối với đợt chăm sóc đang mở.")

	is_assign_from_pool = st == "queued" or not wi.get("assigned_to")
	if is_assign_from_pool and not is_admin:
		raise Forbidden("Chỉ Quản trị viên (Admin) mới được phép phân công mới (assign) hồ sơ từ kho chờ.")

	if not is_admin:
		scope_owner = wi.get("assigned_to")
		if not scope_owner or scope_owner not in allowed_all:
			raise Forbidden("Đợt chăm sóc nằm ngoài phạm vi cây CRM Sales Hierarchy của bạn.")
		if target not in allowed_enabled:
			raise Forbidden("Người nhận bàn giao nằm ngoài phạm vi cây CRM Sales Hierarchy của bạn.")
		if wi.get("campaign"):
			t_scope = frappe.db.get_value("CSKH Campaign", wi["campaign"], "team_scope")
			if t_scope:
				from crm_cskh.services import eligibility

				allowed_camp_users, _ = eligibility.campaign_team_scope_members(t_scope)
				if allowed_camp_users is not None and (
					scope_owner not in allowed_camp_users or target not in allowed_camp_users
				):
					raise Forbidden(
						"Đợt chăm sóc hoặc người nhận bàn giao nằm ngoài phạm vi team_scope của chiến dịch."
					)

	if frappe.db.has_column("CRM Lead", "cskh_do_not_contact") and cint(
		frappe.db.get_value("CRM Lead", wi["lead"], "cskh_do_not_contact")
	):
		raise DoNotContact(
			"Khách hàng đang ở trạng thái ngừng liên hệ (DNC); không được chuyển giao chăm sóc."
		)

	if wi.get("campaign"):
		camp_status = frappe.db.get_value("CSKH Campaign", wi["campaign"], "status")
		if not camp_status:
			raise NotFound("Không tìm thấy chiến dịch chăm sóc.")
		if camp_status == "Closed":
			raise Conflict("Chiến dịch đã đóng (Closed); không được chuyển giao chăm sóc.", code="CONFLICT")

	old_owner = wi.get("assigned_to")
	if old_owner == target:
		return {
			"work_item": work_item,
			"from_user": old_owner,
			"to_user": target,
			"transferred_open_tasks_count": 0,
			"transferred_pending_interviews": [],
			"transferred_pending_joinings": [],
			"idempotent_replay": True,
		}

	if is_assign_from_pool:
		if wi.get("campaign"):
			from crm_cskh.p1_models import assert_campaign_allows_new_cycle

			assert_campaign_allows_new_cycle(wi["campaign"])
		claim = frappe.db.get_value(
			"CSKH Active Claim",
			{"lead": wi["lead"]},
			["work_item", "campaign"],
			as_dict=True,
		)
		if claim and claim.work_item != work_item:
			raise Conflict(
				"Khách hàng hiện đang có Active Claim ở một chiến dịch/Work Item khác.",
				code="ALREADY_ASSIGNED",
				details={"campaign": claim.campaign, "work_item": claim.work_item},
			)
		other_owned = frappe.db.get_value(
			"CSKH Work Item",
			{
				"lead": wi["lead"],
				"status": ["in", ["assigned", "in_progress", "on_hold"]],
				"name": ["!=", work_item],
			},
			["name", "campaign"],
			as_dict=True,
		)
		if other_owned:
			raise Conflict(
				"Khách hàng hiện đang được chăm sóc ở một Work Item khác.",
				code="ALREADY_ASSIGNED",
				details={"campaign": other_owned.campaign, "work_item": other_owned.name},
			)

	if wi.get("campaign"):
		target = ownership._require_campaign_target_eligibility(wi["campaign"], target)

	now_dt = now_datetime()
	ev_id = request_id or f"mkt-xfer:{work_item}:{target}:{secrets.token_hex(6)}"
	if ownership._find_history_event(ev_id):
		return {
			"work_item": work_item,
			"from_user": old_owner,
			"to_user": target,
			"transferred_open_tasks_count": 0,
			"transferred_pending_interviews": [],
			"transferred_pending_joinings": [],
			"idempotent_replay": True,
		}

	closed_ev = ownership._close_open_interval(work_item, now_dt)
	new_hist = ownership._insert_history(
		{
			"doctype": "CSKH Assignment History",
			"work_item": work_item,
			"action": "reassign" if old_owner else "assign",
			"from_user": old_owner,
			"to_user": target,
			"actor": user,
			"event_at": now_dt,
			"reason": ownership.public_history_reason("reassign" if old_owner else "assign"),
			"private_reason": clean_reason,
			"ownership_start": now_dt,
			"ownership_end": None,
			"event_id": ev_id,
		}
	)

	new_status = "assigned" if is_assign_from_pool else wi["status"]
	wi_set_fields: dict[str, object] = {
		"status": new_status,
		"assigned_to": target,
		"assigned_at": wi.get("assigned_at") or now_dt,
		"last_transfer_at": now_dt,
		"revision": cint(wi.get("revision") or 1) + 1,
	}
	if frappe.db.has_column("CSKH Work Item", "active_lead_lock"):
		wi_set_fields["active_lead_lock"] = wi["lead"]
	frappe.db.set_value(
		"CSKH Work Item",
		work_item,
		wi_set_fields,
		update_modified=True,
	)
	if (
		is_assign_from_pool
		and wi.get("campaign")
		and not frappe.db.exists("CSKH Active Claim", {"lead": wi["lead"]})
	):
		frappe.get_doc(
			{
				"doctype": "CSKH Active Claim",
				"lead": wi["lead"],
				"campaign": wi["campaign"],
				"work_item": work_item,
			}
		).insert(ignore_permissions=True)

	# Transfer ALL open CRM Tasks & pending appointments while keeping historical authors & outcomes immutable (`F-NT22-PREP-02`).
	transferred_tasks = followup.reassign_all_open_followups_in_tx(
		work_item=work_item,
		lead=wi["lead"],
		from_user=old_owner,
		to_user=target,
		actor=user,
		reason=clean_reason,
		now=now_dt,
	)
	_sync_work_item_next_due_in_tx(work_item)
	open_fu_task = followup.get_open_followup_projection_in_tx(work_item)[0]
	appt_res = ownership.transfer_pending_appointments_in_tx(work_item, target)

	if frappe.db.table_exists("CSKH SLA Obligation"):
		from crm_cskh.services import sla_engine

		if old_owner:
			sla_engine.on_interval_transferred_in_tx(
				work_item=work_item,
				lead=wi["lead"],
				campaign=wi.get("campaign"),
				old_interval_event=closed_ev.name if closed_ev else None,
				new_interval_event=new_hist.name,
				from_user=old_owner,
				to_user=target,
				transferred_at=now_dt,
				actor=user,
				transferred_task=open_fu_task,
			)
		else:
			sla_engine.on_interval_opened_in_tx(
				work_item=work_item,
				lead=wi["lead"],
				campaign=wi.get("campaign"),
				interval_event=new_hist.name,
				owner_user=target,
				started_at=now_dt,
				actor=user,
			)

	ownership._sync_lead_owner(wi["lead"], target)
	ownership._cancel_stale_lead_todos(wi["lead"], keep_user=target)
	ownership._sync_docshares(wi["lead"], [target])
	if not ownership._todo_for(wi["lead"], target):
		ownership._create_todo(wi["lead"], target, f"CSKH assignment ({work_item})")
	# Cancelling the old ToDo clears `lead_owner` upstream; re-assert it.
	ownership._sync_lead_owner(wi["lead"], target)
	ownership._assert_final_owner(wi["lead"], target)

	audit_event_id = _log_audit_event(
		entity_type="CSKH Work Item",
		entity_name=work_item,
		lead=wi["lead"],
		work_item=work_item,
		event_type="owner_changed",
		actor=user,
		reason=clean_reason,
		before_obj={"assigned_to": old_owner},
		after_obj={
			"assigned_to": target,
			"transferred_open_tasks": transferred_tasks,
			"transferred_pending_interviews": appt_res["interviews"],
			"transferred_pending_joinings": appt_res["joinings"],
		},
	)
	return {
		"work_item": work_item,
		"lead": wi["lead"],
		"from_user": old_owner,
		"to_user": target,
		"transferred_open_tasks_count": len(transferred_tasks),
		"reassigned_open_tasks_count": len(transferred_tasks),
		"transferred_open_tasks": transferred_tasks,
		"transferred_pending_interviews": appt_res["interviews"],
		"transferred_pending_joinings": appt_res["joinings"],
		"audit_event": audit_event_id,
		"idempotent_replay": False,
	}


def reopen_dnc_worker(
	*,
	lead: str,
	reason: str,
	new_basis: str,
	open_new_cycle: bool = False,
	campaign: str | None = None,
	assigned_to: str | None = None,
	source_group: str | None = "resigned_recare",
	source_detail: str | None = None,
	lead_source: str | None = None,
	request_id: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Authorized Manager/Admin DNC reopen requiring explicit `reason` + `new_basis` with before/after audit (`NT10`, `§5.4`)."""
	user, role_profile = _actor_and_role(actor)
	if role_profile not in ("system", "team"):
		raise Forbidden("Chỉ Quản lý hoặc Quản trị viên mới được mở khóa hồ sơ ngừng liên hệ (DNC).")
	clean_reason = sanitize_note_text(reason or "", max_length=1000)
	clean_basis = sanitize_note_text(new_basis or "", max_length=1000)
	if len(clean_reason) < 5 or len(clean_basis) < 5:
		raise NoteRequired(
			"Mở lại hồ sơ ngừng liên hệ bắt buộc có đủ Lý do và Căn cứ mới (ví dụ NLĐ chủ động đăng ký lại)."
		)

	if not frappe.db.exists("CRM Lead", lead):
		raise NotFound("Không tìm thấy hồ sơ người lao động.")
	before_row = (
		frappe.db.get_value(
			"CRM Lead",
			lead,
			["cskh_do_not_contact", "cskh_dnc_reason", "cskh_dnc_at"],
			as_dict=True,
		)
		or {}
	)

	set_lead_dnc_fields(
		lead,
		{
			"cskh_do_not_contact": 0,
			"cskh_dnc_reason": f"[Đã mở lại bởi {user}] Lý do: {clean_reason} | Căn cứ: {clean_basis}",
			"cskh_dnc_at": None,
		},
		update_modified=True,
	)
	if frappe.db.has_column("CRM Lead", "cskh_lifecycle_state"):
		frappe.db.set_value("CRM Lead", lead, "cskh_lifecycle_state", "idle_pool", update_modified=False)

	new_wi: str | None = None
	if parse_bool(open_new_cycle, default=False, field="open_new_cycle"):
		if assigned_to and role_profile == "team":
			allowed_u = _get_authorized_team_users(user, role_profile) | {user}
			if assigned_to not in allowed_u:
				raise Forbidden("Người nhận phụ trách nằm ngoài phạm vi nhóm quản lý.")
		dnc_binding = lead_sources.resolve_source_binding(
			raw_source_group=source_group,
			raw_source_detail=(source_detail or lead_source),
			default_group="resigned_recare",
			fallback_detail_if_empty="resigned_recare",
			strict_group=False,
		)
		camp_id = _resolve_or_default_campaign(
			campaign, "explicit_user" if assigned_to else "unassigned_pool"
		)
		new_wi = _open_care_cycle_in_tx(
			lead_id=lead,
			campaign_id=camp_id,
			source_group=str(dnc_binding["source_group"]),
			source_type="company_assigned",
			acquisition_channel=str(dnc_binding["source_detail"] or dnc_binding["source_group"]),
			referrer=None,
			import_batch=None,
			assignee=assigned_to,
			actor=user,
			reopen_reason_type="dnc_reopen",
			request_id=request_id,
		)

	_log_audit_event(
		entity_type="CRM Lead",
		entity_name=lead,
		lead=lead,
		work_item=new_wi,
		event_type="dnc_reopened",
		actor=user,
		reason=f"{clean_reason} | Căn cứ mới: {clean_basis}",
		before_obj=before_row,
		after_obj={"cskh_do_not_contact": 0, "opened_work_item": new_wi},
	)
	return {"lead": lead, "do_not_contact": 0, "opened_work_item": new_wi, "new_work_item": new_wi}


# ---------------------------------------------------------------------------
# Pillar 3: Interview -> Joining Appointment -> Placement -> Workdays -> >=8d Milestone
# ---------------------------------------------------------------------------


def schedule_interview(
	*,
	work_item: str,
	scheduled_at: str,
	receiving_company: str | None = None,
	receiving_unit: str | None = None,
	industrial_zone: str | None = None,
	location: str | None = None,
	idempotency_key: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	user, role_profile = _actor_and_role(actor)
	wi = _assert_work_item_write_access(work_item, user, role_profile, lock=True)
	if wi["status"] not in ("assigned", "in_progress", "on_hold"):
		raise Conflict("Chỉ đặt lịch phỏng vấn cho đợt chăm sóc đang mở.")

	sched_dt = get_datetime(scheduled_at)
	if sched_dt is None:
		raise InvalidRequest("Thời gian hẹn phỏng vấn (scheduled_at) không hợp lệ.")

	unit_row = None
	if receiving_unit and frappe.db.exists("CSKH Receiving Unit", receiving_unit):
		unit_row = frappe.db.get_value(
			"CSKH Receiving Unit", receiving_unit, ["unit_name", "industrial_zone"], as_dict=True
		)
	comp_name = str(
		receiving_company or (unit_row or {}).get("unit_name") or wi.get("target_factory") or ""
	).strip()
	if not comp_name:
		raise InvalidRequest("Bắt buộc chọn đơn vị tiếp nhận / nhà máy khi đặt lịch phỏng vấn.")
	iz_name = str(
		industrial_zone or (unit_row or {}).get("industrial_zone") or wi.get("target_industrial_zone") or ""
	).strip()
	idem = str(idempotency_key or "").strip() or f"iv:{work_item}:{sched_dt.isoformat()}:{comp_name}"

	existing = frappe.db.get_value(
		"CSKH Interview Appointment",
		{"work_item": work_item, "idempotency_key": idem},
		["name", "status", "scheduled_at", "reschedule_count"],
		as_dict=True,
	)
	if existing:
		return {
			"appointment_id": existing["name"],
			"work_item": work_item,
			"status": existing["status"],
			"scheduled_at": str(existing["scheduled_at"]),
			"reschedule_count": cint(existing["reschedule_count"]),
			"idempotent_replay": True,
		}

	owner_u = wi.get("assigned_to") or user
	with authorized_v6_write():
		doc = frappe.get_doc(
			{
				"doctype": "CSKH Interview Appointment",
				"work_item": work_item,
				"lead": wi["lead"],
				"campaign": wi.get("campaign"),
				"receiving_unit": receiving_unit if unit_row else None,
				"receiving_company": comp_name,
				"industrial_zone": iz_name,
				"location": str(location or "").strip(),
				"scheduled_at": sched_dt,
				"status": "pending",
				"owner_user": owner_u,
				"reschedule_count": 0,
				"reschedule_history_json": "[]",
				"idempotency_key": idem,
			}
		).insert(ignore_permissions=True)

	frappe.db.set_value(
		"CSKH Work Item",
		work_item,
		{
			"status": "in_progress" if wi["status"] == "assigned" else wi["status"],
			"worker_stage": "interview_scheduled",
			"interview_date": getdate(sched_dt),
			"target_factory": comp_name,
			"target_industrial_zone": iz_name,
		},
		update_modified=True,
	)
	_ensure_typed_reminder_task_in_tx(
		work_item_id=work_item,
		lead_id=wi["lead"],
		assignee=owner_u,
		task_type="interview_reminder",
		title=f"Nhắc lịch phỏng vấn {comp_name}",
		due_dt=sched_dt,
		dedup_key=f"iv-rem:{doc.name}",
	)
	return {
		"appointment_id": doc.name,
		"work_item": work_item,
		"status": "pending",
		"scheduled_at": str(sched_dt),
		"receiving_company": comp_name,
		"reschedule_count": 0,
		"idempotent_replay": False,
	}


def reschedule_interview(
	*,
	appointment_id: str,
	new_scheduled_at: str,
	reason: str,
	actor: str | None = None,
) -> dict[str, object]:
	"""Reschedule an existing interview keeping history WITHOUT creating a second appointment achievement (`NT11`)."""
	user, role_profile = _actor_and_role(actor)
	if not frappe.db.exists("CSKH Interview Appointment", appointment_id):
		raise NotFound("Không tìm thấy lịch phỏng vấn.")
	iv_doc = frappe.get_doc("CSKH Interview Appointment", appointment_id)
	wi = _assert_work_item_write_access(iv_doc.work_item, user, role_profile, lock=True)
	if iv_doc.status != "pending":
		raise Conflict(
			"Chỉ được dời ngày giờ đối với lịch phỏng vấn đang ở trạng thái Chờ phỏng vấn (pending)."
		)

	new_dt = get_datetime(new_scheduled_at)
	if new_dt is None:
		raise InvalidRequest("Thời gian dời lịch phỏng vấn không hợp lệ.")
	clean_reason = sanitize_note_text(reason or "", max_length=500)
	if not clean_reason:
		raise NoteRequired("Dời lịch phỏng vấn bắt buộc ghi rõ lý do.")

	hist = json.loads(iv_doc.reschedule_history_json or "[]")
	hist.append(
		{
			"from_scheduled_at": str(iv_doc.scheduled_at),
			"to_scheduled_at": str(new_dt),
			"actor": user,
			"at": str(now_datetime()),
			"reason": clean_reason,
		}
	)
	new_cnt = cint(iv_doc.reschedule_count) + 1
	with authorized_v6_write():
		iv_doc.scheduled_at = new_dt
		iv_doc.reschedule_count = new_cnt
		iv_doc.reschedule_history_json = json.dumps(hist, ensure_ascii=False)
		iv_doc.save(ignore_permissions=True)

	frappe.db.set_value(
		"CSKH Work Item", wi["name"], "interview_date", getdate(new_dt), update_modified=False
	)
	rem_task = frappe.db.get_value("CRM Task", {"cskh_dedup_key": f"iv-rem:{appointment_id}"}, "name")
	if rem_task:
		prev_f = getattr(frappe.flags, "cskh_in_followup_service", False)
		frappe.flags.cskh_in_followup_service = True
		try:
			frappe.db.set_value(
				"CRM Task",
				rem_task,
				{"due_date": new_dt, "cskh_reschedule_count": new_cnt},
				update_modified=False,
			)
			_sync_work_item_next_due_in_tx(wi["name"])
		finally:
			frappe.flags.cskh_in_followup_service = prev_f

	return {
		"appointment_id": appointment_id,
		"work_item": wi["name"],
		"status": "pending",
		"scheduled_at": str(new_dt),
		"reschedule_count": new_cnt,
	}


def record_interview_outcome(
	*,
	appointment_id: str,
	status: str,
	attended_at: str | None = None,
	reason: str | None = None,
	close_cycle: bool = False,
	actor: str | None = None,
) -> dict[str, object]:
	user, role_profile = _actor_and_role(actor)
	if not frappe.db.exists("CSKH Interview Appointment", appointment_id):
		raise NotFound("Không tìm thấy lịch phỏng vấn.")
	iv_doc = frappe.get_doc("CSKH Interview Appointment", appointment_id)
	wi = _assert_work_item_write_access(iv_doc.work_item, user, role_profile, lock=True)

	st = str(status or "").strip().lower()
	if st not in ("passed", "failed", "no_show", "canceled"):
		raise InvalidRequest("Kết quả phỏng vấn chỉ chấp nhận passed | failed | no_show | canceled.")
	clean_reason = sanitize_note_text(reason or "", max_length=500)
	now_dt = now_datetime()

	if st in ("passed", "failed"):
		att_dt = get_datetime(attended_at) if attended_at else now_dt
		if att_dt > add_to_date(now_dt, seconds=60):
			raise InvalidRequest("Thời điểm tham dự phỏng vấn thực tế không được ở tương lai.")
		if st == "failed" and not clean_reason:
			raise NoteRequired("Phỏng vấn không đạt bắt buộc nhập lý do.")
		res_owner = wi.get("assigned_to") or iv_doc.owner_user or user
	else:
		if attended_at:
			raise InvalidRequest(
				"Không đến (no_show) hoặc Đã hủy (canceled) không được ghi thời điểm đã phỏng vấn (NT11)."
			)
		if not clean_reason:
			raise NoteRequired("Không đến hoặc hủy phỏng vấn bắt buộc nhập lý do.")
		att_dt = None
		res_owner = None

	with authorized_v6_write():
		iv_doc.status = st
		iv_doc.attended_at = att_dt
		if res_owner and not iv_doc.result_owner:
			iv_doc.result_owner = res_owner
		iv_doc.outcome_reason = clean_reason
		iv_doc.save(ignore_permissions=True)

	rem_task = frappe.db.get_value("CRM Task", {"cskh_dedup_key": f"iv-rem:{appointment_id}"}, "name")
	if rem_task:
		prev_f = getattr(frappe.flags, "cskh_in_followup_service", False)
		frappe.flags.cskh_in_followup_service = True
		try:
			frappe.db.set_value(
				"CRM Task",
				rem_task,
				{
					"status": "Done" if st in ("passed", "failed") else "Canceled",
					"cskh_completion_reason": clean_reason or f"Kết quả phỏng vấn: {st}",
				},
				update_modified=False,
			)
			followup._cancel_task_todos(rem_task)
			_sync_work_item_next_due_in_tx(wi["name"])
		finally:
			frappe.flags.cskh_in_followup_service = prev_f

	new_stage = "interview_passed" if st == "passed" else "consulting"
	frappe.db.set_value("CSKH Work Item", wi["name"], "worker_stage", new_stage, update_modified=True)
	if st != "passed" and parse_bool(close_cycle, default=False, field="close_cycle"):
		contact_attempt.close_work_item(
			work_item=wi["name"],
			reason=clean_reason or f"Đóng đợt sau phỏng vấn ({st})",
			close_category="normal",
			idempotency_key=f"iv-close:{appointment_id}",
			actor=user,
		)
		new_stage = "cycle_closed"

	return {
		"appointment_id": appointment_id,
		"work_item": wi["name"],
		"status": st,
		"attended_at": str(att_dt) if att_dt else None,
		"result_owner": iv_doc.result_owner,
		"worker_stage": new_stage,
	}


def schedule_joining_appointment(
	*,
	work_item: str,
	expected_start_date: str,
	receiving_company: str | None = None,
	receiving_unit: str | None = None,
	industrial_zone: str | None = None,
	position_shift: str | None = None,
	interview_appointment: str | None = None,
	skip_interview_reason: str | None = None,
	idempotency_key: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Create a `CSKH Joining Appointment` strictly separate from actual `CSKH Placement` (`§4.3`, `§5.5`, `NT11`)."""
	user, role_profile = _actor_and_role(actor)
	wi = _assert_work_item_write_access(work_item, user, role_profile, lock=True)
	if wi["status"] not in ("assigned", "in_progress", "on_hold"):
		raise Conflict("Chỉ đặt lịch hẹn nhận việc cho đợt chăm sóc đang mở.")
	if frappe.db.exists("CSKH Placement", {"work_item": work_item}):
		raise Conflict(
			"Đợt chăm sóc này đã có lần nhận việc thực tế; không thể tạo thêm lịch hẹn nhận việc mới."
		)

	exp_d = getdate(expected_start_date)
	unit_row = None
	if receiving_unit and frappe.db.exists("CSKH Receiving Unit", receiving_unit):
		unit_row = frappe.db.get_value(
			"CSKH Receiving Unit",
			receiving_unit,
			["unit_name", "industrial_zone", "requires_interview"],
			as_dict=True,
		)
	comp_name = str(
		receiving_company or (unit_row or {}).get("unit_name") or wi.get("target_factory") or ""
	).strip()
	if not comp_name:
		raise InvalidRequest("Bắt buộc chọn đơn vị tiếp nhận / nhà máy cho lịch hẹn nhận việc.")
	iz_name = str(
		industrial_zone or (unit_row or {}).get("industrial_zone") or wi.get("target_industrial_zone") or ""
	).strip()
	clean_skip = sanitize_note_text(skip_interview_reason or "", max_length=500)

	# Plan §5.2: Require passed interview OR explicit skip_interview_reason!
	iv_id = str(interview_appointment or "").strip() or None
	if iv_id:
		iv_row = frappe.db.get_value(
			"CSKH Interview Appointment", iv_id, ["work_item", "status"], as_dict=True
		)
		if not iv_row or iv_row["work_item"] != work_item or iv_row["status"] != "passed":
			raise InvalidRequest(
				"Lịch hẹn nhận việc chỉ liên kết được với lịch phỏng vấn đã Đạt của cùng đợt."
			)
	else:
		passed_iv = frappe.db.get_value(
			"CSKH Interview Appointment", {"work_item": work_item, "status": "passed"}, "name"
		)
		if passed_iv:
			iv_id = str(passed_iv)
		elif not clean_skip:
			raise NoteRequired(
				"Chưa có kết quả phỏng vấn Đạt; nếu đơn vị không yêu cầu phỏng vấn, bắt buộc ghi rõ lý do bỏ qua bước phỏng vấn (skip_interview_reason)."
			)

	idem = str(idempotency_key or "").strip() or f"join-appt:{work_item}:{exp_d.isoformat()}:{comp_name}"
	existing = frappe.db.get_value(
		"CSKH Joining Appointment",
		{"work_item": work_item, "idempotency_key": idem},
		["name", "status", "expected_start_date"],
		as_dict=True,
	)
	if existing:
		return {
			"joining_appointment_id": existing["name"],
			"work_item": work_item,
			"status": existing["status"],
			"expected_start_date": str(existing["expected_start_date"]),
			"is_actual_placement": False,
			"idempotent_replay": True,
		}

	owner_u = wi.get("assigned_to") or user
	with authorized_v6_write():
		doc = frappe.get_doc(
			{
				"doctype": "CSKH Joining Appointment",
				"work_item": work_item,
				"lead": wi["lead"],
				"campaign": wi.get("campaign"),
				"interview_appointment": iv_id,
				"skip_interview_reason": clean_skip,
				"receiving_unit": receiving_unit if unit_row else None,
				"receiving_company": comp_name,
				"industrial_zone": iz_name,
				"position_shift": str(position_shift or "").strip(),
				"expected_start_date": exp_d,
				"status": "pending",
				"owner_user": owner_u,
				"reschedule_count": 0,
				"reschedule_history_json": "[]",
				"idempotency_key": idem,
			}
		).insert(ignore_permissions=True)

	frappe.db.set_value(
		"CSKH Work Item",
		work_item,
		{
			"worker_stage": "joining_scheduled",
			"target_factory": comp_name,
			"target_industrial_zone": iz_name,
		},
		update_modified=True,
	)
	_ensure_typed_reminder_task_in_tx(
		work_item_id=work_item,
		lead_id=wi["lead"],
		assignee=owner_u,
		task_type="joining_reminder",
		title=f"Nhắc lịch nhận việc {comp_name} ({exp_d})",
		due_dt=datetime(exp_d.year, exp_d.month, exp_d.day, 8, 0, 0),
		dedup_key=f"join-rem:{doc.name}",
	)
	return {
		"joining_appointment_id": doc.name,
		"work_item": work_item,
		"status": "pending",
		"expected_start_date": str(exp_d),
		"receiving_company": comp_name,
		"is_actual_placement": False,
		"idempotent_replay": False,
	}


def update_joining_appointment(
	*,
	joining_appointment_id: str,
	action: str,
	new_expected_start_date: str | None = None,
	new_receiving_company: str | None = None,
	new_receiving_unit: str | None = None,
	new_industrial_zone: str | None = None,
	reason: str,
	actor: str | None = None,
) -> dict[str, object]:
	"""Reschedule same unit, mark no_show/cancel, or cancel-and-switch to a new unit before placement (`§5.5`)."""
	user, role_profile = _actor_and_role(actor)
	if not frappe.db.exists("CSKH Joining Appointment", joining_appointment_id):
		raise NotFound("Không tìm thấy lịch hẹn nhận việc.")
	ja_doc = frappe.get_doc("CSKH Joining Appointment", joining_appointment_id)
	wi = _assert_work_item_write_access(ja_doc.work_item, user, role_profile, lock=True)
	if ja_doc.status != "pending":
		raise Conflict("Chỉ cập nhật được lịch hẹn nhận việc đang ở trạng thái Chờ nhận việc (pending).")

	act = str(action or "").strip().lower()
	clean_reason = sanitize_note_text(reason or "", max_length=500)
	if not clean_reason:
		raise NoteRequired("Cập nhật/dời/hủy lịch hẹn nhận việc bắt buộc có lý do.")

	if act == "reschedule":
		if not new_expected_start_date:
			raise InvalidRequest(
				"Dời lịch hẹn nhận việc bắt buộc có ngày dự kiến mới (new_expected_start_date)."
			)
		new_d = getdate(new_expected_start_date)
		hist = json.loads(ja_doc.reschedule_history_json or "[]")
		hist.append(
			{
				"from_expected_start_date": str(ja_doc.expected_start_date),
				"to_expected_start_date": str(new_d),
				"actor": user,
				"at": str(now_datetime()),
				"reason": clean_reason,
			}
		)
		new_cnt = cint(ja_doc.reschedule_count) + 1
		with authorized_v6_write():
			ja_doc.expected_start_date = new_d
			ja_doc.reschedule_count = new_cnt
			ja_doc.reschedule_history_json = json.dumps(hist, ensure_ascii=False)
			ja_doc.save(ignore_permissions=True)
		return {
			"joining_appointment_id": ja_doc.name,
			"status": "pending",
			"expected_start_date": str(new_d),
			"reschedule_count": new_cnt,
		}

	if act in ("no_show", "cancel", "canceled"):
		st = "no_show" if act == "no_show" else "canceled"
		with authorized_v6_write():
			ja_doc.status = st
			ja_doc.outcome_reason = clean_reason
			ja_doc.save(ignore_permissions=True)
		frappe.db.set_value("CSKH Work Item", wi["name"], "worker_stage", "consulting", update_modified=False)
		return {"joining_appointment_id": ja_doc.name, "status": st}

	if act == "switch_unit":
		if frappe.db.exists("CSKH Placement", {"work_item": wi["name"]}):
			raise Conflict(
				"Đã có nhận việc thực tế trong đợt này; chuyển nhà máy sau nhận việc phải mở đợt mới."
			)
		if not new_expected_start_date or not (new_receiving_company or new_receiving_unit):
			raise InvalidRequest("Chuyển đơn vị hẹn nhận việc bắt buộc có đơn vị mới và ngày dự kiến mới.")
		with authorized_v6_write():
			ja_doc.status = "canceled"
			ja_doc.outcome_reason = f"Hủy để chuyển hẹn sang đơn vị khác: {clean_reason}"
			ja_doc.save(ignore_permissions=True)
		new_appt = schedule_joining_appointment(
			work_item=wi["name"],
			expected_start_date=new_expected_start_date,
			receiving_company=new_receiving_company,
			receiving_unit=new_receiving_unit,
			industrial_zone=new_industrial_zone,
			interview_appointment=ja_doc.interview_appointment,
			skip_interview_reason=ja_doc.skip_interview_reason
			or f"Chuyển đơn vị từ lịch {ja_doc.name}: {clean_reason}",
			actor=user,
		)
		return {
			"canceled_appointment_id": ja_doc.name,
			"new_joining_appointment_id": new_appt["joining_appointment_id"],
			"expected_start_date": new_appt["expected_start_date"],
		}

	raise InvalidRequest("Tham số action chỉ chấp nhận reschedule | no_show | cancel | switch_unit.")


def confirm_actual_placement(
	*,
	work_item: str,
	actual_start_date: str,
	joining_appointment: str | None = None,
	receiving_company: str | None = None,
	receiving_unit: str | None = None,
	industrial_zone: str | None = None,
	position_shift: str | None = None,
	worked_day_one: bool = False,
	day_one_source_type: str = "worker_self_report",
	day_one_basis_note: str | None = None,
	idempotency_key: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Confirm actual worker start (`CSKH Placement`, max 1 per CareCycle), locking `owner_at_placement` (`§4.3`, `§5.5`, `NT12`, `NT17`)."""
	user, role_profile = _actor_and_role(actor)
	wi = _assert_work_item_write_access(work_item, user, role_profile, lock=True)
	if wi["status"] not in ("assigned", "in_progress", "on_hold"):
		raise Conflict("Chỉ xác nhận nhận việc thực tế cho đợt chăm sóc đang mở.")

	start_d = getdate(actual_start_date)
	today_d = getdate(now_datetime())
	if start_d > today_d:
		raise InvalidRequest(
			"Ngày bắt đầu nhận việc thực tế không được ở tương lai (nếu là ngày dự kiến, hãy tạo Lịch hẹn nhận việc)."
		)

	existing_plc = frappe.db.get_value(
		"CSKH Placement",
		{"work_item": work_item},
		[
			"name",
			"idempotency_key",
			"actual_start_date",
			"owner_at_placement",
			"latest_confirmed_days",
			"expected_milestone_check_date",
		],
		as_dict=True,
	)
	idem = str(idempotency_key or "").strip() or f"plc:{work_item}:{start_d.isoformat()}"
	if existing_plc:
		if existing_plc["idempotency_key"] == idem:
			return {
				"placement_id": existing_plc["name"],
				"work_item": work_item,
				"actual_start_date": str(existing_plc["actual_start_date"]),
				"owner_at_placement": existing_plc["owner_at_placement"],
				"latest_confirmed_days": cint(existing_plc["latest_confirmed_days"]),
				"expected_milestone_check_date": str(existing_plc["expected_milestone_check_date"]),
				"idempotent_replay": True,
			}
		raise Conflict(
			"Mỗi đợt chăm sóc chỉ có tối đa một lần nhận việc thực tế (nếu chuyển nhà máy/tuyển lại, hãy đóng đợt cũ và mở đợt mới).",
			code="CONFLICT",
		)

	ja_id = str(joining_appointment or "").strip() or None
	ja_row = None
	if ja_id:
		ja_row = frappe.db.get_value(
			"CSKH Joining Appointment",
			ja_id,
			[
				"name",
				"work_item",
				"status",
				"receiving_unit",
				"receiving_company",
				"industrial_zone",
				"position_shift",
			],
			as_dict=True,
		)
		if not ja_row or ja_row["work_item"] != work_item:
			raise InvalidRequest("Lịch hẹn nhận việc không thuộc đợt chăm sóc này.")
	else:
		pending_ja = frappe.db.get_value(
			"CSKH Joining Appointment",
			{"work_item": work_item, "status": "pending"},
			["name", "receiving_unit", "receiving_company", "industrial_zone", "position_shift"],
			as_dict=True,
		)
		if pending_ja:
			ja_id = str(pending_ja["name"])
			ja_row = pending_ja

	eff_unit_code = receiving_unit or (ja_row or {}).get("receiving_unit") or wi.get("receiving_unit")
	unit_cfg = None
	if eff_unit_code and frappe.db.exists("CSKH Receiving Unit", eff_unit_code):
		unit_cfg = frappe.db.get_value(
			"CSKH Receiving Unit",
			eff_unit_code,
			["unit_name", "industrial_zone", "milestone_check_offset_days", "care_reminder_offsets_csv"],
			as_dict=True,
		)
	comp_name = str(
		receiving_company
		or (ja_row or {}).get("receiving_company")
		or (unit_cfg or {}).get("unit_name")
		or wi.get("target_factory")
		or ""
	).strip()
	if not comp_name:
		raise InvalidRequest("Bắt buộc xác định đơn vị tiếp nhận / nhà máy cho lần nhận việc thực tế.")
	iz_name = str(
		industrial_zone
		or (ja_row or {}).get("industrial_zone")
		or (unit_cfg or {}).get("industrial_zone")
		or wi.get("target_industrial_zone")
		or ""
	).strip()
	pos_shift = str(position_shift or (ja_row or {}).get("position_shift") or "").strip()

	owner_at_plc = wi.get("assigned_to") or user
	from crm_cskh.services.attribution import resolve_team_for_user_at

	team_at_plc, _ = resolve_team_for_user_at(
		owner_at_plc, now_datetime(), allow_live_capture_for_current_tx=True
	)
	check_offset = max(
		MIN_MILESTONE_CONFIRMED_WORKDAYS, cint((unit_cfg or {}).get("milestone_check_offset_days") or 8)
	)
	expected_chk_date = start_d + timedelta(days=check_offset)

	with authorized_v6_write():
		plc_doc = frappe.get_doc(
			{
				"doctype": "CSKH Placement",
				"work_item": work_item,
				"lead": wi["lead"],
				"campaign": wi.get("campaign"),
				"cycle_source_group": wi.get("cycle_source_group")
				or normalize_source_group(None, wi.get("acquisition_channel")),
				"referrer": wi.get("referrer"),
				"joining_appointment": ja_id,
				"receiving_unit": eff_unit_code if unit_cfg else None,
				"receiving_company": comp_name,
				"industrial_zone": iz_name,
				"position_shift": pos_shift,
				"actual_start_date": start_d,
				"owner_at_placement": owner_at_plc,
				"team_at_placement": team_at_plc,
				"employment_status": "working",
				"latest_confirmed_days": 0,
				"expected_milestone_check_date": expected_chk_date,
				"has_effective_milestone": 0,
				"idempotency_key": idem,
			}
		).insert(ignore_permissions=True)

		if ja_id:
			frappe.db.set_value(
				"CSKH Joining Appointment",
				ja_id,
				{"status": "joined", "placement": plc_doc.name},
				update_modified=False,
			)

	frappe.db.set_value(
		"CSKH Work Item",
		work_item,
		{
			"status": "in_progress" if wi["status"] == "assigned" else wi["status"],
			"worker_stage": "working_monitoring",
			"onboard_date": start_d,
			"target_factory": comp_name,
			"target_industrial_zone": iz_name,
			"placement": plc_doc.name,
		},
		update_modified=True,
	)
	if frappe.db.has_column("CRM Lead", "cskh_lifecycle_state"):
		frappe.db.set_value("CRM Lead", wi["lead"], "cskh_lifecycle_state", "working", update_modified=False)

	# Generate deduplicated +1, +3, +7 care reminders + expected milestone verification task (`§5.4`, `§7.4`)
	offsets_raw = str((unit_cfg or {}).get("care_reminder_offsets_csv") or "1,3,7")
	created_tasks: list[str] = []
	for tok in offsets_raw.split(","):
		tok = tok.strip()
		if not tok.isdigit():
			continue
		off_d = int(tok)
		if off_d <= 0:
			continue
		t_type = f"post_join_d{off_d}" if f"post_join_d{off_d}" in VALID_TASK_TYPES else "callback"
		due_d = start_d + timedelta(days=off_d)
		tid = _ensure_typed_reminder_task_in_tx(
			work_item_id=work_item,
			lead_id=wi["lead"],
			assignee=owner_at_plc,
			task_type=t_type,
			title=f"Hỏi thăm sau nhận việc +{off_d} ngày ({comp_name})",
			due_dt=datetime(due_d.year, due_d.month, due_d.day, 9, 0, 0),
			dedup_key=f"plc:{plc_doc.name}:care_d{off_d}",
			placement_id=plc_doc.name,
		)
		if tid:
			created_tasks.append(tid)

	ms_tid = _ensure_typed_reminder_task_in_tx(
		work_item_id=work_item,
		lead_id=wi["lead"],
		assignee=owner_at_plc,
		task_type="milestone_verify",
		title=f"Xác minh mốc trên 7 ngày (>=8 ngày) tại {comp_name}",
		due_dt=datetime(expected_chk_date.year, expected_chk_date.month, expected_chk_date.day, 9, 0, 0),
		dedup_key=f"plc:{plc_doc.name}:milestone_verify",
		placement_id=plc_doc.name,
	)
	if ms_tid:
		created_tasks.append(ms_tid)

	# Optional explicit Day-1 workday confirmation if worker actually worked Day 1 (`§10.3`)
	if parse_bool(worked_day_one, default=False, field="worked_day_one"):
		basis = (
			str(day_one_basis_note or "").strip()
			or f"Xác nhận người lao động đã vào làm thực tế ngày đầu ({start_d})"
		)
		record_workday_confirmation(
			placement=plc_doc.name,
			check_date=str(start_d),
			confirmed_days=1,
			employment_status="working",
			source_type=day_one_source_type,
			basis_note=basis,
			idempotency_key=f"{idem}:day1",
			actor=user,
		)

	latest_days = cint(frappe.db.get_value("CSKH Placement", plc_doc.name, "latest_confirmed_days"))
	return {
		"placement_id": plc_doc.name,
		"work_item": work_item,
		"lead": wi["lead"],
		"actual_start_date": str(start_d),
		"owner_at_placement": owner_at_plc,
		"receiving_company": comp_name,
		"latest_confirmed_days": latest_days,
		"expected_milestone_check_date": str(expected_chk_date),
		"reminder_tasks_created": created_tasks,
		"idempotent_replay": False,
	}


def record_workday_confirmation(
	*,
	placement: str,
	check_date: str,
	confirmed_days: int,
	employment_status: str = "working",
	source_type: str = "worker_self_report",
	basis_note: str,
	correction_reason: str | None = None,
	achieved_date: str | None = None,
	resigned_date: str | None = None,
	resignation_reason: str | None = None,
	conclusive_early_resignation: bool = True,
	achieved_before_resignation_basis: str | None = None,
	idempotency_key: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Record a point-in-time workday confirmation; creates at most 1 effective milestone ONLY when `>= 8` days (`NT13-NT15`)."""
	user, role_profile = _actor_and_role(actor)
	locked_rows = frappe.db.sql(
		"select * from `tabCSKH Placement` where `name` = %s for update",
		(placement,),
		as_dict=True,
	)
	if not locked_rows:
		if role_profile == "system":
			raise NotFound("Không tìm thấy bản ghi lần nhận việc thực tế.")
		raise Forbidden("Bạn không có quyền xác nhận ngày đi làm cho lần nhận việc này.")
	plc = locked_rows[0]
	wi = _assert_work_item_write_access(plc["work_item"], user, role_profile, lock=True)

	chk_d = getdate(check_date)
	start_d = getdate(plc["actual_start_date"])
	today_d = getdate(now_datetime())
	if chk_d > today_d:
		raise InvalidRequest("Ngày kiểm tra đi làm (check_date) không được ở tương lai.")
	if chk_d < start_d:
		raise InvalidRequest("Ngày kiểm tra đi làm không được trước ngày bắt đầu nhận việc thực tế.")

	days_i = parse_int(confirmed_days, minimum=0, maximum=3660, field="confirmed_days")
	max_calendar_days_inclusive = (chk_d - start_d).days + 1
	if days_i > max_calendar_days_inclusive:
		raise InvalidRequest(
			f"Số ngày đi làm xác nhận ({days_i}) vượt quá tổng số ngày lịch tính từ ngày bắt đầu ({start_d}) đến ngày kiểm tra ({chk_d}) là {max_calendar_days_inclusive} ngày."
		)

	emp_st = str(employment_status or "").strip().lower()
	if emp_st not in ("working", "resigned"):
		raise InvalidRequest("Tình trạng làm việc chỉ chấp nhận 'working' hoặc 'resigned'.")
	raw_src = str(source_type or "").strip()
	src_t = _CONFIRMATION_SOURCE_ALIASES.get(raw_src, raw_src)
	if src_t not in VALID_CONFIRMATION_SOURCES:
		raise InvalidRequest(f"Nguồn xác nhận '{raw_src}' không hợp lệ.")
	clean_basis = sanitize_note_text(basis_note or "", max_length=1000)
	if len(clean_basis) < 3:
		raise NoteRequired("Xác nhận ngày đi làm bắt buộc ghi rõ căn cứ / nguồn xác nhận.")

	idem = str(idempotency_key or "").strip() or f"wdc:{placement}:{chk_d.isoformat()}:{days_i}:{emp_st}"
	existing_conf = frappe.db.get_value(
		"CSKH Workday Confirmation",
		{"placement": placement, "idempotency_key": idem},
		["name", "confirmed_days"],
		as_dict=True,
	)
	if existing_conf:
		eff_ms_existing = frappe.db.get_value(
			"CSKH Milestone Event", {"placement": placement, "status": "effective"}, "name"
		)
		return {
			"confirmation_id": existing_conf["name"],
			"placement_id": placement,
			"confirmed_days": cint(existing_conf["confirmed_days"]),
			"milestone_achieved": bool(eff_ms_existing),
			"milestone_event_id": eff_ms_existing,
			"milestone_created_now": False,
			"idempotent_replay": True,
		}

	prev_days = cint(plc.get("latest_confirmed_days") or 0)
	is_decrease = days_i < prev_days
	clean_corr_reason = sanitize_note_text(correction_reason or "", max_length=1000)
	if is_decrease and len(clean_corr_reason) < 5:
		raise NoteRequired(
			f"Số ngày xác nhận ({days_i}) giảm so với lần xác nhận trước ({prev_days}); bắt buộc nhập lý do đính chính."
		)

	existing_eff_ms = frappe.db.get_value(
		"CSKH Milestone Event",
		{"placement": placement, "status": "effective"},
		["name", "confirmed_days_at_milestone"],
		as_dict=True,
	)
	will_create_ms = bool(days_i >= MIN_MILESTONE_CONFIRMED_WORKDAYS and not existing_eff_ms)
	is_late = emp_st == "resigned" or plc.get("employment_status") == "resigned"
	clean_late_basis = sanitize_note_text(achieved_before_resignation_basis or "", max_length=1000)
	parsed_ach_d = getdate(achieved_date) if achieved_date else None

	if will_create_ms:
		if is_late:
			if role_profile not in ("system", "team"):
				raise Forbidden(
					"Ghi nhận mốc trên 7 ngày muộn sau khi người lao động đã nghỉ bắt buộc phải do Quản lý xác nhận."
				)
			if len(clean_late_basis) < 5:
				raise NoteRequired(
					"Ghi nhận mốc muộn sau khi đã nghỉ bắt buộc ghi rõ căn cứ chứng minh người lao động đã làm >= 8 ngày trước khi nghỉ."
				)
		if parsed_ach_d and (parsed_ach_d < start_d or parsed_ach_d > chk_d):
			raise InvalidRequest(
				"Ngày thực tế đạt mốc (achieved_date) phải nằm trong khoảng từ ngày bắt đầu đến ngày kiểm tra."
			)
		if parsed_ach_d and resigned_date and parsed_ach_d > getdate(resigned_date):
			raise InvalidRequest("Ngày thực tế đạt mốc không được sau ngày nghỉ việc.")
	if emp_st == "resigned" and plc.get("employment_status") != "resigned" and resigned_date:
		res_chk_d = getdate(resigned_date)
		if res_chk_d < start_d or res_chk_d > today_d:
			raise InvalidRequest("Ngày nghỉ việc phải nằm trong khoảng từ ngày bắt đầu đến hôm nay.")

	now_dt = now_datetime()
	with authorized_v6_write():
		conf_doc = frappe.get_doc(
			{
				"doctype": "CSKH Workday Confirmation",
				"placement": placement,
				"work_item": wi["name"],
				"lead": plc["lead"],
				"check_date": chk_d,
				"confirmed_days": days_i,
				"previous_confirmed_days": prev_days,
				"is_decrease_correction": 1 if is_decrease else 0,
				"correction_reason": clean_corr_reason,
				"employment_status": emp_st,
				"verified_by": user,
				"verified_at": now_dt,
				"source_type": src_t,
				"basis_note": clean_basis,
				"idempotency_key": idem,
			}
		).insert(ignore_permissions=True)

	if is_decrease:
		_log_audit_event(
			entity_type="CSKH Placement",
			entity_name=placement,
			lead=plc["lead"],
			work_item=wi["name"],
			placement=placement,
			event_type="workday_decreased",
			actor=user,
			reason=clean_corr_reason,
			before_obj={"latest_confirmed_days": prev_days},
			after_obj={"latest_confirmed_days": days_i, "confirmation_id": conf_doc.name},
		)

	# Evaluate >= 8-day milestone (`> 7` integer days: 7 is NOT achieved; >= 8 IS achieved — NT13)
	milestone_created_now = False
	eff_ms_id: str | None = existing_eff_ms["name"] if existing_eff_ms else None

	if will_create_ms:
		credited_u = wi.get("assigned_to") or plc.get("owner_at_placement") or user
		with authorized_v6_write():
			ms_doc = frappe.get_doc(
				{
					"doctype": "CSKH Milestone Event",
					"placement": placement,
					"active_placement_lock": placement,
					"work_item": wi["name"],
					"lead": plc["lead"],
					"source_confirmation": conf_doc.name,
					"status": "effective",
					"confirmed_days_at_milestone": days_i,
					"achieved_date": parsed_ach_d,
					"confirmed_at": now_dt,
					"confirmed_by": user,
					"credited_owner": credited_u,
					"is_late_post_resignation": 1 if is_late else 0,
					"late_approved_by": user if is_late else None,
					"late_basis_note": clean_late_basis if is_late else "",
					"audit_history_json": json.dumps(
						[{"action": "created", "by": user, "at": str(now_dt), "confirmed_days": days_i}],
						ensure_ascii=False,
					),
					"idempotency_key": f"ms:{conf_doc.name}",
				}
			).insert(ignore_permissions=True)
		eff_ms_id = str(ms_doc.name)
		milestone_created_now = True

		# Complete open milestone_verify reminder task
		ms_task = frappe.db.get_value(
			"CRM Task",
			{
				"cskh_dedup_key": f"plc:{placement}:milestone_verify",
				"status": ["in", ["Backlog", "Todo", "In Progress"]],
			},
			"name",
		)
		if ms_task:
			prev_f = getattr(frappe.flags, "cskh_in_followup_service", False)
			frappe.flags.cskh_in_followup_service = True
			try:
				frappe.db.set_value(
					"CRM Task",
					ms_task,
					{
						"status": "Done",
						"cskh_completion_reason": f"Đã xác nhận đạt mốc {days_i} ngày ({conf_doc.name})",
					},
					update_modified=False,
				)
				followup._cancel_task_todos(ms_task)
				_sync_work_item_next_due_in_tx(wi["name"])
			finally:
				frappe.flags.cskh_in_followup_service = prev_f

		_log_audit_event(
			entity_type="CSKH Milestone Event",
			entity_name=eff_ms_id,
			lead=plc["lead"],
			work_item=wi["name"],
			placement=placement,
			event_type="milestone_created",
			actor=user,
			reason=clean_late_basis if is_late else clean_basis,
			before_obj={"has_effective_milestone": 0},
			after_obj={
				"has_effective_milestone": 1,
				"milestone_event": eff_ms_id,
				"confirmed_days": days_i,
				"credited_owner": credited_u,
				"owner_at_placement": plc["owner_at_placement"],
			},
		)

	plc_updates: dict[str, object] = {
		"latest_confirmed_days": days_i,
		"latest_check_date": chk_d,
		"has_effective_milestone": 1 if eff_ms_id else 0,
		"effective_milestone": eff_ms_id,
	}
	wi_updates: dict[str, object] = {
		"workdays_completed": days_i,
		"last_workday_logged_on": chk_d,
		"has_gt7d_milestone": 1 if eff_ms_id else 0,
	}

	if emp_st == "resigned" and plc.get("employment_status") != "resigned":
		res_d = getdate(resigned_date) if resigned_date else chk_d
		if res_d < start_d or res_d > today_d:
			raise InvalidRequest("Ngày nghỉ việc phải nằm trong khoảng từ ngày bắt đầu đến hôm nay.")
		clean_res_reason = sanitize_note_text(resignation_reason or clean_basis, max_length=500)
		concl_b = parse_bool(conclusive_early_resignation, default=True, field="conclusive_early_resignation")
		if eff_ms_id:
			c_type = "resigned_after_milestone"
		elif concl_b:
			c_type = "resigned_before_milestone"
		else:
			c_type = "resigned_unverified"
		plc_updates.update(
			{
				"employment_status": "resigned",
				"resigned_date": res_d,
				"resignation_reason": clean_res_reason,
				"closure_type": c_type,
			}
		)
	elif (
		emp_st == "resigned"
		and eff_ms_id
		and plc.get("closure_type") in ("resigned_unverified", "resigned_before_milestone")
	):
		plc_updates["closure_type"] = "resigned_after_milestone"

	with authorized_v6_write():
		frappe.db.set_value("CSKH Placement", placement, plc_updates, update_modified=True)
	frappe.db.set_value("CSKH Work Item", wi["name"], wi_updates, update_modified=True)

	return {
		"confirmation_id": conf_doc.name,
		"placement_id": placement,
		"work_item": wi["name"],
		"check_date": str(chk_d),
		"confirmed_days": days_i,
		"employment_status": plc_updates.get("employment_status", plc["employment_status"]),
		"closure_type": plc_updates.get("closure_type", plc.get("closure_type") or ""),
		"milestone_achieved": bool(eff_ms_id),
		"milestone_event_id": eff_ms_id,
		"milestone_event": eff_ms_id,
		"milestone_created_now": milestone_created_now,
		"idempotent_replay": False,
	}


def record_resignation(
	*,
	placement: str,
	resigned_date: str,
	reason: str,
	conclusive_early_resignation: bool = True,
	recare_eligible_from: str | None = None,
	close_cycle: bool = True,
	actor: str | None = None,
) -> dict[str, object]:
	"""Record worker resignation, preserving any achieved >=8d milestone in history (`§5.6`, `NT12`, `NT15`)."""
	user, role_profile = _actor_and_role(actor)
	locked_rows = frappe.db.sql(
		"select * from `tabCSKH Placement` where `name` = %s for update",
		(placement,),
		as_dict=True,
	)
	if not locked_rows:
		raise NotFound("Không tìm thấy lần nhận việc thực tế.")
	plc = locked_rows[0]
	wi = _assert_work_item_write_access(plc["work_item"], user, role_profile, lock=True)

	start_d = getdate(plc["actual_start_date"])
	res_d = getdate(resigned_date)
	today_d = getdate(now_datetime())
	if res_d < start_d or res_d > today_d:
		raise InvalidRequest("Ngày nghỉ việc không hợp lệ (không được trước ngày bắt đầu hoặc ở tương lai).")
	clean_reason = sanitize_note_text(reason or "", max_length=500)
	if len(clean_reason) < 3:
		raise NoteRequired("Ghi nhận nghỉ việc bắt buộc có lý do nghỉ.")

	has_ms = bool(frappe.db.exists("CSKH Milestone Event", {"placement": placement, "status": "effective"}))
	concl_b = parse_bool(conclusive_early_resignation, default=True, field="conclusive_early_resignation")
	if has_ms:
		c_type = "resigned_after_milestone"
	elif concl_b:
		c_type = "resigned_before_milestone"
	else:
		c_type = "resigned_unverified"

	recare_d = getdate(recare_eligible_from) if recare_eligible_from else res_d
	before_snap = {
		"employment_status": plc["employment_status"],
		"resigned_date": plc.get("resigned_date"),
		"has_effective_milestone": cint(plc.get("has_effective_milestone")),
	}
	with authorized_v6_write():
		frappe.db.set_value(
			"CSKH Placement",
			placement,
			{
				"employment_status": "resigned",
				"resigned_date": res_d,
				"resignation_reason": clean_reason,
				"closure_type": c_type,
				"recare_eligible_from": recare_d,
				# NT15: NEVER clear has_effective_milestone when worker resigns after achieving >=8 days!
				"has_effective_milestone": 1 if has_ms else 0,
			},
			update_modified=True,
		)

	# Stop post-join call tasks that are no longer applicable; if `resigned_unverified`, keep `milestone_verify` open!
	cancel_types = (
		None
		if c_type != "resigned_unverified"
		else ("post_join_d1", "post_join_d3", "post_join_d7", "callback")
	)
	canceled_cnt = _cancel_all_open_cycle_tasks_in_tx(
		wi["name"],
		actor=user,
		reason=f"Người lao động đã nghỉ ngày {res_d}: {clean_reason}",
		task_types=cancel_types,
	)

	should_close = (
		parse_bool(close_cycle, default=True, field="close_cycle") and c_type != "resigned_unverified"
	)
	if should_close and wi["status"] in ACTIVE_WORK_ITEM_STATES:
		_cancel_all_open_cycle_tasks_in_tx(
			wi["name"], actor=user, reason=f"Đóng đợt sau nghỉ việc: {clean_reason}"
		)
		prev_lc = getattr(frappe.flags, "cskh_allow_lifecycle_close", False)
		frappe.flags.cskh_allow_lifecycle_close = True
		try:
			contact_attempt.close_work_item(
				work_item=wi["name"],
				completion_reason=f"Kết thúc đợt do nghỉ việc ({c_type}): {clean_reason}",
				close_category="normal",
				idempotency_key=f"resign-close:{placement}:{res_d.isoformat()}",
				actor=user,
			)
		finally:
			frappe.flags.cskh_allow_lifecycle_close = prev_lc
		frappe.db.set_value(
			"CSKH Work Item", wi["name"], "worker_stage", "cycle_closed", update_modified=False
		)

	if frappe.db.has_column("CRM Lead", "cskh_lifecycle_state"):
		frappe.db.set_value(
			"CRM Lead",
			plc["lead"],
			{
				"cskh_lifecycle_state": "resigned",
				"cskh_recare_eligible_from": recare_d,
			},
			update_modified=False,
		)

	_log_audit_event(
		entity_type="CSKH Placement",
		entity_name=placement,
		lead=plc["lead"],
		work_item=wi["name"],
		placement=placement,
		event_type="resignation_recorded",
		actor=user,
		reason=clean_reason,
		before_obj=before_snap,
		after_obj={
			"employment_status": "resigned",
			"resigned_date": str(res_d),
			"closure_type": c_type,
			"has_effective_milestone": 1 if has_ms else 0,
		},
	)
	return {
		"placement_id": placement,
		"work_item": wi["name"],
		"employment_status": "resigned",
		"closure_type": c_type,
		"has_effective_milestone": has_ms,
		"canceled_tasks_count": canceled_cnt,
		"cycle_closed": should_close,
		"recare_eligible_from": str(recare_d),
	}


def adjust_milestone(
	*,
	milestone_event_id: str,
	action: str,
	reason: str,
	new_achieved_date: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Manager/Admin audited adjustment or voiding of a `CSKH Milestone Event` with before/after trace (`§7.3`, `NT15`)."""
	user, role_profile = _actor_and_role(actor)
	if role_profile not in ("system", "team"):
		raise Forbidden(
			"Chỉ Quản lý hoặc Quản trị viên mới được điều chỉnh hoặc hủy kết quả mốc trên 7 ngày."
		)
	clean_reason = sanitize_note_text(reason or "", max_length=1000)
	if len(clean_reason) < 5:
		raise NoteRequired("Điều chỉnh kết quả mốc trên 7 ngày bắt buộc ghi rõ lý do.")

	if not frappe.db.exists("CSKH Milestone Event", milestone_event_id):
		raise NotFound("Không tìm thấy sự kiện mốc trên 7 ngày.")
	ms_doc = frappe.get_doc("CSKH Milestone Event", milestone_event_id)
	wi = _assert_work_item_write_access(ms_doc.work_item, user, role_profile, lock=True)
	plc = frappe.get_doc("CSKH Placement", ms_doc.placement)

	act = str(action or "").strip().lower()
	now_dt = now_datetime()
	before_snap = {
		"status": ms_doc.status,
		"achieved_date": str(ms_doc.achieved_date) if ms_doc.achieved_date else None,
		"placement_has_effective_milestone": cint(plc.has_effective_milestone),
	}
	hist = json.loads(ms_doc.audit_history_json or "[]")

	if act == "void":
		hist.append({"action": "void", "by": user, "at": str(now_dt), "reason": clean_reason})
		with authorized_v6_write():
			ms_doc.status = "voided"
			ms_doc.active_placement_lock = None
			ms_doc.void_or_adjust_reason = clean_reason
			ms_doc.voided_by = user
			ms_doc.voided_at = now_dt
			ms_doc.audit_history_json = json.dumps(hist, ensure_ascii=False)
			ms_doc.save(ignore_permissions=True)

			new_closure = plc.closure_type
			if plc.employment_status == "resigned" and plc.closure_type == "resigned_after_milestone":
				new_closure = "resigned_before_milestone"
			frappe.db.set_value(
				"CSKH Placement",
				plc.name,
				{
					"has_effective_milestone": 0,
					"effective_milestone": None,
					"closure_type": new_closure,
				},
				update_modified=True,
			)
		frappe.db.set_value("CSKH Work Item", wi["name"], "has_gt7d_milestone", 0, update_modified=False)
	elif act == "update_achieved_date":
		if not new_achieved_date:
			raise InvalidRequest("Bắt buộc truyền new_achieved_date khi cập nhật ngày đạt thực tế.")
		ach_d = getdate(new_achieved_date)
		if ach_d < getdate(plc.actual_start_date):
			raise InvalidRequest("Ngày thực tế đạt mốc không được trước ngày bắt đầu nhận việc.")
		hist.append(
			{
				"action": "update_achieved_date",
				"by": user,
				"at": str(now_dt),
				"from": str(ms_doc.achieved_date),
				"to": str(ach_d),
				"reason": clean_reason,
			}
		)
		with authorized_v6_write():
			ms_doc.achieved_date = ach_d
			ms_doc.void_or_adjust_reason = clean_reason
			ms_doc.audit_history_json = json.dumps(hist, ensure_ascii=False)
			ms_doc.save(ignore_permissions=True)
	elif act == "reinstate":
		if cint(ms_doc.confirmed_days_at_milestone) < MIN_MILESTONE_CONFIRMED_WORKDAYS:
			raise InvalidRequest("Không thể khôi phục sự kiện mốc có số ngày xác nhận dưới 8 ngày.")
		other_eff = frappe.db.get_value(
			"CSKH Milestone Event",
			{"placement": plc.name, "status": "effective", "name": ["!=", ms_doc.name]},
			"name",
		)
		if other_eff:
			raise Conflict("Lần nhận việc này đang có một sự kiện mốc hiệu lực khác.")
		hist.append({"action": "reinstate", "by": user, "at": str(now_dt), "reason": clean_reason})
		with authorized_v6_write():
			ms_doc.status = "effective"
			ms_doc.active_placement_lock = plc.name
			ms_doc.void_or_adjust_reason = clean_reason
			ms_doc.audit_history_json = json.dumps(hist, ensure_ascii=False)
			ms_doc.save(ignore_permissions=True)

			new_closure = plc.closure_type
			if plc.employment_status == "resigned" and plc.closure_type in (
				"resigned_before_milestone",
				"resigned_unverified",
			):
				new_closure = "resigned_after_milestone"
			frappe.db.set_value(
				"CSKH Placement",
				plc.name,
				{
					"has_effective_milestone": 1,
					"effective_milestone": ms_doc.name,
					"closure_type": new_closure,
				},
				update_modified=True,
			)
		frappe.db.set_value("CSKH Work Item", wi["name"], "has_gt7d_milestone", 1, update_modified=False)
	else:
		raise InvalidRequest("Tham số action chỉ chấp nhận 'void', 'reinstate' hoặc 'update_achieved_date'.")

	after_snap = {
		"status": ms_doc.status,
		"achieved_date": str(ms_doc.achieved_date) if ms_doc.achieved_date else None,
		"placement_has_effective_milestone": cint(
			frappe.db.get_value("CSKH Placement", plc.name, "has_effective_milestone")
		),
	}
	_log_audit_event(
		entity_type="CSKH Milestone Event",
		entity_name=ms_doc.name,
		lead=ms_doc.lead,
		work_item=wi["name"],
		placement=plc.name,
		event_type="milestone_adjusted",
		actor=user,
		reason=clean_reason,
		before_obj=before_snap,
		after_obj=after_snap,
	)
	return {"milestone_event_id": ms_doc.name, "placement_id": plc.name, **after_snap}


def open_new_care_cycle(
	*,
	lead: str,
	reason_type: str = "resigned_recare",
	reason: str,
	campaign: str | None = None,
	source_group: str | None = None,
	source_detail: str | None = None,
	lead_source: str | None = None,
	referrer: str | None = None,
	assigned_to: str | None = None,
	transfer_date: str | None = None,
	target_factory: str | None = None,
	target_industrial_zone: str | None = None,
	request_id: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Open a deliberate rehire/re-care or factory-transfer CareCycle with zero workday carry-over (`§4.2`, `§5.6`, `NT07`, `NT12`)."""
	user, role_profile = _actor_and_role(actor)
	rtype = str(reason_type or "").strip().lower()
	if rtype not in ("resigned_recare", "factory_transfer"):
		raise InvalidRequest("Tham số reason_type chỉ chấp nhận 'resigned_recare' hoặc 'factory_transfer'.")
	clean_reason = sanitize_note_text(reason or "", max_length=500)
	if len(clean_reason) < 3:
		raise NoteRequired("Mở đợt chăm sóc lại hoặc chuyển nhà máy bắt buộc có lý do.")

	if not frappe.db.exists("CRM Lead", lead):
		raise NotFound("Không tìm thấy hồ sơ người lao động.")
	if cint(frappe.db.get_value("CRM Lead", lead, "cskh_do_not_contact")):
		raise DoNotContact(
			"Người lao động đang ở trạng thái ngừng liên hệ (DNC); cần mở khóa DNC có căn cứ mới trước."
		)

	prev_wi_id: str | None = None
	if rtype == "factory_transfer":
		active_wi = frappe.db.get_value(
			"CSKH Work Item",
			{"lead": lead, "status": ["in", list(ACTIVE_WORK_ITEM_STATES)]},
			["name", "assigned_to", "status", "worker_stage"],
			as_dict=True,
		)
		if active_wi:
			_assert_work_item_write_access(active_wi["name"], user, role_profile, lock=True)
			prev_wi_id = str(active_wi["name"])
			prev_stage = str(active_wi.get("worker_stage") or "")
			active_plc = frappe.db.get_value(
				"CSKH Placement",
				{"work_item": prev_wi_id},
				["name", "employment_status"],
				as_dict=True,
			)
			t_date = str(getdate(transfer_date) if transfer_date else getdate(now_datetime()))
			if active_plc and str(active_plc.get("employment_status") or "working") == "working":
				has_ms = bool(
					frappe.db.exists(
						"CSKH Milestone Event", {"placement": active_plc["name"], "status": "effective"}
					)
				)
				with authorized_v6_write():
					frappe.db.set_value(
						"CSKH Placement",
						active_plc["name"],
						{
							"employment_status": "resigned",
							"resigned_date": t_date,
							"resignation_reason": f"Chuyển đơn vị/nhà máy: {clean_reason}",
							"closure_type": "transferred_factory",
							"has_effective_milestone": 1 if has_ms else 0,
						},
						update_modified=True,
					)
			_cancel_all_open_cycle_tasks_in_tx(
				prev_wi_id, actor=user, reason=f"Đóng đợt cũ do chuyển nhà máy: {clean_reason}"
			)
			if active_wi.get("status") == "queued" or not active_wi.get("assigned_to"):
				close_vals: dict[str, object] = {
					"status": "closed",
					"closed_by": user,
					"closed_at": now_datetime(),
					"completion_reason": f"Đóng đợt cũ do chuyển đơn vị tiếp nhận: {clean_reason}",
					"assigned_to": None,
				}
				if frappe.db.has_column("CSKH Work Item", "active_lead_lock"):
					close_vals["active_lead_lock"] = None
				frappe.db.set_value("CSKH Work Item", prev_wi_id, close_vals, update_modified=True)
				frappe.db.delete("CSKH Active Claim", {"work_item": prev_wi_id})
			else:
				prev_lc = getattr(frappe.flags, "cskh_allow_lifecycle_close", False)
				frappe.flags.cskh_allow_lifecycle_close = True
				try:
					contact_attempt.close_work_item(
						work_item=prev_wi_id,
						completion_reason=f"Đóng đợt cũ do chuyển đơn vị tiếp nhận: {clean_reason}",
						close_category="normal",
						idempotency_key=f"xfer-close:{prev_wi_id}",
						actor=user,
					)
				finally:
					frappe.flags.cskh_allow_lifecycle_close = prev_lc
			if prev_stage not in ("completed_7_days", "dropped_early"):
				frappe.db.set_value(
					"CSKH Work Item", prev_wi_id, "worker_stage", "cycle_closed", update_modified=False
				)

	eff_assignee = assigned_to
	if role_profile == "self":
		if eff_assignee and eff_assignee != user:
			raise Forbidden("Nhân viên CSKH không được giao đợt chăm sóc cho người khác.")
		eff_assignee = user
	elif eff_assignee and role_profile == "team":
		allowed_u = _get_authorized_team_users(user, role_profile) | {user}
		if eff_assignee not in allowed_u:
			raise Forbidden("Người nhận phụ trách nằm ngoài phạm vi nhóm quản lý.")

	raw_src_grp = str(source_group or "").strip()
	raw_src_det = str(source_detail or lead_source or "").strip()
	default_grp = "resigned_recare" if rtype == "resigned_recare" else "other"
	cycle_binding = lead_sources.resolve_source_binding(
		raw_source_group=raw_src_grp or None,
		raw_source_detail=raw_src_det or None,
		default_group=default_grp,
		fallback_detail_if_empty=default_grp,
		strict_group=False,
	)
	eff_src_grp = str(cycle_binding["source_group"])
	eff_acq_channel = str(cycle_binding["source_detail"] or eff_src_grp)[:140]
	camp_id = _resolve_or_default_campaign(campaign, "explicit_user" if eff_assignee else "unassigned_pool")
	new_wi_id = _open_care_cycle_in_tx(
		lead_id=lead,
		campaign_id=camp_id,
		source_group=eff_src_grp,
		source_type="self_sourced" if role_profile == "self" else "company_assigned",
		acquisition_channel=eff_acq_channel,
		referrer=referrer,
		import_batch=None,
		assignee=eff_assignee,
		actor=user,
		reopen_reason_type=rtype,
		previous_work_item=prev_wi_id,
		target_factory=str(target_factory or ""),
		target_industrial_zone=str(target_industrial_zone or ""),
		request_id=request_id,
	)
	wi_row = (
		frappe.db.get_value(
			"CSKH Work Item",
			new_wi_id,
			["cycle_number", "previous_work_item", "workdays_completed", "has_gt7d_milestone"],
			as_dict=True,
		)
		or {}
	)
	if frappe.db.table_exists("CSKH Audit Event"):
		_log_audit_event(
			entity_type="CSKH Work Item",
			entity_name=new_wi_id,
			event_type="factory_transfer_cycle_opened" if rtype == "factory_transfer" else "cycle_reopened",
			actor=user,
			reason=clean_reason,
			before_obj={"previous_work_item": wi_row.get("previous_work_item")},
			after_obj={
				"work_item": new_wi_id,
				"cycle_number": cint(wi_row.get("cycle_number") or 1),
				"reason_type": rtype,
				"cycle_source": eff_acq_channel,
				"cycle_source_group": eff_src_grp,
				"target_factory": str(target_factory or ""),
				"workdays_completed": 0,
			},
			lead=lead,
			work_item=new_wi_id,
		)
	worker_code_preserved = (
		frappe.db.get_value("CRM Lead", lead, "cskh_worker_code")
		if frappe.db.has_column("CRM Lead", "cskh_worker_code")
		else None
	) or f"WKR-{lead}"
	init_detail_preserved = (
		frappe.db.get_value("CRM Lead", lead, "cskh_initial_source_detail")
		if frappe.db.has_column("CRM Lead", "cskh_initial_source_detail")
		else None
	) or frappe.db.get_value("CRM Lead", lead, "source")
	return {
		"work_item": new_wi_id,
		"lead": lead,
		"campaign": camp_id,
		"worker_code": worker_code_preserved,
		"cycle_number": cint(wi_row.get("cycle_number") or 1),
		"previous_work_item": wi_row.get("previous_work_item"),
		"reason_type": rtype,
		"cycle_source": eff_acq_channel,
		"cycle_source_detail": eff_acq_channel,
		"cycle_source_group": eff_src_grp,
		"initial_source_group_preserved": frappe.db.get_value("CRM Lead", lead, "cskh_initial_source_group"),
		"initial_source_detail_preserved": init_detail_preserved,
		"workdays_completed": 0,
		"has_gt7d_milestone": False,
	}


def materialize_due_care_reminders() -> dict[str, int]:
	"""Idempotent background scheduler job ensuring post-join & milestone-verify tasks exist when browsers are closed (`NT20`).

	Strictly NEVER increments `latest_confirmed_days` or auto-creates milestones (`NT14`).
	"""
	if not (frappe.db.table_exists("CSKH Placement") and frappe.db.table_exists("CRM Task")):
		return {"checked_placements": 0, "created_tasks": 0}

	active_placements = frappe.db.sql(
		"""
		select p.`name`, p.`work_item`, p.`lead`, p.`receiving_company`, p.`receiving_unit`,
		       p.`actual_start_date`, p.`expected_milestone_check_date`, p.`has_effective_milestone`,
		       wi.`assigned_to`, wi.`status` as wi_status
		from `tabCSKH Placement` p
		inner join `tabCSKH Work Item` wi on wi.`name` = p.`work_item`
		inner join `tabCRM Lead` l on l.`name` = p.`lead`
		where p.`employment_status` = 'working'
		  and wi.`status` in ('assigned', 'in_progress', 'on_hold')
		  and coalesce(l.`cskh_do_not_contact`, 0) = 0
		""",
		as_dict=True,
	)
	created_cnt = 0
	for p in active_placements or []:
		assignee = p.get("assigned_to")
		if not assignee:
			continue
		start_d = getdate(p["actual_start_date"])
		for off_d in (1, 3, 7):
			due_d = start_d + timedelta(days=off_d)
			dkey = f"plc:{p['name']}:care_d{off_d}"
			if not frappe.db.exists("CRM Task", {"cskh_dedup_key": dkey}):
				tid = _ensure_typed_reminder_task_in_tx(
					work_item_id=p["work_item"],
					lead_id=p["lead"],
					assignee=assignee,
					task_type=f"post_join_d{off_d}",
					title=f"Hỏi thăm sau nhận việc +{off_d} ngày ({p['receiving_company']})",
					due_dt=datetime(due_d.year, due_d.month, due_d.day, 9, 0, 0),
					dedup_key=dkey,
					placement_id=p["name"],
				)
				if tid:
					created_cnt += 1
		if not cint(p.get("has_effective_milestone")):
			mkey = f"plc:{p['name']}:milestone_verify"
			if not frappe.db.exists("CRM Task", {"cskh_dedup_key": mkey}):
				exp_d = getdate(p["expected_milestone_check_date"])
				tid = _ensure_typed_reminder_task_in_tx(
					work_item_id=p["work_item"],
					lead_id=p["lead"],
					assignee=assignee,
					task_type="milestone_verify",
					title=f"Xác minh mốc trên 7 ngày (>=8 ngày) tại {p['receiving_company']}",
					due_dt=datetime(exp_d.year, exp_d.month, exp_d.day, 9, 0, 0),
					dedup_key=mkey,
					placement_id=p["name"],
				)
				if tid:
					created_cnt += 1
	return {"checked_placements": len(active_placements or []), "created_tasks": created_cnt}


def get_worker_dossier(
	*, lead: str | None = None, work_item: str | None = None, actor: str | None = None
) -> dict[str, object]:
	"""Return complete worker dossier with initial source, cycles, appointments, placements, confirmations & audit trail."""
	user, role_profile = _actor_and_role(actor, allow_bod=False)
	if not lead and not work_item:
		raise InvalidRequest("Cần truyền mã hồ sơ (lead) hoặc mã đợt chăm sóc (work_item).")
	if work_item and not lead:
		lead = frappe.db.get_value("CSKH Work Item", work_item, "lead")
	if not lead or not frappe.db.exists("CRM Lead", lead):
		if role_profile == "system":
			raise NotFound("Không tìm thấy hồ sơ người lao động.")
		raise Forbidden("Bạn không có quyền xem hồ sơ này.")

	from crm_cskh.v6_permissions import is_worker_lead_readable

	if role_profile != "system" and not is_worker_lead_readable(str(lead), user=user):
		raise Forbidden("Bạn không có quyền truy cập hồ sơ người lao động này.")

	lead_doc = frappe.get_doc("CRM Lead", lead)
	phones = (
		frappe.db.get_all(
			"CSKH Worker Phone",
			filters={"lead": lead},
			fields=[
				"raw_phone",
				"normalized_phone",
				"phone_role",
				"is_active",
				"allow_shared_identity",
				"recorded_at",
			],
			order_by="creation asc",
		)
		if frappe.db.table_exists("CSKH Worker Phone")
		else []
	)
	cycles = frappe.db.get_all(
		"CSKH Work Item",
		filters={"lead": lead},
		fields=[
			"name",
			"cycle_number",
			"previous_work_item",
			"reopen_reason_type",
			"campaign",
			"acquisition_channel",
			"cycle_source_group",
			"referrer",
			"target_factory",
			"target_industrial_zone",
			"status",
			"worker_stage",
			"assigned_to",
			"assigned_at",
			"closed_at",
			"owner_at_close",
			"attempt_count",
			"connected_attempt_count",
			"workdays_completed",
			"has_gt7d_milestone",
			"legacy_7d_rule",
			"creation",
		],
		order_by="cycle_number desc, creation desc",
	)
	for cyc in cycles:
		cyc["cycle_source"] = cyc.get("acquisition_channel") or cyc.get("cycle_source_group") or ""
	interviews = (
		frappe.db.get_all(
			"CSKH Interview Appointment",
			filters={"lead": lead},
			fields=[
				"name",
				"work_item",
				"receiving_company",
				"industrial_zone",
				"scheduled_at",
				"attended_at",
				"status",
				"owner_user",
				"result_owner",
				"reschedule_count",
				"outcome_reason",
			],
			order_by="scheduled_at desc",
		)
		if frappe.db.table_exists("CSKH Interview Appointment")
		else []
	)
	joining_appts = (
		frappe.db.get_all(
			"CSKH Joining Appointment",
			filters={"lead": lead},
			fields=[
				"name",
				"work_item",
				"receiving_company",
				"industrial_zone",
				"expected_start_date",
				"status",
				"owner_user",
				"reschedule_count",
				"placement",
				"skip_interview_reason",
			],
			order_by="expected_start_date desc",
		)
		if frappe.db.table_exists("CSKH Joining Appointment")
		else []
	)
	placements = (
		frappe.db.get_all(
			"CSKH Placement",
			filters={"lead": lead},
			fields=[
				"name",
				"work_item",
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
		if frappe.db.table_exists("CSKH Placement")
		else []
	)
	confirmations = (
		frappe.db.get_all(
			"CSKH Workday Confirmation",
			filters={"lead": lead},
			fields=[
				"name",
				"placement",
				"work_item",
				"check_date",
				"confirmed_days",
				"previous_confirmed_days",
				"is_decrease_correction",
				"correction_reason",
				"employment_status",
				"verified_by",
				"verified_at",
				"source_type",
				"basis_note",
			],
			order_by="check_date desc, creation desc",
		)
		if frappe.db.table_exists("CSKH Workday Confirmation")
		else []
	)
	milestones = (
		frappe.db.get_all(
			"CSKH Milestone Event",
			filters={"lead": lead},
			fields=[
				"name",
				"placement",
				"work_item",
				"source_confirmation",
				"status",
				"confirmed_days_at_milestone",
				"achieved_date",
				"confirmed_at",
				"confirmed_by",
				"credited_owner",
				"is_late_post_resignation",
				"void_or_adjust_reason",
			],
			order_by="confirmed_at desc",
		)
		if frappe.db.table_exists("CSKH Milestone Event")
		else []
	)
	wi_names = [c["name"] for c in cycles]
	assignment_hist = (
		frappe.db.get_all(
			"CSKH Assignment History",
			filters={"work_item": ["in", wi_names]} if wi_names else {"work_item": ""},
			fields=["name", "work_item", "action", "from_user", "to_user", "actor", "event_at", "reason"],
			order_by="event_at desc",
		)
		if wi_names
		else []
	)
	audit_events = (
		frappe.db.get_all(
			"CSKH Audit Event",
			filters={"lead": lead},
			fields=[
				"name",
				"entity_type",
				"entity_name",
				"event_type",
				"actor",
				"occurred_at",
				"reason",
				"before_json",
				"after_json",
			],
			order_by="occurred_at desc",
		)
		if frappe.db.table_exists("CSKH Audit Event") and role_profile in ("system", "team")
		else []
	)

	return {
		"worker": {
			"lead": lead_doc.name,
			"worker_code": getattr(lead_doc, "cskh_worker_code", None) or f"WKR-{lead_doc.name}",
			"full_name": lead_doc.lead_name or lead_doc.first_name,
			"primary_phone": to_national_vn_phone(lead_doc.mobile_no),
			"raw_phone_initial": getattr(lead_doc, "cskh_raw_phone_initial", None),
			"initial_source_group": getattr(lead_doc, "cskh_initial_source_group", None),
			"initial_source_detail": getattr(lead_doc, "cskh_initial_source_detail", None) or lead_doc.source,
			"initial_referrer": getattr(lead_doc, "cskh_initial_referrer", None),
			"birth_year": cint(getattr(lead_doc, "cskh_birth_year", 0)) or None,
			"gender": getattr(lead_doc, "cskh_gender", None),
			"current_area": getattr(lead_doc, "cskh_current_area", None),
			"do_not_contact": bool(cint(getattr(lead_doc, "cskh_do_not_contact", 0))),
			"lifecycle_state": getattr(lead_doc, "cskh_lifecycle_state", None),
			"recare_eligible_from": str(getattr(lead_doc, "cskh_recare_eligible_from", "")) or None,
			"phones": phones,
		},
		"active_cycle": next((c for c in cycles if c["status"] in ACTIVE_WORK_ITEM_STATES), None),
		"cycles": cycles,
		"interviews": interviews,
		"joining_appointments": joining_appts,
		"placements": placements,
		"workday_confirmations": confirmations,
		"milestones": milestones,
		"assignment_history": assignment_hist,
		"audit_events": audit_events,
	}
