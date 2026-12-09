/* P2 API Contract Adapter (`window.cskhP2Api`).

   Aligned 100% with frozen `docs/api-contract-p2.md` (WP00-WP01, SHA `5cb1c1f`).

   Invariants:
     * Every write operation (`recordAttempt`, `scheduleFollowup`,
       `completeFollowup`, `closeWorkItem`, `reopenWorkItem`,
       `requestCorrection`, `reviewCorrection`, `saveOutcome`, `savePolicy`,
       `setLeadDnc`) executes ONE single POST call with CSRF and `idempotency_key`.
     * Never chains multiple write APIs on the client as a fake transaction.
*/

window.cskhP2Api = (function () {
	'use strict'

	const ENDPOINTS = {
		myCustomers: 'crm_cskh.api.customers.my_list',
		scopedCustomers: 'crm_cskh.api.ownership_ui.assigned_list',
		listWorkItems: 'crm_cskh.api.workflow.list_work_items',
		getWorkItem: 'crm_cskh.api.workflow.get_work_item',
		listAttempts: 'crm_cskh.api.workflow.list_attempts',
		listUnlinkedCallLogs: 'crm_cskh.api.workflow.list_unlinked_call_logs',
		getOutcomeCodes: 'crm_cskh.api.workflow.get_outcome_codes',
		recordAttempt: 'crm_cskh.api.workflow.record_attempt',
		scheduleFollowup: 'crm_cskh.api.workflow.schedule_followup',
		listFollowups: 'crm_cskh.api.workflow.list_followups',
		completeFollowup: 'crm_cskh.api.workflow.complete_followup',
		closeWorkItem: 'crm_cskh.api.workflow.close_work_item',
		reopenWorkItem: 'crm_cskh.api.workflow.reopen_work_item',
		requestCorrection: 'crm_cskh.api.workflow.request_correction',
		reviewCorrection: 'crm_cskh.api.workflow.review_correction',
		listCorrections: 'crm_cskh.api.workflow.list_corrections',
		progressSummary: 'crm_cskh.api.workflow.progress_summary',
		listPolicies: 'crm_cskh.api.settings.list_policies',
		savePolicy: 'crm_cskh.api.settings.save_policy',
		listOutcomes: 'crm_cskh.api.settings.list_outcomes',
		saveOutcome: 'crm_cskh.api.settings.save_outcome',
		setLeadDnc: 'crm_cskh.api.settings.set_lead_dnc',
		linkedActivities: 'crm.api.activities.get_activities',
		intakeCampaigns: 'crm_cskh.api.worker_intake.campaigns',
		checkPhone: 'crm_cskh.api.worker_intake.check_phone',
		addWorker: 'crm_cskh.api.worker_intake.add_worker',
		bulkAddWorkers: 'crm_cskh.api.worker_intake.bulk_add_workers',
		updateWorkerProfile: 'crm_cskh.api.worker_intake.update_profile',
		recordWorkerProgress: 'crm_cskh.api.worker_intake.record_progress',
		acceptanceBoard: 'crm_cskh.api.worker_intake.acceptance_board',
		exportAcceptanceCsv: 'crm_cskh.api.worker_intake.export_acceptance_csv',
		statusCatalog: 'crm_cskh.api.marketing_crm.get_status_catalog',
		lookupPhone: 'crm_cskh.api.marketing_crm.lookup_phone',
		workerProfile: 'crm_cskh.api.marketing_crm.worker_profile',
		workerDossier: 'crm_cskh.api.marketing_crm.get_worker_dossier',
		lifecycleAction: 'crm_cskh.api.marketing_crm.lifecycle_action',
		scheduleInterview: 'crm_cskh.api.marketing_crm.schedule_interview',
		rescheduleInterview: 'crm_cskh.api.marketing_crm.reschedule_interview',
		recordInterviewOutcome: 'crm_cskh.api.marketing_crm.record_interview_outcome',
		scheduleJoiningAppointment: 'crm_cskh.api.marketing_crm.schedule_joining_appointment',
		updateJoiningAppointment: 'crm_cskh.api.marketing_crm.update_joining_appointment',
		confirmActualPlacement: 'crm_cskh.api.marketing_crm.confirm_actual_placement',
		recordWorkdayConfirmation: 'crm_cskh.api.marketing_crm.record_workday_confirmation',
		recordResignation: 'crm_cskh.api.marketing_crm.record_resignation',
		adjustMilestone: 'crm_cskh.api.marketing_crm.adjust_milestone',
		openNewCareCycle: 'crm_cskh.api.marketing_crm.open_new_care_cycle',
		cskhOverview: 'crm_cskh.api.marketing_crm.get_cskh_overview',
		placementCohortReport: 'crm_cskh.api.marketing_crm.get_placement_cohort_report',
		marketingDrilldown: 'crm_cskh.api.marketing_crm.get_marketing_drilldown',
		exportMarketingExcel: 'crm_cskh.api.marketing_crm.export_marketing_excel',
		downloadMarketingExport: '/api/method/crm_cskh.api.marketing_crm.download_marketing_export',
		uploadMarketingImportFile: 'crm_cskh.api.marketing_crm.upload_marketing_import_file',
		inspectImportFile: 'crm_cskh.api.marketing_crm.inspect_import_file',
		previewMarketingImport: 'crm_cskh.api.marketing_crm.preview_marketing_import',
		confirmMarketingImport: 'crm_cskh.api.marketing_crm.confirm_marketing_import',
		getImportBatchDetail: 'crm_cskh.api.marketing_crm.get_import_batch_detail',
		downloadImportErrors: '/api/method/crm_cskh.api.marketing_crm.download_import_errors',
		resumeImportBatch: 'crm_cskh.api.marketing_crm.resume_import_batch',
		rollbackImportBatch: 'crm_cskh.api.marketing_crm.rollback_import_batch',
		listPhoneConflicts: 'crm_cskh.api.marketing_crm.list_phone_conflicts',
		resolvePhoneConflict: 'crm_cskh.api.marketing_crm.resolve_phone_conflict',
		listLeadSources: 'crm_cskh.api.marketing_crm.list_lead_sources',
		createLeadSource: 'crm_cskh.api.marketing_crm.create_lead_source',
		saveLeadSource: 'crm_cskh.api.marketing_crm.create_lead_source',
		listAssignableRecords: 'crm_cskh.api.marketing_crm.list_assignable_records',
		assignBySource: 'crm_cskh.api.marketing_crm.assign_by_source',
		assignRecords: 'crm_cskh.api.marketing_crm.assign_by_source',
		listSourceAssignmentRuns: 'crm_cskh.api.marketing_crm.list_source_assignment_runs',
		listImportBatches: 'crm_cskh.api.marketing_crm.list_import_batches',
		poolList: 'crm_cskh.api.pool_ui.list',
		transferCareCycle: 'crm_cskh.api.marketing_crm.transfer_care_cycle',
		transferAssignees: 'crm_cskh.api.ownership_ui.transfer_assignees',
		adminAssignees: 'crm_cskh.api.ownership_ui.assignees',
		/* Legacy aliases preserved for backward compatibility:
		   crm_cskh.api.worker_marketing_ui.lookup_phone
		   crm_cskh.api.worker_marketing_ui.worker_profile
		   crm_cskh.api.worker_marketing_ui.lifecycle_action
		   crm_cskh.api.worker_marketing_ui.marketing_overview
		   crm_cskh.api.worker_marketing_ui.constituent_records */
		marketingOverview: 'crm_cskh.api.marketing_crm.get_cskh_overview',
		constituentRecords: 'crm_cskh.api.marketing_crm.get_marketing_drilldown',
	}

	function toBool(value, defaultValue) {
		if (value === undefined || value === null) return !!defaultValue
		if (typeof value === 'boolean') return value
		if (typeof value === 'number') return value !== 0
		const text = String(value).trim().toLowerCase()
		if (text === '1' || text === 'true' || text === 'yes') return true
		if (text === '0' || text === 'false' || text === 'no' || text === '') return false
		return !!defaultValue
	}

	function toArray(value) {
		if (Array.isArray(value)) return value
		if (!value) return []
		if (typeof value === 'string') {
			const trimmed = value.trim()
			if (!trimmed) return []
			if (trimmed.charAt(0) === '[') {
				try {
					const parsed = JSON.parse(trimmed)
					if (Array.isArray(parsed)) return parsed
				} catch (_err) {
					/* fall through */
				}
			}
			return trimmed
				.split(/[,\n]+/)
				.map(function (s) {
					return s.trim()
				})
				.filter(Boolean)
		}
		return []
	}

	function parseJsonObject(value) {
		if (!value) return {}
		if (typeof value === 'object') return value
		if (typeof value === 'string') {
			try {
				const parsed = JSON.parse(value)
				return parsed && typeof parsed === 'object' ? parsed : {}
			} catch (_err) {
				return {}
			}
		}
		return {}
	}

	function normalizeOutcome(raw) {
		if (!raw) return null
		const code = raw.code || raw.outcome_code || raw.name || ''
		const channels = toArray(raw.allowed_channels || raw.channels)
		const dnc = toBool(
			raw.is_do_not_contact !== undefined
				? raw.is_do_not_contact
				: raw.sets_do_not_contact !== undefined
					? raw.sets_do_not_contact
					: raw.do_not_contact,
			false
		)
		return {
			code: code,
			label: raw.label_vi || raw.title_vi || raw.label || raw.title || code,
			label_vi: raw.label_vi || raw.label || code,
			description: raw.description || '',
			result_group: raw.result_group || 'unreached',
			allowed_channels: channels.length
				? channels
				: ['phone_call', 'sms', 'zalo', 'facebook', 'other'],
			is_contact_attempt: toBool(raw.is_contact_attempt, true),
			is_connected: toBool(raw.is_connected, false),
			is_interested: toBool(raw.is_interested, false),
			is_terminal: toBool(raw.is_terminal, false),
			is_do_not_contact: dnc,
			sets_do_not_contact: dnc,
			requires_note: toBool(raw.requires_note, false),
			requires_followup: toBool(raw.requires_followup, false),
			allows_followup:
				raw.allows_followup === undefined
					? !toBool(raw.is_terminal, false)
					: toBool(raw.allows_followup, true),
			requires_completion_reason: toBool(raw.requires_completion_reason, false),
			suggested_next_status: raw.suggested_next_status || 'in_progress',
			version: Number(raw.version || 1),
			enabled: raw.enabled === undefined ? true : toBool(raw.enabled, true),
			sort_order: Number(raw.sort_order !== undefined ? raw.sort_order : 100),
		}
	}

	function normalizePolicy(raw) {
		if (!raw) return null
		const code = raw.policy_code || raw.name || ''
		const enabledChannels = toArray(raw.enabled_channels)
		return {
			policy_code: code,
			name: code,
			title: raw.title || code,
			scope_type: raw.scope_type || 'Global',
			team: raw.team || '',
			campaign: raw.campaign || '',
			enabled: raw.enabled === undefined ? true : toBool(raw.enabled, true),
			version: Number(raw.version || 1),
			allowed_backdate_minutes: Number(
				raw.allowed_backdate_minutes !== undefined ? raw.allowed_backdate_minutes : 120
			),
			max_open_followup_tasks_per_item: Number(
				raw.max_open_followup_tasks_per_item !== undefined
					? raw.max_open_followup_tasks_per_item
					: 1
			),
			require_attempt_before_close: toBool(
				raw.require_attempt_before_close !== undefined ? raw.require_attempt_before_close : true,
				true
			),
			allow_close_without_contact_for_invalid: toBool(
				raw.allow_close_without_contact_for_invalid !== undefined
					? raw.allow_close_without_contact_for_invalid
					: true,
				true
			),
			do_not_contact_behavior: raw.do_not_contact_behavior || 'block_and_auto_close',
			enabled_channels: enabledChannels.length
				? enabledChannels
				: ['phone_call', 'sms', 'zalo', 'facebook', 'other'],
			allow_leader_reopen: toBool(
				raw.allow_leader_reopen !== undefined ? raw.allow_leader_reopen : true,
				true
			),
			allow_leader_review_correction: toBool(
				raw.allow_leader_review_correction !== undefined
					? raw.allow_leader_review_correction
					: true,
				true
			),
		}
	}

	function normalizeWorkItemRow(raw) {
		if (!raw) return null
		const wiObj =
			raw.work_item && typeof raw.work_item === 'object' ? raw.work_item : raw
		const leadObj =
			raw.lead && typeof raw.lead === 'object' ? raw.lead : null
		const openFollowup = raw.open_followup || raw.open_callback || null
		const policy = normalizePolicy(raw.effective_policy || raw.policy || null)

		const wiId =
			(typeof raw.work_item === 'string' && raw.work_item) ||
			wiObj.work_item ||
			wiObj.work_item_id ||
			wiObj.name ||
			''
		const leadId = leadObj ? leadObj.name || '' : String(raw.lead || wiObj.lead || '')
		const displayName = leadObj
			? leadObj.display_name || ''
			: raw.display_name || wiObj.display_name || ''
		const phone = leadObj
			? leadObj.phone || null
			: raw.phone !== undefined
				? raw.phone
				: wiObj.phone || null
		const email = leadObj ? leadObj.email || '' : raw.email || ''
		const source = leadObj ? leadObj.source || '' : raw.source || wiObj.source || ''
		const wiStatus = wiObj.work_item_status || wiObj.status || 'assigned'
		const attemptCount = Number(
			wiObj.attempt_count !== undefined
				? wiObj.attempt_count
				: wiObj.effective_attempt_count !== undefined
					? wiObj.effective_attempt_count
					: 0
		)
		const connectedCount = Number(
			wiObj.connected_attempt_count !== undefined
				? wiObj.connected_attempt_count
				: wiObj.connected_count !== undefined
					? wiObj.connected_count
					: 0
		)
		const dnc = toBool(
			leadObj && leadObj.do_not_contact !== undefined
				? leadObj.do_not_contact
				: wiObj.do_not_contact !== undefined
					? wiObj.do_not_contact
					: raw.do_not_contact,
			false
		)
		const nextDue =
			wiObj.next_action_due ||
			wiObj.next_followup_at ||
			(openFollowup && (openFollowup.due_at || openFollowup.due_date)) ||
			null
		let followupState = wiObj.followup_state || ''
		if (!followupState) {
			if (wiObj.is_followup_overdue === true || (openFollowup && openFollowup.is_overdue === true)) {
				followupState = 'overdue'
			} else if (nextDue) {
				followupState = cskh.classifyDueAt(nextDue, 'Open')
			}
		}

		const lastAttempt = wiObj.last_attempt || {}
		const lastAttemptAt = wiObj.last_attempt_at || lastAttempt.occurred_at || null
		const lastOutcomeCode = wiObj.last_outcome_code || lastAttempt.outcome_code || null
		const lastOutcomeLabel =
			wiObj.last_outcome_label || lastAttempt.outcome_label || lastAttempt.outcome_title || null
		const lastChannel = wiObj.last_channel || lastAttempt.channel || null
		const hasConnected =
			wiObj.has_connected !== undefined
				? toBool(wiObj.has_connected, false)
				: connectedCount > 0 || Boolean(wiObj.last_connected_at)

		let derived = wiObj.derived_state || ''
		if (!derived) {
			if (dnc) derived = 'do_not_contact'
			else if (wiStatus === 'closed') derived = 'closed'
			else if (followupState === 'overdue') derived = 'followup_overdue'
			else if (followupState === 'due_today') derived = 'followup_due'
			else if (attemptCount === 0) derived = 'not_contacted'
			else if (hasConnected) derived = 'connected'
			else derived = 'attempted_not_connected'
		}

		const rawCaps = Object.assign({}, raw.capabilities || wiObj.capabilities || {})
		const assignedTo = wiObj.assigned_to || ''
		const isOwner = assignedTo ? assignedTo === cskh.currentUser() : false
		const globalCaps = cskh.capabilities() || {}
		const activeStatuses = { assigned: true, in_progress: true, on_hold: true }

		const canTransferForStatus = Boolean(
			activeStatuses[wiStatus] || (wiStatus === 'queued' && globalCaps.admin)
		)
		const canRevokeFlag =
			rawCaps.can_revoke !== undefined
				? !!(toBool(rawCaps.can_revoke, false) && activeStatuses[wiStatus])
				: rawCaps.can_revoke_owner !== undefined
					? !!(toBool(rawCaps.can_revoke_owner, false) && activeStatuses[wiStatus])
					: !!(globalCaps.admin && activeStatuses[wiStatus])

		const caps = {
			can_record_attempt:
				rawCaps.can_record_attempt !== undefined
					? toBool(rawCaps.can_record_attempt, false)
					: !!(
							(isOwner || globalCaps.leader || globalCaps.admin) &&
							activeStatuses[wiStatus] &&
							!dnc
						),
			can_schedule_followup:
				rawCaps.can_schedule_followup !== undefined
					? toBool(rawCaps.can_schedule_followup, false)
					: !!(
							(isOwner || globalCaps.leader || globalCaps.admin) &&
							activeStatuses[wiStatus] &&
							!dnc
						),
			can_complete_followup:
				rawCaps.can_complete_followup !== undefined
					? toBool(rawCaps.can_complete_followup, false)
					: !!((isOwner || globalCaps.leader || globalCaps.admin) && activeStatuses[wiStatus]),
			can_close_work_item:
				rawCaps.can_close !== undefined
					? toBool(rawCaps.can_close, false)
					: rawCaps.can_close_work_item !== undefined
						? toBool(rawCaps.can_close_work_item, false)
						: !!((isOwner || globalCaps.leader || globalCaps.admin) && activeStatuses[wiStatus]),
			can_reopen_work_item:
				rawCaps.can_reopen !== undefined
					? toBool(rawCaps.can_reopen, false)
					: rawCaps.can_reopen_work_item !== undefined
						? toBool(rawCaps.can_reopen_work_item, false)
						: !!((globalCaps.admin || globalCaps.leader) && wiStatus === 'closed'),
			can_request_correction:
				rawCaps.can_request_correction !== undefined
					? toBool(rawCaps.can_request_correction, false)
					: !!(isOwner || globalCaps.leader || globalCaps.admin),
			can_review_correction:
				rawCaps.can_review_correction !== undefined
					? toBool(rawCaps.can_review_correction, false)
					: !!(globalCaps.admin || globalCaps.leader),
			can_transfer_owner:
				rawCaps.can_transfer_owner !== undefined
					? !!(toBool(rawCaps.can_transfer_owner, false) && canTransferForStatus)
					: !!(
							(globalCaps.admin ||
								globalCaps.can_transfer_owner ||
								(globalCaps.leader && globalCaps.leader_root_team)) &&
							canTransferForStatus
						),
			can_revoke: canRevokeFlag,
			can_revoke_owner: canRevokeFlag,
			can_reassign_or_revoke:
				rawCaps.can_reassign_or_revoke !== undefined
					? toBool(rawCaps.can_reassign_or_revoke, false)
					: canRevokeFlag,
			can_update_profile:
				rawCaps.can_update_profile !== undefined
					? toBool(rawCaps.can_update_profile, false)
					: !!((isOwner || globalCaps.admin) && activeStatuses[wiStatus]),
			can_record_progress:
				rawCaps.can_record_progress !== undefined
					? toBool(rawCaps.can_record_progress, false)
					: !!((isOwner || globalCaps.admin) && activeStatuses[wiStatus] && !dnc),
		}

		const natPhone =
			(leadObj && leadObj.national_phone) ||
			raw.national_phone ||
			wiObj.national_phone ||
			(cskh.nationalPhone ? cskh.nationalPhone(phone) : '')
		const workdaysDone = Number(
			wiObj.confirmed_workdays !== undefined
				? wiObj.confirmed_workdays
				: raw.confirmed_workdays !== undefined
					? raw.confirmed_workdays
					: wiObj.workdays_completed !== undefined
						? wiObj.workdays_completed
						: raw.workdays_completed !== undefined
							? raw.workdays_completed
							: 0
		)
		const legacy7dRule = toBool(
			wiObj.legacy_7d_rule !== undefined ? wiObj.legacy_7d_rule : raw.legacy_7d_rule,
			false
		)
		const requiredOver7Days = Math.max(
			8,
			Number(wiObj.required_over_7_workdays || raw.required_over_7_workdays || 8)
		)
		const rawTargetDays = Number(wiObj.target_workdays || raw.target_workdays || 0)
		const targetWorkdays = legacy7dRule
			? Math.max(1, rawTargetDays || 7)
			: Math.max(8, rawTargetDays || requiredOver7Days)
		const over7Achieved =
			wiObj.over_7_days_achieved !== undefined
				? toBool(wiObj.over_7_days_achieved, false)
				: raw.over_7_days_achieved !== undefined
					? toBool(raw.over_7_days_achieved, false)
					: wiObj.has_gt7d_milestone !== undefined
						? toBool(wiObj.has_gt7d_milestone, false)
						: raw.has_gt7d_milestone !== undefined
							? toBool(raw.has_gt7d_milestone, false)
							: workdaysDone >= requiredOver7Days
		const workerStage =
			wiObj.worker_stage ||
			raw.worker_stage ||
			(wiStatus === 'closed'
				? over7Achieved
					? 'completed_7_days'
					: 'stopped'
				: attemptCount > 0
					? 'consulting'
					: 'new_contact')

		return {
			raw: raw,
			work_item: wiId,
			work_item_id: wiId,
			lead: leadId,
			display_name: displayName,
			phone: phone,
			national_phone: natPhone,
			email: email,
			source: source,
			original_source:
				wiObj.original_source || raw.original_source || source || '',
			cycle_source:
				wiObj.cycle_source ||
				raw.cycle_source ||
				wiObj.acquisition_channel ||
				raw.acquisition_channel ||
				wiObj.source_type ||
				raw.source_type ||
				'company_assigned',
			referrer: wiObj.referrer || raw.referrer || '',
			original_referrer: wiObj.original_referrer || raw.original_referrer || '',
			cycle_number: Number(wiObj.cycle_number || raw.cycle_number || 1),
			is_placeholder_name: toBool(
				leadObj ? leadObj.is_placeholder_name : raw.is_placeholder_name,
				false
			),
			birth_year: (leadObj && leadObj.birth_year) || raw.birth_year || null,
			gender: (leadObj && leadObj.gender) || raw.gender || '',
			current_area: (leadObj && leadObj.current_area) || raw.current_area || '',
			id_card_status: (leadObj && leadObj.id_card_status) || raw.id_card_status || '',
			worker_tags: (leadObj && leadObj.worker_tags) || raw.worker_tags || '',
			zalo_phone: (leadObj && leadObj.zalo_phone) || raw.zalo_phone || '',
			source_type: wiObj.source_type || raw.source_type || 'company_assigned',
			acquisition_channel: wiObj.acquisition_channel || raw.acquisition_channel || '',
			target_factory: wiObj.target_factory || raw.target_factory || '',
			target_industrial_zone: wiObj.target_industrial_zone || raw.target_industrial_zone || '',
			target_position: wiObj.target_position || raw.target_position || '',
			campaign_criteria: wiObj.campaign_criteria || raw.campaign_criteria || '',
			worker_stage: workerStage,
			worker_stage_label:
				wiObj.worker_stage_label ||
				raw.worker_stage_label ||
				(cskh.workerStageLabel ? cskh.workerStageLabel(workerStage) : workerStage),
			interview_date: wiObj.interview_date || raw.interview_date || null,
			interview_time: wiObj.interview_time || raw.interview_time || '',
			interview_location: wiObj.interview_location || raw.interview_location || '',
			interview_status: wiObj.interview_status || raw.interview_status || '',
			actual_interview_date: wiObj.actual_interview_date || raw.actual_interview_date || null,
			expected_join_date: wiObj.expected_join_date || raw.expected_join_date || null,
			joining_status: wiObj.joining_status || raw.joining_status || '',
			actual_start_date:
				wiObj.actual_start_date ||
				raw.actual_start_date ||
				wiObj.onboard_date ||
				raw.onboard_date ||
				null,
			onboard_date:
				wiObj.actual_start_date ||
				raw.actual_start_date ||
				wiObj.onboard_date ||
				raw.onboard_date ||
				null,
			owner_at_placement: wiObj.owner_at_placement || raw.owner_at_placement || '',
			expected_milestone_check_date:
				wiObj.expected_milestone_check_date || raw.expected_milestone_check_date || null,
			calendar_days_since_start:
				wiObj.calendar_days_since_start !== undefined
					? wiObj.calendar_days_since_start
					: raw.calendar_days_since_start !== undefined
						? raw.calendar_days_since_start
						: null,
			confirmed_workdays: workdaysDone,
			workdays_completed: workdaysDone,
			required_over_7_workdays: requiredOver7Days,
			target_workdays: targetWorkdays,
			legacy_7d_rule: legacy7dRule,
			workday_check_date:
				wiObj.workday_check_date ||
				raw.workday_check_date ||
				wiObj.last_workday_logged_on ||
				raw.last_workday_logged_on ||
				null,
			last_workday_logged_on:
				wiObj.last_workday_logged_on || raw.last_workday_logged_on || null,
			confirmation_source: wiObj.confirmation_source || raw.confirmation_source || '',
			confirmation_source_label:
				wiObj.confirmation_source_label || raw.confirmation_source_label || '',
			evidence_note: wiObj.evidence_note || raw.evidence_note || '',
			over_7_days_achieved: over7Achieved,
			over_7_days_status: wiObj.over_7_days_status || raw.over_7_days_status || '',
			tracking_group: wiObj.tracking_group || raw.tracking_group || null,
			milestone_hint: wiObj.milestone_hint || raw.milestone_hint || '',
			completed_7d_at: wiObj.completed_7d_at || raw.completed_7d_at || null,
			leave_date: wiObj.leave_date || raw.leave_date || null,
			leave_reason:
				wiObj.leave_reason ||
				raw.leave_reason ||
				wiObj.dropout_reason ||
				raw.dropout_reason ||
				'',
			recare_eligible_date: wiObj.recare_eligible_date || raw.recare_eligible_date || null,
			dropout_reason: wiObj.dropout_reason || raw.dropout_reason || '',
			next_action_text: wiObj.next_action_text || raw.next_action_text || '',
			workday_confirmations:
				wiObj.workday_confirmations || raw.workday_confirmations || [],
			campaign: wiObj.campaign || '',
			campaign_title: wiObj.campaign_title || '',
			campaign_code: wiObj.campaign_code || '',
			campaign_status: wiObj.campaign_status || '',
			assigned_to: assignedTo,
			owner_at_close: wiObj.owner_at_close || '',
			last_owner:
				wiObj.owner_at_close || wiObj.last_owner || wiObj.last_activity_by || wiObj.closed_by || '',
			assigned_at: wiObj.assigned_at || null,
			first_attempt_at: wiObj.first_attempt_at || null,
			status: wiStatus,
			work_item_status: wiStatus,
			derived_state: derived,
			do_not_contact: dnc,
			dnc_reason: (leadObj && leadObj.dnc_reason) || wiObj.dnc_reason || '',
			dnc_at: (leadObj && leadObj.dnc_at) || wiObj.dnc_at || null,
			completion_reason: wiObj.completion_reason || wiObj.close_reason || '',
			closed_at: wiObj.closed_at || null,
			closed_by: wiObj.closed_by || '',
			reopened_at: wiObj.reopened_at || null,
			reopened_by: wiObj.reopened_by || '',
			reopen_reason: wiObj.reopen_reason || '',
			attempt_count: attemptCount,
			connected_count: connectedCount,
			has_connected: hasConnected,
			last_attempt_at: lastAttemptAt,
			last_connected_at: wiObj.last_connected_at || null,
			last_channel: lastChannel,
			last_outcome_code: lastOutcomeCode,
			last_outcome_label: lastOutcomeLabel,
			open_callback_task_id:
				wiObj.open_callback_task ||
				wiObj.open_callback_task_id ||
				(openFollowup && (openFollowup.task_id || openFollowup.name)) ||
				null,
			open_callback: openFollowup,
			next_action_due: nextDue,
			followup_state: followupState,
			revision: Number(wiObj.revision !== undefined ? wiObj.revision : 1),
			policy_version: Number(
				(policy && policy.version) ||
					(wiObj.policy_version !== undefined ? wiObj.policy_version : 1)
			),
			policy: policy,
			active_ownership: raw.active_ownership || null,
			capabilities: caps,
		}
	}

	function normalizeCorrection(c) {
		const fields = parseJsonObject(c.corrected_fields || c.corrected_fields_json)
		return {
			correction_id: c.correction_id || c.name || '',
			status: String(c.status || 'pending').toLowerCase(),
			action: String(c.action || c.correction_type || 'correct').toLowerCase(),
			corrected_fields: fields,
			proposed_outcome_code:
				fields.outcome_code || c.proposed_outcome_code || c.new_outcome_code || '',
			proposed_outcome_label:
				fields.outcome_label || c.proposed_outcome_label || c.new_outcome_label || '',
			proposed_channel: fields.channel || c.proposed_channel || '',
			proposed_occurred_at: fields.occurred_at || c.proposed_occurred_at || '',
			proposed_note: fields.note !== undefined ? fields.note : c.clarification_note || '',
			reason: c.reason || '',
			requested_by: c.requested_by || c.owner || '',
			requested_at: c.requested_at || c.creation || null,
			reviewed_by: c.reviewed_by || '',
			reviewed_at: c.reviewed_at || null,
			review_note: c.review_note || '',
			applied_revision: c.applied_revision,
		}
	}

	function normalizeAttempt(raw) {
		if (!raw) return null
		const eff = raw.effective && typeof raw.effective === 'object' ? raw.effective : raw
		const orig = raw.original && typeof raw.original === 'object' ? raw.original : null
		const corrections = (raw.corrections || []).map(normalizeCorrection)
		const isVoid = toBool(
			raw.is_voided !== undefined
				? raw.is_voided
				: raw.is_void !== undefined
					? raw.is_void
					: raw.voided,
			false
		)
		const vRaw = String(raw.verification_status || 'self_reported').toLowerCase()
		const verification = vRaw === 'verified' ? 'verified' : 'self_reported'

		return {
			kind: 'attempt',
			attempt_id: raw.attempt_id || raw.name || '',
			work_item_id: raw.work_item || raw.work_item_id || '',
			owner_at_attempt: raw.owner_at_attempt || '',
			performed_by: raw.performed_by || raw.actor || '',
			performed_by_name: raw.performed_by_name || raw.performed_by || '',
			occurred_at: eff.occurred_at || raw.occurred_at || raw.creation || null,
			recorded_at: raw.recorded_at || raw.creation || null,
			channel: eff.channel || raw.channel || 'phone_call',
			outcome_code: eff.outcome_code || raw.outcome_code || '',
			outcome_label: eff.outcome_label || raw.outcome_label || raw.outcome_label_snapshot || '',
			outcome_group: eff.outcome_group || raw.outcome_group_snapshot || '',
			is_contact_attempt: toBool(eff.is_contact_attempt, true),
			is_connected: toBool(eff.is_connected, false),
			is_interested: toBool(eff.is_interested, false),
			is_terminal: toBool(eff.is_terminal, false),
			is_do_not_contact: toBool(eff.is_do_not_contact, false),
			verification_status: verification,
			note: eff.note !== undefined ? eff.note || '' : raw.note || '',
			call_log_id: eff.call_log || raw.call_log || raw.call_log_id || '',
			callback_task_id: raw.callback_task || raw.callback_task_id || '',
			resolved_callback_task_id: raw.resolved_callback_task || '',
			policy_snapshot: raw.policy_snapshot || null,
			is_void: isVoid,
			has_correction:
				toBool(raw.has_approved_correction, false) ||
				toBool(raw.has_correction, false) ||
				corrections.some(function (c) {
					return c.status === 'approved'
				}),
			pending_correction_count: Number(
				raw.pending_correction_count !== undefined
					? raw.pending_correction_count
					: corrections.filter(function (c) {
							return c.status === 'pending'
						}).length
			),
			original_snapshot: orig,
			corrections: corrections,
		}
	}

	function normalizeCallLog(raw) {
		if (!raw) return null
		return {
			kind: 'call_log',
			call_log_id: raw.call_log_id || raw.id || raw.name || '',
			direction: raw.type || raw.direction || '',
			status: raw.status || '',
			duration: raw.duration,
			occurred_at: raw.start_time || raw.started_at || raw.creation || null,
			performed_by: raw.caller || raw.receiver || raw.owner || '',
			note: raw.note || raw.summary || '',
			linked_attempt_id: raw.linked_attempt_id || raw.attempt_id || '',
		}
	}

	function normalizeTask(raw) {
		if (!raw) return null
		const dueAt = raw.due_at || raw.due_date || null
		const status = raw.status || 'Todo'
		const wiId = raw.work_item || raw.work_item_id || raw.cskh_work_item || ''
		const isOverdue = raw.is_overdue === true
		let followupState = raw.followup_state || ''
		if (!followupState) {
			if (isOverdue && String(status).toLowerCase() !== 'done' && String(status).toLowerCase() !== 'canceled') {
				followupState = 'overdue'
			} else {
				followupState = cskh.classifyDueAt(dueAt, status)
			}
		}
		const globalCaps = cskh.capabilities() || {}
		const isAssignee = raw.assigned_to ? raw.assigned_to === cskh.currentUser() : false
		const isOpen = ['done', 'canceled', 'cancelled'].indexOf(String(status).toLowerCase()) < 0

		return {
			kind: 'task',
			task_id: String(raw.task_id || raw.name || ''),
			work_item_id: wiId,
			work_item: wiId,
			lead: raw.lead || raw.reference_docname || '',
			display_name: raw.display_name || '',
			phone: raw.phone || null,
			campaign: raw.campaign || '',
			campaign_title: raw.campaign_title || '',
			title: raw.title || '',
			description: raw.description || raw.note || '',
			due_at: dueAt,
			occurred_at: raw.modified || raw.creation || dueAt,
			status: status,
			is_cskh_followup:
				raw.cskh_is_followup !== undefined ? toBool(raw.cskh_is_followup, true) : Boolean(wiId),
			followup_state: followupState,
			assigned_to: raw.assigned_to || '',
			source_attempt: raw.source_attempt || raw.cskh_source_attempt || '',
			linked_attempt_id:
				raw.completed_attempt ||
				raw.cskh_completed_attempt ||
				raw.linked_attempt_id ||
				raw.attempt_id ||
				'',
			close_reason:
				raw.completion_reason ||
				raw.cskh_completion_reason ||
				raw.close_reason ||
				raw.cancel_reason ||
				raw.reason ||
				'',
			reschedule_count: Number(
				raw.reschedule_count !== undefined
					? raw.reschedule_count
					: raw.cskh_reschedule_count || 0
			),
			work_item_revision: Number(
				raw.work_item_revision !== undefined
					? raw.work_item_revision
					: raw.revision !== undefined
						? raw.revision
						: 1
			),
			can_complete:
				raw.can_complete !== undefined
					? toBool(raw.can_complete, false)
					: !!(isOpen && (isAssignee || globalCaps.leader || globalCaps.admin)),
			can_reschedule:
				raw.can_reschedule !== undefined
					? toBool(raw.can_reschedule, false)
					: !!(isOpen && (isAssignee || globalCaps.leader || globalCaps.admin)),
		}
	}

	function normalizeNote(raw) {
		if (!raw) return null
		return {
			kind: 'note',
			note_id: raw.note_id || raw.name || '',
			title: raw.title || '',
			content: raw.content || raw.note || '',
			created_by: raw.created_by || raw.owner || '',
			occurred_at: raw.created_at || raw.modified || raw.creation || null,
		}
	}

	function normalizeMilestone(raw) {
		if (!raw) return null
		return {
			kind: 'milestone',
			event_id: raw.event_id || raw.name || '',
			action: raw.action || '',
			from_user: raw.from_user || '',
			to_user: raw.to_user || '',
			actor: raw.actor || '',
			occurred_at: raw.event_at || raw.ownership_start || null,
			reason: raw.reason || '',
		}
	}

	/* ------------------------------------------------------------------ */
	/* Read operations (GET)                                              */
	/* ------------------------------------------------------------------ */

	function buildWorkItemsQuery(options) {
		const opts = options || {}
		const careFilter = String(opts.careFilter || opts.care_filter || opts.care_state || '').trim()
		const query = {
			page: Number(opts.page || 1),
			page_size: Number(opts.pageSize || opts.page_size || 20),
			status: opts.status || 'active',
		}
		if (opts.campaign) query.campaign = String(opts.campaign).trim()
		if (opts.assignee) query.assignee = String(opts.assignee).trim()
		if (opts.search) query.search = String(opts.search).trim()
		if (opts.sort) query.sort = String(opts.sort).trim()

		switch (careFilter) {
			case 'not_contacted':
				query.status = 'active'
				query.care_state = 'not_contacted'
				break
			case 'attempted':
				query.status = 'active'
				query.care_state = 'attempted'
				break
			case 'attempted_not_connected':
				query.status = 'active'
				query.care_state = 'attempted_not_connected'
				break
			case 'connected':
				query.status = 'active'
				query.care_state = 'connected'
				break
			case 'on_hold':
				query.status = 'on_hold'
				break
			case 'followup_due':
				query.status = 'active'
				query.followup_filter = 'today'
				break
			case 'followup_overdue':
				query.status = 'active'
				query.followup_filter = 'overdue'
				break
			case 'closed':
				query.status = 'closed'
				break
			case 'completed_7_days':
				query.status = 'all'
				query.care_state = 'completed_7_days'
				break
			case 'consulting':
				query.status = 'active'
				query.care_state = 'consulting'
				break
			case 'interview_scheduled':
				query.status = 'active'
				query.care_state = 'interview_scheduled'
				break
			case 'working_care':
				query.status = 'active'
				query.care_state = 'working_care'
				break
			case 'dropped_early':
				query.status = 'all'
				query.care_state = 'dropped_early'
				break
			case 'do_not_contact':
				query.status = 'all'
				query.care_state = 'do_not_contact'
				break
			default:
				break
		}
		return query
	}

	function normalizeProgressSummary(raw) {
		const data = raw || {}
		const rawCards = data.cards || {}
		const unattemptedWi = Number(
			rawCards.unattempted_work_items !== undefined
				? rawCards.unattempted_work_items
				: rawCards.not_contacted_work_items !== undefined
					? rawCards.not_contacted_work_items
					: 0
		)
		const attemptedWi = Number(
			rawCards.attempted_work_items !== undefined ? rawCards.attempted_work_items : 0
		)
		const connectedWi = Number(
			rawCards.connected_work_items !== undefined ? rawCards.connected_work_items : 0
		)
		const attemptedUnconnectedWi = Number(
			rawCards.attempted_unconnected_work_items !== undefined
				? rawCards.attempted_unconnected_work_items
				: rawCards.unconnected_work_items !== undefined
					? rawCards.unconnected_work_items
					: rawCards.unreached_work_items !== undefined
						? rawCards.unreached_work_items
						: Math.max(0, attemptedWi - connectedWi)
		)
		const cards = Object.assign({}, rawCards, {
			total_active_owned: Number(rawCards.total_active_owned || 0),
			assigned: Number(rawCards.assigned || 0),
			in_progress: Number(rawCards.in_progress || 0),
			on_hold: Number(rawCards.on_hold || 0),
			closed: Number(rawCards.closed || 0),
			revoked: Number(rawCards.revoked || 0),
			queued: Number(rawCards.queued || 0),
			cohort_work_items: Number(rawCards.cohort_work_items || 0),
			unattempted_work_items: unattemptedWi,
			attempted_work_items: attemptedWi,
			connected_work_items: connectedWi,
			attempted_unconnected_work_items: attemptedUnconnectedWi,
			dnc_leads: Number(rawCards.dnc_leads || 0),
			dnc_work_items: Number(rawCards.dnc_work_items || 0),
			effective_attempts: Number(rawCards.effective_attempts || 0),
			connected_attempts: Number(rawCards.connected_attempts || 0),
			unreached_attempts: Number(rawCards.unreached_attempts || 0),
			open_followups: Number(rawCards.open_followups || 0),
			due_today_followups: Number(rawCards.due_today_followups || 0),
			overdue_followups: Number(rawCards.overdue_followups || 0),
			pending_corrections: Number(rawCards.pending_corrections || 0),
		})
		return Object.assign({}, data, {
			scope: data.scope || 'self',
			timezone:
				data.timezone || (data.period && data.period.timezone) || cskh.siteTimeZone() || 'Asia/Ho_Chi_Minh',
			cards: cards,
			by_channel: data.by_channel || {},
			by_outcome_group: data.by_outcome_group || {},
			per_user: Array.isArray(data.per_user) ? data.per_user : [],
		})
	}

	async function listMyCustomers(params) {
		const data = await cskh.get(ENDPOINTS.myCustomers, params || {})
		const items = ((data && data.items) || []).map(normalizeWorkItemRow).filter(Boolean)
		return Object.assign({}, data || {}, { items: items })
	}

	async function listScopedCustomers(params) {
		const data = await cskh.get(ENDPOINTS.scopedCustomers, params || {})
		const items = ((data && data.items) || []).map(normalizeWorkItemRow).filter(Boolean)
		return Object.assign({}, data || {}, { items: items })
	}

	async function listWorkItems(params) {
		const data = await cskh.get(ENDPOINTS.listWorkItems, params || {})
		const items = ((data && data.items) || []).map(normalizeWorkItemRow).filter(Boolean)
		return Object.assign({}, data || {}, { items: items })
	}

	async function getWorkItem(params) {
		let workItemId = (params && (params.work_item || params.work_item_id)) || ''
		const leadId = (params && params.lead) || ''

		if (!workItemId && leadId) {
			const res = await listWorkItems({
				search: leadId,
				status: 'all',
				page: 1,
				page_size: 20,
			})
			const exact = (res.items || []).filter(function (row) {
				return row.lead === leadId
			})
			const active = exact.find(function (row) {
				return (
					row.work_item_status === 'assigned' ||
					row.work_item_status === 'in_progress' ||
					row.work_item_status === 'on_hold'
				)
			})
			const chosen = active || exact[0] || null
			if (!chosen || !chosen.work_item) {
				const err = new Error(cskh.errorText('NOT_FOUND') || 'NOT_FOUND')
				err.status = 404
				err.code = 'NOT_FOUND'
				throw err
			}
			workItemId = chosen.work_item
		}

		const data = await cskh.get(ENDPOINTS.getWorkItem, { work_item: workItemId })
		return normalizeWorkItemRow(data)
	}

	async function listTimeline(params) {
		const workItemId = params.work_item || params.work_item_id
		const leadId = params.lead || ''
		const page = params.page || 1
		const pageSize = params.page_size || 20
		const unavailableSources = []
		function unavailable(source, fallback) {
			return function (error) {
				unavailableSources.push({ source: source, code: (error && error.code) || 'ERROR' })
				return fallback
			}
		}

		const attemptsPromise = cskh.get(ENDPOINTS.listAttempts, {
			work_item: workItemId,
			page: page,
			page_size: pageSize,
			include_milestones: 1,
		})

		const followupsPromise = cskh
			.get(ENDPOINTS.listFollowups, {
				work_item: workItemId,
				status: 'all',
				page: 1,
				page_size: 50,
			})
			.catch(unavailable('callbacks', { items: [] }))

		const unlinkedCallsPromise = cskh
			.get(ENDPOINTS.listUnlinkedCallLogs, {
				work_item: workItemId,
			})
			.catch(unavailable('calls', { items: [] }))

		const linkedActivitiesPromise = leadId
			? cskh.get(ENDPOINTS.linkedActivities, { name: leadId }).catch(unavailable('activities', { calls: [], notes: [], tasks: [] }))
			: Promise.resolve({ calls: [], notes: [], tasks: [] })

		const results = await Promise.all([
			attemptsPromise,
			followupsPromise,
			unlinkedCallsPromise,
			linkedActivitiesPromise,
		])

		const attemptsData = results[0] || {}
		const followupsData = results[1] || {}
		const unlinkedData = results[2] || {}
		const rawAct = results[3] || {}
		const linkedAct = Array.isArray(rawAct)
			? {
					calls: rawAct[1] || [],
					notes: rawAct[2] || [],
					tasks: rawAct[3] || [],
				}
			: rawAct

		const attempts = ((attemptsData && (attemptsData.items || attemptsData.attempts)) || [])
			.map(normalizeAttempt)
			.filter(Boolean)

		const milestones = ((attemptsData && attemptsData.ownership_milestones) || [])
			.map(normalizeMilestone)
			.filter(Boolean)

		// Map linked call_log_id -> attempt_id
		const linkedByCallLog = {}
		attempts.forEach(function (att) {
			if (att.call_log_id) {
				linkedByCallLog[att.call_log_id] = att.attempt_id
			}
		})

		// Merge call logs from guarded CRM activities + workflow unlinked call logs
		const callMap = {}
		;((linkedAct && linkedAct.calls) || []).forEach(function (rawCall) {
			const cl = normalizeCallLog(rawCall)
			if (cl && cl.call_log_id) {
				if (linkedByCallLog[cl.call_log_id]) {
					cl.linked_attempt_id = linkedByCallLog[cl.call_log_id]
				}
				callMap[cl.call_log_id] = cl
			}
		})
		;((unlinkedData && (unlinkedData.items || unlinkedData.call_logs)) || []).forEach(function (
			rawCall
		) {
			const cl = normalizeCallLog(rawCall)
			if (cl && cl.call_log_id && !callMap[cl.call_log_id]) {
				if (linkedByCallLog[cl.call_log_id]) {
					cl.linked_attempt_id = linkedByCallLog[cl.call_log_id]
				}
				callMap[cl.call_log_id] = cl
			}
		})
		const callLogs = Object.keys(callMap).map(function (k) {
			return callMap[k]
		})

		// Merge follow-up tasks + general CRM tasks on Lead (deduped by task_id)
		const taskMap = {}
		;((followupsData && followupsData.items) || []).forEach(function (rawTask) {
			const t = normalizeTask(rawTask)
			if (t && t.task_id) taskMap[t.task_id] = t
		})
		;((linkedAct && linkedAct.tasks) || []).forEach(function (rawTask) {
			const t = normalizeTask(rawTask)
			if (t && t.task_id && !taskMap[t.task_id]) {
				taskMap[t.task_id] = t
			}
		})
		const tasks = Object.keys(taskMap).map(function (k) {
			return taskMap[k]
		})

		const notes = ((linkedAct && linkedAct.notes) || []).map(normalizeNote).filter(Boolean)

		return {
			total: Number(attemptsData.total !== undefined ? attemptsData.total : attempts.length),
			page: Number(attemptsData.page || page),
			page_size: Number(attemptsData.page_size || pageSize),
			attempts: attempts,
			call_logs: callLogs,
			tasks: tasks,
			notes: notes,
			milestones: milestones,
			partial: unavailableSources.length > 0,
			unavailable_sources: unavailableSources,
		}
	}

	async function getOutcomeCodes(params) {
		const data = await cskh.get(ENDPOINTS.getOutcomeCodes, params || {})
		const rawList = Array.isArray(data)
			? data
			: (data && (data.items || data.outcomes)) || []
		const policy = data && data.effective_policy ? normalizePolicy(data.effective_policy) : null
		return {
			items: rawList.map(normalizeOutcome).filter(Boolean),
			effective_policy: policy,
			policy_version: policy ? policy.version : null,
			can_manage: !!(cskh.capabilities() && cskh.capabilities().can_manage_settings),
		}
	}

	async function listFollowups(params) {
		const data = await cskh.get(ENDPOINTS.listFollowups, params || {})
		const items = ((data && data.items) || []).map(normalizeTask).filter(Boolean)
		return {
			scope: (data && data.scope) || 'self',
			total: Number((data && data.total) || 0),
			page: Number((data && data.page) || 1),
			page_size: Number((data && data.page_size) || 20),
			as_of: data && data.as_of,
			items: items,
		}
	}

	async function getProgressSummary(params) {
		const raw = await cskh.get(ENDPOINTS.progressSummary, params || {})
		return normalizeProgressSummary(raw)
	}

	async function getSettingsSnapshot() {
		const caps = cskh.capabilities() || {}
		const canManage = !!caps.can_manage_settings
		const includeDisabled = caps.admin || caps.bod ? 1 : 0

		const results = await Promise.all([
			cskh.get(ENDPOINTS.listOutcomes, { include_disabled: includeDisabled }),
			cskh.get(ENDPOINTS.listPolicies, {}),
		])
		const outData = results[0] || {}
		const polData = results[1] || {}
		const rawOutcomes = Array.isArray(outData)
			? outData
			: outData.items || outData.outcomes || []
		const rawPolicies = Array.isArray(polData)
			? polData
			: polData.items || polData.policies || []

		return {
			outcomes: rawOutcomes.map(normalizeOutcome).filter(Boolean),
			policies: rawPolicies.map(normalizePolicy).filter(Boolean),
			can_manage: outData.can_manage !== undefined ? !!outData.can_manage : canManage,
		}
	}

	/* ------------------------------------------------------------------ */
	/* Atomic Write Operations (Single POST per user action + CSRF)       */
	/* ------------------------------------------------------------------ */

	function recordAttempt(payload) {
		return cskh.post(ENDPOINTS.recordAttempt, payload)
	}

	function scheduleFollowup(payload) {
		return cskh.post(ENDPOINTS.scheduleFollowup, payload)
	}

	function completeFollowup(payload) {
		return cskh.post(ENDPOINTS.completeFollowup, payload)
	}

	function closeWorkItem(payload) {
		return cskh.post(ENDPOINTS.closeWorkItem, payload)
	}

	function reopenWorkItem(payload) {
		return cskh.post(ENDPOINTS.reopenWorkItem, payload)
	}

	function requestCorrection(payload) {
		return cskh.post(ENDPOINTS.requestCorrection, payload)
	}

	function reviewCorrection(payload) {
		return cskh.post(ENDPOINTS.reviewCorrection, payload)
	}

	function saveOutcome(payload) {
		return cskh.post(ENDPOINTS.saveOutcome, payload)
	}

	function savePolicy(payload) {
		return cskh.post(ENDPOINTS.savePolicy, payload)
	}

	function setLeadDnc(payload) {
		return cskh.post(ENDPOINTS.setLeadDnc, payload)
	}

	function listIntakeCampaigns() {
		return cskh.get(ENDPOINTS.intakeCampaigns, {})
	}

	function checkPhone(phone) {
		return cskh.get(ENDPOINTS.checkPhone, { phone: phone })
	}

	function addWorker(payload) {
		return cskh.post(ENDPOINTS.addWorker, payload)
	}

	function bulkAddWorkers(payload) {
		return cskh.post(ENDPOINTS.bulkAddWorkers, payload)
	}

	function updateWorkerProfile(payload) {
		return cskh.post(ENDPOINTS.updateWorkerProfile, payload)
	}

	function recordWorkerProgress(payload) {
		return cskh.post(ENDPOINTS.recordWorkerProgress, payload)
	}

	function getAcceptanceBoard(params) {
		return cskh.get(ENDPOINTS.acceptanceBoard, params || {})
	}

	function exportAcceptanceCsv(params) {
		return cskh.get(ENDPOINTS.exportAcceptanceCsv, params || {})
	}

	function lookupPhone(phone) {
		return cskh.get(ENDPOINTS.lookupPhone, { phone: phone })
	}

	function getStatusCatalog() {
		return cskh.get(ENDPOINTS.statusCatalog, {})
	}

	function getWorkerCareProfile(params) {
		return cskh.get(ENDPOINTS.workerProfile, params || {})
	}

	function getWorkerDossier(params) {
		return cskh.get(ENDPOINTS.workerDossier, params || {})
	}

	function executeLifecycleAction(payload) {
		return cskh.post(ENDPOINTS.lifecycleAction, payload)
	}

	function adjustMilestone(payload) {
		return cskh.post(ENDPOINTS.adjustMilestone, payload)
	}

	function getCskhOverview(params) {
		return cskh.get(ENDPOINTS.cskhOverview, params || {})
	}

	function getPlacementCohortReport(params) {
		return cskh.get(ENDPOINTS.placementCohortReport, params || {})
	}

	function getMarketingDrilldown(params) {
		return cskh.get(ENDPOINTS.marketingDrilldown, params || {})
	}

	function exportMarketingExcel(payload) {
		return cskh.post(ENDPOINTS.exportMarketingExcel, payload || {})
	}

	function getMarketingOverview(params) {
		return cskh.get(ENDPOINTS.cskhOverview, params || {})
	}

	function listConstituentRecords(params) {
		return cskh.get(ENDPOINTS.marketingDrilldown, params || {})
	}

	function listPhoneConflicts(params) {
		return cskh.get(ENDPOINTS.listPhoneConflicts, params || {})
	}

	function resolvePhoneConflict(payload) {
		return cskh.post(ENDPOINTS.resolvePhoneConflict, payload || {})
	}

	function listTransferAssignees(params) {
		return cskh.get(ENDPOINTS.transferAssignees, params || {})
	}

	const DEFAULT_SOURCE_GROUPS = [
		{ code: 'facebook_ads', label_vi: 'Quảng cáo Facebook' },
		{ code: 'tiktok_ads', label_vi: 'Quảng cáo TikTok' },
		{ code: 'ctv_referral', label_vi: 'Cộng tác viên (CTV)' },
		{ code: 'resigned_recare', label_vi: 'Lao động đã nghỉ chăm lại' },
		{ code: 'self_sourced', label_vi: 'CSKH tự khai thác' },
		{ code: 'other', label_vi: 'Nguồn khác' },
	]

	const DEFAULT_FALLBACK_SOURCES = [
		{ name: 'Facebook Ads', source_name: 'Facebook Ads', source_group: 'facebook_ads', source_group_label: 'Quảng cáo Facebook', is_default: true, is_default_group_source: true },
		{ name: 'TikTok Ads', source_name: 'TikTok Ads', source_group: 'tiktok_ads', source_group_label: 'Quảng cáo TikTok', is_default: true, is_default_group_source: true },
		{ name: 'CTV giới thiệu', source_name: 'CTV giới thiệu', source_group: 'ctv_referral', source_group_label: 'Cộng tác viên (CTV)', is_default: true, is_default_group_source: true },
		{ name: 'Lao động đã nghỉ chăm lại', source_name: 'Lao động đã nghỉ chăm lại', source_group: 'resigned_recare', source_group_label: 'Lao động đã nghỉ chăm lại', is_default: true, is_default_group_source: true },
		{ name: 'CSKH tự khai thác', source_name: 'CSKH tự khai thác', source_group: 'self_sourced', source_group_label: 'CSKH tự khai thác', is_default: true, is_default_group_source: true },
		{ name: 'Nguồn khác', source_name: 'Nguồn khác', source_group: 'other', source_group_label: 'Nguồn khác', is_default: true, is_default_group_source: true },
	]

	// Exact mirror of T1B `crm_cskh.services.lead_sources.DEFAULT_LEAD_SOURCE_GROUP_MAP` + `VALID_SOURCE_GROUPS`.
	const DEFAULT_SOURCE_FILTER_GROUP_MAP = {
		facebook_ads: 'facebook_ads',
		'facebook ads': 'facebook_ads',
		'quang cao facebook': 'facebook_ads',
		tiktok_ads: 'tiktok_ads',
		'tiktok ads': 'tiktok_ads',
		'quang cao tiktok': 'tiktok_ads',
		ctv_referral: 'ctv_referral',
		'ctv gioi thieu': 'ctv_referral',
		'cong tac vien ctv': 'ctv_referral',
		'cong tac vien': 'ctv_referral',
		resigned_recare: 'resigned_recare',
		'cham soc lai nld da nghi': 'resigned_recare',
		'nld cu cham lai': 'resigned_recare',
		'lao dong da nghi cham lai': 'resigned_recare',
		self_sourced: 'self_sourced',
		'cskh tu khai thac': 'self_sourced',
		'nguon tu khai thac': 'self_sourced',
		'tu khai thac': 'self_sourced',
		other: 'other',
		'nguon khac': 'other',
	}

	function foldVnTokens(val) {
		const raw = String(val || '').trim()
		if (!raw) return ''
		return raw
			.replace(/đ/g, 'd')
			.replace(/Đ/g, 'D')
			.normalize('NFKD')
			.replace(/[\u0300-\u036f]/g, '')
			.replace(/[^a-zA-Z0-9\s_]/g, ' ')
			.toLowerCase()
			.replace(/\s+/g, ' ')
			.trim()
	}

	/**
	 * Shared T1A <-> T1B source-filter classifier (`classify_source_filter_value`).
	 *
	 * - Canonical group codes (`facebook_ads`, ..., `other`) and default-group labels
	 *   (`"Facebook Ads"`, `"Quảng cáo Facebook"`, `"Nguồn khác"`, ...) classify as `kind: 'group'`
	 *   so ALL detailed manual sources mapped into that group (e.g. `"Fanpage KCN VSIP"`) match.
	 * - Specific manual source names (`"Fanpage KCN VSIP"`, `"Zalo OA"`, ...) classify as `kind: 'detail'`
	 *   with `source_detail` set and `source_group` left empty so backend filters strictly on the detail name.
	 */
	function classifySourceFilter(rawValue, catalogItems) {
		const clean = String(rawValue || '').trim()
		if (!clean) {
			return {
				kind: null,
				value: '',
				source: '',
				source_group: '',
				source_detail: '',
			}
		}
		const low = clean.toLowerCase()
		if (DEFAULT_SOURCE_FILTER_GROUP_MAP[low]) {
			const code = DEFAULT_SOURCE_FILTER_GROUP_MAP[low]
			return {
				kind: 'group',
				value: code,
				source: code,
				source_group: code,
				source_detail: '',
			}
		}
		const folded = foldVnTokens(clean)
		if (DEFAULT_SOURCE_FILTER_GROUP_MAP[folded]) {
			const code = DEFAULT_SOURCE_FILTER_GROUP_MAP[folded]
			return {
				kind: 'group',
				value: code,
				source: code,
				source_group: code,
				source_detail: '',
			}
		}
		const list = Array.isArray(catalogItems) ? catalogItems : []
		for (let i = 0; i < list.length; i += 1) {
			const it = list[i]
			if (!it) continue
			const nm = String(it.source_name || it.name || '').trim()
			if (nm && nm.toLowerCase() === low) {
				if (it.is_default_group_source === true || it.is_default === true) {
					const code = String(it.source_group || 'other').trim() || 'other'
					return {
						kind: 'group',
						value: code,
						source: code,
						source_group: code,
						source_detail: '',
					}
				}
				return {
					kind: 'detail',
					value: nm,
					source: nm,
					source_group: '',
					source_detail: nm,
				}
			}
		}
		return {
			kind: 'detail',
			value: clean,
			source: clean,
			source_group: '',
			source_detail: clean,
		}
	}

	function buildReportingSourceParams(rawValue, sourceMode, catalogItems) {
		const mode = String(sourceMode || 'cycle').toLowerCase() === 'original' ? 'original' : 'cycle'
		const classified = classifySourceFilter(rawValue, catalogItems)
		const grp = classified.kind === 'group' ? classified.source_group : ''
		const det = classified.kind === 'detail' ? classified.source_detail : ''
		return {
			source_mode: mode,
			source: classified.source,
			source_group: grp,
			source_detail: det,
			cycle_source_group: mode === 'original' ? '' : grp,
			cycle_source_detail: mode === 'original' ? '' : det,
			initial_source_group: mode === 'original' ? grp : '',
			initial_source_detail: mode === 'original' ? det : '',
		}
	}

	const SOURCE_CATALOG_CACHE_KEY = 'cskh_lead_sources_updated_at'
	let _sourceCatalogMemo = null
	let _sourceCatalogMemoAt = 0

	function sourceGroupLabel(code, groups) {
		const clean = String(code || '').trim()
		const list = Array.isArray(groups) && groups.length ? groups : DEFAULT_SOURCE_GROUPS
		for (let i = 0; i < list.length; i += 1) {
			if (list[i] && (list[i].code === clean || list[i].value === clean)) {
				return list[i].label_vi || list[i].label || clean
			}
		}
		return clean || 'Nguồn khác'
	}

	function normalizeLeadSource(raw, groups) {
		if (!raw) return null
		if (typeof raw === 'string') {
			const clean = raw.trim()
			if (!clean) return null
			return {
				name: clean,
				source_name: clean,
				source_group: 'other',
				source_group_label: sourceGroupLabel('other', groups),
				is_default: false,
				created_at: '',
			}
		}
		const sourceName = String(raw.source_name || raw.name || raw.label || '').trim()
		if (!sourceName) return null
		const groupCode = String(raw.source_group || raw.report_group || raw.group_code || 'other').trim() || 'other'
		const groupLabel = String(
			raw.source_group_label_vi ||
				raw.source_group_label ||
				raw.report_group_label ||
				raw.group_label ||
				sourceGroupLabel(groupCode, groups)
		).trim()
		const isDefault = toBool(
			raw.is_default_group_source !== undefined
				? raw.is_default_group_source
				: raw.is_default || raw.is_system,
			false
		)
		return {
			name: String(raw.name || sourceName),
			source_name: sourceName,
			source_group: groupCode,
			source_group_label: groupLabel,
			is_default: isDefault,
			is_default_group_source: isDefault,
			enabled: raw.enabled === undefined ? true : toBool(raw.enabled, true),
			created_at: raw.created_at || raw.creation || '',
		}
	}

	function invalidateSourceCatalogCache() {
		_sourceCatalogMemo = null
		_sourceCatalogMemoAt = 0
		try {
			window.sessionStorage.setItem(SOURCE_CATALOG_CACHE_KEY, String(Date.now()))
		} catch (_err) {
			/* ignore storage errors */
		}
	}

	async function listLeadSources(params, opts) {
		const q = params || {}
		const force = Boolean(opts && opts.force)
		const hasFilter = Boolean((q.search && String(q.search).trim()) || (q.source_group && String(q.source_group).trim()))
		let externalStamp = 0
		try {
			externalStamp = Number(window.sessionStorage.getItem(SOURCE_CATALOG_CACHE_KEY) || 0)
		} catch (_err) {
			externalStamp = 0
		}
		if (!force && !hasFilter && _sourceCatalogMemo && _sourceCatalogMemoAt >= externalStamp) {
			return _sourceCatalogMemo
		}
		const res = await cskh.get(ENDPOINTS.listLeadSources, q)
		const groups = Array.isArray(res && res.source_groups) && res.source_groups.length
			? res.source_groups
			: DEFAULT_SOURCE_GROUPS
		const rawItems = Array.isArray(res) ? res : (res && (res.items || res.sources || res.lead_sources)) || []
		const items = rawItems
			.map(function (row) {
				return normalizeLeadSource(row, groups)
			})
			.filter(Boolean)
		const out = {
			items: items,
			total: res && res.total !== undefined ? Number(res.total) : items.length,
			source_groups: groups,
			can_manage_catalog:
				res && res.can_manage_catalog !== undefined
					? Boolean(res.can_manage_catalog)
					: Boolean(cskh.capabilities() && (cskh.capabilities().can_manage_catalog || cskh.capabilities().admin)),
		}
		if (!hasFilter) {
			_sourceCatalogMemo = out
			_sourceCatalogMemoAt = Date.now()
		}
		return out
	}

	async function saveLeadSource(payload) {
		const raw = payload || {}
		const body = {
			source_name: raw.source_name || raw.name || '',
			source_group: raw.source_group || 'other',
		}
		const res = await cskh.post(ENDPOINTS.createLeadSource, body)
		invalidateSourceCatalogCache()
		return res
	}

	async function loadSourceCatalogSafe(opts) {
		try {
			const res = await listLeadSources({ page: 1, page_size: 200 }, opts)
			if (res && Array.isArray(res.items) && res.items.length) {
				return res
			}
		} catch (_err) {
			/* fall through to fallback catalog */
		}
		return {
			items: DEFAULT_FALLBACK_SOURCES.slice(),
			total: DEFAULT_FALLBACK_SOURCES.length,
			source_groups: DEFAULT_SOURCE_GROUPS.slice(),
			can_manage_catalog: Boolean(
				cskh.capabilities() && (cskh.capabilities().can_manage_catalog || cskh.capabilities().admin)
			),
			fallback: true,
		}
	}

	function populateSourceSelect(selectEl, items, options) {
		if (!selectEl) return
		const opts = options || {}
		const prevValue = opts.selectedValue !== undefined ? opts.selectedValue : selectEl.value
		const list = Array.isArray(items) && items.length ? items : DEFAULT_FALLBACK_SOURCES
		cskh.clear(selectEl)
		if (opts.includeAll) {
			selectEl.appendChild(
				cskh.el('option', {
					value: '',
					text: opts.allLabel || cskh.t('All sources'),
				})
			)
		} else if (opts.placeholder) {
			selectEl.appendChild(
				cskh.el('option', {
					value: '',
					text: opts.placeholder,
				})
			)
		}
		const seen = {}
		list.forEach(function (src) {
			const item = normalizeLeadSource(src, opts.sourceGroups)
			if (!item || seen[item.source_name.toLowerCase()]) return
			seen[item.source_name.toLowerCase()] = true
			const optEl = cskh.el('option', {
				value: item.source_name,
				text: opts.showGroup
					? item.source_name + ' (' + item.source_group_label + ')'
					: item.source_name,
			})
			optEl.setAttribute('data-source-group', item.source_group)
			optEl.setAttribute('data-source-group-label', item.source_group_label)
			selectEl.appendChild(optEl)
		})
		if (prevValue && selectEl.querySelector('option[value="' + prevValue.replace(/"/g, '\\"') + '"]')) {
			selectEl.value = prevValue
		} else if (prevValue && opts.preserveUnknownValue) {
			const customOpt = cskh.el('option', { value: prevValue, text: prevValue })
			customOpt.setAttribute('data-source-group', 'other')
			selectEl.appendChild(customOpt)
			selectEl.value = prevValue
		}
	}

	async function listAssignmentStaff() {
		try {
			const res = await cskh.get(ENDPOINTS.transferAssignees, {})
			if (res && Array.isArray(res.items)) return res
		} catch (_err) {
			/* fall back to admin assignees endpoint if needed */
		}
		return cskh.get(ENDPOINTS.adminAssignees, {})
	}

	function listAssignableRecords(params) {
		return cskh.get(ENDPOINTS.listAssignableRecords, params || {})
	}

	function assignRecords(payload) {
		const body = Object.assign({}, payload || {})
		if (!body.idempotency_key) {
			body.idempotency_key = 'ui-assign-' + cskh.uuid()
		}
		if (Array.isArray(body.assignment_targets)) {
			body.assignment_targets = JSON.stringify(body.assignment_targets)
		}
		if (Array.isArray(body.work_items)) {
			body.work_items = JSON.stringify(body.work_items)
		}
		if (Array.isArray(body.leads)) {
			body.leads = JSON.stringify(body.leads)
		}
		return cskh.post(ENDPOINTS.assignBySource, body)
	}

	function listSourceAssignmentRuns(params) {
		return cskh.get(ENDPOINTS.listSourceAssignmentRuns, params || {})
	}

	function listImportBatches(params) {
		return cskh.get(ENDPOINTS.listImportBatches, params || {})
	}

	function listPoolRecords(params) {
		return cskh.get(ENDPOINTS.poolList, params || {})
	}

	function transferCareCycle(payload) {
		const body = Object.assign({}, payload || {})
		if (!body.request_id) {
			body.request_id = 'ui-xfer-' + cskh.uuid()
		}
		return cskh.post(ENDPOINTS.transferCareCycle, body)
	}

	return {
		ENDPOINTS: ENDPOINTS,
		buildWorkItemsQuery: buildWorkItemsQuery,
		normalizeProgressSummary: normalizeProgressSummary,
		normalizeOutcome: normalizeOutcome,
		normalizePolicy: normalizePolicy,
		normalizeWorkItemRow: normalizeWorkItemRow,
		normalizeAttempt: normalizeAttempt,
		normalizeCallLog: normalizeCallLog,
		normalizeTask: normalizeTask,
		normalizeNote: normalizeNote,
		listMyCustomers: listMyCustomers,
		listScopedCustomers: listScopedCustomers,
		listWorkItems: listWorkItems,
		getWorkItem: getWorkItem,
		listTimeline: listTimeline,
		getOutcomeCodes: getOutcomeCodes,
		listFollowups: listFollowups,
		getProgressSummary: getProgressSummary,
		getSettingsSnapshot: getSettingsSnapshot,
		recordAttempt: recordAttempt,
		scheduleFollowup: scheduleFollowup,
		completeFollowup: completeFollowup,
		closeWorkItem: closeWorkItem,
		reopenWorkItem: reopenWorkItem,
		requestCorrection: requestCorrection,
		reviewCorrection: reviewCorrection,
		saveOutcome: saveOutcome,
		savePolicy: savePolicy,
		setLeadDnc: setLeadDnc,
		listIntakeCampaigns: listIntakeCampaigns,
		checkPhone: checkPhone,
		addWorker: addWorker,
		bulkAddWorkers: bulkAddWorkers,
		updateWorkerProfile: updateWorkerProfile,
		recordWorkerProgress: recordWorkerProgress,
		getAcceptanceBoard: getAcceptanceBoard,
		exportAcceptanceCsv: exportAcceptanceCsv,
		getStatusCatalog: getStatusCatalog,
		lookupPhone: lookupPhone,
		getWorkerCareProfile: getWorkerCareProfile,
		getWorkerDossier: getWorkerDossier,
		executeLifecycleAction: executeLifecycleAction,
		adjustMilestone: adjustMilestone,
		getCskhOverview: getCskhOverview,
		getPlacementCohortReport: getPlacementCohortReport,
		getMarketingDrilldown: getMarketingDrilldown,
		exportMarketingExcel: exportMarketingExcel,
		getMarketingOverview: getMarketingOverview,
		listConstituentRecords: listConstituentRecords,
		listPhoneConflicts: listPhoneConflicts,
		resolvePhoneConflict: resolvePhoneConflict,
		listTransferAssignees: listTransferAssignees,
		transferCareCycle: transferCareCycle,
		DEFAULT_SOURCE_GROUPS: DEFAULT_SOURCE_GROUPS,
		sourceGroupLabel: sourceGroupLabel,
		classifySourceFilter: classifySourceFilter,
		buildReportingSourceParams: buildReportingSourceParams,
		normalizeLeadSource: normalizeLeadSource,
		invalidateSourceCatalogCache: invalidateSourceCatalogCache,
		listLeadSources: listLeadSources,
		createLeadSource: saveLeadSource,
		saveLeadSource: saveLeadSource,
		loadSourceCatalogSafe: loadSourceCatalogSafe,
		populateSourceSelect: populateSourceSelect,
		listAssignmentStaff: listAssignmentStaff,
		listAssignableRecords: listAssignableRecords,
		assignBySource: assignRecords,
		assignRecords: assignRecords,
		listSourceAssignmentRuns: listSourceAssignmentRuns,
		listImportBatches: listImportBatches,
		listPoolRecords: listPoolRecords,
	}
})()
