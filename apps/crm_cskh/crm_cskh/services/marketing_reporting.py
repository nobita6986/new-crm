"""CRM Marketing per-CSKH Overview, Placement Retention Cohort (A/B/C/D), Constituent Drilldown & .xlsx Export.

Implements Plan §8, §9, Acceptance Criteria NT16-NT19, and Remediation Findings `F-MKT-05` & `F-MKT-06`:
- Database-pushed filtering (`SQL WHERE` pushdown) for RBAC scope (`system | team | self | bod`), date/datetime
  periods, and all 7 report dimensions (zero full-table Python scans).
- Unified canonical SQL query definitions shared 1:1 across Overview summary cards, per-CSKH rows, Placement
  Retention Cohort (`A + B + C + D = N`), server-paginated constituent drilldown (`COUNT(*)` + `LIMIT/OFFSET`),
  and batched streaming `.xlsx` Excel exports (`EXPORT_DB_BATCH_SIZE = 500`).
- Strict rate & Cohort semantics (`NT16`, `NT17`):
  * Denominator == 0 -> `value = None, pct = None, status = "insufficient_data", display_vi = "Chưa xác định"`.
  * Cycle conversion (`Plan §9.4A`): `cycles_reached_gt7d / total_cycles_opened`, always accompanied by
    `still_in_progress_cycles`.
  * Placement retention cohort (`Plan §9.4B`): `N = A + B + C + D` grouped by `Placement.actual_start_date`
    and attributed **uniformly to `owner_at_placement`** even after CareCycle transfer (`NT17`);
    `concluded_coverage_rate = (A + B) / N`;
    `pass_rate_among_concluded = A / (A + B)`;
    `full_cohort_retention_rate = A / N` finalized only when `N > 0 and C == 0 and D == 0`.
- Live PII redaction (`NT18`, `F-MKT-02`):
  * `CSKH BOD Viewer` receives `0 PII` (`allow_pii = False`) across all endpoints and exports.
  * Post-transfer former owners (`Staff A` / `Team 1` after `A -> B` transfer) retain historical `owner_at_placement`
    attribution while SQL `search` and row serialization redact live PII (`[Đã ẩn PII sau bàn giao]`).
- Batched Excel `.xlsx` export (`NT19`, `F-MKT-05`):
  * Streams rows from SQL in chunks of `EXPORT_DB_BATCH_SIZE` directly into `openpyxl.Workbook(write_only=True)`
    with formula-injection neutralization (`data_type='s'`), logs `CSKH Export Job`, and enforces 3-stage RBAC on download.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
from collections import defaultdict
from collections.abc import Iterable, Iterator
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
from crm_cskh.services import bod_anonymizer, lead_sources
from crm_cskh.services.errors import Conflict, Forbidden, InvalidRequest, NotFound
from crm_cskh.services.marketing_import import (
	VALID_SOURCE_GROUPS,
	_get_authorized_team_users,
	neutralize_spreadsheet_text,
	normalize_source_group,
)
from crm_cskh.services.phone_identity import to_national_vn_phone

REDACTED_NAME_AFTER_TRANSFER = "[Đã ẩn PII sau bàn giao]"
REDACTED_PHONE_AFTER_TRANSFER = "[Đã ẩn PII]"
EXPORT_DB_BATCH_SIZE = 500

SOURCE_GROUP_LABELS_VI: dict[str, str] = {
	"facebook_ads": "Facebook Ads",
	"tiktok_ads": "TikTok Ads",
	"ctv_referral": "CTV giới thiệu",
	"resigned_recare": "NLĐ cũ chăm lại",
	"self_sourced": "CSKH tự khai thác",
	"other": "Nguồn khác",
}

DRILLDOWN_METRIC_ALIASES: dict[str, str] = {
	"on_time_task_completion_rate": "tasks_completed_on_time_in_period",
	"conversion_rate": "cycle_conversion:gt7d",
	"active_cycles": "active_cycles_now",
	"uncontacted_cycles": "uncontacted_active_cycles_now",
	"distinct_workers_contacted": "distinct_workers_contacted_in_period",
	"recorded_attempts": "contact_logs_in_period",
	"connected_attempts": "connected_logs_in_period",
	"due_overdue_tasks": "tasks_overdue_now",
	"interviews_scheduled": "interviews_scheduled_in_period",
	"interviews_actual": "interviews_attended_actual_in_period",
	"joining_scheduled": "joining_appointments_in_period",
	"placements_actual": "new_placements_in_period",
	"tracking_active": "monitoring_milestone_now",
	"due_unverified": "verification_due_now",
	"achieved_over_7_days": "milestones_confirmed_in_period",
	"cohort_n": "cohort:N",
	"cohort_a": "cohort:A",
	"cohort_b": "cohort:B",
	"cohort_c": "cohort:C",
	"cohort_d": "cohort:D",
}

CANONICAL_METRIC_KEYS = frozenset(
	(
		"new_workers_in_period",
		"cycles_opened_in_period",
		"active_cycles_now",
		"uncontacted_active_cycles_now",
		"distinct_workers_contacted_in_period",
		"contact_logs_in_period",
		"connected_logs_in_period",
		"distinct_connected_workers_in_period",
		"tasks_due_in_period",
		"tasks_overdue_now",
		"tasks_completed_on_time_in_period",
		"interviews_created_in_period",
		"interviews_scheduled_in_period",
		"interviews_attended_passed_in_period",
		"interviews_attended_failed_in_period",
		"interviews_attended_actual_in_period",
		"joining_appointments_in_period",
		"new_placements_in_period",
		"monitoring_milestone_now",
		"verification_due_now",
		"milestones_confirmed_in_period",
		"resigned_before_milestone_in_period",
		"active_working_gt7d_now",
		"ever_gt7d_historical",
		"cycle_conversion:total",
		"cycle_conversion:placed",
		"cycle_conversion:gt7d",
		"cycle_conversion:in_progress",
		"cycle_conversion:closed_without_gt7d",
		"cohort:N",
		"cohort:A",
		"cohort:B",
		"cohort:C",
		"cohort:D",
		"cohort:concluded",
	)
)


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
	cycle_source_detail: str | None
	initial_source_group: str | None
	initial_source_detail: str | None
	campaign: str | None
	referrer: str | None
	receiving_unit: str | None
	receiving_company: str | None
	industrial_zone: str | None
	actor: str
	role_profile: str  # system | team | self | bod
	allow_pii: bool
	allowed_users: set[str] | None  # None means company-wide (`system` or `bod`)
	staff_display: str | None = None  # Anonymized code (`CSKH-XXXXXXXX`) for BOD, real user for PII roles
	team_display: str | None = None  # Safe team code (`TEAM-XXXXXXXX` or opaque node ID) for BOD


def _resolve_reporting_actor(actor: str | None = None) -> tuple[str, str, bool, set[str] | None]:
	user = actor or frappe.session.user
	if not user or user == "Guest":
		raise Forbidden("Bạn cần đăng nhập để xem báo cáo CRM Marketing.")
	roles = _roles(user)
	if _is_system(user) or ROLE_ADMIN in roles:
		return user, "system", True, None
	if _is_leader(user):
		if _team_bounds(user) is not None:
			team_users = set(_get_authorized_team_users(user, "team")) | {user}
			return user, "team", True, team_users
		return user, "self", True, {user}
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
	cycle_source_detail: str | None = None,
	source_group: str | None = None,
	source_detail: str | None = None,
	initial_source_group: str | None = None,
	initial_source_detail: str | None = None,
	source: str | None = None,
	source_mode: str | None = None,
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
	src_unified = parse_optional_str(source, "Tham số source không hợp lệ.")
	src_mode_val = (
		(parse_optional_str(source_mode, "Tham số source_mode không hợp lệ.") or "cycle").strip().lower()
	)
	cyc_src_grp_raw = parse_optional_str(
		cycle_source_group or source_group, "Tham số nguồn đợt không hợp lệ."
	)
	init_src_grp_raw = parse_optional_str(initial_source_group, "Tham số nguồn gốc ban đầu không hợp lệ.")
	cyc_src_det_raw = parse_optional_str(cycle_source_detail, "Tham số nguồn đợt chi tiết không hợp lệ.")
	init_src_det_raw = parse_optional_str(initial_source_detail, "Tham số nguồn gốc chi tiết không hợp lệ.")
	unified_det_raw = parse_optional_str(source_detail, "Tham số nguồn chi tiết không hợp lệ.")
	if unified_det_raw:
		if src_mode_val == "original" and not init_src_det_raw:
			init_src_det_raw = unified_det_raw
		elif src_mode_val != "original" and not cyc_src_det_raw:
			cyc_src_det_raw = unified_det_raw

	eff_cyc_grp, eff_cyc_det = lead_sources.parse_unified_source_filter(
		source=src_unified if src_mode_val != "original" else None,
		source_group=cyc_src_grp_raw,
		source_detail=cyc_src_det_raw,
		strict_group=False,
	)
	eff_init_grp, eff_init_det = lead_sources.parse_unified_source_filter(
		source=src_unified if src_mode_val == "original" else None,
		source_group=init_src_grp_raw,
		source_detail=init_src_det_raw,
		strict_group=False,
	)

	camp_val = parse_optional_str(campaign, "Tham số chiến dịch không hợp lệ.")
	ref_val = parse_optional_str(referrer, "Tham số CTV không hợp lệ.")
	unit_val = parse_optional_str(receiving_unit, "Tham số đơn vị tiếp nhận không hợp lệ.")
	comp_val = parse_optional_str(receiving_company, "Tham số công ty tiếp nhận không hợp lệ.")
	iz_val = parse_optional_str(industrial_zone, "Tham số khu công nghiệp không hợp lệ.")

	bod_anon = bool(not allow_pii or role_profile == "bod")
	team_display_val: str | None = team_val
	eff_allowed = set(allowed_users) if allowed_users is not None else None
	if team_val:
		lookup_team_val: str | None = team_val
		if bod_anon:
			lookup_team_val, team_display_val = bod_anonymizer.resolve_bod_team_filter(team_val)
		if (
			lookup_team_val
			and frappe.db.table_exists("CRM Sales Hierarchy")
			and frappe.db.exists("CRM Sales Hierarchy", lookup_team_val)
		):
			bounds = frappe.db.get_value("CRM Sales Hierarchy", lookup_team_val, ["lft", "rgt"], as_dict=True)
			if bounds:
				h_rows = frappe.db.sql(
					"""
					select distinct `user`
					from `tabCRM Sales Hierarchy`
					where `lft` >= %s and `rgt` <= %s and coalesce(`user`, '') != ''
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
		team_val = lookup_team_val

	staff_display_val: str | None = staff_val
	if role_profile == "self":
		if staff_val and staff_val != user:
			raise Forbidden("Nhân viên CSKH chỉ được xem số liệu của chính mình.")
		staff_val = user
		staff_display_val = user
		eff_allowed = {user}
	elif bod_anon:
		if staff_val:
			staff_display_val = bod_anonymizer.normalize_anonymous_staff_code(staff_val)
			matched_bod_users = bod_anonymizer.resolve_bod_staff_users(staff_display_val)
			eff_allowed = matched_bod_users if eff_allowed is None else (eff_allowed & matched_bod_users)
			staff_val = next(iter(sorted(eff_allowed))) if len(eff_allowed) == 1 else None
		else:
			staff_display_val = None
	elif staff_val:
		if eff_allowed is not None and staff_val not in eff_allowed:
			if role_profile == "team" and not team_val:
				raise Forbidden(
					"Quản lý nhóm chỉ được truy vấn hoặc xuất dữ liệu của nhân viên thuộc nhóm mình."
				)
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
		cycle_source_group=eff_cyc_grp,
		cycle_source_detail=eff_cyc_det,
		initial_source_group=eff_init_grp,
		initial_source_detail=eff_init_det,
		campaign=camp_val,
		referrer=ref_val,
		receiving_unit=unit_val,
		receiving_company=comp_val,
		industrial_zone=iz_val,
		actor=user,
		role_profile=role_profile,
		allow_pii=allow_pii,
		allowed_users=eff_allowed,
		staff_display=staff_display_val,
		team_display=team_display_val,
	)


def _resolve_staff_row_filter(
	spec: MarketingFilterSpec, staff_row_val: str | None
) -> tuple[set[str] | None, str | None]:
	"""Resolve `staff_row` into `(internal_user_set, public_echo_value)` with BOD anonymization."""
	if not staff_row_val:
		return None, None
	if not spec.allow_pii or spec.role_profile == "bod":
		norm_code = bod_anonymizer.normalize_anonymous_staff_code(staff_row_val)
		return bod_anonymizer.resolve_bod_staff_users(norm_code), norm_code
	return {staff_row_val}, staff_row_val


def _with_staff_override(
	spec: MarketingFilterSpec, staff_override: str | set[str] | None
) -> MarketingFilterSpec:
	if staff_override is None:
		return spec
	if isinstance(staff_override, str):
		if not staff_override:
			return spec
		req_users = {staff_override}
	else:
		req_users = set(staff_override)
	if spec.allowed_users is not None:
		next_allowed = spec.allowed_users & req_users
	else:
		next_allowed = req_users
	single_u = next(iter(sorted(next_allowed))) if len(next_allowed) == 1 else None
	return MarketingFilterSpec(**{**spec.__dict__, "staff": single_u, "allowed_users": next_allowed})


def _filter_echo(spec: MarketingFilterSpec) -> dict[str, object]:
	bod_anon = bool(not spec.allow_pii or spec.role_profile == "bod")
	return {
		"date_from": spec.date_from.isoformat(),
		"date_to": spec.date_to.isoformat(),
		"as_of": spec.as_of_dt.isoformat(sep=" "),
		"team": spec.team_display if bod_anon else spec.team,
		"staff": spec.staff_display if bod_anon else spec.staff,
		"cycle_source_group": spec.cycle_source_group,
		"cycle_source_detail": spec.cycle_source_detail,
		"initial_source_group": spec.initial_source_group,
		"initial_source_detail": spec.initial_source_detail,
		"campaign": spec.campaign,
		"referrer": spec.referrer if spec.allow_pii else None,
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


# ---------------------------------------------------------------------------
# Portable SQL Expressions & Predicates (MariaDB 11.8 + SQLite Test Harness)
# ---------------------------------------------------------------------------


def _is_mariadb() -> bool:
	return str(getattr(frappe.db, "db_type", "") or "").lower() == "mariadb"


def _sql_is_empty_dt(col_sql: str) -> str:
	if _is_mariadb():
		return f"{col_sql} is null"
	return f"({col_sql} is null or {col_sql} = '')"


def _sql_non_empty_dt(col_sql: str) -> str:
	if _is_mariadb():
		return f"{col_sql} is not null"
	return f"({col_sql} is not null and {col_sql} != '')"


def _sql_dt_coalesce(primary_sql: str, fallback_sql: str) -> str:
	if _is_mariadb():
		return f"coalesce({primary_sql}, {fallback_sql})"
	return f"coalesce(nullif({primary_sql}, ''), {fallback_sql})"


def _sql_opened_dt_expr(alias: str = "wi") -> str:
	return _sql_dt_coalesce(f"`{alias}`.`assigned_at`", f"`{alias}`.`creation`")


def _sql_opened_dt_range_pred(alias: str, p_start_str: str, p_end_str: str) -> tuple[str, list[object]]:
	"""SARGable `[p_start, p_end)` filter for `coalesce(assigned_at, creation)` unlocking index range scans."""
	a_col = f"`{alias}`.`assigned_at`"
	c_col = f"`{alias}`.`creation`"
	non_empty_a = _sql_non_empty_dt(a_col)
	empty_a = _sql_is_empty_dt(a_col)
	pred = (
		f"(({non_empty_a} and {a_col} >= %s and {a_col} < %s) "
		f"or ({empty_a} and {c_col} >= %s and {c_col} < %s))"
	)
	return pred, [p_start_str, p_end_str, p_start_str, p_end_str]


def _spec_needs_lead_join(spec: MarketingFilterSpec) -> bool:
	return bool(spec.initial_source_group or spec.initial_source_detail)


def _spec_needs_plc_join(spec: MarketingFilterSpec) -> bool:
	return bool(spec.referrer or spec.receiving_unit or spec.receiving_company or spec.industrial_zone)


def _ever_gt7d_keys_join_sql(has_plc: bool, has_ms: bool, has_wi_ms_col: bool) -> str | None:
	"""Derived UNION of `CSKH Work Item` keys that have reached `>7d` via flag or effective milestone."""
	branches: list[str] = []
	if has_wi_ms_col:
		branches.append(
			"select `wi_g`.`name` as `wi_name` from `tabCSKH Work Item` `wi_g` where `wi_g`.`has_gt7d_milestone` = 1"
		)
	if has_plc and has_ms:
		branches.append(
			"select `p_g`.`work_item` as `wi_name` from `tabCSKH Milestone Event` `ms_g` "
			"inner join `tabCSKH Placement` `p_g` on `p_g`.`name` = `ms_g`.`placement` "
			"where `ms_g`.`status` = 'effective'"
		)
	if not branches:
		return None
	union_sql = "\nunion\n".join(branches)
	return f"inner join (\n{union_sql}\n) `gt7d_keys` on `gt7d_keys`.`wi_name` = `wi`.`name`"


def _col(doctype: str, alias: str, field: str, default_sql: str = "null") -> str:
	if frappe.db.table_exists(doctype) and frappe.db.has_column(doctype, field):
		return f"`{alias}`.`{field}`"
	return default_sql


def _sql_source_group_expr(primary_expr: str, fallback_expr: str = "''") -> str:
	"""SQL equivalent of `normalize_source_group(primary, fallback)` for DB-side filter & GROUP BY pushdown."""
	probe = f"lower(coalesce(nullif({fallback_expr}, ''), {primary_expr}, ''))"
	return f"""(case
		when coalesce({primary_expr}, '') in ('facebook_ads', 'tiktok_ads', 'ctv_referral', 'resigned_recare', 'self_sourced', 'other')
			then {primary_expr}
		when {probe} like '%%facebook%%' or {probe} in ('fb', 'fb ads') then 'facebook_ads'
		when {probe} like '%%tiktok%%' or {probe} like '%%tik tok%%' then 'tiktok_ads'
		when {probe} like '%%ctv%%' or {probe} like '%%cong tac vien%%' or {probe} like '%%cộng tác viên%%'
			or {probe} like '%%gioi thieu%%' or {probe} like '%%giới thiệu%%' then 'ctv_referral'
		when {probe} like '%%cham soc lai%%' or {probe} like '%%chăm sóc lại%%'
			or {probe} like '%%cham lai%%' or {probe} like '%%chăm lại%%'
			or {probe} like '%%nld cu%%' or {probe} like '%%nlđ cũ%%' or {probe} like '%%nlĐ cũ%%'
			or {probe} like '%%tuyen lai%%' or {probe} like '%%tuyển lại%%'
			or {probe} like '%%recare%%' or {probe} like '%%re-care%%' or {probe} like '%%re care%%'
			or {probe} like '%%da nghi%%' or {probe} like '%%đã nghỉ%%' then 'resigned_recare'
		when coalesce({primary_expr}, '') = 'self_sourced' or {probe} like '%%tu khai thac%%'
			or {probe} like '%%tự khai thác%%' or {probe} like '%%self%%' then 'self_sourced'
		else 'other'
	end)"""


def _sql_cycle_source_expr(wi_alias: str = "wi") -> str:
	c_sg = _col("CSKH Work Item", wi_alias, "cycle_source_group", "''")
	c_st = _col("CSKH Work Item", wi_alias, "source_type", "''")
	c_ac = _col("CSKH Work Item", wi_alias, "acquisition_channel", "''")
	return _sql_source_group_expr(f"coalesce(nullif({c_sg}, ''), {c_st})", c_ac)


def _sql_initial_source_expr(lead_alias: str = "l") -> str:
	l_isg = _col("CRM Lead", lead_alias, "cskh_initial_source_group", "''")
	l_src = _col("CRM Lead", lead_alias, "source", "''")
	return _sql_source_group_expr(l_isg, l_src)


def _sql_cohort_bucket_expr(
	plc_alias: str = "p", ms_alias: str = "ms", *, as_of_iso: str
) -> tuple[str, list[object]]:
	"""Canonical SQL `CASE` classifying `CSKH Placement` into mutually exclusive `A | B | C | D` (`NT16`, `NT17`)."""
	non_empty_chk = _sql_non_empty_dt(f"`{plc_alias}`.`expected_milestone_check_date`")
	expr = f"""(case
		when `{ms_alias}`.`name` is not null or coalesce(`{plc_alias}`.`has_effective_milestone`, 0) = 1 then 'A'
		when coalesce(`{plc_alias}`.`employment_status`, 'working') = 'resigned'
			and coalesce(`{plc_alias}`.`closure_type`, '') in ('resigned_before_milestone', 'transferred_factory') then 'B'
		when coalesce(`{plc_alias}`.`closure_type`, '') = 'resigned_unverified' then 'D'
		when {non_empty_chk}
			and `{plc_alias}`.`expected_milestone_check_date` <= %s then 'D'
		else 'C'
	end)"""
	return expr, [as_of_iso]


def _append_owner_scope_sql(
	clauses: list[str],
	params: list[object],
	owner_expr: str,
	spec: MarketingFilterSpec,
) -> None:
	if spec.allowed_users is None:
		return
	if not spec.allowed_users:
		clauses.append("1=0")
		return
	ordered = sorted(spec.allowed_users)
	if len(ordered) == 1:
		clauses.append(f"{owner_expr} = %s")
		params.append(ordered[0])
	else:
		ph = ", ".join(["%s"] * len(ordered))
		clauses.append(f"{owner_expr} in ({ph})")
		params.extend(ordered)


def _append_dimension_filters_sql(
	clauses: list[str],
	params: list[object],
	spec: MarketingFilterSpec,
	*,
	wi_alias: str = "wi",
	lead_alias: str = "l",
	plc_alias: str = "p",
	has_plc_join: bool = True,
) -> None:
	if spec.campaign:
		clauses.append(f"coalesce(`{wi_alias}`.`campaign`, '') = %s")
		params.append(spec.campaign)
	if spec.cycle_source_group:
		clauses.append(f"{_sql_cycle_source_expr(wi_alias)} = %s")
		params.append(spec.cycle_source_group)
	if spec.cycle_source_detail:
		wi_acq = _col("CSKH Work Item", wi_alias, "acquisition_channel", "''")
		clauses.append(f"(trim(coalesce({wi_acq}, '')) = %s or lower(trim(coalesce({wi_acq}, ''))) = %s)")
		params.extend([spec.cycle_source_detail, spec.cycle_source_detail.lower()])
	if spec.initial_source_group:
		clauses.append(f"{_sql_initial_source_expr(lead_alias)} = %s")
		params.append(spec.initial_source_group)
	if spec.initial_source_detail:
		l_isd = _col("CRM Lead", lead_alias, "cskh_initial_source_detail", "''")
		l_src = _col("CRM Lead", lead_alias, "source", "''")
		orig_det_expr = f"coalesce(nullif({l_isd}, ''), {l_src}, '')"
		clauses.append(f"(trim({orig_det_expr}) = %s or lower(trim({orig_det_expr})) = %s)")
		params.extend([spec.initial_source_detail, spec.initial_source_detail.lower()])
	if spec.referrer:
		wi_ref = _col("CSKH Work Item", wi_alias, "referrer", "''")
		plc_ref = _col("CSKH Placement", plc_alias, "referrer", "''") if has_plc_join else "''"
		clauses.append(f"coalesce(nullif({wi_ref}, ''), nullif({plc_ref}, ''), '') = %s")
		params.append(spec.referrer)
	if spec.receiving_unit:
		wi_u = _col("CSKH Work Item", wi_alias, "receiving_unit", "''")
		plc_u = _col("CSKH Placement", plc_alias, "receiving_unit", "''") if has_plc_join else "''"
		clauses.append(f"coalesce(nullif({plc_u}, ''), nullif({wi_u}, ''), '') = %s")
		params.append(spec.receiving_unit)
	if spec.receiving_company:
		wi_fc = _col("CSKH Work Item", wi_alias, "target_factory", "''")
		plc_fc = _col("CSKH Placement", plc_alias, "receiving_company", "''") if has_plc_join else "''"
		clauses.append(f"lower(coalesce(nullif({plc_fc}, ''), nullif({wi_fc}, ''), '')) like %s")
		params.append(f"%{spec.receiving_company.strip().lower()}%")
	if spec.industrial_zone:
		wi_iz = _col("CSKH Work Item", wi_alias, "target_industrial_zone", "''")
		plc_iz = _col("CSKH Placement", plc_alias, "industrial_zone", "''") if has_plc_join else "''"
		clauses.append(f"lower(coalesce(nullif({plc_iz}, ''), nullif({wi_iz}, ''), '')) like %s")
		params.append(f"%{spec.industrial_zone.strip().lower()}%")


def _sql_live_pii_visible_pred(spec: MarketingFilterSpec, wi_alias: str = "wi") -> tuple[str, list[object]]:
	"""SQL predicate matching `_can_actor_see_live_pii` so DB-side `search` NEVER leaks post-transfer PII (`NT18`)."""
	if not spec.allow_pii or spec.role_profile == "bod":
		return "1=0", []
	if spec.role_profile == "system":
		return "1=1", []
	owner_close_col = _col("CSKH Work Item", wi_alias, "owner_at_close", "''")
	closed_by_col = _col("CSKH Work Item", wi_alias, "closed_by", "''")
	if spec.role_profile == "team":
		# Team scope comes from actor's own team hierarchy (NOT narrowed `spec.allowed_users` when filtering a staff row)
		actor_team_users = sorted(set(_get_authorized_team_users(spec.actor, "team")) | {spec.actor})
		ph = ", ".join(["%s"] * len(actor_team_users))
		sql_pred = (
			f"((`{wi_alias}`.`status` in ('queued', 'assigned', 'in_progress', 'on_hold') "
			f"and coalesce(`{wi_alias}`.`assigned_to`, '') in ({ph})) "
			f"or (`{wi_alias}`.`status` not in ('queued', 'assigned', 'in_progress', 'on_hold') "
			f"and coalesce(nullif(`{wi_alias}`.`assigned_to`, ''), nullif({owner_close_col}, ''), {closed_by_col}, '') in ({ph})))"
		)
		return sql_pred, [*actor_team_users, *actor_team_users]
	# `self` (Staff): ONLY sees PII if currently assigned (`assigned_to == actor`) or closed with `owner_at_close == actor`
	sql_pred = (
		f"((`{wi_alias}`.`status` in ('queued', 'assigned', 'in_progress', 'on_hold') "
		f"and coalesce(`{wi_alias}`.`assigned_to`, '') = %s) "
		f"or (`{wi_alias}`.`status` not in ('queued', 'assigned', 'in_progress', 'on_hold') "
		f"and coalesce(nullif({owner_close_col}, ''), {closed_by_col}, '') = %s))"
	)
	return sql_pred, [spec.actor, spec.actor]


def _append_redaction_safe_search_sql(
	clauses: list[str],
	params: list[object],
	search: str | None,
	spec: MarketingFilterSpec,
	*,
	wi_alias: str = "wi",
	lead_alias: str = "l",
	plc_alias: str = "p",
	has_plc_join: bool = True,
) -> None:
	if not search or not str(search).strip():
		return
	q = str(search).strip().lower()
	like_q = f"%{q}%"

	w_code_col = _col("CRM Lead", lead_alias, "cskh_worker_code", "''")
	wi_fc = _col("CSKH Work Item", wi_alias, "target_factory", "''")
	wi_iz = _col("CSKH Work Item", wi_alias, "target_industrial_zone", "''")
	plc_fc = _col("CSKH Placement", plc_alias, "receiving_company", "''") if has_plc_join else "''"
	plc_iz = _col("CSKH Placement", plc_alias, "industrial_zone", "''") if has_plc_join else "''"

	if not spec.allow_pii or spec.role_profile == "bod":
		or_parts = [
			f"lower(coalesce(nullif({plc_fc}, ''), {wi_fc}, '')) like %s",
			f"lower(coalesce(nullif({plc_iz}, ''), {wi_iz}, '')) like %s",
		]
		sub_params: list[object] = [like_q, like_q]
	else:
		or_parts = [
			f"lower(coalesce({w_code_col}, '')) like %s",
			f"lower(coalesce(`{lead_alias}`.`name`, '')) like %s",
			f"lower(coalesce(`{wi_alias}`.`name`, '')) like %s",
			f"lower(coalesce(nullif({plc_fc}, ''), {wi_fc}, '')) like %s",
			f"lower(coalesce(nullif({plc_iz}, ''), {wi_iz}, '')) like %s",
		]
		sub_params = [like_q, like_q.replace("wkr-", ""), like_q, like_q, like_q]
		pii_pred, pii_params = _sql_live_pii_visible_pred(spec, wi_alias=wi_alias)
		or_parts.append(
			f"({pii_pred} and ("
			f"lower(coalesce(nullif(`{lead_alias}`.`lead_name`, ''), `{lead_alias}`.`first_name`, '')) like %s "
			f"or lower(coalesce(`{lead_alias}`.`mobile_no`, '')) like %s "
			f"or replace(coalesce(`{lead_alias}`.`mobile_no`, ''), '+84', '0') like %s))"
		)
		sub_params.extend([*pii_params, like_q, like_q, like_q])
		if q in REDACTED_NAME_AFTER_TRANSFER.lower() or q in REDACTED_PHONE_AFTER_TRANSFER.lower():
			inv_pred, inv_params = _sql_live_pii_visible_pred(spec, wi_alias=wi_alias)
			or_parts.append(f"(not ({inv_pred}))")
			sub_params.extend(inv_params)

	clauses.append("(" + " or ".join(or_parts) + ")")
	params.extend(sub_params)


def _base_cycle_joins_sql(
	*,
	include_lead: bool = True,
	include_plc: bool = True,
	include_eff_ms: bool = True,
	plc_inner: bool = False,
	lead_inner: bool = False,
) -> str:
	has_lead = include_lead and frappe.db.table_exists("CRM Lead")
	has_plc = include_plc and frappe.db.table_exists("CSKH Placement")
	has_ms = has_plc and include_eff_ms and frappe.db.table_exists("CSKH Milestone Event")

	parts = []
	if has_lead:
		l_kw = "inner join" if lead_inner else "left join"
		parts.append(f"{l_kw} `tabCRM Lead` `l` on `l`.`name` = `wi`.`lead`")
	if has_plc:
		join_kw = "inner join" if plc_inner else "left join"
		parts.append(f"{join_kw} `tabCSKH Placement` `p` on `p`.`work_item` = `wi`.`name`")
	if has_ms:
		parts.append(
			"left join `tabCSKH Milestone Event` `ms` on `ms`.`placement` = `p`.`name` and `ms`.`status` = 'effective'"
		)
	return "\n".join(parts)


@dataclass
class _MetricSqlPlan:
	available: bool
	from_sql: str
	where_sql: str
	params: list[object]
	attributed_user_expr: str
	cohort_bucket_expr: str
	order_by_sql: str
	has_plc_join: bool
	has_ms_join: bool
	extra_select_sql: str = ""
	agg_from_sql: str = ""


def _resolve_metric_key(raw_key: str) -> str:
	resolved = DRILLDOWN_METRIC_ALIASES.get(raw_key, raw_key)
	if resolved not in CANONICAL_METRIC_KEYS:
		raise InvalidRequest(f"Mã chỉ số drilldown '{raw_key}' không hợp lệ.")
	return resolved


def _build_metric_sql_plan(
	resolved_key: str,
	spec: MarketingFilterSpec,
	*,
	staff_override: str | set[str] | None = None,
	search: str | None = None,
) -> _MetricSqlPlan:
	"""Construct the single authoritative parameterized SQL plan for `resolved_key` (`F-MKT-05`, `F-MKT-06`)."""
	eff_spec = _with_staff_override(spec, staff_override)
	if not frappe.db.table_exists("CSKH Work Item"):
		return _MetricSqlPlan(False, "", "1=0", [], "''", "null", "`wi`.`name` asc", False, False)
	if eff_spec.allowed_users is not None and len(eff_spec.allowed_users) == 0:
		return _MetricSqlPlan(False, "", "1=0", [], "''", "null", "`wi`.`name` asc", False, False)

	p_start_str = eff_spec.period_start_dt.strftime("%Y-%m-%d %H:%M:%S")
	p_end_str = eff_spec.period_end_dt_exclusive.strftime("%Y-%m-%d %H:%M:%S")
	d_from_str = eff_spec.date_from.isoformat()
	d_to_str = eff_spec.date_to.isoformat()
	as_of_dt_str = eff_spec.as_of_dt.strftime("%Y-%m-%d %H:%M:%S")
	as_of_d_str = eff_spec.as_of_date.isoformat()

	has_lead = frappe.db.table_exists("CRM Lead")
	has_plc = frappe.db.table_exists("CSKH Placement")
	has_ms = has_plc and frappe.db.table_exists("CSKH Milestone Event")
	has_search = bool(search and str(search).strip())
	need_lead_dim = has_search or _spec_needs_lead_join(eff_spec)
	need_plc_dim = has_search or _spec_needs_plc_join(eff_spec)
	has_dnc_col = has_lead and frappe.db.has_column("CRM Lead", "cskh_do_not_contact")
	dnc_col = _col("CRM Lead", "l", "cskh_do_not_contact", "0")
	owner_close_col = _col("CSKH Work Item", "wi", "owner_at_close", "''")
	closed_by_col = _col("CSKH Work Item", "wi", "closed_by", "''")
	hist_owner_expr = f"coalesce(nullif(`wi`.`assigned_to`, ''), nullif({owner_close_col}, ''), nullif({closed_by_col}, ''), '')"
	opened_dt_expr = _sql_opened_dt_expr("wi")

	clauses: list[str] = ["1=1"]
	params: list[object] = []

	# --- Family 1: CareCycle-anchored metrics ---
	if resolved_key in (
		"cycles_opened_in_period",
		"cycle_conversion:total",
		"cycle_conversion:placed",
		"cycle_conversion:gt7d",
		"cycle_conversion:in_progress",
		"cycle_conversion:closed_without_gt7d",
		"new_workers_in_period",
		"active_cycles_now",
		"uncontacted_active_cycles_now",
		"ever_gt7d_historical",
	):
		extra_from_parts: list[str] = []
		from_sql = f"`tabCSKH Work Item` `wi`\n{_base_cycle_joins_sql(include_plc=True, include_eff_ms=True)}"
		_append_dimension_filters_sql(clauses, params, eff_spec, has_plc_join=has_plc)

		need_lead_agg = need_lead_dim
		need_plc_agg = need_plc_dim
		need_ms_agg = False
		lead_inner_agg = False

		if resolved_key == "new_workers_in_period":
			if not has_lead:
				return _MetricSqlPlan(False, "", "1=0", [], "''", "null", "`wi`.`name` asc", False, False)
			from_sql = (
				"`tabCSKH Work Item` `wi`\n"
				f"{_base_cycle_joins_sql(include_plc=True, include_eff_ms=True, lead_inner=True)}"
			)
			need_lead_agg = True
			lead_inner_agg = True
			attr_expr = hist_owner_expr
			opened_pred, opened_params = _sql_opened_dt_range_pred("wi", p_start_str, p_end_str)
			clauses.append(opened_pred)
			params.extend(opened_params)
			clauses.append("`l`.`creation` >= %s and `l`.`creation` < %s")
			params.extend([p_start_str, p_end_str])
			_append_owner_scope_sql(clauses, params, attr_expr, eff_spec)
			# Deduplicate 1 row per `lead` in SQL (earliest opened qualifying cycle in period)
			sub_clauses: list[str] = ["`wi_d`.`lead` = `wi`.`lead`"]
			sub_params: list[object] = []
			sub_opened = _sql_opened_dt_expr("wi_d")
			sub_opened_pred, sub_opened_params = _sql_opened_dt_range_pred("wi_d", p_start_str, p_end_str)
			sub_clauses.append(sub_opened_pred)
			sub_params.extend(sub_opened_params)
			sub_owner_close = _col("CSKH Work Item", "wi_d", "owner_at_close", "''")
			sub_closed_by = _col("CSKH Work Item", "wi_d", "closed_by", "''")
			sub_hist_owner = f"coalesce(nullif(`wi_d`.`assigned_to`, ''), nullif({sub_owner_close}, ''), nullif({sub_closed_by}, ''), '')"
			_append_owner_scope_sql(sub_clauses, sub_params, sub_hist_owner, eff_spec)
			sub_has_plc = has_plc and _spec_needs_plc_join(eff_spec)
			_append_dimension_filters_sql(
				sub_clauses,
				sub_params,
				eff_spec,
				wi_alias="wi_d",
				lead_alias="l",
				plc_alias="p_d",
				has_plc_join=sub_has_plc,
			)
			plc_sub_join = (
				"left join `tabCSKH Placement` `p_d` on `p_d`.`work_item` = `wi_d`.`name`"
				if sub_has_plc
				else ""
			)
			clauses.append(
				f"`wi`.`name` = (select `wi_d`.`name` from `tabCSKH Work Item` `wi_d` {plc_sub_join} "
				f"where {' and '.join(sub_clauses)} order by {sub_opened} asc, `wi_d`.`name` asc limit 1)"
			)
			params.extend(sub_params)
			order_by = f"{opened_dt_expr} desc, `wi`.`name` desc"

		elif resolved_key in (
			"cycles_opened_in_period",
			"cycle_conversion:total",
			"cycle_conversion:placed",
			"cycle_conversion:gt7d",
			"cycle_conversion:in_progress",
			"cycle_conversion:closed_without_gt7d",
		):
			attr_expr = hist_owner_expr
			opened_pred, opened_params = _sql_opened_dt_range_pred("wi", p_start_str, p_end_str)
			clauses.append(opened_pred)
			params.extend(opened_params)
			_append_owner_scope_sql(clauses, params, attr_expr, eff_spec)
			has_gt7d_sql = (
				"(`ms`.`name` is not null or coalesce(`p`.`has_effective_milestone`, 0) = 1)"
				if has_ms
				else ("coalesce(`p`.`has_effective_milestone`, 0) = 1" if has_plc else "1=0")
			)
			in_prog_sql = "`wi`.`status` in ('queued', 'assigned', 'in_progress', 'on_hold') " + (
				"and (`p`.`name` is null or coalesce(`p`.`employment_status`, 'working') = 'working')"
				if has_plc
				else ""
			)
			if resolved_key == "cycle_conversion:placed":
				if not has_plc:
					return _MetricSqlPlan(False, "", "1=0", [], "''", "null", "`wi`.`name` asc", False, False)
				clauses.append("`p`.`name` is not null")
				need_plc_agg = True
			elif resolved_key == "cycle_conversion:gt7d":
				clauses.append(has_gt7d_sql)
				need_plc_agg = need_plc_agg or has_plc
				need_ms_agg = has_ms
			elif resolved_key == "cycle_conversion:in_progress":
				clauses.append(f"(not ({has_gt7d_sql}) and ({in_prog_sql}))")
				need_plc_agg = need_plc_agg or has_plc
				need_ms_agg = has_ms
			elif resolved_key == "cycle_conversion:closed_without_gt7d":
				clauses.append(f"(not ({has_gt7d_sql}) and not ({in_prog_sql}))")
				need_plc_agg = need_plc_agg or has_plc
				need_ms_agg = has_ms
			order_by = f"{opened_dt_expr} desc, `wi`.`name` desc"

		elif resolved_key in ("active_cycles_now", "uncontacted_active_cycles_now"):
			attr_expr = "coalesce(`wi`.`assigned_to`, '')"
			clauses.append("`wi`.`status` in ('queued', 'assigned', 'in_progress', 'on_hold')")
			clauses.append(f"coalesce({dnc_col}, 0) = 0")
			need_lead_agg = need_lead_agg or has_dnc_col
			if resolved_key == "uncontacted_active_cycles_now":
				clauses.append("coalesce(`wi`.`attempt_count`, 0) = 0")
			_append_owner_scope_sql(clauses, params, attr_expr, eff_spec)
			order_by = f"{opened_dt_expr} desc, `wi`.`name` desc"

		else:  # ever_gt7d_historical
			has_wi_ms_col = frappe.db.has_column("CSKH Work Item", "has_gt7d_milestone")
			gt7d_join = _ever_gt7d_keys_join_sql(has_plc, has_ms, has_wi_ms_col)
			if not gt7d_join:
				return _MetricSqlPlan(False, "", "1=0", [], "''", "null", "`wi`.`name` asc", False, False)
			extra_from_parts.append(gt7d_join)
			from_sql = f"`tabCSKH Work Item` `wi`\n{gt7d_join}\n{_base_cycle_joins_sql(include_plc=True, include_eff_ms=True)}"
			need_plc_agg = need_plc_agg or has_plc
			need_ms_agg = has_ms
			if has_ms:
				attr_expr = f"coalesce(nullif(`ms`.`credited_owner`, ''), nullif(`p`.`owner_at_placement`, ''), {hist_owner_expr})"
			elif has_plc:
				attr_expr = f"coalesce(nullif(`p`.`owner_at_placement`, ''), {hist_owner_expr})"
			else:
				attr_expr = hist_owner_expr
			_append_owner_scope_sql(clauses, params, attr_expr, eff_spec)
			order_by = "`wi`.`creation` desc, `wi`.`name` desc"

		_append_redaction_safe_search_sql(clauses, params, search, eff_spec, has_plc_join=has_plc)
		agg_joins = _base_cycle_joins_sql(
			include_lead=need_lead_agg,
			include_plc=need_plc_agg,
			include_eff_ms=need_ms_agg,
			lead_inner=lead_inner_agg,
		)
		agg_from_sql = "\n".join(
			p_sql for p_sql in ("`tabCSKH Work Item` `wi`", *extra_from_parts, agg_joins) if p_sql
		)
		return _MetricSqlPlan(
			True,
			from_sql,
			" and ".join(clauses),
			params,
			attr_expr,
			"null",
			order_by,
			has_plc,
			has_ms,
			agg_from_sql=agg_from_sql,
		)

	# --- Family 2: Contact Attempts in period (`performed_by`) ---
	if resolved_key in (
		"contact_logs_in_period",
		"connected_logs_in_period",
		"distinct_workers_contacted_in_period",
		"distinct_connected_workers_in_period",
	):
		if not frappe.db.table_exists("CSKH Contact Attempt"):
			return _MetricSqlPlan(False, "", "1=0", [], "''", "null", "`wi`.`name` asc", False, False)
		from_sql = (
			"`tabCSKH Contact Attempt` `att`\n"
			"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `att`.`work_item`\n"
			f"{_base_cycle_joins_sql(include_plc=True, include_eff_ms=True)}"
		)
		agg_joins = _base_cycle_joins_sql(
			include_lead=need_lead_dim, include_plc=need_plc_dim, include_eff_ms=False
		)
		agg_from_sql = "\n".join(
			p_sql
			for p_sql in (
				"`tabCSKH Contact Attempt` `att`",
				"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `att`.`work_item`",
				agg_joins,
			)
			if p_sql
		)
		att_snap_col = _col("CSKH Contact Attempt", "att", "contact_attempt_snapshot", "1")
		conn_snap_col = _col("CSKH Contact Attempt", "att", "connected_snapshot", "0")
		attr_expr = "coalesce(`att`.`performed_by`, '')"

		clauses.append(f"coalesce({att_snap_col}, 1) = 1")
		clauses.append("`att`.`occurred_at` >= %s and `att`.`occurred_at` < %s")
		params.extend([p_start_str, p_end_str])
		if frappe.db.table_exists("CSKH Attempt Correction"):
			clauses.append(
				"not exists (select 1 from `tabCSKH Attempt Correction` `ac_v` "
				"where `ac_v`.`attempt` = `att`.`name` and `ac_v`.`action` = 'void' and `ac_v`.`status` = 'approved')"
			)
		if resolved_key in ("connected_logs_in_period", "distinct_connected_workers_in_period"):
			clauses.append(f"coalesce({conn_snap_col}, 0) = 1")
		_append_owner_scope_sql(clauses, params, attr_expr, eff_spec)
		_append_dimension_filters_sql(clauses, params, eff_spec, has_plc_join=has_plc)

		if resolved_key in ("distinct_workers_contacted_in_period", "distinct_connected_workers_in_period"):
			sub_c: list[str] = [
				"`wi2`.`lead` = `wi`.`lead`",
				f"coalesce({_col('CSKH Contact Attempt', 'att2', 'contact_attempt_snapshot', '1')}, 1) = 1",
				"`att2`.`occurred_at` >= %s and `att2`.`occurred_at` < %s",
			]
			sub_p: list[object] = [p_start_str, p_end_str]
			if frappe.db.table_exists("CSKH Attempt Correction"):
				sub_c.append(
					"not exists (select 1 from `tabCSKH Attempt Correction` `ac_v2` "
					"where `ac_v2`.`attempt` = `att2`.`name` and `ac_v2`.`action` = 'void' and `ac_v2`.`status` = 'approved')"
				)
			if resolved_key == "distinct_connected_workers_in_period":
				sub_c.append(
					f"coalesce({_col('CSKH Contact Attempt', 'att2', 'connected_snapshot', '0')}, 0) = 1"
				)
			_append_owner_scope_sql(sub_c, sub_p, "coalesce(`att2`.`performed_by`, '')", eff_spec)
			sub_has_plc = has_plc and _spec_needs_plc_join(eff_spec)
			_append_dimension_filters_sql(
				sub_c,
				sub_p,
				eff_spec,
				wi_alias="wi2",
				lead_alias="l",
				plc_alias="p2",
				has_plc_join=sub_has_plc,
			)
			plc2_join = (
				"left join `tabCSKH Placement` `p2` on `p2`.`work_item` = `wi2`.`name`" if sub_has_plc else ""
			)
			clauses.append(
				f"`att`.`name` = (select `att2`.`name` from `tabCSKH Contact Attempt` `att2` "
				f"inner join `tabCSKH Work Item` `wi2` on `wi2`.`name` = `att2`.`work_item` {plc2_join} "
				f"where {' and '.join(sub_c)} order by `att2`.`occurred_at` desc, `att2`.`name` desc limit 1)"
			)
			params.extend(sub_p)

		_append_redaction_safe_search_sql(clauses, params, search, eff_spec, has_plc_join=has_plc)
		att_note_col = _col("CSKH Contact Attempt", "att", "note", "''")
		att_oc_col = _col("CSKH Contact Attempt", "att", "outcome_code", "''")
		att_ch_col = _col("CSKH Contact Attempt", "att", "channel", "''")
		extra_sel = (
			f", `att`.`name` as `extra_attempt_id`, `att`.`occurred_at` as `extra_occurred_at`, "
			f"{att_note_col} as `extra_attempt_note`, {att_oc_col} as `extra_outcome_code`, "
			f"{att_ch_col} as `extra_channel`"
		)
		return _MetricSqlPlan(
			True,
			from_sql,
			" and ".join(clauses),
			params,
			attr_expr,
			"null",
			"`att`.`occurred_at` desc, `att`.`name` desc",
			has_plc,
			has_ms,
			extra_select_sql=extra_sel,
			agg_from_sql=agg_from_sql,
		)

	# --- Family 3: Follow-up & Care Tasks (`CRM Task`) ---
	if resolved_key in ("tasks_overdue_now", "tasks_due_in_period", "tasks_completed_on_time_in_period"):
		if not (
			frappe.db.table_exists("CRM Task")
			and frappe.db.has_column("CRM Task", "cskh_is_followup")
			and frappe.db.has_column("CRM Task", "cskh_work_item")
		):
			return _MetricSqlPlan(False, "", "1=0", [], "''", "null", "`wi`.`name` asc", False, False)
		from_sql = (
			"`tabCRM Task` `t`\n"
			"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `t`.`cskh_work_item`\n"
			f"{_base_cycle_joins_sql(include_plc=True, include_eff_ms=True)}"
		)
		need_lead_task = need_lead_dim or (resolved_key == "tasks_overdue_now" and has_dnc_col)
		agg_joins = _base_cycle_joins_sql(
			include_lead=need_lead_task, include_plc=need_plc_dim, include_eff_ms=False
		)
		agg_from_sql = "\n".join(
			p_sql
			for p_sql in (
				"`tabCRM Task` `t`",
				"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `t`.`cskh_work_item`",
				agg_joins,
			)
			if p_sql
		)
		attr_expr = "coalesce(nullif(`t`.`assigned_to`, ''), nullif(`wi`.`assigned_to`, ''), '')"
		clauses.append("`t`.`cskh_is_followup` = 1")
		clauses.append(_sql_non_empty_dt("`t`.`due_date`"))
		_append_owner_scope_sql(clauses, params, attr_expr, eff_spec)
		_append_dimension_filters_sql(clauses, params, eff_spec, has_plc_join=has_plc)

		if resolved_key == "tasks_overdue_now":
			clauses.append("`t`.`status` in ('Backlog', 'Todo', 'In Progress')")
			clauses.append(f"coalesce({dnc_col}, 0) = 0")
			clauses.append("`t`.`due_date` < %s")
			params.append(as_of_dt_str)
		elif resolved_key == "tasks_due_in_period":
			clauses.append("`t`.`due_date` >= %s and `t`.`due_date` < %s")
			params.extend([p_start_str, p_end_str])
		else:  # tasks_completed_on_time_in_period
			clauses.append("`t`.`due_date` >= %s and `t`.`due_date` < %s")
			params.extend([p_start_str, p_end_str])
			clauses.append("`t`.`status` = 'Done'")
			clauses.append(f"{_sql_dt_coalesce('`t`.`modified`', '`t`.`due_date`')} <= `t`.`due_date`")

		_append_redaction_safe_search_sql(clauses, params, search, eff_spec, has_plc_join=has_plc)
		extra_sel = ", `t`.`name` as `extra_task_id`, `t`.`due_date` as `extra_due_date`, `t`.`status` as `extra_task_status`"
		return _MetricSqlPlan(
			True,
			from_sql,
			" and ".join(clauses),
			params,
			attr_expr,
			"null",
			"`t`.`due_date` asc, `t`.`name` asc",
			has_plc,
			has_ms,
			extra_select_sql=extra_sel,
			agg_from_sql=agg_from_sql,
		)

	# --- Family 4: Interview Appointments (`NT11`) ---
	if resolved_key in (
		"interviews_created_in_period",
		"interviews_scheduled_in_period",
		"interviews_attended_passed_in_period",
		"interviews_attended_failed_in_period",
		"interviews_attended_actual_in_period",
	):
		if not frappe.db.table_exists("CSKH Interview Appointment"):
			return _MetricSqlPlan(False, "", "1=0", [], "''", "null", "`wi`.`name` asc", False, False)
		from_sql = (
			"`tabCSKH Interview Appointment` `iv`\n"
			"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `iv`.`work_item`\n"
			f"{_base_cycle_joins_sql(include_plc=True, include_eff_ms=True)}"
		)
		agg_joins = _base_cycle_joins_sql(
			include_lead=need_lead_dim, include_plc=need_plc_dim, include_eff_ms=False
		)
		agg_from_sql = "\n".join(
			p_sql
			for p_sql in (
				"`tabCSKH Interview Appointment` `iv`",
				"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `iv`.`work_item`",
				agg_joins,
			)
			if p_sql
		)
		iv_owner_expr = "coalesce(nullif(`iv`.`owner_user`, ''), nullif(`wi`.`assigned_to`, ''), '')"
		res_owner_expr = "coalesce(nullif(`iv`.`result_owner`, ''), nullif(`iv`.`owner_user`, ''), nullif(`wi`.`assigned_to`, ''), '')"
		non_empty_att = _sql_non_empty_dt("`iv`.`attended_at`")
		if resolved_key == "interviews_created_in_period":
			attr_expr = iv_owner_expr
			clauses.append("`iv`.`creation` >= %s and `iv`.`creation` < %s")
			params.extend([p_start_str, p_end_str])
		elif resolved_key == "interviews_scheduled_in_period":
			attr_expr = iv_owner_expr
			clauses.append("coalesce(`iv`.`status`, '') != 'canceled'")
			clauses.append("`iv`.`scheduled_at` >= %s and `iv`.`scheduled_at` < %s")
			params.extend([p_start_str, p_end_str])
		elif resolved_key == "interviews_attended_passed_in_period":
			attr_expr = res_owner_expr
			clauses.append(f"`iv`.`status` = 'passed' and {non_empty_att}")
			clauses.append("`iv`.`attended_at` >= %s and `iv`.`attended_at` < %s")
			params.extend([p_start_str, p_end_str])
		elif resolved_key == "interviews_attended_failed_in_period":
			attr_expr = res_owner_expr
			clauses.append(f"`iv`.`status` = 'failed' and {non_empty_att}")
			clauses.append("`iv`.`attended_at` >= %s and `iv`.`attended_at` < %s")
			params.extend([p_start_str, p_end_str])
		else:  # interviews_attended_actual_in_period (passed + failed)
			attr_expr = res_owner_expr
			clauses.append(f"`iv`.`status` in ('passed', 'failed') and {non_empty_att}")
			clauses.append("`iv`.`attended_at` >= %s and `iv`.`attended_at` < %s")
			params.extend([p_start_str, p_end_str])

		_append_owner_scope_sql(clauses, params, attr_expr, eff_spec)
		_append_dimension_filters_sql(clauses, params, eff_spec, has_plc_join=has_plc)
		_append_redaction_safe_search_sql(clauses, params, search, eff_spec, has_plc_join=has_plc)
		extra_sel = (
			", `iv`.`scheduled_at` as `extra_interview_date`, `iv`.`status` as `extra_interview_status`"
		)
		return _MetricSqlPlan(
			True,
			from_sql,
			" and ".join(clauses),
			params,
			attr_expr,
			"null",
			"`iv`.`scheduled_at` desc, `iv`.`name` desc",
			has_plc,
			has_ms,
			extra_select_sql=extra_sel,
			agg_from_sql=agg_from_sql,
		)

	# --- Family 5: Joining Appointments (`NT11`) ---
	if resolved_key == "joining_appointments_in_period":
		if not frappe.db.table_exists("CSKH Joining Appointment"):
			return _MetricSqlPlan(False, "", "1=0", [], "''", "null", "`wi`.`name` asc", False, False)
		from_sql = (
			"`tabCSKH Joining Appointment` `ja`\n"
			"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `ja`.`work_item`\n"
			f"{_base_cycle_joins_sql(include_plc=True, include_eff_ms=True)}"
		)
		agg_joins = _base_cycle_joins_sql(
			include_lead=need_lead_dim, include_plc=need_plc_dim, include_eff_ms=False
		)
		agg_from_sql = "\n".join(
			p_sql
			for p_sql in (
				"`tabCSKH Joining Appointment` `ja`",
				"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `ja`.`work_item`",
				agg_joins,
			)
			if p_sql
		)
		attr_expr = "coalesce(nullif(`ja`.`owner_user`, ''), nullif(`wi`.`assigned_to`, ''), '')"
		clauses.append("coalesce(`ja`.`status`, '') != 'canceled'")
		clauses.append("`ja`.`expected_start_date` >= %s and `ja`.`expected_start_date` <= %s")
		params.extend([d_from_str, d_to_str])
		_append_owner_scope_sql(clauses, params, attr_expr, eff_spec)
		_append_dimension_filters_sql(clauses, params, eff_spec, has_plc_join=has_plc)
		_append_redaction_safe_search_sql(clauses, params, search, eff_spec, has_plc_join=has_plc)
		return _MetricSqlPlan(
			True,
			from_sql,
			" and ".join(clauses),
			params,
			attr_expr,
			"null",
			"`ja`.`expected_start_date` desc, `ja`.`name` desc",
			has_plc,
			has_ms,
			agg_from_sql=agg_from_sql,
		)

	# --- Family 6: Actual Placements & Cohort A / B / C / D (`NT16`, `NT17`, `F-MKT-06`) ---
	if resolved_key in (
		"new_placements_in_period",
		"cohort:N",
		"cohort:A",
		"cohort:B",
		"cohort:C",
		"cohort:D",
		"cohort:concluded",
		"monitoring_milestone_now",
		"verification_due_now",
		"active_working_gt7d_now",
		"resigned_before_milestone_in_period",
	):
		if not has_plc:
			return _MetricSqlPlan(False, "", "1=0", [], "''", "null", "`wi`.`name` asc", False, False)
		lead_join = (
			"left join `tabCRM Lead` `l` on `l`.`name` = coalesce(`p`.`lead`, `wi`.`lead`)"
			if has_lead
			else ""
		)
		ms_join = (
			"left join `tabCSKH Milestone Event` `ms` on `ms`.`placement` = `p`.`name` and `ms`.`status` = 'effective'"
			if has_ms
			else ""
		)
		from_sql = "\n".join(
			part
			for part in (
				"`tabCSKH Placement` `p`",
				"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `p`.`work_item`",
				lead_join,
				ms_join,
			)
			if part
		)
		needs_ms_bucket = resolved_key not in (
			"new_placements_in_period",
			"resigned_before_milestone_in_period",
		)
		agg_from_sql = "\n".join(
			part
			for part in (
				"`tabCSKH Placement` `p`",
				"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `p`.`work_item`",
				lead_join if need_lead_dim else "",
				ms_join if needs_ms_bucket else "",
			)
			if part
		)
		non_empty_chk = _sql_non_empty_dt("`p`.`expected_milestone_check_date`")
		bucket_expr, bucket_params = (
			_sql_cohort_bucket_expr("p", "ms", as_of_iso=as_of_d_str)
			if has_ms
			else (
				f"""(case
					when coalesce(`p`.`has_effective_milestone`, 0) = 1 then 'A'
					when coalesce(`p`.`employment_status`, 'working') = 'resigned'
						and coalesce(`p`.`closure_type`, '') in ('resigned_before_milestone', 'transferred_factory') then 'B'
					when coalesce(`p`.`closure_type`, '') = 'resigned_unverified' then 'D'
					when {non_empty_chk}
						and `p`.`expected_milestone_check_date` <= %s then 'D'
					else 'C'
				end)""",
				[as_of_d_str],
			)
		)

		if resolved_key in (
			"new_placements_in_period",
			"cohort:N",
			"cohort:A",
			"cohort:B",
			"cohort:C",
			"cohort:D",
			"cohort:concluded",
		):
			# Uniformly attributed to `owner_at_placement` (`Plan §9.4B`, `NT17`, `F-MKT-06`)
			attr_expr = "coalesce(`p`.`owner_at_placement`, '')"
			clauses.append("`p`.`actual_start_date` >= %s and `p`.`actual_start_date` <= %s")
			params.extend([d_from_str, d_to_str])
			_append_owner_scope_sql(clauses, params, attr_expr, eff_spec)
			if resolved_key in ("cohort:A", "cohort:B", "cohort:C", "cohort:D"):
				target_b = resolved_key.split(":", 1)[1]
				clauses.append(f"{bucket_expr} = %s")
				params.extend([*bucket_params, target_b])
			elif resolved_key == "cohort:concluded":
				clauses.append(f"{bucket_expr} in ('A', 'B')")
				params.extend(bucket_params)
		elif resolved_key == "resigned_before_milestone_in_period":
			attr_expr = "coalesce(`p`.`owner_at_placement`, '')"
			clauses.append("coalesce(`p`.`closure_type`, '') = 'resigned_before_milestone'")
			clauses.append("`p`.`resigned_date` >= %s and `p`.`resigned_date` <= %s")
			params.extend([d_from_str, d_to_str])
			_append_owner_scope_sql(clauses, params, attr_expr, eff_spec)
		else:
			# Point-in-time monitoring queues: attributed to current CareCycle holder
			attr_expr = "coalesce(nullif(`wi`.`assigned_to`, ''), nullif(`p`.`owner_at_placement`, ''), '')"
			_append_owner_scope_sql(clauses, params, attr_expr, eff_spec)
			if resolved_key == "monitoring_milestone_now":
				clauses.append("coalesce(`p`.`employment_status`, '') = 'working'")
				clauses.append(f"{bucket_expr} in ('C', 'D')")
				params.extend(bucket_params)
			elif resolved_key == "verification_due_now":
				clauses.append(f"{bucket_expr} = 'D'")
				params.extend(bucket_params)
			else:  # active_working_gt7d_now
				clauses.append("coalesce(`p`.`employment_status`, '') = 'working'")
				clauses.append(f"{bucket_expr} = 'A'")
				params.extend(bucket_params)

		_append_dimension_filters_sql(clauses, params, eff_spec, has_plc_join=True)
		_append_redaction_safe_search_sql(clauses, params, search, eff_spec, has_plc_join=True)
		# Note: `bucket_expr` uses `as_of_d_str` when selected as column; embed validated ISO date literal (`YYYY-MM-DD`)
		safe_as_of_lit = f"'{date.fromisoformat(as_of_d_str).isoformat()}'"
		select_bucket_expr = bucket_expr.replace("%s", safe_as_of_lit)
		return _MetricSqlPlan(
			True,
			from_sql,
			" and ".join(clauses),
			params,
			attr_expr,
			select_bucket_expr,
			"`p`.`actual_start_date` desc, `p`.`name` desc",
			True,
			has_ms,
			agg_from_sql=agg_from_sql,
		)

	# --- Family 7: Effective Milestones confirmed in period (`credited_owner`) ---
	if resolved_key == "milestones_confirmed_in_period":
		if not (has_plc and has_ms):
			return _MetricSqlPlan(False, "", "1=0", [], "''", "null", "`wi`.`name` asc", False, False)
		lead_join = (
			"left join `tabCRM Lead` `l` on `l`.`name` = coalesce(`p`.`lead`, `wi`.`lead`)"
			if has_lead
			else ""
		)
		from_sql = "\n".join(
			part
			for part in (
				"`tabCSKH Milestone Event` `ms`",
				"inner join `tabCSKH Placement` `p` on `p`.`name` = `ms`.`placement`",
				"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = coalesce(nullif(`ms`.`work_item`, ''), `p`.`work_item`)",
				lead_join,
			)
			if part
		)
		agg_from_sql = "\n".join(
			part
			for part in (
				"`tabCSKH Milestone Event` `ms`",
				"inner join `tabCSKH Placement` `p` on `p`.`name` = `ms`.`placement`",
				"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = coalesce(nullif(`ms`.`work_item`, ''), `p`.`work_item`)",
				lead_join if need_lead_dim else "",
			)
			if part
		)
		attr_expr = "coalesce(nullif(`ms`.`credited_owner`, ''), nullif(`p`.`owner_at_placement`, ''), '')"
		clauses.append("`ms`.`status` = 'effective'")
		clauses.append("`ms`.`confirmed_at` >= %s and `ms`.`confirmed_at` < %s")
		params.extend([p_start_str, p_end_str])
		_append_owner_scope_sql(clauses, params, attr_expr, eff_spec)
		_append_dimension_filters_sql(clauses, params, eff_spec, has_plc_join=True)
		_append_redaction_safe_search_sql(clauses, params, search, eff_spec, has_plc_join=True)
		return _MetricSqlPlan(
			True,
			from_sql,
			" and ".join(clauses),
			params,
			attr_expr,
			"'A'",
			"`ms`.`confirmed_at` desc, `ms`.`name` desc",
			True,
			True,
			agg_from_sql=agg_from_sql,
		)

	raise InvalidRequest(f"Mã chỉ số '{resolved_key}' không được hỗ trợ.")


def _count_plan(plan: _MetricSqlPlan) -> int:
	if not plan.available:
		return 0
	from_sql = plan.agg_from_sql or plan.from_sql
	row = frappe.db.sql(f"select count(*) from {from_sql} where {plan.where_sql}", tuple(plan.params))
	return cint(row[0][0]) if row else 0


def _group_count_by_staff(plan: _MetricSqlPlan) -> dict[str, int]:
	if not plan.available:
		return {}
	from_sql = plan.agg_from_sql or plan.from_sql
	rows = frappe.db.sql(
		f"""
		select {plan.attributed_user_expr} as `staff_user`, count(*) as `cnt`
		from {from_sql}
		where {plan.where_sql}
		group by {plan.attributed_user_expr}
		""",
		tuple(plan.params),
		as_dict=True,
	)
	return {str(r["staff_user"]): cint(r["cnt"]) for r in (rows or []) if r.get("staff_user")}


def _constituent_select_columns_sql(plan: _MetricSqlPlan) -> str:
	has_lead = frappe.db.table_exists("CRM Lead")
	l_name = "`l`.`name`" if has_lead else "`wi`.`lead`"
	l_lead_name = "`l`.`lead_name`" if has_lead else "null"
	l_first_name = "`l`.`first_name`" if has_lead else "null"
	l_mobile = "`l`.`mobile_no`" if has_lead else "null"
	l_source = "`l`.`source`" if has_lead else "null"
	l_wcode = _col("CRM Lead", "l", "cskh_worker_code", "null") if has_lead else "null"
	l_isg = _col("CRM Lead", "l", "cskh_initial_source_group", "null") if has_lead else "null"
	l_isd = _col("CRM Lead", "l", "cskh_initial_source_detail", "null") if has_lead else "null"

	wi_cyc_num = _col("CSKH Work Item", "wi", "cycle_number", "1")
	wi_csg = _col("CSKH Work Item", "wi", "cycle_source_group", "null")
	wi_st = _col("CSKH Work Item", "wi", "source_type", "null")
	wi_ac = _col("CSKH Work Item", "wi", "acquisition_channel", "null")
	wi_ref = _col("CSKH Work Item", "wi", "referrer", "null")
	wi_tf = _col("CSKH Work Item", "wi", "target_factory", "null")
	wi_tiz = _col("CSKH Work Item", "wi", "target_industrial_zone", "null")
	wi_wstage = _col("CSKH Work Item", "wi", "worker_stage", "'new_contact'")
	wi_oac = _col("CSKH Work Item", "wi", "owner_at_close", "null")
	wi_cb = _col("CSKH Work Item", "wi", "closed_by", "null")

	if plan.has_plc_join:
		p_cols = """
			`p`.`name` as `plc_name`,
			`p`.`referrer` as `plc_referrer`,
			`p`.`receiving_company` as `plc_receiving_company`,
			`p`.`industrial_zone` as `plc_industrial_zone`,
			`p`.`owner_at_placement` as `plc_owner_at_placement`,
			`p`.`actual_start_date` as `plc_actual_start_date`,
			`p`.`latest_confirmed_days` as `plc_latest_confirmed_days`,
			`p`.`employment_status` as `plc_employment_status`,
			`p`.`has_effective_milestone` as `plc_has_effective_milestone`,
			`p`.`expected_milestone_check_date` as `plc_expected_milestone_check_date`
		"""
	else:
		p_cols = """
			null as `plc_name`,
			null as `plc_referrer`,
			null as `plc_receiving_company`,
			null as `plc_industrial_zone`,
			null as `plc_owner_at_placement`,
			null as `plc_actual_start_date`,
			0 as `plc_latest_confirmed_days`,
			null as `plc_employment_status`,
			0 as `plc_has_effective_milestone`,
			null as `plc_expected_milestone_check_date`
		"""

	if plan.has_ms_join:
		ms_cols = """
			`ms`.`name` as `ms_name`,
			`ms`.`achieved_date` as `ms_achieved_date`,
			`ms`.`confirmed_at` as `ms_confirmed_at`
		"""
	else:
		ms_cols = """
			null as `ms_name`,
			null as `ms_achieved_date`,
			null as `ms_confirmed_at`
		"""

	return f"""
		`wi`.`name` as `wi_name`,
		`wi`.`lead` as `wi_lead`,
		`wi`.`campaign` as `wi_campaign`,
		`wi`.`status` as `wi_status`,
		`wi`.`assigned_to` as `wi_assigned_to`,
		{wi_oac} as `wi_owner_at_close`,
		{wi_cb} as `wi_closed_by`,
		{wi_cyc_num} as `wi_cycle_number`,
		{wi_csg} as `wi_cycle_source_group`,
		{wi_st} as `wi_source_type`,
		{wi_ac} as `wi_acquisition_channel`,
		{wi_ref} as `wi_referrer`,
		{wi_tf} as `wi_target_factory`,
		{wi_tiz} as `wi_target_industrial_zone`,
		{wi_wstage} as `wi_worker_stage`,
		`wi`.`attempt_count` as `wi_attempt_count`,
		`wi`.`connected_attempt_count` as `wi_connected_attempt_count`,
		`wi`.`next_action_due` as `wi_next_action_due`,
		{l_name} as `lead_id`,
		{l_lead_name} as `lead_name`,
		{l_first_name} as `lead_first_name`,
		{l_mobile} as `lead_mobile_no`,
		{l_source} as `lead_source`,
		{l_wcode} as `lead_worker_code`,
		{l_isg} as `lead_initial_source_group`,
		{l_isd} as `lead_initial_source_detail`,
		{p_cols},
		{ms_cols},
		{plan.attributed_user_expr} as `attributed_user`,
		{plan.cohort_bucket_expr} as `cohort_bucket`
		{plan.extra_select_sql}
	"""


def _can_actor_see_live_pii_from_joined_row(row: dict[str, object], spec: MarketingFilterSpec) -> bool:
	"""Enforce `0 PII` for BOD and post-transfer PII redaction (`NT18`, `F-MKT-02`)."""
	if not spec.allow_pii or spec.role_profile == "bod":
		return False
	if spec.role_profile == "system":
		return True
	wi_status = str(row.get("wi_status") or "")
	cur_owner = str(row.get("wi_assigned_to") or "")
	close_owner = str(row.get("wi_owner_at_close") or row.get("wi_closed_by") or "")
	if spec.role_profile == "team":
		actor_team_users = set(_get_authorized_team_users(spec.actor, "team")) | {spec.actor}
		effective_holder = cur_owner if wi_status in ACTIVE_WORK_ITEM_STATES else (cur_owner or close_owner)
		return bool(effective_holder and effective_holder in actor_team_users)
	if wi_status in ACTIVE_WORK_ITEM_STATES:
		return cur_owner == spec.actor
	return close_owner == spec.actor


def _serialize_joined_sql_row(
	row: dict[str, object], spec: MarketingFilterSpec, *, row_index: int | None = None
) -> dict[str, object]:
	bod_redacted = bool(not spec.allow_pii or spec.role_profile == "bod")
	show_pii = _can_actor_see_live_pii_from_joined_row(row, spec)
	lead_id = str(row.get("lead_id") or row.get("wi_lead") or "")
	worker_code = (
		None if bod_redacted else str(row.get("lead_worker_code") or (f"WKR-{lead_id}" if lead_id else ""))
	)

	if bod_redacted:
		worker_name = None
		primary_phone = None
		pii_redacted = True
		pii_redacted_due_to_transfer = False
	elif not show_pii:
		worker_name = REDACTED_NAME_AFTER_TRANSFER
		primary_phone = REDACTED_PHONE_AFTER_TRANSFER
		pii_redacted = True
		pii_redacted_due_to_transfer = True
	else:
		worker_name = str(row.get("lead_name") or row.get("lead_first_name") or "")
		primary_phone = to_national_vn_phone(str(row.get("lead_mobile_no") or ""))
		pii_redacted = False
		pii_redacted_due_to_transfer = False

	stored_csg = str(row.get("wi_cycle_source_group") or "").strip()
	raw_cyc_detail = str(row.get("wi_acquisition_channel") or "").strip()
	eff_cyc_src = (
		stored_csg
		if stored_csg in VALID_SOURCE_GROUPS
		else normalize_source_group(
			str(row.get("wi_source_type") or "") or None,
			raw_cyc_detail or None,
		)
	)
	stored_isg = str(row.get("lead_initial_source_group") or "").strip()
	raw_init_detail = str(row.get("lead_initial_source_detail") or row.get("lead_source") or "").strip()
	eff_init_src = (
		stored_isg
		if stored_isg in VALID_SOURCE_GROUPS
		else normalize_source_group(None, raw_init_detail or None)
	)
	ms_achieved = bool(row.get("ms_name")) or bool(cint(row.get("plc_has_effective_milestone")))
	c_days = cint(row.get("plc_latest_confirmed_days") or 0)
	c_bucket = str(row["cohort_bucket"]) if row.get("cohort_bucket") else None

	payload: dict[str, object] = {
		"worker_code": worker_code,
		"lead": None if (bod_redacted or pii_redacted) else lead_id,
		"work_item": None if bod_redacted else str(row.get("wi_name") or ""),
		"cycle_number": cint(row.get("wi_cycle_number") or 1),
		"worker_name": worker_name,
		"full_name": worker_name,
		"display_name": worker_name,
		"primary_phone": primary_phone,
		"national_phone": primary_phone,
		"pii_redacted": pii_redacted,
		"pii_redacted_due_to_transfer": pii_redacted_due_to_transfer,
		"campaign": None if bod_redacted else str(row.get("wi_campaign") or ""),
		"initial_source_group": eff_init_src,
		"initial_source_label_vi": SOURCE_GROUP_LABELS_VI.get(eff_init_src, eff_init_src),
		"initial_source_detail": raw_init_detail or eff_init_src,
		"original_source": eff_init_src,
		"cycle_source_group": eff_cyc_src,
		"cycle_source_label_vi": SOURCE_GROUP_LABELS_VI.get(eff_cyc_src, eff_cyc_src),
		"cycle_source_detail": raw_cyc_detail or eff_cyc_src,
		"cycle_source": raw_cyc_detail or eff_cyc_src,
		"referrer": None if bod_redacted else str(row.get("wi_referrer") or row.get("plc_referrer") or ""),
		"receiving_company": str(row.get("plc_receiving_company") or row.get("wi_target_factory") or ""),
		"target_factory": str(row.get("plc_receiving_company") or row.get("wi_target_factory") or ""),
		"industrial_zone": str(row.get("plc_industrial_zone") or row.get("wi_target_industrial_zone") or ""),
		"target_industrial_zone": str(
			row.get("plc_industrial_zone") or row.get("wi_target_industrial_zone") or ""
		),
		"current_owner": None if bod_redacted else str(row.get("wi_assigned_to") or ""),
		"assigned_to": None if bod_redacted else str(row.get("wi_assigned_to") or ""),
		"owner_at_placement": None if bod_redacted else str(row.get("plc_owner_at_placement") or ""),
		"attributed_user": None if bod_redacted else str(row.get("attributed_user") or ""),
		"cycle_status": str(row.get("wi_status") or ""),
		"worker_stage": str(row.get("wi_worker_stage") or "new_contact"),
		"attempt_count": cint(row.get("wi_attempt_count") or 0),
		"connected_attempt_count": cint(row.get("wi_connected_attempt_count") or 0),
		"next_action_due": str(row["wi_next_action_due"]) if row.get("wi_next_action_due") else None,
		"actual_start_date": str(row["plc_actual_start_date"])[:10]
		if row.get("plc_actual_start_date")
		else None,
		"expected_milestone_check_date": str(row["plc_expected_milestone_check_date"])[:10]
		if row.get("plc_expected_milestone_check_date")
		else None,
		"confirmed_workdays": c_days,
		"over_7_days_achieved": ms_achieved,
		"employment_status": str(row.get("plc_employment_status") or ""),
		"milestone_achieved": ms_achieved,
		"milestone_achieved_date": str(row["ms_achieved_date"])[:10] if row.get("ms_achieved_date") else None,
		"milestone_confirmed_at": str(row["ms_confirmed_at"]) if row.get("ms_confirmed_at") else None,
		"cohort_bucket": c_bucket,
		"tracking_group": c_bucket,
	}
	if row_index is not None:
		payload["row_index"] = row_index
	if row.get("extra_attempt_id"):
		payload["attempt_id"] = None if bod_redacted else str(row["extra_attempt_id"])
		payload["occurred_at"] = str(row.get("extra_occurred_at") or "")
		payload["outcome_code"] = str(row.get("extra_outcome_code") or "")
		payload["channel"] = str(row.get("extra_channel") or "")
		payload["attempt_note"] = (
			None if (bod_redacted or pii_redacted) else str(row.get("extra_attempt_note") or "")
		)
	if row.get("extra_interview_date"):
		payload["interview_date"] = str(row.get("extra_interview_date") or "")[:10]
		payload["interview_scheduled_at"] = str(row.get("extra_interview_date") or "")
		payload["interview_status"] = str(row.get("extra_interview_status") or "")
	if row.get("extra_task_id"):
		payload["task_id"] = None if bod_redacted else str(row["extra_task_id"])
		payload["due_date"] = str(row.get("extra_due_date") or "")
		if row.get("extra_task_status") is not None:
			payload["task_status"] = str(row.get("extra_task_status") or "")
	return payload


def _query_plan_raw_rows(plan: _MetricSqlPlan, *, limit: int, offset: int) -> list[dict[str, object]]:
	if not plan.available or limit <= 0:
		return []
	sel_sql = _constituent_select_columns_sql(plan)
	raw_rows = frappe.db.sql(
		f"""
		select {sel_sql}
		from {plan.from_sql}
		where {plan.where_sql}
		order by {plan.order_by_sql}
		limit %s offset %s
		""",
		(*tuple(plan.params), limit, offset),
		as_dict=True,
	)
	return list(raw_rows or [])


def _query_plan_page(
	plan: _MetricSqlPlan, spec: MarketingFilterSpec, *, limit: int, offset: int
) -> list[dict[str, object]]:
	raw_rows = _query_plan_raw_rows(plan, limit=limit, offset=offset)
	return [
		_serialize_joined_sql_row(r, spec, row_index=offset + idx) for idx, r in enumerate(raw_rows, start=1)
	]


def _iter_plan_batches(
	plan: _MetricSqlPlan, spec: MarketingFilterSpec, *, batch_size: int = EXPORT_DB_BATCH_SIZE
) -> Iterator[list[dict[str, object]]]:
	"""Stream constituent rows from DB in bounded `LIMIT/OFFSET` chunks (`F-MKT-05`)."""
	if not plan.available:
		return
	chunk_sz = max(1, int(batch_size or EXPORT_DB_BATCH_SIZE))
	offset = 0
	while True:
		batch = _query_plan_page(plan, spec, limit=chunk_sz, offset=offset)
		if not batch:
			break
		yield batch
		if len(batch) < chunk_sz:
			break
		offset += len(batch)


def _load_user_full_names(users: Iterable[str]) -> dict[str, str]:
	u_list = sorted({str(u) for u in users if u})
	if not u_list or not frappe.db.table_exists("User"):
		return {}
	ph = ", ".join(["%s"] * len(u_list))
	rows = frappe.db.sql(
		f"select `name`, `full_name` from `tabUser` where `name` in ({ph})",
		tuple(u_list),
		as_dict=True,
	)
	return {str(r["name"]): str(r.get("full_name") or r["name"]) for r in (rows or [])}


def _query_filter_options_sql(spec: MarketingFilterSpec, extra_staff: set[str]) -> dict[str, object]:
	"""Populate UI dropdown/datalist options via lightweight index-backed `SELECT DISTINCT` queries."""
	bod_anon = bool(not spec.allow_pii or spec.role_profile == "bod")
	opt_teams: list[dict[str, str]] = []
	if frappe.db.table_exists("CRM Sales Hierarchy"):
		t_clauses = ["coalesce(`is_group`, 0) = 1"]
		t_params: list[object] = []
		if spec.role_profile == "team":
			bounds = _team_bounds(spec.actor)
			if bounds:
				t_clauses.append("`lft` >= %s and `rgt` <= %s")
				t_params.extend([bounds[0], bounds[1]])
			else:
				t_clauses.append("1=0")
		elif spec.role_profile == "self":
			t_clauses.append("1=0")
		bod_blocked_team_tokens = bod_anonymizer.bod_hierarchy_user_tokens() if bod_anon else set()
		for hr in (
			frappe.db.sql(
				f"select `name`, `full_name` from `tabCRM Sales Hierarchy` where {' and '.join(t_clauses)} order by `name` asc",
				tuple(t_params),
				as_dict=True,
			)
			or []
		):
			node_name = str(hr["name"])
			raw_team_lbl = str(hr.get("full_name") or node_name)
			if bod_anon:
				safe_team_val, safe_team_lbl = bod_anonymizer.bod_safe_team_option(
					node_name,
					raw_team_lbl,
					blocked_tokens=bod_blocked_team_tokens,
				)
				opt_teams.append({"team": safe_team_val, "label": safe_team_lbl})
			else:
				opt_teams.append({"team": node_name, "label": raw_team_lbl})
		if bod_anon:
			opt_teams.sort(key=lambda t: (t["team"], t["label"]))

	opt_staff_set: set[str] = set(extra_staff)
	opt_sources: set[str] = set()
	opt_referrers: set[str] = set()
	opt_companies: set[str] = set()
	opt_camps_map: dict[str, str] = {}

	if frappe.db.table_exists("CSKH Campaign"):
		for cp in (
			frappe.db.sql(
				"select `name`, `title`, `code` from `tabCSKH Campaign` order by `name` asc", as_dict=True
			)
			or []
		):
			opt_camps_map[str(cp["name"])] = str(cp.get("title") or cp.get("code") or cp["name"])

	if frappe.db.table_exists("CSKH Work Item"):
		has_oac = frappe.db.has_column("CSKH Work Item", "owner_at_close")
		has_csg = frappe.db.has_column("CSKH Work Item", "cycle_source_group")
		has_ref = frappe.db.has_column("CSKH Work Item", "referrer")
		has_tf = frappe.db.has_column("CSKH Work Item", "target_factory")
		if spec.allowed_users is None or (spec.role_profile in ("system", "bod") and not spec.team):
			# Global Admin/BOD dropdowns: keep all staff options available even when filtering a single staff
			if has_oac:
				staff_union_sql = (
					"select `u` from ("
					"select distinct `assigned_to` as `u` from `tabCSKH Work Item` "
					"where `assigned_to` is not null and `assigned_to` != '' "
					"union "
					"select distinct `owner_at_close` as `u` from `tabCSKH Work Item` "
					"where `owner_at_close` is not null and `owner_at_close` != ''"
					") `wi_u` limit 200"
				)
			else:
				staff_union_sql = (
					"select distinct `assigned_to` as `u` from `tabCSKH Work Item` "
					"where `assigned_to` is not null and `assigned_to` != '' limit 200"
				)
			for ur in frappe.db.sql(staff_union_sql, as_dict=True) or []:
				if ur.get("u"):
					opt_staff_set.add(str(ur["u"]))

			if has_csg:
				for sr in (
					frappe.db.sql(
						"select distinct `cycle_source_group` as `sg` from `tabCSKH Work Item` "
						"where `cycle_source_group` is not null and `cycle_source_group` != '' limit 20",
						as_dict=True,
					)
					or []
				):
					if sr.get("sg"):
						opt_sources.add(normalize_source_group(str(sr["sg"])))
				cyc_src_sql = _sql_cycle_source_expr("wi")
				for sr in (
					frappe.db.sql(
						f"select distinct {cyc_src_sql} as `sg` from `tabCSKH Work Item` `wi` "
						"where (`wi`.`cycle_source_group` is null or `wi`.`cycle_source_group` = '') limit 50",
						as_dict=True,
					)
					or []
				):
					if sr.get("sg"):
						opt_sources.add(str(sr["sg"]))
			else:
				cyc_src_sql = _sql_cycle_source_expr("wi")
				for sr in (
					frappe.db.sql(
						f"select distinct {cyc_src_sql} as `sg` from `tabCSKH Work Item` `wi` where 1=1 limit 50",
						as_dict=True,
					)
					or []
				):
					if sr.get("sg"):
						opt_sources.add(str(sr["sg"]))

			if has_ref and not bod_anon:
				for rr in (
					frappe.db.sql(
						"select distinct `referrer` as `ref` from `tabCSKH Work Item` "
						"where `referrer` is not null and `referrer` != '' limit 200",
						as_dict=True,
					)
					or []
				):
					if rr.get("ref"):
						opt_referrers.add(str(rr["ref"]))
			if has_tf:
				for fr in (
					frappe.db.sql(
						"select distinct `target_factory` as `fac` from `tabCSKH Work Item` "
						"where `target_factory` is not null and `target_factory` != '' limit 200",
						as_dict=True,
					)
					or []
				):
					if fr.get("fac"):
						opt_companies.add(str(fr["fac"]))
			for cr in (
				frappe.db.sql(
					"select distinct `campaign` as `camp` from `tabCSKH Work Item` "
					"where `campaign` is not null and `campaign` != '' limit 200",
					as_dict=True,
				)
				or []
			):
				if cr.get("camp") and str(cr["camp"]) not in opt_camps_map:
					opt_camps_map[str(cr["camp"])] = str(cr["camp"])
		else:
			wi_clauses: list[str] = ["1=1"]
			wi_params: list[object] = []
			owner_close_col = _col("CSKH Work Item", "wi", "owner_at_close", "''")
			owner_expr = f"coalesce(nullif(`wi`.`assigned_to`, ''), nullif({owner_close_col}, ''), '')"
			base_scope = (
				MarketingFilterSpec(
					**{
						**spec.__dict__,
						"allowed_users": set(_get_authorized_team_users(spec.actor, "team")) | {spec.actor},
					}
				)
				if spec.role_profile == "team"
				else spec
			)
			if base_scope.allowed_users:
				ordered_u = sorted(base_scope.allowed_users)
				ph = ", ".join(["%s"] * len(ordered_u))
				if has_oac:
					wi_clauses.append(f"(`wi`.`assigned_to` in ({ph}) or {owner_close_col} in ({ph}))")
					wi_params.extend([*ordered_u, *ordered_u])
				else:
					wi_clauses.append(f"`wi`.`assigned_to` in ({ph})")
					wi_params.extend(ordered_u)
				_append_owner_scope_sql(wi_clauses, wi_params, owner_expr, base_scope)
			else:
				wi_clauses.append("1=0")
			wi_where = " and ".join(wi_clauses)
			cyc_src_sql = _sql_cycle_source_expr("wi")
			wi_ref_col = _col("CSKH Work Item", "wi", "referrer", "null")
			wi_tf_col = _col("CSKH Work Item", "wi", "target_factory", "null")
			for r in (
				frappe.db.sql(
					f"""
				select distinct {owner_expr} as `u`, {cyc_src_sql} as `sg`,
				       {wi_ref_col} as `ref`, {wi_tf_col} as `fac`, `wi`.`campaign` as `camp`
				from `tabCSKH Work Item` `wi`
				where {wi_where}
				limit 500
				""",
					tuple(wi_params),
					as_dict=True,
				)
				or []
			):
				if r.get("u") and _user_in_scope(str(r["u"]), base_scope):
					opt_staff_set.add(str(r["u"]))
				if r.get("sg"):
					opt_sources.add(str(r["sg"]))
				if r.get("ref") and not bod_anon:
					opt_referrers.add(str(r["ref"]))
				if r.get("fac"):
					opt_companies.add(str(r["fac"]))
				if r.get("camp") and str(r["camp"]) not in opt_camps_map:
					opt_camps_map[str(r["camp"])] = str(r["camp"])

	if frappe.db.table_exists("CSKH Placement"):
		p_clauses: list[str] = ["`receiving_company` is not null", "`receiving_company` != ''"]
		p_params: list[object] = []
		_append_owner_scope_sql(p_clauses, p_params, "coalesce(`owner_at_placement`, '')", spec)
		for pr in (
			frappe.db.sql(
				f"select distinct `receiving_company` from `tabCSKH Placement` where {' and '.join(p_clauses)} limit 200",
				tuple(p_params),
				as_dict=True,
			)
			or []
		):
			if pr.get("receiving_company"):
				opt_companies.add(str(pr["receiving_company"]))

	if bod_anon:
		anon_staff_map: dict[str, dict[str, object]] = {}
		for u in opt_staff_set:
			code, lbl = bod_anonymizer.anonymize_staff_identity(u)
			if code and code not in anon_staff_map:
				anon_staff_map[code] = {
					"user": code,
					"full_name": lbl,
					"is_anonymized": True,
				}
		staff_options: list[dict[str, object]] = [anon_staff_map[c] for c in sorted(anon_staff_map)]
	else:
		names_map = _load_user_full_names(opt_staff_set)
		staff_options = [
			{"user": u, "full_name": names_map.get(u, u), "is_anonymized": False}
			for u in sorted(opt_staff_set)
		]

	# `spec.actor` is already RBAC-verified by `_resolve_reporting_actor`; load 0-PII catalog rows in 1 query.
	lead_source_opts = lead_sources._load_all_lead_source_rows()
	return {
		"teams": opt_teams,
		"staff": staff_options,
		"sources": sorted(opt_sources),
		"lead_sources": lead_source_opts,
		"campaigns": [
			{"campaign": k, "title": v} for k, v in sorted(opt_camps_map.items(), key=lambda pair: pair[1])
		],
		"referrers": [] if bod_anon else sorted(opt_referrers),
		"receiving_companies": sorted(opt_companies),
	}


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


# ---------------------------------------------------------------------------
# Public Reporting & Export Service Functions
# ---------------------------------------------------------------------------


def _add_grouped_metric(
	counts: dict[str, int],
	grouped_by_staff: dict[str, dict[str, int]],
	extra_staff: set[str],
	spec: MarketingFilterSpec,
	metric_key: str,
	staff_user: str,
	delta: int,
	*,
	track_staff_metric: bool = True,
) -> None:
	if not delta:
		return
	counts[metric_key] += delta
	if staff_user:
		if track_staff_metric:
			grouped_by_staff[metric_key][staff_user] += delta
		if _user_in_scope(staff_user, spec):
			extra_staff.add(staff_user)


def _collect_overview_care_cycle_metrics(
	spec: MarketingFilterSpec,
	counts: dict[str, int],
	grouped_by_staff: dict[str, dict[str, int]],
	extra_staff: set[str],
	source_groups: dict[str, dict[str, int]],
	source_details: dict[tuple[str, str], dict[str, int]] | None = None,
) -> None:
	"""Aggregate Family 1 CareCycle metrics in 4 single-pass index-backed SQL queries."""
	if not frappe.db.table_exists("CSKH Work Item"):
		return
	p_start_str = spec.period_start_dt.strftime("%Y-%m-%d %H:%M:%S")
	p_end_str = spec.period_end_dt_exclusive.strftime("%Y-%m-%d %H:%M:%S")
	has_lead = frappe.db.table_exists("CRM Lead")
	has_plc = frappe.db.table_exists("CSKH Placement")
	has_ms = has_plc and frappe.db.table_exists("CSKH Milestone Event")
	need_lead_dim = _spec_needs_lead_join(spec)
	need_plc_dim = _spec_needs_plc_join(spec)
	has_dnc_col = has_lead and frappe.db.has_column("CRM Lead", "cskh_do_not_contact")
	dnc_col = _col("CRM Lead", "l", "cskh_do_not_contact", "0")
	owner_close_col = _col("CSKH Work Item", "wi", "owner_at_close", "''")
	closed_by_col = _col("CSKH Work Item", "wi", "closed_by", "''")
	hist_owner_expr = f"coalesce(nullif(`wi`.`assigned_to`, ''), nullif({owner_close_col}, ''), nullif({closed_by_col}, ''), '')"
	sg_expr = _sql_cycle_source_expr("wi")
	wi_acq_col = _col("CSKH Work Item", "wi", "acquisition_channel", "''")
	sd_expr = f"coalesce(nullif(trim({wi_acq_col}), ''), {sg_expr})"

	# Query 1A: `cycles_opened_in_period` + `cycle_conversion:*` + `by_source.cycles_opened`
	open_from = "\n".join(
		p_s
		for p_s in (
			"`tabCSKH Work Item` `wi`",
			_base_cycle_joins_sql(include_lead=need_lead_dim, include_plc=has_plc, include_eff_ms=has_ms),
		)
		if p_s
	)
	open_clauses: list[str] = ["1=1"]
	open_params: list[object] = []
	opened_pred, opened_params = _sql_opened_dt_range_pred("wi", p_start_str, p_end_str)
	open_clauses.append(opened_pred)
	open_params.extend(opened_params)
	_append_owner_scope_sql(open_clauses, open_params, hist_owner_expr, spec)
	_append_dimension_filters_sql(open_clauses, open_params, spec, has_plc_join=has_plc)

	has_gt7d_sql = (
		"(`ms`.`name` is not null or coalesce(`p`.`has_effective_milestone`, 0) = 1)"
		if has_ms
		else ("coalesce(`p`.`has_effective_milestone`, 0) = 1" if has_plc else "1=0")
	)
	in_prog_sql = "`wi`.`status` in ('queued', 'assigned', 'in_progress', 'on_hold') " + (
		"and (`p`.`name` is null or coalesce(`p`.`employment_status`, 'working') = 'working')"
		if has_plc
		else ""
	)
	placed_sum_sql = "sum(case when `p`.`name` is not null then 1 else 0 end)" if has_plc else "0"
	open_rows = (
		frappe.db.sql(
			f"""
			select {hist_owner_expr} as `staff_user`,
			       {sg_expr} as `sg`,
			       {sd_expr} as `sd`,
			       count(*) as `total_cnt`,
			       {placed_sum_sql} as `placed_cnt`,
			       sum(case when ({has_gt7d_sql}) then 1 else 0 end) as `gt7d_cnt`,
			       sum(case when (not ({has_gt7d_sql}) and ({in_prog_sql})) then 1 else 0 end) as `in_prog_cnt`,
			       sum(case when (not ({has_gt7d_sql}) and not ({in_prog_sql})) then 1 else 0 end) as `closed_no_gt7d_cnt`
			from {open_from}
			where {" and ".join(open_clauses)}
			group by {hist_owner_expr}, {sg_expr}, {sd_expr}
			""",
			tuple(open_params),
			as_dict=True,
		)
		or []
	)
	for r in open_rows:
		u = str(r.get("staff_user") or "")
		t_cnt = cint(r["total_cnt"])
		_add_grouped_metric(counts, grouped_by_staff, extra_staff, spec, "cycles_opened_in_period", u, t_cnt)
		counts["cycle_conversion:total"] += t_cnt
		if has_plc:
			counts["cycle_conversion:placed"] += cint(r["placed_cnt"])
		counts["cycle_conversion:gt7d"] += cint(r["gt7d_cnt"])
		counts["cycle_conversion:in_progress"] += cint(r["in_prog_cnt"])
		counts["cycle_conversion:closed_without_gt7d"] += cint(r["closed_no_gt7d_cnt"])
		sg_k = str(r.get("sg") or "other")
		sd_k = str(r.get("sd") or sg_k)
		source_groups[sg_k]["cycles_opened"] += t_cnt
		if source_details is not None:
			source_details[(sg_k, sd_k)]["cycles_opened"] += t_cnt

	# Query 1B: `active_cycles_now` + `uncontacted_active_cycles_now`
	act_from = "\n".join(
		p_s
		for p_s in (
			"`tabCSKH Work Item` `wi`",
			_base_cycle_joins_sql(
				include_lead=(need_lead_dim or has_dnc_col), include_plc=need_plc_dim, include_eff_ms=False
			),
		)
		if p_s
	)
	act_clauses: list[str] = ["1=1", "`wi`.`status` in ('queued', 'assigned', 'in_progress', 'on_hold')"]
	act_params: list[object] = []
	act_clauses.append(f"coalesce({dnc_col}, 0) = 0")
	_append_owner_scope_sql(act_clauses, act_params, "coalesce(`wi`.`assigned_to`, '')", spec)
	_append_dimension_filters_sql(act_clauses, act_params, spec, has_plc_join=need_plc_dim)
	act_rows = (
		frappe.db.sql(
			f"""
			select coalesce(`wi`.`assigned_to`, '') as `staff_user`,
			       count(*) as `active_cnt`,
			       sum(case when coalesce(`wi`.`attempt_count`, 0) = 0 then 1 else 0 end) as `uncontacted_cnt`
			from {act_from}
			where {" and ".join(act_clauses)}
			group by coalesce(`wi`.`assigned_to`, '')
			""",
			tuple(act_params),
			as_dict=True,
		)
		or []
	)
	for r in act_rows:
		u = str(r.get("staff_user") or "")
		_add_grouped_metric(
			counts, grouped_by_staff, extra_staff, spec, "active_cycles_now", u, cint(r["active_cnt"])
		)
		_add_grouped_metric(
			counts,
			grouped_by_staff,
			extra_staff,
			spec,
			"uncontacted_active_cycles_now",
			u,
			cint(r["uncontacted_cnt"]),
		)

	# Query 1C: `new_workers_in_period` via single-pass `ROW_NUMBER()` CTE (zero correlated `wi_d` scan)
	if has_lead:
		nw_from = "\n".join(
			p_s
			for p_s in (
				"`tabCSKH Work Item` `wi`",
				_base_cycle_joins_sql(
					include_lead=True, include_plc=need_plc_dim, include_eff_ms=False, lead_inner=True
				),
			)
			if p_s
		)
		nw_clauses: list[str] = ["1=1", opened_pred, "`l`.`creation` >= %s and `l`.`creation` < %s"]
		nw_params: list[object] = [*opened_params, p_start_str, p_end_str]
		_append_owner_scope_sql(nw_clauses, nw_params, hist_owner_expr, spec)
		_append_dimension_filters_sql(nw_clauses, nw_params, spec, has_plc_join=need_plc_dim)
		opened_dt_expr = _sql_opened_dt_expr("wi")
		nw_rows = (
			frappe.db.sql(
				f"""
				with `ranked_nw` as (
					select {hist_owner_expr} as `staff_user`,
					       row_number() over (
					         partition by `wi`.`lead`
					         order by {opened_dt_expr} asc, `wi`.`name` asc
					       ) as `rn`
					from {nw_from}
					where {" and ".join(nw_clauses)}
				)
				select `staff_user`, count(*) as `cnt`
				from `ranked_nw`
				where `rn` = 1
				group by `staff_user`
				""",
				tuple(nw_params),
				as_dict=True,
			)
			or []
		)
		for r in nw_rows:
			_add_grouped_metric(
				counts,
				grouped_by_staff,
				extra_staff,
				spec,
				"new_workers_in_period",
				str(r.get("staff_user") or ""),
				cint(r["cnt"]),
				track_staff_metric=False,
			)

	# Query 1D: `ever_gt7d_historical` via SARGable derived UNION key set
	has_wi_ms_col = frappe.db.has_column("CSKH Work Item", "has_gt7d_milestone")
	gt7d_join = _ever_gt7d_keys_join_sql(has_plc, has_ms, has_wi_ms_col)
	if gt7d_join:
		eg_from = "\n".join(
			p_s
			for p_s in (
				"`tabCSKH Work Item` `wi`",
				gt7d_join,
				_base_cycle_joins_sql(include_lead=need_lead_dim, include_plc=has_plc, include_eff_ms=has_ms),
			)
			if p_s
		)
		if has_ms:
			eg_attr = f"coalesce(nullif(`ms`.`credited_owner`, ''), nullif(`p`.`owner_at_placement`, ''), {hist_owner_expr})"
		elif has_plc:
			eg_attr = f"coalesce(nullif(`p`.`owner_at_placement`, ''), {hist_owner_expr})"
		else:
			eg_attr = hist_owner_expr
		eg_clauses: list[str] = ["1=1"]
		eg_params: list[object] = []
		_append_owner_scope_sql(eg_clauses, eg_params, eg_attr, spec)
		_append_dimension_filters_sql(eg_clauses, eg_params, spec, has_plc_join=has_plc)
		eg_rows = (
			frappe.db.sql(
				f"""
				select {eg_attr} as `staff_user`, count(*) as `cnt`
				from {eg_from}
				where {" and ".join(eg_clauses)}
				group by {eg_attr}
				""",
				tuple(eg_params),
				as_dict=True,
			)
			or []
		)
		for r in eg_rows:
			_add_grouped_metric(
				counts,
				grouped_by_staff,
				extra_staff,
				spec,
				"ever_gt7d_historical",
				str(r.get("staff_user") or ""),
				cint(r["cnt"]),
				track_staff_metric=False,
			)


def _collect_overview_contact_metrics(
	spec: MarketingFilterSpec,
	counts: dict[str, int],
	grouped_by_staff: dict[str, dict[str, int]],
	extra_staff: set[str],
	trend_map: dict[str, dict[str, int]],
) -> None:
	"""Aggregate Family 2 Contact Attempt counts, trends, and distinct worker totals in 2 single-pass queries."""
	if not frappe.db.table_exists("CSKH Contact Attempt"):
		return
	p_start_str = spec.period_start_dt.strftime("%Y-%m-%d %H:%M:%S")
	p_end_str = spec.period_end_dt_exclusive.strftime("%Y-%m-%d %H:%M:%S")
	need_lead_dim = _spec_needs_lead_join(spec)
	need_plc_dim = _spec_needs_plc_join(spec)
	has_plc_join = need_plc_dim and frappe.db.table_exists("CSKH Placement")
	att_joins = _base_cycle_joins_sql(
		include_lead=need_lead_dim, include_plc=has_plc_join, include_eff_ms=False
	)
	from_sql = "\n".join(
		p_s
		for p_s in (
			"`tabCSKH Contact Attempt` `att`",
			"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `att`.`work_item`",
			att_joins,
		)
		if p_s
	)
	att_snap_col = _col("CSKH Contact Attempt", "att", "contact_attempt_snapshot", "1")
	conn_snap_col = _col("CSKH Contact Attempt", "att", "connected_snapshot", "0")
	clauses: list[str] = [
		"1=1",
		f"coalesce({att_snap_col}, 1) = 1",
		"`att`.`occurred_at` >= %s and `att`.`occurred_at` < %s",
	]
	params: list[object] = [p_start_str, p_end_str]
	if frappe.db.table_exists("CSKH Attempt Correction"):
		clauses.append(
			"not exists (select 1 from `tabCSKH Attempt Correction` `ac_v` "
			"where `ac_v`.`attempt` = `att`.`name` and `ac_v`.`action` = 'void' and `ac_v`.`status` = 'approved')"
		)
	_append_owner_scope_sql(clauses, params, "coalesce(`att`.`performed_by`, '')", spec)
	_append_dimension_filters_sql(clauses, params, spec, has_plc_join=has_plc_join)
	where_sql = " and ".join(clauses)

	# Query 2A: Contact logs + connected logs by staff & day (eliminates 6 separate scans)
	log_rows = (
		frappe.db.sql(
			f"""
			select coalesce(`att`.`performed_by`, '') as `staff_user`,
			       substr(`att`.`occurred_at`, 1, 10) as `dk`,
			       count(*) as `contact_cnt`,
			       sum(case when coalesce({conn_snap_col}, 0) = 1 then 1 else 0 end) as `connected_cnt`
			from {from_sql}
			where {where_sql}
			group by coalesce(`att`.`performed_by`, ''), substr(`att`.`occurred_at`, 1, 10)
			""",
			tuple(params),
			as_dict=True,
		)
		or []
	)
	for r in log_rows:
		u = str(r.get("staff_user") or "")
		c_cnt = cint(r["contact_cnt"])
		conn_cnt = cint(r["connected_cnt"])
		_add_grouped_metric(counts, grouped_by_staff, extra_staff, spec, "contact_logs_in_period", u, c_cnt)
		_add_grouped_metric(
			counts, grouped_by_staff, extra_staff, spec, "connected_logs_in_period", u, conn_cnt
		)
		dk = str(r.get("dk") or "")[:10]
		if dk in trend_map:
			trend_map[dk]["contact_logs"] += c_cnt
			trend_map[dk]["connected_logs"] += conn_cnt

	# Query 2B: Distinct workers contacted + distinct connected workers via single-pass CTE (zero `att2` subquery)
	distinct_rows = (
		frappe.db.sql(
			f"""
			with `att_ranked` as (
				select coalesce(`att`.`performed_by`, '') as `staff_user`,
				       max(case when coalesce({conn_snap_col}, 0) = 1 then 1 else 0 end) over (
				         partition by `wi`.`lead`
				       ) as `lead_has_conn`,
				       row_number() over (
				         partition by `wi`.`lead`
				         order by `att`.`occurred_at` desc, `att`.`name` desc
				       ) as `rn`
				from {from_sql}
				where {where_sql}
			)
			select `staff_user`,
			       count(*) as `distinct_cnt`,
			       sum(`lead_has_conn`) as `distinct_conn_cnt`
			from `att_ranked`
			where `rn` = 1
			group by `staff_user`
			""",
			tuple(params),
			as_dict=True,
		)
		or []
	)
	for r in distinct_rows:
		u = str(r.get("staff_user") or "")
		_add_grouped_metric(
			counts,
			grouped_by_staff,
			extra_staff,
			spec,
			"distinct_workers_contacted_in_period",
			u,
			cint(r["distinct_cnt"]),
		)
		counts["distinct_connected_workers_in_period"] += cint(r["distinct_conn_cnt"])


def _collect_overview_task_metrics(
	spec: MarketingFilterSpec,
	counts: dict[str, int],
	grouped_by_staff: dict[str, dict[str, int]],
	extra_staff: set[str],
) -> None:
	"""Aggregate Family 3 CRM Task metrics in 2 single-pass index-backed queries."""
	if not (
		frappe.db.table_exists("CRM Task")
		and frappe.db.has_column("CRM Task", "cskh_is_followup")
		and frappe.db.has_column("CRM Task", "cskh_work_item")
	):
		return
	p_start_str = spec.period_start_dt.strftime("%Y-%m-%d %H:%M:%S")
	p_end_str = spec.period_end_dt_exclusive.strftime("%Y-%m-%d %H:%M:%S")
	as_of_dt_str = spec.as_of_dt.strftime("%Y-%m-%d %H:%M:%S")
	has_lead = frappe.db.table_exists("CRM Lead")
	has_dnc_col = has_lead and frappe.db.has_column("CRM Lead", "cskh_do_not_contact")
	dnc_col = _col("CRM Lead", "l", "cskh_do_not_contact", "0")
	need_lead_dim = _spec_needs_lead_join(spec)
	need_plc_dim = _spec_needs_plc_join(spec)
	has_plc_join = need_plc_dim and frappe.db.table_exists("CSKH Placement")
	attr_expr = "coalesce(nullif(`t`.`assigned_to`, ''), nullif(`wi`.`assigned_to`, ''), '')"
	non_empty_due = _sql_non_empty_dt("`t`.`due_date`")
	mod_or_due = _sql_dt_coalesce("`t`.`modified`", "`t`.`due_date`")

	# Query 3A: `tasks_due_in_period` + `tasks_completed_on_time_in_period`
	due_from = "\n".join(
		p_s
		for p_s in (
			"`tabCRM Task` `t`",
			"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `t`.`cskh_work_item`",
			_base_cycle_joins_sql(include_lead=need_lead_dim, include_plc=has_plc_join, include_eff_ms=False),
		)
		if p_s
	)
	due_clauses: list[str] = [
		"1=1",
		"`t`.`cskh_is_followup` = 1",
		non_empty_due,
		"`t`.`due_date` >= %s and `t`.`due_date` < %s",
	]
	due_params: list[object] = [p_start_str, p_end_str]
	_append_owner_scope_sql(due_clauses, due_params, attr_expr, spec)
	_append_dimension_filters_sql(due_clauses, due_params, spec, has_plc_join=has_plc_join)
	due_rows = (
		frappe.db.sql(
			f"""
			select {attr_expr} as `staff_user`,
			       count(*) as `due_cnt`,
			       sum(case when `t`.`status` = 'Done' and {mod_or_due} <= `t`.`due_date` then 1 else 0 end) as `on_time_cnt`
			from {due_from}
			where {" and ".join(due_clauses)}
			group by {attr_expr}
			""",
			tuple(due_params),
			as_dict=True,
		)
		or []
	)
	for r in due_rows:
		u = str(r.get("staff_user") or "")
		_add_grouped_metric(
			counts, grouped_by_staff, extra_staff, spec, "tasks_due_in_period", u, cint(r["due_cnt"])
		)
		counts["tasks_completed_on_time_in_period"] += cint(r["on_time_cnt"])

	# Query 3B: `tasks_overdue_now`
	ov_from = "\n".join(
		p_s
		for p_s in (
			"`tabCRM Task` `t`",
			"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `t`.`cskh_work_item`",
			_base_cycle_joins_sql(
				include_lead=(need_lead_dim or has_dnc_col), include_plc=has_plc_join, include_eff_ms=False
			),
		)
		if p_s
	)
	ov_clauses: list[str] = [
		"1=1",
		"`t`.`cskh_is_followup` = 1",
		non_empty_due,
		"`t`.`status` in ('Backlog', 'Todo', 'In Progress')",
		f"coalesce({dnc_col}, 0) = 0",
		"`t`.`due_date` < %s",
	]
	ov_params: list[object] = [as_of_dt_str]
	_append_owner_scope_sql(ov_clauses, ov_params, attr_expr, spec)
	_append_dimension_filters_sql(ov_clauses, ov_params, spec, has_plc_join=has_plc_join)
	ov_rows = (
		frappe.db.sql(
			f"""
			select {attr_expr} as `staff_user`, count(*) as `cnt`
			from {ov_from}
			where {" and ".join(ov_clauses)}
			group by {attr_expr}
			""",
			tuple(ov_params),
			as_dict=True,
		)
		or []
	)
	for r in ov_rows:
		_add_grouped_metric(
			counts,
			grouped_by_staff,
			extra_staff,
			spec,
			"tasks_overdue_now",
			str(r.get("staff_user") or ""),
			cint(r["cnt"]),
		)


def _collect_overview_appointment_metrics(
	spec: MarketingFilterSpec,
	counts: dict[str, int],
	grouped_by_staff: dict[str, dict[str, int]],
	extra_staff: set[str],
	source_groups: dict[str, dict[str, int]],
	source_details: dict[tuple[str, str], dict[str, int]] | None = None,
) -> None:
	"""Aggregate Family 4 Interviews & Family 5 Joining Appointments in 4 index-backed queries."""
	p_start_str = spec.period_start_dt.strftime("%Y-%m-%d %H:%M:%S")
	p_end_str = spec.period_end_dt_exclusive.strftime("%Y-%m-%d %H:%M:%S")
	d_from_str = spec.date_from.isoformat()
	d_to_str = spec.date_to.isoformat()
	need_lead_dim = _spec_needs_lead_join(spec)
	need_plc_dim = _spec_needs_plc_join(spec)
	has_plc_join = need_plc_dim and frappe.db.table_exists("CSKH Placement")
	joins_sql = _base_cycle_joins_sql(
		include_lead=need_lead_dim, include_plc=has_plc_join, include_eff_ms=False
	)

	if frappe.db.table_exists("CSKH Interview Appointment"):
		iv_from = "\n".join(
			p_s
			for p_s in (
				"`tabCSKH Interview Appointment` `iv`",
				"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `iv`.`work_item`",
				joins_sql,
			)
			if p_s
		)
		iv_owner_expr = "coalesce(nullif(`iv`.`owner_user`, ''), nullif(`wi`.`assigned_to`, ''), '')"
		res_owner_expr = "coalesce(nullif(`iv`.`result_owner`, ''), nullif(`iv`.`owner_user`, ''), nullif(`wi`.`assigned_to`, ''), '')"
		sg_expr = _sql_cycle_source_expr("wi")
		wi_acq_col = _col("CSKH Work Item", "wi", "acquisition_channel", "''")
		sd_expr = f"coalesce(nullif(trim({wi_acq_col}), ''), {sg_expr})"

		# Query 4A: `interviews_scheduled_in_period` + `by_source.interviews_scheduled`
		sc_clauses: list[str] = [
			"1=1",
			"coalesce(`iv`.`status`, '') != 'canceled'",
			"`iv`.`scheduled_at` >= %s and `iv`.`scheduled_at` < %s",
		]
		sc_params: list[object] = [p_start_str, p_end_str]
		_append_owner_scope_sql(sc_clauses, sc_params, iv_owner_expr, spec)
		_append_dimension_filters_sql(sc_clauses, sc_params, spec, has_plc_join=has_plc_join)
		for r in (
			frappe.db.sql(
				f"""
				select {iv_owner_expr} as `staff_user`, {sg_expr} as `sg`, {sd_expr} as `sd`, count(*) as `cnt`
				from {iv_from}
				where {" and ".join(sc_clauses)}
				group by {iv_owner_expr}, {sg_expr}, {sd_expr}
				""",
				tuple(sc_params),
				as_dict=True,
			)
			or []
		):
			cnt = cint(r["cnt"])
			_add_grouped_metric(
				counts,
				grouped_by_staff,
				extra_staff,
				spec,
				"interviews_scheduled_in_period",
				str(r.get("staff_user") or ""),
				cnt,
			)
			sg_k = str(r.get("sg") or "other")
			sd_k = str(r.get("sd") or sg_k)
			source_groups[sg_k]["interviews_scheduled"] += cnt
			if source_details is not None:
				source_details[(sg_k, sd_k)]["interviews_scheduled"] += cnt

		# Query 4B: `interviews_attended_passed_in_period` + `interviews_attended_failed_in_period`
		att_clauses: list[str] = [
			"1=1",
			"`iv`.`status` in ('passed', 'failed')",
			_sql_non_empty_dt("`iv`.`attended_at`"),
			"`iv`.`attended_at` >= %s and `iv`.`attended_at` < %s",
		]
		att_params: list[object] = [p_start_str, p_end_str]
		_append_owner_scope_sql(att_clauses, att_params, res_owner_expr, spec)
		_append_dimension_filters_sql(att_clauses, att_params, spec, has_plc_join=has_plc_join)
		for r in (
			frappe.db.sql(
				f"""
				select {res_owner_expr} as `staff_user`,
				       sum(case when `iv`.`status` = 'passed' then 1 else 0 end) as `pass_cnt`,
				       sum(case when `iv`.`status` = 'failed' then 1 else 0 end) as `fail_cnt`
				from {iv_from}
				where {" and ".join(att_clauses)}
				group by {res_owner_expr}
				""",
				tuple(att_params),
				as_dict=True,
			)
			or []
		):
			u = str(r.get("staff_user") or "")
			_add_grouped_metric(
				counts,
				grouped_by_staff,
				extra_staff,
				spec,
				"interviews_attended_passed_in_period",
				u,
				cint(r["pass_cnt"]),
			)
			_add_grouped_metric(
				counts,
				grouped_by_staff,
				extra_staff,
				spec,
				"interviews_attended_failed_in_period",
				u,
				cint(r["fail_cnt"]),
			)

		# Query 4C: `interviews_created_in_period`
		cr_clauses: list[str] = ["1=1", "`iv`.`creation` >= %s and `iv`.`creation` < %s"]
		cr_params: list[object] = [p_start_str, p_end_str]
		_append_owner_scope_sql(cr_clauses, cr_params, iv_owner_expr, spec)
		_append_dimension_filters_sql(cr_clauses, cr_params, spec, has_plc_join=has_plc_join)
		for r in (
			frappe.db.sql(
				f"""
				select {iv_owner_expr} as `staff_user`, count(*) as `cnt`
				from {iv_from}
				where {" and ".join(cr_clauses)}
				group by {iv_owner_expr}
				""",
				tuple(cr_params),
				as_dict=True,
			)
			or []
		):
			_add_grouped_metric(
				counts,
				grouped_by_staff,
				extra_staff,
				spec,
				"interviews_created_in_period",
				str(r.get("staff_user") or ""),
				cint(r["cnt"]),
				track_staff_metric=False,
			)

	if frappe.db.table_exists("CSKH Joining Appointment"):
		ja_from = "\n".join(
			p_s
			for p_s in (
				"`tabCSKH Joining Appointment` `ja`",
				"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `ja`.`work_item`",
				joins_sql,
			)
			if p_s
		)
		ja_attr = "coalesce(nullif(`ja`.`owner_user`, ''), nullif(`wi`.`assigned_to`, ''), '')"
		ja_clauses: list[str] = [
			"1=1",
			"coalesce(`ja`.`status`, '') != 'canceled'",
			"`ja`.`expected_start_date` >= %s and `ja`.`expected_start_date` <= %s",
		]
		ja_params: list[object] = [d_from_str, d_to_str]
		_append_owner_scope_sql(ja_clauses, ja_params, ja_attr, spec)
		_append_dimension_filters_sql(ja_clauses, ja_params, spec, has_plc_join=has_plc_join)
		for r in (
			frappe.db.sql(
				f"""
				select {ja_attr} as `staff_user`, count(*) as `cnt`
				from {ja_from}
				where {" and ".join(ja_clauses)}
				group by {ja_attr}
				""",
				tuple(ja_params),
				as_dict=True,
			)
			or []
		):
			_add_grouped_metric(
				counts,
				grouped_by_staff,
				extra_staff,
				spec,
				"joining_appointments_in_period",
				str(r.get("staff_user") or ""),
				cint(r["cnt"]),
			)


def _collect_overview_placement_and_milestone_metrics(
	spec: MarketingFilterSpec,
	counts: dict[str, int],
	grouped_by_staff: dict[str, dict[str, int]],
	extra_staff: set[str],
	source_groups: dict[str, dict[str, int]],
	trend_map: dict[str, dict[str, int]],
	source_details: dict[tuple[str, str], dict[str, int]] | None = None,
) -> None:
	"""Aggregate Family 6 Placements & Cohort A-D plus Family 7 Milestones in 4 queries."""
	has_plc = frappe.db.table_exists("CSKH Placement")
	if not has_plc:
		return
	has_lead = frappe.db.table_exists("CRM Lead")
	has_ms = frappe.db.table_exists("CSKH Milestone Event")
	need_lead_dim = _spec_needs_lead_join(spec)
	p_start_str = spec.period_start_dt.strftime("%Y-%m-%d %H:%M:%S")
	p_end_str = spec.period_end_dt_exclusive.strftime("%Y-%m-%d %H:%M:%S")
	d_from_str = spec.date_from.isoformat()
	d_to_str = spec.date_to.isoformat()
	as_of_d_str = spec.as_of_date.isoformat()

	lead_join = (
		"left join `tabCRM Lead` `l` on `l`.`name` = coalesce(`p`.`lead`, `wi`.`lead`)"
		if (has_lead and need_lead_dim)
		else ""
	)
	ms_join = (
		"left join `tabCSKH Milestone Event` `ms` on `ms`.`placement` = `p`.`name` and `ms`.`status` = 'effective'"
		if has_ms
		else ""
	)
	plc_bucket_from = "\n".join(
		p_s
		for p_s in (
			"`tabCSKH Placement` `p`",
			"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `p`.`work_item`",
			lead_join,
			ms_join,
		)
		if p_s
	)
	non_empty_chk = _sql_non_empty_dt("`p`.`expected_milestone_check_date`")
	bucket_expr, _ = (
		_sql_cohort_bucket_expr("p", "ms", as_of_iso=as_of_d_str)
		if has_ms
		else (
			f"""(case
				when coalesce(`p`.`has_effective_milestone`, 0) = 1 then 'A'
				when coalesce(`p`.`employment_status`, 'working') = 'resigned'
					and coalesce(`p`.`closure_type`, '') in ('resigned_before_milestone', 'transferred_factory') then 'B'
				when coalesce(`p`.`closure_type`, '') = 'resigned_unverified' then 'D'
				when {non_empty_chk}
					and `p`.`expected_milestone_check_date` <= %s then 'D'
				else 'C'
			end)""",
			[as_of_d_str],
		)
	)
	safe_as_of_lit = f"'{date.fromisoformat(as_of_d_str).isoformat()}'"
	inline_bucket = bucket_expr.replace("%s", safe_as_of_lit)
	sg_expr = _sql_cycle_source_expr("wi")
	wi_acq_col = _col("CSKH Work Item", "wi", "acquisition_channel", "''")
	sd_expr = f"coalesce(nullif(trim({wi_acq_col}), ''), {sg_expr})"

	# Query 6A: `new_placements_in_period` + `cohort:A/B/C/D` + `by_source` + `trend.placements`
	plc_owner_expr = "coalesce(`p`.`owner_at_placement`, '')"
	coh_clauses: list[str] = ["1=1", "`p`.`actual_start_date` >= %s and `p`.`actual_start_date` <= %s"]
	coh_params: list[object] = [d_from_str, d_to_str]
	_append_owner_scope_sql(coh_clauses, coh_params, plc_owner_expr, spec)
	_append_dimension_filters_sql(coh_clauses, coh_params, spec, has_plc_join=True)
	for r in (
		frappe.db.sql(
			f"""
			select {plc_owner_expr} as `staff_user`,
			       {sg_expr} as `sg`,
			       {sd_expr} as `sd`,
			       substr(`p`.`actual_start_date`, 1, 10) as `dk`,
			       count(*) as `total_cnt`,
			       sum(case when {inline_bucket} = 'A' then 1 else 0 end) as `a_cnt`,
			       sum(case when {inline_bucket} = 'B' then 1 else 0 end) as `b_cnt`,
			       sum(case when {inline_bucket} = 'C' then 1 else 0 end) as `c_cnt`,
			       sum(case when {inline_bucket} = 'D' then 1 else 0 end) as `d_cnt`
			from {plc_bucket_from}
			where {" and ".join(coh_clauses)}
			group by {plc_owner_expr}, {sg_expr}, {sd_expr}, substr(`p`.`actual_start_date`, 1, 10)
			""",
			tuple(coh_params),
			as_dict=True,
		)
		or []
	):
		u = str(r.get("staff_user") or "")
		t_cnt = cint(r["total_cnt"])
		a_cnt = cint(r["a_cnt"])
		_add_grouped_metric(counts, grouped_by_staff, extra_staff, spec, "new_placements_in_period", u, t_cnt)
		if u:
			grouped_by_staff["cohort:A"][u] += a_cnt
			grouped_by_staff["cohort:B"][u] += cint(r["b_cnt"])
			grouped_by_staff["cohort:C"][u] += cint(r["c_cnt"])
			grouped_by_staff["cohort:D"][u] += cint(r["d_cnt"])
		sg_key = str(r.get("sg") or "other")
		sd_key = str(r.get("sd") or sg_key)
		source_groups[sg_key]["placements"] += t_cnt
		source_groups[sg_key]["milestones_gt7d"] += a_cnt
		if source_details is not None:
			source_details[(sg_key, sd_key)]["placements"] += t_cnt
			source_details[(sg_key, sd_key)]["milestones_gt7d"] += a_cnt
		dk = str(r.get("dk") or "")[:10]
		if dk in trend_map:
			trend_map[dk]["placements"] += t_cnt

	# Query 6B: Point-in-time monitoring (`monitoring_milestone_now` + `verification_due_now` + `active_working_gt7d_now`)
	mon_owner_expr = "coalesce(nullif(`wi`.`assigned_to`, ''), nullif(`p`.`owner_at_placement`, ''), '')"
	mon_clauses: list[str] = [
		"1=1",
		f"(coalesce(`p`.`employment_status`, '') = 'working' or {inline_bucket} = 'D')",
	]
	mon_params: list[object] = []
	_append_owner_scope_sql(mon_clauses, mon_params, mon_owner_expr, spec)
	_append_dimension_filters_sql(mon_clauses, mon_params, spec, has_plc_join=True)
	for r in (
		frappe.db.sql(
			f"""
			select {mon_owner_expr} as `staff_user`,
			       sum(case when coalesce(`p`.`employment_status`, '') = 'working' and {inline_bucket} in ('C', 'D') then 1 else 0 end) as `mon_cnt`,
			       sum(case when {inline_bucket} = 'D' then 1 else 0 end) as `vdue_cnt`,
			       sum(case when coalesce(`p`.`employment_status`, '') = 'working' and {inline_bucket} = 'A' then 1 else 0 end) as `act_gt7d_cnt`
			from {plc_bucket_from}
			where {" and ".join(mon_clauses)}
			group by {mon_owner_expr}
			""",
			tuple(mon_params),
			as_dict=True,
		)
		or []
	):
		u = str(r.get("staff_user") or "")
		_add_grouped_metric(
			counts, grouped_by_staff, extra_staff, spec, "monitoring_milestone_now", u, cint(r["mon_cnt"])
		)
		_add_grouped_metric(
			counts, grouped_by_staff, extra_staff, spec, "verification_due_now", u, cint(r["vdue_cnt"])
		)
		counts["active_working_gt7d_now"] += cint(r["act_gt7d_cnt"])

	# Query 6C: `resigned_before_milestone_in_period`
	res_from = "\n".join(
		p_s
		for p_s in (
			"`tabCSKH Placement` `p`",
			"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = `p`.`work_item`",
			lead_join,
		)
		if p_s
	)
	res_clauses: list[str] = [
		"1=1",
		"coalesce(`p`.`closure_type`, '') = 'resigned_before_milestone'",
		"`p`.`resigned_date` >= %s and `p`.`resigned_date` <= %s",
	]
	res_params: list[object] = [d_from_str, d_to_str]
	_append_owner_scope_sql(res_clauses, res_params, plc_owner_expr, spec)
	_append_dimension_filters_sql(res_clauses, res_params, spec, has_plc_join=True)
	for r in (
		frappe.db.sql(
			f"""
			select {plc_owner_expr} as `staff_user`, count(*) as `cnt`
			from {res_from}
			where {" and ".join(res_clauses)}
			group by {plc_owner_expr}
			""",
			tuple(res_params),
			as_dict=True,
		)
		or []
	):
		_add_grouped_metric(
			counts,
			grouped_by_staff,
			extra_staff,
			spec,
			"resigned_before_milestone_in_period",
			str(r.get("staff_user") or ""),
			cint(r["cnt"]),
		)

	# Query 7: `milestones_confirmed_in_period` + `trend.milestones_gt7d`
	if has_ms:
		ms_from = "\n".join(
			p_s
			for p_s in (
				"`tabCSKH Milestone Event` `ms`",
				"inner join `tabCSKH Placement` `p` on `p`.`name` = `ms`.`placement`",
				"inner join `tabCSKH Work Item` `wi` on `wi`.`name` = coalesce(nullif(`ms`.`work_item`, ''), `p`.`work_item`)",
				lead_join,
			)
			if p_s
		)
		ms_attr = "coalesce(nullif(`ms`.`credited_owner`, ''), nullif(`p`.`owner_at_placement`, ''), '')"
		ms_clauses: list[str] = [
			"1=1",
			"`ms`.`status` = 'effective'",
			"`ms`.`confirmed_at` >= %s and `ms`.`confirmed_at` < %s",
		]
		ms_params: list[object] = [p_start_str, p_end_str]
		_append_owner_scope_sql(ms_clauses, ms_params, ms_attr, spec)
		_append_dimension_filters_sql(ms_clauses, ms_params, spec, has_plc_join=True)
		for r in (
			frappe.db.sql(
				f"""
				select {ms_attr} as `staff_user`,
				       substr(`ms`.`confirmed_at`, 1, 10) as `dk`,
				       count(*) as `cnt`
				from {ms_from}
				where {" and ".join(ms_clauses)}
				group by {ms_attr}, substr(`ms`.`confirmed_at`, 1, 10)
				""",
				tuple(ms_params),
				as_dict=True,
			)
			or []
		):
			u = str(r.get("staff_user") or "")
			cnt = cint(r["cnt"])
			_add_grouped_metric(
				counts, grouped_by_staff, extra_staff, spec, "milestones_confirmed_in_period", u, cnt
			)
			dk = str(r.get("dk") or "")[:10]
			if dk in trend_map:
				trend_map[dk]["milestones_gt7d"] += cnt


def get_cskh_overview(
	*,
	date_from: str | None = None,
	date_to: str | None = None,
	as_of: str | None = None,
	team: str | None = None,
	staff: str | None = None,
	cycle_source_group: str | None = None,
	cycle_source_detail: str | None = None,
	source_group: str | None = None,
	source_detail: str | None = None,
	initial_source_group: str | None = None,
	initial_source_detail: str | None = None,
	source: str | None = None,
	source_mode: str | None = None,
	campaign: str | None = None,
	referrer: str | None = None,
	receiving_unit: str | None = None,
	receiving_company: str | None = None,
	industrial_zone: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Per-CSKH Marketing Overview backed 100% by DB-pushed SQL aggregations (`Plan §9.2-§9.6`, `F-MKT-05`, `F-MKT-06`)."""
	spec = build_filter_spec(
		date_from=date_from,
		date_to=date_to,
		as_of=as_of,
		team=team,
		staff=staff,
		cycle_source_group=cycle_source_group,
		cycle_source_detail=cycle_source_detail,
		source_group=source_group,
		source_detail=source_detail,
		initial_source_group=initial_source_group,
		initial_source_detail=initial_source_detail,
		source=source,
		source_mode=source_mode,
		campaign=campaign,
		referrer=referrer,
		receiving_unit=receiving_unit,
		receiving_company=receiving_company,
		industrial_zone=industrial_zone,
		actor=actor,
	)

	card_keys = (
		"new_workers_in_period",
		"cycles_opened_in_period",
		"active_cycles_now",
		"uncontacted_active_cycles_now",
		"distinct_workers_contacted_in_period",
		"contact_logs_in_period",
		"connected_logs_in_period",
		"distinct_connected_workers_in_period",
		"tasks_due_in_period",
		"tasks_overdue_now",
		"tasks_completed_on_time_in_period",
		"interviews_created_in_period",
		"interviews_scheduled_in_period",
		"interviews_attended_passed_in_period",
		"interviews_attended_failed_in_period",
		"joining_appointments_in_period",
		"new_placements_in_period",
		"monitoring_milestone_now",
		"verification_due_now",
		"milestones_confirmed_in_period",
		"resigned_before_milestone_in_period",
		"active_working_gt7d_now",
		"ever_gt7d_historical",
		"cycle_conversion:total",
		"cycle_conversion:placed",
		"cycle_conversion:gt7d",
		"cycle_conversion:in_progress",
		"cycle_conversion:closed_without_gt7d",
	)
	counts: dict[str, int] = {k: 0 for k in card_keys}
	per_staff_metric_keys = (
		"active_cycles_now",
		"uncontacted_active_cycles_now",
		"tasks_overdue_now",
		"tasks_due_in_period",
		"cycles_opened_in_period",
		"distinct_workers_contacted_in_period",
		"contact_logs_in_period",
		"connected_logs_in_period",
		"interviews_scheduled_in_period",
		"interviews_attended_passed_in_period",
		"interviews_attended_failed_in_period",
		"joining_appointments_in_period",
		"new_placements_in_period",
		"monitoring_milestone_now",
		"verification_due_now",
		"milestones_confirmed_in_period",
		"resigned_before_milestone_in_period",
		"cohort:A",
		"cohort:B",
		"cohort:C",
		"cohort:D",
	)
	grouped_by_staff: dict[str, dict[str, int]] = {mk: defaultdict(int) for mk in per_staff_metric_keys}
	source_groups: dict[str, dict[str, int]] = defaultdict(
		lambda: {"cycles_opened": 0, "interviews_scheduled": 0, "placements": 0, "milestones_gt7d": 0}
	)
	source_details: dict[tuple[str, str], dict[str, int]] = defaultdict(
		lambda: {"cycles_opened": 0, "interviews_scheduled": 0, "placements": 0, "milestones_gt7d": 0}
	)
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

	staff_candidates: set[str] = set()
	if spec.allowed_users is None or len(spec.allowed_users) > 0:
		_collect_overview_care_cycle_metrics(
			spec, counts, grouped_by_staff, staff_candidates, source_groups, source_details
		)
		_collect_overview_contact_metrics(spec, counts, grouped_by_staff, staff_candidates, trend_map)
		_collect_overview_task_metrics(spec, counts, grouped_by_staff, staff_candidates)
		_collect_overview_appointment_metrics(
			spec, counts, grouped_by_staff, staff_candidates, source_groups, source_details
		)
		_collect_overview_placement_and_milestone_metrics(
			spec, counts, grouped_by_staff, staff_candidates, source_groups, trend_map, source_details
		)

	on_time_rate = _rate_metric(
		counts["tasks_completed_on_time_in_period"],
		counts["tasks_due_in_period"],
		is_finalized=True,
	)

	summary_cards = {
		"new_workers_in_period": _card_spec(
			"new_workers_in_period",
			"Hồ sơ mới tiếp nhận trong kỳ",
			counts["new_workers_in_period"],
			time_mode="in_period",
			unit="worker",
			attribution_rule="cycle_owner",
		),
		"cycles_opened_in_period": _card_spec(
			"cycles_opened_in_period",
			"Đợt chăm sóc mở trong kỳ",
			counts["cycles_opened_in_period"],
			time_mode="in_period",
			unit="care_cycle",
			attribution_rule="cycle_owner",
		),
		"active_cycles_now": _card_spec(
			"active_cycles_now",
			"Đợt chăm sóc đang mở hiện tại",
			counts["active_cycles_now"],
			time_mode="point_in_time",
			unit="care_cycle",
			attribution_rule="current_owner",
		),
		"uncontacted_active_cycles_now": _card_spec(
			"uncontacted_active_cycles_now",
			"Đợt đang mở chưa liên hệ",
			counts["uncontacted_active_cycles_now"],
			time_mode="point_in_time",
			unit="care_cycle",
			attribution_rule="current_owner",
		),
		"distinct_workers_contacted_in_period": _card_spec(
			"distinct_workers_contacted_in_period",
			"Số người được liên hệ trong kỳ",
			counts["distinct_workers_contacted_in_period"],
			time_mode="in_period",
			unit="worker",
			attribution_rule="performed_by",
		),
		"contact_logs_in_period": _card_spec(
			"contact_logs_in_period",
			"Tổng lượt liên hệ trong kỳ",
			counts["contact_logs_in_period"],
			time_mode="in_period",
			unit="contact_attempt",
			attribution_rule="performed_by",
		),
		"connected_logs_in_period": _card_spec(
			"connected_logs_in_period",
			"Lượt kết nối thành công trong kỳ",
			counts["connected_logs_in_period"],
			time_mode="in_period",
			unit="contact_attempt",
			attribution_rule="performed_by",
		),
		"distinct_connected_workers_in_period": _card_spec(
			"distinct_connected_workers_in_period",
			"Số người kết nối thành công trong kỳ",
			counts["distinct_connected_workers_in_period"],
			time_mode="in_period",
			unit="worker",
			attribution_rule="performed_by",
		),
		"tasks_due_in_period": _card_spec(
			"tasks_due_in_period",
			"Việc đến hạn trong kỳ",
			counts["tasks_due_in_period"],
			time_mode="in_period",
			unit="task",
			attribution_rule="task_owner",
		),
		"tasks_overdue_now": _card_spec(
			"tasks_overdue_now",
			"Việc đang quá hạn hiện tại",
			counts["tasks_overdue_now"],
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
			counts["interviews_created_in_period"],
			time_mode="in_period",
			unit="interview_appointment",
			attribution_rule="owner_user",
		),
		"interviews_scheduled_in_period": _card_spec(
			"interviews_scheduled_in_period",
			"Lịch hẹn phỏng vấn diễn ra trong kỳ",
			counts["interviews_scheduled_in_period"],
			time_mode="in_period",
			unit="interview_appointment",
			attribution_rule="owner_user",
		),
		"interviews_attended_passed_in_period": _card_spec(
			"interviews_attended_passed_in_period",
			"Phỏng vấn đạt trong kỳ",
			counts["interviews_attended_passed_in_period"],
			time_mode="in_period",
			unit="interview_appointment",
			attribution_rule="result_owner",
		),
		"interviews_attended_failed_in_period": _card_spec(
			"interviews_attended_failed_in_period",
			"Phỏng vấn trượt trong kỳ",
			counts["interviews_attended_failed_in_period"],
			time_mode="in_period",
			unit="interview_appointment",
			attribution_rule="result_owner",
		),
		"joining_appointments_in_period": _card_spec(
			"joining_appointments_in_period",
			"Lịch hẹn nhận việc dự kiến trong kỳ",
			counts["joining_appointments_in_period"],
			time_mode="in_period",
			unit="joining_appointment",
			attribution_rule="owner_user",
		),
		"new_placements_in_period": _card_spec(
			"new_placements_in_period",
			"Nhận việc thực tế mới trong kỳ",
			counts["new_placements_in_period"],
			time_mode="in_period",
			unit="placement",
			attribution_rule="owner_at_placement",
		),
		"monitoring_milestone_now": _card_spec(
			"monitoring_milestone_now",
			"Đang làm & đang theo dõi mốc >7 ngày",
			counts["monitoring_milestone_now"],
			time_mode="point_in_time",
			unit="placement",
			attribution_rule="current_owner",
		),
		"verification_due_now": _card_spec(
			"verification_due_now",
			"Đến hạn cần xác minh mốc >=8 ngày",
			counts["verification_due_now"],
			time_mode="point_in_time",
			unit="placement",
			attribution_rule="current_owner",
		),
		"milestones_confirmed_in_period": _card_spec(
			"milestones_confirmed_in_period",
			"Xác nhận đạt trên 7 ngày (>=8 ngày) trong kỳ",
			counts["milestones_confirmed_in_period"],
			time_mode="in_period",
			unit="milestone_event",
			attribution_rule="credited_owner",
		),
		"resigned_before_milestone_in_period": _card_spec(
			"resigned_before_milestone_in_period",
			"Đã nghỉ trước mốc >7 ngày (có thể chăm sóc lại)",
			counts["resigned_before_milestone_in_period"],
			time_mode="in_period",
			unit="placement",
			attribution_rule="owner_at_placement",
		),
		"active_working_gt7d_now": _card_spec(
			"active_working_gt7d_now",
			"Đang làm & đã đạt >=8 ngày hiện tại",
			counts["active_working_gt7d_now"],
			time_mode="point_in_time",
			unit="placement",
			attribution_rule="current_owner",
		),
		"ever_gt7d_historical": _card_spec(
			"ever_gt7d_historical",
			"Lũy kế các đợt đã đạt >=8 ngày",
			counts["ever_gt7d_historical"],
			time_mode="point_in_time",
			unit="care_cycle",
			attribution_rule="historical",
		),
	}

	total_opened = counts["cycle_conversion:total"]
	placed_cnt = counts["cycle_conversion:placed"]
	gt7d_cnt = counts["cycle_conversion:gt7d"]
	in_prog_cnt = counts["cycle_conversion:in_progress"]
	closed_no_gt7d_cnt = counts["cycle_conversion:closed_without_gt7d"]

	cycle_conversion = {
		"total_cycles_opened": total_opened,
		"placed_count": placed_cnt,
		"cycles_reached_gt7d": gt7d_cnt,
		"still_in_progress_cycles": in_prog_cnt,
		"closed_without_gt7d_cycles": closed_no_gt7d_cnt,
		"cycle_to_placement_rate": _rate_metric(placed_cnt, total_opened, is_finalized=(in_prog_cnt == 0)),
		"conversion_rate": _rate_metric(gt7d_cnt, total_opened, is_finalized=(in_prog_cnt == 0)),
	}

	if spec.staff and _user_in_scope(spec.staff, spec):
		staff_candidates.add(spec.staff)

	bod_anon = bool(not spec.allow_pii or spec.role_profile == "bod")
	user_names = {} if bod_anon else _load_user_full_names(staff_candidates)
	per_cskh_rows: list[dict[str, object]] = []
	for u in sorted(staff_candidates):
		u_opened = grouped_by_staff["cycles_opened_in_period"].get(u, 0)
		u_plc = grouped_by_staff["new_placements_in_period"].get(u, 0)
		u_ms = grouped_by_staff["milestones_confirmed_in_period"].get(u, 0)
		u_coh_a = grouped_by_staff["cohort:A"].get(u, 0)
		u_coh_b = grouped_by_staff["cohort:B"].get(u, 0)
		u_coh_c = grouped_by_staff["cohort:C"].get(u, 0)
		u_coh_d = grouped_by_staff["cohort:D"].get(u, 0)
		if bod_anon:
			pub_staff, pub_name = bod_anonymizer.anonymize_staff_identity(u)
		else:
			pub_staff, pub_name = u, user_names.get(u, u)
		per_cskh_rows.append(
			{
				"staff": pub_staff,
				"staff_user": pub_staff,
				"staff_name": pub_name,
				"is_anonymized": bod_anon,
				"active_cycles_now": grouped_by_staff["active_cycles_now"].get(u, 0),
				"uncontacted_active_cycles_now": grouped_by_staff["uncontacted_active_cycles_now"].get(u, 0),
				"distinct_workers_contacted_in_period": grouped_by_staff[
					"distinct_workers_contacted_in_period"
				].get(u, 0),
				"tasks_overdue_now": grouped_by_staff["tasks_overdue_now"].get(u, 0),
				"tasks_due_in_period": grouped_by_staff["tasks_due_in_period"].get(u, 0),
				"cycles_opened_in_period": u_opened,
				"contact_logs_in_period": grouped_by_staff["contact_logs_in_period"].get(u, 0),
				"connected_logs_in_period": grouped_by_staff["connected_logs_in_period"].get(u, 0),
				"interviews_scheduled_in_period": grouped_by_staff["interviews_scheduled_in_period"].get(
					u, 0
				),
				"interviews_attended_passed_in_period": grouped_by_staff[
					"interviews_attended_passed_in_period"
				].get(u, 0),
				"interviews_attended_failed_in_period": grouped_by_staff[
					"interviews_attended_failed_in_period"
				].get(u, 0),
				"joining_appointments_in_period": grouped_by_staff["joining_appointments_in_period"].get(
					u, 0
				),
				"new_placements_in_period": u_plc,
				"monitoring_milestone_now": grouped_by_staff["monitoring_milestone_now"].get(u, 0),
				"verification_due_now": grouped_by_staff["verification_due_now"].get(u, 0),
				"milestones_confirmed_in_period": u_ms,
				"resigned_before_milestone_in_period": grouped_by_staff[
					"resigned_before_milestone_in_period"
				].get(u, 0),
				"cohort_n": u_coh_a + u_coh_b + u_coh_c + u_coh_d,
				"cohort_a": u_coh_a,
				"cohort_b": u_coh_b,
				"cohort_c": u_coh_c,
				"cohort_d": u_coh_d,
				"cohort_pass_rate_among_concluded": _rate_metric(
					u_coh_a, u_coh_a + u_coh_b, is_finalized=True
				),
				"cohort_full_retention_rate": _rate_metric(
					u_coh_a, u_plc, is_finalized=(u_plc > 0 and u_coh_c == 0 and u_coh_d == 0)
				),
			}
		)
	if bod_anon:
		per_cskh_rows.sort(key=lambda row: str(row.get("staff") or ""))

	by_source_rows = [
		{
			"source_group": sg,
			"label_vi": SOURCE_GROUP_LABELS_VI.get(sg, sg),
			**vals,
			"cycle_to_placement_rate": _rate_metric(vals["placements"], vals["cycles_opened"]),
		}
		for sg, vals in sorted(source_groups.items())
	]
	by_source_detail_rows = [
		{
			"source_group": sg,
			"source_group_label_vi": SOURCE_GROUP_LABELS_VI.get(sg, sg),
			"source_detail": sd,
			**vals,
			"cycle_to_placement_rate": _rate_metric(vals["placements"], vals["cycles_opened"]),
		}
		for (sg, sd), vals in sorted(source_details.items(), key=lambda kv: (kv[0][0], kv[0][1].casefold()))
	]

	funnel_steps = [
		{"step": "cycles_opened", "label_vi": "Đợt chăm sóc mở trong kỳ", "count": total_opened},
		{
			"step": "connected_workers",
			"label_vi": "Người kết nối thành công",
			"count": counts["distinct_connected_workers_in_period"],
		},
		{
			"step": "interviews_passed",
			"label_vi": "Phỏng vấn đạt",
			"count": counts["interviews_attended_passed_in_period"],
		},
		{
			"step": "joining_appointments",
			"label_vi": "Lịch hẹn nhận việc dự kiến",
			"count": counts["joining_appointments_in_period"],
		},
		{
			"step": "actual_placements",
			"label_vi": "Nhận việc thực tế",
			"count": counts["new_placements_in_period"],
		},
		{
			"step": "milestones_gt7d",
			"label_vi": "Đạt trên 7 ngày (>= 8 ngày)",
			"count": counts["milestones_confirmed_in_period"],
		},
	]

	daily_activity_trend = [{"date": k, **v} for k, v in sorted(trend_map.items())]
	filter_options = _query_filter_options_sql(spec, staff_candidates)

	preview_plans = {
		k: _build_metric_sql_plan(k, spec)
		for k in (
			"interviews_scheduled_in_period",
			"verification_due_now",
			"monitoring_milestone_now",
			"contact_logs_in_period",
		)
	}
	upcoming_interviews = _query_plan_page(
		preview_plans["interviews_scheduled_in_period"], spec, limit=12, offset=0
	)
	mon_due_raw = _query_plan_raw_rows(preview_plans["verification_due_now"], limit=10, offset=0)
	mon_act_raw = _query_plan_raw_rows(preview_plans["monitoring_milestone_now"], limit=10, offset=0)
	seen_mon_wi: set[str] = set()
	workday_monitoring_list: list[dict[str, object]] = []
	for raw_mr in [*mon_due_raw, *mon_act_raw]:
		wi_k = str(raw_mr.get("wi_name") or "")
		if wi_k and wi_k not in seen_mon_wi:
			seen_mon_wi.add(wi_k)
			workday_monitoring_list.append(
				_serialize_joined_sql_row(raw_mr, spec, row_index=len(workday_monitoring_list) + 1)
			)
			if len(workday_monitoring_list) >= 12:
				break
	recent_contact_logs = _query_plan_page(preview_plans["contact_logs_in_period"], spec, limit=12, offset=0)

	return {
		"filter_echo": _filter_echo(spec),
		"filter_options": filter_options,
		"actor_scope": spec.role_profile,
		"allow_pii": spec.allow_pii,
		"pii_redacted": not spec.allow_pii,
		"as_of": spec.as_of_dt.isoformat(sep=" "),
		"summary_cards": summary_cards,
		"cycle_conversion": cycle_conversion,
		"per_cskh_rows": per_cskh_rows,
		"by_source_rows": by_source_rows,
		"by_source_detail_rows": by_source_detail_rows,
		"funnel_steps": funnel_steps,
		"daily_activity_trend": daily_activity_trend,
		"upcoming_interviews": upcoming_interviews,
		"workday_monitoring_list": workday_monitoring_list,
		"recent_contact_logs": recent_contact_logs,
	}


def get_placement_cohort_report(
	*,
	date_from: str | None = None,
	date_to: str | None = None,
	as_of: str | None = None,
	team: str | None = None,
	staff: str | None = None,
	cycle_source_group: str | None = None,
	cycle_source_detail: str | None = None,
	source_group: str | None = None,
	source_detail: str | None = None,
	initial_source_group: str | None = None,
	initial_source_detail: str | None = None,
	source: str | None = None,
	source_mode: str | None = None,
	campaign: str | None = None,
	referrer: str | None = None,
	receiving_unit: str | None = None,
	receiving_company: str | None = None,
	industrial_zone: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Placement Retention Cohort `N = A + B + C + D` attributed uniformly to `owner_at_placement` in SQL (`Plan §9.4B`, `NT16`, `NT17`, `F-MKT-06`)."""
	spec = build_filter_spec(
		date_from=date_from,
		date_to=date_to,
		as_of=as_of,
		team=team,
		staff=staff,
		cycle_source_group=cycle_source_group,
		cycle_source_detail=cycle_source_detail,
		source_group=source_group,
		source_detail=source_detail,
		initial_source_group=initial_source_group,
		initial_source_detail=initial_source_detail,
		source=source,
		source_mode=source_mode,
		campaign=campaign,
		referrer=referrer,
		receiving_unit=receiving_unit,
		receiving_company=receiving_company,
		industrial_zone=industrial_zone,
		actor=actor,
	)

	plan_n = _build_metric_sql_plan("cohort:N", spec)
	grouped_rows: list[dict[str, object]] = []
	if plan_n.available:
		grouped_rows = (
			frappe.db.sql(
				f"""
				select {plan_n.attributed_user_expr} as `owner_u`,
				       count(*) as `n_cnt`,
				       sum(case when {plan_n.cohort_bucket_expr} = 'A' then 1 else 0 end) as `a_cnt`,
				       sum(case when {plan_n.cohort_bucket_expr} = 'B' then 1 else 0 end) as `b_cnt`,
				       sum(case when {plan_n.cohort_bucket_expr} = 'C' then 1 else 0 end) as `c_cnt`,
				       sum(case when {plan_n.cohort_bucket_expr} = 'D' then 1 else 0 end) as `d_cnt`
				from {plan_n.from_sql}
				where {plan_n.where_sql}
				group by {plan_n.attributed_user_expr}
				order by `owner_u` asc
				""",
				tuple(plan_n.params),
				as_dict=True,
			)
			or []
		)

	by_owner: dict[str, dict[str, int]] = {}
	for gr in grouped_rows:
		ou = str(gr.get("owner_u") or "")
		if not ou:
			continue
		by_owner[ou] = {
			"N": cint(gr["n_cnt"]),
			"A": cint(gr["a_cnt"]),
			"B": cint(gr["b_cnt"]),
			"C": cint(gr["c_cnt"]),
			"D": cint(gr["d_cnt"]),
		}
	if spec.staff and _user_in_scope(spec.staff, spec) and spec.staff not in by_owner:
		by_owner[spec.staff] = {"N": 0, "A": 0, "B": 0, "C": 0, "D": 0}

	n_cnt = sum(v["N"] for v in by_owner.values())
	a_cnt = sum(v["A"] for v in by_owner.values())
	b_cnt = sum(v["B"] for v in by_owner.values())
	c_cnt = sum(v["C"] for v in by_owner.values())
	d_cnt = sum(v["D"] for v in by_owner.values())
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

	bod_anon = bool(not spec.allow_pii or spec.role_profile == "bod")
	user_names = {} if bod_anon else _load_user_full_names(by_owner.keys())
	per_cskh_cohort_rows: list[dict[str, object]] = []
	for u in sorted(by_owner):
		vals = by_owner[u]
		un, ua, ub, uc, ud = vals["N"], vals["A"], vals["B"], vals["C"], vals["D"]
		u_conc = ua + ub
		u_fin = bool(un > 0 and uc == 0 and ud == 0)
		if bod_anon:
			pub_staff, pub_name = bod_anonymizer.anonymize_staff_identity(u)
		else:
			pub_staff, pub_name = u, user_names.get(u, u)
		per_cskh_cohort_rows.append(
			{
				"owner_at_placement": pub_staff,
				"staff_user": pub_staff,
				"staff_name": pub_name,
				"is_anonymized": bod_anon,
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
	if bod_anon:
		per_cskh_cohort_rows.sort(key=lambda row: str(row.get("owner_at_placement") or ""))

	return {
		"filter_echo": _filter_echo(spec),
		"actor_scope": spec.role_profile,
		"allow_pii": spec.allow_pii,
		"pii_redacted": not spec.allow_pii,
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


def get_marketing_drilldown(
	*,
	metric_key: str,
	staff_row: str | None = None,
	page: int = 1,
	page_size: int = 20,
	search: str | None = None,
	date_from: str | None = None,
	date_to: str | None = None,
	as_of: str | None = None,
	team: str | None = None,
	staff: str | None = None,
	cycle_source_group: str | None = None,
	cycle_source_detail: str | None = None,
	source_group: str | None = None,
	source_detail: str | None = None,
	initial_source_group: str | None = None,
	initial_source_detail: str | None = None,
	source: str | None = None,
	source_mode: str | None = None,
	campaign: str | None = None,
	referrer: str | None = None,
	receiving_unit: str | None = None,
	receiving_company: str | None = None,
	industrial_zone: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Server-paginated constituent drilldown matching 1:1 with Overview & Cohort SQL (`F-MKT-05`, `NT17`, `NT18`)."""
	mkey = (parse_optional_str(metric_key, "Tham số metric_key không hợp lệ.") or "").strip()
	if not mkey:
		raise InvalidRequest("Tham số metric_key là bắt buộc.")
	resolved_key = _resolve_metric_key(mkey)
	page_num, limit, offset = parse_pagination(page, page_size)
	staff_row_val = parse_optional_str(staff_row, "Tham số staff_row không hợp lệ.")

	spec = build_filter_spec(
		date_from=date_from,
		date_to=date_to,
		as_of=as_of,
		team=team,
		staff=staff,
		cycle_source_group=cycle_source_group,
		cycle_source_detail=cycle_source_detail,
		source_group=source_group,
		source_detail=source_detail,
		initial_source_group=initial_source_group,
		initial_source_detail=initial_source_detail,
		source=source,
		source_mode=source_mode,
		campaign=campaign,
		referrer=referrer,
		receiving_unit=receiving_unit,
		receiving_company=receiving_company,
		industrial_zone=industrial_zone,
		actor=actor,
	)

	staff_row_users, staff_row_display = _resolve_staff_row_filter(spec, staff_row_val)
	plan = _build_metric_sql_plan(resolved_key, spec, staff_override=staff_row_users, search=search)
	total = _count_plan(plan)
	paged_items = _query_plan_page(plan, spec, limit=limit, offset=offset) if total > 0 else []

	return {
		"metric_key": mkey,
		"resolved_metric_key": resolved_key,
		"staff_row": staff_row_display,
		"filter_echo": _filter_echo(spec),
		"actor_scope": spec.role_profile,
		"allow_pii": spec.allow_pii,
		"pii_redacted": not spec.allow_pii,
		"total": total,
		"page": page_num,
		"page_size": limit,
		"has_more": (offset + len(paged_items)) < total,
		"items": paged_items,
	}


def _build_xlsx_bytes_streaming(
	sheet_specs: Iterable[tuple[str, list[str], Iterable[list[list[object]]]]],
) -> tuple[bytes, int, int]:
	"""Stream batches of rows into `openpyxl.Workbook(write_only=True)` without full-table memory buffering (`F-MKT-05`, `NT19`)."""
	import openpyxl
	from openpyxl.cell import WriteOnlyCell

	wb = openpyxl.Workbook(write_only=True)
	primary_sheet_rows = 0
	batches_processed = 0

	for sheet_idx, (sheet_title, headers, row_batches) in enumerate(sheet_specs):
		ws = wb.create_sheet(title=str(sheet_title or "Du_Lieu")[:31])
		header_cells = []
		for h in headers:
			c = WriteOnlyCell(ws, value=neutralize_spreadsheet_text(h))
			c.data_type = "s"
			header_cells.append(c)
		ws.append(header_cells)

		for batch in row_batches:
			if not batch:
				continue
			batches_processed += 1
			for row in batch:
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
				if sheet_idx == 0:
					primary_sheet_rows += 1

	buf = io.BytesIO()
	wb.save(buf)
	return buf.getvalue(), primary_sheet_rows, batches_processed


def _save_private_export_xlsx(file_name: str, content: bytes) -> tuple[str, str]:
	"""Persist private `.xlsx` via Frappe `File.insert()` with `owner='Administrator'` so File lists never leak across staff."""
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"is_private": 1,
			"content": content,
			"owner": "Administrator",
		}
	)
	file_doc.insert(ignore_permissions=True)
	if frappe.db.has_column("File", "owner"):
		frappe.db.set_value("File", file_doc.name, "owner", "Administrator", update_modified=False)
	return str(file_doc.name), str(getattr(file_doc, "file_url", None) or f"/private/files/{file_name}")


MARKETING_EXPORT_REPORT_TYPES = frozenset(
	(
		"marketing_cskh_overview",
		"marketing_placement_cohort",
		"marketing_drilldown",
	)
)
MARKETING_EXPORT_FORMAT = "xlsx"
BOD_MARKETING_EXPORT_POLICY_VERSION = 2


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
	cycle_source_detail: str | None = None,
	source_group: str | None = None,
	source_detail: str | None = None,
	initial_source_group: str | None = None,
	initial_source_detail: str | None = None,
	source: str | None = None,
	source_mode: str | None = None,
	campaign: str | None = None,
	referrer: str | None = None,
	receiving_unit: str | None = None,
	receiving_company: str | None = None,
	industrial_zone: str | None = None,
	batch_size: int | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Export `.xlsx` in bounded DB batches from the shared SQL filter/RBAC/formula engine (`Plan §8`, `NT19`, `F-MKT-05`)."""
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
		cycle_source_detail=cycle_source_detail,
		source_group=source_group,
		source_detail=source_detail,
		initial_source_group=initial_source_group,
		initial_source_detail=initial_source_detail,
		source=source,
		source_mode=source_mode,
		campaign=campaign,
		referrer=referrer,
		receiving_unit=receiving_unit,
		receiving_company=receiving_company,
		industrial_zone=industrial_zone,
		actor=actor,
	)

	eff_batch_sz = max(1, int(batch_size or EXPORT_DB_BATCH_SIZE))
	sheet_specs: list[tuple[str, list[str], Iterable[list[list[object]]]]] = []
	includes_pii = 0
	report_type_val = "marketing_cskh_overview"
	bod_export_anon = bool(not spec.allow_pii or spec.role_profile == "bod")
	staff_filter_arg = spec.staff_display if bod_export_anon else spec.staff
	team_filter_arg = spec.team_display if bod_export_anon else spec.team
	staff_row_display: str | None = None

	if target == "overview_per_cskh":
		ov = get_cskh_overview(
			date_from=spec.date_from.isoformat(),
			date_to=spec.date_to.isoformat(),
			as_of=spec.as_of_dt.isoformat(sep=" "),
			team=team_filter_arg,
			staff=staff_filter_arg,
			cycle_source_group=spec.cycle_source_group,
			cycle_source_detail=spec.cycle_source_detail,
			initial_source_group=spec.initial_source_group,
			initial_source_detail=spec.initial_source_detail,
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
		ov_rows = [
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
		sheet_specs.append(
			(
				"Tong_Quan_CSKH",
				headers,
				(ov_rows[i : i + eff_batch_sz] for i in range(0, len(ov_rows), eff_batch_sz)),
			)
		)
		src_headers = [
			"Cấp tổng hợp",
			"Nhóm nguồn đợt",
			"Tên nguồn hiển thị",
			"Tên nguồn chi tiết",
			"Đợt mở trong kỳ",
			"Hẹn phỏng vấn",
			"Nhận việc thực tế",
			"Đạt >=8 ngày",
			"Tỷ lệ nhận việc/đợt",
		]
		src_group_rows = [
			[
				"Nhóm nguồn",
				s["source_group"],
				s.get("label_vi") or SOURCE_GROUP_LABELS_VI.get(s["source_group"], s["source_group"]),
				"Tổng nhóm",
				s["cycles_opened"],
				s.get("interviews_scheduled", 0),
				s["placements"],
				s["milestones_gt7d"],
				s["cycle_to_placement_rate"]["display_vi"],
			]
			for s in ov["by_source_rows"]  # type: ignore[index]
		]
		src_detail_rows = [
			[
				"Nguồn chi tiết",
				d["source_group"],
				d.get("source_group_label_vi")
				or SOURCE_GROUP_LABELS_VI.get(d["source_group"], d["source_group"]),
				d["source_detail"],
				d["cycles_opened"],
				d.get("interviews_scheduled", 0),
				d["placements"],
				d["milestones_gt7d"],
				d["cycle_to_placement_rate"]["display_vi"],
			]
			for d in ov["by_source_detail_rows"]  # type: ignore[index]
		]
		src_rows = [*src_group_rows, *src_detail_rows]
		sheet_specs.append(
			(
				"Theo_Nguon",
				src_headers,
				(src_rows[i : i + eff_batch_sz] for i in range(0, len(src_rows), eff_batch_sz)),
			)
		)

	elif target == "placement_cohort":
		report_type_val = "marketing_placement_cohort"
		coh = get_placement_cohort_report(
			date_from=spec.date_from.isoformat(),
			date_to=spec.date_to.isoformat(),
			as_of=spec.as_of_dt.isoformat(sep=" "),
			team=team_filter_arg,
			staff=staff_filter_arg,
			cycle_source_group=spec.cycle_source_group,
			cycle_source_detail=spec.cycle_source_detail,
			initial_source_group=spec.initial_source_group,
			initial_source_detail=spec.initial_source_detail,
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
		coh_rows = [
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
		sheet_specs.append(
			(
				"Cohort_Giu_Chan_7Ngay",
				headers,
				(coh_rows[i : i + eff_batch_sz] for i in range(0, len(coh_rows), eff_batch_sz)),
			)
		)

	else:
		report_type_val = "marketing_drilldown"
		mkey = (parse_optional_str(metric_key, "Tham số metric_key không hợp lệ.") or "").strip()
		if not mkey:
			raise InvalidRequest("Xuất chi tiết (drilldown) bắt buộc truyền tham số metric_key.")
		resolved_key = _resolve_metric_key(mkey)
		staff_row_val = parse_optional_str(staff_row, "Tham số staff_row không hợp lệ.")
		staff_row_users, staff_row_display = _resolve_staff_row_filter(spec, staff_row_val)
		plan = _build_metric_sql_plan(resolved_key, spec, staff_override=staff_row_users, search=search)
		includes_pii = 1 if spec.allow_pii else 0
		headers = [
			"Mã hồ sơ cố định",
			"Mã đợt chăm sóc",
			"Đợt thứ",
			"Họ tên người lao động",
			"Số điện thoại",
			"Nguồn gốc ban đầu",
			"Nguồn đợt hiện tại",
			"Nhãn nguồn đợt (Hiển thị)",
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

		def _stream_drilldown_batches() -> Iterator[list[list[object]]]:
			for item_chunk in _iter_plan_batches(plan, spec, batch_size=eff_batch_sz):
				yield [
					[
						item["worker_code"] or "",
						item["work_item"] or "",
						item["cycle_number"],
						item["worker_name"] or "",
						item["primary_phone"] or "",
						item["initial_source_group"],
						item["cycle_source_group"],
						(
							f"{item['cycle_source_label_vi']} ({item['cycle_source_detail']})"
							if item.get("cycle_source_detail")
							and item["cycle_source_detail"]
							not in (item["cycle_source_group"], item["cycle_source_label_vi"])
							else item.get("cycle_source_label_vi") or item["cycle_source_group"]
						),
						item["referrer"] or "",
						item["receiving_company"],
						item["industrial_zone"],
						item["current_owner"] or "",
						item["owner_at_placement"] or "",
						item["actual_start_date"] or "",
						item["confirmed_workdays"],
						item["milestone_achieved"],
						item["cohort_bucket"] or "",
					]
					for item in item_chunk
				]

		sheet_specs.append(("Danh_Sach_Chi_Tiet", headers, _stream_drilldown_batches()))

	xlsx_bytes, total_rows, batches_processed = _build_xlsx_bytes_streaming(sheet_specs)
	now_ts = now_datetime()
	fname = f"cskh-marketing-{target}-{now_ts.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}.xlsx"
	file_doc_id, file_url = _save_private_export_xlsx(fname, xlsx_bytes)

	scope_type = (
		"employee"
		if (spec.staff_display or spec.staff)
		else ("team" if spec.team or spec.role_profile == "team" else "company")
	)
	is_bod_export = bool(spec.role_profile == "bod" or not spec.allow_pii)
	filter_payload: dict[str, object] = {
		**_filter_echo(spec),
		"export_target": target,
		"metric_key": metric_key,
		"staff_row": staff_row_display,
		"search": search,
		"batch_size": eff_batch_sz,
		"batches_processed": batches_processed,
		"actor_role_profile": spec.role_profile,
		"allow_pii": spec.allow_pii,
		"sha256": hashlib.sha256(xlsx_bytes).hexdigest(),
	}
	if is_bod_export:
		filter_payload["bod_staff_anonymized"] = True
		filter_payload["bod_export_policy_version"] = BOD_MARKETING_EXPORT_POLICY_VERSION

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
				"scope_id": staff_filter_arg or team_filter_arg or "",
				"campaign_filter": spec.campaign or "",
				"metric_code": metric_key or target,
				"export_format": MARKETING_EXPORT_FORMAT,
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
		if file_doc_id and frappe.db.exists("File", file_doc_id):
			bind_vals: dict[str, object] = {}
			if frappe.db.has_column("File", "attached_to_doctype"):
				bind_vals["attached_to_doctype"] = "CSKH Export Job"
			if frappe.db.has_column("File", "attached_to_name"):
				bind_vals["attached_to_name"] = str(job_doc.name)
			if bind_vals:
				frappe.db.set_value("File", file_doc_id, bind_vals, update_modified=False)

	return {
		"job_id": str(job_doc.name),
		"export_format": "xlsx",
		"file_name": fname,
		"row_count": total_rows,
		"batch_size": eff_batch_sz,
		"batches_processed": batches_processed,
		"includes_pii": bool(includes_pii),
		"download_url": f"/api/method/crm_cskh.api.marketing_crm.download_marketing_export?job_id={job_doc.name}",
		"xlsx_bytes_for_internal_use": xlsx_bytes,
	}


def _coerce_non_empty_bytes(raw: object) -> bytes | None:
	"""Normalize non-empty file payload (`bytes`/`str`) to `bytes`; treat `b""` and `""` as absent."""
	if raw is None:
		return None
	if isinstance(raw, (bytes, bytearray, memoryview)):
		data = bytes(raw)
		return data if len(data) > 0 else None
	if isinstance(raw, str):
		return raw.encode("utf-8") if len(raw) > 0 else None
	return None


def _read_regular_file_under_private_root(candidate_path: str | None) -> bytes | None:
	"""Read non-empty bytes only if `candidate_path` resolves strictly inside site `private/files`."""
	if not candidate_path or not hasattr(frappe, "get_site_path"):
		return None
	try:
		private_root = os.path.realpath(frappe.get_site_path("private", "files"))
	except Exception:
		return None
	raw_candidate = str(candidate_path)
	if os.path.islink(raw_candidate):
		return None
	real_target = os.path.realpath(raw_candidate)
	try:
		inside_private = os.path.commonpath([private_root, real_target]) == private_root
	except ValueError:
		return None
	if not inside_private or real_target == private_root or not os.path.isfile(real_target):
		return None
	with open(real_target, "rb") as fh:
		return _coerce_non_empty_bytes(fh.read())


def _read_private_file_url(file_url: object) -> bytes | None:
	"""Resolve a `/private/files/...` URL safely inside the active site's private storage."""
	if not file_url or not hasattr(frappe, "get_site_path"):
		return None
	url_str = str(file_url).strip().split("?", 1)[0]
	if not url_str or "\\" in url_str:
		return None
	parts = [p for p in url_str.lstrip("/").split("/") if p]
	if len(parts) < 3 or parts[0] != "private" or parts[1] != "files" or ".." in parts:
		return None
	try:
		candidate_path = frappe.get_site_path(*parts)
	except Exception:
		return None
	return _read_regular_file_under_private_root(candidate_path)


def _parse_export_filter_payload(raw: object) -> dict[str, object]:
	if isinstance(raw, dict):
		return raw
	if not raw or not isinstance(raw, str):
		return {}
	try:
		parsed = json.loads(raw)
	except (TypeError, ValueError):
		return {}
	return parsed if isinstance(parsed, dict) else {}


def _verify_export_file_ownership_and_binding(
	fdoc,
	job: dict[str, object],
	*,
	require_strict_binding: bool,
) -> None:
	"""Verify `File` privacy, ownership, URL consistency, and `CSKH Export Job` attachment binding (`R1`)."""
	if getattr(fdoc, "is_private", None) is not None and not cint(fdoc.get("is_private")):
		raise Forbidden("Tệp xuất Excel bắt buộc phải ở chế độ riêng tư.")

	req_by = str(job.get("requested_by") or "").strip()
	job_name = str(job.get("name") or "").strip()

	file_owner = str(getattr(fdoc, "owner", None) or "").strip()
	if require_strict_binding:
		if frappe.db.has_column("File", "owner") and file_owner != "Administrator":
			raise Forbidden("Tệp xuất Excel không thuộc quyền sở hữu hệ thống hợp lệ.")
	elif file_owner and file_owner not in ("Administrator", req_by):
		raise Forbidden("Tệp xuất Excel không thuộc quyền sở hữu hợp lệ của phiên xuất.")

	att_dt = str(getattr(fdoc, "attached_to_doctype", None) or "").strip()
	att_dn = str(getattr(fdoc, "attached_to_name", None) or "").strip()
	if att_dt or att_dn:
		if att_dt != "CSKH Export Job" or att_dn != job_name:
			raise Forbidden("Tệp xuất Excel không gắn với đúng bản ghi tiến trình xuất báo cáo.")
	elif (
		require_strict_binding
		and frappe.db.has_column("File", "attached_to_doctype")
		and frappe.db.has_column("File", "attached_to_name")
	):
		raise Forbidden("Tệp xuất Excel thiếu liên kết sở hữu hợp lệ với tiến trình xuất báo cáo.")

	job_url = str(job.get("file_url") or "").strip()
	fdoc_url = str(getattr(fdoc, "file_url", None) or "").strip()
	if job_url and fdoc_url and job_url != fdoc_url:
		raise Forbidden("Đường dẫn tệp xuất Excel không khớp với tiến trình yêu cầu.")


def _load_persisted_export_xlsx_bytes(
	job: dict[str, object],
	*,
	default_file_name: str,
	require_strict_binding: bool = False,
	expected_sha256: str | None = None,
) -> tuple[str, bytes]:
	"""Load non-empty `.xlsx` bytes via Frappe `File.get_content()` or site-private storage."""
	file_name = default_file_name
	content: bytes | None = None
	url_candidates: list[str] = []

	has_file_doc = bool(job.get("file_doc") and frappe.db.exists("File", job["file_doc"]))
	if require_strict_binding and not has_file_doc:
		raise Forbidden("Tệp xuất Excel thiếu bản ghi File hợp lệ để xác minh quyền sở hữu.")

	if has_file_doc:
		fdoc = frappe.get_doc("File", job["file_doc"])
		_verify_export_file_ownership_and_binding(fdoc, job, require_strict_binding=require_strict_binding)
		file_name = str(getattr(fdoc, "file_name", None) or file_name)

		if hasattr(fdoc, "get_content"):
			try:
				content = _coerce_non_empty_bytes(fdoc.get_content())
			except (FileNotFoundError, OSError):
				content = None
			except Exception as exc:
				# Persisted rows mocked or missing on default disk path should still try `file_url` private storage.
				does_not_exist = getattr(frappe, "DoesNotExistError", ())
				validation_err = getattr(frappe, "ValidationError", ())
				if does_not_exist and isinstance(exc, does_not_exist):
					content = None
				elif validation_err and isinstance(exc, validation_err) and "not found" in str(exc).lower():
					content = None
				else:
					raise

		if content is None:
			content = _coerce_non_empty_bytes(getattr(fdoc, "content", None))

		if content is None and hasattr(fdoc, "get_full_path"):
			try:
				full_path = fdoc.get_full_path()
			except Exception:
				full_path = None
			content = _read_regular_file_under_private_root(full_path)

		fdoc_url = getattr(fdoc, "file_url", None)
		if fdoc_url:
			url_candidates.append(str(fdoc_url))

	if job.get("file_url"):
		url_candidates.append(str(job["file_url"]))

	if content is None:
		for candidate_url in url_candidates:
			content = _read_private_file_url(candidate_url)
			if content is not None:
				break

	if content is None:
		raise NotFound("Không tìm thấy dữ liệu tệp xuất trên máy chủ.")
	if not str(file_name).lower().endswith(".xlsx"):
		raise Forbidden("Tệp xuất không đúng định dạng Excel (.xlsx).")
	if not content.startswith(b"PK\x03\x04"):
		raise Forbidden("Nội dung tệp xuất không phải tệp Excel (.xlsx) hợp lệ.")
	if expected_sha256 and hashlib.sha256(content).hexdigest() != expected_sha256:
		raise Forbidden("Mã kiểm tra toàn vẹn (SHA-256) của tệp xuất Excel không khớp.")
	return file_name, content


def download_marketing_export(*, job_id: str, actor: str | None = None) -> dict[str, object]:
	"""3-stage RBAC, report-type/format, file-ownership & legacy BOD anonymization verification (`NT18`, `NT19`, `R1`)."""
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
			"report_type",
			"export_format",
			"scope_type",
			"scope_id",
			"requested_by",
			"status",
			"expires_at",
			"includes_pii",
			"file_doc",
			"file_url",
			"filter_payload_json",
		],
		as_dict=True,
	)
	if not job:
		if role_profile == "system":
			raise NotFound("Không tìm thấy yêu cầu xuất Excel.")
		raise Forbidden("Bạn không có quyền tải tệp xuất Excel này.")

	# Stage 0 (R1): Strictly serve ONLY Marketing XLSX exports on this endpoint (reject P3 CSV & other formats/types)
	report_type = str(job.get("report_type") or "").strip().lower()
	export_format = str(job.get("export_format") or "").strip().lower()
	if report_type not in MARKETING_EXPORT_REPORT_TYPES or export_format != MARKETING_EXPORT_FORMAT:
		raise Forbidden("API này chỉ phục vụ tải báo cáo Marketing định dạng Excel (.xlsx).")

	# Stage 1: Requester / Team / Admin ownership check (before status/TTL to avoid existence/state oracles)
	req_by = str(job.get("requested_by") or "")
	if role_profile == "self" and req_by != user:
		raise Forbidden("Nhân viên CSKH chỉ được tải tệp do chính mình yêu cầu xuất.")
	if role_profile == "team" and allowed_users is not None and req_by not in allowed_users:
		raise Forbidden("Tệp xuất Excel thuộc ngoài phạm vi nhóm quản lý của bạn.")
	if role_profile == "bod" and req_by != user:
		raise Forbidden("Chỉ được tải tệp xuất báo cáo do chính tài khoản của bạn khởi tạo.")

	# Stage 2: BOD 0-PII + legacy anonymization proof guard (`R1`)
	payload = _parse_export_filter_payload(job.get("filter_payload_json"))
	is_bod_actor = bool(role_profile == "bod" or not allow_pii)
	if is_bod_actor:
		if cint(job.get("includes_pii")):
			raise Forbidden("Vai trò Ban Giám đốc (0 PII) không được tải tệp có chứa thông tin cá nhân.")
		scope_type = str(job.get("scope_type") or "").strip().lower()
		scope_id = str(job.get("scope_id") or "").strip()
		has_valid_bod_proof = (
			payload.get("bod_staff_anonymized") is True
			and payload.get("allow_pii") is False
			and str(payload.get("actor_role_profile") or "").strip().lower() == "bod"
			and cint(payload.get("bod_export_policy_version")) >= BOD_MARKETING_EXPORT_POLICY_VERSION
			and bool(str(payload.get("sha256") or "").strip())
			and (scope_type != "employee" or not scope_id or bod_anonymizer.is_anonymous_staff_code(scope_id))
		)
		if not has_valid_bod_proof:
			if job.get("status") not in ("revoked", "expired"):
				frappe.db.set_value("CSKH Export Job", jid, "status", "revoked", update_modified=False)
			raise Forbidden(
				"Tệp xuất báo cáo BOD cũ không có bằng chứng ẩn danh hợp lệ đã bị chặn tải lại. Vui lòng xuất lại bản mới."
			)

	if job.get("status") != "completed":
		raise Conflict("Tệp xuất Excel chưa sẵn sàng hoặc đã bị thu hồi.")
	if job.get("expires_at") and get_datetime(job["expires_at"]) < now_datetime():
		raise Forbidden("Liên kết tải tệp xuất Excel đã hết hạn.")

	# Stage 3: Load private File bytes + verify ownership, attachment binding, XLSX magic header & SHA-256 integrity
	expected_sha = str(payload.get("sha256") or "").strip() or None
	file_name, content = _load_persisted_export_xlsx_bytes(
		job,
		default_file_name=f"export-{jid}.xlsx",
		require_strict_binding=is_bod_actor,
		expected_sha256=expected_sha,
	)

	return {
		"job_id": jid,
		"file_name": file_name,
		"content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
		"content": content,
	}
