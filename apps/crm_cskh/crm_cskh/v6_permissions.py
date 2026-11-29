"""Row-level & document-level permissions for v6 Marketing CRM DocTypes (`hooks.py`).

Enforces:
- `0 PII` (`1=0` / `False`) for `CSKH BOD Viewer` on all worker/cycle/appointment/placement/conflict/import-row tables.
- `Sales User` (`staff`) restricted strictly to their currently owned / authorized `CSKH Work Item`s or `CRM Lead`s.
- `Sales Manager` (`team_leader`) restricted strictly to their `CRM Sales Hierarchy` subtree (`L-23` cross-team guard).
- Write operations rejected outside `authorized_v6_write()` except for `System Manager` during controlled admin maintenance.
"""

from __future__ import annotations

import frappe

from crm_cskh import permissions as lead_permissions
from crm_cskh.p1_permissions import (
	READ_PTYPES,
	ROLE_BOD,
	_escape,
	_is_leader,
	_is_staff,
	_is_system,
	_resolve_doc,
	_roles,
	_team_bounds,
	import_batch_has_permission,
	import_batch_query_conditions,
	work_item_has_permission,
)
from crm_cskh.p2_permissions import leader_authorized_work_item_sql, staff_authorized_work_item_sql
from crm_cskh.v6_models import is_v6_write_authorized


def catalog_query_conditions(user: str | None = None) -> str:
	user = user or frappe.session.user
	if _is_system(user) or _is_leader(user) or _is_staff(user) or ROLE_BOD in _roles(user):
		return ""
	return "1=0"


def catalog_has_permission(doc, ptype: str = "read", user: str | None = None) -> bool:
	user = user or frappe.session.user
	if ptype in READ_PTYPES:
		return bool(_is_system(user) or _is_leader(user) or _is_staff(user) or ROLE_BOD in _roles(user))
	return bool(_is_system(user) and is_v6_write_authorized())


def worker_phone_query_conditions(user: str | None = None) -> str:
	user = user or frappe.session.user
	if _is_system(user):
		return ""
	if ROLE_BOD in _roles(user) and not (_is_leader(user) or _is_staff(user)):
		return "1=0"
	lead_cond = lead_permissions.lead_query_conditions(user)
	if not lead_cond:
		return ""
	if lead_cond == "1=0":
		return "1=0"
	return (
		f"`tabCSKH Worker Phone`.`lead` in (select `tabCRM Lead`.`name` from `tabCRM Lead` where {lead_cond})"
	)


def worker_phone_has_permission(doc, ptype: str = "read", user: str | None = None) -> bool:
	user = user or frappe.session.user
	if ptype not in READ_PTYPES:
		return bool(_is_system(user) and is_v6_write_authorized())
	if _is_system(user):
		return True
	if ROLE_BOD in _roles(user) and not (_is_leader(user) or _is_staff(user)):
		return False
	d = _resolve_doc("CSKH Worker Phone", doc)
	if not d or not getattr(d, "lead", None):
		return False
	return bool(lead_permissions.lead_has_permission(d.lead, "read", user=user))


def _work_item_linked_query_conditions(doctype: str, user: str | None = None) -> str:
	user = user or frappe.session.user
	if _is_system(user):
		return ""
	if ROLE_BOD in _roles(user) and not (_is_leader(user) or _is_staff(user)):
		return "1=0"
	if _is_leader(user):
		wi_pred = leader_authorized_work_item_sql(user, wi_alias="wi_v6")
		return f"`tab{doctype}`.`work_item` in (select `wi_v6`.`name` from `tabCSKH Work Item` `wi_v6` where {wi_pred})"
	if _is_staff(user):
		wi_pred = staff_authorized_work_item_sql(user, wi_alias="wi_v6")
		return f"`tab{doctype}`.`work_item` in (select `wi_v6`.`name` from `tabCSKH Work Item` `wi_v6` where {wi_pred})"
	return "1=0"


def _work_item_linked_has_permission(doctype: str, doc, ptype: str = "read", user: str | None = None) -> bool:
	user = user or frappe.session.user
	if ptype not in READ_PTYPES:
		return bool(_is_system(user) and is_v6_write_authorized())
	if _is_system(user):
		return True
	if ROLE_BOD in _roles(user) and not (_is_leader(user) or _is_staff(user)):
		return False
	d = _resolve_doc(doctype, doc)
	if not d or not getattr(d, "work_item", None):
		return False
	return bool(work_item_has_permission(d.work_item, "read", user=user))


def interview_appointment_query_conditions(user: str | None = None) -> str:
	return _work_item_linked_query_conditions("CSKH Interview Appointment", user)


def interview_appointment_has_permission(doc, ptype: str = "read", user: str | None = None) -> bool:
	return _work_item_linked_has_permission("CSKH Interview Appointment", doc, ptype, user)


def joining_appointment_query_conditions(user: str | None = None) -> str:
	return _work_item_linked_query_conditions("CSKH Joining Appointment", user)


def joining_appointment_has_permission(doc, ptype: str = "read", user: str | None = None) -> bool:
	return _work_item_linked_has_permission("CSKH Joining Appointment", doc, ptype, user)


def placement_query_conditions(user: str | None = None) -> str:
	return _work_item_linked_query_conditions("CSKH Placement", user)


def placement_has_permission(doc, ptype: str = "read", user: str | None = None) -> bool:
	return _work_item_linked_has_permission("CSKH Placement", doc, ptype, user)


def workday_confirmation_query_conditions(user: str | None = None) -> str:
	return _work_item_linked_query_conditions("CSKH Workday Confirmation", user)


def workday_confirmation_has_permission(doc, ptype: str = "read", user: str | None = None) -> bool:
	return _work_item_linked_has_permission("CSKH Workday Confirmation", doc, ptype, user)


def milestone_event_query_conditions(user: str | None = None) -> str:
	return _work_item_linked_query_conditions("CSKH Milestone Event", user)


def milestone_event_has_permission(doc, ptype: str = "read", user: str | None = None) -> bool:
	return _work_item_linked_has_permission("CSKH Milestone Event", doc, ptype, user)


def import_row_query_conditions(user: str | None = None) -> str:
	user = user or frappe.session.user
	if _is_system(user):
		return ""
	if ROLE_BOD in _roles(user) and not (_is_leader(user) or _is_staff(user)):
		return "1=0"
	if _is_leader(user):
		bounds = _team_bounds(user)
		if bounds:
			lft_sql, rgt_sql = _escape(bounds[0]), _escape(bounds[1])
			return (
				f"`tabCSKH Import Row`.`import_batch` in ("
				f"select `ib`.`name` from `tabCSKH Import Batch` `ib` "
				f"where `ib`.`owner` in (select `m`.`user` from `tabCRM Sales Hierarchy` `m` "
				f"where `m`.`lft` >= {lft_sql} and `m`.`rgt` <= {rgt_sql} and `m`.`user` is not null) "
				f"or `ib`.`owner` = {_escape(user)})"
			)
	if _is_staff(user):
		return (
			f"`tabCSKH Import Row`.`import_batch` in ("
			f"select `ib`.`name` from `tabCSKH Import Batch` `ib` where `ib`.`owner` = {_escape(user)})"
		)
	batch_cond = import_batch_query_conditions(user)
	if batch_cond == "1=0":
		return "1=0"
	return ""


def import_row_has_permission(doc, ptype: str = "read", user: str | None = None) -> bool:
	user = user or frappe.session.user
	if ptype not in READ_PTYPES:
		return bool(_is_system(user) and is_v6_write_authorized())
	if _is_system(user):
		return True
	if ROLE_BOD in _roles(user) and not (_is_leader(user) or _is_staff(user)):
		return False
	d = _resolve_doc("CSKH Import Row", doc)
	if not d or not getattr(d, "import_batch", None):
		return False
	batch_owner = frappe.db.get_value("CSKH Import Batch", d.import_batch, "owner")
	if batch_owner == user:
		return True
	return bool(import_batch_has_permission(d.import_batch, "read", user=user))


def phone_conflict_query_conditions(user: str | None = None) -> str:
	user = user or frappe.session.user
	if _is_system(user):
		return ""
	if _is_leader(user):
		bounds = _team_bounds(user)
		if bounds:
			lft_sql, rgt_sql = _escape(bounds[0]), _escape(bounds[1])
			return (
				f"(`tabCSKH Phone Conflict`.`requested_by` = {_escape(user)} "
				f"or `tabCSKH Phone Conflict`.`requested_by` in ("
				f"select `m`.`user` from `tabCRM Sales Hierarchy` `m` "
				f"where `m`.`lft` >= {lft_sql} and `m`.`rgt` <= {rgt_sql} and `m`.`user` is not null))"
			)
		return f"`tabCSKH Phone Conflict`.`requested_by` = {_escape(user)}"
	return "1=0"


def phone_conflict_has_permission(doc, ptype: str = "read", user: str | None = None) -> bool:
	user = user or frappe.session.user
	if ptype not in READ_PTYPES:
		return bool(_is_system(user) and is_v6_write_authorized())
	if _is_system(user):
		return True
	if not _is_leader(user):
		return False
	d = _resolve_doc("CSKH Phone Conflict", doc)
	if not d:
		return False
	if getattr(d, "requested_by", None) == user:
		return True
	bounds = _team_bounds(user)
	if not bounds or not getattr(d, "requested_by", None):
		return False
	row = frappe.db.sql(
		"select 1 from `tabCRM Sales Hierarchy` where `user` = %s and `lft` >= %s and `rgt` <= %s limit 1",
		(d.requested_by, bounds[0], bounds[1]),
	)
	return bool(row)


def audit_event_query_conditions(user: str | None = None) -> str:
	user = user or frappe.session.user
	if _is_system(user):
		return ""
	if _is_leader(user):
		wi_pred = leader_authorized_work_item_sql(user, wi_alias="wi_ae")
		return (
			f"`tabCSKH Audit Event`.`work_item` in ("
			f"select `wi_ae`.`name` from `tabCSKH Work Item` `wi_ae` where {wi_pred})"
		)
	return "1=0"


def audit_event_has_permission(doc, ptype: str = "read", user: str | None = None) -> bool:
	user = user or frappe.session.user
	if ptype not in READ_PTYPES:
		return bool(_is_system(user) and is_v6_write_authorized())
	if _is_system(user):
		return True
	if _is_leader(user):
		d = _resolve_doc("CSKH Audit Event", doc)
		if d and getattr(d, "work_item", None):
			return bool(work_item_has_permission(d.work_item, "read", user=user))
	return False
