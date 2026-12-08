app_name = "crm_cskh"
app_title = "Worker care"
app_publisher = "CRM-CSKH Project"
app_description = "CRM CSKH custom app (P0 scaffold)"
app_email = "noreply@example.com"
# Cần rà soát: crm_cskh là code tự phát triển chạy cùng Frappe CRM (AGPL-3.0).
# Chưa kết luận pháp lý về nghĩa vụ nguồn mở của bản triển khai; xem P0 §4.3 (B1).
app_license = "agpl-3.0"

# The P1 DocTypes. Their role permissions are declared in the DocType JSON and
# their row-level scope is enforced by `crm_cskh.p1_permissions` (ADR-P1-07).
P1_DOCTYPES = (
	"CSKH Campaign",
	"CSKH Assignment Rule",
	"CSKH Work Item",
	"CSKH Assignment History",
	"CSKH Import Batch",
	"CSKH Import Batch Lead",
	"CSKH Distribution Run",
	"CSKH Identity Index",
	"CSKH Active Claim",
)

P2_DOCTYPES = (
	"CSKH Outcome Code",
	"CSKH Policy",
	"CSKH Contact Attempt",
	"CSKH Attempt Correction",
)

P3_DOCTYPES = (
	"CSKH Team Membership History",
	"CSKH Working Calendar",
	"CSKH Working Shift",
	"CSKH SLA Obligation",
	"CSKH Dirty Scope",
	"CSKH KPI Run",
	"CSKH KPI Snapshot",
	"CSKH QA Review",
	"CSKH Export Job",
)

V6_DOCTYPES = (
	"CSKH Referrer",
	"CSKH Receiving Unit",
	"CSKH Worker Phone",
	"CSKH Import Row",
	"CSKH Phone Conflict",
	"CSKH Interview Appointment",
	"CSKH Joining Appointment",
	"CSKH Placement",
	"CSKH Workday Confirmation",
	"CSKH Milestone Event",
	"CSKH Audit Event",
)

# Fixtures
# ------------------
# Metadata do crm_cskh quản lý qua file (P0-B §B2, P1 §6.2, P2 §6).
fixtures = [
	{
		"doctype": "Custom Field",
		"filters": [
			[
				"name",
				"in",
				[
					"CRM Lead-cskh_poc_marker",
					"CRM Lead-cskh_is_placeholder_name",
					"CRM Lead-cskh_do_not_contact",
					"CRM Lead-cskh_dnc_reason",
					"CRM Lead-cskh_dnc_at",
					"CRM Lead-cskh_dnc_work_item",
					"CRM Lead-cskh_birth_year",
					"CRM Lead-cskh_gender",
					"CRM Lead-cskh_current_area",
					"CRM Lead-cskh_id_card_status",
					"CRM Lead-cskh_worker_tags",
					"CRM Lead-cskh_zalo_phone",
					"CRM Lead-cskh_worker_code",
					"CRM Lead-cskh_raw_phone_initial",
					"CRM Lead-cskh_initial_source_group",
					"CRM Lead-cskh_initial_source_detail",
					"CRM Lead-cskh_initial_referrer",
					"CRM Lead-cskh_lifecycle_state",
					"CRM Lead-cskh_recare_eligible_from",
					"CRM Task-cskh_work_item",
					"CRM Task-cskh_is_followup",
					"CRM Task-cskh_source_attempt",
					"CRM Task-cskh_completed_attempt",
					"CRM Task-cskh_completion_reason",
					"CRM Task-cskh_reschedule_count",
					"CRM Task-cskh_task_history_json",
					"CRM Task-cskh_task_type",
					"CRM Task-cskh_placement",
					"CRM Task-cskh_dedup_key",
					"CRM Lead Source-cskh_source_group",
					"CRM Lead Source-cskh_normalized_name_key",
				],
			]
		],
	},
	{
		"doctype": "CRM Form Script",
		"filters": [
			[
				"name",
				"in",
				[
					"CSKH - Open CSKH Page",
					"CSKH - Open Lead CSKH Workspace",
					"CSKH - Open CSKH Page from Deal",
				],
			]
		],
	},
]

# Apps
# ------------------

# required_apps = []

setup_wizard_requires = "/assets/crm_cskh/cskh/setup-wizard.js"

# Each item in the list will be shown as an app in the apps page and CRM App Switcher
add_to_apps_screen = [
	{
		"name": "crm_cskh",
		"logo": "/assets/crm_cskh/cskh/logo.svg",
		"title": "Worker care",
		"route": "/cskh",
		"has_permission": "crm_cskh.cskh_sidebar.has_app_permission",
	}
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
app_include_css = "/assets/crm_cskh/cskh/desk-theme.css"
# app_include_js = "/assets/crm_cskh/js/crm_cskh.js"

# include js, css files in header of web template
web_include_css = "/assets/crm_cskh/cskh/web-theme.css"
# web_include_js = "/assets/crm_cskh/js/crm_cskh.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "crm_cskh/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "crm_cskh/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }
role_home_page = {
	"Sales User": "cskh",
	"Sales Manager": "cskh",
	"CSKH CRM Admin": "cskh",
	"CSKH BOD Viewer": "cskh",
	"System Manager": "cskh",
}

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "crm_cskh.utils.jinja_methods",
# 	"filters": "crm_cskh.utils.jinja_filters"
# }

# Installation & Migration
# ------------------------

after_install = [
	"crm_cskh.patches.v2_0.p2_schema_and_seeds.execute",
	"crm_cskh.patches.v3_0.p3_schema_and_seeds.execute",
	"crm_cskh.patches.v5_0.kcn_worker_care_7days.execute",
	"crm_cskh.patches.v6_0.marketing_crm_lifecycle.execute",
]
after_migrate = [
	"crm_cskh.patches.v2_0.p2_schema_and_seeds.execute",
	"crm_cskh.patches.v3_0.p3_schema_and_seeds.execute",
	"crm_cskh.patches.v5_0.kcn_worker_care_7days.execute",
	"crm_cskh.patches.v6_0.marketing_crm_lifecycle.execute",
]

# Uninstallation
# ------------

# before_uninstall = "crm_cskh.uninstall.before_uninstall"
# after_uninstall = "crm_cskh.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "crm_cskh.utils.before_app_install"
# after_app_install = "crm_cskh.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "crm_cskh.utils.before_app_uninstall"
# after_app_uninstall = "crm_cskh.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "crm_cskh.build.after_build"

# To hook into the build process of other apps
# The list of apps being built is passed as an argument

# after_app_build = "crm_cskh.build.after_app_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "crm_cskh.notifications.get_notification_config"

# Awesome Bar
# -----------
# Extra search results: list of dicts with label, description, route, index.
# route: ["List", "ToDo"], "/desk/docs/some/page", or "https://example.com"
# awesomebar_search = ["crm_cskh.search.awesomebar_results"]

# Permissions
# -----------
# Permissions evaluated in scripted ways

permission_query_conditions = {
	"CRM Lead": "crm_cskh.permissions.lead_query_conditions",
	"CRM Lead Source": "crm_cskh.v6_permissions.lead_source_query_conditions",
	"CRM Deal": "crm_cskh.permissions.deal_query_conditions",
	"CRM Call Log": "crm_cskh.permissions.linked_lead_query_conditions",
	"CRM Task": "crm_cskh.permissions.linked_lead_query_conditions",
	"FCRM Note": "crm_cskh.permissions.linked_lead_query_conditions",
	"Comment": "crm_cskh.permissions.linked_lead_query_conditions",
	"File": "crm_cskh.permissions.linked_lead_query_conditions",
	"ToDo": "crm_cskh.permissions.linked_lead_query_conditions",
}

has_permission = {
	"CRM Lead": "crm_cskh.permissions.lead_has_permission",
	"CRM Lead Source": "crm_cskh.v6_permissions.lead_source_has_permission",
	"CRM Deal": "crm_cskh.permissions.deal_has_permission",
	"CRM Call Log": "crm_cskh.permissions.linked_lead_has_permission",
	"CRM Task": "crm_cskh.permissions.linked_lead_has_permission",
	"FCRM Note": "crm_cskh.permissions.linked_lead_has_permission",
	"Comment": "crm_cskh.permissions.linked_lead_has_permission",
	"File": "crm_cskh.permissions.linked_lead_has_permission",
	"ToDo": "crm_cskh.permissions.linked_lead_has_permission",
}

doc_events = {
	"CRM Lead": {
		"before_insert": "crm_cskh.p2_models.validate_crm_lead_dnc_fields",
		"validate": [
			"crm_cskh.permissions.validate_lead_owner",
			"crm_cskh.p2_models.validate_crm_lead_dnc_fields",
		],
		"before_save": "crm_cskh.p2_models.validate_crm_lead_dnc_fields",
		"on_update": [
			"crm_cskh.p2_models.validate_crm_lead_dnc_fields",
			"crm_cskh.permissions.clear_stale_lead_shares",
		],
	},
	"CRM Lead Source": {
		"before_insert": "crm_cskh.v6_models.validate_crm_lead_source",
		"validate": "crm_cskh.v6_models.validate_crm_lead_source",
	},
	"ToDo": {"validate": "crm_cskh.permissions.validate_lead_assignment"},
	"CRM Task": {
		"validate": "crm_cskh.p2_models.validate_cskh_followup_task",
		"on_trash": "crm_cskh.p2_models.prevent_cskh_followup_task_trash",
	},
	"CRM Sales Hierarchy": {
		"after_insert": "crm_cskh.services.attribution.on_sales_hierarchy_change",
		"on_update": "crm_cskh.services.attribution.on_sales_hierarchy_change",
		"on_trash": "crm_cskh.services.attribution.on_sales_hierarchy_trash",
	},
	"CRM Holiday List": {
		"validate": "crm_cskh.p3_models.guard_crm_holiday_list_mutation",
		"before_save": "crm_cskh.p3_models.guard_crm_holiday_list_mutation",
		"on_trash": "crm_cskh.p3_models.guard_crm_holiday_list_mutation",
	},
	"User": {
		"on_update": "crm_cskh.permissions.on_user_security_change",
	},
}

override_whitelisted_methods = {
	"frappe.core.doctype.data_export.exporter.export_data": "crm_cskh.api.guarded_reporting.data_export",
	"frappe.desk.reportview.get": "crm_cskh.api.guarded_reporting.reportview_get",
	"frappe.desk.reportview.get_count": "crm_cskh.api.guarded_reporting.reportview_get_count",
	"frappe.desk.reportview.get_list": "crm_cskh.api.guarded_reporting.reportview_get_list",
	"frappe.desk.reportview.export_query": "crm_cskh.api.guarded_reporting.reportview_export_query",
	"frappe.desk.query_report.run": "crm_cskh.api.guarded_reporting.query_report_run",
	"frappe.desk.query_report.export_query": "crm_cskh.api.guarded_reporting.query_report_export_query",
	"frappe.desk.search.search_link": "crm_cskh.api.guarded_crm.search_link",
	"frappe.desk.search.search_widget": "crm_cskh.api.guarded_crm.search_widget",
	"frappe.client.validate_link": "crm_cskh.api.guarded_crm.validate_link",
	"frappe.client.get_value": "crm_cskh.api.guarded_crm.client_get_value",
	"frappe.client.get_count": "crm_cskh.api.guarded_crm.client_get_count",
	"frappe.client.set_value": "crm_cskh.api.guarded_crm.client_set_value",
	"frappe.client.bulk_update": "crm_cskh.api.guarded_crm.client_bulk_update",
	"crm.api.dashboard.get_dashboard": "crm_cskh.api.guarded_reporting.crm_manager_dashboard",
	"crm.api.dashboard.get_chart": "crm_cskh.api.guarded_reporting.crm_manager_chart",
	"crm.integrations.api.get_contact_by_phone_number": "crm_cskh.api.guarded_crm.get_contact_by_phone_number",
	"crm.integrations.api.get_contact_lead_or_deal_from_number": "crm_cskh.api.guarded_crm.get_contact_lead_or_deal_from_number",
	"crm.fcrm.doctype.crm_call_log.crm_call_log.get_call_log": "crm_cskh.api.guarded_crm.get_call_log",
	"crm.api.doc.remove_assignments": "crm_cskh.permissions.remove_assignments",
	"crm.api.doc.delete_bulk_docs": "crm_cskh.api.guarded_crm.delete_bulk_docs",
	"crm.api.doc.get_assigned_users": "crm_cskh.api.guarded_crm.get_assigned_users",
	"frappe.desk.form.assign_to.add": "crm_cskh.api.guarded_crm.add_assignment",
	"crm.api.doc.get_linked_docs_of_document": "crm_cskh.api.guarded_crm.get_linked_docs_of_document",
	"crm.api.activities.get_linked_calls": "crm_cskh.api.guarded_crm.get_linked_calls",
	"crm.api.activities.get_linked_notes": "crm_cskh.api.guarded_crm.get_linked_notes",
	"crm.api.activities.get_linked_tasks": "crm_cskh.api.guarded_crm.get_linked_tasks",
	"crm.api.activities.get_attachments": "crm_cskh.api.guarded_crm.get_attachments",
	"crm.api.activities.get_activities": "crm_cskh.api.guarded_crm.get_activities",
}

# DocType Class
# ---------------
# Override standard doctype classes

# override_doctype_class = {
# 	"ToDo": "custom_app.overrides.CustomToDo"
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

# Scheduled Tasks
# ---------------

# scheduler_events = {
# 	"all": [
# 		"crm_cskh.tasks.all"
# 	],
# 	"daily": [
# 		"crm_cskh.tasks.daily"
# 	],
# 	"hourly": [
# 		"crm_cskh.tasks.hourly"
# 	],
# 	"weekly": [
# 		"crm_cskh.tasks.weekly"
# 	],
# 	"monthly": [
# 		"crm_cskh.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "crm_cskh.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "crm_cskh.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "crm_cskh.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
before_request = [
	"crm_cskh.i18n.set_guest_language",
	"crm_cskh.p1_errors.clear_p1_error_context",
	"crm_cskh.services.pdf_hooks.ensure_pdf_runtime_hooks",
]
update_website_context = ["crm_cskh.i18n.update_website_context"]
after_request = ["crm_cskh.errors.normalize_error_response", "crm_cskh.p1_errors.normalize_p1_error_response"]

# Job & Print Events
# ------------------
before_job = ["crm_cskh.services.pdf_hooks.ensure_pdf_runtime_hooks"]
before_tests = ["crm_cskh.services.pdf_hooks.ensure_pdf_runtime_hooks"]
on_print_pdf = ["crm_cskh.services.pdf_hooks.on_print_pdf"]
# after_job = ["crm_cskh.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

auth_hooks = [
	"crm_cskh.p1_permissions.enforce_p1_filter_field_permissions",
	"crm_cskh.p2_models.enforce_lead_dnc_request_guard",
]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []


scheduler_events = {
	"cron": {
		"*/5 * * * *": [
			"crm_cskh.jobs.evaluate_sla.evaluate_sla_obligations",
			"crm_cskh.jobs.recompute_kpi.drain_dirty_kpi_scopes",
		],
	},
	"hourly": [
		"crm_cskh.jobs.run_export.expire_stale_exports",
		"crm_cskh.services.marketing_placement.materialize_due_care_reminders",
	],
	"daily": [
		"crm_cskh.jobs.recompute_kpi.refresh_current_standard_periods",
	],
}

# The P1 DocTypes get their row-level scope from `crm_cskh.p1_permissions`
# (ADR-P1-07). The role permissions themselves live in the DocType JSON.
permission_query_conditions.update(
	{
		"CSKH Campaign": "crm_cskh.p1_permissions.campaign_query_conditions",
		"CSKH Assignment Rule": "crm_cskh.p1_permissions.rule_query_conditions",
		"CSKH Work Item": "crm_cskh.p1_permissions.work_item_query_conditions",
		"CSKH Assignment History": "crm_cskh.p1_permissions.assignment_history_query_conditions",
		"CSKH Import Batch": "crm_cskh.p1_permissions.import_batch_query_conditions",
		"CSKH Import Batch Lead": "crm_cskh.p1_permissions.import_batch_query_conditions",
		"CSKH Distribution Run": "crm_cskh.p1_permissions.distribution_run_query_conditions",
		"CSKH Identity Index": "crm_cskh.p1_permissions.system_only_query_conditions",
		"CSKH Active Claim": "crm_cskh.p1_permissions.system_only_query_conditions",
		"CSKH Outcome Code": "crm_cskh.p2_permissions.outcome_code_query_conditions",
		"CSKH Policy": "crm_cskh.p2_permissions.policy_query_conditions",
		"CSKH Contact Attempt": "crm_cskh.p2_permissions.contact_attempt_query_conditions",
		"CSKH Attempt Correction": "crm_cskh.p2_permissions.attempt_correction_query_conditions",
		"CSKH Working Calendar": "crm_cskh.p3_permissions.working_calendar_query_conditions",
		"CSKH Team Membership History": "crm_cskh.p3_permissions.team_membership_history_query_conditions",
		"CSKH SLA Obligation": "crm_cskh.p3_permissions.sla_obligation_query_conditions",
		"CSKH Dirty Scope": "crm_cskh.p3_permissions.dirty_scope_query_conditions",
		"CSKH KPI Run": "crm_cskh.p3_permissions.kpi_run_query_conditions",
		"CSKH KPI Snapshot": "crm_cskh.p3_permissions.kpi_snapshot_query_conditions",
		"CSKH QA Review": "crm_cskh.p3_permissions.qa_review_query_conditions",
		"CSKH Export Job": "crm_cskh.p3_permissions.export_job_query_conditions",
		"CSKH Referrer": "crm_cskh.v6_permissions.referrer_query_conditions",
		"CSKH Receiving Unit": "crm_cskh.v6_permissions.catalog_query_conditions",
		"CSKH Worker Phone": "crm_cskh.v6_permissions.worker_phone_query_conditions",
		"CSKH Import Row": "crm_cskh.v6_permissions.import_row_query_conditions",
		"CSKH Phone Conflict": "crm_cskh.v6_permissions.phone_conflict_query_conditions",
		"CSKH Interview Appointment": "crm_cskh.v6_permissions.interview_appointment_query_conditions",
		"CSKH Joining Appointment": "crm_cskh.v6_permissions.joining_appointment_query_conditions",
		"CSKH Placement": "crm_cskh.v6_permissions.placement_query_conditions",
		"CSKH Workday Confirmation": "crm_cskh.v6_permissions.workday_confirmation_query_conditions",
		"CSKH Milestone Event": "crm_cskh.v6_permissions.milestone_event_query_conditions",
		"CSKH Audit Event": "crm_cskh.v6_permissions.audit_event_query_conditions",
	}
)

has_permission.update(
	{
		"CSKH Campaign": "crm_cskh.p1_permissions.campaign_has_permission",
		"CSKH Assignment Rule": "crm_cskh.p1_permissions.rule_has_permission",
		"CSKH Work Item": "crm_cskh.p1_permissions.work_item_has_permission",
		"CSKH Assignment History": "crm_cskh.p1_permissions.assignment_history_has_permission",
		"CSKH Import Batch": "crm_cskh.p1_permissions.import_batch_has_permission",
		"CSKH Import Batch Lead": "crm_cskh.p1_permissions.import_batch_lead_has_permission",
		"CSKH Distribution Run": "crm_cskh.p1_permissions.distribution_run_has_permission",
		"CSKH Identity Index": "crm_cskh.p1_permissions.system_only_has_permission",
		"CSKH Active Claim": "crm_cskh.p1_permissions.system_only_has_permission",
		"CSKH Outcome Code": "crm_cskh.p2_permissions.outcome_code_has_permission",
		"CSKH Policy": "crm_cskh.p2_permissions.policy_has_permission",
		"CSKH Contact Attempt": "crm_cskh.p2_permissions.contact_attempt_has_permission",
		"CSKH Attempt Correction": "crm_cskh.p2_permissions.attempt_correction_has_permission",
		"CSKH Working Calendar": "crm_cskh.p3_permissions.working_calendar_has_permission",
		"CSKH Team Membership History": "crm_cskh.p3_permissions.team_membership_history_has_permission",
		"CSKH SLA Obligation": "crm_cskh.p3_permissions.sla_obligation_has_permission",
		"CSKH Dirty Scope": "crm_cskh.p3_permissions.dirty_scope_has_permission",
		"CSKH KPI Run": "crm_cskh.p3_permissions.kpi_run_has_permission",
		"CSKH KPI Snapshot": "crm_cskh.p3_permissions.kpi_snapshot_has_permission",
		"CSKH QA Review": "crm_cskh.p3_permissions.qa_review_has_permission",
		"CSKH Export Job": "crm_cskh.p3_permissions.export_job_has_permission",
		"CSKH Referrer": "crm_cskh.v6_permissions.referrer_has_permission",
		"CSKH Receiving Unit": "crm_cskh.v6_permissions.catalog_has_permission",
		"CSKH Worker Phone": "crm_cskh.v6_permissions.worker_phone_has_permission",
		"CSKH Import Row": "crm_cskh.v6_permissions.import_row_has_permission",
		"CSKH Phone Conflict": "crm_cskh.v6_permissions.phone_conflict_has_permission",
		"CSKH Interview Appointment": "crm_cskh.v6_permissions.interview_appointment_has_permission",
		"CSKH Joining Appointment": "crm_cskh.v6_permissions.joining_appointment_has_permission",
		"CSKH Placement": "crm_cskh.v6_permissions.placement_has_permission",
		"CSKH Workday Confirmation": "crm_cskh.v6_permissions.workday_confirmation_has_permission",
		"CSKH Milestone Event": "crm_cskh.v6_permissions.milestone_event_has_permission",
		"CSKH Audit Event": "crm_cskh.v6_permissions.audit_event_has_permission",
	}
)
