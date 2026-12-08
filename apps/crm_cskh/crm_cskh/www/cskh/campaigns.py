"""Context for `/cskh/campaigns` (backward-compatible alias to `/cskh/phan-cong`).

Preserves the HTTP 200 route contract and role gate (`CAMPAIGN_READ_ROLES`) for
bookmarks and P4 S1 performance checks while rendering the streamlined
Assignment & Lead Sources workspace without campaign management forms.
"""

from frappe import _

from crm_cskh.www.cskh_context import CAMPAIGN_READ_ROLES, build_context, is_admin


def get_context(context):
	return build_context(
		context,
		route="/cskh/phan-cong",
		title=_("Assignment"),
		subtitle=_(
			"Assign contact records or batches by source to Marketing staff and manage the lead source catalog."
		),
		allowed_roles=CAMPAIGN_READ_ROLES,
	)
