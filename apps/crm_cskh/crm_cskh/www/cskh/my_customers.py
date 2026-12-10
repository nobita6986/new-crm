"""Context for the CSKH My Customers page.

The page contains worker PII and active care workflows, so access is restricted
to `WORKFLOW_PII_ROLES` (`Sales User`, `Sales Manager`, `CSKH CRM Admin`),
denying pure `CSKH BOD Viewer` accounts with HTTP 403.
"""

from frappe import _

from crm_cskh.www.cskh_context import WORKFLOW_PII_ROLES, build_context


def get_context(context):
	return build_context(
		context,
		route="/cskh/my-customers",
		title=_("My customers"),
		subtitle=_("Customers assigned to me."),
		allowed_roles=WORKFLOW_PII_ROLES,
	)
