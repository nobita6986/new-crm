"""P1 API: the work items of the scope, for the manual ownership actions.

P1 §9.4 and §4.4 require the UI to show the customers that are currently
assigned and to let an authorised operator **transfer** or **revoke** an
ownership. The mutations themselves are the frozen contract of T1B
(`crm_cskh.api.ownership.reassign` / `.revoke`); this module only adds the
**read side** the page needs:

* `assigned_list` -- the assigned work items of the caller's scope;
* `assignees` -- the enabled `Sales User` accounts that may receive a work
  item (restricted to `CSKH CRM Admin`, so non-admin roles cannot enumerate
  installation users).

**No permission is widened.** The scope of the list is the scope of the
dashboard (ADR-P1-07): the whole installation for the CRM Admin, the subtree
of the team for a leader, the own work items for a staff member. `CSKH BOD
Viewer` is denied on `assigned_list` (S1) because BOD operates strictly on
0-PII aggregate reporting APIs. The mutations stay restricted to the CRM Admin
business role inside `crm_cskh.services.ownership`.
"""

import frappe
from frappe.utils import now_datetime

from crm_cskh.api._ui_params import parse_optional_str, parse_pagination
from crm_cskh.p1_permissions import _campaign_in_leader_scope, _team_bounds
from crm_cskh.services import reporting
from crm_cskh.services.errors import Forbidden, NotFound
from crm_cskh.services.marketing_import import _get_authorized_team_users

ROLE_ADMIN = "CSKH CRM Admin"
READ_ROLES = {"Sales User", "Sales Manager", ROLE_ADMIN}
ACTIVE_TRANSFERABLE_STATES = ("queued", "assigned", "in_progress", "on_hold")


def _roles(user=None):
	return set(frappe.get_roles(user or frappe.session.user))


def _is_system(user=None):
	user = user or frappe.session.user
	return user == "Administrator" or "System Manager" in frappe.get_roles(user)


def _require_read(user=None):
	"""The list follows the role grants of `CSKH Work Item` (P1 §8.1)."""
	user = user or frappe.session.user
	if _is_system(user):
		return
	if _roles(user) & READ_ROLES:
		return
	raise Forbidden("You may not read the assigned customers.")


def _can_mutate(user=None):
	"""Only the CRM Admin business role may revoke an ownership (`ownership.revoke`)."""
	user = user or frappe.session.user
	if _is_system(user):
		return True
	return ROLE_ADMIN in frappe.get_roles(user)


def _has_scoped_leader_grant(user=None) -> bool:
	"""True when `user` holds `Sales Manager` AND has a valid `CRM Sales Hierarchy` node."""
	user = user or frappe.session.user
	if not user or user == "Guest":
		return False
	if "Sales Manager" not in _roles(user):
		return False
	from crm_cskh.services.ownership import get_manager_hierarchy_bounds

	return bool(get_manager_hierarchy_bounds(user))


def _can_transfer_cycle(user=None) -> bool:
	"""Admin or scoped `Sales Manager` may transfer care cycles (`F-NT22-PREP-02`)."""
	user = user or frappe.session.user
	return bool(_can_mutate(user) or _has_scoped_leader_grant(user))


def _require_admin(user=None):
	"""Only the CRM Admin business role may enumerate all sales assignees."""
	if _can_mutate(user):
		return
	raise Forbidden("Only the CRM Admin may list all sales assignees.")


def _campaign_team_scope(team_scope):
	"""Return `(allowed_users, allowed_nodes)` for a `CRM Sales Hierarchy` node."""
	if not team_scope:
		return None, None
	node = frappe.db.get_value(
		"CRM Sales Hierarchy",
		team_scope,
		["name", "lft", "rgt"],
		as_dict=True,
	)
	if not node:
		return set(), set()
	rows = frappe.db.sql(
		"""select name, user from `tabCRM Sales Hierarchy`
		   where lft >= %s and rgt <= %s""",
		(node.lft, node.rgt),
		as_dict=True,
	)
	users = {row.user for row in rows if row.user}
	nodes = {row.name for row in rows if row.name}
	return users, nodes


def _campaign_ineligible_users(campaign_name, allowed_nodes):
	"""Return users excluded on `campaign_name` by disabled/zero-weight/wrong-team/full-capacity rules."""
	rules = frappe.db.get_all(
		"CSKH Assignment Rule",
		filters={"campaign": campaign_name},
		fields=["user", "team", "weight", "capacity_limit", "enabled", "version"],
	)
	if not rules:
		return set()

	by_user = {}
	for row in rules:
		if row.user:
			by_user.setdefault(row.user, []).append(row)

	load_rows = frappe.db.sql(
		"""select assigned_to as user, count(*) as total
		   from `tabCSKH Work Item`
		   where campaign = %s
		     and status in ('assigned', 'in_progress', 'on_hold')
		     and assigned_to is not null
		   group by assigned_to""",
		(campaign_name,),
		as_dict=True,
	)
	loads = {row.user: int(row.total or 0) for row in load_rows if row.user}

	ineligible = set()
	for user, user_rules in by_user.items():
		latest_version = max((int(row.version or 1) for row in user_rules), default=1)
		latest_rows = [row for row in user_rules if int(row.version or 1) == latest_version]
		enabled_latest = [row for row in latest_rows if int(row.enabled or 0)]
		if not enabled_latest:
			ineligible.add(user)
			continue
		if max((int(row.weight or 0) for row in enabled_latest), default=0) <= 0:
			ineligible.add(user)
			continue
		if allowed_nodes is not None:
			if any(row.team and row.team not in allowed_nodes for row in enabled_latest):
				ineligible.add(user)
				continue
		cap_limit = max((int(row.capacity_limit or 0) for row in enabled_latest), default=0)
		if cap_limit > 0 and loads.get(user, 0) >= cap_limit:
			ineligible.add(user)

	return ineligible


@frappe.whitelist(methods=["GET"])
def assigned_list(page=1, page_size=20, campaign=None, owner=None):
	"""The assigned work items of the caller's scope.

	The `owner` parameter can only **narrow** the scope: it is intersected
	with the scope the server computed, never applied on its own (SEC-07).
	"""
	actor = frappe.session.user
	_require_read(actor)

	page_num, limit, offset = parse_pagination(page, page_size)
	campaign_val = parse_optional_str(campaign, "The campaign must be a string.")
	owner_val = parse_optional_str(owner)

	scope = reporting._scope(actor)
	users = reporting._scope_users(scope)
	allow_pii = scope.get("pii", True)

	clauses = ["wi.status in ('assigned', 'in_progress', 'on_hold')"]
	params = []
	if campaign_val:
		clauses.append("wi.campaign = %s")
		params.append(campaign_val)

	# The scope of the actor: `system` / `all` see everything, a leader sees
	# the subtree of the team, a staff member only the own work items.
	if users is not None:
		if not users:
			return {
				"scope": scope["scope"],
				"items": [],
				"total": 0,
				"page": page_num,
				"page_size": limit,
				"can_manage": _can_mutate(actor),
				"can_transfer": _can_transfer_cycle(actor),
				"can_revoke": _can_mutate(actor),
				"as_of": now_datetime(),
			}
		placeholders = ",".join(["%s"] * len(users))
		clauses.append(f"wi.assigned_to in ({placeholders})")
		params.extend(users)

	if owner_val:
		# The filter narrows the scope, it never widens it.
		clauses.append("wi.assigned_to = %s")
		params.append(owner_val)

	where = " and ".join(clauses)
	total = frappe.db.sql(
		f"select count(*) from `tabCSKH Work Item` wi where {where}",
		tuple(params),
	)[0][0]
	rows = frappe.db.sql(
		"select wi.name as work_item, wi.lead as lead, wi.campaign as campaign, "
		"wi.status as status, wi.assigned_to as assigned_to, wi.assigned_at as assigned_at, "
		"c.title as campaign_title, c.code as campaign_code "
		"from `tabCSKH Work Item` wi "
		"left join `tabCSKH Campaign` c on c.name = wi.campaign "
		f"where {where} order by wi.assigned_at desc limit %s offset %s",
		(*tuple(params), limit, offset),
		as_dict=True,
	)

	items = []
	for row in rows:
		lead = frappe.db.get_value(
			"CRM Lead",
			row.lead,
			["name", "lead_name", "first_name", "mobile_no", "source"],
			as_dict=True,
		)
		if not lead:
			continue
		items.append(
			{
				"work_item": row.work_item,
				"lead": lead.name,
				"display_name": (lead.lead_name or lead.first_name or "") if allow_pii else "",
				"phone": lead.mobile_no if allow_pii else None,
				"campaign": row.campaign,
				"campaign_title": row.campaign_title,
				"campaign_code": row.campaign_code,
				"source": lead.source,
				"status": row.status,
				"work_item_status": row.status,
				"assigned_to": row.assigned_to,
				"assigned_at": row.assigned_at,
			}
		)

	return {
		"scope": scope["scope"],
		"items": items,
		"total": total,
		"page": page_num,
		"page_size": limit,
		"can_manage": _can_mutate(actor),
		"can_transfer": _can_transfer_cycle(actor),
		"can_revoke": _can_mutate(actor),
		"as_of": now_datetime(),
	}


@frappe.whitelist(methods=["GET"])
def assignees(campaign=None):
	"""The enabled `Sales User` accounts that may receive a work item.

	Restricted to `CSKH CRM Admin` (the only role allowed to mutate ownership
	or rules), preventing non-admin roles from enumerating installation users.
	When `campaign` is supplied, applies the campaign `team_scope` subtree and
	assignee rule/capacity eligibility (`L-26`).
	"""
	actor = frappe.session.user
	_require_admin(actor)
	campaign_val = parse_optional_str(campaign, "The campaign must be a string.")

	allowed_users = None
	ineligible_users = set()
	if campaign_val:
		campaign_doc = frappe.db.get_value(
			"CSKH Campaign",
			campaign_val,
			["name", "team_scope"],
			as_dict=True,
		)
		if not campaign_doc:
			raise NotFound("The campaign does not exist.")
		allowed_users, allowed_nodes = _campaign_team_scope(campaign_doc.team_scope)
		ineligible_users = _campaign_ineligible_users(campaign_doc.name, allowed_nodes)

	rows = frappe.get_all(
		"User",
		filters={"enabled": 1},
		fields=["name", "full_name", "email"],
		order_by="full_name asc, name asc",
		limit_page_length=0,
	)
	items = []
	for row in rows:
		if allowed_users is not None and row.name not in allowed_users:
			continue
		if row.name in ineligible_users:
			continue
		if "Sales User" not in frappe.get_roles(row.name):
			continue
		items.append(
			{
				"user": row.name,
				"full_name": row.full_name or row.name,
			}
		)

	return {"items": items, "total": len(items), "as_of": now_datetime()}


@frappe.whitelist(methods=["GET"])
def transfer_assignees(work_item=None, campaign=None):
	"""Return enabled users eligible to receive `transfer_care_cycle` (`F-NT22-PREP-02`).

	* `CSKH CRM Admin` / `System Manager`: enabled CSKH staff/manager accounts.
	* Scoped `Sales Manager` (with valid `CRM Sales Hierarchy` node): strictly
	  the enabled users inside the caller's own `CRM Sales Hierarchy` subtree
	  (and verifies `work_item` belongs to that subtree when supplied).
	* Unscoped `Sales Manager`, `Sales User`, `CSKH BOD Viewer`, `Guest`: `403 Forbidden`.
	"""
	actor = frappe.session.user
	is_admin = _can_mutate(actor)
	is_scoped_leader = False if is_admin else _has_scoped_leader_grant(actor)
	if not (is_admin or is_scoped_leader):
		raise Forbidden("You do not have permission to list transfer assignees.")

	wi_val = parse_optional_str(work_item, "The work item must be a string.")
	campaign_val = parse_optional_str(campaign, "The campaign must be a string.")

	allowed_team_users = None
	allowed_team_all = None
	if is_scoped_leader:
		from crm_cskh.services.ownership import get_manager_hierarchy_users

		_, allowed_team_all = get_manager_hierarchy_users(actor, enabled_only=False)
		_, allowed_team_users = get_manager_hierarchy_users(actor, enabled_only=True)

	wi_row = None
	if wi_val:
		wi_row = frappe.db.get_value(
			"CSKH Work Item",
			wi_val,
			["name", "status", "assigned_to", "campaign"],
			as_dict=True,
		)
		if not wi_row:
			if is_admin:
				raise NotFound("The work item does not exist.")
			raise Forbidden("You do not have permission to access this work item.")
		if is_scoped_leader:
			st = str(wi_row.get("status") or "")
			if st == "queued" or not wi_row.get("assigned_to"):
				raise Forbidden("Only the CRM Admin may assign a queued work item.")
			in_scope = bool(
				st in ("assigned", "in_progress", "on_hold")
				and wi_row.get("assigned_to") in (allowed_team_all or set())
			)
			if not in_scope:
				raise Forbidden("The work item is outside your managed team scope.")

	eff_campaign = campaign_val or (
		str(wi_row.get("campaign")) if wi_row and wi_row.get("campaign") else None
	)
	allowed_camp_users = None
	ineligible_users: set[str] = set()
	if eff_campaign:
		camp_doc = frappe.db.get_value(
			"CSKH Campaign",
			eff_campaign,
			["name", "status", "team_scope"],
			as_dict=True,
		)
		if not camp_doc:
			if is_admin:
				raise NotFound("The campaign does not exist.")
			raise Forbidden("The campaign is outside your managed team scope.")
		allowed_camp_users, allowed_nodes = _campaign_team_scope(camp_doc.team_scope)
		if is_scoped_leader and allowed_camp_users is not None:
			if wi_row and wi_row.get("assigned_to") and wi_row.get("assigned_to") not in allowed_camp_users:
				raise Forbidden("The work item is outside the campaign team scope.")
		if frappe.db.table_exists("CSKH Assignment Rule"):
			ineligible_users = _campaign_ineligible_users(camp_doc.name, allowed_nodes)

	rows = frappe.get_all(
		"User",
		filters={"enabled": 1},
		fields=["name", "full_name", "email"],
		order_by="full_name asc, name asc",
		limit_page_length=0,
	)
	items = []
	for row in rows:
		u_name = str(row.name or "")
		if not u_name or u_name in ("Guest", "Administrator"):
			continue
		if allowed_team_users is not None and u_name not in allowed_team_users:
			continue
		if allowed_camp_users is not None and u_name not in allowed_camp_users:
			continue
		if u_name in ineligible_users:
			continue
		u_roles = _roles(u_name)
		if "Sales User" not in u_roles:
			continue
		items.append(
			{
				"user": u_name,
				"full_name": row.full_name or u_name,
			}
		)

	return {"items": items, "total": len(items), "as_of": now_datetime()}
