/* Multi-format Marketing Import (.xlsx / .xls / .csv), 1-to-1 Row Reconciliation & Phone Conflict Queue.
 *
 * Canonical API contract (crm_cskh.api.marketing_crm.*):
 *   POST crm_cskh.api.marketing_crm.upload_marketing_import_file
 *   GET  crm_cskh.api.marketing_crm.inspect_import_file
 *   POST crm_cskh.api.marketing_crm.preview_marketing_import
 *   POST crm_cskh.api.marketing_crm.confirm_marketing_import
 *   GET  crm_cskh.api.marketing_crm.get_import_batch_detail
 *   GET  crm_cskh.api.marketing_crm.download_import_errors
 *   GET  crm_cskh.api.marketing_crm.list_import_batches
 *   GET  crm_cskh.api.marketing_crm.list_phone_conflicts
 *   POST crm_cskh.api.marketing_crm.resolve_phone_conflict
 */
(function () {
	'use strict'

	const API_UPLOAD = 'crm_cskh.api.marketing_crm.upload_marketing_import_file'
	const API_INSPECT = 'crm_cskh.api.marketing_crm.inspect_import_file'
	const API_PREVIEW = 'crm_cskh.api.marketing_crm.preview_marketing_import'
	const API_CONFIRM = 'crm_cskh.api.marketing_crm.confirm_marketing_import'
	const API_BATCH_DETAIL = 'crm_cskh.api.marketing_crm.get_import_batch_detail'
	const API_DOWNLOAD_ERRORS = '/api/method/crm_cskh.api.marketing_crm.download_import_errors'
	const API_LIST_BATCHES = 'crm_cskh.api.marketing_crm.list_import_batches'
	const API_LIST_CONFLICTS = 'crm_cskh.api.marketing_crm.list_phone_conflicts'
	const API_RESOLVE_CONFLICT = 'crm_cskh.api.marketing_crm.resolve_phone_conflict'

	const HISTORY_PAGE_SIZE = 20
	const caps = cskh.capabilities() || {}
	const el = cskh.el
	const t = cskh.t

	let currentBatch = null
	let uploadedFileId = null
	let uploadedFileName = null
	let lastInspection = null

	const fileInput = document.getElementById('import-file')
	const sheetSelect = document.getElementById('import-sheet-select')
	const headerRowInput = document.getElementById('import-header-row')
	const noHeaderCheckbox = document.getElementById('import-no-header')
	const csvOptionsWrap = document.getElementById('import-csv-options')
	const csvDelimiterSelect = document.getElementById('import-csv-delimiter')
	const csvEncodingSelect = document.getElementById('import-csv-encoding')
	const inspectBtn = document.getElementById('import-inspect-btn')
	const inspectMeta = document.getElementById('import-inspect-meta')
	const idWarningBox = document.getElementById('import-id-warning')
	const headerlessWarningBox = document.getElementById('import-headerless-warning')

	const MAPPING_SELECT_IDS = {
		phone: 'import-phone-column',
		secondary_phone: 'import-secondary-phone-column',
		full_name: 'import-name-column',
		last_name: 'import-lastname-column',
		first_name: 'import-firstname-column',
		source: 'import-source-column',
		referrer_code: 'import-referrer-column',
		birth_year: 'import-birthyear-column',
		current_area: 'import-area-column',
		target_factory: 'import-factory-column',
		target_industrial_zone: 'import-iz-column',
		note: 'import-note-column',
	}

	const leadSourceSelect = document.getElementById('import-lead-source')
	const sourceGroupSelect = document.getElementById('import-source-group')
	const referrerInput = document.getElementById('import-referrer')
	const assignmentModeSelect = document.getElementById('import-assignment-mode')
	const targetsField = document.getElementById('import-targets-field')
	const targetsInput = document.getElementById('import-assignment-targets')
	const acceptMissingZeroCheck = document.getElementById('import-accept-missing-zero')
	const openRecareCheck = document.getElementById('import-open-recare')
	const confirmMappingCheck = document.getElementById('import-confirm-mapping')
	const previewBtn = document.getElementById('import-preview')
	const confirmBtn = document.getElementById('import-confirm')
	const resetBtn = document.getElementById('import-reset')

	const historyPager = cskh.pager({
		pageSize: HISTORY_PAGE_SIZE,
		range: document.getElementById('import-history-range'),
		prev: document.getElementById('import-history-prev'),
		next: document.getElementById('import-history-next'),
	})
	const historyReads = cskh.sequencer()

	function uuid() {
		if (window.crypto && window.crypto.randomUUID) return window.crypto.randomUUID()
		return 'cskh-' + Date.now() + '-' + Math.floor(Math.random() * 1e9)
	}

	function readFileAsBase64(file) {
		return new Promise(function (resolve, reject) {
			const reader = new FileReader()
			reader.onload = function () {
				const res = String(reader.result || '')
				const commaIdx = res.indexOf(',')
				resolve(commaIdx >= 0 ? res.slice(commaIdx + 1) : res)
			}
			reader.onerror = function (err) {
				reject(err || new Error('Không đọc được tệp đã chọn.'))
			}
			reader.readAsDataURL(file)
		})
	}

	function outcomeLabel(outcome) {
		const map = {
			new_created: 'Tạo mới (new_created)',
			matched_existing: 'Trùng hồ sơ hiện có (matched_existing)',
			pending_conflict: 'Chờ xử lý xung đột SĐT (pending_conflict)',
			error: 'Dòng lỗi (error)',
		}
		return map[outcome] || outcome || '—'
	}

	function outcomeBadgeClass(outcome) {
		if (outcome === 'new_created') return cskh.stateBadge('assigned')
		if (outcome === 'matched_existing') return cskh.stateBadge('eligible')
		if (outcome === 'pending_conflict') return cskh.stateBadge('queued')
		if (outcome === 'error') return cskh.stateBadge('invalid')
		return cskh.stateBadge('eligible')
	}

	function statusLabel(value) {
		const map = {
			DRY_RUN: cskh.t('Preview'),
			CONFIRMED: cskh.t('Confirmed'),
			QUEUED: cskh.t('Queued'),
			RUNNING: cskh.t('Running'),
			COMPLETED: cskh.t('Completed'),
			COMPLETED_WITH_ERRORS: cskh.t('Completed with errors'),
			FAILED: cskh.t('Failed'),
		}
		return map[value] || value || '—'
	}

	function statusBadgeClass(value) {
		if (value === 'COMPLETED') return cskh.stateBadge('assigned')
		if (value === 'COMPLETED_WITH_ERRORS') return cskh.stateBadge('queued')
		if (value === 'FAILED') return cskh.stateBadge('invalid')
		return cskh.stateBadge('eligible')
	}

	function metric(label, value) {
		return el('div', { class: 'cskh-metric' }, [
			el('div', { class: 'label', text: label }),
			el('div', {
				class: 'value',
				text: value === undefined || value === null ? '—' : String(value),
			}),
		])
	}

	function buildErrorDownloadUrl(batchId, format) {
		if (!batchId) return ''
		return (
			API_DOWNLOAD_ERRORS +
			'?batch_id=' +
			encodeURIComponent(batchId) +
			'&export_format=' +
			encodeURIComponent(format || 'xlsx')
		)
	}

	function currentHeaderRowValue() {
		if (noHeaderCheckbox && noHeaderCheckbox.checked) {
			return 0
		}
		const n = Number((headerRowInput && headerRowInput.value) || 1)
		return Number.isFinite(n) && n >= 1 ? Math.min(50, Math.floor(n)) : 1
	}

	function populateColumnMappingSelects(inspection) {
		const cols = (inspection && inspection.columns) || []
		const suggested = (inspection && inspection.suggested_mapping) || {}
		const idCols = new Set((inspection && inspection.id_confusion_columns) || [])

		Object.keys(MAPPING_SELECT_IDS).forEach(function (fieldKey) {
			const sel = document.getElementById(MAPPING_SELECT_IDS[fieldKey])
			if (!sel) return
			cskh.clear(sel)
			const defaultPlaceholder =
				fieldKey === 'phone'
					? '-- Chọn cột Số điện thoại chính * --'
					: fieldKey === 'full_name'
						? '-- Chọn cột Họ và tên (hoặc tách Họ + Tên) --'
						: '-- Không dùng --'
			sel.appendChild(el('option', { value: '', text: defaultPlaceholder }))

			cols.forEach(function (col) {
				const cIdx = col.col_index
				const isIdCol = Boolean(col.looks_like_id_column || idCols.has(cIdx))
				const sampleTxt = (col.sample_values || []).slice(0, 3).join(' | ')
				const labelText =
					'Cột ' +
					(cIdx + 1) +
					': ' +
					(col.header_label || 'Cột ' + (cIdx + 1)) +
					(sampleTxt ? ' [Mẫu: ' + sampleTxt + ']' : '') +
					(isIdCol ? ' ⚠️ [Nghi cột CCCD/CMND/Mã định danh]' : '')
				sel.appendChild(el('option', { value: String(cIdx), text: labelText }))
			})

			if (suggested[fieldKey] !== undefined && suggested[fieldKey] !== null) {
				sel.value = String(suggested[fieldKey])
			}
		})

		// Render sample columns table
		const sampleWrap = document.getElementById('import-columns-sample-wrap')
		const sampleTableBox = document.getElementById('import-columns-sample-table')
		if (sampleWrap && sampleTableBox) {
			cskh.clear(sampleTableBox)
			if (!cols.length) {
				sampleWrap.hidden = true
			} else {
				sampleWrap.hidden = false
				const tbody = el('tbody')
				cols.forEach(function (col) {
					const isId = Boolean(col.looks_like_id_column || idCols.has(col.col_index))
					tbody.appendChild(
						el('tr', {}, [
							el('td', { class: 'cskh-mono', text: 'Cột ' + (col.col_index + 1) }),
							el('td', {}, [
								el('strong', { text: col.header_label || 'Cột ' + (col.col_index + 1) }),
								isId
									? el('span', {
											class: 'cskh-badge is-invalid',
											style: 'margin-left: 6px;',
											text: '⚠️ Cột định danh dễ nhầm với SĐT (CCCD/CMND/Mã NV)',
										})
									: null,
							]),
							el('td', { text: (col.sample_values || []).join(' · ') || '—' }),
						])
					)
				})
				sampleTableBox.appendChild(
					el('table', { class: 'cskh-table' }, [
						el('thead', {}, [
							el('tr', {}, [
								el('th', { text: 'Vị trí cột' }),
								el('th', { text: 'Tiêu đề cột' }),
								el('th', { text: 'Giá trị mẫu trong tệp' }),
							]),
						]),
						tbody,
					])
				)
			}
		}

		// Render ID confusion warning banner
		if (idWarningBox) {
			cskh.clear(idWarningBox)
			const idColItems = cols.filter(function (c) {
				return Boolean(c.looks_like_id_column || idCols.has(c.col_index))
			})
			if (idColItems.length) {
				const names = idColItems
					.map(function (c) {
						return 'Cột ' + (c.col_index + 1) + ' (' + c.header_label + ')'
					})
					.join(', ')
				idWarningBox.hidden = false
				idWarningBox.textContent =
					'⚠️ Cảnh báo cột định danh dễ nhầm với SĐT: Phát hiện ' +
					names +
					' chứa dãy số giống CCCD / CMND / Mã nhân viên (12 chữ số hoặc tiêu đề định danh). Tuyệt đối không chọn cột này làm cột Số điện thoại!'
			} else {
				idWarningBox.hidden = true
			}
		}

		// Render headerless warning banner
		if (headerlessWarningBox) {
			cskh.clear(headerlessWarningBox)
			if (inspection && inspection.headerless_suspect && !(noHeaderCheckbox && noHeaderCheckbox.checked)) {
				headerlessWarningBox.hidden = false
				headerlessWarningBox.textContent =
					'⚠️ Cảnh báo tệp có thể không có dòng tiêu đề: Dòng tiêu đề hiện tại chứa dữ liệu giống số điện thoại. Nếu Dòng 1 là dữ liệu người lao động, hãy bật "Tệp không có dòng tiêu đề (Dòng 1 là dữ liệu)" ở trên để không bị mất dòng đầu tiên!'
			} else {
				headerlessWarningBox.hidden = true
			}
		}
	}

	async function inspectCurrentUploadedFile(options) {
		const alertBox = document.getElementById('import-alert')
		cskh.clear(alertBox)
		if (!uploadedFileId) return
		const opts = options || {}
		if (inspectBtn) inspectBtn.disabled = true
		try {
			const params = {
				file_name: uploadedFileId,
				sheet_name: (sheetSelect && sheetSelect.value) || '',
				csv_delimiter: (csvDelimiterSelect && csvDelimiterSelect.value) || '',
				csv_encoding: (csvEncodingSelect && csvEncodingSelect.value) || '',
			}
			if (opts.explicitHeaderRow !== undefined) {
				params.header_row = opts.explicitHeaderRow
			}
			const info = await cskh.get(API_INSPECT, params)
			lastInspection = info

			// Populate sheets dropdown
			if (sheetSelect) {
				const sheets = (info && info.sheets) || []
				cskh.clear(sheetSelect)
				sheets.forEach(function (sh) {
					sheetSelect.appendChild(
						el('option', {
							value: sh.name,
							text: sh.name + ' (~' + cskh.formatNumber(sh.row_count_estimate || 0) + ' dòng)',
						})
					)
				})
				if (info && info.selected_sheet) {
					sheetSelect.value = info.selected_sheet
				}
				sheetSelect.disabled = sheets.length <= 1
			}

			// Show CSV options if csv
			if (csvOptionsWrap) {
				csvOptionsWrap.hidden = (info && info.extension) !== 'csv'
			}

			// Header row update
			if (opts.explicitHeaderRow === undefined && info && info.suggested_header_row !== undefined) {
				if (info.suggested_header_row === 0) {
					if (noHeaderCheckbox) noHeaderCheckbox.checked = true
					if (headerRowInput) headerRowInput.disabled = true
				} else {
					if (noHeaderCheckbox) noHeaderCheckbox.checked = false
					if (headerRowInput) {
						headerRowInput.disabled = false
						headerRowInput.value = String(info.suggested_header_row || 1)
					}
				}
			}

			if (inspectMeta) {
				inspectMeta.textContent =
					'Tệp: ' +
					(info.file_display_name || uploadedFileName || '') +
					' · Sheet: ' +
					(info.selected_sheet || '—') +
					' · Dòng tiêu đề: ' +
					(currentHeaderRowValue() === 0 ? 'Không tiêu đề (0)' : currentHeaderRowValue()) +
					(info.requires_user_mapping_confirmation ? ' · Bắt buộc xác nhận ánh xạ cột' : '')
			}

			populateColumnMappingSelects(info)
			if (previewBtn) previewBtn.disabled = false
		} catch (err) {
			cskh.renderError(alertBox, err)
		} finally {
			if (inspectBtn) inspectBtn.disabled = false
		}
	}

	async function handleFileSelected() {
		const alertBox = document.getElementById('import-alert')
		cskh.clear(alertBox)
		const file = fileInput && fileInput.files && fileInput.files[0]
		if (!file) {
			if (previewBtn) previewBtn.disabled = true
			if (inspectBtn) inspectBtn.disabled = true
			return
		}
		const fname = String(file.name || '').trim()
		if (!/\.(csv|xlsx|xls)$/i.test(fname)) {
			cskh.alert(alertBox, 'warning', 'Chỉ hỗ trợ tệp định dạng .xlsx, .xls hoặc .csv.')
			return
		}
		if (previewBtn) previewBtn.disabled = true
		if (inspectBtn) inspectBtn.disabled = true
		try {
			const b64 = await readFileAsBase64(file)
			const upRes = await cskh.post(API_UPLOAD, {
				file_name: fname,
				content_base64: b64,
			})
			uploadedFileId = upRes.file_id || upRes.file_name
			uploadedFileName = upRes.file_name || fname
			if (sheetSelect) sheetSelect.value = ''
			if (noHeaderCheckbox) noHeaderCheckbox.checked = false
			if (headerRowInput) {
				headerRowInput.disabled = false
				headerRowInput.value = '1'
			}
			if (confirmMappingCheck) confirmMappingCheck.checked = false
			await inspectCurrentUploadedFile({})
		} catch (err) {
			cskh.renderError(alertBox, err)
		}
	}

	function collectCurrentMapping() {
		const mapping = {}
		Object.keys(MAPPING_SELECT_IDS).forEach(function (fieldKey) {
			const sel = document.getElementById(MAPPING_SELECT_IDS[fieldKey])
			if (!sel || sel.value === '') return
			const numVal = Number(sel.value)
			mapping[fieldKey] = Number.isFinite(numVal) ? numVal : sel.value
		})
		return mapping
	}

	async function runPreview() {
		const alertBox = document.getElementById('import-alert')
		cskh.clear(alertBox)
		if (!uploadedFileId) {
			cskh.alert(alertBox, 'warning', 'Vui lòng chọn tệp .xlsx, .xls hoặc .csv trước.')
			return
		}
		const mapping = collectCurrentMapping()
		if (mapping.phone === undefined || mapping.phone === '') {
			cskh.alert(alertBox, 'warning', 'Bắt buộc phải chọn cột Số điện thoại chính.')
			return
		}
		if (
			mapping.full_name === undefined &&
			mapping.last_name === undefined &&
			mapping.first_name === undefined
		) {
			cskh.alert(alertBox, 'warning', 'Bắt buộc phải chọn cột Họ và tên (hoặc cột Họ + cột Tên).')
			return
		}

		const idCols = new Set((lastInspection && lastInspection.id_confusion_columns) || [])
		if (idCols.has(Number(mapping.phone))) {
			cskh.alert(
				alertBox,
				'error',
				'Cột đang chọn làm Số điện thoại là cột định danh (CCCD/CMND/Mã NV). Vui lòng chọn đúng cột SĐT di động!'
			)
			return
		}

		const needConfirm = Boolean(
			(lastInspection && lastInspection.requires_user_mapping_confirmation) ||
				idCols.size > 0 ||
				currentHeaderRowValue() === 0
		)
		if (needConfirm && !(confirmMappingCheck && confirmMappingCheck.checked)) {
			cskh.alert(
				alertBox,
				'warning',
				'Vui lòng tích chọn "Tôi đã kiểm tra mẫu dữ liệu và xác nhận ánh xạ cột..." trước khi xem trước & đối soát.'
			)
			return
		}

		const mode = (assignmentModeSelect && assignmentModeSelect.value) || 'self_sourced'
		const targetsRaw = (targetsInput && targetsInput.value.trim()) || ''
		const targets = targetsRaw
			? targetsRaw
					.split(',')
					.map(function (s) {
						return s.trim()
					})
					.filter(Boolean)
			: []

		previewBtn.disabled = true
		try {
			const data = await cskh.post(API_PREVIEW, {
				file_name: uploadedFileId,
				mapping: mapping,
				sheet_name: (sheetSelect && sheetSelect.value) || '',
				header_row: currentHeaderRowValue(),
				csv_delimiter: (csvDelimiterSelect && csvDelimiterSelect.value) || '',
				csv_encoding: (csvEncodingSelect && csvEncodingSelect.value) || '',
				accept_missing_zero_suggestion: Boolean(acceptMissingZeroCheck && acceptMissingZeroCheck.checked),
				source_group: (sourceGroupSelect && sourceGroupSelect.value) || 'other',
				source_detail: (leadSourceSelect && leadSourceSelect.value) || '',
				lead_source: (leadSourceSelect && leadSourceSelect.value) || '',
				referrer: (referrerInput && referrerInput.value.trim()) || '',
				assignment_mode: mode,
				assignment_targets: targets,
				open_recare_for_resigned: Boolean(openRecareCheck && openRecareCheck.checked),
				idempotency_key: 'ui-mkt-imp-' + uuid(),
			})
			currentBatch = data.batch_id || data.batch
			renderPreview(data)
			document.getElementById('step-preview').hidden = false
			document.getElementById('step-progress').hidden = true
			document.getElementById('step-upload').classList.add('is-done')
			document.getElementById('step-preview').classList.add('is-active')
			document.getElementById('step-preview').classList.remove('is-done')
			if (confirmBtn) confirmBtn.disabled = false
			loadHistory()
		} catch (err) {
			cskh.renderError(alertBox, err)
		} finally {
			previewBtn.disabled = false
		}
	}

	function renderReconciliationGrid(rec) {
		const total = Number(rec.total_data_rows || 0)
		const created = Number(rec.new_created || 0)
		const matched = Number(rec.matched_existing || 0)
		const conflict = Number(rec.pending_conflict || 0)
		const err = Number(rec.error || 0)
		const dupInFile = Number(rec.in_file_duplicate_rows || 0)
		const isOk = Boolean(rec.reconciled && created + matched + conflict + err === total)

		return el('div', {}, [
			el('div', { class: 'cskh-grid' }, [
				metric('Tổng dòng dữ liệu (total_data_rows)', cskh.formatNumber(total)),
				metric('1. Tạo mới (new_created)', cskh.formatNumber(created)),
				metric('2. Trùng hồ sơ hiện có (matched_existing)', cskh.formatNumber(matched)),
				metric('3. Chờ xử lý xung đột SĐT (pending_conflict)', cskh.formatNumber(conflict)),
				metric('4. Dòng lỗi (error)', cskh.formatNumber(err)),
				metric('Trùng ngay trong file', cskh.formatNumber(dupInFile)),
			]),
			el(
				'div',
				{
					class: 'cskh-alert ' + (isOk ? 'is-success' : 'is-error'),
					style: 'margin-top: 8px;',
				},
				[
					el('strong', {
						text: isOk
							? '✓ Đối soát 1-1 khớp 100%: ' +
								created +
								' (Tạo mới) + ' +
								matched +
								' (Trùng khớp) + ' +
								conflict +
								' (Xung đột SĐT) + ' +
								err +
								' (Dòng lỗi) = ' +
								total +
								' dòng dữ liệu.'
							: '⚠️ Lệch đối soát dòng dữ liệu!',
					}),
				]
			),
		])
	}

	function renderPreview(data) {
		const summary = document.getElementById('import-summary')
		const rowsBox = document.getElementById('import-rows')
		cskh.clear(summary)
		cskh.clear(rowsBox)

		const rec = (data && data.reconciliation) || {}
		summary.appendChild(renderReconciliationGrid(rec))
		summary.appendChild(
			el('p', {
				class: 'cskh-muted',
				style: 'margin-top: 6px;',
				text:
					'Mã lô nhập: ' +
					(data.batch_id || '—') +
					' · Tệp: ' +
					(data.file_display_name || '—') +
					' · Sheet: ' +
					(data.selected_sheet || '—') +
					' · Dòng tiêu đề: ' +
					(data.header_row === 0 ? 'Không tiêu đề (0)' : data.header_row) +
					' · Nguồn: ' +
					(data.source_group || '—') +
					' · Chế độ chia: ' +
					(data.assignment_mode || '—'),
			})
		)

		const previewRows = (data && data.preview_rows) || []
		if (!previewRows.length) {
			rowsBox.appendChild(el('div', { class: 'cskh-alert is-empty', text: t('No data') }))
			return
		}

		const tbody = el('tbody')
		previewRows.forEach(function (row) {
			const warnTxt = (row.warnings || []).join(', ')
			const detailTxt =
				row.error_message ||
				(row.conflict_reason ? 'Xung đột danh tính: ' + row.conflict_reason : '') ||
				row.sub_status ||
				'—'
			tbody.appendChild(
				el('tr', {}, [
					el('td', { class: 'num', text: row.row_number }),
					el('td', {}, [
						el('span', {
							class: outcomeBadgeClass(row.row_outcome),
							text: outcomeLabel(row.row_outcome),
						}),
					]),
					el('td', { class: 'cskh-mono', text: row.raw_phone || '—' }),
					el('td', { class: 'cskh-mono', text: row.national_phone || row.normalized_phone || '—' }),
					el('td', { text: row.normalized_name || row.raw_name || '—' }),
					el('td', {
						text: detailTxt + (warnTxt ? ' [' + warnTxt + ']' : ''),
					}),
				])
			)
		})

		rowsBox.appendChild(
			el('table', { class: 'cskh-table' }, [
				el('thead', {}, [
					el('tr', {}, [
						el('th', { class: 'num', text: 'Dòng file' }),
						el('th', { text: 'Phân loại đối soát' }),
						el('th', { text: 'SĐT gốc' }),
						el('th', { text: 'SĐT chuẩn hóa' }),
						el('th', { text: 'Họ và tên NLĐ' }),
						el('th', { text: 'Chi tiết / Hướng dẫn sửa lỗi' }),
					]),
				]),
				tbody,
			])
		)
	}

	async function confirmImport() {
		const alertBox = document.getElementById('import-alert')
		cskh.clear(alertBox)
		if (!currentBatch) return
		confirmBtn.disabled = true
		try {
			const res = await cskh.post(API_CONFIRM, {
				batch_id: currentBatch,
				confirm_token: 'confirm-' + currentBatch,
			})
			const stepProgress = document.getElementById('step-progress')
			stepProgress.hidden = false
			stepProgress.classList.add('is-active')
			document.getElementById('step-preview').classList.add('is-done')
			await renderBatchDetail(currentBatch, '', res)
			cskh.toast('success', 'Đã hoàn tất nhập dữ liệu và đối soát lô ' + currentBatch)
			loadHistory()
			loadConflictQueue()
		} catch (err) {
			cskh.renderError(alertBox, err)
			confirmBtn.disabled = false
		}
	}

	async function renderBatchDetail(batchId, rowOutcomeFilter, initialSummary) {
		const progressBox = document.getElementById('import-progress')
		const detailRowsBox = document.getElementById('import-batch-detail-rows')
		const stepProgress = document.getElementById('step-progress')
		if (!progressBox || !detailRowsBox) return
		stepProgress.hidden = false
		cskh.clear(progressBox)
		cskh.clear(detailRowsBox)

		const detail = await cskh.get(API_BATCH_DETAIL, {
			batch_id: batchId,
			row_outcome: rowOutcomeFilter || '',
			page: 1,
			page_size: 100,
		})
		const rec = (detail && detail.reconciliation) || (initialSummary && initialSummary.reconciliation) || {}
		progressBox.appendChild(renderReconciliationGrid(rec))

		const actionsBar = el('div', { class: 'cskh-actions', style: 'margin-top: 10px; flex-wrap: wrap;' }, [
			el('span', { class: 'cskh-muted', text: 'Lô: ' + batchId + ' · Lọc dòng theo nhóm:' }),
		])
		;[
			['', 'Tất cả (' + (rec.total_data_rows || 0) + ')'],
			['new_created', 'Tạo mới (' + (rec.new_created || 0) + ')'],
			['matched_existing', 'Trùng khớp (' + (rec.matched_existing || 0) + ')'],
			['pending_conflict', 'Xung đột SĐT (' + (rec.pending_conflict || 0) + ')'],
			['error', 'Dòng lỗi (' + (rec.error || 0) + ')'],
		].forEach(function (pair) {
			const k = pair[0]
			const lbl = pair[1]
			actionsBar.appendChild(
				el('button', {
					type: 'button',
					class: 'cskh-btn is-small' + ((rowOutcomeFilter || '') === k ? ' is-primary' : ''),
					text: lbl,
					onclick: function () {
						renderBatchDetail(batchId, k, detail)
					},
				})
			)
		})

		if (Number(rec.error || 0) > 0) {
			actionsBar.appendChild(
				el('a', {
					id: 'import-download-errors-xlsx',
					class: 'cskh-btn is-primary is-small cskh-download',
					href: buildErrorDownloadUrl(batchId, 'xlsx'),
					text: 'Tải dòng lỗi (.xlsx)',
				})
			)
			actionsBar.appendChild(
				el('a', {
					id: 'import-download-errors-csv',
					class: 'cskh-btn is-small cskh-download',
					href: buildErrorDownloadUrl(batchId, 'csv'),
					text: 'Tải dòng lỗi (.csv)',
				})
			)
		}
		if (caps.admin || caps.leader) {
			const batchSrc = (detail && (detail.lead_source || detail.source_detail || detail.source_group)) || (leadSourceSelect && leadSourceSelect.value) || ''
			actionsBar.appendChild(
				el('a', {
					id: 'import-go-assign-batch',
					class: 'cskh-btn is-primary is-small',
					href:
						'/cskh/phan-cong?batch=' +
						encodeURIComponent(batchId) +
						(batchSrc ? '&source=' + encodeURIComponent(batchSrc) : ''),
					text: 'Phân công lô này',
				})
			)
		}
		progressBox.appendChild(actionsBar)

		const rows = (detail && detail.rows) || []
		if (!rows.length) {
			detailRowsBox.appendChild(
				el('div', { class: 'cskh-alert is-empty', text: 'Không có dòng nào trong nhóm đang lọc.' })
			)
			return
		}
		const tbody = el('tbody')
		rows.forEach(function (r) {
			tbody.appendChild(
				el('tr', {}, [
					el('td', { class: 'num', text: r.row_number }),
					el('td', {}, [
						el('span', {
							class: outcomeBadgeClass(r.row_outcome),
							text: outcomeLabel(r.row_outcome),
						}),
					]),
					el('td', { class: 'cskh-mono', text: r.raw_phone || '—' }),
					el('td', { class: 'cskh-mono', text: r.national_phone || r.normalized_phone || '—' }),
					el('td', { text: r.normalized_name || r.raw_name || '—' }),
					el('td', { text: r.error_message || r.sub_status || '—' }),
					el('td', {}, [
						r.created_work_item
							? el('a', {
									class: 'cskh-btn is-primary is-small',
									href: '/cskh/work-item?id=' + encodeURIComponent(r.created_work_item),
									text: 'Mở hồ sơ đợt chăm sóc',
								})
							: el('span', { class: 'cskh-muted', text: r.matched_lead || '—' }),
					]),
				])
			)
		})
		detailRowsBox.appendChild(
			el('table', { class: 'cskh-table' }, [
				el('thead', {}, [
					el('tr', {}, [
						el('th', { class: 'num', text: 'Dòng' }),
						el('th', { text: 'Kết quả đối soát' }),
						el('th', { text: 'SĐT gốc' }),
						el('th', { text: 'SĐT chuẩn' }),
						el('th', { text: 'Họ tên NLĐ' }),
						el('th', { text: 'Trạng thái chi tiết / Lỗi' }),
						el('th', { text: 'Hồ sơ liên kết' }),
					]),
				]),
				tbody,
			])
		)
	}

	function reset() {
		currentBatch = null
		uploadedFileId = null
		uploadedFileName = null
		lastInspection = null
		document.getElementById('step-preview').hidden = true
		document.getElementById('step-progress').hidden = true
		document.getElementById('step-upload').classList.remove('is-done')
		document.getElementById('step-preview').classList.remove('is-done')
		if (confirmBtn) confirmBtn.disabled = false
		cskh.clear(document.getElementById('import-summary'))
		cskh.clear(document.getElementById('import-rows'))
		cskh.clear(document.getElementById('import-progress'))
		cskh.clear(document.getElementById('import-batch-detail-rows'))
		cskh.clear(document.getElementById('import-alert'))
		if (idWarningBox) idWarningBox.hidden = true
		if (headerlessWarningBox) headerlessWarningBox.hidden = true
		if (fileInput) fileInput.value = ''
		if (previewBtn) previewBtn.disabled = true
		if (inspectBtn) inspectBtn.disabled = true
	}

	/* ------------------------------------------------------------------ */
	/* Phone Conflict Resolution Queue (Requirement 4)                    */
	/* ------------------------------------------------------------------ */
	async function loadConflictQueue() {
		const card = document.getElementById('import-conflict-queue-card')
		const body = document.getElementById('conflict-queue-body')
		const alertBox = document.getElementById('conflict-queue-alert')
		const statusSel = document.getElementById('conflict-status-filter')
		if (!card || !body) return
		cskh.clear(body)
		cskh.clear(alertBox)

		if (!caps.admin && !caps.leader) {
			body.appendChild(
				el('div', {
					class: 'cskh-alert is-empty',
					text: 'Hàng chờ duyệt xử lý xung đột SĐT dành cho Quản lý nhóm (Team Leader) và Quản trị viên (CRM Admin).',
				})
			)
			return
		}

		body.appendChild(el('p', { class: 'cskh-loading', text: t('Loading...') }))
		try {
			const res = await cskh.get(API_LIST_CONFLICTS, {
				status: (statusSel && statusSel.value) || 'pending',
				page: 1,
				page_size: 50,
			})
			cskh.clear(body)
			const items = (res && res.items) || []
			if (!items.length) {
				body.appendChild(
					el('div', {
						class: 'cskh-alert is-empty',
						text: 'Không có bản ghi xung đột số điện thoại nào ở trạng thái đang lọc.',
					})
				)
				return
			}

			const tbody = el('tbody')
			items.forEach(function (item) {
				const isPending = item.status === 'pending'
				const actionSel = el('select', { class: 'cskh-select', style: 'min-width: 190px;' }, [
					el('option', {
						value: 'link_existing',
						text: 'Gộp vào hồ sơ NLĐ hiện có (link_existing)',
					}),
					el('option', {
						value: 'create_shared_phone_worker',
						text: 'Tạo NLĐ mới dùng chung SĐT (create_shared_phone_worker)',
					}),
					el('option', {
						value: 'reject',
						text: 'Từ chối dòng xung đột (reject)',
					}),
				])
				const openCycleCheck = el('input', { type: 'checkbox', checked: true })
				const reasonInput = el('input', {
					class: 'cskh-input',
					type: 'text',
					placeholder: 'Lý do duyệt / xử lý (bắt buộc >= 5 ký tự)',
					style: 'min-width: 200px;',
				})
				const resolveBtn = el('button', {
					type: 'button',
					class: 'cskh-btn is-primary is-small',
					text: 'Xác nhận xử lý',
					onclick: async function () {
						const rTxt = (reasonInput.value || '').trim()
						if (rTxt.length < 5) {
							cskh.alert(
								alertBox,
								'warning',
								'Bắt buộc nhập lý do xử lý xung đột SĐT (tối thiểu 5 ký tự).'
							)
							return
						}
						resolveBtn.disabled = true
						try {
							await cskh.post(API_RESOLVE_CONFLICT, {
								conflict_id: item.name,
								resolution_action: actionSel.value,
								reason: rTxt,
								open_cycle: Boolean(openCycleCheck.checked),
							})
							cskh.toast('success', 'Đã xử lý xung đột SĐT ' + (item.national_phone || item.raw_phone))
							await loadConflictQueue()
						} catch (err) {
							cskh.renderError(alertBox, err)
							resolveBtn.disabled = false
						}
					},
				})

				tbody.appendChild(
					el('tr', {}, [
						el('td', {
							class: 'cskh-mono',
							text: (item.import_batch || '—') + ' (Dòng ' + (item.row_number || '?') + ')',
						}),
						el('td', { class: 'cskh-mono', text: item.national_phone || item.raw_phone || '—' }),
						el('td', {}, [
							el('strong', { text: item.incoming_name || '—' }),
							item.incoming_birth_year
								? el('div', { class: 'care-caption', text: 'Năm sinh file: ' + item.incoming_birth_year })
								: null,
						]),
						el('td', {}, [
							el('strong', { text: item.existing_lead_name || item.existing_lead || '—' }),
							el('div', {
								class: 'care-caption',
								text:
									'Mã Lead: ' +
									(item.existing_lead || '—') +
									(item.existing_birth_year ? ' · Năm sinh: ' + item.existing_birth_year : ''),
							}),
						]),
						el('td', { text: item.conflict_reason || 'name_mismatch' }),
						el('td', {
							text:
								item.status +
								(item.resolution_reason ? ' (' + item.resolution_reason + ')' : ''),
						}),
						el('td', {}, [
							isPending
								? el('div', { style: 'display: flex; flex-direction: column; gap: 6px;' }, [
										actionSel,
										el(
											'label',
											{
												style: 'display: flex; align-items: center; gap: 6px; font-size: 12.5px;',
											},
											[openCycleCheck, el('span', { text: 'Mở đợt chăm sóc mới' })]
										),
										reasonInput,
										resolveBtn,
									])
								: el('span', {
										class: 'cskh-muted',
										text: 'Đã xử lý bởi ' + (item.resolved_by || '—'),
									}),
						]),
					])
				)
			})

			body.appendChild(
				el('div', { class: 'cskh-table-scroll' }, [
					el('table', { class: 'cskh-table' }, [
						el('thead', {}, [
							el('tr', {}, [
								el('th', { text: 'Lô / Dòng' }),
								el('th', { text: 'Số điện thoại' }),
								el('th', { text: 'Thông tin trong file nhập' }),
								el('th', { text: 'Hồ sơ hiện có trong CRM' }),
								el('th', { text: 'Lý do xung đột' }),
								el('th', { text: 'Trạng thái' }),
								el('th', { text: 'Thao tác duyệt (Quản lý / Admin)' }),
							]),
						]),
						tbody,
					]),
				])
			)
		} catch (err) {
			cskh.clear(body)
			cskh.renderError(alertBox, err)
		}
	}

	/* ------------------------------------------------------------------ */
	/* Import Batch History                                               */
	/* ------------------------------------------------------------------ */
	async function loadHistory() {
		const loading = document.getElementById('import-history-loading')
		const table = document.getElementById('import-history-table')
		const empty = document.getElementById('import-history-empty')
		const rows = document.getElementById('import-history-rows')
		const alertBox = document.getElementById('import-alert')

		loading.hidden = false
		table.hidden = true
		empty.hidden = true
		cskh.clear(rows)

		const status = document.getElementById('import-history-status').value
		const mine = historyReads.next()
		try {
			const data = await cskh.get(API_LIST_BATCHES, {
				page: historyPager.page(),
				page_size: HISTORY_PAGE_SIZE,
				status: status,
			})
			if (mine !== historyReads.current()) return
			historyPager.setTotal(data && data.total)
			historyPager.render()
			const items = (data && data.items) || []
			if (!items.length) {
				empty.hidden = false
				return
			}
			items.forEach(function (item) {
				rows.appendChild(renderHistoryRow(item))
			})
			table.hidden = false
		} catch (error) {
			cskh.renderError(alertBox, error)
		} finally {
			loading.hidden = true
		}
	}

	function renderHistoryRow(item) {
		const batchId = item.name || item.batch
		const errCount = Number(item.error_rows || 0)
		const newCount = Number(item.created_rows !== undefined && item.created_rows !== null ? item.created_rows : item.new_rows || 0)
		const matchedCount = Number(
			item.matched_existing_rows !== undefined && item.matched_existing_rows !== null
				? item.matched_existing_rows
				: item.duplicate_rows || 0
		)
		const conflictCount = Number(item.pending_conflict_rows || 0)

		const viewDetailBtn = el('button', {
			type: 'button',
			class: 'cskh-btn is-small',
			text: 'Xem đối soát',
			onclick: function () {
				currentBatch = batchId
				renderBatchDetail(batchId, '', null)
			},
		})

		const rowActions = [viewDetailBtn]
		if ((caps.admin || caps.leader) && item.status !== 'DRY_RUN') {
			const itemSrc = item.lead_source || item.source_detail || ''
			rowActions.push(
				el('a', {
					class: 'cskh-btn is-primary is-small',
					href:
						'/cskh/phan-cong?batch=' +
						encodeURIComponent(batchId) +
						(itemSrc ? '&source=' + encodeURIComponent(itemSrc) : ''),
					text: 'Phân công',
				})
			)
		}

		return el('tr', {}, [
			el('td', { class: 'cskh-mono', text: batchId || '—' }),
			el('td', {
				text:
					(item.file_display_name || item.source_file || '—') +
					(item.sheet_name ? ' (' + item.sheet_name + ')' : ''),
			}),
			el('td', {}, [
				el('span', {
					class: statusBadgeClass(item.status),
					text: statusLabel(item.status),
				}),
			]),
			el('td', { class: 'num', text: cskh.formatNumber(item.total_rows || 0) }),
			el('td', { class: 'num', text: cskh.formatNumber(newCount) }),
			el('td', { class: 'num', text: cskh.formatNumber(matchedCount) }),
			el('td', { class: 'num', text: cskh.formatNumber(conflictCount) }),
			el('td', { class: 'num', text: cskh.formatNumber(errCount) }),
			el('td', { text: cskh.formatDate(item.committed_at || item.creation) }),
			el('td', {}, [
				errCount > 0 && item.status !== 'DRY_RUN'
					? el('a', {
							class: 'cskh-btn is-small cskh-download',
							href: buildErrorDownloadUrl(batchId, 'xlsx'),
							text: 'Tải dòng lỗi (.xlsx)',
						})
					: el('span', { class: 'cskh-muted', text: '—' }),
			]),
			el('td', {}, [el('div', { class: 'cskh-row-actions' }, rowActions)]),
		])
	}

	// Wire event listeners
	if (fileInput) {
		fileInput.addEventListener('change', handleFileSelected)
	}
	if (sheetSelect) {
		sheetSelect.addEventListener('change', function () {
			if (noHeaderCheckbox) noHeaderCheckbox.checked = false
			if (headerRowInput) headerRowInput.disabled = false
			if (confirmMappingCheck) confirmMappingCheck.checked = false
			currentBatch = null
			const stepPreview = document.getElementById('step-preview')
			if (stepPreview) stepPreview.hidden = true
			inspectCurrentUploadedFile({})
		})
	}
	if (headerRowInput) {
		headerRowInput.addEventListener('change', function () {
			inspectCurrentUploadedFile({ explicitHeaderRow: currentHeaderRowValue() })
		})
	}
	if (noHeaderCheckbox) {
		noHeaderCheckbox.addEventListener('change', function () {
			if (headerRowInput) {
				headerRowInput.disabled = Boolean(noHeaderCheckbox.checked)
			}
			inspectCurrentUploadedFile({ explicitHeaderRow: currentHeaderRowValue() })
		})
	}
	if (csvDelimiterSelect) {
		csvDelimiterSelect.addEventListener('change', function () {
			inspectCurrentUploadedFile({ explicitHeaderRow: currentHeaderRowValue() })
		})
	}
	if (csvEncodingSelect) {
		csvEncodingSelect.addEventListener('change', function () {
			inspectCurrentUploadedFile({ explicitHeaderRow: currentHeaderRowValue() })
		})
	}
	if (inspectBtn) {
		inspectBtn.addEventListener('click', function () {
			inspectCurrentUploadedFile({ explicitHeaderRow: currentHeaderRowValue() })
		})
	}
	if (assignmentModeSelect && targetsField) {
		assignmentModeSelect.addEventListener('change', function () {
			const m = assignmentModeSelect.value
			targetsField.hidden = !(m === 'explicit_user' || m === 'round_robin')
		})
	}
	if (previewBtn) {
		previewBtn.addEventListener('click', runPreview)
	}
	if (confirmBtn) {
		confirmBtn.addEventListener('click', confirmImport)
	}
	if (resetBtn) {
		resetBtn.addEventListener('click', reset)
	}
	const conflictRefreshBtn = document.getElementById('conflict-refresh-btn')
	if (conflictRefreshBtn) {
		conflictRefreshBtn.addEventListener('click', loadConflictQueue)
	}
	const conflictStatusFilter = document.getElementById('conflict-status-filter')
	if (conflictStatusFilter) {
		conflictStatusFilter.addEventListener('change', loadConflictQueue)
	}

	document.getElementById('import-history-refresh').addEventListener('click', function () {
		historyPager.goto(1)
		loadHistory()
	})
	document.getElementById('import-history-status').addEventListener('change', function () {
		historyPager.goto(1)
		loadHistory()
	})
	document.getElementById('import-history-prev').addEventListener('click', function () {
		historyPager.goto(Math.max(1, historyPager.page() - 1))
		loadHistory()
	})
	document.getElementById('import-history-next').addEventListener('click', function () {
		historyPager.goto(historyPager.page() + 1)
		loadHistory()
	})

	async function loadImportLeadSources() {
		if (!leadSourceSelect || !window.cskhP2Api || !cskhP2Api.loadSourceCatalogSafe) return
		try {
			const cat = await cskhP2Api.loadSourceCatalogSafe()
			cskhP2Api.populateSourceSelect(leadSourceSelect, (cat && cat.items) || [], {
				placeholder: '-- Theo nhóm nguồn mặc định --',
				showGroup: true,
				sourceGroups: cat && cat.source_groups,
			})
		} catch (_err) {
			/* optional */
		}
	}

	if (leadSourceSelect && sourceGroupSelect) {
		leadSourceSelect.addEventListener('change', function () {
			const opt = leadSourceSelect.options[leadSourceSelect.selectedIndex]
			const grp = opt && opt.getAttribute('data-source-group')
			if (grp && sourceGroupSelect.querySelector('option[value="' + grp + '"]')) {
				sourceGroupSelect.value = grp
			}
		})
	}

	loadImportLeadSources()
	loadHistory()
	loadConflictQueue()
})()
