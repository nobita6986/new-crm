"""Row-level & document-level permissions for v6 Marketing CRM DocTypes (`hooks.py`).

Enforces (`F-MKT-02`, `F-MKT-03`, `ADR-005`, `L-23`, `L-29`):
- `0 PII` (`1=0` / `False`) for `CSKH BOD Viewer` on all worker/cycle/appointment/placement/conflict/import-row/referrer tables.
- Pure `CSKH CRM Admin` (`ROLE_ADMIN` without `System Manager`) granted full read visibility across all v6 business DocTypes
  matching `get_status_catalog` capabilities, while writes remain strictly gated through `authorized_v6_write()`.
- `Sales User` (`staff`) restricted strictly to their currently owned / authorized `CSKH Work Item`s or `CRM Lead`s
  (post-transfer former owners immediately lose direct DocType & phone access).
- `Sales Manager` (`team_leader`) restricted strictly to their `CRM Sales Hierarchy` subtree (`L-23` cross-team guard;
  unscoped `Sales Manager` without a hierarchy node downgrades fail-closed to `self`).
- Handles `doc=None` (DocType-level check), `doc=<str>` (docname), `doc=<Document>`, and `doc=<dict>` without 500s,
  returning `None` (permitted) or `False` (denied) per Frappe's `has_permission` contract.
"""

from __future__ import annotations

import frappe

from crm_cskh import permissions as lead_permissions
from crm_cskh.p1_models import ACTIVE_WORK_ITEM_STATES, OWNED_ACTIVE_WORK_ITEM_STATES
from crm_cskh.p1_permissions import (
	READ_PTYPES,
	ROLE_ADMIN,
	ROLE_BOD,
	WRITE_PTYPES,
	_campaign_in_leader_scope,
	_escape,
	_in_team,
	_is_leader,
	_is_staff,
	_is_system,
	_resolve_doc,
	_roles,
	_team_bounds,
	import_batch_has_permission,
)
from crm_cskh.p2_permissions import (
	is_work_item_readable_for_workflow,
	leader_authorized_work_item_sql,
	staff_authorized_work_item_sql,
)
from crm_cskh.v6_models import is_v6_write_authorized


def _is_v6_admin(user: str | None = None) -> bool:
	user = user or frappe.session.user
	return bool(_is_system(user) or ROLE_ADMIN in _roles(user))


def _has_leader_scope(user: str) -> bool:
	if not _is_leader(user):
		return False
	return _team_bounds(user) is not None


def is_worker_lead_readable(lead_id: str | None, user: str | None = None) -> bool:
	"""Crash-free worker dossier & phone authorization enforcing cross-team (`L-23`) and post-transfer redaction."""
	user = user or frappe.session.user
	if not user or user == "Guest" or not lead_id:
		return False
	if _is_v6_admin(user):
		return bool(frappe.db.exists("CRM Lead", lead_id))
	roles = _roles(user)
	if ROLE_BOD in roles and not (_is_leader(user) or _is_staff(user)):
		return False
	if not frappe.db.exists("CRM Lead", lead_id):
		return False

	wi_cols = ["name", "lead", "campaign", "status", "assigned_to", "closed_by", "last_activity_by"]
	if frappe.db.has_column("CSKH Work Item", "owner_at_close"):
		wi_cols.append("owner_at_close")
	cycles = (
		frappe.db.get_all("CSKH Work Item", filters={"lead": lead_id}, fields=wi_cols)
		if frappe.db.table_exists("CSKH Work Item")
		else []
	)

	active_wi = next((c for c in cycles if c.get("status") in ACTIVE_WORK_ITEM_STATES), None)
	if active_wi is not None:
		st = active_wi.get("status")
		if st == "queued":
			if _has_leader_scope(user) and active_wi.get("campaign"):
				camp_doc = frappe.db.get_value(
					"CSKH Campaign", active_wi.get("campaign"), ["name", "team_scope"], as_dict=True
				)
				if camp_doc and camp_doc.get("team_scope"):
					return bool(_campaign_in_leader_scope(user, camp_doc))
				lead_owner = frappe.db.get_value("CRM Lead", lead_id, "lead_owner")
				return bool(lead_owner and (lead_owner == user or _in_team(user, lead_owner)))
			return False
		if st in OWNED_ACTIVE_WORK_ITEM_STATES:
			if _has_leader_scope(user):
				assignee = active_wi.get("assigned_to")
				return bool(assignee and (assignee == user or _in_team(user, assignee)))
			if _is_staff(user) or _is_leader(user):
				return bool(active_wi.get("assigned_to") == user)
			return False
		return False

	# All CareCycles on this Lead are closed/revoked (or 0 cycles exist)
	if cycles:
		for cyc in cycles:
			if is_work_item_readable_for_workflow(cyc, user=user):
				return True
		return False

	lead_owner = frappe.db.get_value("CRM Lead", lead_id, "lead_owner")
	return bool(lead_permissions._user_owns_in_scope(user, lead_owner))


def referrer_query_conditions(user: str | None = None, **kwargs) -> str:
	"""`CSKH Referrer` holds collaborator identity/phone PII -> operational roles only, 0 Desk/REST access for BOD (`R4`)."""
	user = user or frappe.session.user
	if _is_v6_admin(user) or _is_leader(user) or _is_staff(user):
		return ""
	return "1=0"


def referrer_has_permission(doc=None, ptype: str = "read", user: str | None = None, **kwargs):
	"""Deny BOD on both DocType-level (`doc=None`) and document-level reads of `CSKH Referrer` (`R4`)."""
	user = user or frappe.session.user
	eff_ptype = (ptype or "read").lower()
	if eff_ptype in WRITE_PTYPES or eff_ptype not in READ_PTYPES:
		return None if (_is_system(user) and is_v6_write_authorized()) else False
	if _is_v6_admin(user) or _is_leader(user) or _is_staff(user):
		return None
	return False


def catalog_query_conditions(user: str | None = None, doctype: str | None = None, **kwargs) -> str:
	user = user or frappe.session.user
	if _is_v6_admin(user) or _is_leader(user) or _is_staff(user):
		return ""
	if ROLE_BOD in _roles(user):
		# `CSKH Referrer` holds collaborator name & phone (PII) -> deny direct DocType scan for BOD
		if doctype == "CSKH Referrer":
			return "1=0"
		return ""
	return "1=0"


def catalog_has_permission(doc, ptype: str = "read", user: str | None = None, **kwargs):
	user = user or frappe.session.user
	eff_ptype = (ptype or "read").lower()
	if eff_ptype in WRITE_PTYPES or eff_ptype not in READ_PTYPES:
		return None if (_is_system(user) and is_v6_write_authorized()) else False
	if _is_v6_admin(user) or _is_leader(user) or _is_staff(user):
		return None
	if ROLE_BOD in _roles(user):
		dt_name = getattr(doc, "doctype", None) if doc is not None and not isinstance(doc, str) else None
		if dt_name == "CSKH Referrer":
			return False
		return None
	return False


def lead_source_query_conditions(user: str | None = None, **kwargs) -> str:
	"""Safe catalog read scope on `CRM Lead Source` for Admin, Leader, Staff, and BOD (`0 PII`)."""
	user = user or frappe.session.user
	if not user or user == "Guest":
		return "1=0"
	if _is_v6_admin(user) or _is_leader(user) or _is_staff(user) or ROLE_BOD in _roles(user):
		return ""
	return "1=0"


def lead_source_has_permission(doc, ptype: str = "read", user: str | None = None, **kwargs):
	"""Read for Admin/Leader/Staff/BOD; write strictly gated by `can_manage_catalog` (`System Manager` or `CSKH CRM Admin`)."""
	user = user or frappe.session.user
	if not user or user == "Guest":
		return False
	eff_ptype = (ptype or "read").lower()
	if eff_ptype in WRITE_PTYPES or eff_ptype not in READ_PTYPES:
		return None if (_is_v6_admin(user) or is_v6_write_authorized()) else False
	if _is_v6_admin(user) or _is_leader(user) or _is_staff(user) or ROLE_BOD in _roles(user):
		return None
	return False


def worker_phone_query_conditions(user: str | None = None, **kwargs) -> str:
	user = user or frappe.session.user
	if _is_v6_admin(user):
		return ""
	if ROLE_BOD in _roles(user) and not (_is_leader(user) or _is_staff(user)):
		return "1=0"
	if _has_leader_scope(user):
		bounds = _team_bounds(user)
		lft_sql, rgt_sql = _escape(bounds[0]), _escape(bounds[1])  # type: ignore[index]
		team_users_subq = (
			f"(select `m_wp`.`user` from `tabCRM Sales Hierarchy` `m_wp` "
			f"where `m_wp`.`lft` >= {lft_sql} and `m_wp`.`rgt` <= {rgt_sql} and `m_wp`.`user` is not null)"
		)
		wi_pred = leader_authorized_work_item_sql(user, wi_alias="wi_wp")
		return (
			f"(`tabCSKH Worker Phone`.`lead` in ("
			f"select `wi_wp`.`lead` from `tabCSKH Work Item` `wi_wp` where {wi_pred}) "
			f"or (`tabCSKH Worker Phone`.`lead` in ("
			f"select `l_wp`.`name` from `tabCRM Lead` `l_wp` where `l_wp`.`lead_owner` in {team_users_subq}) "
			f"and not exists (select 1 from `tabCSKH Work Item` `wi_oth` "
			f"where `wi_oth`.`lead` = `tabCSKH Worker Phone`.`lead` "
			f"and `wi_oth`.`status` in ('queued', 'assigned', 'in_progress', 'on_hold') "
			f"and (`wi_oth`.`assigned_to` is null or `wi_oth`.`assigned_to` not in {team_users_subq}))))"
		)
	if _is_staff(user) or _is_leader(user):
		u_sql = _escape(user)
		wi_pred = staff_authorized_work_item_sql(user, wi_alias="wi_wp")
		return (
			f"(`tabCSKH Worker Phone`.`lead` in ("
			f"select `wi_wp`.`lead` from `tabCSKH Work Item` `wi_wp` where {wi_pred}) "
			f"or (`tabCSKH Worker Phone`.`lead` in ("
			f"select `l_wp`.`name` from `tabCRM Lead` `l_wp` where `l_wp`.`lead_owner` = {u_sql}) "
			f"and not exists (select 1 from `tabCSKH Work Item` `wi_oth` "
			f"where `wi_oth`.`lead` = `tabCSKH Worker Phone`.`lead` "
			f"and `wi_oth`.`status` in ('queued', 'assigned', 'in_progress', 'on_hold') "
			f"and coalesce(`wi_oth`.`assigned_to`, '') != {u_sql})))"
		)
	return "1=0"


def worker_phone_has_permission(doc, ptype: str = "read", user: str | None = None, **kwargs):
	user = user or frappe.session.user
	eff_ptype = (ptype or "read").lower()
	if eff_ptype in WRITE_PTYPES or eff_ptype not in READ_PTYPES:
		return None if (_is_system(user) and is_v6_write_authorized()) else False
	if _is_v6_admin(user):
		return None
	if ROLE_BOD in _roles(user) and not (_is_leader(user) or _is_staff(user)):
		return False
	resolved, is_doctype_level = _resolve_doc("CSKH Worker Phone", doc)
	if is_doctype_level:
		return None if (_is_leader(user) or _is_staff(user)) else False
	if resolved is None:
		return False
	lead_id = resolved.get("lead") if hasattr(resolved, "get") else getattr(resolved, "lead", None)
	return None if is_worker_lead_readable(str(lead_id or ""), user=user) else False


def _work_item_linked_query_conditions(doctype: str, user: str | None = None) -> str:
	user = user or frappe.session.user
	if _is_v6_admin(user):
		return ""
	if ROLE_BOD in _roles(user) and not (_is_leader(user) or _is_staff(user)):
		return "1=0"
	if _has_leader_scope(user):
		wi_pred = leader_authorized_work_item_sql(user, wi_alias="wi_v6")
		return f"`tab{doctype}`.`work_item` in (select `wi_v6`.`name` from `tabCSKH Work Item` `wi_v6` where {wi_pred})"
	if _is_staff(user) or _is_leader(user):
		wi_pred = staff_authorized_work_item_sql(user, wi_alias="wi_v6")
		return f"`tab{doctype}`.`work_item` in (select `wi_v6`.`name` from `tabCSKH Work Item` `wi_v6` where {wi_pred})"
	return "1=0"


def _work_item_linked_has_permission(doctype: str, doc, ptype: str = "read", user: str | None = None):
	user = user or frappe.session.user
	eff_ptype = (ptype or "read").lower()
	if eff_ptype in WRITE_PTYPES or eff_ptype not in READ_PTYPES:
		return None if (_is_system(user) and is_v6_write_authorized()) else False
	if _is_v6_admin(user):
		return None
	if ROLE_BOD in _roles(user) and not (_is_leader(user) or _is_staff(user)):
		return False
	resolved, is_doctype_level = _resolve_doc(doctype, doc)
	if is_doctype_level:
		return None if (_is_leader(user) or _is_staff(user)) else False
	if resolved is None:
		return False
	wi_name = resolved.get("work_item") if hasattr(resolved, "get") else getattr(resolved, "work_item", None)
	if not wi_name:
		return False
	return None if is_work_item_readable_for_workflow(str(wi_name), user=user) else False


def interview_appointment_query_conditions(user: str | None = None, **kwargs) -> str:
	return _work_item_linked_query_conditions("CSKH Interview Appointment", user)


def interview_appointment_has_permission(doc, ptype: str = "read", user: str | None = None, **kwargs):
	return _work_item_linked_has_permission("CSKH Interview Appointment", doc, ptype, user)


def joining_appointment_query_conditions(user: str | None = None, **kwargs) -> str:
	return _work_item_linked_query_conditions("CSKH Joining Appointment", user)


def joining_appointment_has_permission(doc, ptype: str = "read", user: str | None = None, **kwargs):
	return _work_item_linked_has_permission("CSKH Joining Appointment", doc, ptype, user)


def placement_query_conditions(user: str | None = None, **kwargs) -> str:
	return _work_item_linked_query_conditions("CSKH Placement", user)


def placement_has_permission(doc, ptype: str = "read", user: str | None = None, **kwargs):
	return _work_item_linked_has_permission("CSKH Placement", doc, ptype, user)


def workday_confirmation_query_conditions(user: str | None = None, **kwargs) -> str:
	return _work_item_linked_query_conditions("CSKH Workday Confirmation", user)


def workday_confirmation_has_permission(doc, ptype: str = "read", user: str | None = None, **kwargs):
	return _work_item_linked_has_permission("CSKH Workday Confirmation", doc, ptype, user)


def milestone_event_query_conditions(user: str | None = None, **kwargs) -> str:
	return _work_item_linked_query_conditions("CSKH Milestone Event", user)


def milestone_event_has_permission(doc, ptype: str = "read", user: str | None = None, **kwargs):
	return _work_item_linked_has_permission("CSKH Milestone Event", doc, ptype, user)


def import_row_query_conditions(user: str | None = None, **kwargs) -> str:
	user = user or frappe.session.user
	if _is_v6_admin(user):
		return ""
	if ROLE_BOD in _roles(user) and not (_is_leader(user) or _is_staff(user)):
		return "1=0"
	if _has_leader_scope(user):
		bounds = _team_bounds(user)
		lft_sql, rgt_sql = _escape(bounds[0]), _escape(bounds[1])  # type: ignore[index]
		return (
			f"`tabCSKH Import Row`.`import_batch` in ("
			f"select `ib`.`name` from `tabCSKH Import Batch` `ib` "
			f"where `ib`.`owner` in (select `m`.`user` from `tabCRM Sales Hierarchy` `m` "
			f"where `m`.`lft` >= {lft_sql} and `m`.`rgt` <= {rgt_sql} and `m`.`user` is not null) "
			f"or `ib`.`owner` = {_escape(user)})"
		)
	if _is_staff(user) or _is_leader(user):
		return (
			f"`tabCSKH Import Row`.`import_batch` in ("
			f"select `ib`.`name` from `tabCSKH Import Batch` `ib` where `ib`.`owner` = {_escape(user)})"
		)
	return "1=0"


def import_row_has_permission(doc, ptype: str = "read", user: str | None = None, **kwargs):
	user = user or frappe.session.user
	eff_ptype = (ptype or "read").lower()
	if eff_ptype in WRITE_PTYPES or eff_ptype not in READ_PTYPES:
		return None if (_is_system(user) and is_v6_write_authorized()) else False
	if _is_v6_admin(user):
		return None
	if ROLE_BOD in _roles(user) and not (_is_leader(user) or _is_staff(user)):
		return False
	resolved, is_doctype_level = _resolve_doc("CSKH Import Row", doc)
	if is_doctype_level:
		return None if (_is_leader(user) or _is_staff(user)) else False
	if resolved is None:
		return False
	batch_id = (
		resolved.get("import_batch") if hasattr(resolved, "get") else getattr(resolved, "import_batch", None)
	)
	if not batch_id:
		return False
	batch_owner = frappe.db.get_value("CSKH Import Batch", batch_id, "owner")
	if batch_owner == user:
		return None
	if _has_leader_scope(user) and batch_owner and _in_team(user, batch_owner):
		return None
	return None if import_batch_has_permission(batch_id, "read", user=user) is not False else False


def phone_conflict_query_conditions(user: str | None = None, **kwargs) -> str:
	user = user or frappe.session.user
	if _is_v6_admin(user):
		return ""
	if _has_leader_scope(user):
		bounds = _team_bounds(user)
		lft_sql, rgt_sql = _escape(bounds[0]), _escape(bounds[1])  # type: ignore[index]
		return (
			f"(`tabCSKH Phone Conflict`.`requested_by` = {_escape(user)} "
			f"or `tabCSKH Phone Conflict`.`requested_by` in ("
			f"select `m`.`user` from `tabCRM Sales Hierarchy` `m` "
			f"where `m`.`lft` >= {lft_sql} and `m`.`rgt` <= {rgt_sql} and `m`.`user` is not null))"
		)
	return "1=0"


def phone_conflict_has_permission(doc, ptype: str = "read", user: str | None = None, **kwargs):
	user = user or frappe.session.user
	eff_ptype = (ptype or "read").lower()
	if eff_ptype in WRITE_PTYPES or eff_ptype not in READ_PTYPES:
		return None if (_is_system(user) and is_v6_write_authorized()) else False
	if _is_v6_admin(user):
		return None
	if not _has_leader_scope(user):
		return False
	resolved, is_doctype_level = _resolve_doc("CSKH Phone Conflict", doc)
	if is_doctype_level:
		return None
	if resolved is None:
		return False
	req_by = (
		resolved.get("requested_by") if hasattr(resolved, "get") else getattr(resolved, "requested_by", None)
	)
	if req_by == user:
		return None
	if req_by and _in_team(user, req_by):
		return None
	return False


def audit_event_query_conditions(user: str | None = None, **kwargs) -> str:
	user = user or frappe.session.user
	if _is_v6_admin(user):
		return ""
	if _has_leader_scope(user):
		wi_pred = leader_authorized_work_item_sql(user, wi_alias="wi_ae")
		return (
			f"`tabCSKH Audit Event`.`work_item` in ("
			f"select `wi_ae`.`name` from `tabCSKH Work Item` `wi_ae` where {wi_pred})"
		)
	return "1=0"


def audit_event_has_permission(doc, ptype: str = "read", user: str | None = None, **kwargs):
	user = user or frappe.session.user
	eff_ptype = (ptype or "read").lower()
	if eff_ptype in WRITE_PTYPES or eff_ptype not in READ_PTYPES:
		return None if (_is_system(user) and is_v6_write_authorized()) else False
	if _is_v6_admin(user):
		return None
	if _has_leader_scope(user):
		resolved, is_doctype_level = _resolve_doc("CSKH Audit Event", doc)
		if is_doctype_level:
			return None
		if resolved is None:
			return False
		wi_name = (
			resolved.get("work_item") if hasattr(resolved, "get") else getattr(resolved, "work_item", None)
		)
		if wi_name:
			return None if is_work_item_readable_for_workflow(str(wi_name), user=user) else False
	return False
