"""v6_0 migration patch: CRM Marketing & Worker Care full lifecycle, >=8-day milestone & legacy freeze.

Idempotent across repeated `bench migrate` runs (`G06` double-migrate invariant):
1. Ensures v6 Custom Fields on `CRM Lead` and `CRM Task`.
2. Migrates `CSKH Work Item` composite unique key from `(campaign, lead)` to `(campaign, lead, cycle_number)`
   and adds v6 composite uniqueness & reporting indexes.
3. Seeds Plan §5.3 contact outcomes (`working_elsewhere`, `not_suitable`) and disables legacy manual
   7-day/stage outcomes (`completed_7_days`, etc.) from manual contact-attempt selection while keeping
   historical records 100% readable.
4. Freezes historical `worker_stage = 'completed_7_days'` rows with `legacy_7d_rule = 1` WITHOUT promoting
   them to `CSKH Milestone Event` (`has_gt7d_milestone = 0`), and backfills immutable `cskh_worker_code`,
   `cskh_initial_source_group`, `cycle_number = 1`, and `active_lead_lock` on pre-existing rows.
"""

from __future__ import annotations

import frappe

from crm_cskh.v6_models import ensure_v6_custom_fields, ensure_v6_indexes, ensure_v6_seeds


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
				set `legacy_7d_rule` = 1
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


def execute() -> None:
	ensure_v6_custom_fields()
	backfill_v6_worker_and_cycle_metadata()
	ensure_v6_indexes()
	ensure_v6_seeds()
	frappe.clear_cache()
