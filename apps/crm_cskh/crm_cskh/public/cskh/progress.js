/* Basic Scoped Care Progress (`/cskh/progress`, P2 WP09).

   Displays 0-PII operational counts from `crm_cskh.api.workflow.progress_summary`
   separated strictly into:
     1) Work Item counters (distinct work items)
     2) Contact Attempt counters (effective non-voided attempts)
     3) Callback Task counters (`open`, `due_today`, `overdue`)
     4) Per-user breakdown within the caller's server-resolved scope.
   Explicitly states it is NOT a KPI or SLA score (P3 boundary).
*/
(function () {
	'use strict'

	const reads = cskh.sequencer()
	const ANON_STAFF_CODE_RE = /^CSKH-[0-9A-F]{8}$/i

	function isAnonymousStaffCode(value) {
		return ANON_STAFF_CODE_RE.test(String(value || '').trim())
	}

	function isBodAnonMode(payload) {
		const caps = (cskh.capabilities && cskh.capabilities()) || {}
		return (
			!caps.pii ||
			Boolean(payload && (payload.allow_pii === false || payload.pii_redacted === true))
		)
	}

	function formatProgressOwner(row, anonMode, idx) {
		const code = String((row && (row.user || row.staff_user || row.staff)) || '').trim()
		const disp = String(
			(row && (row.display_name || row.full_name || row.staff_name)) || ''
		).trim()
		const isAnon = Boolean(anonMode || (row && row.is_anonymized) || isAnonymousStaffCode(code))
		if (isAnon) {
			const normCode = isAnonymousStaffCode(code) ? code.toUpperCase() : ''
			const safeLabel =
				disp && disp.indexOf('@') < 0
					? disp
					: normCode
						? 'Nhân sự ' + normCode
						: 'Nhân sự #' + String((idx || 0) + 1)
			return {
				isAnon: true,
				key: normCode,
				label: safeLabel,
				subCode: normCode,
			}
		}
		return {
			isAnon: false,
			key: code,
			label: disp && disp !== code ? disp + ' (' + code + ')' : code || '—',
			subCode: '',
		}
	}

	function formatProgressTeam(row, anonMode) {
		const rawTeam = String((row && (row.team_label || row.team)) || '').trim()
		if (!rawTeam) return '—'
		if (anonMode && rawTeam.indexOf('@') >= 0) return '—'
		return rawTeam
	}

	function metric(label, value) {
		return cskh.el('div', { class: 'cskh-metric' }, [
			cskh.el('div', { class: 'label', text: label }),
			cskh.el('div', { class: 'value', text: cskh.formatNumber(value || 0) }),
		])
	}

	function renderData(data) {
		const cards = (data && data.cards) || {}
		const byChannel = (data && data.by_channel) || {}
		const perUser = (data && data.per_user) || []

		const tzBadge = document.getElementById('prog-tz-badge')
		if (tzBadge) {
			tzBadge.textContent =
				cskh.t('Site/user timezone') + ': ' + cskh.effectiveTimeZone()
		}

		const scopeBadge = document.getElementById('prog-scope-badge')
		if (scopeBadge) {
			scopeBadge.textContent =
				cskh.t('Data scope') +
				': ' +
				cskh.scopeLabel((data && data.scope) || 'self') +
				(data && data.as_of ? ' · ' + cskh.formatDate(data.as_of) : '')
		}

		// 1. Work item counters (status + distinct work item care coverage)
		const wiMetrics = document.getElementById('prog-wi-metrics')
		cskh.clear(wiMetrics)
		wiMetrics.appendChild(
			metric(cskh.t('Active assigned work items'), cards.total_active_owned)
		)
		wiMetrics.appendChild(metric(cskh.t('Newly assigned'), cards.assigned))
		wiMetrics.appendChild(metric(cskh.t('In progress'), cards.in_progress))
		wiMetrics.appendChild(
			metric(cskh.t('On-hold work items (awaiting callback)'), cards.on_hold)
		)
		wiMetrics.appendChild(metric(cskh.t('Completed work items'), cards.closed))

		const wiCoverageMetrics = document.getElementById('prog-wi-coverage-metrics')
		if (wiCoverageMetrics) {
			cskh.clear(wiCoverageMetrics)
			wiCoverageMetrics.appendChild(
				metric(cskh.t('Uncontacted work items'), cards.unattempted_work_items)
			)
			wiCoverageMetrics.appendChild(
				metric(cskh.t('Attempted work items'), cards.attempted_work_items)
			)
			wiCoverageMetrics.appendChild(
				metric(
					cskh.t('Attempted, not connected work items'),
					cards.attempted_unconnected_work_items
				)
			)
			wiCoverageMetrics.appendChild(
				metric(cskh.t('Connected work items'), cards.connected_work_items)
			)
		}
		document.getElementById('prog-wi-card').hidden = false

		// 1b. Customer compliance counters (distinct CRM Leads — never labeled as Work Item)
		const dncCard = document.getElementById('prog-dnc-card')
		const dncMetrics = document.getElementById('prog-dnc-metrics')
		if (dncCard && dncMetrics) {
			cskh.clear(dncMetrics)
			dncMetrics.appendChild(
				metric(cskh.t('Do-not-contact (DNC) customers'), cards.dnc_leads)
			)
			dncCard.hidden = false
		}

		// 2. Contact attempt counters
		const attMetrics = document.getElementById('prog-att-metrics')
		cskh.clear(attMetrics)
		attMetrics.appendChild(
			metric(cskh.t('Effective contact attempts'), cards.effective_attempts)
		)
		attMetrics.appendChild(
			metric(cskh.t('Connected contact attempts'), cards.connected_attempts)
		)
		attMetrics.appendChild(
			metric(cskh.t('Unconnected contact attempts'), cards.unreached_attempts)
		)
		attMetrics.appendChild(
			metric(cskh.t('Pending correction review'), cards.pending_corrections)
		)

		const chWrap = document.getElementById('prog-channel-breakdown')
		cskh.clear(chWrap)
		const channelKeys = Object.keys(byChannel)
		if (channelKeys.length) {
			const badges = channelKeys.map(function (ch) {
				return cskh.el('span', {
					class: cskh.stateBadge('in_progress'),
					text: cskh.channelLabel(ch) + ': ' + cskh.formatNumber(byChannel[ch] || 0),
				})
			})
			chWrap.appendChild(cskh.el('div', { class: 'cskh-badge-stack' }, badges))
		}
		document.getElementById('prog-att-card').hidden = false

		// 3. Callback task counters
		const cbMetrics = document.getElementById('prog-cb-metrics')
		cskh.clear(cbMetrics)
		cbMetrics.appendChild(metric(cskh.t('Open callbacks'), cards.open_followups))
		cbMetrics.appendChild(metric(cskh.t('Callbacks due today'), cards.due_today_followups))
		cbMetrics.appendChild(metric(cskh.t('Overdue callbacks'), cards.overdue_followups))
		document.getElementById('prog-cb-card').hidden = false

		// 4. Per-user breakdown
		const anonMode = isBodAnonMode(data)
		const usersWrap = document.getElementById('prog-users-wrap')
		const usersCard = document.getElementById('prog-users-card')
		const usersHeading = document.getElementById('prog-users-heading')
		const usersNote = document.getElementById('prog-users-note')
		if (usersHeading) {
			usersHeading.textContent = anonMode
				? cskh.t('Breakdown by anonymous staff code')
				: cskh.t('Breakdown by assignee in scope')
		}
		if (usersNote) {
			if (anonMode) {
				usersNote.textContent = cskh.t(
					'Displays anonymous staff codes (0 PII) consistent with Overview; original names and emails are hidden.'
				)
				usersNote.hidden = false
			} else {
				usersNote.textContent = ''
				usersNote.hidden = true
			}
		}
		cskh.clear(usersWrap)
		if (!perUser.length) {
			usersWrap.appendChild(
				cskh.el('div', {
					class: 'cskh-alert is-empty',
					text: cskh.t('No data in the current scope.'),
				})
			)
		} else {
			const tbody = cskh.el('tbody')
			perUser.forEach(function (u, idx) {
				const info = formatProgressOwner(u, anonMode, idx)
				const ownerCell = info.isAnon
					? cskh.el('td', {}, [
							cskh.el('div', { style: 'font-weight: 600;', text: info.label }),
							info.subCode
								? cskh.el('div', {
										class: 'cskh-muted cskh-mono',
										style: 'font-size: 11.5px;',
										text: info.subCode,
									})
								: null,
						])
					: cskh.el('td', { text: info.label })
				const rowAttrs = info.key ? { 'data-owner-key': info.key } : {}
				tbody.appendChild(
					cskh.el('tr', rowAttrs, [
						ownerCell,
						cskh.el('td', { text: formatProgressTeam(u, anonMode) }),
						cskh.el('td', { class: 'num cskh-mono', text: cskh.formatNumber(u.assigned || 0) }),
						cskh.el('td', { class: 'num cskh-mono', text: cskh.formatNumber(u.in_progress || 0) }),
						cskh.el('td', { class: 'num cskh-mono', text: cskh.formatNumber(u.on_hold || 0) }),
						cskh.el('td', { class: 'num cskh-mono', text: cskh.formatNumber(u.closed || 0) }),
						cskh.el('td', {
							class: 'num cskh-mono',
							text: cskh.formatNumber(u.effective_attempts || 0),
						}),
						cskh.el('td', {
							class: 'num cskh-mono',
							text: cskh.formatNumber(u.connected_attempts || 0),
						}),
						cskh.el('td', {
							class: 'num cskh-mono',
							text: cskh.formatNumber(u.open_followups || 0),
						}),
						cskh.el('td', {
							class: 'num cskh-mono',
							text: cskh.formatNumber(u.overdue_followups || 0),
						}),
					])
				)
			})
			usersWrap.appendChild(
				cskh.el('table', { class: 'cskh-table' }, [
					cskh.el('thead', {}, [
						cskh.el('tr', {}, [
							cskh.el('th', {
								text: anonMode ? cskh.t('Anonymous staff code') : cskh.t('Assignee'),
							}),
							cskh.el('th', { text: cskh.t('Team') }),
							cskh.el('th', { class: 'num', text: cskh.t('Newly assigned') }),
							cskh.el('th', { class: 'num', text: cskh.t('In progress') }),
							cskh.el('th', { class: 'num', text: cskh.t('On hold') }),
							cskh.el('th', { class: 'num', text: cskh.t('Completed care') }),
							cskh.el('th', { class: 'num', text: cskh.t('Effective contact attempts') }),
							cskh.el('th', { class: 'num', text: cskh.t('Connected contact attempts') }),
							cskh.el('th', { class: 'num', text: cskh.t('Open callbacks') }),
							cskh.el('th', { class: 'num', text: cskh.t('Overdue callbacks') }),
						]),
					]),
					tbody,
				])
			)
		}
		usersCard.hidden = false
	}

	async function load() {
		const loading = document.getElementById('prog-loading')
		const alertBox = document.getElementById('prog-alert')
		const dateFrom = document.getElementById('prog-date-from').value
		const dateTo = document.getElementById('prog-date-to').value

		loading.hidden = false
		cskh.clear(alertBox)
		const token = reads.next()
		try {
			const data = await cskhP2Api.getProgressSummary({
				date_from: dateFrom,
				date_to: dateTo,
			})
			if (token !== reads.current()) return
			renderData(data)
		} catch (err) {
			if (token !== reads.current()) return
			cskh.renderError(alertBox, err)
		} finally {
			loading.hidden = true
		}
	}

	document.getElementById('prog-refresh').addEventListener('click', load)
	document.getElementById('prog-date-from').addEventListener('change', load)
	document.getElementById('prog-date-to').addEventListener('change', load)
	document.getElementById('prog-clear-dates').addEventListener('click', function () {
		document.getElementById('prog-date-from').value = ''
		document.getElementById('prog-date-to').value = ''
		load()
	})

	load()
})()
