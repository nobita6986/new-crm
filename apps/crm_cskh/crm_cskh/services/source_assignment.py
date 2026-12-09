"""Source-based record/batch selection & explicit/round-robin assignment service.

Supports campaign-free (and optional-campaign) assignment workflows:
1. `list_assignable_records`: list unassigned queued CareCycles, idle non-DNC workers, or
   active team-owned CareCycles filtered by Sourcing Channel (`source` / `source_group` /
   `source_detail`, in `cycle` or `original` mode), `import_batch`, or optional `campaign`.
2. `assign_by_source`: assign selected records (`work_items` / `leads`) OR a matched batch/pool
   via `explicit_user` (1 target) or `round_robin` (even distribution across N targets),
   strictly enforcing RBAC, `CRM Sales Hierarchy` team scope, idempotency, savepoint safety,
   immutable Lead initial source preservation, and complete assignment audit trail
   (`CSKH Distribution Run`, `CSKH Assignment History`, `CSKH Audit Event`, `ToDo`, `DocShare`).
3. `list_source_assignment_runs`: audit history of source-based assignment runs (`Admin`: global,
   scoped `Sales Manager`: own team only, `CSKH BOD Viewer`: strictly 0-PII aggregate metadata).
"""

from __future__ import annotations

import hashlib
import json
import secrets

import frappe
from frappe.utils import cint, now_datetime

from crm_cskh.api._params import parse_bool, parse_int, parse_optional_str, parse_pagination
from crm_cskh.p1_models import OWNED_ACTIVE_WORK_ITEM_STATES, assert_campaign_allows_new_cycle
from crm_cskh.p1_permissions import (
	ROLE_ADMIN,
	_is_leader,
	_is_system,
	_leader_node,
	_node_in_subtree,
	_roles,
	_subtree_nodes,
	_team_bounds,
)
from crm_cskh.p2_permissions import ROLE_BOD
from crm_cskh.services import eligibility, lead_sources, marketing_import, ownership, runtime_cache
from crm_cskh.services.errors import (
	Conflict,
	DoNotContact,
	Forbidden,
	InvalidRequest,
	NotFound,
	P1Error,
	rollback_savepoint_safely,
)
from crm_cskh.services.phone_identity import to_national_vn_phone
from crm_cskh.services.sanitizer import sanitize_note_text

VALID_ASSIGNMENT_MODES: tuple[str, ...] = ("explicit_user", "round_robin")
VALID_RECORD_TYPES: tuple[str, ...] = ("queued", "idle_leads", "assigned", "all_unassigned")
VALID_SOURCE_MODES: tuple[str, ...] = ("cycle", "original")
MAX_ASSIGNMENT_RECORDS = 500


def _require_assignment_actor(actor: str | None = None) -> dict[str, object]:
	"""Resolve assignment privileges (`system` | `team`), failing closed for Staff, unscoped Manager & BOD."""
	user = actor or frappe.session.user
	if not user or user == "Guest":
		raise Forbidden("Bạn cần đăng nhập để thực hiện phân công hồ sơ.")
	if user != "Administrator" and frappe.db.table_exists("User"):
		enabled = frappe.db.get_value("User", user, "enabled")
		if enabled is not None and not int(enabled):
			raise Forbidden("Tài khoản của bạn đang bị vô hiệu hóa.")

	roles = _roles(user)
	if _is_system(user) or ROLE_ADMIN in roles:
		return {
			"user": user,
			"role_profile": "system",
			"team_node": None,
			"team_nodes": set(),
			"team_users_all": None,
			"team_users_enabled": None,
		}

	if _is_leader(user):
		bounds, users_all = ownership.get_manager_hierarchy_users(user, enabled_only=False)
		if bounds:
			_, users_enabled = ownership.get_manager_hierarchy_users(user, enabled_only=True)
			node_name = _leader_node(user)
			team_nodes = _subtree_nodes(node_name) if node_name else set()
			return {
				"user": user,
				"role_profile": "team",
				"team_node": node_name,
				"team_nodes": team_nodes,
				"team_users_all": users_all | {user},
				"team_users_enabled": users_enabled | {user},
			}
		raise Forbidden(
			"Tài khoản Quản lý chưa được gán vào cây CRM Sales Hierarchy nên không được phân công hồ sơ."
		)

	if ROLE_BOD in roles:
		raise Forbidden("Tài khoản Ban Giám đốc chỉ có quyền xem tổng hợp, không được phân công hồ sơ.")
	raise Forbidden("Chỉ Quản trị viên hệ thống hoặc Trưởng nhóm có phạm vi nhóm mới được phân công hồ sơ.")


def _resolve_eligible_targets(ctx: dict[str, object]) -> list[dict[str, object]]:
	"""List enabled `Sales User` accounts eligible to receive assignments within `ctx` scope."""
	role_profile = str(ctx["role_profile"])
	if role_profile == "system":
		if frappe.db.table_exists("Has Role"):
			rows = (
				frappe.db.sql(
					"""
					select distinct u.`name`, coalesce(u.`full_name`, u.`name`) as full_name
					from `tabUser` u
					inner join `tabHas Role` hr on hr.`parent` = u.`name` and hr.`parenttype` = 'User'
					where u.`enabled` = 1 and hr.`role` = 'Sales User'
					order by u.`name` asc
					""",
					as_dict=True,
				)
				or []
			)
			return [{"user": str(r["name"]), "full_name": str(r.get("full_name") or r["name"])} for r in rows]
		u_rows = frappe.db.get_all("User", filters={"enabled": 1}, fields=["name", "full_name"]) or []
		return [
			{"user": str(r["name"]), "full_name": str(r.get("full_name") or r["name"])}
			for r in sorted(u_rows, key=lambda x: str(x["name"]))
			if "Sales User" in _roles(str(r["name"]))
		]

	team_enabled: set[str] = set(ctx["team_users_enabled"] or set())
	if not team_enabled:
		return []
	out: list[dict[str, object]] = []
	for u in sorted(team_enabled):
		if "Sales User" not in _roles(u):
			continue
		fn = frappe.db.get_value("User", u, "full_name") or u
		out.append({"user": u, "full_name": str(fn)})
	return out


def _validate_target_users(
	*,
	ctx: dict[str, object],
	assignment_mode: str,
	target_user: str | None,
	assignment_targets: list[str] | None,
) -> list[str]:
	raw_list: list[str] = []
	if assignment_targets:
		raw_list.extend(str(u).strip() for u in assignment_targets if str(u).strip())
	if target_user and str(target_user).strip():
		t_clean = str(target_user).strip()
		if t_clean not in raw_list:
			raw_list.insert(0, t_clean)

	if not raw_list:
		raise InvalidRequest("Cần chọn ít nhất một nhân viên CSKH (Sales User) đang hoạt động để phân công.")
	if assignment_mode == "explicit_user" and len(raw_list) != 1:
		raise InvalidRequest("Chế độ phân công chỉ định (explicit_user) yêu cầu đúng 1 nhân viên nhận hồ sơ.")

	role_profile = str(ctx["role_profile"])
	team_enabled: set[str] = set(ctx["team_users_enabled"] or set())
	dedup: list[str] = []
	for u in raw_list:
		if not frappe.db.get_value("User", u, "enabled"):
			raise InvalidRequest(f"Tài khoản nhân viên '{u}' không tồn tại hoặc đang bị vô hiệu hóa.")
		if "Sales User" not in _roles(u):
			raise InvalidRequest(f"Tài khoản '{u}' không có vai trò Sales User nên không thể nhận chăm sóc.")
		if role_profile == "team" and u not in team_enabled:
			raise Forbidden(f"Nhân viên '{u}' nằm ngoài phạm vi nhóm quản lý (CRM Sales Hierarchy) của bạn.")
		if u not in dedup:
			dedup.append(u)
	return dedup


def _parse_source_filters(
	*,
	source: str | None = None,
	source_group: str | None = None,
	source_detail: str | None = None,
	source_mode: str | None = "cycle",
) -> tuple[str, str | None, str | None]:
	mode = (parse_optional_str(source_mode, "Tham số source_mode không hợp lệ.") or "cycle").lower()
	if mode not in VALID_SOURCE_MODES:
		raise InvalidRequest("Tham số source_mode chỉ chấp nhận 'cycle' hoặc 'original'.")

	raw_grp = parse_optional_str(source_group, "Tham số source_group không hợp lệ.")
	raw_det = parse_optional_str(source_detail, "Tham số source_detail không hợp lệ.")
	raw_src = parse_optional_str(source, "Tham số source không hợp lệ.")
	eff_grp, eff_det = lead_sources.parse_unified_source_filter(
		source=raw_src,
		source_group=raw_grp,
		source_detail=raw_det,
		strict_group=True,
	)
	return mode, eff_grp, eff_det


def _assert_batch_and_campaign_scope(
	ctx: dict[str, object],
	*,
	import_batch: str | None,
	campaign: str | None,
	require_campaign_open_for_new: bool = False,
) -> tuple[str | None, str | None]:
	batch_val = parse_optional_str(import_batch, "Mã lô nhập (import_batch) không hợp lệ.") or None
	camp_val = parse_optional_str(campaign, "Mã chiến dịch (campaign) không hợp lệ.") or None
	role_profile = str(ctx["role_profile"])

	if batch_val:
		b_row = frappe.db.get_value("CSKH Import Batch", batch_val, ["name", "owner"], as_dict=True)
		if not b_row:
			if role_profile == "system":
				raise NotFound(f"Không tìm thấy lô nhập '{batch_val}'.")
			raise Forbidden("Lô nhập không tồn tại hoặc nằm ngoài phạm vi nhóm quản lý của bạn.")
		if role_profile == "team":
			team_all = set(ctx["team_users_all"] or set())
			if str(b_row.get("owner") or "") not in team_all:
				raise Forbidden("Lô nhập nằm ngoài phạm vi nhóm quản lý của bạn.")

	if camp_val:
		c_row = frappe.db.get_value("CSKH Campaign", camp_val, ["name", "status", "team_scope"], as_dict=True)
		if not c_row:
			if role_profile == "system":
				raise NotFound(f"Không tìm thấy chiến dịch '{camp_val}'.")
			raise Forbidden("Chiến dịch không tồn tại hoặc nằm ngoài phạm vi nhóm quản lý của bạn.")
		if role_profile == "team" and c_row.get("team_scope"):
			if not _node_in_subtree(str(ctx["user"]), str(c_row["team_scope"])):
				raise Forbidden("Chiến dịch nằm ngoài phạm vi team_scope của bạn.")
		if require_campaign_open_for_new:
			assert_campaign_allows_new_cycle(camp_val)

	return batch_val, camp_val


def _in_placeholders(values: list[str] | set[str]) -> tuple[str, list[object]]:
	ordered = sorted(values)
	return ", ".join(["%s"] * len(ordered)), list(ordered)


def _append_source_sql_predicates(
	clauses: list[str],
	params: list[object],
	*,
	source_mode: str,
	source_group: str | None,
	source_detail: str | None,
	has_wi: bool,
) -> None:
	effective_mode = "original" if not has_wi else source_mode
	if source_group:
		cat_names = lead_sources.catalog_source_names_for_group(source_group)
		if effective_mode == "original":
			has_init_grp = frappe.db.has_column("CRM Lead", "cskh_initial_source_group")
			orig_det_expr = (
				"coalesce(nullif(l.`cskh_initial_source_detail`, ''), l.`source`, '')"
				if frappe.db.has_column("CRM Lead", "cskh_initial_source_detail")
				else "coalesce(l.`source`, '')"
			)
			if has_init_grp:
				if cat_names:
					c_ph, c_pv = _in_placeholders(cat_names)
					clauses.append(
						"(coalesce(nullif(l.`cskh_initial_source_group`, ''), 'other') = %s "
						f"or (coalesce(nullif(l.`cskh_initial_source_group`, ''), '') = '' "
						f"and lower(trim({orig_det_expr})) in ({c_ph})))"
					)
					params.append(source_group)
					params.extend(c_pv)
				else:
					clauses.append("coalesce(nullif(l.`cskh_initial_source_group`, ''), 'other') = %s")
					params.append(source_group)
			elif cat_names:
				c_ph, c_pv = _in_placeholders(cat_names)
				clauses.append(f"lower(trim({orig_det_expr})) in ({c_ph})")
				params.extend(c_pv)
			else:
				clauses.append("1=0")
		else:
			has_cyc_grp = frappe.db.has_column("CSKH Work Item", "cycle_source_group")
			has_acq = frappe.db.has_column("CSKH Work Item", "acquisition_channel")
			if has_cyc_grp:
				if cat_names and has_acq:
					c_ph, c_pv = _in_placeholders(cat_names)
					clauses.append(
						"(coalesce(nullif(wi.`cycle_source_group`, ''), 'other') = %s "
						"or (coalesce(nullif(wi.`cycle_source_group`, ''), '') = '' "
						f"and lower(trim(coalesce(wi.`acquisition_channel`, ''))) in ({c_ph})))"
					)
					params.append(source_group)
					params.extend(c_pv)
				else:
					clauses.append("coalesce(nullif(wi.`cycle_source_group`, ''), 'other') = %s")
					params.append(source_group)
			elif cat_names and has_acq:
				c_ph, c_pv = _in_placeholders(cat_names)
				clauses.append(f"lower(trim(coalesce(wi.`acquisition_channel`, ''))) in ({c_ph})")
				params.extend(c_pv)
			else:
				clauses.append("1=0")

	if source_detail:
		if effective_mode == "original":
			if frappe.db.has_column("CRM Lead", "cskh_initial_source_detail"):
				orig_expr = "coalesce(nullif(l.`cskh_initial_source_detail`, ''), l.`source`, '')"
			else:
				orig_expr = "coalesce(l.`source`, '')"
			clauses.append(f"(trim({orig_expr}) = %s or lower(trim({orig_expr})) = %s)")
			params.extend([source_detail, source_detail.lower()])
		else:
			if frappe.db.has_column("CSKH Work Item", "acquisition_channel"):
				cyc_expr = "coalesce(wi.`acquisition_channel`, '')"
				clauses.append(f"(trim({cyc_expr}) = %s or lower(trim({cyc_expr})) = %s)")
				params.extend([source_detail, source_detail.lower()])
			else:
				clauses.append("1=0")


def _append_search_sql_predicates(
	clauses: list[str], params: list[object], search_val: str | None, *, has_wi: bool
) -> None:
	if not search_val:
		return
	like = f"%{search_val}%"
	digits = search_val.lstrip("0") if search_val.startswith("0") and search_val[1:].isdigit() else ""
	parts = [
		"coalesce(l.`lead_name`, '') like %s",
		"coalesce(l.`first_name`, '') like %s",
		"coalesce(l.`mobile_no`, '') like %s",
		"l.`name` like %s",
	]
	vals: list[object] = [like, like, like, like]
	if digits:
		parts.append("coalesce(l.`mobile_no`, '') like %s")
		vals.append(f"%+84{digits}%")
	if frappe.db.has_column("CRM Lead", "cskh_worker_code"):
		parts.append("coalesce(l.`cskh_worker_code`, '') like %s")
		vals.append(like)
	if has_wi:
		parts.append("wi.`name` like %s")
		vals.append(like)
	clauses.append("(" + " or ".join(parts) + ")")
	params.extend(vals)


def _query_work_item_candidates(
	ctx: dict[str, object],
	*,
	kind: str,  # "queued" | "assigned"
	source_mode: str,
	source_group: str | None,
	source_detail: str | None,
	import_batch: str | None,
	campaign: str | None,
	search: str | None,
	work_items: list[str] | None = None,
	leads: list[str] | None = None,
) -> list[dict[str, object]]:
	clauses: list[str] = ["1=1"]
	params: list[object] = []

	if kind == "queued":
		clauses.append("wi.`status` = 'queued'")
		clauses.append("coalesce(nullif(wi.`assigned_to`, ''), '') = ''")
	else:
		clauses.append("wi.`status` in ('assigned', 'in_progress', 'on_hold')")
		clauses.append("coalesce(nullif(wi.`assigned_to`, ''), '') != ''")

	if frappe.db.has_column("CRM Lead", "cskh_do_not_contact"):
		clauses.append("coalesce(l.`cskh_do_not_contact`, 0) = 0")

	if import_batch:
		clauses.append("wi.`import_batch` = %s")
		params.append(import_batch)
	if campaign:
		clauses.append("wi.`campaign` = %s")
		params.append(campaign)
	if work_items:
		ph, pv = _in_placeholders(work_items)
		clauses.append(f"wi.`name` in ({ph})")
		params.extend(pv)
	if leads:
		ph, pv = _in_placeholders(leads)
		clauses.append(f"wi.`lead` in ({ph})")
		params.extend(pv)

	role_profile = str(ctx["role_profile"])
	if role_profile == "team":
		team_all: set[str] = set(ctx["team_users_all"] or set())
		team_nodes: set[str] = set(ctx["team_nodes"] or set())
		if not team_all:
			return []
		u_ph, u_pv = _in_placeholders(team_all)
		if kind == "queued":
			own_clauses: list[str] = []
			if frappe.db.table_exists("CSKH Import Batch"):
				own_clauses.append(
					f"(wi.`import_batch` is not null and exists ("
					f"select 1 from `tabCSKH Import Batch` ib "
					f"where ib.`name` = wi.`import_batch` and ib.`owner` in ({u_ph})))"
				)
				params.extend(u_pv)
			if frappe.db.has_column("CSKH Work Item", "owner"):
				own_clauses.append(f"(wi.`owner` in ({u_ph}))")
				params.extend(u_pv)
			if team_nodes:
				n_ph, n_pv = _in_placeholders(team_nodes)
				own_clauses.append(
					f"(wi.`campaign` is not null and exists ("
					f"select 1 from `tabCSKH Campaign` c_own "
					f"where c_own.`name` = wi.`campaign` and c_own.`team_scope` in ({n_ph})))"
				)
				params.extend(n_pv)
			if not own_clauses:
				return []
			clauses.append("(" + " or ".join(own_clauses) + ")")
		else:
			clauses.append(f"wi.`assigned_to` in ({u_ph})")
			params.extend(u_pv)

		# Never expose items locked inside a foreign team's private campaign
		if team_nodes:
			fn_ph, fn_pv = _in_placeholders(team_nodes)
			clauses.append(
				f"not exists (select 1 from `tabCSKH Campaign` c_for "
				f"where c_for.`name` = wi.`campaign` "
				f"and c_for.`team_scope` is not null and c_for.`team_scope` != '' "
				f"and c_for.`team_scope` not in ({fn_ph}))"
			)
			params.extend(fn_pv)
		else:
			clauses.append(
				"not exists (select 1 from `tabCSKH Campaign` c_for "
				"where c_for.`name` = wi.`campaign` "
				"and c_for.`team_scope` is not null and c_for.`team_scope` != '')"
			)

	_append_source_sql_predicates(
		clauses,
		params,
		source_mode=source_mode,
		source_group=source_group,
		source_detail=source_detail,
		has_wi=True,
	)
	_append_search_sql_predicates(clauses, params, search, has_wi=True)

	wkr_code_sel = (
		"l.`cskh_worker_code` as worker_code"
		if frappe.db.has_column("CRM Lead", "cskh_worker_code")
		else "null as worker_code"
	)
	init_grp_sel = (
		"coalesce(nullif(l.`cskh_initial_source_group`, ''), 'other') as initial_source_group"
		if frappe.db.has_column("CRM Lead", "cskh_initial_source_group")
		else "'other' as initial_source_group"
	)
	init_det_sel = (
		"coalesce(nullif(l.`cskh_initial_source_detail`, ''), l.`source`, '') as initial_source_detail"
		if frappe.db.has_column("CRM Lead", "cskh_initial_source_detail")
		else "coalesce(l.`source`, '') as initial_source_detail"
	)
	cyc_grp_sel = (
		"coalesce(nullif(wi.`cycle_source_group`, ''), 'other') as cycle_source_group"
		if frappe.db.has_column("CSKH Work Item", "cycle_source_group")
		else "'other' as cycle_source_group"
	)
	cyc_det_sel = (
		"coalesce(wi.`acquisition_channel`, '') as cycle_source_detail"
		if frappe.db.has_column("CSKH Work Item", "acquisition_channel")
		else "'' as cycle_source_detail"
	)
	imp_batch_sel = (
		"wi.`import_batch` as import_batch"
		if frappe.db.has_column("CSKH Work Item", "import_batch")
		else "null as import_batch"
	)
	stage_sel = (
		"wi.`worker_stage` as worker_stage"
		if frappe.db.has_column("CSKH Work Item", "worker_stage")
		else "'new_contact' as worker_stage"
	)

	rows = (
		frappe.db.sql(
			f"""
			select wi.`name` as work_item, wi.`lead` as lead, wi.`campaign` as campaign,
			       wi.`status` as status, wi.`assigned_to` as assigned_to, wi.`creation` as created_at,
			       {imp_batch_sel}, {stage_sel}, {cyc_grp_sel}, {cyc_det_sel},
			       c.`title` as campaign_title,
			       l.`lead_name` as lead_name, l.`first_name` as first_name, l.`mobile_no` as mobile_no,
			       {wkr_code_sel}, {init_grp_sel}, {init_det_sel}
			from `tabCSKH Work Item` wi
			inner join `tabCRM Lead` l on l.`name` = wi.`lead`
			left join `tabCSKH Campaign` c on c.`name` = wi.`campaign`
			where {" and ".join(clauses)}
			order by wi.`creation` asc, wi.`name` asc
			""",
			tuple(params),
			as_dict=True,
		)
		or []
	)

	result: list[dict[str, object]] = []
	for r in rows:
		result.append(
			{
				"record_type": kind,
				"work_item": str(r["work_item"]),
				"lead": str(r["lead"]),
				"worker_code": r.get("worker_code") or f"WKR-{r['lead']}",
				"display_name": r.get("lead_name") or r.get("first_name") or "",
				"national_phone": to_national_vn_phone(r.get("mobile_no")),
				"campaign": r.get("campaign"),
				"campaign_title": r.get("campaign_title") or "",
				"import_batch": r.get("import_batch"),
				"status": r.get("status"),
				"worker_stage": r.get("worker_stage") or "new_contact",
				"assigned_to": r.get("assigned_to"),
				"cycle_source_group": r.get("cycle_source_group") or "other",
				"cycle_source_detail": r.get("cycle_source_detail") or "",
				"initial_source_group": r.get("initial_source_group") or "other",
				"initial_source_detail": r.get("initial_source_detail") or "",
				"created_at": str(r.get("created_at") or ""),
			}
		)
	return result


def _query_idle_lead_candidates(
	ctx: dict[str, object],
	*,
	source_group: str | None,
	source_detail: str | None,
	import_batch: str | None,
	search: str | None,
	leads: list[str] | None = None,
	exclude_leads: set[str] | None = None,
) -> list[dict[str, object]]:
	clauses: list[str] = [
		"not exists (select 1 from `tabCSKH Active Claim` ac where ac.`lead` = l.`name`)",
		"not exists (select 1 from `tabCSKH Work Item` wi_act "
		"where wi_act.`lead` = l.`name` and wi_act.`status` in ('queued', 'assigned', 'in_progress', 'on_hold'))",
	]
	params: list[object] = []

	if frappe.db.has_column("CRM Lead", "cskh_do_not_contact"):
		clauses.append("coalesce(l.`cskh_do_not_contact`, 0) = 0")

	if import_batch and frappe.db.table_exists("CSKH Import Batch Lead"):
		clauses.append(
			"exists (select 1 from `tabCSKH Import Batch Lead` ibl "
			"where ibl.`lead` = l.`name` and ibl.`import_batch` = %s)"
		)
		params.append(import_batch)
	elif import_batch:
		return []

	if leads:
		ph, pv = _in_placeholders(leads)
		clauses.append(f"l.`name` in ({ph})")
		params.extend(pv)
	if exclude_leads:
		ph, pv = _in_placeholders(exclude_leads)
		clauses.append(f"l.`name` not in ({ph})")
		params.extend(pv)

	role_profile = str(ctx["role_profile"])
	if role_profile == "team":
		team_all: set[str] = set(ctx["team_users_all"] or set())
		if not team_all:
			return []
		u_ph, u_pv = _in_placeholders(team_all)
		affil_parts = [f"l.`lead_owner` in ({u_ph})"]
		params.extend(u_pv)
		if frappe.db.table_exists("CSKH Import Batch Lead") and frappe.db.table_exists("CSKH Import Batch"):
			affil_parts.append(
				f"exists (select 1 from `tabCSKH Import Batch Lead` ibl_t "
				f"inner join `tabCSKH Import Batch` ib_t on ib_t.`name` = ibl_t.`import_batch` "
				f"where ibl_t.`lead` = l.`name` and ib_t.`owner` in ({u_ph}))"
			)
			params.extend(u_pv)
		prev_cols = ["wi_p.`closed_by`"]
		if frappe.db.has_column("CSKH Work Item", "owner_at_close"):
			prev_cols.append("wi_p.`owner_at_close`")
		if frappe.db.has_column("CSKH Work Item", "owner"):
			prev_cols.append("wi_p.`owner`")
		prev_pred = " or ".join(f"{col} in ({u_ph})" for col in prev_cols)
		affil_parts.append(
			f"exists (select 1 from `tabCSKH Work Item` wi_p where wi_p.`lead` = l.`name` and ({prev_pred}))"
		)
		for _ in prev_cols:
			params.extend(u_pv)
		clauses.append("(" + " or ".join(affil_parts) + ")")

	_append_source_sql_predicates(
		clauses,
		params,
		source_mode="original",
		source_group=source_group,
		source_detail=source_detail,
		has_wi=False,
	)
	_append_search_sql_predicates(clauses, params, search, has_wi=False)

	wkr_code_sel = (
		"l.`cskh_worker_code` as worker_code"
		if frappe.db.has_column("CRM Lead", "cskh_worker_code")
		else "null as worker_code"
	)
	init_grp_sel = (
		"coalesce(nullif(l.`cskh_initial_source_group`, ''), 'other') as initial_source_group"
		if frappe.db.has_column("CRM Lead", "cskh_initial_source_group")
		else "'other' as initial_source_group"
	)
	init_det_sel = (
		"coalesce(nullif(l.`cskh_initial_source_detail`, ''), l.`source`, '') as initial_source_detail"
		if frappe.db.has_column("CRM Lead", "cskh_initial_source_detail")
		else "coalesce(l.`source`, '') as initial_source_detail"
	)
	rows = (
		frappe.db.sql(
			f"""
			select l.`name` as lead, l.`lead_name` as lead_name, l.`first_name` as first_name,
			       l.`mobile_no` as mobile_no, l.`creation` as created_at,
			       {wkr_code_sel}, {init_grp_sel}, {init_det_sel}
			from `tabCRM Lead` l
			where {" and ".join(clauses)}
			order by l.`creation` asc, l.`name` asc
			""",
			tuple(params),
			as_dict=True,
		)
		or []
	)

	result: list[dict[str, object]] = []
	for r in rows:
		result.append(
			{
				"record_type": "idle_leads",
				"work_item": None,
				"lead": str(r["lead"]),
				"worker_code": r.get("worker_code") or f"WKR-{r['lead']}",
				"display_name": r.get("lead_name") or r.get("first_name") or "",
				"national_phone": to_national_vn_phone(r.get("mobile_no")),
				"campaign": None,
				"campaign_title": "",
				"import_batch": import_batch,
				"status": "idle",
				"worker_stage": "idle_pool",
				"assigned_to": None,
				"cycle_source_group": r.get("initial_source_group") or "other",
				"cycle_source_detail": r.get("initial_source_detail") or "",
				"initial_source_group": r.get("initial_source_group") or "other",
				"initial_source_detail": r.get("initial_source_detail") or "",
				"created_at": str(r.get("created_at") or ""),
			}
		)
	return result


def _summarize_sources(items: list[dict[str, object]], *, source_mode: str) -> list[dict[str, object]]:
	buckets: dict[tuple[str, str], int] = {}
	for it in items:
		if source_mode == "original" or it.get("record_type") == "idle_leads":
			grp = str(it.get("initial_source_group") or "other")
			det = str(it.get("initial_source_detail") or grp)
		else:
			grp = str(it.get("cycle_source_group") or "other")
			det = str(it.get("cycle_source_detail") or grp)
		key = (grp, det)
		buckets[key] = buckets.get(key, 0) + 1
	summary = [
		{
			"source_group": grp,
			"source_group_label_vi": lead_sources.SOURCE_GROUP_SHORT_LABELS_VI.get(grp, grp),
			"source_detail": det,
			"count": cnt,
		}
		for (grp, det), cnt in buckets.items()
	]
	summary.sort(key=lambda r: (-int(r["count"]), str(r["source_group"]), str(r["source_detail"]).casefold()))
	return summary


def _collect_assignable_candidates(
	ctx: dict[str, object],
	*,
	record_type: str,
	source_mode: str,
	source_group: str | None,
	source_detail: str | None,
	import_batch: str | None,
	campaign: str | None,
	search: str | None = None,
	work_items: list[str] | None = None,
	leads: list[str] | None = None,
	allow_idle_with_target_campaign: bool = False,
) -> list[dict[str, object]]:
	"""Shared candidate filter pipeline used identically by `list_assignable_records` and `assign_by_source` (`M3-01`)."""
	candidates: list[dict[str, object]] = []
	if record_type in ("queued", "all_unassigned"):
		candidates.extend(
			_query_work_item_candidates(
				ctx,
				kind="queued",
				source_mode=source_mode,
				source_group=source_group,
				source_detail=source_detail,
				import_batch=import_batch,
				campaign=campaign,
				search=search,
				work_items=work_items or None,
				leads=leads or None,
			)
		)
	if record_type == "assigned":
		candidates.extend(
			_query_work_item_candidates(
				ctx,
				kind="assigned",
				source_mode=source_mode,
				source_group=source_group,
				source_detail=source_detail,
				import_batch=import_batch,
				campaign=campaign,
				search=search,
				work_items=work_items or None,
				leads=leads or None,
			)
		)
	if (
		record_type in ("idle_leads", "all_unassigned")
		and not work_items
		and (allow_idle_with_target_campaign or not campaign)
	):
		seen_leads = {str(c["lead"]) for c in candidates}
		candidates.extend(
			_query_idle_lead_candidates(
				ctx,
				source_group=source_group,
				source_detail=source_detail,
				import_batch=import_batch,
				search=search,
				leads=leads or None,
				exclude_leads=seen_leads or None,
			)
		)
	return candidates


def list_assignable_records(
	*,
	source: str | None = None,
	source_mode: str | None = "cycle",
	source_group: str | None = None,
	source_detail: str | None = None,
	import_batch: str | None = None,
	campaign: str | None = None,
	record_type: str | None = "queued",
	search: str | None = None,
	page: int = 1,
	page_size: int = 50,
	actor: str | None = None,
) -> dict[str, object]:
	"""List records/batches eligible for source-based assignment within the caller's role & team scope."""
	ctx = _require_assignment_actor(actor)
	rec_type = (parse_optional_str(record_type, "Tham số record_type không hợp lệ.") or "queued").lower()
	if rec_type not in VALID_RECORD_TYPES:
		raise InvalidRequest(
			f"Tham số record_type không hợp lệ. Chỉ chấp nhận: {', '.join(VALID_RECORD_TYPES)}."
		)
	eff_source_mode, eff_grp, eff_det = _parse_source_filters(
		source=source, source_group=source_group, source_detail=source_detail, source_mode=source_mode
	)
	batch_val, camp_val = _assert_batch_and_campaign_scope(
		ctx, import_batch=import_batch, campaign=campaign, require_campaign_open_for_new=False
	)
	search_val = parse_optional_str(search, "Tham số search không hợp lệ.")
	page_num, limit, offset = parse_pagination(page, page_size, max_page_size=200)

	candidates = _collect_assignable_candidates(
		ctx,
		record_type=rec_type,
		source_mode=eff_source_mode,
		source_group=eff_grp,
		source_detail=eff_det,
		import_batch=batch_val,
		campaign=camp_val,
		search=search_val,
		allow_idle_with_target_campaign=False,
	)

	total = len(candidates)
	paged = candidates[offset : offset + limit]
	return {
		"role_profile": ctx["role_profile"],
		"team_scope": ctx["team_node"],
		"record_type": rec_type,
		"filters": {
			"source": source,
			"source_mode": eff_source_mode,
			"source_group": eff_grp,
			"source_detail": eff_det,
			"import_batch": batch_val,
			"campaign": camp_val,
			"search": search_val,
		},
		"items": paged,
		"total": total,
		"page": page_num,
		"page_size": limit,
		"has_more": (offset + len(paged)) < total,
		"source_summary": _summarize_sources(candidates, source_mode=eff_source_mode),
		"eligible_targets": _resolve_eligible_targets(ctx),
		"as_of": now_datetime(),
	}


def _is_work_item_in_team_scope(ctx: dict[str, object], wi_id: str) -> bool:
	"""Return True iff `wi_id` is authorized within the `Sales Manager`'s `CRM Sales Hierarchy` team scope."""
	team_all = set(ctx["team_users_all"] or set())
	team_nodes = set(ctx["team_nodes"] or set())
	if not team_all:
		return False
	wi_fields = ["name", "status", "assigned_to", "campaign", "closed_by"]
	for opt in ("import_batch", "owner", "owner_at_close"):
		if frappe.db.has_column("CSKH Work Item", opt):
			wi_fields.append(opt)
	wi = frappe.db.get_value("CSKH Work Item", wi_id, wi_fields, as_dict=True)
	if not wi:
		return False
	assigned_to = str(wi.get("assigned_to") or "")
	if assigned_to:
		return assigned_to in team_all
	if str(wi.get("status") or "") == "queued":
		if wi.get("import_batch") and frappe.db.table_exists("CSKH Import Batch"):
			b_owner = str(frappe.db.get_value("CSKH Import Batch", wi["import_batch"], "owner") or "")
			if b_owner in team_all:
				return True
		if wi.get("campaign") and team_nodes and frappe.db.table_exists("CSKH Campaign"):
			c_ts = str(frappe.db.get_value("CSKH Campaign", wi["campaign"], "team_scope") or "")
			if c_ts in team_nodes:
				return True
		if str(wi.get("owner") or "") in team_all:
			return True
		return False
	return (
		str(wi.get("owner_at_close") or "") in team_all
		or str(wi.get("closed_by") or "") in team_all
		or str(wi.get("owner") or "") in team_all
	)


def _is_lead_in_team_scope(ctx: dict[str, object], lead_id: str) -> bool:
	"""Return True iff `lead_id` is affiliated with `ctx`'s team and not actively owned outside the team."""
	team_all = set(ctx["team_users_all"] or set())
	if not team_all:
		return False
	active_wi = frappe.db.get_value(
		"CSKH Work Item",
		{"lead": lead_id, "status": ["in", list(OWNED_ACTIVE_WORK_ITEM_STATES)]},
		["name", "assigned_to"],
		as_dict=True,
	)
	if active_wi and active_wi.get("assigned_to"):
		return str(active_wi["assigned_to"]) in team_all
	queued_wi = frappe.db.get_value(
		"CSKH Work Item",
		{"lead": lead_id, "status": "queued"},
		"name",
	)
	if queued_wi:
		return _is_work_item_in_team_scope(ctx, str(queued_wi))
	lead_owner = str(frappe.db.get_value("CRM Lead", lead_id, "lead_owner") or "")
	if lead_owner in team_all:
		return True
	u_ph, u_pv = _in_placeholders(team_all)
	if frappe.db.table_exists("CSKH Import Batch Lead") and frappe.db.table_exists("CSKH Import Batch"):
		batch_hit = frappe.db.sql(
			f"select 1 from `tabCSKH Import Batch Lead` ibl "
			f"inner join `tabCSKH Import Batch` ib on ib.`name` = ibl.`import_batch` "
			f"where ibl.`lead` = %s and ib.`owner` in ({u_ph}) limit 1",
			(lead_id, *u_pv),
		)
		if batch_hit:
			return True
	prev_cols = ["`closed_by`"]
	if frappe.db.has_column("CSKH Work Item", "owner_at_close"):
		prev_cols.append("`owner_at_close`")
	if frappe.db.has_column("CSKH Work Item", "owner"):
		prev_cols.append("`owner`")
	prev_pred = " or ".join(f"{col} in ({u_ph})" for col in prev_cols)
	prev_params: list[object] = [lead_id]
	for _ in prev_cols:
		prev_params.extend(u_pv)
	prev_hit = frappe.db.sql(
		f"select 1 from `tabCSKH Work Item` where `lead` = %s and ({prev_pred}) limit 1",
		tuple(prev_params),
	)
	return bool(prev_hit)


def _verify_explicit_ids_in_scope(
	ctx: dict[str, object],
	*,
	requested_wis: list[str],
	requested_leads: list[str],
	matched_candidates: list[dict[str, object]],
) -> None:
	"""Fail closed (`403 Forbidden`) if a `Sales Manager` explicitly requests IDs outside their team scope."""
	if str(ctx["role_profile"]) != "team":
		return
	matched_wi_set = {str(c["work_item"]) for c in matched_candidates if c.get("work_item")}
	matched_lead_set = {str(c["lead"]) for c in matched_candidates if c.get("lead")}

	for wi_id in requested_wis:
		if wi_id in matched_wi_set:
			continue
		if frappe.db.exists("CSKH Work Item", wi_id) and not _is_work_item_in_team_scope(ctx, wi_id):
			raise Forbidden(
				f"Hồ sơ chăm sóc '{wi_id}' nằm ngoài phạm vi nhóm quản lý của bạn hoặc không thuộc trạng thái cho phép."
			)
	for lead_id in requested_leads:
		if lead_id in matched_lead_set:
			continue
		if frappe.db.exists("CRM Lead", lead_id) and not _is_lead_in_team_scope(ctx, lead_id):
			raise Forbidden(f"Hồ sơ người lao động '{lead_id}' nằm ngoài phạm vi nhóm quản lý của bạn.")


def _assign_single_queued_work_item_in_tx(
	*,
	work_item: str,
	target_user: str,
	actor: str,
	run_id: str,
	reason: str,
	now_dt,
) -> dict[str, object]:
	rows = frappe.db.sql(
		"select `name`, `campaign`, `lead`, `status`, `revision`, `assigned_to`, "
		"`cycle_source_group`, `acquisition_channel` "
		"from `tabCSKH Work Item` where `name` = %s for update",
		(work_item,),
		as_dict=True,
	)
	if not rows:
		raise NotFound(f"Không tìm thấy hồ sơ chăm sóc '{work_item}'.")
	item = rows[0]
	if item["status"] != "queued" or item.get("assigned_to"):
		raise Conflict(
			"Hồ sơ chăm sóc không còn ở trạng thái hàng đợi chưa phân công.",
			code="ALREADY_ASSIGNED",
			details={"status": item["status"]},
		)

	lead_id = str(item["lead"])
	frappe.db.sql("select `name` from `tabCRM Lead` where `name` = %s for update", (lead_id,))
	if frappe.db.has_column("CRM Lead", "cskh_do_not_contact") and cint(
		frappe.db.get_value("CRM Lead", lead_id, "cskh_do_not_contact")
	):
		raise DoNotContact("Người lao động đang ở trạng thái ngừng liên hệ (DNC); không được phân công.")

	claim = frappe.db.get_value(
		"CSKH Active Claim", {"lead": lead_id}, ["name", "work_item", "campaign"], as_dict=True
	)
	if claim and str(claim["work_item"]) != work_item:
		raise Conflict(
			"Người lao động đã có đợt chăm sóc đang hoạt động khác.",
			code="ALREADY_ASSIGNED",
			details={"work_item": claim["work_item"], "campaign": claim.get("campaign")},
		)
	other_owned = frappe.db.get_value(
		"CSKH Work Item",
		{
			"lead": lead_id,
			"status": ["in", list(OWNED_ACTIVE_WORK_ITEM_STATES)],
			"name": ["!=", work_item],
		},
		["name", "campaign"],
		as_dict=True,
	)
	if other_owned:
		raise Conflict(
			"Người lao động hiện đang được chăm sóc ở một đợt khác.",
			code="ALREADY_ASSIGNED",
			details={"work_item": other_owned["name"], "campaign": other_owned.get("campaign")},
		)

	camp_id = item.get("campaign") or None
	if camp_id:
		assert_campaign_allows_new_cycle(camp_id)
		target_user = ownership._require_campaign_target_eligibility(camp_id, target_user)
	else:
		target_user = ownership._require_target_eligibility(target_user)

	next_revision = max(cint(item.get("revision") or 1), 1) + 1
	updates: dict[str, object] = {
		"status": "assigned",
		"assigned_to": target_user,
		"assigned_at": now_dt,
		"revision": next_revision,
	}
	if frappe.db.has_column("CSKH Work Item", "allocation_run"):
		updates["allocation_run"] = run_id
	if frappe.db.has_column("CSKH Work Item", "active_lead_lock"):
		updates["active_lead_lock"] = lead_id
	frappe.db.set_value("CSKH Work Item", work_item, updates, update_modified=True)

	if not claim:
		frappe.get_doc(
			{
				"doctype": "CSKH Active Claim",
				"lead": lead_id,
				"campaign": camp_id,
				"work_item": work_item,
			}
		).insert(ignore_permissions=True)

	ev_id = f"src-assign:{run_id}:{work_item}"
	hist = ownership._insert_history(
		{
			"doctype": "CSKH Assignment History",
			"work_item": work_item,
			"action": ownership.ASSIGN,
			"from_user": None,
			"to_user": target_user,
			"actor": actor,
			"event_at": now_dt,
			"reason": ownership.public_history_reason(ownership.ASSIGN, distribution_run=run_id),
			"private_reason": reason or f"Phân công theo nguồn ({run_id})",
			"ownership_start": now_dt,
			"ownership_end": None,
			"event_id": ev_id,
			"distribution_run": run_id,
		}
	)

	if frappe.db.table_exists("CSKH SLA Obligation"):
		from crm_cskh.services import sla_engine

		sla_engine.on_interval_opened_in_tx(
			work_item=work_item,
			lead=lead_id,
			campaign=camp_id,
			interval_event=hist.name,
			owner_user=target_user,
			started_at=now_dt,
			actor=actor,
		)

	ownership._sync_lead_owner(lead_id, target_user)
	ownership._cancel_stale_lead_todos(lead_id, keep_user=target_user)
	ownership._sync_docshares(lead_id, [target_user])
	if not ownership._todo_for(lead_id, target_user):
		ownership._create_todo(lead_id, target_user, f"CSKH assignment ({work_item})")
	ownership._sync_lead_owner(lead_id, target_user)
	ownership._assert_final_owner(lead_id, target_user)

	ownership.record_audit_event_in_tx(
		entity_type="CSKH Work Item",
		entity_name=work_item,
		lead=lead_id,
		work_item=work_item,
		event_type="source_assignment_assigned",
		actor=actor,
		reason=reason or f"Phân công theo nguồn (run {run_id})",
		occurred_at=now_dt,
		before_obj={"status": "queued", "assigned_to": None},
		after_obj={
			"status": "assigned",
			"assigned_to": target_user,
			"distribution_run": run_id,
			"campaign": camp_id,
			"cycle_source_group": item.get("cycle_source_group"),
			"cycle_source_detail": item.get("acquisition_channel"),
		},
	)
	return {
		"action": "assigned",
		"work_item": work_item,
		"lead": lead_id,
		"assigned_to": target_user,
		"campaign": camp_id,
		"cycle_source_group": item.get("cycle_source_group") or "other",
		"cycle_source_detail": item.get("acquisition_channel") or "",
	}


def _assign_single_idle_lead_in_tx(
	*,
	lead_id: str,
	target_user: str,
	actor: str,
	run_id: str,
	campaign: str | None,
	import_batch: str | None,
	cycle_source: str | None,
	cycle_source_group: str | None,
	cycle_source_detail: str | None,
	open_recare_for_resigned: bool,
	reason: str,
	now_dt,
) -> dict[str, object]:
	frappe.db.sql("select `name` from `tabCRM Lead` where `name` = %s for update", (lead_id,))
	lead_fields = ["name", "source"]
	for opt in (
		"cskh_do_not_contact",
		"cskh_initial_source_group",
		"cskh_initial_source_detail",
		"cskh_initial_referrer",
	):
		if frappe.db.has_column("CRM Lead", opt):
			lead_fields.append(opt)
	lead_row = frappe.db.get_value("CRM Lead", lead_id, lead_fields, as_dict=True)
	if not lead_row:
		raise NotFound(f"Không tìm thấy hồ sơ người lao động '{lead_id}'.")
	if cint(lead_row.get("cskh_do_not_contact")):
		raise DoNotContact("Người lao động đang ở trạng thái ngừng liên hệ (DNC); không được phân công.")

	if campaign:
		assert_campaign_allows_new_cycle(campaign)
		target_user = ownership._require_campaign_target_eligibility(campaign, target_user)
	else:
		target_user = ownership._require_target_eligibility(target_user)

	prior_cols = ["name", "status"]
	for opt in ("worker_stage", "onboard_date", "placement"):
		if frappe.db.has_column("CSKH Work Item", opt):
			prior_cols.append(opt)
	prior_wis = frappe.db.get_all("CSKH Work Item", filters={"lead": lead_id}, fields=prior_cols) or []
	had_prior_work = any(
		bool(w.get("placement"))
		or bool(w.get("onboard_date"))
		or str(w.get("worker_stage") or "")
		in (
			"working_care",
			"working_monitoring",
			"dropped_early",
			"resigned_before_milestone",
			"completed_7_days",
			"achieved_over_7_days",
		)
		for w in prior_wis
	)
	if had_prior_work and not open_recare_for_resigned:
		raise Conflict(
			"Người lao động từng đi làm/nghỉ việc ở đợt trước; cần bật open_recare_for_resigned=true để mở đợt chăm sóc lại.",
			code="RECARE_CONFIRMATION_REQUIRED",
		)

	init_grp = str(lead_row.get("cskh_initial_source_group") or "").strip() or "other"
	init_det = str(lead_row.get("cskh_initial_source_detail") or lead_row.get("source") or "").strip()
	explicit_det = parse_optional_str(cycle_source_detail or cycle_source, "Nguồn đợt chăm sóc không hợp lệ.")
	explicit_grp = parse_optional_str(cycle_source_group, "Nhóm nguồn đợt chăm sóc không hợp lệ.")
	if explicit_det or explicit_grp:
		cyc_bind = lead_sources.resolve_source_binding(
			raw_source_group=explicit_grp,
			raw_source_detail=explicit_det,
			default_group="resigned_recare" if prior_wis else init_grp,
			fallback_detail_if_empty=init_det or init_grp,
			strict_group=bool(explicit_grp and explicit_det),
		)
		eff_grp = str(cyc_bind["source_group"])
		eff_det = str(cyc_bind["source_detail"] or eff_grp)
	elif prior_wis:
		eff_grp = "resigned_recare"
		eff_det = init_det or "resigned_recare"
	else:
		eff_grp = init_grp
		eff_det = init_det or init_grp

	new_wi = marketing_import._open_care_cycle_in_tx(
		lead_id=lead_id,
		campaign_id=campaign,
		source_group=eff_grp,
		source_type="company_assigned",
		acquisition_channel=eff_det,
		referrer=lead_row.get("cskh_initial_referrer"),
		import_batch=import_batch,
		assignee=target_user,
		actor=actor,
		reopen_reason_type="resigned_recare" if prior_wis else "new_intake",
		request_id=f"src-open:{run_id}:{lead_id}",
		distribution_run=run_id,
	)

	ownership.record_audit_event_in_tx(
		entity_type="CSKH Work Item",
		entity_name=new_wi,
		lead=lead_id,
		work_item=new_wi,
		event_type="source_assignment_cycle_opened",
		actor=actor,
		reason=reason or f"Mở đợt & phân công theo nguồn (run {run_id})",
		occurred_at=now_dt,
		before_obj={"lead": lead_id, "status": "idle"},
		after_obj={
			"work_item": new_wi,
			"assigned_to": target_user,
			"distribution_run": run_id,
			"campaign": campaign,
			"cycle_source_group": eff_grp,
			"cycle_source_detail": eff_det,
			"initial_source_group_preserved": init_grp,
			"initial_source_detail_preserved": init_det,
		},
	)
	return {
		"action": "cycle_opened_and_assigned",
		"work_item": new_wi,
		"lead": lead_id,
		"assigned_to": target_user,
		"campaign": campaign,
		"cycle_source_group": eff_grp,
		"cycle_source_detail": eff_det,
	}


def assign_by_source(
	*,
	assignment_mode: str | None,
	target_user: str | None = None,
	assignment_targets: list[str] | None = None,
	work_items: list[str] | None = None,
	leads: list[str] | None = None,
	import_batch: str | None = None,
	source: str | None = None,
	source_mode: str | None = "cycle",
	source_group: str | None = None,
	source_detail: str | None = None,
	campaign: str | None = None,
	record_type: str | None = None,
	cycle_source: str | None = None,
	cycle_source_group: str | None = None,
	cycle_source_detail: str | None = None,
	open_recare_for_resigned: bool = False,
	reason: str | None = None,
	max_records: int = MAX_ASSIGNMENT_RECORDS,
	dry_run: bool = False,
	idempotency_key: str | None = None,
	actor: str | None = None,
) -> dict[str, object]:
	"""Assign selected records or a source/batch pool via `explicit_user` or `round_robin` without requiring `campaign`."""
	ctx = _require_assignment_actor(actor)
	user = str(ctx["user"])
	mode = (parse_optional_str(assignment_mode, "Tham số assignment_mode không hợp lệ.") or "").lower()
	if mode not in VALID_ASSIGNMENT_MODES:
		raise InvalidRequest(
			f"Chế độ phân công '{mode}' không hợp lệ. Chỉ chấp nhận: {', '.join(VALID_ASSIGNMENT_MODES)}."
		)
	targets = _validate_target_users(
		ctx=ctx, assignment_mode=mode, target_user=target_user, assignment_targets=assignment_targets
	)

	req_wis = list(dict.fromkeys(str(x).strip() for x in (work_items or []) if str(x).strip()))
	req_leads = list(dict.fromkeys(str(x).strip() for x in (leads or []) if str(x).strip()))
	eff_source_mode, eff_grp, eff_det = _parse_source_filters(
		source=source, source_group=source_group, source_detail=source_detail, source_mode=source_mode
	)
	if not (req_wis or req_leads or import_batch or eff_grp or eff_det or campaign):
		raise InvalidRequest(
			"Cần chọn ít nhất một tiêu chí phân công (work_items, leads, import_batch, source/source_group/source_detail hoặc campaign)."
		)

	default_rec_type = "all_unassigned" if (req_leads and not req_wis) else "queued"
	rec_type = (
		parse_optional_str(record_type, "Tham số record_type không hợp lệ.") or default_rec_type
	).lower()
	if rec_type not in VALID_RECORD_TYPES:
		raise InvalidRequest(
			f"Tham số record_type không hợp lệ. Chỉ chấp nhận: {', '.join(VALID_RECORD_TYPES)}."
		)

	batch_val, camp_val = _assert_batch_and_campaign_scope(
		ctx,
		import_batch=import_batch,
		campaign=campaign,
		require_campaign_open_for_new=(rec_type in ("queued", "idle_leads", "all_unassigned")),
	)
	if camp_val:
		camp_team_scope = frappe.db.get_value("CSKH Campaign", camp_val, "team_scope")
		allowed_camp_users, _ = eligibility.campaign_team_scope_members(camp_team_scope)
		if allowed_camp_users is not None:
			for t in targets:
				if t not in allowed_camp_users:
					raise InvalidRequest(
						f"Nhân viên '{t}' nằm ngoài phạm vi team_scope của chiến dịch '{camp_val}'."
					)

	limit_n = parse_int(max_records, minimum=1, maximum=MAX_ASSIGNMENT_RECORDS, field="max_records")
	is_dry_run = parse_bool(dry_run, default=False, field="dry_run")
	open_recare = parse_bool(open_recare_for_resigned, default=False, field="open_recare_for_resigned")
	clean_reason = sanitize_note_text(
		parse_optional_str(reason, "Lý do phân công không hợp lệ.") or "", max_length=1000
	)
	idem_raw = parse_optional_str(idempotency_key, "Tham số idempotency_key không hợp lệ.")

	fp_payload = {
		"actor": user,
		"mode": mode,
		"targets": targets,
		"work_items": sorted(set(req_wis)),
		"leads": sorted(set(req_leads)),
		"import_batch": batch_val or "",
		"source_mode": eff_source_mode,
		"source_group": eff_grp or "",
		"source_detail": eff_det or "",
		"campaign": camp_val or "",
		"record_type": rec_type,
		"cycle_source": cycle_source or "",
		"cycle_source_group": cycle_source_group or "",
		"cycle_source_detail": cycle_source_detail or "",
		"open_recare": open_recare,
		"max_records": limit_n,
	}
	selection_fp = hashlib.sha256(
		json.dumps(fp_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
	).hexdigest()

	# Check idempotent replay BEFORE querying/mutating when `idempotency_key` is supplied
	if idem_raw and not is_dry_run and frappe.db.table_exists("CSKH Distribution Run"):
		existing_run = frappe.db.get_value(
			"CSKH Distribution Run",
			{"idempotency_key": idem_raw},
			["name", "selection_fingerprint", "status", "actual_json", "requested_by", "team_scope"],
			as_dict=True,
		)
		if existing_run:
			if str(existing_run.get("selection_fingerprint") or "") != selection_fp:
				raise Conflict(
					"Mã idempotency_key đã được dùng cho một yêu cầu phân công khác.",
					code="IDEMPOTENCY_CONFLICT",
				)
			if str(ctx["role_profile"]) == "team":
				team_all = set(ctx["team_users_all"] or set())
				team_nodes = set(ctx["team_nodes"] or set())
				req_by = str(existing_run.get("requested_by") or "")
				t_sc = str(existing_run.get("team_scope") or "")
				if req_by not in team_all and t_sc not in team_nodes:
					raise Forbidden("Lần chạy phân công này nằm ngoài phạm vi nhóm quản lý của bạn.")
			stored = json.loads(existing_run.get("actual_json") or "{}")
			return {
				**stored,
				"run_id": str(existing_run["name"]),
				"status": existing_run["status"],
				"idempotent_replay": True,
			}

	candidates = _collect_assignable_candidates(
		ctx,
		record_type=rec_type,
		source_mode=eff_source_mode,
		source_group=eff_grp,
		source_detail=eff_det,
		import_batch=batch_val,
		campaign=camp_val,
		search=None,
		work_items=req_wis or None,
		leads=req_leads or None,
		allow_idle_with_target_campaign=True,
	)

	_verify_explicit_ids_in_scope(
		ctx, requested_wis=req_wis, requested_leads=req_leads, matched_candidates=candidates
	)

	selected = candidates[:limit_n]
	planned_items: list[dict[str, object]] = []
	planned_per_user: dict[str, int] = {t: 0 for t in targets}
	plan_cursor = 0
	for cand in selected:
		chosen = targets[0] if mode == "explicit_user" else targets[plan_cursor % len(targets)]
		if cand.get("record_type") == "assigned" and cand.get("assigned_to") == chosen and len(targets) > 1:
			for step in range(1, len(targets)):
				alt = targets[(plan_cursor + step) % len(targets)]
				if alt != cand.get("assigned_to"):
					chosen = alt
					plan_cursor += step
					break
		plan_cursor += 1
		planned_per_user[chosen] = planned_per_user.get(chosen, 0) + 1
		planned_items.append(
			{
				"record_type": cand["record_type"],
				"work_item": cand.get("work_item"),
				"lead": cand["lead"],
				"worker_code": cand.get("worker_code"),
				"display_name": cand.get("display_name"),
				"current_owner": cand.get("assigned_to"),
				"planned_target_user": chosen,
				"cycle_source_group": cand.get("cycle_source_group"),
				"cycle_source_detail": cand.get("cycle_source_detail"),
				"initial_source_group": cand.get("initial_source_group"),
				"initial_source_detail": cand.get("initial_source_detail"),
			}
		)

	if is_dry_run:
		return {
			"dry_run": True,
			"run_id": None,
			"status": "planned",
			"idempotent_replay": False,
			"assignment_mode": mode,
			"record_type": rec_type,
			"campaign": camp_val,
			"import_batch": batch_val,
			"source_group": eff_grp,
			"source_detail": eff_det,
			"source_mode": eff_source_mode,
			"targets": targets,
			"total_matched": len(selected),
			"per_user_counts": planned_per_user,
			"planned_items": planned_items,
			"as_of": now_datetime(),
		}

	now_dt = now_datetime()
	eff_idem = idem_raw or f"src-assign:{selection_fp[:16]}:{secrets.token_hex(6)}"
	run_payload: dict[str, object] = {
		"doctype": "CSKH Distribution Run",
		"campaign": camp_val,
		"idempotency_key": eff_idem,
		"rule_version": 1,
		"selection_fingerprint": selection_fp,
		"status": "running",
		"started_at": now_dt,
		"progress": 0,
		"preview_json": json.dumps(
			{"total_matched": len(selected), "per_user_counts": planned_per_user, "targets": targets},
			ensure_ascii=False,
		),
		"state_json": json.dumps(
			{
				"selection_fingerprint": selection_fp,
				"record_type": rec_type,
				"source_mode": eff_source_mode,
			},
			ensure_ascii=False,
		),
	}
	for opt_col, opt_val in (
		("source_group", eff_grp),
		("source_detail", eff_det),
		("import_batch", batch_val),
		("assignment_mode", mode),
		("requested_by", user),
		("team_scope", ctx["team_node"]),
	):
		if frappe.db.has_column("CSKH Distribution Run", opt_col):
			run_payload[opt_col] = opt_val

	run_doc = frappe.get_doc(run_payload).insert(ignore_permissions=True)
	run_id = str(run_doc.name)

	assigned_items: list[dict[str, object]] = []
	reassigned_items: list[dict[str, object]] = []
	skipped_items: list[dict[str, object]] = []
	per_user_counts: dict[str, int] = {t: 0 for t in targets}
	rr_cursor = 0

	for idx, cand in enumerate(selected, start=1):
		chosen = targets[0] if mode == "explicit_user" else targets[rr_cursor % len(targets)]
		rec_kind = str(cand["record_type"])
		sp = f"sp_sa_{idx}_{secrets.token_hex(3)}"
		frappe.db.savepoint(sp)
		try:
			if rec_kind == "queued":
				res_row = _assign_single_queued_work_item_in_tx(
					work_item=str(cand["work_item"]),
					target_user=chosen,
					actor=user,
					run_id=run_id,
					reason=clean_reason,
					now_dt=now_dt,
				)
				assigned_items.append(res_row)
				per_user_counts[chosen] = per_user_counts.get(chosen, 0) + 1
				rr_cursor += 1
			elif rec_kind == "idle_leads":
				res_row = _assign_single_idle_lead_in_tx(
					lead_id=str(cand["lead"]),
					target_user=chosen,
					actor=user,
					run_id=run_id,
					campaign=camp_val,
					import_batch=batch_val,
					cycle_source=cycle_source,
					cycle_source_group=cycle_source_group,
					cycle_source_detail=cycle_source_detail,
					open_recare_for_resigned=open_recare,
					reason=clean_reason,
					now_dt=now_dt,
				)
				assigned_items.append(res_row)
				per_user_counts[chosen] = per_user_counts.get(chosen, 0) + 1
				rr_cursor += 1
			else:
				wi_id = str(cand["work_item"])
				cur_owner = str(cand.get("assigned_to") or "")
				eff_target = chosen
				if cur_owner == eff_target:
					if mode == "round_robin" and len(targets) > 1:
						for step in range(1, len(targets)):
							alt = targets[(rr_cursor + step) % len(targets)]
							if alt != cur_owner:
								eff_target = alt
								break
					if cur_owner == eff_target:
						rollback_savepoint_safely(sp)
						skipped_items.append(
							{
								"work_item": wi_id,
								"lead": cand["lead"],
								"code": "ALREADY_OWNED_BY_TARGET",
								"message": f"Hồ sơ đã thuộc quyền phụ trách của '{eff_target}'.",
							}
						)
						continue
				ownership.reassign(
					work_item=wi_id,
					expected_owner=cur_owner,
					target_user=eff_target,
					actor=user,
					reason=clean_reason or f"Phân công lại theo nguồn ({mode}, run {run_id})",
					request_id=f"src-reassign:{run_id}:{wi_id}",
					distribution_run=run_id,
				)
				reassigned_items.append(
					{
						"action": "reassigned",
						"work_item": wi_id,
						"lead": cand["lead"],
						"from_user": cur_owner,
						"assigned_to": eff_target,
						"campaign": cand.get("campaign"),
						"cycle_source_group": cand.get("cycle_source_group"),
						"cycle_source_detail": cand.get("cycle_source_detail"),
					}
				)
				per_user_counts[eff_target] = per_user_counts.get(eff_target, 0) + 1
				rr_cursor += 1
		except P1Error as exc:
			rollback_savepoint_safely(sp)
			skipped_items.append(
				{
					"work_item": cand.get("work_item"),
					"lead": cand.get("lead"),
					"code": exc.code,
					"message": str(exc),
				}
			)

	finished_dt = now_datetime()
	final_status = "completed_with_errors" if skipped_items else "completed"
	result_summary: dict[str, object] = {
		"dry_run": False,
		"run_id": run_id,
		"status": final_status,
		"idempotent_replay": False,
		"assignment_mode": mode,
		"record_type": rec_type,
		"campaign": camp_val,
		"import_batch": batch_val,
		"source_group": eff_grp,
		"source_detail": eff_det,
		"source_mode": eff_source_mode,
		"targets": targets,
		"total_matched": len(selected),
		"assigned_count": len(assigned_items),
		"reassigned_count": len(reassigned_items),
		"skipped_count": len(skipped_items),
		"per_user_counts": per_user_counts,
		"assigned_items": assigned_items,
		"reassigned_items": reassigned_items,
		"skipped_items": skipped_items,
		"started_at": str(now_dt),
		"finished_at": str(finished_dt),
	}

	frappe.db.set_value(
		"CSKH Distribution Run",
		run_id,
		{
			"status": final_status,
			"progress": len(selected),
			"finished_at": finished_dt,
			"actual_json": json.dumps(result_summary, ensure_ascii=False, default=str),
		},
		update_modified=False,
	)
	runtime_cache.bump_cache_domain(runtime_cache.DOMAIN_WORK_ITEM)
	return result_summary


def list_source_assignment_runs(
	*,
	source: str | None = None,
	import_batch: str | None = None,
	page: int = 1,
	page_size: int = 20,
	actor: str | None = None,
) -> dict[str, object]:
	"""List source-based assignment runs (`Admin`: global, `Sales Manager`: own team, `BOD`: 0-PII aggregate only)."""
	user = actor or frappe.session.user
	if not user or user == "Guest":
		raise Forbidden("Bạn cần đăng nhập để xem lịch sử phân công.")
	roles = _roles(user)
	is_admin = _is_system(user) or ROLE_ADMIN in roles
	is_bod = (not is_admin) and ROLE_BOD in roles and not _is_leader(user)
	is_team_mgr = (not is_admin) and _is_leader(user) and (_team_bounds(user) is not None)
	if not (is_admin or is_team_mgr or is_bod):
		raise Forbidden("Bạn không có quyền xem lịch sử đợt phân công theo nguồn.")

	role_profile = "system" if is_admin else ("team" if is_team_mgr else "bod")
	allow_pii = role_profile != "bod"
	page_num, limit, offset = parse_pagination(page, page_size, max_page_size=100)

	if not frappe.db.table_exists("CSKH Distribution Run"):
		return {
			"role_profile": role_profile,
			"allow_pii": allow_pii,
			"pii_redacted": not allow_pii,
			"items": [],
			"total": 0,
			"page": page_num,
			"page_size": limit,
			"has_more": False,
		}

	has_src_grp = frappe.db.has_column("CSKH Distribution Run", "source_group")
	has_src_det = frappe.db.has_column("CSKH Distribution Run", "source_detail")
	has_batch = frappe.db.has_column("CSKH Distribution Run", "import_batch")
	has_mode = frappe.db.has_column("CSKH Distribution Run", "assignment_mode")
	has_req_by = frappe.db.has_column("CSKH Distribution Run", "requested_by")
	has_ts = frappe.db.has_column("CSKH Distribution Run", "team_scope")

	clauses: list[str] = ["1=1"]
	params: list[object] = []

	if source:
		kind, norm_val = lead_sources.classify_source_filter_value(source)
		if kind == "group" and norm_val and has_src_grp:
			clauses.append("dr.`source_group` = %s")
			params.append(norm_val)
		elif kind == "detail" and norm_val and has_src_det:
			clauses.append(
				"(trim(coalesce(dr.`source_detail`, '')) = %s or lower(trim(coalesce(dr.`source_detail`, ''))) = %s)"
			)
			params.extend([norm_val, norm_val.lower()])
		else:
			clauses.append("1=0")

	if import_batch:
		if has_batch:
			clauses.append("dr.`import_batch` = %s")
			params.append(import_batch)
		else:
			clauses.append("1=0")

	team_all: set[str] = set()
	team_nodes: set[str] = set()
	if role_profile == "team":
		_, team_all = ownership.get_manager_hierarchy_users(user, enabled_only=False)
		team_all = team_all | {user}
		node_name = _leader_node(user)
		team_nodes = _subtree_nodes(node_name) if node_name else set()
		scope_parts: list[str] = []
		if has_req_by and team_all:
			u_ph, u_pv = _in_placeholders(team_all)
			scope_parts.append(f"dr.`requested_by` in ({u_ph})")
			params.extend(u_pv)
		if has_ts and team_nodes:
			n_ph, n_pv = _in_placeholders(team_nodes)
			scope_parts.append(f"dr.`team_scope` in ({n_ph})")
			params.extend(n_pv)
		if team_all:
			u_ph, u_pv = _in_placeholders(team_all)
			if frappe.db.table_exists("CSKH Assignment History"):
				scope_parts.append(
					f"(coalesce(dr.`campaign`, '') = '' and exists ("
					f"select 1 from `tabCSKH Assignment History` h_sc "
					f"where h_sc.`distribution_run` = dr.`name` and h_sc.`to_user` in ({u_ph})))"
				)
				params.extend(u_pv)
			scope_parts.append(
				f"(coalesce(dr.`campaign`, '') = '' and exists ("
				f"select 1 from `tabCSKH Work Item` wi_sc "
				f"where wi_sc.`allocation_run` = dr.`name` and wi_sc.`assigned_to` in ({u_ph})))"
			)
			params.extend(u_pv)
		if not scope_parts:
			return {
				"role_profile": role_profile,
				"allow_pii": allow_pii,
				"pii_redacted": not allow_pii,
				"items": [],
				"total": 0,
				"page": page_num,
				"page_size": limit,
				"has_more": False,
			}
		clauses.append("(" + " or ".join(scope_parts) + ")")

	where_sql = " and ".join(clauses)
	total = cint(
		frappe.db.sql(
			f"select count(*) as c from `tabCSKH Distribution Run` dr where {where_sql}",
			tuple(params),
			as_dict=True,
		)[0]["c"]
	)

	opt_cols = [
		"dr.`source_group`" if has_src_grp else "null as source_group",
		"dr.`source_detail`" if has_src_det else "null as source_detail",
		"dr.`import_batch`" if has_batch else "null as import_batch",
		"dr.`assignment_mode`" if has_mode else "null as assignment_mode",
		"dr.`requested_by`" if has_req_by else "null as requested_by",
		"dr.`team_scope`" if has_ts else "null as team_scope",
	]
	rows = (
		frappe.db.sql(
			f"""
			select dr.`name`, dr.`campaign`, dr.`status`, dr.`started_at`, dr.`finished_at`,
			       dr.`progress`, dr.`preview_json`, dr.`actual_json`, {", ".join(opt_cols)}
			from `tabCSKH Distribution Run` dr
			where {where_sql}
			order by coalesce(dr.`started_at`, dr.`creation`) desc, dr.`name` desc
			limit %s offset %s
			""",
			(*params, limit, offset),
			as_dict=True,
		)
		or []
	)

	items: list[dict[str, object]] = []
	for idx, r in enumerate(rows, start=offset + 1):
		actual: dict[str, object] = {}
		preview: dict[str, object] = {}
		try:
			parsed_a = json.loads(r.get("actual_json") or "{}") if r.get("actual_json") else {}
			actual = parsed_a if isinstance(parsed_a, dict) else {}
		except Exception:
			actual = {}
		try:
			parsed_p = json.loads(r.get("preview_json") or "{}") if r.get("preview_json") else {}
			preview = parsed_p if isinstance(parsed_p, dict) else {}
		except Exception:
			preview = {}

		raw_puc_src = (
			actual.get("per_user_counts")
			if isinstance(actual.get("per_user_counts"), dict)
			else (actual.get("assigned") if isinstance(actual.get("assigned"), dict) else {})
		)
		raw_puc = {str(u): cint(v) for u, v in raw_puc_src.items() if u}
		is_own_team_run = (
			role_profile != "team"
			or str(r.get("requested_by") or "") in team_all
			or str(r.get("team_scope") or "") in team_nodes
		)
		if role_profile == "team":
			eff_puc = {u: v for u, v in raw_puc.items() if u in team_all}
		else:
			eff_puc = raw_puc

		if is_own_team_run:
			if "total_matched" in actual:
				total_matched_val = cint(actual.get("total_matched"))
			elif "total_matched" in preview:
				total_matched_val = cint(preview.get("total_matched"))
			elif "total" in actual:
				total_matched_val = cint(actual.get("total"))
			elif "eligible_count" in preview:
				total_matched_val = cint(preview.get("eligible_count"))
			else:
				total_matched_val = cint(r.get("progress") or 0)

			if "assigned_count" in actual:
				assigned_cnt = cint(actual.get("assigned_count"))
			elif "created" in actual:
				assigned_cnt = cint(actual.get("created"))
			else:
				assigned_cnt = sum(eff_puc.values())

			reassigned_cnt = cint(actual.get("reassigned_count", 0))
			if "skipped_count" in actual:
				skipped_cnt = cint(actual.get("skipped_count"))
			elif "errors" in actual:
				skipped_cnt = cint(actual.get("errors"))
			else:
				raw_sk = actual.get("skipped_items") or actual.get("skipped") or []
				skipped_cnt = len(raw_sk) if isinstance(raw_sk, list) else 0
		else:
			assigned_cnt = sum(eff_puc.values())
			reassigned_cnt = 0
			skipped_cnt = 0
			total_matched_val = assigned_cnt

		entry: dict[str, object] = {
			"row_index": idx,
			"run_id": str(r["name"]) if allow_pii else None,
			"status": r.get("status"),
			"assignment_mode": r.get("assignment_mode") or actual.get("assignment_mode"),
			"source_group": r.get("source_group") or actual.get("source_group"),
			"source_detail": r.get("source_detail") or actual.get("source_detail"),
			"campaign": r.get("campaign") if allow_pii else None,
			"import_batch": (r.get("import_batch") or actual.get("import_batch")) if allow_pii else None,
			"total_matched": total_matched_val,
			"assigned_count": assigned_cnt,
			"reassigned_count": reassigned_cnt,
			"skipped_count": skipped_cnt,
			"assignee_count": sum(1 for v in eff_puc.values() if v > 0),
			"started_at": str(r.get("started_at") or ""),
			"finished_at": str(r.get("finished_at") or ""),
		}
		if allow_pii:
			entry["requested_by"] = r.get("requested_by") if is_own_team_run else None
			entry["team_scope"] = r.get("team_scope") if is_own_team_run else None
			entry["per_user_counts"] = eff_puc
		items.append(entry)

	return {
		"role_profile": role_profile,
		"allow_pii": allow_pii,
		"pii_redacted": not allow_pii,
		"items": items,
		"total": total,
		"page": page_num,
		"page_size": limit,
		"has_more": (offset + len(items)) < total,
	}
