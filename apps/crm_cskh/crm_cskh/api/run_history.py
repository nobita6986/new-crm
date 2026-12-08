"""P1 API: the distribution runs of a campaign (P1 §9.3).

P1 §9.3 asks for a **batch history** of the campaigns, a way to **look up a
run by its id** and to **retry** a failed job. The frozen contract of T1B
already offers `crm_cskh.api.distribution.get_run(run_id)`; this module adds
the **list** the page needs to show the history of a campaign.

**The scope is the scope of the dashboard** (ADR-P1-07): the whole
installation for the CRM Admin and the BOD viewer, the campaigns of the team
for a leader. A staff member is not a reader of a distribution run and gets
`FORBIDDEN`, exactly like `get_run` does.

For a team leader (`scope == "team"`), runs on a shared campaign
(`team_scope IS NULL`) as well as team campaigns strictly scope `assigned`,
`skipped`, `preview`, `progress`, `total`, `created`, and `errors` (including
`run_id` polling responses) to the leader's own team (`L-24`).

The counters come from the **run row** (`actual_json`), never from a sum of
the events, so a run is never counted twice (P1 §12.5).
"""

import json

import frappe
from frappe.utils import now_datetime

from crm_cskh.api._ui_params import parse_optional_str, parse_pagination
from crm_cskh.api.pool_ui import filter_team_authorized_leads
from crm_cskh.p1_models import OWNED_ACTIVE_WORK_ITEM_STATES
from crm_cskh.services import reporting
from crm_cskh.services.errors import Forbidden

ALLOCATED_RUN_WORK_ITEM_STATES = (*OWNED_ACTIVE_WORK_ITEM_STATES, "closed", "revoked")

READ_ROLES = {"CSKH CRM Admin", "CSKH BOD Viewer", "Sales Manager"}

# The role grant of the **frozen** lookup `crm_cskh.api.distribution.get_run`:
# the CRM Admin, the BOD viewer and the system. A leader may read the
# *history* of the runs of their team, but the lookup of a single run is
# not granted to them by the contract, so the page must not offer it.
LOOKUP_ROLES = {"CSKH CRM Admin", "CSKH BOD Viewer"}

# The role grant of the frozen **preview** / **execute**: only the CRM Admin
# may distribute. The page uses this flag to decide whether it offers the
# **retry** of a failed run (P1 §9.3): the retry runs a new preview and a new
# execute, so it needs the same grant as the distribution itself.
DISTRIBUTE_ROLES = {"CSKH CRM Admin"}


def _roles(user=None):
	return set(frappe.get_roles(user or frappe.session.user))


def _is_system(user=None):
	user = user or frappe.session.user
	return user == "Administrator" or "System Manager" in frappe.get_roles(user)


def _require_read(user=None):
	"""The same role grant as `crm_cskh.api.distribution.get_run`."""
	user = user or frappe.session.user
	if _is_system(user):
		return
	if _roles(user) & READ_ROLES:
		return
	raise Forbidden("You may not read a distribution run.")


def _parse_actual(run):
	"""Return the counters of a run, or an empty dict when it never ran."""
	if not run.actual_json:
		return {}
	try:
		actual = json.loads(run.actual_json)
	except (ValueError, TypeError):
		return {}
	return actual if isinstance(actual, dict) else {}


def _parse_preview(run):
	"""Return the preview summary of a run, or an empty dict."""
	if not getattr(run, "preview_json", None):
		return {}
	try:
		preview = json.loads(run.preview_json)
	except (ValueError, TypeError):
		return {}
	return preview if isinstance(preview, dict) else {}


def _db_historical_assigned_by_run(run_ids, scope_users=None):
	"""Reconstruct historical per-`(run_id, user)` allocation counts (`F-P2-02`).

	`assigned` (and `created`) in `run_history.runs` represents the **historical
	distribution result** of each run (`allocation_semantics = "historical_run_allocation"`),
	not merely items still sitting in `status = 'assigned'`. When `actual_json` is
	not populated (e.g. an in-flight checkpoint or legacy/fixture run row), we
	reconstruct each `(run_id, work_item)` initial assignee from:
	  1. Earliest `CSKH Assignment History` (`action = 'assign'`) tied to `distribution_run`,
	     falling back to earliest `action = 'assign'` on that `work_item` when `distribution_run`
	     was omitted;
	  2. Fallback to `CSKH Work Item` (`assigned_to`, `owner_at_close`, `closed_by`,
	     `last_activity_by`) across all post-allocation states (`assigned`, `in_progress`,
	     `on_hold`, `closed`, `revoked`).

	When `scope_users` is supplied (`Sales Manager` team scope), counts are strictly
	filtered to `scope_users` so foreign-team data on shared campaigns never leaks (`L-24`).
	"""
	if not run_ids:
		return {}
	scope_set = None
	if scope_users is not None:
		scope_set = {u for u in scope_users if u}
		if not scope_set:
			return {}

	unique_run_ids = list(dict.fromkeys(r for r in run_ids if r))
	if not unique_run_ids:
		return {}
	run_ph = ",".join(["%s"] * len(unique_run_ids))

	# 1. Explicit `(distribution_run, work_item)` initial `assign` events
	initial_by_run_wi: dict[tuple[str, str], str] = {}
	if frappe.db.table_exists("CSKH Assignment History"):
		hist_rows = frappe.db.sql(
			f"select distribution_run as run_id, work_item, to_user "
			f"from `tabCSKH Assignment History` "
			f"where distribution_run in ({run_ph}) and action = 'assign' "
			f"order by event_at asc, creation asc, name asc",
			tuple(unique_run_ids),
			as_dict=True,
		)
		for h in hist_rows:
			if h.run_id and h.work_item and h.to_user:
				initial_by_run_wi.setdefault((h.run_id, h.work_item), h.to_user)

	# 2. `CSKH Work Item` rows with `allocation_run in (...)` across all allocated states
	state_ph = ",".join(["%s"] * len(ALLOCATED_RUN_WORK_ITEM_STATES))
	has_owner_at_close = frappe.db.has_column("CSKH Work Item", "owner_at_close")
	owner_close_col = "owner_at_close" if has_owner_at_close else "null as owner_at_close"
	wi_rows = frappe.db.sql(
		f"select name, allocation_run as run_id, assigned_to, {owner_close_col}, "
		f"closed_by, last_activity_by "
		f"from `tabCSKH Work Item` "
		f"where allocation_run in ({run_ph}) and status in ({state_ph})",
		(*unique_run_ids, *ALLOCATED_RUN_WORK_ITEM_STATES),
		as_dict=True,
	)

	missing_wi_names = [
		w.name for w in wi_rows if w.run_id and w.name and (w.run_id, w.name) not in initial_by_run_wi
	]
	earliest_assign_by_wi: dict[str, str] = {}
	if missing_wi_names and frappe.db.table_exists("CSKH Assignment History"):
		wi_ph = ",".join(["%s"] * len(missing_wi_names))
		wi_hist_rows = frappe.db.sql(
			f"select work_item, to_user "
			f"from `tabCSKH Assignment History` "
			f"where work_item in ({wi_ph}) and action = 'assign' "
			f"and (distribution_run is null or distribution_run = '') "
			f"order by event_at asc, creation asc, name asc",
			tuple(missing_wi_names),
			as_dict=True,
		)
		for h in wi_hist_rows:
			if h.work_item and h.to_user:
				earliest_assign_by_wi.setdefault(h.work_item, h.to_user)

	for w in wi_rows:
		key = (w.run_id, w.name)
		if not w.run_id or not w.name or key in initial_by_run_wi:
			continue
		resolved_user = (
			earliest_assign_by_wi.get(w.name)
			or w.assigned_to
			or w.owner_at_close
			or w.closed_by
			or w.last_activity_by
		)
		if resolved_user:
			initial_by_run_wi[key] = resolved_user

	out: dict[str, dict[str, int]] = {}
	for (r_id, _wi_name), user in initial_by_run_wi.items():
		if scope_set is not None and user not in scope_set:
			continue
		run_bucket = out.setdefault(r_id, {})
		run_bucket[user] = run_bucket.get(user, 0) + 1
	return out


def _db_team_assigned_by_run(run_ids, team_users):
	"""Fallback historical DB allocation counts per `(run_id, user)` within `team_users` (`F-P2-02`)."""
	if not run_ids or not team_users:
		return {}
	return _db_historical_assigned_by_run(run_ids, scope_users=team_users)


def _db_active_owned_by_run(run_ids, scope_users=None):
	"""Live count of currently owned active Work Items (`assigned`, `in_progress`, `on_hold`) per run."""
	if not run_ids:
		return {}
	unique_run_ids = list(dict.fromkeys(r for r in run_ids if r))
	if not unique_run_ids:
		return {}
	params: list = [*unique_run_ids, *OWNED_ACTIVE_WORK_ITEM_STATES]
	run_ph = ",".join(["%s"] * len(unique_run_ids))
	state_ph = ",".join(["%s"] * len(OWNED_ACTIVE_WORK_ITEM_STATES))
	user_clause = ""
	if scope_users is not None:
		clean_users = [u for u in scope_users if u]
		if not clean_users:
			return {}
		user_ph = ",".join(["%s"] * len(clean_users))
		user_clause = f" and assigned_to in ({user_ph})"
		params.extend(clean_users)

	rows = frappe.db.sql(
		f"select allocation_run as run_id, assigned_to as user, count(*) as total "
		f"from `tabCSKH Work Item` "
		f"where allocation_run in ({run_ph}) and status in ({state_ph}) "
		f"and assigned_to is not null and assigned_to != ''{user_clause} "
		f"group by allocation_run, assigned_to",
		tuple(params),
		as_dict=True,
	)
	out: dict[str, dict[str, int]] = {}
	for row in rows:
		if row.run_id and row.user:
			out.setdefault(row.run_id, {})[row.user] = int(row.total or 0)
	return out


def _is_bod_viewer(user=None) -> bool:
	"""Return True iff `user` is a `CSKH BOD Viewer` without Admin/System/Leader operational privileges."""
	user = user or frappe.session.user
	if _is_system(user):
		return False
	roles = _roles(user)
	return "CSKH BOD Viewer" in roles and "CSKH CRM Admin" not in roles and "Sales Manager" not in roles


def _extract_raw_assigned_map(actual: dict) -> dict[str, int]:
	"""Read per-user assignment counts across both legacy (`assigned`) and source-assignment (`per_user_counts`) runs."""
	raw = actual.get("assigned")
	if not isinstance(raw, dict):
		raw = actual.get("per_user_counts")
	if not isinstance(raw, dict):
		return {}
	return {str(u): int(cnt or 0) for u, cnt in raw.items() if u}


def _extract_raw_skipped_list(actual: dict) -> list[dict]:
	"""Normalize skipped entries across legacy (`skipped`) and source-assignment (`skipped_items`) runs."""
	raw = actual.get("skipped")
	if not isinstance(raw, list):
		raw = actual.get("skipped_items")
	if not isinstance(raw, list):
		return []
	out: list[dict] = []
	for entry in raw:
		if not isinstance(entry, dict):
			continue
		lead_val = entry.get("lead")
		if lead_val:
			out.append(
				{
					"lead": lead_val,
					"reason": entry.get("reason") or entry.get("code") or entry.get("message"),
				}
			)
	return out


def _extract_raw_preview_targets(preview: dict, raw_simulated: dict) -> list[dict]:
	"""Normalize preview targets across legacy `list[dict]` and source-assignment `list[str]` formats."""
	raw_targets = preview.get("targets") if isinstance(preview.get("targets"), list) else []
	out: list[dict] = []
	for t in raw_targets:
		if isinstance(t, dict):
			out.append(dict(t))
		elif isinstance(t, str) and t.strip():
			u = t.strip()
			out.append({"user": u, "planned": int(raw_simulated.get(u, 0) or 0)})
	return out


def _extract_run_source_meta(row, actual: dict) -> dict:
	return {
		"assignment_mode": row.get("assignment_mode") or actual.get("assignment_mode"),
		"source_group": row.get("source_group") or actual.get("source_group"),
		"source_detail": row.get("source_detail") or actual.get("source_detail"),
		"import_batch": row.get("import_batch") or actual.get("import_batch"),
	}


def _serialize_full_run_item(row, actual, preview, db_assigned_by_run=None, active_owned_by_run=None):
	raw_assigned = _extract_raw_assigned_map(actual)
	assigned_map = dict(raw_assigned)
	if not assigned_map and not raw_assigned and db_assigned_by_run and row.run_id in db_assigned_by_run:
		assigned_map = dict(db_assigned_by_run[row.run_id])
	active_owned_map = dict((active_owned_by_run or {}).get(row.run_id) or {})
	raw_skipped = _extract_raw_skipped_list(actual)
	raw_simulated_src = (
		preview.get("simulated")
		if isinstance(preview.get("simulated"), dict)
		else (preview.get("per_user_counts") if isinstance(preview.get("per_user_counts"), dict) else {})
	)
	raw_simulated = {str(u): int(v or 0) for u, v in raw_simulated_src.items() if u}
	raw_targets = _extract_raw_preview_targets(preview, raw_simulated)
	raw_excluded = (
		preview.get("excluded_assignees") if isinstance(preview.get("excluded_assignees"), list) else []
	)

	preview_matched = (
		int(preview["total_matched"] or 0)
		if "total_matched" in preview
		else int(preview.get("eligible_count", 0) or 0)
	)
	actual_matched = (
		int(actual["total_matched"] or 0)
		if "total_matched" in actual
		else (int(actual["total"] or 0) if "total" in actual else None)
	)
	total_val = actual_matched if actual_matched is not None else preview_matched
	excluded_count = int(preview.get("excluded_count", 0) or 0)

	if "created" in actual:
		created_val = int(actual.get("created", 0) or 0)
		assigned_count = created_val
		reassigned_count = 0
	elif "assigned_count" in actual or "reassigned_count" in actual:
		assigned_count = int(actual.get("assigned_count", 0) or 0)
		reassigned_count = int(actual.get("reassigned_count", 0) or 0)
		created_val = assigned_count + reassigned_count
	else:
		created_val = sum(assigned_map.values())
		assigned_count = created_val
		reassigned_count = 0

	if "errors" in actual:
		errors_val = int(actual.get("errors", 0) or 0)
	elif "skipped_count" in actual:
		errors_val = int(actual.get("skipped_count", 0) or 0)
	else:
		errors_val = len(raw_skipped)

	src_meta = _extract_run_source_meta(row, actual)

	return {
		"run_id": row.run_id,
		"campaign": row.campaign,
		"campaign_title": row.campaign_title,
		"campaign_code": row.campaign_code,
		"status": row.status,
		"rule_version": row.rule_version,
		"idempotency_key": row.idempotency_key,
		"selection_fingerprint": row.selection_fingerprint,
		"allocation_semantics": "historical_run_allocation",
		"assignment_mode": src_meta["assignment_mode"],
		"source_group": src_meta["source_group"],
		"source_detail": src_meta["source_detail"],
		"import_batch": src_meta["import_batch"],
		"progress": int(row.progress or 0),
		"total": total_val,
		"total_matched": total_val,
		"created": created_val,
		"assigned_count": assigned_count,
		"reassigned_count": reassigned_count,
		"errors": errors_val,
		"skipped_count": errors_val,
		"assigned": assigned_map,
		"active_owned": active_owned_map,
		"active_owned_total": sum(active_owned_map.values()),
		"skipped": raw_skipped,
		"preview": {
			"eligible_count": preview_matched,
			"total_matched": preview_matched,
			"excluded_count": excluded_count,
			"targets": raw_targets,
			"simulated": raw_simulated,
			"excluded_assignees": [dict(e) for e in raw_excluded if isinstance(e, dict)],
		},
		"created_at": row.created_at,
		"started_at": row.started_at,
		"finished_at": row.finished_at,
		"error": row.error,
	}


def _serialize_bod_run_item(
	row, actual, preview, *, row_index: int, db_assigned_by_run=None, active_owned_by_run=None
):
	"""Strictly redact identifiers (`run_id`, `lead`, `idempotency_key`, `selection_fingerprint`, `import_batch`) and staff emails for BOD (`M4-01`)."""
	full = _serialize_full_run_item(
		row,
		actual,
		preview,
		db_assigned_by_run=db_assigned_by_run,
		active_owned_by_run=active_owned_by_run,
	)
	assignee_count = sum(1 for v in (full.get("assigned") or {}).values() if int(v or 0) > 0)
	return {
		"row_index": row_index,
		"run_id": None,
		"campaign": None,
		"campaign_title": full["campaign_title"],
		"campaign_code": full["campaign_code"],
		"status": full["status"],
		"rule_version": full["rule_version"],
		"idempotency_key": None,
		"selection_fingerprint": None,
		"allocation_semantics": full["allocation_semantics"],
		"assignment_mode": full["assignment_mode"],
		"source_group": full["source_group"],
		"source_detail": full["source_detail"],
		"import_batch": None,
		"progress": full["progress"],
		"total": full["total"],
		"total_matched": full["total_matched"],
		"created": full["created"],
		"assigned_count": full["assigned_count"],
		"reassigned_count": full["reassigned_count"],
		"errors": full["errors"],
		"skipped_count": full["skipped_count"],
		"assignee_count": assignee_count,
		"assigned": {},
		"active_owned": {},
		"active_owned_total": full["active_owned_total"],
		"skipped": [],
		"preview": {
			"eligible_count": full["preview"]["eligible_count"],
			"total_matched": full["preview"]["total_matched"],
			"excluded_count": full["preview"]["excluded_count"],
			"targets": [],
			"simulated": {},
			"excluded_assignees": [],
		},
		"created_at": full["created_at"],
		"started_at": full["started_at"],
		"finished_at": full["finished_at"],
		"error": None,
	}


def _serialize_team_run_item(
	row,
	actual,
	preview,
	team_users_set,
	team_nodes_set,
	authorized_skipped_leads,
	db_assigned_by_run,
	active_owned_by_run=None,
):
	raw_assigned = _extract_raw_assigned_map(actual)
	scoped_assigned = {u: int(cnt or 0) for u, cnt in raw_assigned.items() if u in team_users_set}
	if not scoped_assigned and not raw_assigned and row.run_id in db_assigned_by_run:
		scoped_assigned = dict(db_assigned_by_run[row.run_id])
	scoped_active_owned = {
		u: int(cnt or 0)
		for u, cnt in ((active_owned_by_run or {}).get(row.run_id) or {}).items()
		if u in team_users_set
	}

	raw_skipped = _extract_raw_skipped_list(actual)
	scoped_skipped = [
		{"lead": entry.get("lead"), "reason": entry.get("reason")}
		for entry in raw_skipped
		if isinstance(entry, dict) and entry.get("lead") in authorized_skipped_leads
	]

	raw_simulated_src = (
		preview.get("simulated")
		if isinstance(preview.get("simulated"), dict)
		else (preview.get("per_user_counts") if isinstance(preview.get("per_user_counts"), dict) else {})
	)
	raw_simulated = {str(u): int(v or 0) for u, v in raw_simulated_src.items() if u}
	raw_targets = _extract_raw_preview_targets(preview, raw_simulated)
	raw_excluded = (
		preview.get("excluded_assignees") if isinstance(preview.get("excluded_assignees"), list) else []
	)

	scoped_targets = [
		{k: v for k, v in t.items() if k in ("user", "weight", "planned")}
		for t in raw_targets
		if isinstance(t, dict) and t.get("user") in team_users_set
	]
	scoped_simulated = {u: int(v or 0) for u, v in raw_simulated.items() if u in team_users_set}
	scoped_excluded = [
		dict(e) for e in raw_excluded if isinstance(e, dict) and e.get("user") in team_users_set
	]

	is_private_team_campaign = bool(row.campaign_team_scope and row.campaign_team_scope in team_nodes_set)
	is_own_campaign_free_run = bool(
		not row.campaign
		and (
			(row.get("run_team_scope") and row.get("run_team_scope") in team_nodes_set)
			or (row.get("requested_by") and row.get("requested_by") in team_users_set)
		)
	)
	is_private_team_run = is_private_team_campaign or is_own_campaign_free_run

	preview_matched = (
		int(preview["total_matched"] or 0)
		if "total_matched" in preview
		else int(preview.get("eligible_count", 0) or 0)
	)
	actual_matched = (
		int(actual["total_matched"] or 0)
		if "total_matched" in actual
		else (int(actual["total"] or 0) if "total" in actual else None)
	)

	if raw_simulated:
		scoped_planned = sum(scoped_simulated.values())
	elif raw_targets:
		scoped_planned = sum(int(t.get("planned") or 0) for t in scoped_targets)
	elif is_private_team_run:
		scoped_planned = preview_matched
	else:
		scoped_planned = 0

	scoped_preview = {
		"eligible_count": scoped_planned,
		"total_matched": scoped_planned,
		"excluded_count": (int(preview.get("excluded_count", 0) or 0) if is_private_team_run else 0),
		"targets": scoped_targets,
		"simulated": scoped_simulated,
		"excluded_assignees": scoped_excluded,
	}

	created = sum(scoped_assigned.values())
	if is_own_campaign_free_run and "skipped_count" in actual:
		errors = max(len(scoped_skipped), int(actual.get("skipped_count", 0) or 0))
	else:
		errors = len(scoped_skipped)
	processed = created + errors
	norm_status = str(row.status or "").strip().lower()

	if is_private_team_run and actual_matched is not None and not raw_simulated and not raw_targets:
		total_val = actual_matched
		progress_val = min(int(row.progress or processed), total_val) if total_val > 0 else processed
	elif is_private_team_run and not raw_simulated and not raw_targets and not actual:
		total_val = scoped_planned
		raw_prog = int(row.progress or 0)
		progress_val = min(raw_prog, total_val) if total_val > 0 else raw_prog
	elif norm_status == "completed":
		total_val = processed
		progress_val = processed
	elif norm_status == "completed_with_errors":
		total_val = max(scoped_planned, processed)
		progress_val = processed
	else:
		total_val = max(scoped_planned, processed)
		progress_val = min(processed, total_val) if total_val > 0 else processed

	src_meta = _extract_run_source_meta(row, actual)
	assigned_count = (
		int(actual.get("assigned_count", 0) or 0)
		if is_own_campaign_free_run and "assigned_count" in actual
		else created
	)
	reassigned_count = (
		int(actual.get("reassigned_count", 0) or 0)
		if is_own_campaign_free_run and "reassigned_count" in actual
		else 0
	)

	return {
		"run_id": row.run_id,
		"campaign": row.campaign,
		"campaign_title": row.campaign_title,
		"campaign_code": row.campaign_code,
		"status": row.status,
		"rule_version": row.rule_version,
		"idempotency_key": row.idempotency_key,
		"selection_fingerprint": row.selection_fingerprint,
		"allocation_semantics": "historical_run_allocation",
		"assignment_mode": src_meta["assignment_mode"],
		"source_group": src_meta["source_group"],
		"source_detail": src_meta["source_detail"],
		"import_batch": src_meta["import_batch"] if is_private_team_run else None,
		"progress": progress_val,
		"total": total_val,
		"total_matched": total_val,
		"created": created,
		"assigned_count": assigned_count,
		"reassigned_count": reassigned_count,
		"errors": errors,
		"skipped_count": errors,
		"assigned": scoped_assigned,
		"active_owned": scoped_active_owned,
		"active_owned_total": sum(scoped_active_owned.values()),
		"skipped": scoped_skipped,
		"preview": scoped_preview,
		"created_at": row.created_at,
		"started_at": row.started_at,
		"finished_at": row.finished_at,
		"error": row.error if (is_private_team_run or norm_status == "failed") else None,
	}


@frappe.whitelist(methods=["GET"])
def runs(page=1, page_size=20, campaign=None, status=None, run_id=None):
	"""The distribution runs of the caller's scope, newest first."""
	actor = frappe.session.user
	_require_read(actor)

	page_num, limit, offset = parse_pagination(page, page_size)
	campaign_val = parse_optional_str(campaign, "The campaign must be a string.")
	run_id_val = parse_optional_str(run_id, "The run id must be a string.")
	status_val = parse_optional_str(status)

	can_lookup = _is_system(actor) or bool(_roles(actor) & LOOKUP_ROLES)
	can_distribute = _is_system(actor) or bool(_roles(actor) & DISTRIBUTE_ROLES)
	is_bod = _is_bod_viewer(actor)

	scope = reporting._scope(actor)
	nodes = reporting._scope_team_nodes(scope)
	team_users: list[str] = reporting._team_users(scope["user"]) if scope["scope"] == "team" else []

	has_run_ts = frappe.db.has_column("CSKH Distribution Run", "team_scope")
	has_run_req_by = frappe.db.has_column("CSKH Distribution Run", "requested_by")
	has_run_src_grp = frappe.db.has_column("CSKH Distribution Run", "source_group")
	has_run_src_det = frappe.db.has_column("CSKH Distribution Run", "source_detail")
	has_run_batch = frappe.db.has_column("CSKH Distribution Run", "import_batch")
	has_run_mode = frappe.db.has_column("CSKH Distribution Run", "assignment_mode")

	clauses = []
	params = []
	if run_id_val:
		clauses.append("r.name = %s")
		params.append(run_id_val)
	if campaign_val:
		clauses.append("r.campaign = %s")
		params.append(campaign_val)
	if status_val:
		clauses.append("r.status = %s")
		params.append(status_val)
	if nodes is not None:
		if not nodes:
			return {
				"items": [],
				"total": 0,
				"page": page_num,
				"page_size": limit,
				"can_lookup": can_lookup,
				"can_distribute": can_distribute,
				"allow_pii": not is_bod,
				"pii_redacted": is_bod,
				"as_of": now_datetime(),
			}
		placeholders = ",".join(["%s"] * len(nodes))
		scope_branches = [
			"(r.campaign in (select cskh_scope_campaign.name from `tabCSKH Campaign` cskh_scope_campaign "
			"where cskh_scope_campaign.team_scope is null "
			f"or cskh_scope_campaign.team_scope in ({placeholders})))"
		]
		scope_params: list = list(nodes)

		# M4-01: Include campaign-free (`campaign IS NULL` / `''`) source-assignment runs belonging to this team
		cf_parts: list[str] = []
		cf_params: list = []
		if has_run_ts:
			cf_parts.append(f"r.team_scope in ({placeholders})")
			cf_params.extend(nodes)
		if has_run_req_by and team_users:
			u_ph = ",".join(["%s"] * len(team_users))
			cf_parts.append(f"r.requested_by in ({u_ph})")
			cf_params.extend(team_users)
		if team_users:
			u_ph = ",".join(["%s"] * len(team_users))
			if frappe.db.table_exists("CSKH Assignment History"):
				cf_parts.append(
					"exists (select 1 from `tabCSKH Assignment History` h_sc "
					f"where h_sc.distribution_run = r.name and h_sc.to_user in ({u_ph}))"
				)
				cf_params.extend(team_users)
			cf_parts.append(
				"exists (select 1 from `tabCSKH Work Item` wi_sc "
				f"where wi_sc.allocation_run = r.name and wi_sc.assigned_to in ({u_ph}))"
			)
			cf_params.extend(team_users)
		if cf_parts:
			scope_branches.append(f"(coalesce(r.campaign, '') = '' and ({' or '.join(cf_parts)}))")
			scope_params.extend(cf_params)

		clauses.append("(" + " or ".join(scope_branches) + ")")
		params.extend(scope_params)

	opt_run_cols = ", ".join(
		[
			"r.team_scope as run_team_scope" if has_run_ts else "null as run_team_scope",
			"r.requested_by as requested_by" if has_run_req_by else "null as requested_by",
			"r.source_group as source_group" if has_run_src_grp else "null as source_group",
			"r.source_detail as source_detail" if has_run_src_det else "null as source_detail",
			"r.import_batch as import_batch" if has_run_batch else "null as import_batch",
			"r.assignment_mode as assignment_mode" if has_run_mode else "null as assignment_mode",
		]
	)

	where = (" where " + " and ".join(clauses)) if clauses else ""
	total = frappe.db.sql(
		f"select count(*) from `tabCSKH Distribution Run` r{where}",
		tuple(params),
	)[0][0]
	rows = frappe.db.sql(
		"select r.name as run_id, r.campaign as campaign, r.status as status, "
		"r.rule_version as rule_version, r.idempotency_key as idempotency_key, "
		"r.selection_fingerprint as selection_fingerprint, r.progress as progress, "
		"r.creation as created_at, r.started_at as started_at, r.finished_at as finished_at, "
		"r.preview_json as preview_json, r.actual_json as actual_json, r.error as error, "
		f"{opt_run_cols}, "
		"c.title as campaign_title, c.code as campaign_code, c.team_scope as campaign_team_scope "
		"from `tabCSKH Distribution Run` r "
		"left join `tabCSKH Campaign` c on c.name = r.campaign"
		f"{where} order by r.creation desc limit %s offset %s",
		(*tuple(params), limit, offset),
		as_dict=True,
	)

	parsed_rows = [(row, _parse_actual(row), _parse_preview(row)) for row in rows]
	page_run_ids = [row.run_id for row, _actual, _preview in parsed_rows if row.run_id]

	items = []
	if scope["scope"] == "team":
		team_users_set = set(team_users)
		team_nodes_set = set(nodes or [])

		candidate_skipped_leads = set()
		fallback_run_ids = []
		for row, actual, _preview in parsed_rows:
			for entry in _extract_raw_skipped_list(actual):
				if entry.get("lead"):
					candidate_skipped_leads.add(entry["lead"])
			raw_assigned = _extract_raw_assigned_map(actual)
			if not raw_assigned and str(row.status or "").strip().lower() != "planned":
				fallback_run_ids.append(row.run_id)

		authorized_skipped_leads = filter_team_authorized_leads(scope, candidate_skipped_leads)
		db_assigned_by_run = _db_team_assigned_by_run(fallback_run_ids, team_users)
		active_owned_by_run = _db_active_owned_by_run(page_run_ids, scope_users=team_users)

		for row, actual, preview in parsed_rows:
			items.append(
				_serialize_team_run_item(
					row,
					actual,
					preview,
					team_users_set,
					team_nodes_set,
					authorized_skipped_leads,
					db_assigned_by_run,
					active_owned_by_run=active_owned_by_run,
				)
			)
	else:
		fallback_run_ids = [
			row.run_id
			for row, actual, _preview in parsed_rows
			if not _extract_raw_assigned_map(actual) and str(row.status or "").strip().lower() != "planned"
		]
		db_assigned_by_run = _db_historical_assigned_by_run(fallback_run_ids, scope_users=None)
		active_owned_by_run = _db_active_owned_by_run(page_run_ids, scope_users=None)
		for idx, (row, actual, preview) in enumerate(parsed_rows, start=offset + 1):
			if is_bod:
				items.append(
					_serialize_bod_run_item(
						row,
						actual,
						preview,
						row_index=idx,
						db_assigned_by_run=db_assigned_by_run,
						active_owned_by_run=active_owned_by_run,
					)
				)
			else:
				items.append(
					_serialize_full_run_item(
						row,
						actual,
						preview,
						db_assigned_by_run=db_assigned_by_run,
						active_owned_by_run=active_owned_by_run,
					)
				)

	return {
		"items": items,
		"total": total,
		"page": page_num,
		"page_size": limit,
		# Whether the caller may open the **frozen** lookup of a single run
		# (`crm_cskh.api.distribution.get_run`): the page only offers the
		# lookup to a caller the contract grants it to.
		"can_lookup": can_lookup,
		# Whether the caller may **distribute** (the grant of the frozen
		# preview / execute): the page only offers the retry of a failed run
		# to a caller that may run a new distribution.
		"can_distribute": can_distribute,
		"allow_pii": not is_bod,
		"pii_redacted": is_bod,
		"as_of": now_datetime(),
	}
