"""Whitelisted RPC endpoints for CRM Marketing & Worker Care UI (`T1A` + `T1B`)."""

from __future__ import annotations

import frappe

from crm_cskh.api.workflow import _reject_spoofed_identity_fields, _require_post, _run_with_tx_retry
from crm_cskh.services import worker_marketing_ui


@frappe.whitelist(methods=["GET"])
def lookup_phone(phone=None):
	"""Look up a worker by Vietnamese mobile phone, returning master profile, current cycle, and cycle history."""
	return worker_marketing_ui.lookup_worker_by_phone(phone=phone, actor=frappe.session.user)


@frappe.whitelist(methods=["GET"])
def worker_profile(work_item=None, lead=None, phone=None):
	"""Return full worker care profile, current cycle, historical cycles, contact history, transfer history, and expected/actual/confirmed dates."""
	return worker_marketing_ui.get_worker_care_profile(
		work_item=work_item,
		lead=lead,
		phone=phone,
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["POST"])
def lifecycle_action(
	work_item=None,
	action_type=None,
	interview_date=None,
	interview_time=None,
	interview_location=None,
	interview_status=None,
	actual_interview_date=None,
	skip_interview_reason=None,
	reschedule_reason=None,
	expected_join_date=None,
	joining_status=None,
	target_factory=None,
	target_industrial_zone=None,
	target_position=None,
	actual_start_date=None,
	actual_position=None,
	check_date=None,
	confirmed_workdays=None,
	confirmation_source=None,
	evidence_note=None,
	decrease_reason=None,
	working_status=None,
	leave_date=None,
	leave_reason=None,
	recare_eligible_date=None,
	close_cycle=False,
	next_action_due=None,
	next_action_text=None,
	cycle_source=None,
	source_group=None,
	source_detail=None,
	lead_source=None,
	campaign=None,
	referrer=None,
	target_assignee=None,
	override_dnc=False,
	milestone_event_id=None,
	milestone_action=None,
	new_achieved_date=None,
	note=None,
	idempotency_key=None,
	**kwargs,
):
	"""Execute a worker care lifecycle step without artificially inflating contact attempt counts."""
	_require_post()
	_reject_spoofed_identity_fields(kwargs)
	return _run_with_tx_retry(
		lambda: worker_marketing_ui.execute_lifecycle_action(
			work_item=work_item,
			action_type=action_type,
			interview_date=interview_date,
			interview_time=interview_time,
			interview_location=interview_location,
			interview_status=interview_status,
			actual_interview_date=actual_interview_date,
			skip_interview_reason=skip_interview_reason,
			reschedule_reason=reschedule_reason,
			expected_join_date=expected_join_date,
			joining_status=joining_status,
			target_factory=target_factory,
			target_industrial_zone=target_industrial_zone,
			target_position=target_position,
			actual_start_date=actual_start_date,
			actual_position=actual_position,
			check_date=check_date,
			confirmed_workdays=confirmed_workdays,
			confirmation_source=confirmation_source,
			evidence_note=evidence_note,
			decrease_reason=decrease_reason,
			working_status=working_status,
			leave_date=leave_date,
			leave_reason=leave_reason,
			recare_eligible_date=recare_eligible_date,
			close_cycle=close_cycle,
			next_action_due=next_action_due,
			next_action_text=next_action_text,
			cycle_source=cycle_source,
			source_group=source_group,
			source_detail=source_detail,
			lead_source=lead_source,
			campaign=campaign,
			referrer=referrer,
			target_assignee=target_assignee,
			override_dnc=override_dnc,
			milestone_event_id=milestone_event_id,
			milestone_action=milestone_action,
			new_achieved_date=new_achieved_date,
			note=note,
			idempotency_key=idempotency_key,
			actor=frappe.session.user,
		)
	)


@frappe.whitelist(methods=["GET"])
def marketing_overview(
	date_from=None,
	date_to=None,
	target_date=None,
	team=None,
	staff=None,
	source=None,
	source_mode=None,
	campaign=None,
	referrer=None,
	receiving_company=None,
):
	"""Return detailed Marketing Worker Care Overview, 13-metric per-staff table, 7 filters, and Cohort A/B/C/D retention."""
	return worker_marketing_ui.get_marketing_overview(
		date_from=date_from,
		date_to=date_to,
		target_date=target_date,
		team=team,
		staff=staff,
		source=source,
		source_mode=source_mode,
		campaign=campaign,
		referrer=referrer,
		receiving_company=receiving_company,
		actor=frappe.session.user,
	)


@frappe.whitelist(methods=["GET"])
def constituent_records(
	metric_key=None,
	date_from=None,
	date_to=None,
	target_date=None,
	team=None,
	staff=None,
	source=None,
	source_mode=None,
	campaign=None,
	referrer=None,
	receiving_company=None,
	page=1,
	page_size=20,
):
	"""Return constituent worker care cycle records for any clicked metric card or per-staff cell."""
	return worker_marketing_ui.list_constituent_records(
		metric_key=metric_key,
		date_from=date_from,
		date_to=date_to,
		target_date=target_date,
		team=team,
		staff=staff,
		source=source,
		source_mode=source_mode,
		campaign=campaign,
		referrer=referrer,
		receiving_company=receiving_company,
		page=page,
		page_size=page_size,
		actor=frappe.session.user,
	)
