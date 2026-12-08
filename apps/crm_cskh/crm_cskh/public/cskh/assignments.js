/* Assignment & Lead Source Catalog Workspace (`/cskh/phan-cong`).
 *
 * Unified two-tab workspace replacing the legacy Campaigns screen:
 *   - Tab 1 ("Phân công hồ sơ"): pick records or import batches by source,
 *     select Marketing staff, and assign work items without choosing a campaign.
 *   - Tab 2 ("Nguồn khai thác"): browse/search the lead source catalog; actors
 *     with `can_manage_catalog` can add sources manually inline and see
 *     duplicate-name validation errors right inside the form.
 */
(function () {
	'use strict'

	const el = cskh.el
	const t = cskh.t
	const caps = cskh.capabilities() || {}
	const allowPii = !!caps.pii

	const PAGE_SIZE = 20
	const RUNS_PAGE_SIZE = 10
	const readsRecords = cskh.sequencer()
	const readsRuns = cskh.sequencer()
	const readsSources = cskh.sequencer()

	let activeTab = 'records'
	let canAssign = !!(caps.can_assign_records || caps.admin || caps.leader)
	let canManageCatalog = !!(caps.can_manage_catalog || caps.admin)

	let sourceCatalog = []
	let sourceGroups = (window.cskhP2Api && cskhP2Api.DEFAULT_SOURCE_GROUPS) || []
	let staffList = []
	let batchList = []
	let currentPageItems = []

	// Map<leadId, itemSummary>
	const selectedRecords = new Map()
	const selectedStaff = new Set()

	const tabRecordsBtn = document.getElementById('assign-tab-records')
	const tabSourcesBtn = document.getElementById('assign-tab-sources')
	const paneRecords = document.getElementById('assign-pane-records')
	const paneSources = document.getElementById('assign-pane-sources')
	const tabRecordsCount = document.getElementById('assign-tab-records-count')
	const tabSourcesCount = document.getElementById('assign-tab-sources-count')

	const recordsAlert = document.getElementById('assign-records-alert')
	const readonlyBanner = document.getElementById('assign-readonly-banner')
	const filterSource = document.getElementById('assign-filter-source')
	const filterBatch = document.getElementById('assign-filter-batch')
	const filterState = document.getElementById('assign-filter-state')
	const filterSearch = document.getElementById('assign-filter-search')
	const batchWrap = document.getElementById('assign-batch-wrap')
	const stateWrap = document.getElementById('assign-state-wrap')
	const searchWrap = document.getElementById('assign-search-wrap')
	const summaryMetrics = document.getElementById('assign-summary-metrics')
	const assignLayout = document.getElementById('assign-layout')
	const recordsCard = document.getElementById('assign-records-card')
	const batchesCard = document.getElementById('assign-batches-card')
	const metricTotal = document.getElementById('assign-metric-total')
	const metricSelected = document.getElementById('assign-metric-selected')
	const metricStaff = document.getElementById('assign-metric-staff')

	const runsAlert = document.getElementById('assign-runs-alert')
	const runsLoading = document.getElementById('assign-runs-loading')
	const runsEmpty = document.getElementById('assign-runs-empty')
	const runsTable = document.getElementById('assign-runs-table')
	const runsRows = document.getElementById('assign-runs-rows')
	const runsActorTh = document.getElementById('assign-runs-actor-th')

	const recordsLoading = document.getElementById('assign-records-loading')
	const recordsEmpty = document.getElementById('assign-records-empty')
	const recordsTable = document.getElementById('assign-records-table')
	const recordsRows = document.getElementById('assign-records-rows')
	const checkAllBox = document.getElementById('assign-check-all')

	const scopeModeSelect = document.getElementById('assign-scope-mode')
	const limitWrap = document.getElementById('assign-limit-wrap')
	const batchLimitInput = document.getElementById('assign-batch-limit')
	const distModeSelect = document.getElementById('assign-dist-mode')
	const staffLoading = document.getElementById('assign-staff-loading')
	const staffListEl = document.getElementById('assign-staff-list')
	const reasonInput = document.getElementById('assign-reason')
	const submitSummaryEl = document.getElementById('assign-submit-summary')
	const submitBtn = document.getElementById('assign-submit-btn')
	const resultBox = document.getElementById('assign-result-box')
	const actionCard = document.getElementById('assign-action-card')

	const sourcesAlert = document.getElementById('sources-alert')
	const openCreateBtn = document.getElementById('sources-open-create-btn')
	const readonlySourceNote = document.getElementById('sources-readonly-note')
	const createPanel = document.getElementById('sources-create-panel')
	const closeCreateBtn = document.getElementById('sources-close-create-btn')
	const cancelCreateBtn = document.getElementById('source-create-cancel')
	const createForm = document.getElementById('sources-create-form')
	const createErrorBox = document.getElementById('source-create-error')
	const createNameInput = document.getElementById('source-create-name')
	const createGroupSelect = document.getElementById('source-create-group')
	const createSubmitBtn = document.getElementById('source-create-submit')
	const sourcesSearch = document.getElementById('sources-search')
	const sourcesFilterGroup = document.getElementById('sources-filter-group')
	const sourcesLoading = document.getElementById('sources-loading')
	const sourcesEmpty = document.getElementById('sources-empty')
	const sourcesTable = document.getElementById('sources-table')
	const sourcesRows = document.getElementById('sources-rows')

	const pager = cskh.pager({
		pageSize: PAGE_SIZE,
		range: document.getElementById('assign-records-range'),
		prev: document.getElementById('assign-records-prev'),
		next: document.getElementById('assign-records-next'),
	})
	const runsPager = cskh.pager({
		pageSize: RUNS_PAGE_SIZE,
		range: document.getElementById('assign-runs-range'),
		prev: document.getElementById('assign-runs-prev'),
		next: document.getElementById('assign-runs-next'),
	})

	if (searchWrap && !allowPii) {
		searchWrap.hidden = true
	}

	const STATE_LABELS = {
		eligible: 'Not distributed',
		idle: 'Not distributed',
		idle_leads: 'Not distributed',
		queued: 'Queued',
		assigned: 'Assigned',
		in_progress: 'In progress',
		on_hold: 'On hold',
		conflict: 'Conflict',
		revoked: 'Revoked',
		closed: 'Closed',
		invalid: 'Data error',
	}

	function isCanonicalGroupCode(value) {
		const clean = String(value || '').trim().toLowerCase()
		if (!clean) return false
		return sourceGroups.some(function (g) {
			return g && String(g.code || '').toLowerCase() === clean
		})
	}

	function normalizeAssignableItem(raw) {
		if (!raw) return null
		const recType = raw.record_type || ''
		let state = raw.state || raw.status || 'eligible'
		if (state === 'idle' || recType === 'idle_leads') state = 'idle'
		const srcDetail =
			raw.cycle_source_detail ||
			raw.initial_source_detail ||
			raw.source ||
			raw.source_detail ||
			''
		const srcGroup =
			raw.cycle_source_group ||
			raw.initial_source_group ||
			raw.source_group ||
			findSourceGroupForName(srcDetail) ||
			''
		const leadId = raw.lead || ''
		const wiId = raw.work_item || ''
		const key = wiId || leadId
		return {
			key: key,
			record_type: recType || (state === 'queued' ? 'queued' : state === 'assigned' || state === 'in_progress' || state === 'on_hold' ? 'assigned' : 'idle_leads'),
			lead: leadId,
			work_item: wiId,
			worker_code: raw.worker_code || '',
			display_name: raw.display_name || '',
			phone: raw.national_phone || raw.phone || '',
			source: srcDetail || srcGroup,
			source_group: srcGroup,
			batch: raw.import_batch || raw.batch || '',
			state: state,
			owner: raw.assigned_to || raw.owner || '',
			created_at: raw.created_at || '',
		}
	}

	function isItemSelectable(it) {
		if (!canAssign || !it || !it.key) return false
		return (
			it.state === 'eligible' ||
			it.state === 'idle' ||
			it.state === 'queued' ||
			it.state === 'assigned' ||
			it.state === 'in_progress' ||
			it.state === 'on_hold'
		)
	}

	function stateLabel(value) {
		return t(STATE_LABELS[value] || 'Not distributed')
	}

	function stateBadgeClass(value) {
		if (value === 'assigned' || value === 'in_progress') return cskh.stateBadge('assigned')
		if (value === 'queued' || value === 'on_hold') return cskh.stateBadge('queued')
		if (value === 'conflict') return cskh.stateBadge('conflict')
		if (value === 'revoked') return cskh.stateBadge('revoked')
		if (value === 'closed' || value === 'invalid') return cskh.stateBadge('closed')
		return cskh.stateBadge('eligible')
	}

	function setActiveTab(tabKey, pushUrl) {
		activeTab = tabKey === 'sources' ? 'sources' : 'records'
		const isRecords = activeTab === 'records'
		if (tabRecordsBtn) {
			tabRecordsBtn.classList.toggle('is-active', isRecords)
			tabRecordsBtn.setAttribute('aria-selected', isRecords ? 'true' : 'false')
		}
		if (tabSourcesBtn) {
			tabSourcesBtn.classList.toggle('is-active', !isRecords)
			tabSourcesBtn.setAttribute('aria-selected', !isRecords ? 'true' : 'false')
		}
		if (paneRecords) paneRecords.hidden = !isRecords
		if (paneSources) paneSources.hidden = isRecords
		if (pushUrl) {
			try {
				const url = new URL(window.location.href)
				if (activeTab === 'sources') {
					url.searchParams.set('tab', 'sources')
				} else {
					url.searchParams.delete('tab')
				}
				window.history.replaceState({}, '', url.pathname + url.search)
			} catch (_err) {
				/* ignore */
			}
		}
	}

	function resolveActiveSourceFilter() {
		const raw = filterSource ? filterSource.value : ''
		if (window.cskhP2Api && cskhP2Api.classifySourceFilter) {
			return cskhP2Api.classifySourceFilter(raw, sourceCatalog)
		}
		const clean = String(raw || '').trim()
		return {
			kind: clean ? 'detail' : null,
			value: clean,
			source: clean,
			source_group: '',
			source_detail: clean,
		}
	}

	function applyRoleControls() {
		const isInteractiveAssign = Boolean(canAssign && allowPii)
		if (readonlyBanner) readonlyBanner.hidden = isInteractiveAssign
		if (recordsCard) recordsCard.hidden = !isInteractiveAssign
		if (batchesCard) batchesCard.hidden = !isInteractiveAssign
		if (actionCard) {
			actionCard.hidden = !isInteractiveAssign
			if (!isInteractiveAssign && submitBtn) {
				submitBtn.disabled = true
			}
		}
		if (assignLayout) {
			assignLayout.hidden = !isInteractiveAssign
			assignLayout.classList.toggle('is-readonly-layout', !isInteractiveAssign)
		}
		if (batchWrap) batchWrap.hidden = !isInteractiveAssign
		if (stateWrap) stateWrap.hidden = !isInteractiveAssign
		if (searchWrap) searchWrap.hidden = !isInteractiveAssign
		if (summaryMetrics) summaryMetrics.hidden = !isInteractiveAssign
		if (runsActorTh) runsActorTh.hidden = !allowPii
		if (openCreateBtn) openCreateBtn.hidden = !canManageCatalog
		if (readonlySourceNote) readonlySourceNote.hidden = canManageCatalog
		if (!canManageCatalog && createPanel) {
			createPanel.hidden = true
		}
		updateSubmitSummary()
	}

	function populateGroupSelects() {
		;[createGroupSelect, sourcesFilterGroup].forEach(function (sel, idx) {
			if (!sel) return
			const prev = sel.value
			cskh.clear(sel)
			sel.appendChild(
				el('option', {
					value: '',
					text: idx === 0 ? t('Select report group...') : t('All groups'),
				})
			)
			sourceGroups.forEach(function (g) {
				if (!g || !g.code) return
				sel.appendChild(el('option', { value: g.code, text: g.label_vi || g.label || g.code }))
			})
			if (prev) sel.value = prev
		})
	}

	function syncSourceFilterDropdown() {
		if (!filterSource) return
		cskhP2Api.populateSourceSelect(filterSource, sourceCatalog, {
			includeAll: true,
			allLabel: t('All sources'),
			showGroup: true,
			sourceGroups: sourceGroups,
			preserveUnknownValue: true,
		})
	}

	function findSourceGroupForName(sourceName) {
		const clean = String(sourceName || '').trim().toLowerCase()
		if (!clean) return ''
		for (let i = 0; i < sourceCatalog.length; i += 1) {
			const it = sourceCatalog[i]
			if (it && it.source_name.toLowerCase() === clean) {
				return it.source_group || ''
			}
		}
		for (let i = 0; i < sourceGroups.length; i += 1) {
			if (sourceGroups[i] && sourceGroups[i].code.toLowerCase() === clean) {
				return sourceGroups[i].code
			}
		}
		return ''
	}

	function updateSubmitSummary() {
		if (metricSelected) {
			metricSelected.textContent = cskh.formatNumber(selectedRecords.size)
		}
		if (!submitSummaryEl) return
		cskh.clear(submitSummaryEl)

		const scopeMode = scopeModeSelect ? scopeModeSelect.value : 'selected'
		const distMode = distModeSelect ? distModeSelect.value : 'explicit_user'
		const srcVal = filterSource ? filterSource.value : ''
		const batchVal = filterBatch ? filterBatch.value : ''
		const staffCount = selectedStaff.size

		let targetDesc = ''
		if (scopeMode === 'selected') {
			targetDesc =
				selectedRecords.size > 0
					? 'Đang chọn ' + cskh.formatNumber(selectedRecords.size) + ' hồ sơ để giao.'
					: 'Chưa chọn hồ sơ nào trong danh sách bên trái.'
		} else {
			const parts = []
			if (batchVal) parts.push('Lô ' + batchVal)
			if (srcVal) parts.push('Nguồn ' + srcVal)
			targetDesc = parts.length
				? 'Giao toàn bộ hồ sơ chờ chia thuộc: ' + parts.join(' · ') + '.'
				: 'Chọn ít nhất 1 Nguồn khai thác hoặc Lô nhập ở bộ lọc bên trên để giao hàng loạt.'
		}

		const staffDesc =
			staffCount > 0
				? (distMode === 'round_robin' ? 'Chia đều cho ' : 'Giao cho ') +
				  staffCount +
				  ' nhân viên.'
				: 'Vui lòng chọn ít nhất 1 nhân viên nhận việc.'

		submitSummaryEl.appendChild(el('div', { text: targetDesc }))
		submitSummaryEl.appendChild(el('div', { class: 'cskh-muted', text: staffDesc }))

		if (submitBtn) {
			const hasTarget =
				scopeMode === 'batch_or_source'
					? Boolean(batchVal || srcVal)
					: selectedRecords.size > 0
			submitBtn.disabled = !canAssign || !hasTarget || staffCount === 0
		}
	}

	function renderStaffPicker() {
		if (!staffListEl) return
		cskh.clear(staffListEl)
		if (staffLoading) staffLoading.hidden = true
		if (metricStaff) metricStaff.textContent = cskh.formatNumber(staffList.length)

		if (!canAssign) {
			staffListEl.appendChild(
				el('div', {
					class: 'cskh-muted',
					style: 'font-size: 12.5px;',
					text: t('Read-only role: staff selection is disabled.'),
				})
			)
			updateSubmitSummary()
			return
		}

		if (!staffList.length) {
			staffListEl.appendChild(
				el('div', {
					class: 'cskh-alert is-empty',
					text: t('No eligible Marketing staff found in your scope.'),
				})
			)
			updateSubmitSummary()
			return
		}

		const isSingle = (distModeSelect ? distModeSelect.value : 'explicit_user') === 'explicit_user'
		if (isSingle && selectedStaff.size > 1) {
			const first = Array.from(selectedStaff)[0]
			selectedStaff.clear()
			if (first) selectedStaff.add(first)
		}

		staffList.forEach(function (staff) {
			const userId = staff.user || staff.name || ''
			if (!userId) return
			const checked = selectedStaff.has(userId)
			const input = el('input', {
				type: isSingle ? 'radio' : 'checkbox',
				name: 'assign-staff-choice',
				value: userId,
			})
			input.checked = checked
			input.addEventListener('change', function () {
				if (isSingle) {
					selectedStaff.clear()
					if (input.checked) selectedStaff.add(userId)
				} else if (input.checked) {
					selectedStaff.add(userId)
				} else {
					selectedStaff.delete(userId)
				}
				updateSubmitSummary()
			})
			const displayName =
				staff.full_name && staff.full_name !== userId
					? staff.full_name
					: userId
			staffListEl.appendChild(
				el('label', { class: 'cskh-staff-option' + (checked ? ' is-selected' : '') }, [
					input,
					el('span', { class: 'cskh-staff-option-copy' }, [
						el('strong', { text: displayName }),
						el('span', { class: 'cskh-muted', text: userId }),
					]),
				])
			)
		})
		updateSubmitSummary()
	}

	function syncCheckAllState() {
		if (!checkAllBox) return
		const selectable = currentPageItems.filter(isItemSelectable)
		if (!selectable.length) {
			checkAllBox.checked = false
			checkAllBox.indeterminate = false
			return
		}
		let checkedCount = 0
		selectable.forEach(function (it) {
			if (selectedRecords.has(it.key)) checkedCount += 1
		})
		checkAllBox.checked = checkedCount === selectable.length
		checkAllBox.indeterminate = checkedCount > 0 && checkedCount < selectable.length
	}

	function renderRecordsTable(items) {
		currentPageItems = (items || []).map(normalizeAssignableItem).filter(Boolean)
		cskh.clear(recordsRows)
		if (!currentPageItems.length) {
			if (recordsTable) recordsTable.hidden = true
			if (recordsEmpty) recordsEmpty.hidden = false
			syncCheckAllState()
			return
		}
		if (recordsEmpty) recordsEmpty.hidden = true
		currentPageItems.forEach(function (item, idx) {
			const rowKey = item.key
			const leadId = item.lead || ''
			const selectable = isItemSelectable(item) && allowPii
			const cb = el('input', {
				type: 'checkbox',
				'aria-label': allowPii ? item.display_name || leadId : '#' + String(idx + 1),
			})
			cb.disabled = !selectable
			cb.checked = Boolean(selectable && selectedRecords.has(rowKey))
			cb.addEventListener('change', function () {
				if (cb.checked) {
					selectedRecords.set(rowKey, {
						key: rowKey,
						record_type: item.record_type,
						lead: leadId,
						work_item: item.work_item || '',
						source: item.source || '',
						batch: item.batch || '',
					})
				} else {
					selectedRecords.delete(rowKey)
				}
				syncCheckAllState()
				updateSubmitSummary()
			})

			const srcName = item.source || item.source_group || '—'
			const grpCode = item.source_group || findSourceGroupForName(item.source)
			const grpLabel = grpCode ? cskhP2Api.sourceGroupLabel(grpCode, sourceGroups) : ''
			const srcCellChildren = [el('span', { text: srcName })]
			if (grpLabel && grpLabel.toLowerCase() !== String(srcName).toLowerCase()) {
				srcCellChildren.push(
					el('span', {
						class: 'cskh-source-group-tag',
						text: grpLabel,
					})
				)
			}

			recordsRows.appendChild(
				el('tr', {}, [
					el('td', {}, [cb]),
					el('td', {
						text: allowPii
							? item.display_name || leadId || '—'
							: '#' + String((pager.page() - 1) * PAGE_SIZE + idx + 1),
					}),
					el('td', {
						class: 'cskh-mono',
						text: allowPii && item.phone ? cskh.maskPhone(item.phone) : '—',
					}),
					el('td', {}, [el('div', { class: 'cskh-source-cell' }, srcCellChildren)]),
					el('td', { class: 'cskh-mono', text: allowPii ? item.batch || '—' : '—' }),
					el('td', {}, [
						el('span', {
							class: stateBadgeClass(item.state),
							text: stateLabel(item.state),
						}),
					]),
					el('td', {
						text: allowPii
							? item.owner || t('No data')
							: item.is_assigned || item.state === 'assigned' || item.owner
								? t('Assigned')
								: t('No data'),
					}),
					el('td', { text: cskh.formatDate(item.created_at) }),
				])
			)
		})
		if (recordsTable) recordsTable.hidden = false
		syncCheckAllState()
		updateSubmitSummary()
	}

	async function loadRecords(preselectLead) {
		if (!canAssign || !allowPii) {
			if (recordsLoading) recordsLoading.hidden = true
			if (recordsTable) recordsTable.hidden = true
			if (recordsEmpty) recordsEmpty.hidden = true
			return
		}
		if (recordsLoading) recordsLoading.hidden = false
		if (recordsTable) recordsTable.hidden = true
		if (recordsEmpty) recordsEmpty.hidden = true
		cskh.clear(recordsAlert)

		const recTypeVal = (filterState && filterState.value) || 'all_unassigned'
		const srcFilter = resolveActiveSourceFilter()
		const batchVal = filterBatch ? filterBatch.value : ''
		const searchVal = allowPii && filterSearch ? filterSearch.value.trim() : ''

		const token = readsRecords.next()
		try {
			const data = await cskhP2Api.listAssignableRecords({
				page: pager.page(),
				page_size: PAGE_SIZE,
				record_type: recTypeVal,
				source: srcFilter.source || '',
				source_group: srcFilter.source_group || '',
				source_detail: srcFilter.source_detail || '',
				import_batch: batchVal,
				search: searchVal,
			})
			if (token !== readsRecords.current()) return
			if (data && Array.isArray(data.eligible_targets) && data.eligible_targets.length) {
				staffList = data.eligible_targets
				renderStaffPicker()
			}

			const total = Number((data && data.total) || 0)
			pager.setTotal(total)
			pager.render()
			if (metricTotal) metricTotal.textContent = cskh.formatNumber(total)
			if (tabRecordsCount) tabRecordsCount.textContent = cskh.formatNumber(total)
			const rawItems = (data && data.items) || []
			const normalized = rawItems.map(normalizeAssignableItem).filter(Boolean)
			if (preselectLead && canAssign) {
				normalized.forEach(function (it) {
					if (it && it.lead === preselectLead && isItemSelectable(it)) {
						selectedRecords.set(it.key, {
							key: it.key,
							record_type: it.record_type,
							lead: it.lead,
							work_item: it.work_item || '',
							source: it.source || '',
							batch: it.batch || '',
						})
					}
				})
			}
			renderRecordsTable(normalized)
		} catch (err) {
			if (token !== readsRecords.current()) return
			cskh.renderError(recordsAlert, err)
		} finally {
			if (recordsLoading) recordsLoading.hidden = true
		}
	}

	function runStatusBadgeClass(status) {
		const s = String(status || '').toLowerCase()
		if (s === 'completed') return cskh.stateBadge('assigned')
		if (s === 'completed_with_errors' || s === 'running' || s === 'queued') return cskh.stateBadge('queued')
		if (s === 'failed') return cskh.stateBadge('invalid')
		return cskh.stateBadge('eligible')
	}

	function runStatusLabel(status) {
		const s = String(status || '').toLowerCase()
		const map = {
			completed: t('Completed'),
			completed_with_errors: t('Completed with errors'),
			running: t('Running'),
			queued: t('Queued'),
			failed: t('Failed'),
			planned: t('Preview'),
		}
		return map[s] || status || '—'
	}

	function runModeLabel(mode) {
		if (mode === 'round_robin') return t('Distribute evenly (round-robin)')
		if (mode === 'explicit_user') return t('Assign to 1 staff member')
		return mode || '—'
	}

	function renderAssignmentRuns(items, serverAllowPii) {
		if (!runsRows) return
		cskh.clear(runsRows)
		const showActor = Boolean(allowPii && serverAllowPii !== false)
		if (runsActorTh) runsActorTh.hidden = !showActor
		const list = items || []
		if (!list.length) {
			if (runsTable) runsTable.hidden = true
			if (runsEmpty) runsEmpty.hidden = false
			return
		}
		if (runsEmpty) runsEmpty.hidden = true
		list.forEach(function (run, idx) {
			const grpCode = run.source_group || ''
			const grpLbl = grpCode ? cskhP2Api.sourceGroupLabel(grpCode, sourceGroups) : ''
			const detName = run.source_detail || ''
			const srcChildren = []
			if (detName) {
				srcChildren.push(el('span', { text: detName }))
				if (grpLbl && grpLbl.toLowerCase() !== detName.toLowerCase()) {
					srcChildren.push(el('span', { class: 'cskh-source-group-tag', text: grpLbl }))
				}
			} else if (grpLbl) {
				srcChildren.push(el('span', { class: 'cskh-source-group-tag', text: grpLbl }))
			} else {
				srcChildren.push(el('span', { text: '—' }))
			}
			const assignedTotal = Number(run.assigned_count || 0) + Number(run.reassigned_count || 0)
			const runLabel = showActor
				? run.run_id || '—'
				: '#' + String(run.row_index || (runsPager.page() - 1) * RUNS_PAGE_SIZE + idx + 1)
			const batchLabel = showActor ? run.import_batch || '—' : '—'
			const cells = [
				el('td', { class: 'cskh-mono', text: runLabel }),
				el('td', {}, [el('div', { class: 'cskh-source-cell' }, srcChildren)]),
				el('td', { class: 'cskh-mono', text: batchLabel }),
				el('td', { text: runModeLabel(run.assignment_mode) }),
				el('td', { class: 'num', text: cskh.formatNumber(run.total_matched || 0) }),
				el('td', { class: 'num', text: cskh.formatNumber(assignedTotal) }),
				el('td', { class: 'num', text: cskh.formatNumber(run.skipped_count || 0) }),
				el('td', {}, [
					el('span', {
						class: runStatusBadgeClass(run.status),
						text: runStatusLabel(run.status),
					}),
				]),
			]
			if (showActor) {
				cells.push(el('td', { text: run.requested_by || '—' }))
			}
			cells.push(el('td', { text: cskh.formatDate(run.finished_at || run.started_at) }))
			runsRows.appendChild(el('tr', {}, cells))
		})
		if (runsTable) runsTable.hidden = false
	}

	async function loadAssignmentRuns() {
		if (!runsRows) return
		if (runsLoading) runsLoading.hidden = false
		if (runsTable) runsTable.hidden = true
		if (runsEmpty) runsEmpty.hidden = true
		if (runsAlert) cskh.clear(runsAlert)
		const srcFilter = resolveActiveSourceFilter()
		const batchVal = canAssign && allowPii && filterBatch ? filterBatch.value : ''
		const token = readsRuns.next()
		try {
			const res = await cskhP2Api.listSourceAssignmentRuns({
				source: srcFilter.source || '',
				import_batch: batchVal || '',
				page: runsPager.page(),
				page_size: RUNS_PAGE_SIZE,
			})
			if (token !== readsRuns.current()) return
			const total = Number((res && res.total) || 0)
			runsPager.setTotal(total)
			runsPager.render()
			if ((!canAssign || !allowPii) && tabRecordsCount) {
				tabRecordsCount.textContent = cskh.formatNumber(total)
			}
			const serverAllowPii = res && res.allow_pii !== undefined ? Boolean(res.allow_pii) : allowPii
			renderAssignmentRuns((res && res.items) || [], serverAllowPii)
		} catch (err) {
			if (token !== readsRuns.current()) return
			if (runsAlert) cskh.renderError(runsAlert, err)
		} finally {
			if (runsLoading) runsLoading.hidden = true
		}
	}

	function renderBatches(items) {
		const loading = document.getElementById('assign-batches-loading')
		const empty = document.getElementById('assign-batches-empty')
		const table = document.getElementById('assign-batches-table')
		const rows = document.getElementById('assign-batches-rows')
		if (loading) loading.hidden = true
		if (!rows) return
		cskh.clear(rows)
		batchList = items || []

		if (filterBatch) {
			const prevBatch = filterBatch.value
			cskh.clear(filterBatch)
			filterBatch.appendChild(el('option', { value: '', text: t('All import batches') }))
			batchList.forEach(function (b) {
				const bid = b.name || b.batch_id || b.batch || ''
				if (!bid) return
				const srcLabel = b.source_detail || b.lead_source || b.source_name || cskhP2Api.sourceGroupLabel(b.source_group, sourceGroups)
				filterBatch.appendChild(
					el('option', {
						value: bid,
						text: bid + ' · ' + (b.file_display_name || b.source_file || srcLabel),
					})
				)
			})
			if (prevBatch) {
				if (!filterBatch.querySelector('option[value="' + prevBatch.replace(/"/g, '\\"') + '"]')) {
					filterBatch.appendChild(el('option', { value: prevBatch, text: prevBatch }))
				}
				filterBatch.value = prevBatch
			}
		}

		if (!batchList.length) {
			if (table) table.hidden = true
			if (empty) empty.hidden = false
			return
		}
		if (empty) empty.hidden = true
		batchList.forEach(function (b) {
			const bid = b.name || b.batch_id || b.batch || ''
			const srcName = b.source_detail || b.lead_source || b.source_name || ''
			const srcGrpLbl = cskhP2Api.sourceGroupLabel(b.source_group, sourceGroups)
			const newCnt = Number(b.created_rows !== undefined ? b.created_rows : b.new_rows || 0)
			const pendingCnt = Number(
				b.queued_unassigned_count !== undefined
					? b.queued_unassigned_count
					: b.queued_rows !== undefined
						? b.queued_rows
						: b.unassigned_count !== undefined
							? b.unassigned_count
							: newCnt
			)
			const pickBtn = el('button', {
				type: 'button',
				class: 'cskh-btn is-small is-primary',
				text: t('Select this batch'),
				onclick: function () {
					if (filterBatch) filterBatch.value = bid
					if (filterSource && srcName) {
						if (!filterSource.querySelector('option[value="' + srcName.replace(/"/g, '\\"') + '"]')) {
							filterSource.appendChild(el('option', { value: srcName, text: srcName }))
						}
						filterSource.value = srcName
					}
					if (scopeModeSelect) {
						scopeModeSelect.value = 'batch_or_source'
						if (limitWrap) limitWrap.hidden = false
					}
					pager.goto(1)
					loadRecords()
					updateSubmitSummary()
				},
			})
			if (!canAssign) pickBtn.disabled = true
			rows.appendChild(
				el('tr', {}, [
					el('td', { class: 'cskh-mono', text: bid || '—' }),
					el('td', { text: b.file_display_name || b.source_file || '—' }),
					el('td', { text: srcName ? srcName + ' (' + srcGrpLbl + ')' : srcGrpLbl }),
					el('td', { class: 'num', text: cskh.formatNumber(newCnt) }),
					el('td', { class: 'num', text: cskh.formatNumber(pendingCnt) }),
					el('td', {}, [pickBtn]),
				])
			)
		})
		if (table) table.hidden = false
	}

	async function loadBatches() {
		if (!canAssign || !allowPii) {
			renderBatches([])
			return
		}
		try {
			const res = await cskhP2Api.listImportBatches({ page: 1, page_size: 20 })
			renderBatches((res && res.items) || [])
		} catch (_err) {
			renderBatches([])
		}
	}

	async function loadStaff() {
		if (!canAssign || !allowPii) {
			staffList = []
			renderStaffPicker()
			return
		}
		if (staffLoading) staffLoading.hidden = false
		try {
			const res = await cskhP2Api.listAssignmentStaff()
			staffList = (res && res.items) || []
		} catch (_err) {
			staffList = []
		} finally {
			renderStaffPicker()
		}
	}

	async function submitAssignment() {
		if (!canAssign || !allowPii) return
		cskh.clear(recordsAlert)
		cskh.clear(resultBox)

		const scopeMode = scopeModeSelect ? scopeModeSelect.value : 'selected'
		const distMode = distModeSelect ? distModeSelect.value : 'explicit_user'
		const targets = Array.from(selectedStaff)
		if (!targets.length) {
			cskh.alert(recordsAlert, 'warning', t('Please select at least one Marketing staff member.'))
			return
		}

		// M3-01: Use the EXACT SAME source filter semantics as `list_assignable_records`.
		// Default group labels (e.g. "Facebook Ads") map to `source_group: "facebook_ads"` with
		// `source_detail: null` so detailed sources like "Fanpage KCN VSIP" match cleanly.
		const srcFilter = resolveActiveSourceFilter()
		const batchVal = filterBatch ? filterBatch.value : ''
		const recTypeVal = (filterState && filterState.value) || 'all_unassigned'
		const payload = {
			assignment_mode: distMode,
			target_user: distMode === 'explicit_user' ? targets[0] : null,
			assignment_targets: targets,
			record_type: recTypeVal,
			source: srcFilter.source || null,
			source_group: srcFilter.source_group || null,
			source_detail: srcFilter.source_detail || null,
			import_batch: batchVal || null,
			reason: reasonInput ? reasonInput.value.trim() : '',
		}

		if (scopeMode === 'selected') {
			const leads = []
			const workItems = []
			let hasIdle = false
			selectedRecords.forEach(function (entry) {
				if (entry.lead) leads.push(entry.lead)
				if (entry.work_item) workItems.push(entry.work_item)
				else hasIdle = true
			})
			if (!leads.length && !workItems.length) {
				cskh.alert(recordsAlert, 'warning', t('Please select at least one contact record to assign.'))
				return
			}
			// Match T1B `assign_by_source` rule: send `work_items` when every selected item has a work item;
			// send `leads` (without `work_items`) when selection includes idle leads so both queued & idle match.
			if (!hasIdle && workItems.length) {
				payload.work_items = workItems
			} else {
				payload.leads = leads
				if (payload.record_type === 'queued') {
					payload.record_type = 'all_unassigned'
				}
			}
		} else {
			if (!batchVal && !srcFilter.source) {
				cskh.alert(
					recordsAlert,
					'warning',
					'Vui lòng chọn ít nhất một Nguồn khai thác hoặc Lô nhập để giao toàn bộ lô/nguồn.'
				)
				return
			}
			const maxRaw = batchLimitInput ? Number(batchLimitInput.value) : 0
			if (maxRaw > 0) payload.max_records = Math.min(500, Math.max(1, Math.floor(maxRaw)))
		}

		submitBtn.disabled = true
		try {
			const res = await cskhP2Api.assignBySource(payload)
			const assignedOnly = Number((res && (res.assigned_count !== undefined ? res.assigned_count : res.created)) || 0)
			const reassignedCount = Number((res && res.reassigned_count) || 0)
			const totalDone = assignedOnly + reassignedCount
			const skippedCount = Number((res && res.skipped_count) || 0)
			const runTag = res && res.run_id ? ' (' + res.run_id + ')' : ''
			cskh.alert(
				resultBox,
				skippedCount > 0 ? 'warning' : 'success',
				'Đã giao ' +
					cskh.formatNumber(totalDone) +
					' hồ sơ' +
					runTag +
					(skippedCount > 0 ? ' · Bỏ qua: ' + cskh.formatNumber(skippedCount) : '') +
					'.'
			)
			cskh.toast('success', 'Đã phân công ' + cskh.formatNumber(totalDone) + ' hồ sơ thành công.')
			selectedRecords.clear()
			if (reasonInput) reasonInput.value = ''
			runsPager.goto(1)
			await Promise.all([loadRecords(), loadBatches(), loadAssignmentRuns()])
		} catch (err) {
			cskh.renderError(recordsAlert, err)
		} finally {
			updateSubmitSummary()
		}
	}

	/* ------------------------------------------------------------------ */
	/* TAB 2: Nguồn khai thác                                             */
	/* ------------------------------------------------------------------ */

	function showCreateFormError(message) {
		if (!createErrorBox) return
		cskh.clear(createErrorBox)
		if (!message) {
			if (createNameInput) createNameInput.classList.remove('is-invalid')
			return
		}
		if (createNameInput) createNameInput.classList.add('is-invalid')
		createErrorBox.appendChild(
			el('div', {
				class: 'cskh-alert is-error',
				role: 'alert',
				style: 'margin-bottom: 10px;',
				text: message,
			})
		)
	}

	function renderSourcesTable(items) {
		cskh.clear(sourcesRows)
		const searchQ = (sourcesSearch ? sourcesSearch.value.trim() : '').toLowerCase()
		const groupQ = sourcesFilterGroup ? sourcesFilterGroup.value : ''

		const filtered = (items || []).filter(function (item) {
			if (groupQ && item.source_group !== groupQ) return false
			if (searchQ) {
				const hay = (item.source_name + ' ' + item.source_group_label + ' ' + item.source_group).toLowerCase()
				if (hay.indexOf(searchQ) < 0) return false
			}
			return true
		})

		if (tabSourcesCount) tabSourcesCount.textContent = cskh.formatNumber((items || []).length)
		if (sourcesLoading) sourcesLoading.hidden = true

		if (!filtered.length) {
			if (sourcesTable) sourcesTable.hidden = true
			if (sourcesEmpty) sourcesEmpty.hidden = false
			return
		}
		if (sourcesEmpty) sourcesEmpty.hidden = true

		filtered.forEach(function (src) {
			const assignFromSourceBtn = el('button', {
				type: 'button',
				class: 'cskh-btn is-small',
				text: t('Filter in Assignment'),
				onclick: function () {
					if (filterSource) {
						if (!filterSource.querySelector('option[value="' + src.source_name.replace(/"/g, '\\"') + '"]')) {
							filterSource.appendChild(el('option', { value: src.source_name, text: src.source_name }))
						}
						filterSource.value = src.source_name
					}
					setActiveTab('records', true)
					pager.goto(1)
					runsPager.goto(1)
					if (canAssign && allowPii) loadRecords()
					loadAssignmentRuns()
					updateSubmitSummary()
				},
			})
			sourcesRows.appendChild(
				el('tr', {}, [
					el('td', {}, [el('strong', { text: src.source_name })]),
					el('td', {}, [
						el('span', {
							class: 'cskh-source-group-tag',
							text: src.source_group_label || cskhP2Api.sourceGroupLabel(src.source_group, sourceGroups),
						}),
					]),
					el('td', {}, [
						el('span', {
							class: cskh.stateBadge(src.enabled === false ? 'closed' : 'assigned'),
							text: src.is_default ? t('Default') : t('Active'),
						}),
					]),
					el('td', {}, [assignFromSourceBtn]),
				])
			)
		})
		if (sourcesTable) sourcesTable.hidden = false
	}

	async function loadSources(force) {
		if (sourcesLoading) sourcesLoading.hidden = false
		cskh.clear(sourcesAlert)
		const token = readsSources.next()
		try {
			const res = await cskhP2Api.listLeadSources({ page: 1, page_size: 200 }, { force: Boolean(force) })
			if (token !== readsSources.current()) return
			sourceCatalog = (res && res.items) || []
			if (res && Array.isArray(res.source_groups) && res.source_groups.length) {
				sourceGroups = res.source_groups
				populateGroupSelects()
			}
			if (res && res.can_manage_catalog !== undefined) {
				canManageCatalog = Boolean(res.can_manage_catalog)
				applyRoleControls()
			}
			syncSourceFilterDropdown()
			renderSourcesTable(sourceCatalog)
		} catch (err) {
			if (token !== readsSources.current()) return
			const fallback = await cskhP2Api.loadSourceCatalogSafe({ force: false })
			sourceCatalog = fallback.items || []
			syncSourceFilterDropdown()
			renderSourcesTable(sourceCatalog)
			if (err && err.status !== 404) {
				cskh.renderError(sourcesAlert, err)
			}
		} finally {
			if (sourcesLoading) sourcesLoading.hidden = true
		}
	}

	async function handleCreateSourceSubmit(ev) {
		ev.preventDefault()
		showCreateFormError('')
		cskh.clear(sourcesAlert)

		if (!canManageCatalog) {
			showCreateFormError('Tài khoản của bạn không có quyền thêm mới nguồn khai thác.')
			return
		}

		const sourceName = createNameInput ? createNameInput.value.trim() : ''
		const sourceGroup = createGroupSelect ? createGroupSelect.value : ''
		if (!sourceName) {
			showCreateFormError('Vui lòng nhập tên nguồn khai thác.')
			if (createNameInput) createNameInput.focus()
			return
		}
		if (!sourceGroup) {
			showCreateFormError('Vui lòng chọn nhóm báo cáo cho nguồn khai thác.')
			if (createGroupSelect) createGroupSelect.focus()
			return
		}

		// Fast local duplicate feedback (server still enforces authoritative uniqueness)
		const normalized = sourceName.toLowerCase()
		const localDup = sourceCatalog.some(function (it) {
			return it && it.source_name && it.source_name.trim().toLowerCase() === normalized
		})
		if (localDup) {
			showCreateFormError('Nguồn khai thác "' + sourceName + '" đã tồn tại trong danh mục. Vui lòng nhập tên khác.')
			if (createNameInput) createNameInput.focus()
			return
		}

		if (createSubmitBtn) createSubmitBtn.disabled = true
		try {
			const res = await cskhP2Api.saveLeadSource({
				source_name: sourceName,
				source_group: sourceGroup,
			})
			const savedItem = cskhP2Api.normalizeLeadSource(
				(res && (res.source || res.item)) || { source_name: sourceName, source_group: sourceGroup },
				sourceGroups
			)
			if (createNameInput) createNameInput.value = ''
			if (createGroupSelect) createGroupSelect.value = ''
			if (createPanel) createPanel.hidden = true
			cskh.toast(
				'success',
				'Đã thêm nguồn "' +
					(savedItem ? savedItem.source_name : sourceName) +
					'" vào nhóm ' +
					cskhP2Api.sourceGroupLabel(sourceGroup, sourceGroups) +
					'.'
			)
			await loadSources(true)
		} catch (err) {
			const code = (err && err.code) || ''
			const msg = (err && (err.message || err.text)) || ''
			if (
				code === 'DUPLICATE' ||
				code === 'DUPLICATE_SOURCE' ||
				code === 'DUPLICATE_LEAD_SOURCE' ||
				code === 'CONFLICT' ||
				(err && err.status === 409) ||
				/trùng|đã tồn tại|already exists|duplicate/i.test(msg)
			) {
				showCreateFormError(
					msg || 'Nguồn khai thác "' + sourceName + '" đã tồn tại trong danh mục. Vui lòng nhập tên khác.'
				)
				if (createNameInput) createNameInput.focus()
			} else {
				showCreateFormError(msg || 'Không thể lưu nguồn khai thác. Vui lòng thử lại.')
			}
		} finally {
			if (createSubmitBtn) createSubmitBtn.disabled = false
		}
	}

	async function bootstrap() {
		// Reconcile authoritative role permissions from get_status_catalog when available
		try {
			const catalog = await cskhP2Api.getStatusCatalog()
			if (catalog) {
				if (Array.isArray(catalog.source_groups) && catalog.source_groups.length) {
					sourceGroups = catalog.source_groups
				}
				if (catalog.permissions) {
					if (catalog.permissions.can_manage_catalog !== undefined) {
						canManageCatalog = Boolean(catalog.permissions.can_manage_catalog)
					}
					if (catalog.permissions.can_assign_by_source !== undefined) {
						canAssign = Boolean(catalog.permissions.can_assign_by_source)
					} else if (catalog.permissions.can_manage_team !== undefined) {
						canAssign = Boolean(catalog.permissions.can_manage_team || caps.admin)
					}
				}
			}
		} catch (_err) {
			/* fall back to SSR capabilities */
		}

		populateGroupSelects()
		applyRoleControls()

		// Parse URL params (`?tab=sources`, `?source=...`, `?batch=...`, `?lead=...`)
		let initialLead = ''
		let initialSource = ''
		let initialBatch = ''
		try {
			const params = new URLSearchParams(window.location.search || '')
			const reqTab = (params.get('tab') || '').trim().toLowerCase()
			if (reqTab === 'sources' || reqTab === 'nguon-khai-thac' || window.location.hash === '#sources') {
				setActiveTab('sources', false)
			} else {
				setActiveTab('records', false)
			}
			initialSource = (params.get('source') || '').trim()
			initialBatch = (params.get('batch') || '').trim()
			initialLead = (params.get('lead') || '').trim()
		} catch (_err) {
			setActiveTab('records', false)
		}

		const bootTasks = [loadSources(true)]
		if (canAssign && allowPii) {
			bootTasks.push(loadBatches(), loadStaff())
		}
		await Promise.all(bootTasks)

		if (initialSource && filterSource) {
			if (!filterSource.querySelector('option[value="' + initialSource.replace(/"/g, '\\"') + '"]')) {
				filterSource.appendChild(el('option', { value: initialSource, text: initialSource }))
			}
			filterSource.value = initialSource
		}
		if (canAssign && allowPii && initialBatch && filterBatch) {
			if (!filterBatch.querySelector('option[value="' + initialBatch.replace(/"/g, '\\"') + '"]')) {
				filterBatch.appendChild(el('option', { value: initialBatch, text: initialBatch }))
			}
			filterBatch.value = initialBatch
			if (!initialLead && scopeModeSelect) {
				scopeModeSelect.value = 'batch_or_source'
				if (limitWrap) limitWrap.hidden = false
			}
		}

		const dataTasks = [loadAssignmentRuns()]
		if (canAssign && allowPii) {
			dataTasks.push(loadRecords(initialLead))
		}
		await Promise.all(dataTasks)
		updateSubmitSummary()
	}

	// Event listeners
	if (tabRecordsBtn) {
		tabRecordsBtn.addEventListener('click', function () {
			setActiveTab('records', true)
		})
	}
	if (tabSourcesBtn) {
		tabSourcesBtn.addEventListener('click', function () {
			setActiveTab('sources', true)
		})
	}

	const refreshRecordsBtn = document.getElementById('assign-refresh-records')
	if (refreshRecordsBtn) {
		refreshRecordsBtn.addEventListener('click', function () {
			pager.goto(1)
			runsPager.goto(1)
			if (canAssign && allowPii) loadRecords()
			loadAssignmentRuns()
		})
	}
	const resetFiltersBtn = document.getElementById('assign-reset-filters')
	if (resetFiltersBtn) {
		resetFiltersBtn.addEventListener('click', function () {
			if (filterSource) filterSource.value = ''
			if (filterBatch) filterBatch.value = ''
			if (filterState) filterState.value = 'all_unassigned'
			if (filterSearch) filterSearch.value = ''
			pager.goto(1)
			runsPager.goto(1)
			if (canAssign && allowPii) loadRecords()
			loadAssignmentRuns()
			updateSubmitSummary()
		})
	}
	;[filterSource, filterBatch, filterState].forEach(function (sel) {
		if (!sel) return
		sel.addEventListener('change', function () {
			pager.goto(1)
			runsPager.goto(1)
			if (canAssign && allowPii) loadRecords()
			if (sel === filterSource || sel === filterBatch) loadAssignmentRuns()
			updateSubmitSummary()
		})
	})
	const runsRefreshBtn = document.getElementById('assign-runs-refresh')
	if (runsRefreshBtn) {
		runsRefreshBtn.addEventListener('click', function () {
			runsPager.goto(1)
			loadAssignmentRuns()
		})
	}
	const runsPrevBtn = document.getElementById('assign-runs-prev')
	if (runsPrevBtn) {
		runsPrevBtn.addEventListener('click', function () {
			runsPager.goto(Math.max(1, runsPager.page() - 1))
			loadAssignmentRuns()
		})
	}
	const runsNextBtn = document.getElementById('assign-runs-next')
	if (runsNextBtn) {
		runsNextBtn.addEventListener('click', function () {
			runsPager.goto(runsPager.page() + 1)
			loadAssignmentRuns()
		})
	}
	if (filterSearch) {
		filterSearch.addEventListener('keydown', function (ev) {
			if (ev.key === 'Enter') {
				ev.preventDefault()
				pager.goto(1)
				loadRecords()
			}
		})
	}
	if (checkAllBox) {
		checkAllBox.addEventListener('change', function () {
			if (!canAssign) return
			currentPageItems.forEach(function (it) {
				if (!isItemSelectable(it)) return
				if (checkAllBox.checked) {
					selectedRecords.set(it.key, {
						key: it.key,
						record_type: it.record_type,
						lead: it.lead,
						work_item: it.work_item || '',
						source: it.source || '',
						batch: it.batch || '',
					})
				} else {
					selectedRecords.delete(it.key)
				}
			})
			renderRecordsTable(currentPageItems)
		})
	}
	const selectPageBtn = document.getElementById('assign-select-page')
	if (selectPageBtn) {
		selectPageBtn.addEventListener('click', function () {
			if (!canAssign) return
			currentPageItems.forEach(function (it) {
				if (isItemSelectable(it)) {
					selectedRecords.set(it.key, {
						key: it.key,
						record_type: it.record_type,
						lead: it.lead,
						work_item: it.work_item || '',
						source: it.source || '',
						batch: it.batch || '',
					})
				}
			})
			renderRecordsTable(currentPageItems)
		})
	}
	const clearSelBtn = document.getElementById('assign-clear-selection')
	if (clearSelBtn) {
		clearSelBtn.addEventListener('click', function () {
			selectedRecords.clear()
			renderRecordsTable(currentPageItems)
		})
	}
	document.getElementById('assign-records-prev').addEventListener('click', function () {
		pager.goto(Math.max(1, pager.page() - 1))
		loadRecords()
	})
	document.getElementById('assign-records-next').addEventListener('click', function () {
		pager.goto(pager.page() + 1)
		loadRecords()
	})

	if (scopeModeSelect) {
		scopeModeSelect.addEventListener('change', function () {
			if (limitWrap) limitWrap.hidden = scopeModeSelect.value !== 'batch_or_source'
			updateSubmitSummary()
		})
	}
	if (distModeSelect) {
		distModeSelect.addEventListener('change', function () {
			renderStaffPicker()
		})
	}
	if (submitBtn) {
		submitBtn.addEventListener('click', submitAssignment)
	}

	// Tab 2 Source events
	if (openCreateBtn) {
		openCreateBtn.addEventListener('click', function () {
			if (!canManageCatalog || !createPanel) return
			showCreateFormError('')
			createPanel.hidden = false
			if (createNameInput) createNameInput.focus()
		})
	}
	;[closeCreateBtn, cancelCreateBtn].forEach(function (btn) {
		if (!btn) return
		btn.addEventListener('click', function () {
			showCreateFormError('')
			if (createPanel) createPanel.hidden = true
		})
	})
	if (createForm) {
		createForm.addEventListener('submit', handleCreateSourceSubmit)
	}
	if (createNameInput) {
		createNameInput.addEventListener('input', function () {
			showCreateFormError('')
		})
	}
	if (sourcesSearch) {
		sourcesSearch.addEventListener('input', function () {
			renderSourcesTable(sourceCatalog)
		})
	}
	if (sourcesFilterGroup) {
		sourcesFilterGroup.addEventListener('change', function () {
			renderSourcesTable(sourceCatalog)
		})
	}
	const sourcesRefreshBtn = document.getElementById('sources-refresh-btn')
	if (sourcesRefreshBtn) {
		sourcesRefreshBtn.addEventListener('click', function () {
			loadSources(true)
		})
	}

	bootstrap()
})()
