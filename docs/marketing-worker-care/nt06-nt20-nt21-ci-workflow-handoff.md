# Bàn giao T0/T1C — Workflow NT06, NT20, NT21 (CRM Marketing CI)

> **Trạng thái:** Bản draft local — chưa push, chưa kích hoạt. Chờ T0 review và quyết định push.

---

## Thông tin nhánh

| Mục | Giá trị |
|-----|---------|
| Nhánh workflow | `t1b/nt06-nt20-nt21-ci-workflow` |
| Base commit (app) | `e37dbecae47b1ad2490ce6f99dea68495948f6d3` |
| apps/ tree SHA | `af161f4e8eaa9cb0a4e5fc7bc628be7df05587d6` |
| apps/crm_cskh tree SHA | `acbb33ea59778976fc906f1e91b3a730a4ff2046` |
| Nhánh ứng dụng | `codex/marketing-plan-20261129` (KHÔNG thay đổi) |

> [!IMPORTANT]
> Nhánh `t1b/nt06-nt20-nt21-ci-workflow` **không được merge** vào `codex/marketing-plan-20261129`.
> Chỉ dùng để T0 review và kích hoạt CI độc lập khi sẵn sàng.

---

## Files tạo mới (delta)

```
.github/workflows/p4-nt06-nt20-nt21-marketing-ci.yml   ← Workflow YAML chính
deploy/dev/nt06_concurrent_import.py                    ← NT06 race probe
deploy/dev/nt20_performance_probe.py                    ← NT20 p95 latency + scheduler
deploy/dev/nt21_backup_restore_verify.py                ← NT21 data integrity + RBAC
deploy/dev/ci_sanitize_evidence.py                      ← Shared sanitizer (tái dùng)
docs/marketing-worker-care/nt06-nt20-nt21-ci-workflow-handoff.md  ← File này
```

---

## Lệnh kích hoạt (T0 chạy khi sẵn sàng)

```bash
# 1. Push nhánh lên remote (T0 quyết định)
git push origin t1b/nt06-nt20-nt21-ci-workflow

# 2. Trigger thủ công qua gh CLI
gh workflow run p4-nt06-nt20-nt21-marketing-ci.yml \
  --ref t1b/nt06-nt20-nt21-ci-workflow \
  -f app_commit_sha=e37dbecae47b1ad2490ce6f99dea68495948f6d3

# 3. Hoặc qua GitHub UI:
#    Actions → "P4 Marketing CI — NT06, NT20, NT21" → Run workflow → chọn nhánh trên
```

---

## Cấu hình runner

| Thuộc tính | Giá trị |
|------------|---------|
| Runner | `ubuntu-24.04` (GitHub-hosted) |
| RAM khuyến nghị | ≥ 8 GB (GitHub standard: 7 GB) |
| CPU | ≥ 2 vCPU |
| Disk | ≥ 20 GB (Docker images + bench volumes) |
| Self-hosted runner | Không bắt buộc; có thể dùng nếu muốn tăng tốc |

---

## Điều kiện kích hoạt

- **Chỉ `workflow_dispatch`** — không tự chạy khi push hoặc PR.
- Input bắt buộc: `app_commit_sha` (mặc định `e37dbecae47b1ad2490ce6f99dea68495948f6d3`).
- Job đầu tiên `verify-tree-sha` sẽ **FAIL ngay** nếu SHA input không khớp SHA ghim.

---

## Mô tả từng job

### Job 0: `verify-tree-sha` (Gate chung)

- Xác minh input SHA = `e37dbecae47b1ad2490ce6f99dea68495948f6d3`.
- Xác minh `git rev-parse HEAD:apps` = `af161f4e8eaa9cb0a4e5fc7bc628be7df05587d6`.
- Xác minh `git rev-parse HEAD:apps/crm_cskh` = `acbb33ea59778976fc906f1e91b3a730a4ff2046`.
- Cross-check với `deploy/images/release-lock.json`.
- **NT06/NT20/NT21 chỉ chạy nếu job này PASS** (`needs: verify-tree-sha`).

### Job 1: `nt06-concurrent-import` (NT06)

**Mục tiêu:** Xác nhận import đồng thời (2 worker cùng `confirm_marketing_import` trên cùng `batch_id`) không nhân đôi dữ liệu.

| Bước | Mô tả |
|------|-------|
| Bootstrap | Dựng stack + site DEV từ `deploy/dev/docker-compose.yml` |
| Seed | `run-seed.sh` → dữ liệu giả |
| Test site | `bench new-site` riêng + `allow_tests=true` |
| Frappe test | `test_xls_biff_reader_cp1258_csv_and_concurrent_confirm_race_recovery` |
| Race probe | `nt06_concurrent_import.py` — 2 process song song xác nhận cùng batch |
| Gate | `actual_work_item_count == expected_rows` và không crash |

**Bằng chứng dự kiến:**
- `nt06-evidence-<run_id>/nt06-race-result.json` — kết quả race probe
- `nt06-evidence-<run_id>/nt06.junit.xml` — JUnit từ Frappe test
- `nt06-evidence-<run_id>/workflow-metadata.json` + `SHA256SUMS.txt`

### Job 2: `nt20-performance` (NT20)

**Mục tiêu:** p95 latency ≤ ngưỡng cho 4 endpoint; scheduler và RQ worker hoạt động.

| Endpoint | Ngưỡng p95 |
|----------|-----------|
| `list_care_queue` | 3 000 ms |
| `get_cskh_overview` | 3 000 ms |
| `get_marketing_drilldown` | 3 000 ms |
| `export_marketing_excel` | 5 000 ms |

Mỗi endpoint: 20 lần đo; p95 lấy từ phân vị thực tế.

Scheduler: gọi thẳng `materialize_due_care_reminders()` trong bench env, kiểm `CSKH Care Reminder` count.

**Bằng chứng dự kiến:**
- `nt20-evidence-<run_id>/nt20-perf-result.json` — percentiles từng endpoint
- `nt20-evidence-<run_id>/nt20-unit.junit.xml` — NT18-NT21 unit test (nếu chạy được)
- `nt20-evidence-<run_id>/workflow-metadata.json` + `SHA256SUMS.txt`

### Job 3: `nt21-backup-restore` (NT21)

**Mục tiêu:** Backup site gốc (kèm file) → restore → migrate (×2) → so khớp record counts + RBAC.

| Bước | Mô tả |
|------|-------|
| Seed | Dữ liệu giả vào `nt21-src.localhost` |
| Backup | `bench backup --with-files` |
| New site | `nt21-restore.localhost` — fresh install |
| Restore | `bench restore db + --with-public-files + --with-private-files` |
| Migrate | `bench migrate` × 2 (idempotency) |
| Verify (script) | `nt21_backup_restore_verify.py` — counts match + RBAC |
| Verify (inline) | Python trực tiếp trong container — cross-check độc lập |

RBAC kiểm tra:
- Admin có thể đọc `CSKH Work Item`.
- `CSKH BOD Viewer` không có `export` permission trên `CSKH Work Item`.
- `reconcile_p2_invariants()` PASS trên site restored.

**Bằng chứng dự kiến:**
- `nt21-evidence-<run_id>/nt21-verify-result.json` — counts + RBAC
- `nt21-evidence-<run_id>/workflow-metadata.json` + `SHA256SUMS.txt`

---

## Credentials và bảo mật

| Vấn đề | Xử lý |
|--------|-------|
| `ADMIN_PASSWORD` | Sinh ngẫu nhiên mỗi job (`openssl rand -hex 24`) |
| `DB_ROOT_PASSWORD` | Sinh ngẫu nhiên mỗi job |
| `SEED_PASSWORD` | Giả (`DevSeed-Only-2026!`) — không phải bí mật thật |
| Quyền repo | `permissions: contents: read` — read-only |
| Pull/push secret | Không dùng; `actions/checkout` chỉ đọc |
| Credentials in evidence | Sanitizer (`ci_sanitize_evidence.py`) xóa trước khi upload |

---

## Điểm còn thiếu / cần T0 quyết định

> [!WARNING]
> Các điểm sau chưa được giải quyết trong bản draft này:

1. **`prepare_marketing_import_batch` API** — NT06 race probe giả định hàm này tồn tại trong `crm_cskh.worker_care.marketing_import`. Nếu tên khác, cần sửa import trong `nt06_concurrent_import.py`.

2. **`marketing_scheduler.materialize_due_care_reminders`** — NT20 probe giả định path import này. Nếu hàm nằm ở module khác, probe trả `skip` thay vì fail — cần T0 xác nhận path.

3. **`CSKH Marketing DocType v6`** — NT21 inline check có thêm DocType này; nếu không có table tương ứng sau restore sẽ trả count = -1 và FAIL. Cần xác nhận tên chính xác.

4. **`CSKH Care Reminder`** — DocType này được NT20 scheduler check kiểm. Nếu không tồn tại sẽ ném exception trong probe. Cần xác nhận.

5. **Runner self-hosted** — Nếu dùng self-hosted runner (Linux), cần đảm bảo Docker Compose v2 đã cài. GitHub-hosted `ubuntu-24.04` đã có sẵn.

6. **`nt20_test` step** — Dùng `steps.test_site.outcome` nhưng step `test_site` chỉ có trong NT06 job. Trong NT20 job, step đó không tồn tại nên condition sẽ luôn skip. Cần T0 quyết định có muốn tạo thêm fresh test site trong NT20 để chạy unit test hay bỏ qua step đó.

7. **`actions/upload-artifact@v4`** — cần GitHub Actions runner có quyền upload artifact (`permissions: actions: write` hoặc mặc định). Workflow hiện chỉ khai `contents: read` — cần thêm nếu runner bị giới hạn.

---

## Không thực hiện (theo cam kết T0)

- ❌ Không push nhánh lên remote.
- ❌ Không kích hoạt workflow.
- ❌ Không merge vào `codex/marketing-plan-20261129`.
- ❌ Không thay đổi production hay VPS.
- ❌ Không tạo placeholder chữ ký hay deployment artifact.

---

*Lập bởi T1B — 2026-11-30. Chuyển T0/T1C review.*
