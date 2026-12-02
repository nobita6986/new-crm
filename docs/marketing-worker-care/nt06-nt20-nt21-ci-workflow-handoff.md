# Bàn giao T0 / T1C — Bộ chạy GitHub Actions cô lập NT06, NT20, NT21 (Cập nhật sau commit `b86b522`)

> **Trạng thái:** Đã hoàn tất sửa bộ chạy CI trên nhánh local `t1b/nt06-nt20-nt21-ci-workflow`. Ứng dụng được kiểm giữ cố định tại `e37dbecae47b1ad2490ce6f99dea68495948f6d3` (`apps/` không thay đổi). **Dừng ở bản local để T0 và T1C duyệt.**

---

## 1. Thông tin nhánh & neo phiên bản ứng dụng

| Hạng mục | Giá trị |
|---|---|
| Worktree | `D:\HRP-app\new-crm\.worktrees\marketing-plan-20261129` |
| Nhánh CI thử nghiệm | `t1b/nt06-nt20-nt21-ci-workflow` |
| Commit bộ chạy nền | `b86b52266d8a3d5ace04ab6e57060eb3d001447f` |
| Commit ứng dụng ghim (`PINNED_APP_SHA`) | `e37dbecae47b1ad2490ce6f99dea68495948f6d3` |
| `apps/` tree SHA | `af161f4e8eaa9cb0a4e5fc7bc628be7df05587d6` |
| `apps/crm_cskh` tree SHA | `acbb33ea59778976fc906f1e91b3a730a4ff2046` |
| Nhánh nghiệp vụ ứng dụng | `codex/marketing-plan-20261129` (**giữ nguyên tại `e37dbec`, không sửa, không merge CI vào**) |

---

## 2. Chi tiết 2 nội dung nâng cấp chính

### 2.1. NT06 Scenario B dùng 2 tài khoản Marketing thử nghiệm riêng biệt
- **Scenario A (Giữ nguyên):** Xác nhận lặp lại cùng một lô nhập (`batch_id`) đồng thời qua hai tiến trình OS (`multiprocessing` `spawn` + `Barrier(2)`) và một lượt replay sau commit (`idempotent_replay = True`).
- **Scenario B (Nâng cấp):**
  - Sử dụng hai tài khoản Marketing thử nghiệm có quyền quản lý nhóm độc lập:
    - Tài khoản B1: `team1.leader@dev.local` (Trưởng nhóm Marketing 1)
    - Tài khoản B2: `team2.leader@dev.local` (Trưởng nhóm Marketing 2, khác B1; nếu truyền trùng tài khoản sẽ bị từ chối ngay với `ValueError`).
  - Mỗi tài khoản tự tải lên và xem trước lô nhập riêng (`upload_marketing_file` + `preview_marketing_import`) với mục tiêu phân công hợp lệ theo nhóm (`staff.a`, `staff.b` cho Nhóm 1; `staff.c` cho Nhóm 2).
  - Cả hai lô chứa cùng các số điện thoại chuẩn hóa chồng lấn:
    - `0901220001`: Chỉ có ở B1 -> `new_created`
    - `0901220002`: Có ở cả B1 & B2 cùng họ tên ("NT06B Trần Thị Hai") -> 1 `new_created` + 1 `matched_existing`
    - `0901220003`: Có ở cả B1 & B2 khác họ tên ("NT06B Lê Văn Ba" vs "NT06B Phạm Thị Khác Tên") -> 1 `new_created` + 1 `pending_conflict` (ghi vào `tabCSKH Phone Conflict`)
    - `0901220004`: Chỉ có ở B2 -> `new_created`
  - Cam kết trước khi đua: Cả hai lô được xác nhận ở trạng thái `DRY_RUN`, `persisted_import_rows == 0`, và đúng chủ sở hữu (`batch_b1.owner == actor_b1`, `batch_b2.owner == actor_b2`) trên MariaDB.
  - Chạy đua xác nhận song song: Hai tiến trình OS đồng bộ qua `Barrier(2)`, mỗi tiến trình chạy dưới phiên đăng nhập của chính tài khoản tạo lô (`set_user(actor_b1)` vs `set_user(actor_b2)`) và mở giao dịch MariaDB độc lập.
  - Đối soát MariaDB hậu kiểm: Kiểm tra trực tiếp bảng `tabCSKH Import Batch` (cả hai `COMPLETED`, đúng `owner`), `tabCSKH Identity Index` (đúng 4 dòng), `tabCRM Lead` (đúng 4 dòng, không nhân đôi), `tabCSKH Work Item` (đúng 4 đợt, `max_open_cycles_per_lead == 1`), `tabCSKH Import Row` (3 + 3 dòng, khớp kết quả từng SĐT), `tabCSKH Phone Conflict` (>= 1 xung đột họ tên) và `reconcile_p2_invariants() == True`.

### 2.2. Điều kiện Upload Artifact chỉ sau khi làm sạch thành công (NT06, NT20, NT21)
- **Cấu hình step:**
  - Cả ba job đều đặt `id` tường minh cho step làm sạch: `id: sanitize_nt06`, `id: sanitize_nt20`, `id: sanitize_nt21` với `if: always()`.
  - Step `Upload ... evidence` trong cả ba job đổi điều kiện thành:
    ```yaml
    if: always() && steps.sanitize_<job>.outcome == 'success'
    ```
  - Step `Enforce ... CI gate` kiểm tra thêm `STEP_SANITIZE_<JOB>: ${{ steps.sanitize_<job>.outcome }}` để bắt buộc step làm sạch phải đạt `success`.
- **Xác minh hai nhánh:**
  - **Nhánh 1 (Probe lỗi, làm sạch thành công):** Khi bước probe thất bại (`steps.<probe>.outcome == 'failure'`), step làm sạch vẫn chạy (do `always()`) và thành công (`steps.sanitize_<job>.outcome == 'success'`). Điều kiện `always() && steps.sanitize_<job>.outcome == 'success'` đánh giá là **`True`** -> Artifact chẩn đoán (chứa `status.txt` ghi `rc!=0`, log lỗi đã khử PII/secret) **được tải lên đầy đủ**.
  - **Nhánh 2 (Làm sạch lỗi):** Khi step làm sạch thất bại (`steps.sanitize_<job>.outcome != 'success'`), điều kiện đánh giá là **`False`** -> Step upload **bị bỏ qua (skipped)**, ngăn chặn rò rỉ dữ liệu thô chưa khử bí mật.

---

## 3. Bằng chứng kiểm tra cục bộ (Verification Evidence)

1. **Kiểm tra tính toàn vẹn mã nguồn ứng dụng:**
   ```bash
   git diff e37dbecae47b1ad2490ce6f99dea68495948f6d3..HEAD -- apps/
   # Kết quả: rỗng (0 thay đổi trên apps/)
   ```
2. **Kiểm tra cú pháp & AST bảo mật Workflow GitHub Actions:**
   - Cú pháp YAML: Hợp lệ 100%.
   - Biểu thức `${{` lồng trong các khối `run:`: **0 khối** (Toàn bộ biến truyền qua `env:`).
   - Điều kiện Upload trong cả 3 job: Đều là `always() && steps.sanitize_<job>.outcome == 'success'`.
3. **Bộ kịch bản `--self-test` chạy thành công 100%:**
   - `python deploy/dev/nt06_concurrent_import.py --self-test` -> PASS (Kiểm định chuẩn hóa SĐT E.164, từ chối trùng tài khoản Scenario B, định dạng CSV UTF-8-sig, và kiểm thử logic hai nhánh upload artifact).
   - `python deploy/dev/ci_sanitize_evidence.py --self-test` -> PASS (Khử mật khẩu, số điện thoại, cookie, private URL; kiểm chứng nhánh probe lỗi ghi nhận metadata sạch; kiểm chứng bỏ qua upload khi làm sạch lỗi).
   - `python deploy/dev/nt21_backup_restore_verify.py --self-test` -> PASS (BOD Worker Phone PermissionError -> PASS, rò rỉ -> FAIL, SKIP -> FAIL).
4. **Kiểm thử hồi quy ứng dụng cục bộ:**
   - `crm_cskh.tests.test_marketing_crm_plan` (13 tests) -> Ran 13 tests, OK.

---

## 4. Trình tự phối hợp bàn giao & Kích hoạt (Khi T0 phê duyệt)

1. **Bước 1 (Bàn giao T1C):** T1B bàn giao SHA mới, diff và kết quả kiểm tra cục bộ cho T1C.
2. **Bước 2 (T1C thẩm định):** T1C xác nhận cả hai điểm (NT06 Scenario B 2 tài khoản riêng biệt & điều kiện upload artifact theo kết quả làm sạch) đạt trên đúng SHA mới.
3. **Bước 3 (T0 duyệt push theo thứ tự):**
   - Đẩy nhánh `codex/marketing-plan-20261129` tại `e37dbecae47b1ad2490ce6f99dea68495948f6d3` và đối chiếu ref trên origin:
     ```bash
     git push origin e37dbecae47b1ad2490ce6f99dea68495948f6d3:refs/heads/codex/marketing-plan-20261129
     ```
   - Sau đó đẩy nhánh CI tại SHA đã được T1C duyệt:
     ```bash
     git push -u origin t1b/nt06-nt20-nt21-ci-workflow
     ```
4. **Bước 4 (Hậu kiểm):** Gửi link lượt chạy GitHub Actions, kết quả từng job và artifact đã làm sạch cho T0 / T1C.
5. **Ràng buộc phạm vi ủy quyền:** Chỉ áp dụng cho hai nhánh nói trên và lượt CI cô lập. Tuyệt đối không force-push, merge main, ký phát hành hoặc triển khai Staging/VPS.
