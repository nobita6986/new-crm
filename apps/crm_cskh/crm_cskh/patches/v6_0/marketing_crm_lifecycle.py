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
	low = str(raw_val or "").strip().lower()
	if not low:
		return "other"
	if low in ("facebook_ads", "tiktok_ads", "ctv_referral", "resigned_recare", "self_sourced", "other"):
		return low
	if "facebook" in low or "fb" in low:
		return "facebook_ads"
	if "tiktok" in low:
		return "tiktok_ads"
	if "ctv" in low or "cộng tác viên" in low or "giới thiệu" in low or "gioi thieu" in low:
		return "ctv_referral"
	if "chăm sóc lại" in low or "recare" in low:
		return "resigned_recare"
	if "tự khai thác" in low or "self" in low or "zalo" in low:
		return "self_sourced"
	return "other"


def _infer_source_group_sql(col_expr: str) -> str:
	return f"""case
		when lower(coalesce({col_expr}, '')) like '%facebook%' or lower(coalesce({col_expr}, '')) like '%fb%' then 'facebook_ads'
		when lower(coalesce({col_expr}, '')) like '%tiktok%' then 'tiktok_ads'
		when lower(coalesce({col_expr}, '')) like '%ctv%' or lower(coalesce({col_expr}, '')) like '%cộng tác viên%' or lower(coalesce({col_expr}, '')) like '%giới thiệu%' then 'ctv_referral'
		when lower(coalesce({col_expr}, '')) like '%chăm sóc lại%' or lower(coalesce({col_expr}, '')) like '%recare%' then 'resigned_recare'
		when lower(coalesce({col_expr}, '')) like '%tự khai thác%' or lower(coalesce({col_expr}, '')) like '%self%' then 'self_sourced'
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
			frappe.db.sql(
				"""
				update `tabCSKH Work Item`
				set `active_lead_lock` = case
					when `status` in ('queued', 'assigned', 'in_progress', 'on_hold') then `lead`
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


def execute() -> None:
	ensure_v6_custom_fields()
	backfill_v6_worker_and_cycle_metadata()
	reconcile_and_migrate_legacy_cycle_meta(dry_run=False)
	ensure_v6_indexes()
	ensure_v6_seeds()
	frappe.clear_cache()
