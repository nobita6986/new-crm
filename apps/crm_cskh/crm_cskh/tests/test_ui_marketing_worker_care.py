"""Comprehensive verification tests for CRM Marketing & Worker Care UI (`T1A` + `T1B`).

Covers:
1. End-to-end phone-driven worker care lifecycle (`NT01`-`NT17`, `NT22`):
   - Phone normalization (`0912345678`, `0912 345 678`, `84912345678`, `+84912345678`), invalid phone block,
     duplicate protection (`protected_other` leaks 0 PII), and cycle history (`#1`, `#2`) + `original_source` vs. `cycle_source`.
   - Recording a contact attempt increments `attempt_count` (and `connected_attempt_count` only when connected),
     whereas lifecycle steps (`schedule_callback`, `schedule_interview`, `record_interview_result`,
     `schedule_joining`, `record_actual_start`, `confirm_workdays`, `record_resignation`) never increment `attempt_count`.
   - Rescheduling an interview logs history without double-counting `interviews_scheduled`.
   - Joining appointment (`schedule_joining`) counts as expected joining and never counts as actual placement (`placements_actual`).
   - Actual start date rejects future dates (`actual_start_date > today`) and stamps `owner_at_placement`.
   - Strict `> 7 days` (`Trên 7 ngày` = `>= 8` confirmed actual workdays with evidence) rule:
     * Calendar days elapsed do not auto-confirm workdays (`NT12`).
     * `confirmed_workdays = 7` does NOT achieve `> 7 days` (`NT13`: `over_7_days_achieved = False`).
     * `confirmed_workdays = 8` with valid source + evidence achieves `> 7 days` (`NT14`: `over_7_days_achieved = True`).
     * Lowering `confirmed_workdays` requires `decrease_reason`.
     * Subsequent resignation after achieving `>= 8` workdays preserves `> 7 days` achievement (`NT15`: `left_after_over_7d`).
     * Reopening a new care cycle or switching factory closes the old cycle and starts the new cycle with `confirmed_workdays = 0` (`NT16`, `NT17`).
     * DNC blocks staff reopen and allows Admin override with reason (`NT22`).
2. Per-CSKH-staff 13-metric overview table, 7 filters, period vs. stock separation, and constituent drill-down (`NT18`-`NT21`):
   - All 13 per-staff metrics match `list_constituent_records` drill-down totals under identical filters.
   - `current_stock` vs. `in_period` vs. `cohort_retention` (`A + B + C + D = N`) are separated.
   - `CSKH BOD Viewer` enforces `0 PII` (`allow_pii = False`) on drill-down records (`NT21`).
3. Static UI templates, JS client adapters, filter persistence (`return_to` + `sessionStorage`), and Vietnamese translations (`vi.csv`).
"""

from __future__ import annotations

import csv
import os
import sys
import types
import unittest
from datetime import datetime
from unittest import mock

_APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _APP_ROOT not in sys.path:
	sys.path.insert(0, _APP_ROOT)

from crm_cskh.tests.test_kcn_worker_care_7days import (
	_ensure_frappe_stub_if_missing,
	_InMemoryFrappeEnv,
)

_ensure_frappe_stub_if_missing()

import frappe

from crm_cskh.api import worker_marketing_ui as mkt_api
from crm_cskh.services import (
	ownership,
	runtime_cache,
	worker_intake,
	worker_lifecycle,
	worker_marketing_ui,
)
from crm_cskh.services.errors import (
	DoNotContact,
	InvalidPhoneError,
	InvalidRequest,
)


class TestMarketingWorkerCareUIAndLifecycle(unittest.TestCase):
	"""End-to-end verification of Requirements 1-4 and NT01-NT22."""

	def setUp(self) -> None:
		self.env = _InMemoryFrappeEnv()
		self.env.columns["CRM Lead"].add("cskh_dnc_reason")
		self.env.columns["CSKH Work Item"].add("next_action_due")
		self.env.columns["CSKH Contact Attempt"] = {
			"name",
			"work_item",
			"lead",
			"campaign",
			"performed_by",
			"owner_at_attempt",
			"occurred_at",
			"recorded_at",
			"channel",
			"outcome_code",
			"outcome_label_snapshot",
			"connected_snapshot",
			"contact_attempt_snapshot",
			"verification_status",
			"note",
			"creation",
		}
		worker_marketing_ui.reset_in_memory_marketing_meta_for_test()

		fake_db = types.SimpleNamespace(
			table_exists=lambda dt: dt in self.env.tables,
			has_column=self.env.has_column,
			exists=self.env.exists,
			get_value=self.env.get_value,
			get_all=self.env.get_list,
			set_value=self.env.set_value,
			delete=self.env.delete,
			savepoint=lambda name: name,
			rollback=lambda **_kw: None,
			commit=lambda: None,
			sql=lambda *_a, **_kw: [],
		)

		self.patchers = [
			mock.patch.object(frappe, "db", fake_db, create=True),
			mock.patch.object(
				frappe,
				"session",
				frappe._dict(user="Administrator", sid="sid-test"),
				create=True,
			),
			mock.patch.object(frappe, "conf", frappe._dict(), create=True),
			mock.patch.object(frappe, "get_list", self.env.get_list, create=True),
			mock.patch.object(
				frappe,
				"get_doc",
				lambda arg1, arg2=None: (
					self.env.make_doc(arg1) if isinstance(arg1, dict) else self.env.tables[arg1][arg2]
				),
				create=True,
			),
			mock.patch.object(
				frappe,
				"get_roles",
				lambda user=None: list(self.env.roles_by_user.get(user or "Guest", set())),
				create=True,
			),
			mock.patch.object(
				runtime_cache,
				"get_roles_set",
				lambda user=None: set(self.env.roles_by_user.get(user or "Guest", set())),
			),
			mock.patch.object(runtime_cache, "bump_cache_domain", lambda *_a, **_kw: None),
			mock.patch.object(runtime_cache, "get_cached_system_timezone", lambda: "Asia/Ho_Chi_Minh"),
			mock.patch.object(worker_intake, "now_datetime", lambda: self.env.now),
			mock.patch.object(worker_lifecycle, "now_datetime", lambda: self.env.now),
			mock.patch.object(worker_marketing_ui, "now_datetime", lambda: self.env.now),
			mock.patch.object(
				worker_marketing_ui,
				"getdate",
				lambda v=None: (
					v.date()
					if isinstance(v, datetime)
					else v
					if hasattr(v, "year")
					else datetime.fromisoformat(str(v)[:10]).date()
					if v
					else self.env.now.date()
				),
			),
			mock.patch.object(
				ownership,
				"_sync_lead_owner",
				lambda lead, user: self.env.set_value("CRM Lead", lead, "lead_owner", user),
			),
			mock.patch.object(ownership, "_cancel_stale_lead_todos", lambda *_a, **_kw: None),
			mock.patch.object(ownership, "_todo_for", lambda *_a, **_kw: "TODO-1"),
			mock.patch.object(
				ownership,
				"_create_todo",
				lambda lead, user, desc: self.env.make_doc(
					{"doctype": "ToDo", "reference_name": lead, "allocated_to": user, "description": desc}
				).insert(),
			),
			mock.patch.object(ownership, "_sync_docshares", lambda *_a, **_kw: None),
			mock.patch.object(ownership, "_assert_final_owner", lambda *_a, **_kw: None),
			mock.patch.object(ownership, "_close_open_interval", lambda *_a, **_kw: None),
			mock.patch.object(
				ownership,
				"_find_history_event",
				lambda ev_id: self.env.get_value("CSKH Assignment History", {"event_id": ev_id}, "name"),
			),
			mock.patch.object(
				ownership,
				"_insert_history",
				lambda payload: self.env.make_doc(payload).insert(),
			),
			mock.patch.object(
				worker_lifecycle.contact_attempt,
				"record_attempt",
				self._fake_record_attempt,
			),
		]
		for p in self.patchers:
			p.start()

	def tearDown(self) -> None:
		for p in reversed(self.patchers):
			p.stop()
		worker_marketing_ui.reset_in_memory_marketing_meta_for_test()

	def _fake_record_attempt(
		self,
		*,
		work_item: str,
		channel: str,
		outcome_code: str,
		note: str | None = None,
		close_work_item: bool = False,
		completion_reason: str | None = None,
		actor: str | None = None,
		occurred_at=None,
		**_kwargs,
	) -> dict:
		wi = self.env.tables["CSKH Work Item"][work_item]
		non_connected_codes = {
			"no_answer",
			"busy",
			"unreachable",
			"message_sent_no_reply",
			"wrong_number",
		}
		is_conn = 0 if outcome_code in non_connected_codes else 1
		att = self.env.make_doc(
			{
				"doctype": "CSKH Contact Attempt",
				"work_item": work_item,
				"lead": wi.get("lead"),
				"campaign": wi.get("campaign"),
				"channel": channel,
				"outcome_code": outcome_code,
				"outcome_label_snapshot": outcome_code,
				"connected_snapshot": is_conn,
				"contact_attempt_snapshot": 1,
				"verification_status": "self_reported",
				"note": note or "",
				"performed_by": actor,
				"owner_at_attempt": wi.get("assigned_to") or actor,
				"occurred_at": occurred_at or self.env.now,
			}
		).insert()
		wi["attempt_count"] = int(wi.get("attempt_count") or 0) + 1
		if is_conn:
			wi["connected_attempt_count"] = int(wi.get("connected_attempt_count") or 0) + 1
		wi["revision"] = int(wi.get("revision") or 1) + 1
		wi["last_outcome_code"] = outcome_code
		wi["last_outcome_label"] = outcome_code
		wi["status"] = "in_progress"
		worker_lifecycle.sync_stage_after_attempt_in_tx(
			work_item=work_item,
			outcome_code=outcome_code,
			should_close=bool(close_work_item),
			now_dt=self.env.now,
		)
		return {
			"status": "recorded",
			"idempotent_replay": False,
			"attempt_id": att.name,
			"work_item": work_item,
			"work_item_status": wi["status"],
			"revision": wi["revision"],
			"attempt_count": wi["attempt_count"],
			"connected_attempt_count": wi.get("connected_attempt_count", 0),
		}

	def test_nt01_to_nt05_phone_lookup_normalization_and_0pii_protection(self) -> None:
		"""NT01-NT05: Phone normalization, invalid phone rejection, and 0-PII duplicate protection."""
		for bad_phone in ("091234", "1234567890", "091234567890", "abc0912345"):
			with self.assertRaises(InvalidPhoneError):
				worker_marketing_ui.lookup_worker_by_phone(bad_phone, actor="mkt.a@kcn.vn")

		# Lookup new phone returns status='available'
		res_new = worker_marketing_ui.lookup_worker_by_phone("0912 345 678", actor="mkt.a@kcn.vn")
		self.assertTrue(res_new["valid"])
		self.assertFalse(res_new["found"])
		self.assertEqual(res_new["status"], "available")
		self.assertEqual(res_new["national_phone"], "0912345678")

		# Staff A creates self-sourced worker record
		intake = worker_intake.add_self_sourced_worker(
			phone="+84 912-345-678",
			full_name="Nguyễn Văn Công Nhân",
			acquisition_channel="Facebook Ads",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
			request_id="req-nt01",
			actor="mkt.a@kcn.vn",
		)
		wi_1 = intake["work_item"]
		lead_1 = intake["lead"]

		# Update cycle info with CTV referrer & desired job
		worker_marketing_ui.execute_lifecycle_action(
			work_item=wi_1,
			action_type="update_cycle_info",
			cycle_source="Facebook Ads",
			referrer="CTV Minh",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
			target_position="Lắp ráp điện tử",
			next_action_text="Gọi lại chốt lịch phỏng vấn",
			next_action_due="2026-11-28 18:00:00",
			actor="mkt.a@kcn.vn",
		)

		# Lookup by all 4 VN phone formats as owner returns the same worker & cycle #1
		for fmt in ("0912345678", "0912 345 678", "84912345678", "+84912345678"):
			own_lookup = worker_marketing_ui.lookup_worker_by_phone(fmt, actor="mkt.a@kcn.vn")
			self.assertTrue(own_lookup["found"])
			self.assertEqual(own_lookup["status"], "owned_by_me")
			self.assertEqual(own_lookup["work_item"], wi_1)
			self.assertEqual(own_lookup["worker"]["lead"], lead_1)
			self.assertEqual(own_lookup["current_cycle"]["cycle_number"], 1)
			self.assertEqual(own_lookup["current_cycle"]["referrer"], "CTV Minh")

		# Lookup by another staff (`mkt.b@kcn.vn`) returns `protected_other` with 0 PII
		other_lookup = worker_marketing_ui.lookup_worker_by_phone("0912345678", actor="mkt.b@kcn.vn")
		self.assertTrue(other_lookup["found"])
		self.assertEqual(other_lookup["status"], "protected_other")
		self.assertFalse(other_lookup["can_claim"])
		self.assertIsNone(other_lookup["worker"])
		self.assertIsNone(other_lookup["current_cycle"])
		self.assertEqual(other_lookup["cycle_history"], [])
		dumped = str(other_lookup)
		self.assertNotIn("Nguyễn Văn Công Nhân", dumped)
		self.assertNotIn("mkt.a@kcn.vn", dumped)

	def test_nt06_to_nt17_end_to_end_phone_flow_and_strict_over_7_days_rule(self) -> None:
		"""NT06-NT17 & NT22: End-to-end phone flow, strict >= 8 confirmed workdays rule, resignation, and re-care cycle."""
		self.env.now = datetime(2026, 11, 15, 9, 0, 0)

		# 1. Create worker record via phone intake and record 1 connected contact attempt + 1 non-connected contact attempt
		created = worker_intake.add_self_sourced_worker(
			phone="0988777666",
			full_name="Trần Thị Lao Động",
			acquisition_channel="Zalo OA",
			target_factory="Foxconn Bắc Giang",
			target_industrial_zone="KCN Quang Châu",
			request_id="req-nt06",
			actor="mkt.a@kcn.vn",
		)
		wi_name = created["work_item"]
		lead_name = created["lead"]

		# Record 1st attempt (connected) and 2nd attempt (NOT connected 'no_answer') -> attempt_count=2, connected_attempt_count=1 (NT06, NT07)
		self._fake_record_attempt(
			work_item=wi_name,
			channel="phone_call",
			outcome_code="Connected",
			note="NLĐ quan tâm vị trí kiểm tra ngoại quan",
			actor="mkt.a@kcn.vn",
		)
		self._fake_record_attempt(
			work_item=wi_name,
			channel="phone_call",
			outcome_code="no_answer",
			note="Gọi lần 2 không nghe máy",
			actor="mkt.a@kcn.vn",
		)
		wi_row = self.env.tables["CSKH Work Item"][wi_name]
		self.assertEqual(wi_row["attempt_count"], 2)
		self.assertEqual(wi_row["connected_attempt_count"], 1)

		# 2. Schedule callback, schedule interview, reschedule interview, record interview result, schedule joining
		# None of these lifecycle actions may inflate `attempt_count`!
		worker_marketing_ui.execute_lifecycle_action(
			work_item=wi_name,
			action_type="schedule_callback",
			next_action_due="2026-11-16 10:00:00",
			next_action_text="Gọi chốt lịch phỏng vấn",
			actor="mkt.a@kcn.vn",
		)
		worker_marketing_ui.execute_lifecycle_action(
			work_item=wi_name,
			action_type="schedule_interview",
			interview_date="2026-11-17",
			interview_time="08:30",
			interview_location="Cổng B Foxconn Quang Châu",
			target_factory="Foxconn Bắc Giang",
			target_industrial_zone="KCN Quang Châu",
			actor="mkt.a@kcn.vn",
		)
		# Rescheduling interview to a new date without reason is rejected
		with self.assertRaises(InvalidRequest):
			worker_marketing_ui.execute_lifecycle_action(
				work_item=wi_name,
				action_type="schedule_interview",
				interview_date="2026-11-18",
				actor="mkt.a@kcn.vn",
			)
		# Rescheduling with reason succeeds and does not double-count scheduled interviews in period (NT09)
		resched = worker_marketing_ui.execute_lifecycle_action(
			work_item=wi_name,
			action_type="schedule_interview",
			interview_date="2026-11-18",
			reschedule_reason="NLĐ xin lùi 1 ngày để chuẩn bị CCCD",
			actor="mkt.a@kcn.vn",
		)
		self.assertEqual(resched["cycle"]["interview_reschedule_count"], 1)
		self.assertEqual(resched["attempt_count"], 2)

		# Advance clock to interview day (2026-11-18) and record actual interview passed (NT08)
		self.env.now = datetime(2026, 11, 18, 14, 0, 0)
		iv_res = worker_marketing_ui.execute_lifecycle_action(
			work_item=wi_name,
			action_type="record_interview_result",
			interview_status="passed",
			actual_interview_date="2026-11-18",
			note="Đạt phỏng vấn chuyền SMT",
			actor="mkt.a@kcn.vn",
		)
		self.assertEqual(iv_res["cycle"]["worker_stage"], "interview_passed")
		self.assertEqual(iv_res["attempt_count"], 2)

		# 3. Schedule joining appointment (`schedule_joining`) -> counts as expected joining, NEVER actual placement (NT10)
		join_res = worker_marketing_ui.execute_lifecycle_action(
			work_item=wi_name,
			action_type="schedule_joining",
			expected_join_date="2026-11-19",
			joining_status="pending",
			note="Hẹn 07:30 nhận đồ bảo hộ",
			actor="mkt.a@kcn.vn",
		)
		self.assertEqual(join_res["cycle"]["worker_stage"], "joining_scheduled")
		self.assertIsNone(join_res["cycle"]["actual_start_date"])
		self.assertEqual(join_res["attempt_count"], 2)

		ov_before_start = worker_marketing_ui.get_marketing_overview(
			date_from="2026-11-01",
			date_to="2026-11-30",
			actor="mkt.a@kcn.vn",
		)
		self.assertEqual(ov_before_start["in_period"]["joining_scheduled"], 1)
		self.assertEqual(ov_before_start["in_period"]["placements_actual"], 0)

		# 4. Recording actual start date in the future is rejected (NT11)
		with self.assertRaises(InvalidRequest):
			worker_marketing_ui.execute_lifecycle_action(
				work_item=wi_name,
				action_type="record_actual_start",
				actual_start_date="2026-11-25",
				actor="mkt.a@kcn.vn",
			)

		# Advance clock to 2026-11-19 and record actual start date
		self.env.now = datetime(2026, 11, 19, 10, 0, 0)
		start_res = worker_marketing_ui.execute_lifecycle_action(
			work_item=wi_name,
			action_type="record_actual_start",
			actual_start_date="2026-11-19",
			target_factory="Foxconn Bắc Giang",
			target_industrial_zone="KCN Quang Châu",
			actual_position="Công nhân SMT",
			actor="mkt.a@kcn.vn",
		)
		self.assertEqual(start_res["cycle"]["worker_stage"], "working_care")
		self.assertEqual(start_res["cycle"]["actual_start_date"], "2026-11-19")
		self.assertEqual(start_res["cycle"]["expected_milestone_check_date"], "2026-11-27")
		self.assertEqual(start_res["cycle"]["confirmed_workdays"], 0)
		self.assertFalse(start_res["cycle"]["over_7_days_achieved"])
		self.assertEqual(start_res["attempt_count"], 2)

		# 5. Advance clock to 2026-11-28 (10 calendar days since start date 2026-11-19).
		# Without workday confirmation, system MUST NOT auto-mark > 7 days! Instead it is due_unverified / Group D (NT12)
		self.env.now = datetime(2026, 11, 28, 15, 0, 0)
		prof_unver = worker_marketing_ui.get_worker_care_profile(
			work_item=wi_name,
			actor="mkt.a@kcn.vn",
		)
		self.assertEqual(prof_unver["current_cycle"]["calendar_days_since_start"], 10)
		self.assertEqual(prof_unver["current_cycle"]["confirmed_workdays"], 0)
		self.assertFalse(prof_unver["current_cycle"]["over_7_days_achieved"])
		self.assertEqual(prof_unver["current_cycle"]["over_7_days_status"], "due_unverified")
		self.assertEqual(prof_unver["current_cycle"]["tracking_group"], "D")

		# 6. Confirming 7 actual workdays (`confirmed_workdays = 7`) MUST NOT achieve > 7 days (`7 không đạt, 8 mới đạt`, NT13)
		conf_7 = worker_marketing_ui.execute_lifecycle_action(
			work_item=wi_name,
			action_type="confirm_workdays",
			check_date="2026-11-28",
			confirmed_workdays=7,
			confirmation_source="worker",
			evidence_note="NLĐ nghỉ phép 2 ngày, mới đủ 7 công thực tế",
			actor="mkt.a@kcn.vn",
		)
		self.assertEqual(conf_7["confirmed_workdays"], 7)
		self.assertFalse(conf_7["over_7_days_achieved"])
		self.assertEqual(conf_7["cycle"]["worker_stage"], "working_care")
		self.assertIn("Chưa đạt mốc Trên 7 ngày", conf_7["milestone_hint"])

		ov_at_7 = worker_marketing_ui.get_marketing_overview(
			date_from="2026-11-01",
			date_to="2026-11-30",
			actor="mkt.a@kcn.vn",
		)
		self.assertEqual(ov_at_7["in_period"]["achieved_over_7_days"], 0)
		self.assertEqual(ov_at_7["cohort_retention"]["group_a_achieved_over_7_days"], 0)

		# 7. Confirming 8 actual workdays without evidence_note is rejected
		with self.assertRaises(InvalidRequest):
			worker_marketing_ui.execute_lifecycle_action(
				work_item=wi_name,
				action_type="confirm_workdays",
				check_date="2026-11-28",
				confirmed_workdays=8,
				confirmation_source="attendance_sheet",
				evidence_note="",
				actor="mkt.a@kcn.vn",
			)

		# Confirming 15 workdays when only 10 calendar days elapsed is rejected
		with self.assertRaises(InvalidRequest):
			worker_marketing_ui.execute_lifecycle_action(
				work_item=wi_name,
				action_type="confirm_workdays",
				check_date="2026-11-28",
				confirmed_workdays=15,
				confirmation_source="attendance_sheet",
				evidence_note="Vượt ngày lịch",
				actor="mkt.a@kcn.vn",
			)

		# Confirming 8 actual workdays WITH valid source and evidence_note achieves > 7 days (NT14)
		conf_8 = worker_marketing_ui.execute_lifecycle_action(
			work_item=wi_name,
			action_type="confirm_workdays",
			check_date="2026-11-28",
			confirmed_workdays=8,
			confirmation_source="attendance_sheet",
			evidence_note="Đã đối soát bảng chấm công chuyền SMT: đủ 8 công thực tế",
			actor="mkt.a@kcn.vn",
		)
		self.assertEqual(conf_8["confirmed_workdays"], 8)
		self.assertTrue(conf_8["over_7_days_achieved"])
		self.assertEqual(conf_8["cycle"]["worker_stage"], "completed_7_days")
		self.assertEqual(conf_8["cycle"]["tracking_group"], "A")
		self.assertEqual(conf_8["attempt_count"], 2)

		# Decreasing confirmed_workdays without decrease_reason is rejected
		with self.assertRaises(InvalidRequest):
			worker_marketing_ui.execute_lifecycle_action(
				work_item=wi_name,
				action_type="confirm_workdays",
				check_date="2026-11-28",
				confirmed_workdays=6,
				confirmation_source="attendance_sheet",
				evidence_note="Điều chỉnh giảm",
				actor="mkt.a@kcn.vn",
			)

		# 8. Subsequent resignation after achieving > 7 days preserves `over_7_days_achieved = True` (`left_after_over_7d`, NT15)
		resign_after_8 = worker_marketing_ui.execute_lifecycle_action(
			work_item=wi_name,
			action_type="record_resignation",
			leave_date="2026-11-28",
			leave_reason="Chuyển chỗ ở về quê",
			recare_eligible_date="2026-12-05",
			actor="mkt.a@kcn.vn",
		)
		self.assertTrue(resign_after_8["over_7_days_achieved"])
		self.assertEqual(resign_after_8["cycle"]["working_status"], "left_after_over_7d")
		self.assertEqual(resign_after_8["cycle"]["tracking_group"], "A")

		# 9. Reopen a new care cycle (`reopen_new_cycle` / `switch_factory_new_cycle`) (NT16, NT17):
		# Old cycle #1 is closed (preserving its >7d achievement), new cycle #2 opens with 0 confirmed workdays,
		# and original worker source (`Zalo OA`) is preserved while cycle #2 has its own `cycle_source`.
		reopened = worker_marketing_ui.execute_lifecycle_action(
			work_item=wi_name,
			action_type="reopen_new_cycle",
			cycle_source="Chăm sóc lại sau nghỉ",
			referrer="CTV Hùng",
			target_factory="Luxshare Vân Trung",
			target_industrial_zone="KCN Vân Trung",
			target_position="Lắp ráp tai nghe",
			note="NLĐ muốn đi làm lại tại KCN Vân Trung",
			actor="mkt.a@kcn.vn",
		)
		self.assertEqual(reopened["status"], "reopened_new_cycle")
		wi_2 = reopened["work_item"]
		self.assertNotEqual(wi_2, wi_name)
		self.assertEqual(reopened["cycle_number"], 2)
		self.assertEqual(reopened["confirmed_workdays"], 0)
		self.assertFalse(reopened["over_7_days_achieved"])

		prof_2 = worker_marketing_ui.get_worker_care_profile(
			work_item=wi_2,
			actor="mkt.a@kcn.vn",
		)
		self.assertEqual(len(prof_2["cycle_history"]), 2)
		self.assertEqual(prof_2["worker"]["original_source"], "Zalo OA")
		self.assertEqual(prof_2["current_cycle"]["cycle_source"], "Chăm sóc lại sau nghỉ")
		self.assertEqual(prof_2["current_cycle"]["confirmed_workdays"], 0)
		self.assertFalse(prof_2["current_cycle"]["over_7_days_achieved"])
		# Cycle #1 in history still retains its 8 confirmed workdays & over_7_days_achieved
		cyc_1_hist = next(c for c in prof_2["cycle_history"] if c["work_item"] == wi_name)
		self.assertEqual(cyc_1_hist["confirmed_workdays"], 8)
		self.assertTrue(cyc_1_hist["over_7_days_achieved"])

		# 10. DNC blocks staff from reopening a cycle, while Admin can override with explicit reason (NT22)
		self.env.tables["CRM Lead"][lead_name]["cskh_do_not_contact"] = 1
		self.env.tables["CRM Lead"][lead_name]["cskh_dnc_reason"] = "NLĐ yêu cầu không gọi"
		with self.assertRaises(DoNotContact):
			worker_marketing_ui.execute_lifecycle_action(
				work_item=wi_2,
				action_type="reopen_new_cycle",
				cycle_source="Thử mở lại",
				target_factory="Goertek",
				actor="mkt.a@kcn.vn",
			)
		admin_reopen = worker_marketing_ui.execute_lifecycle_action(
			work_item=wi_2,
			action_type="reopen_new_cycle",
			cycle_source="NLĐ chủ động gọi lại xin đi làm",
			target_factory="Goertek Vina",
			override_dnc=True,
			note="NLĐ đã nhắn Zalo xác nhận đồng ý mở lại hồ sơ",
			actor="admin@kcn.vn",
		)
		self.assertEqual(admin_reopen["cycle_number"], 3)
		self.assertEqual(self.env.tables["CRM Lead"][lead_name]["cskh_do_not_contact"], 0)

	def test_nt18_to_nt21_per_staff_13_metrics_7_filters_drilldown_and_bod_0pii(self) -> None:
		"""NT18-NT21: Per-staff 13-metric table, 7 filters, Cohort A+B+C+D=N, drill-down parity, and BOD 0-PII."""
		self.env.now = datetime(2026, 11, 28, 16, 0, 0)

		# Create 4 workers for mkt.a@kcn.vn representing Cohort Groups A (>=8 days), B (dropped at 4 days), D (due unverified, 7 days), and C (tracking)
		# Worker A: started 2026-11-18, confirmed 8 workdays -> Group A (achieved_over_7_days)
		w_a = worker_intake.add_self_sourced_worker(
			phone="0931000111",
			full_name="Lê Văn Đạt Mốc",
			acquisition_channel="Facebook Ads",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
			request_id="req-wa",
			actor="mkt.a@kcn.vn",
		)
		self._fake_record_attempt(
			work_item=w_a["work_item"],
			channel="phone_call",
			outcome_code="Connected",
			actor="mkt.a@kcn.vn",
		)
		worker_marketing_ui.execute_lifecycle_action(
			work_item=w_a["work_item"],
			action_type="update_cycle_info",
			referrer="CTV Lan",
			actor="mkt.a@kcn.vn",
		)
		worker_marketing_ui.execute_lifecycle_action(
			work_item=w_a["work_item"],
			action_type="schedule_interview",
			interview_date="2026-11-17",
			actor="mkt.a@kcn.vn",
		)
		worker_marketing_ui.execute_lifecycle_action(
			work_item=w_a["work_item"],
			action_type="record_interview_result",
			interview_status="passed",
			actual_interview_date="2026-11-17",
			actor="mkt.a@kcn.vn",
		)
		worker_marketing_ui.execute_lifecycle_action(
			work_item=w_a["work_item"],
			action_type="record_actual_start",
			actual_start_date="2026-11-18",
			target_factory="Canon Quế Võ",
			actor="mkt.a@kcn.vn",
		)
		worker_marketing_ui.execute_lifecycle_action(
			work_item=w_a["work_item"],
			action_type="confirm_workdays",
			check_date="2026-11-27",
			confirmed_workdays=8,
			confirmation_source="factory_hr",
			evidence_note="Nhân sự Canon xác nhận 8 công thực tế",
			actor="mkt.a@kcn.vn",
		)

		# Worker B: started 2026-11-20, left on 2026-11-24 with 4 workdays -> Group B (left_before_over_7d)
		w_b = worker_intake.add_self_sourced_worker(
			phone="0931000222",
			full_name="Phạm Thị Nghỉ Sớm",
			acquisition_channel="TikTok Lead",
			target_factory="Foxconn Bắc Giang",
			target_industrial_zone="KCN Quang Châu",
			request_id="req-wb",
			actor="mkt.a@kcn.vn",
		)
		self._fake_record_attempt(
			work_item=w_b["work_item"],
			channel="zalo",
			outcome_code="Connected",
			actor="mkt.a@kcn.vn",
		)
		worker_marketing_ui.execute_lifecycle_action(
			work_item=w_b["work_item"],
			action_type="record_actual_start",
			actual_start_date="2026-11-20",
			target_factory="Foxconn Bắc Giang",
			actor="mkt.a@kcn.vn",
		)
		worker_marketing_ui.execute_lifecycle_action(
			work_item=w_b["work_item"],
			action_type="record_resignation",
			leave_date="2026-11-24",
			leave_reason="Không quen làm ca đêm",
			confirmed_workdays=4,
			actor="mkt.a@kcn.vn",
		)

		# Worker D: started 2026-11-19 (10 calendar days ago), 7 workdays confirmed -> still Group D (due_unverified, NOT Group A!)
		w_d = worker_intake.add_self_sourced_worker(
			phone="0931000333",
			full_name="Hoàng Văn Bảy Ngày",
			acquisition_channel="Facebook Ads",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
			request_id="req-wd",
			actor="mkt.a@kcn.vn",
		)
		self._fake_record_attempt(
			work_item=w_d["work_item"],
			channel="phone_call",
			outcome_code="Connected",
			actor="mkt.a@kcn.vn",
		)
		worker_marketing_ui.execute_lifecycle_action(
			work_item=w_d["work_item"],
			action_type="update_cycle_info",
			referrer="CTV Lan",
			actor="mkt.a@kcn.vn",
		)
		worker_marketing_ui.execute_lifecycle_action(
			work_item=w_d["work_item"],
			action_type="record_actual_start",
			actual_start_date="2026-11-19",
			target_factory="Canon Quế Võ",
			actor="mkt.a@kcn.vn",
		)
		worker_marketing_ui.execute_lifecycle_action(
			work_item=w_d["work_item"],
			action_type="confirm_workdays",
			check_date="2026-11-28",
			confirmed_workdays=7,
			confirmation_source="worker",
			evidence_note="Mới đi làm 7 ngày công thực tế",
			actor="mkt.a@kcn.vn",
		)

		# Worker C: started 2026-11-25 (4 calendar days ago) -> Group C (tracking_not_due)
		w_c = worker_intake.add_self_sourced_worker(
			phone="0931000444",
			full_name="Đỗ Thị Đang Theo Dõi",
			acquisition_channel="Facebook Ads",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
			request_id="req-wc",
			actor="mkt.a@kcn.vn",
		)
		self._fake_record_attempt(
			work_item=w_c["work_item"],
			channel="phone_call",
			outcome_code="Connected",
			actor="mkt.a@kcn.vn",
		)
		worker_marketing_ui.execute_lifecycle_action(
			work_item=w_c["work_item"],
			action_type="record_actual_start",
			actual_start_date="2026-11-25",
			target_factory="Canon Quế Võ",
			actor="mkt.a@kcn.vn",
		)

		# Query overview for November 2026
		ov = worker_marketing_ui.get_marketing_overview(
			date_from="2026-11-01",
			date_to="2026-11-30",
			actor="admin@kcn.vn",
		)
		cohort = ov["cohort_retention"]
		self.assertEqual(cohort["total_placed_n"], 4)
		self.assertEqual(cohort["group_a_achieved_over_7_days"], 1)
		self.assertEqual(cohort["group_b_left_before_over_7_days"], 1)
		self.assertEqual(cohort["group_c_tracking_not_due"], 1)
		self.assertEqual(cohort["group_d_due_unverified"], 1)
		self.assertEqual(
			cohort["group_a_achieved_over_7_days"]
			+ cohort["group_b_left_before_over_7_days"]
			+ cohort["group_c_tracking_not_due"]
			+ cohort["group_d_due_unverified"],
			cohort["total_placed_n"],
		)

		# Verify 13 metrics on mkt.a@kcn.vn row and exact parity with constituent_records drill-down (NT18, NT19)
		s1_row = next(r for r in ov["per_staff"] if r["user"] == "mkt.a@kcn.vn")
		required_13_keys = (
			"active_cycles",
			"uncontacted_cycles",
			"distinct_workers_contacted",
			"recorded_attempts",
			"connected_attempts",
			"due_overdue_tasks",
			"interviews_scheduled",
			"interviews_actual",
			"joining_scheduled",
			"placements_actual",
			"tracking_active",
			"due_unverified",
			"achieved_over_7_days",
		)
		for k in required_13_keys:
			self.assertIn(k, s1_row)

		self.assertEqual(s1_row["placements_actual"], 4)
		self.assertEqual(s1_row["tracking_active"], 1)
		self.assertEqual(s1_row["due_unverified"], 1)
		self.assertEqual(s1_row["achieved_over_7_days"], 1)

		for metric_key in (
			"active_cycles",
			"placements_actual",
			"tracking_active",
			"due_unverified",
			"achieved_over_7_days",
		):
			drill = worker_marketing_ui.list_constituent_records(
				metric_key=metric_key,
				date_from="2026-11-01",
				date_to="2026-11-30",
				staff="mkt.a@kcn.vn",
				actor="admin@kcn.vn",
			)
			self.assertEqual(
				drill["total"],
				s1_row[metric_key],
				f"Drill-down total mismatch for {metric_key}",
			)

		# Filter by receiving_company='Canon' + referrer='CTV Lan' -> 2 records (w_a and w_d), 1 achieved >7d (w_a)
		ov_canon_lan = worker_marketing_ui.get_marketing_overview(
			date_from="2026-11-01",
			date_to="2026-11-30",
			receiving_company="Canon",
			referrer="CTV Lan",
			actor="admin@kcn.vn",
		)
		self.assertEqual(ov_canon_lan["in_period"]["placements_actual"], 2)
		self.assertEqual(ov_canon_lan["in_period"]["achieved_over_7_days"], 1)

		# BOD Viewer (`bod@kcn.vn`) sees aggregates and 0-PII constituent records (NT21)
		bod_drill = worker_marketing_ui.list_constituent_records(
			metric_key="placements_actual",
			date_from="2026-11-01",
			date_to="2026-11-30",
			actor="bod@kcn.vn",
		)
		self.assertFalse(bod_drill["allow_pii"])
		self.assertEqual(bod_drill["total"], 4)
		for item in bod_drill["items"]:
			self.assertNotIn("display_name", item)
			self.assertNotIn("national_phone", item)
			self.assertNotIn("lead", item)
			self.assertNotIn("work_item", item)


class TestStaticMarketingUIContractsAndTranslations(unittest.TestCase):
	"""Verify HTML templates, JS modules, filter persistence hooks, and Vietnamese translations."""

	def test_templates_js_and_translations_contracts(self) -> None:
		cskh_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

		def _read(rel_path: str) -> str:
			full = os.path.join(cskh_root, rel_path)
			with open(full, encoding="utf-8") as f:
				return f.read()

		index_html = _read("www/cskh/index.html")
		my_cust_html = _read("www/cskh/my-customers.html")
		work_item_html = _read("www/cskh/work-item.html")
		import_html = _read("www/cskh/import.html")
		overview_js = _read("public/cskh/worker-overview.js")
		my_cust_js = _read("public/cskh/my-customers.js")
		work_item_js = _read("public/cskh/work-item.js")
		import_js = _read("public/cskh/import.js")
		cskh_js = _read("public/cskh/cskh.js")
		p2_api_js = _read("public/cskh/p2-api.js")

		# 1. `/cskh/index.html` & `worker-overview.js`: 7 filters, Stock vs Period vs Cohort, 13-col staff table, drill-down, drawer & .xlsx export
		for token in (
			'id="care-marketing-filters"',
			'id="mkt-date-from"',
			'id="mkt-date-to"',
			'id="mkt-filter-team"',
			'id="mkt-filter-staff"',
			'id="mkt-filter-source"',
			'id="mkt-filter-source-mode"',
			'id="mkt-filter-referrer"',
			'id="mkt-filter-company"',
			'id="care-accept-summary"',
			'id="mkt-cohort-summary"',
			'id="care-accept-staff"',
			'id="mkt-drilldown-card"',
			'id="mkt-record-drawer"',
			'id="mkt-export-overview-xlsx"',
			'id="mkt-export-cohort-xlsx"',
		):
			self.assertIn(token, index_html, f"Missing {token} in www/cskh/index.html")

		self.assertNotIn('id="mkt-filter-campaign"', index_html)
		for token in (
			"crm_cskh.api.marketing_crm.get_cskh_overview",
			"crm_cskh.api.marketing_crm.get_placement_cohort_report",
			"crm_cskh.api.marketing_crm.get_marketing_drilldown",
			"crm_cskh.api.marketing_crm.export_marketing_excel",
			"crm_cskh.api.marketing_crm.worker_profile",
			"crm_cskh.api.marketing_crm.lifecycle_action",
			"cskh_marketing_overview_filters_v1",
			"openConstituentDrilldown",
			"openInlineRecordDrawer",
			"normalizeRateMetric",
			"rObj.pct",
			"rObj.value",
			"rObj.display_vi",
			"rObj.is_finalized",
			"Chưa xác định",
			"Tạm tính",
			"owner_at_placement",
			"cycles_opened_in_period",
		):
			self.assertIn(token, overview_js, f"Missing {token} in public/cskh/worker-overview.js")

		# F-MKT-08: Never merge current stock (`active_cycles`) and in-period (`cycles_opened_in_period`) via Math.max
		self.assertNotIn("Math.max(activeNow", overview_js)
		self.assertNotIn("Math.max(Number(r.active_cycles", overview_js)
		self.assertNotIn(
			"Number(flow.cycles_opened_in_period || 0),\n\t\t\t\tNumber(stock.active_cycles", overview_js
		)

		# 2. `/cskh/my-customers.html` & `my-customers.js`: phone lookup cycle preview, quick record drawer, P2 remediation invariants
		for token in (
			'id="mine-scope-care-filter"',
			'id="mine-scope-prev"',
			'id="mine-scope-next"',
			'id="intake-phone-cycle-preview"',
			'id="mine-quick-record-card"',
		):
			self.assertIn(token, my_cust_html, f"Missing {token} in www/cskh/my-customers.html")

		self.assertNotIn("matchesClientCareFilter", my_cust_js)
		self.assertNotIn("filteredCount", my_cust_js)
		self.assertNotIn("[H:", my_cust_js)
		for token in (
			"lookupPhone",
			"getWorkerCareProfile",
			"executeLifecycleAction",
			"reopen_new_cycle",
			"switch_factory_new_cycle",
			"cycle_source:",
			"Open re-care cycle",
			"Switch receiving unit",
			"cskh_my_customers_filters_v1",
			"return_to=",
		):
			self.assertIn(token, my_cust_js, f"Missing {token} in public/cskh/my-customers.js")

		# 3. `/cskh/work-item.html` & `work-item.js`: Expected vs Actual vs Confirmed Workdays split, Cycle & Transfer history, Milestone adjustment
		for token in (
			'id="wi-back-link"',
			'id="wi-dates-split"',
			'id="wi-action-drawer"',
			'id="wi-cycles-card"',
			'id="wi-cycles-body"',
			'id="wi-transfers-body"',
		):
			self.assertIn(token, work_item_html, f"Missing {token} in www/cskh/work-item.html")

		self.assertNotIn("caps.bod", work_item_js)
		self.assertNotIn("[H:", work_item_js)
		for token in (
			"getWorkerCareProfile",
			"executeLifecycleAction",
			"openKcnProgressDrawer",
			"reopen_new_cycle",
			"switch_factory_new_cycle",
			"cycle_source:",
			"Open re-care cycle",
			"Switch receiving unit",
			"adjust_milestone",
			"return_to",
		):
			self.assertIn(token, work_item_js, f"Missing {token} in public/cskh/work-item.js")

		# 4. `/cskh/import.html` & `import.js`: .xlsx/.xls/.csv, sheet/header row, headerless mode, ID warning, conflict queue
		for token in (
			'accept=".csv,.xlsx,.xls"',
			'id="import-sheet-select"',
			'id="import-header-row"',
			'id="import-no-header"',
			'id="import-id-warning"',
			'id="import-confirm-mapping"',
			'id="import-conflict-queue-card"',
		):
			self.assertIn(token, import_html, f"Missing {token} in www/cskh/import.html")

		for token in (
			"crm_cskh.api.marketing_crm.upload_marketing_import_file",
			"crm_cskh.api.marketing_crm.inspect_import_file",
			"crm_cskh.api.marketing_crm.preview_marketing_import",
			"crm_cskh.api.marketing_crm.confirm_marketing_import",
			"crm_cskh.api.marketing_crm.get_import_batch_detail",
			"crm_cskh.api.marketing_crm.download_import_errors",
			"crm_cskh.api.marketing_crm.list_phone_conflicts",
			"crm_cskh.api.marketing_crm.resolve_phone_conflict",
		):
			self.assertIn(token, import_js, f"Missing {token} in public/cskh/import.js")

		# 5. Shared helpers in `cskh.js` and `p2-api.js`
		for token in (
			"loadPersistedFilters",
			"savePersistedFilters",
			"joining_scheduled",
			"interview_passed",
		):
			self.assertIn(token, cskh_js)
		for token in (
			"crm_cskh.api.marketing_crm.lookup_phone",
			"crm_cskh.api.marketing_crm.worker_profile",
			"crm_cskh.api.marketing_crm.lifecycle_action",
			"crm_cskh.api.marketing_crm.get_cskh_overview",
			"crm_cskh.api.marketing_crm.get_placement_cohort_report",
			"crm_cskh.api.marketing_crm.get_marketing_drilldown",
			"crm_cskh.api.marketing_crm.export_marketing_excel",
			"crm_cskh.api.marketing_crm.adjust_milestone",
			"crm_cskh.api.marketing_crm.list_phone_conflicts",
			"crm_cskh.api.marketing_crm.resolve_phone_conflict",
		):
			self.assertIn(token, p2_api_js)

		# 6. Verify Vietnamese translations (`translations/vi.csv`) contain all new UI strings
		vi_csv_path = os.path.join(cskh_root, "translations", "vi.csv")
		with open(vi_csv_path, encoding="utf-8") as f:
			rows = {row[0]: row[1] for row in csv.reader(f) if len(row) >= 2}
		for required_en in (
			"Expected dates (Scheduled)",
			"Actual dates (Confirmed)",
			"Over 7 days milestone (requires >= 8 actual workdays)",
			"Care cycle history",
			"Stock",
			"In-period activity (flow)",
			"Placement cohort retention (A + B + C + D = N)",
		):
			self.assertIn(required_en, rows, f"Missing Vietnamese translation for '{required_en}'")
			self.assertTrue(rows[required_en].strip())


class TestMarketingUIOnCanonicalRelationalContract(unittest.TestCase):
	"""End-to-end verification that UI APIs and `marketing_crm` APIs share 100% of relational data & reports."""

	def setUp(self) -> None:
		from crm_cskh.api import marketing_crm as mkt_rpc
		from crm_cskh.services import (
			contact_attempt,
			correction,
			followup,
			marketing_import,
			marketing_placement,
			marketing_reporting,
			read_model,
		)
		from crm_cskh.tests.test_marketing_crm_plan import _SqliteFrappeHarness

		self.mkt_rpc = mkt_rpc
		self.h = _SqliteFrappeHarness()
		self.patchers: list[mock._patch] = []
		fake_db = frappe._dict(
			sql=self.h.sql,
			get_value=self.h.get_value,
			set_value=self.h.set_value,
			delete=self.h.delete,
			exists=self.h.exists,
			get_all=self.h.get_all,
			table_exists=self.h.table_exists,
			has_column=self.h.has_column,
			savepoint=lambda name: self.h.conn.execute(f"SAVEPOINT `{name}`"),
			rollback=lambda save_point=None: (
				self.h.conn.execute(f"ROLLBACK TO SAVEPOINT `{save_point}`")
				if save_point
				else self.h.conn.rollback()
			),
			commit=lambda: self.h.conn.commit(),
			after_commit=frappe._dict(add=lambda fn: None),
			after_rollback=frappe._dict(add=lambda fn: None),
		)
		self.patchers.extend(
			[
				mock.patch.object(frappe, "db", fake_db, create=True),
				mock.patch.object(frappe, "flags", frappe._dict(), create=True),
				mock.patch.object(
					frappe, "session", frappe._dict(user="staff.a@crm.vn", sid="sid-ui"), create=True
				),
				mock.patch.object(
					frappe,
					"local",
					frappe._dict(request=frappe._dict(method="POST"), form_dict=frappe._dict()),
					create=True,
				),
				mock.patch.object(frappe, "response", frappe._dict(), create=True),
				mock.patch.object(frappe, "get_doc", self.h.get_doc, create=True),
				mock.patch.object(frappe, "get_all", self.h.get_all, create=True),
				mock.patch.object(frappe, "get_list", self.h.get_all, create=True),
				mock.patch.object(
					frappe,
					"get_roles",
					lambda user=None: list(self.h.roles_by_user.get(user or frappe.session.user, set())),
					create=True,
				),
				mock.patch.object(
					runtime_cache,
					"get_roles_set",
					lambda user=None: set(self.h.roles_by_user.get(user or frappe.session.user, set())),
				),
				mock.patch.object(runtime_cache, "has_column", self.h.has_column),
				mock.patch.object(runtime_cache, "is_runtime_db_cache_active", lambda: False),
				mock.patch.object(runtime_cache, "bump_cache_domain", lambda *_a, **_kw: None),
				mock.patch.object(ownership, "_sync_docshares", lambda *_a, **_kw: None),
				mock.patch.object(ownership, "_assert_final_owner", lambda *_a, **_kw: None),
			]
		)
		for mod in (
			marketing_import,
			marketing_placement,
			marketing_reporting,
			read_model,
			followup,
			contact_attempt,
			correction,
			worker_intake,
			worker_lifecycle,
			worker_marketing_ui,
		):
			if hasattr(mod, "now_datetime"):
				self.patchers.append(mock.patch.object(mod, "now_datetime", lambda: self.h.now))
		for p in self.patchers:
			p.start()

	def tearDown(self) -> None:
		for p in reversed(self.patchers):
			p.stop()
		self.h.conn.close()

	def test_unified_ui_and_marketing_crm_lifecycle_headerless_import_and_milestone_adjust(self) -> None:
		"""Verify Requirements 1-4: Headerless import, UI lifecycle -> canonical tables, 7d vs 8d, adjust_milestone, overview/cohort/drilldown/xlsx."""
		import base64
		import io

		import openpyxl

		# 1. Headerless CSV import (`header_row = 0`) + ID column confusion warning
		csv_content = "0915111222,Nguyễn Văn Không Tiêu Đề,001201099887,Canon Quế Võ\n"
		b64 = base64.b64encode(csv_content.encode("utf-8")).decode("ascii")
		frappe.session.user = "staff.a@crm.vn"
		up = self.mkt_rpc.upload_marketing_import_file(file_name="no_header.csv", content_base64=b64)
		insp = self.mkt_rpc.inspect_import_file(file_name=up["file_id"], header_row=0)
		self.assertEqual(insp["suggested_header_row"], 0)
		self.assertIn(2, insp["id_confusion_columns"])
		self.assertTrue(insp["requires_user_mapping_confirmation"])

		prev = self.mkt_rpc.preview_marketing_import(
			file_name=up["file_id"],
			header_row=0,
			mapping={"phone": 0, "full_name": 1, "target_factory": 3},
			source_group="self_sourced",
			assignment_mode="self_sourced",
		)
		self.assertEqual(prev["reconciliation"]["total_data_rows"], 1)
		self.assertEqual(prev["reconciliation"]["new_created"], 1)
		cfb = self.mkt_rpc.confirm_marketing_import(batch_id=prev["batch_id"])
		self.assertEqual(cfb["reconciliation"]["new_created"], 1)

		# 2. Phone lookup via `marketing_crm.lookup_phone` finds the imported worker
		lk = self.mkt_rpc.lookup_phone(phone="0915 111 222")
		self.assertTrue(lk["exists"])
		wi_id = lk["work_item"]

		# 3. Drive lifecycle through `marketing_crm.lifecycle_action` (used by `/cskh/work-item` & `/cskh/my-customers`)
		self.h.now = datetime(2026, 11, 20, 10, 0, 0)
		self.mkt_rpc.lifecycle_action(
			work_item=wi_id,
			action_type="schedule_interview",
			interview_date="2026-11-20",
			interview_time="08:30",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
		)
		self.mkt_rpc.lifecycle_action(
			work_item=wi_id,
			action_type="record_interview_result",
			interview_status="passed",
			actual_interview_date="2026-11-20",
		)
		self.mkt_rpc.lifecycle_action(
			work_item=wi_id,
			action_type="schedule_joining",
			expected_join_date="2026-11-20",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
		)
		self.mkt_rpc.lifecycle_action(
			work_item=wi_id,
			action_type="record_actual_start",
			actual_start_date="2026-11-12",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
		)

		# Verify canonical relational records exist in `CSKH Interview Appointment`, `CSKH Joining Appointment`, `CSKH Placement`
		dos_before = self.mkt_rpc.get_worker_dossier(work_item=wi_id)
		self.assertEqual(len(dos_before["interviews"]), 1)
		self.assertEqual(len(dos_before["joining_appointments"]), 1)
		self.assertEqual(len(dos_before["placements"]), 1)

		# 4. Confirm 7 days -> NOT achieved `> 7 days` in profile, dossier, overview, or cohort
		res7 = self.mkt_rpc.lifecycle_action(
			work_item=wi_id,
			action_type="confirm_workdays",
			check_date="2026-11-19",
			confirmed_workdays=7,
			confirmation_source="worker",
			evidence_note="Gọi điện kiểm tra 7 ngày",
		)
		self.assertFalse(res7["over_7_days_achieved"])

		ov7 = self.mkt_rpc.get_cskh_overview(date_from="2026-11-01", date_to="2026-11-20", as_of="2026-11-20")
		self.assertEqual(ov7["summary_cards"]["milestones_confirmed_in_period"]["value"], 0)
		coh7 = self.mkt_rpc.get_placement_cohort_report(
			date_from="2026-11-01", date_to="2026-11-20", as_of="2026-11-20"
		)
		self.assertEqual(coh7["cohort_totals"]["A"], 0)

		# 5. Confirm 8 days -> Achieved `> 7 days` (`>= 8` days) across profile, dossier, overview, cohort, drilldown, and .xlsx export!
		res8 = self.mkt_rpc.lifecycle_action(
			work_item=wi_id,
			action_type="confirm_workdays",
			check_date="2026-11-20",
			confirmed_workdays=8,
			confirmation_source="attendance_sheet",
			evidence_note="Bảng chấm công Canon đủ 8 ngày",
		)
		self.assertTrue(res8["over_7_days_achieved"])

		prof8 = self.mkt_rpc.worker_profile(work_item=wi_id)
		self.assertTrue(prof8["current_cycle"]["over_7_days_achieved"])
		self.assertEqual(prof8["current_cycle"]["confirmed_workdays"], 8)
		self.assertTrue(prof8["current_cycle"]["milestone_event_id"])

		ov8 = self.mkt_rpc.get_cskh_overview(date_from="2026-11-01", date_to="2026-11-20", as_of="2026-11-20")
		self.assertEqual(ov8["summary_cards"]["milestones_confirmed_in_period"]["value"], 1)
		coh8 = self.mkt_rpc.get_placement_cohort_report(
			date_from="2026-11-01", date_to="2026-11-20", as_of="2026-11-20"
		)
		self.assertEqual(coh8["cohort_totals"]["A"], 1)

		dd8 = self.mkt_rpc.get_marketing_drilldown(
			metric_key="milestones_confirmed_in_period",
			date_from="2026-11-01",
			date_to="2026-11-20",
			as_of="2026-11-20",
		)
		self.assertEqual(dd8["total"], 1)
		self.assertEqual(dd8["items"][0]["work_item"], wi_id)
		self.assertEqual(dd8["items"][0]["confirmed_workdays"], 8)

		exp_job = self.mkt_rpc.export_marketing_excel(
			export_target="drilldown",
			metric_key="milestones_confirmed_in_period",
			date_from="2026-11-01",
			date_to="2026-11-20",
			as_of="2026-11-20",
		)
		dl = self.mkt_rpc.download_marketing_export(job_id=exp_job["job_id"])
		wb = openpyxl.load_workbook(io.BytesIO(dl["content"]))
		ws = wb.active
		rows_xlsx = list(ws.iter_rows(values_only=True))
		self.assertEqual(len(rows_xlsx), 2)
		self.assertIn("Nguyễn Văn Không Tiêu Đề", [str(c or "") for c in rows_xlsx[1]])

		# 6. Role-gated milestone correction (`adjust_milestone`) with mandatory reason
		ms_id = prof8["current_cycle"]["milestone_event_id"]
		frappe.session.user = "mgr.north@crm.vn"
		void_res = self.mkt_rpc.lifecycle_action(
			work_item=wi_id,
			action_type="adjust_milestone",
			milestone_event_id=ms_id,
			milestone_action="void",
			note="Đính chính kiểm toán: cần đối chiếu lại bảng công tháng 11",
		)
		self.assertFalse(void_res["over_7_days_achieved"])

		reinstate_res = self.mkt_rpc.lifecycle_action(
			work_item=wi_id,
			action_type="adjust_milestone",
			milestone_event_id=ms_id,
			milestone_action="reinstate",
			note="Đã đối chiếu bảng công Canon hợp lệ 8 công, khôi phục mốc >7 ngày",
		)
		self.assertTrue(reinstate_res["over_7_days_achieved"])

	def test_f_mkt_08_t1c_dataset_7pct_70pct_75pct_62_5pct_after_transfer_zero_denom_provisional_and_xlsx_parity(
		self,
	) -> None:
		"""F-MKT-08 (`NT16`, `NT17`, `NT19`): Verify 7.0% conversion, 70.0% retention, 75.0% & 62.5% per staff by owner_at_placement after transfer, zero denominator 'Chưa xác định', provisional 'Tạm tính', and 1:1 Screen == Drilldown == Excel parity."""
		import io

		import openpyxl

		self.h.now = datetime(2026, 11, 25, 10, 0, 0)
		frappe.session.user = "mgr.north@crm.vn"

		# Seed 1 pre-period active CareCycle for `mgr.north@crm.vn` (opened 2026-10-25, 0 placements -> denominator 0 for mgr.north)
		self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "LEAD-MGR-0000",
				"first_name": "Ứng Viên Quản Lý Tồn",
				"lead_name": "Ứng Viên Quản Lý Tồn",
				"mobile_no": "+84960000000",
				"cskh_worker_code": "WKR-0000",
				"cskh_initial_source_group": "facebook_ads",
				"creation": "2026-10-25 09:00:00",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-MGR-0000",
				"campaign": "CAMP-KCN-01",
				"lead": "LEAD-MGR-0000",
				"status": "in_progress",
				"assigned_to": "mgr.north@crm.vn",
				"assigned_at": "2026-10-25 09:05:00",
				"cycle_number": 1,
				"active_lead_lock": "LEAD-MGR-0000",
				"cycle_source_group": "facebook_ads",
				"has_gt7d_milestone": 0,
				"creation": "2026-10-25 09:05:00",
			}
		).insert()

		# Seed T1C 200 CareCycles opened in Nov 2026 (`2026-11-01..2026-11-30`):
		# - `staff.a@crm.vn`: 120 cycles opened in period (`idx 1..9`, `15..17`, `21..128`), 12 placed (`N_A = 12`):
		#   * `idx 1..9` (9 placements): achieved >= 8 confirmed days (`A_A = 9` -> `9/12 = 75.0%` / `75,0%`).
		#     - `idx 1, 2` are transferred AFTER placement to `staff.b@crm.vn` (`assigned_to = staff.b@crm.vn`, `credited_owner = staff.b@crm.vn`),
		#       while `owner_at_placement` remains `staff.a@crm.vn`!
		#   * `idx 15..17` (3 placements): resigned early at 4 days (`B_A = 3`).
		# - `staff.b@crm.vn`: 80 cycles opened in period (`idx 10..14`, `18..20`, `129..200`), 8 placed (`N_B = 8`):
		#   * `idx 10..14` (5 placements): achieved >= 8 confirmed days (`A_B = 5` -> `5/8 = 62.5%` / `62,5%`).
		#     - `idx 10` is transferred AFTER placement to `staff.a@crm.vn` (`assigned_to = staff.a@crm.vn`, `credited_owner = staff.a@crm.vn`),
		#       while `owner_at_placement` remains `staff.b@crm.vn`!
		#   * `idx 18..20` (3 placements): resigned early at 4 days (`B_B = 3`).
		# - `idx 21..200`: 180 active unplaced cycles still in progress (`still_in_progress_cycles = 180`).
		for idx in range(1, 201):
			phone = f"096{2000000 + idx:07d}"
			w_name = f"NLĐ T1C Số {idx:03d}"
			lead_id = f"LEAD-T1C-{idx:04d}"
			wi_id = f"WI-T1C-{idx:04d}"

			is_staff_a_origin = (1 <= idx <= 9) or (15 <= idx <= 17) or (21 <= idx <= 128)
			origin_owner = "staff.a@crm.vn" if is_staff_a_origin else "staff.b@crm.vn"

			# Post-placement CareCycle ownership transfer on idx 1, 2 (A -> B) and idx 10 (B -> A)
			if idx in (1, 2):
				current_assigned = "staff.b@crm.vn"
			elif idx == 10:
				current_assigned = "staff.a@crm.vn"
			elif 15 <= idx <= 20:
				current_assigned = None
			else:
				current_assigned = origin_owner

			src_grp = (
				"facebook_ads"
				if idx % 4 == 1
				else (
					"tiktok_ads" if idx % 4 == 2 else ("ctv_referral" if idx % 4 == 3 else "resigned_recare")
				)
			)

			self.h.make_doc(
				{
					"doctype": "CRM Lead",
					"name": lead_id,
					"first_name": w_name,
					"lead_name": w_name,
					"mobile_no": f"+84{phone[1:]}",
					"cskh_worker_code": f"WKR-T1C-{idx:04d}",
					"cskh_initial_source_group": src_grp,
					"creation": "2026-11-02 09:00:00",
				}
			).insert()
			self.h.make_doc(
				{
					"doctype": "CSKH Work Item",
					"name": wi_id,
					"campaign": "CAMP-KCN-01",
					"lead": lead_id,
					"status": "in_progress" if (idx <= 14 or idx > 20) else "closed",
					"assigned_to": current_assigned,
					"owner_at_close": origin_owner if 15 <= idx <= 20 else None,
					"assigned_at": "2026-11-02 09:05:00",
					"cycle_number": 1,
					"active_lead_lock": lead_id if (idx <= 14 or idx > 20) else None,
					"cycle_source_group": src_grp,
					"has_gt7d_milestone": 1 if idx <= 14 else 0,
					"creation": "2026-11-02 09:05:00",
				}
			).insert()

			if idx <= 20:
				plc_id = f"PLC-T1C-{idx:04d}"
				is_pass = idx <= 14
				self.h.make_doc(
					{
						"doctype": "CSKH Placement",
						"name": plc_id,
						"work_item": wi_id,
						"lead": lead_id,
						"campaign": "CAMP-KCN-01",
						"cycle_source_group": src_grp,
						"receiving_company": "=SUM(1,2) Canon Quế Võ" if idx == 2 else "Canon Quế Võ",
						"industrial_zone": "KCN Quế Võ",
						"actual_start_date": "2026-11-05",
						"owner_at_placement": origin_owner,
						"employment_status": "working" if is_pass else "resigned",
						"latest_confirmed_days": 8 if is_pass else 4,
						"expected_milestone_check_date": "2026-11-13",
						"has_effective_milestone": 1 if is_pass else 0,
						"resigned_date": None if is_pass else "2026-11-09",
						"closure_type": "" if is_pass else "resigned_before_milestone",
					}
				).insert()
				if is_pass:
					credited_u = current_assigned or origin_owner
					self.h.make_doc(
						{
							"doctype": "CSKH Milestone Event",
							"name": f"MS-T1C-{idx:04d}",
							"placement": plc_id,
							"active_placement_lock": plc_id,
							"work_item": wi_id,
							"lead": lead_id,
							"status": "effective",
							"confirmed_days_at_milestone": 8,
							"achieved_date": "2026-11-14",
							"confirmed_at": "2026-11-14 16:00:00",
							"confirmed_by": credited_u,
							"credited_owner": credited_u,
						}
					).insert()

		# 1. Verify API payload for `get_cskh_overview` & `get_placement_cohort_report`
		ov = self.mkt_rpc.get_cskh_overview(
			date_from="2026-11-01",
			date_to="2026-11-30",
			as_of="2026-11-25 10:00:00",
		)
		coh = self.mkt_rpc.get_placement_cohort_report(
			date_from="2026-11-01",
			date_to="2026-11-30",
			as_of="2026-11-25 10:00:00",
		)

		# Stock (`195` active: 1 mgr + 194 Nov open) vs In-period (`200` opened in Nov) are distinct
		self.assertEqual(ov["summary_cards"]["cycles_opened_in_period"]["value"], 200)
		self.assertEqual(ov["summary_cards"]["active_cycles_now"]["value"], 195)

		# 7.0% cycle conversion (`14 / 200 = 7.0% (Tạm tính)` because `180` cycles still in progress)
		cc = ov["cycle_conversion"]
		self.assertEqual(cc["total_cycles_opened"], 200)
		self.assertEqual(cc["cycles_reached_gt7d"], 14)
		self.assertEqual(cc["still_in_progress_cycles"], 180)
		self.assertEqual(cc["conversion_rate"]["pct"], 7.0)
		self.assertEqual(cc["conversion_rate"]["value"], 0.07)
		self.assertFalse(cc["conversion_rate"]["is_finalized"])
		self.assertEqual(cc["conversion_rate"]["display_vi"], "7.0% (Tạm tính)")

		# 70.0% placement cohort retention (`14 / 20 = 70.0%` finalized because `C = 0, D = 0`)
		self.assertEqual(
			coh["cohort_totals"],
			{"N": 20, "A": 14, "B": 6, "C": 0, "D": 0, "concluded_count": 20, "reconciled": True},
		)
		self.assertEqual(coh["rates"]["pass_rate_among_concluded"]["pct"], 70.0)
		self.assertEqual(coh["rates"]["pass_rate_among_concluded"]["display_vi"], "70.0%")
		self.assertEqual(coh["rates"]["full_cohort_retention_rate"]["pct"], 70.0)
		self.assertEqual(coh["rates"]["full_cohort_retention_rate"]["value"], 0.7)
		self.assertTrue(coh["rates"]["full_cohort_retention_rate"]["is_finalized"])
		self.assertEqual(coh["rates"]["full_cohort_retention_rate"]["display_vi"], "70.0%")

		# Per-staff retention by `owner_at_placement` after transfer (`staff.a = 9/12 = 75.0%`, `staff.b = 5/8 = 62.5%`, `mgr.north = 0/0 = Chưa xác định`)
		coh_by_owner = {r["owner_at_placement"]: r for r in coh["per_cskh_cohort_rows"]}
		self.assertEqual((coh_by_owner["staff.a@crm.vn"]["A"], coh_by_owner["staff.a@crm.vn"]["N"]), (9, 12))
		self.assertEqual(coh_by_owner["staff.a@crm.vn"]["full_cohort_retention_rate"]["pct"], 75.0)
		self.assertEqual(coh_by_owner["staff.a@crm.vn"]["full_cohort_retention_rate"]["display_vi"], "75.0%")

		self.assertEqual((coh_by_owner["staff.b@crm.vn"]["A"], coh_by_owner["staff.b@crm.vn"]["N"]), (5, 8))
		self.assertEqual(coh_by_owner["staff.b@crm.vn"]["full_cohort_retention_rate"]["pct"], 62.5)
		self.assertEqual(coh_by_owner["staff.b@crm.vn"]["full_cohort_retention_rate"]["display_vi"], "62.5%")

		ov_by_staff = {r["staff_user"]: r for r in ov["per_cskh_rows"]}
		# Confirm `milestones_confirmed_in_period` (credited_owner: 8 vs 6) differs from `cohort_a` (owner_at_placement: 9 vs 5)
		self.assertEqual(ov_by_staff["staff.a@crm.vn"]["milestones_confirmed_in_period"], 8)
		self.assertEqual(ov_by_staff["staff.b@crm.vn"]["milestones_confirmed_in_period"], 6)
		self.assertEqual(ov_by_staff["staff.a@crm.vn"]["cohort_full_retention_rate"]["pct"], 75.0)
		self.assertEqual(ov_by_staff["staff.b@crm.vn"]["cohort_full_retention_rate"]["pct"], 62.5)
		self.assertIsNone(ov_by_staff["mgr.north@crm.vn"]["cohort_full_retention_rate"]["pct"])
		self.assertEqual(
			ov_by_staff["mgr.north@crm.vn"]["cohort_full_retention_rate"]["display_vi"], "Chưa xác định"
		)

		# 2. 1:1 Parity across Overview, Constituent Drilldown (`cycles_opened_in_period`, `cohort:N`, `cohort:A`), and Excel `.xlsx`
		for m_key, staff_u, expected_total in (
			("cycles_opened_in_period", None, 200),
			("cycles_opened_in_period", "staff.a@crm.vn", 119),
			("cycles_opened_in_period", "staff.b@crm.vn", 81),
			("active_cycles_now", None, 195),
			("cohort:N", "staff.a@crm.vn", 12),
			("cohort:A", "staff.a@crm.vn", 9),
			("cohort:N", "staff.b@crm.vn", 8),
			("cohort:A", "staff.b@crm.vn", 5),
		):
			dd = self.mkt_rpc.get_marketing_drilldown(
				metric_key=m_key,
				staff_row=staff_u,
				date_from="2026-11-01",
				date_to="2026-11-30",
				as_of="2026-11-25 10:00:00",
			)
			self.assertEqual(dd["total"], expected_total, f"Drilldown mismatch for {m_key} ({staff_u})")
			exp = self.mkt_rpc.export_marketing_excel(
				export_target="drilldown",
				metric_key=m_key,
				staff_row=staff_u,
				date_from="2026-11-01",
				date_to="2026-11-30",
				as_of="2026-11-25 10:00:00",
			)
			self.assertEqual(exp["row_count"], expected_total, f"Excel mismatch for {m_key} ({staff_u})")
			dl = self.mkt_rpc.download_marketing_export(job_id=exp["job_id"])
			wb = openpyxl.load_workbook(io.BytesIO(dl["content"]))
			self.assertEqual(len(list(wb.active.iter_rows(values_only=True))) - 1, expected_total)

		# 3. Verify `overview_per_cskh` and `placement_cohort` Excel exports contain `75.0%`, `62.5%`, `Chưa xác định`, and formula neutralization (`NT16`, `NT17`, `NT19`)
		exp_ov = self.mkt_rpc.export_marketing_excel(
			export_target="overview_per_cskh",
			date_from="2026-11-01",
			date_to="2026-11-30",
			as_of="2026-11-25 10:00:00",
		)
		dl_ov = self.mkt_rpc.download_marketing_export(job_id=exp_ov["job_id"])
		wb_ov = openpyxl.load_workbook(io.BytesIO(dl_ov["content"]))
		ov_cells = [str(c or "") for row in wb_ov["Tong_Quan_CSKH"].iter_rows(values_only=True) for c in row]
		self.assertIn("75.0%", ov_cells)
		self.assertIn("62.5%", ov_cells)
		self.assertIn("Chưa xác định", ov_cells)

		exp_coh = self.mkt_rpc.export_marketing_excel(
			export_target="placement_cohort",
			date_from="2026-11-01",
			date_to="2026-11-30",
			as_of="2026-11-25 10:00:00",
		)
		dl_coh = self.mkt_rpc.download_marketing_export(job_id=exp_coh["job_id"])
		wb_coh = openpyxl.load_workbook(io.BytesIO(dl_coh["content"]))
		coh_cells = [
			str(c or "") for row in wb_coh["Cohort_Giu_Chan_7Ngay"].iter_rows(values_only=True) for c in row
		]
		self.assertIn("75.0%", coh_cells)
		self.assertIn("62.5%", coh_cells)

		# 4. Zero-denominator period (`2026-09-01..2026-09-30`) -> all rates return `pct=None, value=None, display_vi='Chưa xác định'` (`NT16`)
		ov_zero = self.mkt_rpc.get_cskh_overview(
			date_from="2026-09-01",
			date_to="2026-09-30",
			as_of="2026-09-30 10:00:00",
		)
		coh_zero = self.mkt_rpc.get_placement_cohort_report(
			date_from="2026-09-01",
			date_to="2026-09-30",
			as_of="2026-09-30 10:00:00",
		)
		self.assertIsNone(ov_zero["cycle_conversion"]["conversion_rate"]["pct"])
		self.assertEqual(ov_zero["cycle_conversion"]["conversion_rate"]["display_vi"], "Chưa xác định")
		self.assertIsNone(coh_zero["rates"]["full_cohort_retention_rate"]["pct"])
		self.assertEqual(coh_zero["rates"]["full_cohort_retention_rate"]["display_vi"], "Chưa xác định")

		# 5. Provisional cohort rate (`is_finalized=False` -> keeps `'Tạm tính'`) when 1 placement is still in Bucket C (`NT16`)
		self.h.make_doc(
			{
				"doctype": "CSKH Placement",
				"name": "PLC-T1C-C1",
				"work_item": "WI-T1C-0021",
				"lead": "LEAD-T1C-0021",
				"campaign": "CAMP-KCN-01",
				"cycle_source_group": "facebook_ads",
				"receiving_company": "Canon Quế Võ",
				"industrial_zone": "KCN Quế Võ",
				"actual_start_date": "2026-11-24",
				"owner_at_placement": "staff.a@crm.vn",
				"employment_status": "working",
				"latest_confirmed_days": 1,
				"expected_milestone_check_date": "2026-12-02",
				"has_effective_milestone": 0,
			}
		).insert()
		coh_prov = self.mkt_rpc.get_placement_cohort_report(
			date_from="2026-11-01",
			date_to="2026-11-30",
			as_of="2026-11-25 10:00:00",
		)
		self.assertEqual(coh_prov["cohort_totals"]["N"], 21)
		self.assertEqual(coh_prov["cohort_totals"]["C"], 1)
		self.assertFalse(coh_prov["rates"]["full_cohort_retention_rate"]["is_finalized"])
		self.assertIn("Tạm tính", coh_prov["rates"]["full_cohort_retention_rate"]["display_vi"])

	def test_f_mkt_07_ui_reopen_and_switch_factory_with_cycle_source(self) -> None:
		"""F-MKT-07 (`NT07`, `NT12`): UI `lifecycle_action` for `reopen_new_cycle` and `switch_factory_new_cycle` passes `cycle_source` without AttributeError, preserves worker_code/origin/history, and resets workdays."""
		from crm_cskh.services import worker_intake

		self.h.now = datetime(2026, 11, 10, 9, 0, 0)
		frappe.session.user = "staff.a@crm.vn"
		w = worker_intake.add_self_sourced_worker(
			phone="0915999000",
			full_name="Phạm Thị Kiểm Thử F-MKT-07",
			acquisition_channel="Facebook Ads Đợt Gốc",
			target_factory="Canon Quế Võ",
			target_industrial_zone="KCN Quế Võ",
			actor="staff.a@crm.vn",
		)
		wi_1 = w["work_item"]
		prof_1 = self.mkt_rpc.worker_profile(work_item=wi_1)
		worker_code_1 = prof_1["worker"]["worker_code"]

		# Start at Canon and confirm 4 days, then switch factory with custom `cycle_source`
		self.mkt_rpc.lifecycle_action(
			work_item=wi_1,
			action_type="record_actual_start",
			actual_start_date="2026-11-10",
			target_factory="Canon Quế Võ",
		)
		self.h.now = datetime(2026, 11, 14, 17, 0, 0)
		self.mkt_rpc.lifecycle_action(
			work_item=wi_1,
			action_type="confirm_workdays",
			check_date="2026-11-14",
			confirmed_workdays=4,
			confirmation_source="worker",
			evidence_note="Làm 4 ngày tại Canon",
		)
		self.h.now = datetime(2026, 11, 15, 9, 0, 0)
		sw = self.mkt_rpc.lifecycle_action(
			work_item=wi_1,
			action_type="switch_factory_new_cycle",
			cycle_source="TikTok Chuyển Xưởng Đợt 2",
			target_factory="Luxshare Vân Trung",
			target_industrial_zone="KCN Vân Trung",
			note="Đổi đơn vị tiếp nhận trên giao diện",
		)
		wi_2 = sw["work_item"]
		self.assertEqual(sw["action_type"], "switch_factory_new_cycle")
		self.assertEqual(sw["cycle_source"], "TikTok Chuyển Xưởng Đợt 2")
		self.assertEqual(sw["cycle_source_group"], "tiktok_ads")
		self.assertEqual(sw["confirmed_workdays"], 0)

		# Place at Luxshare, confirm 8 days, resign, then reopen Cycle #3 via `reopen_new_cycle` with `cycle_source`
		self.mkt_rpc.lifecycle_action(
			work_item=wi_2,
			action_type="record_actual_start",
			actual_start_date="2026-11-15",
			target_factory="Luxshare Vân Trung",
		)
		self.h.now = datetime(2026, 11, 23, 17, 0, 0)
		self.mkt_rpc.lifecycle_action(
			work_item=wi_2,
			action_type="confirm_workdays",
			check_date="2026-11-23",
			confirmed_workdays=8,
			confirmation_source="attendance_sheet",
			evidence_note="Bảng công Luxshare đủ 8 công",
		)
		self.h.now = datetime(2026, 11, 25, 10, 0, 0)
		self.mkt_rpc.lifecycle_action(
			work_item=wi_2,
			action_type="record_resignation",
			leave_date="2026-11-25",
			leave_reason="Nghỉ sau khi hoàn tất hợp đồng ngắn hạn",
		)
		self.h.now = datetime(2026, 11, 26, 9, 0, 0)
		reop = self.mkt_rpc.lifecycle_action(
			work_item=wi_2,
			action_type="reopen_new_cycle",
			cycle_source="CTV Giới Thiệu Lại Đợt 3",
			referrer="CTV Nam",
			target_factory="Foxconn Quang Châu",
			note="Mở đợt chăm sóc lại trên giao diện",
		)
		wi_3 = reop["work_item"]
		self.assertEqual(reop["action_type"], "reopen_new_cycle")
		self.assertEqual(reop["cycle_number"], 3)
		self.assertEqual(reop["cycle_source"], "CTV Giới Thiệu Lại Đợt 3")
		self.assertEqual(reop["cycle_source_group"], "ctv_referral")
		self.assertEqual(reop["confirmed_workdays"], 0)

		prof_3 = self.mkt_rpc.worker_profile(work_item=wi_3)
		self.assertEqual(prof_3["worker"]["worker_code"], worker_code_1)
		self.assertEqual(prof_3["worker"]["original_source"], "Facebook Ads Đợt Gốc")
		self.assertEqual(prof_3["current_cycle"]["cycle_source"], "CTV Giới Thiệu Lại Đợt 3")
		self.assertEqual(len(prof_3["cycle_history"]), 3)
		by_wi = {c["work_item"]: c for c in prof_3["cycle_history"]}
		self.assertEqual((by_wi[wi_1]["confirmed_workdays"], by_wi[wi_1]["over_7_days_achieved"]), (4, False))
		self.assertEqual((by_wi[wi_2]["confirmed_workdays"], by_wi[wi_2]["over_7_days_achieved"]), (8, True))
		self.assertEqual((by_wi[wi_3]["confirmed_workdays"], by_wi[wi_3]["over_7_days_achieved"]), (0, False))

	def _run_campaigns_js_vm(self) -> dict:
		import json
		import shutil
		import subprocess

		node_bin = shutil.which("node")
		self.assertIsNotNone(node_bin, "Node.js is required to execute UI script verification")
		campaigns_js_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "campaigns.js")
		harness_js = r"""
const fs = require('fs');
const vm = require('vm');
const jsPath = process.argv[1];
const code = fs.readFileSync(jsPath, 'utf8');

function makeNode(tag, attrs) {
  const n = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: (attrs && attrs.id) || '',
    className: (attrs && attrs.class) || '',
    value: (attrs && attrs.value !== undefined) ? String(attrs.value) : '',
    min: (attrs && attrs.min !== undefined) ? String(attrs.min) : '',
    checked: !!(attrs && attrs.checked),
    disabled: !!(attrs && attrs.disabled),
    hidden: !!(attrs && attrs.hidden),
    textContent: (attrs && attrs.text !== undefined) ? String(attrs.text) : '',
    style: {},
    attributes: Object.assign({}, attrs || {}),
    children: [],
    listeners: {},
    appendChild(c) { if (c) this.children.push(c); return c; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    async trigger(ev) {
      const fns = this.listeners[ev] || [];
      for (const fn of fns) {
        if (typeof fn === 'function') await fn({ preventDefault() {}, target: this });
      }
      if (ev === 'click' && typeof this.onclick === 'function') {
        await this.onclick({ preventDefault() {}, target: this });
      }
    },
    allText() {
      return [this.textContent || '', ...this.children.map(c => c.allText ? c.allText() : '')].join(' ').trim();
    },
    findAll(pred, out = []) {
      if (pred(this)) out.push(this);
      for (const c of this.children) if (c && c.findAll) c.findAll(pred, out);
      return out;
    }
  };
  if (attrs && typeof attrs.onclick === 'function') n.onclick = attrs.onclick;
  return n;
}

const byId = {};
function reg(id, tag = 'div', attrs = {}) {
  const el = makeNode(tag, Object.assign({ id }, attrs));
  byId[id] = el;
  return el;
}
[
  'campaign-form-card', 'campaign-form-heading', 'campaign-alert', 'campaigns-loading',
  'campaigns-empty', 'campaigns-list', 'rule-alert', 'rules-loading', 'rules-empty',
  'rules-list', 'rule-form-card', 'preview-panel', 'distribute-alert', 'runs-loading',
  'runs-empty', 'runs-table', 'runs-rows', 'runs-range', 'run-detail-card', 'run-detail'
].forEach(id => reg(id));
reg('campaign-code', 'input', { value: '' });
reg('campaign-title', 'input', { value: '' });
reg('campaign-description', 'input', { value: '' });
reg('campaign-status', 'select', { value: 'Active' });
reg('campaign-team', 'input', { value: '' });
reg('campaign-factory', 'input', { value: '' });
reg('campaign-iz', 'input', { value: '' });
reg('campaign-target-workdays', 'input', { value: '8', min: '8' });
reg('campaign-legacy-target-notice', 'span', { hidden: true });
reg('campaign-upgrade-target-btn', 'button', { text: 'Nâng lên 8 ngày công' });
reg('campaign-criteria', 'input', { value: '' });
reg('campaign-allow-self-sourced', 'input', { checked: true });
reg('campaign-create', 'button', { text: 'Tạo chiến dịch chăm sóc' });
reg('campaign-cancel-edit', 'button', { hidden: true });
reg('campaigns-status-filter', 'select', { value: '' });
reg('campaigns-refresh', 'button');
reg('rule-campaign', 'select', { value: '' });
reg('rule-user', 'select', { value: '' });
reg('rule-weight', 'input', { value: '1' });
reg('rule-capacity', 'input', { value: '0' });
reg('rule-team', 'input', { value: '' });
reg('rule-enabled', 'select', { value: '1' });
reg('rule-save', 'button');
reg('distribute-campaign', 'select', { value: '' });
reg('distribute-preview', 'button');
reg('distribute-confirm', 'button');
reg('distribute-reconcile', 'button');
reg('runs-campaign', 'select', { value: '' });
reg('runs-status', 'select', { value: '' });
reg('runs-refresh', 'button');
reg('runs-prev', 'button');
reg('runs-next', 'button');

const postCalls = [];
const alerts = [];
const campaignItems = [
  { campaign: 'CAMP-LEG-7', code: 'LEG7', title: 'Chiến dịch Cũ 7 Ngày', target_workdays: 7, status: 'Active', rule_version: 1 },
  { campaign: 'CAMP-UNSET', code: 'NEW8', title: 'Chiến dịch Chuẩn Mới', target_workdays: 0, status: 'Active', rule_version: 1 }
];

const cskh = {
  capabilities: () => ({ admin: true, pii: true }),
  t: (k) => ({ workdays: 'ngày công', 'Edit campaign': 'Sửa chiến dịch chăm sóc', 'Target workdays must be at least 8 (over 7 days = from 8 confirmed workdays).': 'Mốc ngày công nghiệm thu phải từ 8 ngày trở lên (trên 7 ngày = từ 8 ngày công đã xác nhận).' }[k] || k),
  el: (tag, attrs, children) => {
    const node = makeNode(tag, attrs || {});
    (children || []).forEach(c => {
      if (c === null || c === undefined) return;
      if (typeof c === 'string' || typeof c === 'number') node.appendChild(makeNode('span', { text: String(c) }));
      else node.appendChild(c);
    });
    return node;
  },
  clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
  stateBadge: (s) => 'badge-' + s,
  campaignStatusLabel: (s) => s,
  formatDate: (d) => d || '—',
  formatNumber: (v) => String(v || 0),
  uuid: () => 'u1',
  sequencer: () => { let v = 0; return { next: () => ++v, current: () => v }; },
  pager: () => ({ page: () => 1, setTotal() {}, render() {}, goto() {} }),
  alert: (_box, kind, msg) => { alerts.push({ kind, msg }); },
  renderError: (_box, err) => { alerts.push({ kind: 'error', msg: String(err && err.message || err) }); },
  get: async (ep) => {
    if (ep === 'crm_cskh.api.campaigns.list') return { items: campaignItems, total: campaignItems.length };
    return { items: [], total: 0 };
  },
  post: async (ep, payload) => {
    postCalls.push({ ep, payload });
    return { campaign: payload.campaign || 'CAMP-CREATED', code: payload.code, status: payload.status, rule_version: 1 };
  }
};

const ctx = {
  window: { cskh, location: { search: '' } },
  document: {
    getElementById: (id) => byId[id] || (byId[id] = makeNode('div', { id })),
    createElement: (t) => makeNode(t, {})
  },
  cskh,
  URLSearchParams,
  console,
  Promise,
  setTimeout,
  clearTimeout
};
vm.runInNewContext(code, ctx);

(async () => {
  await new Promise(r => setTimeout(r, 30));
  const rowTexts = byId['campaign-list'].findAll(n => n.tagName === 'TR' && n.children.some(c => c.tagName === 'TD')).map(r => r.allText());
  const getEditBtn = () => byId['campaign-list'].findAll(n => n.tagName === 'BUTTON' && n.textContent === 'Sửa chiến dịch chăm sóc')[0];

  // Scenario A: Edit legacy 7-day campaign WITHOUT changing target_workdays -> preserves 7 (omits target_workdays in payload)
  await getEditBtn().trigger('click');
  const valOnLegacyEdit = byId['campaign-target-workdays'].value;
  const noticeVisibleOnLegacyEdit = !byId['campaign-legacy-target-notice'].hidden;
  byId['campaign-title'].value = 'Chiến dịch Cũ 7 Ngày (Đổi mô tả)';
  byId['campaign-description'].value = 'Sửa trường mô tả, giữ nguyên lịch sử 7 ngày';
  await byId['campaign-create'].trigger('click');
  await new Promise(r => setTimeout(r, 15));
  const valAfterCancel = byId['campaign-target-workdays'].value;
  const noticeHiddenAfterReset = !!byId['campaign-legacy-target-notice'].hidden;

  // Scenario B: Edit legacy 7-day campaign and try lowering to 6 -> blocked! Then click Upgrade to 8 workdays -> submits target_workdays: 8
  await getEditBtn().trigger('click');
  byId['campaign-target-workdays'].value = '6';
  await byId['campaign-create'].trigger('click');
  const postsAfterBadLegacy6 = postCalls.length;
  await byId['campaign-upgrade-target-btn'].trigger('click');
  const valAfterUpgradeBtn = byId['campaign-target-workdays'].value;
  await byId['campaign-create'].trigger('click');
  await new Promise(r => setTimeout(r, 15));

  // Scenario C: New campaign invalid < 8 (`7`) blocked, valid default (`8`) allowed
  byId['campaign-code'].value = 'BAD7';
  byId['campaign-title'].value = 'Chiến dịch Sai 7 Ngày';
  byId['campaign-target-workdays'].value = '7';
  await byId['campaign-create'].trigger('click');
  const postsAfterBadNew7 = postCalls.length;

  byId['campaign-code'].value = 'OK8';
  byId['campaign-title'].value = 'Chiến dịch Chuẩn 8 Ngày';
  byId['campaign-target-workdays'].value = '8';
  await byId['campaign-create'].trigger('click');
  await new Promise(r => setTimeout(r, 15));

  console.log(JSON.stringify({
    rowTexts,
    valOnLegacyEdit,
    noticeVisibleOnLegacyEdit,
    valAfterCancel,
    noticeHiddenAfterReset,
    postsAfterBadLegacy6,
    valAfterUpgradeBtn,
    postsAfterBadNew7,
    alerts,
    postCalls
  }));
})();
"""
		proc = subprocess.run(
			[node_bin, "-e", harness_js, campaigns_js_path],
			capture_output=True,
			text=True,
			encoding="utf-8",
		)
		self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
		return json.loads(proc.stdout.strip().splitlines()[-1])

	def test_f_nt22_prep_01_ui_new_campaign_default_8_min_8_hint_and_blocks_under_8(self) -> None:
		"""F-NT22-PREP-01 (New campaign): UI sets default=8, min=8, shows '> 7 days = from 8 confirmed workdays' hint, and blocks < 8 submit."""
		from crm_cskh import worker_care_strings

		campaigns_html_path = os.path.join(_APP_ROOT, "crm_cskh", "www", "cskh", "campaigns.html")
		with open(campaigns_html_path, encoding="utf-8") as fh:
			html = fh.read()
		self.assertIn("templates/cskh/_assignments_body.html", html)
		self.assertNotIn('id="campaign-create"', html)
		self.assertNotIn('id="campaign-target-workdays"', html)

		vi_csv_path = os.path.join(_APP_ROOT, "crm_cskh", "translations", "vi.csv")
		with open(vi_csv_path, encoding="utf-8-sig") as fh:
			vi_map = {row[0]: row[1] for row in csv.reader(fh) if len(row) >= 2}
		self.assertEqual(
			vi_map.get("Over 7 days = from 8 confirmed workdays"),
			"Trên 7 ngày = từ 8 ngày công đã xác nhận",
		)
		self.assertEqual(
			worker_care_strings.TRANSLATIONS.get("Over 7 days = from 8 confirmed workdays"),
			"Trên 7 ngày = từ 8 ngày công đã xác nhận",
		)
		self.assertEqual(vi_map.get("Upgrade to 8 workdays"), "Nâng lên 8 ngày công")
		self.assertEqual(
			worker_care_strings.TRANSLATIONS.get("Upgrade to 8 workdays"),
			"Nâng lên 8 ngày công",
		)

		out = self._run_campaigns_js_vm()
		self.assertTrue(any("8 ngày công" in r for r in out["rowTexts"]), out["rowTexts"])
		self.assertEqual(out["valAfterCancel"], "8")
		self.assertEqual(out["postsAfterBadNew7"], 2)  # Bad7 new submit did not add a 3rd POST
		self.assertTrue(any(a["kind"] == "warning" and "8 ngày" in a["msg"] for a in out["alerts"]))
		self.assertEqual(out["postCalls"][2]["payload"]["code"], "OK8")
		self.assertEqual(out["postCalls"][2]["payload"]["target_workdays"], 8)

	def test_f_nt22_prep_01_ui_legacy_7d_campaign_field_edit_preserves_7_without_silent_upgrade(self) -> None:
		"""F-NT22-PREP-01 (Legacy unchanged): Editing non-threshold fields on a 7-day campaign keeps 7 without silent upgrade."""
		self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "LEAD-LEG-7D",
				"lead_name": "Lao Động Legacy 7 Ngày",
				"mobile_no": "+84918888777",
				"cskh_worker_code": "NLĐ-LEG-7D",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-LEG-7D",
				"campaign": "CAMP-KCN-01",
				"lead": "LEAD-LEG-7D",
				"status": "closed",
				"assigned_to": "staff.a@crm.vn",
				"owner_at_close": "staff.a@crm.vn",
				"worker_stage": "completed_7_days",
				"workdays_completed": 7,
				"target_workdays": 7,
				"legacy_7d_rule": 1,
				"has_gt7d_milestone": 0,
				"completed_7d_at": "2026-10-15 17:00:00",
			}
		).insert()
		frappe.session.user = "admin@crm.vn"
		leg_prof = self.mkt_rpc.worker_profile(work_item="WI-LEG-7D")
		self.assertEqual(leg_prof["current_cycle"]["work_item"], "WI-LEG-7D")
		self.assertEqual(int(self.h.get_value("CSKH Work Item", "WI-LEG-7D", "legacy_7d_rule") or 0), 1)
		self.assertEqual(int(self.h.get_value("CSKH Work Item", "WI-LEG-7D", "target_workdays") or 0), 7)

		out = self._run_campaigns_js_vm()
		self.assertTrue(any("7 ngày công" in r for r in out["rowTexts"]), out["rowTexts"])
		self.assertEqual(out["valOnLegacyEdit"], "7")
		self.assertTrue(out["noticeVisibleOnLegacyEdit"])
		self.assertTrue(out["noticeHiddenAfterReset"])
		# First POST is the non-threshold edit on CAMP-LEG-7: must NOT send target_workdays (no silent upgrade!)
		first_payload = out["postCalls"][0]["payload"]
		self.assertEqual(first_payload["campaign"], "CAMP-LEG-7")
		self.assertNotIn("target_workdays", first_payload)

	def test_f_nt22_prep_01_ui_legacy_7d_campaign_intentional_upgrade_to_8(self) -> None:
		"""F-NT22-PREP-01 (Legacy upgraded): Explicit upgrade action sets target_workdays=8 and submits >= 8."""
		out = self._run_campaigns_js_vm()
		# Modifying legacy 7 -> 6 was blocked (postsAfterBadLegacy6 remained 1)
		self.assertEqual(out["postsAfterBadLegacy6"], 1)
		self.assertEqual(out["valAfterUpgradeBtn"], "8")
		# Second POST is the intentional upgrade of CAMP-LEG-7 to 8 workdays
		upg_payload = out["postCalls"][1]["payload"]
		self.assertEqual(upg_payload["campaign"], "CAMP-LEG-7")
		self.assertEqual(upg_payload["target_workdays"], 8)

	def test_f_nt22_prep_02_context_and_api_rbac_admin_scoped_leader_and_unscoped(self) -> None:
		"""F-NT22-PREP-02: Scoped `Sales Manager` & `Admin` get transfer capability, `Revoke` stays Admin-only, unscoped/staff/BOD fail-closed, and API enforces RBAC independently of UI."""
		from crm_cskh.api import ownership as ownership_api
		from crm_cskh.api import ownership_ui
		from crm_cskh.services.errors import Forbidden
		from crm_cskh.www import cskh_context

		# Seed an unscoped `Sales Manager` WITHOUT a `CRM Sales Hierarchy` node
		self.h.roles_by_user["mgr.unscoped@crm.vn"] = {"Sales Manager"}
		self.h.make_doc(
			{
				"doctype": "User",
				"name": "mgr.unscoped@crm.vn",
				"full_name": "Trưởng Nhóm Chưa Gắn Cây",
				"enabled": 1,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "Has Role",
				"parent": "mgr.unscoped@crm.vn",
				"parenttype": "User",
				"role": "Sales Manager",
			}
		).insert()

		# Seed one Team North work item (`staff.a@crm.vn`) with an open CRM Task + pending interview, and one Team South work item (`staff.other@crm.vn`)
		frappe.session.user = "staff.a@crm.vn"
		w_north = worker_intake.add_self_sourced_worker(
			phone="0916000111",
			full_name="Nguyễn Văn Đội Bắc",
			acquisition_channel="Facebook Ads",
			target_factory="Canon Quế Võ",
			actor="staff.a@crm.vn",
		)
		wi_north = w_north["work_item"]
		self.mkt_rpc.record_contact_log(
			work_item=wi_north,
			channel="phone_call",
			outcome_code="interested_callback",
			next_followup_at="2026-11-28 09:00:00",
			note="Hẹn gọi lại xác nhận",
		)
		iv_north = self.mkt_rpc.schedule_interview(
			work_item=wi_north,
			scheduled_at="2026-11-29 08:30:00",
			receiving_company="Canon Quế Võ",
		)

		frappe.session.user = "staff.other@crm.vn"
		w_south = worker_intake.add_self_sourced_worker(
			phone="0916000222",
			full_name="Trần Thị Đội Nam",
			acquisition_channel="TikTok Ads",
			target_factory="Luxshare Vân Trung",
			actor="staff.other@crm.vn",
		)
		wi_south = w_south["work_item"]

		# 1. Verify SSR `cskh_context.build_context` capabilities across all 5 actor profiles
		stub_ui_bundle = {
			"error_codes": [],
			"i18n": {},
			"error_texts": {},
			"error_codes_json": "[]",
			"i18n_json": "{}",
			"error_texts_json": "{}",
			"asset_version": "test",
		}
		stub_branding = {
			"splash_image": "",
			"favicon": "",
			"brand_html": "",
			"banner_image": "",
			"app_logo": "",
		}
		with (
			mock.patch.object(cskh_context, "_get_or_init_csrf_token", return_value="csrf-tok"),
			mock.patch.object(cskh_context, "is_p3_enabled", return_value=False),
			mock.patch.object(cskh_context, "is_qa_enabled", return_value=False),
			mock.patch.object(cskh_context, "_", side_effect=lambda s, **_k: s),
			mock.patch.object(
				cskh_context,
				"timezone_context",
				return_value={"site": "Asia/Ho_Chi_Minh", "effective": "Asia/Ho_Chi_Minh"},
			),
			mock.patch.object(runtime_cache, "get_static_cskh_ui_bundle", return_value=stub_ui_bundle),
			mock.patch.object(runtime_cache, "get_website_branding", return_value=stub_branding),
		):
			frappe.session.user = "admin@crm.vn"
			adm_ctx = cskh_context.build_context(
				frappe._dict(boot={}), route="/cskh/my-customers", title="Test"
			)
			self.assertTrue(adm_ctx.cskh_capabilities["can_transfer_owner"])
			self.assertTrue(adm_ctx.cskh_capabilities["can_revoke_owner"])
			self.assertTrue(adm_ctx.cskh_capabilities["leader"])

			frappe.session.user = "mgr.north@crm.vn"
			mgr_ctx = cskh_context.build_context(
				frappe._dict(boot={}), route="/cskh/my-customers", title="Test"
			)
			self.assertTrue(mgr_ctx.cskh_capabilities["can_transfer_owner"])
			self.assertFalse(mgr_ctx.cskh_capabilities["can_revoke_owner"])
			self.assertTrue(mgr_ctx.cskh_capabilities["leader"])
			self.assertEqual(mgr_ctx.cskh_capabilities["leader_root_team"], "NODE-MGR-N")
			self.assertFalse(mgr_ctx.cskh_capabilities["can_manage_settings"])

			frappe.session.user = "mgr.unscoped@crm.vn"
			unscoped_ctx = cskh_context.build_context(
				frappe._dict(boot={}), route="/cskh/my-customers", title="Test"
			)
			self.assertFalse(unscoped_ctx.cskh_capabilities["can_transfer_owner"])
			self.assertFalse(unscoped_ctx.cskh_capabilities["can_revoke_owner"])
			self.assertFalse(unscoped_ctx.cskh_capabilities["leader"])
			self.assertEqual(unscoped_ctx.cskh_capabilities["leader_root_team"], "")

			frappe.session.user = "staff.a@crm.vn"
			staff_ctx = cskh_context.build_context(
				frappe._dict(boot={}), route="/cskh/my-customers", title="Test"
			)
			self.assertFalse(staff_ctx.cskh_capabilities["can_transfer_owner"])
			self.assertFalse(staff_ctx.cskh_capabilities["can_revoke_owner"])

			frappe.session.user = "bod@crm.vn"
			bod_ctx = cskh_context.build_context(frappe._dict(boot={}), route="/cskh", title="Test")
			self.assertFalse(bod_ctx.cskh_capabilities["can_transfer_owner"])
			self.assertFalse(bod_ctx.cskh_capabilities["can_revoke_owner"])
			self.assertFalse(bod_ctx.cskh_capabilities["pii"])

		# 2. Verify `ownership_ui.assigned_list` & `ownership_ui.transfer_assignees` scoping
		frappe.session.user = "mgr.north@crm.vn"
		north_list = ownership_ui.assigned_list(page=1, page_size=50)
		self.assertFalse(north_list["can_manage"])  # P1 Admin-only contract preserved
		self.assertTrue(north_list["can_transfer"])
		self.assertFalse(north_list["can_revoke"])

		north_cands = ownership_ui.transfer_assignees(work_item=wi_north)
		cand_users = {r["user"] for r in north_cands["items"]}
		self.assertIn("staff.b@crm.vn", cand_users)
		self.assertNotIn("staff.other@crm.vn", cand_users)

		# Scoped leader querying cross-team work_item -> 403 Forbidden
		with self.assertRaises(Forbidden):
			ownership_ui.transfer_assignees(work_item=wi_south)

		# Unscoped Sales Manager, Staff, BOD -> 403 Forbidden on `transfer_assignees`
		for denied_user in ("mgr.unscoped@crm.vn", "staff.a@crm.vn", "bod@crm.vn"):
			frappe.session.user = denied_user
			with self.assertRaises(Forbidden):
				ownership_ui.transfer_assignees(work_item=wi_north)

		# 3. Defense-in-depth: server APIs block unauthorized mutations even if UI buttons were unhidden
		for denied_user in ("mgr.unscoped@crm.vn", "staff.a@crm.vn", "bod@crm.vn"):
			frappe.session.user = denied_user
			with self.assertRaises(Forbidden):
				self.mkt_rpc.transfer_care_cycle(
					work_item=wi_north,
					to_user="staff.b@crm.vn",
					reason="Giả mạo gọi thẳng API",
				)

		# Scoped `Sales Manager` attempting Admin-only `ownership.revoke` -> 403 Forbidden
		frappe.session.user = "mgr.north@crm.vn"
		with self.assertRaises(Forbidden):
			ownership_api.revoke(
				work_item=wi_north,
				expected_owner="staff.a@crm.vn",
				reason="Thử thu hồi trái quyền Admin",
				request_id="req-illegal-revoke",
			)

		# Scoped `Sales Manager` attempting cross-team transfer (to `staff.other@crm.vn` or on `wi_south`) -> rejected
		with self.assertRaises(Forbidden):
			self.mkt_rpc.transfer_care_cycle(
				work_item=wi_north,
				to_user="staff.other@crm.vn",
				reason="Chuyển vượt ra ngoài nhóm quản lý",
			)
		with self.assertRaises(Forbidden):
			self.mkt_rpc.transfer_care_cycle(
				work_item=wi_south,
				to_user="staff.b@crm.vn",
				reason="Chuyển hồ sơ của nhóm khác",
			)

		# Authorized team transfer via `marketing_crm.transfer_care_cycle` moves open tasks AND pending interview `owner_user`!
		xfer_ok = self.mkt_rpc.transfer_care_cycle(
			work_item=wi_north,
			to_user="staff.b@crm.vn",
			reason="Điều phối nội bộ Đội Bắc cho nhân viên B",
			request_id="req-valid-mgr-xfer",
		)
		self.assertEqual(xfer_ok["to_user"], "staff.b@crm.vn")
		self.assertGreaterEqual(xfer_ok["reassigned_open_tasks_count"], 1)
		self.assertEqual(
			self.h.get_value("CSKH Interview Appointment", iv_north["appointment_id"], "owner_user"),
			"staff.b@crm.vn",
		)

	def test_f_nt22_prep_02_js_runtime_buttons_and_transfer_endpoint_wiring(self) -> None:
		"""F-NT22-PREP-02: Runtime JS verification on `my-customers.js` and `work-item.js` across Admin, Scoped Sales Manager, Unscoped Sales Manager, and Staff."""
		import json
		import shutil
		import subprocess

		node_bin = shutil.which("node")
		self.assertIsNotNone(node_bin, "Node.js is required to execute UI script verification")
		p2_api_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "p2-api.js")
		my_cust_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "my-customers.js")
		work_item_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "work-item.js")

		runner_js = r"""
const fs = require('fs');
const vm = require('vm');
const [p2ApiPath, myCustPath, workItemPath] = process.argv.slice(1);
const p2ApiCode = fs.readFileSync(p2ApiPath, 'utf8');
const myCustCode = fs.readFileSync(myCustPath, 'utf8');
const workItemCode = fs.readFileSync(workItemPath, 'utf8');

function makeNode(tag, attrs) {
  const n = {
    nodeType: 1,
    tagName: String(tag || 'DIV').toUpperCase(),
    id: (attrs && attrs.id) || '',
    className: (attrs && attrs.class) || '',
    value: (attrs && attrs.value !== undefined) ? String(attrs.value) : '',
    checked: !!(attrs && attrs.checked),
    disabled: !!(attrs && attrs.disabled),
    hidden: !!(attrs && attrs.hidden),
    textContent: (attrs && attrs.text !== undefined) ? String(attrs.text) : '',
    href: (attrs && attrs.href) || '',
    style: {},
    children: [],
    listeners: {},
    appendChild(c) { if (c) this.children.push(c); return c; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    getAttribute(k) { return this[k] || null; },
    querySelectorAll() { return []; },
    scrollIntoView() {},
    async trigger(ev) {
      for (const fn of (this.listeners[ev] || [])) await fn({ preventDefault() {}, target: this });
      if (ev === 'click' && typeof this.onclick === 'function') await this.onclick({ preventDefault() {}, target: this });
    },
    findAll(pred, out = []) {
      if (pred(this)) out.push(this);
      for (const c of this.children) if (c && c.findAll) c.findAll(pred, out);
      return out;
    }
  };
  if (attrs && typeof attrs.onclick === 'function') n.onclick = attrs.onclick;
  return n;
}

async function runMyCustomersScenario(caps) {
  const byId = {};
  const ids = [
    'mine-alert', 'mine-loading', 'mine-empty', 'mine-table', 'mine-rows', 'mine-range',
    'mine-prev', 'mine-next', 'mine-scope-card', 'mine-scope-table', 'mine-scope-rows',
    'mine-scope-empty', 'mine-scope-loading', 'mine-scope-range', 'mine-scope-prev',
    'mine-scope-next', 'mine-detail-card', 'mine-detail', 'mine-quick-drawer', 'mine-quick-body',
    'intake-card', 'intake-alert', 'intake-dup-box', 'intake-bulk-result'
  ];
  ids.forEach(id => { byId[id] = makeNode('div', { id }); });
  ['mine-campaign', 'mine-care-filter', 'mine-search', 'mine-scope-owner', 'mine-scope-care-filter',
   'intake-phone', 'intake-name', 'intake-campaign', 'intake-channel', 'intake-factory', 'intake-iz', 'intake-bulk-text'
  ].forEach(id => { byId[id] = makeNode('input', { id, value: '' }); });
  ['mine-refresh', 'mine-scope-refresh', 'intake-add-btn', 'intake-bulk-btn'].forEach(id => {
    byId[id] = makeNode('button', { id });
  });

  const calls = [];
  const cskh = {
    capabilities: () => caps,
    currentUser: () => 'actor@crm.vn',
    effectiveTimeZone: () => 'Asia/Ho_Chi_Minh',
    t: (k) => k,
    el: (tag, attrs, children) => {
      const node = makeNode(tag, attrs || {});
      (children || []).forEach(c => {
        if (c === null || c === undefined) return;
        if (typeof c === 'string' || typeof c === 'number') node.appendChild(makeNode('span', { text: String(c) }));
        else node.appendChild(c);
      });
      return node;
    },
    clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
    stateBadge: (s) => 'b-' + s,
    workItemStateLabel: (s) => s,
    workerStageLabel: (s) => s,
    formatDate: (d) => d || '—',
    formatDateOnly: (d) => d || '—',
    formatNumber: (v) => String(v || 0),
    formatPhone: (p) => p || '—',
    maskPhone: (p) => p || '—',
    nationalPhone: (p) => p || '',
    telUrl: () => '',
    zaloUrl: () => '',
    uuid: () => 'uuid1',
    sequencer: () => { let v = 0; return { next: () => ++v, current: () => v }; },
    pager: () => ({ page: () => 1, setTotal() {}, render() {}, goto() {} }),
    alert: () => {},
    toast: () => {},
    renderError: () => {},
    get: async (ep, params) => {
      calls.push({ method: 'GET', ep, params });
      if (ep === 'crm_cskh.api.workflow.list_work_items') {
        return {
          scope: caps.admin ? 'system' : (caps.leader ? 'team' : 'self'),
          total: 1,
          items: [{
            work_item: 'WI-001',
            lead: 'CRM-LEAD-001',
            display_name: 'Nguyễn Văn A',
            phone: '0912345678',
            campaign: 'CAMP-01',
            status: 'assigned',
            assigned_to: 'staff.a@crm.vn'
          }]
        };
      }
      if (ep === 'crm_cskh.api.ownership_ui.transfer_assignees') {
        return { items: [{ user: 'staff.b@crm.vn', full_name: 'Staff B' }], total: 1 };
      }
      if (ep === 'crm_cskh.api.ownership.history') {
        return { items: [], total: 0 };
      }
      return { items: [], total: 0 };
    },
    post: async (ep, payload) => {
      calls.push({ method: 'POST', ep, payload });
      return { status: 'ok' };
    }
  };

  const ctx = {
    window: { cskh, location: { pathname: '/cskh/my-customers', search: '' }, history: { replaceState() {} }, sessionStorage: { getItem: () => null, setItem() {} } },
    document: {
      getElementById: (id) => byId[id] || (byId[id] = makeNode('div', { id })),
      createElement: (t) => makeNode(t, {})
    },
    cskh,
    URLSearchParams,
    console,
    Promise,
    setTimeout,
    clearTimeout
  };
  vm.runInNewContext(p2ApiCode, ctx);
  ctx.cskhP2Api = ctx.window.cskhP2Api;
  vm.runInNewContext(myCustCode, ctx);
  await new Promise(r => setTimeout(r, 40));

  const scopeBtns = byId['mine-scope-rows'].findAll(n => n.tagName === 'BUTTON').map(b => b.textContent);
  const xferBtn = byId['mine-scope-rows'].findAll(n => n.tagName === 'BUTTON' && n.textContent === 'Transfer owner')[0];
  if (xferBtn) {
    await xferBtn.trigger('click');
    await new Promise(r => setTimeout(r, 20));
    const selects = byId['mine-detail'].findAll(n => n.tagName === 'SELECT');
    const inputs = byId['mine-detail'].findAll(n => n.tagName === 'INPUT');
    if (selects[0]) selects[0].value = 'staff.b@crm.vn';
    if (inputs[0]) inputs[0].value = 'Điều phối nội bộ hợp lệ';
    const confirmBtns = byId['mine-detail'].findAll(n => n.tagName === 'BUTTON' && n.textContent === 'Transfer owner');
    if (confirmBtns[0]) await confirmBtns[0].trigger('click');
  }
  const revBtn = byId['mine-scope-rows'].findAll(n => n.tagName === 'BUTTON' && n.textContent === 'Revoke')[0];
  if (revBtn) {
    await revBtn.trigger('click');
    await new Promise(r => setTimeout(r, 20));
    const inputs = byId['mine-detail'].findAll(n => n.tagName === 'INPUT');
    if (inputs[0]) inputs[0].value = 'Thu hồi về kho chung';
    const confirmRev = byId['mine-detail'].findAll(n => n.tagName === 'BUTTON' && n.textContent === 'Revoke');
    if (confirmRev[0]) await confirmRev[0].trigger('click');
  }
  return { scopeHidden: byId['mine-scope-card'].hidden, scopeBtns, postCalls: calls.filter(c => c.method === 'POST') };
}

async function runWorkItemScenario(caps, profileCanTransfer) {
  const byId = {};
  [
    'wi-loading', 'wi-alert', 'wi-summary-card', 'wi-summary-header', 'wi-summary-metrics',
    'wi-dates-split', 'wi-summary-actions', 'wi-action-drawer', 'wi-action-drawer-body',
    'wi-cycles-card', 'wi-cycles-body', 'wi-transfers-body', 'wi-timeline-card',
    'wi-timeline-list', 'wi-timeline-empty', 'wi-timeline-tz', 'wi-timeline-chips',
    'wi-range', 'wi-back-link'
  ].forEach(id => { byId[id] = makeNode('div', { id }); });
  ['wi-refresh', 'wi-prev', 'wi-next'].forEach(id => { byId[id] = makeNode('button', { id }); });

  const calls = [];
  const cskh = {
    capabilities: () => caps,
    currentUser: () => 'actor@crm.vn',
    effectiveTimeZone: () => 'Asia/Ho_Chi_Minh',
    t: (k) => k,
    errorText: (k) => k,
    el: (tag, attrs, children) => {
      const node = makeNode(tag, attrs || {});
      (children || []).forEach(c => {
        if (c === null || c === undefined) return;
        if (typeof c === 'string' || typeof c === 'number') node.appendChild(makeNode('span', { text: String(c) }));
        else node.appendChild(c);
      });
      return node;
    },
    clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
    stateBadge: (s) => 'b-' + s,
    workItemStateLabel: (s) => s,
    workerStageLabel: (s) => s,
    formatDate: (d) => d || '—',
    formatDateOnly: (d) => d || '—',
    formatNumber: (v) => String(v || 0),
    formatPhone: (p) => p || '—',
    nationalPhone: (p) => p || '',
    telUrl: () => '',
    zaloUrl: () => '',
    uuid: () => 'uuid-wi',
    sequencer: () => { let v = 0; return { next: () => ++v, current: () => v }; },
    pager: () => ({ page: () => 1, setTotal() {}, render() {}, goto() {} }),
    alert: () => {},
    toast: () => {},
    renderError: () => {},
    get: async (ep, params) => {
      calls.push({ method: 'GET', ep, params });
      if (ep === 'crm_cskh.api.workflow.get_work_item') {
        return { work_item: { name: 'WI-001', lead: 'CRM-LEAD-001', status: 'in_progress', assigned_to: 'staff.a@crm.vn', campaign: 'CAMP-01' }, lead: { name: 'CRM-LEAD-001', lead_name: 'NLĐ A', mobile_no: '0912345678' }, capabilities: {} };
      }
      if (ep === 'crm_cskh.api.marketing_crm.worker_profile') {
        return { worker: { worker_code: 'W-1' }, current_cycle: { work_item: 'WI-001', status: 'in_progress', assigned_to: 'staff.a@crm.vn', campaign: 'CAMP-01' }, capabilities: { can_transfer_owner: profileCanTransfer } };
      }
      if (ep === 'crm_cskh.api.ownership_ui.transfer_assignees') {
        return { items: [{ user: 'staff.b@crm.vn', full_name: 'Staff B' }], total: 1 };
      }
      return { items: [], total: 0 };
    },
    post: async (ep, payload) => {
      calls.push({ method: 'POST', ep, payload });
      return { status: 'ok' };
    }
  };
  const ctx = {
    window: { cskh, location: { search: '?id=WI-001' } },
    document: {
      getElementById: (id) => byId[id] || (byId[id] = makeNode('div', { id })),
      createElement: (t) => makeNode(t, {})
    },
    cskh,
    URLSearchParams,
    console,
    Promise,
    setTimeout,
    clearTimeout
  };
  vm.runInNewContext(p2ApiCode, ctx);
  ctx.cskhP2Api = ctx.window.cskhP2Api;
  vm.runInNewContext(workItemCode, ctx);
  await new Promise(r => setTimeout(r, 40));

  const actionIds = byId['wi-summary-actions'].findAll(n => n.tagName === 'BUTTON').map(b => b.id || b.textContent);
  const xferBtn = byId['wi-summary-actions'].findAll(n => n.id === 'wi-btn-transfer-owner')[0];
  if (xferBtn) {
    await xferBtn.trigger('click');
    await new Promise(r => setTimeout(r, 20));
    const sel = byId['wi-action-drawer-body'].findAll(n => n.id === 'wi-transfer-target')[0];
    const rsn = byId['wi-action-drawer-body'].findAll(n => n.id === 'wi-transfer-reason')[0];
    if (sel) sel.value = 'staff.b@crm.vn';
    if (rsn) rsn.value = 'Bàn giao chăm sóc trong nhóm';
    const subBtn = byId['wi-action-drawer-body'].findAll(n => n.tagName === 'BUTTON' && n.textContent === 'Transfer owner')[0];
    if (subBtn) await subBtn.trigger('click');
  }
  return { actionIds, postCalls: calls.filter(c => c.method === 'POST') };
}

(async () => {
  const adminMine = await runMyCustomersScenario({ admin: true, leader: true, pii: true, can_transfer_owner: true, can_revoke_owner: true });
  const scopedLeaderMine = await runMyCustomersScenario({ admin: false, leader: true, leader_root_team: 'NODE-MGR-N', pii: true, can_transfer_owner: true, can_revoke_owner: false });
  const unscopedLeaderMine = await runMyCustomersScenario({ admin: false, leader: false, leader_root_team: '', pii: true, can_transfer_owner: false, can_revoke_owner: false });
  const staffMine = await runMyCustomersScenario({ admin: false, leader: false, staff: true, pii: true, can_transfer_owner: false, can_revoke_owner: false });

  const scopedLeaderWi = await runWorkItemScenario({ admin: false, leader: true, leader_root_team: 'NODE-MGR-N', pii: true, can_transfer_owner: true }, true);
  const staffWi = await runWorkItemScenario({ admin: false, leader: false, staff: true, pii: true, can_transfer_owner: false }, false);

  console.log(JSON.stringify({ adminMine, scopedLeaderMine, unscopedLeaderMine, staffMine, scopedLeaderWi, staffWi }));
})();
"""
		proc = subprocess.run(
			[node_bin, "-e", runner_js, p2_api_path, my_cust_path, work_item_path],
			capture_output=True,
			text=True,
			encoding="utf-8",
		)
		self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
		res = json.loads(proc.stdout.strip().splitlines()[-1])

		# Admin sees BOTH Transfer owner & Revoke; Transfer calls `transfer_care_cycle`, Revoke calls `ownership.revoke`
		self.assertIn("Transfer owner", res["adminMine"]["scopeBtns"])
		self.assertIn("Revoke", res["adminMine"]["scopeBtns"])
		admin_eps = [c["ep"] for c in res["adminMine"]["postCalls"]]
		self.assertIn("crm_cskh.api.marketing_crm.transfer_care_cycle", admin_eps)
		self.assertIn("crm_cskh.api.ownership.revoke", admin_eps)
		self.assertNotIn("crm_cskh.api.ownership.reassign", admin_eps)

		# Scoped Sales Manager sees `Transfer owner`, NEVER sees `Revoke`, and posts to `marketing_crm.transfer_care_cycle`
		self.assertIn("Transfer owner", res["scopedLeaderMine"]["scopeBtns"])
		self.assertNotIn("Revoke", res["scopedLeaderMine"]["scopeBtns"])
		self.assertEqual(
			[c["ep"] for c in res["scopedLeaderMine"]["postCalls"]],
			["crm_cskh.api.marketing_crm.transfer_care_cycle"],
		)
		self.assertIn("wi-btn-transfer-owner", res["scopedLeaderWi"]["actionIds"])
		self.assertNotIn("Revoke", res["scopedLeaderWi"]["actionIds"])
		self.assertEqual(
			[c["ep"] for c in res["scopedLeaderWi"]["postCalls"]],
			["crm_cskh.api.marketing_crm.transfer_care_cycle"],
		)

		# Unscoped Sales Manager & Staff see neither Transfer owner nor Revoke
		self.assertTrue(res["unscopedLeaderMine"]["scopeHidden"])
		self.assertNotIn("Transfer owner", res["unscopedLeaderMine"]["scopeBtns"])
		self.assertNotIn("Revoke", res["unscopedLeaderMine"]["scopeBtns"])
		self.assertTrue(res["staffMine"]["scopeHidden"])
		self.assertNotIn("wi-btn-transfer-owner", res["staffWi"]["actionIds"])

	def test_t1c_s1_work_item_queued_admin_runtime_no_reference_error_and_actions(self) -> None:
		"""S1 regression: opening `work-item.js` with `status='queued'` as Admin must not throw `ReferenceError: isAdmin is not defined`, must keep workspace rendered (not wiped blank), and show only Admin-authorized actions."""
		import json
		import shutil
		import subprocess

		from crm_cskh.services import read_model

		node_bin = shutil.which("node")
		self.assertTrue(node_bin, "Node.js is required for runtime JS regression checks.")

		# Seed a real `queued` Work Item (`assigned_to = None`) in canonical SQLite
		lead_doc = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "CRM-LEAD-QUEUED-S1",
				"lead_name": "Nguyễn Thị Hàng Chờ S1",
				"first_name": "Nguyễn Thị Hàng Chờ S1",
				"mobile_no": "+84919000111",
				"source": "Facebook Ads",
				"status": "New",
				"cskh_do_not_contact": 0,
			}
		).insert()
		wi_doc = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-QUEUED-S1",
				"lead": lead_doc.name,
				"campaign": "CAMP-MKT-01",
				"status": "queued",
				"revision": 1,
				"assigned_to": None,
				"worker_stage": "new_contact",
				"target_workdays": 8,
				"workdays_completed": 0,
			}
		).insert()

		frappe.session.user = "admin@crm.vn"
		real_detail = read_model.get_work_item_detail(wi_doc.name, actor="admin@crm.vn")
		self.assertEqual(real_detail["work_item"]["status"], "queued")
		self.assertTrue(real_detail["capabilities"]["can_transfer_owner"])
		self.assertFalse(real_detail["capabilities"]["can_record_attempt"])
		self.assertFalse(real_detail["capabilities"]["can_close"])
		self.assertFalse(real_detail["capabilities"]["can_revoke"])
		self.assertFalse(real_detail["capabilities"]["can_revoke_owner"])

		real_profile = worker_marketing_ui.get_worker_care_profile(
			work_item=wi_doc.name, actor="admin@crm.vn"
		)
		self.assertTrue(real_profile["capabilities"]["can_transfer_owner"])
		self.assertFalse(real_profile["capabilities"]["can_record_attempt"])

		p2_api_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "p2-api.js")
		work_item_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "work-item.js")
		payload_json = json.dumps(
			{"detail": real_detail, "profile": real_profile},
			default=str,
			ensure_ascii=False,
		)

		runner_js = r"""
const fs = require('fs');
const vm = require('vm');
const p2ApiCode = fs.readFileSync(process.argv[1], 'utf8');
const workItemCode = fs.readFileSync(process.argv[2], 'utf8');
const serverData = JSON.parse(process.argv[3]);

function makeNode(tag, attrs = {}) {
  const n = {
    nodeType: 1,
    tagName: String(tag).toUpperCase(),
    id: attrs.id || '',
    className: attrs.class || '',
    textContent: attrs.text !== undefined ? String(attrs.text) : '',
    value: attrs.value !== undefined ? String(attrs.value) : '',
    href: attrs.href || '',
    hidden: false,
    disabled: false,
    children: [],
    listeners: {},
    attrs: Object.assign({}, attrs),
    style: {},
    classList: {
      add(c) { if (!n.className.split(/\s+/).includes(c)) n.className = (n.className + ' ' + c).trim(); },
      remove(c) { n.className = n.className.split(/\s+/).filter(x => x && x !== c).join(' '); }
    },
    getAttribute(k) { return n.attrs[k] || null; },
    setAttribute(k, v) { n.attrs[k] = String(v); },
    appendChild(c) { if (c) n.children.push(c); return c; },
    addEventListener(ev, fn) { (n.listeners[ev] = n.listeners[ev] || []).push(fn); },
    scrollIntoView() {},
    querySelectorAll() { return []; },
    closest() { return null; },
    async trigger(ev, evObj) {
      if (ev === 'click' && typeof n.onclick === 'function') await n.onclick(evObj || { preventDefault() {} });
      for (const fn of (n.listeners[ev] || [])) await fn(evObj || { preventDefault() {} });
    },
    findAll(pred, out = []) {
      if (pred(n)) out.push(n);
      for (const c of n.children) if (c && c.findAll) c.findAll(pred, out);
      return out;
    },
    allText() {
      const parts = [];
      if (n.textContent) parts.push(n.textContent);
      for (const c of n.children) if (c && c.allText) parts.push(c.allText());
      return parts.join(' ');
    }
  };
  if (typeof attrs.onclick === 'function') n.onclick = attrs.onclick;
  return n;
}

async function runQueuedCase(caps, includeProfile, simulateTransferClick) {
  const byId = {};
  [
    'wi-loading', 'wi-alert', 'wi-summary-card', 'wi-summary-header', 'wi-summary-metrics',
    'wi-dates-split', 'wi-summary-actions', 'wi-action-drawer', 'wi-action-drawer-body',
    'wi-cycles-card', 'wi-cycles-body', 'wi-transfers-body', 'wi-timeline-card',
    'wi-timeline-list', 'wi-timeline-empty', 'wi-timeline-tz', 'wi-timeline-chips',
    'wi-range', 'wi-back-link'
  ].forEach(id => { byId[id] = makeNode('div', { id }); });
  ['wi-refresh', 'wi-prev', 'wi-next'].forEach(id => { byId[id] = makeNode('button', { id }); });

  const calls = [];
  const renderErrors = [];
  const cskh = {
    capabilities: () => caps,
    currentUser: () => caps.admin ? 'admin@crm.vn' : (caps.leader ? 'mgr.north@crm.vn' : 'staff.a@crm.vn'),
    effectiveTimeZone: () => 'Asia/Ho_Chi_Minh',
    t: (k) => k,
    errorText: (k) => k,
    el: (tag, attrs, children) => {
      const node = makeNode(tag, attrs || {});
      (children || []).forEach(c => {
        if (c === null || c === undefined) return;
        if (typeof c === 'string' || typeof c === 'number') node.appendChild(makeNode('span', { text: String(c) }));
        else node.appendChild(c);
      });
      return node;
    },
    clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
    stateBadge: (s) => 'b-' + s,
    workItemStateLabel: (s) => s,
    workerStageLabel: (s) => s,
    dueStateLabel: (s) => s,
    formatDate: (d) => d || '—',
    formatDateOnly: (d) => d || '—',
    formatNumber: (v) => String(v || 0),
    formatPhone: (p) => p || '—',
    nationalPhone: (p) => p || '',
    telUrl: (p) => p ? 'tel:' + p : '',
    zaloUrl: (p) => p ? 'https://zalo.me/' + p : '',
    uuid: () => 'uuid-s1',
    sequencer: () => { let v = 0; return { next: () => ++v, current: () => v }; },
    pager: () => ({ page: () => 1, setTotal() {}, render() {}, goto() {} }),
    alert: () => {},
    toast: () => {},
    renderError: (_box, err) => {
      renderErrors.push({ name: err && err.name ? err.name : typeof err, message: err && err.message ? err.message : String(err) });
    },
    get: async (ep, params) => {
      calls.push({ method: 'GET', ep, params });
      if (ep === 'crm_cskh.api.workflow.get_work_item') {
        return JSON.parse(JSON.stringify(serverData.detail));
      }
      if (ep === 'crm_cskh.api.marketing_crm.worker_profile') {
        if (!includeProfile) throw Object.assign(new Error('No profile'), { status: 404 });
        return JSON.parse(JSON.stringify(serverData.profile));
      }
      if (ep === 'crm_cskh.api.ownership_ui.transfer_assignees') {
        return { items: [{ user: 'staff.a@crm.vn', full_name: 'CSKH A' }], total: 1 };
      }
      return { items: [], total: 0 };
    },
    post: async (ep, payload) => {
      calls.push({ method: 'POST', ep, payload });
      return { status: 'ok' };
    }
  };
  const ctx = {
    window: { cskh, location: { search: '?id=WI-QUEUED-S1' } },
    document: {
      getElementById: (id) => byId[id] || (byId[id] = makeNode('div', { id })),
      createElement: (t) => makeNode(t, {})
    },
    cskh,
    URLSearchParams,
    console,
    Promise,
    setTimeout,
    clearTimeout
  };
  vm.runInNewContext(p2ApiCode, ctx);
  ctx.cskhP2Api = ctx.window.cskhP2Api;
  vm.runInNewContext(workItemCode, ctx);
  await new Promise(r => setTimeout(r, 40));

  const actionIds = byId['wi-summary-actions'].findAll(n => n.tagName === 'BUTTON').map(b => b.id || b.textContent);
  const summaryHidden = !!byId['wi-summary-card'].hidden;
  const timelineHidden = !!byId['wi-timeline-card'].hidden;
  const headerText = byId['wi-summary-header'].allText();
  const metricsCount = byId['wi-summary-metrics'].children.length;

  if (simulateTransferClick) {
    const xferBtn = byId['wi-summary-actions'].findAll(n => n.id === 'wi-btn-transfer-owner')[0];
    if (xferBtn) {
      await xferBtn.trigger('click');
      await new Promise(r => setTimeout(r, 20));
      const sel = byId['wi-action-drawer-body'].findAll(n => n.id === 'wi-transfer-target')[0];
      const rsn = byId['wi-action-drawer-body'].findAll(n => n.id === 'wi-transfer-reason')[0];
      if (sel) sel.value = 'staff.a@crm.vn';
      if (rsn) rsn.value = 'Admin điều phối hồ sơ từ hàng chờ';
      const subBtn = byId['wi-action-drawer-body'].findAll(n => n.tagName === 'BUTTON' && n.textContent === 'Transfer owner')[0];
      if (subBtn) await subBtn.trigger('click');
    }
  }
  return {
    renderErrors,
    summaryHidden,
    timelineHidden,
    headerText,
    metricsCount,
    actionIds,
    postCalls: calls.filter(c => c.method === 'POST')
  };
}

(async () => {
  const adminWithProfile = await runQueuedCase({ admin: true, leader: true, pii: true, can_transfer_owner: true, can_revoke: true, can_revoke_owner: true }, true, true);
  const adminNoProfile = await runQueuedCase({ admin: true, leader: true, pii: true, can_transfer_owner: true, can_revoke: true, can_revoke_owner: true }, false, false);
  const leaderQueued = await runQueuedCase({ admin: false, leader: true, leader_root_team: 'NODE-MGR-N', pii: true, can_transfer_owner: true, can_revoke: false }, false, false);
  const staffQueued = await runQueuedCase({ admin: false, leader: false, staff: true, pii: true, can_transfer_owner: false, can_revoke: false }, false, false);
  console.log(JSON.stringify({ adminWithProfile, adminNoProfile, leaderQueued, staffQueued }));
})();
"""
		proc = subprocess.run(
			[node_bin, "-e", runner_js, p2_api_path, work_item_path, payload_json],
			capture_output=True,
			text=True,
			encoding="utf-8",
		)
		self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
		out = json.loads(proc.stdout.strip().splitlines()[-1])

		for key in ("adminWithProfile", "adminNoProfile"):
			case = out[key]
			self.assertEqual(case["renderErrors"], [], f"Unexpected error on {key}: {case['renderErrors']}")
			self.assertFalse(case["summaryHidden"], f"{key}: summary card must NOT be wiped blank")
			self.assertFalse(case["timelineHidden"], f"{key}: timeline card must remain visible")
			self.assertIn("Nguyễn Thị Hàng Chờ S1", case["headerText"])
			self.assertIn("WI-QUEUED-S1", case["headerText"])
			self.assertGreaterEqual(case["metricsCount"], 7)
			self.assertIn("wi-btn-transfer-owner", case["actionIds"])
			for forbidden_btn in (
				"wi-btn-record",
				"wi-btn-close-wi",
				"wi-btn-kcn-progress",
				"wi-btn-edit-profile",
				"wi-btn-reopen-wi",
			):
				self.assertNotIn(forbidden_btn, case["actionIds"])

		self.assertEqual(
			[c["ep"] for c in out["adminWithProfile"]["postCalls"]],
			["crm_cskh.api.marketing_crm.transfer_care_cycle"],
		)
		self.assertEqual(out["adminWithProfile"]["postCalls"][0]["payload"]["work_item"], "WI-QUEUED-S1")
		self.assertEqual(out["adminWithProfile"]["postCalls"][0]["payload"]["to_user"], "staff.a@crm.vn")

		# Non-Admin must NEVER throw ReferenceError or see `wi-btn-transfer-owner` on `status='queued'`
		for key in ("leaderQueued", "staffQueued"):
			self.assertEqual(out[key]["renderErrors"], [])
			self.assertFalse(out[key]["summaryHidden"])
			self.assertNotIn("wi-btn-transfer-owner", out[key]["actionIds"])

	def test_t1c_cskh_context_requires_enabled_hierarchy_node_for_transfer(self) -> None:
		"""cskh_context.py must only grant `can_transfer_owner` when `Sales Manager` has an enabled `CRM Sales Hierarchy` node (both uncached and `runtime_cache` active paths)."""
		from crm_cskh.www import cskh_context

		# Ensure `enabled` column exists on SQLite `tabCRM Sales Hierarchy` (matching MariaDB production schema)
		try:
			self.h.conn.execute("alter table `tabCRM Sales Hierarchy` add column `enabled` integer default 1")
		except Exception:
			pass
		self.h.conn.execute("update `tabCRM Sales Hierarchy` set `enabled` = 1 where `enabled` is null")
		self.h.conn.commit()
		runtime_cache.clear_all_local_caches()

		# Seed 1: Sales Manager with ONLY a disabled (`enabled = 0`) CRM Sales Hierarchy node
		self.h.roles_by_user["mgr.disabled@crm.vn"] = {"Sales Manager"}
		self.h.make_doc(
			{
				"doctype": "User",
				"name": "mgr.disabled@crm.vn",
				"full_name": "Trưởng Nhóm Đã Tắt Cây",
				"enabled": 1,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "Has Role",
				"parent": "mgr.disabled@crm.vn",
				"parenttype": "User",
				"role": "Sales Manager",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CRM Sales Hierarchy",
				"name": "NODE-MGR-DISABLED",
				"user": "mgr.disabled@crm.vn",
				"lft": 50,
				"rgt": 55,
				"is_group": 1,
				"enabled": 0,
			}
		).insert()

		# Seed 2: Sales Manager with one disabled node (`enabled = 0`) AND one enabled node (`enabled = 1`)
		self.h.roles_by_user["mgr.mixed@crm.vn"] = {"Sales Manager"}
		self.h.make_doc(
			{
				"doctype": "User",
				"name": "mgr.mixed@crm.vn",
				"full_name": "Trưởng Nhóm Đổi Nhánh",
				"enabled": 1,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "Has Role",
				"parent": "mgr.mixed@crm.vn",
				"parenttype": "User",
				"role": "Sales Manager",
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CRM Sales Hierarchy",
				"name": "NODE-MGR-MIX-OFF",
				"user": "mgr.mixed@crm.vn",
				"lft": 60,
				"rgt": 61,
				"is_group": 1,
				"enabled": 0,
			}
		).insert()
		self.h.make_doc(
			{
				"doctype": "CRM Sales Hierarchy",
				"name": "NODE-MGR-MIX-ON",
				"user": "mgr.mixed@crm.vn",
				"lft": 62,
				"rgt": 67,
				"is_group": 1,
				"enabled": 1,
			}
		).insert()

		stub_ui_bundle = {
			"error_codes": [],
			"i18n": {},
			"error_texts": {},
			"error_codes_json": "[]",
			"i18n_json": "{}",
			"error_texts_json": "{}",
			"asset_version": "test",
		}
		stub_branding = {
			"splash_image": "",
			"favicon": "",
			"brand_html": "",
			"banner_image": "",
			"app_logo": "",
		}
		for cache_active in (False, True):
			runtime_cache._HIERARCHY_LRU.clear()
			with (
				mock.patch.object(runtime_cache, "is_runtime_db_cache_active", return_value=cache_active),
				mock.patch.object(cskh_context, "_get_or_init_csrf_token", return_value="csrf-tok"),
				mock.patch.object(cskh_context, "is_p3_enabled", return_value=False),
				mock.patch.object(cskh_context, "is_qa_enabled", return_value=False),
				mock.patch.object(cskh_context, "_", side_effect=lambda s, **_k: s),
				mock.patch.object(
					cskh_context,
					"timezone_context",
					return_value={"site": "Asia/Ho_Chi_Minh", "effective": "Asia/Ho_Chi_Minh"},
				),
				mock.patch.object(runtime_cache, "get_static_cskh_ui_bundle", return_value=stub_ui_bundle),
				mock.patch.object(runtime_cache, "get_website_branding", return_value=stub_branding),
			):
				if cache_active:
					self.assertIsNone(runtime_cache.get_user_hierarchy_node("mgr.disabled@crm.vn"))
					mix_node = runtime_cache.get_user_hierarchy_node("mgr.mixed@crm.vn")
					self.assertIsNotNone(mix_node)
					self.assertEqual(mix_node["name"], "NODE-MGR-MIX-ON")

				# Disabled hierarchy node -> MUST NOT grant `can_transfer_owner` or `leader`
				frappe.session.user = "mgr.disabled@crm.vn"
				dis_ctx = cskh_context.build_context(
					frappe._dict(boot={}), route="/cskh/my-customers", title="Test"
				)
				self.assertFalse(dis_ctx.cskh_capabilities["can_transfer_owner"], f"cache={cache_active}")
				self.assertFalse(dis_ctx.cskh_capabilities["leader"], f"cache={cache_active}")
				self.assertEqual(dis_ctx.cskh_capabilities["leader_root_team"], "", f"cache={cache_active}")
				self.assertFalse(dis_ctx.cskh_capabilities["can_revoke"], f"cache={cache_active}")
				self.assertFalse(dis_ctx.cskh_capabilities["can_revoke_owner"], f"cache={cache_active}")

				# Mixed disabled + enabled nodes -> selects enabled node and grants `can_transfer_owner`
				frappe.session.user = "mgr.mixed@crm.vn"
				mix_ctx = cskh_context.build_context(
					frappe._dict(boot={}), route="/cskh/my-customers", title="Test"
				)
				self.assertTrue(mix_ctx.cskh_capabilities["can_transfer_owner"], f"cache={cache_active}")
				self.assertTrue(mix_ctx.cskh_capabilities["leader"], f"cache={cache_active}")
				self.assertEqual(
					mix_ctx.cskh_capabilities["leader_root_team"], "NODE-MGR-MIX-ON", f"cache={cache_active}"
				)
				self.assertFalse(mix_ctx.cskh_capabilities["can_revoke"], f"cache={cache_active}")

				# Enabled manager node -> grants `can_transfer_owner`
				frappe.session.user = "mgr.north@crm.vn"
				en_ctx = cskh_context.build_context(
					frappe._dict(boot={}), route="/cskh/my-customers", title="Test"
				)
				self.assertTrue(en_ctx.cskh_capabilities["can_transfer_owner"], f"cache={cache_active}")
				self.assertEqual(en_ctx.cskh_capabilities["leader_root_team"], "NODE-MGR-N")

				# Admin -> grants both `can_transfer_owner` and `can_revoke` / `can_revoke_owner`
				frappe.session.user = "admin@crm.vn"
				adm_ctx = cskh_context.build_context(
					frappe._dict(boot={}), route="/cskh/my-customers", title="Test"
				)
				self.assertTrue(adm_ctx.cskh_capabilities["can_transfer_owner"])
				self.assertTrue(adm_ctx.cskh_capabilities["can_revoke"])
				self.assertTrue(adm_ctx.cskh_capabilities["can_revoke_owner"])

	def test_t1c_my_customers_preserves_legacy_7d_target_and_syncs_can_revoke(self) -> None:
		"""my-customers list (`read_model` -> `p2-api.js` -> `my-customers.js`) must preserve `legacy_7d_rule` / `target_workdays = 7` and sync `can_revoke` capability with `read_model`."""
		import json
		import shutil
		import subprocess

		from crm_cskh.services import read_model

		node_bin = shutil.which("node")
		self.assertTrue(node_bin, "Node.js is required for runtime JS regression checks.")

		# Ensure `legacy_7d_rule` column exists on SQLite `tabCSKH Work Item`
		try:
			self.h.conn.execute(
				"alter table `tabCSKH Work Item` add column `legacy_7d_rule` integer default 0"
			)
		except Exception:
			pass
		self.h.conn.commit()
		runtime_cache.clear_all_local_caches()

		l_leg_7 = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "CRM-LEAD-LEG-7",
				"lead_name": "NLĐ Legacy 7 Ngày",
				"first_name": "NLĐ Legacy 7 Ngày",
				"mobile_no": "+84919111222",
				"source": "Facebook Ads",
				"status": "Working",
				"cskh_do_not_contact": 0,
			}
		).insert()
		wi_leg_7 = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-LEG-7-EXPLICIT",
				"lead": l_leg_7.name,
				"campaign": "CAMP-MKT-01",
				"status": "in_progress",
				"revision": 1,
				"assigned_to": "staff.a@crm.vn",
				"worker_stage": "working_care",
				"workdays_completed": 7,
				"target_workdays": 7,
				"legacy_7d_rule": 1,
			}
		).insert()

		l_leg_null = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "CRM-LEAD-LEG-NULL",
				"lead_name": "NLĐ Legacy Target Null",
				"first_name": "NLĐ Legacy Target Null",
				"mobile_no": "+84919111333",
				"source": "Facebook Ads",
				"status": "Working",
				"cskh_do_not_contact": 0,
			}
		).insert()
		wi_leg_null = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-LEG-7-NULL",
				"lead": l_leg_null.name,
				"campaign": "CAMP-MKT-01",
				"status": "in_progress",
				"revision": 1,
				"assigned_to": "staff.a@crm.vn",
				"worker_stage": "working_care",
				"workdays_completed": 6,
				"target_workdays": None,
				"legacy_7d_rule": 1,
			}
		).insert()

		l_std_8 = self.h.make_doc(
			{
				"doctype": "CRM Lead",
				"name": "CRM-LEAD-STD-8",
				"lead_name": "NLĐ Chuẩn 8 Ngày",
				"first_name": "NLĐ Chuẩn 8 Ngày",
				"mobile_no": "+84919111444",
				"source": "TikTok Ads",
				"status": "Working",
				"cskh_do_not_contact": 0,
			}
		).insert()
		wi_std_8 = self.h.make_doc(
			{
				"doctype": "CSKH Work Item",
				"name": "WI-STD-8-DAYS",
				"lead": l_std_8.name,
				"campaign": "CAMP-MKT-01",
				"status": "in_progress",
				"revision": 1,
				"assigned_to": "staff.a@crm.vn",
				"worker_stage": "working_care",
				"workdays_completed": 7,
				"target_workdays": 8,
				"legacy_7d_rule": 0,
			}
		).insert()

		# 1. Verify server-side `read_model.list_work_items` & `get_work_item_detail`
		frappe.session.user = "admin@crm.vn"
		rm_list = read_model.list_work_items(actor="admin@crm.vn", page_size=50)
		by_wi = {item["work_item"]: item for item in rm_list["items"]}
		self.assertIn(wi_leg_7.name, by_wi)
		self.assertIn(wi_leg_null.name, by_wi)
		self.assertIn(wi_std_8.name, by_wi)

		self.assertTrue(by_wi[wi_leg_7.name]["legacy_7d_rule"])
		self.assertEqual(by_wi[wi_leg_7.name]["target_workdays"], 7)
		self.assertTrue(by_wi[wi_leg_7.name]["capabilities"]["can_revoke"])
		self.assertTrue(by_wi[wi_leg_7.name]["capabilities"]["can_revoke_owner"])

		self.assertTrue(by_wi[wi_leg_null.name]["legacy_7d_rule"])
		self.assertEqual(by_wi[wi_leg_null.name]["target_workdays"], 7)
		det_null = read_model.get_work_item_detail(wi_leg_null.name, actor="admin@crm.vn")
		self.assertTrue(det_null["work_item"]["legacy_7d_rule"])
		self.assertEqual(det_null["work_item"]["target_workdays"], 7)
		self.assertTrue(det_null["capabilities"]["can_revoke"])
		self.assertTrue(det_null["capabilities"]["can_revoke_owner"])

		self.assertFalse(by_wi[wi_std_8.name]["legacy_7d_rule"])
		self.assertEqual(by_wi[wi_std_8.name]["target_workdays"], 8)

		# 2. Verify client runtime (`p2-api.js` + `my-customers.js`) preserves legacy 7d & respects `read_model` `can_revoke`
		p2_api_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "p2-api.js")
		my_cust_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "my-customers.js")

		# Build two `can_revoke`-only rows (omitting `can_revoke_owner` to prove `can_revoke` from `read_model` is the source of truth)
		scope_items = [
			dict(by_wi[wi_leg_7.name]),
			dict(by_wi[wi_leg_null.name]),
			dict(by_wi[wi_std_8.name]),
			{
				"work_item": "WI-REV-DENY",
				"lead": "CRM-LEAD-REV-DENY",
				"display_name": "NLĐ Không Cho Revoke",
				"phone": "0919222111",
				"campaign": "CAMP-MKT-01",
				"assigned_to": "staff.a@crm.vn",
				"status": "in_progress",
				"work_item_status": "in_progress",
				"worker_stage": "consulting",
				"workdays_completed": 0,
				"target_workdays": 8,
				"legacy_7d_rule": False,
				"capabilities": {"can_transfer_owner": True, "can_revoke": False},
			},
			{
				"work_item": "WI-REV-ALLOW",
				"lead": "CRM-LEAD-REV-ALLOW",
				"display_name": "NLĐ Cho Revoke",
				"phone": "0919222222",
				"campaign": "CAMP-MKT-01",
				"assigned_to": "staff.a@crm.vn",
				"status": "in_progress",
				"work_item_status": "in_progress",
				"worker_stage": "consulting",
				"workdays_completed": 0,
				"target_workdays": 8,
				"legacy_7d_rule": False,
				"capabilities": {"can_transfer_owner": True, "can_revoke": True},
			},
		]
		scope_payload_json = json.dumps(
			{"scope": "all", "items": scope_items, "total": len(scope_items)},
			default=str,
			ensure_ascii=False,
		)

		runner_js = r"""
const fs = require('fs');
const vm = require('vm');
const p2ApiCode = fs.readFileSync(process.argv[1], 'utf8');
const myCustCode = fs.readFileSync(process.argv[2], 'utf8');
const scopeResp = JSON.parse(process.argv[3]);

function makeNode(tag, attrs = {}) {
  const n = {
    nodeType: 1,
    tagName: String(tag).toUpperCase(),
    id: attrs.id || '',
    className: attrs.class || '',
    textContent: attrs.text !== undefined ? String(attrs.text) : '',
    value: attrs.value !== undefined ? String(attrs.value) : '',
    href: attrs.href || '',
    hidden: false,
    disabled: false,
    children: [],
    listeners: {},
    attrs: Object.assign({}, attrs),
    options: [],
    style: {},
    classList: {
      add(c) { if (!n.className.split(/\s+/).includes(c)) n.className = (n.className + ' ' + c).trim(); },
      remove(c) { n.className = n.className.split(/\s+/).filter(x => x && x !== c).join(' '); }
    },
    getAttribute(k) { return n.attrs[k] || null; },
    setAttribute(k, v) { n.attrs[k] = String(v); },
    appendChild(c) { if (c) { n.children.push(c); if (c.tagName === 'OPTION') n.options.push(c); } return c; },
    addEventListener(ev, fn) { (n.listeners[ev] = n.listeners[ev] || []).push(fn); },
    querySelectorAll() { return []; },
    closest() { return null; },
    findAll(pred, out = []) {
      if (pred(n)) out.push(n);
      for (const c of n.children) if (c && c.findAll) c.findAll(pred, out);
      return out;
    },
    allText() {
      const parts = [];
      if (n.textContent) parts.push(n.textContent);
      for (const c of n.children) if (c && c.allText) parts.push(c.allText());
      return parts.join(' ');
    }
  };
  return n;
}

(async () => {
  const byId = {};
  [
    'mine-loading', 'mine-alert', 'mine-empty', 'mine-table', 'mine-rows', 'mine-range',
    'mine-scope-card', 'mine-scope-loading', 'mine-scope-empty', 'mine-scope-table',
    'mine-scope-rows', 'mine-scope-range', 'mine-detail-card', 'mine-detail',
    'mine-search-wrap', 'mine-filter-chips', 'mine-scope-care-wrap', 'mine-campaign',
    'mine-sort', 'mine-care-filter', 'mine-scope-care-filter', 'mine-search', 'mine-scope-owner'
  ].forEach(id => { byId[id] = makeNode('div', { id }); });
  ['mine-refresh', 'mine-prev', 'mine-next', 'mine-scope-prev', 'mine-scope-next', 'mine-detail-close'].forEach(id => {
    byId[id] = makeNode('button', { id });
  });

  const cskh = {
    capabilities: () => ({ admin: true, leader: true, pii: true, can_transfer_owner: true, can_revoke: true }),
    currentUser: () => 'admin@crm.vn',
    t: (k) => k,
    el: (tag, attrs, children) => {
      const node = makeNode(tag, attrs || {});
      (children || []).forEach(c => {
        if (c === null || c === undefined) return;
        if (typeof c === 'string' || typeof c === 'number') node.appendChild(makeNode('span', { text: String(c) }));
        else node.appendChild(c);
      });
      return node;
    },
    clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
    stateBadge: (s) => 'b-' + s,
    workItemStateLabel: (s) => s,
    workerStageLabel: (s) => s,
    outcomeLabel: (_c, l) => l || '—',
    dueStateLabel: (s) => s,
    maskPhone: (p) => p,
    formatPhone: (p) => p,
    nationalPhone: (p) => p,
    formatDate: (d) => d || '—',
    formatDateOnly: (d) => d || '—',
    uuid: () => 'uuid-mc',
    sequencer: () => { let v = 0; return { next: () => ++v, current: () => v }; },
    pager: () => ({ page: () => 1, setTotal() {}, render() {}, goto() {} }),
    alert: () => {},
    renderError: () => {},
    get: async (ep, params) => {
      if (ep === 'crm_cskh.api.workflow.list_work_items') {
        if (params && params.scope === 'self') return { scope: 'self', items: scopeResp.items.slice(0, 3), total: 3 };
        return scopeResp;
      }
      if (ep === 'crm_cskh.api.dashboard.campaigns') return { campaigns: [] };
      return { items: [], total: 0 };
    },
    post: async () => ({ status: 'ok' })
  };

  const ctx = {
    window: { cskh, location: { search: '' } },
    document: {
      getElementById: (id) => byId[id] || (byId[id] = makeNode('div', { id })),
      createElement: (t) => makeNode(t, {})
    },
    cskh,
    console,
    Promise,
    setTimeout,
    clearTimeout
  };
  vm.runInNewContext(p2ApiCode, ctx);
  ctx.cskhP2Api = ctx.window.cskhP2Api;

  const normLegExplicit = ctx.cskhP2Api.normalizeWorkItemRow(scopeResp.items[0]);
  const normLegNull = ctx.cskhP2Api.normalizeWorkItemRow(scopeResp.items[1]);
  const normStd8 = ctx.cskhP2Api.normalizeWorkItemRow(scopeResp.items[2]);
  const normRevDeny = ctx.cskhP2Api.normalizeWorkItemRow(scopeResp.items[3]);
  const normRevAllow = ctx.cskhP2Api.normalizeWorkItemRow(scopeResp.items[4]);

  vm.runInNewContext(myCustCode, ctx);
  await new Promise(r => setTimeout(r, 40));

  const scopeRowSummary = byId['mine-scope-rows'].children.map(tr => {
    const nameText = tr.children[0] ? tr.children[0].allText() : '';
    const hasCls = (n, cls) => Boolean(n && n.className && n.className.split(/\s+/).includes(cls));
    const dots = tr.findAll(n => hasCls(n, 'cskh-workday-dot')).length;
    const doneDots = tr.findAll(n => hasCls(n, 'cskh-workday-dot') && hasCls(n, 'is-done')).length;
    const captionNode = tr.findAll(n => hasCls(n, 'cskh-workday-caption'))[0];
    const buttons = tr.findAll(n => n.tagName === 'BUTTON').map(b => b.textContent);
    return { nameText, dots, doneDots, caption: captionNode ? captionNode.textContent : '', buttons };
  });

  console.log(JSON.stringify({
    norm: {
      legExplicit: { legacy: normLegExplicit.legacy_7d_rule, target: normLegExplicit.target_workdays, canRevoke: normLegExplicit.capabilities.can_revoke, canRevokeOwner: normLegExplicit.capabilities.can_revoke_owner },
      legNull: { legacy: normLegNull.legacy_7d_rule, target: normLegNull.target_workdays },
      std8: { legacy: normStd8.legacy_7d_rule, target: normStd8.target_workdays },
      revDeny: { canRevoke: normRevDeny.capabilities.can_revoke, canRevokeOwner: normRevDeny.capabilities.can_revoke_owner },
      revAllow: { canRevoke: normRevAllow.capabilities.can_revoke, canRevokeOwner: normRevAllow.capabilities.can_revoke_owner }
    },
    scopeRowSummary
  }));
})();
"""
		proc = subprocess.run(
			[node_bin, "-e", runner_js, p2_api_path, my_cust_path, scope_payload_json],
			capture_output=True,
			text=True,
			encoding="utf-8",
		)
		self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
		out = json.loads(proc.stdout.strip().splitlines()[-1])

		# Normalization invariants
		self.assertTrue(out["norm"]["legExplicit"]["legacy"])
		self.assertEqual(out["norm"]["legExplicit"]["target"], 7)
		self.assertTrue(out["norm"]["legExplicit"]["canRevoke"])
		self.assertTrue(out["norm"]["legExplicit"]["canRevokeOwner"])
		self.assertTrue(out["norm"]["legNull"]["legacy"])
		self.assertEqual(out["norm"]["legNull"]["target"], 7)
		self.assertFalse(out["norm"]["std8"]["legacy"])
		self.assertEqual(out["norm"]["std8"]["target"], 8)
		self.assertFalse(out["norm"]["revDeny"]["canRevoke"])
		self.assertFalse(out["norm"]["revDeny"]["canRevokeOwner"])
		self.assertTrue(out["norm"]["revAllow"]["canRevoke"])
		self.assertTrue(out["norm"]["revAllow"]["canRevokeOwner"])

		# Rendered DOM invariants
		rows_by_name = {r["nameText"]: r for r in out["scopeRowSummary"]}
		leg_row = rows_by_name["NLĐ Legacy 7 Ngày"]
		self.assertEqual(leg_row["dots"], 7)
		self.assertEqual(leg_row["doneDots"], 7)
		self.assertIn("7/7", leg_row["caption"])
		self.assertIn("Legacy 7d", leg_row["caption"])
		self.assertNotIn("cần ≥ 8 ngày", leg_row["caption"])

		leg_null_row = rows_by_name["NLĐ Legacy Target Null"]
		self.assertEqual(leg_null_row["dots"], 7)
		self.assertEqual(leg_null_row["doneDots"], 6)
		self.assertIn("6/7", leg_null_row["caption"])
		self.assertIn("Legacy 7d", leg_null_row["caption"])

		std_row = rows_by_name["NLĐ Chuẩn 8 Ngày"]
		self.assertEqual(std_row["dots"], 8)
		self.assertEqual(std_row["doneDots"], 7)
		self.assertIn("Chưa đạt > 7 ngày — cần ≥ 8 ngày", std_row["caption"])

		deny_row = rows_by_name["NLĐ Không Cho Revoke"]
		self.assertNotIn("Revoke", deny_row["buttons"])
		allow_row = rows_by_name["NLĐ Cho Revoke"]
		self.assertIn("Revoke", allow_row["buttons"])

	def test_t1c_legacy_campaign_edit_empty_target_workdays_errors_without_silent_upgrade(self) -> None:
		"""Editing a legacy campaign when `target_workdays` is cleared to empty must raise a validation error in UI & API — never silently upgrading from `7` to `8`."""
		import json
		import shutil
		import subprocess

		from crm_cskh.api import campaigns as campaigns_api

		node_bin = shutil.which("node")
		self.assertTrue(node_bin, "Node.js is required for runtime JS regression checks.")

		campaigns_js_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "campaigns.js")
		runner_js = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');

function makeNode(tag, attrs = {}) {
  const n = {
    tagName: String(tag).toUpperCase(),
    id: attrs.id || '',
    value: attrs.value !== undefined ? String(attrs.value) : '',
    textContent: attrs.text !== undefined ? String(attrs.text) : '',
    checked: !!attrs.checked,
    disabled: false,
    hidden: false,
    min: attrs.min || '',
    children: [],
    listeners: {},
    attrs: Object.assign({}, attrs),
    options: [],
    style: {},
    getAttribute(k) { return n.attrs[k] || null; },
    setAttribute(k, v) { n.attrs[k] = String(v); if (k === 'min') n.min = String(v); },
    appendChild(c) { if (c) { n.children.push(c); if (c.tagName === 'OPTION') n.options.push(c); } return c; },
    addEventListener(ev, fn) { (n.listeners[ev] = n.listeners[ev] || []).push(fn); },
    scrollIntoView() {},
    async trigger(ev) {
      if (ev === 'click' && typeof n.onclick === 'function') await n.onclick({ preventDefault() {} });
      for (const fn of (n.listeners[ev] || [])) await fn({ preventDefault() {} });
    },
    findAll(pred, out = []) {
      if (pred(n)) out.push(n);
      for (const c of n.children) if (c && c.findAll) c.findAll(pred, out);
      return out;
    }
  };
  if (typeof attrs.onclick === 'function') n.onclick = attrs.onclick;
  return n;
}

const byId = {};
[
  'campaign-form-title', 'campaign-create', 'campaign-cancel-edit', 'campaign-alert',
  'campaign-code', 'campaign-title', 'campaign-description', 'campaign-status', 'campaign-team',
  'campaign-factory', 'campaign-iz', 'campaign-criteria', 'campaign-target-workdays',
  'campaign-allow-self-sourced', 'campaign-legacy-target-notice', 'campaign-upgrade-target-btn',
  'campaign-list', 'campaign-empty', 'campaign-loading', 'campaign-refresh', 'campaign-range',
  'campaign-prev', 'campaign-next', 'rule-campaign', 'rule-list', 'rule-empty', 'rule-loading',
  'rule-add', 'rule-alert', 'run-campaign', 'run-list', 'run-empty', 'run-loading', 'run-range',
  'run-prev', 'run-next', 'run-refresh', 'run-lookup-id', 'run-lookup-btn', 'run-lookup-result'
].forEach(id => { byId[id] = makeNode('div', { id }); });
byId['campaign-target-workdays'].value = '8';
byId['campaign-target-workdays'].min = '8';
byId['campaign-status'].value = 'Active';
byId['campaign-legacy-target-notice'].hidden = true;
byId['campaign-cancel-edit'].hidden = true;

const postCalls = [];
const alerts = [];
const cskh = {
  capabilities: () => ({ admin: true, pii: true }),
  t: (k) => k,
  el: (tag, attrs, children) => {
    const node = makeNode(tag, attrs || {});
    (children || []).forEach(c => {
      if (c === null || c === undefined) return;
      if (typeof c === 'string') node.appendChild(makeNode('span', { text: c }));
      else node.appendChild(c);
    });
    return node;
  },
  clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
  alert: (_box, kind, msg) => alerts.push({ kind, msg }),
  renderError: (_box, err) => alerts.push({ kind: 'error', msg: String(err) }),
  stateBadge: (s) => 'b-' + s,
  campaignStatusLabel: (s) => s,
  formatNumber: (v) => String(v || 0),
  formatDate: (d) => d || '—',
  uuid: () => 'u1',
  sequencer: () => { let v = 0; return { next: () => ++v, current: () => v }; },
  pager: () => ({ page: () => 1, setTotal() {}, render() {}, goto() {} }),
  get: async (ep) => {
    if (ep === 'crm_cskh.api.campaigns.list') {
      return {
        items: [
          {
            campaign: 'CAMP-LEG-7',
            code: 'CAMP-LEG-7',
            title: 'Chiến dịch Cũ 7 Ngày',
            status: 'Active',
            target_workdays: 7,
            allow_self_sourced: 1,
            rule_version: 1,
            queued: 0,
            assigned: 0
          }
        ],
        total: 1
      };
    }
    return { items: [], total: 0, rules: [] };
  },
  post: async (ep, payload) => {
    postCalls.push({ ep, payload });
    return { status: 'ok' };
  }
};
const ctx = {
  window: { cskh },
  document: {
    getElementById: (id) => byId[id] || (byId[id] = makeNode('div', { id })),
    createElement: (t) => makeNode(t, {})
  },
  cskh,
  console,
  Promise,
  setTimeout,
  clearTimeout
};
vm.runInNewContext(code, ctx);
(async () => {
  await new Promise(r => setTimeout(r, 30));
  const editBtn = byId['campaign-list'].findAll(n => n.tagName === 'BUTTON' && n.textContent === 'Edit campaign')[0];
  await editBtn.trigger('click');
  const valOnEdit = byId['campaign-target-workdays'].value;
  alerts.length = 0;

  // Clear `target_workdays` to empty string -> must warn and block POST (no silent 7 -> 8 upgrade!)
  byId['campaign-target-workdays'].value = '';
  await byId['campaign-create'].trigger('click');
  const postsAfterEmpty = postCalls.length;
  const alertsAfterEmpty = alerts.slice();

  // Clear `target_workdays` to whitespace -> must also warn and block POST
  byId['campaign-target-workdays'].value = '   ';
  await byId['campaign-create'].trigger('click');
  const postsAfterSpaces = postCalls.length;
  const alertsAfterSpaces = alerts.slice();

  console.log(JSON.stringify({ valOnEdit, postsAfterEmpty, alertsAfterEmpty, postsAfterSpaces, alertsAfterSpaces }));
})();
"""
		proc = subprocess.run(
			[node_bin, "-e", runner_js, campaigns_js_path],
			capture_output=True,
			text=True,
			encoding="utf-8",
		)
		self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
		out = json.loads(proc.stdout.strip().splitlines()[-1])
		self.assertEqual(out["valOnEdit"], "7")
		self.assertEqual(out["postsAfterEmpty"], 0)
		self.assertEqual(len(out["alertsAfterEmpty"]), 1)
		self.assertEqual(out["alertsAfterEmpty"][0]["kind"], "warning")
		self.assertEqual(out["postsAfterSpaces"], 0)
		self.assertEqual(len(out["alertsAfterSpaces"]), 2)
		self.assertEqual(out["alertsAfterSpaces"][1]["kind"], "warning")

		# Server API guard: explicit empty string on legacy campaign edit raises InvalidRequest and keeps 7
		self.h.make_doc(
			{
				"doctype": "CSKH Campaign",
				"name": "CAMP-LEG-EMPTY-API",
				"code": "CAMP-LEG-EMPTY-API",
				"title": "Chiến dịch Legacy API",
				"status": "Active",
				"target_workdays": 7,
				"rule_version": 1,
			}
		).insert()
		frappe.session.user = "admin@crm.vn"
		with self.assertRaises(InvalidRequest):
			campaigns_api.save(
				campaign="CAMP-LEG-EMPTY-API",
				code="CAMP-LEG-EMPTY-API",
				title="Chiến dịch Legacy API (Updated)",
				status="Active",
				target_workdays="",
			)
		self.assertEqual(
			int(frappe.db.get_value("CSKH Campaign", "CAMP-LEG-EMPTY-API", "target_workdays")),
			7,
		)
		# Omitting `target_workdays` (`None`) preserves legacy 7 untouched
		res_ok = campaigns_api.save(
			campaign="CAMP-LEG-EMPTY-API",
			code="CAMP-LEG-EMPTY-API",
			title="Chiến dịch Legacy API (Preserved)",
			status="Active",
			target_workdays=None,
		)
		self.assertEqual(res_ok["target_workdays"], 7)
		self.assertEqual(
			int(frappe.db.get_value("CSKH Campaign", "CAMP-LEG-EMPTY-API", "target_workdays")),
			7,
		)

	def test_f_p4_wc_marketing_only_outage_and_bod_dom_zero_record_ids(self) -> None:
		"""Verify `worker-overview.js` handles Marketing-only API outages (while Worker Overview returns 200) cleanly on both refresh and initial load, and renders 0 record IDs in BOD DOM."""
		import json
		import shutil
		import subprocess

		node_bin = shutil.which("node")
		self.assertIsNotNone(node_bin, "Node.js is required for worker-overview.js runtime verification")

		overview_js_path = os.path.abspath(
			os.path.join(os.path.dirname(__file__), "..", "public", "cskh", "worker-overview.js")
		)
		runner_js = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');

function makeNode(tag, attrs = {}) {
  const classes = new Set(String(attrs.class || '').split(/\s+/).filter(Boolean));
  const attributes = {};
  for (const [k, v] of Object.entries(attrs)) {
    if (k !== 'class' && k !== 'text' && k !== 'onclick' && v !== undefined && v !== null) attributes[k] = String(v);
  }
  const node = {
    tagName: String(tag || 'div').toUpperCase(),
    id: attrs.id || '',
    hidden: Boolean(attrs.hidden),
    disabled: Boolean(attrs.disabled),
    value: attrs.value !== undefined ? String(attrs.value) : '',
    textContent: attrs.text !== undefined ? String(attrs.text) : '',
    style: {},
    children: [],
    listeners: {},
    classList: {
      add: c => classes.add(c),
      remove: c => classes.delete(c),
      contains: c => classes.has(c),
    },
    get className() { return Array.from(classes).join(' '); },
    set className(v) {
      classes.clear();
      String(v || '').split(/\s+/).filter(Boolean).forEach(c => classes.add(c));
    },
    get innerText() {
      if (this.hidden) return '';
      const ch = this.children.map(c => c.innerText || '').filter(Boolean).join(' ');
      return [this.textContent, ch].filter(Boolean).join(' ').trim();
    },
    setAttribute(k, v) { attributes[k] = String(v); if (k === 'hidden') this.hidden = true; },
    getAttribute(k) { return k === 'class' ? this.className : (Object.prototype.hasOwnProperty.call(attributes, k) ? attributes[k] : null); },
    removeAttribute(k) { delete attributes[k]; if (k === 'hidden') this.hidden = false; },
    appendChild(child) { if (child) this.children.push(child); return child; },
    remove() {},
    scrollIntoView() {},
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    async click() {
      if (typeof this.onclick === 'function') await this.onclick({ stopPropagation() {}, preventDefault() {} });
      for (const fn of (this.listeners.click || [])) await fn({ stopPropagation() {}, preventDefault() {} });
    },
    findAll(pred, out = []) {
      if (pred(this)) out.push(this);
      for (const c of this.children) if (c && c.findAll) c.findAll(pred, out);
      return out;
    },
  };
  if (typeof attrs.onclick === 'function') node.onclick = attrs.onclick;
  return node;
}

async function mountOverview({ caps, mktPrimaryFail, mktFallbackFail, bodItems }) {
  const byId = {};
  const add = (t, id, hidden = false) => { const n = makeNode(t, { id, hidden }); byId[id] = n; return n; };
  const root = add('section', 'care-overview', false);
  root.appendChild(add('div', 'care-status', false));
  const dataWrap = root.appendChild(add('div', 'care-data', true));
  dataWrap.appendChild(add('div', 'care-bod-banner', true));
  const acc = dataWrap.appendChild(add('section', 'care-acceptance-card', false));
  acc.appendChild(add('button', 'care-refresh', false));
  acc.appendChild(add('div', 'care-accept-alert', false));
  acc.appendChild(add('div', 'care-accept-summary', false));
  acc.appendChild(add('div', 'care-accept-staff', true));
  acc.appendChild(add('div', 'mkt-drilldown-card', true));
  acc.appendChild(add('div', 'mkt-record-drawer', true));
  acc.appendChild(add('div', 'mkt-funnel-box', false));
  acc.appendChild(add('div', 'mkt-cohort-summary', false));
  acc.appendChild(add('div', 'mkt-source-chart-box', false));
  acc.appendChild(add('div', 'mkt-bottom-operational-grid', false));
  acc.appendChild(add('div', 'care-accept-lists', true));
  for (const id of ['care-role', 'care-scope', 'care-day', 'care-updated']) dataWrap.appendChild(add('span', id, false));
  dataWrap.appendChild(add('p', 'care-tz-note', true));
  dataWrap.appendChild(add('div', 'care-empty', true));
  dataWrap.appendChild(add('div', 'care-metrics', true));

  let pFail = Boolean(mktPrimaryFail);
  let fbFail = Boolean(mktFallbackFail);
  let wo200 = 0;

  const cskh = {
    capabilities: () => caps,
    t: s => s,
    el: (tag, attrs, children) => {
      const n = makeNode(tag, attrs || {});
      if (n.id) byId[n.id] = n;
      (children || []).forEach(c => {
        if (c === null || c === undefined) return;
        if (typeof c === 'string' || typeof c === 'number') n.appendChild(makeNode('span', { text: String(c) }));
        else n.appendChild(c);
      });
      return n;
    },
    clear: n => { if (n) { n.children = []; n.textContent = ''; } },
    formatNumber: v => String(v || 0),
    formatDate: d => String(d || '2026-12-03 08:00'),
    formatDateOnly: d => String(d || '2026-12-03'),
    scopeLabel: s => s,
    errorText: c => c,
    serverNow: () => new Date('2026-12-03T01:00:00Z'),
    dateKeyInTz: () => '2026-12-03',
    loadPersistedFilters: (_k, def) => Object.assign({}, def),
    savePersistedFilters: () => {},
    get: async ep => {
      if (ep === 'crm_cskh.api.worker_overview.get_overview') {
        wo200 += 1;
        return {
          scope: caps.bod ? 'all' : 'self',
          as_of: '2026-12-03T08:00:00+07:00',
          timezone: { site: 'Asia/Ho_Chi_Minh', effective: 'Asia/Ho_Chi_Minh' },
          day: { date: '2026-12-03' },
          workload: { active: 60, contact_records: 55, unattempted: 49, attempted: 11, connected: 4 },
          callbacks: { open: 3, overdue: 1, today: 2 },
          bottlenecks: { on_hold: 0, active_assignees: 1, assignees_with_unattempted: 1, assignees_with_overdue: 1 },
          do_not_contact: 2,
          sla: { pending: 50, overdue: 1 },
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.get_cskh_overview') {
        if (pFail) { const e = new Error('Primary Mkt 500'); e.status = 500; throw e; }
        return {
          allow_pii: Boolean(caps.pii),
          summary_cards: {
            active_cycles_now: { value: 57 },
            uncontacted_active_cycles_now: { value: 46 },
            cycles_opened_in_period: { value: 60 },
            distinct_workers_contacted_in_period: { value: 11 },
            contact_logs_in_period: { value: 11 },
            tasks_overdue_now: { value: 1 },
          },
          per_cskh_rows: [{ staff_user: 'staff.a@crm.vn', active_cycles_now: 57, uncontacted_active_cycles_now: 46, cycles_opened_in_period: 60, contact_logs_in_period: 11 }],
          upcoming_interviews: bodItems || [],
          workday_monitoring_list: bodItems || [],
          recent_contact_logs: bodItems || [],
        };
      }
      if (ep === 'crm_cskh.api.worker_marketing_ui.marketing_overview') {
        if (fbFail) { const e = new Error('Fallback Mkt 500'); e.status = 500; throw e; }
        return {};
      }
      if (ep === 'crm_cskh.api.marketing_crm.get_marketing_drilldown') {
        return { allow_pii: Boolean(caps.pii), total: (bodItems || []).length, page: 1, page_size: 20, items: bodItems || [] };
      }
      return { cohort_totals: { N: 0, A: 0, B: 0, C: 0, D: 0, reconciled: true }, rates: {}, per_cskh_cohort_rows: [] };
    },
  };

  vm.runInNewContext(code, {
    window: { location: { href: 'http://localhost/cskh', pathname: '/cskh', search: '' }, history: { replaceState: () => {} }, setInterval: () => 1, addEventListener: () => {} },
    document: { hidden: false, body: root, getElementById: id => byId[id] || null, createElement: t => makeNode(t), createElementNS: (_n, t) => makeNode(t), addEventListener: () => {} },
    URL, URLSearchParams, cskh, Promise, Date, Math, Number, String, Boolean, Object, Array,
  });
  await new Promise(r => setTimeout(r, 30));
  return { byId, root, getWo200: () => wo200, setMktFail: (p, fb) => { pFail = p; fbFail = fb; } };
}

(async () => {
  // 1. Initial Marketing-only failure while Worker Overview returns 200 -> error & 0 fake cards
  const initFail = await mountOverview({ caps: { pii: true, staff: true }, mktPrimaryFail: true, mktFallbackFail: true });
  const initCards = initFail.byId['care-accept-summary'].findAll(n => n.classList.contains('mkt-kpi-card'));

  // 2. Refresh Marketing-only failure while Worker Overview returns 200 -> retains snapshot & data-stale=1
  const okThenFail = await mountOverview({ caps: { pii: true, staff: true }, mktPrimaryFail: false, mktFallbackFail: false });
  const snapBefore = okThenFail.byId['care-accept-summary'].innerText;
  okThenFail.setMktFail(true, true);
  await okThenFail.byId['care-refresh'].click();
  await new Promise(r => setTimeout(r, 20));

  // 3. BOD redacted items (`worker_code: null, lead: null, work_item: null, attempt_id: null`) -> `#1, #2` & 'NLĐ'
  const redactedRows = [
    { row_index: 1, worker_code: null, lead: null, work_item: null, attempt_id: null, worker_name: null, primary_phone: null, worker_stage: 'consulting', cycle_source_group: 'facebook_ads', confirmed_workdays: 3 },
    { row_index: 2, worker_code: null, lead: null, work_item: null, attempt_id: null, worker_name: null, primary_phone: null, worker_stage: 'new_contact', cycle_source_group: 'tiktok_ads', confirmed_workdays: 0 },
  ];
  const bodView = await mountOverview({ caps: { pii: false, bod: true }, mktPrimaryFail: false, mktFallbackFail: false, bodItems: redactedRows });
  const bodKpis = bodView.byId['care-accept-summary'].findAll(n => n.classList.contains('mkt-kpi-card'));
  await bodKpis[1].click();
  await new Promise(r => setTimeout(r, 20));

  console.log(JSON.stringify({
    initWo200: initFail.getWo200(),
    initHidden: initFail.byId['care-data'].hidden && initFail.byId['care-acceptance-card'].hidden,
    initCardCount: initCards.length,
    initIsError: initFail.byId['care-status'].className.includes('is-error'),
    refreshWo200: okThenFail.getWo200(),
    refreshStale: okThenFail.byId['care-data'].getAttribute('data-stale'),
    refreshRetained: okThenFail.byId['care-accept-summary'].innerText === snapBefore && snapBefore.includes('Đang chăm: 57'),
    bodHasNldLabel: bodView.byId['mkt-bottom-operational-grid'].innerText.includes('NLĐ'),
    bodDrillHasHash12: bodView.byId['mkt-drilldown-card'].innerText.includes('#1') && bodView.byId['mkt-drilldown-card'].innerText.includes('#2'),
    bodZeroLeaks: !bodView.root.innerText.includes('WKR-') && !bodView.root.innerText.includes('LEAD-') && !bodView.root.innerText.includes('WI-'),
  }));
})().catch(e => { console.error(e); process.exit(1); });
"""
		proc = subprocess.run(
			[node_bin, "-e", runner_js, overview_js_path],
			capture_output=True,
			text=True,
			encoding="utf-8",
		)
		self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
		out = json.loads(proc.stdout.strip().splitlines()[-1])
		self.assertEqual(out["initWo200"], 1)
		self.assertTrue(out["initHidden"])
		self.assertEqual(out["initCardCount"], 0)
		self.assertTrue(out["initIsError"])
		self.assertEqual(out["refreshWo200"], 2)
		self.assertEqual(out["refreshStale"], "1")
		self.assertTrue(out["refreshRetained"])
		self.assertTrue(out["bodHasNldLabel"])
		self.assertTrue(out["bodDrillHasHash12"])
		self.assertTrue(out["bodZeroLeaks"])

	def test_phan_cong_two_tab_assignment_sources_campaign_removal_and_compact_header(self) -> None:
		"""Verify `/cskh/phan-cong` 2-tab workspace, Campaign removal across Marketing UI, Pool/Import links, compact header & T1B API contract."""
		from crm_cskh import worker_care_strings
		from crm_cskh.www import cskh_context

		def _read(rel: str) -> str:
			with open(os.path.join(_APP_ROOT, "crm_cskh", rel), encoding="utf-8") as fh:
				return fh.read()

		# 1. Menu replaces `campaigns` with `assignments` (`/cskh/phan-cong`)
		nav_by_key = {item["key"]: item for item in cskh_context.NAV_ITEMS}
		self.assertIn("assignments", nav_by_key)
		self.assertNotIn("campaigns", nav_by_key)
		self.assertEqual(nav_by_key["assignments"]["route"], "/cskh/phan-cong")
		self.assertEqual(worker_care_strings.TRANSLATIONS.get("Assignment"), "Phân công")
		self.assertEqual(worker_care_strings.TRANSLATIONS.get("Assign records"), "Phân công hồ sơ")

		# 2. Compact top-right header in `_shell.html` & `cskh.css`
		shell_html = _read("templates/cskh/_shell.html")
		cskh_css = _read("public/cskh/cskh.css")
		self.assertIn('class="cskh-topbar-meta"', shell_html)
		self.assertIn('id="cskh-logout-btn"', shell_html)
		self.assertIn("cskh_user_html", shell_html)
		self.assertIn(".cskh-topbar-meta", cskh_css)
		self.assertIn(".cskh-assign-tabs", cskh_css)

		# 3. Campaign controls removed across all Marketing screens; Pool & Import point to `/cskh/phan-cong`
		assign_body = _read("templates/cskh/_assignments_body.html")
		phan_cong_html = _read("www/cskh/phan-cong.html")
		pool_html = _read("www/cskh/pool.html")
		import_html = _read("www/cskh/import.html")
		my_cust_html = _read("www/cskh/my-customers.html")
		callbacks_html = _read("www/cskh/callbacks.html")
		progress_html = _read("www/cskh/progress.html")
		dashboard_html = _read("www/cskh/dashboard.html")
		settings_html = _read("www/cskh/settings.html")
		pool_js = _read("public/cskh/pool.js")
		import_js = _read("public/cskh/import.js")

		self.assertIn("templates/cskh/_assignments_body.html", phan_cong_html)
		for tok in (
			'id="assign-tab-records"',
			'id="assign-tab-sources"',
			'id="assign-filter-source"',
			'id="assign-filter-batch"',
			'id="assign-staff-list"',
			'id="assign-submit-btn"',
			'id="sources-open-create-btn"',
			'id="source-create-name"',
			'id="source-create-group"',
			'id="source-create-error"',
		):
			self.assertIn(tok, assign_body)

		for forbidden_id, html_doc in (
			('id="pool-campaign"', pool_html),
			('id="import-campaign"', import_html),
			('id="intake-campaign"', my_cust_html),
			('id="intake-bulk-campaign"', my_cust_html),
			('id="mine-campaign"', my_cust_html),
			('id="cb-campaign"', callbacks_html),
			('id="prog-campaign"', progress_html),
			('id="dash-campaign"', dashboard_html),
			('value="Campaign"', settings_html),
		):
			self.assertNotIn(forbidden_id, html_doc)

		self.assertIn("/cskh/phan-cong", pool_html)
		self.assertIn("/cskh/phan-cong", pool_js)
		self.assertIn("/cskh/phan-cong", import_html)
		self.assertIn("/cskh/phan-cong", import_js)
		self.assertIn('id="import-lead-source"', import_html)
		self.assertIn("import-go-assign-batch", import_js)
		self.assertIn('id="assign-runs-card"', assign_body)
		self.assertIn('id="assign-runs-table"', assign_body)
		self.assertIn('id="assign-runs-actor-th"', assign_body)

		dashboard_js = _read("public/cskh/dashboard.js")
		self.assertNotIn("crm_cskh.api.dashboard.campaigns", dashboard_js)
		self.assertNotIn("crm_cskh.api.campaigns.rules", dashboard_js)

		index_html = _read("www/cskh/index.html")
		self.assertIn('value="other"', index_html)
		self.assertIn("Nguồn khác", index_html)

		# 4. Node VM runtime test of `p2-api.js` + `assignments.js` aligned with T1B endpoints (M3-01, M4-01, M4-03)
		import json
		import shutil
		import subprocess

		node_bin = shutil.which("node")
		self.assertTrue(node_bin, "Node.js is required for JS VM verification")
		p2_api_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "p2-api.js")
		assign_js_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "assignments.js")
		overview_js_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "worker-overview.js")
		pool_js_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "pool.js")
		dashboard_js_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "dashboard.js")
		vm_script = r"""
const fs = require('fs');
const vm = require('vm');
const p2ApiSrc = fs.readFileSync(process.argv[1], 'utf8');
const assignSrc = fs.readFileSync(process.argv[2], 'utf8');
const overviewSrc = fs.readFileSync(process.argv[3], 'utf8');
const poolSrc = fs.readFileSync(process.argv[4], 'utf8');
const dashboardSrc = fs.readFileSync(process.argv[5], 'utf8');

function makeEl(tag, attrs = {}) {
  const n = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: attrs.id || '',
    type: attrs.type || '',
    value: attrs.value !== undefined ? String(attrs.value) : '',
    hidden: !!attrs.hidden,
    disabled: !!attrs.disabled,
    checked: !!attrs.checked,
    indeterminate: false,
    className: attrs.class || '',
    textContent: attrs.text !== undefined ? String(attrs.text) : '',
    style: {},
    children: [],
    attrs: Object.assign({}, attrs),
    listeners: {},
    get options() {
      return n.findAll(c => c.tagName === 'OPTION');
    },
    classList: {
      add(c) { if (!n.className.split(/\s+/).includes(c)) n.className = (n.className + ' ' + c).trim(); },
      remove(c) { n.className = n.className.split(/\s+/).filter(x => x && x !== c).join(' '); },
      toggle(c, f) { const on = f === undefined ? !n.className.split(/\s+/).includes(c) : !!f; if (on) this.add(c); else this.remove(c); },
      contains(c) { return n.className.split(/\s+/).includes(c); },
    },
    setAttribute(k, v) { n.attrs[k] = String(v); },
    getAttribute(k) { return n.attrs[k] !== undefined ? n.attrs[k] : null; },
    removeAttribute(k) { delete n.attrs[k]; },
    appendChild(c) { if (c) n.children.push(c); return c; },
    remove() {},
    addEventListener(ev, fn) { (n.listeners[ev] = n.listeners[ev] || []).push(fn); },
    focus() {},
    scrollIntoView() {},
    click() { return n.trigger('click'); },
    querySelector(sel) {
      const m = /^option\[value="(.+)"\]$/.exec(sel);
      if (m) return n.findAll(c => c.tagName === 'OPTION' && c.value === m[1])[0] || null;
      return null;
    },
    async trigger(ev) {
      for (const fn of (n.listeners[ev] || [])) await fn({ preventDefault() {}, target: n });
      if (ev === 'click' && typeof n.onclick === 'function') await n.onclick({ preventDefault() {}, target: n });
    },
    findAll(pred, out = []) {
      if (pred(n)) out.push(n);
      for (const c of n.children) if (c && c.findAll) c.findAll(pred, out);
      return out;
    },
    allText() {
      const parts = [];
      if (n.textContent) parts.push(n.textContent);
      for (const c of n.children) if (c && c.allText) parts.push(c.allText());
      return parts.join(' ');
    },
  };
  if (typeof attrs.onclick === 'function') n.onclick = attrs.onclick;
  return n;
}

async function runRole(role) {
  const isBod = role === 'bod';
  const isAdmin = role === 'admin';
  const byId = {};
  const ids = [
    'assign-tab-records', 'assign-tab-sources', 'assign-pane-records', 'assign-pane-sources',
    'assign-tab-records-count', 'assign-tab-sources-count', 'assign-records-alert',
    'assign-readonly-banner', 'assign-filter-source', 'assign-filter-batch', 'assign-filter-state',
    'assign-filter-search', 'assign-batch-wrap', 'assign-state-wrap', 'assign-search-wrap',
    'assign-summary-metrics', 'assign-layout', 'assign-records-card', 'assign-batches-card',
    'assign-metric-total', 'assign-metric-selected', 'assign-metric-staff',
    'assign-records-loading', 'assign-records-empty', 'assign-records-table',
    'assign-records-rows', 'assign-check-all', 'assign-scope-mode', 'assign-limit-wrap',
    'assign-batch-limit', 'assign-dist-mode', 'assign-staff-loading', 'assign-staff-list',
    'assign-reason', 'assign-submit-summary', 'assign-submit-btn', 'assign-result-box',
    'assign-action-card', 'assign-records-range', 'assign-records-prev', 'assign-records-next',
    'assign-batches-loading', 'assign-batches-empty', 'assign-batches-table', 'assign-batches-rows',
    'assign-runs-card', 'assign-runs-refresh', 'assign-runs-alert', 'assign-runs-loading',
    'assign-runs-empty', 'assign-runs-table', 'assign-runs-rows', 'assign-runs-actor-th',
    'assign-runs-prev', 'assign-runs-range', 'assign-runs-next',
    'assign-refresh-records', 'assign-reset-filters', 'assign-select-page', 'assign-clear-selection',
    'sources-alert', 'sources-open-create-btn', 'sources-readonly-note', 'sources-create-panel',
    'sources-close-create-btn', 'source-create-cancel', 'sources-create-form', 'source-create-error',
    'source-create-name', 'source-create-group', 'source-create-submit', 'sources-search',
    'sources-filter-group', 'sources-loading', 'sources-empty', 'sources-table', 'sources-rows',
    'sources-refresh-btn'
  ];
  ids.forEach(id => { byId[id] = makeEl('div', { id }); });
  byId['assign-filter-state'].value = 'all_unassigned';
  byId['assign-scope-mode'].value = 'selected';
  byId['assign-dist-mode'].value = 'explicit_user';
  byId['sources-create-panel'].hidden = true;

  const sources = [
    { name: 'Facebook Ads', source_name: 'Facebook Ads', source_group: 'facebook_ads', source_group_label_vi: 'Quảng cáo Facebook', is_default_group_source: true },
    { name: 'Fanpage KCN VSIP', source_name: 'Fanpage KCN VSIP', source_group: 'facebook_ads', source_group_label_vi: 'Quảng cáo Facebook', is_default_group_source: false },
    { name: 'Nguồn khác', source_name: 'Nguồn khác', source_group: 'other', source_group_label_vi: 'Nguồn khác', is_default_group_source: true },
  ];
  const runs = [
    {
      run_id: 'RUN-HIST-01',
      status: 'completed',
      assignment_mode: 'explicit_user',
      source_group: 'facebook_ads',
      source_detail: 'Fanpage KCN VSIP',
      import_batch: 'IMP-01',
      total_matched: 4,
      assigned_count: 4,
      reassigned_count: 0,
      skipped_count: 0,
      started_at: '2026-12-08 09:00:00',
      finished_at: '2026-12-08 09:00:02',
      requested_by: isBod ? undefined : 'admin@crm.vn',
    },
  ];
  const calls = [];
  const postCalls = [];

  const cskh = {
    capabilities: () => ({ admin: isAdmin, bod: isBod, leader: isAdmin, pii: !isBod, can_manage_catalog: isAdmin, can_assign_records: isAdmin }),
    t: (k) => k,
    el: (tag, attrs, children) => {
      const n = makeEl(tag, attrs || {});
      (children || []).forEach(c => { if (c) n.appendChild(typeof c === 'string' ? makeEl('span', { text: c }) : c); });
      return n;
    },
    clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
    stateBadge: (s) => 'b-' + s,
    formatNumber: (v) => String(v || 0),
    formatDate: (d) => d || '—',
    maskPhone: (p) => p ? p.slice(0, 4) + '***' : '—',
    uuid: () => 'u123',
    sequencer: () => { let v = 0; return { next: () => ++v, current: () => v }; },
    pager: () => ({ page: () => 1, setTotal() {}, render() {}, goto() {} }),
    alert: (box, kind, msg) => { if (box) box.appendChild(makeEl('div', { class: 'a-' + kind, text: msg })); },
    renderError: (box, err) => { if (box) box.appendChild(makeEl('div', { class: 'a-err', text: err.message || String(err) })); },
    toast: () => {},
    get: async (ep, params) => {
      calls.push({ method: 'GET', ep, params: Object.assign({}, params || {}) });
      if (ep === 'crm_cskh.api.marketing_crm.get_status_catalog') {
        return {
          source_groups: [
            { code: 'facebook_ads', label_vi: 'Quảng cáo Facebook' },
            { code: 'other', label_vi: 'Nguồn khác' },
          ],
          permissions: { can_manage_catalog: isAdmin, can_assign_by_source: isAdmin },
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.list_lead_sources') {
        return {
          can_manage_catalog: isAdmin,
          source_groups: [
            { code: 'facebook_ads', label_vi: 'Quảng cáo Facebook' },
            { code: 'other', label_vi: 'Nguồn khác' },
          ],
          items: sources.slice(),
          total: sources.length,
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.list_assignable_records') {
        if (isBod) throw Object.assign(new Error('Forbidden'), { status: 403, code: 'FORBIDDEN' });
        const all = [
          { record_type: 'idle_leads', work_item: null, lead: 'CRM-LEAD-01', display_name: 'Nguyễn Văn A', national_phone: '0912345601', initial_source_group: 'facebook_ads', initial_source_detail: 'Fanpage KCN VSIP', import_batch: 'IMP-01', status: 'idle' },
          { record_type: 'queued', work_item: 'WI-02', lead: 'CRM-LEAD-02', display_name: 'Trần Thị B', national_phone: '0912345602', cycle_source_group: 'other', cycle_source_detail: 'Zalo OA', import_batch: 'IMP-01', status: 'queued' },
        ];
        const filtered = all.filter(it => {
          if (params.source_group && it.initial_source_group !== params.source_group && it.cycle_source_group !== params.source_group) return false;
          if (params.source_detail && it.initial_source_detail !== params.source_detail && it.cycle_source_detail !== params.source_detail) return false;
          return true;
        });
        return {
          items: filtered,
          total: filtered.length,
          eligible_targets: [{ user: 'mkt.a@crm.vn', full_name: 'NV Lan' }],
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.list_source_assignment_runs') {
        const outRuns = isBod
          ? runs.map((r, i) => ({
              row_index: i + 1,
              run_id: null,
              status: r.status,
              assignment_mode: r.assignment_mode,
              source_group: r.source_group,
              source_detail: r.source_detail,
              campaign: null,
              import_batch: null,
              total_matched: r.total_matched,
              assigned_count: r.assigned_count,
              reassigned_count: r.reassigned_count,
              skipped_count: r.skipped_count,
              assignee_count: 1,
              finished_at: r.finished_at,
            }))
          : runs.slice();
        return {
          role_profile: isBod ? 'bod' : 'system',
          allow_pii: !isBod,
          pii_redacted: isBod,
          items: outRuns,
          total: outRuns.length,
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.list_import_batches') {
        if (isBod) throw Object.assign(new Error('Forbidden'), { status: 403, code: 'FORBIDDEN' });
        return { items: [{ name: 'IMP-01', file_display_name: 'zalo.xlsx', source_group: 'other', source_detail: 'Zalo OA', created_rows: 10 }], total: 1 };
      }
      if (ep === 'crm_cskh.api.pool_ui.list') {
        return { items: [{ lead: 'CRM-LEAD-01', display_name: '', phone: '', source: 'Facebook Ads', state: 'eligible', owner: 'mkt.a@crm.vn' }], total: 1 };
      }
      return { items: [] };
    },
    post: async (ep, body) => {
      postCalls.push({ ep, body: Object.assign({}, body || {}) });
      if (ep === 'crm_cskh.api.marketing_crm.create_lead_source') {
        const clean = String(body.source_name || '').trim();
        if (sources.some(s => s.source_name.toLowerCase() === clean.toLowerCase())) {
          throw Object.assign(new Error("Nguồn khai thác '" + clean + "' đã tồn tại."), { status: 409, code: 'DUPLICATE' });
        }
        const item = { name: clean, source_name: clean, source_group: body.source_group, source_group_label_vi: 'Nguồn khác', is_default_group_source: false };
        sources.push(item);
        return { created: true, item };
      }
      if (ep === 'crm_cskh.api.marketing_crm.assign_by_source') {
        // Mirror T1B strict filter check: if source_detail were wrongly sent as 'Facebook Ads', Fanpage KCN VSIP would match 0!
        const matched = !(body.source_detail && body.source_detail !== 'Fanpage KCN VSIP');
        runs.unshift({
          run_id: 'RUN-01',
          status: 'completed',
          assignment_mode: body.assignment_mode,
          source_group: body.source_group || 'facebook_ads',
          source_detail: body.source_detail || null,
          import_batch: body.import_batch || null,
          total_matched: matched ? 1 : 0,
          assigned_count: matched ? 1 : 0,
          reassigned_count: 0,
          skipped_count: 0,
          finished_at: '2026-12-08 11:30:00',
          requested_by: 'admin@crm.vn',
        });
        return { run_id: 'RUN-01', assigned_count: matched ? 1 : 0, reassigned_count: 0, skipped_count: 0 };
      }
      return {};
    },
  };

  const sandbox = {
    window: { location: { href: 'http://localhost/cskh/phan-cong', search: '', hash: '' }, history: { replaceState() {} }, sessionStorage: { getItem: () => '0', setItem() {} } },
    document: { getElementById: (id) => byId[id] || null },
    URL, URLSearchParams, cskh, console, setTimeout, clearTimeout,
  };
  sandbox.window.cskh = cskh;
  vm.createContext(sandbox);
  vm.runInContext(p2ApiSrc, sandbox);
  sandbox.cskhP2Api = sandbox.window.cskhP2Api;
  vm.runInContext(assignSrc, sandbox);
  await new Promise(r => setTimeout(r, 30));

  if (isAdmin) {
    // 1. Add manual source "Zalo OA" under "other"
    await byId['sources-open-create-btn'].trigger('click');
    byId['source-create-name'].value = 'Zalo OA';
    byId['source-create-group'].value = 'other';
    await byId['sources-create-form'].trigger('submit');
    await new Promise(r => setTimeout(r, 20));
    const hasZaloInTable = byId['sources-rows'].allText().includes('Zalo OA');
    const hasZaloInFilter = byId['assign-filter-source'].options.some(o => o.value === 'Zalo OA');

    // 2. Duplicate "Zalo OA" shows inline error right in form
    await byId['sources-open-create-btn'].trigger('click');
    byId['source-create-name'].value = 'Zalo OA';
    byId['source-create-group'].value = 'other';
    await byId['sources-create-form'].trigger('submit');
    const dupErrText = byId['source-create-error'].allText();

    // 3. M3-01: Filter by "Facebook Ads" (group) -> sees "Fanpage KCN VSIP" -> check it & Assign!
    byId['assign-filter-source'].value = 'Facebook Ads';
    await byId['assign-filter-source'].trigger('change');
    await new Promise(r => setTimeout(r, 25));
    const fbListCall = calls.filter(c => c.ep === 'crm_cskh.api.marketing_crm.list_assignable_records').slice(-1)[0];
    const fbRowsText = byId['assign-records-rows'].allText();
    const rowCbs = byId['assign-records-rows'].findAll(n => n.tagName === 'INPUT' && n.type === 'checkbox');
    rowCbs[0].checked = true;
    await rowCbs[0].trigger('change');
    const staffInputs = byId['assign-staff-list'].findAll(n => n.tagName === 'INPUT');
    staffInputs[0].checked = true;
    await staffInputs[0].trigger('change');
    await byId['assign-submit-btn'].trigger('click');
    await new Promise(r => setTimeout(r, 25));

    // 4. M3-01 detail mode: filter by "Fanpage KCN VSIP" -> sends source_detail without group collision
    byId['assign-filter-source'].value = 'Fanpage KCN VSIP';
    await byId['assign-filter-source'].trigger('change');
    await new Promise(r => setTimeout(r, 25));
    const detailListCall = calls.filter(c => c.ep === 'crm_cskh.api.marketing_crm.list_assignable_records').slice(-1)[0];

    return {
      hasZaloInTable,
      hasZaloInFilter,
      dupErrText,
      fbListParams: fbListCall && fbListCall.params,
      fbRowsText,
      detailListParams: detailListCall && detailListCall.params,
      postCalls,
      resultText: byId['assign-result-box'].allText(),
      runsText: byId['assign-runs-rows'].allText(),
      openCreateHidden: byId['sources-open-create-btn'].hidden,
    };
  }

  return {
    bodEndpoints: calls.map(c => c.ep),
    bodCalledAssignable: calls.some(c => c.ep === 'crm_cskh.api.marketing_crm.list_assignable_records'),
    bodCalledBatches: calls.some(c => c.ep === 'crm_cskh.api.marketing_crm.list_import_batches'),
    bodCalledPool: calls.some(c => c.ep === 'crm_cskh.api.pool_ui.list'),
    bodCalledRuns: calls.some(c => c.ep === 'crm_cskh.api.marketing_crm.list_source_assignment_runs'),
    bodOpenCreateHidden: byId['sources-open-create-btn'].hidden,
    bodSubmitDisabled: byId['assign-submit-btn'].disabled,
    bodReadonlyBannerVisible: !byId['assign-readonly-banner'].hidden,
    bodRecordsCardHidden: byId['assign-records-card'].hidden,
    bodBatchesCardHidden: byId['assign-batches-card'].hidden,
    bodActionCardHidden: byId['assign-action-card'].hidden,
    bodRunsActorThHidden: byId['assign-runs-actor-th'].hidden,
    bodRunsText: byId['assign-runs-rows'].allText(),
    bodRecordsRowsText: byId['assign-records-rows'].allText(),
  };
}

async function runOverviewM402() {
  const byId = {};
  const ids = [
    'care-overview', 'care-status', 'care-data', 'care-bod-banner', 'care-acceptance-card',
    'care-accept-alert', 'care-accept-summary', 'care-accept-staff', 'mkt-drilldown-card',
    'mkt-record-drawer', 'mkt-funnel-box', 'mkt-cohort-summary', 'mkt-source-chart-box',
    'mkt-bottom-operational-grid', 'care-accept-lists', 'care-role', 'care-scope', 'care-day',
    'care-updated', 'care-tz-note', 'care-empty', 'care-metrics', 'care-priorities',
    'care-coverage', 'care-bottlenecks', 'care-bottlenecks-card', 'care-dnc', 'care-sla',
    'care-open-summary', 'mkt-date-from', 'mkt-date-to', 'mkt-filter-team', 'mkt-filter-staff',
    'mkt-filter-source-mode', 'mkt-filter-source', 'mkt-quick-source', 'mkt-filter-referrer',
    'mkt-filter-company', 'mkt-sources-datalist', 'mkt-referrers-datalist', 'mkt-companies-datalist',
    'mkt-preset-today', 'mkt-preset-7d', 'mkt-preset-month', 'mkt-preset-all',
    'care-refresh', 'mkt-toggle-advanced', 'mkt-advanced-filters-drawer', 'mkt-apply-filters',
    'mkt-reset-filters', 'mkt-export-overview-xlsx', 'mkt-export-cohort-xlsx', 'care-export-csv',
  ];
  ids.forEach(id => { byId[id] = makeEl('div', { id }); });
  byId['mkt-filter-source-mode'].value = 'cycle';

  const getCalls = [];
  const postCalls = [];
  const cskh = {
    capabilities: () => ({ admin: true, leader: true, pii: true }),
    t: (k) => k,
    el: (tag, attrs, children) => {
      const n = makeEl(tag, attrs || {});
      (children || []).forEach(c => { if (c) n.appendChild(typeof c === 'string' ? makeEl('span', { text: c }) : c); });
      return n;
    },
    clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
    stateBadge: (s) => 'b-' + s,
    formatNumber: (v) => String(v || 0),
    formatDate: (d) => d || '—',
    formatDateOnly: (d) => d || '—',
    scopeLabel: (s) => s || 'all',
    roleLabel: (r) => r || 'admin',
    errorText: (c) => c || '',
    serverNow: () => new Date('2026-12-08T04:00:00Z'),
    dateKeyInTz: () => '2026-12-08',
    loadPersistedFilters: (_k, def) => Object.assign({}, def),
    savePersistedFilters: () => {},
    uuid: () => 'ov1',
    sequencer: () => { let v = 0; return { next: () => ++v, current: () => v }; },
    alert: () => {},
    renderError: () => {},
    toast: () => {},
    get: async (ep, params) => {
      getCalls.push({ ep, params: Object.assign({}, params || {}) });
      if (ep === 'crm_cskh.api.worker_overview.get_overview') {
        return {
          scope: 'all',
          as_of: '2026-12-08T11:00:00+07:00',
          timezone: { site: 'Asia/Ho_Chi_Minh', effective: 'Asia/Ho_Chi_Minh' },
          day: { date: '2026-12-08' },
          workload: { active: 10, contact_records: 10, unattempted: 4, attempted: 6, connected: 3 },
          callbacks: { open: 1, overdue: 0, today: 1 },
          bottlenecks: { on_hold: 0, active_assignees: 2, assignees_with_unattempted: 1, assignees_with_overdue: 0 },
          do_not_contact: 0,
          sla: { pending: 4, overdue: 0 },
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.list_lead_sources') {
        return {
          items: [
            { name: 'Facebook Ads', source_name: 'Facebook Ads', source_group: 'facebook_ads', source_group_label_vi: 'Quảng cáo Facebook', is_default_group_source: true },
            { name: 'Fanpage KCN VSIP', source_name: 'Fanpage KCN VSIP', source_group: 'facebook_ads', source_group_label_vi: 'Quảng cáo Facebook', is_default_group_source: false },
            { name: 'Zalo OA', source_name: 'Zalo OA', source_group: 'other', source_group_label_vi: 'Nguồn khác', is_default_group_source: false },
          ],
          total: 3,
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.get_cskh_overview') {
        return {
          summary_cards: {
            cycles_opened_in_period: { value: 5 },
            active_cycles_now: { value: 3 },
            interviews_scheduled_in_period: { value: 2 },
            new_placements_in_period: { value: 1 },
            milestones_confirmed_in_period: { value: 1 },
            resigned_before_milestone_in_period: { value: 0 },
          },
          per_cskh_rows: [],
          by_source_rows: [{ source_group: 'other', cycles_opened: 2, interviews_scheduled: 1, placements: 1, milestones_gt7d: 0 }],
          funnel_steps: [],
          upcoming_interviews: [],
          workday_monitoring_items: [],
          recent_contact_logs: [],
          filter_options: {
            teams: [],
            staff: [],
            sources: ['Zalo OA', 'Fanpage KCN VSIP'],
            lead_sources: [
              { name: 'Zalo OA', source_name: 'Zalo OA', source_group: 'other', source_group_label_vi: 'Nguồn khác', is_default_group_source: false },
              { name: 'Fanpage KCN VSIP', source_name: 'Fanpage KCN VSIP', source_group: 'facebook_ads', source_group_label_vi: 'Quảng cáo Facebook', is_default_group_source: false },
            ],
            referrers: [],
            receiving_companies: [],
          },
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.get_placement_cohort_report') {
        return { totals: { N: 0, A: 0, B: 0, C: 0, D: 0 }, per_staff: [] };
      }
      if (ep === 'crm_cskh.api.marketing_crm.get_marketing_drilldown') {
        return { items: [], total: 0 };
      }
      return { counts: {}, priorities: [], coverage: {}, compliance: {}, scope: 'all', role: 'admin' };
    },
    post: async (ep, body) => {
      postCalls.push({ ep, body: Object.assign({}, body || {}) });
      return { file_name: 'report.xlsx' };
    },
  };
  const sandbox = {
    window: {
      location: { href: 'http://localhost/cskh', pathname: '/cskh', search: '' },
      history: { replaceState() {} },
      sessionStorage: { getItem: () => '0', setItem() {} },
      setInterval: () => 0,
      clearInterval: () => {},
      setTimeout,
      clearTimeout,
      addEventListener() {},
      removeEventListener() {},
      scrollTo() {},
      open() {},
    },
    document: {
      getElementById: (id) => byId[id] || null,
      createElement: (tag) => makeEl(tag),
      createElementNS: (_ns, tag) => makeEl(tag),
      body: makeEl('body'),
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener() {},
      visibilityState: 'visible',
    },
    URL, URLSearchParams, cskh, console, setTimeout, clearTimeout,
    setInterval: () => 0,
    clearInterval: () => {},
  };
  sandbox.window.cskh = cskh;
  vm.createContext(sandbox);
  vm.runInContext(p2ApiSrc, sandbox);
  sandbox.cskhP2Api = sandbox.window.cskhP2Api;
  vm.runInContext(overviewSrc, sandbox);
  await new Promise(r => setTimeout(r, 40));

  const quickOptionValues = byId['mkt-quick-source'].options.map(o => o.value);

  // Scenario A: select manual detail "Zalo OA" (cycle mode) -> Overview + Cohort + Drilldown + Excel
  byId['mkt-quick-source'].value = 'Zalo OA';
  await byId['mkt-quick-source'].trigger('change');
  await new Promise(r => setTimeout(r, 30));
  const ovDetail = getCalls.filter(c => c.ep === 'crm_cskh.api.marketing_crm.get_cskh_overview').slice(-1)[0].params;
  const cohortDetail = getCalls.filter(c => c.ep === 'crm_cskh.api.marketing_crm.get_placement_cohort_report').slice(-1)[0].params;
  const kpiCard = byId['care-accept-summary'].findAll(n => n.classList.contains('mkt-kpi-card'))[0];
  if (kpiCard) await kpiCard.trigger('click');
  await new Promise(r => setTimeout(r, 25));
  const drillDetail = getCalls.filter(c => c.ep === 'crm_cskh.api.marketing_crm.get_marketing_drilldown').slice(-1)[0].params;
  await byId['mkt-export-overview-xlsx'].trigger('click');
  await new Promise(r => setTimeout(r, 25));
  const excelDetail = postCalls.filter(c => c.ep === 'crm_cskh.api.marketing_crm.export_marketing_excel').slice(-1)[0].body;

  // Scenario B: select group "other" (original mode) -> sends initial_source_group='other', detail=''
  byId['mkt-filter-source-mode'].value = 'original';
  byId['mkt-quick-source'].value = 'other';
  await byId['mkt-quick-source'].trigger('change');
  await new Promise(r => setTimeout(r, 30));
  const ovGroupOrig = getCalls.filter(c => c.ep === 'crm_cskh.api.marketing_crm.get_cskh_overview').slice(-1)[0].params;
  await byId['mkt-export-overview-xlsx'].trigger('click');
  await new Promise(r => setTimeout(r, 25));
  const excelGroupOrig = postCalls.filter(c => c.ep === 'crm_cskh.api.marketing_crm.export_marketing_excel').slice(-1)[0].body;

  return { quickOptionValues, ovDetail, cohortDetail, drillDetail, excelDetail, ovGroupOrig, excelGroupOrig };
}

async function runPoolBodM403() {
  const byId = {};
  ['pool-loading', 'pool-table', 'pool-empty', 'pool-alert', 'pool-rows', 'pool-counters',
   'pool-state', 'pool-source', 'pool-batch', 'pool-search', 'pool-search-wrap',
   'pool-range', 'pool-prev', 'pool-next', 'pool-refresh', 'pool-sources-datalist'].forEach(id => {
    byId[id] = makeEl('div', { id });
  });
  const cskh = {
    capabilities: () => ({ bod: true, pii: false, admin: false, leader: false }),
    t: (k) => k,
    el: (tag, attrs, children) => {
      const n = makeEl(tag, attrs || {});
      (children || []).forEach(c => { if (c) n.appendChild(typeof c === 'string' ? makeEl('span', { text: c }) : c); });
      return n;
    },
    clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
    stateBadge: (s) => 'b-' + s,
    formatNumber: (v) => String(v || 0),
    formatDate: (d) => d || '—',
    scopeLabel: (s) => s || 'all',
    maskPhone: () => '—',
    sequencer: () => { let v = 0; return { next: () => ++v, current: () => v }; },
    pager: () => ({ page: () => 1, setTotal() {}, render() {}, goto() {} }),
    renderError: () => {},
    get: async () => ({
      items: [
        { row_index: 1, lead: null, work_item: null, display_name: '', phone: '', source: 'Zalo OA', state: 'assigned', owner: '', is_assigned: true, created_at: '2026-12-08 09:00:00' },
        { row_index: 2, lead: 'CRM-LEAD-999', display_name: '', phone: '', source: 'Zalo OA', state: 'assigned', owner: 'mkt.secret@crm.vn', created_at: '2026-12-08 09:05:00' },
      ],
      total: 2,
      unique_customers: 2,
      work_items: 2,
      scope: 'all',
      allow_pii: false,
      pii_redacted: true,
    }),
  };
  const sandbox = {
    window: { location: { href: 'http://localhost/cskh/pool', search: '' } },
    document: { getElementById: (id) => byId[id] || null },
    URLSearchParams, cskh, console, setTimeout, clearTimeout,
  };
  sandbox.window.cskh = cskh;
  vm.createContext(sandbox);
  vm.runInContext(poolSrc, sandbox);
  await new Promise(r => setTimeout(r, 25));
  return { poolBodText: byId['pool-rows'].allText() };
}

async function runDashboardM403() {
  const byId = {};
  ['dash-alert', 'dash-loading', 'dash-cards', 'dash-team-rows', 'dash-team-table', 'dash-team-empty',
   'dash-user-rows', 'dash-user-table', 'dash-user-empty', 'dash-runs-rows', 'dash-runs-table', 'dash-runs-empty',
   'dash-team', 'dash-refresh', 'dash-scope-badge', 'dash-runs-section', 'dash-user-section'].forEach(id => {
    byId[id] = makeEl('div', { id });
  });
  const endpoints = [];
  const cskh = {
    capabilities: () => ({ bod: true, pii: false, admin: false, leader: false }),
    t: (k) => k,
    el: (tag, attrs, children) => {
      const n = makeEl(tag, attrs || {});
      (children || []).forEach(c => { if (c) n.appendChild(typeof c === 'string' ? makeEl('span', { text: c }) : c); });
      return n;
    },
    clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
    stateBadge: (s) => 'b-' + s,
    formatNumber: (v) => String(v || 0),
    formatDate: (d) => d || '—',
    scopeLabel: (s) => s || 'all',
    sequencer: () => { let v = 0; return { next: () => ++v, current: () => v }; },
    renderError: () => {},
    get: async (ep) => {
      endpoints.push(ep);
      if (ep === 'crm_cskh.api.dashboard.distribution') {
        return { total_pool: 10, assigned: 6, unassigned: 4, per_team: [{ team: 'KCN Bắc', total: 10, assigned: 6, unassigned: 4 }], per_user: [], scope: 'all' };
      }
      return { items: [], total: 0 };
    },
  };
  const sandbox = {
    window: { location: { href: 'http://localhost/cskh/dashboard', search: '' } },
    document: { getElementById: (id) => byId[id] || (byId[id] = makeEl('div', { id })) },
    URLSearchParams, cskh, console, setTimeout, clearTimeout,
  };
  sandbox.window.cskh = cskh;
  vm.createContext(sandbox);
  vm.runInContext(dashboardSrc, sandbox);
  await new Promise(r => setTimeout(r, 25));
  return { endpoints };
}

(async () => {
  const admin = await runRole('admin');
  const bod = await runRole('bod');
  const overview = await runOverviewM402();
  const poolBod = await runPoolBodM403();
  const dashboardBod = await runDashboardM403();
  console.log(JSON.stringify({ admin, bod, overview, poolBod, dashboardBod }));
})().catch(e => { console.error(e); process.exit(1); });
"""
		proc = subprocess.run(
			[
				node_bin,
				"-e",
				vm_script,
				p2_api_path,
				assign_js_path,
				overview_js_path,
				pool_js_path,
				dashboard_js_path,
			],
			capture_output=True,
			text=True,
			encoding="utf-8",
		)
		self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
		out = json.loads(proc.stdout.strip().splitlines()[-1])

		# Admin & M3-01 assertions
		self.assertFalse(out["admin"]["openCreateHidden"])
		self.assertTrue(out["admin"]["hasZaloInTable"])
		self.assertTrue(out["admin"]["hasZaloInFilter"])
		self.assertIn("đã tồn tại", out["admin"]["dupErrText"])
		self.assertIn("Fanpage KCN VSIP", out["admin"]["fbRowsText"])
		self.assertEqual(out["admin"]["fbListParams"]["source"], "facebook_ads")
		self.assertEqual(out["admin"]["fbListParams"]["source_group"], "facebook_ads")
		self.assertEqual(out["admin"]["fbListParams"]["source_detail"], "")
		self.assertEqual(out["admin"]["detailListParams"]["source"], "Fanpage KCN VSIP")
		self.assertEqual(out["admin"]["detailListParams"]["source_group"], "")
		self.assertEqual(out["admin"]["detailListParams"]["source_detail"], "Fanpage KCN VSIP")
		self.assertIn("Đã giao 1 hồ sơ (RUN-01)", out["admin"]["resultText"])
		self.assertIn("RUN-01", out["admin"]["runsText"])
		self.assertIn("RUN-HIST-01", out["admin"]["runsText"])
		create_post = [
			c for c in out["admin"]["postCalls"] if c["ep"] == "crm_cskh.api.marketing_crm.create_lead_source"
		]
		self.assertEqual(len(create_post), 1)
		self.assertEqual(create_post[0]["body"]["source_name"], "Zalo OA")
		self.assertEqual(create_post[0]["body"]["source_group"], "other")
		assign_post = [
			c for c in out["admin"]["postCalls"] if c["ep"] == "crm_cskh.api.marketing_crm.assign_by_source"
		]
		self.assertEqual(len(assign_post), 1)
		self.assertEqual(assign_post[0]["body"]["assignment_mode"], "explicit_user")
		self.assertEqual(assign_post[0]["body"]["target_user"], "mkt.a@crm.vn")
		self.assertEqual(assign_post[0]["body"]["source"], "facebook_ads")
		self.assertEqual(assign_post[0]["body"]["source_group"], "facebook_ads")
		self.assertIsNone(assign_post[0]["body"]["source_detail"])
		self.assertNotIn("campaign", assign_post[0]["body"])
		self.assertTrue(assign_post[0]["body"].get("idempotency_key"))

		# M4-02 Overview / Cohort / Drilldown / Excel assertions
		self.assertIn("other", out["overview"]["quickOptionValues"])
		self.assertIn("Zalo OA", out["overview"]["quickOptionValues"])
		self.assertIn("Fanpage KCN VSIP", out["overview"]["quickOptionValues"])
		for label, payload in (
			("overview", out["overview"]["ovDetail"]),
			("cohort", out["overview"]["cohortDetail"]),
			("drilldown", out["overview"]["drillDetail"]),
			("excel", out["overview"]["excelDetail"]),
		):
			self.assertEqual(payload["source"], "Zalo OA", label)
			self.assertEqual(payload["source_group"], "", label)
			self.assertEqual(payload["source_detail"], "Zalo OA", label)
			self.assertEqual(payload["cycle_source_group"], "", label)
			self.assertEqual(payload["cycle_source_detail"], "Zalo OA", label)
			self.assertEqual(payload["initial_source_group"], "", label)
			self.assertEqual(payload["initial_source_detail"], "", label)
		for label, payload in (
			("overview_orig", out["overview"]["ovGroupOrig"]),
			("excel_orig", out["overview"]["excelGroupOrig"]),
		):
			self.assertEqual(payload["source"], "other", label)
			self.assertEqual(payload["source_group"], "other", label)
			self.assertEqual(payload["source_detail"], "", label)
			self.assertEqual(payload["cycle_source_group"], "", label)
			self.assertEqual(payload["cycle_source_detail"], "", label)
			self.assertEqual(payload["initial_source_group"], "other", label)
			self.assertEqual(payload["initial_source_detail"], "", label)

		# M4-03 BOD zero-403 & 0-PII assertions (`/cskh/phan-cong` + `/cskh/pool`)
		self.assertFalse(out["bod"]["bodCalledAssignable"])
		self.assertFalse(out["bod"]["bodCalledBatches"])
		self.assertFalse(out["bod"]["bodCalledPool"])
		self.assertTrue(out["bod"]["bodCalledRuns"])
		self.assertEqual(
			set(out["bod"]["bodEndpoints"]),
			{
				"crm_cskh.api.marketing_crm.get_status_catalog",
				"crm_cskh.api.marketing_crm.list_lead_sources",
				"crm_cskh.api.marketing_crm.list_source_assignment_runs",
			},
		)
		self.assertTrue(out["bod"]["bodOpenCreateHidden"])
		self.assertTrue(out["bod"]["bodSubmitDisabled"])
		self.assertTrue(out["bod"]["bodReadonlyBannerVisible"])
		self.assertTrue(out["bod"]["bodRecordsCardHidden"])
		self.assertTrue(out["bod"]["bodBatchesCardHidden"])
		self.assertTrue(out["bod"]["bodActionCardHidden"])
		self.assertTrue(out["bod"]["bodRunsActorThHidden"])
		self.assertIn("#1", out["bod"]["bodRunsText"])
		self.assertNotIn("RUN-HIST-01", out["bod"]["bodRunsText"])
		self.assertNotIn("IMP-01", out["bod"]["bodRunsText"])
		self.assertNotIn("CRM-LEAD-", out["bod"]["bodRunsText"])
		self.assertNotIn("WI-", out["bod"]["bodRunsText"])
		self.assertNotIn("@", out["bod"]["bodRunsText"])
		self.assertEqual(out["bod"]["bodRecordsRowsText"], "")
		self.assertNotIn("CRM-LEAD-999", out["poolBod"]["poolBodText"])
		self.assertNotIn("@", out["poolBod"]["poolBodText"])
		self.assertIn("#1", out["poolBod"]["poolBodText"])
		self.assertIn("#2", out["poolBod"]["poolBodText"])
		self.assertIn("Assigned", out["poolBod"]["poolBodText"])
		self.assertTrue(out["dashboardBod"]["endpoints"])
		self.assertFalse(
			any("campaign" in ep.lower() for ep in out["dashboardBod"]["endpoints"]),
			out["dashboardBod"]["endpoints"],
		)
		self.assertNotIn(
			"crm_cskh.api.worker_intake.acceptance_board",
			out["dashboardBod"]["endpoints"],
		)

	def test_defect_m4_03_residual_bod_anonymous_staff_and_sales_manager_parity(self) -> None:
		"""DEFECT-M4-03-RESIDUAL: `/cskh` Overview and `/cskh/dashboard` render T1B anonymous `CSKH-XXXXXXXX` codes with zero `@`/PII for BOD while preserving staff filters, metrics, drilldown, Excel export, and Sales Manager PII parity."""
		import json
		import shutil
		import subprocess

		node_bin = shutil.which("node")
		self.assertTrue(node_bin, "Node.js is required for JS VM verification")
		p2_api_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "p2-api.js")
		overview_js_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "worker-overview.js")
		dashboard_js_path = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh", "dashboard.js")

		vm_script = r"""
const fs = require('fs');
const vm = require('vm');
const p2ApiSrc = fs.readFileSync(process.argv[1], 'utf8');
const overviewSrc = fs.readFileSync(process.argv[2], 'utf8');
const dashboardSrc = fs.readFileSync(process.argv[3], 'utf8');

function makeEl(tag, attrs = {}) {
  const n = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: attrs.id || '',
    type: attrs.type || '',
    value: attrs.value !== undefined ? String(attrs.value) : '',
    hidden: !!attrs.hidden,
    disabled: !!attrs.disabled,
    className: attrs.class || '',
    textContent: attrs.text !== undefined ? String(attrs.text) : '',
    style: {},
    children: [],
    parentNode: null,
    attrs: Object.assign({}, attrs),
    listeners: {},
    get options() {
      return n.findAll(c => c.tagName === 'OPTION');
    },
    classList: {
      add(c) { if (!n.className.split(/\s+/).includes(c)) n.className = (n.className + ' ' + c).trim(); },
      remove(c) { n.className = n.className.split(/\s+/).filter(x => x && x !== c).join(' '); },
      toggle(c, f) { const on = f === undefined ? !n.className.split(/\s+/).includes(c) : !!f; if (on) this.add(c); else this.remove(c); },
      contains(c) { return n.className.split(/\s+/).includes(c); },
    },
    setAttribute(k, v) { n.attrs[k] = String(v); },
    getAttribute(k) { return n.attrs[k] !== undefined ? n.attrs[k] : null; },
    removeAttribute(k) { delete n.attrs[k]; },
    appendChild(c) { if (c) { c.parentNode = n; n.children.push(c); } return c; },
    remove() {},
    addEventListener(ev, fn) { (n.listeners[ev] = n.listeners[ev] || []).push(fn); },
    scrollIntoView() {},
    click() { return n.trigger('click'); },
    async trigger(ev) {
      for (const fn of (n.listeners[ev] || [])) await fn({ preventDefault() {}, stopPropagation() {}, target: n });
      if (ev === 'click' && typeof n.onclick === 'function') await n.onclick({ preventDefault() {}, stopPropagation() {}, target: n });
    },
    findAll(pred, out = []) {
      if (pred(n)) out.push(n);
      for (const c of n.children) if (c && c.findAll) c.findAll(pred, out);
      return out;
    },
    allText() {
      const parts = [];
      if (n.textContent) parts.push(n.textContent);
      for (const c of n.children) if (c && c.allText) parts.push(c.allText());
      return parts.join(' ');
    },
  };
  if (typeof attrs.onclick === 'function') n.onclick = attrs.onclick;
  return n;
}

async function runOverview(role) {
  const isBod = role === 'bod';
  const byId = {};
  const ids = [
    'care-overview', 'care-status', 'care-data', 'care-bod-banner', 'care-acceptance-card',
    'care-accept-alert', 'care-accept-summary', 'care-accept-staff', 'mkt-drilldown-card',
    'mkt-record-drawer', 'mkt-funnel-box', 'mkt-cohort-summary', 'mkt-source-chart-box',
    'mkt-bottom-operational-grid', 'care-accept-lists', 'care-role', 'care-scope', 'care-day',
    'care-updated', 'care-tz-note', 'care-empty', 'care-metrics', 'care-priorities',
    'care-coverage', 'care-bottlenecks', 'care-bottlenecks-card', 'care-dnc', 'care-sla',
    'care-open-summary', 'mkt-date-from', 'mkt-date-to', 'mkt-filter-team', 'mkt-filter-staff',
    'mkt-filter-source-mode', 'mkt-filter-source', 'mkt-quick-source', 'mkt-filter-referrer',
    'mkt-filter-company', 'mkt-sources-datalist', 'mkt-referrers-datalist', 'mkt-companies-datalist',
    'mkt-preset-today', 'mkt-preset-7d', 'mkt-preset-month', 'mkt-preset-all',
    'care-refresh', 'mkt-toggle-advanced', 'mkt-advanced-filters-drawer', 'mkt-apply-filters',
    'mkt-reset-filters', 'mkt-export-overview-xlsx', 'mkt-export-cohort-xlsx', 'care-export-csv',
  ];
  ids.forEach(id => { byId[id] = makeEl('div', { id }); });
  const refWrap = makeEl('label', { class: 'cskh-field' });
  refWrap.appendChild(byId['mkt-filter-referrer']);
  byId['mkt-filter-source-mode'].value = 'cycle';

  const getCalls = [];
  const postCalls = [];
  const downloads = [];
  const staffA = isBod
    ? { user: 'CSKH-1A2B3C4D', full_name: 'Nhân sự CSKH-1A2B3C4D', is_anonymized: true }
    : { user: 'staff.a@crm.vn', full_name: 'Nguyễn Thị Lan', is_anonymized: false };
  const staffB = isBod
    ? { user: 'CSKH-5E6F7A8B', full_name: 'Nhân sự CSKH-5E6F7A8B', is_anonymized: true }
    : { user: 'staff.b@crm.vn', full_name: 'Trần Văn Hùng', is_anonymized: false };

  const cskh = {
    capabilities: () => isBod ? { bod: true, pii: false, admin: false, leader: false } : { bod: false, pii: true, admin: false, leader: true },
    t: (k) => k,
    el: (tag, attrs, children) => {
      const n = makeEl(tag, attrs || {});
      (children || []).forEach(c => { if (c) n.appendChild(typeof c === 'string' ? makeEl('span', { text: c }) : c); });
      return n;
    },
    clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
    stateBadge: (s) => 'b-' + s,
    formatNumber: (v) => String(v || 0),
    formatDate: (d) => d || '—',
    formatDateOnly: (d) => d || '—',
    scopeLabel: (s) => s || 'all',
    roleLabel: (r) => r || role,
    errorText: (c) => c || '',
    serverNow: () => new Date('2026-12-08T05:00:00Z'),
    dateKeyInTz: () => '2026-12-08',
    loadPersistedFilters: (_k, def) => Object.assign({}, def, isBod ? { staff: 'stale.email@crm.vn', drill_staff: 'stale.email@crm.vn' } : {}),
    savePersistedFilters: () => {},
    uuid: () => 'm403',
    sequencer: () => { let v = 0; return { next: () => ++v, current: () => v }; },
    alert: () => {},
    renderError: () => {},
    toast: () => {},
    get: async (ep, params) => {
      getCalls.push({ ep, params: Object.assign({}, params || {}) });
      if (ep === 'crm_cskh.api.worker_overview.get_overview') {
        return {
          scope: isBod ? 'all' : 'team',
          as_of: '2026-12-08T12:00:00+07:00',
          timezone: { site: 'Asia/Ho_Chi_Minh', effective: 'Asia/Ho_Chi_Minh' },
          day: { date: '2026-12-08' },
          workload: { active: 15, contact_records: 15, unattempted: 5, attempted: 10, connected: 6 },
          callbacks: { open: 2, overdue: 0, today: 2 },
          bottlenecks: { on_hold: 0, active_assignees: 2, assignees_with_unattempted: 1, assignees_with_overdue: 0 },
          do_not_contact: 0,
          sla: { pending: 5, overdue: 0 },
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.list_lead_sources') {
        return { items: [{ name: 'Facebook Ads', source_name: 'Facebook Ads', source_group: 'facebook_ads', is_default_group_source: true }], total: 1 };
      }
      if (ep === 'crm_cskh.api.marketing_crm.get_cskh_overview') {
        if (isBod && params.staff && !/^CSKH-[0-9A-F]{8}$/.test(params.staff)) {
          throw Object.assign(new Error('Invalid anonymous staff code'), { status: 400, code: 'INVALID_REQUEST' });
        }
        const rows = [
          {
            staff: staffA.user, staff_user: staffA.user, staff_name: staffA.full_name, is_anonymized: staffA.is_anonymized,
            active_cycles_now: 9, uncontacted_active_cycles_now: 3, cycles_opened_in_period: 12,
            distinct_workers_contacted_in_period: 8, contact_logs_in_period: 14, connected_logs_in_period: 9,
            interviews_scheduled_in_period: 5, interviews_attended_passed_in_period: 4, joining_appointments_in_period: 4,
            new_placements_in_period: 4, monitoring_milestone_now: 1, verification_due_now: 0,
            milestones_confirmed_in_period: 3, resigned_before_milestone_in_period: 0,
            cohort_n: 4, cohort_a: 3, cohort_b: 1, cohort_c: 0, cohort_d: 0,
            cohort_full_retention_rate: { numerator: 3, denominator: 4, value: 0.75, pct: 75.0, is_finalized: true, display_vi: '75.0%' },
          },
          {
            staff: staffB.user, staff_user: staffB.user, staff_name: staffB.full_name, is_anonymized: staffB.is_anonymized,
            active_cycles_now: 6, uncontacted_active_cycles_now: 2, cycles_opened_in_period: 8,
            distinct_workers_contacted_in_period: 5, contact_logs_in_period: 9, connected_logs_in_period: 5,
            interviews_scheduled_in_period: 3, interviews_attended_passed_in_period: 2, joining_appointments_in_period: 2,
            new_placements_in_period: 2, monitoring_milestone_now: 1, verification_due_now: 0,
            milestones_confirmed_in_period: 1, resigned_before_milestone_in_period: 0,
            cohort_n: 2, cohort_a: 1, cohort_b: 1, cohort_c: 0, cohort_d: 0,
            cohort_full_retention_rate: { numerator: 1, denominator: 2, value: 0.5, pct: 50.0, is_finalized: true, display_vi: '50.0%' },
          },
        ].filter(r => !params.staff || r.staff === params.staff);
        return {
          allow_pii: !isBod,
          pii_redacted: isBod,
          filter_echo: { staff: params.staff || null },
          summary_cards: {
            cycles_opened_in_period: { value: rows.reduce((s, r) => s + r.cycles_opened_in_period, 0) },
            active_cycles_now: { value: rows.reduce((s, r) => s + r.active_cycles_now, 0) },
            uncontacted_active_cycles_now: { value: rows.reduce((s, r) => s + r.uncontacted_active_cycles_now, 0) },
            distinct_workers_contacted_in_period: { value: rows.reduce((s, r) => s + r.distinct_workers_contacted_in_period, 0) },
            contact_logs_in_period: { value: rows.reduce((s, r) => s + r.contact_logs_in_period, 0) },
            interviews_scheduled_in_period: { value: rows.reduce((s, r) => s + r.interviews_scheduled_in_period, 0) },
            new_placements_in_period: { value: rows.reduce((s, r) => s + r.new_placements_in_period, 0) },
            milestones_confirmed_in_period: { value: rows.reduce((s, r) => s + r.milestones_confirmed_in_period, 0) },
            resigned_before_milestone_in_period: { value: 0 },
          },
          per_cskh_rows: rows,
          by_source_rows: [{ source_group: 'facebook_ads', cycles_opened: 20, interviews_scheduled: 8, placements: 6, milestones_gt7d: 4 }],
          funnel_steps: [],
          upcoming_interviews: isBod ? [{ row_index: 1, cycle_source_group: 'facebook_ads', receiving_company: 'Canon', interview_date: '2026-12-09' }] : [],
          workday_monitoring_list: [],
          recent_contact_logs: isBod ? [{ row_index: 1, cycle_source_group: 'facebook_ads', worker_stage: 'consulting', occurred_at: '2026-12-08 10:00:00' }] : [],
          filter_options: {
            teams: [{ team: 'NODE-NORTH', label: 'KCN Bắc Ninh' }],
            staff: [staffA, staffB],
            sources: ['Facebook Ads'],
            lead_sources: [{ name: 'Facebook Ads', source_name: 'Facebook Ads', source_group: 'facebook_ads', is_default_group_source: true }],
            referrers: isBod ? [] : ['CTV-01'],
            receiving_companies: ['Canon'],
          },
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.get_placement_cohort_report') {
        const cohRows = [
          { owner_at_placement: staffA.user, staff_user: staffA.user, staff_name: staffA.full_name, is_anonymized: staffA.is_anonymized, N: 4, A: 3, B: 1, C: 0, D: 0, full_cohort_retention_rate: { numerator: 3, denominator: 4, value: 0.75, pct: 75.0, is_finalized: true, display_vi: '75.0%' } },
          { owner_at_placement: staffB.user, staff_user: staffB.user, staff_name: staffB.full_name, is_anonymized: staffB.is_anonymized, N: 2, A: 1, B: 1, C: 0, D: 0, full_cohort_retention_rate: { numerator: 1, denominator: 2, value: 0.5, pct: 50.0, is_finalized: true, display_vi: '50.0%' } },
        ].filter(r => !params.staff || r.owner_at_placement === params.staff);
        return {
          allow_pii: !isBod,
          pii_redacted: isBod,
          cohort_totals: { N: 6, A: 4, B: 2, C: 0, D: 0, concluded_count: 6, reconciled: true },
          rates: { full_cohort_retention_rate: { numerator: 4, denominator: 6, value: 0.666667, pct: 66.7, is_finalized: true, display_vi: '66.7%' } },
          per_cskh_cohort_rows: cohRows,
        };
      }
      if (ep === 'crm_cskh.api.marketing_crm.get_marketing_drilldown') {
        return { allow_pii: !isBod, total: 1, items: [{ row_index: 1, worker_stage: 'working_monitoring', cycle_source_group: 'facebook_ads', receiving_company: 'Canon', confirmed_workdays: 8, milestone_achieved: true }] };
      }
      return { items: [], total: 0 };
    },
    post: async (ep, body) => {
      postCalls.push({ ep, body: Object.assign({}, body || {}) });
      return { job_id: 'JOB-1', file_name: role + '-overview.xlsx', download_url: '/api/method/crm_cskh.api.marketing_crm.download_marketing_export?job_id=JOB-1' };
    },
  };

  const sandbox = {
    window: {
      location: {
        href: isBod ? 'http://localhost/cskh?staff=stale.email@crm.vn' : 'http://localhost/cskh?staff=CSKH-1A2B3C4D',
        pathname: '/cskh',
        search: isBod ? '?staff=stale.email@crm.vn' : '?staff=CSKH-1A2B3C4D',
      },
      history: { replaceState() {} },
      sessionStorage: { getItem: () => '0', setItem() {} },
      setInterval: () => 0, clearInterval: () => {}, setTimeout, clearTimeout,
      addEventListener() {}, removeEventListener() {}, scrollTo() {}, open() {},
    },
    document: {
      getElementById: (id) => byId[id] || null,
      createElement: (tag) => {
        const node = makeEl(tag);
        if (tag === 'a') {
          node.click = () => { downloads.push(node.href || node.getAttribute('href') || ''); };
        }
        return node;
      },
      createElementNS: (_ns, tag) => makeEl(tag),
      body: makeEl('body'),
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener() {},
      visibilityState: 'visible',
    },
    URL, URLSearchParams, cskh, console, setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {},
  };
  sandbox.window.cskh = cskh;
  vm.createContext(sandbox);
  vm.runInContext(p2ApiSrc, sandbox);
  sandbox.cskhP2Api = sandbox.window.cskhP2Api;
  vm.runInContext(overviewSrc, sandbox);
  await new Promise(r => setTimeout(r, 40));

  const initialOverviewCall = getCalls.find(c => c.ep === 'crm_cskh.api.marketing_crm.get_cskh_overview');
  const staffOptions = byId['mkt-filter-staff'].options.map(o => ({ value: o.value, text: o.textContent }));
  const staffTableTextBefore = byId['care-accept-staff'].allText();
  const cohortText = byId['mkt-cohort-summary'].allText();
  const bottomText = byId['mkt-bottom-operational-grid'].allText();

  // Select staffA in #mkt-filter-staff -> verify filter reloads accurately & exports Excel
  byId['mkt-filter-staff'].value = staffA.user;
  await byId['mkt-filter-staff'].trigger('change');
  await new Promise(r => setTimeout(r, 35));
  const filteredOverviewCall = getCalls.filter(c => c.ep === 'crm_cskh.api.marketing_crm.get_cskh_overview').slice(-1)[0];
  const filteredRowCount = byId['care-accept-staff'].findAll(n => n.tagName === 'TR' && n.getAttribute('data-staff-user')).length;

  // Click first staff detail button -> verify drilldown staff_row & drilldown Excel
  const detailBtn = byId['care-accept-staff'].findAll(n => n.tagName === 'BUTTON' && n.classList.contains('mkt-view-phones-btn'))[0];
  if (detailBtn) await detailBtn.trigger('click');
  await new Promise(r => setTimeout(r, 30));
  const drillCall = getCalls.filter(c => c.ep === 'crm_cskh.api.marketing_crm.get_marketing_drilldown').slice(-1)[0];
  const drillText = byId['mkt-drilldown-card'].allText();
  await byId['mkt-export-overview-xlsx'].trigger('click');
  await new Promise(r => setTimeout(r, 25));
  const excelOverviewPost = postCalls.filter(c => c.ep === 'crm_cskh.api.marketing_crm.export_marketing_excel').slice(-1)[0];

  return {
    initialStaffParam: initialOverviewCall && initialOverviewCall.params.staff,
    filteredStaffParam: filteredOverviewCall && filteredOverviewCall.params.staff,
    filteredRowCount,
    staffOptions,
    staffTableTextBefore,
    cohortText,
    bottomText,
    referrerHidden: !!refWrap.hidden,
    drillStaffRow: drillCall && drillCall.params.staff_row,
    drillText,
    excelStaffParam: excelOverviewPost && excelOverviewPost.body.staff,
    downloads,
  };
}

async function runDashboard(role) {
  const isBod = role === 'bod';
  const byId = {};
  const ids = [
    'dash-alert', 'dash-loading', 'dash-cards', 'dash-table-wrap', 'dash-runs',
    'dash-team', 'dash-user', 'dash-run', 'dash-date-from', 'dash-date-to',
    'dash-refresh', 'dash-clear-dates', 'dash-export-csv', 'dash-generated',
    'dash-acceptance-card', 'dash-acceptance-summary', 'dash-acceptance-staff',
  ];
  ids.forEach(id => { byId[id] = makeEl('div', { id }); });

  const endpoints = [];
  const u1 = isBod
    ? { user: 'CSKH-1A2B3C4D', display_name: 'Nhân sự CSKH-1A2B3C4D', is_anonymized: true, weight: 50, current_total: 12, capacity: null, remaining_capacity: null, team: '' }
    : { user: 'staff.a@crm.vn', display_name: 'Nguyễn Thị Lan', is_anonymized: false, weight: 50, current_total: 12, capacity: null, remaining_capacity: null, team: 'KCN Bắc' };
  const u2 = isBod
    ? { user: 'CSKH-5E6F7A8B', display_name: 'Nhân sự CSKH-5E6F7A8B', is_anonymized: true, weight: 30, current_total: 8, capacity: 20, remaining_capacity: 12, team: '' }
    : { user: 'staff.b@crm.vn', display_name: 'Trần Văn Hùng', is_anonymized: false, weight: 30, current_total: 8, capacity: 20, remaining_capacity: 12, team: 'KCN Bắc' };

  const cskh = {
    capabilities: () => isBod ? { bod: true, pii: false, admin: false, leader: false } : { bod: false, pii: true, admin: false, leader: true },
    t: (k) => k,
    el: (tag, attrs, children) => {
      const n = makeEl(tag, attrs || {});
      (children || []).forEach(c => { if (c) n.appendChild(typeof c === 'string' ? makeEl('span', { text: c }) : c); });
      return n;
    },
    clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
    stateBadge: (s) => 'b-' + s,
    formatNumber: (v) => String(v || 0),
    formatDate: (d) => d || '—',
    scopeLabel: (s) => s || 'all',
    capacityLabel: (v) => (v === null || v === undefined ? 'Unlimited' : String(v)),
    sequencer: () => { let v = 0; return { next: () => ++v, current: () => v }; },
    alert: () => {},
    renderError: () => {},
    toast: () => {},
    get: async (ep) => {
      endpoints.push(ep);
      if (ep === 'crm_cskh.api.dashboard.distribution') {
        return {
          scope: isBod ? 'all' : 'team',
          allow_pii: !isBod,
          pii_redacted: isBod,
          cards: { unique_customers: 20, eligible_unassigned: 4, assigned_work_items: 20, unassigned_work_items: 4, revoked_work_items: 0, closed_work_items: 2, active_claims: 20, failed_batches: 0, failed_runs: 0 },
          per_user: [u1, u2],
          assignment_events: 24,
          as_of: '2026-12-08 12:00:00',
        };
      }
      if (ep === 'crm_cskh.api.run_history.runs') {
        return {
          allow_pii: !isBod,
          items: isBod
            ? [{ row_index: 1, run_id: null, status: 'completed', rule_version: 1, created: 20, errors: 0, assigned: {}, finished_at: '2026-12-08 11:00:00' }]
            : [{ row_index: 1, run_id: 'DIST-01', status: 'completed', rule_version: 1, created: 20, errors: 0, assigned: { 'staff.a@crm.vn': 12, 'staff.b@crm.vn': 8 }, finished_at: '2026-12-08 11:00:00' }],
          total: 1,
        };
      }
      if (ep === 'crm_cskh.api.worker_intake.acceptance_board') {
        return {
          allow_pii: !isBod,
          summary: { self_sourced_period: 5, active_protected: 12, interview_scheduled: 3, working_1_to_6: 2, completed_7_days_period: 1, dropped_early: 0 },
          per_staff: [{ user: 'staff.a@crm.vn', full_name: 'Nguyễn Thị Lan', self_sourced_period: 5, active_protected: 12, interview_scheduled: 3, working_1_to_6: 2, completed_7_days_today: 1, completed_7_days_period: 1, dropped_period: 0 }],
        };
      }
      return { items: [] };
    },
  };

  const sandbox = {
    window: { location: { href: 'http://localhost/cskh/dashboard', search: '' } },
    document: { getElementById: (id) => byId[id] || (byId[id] = makeEl('div', { id })) },
    URLSearchParams, cskh, console, setTimeout, clearTimeout,
  };
  sandbox.window.cskh = cskh;
  vm.createContext(sandbox);
  vm.runInContext(dashboardSrc, sandbox);
  await new Promise(r => setTimeout(r, 30));

  const userOptions = byId['dash-user'].options.map(o => ({ value: o.value, text: o.textContent }));
  const tableTextAll = byId['dash-table-wrap'].allText();
  const rowsAll = byId['dash-table-wrap'].findAll(n => n.tagName === 'TR' && n.getAttribute('data-owner-key')).length;

  // Narrow by first user option -> verify filter keeps exact single row & numbers!
  byId['dash-user'].value = u1.user;
  await byId['dash-user'].trigger('change');
  const rowsFiltered = byId['dash-table-wrap'].findAll(n => n.tagName === 'TR' && n.getAttribute('data-owner-key')).length;
  const tableTextFiltered = byId['dash-table-wrap'].allText();

  return {
    endpoints,
    exportCsvHidden: !!byId['dash-export-csv'].hidden,
    acceptanceCardHidden: !!byId['dash-acceptance-card'].hidden,
    userOptions,
    tableTextAll,
    rowsAll,
    rowsFiltered,
    tableTextFiltered,
  };
}

(async () => {
  const ovBod = await runOverview('bod');
  const ovMgr = await runOverview('leader');
  const dashBod = await runDashboard('bod');
  const dashMgr = await runDashboard('leader');
  console.log(JSON.stringify({ ovBod, ovMgr, dashBod, dashMgr }));
})().catch(e => { console.error(e); process.exit(1); });
"""
		proc = subprocess.run(
			[node_bin, "-e", vm_script, p2_api_path, overview_js_path, dashboard_js_path],
			capture_output=True,
			text=True,
			encoding="utf-8",
		)
		self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
		out = json.loads(proc.stdout.strip().splitlines()[-1])

		# 1. Overview BOD assertions
		ov_bod = out["ovBod"]
		self.assertEqual(ov_bod["initialStaffParam"], "")
		self.assertEqual(ov_bod["filteredStaffParam"], "CSKH-1A2B3C4D")
		self.assertEqual(ov_bod["filteredRowCount"], 1)
		self.assertEqual(ov_bod["drillStaffRow"], "CSKH-1A2B3C4D")
		self.assertEqual(ov_bod["excelStaffParam"], "CSKH-1A2B3C4D")
		self.assertTrue(ov_bod["referrerHidden"])
		self.assertTrue(ov_bod["downloads"])
		self.assertEqual(
			ov_bod["staffOptions"][1],
			{"value": "CSKH-1A2B3C4D", "text": "Nhân sự CSKH-1A2B3C4D"},
		)
		for txt_label, txt in (
			("staffTable", ov_bod["staffTableTextBefore"]),
			("cohort", ov_bod["cohortText"]),
			("bottom", ov_bod["bottomText"]),
			("drill", ov_bod["drillText"]),
		):
			self.assertNotIn("@", txt, f"BOD {txt_label} leaked '@': {txt}")
			self.assertNotIn("stale.email", txt, f"BOD {txt_label} leaked stale email: {txt}")
		self.assertIn("Nhân sự CSKH-1A2B3C4D", ov_bod["staffTableTextBefore"])
		self.assertIn("CSKH-1A2B3C4D", ov_bod["staffTableTextBefore"])
		self.assertIn("75.0%", ov_bod["staffTableTextBefore"])
		self.assertNotIn("(CSKH-1A2B3C4D)", ov_bod["cohortText"])
		self.assertNotIn("SĐT:", ov_bod["bottomText"])

		# 2. Overview Sales Manager assertions (PII preserved in team scope; stale BOD code stripped)
		ov_mgr = out["ovMgr"]
		self.assertEqual(ov_mgr["initialStaffParam"], "")
		self.assertEqual(ov_mgr["filteredStaffParam"], "staff.a@crm.vn")
		self.assertEqual(ov_mgr["drillStaffRow"], "staff.a@crm.vn")
		self.assertEqual(ov_mgr["excelStaffParam"], "staff.a@crm.vn")
		self.assertFalse(ov_mgr["referrerHidden"])
		self.assertIn("Nguyễn Thị Lan", ov_mgr["staffTableTextBefore"])
		self.assertIn("@staff.a", ov_mgr["staffTableTextBefore"])
		self.assertEqual(
			ov_mgr["staffOptions"][1],
			{"value": "staff.a@crm.vn", "text": "CSKH: Nguyễn Thị Lan (staff.a@crm.vn)"},
		)

		# 3. Dashboard BOD assertions
		dash_bod = out["dashBod"]
		self.assertEqual(
			dash_bod["endpoints"],
			["crm_cskh.api.dashboard.distribution", "crm_cskh.api.run_history.runs"],
		)
		self.assertTrue(dash_bod["exportCsvHidden"])
		self.assertTrue(dash_bod["acceptanceCardHidden"])
		self.assertEqual(
			dash_bod["userOptions"][1],
			{"value": "CSKH-1A2B3C4D", "text": "Nhân sự CSKH-1A2B3C4D"},
		)
		self.assertEqual(dash_bod["rowsAll"], 2)
		self.assertEqual(dash_bod["rowsFiltered"], 1)
		self.assertNotIn("@", dash_bod["tableTextAll"])
		self.assertNotIn("Nguyễn Thị Lan", dash_bod["tableTextAll"])
		self.assertIn("Nhân sự CSKH-1A2B3C4D", dash_bod["tableTextFiltered"])
		self.assertIn("12", dash_bod["tableTextFiltered"])

		# 4. Dashboard Sales Manager assertions
		dash_mgr = out["dashMgr"]
		self.assertIn("crm_cskh.api.worker_intake.acceptance_board", dash_mgr["endpoints"])
		self.assertFalse(dash_mgr["exportCsvHidden"])
		self.assertFalse(dash_mgr["acceptanceCardHidden"])
		self.assertEqual(dash_mgr["rowsAll"], 2)
		self.assertEqual(dash_mgr["rowsFiltered"], 1)
		self.assertIn("Nguyễn Thị Lan (staff.a@crm.vn)", dash_mgr["tableTextFiltered"])

	def test_b1_progress_bod_anonymous_staff_menu_dashboard_entry_and_sales_manager_parity(self):
		"""B1 (`/cskh/progress`): BOD shows anonymous `CSKH-XXXXXXXX` codes with 0 PII & 0 background 403s,
		keeps menu & Dashboard BOD entry links, and preserves Sales Manager team-scoped PII and all counts."""
		import json
		import shutil
		import subprocess

		node_bin = shutil.which("node")
		if not node_bin:
			self.skipTest("node binary not available for progress.js VM verification")

		base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
		p2_api_path = os.path.join(base_dir, "public", "cskh", "p2-api.js")
		progress_js_path = os.path.join(base_dir, "public", "cskh", "progress.js")
		progress_html_path = os.path.join(base_dir, "www", "cskh", "progress.html")
		dashboard_html_path = os.path.join(base_dir, "www", "cskh", "dashboard.html")
		context_py_path = os.path.join(base_dir, "www", "cskh_context.py")

		with open(progress_html_path, encoding="utf-8") as fh:
			prog_html = fh.read()
		with open(dashboard_html_path, encoding="utf-8") as fh:
			dash_html = fh.read()
		with open(context_py_path, encoding="utf-8") as fh:
			ctx_src = fh.read()

		# Entry points from menu (BOD & Sales Manager) and Dashboard BOD must remain intact
		self.assertIn('href="/cskh/progress"', dash_html)
		self.assertIn('"route": "/cskh/progress"', ctx_src)
		self.assertIn('"progress"', ctx_src[ctx_src.index("ROLE_BOD:") : ctx_src.index('"Sales Manager":')])
		self.assertIn('id="prog-users-heading"', prog_html)
		self.assertIn('id="prog-users-note"', prog_html)
		self.assertIn('class="cskh-table-scroll"', prog_html)

		vm_script = r"""
const fs = require('fs');
const vm = require('vm');

const [p2ApiPath, progressJsPath] = process.argv.slice(1);
const p2ApiSrc = fs.readFileSync(p2ApiPath, 'utf8');
const progressSrc = fs.readFileSync(progressJsPath, 'utf8');

function makeEl(tag, attrs = {}, children = []) {
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(),
    attrs: {},
    children: [],
    style: {},
    hidden: false,
    value: '',
    textContent: '',
    listeners: {},
    classList: { add() {}, remove() {} },
    setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'id') this.id = String(v); },
    getAttribute(k) { return this.attrs[k] !== undefined ? this.attrs[k] : null; },
    appendChild(c) { if (c) { this.children.push(c); c.parentNode = this; } return c; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    allText() {
      const parts = [];
      if (this.textContent) parts.push(this.textContent);
      for (const ch of this.children) {
        if (typeof ch === 'string') parts.push(ch);
        else if (ch && ch.allText) parts.push(ch.allText());
      }
      return parts.join(' ').replace(/\s+/g, ' ').trim();
    },
    findAll(pred, out = []) {
      if (pred(this)) out.push(this);
      for (const ch of this.children) if (ch && ch.findAll) ch.findAll(pred, out);
      return out;
    },
  };
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === 'text') node.textContent = String(v);
    else if (k === 'class') node.className = String(v);
    else if (k === 'hidden') node.hidden = Boolean(v);
    else node.setAttribute(k, v);
  }
  for (const ch of (children || [])) {
    if (typeof ch === 'string') node.children.push(ch);
    else if (ch) node.appendChild(ch);
  }
  return node;
}

const VI = {
  'Anonymous staff code': 'Mã nhân sự ẩn danh',
  'Assignee': 'Người được giao',
  'Breakdown by anonymous staff code': 'Phân bổ theo mã nhân sự ẩn danh',
  'Breakdown by assignee in scope': 'Phân bổ theo nhân viên trong phạm vi',
  'Displays anonymous staff codes (0 PII) consistent with Overview; original names and emails are hidden.':
    'Hiển thị mã nhân sự ẩn danh (0 PII) nhất quán với Trang Tổng Quan; không hiển thị họ tên hay email gốc.',
};

async function runScenario(mode) {
  const isBod = mode === 'bod' || mode === 'bod_defensive';
  const endpoints = [];
  const byId = {};
  for (const id of [
    'prog-date-from', 'prog-date-to', 'prog-refresh', 'prog-clear-dates',
    'prog-tz-badge', 'prog-scope-badge', 'prog-alert', 'prog-loading',
    'prog-wi-card', 'prog-wi-metrics', 'prog-wi-coverage-metrics',
    'prog-dnc-card', 'prog-dnc-metrics', 'prog-att-card', 'prog-att-metrics',
    'prog-channel-breakdown', 'prog-cb-card', 'prog-cb-metrics',
    'prog-users-card', 'prog-users-heading', 'prog-users-note', 'prog-users-wrap',
  ]) {
    byId[id] = makeEl('div', { id });
  }

  const cskh = {
    t: (s) => VI[s] || s,
    el: (tag, attrs, children) => makeEl(tag, attrs, children),
    clear: (n) => { if (n) { n.children = []; n.textContent = ''; } },
    capabilities: () => ({ pii: !isBod, bod: isBod, leader: mode === 'leader', admin: false }),
    currentUser: () => (isBod ? 'bod.viewer@hrpartner.vn' : 'leader.nam@hrpartner.vn'),
    siteTimeZone: () => 'Asia/Ho_Chi_Minh',
    effectiveTimeZone: () => 'Asia/Ho_Chi_Minh',
    stateBadge: (s) => 'b-' + s,
    channelLabel: (ch) => ch,
    formatNumber: (v) => String(v || 0),
    formatDate: (d) => d || '—',
    scopeLabel: (s) => (s === 'all' ? 'Toàn hệ thống' : s === 'team' ? 'Phạm vi đội' : s),
    sequencer: () => { let v = 0; return { next: () => ++v, current: () => v }; },
    renderError: () => {},
    get: async (ep, params) => {
      endpoints.push({ ep, params: Object.assign({}, params || {}) });
      if (ep === 'crm_cskh.api.workflow.progress_summary') {
        const perUser =
          mode === 'bod'
            ? [
                {
                  user: 'CSKH-1A2B3C4D',
                  display_name: 'Nhân sự CSKH-1A2B3C4D',
                  is_anonymized: true,
                  team: 'NODE-NORTH',
                  assigned: 5, in_progress: 7, on_hold: 2, closed: 3,
                  effective_attempts: 32, connected_attempts: 22, open_followups: 4, overdue_followups: 1,
                },
                {
                  user: 'CSKH-5E6F7A8B',
                  display_name: 'Nhân sự CSKH-5E6F7A8B',
                  is_anonymized: true,
                  team: 'NODE-SOUTH',
                  assigned: 3, in_progress: 4, on_hold: 1, closed: 2,
                  effective_attempts: 19, connected_attempts: 13, open_followups: 2, overdue_followups: 0,
                },
              ]
            : mode === 'bod_defensive'
              ? [
                  {
                    user: 'leaked.staff@hrpartner.vn',
                    display_name: 'leaked.staff@hrpartner.vn',
                    team: 'team.email@hrpartner.vn',
                    assigned: 2, in_progress: 1, on_hold: 0, closed: 1,
                    effective_attempts: 6, connected_attempts: 4, open_followups: 1, overdue_followups: 0,
                  },
                ]
              : [
                  {
                    user: 'staff.a@crm.vn',
                    display_name: 'Nguyễn Thị Lan',
                    is_anonymized: false,
                    team: 'NODE-NORTH',
                    assigned: 5, in_progress: 7, on_hold: 2, closed: 3,
                    effective_attempts: 32, connected_attempts: 22, open_followups: 4, overdue_followups: 1,
                  },
                  {
                    user: 'staff.b@crm.vn',
                    is_anonymized: false,
                    team: 'NODE-NORTH',
                    assigned: 4, in_progress: 5, on_hold: 1, closed: 1,
                    effective_attempts: 21, connected_attempts: 14, open_followups: 2, overdue_followups: 0,
                  },
                ];
        return {
          scope: isBod ? 'all' : 'team',
          allow_pii: !isBod,
          pii_redacted: isBod,
          as_of: '2026-12-08 13:00:00',
          cards: {
            total_active_owned: isBod ? 22 : 24,
            assigned: isBod ? 8 : 9,
            in_progress: isBod ? 11 : 12,
            on_hold: 3,
            closed: isBod ? 5 : 4,
            unattempted_work_items: 4,
            attempted_work_items: 18,
            attempted_unconnected_work_items: 5,
            connected_work_items: 13,
            dnc_leads: 1,
            effective_attempts: isBod ? 51 : 53,
            connected_attempts: isBod ? 35 : 36,
            unreached_attempts: isBod ? 16 : 17,
            pending_corrections: 0,
            open_followups: 6,
            due_today_followups: 3,
            overdue_followups: 1,
          },
          by_channel: { call: 40, zalo: 11 },
          per_user: perUser,
        };
      }
      throw new Error('Unexpected endpoint: ' + ep);
    },
  };

  const sandbox = { window: {}, document: { getElementById: (id) => byId[id] || null }, cskh, console, setTimeout, clearTimeout };
  sandbox.window.cskh = cskh;
  vm.createContext(sandbox);
  vm.runInContext(p2ApiSrc, sandbox);
  sandbox.cskhP2Api = sandbox.window.cskhP2Api;
  vm.runInContext(progressSrc, sandbox);
  await new Promise(r => setTimeout(r, 30));

  const ths = byId['prog-users-wrap'].findAll(n => n.tagName === 'TH').map(n => n.allText());
  const trs = byId['prog-users-wrap'].findAll(n => n.tagName === 'TR' && n.parentNode && n.parentNode.tagName === 'TBODY');
  return {
    endpoints: endpoints.map(e => e.ep),
    heading: byId['prog-users-heading'].allText(),
    noteHidden: !!byId['prog-users-note'].hidden,
    noteText: byId['prog-users-note'].allText(),
    headers: ths,
    rowCount: trs.length,
    ownerKeys: trs.map(tr => tr.getAttribute('data-owner-key')),
    rowsText: trs.map(tr => tr.allText()),
    tableText: byId['prog-users-wrap'].allText(),
    wiText: byId['prog-wi-metrics'].allText(),
    attText: byId['prog-att-metrics'].allText(),
    cbText: byId['prog-cb-metrics'].allText(),
  };
}

(async () => {
  const bod = await runScenario('bod');
  const bodDef = await runScenario('bod_defensive');
  const mgr = await runScenario('leader');
  console.log(JSON.stringify({ bod, bodDef, mgr }));
})().catch(e => { console.error(e); process.exit(1); });
"""
		proc = subprocess.run(
			[node_bin, "-e", vm_script, p2_api_path, progress_js_path],
			capture_output=True,
			text=True,
			encoding="utf-8",
		)
		self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
		out = json.loads(proc.stdout.strip().splitlines()[-1])

		# 1. BOD canonical anonymous mode
		bod = out["bod"]
		self.assertEqual(bod["endpoints"], ["crm_cskh.api.workflow.progress_summary"])
		self.assertEqual(bod["heading"], "Phân bổ theo mã nhân sự ẩn danh")
		self.assertFalse(bod["noteHidden"])
		self.assertEqual(bod["headers"][0], "Mã nhân sự ẩn danh")
		self.assertEqual(bod["rowCount"], 2)
		self.assertEqual(bod["ownerKeys"], ["CSKH-1A2B3C4D", "CSKH-5E6F7A8B"])
		self.assertNotIn("@", bod["tableText"])
		self.assertNotIn("Nguyễn Thị Lan", bod["tableText"])
		self.assertIn("Nhân sự CSKH-1A2B3C4D CSKH-1A2B3C4D NODE-NORTH 5 7 2 3 32 22 4 1", bod["rowsText"][0])
		self.assertIn("Nhân sự CSKH-5E6F7A8B CSKH-5E6F7A8B NODE-SOUTH 3 4 1 2 19 13 2 0", bod["rowsText"][1])
		self.assertIn("51", bod["attText"])
		self.assertIn("35", bod["attText"])

		# 2. BOD defensive fail-closed check (never leaks @ even if stale email arrives)
		bod_def = out["bodDef"]
		self.assertNotIn("@", bod_def["tableText"])
		self.assertNotIn("leaked.staff", bod_def["tableText"])
		self.assertEqual(bod_def["ownerKeys"], [None])
		self.assertIn("Nhân sự #1 — 2 1 0 1 6 4 1 0", bod_def["rowsText"][0])

		# 3. Sales Manager team-scoped PII parity
		mgr = out["mgr"]
		self.assertEqual(mgr["endpoints"], ["crm_cskh.api.workflow.progress_summary"])
		self.assertEqual(mgr["heading"], "Phân bổ theo nhân viên trong phạm vi")
		self.assertTrue(mgr["noteHidden"])
		self.assertEqual(mgr["headers"][0], "Người được giao")
		self.assertEqual(mgr["rowCount"], 2)
		self.assertEqual(mgr["ownerKeys"], ["staff.a@crm.vn", "staff.b@crm.vn"])
		self.assertIn("Nguyễn Thị Lan (staff.a@crm.vn) NODE-NORTH 5 7 2 3 32 22 4 1", mgr["rowsText"][0])
		self.assertIn("staff.b@crm.vn NODE-NORTH 4 5 1 1 21 14 2 0", mgr["rowsText"][1])
		self.assertNotIn("CSKH-", mgr["tableText"])

	def test_p3_bod_anonymized_aggregate_and_detail_gating_runtime(self):
		"""Verify P3 UI across all 5 management screens for BOD (0-PII, anonymous filter, aggregate CSV, 0 403s) vs Sales Manager."""
		import json
		import shutil
		import subprocess

		root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
		public_dir = os.path.join(root, "public", "cskh")
		www_dir = os.path.join(root, "www", "cskh")

		with open(os.path.join(www_dir, "sla-operations.html"), encoding="utf-8") as fh:
			sla_html = fh.read()
		self.assertIn(
			'cskh_capabilities.get("can_export_report") and cskh_capabilities.get("pii")',
			sla_html,
		)

		node_bin = shutil.which("node")
		if not node_bin:
			self.skipTest("node runtime unavailable")

		vm_script = r"""
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const pubDir = process.argv[1];
const readJs = (name) => fs.readFileSync(path.join(pubDir, name), 'utf8');

function makeEl(tag, attrs, children) {
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(),
    attributes: {},
    style: {},
    children: [],
    childNodes: [],
    listeners: {},
    hidden: false,
    disabled: false,
    checked: false,
    value: '',
    textContent: '',
    parentNode: null,
    get firstChild() { return this.childNodes[0] || null; },
    setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'id') this.id = String(v); if (k === 'value') this.value = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    appendChild(ch) {
      if (ch == null) return ch;
      if (typeof ch === 'string') {
        const tn = { nodeType: 3, textContent: ch, allText: () => ch };
        this.children.push(tn);
        this.childNodes.push(tn);
        return tn;
      }
      ch.parentNode = this;
      this.children.push(ch);
      this.childNodes.push(ch);
      return ch;
    },
    removeChild(ch) {
      const idx = this.childNodes.indexOf(ch);
      if (idx >= 0) { this.childNodes.splice(idx, 1); this.children.splice(idx, 1); }
    },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    trigger(ev, payload) {
      if (typeof this['on' + ev] === 'function') this['on' + ev](payload || { target: this });
      for (const fn of this.listeners[ev] || []) fn(payload || { target: this });
    },
    allText() {
      const parts = [];
      if (this.textContent) parts.push(this.textContent);
      for (const ch of this.children) {
        if (ch && typeof ch.allText === 'function') parts.push(ch.allText());
        else if (ch && ch.textContent) parts.push(ch.textContent);
      }
      return parts.join(' ').replace(/\s+/g, ' ').trim();
    },
    findAll(pred, out = []) {
      if (pred(this)) out.push(this);
      for (const ch of this.children) {
        if (ch && typeof ch.findAll === 'function') ch.findAll(pred, out);
      }
      return out;
    },
  };
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === 'text') node.textContent = String(v ?? '');
    else if (k === 'value') node.value = String(v ?? '');
    else if (k === 'hidden') node.hidden = !!v;
    else if (k === 'checked') node.checked = !!v;
    else if (k === 'disabled') node.disabled = !!v;
    else if (k.startsWith('on') && typeof v === 'function') node[k] = v;
    else node.setAttribute(k, v);
  }
  for (const ch of children || []) {
    if (ch !== null && ch !== undefined) node.appendChild(ch);
  }
  return node;
}

const VI = {
  'Anonymous staff code': 'Mã nhân sự ẩn danh',
  'Employee': 'Nhân viên marketing',
  'Drill down': 'Truy vết',
  'Actions': 'Thao tác',
  'Export report': 'Xuất báo cáo',
  'Team at event': 'Đội nhóm tại thời điểm sự kiện',
  'BOD aggregate-only mode: per-record SLA obligation details, metric drill-down, and detail CSV export are restricted by authorization policy. Use aggregate reports to view metrics and download aggregate CSV.':
    'Chế độ tổng hợp dành cho Ban Giám đốc: chi tiết nghĩa vụ SLA từng hồ sơ, xem chi tiết chỉ số và tải CSV chi tiết bị giới hạn theo phân quyền.',
  'Displays anonymous staff codes (0 PII) consistent with Overview; original names and emails are hidden.':
    'Hiển thị mã nhân sự ẩn danh (0 PII) nhất quán với Trang Tổng Quan; không hiển thị họ tên hay email gốc.',
};

async function runPage(pageJs, role, urlSearch) {
  const isBod = role === 'bod';
  const calls = [];
  const byId = {};
  for (const id of [
    'p3-banners', 'p3-filter-host', 'p3-watermark-host', 'p3-state-alert',
    'p3-main-content', 'p3-modal-host', 'p3-btn-export', 'p3-btn-revisions',
  ]) {
    byId[id] = makeEl(id.startsWith('p3-btn-') ? 'button' : 'div', { id });
  }
  if (isBod && pageJs === 'sla-operations.js') {
    delete byId['p3-btn-export'];
  }

  const metricSample = {
    FIRST_ATTEMPT_SLA_RATE: {
      metric_code: 'FIRST_ATTEMPT_SLA_RATE',
      label_vi: 'Tỷ lệ liên hệ đầu tiên đúng hạn',
      value: isBod ? 88.0 : 90.0,
      numerator: isBod ? 44 : 18,
      denominator: isBod ? 50 : 20,
      unit: 'percent',
      status: 'fresh',
      drilldown_supported: true,
    },
    CONNECTED_RATE: {
      metric_code: 'CONNECTED_RATE',
      label_vi: 'Tỷ lệ kết nối',
      value: 75.0,
      numerator: 15,
      denominator: 20,
      unit: 'percent',
      status: 'fresh',
      drilldown_supported: true,
    },
    PROCESS_SCORE: {
      metric_code: 'PROCESS_SCORE',
      label_vi: 'Điểm tuân thủ quy trình',
      value: 86.5,
      numerator: 73.5,
      denominator: 85,
      unit: 'score_100',
      status: 'provisional',
      valid_weight: 85,
      drilldown_supported: false,
    },
  };

  const bodEmployees = [
    {
      employee_id: 'CSKH-1A2B3C4D',
      employee_name: 'Nhân sự CSKH-1A2B3C4D',
      is_anonymized: true,
      team_id: null,
      team_name: null,
      intervals_count: 20,
      work_items_touched: 18,
      attempt_breakdown: { attempted: 32, connected: 22, verified: 0 },
      metrics: {
        PROCESS_SCORE: { value: 91.0, status: 'provisional', valid_weight: 85 },
        FIRST_ATTEMPT_SLA_RATE: { value: 90.0, numerator: 18, denominator: 20, unit: 'percent', status: 'fresh' },
        CONNECTED_RATE: { value: 75.0, numerator: 15, denominator: 20, unit: 'percent', status: 'fresh' },
      },
    },
    {
      employee_id: 'CSKH-5E6F7A8B',
      employee_name: 'Nhân sự CSKH-5E6F7A8B',
      is_anonymized: true,
      team_id: null,
      team_name: null,
      intervals_count: 14,
      work_items_touched: 12,
      attempt_breakdown: { attempted: 21, connected: 14, verified: 0 },
      metrics: {
        PROCESS_SCORE: { value: 84.0, status: 'provisional', valid_weight: 85 },
        FIRST_ATTEMPT_SLA_RATE: { value: 85.0, numerator: 17, denominator: 20, unit: 'percent', status: 'fresh' },
        CONNECTED_RATE: { value: 70.0, numerator: 14, denominator: 20, unit: 'percent', status: 'fresh' },
      },
    },
  ];
  const mgrEmployees = [
    {
      employee_id: 'staff.a@crm.vn',
      employee_name: 'Nguyễn Thị Lan',
      is_anonymized: false,
      team_id: 'NODE-NORTH',
      team_name: 'Khu vực Miền Bắc',
      intervals_count: 20,
      work_items_touched: 18,
      attempt_breakdown: { attempted: 32, connected: 22, verified: 0 },
      metrics: {
        PROCESS_SCORE: { value: 91.0, status: 'provisional', valid_weight: 85 },
        FIRST_ATTEMPT_SLA_RATE: { value: 90.0, numerator: 18, denominator: 20, unit: 'percent', status: 'fresh' },
        CONNECTED_RATE: { value: 75.0, numerator: 15, denominator: 20, unit: 'percent', status: 'fresh' },
      },
    },
  ];

  const sandbox = {
    console, Intl, Date, Math, Number, String, Boolean, Array, Object, RegExp, JSON, Error, Promise,
    URLSearchParams, encodeURIComponent, setTimeout, clearTimeout,
    performance: { now: () => 1000 },
    crypto: { randomUUID: () => '00000000-0000-4000-8000-000000000001' },
    navigator: {},
    location: { search: urlSearch || '' },
    document: {
      querySelector: () => null,
      getElementById: (id) => {
        if (byId[id]) return byId[id];
        for (const root of Object.values(byId)) {
          const found = root.findAll((n) => n.id === id || n.getAttribute('id') === id);
          if (found.length) return found[0];
        }
        return null;
      },
      createElement: (tag) => makeEl(tag),
      createElementNS: (_ns, tag) => makeEl(tag),
      createTextNode: (text) => ({ nodeType: 3, textContent: String(text ?? ''), allText: () => String(text ?? '') }),
    },
    fetch: async (url, init) => {
      const u = new URL(String(url), 'http://127.0.0.1');
      const ep = u.pathname.replace(/^\/api\/method\//, '');
      const params = Object.fromEntries(u.searchParams.entries());
      let body = null;
      if (init && init.body) {
        try { body = JSON.parse(init.body); } catch (_e) { body = init.body; }
      }
      calls.push({ method: (init && init.method) || 'GET', ep, params, body });
      const actorScope = {
        user: isBod ? 'bod.viewer@crm.vn' : 'leader.nam@crm.vn',
        role_profile: isBod ? 'bod' : 'team_leader',
        pii_allowed: !isBod,
        drilldown_allowed: !isBod,
        detail_export_allowed: !isBod,
        qa_enabled: false,
      };
      const envelope = {
        ok: true,
        allow_pii: !isBod,
        pii_redacted: isBod,
        actor_scope: actorScope,
        period: { period_type: 'monthly', period_key: '2026-12', from_date: '2026-12-01', to_date: '2026-12-31', timezone: 'Asia/Ho_Chi_Minh' },
        freshness: { run_id: 'RUN-001', snapshot_status: 'fresh', as_of: '2026-12-08T13:00:00+07:00', source_watermark: '2026-12-08T12:55:00+07:00', metric_version: 'cskh-metrics-v2' },
        policy_notice: { config_stage: 'DEV_CONFIGURABLE', production_approved: false },
      };

      if (isBod && (ep === 'crm_cskh.api.p3_reporting.get_metric_drilldown' || ep === 'crm_cskh.api.sla.list_obligations')) {
        return { ok: false, status: 403, json: async () => ({ code: 'FORBIDDEN_SCOPE', message: 'Forbidden for BOD' }) };
      }
      if (ep === 'crm_cskh.api.p3_reporting.get_filter_options') {
        return {
          ok: true, status: 200,
          json: async () => ({
            message: Object.assign({}, envelope, {
              campaigns: [{ value: 'CAMP-01', label: 'Chiến dịch KCN Bắc' }],
              teams: isBod
                ? [{ value: 'NODE-NORTH', label: 'Khu vực Miền Bắc' }, { value: 'NODE-SOUTH', label: 'Khu vực Miền Nam' }]
                : [{ value: 'NODE-NORTH', label: 'Khu vực Miền Bắc' }],
              employees: isBod
                ? [
                    { value: 'CSKH-1A2B3C4D', label: 'Nhân sự CSKH-1A2B3C4D', is_anonymized: true },
                    { value: 'CSKH-5E6F7A8B', label: 'Nhân sự CSKH-5E6F7A8B', is_anonymized: true },
                  ]
                : [{ value: 'staff.a@crm.vn', label: 'Nguyễn Thị Lan', is_anonymized: false }],
              lead_sources: [{ value: 'Facebook Ads', label: 'Facebook Ads' }],
              revisions: [],
            }),
          }),
        };
      }
      if (ep === 'crm_cskh.api.p3_reporting.get_executive_overview') {
        return {
          ok: true, status: 200,
          json: async () => ({
            message: Object.assign({}, envelope, {
              metrics: metricSample,
              teams_summary: [
                { team_id: 'NODE-NORTH', team_name: 'Khu vực Miền Bắc', ownership_intervals_count: 20, metrics: metricSample },
              ],
              alerts: [],
              trend_series: [{ period_label: '2026-12-08', first_touch_on_time_rate: 88.0 }],
            }),
          }),
        };
      }
      if (ep === 'crm_cskh.api.p3_reporting.get_team_comparison') {
        return {
          ok: true, status: 200,
          json: async () => ({
            message: Object.assign({}, envelope, {
              metrics: metricSample,
              rows: [
                { team_id: 'NODE-NORTH', team_name: 'Khu vực Miền Bắc', active_staff_count: 2, ownership_intervals_count: 20, metrics: metricSample },
              ],
              pagination: { page: 1, page_size: 20, total: 1 },
            }),
          }),
        };
      }
      if (ep === 'crm_cskh.api.p3_reporting.get_employee_quality') {
        const src = isBod ? bodEmployees : mgrEmployees;
        const rows = params.employee ? src.filter((r) => r.employee_id === params.employee) : src;
        return {
          ok: true, status: 200,
          json: async () => ({
            message: Object.assign({}, envelope, { rows, pagination: { page: 1, page_size: 20, total: rows.length } }),
          }),
        };
      }
      if (ep === 'crm_cskh.api.p3_reporting.get_campaign_quality') {
        return {
          ok: true, status: 200,
          json: async () => ({
            message: Object.assign({}, envelope, {
              rows: [
                {
                  campaign_id: 'CAMP-01', campaign_name: 'Chiến dịch KCN Bắc', lead_source: 'Facebook Ads',
                  distinct_work_items: 12, ownership_intervals_count: 15, metrics: metricSample,
                },
              ],
              pagination: { page: 1, page_size: 20, total: 1 },
            }),
          }),
        };
      }
      if (ep === 'crm_cskh.api.sla.list_obligations') {
        return {
          ok: true, status: 200,
          json: async () => ({
            message: Object.assign({}, envelope, {
              rows: [
                {
                  obligation_id: 'OB-001', work_item: 'WI-001', obligation_type: 'FIRST_ATTEMPT',
                  owner_user: 'staff.a@crm.vn', team_id: 'NODE-NORTH', team_name: 'Khu vực Miền Bắc',
                  customer_name: 'Trần Văn Công', phone: '0901234567', status: 'breached_open',
                  effective_due_at: '2026-12-08T10:00:00+07:00',
                },
              ],
              pagination: { page: 1, page_size: 20, total: 1 },
            }),
          }),
        };
      }
      if (ep === 'crm_cskh.api.p3_reporting.request_export') {
        if (isBod && body && (body.report_type === 'metric_drilldown' || Number(body.include_pii) === 1)) {
          return { ok: false, status: 403, json: async () => ({ code: 'FORBIDDEN_SCOPE', message: 'Forbidden' }) };
        }
        return {
          ok: true, status: 200,
          json: async () => ({
            message: {
              ok: true, export_id: 'EXP-001', report_type: body.report_type, status: 'completed',
              row_count: 1, download_endpoint: '/api/method/crm_cskh.api.p3_reporting.download_export?export_id=EXP-001',
            },
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ message: Object.assign({}, envelope, { rows: [], pagination: { total: 0 } }) }) };
    },
  };
  sandbox.window = sandbox;
  sandbox.window.cskhTimezone = { site: 'Asia/Ho_Chi_Minh', user: '', effective: 'Asia/Ho_Chi_Minh', server_now_iso: '2026-12-08T13:00:00+07:00' };
  sandbox.window.cskhUser = isBod ? 'bod.viewer@crm.vn' : 'leader.nam@crm.vn';
  sandbox.window.cskhCapabilities = {
    admin: false,
    bod: isBod,
    leader: !isBod,
    staff: false,
    leader_root_team: isBod ? '' : 'NODE-NORTH',
    pii: !isBod,
    p3_enabled: true,
    qa_enabled: false,
    can_recompute_kpi: false,
    can_waive_sla: false,
    can_export_report: true,
  };
  sandbox.window.cskhI18n = VI;
  sandbox.window.cskhErrorTexts = {};
  sandbox.window.frappe = { csrf_token: 'csrf-p3-test' };

  vm.createContext(sandbox);
  vm.runInContext(readJs('cskh.js'), sandbox, { filename: 'cskh.js' });
  vm.runInContext(readJs('p3-api.js'), sandbox, { filename: 'p3-api.js' });
  vm.runInContext(readJs('p3-widgets.js'), sandbox, { filename: 'p3-widgets.js' });
  vm.runInContext(readJs(pageJs), sandbox, { filename: pageJs });
  await new Promise((r) => setTimeout(r, 40));

  const mainText = byId['p3-main-content'].allText();
  const filterText = byId['p3-filter-host'].allText();
  const drillBtns = byId['p3-main-content'].findAll(
    (n) => n.tagName === 'BUTTON' && (n.getAttribute('data-drilldown-metric') || n.getAttribute('data-drilldown-employee') || n.getAttribute('data-drilldown-campaign') || n.allText() === 'Truy vết')
  );
  const ths = byId['p3-main-content'].findAll((n) => n.tagName === 'TH').map((n) => n.allText());
  const trs = byId['p3-main-content'].findAll((n) => n.tagName === 'TR' && n.parentNode && n.parentNode.tagName === 'TBODY');
  const exportBtn = byId['p3-btn-export'] || null;
  const empSelect = sandbox.document.getElementById('p3-filter-employee');

  let filteredRowCount = null;
  let exportReqBody = null;
  if (pageJs === 'employee-quality.js' && empSelect) {
    const pickVal = isBod ? 'CSKH-1A2B3C4D' : 'staff.a@crm.vn';
    empSelect.value = pickVal;
    empSelect.trigger('change', { target: empSelect });
    await new Promise((r) => setTimeout(r, 40));
    const afterTrs = byId['p3-main-content'].findAll((n) => n.tagName === 'TR' && n.parentNode && n.parentNode.tagName === 'TBODY');
    filteredRowCount = afterTrs.length;
  }
  if (exportBtn && !exportBtn.hidden && pageJs === 'employee-quality.js') {
    exportBtn.trigger('click');
    const purposeInput = sandbox.document.getElementById('p3-export-purpose');
    const submitBtn = sandbox.document.getElementById('p3-export-submit');
    if (purposeInput && submitBtn) {
      purposeInput.value = 'Kiểm tra xuất CSV P3';
      submitBtn.trigger('click');
      await new Promise((r) => setTimeout(r, 40));
      const postCall = calls.find((c) => c.ep === 'crm_cskh.api.p3_reporting.request_export');
      exportReqBody = postCall ? postCall.body : null;
    }
  }

  return {
    endpoints: calls.map((c) => c.ep),
    drilldownBtnCount: drillBtns.length,
    exportBtnVisible: Boolean(exportBtn && !exportBtn.hidden),
    headers: ths,
    rowCount: trs.length,
    filteredRowCount,
    dataEmployees: trs.map((tr) => tr.getAttribute('data-employee')).filter(Boolean),
    empOptions: empSelect ? empSelect.children.map((o) => ({ value: o.value, text: o.allText() })) : null,
    hasSlaTable: Boolean(sandbox.document.getElementById('p3-sla-table')),
    hasBodRestrictedBanner: byId['p3-main-content'].findAll((n) => n.getAttribute('data-banner') === 'bod-sla-detail-restricted').length > 0,
    mainText,
    filterText,
    exportReqBody,
  };
}

(async () => {
  const result = {
    bod_overview: await runPage('quality-overview.js', 'bod'),
    bod_team: await runPage('team-quality.js', 'bod'),
    bod_employee: await runPage('employee-quality.js', 'bod', '?employee=staff.a@crm.vn'),
    bod_campaign: await runPage('campaign-quality.js', 'bod'),
    bod_sla: await runPage('sla-operations.js', 'bod'),
    mgr_overview: await runPage('quality-overview.js', 'leader'),
    mgr_employee: await runPage('employee-quality.js', 'leader'),
    mgr_campaign: await runPage('campaign-quality.js', 'leader'),
    mgr_sla: await runPage('sla-operations.js', 'leader'),
  };
  console.log(JSON.stringify(result));
})().catch((e) => { console.error(e); process.exit(1); });
"""
		proc = subprocess.run(
			[node_bin, "-e", vm_script, public_dir],
			capture_output=True,
			text=True,
			encoding="utf-8",
		)
		self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
		out = json.loads(proc.stdout.strip().splitlines()[-1])

		# 1. BOD across all 5 management screens: 0 drilldown buttons, 0 forbidden API calls, 0 raw emails
		for key in ("bod_overview", "bod_team", "bod_employee", "bod_campaign", "bod_sla"):
			res = out[key]
			self.assertEqual(res["drilldownBtnCount"], 0, f"{key} leaked drilldown buttons")
			self.assertNotIn("crm_cskh.api.p3_reporting.get_metric_drilldown", res["endpoints"])
			self.assertNotIn("crm_cskh.api.sla.list_obligations", res["endpoints"])
			self.assertNotIn("@", res["mainText"], f"{key} leaked @ in main DOM")
			self.assertNotIn("@", res["filterText"], f"{key} leaked @ in filter DOM")
			self.assertNotIn("Nguyễn Thị Lan", res["mainText"])

		# 2. BOD aggregate CSV export enabled on 4 aggregate screens, hidden on sla-operations (detail CSV)
		for key in ("bod_overview", "bod_team", "bod_employee", "bod_campaign"):
			self.assertTrue(out[key]["exportBtnVisible"], f"{key} must allow aggregate CSV export for BOD")
		self.assertFalse(out["bod_sla"]["exportBtnVisible"])
		self.assertFalse(out["bod_sla"]["hasSlaTable"])
		self.assertTrue(out["bod_sla"]["hasBodRestrictedBanner"])

		# 3. BOD /cskh/employee-quality: anonymous code dropdown, sanitized URL param, anonymous filter + CSV export
		bod_emp = out["bod_employee"]
		self.assertIn("Mã nhân sự ẩn danh", bod_emp["headers"])
		self.assertNotIn("Thao tác", bod_emp["headers"])
		self.assertEqual(bod_emp["rowCount"], 2)
		self.assertEqual(bod_emp["filteredRowCount"], 1)
		self.assertEqual(bod_emp["dataEmployees"], ["CSKH-1A2B3C4D", "CSKH-5E6F7A8B"])
		self.assertEqual(
			[o["value"] for o in bod_emp["empOptions"]],
			["", "CSKH-1A2B3C4D", "CSKH-5E6F7A8B"],
		)
		self.assertEqual(bod_emp["exportReqBody"]["report_type"], "employee_quality")
		self.assertEqual(bod_emp["exportReqBody"]["scope_type"], "employee")
		self.assertEqual(bod_emp["exportReqBody"]["scope_id"], "CSKH-1A2B3C4D")
		self.assertEqual(bod_emp["exportReqBody"]["include_pii"], 0)

		# 4. Sales Manager keeps full team-scoped drilldowns, SLA table, and both aggregate & detail CSV export
		self.assertGreater(out["mgr_overview"]["drilldownBtnCount"], 0)
		self.assertGreater(out["mgr_employee"]["drilldownBtnCount"], 0)
		self.assertIn("Nhân viên marketing", out["mgr_employee"]["headers"])
		self.assertIn("Thao tác", out["mgr_employee"]["headers"])
		self.assertEqual(out["mgr_employee"]["dataEmployees"], ["staff.a@crm.vn"])
		self.assertIn("Nguyễn Thị Lan", out["mgr_employee"]["mainText"])
		self.assertGreater(out["mgr_campaign"]["drilldownBtnCount"], 0)
		self.assertTrue(out["mgr_sla"]["exportBtnVisible"])
		self.assertTrue(out["mgr_sla"]["hasSlaTable"])
		self.assertIn("crm_cskh.api.sla.list_obligations", out["mgr_sla"]["endpoints"])

	def test_def_ui_01_02_04_05_regression_suite(self) -> None:
		"""Regression guard for DEF-UI-02 (sheet switch header auto-detect), DEF-UI-04 (BOD /cskh/my-customers 403), DEF-UI-01 (filtered business error without internal leaks), and DEF-UI-05 (7 vs 8 workday labels)."""
		import csv
		import json
		import shutil
		import subprocess
		from unittest import mock

		from crm_cskh import worker_care_strings
		from crm_cskh.services import runtime_cache
		from crm_cskh.www import cskh_context
		from crm_cskh.www.cskh import my_customers as my_customers_page

		def _read_app(rel_path: str) -> str:
			with open(os.path.join(_APP_ROOT, "crm_cskh", rel_path), encoding="utf-8") as fh:
				return fh.read()

		# --- DEF-UI-04: Pure BOD denied on /cskh/my-customers; Staff/Leader/Admin allowed ---
		stub_ui_bundle = {
			"error_codes": [],
			"i18n": {},
			"error_texts": {},
			"error_codes_json": "[]",
			"i18n_json": "{}",
			"error_texts_json": "{}",
			"asset_version": "test",
		}
		stub_branding = {
			"splash_image": "",
			"favicon": "",
			"brand_html": "",
			"banner_image": "",
			"app_logo": "",
		}
		with (
			mock.patch.object(cskh_context, "_get_or_init_csrf_token", return_value="csrf-tok"),
			mock.patch.object(cskh_context, "is_p3_enabled", return_value=False),
			mock.patch.object(cskh_context, "is_qa_enabled", return_value=False),
			mock.patch.object(frappe, "_", side_effect=lambda s, **_k: s),
			mock.patch.object(
				frappe,
				"throw",
				side_effect=lambda msg, exc=frappe.ValidationError, **_k: (_ for _ in ()).throw(exc(msg)),
			),
			mock.patch.object(cskh_context, "_", side_effect=lambda s, **_k: s),
			mock.patch.object(my_customers_page, "_", side_effect=lambda s, **_k: s),
			mock.patch.object(
				cskh_context,
				"timezone_context",
				return_value={"site": "Asia/Ho_Chi_Minh", "effective": "Asia/Ho_Chi_Minh"},
			),
			mock.patch.object(runtime_cache, "get_static_cskh_ui_bundle", return_value=stub_ui_bundle),
			mock.patch.object(runtime_cache, "get_website_branding", return_value=stub_branding),
		):
			frappe.session.user = "bod@crm.vn"
			with self.assertRaises(frappe.PermissionError):
				my_customers_page.get_context(frappe._dict(boot={}))

			for allowed_u in ("staff.a@crm.vn", "mgr.north@crm.vn", "admin@crm.vn"):
				frappe.session.user = allowed_u
				ctx = my_customers_page.get_context(frappe._dict(boot={}))
				self.assertEqual(ctx.cskh_route, "/cskh/my-customers")

		my_cust_html = _read_app("www/cskh/my-customers.html")
		my_cust_js = _read_app("public/cskh/my-customers.js")
		self.assertNotIn("caps.admin || caps.bod", my_cust_js)
		self.assertIn(
			'{% if (cskh_capabilities or {}).get("pii") %}\n<a class="cskh-btn is-small" href="/cskh/callbacks">',
			my_cust_html,
		)

		# --- DEF-UI-05: Synchronized > 7 days (>= 8 workdays) labels across strings & vi.csv ---
		vi_map = {}
		with open(
			os.path.join(_APP_ROOT, "crm_cskh", "translations", "vi.csv"), encoding="utf-8", newline=""
		) as fh:
			for row in csv.reader(fh):
				if len(row) >= 2 and row[0]:
					vi_map[row[0]] = row[1]

		for key, expected_tokens in (
			("Working (1-6 days)", ("1-7 công",)),
			("Completed 7 workdays", ("trên 7 ngày", "8 công")),
			("Dropped before 7 days", ("< 8 công",)),
			("7-workday stage", ("trên 7 ngày", "8 công")),
			(
				"Source workers, protect phone numbers instantly, and track care until 7 workdays.",
				("trên 7 ngày", "8 ngày công"),
			),
		):
			tr_py = worker_care_strings.TRANSLATIONS[key]
			tr_csv = vi_map[key]
			self.assertEqual(tr_py, tr_csv, f"Mismatch between worker_care_strings and vi.csv for {key!r}")
			for tok in expected_tokens:
				self.assertIn(tok, tr_csv, f"Missing {tok!r} in vi.csv translation for {key!r}: {tr_csv!r}")
			self.assertNotIn("1-6 công", tr_csv)
			self.assertNotIn("Đạt đủ 7 ngày công", tr_csv)
			self.assertNotIn("Nghỉ sớm trước 7 công", tr_csv)

		# --- DEF-UI-02 & DEF-UI-01: Node VM runtime verification of import.js sheet switching & cskh.js error filter ---
		node_bin = shutil.which("node")
		self.assertIsNotNone(node_bin, "Node.js is required for JS regression check")
		public_dir = os.path.join(_APP_ROOT, "crm_cskh", "public", "cskh")
		vm_script = r"""
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const pubDir = process.argv[1];

// 1) DEF-UI-02: import.js sheet-switch auto-detects new sheet's suggested_header_row (1 -> 2 -> 0 -> 2 -> 1)
function makeEl(tag, attrs = {}) {
  const n = {
    nodeType: 1, tagName: String(tag).toUpperCase(), id: attrs.id || '',
    className: attrs.class || '', textContent: attrs.text !== undefined ? String(attrs.text) : '',
    value: attrs.value !== undefined ? String(attrs.value) : '',
    checked: Boolean(attrs.checked), disabled: Boolean(attrs.disabled), hidden: Boolean(attrs.hidden),
    children: [], childNodes: [], options: [], listeners: {},
    classList: { add() {}, remove() {} }, style: {},
    setAttribute(k, v) { this[k] = v; },
    getAttribute(k) { return this[k] || null; },
    appendChild(c) {
      this.children.push(c); this.childNodes.push(c);
      if (this.tagName === 'SELECT' && c && c.tagName === 'OPTION') this.options.push(c);
      return c;
    },
    removeChild(c) {
      this.children = this.children.filter(x => x !== c);
      this.childNodes = this.childNodes.filter(x => x !== c);
      if (this.tagName === 'SELECT') this.options = this.options.filter(x => x !== c);
    },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    async fire(ev) { for (const fn of (this.listeners[ev] || [])) await fn({ target: this }); },
  };
  Object.defineProperty(n, 'firstChild', { get() { return this.children[0] || null; } });
  return n;
}

const byId = {};
const reg = (id, tag, attrs = {}) => { const e = makeEl(tag, Object.assign({ id }, attrs)); byId[id] = e; return e; };
const fileInput = reg('import-file', 'input');
const sheetSelect = reg('import-sheet-select', 'select');
const headerRowInput = reg('import-header-row', 'input', { value: '1' });
const noHeaderCheckbox = reg('import-no-header', 'input', { checked: false });
reg('import-csv-options', 'div', { hidden: true });
reg('import-csv-delimiter', 'select');
reg('import-csv-encoding', 'select');
reg('import-inspect-btn', 'button');
const inspectMeta = reg('import-inspect-meta', 'span');
reg('import-id-warning', 'div', { hidden: true });
reg('import-headerless-warning', 'div', { hidden: true });
reg('import-alert', 'div');
reg('import-columns-sample-wrap', 'div', { hidden: true });
reg('import-columns-sample-table', 'div');
reg('import-confirm-mapping', 'input', { checked: false });
reg('import-preview', 'button');
reg('import-confirm', 'button');
reg('import-reset', 'button');
reg('step-preview', 'div', { hidden: false });
const phoneCol = reg('import-phone-column', 'select');
const nameCol = reg('import-name-column', 'select');
for (const id of [
  'import-secondary-phone-column','import-lastname-column','import-firstname-column',
  'import-source-column','import-referrer-column','import-birthyear-column',
  'import-area-column','import-factory-column','import-iz-column','import-note-column',
  'import-lead-source','import-source-group','import-referrer','import-assignment-mode',
  'import-targets-field','import-assignment-targets','import-accept-missing-zero',
  'import-open-recare','import-history-range','import-history-prev','import-history-next',
  'import-history-loading','import-history-empty','import-history-table','import-history-rows',
  'import-conflicts-loading','import-conflicts-empty','import-conflicts-table','import-conflicts-rows',
  'import-conflicts-filter','import-conflicts-refresh','import-history-refresh',
]) reg(id, 'div');

const inspectCalls = [];
const sheetInfoMap = {
  '': {
    file_display_name: 'multi.xlsx', extension: 'xlsx', selected_sheet: 'Sheet_Row1',
    suggested_header_row: 1,
    sheets: [
      { name: 'Sheet_Row1', row_count_estimate: 5 },
      { name: 'Sheet_Row2', row_count_estimate: 6 },
      { name: 'Sheet_NoHeader', row_count_estimate: 4 },
    ],
    columns: [
      { col_index: 0, header_label: 'Số điện thoại', sample_values: ['0911111111'] },
      { col_index: 1, header_label: 'Họ và tên', sample_values: ['Nguyễn A'] },
    ],
    suggested_mapping: { phone: 0, full_name: 1 },
  },
  'Sheet_Row1': {
    file_display_name: 'multi.xlsx', extension: 'xlsx', selected_sheet: 'Sheet_Row1',
    suggested_header_row: 1,
    sheets: [
      { name: 'Sheet_Row1', row_count_estimate: 5 },
      { name: 'Sheet_Row2', row_count_estimate: 6 },
      { name: 'Sheet_NoHeader', row_count_estimate: 4 },
    ],
    columns: [
      { col_index: 0, header_label: 'Số điện thoại', sample_values: ['0911111111'] },
      { col_index: 1, header_label: 'Họ và tên', sample_values: ['Nguyễn A'] },
    ],
    suggested_mapping: { phone: 0, full_name: 1 },
  },
  'Sheet_Row2': {
    file_display_name: 'multi.xlsx', extension: 'xlsx', selected_sheet: 'Sheet_Row2',
    suggested_header_row: 2,
    sheets: [
      { name: 'Sheet_Row1', row_count_estimate: 5 },
      { name: 'Sheet_Row2', row_count_estimate: 6 },
      { name: 'Sheet_NoHeader', row_count_estimate: 4 },
    ],
    columns: [
      { col_index: 0, header_label: 'SĐT', sample_values: ['0922222222'] },
      { col_index: 1, header_label: 'Họ tên NLĐ', sample_values: ['Trần B'] },
    ],
    suggested_mapping: { phone: 0, full_name: 1 },
  },
  'Sheet_NoHeader': {
    file_display_name: 'multi.xlsx', extension: 'xlsx', selected_sheet: 'Sheet_NoHeader',
    suggested_header_row: 0,
    sheets: [
      { name: 'Sheet_Row1', row_count_estimate: 5 },
      { name: 'Sheet_Row2', row_count_estimate: 6 },
      { name: 'Sheet_NoHeader', row_count_estimate: 4 },
    ],
    columns: [
      { col_index: 0, header_label: 'Cột 1', sample_values: ['0933333333'] },
      { col_index: 1, header_label: 'Cột 2', sample_values: ['Lê C'] },
    ],
    suggested_mapping: { phone: 0, full_name: 1 },
  },
};

const importCtx = {
  console, setTimeout, clearTimeout, Promise, Set, Number, String, Boolean, Array, Object, RegExp, JSON, Math, Date, encodeURIComponent,
  FileReader: class {
    readAsDataURL() { this.result = 'data:application/octet-stream;base64,UEsDBAoAAAAA'; setTimeout(() => this.onload && this.onload(), 0); }
  },
  document: {
    getElementById: (id) => byId[id] || (byId[id] = makeEl('div', { id })),
    createElement: (tag) => makeEl(tag),
    createTextNode: (txt) => ({ nodeType: 3, textContent: String(txt) }),
    querySelector: () => null,
    querySelectorAll: () => [],
  },
  cskh: {
    capabilities: () => ({ admin: true, pii: true }),
    el: (tag, attrs, children) => {
      const n = makeEl(tag, attrs);
      (children || []).forEach(c => { if (c) n.appendChild(typeof c === 'string' ? { nodeType: 3, textContent: c } : c); });
      return n;
    },
    t: (s) => s,
    clear: (n) => { if (n) { n.children = []; n.childNodes = []; if (n.tagName === 'SELECT') n.options = []; } },
    formatNumber: (v) => String(v),
    formatDate: (v) => String(v || ''),
    pager: () => ({ page: 1, pageSize: 20, goto() {}, update() {}, onChange() {} }),
    sequencer: () => ({ next: () => 1, current: () => 1 }),
    alert() {}, toast() {}, renderError() {},
    async post(method) {
      if (method === 'crm_cskh.api.marketing_crm.upload_marketing_import_file') {
        return { file_id: 'FILE-1', file_name: 'multi.xlsx' };
      }
      return {};
    },
    async get(method, params) {
      if (method === 'crm_cskh.api.marketing_crm.inspect_import_file') {
        inspectCalls.push(Object.assign({}, params));
        return sheetInfoMap[params.sheet_name || ''] || sheetInfoMap['Sheet_Row1'];
      }
      return { items: [], total: 0 };
    },
  },
};
importCtx.window = importCtx;
vm.createContext(importCtx);
vm.runInContext(fs.readFileSync(path.join(pubDir, 'import.js'), 'utf8'), importCtx);

(async () => {
  fileInput.files = [{ name: 'multi.xlsx' }];
  await fileInput.fire('change');
  await new Promise(r => setTimeout(r, 40));
  const afterUpload = { sheet: sheetSelect.value, headerRow: headerRowInput.value, noHeader: noHeaderCheckbox.checked, phone: phoneCol.value, name: nameCol.value };

  sheetSelect.value = 'Sheet_Row2';
  await sheetSelect.fire('change');
  await new Promise(r => setTimeout(r, 40));
  const afterRow2 = { sheet: sheetSelect.value, headerRow: headerRowInput.value, noHeader: noHeaderCheckbox.checked, disabled: headerRowInput.disabled, previewHidden: byId['step-preview'].hidden };

  sheetSelect.value = 'Sheet_NoHeader';
  await sheetSelect.fire('change');
  await new Promise(r => setTimeout(r, 40));
  const afterNoHdr = { sheet: sheetSelect.value, noHeader: noHeaderCheckbox.checked, disabled: headerRowInput.disabled };

  sheetSelect.value = 'Sheet_Row2';
  await sheetSelect.fire('change');
  await new Promise(r => setTimeout(r, 40));
  const afterBackRow2 = { sheet: sheetSelect.value, headerRow: headerRowInput.value, noHeader: noHeaderCheckbox.checked, disabled: headerRowInput.disabled };

  sheetSelect.value = 'Sheet_Row1';
  await sheetSelect.fire('change');
  await new Promise(r => setTimeout(r, 40));
  const afterBackRow1 = { sheet: sheetSelect.value, headerRow: headerRowInput.value, noHeader: noHeaderCheckbox.checked, disabled: headerRowInput.disabled };

  console.log(JSON.stringify({ inspectCalls, afterUpload, afterRow2, afterNoHdr, afterBackRow2, afterBackRow1 }));
})().catch((e) => { console.error(e); process.exit(1); });
"""
		proc = subprocess.run(
			[node_bin, "-e", vm_script, public_dir],
			capture_output=True,
			text=True,
			encoding="utf-8",
		)
		self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
		vm_out = json.loads(proc.stdout.strip().splitlines()[-1])

		# Every sheet switch must omit `header_row` so backend re-detects suggested_header_row!
		self.assertEqual(len(vm_out["inspectCalls"]), 5)
		for call in vm_out["inspectCalls"]:
			self.assertNotIn("header_row", call, f"Sheet switch must not lock stale header_row: {call}")
		self.assertEqual(vm_out["afterUpload"]["headerRow"], "1")
		self.assertEqual(vm_out["afterRow2"]["headerRow"], "2")
		self.assertFalse(vm_out["afterRow2"]["noHeader"])
		self.assertFalse(vm_out["afterRow2"]["disabled"])
		self.assertTrue(vm_out["afterRow2"]["previewHidden"])
		self.assertTrue(vm_out["afterNoHdr"]["noHeader"])
		self.assertTrue(vm_out["afterNoHdr"]["disabled"])
		self.assertEqual(vm_out["afterBackRow2"]["headerRow"], "2")
		self.assertFalse(vm_out["afterBackRow2"]["noHeader"])
		self.assertFalse(vm_out["afterBackRow2"]["disabled"])
		self.assertEqual(vm_out["afterBackRow1"]["headerRow"], "1")

		# --- DEF-UI-01 (Real P1Error JSON via normalize_p1_error_response) & /cskh/settings 7/8 labels ---
		from crm_cskh import p1_errors, p2_models
		from crm_cskh.services import errors as p1_err_cls

		# 1) Production P1Error (`allow_traceback=False`: Frappe omits `exception`, only sends `exc_type`)
		p1_errors.clear_p1_error_context()
		p1_err_cls.InvalidRequest(
			"Ngày bắt đầu đi làm thực tế không được lớn hơn ngày hiện tại. Nếu là ngày dự kiến trong tương lai, vui lòng chọn bước Hẹn nhận việc."
		)
		prod_resp = frappe._dict(
			status_code=400,
			mimetype="application/json",
			data=json.dumps({"exc_type": "InvalidRequest"}, ensure_ascii=False),
		)
		p1_errors.normalize_p1_error_response(prod_resp)
		prod_body = json.loads(prod_resp.data)
		self.assertEqual(prod_body["code"], "INVALID_REQUEST")
		self.assertEqual(prod_body["p1_code"], "INVALID_REQUEST")
		self.assertIn("Ngày bắt đầu đi làm thực tế không được lớn hơn ngày hiện tại", prod_body["message"])

		# 2) DEV P1Error (Frappe sends `exception="crm_cskh.services.errors.Conflict: ..."`, no `message`)
		p1_errors.clear_p1_error_context()
		dev_resp = frappe._dict(
			status_code=409,
			mimetype="application/json",
			data=json.dumps(
				{
					"exc_type": "Conflict",
					"exception": "crm_cskh.services.errors.Conflict: Chỉ xác nhận nhận việc thực tế cho đợt chăm sóc đang mở.",
					"exc": '["Traceback (most recent call last): ..."]',
				},
				ensure_ascii=False,
			),
		)
		p1_errors.normalize_p1_error_response(dev_resp)
		dev_body = json.loads(dev_resp.data)
		self.assertEqual(dev_body["code"], "CONFLICT")
		self.assertEqual(dev_body["exc"], "[]")
		self.assertEqual(dev_body["message"], "Chỉ xác nhận nhận việc thực tế cho đợt chăm sóc đang mở.")

		# 3) Internal leak & 403 Forbidden MUST NEVER be exposed in `payload["message"]`
		p1_errors.clear_p1_error_context()
		p1_err_cls.Conflict(
			"Người lao động từng đi làm ở đợt trước; cần bật open_recare_for_resigned=true để mở lại."
		)
		leak_resp = frappe._dict(
			status_code=409,
			mimetype="application/json",
			data=json.dumps({"exc_type": "Conflict"}, ensure_ascii=False),
		)
		p1_errors.normalize_p1_error_response(leak_resp)
		leak_body = json.loads(leak_resp.data)
		self.assertNotIn("message", leak_body)

		p1_errors.clear_p1_error_context()
		p1_err_cls.Forbidden("Không có quyền trên CRM-LEAD-00001")
		forb_resp = frappe._dict(
			status_code=403,
			mimetype="application/json",
			data=json.dumps({"exc_type": "Forbidden"}, ensure_ascii=False),
		)
		p1_errors.normalize_p1_error_response(forb_resp)
		forb_body = json.loads(forb_resp.data)
		self.assertNotIn("message", forb_body)

		# 4) /cskh/settings outcome catalog (`p2_models.DEFAULT_OUTCOME_CODES`) has zero legacy 7d/1-6 wording
		by_code = {row["code"]: row for row in p2_models.DEFAULT_OUTCOME_CODES}
		self.assertIn("≥ 8 công", by_code["completed_7_days"]["label_vi"])
		self.assertNotIn("Đạt đủ 7 ngày công", by_code["completed_7_days"]["label_vi"])
		self.assertIn("< 8 công", by_code["dropped_before_7_days"]["label_vi"])
		self.assertNotIn("trước 7 ngày công", by_code["dropped_before_7_days"]["label_vi"])
		self.assertIn("1-7 ngày công", by_code["workday_checkin"]["description"])
		self.assertNotIn("1-6 ngày công", by_code["workday_checkin"]["description"])
		self.assertIn("≥ 8 ngày công", by_code["onboarded_working"]["description"])
		self.assertIn("completed_7_days", p2_models._LEGACY_V1_OUTCOME_DEFAULTS)
		self.assertIn("dropped_before_7_days", p2_models._LEGACY_V1_OUTCOME_DEFAULTS)


if __name__ == "__main__":
	unittest.main()
