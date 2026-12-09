"""Context for the CSKH Assignment & Lead Sources workspace (`/cskh/phan-cong`).

Provides two tabs inside a single Marketing menu entry ("Phân công"):
  1. "Phân công hồ sơ": pick leads or import batches by source, select staff and assign.
  2. "Nguồn khai thác": browse lead source catalog; actors with `can_manage_catalog`
     may add sources manually inline.
"""

from frappe import _

from crm_cskh.www.cskh_context import ASSIGNMENT_READ_ROLES, build_context


def get_context(context):
	return build_context(
		context,
		route="/cskh/phan-cong",
		title=_("Assignment"),
		subtitle=_(
			"Assign contact records or batches by source to Marketing staff and manage the lead source catalog."
		),
		allowed_roles=ASSIGNMENT_READ_ROLES,
	)
