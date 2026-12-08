/* CRM Marketing CSKH Overview (/cskh) — Matches localhost:3005 layout & Plan canonical formulas.
 *
 * Canonical APIs (T1B):
 *   GET  crm_cskh.api.marketing_crm.get_cskh_overview
 *   GET  crm_cskh.api.marketing_crm.get_placement_cohort_report
 *   GET  crm_cskh.api.marketing_crm.get_marketing_drilldown
 *   POST crm_cskh.api.marketing_crm.export_marketing_excel
 *   GET  crm_cskh.api.marketing_crm.worker_profile
 *   POST crm_cskh.api.marketing_crm.lifecycle_action
 */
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
	const exportCsvBtn = document.getElementById('care-export-csv')
	const exportOverviewXlsxBtn = document.getElementById('mkt-export-overview-xlsx')
	const exportCohortXlsxBtn = document.getElementById('mkt-export-cohort-xlsx')
	const toggleAdvancedBtn = document.getElementById('mkt-toggle-advanced')
	const advancedDrawer = document.getElementById('mkt-advanced-filters-drawer')
	const quickSourceSelect = document.getElementById('mkt-quick-source')

	const caps = cskh.capabilities() || {}
	const STALE_AFTER_MS = 300000
	const OVERVIEW_FILTER_KEY =
		'cskh_marketing_overview_filters_v1:' + (caps.pii ? 'pii' : 'bod')
	let loadedAt = 0
	let lastAsOfText = ''
	let failed = false
	let busy = false
	let activePeriodPreset = '30d'
	let activeDrillMetric = ''
	let activeDrillStaff = ''
	let activeDrillLabel = ''
	let activeDrillSearch = ''
	let pendingRestoredTeam = ''
	let pendingRestoredStaff = ''
	let pendingRestoredSource = ''
	let overviewLeadSources = []

	const dateFromInput = document.getElementById('mkt-date-from')
	const dateToInput = document.getElementById('mkt-date-to')
	const teamSelect = document.getElementById('mkt-filter-team')
	const staffSelect = document.getElementById('mkt-filter-staff')
	const sourceModeSelect = document.getElementById('mkt-filter-source-mode')
	const sourceInput = document.getElementById('mkt-filter-source')
	const referrerInput = document.getElementById('mkt-filter-referrer')
	const companyInput = document.getElementById('mkt-filter-company')

	const presetToday = document.getElementById('mkt-preset-today')
	const preset7d = document.getElementById('mkt-preset-7d')
	const presetMonth = document.getElementById('mkt-preset-month')
	const presetAll = document.getElementById('mkt-preset-all')

	const SOURCE_LABELS = {
		facebook_ads: 'Facebook Ads',
		tiktok_ads: 'TikTok Ads',
		ctv_referral: 'CTV giới thiệu',
		resigned_recare: 'NLĐ cũ chăm lại',
		self_sourced: 'CSKH tự khai thác',
		other: 'Nguồn khác',
	}

	const STAGE_LABELS = {
		new_contact: 'Mới tiếp nhận',
		consulting: 'Đang chăm sóc',
		interview_scheduled: 'Hẹn phỏng vấn',
		interview_passed: 'Đạt phỏng vấn',
		joining_scheduled: 'Hẹn nhận việc',
		working_monitoring: 'Đang làm ≤7 ngày',
		working_care: 'Đang làm ≤7 ngày',
		completed_7_days: 'Trên 7 ngày (≥8N)',
		resigned_before_milestone: 'Đã nghỉ <8 ngày',
		dropped_early: 'Đã nghỉ sớm',
		cycle_closed: 'Đã đóng đợt',
	}

	const ANON_STAFF_CODE_RE = /^CSKH-[0-9A-F]{8}$/i

	function isAnonymousStaffCode(value) {
		return ANON_STAFF_CODE_RE.test(String(value || '').trim())
	}

	function isBodAnonymizedMode(serverAllowPii) {
		return !caps.pii || serverAllowPii === false
	}

	function sanitizeStaffFilterValue(rawVal, anonMode) {
		const clean = String(rawVal || '').trim()
		if (!clean) return ''
		if (anonMode) {
			return isAnonymousStaffCode(clean) ? clean.toUpperCase() : ''
		}
		return isAnonymousStaffCode(clean) ? '' : clean
	}

	function formatStaffDisplayInfo(rawCode, rawName, isAnonRow, anonMode, fallbackIdx) {
		const code = String(rawCode || '').trim()
		const name = String(rawName || '').trim()
		const isAnon = Boolean(anonMode || isAnonRow || isAnonymousStaffCode(code))
		if (isAnon) {
			const normCode = isAnonymousStaffCode(code) ? code.toUpperCase() : ''
			const safeLabel =
				name && name.indexOf('@') < 0
					? name
					: normCode
						? 'Nhân sự ' + normCode
						: 'Nhân sự #' + String((fallbackIdx || 0) + 1)
			return {
				isAnon: true,
				filterValue: normCode,
				label: safeLabel,
				subCode: normCode || 'Mã ẩn danh',
			}
		}
		return {
			isAnon: false,
			filterValue: code,
			label: name || code,
			subCode: code ? '@' + code.split('@')[0] : '',
		}
	}

	function safeServerNow() {
		return typeof cskh.serverNow === 'function' ? cskh.serverNow() : new Date()
	}

	function safeDateKey(val) {
		const d = val || safeServerNow()
		if (typeof cskh.dateKeyInTz === 'function') return cskh.dateKeyInTz(d)
		const dt = d instanceof Date ? d : new Date(d)
		return dt.toISOString().slice(0, 10)
	}

	function computePresetDateRange(preset) {
		const now = safeServerNow()
		const todayIso = safeDateKey(now)
		if (preset === 'today') {
			return { date_from: todayIso, date_to: todayIso }
		}
		if (preset === '7d') {
			const d7 = safeDateKey(new Date(now.getTime() - 6 * 86400000))
			return { date_from: d7, date_to: todayIso }
		}
		if (preset === 'all') {
			return { date_from: '2020-01-01', date_to: todayIso }
		}
		// Default '30d'
		const d30 = safeDateKey(new Date(now.getTime() - 29 * 86400000))
		return { date_from: d30, date_to: todayIso }
	}

	function updatePresetButtonsUI(preset) {
		activePeriodPreset = preset || 'custom'
		;[
			[presetToday, 'today'],
			[preset7d, '7d'],
			[presetMonth, '30d'],
			[presetAll, 'all'],
		].forEach(function (pair) {
			if (!pair[0]) return
			if (pair[1] === activePeriodPreset) {
				pair[0].classList.add('is-active')
			} else {
				pair[0].classList.remove('is-active')
			}
		})
	}

	function readOverviewFilters() {
		const defRange = computePresetDateRange(activePeriodPreset || '30d')
		const anonMode = isBodAnonymizedMode()
		const srcVal =
			(sourceInput && sourceInput.value.trim()) ||
			(quickSourceSelect && quickSourceSelect.value) ||
			''
		return {
			period: activePeriodPreset || '30d',
			date_from: (dateFromInput && dateFromInput.value) || defRange.date_from,
			date_to: (dateToInput && dateToInput.value) || defRange.date_to,
			team: (teamSelect && teamSelect.value) || pendingRestoredTeam || '',
			staff: sanitizeStaffFilterValue(
				(staffSelect && staffSelect.value) || pendingRestoredStaff || '',
				anonMode
			),
			source_mode: (sourceModeSelect && sourceModeSelect.value) || 'cycle',
			source: srcVal,
			referrer: anonMode ? '' : (referrerInput && referrerInput.value.trim()) || '',
			receiving_company: (companyInput && companyInput.value.trim()) || '',
		}
	}

	const FALLBACK_GROUP_FILTER_MAP = {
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

	function classifyOverviewSource(rawValue) {
		if (window.cskhP2Api && typeof window.cskhP2Api.classifySourceFilter === 'function') {
			return window.cskhP2Api.classifySourceFilter(rawValue, overviewLeadSources)
		}
		const clean = String(rawValue || '').trim()
		if (!clean) {
			return { kind: null, value: '', source: '', source_group: '', source_detail: '' }
		}
		const low = clean.toLowerCase()
		if (FALLBACK_GROUP_FILTER_MAP[low]) {
			const code = FALLBACK_GROUP_FILTER_MAP[low]
			return { kind: 'group', value: code, source: code, source_group: code, source_detail: '' }
		}
		const folded = clean
			.replace(/đ/g, 'd')
			.replace(/Đ/g, 'D')
			.normalize('NFKD')
			.replace(/[\u0300-\u036f]/g, '')
			.replace(/[^a-zA-Z0-9\s_]/g, ' ')
			.toLowerCase()
			.replace(/\s+/g, ' ')
			.trim()
		if (FALLBACK_GROUP_FILTER_MAP[folded]) {
			const code = FALLBACK_GROUP_FILTER_MAP[folded]
			return { kind: 'group', value: code, source: code, source_group: code, source_detail: '' }
		}
		for (let i = 0; i < overviewLeadSources.length; i += 1) {
			const it = overviewLeadSources[i]
			const nm = String((it && (it.source_name || it.name)) || '').trim()
			if (nm && nm.toLowerCase() === low) {
				if (it.is_default_group_source === true || it.is_default === true) {
					const code = String(it.source_group || 'other').trim() || 'other'
					return { kind: 'group', value: code, source: code, source_group: code, source_detail: '' }
				}
				return { kind: 'detail', value: nm, source: nm, source_group: '', source_detail: nm }
			}
		}
		return { kind: 'detail', value: clean, source: clean, source_group: '', source_detail: clean }
	}

	function buildCanonicalFilterParams(rawFilters) {
		const f = rawFilters || readOverviewFilters()
		const srcMode = f.source_mode || 'cycle'
		const srcVal = f.source || ''
		const srcFields =
			window.cskhP2Api && typeof window.cskhP2Api.buildReportingSourceParams === 'function'
				? window.cskhP2Api.buildReportingSourceParams(srcVal, srcMode, overviewLeadSources)
				: (function () {
						const cl = classifyOverviewSource(srcVal)
						const grp = cl.kind === 'group' ? cl.source_group : ''
						const det = cl.kind === 'detail' ? cl.source_detail : ''
						return {
							source_mode: srcMode,
							source: cl.source,
							source_group: grp,
							source_detail: det,
							cycle_source_group: srcMode === 'original' ? '' : grp,
							cycle_source_detail: srcMode === 'original' ? '' : det,
							initial_source_group: srcMode === 'original' ? grp : '',
							initial_source_detail: srcMode === 'original' ? det : '',
						}
					})()
		return Object.assign(
			{
				date_from: f.date_from || '',
				date_to: f.date_to || '',
				team: f.team || '',
				staff: f.staff || '',
				referrer: f.referrer || '',
				receiving_company: f.receiving_company || '',
			},
			srcFields
		)
	}

	function syncUrlSearchParams(stateObj) {
		try {
			const url = new URL(window.location.href)
			const keys = [
				'period',
				'date_from',
				'date_to',
				'team',
				'staff',
				'source_mode',
				'source',
				'referrer',
				'receiving_company',
				'drill_metric',
				'drill_staff',
				'drill_label',
			]
			keys.forEach(function (k) {
				const v = stateObj[k]
				if (v !== undefined && v !== null && String(v) !== '') {
					url.searchParams.set(k, String(v))
				} else {
					url.searchParams.delete(k)
				}
			})
			window.history.replaceState(null, '', url.pathname + url.search)
		} catch (e) {
			/* ignore history errors */
		}
	}

	function persistOverviewFilters() {
		const f = readOverviewFilters()
		const fullState = Object.assign({}, f, {
			drill_metric: activeDrillMetric || '',
			drill_staff: activeDrillStaff || '',
			drill_label: activeDrillLabel || '',
		})
		if (cskh.savePersistedFilters) {
			cskh.savePersistedFilters(OVERVIEW_FILTER_KEY, fullState, false)
		}
		syncUrlSearchParams(fullState)
	}

	function restoreOverviewFilters() {
		const def30 = computePresetDateRange('30d')
		const defaults = {
			period: '30d',
			date_from: def30.date_from,
			date_to: def30.date_to,
			team: '',
			staff: '',
			source_mode: 'cycle',
			source: '',
			referrer: '',
			receiving_company: '',
			drill_metric: '',
			drill_staff: '',
			drill_label: '',
		}
		let saved = cskh.loadPersistedFilters
			? cskh.loadPersistedFilters(OVERVIEW_FILTER_KEY, defaults)
			: Object.assign({}, defaults)

		// URL query parameters override sessionStorage if present
		try {
			const params = new URLSearchParams(window.location.search)
			Object.keys(defaults).forEach(function (k) {
				if (params.has(k)) {
					saved[k] = params.get(k) || ''
				}
			})
		} catch (e) {
			/* ignore */
		}

		updatePresetButtonsUI(saved.period || '30d')
		if (dateFromInput) dateFromInput.value = saved.date_from || def30.date_from
		if (dateToInput) dateToInput.value = saved.date_to || def30.date_to
		if (sourceModeSelect && saved.source_mode) sourceModeSelect.value = saved.source_mode
		if (sourceInput) sourceInput.value = saved.source || ''
		pendingRestoredSource = saved.source || ''
		if (quickSourceSelect) {
			const clSaved = classifyOverviewSource(saved.source || '')
			quickSourceSelect.value = clSaved.source || ''
		}
		const anonMode = isBodAnonymizedMode()
		if (referrerInput) {
			if (anonMode) {
				referrerInput.value = ''
				if (referrerInput.parentNode) referrerInput.parentNode.hidden = true
			} else if (saved.referrer) {
				referrerInput.value = saved.referrer
			}
		}
		if (companyInput && saved.receiving_company) companyInput.value = saved.receiving_company
		pendingRestoredTeam = saved.team || ''
		pendingRestoredStaff = sanitizeStaffFilterValue(saved.staff || '', anonMode)
		activeDrillMetric = saved.drill_metric || ''
		activeDrillStaff = sanitizeStaffFilterValue(saved.drill_staff || '', anonMode)
		activeDrillLabel = saved.drill_label || ''
		return saved
	}

	async function triggerMarketingExcelExport(exportTarget, extraParams, btnEl) {
		const alertBox = document.getElementById('care-accept-alert')
		if (alertBox) cskh.clear(alertBox)
		if (btnEl) btnEl.disabled = true
		try {
			const canonical = buildCanonicalFilterParams(readOverviewFilters())
			const extra = Object.assign({}, extraParams || {})
			if (extra.staff_row) {
				extra.staff_row = sanitizeStaffFilterValue(extra.staff_row, isBodAnonymizedMode())
			}
			const payload = Object.assign(
				{},
				canonical,
				{
					export_target: exportTarget || 'overview_per_cskh',
				},
				extra
			)
			const res = await cskh.post('crm_cskh.api.marketing_crm.export_marketing_excel', payload)
			if (res && res.download_url) {
				const link = document.createElement('a')
				link.href = res.download_url
				if (res.file_name) link.setAttribute('download', res.file_name)
				document.body.appendChild(link)
				link.click()
				link.remove()
				cskh.toast('success', 'Đã xuất và tải tệp Excel (.xlsx): ' + (res.file_name || exportTarget))
			}
			return res
		} catch (err) {
			cskh.renderError(alertBox, err)
		} finally {
			if (btnEl) btnEl.disabled = false
		}
	}

	function normalizeRateMetric(rObj) {
		if (!rObj || typeof rObj !== 'object') {
			return {
				numerator: 0,
				denominator: 0,
				value: null,
				pct: null,
				is_finalized: false,
				status: 'insufficient_data',
				display_vi: 'Chưa xác định',
			}
		}
		const num = Number(rObj.numerator || 0)
		const hasDen = rObj.denominator !== undefined && rObj.denominator !== null
		const den = hasDen ? Number(rObj.denominator) : null
		let val = rObj.value !== undefined && rObj.value !== null ? Number(rObj.value) : null
		if (val === null && rObj.rate !== undefined && rObj.rate !== null) {
			val = Number(rObj.rate)
		}
		let pct = rObj.pct !== undefined && rObj.pct !== null ? Number(rObj.pct) : null
		if (pct === null && rObj.percent !== undefined && rObj.percent !== null) {
			pct = Number(rObj.percent)
		}
		if (pct === null && val !== null && !Number.isNaN(val)) {
			pct = Math.round(val * 10000) / 100
		}
		if (val === null && pct !== null && !Number.isNaN(pct)) {
			val = Math.round((pct / 100) * 1000000) / 1000000
		}
		if (
			(hasDen && den <= 0) ||
			rObj.status === 'insufficient_data' ||
			pct === null ||
			Number.isNaN(pct) ||
			val === null ||
			Number.isNaN(val)
		) {
			return {
				numerator: num,
				denominator: 0,
				value: null,
				pct: null,
				is_finalized: false,
				status: 'insufficient_data',
				display_vi: 'Chưa xác định',
			}
		}
		const isFinalized = rObj.is_finalized !== undefined ? Boolean(rObj.is_finalized) : true
		const rawDisplay = rObj.display_vi ? String(rObj.display_vi).trim() : ''
		let displayVi = rawDisplay || pct.toFixed(1) + '%'
		if (!isFinalized && displayVi.indexOf('Tạm tính') === -1) {
			displayVi = displayVi + ' (Tạm tính)'
		}
		return {
			numerator: num,
			denominator: hasDen ? den : null,
			value: val,
			pct: pct,
			is_finalized: isFinalized,
			status: rObj.status || (isFinalized ? 'ok' : 'provisional_unconcluded'),
			display_vi: displayVi,
		}
	}

	function computeClientRateMetric(numerator, denominator, isFinalized) {
		const num = Number(numerator || 0)
		const den = Number(denominator || 0)
		const finalized = isFinalized !== undefined ? Boolean(isFinalized) : true
		if (den <= 0) {
			return {
				numerator: num,
				denominator: 0,
				value: null,
				pct: null,
				is_finalized: false,
				status: 'insufficient_data',
				display_vi: 'Chưa xác định',
			}
		}
		const val = Math.round((num / den) * 1000000) / 1000000
		const pct = Math.round(((num * 100) / den) * 100) / 100
		const displayVi = pct.toFixed(1) + '%' + (finalized ? '' : ' (Tạm tính)')
		return {
			numerator: num,
			denominator: den,
			value: val,
			pct: pct,
			is_finalized: finalized,
			status: finalized ? 'ok' : 'provisional_unconcluded',
			display_vi: displayVi,
		}
	}

	function normalizeCanonicalMarketingOverview(ovRes, cohortRes, filters) {
		if (!ovRes || !ovRes.summary_cards) return ovRes
		const cards = ovRes.summary_cards || {}
		const cardVal = function (k) {
			const c = cards[k]
			return c && typeof c === 'object' && 'value' in c ? Number(c.value || 0) : Number(c || 0)
		}
		const cTotals = (cohortRes && cohortRes.cohort_totals) || {}
		const cRates = (cohortRes && cohortRes.rates) || {}
		const cycConv = ovRes.cycle_conversion || {}

		// Index placement cohort rows by placement-time owner (`owner_at_placement`)
		const anonPayload = Boolean(
			ovRes.allow_pii === false || ovRes.pii_redacted === true || !caps.pii
		)
		const cohortByPlacementOwner = {}
		const normalizedCohortRows = ((cohortRes && cohortRes.per_cskh_cohort_rows) || []).map(function (cr) {
			const ownerAtPlc = cr.owner_at_placement || cr.staff_user || ''
			const rowAnon = Boolean(cr.is_anonymized || anonPayload || isAnonymousStaffCode(ownerAtPlc))
			const normRow = Object.assign({}, cr, {
				owner_at_placement: ownerAtPlc,
				staff_user: ownerAtPlc,
				staff_name: cr.staff_name || (rowAnon && ownerAtPlc ? 'Nhân sự ' + ownerAtPlc : ownerAtPlc),
				is_anonymized: rowAnon,
				N: Number(cr.N || 0),
				A: Number(cr.A || 0),
				B: Number(cr.B || 0),
				C: Number(cr.C || 0),
				D: Number(cr.D || 0),
				concluded_count: Number(
					cr.concluded_count !== undefined ? cr.concluded_count : Number(cr.A || 0) + Number(cr.B || 0)
				),
				reconciled: Boolean(cr.reconciled),
				concluded_coverage_rate: normalizeRateMetric(cr.concluded_coverage_rate),
				pass_rate_among_concluded: normalizeRateMetric(cr.pass_rate_among_concluded),
				full_cohort_retention_rate: normalizeRateMetric(cr.full_cohort_retention_rate),
			})
			if (ownerAtPlc) {
				cohortByPlacementOwner[ownerAtPlc] = normRow
			}
			return normRow
		})

		const seenStaff = {}
		const rawStaffRows = (ovRes.per_cskh_rows || []).slice()
		rawStaffRows.forEach(function (r) {
			const u = r.staff_user || r.staff || r.user || ''
			if (u) seenStaff[u] = true
		})
		normalizedCohortRows.forEach(function (cr) {
			const ou = cr.owner_at_placement
			if (ou && !seenStaff[ou]) {
				seenStaff[ou] = true
				rawStaffRows.push({
					staff: ou,
					staff_user: ou,
					staff_name: cr.staff_name || ou,
					is_anonymized: Boolean(cr.is_anonymized || anonPayload),
					new_placements_in_period: cr.N,
					cohort_n: cr.N,
					cohort_a: cr.A,
					cohort_b: cr.B,
					cohort_c: cr.C,
					cohort_d: cr.D,
					cohort_pass_rate_among_concluded: cr.pass_rate_among_concluded,
					cohort_full_retention_rate: cr.full_cohort_retention_rate,
				})
			}
		})

		const perStaff = rawStaffRows.map(function (r) {
			const u = r.staff_user || r.staff || r.user || ''
			const cr = cohortByPlacementOwner[u] || null
			const rowAnon = Boolean(
				r.is_anonymized || (cr && cr.is_anonymized) || anonPayload || isAnonymousStaffCode(u)
			)
			const passedIv = Number(r.interviews_attended_passed_in_period || 0)
			const failedIv = Number(r.interviews_attended_failed_in_period || 0)
			const cohPassRate = cr
				? cr.pass_rate_among_concluded
				: normalizeRateMetric(r.cohort_pass_rate_among_concluded)
			const cohFullRate = cr
				? cr.full_cohort_retention_rate
				: normalizeRateMetric(r.cohort_full_retention_rate)
			const cohCovRate = cr
				? cr.concluded_coverage_rate
				: normalizeRateMetric(r.concluded_coverage_rate)
			const cohN = cr ? cr.N : Number(r.cohort_n !== undefined ? r.cohort_n : r.new_placements_in_period || 0)
			const cohA = cr ? cr.A : Number(r.cohort_a || 0)
			const cohB = cr ? cr.B : Number(r.cohort_b || 0)
			const cohC = cr ? cr.C : Number(r.cohort_c || 0)
			const cohD = cr ? cr.D : Number(r.cohort_d || 0)
			return {
				user: u,
				owner_at_placement: (cr && cr.owner_at_placement) || u,
				full_name:
					r.staff_name ||
					r.full_name ||
					(cr && cr.staff_name) ||
					(rowAnon && u ? 'Nhân sự ' + u : u),
				is_anonymized: rowAnon,
				team: r.team || '',
				active_cycles: Number(r.active_cycles_now || 0),
				cycles_opened: Number(r.cycles_opened_in_period || 0),
				uncontacted_cycles: Number(r.uncontacted_active_cycles_now || 0),
				distinct_workers_contacted: Number(
					r.distinct_workers_contacted_in_period !== undefined
						? r.distinct_workers_contacted_in_period
						: r.contact_logs_in_period || 0
				),
				recorded_attempts: Number(r.contact_logs_in_period || 0),
				connected_attempts: Number(r.connected_logs_in_period || 0),
				due_overdue_tasks: Number(r.tasks_overdue_now || 0),
				tasks_due_in_period: Number(r.tasks_due_in_period || 0),
				interviews_scheduled: Number(r.interviews_scheduled_in_period || 0),
				interviews_actual: passedIv,
				interviews_failed: failedIv,
				joining_scheduled: Number(r.joining_appointments_in_period || 0),
				placements_actual: cr ? cr.N : Number(r.new_placements_in_period || 0),
				tracking_active: Number(r.monitoring_milestone_now || 0),
				due_unverified: Number(r.verification_due_now || 0),
				achieved_over_7_days: Number(r.milestones_confirmed_in_period || 0),
				resigned_before_milestone: Number(r.resigned_before_milestone_in_period || 0),
				cohort_n: cohN,
				cohort_a: cohA,
				cohort_b: cohB,
				cohort_c: cohC,
				cohort_d: cohD,
				cohort_concluded_coverage_rate: cohCovRate,
				cohort_pass_rate_among_concluded: cohPassRate,
				cohort_full_retention_rate: cohFullRate,
				cohort_pass_rate_pct: cohPassRate.pct,
				cohort_full_rate_pct: cohFullRate.pct,
				cohort_pass_rate_display_vi: cohPassRate.display_vi,
				cohort_full_rate_display_vi: cohFullRate.display_vi,
			}
		})

		const convRate = normalizeRateMetric(cycConv.conversion_rate)
		const placeRate = normalizeRateMetric(cycConv.cycle_to_placement_rate)
		const covRate = normalizeRateMetric(cRates.concluded_coverage_rate)
		const passRate = normalizeRateMetric(cRates.pass_rate_among_concluded)
		const fullRate = normalizeRateMetric(cRates.full_cohort_retention_rate)
		const onTimeRate = normalizeRateMetric(
			cards.on_time_task_completion_rate && cards.on_time_task_completion_rate.value
		)

		return {
			canonical: true,
			filters: filters || {},
			filter_echo: ovRes.filter_echo || {},
			filter_options: ovRes.filter_options || null,
			allow_pii: ovRes.allow_pii !== undefined ? Boolean(ovRes.allow_pii) : Boolean(caps.pii),
			pii_redacted: Boolean(ovRes.pii_redacted || anonPayload),
			current_stock: {
				active_cycles: cardVal('active_cycles_now'),
				uncontacted_cycles: cardVal('uncontacted_active_cycles_now'),
				due_overdue_tasks: cardVal('tasks_overdue_now'),
				tracking_active: cardVal('monitoring_milestone_now'),
				due_unverified: cardVal('verification_due_now'),
				active_working_gt7d_now: cardVal('active_working_gt7d_now'),
			},
			in_period: {
				new_workers_in_period: cardVal('new_workers_in_period'),
				cycles_opened_in_period: cardVal('cycles_opened_in_period'),
				distinct_workers_contacted: cardVal('distinct_workers_contacted_in_period'),
				recorded_attempts: cardVal('contact_logs_in_period'),
				connected_attempts: cardVal('connected_logs_in_period'),
				tasks_due_in_period: cardVal('tasks_due_in_period'),
				on_time_task_completion_rate: onTimeRate,
				interviews_scheduled: cardVal('interviews_scheduled_in_period'),
				interviews_actual: cardVal('interviews_attended_passed_in_period'),
				joining_scheduled: cardVal('joining_appointments_in_period'),
				placements_actual: cardVal('new_placements_in_period'),
				achieved_over_7_days: cardVal('milestones_confirmed_in_period'),
				resigned_before_milestone: cardVal('resigned_before_milestone_in_period'),
			},
			cycle_conversion: {
				total_cycles_opened: Number(cycConv.total_cycles_opened || 0),
				placed_count: Number(cycConv.placed_count || 0),
				cycles_reached_gt7d: Number(cycConv.cycles_reached_gt7d || 0),
				still_in_progress_cycles: Number(cycConv.still_in_progress_cycles || 0),
				closed_without_gt7d_cycles: Number(cycConv.closed_without_gt7d_cycles || 0),
				conversion_rate: convRate,
				cycle_to_placement_rate: placeRate,
				conversion_rate_pct: convRate.pct,
				conversion_rate_display_vi: convRate.display_vi,
				cycle_to_placement_pct: placeRate.pct,
				cycle_to_placement_display_vi: placeRate.display_vi,
			},
			cohort_retention: {
				attribution_rule: (cohortRes && cohortRes.attribution_rule) || 'owner_at_placement',
				total_placed_n: Number(cTotals.N || 0),
				group_a_achieved_over_7_days: Number(cTotals.A || 0),
				group_b_left_before_over_7_days: Number(cTotals.B || 0),
				group_c_tracking_not_due: Number(cTotals.C || 0),
				group_d_due_unverified: Number(cTotals.D || 0),
				concluded_count: Number(
					cTotals.concluded_count !== undefined
						? cTotals.concluded_count
						: Number(cTotals.A || 0) + Number(cTotals.B || 0)
				),
				reconciled: Boolean(cTotals.reconciled),
				concluded_coverage_rate: covRate,
				pass_rate_among_concluded: passRate,
				full_cohort_retention_rate: fullRate,
				verification_coverage_pct: covRate.pct,
				verification_coverage_display_vi: covRate.display_vi,
				over_7_rate_on_verified_pct: passRate.pct,
				over_7_rate_on_verified_display_vi: passRate.display_vi,
				full_cohort_retention_pct: fullRate.pct,
				full_cohort_retention_display_vi: fullRate.display_vi,
				per_cskh_cohort_rows: normalizedCohortRows,
			},
			per_staff: perStaff,
			by_source_rows: (ovRes.by_source_rows || []).map(function (sr) {
				return Object.assign({}, sr, {
					cycle_to_placement_rate: normalizeRateMetric(sr.cycle_to_placement_rate),
				})
			}),
			funnel_steps: ovRes.funnel_steps || [],
			upcoming_interviews: ovRes.upcoming_interviews || [],
			workday_monitoring_list: ovRes.workday_monitoring_list || [],
			recent_contact_logs: ovRes.recent_contact_logs || [],
		}
	}

	function populateFilterOptions(filterOptions, currentFilters, allowPiiFlag) {
		if (!filterOptions) return
		const anonMode = isBodAnonymizedMode(allowPiiFlag)
		if (teamSelect) {
			const prevTeam = currentFilters.team || pendingRestoredTeam || teamSelect.value
			cskh.clear(teamSelect)
			teamSelect.appendChild(el('option', { value: '', text: t('All') }))
			;(filterOptions.teams || []).forEach(function (tm) {
				const rawTeamLbl = String((tm && (tm.label || tm.team)) || '')
				const safeTeamLbl =
					anonMode && rawTeamLbl.indexOf('@') >= 0 ? String((tm && tm.team) || '') : rawTeamLbl
				teamSelect.appendChild(el('option', { value: tm.team, text: safeTeamLbl }))
			})
			if (prevTeam) teamSelect.value = prevTeam
			pendingRestoredTeam = ''
		}
		if (staffSelect) {
			const prevStaff = sanitizeStaffFilterValue(
				currentFilters.staff || pendingRestoredStaff || staffSelect.value,
				anonMode
			)
			const staffList = filterOptions.staff || []
			cskh.clear(staffSelect)
			staffSelect.appendChild(
				el('option', {
					value: '',
					text: anonMode
						? 'Tất cả mã nhân sự (' + staffList.length + ')'
						: 'Tất cả nhân viên CSKH (' + staffList.length + ')',
				})
			)
			const validValues = {}
			staffList.forEach(function (st, idx) {
				const info = formatStaffDisplayInfo(
					st && (st.user || st.staff_user || st.staff),
					st && (st.full_name || st.staff_name || st.display_name),
					st && st.is_anonymized,
					anonMode,
					idx
				)
				if (!info.filterValue) return
				validValues[info.filterValue] = true
				const optLabel = info.isAnon
					? info.label
					: 'CSKH: ' +
						(info.label && info.label !== info.filterValue
							? info.label + ' (' + info.filterValue + ')'
							: info.filterValue)
				staffSelect.appendChild(el('option', { value: info.filterValue, text: optLabel }))
			})
			if (prevStaff && validValues[prevStaff]) {
				staffSelect.value = prevStaff
			} else if (!prevStaff) {
				staffSelect.value = ''
			}
			pendingRestoredStaff = ''
		}
		if (referrerInput && referrerInput.parentNode) {
			referrerInput.parentNode.hidden = anonMode
			if (anonMode) referrerInput.value = ''
		}
		function hydrateQuickSourceAndDatalist(catalogRows) {
			const mergedCatalog = []
			const seenCat = {}
			;[].concat(filterOptions.lead_sources || [], catalogRows || []).forEach(function (raw) {
				if (!raw) return
				const norm =
					window.cskhP2Api && typeof window.cskhP2Api.normalizeLeadSource === 'function'
						? window.cskhP2Api.normalizeLeadSource(raw)
						: {
								source_name: String(raw.source_name || raw.name || raw || '').trim(),
								source_group: String(raw.source_group || 'other').trim() || 'other',
								source_group_label:
									raw.source_group_label_vi ||
									raw.source_group_label ||
									SOURCE_LABELS[raw.source_group] ||
									'Nguồn khác',
								is_default: Boolean(raw.is_default_group_source || raw.is_default),
								is_default_group_source: Boolean(raw.is_default_group_source || raw.is_default),
							}
				if (!norm || !norm.source_name) return
				const key = norm.source_name.toLowerCase()
				if (seenCat[key]) return
				seenCat[key] = true
				mergedCatalog.push(norm)
			})
			overviewLeadSources = mergedCatalog

			if (quickSourceSelect) {
				const prevRaw =
					(sourceInput && sourceInput.value.trim()) ||
					quickSourceSelect.value ||
					pendingRestoredSource ||
					''
				const prevCl = classifyOverviewSource(prevRaw)
				const wantVal = prevCl.source || prevRaw
				cskh.clear(quickSourceSelect)
				quickSourceSelect.appendChild(el('option', { value: '', text: 'Tất cả nguồn khai thác' }))
				const groupSpecs = [
					['facebook_ads', 'Nguồn: Facebook Ads'],
					['tiktok_ads', 'Nguồn: TikTok Ads'],
					['ctv_referral', 'Nguồn: CTV giới thiệu'],
					['resigned_recare', 'Nguồn: NLĐ cũ chăm lại'],
					['self_sourced', 'Nguồn: CSKH tự khai thác'],
					['other', 'Nguồn: Nguồn khác'],
				]
				const groupOptGroup = el('optgroup', { label: 'Nhóm nguồn báo cáo' })
				groupSpecs.forEach(function (pair) {
					groupOptGroup.appendChild(el('option', { value: pair[0], text: pair[1] }))
				})
				quickSourceSelect.appendChild(groupOptGroup)

				const manualSources = mergedCatalog.filter(function (s) {
					return !s.is_default && !s.is_default_group_source && classifyOverviewSource(s.source_name).kind === 'detail'
				})
				if (manualSources.length) {
					const detailOptGroup = el('optgroup', { label: 'Nguồn khai thác chi tiết' })
					manualSources.forEach(function (s) {
						const grpLbl = SOURCE_LABELS[s.source_group] || s.source_group_label || 'Nguồn khác'
						detailOptGroup.appendChild(
							el('option', {
								value: s.source_name,
								text: s.source_name + ' (' + grpLbl + ')',
							})
						)
					})
					quickSourceSelect.appendChild(detailOptGroup)
				}
				if (wantVal) {
					const exists = Array.prototype.some.call(quickSourceSelect.options || [], function (o) {
						return o.value === wantVal
					})
					if (!exists) {
						quickSourceSelect.appendChild(el('option', { value: wantVal, text: wantVal }))
					}
					quickSourceSelect.value = wantVal
				}
				pendingRestoredSource = ''
			}

			const srcList = document.getElementById('mkt-sources-datalist')
			if (srcList) {
				cskh.clear(srcList)
				const seenSources = {}
				;[].concat(filterOptions.sources || [], mergedCatalog.map(function (s) { return s.source_name })).forEach(function (s) {
					if (!s || seenSources[String(s).toLowerCase()]) return
					seenSources[String(s).toLowerCase()] = true
					srcList.appendChild(el('option', { value: s }))
				})
			}
		}

		hydrateQuickSourceAndDatalist([])
		if (window.cskhP2Api && cskhP2Api.loadSourceCatalogSafe) {
			cskhP2Api.loadSourceCatalogSafe().then(function (cat) {
				hydrateQuickSourceAndDatalist((cat && cat.items) || [])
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

	async function openInlineRecordDrawer(workItemId) {
		const drawer = document.getElementById('mkt-record-drawer')
		const alertBox = document.getElementById('care-accept-alert')
		if (!drawer || !caps.pii || !workItemId) return
		cskh.clear(drawer)
		drawer.hidden = false
		drawer.appendChild(el('p', { class: 'cskh-loading', text: t('Loading...') }))
		drawer.scrollIntoView({ behavior: 'smooth', block: 'nearest' })

		try {
			const prof = await cskh.get('crm_cskh.api.marketing_crm.worker_profile', {
				work_item: workItemId,
			})
			cskh.clear(drawer)
			const w = (prof && prof.worker) || {}
			const cur = (prof && prof.current_cycle) || {}
			const pCaps = (prof && prof.capabilities) || {}
			const isAdminUser = Boolean(cskh.capabilities() && cskh.capabilities().admin)
			const canInlineTransfer =
				Boolean(pCaps.can_transfer_owner) &&
				((String(cur.status || '') === 'queued' && isAdminUser) ||
					['assigned', 'in_progress', 'on_hold'].indexOf(String(cur.status || '')) >= 0)
			let xferCandidates = []
			if (canInlineTransfer && cur.work_item) {
				try {
					const xferRes = await cskh.get('crm_cskh.api.ownership_ui.transfer_assignees', {
						work_item: cur.work_item,
						campaign: cur.campaign || '',
					})
					xferCandidates = (xferRes && xferRes.items) || []
				} catch (_xferErr) {
					xferCandidates = []
				}
			}
			const xferTargetSelect = el('select', { class: 'cskh-select' }, [
				el('option', { value: '', text: t('Select...') }),
			])
			xferCandidates.forEach(function (cand) {
				if (cand.user === cur.assigned_to) return
				xferTargetSelect.appendChild(
					el('option', {
						value: cand.user,
						text: (cand.full_name || cand.user) + ' (' + cand.user + ')',
					})
				)
			})
			const xferReasonInput = el('input', {
				class: 'cskh-input',
				type: 'text',
				placeholder: t('Reason'),
			})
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

			persistOverviewFilters()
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
													'crm_cskh.api.marketing_crm.lifecycle_action',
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
					canInlineTransfer && cur.work_item
						? el('div', { class: 'cskh-panel', style: 'margin-top: 10px;' }, [
								el('strong', { text: t('Transfer the ownership') }),
								el('div', { class: 'cskh-form-grid', style: 'margin-top: 8px;' }, [
									el('label', { class: 'cskh-field' }, [
										el('span', { text: t('New owner') }),
										xferTargetSelect,
									]),
									el('label', { class: 'cskh-field' }, [
										el('span', { text: t('Reason') }),
										xferReasonInput,
									]),
								]),
								el('div', { class: 'cskh-actions', style: 'margin-top: 8px;' }, [
									el('button', {
										type: 'button',
										class: 'cskh-btn is-primary is-small',
										text: t('Transfer owner'),
										onclick: async function () {
											const toUser = (xferTargetSelect.value || '').trim()
											const rTxt = (xferReasonInput.value || '').trim()
											if (!toUser) {
												cskh.alert(
													alertBox,
													'warning',
													t('Select the new owner of the work item.')
												)
												return
											}
											if (rTxt.length < 3) {
												cskh.alert(
													alertBox,
													'warning',
													t('A reason is required to transfer or revoke an ownership.')
												)
												return
											}
											try {
												await cskh.post(
													'crm_cskh.api.marketing_crm.transfer_care_cycle',
													{
														work_item: cur.work_item,
														to_user: toUser,
														reason: rTxt,
														request_id: 'ui-ov-xfer-' + cskh.uuid(),
													}
												)
												cskh.toast('success', t('Transferred') + ': ' + cur.work_item)
												await load()
												try {
													await openInlineRecordDrawer(cur.work_item)
												} catch (_closeErr) {
													drawer.hidden = true
													cskh.clear(drawer)
												}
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

	async function openConstituentDrilldown(metricKey, staffUser, labelText, opts) {
		const card = document.getElementById('mkt-drilldown-card')
		const alertBox = document.getElementById('care-accept-alert')
		if (!card) return
		const anonMode = isBodAnonymizedMode()
		const safeStaff = sanitizeStaffFilterValue(staffUser, anonMode)
		activeDrillMetric = metricKey
		activeDrillStaff = safeStaff
		activeDrillLabel = labelText || metricKey
		persistOverviewFilters()

		cskh.clear(card)
		card.hidden = false
		card.appendChild(el('p', { class: 'cskh-loading', text: t('Loading...') }))
		if (!opts || opts.scroll !== false) {
			card.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
		}

		try {
			const filters = readOverviewFilters()
			const canonical = buildCanonicalFilterParams(filters)
			const query = Object.assign({}, canonical, {
				metric_key: metricKey,
				staff_row: safeStaff,
				search: anonMode ? '' : activeDrillSearch || '',
				page: 1,
				page_size: 50,
			})
			let res = await cskh
				.get('crm_cskh.api.marketing_crm.get_marketing_drilldown', query)
				.catch(function () {
					return null
				})
			if (!res || !Array.isArray(res.items)) {
				const fallbackQuery = Object.assign({}, filters, {
					metric_key: metricKey,
					page: 1,
					page_size: 50,
				})
				if (safeStaff) fallbackQuery.staff = safeStaff
				res = await cskh.get('crm_cskh.api.worker_marketing_ui.constituent_records', fallbackQuery)
			}
			cskh.clear(card)
			const resAnon = Boolean(anonMode || (res && res.allow_pii === false))

			// Quick status/metric filter pills inside drill-down (matches localhost:3005 Quản lý SĐT & Tiến trình pills)
			const pillSpecs = [
				['cycles_opened_in_period', 'Tổng SĐT giao (Kỳ)', false],
				['active_cycles_now', 'Đang chăm (Tồn)', false],
				['uncontacted_active_cycles_now', 'Chưa liên hệ (Tồn)', false],
				['distinct_workers_contacted_in_period', 'Đã liên hệ (Kỳ)', false],
				['tasks_overdue_now', 'Trễ hẹn gọi lại', false],
				['interviews_scheduled_in_period', 'Hẹn phỏng vấn', false],
				['new_placements_in_period', 'Nhận việc thực tế', false],
				['monitoring_milestone_now', 'Đang làm (1–7 ngày)', false],
				['verification_due_now', 'Chờ xác minh ≥8 ngày', false],
				['milestones_confirmed_in_period', 'Đi làm > 7 ngày (≥8 ngày)', true],
				['resigned_before_milestone_in_period', 'Đã nghỉ (Chăm lại)', false],
			]
			const pillsBar = el('div', { class: 'mkt-drill-pills' })
			pillSpecs.forEach(function (ps) {
				const pKey = ps[0]
				const pLabel = ps[1]
				const isEm = ps[2]
				const isCur = activeDrillMetric === pKey
				pillsBar.appendChild(
					el('button', {
						type: 'button',
						class:
							'mkt-drill-pill' +
							(isEm ? ' is-emerald' : '') +
							(isCur ? ' is-active' : ''),
						text: pLabel,
						onclick: function () {
							openConstituentDrilldown(pKey, activeDrillStaff, pLabel)
						},
					})
				)
			})
			card.appendChild(pillsBar)

			const searchInput = el('input', {
				id: 'mkt-drilldown-search',
				class: 'cskh-input',
				type: 'text',
				value: resAnon ? '' : activeDrillSearch || '',
				placeholder: 'Tìm nhanh theo Tên NLĐ, SĐT, KCN/Nhà máy, CTV...',
				style: 'max-width: 280px;',
			})
			const searchBtn = el('button', {
				type: 'button',
				class: 'cskh-btn is-small',
				text: t('Search'),
				onclick: function () {
					activeDrillSearch = (searchInput && searchInput.value.trim()) || ''
					openConstituentDrilldown(metricKey, safeStaff, labelText, { scroll: false })
				},
			})
			const exportDrillBtn = el('button', {
				id: 'mkt-export-drilldown-xlsx',
				type: 'button',
				class: 'cskh-btn is-primary is-small',
				text: '⬇ Xuất Excel danh sách (.xlsx)',
				onclick: function () {
					triggerMarketingExcelExport(
						'drilldown',
						{
							metric_key: metricKey,
							staff_row: safeStaff,
							search: resAnon ? '' : activeDrillSearch || '',
						},
						exportDrillBtn
					)
				},
			})
			const staffSuffix = safeStaff
				? resAnon
					? ' (Nhân sự ' + safeStaff + ')'
					: ' (' + safeStaff + ')'
				: ''
			const headerControls = []
			if (!resAnon) {
				headerControls.push(searchInput, searchBtn)
			}
			headerControls.push(
				exportDrillBtn,
				el('button', {
					type: 'button',
					class: 'cskh-btn is-small',
					text: t('Close constituent list'),
					onclick: function () {
						activeDrillMetric = ''
						activeDrillStaff = ''
						activeDrillLabel = ''
						activeDrillSearch = ''
						persistOverviewFilters()
						card.hidden = true
						cskh.clear(card)
					},
				})
			)

			const headerRow = el(
				'div',
				{
					class: 'cskh-actions',
					style: 'justify-content: space-between; align-items: center; margin-bottom: 10px; flex-wrap: wrap; gap: 8px;',
				},
				[
					el('div', {}, [
						el('h3', {
							style: 'margin: 0; font-size: 16px;',
							text:
								(resAnon
									? 'Danh sách hồ sơ ẩn danh cấu thành: '
									: 'Danh sách SĐT & Tiến trình cấu thành: ') +
								(labelText || metricKey) +
								staffSuffix +
								' — ' +
								number(res.total || 0) +
								' hồ sơ',
						}),
					]),
					el('div', { class: 'cskh-actions' }, headerControls),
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
			persistOverviewFilters()
			const returnUrl = window.location.pathname + window.location.search
			items.forEach(function (item, idx) {
				const over7 = Boolean(
					(item.milestone_achieved || item.over_7_days_achieved) && Number(item.confirmed_workdays || 0) >= 8
				)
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
				const displayName =
					item.worker_name || item.display_name || item.worker_code || item.lead || '#' + (idx + 1)
				const natPhone = item.primary_phone || item.national_phone || ''
				const cycSourceRaw = item.cycle_source_group || item.cycle_source || ''
				const cycSource = SOURCE_LABELS[cycSourceRaw] || cycSourceRaw || '—'
				const recCompany =
					[
						item.receiving_company || item.target_factory,
						item.industrial_zone || item.target_industrial_zone,
					]
						.filter(Boolean)
						.join(' · ') ||
					item.campaign_title ||
					item.campaign ||
					'—'
				const ownerText =
					item.current_owner || item.assigned_to || item.owner_at_placement || item.attributed_user || '—'
				const expectedJoin = item.expected_joining_date || item.expected_join_date || ''
				const expectedSummary =
					[
						item.interview_date ? 'PV: ' + cskh.formatDateOnly(item.interview_date) : '',
						expectedJoin ? 'Hẹn NV: ' + cskh.formatDateOnly(expectedJoin) : '',
						item.expected_milestone_check_date
							? 'Hạn >7N: ' + cskh.formatDateOnly(item.expected_milestone_check_date)
							: '',
					]
						.filter(Boolean)
						.join(' · ') || '—'
				const stageText =
					item.worker_stage_label || STAGE_LABELS[item.worker_stage] || item.worker_stage || item.cycle_status || '—'

				if (!res.allow_pii || !caps.pii) {
					tbody.appendChild(
						el('tr', {}, [
							el('td', { class: 'cskh-mono', text: item.worker_code || '#' + (item.row_index || idx + 1) }),
							el('td', { text: stageText }),
							el('td', { text: cycSource }),
							el('td', { text: recCompany }),
							el('td', { text: item.interview_date ? cskh.formatDateOnly(item.interview_date) : '—' }),
							el('td', { text: expectedJoin ? cskh.formatDateOnly(expectedJoin) : '—' }),
							el('td', { text: item.actual_start_date ? cskh.formatDateOnly(item.actual_start_date) : '—' }),
							el('td', { text: daysText }),
						])
					)
				} else {
					tbody.appendChild(
						el('tr', {}, [
							el('td', {}, [
								el('strong', { text: displayName }),
								el('div', {
									class: 'care-caption',
									text:
										t('Cycle #') +
										(item.cycle_number || 1) +
										' · ' +
										cycSource +
										(item.referrer ? ' · CTV: ' + item.referrer : ''),
								}),
							]),
							el('td', {}, [renderPhonePills(natPhone) || el('span', { text: natPhone || '—' })]),
							el('td', { text: ownerText }),
							el('td', { text: recCompany }),
							el('td', {}, [
								el('span', {
									class: over7 ? 'mkt-pill-btn is-emerald-solid' : 'mkt-pill-btn is-slate',
									text: stageText,
								}),
							]),
							el('td', { text: expectedSummary }),
							el('td', {
								text: item.actual_start_date ? cskh.formatDateOnly(item.actual_start_date) : '—',
							}),
							el('td', {}, [
								el('span', {
									style: over7 ? 'color: #059669; font-weight: 700;' : '',
									text: daysText,
								}),
							]),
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
							el('th', { text: 'Người lao động & Nguồn' }),
							el('th', { text: 'Số điện thoại' }),
							el('th', { text: 'CSKH phụ trách' }),
							el('th', { text: 'Công ty / KCN tiếp nhận' }),
							el('th', { text: 'Tiến trình chăm sóc' }),
							el('th', { text: 'Ngày dự kiến (Lịch hẹn)' }),
							el('th', { text: 'Ngày đi làm thực tế' }),
							el('th', { text: 'Số ngày đi làm & Mốc >7 ngày' }),
							el('th', { text: 'Thao tác' }),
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

	function renderTop6KpiCards(summaryBox, stock, flow, cohort, cycConv) {
		cskh.clear(summaryBox)
		const contacted = Number(flow.distinct_workers_contacted || 0)
		const uncontacted = Number(stock.uncontacted_cycles || 0)
		const activeNow = Number(stock.active_cycles || 0)
		const openedInPeriod = Number(flow.cycles_opened_in_period || 0)
		const contactRate = computeClientRateMetric(contacted, openedInPeriod, true)

		const recordedAttempts = Number(flow.recorded_attempts || 0)
		const overdueTasks = Number(stock.due_overdue_tasks || 0)
		const ivScheduled = Number(flow.interviews_scheduled || 0)
		const ivPassed = Number(flow.interviews_actual || 0)
		const joinScheduled = Number(flow.joining_scheduled || 0)
		const placementsActual = Number(flow.placements_actual || 0)
		const tracking1to7 = Number(stock.tracking_active || 0)
		const dueUnverified = Number(stock.due_unverified || 0)
		const achievedGt7d = Number(flow.achieved_over_7_days || 0)
		const activeWorkingGt7d = Number(stock.active_working_gt7d_now || 0)
		const resignedRecare = Number(flow.resigned_before_milestone || 0)
		const fullCohortRate = normalizeRateMetric(cohort && cohort.full_cohort_retention_rate)
		const passCohortRate = normalizeRateMetric(cohort && cohort.pass_rate_among_concluded)
		const retentionText =
			fullCohortRate.pct !== null
				? fullCohortRate.display_vi
				: passCohortRate.pct !== null
					? passCohortRate.display_vi
					: fullCohortRate.display_vi

		function buildKpiCard(opts) {
			const isSelected =
				(activeDrillMetric === opts.metricKey ||
					(opts.denomMetricKey && activeDrillMetric === opts.denomMetricKey)) &&
				!activeDrillStaff
			return el(
				'div',
				{
					role: 'button',
					tabindex: '0',
					class:
						'mkt-kpi-card' +
						(opts.emerald ? ' is-emerald-gt7d' : '') +
						(isSelected ? ' is-selected' : ''),
					onclick: function () {
						openConstituentDrilldown(opts.metricKey, '', opts.drillLabel || opts.label)
					},
				},
				[
					el('div', { class: 'mkt-kpi-top' }, [
						el('span', { class: 'mkt-kpi-label', text: opts.label }),
						el('span', {
							class: 'mkt-kpi-icon',
							style: 'color: ' + (opts.iconColor || '#2563eb') + '; font-size: 15px;',
							text: opts.iconChar || '●',
						}),
					]),
					el('div', { class: 'mkt-kpi-value-row' }, [
						el('span', {
							class: 'mkt-kpi-val' + (opts.valClass ? ' ' + opts.valClass : ''),
							text: number(opts.value || 0),
						}),
						opts.denomText
							? el('span', {
									class: 'mkt-kpi-denom',
									style: opts.denomMetricKey ? 'cursor: pointer; text-decoration: underline dotted;' : '',
									title: opts.denomTitle || '',
									text: opts.denomText,
									onclick: opts.denomMetricKey
										? function (e) {
												if (e && e.stopPropagation) e.stopPropagation()
												openConstituentDrilldown(
													opts.denomMetricKey,
													'',
													opts.denomDrillLabel || opts.label
												)
											}
										: null,
								})
							: null,
					]),
					el('div', { class: 'mkt-kpi-foot' }, [
						el('span', {
							style: opts.leftFootStyle || '',
							text: opts.leftFoot || '',
							onclick: opts.leftFootMetricKey
								? function (e) {
										if (e && e.stopPropagation) e.stopPropagation()
										openConstituentDrilldown(
											opts.leftFootMetricKey,
											'',
											opts.leftFootDrillLabel || opts.leftFoot
										)
									}
								: null,
						}),
						el('span', {
							style: opts.rightFootStyle || '',
							text: opts.rightFoot || '',
							onclick: opts.rightFootMetricKey
								? function (e) {
										if (e && e.stopPropagation) e.stopPropagation()
										openConstituentDrilldown(
											opts.rightFootMetricKey,
											'',
											opts.rightFootDrillLabel || opts.rightFoot
										)
									}
								: null,
						}),
					]),
				]
			)
		}

		const grid = el('div', { class: 'mkt-kpi-6-grid', id: 'mkt-top-6-cards' }, [
			// 1. SĐT Đã liên hệ / Tổng SĐT giao (Trong kỳ, không dùng Math.max ghép số tồn)
			buildKpiCard({
				label: 'SĐT Đã liên hệ / Tổng',
				drillLabel: 'SĐT đã liên hệ trong kỳ',
				iconChar: '📞',
				iconColor: '#2563eb',
				value: contacted,
				denomText: '/ ' + number(openedInPeriod),
				denomMetricKey: 'cycles_opened_in_period',
				denomDrillLabel: 'Tổng SĐT giao trong kỳ',
				denomTitle: 'Bấm để mở danh sách Tổng SĐT giao trong kỳ (cycles_opened_in_period)',
				leftFoot:
					contactRate.pct !== null
						? 'Đạt ' + contactRate.display_vi
						: 'Tỷ lệ: ' + contactRate.display_vi,
				leftFootStyle: 'color: #1d4ed8; font-weight: 600;',
				rightFoot: 'Tồn mới: ' + number(uncontacted),
				rightFootStyle: 'color: #e11d48; font-weight: 600; cursor: pointer;',
				rightFootMetricKey: 'uncontacted_active_cycles_now',
				rightFootDrillLabel: 'Đợt đang mở chưa liên hệ (Tồn)',
				metricKey: 'distinct_workers_contacted_in_period',
			}),
			// 2. Lượt báo cáo liên hệ / Lượt chăm sóc đã ghi nhận
			buildKpiCard({
				label: 'Lượt chăm sóc đã ghi nhận',
				iconChar: '📋',
				iconColor: '#4f46e5',
				value: recordedAttempts,
				leftFoot: 'Đang chăm: ' + number(activeNow),
				leftFootStyle: 'color: #64748b; cursor: pointer;',
				leftFootMetricKey: 'active_cycles_now',
				leftFootDrillLabel: 'Đợt đang chăm sóc hiện tại (Tồn)',
				rightFoot: 'Trễ hẹn: ' + number(overdueTasks),
				rightFootStyle: 'color: #e11d48; font-weight: 600; cursor: pointer;',
				rightFootMetricKey: 'tasks_overdue_now',
				rightFootDrillLabel: 'Việc quá hạn hiện tại',
				metricKey: 'contact_logs_in_period',
			}),
			// 3. Đã hẹn phỏng vấn
			buildKpiCard({
				label: 'Đã hẹn phỏng vấn',
				iconChar: '📅',
				iconColor: '#9333ea',
				value: ivScheduled,
				valClass: 'is-purple',
				leftFoot: 'PV thực tế đạt: ' + number(ivPassed) + ' NLĐ',
				leftFootStyle: 'color: #7e22ce; font-weight: 600; cursor: pointer;',
				leftFootMetricKey: 'interviews_attended_passed_in_period',
				leftFootDrillLabel: 'Phỏng vấn thực tế đạt trong kỳ',
				rightFoot: 'Hẹn NV: ' + number(joinScheduled),
				rightFootStyle: 'color: #6b21a8; cursor: pointer;',
				rightFootMetricKey: 'joining_appointments_in_period',
				rightFootDrillLabel: 'Lịch hẹn nhận việc dự kiến',
				metricKey: 'interviews_scheduled_in_period',
			}),
			// 4. Nhận việc thực tế (Đã đi làm nhận việc)
			buildKpiCard({
				label: 'Đã đi làm nhận việc',
				iconChar: '💼',
				iconColor: '#0d9488',
				value: placementsActual,
				leftFoot: 'Đang làm 1–7 ngày: ' + number(tracking1to7),
				leftFootStyle: 'color: #0f766e; font-weight: 600; cursor: pointer;',
				leftFootMetricKey: 'monitoring_milestone_now',
				leftFootDrillLabel: 'Đang làm & theo dõi mốc >7 ngày',
				rightFoot: dueUnverified > 0 ? 'Chờ XM: ' + number(dueUnverified) : '',
				rightFootStyle: 'color: #b45309; font-weight: 600; cursor: pointer;',
				rightFootMetricKey: dueUnverified > 0 ? 'verification_due_now' : '',
				rightFootDrillLabel: 'Đến hạn chưa xác minh mốc ≥8 ngày',
				metricKey: 'new_placements_in_period',
			}),
			// 5. Đi làm trên 7 ngày (Emerald Green Highlight Card >= 8 confirmed days)
			buildKpiCard({
				label: 'Đi làm trên 7 ngày (≥ 8N)',
				iconChar: '🏅',
				iconColor: '#fcd34d',
				value: achievedGt7d,
				emerald: true,
				leftFoot: 'Đang làm: ' + number(activeWorkingGt7d),
				leftFootStyle: 'color: #d1fae5; cursor: pointer;',
				leftFootMetricKey: 'active_working_gt7d_now',
				leftFootDrillLabel: 'Đang làm & đã đạt ≥8 ngày hiện tại',
				rightFoot: 'Giữ chân: ' + retentionText,
				rightFootStyle: 'color: #ffffff; font-weight: 700;',
				metricKey: 'milestones_confirmed_in_period',
			}),
			// 6. NLĐ đã nghỉ (Kho chăm lại)
			buildKpiCard({
				label: 'Đã nghỉ có thể chăm lại',
				iconChar: '🔄',
				iconColor: '#d97706',
				value: resignedRecare,
				valClass: 'is-amber',
				leftFoot: 'Mở danh sách chăm lại ↗',
				leftFootStyle: 'color: #b45309; font-weight: 600;',
				rightFoot: '',
				metricKey: 'resigned_before_milestone_in_period',
			}),
		])

		summaryBox.appendChild(grid)
	}

	function renderPerStaffTable(staffBox, staffRows, allowPiiFlag) {
		if (!staffBox) return
		cskh.clear(staffBox)
		staffBox.hidden = false
		const anonMode = isBodAnonymizedMode(allowPiiFlag)

		function pillBtn(val, textStr, cls, metricKey, staffUser, labelText) {
			return el('button', {
				type: 'button',
				class: 'mkt-pill-btn ' + cls,
				text: textStr !== undefined && textStr !== null ? String(textStr) : number(val || 0),
				onclick: function () {
					openConstituentDrilldown(metricKey, staffUser, labelText)
				},
			})
		}

		const thead = el('thead', {}, [
			el('tr', {}, [
				el('th', { text: anonMode ? 'Mã nhân sự (Ẩn danh)' : 'Nhân viên CSKH' }),
				el('th', { class: 'is-center', text: 'Tổng SĐT giao' }),
				el('th', { class: 'is-center', text: 'Đã liên hệ' }),
				el('th', { class: 'is-center', text: 'Chưa gọi (Tồn)' }),
				el('th', { class: 'is-center', text: 'Lượt chăm sóc (Kỳ)' }),
				el('th', { class: 'is-center', text: 'Hẹn đến hạn / Quá hạn' }),
				el('th', { class: 'is-center', text: 'Phỏng vấn (Hẹn / Đạt)' }),
				el('th', { class: 'is-center', text: 'Nhận việc (Hẹn / Thực tế)' }),
				el('th', { class: 'is-center', text: 'Theo dõi sau nhận việc' }),
				el('th', { class: 'is-center is-gt7d-col', text: 'Đi làm > 7 ngày' }),
				el('th', { class: 'is-center', text: 'Tỷ lệ đạt >7 ngày' }),
				el('th', { class: 'is-right', text: 'Chi tiết' }),
			]),
		])

		const tbody = el('tbody')
		if (!staffRows || !staffRows.length) {
			tbody.appendChild(
				el('tr', {}, [
					el('td', {
						colspan: '12',
						class: 'is-center',
						style: 'color: #64748b; padding: 20px;',
						text: 'Chưa có dữ liệu nhân viên CSKH trong phạm vi bộ lọc hiện tại.',
					}),
				])
			)
		} else {
			staffRows.forEach(function (r, idx) {
				const staffInfo = formatStaffDisplayInfo(r.user || '', r.full_name || '', r.is_anonymized, anonMode, idx)
				const ownerInfo = formatStaffDisplayInfo(
					r.owner_at_placement || r.user || '',
					r.full_name || '',
					r.is_anonymized,
					anonMode,
					idx
				)
				const u = staffInfo.filterValue
				const ownerAtPlc = ownerInfo.filterValue
				const displayName = staffInfo.label
				const safeTeam = r.team && (!staffInfo.isAnon || String(r.team).indexOf('@') < 0) ? r.team : ''
				const subLineText = [staffInfo.subCode, safeTeam].filter(Boolean).join(' • ')
				const cyclesOpenedVal = Number(r.cycles_opened || 0)
				const activeCyclesVal = Number(r.active_cycles || 0)
				const uncontactedVal = Number(r.uncontacted_cycles || 0)
				const overdueVal = Number(r.due_overdue_tasks || 0)
				const dueInPeriodVal = Number(r.tasks_due_in_period || 0)
				const achievedVal = Number(r.achieved_over_7_days || 0)
				const placedVal = Number(r.placements_actual || 0)
				const cohN = Number(r.cohort_n !== undefined ? r.cohort_n : placedVal)
				const cohA = Number(r.cohort_a || 0)

				// Placement cohort retention rate attributed by placement-time owner (`owner_at_placement`)
				const fullCohortRate = normalizeRateMetric(r.cohort_full_retention_rate)
				const passCohortRate = normalizeRateMetric(r.cohort_pass_rate_among_concluded)
				const primaryRateObj =
					fullCohortRate.pct !== null || !fullCohortRate.is_finalized
						? fullCohortRate
						: passCohortRate
				const barPct =
					primaryRateObj.pct !== null && primaryRateObj.pct !== undefined
						? Math.min(100, Math.max(0, Number(primaryRateObj.pct)))
						: 0
				const rateDisplayVi = primaryRateObj.display_vi || 'Chưa xác định'
				const rateCommaVi = rateDisplayVi.replace(/(\d+)\.(\d+)%/g, '$1,$2%')

				const fillBar = el('div', { class: 'mkt-mini-fill' })
				fillBar.style.width = barPct + '%'

				tbody.appendChild(
					el('tr', { 'data-staff-user': u, 'data-owner-at-placement': ownerAtPlc }, [
						// 1. Nhân viên CSKH / Mã nhân sự ẩn danh (BOD)
						el('td', {}, [
							el('div', { style: 'font-weight: 600; color: #0f172a;', text: displayName }),
							el('div', {
								class: staffInfo.isAnon ? 'cskh-mono' : '',
								style: 'font-size: 11.5px; color: #64748b;',
								text: subLineText,
							}),
						]),
						// 2. Tổng SĐT giao (Mở trong kỳ = cycles_opened_in_period; Tồn đang mở = active_cycles_now; KHÔNG dùng Math.max)
						el('td', { class: 'is-center' }, [
							pillBtn(
								cyclesOpenedVal,
								number(cyclesOpenedVal),
								'is-plain',
								'cycles_opened_in_period',
								u,
								'Tổng SĐT giao trong kỳ'
							),
							el('div', { style: 'margin-top: 2px;' }, [
								el('button', {
									type: 'button',
									class: 'mkt-pill-btn is-plain',
									style: 'font-size: 10.5px; color: #64748b;',
									text: 'Tồn: ' + number(activeCyclesVal),
									onclick: function () {
										openConstituentDrilldown(
											'active_cycles_now',
											u,
											'Đợt đang mở hiện tại (Tồn)'
										)
									},
								}),
							]),
						]),
						// 3. Đã liên hệ
						el('td', { class: 'is-center' }, [
							pillBtn(
								r.distinct_workers_contacted,
								number(r.distinct_workers_contacted || 0),
								'is-blue',
								'distinct_workers_contacted_in_period',
								u,
								'Số người đã liên hệ'
							),
						]),
						// 4. Chưa gọi (Tồn)
						el('td', { class: 'is-center' }, [
							pillBtn(
								uncontactedVal,
								number(uncontactedVal),
								uncontactedVal >= 3
									? 'is-rose'
									: uncontactedVal > 0
										? 'is-amber'
										: 'is-slate',
								'uncontacted_active_cycles_now',
								u,
								'Đợt đang mở chưa liên hệ'
							),
						]),
						// 5. Lượt chăm sóc (Kỳ) + Kết nối
						el('td', { class: 'is-center' }, [
							pillBtn(
								r.recorded_attempts,
								number(r.recorded_attempts || 0) + ' lượt',
								'is-plain',
								'contact_logs_in_period',
								u,
								'Lượt chăm sóc đã ghi nhận'
							),
							el('div', { style: 'margin-top: 2px;' }, [
								el('button', {
									type: 'button',
									class: 'mkt-pill-btn is-plain',
									style: 'font-size: 10.5px; color: #4f46e5;',
									text: 'Kết nối: ' + number(r.connected_attempts || 0),
									onclick: function () {
										openConstituentDrilldown(
											'connected_logs_in_period',
											u,
											'Lượt kết nối thành công trong kỳ'
										)
									},
								}),
							]),
						]),
						// 6. Hẹn đến hạn / Quá hạn
						el('td', { class: 'is-center' }, [
							overdueVal > 0
								? pillBtn(
										overdueVal,
										'⚠️ ' + number(overdueVal) + ' trễ',
										'is-rose',
										'tasks_overdue_now',
										u,
										'Việc quá hạn hiện tại'
									)
								: pillBtn(0, '0', 'is-slate', 'tasks_overdue_now', u, 'Việc quá hạn hiện tại'),
							dueInPeriodVal > 0
								? el('div', { style: 'margin-top: 2px;' }, [
										el('button', {
											type: 'button',
											class: 'mkt-pill-btn is-plain',
											style: 'font-size: 10.5px; color: #64748b;',
											text: 'Đến hạn kỳ: ' + number(dueInPeriodVal),
											onclick: function () {
												openConstituentDrilldown(
													'tasks_due_in_period',
													u,
													'Việc đến hạn trong kỳ'
												)
											},
										}),
									])
								: null,
						]),
						// 7. Phỏng vấn (Hẹn / Thực tế)
						el('td', { class: 'is-center' }, [
							pillBtn(
								r.interviews_scheduled,
								number(r.interviews_scheduled || 0),
								'is-purple',
								'interviews_scheduled_in_period',
								u,
								'Hẹn phỏng vấn'
							),
							el('div', { style: 'margin-top: 2px;' }, [
								el('button', {
									type: 'button',
									class: 'mkt-pill-btn is-plain',
									style: 'font-size: 10.5px; color: #6b21a8;',
									text: 'Thực tế đạt: ' + number(r.interviews_actual || 0),
									onclick: function () {
										openConstituentDrilldown(
											'interviews_attended_passed_in_period',
											u,
											'Phỏng vấn thực tế đạt'
										)
									},
								}),
							]),
						]),
						// 8. Nhận việc (Hẹn / Thực tế theo người phụ trách lúc nhận việc)
						el('td', { class: 'is-center' }, [
							pillBtn(
								placedVal,
								number(placedVal) + ' NV',
								'is-teal',
								'new_placements_in_period',
								ownerAtPlc,
								'Nhận việc thực tế (Theo người phụ trách lúc nhận việc)'
							),
							el('div', { style: 'margin-top: 2px;' }, [
								el('button', {
									type: 'button',
									class: 'mkt-pill-btn is-plain',
									style: 'font-size: 10.5px; color: #0f766e;',
									text: 'Hẹn NV: ' + number(r.joining_scheduled || 0),
									onclick: function () {
										openConstituentDrilldown(
											'joining_appointments_in_period',
											u,
											'Hẹn nhận việc dự kiến'
										)
									},
								}),
							]),
						]),
						// 9. Theo dõi sau nhận việc (Đang làm 1-7 ngày / Chờ xác minh / Đã nghỉ <8N)
						el('td', { class: 'is-center' }, [
							el('div', { style: 'display: flex; align-items: center; justify-content: center; gap: 4px; flex-wrap: wrap;' }, [
								pillBtn(
									r.tracking_active,
									'1–7N: ' + number(r.tracking_active || 0),
									'is-teal',
									'monitoring_milestone_now',
									u,
									'Đang theo dõi (1–7 ngày)'
								),
								Number(r.due_unverified || 0) > 0
									? pillBtn(
											r.due_unverified,
											'Chờ XM: ' + number(r.due_unverified || 0),
											'is-amber',
											'verification_due_now',
											u,
											'Đến hạn chưa xác minh'
										)
									: null,
							]),
						]),
						// 10. Đi làm > 7 ngày (Emerald Green Highlight Column)
						el('td', { class: 'is-center is-gt7d-col' }, [
							pillBtn(
								achievedVal,
								number(achievedVal),
								'is-emerald-solid',
								'milestones_confirmed_in_period',
								u,
								'Đã đạt trên 7 ngày (≥ 8 ngày)'
							),
							cohN > 0
								? el('div', { style: 'margin-top: 2px;' }, [
										el('button', {
											type: 'button',
											class: 'mkt-pill-btn is-plain',
											style: 'font-size: 10.5px; color: #047857;',
											text: 'Nhóm NV: ' + number(cohA) + '/' + number(cohN),
											onclick: function () {
												openConstituentDrilldown(
													'cohort:A',
													ownerAtPlc,
													'Nhóm A đạt ≥8 ngày (Theo người phụ trách lúc nhận việc)'
												)
											},
										}),
									])
								: null,
						]),
						// 11. Tỷ lệ đạt >7 ngày (Theo người phụ trách lúc nhận việc - owner_at_placement)
						el('td', { class: 'is-center' }, [
							el(
								'div',
								{
									class: 'mkt-rate-cell',
									'data-rate-display': rateDisplayVi,
									'data-rate-comma': rateCommaVi,
									'data-is-finalized': primaryRateObj.is_finalized ? '1' : '0',
									title:
										cohN > 0
											? 'Theo người phụ trách lúc nhận việc (' +
												ownerAtPlc +
												'): ' +
												cohA +
												'/' +
												cohN +
												' = ' +
												rateDisplayVi +
												' (' +
												rateCommaVi +
												')'
											: 'Mẫu số nhóm nhận việc = 0 (Chưa xác định)',
								},
								[
									primaryRateObj.pct !== null
										? el('div', { class: 'mkt-mini-track' }, [fillBar])
										: null,
									el('span', {
										style: 'font-size: 12px; font-weight: 600; color: #334155;',
										text:
											rateCommaVi !== rateDisplayVi
												? rateDisplayVi + ' (' + rateCommaVi + ')'
												: rateDisplayVi,
									}),
								]
							),
							!fullCohortRate.is_finalized && cohN > 0 && passCohortRate.pct !== null
								? el('div', {
										style: 'font-size: 10.5px; color: #64748b; margin-top: 2px;',
										text: 'Đã chốt A/(A+B): ' + passCohortRate.display_vi,
									})
								: null,
						]),
						// 12. Chi tiết (Xem SĐT ↗ / Xem chi tiết ↗ -> dùng cùng metric_key cycles_opened_in_period với cột Tổng SĐT giao)
						el('td', { class: 'is-right' }, [
							el('button', {
								type: 'button',
								class: 'mkt-view-phones-btn',
								text: anonMode ? 'Xem chi tiết ↗' : 'Xem SĐT ↗',
								onclick: function () {
									openConstituentDrilldown(
										'cycles_opened_in_period',
										u,
										'Tổng SĐT giao trong kỳ'
									)
								},
							}),
						]),
					])
				)
			})
		}

		staffBox.appendChild(
			el('div', { class: 'mkt-staff-card' }, [
				el('div', { class: 'mkt-staff-card-header' }, [
					el('div', {}, [
						el('h2', {
							class: 'mkt-staff-card-title',
							text: anonMode
								? '👥 Bảng Chi Tiết Hoạt Động Theo Mã Nhân Sự Ẩn Danh'
								: '👥 Bảng Chi Tiết Hoạt Động Chăm Sóc Của Từng Nhân Viên CSKH',
						}),
						el('p', {
							class: 'mkt-staff-card-sub',
							text: anonMode
								? 'Hiển thị mã nhân sự ẩn danh (0 PII) cho Ban Giám đốc; bấm vào chỉ số hoặc "Xem chi tiết" để xem danh sách hồ sơ ẩn danh'
								: 'Bấm vào bất kỳ chỉ số nào của nhân viên hoặc "Xem SĐT" để xem danh sách SĐT cấu thành tương ứng',
						}),
					]),
					el('span', {
						style: 'font-size: 12px; color: #64748b;',
						text: 'Tách rõ số tồn hiện tại, phát sinh trong kỳ, lịch hẹn và kết quả thực tế (Tỷ lệ nhóm nhận việc tính theo người phụ trách lúc nhận việc)',
					}),
				]),
				el('div', { class: 'cskh-table-scroll' }, [
					el('table', { class: 'mkt-staff-table' }, [thead, tbody]),
				]),
			])
		)
	}

	function renderFunnelAndCohort(funnelBox, cohortBox, stock, flow, cohort, cycConv, allowPiiFlag) {
		const anonMode = isBodAnonymizedMode(allowPiiFlag)
		if (funnelBox) {
			cskh.clear(funnelBox)
			const step1Total = Number(flow.cycles_opened_in_period || 0)
			const step2Contacted = Number(flow.distinct_workers_contacted || 0)
			const step3Interview = Number(flow.interviews_scheduled || 0)
			const step4Placed = Number(flow.placements_actual || 0)
			const step5Gt7d = Number(flow.achieved_over_7_days || 0)

			const convRateObj = normalizeRateMetric(cycConv && cycConv.conversion_rate)
			const placeRateObj = normalizeRateMetric(cycConv && cycConv.cycle_to_placement_rate)
			const inProgCycles = Number((cycConv && cycConv.still_in_progress_cycles) || 0)
			const isCycFinalized = inProgCycles === 0 && step1Total > 0

			const steps = [
				{
					label: '1. Tổng SĐT tiếp nhận',
					count: step1Total,
					prevCount: null,
					color: '#0284c7',
					metricKey: 'cycles_opened_in_period',
					rateObj: computeClientRateMetric(step1Total, step1Total, true),
				},
				{
					label: '2. Đã liên hệ chăm sóc',
					count: step2Contacted,
					prevCount: step1Total,
					color: '#4f46e5',
					metricKey: 'distinct_workers_contacted_in_period',
					rateObj: computeClientRateMetric(step2Contacted, step1Total, true),
				},
				{
					label: '3. Chốt hẹn phỏng vấn',
					count: step3Interview,
					prevCount: step2Contacted,
					color: '#9333ea',
					metricKey: 'interviews_scheduled_in_period',
					rateObj: computeClientRateMetric(step3Interview, step1Total, true),
				},
				{
					label: '4. Đi làm nhận việc',
					count: step4Placed,
					prevCount: step3Interview,
					color: '#0d9488',
					metricKey: 'new_placements_in_period',
					rateObj:
						cycConv && Number(cycConv.total_cycles_opened || 0) === step1Total &&
						Number(cycConv.placed_count || 0) === step4Placed
							? placeRateObj
							: computeClientRateMetric(step4Placed, step1Total, isCycFinalized),
				},
				{
					label: '5. Đi làm trên 7 ngày (≥ 8 ngày)',
					count: step5Gt7d,
					prevCount: step4Placed,
					color: '#059669',
					metricKey: 'milestones_confirmed_in_period',
					rateObj:
						cycConv && Number(cycConv.total_cycles_opened || 0) === step1Total &&
						Number(cycConv.cycles_reached_gt7d || 0) === step5Gt7d
							? convRateObj
							: computeClientRateMetric(step5Gt7d, step1Total, isCycFinalized),
				},
			]

			const listEl = el('div', { class: 'mkt-funnel-list' })
			steps.forEach(function (st) {
				const stRate = st.rateObj || computeClientRateMetric(st.count, step1Total, true)
				const barPct = stRate.pct !== null ? Math.min(100, Math.max(st.count > 0 ? 6 : 0, stRate.pct)) : 0
				const stepTransitionRate =
					st.prevCount !== null ? computeClientRateMetric(st.count, st.prevCount, true) : null
				const fill = el('div', { class: 'mkt-funnel-fill' })
				fill.style.width = barPct + '%'
				fill.style.background = st.color

				listEl.appendChild(
					el(
						'div',
						{
							class: 'mkt-funnel-step',
							role: 'button',
							tabindex: '0',
							'data-metric-key': st.metricKey,
							onclick: function () {
								openConstituentDrilldown(st.metricKey, '', st.label)
							},
						},
						[
							el('div', { class: 'mkt-funnel-step-head' }, [
								el('strong', { style: 'color: #0f172a;', text: st.label }),
								el('div', { style: 'display: flex; align-items: center; gap: 6px;' }, [
									stepTransitionRate !== null
										? el('span', {
												style: 'font-size: 11.5px; color: #94a3b8;',
												text: '(Chuyển bước: ' + stepTransitionRate.display_vi + ')',
											})
										: null,
									el('strong', {
										style: 'color: #0f172a;',
										text: number(st.count) + ' NLĐ (' + stRate.display_vi + ')',
									}),
								]),
							]),
							el('div', { class: 'mkt-funnel-track' }, [fill]),
						]
					)
				)
			})

			const cycTotalOpened = Number((cycConv && cycConv.total_cycles_opened) || step1Total)
			const cycReachedGt7d = Number((cycConv && cycConv.cycles_reached_gt7d) || 0)
			const cycPlacedCnt = Number((cycConv && cycConv.placed_count) || 0)

			const cycleConvBanner = el(
				'div',
				{
					id: 'mkt-cycle-conversion-summary',
					style:
						'margin-top: 8px; padding: 8px 10px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; font-size: 12px; color: #334155; display: flex; flex-wrap: wrap; align-items: center; gap: 8px;',
				},
				[
					el('span', {
						style: 'font-weight: 700;',
						text:
							'Chuyển đổi đợt mở sang >7 ngày (' +
							number(cycReachedGt7d) +
							'/' +
							number(cycTotalOpened) +
							'): ' +
							convRateObj.display_vi,
					}),
					el('span', {
						style: 'color: #64748b;',
						text:
							'· Tỷ lệ nhận việc (' +
							number(cycPlacedCnt) +
							'/' +
							number(cycTotalOpened) +
							'): ' +
							placeRateObj.display_vi,
					}),
					el('button', {
						type: 'button',
						class: 'mkt-pill-btn is-slate',
						style: 'font-size: 11px;',
						text: 'Đang chăm sóc chưa kết thúc: ' + number(inProgCycles) + ' đợt',
						onclick: function () {
							openConstituentDrilldown(
								'cycle_conversion:in_progress',
								'',
								'Đợt mở trong kỳ đang chăm sóc chưa kết thúc'
							)
						},
					}),
				]
			)

			funnelBox.appendChild(
				el('div', {}, [
					el('h3', {
						style: 'margin: 0; font-size: 14.5px; font-weight: 700; color: #0f172a;',
						text: '📈 Phễu Chuyển Đổi Chăm Sóc NLĐ',
					}),
					el('p', {
						style: 'margin: 3px 0 0; font-size: 12px; color: #64748b;',
						text: 'Tỷ lệ chuyển đổi từ lúc nhận SĐT đến mốc đi làm trên 7 ngày (≥ 8 ngày xác nhận)',
					}),
					cycleConvBanner,
					listEl,
				])
			)
		}

		if (cohortBox && cohort) {
			cskh.clear(cohortBox)
			const covRate = normalizeRateMetric(cohort.concluded_coverage_rate)
			const passRate = normalizeRateMetric(cohort.pass_rate_among_concluded)
			const fullRate = normalizeRateMetric(cohort.full_cohort_retention_rate)
			const perOwnerRows = cohort.per_cskh_cohort_rows || []

			const ownerPills = perOwnerRows.map(function (cr, idx) {
				const oInfo = formatStaffDisplayInfo(
					cr.owner_at_placement || cr.staff_user || '',
					cr.staff_name || '',
					cr.is_anonymized,
					anonMode,
					idx
				)
				const ou = oInfo.filterValue
				const oName = oInfo.label
				const pillPrefix = oInfo.isAnon
					? oName
					: oName && oName !== ou
						? oName + ' (' + ou + ')'
						: ou
				const oFull = normalizeRateMetric(cr.full_cohort_retention_rate)
				const oPass = normalizeRateMetric(cr.pass_rate_among_concluded)
				const oRate = oFull.pct !== null || !oFull.is_finalized ? oFull : oPass
				const oDisp = oRate.display_vi || 'Chưa xác định'
				const oComma = oDisp.replace(/(\d+)\.(\d+)%/g, '$1,$2%')
				return el('button', {
					type: 'button',
					class: 'mkt-pill-btn is-plain',
					'data-owner-at-placement': ou,
					'data-rate-display': oDisp,
					'data-rate-comma': oComma,
					style: 'border: 1px solid #cbd5e1; padding: 3px 8px; font-size: 11.5px;',
					text:
						pillPrefix +
						': ' +
						number(cr.A || 0) +
						'/' +
						number(cr.N || 0) +
						' = ' +
						(oComma !== oDisp ? oDisp + ' (' + oComma + ')' : oDisp),
					onclick: function () {
						openConstituentDrilldown(
							'cohort:N',
							ou,
							'Nhóm nhận việc theo người phụ trách lúc nhận việc (' + oName + ')'
						)
					},
				})
			})

			cohortBox.appendChild(
				el(
					'div',
					{
						style: 'padding-top: 12px; border-top: 1px dashed #e2e8f0;',
					},
					[
						el('div', {
							style: 'font-size: 12px; font-weight: 700; color: #334155; margin-bottom: 8px;',
							text:
								'Đối soát Giữ chân Nhóm Nhận việc (A + B + C + D = N = ' +
								number(cohort.total_placed_n || 0) +
								') · Độ phủ xác minh: ' +
								covRate.display_vi +
								' · Giữ chân A/(A+B): ' +
								passRate.display_vi +
								' · Giữ chân toàn nhóm A/N: ' +
								fullRate.display_vi,
						}),
						el('div', { style: 'display: flex; flex-wrap: wrap; gap: 6px;' }, [
							el('button', {
								type: 'button',
								class: 'mkt-pill-btn is-emerald-solid',
								text: 'Nhóm A (Đạt ≥8N): ' + number(cohort.group_a_achieved_over_7_days || 0),
								onclick: function () {
									openConstituentDrilldown('cohort:A', '', 'Nhóm A — Đạt trên 7 ngày (≥8 ngày)')
								},
							}),
							el('button', {
								type: 'button',
								class: 'mkt-pill-btn is-rose',
								text: 'Nhóm B (Nghỉ <8N): ' + number(cohort.group_b_left_before_over_7_days || 0),
								onclick: function () {
									openConstituentDrilldown('cohort:B', '', 'Nhóm B — Nghỉ trước mốc >7 ngày')
								},
							}),
							el('button', {
								type: 'button',
								class: 'mkt-pill-btn is-teal',
								text: 'Nhóm C (Đang theo dõi): ' + number(cohort.group_c_tracking_not_due || 0),
								onclick: function () {
									openConstituentDrilldown('cohort:C', '', 'Nhóm C — Đang làm, chưa tới hạn')
								},
							}),
							el('button', {
								type: 'button',
								class: 'mkt-pill-btn is-amber',
								text: 'Nhóm D (Chờ xác minh): ' + number(cohort.group_d_due_unverified || 0),
								onclick: function () {
									openConstituentDrilldown('cohort:D', '', 'Nhóm D — Đến hạn chưa xác minh')
								},
							}),
						]),
						ownerPills.length > 0
							? el(
									'div',
									{
										id: 'mkt-cohort-by-placement-owner',
										style:
											'margin-top: 8px; display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 11.5px; color: #475569;',
									},
									[
										el('strong', {
											text: 'Tỷ lệ giữ chân theo người phụ trách lúc nhận việc:',
										}),
									].concat(ownerPills)
								)
							: null,
					]
				)
			)
		}
	}

	function renderFourSourceChart(chartBox, bySourceRows) {
		if (!chartBox) return
		cskh.clear(chartBox)

		const byMap = {}
		;(bySourceRows || []).forEach(function (r) {
			byMap[r.source_group] = r
		})
		const canonicalSources = [
			['facebook_ads', 'Facebook Ads'],
			['tiktok_ads', 'TikTok Ads'],
			['ctv_referral', 'CTV giới thiệu'],
			['resigned_recare', 'NLĐ cũ chăm lại'],
		]
		// If self_sourced has data and one of the 4 is 0, still show the 4 canonical columns (and add self_sourced if non-zero)
		if (byMap.self_sourced && Number(byMap.self_sourced.cycles_opened || 0) > 0) {
			canonicalSources.push(['self_sourced', 'CSKH tự khai thác'])
		}
		if (byMap.other && Number(byMap.other.cycles_opened || 0) > 0) {
			canonicalSources.push(['other', 'Nguồn khác'])
		}

		const groups = canonicalSources.map(function (pair) {
			const row = byMap[pair[0]] || {}
			return {
				code: pair[0],
				label: pair[1],
				total: Number(row.cycles_opened || 0),
				interview: Number(row.interviews_scheduled || 0),
				placed: Number(row.placements || 0),
				gt7d: Number(row.milestones_gt7d || 0),
			}
		})

		let maxVal = 4
		groups.forEach(function (g) {
			maxVal = Math.max(maxVal, g.total, g.interview, g.placed, g.gt7d)
		})
		const yMax = Math.ceil(maxVal / 3) * 3 || 12

		// Build SVG grouped bar chart matching Recharts in localhost:3005
		const svgNS = 'http://www.w3.org/2000/svg'
		const svg = document.createElementNS(svgNS, 'svg')
		svg.setAttribute('viewBox', '0 0 640 250')
		svg.setAttribute('style', 'width: 100%; height: 245px; display: block; margin-top: 10px;')

		const plotLeft = 42
		const plotRight = 620
		const plotTop = 18
		const plotBottom = 205
		const plotH = plotBottom - plotTop
		const plotW = plotRight - plotLeft

		// Horizontal dashed gridlines & Y ticks
		for (let i = 0; i <= 4; i++) {
			const tickVal = Math.round((yMax / 4) * i)
			const y = plotBottom - (i / 4) * plotH
			const line = document.createElementNS(svgNS, 'line')
			line.setAttribute('x1', String(plotLeft))
			line.setAttribute('x2', String(plotRight))
			line.setAttribute('y1', String(y))
			line.setAttribute('y2', String(y))
			line.setAttribute('stroke', i === 0 ? '#94a3b8' : '#e2e8f0')
			if (i > 0) line.setAttribute('stroke-dasharray', '3 3')
			svg.appendChild(line)

			const txt = document.createElementNS(svgNS, 'text')
			txt.setAttribute('x', String(plotLeft - 8))
			txt.setAttribute('y', String(y + 4))
			txt.setAttribute('text-anchor', 'end')
			txt.setAttribute('fill', '#64748b')
			txt.setAttribute('font-size', '11')
			txt.textContent = String(tickVal)
			svg.appendChild(txt)
		}

		const groupW = plotW / groups.length
		const barColors = [
			['total', '#94a3b8', 'Tổng SĐT'],
			['interview', '#8b5cf6', 'Hẹn phỏng vấn'],
			['placed', '#0d9488', 'Đi nhận việc'],
			['gt7d', '#059669', 'Đi làm > 7 ngày'],
		]

		groups.forEach(function (g, gIdx) {
			const centerX = plotLeft + gIdx * groupW + groupW / 2
			const barW = 18
			const gap = 4
			const totalBarsW = barColors.length * barW + (barColors.length - 1) * gap
			const startX = centerX - totalBarsW / 2

			barColors.forEach(function (bc, bIdx) {
				const v = Number(g[bc[0]] || 0)
				const h = yMax > 0 ? Math.max(v > 0 ? 4 : 0, (v / yMax) * plotH) : 0
				const x = startX + bIdx * (barW + gap)
				const y = plotBottom - h

				const rect = document.createElementNS(svgNS, 'rect')
				rect.setAttribute('x', String(x))
				rect.setAttribute('y', String(y))
				rect.setAttribute('width', String(barW))
				rect.setAttribute('height', String(h))
				rect.setAttribute('rx', '4')
				rect.setAttribute('fill', bc[1])
				rect.setAttribute('style', 'cursor: pointer;')
				rect.addEventListener('click', function () {
					if (quickSourceSelect) quickSourceSelect.value = g.code
					if (sourceInput) sourceInput.value = g.code
					load()
				})
				const title = document.createElementNS(svgNS, 'title')
				title.textContent = g.label + ' — ' + bc[2] + ': ' + v
				rect.appendChild(title)
				svg.appendChild(rect)
			})

			const lbl = document.createElementNS(svgNS, 'text')
			lbl.setAttribute('x', String(centerX))
			lbl.setAttribute('y', String(plotBottom + 20))
			lbl.setAttribute('text-anchor', 'middle')
			lbl.setAttribute('fill', '#475569')
			lbl.setAttribute('font-size', '11.5')
			lbl.setAttribute('font-weight', '500')
			lbl.textContent = g.label
			svg.appendChild(lbl)
		})

		const legend = el(
			'div',
			{
				style: 'display: flex; justify-content: center; flex-wrap: wrap; gap: 16px; margin-top: 6px; font-size: 12px;',
			},
			barColors.map(function (bc) {
				return el('span', { style: 'display: inline-flex; align-items: center; gap: 6px; color: #334155;' }, [
					el('span', {
						style:
							'width: 11px; height: 11px; border-radius: 3px; display: inline-block; background: ' +
							bc[1] +
							';',
					}),
					el('span', { text: bc[2] }),
				])
			})
		)

		chartBox.appendChild(
			el('div', {}, [
				el('h3', {
					style: 'margin: 0; font-size: 14.5px; font-weight: 700; color: #0f172a;',
					text: 'So Sánh Hiệu Quả 4 Nguồn Khai Thác SĐT',
				}),
				el('p', {
					style: 'margin: 3px 0 0; font-size: 12px; color: #64748b;',
					text: 'Đối chiếu Tổng SĐT, Hẹn phỏng vấn, Đi làm nhận việc và Đạt mốc trên 7 ngày theo nguồn (Bấm cột để lọc nguồn)',
				}),
				svg,
				legend,
			])
		)
	}

	function renderBottomThreeCards(bottomGrid, mktData) {
		if (!bottomGrid) return
		cskh.clear(bottomGrid)
		const anonMode = isBodAnonymizedMode(mktData && mktData.allow_pii)

		const interviews = (mktData && mktData.upcoming_interviews) || []
		const monitoring = (mktData && mktData.workday_monitoring_list) || []
		const recentLogs = (mktData && mktData.recent_contact_logs) || []

		// 1. Lịch Hẹn Phỏng Vấn Cần Theo Sát
		const ivListEl = el('div', { class: 'mkt-feed-list' })
		if (!interviews.length) {
			ivListEl.appendChild(
				el('div', {
					style: 'padding: 24px 16px; text-align: center; color: #94a3b8; font-size: 12.5px;',
					text: 'Chưa có lịch hẹn phỏng vấn nào trong kỳ đang lọc',
				})
			)
		} else {
			interviews.forEach(function (iv, idx) {
				const wName = anonMode
					? 'NLĐ #' + String(iv.row_index || idx + 1)
					: iv.worker_name || iv.display_name || iv.worker_code || 'NLĐ'
				const phone = iv.primary_phone || iv.national_phone || '—'
				const owner = iv.current_owner || iv.assigned_to || iv.attributed_user || '—'
				const unit = [iv.receiving_company, iv.industrial_zone].filter(Boolean).join(' — ') || (anonMode ? '—' : iv.campaign || '—')
				const pvDate = iv.interview_date ? cskh.formatDateOnly(iv.interview_date) : '—'
				const srcLbl = SOURCE_LABELS[iv.cycle_source_group] || iv.cycle_source_group || '—'

				ivListEl.appendChild(
					el(
						'button',
						{
							type: 'button',
							class: 'mkt-feed-item',
							onclick: function () {
								if (!anonMode && caps.pii && iv.work_item) {
									openInlineRecordDrawer(iv.work_item)
								} else {
									openConstituentDrilldown(
										'interviews_scheduled_in_period',
										'',
										'Lịch hẹn phỏng vấn cần theo sát'
									)
								}
							},
						},
						[
							el('div', { style: 'display: flex; justify-content: space-between; align-items: center; gap: 8px;' }, [
								el('strong', { style: 'font-size: 13.5px; color: #0f172a;', text: wName }),
								el('span', {
									class: 'mkt-pill-btn is-purple',
									style: 'font-size: 11px;',
									text: 'PV: ' + pvDate,
								}),
							]),
							el('div', {
								style: 'font-size: 12px; color: #475569; margin-top: 4px;',
								text: anonMode ? 'Nguồn: ' + srcLbl : 'SĐT: ' + phone + ' • CSKH: ' + owner,
							}),
							el('div', {
								style: 'font-size: 11.5px; color: #64748b; margin-top: 2px;',
								text: 'Đơn vị: ' + unit,
							}),
						]
					)
				)
			})
		}

		const cardA = el('div', { class: 'mkt-feed-card' }, [
			el('div', { class: 'mkt-feed-header' }, [
				el('h3', { class: 'mkt-feed-title', text: '📅 Lịch Hẹn Phỏng Vấn Cần Theo Sát' }),
				el('span', {
					class: 'mkt-pill-btn is-purple',
					text: number(interviews.length),
				}),
			]),
			ivListEl,
		])

		// 2. Danh Sách Cần Theo Dõi Ngày Đi Làm (1–7 Ngày)
		const monListEl = el('div', { class: 'mkt-feed-list' })
		if (!monitoring.length) {
			monListEl.appendChild(
				el('div', {
					style: 'padding: 24px 16px; text-align: center; color: #94a3b8; font-size: 12.5px;',
					text: 'Không có NLĐ nào đang trong giai đoạn theo dõi 1–7 ngày',
				})
			)
		} else {
			monitoring.forEach(function (m, idx) {
				const wName = anonMode
					? 'NLĐ #' + String(m.row_index || idx + 1)
					: m.worker_name || m.display_name || m.worker_code || 'NLĐ'
				const phone = m.primary_phone || m.national_phone || '—'
				const startD = m.actual_start_date ? cskh.formatDateOnly(m.actual_start_date) : '—'
				const cDays = Number(m.confirmed_workdays || 0)
				const pct = Math.min(100, Math.round((cDays / 8) * 100))
				const fill = el('div', {
					style:
						'height: 100%; background: #14b8a6; border-radius: 999px; width: ' +
						Math.max(8, pct) +
						'%;',
				})

				monListEl.appendChild(
					el(
						'button',
						{
							type: 'button',
							class: 'mkt-feed-item',
							onclick: function () {
								if (!anonMode && caps.pii && m.work_item) {
									openInlineRecordDrawer(m.work_item)
								} else {
									openConstituentDrilldown(
										'monitoring_milestone_now',
										'',
										'Danh sách cần theo dõi ngày đi làm'
									)
								}
							},
						},
						[
							el('div', { style: 'display: flex; justify-content: space-between; align-items: center; gap: 8px;' }, [
								el('strong', { style: 'font-size: 13.5px; color: #0f172a;', text: wName }),
								el('span', {
									class: m.cohort_bucket === 'D' ? 'mkt-pill-btn is-amber' : 'mkt-pill-btn is-teal',
									style: 'font-size: 11px;',
									text: cDays + ' / 8 ngày' + (m.cohort_bucket === 'D' ? ' (Đến hạn XM)' : ''),
								}),
							]),
							el('div', {
								style: 'font-size: 12px; color: #475569; margin-top: 4px;',
								text: anonMode ? 'Nhận việc: ' + startD : 'SĐT: ' + phone + ' • Nhận việc: ' + startD,
							}),
							el(
								'div',
								{
									style:
										'margin-top: 7px; width: 100%; height: 6px; background: #f1f5f9; border-radius: 999px; overflow: hidden;',
								},
								[fill]
							),
						]
					)
				)
			})
		}

		const cardB = el('div', { class: 'mkt-feed-card' }, [
			el('div', { class: 'mkt-feed-header' }, [
				el('h3', { class: 'mkt-feed-title', text: '🕒 Danh Sách Cần Theo Dõi Ngày Đi Làm (1–7 Ngày)' }),
				el('span', {
					class: 'mkt-pill-btn is-teal',
					text: number(monitoring.length),
				}),
			]),
			monListEl,
		])

		// 3. Nhật Ký CSKH Gần Nhất
		const logListEl = el('div', { class: 'mkt-feed-list' })
		if (!recentLogs.length) {
			logListEl.appendChild(
				el('div', {
					style: 'padding: 24px 16px; text-align: center; color: #94a3b8; font-size: 12.5px;',
					text: 'Chưa có nhật ký liên hệ CSKH nào trong kỳ đang lọc',
				})
			)
		} else {
			recentLogs.forEach(function (lg, idx) {
				const rawPerf = lg.attributed_user || lg.current_owner || ''
				const performer = anonMode
					? isAnonymousStaffCode(rawPerf)
						? 'Nhân sự ' + String(rawPerf).trim().toUpperCase()
						: 'CSKH ẩn danh'
					: rawPerf || 'CSKH'
				const ts = lg.occurred_at ? cskh.formatDate(lg.occurred_at) : '—'
				const wName = anonMode
					? 'NLĐ #' + String(lg.row_index || idx + 1)
					: lg.worker_name || lg.display_name || lg.worker_code || 'NLĐ'
				const phone = anonMode ? '' : lg.primary_phone || lg.national_phone || ''
				const stageLbl = STAGE_LABELS[lg.worker_stage] || lg.worker_stage || 'Đang chăm sóc'
				const srcLbl = SOURCE_LABELS[lg.cycle_source_group] || lg.cycle_source_group || ''
				const noteTxt = anonMode
					? lg.outcome_code || 'Đã ghi nhận kết quả liên hệ chăm sóc'
					: lg.attempt_note || lg.outcome_code || 'Đã ghi nhận kết quả liên hệ chăm sóc'

				logListEl.appendChild(
					el(
						'button',
						{
							type: 'button',
							class: 'mkt-feed-item',
							onclick: function () {
								if (!anonMode && caps.pii && lg.work_item) {
									openInlineRecordDrawer(lg.work_item)
								} else {
									openConstituentDrilldown('contact_logs_in_period', '', 'Nhật ký CSKH gần nhất')
								}
							},
						},
						[
							el('div', { style: 'display: flex; justify-content: space-between; align-items: center; gap: 8px;' }, [
								el('strong', { style: 'font-size: 12px; color: #1d4ed8;', text: performer }),
								el('span', { style: 'font-size: 11px; color: #94a3b8;', text: ts }),
							]),
							el('div', {
								style: 'font-size: 12.5px; font-weight: 600; color: #0f172a; margin-top: 3px;',
								text: (anonMode ? '' : 'NLĐ: ') + wName + (phone ? ' (' + phone + ')' : ''),
							}),
							el('div', { style: 'display: flex; align-items: center; gap: 6px; margin-top: 4px;' }, [
								el('span', {
									class: 'mkt-pill-btn is-slate',
									style: 'font-size: 10.5px; padding: 1px 7px;',
									text: stageLbl,
								}),
								srcLbl
									? el('span', {
											style: 'font-size: 11px; color: #64748b;',
											text: '• ' + srcLbl,
										})
									: null,
							]),
							el('div', {
								style: 'font-size: 12px; color: #475569; margin-top: 4px;',
								text: noteTxt,
							}),
						]
					)
				)
			})
		}

		const cardC = el('div', { class: 'mkt-feed-card' }, [
			el('div', { class: 'mkt-feed-header' }, [
				el('h3', { class: 'mkt-feed-title', text: '📞 Nhật Ký CSKH Gần Nhất' }),
			]),
			logListEl,
		])

		bottomGrid.appendChild(cardA)
		bottomGrid.appendChild(cardB)
		bottomGrid.appendChild(cardC)
	}

	function renderMarketingOverview(mktData, board) {
		const card = document.getElementById('care-acceptance-card')
		const summaryBox = document.getElementById('care-accept-summary')
		const cohortBox = document.getElementById('mkt-cohort-summary')
		const funnelBox = document.getElementById('mkt-funnel-box')
		const sourceChartBox = document.getElementById('mkt-source-chart-box')
		const bottomGrid = document.getElementById('mkt-bottom-operational-grid')
		const listsBox = document.getElementById('care-accept-lists')
		const staffBox = document.getElementById('care-accept-staff')
		if (!card || !summaryBox) return
		cskh.clear(summaryBox)
		if (cohortBox) cskh.clear(cohortBox)
		if (funnelBox) cskh.clear(funnelBox)
		if (sourceChartBox) cskh.clear(sourceChartBox)
		if (bottomGrid) cskh.clear(bottomGrid)
		if (listsBox) cskh.clear(listsBox)
		if (staffBox) cskh.clear(staffBox)

		if (!mktData && (!board || !board.summary)) {
			card.hidden = true
			return
		}
		card.hidden = false

		const ovAllowPii = mktData && mktData.allow_pii !== undefined ? Boolean(mktData.allow_pii) : Boolean(caps.pii)
		if (mktData && mktData.filter_options) {
			populateFilterOptions(mktData.filter_options, mktData.filters || {}, ovAllowPii)
		}

		const stock = (mktData && mktData.current_stock) || {}
		const flow = (mktData && mktData.in_period) || {}
		const cohort = (mktData && mktData.cohort_retention) || {}
		const cycConv = (mktData && mktData.cycle_conversion) || {}
		const staffRows = (mktData && mktData.per_staff) || (board && board.per_staff) || []

		// 1. Six Top KPI Cards
		renderTop6KpiCards(summaryBox, stock, flow, cohort, cycConv)

		// 2. Detailed Per-CSKH Staff Table right below the 6 cards
		renderPerStaffTable(staffBox, staffRows, ovAllowPii)

		// 3. Conversion Funnel (+ Cohort Retention) & 4-Source Comparison Chart
		renderFunnelAndCohort(funnelBox, cohortBox, stock, flow, cohort, cycConv, ovAllowPii)
		renderFourSourceChart(sourceChartBox, (mktData && mktData.by_source_rows) || [])

		// 4. Bottom 3 Operational Cards
		renderBottomThreeCards(bottomGrid, mktData)

		// 5. Restore open drill-down if active
		if (activeDrillMetric) {
			openConstituentDrilldown(activeDrillMetric, activeDrillStaff, activeDrillLabel, { scroll: false })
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
		const hasMarketingCard = Boolean(document.getElementById('care-acceptance-card'))
		lastAsOfText = updatedText

		const roleEl = document.getElementById('care-role')
		if (roleEl) roleEl.textContent = t('Role view') + ': ' + resolveRoleLabel()
		const scopeEl = document.getElementById('care-scope')
		if (scopeEl) scopeEl.textContent = t('Care data scope') + ': ' + scopeText
		const dayEl = document.getElementById('care-day')
		if (dayEl) dayEl.textContent = t('Calendar day') + ': ' + cskh.formatDateOnly(day.date)
		const updEl = document.getElementById('care-updated')
		if (updEl)
			updEl.textContent =
				t('Care data updated') + ': ' + updatedText + ' · ' + (tz.effective || 'Asia/Ho_Chi_Minh')

		const tzNote = document.getElementById('care-tz-note')
		if (tzNote) {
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
		}

		const bodBanner = document.getElementById('care-bod-banner')
		if (bodBanner) {
			if (!caps.pii) {
				bodBanner.hidden = false
				bodBanner.textContent = t(
					'Aggregate-only executive view: worker names, phone numbers, and personal identifiers are never transmitted to this screen.'
				)
			} else {
				bodBanner.hidden = true
				bodBanner.textContent = ''
			}
		}

		const emptyBanner = document.getElementById('care-empty')
		if (emptyBanner) {
			if (Number(w.active || 0) === 0 && Number(cb.open || 0) === 0) {
				emptyBanner.hidden = hasMarketingCard
				cskh.clear(emptyBanner)
				let emptyDetail = t(
					'You currently have zero assigned care work items and zero open callbacks. New worker records will appear here once assigned.'
				)
				if (!caps.pii) {
					emptyDetail = t(
						'There are currently zero active care work items or open callbacks across the authorized scope.'
					)
				} else if (caps.leader || caps.admin) {
					emptyDetail = t(
						'There are currently zero active care work items in this scope. Open Customer pool or Assignment to distribute records by source.'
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
		}

		const metrics = document.getElementById('care-metrics')
		if (metrics) {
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
		}

		const priorityEyebrow = document.getElementById('care-priority-eyebrow')
		const priorityTitle = document.getElementById('care-priority-title')
		const openSummary = document.getElementById('care-open-summary')
		if (openSummary) {
			openSummary.textContent = formatTemplate(t('Total open care callbacks in scope: {0}'), [
				number(cb.open),
			])
		}

		const priorities = document.getElementById('care-priorities')
		if (priorities) {
			cskh.clear(priorities)
			if (!caps.pii) {
				if (priorityEyebrow) priorityEyebrow.textContent = t('Executive care summary')
				if (priorityTitle) priorityTitle.textContent = t('Aggregate care volume & attention areas')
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
				if (priorityEyebrow) priorityEyebrow.textContent = t('Team care coordination')
				if (priorityTitle) priorityTitle.textContent = t('Team priorities & bottlenecks today')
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
				if (priorityEyebrow) priorityEyebrow.textContent = t('Daily worker care')
				if (priorityTitle) priorityTitle.textContent = t('Care priorities today')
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
		}

		const bottlenecksCard = document.getElementById('care-bottlenecks-card')
		const bottlenecksGrid = document.getElementById('care-bottlenecks')
		if (bottlenecksGrid) cskh.clear(bottlenecksGrid)
		if (bottlenecksCard && bottlenecksGrid && (caps.leader || caps.admin || !caps.pii)) {
			bottlenecksCard.hidden = hasMarketingCard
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
		} else if (bottlenecksCard) {
			bottlenecksCard.hidden = true
		}

		const dnc = document.getElementById('care-dnc')
		if (dnc) {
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
		}

		const sla = document.getElementById('care-sla')
		if (sla) {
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
		if (refresh) refresh.disabled = true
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
				const canonicalParams = buildCanonicalFilterParams(filters)
				persistOverviewFilters()
				let mktPrimaryErr = null
				const pair = await Promise.all([
					cskh.get('crm_cskh.api.marketing_crm.get_cskh_overview', canonicalParams).catch(function (err) {
						mktPrimaryErr = err
						return null
					}),
					cskh
						.get('crm_cskh.api.marketing_crm.get_placement_cohort_report', canonicalParams)
						.catch(function () {
							return null
						}),
				])
				if (pair[0] && typeof pair[0] === 'object' && pair[0].summary_cards) {
					mktData = normalizeCanonicalMarketingOverview(pair[0], pair[1], filters)
				} else {
					let mktFallbackErr = null
					const fbData = await cskh
						.get('crm_cskh.api.worker_marketing_ui.marketing_overview', filters)
						.catch(function (err) {
							mktFallbackErr = err
							return null
						})
					if (
						fbData &&
						typeof fbData === 'object' &&
						(fbData.current_stock || fbData.in_period || fbData.summary_cards)
					) {
						mktData = fbData.summary_cards
							? normalizeCanonicalMarketingOverview(fbData, pair[1], filters)
							: fbData
					} else {
						const mktOutageErr =
							mktPrimaryErr || mktFallbackErr || new Error('Invalid marketing overview response')
						if (!mktOutageErr.code) mktOutageErr.code = 'INVALID_REQUEST'
						throw mktOutageErr
					}
				}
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
				dataWrap.hidden = true
				const accEl = document.getElementById('care-acceptance-card')
				if (accEl) accEl.hidden = true
				const msg =
					t('Care overview could not load. Refresh to try again.') +
					(detail ? ' — ' + detail : '')
				renderNotice('is-error', msg, t('Try again'))
			}
		} finally {
			busy = false
			if (refresh) refresh.disabled = false
			root.setAttribute('aria-busy', 'false')
		}
	}

	if (refresh) refresh.addEventListener('click', load)
	restoreOverviewFilters()

	if (toggleAdvancedBtn && advancedDrawer) {
		toggleAdvancedBtn.addEventListener('click', function () {
			const nextOpen = Boolean(advancedDrawer.hidden)
			advancedDrawer.hidden = !nextOpen
			toggleAdvancedBtn.setAttribute('aria-expanded', nextOpen ? 'true' : 'false')
		})
	}

	if (quickSourceSelect) {
		quickSourceSelect.addEventListener('change', function () {
			if (sourceInput) sourceInput.value = quickSourceSelect.value || ''
			load()
		})
	}
	if (sourceInput) {
		sourceInput.addEventListener('change', function () {
			if (!quickSourceSelect) return
			const raw = sourceInput.value.trim()
			if (!raw) {
				quickSourceSelect.value = ''
				return
			}
			const cl = classifyOverviewSource(raw)
			const targetVal = cl.source || raw
			const hasOption = Array.prototype.some.call(quickSourceSelect.options || [], function (o) {
				return o.value === targetVal
			})
			if (!hasOption && cl.kind === 'detail') {
				quickSourceSelect.appendChild(el('option', { value: targetVal, text: targetVal }))
			}
			quickSourceSelect.value = hasOption || cl.kind === 'detail' ? targetVal : ''
		})
	}

	const applyBtn = document.getElementById('mkt-apply-filters')
	if (applyBtn) {
		applyBtn.addEventListener('click', load)
	}
	const resetBtn = document.getElementById('mkt-reset-filters')
	if (resetBtn) {
		resetBtn.addEventListener('click', function () {
			const def30 = computePresetDateRange('30d')
			updatePresetButtonsUI('30d')
			if (dateFromInput) dateFromInput.value = def30.date_from
			if (dateToInput) dateToInput.value = def30.date_to
			if (teamSelect) teamSelect.value = ''
			if (staffSelect) staffSelect.value = ''
			if (sourceModeSelect) sourceModeSelect.value = 'cycle'
			if (sourceInput) sourceInput.value = ''
			if (quickSourceSelect) quickSourceSelect.value = ''
			if (referrerInput) referrerInput.value = ''
			if (companyInput) companyInput.value = ''
			activeDrillMetric = ''
			activeDrillStaff = ''
			activeDrillLabel = ''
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
	].forEach(function (ctrl) {
		if (!ctrl) return
		ctrl.addEventListener('change', function () {
			if (ctrl === dateFromInput || ctrl === dateToInput) {
				updatePresetButtonsUI('custom')
			}
			load()
		})
	})

	function applyPeriodPreset(presetKey) {
		const rng = computePresetDateRange(presetKey)
		updatePresetButtonsUI(presetKey)
		if (dateFromInput) dateFromInput.value = rng.date_from
		if (dateToInput) dateToInput.value = rng.date_to
		load()
	}

	if (presetToday) {
		presetToday.addEventListener('click', function () {
			applyPeriodPreset('today')
		})
	}
	if (preset7d) {
		preset7d.addEventListener('click', function () {
			applyPeriodPreset('7d')
		})
	}
	if (presetMonth) {
		presetMonth.addEventListener('click', function () {
			applyPeriodPreset('30d')
		})
	}
	if (presetAll) {
		presetAll.addEventListener('click', function () {
			applyPeriodPreset('all')
		})
	}

	if (exportCsvBtn) {
		exportCsvBtn.addEventListener('click', async function () {
			await triggerMarketingExcelExport('overview_per_cskh', {}, exportCsvBtn)
		})
	}
	if (exportOverviewXlsxBtn) {
		exportOverviewXlsxBtn.addEventListener('click', async function () {
			await triggerMarketingExcelExport('overview_per_cskh', {}, exportOverviewXlsxBtn)
		})
	}
	if (exportCohortXlsxBtn) {
		exportCohortXlsxBtn.addEventListener('click', async function () {
			await triggerMarketingExcelExport('placement_cohort', {}, exportCohortXlsxBtn)
		})
	}

	window.setInterval(checkStaleSnapshot, 30000)
	document.addEventListener('visibilitychange', function () {
		if (!document.hidden) checkStaleSnapshot()
	})
	window.addEventListener('focus', checkStaleSnapshot)
	load()
})()
