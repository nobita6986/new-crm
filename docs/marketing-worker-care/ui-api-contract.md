# Thống nhất Dữ liệu, Trạng thái & Hợp đồng API Giao diện CRM Marketing (`T1A` ↔ `T1B`)

Tài liệu này chốt cấu trúc dữ liệu, mã trạng thái tiến trình, quy tắc mốc **Trên 7 ngày (`>= 8` ngày thực tế)**, 13 chỉ số tổng quan từng nhân viên CSKH, 7 chiều lọc + drill-down danh sách cấu thành và các endpoint API kết nối với giao diện `/cskh`, `/cskh/my-customers`, `/cskh/work-item`, `/cskh/progress`.

---

## 1. Quy tắc Nghiệp vụ Cốt lõi trên Giao diện & API

1. **Định danh theo số điện thoại (`Phone Identity`):**
   - Mọi đầu vào (`0912 345 678`, `84912345678`, `+84912345678`) chuẩn hóa về E.164 (`+84912345678`) và hiển thị dạng quốc gia (`0912 345 678` / `0912345678`).
   - Một người lao động (`CRM Lead`) chỉ có tối đa **01 đợt chăm sóc đang mở (`CSKH Work Item` active + `CSKH Active Claim`)** tại một thời điểm, nhưng có thể có nhiều đợt chăm sóc lịch sử (`Cycle #1, #2...`).
   - Bảo toàn **Nguồn gốc ban đầu (`original_source`, `original_referrer`)** trên hồ sơ người lao động tách biệt với **Nguồn đợt chăm sóc hiện tại (`cycle_source` / `acquisition_channel`, `campaign`, `ctv_code` / `referrer`, `target_factory`)**.
2. **Tách biệt Lượt liên hệ với Sự kiện Tiến trình (`Attempt vs. Lifecycle Action`):**
   - Chỉ thao tác **Ghi lần liên hệ (`record_attempt` / `record_contact_attempt`)** với mã kết quả có `is_contact_attempt = 1` mới tăng `attempt_count` (`Lượt chăm sóc đã ghi nhận` — hiển thị rõ nhãn `Tự báo cáo` khi chưa đối soát tổng đài).
   - Chỉ kết quả liên hệ hai chiều (`is_connected = 1`) mới tăng `connected_attempt_count` (`Lượt kết nối`).
   - Các thao tác: sửa hồ sơ, đặt/dời lịch gọi lại, đặt/cập nhật lịch phỏng vấn, đặt lịch hẹn nhận việc, ghi nhận ngày bắt đầu đi làm thực tế, xác nhận số ngày đã đi làm, ghi nghỉ việc **không tự động tăng `attempt_count`**.
   - Dời lịch phỏng vấn trên cùng lịch phỏng vấn hiện mở cập nhật bản ghi hiện tại kèm lý do dời lịch, **không nhân đôi số lịch phỏng vấn**.
3. **Tách rõ Ngày dự kiến – Ngày thực tế – Số ngày đi làm đã xác nhận:**
   - **Ngày dự kiến (`Expected / Scheduled`):**
     - `interview_date` / `interview_scheduled_at`: Ngày giờ hẹn phỏng vấn.
     - `expected_join_date`: Ngày hẹn nhận việc dự kiến (chỉ tính vào chỉ số **Hẹn nhận việc**, tuyệt đối không tính vào **Nhận việc thực tế**).
     - `expected_milestone_check_date`: Ngày dự kiến đủ điều kiện kiểm tra mốc `> 7 ngày` (`actual_start_date + 8 ngày`).
   - **Ngày thực tế (`Actual`):**
     - `actual_interview_date` + `interview_status` (`pending` | `passed` | `failed` | `no_show` | `cancelled` | `skipped`): Phỏng vấn thực tế (chỉ tính khi `passed` hoặc `failed` / đã thực sự tham gia).
     - `actual_start_date` (`onboard_date`): Ngày bắt đầu đi làm thực tế (`<= today`; hệ thống chặn nhập ngày tương lai cho ngày bắt đầu thực tế). Ghi nhận cố định `owner_at_placement` tại thời điểm bắt đầu đi làm.
     - `leave_date`: Ngày nghỉ việc thực tế (`actual_start_date <= leave_date <= today`).
   - **Số ngày đi làm thực tế đã xác nhận (`Confirmed Workdays`):**
     - `confirmed_workdays` (`workdays_completed`): Số nguyên $\ge 0$, không vượt quá số ngày lịch kể từ `actual_start_date` đến `workday_check_date` (`(workday_check_date - actual_start_date).days + 1`).
     - Tách biệt hoàn toàn với `calendar_days_since_start` (`Số ngày theo lịch kể từ ngày bắt đầu` — chỉ dùng tham khảo nhận biết đến hạn xác minh).
     - Mỗi lần xác nhận lưu snapshot: `check_date`, `confirmed_workdays`, `working_status` (`working` | `left`), `confirmation_source` (`worker` | `coordinator` | `factory_hr` | `attendance_sheet` | `other`), `evidence_note`, `confirmed_by`, và `decrease_reason` (bắt buộc nếu giảm số ngày so với lần xác nhận trước).
4. **Quy tắc cứng Mốc "Trên 7 ngày" (`> 7 ngày` = `>= 8` ngày thực tế):**
   - Điều kiện đạt: **`confirmed_workdays >= 8` (`> 7` ngày đi làm thực tế)** có nguồn xác nhận (`confirmation_source`) và ghi chú căn cứ (`evidence_note`), trạng thái đang làm việc (`working`) hoặc đã nghỉ nhưng được Quản lý/Admin xác nhận đã làm `>= 8` ngày trước khi nghỉ kèm căn cứ.
   - **`confirmed_workdays == 7` KHÔNG ĐẠT mốc Trên 7 ngày** (`7 ngày = Chưa đạt mốc > 7 ngày, cần từ 8 ngày thực tế trở lên`).
   - Khi đã đạt mốc `> 7 ngày` (`over_7_days_achieved = 1`), nếu về sau người lao động nghỉ việc (`ghi nghỉ việc`), trạng thái làm việc chuyển sang `Đã nghỉ sau mốc > 7 ngày` nhưng **bảo toàn lịch sử & kết quả Đã đạt trên 7 ngày**.
   - Khi chuyển sang đơn vị tiếp nhận mới hoặc mở đợt chăm sóc lại, đợt mới bắt đầu lại từ `confirmed_workdays = 0`, **không cộng dồn** số ngày làm ở đợt/đơn vị cũ.

---

## 2. Tiến trình Đợt chăm sóc (`worker_stage` & Nhãn Tiếng Việt)

| Mã trạng thái (`worker_stage`) | Nhãn hiển thị chuẩn | Ý nghĩa nghiệp vụ |
|---|---|---|
| `new_contact` | Mới tiếp nhận | Đợt chăm sóc mới tạo/giao, chưa có lượt liên hệ hợp lệ |
| `consulting` | Đang chăm sóc | Đã liên hệ / đang tư vấn đơn vị tiếp nhận hoặc hẹn gọi lại |
| `interview_scheduled` | Hẹn phỏng vấn | Đã đặt lịch phỏng vấn dự kiến (`interview_status = pending`) |
| `interview_passed` | Đạt phỏng vấn | Đã tham gia phỏng vấn thực tế và đạt (hoặc tuyển thẳng có lý do `skipped`) |
| `joining_scheduled` | Hẹn nhận việc | Đã có ngày hẹn nhận việc dự kiến (`expected_join_date`), chờ đến nhận việc |
| `working_care` | Đã nhận việc - Đang theo dõi | Đã có ngày bắt đầu đi làm thực tế (`actual_start_date <= today`), đang theo dõi (< 8 ngày thực tế) |
| `completed_7_days` / `achieved_over_7_days` | Đã đạt trên 7 ngày (≥ 8 ngày) | Đã xác nhận `>= 8` ngày đi làm thực tế đủ căn cứ |
| `dropped_early` | Nghỉ trước mốc > 7 ngày | Đã nhận việc nhưng nghỉ khi số ngày thực tế `< 8` |
| `stopped` | Kết thúc đợt | Đóng đợt chăm sóc (từ chối, không đạt PV, không đến nhận việc, đổi đơn vị, DNC...) |

Phân nhóm theo dõi sau nhận việc (`Cohort A + B + C + D = N` trên tập hồ sơ có `actual_start_date` trong kỳ):
- **Nhóm A (`achieved_over_7_days`):** Đã xác nhận đạt `> 7 ngày` (`>= 8` ngày thực tế đủ căn cứ, kể cả về sau nghỉ việc).
- **Nhóm B (`left_before_over_7_days`):** Đã xác nhận nghỉ việc trước khi đạt mốc `> 7 ngày` (`< 8` ngày thực tế, đủ thông tin ngày nghỉ & lý do).
- **Nhóm C (`tracking_not_due`):** Đang làm việc (`< 8` ngày xác nhận) và chưa đến ngày dự kiến kiểm tra mốc (`today < expected_milestone_check_date`).
- **Nhóm D (`due_unverified`):** Đã đến hoặc quá ngày dự kiến kiểm tra mốc (`today >= expected_milestone_check_date`) nhưng chưa được xác nhận `>= 8` ngày hoặc nghỉ việc chưa đủ căn cứ kết luận.

---

## 3. Bảng 13 Chỉ số Tổng quan Chi tiết Từng Nhân viên CSKH (`per_staff`)

Mỗi chỉ số đều gắn nhãn rõ **`Hiện tại (Tồn)`** hoặc **`Trong kỳ (Phát sinh)`** và hỗ trợ bấm trực tiếp vào con số để mở **Danh sách cấu thành (`drilldown_records`)** giữ nguyên bộ lọc:

1. `active_cycles` — **Đợt đang phụ trách** (`Hiện tại / Tồn`)
2. `uncontacted_cycles` — **Chưa liên hệ** (`Hiện tại / Tồn`)
3. `distinct_workers_contacted` — **Số người đã liên hệ** (`Trong kỳ` — distinct `lead` có lần liên hệ thực hiện trong kỳ)
4. `recorded_attempts` — **Lượt chăm sóc đã ghi nhận** (`Trong kỳ` — tổng lượt liên hệ tự báo cáo/đã xác minh do nhân viên thực hiện trong kỳ)
5. `connected_attempts` — **Lượt kết nối** (`Trong kỳ` — tổng lượt liên hệ có `is_connected = 1` trong kỳ)
6. `due_overdue_tasks` — **Việc đến hạn / quá hạn** (`Hiện tại / Tồn` — gồm `due_today` + `overdue`)
7. `interviews_scheduled` — **Lịch phỏng vấn** (`Dự kiến / Trong kỳ`)
8. `interviews_actual` — **Phỏng vấn thực tế** (`Thực tế / Trong kỳ` — đã tham gia: đạt + không đạt)
9. `joining_scheduled` — **Hẹn nhận việc** (`Dự kiến / Trong kỳ` — không tính vào nhận việc thực tế)
10. `placements_actual` — **Nhận việc thực tế** (`Thực tế / Trong kỳ` — có `actual_start_date` trong kỳ, tính theo `owner_at_placement`)
11. `tracking_active` — **Đang theo dõi** (`Hiện tại / Tồn` — đang làm việc `< 8` ngày xác nhận, Nhóm C)
12. `due_unverified` — **Đến hạn chưa xác minh** (`Hiện tại / Tồn` — đã đến/quá hạn kiểm tra mốc `> 7 ngày` chưa xác minh xong, Nhóm D)
13. `achieved_over_7_days` — **Đã đạt trên 7 ngày (≥ 8 ngày)** (`Trong kỳ` & `Theo tập nhận việc Nhóm A` — chỉ đếm hồ sơ có `confirmed_workdays >= 8` đủ căn cứ).

---

## 4. Bộ lọc 7 chiều & Drill-down Danh sách Cấu thành

- **7 chiều lọc chuẩn:**
  1. `date_from`, `date_to` (`Thời gian` — hôm nay, 7 ngày, tháng này, tùy chọn từ ngày – đến ngày)
  2. `team` (`Nhóm / Tổ CSKH`)
  3. `staff` (`Nhân viên CSKH`)
  4. `source` + `source_mode` (`Nguồn`: lọc theo `cycle` = nguồn đợt chăm sóc hoặc `original` = nguồn gốc ban đầu của NLĐ)
  5. `campaign` (`Chiến dịch`)
  6. `referrer` (`CTV / Người giới thiệu`)
  7. `receiving_company` (`Đơn vị tiếp nhận / Nhà máy KCN`)
- **Bảo toàn bộ lọc (`Filter Persistence`):**
  - Lưu đồng bộ trên URL query string (`window.history.replaceState`) và `sessionStorage` (`cskh_marketing_filters_v1`).
  - Hỗ trợ xem và thao tác hồ sơ ngay trong **Ngăn trượt chi tiết (`Slide-over Drawer`)** hoặc mở `/cskh/work-item?id=...&return_to=...` rồi quay lại giữ nguyên 100% bộ lọc và danh sách drill-down.
