# Bàn giao T0 / T1C — Bộ chạy GitHub Actions cô lập NT06, NT20, NT21 (Khắc phục vòng 7 trên nền `99d16d1`)

> **Trạng thái:** Đã hoàn tất đóng toàn bộ các điểm còn sót từ báo cáo T1C vòng 7 trên nhánh local `t1b/nt06-nt20-nt21-ci-workflow`. Ứng dụng được kiểm giữ cố định tại `e37dbecae47b1ad2490ce6f99dea68495948f6d3` (`apps/` không thay đổi). **Dừng ở bản local để T0 duyệt lượt chạy.**

---

## 1. Thông tin nhánh & neo phiên bản ứng dụng

| Hạng mục | Giá trị |
|---|---|
| Worktree | `D:\HRP-app\new-crm\.worktrees\marketing-plan-20261129` |
| Nhánh CI thử nghiệm | `t1b/nt06-nt20-nt21-ci-workflow` |
| Chuỗi commit CI | `6e911ed` -> `99d16d1` -> **commit mới (xem `git log -1`)** |
| Commit ứng dụng ghim (`PINNED_APP_SHA`) | `e37dbecae47b1ad2490ce6f99dea68495948f6d3` |
| `apps/` tree SHA | `af161f4e8eaa9cb0a4e5fc7bc628be7df05587d6` |
| `apps/crm_cskh` tree SHA | `acbb33ea59778976fc906f1e91b3a730a4ff2046` |
| Nhánh nghiệp vụ ứng dụng | `codex/marketing-plan-20261129` (**giữ nguyên, không sửa, không merge CI vào**) |

---

## 2. Bảng đối chiếu `F-CI-01` đến `F-CI-08` với báo cáo T1C vòng 7

| Mã điểm | Hạng mục kiểm định (T1C vòng 6 & vòng 7) | Trạng thái tại `99d16d1` (T1C vòng 7) | Cách xử lý triệt để ở commit mới | Bằng chứng kiểm tra cục bộ |
|---|---|---|---|---|
| **F-CI-01** | Tách checkout ứng dụng ghim SHA (`app/`) khỏi checkout CI; kiểm tra script có mặt tại đường dẫn container gọi (`/src/...` & `/ci-probes/...`); `persist-credentials: false` | Đã đóng phần tách checkout & mount `/ci-probes:ro`; còn lưu ý truyền input SHA an toàn (xem `F-CI-08`) | Giữ nguyên hai bước `actions/checkout@v4` độc lập (`persist-credentials: false`), kiểm `git -C app status --porcelain` rỗng và chạy `test -f` trong container `bench` ở mọi job | YAML AST check: 2 checkout/job, `persist-credentials: false`, `git diff e37dbec.. -- apps/` rỗng |
| **F-CI-02** | Giới hạn trigger `push` đúng nhánh CI thử nghiệm và quyền token tối thiểu `permissions: contents: read` | Đã đóng tại `99d16d1` | Giữ nguyên `on.push.branches: ["t1b/nt06-nt20-nt21-ci-workflow"]` và duy nhất `permissions: { contents: read }` | YAML AST check: `permissions == {'contents': 'read'}` |
| **F-CI-03** | **NT06**: hai tiến trình OS / giao dịch MariaDB thật (`spawn` + `Barrier(2)`), `frappe.db.commit()` phần chuẩn bị trước khi chạy song song, kiểm cả lặp cùng lô (A) & hai lô chồng SĐT (B), đối soát trực tiếp MariaDB | Đã đóng tại `99d16d1` | Giữ nguyên đầy đủ trong `deploy/dev/nt06_concurrent_import.py` | `py_compile` + unit regression `test_xls_biff_reader_cp1258_csv_and_concurrent_confirm_race_recovery` PASS |
| **F-CI-04** | **NT20 HTTP & Tải**: dùng đúng `crm_cskh.api.marketing_crm.*` và HTTP verb (`export_marketing_excel` là `POST` kèm CSRF), tách `smoke` dữ liệu nhỏ khỏi lượt tải `100.000` hồ sơ / `1.000.000` nhật ký / `20` phiên `sid` đồng thời | Đã đóng hợp đồng HTTP; **CÒN SÓT (Vòng 7 — Mục 3)**: shell `nt20_seed_load` chạy `clear-cache` / `kill -HUP` sau probe làm mất mã lỗi khi `seed-load` thất bại | Trong step `nt20_seed_load`, bắt `seed_rc=$?` ngay sau `nt20_performance_probe.py --mode seed-load`; nếu `seed_rc != 0` thì thoát ngay `exit "$seed_rc"` (bỏ qua `clear-cache` / `kill -HUP`). Giữ nguyên `100.000` / `1.000.000` / `20` phiên; bổ sung ghi đo tài nguyên (`cpu`, `mem`, `disk_free_gib`, `innodb_buffer_pool_mib`) và khối `runner_sizing_recommendation` khi thiếu tài nguyên | Chạy thật trên Git Bash: mô phỏng `SIM_SEED_RC=17` trả đúng `rc=17` và không chạy `clear-cache`; `SIM_SEED_RC=0` trả `rc=0` |
| **F-CI-05** | **NT20 Scheduler/RQ & NT21 CSV lookup**: CSV có dòng tiêu đề (`header_row = 1`) lưu dòng dữ liệu đầu ở `row_number = 2` (không phải `1`) | **CÒN SÓT (Vòng 7 — Mục 1)**: `nt20_performance_probe.py` và `nt21_backup_restore_verify.py` tra `row_number = 1` lấy ra `None` | Viết hàm `resolve_single_batch_work_item(frappe, batch_id, raw_phone, expected_row_number=...)` ở cả NT20 & NT21: chuẩn hóa SĐT (`normalize_vn_phone`), truy vấn theo `(import_batch, normalized_phone)`, bắt buộc khớp **đúng 1 dòng** (`len == 1`), khớp `row_number` (`2, 3, 4`) và xác nhận `CSKH Work Item` tồn tại trước khi chạy tiếp | Chạy thật trên `_SqliteFrappeHarness`: dòng 1 là `None`, hàm mới lấy đúng `row_number = 2, 3, 4` và ném `RuntimeError` khi SĐT không khớp |
| **F-CI-06** | **NT21 chuẩn bị dữ liệu nguồn (`prepare-source`)**: ca ghi nhật ký liên hệ đầu tiên trên đợt đang mở phải tuân thủ ràng buộc Kế hoạch §5.4 + lấy đúng `milestone_event_id` | **CÒN SÓT (Vòng 7 — Mục 2a)**: `record_contact_log` thiếu `next_followup_at` hoặc `pause_reason + pause_review_date` dẫn tới `InvalidRequest`; đồng thời đọc nhầm khóa `effective_milestone_id` thay vì `milestone_event_id` | Truyền `pause_reason="Chờ điều phối nhà máy xác nhận ca phỏng vấn"` kèm `pause_review_date=(today_d + timedelta(days=1)).isoformat()` (dùng `getdate(now_datetime())` đồng bộ múi giờ site) và đọc đúng `wd_conf["milestone_event_id"]` (kèm kiểm `exists`) | Chạy trọn luồng `prepare-source` thật trên `_SqliteFrappeHarness` (`record_contact_log` -> phỏng vấn -> hẹn nhận việc -> nhận việc -> xác nhận 8 ngày -> chuyển giao -> xuất Excel -> `reconcile_p2_invariants()['ok'] == True`) PASS 100% |
| **F-CI-07** | **NT21 kiểm quyền bắt buộc (`SKIP` = `FAIL`) & quyền BOD trên `CSKH Worker Phone`** | **CÒN SÓT (Vòng 7 — Mục 2b)**: `frappe.get_list("CSKH Worker Phone")` dưới tài khoản `bod.viewer@dev.local` ném `frappe.PermissionError` do bị chặn quyền đọc, làm probe rơi vào `ERROR` thay vì ghi `PASS` | Viết hàm `evaluate_bod_worker_phone_access`: kiểm `has_permission(..., ptype="read") == False`; bọc `frappe.get_list("CSKH Worker Phone")` bắt `(frappe.PermissionError, Forbidden)` -> ghi **`PASS`** (`denied_correctly=True, rows_returned=0`); nếu trả bất kỳ dòng dữ liệu nào hoặc `has_permission == True` -> ghi **`FAIL`**. Giữ nguyên `SKIP = FAIL` và không chạm phân quyền ứng dụng | `nt21_backup_restore_verify.py --self-test` kiểm chứng cả `PermissionError -> PASS`, `data_returned -> FAIL`, và `SKIP -> FAIL` đều PASS |
| **F-CI-08** | **An toàn biểu thức GitHub Actions**: không nội suy trực tiếp `${{ inputs.app_commit_sha }}` (hoặc `${{ ... }}`) vào trong chuỗi shell `run:` | **CÒN SÓT (Vòng 7 — Mục 4)**: bước `verify-tree-sha` dùng `input_sha="${{ github.event.inputs.app_commit_sha ... }}"` trực tiếp trong `run:` | Truyền `INPUT_APP_SHA: ${{ inputs.app_commit_sha }}` qua khối `env:` của step rồi so sánh `"${INPUT_APP_SHA:-$PINNED_APP_SHA}" != "$PINNED_APP_SHA"` trong bash; chuyển toàn bộ các biến outcome còn lại sang `env:` (0 biểu thức `${{` nằm trong `run:` trên toàn file YAML) | Quét AST YAML xác nhận `0` biểu thức `${{` trong mọi khối `run:`; kiểm trên Git Bash với payload `$(exit 0)` bị từ chối an toàn (`exit 1`) |

---

## 3. Lưu ý tài nguyên Runner cho mục tiêu NT20 (`100.000` hồ sơ / `1.000.000` nhật ký / `20` phiên)

- Bộ chạy **giữ nguyên 100%** quy mô mục tiêu theo Mục 11 Kế hoạch: `100.000` hồ sơ (`tabCRM Lead` + `tabCSKH Work Item`), `1.000.000` nhật ký (`tabCSKH Contact Attempt`), và `20` phiên đăng nhập `sid` đồng thời trên Gunicorn `4 workers × 4 gthreads`.
- Cả hai bước `nt20_seed_load` và `nt20_load` đều thu thập số đo hạ tầng thực tế (`cpu_count`, `mem_total_mib`, `mem_available_mib`, `disk_total_gib`, `disk_free_gib`, `mariadb_innodb_buffer_pool_mib`, `runner-resources-before/after-seed.txt`).
- Nếu GitHub-hosted runner tiêu chuẩn (`ubuntu-24.04` 4 vCPU / 16 GB RAM / ~14 GB SSD trống, MariaDB `innodb_buffer_pool_size` mặc định 128 MiB) thiếu tài nguyên hoặc chạm ngưỡng `p95`, probe vẫn đánh `FAIL` trung thực và xuất khối `runner_sizing_recommendation` kèm đề xuất cấu hình chuẩn:
  - **Runner đề xuất khi mở rộng hạ tầng đo tải:** GitHub Larger Runner hoặc self-hosted Linux cô lập (`ubuntu-24.04`, **8 vCPU / 32 GB RAM / >= 30 GB NVMe SSD trống**), cấu hình MariaDB `--innodb-buffer-pool-size=2G --innodb-log-file-size=512M`.

---

## 4. Lệnh kích hoạt khi T0 phê duyệt

```bash
git push -u origin t1b/nt06-nt20-nt21-ci-workflow
```
*(Trigger `push` chỉ gắn với nhánh `t1b/nt06-nt20-nt21-ci-workflow`; cũng hỗ trợ `workflow_dispatch` với `app_commit_sha=e37dbecae47b1ad2490ce6f99dea68495948f6d3`.)*
