"""v6_0 migration patch: CRM Marketing & Worker Care full lifecycle, >=8-day milestone & legacy freeze.

Idempotent across repeated `bench migrate` runs (`G06` double-migrate invariant):
1. Ensures v6 Custom Fields on `CRM Lead` and `CRM Task`.
2. Migrates `CSKH Work Item` composite unique key from `(campaign, lead)` to `(campaign, lead, cycle_number)`
   and adds v6 composite uniqueness & reporting indexes (never creating `tabCSKH Marketing Cycle Meta`).
3. Seeds Plan §5.3 contact outcomes (`working_elsewhere`, `not_suitable`) and disables legacy manual
   7-day/stage outcomes (`completed_7_days`, etc.) from manual contact-attempt selection while keeping
   historical records 100% readable.
4. Freezes historical `worker_stage = 'completed_7_days'` rows with `legacy_7d_rule = 1` WITHOUT promoting
   them to `CSKH Milestone Event` (`has_gt7d_milestone = 0`), backfills immutable `cskh_worker_code`,
   `cskh_initial_source_group`, `CSKH Worker Phone`, `cycle_number = 1`, and `active_lead_lock`, and
   re-entrantly reconciles/migrates any pre-existing `tabCSKH Marketing Cycle Meta` rows into canonical
   v6 DocTypes while preserving raw legacy rows untouched (`F-MKT-01`).
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import frappe
from frappe.utils import cint, getdate, now_datetime

from crm_cskh.services.phone_identity import parse_marketing_phone_cell
from crm_cskh.v6_models import (
	MIN_MILESTONE_CONFIRMED_WORKDAYS,
	authorized_v6_write,
	ensure_v6_custom_fields,
	ensure_v6_indexes,
	ensure_v6_seeds,
)

_SOURCE_ALIAS_MAP = {
	"worker": "worker_self_report",
	"worker_self_report": "worker_self_report",
	"coordinator": "coordinator_confirm",
	"coordinator_confirm": "coordinator_confirm",
	"factory_hr": "factory_attendance_list",
	"attendance_sheet": "factory_attendance_list",
	"factory_attendance_list": "factory_attendance_list",
	"manager_audit": "manager_audit",
	"other": "coordinator_confirm",
}


def _infer_source_group(raw_val: str | None) -> str:
	from crm_cskh.services.marketing_import import normalize_source_group

	low = str(raw_val or "").strip().lower()
	if not low:
		return "other"
	matched = normalize_source_group(None, raw_val)
	if matched != "other":
		return matched
	if "zalo" in low:
		return "self_sourced"
	return "other"


def _infer_source_group_sql(col_expr: str) -> str:
	probe = f"lower(coalesce({col_expr}, ''))"
	return f"""case
		when {probe} like '%facebook%' or {probe} in ('fb', 'fb ads') then 'facebook_ads'
		when {probe} like '%tiktok%' or {probe} like '%tik tok%' then 'tiktok_ads'
		when {probe} like '%ctv%' or {probe} like '%cong tac vien%' or {probe} like '%cộng tác viên%'
			or {probe} like '%gioi thieu%' or {probe} like '%giới thiệu%' then 'ctv_referral'
		when {probe} like '%cham soc lai%' or {probe} like '%chăm sóc lại%'
			or {probe} like '%cham lai%' or {probe} like '%chăm lại%'
			or {probe} like '%nld cu%' or {probe} like '%nlđ cũ%'
			or {probe} like '%da nghi%' or {probe} like '%đã nghỉ%'
			or {probe} like '%recare%' then 'resigned_recare'
		when {probe} like '%tu khai thac%' or {probe} like '%tự khai thác%' or {probe} like '%self%' then 'self_sourced'
		when coalesce({col_expr}, '') = '' then 'other'
		else 'other'
	end"""


def backfill_v6_worker_and_cycle_metadata() -> None:
	if frappe.db.table_exists("CRM Lead"):
		if frappe.db.has_column("CRM Lead", "cskh_worker_code"):
			frappe.db.sql(
				"""
				update `tabCRM Lead`
				set `cskh_worker_code` = concat('WKR-', `name`)
				where `cskh_worker_code` is null or `cskh_worker_code` = ''
				"""
			)
		if frappe.db.has_column("CRM Lead", "cskh_raw_phone_initial"):
			frappe.db.sql(
				"""
				update `tabCRM Lead`
				set `cskh_raw_phone_initial` = `mobile_no`
				where (`cskh_raw_phone_initial` is null or `cskh_raw_phone_initial` = '')
				  and coalesce(`mobile_no`, '') != ''
				"""
			)
		if frappe.db.has_column("CRM Lead", "cskh_initial_source_group"):
			src_case = _infer_source_group_sql("`source`")
			frappe.db.sql(
				f"""
				update `tabCRM Lead`
				set `cskh_initial_source_group` = {src_case},
				    `cskh_initial_source_detail` = coalesce(nullif(`cskh_initial_source_detail`, ''), `source`)
				where `cskh_initial_source_group` is null or `cskh_initial_source_group` = ''
				"""
			)
		if frappe.db.table_exists("CSKH Worker Phone"):
			leads_with_phone = frappe.db.sql(
				"""
				select `name`, `mobile_no`, `cskh_raw_phone_initial`
				from `tabCRM Lead`
				where coalesce(`mobile_no`, '') != ''
				""",
				as_dict=True,
			)
			with authorized_v6_write():
				for lrow in leads_with_phone or []:
					parsed = parse_marketing_phone_cell(lrow.get("mobile_no"), accept_missing_zero=False)
					if not parsed.get("ok"):
						continue
					canon = str(parsed["primary_canonical"])
					exists_wp = frappe.db.exists(
						"CSKH Worker Phone",
						{"lead": lrow["name"], "normalized_phone": canon},
					)
					if not exists_wp:
						frappe.get_doc(
							{
								"doctype": "CSKH Worker Phone",
								"lead": lrow["name"],
								"raw_phone": str(
									lrow.get("cskh_raw_phone_initial") or lrow.get("mobile_no") or canon
								)[:64],
								"normalized_phone": canon,
								"phone_role": "primary",
								"is_active": 1,
								"allow_shared_identity": 0,
								"recorded_by": "Administrator",
								"recorded_at": now_datetime(),
							}
						).insert(ignore_permissions=True)

	if frappe.db.table_exists("CSKH Work Item"):
		if frappe.db.has_column("CSKH Work Item", "cycle_number"):
			frappe.db.sql(
				"""
				update `tabCSKH Work Item`
				set `cycle_number` = 1
				where coalesce(`cycle_number`, 0) < 1
				"""
			)
		if frappe.db.has_column("CSKH Work Item", "active_lead_lock"):
			if frappe.db.table_exists("CSKH Active Claim"):
				frappe.db.sql(
					"""
					update `tabCSKH Work Item`
					set `active_lead_lock` = case
						when `status` in ('assigned', 'in_progress', 'on_hold') then `lead`
						when `status` = 'queued' and exists (
							select 1 from `tabCSKH Active Claim` ac
							where ac.`work_item` = `tabCSKH Work Item`.`name`
						) then `lead`
						else null
					end
					"""
				)
			else:
				frappe.db.sql(
					"""
					update `tabCSKH Work Item`
					set `active_lead_lock` = case
						when `status` in ('assigned', 'in_progress', 'on_hold') then `lead`
						else null
					end
					"""
				)
		if frappe.db.has_column("CSKH Work Item", "legacy_7d_rule"):
			frappe.db.sql(
				"""
				update `tabCSKH Work Item`
				set `legacy_7d_rule` = 1,
				    `has_gt7d_milestone` = 0
				where (`worker_stage` = 'completed_7_days' or `completed_7d_at` is not null)
				  and coalesce(`has_gt7d_milestone`, 0) = 0
				"""
			)
		if frappe.db.has_column("CSKH Work Item", "cycle_source_group"):
			frappe.db.sql(
				f"""
				update `tabCSKH Work Item`
				set `cycle_source_group` = case
					when `source_type` = 'self_sourced' then 'self_sourced'
					else {_infer_source_group_sql("`acquisition_channel`")}
				end
				where `cycle_source_group` is null or `cycle_source_group` = ''
				"""
			)


def _safe_iso_date(val: object) -> date | None:
	if not val:
		return None
	try:
		return getdate(str(val)[:10])
	except Exception:
		return None


def reconcile_and_migrate_legacy_cycle_meta(*, dry_run: bool = False) -> dict[str, object]:
	"""Audit, preserve, and idempotently migrate any pre-existing `tabCSKH Marketing Cycle Meta` rows into v6 DocTypes (`F-MKT-01`).

	Safety & Re-entrancy Guarantees:
	- NEVER creates `tabCSKH Marketing Cycle Meta` if absent.
	- NEVER deletes or alters raw rows in `tabCSKH Marketing Cycle Meta` (kept intact as read-only archive).
	- Deterministic `idempotency_key`s (`mcm-v6-*`) guarantee repeated runs produce 0 duplicate appointments,
	  placements, workday confirmations, or milestone events.
	- Historical 7-day records (`completed_7_days` / `< 8` confirmed actual workdays) remain tagged
	  `legacy_7d_rule = 1` and are NEVER promoted into `>= 8`-day `CSKH Milestone Event`s.
	"""
	summary: dict[str, object] = {
		"table_exists": False,
		"dry_run": bool(dry_run),
		"total_rows": 0,
		"lead_meta_rows": 0,
		"cycle_meta_rows": 0,
		"migrated_leads": 0,
		"migrated_work_items": 0,
		"migrated_interviews": 0,
		"migrated_joinings": 0,
		"migrated_placements": 0,
		"migrated_confirmations": 0,
		"migrated_milestones": 0,
		"already_reconciled_rows": 0,
		"preserved_legacy_7d": 0,
		"skipped_orphan_or_invalid": 0,
		"reconciled": True,
		"details": [],
	}
	if not hasattr(frappe, "db") or not frappe.db.table_exists("CSKH Marketing Cycle Meta"):
		return summary

	summary["table_exists"] = True
	raw_rows = frappe.db.sql(
		"select `name`, `lead`, `meta_json`, `modified` from `tabCSKH Marketing Cycle Meta` order by `name` asc",
		as_dict=True,
	)
	summary["total_rows"] = len(raw_rows or [])
	if not raw_rows:
		return summary

	details: list[dict[str, object]] = []
	for r in raw_rows:
		row_key = str(r.get("name") or "")
		raw_json = r.get("meta_json")
		try:
			meta = json.loads(raw_json) if isinstance(raw_json, str) and raw_json.strip() else {}
		except Exception:
			summary["skipped_orphan_or_invalid"] = int(summary["skipped_orphan_or_invalid"]) + 1
			details.append({"key": row_key, "status": "invalid_json"})
			continue
		if not isinstance(meta, dict):
			summary["skipped_orphan_or_invalid"] = int(summary["skipped_orphan_or_invalid"]) + 1
			details.append({"key": row_key, "status": "non_object_json"})
			continue

		# 1. Lead origin metadata (`LEAD:<lead_id>`)
		if row_key.startswith("LEAD:"):
			summary["lead_meta_rows"] = int(summary["lead_meta_rows"]) + 1
			lead_id = str(r.get("lead") or row_key[5:]).strip()
			if not lead_id or not frappe.db.exists("CRM Lead", lead_id):
				summary["skipped_orphan_or_invalid"] = int(summary["skipped_orphan_or_invalid"]) + 1
				details.append({"key": row_key, "status": "orphan_lead"})
				continue
			lead_vals = (
				frappe.db.get_value(
					"CRM Lead",
					lead_id,
					["cskh_initial_source_group", "cskh_initial_source_detail", "cskh_initial_referrer"],
					as_dict=True,
				)
				or {}
			)
			lead_updates: dict[str, object] = {}
			orig_src = str(meta.get("original_source") or "").strip()
			orig_ref = str(meta.get("original_referrer") or "").strip()
			if orig_src and not lead_vals.get("cskh_initial_source_group"):
				lead_updates["cskh_initial_source_group"] = _infer_source_group(orig_src)
			if orig_src and not lead_vals.get("cskh_initial_source_detail"):
				lead_updates["cskh_initial_source_detail"] = orig_src[:140]
			if (
				orig_ref
				and not lead_vals.get("cskh_initial_referrer")
				and frappe.db.exists("CSKH Referrer", orig_ref)
			):
				lead_updates["cskh_initial_referrer"] = orig_ref
			if lead_updates:
				if not dry_run:
					frappe.db.set_value("CRM Lead", lead_id, lead_updates, update_modified=False)
				summary["migrated_leads"] = int(summary["migrated_leads"]) + 1
				details.append({"key": row_key, "status": "migrated_lead", "fields": sorted(lead_updates)})
			else:
				summary["already_reconciled_rows"] = int(summary["already_reconciled_rows"]) + 1
				details.append({"key": row_key, "status": "already_reconciled"})
			continue

		# 2. Cycle metadata (`<work_item_id>`)
		summary["cycle_meta_rows"] = int(summary["cycle_meta_rows"]) + 1
		wi_id = row_key
		if not wi_id or not frappe.db.exists("CSKH Work Item", wi_id):
			summary["skipped_orphan_or_invalid"] = int(summary["skipped_orphan_or_invalid"]) + 1
			details.append({"key": row_key, "status": "orphan_work_item"})
			continue

		wi = frappe.db.get_value(
			"CSKH Work Item",
			wi_id,
			[
				"name",
				"lead",
				"campaign",
				"status",
				"assigned_to",
				"owner_at_close",
				"closed_by",
				"worker_stage",
				"workdays_completed",
				"completed_7d_at",
				"legacy_7d_rule",
				"has_gt7d_milestone",
				"cycle_source_group",
				"referrer",
				"target_factory",
				"target_industrial_zone",
			],
			as_dict=True,
		)
		if not wi:
			summary["skipped_orphan_or_invalid"] = int(summary["skipped_orphan_or_invalid"]) + 1
			continue

		lead_id = str(wi.get("lead") or r.get("lead") or "")
		eff_owner = str(
			wi.get("assigned_to") or wi.get("owner_at_close") or wi.get("closed_by") or "Administrator"
		)
		meta_days = cint(meta.get("confirmed_workdays") or wi.get("workdays_completed") or 0)
		is_hist_7d = bool(
			cint(wi.get("legacy_7d_rule") or 0)
			or (
				(str(wi.get("worker_stage") or "") == "completed_7_days" or wi.get("completed_7d_at"))
				and meta_days < MIN_MILESTONE_CONFIRMED_WORKDAYS
			)
		)

		row_actions: list[str] = []
		wi_updates: dict[str, object] = {}
		if is_hist_7d:
			summary["preserved_legacy_7d"] = int(summary["preserved_legacy_7d"]) + 1
			if not cint(wi.get("legacy_7d_rule") or 0):
				wi_updates["legacy_7d_rule"] = 1
			if cint(wi.get("has_gt7d_milestone") or 0):
				wi_updates["has_gt7d_milestone"] = 0

		cyc_src_raw = str(meta.get("cycle_source") or "").strip()
		if cyc_src_raw and not wi.get("cycle_source_group"):
			wi_updates["cycle_source_group"] = _infer_source_group(cyc_src_raw)
		ref_code = str(meta.get("referrer") or "").strip()
		if ref_code and not wi.get("referrer") and frappe.db.exists("CSKH Referrer", ref_code):
			wi_updates["referrer"] = ref_code
		fac_txt = str(meta.get("target_factory") or wi.get("target_factory") or "").strip()
		iz_txt = str(meta.get("target_industrial_zone") or wi.get("target_industrial_zone") or "").strip()
		if fac_txt and not wi.get("target_factory"):
			wi_updates["target_factory"] = fac_txt[:140]
		if iz_txt and not wi.get("target_industrial_zone"):
			wi_updates["target_industrial_zone"] = iz_txt[:140]

		if wi_updates:
			if not dry_run:
				frappe.db.set_value("CSKH Work Item", wi_id, wi_updates, update_modified=False)
			summary["migrated_work_items"] = int(summary["migrated_work_items"]) + 1
			row_actions.append("work_item_fields")

		# 2a. Interview Appointment
		iv_date = _safe_iso_date(meta.get("interview_date"))
		if iv_date and frappe.db.table_exists("CSKH Interview Appointment"):
			iv_idem = f"mcm-v6-iv:{wi_id}"
			has_iv = frappe.db.exists("CSKH Interview Appointment", {"work_item": wi_id})
			if not has_iv:
				iv_st_raw = str(meta.get("interview_status") or "pending").strip().lower()
				iv_st = {
					"pending": "pending",
					"rescheduled": "pending",
					"passed": "passed",
					"failed": "failed",
					"no_show": "no_show",
					"cancelled": "canceled",
					"canceled": "canceled",
				}.get(iv_st_raw, "pending")
				iv_time = str(meta.get("interview_time") or "08:30").strip()[:5]
				if len(iv_time) != 5 or ":" not in iv_time:
					iv_time = "08:30"
				att_d = _safe_iso_date(meta.get("actual_interview_date"))
				att_dt_str = (
					f"{att_d.isoformat()} {iv_time}:00" if (att_d and iv_st in ("passed", "failed")) else None
				)
				if not dry_run:
					with authorized_v6_write():
						frappe.get_doc(
							{
								"doctype": "CSKH Interview Appointment",
								"work_item": wi_id,
								"lead": lead_id,
								"campaign": wi.get("campaign"),
								"receiving_company": fac_txt[:140] or "Đơn vị tiếp nhận",
								"industrial_zone": iz_txt[:140],
								"scheduled_at": f"{iv_date.isoformat()} {iv_time}:00",
								"location": str(meta.get("interview_location") or "")[:200],
								"status": iv_st,
								"attended_at": att_dt_str,
								"outcome_reason": str(meta.get("interview_note") or "")[:500],
								"owner_user": eff_owner,
								"result_owner": eff_owner if att_dt_str else None,
								"reschedule_count": cint(meta.get("interview_reschedule_count") or 0),
								"reschedule_history_json": json.dumps(
									meta.get("interview_history")
									if isinstance(meta.get("interview_history"), list)
									else [],
									ensure_ascii=False,
								),
								"idempotency_key": iv_idem,
							}
						).insert(ignore_permissions=True)
				summary["migrated_interviews"] = int(summary["migrated_interviews"]) + 1
				row_actions.append("interview_appointment")

		# 2b. Joining Appointment
		exp_join_d = _safe_iso_date(meta.get("expected_join_date"))
		ja_name: str | None = None
		if exp_join_d and frappe.db.table_exists("CSKH Joining Appointment"):
			existing_ja = frappe.db.get_value("CSKH Joining Appointment", {"work_item": wi_id}, "name")
			if existing_ja:
				ja_name = str(existing_ja)
			else:
				ja_st_raw = str(meta.get("joining_status") or "pending").strip().lower()
				ja_st = {
					"pending": "pending",
					"rescheduled": "pending",
					"joined": "joined",
					"no_show": "no_show",
					"cancelled": "canceled",
					"canceled": "canceled",
				}.get(ja_st_raw, "pending")
				if not dry_run:
					with authorized_v6_write():
						ja_doc = frappe.get_doc(
							{
								"doctype": "CSKH Joining Appointment",
								"work_item": wi_id,
								"lead": lead_id,
								"campaign": wi.get("campaign"),
								"skip_interview_reason": str(
									meta.get("skip_interview_reason") or "Chuyển đổi từ dữ liệu đợt cũ"
								)[:500],
								"receiving_company": fac_txt[:140] or "Đơn vị tiếp nhận",
								"industrial_zone": iz_txt[:140],
								"position_shift": str(meta.get("target_position") or "")[:140],
								"expected_start_date": exp_join_d.isoformat(),
								"status": ja_st,
								"outcome_reason": str(meta.get("joining_note") or "")[:500],
								"owner_user": eff_owner,
								"idempotency_key": f"mcm-v6-ja:{wi_id}",
							}
						).insert(ignore_permissions=True)
						ja_name = str(ja_doc.name)
				summary["migrated_joinings"] = int(summary["migrated_joinings"]) + 1
				row_actions.append("joining_appointment")

		# 2c. Actual Placement + Workday Confirmations + >=8-day Milestone Event
		act_start_d = _safe_iso_date(meta.get("actual_start_date"))
		if act_start_d and frappe.db.table_exists("CSKH Placement"):
			plc_owner = str(meta.get("owner_at_placement") or eff_owner)
			leave_d = _safe_iso_date(meta.get("leave_date"))
			w_status_raw = str(meta.get("working_status") or "working").strip().lower()
			emp_status = "resigned" if (leave_d or w_status_raw.startswith("left")) else "working"
			exp_ms_chk = _safe_iso_date(meta.get("expected_milestone_check_date")) or (
				act_start_d + timedelta(days=MIN_MILESTONE_CONFIRMED_WORKDAYS)
			)
			existing_plc = frappe.db.get_value("CSKH Placement", {"work_item": wi_id}, "name")
			plc_id = str(existing_plc) if existing_plc else None

			raw_hist = (
				meta.get("workday_confirmations")
				if isinstance(meta.get("workday_confirmations"), list) and meta.get("workday_confirmations")
				else meta.get("confirmation_history")
			)
			hist_entries = list(raw_hist) if isinstance(raw_hist, list) and raw_hist else []
			if not hist_entries and meta_days > 0:
				hist_entries = [
					{
						"check_date": str(meta.get("workday_check_date") or act_start_d.isoformat())[:10],
						"confirmed_workdays": meta_days,
						"working_status": "left" if emp_status == "resigned" else "working",
						"confirmation_source": str(
							meta.get("over_7d_source")
							or meta.get("confirmation_source")
							or "coordinator_confirm"
						),
						"evidence_note": str(
							meta.get("over_7d_evidence")
							or meta.get("evidence_note")
							or "Đối soát chuyển đổi từ hồ sơ đợt"
						),
						"confirmed_by": str(
							meta.get("over_7d_confirmed_by") or meta.get("confirmed_by") or plc_owner
						),
					}
				]

			qualifying_gt7d = (
				not is_hist_7d
				and meta_days >= MIN_MILESTONE_CONFIRMED_WORKDAYS
				and bool(
					str(meta.get("over_7d_evidence") or meta.get("evidence_note") or "").strip()
					or hist_entries
				)
			)
			closure_type = ""
			if emp_status == "resigned":
				if qualifying_gt7d:
					closure_type = "resigned_after_milestone"
				elif leave_d and str(meta.get("leave_reason") or "").strip():
					closure_type = "resigned_before_milestone"
				else:
					closure_type = "resigned_unverified"

			if not plc_id:
				if not dry_run:
					with authorized_v6_write():
						plc_doc = frappe.get_doc(
							{
								"doctype": "CSKH Placement",
								"work_item": wi_id,
								"lead": lead_id,
								"campaign": wi.get("campaign"),
								"cycle_source_group": wi_updates.get("cycle_source_group")
								or wi.get("cycle_source_group")
								or _infer_source_group(cyc_src_raw),
								"referrer": wi_updates.get("referrer") or wi.get("referrer"),
								"joining_appointment": ja_name,
								"receiving_company": fac_txt[:140] or "Đơn vị tiếp nhận",
								"industrial_zone": iz_txt[:140],
								"position_shift": str(
									meta.get("actual_position") or meta.get("target_position") or ""
								)[:140],
								"actual_start_date": act_start_d.isoformat(),
								"owner_at_placement": plc_owner,
								"employment_status": emp_status,
								"latest_confirmed_days": meta_days,
								"latest_check_date": (
									_safe_iso_date(meta.get("workday_check_date")) or act_start_d
								).isoformat()
								if meta_days > 0
								else None,
								"expected_milestone_check_date": exp_ms_chk.isoformat(),
								"has_effective_milestone": 1 if qualifying_gt7d else 0,
								"resigned_date": leave_d.isoformat() if leave_d else None,
								"resignation_reason": str(meta.get("leave_reason") or "")[:500],
								"closure_type": closure_type,
								"idempotency_key": f"mcm-v6-plc:{wi_id}",
							}
						).insert(ignore_permissions=True)
						plc_id = str(plc_doc.name)
						frappe.db.set_value(
							"CSKH Work Item", wi_id, "placement", plc_id, update_modified=False
						)
				summary["migrated_placements"] = int(summary["migrated_placements"]) + 1
				row_actions.append("placement")

			# Workday Confirmations
			latest_conf_id: str | None = None
			if (plc_id or dry_run) and hist_entries and frappe.db.table_exists("CSKH Workday Confirmation"):
				prev_d = 0
				for idx, h_entry in enumerate(hist_entries, start=1):
					if not isinstance(h_entry, dict):
						continue
					wdc_idem = f"mcm-v6-wdc:{wi_id}:{idx}"
					existing_wdc = (
						frappe.db.get_value(
							"CSKH Workday Confirmation",
							{"placement": plc_id, "idempotency_key": wdc_idem},
							"name",
						)
						if plc_id
						else None
					)
					c_days = max(0, cint(h_entry.get("confirmed_workdays") or 0))
					if existing_wdc:
						latest_conf_id = str(existing_wdc)
						prev_d = c_days
						continue
					chk_d = _safe_iso_date(h_entry.get("check_date")) or act_start_d
					if chk_d < act_start_d:
						chk_d = act_start_d
					src_mapped = _SOURCE_ALIAS_MAP.get(
						str(h_entry.get("confirmation_source") or "").strip().lower(),
						"coordinator_confirm",
					)
					basis_txt = (
						str(h_entry.get("evidence_note") or meta.get("evidence_note") or "").strip()
						or "Chuyển đổi lịch sử xác nhận ngày công"
					)[:1000]
					if not dry_run and plc_id:
						with authorized_v6_write():
							wdc_doc = frappe.get_doc(
								{
									"doctype": "CSKH Workday Confirmation",
									"placement": plc_id,
									"work_item": wi_id,
									"lead": lead_id,
									"check_date": chk_d.isoformat(),
									"confirmed_days": c_days,
									"previous_confirmed_days": prev_d,
									"is_decrease_correction": 1 if c_days < prev_d else 0,
									"correction_reason": str(h_entry.get("decrease_reason") or "")[:500],
									"employment_status": "resigned"
									if str(h_entry.get("working_status") or "") == "left"
									else "working",
									"verified_by": str(h_entry.get("confirmed_by") or plc_owner),
									"verified_at": h_entry.get("confirmed_at") or now_datetime(),
									"source_type": src_mapped,
									"basis_note": basis_txt,
									"idempotency_key": wdc_idem,
								}
							).insert(ignore_permissions=True)
							latest_conf_id = str(wdc_doc.name)
					prev_d = c_days
					summary["migrated_confirmations"] = int(summary["migrated_confirmations"]) + 1
					row_actions.append(f"workday_confirmation_{idx}")

			# Milestone Event (STRICTLY >= 8 confirmed actual workdays, NEVER for historical 7-day rows!)
			if qualifying_gt7d and frappe.db.table_exists("CSKH Milestone Event"):
				existing_ms = (
					frappe.db.get_value(
						"CSKH Milestone Event",
						{"placement": plc_id, "status": "effective"},
						"name",
					)
					if plc_id
					else None
				)
				if not existing_ms:
					ach_d = (
						_safe_iso_date(meta.get("over_7d_achieved_at"))
						or _safe_iso_date(meta.get("workday_check_date"))
						or exp_ms_chk
					)
					if not dry_run and plc_id:
						with authorized_v6_write():
							ms_doc = frappe.get_doc(
								{
									"doctype": "CSKH Milestone Event",
									"placement": plc_id,
									"active_placement_lock": plc_id,
									"work_item": wi_id,
									"lead": lead_id,
									"source_confirmation": latest_conf_id,
									"status": "effective",
									"confirmed_days_at_milestone": meta_days,
									"achieved_date": ach_d.isoformat(),
									"confirmed_at": meta.get("over_7d_achieved_at") or now_datetime(),
									"confirmed_by": str(meta.get("confirmed_by") or plc_owner),
									"credited_owner": plc_owner,
									"is_late_post_resignation": 0,
									"idempotency_key": f"mcm-v6-ms:{wi_id}",
								}
							).insert(ignore_permissions=True)
							frappe.db.set_value(
								"CSKH Placement",
								plc_id,
								{"has_effective_milestone": 1, "effective_milestone": ms_doc.name},
								update_modified=False,
							)
							frappe.db.set_value(
								"CSKH Work Item",
								wi_id,
								{"has_gt7d_milestone": 1, "legacy_7d_rule": 0},
								update_modified=False,
							)
					summary["migrated_milestones"] = int(summary["migrated_milestones"]) + 1
					row_actions.append("milestone_event")

		if row_actions:
			details.append({"key": row_key, "status": "migrated", "actions": row_actions})
		else:
			summary["already_reconciled_rows"] = int(summary["already_reconciled_rows"]) + 1
			details.append({"key": row_key, "status": "already_reconciled"})

	summary["details"] = details
	return summary


def audit_and_remediate_misclassified_other_source_groups(
	*, apply: bool = False, actor: str = "Administrator"
) -> dict[str, object]:
	"""F-MKT-09 (`NT07`): Read-only audit (`apply=False` default) and evidence-backed remediation (`apply=True`) for DEV records misclassified as `'other'`.

	Guarantees:
	- `apply=False` (default) performs ZERO database writes and returns deterministic counts & row-level evidence.
	- Only rows with explicit stored evidence (`acquisition_channel` / `cskh_initial_source_detail` / `source` matching
	  a canonical Vietnamese accented/unaccented label, or `reopen_reason_type == 'resigned_recare'` with generic `'other'`/empty label)
	  are proposed/remediated.
	- Legitimate `'other'` records (e.g. `'Zalo'`, `'Website'`, `'Nguồn khác'`, `'Tuyển trực tiếp cổng KCN'`, `'Đổi đơn vị tiếp nhận'`,
	  or rows without non-`'other'` evidence) are 100% preserved untouched.
	- When `apply=True`, syncs `CSKH Placement.cycle_source_group` if present and records an append-only `CSKH Audit Event` per row.
	"""
	from collections import Counter

	from crm_cskh.services.marketing_import import normalize_source_group

	wi_by_proposed: Counter[str] = Counter()
	wi_remediable: list[dict[str, object]] = []
	wi_preserved_samples: list[dict[str, object]] = []
	wi_other_total = 0
	wi_preserved_count = 0
	placements_synced = 0
	audit_logged = 0

	if (
		hasattr(frappe, "db")
		and frappe.db.table_exists("CSKH Work Item")
		and frappe.db.has_column("CSKH Work Item", "cycle_source_group")
	):
		ac_col = (
			"`acquisition_channel`" if frappe.db.has_column("CSKH Work Item", "acquisition_channel") else "''"
		)
		rrt_col = (
			"`reopen_reason_type`" if frappe.db.has_column("CSKH Work Item", "reopen_reason_type") else "''"
		)
		cyc_col = "`cycle_number`" if frappe.db.has_column("CSKH Work Item", "cycle_number") else "1"
		st_col = "`source_type`" if frappe.db.has_column("CSKH Work Item", "source_type") else "''"
		wi_rows = (
			frappe.db.sql(
				f"""
				select `name`, `lead`, {cyc_col} as `cycle_number`, `cycle_source_group`,
				       {ac_col} as `acquisition_channel`, {rrt_col} as `reopen_reason_type`,
				       {st_col} as `source_type`
				from `tabCSKH Work Item`
				where coalesce(`cycle_source_group`, '') = 'other'
				order by `name` asc
				""",
				as_dict=True,
			)
			or []
		)
		wi_other_total = len(wi_rows)
		for r in wi_rows:
			wi_id = str(r["name"])
			lead_id = str(r.get("lead") or "")
			acq = str(r.get("acquisition_channel") or "").strip()
			rrt = str(r.get("reopen_reason_type") or "").strip()

			proposed_grp: str | None = None
			basis = ""
			inferred = normalize_source_group(None, acq) if acq else "other"
			if inferred != "other":
				proposed_grp = inferred
				basis = f"acquisition_channel='{acq}'"
			elif rrt == "resigned_recare" and acq in ("", "other"):
				proposed_grp = "resigned_recare"
				basis = "reopen_reason_type='resigned_recare'"

			if proposed_grp and proposed_grp != "other":
				wi_by_proposed[proposed_grp] += 1
				entry = {
					"work_item": wi_id,
					"lead": lead_id,
					"cycle_number": cint(r.get("cycle_number") or 1),
					"current_group": "other",
					"proposed_group": proposed_grp,
					"acquisition_channel": acq,
					"reopen_reason_type": rrt,
					"evidence_basis": basis,
				}
				wi_remediable.append(entry)
				if apply:
					frappe.db.set_value(
						"CSKH Work Item", wi_id, "cycle_source_group", proposed_grp, update_modified=False
					)
					plc_id = (
						frappe.db.get_value(
							"CSKH Placement",
							{"work_item": wi_id, "cycle_source_group": "other"},
							"name",
						)
						if frappe.db.table_exists("CSKH Placement")
						else None
					)
					if plc_id:
						with authorized_v6_write():
							frappe.db.set_value(
								"CSKH Placement",
								str(plc_id),
								"cycle_source_group",
								proposed_grp,
								update_modified=False,
							)
						placements_synced += 1
					if frappe.db.table_exists("CSKH Audit Event"):
						with authorized_v6_write():
							frappe.get_doc(
								{
									"doctype": "CSKH Audit Event",
									"entity_type": "CSKH Work Item",
									"entity_name": wi_id,
									"lead": lead_id or None,
									"work_item": wi_id,
									"placement": str(plc_id) if plc_id else None,
									"event_type": "source_group_remediation_f_mkt_09",
									"actor": actor,
									"occurred_at": now_datetime(),
									"reason": f"Sửa nhóm nguồn đợt bị gán nhầm 'other' do lỗi bỏ dấu F-MKT-09 ({basis})",
									"before_json": json.dumps(
										{"cycle_source_group": "other"}, ensure_ascii=False
									),
									"after_json": json.dumps(
										{
											"cycle_source_group": proposed_grp,
											"acquisition_channel_preserved": acq,
										},
										ensure_ascii=False,
									),
								}
							).insert(ignore_permissions=True)
						audit_logged += 1
			else:
				wi_preserved_count += 1
				if len(wi_preserved_samples) < 20:
					wi_preserved_samples.append(
						{
							"work_item": wi_id,
							"lead": lead_id,
							"acquisition_channel": acq,
							"reopen_reason_type": rrt,
							"reason_preserved": "no_canonical_source_evidence",
						}
					)

	lead_by_proposed: Counter[str] = Counter()
	lead_remediable: list[dict[str, object]] = []
	lead_other_total = 0
	lead_preserved_count = 0

	if (
		hasattr(frappe, "db")
		and frappe.db.table_exists("CRM Lead")
		and frappe.db.has_column("CRM Lead", "cskh_initial_source_group")
	):
		det_col = (
			"`cskh_initial_source_detail`"
			if frappe.db.has_column("CRM Lead", "cskh_initial_source_detail")
			else "''"
		)
		src_col = "`source`" if frappe.db.has_column("CRM Lead", "source") else "''"
		lead_rows = (
			frappe.db.sql(
				f"""
				select `name`, `cskh_initial_source_group`, {det_col} as `cskh_initial_source_detail`, {src_col} as `source`
				from `tabCRM Lead`
				where coalesce(`cskh_initial_source_group`, '') = 'other'
				order by `name` asc
				""",
				as_dict=True,
			)
			or []
		)
		lead_other_total = len(lead_rows)
		for lr in lead_rows:
			lid = str(lr["name"])
			det = str(lr.get("cskh_initial_source_detail") or lr.get("source") or "").strip()
			inf_l = normalize_source_group(None, det) if det else "other"
			if inf_l != "other":
				lead_by_proposed[inf_l] += 1
				lead_remediable.append(
					{
						"lead": lid,
						"current_group": "other",
						"proposed_group": inf_l,
						"initial_source_detail": det,
						"evidence_basis": f"initial_source_detail='{det}'",
					}
				)
				if apply:
					frappe.db.set_value(
						"CRM Lead", lid, "cskh_initial_source_group", inf_l, update_modified=False
					)
					if frappe.db.table_exists("CSKH Audit Event"):
						with authorized_v6_write():
							frappe.get_doc(
								{
									"doctype": "CSKH Audit Event",
									"entity_type": "CRM Lead",
									"entity_name": lid,
									"lead": lid,
									"event_type": "source_group_remediation_f_mkt_09",
									"actor": actor,
									"occurred_at": now_datetime(),
									"reason": f"Sửa nguồn gốc ban đầu bị gán nhầm 'other' có căn cứ ({det})",
									"before_json": json.dumps(
										{"cskh_initial_source_group": "other"}, ensure_ascii=False
									),
									"after_json": json.dumps(
										{"cskh_initial_source_group": inf_l, "detail_preserved": det},
										ensure_ascii=False,
									),
								}
							).insert(ignore_permissions=True)
						audit_logged += 1
			else:
				lead_preserved_count += 1

	return {
		"mode": "applied" if apply else "read_only_audit",
		"apply": bool(apply),
		"work_items_other_total": wi_other_total,
		"work_items_remediable_count": len(wi_remediable),
		"work_items_legitimate_other_preserved_count": wi_preserved_count,
		"work_items_by_proposed_group": dict(sorted(wi_by_proposed.items())),
		"work_items_remediable_items": wi_remediable,
		"work_items_preserved_samples": wi_preserved_samples,
		"leads_other_total": lead_other_total,
		"leads_remediable_count": len(lead_remediable),
		"leads_legitimate_other_preserved_count": lead_preserved_count,
		"leads_by_proposed_group": dict(sorted(lead_by_proposed.items())),
		"leads_remediable_items": lead_remediable,
		"placements_synced_count": placements_synced,
		"audit_events_logged_count": audit_logged,
	}


def backfill_lead_source_catalog_metadata() -> dict[str, int]:
	"""Idempotently backfill `cskh_source_group` and `cskh_normalized_name_key` on pre-existing `CRM Lead Source` rows."""
	if not frappe.db.table_exists("CRM Lead Source"):
		return {"updated": 0, "collision_rows_skipped": 0}
	has_grp = frappe.db.has_column("CRM Lead Source", "cskh_source_group")
	has_key = frappe.db.has_column("CRM Lead Source", "cskh_normalized_name_key")
	if not (has_grp or has_key):
		return {"updated": 0, "collision_rows_skipped": 0}

	from crm_cskh.services.lead_sources import infer_default_source_group, lead_source_dedup_key

	sel_cols = ["`name`", "`source_name`"]
	if has_grp:
		sel_cols.append("`cskh_source_group`")
	if has_key:
		sel_cols.append("`cskh_normalized_name_key`")
	rows = (
		frappe.db.sql(
			f"select {', '.join(sel_cols)} from `tabCRM Lead Source` order by `creation` asc, `name` asc",
			as_dict=True,
		)
		or []
	)
	seen_keys: set[str] = set()
	if has_key:
		for r in rows:
			existing_k = str(r.get("cskh_normalized_name_key") or "").strip()
			if existing_k:
				seen_keys.add(existing_k)

	updated_cnt = 0
	collision_skipped = 0
	for r in rows:
		rec_name = str(r.get("name") or "")
		src_name = str(r.get("source_name") or rec_name).strip()
		if not rec_name or not src_name:
			continue
		updates: dict[str, object] = {}
		if has_grp and not str(r.get("cskh_source_group") or "").strip():
			updates["cskh_source_group"] = infer_default_source_group(src_name)
		if has_key and not str(r.get("cskh_normalized_name_key") or "").strip():
			dkey = lead_source_dedup_key(src_name)
			if dkey and dkey not in seen_keys:
				updates["cskh_normalized_name_key"] = dkey
				seen_keys.add(dkey)
			elif dkey:
				collision_skipped += 1
		if updates:
			frappe.db.set_value("CRM Lead Source", rec_name, updates, update_modified=False)
			updated_cnt += 1
	return {"updated": updated_cnt, "collision_rows_skipped": collision_skipped}


def execute() -> None:
	ensure_v6_custom_fields()
	backfill_lead_source_catalog_metadata()
	backfill_v6_worker_and_cycle_metadata()
	reconcile_and_migrate_legacy_cycle_meta(dry_run=False)
	ensure_v6_indexes()
	ensure_v6_seeds()
	frappe.clear_cache()
