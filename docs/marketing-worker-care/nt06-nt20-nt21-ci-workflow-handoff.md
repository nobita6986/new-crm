# Bàn giao T0/T1C — Workflow NT06, NT20, NT21 (CRM Marketing CI) — FINAL

> **Trạng thái:** Bản đã rà soát và fix tất cả gaps — sẵn sàng để T0 review và quyết định push.

---

## Thông tin nhánh

| Mục | Giá trị |
|-----|---------|
| Nhánh workflow | `t1b/nt06-nt20-nt21-ci-workflow` |
| HEAD commit (fix) | `8f6aec4` |
| Base commit (app) | `e37dbecae47b1ad2490ce6f99dea68495948f6d3` |
| apps/ tree SHA | `af161f4e8eaa9cb0a4e5fc7bc628be7df05587d6` |
| apps/crm_cskh tree SHA | `acbb33ea59778976fc906f1e91b3a730a4ff2046` |
| Nhánh ứng dụng | `codex/marketing-plan-20261129` (KHÔNG thay đổi) |

> [!IMPORTANT]
> Nhánh `t1b/nt06-nt20-nt21-ci-workflow` **không được merge** vào `codex/marketing-plan-20261129`.

---

## Commits trên nhánh

```
8f6aec4  ci(marketing): fix gaps in NT06/NT20/NT21 workflow and probes
29e6d8f  ci(marketing): add NT06/NT20/NT21 isolated workflow draft for T0 review
e37dbec  (app base) fix(marketing-crm): remediate F-MKT-09 (NT07)…
```

---

## Files tạo / sửa (delta từ e37dbec)

```
.github/workflows/p4-nt06-nt20-nt21-marketing-ci.yml   ← Workflow YAML chính
deploy/dev/nt06_concurrent_import.py                    ← NT06 race probe (upload→preview→confirm×2)
deploy/dev/nt20_performance_probe.py                    ← NT20 p95 latency + scheduler
deploy/dev/nt21_backup_restore_verify.py                ← NT21 data integrity + RBAC
deploy/dev/ci_sanitize_evidence.py                      ← Shared sanitizer
docs/marketing-worker-care/nt06-nt20-nt21-ci-workflow-handoff.md  ← File này
```

---

## Gaps đã đóng (kiểm tra trực tiếp codebase)

| Gap | Vấn đề trước | Đã sửa |
|-----|-------------|--------|
| **NT06 API** | Hàm `prepare_marketing_import_batch` không tồn tại | Dùng đúng flow: `upload_marketing_file` → `preview_marketing_import` → `confirm_marketing_import×2` |
| **NT20 scheduler path** | `marketing_scheduler.materialize_due_care_reminders` không tồn tại | Đúng: `crm_cskh.services.marketing_placement.materialize_due_care_reminders` (xác nhận từ `hooks.py:478`) |
| **NT20 scheduler DocType** | Kiểm `CSKH Care Reminder` count — DocType không tồn tại | Hàm tạo `CRM Task` — kiểm `crm_task_total` thay thế |
| **NT20 HTTP paths** | Dùng path thiếu `api.` prefix | Đúng: `crm_cskh.api.worker_marketing_ui.*` và `crm_cskh.api.marketing_reporting.*` |
| **NT21 DocType** | `CSKH Marketing DocType v6` không tồn tại | Thay bằng DocTypes thực tế: `CSKH Placement`, `CSKH Import Batch`, `CSKH Receiving Unit` |
| **NT20 nt20_test condition** | `steps.test_site.outcome` không tồn tại trong NT20 job | Thay bằng `steps.seed.outcome == 'success'` |
| **Artifact permissions** | Thiếu `permissions: actions: write` | Thêm vào workflow |

---

## Lệnh kích hoạt (T0 quyết định)

```bash
# 1. Push nhánh
git push origin t1b/nt06-nt20-nt21-ci-workflow

# 2. Trigger thủ công
gh workflow run p4-nt06-nt20-nt21-marketing-ci.yml \
  --ref t1b/nt06-nt20-nt21-ci-workflow \
  -f app_commit_sha=e37dbecae47b1ad2490ce6f99dea68495948f6d3
```

---

## Mô tả jobs

### Job 0: `verify-tree-sha` (Gate chung — FAIL nếu SHA lệch)

| Kiểm tra | Chi tiết |
|----------|---------|
| Input SHA | Phải đúng `e37dbecae47b1ad2490ce6f99dea68495948f6d3` |
| apps/ tree | `af161f4e8eaa9cb0a4e5fc7bc628be7df05587d6` |
| apps/crm_cskh tree | `acbb33ea59778976fc906f1e91b3a730a4ff2046` |
| release-lock.json | Cross-check cả hai tree SHA |

### Job 1: `nt06-concurrent-import`

**Flow đúng (xác nhận từ test `test_xls_biff_reader_cp1258_csv_and_concurrent_confirm_race_recovery`):**

```
upload_marketing_file(csv_bytes)        → file_id
preview_marketing_import(file_id, …)   → batch_id (trạng thái DRY_RUN)
confirm_marketing_import(batch_id) × 2  ← song song qua multiprocessing.Pool(2)
```

**Gate:** `no_crash=True AND total_accounted == expected_total`  
Nếu MariaDB serialize hai transaction (không có `idempotent_replay`), vẫn PASS — ghi note.

**Frappe test riêng:** `test_xls_biff_reader_cp1258_csv_and_concurrent_confirm_race_recovery`  
(kiểm CSV tiếng Việt + race với `add_self_sourced_worker` chèn trước confirm)

### Job 2: `nt20-performance`

**Endpoints đo (20 lần/endpoint):**

| Endpoint | Method | Ngưỡng p95 |
|----------|--------|-----------|
| list_care_queue | `crm_cskh.api.worker_marketing_ui.list_care_queue` | 3 000 ms |
| get_cskh_overview | `crm_cskh.api.worker_marketing_ui.get_cskh_overview` | 3 000 ms |
| get_marketing_drilldown | `crm_cskh.api.marketing_reporting.get_marketing_drilldown` | 3 000 ms |
| export_marketing_excel | `crm_cskh.api.marketing_reporting.export_marketing_excel` | 5 000 ms |

**Scheduler:** gọi thẳng `crm_cskh.services.marketing_placement.materialize_due_care_reminders()`  
→ Trả `{"checked_placements": N, "created_tasks": M}` → kiểm `crm_task_total`

**Unit test (tái dùng seeded site):** `test_nt18_to_nt21_per_staff_13_metrics_7_filters_drilldown_and_bod_0pii`

### Job 3: `nt21-backup-restore`

```
nt21-src.localhost  → bench backup --with-files
                    → bench new-site nt21-restore.localhost
                    → bench restore (db + public-files + private-files)
                    → bench migrate × 2
```

**DocTypes kiểm (15 DocTypes thực tế):**
`CRM Lead`, `CSKH Campaign`, `CSKH Work Item`, `CSKH Outcome Code`, `CSKH Policy`,
`CSKH Contact Attempt`, `CSKH Team Membership History`, `CSKH Working Calendar`,
`CSKH SLA Obligation`, `CSKH KPI Run`, `CSKH KPI Snapshot`, `CSKH Export Job`,
`CSKH Placement`, `CSKH Import Batch`, `CSKH Receiving Unit`

**Gate:** `src_counts == dst_counts` + min `CSKH Working Calendar ≥ 1` + RBAC ok  
**RBAC:** Admin readable + BOD Viewer no export perm + `reconcile_p2_invariants()`

---

## Credentials và bảo mật

| Mục | Xử lý |
|-----|-------|
| `ADMIN_PASSWORD` | `openssl rand -hex 24` per job |
| `DB_ROOT_PASSWORD` | `openssl rand -hex 24` per job |
| Quyền repo | `contents: read` (read-only) |
| Artifact upload | `actions: write` (required for upload-artifact@v4) |
| Evidence sanitizer | Xóa secrets + PII trước upload |

---

## Bằng chứng dự kiến (artifacts per job)

```
nt06-evidence-<run_id>/
  nt06-race-result.json        ← race probe result (status/reconciliation)
  nt06.junit.xml               ← Frappe test JUnit
  nt06.log
  workflow-metadata.json
  SHA256SUMS.txt

nt20-evidence-<run_id>/
  nt20-perf-result.json        ← p95 per endpoint + scheduler health
  nt20-unit.junit.xml          ← NT18-NT21 unit test JUnit
  nt20-unit.log
  serve.log                    ← bench serve log (nếu lỗi)
  workflow-metadata.json
  SHA256SUMS.txt

nt21-evidence-<run_id>/
  nt21-verify-result.json      ← count match + RBAC check
  workflow-metadata.json
  SHA256SUMS.txt
```

---

## Điểm còn lại cần T0 theo dõi (đã thu hẹp đáng kể)

> [!NOTE]
> Chỉ còn 2 điểm nhỏ chưa kiểm được từ Windows — cần chạy thực tế mới xác nhận:

1. **NT06 actor**: Script thử `administrator` trước, nếu thiếu role thì thử `crm.admin@dev.local`. Nếu cả hai fail `require_marketing_import_actor`, probe trả `ERROR`. Seed data cần đảm bảo có ít nhất một user với `Sales Manager` hoặc `CSKH CRM Admin` role.

2. **NT20 HTTP login**: `_login()` đọc `admin_password` từ `site_config.json` trong container. Nếu bench không ghi vào file này (một số phiên bản bench dùng env thay thế), cần pass `--actor` hoặc đọc từ `$ADMIN_PASSWORD` env — script đã có fallback `os.environ.get("ADMIN_PASSWORD")`.

---

## Không thực hiện

- ❌ Không push remote
- ❌ Không trigger workflow  
- ❌ Không merge vào `codex/marketing-plan-20261129`
- ❌ Không thay đổi production/VPS

---

*Lập bởi T1B — 2026-11-30 13:34 ICT. HEAD: `8f6aec4`. Chuyển T0/T1C review.*
