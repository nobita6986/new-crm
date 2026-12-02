"""T1A tests for P2 `/cskh/*` page gates, navigation matrix, timezone context, and fixtures.

Named `test_ui_p2_pages_and_context.py` so frozen `test_p1_*.py` / `test_p2_*.py`
backend inventories stay untouched while CI runs this module explicitly.
"""

import json
import os
from unittest import mock

import frappe

from crm_cskh import p2_strings
from crm_cskh.api import ownership_ui
from crm_cskh.tests.p2_base import P2TestCase
from crm_cskh.www import cskh_context
from crm_cskh.www.cskh import (
	callbacks as callbacks_page,
)
from crm_cskh.www.cskh import (
	index as index_page,
)
from crm_cskh.www.cskh import (
	my_customers as my_customers_page,
)
from crm_cskh.www.cskh import (
	progress as progress_page,
)
from crm_cskh.www.cskh import (
	settings as settings_page,
)
from crm_cskh.www.cskh import (
	work_item as work_item_page,
)


class TestUiP2PagesAndContext(P2TestCase):
	"""Verify P2 `/cskh/*` role gates, BOD PII exclusion, timezone context, and Form Scripts."""

	def tearDown(self):
		frappe.set_user("Administrator")
		super().tearDown()

	def _fresh_ctx(self):
		return frappe._dict({"boot": {}})

	def test_guest_is_denied_on_all_p2_pages(self):
		frappe.set_user("Guest")
		for mod in (
			index_page,
			my_customers_page,
			work_item_page,
			callbacks_page,
			progress_page,
			settings_page,
		):
			with self.assertRaises(frappe.PermissionError):
				mod.get_context(self._fresh_ctx())

	def test_staff_page_grants_and_navigation(self):
		frappe.set_user(self.staff_a)
		ctx = index_page.get_context(self._fresh_ctx())
		nav_keys = {item["key"] for item in ctx.cskh_navigation}
		self.assertTrue({"my-customers", "callbacks", "progress"}.issubset(nav_keys))
		self.assertTrue(nav_keys.issubset({"my-customers", "callbacks", "progress", "scorecard"}))
		self.assertTrue(ctx.cskh_capabilities["pii"])
		self.assertFalse(ctx.cskh_capabilities["can_manage_settings"])
		self.assertFalse(ctx.cskh_capabilities["can_review_correction"])

		# Staff may open workspace, callbacks, and progress
		for mod in (my_customers_page, work_item_page, callbacks_page, progress_page):
			page_ctx = mod.get_context(self._fresh_ctx())
			self.assertEqual(page_ctx.lang, "vi")
			self.assertIn("X-Frappe-CSRF-Token", page_ctx.cskh_csrf_header)

		# Staff is denied on settings
		with self.assertRaises(frappe.PermissionError):
			settings_page.get_context(self._fresh_ctx())

	def test_bod_is_denied_on_pii_p2_pages_and_allowed_on_zero_pii_pages(self):
		frappe.set_user(self.bod_user)
		ctx = index_page.get_context(self._fresh_ctx())
		nav_keys = {item["key"] for item in ctx.cskh_navigation}
		self.assertNotIn("callbacks", nav_keys)
		self.assertNotIn("import", nav_keys)
		self.assertIn("progress", nav_keys)
		self.assertNotIn("settings", nav_keys)
		self.assertFalse(ctx.cskh_capabilities["pii"])
		self.assertFalse(ctx.cskh_capabilities["can_manage_settings"])

		# BOD is denied on PII pages (`/cskh/work-item` and `/cskh/callbacks`)
		for pii_mod in (work_item_page, callbacks_page):
			with self.assertRaises(frappe.PermissionError):
				pii_mod.get_context(self._fresh_ctx())

		# BOD is allowed on 0-PII progress and read-only settings
		prog_ctx = progress_page.get_context(self._fresh_ctx())
		self.assertEqual(prog_ctx.cskh_route, "/cskh/progress")
		set_ctx = settings_page.get_context(self._fresh_ctx())
		self.assertEqual(set_ctx.cskh_route, "/cskh/settings")

	def test_leader_and_admin_page_capabilities(self):
		frappe.set_user(self.leader_a)
		leader_ctx = settings_page.get_context(self._fresh_ctx())
		self.assertFalse(leader_ctx.cskh_capabilities["can_manage_settings"])
		self.assertFalse(leader_ctx.cskh_capabilities["can_review_correction"])
		work_item_page.get_context(self._fresh_ctx())
		callbacks_page.get_context(self._fresh_ctx())

		frappe.set_user(self.admin_user)
		admin_ctx = settings_page.get_context(self._fresh_ctx())
		self.assertTrue(admin_ctx.cskh_capabilities["can_manage_settings"])
		self.assertTrue(admin_ctx.cskh_capabilities["can_review_correction"])

	def test_timezone_context_respects_site_and_user_timezone_with_safe_fallback(self):
		with mock.patch("frappe.utils.get_system_timezone", return_value="Asia/Ho_Chi_Minh"):
			frappe.db.set_value("User", self.staff_a, "time_zone", "", update_modified=False)
			tz_default = cskh_context.timezone_context(self.staff_a)
			self.assertEqual(tz_default["site"], "Asia/Ho_Chi_Minh")
			self.assertEqual(tz_default["effective"], "Asia/Ho_Chi_Minh")
			self.assertTrue(tz_default["server_now_iso"].endswith("+07:00"))

			frappe.db.set_value("User", self.staff_a, "time_zone", "Asia/Tokyo", update_modified=False)
			tz_tokyo = cskh_context.timezone_context(self.staff_a)
			self.assertEqual(tz_tokyo["site"], "Asia/Ho_Chi_Minh")
			self.assertEqual(tz_tokyo["effective"], "Asia/Tokyo")
			self.assertTrue(tz_tokyo["server_now_iso"].endswith("+09:00"))

			frappe.db.set_value(
				"User", self.staff_a, "time_zone", "Invalid/NonExistentZone", update_modified=False
			)
			tz_fallback = cskh_context.timezone_context(self.staff_a)
			self.assertEqual(tz_fallback["effective"], "Asia/Ho_Chi_Minh")
			self.assertTrue(tz_fallback["server_now_iso"].endswith("+07:00"))

			frappe.db.set_value("User", self.staff_a, "time_zone", "", update_modified=False)

	def test_p2_error_codes_and_vietnamese_explanations_published_to_browser(self):
		frappe.set_user(self.staff_a)
		ctx = work_item_page.get_context(self._fresh_ctx())
		for code in p2_strings.P2_ERROR_CODES:
			self.assertIn(code, ctx.cskh_error_codes)
			self.assertTrue(ctx.cskh_error_texts.get(code), f"Missing Vietnamese text for {code}")
			self.assertNotEqual(
				ctx.cskh_error_texts[code],
				p2_strings.P2_ERROR_EXPLANATIONS[code],
				f"Error explanation for {code} was not translated to Vietnamese",
			)

	def test_lead_form_script_fixture_declares_open_care_workspace(self):
		fixture_path = os.path.join(os.path.dirname(__file__), "..", "fixtures", "crm_form_script.json")
		with open(fixture_path, encoding="utf-8") as fh:
			entries = json.load(fh)
		by_name = {row["name"]: row for row in entries}
		self.assertIn("CSKH - Open CSKH Page", by_name)
		self.assertIn("CSKH - Open Lead CSKH Workspace", by_name)
		lead_script = by_name["CSKH - Open Lead CSKH Workspace"]
		self.assertEqual(lead_script["dt"], "CRM Lead")
		self.assertEqual(lead_script["view"], "Form")
		self.assertEqual(lead_script["enabled"], 1)
		self.assertIn("/cskh/work-item?lead=", lead_script["script"])

	def test_o02_ownership_ui_assignees_respects_per_user_latest_rule_version(self):
		camp = self.make_campaign(title="Chiến dịch đa version O-02", team_scope=self.team_a)

		# staff_a has historical v1 (cap=5, enabled=1) superseded by v2 (cap=1, enabled=1) -> full at 1/1
		self.make_rule(camp, self.staff_a, weight=50, capacity=5, version=1, enabled=1, team=self.team_a)
		self.make_rule(camp, self.staff_a, weight=50, capacity=1, version=2, enabled=1, team=self.team_a)

		# staff_b remains at v1 (cap=5, enabled=1) -> still eligible even though staff_a is at v2
		self.make_rule(camp, self.staff_b, weight=50, capacity=5, version=1, enabled=1, team=self.team_a)

		# Assign via canonical P2 helper so Active Claim + open Assignment History interval stay reconciled
		self.make_assigned_work_item(camp, self.staff_a)

		frappe.set_user(self.admin_user)
		res = ownership_ui.assignees(campaign=camp)
		eligible_users = {row["user"] for row in res["items"]}
		self.assertNotIn(self.staff_a, eligible_users)
		self.assertIn(self.staff_b, eligible_users)

	def test_remediation_ui_templates_and_static_contracts_f_p2_01_04a_05(self):
		base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
		with open(os.path.join(base_dir, "www", "cskh", "my-customers.html"), encoding="utf-8") as fh:
			mine_html = fh.read()
		with open(os.path.join(base_dir, "www", "cskh", "progress.html"), encoding="utf-8") as fh:
			prog_html = fh.read()
		with open(os.path.join(base_dir, "public", "cskh", "my-customers.js"), encoding="utf-8") as fh:
			mine_js = fh.read()
		with open(os.path.join(base_dir, "public", "cskh", "progress.js"), encoding="utf-8") as fh:
			prog_js = fh.read()
		with open(os.path.join(base_dir, "public", "cskh", "work-item.js"), encoding="utf-8") as fh:
			wi_js = fh.read()

		# F-P2-04A: server-side care filter & pagination on My Customers + Scope table (no client-only 20-row filter)
		self.assertIn('id="mine-scope-care-filter"', mine_html)
		self.assertIn('id="mine-scope-prev"', mine_html)
		self.assertIn('id="mine-scope-next"', mine_html)
		self.assertNotIn("matchesClientCareFilter", mine_js)
		self.assertNotIn("filteredCount", mine_js)

		# F-P2-05: separate Work Item coverage vs Contact Attempts vs DNC Customer compliance
		self.assertIn('id="prog-wi-coverage-metrics"', prog_html)
		self.assertIn('id="prog-dnc-card"', prog_html)
		self.assertIn('id="prog-tz-badge"', prog_html)
		self.assertIn("Do-not-contact (DNC) customers", prog_js)
		self.assertNotIn("Do-not-contact (DNC) work items", prog_js)

		# F-P2-01: zero client-side DOM hiding or [H:...] regex stripping in timeline/history JS
		for js_src in (mine_js, wi_js):
			self.assertNotIn("[H:", js_src)
		self.assertNotIn("caps.bod", wi_js)
		history_table_slice = mine_js[
			mine_js.index("const events = (history && history.items)") : mine_js.index(
				"const allowItemTransfer = canItemBeTransferred(item)"
			)
		]
		self.assertIn("formatHistoryReason(event.reason)", history_table_slice)
		self.assertNotIn("caps.bod", history_table_slice)
		self.assertNotIn("allowPii", history_table_slice)

	def test_saas_shell_hooks_crm_theme_bridge_and_vietnamese_toggle_nav(self):
		from types import SimpleNamespace

		from crm_cskh import p1_errors as p1_err_hook
		from crm_cskh import p1_strings
		from crm_cskh.www.cskh_renderer import CskhPageRenderer

		self.assertIn("/assets/crm_cskh/cskh/desk-theme.css", frappe.get_hooks("app_include_css"))
		self.assertIn("/assets/crm_cskh/cskh/web-theme.css", frappe.get_hooks("web_include_css"))
		self.assertIn("/assets/crm_cskh/cskh/setup-wizard.js", frappe.get_hooks("setup_wizard_requires"))

		i18n_map = p1_strings.translated_map()
		self.assertEqual(i18n_map.get("Toggle navigation"), "Ẩn/hiện thanh điều hướng")

		frappe.set_user(self.staff_a)
		renderer = CskhPageRenderer(path="cskh")
		self.assertTrue(renderer.can_render())
		rendered_html = renderer.get_html()
		self.assertIn('id="cskh-root"', rendered_html)
		self.assertIn('class="cskh-sidebar"', rendered_html)
		self.assertIn("Ẩn/hiện thanh điều hướng", rendered_html)
		self.assertLess(
			rendered_html.index("/assets/crm_cskh/cskh/cskh.css"),
			rendered_html.index("</head>"),
		)

		crm_sample = (
			'<!doctype html><html><head><title>CRM</title></head><body><div id="app"></div></body></html>'
		)
		resp_staff = SimpleNamespace(data=crm_sample, status_code=200, mimetype="text/html")
		req_crm = SimpleNamespace(path="/crm/leads", method="GET")
		p1_err_hook.normalize_p1_error_response(resp_staff, req_crm)
		self.assertIn('data-cskh-crm-theme="1"', resp_staff.data)
		self.assertIn("crm-sidebar-bridge.js", resp_staff.data)

		frappe.set_user("Guest")
		resp_guest = SimpleNamespace(data=crm_sample, status_code=200, mimetype="text/html")
		p1_err_hook.normalize_p1_error_response(resp_guest, req_crm)
		self.assertNotIn('data-cskh-crm-theme="1"', resp_guest.data)
		self.assertNotIn("crm-sidebar-bridge.js", resp_guest.data)

	def test_branding_splash_image_context_ssr_sentinels_and_warm_cache_invalidation(self):
		from crm_cskh.services import runtime_cache
		from crm_cskh.www.cskh_renderer import CskhPageRenderer, _is_role_shareable_skeleton

		ws_doc = frappe.get_doc("Website Settings")
		orig_splash = ws_doc.splash_image
		orig_favicon = ws_doc.favicon
		logo_v1 = "/assets/crm_cskh/cskh/logo.svg?brand=hrpartner-v1"
		logo_v2 = "/assets/crm_cskh/cskh/logo.svg?brand=hrpartner-v2"
		logo_v3 = "/assets/crm_cskh/cskh/logo.svg?brand=hrpartner-v3"
		try:
			with runtime_cache.enable_runtime_cache_for_test():
				frappe.set_user("Administrator")
				frappe.db.set_single_value("Website Settings", "splash_image", logo_v1)
				frappe.db.set_single_value(
					"Website Settings", "favicon", "/assets/crm_cskh/cskh/logo.svg?fav=v1"
				)

				# 1. Context resolves splash_image and preserves SSR sentinels when compiling skeleton
				frappe.set_user(self.staff_a)
				ctx = index_page.get_context(self._fresh_ctx())
				self.assertEqual(ctx.splash_image, logo_v1)

				renderer_a = CskhPageRenderer(path="cskh")
				self.assertTrue(renderer_a.can_render())
				html_a_1 = renderer_a.get_html()
				html_a_2 = renderer_a.get_html()  # Warm SSR skeleton cache hit
				self.assertIn(f'src="{logo_v1}"', html_a_1)
				self.assertIn('class="cskh-sidebar-logo is-brand-logo"', html_a_1)
				self.assertIn(f'src="{logo_v1}"', html_a_2)

				ssr_entries = list(runtime_cache.get_ssr_html_cache()._data.values())
				self.assertGreaterEqual(len(ssr_entries), 1)
				u_prof = runtime_cache.get_user_auth_profile(self.staff_a)
				self.assertTrue(
					_is_role_shareable_skeleton(
						ssr_entries[-1],
						live_user=self.staff_a,
						u_full_name=str(u_prof["full_name"] or ""),
						u_image=str(u_prof["user_image"] or ""),
					)
				)

				# Verify zero cross-user token leakage on warm role-shared skeleton
				frappe.set_user(self.staff_b)
				html_b = CskhPageRenderer(path="cskh").get_html()
				self.assertIn(self.staff_b, html_b)
				self.assertNotIn(self.staff_a, html_b)
				self.assertIn(f'src="{logo_v1}"', html_b)

				# 2. Warm-cache branding mutation via set_single_value must NOT retain old logo
				frappe.set_user("Administrator")
				frappe.db.set_single_value("Website Settings", "splash_image", logo_v2)
				runtime_cache.on_before_request()
				frappe.set_user(self.staff_a)
				html_v2 = CskhPageRenderer(path="cskh").get_html()
				self.assertIn(f'src="{logo_v2}"', html_v2)
				self.assertNotIn(logo_v1, html_v2)

				# 3. Warm-cache branding mutation via Document.save() must NOT retain old logo
				frappe.set_user("Administrator")
				ws_live = frappe.get_doc("Website Settings")
				ws_live.splash_image = logo_v3
				ws_live.save(ignore_permissions=True)
				runtime_cache.on_before_request()
				frappe.set_user(self.staff_a)
				html_v3 = CskhPageRenderer(path="cskh").get_html()
				self.assertIn(f'src="{logo_v3}"', html_v3)
				self.assertNotIn(logo_v2, html_v3)

				# 4. Clearing splash_image while cache is warm immediately restores default CSKH logo.svg
				frappe.set_user("Administrator")
				frappe.db.set_single_value("Website Settings", "splash_image", "")
				runtime_cache.on_before_request()
				frappe.set_user(self.staff_a)
				html_cleared = CskhPageRenderer(path="cskh").get_html()
				self.assertNotIn(logo_v3, html_cleared)
				self.assertNotIn("is-brand-logo", html_cleared)
				self.assertIn("/assets/crm_cskh/cskh/logo.svg?v=", html_cleared)
		finally:
			frappe.set_user("Administrator")
			frappe.db.set_single_value("Website Settings", "splash_image", orig_splash or "")
			frappe.db.set_single_value("Website Settings", "favicon", orig_favicon or "")
