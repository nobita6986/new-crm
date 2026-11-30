# Bàn giao T0 / T1C — Bộ chạy GitHub Actions cô lập NT06, NT20, NT21 (Bản chỉnh sửa từ `6e911ed`)

> **Trạng thái:** Đã hoàn tất chỉnh sửa cục bộ trên nhánh `t1b/nt06-nt20-nt21-ci-workflow` (từ `6e911ed`). Ứng dụng được kiểm giữ cố định tại `e37dbecae47b1ad2490ce6f99dea68495948f6d3`. **Chưa push / chưa kích hoạt workflow** — dừng ở bản local để T0 duyệt push.

---

## 1. Thông tin nhánh & neo phiên bản ứng dụng

| Hạng mục | Giá trị |
|---|---|
| Worktree | `D:\HRP-app\new-crm\.worktrees\marketing-plan-20261129` |
| Nhánh CI thử nghiệm | `t1b/nt06-nt20-nt21-ci-workflow` (xuất phát từ `6e911ed`) |
| Commit ứng dụng được ghim (`PINNED_APP_SHA`) | `e37dbecae47b1ad2490ce6f99dea68495948f6d3` |
| `apps/` tree SHA | `af161f4e8eaa9cb0a4e5fc7bc628be7df05587d6` |
| `apps/crm_cskh` tree SHA | `acbb33ea59778976fc906f1e91b3a730a4ff2046` |
| Nhánh nghiệp vụ ứng dụng | `codex/marketing-plan-20261129` (**giữ nguyên, không sửa, không merge CI vào**) |

---

## 2. Tổng hợp 5 nhóm chỉnh sửa so với `6e911ed`

### 2.1. Tách checkout, quyền token tối thiểu & kiểm tra đường dẫn thật trong container
- **Hai bước `actions/checkout@v4` độc lập trong mọi job**, đều đặt `persist-credentials: false`:
  1. Checkout nhánh chứa workflow & script CI vào `$GITHUB_WORKSPACE`.
  2. Checkout ứng dụng ghim SHA `e37dbecae47b1ad2490ce6f99dea68495948f6d3` vào thư mục riêng `app/`, kiểm `git -C app status --porcelain` rỗng (không chép đè file CI vào cây ứng dụng).
- **Quyền `GITHUB_TOKEN`**: chỉ khai báo duy nhất `permissions: contents: read` (đã bỏ `actions: write`).
- **Trigger**: `push` giới hạn đúng nhánh `t1b/nt06-nt20-nt21-ci-workflow` kèm `workflow_dispatch`.
- **Ánh xạ đường dẫn container (`deploy/dev/docker-compose.ci-probes.yml`)**:

| Thành phần | Đường dẫn trên Runner | Mount vào container `bench` | Bước kiểm tra thực tế |
|---|---|---|---|
| Compose gốc ứng dụng | `app/deploy/dev/docker-compose.yml` | Mount `app/` -> `/src:ro` | `verify-tree-sha` + mọi job |
| Bootstrap & seed ứng dụng | `app/deploy/dev/bootstrap.sh`, `app/deploy/dev/seed/run-seed.sh`, `app/deploy/dev/seed/seed_demo.py` | `/src/deploy/dev/bootstrap.sh`, `/src/deploy/dev/seed/run-seed.sh`, `/src/deploy/dev/seed/seed_demo.py` | `docker compose exec -T bench test -f ...` trước khi chạy |
| Compose mount CI probes | `deploy/dev/docker-compose.ci-probes.yml` | Mount `$GITHUB_WORKSPACE/deploy/dev` -> `/ci-probes:ro` | `verify-tree-sha` + mọi job |
| Các probe NT06/NT20/NT21 | `deploy/dev/nt06_concurrent_import.py`, `nt20_performance_probe.py`, `nt21_backup_restore_verify.py` | `/ci-probes/nt06_concurrent_import.py`, `/ci-probes/nt20_performance_probe.py`, `/ci-probes/nt21_backup_restore_verify.py` | `docker compose exec -T bench test -f ...` trước khi gọi |
| Bộ khử nhạy cảm bằng chứng | `deploy/dev/ci_sanitize_evidence.py` | Chạy trực tiếp trên runner host sau khi `docker cp` | Kiểm tra tại `verify-tree-sha` |

### 2.2. NT06 — Hai tiến trình / giao dịch MariaDB thật cho cả hai kịch bản
- **Commit phần chuẩn bị trước khi chạy song song**: `upload_marketing_file` + `preview_marketing_import` tạo lô `DRY_RUN`, gọi `frappe.db.commit()` + `frappe.destroy()`, sau đó mở kết nối mới xác nhận `tabCSKH Import Batch.status == 'DRY_RUN'` và `COUNT(tabCSKH Import Row) == 0` rồi mới khởi chạy song song.
- **Hai tiến trình hệ điều hành độc lập (`multiprocessing` `spawn` + `Barrier(2)`)**: mỗi tiến trình mở kết nối MariaDB riêng, đóng snapshot đọc phụ trợ trước `barrier.wait()`, gọi `_run_with_tx_retry(confirm_marketing_import)` đồng thời, rồi `frappe.db.commit()` / `frappe.db.rollback()`.
- **Kịch bản A (xác nhận lặp cùng một lô `batch_id`)**: kiểm đồng thời hai tiến trình cùng `confirm_marketing_import(batch_id)` + một lần gọi lặp sau khi `COMPLETED` (`idempotent_replay == True`).
- **Kịch bản B (hai lô `batch_b1`, `batch_b2` có SĐT chồng lấn chạy song song)**:
  - `0901220001`: chỉ có ở lô 1 -> `new_created`.
  - `0901220002`: trùng SĐT **cùng họ tên** giữa lô 1 & lô 2 -> `1 new_created + 1 matched_existing`.
  - `0901220003`: trùng SĐT **khác họ tên** giữa lô 1 & lô 2 -> `1 new_created + 1 pending_conflict` (vào `tabCSKH Phone Conflict`).
  - `0901220004`: chỉ có ở lô 2 -> `new_created`.
- **Đối soát trực tiếp MariaDB sau khi cả hai giao dịch kết thúc**: kiểm đúng tên bảng/cột thật (`tabCRM Lead`, `tabCSKH Identity Index`, `tabCSKH Active Claim`, `tabCSKH Work Item.import_batch`, `tabCSKH Import Batch`, `tabCSKH Import Row.import_batch` & `row_outcome` & `matched_lead` & `created_work_item`, `tabCSKH Phone Conflict`) + `reconcile_p2_invariants()`.

### 2.3. NT20 — Endpoint thật `crm_cskh.api.marketing_crm`, tách smoke / tải 100k-1M-20 phiên, và xác nhận Scheduler + RQ Worker thật
- **Hợp đồng API & phương thức HTTP đã đối chiếu mã nguồn (`apps/crm_cskh/crm_cskh/api/marketing_crm.py`)**:

| Endpoint ID | Đường dẫn RPC | HTTP Verb | Tham số / Body | Kiểm tra hợp đồng | Ngưỡng p95 (tải) |
|---|---|---|---|---|---|
| `list_care_queue` | `/api/method/crm_cskh.api.marketing_crm.list_care_queue` | `GET` | `?queue_key=all&page=1&page_size=20` | HTTP 200, `message.items` (list) | `<= 3 000 ms` |
| `list_care_queue_search` | `/api/method/crm_cskh.api.marketing_crm.list_care_queue` | `GET` | `?queue_key=all&search=09100&page=1&page_size=20` | HTTP 200, `message.items` (list) | `<= 3 000 ms` |
| `get_marketing_drilldown` | `/api/method/crm_cskh.api.marketing_crm.get_marketing_drilldown` | `GET` | `?metric_key=contact_logs_in_period&page=1&page_size=20` | HTTP 200, `message.items` (list) | `<= 3 000 ms` |
| `get_cskh_overview` | `/api/method/crm_cskh.api.marketing_crm.get_cskh_overview` | `GET` | *(kỳ hiện hành mặc định)* | HTTP 200, `message.summary_cards` | `<= 5 000 ms` |
| `export_marketing_excel` | `/api/method/crm_cskh.api.marketing_crm.export_marketing_excel` | `POST` | JSON `{"export_target": "overview_per_cskh"}` + header `X-Frappe-CSRF-Token` | HTTP 200, `message.job_id` + tải `.xlsx` (`PK\x03\x04`) | `<= 5 000 ms` |

- **4 bước tách biệt rõ ràng trong job `nt20-performance`** (chạy trên Gunicorn `4 workers × 4 gthreads` thực tế):
  1. `--mode smoke`: đo nhanh trên dữ liệu seed nhỏ trước khi nạp tải lớn + kiểm HTTP `bod.viewer@dev.local` (`get_cskh_overview` -> `200`, `list_care_queue` -> `403`).
  2. `--mode seed-load`: nạp lô lớn vào MariaDB đạt **`>= 100.000` hồ sơ (`tabCRM Lead`, `tabCSKH Identity Index`, `tabCSKH Work Item`, `tabCSKH Assignment History`)** và **`>= 1.000.000` nhật ký (`tabCSKH Contact Attempt`)**, khởi tạo đủ **20 tài khoản vận hành thực tế** (`17 Staff + 2 Team Leaders + 1 CRM Admin`), kiểm `reconcile_p2_invariants()` và chạy `ANALYZE TABLE`.
  3. `--mode load`: đăng nhập **20 phiên HTTP độc lập thật** (`20 CookieJar` / `20 sid` riêng biệt trong Redis + `20 CSRF token`), bắn đồng thời qua `ThreadPoolExecutor(max_workers=20)` và kiểm ngưỡng `p95` theo Mục 11 Kế hoạch.
  4. `--mode scheduler`:
     - Gọi trực tiếp `materialize_due_care_reminders()` chỉ được ghi nhận ở mục `direct_call_quick_check` (`is_gate: false`) trên bản ghi kiểm nhanh riêng.
     - **Gate chính (`is_gate: true`)**: tạo `CSKH Placement` đang làm việc mới (`plc_bg`), xóa sạch `CRM Task` của `plc_bg` về `0` rồi commit, đặt `Scheduled Job Type` (`crm_cskh.services.marketing_placement.materialize_due_care_reminders`) tới hạn và ngắt kết nối. Tiến trình nền `bench schedule` (chu kỳ tick 5s) + `bench worker --queue short,default,long` phải tự động đẩy job qua Redis/RQ và tạo đủ **4 `CRM Task`** (`post_join_d1`, `post_join_d3`, `post_join_d7`, `milestone_verify`), tăng `Scheduled Job Log` (`Complete`), đồng thời giữ `latest_confirmed_days == 0` (NT14).

### 2.4. NT21 — Sao lưu kèm tệp -> khôi phục site sạch -> migrate -> đối soát dữ liệu, tệp & RBAC bằng tài khoản seed (`SKIP` = `FAIL`)
- **Chuẩn bị trước sao lưu (`--mode prepare-source` trên `nt21-src.localhost`)**: tạo dữ liệu nghiệp vụ thật gồm danh mục nhà máy/CTV, 2 lô import CSV cho Nhóm 1 & Nhóm 2, nhật ký liên hệ, lịch phỏng vấn đạt, lịch hẹn nhận việc, nhận việc thực tế, xác nhận `8` ngày đi làm + `CSKH Milestone Event`, chuyển phụ trách `staff.a -> staff.b`, xuất 2 tệp `.xlsx` (1 có PII của Leader + 1 không PII của BOD), và 1 tệp công khai trong `public/files`; lưu manifest số lượng 23 DocType + mã băm SHA-256 của toàn bộ tệp `public/files` và `private/files`.
- **Sao lưu -> Khôi phục -> Migrate**: `bench --site nt21-src.localhost backup --with-files` -> tạo site mới sạch `nt21-restore.localhost` -> `bench --site nt21-restore.localhost --force restore <db.sql.gz> --with-public-files <files.tar> --with-private-files <private-files.tar>` -> `bench --site nt21-restore.localhost migrate` × 2.
- **Đối soát sau migrate (`--mode verify`)**:
  - Khớp 1:1 số bản ghi cả 23 DocType giữa `nt21-src.localhost` và `nt21-restore.localhost`, đảm bảo số lượng tối thiểu > 0 cho toàn bộ bảng Marketing CRM, bảo toàn `owner_at_placement == staff.a@dev.local` + `CSKH Milestone Event`, và `reconcile_p2_invariants()["ok"] == True`.
  - Khớp 100% danh sách tệp và SHA-256 trong cả `public/files` và `private/files` + tải thử `.xlsx` sau khôi phục.
  - **6 phép kiểm quyền bắt buộc bằng tài khoản seed thực tế** (`crm.admin@dev.local`, `team1.leader@dev.local`, `staff.a@dev.local`, `staff.b@dev.local`, `staff.c@dev.local`, `bod.viewer@dev.local`) qua `frappe.get_list` (có áp `permission_query_conditions`), `frappe.has_permission`, và API `marketing_crm` (gồm chặn vượt nhóm `L-23`, ẩn PII sau bàn giao `A -> B`, và `0 PII` cho BOD).
  - **Quy tắc đóng cổng nghiêm ngặt (`evaluate_mandatory_rbac_gate`)**: mọi phép kiểm quyền bắt buộc có `status != "PASS"` (kể cả `"SKIP"`, `"FAIL"`, `"ERROR"` hoặc thiếu key) đều bị đánh trượt (`exit 1`). Đã kèm `--self-test` kiểm chứng tự động ngay ở job Gate 0.

---

## 3. Mô tả lượt chạy đầu tiên (khi T0 duyệt push)

### 3.1. Điều kiện trước khi chạy
- GitHub-hosted runner `ubuntu-24.04` (mặc định 4 vCPU, 16 GB RAM, SSD trống >= 14 GB cho MariaDB 100k/1M).
- Commit ứng dụng `e37dbecae47b1ad2490ce6f99dea68495948f6d3` đã có trên remote repository để bước `actions/checkout@v4` (`ref: e37dbec...`) tải được vào `app/`.
- Không yêu cầu bất kỳ GitHub Secret cấu hình trước nào (mật khẩu DB/Admin sinh ngẫu nhiên tạm thời mỗi job; mật khẩu tài khoản seed DEV đọc từ `seed_demo.py` và bị xóa khỏi log/artifact trước khi upload).

### 3.2. Trình tự kích hoạt lượt chạy đầu tiên
Khi T0 phê duyệt push nhánh thử nghiệm:
```bash
git push -u origin t1b/nt06-nt20-nt21-ci-workflow
```
- Do workflow có trigger `on.push.branches: ["t1b/nt06-nt20-nt21-ci-workflow"]`, ngay khi push lên nhánh này lượt chạy đầu tiên sẽ tự động khởi chạy (hoặc có thể kích hoạt lại thủ công qua `gh workflow run p4-nt06-nt20-nt21-marketing-ci.yml --ref t1b/nt06-nt20-nt21-ci-workflow`).
- **Luồng thực thi dự kiến**:
  1. **`verify-tree-sha` (~1 phút)**: kiểm tra SHA ứng dụng `e37dbec...`, `apps/` tree SHA, `apps/crm_cskh` tree SHA, `release-lock.json`, xác nhận `app/` sạch nguyên vẹn, kiểm đường dẫn các script trên host và chạy `nt21_backup_restore_verify.py --self-test`.
  2. **Ba job chạy song song độc lập (`needs: verify-tree-sha`)**:
     - **`nt06-concurrent-import` (~12–18 phút)**: dựng MariaDB/Redis/Bench -> kiểm đường dẫn trong container -> bootstrap & seed -> chạy unit test parser/race -> chạy probe 2 tiến trình MariaDB (Scenario A + Scenario B) -> khử nhạy cảm & tải lên `nt06-evidence-<run_id>`.
     - **`nt20-performance` (~25–40 phút)**: dựng stack -> kiểm đường dẫn trong container -> bootstrap & seed nhỏ -> bật Gunicorn `4x4` + `bench worker` + `bench schedule` (kiểm `pgrep` fail-closed) -> `nt20_smoke` -> `nt20_seed_load` (`100.000` hồ sơ + `1.000.000` nhật ký + `20` tài khoản) -> `nt20_load` (`20` phiên `sid` đồng thời) -> `nt20_scheduler` (xác nhận scheduler + RQ worker thật tạo đủ 4 `CRM Task`) -> khử nhạy cảm & tải lên `nt20-evidence-<run_id>`.
     - **`nt21-backup-restore` (~15–22 phút)**: dựng stack -> kiểm đường dẫn trong container -> bootstrap, seed & tạo dữ liệu/tệp Marketing trên `nt21-src.localhost` -> `bench backup --with-files` -> tạo `nt21-restore.localhost` sạch, `bench restore` kèm public/private files, `bench migrate` × 2 -> đối soát 23 DocType, SHA-256 tệp và 6 kiểm tra RBAC bắt buộc (`SKIP = FAIL`) -> khử nhạy cảm & tải lên `nt21-evidence-<run_id>`.

---

## 4. Danh mục bằng chứng thu được sau lượt chạy

- `nt06-evidence-<run_id>`: `container-paths.txt`, `nt06-unit.log`, `nt06-probe-result.json`, `nt06-status.txt`, `workflow-metadata.json`, `SHA256SUMS.txt`.
- `nt20-evidence-<run_id>`: `container-paths.txt`, `nt20-smoke-result.json`, `nt20-seed-load-result.json`, `nt20-load-result.json`, `nt20-scheduler-result.json`, `worker.log`, `scheduler.log`, `nt20-status.txt`, `workflow-metadata.json`, `SHA256SUMS.txt`.
- `nt21-evidence-<run_id>`: `container-paths.txt`, `nt21-src-manifest.json`, `nt21-verify-result.json`, `nt21-status.txt`, `workflow-metadata.json`, `SHA256SUMS.txt`.

---

## 5. Giới hạn phạm vi đã tuân thủ

- Dừng ở commit local trên nhánh `t1b/nt06-nt20-nt21-ci-workflow` để T0 duyệt push.
- Không push, không dispatch workflow, không chạm `codex/marketing-plan-20261129`, `main`, hay môi trường ngoài worktree.
