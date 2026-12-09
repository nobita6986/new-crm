/* Customer Care Workspace (`/cskh/work-item`, P2 WP07–WP08).

   Responsibilities:
     * Loads `get_work_item`, `list_attempts` (+ native Call Logs, Tasks, Notes),
       and `get_outcome_codes` for `?id=<work_item>` or `?lead=<lead_id>`.
     * Clears ALL workspace DOM immediately on `FORBIDDEN` / `NOT_FOUND` /
       `OWNERSHIP_CHANGED` so URL replay after `A -> B` transfer leaks 0 PII.
     * Exposes atomic single-API write actions gated by server `capabilities`:
       - Quick Record Attempt (`workflow.record_attempt`)
       - Schedule / Reschedule Callback (`workflow.schedule_followup`)
       - Cancel Callback with audit reason (`workflow.complete_followup`)
       - Close Work Item (`workflow.close_work_item`)
       - Reopen Work Item (`workflow.reopen_work_item`)
       - Request Append-Only Correction / Void / Restore (`workflow.request_correction`)
       - Review Pending Correction (`workflow.review_correction`)
     * Renders Unified Timeline with strict honesty invariants:
       - Zero direct Edit or Delete controls on `CSKH Contact Attempt`
       - `Self-reported` vs `Verified` badge on every Attempt
       - `message_sent_no_reply` and `no_answer` never shown as `Connected`
       - `CRM Task` (`Done` or `Open`) and `FCRM Note` explicitly marked as
         excluded from attempt counts and never shown as `Connected`.
*/
(function () {
	'use strict'

	const PAGE_SIZE = 20
	const caps = cskh.capabilities() || {}
	const allowPii = !!caps.pii
	const isAdmin = !!caps.admin
	const canOpenCrm = !!caps.can_open_crm_app

	const pager = cskh.pager({
		pageSize: PAGE_SIZE,
		range: document.getElementById('wi-range'),
		prev: document.getElementById('wi-prev'),
		next: document.getElementById('wi-next'),
	})
	const reads = cskh.sequencer()

	let currentWi = null
	let currentProfile = null
	let currentOutcomes = []
	let currentTimeline = {
		attempts: [],
		call_logs: [],
		tasks: [],
		notes: [],
		milestones: [],
	}
	let timelineFilter = 'all'

	function queryParams() {
		const sp = new URLSearchParams(window.location.search || '')
		return {
			work_item: (sp.get('id') || sp.get('work_item') || '').trim(),
			lead: (sp.get('lead') || '').trim(),
			return_to: (sp.get('return_to') || '').trim(),
		}
	}

	function syncBackLink() {
		const backEl = document.getElementById('wi-back-link')
		if (!backEl) return
		const q = queryParams()
		if (q.return_to && q.return_to.indexOf('/cskh') === 0) {
			backEl.href = q.return_to
		}
	}

	function wipeWorkspaceDom() {
		currentWi = null
		currentProfile = null
		currentTimeline = { attempts: [], call_logs: [], tasks: [], notes: [], milestones: [] }
		const summaryCard = document.getElementById('wi-summary-card')
		const drawerCard = document.getElementById('wi-action-drawer')
		const cyclesCard = document.getElementById('wi-cycles-card')
		const timelineCard = document.getElementById('wi-timeline-card')
		if (summaryCard) {
			summaryCard.hidden = true
			cskh.clear(document.getElementById('wi-summary-header'))
			cskh.clear(document.getElementById('wi-summary-metrics'))
			cskh.clear(document.getElementById('wi-dates-split'))
			cskh.clear(document.getElementById('wi-summary-actions'))
		}
		if (drawerCard) {
			drawerCard.hidden = true
			cskh.clear(document.getElementById('wi-action-drawer-body'))
		}
		if (cyclesCard) {
			cyclesCard.hidden = true
			cskh.clear(document.getElementById('wi-cycles-body'))
			cskh.clear(document.getElementById('wi-transfers-body'))
		}
		if (timelineCard) {
			timelineCard.hidden = true
			cskh.clear(document.getElementById('wi-timeline-list'))
		}
	}

	function metric(label, valueNodeOrText) {
		const valEl =
			valueNodeOrText && typeof valueNodeOrText === 'object' && valueNodeOrText.nodeType
				? cskh.el('div', { class: 'value', style: 'font-size: 16px;' }, [valueNodeOrText])
				: cskh.el('div', {
						class: 'value',
						style: 'font-size: 16px;',
						text:
							valueNodeOrText === undefined || valueNodeOrText === null || valueNodeOrText === ''
								? '—'
								: String(valueNodeOrText),
					})
		return cskh.el('div', { class: 'cskh-metric' }, [
			cskh.el('div', { class: 'label', text: label }),
			valEl,
		])
	}

	/* ------------------------------------------------------------------ */
	/* Header Summary & Action Bar                                        */
	/* ------------------------------------------------------------------ */

	function renderSummary() {
		const card = document.getElementById('wi-summary-card')
		const header = document.getElementById('wi-summary-header')
		const metrics = document.getElementById('wi-summary-metrics')
		const actions = document.getElementById('wi-summary-actions')
		cskh.clear(header)
		cskh.clear(metrics)
		cskh.clear(actions)
		if (!currentWi) {
			card.hidden = true
			return
		}

		const wi = currentWi
		const wiCaps = wi.capabilities || {}

		const badges = [
			cskh.el('span', {
				class: cskh.stateBadge(wi.worker_stage || wi.work_item_status),
				text: cskh.workerStageLabel
					? cskh.workerStageLabel(wi.worker_stage)
					: cskh.workItemStateLabel(wi.work_item_status),
			}),
			cskh.el('span', {
				class: cskh.stateBadge(wi.work_item_status),
				text: cskh.workItemStateLabel(wi.work_item_status),
			}),
		]
		if (wi.source_type === 'self_sourced') {
			badges.push(
				cskh.el('span', {
					class: cskh.stateBadge('connected'),
					text: cskh.t('Self-sourced'),
				})
			)
		}
		if (wi.do_not_contact) {
			badges.push(
				cskh.el('span', {
					class: cskh.stateBadge('dnc'),
					text: cskh.t('Do not contact'),
				})
			)
		}
		if (wi.followup_state && wi.next_action_due) {
			badges.push(
				cskh.el('span', {
					class: cskh.stateBadge(wi.followup_state),
					text: cskh.dueStateLabel(wi.followup_state),
				})
			)
		}

		const profileSub = [
			wi.birth_year ? cskh.t('Birth year') + ': ' + wi.birth_year : '',
			wi.gender || '',
			wi.current_area || '',
			wi.id_card_status || '',
			wi.worker_tags || '',
		].filter(Boolean)

		header.appendChild(
			cskh.el(
				'div',
				{
					class: 'cskh-actions',
					style: 'justify-content: space-between; align-items: flex-start;',
				},
				[
					cskh.el('div', {}, [
						cskh.el('h2', {
							style: 'margin: 0 0 6px;',
							text: (allowPii && wi.display_name) || wi.lead || wi.work_item,
						}),
						cskh.el('div', { class: 'cskh-badge-stack' }, badges),
						allowPii && profileSub.length
							? cskh.el('div', {
									class: 'cskh-worker-submeta',
									style: 'margin-top: 6px;',
									text: profileSub.join(' · '),
								})
							: null,
					]),
					cskh.el('div', { class: 'cskh-muted cskh-mono', style: 'text-align: right;' }, [
						cskh.el('div', { text: cskh.t('Work item') + ': ' + wi.work_item }),
						cskh.el('div', {
							text:
								cskh.t('Revision') +
								': v' +
								wi.revision +
								(wi.policy
									? ' · ' +
										cskh.t('Effective policy') +
										': ' +
										wi.policy.name +
										' (v' +
										wi.policy.version +
										')'
									: ''),
						}),
					]),
				]
			)
		)

		const effPhone = wi.national_phone || wi.phone || ''
		const phoneNode = cskh.el('div', { class: 'cskh-phone-bar' }, [
			cskh.el('span', {
				class: 'cskh-phone-num',
				text: allowPii && effPhone ? cskh.formatPhone(effPhone) : '—',
			}),
			allowPii && effPhone && cskh.telUrl(effPhone)
				? cskh.el('a', {
						class: 'cskh-phone-link is-call',
						href: cskh.telUrl(effPhone),
						text: cskh.t('Call'),
					})
				: null,
			allowPii && effPhone && cskh.zaloUrl(effPhone)
				? cskh.el('a', {
						class: 'cskh-phone-link is-zalo',
						href: cskh.zaloUrl(effPhone),
						target: '_blank',
						rel: 'noopener noreferrer',
						text: 'Zalo',
					})
				: null,
			allowPii && effPhone
				? cskh.el('button', {
						class: 'cskh-btn is-small',
						id: 'wi-btn-copy-phone',
						type: 'button',
						text: cskh.t('Copy'),
						onclick: function () {
							cskh.copyPhone(effPhone)
						},
					})
				: null,
		])

		const kcnFactoryText =
			[wi.target_factory, wi.target_industrial_zone].filter(Boolean).join(' · ') ||
			wi.campaign_title ||
			wi.campaign_code ||
			wi.campaign

		const cycleNum = wi.cycle_number || 1
		const over7Achieved = Boolean(
			wi.over_7_days_achieved && Number(wi.confirmed_workdays || 0) >= 8
		)
		const confirmedDays = Number(wi.confirmed_workdays || 0)
		const stageLabelText =
			wi.worker_stage_label ||
			(cskh.workerStageLabel ? cskh.workerStageLabel(wi.worker_stage) : wi.worker_stage)

		metrics.appendChild(metric(cskh.t('Phone number'), phoneNode))
		metrics.appendChild(
			metric(
				cskh.t('Care cycle') + ' & ' + cskh.t('Care status'),
				cskh.t('Cycle #') + cycleNum + ' · ' + stageLabelText
			)
		)
		metrics.appendChild(metric(cskh.t('Receiving company / Factory'), kcnFactoryText))
		metrics.appendChild(
			metric(
				cskh.t('Current owner'),
				(wi.assigned_to || wi.owner_at_close || '—') +
					(wi.owner_at_placement
						? ' (' + cskh.t('Owner at placement') + ': ' + wi.owner_at_placement + ')'
						: '')
			)
		)
		metrics.appendChild(
			metric(
				cskh.t('Cycle source') + ' / ' + cskh.t('Original worker source'),
				(wi.cycle_source || '—') +
					' · ' +
					cskh.t('Original worker source') +
					': ' +
					(wi.original_source || wi.source || '—') +
					(wi.referrer ? ' · CTV: ' + wi.referrer : '')
			)
		)
		metrics.appendChild(
			metric(
				cskh.t('Contact count'),
				cskh.formatNumber(wi.attempt_count) +
					' (' +
					cskh.t('Connected') +
					': ' +
					cskh.formatNumber(wi.connected_count) +
					')'
			)
		)
		metrics.appendChild(
			metric(
				cskh.t('Next action & deadline'),
				(wi.next_action_text ? wi.next_action_text + ' · ' : '') +
					(wi.next_action_due ? cskh.formatDate(wi.next_action_due) : cskh.t('No open callback.'))
			)
		)

		renderDatesAndMilestoneSplit(wi, over7Achieved, confirmedDays)
		renderCyclesAndTransfers()

		if (wiCaps.can_record_progress) {
			actions.appendChild(
				cskh.el('button', {
					class: 'cskh-btn is-success',
					id: 'wi-btn-kcn-progress',
					type: 'button',
					text: cskh.t('Update KCN progress'),
					onclick: openKcnProgressDrawer,
				})
			)
		}
		if (wiCaps.can_update_profile) {
			actions.appendChild(
				cskh.el('button', {
					class: 'cskh-btn',
					id: 'wi-btn-edit-profile',
					type: 'button',
					text: cskh.t('Save worker profile'),
					onclick: openProfileDrawer,
				})
			)
		}

		if (wiCaps.can_record_attempt) {
			actions.appendChild(
				cskh.el('button', {
					class: 'cskh-btn is-primary',
					id: 'wi-btn-record',
					type: 'button',
					text: cskh.t('Record result'),
					onclick: function () {
						openAttemptDrawer(false)
					},
				})
			)
		}
		if (wiCaps.can_complete_followup && wi.open_callback_task_id && wiCaps.can_record_attempt) {
			actions.appendChild(
				cskh.el('button', {
					class: 'cskh-btn is-primary',
					id: 'wi-btn-complete-callback',
					type: 'button',
					text: cskh.t('Record & complete'),
					onclick: function () {
						openAttemptDrawer(true)
					},
				})
			)
		}
		if (wiCaps.can_schedule_followup) {
			actions.appendChild(
				cskh.el('button', {
					class: 'cskh-btn',
					id: 'wi-btn-schedule-followup',
					type: 'button',
					text: wi.open_callback_task_id
						? cskh.t('Reschedule')
						: cskh.t('Schedule / update callback'),
					onclick: openScheduleDrawer,
				})
			)
		}
		if (wiCaps.can_complete_followup && wi.open_callback_task_id) {
			actions.appendChild(
				cskh.el('button', {
					class: 'cskh-btn',
					id: 'wi-btn-cancel-callback',
					type: 'button',
					text: cskh.t('Cancel callback'),
					onclick: openCancelCallbackDrawer,
				})
			)
		}
		if (wiCaps.can_close_work_item) {
			actions.appendChild(
				cskh.el('button', {
					class: 'cskh-btn',
					id: 'wi-btn-close-wi',
					type: 'button',
					text: cskh.t('Close work item'),
					onclick: openCloseWorkItemDrawer,
				})
			)
		}
		const wiStatus = String(wi.work_item_status || wi.status || '')
		if (
			wiCaps.can_transfer_owner &&
			((wiStatus === 'queued' && isAdmin) ||
				['assigned', 'in_progress', 'on_hold'].indexOf(wiStatus) >= 0)
		) {
			actions.appendChild(
				cskh.el('button', {
					class: 'cskh-btn is-primary',
					id: 'wi-btn-transfer-owner',
					type: 'button',
					text: cskh.t('Transfer owner'),
					onclick: openTransferOwnerDrawer,
				})
			)
		}
		if (wiCaps.can_reopen_work_item) {
			actions.appendChild(
				cskh.el('button', {
					class: 'cskh-btn is-primary',
					id: 'wi-btn-reopen-wi',
					type: 'button',
					text: cskh.t('Reopen work item'),
					onclick: openReopenWorkItemDrawer,
				})
			)
		}
		if (allowPii && canOpenCrm && wi.lead) {
			actions.appendChild(
				cskh.el('a', {
					class: 'cskh-btn',
					href: '/crm/leads/' + encodeURIComponent(wi.lead),
					text: cskh.t('Open in CRM'),
				})
			)
		}

		card.hidden = false
	}

	/* ------------------------------------------------------------------ */
	/* Action Drawers (Single-API Orchestration Forms)                     */
	/* ------------------------------------------------------------------ */

	function closeDrawer() {
		const card = document.getElementById('wi-action-drawer')
		const body = document.getElementById('wi-action-drawer-body')
		if (card) card.hidden = true
		cskh.clear(body)
	}

	async function openTransferOwnerDrawer() {
		if (!currentWi) return
		const wi = currentWi
		const wiId = wi.work_item_id || wi.work_item
		const card = document.getElementById('wi-action-drawer')
		const body = document.getElementById('wi-action-drawer-body')
		cskh.clear(body)
		card.hidden = false
		body.appendChild(cskh.el('p', { class: 'cskh-loading', text: cskh.t('Loading...') }))
		card.scrollIntoView({ behavior: 'smooth', block: 'nearest' })

		const alertBox = cskh.el('div', { 'aria-live': 'polite' })
		let candidates = []
		try {
			const res = await cskhP2Api.listTransferAssignees({
				work_item: wiId,
				campaign: wi.campaign || '',
			})
			candidates = (res && res.items) || []
		} catch (err) {
			cskh.clear(body)
			cskh.renderError(body, err)
			return
		}

		cskh.clear(body)
		const targetSelect = cskh.el('select', { class: 'cskh-select', id: 'wi-transfer-target' }, [
			cskh.el('option', { value: '', text: cskh.t('Select...') }),
		])
		candidates.forEach(function (c) {
			if (c.user === wi.assigned_to) return
			targetSelect.appendChild(
				cskh.el('option', {
					value: c.user,
					text: (c.full_name || c.user) + ' (' + c.user + ')',
				})
			)
		})
		const reasonInput = cskh.el('input', {
			class: 'cskh-input',
			id: 'wi-transfer-reason',
			type: 'text',
			placeholder: cskh.t('Reason'),
		})
		const confirmBtn = cskh.el('button', {
			class: 'cskh-btn is-primary',
			type: 'button',
			text: cskh.t('Transfer owner'),
			onclick: async function () {
				const toUser = (targetSelect.value || '').trim()
				const reasonTxt = (reasonInput.value || '').trim()
				cskh.clear(alertBox)
				if (!toUser) {
					cskh.alert(alertBox, 'warning', cskh.t('Select the new owner of the work item.'))
					return
				}
				if (reasonTxt.length < 3) {
					cskh.alert(
						alertBox,
						'warning',
						cskh.t('A reason is required to transfer or revoke an ownership.')
					)
					return
				}
				confirmBtn.disabled = true
				try {
					await cskhP2Api.transferCareCycle({
						work_item: wiId,
						to_user: toUser,
						reason: reasonTxt,
						request_id: 'wi-xfer-' + cskh.uuid(),
					})
					cskh.toast('success', cskh.t('Transferred') + ': ' + wiId)
					closeDrawer()
					await loadAll()
				} catch (err) {
					cskh.renderError(alertBox, err)
				} finally {
					confirmBtn.disabled = false
				}
			},
		})

		body.appendChild(
			cskh.el('div', { class: 'cskh-panel' }, [
				cskh.el('h3', { style: 'margin-top: 0;', text: cskh.t('Transfer the ownership') }),
				alertBox,
				cskh.el('div', { class: 'cskh-form-grid' }, [
					cskh.el('label', { class: 'cskh-field' }, [
						cskh.el('span', { text: cskh.t('New owner') }),
						targetSelect,
					]),
					cskh.el('label', { class: 'cskh-field' }, [
						cskh.el('span', { text: cskh.t('Reason') }),
						reasonInput,
					]),
				]),
				cskh.el('div', { class: 'cskh-actions', style: 'margin-top: 12px;' }, [
					confirmBtn,
					cskh.el('button', {
						class: 'cskh-btn',
						type: 'button',
						text: cskh.t('Cancel'),
						onclick: closeDrawer,
					}),
				]),
			])
		)
	}

	function openProfileDrawer() {
		if (!currentWi) return
		const wi = currentWi
		const card = document.getElementById('wi-action-drawer')
		const body = document.getElementById('wi-action-drawer-body')
		cskh.clear(body)
		card.hidden = false

		const alertBox = cskh.el('div', { 'aria-live': 'polite' })
		const nameInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			value: wi.display_name || '',
		})
		const yearInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'number',
			min: '1960',
			max: '2012',
			value: wi.birth_year ? String(wi.birth_year) : '',
		})
		const genderSelect = cskh.el('select', { class: 'cskh-select' }, [
			cskh.el('option', { value: '', text: cskh.t('Select...') }),
			cskh.el('option', { value: 'Nam', text: cskh.t('Male') }),
			cskh.el('option', { value: 'Nu', text: cskh.t('Female') }),
			cskh.el('option', { value: 'Khac', text: cskh.t('Other') }),
		])
		genderSelect.value = wi.gender || ''
		const areaInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			value: wi.current_area || '',
		})
		const cccdSelect = cskh.el('select', { class: 'cskh-select' }, [
			cskh.el('option', { value: '', text: cskh.t('Select...') }),
			cskh.el('option', { value: 'Co CCCD goc', text: cskh.t('Original chip ID ready') }),
			cskh.el('option', { value: 'VNeID muc 2', text: cskh.t('VNeID level 2') }),
			cskh.el('option', { value: 'Mat / dang lam lai', text: cskh.t('Lost / renewing') }),
		])
		cccdSelect.value = wi.id_card_status || ''
		const facInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			value: wi.target_factory || '',
		})
		const izInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			value: wi.target_industrial_zone || '',
		})
		const tagsInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			value: wi.worker_tags || '',
		})

		const saveBtn = cskh.el('button', {
			class: 'cskh-btn is-primary',
			type: 'button',
			text: cskh.t('Save worker profile'),
			onclick: async function () {
				saveBtn.disabled = true
				cskh.clear(alertBox)
				try {
					await cskhP2Api.updateWorkerProfile({
						work_item: wi.work_item_id || wi.work_item,
						full_name: nameInput.value.trim() || null,
						birth_year: yearInput.value ? Number(yearInput.value) : '',
						gender: genderSelect.value,
						current_area: areaInput.value.trim(),
						id_card_status: cccdSelect.value,
						target_factory: facInput.value.trim(),
						target_industrial_zone: izInput.value.trim(),
						worker_tags: tagsInput.value.trim(),
					})
					cskh.toast('success', cskh.t('Worker profile saved.'))
					closeDrawer()
					await loadAll()
				} catch (err) {
					cskh.renderError(alertBox, err)
				} finally {
					saveBtn.disabled = false
				}
			},
		})

		body.appendChild(
			cskh.el('div', { class: 'cskh-panel' }, [
				cskh.el('h3', { style: 'margin-top: 0;', text: cskh.t('Edit worker screening profile (name, birth year, area, notes)') }),
				alertBox,
				cskh.el('div', { class: 'cskh-form-grid' }, [
					cskh.el('label', { class: 'cskh-field' }, [cskh.el('span', { text: cskh.t('Worker full name') }), nameInput]),
					cskh.el('label', { class: 'cskh-field' }, [cskh.el('span', { text: cskh.t('Birth year') }), yearInput]),
					cskh.el('label', { class: 'cskh-field' }, [cskh.el('span', { text: cskh.t('Gender') }), genderSelect]),
					cskh.el('label', { class: 'cskh-field' }, [cskh.el('span', { text: cskh.t('Citizen ID (CCCD) status') }), cccdSelect]),
					cskh.el('label', { class: 'cskh-field' }, [cskh.el('span', { text: cskh.t('Current area / boarding house') }), areaInput]),
					cskh.el('label', { class: 'cskh-field' }, [cskh.el('span', { text: cskh.t('Factory name') }), facInput]),
					cskh.el('label', { class: 'cskh-field' }, [cskh.el('span', { text: cskh.t('Industrial zone') }), izInput]),
					cskh.el('label', { class: 'cskh-field' }, [cskh.el('span', { text: cskh.t('Screening notes (shift, tattoos, skills, transport...)') }), tagsInput]),
				]),
				cskh.el('div', { class: 'cskh-actions', style: 'margin-top: 12px;' }, [
					saveBtn,
					cskh.el('button', { class: 'cskh-btn', type: 'button', text: cskh.t('Cancel'), onclick: closeDrawer }),
				]),
			])
		)
		card.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
	}

	function renderDatesAndMilestoneSplit(wi, over7Achieved, confirmedDays) {
		const host = document.getElementById('wi-dates-split')
		if (!host) return
		cskh.clear(host)

		const ivStatusMap = {
			pending: cskh.t('Interview pending'),
			passed: cskh.t('Interview passed'),
			failed: cskh.t('Interview failed'),
			no_show: cskh.t('Interview no-show'),
			cancelled: cskh.t('Interview cancelled'),
			skipped: cskh.t('Interview skipped (direct join)'),
		}
		const joinStatusMap = {
			pending: cskh.t('Joining pending'),
			joined: cskh.t('Joined (started working)'),
			no_show: cskh.t('Joining no-show'),
			cancelled: cskh.t('Joining cancelled'),
		}

		// Panel 1: Expected / Scheduled dates
		const expectedBox = cskh.el('div', { class: 'cskh-panel' }, [
			cskh.el('strong', { text: '1. ' + cskh.t('Expected dates (Scheduled)') }),
			cskh.el('div', { class: 'cskh-muted', style: 'margin-top: 6px; font-size: 13px;' }, [
				cskh.el('div', {
					text:
						'• ' +
						cskh.t('Expected interview date') +
						': ' +
						(wi.interview_date ? cskh.formatDateOnly(wi.interview_date) : '—') +
						(wi.interview_location ? ' (' + wi.interview_location + ')' : ''),
				}),
				cskh.el('div', {
					text:
						'• ' +
						cskh.t('Expected joining date') +
						': ' +
						(wi.expected_join_date ? cskh.formatDateOnly(wi.expected_join_date) : '—') +
						(wi.joining_status && joinStatusMap[wi.joining_status]
							? ' [' + joinStatusMap[wi.joining_status] + ']'
							: ''),
				}),
				cskh.el('div', {
					text:
						'• ' +
						cskh.t("Expected '> 7 days' check date") +
						': ' +
						(wi.expected_milestone_check_date
							? cskh.formatDateOnly(wi.expected_milestone_check_date)
							: '—'),
				}),
				cskh.el('div', {
					text:
						'• ' +
						cskh.t('Handling deadline') +
						': ' +
						(wi.next_action_due ? cskh.formatDate(wi.next_action_due) : '—'),
				}),
			]),
		])

		// Panel 2: Actual dates
		const actualBox = cskh.el('div', { class: 'cskh-panel' }, [
			cskh.el('strong', { text: '2. ' + cskh.t('Actual dates (Confirmed)') }),
			cskh.el('div', { class: 'cskh-muted', style: 'margin-top: 6px; font-size: 13px;' }, [
				cskh.el('div', {
					text:
						'• ' +
						cskh.t('Actual interview date') +
						': ' +
						(wi.actual_interview_date ? cskh.formatDateOnly(wi.actual_interview_date) : '—') +
						(wi.interview_status && ivStatusMap[wi.interview_status]
							? ' [' + ivStatusMap[wi.interview_status] + ']'
							: ''),
				}),
				cskh.el('div', {
					text:
						'• ' +
						cskh.t('Actual start date') +
						': ' +
						(wi.actual_start_date ? cskh.formatDateOnly(wi.actual_start_date) : '—'),
				}),
				cskh.el('div', {
					text:
						'• ' +
						cskh.t('Actual leave date') +
						': ' +
						(wi.leave_date
							? cskh.formatDateOnly(wi.leave_date) +
								(wi.leave_reason ? ' (' + wi.leave_reason + ')' : '')
							: '—'),
				}),
			]),
		])

		// Panel 3: Confirmed actual workdays & strict "> 7 days" (>= 8 workdays) milestone
		const milestoneBadge = over7Achieved
			? cskh.el('span', {
					class: cskh.stateBadge('completed_7_days'),
					text: '✓ ' + cskh.t('Achieved over 7 days (>= 8 days)'),
				})
			: confirmedDays === 7
				? cskh.el('span', {
						class: cskh.stateBadge('due_today'),
						text: '⚠ ' + cskh.t("7 days confirmed — NOT achieved '> 7 days' yet (requires >= 8 days)"),
					})
				: cskh.el('span', {
						class: cskh.stateBadge('not_connected'),
						text: cskh.t('Not achieved yet (requires >= 8 confirmed workdays)'),
					})

		const confirmedBox = cskh.el('div', { class: 'cskh-panel' }, [
			cskh.el(
				'div',
				{ class: 'cskh-actions', style: 'justify-content: space-between; align-items: center;' },
				[
					cskh.el('strong', {
						text: '3. ' + cskh.t("Confirmed workdays & '> 7 days' milestone"),
					}),
					milestoneBadge,
				]
			),
			cskh.el('div', { class: 'cskh-muted', style: 'margin-top: 6px; font-size: 13px;' }, [
				cskh.el('div', {
					style: 'font-weight: 600; color: var(--cskh-text);',
					text:
						'• ' +
						cskh.t('Confirmed actual workdays') +
						': ' +
						confirmedDays +
						' ' +
						cskh.t('workdays') +
						' (yêu cầu ≥ 8 ngày thực tế để đạt mốc Trên 7 ngày)' +
						(wi.workday_check_date
							? ' — ' +
								cskh.t('Workday check date') +
								': ' +
								cskh.formatDateOnly(wi.workday_check_date)
							: ''),
				}),
				cskh.el('div', {
					text:
						'• ' +
						cskh.t('Calendar days since start (reference only)') +
						': ' +
						(wi.calendar_days_since_start !== null && wi.calendar_days_since_start !== undefined
							? wi.calendar_days_since_start + ' ngày theo lịch (không tự cộng ngày công thực tế)'
							: '—'),
				}),
				cskh.el('div', {
					text:
						'• ' +
						cskh.t('Confirmation source / Confirmer') +
						': ' +
						(wi.confirmation_source_label || wi.confirmation_source || '—') +
						(wi.evidence_note
							? ' · ' + cskh.t('Confirmation evidence / Note') + ': ' + wi.evidence_note
							: ''),
				}),
				wi.milestone_hint
					? cskh.el('div', {
							style: 'margin-top: 4px; font-style: italic;',
							text: wi.milestone_hint,
						})
					: null,
			]),
		])

		host.appendChild(
			cskh.el('div', { class: 'cskh-grid' }, [expectedBox, actualBox, confirmedBox])
		)
	}

	function renderCyclesAndTransfers() {
		const card = document.getElementById('wi-cycles-card')
		const cyclesBody = document.getElementById('wi-cycles-body')
		const transfersBody = document.getElementById('wi-transfers-body')
		if (!card || !cyclesBody || !transfersBody) return
		cskh.clear(cyclesBody)
		cskh.clear(transfersBody)
		if (!currentProfile) {
			card.hidden = true
			return
		}
		card.hidden = false

		const cycles = currentProfile.cycle_history || []
		cyclesBody.appendChild(cskh.el('h3', { style: 'margin: 0 0 8px;', text: cskh.t('Care cycle history') }))
		if (!cycles.length) {
			cyclesBody.appendChild(cskh.el('div', { class: 'cskh-alert is-empty', text: cskh.t('No data') }))
		} else {
			const tbody = cskh.el('tbody')
			cycles.forEach(function (cyc) {
				const isCurrent = currentWi && cyc.work_item === currentWi.work_item
				const cOver7 = Boolean(cyc.over_7_days_achieved && Number(cyc.confirmed_workdays || 0) >= 8)
				const actionCell = isCurrent
					? cskh.el('span', { class: cskh.stateBadge('connected'), text: cskh.t('Current care cycle') })
					: cskh.el('a', {
							class: 'cskh-btn is-small',
							href: '/cskh/work-item?id=' + encodeURIComponent(cyc.work_item),
							text: cskh.t('Open care workspace'),
						})
				tbody.appendChild(
					cskh.el('tr', {}, [
						cskh.el('td', {
							class: 'cskh-mono',
							text: cskh.t('Cycle #') + (cyc.cycle_number || 1) + ' (' + cyc.work_item + ')',
						}),
						cskh.el('td', { text: cyc.worker_stage_label || cskh.workerStageLabel(cyc.worker_stage) }),
						cskh.el('td', { text: (cyc.cycle_source || '—') + (cyc.referrer ? ' · CTV: ' + cyc.referrer : '') }),
						cskh.el('td', {
							text:
								[cyc.target_factory, cyc.target_industrial_zone].filter(Boolean).join(' · ') ||
								cyc.campaign_title ||
								'—',
						}),
						cskh.el('td', { text: cyc.assigned_to || cyc.owner_at_close || '—' }),
						cskh.el('td', {
							text: cyc.actual_start_date ? cskh.formatDateOnly(cyc.actual_start_date) : '—',
						}),
						cskh.el('td', {
							text:
								Number(cyc.confirmed_workdays || 0) +
								' ' +
								cskh.t('workdays') +
								(cOver7
									? ' (✓ ' + cskh.t('Achieved > 7 days (>= 8 days)') + ')'
									: Number(cyc.confirmed_workdays || 0) === 7
										? ' (7 ngày — Chưa đạt > 7 ngày)'
										: ''),
						}),
						cskh.el('td', {}, [actionCell]),
					])
				)
			})
			cyclesBody.appendChild(
				cskh.el('div', { class: 'cskh-table-scroll' }, [
					cskh.el('table', { class: 'cskh-table' }, [
						cskh.el('thead', {}, [
							cskh.el('tr', {}, [
								cskh.el('th', { text: cskh.t('Care cycle') }),
								cskh.el('th', { text: cskh.t('Care status') }),
								cskh.el('th', { text: cskh.t('Cycle source') }),
								cskh.el('th', { text: cskh.t('Receiving company / Factory') }),
								cskh.el('th', { text: cskh.t('Current owner') }),
								cskh.el('th', { text: cskh.t('Actual start date') }),
								cskh.el('th', { text: cskh.t('Confirmed actual workdays') }),
								cskh.el('th', { text: cskh.t('Actions') }),
							]),
						]),
						tbody,
					]),
				])
			)
		}

		const transfers = currentProfile.transfer_history || []
		transfersBody.appendChild(
			cskh.el('h3', { style: 'margin: 12px 0 8px;', text: cskh.t('Transfer & assignment history') })
		)
		if (!transfers.length) {
			transfersBody.appendChild(
				cskh.el('div', { class: 'cskh-alert is-empty', text: cskh.t('No data') })
			)
		} else {
			const tBody = cskh.el('tbody')
			transfers.forEach(function (tr) {
				tBody.appendChild(
					cskh.el('tr', {}, [
						cskh.el('td', { text: cskh.formatDate(tr.event_at) }),
						cskh.el('td', { text: cskh.t('Cycle #') + (tr.cycle_number || 1) }),
						cskh.el('td', { text: tr.action || '—' }),
						cskh.el('td', { text: tr.from_user || '—' }),
						cskh.el('td', { text: tr.to_user || '—' }),
						cskh.el('td', { text: tr.actor || '—' }),
						cskh.el('td', { text: tr.reason || '—' }),
					])
				)
			})
			transfersBody.appendChild(
				cskh.el('div', { class: 'cskh-table-scroll' }, [
					cskh.el('table', { class: 'cskh-table' }, [
						cskh.el('thead', {}, [
							cskh.el('tr', {}, [
								cskh.el('th', { text: cskh.t('Event at') }),
								cskh.el('th', { text: cskh.t('Care cycle') }),
								cskh.el('th', { text: cskh.t('Action') }),
								cskh.el('th', { text: cskh.t('From owner') }),
								cskh.el('th', { text: cskh.t('To owner') }),
								cskh.el('th', { text: cskh.t('Actor') }),
								cskh.el('th', { text: cskh.t('Reason') }),
							]),
						]),
						tBody,
					]),
				])
			)
		}
	}

	function openKcnProgressDrawer() {
		if (!currentWi) return
		const wi = currentWi
		const card = document.getElementById('wi-action-drawer')
		const body = document.getElementById('wi-action-drawer-body')
		cskh.clear(body)
		card.hidden = false

		const alertBox = cskh.el('div', { 'aria-live': 'polite' })
		const todayIso = cskh.dateKeyInTz(cskh.serverNow())

		// Shared fields
		const facInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			value: wi.target_factory || '',
			placeholder: cskh.t('Receiving company / Factory'),
		})
		const izInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			value: wi.target_industrial_zone || '',
			placeholder: cskh.t('Industrial zone'),
		})
		const posInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			value: wi.target_position || '',
			placeholder: 'Vị trí / Ca làm việc',
		})
		const refInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			value: wi.referrer || '',
			placeholder: cskh.t('Collaborator / Referrer (CTV)'),
		})

		// Tab 1: Interview (Expected vs Actual)
		const ivDateInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'date',
			value: wi.interview_date || todayIso,
		})
		const ivLocInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			value: wi.interview_location || '',
			placeholder: cskh.t('Interview location / mode'),
		})
		const ivStatusSelect = cskh.el('select', { class: 'cskh-select' }, [
			cskh.el('option', { value: 'passed', text: cskh.t('Interview passed') }),
			cskh.el('option', { value: 'failed', text: cskh.t('Interview failed') }),
			cskh.el('option', { value: 'no_show', text: cskh.t('Interview no-show') }),
			cskh.el('option', { value: 'cancelled', text: cskh.t('Interview cancelled') }),
			cskh.el('option', { value: 'skipped', text: cskh.t('Interview skipped (direct join)') }),
		])
		const ivNoteInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			placeholder: 'Ghi chú lịch phỏng vấn / Lý do dời lịch hoặc bỏ qua...',
		})

		// Tab 2: Joining appointment (Expected) vs Actual Start Date
		const joinExpDateInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'date',
			value: wi.expected_join_date || todayIso,
		})
		const joinStatusSelect = cskh.el('select', { class: 'cskh-select' }, [
			cskh.el('option', { value: 'pending', text: cskh.t('Joining pending') }),
			cskh.el('option', { value: 'no_show', text: cskh.t('Joining no-show') }),
			cskh.el('option', { value: 'rescheduled', text: cskh.t('Reschedule') }),
			cskh.el('option', { value: 'cancelled', text: cskh.t('Joining cancelled') }),
		])
		const actualStartInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'date',
			max: todayIso,
			value: wi.actual_start_date || todayIso,
		})
		const joinNoteInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			placeholder: 'Điểm tập kết / Ghi chú nhận việc...',
		})

		// Tab 3: Confirm Actual Workdays (Strict > 7 days = >= 8 confirmed actual workdays)
		const checkDateInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'date',
			max: todayIso,
			value: wi.workday_check_date || todayIso,
		})
		const confirmedDaysInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'number',
			min: '0',
			max: '365',
			value: String(wi.confirmed_workdays !== undefined ? wi.confirmed_workdays : 0),
		})
		const sourceSelect = cskh.el('select', { class: 'cskh-select' }, [
			cskh.el('option', { value: 'worker', text: cskh.t('Worker confirmed') }),
			cskh.el('option', { value: 'coordinator', text: cskh.t('Site coordinator') }),
			cskh.el('option', { value: 'factory_hr', text: cskh.t('Receiving company HR') }),
			cskh.el('option', { value: 'attendance_sheet', text: cskh.t('Attendance sheet') }),
			cskh.el('option', { value: 'other', text: cskh.t('Other verification source') }),
		])
		if (wi.confirmation_source) sourceSelect.value = wi.confirmation_source
		const evidenceInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			value: wi.evidence_note || '',
			placeholder: cskh.t('Confirmation evidence / Note') + ' (bắt buộc khi xác nhận ≥ 8 ngày)',
		})
		const decreaseReasonInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			placeholder: cskh.t('Decrease adjustment reason') + ' (nếu giảm số ngày so với lần trước)',
		})

		// Tab 4: Resignation / Re-care cycle
		const leaveDateInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'date',
			max: todayIso,
			value: wi.leave_date || todayIso,
		})
		const leaveReasonInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			value: wi.leave_reason || '',
			placeholder: cskh.t('Leave / resignation reason'),
		})
		const recareDateInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'date',
			value: wi.recare_eligible_date || '',
		})
		const recareSourceInput = cskh.el('input', {
			class: 'cskh-input',
			id: 'wi-recare-cycle-source',
			type: 'text',
			list: 'wi-recare-sources-datalist',
			value: 'Chăm sóc lại',
			placeholder: cskh.t('Cycle source'),
		})
		const recareSourcesList = cskh.el('datalist', { id: 'wi-recare-sources-datalist' })
		if (window.cskhP2Api && cskhP2Api.loadSourceCatalogSafe) {
			cskhP2Api.loadSourceCatalogSafe().then(function (cat) {
				cskh.clear(recareSourcesList)
				;((cat && cat.items) || []).forEach(function (src) {
					if (!src || !src.source_name) return
					recareSourcesList.appendChild(cskh.el('option', { value: src.source_name }))
				})
			})
		}

		async function fireLifecycle(actionType, extraPayload) {
			cskh.clear(alertBox)
			try {
				const payload = Object.assign(
					{
						work_item: wi.work_item_id || wi.work_item,
						action_type: actionType,
						target_factory: facInput.value.trim() || null,
						target_industrial_zone: izInput.value.trim() || null,
						target_position: posInput.value.trim() || null,
						referrer: refInput.value.trim() || null,
						idempotency_key: 'ui-lc-' + actionType + '-' + cskh.uuid(),
					},
					extraPayload || {}
				)
				const res = await cskhP2Api.executeLifecycleAction(payload)
				if (res && res.over_7_days_achieved) {
					cskh.toast(
						'success',
						cskh.t('Achieved over 7 days (>= 8 days)') +
							' — ' +
							(res.confirmed_workdays || 8) +
							' ' +
							cskh.t('workdays')
					)
				} else if (actionType === 'confirm_workdays' && Number(res && res.confirmed_workdays) === 7) {
					cskh.toast(
						'info',
						cskh.t("7 days confirmed — NOT achieved '> 7 days' yet (requires >= 8 days)")
					)
				} else if (res && res.status === 'reopened_new_cycle') {
					cskh.toast('success', 'Đã mở đợt chăm sóc mới #' + res.cycle_number + ' (0 ngày công cộng dồn).')
					if (res.work_item && res.work_item !== (wi.work_item_id || wi.work_item)) {
						window.location.href = '/cskh/work-item?id=' + encodeURIComponent(res.work_item)
						return
					}
				} else {
					cskh.toast('success', cskh.t('Worker KCN milestone updated.'))
				}
				closeDrawer()
				await loadAll()
			} catch (err) {
				cskh.renderError(alertBox, err)
			}
		}

		body.appendChild(
			cskh.el('div', { class: 'cskh-panel' }, [
				cskh.el('h3', {
					style: 'margin-top: 0;',
					text: cskh.t('Update KCN progress') + ' — ' + (wi.display_name || wi.lead),
				}),
				cskh.el('div', { class: 'cskh-banner-notice', style: 'margin-bottom: 10px;' }, [
					cskh.el('span', {
						text: cskh.t('Lifecycle actions do not artificially increment contact attempt counts.'),
					}),
				]),
				alertBox,
				cskh.el('div', { class: 'cskh-form-grid', style: 'margin-bottom: 12px;' }, [
					cskh.el('label', { class: 'cskh-field' }, [
						cskh.el('span', { text: cskh.t('Receiving company / Factory') }),
						facInput,
					]),
					cskh.el('label', { class: 'cskh-field' }, [
						cskh.el('span', { text: cskh.t('Industrial zone') }),
						izInput,
					]),
					cskh.el('label', { class: 'cskh-field' }, [
						cskh.el('span', { text: 'Vị trí / Ca làm việc' }),
						posInput,
					]),
					cskh.el('label', { class: 'cskh-field' }, [
						cskh.el('span', { text: cskh.t('Collaborator / Referrer (CTV)') }),
						refInput,
					]),
				]),

				// Section A: Interview (Expected vs Actual)
				cskh.el('div', { class: 'cskh-panel', style: 'margin-bottom: 10px;' }, [
					cskh.el('strong', {
						text: 'A. ' + cskh.t('Schedule / update interview') + ' & ' + cskh.t('Record actual interview result'),
					}),
					cskh.el('div', { class: 'cskh-form-grid', style: 'margin-top: 8px;' }, [
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Expected interview date') + ' / ' + cskh.t('Actual interview date') }),
							ivDateInput,
						]),
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Interview location / mode') }),
							ivLocInput,
						]),
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Interview status') }),
							ivStatusSelect,
						]),
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Contact note') }),
							ivNoteInput,
						]),
					]),
					cskh.el('div', { class: 'cskh-actions', style: 'margin-top: 8px;' }, [
						cskh.el('button', {
							type: 'button',
							class: 'cskh-btn is-primary is-small',
							text: cskh.t('Schedule / update interview'),
							onclick: function () {
								fireLifecycle('schedule_interview', {
									interview_date: ivDateInput.value,
									interview_location: ivLocInput.value.trim(),
									reschedule_reason: ivNoteInput.value.trim(),
									note: ivNoteInput.value.trim(),
								})
							},
						}),
						cskh.el('button', {
							type: 'button',
							class: 'cskh-btn is-success is-small',
							text: cskh.t('Record actual interview result'),
							onclick: function () {
								fireLifecycle('record_interview_result', {
									actual_interview_date: ivDateInput.value,
									interview_status: ivStatusSelect.value,
									skip_interview_reason: ivNoteInput.value.trim(),
									note: ivNoteInput.value.trim(),
								})
							},
						}),
					]),
				]),

				// Section B: Expected Joining Appointment vs Actual Start Date
				cskh.el('div', { class: 'cskh-panel', style: 'margin-bottom: 10px;' }, [
					cskh.el('strong', {
						text: 'B. ' + cskh.t('Schedule joining appointment') + ' vs. ' + cskh.t('Record actual start date'),
					}),
					cskh.el('div', { class: 'cskh-form-grid', style: 'margin-top: 8px;' }, [
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Expected joining date') + ' (Dự kiến)' }),
							joinExpDateInput,
						]),
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Joining appointment status') }),
							joinStatusSelect,
						]),
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Actual start date') + ' (Thực tế ≤ hôm nay)' }),
							actualStartInput,
						]),
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Contact note') }),
							joinNoteInput,
						]),
					]),
					cskh.el('div', { class: 'cskh-actions', style: 'margin-top: 8px;' }, [
						cskh.el('button', {
							type: 'button',
							class: 'cskh-btn is-primary is-small',
							text: cskh.t('Schedule joining appointment'),
							onclick: function () {
								fireLifecycle('schedule_joining', {
									expected_join_date: joinExpDateInput.value,
									joining_status: joinStatusSelect.value,
									note: joinNoteInput.value.trim(),
								})
							},
						}),
						cskh.el('button', {
							type: 'button',
							class: 'cskh-btn is-success is-small',
							text: cskh.t('Record actual start date'),
							onclick: function () {
								fireLifecycle('record_actual_start', {
									actual_start_date: actualStartInput.value,
									note: joinNoteInput.value.trim(),
								})
							},
						}),
					]),
				]),

				// Section C: Confirm Actual Workdays (Strict > 7 days = >= 8 workdays)
				cskh.el('div', { class: 'cskh-panel', style: 'margin-bottom: 10px;' }, [
					cskh.el('strong', {
						text:
							'C. ' +
							cskh.t('Confirm workdays completed') +
							' — ' +
							cskh.t('Over 7 days milestone (requires >= 8 actual workdays)'),
					}),
					cskh.el('div', { class: 'cskh-form-grid', style: 'margin-top: 8px;' }, [
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Workday check date') + ' *' }),
							checkDateInput,
						]),
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Confirmed actual workdays') + ' (7 = chưa đạt, ≥ 8 = đạt) *' }),
							confirmedDaysInput,
						]),
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Confirmation source / Confirmer') + ' *' }),
							sourceSelect,
						]),
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Confirmation evidence / Note') + ' *' }),
							evidenceInput,
						]),
					]),
					cskh.el('label', { class: 'cskh-field', style: 'margin-top: 6px;' }, [
						cskh.el('span', { text: cskh.t('Decrease adjustment reason') }),
						decreaseReasonInput,
					]),
					cskh.el('div', { class: 'cskh-actions', style: 'margin-top: 8px;' }, [
						cskh.el('button', {
							type: 'button',
							class: 'cskh-btn is-success is-small',
							text: cskh.t('Confirm workdays completed'),
							onclick: function () {
								fireLifecycle('confirm_workdays', {
									check_date: checkDateInput.value,
									confirmed_workdays: Number(confirmedDaysInput.value || 0),
									confirmation_source: sourceSelect.value,
									evidence_note: evidenceInput.value.trim(),
									decrease_reason: decreaseReasonInput.value.trim(),
								})
							},
						}),
					]),
				]),

				// Section D: Resignation or Open Re-care Cycle / Switch Company
				cskh.el('div', { class: 'cskh-panel' }, [
					cskh.el('strong', {
						text: 'D. ' + cskh.t('Record resignation / dropout') + ' / ' + cskh.t('Open re-care cycle / Switch company'),
					}),
					cskh.el('div', { class: 'cskh-form-grid', style: 'margin-top: 8px;' }, [
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Actual leave date') }),
							leaveDateInput,
						]),
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Leave / resignation reason') }),
							leaveReasonInput,
						]),
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Re-care eligible date') }),
							recareDateInput,
						]),
						cskh.el('label', { class: 'cskh-field' }, [
							cskh.el('span', { text: cskh.t('Cycle source') + ' (đợt mới)' }),
							recareSourceInput,
							recareSourcesList,
						]),
					]),
					cskh.el('div', { class: 'cskh-actions', style: 'margin-top: 8px;' }, [
						cskh.el('button', {
							type: 'button',
							class: 'cskh-btn is-danger is-small',
							text: cskh.t('Record resignation / dropout'),
							onclick: function () {
								fireLifecycle('record_resignation', {
									leave_date: leaveDateInput.value,
									leave_reason: leaveReasonInput.value.trim(),
									recare_eligible_date: recareDateInput.value || null,
								})
							},
						}),
						cskh.el('button', {
							type: 'button',
							class: 'cskh-btn is-primary is-small',
							text: cskh.t('Open re-care cycle'),
							onclick: function () {
								const srcVal = recareSourceInput.value.trim() || 'Chăm sóc lại'
								fireLifecycle('reopen_new_cycle', {
									cycle_source: srcVal,
									source_detail: srcVal,
									lead_source: srcVal,
									note: leaveReasonInput.value.trim() || 'Mở đợt chăm sóc lại',
								})
							},
						}),
						cskh.el('button', {
							type: 'button',
							class: 'cskh-btn is-small',
							text: cskh.t('Switch receiving unit'),
							onclick: function () {
								const srcVal = recareSourceInput.value.trim() || 'Đổi đơn vị tiếp nhận'
								fireLifecycle('switch_factory_new_cycle', {
									cycle_source: srcVal,
									source_detail: srcVal,
									lead_source: srcVal,
									note:
										leaveReasonInput.value.trim() ||
										'Đổi đơn vị tiếp nhận' +
											(facInput.value.trim() ? ' sang ' + facInput.value.trim() : ''),
								})
							},
						}),
						cskh.el('button', {
							type: 'button',
							class: 'cskh-btn is-small',
							text: cskh.t('Cancel'),
							onclick: closeDrawer,
						}),
					]),
				]),

				// Section E: Manager / Admin "> 7 Days" Milestone Correction with Reason (CSKH Milestone Event & Audit Event)
				(currentProfile &&
					currentProfile.capabilities &&
					currentProfile.capabilities.can_adjust_milestone) ||
				(cskh.capabilities() && (cskh.capabilities().leader || cskh.capabilities().admin))
					? (function () {
							const msActionSelect = cskh.el(
								'select',
								{ class: 'cskh-select', id: 'wi-ms-adjust-action' },
								[
									cskh.el('option', {
										value: 'void',
										text: 'Hủy hiệu lực mốc Trên 7 ngày (void)',
									}),
									cskh.el('option', {
										value: 'update_achieved_date',
										text: 'Đính chính ngày thực tế đạt mốc >= 8 ngày (update_achieved_date)',
									}),
									cskh.el('option', {
										value: 'reinstate',
										text: 'Khôi phục hiệu lực mốc Trên 7 ngày (reinstate)',
									}),
								]
							)
							const msDateInput = cskh.el('input', {
								class: 'cskh-input',
								id: 'wi-ms-adjust-date',
								type: 'date',
								value:
									(wi.over_7d_achieved_at ? String(wi.over_7d_achieved_at).slice(0, 10) : '') ||
									todayIso,
							})
							const msReasonInput = cskh.el('input', {
								class: 'cskh-input',
								id: 'wi-ms-adjust-reason',
								type: 'text',
								placeholder: 'Nhập lý do đính chính mốc Trên 7 ngày (bắt buộc lưu kiểm toán)...',
							})
							return cskh.el(
								'div',
								{ class: 'cskh-panel', id: 'wi-milestone-adjust-panel', style: 'margin-top: 10px;' },
								[
									cskh.el('strong', {
										text: 'E. Đính chính mốc Trên 7 ngày (Dành cho Quản lý / Quản trị viên — Có lý do kiểm toán)',
									}),
									cskh.el('p', {
										class: 'cskh-muted',
										style: 'margin: 4px 0 8px; font-size: 12px;',
										text:
											'Mã sự kiện mốc hiện tại: ' +
											(wi.milestone_event_id || 'Chưa phát sinh mốc >= 8 ngày') +
											(wi.milestone_voided ? ' [ĐÃ HỦY HIỆU LỰC]' : wi.over_7_days_achieved ? ' [ĐANG HIỆU LỰC]' : ''),
									}),
									cskh.el('div', { class: 'cskh-form-grid' }, [
										cskh.el('label', { class: 'cskh-field' }, [
											cskh.el('span', { text: 'Thao tác đính chính *' }),
											msActionSelect,
										]),
										cskh.el('label', { class: 'cskh-field' }, [
											cskh.el('span', { text: 'Ngày thực tế đạt mốc (nếu cập nhật ngày)' }),
											msDateInput,
										]),
										cskh.el('label', { class: 'cskh-field' }, [
											cskh.el('span', { text: 'Lý do đính chính mốc (bắt buộc) *' }),
											msReasonInput,
										]),
									]),
									cskh.el('div', { class: 'cskh-actions', style: 'margin-top: 8px;' }, [
										cskh.el('button', {
											type: 'button',
											class: 'cskh-btn is-warning is-small',
											id: 'wi-ms-adjust-submit',
											text: 'Xác nhận đính chính mốc Trên 7 ngày',
											onclick: function () {
												fireLifecycle('adjust_milestone', {
													milestone_event_id: wi.milestone_event_id || null,
													milestone_action: msActionSelect.value,
													new_achieved_date: msDateInput.value || null,
													note: msReasonInput.value.trim(),
												})
											},
										}),
									]),
								]
							)
						})()
					: null,
			])
		)
		card.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
	}

	function openAttemptDrawer(completeCallback) {
		if (!currentWi) return
		const card = document.getElementById('wi-action-drawer')
		const body = document.getElementById('wi-action-drawer-body')
		card.hidden = false
		cskhAttemptForm.mount(body, {
			workItem: currentWi,
			outcomes: currentOutcomes,
			callLogs: currentTimeline.call_logs || [],
			completeOpenFollowup: !!completeCallback,
			callbackTaskId: completeCallback ? currentWi.open_callback_task_id : '',
			onCancel: closeDrawer,
			onSaved: async function () {
				closeDrawer()
				await loadAll()
			},
			onReloadWorkItem: async function () {
				await loadAll()
				return currentWi
			},
			onReloadPolicy: async function () {
				await loadAll()
				return { outcomes: currentOutcomes, workItem: currentWi }
			},
		})
		card.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
	}

	function openScheduleDrawer() {
		if (!currentWi) return
		const wi = currentWi
		const isReschedule = Boolean(wi.open_callback_task_id)
		const card = document.getElementById('wi-action-drawer')
		const body = document.getElementById('wi-action-drawer-body')
		cskh.clear(body)
		card.hidden = false

		let reqKey = 'ui-fu-sched-' + cskh.uuid()
		let inFlight = false
		const bumpKey = function () {
			if (!inFlight) reqKey = 'ui-fu-sched-' + cskh.uuid()
		}

		const alertBox = cskh.el('div', { 'aria-live': 'polite' })
		const defaultDue = wi.next_action_due
			? cskh.toDatetimeLocalValue(wi.next_action_due)
			: cskh.toDatetimeLocalValue(new Date(cskh.serverNow().getTime() + 24 * 3600 * 1000))

		const dueInput = cskh.el('input', {
			class: 'cskh-input',
			id: 'wi-fu-due-at',
			type: 'datetime-local',
			value: defaultDue,
		})
		const titleInput = cskh.el('input', {
			class: 'cskh-input',
			id: 'wi-fu-title',
			type: 'text',
			value: (wi.open_callback && wi.open_callback.title) || '',
			placeholder: cskh.t('Callback title / note'),
		})
		const reasonInput = cskh.el('input', {
			class: 'cskh-input',
			id: 'wi-fu-reason',
			type: 'text',
			placeholder: cskh.t('Reschedule reason'),
		})
		const noteInput = cskh.el('textarea', {
			class: 'cskh-textarea',
			id: 'wi-fu-note',
			placeholder: cskh.t('Callback title / note'),
		})
		if (wi.open_callback && wi.open_callback.description) {
			noteInput.value = wi.open_callback.description
		}

		;[dueInput, titleInput, reasonInput, noteInput].forEach(function (el) {
			el.addEventListener('input', bumpKey)
			el.addEventListener('change', bumpKey)
		})

		const saveBtn = cskh.el('button', {
			class: 'cskh-btn is-primary',
			id: 'wi-fu-submit',
			type: 'button',
			text: cskh.t('Save callback'),
		})

		async function submitSchedule() {
			if (inFlight) return
			cskh.clear(alertBox)
			const dueLocal = dueInput.value
			const reason = reasonInput.value.trim()
			if (!dueLocal) {
				cskh.alert(
					alertBox,
					'warning',
					cskh.t('A follow-up callback time is required for the selected outcome.')
				)
				return
			}
			if (isReschedule && !reason) {
				cskh.alert(
					alertBox,
					'warning',
					cskh.t('Please enter a reason to cancel or reschedule the callback.'),
					'[NOTE_REQUIRED]'
				)
				return
			}
			inFlight = true
			saveBtn.disabled = true
			try {
				await cskhP2Api.scheduleFollowup({
					work_item: wi.work_item_id,
					due_at: cskh.datetimeLocalToServer(dueLocal),
					title:
						titleInput.value.trim() ||
						cskh.t('Callbacks schedule') + (wi.display_name ? ' — ' + wi.display_name : ''),
					note: noteInput.value.trim(),
					reason: reason || null,
					expected_revision: wi.revision,
					idempotency_key: reqKey,
				})
				inFlight = false
				cskh.toast('success', cskh.t('Callback scheduled successfully.'))
				closeDrawer()
				await loadAll()
			} catch (err) {
				inFlight = false
				cskh.renderError(alertBox, err, {
					showBackLink: true,
					onSafeRetry: submitSchedule,
					onReloadWorkItem: async function () {
						await loadAll()
						openScheduleDrawer()
					},
				})
			} finally {
				saveBtn.disabled = false
			}
		}

		saveBtn.addEventListener('click', submitSchedule)

		body.appendChild(
			cskh.el('div', { class: 'cskh-panel' }, [
				cskh.el('h3', {
					style: 'margin-top: 0;',
					text: isReschedule ? cskh.t('Reschedule') : cskh.t('Schedule / update callback'),
				}),
				alertBox,
				cskh.el('div', { class: 'cskh-form-grid' }, [
					cskh.el('label', { class: 'cskh-field' }, [
						cskh.el('span', {
							text: cskh.t('Callback due at') + ' (' + cskh.effectiveTimeZone() + ') *',
						}),
						dueInput,
					]),
					cskh.el('label', { class: 'cskh-field' }, [
						cskh.el('span', { text: cskh.t('Callback title / note') }),
						titleInput,
					]),
					isReschedule
						? cskh.el('label', { class: 'cskh-field' }, [
								cskh.el('span', { text: cskh.t('Reschedule reason') + ' *' }),
								reasonInput,
							])
						: null,
				]),
				cskh.el('label', { class: 'cskh-field', style: 'margin-top: 8px;' }, [
					cskh.el('span', { text: cskh.t('Contact note') }),
					noteInput,
				]),
				cskh.el('div', { class: 'cskh-actions', style: 'margin-top: 12px;' }, [
					saveBtn,
					cskh.el('button', {
						class: 'cskh-btn',
						type: 'button',
						text: cskh.t('Cancel'),
						onclick: closeDrawer,
					}),
				]),
			])
		)
	}

	function openCancelCallbackDrawer() {
		if (!currentWi || !currentWi.open_callback_task_id) return
		const wi = currentWi
		const card = document.getElementById('wi-action-drawer')
		const body = document.getElementById('wi-action-drawer-body')
		cskh.clear(body)
		card.hidden = false

		let reqKey = 'ui-fu-cancel-' + cskh.uuid()
		let inFlight = false
		const alertBox = cskh.el('div', { 'aria-live': 'polite' })
		const reasonInput = cskh.el('textarea', {
			class: 'cskh-textarea',
			id: 'wi-cancel-cb-reason',
			placeholder: cskh.t('Cancel reason'),
		})
		reasonInput.addEventListener('input', function () {
			if (!inFlight) reqKey = 'ui-fu-cancel-' + cskh.uuid()
		})

		const submitBtn = cskh.el('button', {
			class: 'cskh-btn is-danger',
			id: 'wi-cancel-cb-submit',
			type: 'button',
			text: cskh.t('Close callback as canceled'),
		})

		async function submitCancel() {
			if (inFlight) return
			cskh.clear(alertBox)
			const reason = reasonInput.value.trim()
			if (!reason) {
				cskh.alert(
					alertBox,
					'warning',
					cskh.t('Please enter a reason to cancel or reschedule the callback.'),
					'[NOTE_REQUIRED]'
				)
				return
			}
			inFlight = true
			submitBtn.disabled = true
			try {
				await cskhP2Api.completeFollowup({
					work_item: wi.work_item_id,
					task_id: wi.open_callback_task_id,
					action: 'cancel',
					attempt_id: null,
					completion_reason: reason,
					expected_revision: wi.revision,
					idempotency_key: reqKey,
				})
				inFlight = false
				cskh.toast('info', cskh.t('Callback canceled with audit reason (not counted as connected).'))
				closeDrawer()
				await loadAll()
			} catch (err) {
				inFlight = false
				cskh.renderError(alertBox, err, {
					showBackLink: true,
					onSafeRetry: submitCancel,
					onReloadWorkItem: async function () {
						await loadAll()
						closeDrawer()
					},
				})
			} finally {
				submitBtn.disabled = false
			}
		}

		submitBtn.addEventListener('click', submitCancel)

		body.appendChild(
			cskh.el('div', { class: 'cskh-panel' }, [
				cskh.el('h3', { style: 'margin-top: 0;', text: cskh.t('Cancel callback') }),
				cskh.el('div', { class: 'cskh-banner-notice' }, [
					cskh.el('span', {
						text: cskh.t(
							'Task completion without a contact attempt never counts as connected or successful care.'
						),
					}),
				]),
				alertBox,
				cskh.el('label', { class: 'cskh-field' }, [
					cskh.el('span', { text: cskh.t('Cancel reason') + ' *' }),
					reasonInput,
				]),
				cskh.el('div', { class: 'cskh-actions', style: 'margin-top: 12px;' }, [
					submitBtn,
					cskh.el('button', {
						class: 'cskh-btn',
						type: 'button',
						text: cskh.t('Cancel'),
						onclick: closeDrawer,
					}),
				]),
			])
		)
	}

	function openCloseWorkItemDrawer() {
		if (!currentWi) return
		const wi = currentWi
		const card = document.getElementById('wi-action-drawer')
		const body = document.getElementById('wi-action-drawer-body')
		cskh.clear(body)
		card.hidden = false

		let reqKey = 'ui-wi-close-' + cskh.uuid()
		let inFlight = false
		const alertBox = cskh.el('div', { 'aria-live': 'polite' })
		const reasonInput = cskh.el('textarea', {
			class: 'cskh-textarea',
			id: 'wi-close-reason',
			placeholder: cskh.t('Completion reason'),
		})
		const invalidToggle = cskh.el('input', {
			type: 'checkbox',
			id: 'wi-close-invalid',
		})
		if (wi.attempt_count === 0) {
			invalidToggle.checked = true
		}
		;[reasonInput, invalidToggle].forEach(function (el) {
			el.addEventListener('input', function () {
				if (!inFlight) reqKey = 'ui-wi-close-' + cskh.uuid()
			})
			el.addEventListener('change', function () {
				if (!inFlight) reqKey = 'ui-wi-close-' + cskh.uuid()
			})
		})

		const submitBtn = cskh.el('button', {
			class: 'cskh-btn is-primary',
			id: 'wi-close-submit',
			type: 'button',
			text: cskh.t('Close work item'),
		})

		async function submitClose() {
			if (inFlight) return
			cskh.clear(alertBox)
			const reason = reasonInput.value.trim()
			if (!reason) {
				cskh.alert(
					alertBox,
					'warning',
					cskh.t('Please enter a completion reason to close this work item.'),
					'[NOTE_REQUIRED]'
				)
				return
			}
			inFlight = true
			submitBtn.disabled = true
			try {
				await cskhP2Api.closeWorkItem({
					work_item: wi.work_item_id,
					completion_reason: reason,
					close_category: invalidToggle.checked ? 'invalid_or_duplicate' : 'normal',
					expected_revision: wi.revision,
					idempotency_key: reqKey,
				})
				inFlight = false
				cskh.toast('success', cskh.t('Work item closed.'))
				closeDrawer()
				await loadAll()
			} catch (err) {
				inFlight = false
				cskh.renderError(alertBox, err, {
					showBackLink: true,
					onSafeRetry: submitClose,
					onReloadWorkItem: async function () {
						await loadAll()
					},
				})
			} finally {
				submitBtn.disabled = false
			}
		}

		submitBtn.addEventListener('click', submitClose)

		body.appendChild(
			cskh.el('div', { class: 'cskh-panel' }, [
				cskh.el('h3', { style: 'margin-top: 0;', text: cskh.t('Close work item') }),
				alertBox,
				cskh.el('label', { class: 'cskh-field' }, [
					cskh.el('span', { text: cskh.t('Completion reason') + ' *' }),
					reasonInput,
				]),
				cskh.el('label', { class: 'cskh-checkbox-row', style: 'margin-top: 8px;' }, [
					invalidToggle,
					cskh.el('span', { text: cskh.t('Wrong number') + ' / ' + cskh.t('Do not contact') }),
				]),
				cskh.el('div', { class: 'cskh-actions', style: 'margin-top: 12px;' }, [
					submitBtn,
					cskh.el('button', {
						class: 'cskh-btn',
						type: 'button',
						text: cskh.t('Cancel'),
						onclick: closeDrawer,
					}),
				]),
			])
		)
	}

	function openReopenWorkItemDrawer() {
		if (!currentWi) return
		const wi = currentWi
		const card = document.getElementById('wi-action-drawer')
		const body = document.getElementById('wi-action-drawer-body')
		cskh.clear(body)
		card.hidden = false

		let reqKey = 'ui-wi-reopen-' + cskh.uuid()
		let inFlight = false
		const alertBox = cskh.el('div', { 'aria-live': 'polite' })
		const targetInput = cskh.el('input', {
			class: 'cskh-input',
			id: 'wi-reopen-target',
			type: 'text',
			value: wi.assigned_to || cskh.currentUser(),
		})
		const reasonInput = cskh.el('textarea', {
			class: 'cskh-textarea',
			id: 'wi-reopen-reason',
			placeholder: cskh.t('Reopen reason'),
		})
		const overrideDncToggle = cskh.el('input', {
			type: 'checkbox',
			id: 'wi-reopen-override-dnc',
		})
		;[targetInput, reasonInput, overrideDncToggle].forEach(function (el) {
			el.addEventListener('input', function () {
				if (!inFlight) reqKey = 'ui-wi-reopen-' + cskh.uuid()
			})
			el.addEventListener('change', function () {
				if (!inFlight) reqKey = 'ui-wi-reopen-' + cskh.uuid()
			})
		})

		const submitBtn = cskh.el('button', {
			class: 'cskh-btn is-primary',
			id: 'wi-reopen-submit',
			type: 'button',
			text: cskh.t('Reopen work item'),
		})

		async function submitReopen() {
			if (inFlight) return
			cskh.clear(alertBox)
			const reason = reasonInput.value.trim()
			const targetUser = targetInput.value.trim()
			if (!reason) {
				cskh.alert(alertBox, 'warning', cskh.t('Please enter a reason.'), '[NOTE_REQUIRED]')
				return
			}
			inFlight = true
			submitBtn.disabled = true
			try {
				await cskhP2Api.reopenWorkItem({
					work_item: wi.work_item_id,
					target_user: targetUser || null,
					reason: reason,
					override_dnc: Boolean(caps.admin && overrideDncToggle.checked),
					expected_revision: wi.revision,
					idempotency_key: reqKey,
				})
				inFlight = false
				cskh.toast('success', cskh.t('Work item reopened.'))
				closeDrawer()
				await loadAll()
			} catch (err) {
				inFlight = false
				cskh.renderError(alertBox, err, {
					showBackLink: true,
					onSafeRetry: submitReopen,
					onReloadWorkItem: async function () {
						await loadAll()
					},
				})
			} finally {
				submitBtn.disabled = false
			}
		}

		submitBtn.addEventListener('click', submitReopen)

		body.appendChild(
			cskh.el('div', { class: 'cskh-panel' }, [
				cskh.el('h3', { style: 'margin-top: 0;', text: cskh.t('Reopen work item') }),
				alertBox,
				cskh.el('label', { class: 'cskh-field' }, [
					cskh.el('span', { text: cskh.t('New owner') }),
					targetInput,
				]),
				cskh.el('label', { class: 'cskh-field', style: 'margin-top: 8px;' }, [
					cskh.el('span', { text: cskh.t('Reopen reason') + ' *' }),
					reasonInput,
				]),
				caps.admin && wi.do_not_contact
					? cskh.el('label', { class: 'cskh-checkbox-row', style: 'margin-top: 8px;' }, [
							overrideDncToggle,
							cskh.el('span', { text: cskh.t('Do not contact') + ' (override)' }),
						])
					: null,
				cskh.el('div', { class: 'cskh-actions', style: 'margin-top: 12px;' }, [
					submitBtn,
					cskh.el('button', {
						class: 'cskh-btn',
						type: 'button',
						text: cskh.t('Cancel'),
						onclick: closeDrawer,
					}),
				]),
			])
		)
	}

	/* ------------------------------------------------------------------ */
	/* Unified Timeline & Append-Only Corrections                         */
	/* ------------------------------------------------------------------ */

	function unifiedTimelineItems() {
		const list = []
		if (timelineFilter === 'all' || timelineFilter === 'attempt') {
			;(currentTimeline.attempts || []).forEach(function (a) {
				list.push(a)
			})
		}
		if (timelineFilter === 'all' || timelineFilter === 'call_log') {
			;(currentTimeline.call_logs || []).forEach(function (c) {
				list.push(c)
			})
		}
		if (timelineFilter === 'all' || timelineFilter === 'task') {
			;(currentTimeline.tasks || []).forEach(function (t) {
				list.push(t)
			})
		}
		if (timelineFilter === 'all' || timelineFilter === 'note') {
			;(currentTimeline.notes || []).forEach(function (n) {
				list.push(n)
			})
		}
		if (timelineFilter === 'all') {
			;(currentTimeline.milestones || []).forEach(function (m) {
				list.push(m)
			})
		}
		list.sort(function (a, b) {
			const ta = a.occurred_at ? cskh.parseServerDate(a.occurred_at)?.getTime() || 0 : 0
			const tb = b.occurred_at ? cskh.parseServerDate(b.occurred_at)?.getTime() || 0 : 0
			return tb - ta
		})
		return list
	}

	function renderAttemptItem(att) {
		const wiCaps = (currentWi && currentWi.capabilities) || {}
		const badges = [
			cskh.el('span', {
				class: cskh.stateBadge('assigned'),
				text: cskh.t('Contact attempt (CSKH)'),
			}),
			cskh.el('span', {
				class: cskh.stateBadge(att.verification_status),
				text:
					att.verification_status === 'verified'
						? cskh.t('Verified')
						: cskh.t('Self-reported'),
			}),
		]
		if (att.is_void) {
			badges.push(
				cskh.el('span', {
					class: cskh.stateBadge('void'),
					text: cskh.t('Voided — excluded from counts'),
				})
			)
		} else {
			badges.push(
				cskh.el('span', {
					class: cskh.stateBadge(att.is_connected ? 'connected' : 'not_connected'),
					text: att.is_connected ? cskh.t('Connected') : cskh.t('Not connected'),
				})
			)
		}
		if (att.has_correction) {
			badges.push(
				cskh.el('span', {
					class: cskh.stateBadge('corrected'),
					text: cskh.t('Corrected'),
				})
			)
		}
		if (att.pending_correction_count > 0) {
			badges.push(
				cskh.el('span', {
					class: cskh.stateBadge('pending'),
					text: cskh.t('Pending correction review'),
				})
			)
		}

		const metaParts = [
			cskh.channelLabel(att.channel) +
				' → ' +
				cskh.outcomeLabel(att.outcome_code, att.outcome_label),
			cskh.t('Performed by') + ': ' + (att.performed_by_name || att.performed_by || '—'),
			cskh.t('Occurred at') + ': ' + cskh.formatDate(att.occurred_at),
			cskh.t('Recorded at') + ': ' + cskh.formatDate(att.recorded_at),
		]
		if (att.call_log_id) {
			metaParts.push(cskh.t('Call log (CRM)') + ': ' + att.call_log_id)
		}
		if (att.callback_task_id) {
			metaParts.push(cskh.t('Open callback') + ': ' + att.callback_task_id)
		}

		const bodyNodes = [
			cskh.el('div', { class: 'cskh-timeline-head' }, [
				cskh.el('div', { class: 'cskh-badge-stack' }, badges),
				cskh.el('span', { class: 'cskh-muted cskh-mono', text: '#' + att.attempt_id }),
			]),
			cskh.el('div', { class: 'cskh-muted', text: metaParts.join(' · ') }),
		]

		if (att.note) {
			bodyNodes.push(
				cskh.el('p', {
					style: 'margin: 6px 0 0; white-space: pre-wrap;',
					text: att.note,
				})
			)
		}

		if ((att.has_correction || att.is_void) && att.original_snapshot) {
			const orig = att.original_snapshot
			bodyNodes.push(
				cskh.el('div', { class: 'cskh-correction-box' }, [
					cskh.el('strong', { text: cskh.t('Original snapshot') + ': ' }),
					cskh.el('span', {
						text:
							cskh.channelLabel(orig.channel) +
							' · ' +
							cskh.outcomeLabel(orig.outcome_code, orig.outcome_label) +
							' · ' +
							cskh.formatDate(orig.occurred_at) +
							(orig.note ? ' — "' + orig.note + '"' : ''),
					}),
				])
			)
		}

		// Render existing corrections & review buttons (if `can_review_correction`)
		if (att.corrections && att.corrections.length) {
			const corrContainer = cskh.el('div', { class: 'cskh-correction-box' }, [
				cskh.el('strong', { text: cskh.t('Corrections and void history') }),
			])
			att.corrections.forEach(function (corr) {
				const corrStatusBadge = cskh.el('span', {
					class: cskh.stateBadge(
						corr.status === 'approved'
							? 'corrected'
							: corr.status === 'rejected'
								? 'rejected'
								: 'pending'
					),
					text:
						corr.status === 'approved'
							? cskh.t('Corrected')
							: corr.status === 'rejected'
								? cskh.t('Correction rejected')
								: cskh.t('Pending correction review'),
				})
				const corrActionLabel =
					corr.action === 'void'
						? cskh.t('Void attempt')
						: corr.action === 'restore'
							? cskh.t('Restore voided attempt')
							: cskh.t('Corrected')
				const summaryParts = [
					corrActionLabel,
					cskh.t('Requested by') + ': ' + (corr.requested_by || '—'),
					cskh.formatDate(corr.requested_at),
				]
				if (corr.proposed_outcome_code) {
					summaryParts.push(
						cskh.t('Proposed outcome') +
							': ' +
							cskh.outcomeLabel(corr.proposed_outcome_code, corr.proposed_outcome_label)
					)
				}
				if (corr.proposed_channel) {
					summaryParts.push(
						cskh.t('Proposed channel') + ': ' + cskh.channelLabel(corr.proposed_channel)
					)
				}
				if (corr.proposed_occurred_at) {
					summaryParts.push(
						cskh.t('Proposed timestamp') + ': ' + cskh.formatDate(corr.proposed_occurred_at)
					)
				}
				const corrNode = cskh.el(
					'div',
					{ style: 'margin-top: 8px; padding-top: 6px; border-top: 1px dashed #cbd5e1;' },
					[
						cskh.el('div', { class: 'cskh-badge-stack' }, [
							corrStatusBadge,
							cskh.el('span', { text: summaryParts.join(' · ') }),
						]),
						cskh.el('div', {
							style: 'margin-top: 4px;',
							text: cskh.t('Correction reason') + ': ' + (corr.reason || '—'),
						}),
						corr.reviewed_by
							? cskh.el('div', {
									class: 'cskh-muted',
									text:
										cskh.t('Reviewed by') +
										': ' +
										corr.reviewed_by +
										' (' +
										cskh.formatDate(corr.reviewed_at) +
										')' +
										(corr.review_note ? ' — ' + corr.review_note : ''),
								})
							: null,
					]
				)

				if (corr.status === 'pending' && wiCaps.can_review_correction) {
					corrNode.appendChild(renderReviewControls(corr))
				}
				corrContainer.appendChild(corrNode)
			})
			bodyNodes.push(corrContainer)
		}

		// Request correction / void control (NO direct Edit or Delete button!)
		const canStaffRequest =
			wiCaps.can_request_correction &&
			(caps.admin || caps.leader || att.performed_by === cskh.currentUser())
		if (canStaffRequest) {
			const formSlot = cskh.el('div')
			const reqBtn = cskh.el('button', {
				class: 'cskh-btn is-small',
				type: 'button',
				text: cskh.t('Request correction / void'),
				onclick: function () {
					if (formSlot.childNodes.length) {
						cskh.clear(formSlot)
					} else {
						mountCorrectionRequestForm(formSlot, att)
					}
				},
			})
			bodyNodes.push(cskh.el('div', { class: 'cskh-actions', style: 'margin-top: 8px;' }, [reqBtn]))
			bodyNodes.push(formSlot)
		}

		return cskh.el(
			'div',
			{ class: 'cskh-timeline-item ' + (att.is_void ? 'is-void' : 'is-attempt') },
			bodyNodes
		)
	}

	function mountCorrectionRequestForm(slot, att) {
		cskh.clear(slot)
		if (!currentWi) return
		const wi = currentWi
		const wiCaps = wi.capabilities || {}

		let reqKey = 'ui-corr-req-' + cskh.uuid()
		let inFlight = false
		const bump = function () {
			if (!inFlight) reqKey = 'ui-corr-req-' + cskh.uuid()
		}

		const alertBox = cskh.el('div', { 'aria-live': 'polite' })
		const typeOptions = [
			cskh.el('option', { value: 'change_outcome', text: cskh.t('Change outcome') }),
			cskh.el('option', { value: 'change_channel', text: cskh.t('Change channel') }),
			cskh.el('option', { value: 'change_timestamp', text: cskh.t('Change timestamp') }),
			cskh.el('option', { value: 'clarify', text: cskh.t('Add clarification') }),
			cskh.el('option', { value: 'void', text: cskh.t('Void attempt') }),
		]
		if (att.is_void && caps.admin) {
			typeOptions.unshift(
				cskh.el('option', { value: 'restore', text: cskh.t('Restore voided attempt') })
			)
		}
		const typeSelect = cskh.el('select', { class: 'cskh-select' }, typeOptions)

		const outcomeSelect = cskh.el('select', { class: 'cskh-select' })
		currentOutcomes
			.filter(function (o) {
				return o && o.enabled !== false
			})
			.forEach(function (o) {
				outcomeSelect.appendChild(
					cskh.el('option', {
						value: o.code,
						text: cskh.outcomeLabel(o.code, o.label),
					})
				)
			})
		if (att.outcome_code) outcomeSelect.value = att.outcome_code

		const channelSelect = cskh.el('select', { class: 'cskh-select' })
		;['phone_call', 'zalo', 'sms', 'facebook', 'other'].forEach(function (ch) {
			channelSelect.appendChild(cskh.el('option', { value: ch, text: cskh.channelLabel(ch) }))
		})
		if (att.channel) channelSelect.value = att.channel

		const tsInput = cskh.el('input', {
			class: 'cskh-input',
			type: 'datetime-local',
			value: cskh.toDatetimeLocalValue(att.occurred_at),
		})
		const clarifyInput = cskh.el('textarea', {
			class: 'cskh-textarea',
			value: att.note || '',
			placeholder: cskh.t('Clarification note'),
		})
		const reasonInput = cskh.el('textarea', {
			class: 'cskh-textarea',
			placeholder: cskh.t('Enter the reason for requesting this correction or void...'),
		})
		const autoApproveToggle = cskh.el('input', {
			type: 'checkbox',
			checked: !!wiCaps.can_review_correction,
		})

		const outWrap = cskh.el('label', { class: 'cskh-field' }, [
			cskh.el('span', { text: cskh.t('Proposed outcome') }),
			outcomeSelect,
		])
		const chWrap = cskh.el('label', { class: 'cskh-field', hidden: true }, [
			cskh.el('span', { text: cskh.t('Proposed channel') }),
			channelSelect,
		])
		const tsWrap = cskh.el('label', { class: 'cskh-field', hidden: true }, [
			cskh.el('span', { text: cskh.t('Proposed timestamp') }),
			tsInput,
		])
		const noteWrap = cskh.el('label', { class: 'cskh-field' }, [
			cskh.el('span', { text: cskh.t('Clarification note') }),
			clarifyInput,
		])

		function syncMode() {
			const mode = typeSelect.value
			outWrap.hidden = mode !== 'change_outcome'
			chWrap.hidden = mode !== 'change_channel'
			tsWrap.hidden = mode !== 'change_timestamp'
			noteWrap.hidden = mode === 'void' || mode === 'restore'
		}
		typeSelect.addEventListener('change', syncMode)
		;[typeSelect, outcomeSelect, channelSelect, tsInput, clarifyInput, reasonInput, autoApproveToggle].forEach(
			function (el) {
				el.addEventListener('input', bump)
				el.addEventListener('change', bump)
			}
		)

		const submitBtn = cskh.el('button', {
			class: 'cskh-btn is-primary is-small',
			type: 'button',
			text: cskh.t('Submit correction request'),
		})

		async function submitCorrection() {
			if (inFlight) return
			cskh.clear(alertBox)
			const reason = reasonInput.value.trim()
			if (!reason) {
				cskh.alert(
					alertBox,
					'warning',
					cskh.t('Please enter a reason for the correction request.'),
					'[NOTE_REQUIRED]'
				)
				return
			}
			const mode = typeSelect.value
			const action = mode === 'void' ? 'void' : mode === 'restore' ? 'restore' : 'correct'
			const correctedFields = {}
			if (mode === 'change_outcome') {
				correctedFields.outcome_code = outcomeSelect.value
				if (clarifyInput.value.trim()) correctedFields.note = clarifyInput.value.trim()
			} else if (mode === 'change_channel') {
				correctedFields.channel = channelSelect.value
				if (clarifyInput.value.trim()) correctedFields.note = clarifyInput.value.trim()
			} else if (mode === 'change_timestamp') {
				correctedFields.occurred_at = cskh.datetimeLocalToServer(tsInput.value)
				if (clarifyInput.value.trim()) correctedFields.note = clarifyInput.value.trim()
			} else if (mode === 'clarify') {
				correctedFields.note = clarifyInput.value.trim()
			}

			inFlight = true
			submitBtn.disabled = true
			try {
				await cskhP2Api.requestCorrection({
					attempt: att.attempt_id,
					action: action,
					corrected_fields: action === 'correct' ? correctedFields : null,
					reason: reason,
					auto_approve: Boolean(wiCaps.can_review_correction && autoApproveToggle.checked),
					expected_revision: wi.revision,
					idempotency_key: reqKey,
				})
				inFlight = false
				cskh.toast('success', cskh.t('Correction request submitted.'))
				await loadAll()
			} catch (err) {
				inFlight = false
				cskh.renderError(alertBox, err, {
					onSafeRetry: submitCorrection,
					onReloadWorkItem: loadAll,
				})
			} finally {
				submitBtn.disabled = false
			}
		}

		submitBtn.addEventListener('click', submitCorrection)
		syncMode()

		slot.appendChild(
			cskh.el('div', { class: 'cskh-panel', style: 'margin-top: 8px;' }, [
				alertBox,
				cskh.el('div', { class: 'cskh-form-grid' }, [
					cskh.el('label', { class: 'cskh-field' }, [
						cskh.el('span', { text: cskh.t('Correction type') }),
						typeSelect,
					]),
					outWrap,
					chWrap,
					tsWrap,
				]),
				noteWrap,
				cskh.el('label', { class: 'cskh-field', style: 'margin-top: 8px;' }, [
					cskh.el('span', { text: cskh.t('Correction reason') + ' *' }),
					reasonInput,
				]),
				wiCaps.can_review_correction
					? cskh.el('label', { class: 'cskh-checkbox-row', style: 'margin-top: 8px;' }, [
							autoApproveToggle,
							cskh.el('span', { text: cskh.t('Approve correction') }),
						])
					: null,
				cskh.el('div', { class: 'cskh-actions', style: 'margin-top: 10px;' }, [
					submitBtn,
					cskh.el('button', {
						class: 'cskh-btn is-small',
						type: 'button',
						text: cskh.t('Cancel'),
						onclick: function () {
							cskh.clear(slot)
						},
					}),
				]),
			])
		)
	}

	function renderReviewControls(corr) {
		const alertBox = cskh.el('div', { 'aria-live': 'polite' })
		const reviewNote = cskh.el('input', {
			class: 'cskh-input',
			type: 'text',
			placeholder: cskh.t('Review note'),
		})
		let reqKey = 'ui-corr-rev-' + cskh.uuid()
		let inFlight = false
		reviewNote.addEventListener('input', function () {
			if (!inFlight) reqKey = 'ui-corr-rev-' + cskh.uuid()
		})

		async function sendDecision(decision) {
			if (inFlight || !currentWi) return
			cskh.clear(alertBox)
			const noteVal = reviewNote.value.trim()
			if (decision === 'reject' && !noteVal) {
				cskh.alert(alertBox, 'warning', cskh.t('Please enter a review note.'))
				return
			}
			inFlight = true
			try {
				await cskhP2Api.reviewCorrection({
					correction_id: corr.correction_id,
					decision: decision,
					review_note: noteVal || cskh.t('Correction review saved.'),
					expected_revision: currentWi.revision,
					idempotency_key: reqKey,
				})
				inFlight = false
				cskh.toast('success', cskh.t('Correction review saved.'))
				await loadAll()
			} catch (err) {
				inFlight = false
				cskh.renderError(alertBox, err, {
					onReloadWorkItem: loadAll,
				})
			}
		}

		return cskh.el('div', { style: 'margin-top: 8px;' }, [
			alertBox,
			cskh.el('div', { class: 'cskh-actions' }, [
				reviewNote,
				cskh.el('button', {
					class: 'cskh-btn is-primary is-small',
					type: 'button',
					text: cskh.t('Approve correction'),
					onclick: function () {
						sendDecision('approve')
					},
				}),
				cskh.el('button', {
					class: 'cskh-btn is-danger is-small',
					type: 'button',
					text: cskh.t('Reject correction'),
					onclick: function () {
						sendDecision('reject')
					},
				}),
			]),
		])
	}

	function renderCallLogItem(cl) {
		const dirLabel =
			String(cl.direction || '').toLowerCase() === 'incoming'
				? cskh.t('Inbound')
				: String(cl.direction || '').toLowerCase() === 'outgoing'
					? cskh.t('Outbound')
					: cl.direction || '—'
		const linkBadge = cl.linked_attempt_id
			? cskh.el('span', {
					class: cskh.stateBadge('connected'),
					text: cskh.t('Linked to attempt') + ': #' + cl.linked_attempt_id,
				})
			: cskh.el('span', {
					class: cskh.stateBadge('not_connected'),
					text: cskh.t('Unlinked call log (not counted as attempt)'),
				})

		const rawStatus = String(cl.status || '').trim()
		const statusLabel =
			rawStatus === 'Completed'
				? cskh.t('Done')
				: rawStatus === 'No Answer'
					? cskh.t('No answer')
					: rawStatus === 'Busy'
						? cskh.t('Line busy')
						: rawStatus === 'Canceled'
							? cskh.t('Canceled')
							: rawStatus || '—'

		return cskh.el('div', { class: 'cskh-timeline-item is-call-log' }, [
			cskh.el('div', { class: 'cskh-timeline-head' }, [
				cskh.el('div', { class: 'cskh-badge-stack' }, [
					cskh.el('span', {
						class: cskh.stateBadge('in_progress'),
						text: cskh.t('Call log (CRM)'),
					}),
					linkBadge,
				]),
				cskh.el('span', { class: 'cskh-muted cskh-mono', text: cl.call_log_id }),
			]),
			cskh.el('div', {
				class: 'cskh-muted',
				text: [
					cskh.t('Call direction') + ': ' + dirLabel,
					cskh.t('Status') + ': ' + statusLabel,
					cl.duration !== undefined && cl.duration !== null
						? cskh.t('Duration (s)') + ': ' + cl.duration
						: null,
					cskh.formatDate(cl.occurred_at),
				]
					.filter(Boolean)
					.join(' · '),
			}),
			cl.note ? cskh.el('p', { style: 'margin: 6px 0 0;', text: cl.note }) : null,
		])
	}

	function renderTaskItem(task) {
		const dueKind = task.followup_state || cskh.classifyDueAt(task.due_at, task.status)
		return cskh.el('div', { class: 'cskh-timeline-item is-task' }, [
			cskh.el('div', { class: 'cskh-timeline-head' }, [
				cskh.el('div', { class: 'cskh-badge-stack' }, [
					cskh.el('span', {
						class: cskh.stateBadge('on_hold'),
						text: cskh.t('Callback / Task (CRM)'),
					}),
					cskh.el('span', {
						class: cskh.stateBadge(dueKind || 'open'),
						text: cskh.dueStateLabel(dueKind || 'open'),
					}),
					cskh.el('span', {
						class: cskh.stateBadge('not_connected'),
						text: cskh.t('Task — excluded from attempt count'),
					}),
				]),
				cskh.el('span', { class: 'cskh-muted cskh-mono', text: '#' + task.task_id }),
			]),
			cskh.el('div', {
				style: 'font-weight: 600; margin-top: 4px;',
				text: task.title || cskh.t('Callbacks schedule'),
			}),
			cskh.el('div', {
				class: 'cskh-muted',
				text: [
					cskh.t('Callback due at') + ': ' + cskh.formatDate(task.due_at),
					cskh.t('Current owner') + ': ' + (task.assigned_to || '—'),
					task.linked_attempt_id
						? cskh.t('Linked attempt') + ': #' + task.linked_attempt_id
						: null,
					task.close_reason ? cskh.t('Close / cancel reason') + ': ' + task.close_reason : null,
				]
					.filter(Boolean)
					.join(' · '),
			}),
			task.description
				? cskh.el('p', { style: 'margin: 6px 0 0;', text: task.description })
				: null,
		])
	}

	function renderNoteItem(note) {
		return cskh.el('div', { class: 'cskh-timeline-item is-note' }, [
			cskh.el('div', { class: 'cskh-timeline-head' }, [
				cskh.el('div', { class: 'cskh-badge-stack' }, [
					cskh.el('span', {
						class: cskh.stateBadge('queued'),
						text: cskh.t('Internal note (CRM)'),
					}),
					cskh.el('span', {
						class: cskh.stateBadge('not_connected'),
						text: cskh.t('Note — excluded from attempt count'),
					}),
				]),
				cskh.el('span', { class: 'cskh-muted', text: cskh.formatDate(note.occurred_at) }),
			]),
			note.title ? cskh.el('strong', { text: note.title }) : null,
			note.content
				? cskh.el('p', {
						style: 'margin: 6px 0 0; white-space: pre-wrap;',
						text: String(note.content).replace(/<[^>]+>/g, ' ').trim(),
					})
				: null,
		])
	}

	function formatMilestoneReason(value) {
		if (!value) return ''
		const text = String(value)
		const prefix = 'Distribution run '
		if (text.indexOf(prefix) === 0) {
			return cskh.t('The distribution run') + ' ' + text.slice(prefix.length)
		}
		return cskh.t(text, text)
	}

	function renderMilestoneItem(ms) {
		const actionMap = {
			assign: cskh.t('Assign'),
			reassign: cskh.t('Transfer owner'),
			revoke: cskh.t('Revoke'),
			close: cskh.t('Close work item'),
			reopen: cskh.t('Reopen work item'),
		}
		const reasonText = formatMilestoneReason(ms.reason)
		return cskh.el('div', { class: 'cskh-timeline-item' }, [
			cskh.el('div', { class: 'cskh-timeline-head' }, [
				cskh.el('div', { class: 'cskh-badge-stack' }, [
					cskh.el('span', {
						class: cskh.stateBadge('closed'),
						text: cskh.t('Ownership history') + ': ' + (actionMap[ms.action] || ms.action),
					}),
				]),
				cskh.el('span', { class: 'cskh-muted', text: cskh.formatDate(ms.occurred_at) }),
			]),
			cskh.el('div', {
				class: 'cskh-muted',
				text: [
					ms.from_user ? cskh.t('From owner') + ': ' + ms.from_user : null,
					ms.to_user ? cskh.t('To owner') + ': ' + ms.to_user : null,
					ms.actor ? cskh.t('Actor') + ': ' + ms.actor : null,
					reasonText ? cskh.t('Reason') + ': ' + reasonText : null,
				]
					.filter(Boolean)
					.join(' · '),
			}),
		])
	}

	function renderTimeline() {
		const card = document.getElementById('wi-timeline-card')
		const listEl = document.getElementById('wi-timeline-list')
		const emptyEl = document.getElementById('wi-timeline-empty')
		const tzEl = document.getElementById('wi-timeline-tz')
		cskh.clear(listEl)
		if (!currentWi) {
			card.hidden = true
			return
		}
		card.hidden = false
		if (tzEl) {
			tzEl.textContent = cskh.t('Site/user timezone') + ': ' + cskh.effectiveTimeZone()
		}

		const items = unifiedTimelineItems()
		if (!items.length) {
			emptyEl.hidden = false
			return
		}
		emptyEl.hidden = true
		items.forEach(function (item) {
			if (item.kind === 'attempt') listEl.appendChild(renderAttemptItem(item))
			else if (item.kind === 'call_log') listEl.appendChild(renderCallLogItem(item))
			else if (item.kind === 'task') listEl.appendChild(renderTaskItem(item))
			else if (item.kind === 'note') listEl.appendChild(renderNoteItem(item))
			else if (item.kind === 'milestone') listEl.appendChild(renderMilestoneItem(item))
		})
	}

	/* ------------------------------------------------------------------ */
	/* Main Loader                                                         */
	/* ------------------------------------------------------------------ */

	async function loadAll() {
		const loading = document.getElementById('wi-loading')
		const alertBox = document.getElementById('wi-alert')
		const q = queryParams()
		cskh.clear(alertBox)

		if (!q.work_item && !q.lead) {
			loading.hidden = true
			wipeWorkspaceDom()
			cskh.alert(alertBox, 'warning', cskh.errorText('INVALID_REQUEST'), '[INVALID_REQUEST]', [
				cskh.el('a', {
					class: 'cskh-btn is-small',
					href: '/cskh/my-customers',
					text: cskh.t('Back to my customers'),
				}),
			])
			return
		}

		loading.hidden = false
		syncBackLink()
		const token = reads.next()
		try {
			const wi = await cskhP2Api.getWorkItem(q)
			if (token !== reads.current()) return
			const parallel = await Promise.all([
				cskhP2Api.listTimeline({
					work_item_id: wi.work_item_id,
					lead: wi.lead,
					page: pager.page(),
					page_size: PAGE_SIZE,
				}),
				cskhP2Api.getOutcomeCodes({ work_item: wi.work_item_id }),
				cskhP2Api
					.getWorkerCareProfile({ work_item: wi.work_item_id, lead: wi.lead })
					.catch(function () {
						return null
					}),
			])
			if (token !== reads.current()) return
			currentProfile = parallel[2] || null
			if (currentProfile && currentProfile.current_cycle) {
				currentWi = Object.assign({}, wi, currentProfile.current_cycle, {
					capabilities: Object.assign(
						{},
						wi.capabilities || {},
						currentProfile.capabilities || {}
					),
				})
			} else {
				currentWi = wi
			}
			currentTimeline = parallel[0]
			currentOutcomes = (parallel[1] && parallel[1].items) || []
			pager.setTotal(currentTimeline.total)
			pager.render()
			renderSummary()
			renderTimeline()
		} catch (error) {
			if (token !== reads.current()) return
			wipeWorkspaceDom()
			cskh.renderError(alertBox, error, {
				showBackLink: true,
			})
		} finally {
			loading.hidden = true
		}
	}

	const chipsBar = document.getElementById('wi-timeline-chips')
	if (chipsBar) {
		chipsBar.addEventListener('click', function (ev) {
			const btn = ev.target.closest('.cskh-chip')
			if (!btn) return
			timelineFilter = btn.getAttribute('data-kind') || 'all'
			Array.from(chipsBar.querySelectorAll('.cskh-chip')).forEach(function (c) {
				if ((c.getAttribute('data-kind') || 'all') === timelineFilter) c.classList.add('is-active')
				else c.classList.remove('is-active')
			})
			renderTimeline()
		})
	}

	document.getElementById('wi-refresh').addEventListener('click', function () {
		loadAll()
	})
	document.getElementById('wi-prev').addEventListener('click', function () {
		pager.goto(Math.max(1, pager.page() - 1))
		loadAll()
	})
	document.getElementById('wi-next').addEventListener('click', function () {
		pager.goto(pager.page() + 1)
		loadAll()
	})

	loadAll()
})()
