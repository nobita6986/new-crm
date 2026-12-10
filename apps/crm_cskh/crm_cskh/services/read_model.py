"""Effective read-model projection, workflow queries, progress summary & DB reconciliation.

Implements `docs/data-model-p2.md`, `docs/attempt-immutability-correction.md`,
`docs/api-contract-p2.md` (§4.2, §4.3, §4.4, §4.13), and `docs/race-retry-reconciliation.md`.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import cint, get_datetime, get_system_timezone, getdate, now_datetime

from crm_cskh.api._params import parse_bool, parse_optional_str, parse_pagination
from crm_cskh.p1_models import OWNED_ACTIVE_WORK_ITEM_STATES
from crm_cskh.p2_models import ALL_WORK_ITEM_STATES, RESULT_GROUPS, VALID_CHANNELS
from crm_cskh.p2_permissions import (
	ROLE_ADMIN,
	_in_team,
	_is_leader,
	_is_staff,
	_is_system,
	_roles,
	assert_work_item_workflow_access,
	assert_workflow_actor,
	leader_authorized_work_item_sql,
	staff_authorized_work_item_sql,
)
from crm_cskh.services import bod_anonymizer, reporting, runtime_cache
from crm_cskh.services.errors import InvalidRequest
from crm_cskh.services.followup import get_open_followup_task, serialize_followup_task
from crm_cskh.services.policies import resolve_effective_policy


def _parse_json_dict(raw: str | None) -> dict:
	if not raw:
		return {}
	try:
		parsed = json.loads(raw)
	except (TypeError, ValueError):
		return {}
	return parsed if isinstance(parsed, dict) else {}


_ATTEMPT_PROJECTION_FIELDS = [
	"name",
	"work_item",
	"lead",
	"campaign",
	"ownership_event",
	"owner_at_attempt",
	"performed_by",
	"occurred_at",
	"recorded_at",
	"channel",
	"outcome_code",
	"outcome_label_snapshot",
	"outcome_group_snapshot",
	"outcome_version_snapshot",
	"contact_attempt_snapshot",
	"connected_snapshot",
	"interested_snapshot",
	"terminal_snapshot",
	"dnc_snapshot",
	"note",
	"call_log",
	"callback_task",
	"resolved_callback_task",
	"verification_status",
	"policy_name_snapshot",
	"policy_version_snapshot",
	"creation",
]

_CORRECTION_PROJECTION_FIELDS = [
	"name",
	"work_item",
	"attempt",
	"action",
	"status",
	"requested_by",
	"requested_at",
	"reason",
	"original_snapshot_json",
	"corrected_fields_json",
	"reviewed_by",
	"reviewed_at",
	"review_note",
	"creation",
]


def _attempt_projection_fields() -> list[str]:
	fields = list(_ATTEMPT_PROJECTION_FIELDS)
	for col in ("conversion_snapshot", "invalid_phone_snapshot", "complete_fields"):
		if runtime_cache.has_column("CSKH Contact Attempt", col):
			fields.append(col)
	return fields


def _project_attempts_rows(attempts: list, corrections: list) -> list[dict]:
	if not attempts:
		return []
	by_attempt: dict[str, list[dict]] = {}
	for corr in corrections:
		by_attempt.setdefault(corr.attempt, []).append(corr)

	projected: list[dict] = []
	for att in attempts:
		raw_conv = getattr(att, "conversion_snapshot", None)
		raw_inv = getattr(att, "invalid_phone_snapshot", None)
		raw_comp = getattr(att, "complete_fields", None)
		original = {
			"occurred_at": att.occurred_at,
			"channel": att.channel,
			"outcome_code": att.outcome_code,
			"outcome_label": att.outcome_label_snapshot,
			"outcome_group": att.outcome_group_snapshot,
			"outcome_version": cint(att.outcome_version_snapshot or 1),
			"is_contact_attempt": bool(cint(att.contact_attempt_snapshot)),
			"is_connected": bool(cint(att.connected_snapshot)),
			"is_interested": bool(cint(att.interested_snapshot)),
			"is_terminal": bool(cint(att.terminal_snapshot)),
			"is_do_not_contact": bool(cint(att.dnc_snapshot)),
			"is_conversion": (
				bool(cint(raw_conv))
				if raw_conv is not None
				else str(att.outcome_code or "").lower() == "converted"
			),
			"is_invalid_phone": (
				bool(cint(raw_inv))
				if raw_inv is not None
				else str(att.outcome_code or "").lower() == "wrong_number"
			),
			"complete_fields": True if raw_comp is None else bool(cint(raw_comp)),
			"note": att.note or "",
			"call_log": att.call_log,
		}
		effective = dict(original)
		is_voided = False
		has_approved_correction = False
		pending_count = 0

		att_corrs = by_attempt.get(att.name, [])
		# Apply approved overlays in approval chronological order
		approved_corrs = sorted(
			(c for c in att_corrs if c.status == "approved"),
			key=lambda c: (str(c.reviewed_at or c.creation), c.name),
		)
		for c in att_corrs:
			if c.status == "pending":
				pending_count += 1

		for corr in approved_corrs:
			has_approved_correction = True
			if corr.action == "void":
				is_voided = True
			elif corr.action == "restore":
				is_voided = False
			elif corr.action == "correct":
				patch = _parse_json_dict(corr.corrected_fields_json)
				if patch.get("occurred_at"):
					effective["occurred_at"] = get_datetime(patch["occurred_at"])
				if patch.get("channel"):
					effective["channel"] = patch["channel"]
				if "note" in patch and patch["note"] is not None:
					effective["note"] = patch["note"]
				if "call_log" in patch:
					effective["call_log"] = patch["call_log"] or None
				if patch.get("outcome_code"):
					effective["outcome_code"] = patch["outcome_code"]
					if "outcome_label" in patch:
						effective["outcome_label"] = patch["outcome_label"]
					if "outcome_group" in patch:
						effective["outcome_group"] = patch["outcome_group"]
					if "outcome_version" in patch:
						effective["outcome_version"] = cint(patch["outcome_version"] or 1)
					for b_key in (
						"is_contact_attempt",
						"is_connected",
						"is_interested",
						"is_terminal",
						"is_do_not_contact",
						"is_conversion",
						"is_invalid_phone",
					):
						if b_key in patch:
							effective[b_key] = bool(cint(patch[b_key]))
					if "is_conversion" not in patch:
						effective["is_conversion"] = (
							str(effective["outcome_code"] or "").lower() == "converted"
						)
					if "is_invalid_phone" not in patch:
						effective["is_invalid_phone"] = (
							str(effective["outcome_code"] or "").lower() == "wrong_number"
						)
				for extra_b in ("is_conversion", "is_invalid_phone", "complete_fields"):
					if extra_b in patch:
						effective[extra_b] = bool(cint(patch[extra_b]))

		serialized_corrs = [
			{
				"correction_id": c.name,
				"action": c.action,
				"status": c.status,
				"requested_by": c.requested_by,
				"requested_at": c.requested_at,
				"reason": c.reason,
				"corrected_fields": _parse_json_dict(c.corrected_fields_json),
				"reviewed_by": c.reviewed_by,
				"reviewed_at": c.reviewed_at,
				"review_note": c.review_note,
			}
			for c in att_corrs
		]

		projected.append(
			{
				"attempt_id": att.name,
				"work_item": att.work_item,
				"lead": att.lead,
				"campaign": att.campaign,
				"ownership_event": att.ownership_event,
				"owner_at_attempt": att.owner_at_attempt,
				"performed_by": att.performed_by,
				"recorded_at": att.recorded_at,
				"verification_status": att.verification_status,
				"is_voided": is_voided,
				"has_approved_correction": has_approved_correction,
				"pending_correction_count": pending_count,
				"effective": effective,
				"original": original,
				"policy_snapshot": {
					"name": att.policy_name_snapshot,
					"version": cint(att.policy_version_snapshot or 1),
				},
				"callback_task": att.callback_task,
				"resolved_callback_task": att.resolved_callback_task,
				"corrections": serialized_corrs,
			}
		)

	projected.sort(
		key=lambda item: (
			item["effective"]["occurred_at"]
			if isinstance(item["effective"]["occurred_at"], datetime)
			else get_datetime(item["effective"]["occurred_at"]),
			item["recorded_at"]
			if isinstance(item["recorded_at"], datetime)
			else get_datetime(item["recorded_at"]),
			item["attempt_id"],
		)
	)
	return projected


def _has_any_attempt_correction_cached() -> bool:
	return runtime_cache.get_cached_invariant_bool(
		"has_any_attempt_correction",
		(runtime_cache.DOMAIN_CORRECTION,),
		(),
		lambda: bool(
			runtime_cache.table_exists("CSKH Attempt Correction")
			and frappe.db.sql("select 1 from `tabCSKH Attempt Correction` limit 1")
		),
	)


def _query_uncorrected_attempts_page(
	work_item: str,
	*,
	limit: int,
	offset: int,
) -> tuple[int, list[dict]]:
	"""Fast tuple-paginated timeline projection when zero `CSKH Attempt Correction` rows exist."""
	conv_sel = (
		"`conversion_snapshot`"
		if runtime_cache.has_column("CSKH Contact Attempt", "conversion_snapshot")
		else "null"
	)
	inv_sel = (
		"`invalid_phone_snapshot`"
		if runtime_cache.has_column("CSKH Contact Attempt", "invalid_phone_snapshot")
		else "null"
	)
	comp_sel = (
		"`complete_fields`" if runtime_cache.has_column("CSKH Contact Attempt", "complete_fields") else "null"
	)
	select_cols = (
		"`name`, `work_item`, `lead`, `campaign`, `ownership_event`, `owner_at_attempt`, "
		"`performed_by`, `occurred_at`, `recorded_at`, `channel`, `outcome_code`, "
		"`outcome_label_snapshot`, `outcome_group_snapshot`, `outcome_version_snapshot`, "
		"`contact_attempt_snapshot`, `connected_snapshot`, `interested_snapshot`, "
		"`terminal_snapshot`, `dnc_snapshot`, `note`, `call_log`, `callback_task`, "
		"`resolved_callback_task`, `verification_status`, `policy_name_snapshot`, "
		f"`policy_version_snapshot`, {conv_sel}, {inv_sel}, {comp_sel}"
	)
	if offset == 0:
		rows = frappe.db.sql(
			f"""
			select {select_cols}
			from `tabCSKH Contact Attempt`
			where `work_item` = %s
			order by `occurred_at` desc, `recorded_at` desc, binary `name` desc
			limit %s
			""",
			(work_item, limit + 1),
			as_dict=False,
		)
		if len(rows) <= limit:
			total = len(rows)
			page_rows = rows
		else:
			total = int(
				frappe.db.sql(
					"select count(*) from `tabCSKH Contact Attempt` where `work_item` = %s",
					(work_item,),
				)[0][0]
				or 0
			)
			page_rows = rows[:limit]
	else:
		total = int(
			frappe.db.sql(
				"select count(*) from `tabCSKH Contact Attempt` where `work_item` = %s",
				(work_item,),
			)[0][0]
			or 0
		)
		if offset >= total:
			return total, []
		page_rows = frappe.db.sql(
			f"""
			select {select_cols}
			from `tabCSKH Contact Attempt`
			where `work_item` = %s
			order by `occurred_at` desc, `recorded_at` desc, binary `name` desc
			limit %s offset %s
			""",
			(work_item, limit, offset),
			as_dict=False,
		)

	items: list[dict] = []
	for (
		att_name,
		att_wi,
		att_lead,
		att_campaign,
		att_ownership_event,
		att_owner_at_attempt,
		att_performed_by,
		att_occurred_at,
		att_recorded_at,
		att_channel,
		att_outcome_code,
		att_outcome_label,
		att_outcome_group,
		att_outcome_ver,
		att_contact_snap,
		att_conn_snap,
		att_int_snap,
		att_term_snap,
		att_dnc_snap,
		att_note,
		att_call_log,
		att_cb_task,
		att_res_cb_task,
		att_verif_status,
		att_pol_name,
		att_pol_ver,
		raw_conv,
		raw_inv,
		raw_comp,
	) in page_rows:
		original = {
			"occurred_at": att_occurred_at,
			"channel": att_channel,
			"outcome_code": att_outcome_code,
			"outcome_label": att_outcome_label,
			"outcome_group": att_outcome_group,
			"outcome_version": cint(att_outcome_ver or 1),
			"is_contact_attempt": bool(cint(att_contact_snap)),
			"is_connected": bool(cint(att_conn_snap)),
			"is_interested": bool(cint(att_int_snap)),
			"is_terminal": bool(cint(att_term_snap)),
			"is_do_not_contact": bool(cint(att_dnc_snap)),
			"is_conversion": (
				bool(cint(raw_conv))
				if raw_conv is not None
				else str(att_outcome_code or "").lower() == "converted"
			),
			"is_invalid_phone": (
				bool(cint(raw_inv))
				if raw_inv is not None
				else str(att_outcome_code or "").lower() == "wrong_number"
			),
			"complete_fields": True if raw_comp is None else bool(cint(raw_comp)),
			"note": att_note or "",
			"call_log": att_call_log,
		}
		items.append(
			{
				"attempt_id": att_name,
				"work_item": att_wi,
				"lead": att_lead,
				"campaign": att_campaign,
				"ownership_event": att_ownership_event,
				"owner_at_attempt": att_owner_at_attempt,
				"performed_by": att_performed_by,
				"recorded_at": att_recorded_at,
				"verification_status": att_verif_status,
				"is_voided": False,
				"has_approved_correction": False,
				"pending_correction_count": 0,
				"effective": dict(original),
				"original": original,
				"policy_snapshot": {
					"name": att_pol_name,
					"version": cint(att_pol_ver or 1),
				},
				"callback_task": att_cb_task,
				"resolved_callback_task": att_res_cb_task,
				"corrections": [],
			}
		)
	return total, items


def compute_effective_attempts(work_item: str) -> list[dict]:
	"""Load raw `CSKH Contact Attempt`s of `work_item` and overlay `approved` corrections."""
	att_cols = ", ".join(f"`{c}`" for c in _attempt_projection_fields())
	attempts = frappe.db.sql(
		f"""
		select {att_cols}
		from `tabCSKH Contact Attempt`
		where `work_item` = %s
		order by `occurred_at` asc, `creation` asc, `name` asc
		""",
		(work_item,),
		as_dict=True,
	)
	if not attempts:
		return []

	has_any_corr = _has_any_attempt_correction_cached()
	if has_any_corr:
		corr_cols = ", ".join(f"`{c}`" for c in _CORRECTION_PROJECTION_FIELDS)
		corrections = frappe.db.sql(
			f"""
			select {corr_cols}
			from `tabCSKH Attempt Correction`
			where `work_item` = %s
			order by `creation` asc, `name` asc
			""",
			(work_item,),
			as_dict=True,
		)
	else:
		corrections = []
	return _project_attempts_rows(attempts, corrections)


def summarize_effective_attempts(projected: list[dict]) -> dict:
	"""Aggregate effective read-model columns from `compute_effective_attempts` output."""
	active = [
		item
		for item in projected
		if not item["is_voided"] and bool(item["effective"].get("is_contact_attempt", True))
	]
	connected = [item for item in active if bool(item["effective"].get("is_connected"))]
	return {
		"attempt_count": len(active),
		"connected_attempt_count": len(connected),
		"first_attempt_at": active[0]["effective"]["occurred_at"] if active else None,
		"last_attempt_at": active[-1]["effective"]["occurred_at"] if active else None,
		"last_outcome_code": active[-1]["effective"]["outcome_code"] if active else None,
		"last_outcome_label": active[-1]["effective"]["outcome_label"] if active else None,
		"last_connected_at": connected[-1]["effective"]["occurred_at"] if connected else None,
	}


def recompute_work_item_read_model(
	work_item: str,
	*,
	bump_revision: bool = False,
	update_status_when_active: bool = False,
	extra_updates: dict | None = None,
	wi_row: dict | None = None,
	known_open_task: tuple[str | None, object] | None = None,
) -> dict:
	"""Recompute and persist the materialized read-model columns on `CSKH Work Item` in-tx."""
	if wi_row is None:
		wi_row = frappe.db.get_value(
			"CSKH Work Item",
			work_item,
			["name", "status", "revision", "assigned_to"],
			as_dict=True,
		)
	if not wi_row:
		return {}

	projected = compute_effective_attempts(work_item)
	summary = summarize_effective_attempts(projected)
	if known_open_task is not None:
		open_task_name, open_task_due = known_open_task
		has_open_task = bool(open_task_name)
	else:
		open_task = get_open_followup_task(work_item)
		open_task_name = str(open_task["name"]) if open_task else None
		open_task_due = open_task["due_date"] if open_task else None
		has_open_task = bool(open_task)

	updates: dict = {
		**summary,
		"open_callback_task": str(open_task_name) if open_task_name else None,
		"next_action_due": open_task_due if has_open_task else None,
	}

	cur_status = wi_row.get("status")
	cur_assigned_to = wi_row.get("assigned_to")
	cur_revision = cint(wi_row.get("revision") or 1)
	if update_status_when_active and cur_status in OWNED_ACTIVE_WORK_ITEM_STATES and cur_assigned_to:
		if has_open_task:
			updates["status"] = "on_hold"
		elif summary["attempt_count"] > 0:
			updates["status"] = "in_progress"
		else:
			updates["status"] = "assigned"

	if extra_updates:
		updates.update(extra_updates)

	if bump_revision and "revision" not in updates:
		updates["revision"] = cur_revision + 1

	now_ts = now_datetime()
	session_user = getattr(getattr(frappe, "session", None), "user", None) or "Administrator"
	sql_updates = {**updates, "modified": now_ts, "modified_by": session_user}
	set_sql = ", ".join(f"`{col}` = %s" for col in sql_updates)
	frappe.db.sql(
		f"update `tabCSKH Work Item` set {set_sql} where `name` = %s",
		(*sql_updates.values(), work_item),
	)
	return {
		"work_item": work_item,
		"status": updates.get("status", cur_status),
		"revision": cint(updates.get("revision", cur_revision)),
		**summary,
		"open_callback_task": updates["open_callback_task"],
		"next_action_due": updates["next_action_due"],
	}


def _capabilities_for_work_item(wi_row: dict, policy: dict, actor: str) -> dict:
	roles = _roles(actor)
	is_admin = _is_system(actor) or ROLE_ADMIN in roles
	is_leader = _is_leader(actor)
	is_staff = _is_staff(actor)

	status = wi_row.get("status")
	assigned_to = wi_row.get("assigned_to")
	in_active_scope = False
	if status in OWNED_ACTIVE_WORK_ITEM_STATES and assigned_to:
		if is_admin:
			in_active_scope = True
		elif is_leader and (assigned_to == actor or _in_team(actor, assigned_to)):
			in_active_scope = True
		elif is_staff and assigned_to == actor:
			in_active_scope = True

	can_reopen = False
	if status == "closed":
		if is_admin:
			can_reopen = True
		elif is_leader and bool(policy.get("allow_leader_reopen")):
			can_reopen = True

	can_review_corr = bool(is_admin or (is_leader and bool(policy.get("allow_leader_review_correction"))))
	is_direct_owner = bool(
		status in OWNED_ACTIVE_WORK_ITEM_STATES and assigned_to and (is_admin or assigned_to == actor)
	)
	can_xfer_owner = False
	if status == "queued" and is_admin:
		can_xfer_owner = True
	elif status in OWNED_ACTIVE_WORK_ITEM_STATES and assigned_to:
		if is_admin:
			can_xfer_owner = True
		elif is_leader and in_active_scope:
			from crm_cskh.services.ownership import get_manager_hierarchy_bounds

			if get_manager_hierarchy_bounds(actor):
				can_xfer_owner = True
	return {
		"can_record_attempt": in_active_scope,
		"can_update_profile": is_direct_owner,
		"can_record_progress": is_direct_owner,
		"can_schedule_followup": in_active_scope,
		"can_complete_followup": bool(in_active_scope and wi_row.get("open_callback_task")),
		"can_close": in_active_scope,
		"can_reopen": can_reopen,
		"can_request_correction": bool(in_active_scope or (status == "closed" and (is_admin or is_leader))),
		"can_review_correction": can_review_corr,
		"can_transfer_owner": can_xfer_owner,
		"can_revoke": bool(is_admin and status in OWNED_ACTIVE_WORK_ITEM_STATES),
		"can_revoke_owner": bool(is_admin and status in OWNED_ACTIVE_WORK_ITEM_STATES),
		"can_reassign_or_revoke": bool(is_admin and status in OWNED_ACTIVE_WORK_ITEM_STATES),
	}


def _resolve_work_item_stage(row) -> str:
	"""Resolve `worker_stage` under v6 rules (7d NOT achieved, >=8d achieved) while honoring `legacy_7d_rule`."""
	raw_stage = str(row.get("worker_stage") or "").strip()
	status = str(row.get("status") or "")
	days = cint(row.get("workdays_completed") or 0)
	has_gt7d = bool(cint(row.get("has_gt7d_milestone") or 0))
	is_legacy_7d = bool(cint(row.get("legacy_7d_rule") or 0))

	if raw_stage == "completed_7_days":
		if has_gt7d or is_legacy_7d or days >= 8:
			return "completed_7_days"
		if status == "closed":
			return "stopped"
		return "working_monitoring" if row.get("onboard_date") else "consulting"

	if has_gt7d and raw_stage in ("", "working_care", "working_monitoring"):
		return "completed_7_days"

	if raw_stage:
		return raw_stage

	if status == "closed":
		if (is_legacy_7d and days >= 7) or days >= 8:
			return "completed_7_days"
		return "stopped"
	return "new_contact"


def get_work_item_detail(work_item: str, actor: str | None = None) -> dict:
	"""Full workspace context for a single `CSKH Work Item` (`docs/api-contract-p2.md` §4.3)."""
	wi_val = parse_optional_str(work_item, "Mã Work Item không hợp lệ.")
	if not wi_val:
		raise InvalidRequest("Mã Work Item là bắt buộc.")
	actor = assert_workflow_actor(actor, allow_bod=False)

	has_owner_close = runtime_cache.has_column("CSKH Work Item", "owner_at_close")
	owner_close_sel = "wi.owner_at_close" if has_owner_close else "null as owner_at_close"
	wi_opt_sels: list[str] = []
	for opt_wi in (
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
		"has_gt7d_milestone",
		"legacy_7d_rule",
	):
		if runtime_cache.has_column("CSKH Work Item", opt_wi):
			wi_opt_sels.append(f"wi.`{opt_wi}` as `{opt_wi}`")
		else:
			wi_opt_sels.append(f"null as `{opt_wi}`")
	lead_opt_sels: list[str] = []
	for opt_f in (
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
		if runtime_cache.has_column("CRM Lead", opt_f):
			lead_opt_sels.append(f"l.`{opt_f}` as `lead_{opt_f}`")
		else:
			lead_opt_sels.append(f"null as `lead_{opt_f}`")

	joined_rows = frappe.db.sql(
		f"""
		select wi.name, wi.campaign, wi.lead, wi.status, wi.revision,
		       wi.assigned_to, wi.assigned_at, wi.first_attempt_at, wi.last_attempt_at,
		       wi.last_outcome_code, wi.last_outcome_label, wi.last_connected_at,
		       wi.attempt_count, wi.connected_attempt_count, wi.open_callback_task,
		       wi.next_action_due, wi.last_activity_by, wi.closed_at, wi.closed_by,
		       wi.completion_reason, wi.reopened_at, wi.reopened_by, wi.reopen_reason,
		       wi.policy_version, {owner_close_sel},
		       {", ".join(wi_opt_sels)},
		       l.name as lead_pk, l.lead_name as lead_lead_name, l.first_name as lead_first_name,
		       l.mobile_no as lead_mobile_no, l.email as lead_email, l.source as lead_source,
		       {", ".join(lead_opt_sels)}
		from `tabCSKH Work Item` wi
		left join `tabCRM Lead` l on l.name = wi.lead
		where wi.name = %s
		limit 1
		""",
		(wi_val,),
		as_dict=True,
	)
	wi = joined_rows[0] if joined_rows else None
	assert_work_item_workflow_access(
		wi if wi is not None else wi_val,
		user=actor,
		require_active_mutation=False,
	)

	from crm_cskh.services.worker_intake import to_national_phone

	camp_cols = ["code", "title", "status"]
	for opt_c in ("factory_name", "industrial_zone", "recruitment_criteria", "target_workdays"):
		if runtime_cache.has_column("CSKH Campaign", opt_c):
			camp_cols.append(opt_c)
	camp = (
		frappe.db.get_value("CSKH Campaign", wi.campaign, camp_cols, as_dict=True) if wi.campaign else None
	) or frappe._dict()

	lead = {
		"name": wi.lead_pk,
		"lead_name": wi.lead_lead_name,
		"first_name": wi.lead_first_name,
		"mobile_no": wi.lead_mobile_no,
		"email": wi.lead_email,
		"source": wi.lead_source,
		"cskh_is_placeholder_name": wi.lead_cskh_is_placeholder_name,
		"cskh_do_not_contact": wi.lead_cskh_do_not_contact,
		"cskh_dnc_reason": wi.lead_cskh_dnc_reason,
		"cskh_dnc_at": wi.lead_cskh_dnc_at,
		"cskh_birth_year": wi.get("lead_cskh_birth_year"),
		"cskh_gender": wi.get("lead_cskh_gender"),
		"cskh_current_area": wi.get("lead_cskh_current_area"),
		"cskh_id_card_status": wi.get("lead_cskh_id_card_status"),
		"cskh_worker_tags": wi.get("lead_cskh_worker_tags"),
		"cskh_zalo_phone": wi.get("lead_cskh_zalo_phone"),
	}

	if wi.status in OWNED_ACTIVE_WORK_ITEM_STATES:
		ev_rows = frappe.db.sql(
			"""
			select name, to_user, ownership_start
			from `tabCSKH Assignment History`
			where work_item = %s and ownership_end is null
			order by event_at desc, creation desc
			limit 1
			""",
			(wi.name,),
			as_dict=True,
		)
		open_event = ev_rows[0] if ev_rows else None
	else:
		open_event = None

	now_dt = now_datetime()
	if wi.open_callback_task or wi.status == "on_hold" or not runtime_cache.is_runtime_db_cache_active():
		open_task_row = get_open_followup_task(
			wi.name,
			known_task_id=str(wi.open_callback_task) if wi.open_callback_task else None,
		)
	else:
		open_task_row = None
	open_followup = (
		serialize_followup_task(open_task_row, now=now_dt, include_history=True) if open_task_row else None
	)

	policy = resolve_effective_policy(campaign=wi.campaign, owner_user=wi.assigned_to)
	capabilities = _capabilities_for_work_item(wi, policy, actor)
	effective_owner_close = wi.get("owner_at_close") or (wi.closed_by if wi.status == "closed" else None)

	return {
		"work_item": {
			"name": wi.name,
			"campaign": wi.campaign,
			"campaign_code": camp.get("code"),
			"campaign_title": camp.get("title"),
			"campaign_status": camp.get("status"),
			"status": wi.status,
			"revision": cint(wi.revision or 1),
			"assigned_to": wi.assigned_to,
			"assigned_at": wi.assigned_at,
			"first_attempt_at": wi.first_attempt_at,
			"last_attempt_at": wi.last_attempt_at,
			"last_outcome_code": wi.last_outcome_code,
			"last_outcome_label": wi.last_outcome_label,
			"last_connected_at": wi.last_connected_at,
			"attempt_count": cint(wi.attempt_count or 0),
			"connected_attempt_count": cint(wi.connected_attempt_count or 0),
			"open_callback_task": wi.open_callback_task,
			"next_action_due": wi.next_action_due,
			"last_activity_by": wi.last_activity_by,
			"closed_at": wi.closed_at,
			"closed_by": wi.closed_by,
			"owner_at_close": effective_owner_close,
			"completion_reason": wi.completion_reason,
			"reopened_at": wi.reopened_at,
			"reopened_by": wi.reopened_by,
			"reopen_reason": wi.reopen_reason,
			"policy_version": cint(wi.policy_version or policy["version"] or 1),
			"source_type": wi.get("source_type") or "company_assigned",
			"acquisition_channel": wi.get("acquisition_channel") or "",
			"target_factory": wi.get("target_factory") or camp.get("factory_name") or "",
			"target_industrial_zone": wi.get("target_industrial_zone") or camp.get("industrial_zone") or "",
			"campaign_criteria": camp.get("recruitment_criteria") or "",
			"worker_stage": _resolve_work_item_stage(wi),
			"interview_date": str(wi.get("interview_date")) if wi.get("interview_date") else None,
			"onboard_date": str(wi.get("onboard_date")) if wi.get("onboard_date") else None,
			"workdays_completed": cint(wi.get("workdays_completed") or 0),
			"has_gt7d_milestone": bool(cint(wi.get("has_gt7d_milestone") or 0)),
			"legacy_7d_rule": bool(cint(wi.get("legacy_7d_rule") or 0)),
			"target_workdays": (
				max(cint(wi.get("target_workdays") or 7), 1)
				if cint(wi.get("legacy_7d_rule") or 0)
				else max(cint(wi.get("target_workdays") or camp.get("target_workdays") or 8), 8)
			),
			"last_workday_logged_on": str(wi.get("last_workday_logged_on"))
			if wi.get("last_workday_logged_on")
			else None,
			"completed_7d_at": wi.get("completed_7d_at"),
			"dropout_reason": wi.get("dropout_reason") or "",
		},
		"lead": {
			"name": lead.get("name") or wi.lead,
			"display_name": lead.get("lead_name") or lead.get("first_name") or "",
			"phone": lead.get("mobile_no"),
			"national_phone": to_national_phone(lead.get("mobile_no")),
			"email": lead.get("email"),
			"source": lead.get("source"),
			"is_placeholder_name": bool(cint(lead.get("cskh_is_placeholder_name") or 0)),
			"do_not_contact": bool(cint(lead.get("cskh_do_not_contact") or 0)),
			"dnc_reason": lead.get("cskh_dnc_reason"),
			"dnc_at": lead.get("cskh_dnc_at"),
			"birth_year": cint(lead.get("cskh_birth_year")) if lead.get("cskh_birth_year") else None,
			"gender": lead.get("cskh_gender") or "",
			"current_area": lead.get("cskh_current_area") or "",
			"id_card_status": lead.get("cskh_id_card_status") or "",
			"worker_tags": lead.get("cskh_worker_tags") or "",
			"zalo_phone": lead.get("cskh_zalo_phone") or "",
		},
		"active_ownership": (
			{
				"event_name": open_event.name,
				"owner": open_event.to_user,
				"ownership_start": open_event.ownership_start,
			}
			if open_event
			else None
		),
		"open_followup": open_followup,
		"effective_policy": policy,
		"capabilities": capabilities,
		"as_of": now_dt,
	}


_CARE_STATE_ALIASES = {
	"all": "all",
	"unattempted": "unattempted",
	"not_contacted": "unattempted",
	"attempted": "attempted",
	"attempted_not_connected": "attempted_not_connected",
	"unconnected": "attempted_not_connected",
	"connected": "connected",
	"on_hold": "on_hold",
	"callback_pending": "on_hold",
	"followup_due": "followup_due",
	"due_today": "due_today",
	"followup_overdue": "followup_overdue",
	"overdue": "followup_overdue",
	"closed": "closed",
	"do_not_contact": "do_not_contact",
	"dnc": "do_not_contact",
	"interview_scheduled": "interview_scheduled",
	"interview_passed": "interview_passed",
	"joining_scheduled": "joining_scheduled",
	"working_care": "working_care",
	"working_monitoring": "post_join_monitoring",
	"post_join_monitoring": "post_join_monitoring",
	"milestone_verification_due": "milestone_verification_due",
	"milestone_confirmed": "milestone_confirmed",
	"achieved_over_7_days": "milestone_confirmed",
	"completed_7_days": "completed_7_days",
	"dropped_early": "dropped_early",
	"resigned_before_milestone": "resigned_before_milestone",
	"unassigned_pool": "unassigned_pool",
	"consulting": "consulting",
}


def _derive_row_care_state(row) -> str:
	if int(row.do_not_contact or 0):
		return "do_not_contact"
	if row.status == "closed":
		return "closed"
	if row.status == "on_hold":
		return "on_hold"
	if int(row.connected_attempt_count or 0) > 0:
		return "connected"
	if int(row.attempt_count or 0) > 0:
		return "attempted_not_connected"
	return "unattempted"


_WORK_QUEUE_ORDERS = {
	"priority": """case
		when wi.status = 'on_hold' and wi.next_action_due is not null and wi.next_action_due < %s then 0
		when wi.status = 'on_hold' and wi.next_action_due is not null and wi.next_action_due < %s then 1
		when wi.status in ('assigned', 'in_progress') and coalesce(wi.attempt_count, 0) = 0 then 2
		else 3
	end asc,
	case when wi.next_action_due is not null then 0 else 1 end asc,
	wi.next_action_due asc,
	coalesce(wi.assigned_at, wi.creation) desc""",
	"assigned_asc": "coalesce(wi.assigned_at, wi.creation) asc",
	"assigned_desc": "coalesce(wi.assigned_at, wi.creation) desc",
	"last_contact_desc": "(wi.last_attempt_at is null) asc, wi.last_attempt_at desc",
	"next_due_asc": "(wi.next_action_due is null) asc, wi.next_action_due asc",
}


def list_work_items(
	page=1,
	page_size=20,
	status: str | None = None,
	care_state: str | None = None,
	campaign: str | None = None,
	followup_filter: str | None = None,
	assignee: str | None = None,
	owner_at_close: str | None = None,
	closed_by: str | None = None,
	source: str | None = None,
	source_group: str | None = None,
	source_detail: str | None = None,
	source_mode: str | None = None,
	search: str | None = None,
	actor: str | None = None,
	sort: str | None = None,
) -> dict:
	"""Scoped CSKH work queue with SQL care-state & closed-owner filtering (`docs/api-contract-p2.md` §4.2, `F-P2-04`)."""
	actor = assert_workflow_actor(actor, allow_bod=False)
	page_num, limit, offset = parse_pagination(page, page_size)
	sort_mode = parse_optional_str(sort, "Tham số sắp xếp không hợp lệ.") or "priority"
	sort_mode = {"asc": "assigned_asc", "desc": "assigned_desc"}.get(sort_mode, sort_mode)
	order_sql = _WORK_QUEUE_ORDERS.get(sort_mode)
	if order_sql is None:
		raise InvalidRequest("Kiểu sắp xếp danh sách chăm sóc không hợp lệ.")

	care_raw = parse_optional_str(care_state, "Tham số care_state không hợp lệ.")
	care_val = "all"
	if care_raw:
		care_key = care_raw.lower()
		if care_key not in _CARE_STATE_ALIASES:
			raise InvalidRequest(
				"Tham số care_state không hợp lệ (chấp nhận all | unattempted | attempted | "
				"attempted_not_connected | connected | on_hold | followup_due | followup_overdue | "
				"closed | do_not_contact)."
			)
		care_val = _CARE_STATE_ALIASES[care_key]

	owner_close_val = parse_optional_str(owner_at_close, "Tham số owner_at_close không hợp lệ.")
	closed_by_val = parse_optional_str(closed_by, "Tham số closed_by không hợp lệ.")
	assignee_val = parse_optional_str(assignee, "Tham số assignee không hợp lệ.")

	raw_status = parse_optional_str(status, "Bộ lọc status không hợp lệ.")
	if raw_status:
		status_val = raw_status.lower()
	elif care_val == "closed" or owner_close_val or closed_by_val:
		status_val = "closed"
	elif care_val in ("on_hold", "followup_due", "due_today", "followup_overdue"):
		status_val = "on_hold"
	elif care_val == "unassigned_pool":
		status_val = "queued"
	elif care_val in (
		"do_not_contact",
		"dropped_early",
		"milestone_confirmed",
		"completed_7_days",
		"resigned_before_milestone",
	):
		status_val = "all"
	else:
		status_val = "active"

	if status_val not in ("active", "all", *ALL_WORK_ITEM_STATES):
		raise InvalidRequest("Tham số status không hợp lệ.")
	camp_val = parse_optional_str(campaign, "Mã chiến dịch không hợp lệ.")
	fu_val = parse_optional_str(followup_filter, "Tham số followup_filter không hợp lệ.")
	if fu_val:
		fu_val = fu_val.lower()
		if fu_val not in ("overdue", "today", "upcoming", "has_open", "none"):
			raise InvalidRequest(
				"Tham số followup_filter chỉ chấp nhận overdue | today | upcoming | has_open | none."
			)
	search_val = parse_optional_str(search, "Tham số search không hợp lệ.")
	src_val = parse_optional_str(source, "Tham số source không hợp lệ.")
	src_group_val = parse_optional_str(source_group, "Tham số source_group không hợp lệ.")
	src_detail_val = parse_optional_str(source_detail, "Tham số source_detail không hợp lệ.")
	src_mode_val = (parse_optional_str(source_mode, "Tham số source_mode không hợp lệ.") or "cycle").lower()
	if src_mode_val not in ("cycle", "original"):
		raise InvalidRequest("Tham số source_mode chỉ chấp nhận 'cycle' hoặc 'original'.")

	eff_src_group: str | None = None
	eff_src_detail: str | None = None
	if src_val or src_group_val or src_detail_val:
		from crm_cskh.services import lead_sources

		eff_src_group, eff_src_detail = lead_sources.parse_unified_source_filter(
			source=src_val,
			source_group=src_group_val,
			source_detail=src_detail_val,
			strict_group=True,
		)

	scope = reporting._scope(actor)
	scope_label = "all" if scope["scope"] in ("system", "all") else scope["scope"]
	now_dt = now_datetime()
	today = getdate(now_dt)
	day_start = f"{today} 00:00:00"
	next_day_start = f"{today + timedelta(days=1)} 00:00:00"

	has_owner_close = runtime_cache.has_column("CSKH Work Item", "owner_at_close")
	owner_close_sql = (
		"coalesce(nullif(wi.owner_at_close, ''), wi.closed_by)" if has_owner_close else "wi.closed_by"
	)
	has_dnc = runtime_cache.has_column("CRM Lead", "cskh_do_not_contact")

	def _empty_response() -> dict:
		return {
			"scope": scope_label,
			"items": [],
			"total": 0,
			"page": page_num,
			"page_size": limit,
			"filters": {
				"status": status_val,
				"care_state": care_val,
				"followup_filter": fu_val,
				"campaign": camp_val,
				"assignee": assignee_val,
				"owner_at_close": owner_close_val,
				"closed_by": closed_by_val,
				"source": src_val,
				"source_group": eff_src_group,
				"source_detail": eff_src_detail,
				"source_mode": src_mode_val,
			},
			"as_of": now_dt,
		}

	clauses: list[str] = ["1=1"]
	params: list = []

	auth_include_active = status_val in ("all", "active") or status_val in OWNED_ACTIVE_WORK_ITEM_STATES
	auth_include_closed = status_val in ("all", "closed")
	if scope["scope"] in ("system", "all"):
		pass
	elif scope["scope"] == "team":
		leader_auth_sql = leader_authorized_work_item_sql(
			actor,
			"wi",
			include_active=auth_include_active,
			include_closed=auth_include_closed,
		)
		if leader_auth_sql == "1=0":
			return _empty_response()
		clauses.append(leader_auth_sql)
	else:
		if not auth_include_active and not auth_include_closed:
			return _empty_response()
		clauses.append(
			staff_authorized_work_item_sql(
				actor,
				"wi",
				include_active=auth_include_active,
				include_closed=auth_include_closed,
			)
		)

	allowed_users = reporting._scope_users(scope) if (assignee_val or owner_close_val) else None
	if assignee_val:
		if allowed_users is not None and assignee_val not in allowed_users:
			return _empty_response()
		if status_val == "closed":
			clauses.append(f"({owner_close_sql} = %s)")
			params.append(assignee_val)
		elif status_val == "all":
			clauses.append(f"(wi.assigned_to = %s or (wi.status = 'closed' and {owner_close_sql} = %s))")
			params.extend([assignee_val, assignee_val])
		else:
			clauses.append("wi.assigned_to = %s")
			params.append(assignee_val)

	if owner_close_val:
		if allowed_users is not None and owner_close_val not in allowed_users:
			return _empty_response()
		clauses.append(f"(wi.status = 'closed' and {owner_close_sql} = %s)")
		params.append(owner_close_val)

	if closed_by_val:
		clauses.append("(wi.status = 'closed' and wi.closed_by = %s)")
		params.append(closed_by_val)

	if status_val == "active":
		clauses.append("wi.status in ('assigned', 'in_progress', 'on_hold')")
	elif status_val != "all":
		clauses.append("wi.status = %s")
		params.append(status_val)

	if camp_val:
		clauses.append("wi.campaign = %s")
		params.append(camp_val)

	# NT10: Global DNC exclusion across all active/calling queues unless explicitly querying DNC or historical closed/all
	if has_dnc and care_val != "do_not_contact" and status_val not in ("closed", "all"):
		clauses.append("coalesce(l.cskh_do_not_contact, 0) = 0")

	# Server-side `care_state` SQL predicate applied identically to `COUNT(*)` and `LIMIT/OFFSET` (`F-P2-04`)
	if care_val == "unattempted":
		if has_dnc:
			clauses.append(
				"wi.status in ('assigned', 'in_progress') "
				"and coalesce(wi.attempt_count, 0) = 0 "
				"and coalesce(l.cskh_do_not_contact, 0) = 0"
			)
		else:
			clauses.append("wi.status in ('assigned', 'in_progress') and coalesce(wi.attempt_count, 0) = 0")
	elif care_val == "unassigned_pool":
		clauses.append("wi.status = 'queued' and coalesce(nullif(wi.assigned_to, ''), '') = ''")
	elif care_val == "attempted":
		clauses.append("coalesce(wi.attempt_count, 0) > 0")
	elif care_val == "attempted_not_connected":
		clauses.append("coalesce(wi.attempt_count, 0) > 0 and coalesce(wi.connected_attempt_count, 0) = 0")
	elif care_val == "connected":
		clauses.append("coalesce(wi.connected_attempt_count, 0) > 0")
	elif care_val == "on_hold":
		clauses.append("wi.status = 'on_hold' and wi.open_callback_task is not null")
	elif care_val == "followup_due":
		clauses.append("wi.status = 'on_hold' and wi.next_action_due is not null and wi.next_action_due < %s")
		params.append(next_day_start)
	elif care_val == "due_today":
		clauses.append(
			"wi.status = 'on_hold' and wi.next_action_due is not null "
			"and wi.next_action_due >= %s and wi.next_action_due < %s"
		)
		params.extend([day_start, next_day_start])
	elif care_val == "followup_overdue":
		clauses.append("wi.status = 'on_hold' and wi.next_action_due is not null and wi.next_action_due < %s")
		params.append(now_dt)
	elif care_val == "closed":
		clauses.append("wi.status = 'closed'")
	elif care_val == "do_not_contact":
		if has_dnc:
			clauses.append("coalesce(l.cskh_do_not_contact, 0) = 1")
		else:
			clauses.append("1=0")
	elif care_val == "joining_scheduled":
		if runtime_cache.table_exists("CSKH Joining Appointment"):
			clauses.append(
				"exists (select 1 from `tabCSKH Joining Appointment` ja "
				"where ja.work_item = wi.name and ja.status = 'pending') "
				"and not exists (select 1 from `tabCSKH Placement` pl where pl.work_item = wi.name)"
			)
		elif runtime_cache.has_column("CSKH Work Item", "worker_stage"):
			clauses.append("wi.worker_stage = 'joining_scheduled'")
		else:
			clauses.append("1=0")
	elif care_val == "post_join_monitoring":
		if runtime_cache.table_exists("CSKH Placement"):
			clauses.append(
				"exists (select 1 from `tabCSKH Placement` pl "
				"where pl.work_item = wi.name and pl.employment_status = 'working' "
				"and coalesce(pl.has_effective_milestone, 0) = 0)"
			)
		elif runtime_cache.has_column("CSKH Work Item", "worker_stage"):
			clauses.append("wi.worker_stage in ('working_care', 'working_monitoring')")
		else:
			clauses.append("1=0")
	elif care_val == "milestone_verification_due":
		if runtime_cache.table_exists("CSKH Placement"):
			clauses.append(
				"exists (select 1 from `tabCSKH Placement` pl "
				"where pl.work_item = wi.name and coalesce(pl.has_effective_milestone, 0) = 0 "
				"and (pl.closure_type = 'resigned_unverified' "
				"or (pl.employment_status = 'working' and pl.expected_milestone_check_date <= %s)))"
			)
			params.append(today)
		else:
			clauses.append("1=0")
	elif care_val == "milestone_confirmed":
		if runtime_cache.has_column("CSKH Work Item", "has_gt7d_milestone"):
			clauses.append("coalesce(wi.has_gt7d_milestone, 0) = 1")
		elif runtime_cache.table_exists("CSKH Milestone Event"):
			clauses.append(
				"exists (select 1 from `tabCSKH Milestone Event` me "
				"where me.work_item = wi.name and me.status = 'effective')"
			)
		else:
			clauses.append("1=0")
	elif care_val == "resigned_before_milestone":
		if runtime_cache.table_exists("CSKH Placement"):
			clauses.append(
				"exists (select 1 from `tabCSKH Placement` pl "
				"where pl.work_item = wi.name and pl.closure_type = 'resigned_before_milestone' "
				"and coalesce(pl.has_effective_milestone, 0) = 0)"
			)
		elif runtime_cache.has_column("CSKH Work Item", "worker_stage"):
			clauses.append("wi.worker_stage in ('dropped_early', 'resigned_before_milestone')")
		else:
			clauses.append("1=0")
	elif care_val in (
		"consulting",
		"interview_scheduled",
		"interview_passed",
		"working_care",
		"completed_7_days",
		"dropped_early",
	):
		if runtime_cache.has_column("CSKH Work Item", "worker_stage"):
			has_gt7d_col = runtime_cache.has_column("CSKH Work Item", "has_gt7d_milestone")
			has_leg7_col = runtime_cache.has_column("CSKH Work Item", "legacy_7d_rule")
			has_plc_tbl = runtime_cache.table_exists("CSKH Placement")
			if care_val == "dropped_early":
				gt7d_guard = "coalesce(wi.has_gt7d_milestone, 0) = 0 and " if has_gt7d_col else ""
				drop_lim = (
					"(case when coalesce(wi.legacy_7d_rule, 0) = 1 then 7 else 8 end)"
					if has_leg7_col
					else "8"
				)
				stage_drop = (
					f"(wi.worker_stage in ('dropped_early', 'stopped', 'resigned_before_milestone', 'cycle_closed') "
					f"and coalesce(wi.workdays_completed, 0) < {drop_lim} "
					f"and (wi.worker_stage in ('dropped_early', 'resigned_before_milestone') or coalesce(wi.workdays_completed, 0) > 0))"
				)
				if has_plc_tbl:
					plc_drop = (
						"exists (select 1 from `tabCSKH Placement` pl_de "
						"where pl_de.work_item = wi.name "
						"and pl_de.closure_type = 'resigned_before_milestone' "
						"and coalesce(pl_de.has_effective_milestone, 0) = 0)"
					)
					clauses.append(f"({gt7d_guard}({stage_drop} or {plc_drop}))")
				else:
					clauses.append(f"({gt7d_guard}{stage_drop})")
			elif care_val == "working_care":
				gt7d_guard = " and coalesce(wi.has_gt7d_milestone, 0) = 0" if has_gt7d_col else ""
				clauses.append(f"(wi.worker_stage in ('working_care', 'working_monitoring'){gt7d_guard})")
			elif care_val == "completed_7_days":
				c7_terms: list[str] = []
				if has_gt7d_col:
					c7_terms.append("coalesce(wi.has_gt7d_milestone, 0) = 1")
				if runtime_cache.table_exists("CSKH Milestone Event"):
					c7_terms.append(
						"exists (select 1 from `tabCSKH Milestone Event` me_c7 "
						"where me_c7.work_item = wi.name and me_c7.status = 'effective')"
					)
				if has_leg7_col:
					c7_terms.append(
						"(coalesce(wi.legacy_7d_rule, 0) = 1 and wi.worker_stage = 'completed_7_days')"
					)
				c7_terms.append(
					"(wi.worker_stage = 'completed_7_days' and coalesce(wi.workdays_completed, 0) >= 8)"
				)
				clauses.append("(" + " or ".join(c7_terms) + ")")
			else:
				clauses.append("wi.worker_stage = %s")
				params.append(care_val)
		else:
			clauses.append("1=0")

	if fu_val == "overdue":
		clauses.append("wi.status = 'on_hold' and wi.next_action_due is not null and wi.next_action_due < %s")
		params.append(now_dt)
	elif fu_val == "today":
		clauses.append("wi.status = 'on_hold' and wi.next_action_due >= %s and wi.next_action_due < %s")
		params.extend([day_start, next_day_start])
	elif fu_val == "upcoming":
		clauses.append("wi.status = 'on_hold' and wi.next_action_due >= %s")
		params.append(next_day_start)
	elif fu_val == "has_open":
		clauses.append("wi.status = 'on_hold' and wi.open_callback_task is not null")
	elif fu_val == "none":
		clauses.append("wi.open_callback_task is null")

	if eff_src_group:
		if src_mode_val == "original":
			if runtime_cache.has_column("CRM Lead", "cskh_initial_source_group"):
				clauses.append("coalesce(nullif(l.cskh_initial_source_group, ''), 'other') = %s")
				params.append(eff_src_group)
			else:
				clauses.append("1=0")
		else:
			if runtime_cache.has_column("CSKH Work Item", "cycle_source_group"):
				clauses.append("coalesce(nullif(wi.cycle_source_group, ''), 'other') = %s")
				params.append(eff_src_group)
			else:
				clauses.append("1=0")

	if eff_src_detail:
		if src_mode_val == "original":
			if runtime_cache.has_column("CRM Lead", "cskh_initial_source_detail"):
				orig_expr = "coalesce(nullif(l.cskh_initial_source_detail, ''), l.source, '')"
			else:
				orig_expr = "coalesce(l.source, '')"
			clauses.append(f"(trim({orig_expr}) = %s or lower(trim({orig_expr})) = %s)")
			params.extend([eff_src_detail, eff_src_detail.lower()])
		else:
			if runtime_cache.has_column("CSKH Work Item", "acquisition_channel"):
				cyc_expr = "coalesce(wi.acquisition_channel, '')"
				clauses.append(f"(trim({cyc_expr}) = %s or lower(trim({cyc_expr})) = %s)")
				params.extend([eff_src_detail, eff_src_detail.lower()])
			else:
				clauses.append("1=0")

	if search_val:
		like = f"%{search_val}%"
		digits = search_val.lstrip("0") if search_val.startswith("0") and search_val[1:].isdigit() else ""
		if digits:
			alt_like = f"%+84{digits}%"
			clauses.append(
				"(coalesce(l.lead_name, '') like %s "
				"or coalesce(l.first_name, '') like %s "
				"or coalesce(l.mobile_no, '') like %s "
				"or coalesce(l.mobile_no, '') like %s "
				"or l.name like %s "
				"or wi.name like %s)"
			)
			params.extend([like, like, like, alt_like, like, like])
		else:
			clauses.append(
				"(coalesce(l.lead_name, '') like %s "
				"or coalesce(l.first_name, '') like %s "
				"or coalesce(l.mobile_no, '') like %s "
				"or l.name like %s "
				"or wi.name like %s)"
			)
			params.extend([like, like, like, like, like])

	count_from_where = (
		"from `tabCSKH Work Item` wi "
		"inner join `tabCRM Lead` l on l.name = wi.lead "
		"where " + " and ".join(clauses)
	)
	total = int(frappe.db.sql(f"select count(*) {count_from_where}", tuple(params))[0][0] or 0)
	if total == 0:
		return _empty_response()

	from crm_cskh.services.worker_intake import to_national_phone

	dnc_col = "coalesce(l.cskh_do_not_contact, 0) as do_not_contact" if has_dnc else "0 as do_not_contact"
	owner_close_select = (
		"wi.owner_at_close as owner_at_close" if has_owner_close else "null as owner_at_close"
	)
	has_wi_src_grp = runtime_cache.has_column("CSKH Work Item", "cycle_source_group")
	has_wi_acq = runtime_cache.has_column("CSKH Work Item", "acquisition_channel")
	wi_src_sel = (
		", wi.cycle_source_group as cycle_source_group" if has_wi_src_grp else ", null as cycle_source_group"
	) + (", wi.acquisition_channel as cycle_source_detail" if has_wi_acq else ", null as cycle_source_detail")
	has_lead_init_grp = runtime_cache.has_column("CRM Lead", "cskh_initial_source_group")
	has_lead_init_det = runtime_cache.has_column("CRM Lead", "cskh_initial_source_detail")
	lead_src_sel = (
		", l.cskh_initial_source_group as initial_source_group"
		if has_lead_init_grp
		else ", null as initial_source_group"
	) + (
		", coalesce(nullif(l.cskh_initial_source_detail, ''), l.source) as initial_source_detail"
		if has_lead_init_det
		else ", l.source as initial_source_detail"
	)
	has_wi_stage = runtime_cache.has_column("CSKH Work Item", "worker_stage")
	has_wi_gt7d = runtime_cache.has_column("CSKH Work Item", "has_gt7d_milestone")
	has_wi_legacy_7d = runtime_cache.has_column("CSKH Work Item", "legacy_7d_rule")
	gt7d_sel = (
		", coalesce(wi.has_gt7d_milestone, 0) as has_gt7d_milestone"
		if has_wi_gt7d
		else ", 0 as has_gt7d_milestone"
	)
	legacy_7d_sel = (
		", coalesce(wi.legacy_7d_rule, 0) as legacy_7d_rule" if has_wi_legacy_7d else ", 0 as legacy_7d_rule"
	)
	wi_extra_sel = (
		"wi.worker_stage as worker_stage, wi.source_type as source_type, "
		"wi.target_factory as target_factory, wi.target_industrial_zone as target_industrial_zone, "
		"wi.interview_date as interview_date, wi.onboard_date as onboard_date, "
		"coalesce(wi.workdays_completed, 0) as workdays_completed, "
		"wi.target_workdays as target_workdays, "
		f"wi.last_workday_logged_on as last_workday_logged_on, wi.completed_7d_at as completed_7d_at{gt7d_sel}{legacy_7d_sel}"
		if has_wi_stage
		else "null as worker_stage, 'company_assigned' as source_type, "
		"null as target_factory, null as target_industrial_zone, "
		"null as interview_date, null as onboard_date, "
		"0 as workdays_completed, 8 as target_workdays, "
		"null as last_workday_logged_on, null as completed_7d_at, 0 as has_gt7d_milestone, 0 as legacy_7d_rule"
	)
	has_lead_byear = runtime_cache.has_column("CRM Lead", "cskh_birth_year")
	lead_extra_sel = (
		"l.cskh_birth_year as birth_year, l.cskh_gender as gender, "
		"l.cskh_current_area as current_area, l.cskh_id_card_status as id_card_status, "
		"l.cskh_worker_tags as worker_tags, l.cskh_zalo_phone as zalo_phone"
		if has_lead_byear
		else "null as birth_year, null as gender, null as current_area, "
		"null as id_card_status, null as worker_tags, null as zalo_phone"
	)
	has_camp_fac = runtime_cache.has_column("CSKH Campaign", "factory_name")
	has_camp_tw = runtime_cache.has_column("CSKH Campaign", "target_workdays")
	camp_tw_sel = (
		", c.target_workdays as camp_target_workdays" if has_camp_tw else ", null as camp_target_workdays"
	)
	camp_extra_sel = (
		f"c.factory_name as camp_factory_name, c.industrial_zone as camp_industrial_zone{camp_tw_sel}"
		if has_camp_fac
		else f"null as camp_factory_name, null as camp_industrial_zone{camp_tw_sel}"
	)

	prio_params = (now_dt, next_day_start) if sort_mode == "priority" else ()
	rows = frappe.db.sql(
		f"""
		select wi.name as work_item, wi.lead as lead, wi.campaign as campaign,
		       wi.status as status, coalesce(wi.revision, 1) as revision,
		       wi.assigned_to as assigned_to, wi.assigned_at as assigned_at,
		       coalesce(wi.attempt_count, 0) as attempt_count,
		       coalesce(wi.connected_attempt_count, 0) as connected_attempt_count,
		       wi.first_attempt_at as first_attempt_at, wi.last_attempt_at as last_attempt_at,
		       wi.last_outcome_code as last_outcome_code, wi.last_outcome_label as last_outcome_label,
		       wi.last_connected_at as last_connected_at,
		       wi.open_callback_task as open_callback_task, wi.next_action_due as next_action_due,
		       wi.closed_at as closed_at, wi.closed_by as closed_by, {owner_close_select},
		       {wi_extra_sel}{wi_src_sel},
		       c.title as campaign_title, c.code as campaign_code, {camp_extra_sel},
		       l.lead_name as lead_name, l.first_name as first_name,
		       l.mobile_no as mobile_no, l.source as source, l.status as lead_status,
		       {lead_extra_sel}{lead_src_sel},
		       {dnc_col}
		from (
		       select wi.name
		       {count_from_where}
		       order by {order_sql}, wi.name desc
		       limit %s offset %s
		) page_wi
		inner join `tabCSKH Work Item` wi on wi.name = page_wi.name
		inner join `tabCRM Lead` l on l.name = wi.lead
		left join `tabCSKH Campaign` c on c.name = wi.campaign
		order by {order_sql}, wi.name desc
		""",
		(*params, *prio_params, limit, offset, *prio_params),
		as_dict=True,
	)

	actor_roles = _roles(actor)
	actor_is_admin = _is_system(actor) or ROLE_ADMIN in actor_roles
	actor_is_leader = _is_leader(actor)
	actor_mgr_subtree: set[str] = set()
	actor_has_mgr_bounds = False
	if not actor_is_admin and actor_is_leader:
		from crm_cskh.services.ownership import get_manager_hierarchy_users

		m_bounds, actor_mgr_subtree = get_manager_hierarchy_users(actor, enabled_only=False)
		actor_has_mgr_bounds = bool(m_bounds)

	now_dt_cmp = now_dt if isinstance(now_dt, datetime) else get_datetime(now_dt)
	items = []
	for row in rows:
		is_overdue = False
		if row.status == "on_hold" and row.next_action_due:
			try:
				due_cmp = (
					row.next_action_due
					if isinstance(row.next_action_due, datetime)
					else get_datetime(row.next_action_due)
				)
				is_overdue = due_cmp < now_dt_cmp
			except Exception:
				is_overdue = False
		conn_cnt = int(row.connected_attempt_count or 0)
		eff_owner_close = row.owner_at_close or (row.closed_by if row.status == "closed" else None)
		items.append(
			{
				"work_item": row.work_item,
				"lead": row.lead,
				"display_name": row.lead_name or row.first_name or "",
				"phone": row.mobile_no,
				"national_phone": to_national_phone(row.mobile_no),
				"zalo_phone": row.get("zalo_phone") or "",
				"birth_year": int(row.birth_year) if row.get("birth_year") else None,
				"gender": row.get("gender") or "",
				"current_area": row.get("current_area") or "",
				"id_card_status": row.get("id_card_status") or "",
				"worker_tags": row.get("worker_tags") or "",
				"source": row.source,
				"source_type": row.get("source_type") or "company_assigned",
				"cycle_source_group": row.get("cycle_source_group") or "",
				"cycle_source_detail": row.get("cycle_source_detail") or "",
				"initial_source_group": row.get("initial_source_group") or "",
				"initial_source_detail": row.get("initial_source_detail") or row.source or "",
				"lead_status": row.lead_status,
				"campaign": row.campaign,
				"campaign_title": row.campaign_title,
				"campaign_code": row.campaign_code,
				"target_factory": row.get("target_factory") or row.get("camp_factory_name") or "",
				"target_industrial_zone": row.get("target_industrial_zone")
				or row.get("camp_industrial_zone")
				or "",
				"worker_stage": _resolve_work_item_stage(row),
				"interview_date": str(row.interview_date) if row.get("interview_date") else None,
				"onboard_date": str(row.onboard_date) if row.get("onboard_date") else None,
				"workdays_completed": int(row.get("workdays_completed") or 0),
				"has_gt7d_milestone": bool(int(row.get("has_gt7d_milestone") or 0)),
				"legacy_7d_rule": bool(int(row.get("legacy_7d_rule") or 0)),
				"target_workdays": (
					max(int(row.get("target_workdays") or 7), 1)
					if int(row.get("legacy_7d_rule") or 0)
					else max(
						int(row.get("target_workdays") or row.get("camp_target_workdays") or 8),
						8,
					)
				),
				"last_workday_logged_on": str(row.last_workday_logged_on)
				if row.get("last_workday_logged_on")
				else None,
				"completed_7d_at": row.get("completed_7d_at"),
				"status": row.status,
				"work_item_status": row.status,
				"care_state": _derive_row_care_state(row),
				"revision": int(row.revision or 1),
				"assigned_to": row.assigned_to,
				"assigned_at": row.assigned_at,
				"attempt_count": int(row.attempt_count or 0),
				"connected_attempt_count": conn_cnt,
				"has_connected": conn_cnt > 0,
				"first_attempt_at": row.first_attempt_at,
				"last_attempt_at": row.last_attempt_at,
				"last_outcome_code": row.last_outcome_code,
				"last_outcome_label": row.last_outcome_label,
				"last_connected_at": row.last_connected_at,
				"open_callback_task": row.open_callback_task,
				"next_action_due": row.next_action_due,
				"is_followup_overdue": is_overdue,
				"closed_at": row.closed_at,
				"closed_by": row.closed_by,
				"owner_at_close": eff_owner_close,
				"do_not_contact": bool(int(row.do_not_contact or 0)),
				"capabilities": {
					"can_record_attempt": bool(
						row.status in OWNED_ACTIVE_WORK_ITEM_STATES
						and row.assigned_to
						and (actor_is_admin or row.assigned_to == actor)
					),
					"can_update_profile": bool(
						row.status in OWNED_ACTIVE_WORK_ITEM_STATES
						and row.assigned_to
						and (actor_is_admin or row.assigned_to == actor)
					),
					"can_transfer_owner": bool(
						(row.status == "queued" and actor_is_admin)
						or (
							row.status in OWNED_ACTIVE_WORK_ITEM_STATES
							and row.assigned_to
							and (
								actor_is_admin
								or (actor_has_mgr_bounds and row.assigned_to in actor_mgr_subtree)
							)
						)
					),
					"can_revoke": bool(actor_is_admin and row.status in OWNED_ACTIVE_WORK_ITEM_STATES),
					"can_revoke_owner": bool(actor_is_admin and row.status in OWNED_ACTIVE_WORK_ITEM_STATES),
					"can_reassign_or_revoke": bool(
						actor_is_admin and row.status in OWNED_ACTIVE_WORK_ITEM_STATES
					),
				},
			}
		)

	return {
		"scope": scope_label,
		"items": items,
		"total": total,
		"page": page_num,
		"page_size": limit,
		"filters": {
			"status": status_val,
			"care_state": care_val,
			"followup_filter": fu_val,
			"campaign": camp_val,
			"assignee": assignee_val,
			"owner_at_close": owner_close_val,
			"closed_by": closed_by_val,
			"source": src_val,
			"source_group": eff_src_group,
			"source_detail": eff_src_detail,
			"source_mode": src_mode_val,
		},
		"as_of": now_dt,
	}


def list_attempts_timeline(
	work_item: str,
	page=1,
	page_size=20,
	include_milestones=True,
	actor: str | None = None,
) -> dict:
	"""Paginated effective attempt timeline + ownership milestones (`docs/api-contract-p2.md` §4.4)."""
	wi_val = parse_optional_str(work_item, "Mã Work Item không hợp lệ.")
	if not wi_val:
		raise InvalidRequest("Mã Work Item là bắt buộc.")
	page_num, limit, offset = parse_pagination(page, page_size)
	inc_milestones = parse_bool(include_milestones, default=True, field="include_milestones")
	actor = assert_workflow_actor(actor, allow_bod=False)
	assert_work_item_workflow_access(wi_val, user=actor, require_active_mutation=False)

	if not _has_any_attempt_correction_cached():
		total, page_items = _query_uncorrected_attempts_page(
			wi_val,
			limit=limit,
			offset=offset,
		)
	else:
		all_projected = list(reversed(compute_effective_attempts(wi_val)))
		total = len(all_projected)
		page_items = all_projected[offset : offset + limit]

	milestones = []
	if inc_milestones:
		from crm_cskh.services import ownership as ownership_svc

		has_priv_reason = runtime_cache.has_column("CSKH Assignment History", "private_reason")
		priv_sel = "`private_reason`" if has_priv_reason else "null"
		hist_rows = frappe.db.sql(
			f"""
			select `event_id`, `action`, `from_user`, `to_user`, `actor`,
			       `event_at`, `ownership_start`, `ownership_end`, `reason`, {priv_sel}
			from `tabCSKH Assignment History`
			where `work_item` = %s
			order by `event_at` asc, `creation` asc
			""",
			(wi_val,),
			as_dict=False,
		)
		for (
			ev_id,
			ev_action,
			ev_from,
			ev_to,
			ev_actor,
			ev_at,
			ev_start,
			ev_end,
			ev_reason,
			ev_priv,
		) in hist_rows:
			entry = {
				"event_id": ev_id,
				"action": ev_action,
				"from_user": ev_from,
				"to_user": ev_to,
				"actor": ev_actor,
				"event_at": ev_at,
				"ownership_start": ev_start,
				"ownership_end": ev_end,
				"reason": ev_reason,
			}
			if has_priv_reason:
				entry["private_reason"] = ev_priv
			entry["reason"] = ownership_svc.display_history_reason(entry)
			entry.pop("private_reason", None)
			milestones.append(entry)

	return {
		"work_item": wi_val,
		"items": page_items,
		"ownership_milestones": milestones,
		"total": total,
		"page": page_num,
		"page_size": limit,
		"as_of": now_datetime(),
	}


_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HAS_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")


def _parse_single_summary_bound(raw: str, *, field: str, is_end: bool) -> tuple[datetime, bool]:
	"""Parse `date_from` / `date_to` in system timezone (`F-P2-05`).

	- Date-only `YYYY-MM-DD`:
	    * `date_from` -> `(YYYY-MM-DD 00:00:00, True)` (`>= start_of_day`)
	    * `date_to`   -> `(next_day 00:00:00, False)` (`< start_of_next_day`, half-open full day)
	- Explicit datetime (`YYYY-MM-DD HH:MM[:SS[.ffffff]]` or ISO-8601 with `T` / offset):
	    * Normalized to system timezone (`Asia/Ho_Chi_Minh`) and evaluated inclusively (`<=` on `date_to`).
	"""
	s = raw.strip()
	if _DATE_ONLY_RE.match(s):
		try:
			d = date.fromisoformat(s)
		except ValueError as exc:
			raise InvalidRequest(f"Tham số {field} là ngày không hợp lệ.") from exc
		start_of_day = datetime(d.year, d.month, d.day, 0, 0, 0)
		if is_end:
			return start_of_day + timedelta(days=1), False
		return start_of_day, True

	if not _HAS_TIME_RE.match(s):
		raise InvalidRequest(f"Tham số {field} không đúng định dạng ngày (YYYY-MM-DD) hoặc datetime ISO.")
	try:
		dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
	except ValueError as exc:
		raise InvalidRequest(f"Tham số {field} không đúng định dạng thời gian.") from exc

	if dt.tzinfo is not None:
		sys_tz_name = get_system_timezone() or "Asia/Ho_Chi_Minh"
		dt = dt.astimezone(ZoneInfo(sys_tz_name)).replace(tzinfo=None)
	return dt, True


def _parse_summary_bounds(
	date_from: str | None,
	date_to: str | None,
) -> tuple[datetime | None, datetime | None, bool]:
	start_dt = None
	end_dt = None
	end_inclusive = True
	if date_from:
		start_dt, _ = _parse_single_summary_bound(date_from, field="date_from", is_end=False)
	if date_to:
		end_dt, end_inclusive = _parse_single_summary_bound(date_to, field="date_to", is_end=True)

	if start_dt is not None and end_dt is not None:
		if end_inclusive and start_dt > end_dt:
			raise InvalidRequest("Khoảng thời gian không hợp lệ: date_from lớn hơn date_to.")
		if not end_inclusive and start_dt >= end_dt:
			raise InvalidRequest("Khoảng thời gian không hợp lệ: date_from vượt quá date_to.")
	return start_dt, end_dt, end_inclusive


def _ts_in_period_check(
	ts_val, start_dt: datetime | None, end_dt: datetime | None, end_inclusive: bool
) -> bool:
	if ts_val is None:
		return False
	dt = ts_val if isinstance(ts_val, datetime) else get_datetime(ts_val)
	if start_dt is not None and dt < start_dt:
		return False
	if end_dt is not None:
		if end_inclusive and dt > end_dt:
			return False
		if not end_inclusive and dt >= end_dt:
			return False
	return True


def _col_in_period_sql(
	col: str,
	start_dt: datetime | None,
	end_dt: datetime | None,
	end_inclusive: bool,
) -> tuple[str, list]:
	parts = [f"{col} is not null"]
	params: list = []
	if start_dt is not None:
		parts.append(f"{col} >= %s")
		params.append(start_dt)
	if end_dt is not None:
		op = "<=" if end_inclusive else "<"
		parts.append(f"{col} {op} %s")
		params.append(end_dt)
	return "(" + " and ".join(parts) + ")", params


def _progress_work_item_scope_clause(scope: dict, alias: str = "wi") -> tuple[str, list]:
	"""Scope predicate for `progress_summary` isolating shared campaigns & closed items (`F-P2-05`)."""
	kind = scope["scope"]
	if kind in ("system", "all"):
		return "", []

	has_owner_close = frappe.db.has_column("CSKH Work Item", "owner_at_close")
	if kind == "self":
		actor = scope["user"]
		if has_owner_close:
			return (
				f"(({alias}.status in ('assigned', 'in_progress', 'on_hold') and {alias}.assigned_to = %s) "
				f"or ({alias}.status = 'closed' and (coalesce(nullif({alias}.owner_at_close, ''), {alias}.closed_by) = %s "
				f"or {alias}.closed_by = %s)))",
				[actor, actor, actor],
			)
		return (
			f"(({alias}.status in ('assigned', 'in_progress', 'on_hold') and {alias}.assigned_to = %s) "
			f"or ({alias}.status = 'closed' and {alias}.closed_by = %s))",
			[actor, actor],
		)

	users = reporting._team_users(scope["user"])
	nodes = reporting._scope_team_nodes(scope) or []
	if not users and not nodes:
		return "1=0", []

	branches: list[str] = []
	params: list = []
	if users:
		u_ph = ",".join(["%s"] * len(users))
		branches.append(
			f"({alias}.status in ('assigned', 'in_progress', 'on_hold') and {alias}.assigned_to in ({u_ph}))"
		)
		params.extend(users)

		if has_owner_close:
			branches.append(
				f"({alias}.status = 'closed' and coalesce(nullif({alias}.owner_at_close, ''), "
				f"nullif({alias}.closed_by, ''), {alias}.last_activity_by) in ({u_ph}))"
			)
		else:
			branches.append(
				f"({alias}.status = 'closed' and coalesce(nullif({alias}.closed_by, ''), {alias}.last_activity_by) in ({u_ph}))"
			)
		params.extend(users)

		branches.append(
			f"({alias}.status = 'revoked' and ({alias}.last_activity_by in ({u_ph}) "
			f"or exists (select 1 from `tabCSKH Assignment History` h_rev "
			f"where h_rev.work_item = {alias}.name and h_rev.action = 'revoke' and h_rev.from_user in ({u_ph}))))"
		)
		params.extend(users)
		params.extend(users)

	if nodes:
		n_ph = ",".join(["%s"] * len(nodes))
		branches.append(
			f"({alias}.status in ('queued', 'closed', 'revoked') and {alias}.campaign in "
			f"(select c_prog.name from `tabCSKH Campaign` c_prog where c_prog.team_scope in ({n_ph})))"
		)
		params.extend(nodes)

	return "(" + " or ".join(branches) + ")", params


def _effective_attempt_rows_for_summary(
	where_sql: str,
	where_params: list,
	start_dt: datetime | None = None,
	end_dt: datetime | None = None,
	end_inclusive: bool = True,
) -> list[dict]:
	"""Compute effective non-voided attempts with overlay `occurred_at` & period filtering (`F-P2-05`)."""
	date_filter_sql = ""
	date_params: list = []
	if start_dt is not None or end_dt is not None:
		raw_bounds, raw_params = _col_in_period_sql("att.occurred_at", start_dt, end_dt, end_inclusive)
		# Also fetch any attempt that has an approved `correct` overlay in case `occurred_at` was patched
		date_filter_sql = (
			f" and ({raw_bounds} or exists ("
			"select 1 from `tabCSKH Attempt Correction` corr_dt "
			"where corr_dt.attempt = att.name and corr_dt.status = 'approved' and corr_dt.action = 'correct'))"
		)
		date_params.extend(raw_params)

	att_rows = frappe.db.sql(
		f"""
		select att.name, att.work_item, att.performed_by, att.occurred_at, att.channel,
		       att.outcome_code, att.outcome_group_snapshot as outcome_group,
		       att.contact_attempt_snapshot as is_contact_attempt,
		       att.connected_snapshot as is_connected
		from `tabCSKH Contact Attempt` att
		inner join `tabCSKH Work Item` wi on wi.name = att.work_item
		where {where_sql}{date_filter_sql}
		""",
		(*where_params, *date_params),
		as_dict=True,
	)
	if not att_rows:
		return []

	att_names = [r.name for r in att_rows]
	corr_map: dict[str, list[dict]] = {}
	for chunk_start in range(0, len(att_names), 1000):
		chunk = att_names[chunk_start : chunk_start + 1000]
		ph = ",".join(["%s"] * len(chunk))
		c_rows = frappe.db.sql(
			f"""
			select attempt, action, corrected_fields_json, reviewed_at, creation, name
			from `tabCSKH Attempt Correction`
			where status = 'approved' and attempt in ({ph})
			order by reviewed_at asc, creation asc, name asc
			""",
			tuple(chunk),
			as_dict=True,
		)
		for c in c_rows:
			corr_map.setdefault(c.attempt, []).append(c)

	effective_list: list[dict] = []
	for r in att_rows:
		is_voided = False
		channel = r.channel
		group = r.outcome_group or "other"
		is_att = bool(cint(r.is_contact_attempt))
		is_conn = bool(cint(r.is_connected))
		eff_occurred_at = r.occurred_at
		for c in corr_map.get(r.name, ()):
			if c.action == "void":
				is_voided = True
			elif c.action == "restore":
				is_voided = False
			elif c.action == "correct":
				patch = _parse_json_dict(c.corrected_fields_json)
				if patch.get("channel"):
					channel = patch["channel"]
				if patch.get("outcome_group"):
					group = patch["outcome_group"]
				if patch.get("occurred_at"):
					eff_occurred_at = patch["occurred_at"]
				if "is_contact_attempt" in patch:
					is_att = bool(cint(patch["is_contact_attempt"]))
				if "is_connected" in patch:
					is_conn = bool(cint(patch["is_connected"]))
		if is_voided or not is_att:
			continue
		if (start_dt is not None or end_dt is not None) and not _ts_in_period_check(
			eff_occurred_at, start_dt, end_dt, end_inclusive
		):
			continue
		effective_list.append(
			{
				"work_item": r.work_item,
				"performed_by": r.performed_by,
				"occurred_at": eff_occurred_at,
				"channel": channel,
				"outcome_group": group,
				"is_connected": is_conn,
			}
		)
	return effective_list


def progress_summary(
	campaign: str | None = None,
	date_from: str | None = None,
	date_to: str | None = None,
	actor: str | None = None,
) -> dict:
	"""Scoped P2 operational summary with strictly ZERO PII (`docs/api-contract-p2.md` §4.13, `F-P2-05`)."""
	actor = assert_workflow_actor(actor, allow_bod=True)
	camp_val = parse_optional_str(campaign, "Mã chiến dịch không hợp lệ.")
	df_val = parse_optional_str(date_from, "Tham số date_from không hợp lệ.")
	dt_val = parse_optional_str(date_to, "Tham số date_to không hợp lệ.")
	start_dt, end_dt, end_inclusive = _parse_summary_bounds(df_val, dt_val)
	has_period = start_dt is not None or end_dt is not None
	sys_tz_name = get_system_timezone() or "Asia/Ho_Chi_Minh"

	scope = reporting._scope(actor)
	scope_label = "all" if scope["scope"] in ("system", "all") else scope["scope"]
	allow_pii = bool(scope.get("pii", True))
	allowed_scope_users = reporting._scope_users(scope)
	now_dt = now_datetime()
	today = getdate(now_dt)
	day_start = f"{today} 00:00:00"
	next_day_start = f"{today + timedelta(days=1)} 00:00:00"

	wi_scope_sql, wi_scope_params = _progress_work_item_scope_clause(scope, "wi")
	base_wi_clauses = [wi_scope_sql] if wi_scope_sql else ["1=1"]
	base_wi_params = list(wi_scope_params)
	if camp_val:
		base_wi_clauses.append("wi.campaign = %s")
		base_wi_params.append(camp_val)
	base_wi_where = " and ".join(base_wi_clauses)

	# 1. Effective attempts on scoped Work Items in period -> DISTINCT Work Item coverage metrics
	wi_scoped_attempts = _effective_attempt_rows_for_summary(
		base_wi_where,
		base_wi_params,
		start_dt=start_dt,
		end_dt=end_dt,
		end_inclusive=end_inclusive,
	)
	attempted_wi_ids = {att["work_item"] for att in wi_scoped_attempts if att.get("work_item")}
	connected_wi_ids = {
		att["work_item"] for att in wi_scoped_attempts if att.get("work_item") and att.get("is_connected")
	}

	# 2. Period-aware Work Item predicate `wi_where`
	wi_clauses = list(base_wi_clauses)
	wi_params = list(base_wi_params)
	if has_period:
		period_or_parts: list[str] = []
		period_or_params: list = []

		if end_dt is not None:
			end_op = "<=" if end_inclusive else "<"
			period_or_parts.append(
				f"(wi.status in ('assigned', 'in_progress', 'on_hold') and wi.creation {end_op} %s)"
			)
			period_or_params.append(end_dt)
		else:
			period_or_parts.append("wi.status in ('assigned', 'in_progress', 'on_hold')")

		for ts_col in ("wi.creation", "wi.assigned_at", "wi.closed_at", "wi.reopened_at"):
			col_sql, col_p = _col_in_period_sql(ts_col, start_dt, end_dt, end_inclusive)
			period_or_parts.append(col_sql)
			period_or_params.extend(col_p)

		if attempted_wi_ids:
			sorted_att_wis = sorted(attempted_wi_ids)
			att_wi_ph = ",".join(["%s"] * len(sorted_att_wis))
			period_or_parts.append(f"wi.name in ({att_wi_ph})")
			period_or_params.extend(sorted_att_wis)

		wi_clauses.append("(" + " or ".join(period_or_parts) + ")")
		wi_params.extend(period_or_params)

	wi_where = " and ".join(wi_clauses)

	# 3. Care Cohort `C(P)`: allocated care Work Items (`assigned`, `in_progress`, `on_hold`, `closed`)
	#    plus any Work Item in `wi_where` that actually recorded an effective attempt in period.
	cohort_rows = frappe.db.sql(
		f"select wi.name, wi.status from `tabCSKH Work Item` wi where {wi_where}",
		tuple(wi_params),
		as_dict=True,
	)
	status_counts = {st: 0 for st in ALL_WORK_ITEM_STATES}
	cohort_wi_ids: set[str] = set()
	for row in cohort_rows:
		if row.status in status_counts:
			status_counts[row.status] += 1
		if row.status in ("assigned", "in_progress", "on_hold", "closed") or (
			has_period and row.name in attempted_wi_ids
		):
			cohort_wi_ids.add(row.name)

	cohort_work_items = len(cohort_wi_ids)
	attempted_work_items = len(attempted_wi_ids & cohort_wi_ids)
	connected_work_items = len(connected_wi_ids & cohort_wi_ids)
	unattempted_work_items = cohort_work_items - attempted_work_items

	# 4. Open follow-ups & overdue / due_today counts
	fu_row = frappe.db.sql(
		f"""
		select
			count(*) as open_total,
			sum(case when t.due_date < %s then 1 else 0 end) as overdue_total,
			sum(case when t.due_date >= %s and t.due_date < %s then 1 else 0 end) as today_total
		from `tabCRM Task` t
		inner join `tabCSKH Work Item` wi on wi.name = t.cskh_work_item
		where coalesce(t.cskh_is_followup, 0) = 1
		  and t.status in ('Backlog', 'Todo', 'In Progress')
		  and {wi_where}
		""",
		(now_dt, day_start, next_day_start, *wi_params),
		as_dict=True,
	)[0]
	open_followups = int(fu_row.open_total or 0)
	overdue_followups = int(fu_row.overdue_total or 0)
	due_today_followups = int(fu_row.today_total or 0)

	# 5. Pending corrections in scope
	pending_corrections = int(
		frappe.db.sql(
			f"""
			select count(*)
			from `tabCSKH Attempt Correction` corr
			inner join `tabCSKH Work Item` wi on wi.name = corr.work_item
			where corr.status = 'pending' and {wi_where}
			""",
			tuple(wi_params),
		)[0][0]
		or 0
	)

	# 6. Distinct DNC Leads (`dnc_leads`) vs distinct DNC Work Items (`dnc_work_items`) (`F-P2-05`)
	dnc_leads = 0
	dnc_work_items = 0
	if frappe.db.has_column("CRM Lead", "cskh_do_not_contact"):
		dnc_wi_row = frappe.db.sql(
			f"""
			select count(distinct wi.name) as wi_cnt, count(distinct wi.lead) as lead_cnt
			from `tabCSKH Work Item` wi
			inner join `tabCRM Lead` l on l.name = wi.lead
			where coalesce(l.cskh_do_not_contact, 0) = 1 and {wi_where}
			""",
			tuple(wi_params),
			as_dict=True,
		)[0]
		dnc_work_items = int(dnc_wi_row.wi_cnt or 0)
		if scope["scope"] in ("system", "all") and not camp_val and not has_period:
			dnc_leads = frappe.db.count("CRM Lead", {"cskh_do_not_contact": 1})
		else:
			dnc_leads = int(dnc_wi_row.lead_cnt or 0)

	# 7. Effective attempts performed by actors in scope (reconciles 1-to-1 with `per_user`)
	if allowed_scope_users is None:
		effective_attempts_list = wi_scoped_attempts
	elif not allowed_scope_users:
		effective_attempts_list = []
	else:
		perf_clauses: list[str] = []
		perf_params: list = []
		u_ph = ",".join(["%s"] * len(allowed_scope_users))
		perf_clauses.append(f"att.performed_by in ({u_ph})")
		perf_params.extend(allowed_scope_users)
		if camp_val:
			perf_clauses.append("wi.campaign = %s")
			perf_params.append(camp_val)
		effective_attempts_list = _effective_attempt_rows_for_summary(
			" and ".join(perf_clauses),
			perf_params,
			start_dt=start_dt,
			end_dt=end_dt,
			end_inclusive=end_inclusive,
		)

	by_outcome_group = {grp: 0 for grp in RESULT_GROUPS}
	by_channel = {ch: 0 for ch in VALID_CHANNELS}
	connected_total = 0
	user_att_stats: dict[str, dict[str, int]] = {}
	for att in effective_attempts_list:
		grp = att["outcome_group"] if att["outcome_group"] in by_outcome_group else "other"
		by_outcome_group[grp] += 1
		ch = att["channel"] if att["channel"] in by_channel else "other"
		by_channel[ch] += 1
		if att["is_connected"]:
			connected_total += 1
		perf = att["performed_by"]
		if perf:
			slot = user_att_stats.setdefault(perf, {"effective_attempts": 0, "connected_attempts": 0})
			slot["effective_attempts"] += 1
			if att["is_connected"]:
				slot["connected_attempts"] += 1

	eff_total = len(effective_attempts_list)
	unreached_total = eff_total - connected_total

	# 8. Per-user breakdown (`owner_at_close` prioritized for closed items)
	has_owner_close = frappe.db.has_column("CSKH Work Item", "owner_at_close")
	user_group_expr = (
		"coalesce(nullif(wi.assigned_to, ''), nullif(wi.owner_at_close, ''), nullif(wi.closed_by, ''))"
		if has_owner_close
		else "coalesce(nullif(wi.assigned_to, ''), nullif(wi.closed_by, ''))"
	)
	per_user_wi_rows = frappe.db.sql(
		f"""
		select
			{user_group_expr} as user_id,
			sum(case when wi.status = 'assigned' and wi.assigned_to is not null then 1 else 0 end) as assigned_cnt,
			sum(case when wi.status = 'in_progress' and wi.assigned_to is not null then 1 else 0 end) as in_progress_cnt,
			sum(case when wi.status = 'on_hold' and wi.assigned_to is not null then 1 else 0 end) as on_hold_cnt,
			sum(case when wi.status = 'closed' then 1 else 0 end) as closed_cnt
		from `tabCSKH Work Item` wi
		where {user_group_expr} is not null and {wi_where}
		group by {user_group_expr}
		""",
		tuple(wi_params),
		as_dict=True,
	)
	per_user_fu_rows = frappe.db.sql(
		f"""
		select
			t.assigned_to as user_id,
			count(*) as open_cnt,
			sum(case when t.due_date < %s then 1 else 0 end) as overdue_cnt
		from `tabCRM Task` t
		inner join `tabCSKH Work Item` wi on wi.name = t.cskh_work_item
		where coalesce(t.cskh_is_followup, 0) = 1
		  and t.status in ('Backlog', 'Todo', 'In Progress')
		  and t.assigned_to is not null
		  and {wi_where}
		group by t.assigned_to
		""",
		(now_dt, *wi_params),
		as_dict=True,
	)
	fu_by_user = {
		r.user_id: {"open": int(r.open_cnt or 0), "overdue": int(r.overdue_cnt or 0)}
		for r in per_user_fu_rows
	}
	wi_by_user = {r.user_id: r for r in per_user_wi_rows}

	all_users = sorted(
		u
		for u in (set(wi_by_user) | set(fu_by_user) | set(user_att_stats))
		if u and (allowed_scope_users is None or u in allowed_scope_users)
	)
	team_by_user = {}
	if all_users and allow_pii:
		ph = ",".join(["%s"] * len(all_users))
		for h in frappe.db.sql(
			f"select user, name from `tabCRM Sales Hierarchy` where user in ({ph})",
			tuple(all_users),
			as_dict=True,
		):
			team_by_user[h.user] = h.name

	if not allow_pii:
		anon_rows: dict[str, dict] = {}
		for u in all_users:
			w = wi_by_user.get(u) or frappe._dict()
			f = fu_by_user.get(u) or {"open": 0, "overdue": 0}
			a = user_att_stats.get(u) or {"effective_attempts": 0, "connected_attempts": 0}
			pub_user, pub_label = bod_anonymizer.anonymize_staff_identity(u)
			slot = anon_rows.get(pub_user)
			if slot is None:
				slot = {
					"user": pub_user,
					"display_name": pub_label,
					"is_anonymized": True,
					"team": None,
					"assigned": 0,
					"in_progress": 0,
					"on_hold": 0,
					"closed": 0,
					"effective_attempts": 0,
					"connected_attempts": 0,
					"open_followups": 0,
					"overdue_followups": 0,
				}
				anon_rows[pub_user] = slot
			slot["assigned"] += int(w.get("assigned_cnt") or 0)
			slot["in_progress"] += int(w.get("in_progress_cnt") or 0)
			slot["on_hold"] += int(w.get("on_hold_cnt") or 0)
			slot["closed"] += int(w.get("closed_cnt") or 0)
			slot["effective_attempts"] += int(a["effective_attempts"])
			slot["connected_attempts"] += int(a["connected_attempts"])
			slot["open_followups"] += int(f["open"])
			slot["overdue_followups"] += int(f["overdue"])
		per_user = [anon_rows[k] for k in sorted(anon_rows)]
	else:
		per_user = []
		for u in all_users:
			w = wi_by_user.get(u) or frappe._dict()
			f = fu_by_user.get(u) or {"open": 0, "overdue": 0}
			a = user_att_stats.get(u) or {"effective_attempts": 0, "connected_attempts": 0}
			per_user.append(
				{
					"user": u,
					"is_anonymized": False,
					"team": team_by_user.get(u),
					"assigned": int(w.get("assigned_cnt") or 0),
					"in_progress": int(w.get("in_progress_cnt") or 0),
					"on_hold": int(w.get("on_hold_cnt") or 0),
					"closed": int(w.get("closed_cnt") or 0),
					"effective_attempts": a["effective_attempts"],
					"connected_attempts": a["connected_attempts"],
					"open_followups": f["open"],
					"overdue_followups": f["overdue"],
				}
			)

	total_active_owned = status_counts["assigned"] + status_counts["in_progress"] + status_counts["on_hold"]
	return {
		"scope": scope_label,
		"allow_pii": allow_pii,
		"pii_redacted": not allow_pii,
		"period": {
			"timezone": sys_tz_name,
			"date_from": str(start_dt) if start_dt else None,
			"date_to": str(end_dt) if end_dt else None,
			"end_bound_mode": ("exclusive" if not end_inclusive else "inclusive") if end_dt else None,
			"cohort_basis": (
				"allocated_or_active_or_attempted_in_period" if has_period else "allocated_care_work_items"
			),
		},
		"cards": {
			"total_active_owned": total_active_owned,
			"assigned": status_counts["assigned"],
			"in_progress": status_counts["in_progress"],
			"on_hold": status_counts["on_hold"],
			"closed": status_counts["closed"],
			"revoked": status_counts["revoked"],
			"queued": status_counts["queued"],
			"cohort_work_items": cohort_work_items,
			"attempted_work_items": attempted_work_items,
			"unattempted_work_items": unattempted_work_items,
			"connected_work_items": connected_work_items,
			"effective_attempts": eff_total,
			"connected_attempts": connected_total,
			"unreached_attempts": unreached_total,
			"open_followups": open_followups,
			"overdue_followups": overdue_followups,
			"due_today_followups": due_today_followups,
			"pending_corrections": pending_corrections,
			"dnc_leads": dnc_leads,
			"dnc_work_items": dnc_work_items,
		},
		"by_outcome_group": by_outcome_group,
		"by_channel": by_channel,
		"per_user": per_user,
		"as_of": now_dt,
	}


def reconcile_p2_invariants(campaign: str | None = None) -> dict:
	"""Verify all P2 database consistency invariants (`docs/race-retry-reconciliation.md`)."""
	camp_clause = "where wi.campaign = %s" if campaign else ""
	camp_params = (campaign,) if campaign else ()

	# 1. Orphan or terminal `CSKH Active Claim` rows
	orphan_claims = frappe.db.sql(
		f"""
		select ac.name, ac.lead, ac.work_item, wi.status
		from `tabCSKH Active Claim` ac
		left join `tabCSKH Work Item` wi on wi.name = ac.work_item
		where (wi.name is null or wi.status not in ('queued', 'assigned', 'in_progress', 'on_hold'))
		{"and ac.campaign = %s" if campaign else ""}
		""",
		camp_params,
		as_dict=True,
	)

	# 2. Leads holding > 1 owned active `CSKH Work Item`
	duplicate_owned_leads = frappe.db.sql(
		"""
		select lead, count(*) as active_count
		from `tabCSKH Work Item`
		where status in ('assigned', 'in_progress', 'on_hold')
		group by lead
		having count(*) > 1
		""",
		as_dict=True,
	)

	# 3. Callback / `on_hold` invariants:
	#    a) Work items with > 1 open callback task
	multi_open_callbacks = frappe.db.sql(
		f"""
		select t.cskh_work_item as work_item, count(*) as open_count
		from `tabCRM Task` t
		inner join `tabCSKH Work Item` wi on wi.name = t.cskh_work_item
		where coalesce(t.cskh_is_followup, 0) = 1
		  and t.status in ('Backlog', 'Todo', 'In Progress')
		  {"and wi.campaign = %s" if campaign else ""}
		group by t.cskh_work_item
		having count(*) > 1
		""",
		camp_params,
		as_dict=True,
	)
	#    b) `on_hold` work items missing an open callback task, OR non-`on_hold` work items still having an open callback task
	callback_status_mismatches = frappe.db.sql(
		f"""
		select wi.name as work_item, wi.status, wi.open_callback_task,
		       coalesce(tc.actual_open_tasks, 0) as actual_open_tasks
		from `tabCSKH Work Item` wi
		left join (
			select cskh_work_item, count(*) as actual_open_tasks
			from `tabCRM Task`
			where coalesce(cskh_is_followup, 0) = 1
			  and status in ('Backlog', 'Todo', 'In Progress')
			group by cskh_work_item
		) tc on tc.cskh_work_item = wi.name
		{camp_clause}
		{"and" if camp_clause else "where"} (
			(wi.status = 'on_hold' and coalesce(tc.actual_open_tasks, 0) != 1)
			or (wi.status != 'on_hold' and coalesce(tc.actual_open_tasks, 0) > 0)
		)
		""",
		camp_params,
		as_dict=True,
	)

	# 4. Open ownership interval mismatches on owned active Work Items
	ownership_mismatches = frappe.db.sql(
		f"""
		select wi.name as work_item, wi.status, wi.assigned_to,
		       coalesce(hc.open_intervals, 0) as open_intervals,
		       hc.open_interval_owner
		from `tabCSKH Work Item` wi
		left join (
			select work_item,
			       count(*) as open_intervals,
			       max(to_user) as open_interval_owner
			from `tabCSKH Assignment History`
			where ownership_end is null
			group by work_item
		) hc on hc.work_item = wi.name
		{camp_clause}
		{"and" if camp_clause else "where"} (
			(wi.status in ('assigned', 'in_progress', 'on_hold')
			 and (coalesce(hc.open_intervals, 0) != 1
			      or coalesce(hc.open_interval_owner, '') != coalesce(wi.assigned_to, '')))
			or (wi.status in ('queued', 'closed', 'revoked') and coalesce(hc.open_intervals, 0) > 0)
		)
		""",
		camp_params,
		as_dict=True,
	)

	# 5. Open callback task due_date vs Work Item.next_action_due & assignee/lead alignment (`P2.md` §15.5)
	due_projection_mismatches = frappe.db.sql(
		f"""
		select wi.name as work_item, wi.next_action_due, wi.assigned_to as wi_owner, wi.lead as wi_lead,
		       t.name as task_id, t.due_date as task_due_date, t.assigned_to as task_owner,
		       t.reference_docname as task_lead
		from `tabCRM Task` t
		left join `tabCSKH Work Item` wi on wi.name = t.cskh_work_item
		where coalesce(t.cskh_is_followup, 0) = 1
		  and t.status in ('Backlog', 'Todo', 'In Progress')
		  {"and wi.campaign = %s" if campaign else ""}
		  and (wi.name is null
		       or coalesce(t.assigned_to, '') != coalesce(wi.assigned_to, '')
		       or coalesce(t.reference_docname, '') != coalesce(wi.lead, '')
		       or t.due_date != wi.next_action_due)
		""",
		camp_params,
		as_dict=True,
	)

	# 6. Duplicate `CRM Call Log` links across `CSKH Contact Attempt`s
	duplicate_call_log_links = frappe.db.sql(
		f"""
		select att.call_log, count(*) as link_count
		from `tabCSKH Contact Attempt` att
		inner join `tabCSKH Work Item` wi on wi.name = att.work_item
		where att.call_log is not null and att.call_log != ''
		  {"and wi.campaign = %s" if campaign else ""}
		group by att.call_log
		having count(*) > 1
		""",
		camp_params,
		as_dict=True,
	)

	# 7. Attempt `occurred_at` outside linked `CSKH Assignment History` interval (`P2.md` §15.5)
	interval_violations = frappe.db.sql(
		f"""
		select att.name as attempt_id, att.work_item, att.performed_by, att.occurred_at,
		       h.name as history_name, h.to_user, h.ownership_start, h.ownership_end
		from `tabCSKH Contact Attempt` att
		inner join `tabCSKH Work Item` wi on wi.name = att.work_item
		left join `tabCSKH Assignment History` h on h.name = att.ownership_event
		where (h.name is null
		   or (h.ownership_start is not null and att.occurred_at < h.ownership_start)
		   or (h.ownership_end is not null and att.occurred_at > h.ownership_end))
		  {"and wi.campaign = %s" if campaign else ""}
		""",
		camp_params,
		as_dict=True,
	)

	# 8. Effective counter drift check across Work Items that have >= 1 attempt or nonzero counter
	candidate_wis = frappe.db.sql(
		f"""
		select wi.name, coalesce(wi.attempt_count, 0) as attempt_count,
		       coalesce(wi.connected_attempt_count, 0) as connected_attempt_count,
		       wi.last_outcome_code
		from `tabCSKH Work Item` wi
		where (coalesce(wi.attempt_count, 0) > 0
		   or coalesce(wi.connected_attempt_count, 0) as_check > 0
		   or exists (select 1 from `tabCSKH Contact Attempt` a where a.work_item = wi.name))
		  {"and wi.campaign = %s" if campaign else ""}
		""".replace(" as_check", ""),
		camp_params,
		as_dict=True,
	)
	counter_drifts = []
	for chunk_start in range(0, len(candidate_wis), 500):
		wi_chunk = candidate_wis[chunk_start : chunk_start + 500]
		wi_names = [row.name for row in wi_chunk]
		chunk_attempts = frappe.db.get_all(
			"CSKH Contact Attempt",
			filters={"work_item": ["in", wi_names]},
			fields=_attempt_projection_fields(),
			order_by="occurred_at asc, creation asc, name asc",
			limit_page_length=0,
		)
		chunk_corrs = frappe.db.get_all(
			"CSKH Attempt Correction",
			filters={"work_item": ["in", wi_names]},
			fields=_CORRECTION_PROJECTION_FIELDS,
			order_by="creation asc, name asc",
			limit_page_length=0,
		)
		atts_by_wi: dict[str, list] = {}
		for a in chunk_attempts:
			atts_by_wi.setdefault(a.work_item, []).append(a)
		corrs_by_wi: dict[str, list] = {}
		for c in chunk_corrs:
			corrs_by_wi.setdefault(c.work_item, []).append(c)

		for wi in wi_chunk:
			summary = summarize_effective_attempts(
				_project_attempts_rows(atts_by_wi.get(wi.name, []), corrs_by_wi.get(wi.name, []))
			)
			if (
				int(wi.attempt_count) != summary["attempt_count"]
				or int(wi.connected_attempt_count) != summary["connected_attempt_count"]
				or (wi.last_outcome_code or None) != (summary["last_outcome_code"] or None)
			):
				counter_drifts.append(
					{
						"work_item": wi.name,
						"stored_attempt_count": int(wi.attempt_count),
						"computed_attempt_count": summary["attempt_count"],
						"stored_connected_count": int(wi.connected_attempt_count),
						"computed_connected_count": summary["connected_attempt_count"],
						"stored_last_outcome": wi.last_outcome_code,
						"computed_last_outcome": summary["last_outcome_code"],
					}
				)

	ok = not (
		orphan_claims
		or duplicate_owned_leads
		or multi_open_callbacks
		or callback_status_mismatches
		or ownership_mismatches
		or due_projection_mismatches
		or duplicate_call_log_links
		or interval_violations
		or counter_drifts
	)
	return {
		"ok": ok,
		"campaign": campaign,
		"orphan_claims": orphan_claims,
		"duplicate_owned_leads": duplicate_owned_leads,
		"multi_open_callbacks": multi_open_callbacks,
		"callback_status_mismatches": callback_status_mismatches,
		"ownership_mismatches": ownership_mismatches,
		"due_projection_mismatches": due_projection_mismatches,
		"duplicate_call_log_links": duplicate_call_log_links,
		"interval_violations": interval_violations,
		"counter_drifts": counter_drifts,
		"checked_work_items_with_attempts": len(candidate_wis),
		"as_of": now_datetime(),
	}
