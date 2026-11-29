# Hợp đồng API & Danh mục Trạng thái Chuẩn — Web CRM Marketing & Chăm sóc Người lao động

- **Phiên bản:** `1.0.0` (`2026-11-29`)
- **Đối tượng áp dụng:** `T1A` (Giao diện Web/UI `/cskh/*`), `T1B` (Nghiệp vụ, API & Migration `crm_cskh`), `T1C` (Kiểm định độc lập `NT01–NT22`)
- **Tài liệu gốc:** [`source-plan-20261128.txt`](source-plan-20261128.txt) & [`implementation-plan.md`](implementation-plan.md)
- **Nền tảng kỹ thuật:** Frappe Framework + Frappe CRM + `crm_cskh` trên MariaDB (múi giờ lưu trữ sự kiện chuẩn UTC / hệ thống hiển thị & ngày nghiệp vụ theo `Asia/Ho_Chi_Minh` `UTC+7`).

---

## 1. Quy ước Chung về Giao thức, Xác thực, Phân quyền & Lỗi

### 1.1. Giao thức RPC & CSRF
- Mọi endpoint gọi qua Frappe RPC: `/api/method/<dotted_method_path>`.
- `GET`: chỉ đọc, không thay đổi dữ liệu.
- `POST`: bắt buộc header `X-Frappe-CSRF-Token` hợp lệ của phiên đăng nhập; không bật `ignore_csrf`; cấm truyền các tham số giả mạo danh tính (`actor`, `owner`, `performed_by`, `verified_by`, `requested_by`) trong body/query — máy chủ luôn lấy `frappe.session.user`.
- Kết quả thành công nằm trong `{"message": <payload>}`.

### 1.2. Ma trận Vai trò & Phạm vi Dữ liệu (`RBAC`)

| Vai trò nghiệp vụ | Frappe Role | `scope` | Quyền thao tác chính | Quy tắc PII |
|---|---|---|---|---|
| **Quản trị hệ thống / Quản lý cấp cao** | `System Manager`, `CSKH CRM Admin` | `system` | Toàn quyền cấu hình, danh mục, nhập tổng, phân công/chuyển phụ trách, xử lý xung đột SĐT, duyệt nhận việc trễ, đính chính mốc/ngày làm có lý do, mở lại DNC có căn cứ mới, báo cáo & xuất Excel toàn hệ thống. Không xóa lịch sử nghiệp vụ. | Được xem/xuất PII theo nghiệp vụ. |
| **Quản lý Marketing / Trưởng nhóm CSKH** | `Sales Manager` (có nút `CRM Sales Hierarchy`) | `team` | Xem dữ liệu nhóm quản lý (`lft..rgt`); nhập danh sách nhóm; phân công/chia đều/chuyển phụ trách trong nhóm; xử lý xung đột SĐT thuộc phạm vi nhóm; duyệt xác nhận mốc muộn sau nghỉ & đính chính mốc/ngày làm có lý do; mở lại DNC có căn cứ mới; báo cáo & xuất Excel trong phạm vi nhóm. *(Nếu chưa gắn cây `CRM Sales Hierarchy`, hạ fail-closed về `self`).* | Chỉ xem/xuất PII hồ sơ đang thuộc phạm vi nhóm; hồ sơ đã chuyển sang nhóm khác bị ẩn PII (`pii_redacted_due_to_transfer=true`). |
| **Nhân viên CSKH** | `Sales User` | `self` | Nhập file/dòng nguồn tự khai thác (giao cho chính mình nếu không xung đột); xem & xử lý hồ sơ đang phụ trách; ghi nhận nhật ký liên hệ, đính chính ghi chú của chính mình có lý do, quản lý lịch hẹn phỏng vấn/nhận việc, xác nhận nhận việc thực tế & số ngày đi làm; xem thống kê cá nhân & xuất Excel phạm vi cá nhân khi chính sách cho phép (`allow_staff_self_export`). Không tự chiếm hồ sơ người khác, không tự chuyển phụ trách, không sửa kết quả lịch sử người khác. | Chỉ xem PII hồ sơ hiện do mình phụ trách (hoặc hồ sơ đóng của mình chưa chuyển sang người khác). Khi kiểm trùng SĐT người khác chỉ nhận trạng thái tối thiểu (`protected_other`), không lộ tên/chủ sở hữu. |
| **Ban Giám đốc (BOD)** | `CSKH BOD Viewer` | `all` | Chỉ đọc số liệu tổng hợp toàn công ty. Cấm mọi thao tác ghi và cấm xuất/truy vấn PII (`include_pii=1` trả `403 FORBIDDEN_SCOPE`). | `0 PII` tuyệt đối (`pii_redacted=true`). |

### 1.3. Chuẩn Mã lỗi (`HTTP Status` & `code`)
- `400 INVALID_REQUEST` / `UNSUPPORTED_FORMAT` / `INVALID_PHONE`: dữ liệu đầu vào hoặc định dạng file không hợp lệ.
- `403 FORBIDDEN` / `FORBIDDEN_SCOPE`: vượt quyền vai trò hoặc ngoài phạm vi hồ sơ/nhóm được giao.
- `404 NOT_FOUND`: chỉ trả cho `system` khi bản ghi không tồn tại (với `staff`/`team` ngoài phạm vi luôn trả `403` để chống dò sự tồn tại bản ghi).
- `409 CONFLICT` / `ALREADY_ASSIGNED` / `IDEMPOTENCY_CONFLICT` / `OWNERSHIP_CHANGED`: trùng đợt đang mở, xung đột phiên/chủ sở hữu, hoặc dùng lại `idempotency_key` khác payload.
- `410 EXPORT_EXPIRED`: tệp xuất Excel đã hết hạn tải.
- `413 FILE_TOO_LARGE` / `TOO_MANY_ROWS`: vượt ngưỡng dung lượng/số dòng cấu hình (mặc định `10 MB` / `10.000` dòng cho luồng Marketing).
- `422 NOTE_REQUIRED` / `OUTCOME_NOT_COMPATIBLE` / `DATA_RECONCILIATION_FAILED`: vi phạm ràng buộc nghiệp vụ (thiếu lý do đính chính, chọn mã kết quả cũ đã khóa, ngày bắt đầu ở tương lai, số ngày xác nhận vượt số ngày lịch, v.v.).

---

## 2. Danh mục Trạng thái & Mã Chuẩn (`GET crm_cskh.api.marketing_crm.get_status_catalog`)

`T1A` có thể gọi trực tiếp `GET /api/method/crm_cskh.api.marketing_crm.get_status_catalog` để lấy toàn bộ từ điển nhãn tiếng Việt dưới đây.

### 2.1. Nhóm Nguồn Tiếp nhận (`source_group` — §4.4)
Áp dụng cho cả `cskh_initial_source_group` (nguồn gốc cố định trên hồ sơ `CRM Lead`, **không bao giờ bị ghi đè khi nhập lại/tuyển lại**) và `cycle_source_group` (nguồn của từng đợt chăm sóc `CSKH Work Item`):
- `facebook_ads`: `"Facebook Ads"`
- `tiktok_ads`: `"TikTok Ads"`
- `ctv_referral`: `"CTV giới thiệu"` *(kèm `referrer` liên kết `CSKH Referrer`)*
- `resigned_recare`: `"Chăm sóc lại NLĐ đã nghỉ"`
- `self_sourced`: `"Nguồn tự khai thác"`
- `other`: `"Nguồn khác"`

### 2.2. Trạng thái Hệ thống & Tiến trình Đợt chăm sóc (`CSKH Work Item` — §4.2, §5.2)
1. **Trạng thái vận hành (`status`)**:
   - `queued`: `"Chưa phân công"` *(hàng đợi của Quản lý, `assigned_to = null`, vẫn giữ khóa `1 đợt đang mở / người`)*
   - `assigned`: `"Mới phân công"`
   - `in_progress`: `"Đang chăm sóc"`
   - `on_hold`: `"Đang chờ lịch hẹn / Tạm dừng có ngày xem lại"`
   - `closed`: `"Kết thúc đợt"`
   - `revoked`: `"Đã thu hồi"`
2. **Tiến trình nghiệp vụ của đợt (`worker_stage`)**:
   - `new_contact`: `"Mới tiếp nhận"`
   - `consulting`: `"Đang chăm sóc"`
   - `interview_scheduled`: `"Hẹn phỏng vấn"`
   - `interview_passed`: `"Đạt phỏng vấn"`
   - `joining_scheduled`: `"Hẹn nhận việc"`
   - `working_monitoring` *(tương thích ngược `working_care`)*: `"Đã nhận việc và đang theo dõi"`
   - `cycle_closed`: `"Kết thúc đợt"`
   - *(Chỉ đọc lịch sử cũ trước ngày áp dụng kế hoạch mới — bị khóa trên mọi đường ghi mới)*: `completed_7_days` (`legacy_7d_rule = 1`), `dropped_early`, `stopped`.

### 2.3. Danh mục Kết quả Liên hệ (`CSKH Outcome Code` — §5.3)
- **Nhóm chưa gặp / không liên hệ được (`is_connected = 0` — không tính là liên hệ thành công)**:
  - `no_answer`: `"Không nghe máy"` *(đếm số lần từ nhật ký, không tạo trạng thái phễu lần 1/2/3)*
  - `unreachable`: `"Tắt máy / Không liên lạc được"`
  - `busy`: `"Máy bận"`
  - `message_sent_no_reply`: `"Đã nhắn tin — Chưa phản hồi"`
  - `wrong_number`: `"Sai số / Không đúng người"`
- **Nhóm đã trao đổi (`is_connected = 1` — tính là liên hệ thành công, trừ `wrong_number`)**:
  - `connected_interested`: `"Đã trao đổi và quan tâm"`
  - `callback_requested`: `"Hẹn gọi lại"`
  - `working_elsewhere`: `"Đang làm nơi khác"`
  - `connected_not_interested`: `"Chưa có nhu cầu"`
  - `not_suitable`: `"Không phù hợp"`
  - `do_not_contact`: `"Yêu cầu ngừng liên hệ"` *(kích hoạt chặn DNC trên hồ sơ)*
  - `connected_needs_followup` / `other`: `"Đã trao đổi — Cần theo dõi thêm"` / `"Kết quả khác"`
- **Lưu ý quan trọng cho `T1A`**: Các mã `completed_7_days`, `onboarded_working`, `workday_checkin`, `dropped_before_7_days`, `interview_scheduled`, `interview_no_show`, `interview_failed_switch` đã bị khóa (`enabled = 0`) khỏi form nhật ký cuộc gọi để ngăn cộng lượt chăm sóc giả và ngăn tạo mốc không có căn cứ.

### 2.4. Loại Công việc Nhắc lịch (`CRM Task.cskh_task_type` — §5.4) & Hàng đợi (`queue_key` — §5.4, §7.4)
- **`cskh_task_type`**:
  - `callback`: `"Gọi lại chăm sóc"`
  - `interview_reminder`: `"Nhắc lịch phỏng vấn"`
  - `joining_reminder`: `"Nhắc lịch nhận việc"`
  - `post_join_d1`: `"Hỏi thăm sau nhận việc (+1 ngày)"`
  - `post_join_d3`: `"Hỏi thăm sau nhận việc (+3 ngày)"`
  - `post_join_d7`: `"Hỏi thăm sau nhận việc (+7 ngày)"`
  - `milestone_verify`: `"Xác minh mốc trên 7 ngày"`
- **Các hàng đợi chính (`queue_key` / `care_state`)**:
  - `unattempted`: `"Chưa liên hệ"` *(mặc định loại trừ hồ sơ DNC)*
  - `due_today` / `followup_due`: `"Cần gọi hôm nay"` *(loại trừ DNC)*
  - `overdue` / `followup_overdue`: `"Quá hạn"` *(loại trừ DNC)*
  - `interview_scheduled`: `"Hẹn phỏng vấn"` *(loại trừ DNC)*
  - `joining_scheduled`: `"Hẹn nhận việc"` *(loại trừ DNC)*
  - `post_join_monitoring`: `"Đang theo dõi sau nhận việc (chưa đến hạn mốc)"`
  - `milestone_verification_due`: `"Đến hạn xác minh trên 7 ngày (gồm cả nghỉ việc chưa đủ căn cứ)"`
  - `milestone_confirmed`: `"Đã xác nhận đạt trên 7 ngày"`
  - `resigned_before_milestone`: `"Đã xác nhận nghỉ trước mốc"`
  - `recare_eligible`: `"Đã nghỉ — Có thể chăm sóc lại"` *(loại trừ DNC & người đang có đợt mở)*
  - `unassigned_pool`: `"Hàng đợi chưa phân công"`
  - `do_not_contact`: `"Danh sách ngừng liên hệ (DNC)"`
- **Tham số sắp xếp hàng đợi (`sort`)**: `priority` *(mặc định: quá hạn sớm nhất -> đến hạn hôm nay sớm nhất -> chưa liên hệ cũ nhất -> mới giao)*, `next_due_asc`, `last_contact_desc`, `assigned_asc`, `assigned_desc`.

### 2.5. Lịch Phỏng vấn, Lịch Hẹn nhận việc, Nhận việc Thực tế, Xác nhận Ngày làm & Mốc `> 7` ngày (§5.5, §7)
- **Kết quả lịch phỏng vấn (`CSKH Interview Appointment.status`)**:
  - `pending` (`"Chờ phỏng vấn"`), `passed` (`"Đã phỏng vấn đạt"`), `failed` (`"Không đạt"`), `no_show` (`"Không đến"`), `canceled` (`"Đã hủy"`).
- **Kết quả lịch hẹn nhận việc (`CSKH Joining Appointment.status`)**:
  - `pending` (`"Chờ nhận việc"`), `joined` (`"Đã đến nhận việc"` — chỉ chuyển khi tạo `CSKH Placement` thực tế), `no_show` (`"Không đến"`), `canceled` (`"Đã hủy"`).
- **Tình trạng lần nhận việc thực tế (`CSKH Placement`)**:
  - `employment_status`: `working` (`"Đang làm"`), `resigned` (`"Đã nghỉ"`).
  - `closure_type`: `""` *(đang làm)*, `resigned_before_milestone` (`"Đã xác nhận nghỉ trước mốc"`), `resigned_after_milestone` (`"Nghỉ sau khi đạt mốc >7 ngày"`), `transferred_factory` (`"Chuyển nhà máy / đơn vị tiếp nhận"`), `resigned_unverified` (`"Nghỉ nhưng chưa đủ căn cứ kết luận mốc"`).
- **Nguồn xác nhận ngày đi làm (`CSKH Workday Confirmation.source_type`)**:
  - `worker_self_report` (`"Người lao động cung cấp"`), `coordinator_confirm` (`"Điều phối đơn vị xác nhận"`), `factory_attendance_list` (`"Đối chiếu danh sách điểm danh"`), `manager_audit` (`"Quản lý xác minh"`).
- **Trạng thái mốc trên 7 ngày (`CSKH Milestone Event.status`)**:
  - `effective` (`"Có hiệu lực — >= 8 ngày đi làm thực tế"`), `voided` (`"Đã hủy / Đính chính có lý do"`).

### 2.6. Kết quả Từng dòng Import (`CSKH Import Row.row_outcome`) & Hàng chờ Xung đột (`CSKH Phone Conflict.status`)
- **`row_outcome`** *(bắt buộc: `new_created + matched_existing + pending_conflict + error == total_data_rows`)*:
  - `new_created`: `"Tạo hồ sơ mới"`
  - `matched_existing`: `"Trùng / Đã khớp hồ sơ hiện có"` *(kèm `sub_status`: `duplicate_in_file`, `already_active_protected`, `matched_closed_not_reopened`, `matched_closed_recare_opened`)*
  - `pending_conflict`: `"Chờ xử lý xung đột SĐT khác danh tính"`
  - `error`: `"Dòng lỗi (SĐT/tên/cấu trúc)"`
- **`CSKH Phone Conflict.status`**:
  - `pending` (`"Chờ xử lý"`), `linked_existing` (`"Khớp vào hồ sơ sẵn có"`), `created_shared_phone_worker` (`"Tạo hồ sơ mới dùng chung SĐT (Quản lý duyệt)"`), `rejected` (`"Từ chối dòng nhập"`).

### 2.7. Bốn Nhóm Giữ chân Cohort Nhận việc (`N = A + B + C + D` — §9.4B)
- `A`: Đã có xác nhận đạt `> 7` ngày (`>= 8` ngày) có hiệu lực tính đến `as_of` *(kể cả sau đó đã nghỉ)*.
- `B`: Đã có xác nhận nghỉ trước khi đạt mốc `> 7` ngày (có đủ căn cứ kết luận không đạt mốc).
- `C`: Đang làm / đang theo dõi và chưa đến `expected_milestone_check_date` (`as_of_date < expected_milestone_check_date`).
- `D`: Đã đến/quá `expected_milestone_check_date` nhưng chưa xác minh, **hoặc** đã nghỉ nhưng chưa đủ căn cứ kết luận `A` hay `B` (`closure_type = "resigned_unverified"`).

---

## 3. Đặc tả Hợp đồng các Endpoint API (`crm_cskh.api.marketing_crm.*`)

### 3.1. Nhóm Danh mục & Tra cứu Hồ sơ
1. `GET crm_cskh.api.marketing_crm.get_status_catalog`
   - Trả về đầy đủ các bảng mã ở Mục 2 và cờ quyền hiện tại của người dùng (`role_profile`, `can_manage_team`, `can_import_company`, `can_resolve_conflict`, `can_adjust_milestone`, `can_export`).
2. `POST crm_cskh.api.marketing_crm.save_referrer` / `GET crm_cskh.api.marketing_crm.list_referrers`
   - Quản lý danh mục CTV (`CSKH Referrer`: `referrer_code`, `full_name`, `phone`, `status`, `team_scope`).
3. `POST crm_cskh.api.marketing_crm.save_receiving_unit` / `GET crm_cskh.api.marketing_crm.list_receiving_units`
   - Quản lý nhà máy/đơn vị tiếp nhận & KCN (`CSKH Receiving Unit`: `unit_code`, `unit_name`, `industrial_zone`, `requires_interview`, `milestone_check_offset_days`, `workday_rule_note`).
4. `GET crm_cskh.api.marketing_crm.get_worker_dossier`
   - **Input**: `lead` (hoặc `work_item`).
   - **Output**: Hồ sơ người lao động (`worker_code` bất biến, `lead_name`, SĐT chính & phụ `CSKH Worker Phone`, `initial_source_group`, `initial_source_detail`, `initial_referrer`, `do_not_contact`), đợt chăm sóc đang mở (nếu có), lịch sử toàn bộ các đợt trước (`cycles`), lịch phỏng vấn (`interviews`), lịch hẹn nhận việc (`joining_appointments`), các lần nhận việc thực tế (`placements`), lịch sử xác nhận ngày làm (`workday_confirmations`), mốc `>7` ngày (`milestones`), lịch sử phân công (`assignment_history`) và nhật ký thay đổi quan trọng (`audit_events`) theo đúng quyền PII.

### 3.2. Nhóm Nhập Excel/CSV (`.xlsx` / `.xls` / `.csv`), Xem trước, Đối soát & Xử lý Xung đột (Pillar 1 — `NT01–NT07`)
1. `POST crm_cskh.api.marketing_crm.upload_marketing_import_file`
   - Chấp nhận `.xlsx`, `.xls`, `.csv` (mặc định tối đa `10 MB`; lưu `File` private với `owner = Administrator`). Cho phép `CSKH CRM Admin`, `System Manager`, `Sales Manager` (nhập nhóm) và `Sales User` (nhập nguồn tự khai thác); từ chối `CSKH BOD Viewer` (`403`). *(Endpoint P1 cũ `crm_cskh.api.import_files.upload_import_file` giữ nguyên chỉ dành cho `CSKH CRM Admin` để bảo toàn ma trận kiểm thử P1).*
2. `GET crm_cskh.api.marketing_crm.inspect_import_file`
   - **Input**: `file_name`, tùy chọn `sheet_name`, `header_row` (`1..50`), `csv_delimiter`, `csv_encoding`.
   - **Output**:
     - `sheets`: danh sách sheet (`[{"name", "row_count_estimate"}]`).
     - `detected_encoding`, `detected_delimiter`, `encoding_confident` (`bool`), `delimiter_confident` (`bool`).
     - `suggested_header_row`, `columns` (`[{"col_index", "header_label", "sample_values"}]`), `suggested_mapping` (`phone`, `secondary_phone`, `full_name`, `last_name`, `first_name`, `source`, `referrer_code`, `birth_year`, `gender`, `current_area`, `target_factory`, `target_industrial_zone`, `note`), `ambiguous_columns`, `requires_user_mapping_confirmation` (`bool`).
3. `POST crm_cskh.api.marketing_crm.preview_marketing_import`
   - **Input**:
     - `file_name` (bắt buộc), `sheet_name` (tùy chọn), `header_row` (mặc định `1`), `csv_delimiter`, `csv_encoding`,
     - `mapping` (`dict` chỉ số cột hoặc tên cột; hỗ trợ ghép `last_name` + `first_name` và chọn `primary_phone` / `secondary_phone`),
     - `accept_missing_zero_suggestion` (`bool`, mặc định `false` — nếu `false`, SĐT 9 chữ số mất số `0` đầu được cảnh báo yêu cầu xác nhận),
     - `source_group` (`facebook_ads | tiktok_ads | ctv_referral | resigned_recare | self_sourced | other`), `campaign`, `referrer`,
     - `assignment_mode` (`unassigned_pool | self_sourced | explicit_user | round_robin`), `assignment_targets` (danh sách user cho `explicit_user` / `round_robin`),
     - `open_recare_for_resigned` (`bool`, mặc định `false` — **không tự mở đợt mới cho người đã nghỉ trừ khi chủ động chọn `true`**),
     - `idempotency_key` (tùy chọn).
   - **Output**:
     - `batch_id`, `status: "DRY_RUN"`,
     - `reconciliation`: `{ "total_data_rows", "new_created", "matched_existing", "pending_conflict", "error", "in_file_duplicate_rows", "missing_zero_warning_rows", "reconciled": true }` *(tổng 4 nhóm = `total_data_rows`)*,
     - `preview_rows` (200 dòng đầu gồm giá trị gốc, giá trị chuẩn hóa, phân loại, cảnh báo/mã lỗi).
4. `POST crm_cskh.api.marketing_crm.confirm_marketing_import`
   - **Input**: `batch_id`, `confirm_token` / `idempotency_key` *(gọi lặp hoặc retry sau lỗi mạng trả nguyên kết quả đã xử lý, không nhân đôi)*.
   - **Output**: `batch_id`, `status` (`COMPLETED` hoặc `PARTIAL_ERROR`), `reconciliation` (`new_created + matched_existing + pending_conflict + error == total_data_rows`), `assigned_work_items_count`, `queued_unassigned_count`, `conflicts_queued_count`.
5. `GET crm_cskh.api.marketing_crm.get_import_batch_detail` & `GET crm_cskh.api.marketing_crm.download_import_errors`
   - Trả chi tiết từng dòng `CSKH Import Row` (phân trang, lọc theo `row_outcome`) và xuất file dòng lỗi (`.xlsx` hoặc `.csv` UTF-8 BOM, giữ nguyên các cột gốc + cột mã lỗi/hướng dẫn sửa, đã khử công thức Excel).
6. `POST crm_cskh.api.marketing_crm.resume_import_batch` & `POST crm_cskh.api.marketing_crm.rollback_import_batch`
   - Tiếp tục an toàn các dòng chưa xử lý nếu lô dừng giữa chừng (`resume_import_batch`), hoặc hủy có kiểm soát các hồ sơ/đợt mới chưa phát sinh nhật ký/lịch hẹn/nhận việc của lô (`rollback_import_batch`, chỉ Quản lý/Admin, lưu `CSKH Audit Event`).
7. `GET crm_cskh.api.marketing_crm.list_phone_conflicts` & `POST crm_cskh.api.marketing_crm.resolve_phone_conflict`
   - Hàng chờ xử lý số trùng khác danh tính (`resolution_action`: `link_existing | create_shared_phone_worker | reject`, bắt buộc `reason` khi tạo hồ sơ dùng chung SĐT, chỉ Quản lý/Admin theo phạm vi).

### 3.3. Nhóm Đợt Chăm sóc, Nhật ký, Nhắc việc, Chuyển Phụ trách & DNC (Pillar 2 — `NT08–NT10`)
1. `GET crm_cskh.api.workflow.list_work_items` *(mở rộng tương thích ngược)* & `GET crm_cskh.api.marketing_crm.list_care_queue`
   - Hỗ trợ đầy đủ các `queue_key` / `care_state` ở Mục 2.4 và `sort` ở Mục 2.4; mặc định chặn toàn bộ hồ sơ `cskh_do_not_contact = 1` khỏi mọi hàng đợi gọi thông thường.
2. `POST crm_cskh.api.marketing_crm.record_contact_log`
   - **Input**: `work_item`, `channel` (`call | zalo | sms | direct`), `outcome_code`, `occurred_at` (thời điểm liên hệ thực tế), `note`, `next_followup_at` + `next_task_type` *(hoặc `pause_reason` + `pause_review_date` nếu tạm dừng)*, `request_id`.
   - **Hành vi**: Lưu cả `occurred_at` và `recorded_at`; tự đánh dấu `is_backdated = 1` nếu nhập bù trễ; từ chối các mã kết quả giai đoạn/mốc cũ (`completed_7_days`, ...); nếu `outcome_code = "do_not_contact"` thì bật DNC, hủy việc mở và đóng đợt.
3. `POST crm_cskh.api.marketing_crm.edit_contact_note`
   - **Input**: `attempt_id`, `new_note`, `reason`.
   - **Hành vi**: Ghi bản ghi đính chính có trước/sau (`CSKH Attempt Correction`), **không tăng `attempt_count`**. Cho phép tác giả tự đính chính ghi chú của chính mình (hoặc Quản lý/Admin đính chính trong phạmị vi).
4. `POST crm_cskh.api.marketing_crm.transfer_care_cycle`
   - **Input**: `work_item`, `to_user`, `reason`, `request_id`.
   - **Hành vi**: Chỉ Quản lý (trong nhóm) / Admin; lưu `CSKH Assignment History` + `CSKH Audit Event` (owner trước/sau); chuyển **toàn bộ `CRM Task` chưa hoàn thành** sang `to_user`; giữ nguyên bất biến tác giả nhật ký cũ (`performed_by`), kết quả phỏng vấn cũ (`result_owner`), người phụ trách lúc nhận việc (`owner_at_placement`) và người xác nhận mốc cũ (`credited_owner`).
5. `POST crm_cskh.api.marketing_crm.reopen_dnc_worker`
   - **Input**: `lead`, `reason`, `new_basis` *(căn cứ mới bắt buộc)*, `open_new_cycle` (`bool`), `campaign`, `assigned_to`.
   - **Hành vi**: Chỉ Quản lý / Admin; lưu `CSKH Audit Event` trước/sau và mở khóa DNC có kiểm soát.

### 3.4. Nhóm Phỏng vấn, Hẹn Nhận việc, Nhận việc Thực tế, Xác nhận Ngày làm & Mốc `>= 8` ngày (Pillar 3 — `NT11–NT15`)
1. **Phỏng vấn (`CSKH Interview Appointment`)**:
   - `POST crm_cskh.api.marketing_crm.schedule_interview`: tạo lịch phỏng vấn mới (`work_item`, `scheduled_at`, `receiving_unit` / `receiving_company`, `industrial_zone`, `location`, `idempotency_key`), tạo nhắc việc `interview_reminder` không trùng, **không cộng lượt liên hệ**.
   - `POST crm_cskh.api.marketing_crm.reschedule_interview`: dời ngày giờ cùng lịch (`appointment_id`, `new_scheduled_at`, `reason`) -> tăng `reschedule_count`, lưu lịch sử trước/sau, **không tạo thêm lịch phỏng vấn mới**.
   - `POST crm_cskh.api.marketing_crm.record_interview_outcome`: cập nhật `status` (`passed | failed | no_show | canceled`), `attended_at` (bắt buộc khi `passed`/`failed`, cấm khi `no_show`/`canceled`), `reason`.
2. **Lịch hẹn nhận việc (`CSKH Joining Appointment` — tách riêng với nhận việc thực tế)**:
   - `POST crm_cskh.api.marketing_crm.schedule_joining_appointment`: tạo lịch hẹn nhận việc (`work_item`, `expected_start_date`, `receiving_unit` / `receiving_company`, `industrial_zone`, `interview_appointment` hoặc `skip_interview_reason` bắt buộc nếu bỏ qua phỏng vấn, `idempotency_key`). **Không tính là đã nhận việc thực tế**.
   - `POST crm_cskh.api.marketing_crm.update_joining_appointment`: dời ngày cùng đơn vị (`action="reschedule"`, giữ cùng bản ghi + lịch sử), hủy/không đến (`action="cancel" | "no_show"`), hoặc chuyển hẹn sang đơn vị khác khi chưa có nhận việc thực tế (`action="switch_unit"`, hủy lịch cũ có lý do và tạo lịch hẹn mới trong cùng đợt).
3. **Nhận việc thực tế (`CSKH Placement` — tối đa 1 bản ghi / đợt chăm sóc)**:
   - `POST crm_cskh.api.marketing_crm.confirm_actual_placement`:
     - **Input**: `work_item`, `actual_start_date` *(bắt buộc `<= hôm nay`, từ chối ngày tương lai)*, `joining_appointment` (tùy chọn), `receiving_unit` / `receiving_company`, `industrial_zone`, `position_shift`, `worked_day_one` (`bool`, mặc định `false`), `day_one_source_type`, `day_one_basis_note`, `idempotency_key`.
     - **Hành vi**: Khóa `owner_at_placement = work_item.assigned_to` bất biến; chuyển `worker_stage = "working_monitoring"` (giữ đợt đang mở); sinh các nhắc việc gọi hỏi thăm `+1`, `+3`, `+7` ngày và nhắc `milestone_verify` theo cấu hình (chống trùng bằng `cskh_dedup_key`; **nhắc lịch không tự tăng số ngày đi làm**). Nếu `worked_day_one = true` kèm nguồn & căn cứ hợp lệ thì tạo bản ghi xác nhận `1` ngày, ngược lại `latest_confirmed_days = 0`.
4. **Xác nhận số ngày đi làm & Mốc `>= 8` ngày (`CSKH Workday Confirmation` & `CSKH Milestone Event`)**:
   - `POST crm_cskh.api.marketing_crm.record_workday_confirmation`:
     - **Input**: `placement`, `check_date` (`actual_start_date <= check_date <= hôm nay`), `confirmed_days` (số nguyên `0 <= confirmed_days <= (check_date - actual_start_date).days + 1`), `employment_status` (`working | resigned`), `source_type`, `basis_note` (bắt buộc), `correction_reason` *(bắt buộc nếu `confirmed_days < latest_confirmed_days`)*, `achieved_date` *(tùy chọn, ngày thực tế đạt ngày thứ 8 nếu biết chắc)*, `resigned_date` & `resignation_reason` & `conclusive_early_resignation` *(khi `employment_status = "resigned"`)*, `achieved_before_resignation_basis` *(bắt buộc kèm quyền Quản lý/Admin nếu ghi nhận mốc muộn sau khi đã nghỉ)*, `idempotency_key`.
     - **Quy tắc cứng**:
       - `confirmed_days == 7` (hoặc `< 8`): **KHÔNG tạo mốc `>7` ngày** (`milestone_created = false`, `has_effective_milestone = false`).
       - `confirmed_days >= 8` + đủ điều kiện xác nhận: tạo **đúng 1** `CSKH Milestone Event` `status = "effective"` cho lần nhận việc đó (các lần xác nhận `>= 8` tiếp theo chỉ cập nhật `latest_confirmed_days`, không sinh thêm mốc).
       - Hôm sau hệ thống **không bao giờ tự cộng ngày lịch** vào `latest_confirmed_days`.
5. **Nghỉ việc, Đính chính Mốc & Tuyển lại / Chuyển nhà máy**:
   - `POST crm_cskh.api.marketing_crm.record_resignation`: ghi ngày nghỉ (`actual_start_date <= resigned_date <= hôm nay`), lý do, `conclusive_early_resignation` (`bool`), dừng các nhắc việc sau nhận việc chưa hoàn thành, đóng đợt chăm sóc, đặt `recare_eligible_from`. **Nếu đã đạt mốc `>= 8` ngày trước đó thì giữ nguyên mốc hiệu lực (`resigned_after_milestone`, thuộc nhóm `A`)**.
   - `POST crm_cskh.api.marketing_crm.adjust_milestone`: chỉ Quản lý / Admin, bắt buộc `reason` (`action`: `void | reinstate | update_achieved_date`), lưu giá trị trước/sau vào `CSKH Audit Event` và tính lại báo cáo.
   - `POST crm_cskh.api.marketing_crm.open_new_care_cycle`: chủ động mở đợt chăm sóc lại (`reason_type = "resigned_recare"`) hoặc chuyển nhà máy (`reason_type = "factory_transfer"` — tự đóng lần nhận việc & đợt cũ với `closure_type = "transferred_factory"` rồi mở đợt mới liên kết `previous_work_item`; **số ngày đi làm tại đơn vị cũ không cộng sang lần nhận việc mới**).

### 3.5. Nhóm Báo cáo Tổng quan Từng CSKH, Cohort A/B/C/D, Danh sách Chi tiết & Xuất Excel (Pillar 4 — `NT16–NT19`)

Bộ tham số lọc dùng chung (`CommonFilterParams`) cho cả 4 endpoint dưới đây:
`date_from` (`YYYY-MM-DD`), `date_to` (`YYYY-MM-DD`), `as_of` (`ISO datetime` hoặc mặc định thời điểm hiện tại), `team`, `staff`, `cycle_source_group` *(mặc định lọc theo nguồn đợt)*, `initial_source_group` *(bộ lọc nguồn gốc ban đầu riêng)*, `campaign`, `referrer`, `receiving_unit`, `industrial_zone`.

1. `GET crm_cskh.api.marketing_crm.get_cskh_overview`
   - **Output**:
     - `filter_echo`, `actor_scope`, `as_of`,
     - `summary_cards`: từng chỉ số kèm `time_mode` (`"in_period"` | `"point_in_time"`), `unit`, `attribution_rule`, `drilldown_key` (gồm: `new_workers_in_period`, `cycles_opened_in_period`, `active_cycles_now`, `uncontacted_active_cycles_now`, `distinct_workers_contacted_in_period`, `contact_logs_in_period`, `connected_logs_in_period`, `distinct_connected_workers_in_period`, `tasks_due_in_period`, `tasks_overdue_now`, `on_time_task_completion_rate`, `interviews_created_in_period`, `interviews_scheduled_in_period`, `interviews_attended_passed_in_period`, `interviews_attended_failed_in_period`, `joining_appointments_in_period`, `new_placements_in_period`, `monitoring_milestone_now`, `verification_due_now`, `milestones_confirmed_in_period`, `active_working_gt7d_now`, `ever_gt7d_historical`),
     - `cycle_conversion`: `{ "total_cycles_opened", "cycles_reached_gt7d", "still_in_progress_cycles", "closed_without_gt7d_cycles", "conversion_rate": { "value": float|null, "numerator": int, "denominator": int, "status": "ok"|"insufficient_data", "display_vi": str } }` *(đơn vị: đợt chăm sóc)*,
     - `per_cskh_rows`: bảng chi tiết từng nhân viên CSKH theo đúng các cột mục 9.6 (hoạt động gắn `performed_by`, tồn việc gắn `current_owner`, nhận việc mới gắn `owner_at_placement`, đạt `>7` ngày trong kỳ gắn `credited_owner`),
     - `by_source_rows`, `funnel_steps`, `daily_activity_trend`.
2. `GET crm_cskh.api.marketing_crm.get_placement_cohort_report` *(báo cáo/tab riêng theo mục 9.4B & 9.6)*
   - **Quy tắc gắn nhân viên bất biến (`NT17`)**: lọc `staff` và chia dòng `per_cskh_cohort_rows` đồng nhất theo **`owner_at_placement`** cho cả `N` và `A, B, C, D` (chuyển CSKH sau khi nhận việc không làm lệch tử số/mẫu số cohort).
   - **Output**:
     - `cohort_totals`: `{ "N": int, "A": int, "B": int, "C": int, "D": int, "concluded_count": int, "reconciled": bool }` (`A + B + C + D == N`),
     - `rates`:
       - `concluded_coverage_rate`: `(A + B) / N`
       - `pass_rate_among_concluded`: `A / (A + B)` *(nhãn `"Tỷ lệ đạt trong nhóm đã có kết luận"`, luôn đi kèm `concluded_count` và `concluded_coverage_rate`)*
       - `full_cohort_retention_rate`: `A / N` với `"is_finalized": (N > 0 && C == 0 && D == 0)` *(khi `C > 0 || D > 0` trả `status = "provisional_unconcluded"`, không coi `C, D` là thất bại; khi mẫu số `== 0` trả `value = null, status = "insufficient_data", display_vi = "Chưa xác định"`, không bao giờ trả `0%`)*,
     - `per_cskh_cohort_rows`: từng CSKH với đủ `N, A, B, C, D` và các tỷ lệ tương ứng.
3. `GET crm_cskh.api.marketing_crm.get_marketing_drilldown`
   - **Input**: `CommonFilterParams` + `metric_key` *(mọi khóa từ `summary_cards`, `cycle_conversion:*`, hoặc `cohort:N | cohort:A | cohort:B | cohort:C | cohort:D | cohort:concluded`)* + `staff_row` (tùy chọn khi bấm từ dòng nhân viên) + `search`, `page`, `page_size`.
   - **Output**: Danh sách bản ghi cấu thành khớp `1:1` với con số trên thẻ/bảng (`total == metric_value`), đã áp dụng che PII sau chuyển chủ sở hữu trước khi lọc `search`.
4. `POST crm_cskh.api.marketing_crm.export_marketing_excel` & `GET crm_cskh.api.marketing_crm.download_marketing_export`
   - **Input (`export_marketing_excel`)**: `CommonFilterParams` + `export_target` (`overview_per_cskh | placement_cohort | drilldown`) + `metric_key` (khi `export_target = "drilldown"`).
   - **Hành vi**: Dùng chung chính xác bộ lọc, quyền và công thức với 3 API trên; sinh tệp `.xlsx` thật (`openpyxl`), trung hòa toàn bộ chuỗi có nguy cơ thành công thức Excel (`=`, `+`, `-`, `@`, `\t`, `\r`, `\n`, kể cả có khoảng trắng đầu dòng); ghi bản ghi nhật ký xuất bất biến vào `CSKH Export Job` (`requested_by`, `requested_at`, `filter_payload_json`, `row_count`, `export_format="xlsx"`) và trả `job_id` + `download_url` được kiểm quyền 3 bước.
