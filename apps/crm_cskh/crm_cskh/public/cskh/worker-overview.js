/* Aggregate-only worker care desk. Retains the last snapshot visibly marked stale on failure. */
(function () {
	'use strict'
	const root = document.getElementById('care-overview')
	if (!root) return
	const t = cskh.t
	const el = cskh.el
	const number = cskh.formatNumber
	const status = document.getElementById('care-status')
	const dataWrap = document.getElementById('care-data')
	const refresh = document.getElementById('care-refresh')
	const acceptDateInput = document.getElementById('care-accept-date')
	const exportCsvBtn = document.getElementById('care-export-csv')
	const caps = cskh.capabilities() || {}
	const STALE_AFTER_MS = 300000
	const OVERVIEW_FILTER_KEY = 'cskh_marketing_overview_filters_v1'
	let loadedAt = 0
	let lastAsOfText = ''
	let failed = false
	let busy = false
	let activeDrillMetric = ''
	let activeDrillStaff = ''
	let activeDrillLabel = ''

	const dateFromInput = document.getElementById('mkt-date-from')
	const dateToInput = document.getElementById('mkt-date-to')
	const teamSelect = document.getElementById('mkt-filter-team')
	const staffSelect = document.getElementById('mkt-filter-staff')
	const sourceModeSelect = document.getElementById('mkt-filter-source-mode')
	const sourceInput = document.getElementById('mkt-filter-source')
	const campaignSelect = document.getElementById('mkt-filter-campaign')
	const referrerInput = document.getElementById('mkt-filter-referrer')
	const companyInput = document.getElementById('mkt-filter-company')

	function safeServerNow() {
		return typeof cskh.serverNow === 'function' ? cskh.serverNow() : new Date()
	}

	function safeDateKey(val) {
		const d = val || safeServerNow()
		if (typeof cskh.dateKeyInTz === 'function') return cskh.dateKeyInTz(d)
		const dt = d instanceof Date ? d : new Date(d)
		return dt.toISOString().slice(0, 10)
	}

	function readOverviewFilters() {
		const todayIso = safeDateKey()
		return {
			date_from: (dateFromInput && dateFromInput.value) || todayIso,
			date_to: (dateToInput && dateToInput.value) || todayIso,
			team: (teamSelect && teamSelect.value) || '',
			staff: (staffSelect && staffSelect.value) || '',
			source_mode: (sourceModeSelect && sourceModeSelect.value) || 'cycle',
			source: (sourceInput && sourceInput.value.trim()) || '',
			campaign: (campaignSelect && campaignSelect.value) || '',
			referrer: (referrerInput && referrerInput.value.trim()) || '',
			receiving_company: (companyInput && companyInput.value.trim()) || '',
		}
	}

	function persistOverviewFilters() {
		if (!cskh.savePersistedFilters) return
		const f = readOverviewFilters()
		cskh.savePersistedFilters(
			OVERVIEW_FILTER_KEY,
			Object.assign({}, f, {
				drill_metric: activeDrillMetric || '',
				drill_staff: activeDrillStaff || '',
			}),
			true
		)
	}

	function restoreOverviewFilters() {
		const todayIso = safeDateKey()
		const saved = cskh.loadPersistedFilters
			? cskh.loadPersistedFilters(OVERVIEW_FILTER_KEY, {
					date_from: todayIso,
					date_to: todayIso,
					team: '',
					staff: '',
					source_mode: 'cycle',
					source: '',
					campaign: '',
					referrer: '',
					receiving_company: '',
					drill_metric: '',
					drill_staff: '',
				})
			: { date_from: todayIso, date_to: todayIso, source_mode: 'cycle' }
		if (dateFromInput) dateFromInput.value = saved.date_from || todayIso
		if (dateToInput) dateToInput.value = saved.date_to || todayIso
		if (sourceModeSelect && saved.source_mode) sourceModeSelect.value = saved.source_mode
		if (sourceInput && saved.source) sourceInput.value = saved.source
		if (referrerInput && saved.referrer) referrerInput.value = saved.referrer
		if (companyInput && saved.receiving_company) companyInput.value = saved.receiving_company
		activeDrillMetric = saved.drill_metric || ''
		activeDrillStaff = saved.drill_staff || ''
		return saved
	}

	function populateFilterOptions(filterOptions, currentFilters) {
		if (!filterOptions) return
		if (teamSelect) {
			const prevTeam = currentFilters.team || teamSelect.value
			cskh.clear(teamSelect)
			teamSelect.appendChild(el('option', { value: '', text: t('All') }))
			;(filterOptions.teams || []).forEach(function (tm) {
				teamSelect.appendChild(el('option', { value: tm.team, text: tm.label || tm.team }))
			})
			if (prevTeam) teamSelect.value = prevTeam
		}
		if (staffSelect) {
			const prevStaff = currentFilters.staff || staffSelect.value
			cskh.clear(staffSelect)
			staffSelect.appendChild(el('option', { value: '', text: t('All') }))
			;(filterOptions.staff || []).forEach(function (st) {
				const label =
					st.full_name && st.full_name !== st.user ? st.full_name + ' (' + st.user + ')' : st.user
				staffSelect.appendChild(el('option', { value: st.user, text: label }))
			})
			if (prevStaff) staffSelect.value = prevStaff
		}
		if (campaignSelect) {
			const prevCamp = currentFilters.campaign || campaignSelect.value
			cskh.clear(campaignSelect)
			campaignSelect.appendChild(el('option', { value: '', text: t('All') }))
			;(filterOptions.campaigns || []).forEach(function (cp) {
				campaignSelect.appendChild(el('option', { value: cp.campaign, text: cp.title || cp.campaign }))
			})
			if (prevCamp) campaignSelect.value = prevCamp
		}
		const srcList = document.getElementById('mkt-sources-datalist')
		if (srcList) {
			cskh.clear(srcList)
			;(filterOptions.sources || []).forEach(function (s) {
				srcList.appendChild(el('option', { value: s }))
			})
		}
		const refList = document.getElementById('mkt-referrers-datalist')
		if (refList) {
			cskh.clear(refList)
			;(filterOptions.referrers || []).forEach(function (r) {
				refList.appendChild(el('option', { value: r }))
			})
		}
		const compList = document.getElementById('mkt-companies-datalist')
		if (compList) {
			cskh.clear(compList)
			;(filterOptions.receiving_companies || []).forEach(function (c) {
				compList.appendChild(el('option', { value: c }))
			})
		}
	}

	function renderPhonePills(natPhone) {
		if (!caps.pii || !natPhone) return null
		const formatted = cskh.formatPhone ? cskh.formatPhone(natPhone) : natPhone
		const telHref = cskh.telUrl ? cskh.telUrl(natPhone) : ''
		const zaloHref = cskh.zaloUrl ? cskh.zaloUrl(natPhone) : ''
		return el('div', { class: 'cskh-phone-bar', style: 'margin-top: 4px;' }, [
			el('span', { class: 'cskh-phone-num', text: formatted }),
			telHref ? el('a', { class: 'cskh-phone-link is-call', href: telHref, text: t('Call') }) : null,
			zaloHref
				? el('a', {
						class: 'cskh-phone-link is-zalo',
						href: zaloHref,
						target: '_blank',
						rel: 'noopener noreferrer',
						text: 'Zalo',
					})
				: null,
		])
	}

	async function triggerQuickProgress(workItem, actionType, extra) {
		const alertBox = document.getElementById('care-accept-alert')
		cskh.clear(alertBox)
		try {
			const payload = Object.assign(
				{
					work_item: workItem,
					action_type: actionType,
					channel: 'zalo',
					idempotency_key: 'ui-ov-' + workItem + '-' + actionType + '-' + cskh.uuid(),
				},
				extra || {}
			)
			const res = await cskh.post('crm_cskh.api.worker_intake.record_progress', payload)
			if (res && res.completed_7_days) {
				cskh.toast('success', t('Completed 7/7 workdays — worker care closed as accepted!'))
			} else {
				cskh.toast('success', t('Worker KCN milestone updated.'))
			}
			await load()
		} catch (err) {
			cskh.renderError(alertBox, err)
		}
	}

	function renderPeriodTag(kind) {
		const labelMap = {
			stock: t('Stock'),
			flow: t('In period'),
			expected: t('Expected'),
			actual: t('Actual'),
		}
		const clsMap = {
			stock: 'is-stock',
			flow: 'is-flow',
			expected: 'is-expected',
			actual: 'is-flow',
		}
		return el('span', {
			class: 'cskh-period-tag ' + (clsMap[kind] || 'is-stock'),
			text: labelMap[kind] || kind,
		})
	}

	function clickableMetricBox(label, value, tagKind, metricKey, staffUser) {
		const isSelected = activeDrillMetric === metricKey && (activeDrillStaff || '') === (staffUser || '')
		return el(
			'div',
			{
				class: 'cskh-metric cskh-metric-clickable' + (isSelected ? ' is-selected' : ''),
				role: 'button',
				tabindex: '0',
				onclick: function () {
					openConstituentDrilldown(metricKey, staffUser || '', label)
				},
				onkeydown: function (ev) {
					if (ev.key === 'Enter' || ev.key === ' ') {
						ev.preventDefault()
						openConstituentDrilldown(metricKey, staffUser || '', label)
					}
				},
			},
			[
				el('div', { class: 'label' }, [
					el('span', { text: label }),
					tagKind ? renderPeriodTag(tagKind) : null,
				]),
				el('div', { class: 'value' }, [
					el('span', { class: 'cskh-drill-btn', text: number(value || 0) }),
				]),
			]
		)
	}

	async function openInlineRecordDrawer(workItemId) {
		const drawer = document.getElementById('mkt-record-drawer')
		const alertBox = document.getElementById('care-accept-alert')
		if (!drawer || !caps.pii) return
		cskh.clear(drawer)
		drawer.hidden = false
		drawer.appendChild(el('p', { class: 'cskh-loading', text: t('Loading...') }))
		drawer.scrollIntoView({ behavior: 'smooth', block: 'nearest' })

		try {
			const prof = await cskh.get('crm_cskh.api.worker_marketing_ui.worker_profile', {
				work_item: workItemId,
			})
			cskh.clear(drawer)
			const w = (prof && prof.worker) || {}
			const cur = (prof && prof.current_cycle) || {}
			const dates = (prof && prof.dates_summary) || {}
			const exp = dates.expected || {}
			const act = dates.actual || {}
			const cfm = dates.confirmed_workdays || {}
			const todayIso = safeDateKey()

			const checkDateInput = el('input', {
				class: 'cskh-input',
				type: 'date',
				max: todayIso,
				value: cur.workday_check_date || todayIso,
			})
			const confirmedDaysInput = el('input', {
				class: 'cskh-input',
				type: 'number',
				min: '0',
				max: '365',
				value: String(cur.confirmed_workdays !== undefined ? cur.confirmed_workdays : 0),
			})
			const sourceSelect = el('select', { class: 'cskh-select' }, [
				el('option', { value: 'worker', text: t('Worker confirmed') }),
				el('option', { value: 'coordinator', text: t('Site coordinator') }),
				el('option', { value: 'factory_hr', text: t('Receiving company HR') }),
				el('option', { value: 'attendance_sheet', text: t('Attendance sheet') }),
				el('option', { value: 'other', text: t('Other verification source') }),
			])
			if (cur.confirmation_source) sourceSelect.value = cur.confirmation_source
			const evidenceInput = el('input', {
				class: 'cskh-input',
				type: 'text',
				value: cur.evidence_note || '',
				placeholder: t('Confirmation evidence / Note'),
			})

			const returnUrl = window.location.pathname + window.location.search
			drawer.appendChild(
				el('div', {}, [
					el(
						'div',
						{ class: 'cskh-actions', style: 'justify-content: space-between; align-items: center;' },
						[
							el('div', {}, [
								el('h3', {
									style: 'margin: 0;',
									text:
										(w.display_name || cur.lead) +
										' — ' +
										t('Cycle #') +
										(cur.cycle_number || 1) +
										' (' +
										(cur.worker_stage_label || cur.worker_stage) +
										')',
								}),
								renderPhonePills(w.national_phone),
							]),
							el('div', { class: 'cskh-actions' }, [
								el('a', {
									class: 'cskh-btn is-primary is-small',
									href:
										'/cskh/work-item?id=' +
										encodeURIComponent(cur.work_item) +
										'&return_to=' +
										encodeURIComponent(returnUrl),
									text: t('Open full care workspace'),
								}),
								el('button', {
									type: 'button',
									class: 'cskh-btn is-small',
									text: t('Close'),
									onclick: function () {
										drawer.hidden = true
										cskh.clear(drawer)
									},
								}),
							]),
						]
					),
					el('div', { class: 'cskh-grid', style: 'margin-top: 10px;' }, [
						el('div', { class: 'cskh-panel' }, [
							el('strong', { text: t('Expected dates (Scheduled)') }),
							el('div', {
								class: 'care-caption',
								text:
									t('Expected interview date') +
									': ' +
									(exp.interview_date ? cskh.formatDateOnly(exp.interview_date) : '—') +
									' · ' +
									t('Expected joining date') +
									': ' +
									(exp.expected_join_date ? cskh.formatDateOnly(exp.expected_join_date) : '—') +
									' · ' +
									t("Expected '> 7 days' check date") +
									': ' +
									(exp.expected_milestone_check_date
										? cskh.formatDateOnly(exp.expected_milestone_check_date)
										: '—'),
							}),
						]),
						el('div', { class: 'cskh-panel' }, [
							el('strong', { text: t('Actual dates (Confirmed)') }),
							el('div', {
								class: 'care-caption',
								text:
									t('Actual interview date') +
									': ' +
									(act.actual_interview_date ? cskh.formatDateOnly(act.actual_interview_date) : '—') +
									' · ' +
									t('Actual start date') +
									': ' +
									(act.actual_start_date ? cskh.formatDateOnly(act.actual_start_date) : '—') +
									' · ' +
									t('Actual leave date') +
									': ' +
									(act.leave_date ? cskh.formatDateOnly(act.leave_date) : '—'),
							}),
						]),
						el('div', { class: 'cskh-panel' }, [
							el('strong', { text: t("Confirmed workdays & '> 7 days' milestone") }),
							el('div', {
								class: 'care-caption',
								text:
									t('Confirmed actual workdays') +
									': ' +
									Number(cfm.confirmed_workdays || 0) +
									' ' +
									t('workdays') +
									' — ' +
									(cfm.milestone_hint || ''),
							}),
						]),
					]),
					cur.actual_start_date
						? el('div', { class: 'cskh-panel', style: 'margin-top: 10px;' }, [
								el('strong', {
									text:
										t('Confirm workdays completed') +
										' (' +
										t('Over 7 days milestone (requires >= 8 actual workdays)') +
										')',
								}),
								el('div', { class: 'cskh-form-grid', style: 'margin-top: 8px;' }, [
									el('label', { class: 'cskh-field' }, [
										el('span', { text: t('Workday check date') }),
										checkDateInput,
									]),
									el('label', { class: 'cskh-field' }, [
										el('span', { text: t('Confirmed actual workdays') + ' (≥ 8 = đạt > 7 ngày)' }),
										confirmedDaysInput,
									]),
									el('label', { class: 'cskh-field' }, [
										el('span', { text: t('Confirmation source / Confirmer') }),
										sourceSelect,
									]),
									el('label', { class: 'cskh-field' }, [
										el('span', { text: t('Confirmation evidence / Note') }),
										evidenceInput,
									]),
								]),
								el('div', { class: 'cskh-actions', style: 'margin-top: 8px;' }, [
									el('button', {
										type: 'button',
										class: 'cskh-btn is-success is-small',
										text: t('Confirm workdays completed'),
										onclick: async function () {
											try {
												const res = await cskh.post(
													'crm_cskh.api.worker_marketing_ui.lifecycle_action',
													{
														work_item: cur.work_item,
														action_type: 'confirm_workdays',
														check_date: checkDateInput.value,
														confirmed_workdays: Number(confirmedDaysInput.value || 0),
														confirmation_source: sourceSelect.value,
														evidence_note: evidenceInput.value.trim(),
														decrease_reason: evidenceInput.value.trim(),
														idempotency_key: 'ui-ov-cfm-' + cskh.uuid(),
													}
												)
												if (res && res.over_7_days_achieved) {
													cskh.toast('success', t('Achieved over 7 days (>= 8 days)'))
												} else if (Number(res && res.confirmed_workdays) === 7) {
													cskh.toast(
														'info',
														t("7 days confirmed — NOT achieved '> 7 days' yet (requires >= 8 days)")
													)
												} else {
													cskh.toast('success', t('Worker KCN milestone updated.'))
												}
												await load()
												await openInlineRecordDrawer(cur.work_item)
											} catch (err) {
												cskh.renderError(alertBox, err)
											}
										},
									}),
								]),
							])
						: null,
				])
			)
		} catch (err) {
			drawer.hidden = true
			cskh.renderError(alertBox, err)
		}
	}

	async function openConstituentDrilldown(metricKey, staffUser, labelText) {
		const card = document.getElementById('mkt-drilldown-card')
		const alertBox = document.getElementById('care-accept-alert')
		if (!card) return
		activeDrillMetric = metricKey
		activeDrillStaff = staffUser || ''
		activeDrillLabel = labelText || metricKey
		persistOverviewFilters()

		cskh.clear(card)
		card.hidden = false
		card.appendChild(el('p', { class: 'cskh-loading', text: t('Loading...') }))

		try {
			const filters = readOverviewFilters()
			const query = Object.assign({}, filters, {
				metric_key: metricKey,
				page: 1,
				page_size: 50,
			})
			if (staffUser) query.staff = staffUser
			const res = await cskh.get('crm_cskh.api.worker_marketing_ui.constituent_records', query)
			cskh.clear(card)

			const headerRow = el(
				'div',
				{ class: 'cskh-actions', style: 'justify-content: space-between; align-items: center; margin-bottom: 10px;' },
				[
					el('div', {}, [
						el('h3', {
							style: 'margin: 0;',
							text:
								t('Constituent worker records') +
								': ' +
								(labelText || metricKey) +
								(staffUser ? ' (' + staffUser + ')' : '') +
								' — ' +
								number(res.total || 0),
						}),
					]),
					el('button', {
						type: 'button',
						class: 'cskh-btn is-small',
						text: t('Close constituent list'),
						onclick: function () {
							activeDrillMetric = ''
							activeDrillStaff = ''
							persistOverviewFilters()
							card.hidden = true
							cskh.clear(card)
						},
					}),
				]
			)
			card.appendChild(headerRow)

			const items = (res && res.items) || []
			if (!items.length) {
				card.appendChild(
					el('div', { class: 'cskh-alert is-empty', text: t('No customers match the current filters.') })
				)
				return
			}

			const tbody = el('tbody')
			const returnUrl = window.location.pathname + window.location.search
			items.forEach(function (item) {
				const over7 = Boolean(item.over_7_days_achieved && Number(item.confirmed_workdays || 0) >= 8)
				const cDays = Number(item.confirmed_workdays || 0)
				const daysText =
					cDays +
					' ' +
					t('workdays') +
					(over7
						? ' (✓ ' + t('Achieved > 7 days (>= 8 days)') + ')'
						: cDays === 7
							? ' (7 ngày — Chưa đạt > 7 ngày)'
							: '')

				if (!res.allow_pii || !caps.pii) {
					tbody.appendChild(
						el('tr', {}, [
							el('td', { class: 'cskh-mono', text: '#' + item.row_index }),
							el('td', { text: item.worker_stage_label || item.worker_stage || '—' }),
							el('td', { text: item.cycle_source || '—' }),
							el('td', {
								text: [item.target_factory, item.target_industrial_zone].filter(Boolean).join(' · ') || '—',
							}),
							el('td', { text: item.interview_date ? cskh.formatDateOnly(item.interview_date) : '—' }),
							el('td', { text: item.expected_join_date ? cskh.formatDateOnly(item.expected_join_date) : '—' }),
							el('td', { text: item.actual_start_date ? cskh.formatDateOnly(item.actual_start_date) : '—' }),
							el('td', { text: daysText }),
						])
					)
				} else {
					tbody.appendChild(
						el('tr', {}, [
							el('td', {}, [
								el('strong', { text: item.display_name || item.lead }),
								el('div', {
									class: 'care-caption',
									text:
										t('Cycle #') +
										(item.cycle_number || 1) +
										' · ' +
										(item.cycle_source || '—') +
										(item.referrer ? ' · CTV: ' + item.referrer : ''),
								}),
							]),
							el('td', {}, [renderPhonePills(item.national_phone) || el('span', { text: '—' })]),
							el('td', { text: item.assigned_to || item.owner_at_placement || '—' }),
							el('td', {
								text:
									[item.target_factory, item.target_industrial_zone].filter(Boolean).join(' · ') ||
									item.campaign_title ||
									'—',
							}),
							el('td', { text: item.worker_stage_label || item.worker_stage || '—' }),
							el('td', {
								text:
									(item.interview_date ? 'PV: ' + cskh.formatDateOnly(item.interview_date) : '') +
									(item.expected_join_date
										? ' · Hẹn NV: ' + cskh.formatDateOnly(item.expected_join_date)
										: '') || '—',
							}),
							el('td', {
								text: item.actual_start_date ? cskh.formatDateOnly(item.actual_start_date) : '—',
							}),
							el('td', { text: daysText }),
							el('td', {}, [
								el('div', { class: 'cskh-row-actions' }, [
									el('button', {
										type: 'button',
										class: 'cskh-btn is-primary is-small',
										text: t('Quick view & update drawer'),
										onclick: function () {
											openInlineRecordDrawer(item.work_item)
										},
									}),
									el('a', {
										class: 'cskh-btn is-small',
										href:
											'/cskh/work-item?id=' +
											encodeURIComponent(item.work_item) +
											'&return_to=' +
											encodeURIComponent(returnUrl),
										text: t('Open full care workspace'),
									}),
								]),
							]),
						])
					)
				}
			})

			const theadCols =
				!res.allow_pii || !caps.pii
					? [
							el('th', { text: '#' }),
							el('th', { text: t('Care status') }),
							el('th', { text: t('Cycle source') }),
							el('th', { text: t('Receiving company') }),
							el('th', { text: t('Expected interview date') }),
							el('th', { text: t('Expected joining date') }),
							el('th', { text: t('Actual start date') }),
							el('th', { text: t('Confirmed actual workdays') }),
						]
					: [
							el('th', { text: t('Contact record') }),
							el('th', { text: t('Phone number') }),
							el('th', { text: t('Current owner') }),
							el('th', { text: t('Receiving company') }),
							el('th', { text: t('Care status') }),
							el('th', { text: t('Expected dates (Scheduled)') }),
							el('th', { text: t('Actual start date') }),
							el('th', { text: t('Confirmed actual workdays') }),
							el('th', { text: t('Actions') }),
						]

			card.appendChild(
				el('div', { class: 'cskh-table-scroll' }, [
					el('table', { class: 'cskh-table' }, [el('thead', {}, [el('tr', {}, theadCols)]), tbody]),
				])
			)
		} catch (err) {
			cskh.renderError(alertBox, err)
		}
	}

	function renderMarketingOverview(mktData, board) {
		const card = document.getElementById('care-acceptance-card')
		const summaryBox = document.getElementById('care-accept-summary')
		const cohortBox = document.getElementById('mkt-cohort-summary')
		const listsBox = document.getElementById('care-accept-lists')
		const staffBox = document.getElementById('care-accept-staff')
		if (!card || !summaryBox) return
		cskh.clear(summaryBox)
		if (cohortBox) cskh.clear(cohortBox)
		if (listsBox) cskh.clear(listsBox)
		if (staffBox) cskh.clear(staffBox)

		if (!mktData && (!board || !board.summary)) {
			card.hidden = true
			return
		}
		card.hidden = false

		if (mktData && mktData.filter_options) {
			populateFilterOptions(mktData.filter_options, mktData.filters || {})
		}

		const stock = (mktData && mktData.current_stock) || {}
		const flow = (mktData && mktData.in_period) || {}
		const cohort = (mktData && mktData.cohort_retention) || {}

		// 1. Current Stock vs In-Period Activity Separation
		const stockPanel = el('div', { class: 'cskh-panel', style: 'margin-bottom: 12px;' }, [
			el('h3', { style: 'margin: 0 0 8px; font-size: 14.5px;', text: '1. ' + t('Current stock (as of now)') }),
			el('div', { class: 'cskh-grid' }, [
				clickableMetricBox(t('Active cycles assigned'), stock.active_cycles, 'stock', 'active_cycles', ''),
				clickableMetricBox(t('Uncontacted'), stock.uncontacted_cycles, 'stock', 'uncontacted_cycles', ''),
				clickableMetricBox(t('Due / overdue tasks'), stock.due_overdue_tasks, 'stock', 'due_overdue_tasks', ''),
				clickableMetricBox(t('Currently tracking'), stock.tracking_active, 'stock', 'tracking_active', ''),
				clickableMetricBox(t('Due unverified'), stock.due_unverified, 'stock', 'due_unverified', ''),
			]),
		])

		const flowPanel = el('div', { class: 'cskh-panel' }, [
			el('h3', { style: 'margin: 0 0 8px; font-size: 14.5px;', text: '2. ' + t('In-period activity (flow)') }),
			el('div', { class: 'cskh-grid' }, [
				clickableMetricBox(
					t('Distinct workers contacted'),
					flow.distinct_workers_contacted,
					'flow',
					'distinct_workers_contacted',
					''
				),
				clickableMetricBox(
					t('Recorded care attempts'),
					flow.recorded_attempts,
					'flow',
					'recorded_attempts',
					''
				),
				clickableMetricBox(
					t('Connected attempts'),
					flow.connected_attempts,
					'flow',
					'connected_attempts',
					''
				),
				clickableMetricBox(
					t('Scheduled interviews'),
					flow.interviews_scheduled,
					'expected',
					'interviews_scheduled',
					''
				),
				clickableMetricBox(
					t('Actual interviews'),
					flow.interviews_actual,
					'actual',
					'interviews_actual',
					''
				),
				clickableMetricBox(
					t('Scheduled joining'),
					flow.joining_scheduled,
					'expected',
					'joining_scheduled',
					''
				),
				clickableMetricBox(
					t('Actual placements'),
					flow.placements_actual,
					'actual',
					'placements_actual',
					''
				),
				clickableMetricBox(
					t('Achieved > 7 days (>= 8 days)'),
					flow.achieved_over_7_days,
					'actual',
					'achieved_over_7_days',
					''
				),
			]),
		])

		summaryBox.appendChild(stockPanel)
		summaryBox.appendChild(flowPanel)

		// 2. Placement Cohort Retention (A + B + C + D = N)
		if (cohortBox && mktData && mktData.cohort_retention) {
			const covText =
				cohort.verification_coverage_pct !== null && cohort.verification_coverage_pct !== undefined
					? cohort.verification_coverage_pct + '%'
					: t('Not yet determined')
			const rateText =
				cohort.over_7_rate_on_verified_pct !== null && cohort.over_7_rate_on_verified_pct !== undefined
					? cohort.over_7_rate_on_verified_pct + '%'
					: t('Not yet determined')
			cohortBox.appendChild(
				el('div', { class: 'cskh-panel' }, [
					el('h3', {
						style: 'margin: 0 0 8px; font-size: 14.5px;',
						text:
							'3. ' +
							t('Placement cohort retention (A + B + C + D = N)') +
							' (N = ' +
							number(cohort.total_placed_n || 0) +
							')',
					}),
					el('div', { class: 'cskh-grid' }, [
						clickableMetricBox(
							t('Group A — Achieved > 7 days (>= 8 confirmed days)'),
							cohort.group_a_achieved_over_7_days,
							'actual',
							'cohort_a',
							''
						),
						clickableMetricBox(
							t('Group B — Left before > 7 days (< 8 days)'),
							cohort.group_b_left_before_over_7_days,
							'actual',
							'cohort_b',
							''
						),
						clickableMetricBox(
							t('Group C — Tracking (not yet due)'),
							cohort.group_c_tracking_not_due,
							'stock',
							'cohort_c',
							''
						),
						clickableMetricBox(
							t('Group D — Due but unverified'),
							cohort.group_d_due_unverified,
							'stock',
							'cohort_d',
							''
						),
						el('div', { class: 'cskh-metric' }, [
							el('div', { class: 'label', text: t('Verification coverage (A + B) / N') }),
							el('div', { class: 'value', text: covText }),
						]),
						el('div', { class: 'cskh-metric' }, [
							el('div', { class: 'label', text: t('Over 7 days rate on verified A / (A + B)') }),
							el('div', { class: 'value', text: rateText }),
						]),
					]),
				])
			)
		}

		// 3. Detailed 13-Column Per-CSKH Staff Table
		const staffRows = (mktData && mktData.per_staff) || (board && board.per_staff) || []
		if (staffRows.length && staffBox) {
			staffBox.hidden = false
			function drillCell(val, metricKey, staffUser, colLabel) {
				return el('td', { class: 'num' }, [
					el('button', {
						type: 'button',
						class: 'cskh-drill-btn',
						text: number(val || 0),
						onclick: function () {
							openConstituentDrilldown(metricKey, staffUser, colLabel)
						},
					}),
				])
			}

			const tbl = el('table', { class: 'cskh-table' }, [
				el('thead', {}, [
					el('tr', {}, [
						el('th', { text: t('CSKH Staff') }),
						el('th', { class: 'num', text: t('Active cycles assigned') + ' (Tồn)' }),
						el('th', { class: 'num', text: t('Uncontacted') + ' (Tồn)' }),
						el('th', { class: 'num', text: t('Distinct workers contacted') + ' (Kỳ)' }),
						el('th', { class: 'num', text: t('Recorded care attempts') + ' (Kỳ)' }),
						el('th', { class: 'num', text: t('Connected attempts') + ' (Kỳ)' }),
						el('th', { class: 'num', text: t('Due / overdue tasks') + ' (Tồn)' }),
						el('th', { class: 'num', text: t('Scheduled interviews') + ' (Dự kiến)' }),
						el('th', { class: 'num', text: t('Actual interviews') + ' (Thực tế)' }),
						el('th', { class: 'num', text: t('Scheduled joining') + ' (Dự kiến)' }),
						el('th', { class: 'num', text: t('Actual placements') + ' (Thực tế)' }),
						el('th', { class: 'num', text: t('Currently tracking') + ' (Tồn)' }),
						el('th', { class: 'num', text: t('Due unverified') + ' (Tồn)' }),
						el('th', { class: 'num', text: t('Achieved > 7 days (>= 8 days)') }),
					]),
				]),
			])
			const tb = el('tbody')
			staffRows.forEach(function (r) {
				const u = r.user
				const staffLabel =
					(r.full_name && r.full_name !== u ? r.full_name + ' (' + u + ')' : u) +
					(r.team ? ' · ' + r.team : '')
				tb.appendChild(
					el('tr', {}, [
						el('td', { text: staffLabel }),
						drillCell(r.active_cycles, 'active_cycles', u, t('Active cycles assigned')),
						drillCell(r.uncontacted_cycles, 'uncontacted_cycles', u, t('Uncontacted')),
						drillCell(
							r.distinct_workers_contacted,
							'distinct_workers_contacted',
							u,
							t('Distinct workers contacted')
						),
						drillCell(r.recorded_attempts, 'recorded_attempts', u, t('Recorded care attempts')),
						drillCell(r.connected_attempts, 'connected_attempts', u, t('Connected attempts')),
						drillCell(r.due_overdue_tasks, 'due_overdue_tasks', u, t('Due / overdue tasks')),
						drillCell(
							r.interviews_scheduled,
							'interviews_scheduled',
							u,
							t('Scheduled interviews')
						),
						drillCell(r.interviews_actual, 'interviews_actual', u, t('Actual interviews')),
						drillCell(r.joining_scheduled, 'joining_scheduled', u, t('Scheduled joining')),
						drillCell(r.placements_actual, 'placements_actual', u, t('Actual placements')),
						drillCell(r.tracking_active, 'tracking_active', u, t('Currently tracking')),
						drillCell(r.due_unverified, 'due_unverified', u, t('Due unverified')),
						drillCell(
							r.achieved_over_7_days,
							'achieved_over_7_days',
							u,
							t('Achieved > 7 days (>= 8 days)')
						),
					])
				)
			})
			tbl.appendChild(tb)
			staffBox.appendChild(
				el('div', { class: 'cskh-panel' }, [
					el('h3', {
						style: 'margin: 0 0 8px; font-size: 14.5px;',
						text: t("Detailed CSKH staff overview & '> 7 days' milestone"),
					}),
					el('div', { class: 'cskh-table-scroll' }, [tbl]),
				])
			)
		} else if (staffBox) {
			staffBox.hidden = true
		}

		if (activeDrillMetric) {
			openConstituentDrilldown(activeDrillMetric, activeDrillStaff, activeDrillLabel)
		}
	}

	function formatTemplate(template, values) {
		let out = String(template || '')
		;(values || []).forEach(function (val, idx) {
			out = out.split('{' + idx + '}').join(String(val))
		})
		return out
	}

	function resolveRoleLabel() {
		if (!caps.pii && caps.bod) return t('Executive aggregate view (0 PII)')
		if (caps.admin) return t('Marketing care administration view')
		if (caps.leader) return t('Marketing team leader view')
		return t('Marketing staff view')
	}

	function describeError(error) {
		const code = error && error.code ? String(error.code) : ''
		const mapped = code ? cskh.errorText(code) : ''
		const rawMsg = error && error.message ? String(error.message) : ''
		const translatedMsg = rawMsg && rawMsg !== ('HTTP ' + (error && error.status)) ? t(rawMsg, '') : ''
		const detail = mapped || translatedMsg || ''
		const suffix = code ? '[' + code + ']' : ''
		return [detail, suffix].filter(Boolean).join(' ')
	}

	function renderNotice(kind, message, actionLabel) {
		cskh.clear(status)
		status.className = 'care-notice' + (kind ? ' ' + kind : '')
		if (!message) return
		const children = [el('span', { class: 'care-notice-text', text: message })]
		if (actionLabel) {
			children.push(
				el('button', {
					type: 'button',
					class: 'cskh-btn is-small care-notice-btn',
					text: actionLabel,
					onclick: load,
				})
			)
		}
		status.appendChild(el('div', { class: 'care-notice-row' }, children))
	}

	function metricCard(opts) {
		const cardChildren = [
			el('span', { class: 'care-metric-label', text: t(opts.label) }),
			el('div', { class: 'care-metric-value-row' }, [
				el('strong', { class: 'care-metric-value', text: number(opts.value) }),
				el('span', { class: 'care-metric-unit', text: t(opts.unit) }),
			]),
			el('span', { class: 'care-caption', text: opts.noteText || t(opts.note) }),
		]
		if (opts.subnoteText) {
			cardChildren.push(el('span', { class: 'care-metric-subnote', text: opts.subnoteText }))
		}
		cardChildren.push(
			el('span', {
				class: 'care-metric-meta',
				text: t('Scope') + ': ' + opts.scopeText + ' · ' + t('Updated') + ': ' + opts.updatedText,
			})
		)
		return el(
			'div',
			{ class: 'care-metric' + (opts.urgent && opts.value > 0 ? ' is-urgent' : '') },
			cardChildren
		)
	}

	function priorityRow(opts) {
		const copy = el('div', { class: 'care-priority-copy' }, [
			el('h3', { text: t(opts.label) }),
			el('p', { class: 'care-caption', text: t(opts.help) }),
		])
		const countBox = el('div', { class: 'care-priority-count-wrap' }, [
			el('strong', { class: 'care-priority-count', text: number(opts.count) }),
			el('span', { class: 'care-priority-unit', text: t(opts.unit) }),
		])
		const row = el('div', { class: 'care-priority-row' }, [copy, countBox])
		if (opts.href) {
			const linkText = t(opts.linkLabel || 'View care tasks')
			row.appendChild(
				el('a', {
					class: 'care-text-link',
					href: opts.href,
					text: linkText + ' →',
					'aria-label': t(opts.label) + ': ' + linkText,
				})
			)
		}
		return row
	}

	function bottleneckItem(label, value, unit, href, linkLabel) {
		const children = [
			el('span', { class: 'care-bottleneck-label', text: t(label) }),
			el('div', { class: 'care-bottleneck-value-row' }, [
				el('strong', { class: 'care-bottleneck-value', text: number(value) }),
				el('span', { class: 'care-metric-unit', text: t(unit) }),
			]),
		]
		if (href) {
			children.push(
				el('a', {
					class: 'care-text-link',
					href: href,
					text: t(linkLabel) + ' →',
				})
			)
		}
		return el('div', { class: 'care-bottleneck-item' }, children)
	}

	function render(data) {
		const w = data.workload || {}
		const cb = data.callbacks || {}
		const bn = data.bottlenecks || {}
		const tz = data.timezone || {}
		const day = data.day || {}
		const scopeText = cskh.scopeLabel(data.scope)
		const updatedText = cskh.formatDate(data.as_of)
		lastAsOfText = updatedText

		document.getElementById('care-role').textContent = t('Role view') + ': ' + resolveRoleLabel()
		document.getElementById('care-scope').textContent = t('Care data scope') + ': ' + scopeText
		document.getElementById('care-day').textContent =
			t('Calendar day') + ': ' + cskh.formatDateOnly(day.date)
		document.getElementById('care-updated').textContent =
			t('Care data updated') + ': ' + updatedText + ' · ' + (tz.effective || 'Asia/Ho_Chi_Minh')

		const tzNote = document.getElementById('care-tz-note')
		if (tz.site && tz.effective && tz.site !== tz.effective) {
			tzNote.hidden = false
			tzNote.textContent = formatTemplate(
				t('Day boundaries follow your timezone ({0}) converted against site timezone ({1}).'),
				[tz.effective, tz.site]
			)
		} else {
			tzNote.hidden = true
			tzNote.textContent = ''
		}

		const bodBanner = document.getElementById('care-bod-banner')
		if (!caps.pii) {
			bodBanner.hidden = false
			bodBanner.textContent = t(
				'Aggregate-only executive view: worker names, phone numbers, and personal identifiers are never transmitted to this screen.'
			)
		} else {
			bodBanner.hidden = true
			bodBanner.textContent = ''
		}

		const emptyBanner = document.getElementById('care-empty')
		if (Number(w.active || 0) === 0 && Number(cb.open || 0) === 0) {
			emptyBanner.hidden = false
			cskh.clear(emptyBanner)
			let emptyDetail = t(
				'You currently have zero assigned care work items and zero open callbacks. New worker records will appear here once assigned from a care campaign.'
			)
			if (!caps.pii) {
				emptyDetail = t(
					'There are currently zero active care work items or open callbacks across the authorized scope.'
				)
			} else if (caps.leader || caps.admin) {
				emptyDetail = t(
					'There are currently zero active care work items in this scope. Open the worker contact pool or care campaigns to distribute records.'
				)
			}
			emptyBanner.appendChild(
				el('strong', { text: t('No active care workload in this scope yet') })
			)
			emptyBanner.appendChild(el('p', { class: 'care-caption', text: emptyDetail }))
		} else {
			emptyBanner.hidden = true
			cskh.clear(emptyBanner)
		}

		const metrics = document.getElementById('care-metrics')
		cskh.clear(metrics)
		metrics.appendChild(
			metricCard({
				label: 'Worker records in active care',
				value: w.contact_records,
				unit: 'distinct workers',
				note: 'Distinct contact records currently assigned',
				subnoteText: formatTemplate(t('Across {0} active care work items (Work Item)'), [
					number(w.active),
				]),
				scopeText: scopeText,
				updatedText: updatedText,
			})
		)
		metrics.appendChild(
			metricCard({
				label: 'Care items awaiting first contact',
				value: w.unattempted,
				unit: 'care work items',
				note: 'No effective contact attempt recorded',
				scopeText: scopeText,
				updatedText: updatedText,
			})
		)
		metrics.appendChild(
			metricCard({
				label: 'Care callbacks due today',
				value: cb.today,
				unit: 'care callbacks',
				note: 'Open callbacks within your calendar day',
				scopeText: scopeText,
				updatedText: updatedText,
			})
		)
		metrics.appendChild(
			metricCard({
				label: 'Overdue care callbacks',
				value: cb.overdue,
				unit: 'care callbacks',
				note: 'Open appointments before the update time',
				urgent: true,
				scopeText: scopeText,
				updatedText: updatedText,
			})
		)

		const priorityEyebrow = document.getElementById('care-priority-eyebrow')
		const priorityTitle = document.getElementById('care-priority-title')
		const openSummary = document.getElementById('care-open-summary')
		openSummary.textContent = formatTemplate(t('Total open care callbacks in scope: {0}'), [
			number(cb.open),
		])

		const priorities = document.getElementById('care-priorities')
		cskh.clear(priorities)
		if (!caps.pii) {
			// BOD has aggregate-only reports; never route it to a PII workflow.
			priorityEyebrow.textContent = t('Executive care summary')
			priorityTitle.textContent = t('Aggregate care volume & attention areas')
			priorities.appendChild(
				priorityRow({
					label: 'Overdue care callbacks',
					count: cb.overdue,
					unit: 'care callbacks',
					help: 'Aggregate open callbacks past their scheduled contact time.',
					href: caps.p3_enabled ? '/cskh/sla-operations' : '/cskh/progress',
					linkLabel: 'View aggregate report',
				})
			)
			priorities.appendChild(
				priorityRow({
					label: "Keep today's contact promises",
					count: cb.today,
					unit: 'care callbacks',
					help: 'Open callbacks scheduled within the current calendar day.',
					href: caps.p3_enabled ? '/cskh/quality-overview' : '/cskh/progress',
					linkLabel: 'View aggregate report',
				})
			)
			priorities.appendChild(
				priorityRow({
					label: 'Care items awaiting first contact',
					count: w.unattempted,
					unit: 'care work items',
					help: 'Assigned care work items without an effective contact attempt yet.',
					href: '/cskh/progress',
					linkLabel: 'Review care activity details',
				})
			)
		} else if (caps.leader || caps.admin) {
			priorityEyebrow.textContent = t('Team care coordination')
			priorityTitle.textContent = t('Team priorities & bottlenecks today')
			priorities.appendChild(
				priorityRow({
					label: 'Resolve overdue care callbacks in scope',
					count: cb.overdue,
					unit: 'care callbacks',
					help: 'Review overdue callbacks across marketing staff in your scope.',
					href: '/cskh/callbacks?bucket=overdue',
					linkLabel: 'Open overdue callbacks',
				})
			)
			priorities.appendChild(
				priorityRow({
					label: "Keep today's contact promises",
					count: cb.today,
					unit: 'care callbacks',
					help: 'Monitor callbacks due today so care commitments stay on time.',
					href: '/cskh/callbacks?bucket=due_today',
					linkLabel: 'Open today callbacks',
				})
			)
			priorities.appendChild(
				priorityRow({
					label: 'Clear uncontacted care backlog',
					count: w.unattempted,
					unit: 'care work items',
					help: 'Inspect newly assigned worker records with zero contact attempts.',
					href: '/cskh/my-customers?scope_care=not_contacted#mine-scope-card',
					linkLabel: 'Inspect scope backlog',
				})
			)
		} else {
			priorityEyebrow.textContent = t('Daily worker care')
			priorityTitle.textContent = t('Care priorities today')
			priorities.appendChild(
				priorityRow({
					label: 'Follow up overdue appointments',
					count: cb.overdue,
					unit: 'care callbacks',
					help: 'Prioritize workers whose agreed contact time has passed.',
					href: '/cskh/callbacks?bucket=overdue',
					linkLabel: 'Open overdue callbacks',
				})
			)
			priorities.appendChild(
				priorityRow({
					label: "Keep today's contact promises",
					count: cb.today,
					unit: 'care callbacks',
					help: 'Check the callback schedule and record the real outcome.',
					href: '/cskh/callbacks?bucket=due_today',
					linkLabel: 'Open today callbacks',
				})
			)
			priorities.appendChild(
				priorityRow({
					label: 'Contact untouched worker records',
					count: w.unattempted,
					unit: 'care work items',
					help: 'Review the worker record before making the first call.',
					href: '/cskh/my-customers?care_filter=not_contacted',
					linkLabel: 'Open uncontacted records',
				})
			)
		}

		const coverage = document.getElementById('care-coverage')
		cskh.clear(coverage)
		coverage.appendChild(
			el('p', {
				class: 'care-coverage-total',
				text: formatTemplate(t('{0} active care work items across {1} distinct workers'), [
					number(w.active),
					number(w.contact_records),
				]),
			})
		)
		const groups = [
			['Not yet contacted', w.unattempted, 'is-unattempted'],
			['Attempted without two-way connection', w.attempted_unconnected, 'is-attempted'],
			['Two-way connection recorded', w.connected, 'is-connected'],
		]
		groups.forEach(function (group) {
			const countVal = Number(group[1] || 0)
			const activeTotal = Number(w.active || 0)
			const percent = activeTotal > 0 ? Math.round((countVal / activeTotal) * 100) : 0
			const track = el(
				'div',
				{
					class: 'care-progress-track',
					role: 'progressbar',
					'aria-label': t(group[0]),
					'aria-valuemin': '0',
					'aria-valuemax': String(activeTotal || 1),
					'aria-valuenow': String(countVal),
				},
				[]
			)
			const fill = el('span', { class: 'care-progress-fill ' + group[2] })
			fill.style.width = percent + '%'
			track.appendChild(fill)
			coverage.appendChild(
				el('div', { class: 'care-progress-row' }, [
					el('div', { class: 'care-progress-label' }, [
						el('span', { text: t(group[0]) }),
						el('strong', {
							text:
								number(countVal) +
								' / ' +
								number(activeTotal) +
								' (' +
								percent +
								'%)',
						}),
					]),
					track,
				])
			)
		})
		if (bn.on_hold !== undefined) {
			coverage.appendChild(
				el('p', {
					class: 'care-on-hold-note',
					text: formatTemplate(
						t('{0} care work items currently on hold awaiting scheduled callback.'),
						[number(bn.on_hold)]
					),
				})
			)
		}

		const bottlenecksCard = document.getElementById('care-bottlenecks-card')
		const bottlenecksGrid = document.getElementById('care-bottlenecks')
		cskh.clear(bottlenecksGrid)
		if (caps.leader || caps.admin || !caps.pii) {
			bottlenecksCard.hidden = false
			const staffReportHref = caps.p3_enabled ? '/cskh/employee-quality' : '/cskh/dashboard'
			const overdueHref = caps.pii
				? '/cskh/callbacks?bucket=overdue'
				: caps.p3_enabled
					? '/cskh/sla-operations'
					: '/cskh/progress'
			const untouchedHref = caps.pii
				? '/cskh/my-customers?scope_care=not_contacted#mine-scope-card'
				: '/cskh/progress'
			const onHoldHref = caps.pii
				? '/cskh/my-customers?scope_care=on_hold#mine-scope-card'
				: '/cskh/progress'

			bottlenecksGrid.appendChild(
				bottleneckItem(
					'Marketing staff holding active care items',
					bn.active_assignees || 0,
					'marketing staff',
					staffReportHref,
					'View staff workload'
				)
			)
			bottlenecksGrid.appendChild(
				bottleneckItem(
					'Marketing staff with overdue callbacks',
					bn.assignees_with_overdue || 0,
					'marketing staff',
					overdueHref,
					caps.pii ? 'Open overdue callbacks' : 'View aggregate report'
				)
			)
			bottlenecksGrid.appendChild(
				bottleneckItem(
					'Marketing staff with untouched items',
					bn.assignees_with_unattempted || 0,
					'marketing staff',
					untouchedHref,
					caps.pii ? 'Inspect scope backlog' : 'Review care activity details'
				)
			)
			bottlenecksGrid.appendChild(
				bottleneckItem(
					'Care items awaiting follow-up (on hold)',
					bn.on_hold || 0,
					'care work items',
					onHoldHref,
					caps.pii ? 'View on-hold items' : 'Review care activity details'
				)
			)
		} else {
			bottlenecksCard.hidden = true
		}

		const dnc = document.getElementById('care-dnc')
		dnc.hidden = false
		if (data.do_not_contact === null || data.do_not_contact === undefined) {
			dnc.className = 'care-compliance-muted'
			dnc.textContent = t('Do-not-contact (DNC) counter is not available on this site schema.')
		} else {
			dnc.className = ''
			dnc.textContent =
				number(data.do_not_contact) +
				' ' +
				t('worker contact records marked do not contact in your scope. Respect their contact preference.')
		}

		const sla = document.getElementById('care-sla')
		sla.hidden = false
		if (data.sla) {
			sla.className = data.sla.overdue > 0 ? 'care-compliance-urgent' : ''
			sla.textContent =
				number(data.sla.overdue) +
				' / ' +
				number(data.sla.pending) +
				' ' +
				t('pending care SLA obligations are overdue. Paused and informational obligations are excluded.')
		} else {
			sla.className = 'care-compliance-muted'
			sla.textContent = t('Care SLA obligation tracking is currently disabled in site configuration.')
		}

		dataWrap.classList.remove('is-stale-snapshot')
		dataWrap.removeAttribute('data-stale')
		dataWrap.hidden = false
	}

	function checkStaleSnapshot() {
		if (loadedAt && !busy && !failed && Date.now() - loadedAt > STALE_AFTER_MS) {
			dataWrap.classList.add('is-stale-snapshot')
			dataWrap.setAttribute('data-stale', '1')
			renderNotice(
				'is-stale',
				t('Care overview is more than five minutes old. Refresh before acting on these counts.'),
				t('Refresh care overview')
			)
		}
	}

	async function load() {
		if (busy) return
		busy = true
		refresh.disabled = true
		root.setAttribute('aria-busy', 'true')
		renderNotice(
			'is-loading',
			loadedAt ? t('Refreshing care overview...') : t('Loading care overview')
		)
		try {
			const data = await cskh.get('crm_cskh.api.worker_overview.get_overview', {})
			if (!data || typeof data !== 'object' || !data.workload || !data.callbacks) {
				const invalidErr = new Error('Invalid overview response')
				invalidErr.code = 'INVALID_REQUEST'
				throw invalidErr
			}
			let mktData = null
			if (document.getElementById('care-acceptance-card')) {
				const filters = readOverviewFilters()
				persistOverviewFilters()
				mktData = await cskh
					.get('crm_cskh.api.worker_marketing_ui.marketing_overview', filters)
					.catch(function () {
						return null
					})
			}
			render(data)
			renderMarketingOverview(mktData, null)
			loadedAt = Date.now()
			failed = false
			renderNotice('', '')
		} catch (error) {
			failed = true
			const detail = describeError(error)
			if (loadedAt) {
				dataWrap.classList.add('is-stale-snapshot')
				dataWrap.setAttribute('data-stale', '1')
				const msg =
					t('Care overview could not refresh. The last snapshot is still displayed.') +
					(lastAsOfText ? ' (' + t('Updated') + ': ' + lastAsOfText + ')' : '') +
					(detail ? ' — ' + detail : '')
				renderNotice('is-error', msg, t('Try again'))
			} else {
				// Never turn an API failure into fake 0 counters.
				dataWrap.hidden = true
				const msg =
					t('Care overview could not load. Refresh to try again.') +
					(detail ? ' — ' + detail : '')
				renderNotice('is-error', msg, t('Try again'))
			}
		} finally {
			busy = false
			refresh.disabled = false
			root.setAttribute('aria-busy', 'false')
		}
	}

	refresh.addEventListener('click', load)
	restoreOverviewFilters()

	const applyBtn = document.getElementById('mkt-apply-filters')
	if (applyBtn) {
		applyBtn.addEventListener('click', load)
	}
	const resetBtn = document.getElementById('mkt-reset-filters')
	if (resetBtn) {
		resetBtn.addEventListener('click', function () {
			const todayIso = safeDateKey()
			if (dateFromInput) dateFromInput.value = todayIso
			if (dateToInput) dateToInput.value = todayIso
			if (teamSelect) teamSelect.value = ''
			if (staffSelect) staffSelect.value = ''
			if (sourceModeSelect) sourceModeSelect.value = 'cycle'
			if (sourceInput) sourceInput.value = ''
			if (campaignSelect) campaignSelect.value = ''
			if (referrerInput) referrerInput.value = ''
			if (companyInput) companyInput.value = ''
			activeDrillMetric = ''
			activeDrillStaff = ''
			const drillCard = document.getElementById('mkt-drilldown-card')
			if (drillCard) drillCard.hidden = true
			persistOverviewFilters()
			load()
		})
	}
	;[
		dateFromInput,
		dateToInput,
		teamSelect,
		staffSelect,
		sourceModeSelect,
		campaignSelect,
	].forEach(function (ctrl) {
		if (ctrl) ctrl.addEventListener('change', load)
	})
	const presetToday = document.getElementById('mkt-preset-today')
	const preset7d = document.getElementById('mkt-preset-7d')
	const presetMonth = document.getElementById('mkt-preset-month')
	if (presetToday) {
		presetToday.addEventListener('click', function () {
			const todayIso = safeDateKey()
			if (dateFromInput) dateFromInput.value = todayIso
			if (dateToInput) dateToInput.value = todayIso
			load()
		})
	}
	if (preset7d) {
		preset7d.addEventListener('click', function () {
			const now = safeServerNow()
			const todayIso = safeDateKey(now)
			const d7Iso = safeDateKey(new Date(now.getTime() - 6 * 86400000))
			if (dateFromInput) dateFromInput.value = d7Iso
			if (dateToInput) dateToInput.value = todayIso
			load()
		})
	}
	if (presetMonth) {
		presetMonth.addEventListener('click', function () {
			const todayIso = safeDateKey()
			const monthStart = todayIso.slice(0, 8) + '01'
			if (dateFromInput) dateFromInput.value = monthStart
			if (dateToInput) dateToInput.value = todayIso
			load()
		})
	}
	if (exportCsvBtn) {
		exportCsvBtn.addEventListener('click', async function () {
			exportCsvBtn.disabled = true
			try {
				const filters = readOverviewFilters()
				const csvRes = await cskh.get('crm_cskh.api.worker_intake.export_acceptance_csv', {
					date_from: filters.date_from,
					date_to: filters.date_to,
					campaign: filters.campaign || '',
				})
				if (csvRes && csvRes.csv_content) {
					cskh.downloadCsv(csvRes.filename, csvRes.csv_content)
					cskh.toast('success', t('Acceptance CSV downloaded.'))
				}
			} catch (err) {
				cskh.renderError(document.getElementById('care-accept-alert'), err)
			} finally {
				exportCsvBtn.disabled = false
			}
		})
	}
	window.setInterval(checkStaleSnapshot, 30000)
	document.addEventListener('visibilitychange', function () {
		if (!document.hidden) checkStaleSnapshot()
	})
	window.addEventListener('focus', checkStaleSnapshot)
	load()
})()
