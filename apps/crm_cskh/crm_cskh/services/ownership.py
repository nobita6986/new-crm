"""Atomic ownership service: the only mutation gateway for P1 assignments.

P1 7.6 requires that assign / reassign / revoke all go through one service
that enforces permission, transaction, locking, idempotency and audit.

ADR-P1-05 fixes the order of operations inside a single transaction:

    lock work item -> check expected owner -> update work item ->
    close the old ownership interval and open a history event ->
    sync `CRM Lead.lead_owner` -> sync ToDo -> sync DocShare -> commit

Two upstream behaviours make the ToDo step dangerous and are handled here:

  * `crm/api/todo.py::after_insert` sets `CRM Lead.lead_owner` from
    `ToDo.allocated_to`;
  * `crm/api/todo.py::clear_owner_on_unassign` clears `lead_owner` when a ToDo
    is cancelled.

The owner is therefore re-asserted after the old ToDo is cancelled, and the
result is asserted before the transaction commits.

> **Implementation note (P1):** the service writes with `frappe.db.set_value`
> and creates the `ToDo` document directly instead of going through
> `frappe.desk.form.assign_to.add`. The upstream helper runs a full
> `check_permission()` on the parent document and `frappe.share.add_docshare`
> runs `check_share_permission()`; a `CSKH CRM Admin` legitimately has
> neither the generic `CRM Lead` write right nor the `share` right (ADR-005
> P0, ADR-P1-07 §3.1). The ownership service is the controlled path, so it
> performs the same operations itself inside its own transaction.
"""

import json
import re

import frappe
from frappe.utils import cint, now_datetime

from crm_cskh.api._params import parse_bool, parse_optional_str
from crm_cskh.p1_models import OWNED_ACTIVE_WORK_ITEM_STATES
from crm_cskh.p2_models import sanitize_note_text
from crm_cskh.services import eligibility
from crm_cskh.services.errors import Conflict, DoNotContact, Forbidden, InvalidRequest, NotFound

REASSIGN = "reassign"
REVOKE = "revoke"
ASSIGN = "assign"

ROLE_ADMIN = "CSKH CRM Admin"

_LEGACY_HASH_PREFIX_RE = re.compile(r"^\[H:([0-9a-fA-F]{16})\]\s*")
_DIST_RUN_LABEL_RE = re.compile(r"^Distribution run [A-Za-z0-9._:-]+$")
_STATIC_NEUTRAL_REASONS = frozenset(
	(
		"Giao phụ trách",
		"Initial assignment",
		"Chuyển người phụ trách",
		"Thu hồi về hàng đợi",
		"Thu hồi phân công",
		"Tự động đóng Work Item do người liên hệ yêu cầu ngừng liên hệ (DNC)",
		"Tự động đóng Work Item do khách yêu cầu ngừng liên hệ (DNC)",
		"Đóng Work Item (dữ liệu sai/trùng)",
		"Đóng Work Item",
		"Mở lại Work Item (ghi đè DNC có phê duyệt)",
		"Mở lại Work Item",
	)
)


def extract_legacy_hash_prefix(text: str | None) -> tuple[str, str]:
	"""Split any legacy `[H:<16hex>] ` idempotency tag out of a display string (`F-P2-01`)."""
	raw = (text or "").strip()
	if not raw:
		return "", ""
	match = _LEGACY_HASH_PREFIX_RE.match(raw)
	if not match:
		return "", raw
	return match.group(1).lower(), raw[match.end() :].strip()


def strip_legacy_hash_prefix(text: str | None) -> str:
	"""Return `text` guaranteed free of any `[H:<16hex>]` idempotency prefix."""
	return extract_legacy_hash_prefix(text)[1]


def is_neutral_public_history_reason(text: str | None) -> bool:
	"""True when `text` is a non-PII neutral public action label safe at `permlevel = 0`."""
	val = (text or "").strip()
	if not val:
		return False
	return val in _STATIC_NEUTRAL_REASONS or bool(_DIST_RUN_LABEL_RE.match(val))


def public_history_reason(
	action: str,
	*,
	distribution_run: str | None = None,
	return_to_pool: bool = True,
	is_dnc: bool = False,
	close_category: str = "normal",
	override_dnc: bool = False,
) -> str:
	"""Canonical neutral `permlevel = 0` label for `CSKH Assignment History.reason` (`F-P2-01`)."""
	act = (action or ASSIGN).strip().lower()
	if act == ASSIGN:
		if distribution_run:
			return f"Distribution run {distribution_run}"
		return "Giao phụ trách"
	if act == REASSIGN:
		return "Chuyển người phụ trách"
	if act == REVOKE:
		return "Thu hồi về hàng đợi" if return_to_pool else "Thu hồi phân công"
	if act == "close":
		if is_dnc:
			return "Tự động đóng Work Item do người liên hệ yêu cầu ngừng liên hệ (DNC)"
		if close_category == "invalid_or_duplicate":
			return "Đóng Work Item (dữ liệu sai/trùng)"
		return "Đóng Work Item"
	if act == "reopen":
		if override_dnc:
			return "Mở lại Work Item (ghi đè DNC có phê duyệt)"
		return "Mở lại Work Item"
	return "Cập nhật phân công"


def public_history_reason_from_row(row: dict) -> str:
	"""Project a guaranteed neutral public `reason` for `CSKH BOD Viewer` (`F-P2-01`)."""
	raw_reason = (row.get("reason") or "").strip()
	if is_neutral_public_history_reason(raw_reason):
		return raw_reason
	act = (row.get("action") or ASSIGN).strip().lower()
	dist_run = row.get("distribution_run") if act == ASSIGN else None
	event_id = str(row.get("event_id") or "")
	return public_history_reason(
		act,
		distribution_run=dist_run,
		is_dnc=event_id.startswith("close-att:") and "DNC" in raw_reason,
	)


def display_history_reason(row: dict) -> str:
	"""Project operator-readable audit reason for authorized actors (`Admin` / `Leader` / `Staff`)."""
	priv = strip_legacy_hash_prefix(row.get("private_reason"))
	if priv:
		return priv
	pub = strip_legacy_hash_prefix(row.get("reason"))
	if pub:
		return pub
	return public_history_reason_from_row(row)


def matches_history_payload_hash(existing_row: dict, req_hash: str) -> bool:
	"""Compare `req_hash` against `payload_hash` (64-hex or migrated 16-hex prefix) or legacy `[H:...]`.

	Preserves `409 IDEMPOTENCY_CONFLICT` across both new rows and migrated pre-fix rows (`F-P2-01`).
	"""
	stored_hash = str(existing_row.get("payload_hash") or "").strip().lower()
	if stored_hash:
		if len(stored_hash) == 64:
			return stored_hash == req_hash.lower()
		if len(stored_hash) == 16:
			return req_hash.lower().startswith(stored_hash)
		return stored_hash == req_hash.lower()
	for candidate in (existing_row.get("private_reason"), existing_row.get("reason")):
		legacy_hex, _ = extract_legacy_hash_prefix(candidate)
		if legacy_hex:
			return req_hash.lower().startswith(legacy_hex)
	return True


def _is_system(user=None):
	user = user or frappe.session.user
	return user == "Administrator" or "System Manager" in frappe.get_roles(user)


def _has_role(user, *roles):
	return bool(set(roles) & set(frappe.get_roles(user)))


def is_admin_actor(actor=None) -> bool:
	"""True when `actor` has system-wide CSKH CRM Admin / System Manager privilege."""
	user = actor or frappe.session.user
	return bool(_is_system(user) or _has_role(user, ROLE_ADMIN))


def get_manager_hierarchy_bounds(actor: str) -> list[tuple[int, int]]:
	"""Return all active `(lft, rgt)` intervals owned by `actor` in `CRM Sales Hierarchy`."""
	if not actor or not frappe.db.table_exists("CRM Sales Hierarchy"):
		return []
	has_enabled = frappe.db.has_column("CRM Sales Hierarchy", "enabled")
	enabled_cond = "and coalesce(`enabled`, 1) = 1" if has_enabled else ""
	rows = frappe.db.sql(
		f"""
		select `lft`, `rgt`
		from `tabCRM Sales Hierarchy`
		where `user` = %s
		  {enabled_cond}
		  and `lft` is not null
		  and `rgt` is not null
		order by `lft` asc, `rgt` desc
		""",
		(actor,),
		as_dict=True,
	)
	return [(int(r["lft"]), int(r["rgt"])) for r in (rows or [])]


def get_manager_hierarchy_users(
	actor: str, *, enabled_only: bool = True
) -> tuple[list[tuple[int, int]], set[str]]:
	"""Return `(bounds, users)` inside `actor`'s `CRM Sales Hierarchy` subtree(s)."""
	bounds = get_manager_hierarchy_bounds(actor)
	if not bounds:
		return [], set()
	range_clauses: list[str] = []
	params: list[object] = []
	for lft, rgt in bounds:
		range_clauses.append("(h.`lft` >= %s and h.`rgt` <= %s)")
		params.extend([lft, rgt])
	has_enabled = frappe.db.has_column("CRM Sales Hierarchy", "enabled")
	h_enabled_cond = "and coalesce(h.`enabled`, 1) = 1" if has_enabled else ""
	u_enabled_cond = "and u.`enabled` = 1" if enabled_only else ""
	rows = frappe.db.sql(
		f"""
		select distinct h.`user`
		from `tabCRM Sales Hierarchy` h
		inner join `tabUser` u on u.`name` = h.`user`
		where ({" or ".join(range_clauses)})
		  and h.`user` is not null
		  and h.`user` != ''
		  {h_enabled_cond}
		  {u_enabled_cond}
		""",
		tuple(params),
		as_dict=True,
	)
	users = {str(r["user"]) for r in (rows or []) if r.get("user")}
	if not enabled_only or frappe.db.get_value("User", actor, "enabled"):
		users.add(actor)
	return bounds, users


def hierarchy_node_in_bounds(node_name: str | None, bounds: list[tuple[int, int]]) -> bool:
	"""True when `CRM Sales Hierarchy` node `node_name` falls within any interval in `bounds`."""
	if not node_name or not bounds or not frappe.db.table_exists("CRM Sales Hierarchy"):
		return False
	range_clauses = " or ".join("(`lft` >= %s and `rgt` <= %s)" for _ in bounds)
	params: list[object] = [node_name]
	for lft, rgt in bounds:
		params.extend([lft, rgt])
	rows = frappe.db.sql(
		f"select 1 from `tabCRM Sales Hierarchy` where `name` = %s and ({range_clauses})",
		tuple(params),
	)
	return bool(rows)


def _require_actor_permission(actor, action):
	"""Enforce role permission by mutation action.

	* `assign` and `revoke`: strictly Admin-only (`Administrator`, `System Manager`, `CSKH CRM Admin`).
	* `reassign`: Admin system-wide, or `Sales Manager` anchored in `CRM Sales Hierarchy`.
	"""
	if is_admin_actor(actor):
		return
	if action == REASSIGN:
		if _has_role(actor, "Sales Manager"):
			if get_manager_hierarchy_bounds(actor):
				return
			raise Forbidden(
				"Tài khoản Quản lý chưa được gán vào cây CRM Sales Hierarchy nên không thể chuyển phụ trách."
			)
		raise Forbidden("Bạn không có quyền chuyển người phụ trách hồ sơ.")
	if action == REVOKE:
		raise Forbidden("Thu hồi phân công chỉ dành cho Quản trị viên hệ thống (Admin).")
	raise Forbidden("This action requires the CRM Admin business role.")


def _require_target_eligibility(target_user):
	target_user = parse_optional_str(target_user, "The target user must be a string.")
	if not target_user:
		raise InvalidRequest("A target user is required.")
	if not frappe.db.get_value("User", target_user, "enabled"):
		raise InvalidRequest("The target user is disabled.")
	if "Sales User" not in frappe.get_roles(target_user):
		raise InvalidRequest("The target user must be a Sales User.")
	return target_user


def _lock_work_item(work_item):
	"""Row-lock the work item so two mutators cannot interleave."""
	rows = frappe.db.sql(
		"select name, campaign, lead, status, revision, assigned_to, assigned_at, "
		"open_callback_task, next_action_due "
		"from `tabCSKH Work Item` where name = %s for update",
		(work_item,),
		as_dict=True,
	)
	if not rows:
		raise NotFound("The work item does not exist.")
	return rows[0]


def _capacity_usage(campaign, user):
	"""Number of active owned work items (`assigned`, `in_progress`, `on_hold`) of `user` inside `campaign`."""
	if callable(getattr(frappe.db, "count", None)):
		return frappe.db.count(
			"CSKH Work Item",
			{
				"campaign": campaign,
				"assigned_to": user,
				"status": ["in", list(OWNED_ACTIVE_WORK_ITEM_STATES)],
			},
		)
	rows = frappe.db.sql(
		"select count(*) from `tabCSKH Work Item` "
		"where `campaign` = %s and `assigned_to` = %s and `status` in ('assigned', 'in_progress', 'on_hold')",
		(campaign, user),
	)
	return int(rows[0][0] or 0) if rows and rows[0] else 0


def _capacity_limit(campaign, user):
	rules = frappe.db.get_all(
		"CSKH Assignment Rule",
		filters={"campaign": campaign, "user": user},
		fields=["capacity_limit", "enabled", "version"],
	)
	if not rules:
		return 0
	latest_version = max((int(row.version or 1) for row in rules), default=1)
	enabled_latest = [
		row for row in rules if int(row.version or 1) == latest_version and int(row.enabled or 0)
	]
	if not enabled_latest:
		return 0
	# 0 means unlimited (P1 5.2).
	return max(int(row.capacity_limit or 0) for row in enabled_latest)


def _require_campaign_target_eligibility(campaign, target_user):
	"""Enforce campaign status, `team_scope` subtree, latest rule state, and capacity (P1 7.1, 7.2, 7.6)."""
	target_user = _require_target_eligibility(target_user)
	if not campaign:
		return target_user
	campaign_doc = frappe.db.get_value(
		"CSKH Campaign",
		campaign,
		["name", "status", "team_scope"],
		as_dict=True,
	)
	if not campaign_doc:
		raise NotFound("The campaign does not exist.")
	if campaign_doc.status == "Closed":
		raise Conflict("The campaign is closed and cannot accept ownership changes.", code="CONFLICT")

	allowed_users, allowed_nodes = eligibility.campaign_team_scope_members(campaign_doc.team_scope)
	if allowed_users is not None and target_user not in allowed_users:
		raise InvalidRequest("The target user is outside the campaign team scope.")

	user_rules = frappe.db.get_all(
		"CSKH Assignment Rule",
		filters={"campaign": campaign, "user": target_user},
		fields=["name", "team", "weight", "capacity_limit", "enabled", "version"],
	)
	if user_rules:
		latest_version = max((int(row.version or 1) for row in user_rules), default=1)
		latest_rows = [row for row in user_rules if int(row.version or 1) == latest_version]
		enabled_latest = [row for row in latest_rows if int(row.enabled or 0)]
		if not enabled_latest:
			raise InvalidRequest("The target user's assignment rule is disabled in this campaign.")
		if max((int(row.weight or 0) for row in enabled_latest), default=0) <= 0:
			raise InvalidRequest("The target user has no positive assignment weight in this campaign.")
		if allowed_nodes is not None:
			for row in enabled_latest:
				if row.team and row.team not in allowed_nodes:
					raise InvalidRequest(
						"The target user's assignment rule is outside the campaign team scope."
					)
		limit = max((int(row.capacity_limit or 0) for row in enabled_latest), default=0)
		if limit > 0:
			used = _capacity_usage(campaign, target_user)
			if used + 1 > limit:
				raise Conflict(
					"The target user has no remaining capacity.",
					code="CAPACITY_EXCEEDED",
					details={"capacity_limit": limit, "used": used},
				)
	return target_user


def _original_distribution_run(work_item):
	"""Return the distribution run that produced the **original** assignment.

	A manual transfer has no run of its own. The audit trail must then keep
	the source of the *original* assignment, so the history never claims that
	a manual transfer came from a run it did not belong to (L-08).

	The source is read from the **first `assign` event** of the work item: the
	`CSKH Work Item.allocation_run` field is only written by the distribution
	engine, so a work item that was assigned through the ownership service
	would otherwise lose its source (L-08).
	"""
	row = frappe.db.get_value(
		"CSKH Assignment History",
		{"work_item": work_item, "action": ASSIGN},
		["distribution_run", "event_at", "creation"],
		order_by="event_at asc",
		as_dict=True,
	)
	if row and row.distribution_run:
		return row.distribution_run
	return frappe.db.get_value("CSKH Work Item", work_item, "allocation_run")


def _event_id(request_id, work_item, action):
	"""A deterministic, unique event id so a retry is idempotent."""
	return f"{action}:{work_item}:{request_id}"


def _find_history_event(event_id):
	return frappe.db.get_value("CSKH Assignment History", {"event_id": event_id}, "name")


def _close_open_interval(work_item, ended_at):
	"""Close the currently open ownership interval of a work item."""
	open_event = frappe.db.get_value(
		"CSKH Assignment History",
		{"work_item": work_item, "ownership_end": ["is", "not set"]},
		["name", "to_user", "ownership_start"],
		order_by="event_at desc",
		as_dict=True,
	)
	if not open_event:
		return None
	frappe.db.set_value(
		"CSKH Assignment History",
		open_event.name,
		{"ownership_end": ended_at},
		update_modified=False,
	)
	return open_event


def _insert_history(doc):
	from crm_cskh.services import runtime_cache

	history = frappe.get_doc(doc)
	history.insert(ignore_permissions=True)
	runtime_cache.bump_cache_domain(runtime_cache.DOMAIN_ASSIGNMENT_HISTORY)
	return history


def _sync_lead_owner(lead, owner):
	"""Set the CRM Lead owner inside the current transaction.

	`frappe.db.set_value` is used on purpose: the upstream `CRM Lead.validate`
	would call `assign_agent` / `share_with_agent`, creating a ToDo and a
	DocShare outside the controlled order of this service (ADR-P1-05 2.2).
	"""
	if not lead:
		return
	frappe.db.set_value("CRM Lead", lead, "lead_owner", owner, update_modified=False)


_CHILD_LEAD_SHARE_SPECS = (
	("CRM Call Log", "reference_doctype", "reference_docname"),
	("CRM Task", "reference_doctype", "reference_docname"),
	("FCRM Note", "reference_doctype", "reference_docname"),
	("File", "attached_to_doctype", "attached_to_name"),
)


def _lead_docshares(lead):
	return frappe.db.get_all(
		"DocShare",
		filters={"share_doctype": "CRM Lead", "share_name": lead},
		fields=["name", "user"],
	)


def _purge_stale_child_docshares(lead, keep_set):
	if not lead:
		return
	active_share_dts = {
		r[0]
		for r in frappe.db.sql(
			"SELECT DISTINCT share_doctype FROM `tabDocShare` "
			"WHERE share_doctype IN ('CRM Call Log', 'CRM Task', 'FCRM Note', 'File')"
		)
	}
	if not active_share_dts:
		return
	for child_dt, dt_col, name_col in _CHILD_LEAD_SHARE_SPECS:
		if child_dt not in active_share_dts or not frappe.db.table_exists(child_dt):
			continue
		child_names = frappe.db.get_all(
			child_dt,
			filters={dt_col: "CRM Lead", name_col: lead},
			pluck="name",
		)
		if not child_names:
			continue
		for share in frappe.db.get_all(
			"DocShare",
			filters={"share_doctype": child_dt, "share_name": ["in", child_names]},
			fields=["name", "user"],
		):
			if share.user not in keep_set:
				frappe.db.delete("DocShare", {"name": share.name})


def _sync_docshares(lead, keep_users):
	"""Grant the share to the current owner and revoke every other share (`S13`, `S14`).

	P0 already removes stale shares when the owner changes
	(`permissions.py::clear_stale_lead_shares`); the ownership service repeats
	the cleanup inside its own transaction (including linked child documents)
	so a revoked owner cannot keep reading the lead or its activities (T1-16, SEC-06).
	"""
	if not lead:
		return
	keep = set(keep_users or [])
	for share in _lead_docshares(lead):
		if share.user not in keep:
			frappe.db.delete("DocShare", {"name": share.name})
	_purge_stale_child_docshares(lead, keep)
	for user in keep:
		if not frappe.db.exists("DocShare", {"user": user, "share_name": lead, "share_doctype": "CRM Lead"}):
			frappe.share.add_docshare(
				"CRM Lead",
				lead,
				user,
				read=1,
				write=1,
				submit=0,
				share=0,
				flags={"ignore_share_permission": True},
			)


def _todo_for(lead, user):
	return frappe.db.get_value(
		"ToDo",
		{"reference_type": "CRM Lead", "reference_name": lead, "allocated_to": user, "status": "Open"},
		"name",
	)


def _cancel_stale_lead_todos(lead, keep_user=None):
	"""Cancel ALL `Open` `ToDo` rows on `lead` that do not belong to `keep_user` (`S14`)."""
	if not lead:
		return 0
	open_rows = frappe.db.get_all(
		"ToDo",
		filters={"reference_type": "CRM Lead", "reference_name": lead, "status": "Open"},
		fields=["name", "allocated_to"],
	)
	cancelled = 0
	for row in open_rows:
		if keep_user is None or row.allocated_to != keep_user:
			frappe.db.set_value("ToDo", row.name, "status", "Cancelled", update_modified=False)
			cancelled += 1
	return cancelled


def _create_todo(lead, user, description):
	"""Create the assignment ToDo of the new owner.

	The `ToDo` is created directly (not through `frappe.desk.form.assign_to`)
	because the upstream helper requires a generic `CRM Lead` permission that
	the CRM Admin business role deliberately does not have. The upstream
	`crm.api.todo.after_insert` hook still runs and mirrors `allocated_to` into
	`lead_owner`; the caller re-asserts the owner afterwards.
	"""
	todo = frappe.get_doc(
		{
			"doctype": "ToDo",
			"allocated_to": user,
			"reference_type": "CRM Lead",
			"reference_name": lead,
			"description": description,
			"priority": "Medium",
			"status": "Open",
			"assigned_by": frappe.session.user,
		}
	)
	todo.insert(ignore_permissions=True)
	return todo.name


def _cancel_todo(todo_name):
	if not todo_name:
		return
	frappe.db.set_value("ToDo", todo_name, "status", "Cancelled", update_modified=False)


def _assert_final_owner(lead, expected_owner):
	"""Assert that only the intended owner still has `DocShare` and `Open` `ToDo` access (`S14`)."""
	shares = [share.user for share in _lead_docshares(lead)]
	unexpected = [user for user in shares if user != expected_owner]
	if unexpected:
		raise Conflict(
			"Unexpected share holders remain after the ownership change.",
			code="CONFLICT",
			details={"unexpected": len(unexpected)},
		)
	open_todo_users = [
		row.allocated_to
		for row in frappe.db.get_all(
			"ToDo",
			filters={"reference_type": "CRM Lead", "reference_name": lead, "status": "Open"},
			fields=["allocated_to"],
		)
	]
	unexpected_todos = [u for u in open_todo_users if u != expected_owner]
	if unexpected_todos:
		raise Conflict(
			"Unexpected open ToDo assignments remain after the ownership change.",
			code="CONFLICT",
			details={"unexpected_todos": len(unexpected_todos)},
		)
	actual_owner = frappe.db.get_value("CRM Lead", lead, "lead_owner")
	if actual_owner != expected_owner:
		raise Conflict(
			"The lead owner does not match the intended owner.",
			code="CONFLICT",
		)
	return {"owner": actual_owner, "shares": shares, "open_todos": open_todo_users}


def assign(work_item, target_user, actor=None, reason=None, request_id=None, distribution_run=None):
	"""Assign a queued work item to `target_user`."""
	actor = actor or frappe.session.user
	_require_actor_permission(actor, ASSIGN)
	work_item = parse_optional_str(work_item, "The work item must be a string.")
	if not work_item:
		raise InvalidRequest("The work item is required.")
	request_id = parse_optional_str(request_id, "The request id must be a string.")
	if not request_id:
		raise InvalidRequest("A request id is required so the action stays idempotent.")
	raw_reason = parse_optional_str(reason, "The reason must be a string.")
	clean_reason = sanitize_note_text(raw_reason, max_length=1000) if raw_reason else ""
	pub_reason = public_history_reason(ASSIGN, distribution_run=distribution_run)
	priv_reason = (
		clean_reason if clean_reason and not is_neutral_public_history_reason(clean_reason) else None
	)

	event_id = _event_id(request_id, work_item, ASSIGN)
	existing = _find_history_event(event_id)
	if existing:
		return {"work_item": work_item, "status": "already_applied", "event": existing}

	item = _lock_work_item(work_item)
	if item.status != "queued":
		raise Conflict(
			"Only a queued work item can be assigned.",
			code="ALREADY_ASSIGNED",
			details={"status": item.status},
		)
	if frappe.db.has_column("CRM Lead", "cskh_do_not_contact") and cint(
		frappe.db.get_value("CRM Lead", item.lead, "cskh_do_not_contact")
	):
		raise DoNotContact("Khách hàng đang ở trạng thái ngừng liên hệ (DNC); không được giao chăm sóc.")
	claim = frappe.db.get_value(
		"CSKH Active Claim",
		{"lead": item.lead},
		["work_item", "campaign"],
		as_dict=True,
	)
	if claim and (claim.work_item != work_item or (claim.campaign or None) != (item.campaign or None)):
		raise Conflict(
			"The customer already has an active claim.",
			code="ALREADY_ASSIGNED",
			details={"campaign": claim.campaign, "work_item": claim.work_item},
		)
	other_assigned = frappe.db.get_value(
		"CSKH Work Item",
		{
			"lead": item.lead,
			"status": ["in", list(OWNED_ACTIVE_WORK_ITEM_STATES)],
			"name": ["!=", work_item],
		},
		["name", "campaign"],
		as_dict=True,
	)
	if other_assigned:
		raise Conflict(
			"The customer is already assigned in another work item.",
			code="ALREADY_ASSIGNED",
			details={"campaign": other_assigned.campaign, "work_item": other_assigned.name},
		)
	if item.campaign:
		from crm_cskh.p1_models import assert_campaign_allows_new_cycle

		assert_campaign_allows_new_cycle(item.campaign)
	target_user = _require_campaign_target_eligibility(item.campaign, target_user)

	now = now_datetime()
	next_revision = max(cint(item.get("revision") or 1), 1)
	assign_updates = {
		"status": "assigned",
		"assigned_to": target_user,
		"assigned_at": now,
		"revision": next_revision,
	}
	if frappe.db.has_column("CSKH Work Item", "active_lead_lock"):
		assign_updates["active_lead_lock"] = item.lead
	frappe.db.set_value(
		"CSKH Work Item",
		work_item,
		assign_updates,
		update_modified=False,
	)

	hist = _insert_history(
		{
			"doctype": "CSKH Assignment History",
			"work_item": work_item,
			"action": ASSIGN,
			"from_user": None,
			"to_user": target_user,
			"actor": actor,
			"event_at": now,
			"reason": pub_reason,
			"private_reason": priv_reason,
			"ownership_start": now,
			"ownership_end": None,
			"event_id": event_id,
			"distribution_run": distribution_run,
		}
	)

	from crm_cskh.services import sla_engine

	sla_engine.on_interval_opened_in_tx(
		work_item=work_item,
		lead=item.lead,
		campaign=item.campaign,
		interval_event=hist.name,
		owner_user=target_user,
		started_at=now,
		actor=actor,
	)

	_sync_lead_owner(item.lead, target_user)
	_cancel_stale_lead_todos(item.lead, keep_user=target_user)
	_sync_docshares(item.lead, [target_user])
	if not _todo_for(item.lead, target_user):
		_create_todo(item.lead, target_user, f"CSKH assignment ({work_item})")
	# The upstream ToDo hook mirrors the allocated user into `lead_owner`; the
	# value is re-asserted so the transaction always ends on the intended owner.
	_sync_lead_owner(item.lead, target_user)
	_assert_final_owner(item.lead, target_user)

	return {"work_item": work_item, "status": "assigned", "owner": target_user}


def transfer_pending_appointments_in_tx(work_item: str, to_user: str) -> dict[str, list[str]]:
	"""Transfer pending `CSKH Interview Appointment` and `CSKH Joining Appointment` owners to `to_user`.

	Concluded appointments (`passed`, `failed`, `no_show`, `canceled`, `joined`) and immutable
	`result_owner` values are preserved untouched.
	"""
	moved_interviews: list[str] = []
	moved_joinings: list[str] = []
	if not work_item or not to_user:
		return {"interviews": moved_interviews, "joinings": moved_joinings}

	from crm_cskh.v6_models import authorized_v6_write

	with authorized_v6_write():
		if frappe.db.table_exists("CSKH Interview Appointment"):
			rows = frappe.db.sql(
				"""
				select `name`
				from `tabCSKH Interview Appointment`
				where `work_item` = %s and `status` in ('pending', 'scheduled')
				for update
				""",
				(work_item,),
				as_dict=True,
			)
			moved_interviews = [str(r["name"]) for r in (rows or [])]
			if moved_interviews:
				frappe.db.sql(
					"""
					update `tabCSKH Interview Appointment`
					set `owner_user` = %s
					where `work_item` = %s and `status` in ('pending', 'scheduled')
					""",
					(to_user, work_item),
				)
		if frappe.db.table_exists("CSKH Joining Appointment"):
			rows = frappe.db.sql(
				"""
				select `name`
				from `tabCSKH Joining Appointment`
				where `work_item` = %s and `status` in ('pending', 'scheduled')
				for update
				""",
				(work_item,),
				as_dict=True,
			)
			moved_joinings = [str(r["name"]) for r in (rows or [])]
			if moved_joinings:
				frappe.db.sql(
					"""
					update `tabCSKH Joining Appointment`
					set `owner_user` = %s
					where `work_item` = %s and `status` in ('pending', 'scheduled')
					""",
					(to_user, work_item),
				)
	return {"interviews": moved_interviews, "joinings": moved_joinings}


def cancel_pending_appointments_on_revoke_in_tx(
	work_item: str,
	actor: str,
	reason: str,
	now=None,
) -> dict[str, list[str]]:
	"""Cancel pending/scheduled `CSKH Interview Appointment` and `CSKH Joining Appointment` rows and clear `owner_user` (`F-NT22-PREP-03`).

	Concluded appointments (`passed`, `failed`, `no_show`, `canceled`, `joined`) and immutable `result_owner` remain untouched.
	"""
	canceled_interviews: list[str] = []
	canceled_joinings: list[str] = []
	if not work_item:
		return {"interviews": canceled_interviews, "joinings": canceled_joinings}

	clean_reason = sanitize_note_text(reason, max_length=500) or "Thu hồi phân công về kho"
	from crm_cskh.v6_models import authorized_v6_write

	with authorized_v6_write():
		if frappe.db.table_exists("CSKH Interview Appointment"):
			rows = frappe.db.sql(
				"""
				select `name`
				from `tabCSKH Interview Appointment`
				where `work_item` = %s and `status` in ('pending', 'scheduled')
				for update
				""",
				(work_item,),
				as_dict=True,
			)
			canceled_interviews = [str(r["name"]) for r in (rows or [])]
			if canceled_interviews:
				frappe.db.sql(
					"""
					update `tabCSKH Interview Appointment`
					set `status` = 'canceled',
					    `attended_at` = null,
					    `owner_user` = null,
					    `outcome_reason` = %s
					where `work_item` = %s and `status` in ('pending', 'scheduled')
					""",
					(clean_reason, work_item),
				)
		if frappe.db.table_exists("CSKH Joining Appointment"):
			rows = frappe.db.sql(
				"""
				select `name`
				from `tabCSKH Joining Appointment`
				where `work_item` = %s and `status` in ('pending', 'scheduled')
				for update
				""",
				(work_item,),
				as_dict=True,
			)
			canceled_joinings = [str(r["name"]) for r in (rows or [])]
			if canceled_joinings:
				frappe.db.sql(
					"""
					update `tabCSKH Joining Appointment`
					set `status` = 'canceled',
					    `owner_user` = null,
					    `outcome_reason` = %s
					where `work_item` = %s and `status` in ('pending', 'scheduled')
					""",
					(clean_reason, work_item),
				)
	return {"interviews": canceled_interviews, "joinings": canceled_joinings}


def record_audit_event_in_tx(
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
	occurred_at=None,
) -> str | None:
	"""Insert an append-only `CSKH Audit Event` row when the v6 audit table is installed."""
	if not frappe.db.table_exists("CSKH Audit Event"):
		return None
	from crm_cskh.v6_models import authorized_v6_write

	with authorized_v6_write():
		doc = frappe.get_doc(
			{
				"doctype": "CSKH Audit Event",
				"entity_type": entity_type,
				"entity_name": entity_name,
				"lead": lead,
				"work_item": work_item,
				"placement": placement,
				"event_type": event_type,
				"actor": actor,
				"occurred_at": occurred_at or now_datetime(),
				"reason": sanitize_note_text(reason, max_length=1000) or "Cập nhật có kiểm soát",
				"before_json": json.dumps(before_obj, ensure_ascii=False, default=str),
				"after_json": json.dumps(after_obj, ensure_ascii=False, default=str),
			}
		).insert(ignore_permissions=True)
		return str(doc.name)


def reassign(
	work_item,
	expected_owner,
	target_user,
	actor=None,
	reason=None,
	request_id=None,
	distribution_run=None,
):
	"""Move the ownership of a work item from `expected_owner` to `target_user`.

	`distribution_run` records the run that caused the transfer. A **manual**
	reassign has no run: the event then keeps the source of the *original*
	assignment, so the audit never claims that a manual transfer came from a
	run it did not belong to (L-08).
	"""
	actor = actor or frappe.session.user
	_require_actor_permission(actor, REASSIGN)
	is_scoped_manager = not is_admin_actor(actor)
	mgr_bounds: list[tuple[int, int]] = []
	mgr_subtree_all: set[str] = set()
	mgr_subtree_enabled: set[str] = set()
	if is_scoped_manager:
		mgr_bounds, mgr_subtree_all = get_manager_hierarchy_users(actor, enabled_only=False)
		_, mgr_subtree_enabled = get_manager_hierarchy_users(actor, enabled_only=True)
		if not mgr_bounds:
			raise Forbidden("Tài khoản Quản lý chưa được gán vào cây CRM Sales Hierarchy.")

	work_item = parse_optional_str(work_item, "The work item must be a string.")
	if not work_item:
		raise InvalidRequest("The work item is required.")
	if expected_owner is not None and not isinstance(expected_owner, str):
		raise InvalidRequest("The expected owner must be a string.")
	request_id = parse_optional_str(request_id, "The request id must be a string.")
	if not request_id:
		raise InvalidRequest("A request id is required so the action stays idempotent.")
	reason = parse_optional_str(reason, "The reason must be a string.")
	clean_reason = sanitize_note_text(reason, max_length=1000) if reason else ""
	if not clean_reason:
		raise InvalidRequest("A reason is required to transfer a customer.")
	target_user = _require_target_eligibility(target_user)

	event_id = _event_id(request_id, work_item, REASSIGN)
	existing = _find_history_event(event_id)
	if existing:
		if is_scoped_manager:
			if (existing.get("from_user") and existing.get("from_user") not in mgr_subtree_all) or (
				existing.get("to_user") and existing.get("to_user") not in mgr_subtree_all
			):
				raise Forbidden("Đợt chăm sóc nằm ngoài phạm vi cây CRM Sales Hierarchy của bạn.")
		return {"work_item": work_item, "status": "already_applied", "event": existing}

	item = _lock_work_item(work_item)
	if is_scoped_manager:
		if not item.assigned_to or item.assigned_to not in mgr_subtree_all:
			raise Forbidden("Đợt chăm sóc nằm ngoài phạm vi cây CRM Sales Hierarchy của bạn.")
		if target_user not in mgr_subtree_enabled:
			raise Forbidden("Người nhận bàn giao nằm ngoài phạm vi cây CRM Sales Hierarchy của bạn.")
		t_scope = frappe.db.get_value("CSKH Campaign", item.campaign, "team_scope") if item.campaign else None
		if t_scope:
			allowed_camp_users, _ = eligibility.campaign_team_scope_members(t_scope)
			if allowed_camp_users is not None and (
				item.assigned_to not in allowed_camp_users or target_user not in allowed_camp_users
			):
				raise Forbidden("Đợt chăm sóc hoặc người nhận nằm ngoài phạm vi team_scope của chiến dịch.")

	if item.status not in OWNED_ACTIVE_WORK_ITEM_STATES or not item.assigned_to:
		raise Conflict(
			"The work item is not currently assigned.",
			code="ALREADY_ASSIGNED",
			details={"status": item.status},
		)
	if frappe.db.has_column("CRM Lead", "cskh_do_not_contact") and cint(
		frappe.db.get_value("CRM Lead", item.lead, "cskh_do_not_contact")
	):
		raise DoNotContact(
			"Khách hàng đang ở trạng thái ngừng liên hệ (DNC); không được chuyển giao chăm sóc."
		)
	if expected_owner is not None and item.assigned_to != expected_owner:
		raise Conflict(
			"The current owner is not the expected owner.",
			code="CONFLICT",
			details={"expected_owner": expected_owner, "current_owner": item.assigned_to},
		)
	if item.assigned_to == target_user:
		raise Conflict(
			"The work item already belongs to the target user.",
			code="ALREADY_ASSIGNED",
		)

	target_user = _require_campaign_target_eligibility(item.campaign, target_user)

	now = now_datetime()
	old_owner = item.assigned_to
	closed_ev = _close_open_interval(work_item, now)

	from crm_cskh.services.followup import (
		get_open_followup_projection_in_tx,
		reassign_all_open_followups_in_tx,
	)

	transferred_tasks = reassign_all_open_followups_in_tx(
		work_item=work_item,
		lead=item.lead,
		from_user=old_owner,
		to_user=target_user,
		actor=actor,
		reason=clean_reason,
		now=now,
	)
	open_fu_task, open_fu_due = get_open_followup_projection_in_tx(work_item)
	appt_res = transfer_pending_appointments_in_tx(work_item, target_user)

	next_revision = cint(item.get("revision") or 1) + 1
	wi_updates = {
		# Preserve sub-state (`assigned` | `in_progress` | `on_hold`) and initial `assigned_at` (`F-NT22-PREP-02`).
		# Strictly never place a non-followup (`cskh_is_followup = 0`) task into `open_callback_task` (`F-NT22-PREP-05`).
		"status": item.status,
		"assigned_to": target_user,
		"assigned_at": item.assigned_at or now,
		"last_transfer_at": now,
		"open_callback_task": open_fu_task,
		"next_action_due": open_fu_due if open_fu_task else None,
		"revision": next_revision,
	}
	frappe.db.set_value(
		"CSKH Work Item",
		work_item,
		wi_updates,
		update_modified=False,
	)

	new_hist = _insert_history(
		{
			"doctype": "CSKH Assignment History",
			"work_item": work_item,
			"action": REASSIGN,
			"from_user": old_owner,
			"to_user": target_user,
			"actor": actor,
			"event_at": now,
			"reason": public_history_reason(REASSIGN),
			"private_reason": clean_reason,
			"ownership_start": now,
			"ownership_end": None,
			"event_id": event_id,
			# A manual reassign keeps the source of the **original**
			# assignment, so the audit never claims that a manual transfer
			# came from a run it did not belong to (L-08).
			"distribution_run": distribution_run or _original_distribution_run(work_item),
		}
	)

	from crm_cskh.services import sla_engine

	sla_engine.on_interval_transferred_in_tx(
		work_item=work_item,
		lead=item.lead,
		campaign=item.campaign,
		old_interval_event=closed_ev.name if closed_ev else None,
		new_interval_event=new_hist.name,
		from_user=old_owner,
		to_user=target_user,
		transferred_at=now,
		actor=actor,
		transferred_task=open_fu_task,
	)

	_sync_lead_owner(item.lead, target_user)
	# Revoke all non-owner Open ToDos and DocShares so no stale grant can outlive handoff (`S13`, `S14`).
	_cancel_stale_lead_todos(item.lead, keep_user=target_user)
	_sync_docshares(item.lead, [target_user])
	if not _todo_for(item.lead, target_user):
		_create_todo(item.lead, target_user, f"CSKH assignment ({work_item})")
	# Cancelling the old ToDo clears `lead_owner` upstream; re-assert it.
	_sync_lead_owner(item.lead, target_user)

	audit_event_id = record_audit_event_in_tx(
		entity_type="CSKH Work Item",
		entity_name=work_item,
		lead=item.lead,
		work_item=work_item,
		event_type="owner_changed",
		actor=actor,
		reason=clean_reason,
		occurred_at=now,
		before_obj={"assigned_to": old_owner},
		after_obj={
			"assigned_to": target_user,
			"transferred_open_tasks": transferred_tasks,
			"transferred_pending_interviews": appt_res["interviews"],
			"transferred_pending_joinings": appt_res["joinings"],
		},
	)

	ledger = _assert_final_owner(item.lead, target_user)
	return {
		"work_item": work_item,
		"status": "reassigned",
		"work_item_status": item.status,
		"owner": target_user,
		"revision": next_revision,
		"transferred_callback_task": open_fu_task,
		"transferred_open_tasks": transferred_tasks,
		"transferred_pending_interviews": appt_res["interviews"],
		"transferred_pending_joinings": appt_res["joinings"],
		"audit_event": audit_event_id,
		"ledger": ledger,
	}


def revoke(
	work_item,
	expected_owner,
	actor=None,
	reason=None,
	request_id=None,
	return_to_pool=True,
	distribution_run=None,
):
	"""Revoke the ownership of a work item and return it to the pool.

	A **manual** revoke has no distribution run: the event keeps the source of
	the *original* assignment, so the audit trail stays truthful (L-08).
	"""
	actor = actor or frappe.session.user
	_require_actor_permission(actor, REVOKE)
	if not request_id:
		raise InvalidRequest("A request id is required so the action stays idempotent.")
	raw_reason = parse_optional_str(reason, "The reason must be a string.")
	clean_reason = sanitize_note_text(raw_reason, max_length=1000) if raw_reason else ""
	if not clean_reason:
		raise InvalidRequest("A reason is required to revoke a customer.")
	return_to_pool = parse_bool(return_to_pool, default=True, field="return_to_pool")

	event_id = _event_id(request_id, work_item, REVOKE)
	existing = _find_history_event(event_id)
	if existing:
		return {"work_item": work_item, "status": "already_applied", "event": existing}

	item = _lock_work_item(work_item)
	if item.status not in OWNED_ACTIVE_WORK_ITEM_STATES or not item.assigned_to:
		raise Conflict(
			"The work item is not currently assigned.",
			code="ALREADY_ASSIGNED",
			details={"status": item.status},
		)
	if expected_owner is not None and item.assigned_to != expected_owner:
		raise Conflict(
			"The current owner is not the expected owner.",
			code="CONFLICT",
			details={"expected_owner": expected_owner, "current_owner": item.assigned_to},
		)

	now = now_datetime()
	old_owner = item.assigned_to
	_close_open_interval(work_item, now)

	from crm_cskh.services import sla_engine
	from crm_cskh.services.followup import cancel_all_work_item_open_tasks_in_tx

	prev_sys_cancel = getattr(frappe.flags, "cskh_system_cancel_followup", False)
	frappe.flags.cskh_system_cancel_followup = True
	try:
		cancel_res = cancel_all_work_item_open_tasks_in_tx(
			work_item=work_item,
			lead=item.lead,
			actor=actor,
			reason=f"Thu hồi phân công: {clean_reason}",
			now=now,
		)
	finally:
		frappe.flags.cskh_system_cancel_followup = prev_sys_cancel

	canceled_task = cancel_res["followup_tasks"][0] if cancel_res["followup_tasks"] else None
	canceled_appts = cancel_pending_appointments_on_revoke_in_tx(
		work_item=work_item,
		actor=actor,
		reason=f"Thu hồi phân công về kho: {clean_reason}",
		now=now,
	)

	sla_engine.on_interval_revoked_in_tx(
		work_item=work_item,
		from_user=old_owner,
		revoked_at=now,
		actor=actor,
		reason=clean_reason,
	)

	new_status = "queued" if return_to_pool else "revoked"
	next_revision = cint(item.get("revision") or 1) + 1
	revoke_updates = {
		"status": new_status,
		"assigned_to": None,
		"assigned_at": None,
		"open_callback_task": None,
		"next_action_due": None,
		"last_transfer_at": now,
		"revision": next_revision,
	}
	if frappe.db.has_column("CSKH Work Item", "active_lead_lock"):
		revoke_updates["active_lead_lock"] = None
	if frappe.db.has_column("CSKH Work Item", "worker_stage"):
		wi_stage_info = (
			frappe.db.get_value(
				"CSKH Work Item",
				work_item,
				["worker_stage"]
				+ (["attempt_count"] if frappe.db.has_column("CSKH Work Item", "attempt_count") else []),
				as_dict=True,
			)
			or {}
		)
		cur_stage = str(wi_stage_info.get("worker_stage") or "")
		has_placement = bool(
			frappe.db.table_exists("CSKH Placement")
			and frappe.db.exists("CSKH Placement", {"work_item": work_item})
		)
		if cur_stage in ("interview_scheduled", "joining_scheduled") and not has_placement:
			att_cnt = cint(wi_stage_info.get("attempt_count") or 0)
			revoke_updates["worker_stage"] = "consulting" if att_cnt > 0 else "new_contact"
			if frappe.db.has_column("CSKH Work Item", "interview_date"):
				revoke_updates["interview_date"] = None

	frappe.db.set_value(
		"CSKH Work Item",
		work_item,
		revoke_updates,
		update_modified=False,
	)

	_insert_history(
		{
			"doctype": "CSKH Assignment History",
			"work_item": work_item,
			"action": REVOKE,
			"from_user": old_owner,
			"to_user": None,
			"actor": actor,
			"event_at": now,
			"reason": public_history_reason(REVOKE, return_to_pool=return_to_pool),
			"private_reason": clean_reason,
			"ownership_start": None,
			"ownership_end": now,
			"event_id": event_id,
			# A manual revoke keeps the source of the **original**
			# assignment, so the audit stays truthful (L-08).
			"distribution_run": distribution_run or _original_distribution_run(work_item),
		}
	)

	if frappe.db.table_exists("ToDo"):
		wi_todos = frappe.db.get_all(
			"ToDo",
			filters={"reference_type": "CSKH Work Item", "reference_name": work_item, "status": "Open"},
			pluck="name",
		)
		for td_name in wi_todos:
			frappe.db.set_value("ToDo", td_name, "status", "Cancelled", update_modified=False)

	_sync_lead_owner(item.lead, None)
	_cancel_stale_lead_todos(item.lead, keep_user=None)
	_sync_docshares(item.lead, [])
	_sync_lead_owner(item.lead, None)
	_assert_final_owner(item.lead, None)

	# The active claim is released together with the ownership: the lead is
	# back in the pool and may join another campaign (ADR-P1-02 §2.2).
	frappe.db.delete("CSKH Active Claim", {"lead": item.lead})

	audit_event_id = record_audit_event_in_tx(
		entity_type="CSKH Work Item",
		entity_name=work_item,
		lead=item.lead,
		work_item=work_item,
		event_type="owner_revoked",
		actor=actor,
		reason=clean_reason,
		occurred_at=now,
		before_obj={"assigned_to": old_owner, "status": item.status},
		after_obj={
			"assigned_to": None,
			"status": new_status,
			"return_to_pool": return_to_pool,
			"canceled_open_tasks": cancel_res["all_tasks"],
			"canceled_pending_interviews": canceled_appts["interviews"],
			"canceled_pending_joinings": canceled_appts["joinings"],
		},
	)

	return {
		"work_item": work_item,
		"status": new_status,
		"owner": None,
		"revision": next_revision,
		"canceled_callback_task": canceled_task,
		"canceled_open_tasks": cancel_res["all_tasks"],
		"canceled_pending_interviews": canceled_appts["interviews"],
		"canceled_pending_joinings": canceled_appts["joinings"],
		"audit_event": audit_event_id,
	}
