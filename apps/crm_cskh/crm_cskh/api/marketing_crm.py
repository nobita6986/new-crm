"""Whitelisted RPC endpoints for CRM Marketing (`crm_cskh.api.marketing_crm.*`).

Implements the full canonical API contract published in
`docs/marketing-worker-care/api-contract-and-status-catalog.md`:
1. Catalog & Worker Dossier (`get_status_catalog`, `save_referrer`, `list_referrers`,
   `save_receiving_unit`, `list_receiving_units`, `get_worker_dossier`)
2. Multi-format Import `.xlsx`/`.xls`/`.csv` & Conflict Queue (`upload_marketing_import_file`,
   `inspect_import_file`, `preview_marketing_import`, `confirm_marketing_import`,
   `get_import_batch_detail`, `download_import_errors`, `resume_import_batch`,
   `rollback_import_batch`, `list_phone_conflicts`, `resolve_phone_conflict`)
3. CareCycle, Contact Log, Transfer & DNC (`list_care_queue`, `record_contact_log`,
   `edit_contact_note`, `transfer_care_cycle`, `reopen_dnc_worker`)
4. Interview, Joining Appointment, Actual Placement & `>= 8`-Day Milestone (`schedule_interview`,
   `reschedule_interview`, `record_interview_outcome`, `schedule_joining_appointment`,
   `update_joining_appointment`, `confirm_actual_placement`, `record_workday_confirmation`,
   `record_resignation`, `adjust_milestone`, `open_new_care_cycle`)
5. Per-CSKH Overview, Cohort A/B/C/D, Drilldown & `.xlsx` Export (`get_cskh_overview`,
   `get_placement_cohort_report`, `get_marketing_drilldown`, `export_marketing_excel`,
   `download_marketing_export`)
"""

from __future__ import annotations

import json

import frappe

from crm_cskh.api._params import parse_bool, parse_int
from crm_cskh.api.workflow import _reject_spoofed_identity_fields, _require_post, _run_with_tx_retry
from crm_cskh.p1_permissions import ROLE_ADMIN, _is_leader, _is_staff, _is_system, _roles, _team_bounds
from crm_cskh.p2_permissions import ROLE_BOD
from crm_cskh.services import (
	lead_sources,
	marketing_import,
	marketing_placement,
	marketing_reporting,
	read_model,
	source_assignment,
)
from crm_cskh.services.errors import Forbidden, InvalidRequest


def _parse_json_dict_or_none(raw: object, field: str) -> dict | None:
	if raw is None or raw == "":
		return None
	if isinstance(raw, dict):
		return raw
	if isinstance(raw, str):
		try:
			parsed = json.loads(raw)
		except Exception as exc:
			raise InvalidRequest(f"Tham số '{field}' phải là đối tượng JSON hợp lệ.") from exc
		if not isinstance(parsed, dict):
			raise InvalidRequest(f"Tham số '{field}' phải là đối tượng JSON.")
		return parsed
	raise InvalidRequest(f"Tham số '{field}' không hợp lệ.")


def _parse_json_list_or_none(raw: object, field: str) -> list[str] | None:
	if raw is None or raw == "":
		return None
	if isinstance(raw, list):
		return [str(x).strip() for x in raw if str(x).strip()]
	if isinstance(raw, str):
		s = raw.strip()
		if s.startswith("["):
			try:
				parsed = json.loads(s)
			except Exception as exc:
				raise InvalidRequest(f"Tham số '{field}' phải là danh sách JSON hợp lệ.") from exc
			if not isinstance(parsed, list):
				raise InvalidRequest(f"Tham số '{field}' phải là danh sách.")
			return [str(x).strip() for x in parsed if str(x).strip()]
		return [part.strip() for part in s.split(",") if part.strip()]
	raise InvalidRequest(f"Tham số '{field}' không hợp lệ.")


# ---------------------------------------------------------------------------
# 3.1 Catalog & Worker Dossier
# ---------------------------------------------------------------------------


@frappe.whitelist(methods=["GET"])
def get_status_catalog(**kwargs):
	_reject_spoofed_identity_fields(kwargs)
	user = frappe.session.user
	if not user or user == "Guest":
		raise Forbidden("Bạn cần đăng nhập để truy cập danh mục trạng thái.")
	roles = _roles(user)
	is_admin = _is_system(user) or ROLE_ADMIN in roles
	is_leader_role = _is_leader(user)
	is_scoped_leader = bool(is_leader_role and (_team_bounds(user) is not None))
	is_mgr = is_admin or is_scoped_leader
	is_staff_u = _is_staff(user) or (is_leader_role and not is_scoped_leader)
	is_bod = ROLE_BOD in roles
	if not (is_admin or is_mgr or is_staff_u or is_bod):
		raise Forbidden("Tài khoản không có quyền truy cập CRM Marketing.")
	role_profile = "system" if is_admin else ("team" if is_mgr else ("self" if is_staff_u else "bod"))

	return {
		"role_profile": role_profile,
		"permissions": {
			"can_manage_team": bool(is_mgr),
			"can_import_company": bool(is_mgr),
			"can_import_self_sourced": bool(is_mgr or is_staff_u),
			"can_resolve_conflict": bool(is_mgr),
			"can_adjust_milestone": bool(is_mgr),
			"can_reopen_dnc": bool(is_admin),
			"can_manage_catalog": bool(is_admin),
			"can_assign_by_source": bool(is_mgr),
			"can_export": True,
			"allow_pii": role_profile != "bod",
		},
		"source_groups": [
			{"code": "facebook_ads", "label_vi": "Quảng cáo Facebook"},
			{"code": "tiktok_ads", "label_vi": "Quảng cáo TikTok"},
			{"code": "ctv_referral", "label_vi": "Cộng tác viên (CTV)"},
			{"code": "resigned_recare", "label_vi": "Lao động đã nghỉ chăm lại"},
			{"code": "self_sourced", "label_vi": "CSKH tự khai thác"},
			{"code": "other", "label_vi": "Nguồn khác"},
		],
		"lead_sources": lead_sources.list_lead_sources_summary(actor=user),
		"source_assignment_modes": list(source_assignment.VALID_ASSIGNMENT_MODES),
		"worker_stages": [
			{"code": "new_contact", "label_vi": "Mới tiếp nhận"},
			{"code": "consulting", "label_vi": "Đang chăm sóc"},
			{"code": "interview_scheduled", "label_vi": "Hẹn phỏng vấn"},
			{"code": "interview_passed", "label_vi": "Đạt phỏng vấn"},
			{"code": "joining_scheduled", "label_vi": "Hẹn nhận việc"},
			{"code": "working_monitoring", "label_vi": "Đã nhận việc — Đang theo dõi mốc >=8 ngày"},
			{"code": "completed_7_days", "label_vi": "Đã đạt trên 7 ngày (>= 8 ngày xác nhận)"},
			{"code": "resigned_before_milestone", "label_vi": "Nghỉ trước mốc trên 7 ngày"},
			{"code": "cycle_closed", "label_vi": "Đã đóng đợt chăm sóc"},
		],
		"interview_statuses": list(marketing_placement.VALID_INTERVIEW_STATUSES),
		"joining_statuses": list(marketing_placement.VALID_JOINING_STATUSES),
		"confirmation_sources": list(marketing_placement.VALID_CONFIRMATION_SOURCES),
		"cohort_buckets": [
			{"code": "A", "label_vi": "Đã xác nhận đạt trên 7 ngày (>= 8 ngày đi làm thực tế)"},
			{"code": "B", "label_vi": "Đã nghỉ trước mốc trên 7 ngày (đã có kết luận)"},
			{"code": "C", "label_vi": "Đang làm, chưa tới hạn kiểm tra mốc"},
			{"code": "D", "label_vi": "Đã tới hạn / nghỉ chưa rõ số ngày, chưa xác minh mốc"},
		],
		"min_milestone_confirmed_workdays": marketing_placement.MIN_MILESTONE_CONFIRMED_WORKDAYS,
	}


@frappe.whitelist(methods=["GET"])
def list_lead_sources(source_group=None, search=None, page=1, page_size=100, **kwargs):
	"""List Sourcing Channels from `CRM Lead Source` (0-PII safe for BOD)."""
	_reject_spoofed_identity_fields(kwargs)
	return lead_sources.list_lead_sources(
		source_group=source_group,
		search=search,
		page=parse_int(page, minimum=1, field="page"),
		page_size=parse_int(page_size, minimum=1, maximum=200, field="page_size"),
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["POST"])
def create_lead_source(source_name=None, source_group=None, **kwargs):
	"""Create a manual Sourcing Channel in `CRM Lead Source` (server-gated by `can_manage_catalog`)."""
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: lead_sources.create_lead_source(
			source_name=source_name,
			source_group=source_group,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def save_referrer(
	referrer_code=None,
	full_name=None,
	phone=None,
	status="Active",
	team_scope=None,
	note=None,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.save_referrer(
			referrer_code=referrer_code,
			full_name=full_name,
			phone=phone,
			status=status,
			team_scope=team_scope,
			note=note,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["GET"])
def list_referrers(status="Active", search=None, page=1, page_size=50, **kwargs):
	_reject_spoofed_identity_fields(kwargs)
	return marketing_placement.list_referrers(
		status=status,
		search=search,
		page=parse_int(page, minimum=1, field="page"),
		page_size=parse_int(page_size, minimum=1, maximum=200, field="page_size"),
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["POST"])
def save_receiving_unit(
	unit_code=None,
	unit_name=None,
	industrial_zone=None,
	province_district=None,
	requires_interview=True,
	milestone_check_offset_days=8,
	care_reminder_offsets_csv="1,3,7",
	workday_rule_note=None,
	status="Active",
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.save_receiving_unit(
			unit_code=unit_code,
			unit_name=unit_name,
			industrial_zone=industrial_zone,
			province_district=province_district,
			requires_interview=requires_interview,
			milestone_check_offset_days=milestone_check_offset_days,
			care_reminder_offsets_csv=care_reminder_offsets_csv,
			workday_rule_note=workday_rule_note,
			status=status,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["GET"])
def list_receiving_units(status="Active", search=None, page=1, page_size=50, **kwargs):
	_reject_spoofed_identity_fields(kwargs)
	return marketing_placement.list_receiving_units(
		status=status,
		search=search,
		page=parse_int(page, minimum=1, field="page"),
		page_size=parse_int(page_size, minimum=1, maximum=200, field="page_size"),
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["GET"])
def get_worker_dossier(lead=None, work_item=None, **kwargs):
	_reject_spoofed_identity_fields(kwargs)
	return marketing_placement.get_worker_dossier(lead=lead, work_item=work_item, actor=frappe.session.user)


@frappe.whitelist(methods=["GET"])
def lookup_phone(phone=None, **kwargs):
	"""Canonical phone lookup returning master profile, current cycle, historical cycles, and 0-PII protection."""
	_reject_spoofed_identity_fields(kwargs)
	from crm_cskh.services import worker_marketing_ui

	return worker_marketing_ui.lookup_worker_by_phone(phone=phone, actor=frappe.session.user)


@frappe.whitelist(methods=["GET"])
def worker_profile(work_item=None, lead=None, phone=None, **kwargs):
	"""Canonical worker profile & dossier view combining v6 relational tables and UI dates/cycle summaries."""
	_reject_spoofed_identity_fields(kwargs)
	from crm_cskh.services import worker_marketing_ui

	return worker_marketing_ui.get_worker_care_profile(
		work_item=work_item,
		lead=lead,
		phone=phone,
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["POST"])
def lifecycle_action(
	work_item=None,
	action_type=None,
	interview_date=None,
	interview_time=None,
	interview_location=None,
	interview_status=None,
	actual_interview_date=None,
	skip_interview_reason=None,
	reschedule_reason=None,
	expected_join_date=None,
	joining_status=None,
	target_factory=None,
	target_industrial_zone=None,
	target_position=None,
	actual_start_date=None,
	actual_position=None,
	check_date=None,
	confirmed_workdays=None,
	confirmation_source=None,
	evidence_note=None,
	decrease_reason=None,
	working_status=None,
	leave_date=None,
	leave_reason=None,
	recare_eligible_date=None,
	close_cycle=False,
	next_action_due=None,
	next_action_text=None,
	cycle_source=None,
	source_group=None,
	source_detail=None,
	lead_source=None,
	campaign=None,
	referrer=None,
	target_assignee=None,
	override_dnc=False,
	milestone_event_id=None,
	milestone_action=None,
	new_achieved_date=None,
	note=None,
	idempotency_key=None,
	**kwargs,
):
	"""Unified lifecycle dispatcher writing directly into canonical `marketing_crm` tables."""
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	from crm_cskh.services import worker_marketing_ui

	return _run_with_tx_retry(
		lambda: worker_marketing_ui.execute_lifecycle_action(
			work_item=work_item,
			action_type=action_type,
			interview_date=interview_date,
			interview_time=interview_time,
			interview_location=interview_location,
			interview_status=interview_status,
			actual_interview_date=actual_interview_date,
			skip_interview_reason=skip_interview_reason,
			reschedule_reason=reschedule_reason,
			expected_join_date=expected_join_date,
			joining_status=joining_status,
			target_factory=target_factory,
			target_industrial_zone=target_industrial_zone,
			target_position=target_position,
			actual_start_date=actual_start_date,
			actual_position=actual_position,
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
			next_action_due=next_action_due,
			next_action_text=next_action_text,
			cycle_source=cycle_source,
			source_group=source_group,
			source_detail=source_detail,
			lead_source=lead_source,
			campaign=campaign,
			referrer=referrer,
			target_assignee=target_assignee,
			override_dnc=override_dnc,
			milestone_event_id=milestone_event_id,
			milestone_action=milestone_action,
			new_achieved_date=new_achieved_date,
			note=note,
			idempotency_key=idempotency_key,
			actor=frappe.session.user,
		)
	)


# ---------------------------------------------------------------------------
# 3.2 Multi-format Import (.xlsx / .xls / .csv) & Conflict Queue
# ---------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def upload_marketing_import_file(file_name=None, content_base64=None, **kwargs):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	uploaded = None
	req_obj = getattr(getattr(frappe, "local", None), "request", None)
	files_obj = getattr(req_obj, "files", None)
	if files_obj and "file" in files_obj:
		f = files_obj["file"]
		file_name = file_name or getattr(f, "filename", None)
		uploaded = f.read()
	elif content_base64:
		import base64

		uploaded = base64.b64decode(str(content_base64))
	if not uploaded or not file_name:
		raise InvalidRequest("Vui lòng chọn tệp .xlsx, .xls hoặc .csv hợp lệ để tải lên.")
	return marketing_import.upload_marketing_file(
		file_name=str(file_name),
		content=uploaded,
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["GET"])
def inspect_import_file(
	file_name=None,
	sheet_name=None,
	header_row=None,
	has_header=None,
	csv_delimiter=None,
	csv_encoding=None,
	**kwargs,
):
	_reject_spoofed_identity_fields(kwargs)
	hr = (
		parse_int(header_row, minimum=0, maximum=50, field="header_row")
		if header_row not in (None, "")
		else None
	)
	hh = parse_bool(has_header, default=True, field="has_header") if has_header not in (None, "") else None
	return marketing_import.inspect_import_file(
		str(file_name or ""),
		sheet_name=sheet_name,
		header_row=hr,
		has_header=hh,
		csv_delimiter=csv_delimiter,
		csv_encoding=csv_encoding,
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["POST"])
def preview_marketing_import(
	file_name=None,
	mapping=None,
	sheet_name=None,
	header_row=None,
	has_header=None,
	csv_delimiter=None,
	csv_encoding=None,
	accept_missing_zero_suggestion=False,
	source_group=None,
	source_detail=None,
	lead_source=None,
	campaign=None,
	referrer=None,
	assignment_mode=None,
	assignment_targets=None,
	open_recare_for_resigned=False,
	idempotency_key=None,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	parsed_map = _parse_json_dict_or_none(mapping, "mapping") or {}
	parsed_targets = _parse_json_list_or_none(assignment_targets, "assignment_targets")
	hr = (
		parse_int(header_row, minimum=0, maximum=50, field="header_row")
		if header_row not in (None, "")
		else None
	)
	hh = parse_bool(has_header, default=True, field="has_header") if has_header not in (None, "") else None
	return _run_with_tx_retry(
		lambda: marketing_import.preview_marketing_import(
			file_name=str(file_name or ""),
			mapping=parsed_map,
			sheet_name=sheet_name,
			header_row=hr,
			has_header=hh,
			csv_delimiter=csv_delimiter,
			csv_encoding=csv_encoding,
			accept_missing_zero_suggestion=parse_bool(
				accept_missing_zero_suggestion, default=False, field="accept_missing_zero_suggestion"
			),
			source_group=source_group,
			source_detail=source_detail,
			lead_source=lead_source,
			campaign=campaign,
			referrer=referrer,
			assignment_mode=assignment_mode,
			assignment_targets=parsed_targets,
			open_recare_for_resigned=parse_bool(
				open_recare_for_resigned, default=False, field="open_recare_for_resigned"
			),
			idempotency_key=idempotency_key,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["GET"])
def list_import_batches(status=None, page=1, page_size=20, **kwargs):
	_reject_spoofed_identity_fields(kwargs)
	return marketing_import.list_marketing_import_batches(
		status=status,
		page=parse_int(page, minimum=1, field="page"),
		page_size=parse_int(page_size, minimum=1, maximum=100, field="page_size"),
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["POST"])
def confirm_marketing_import(batch_id=None, confirm_token=None, idempotency_key=None, **kwargs):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_import.confirm_marketing_import(
			str(batch_id or ""),
			confirm_token=confirm_token or idempotency_key,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["GET"])
def get_import_batch_detail(batch_id=None, row_outcome=None, page=1, page_size=50, **kwargs):
	_reject_spoofed_identity_fields(kwargs)
	return marketing_import.get_import_batch_detail(
		str(batch_id or ""),
		row_outcome=row_outcome,
		page=parse_int(page, minimum=1, field="page"),
		page_size=parse_int(page_size, minimum=1, maximum=200, field="page_size"),
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["GET"])
def download_import_errors(batch_id=None, export_format="xlsx", **kwargs):
	_reject_spoofed_identity_fields(kwargs)
	res = marketing_import.build_import_error_export(
		str(batch_id or ""),
		export_format=str(export_format or "xlsx"),
		actor=frappe.session.user,
	)
	frappe.response["filename"] = res["file_name"]
	frappe.response["filecontent"] = res["content"]
	frappe.response["type"] = "download"
	return res


@frappe.whitelist(methods=["POST"])
def resume_import_batch(batch_id=None, confirm_token=None, **kwargs):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_import.confirm_marketing_import(
			str(batch_id or ""),
			confirm_token=confirm_token,
			resume_only=True,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def rollback_import_batch(batch_id=None, reason=None, **kwargs):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_import.rollback_untouched_batch_records(
			str(batch_id or ""),
			reason=str(reason or ""),
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["GET"])
def list_phone_conflicts(status="pending", import_batch=None, page=1, page_size=20, **kwargs):
	_reject_spoofed_identity_fields(kwargs)
	return marketing_import.list_phone_conflicts(
		status=status,
		import_batch=import_batch,
		page=parse_int(page, minimum=1, field="page"),
		page_size=parse_int(page_size, minimum=1, maximum=100, field="page_size"),
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["POST"])
def resolve_phone_conflict(
	conflict_id=None,
	resolution_action=None,
	reason=None,
	open_cycle=False,
	assigned_to=None,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_import.resolve_phone_conflict(
			str(conflict_id or ""),
			resolution_action=str(resolution_action or ""),
			reason=str(reason or ""),
			open_cycle=parse_bool(open_cycle, default=False, field="open_cycle"),
			assigned_to=assigned_to,
			actor=frappe.session.user,
		)
	)


# ---------------------------------------------------------------------------
# 3.3 CareCycle Queue, Contact Log, Note Amendment, Transfer & DNC Reopen
# ---------------------------------------------------------------------------


@frappe.whitelist(methods=["GET"])
def list_care_queue(
	queue_key="all",
	status=None,
	campaign=None,
	assignee=None,
	source=None,
	source_group=None,
	source_detail=None,
	source_mode=None,
	search=None,
	sort="priority",
	page=1,
	page_size=20,
	**kwargs,
):
	_reject_spoofed_identity_fields(kwargs)
	return read_model.list_work_items(
		page=page,
		page_size=page_size,
		status=status,
		care_state=queue_key,
		campaign=campaign,
		assignee=assignee,
		source=source,
		source_group=source_group,
		source_detail=source_detail,
		source_mode=source_mode,
		search=search,
		sort=sort,
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["GET"])
def list_assignable_records(
	source=None,
	source_mode="cycle",
	source_group=None,
	source_detail=None,
	import_batch=None,
	campaign=None,
	record_type="queued",
	search=None,
	page=1,
	page_size=50,
	**kwargs,
):
	"""List unassigned or team-owned records filterable by Sourcing Channel / import batch (campaign-free supported)."""
	_reject_spoofed_identity_fields(kwargs)
	return source_assignment.list_assignable_records(
		source=source,
		source_mode=source_mode,
		source_group=source_group,
		source_detail=source_detail,
		import_batch=import_batch,
		campaign=campaign,
		record_type=record_type,
		search=search,
		page=parse_int(page, minimum=1, field="page"),
		page_size=parse_int(page_size, minimum=1, maximum=200, field="page_size"),
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["POST"])
def assign_by_source(
	assignment_mode=None,
	target_user=None,
	assignment_targets=None,
	work_items=None,
	leads=None,
	import_batch=None,
	source=None,
	source_mode="cycle",
	source_group=None,
	source_detail=None,
	campaign=None,
	record_type=None,
	cycle_source=None,
	cycle_source_group=None,
	cycle_source_detail=None,
	open_recare_for_resigned=False,
	reason=None,
	max_records=500,
	dry_run=False,
	idempotency_key=None,
	**kwargs,
):
	"""Assign selected records or a source/batch pool via `explicit_user` or `round_robin` without requiring `campaign`."""
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	parsed_targets = _parse_json_list_or_none(assignment_targets, "assignment_targets")
	parsed_wis = _parse_json_list_or_none(work_items, "work_items")
	parsed_leads = _parse_json_list_or_none(leads, "leads")
	return _run_with_tx_retry(
		lambda: source_assignment.assign_by_source(
			assignment_mode=assignment_mode,
			target_user=target_user,
			assignment_targets=parsed_targets,
			work_items=parsed_wis,
			leads=parsed_leads,
			import_batch=import_batch,
			source=source,
			source_mode=source_mode,
			source_group=source_group,
			source_detail=source_detail,
			campaign=campaign,
			record_type=record_type,
			cycle_source=cycle_source,
			cycle_source_group=cycle_source_group,
			cycle_source_detail=cycle_source_detail,
			open_recare_for_resigned=open_recare_for_resigned,
			reason=reason,
			max_records=max_records,
			dry_run=dry_run,
			idempotency_key=idempotency_key,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["GET"])
def list_source_assignment_runs(source=None, import_batch=None, page=1, page_size=20, **kwargs):
	"""List source-based assignment audit runs (`Admin`: global, `Sales Manager`: own team, `BOD`: 0-PII aggregate only)."""
	_reject_spoofed_identity_fields(kwargs)
	return source_assignment.list_source_assignment_runs(
		source=source,
		import_batch=import_batch,
		page=parse_int(page, minimum=1, field="page"),
		page_size=parse_int(page_size, minimum=1, maximum=100, field="page_size"),
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["POST"])
def record_contact_log(
	work_item=None,
	channel="phone_call",
	outcome_code=None,
	occurred_at=None,
	note=None,
	next_followup_at=None,
	next_task_type="callback",
	pause_reason=None,
	pause_review_date=None,
	close_cycle=False,
	completion_reason=None,
	request_id=None,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.record_contact_log(
			work_item=str(work_item or ""),
			channel=channel,
			outcome_code=str(outcome_code or ""),
			occurred_at=occurred_at,
			note=note,
			next_followup_at=next_followup_at,
			next_task_type=next_task_type,
			pause_reason=pause_reason,
			pause_review_date=pause_review_date,
			close_cycle=close_cycle,
			completion_reason=completion_reason,
			request_id=request_id,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def edit_contact_note(attempt_id=None, new_note=None, reason=None, request_id=None, **kwargs):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.edit_contact_note(
			attempt_id=str(attempt_id or ""),
			new_note=str(new_note or ""),
			reason=str(reason or ""),
			request_id=request_id,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def transfer_care_cycle(work_item=None, to_user=None, reason=None, request_id=None, **kwargs):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.transfer_care_cycle(
			work_item=str(work_item or ""),
			to_user=str(to_user or ""),
			reason=str(reason or ""),
			request_id=request_id,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def reopen_dnc_worker(
	lead=None,
	reason=None,
	new_basis=None,
	open_new_cycle=False,
	campaign=None,
	source_group=None,
	source_detail=None,
	lead_source=None,
	assigned_to=None,
	request_id=None,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.reopen_dnc_worker(
			lead=str(lead or ""),
			reason=str(reason or ""),
			new_basis=str(new_basis or ""),
			open_new_cycle=open_new_cycle,
			campaign=campaign,
			source_group=source_group,
			source_detail=source_detail,
			lead_source=lead_source,
			assigned_to=assigned_to,
			request_id=request_id,
			actor=frappe.session.user,
		)
	)


# ---------------------------------------------------------------------------
# 3.4 Interview, Joining Appointment, Actual Placement & >=8-Day Milestone
# ---------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def schedule_interview(
	work_item=None,
	scheduled_at=None,
	receiving_company=None,
	receiving_unit=None,
	industrial_zone=None,
	location=None,
	idempotency_key=None,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.schedule_interview(
			work_item=str(work_item or ""),
			scheduled_at=str(scheduled_at or ""),
			receiving_company=receiving_company,
			receiving_unit=receiving_unit,
			industrial_zone=industrial_zone,
			location=location,
			idempotency_key=idempotency_key,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def reschedule_interview(appointment_id=None, new_scheduled_at=None, reason=None, **kwargs):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.reschedule_interview(
			appointment_id=str(appointment_id or ""),
			new_scheduled_at=str(new_scheduled_at or ""),
			reason=str(reason or ""),
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def record_interview_outcome(
	appointment_id=None,
	status=None,
	attended_at=None,
	reason=None,
	close_cycle=False,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.record_interview_outcome(
			appointment_id=str(appointment_id or ""),
			status=str(status or ""),
			attended_at=attended_at,
			reason=reason,
			close_cycle=close_cycle,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def schedule_joining_appointment(
	work_item=None,
	expected_start_date=None,
	receiving_company=None,
	receiving_unit=None,
	industrial_zone=None,
	position_shift=None,
	interview_appointment=None,
	skip_interview_reason=None,
	idempotency_key=None,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.schedule_joining_appointment(
			work_item=str(work_item or ""),
			expected_start_date=str(expected_start_date or ""),
			receiving_company=receiving_company,
			receiving_unit=receiving_unit,
			industrial_zone=industrial_zone,
			position_shift=position_shift,
			interview_appointment=interview_appointment,
			skip_interview_reason=skip_interview_reason,
			idempotency_key=idempotency_key,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def update_joining_appointment(
	joining_appointment_id=None,
	action=None,
	new_expected_start_date=None,
	new_receiving_company=None,
	new_receiving_unit=None,
	new_industrial_zone=None,
	reason=None,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.update_joining_appointment(
			joining_appointment_id=str(joining_appointment_id or ""),
			action=str(action or ""),
			new_expected_start_date=new_expected_start_date,
			new_receiving_company=new_receiving_company,
			new_receiving_unit=new_receiving_unit,
			new_industrial_zone=new_industrial_zone,
			reason=str(reason or ""),
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def confirm_actual_placement(
	work_item=None,
	actual_start_date=None,
	joining_appointment=None,
	receiving_company=None,
	receiving_unit=None,
	industrial_zone=None,
	position_shift=None,
	worked_day_one=False,
	day_one_source_type="worker_self_report",
	day_one_basis_note=None,
	idempotency_key=None,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.confirm_actual_placement(
			work_item=str(work_item or ""),
			actual_start_date=str(actual_start_date or ""),
			joining_appointment=joining_appointment,
			receiving_company=receiving_company,
			receiving_unit=receiving_unit,
			industrial_zone=industrial_zone,
			position_shift=position_shift,
			worked_day_one=worked_day_one,
			day_one_source_type=day_one_source_type,
			day_one_basis_note=day_one_basis_note,
			idempotency_key=idempotency_key,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def record_workday_confirmation(
	placement=None,
	check_date=None,
	confirmed_days=None,
	employment_status="working",
	source_type="worker_self_report",
	basis_note=None,
	correction_reason=None,
	achieved_date=None,
	resigned_date=None,
	resignation_reason=None,
	conclusive_early_resignation=True,
	achieved_before_resignation_basis=None,
	idempotency_key=None,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.record_workday_confirmation(
			placement=str(placement or ""),
			check_date=str(check_date or ""),
			confirmed_days=confirmed_days,
			employment_status=employment_status,
			source_type=source_type,
			basis_note=str(basis_note or ""),
			correction_reason=correction_reason,
			achieved_date=achieved_date,
			resigned_date=resigned_date,
			resignation_reason=resignation_reason,
			conclusive_early_resignation=conclusive_early_resignation,
			achieved_before_resignation_basis=achieved_before_resignation_basis,
			idempotency_key=idempotency_key,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def record_resignation(
	placement=None,
	resigned_date=None,
	reason=None,
	conclusive_early_resignation=True,
	recare_eligible_from=None,
	close_cycle=True,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.record_resignation(
			placement=str(placement or ""),
			resigned_date=str(resigned_date or ""),
			reason=str(reason or ""),
			conclusive_early_resignation=conclusive_early_resignation,
			recare_eligible_from=recare_eligible_from,
			close_cycle=close_cycle,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def adjust_milestone(
	milestone_event_id=None,
	action=None,
	reason=None,
	new_achieved_date=None,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.adjust_milestone(
			milestone_event_id=str(milestone_event_id or ""),
			action=str(action or ""),
			reason=str(reason or ""),
			new_achieved_date=new_achieved_date,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["POST"])
def open_new_care_cycle(
	lead=None,
	reason_type="resigned_recare",
	reason=None,
	campaign=None,
	source_group=None,
	source_detail=None,
	lead_source=None,
	referrer=None,
	assigned_to=None,
	transfer_date=None,
	target_factory=None,
	target_industrial_zone=None,
	request_id=None,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: marketing_placement.open_new_care_cycle(
			lead=str(lead or ""),
			reason_type=reason_type,
			reason=str(reason or ""),
			campaign=campaign,
			source_group=source_group,
			source_detail=source_detail,
			lead_source=lead_source,
			referrer=referrer,
			assigned_to=assigned_to,
			transfer_date=transfer_date,
			target_factory=target_factory,
			target_industrial_zone=target_industrial_zone,
			request_id=request_id,
			actor=frappe.session.user,
		)
	)


# ---------------------------------------------------------------------------
# 3.5 Per-CSKH Overview, Cohort A/B/C/D, Drilldown & .xlsx Export
# ---------------------------------------------------------------------------


@frappe.whitelist(methods=["GET"])
def get_cskh_overview(
	date_from=None,
	date_to=None,
	as_of=None,
	team=None,
	staff=None,
	source=None,
	source_mode=None,
	cycle_source_group=None,
	cycle_source_detail=None,
	source_group=None,
	source_detail=None,
	initial_source_group=None,
	initial_source_detail=None,
	campaign=None,
	referrer=None,
	receiving_unit=None,
	receiving_company=None,
	industrial_zone=None,
	**kwargs,
):
	_reject_spoofed_identity_fields(kwargs)
	return marketing_reporting.get_cskh_overview(
		date_from=date_from,
		date_to=date_to,
		as_of=as_of,
		team=team,
		staff=staff,
		source=source,
		source_mode=source_mode,
		cycle_source_group=cycle_source_group,
		cycle_source_detail=cycle_source_detail,
		source_group=source_group,
		source_detail=source_detail,
		initial_source_group=initial_source_group,
		initial_source_detail=initial_source_detail,
		campaign=campaign,
		referrer=referrer,
		receiving_unit=receiving_unit,
		receiving_company=receiving_company,
		industrial_zone=industrial_zone,
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["GET"])
def get_placement_cohort_report(
	date_from=None,
	date_to=None,
	as_of=None,
	team=None,
	staff=None,
	source=None,
	source_mode=None,
	cycle_source_group=None,
	cycle_source_detail=None,
	source_group=None,
	source_detail=None,
	initial_source_group=None,
	initial_source_detail=None,
	campaign=None,
	referrer=None,
	receiving_unit=None,
	receiving_company=None,
	industrial_zone=None,
	**kwargs,
):
	_reject_spoofed_identity_fields(kwargs)
	return marketing_reporting.get_placement_cohort_report(
		date_from=date_from,
		date_to=date_to,
		as_of=as_of,
		team=team,
		staff=staff,
		source=source,
		source_mode=source_mode,
		cycle_source_group=cycle_source_group,
		cycle_source_detail=cycle_source_detail,
		source_group=source_group,
		source_detail=source_detail,
		initial_source_group=initial_source_group,
		initial_source_detail=initial_source_detail,
		campaign=campaign,
		referrer=referrer,
		receiving_unit=receiving_unit,
		receiving_company=receiving_company,
		industrial_zone=industrial_zone,
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["GET"])
def get_marketing_drilldown(
	metric_key=None,
	staff_row=None,
	search=None,
	page=1,
	page_size=20,
	date_from=None,
	date_to=None,
	as_of=None,
	team=None,
	staff=None,
	source=None,
	source_mode=None,
	cycle_source_group=None,
	cycle_source_detail=None,
	source_group=None,
	source_detail=None,
	initial_source_group=None,
	initial_source_detail=None,
	campaign=None,
	referrer=None,
	receiving_unit=None,
	receiving_company=None,
	industrial_zone=None,
	**kwargs,
):
	_reject_spoofed_identity_fields(kwargs)
	return marketing_reporting.get_marketing_drilldown(
		metric_key=str(metric_key or ""),
		staff_row=staff_row,
		search=search,
		page=page,
		page_size=page_size,
		date_from=date_from,
		date_to=date_to,
		as_of=as_of,
		team=team,
		staff=staff,
		source=source,
		source_mode=source_mode,
		cycle_source_group=cycle_source_group,
		cycle_source_detail=cycle_source_detail,
		source_group=source_group,
		source_detail=source_detail,
		initial_source_group=initial_source_group,
		initial_source_detail=initial_source_detail,
		campaign=campaign,
		referrer=referrer,
		receiving_unit=receiving_unit,
		receiving_company=receiving_company,
		industrial_zone=industrial_zone,
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["POST"])
def export_marketing_excel(
	export_target="overview_per_cskh",
	metric_key=None,
	staff_row=None,
	search=None,
	date_from=None,
	date_to=None,
	as_of=None,
	team=None,
	staff=None,
	source=None,
	source_mode=None,
	cycle_source_group=None,
	cycle_source_detail=None,
	source_group=None,
	source_detail=None,
	initial_source_group=None,
	initial_source_detail=None,
	campaign=None,
	referrer=None,
	receiving_unit=None,
	receiving_company=None,
	industrial_zone=None,
	batch_size=None,
	**kwargs,
):
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	bs = (
		parse_int(batch_size, minimum=1, maximum=2000, field="batch_size")
		if batch_size not in (None, "")
		else None
	)
	res = _run_with_tx_retry(
		lambda: marketing_reporting.export_marketing_excel(
			export_target=export_target,
			metric_key=metric_key,
			staff_row=staff_row,
			search=search,
			date_from=date_from,
			date_to=date_to,
			as_of=as_of,
			team=team,
			staff=staff,
			source=source,
			source_mode=source_mode,
			cycle_source_group=cycle_source_group,
			cycle_source_detail=cycle_source_detail,
			source_group=source_group,
			source_detail=source_detail,
			initial_source_group=initial_source_group,
			initial_source_detail=initial_source_detail,
			campaign=campaign,
			referrer=referrer,
			receiving_unit=receiving_unit,
			receiving_company=receiving_company,
			industrial_zone=industrial_zone,
			batch_size=bs,
			actor=frappe.session.user,
		)
	)
	return {k: v for k, v in res.items() if k != "xlsx_bytes_for_internal_use"}


@frappe.whitelist(methods=["GET"])
def inspect_legacy_cycle_meta(**kwargs):
	"""Admin-only read-only inspection/audit of legacy `tabCSKH Marketing Cycle Meta` rows (`dry_run=True`)."""
	_reject_spoofed_identity_fields(kwargs)
	user = frappe.session.user
	if not user or user == "Guest":
		raise Forbidden("Bạn cần đăng nhập để kiểm tra dữ liệu lịch sử.")
	if not (_is_system(user) or ROLE_ADMIN in _roles(user)):
		raise Forbidden("Chỉ Quản trị viên hệ thống / CSKH CRM Admin mới được đối soát bảng lịch sử.")
	from crm_cskh.patches.v6_0 import marketing_crm_lifecycle

	return marketing_crm_lifecycle.reconcile_and_migrate_legacy_cycle_meta(dry_run=True)


@frappe.whitelist(methods=["GET"])
def download_marketing_export(job_id=None, **kwargs):
	_reject_spoofed_identity_fields(kwargs)
	res = marketing_reporting.download_marketing_export(
		job_id=str(job_id or ""),
		actor=frappe.session.user,
	)
	frappe.response["filename"] = res["file_name"]
	frappe.response["filecontent"] = res["content"]
	frappe.response["type"] = "download"
	return res
