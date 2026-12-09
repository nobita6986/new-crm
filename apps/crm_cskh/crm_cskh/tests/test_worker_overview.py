"""Site regressions for the daily care overview, outside frozen P1/P2 inventories."""

import json
from datetime import datetime
from unittest import mock

import frappe
from frappe.utils import add_to_date, now_datetime

from crm_cskh.api import ownership as ownership_api
from crm_cskh.api import worker_intake as worker_intake_api
from crm_cskh.api import worker_overview as overview_api
from crm_cskh.api import workflow as workflow_api
from crm_cskh.p2_models import set_lead_dnc_fields
from crm_cskh.services import identity as identity_service
from crm_cskh.services import ownership, read_model, runtime_cache, worker_overview
from crm_cskh.services.errors import Conflict, DoNotContact, Forbidden
from crm_cskh.services.phone_identity import normalize_vn_phone
from crm_cskh.tests.p2_base import P2TestCase


def assert_f_pilot_s1_01_worker_intake_orm_regression(tc: P2TestCase) -> None:
	"""Real Frappe/MariaDB ORM regression for `F-PILOT-S1-01` (`worker_intake.add_worker` & `bulk_add_workers`).

	Verifies against live MariaDB + Frappe `Document.insert()` / `_validate_selects()` (zero ORM mocks):
	  1. `CRM Lead-cskh_lifecycle_state` exists as a `Select` field allowing `active_care` and rejecting
	     `in_care` with a genuine `frappe.ValidationError` on `Document.insert()`.
	  2. A pure `Sales User` calling `crm_cskh.api.worker_intake.add_worker` for a brand-new phone in an
	     `Active` campaign creates `CRM Lead` (`cskh_lifecycle_state == 'active_care'`), `CSKH Identity Index`,
	     `CSKH Work Item` (`status == 'assigned'`, `source_type == 'self_sourced'`), `CSKH Active Claim`,
	     `CSKH Assignment History`, `CSKH Worker Phone`, `ToDo`, and `DocShare`.
	  3. Preserves RBAC (`Sales User` own read vs foreign `Sales User` / `BOD` / `Guest` / spoofed `actor`),
	     phone-protection rules (`already_owned_by_me`, colleague `ALREADY_ASSIGNED` with `0` PII leak,
	     `DoNotContact`), `bulk_add_workers`, and historical closed Work Item / Assignment History integrity
	     when reclaiming an `idle_pool` lead into `active_care`.
	"""
	frappe.set_user("Administrator")
	created_leads: list[str] = []
	created_wis: list[str] = []
	created_camps: list[str] = []
	created_phones: list[str] = []

	try:
		# 1. Prove Frappe/MariaDB ORM `Select` validation is LIVE (NOT mocked or bypassed)
		lead_meta = frappe.get_meta("CRM Lead")
		lifecycle_df = lead_meta.get_field("cskh_lifecycle_state")
		tc.assertIsNotNone(lifecycle_df, "CRM Lead-cskh_lifecycle_state Custom Field must exist in MariaDB")
		tc.assertEqual(lifecycle_df.fieldtype, "Select")
		valid_opts = set((lifecycle_df.options or "").split("\n"))
		tc.assertIn("active_care", valid_opts)
		tc.assertNotIn("in_care", valid_opts)

		probe_phone = tc.next_phone()
		sp_bad = f"sp_pilot_s1_bad_{frappe.generate_hash(length=6)}"
		frappe.db.savepoint(sp_bad)
		try:
			with tc.assertRaises(frappe.ValidationError):
				frappe.get_doc(
					{
						"doctype": "CRM Lead",
						"first_name": "[DỮ LIỆU GIẢ LẬP] Probe Invalid Lifecycle",
						"lead_name": "[DỮ LIỆU GIẢ LẬP] Probe Invalid Lifecycle",
						"mobile_no": normalize_vn_phone(probe_phone),
						"status": "New",
						"cskh_lifecycle_state": "in_care",
					}
				).insert(ignore_permissions=True)
		finally:
			frappe.db.rollback(save_point=sp_bad)

		# 2. Pure `Sales User` (`staff_a`, non-admin) adds brand-new phone into Active campaign via whitelisted API
		staff_a_roles = set(frappe.get_roles(tc.staff_a))
		tc.assertIn("Sales User", staff_a_roles)
		tc.assertNotIn("CSKH CRM Admin", staff_a_roles)
		tc.assertNotIn("System Manager", staff_a_roles)

		camp_code = f"PILOT-S1-{frappe.generate_hash(length=8)}"
		camp_doc = frappe.get_doc(
			{
				"doctype": "CSKH Campaign",
				"code": camp_code,
				"title": "[DỮ LIỆU GIẢ LẬP] Chiến dịch KCN Pilot S1",
				"status": "Active",
				"team_scope": tc.team_a,
				"factory_name": "[DỮ LIỆU GIẢ LẬP] NM Luxshare Quang Châu",
				"industrial_zone": "KCN Quang Châu",
				"target_workdays": 8,
				"allow_self_sourced": 1,
			}
		).insert(ignore_permissions=True)
		camp_id = str(camp_doc.name)
		created_camps.append(camp_id)

		phone_1 = tc.next_phone()
		canon_1 = normalize_vn_phone(phone_1)
		created_phones.append(canon_1)

		frappe.set_user(tc.staff_a)
		camp_list = worker_intake_api.campaigns()
		tc.assertIn(camp_id, {c["campaign"] for c in camp_list["items"]})
		pre_chk = worker_intake_api.check_phone(phone=phone_1)
		tc.assertEqual(pre_chk["status"], "available")
		tc.assertTrue(pre_chk["can_claim"])

		res = worker_intake_api.add_worker(
			phone=phone_1,
			full_name="[DỮ LIỆU GIẢ LẬP] Nguyễn Văn Pilot",
			campaign=camp_id,
			acquisition_channel="Facebook KCN",
			birth_year=1998,
			gender="Nam",
			current_area="Việt Yên, Bắc Giang",
			id_card_status="Có CCCD gốc",
			worker_tags="Đi làm ngay",
			request_id=tc.unique_key("pilot-s1-add1"),
		)
		lead_1 = str(res["lead"])
		wi_1 = str(res["work_item"])
		created_leads.append(lead_1)
		created_wis.append(wi_1)

		tc.assertEqual(res["status"], "claimed")
		tc.assertTrue(res["created_lead"])
		tc.assertEqual(res["assigned_to"], tc.staff_a)
		tc.assertEqual(res["campaign"], camp_id)
		tc.assertEqual(res["normalized_phone"], canon_1)
		tc.assertEqual(res["target_workdays"], 8)
		tc.assertEqual(res["worker_stage"], "new_contact")

		# Verify persisted MariaDB rows & full Frappe ORM `.validate()` on both `CRM Lead` and `CSKH Work Item`
		frappe.set_user("Administrator")
		lead_doc = frappe.get_doc("CRM Lead", lead_1)
		lead_doc.validate()
		tc.assertEqual(lead_doc.cskh_lifecycle_state, "active_care")

		sql_lead = frappe.db.sql(
			"""
			SELECT cskh_lifecycle_state, lead_owner, cskh_initial_source_group,
			       cskh_initial_source_detail, cskh_worker_code, cskh_gender, cskh_id_card_status
			FROM `tabCRM Lead`
			WHERE name = %s
			""",
			(lead_1,),
			as_dict=True,
		)[0]
		tc.assertEqual(sql_lead["cskh_lifecycle_state"], "active_care")
		tc.assertEqual(sql_lead["lead_owner"], tc.staff_a)
		tc.assertEqual(sql_lead["cskh_initial_source_group"], "facebook_ads")
		tc.assertEqual(sql_lead["cskh_initial_source_detail"], "Facebook KCN")
		tc.assertEqual(sql_lead["cskh_worker_code"], f"WKR-{lead_1}")
		tc.assertEqual(sql_lead["cskh_gender"], "Nam")
		tc.assertEqual(sql_lead["cskh_id_card_status"], "Có CCCD gốc")

		wi_doc = frappe.get_doc("CSKH Work Item", wi_1)
		wi_doc.validate()
		tc.assertEqual(wi_doc.status, "assigned")
		tc.assertEqual(wi_doc.assigned_to, tc.staff_a)
		tc.assertEqual(wi_doc.campaign, camp_id)
		tc.assertEqual(wi_doc.lead, lead_1)
		tc.assertEqual(wi_doc.source_type, "self_sourced")
		if frappe.db.has_column("CSKH Work Item", "cycle_source_group"):
			tc.assertEqual(wi_doc.cycle_source_group, "facebook_ads")
		tc.assertEqual(int(wi_doc.target_workdays or 0), 8)
		tc.assertEqual(wi_doc.worker_stage, "new_contact")

		tc.assertEqual(
			frappe.db.get_value("CSKH Identity Index", {"normalized_phone": canon_1}, "canonical_lead"),
			lead_1,
		)
		tc.assertEqual(frappe.db.get_value("CSKH Active Claim", {"lead": lead_1}, "work_item"), wi_1)
		hist_1 = frappe.db.get_all(
			"CSKH Assignment History",
			filters={"work_item": wi_1},
			fields=["name", "action", "to_user", "ownership_end"],
		)
		tc.assertEqual(len(hist_1), 1)
		tc.assertEqual(hist_1[0]["action"], "assign")
		tc.assertEqual(hist_1[0]["to_user"], tc.staff_a)
		tc.assertIsNone(hist_1[0]["ownership_end"])
		tc.assertTrue(
			frappe.db.exists(
				"CSKH Worker Phone",
				{"lead": lead_1, "normalized_phone": canon_1, "phone_role": "primary"},
			)
		)
		tc.assertTrue(
			frappe.db.exists(
				"ToDo",
				{
					"reference_type": "CRM Lead",
					"reference_name": lead_1,
					"allocated_to": tc.staff_a,
					"status": "Open",
				},
			)
		)
		tc.assertTrue(
			frappe.db.exists(
				"DocShare",
				{"share_doctype": "CRM Lead", "share_name": lead_1, "user": tc.staff_a, "read": 1},
			)
		)

		# 3. Permissions, phone-protection rules, DNC, historical data preservation, and bulk_add_workers
		tc.assertTrue(frappe.has_permission("CRM Lead", "read", lead_1, user=tc.staff_a))
		tc.assertFalse(frappe.has_permission("CRM Lead", "read", lead_1, user=tc.staff_c))
		detail_a = read_model.get_work_item_detail(wi_1, actor=tc.staff_a)
		tc.assertEqual(detail_a["work_item"]["name"], wi_1)
		with tc.assertRaises(Forbidden):
			read_model.get_work_item_detail(wi_1, actor=tc.staff_c)

		# Same owner re-adding canonical `+84...` variant -> `already_owned_by_me`, no duplicate Lead/WI
		frappe.set_user(tc.staff_a)
		dup_me = worker_intake_api.add_worker(
			phone=canon_1,
			campaign=camp_id,
			request_id=tc.unique_key("pilot-s1-dupme"),
		)
		tc.assertEqual(dup_me["status"], "already_owned_by_me")
		tc.assertFalse(dup_me["created_lead"])
		tc.assertEqual(dup_me["work_item"], wi_1)
		tc.assertEqual(frappe.db.get_value("CRM Lead", lead_1, "cskh_lifecycle_state"), "active_care")

		# Colleague `staff_b` -> `protected_other` (0 PII leaked) and `Conflict(ALREADY_ASSIGNED)`
		frappe.set_user(tc.staff_b)
		chk_other = worker_intake_api.check_phone(phone=phone_1)
		tc.assertEqual(chk_other["status"], "protected_other")
		tc.assertFalse(chk_other["can_claim"])
		chk_dump = json.dumps(chk_other, ensure_ascii=False)
		for secret_val in ("Nguyễn Văn Pilot", lead_1, wi_1, tc.staff_a):
			tc.assertNotIn(secret_val, chk_dump)

		with tc.assertRaises(Conflict) as ctx_conf:
			worker_intake_api.add_worker(
				phone=phone_1,
				full_name="[DỮ LIỆU GIẢ LẬP] Thử Trùng Bảo Hộ",
				campaign=camp_id,
				request_id=tc.unique_key("pilot-s1-colleague"),
			)
		tc.assertEqual(ctx_conf.exception.code, "ALREADY_ASSIGNED")

		# Unauthorized roles (`BOD`, `Guest`) and spoofed `actor` parameter fail closed (`Forbidden`)
		frappe.set_user(tc.bod_user)
		with tc.assertRaises(Forbidden):
			worker_intake_api.add_worker(phone=tc.next_phone(), campaign=camp_id)
		frappe.set_user("Guest")
		with tc.assertRaises(Forbidden):
			worker_intake_api.add_worker(phone=tc.next_phone(), campaign=camp_id)
		frappe.set_user(tc.staff_a)
		with tc.assertRaises(Forbidden):
			worker_intake_api.add_worker(phone=tc.next_phone(), campaign=camp_id, actor=tc.staff_b)

		# DNC lead blocked (`DoNotContact`) without mutating DNC lifecycle state
		frappe.set_user("Administrator")
		phone_dnc = tc.next_phone()
		canon_dnc = normalize_vn_phone(phone_dnc)
		created_phones.append(canon_dnc)
		lead_dnc_doc = frappe.get_doc(
			{
				"doctype": "CRM Lead",
				"first_name": "[DỮ LIỆU GIẢ LẬP] Lao Động DNC",
				"lead_name": "[DỮ LIỆU GIẢ LẬP] Lao Động DNC",
				"mobile_no": canon_dnc,
				"status": "New",
				"cskh_lifecycle_state": "do_not_contact",
			}
		).insert(ignore_permissions=True)
		lead_dnc = str(lead_dnc_doc.name)
		created_leads.append(lead_dnc)
		set_lead_dnc_fields(
			lead_dnc,
			{"cskh_do_not_contact": 1, "cskh_dnc_reason": "Yêu cầu không liên hệ"},
			update_modified=False,
		)
		identity_service.claim_canonical_identity(canon_dnc, lead_dnc)

		frappe.set_user(tc.staff_a)
		with tc.assertRaises(DoNotContact):
			worker_intake_api.add_worker(phone=phone_dnc, campaign=camp_id)
		tc.assertEqual(frappe.db.get_value("CRM Lead", lead_dnc, "cskh_lifecycle_state"), "do_not_contact")
		tc.assertEqual(frappe.db.count("CSKH Work Item", {"lead": lead_dnc}), 0)

		# Reclaiming an `idle_pool` lead preserves closed historical Work Item & Assignment History
		# while transitioning `CRM Lead.cskh_lifecycle_state` -> `active_care`
		phone_hist = tc.next_phone()
		canon_hist = normalize_vn_phone(phone_hist)
		created_phones.append(canon_hist)
		frappe.set_user(tc.staff_a)
		res_hist = worker_intake_api.add_worker(
			phone=phone_hist,
			full_name="[DỮ LIỆU GIẢ LẬP] Công Nhân Lịch Sử",
			campaign=camp_id,
			acquisition_channel="Zalo KCN",
			request_id=tc.unique_key("pilot-s1-hist1"),
		)
		lead_hist = str(res_hist["lead"])
		wi_hist = str(res_hist["work_item"])
		created_leads.append(lead_hist)
		created_wis.append(wi_hist)

		frappe.set_user("Administrator")
		closed_ts = now_datetime()
		ownership._close_open_interval(wi_hist, closed_ts)
		frappe.db.delete("CSKH Active Claim", {"lead": lead_hist})
		frappe.db.set_value(
			"CSKH Work Item",
			wi_hist,
			{
				"status": "closed",
				"assigned_to": None,
				"owner_at_close": tc.staff_a,
				"closed_at": closed_ts,
				"closed_by": tc.staff_a,
				"completion_reason": "Kết thúc đợt chăm sóc 1",
				"active_lead_lock": None,
			},
			update_modified=False,
		)
		frappe.db.set_value("CRM Lead", lead_hist, "cskh_lifecycle_state", "idle_pool", update_modified=False)
		hist_snapshot_before = frappe.db.get_value(
			"CSKH Work Item",
			wi_hist,
			["status", "owner_at_close", "completion_reason", "cycle_number"],
			as_dict=True,
		)
		hist_assign_before = frappe.db.get_all(
			"CSKH Assignment History",
			filters={"work_item": wi_hist},
			fields=["name", "action", "to_user", "ownership_end"],
		)
		tc.assertEqual(len(hist_assign_before), 1)
		tc.assertIsNotNone(hist_assign_before[0]["ownership_end"])

		frappe.set_user(tc.staff_b)
		reclaim = worker_intake_api.add_worker(
			phone=phone_hist,
			full_name="[DỮ LIỆU GIẢ LẬP] Công Nhân Lịch Sử",
			campaign=camp_id,
			acquisition_channel="Giới thiệu công nhân",
			request_id=tc.unique_key("pilot-s1-reclaim"),
		)
		wi_reclaim = str(reclaim["work_item"])
		created_wis.append(wi_reclaim)
		tc.assertEqual(reclaim["status"], "claimed")
		tc.assertFalse(reclaim["created_lead"])
		tc.assertEqual(reclaim["lead"], lead_hist)
		tc.assertNotEqual(wi_reclaim, wi_hist)
		tc.assertEqual(reclaim["assigned_to"], tc.staff_b)

		frappe.set_user("Administrator")
		tc.assertEqual(frappe.db.get_value("CRM Lead", lead_hist, "cskh_lifecycle_state"), "active_care")
		tc.assertEqual(int(frappe.db.get_value("CSKH Work Item", wi_reclaim, "cycle_number") or 0), 2)
		tc.assertEqual(frappe.db.get_value("CSKH Work Item", wi_reclaim, "previous_work_item"), wi_hist)
		hist_snapshot_after = frappe.db.get_value(
			"CSKH Work Item",
			wi_hist,
			["status", "owner_at_close", "completion_reason", "cycle_number"],
			as_dict=True,
		)
		hist_assign_after = frappe.db.get_all(
			"CSKH Assignment History",
			filters={"work_item": wi_hist},
			fields=["name", "action", "to_user", "ownership_end"],
		)
		tc.assertEqual(hist_snapshot_after, hist_snapshot_before)
		tc.assertEqual(hist_assign_after, hist_assign_before)

		# Bulk paste (`bulk_add_workers`) as `Sales User` persists `cskh_lifecycle_state == 'active_care'`
		phone_bulk = tc.next_phone()
		canon_bulk = normalize_vn_phone(phone_bulk)
		created_phones.append(canon_bulk)
		frappe.set_user(tc.staff_a)
		bulk_res = worker_intake_api.bulk_add_workers(
			lines_text=f"{phone_bulk} | [DỮ LIỆU GIẢ LẬP] Trần Thị Bulk | 1999 | Ca ngày\n{phone_hist} | Trùng B",
			campaign=camp_id,
			acquisition_channel="TikTok KCN",
			request_id=tc.unique_key("pilot-s1-bulk"),
		)
		tc.assertEqual(bulk_res["counts"]["claimed"], 1)
		tc.assertEqual(bulk_res["counts"]["protected_other"], 1)
		wi_bulk = str(bulk_res["results"][0]["work_item"])
		created_wis.append(wi_bulk)
		frappe.set_user("Administrator")
		lead_bulk = str(frappe.db.get_value("CSKH Work Item", wi_bulk, "lead"))
		created_leads.append(lead_bulk)
		lead_bulk_doc = frappe.get_doc("CRM Lead", lead_bulk)
		lead_bulk_doc.validate()
		tc.assertEqual(lead_bulk_doc.cskh_lifecycle_state, "active_care")
	finally:
		frappe.set_user("Administrator")
		if created_wis:
			for child_dt in (
				"CSKH SLA Obligation",
				"CSKH Contact Attempt",
				"CSKH Assignment History",
			):
				if frappe.db.table_exists(child_dt):
					frappe.db.sql(
						f"DELETE FROM `tab{child_dt}` WHERE work_item IN %s",
						(tuple(created_wis),),
					)
			frappe.db.sql("DELETE FROM `tabCSKH Work Item` WHERE name IN %s", (tuple(created_wis),))
		if created_leads:
			for lead_child_dt in ("CSKH Active Claim", "CSKH Worker Phone", "CSKH Work Item"):
				if frappe.db.table_exists(lead_child_dt):
					frappe.db.sql(
						f"DELETE FROM `tab{lead_child_dt}` WHERE lead IN %s",
						(tuple(created_leads),),
					)
			frappe.db.sql(
				"DELETE FROM `tabToDo` WHERE reference_type = 'CRM Lead' AND reference_name IN %s",
				(tuple(created_leads),),
			)
			frappe.db.sql(
				"DELETE FROM `tabDocShare` WHERE share_doctype = 'CRM Lead' AND share_name IN %s",
				(tuple(created_leads),),
			)
			frappe.db.sql(
				"DELETE FROM `tabCSKH Identity Index` WHERE canonical_lead IN %s",
				(tuple(created_leads),),
			)
			frappe.db.sql("DELETE FROM `tabCRM Lead` WHERE name IN %s", (tuple(created_leads),))
		if created_phones and frappe.db.table_exists("CSKH Identity Index"):
			frappe.db.sql(
				"DELETE FROM `tabCSKH Identity Index` WHERE normalized_phone IN %s",
				(tuple(created_phones),),
			)
		if created_camps:
			if frappe.db.table_exists("CSKH Dirty Scope"):
				frappe.db.sql(
					"DELETE FROM `tabCSKH Dirty Scope` WHERE campaign IN %s",
					(tuple(created_camps),),
				)
			frappe.db.sql("DELETE FROM `tabCSKH Campaign` WHERE name IN %s", (tuple(created_camps),))
		frappe.db.commit()
		runtime_cache.clear_all_local_caches()


class TestWorkerCareOverview(P2TestCase):
	def test_current_staff_and_team_counts_cannot_include_foreign_assignments(self):
		with mock.patch.object(worker_overview, "is_p3_sla_enabled", return_value=False):
			before_own = worker_overview.get_overview(self.staff_a)["workload"]["active"]
			before_team = worker_overview.get_overview(self.leader_a)["workload"]["active"]
			campaign_a = self.make_campaign(team_scope=self.team_a)
			campaign_b = self.make_campaign(team_scope=self.team_b)
			self.make_assigned_work_item(campaign_a, self.staff_a)
			self.make_assigned_work_item(campaign_a, self.staff_b)
			self.make_assigned_work_item(campaign_b, self.staff_c)
			self.assertEqual(worker_overview.get_overview(self.staff_a)["workload"]["active"], before_own + 1)
			self.assertEqual(
				worker_overview.get_overview(self.leader_a)["workload"]["active"], before_team + 2
			)

	def test_bod_only_receives_aggregates_without_contact_or_assignment_identifiers(self):
		campaign = self.make_campaign(team_scope=self.team_a)
		work_item, lead = self.make_assigned_work_item(campaign, self.staff_a)
		phone = frappe.db.get_value("CRM Lead", lead, "mobile_no")
		frappe.set_user(self.bod_user)
		with mock.patch.object(worker_overview, "is_p3_sla_enabled", return_value=False):
			payload = overview_api.get_overview()
		self.assertEqual(payload["scope"], "all")
		self.assertIsNone(payload["sla"])
		serialized = json.dumps(payload)
		for value in (work_item, lead, phone, self.staff_a, campaign):
			self.assertNotIn(value, serialized)
		self.assertEqual(payload["definitions"]["coverage_denominator"], payload["workload"]["active"])
		self.assertEqual(payload["definitions"]["contact_records_unit"], "distinct_active_worker_leads")
		self.assertEqual(
			set(payload["bottlenecks"].keys()),
			{"on_hold", "active_assignees", "assignees_with_unattempted", "assignees_with_overdue"},
		)
		for forbidden_sales_or_hiring_key in (
			"revenue",
			"deal_value",
			"forecast",
			"hired",
			"placed",
			"d7",
			"d30",
			"converted",
		):
			self.assertNotIn(forbidden_sales_or_hiring_key, payload)
			self.assertNotIn(forbidden_sales_or_hiring_key, payload["workload"])

	def test_guest_is_rejected_and_api_does_not_accept_scope_override(self):
		frappe.set_user("Guest")
		with self.assertRaises(Forbidden):
			overview_api.get_overview()
		with self.assertRaises(TypeError):
			overview_api.get_overview(actor=self.staff_a)

	def test_full_dataset_counts_exceed_pagination_and_separate_distinct_workers_from_work_items(self):
		"""Verify >55 items are never truncated at 20/50 and multi-campaign leads count once in contact_records."""
		with mock.patch.object(worker_overview, "is_p3_sla_enabled", return_value=False):
			base = worker_overview.get_overview(self.staff_a)["workload"]
			camp_1 = self.make_campaign(team_scope=self.team_a)
			camp_2 = self.make_campaign(team_scope=self.team_a)

			first_wis = []
			leads = []
			for _ in range(55):
				wi_id, lead_id = self.make_assigned_work_item(camp_1, self.staff_a)
				first_wis.append(wi_id)
				leads.append(lead_id)

			# Simulate pre-v6 multi-campaign active rows (`active_lead_lock` NULL on historical row)
			self.make_rule(camp_2, self.staff_a, weight=50, team=self.team_a)
			for wi_orig, shared_lead in zip(first_wis[:4], leads[:4], strict=True):
				if frappe.db.has_column("CSKH Work Item", "active_lead_lock"):
					frappe.db.set_value(
						"CSKH Work Item", wi_orig, "active_lead_lock", None, update_modified=False
					)
				wi_dup = frappe.get_doc(
					{
						"doctype": "CSKH Work Item",
						"campaign": camp_2,
						"lead": shared_lead,
						"status": "assigned",
						"assigned_to": self.staff_a,
						"assigned_at": now_datetime(),
					}
				).insert(ignore_permissions=True)
				self.assertTrue(wi_dup.name)

			after = worker_overview.get_overview(self.staff_a)["workload"]
			self.assertEqual(after["active"] - base["active"], 59)
			self.assertEqual(after["contact_records"] - base["contact_records"], 55)
			self.assertGreater(after["active"], after["contact_records"])

	def test_reassign_dnc_completed_callbacks_converted_lead_and_timezone_boundaries(self):
		"""Reconcile ownership transfer, cross-campaign DNC, Done/Cancelled callbacks, converted flag & TZ."""
		with mock.patch.object(worker_overview, "is_p3_sla_enabled", return_value=False):
			camp_1 = self.make_campaign(team_scope=self.team_a)
			camp_2 = self.make_campaign(team_scope=self.team_a)
			self.make_rule(camp_1, self.staff_b, weight=50, team=self.team_a)

			before_a = worker_overview.get_overview(self.staff_a)
			before_b = worker_overview.get_overview(self.staff_b)
			before_leader = worker_overview.get_overview(self.leader_a)

			wi_1, lead_1 = self.make_assigned_work_item(camp_1, self.staff_a)
			wi_2, lead_2 = self.make_assigned_work_item(camp_1, self.staff_a)

			# Mark lead_1 converted=1 in CRM Lead: must never create hiring/placement counts
			if frappe.db.has_column("CRM Lead", "converted"):
				frappe.db.set_value("CRM Lead", lead_1, "converted", 1, update_modified=False)

			# Simulate pre-v6 second work item on lead_2 in camp_2 and mark lead_2 DNC -> DNC increments by 1 (not 2)
			if frappe.db.has_column("CSKH Work Item", "active_lead_lock"):
				frappe.db.set_value("CSKH Work Item", wi_2, "active_lead_lock", None, update_modified=False)
			frappe.get_doc(
				{
					"doctype": "CSKH Work Item",
					"campaign": camp_2,
					"lead": lead_2,
					"status": "assigned",
					"assigned_to": self.staff_a,
					"assigned_at": now_datetime(),
				}
			).insert(ignore_permissions=True)
			frappe.db.set_value(
				"CRM Lead",
				lead_2,
				{"cskh_do_not_contact": 1, "cskh_dnc_reason": "Người lao động yêu cầu ngừng liên hệ"},
				update_modified=False,
			)
			dnc_after = worker_overview.get_overview(self.staff_a)["do_not_contact"]
			self.assertEqual(dnc_after - (before_a["do_not_contact"] or 0), 1)

			# Record attempt with open callback on wi_1, then verify Done/Cancelled tasks are excluded
			due_future = str(add_to_date(now_datetime(), hours=2))
			frappe.set_user(self.staff_a)
			att = workflow_api.record_attempt(
				work_item=wi_1,
				channel="phone_call",
				outcome_code="no_answer",
				note="Chưa bắt máy lần 1",
				followup_due_at=due_future,
				followup_title="Hẹn gọi lại",
				idempotency_key=self.unique_key("ov-att"),
			)
			task_id = att["callback_task"]
			self.assertTrue(task_id)

			mid_a = worker_overview.get_overview(self.staff_a)
			self.assertEqual(mid_a["callbacks"]["open"] - before_a["callbacks"]["open"], 1)

			# Mark callback Done -> excluded from open/today/overdue
			frappe.set_user("Administrator")
			frappe.db.set_value("CRM Task", task_id, "status", "Done", update_modified=False)
			done_a = worker_overview.get_overview(self.staff_a)
			self.assertEqual(done_a["callbacks"]["open"], before_a["callbacks"]["open"])

			# Restore open callback at 2026-11-26 23:30:00 Asia/Ho_Chi_Minh (= 2026-11-27 01:30 Asia/Tokyo)
			frappe.db.set_value(
				"CRM Task",
				task_id,
				{"status": "Todo", "due_date": "2026-11-26 23:30:00"},
				update_modified=False,
			)
			fixed_now = datetime(2026, 11, 26, 10, 0, 0)
			with (
				mock.patch.object(worker_overview, "now_datetime", return_value=fixed_now),
				mock.patch.object(
					runtime_cache, "get_cached_system_timezone", return_value="Asia/Ho_Chi_Minh"
				),
			):
				frappe.db.set_value(
					"User", self.staff_a, "time_zone", "Asia/Ho_Chi_Minh", update_modified=False
				)
				runtime_cache.clear_all_local_caches()
				ict_ov = worker_overview.get_overview(self.staff_a)

				frappe.db.set_value("User", self.staff_a, "time_zone", "Asia/Tokyo", update_modified=False)
				runtime_cache.clear_all_local_caches()
				tokyo_ov = worker_overview.get_overview(self.staff_a)

			frappe.db.set_value("User", self.staff_a, "time_zone", "", update_modified=False)
			runtime_cache.clear_all_local_caches()
			self.assertEqual(ict_ov["callbacks"]["today"] - tokyo_ov["callbacks"]["today"], 1)

			# Reassign wi_1 from staff_a to staff_b -> staff_a drops by 1, staff_b rises by 1, leader_a unchanged
			frappe.set_user(self.admin_user)
			ownership_api.reassign(
				work_item=wi_1,
				expected_owner=self.staff_a,
				target_user=self.staff_b,
				reason="Điều phối tải nhóm A",
				request_id=self.unique_key("ov-reassign"),
			)
			post_a = worker_overview.get_overview(self.staff_a)
			post_b = worker_overview.get_overview(self.staff_b)
			post_leader = worker_overview.get_overview(self.leader_a)
			self.assertEqual(post_a["workload"]["active"] - before_a["workload"]["active"], 2)
			self.assertEqual(post_b["workload"]["active"] - before_b["workload"]["active"], 1)
			self.assertEqual(post_leader["workload"]["active"] - before_leader["workload"]["active"], 3)

	def test_real_mariadb_sla_obligations_dnc_auto_close_and_cross_tz_followups(self):
		"""Verify live MariaDB SLA SQL, DNC auto-close via record_attempt, and cross-TZ today callbacks."""
		from crm_cskh.p3_models import authorized_sla_write
		from crm_cskh.services import followup as followup_svc

		camp = self.make_campaign(team_scope=self.team_a)
		self.make_rule(camp, self.staff_b, weight=50, team=self.team_a)

		with mock.patch.object(worker_overview, "is_p3_sla_enabled", return_value=True):
			wi_sla_open, lead_sla_open = self.make_assigned_work_item(camp, self.staff_a)
			wi_sla_over, lead_sla_over = self.make_assigned_work_item(camp, self.staff_a)
			wi_dnc, lead_dnc = self.make_assigned_work_item(camp, self.staff_a)

			base_a = worker_overview.get_overview(self.staff_a)
			base_sla = base_a["sla"] or {"pending": 0, "overdue": 0}
			base_dnc = int(base_a["do_not_contact"] or 0)

			now_ts = now_datetime()
			past_due = add_to_date(now_ts, hours=-3)
			future_due = add_to_date(now_ts, hours=4)

			with authorized_sla_write():
				# 1. Valid open obligation (pending +1, overdue +0)
				frappe.get_doc(
					{
						"doctype": "CSKH SLA Obligation",
						"obligation_type": "FIRST_ATTEMPT",
						"work_item": wi_sla_open,
						"lead": lead_sla_open,
						"campaign": camp,
						"owner_user": self.staff_a,
						"attribution_status": "authoritative",
						"status": "open",
						"started_at": add_to_date(now_ts, hours=-1),
						"original_due_at": future_due,
						"effective_due_at": future_due,
						"idempotency_key": self.unique_key("ov-sla-open"),
					}
				).insert(ignore_permissions=True)

				# 2. Breached open obligation (pending +1, overdue +1)
				frappe.get_doc(
					{
						"doctype": "CSKH SLA Obligation",
						"obligation_type": "FIRST_ATTEMPT",
						"work_item": wi_sla_over,
						"lead": lead_sla_over,
						"campaign": camp,
						"owner_user": self.staff_a,
						"attribution_status": "authoritative",
						"status": "breached_open",
						"started_at": add_to_date(now_ts, hours=-5),
						"original_due_at": past_due,
						"effective_due_at": past_due,
						"breached_at": past_due,
						"idempotency_key": self.unique_key("ov-sla-over"),
					}
				).insert(ignore_permissions=True)

				# 3. Paused, informational_only, and mismatched-owner obligations MUST be excluded
				for idx, extra_flags in enumerate(
					(
						{"is_paused": 1, "owner_user": self.staff_a},
						{"informational_only": 1, "owner_user": self.staff_a},
						{"owner_user": self.staff_b},
					)
				):
					frappe.get_doc(
						{
							"doctype": "CSKH SLA Obligation",
							"obligation_type": "FIRST_CONNECTED",
							"work_item": wi_sla_open,
							"lead": lead_sla_open,
							"campaign": camp,
							"attribution_status": "authoritative",
							"status": "open",
							"started_at": add_to_date(now_ts, hours=-2),
							"original_due_at": past_due,
							"effective_due_at": past_due,
							"idempotency_key": self.unique_key(f"ov-sla-excl-{idx}"),
							**extra_flags,
						}
					).insert(ignore_permissions=True)

			after_sla_a = worker_overview.get_overview(self.staff_a)
			self.assertEqual(after_sla_a["sla"]["pending"] - base_sla["pending"], 2)
			self.assertEqual(after_sla_a["sla"]["overdue"] - base_sla["overdue"], 1)

			# 4. Real DNC via workflow.record_attempt auto-closes wi_dnc (assigned_to=None, owner_at_close=staff_a)
			#    and still increments staff_a's readable DNC count via owner_at_close.
			frappe.set_user(self.staff_a)
			workflow_api.record_attempt(
				work_item=wi_dnc,
				channel="phone_call",
				outcome_code="do_not_contact",
				note="Người lao động yêu cầu ngừng liên hệ thực tế",
				completion_reason="Người lao động từ chối liên hệ và yêu cầu DNC",
				idempotency_key=self.unique_key("ov-dnc-att"),
			)
			wi_dnc_row = frappe.db.get_value(
				"CSKH Work Item",
				wi_dnc,
				["status", "assigned_to", "owner_at_close"],
				as_dict=True,
			)
			self.assertEqual(wi_dnc_row["status"], "closed")
			self.assertFalse(wi_dnc_row["assigned_to"])
			self.assertEqual(wi_dnc_row["owner_at_close"], self.staff_a)
			self.assertEqual(int(frappe.db.get_value("CRM Lead", lead_dnc, "cskh_do_not_contact") or 0), 1)

			after_dnc_a = worker_overview.get_overview(self.staff_a)
			self.assertEqual(int(after_dnc_a["do_not_contact"] or 0) - base_dnc, 1)

			# 5. Cross-timezone parity between worker_overview callbacks.today and followup.list_followups(bucket='today')
			att_cb = workflow_api.record_attempt(
				work_item=wi_sla_open,
				channel="phone_call",
				outcome_code="no_answer",
				note="Hẹn cuối ngày",
				followup_due_at=str(add_to_date(now_ts, hours=2)),
				followup_title="Gọi lại tối nay",
				idempotency_key=self.unique_key("ov-tz-parity"),
			)
			frappe.set_user("Administrator")
			frappe.db.set_value(
				"CRM Task",
				att_cb["callback_task"],
				{"status": "Todo", "due_date": "2026-11-26 23:30:00"},
				update_modified=False,
			)
			fixed_now = datetime(2026, 11, 26, 10, 0, 0)
			try:
				with (
					mock.patch.object(worker_overview, "now_datetime", return_value=fixed_now),
					mock.patch.object(followup_svc, "now_datetime", return_value=fixed_now),
					mock.patch.object(
						runtime_cache, "get_cached_system_timezone", return_value="Asia/Ho_Chi_Minh"
					),
				):
					for tz_name in ("Asia/Ho_Chi_Minh", "Asia/Tokyo"):
						frappe.db.set_value("User", self.staff_a, "time_zone", tz_name, update_modified=False)
						runtime_cache.clear_all_local_caches()
						ov = worker_overview.get_overview(self.staff_a)
						fu = followup_svc.list_followups(
							status="open", bucket="today", page=1, page_size=50, actor=self.staff_a
						)
						self.assertEqual(ov["callbacks"]["today"], fu["total"], tz_name)
			finally:
				frappe.db.set_value(
					"CRM Task", att_cb["callback_task"], "status", "Done", update_modified=False
				)
				frappe.db.set_value("User", self.staff_a, "time_zone", "", update_modified=False)
				runtime_cache.clear_all_local_caches()

	def test_f_pilot_s1_01_sales_user_add_worker_orm_validates_active_care_lifecycle(self):
		"""F-PILOT-S1-01: Sales User add_worker persists valid `active_care` lifecycle via live MariaDB ORM."""
		assert_f_pilot_s1_01_worker_intake_orm_regression(self)

	def test_r4_cskh_referrer_desk_and_rest_denies_bod_and_allows_operational_roles(self):
		"""R4: Real Frappe Desk/REST checks on `CSKH Referrer` deny pure BOD and preserve operational reads."""
		from frappe import client as frappe_client
		from frappe.desk.form.load import getdoc
		from werkzeug.test import EnvironBuilder
		from werkzeug.wrappers import Request

		from crm_cskh.api import guarded_crm, guarded_reporting
		from crm_cskh.v6_models import authorized_v6_write

		frappe.set_user("Administrator")
		ref_code = self.unique_key("REF-R4").upper()[:32]
		ref_full_name = "[DỮ LIỆU GIẢ LẬP] CTV R4 Kiểm Thử"
		ref_phone = "0918777666"
		with authorized_v6_write():
			ref_doc = frappe.get_doc(
				{
					"doctype": "CSKH Referrer",
					"referrer_code": ref_code,
					"full_name": ref_full_name,
					"phone": ref_phone,
					"normalized_phone": normalize_vn_phone(ref_phone),
					"status": "Active",
				}
			).insert(ignore_permissions=True)
		frappe.db.commit()
		ref_name = str(ref_doc.name)

		def _call_reportview_for_referrer():
			prev_req = getattr(frappe.local, "request", None)
			prev_fd = dict(getattr(frappe.local, "form_dict", None) or {})
			payload = {
				"doctype": "CSKH Referrer",
				"fields": ["name", "referrer_code", "full_name", "phone"],
				"filters": [["CSKH Referrer", "name", "=", ref_name]],
			}
			builder = EnvironBuilder(
				method="POST",
				path="/api/method/frappe.desk.reportview.get_list",
				data=json.dumps(payload),
				content_type="application/json",
			)
			frappe.local.request = Request(builder.get_environ())
			frappe.local.form_dict = frappe._dict(payload)
			try:
				return guarded_reporting.reportview_get_list()
			finally:
				frappe.local.request = prev_req
				frappe.local.form_dict = frappe._dict(prev_fd)

		try:
			# Pure BOD account verification: must have `CSKH BOD Viewer` without `CSKH CRM Admin` / `System Manager`
			bod_roles = set(frappe.get_roles(self.bod_user))
			self.assertIn("CSKH BOD Viewer", bod_roles)
			self.assertNotIn("CSKH CRM Admin", bod_roles)
			self.assertNotIn("System Manager", bod_roles)

			# 1. Pure BOD is strictly denied across DocType/doc permissions, REST/client, reportview & Desk getdoc
			frappe.set_user(self.bod_user)
			self.assertFalse(frappe.has_permission("CSKH Referrer", "read", user=self.bod_user))
			self.assertFalse(frappe.has_permission("CSKH Referrer", "read", doc=ref_name, user=self.bod_user))
			with self.assertRaises(frappe.PermissionError):
				frappe.get_list("CSKH Referrer", filters={"name": ref_name}, fields=["name", "full_name"])
			with self.assertRaises(frappe.PermissionError):
				frappe_client.get_list(
					"CSKH Referrer", filters={"name": ref_name}, fields=["name", "full_name"]
				)
			with self.assertRaises(frappe.PermissionError):
				frappe_client.get("CSKH Referrer", name=ref_name)
			with self.assertRaises(frappe.PermissionError):
				guarded_crm.client_get_value(
					"CSKH Referrer",
					fieldname=["name", "full_name", "phone"],
					filters={"name": ref_name},
				)
			with self.assertRaises(frappe.PermissionError):
				_call_reportview_for_referrer()
			frappe.response["docs"] = []
			with self.assertRaises(frappe.PermissionError):
				getdoc("CSKH Referrer", ref_name)
			self.assertEqual(frappe.response.get("docs"), [])

			# 2. Authorized operational roles (`CSKH CRM Admin`, `Sales Manager`, `Sales User`) retain Desk/REST reads
			for allowed_actor in (self.admin_user, self.leader_a, self.staff_a):
				frappe.set_user(allowed_actor)
				self.assertTrue(frappe.has_permission("CSKH Referrer", "read", user=allowed_actor))
				self.assertTrue(
					frappe.has_permission("CSKH Referrer", "read", doc=ref_name, user=allowed_actor)
				)
				self.assertFalse(
					frappe.has_permission("CSKH Referrer", "write", doc=ref_name, user=allowed_actor)
				)
				listed = frappe.get_list("CSKH Referrer", filters={"name": ref_name}, pluck="name")
				self.assertIn(ref_name, listed)
				cli_listed = frappe_client.get_list(
					"CSKH Referrer", filters={"name": ref_name}, fields=["name", "full_name"]
				)
				self.assertEqual(len(cli_listed), 1)
				self.assertEqual(cli_listed[0]["name"], ref_name)
				cli_doc = frappe_client.get("CSKH Referrer", name=ref_name)
				self.assertEqual(cli_doc["full_name"], ref_full_name)
				rv_rows = _call_reportview_for_referrer()
				self.assertTrue(rv_rows)
				frappe.response["docs"] = []
				getdoc("CSKH Referrer", ref_name)
				loaded = frappe.response.get("docs") or []
				self.assertEqual(len(loaded), 1)
				self.assertEqual(loaded[0].get("name"), ref_name)
		finally:
			frappe.set_user("Administrator")
			frappe.response["docs"] = []
			frappe.db.delete("CSKH Referrer", {"name": ref_name})
			frappe.db.commit()
