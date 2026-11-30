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
			'id="mkt-filter-campaign"',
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


if __name__ == "__main__":
	unittest.main()
