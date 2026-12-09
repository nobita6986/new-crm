# Hợp đồng API & Danh mục Trạng thái Chuẩn — Web CRM Marketing & Chăm sóc Người lao động

- **Phiên bản:** `1.2.0` (`2026-12-08` — Bổ sung danh mục & thao tác thêm **Nguồn khai thác thủ công** trên `CRM Lead Source`, **phân công theo nguồn / lô không phụ thuộc chiến dịch** (`explicit_user` & `round_robin`), gỡ bỏ yêu cầu/tự sinh chiến dịch mặc định, và lọc nguồn chi tiết/nhóm đồng nhất Dashboard–Cohort–Chi tiết–Excel)
- **Đối tượng áp dụng:** `T1A` (Giao diện Web/UI `/cskh/*`), `T1B` (Nghiệp vụ, API & Migration `crm_cskh`), `T1C` (Kiểm định độc lập `NT01–NT22` & `F-MKT-01..09`)
- **Tài liệu gốc:** [`source-plan-20261128.txt`](source-plan-20261128.txt) & [`implementation-plan.md`](implementation-plan.md)
- **Nền tảng kỹ thuật:** Frappe Framework + Frappe CRM + `crm_cskh` trên MariaDB (múi giờ lưu trữ sự kiện chuẩn UTC / hệ thống hiển thị & ngày nghiệp vụ theo `Asia/Ho_Chi_Minh` `UTC+7`).
- **Nguồn dữ liệu dùng chung duy nhất (`F-MKT-01`):** Toàn bộ UI `/cskh/*` và API `crm_cskh.api.marketing_crm.*` đọc/ghi trực tiếp trên các DocType quan hệ `v6` (`CSKH Worker Phone`, `CSKH Referrer`, `CSKH Receiving Unit`, `CSKH Work Item`, `CSKH Interview Appointment`, `CSKH Joining Appointment`, `CSKH Placement`, `CSKH Workday Confirmation`, `CSKH Milestone Event`, `CSKH Phone Conflict`, `CSKH Audit Event`, `CSKH Export Job`). Bảng phụ `tabCSKH Marketing Cycle Meta` đã **dừng hoàn toàn mọi lệnh tạo bảng/ghi mới**; dữ liệu đã có (nếu tồn tại) được đối soát & chuyển đổi an toàn, có thể chạy lại nhiều lần qua `crm_cskh.patches.v6_0.marketing_crm_lifecycle.reconcile_and_migrate_legacy_cycle_meta`.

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
| **Quản trị hệ thống / Quản trị CRM thuần (`F-MKT-03`)** | `System Manager` **hoặc** `CSKH CRM Admin` (không cần kèm `System Manager`, ví dụ `crm.admin@dev.local`) | `system` | Đồng bộ `100%` với `get_status_catalog`: toàn quyền danh mục (`can_manage_catalog` — gồm thêm nguồn khai thác thủ công `create_lead_source`), nhập dữ liệu công ty (`can_import_company`), phân công theo nguồn/lô toàn hệ thống (`can_assign_by_source`, `can_manage_team`), chuyển/thu hồi phụ trách, xử lý xung đột SĐT (`can_resolve_conflict`), đính chính mốc/ngày làm có lý do (`can_adjust_milestone`), mở lại DNC có căn cứ mới (`can_reopen_dnc`), báo cáo & xuất Excel toàn hệ thống (`can_export`). Không xóa lịch sử nghiệp vụ. | Được xem/xuất PII theo nghiệp vụ. |
| **Quản lý Marketing / Trưởng nhóm CSKH** | `Sales Manager` (có nút `CRM Sales Hierarchy`) | `team` | Xem & chọn nguồn khai thác từ `CRM Lead Source` (không được thêm/sửa danh mục nguồn: `can_manage_catalog=false`, gọi `create_lead_source` trả `403`); nhập danh sách nhóm (không cần truyền `campaign`); xem danh sách hồ sơ/lô thuộc phạm vi nhóm (`list_assignable_records`) và phân công chỉ định / chia đều theo nguồn trong cây `CRM Sales Hierarchy` (`can_assign_by_source=true`, `assign_by_source`, chặn chéo nhóm `403`); xử lý xung đột SĐT thuộc phạm vi nhóm; duyệt xác nhận mốc muộn sau nghỉ & đính chính mốc/ngày làm có lý do; mở lại DNC có căn cứ mới; báo cáo & xuất Excel trong phạm vi nhóm. *(Nếu tài khoản `Sales Manager` chưa gắn nút `CRM Sales Hierarchy`, cả `get_status_catalog` và backend đều hạ fail-closed về `self` và chặn `assign_by_source` với `403`).* | Chỉ xem/xuất PII hồ sơ hiện thuộc phạm vi nhóm; chặn truy cập chéo nhóm (`403`) và ẩn PII hồ sơ đã bàn giao sang nhóm khác (`pii_redacted_due_to_transfer=true`, chặn dò PII qua `search`). |
| **Nhân viên CSKH** | `Sales User` | `self` | Xem & chọn nguồn khai thác từ `CRM Lead Source` khi tiếp nhận/nhập nguồn tự khai thác hoặc mở đợt chăm sóc (không cần truyền `campaign`; bị chặn `403` khi gọi `create_lead_source`, `list_assignable_records`, `assign_by_source`); xem & xử lý hồ sơ đang phụ trách; ghi nhận nhật ký liên hệ, đính chính ghi chú của chính mình có lý do, quản lý lịch hẹn phỏng vấn/nhận việc, xác nhận nhận việc thực tế & số ngày đi làm; xem thống kê cá nhân & xuất Excel phạm vi cá nhân khi chính sách cho phép (`allow_staff_self_export`). Không tự chiếm hồ sơ người khác, không tự chuyển phụ trách, không sửa kết quả lịch sử người khác. | Chỉ xem PII hồ sơ hiện do mình phụ trách (hoặc hồ sơ đóng của mình chưa chuyển sang người khác). Khi kiểm trùng SĐT người khác chỉ nhận trạng thái tối thiểu (`protected_other`), không lộ tên/chủ sở hữu. |
| **Ban Giám đốc (BOD)** | `CSKH BOD Viewer` | `bod` / `all` | Chỉ đọc số liệu tổng hợp toàn công ty, danh mục nguồn khai thác an toàn (`list_lead_sources`, `get_status_catalog`) và lịch sử tổng hợp các đợt phân công theo nguồn (`list_source_assignment_runs`, ẩn toàn bộ email/PII). Cấm mọi thao tác ghi (`create_lead_source`, `assign_by_source`, import...) và cấm truy vấn danh sách hồ sơ phân công (`list_assignable_records` -> `403`) hay xuất/truy vấn PII (`include_pii=1` trả `403 FORBIDDEN_SCOPE`). | `0 PII` tuyệt đối (`allow_pii=false`, `pii_redacted=true`). Không kèm thông tin cá nhân của NLĐ, CTV hoặc email nhân viên. |

### 1.3. Chuẩn Mã lỗi (`HTTP Status` & `code`)
- `400 INVALID_REQUEST` / `UNSUPPORTED_FORMAT` / `INVALID_PHONE`: dữ liệu đầu vào hoặc định dạng file không hợp lệ.
- `403 FORBIDDEN` / `FORBIDDEN_SCOPE`: vượt quyền vai trò hoặc ngoài phạm vi hồ sơ/nhóm được giao.
- `404 NOT_FOUND`: chỉ trả cho `system` khi bản ghi không tồn tại (với `staff`/`team` ngoài phạm vi luôn trả `403` để chống dò sự tồn tại bản ghi).
- `409 CONFLICT` / `DUPLICATE` / `ALREADY_ASSIGNED` / `IDEMPOTENCY_CONFLICT` / `OWNERSHIP_CHANGED` / `RECARE_CONFIRMATION_REQUIRED`: trùng tên nguồn khai thác (kể cả khi gửi đồng thời), trùng đợt đang mở, xung đột phiên/chủ sở hữu, yêu cầu xác nhận chăm sóc lại, hoặc dùng lại `idempotency_key` khác payload.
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

### 3.1. Nhóm Danh mục Nguồn khai thác (`CRM Lead Source`), CTV, Đơn vị, Tra cứu SĐT & Hồ sơ Người lao động
1. `GET crm_cskh.api.marketing_crm.get_status_catalog`
   - Trả về đầy đủ các bảng mã ở Mục 2, danh sách nguồn khai thác chuẩn 0-PII `lead_sources` (đọc từ `CRM Lead Source`), `source_assignment_modes` (`["explicit_user", "round_robin"]`), và cờ quyền hiện tại của người dùng (`role_profile`, `permissions`: `can_manage_team`, `can_import_company`, `can_import_self_sourced`, `can_resolve_conflict`, `can_adjust_milestone`, `can_reopen_dnc`, `can_manage_catalog`, `can_assign_by_source`, `can_export`, `allow_pii`).
2. `GET crm_cskh.api.marketing_crm.list_lead_sources`
   - **Input**: tùy chọn `source_group` (`facebook_ads | tiktok_ads | ctv_referral | resigned_recare | self_sourced | other`), `search` (khớp có dấu/không dấu), `page` (mặc định `1`), `page_size` (mặc định `100`, tối đa `200`).
   - **Output**:
     - `role_profile`, `can_manage_catalog` (`bool`), `allow_pii` (`bool`), `pii_redacted` (`bool`), `source_groups` (6 nhóm báo cáo chuẩn §4.4),
     - `items`: danh sách đối tượng 0-PII `[{"name", "source_name", "label", "source_group", "source_group_label_vi", "is_default_group_source"}]`,
     - `total`, `page`, `page_size`, `has_more`.
   - **RBAC & 0-PII**: mở cho `System Manager`, `CSKH CRM Admin`, `Sales Manager`, `Sales User` và `CSKH BOD Viewer` (`BOD` chỉ nhận dữ liệu danh mục an toàn, 0 PII NLĐ/CTV/nhân viên).
3. `POST crm_cskh.api.marketing_crm.create_lead_source`
   - **Input**: `source_name` (**bắt buộc**, tối đa `140` ký tự, tự chuẩn hóa Unicode NFC, loại bỏ HTML/ký tự điều khiển và gộp khoảng trắng thừa), tùy chọn `source_group` (gắn tên nguồn chi tiết vào 1 trong 6 nhóm báo cáo chuẩn §4.4; nếu bỏ trống hệ thống tự suy luận chuẩn tiếng Việt hoặc `other`).
   - **Chống trùng đồng thời & lưu bền vững**: kiểm tra chuẩn hóa không phân biệt hoa/thường và khoảng trắng qua trường khóa duy nhất `CRM Lead Source.cskh_normalized_name_key` (`UNIQUE INDEX cskh_lead_source_norm_key_uq`) + savepoint DB -> trả `409 Conflict` (`code="DUPLICATE"`, kèm `existing_source_name`, `existing_source_group`) kể cả khi gửi đồng thời; ghi `CSKH Audit Event` (`lead_source_created`).
   - **RBAC máy chủ**: kiểm soát cứng bằng `can_manage_catalog` (`System Manager` hoặc `CSKH CRM Admin`), đồng thời chặn ghi trực tiếp qua Frappe Desk/REST cho mọi vai trò khác (`403 Forbidden`).
   - **Output**: `{"created": true, "item": {...}, "name", "source_name", "label", "source_group", "source_group_label_vi", "is_default_group_source"}`.
4. `POST crm_cskh.api.marketing_crm.save_referrer` / `GET crm_cskh.api.marketing_crm.list_referrers`
   - Quản lý danh mục CTV (`CSKH Referrer`: `referrer_code`, `full_name`, `phone`, `status`, `team_scope`); `list_referrers` phân trang tại máy chủ (`page`, `page_size`, trả `items`, `total`, `has_more`, che `0 PII` với `BOD`).
5. `POST crm_cskh.api.marketing_crm.save_receiving_unit` / `GET crm_cskh.api.marketing_crm.list_receiving_units`
   - Quản lý nhà máy/đơn vị tiếp nhận & KCN (`CSKH Receiving Unit`); `list_receiving_units` phân trang tại máy chủ (`page`, `page_size`, trả `items`, `total`, `has_more`).
6. `GET crm_cskh.api.marketing_crm.get_worker_dossier` & `GET crm_cskh.api.marketing_crm.worker_profile`
   - **Input**: `lead`, `work_item` (hoặc `phone` cho `worker_profile`).
   - **Output**: Hồ sơ người lao động (`worker_code` bất biến, `lead_name`, SĐT chính & phụ `CSKH Worker Phone`, `initial_source_group`, `initial_source_detail`, `initial_referrer`, `do_not_contact`), đợt chăm sóc đang mở, lịch sử toàn bộ các đợt trước (`cycles` / `cycle_history`), lịch phỏng vấn (`interviews`), lịch hẹn nhận việc (`joining_appointments`), nhận việc thực tế (`placements`), lịch sử xác nhận ngày làm (`workday_confirmations`), mốc `>7` ngày (`milestones`), lịch sử phân công (`assignment_history` / `transfer_history`), bảng tách ngày dự kiến/thực tế/số ngày công xác nhận (`dates_summary`) và `audit_events` theo đúng quyền PII (kiểm quyền bằng `v6_permissions.is_worker_lead_readable`, không bao giờ lỗi `500` trên chuỗi ID hoặc điều kiện SQL bảng con).
7. `GET crm_cskh.api.marketing_crm.lookup_phone` & `POST crm_cskh.api.worker_intake.add_worker` / `bulk_add_workers`
   - Kiểm trùng và tra cứu SĐT theo chuẩn di động VN (`0912345678`, `0912 345 678`, `84...`, `+84...`); trả `available`, `owned_by_me`, `active_in_scope`, `reusable`, `do_not_contact`, hoặc `protected_other` (`0 PII` khi hồ sơ đang thuộc người ngoài phạm vi hoặc đã bàn giao sang nhóm khác).
   - `add_worker` / `bulk_add_workers` nhận thêm `source_group`, `source_detail` / `lead_source` (tái sử dụng `CRM Lead Source` mà không tự tạo bản ghi nguồn cho non-admin) và chạy độc lập **không cần truyền `campaign`** (`campaign=null`, không tự tạo chiến dịch mặc định `NGUON-TU-KHAI-THAC`).
8. `POST crm_cskh.api.marketing_crm.lifecycle_action`
   - Điểm điều phối thống nhất cho UI `/cskh/*` (`update_cycle_info`, `schedule_callback`, `schedule_interview`, `record_interview_result`, `schedule_joining`, `record_actual_start`, `confirm_workdays`, `record_resignation`, `adjust_milestone`, `reopen_new_cycle`, `switch_factory_new_cycle`), hỗ trợ `source_group`, `source_detail`, `lead_source`, `cycle_source` và `campaign` tùy chọn (`null` không tự sinh chiến dịch `CHAM-SOC-LAI-*`), ghi trực tiếp vào các DocType `v6` chuẩn mà **không cộng lượt liên hệ giả** và **không phát sinh bản ghi vào `tabCSKH Marketing Cycle Meta`**.
9. `GET crm_cskh.api.marketing_crm.inspect_legacy_cycle_meta`
   - Chỉ dành cho `System Manager` / `CSKH CRM Admin`: chạy đối soát chỉ đọc (`dry_run=True`) trên bảng lịch sử `tabCSKH Marketing Cycle Meta` (nếu có), trả số bản ghi `LEAD:*`, số chu kỳ, số bản ghi mốc 7 ngày lịch sử (`legacy_7d_preserved`) và số sự kiện mốc `>= 8` ngày.

### 3.2. Nhóm Nhập Excel/CSV (`.xlsx` / `.xls` / `.csv`), Xem trước, Đối soát & Xử lý Xung đột (Pillar 1 — `NT01–NT07`, `F-MKT-04`)
1. `POST crm_cskh.api.marketing_crm.upload_marketing_import_file`
   - Chấp nhận `.xlsx`, `.xls`, `.csv` (mặc định tối đa `10 MB`; lưu `File` private với `owner = Administrator`). Cho phép `CSKH CRM Admin`, `System Manager`, `Sales Manager` (nhập nhóm) và `Sales User` (nhập nguồn tự khai thác); từ chối `CSKH BOD Viewer` (`403`). *(Endpoint P1 cũ `crm_cskh.api.import_files.upload_import_file` giữ nguyên chỉ dành cho `CSKH CRM Admin` để bảo toàn ma trận kiểm thử P1).*
2. `GET crm_cskh.api.marketing_crm.inspect_import_file`
   - **Input**: `file_name`, tùy chọn `sheet_name`, `header_row` (`0..50` — `0` nghĩa là tệp **không có dòng tiêu đề**; nếu bỏ trống hệ thống tự nhận diện tệp không tiêu đề khi dòng 1 chứa SĐT/dữ liệu thực tế), `has_header` (`bool`, tùy chọn), `csv_delimiter`, `csv_encoding`.
   - **Output**:
     - `sheets`: danh sách sheet (`[{"name", "row_count_estimate"}]`).
     - `detected_encoding`, `detected_delimiter`, `encoding_confident` (`bool`), `delimiter_confident` (`bool`).
     - `has_header` (`bool`), `suggested_header_row` (`0` khi không có dòng tiêu đề, bảo toàn dòng 1 làm dữ liệu!), `columns` (`[{"col_index", "column_letter", "position_label", "header_label", "raw_header_cell", "looks_like_id_column", "id_header_hint", "id_value_ratio", "sample_values"}]`), `suggested_mapping`, `ambiguous_columns`, `id_confusion_columns`, `id_confusion_warning`, `warnings` (danh sách cảnh báo có cấu trúc gồm mã `ID_COLUMN_CONFUSION_RISK`, `AMBIGUOUS_PHONE_COLUMNS`, `HEADERLESS_FILE_DETECTED`), `requires_user_mapping_confirmation` (`bool`).
3. `POST crm_cskh.api.marketing_crm.preview_marketing_import`
   - **Input**:
     - `file_name` (bắt buộc), `sheet_name` (tùy chọn), `header_row` (`0..50` hoặc bỏ trống để tự nhận diện tệp không tiêu đề), `has_header` (`bool`, tùy chọn), `csv_delimiter`, `csv_encoding`,
     - `mapping` (`dict` ánh xạ trường -> vị trí cột hoặc tên cột: hỗ trợ chỉ số `0`-based `0, 1, "0"`, khóa vị trí `"col_0"`, nhãn 1-based `"Cột 1"`, `"Column 1"`, `"#1"`, chữ cái cột Excel `"A".."AA"`, hoặc `{"col_index": 0}`; hỗ trợ ghép `last_name` + `first_name` và chọn `phone` + `secondary_phone`),
     - `accept_missing_zero_suggestion` (`bool`, mặc định `false` — nếu `false`, SĐT 9 chữ số mất số `0` đầu được cảnh báo yêu cầu xác nhận),
     - `source_group` (`facebook_ads | tiktok_ads | ctv_referral | resigned_recare | self_sourced | other`), `source_detail` / `lead_source` (tùy chọn — tên nguồn chi tiết từ `CRM Lead Source`), `campaign` (**tùy chọn** — được phép bỏ trống/`null` ở cả xem trước và xác nhận, **không tự tạo chiến dịch mặc định**; nếu truyền thì vẫn kiểm quy tắc `Active` và `target_workdays >= 8`), `referrer`,
     - `assignment_mode` (`unassigned_pool | self_sourced | explicit_user | round_robin`), `assignment_targets` (danh sách user cho `explicit_user` / `round_robin`),
     - `open_recare_for_resigned` (`bool`, mặc định `false` — **không tự mở đợt mới cho người đã nghỉ trừ khi chủ động chọn `true`**),
     - `idempotency_key` (tùy chọn).
   - **Output**:
     - `batch_id`, `status: "DRY_RUN"`, `has_header`, `header_row`, `warnings` (gồm `ID_COLUMN_CONFUSION_RISK` và `SELECTED_PHONE_COLUMN_IS_ID_SUSPECT` nếu cột chọn làm SĐT nghi là CCCD 12 số / CMND 9 số / mã định danh), `id_confusion_columns`, `id_confusion_warning`,
     - `reconciliation`: `{ "total_data_rows", "new_created", "matched_existing", "pending_conflict", "error", "in_file_duplicate_rows", "missing_zero_warning_rows", "reconciled": true }` *(tổng 4 nhóm = `total_data_rows`, không mất dòng 1 với CSV/Excel không tiêu đề)*,
     - `preview_rows` (200 dòng đầu gồm giá trị gốc, giá trị chuẩn hóa, phân loại, cảnh báo/mã lỗi).
4. `POST crm_cskh.api.marketing_crm.confirm_marketing_import` & `GET crm_cskh.api.marketing_crm.list_import_batches`
   - **Input (`confirm_marketing_import`)**: `batch_id`, `confirm_token` / `idempotency_key` *(gọi lặp hoặc retry sau lỗi mạng trả nguyên kết quả đã xử lý, không nhân đôi)*.
   - **Output**: `batch_id`, `status` (`COMPLETED` hoặc `PARTIAL_ERROR`), `reconciliation` (`new_created + matched_existing + pending_conflict + error == total_data_rows`), `assigned_work_items_count`, `queued_unassigned_count`, `conflicts_queued_count`. `list_import_batches` phân trang lịch sử lô nhập theo phạm vi quyền.
5. `GET crm_cskh.api.marketing_crm.get_import_batch_detail` & `GET crm_cskh.api.marketing_crm.download_import_errors`
   - Trả chi tiết từng dòng `CSKH Import Row` (phân trang SQL `LIMIT/OFFSET`, lọc theo `row_outcome`) và xuất file dòng lỗi (`.xlsx` hoặc `.csv` UTF-8 BOM đọc theo lô keyset 500 dòng, giữ nguyên các cột gốc + cột mã lỗi/hướng dẫn sửa, đã khử công thức Excel).
6. `POST crm_cskh.api.marketing_crm.resume_import_batch` & `POST crm_cskh.api.marketing_crm.rollback_import_batch`
   - Tiếp tục an toàn các dòng chưa xử lý nếu lô dừng giữa chừng (`resume_import_batch`), hoặc hủy có kiểm soát các hồ sơ/đợt mới chưa phát sinh nhật ký/lịch hẹn/nhận việc của lô (`rollback_import_batch`, chỉ Quản lý/Admin, lưu `CSKH Audit Event`).
7. `GET crm_cskh.api.marketing_crm.list_phone_conflicts` & `POST crm_cskh.api.marketing_crm.resolve_phone_conflict`
   - Hàng chờ xử lý số trùng khác danh tính (`resolution_action`: `link_existing | create_shared_phone_worker | reject`, bắt buộc `reason` khi tạo hồ sơ dùng chung SĐT, chỉ Quản lý/Admin theo phạm vi).

### 3.3. Nhóm Đợt Chăm sóc, Phân công theo Nguồn/Lô, Nhật ký, Nhắc việc, Chuyển Phụ trách & DNC (Pillar 2 — `NT08–NT10`)
1. `GET crm_cskh.api.workflow.list_work_items` *(mở rộng tương thích ngược)* & `GET crm_cskh.api.marketing_crm.list_care_queue`
   - Hỗ trợ đầy đủ các `queue_key` / `care_state` ở Mục 2.4 (`unassigned_pool` khớp `status = 'queued'`), `sort` ở Mục 2.4, và lọc nguồn (`source`, `source_group`, `source_detail`, `source_mode = "cycle" | "original"`); trả kèm `cycle_source_group`, `cycle_source_detail`, `initial_source_group`, `initial_source_detail`; mặc định chặn toàn bộ hồ sơ `cskh_do_not_contact = 1` khỏi mọi hàng đợi gọi thông thường.
2. `GET crm_cskh.api.marketing_crm.list_assignable_records` *(Phân công theo Nguồn — không yêu cầu `campaign`)*
   - **Quy tắc lọc nhóm nguồn / nguồn chi tiết thống nhất (`M3-01`)**: Dùng chung bộ phân loại `lead_sources.parse_unified_source_filter` và hàm truy vấn `_collect_assignable_candidates` với `assign_by_source`. Mã nhóm chuẩn (`facebook_ads`, ..., `other`) và nhãn nhóm mặc định (`"Facebook Ads"`, `"Quảng cáo Facebook"`, `"Nguồn khác"`, ...) luôn giải ra `source_group = <group_code>, source_detail = None` (kể cả khi caller cũ truyền kèm `source_detail` trùng nhãn nhóm mặc định), nên toàn bộ hồ sơ gắn tên nguồn chi tiết thuộc nhóm đó (vd. `"Fanpage Bắc Ninh"`) đều khớp đồng nhất giữa xem danh sách và giao việc; tên nguồn thủ công chi tiết lọc đúng nguồn chi tiết đó.
   - **Input**: `source` (nhóm hoặc tên nguồn chi tiết), `source_mode` (`"cycle"` mặc định | `"original"`), `source_group`, `source_detail`, `import_batch`, `campaign` (tùy chọn), `record_type` (`"queued"` mặc định | `"idle_leads"` | `"assigned"` | `"all_unassigned"`), `search`, `page`, `page_size` (tối đa `200`).
   - **RBAC**: `System Manager` / `CSKH CRM Admin` thấy toàn công ty; `Sales Manager` có nút `CRM Sales Hierarchy` chỉ thấy lô nhập/hàng đợi/hồ sơ thuộc phạm vi cây nhóm của mình (cô lập tuyệt đối chéo nhóm); từ chối `403` với `Sales User`, `Sales Manager` chưa gắn cây, và `BOD`.
   - **Output**: `role_profile`, `team_scope`, `record_type`, `filters`, `items` (`work_item`, `lead`, `worker_code`, `display_name`, `national_phone`, `campaign`, `import_batch`, `status`, `assigned_to`, `cycle_source_group`, `cycle_source_detail`, `initial_source_group`, `initial_source_detail`), `total`, `page`, `page_size`, `has_more`, `source_summary` (đếm theo nhóm + tên nguồn chi tiết), `eligible_targets` (danh sách `Sales User` đang hoạt động trong phạm vi quyền).
3. `POST crm_cskh.api.marketing_crm.assign_by_source` *(Giao chỉ định hoặc Chia đều theo Nguồn / Lô / Hồ sơ chọn tay)*
   - **Input**:
     - `assignment_mode` (**bắt buộc**): `"explicit_user"` (đúng 1 nhân viên qua `target_user` hoặc `assignment_targets`) | `"round_robin"` (chia đều xoay vòng qua `assignment_targets` — 1..N `Sales User` đang hoạt động trong phạm vi quyền).
     - **Tiêu chí chọn** (bắt buộc ít nhất 1): `work_items` (mảng ID `CSKH Work Item`), `leads` (mảng ID `CRM Lead`), `import_batch`, `source` / `source_group` / `source_detail` (+ `source_mode`), hoặc `campaign` (tùy chọn — **chạy độc lập khi bỏ trống `campaign`**).
     - Tùy chọn: `record_type` (`queued` mặc định, tự chuyển `all_unassigned` khi truyền `leads`), `cycle_source` / `source_group` / `cycle_source_detail` (khi mở đợt mới cho `idle_leads`), `open_recare_for_resigned` (`bool`, mặc định `false`), `reason`, `max_records` (mặc định & tối đa `500`), `dry_run` (`bool` — xem trước phân bổ xác định không ghi DB), `idempotency_key` (phát lại an toàn; trùng key khác payload trả `409 IDEMPOTENCY_CONFLICT`).
   - **Bảo toàn dữ liệu & dấu vết**: không ghi đè nguồn gốc cố định của NLĐ (`CRM Lead.cskh_initial_source_group`/`detail`/`source`); bảo toàn dữ liệu chiến dịch lịch sử (nếu hồ sơ thuộc chiến dịch thì vẫn kiểm `Closed` / `target_workdays >= 8` / `team_scope`); chống giao trùng bằng kiểm tra `status = 'queued'` + `CSKH Active Claim` + khóa hàng `FOR UPDATE` + kiểm phạm vi cây nhóm (`403` với ID ngoài nhóm); mỗi lần chạy ghi `CSKH Distribution Run` (`campaign = null` khi chạy không chiến dịch, kèm `source_group`, `source_detail`, `import_batch`, `assignment_mode`, `requested_by`, `team_scope`), `CSKH Assignment History`, `CSKH Audit Event`, `CSKH Active Claim`, `CRM Lead.lead_owner`, `ToDo` và `DocShare` trong savepoint từng hồ sơ.
   - **Output**: `dry_run`, `run_id`, `status` (`planned | completed | completed_with_errors`), `idempotent_replay`, `assignment_mode`, `total_matched`, `assigned_count`, `reassigned_count`, `skipped_count`, `per_user_counts`, `planned_items` (khi `dry_run=true`) hoặc `assigned_items` / `reassigned_items` / `skipped_items`.
4. `GET crm_cskh.api.marketing_crm.list_source_assignment_runs`, `GET crm_cskh.api.run_history.runs` & `GET crm_cskh.api.distribution.get_run` (`M4-01`)
   - Lịch sử các đợt phân công theo nguồn và phân bổ lịch sử:
     - `Admin`: xem toàn hệ thống.
     - `Sales Manager` có cây nhóm: thấy **cả lượt phân công không chiến dịch (`campaign IS NULL`) của nhóm mình** lẫn lượt thuộc chiến dịch trong phạm vi (cô lập hoàn toàn chéo nhóm; `assigned` / `per_user_counts` chỉ giữ nhân viên thuộc nhóm).
     - Tương thích 2 chiều số liệu: đọc đúng `total_matched`, `assigned_count`, `reassigned_count`, `skipped_count`, `per_user_counts`, `skipped_items` cho lượt mới đồng thời giữ nguyên tương thích `eligible_count`, `created`, `errors`, `assigned`, `skipped`, `simulated`, `targets` cho lượt chiến dịch cũ.
     - `BOD` (`allow_pii=false`, `pii_redacted=true`): chỉ nhận tổng hợp ẩn danh; **ẩn toàn bộ mã định danh (`run_id`, `lead`, `work_item`, `idempotency_key`, `selection_fingerprint`, `import_batch`, `campaign`) và email người phụ trách/người tạo (`requested_by`, `per_user_counts`, `assigned`, `active_owned`, `preview.targets`, `preview.simulated`, `preview.excluded_assignees`)** trên cả API mới lẫn API lịch sử cũ (`run_history.runs`, `distribution.get_run`). `Sales User` bị chặn `403`.
5. `POST crm_cskh.api.marketing_crm.record_contact_log`
   - **Input**: `work_item`, `channel` (`call | zalo | sms | direct`), `outcome_code`, `occurred_at` (thời điểm liên hệ thực tế), `note`, `next_followup_at` + `next_task_type` *(hoặc `pause_reason` + `pause_review_date` nếu tạm dừng)*, `request_id`.
   - **Hành vi**: Lưu cả `occurred_at` và `recorded_at`; tự đánh dấu `is_backdated = 1` nếu nhập bù trễ; từ chối các mã kết quả giai đoạn/mốc cũ (`completed_7_days`, ...); nếu `outcome_code = "do_not_contact"` thì bật DNC, hủy việc mở và đóng đợt.
6. `POST crm_cskh.api.marketing_crm.edit_contact_note`
   - **Input**: `attempt_id`, `new_note`, `reason`.
   - **Hành vi**: Ghi bản ghi đính chính có trước/sau (`CSKH Attempt Correction`), **không tăng `attempt_count`**. Cho phép tác giả tự đính chính ghi chú của chính mình (hoặc Quản lý/Admin đính chính trong phạm vị).
7. `POST crm_cskh.api.marketing_crm.transfer_care_cycle`
   - **Input**: `work_item`, `to_user`, `reason`, `request_id`.
   - **Hành vi**: Chỉ Quản lý (trong nhóm, đối với đợt đang giao) / Admin (toàn hệ thống kể cả `queued`); lưu `CSKH Assignment History` + `CSKH Audit Event` (owner trước/sau); chuyển **toàn bộ `CRM Task` chưa hoàn thành** sang `to_user`; giữ nguyên bất biến tác giả nhật ký cũ (`performed_by`), kết quả phỏng vấn cũ (`result_owner`), người phụ trách lúc nhận việc (`owner_at_placement`) và người xác nhận mốc cũ (`credited_owner`).
8. `POST crm_cskh.api.marketing_crm.reopen_dnc_worker`
   - **Input**: `lead`, `reason`, `new_basis` *(căn cứ mới bắt buộc)*, `open_new_cycle` (`bool`), `campaign` (tùy chọn), `source_group`, `source_detail` / `lead_source`, `assigned_to`.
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
   - `POST crm_cskh.api.marketing_crm.open_new_care_cycle` & `POST crm_cskh.api.marketing_crm.lifecycle_action` (`action_type = "reopen_new_cycle" | "switch_factory_new_cycle"`, `F-MKT-07`):
     - Chủ động mở đợt chăm sóc lại (`reason_type = "resigned_recare"`) hoặc đổi đơn vị tiếp nhận (`reason_type = "factory_transfer"` — tự đóng lần nhận việc đang làm với `closure_type = "transferred_factory"`, giữ nguyên `closure_type` lịch sử nếu đã ghi nghỉ việc trước đó, đóng đợt cũ và mở đợt mới liên kết `previous_work_item`).
     - Nhận `cycle_source` / `source_detail` + `source_group` trên cả `/cskh/work-item` và `/cskh/my-customers`: lưu nguyên văn nhãn nguồn đợt mới vào `acquisition_channel` (`cycle_source`) và chuẩn hóa nhóm nguồn đợt mới qua `marketing_import.normalize_source_group` vào `cycle_source_group`; giữ bất biến `cskh_worker_code`, `cskh_initial_source_group` và `cskh_initial_source_detail` (`original_source`) trên `CRM Lead`; bảo toàn toàn bộ lịch sử đợt/nhận việc/mốc cũ và khởi tạo `confirmed_workdays = 0` (không cộng dồn ngày công giữa các lần nhận việc — `NT07`, `NT12`).

### 3.5. Nhóm Báo cáo Tổng quan Từng CSKH, Cohort A/B/C/D, Danh sách Chi tiết & Xuất Excel (Pillar 4 — `NT16–NT19`, `F-MKT-05`, `F-MKT-06`)

Bộ tham số lọc dùng chung (`CommonFilterParams` — đẩy toàn bộ lọc quyền, kỳ và chiều báo cáo xuống câu truy vấn SQL có tham số hóa, không tải toàn bảng lên Python) cho cả 4 endpoint dưới đây:
`date_from` (`YYYY-MM-DD`), `date_to` (`YYYY-MM-DD`), `as_of` (`ISO datetime` hoặc mặc định thời điểm hiện tại), `team`, `staff`, `source` *(tự phân loại: mã/nhãn nhóm mặc định lọc theo nhóm báo cáo gộp toàn bộ nguồn chi tiết thuộc nhóm; tên nguồn thủ công lọc chính xác nguồn chi tiết đó)* + `source_mode` (`"cycle"` | `"original"`), `source_group`, `source_detail`, `cycle_source_group`, `cycle_source_detail`, `initial_source_group`, `initial_source_detail`, `campaign`, `referrer`, `receiving_unit`, `receiving_company`, `industrial_zone`.

1. `GET crm_cskh.api.marketing_crm.get_cskh_overview`
   - **Output**:
     - `filter_echo` (kèm `cycle_source_detail`, `initial_source_detail`), `filter_options` (kèm `lead_sources` 0-PII), `actor_scope`, `allow_pii`, `as_of`,
     - `summary_cards`: từng chỉ số đếm trực tiếp qua SQL `COUNT(*)` kèm `time_mode` (`"in_period"` | `"point_in_time"`), `unit`, `attribution_rule`, `drilldown_key`,
     - `cycle_conversion`, `per_cskh_rows` (tổng hợp SQL `GROUP BY` theo đúng nhân viên chịu trách nhiệm của từng nhóm chỉ số), `by_source_rows` (theo 6 nhóm báo cáo chuẩn), `by_source_detail_rows` (theo từng tên nguồn chi tiết), `funnel_steps`, `daily_activity_trend`.
2. `GET crm_cskh.api.marketing_crm.get_placement_cohort_report` *(báo cáo/tab riêng theo mục 9.4B & 9.6)*
   - **Quy tắc gắn nhân viên bất biến (`NT17`)**: truy vấn SQL `GROUP BY owner_at_placement` đồng nhất cho cả `N` và `A, B, C, D`, bảo toàn `A + B + C + D == N` trên cả tổng công ty/nhóm và từng dòng CSKH kể cả khi hồ sơ đã bàn giao chủ sở hữu sau ngày nhận việc.
3. `GET crm_cskh.api.marketing_crm.get_marketing_drilldown`
   - **Input**: `CommonFilterParams` + `metric_key` *(hỗ trợ toàn bộ khóa chuẩn và alias UI trong `DRILLDOWN_METRIC_ALIASES`)* + `staff_row` + `search`, `page`, `page_size`.
   - **Output**: Sinh từ cùng kế hoạch SQL (`_build_metric_sql_plan`) với Overview/Cohort (`COUNT(*)` + `LIMIT/OFFSET` trên máy chủ, `total == metric_value` khớp `1:1`), kiểm tra điều kiện ẩn PII sau bàn giao ngay trong mệnh đề SQL `WHERE` của `search` để chống dò tên/SĐT hồ sơ đã chuyển sang nhóm khác.
4. `POST crm_cskh.api.marketing_crm.export_marketing_excel` & `GET crm_cskh.api.marketing_crm.download_marketing_export` (`M4-02`, `M4-03`)
   - **Input (`export_marketing_excel`)**: `CommonFilterParams` + `export_target` (`overview_per_cskh | placement_cohort | drilldown`) + `metric_key` + `staff_row` + `search` + `batch_size` (tùy chọn, mặc định đọc theo lô `EXPORT_DB_BATCH_SIZE = 500` dòng mỗi truy vấn SQL và ghi tuần tự bằng `openpyxl(..., write_only=True)` để giới hạn bộ nhớ).
   - **Hành vi**: Khớp `1:1` với Overview, Cohort và Drilldown từ cùng quy tắc SQL; sheet `Theo_Nguon` (trong `overview_per_cskh`) xuất đủ cả dòng tổng hợp **Nhóm nguồn** (`by_source_rows`) lẫn dòng **Nguồn chi tiết** (`by_source_detail_rows`: `Cấp tổng hợp`, `Nhóm nguồn đợt`, `Tên nguồn hiển thị`, `Tên nguồn chi tiết`, `Đợt mở trong kỳ`, `Hẹn phỏng vấn`, `Nhận việc thực tế`, `Đạt >=8 ngày`, `Tỷ lệ nhận việc/đợt`); trung hòa toàn bộ chuỗi có nguy cơ công thức Excel; với `BOD` ẩn toàn bộ PII và trường định danh/email cá nhân trên từng dòng chi tiết (`worker_code`, `lead`, `work_item`, `attempt_id`, `task_id`, `campaign`, `referrer`, `current_owner`, `assigned_to`, `owner_at_placement`, `attributed_user`, `worker_name`, `primary_phone`, `attempt_note`) và che PII với hồ sơ đã bàn giao ngoài phạm vi; ghi `CSKH Export Job` (kèm `batches_processed`) và trả `job_id` + `download_url` kiểm quyền 3 bước.

### 3.6. Hợp đồng Ẩn danh Nhân sự cho `CSKH BOD Viewer` (`DEFECT-M4-03-RESIDUAL`)

Áp dụng đồng nhất ở máy chủ (`crm_cskh.services.bod_anonymizer`) cho mọi phản hồi API và tệp Excel xuất cho vai trò `CSKH BOD Viewer` (`allow_pii = false`, `pii_redacted = true`):

1. **Định dạng mã & nhãn ẩn danh nhất quán (1:1 giữa API và Excel):**
   - **Mã hiển thị / giá trị lọc:** `CSKH-XXXXXXXX` (biểu thức chính quy `^CSKH-[0-9A-F]{8}$`, tính xác định bằng `HMAC-SHA256` khóa theo `encryption_key`/`secret_key` và tên site của Frappe — không thể đảo ngược ngoại tuyến từ danh sách email, không phụ thuộc số dòng hay thứ tự tập kết quả).
   - **Nhãn hiển thị tiếng Việt:** `Nhân sự CSKH-XXXXXXXX`.
   - Cùng một nhân sự luôn mang **cùng một mã `CSKH-XXXXXXXX`** trên toàn bộ:
     - `GET crm_cskh.api.marketing_crm.get_cskh_overview`:
       - `per_cskh_rows[i]`: `staff = "CSKH-XXXXXXXX"`, `staff_user = "CSKH-XXXXXXXX"`, `staff_name = "Nhân sự CSKH-XXXXXXXX"`, `is_anonymized = true` (sắp xếp theo mã ẩn danh, không theo email thật).
       - `filter_options.staff[i]`: `user = "CSKH-XXXXXXXX"`, `full_name = "Nhân sự CSKH-XXXXXXXX"`, `is_anonymized = true` (giữ đủ danh sách nhân sự trong phạm vi kể cả khi đang lọc 1 nhân sự để UI chuyển lọc trực tiếp).
       - `filter_options.referrers`: `[]` (không trả tên/SĐT CTV cho BOD).
       - `filter_echo.staff`: `"CSKH-XXXXXXXX"` (hoặc `null` nếu không lọc).
     - `GET crm_cskh.api.marketing_crm.get_placement_cohort_report`:
       - `per_cskh_cohort_rows[i]`: `owner_at_placement = "CSKH-XXXXXXXX"`, `staff_user = "CSKH-XXXXXXXX"`, `staff_name = "Nhân sự CSKH-XXXXXXXX"`, `is_anonymized = true` (khớp 1:1 với `get_cskh_overview.per_cskh_rows` để UI ghép bảng và biểu đồ Cohort).
     - `GET crm_cskh.api.dashboard.distribution`:
       - Cấp gốc trả kèm `allow_pii = false`, `pii_redacted = true`.
       - `per_user[i]`: `user = "CSKH-XXXXXXXX"`, `display_name = "Nhân sự CSKH-XXXXXXXX"`, `is_anonymized = true`, giữ nguyên toàn bộ số liệu `weight`, `current_total`, `capacity`, `remaining_capacity`, `campaigns` (hỗ trợ cả hồ sơ không chiến dịch `campaign IS NULL`).
     - `GET crm_cskh.api.workflow.progress_summary` *(M4-03-RESIDUAL-B1 — hợp đồng trường cho T1A `/cskh/progress`)*:
       - Cấp gốc trả kèm `allow_pii = false`, `pii_redacted = true` (các vai trò khác: `allow_pii = true`, `pii_redacted = false`).
       - `per_user[i]` (BOD): `user = "CSKH-XXXXXXXX"` (trùng 1:1 với `get_cskh_overview.per_cskh_rows`), `display_name = "Nhân sự CSKH-XXXXXXXX"`, `is_anonymized = true`, `team = null` *(bỏ truy vấn `CRM Sales Hierarchy`, không trả node cá nhân hay tên trưởng nhóm có thể nhận diện nhân viên)*, sắp xếp theo mã ẩn danh sau khi ẩn danh; giữ nguyên toàn bộ 8 chỉ số (`assigned`, `in_progress`, `on_hold`, `closed`, `effective_attempts`, `connected_attempts`, `open_followups`, `overdue_followups`) và toàn bộ `cards` / `by_outcome_group` / `by_channel`.
     - `GET crm_cskh.api.worker_intake.acceptance_board` & `GET crm_cskh.api.worker_intake.export_acceptance_csv` *(M4-03-RESIDUAL-B2 & B3)*:
       - Cả hai API dùng chung dữ liệu `per_staff` đã ẩn danh từ `get_daily_acceptance_board`: cấp gốc trả `allow_pii = false`, `pii_redacted = true`, giữ nguyên `summary` tổng hợp, để rỗng `pending_interviews = []`, `pending_workdays = []`, `completed_7d_items = []`.
       - `per_staff[i]` (BOD): `user = "CSKH-XXXXXXXX"`, `full_name = "Nhân sự CSKH-XXXXXXXX"`, `display_name = "Nhân sự CSKH-XXXXXXXX"`, `is_anonymized = true`, giữ nguyên đủ 8 chỉ số (`self_sourced_period`, `active_protected`, `connected_active`, `interview_scheduled`, `working_1_to_6`, `completed_7_days_today`, `completed_7_days_period`, `dropped_period`), tie-break theo mã ẩn danh.
       - CSV tải về (`export_acceptance_csv`, BOD): dùng tiêu đề `Mã nhân sự (ẩn danh)`, `Nhân sự CSKH` và đúng dữ liệu `per_staff` đã ẩn danh — sạch tuyệt đối email, họ tên thật và mã gốc (`CRM-LEAD-*`, `WI-*`).
     - `GET crm_cskh.api.campaigns.rules` *(M4-03-RESIDUAL-B4)*:
       - Thu quyền `CSKH BOD Viewer` ngay tại máy chủ (`_require_rules_read`): trả lỗi `Forbidden` (HTTP `403`, `code = "FORBIDDEN"`) trước khi kiểm tra tồn tại chiến dịch.
       - Ma trận quyền máy chủ: `Administrator` / `System Manager` / `CSKH CRM Admin` được đọc toàn bộ; `Sales Manager` chỉ đọc chiến dịch trong nhóm hoặc chiến dịch dùng chung (và lọc rule theo nhánh của mình); `CSKH BOD Viewer`, `Sales User`, `Guest` bị từ chối `403 Forbidden`.
     - `GET crm_cskh.api.worker_marketing_ui.marketing_overview` (alias cũ): áp dụng cùng quy tắc ẩn danh `per_staff`, `filter_options.staff`, `filter_options.referrers = []`.
     - Excel `.xlsx` (`POST crm_cskh.api.marketing_crm.export_marketing_excel`):
       - Sheet `Tong_Quan_CSKH`: cột `Mã nhân viên` = `"CSKH-XXXXXXXX"`, cột `Họ tên CSKH` = `"Nhân sự CSKH-XXXXXXXX"`.
       - Sheet `Cohort_Giu_Chan_7Ngay`: cột `CSKH lúc nhận việc (owner_at_placement)` = `"CSKH-XXXXXXXX"`, cột `Họ tên CSKH` = `"Nhân sự CSKH-XXXXXXXX"`.
       - `CSKH Export Job` (`scope_id`, `filter_payload_json`): chỉ lưu mã ẩn danh, không lưu email thật.
2. **Giá trị lọc `staff` / `staff_row` cho BOD & Chống dò email:**
   - Khi BOD truyền `staff = "CSKH-XXXXXXXX"` (hoặc `staff_row = "CSKH-XXXXXXXX"`) vào `get_cskh_overview`, `get_placement_cohort_report`, `get_marketing_drilldown`, hoặc `export_marketing_excel`: backend tự ánh xạ ngược về nhân sự thật trong truy vấn SQL, giữ nguyên toàn bộ số liệu, giao nhau với bộ lọc `team`, và trả lại đúng mã ẩn danh trong `filter_echo.staff` / `staff_row`.
   - Mã đúng định dạng `CSKH-XXXXXXXX` nhưng không khớp nhân sự nào trả về kết quả rỗng sạch (`0` dòng).
   - Mọi giá trị `staff` / `staff_row` không đúng định dạng ẩn danh (ví dụ cố truyền email thật `staff.a@crm.vn`) bị từ chối ngay bằng `InvalidRequest` (`400`) trước khi truy vấn DB để chặn oracle dò danh tính.
3. **Hướng dẫn UI cho T1A:**
   - Không nối tiền tố `'@'` trước `staff_user` / `user` khi `allow_pii === false` hoặc `is_anonymized === true` (hiển thị trực tiếp `staff_name` / `display_name` và mã `CSKH-XXXXXXXX`).
   - Dropdown lọc nhân viên trên `/cskh` dùng `value = st.user` (`CSKH-XXXXXXXX`), nhãn gọn `st.full_name` (`Nhân sự CSKH-XXXXXXXX`, tránh lặp `Nhân sự CSKH-XXXXXXXX (CSKH-XXXXXXXX)`).
   - Bảng phân bổ `/cskh/dashboard` hiển thị `row.display_name || row.user` cho cột người phụ trách và dropdown lọc khi `allow_pii === false` / `row.is_anonymized === true`.
   - Trang `/cskh/progress` (`progress.js`, hợp đồng B1): khi `data.allow_pii === false` / `row.is_anonymized === true`, hiển thị `row.display_name || row.user` (không nối `@`, không để lộ chuỗi có `@`) và ẩn cột `Team` (`team = null`) hoặc hiển thị `—`.
   - Vai trò có quyền PII (`CSKH CRM Admin`, `Sales Manager`, `Sales User`) giữ nguyên hành vi cũ (`is_anonymized = false`, hiển thị đầy đủ email và họ tên trong đúng phạm vi quyền).

### 3.7. Chính sách chặn BOD S1–S3, Desk/REST & Ẩn danh / Chặn Chi tiết P3 S4 (`S1–S4`)

1. **S1–S3 (Chặn BOD tại máy chủ & Đồng bộ quyền Desk/REST):**
   - `GET crm_cskh.api.ownership_ui.assigned_list` (S1): thu quyền `CSKH BOD Viewer` (`403 Forbidden`); giữ nguyên quyền `System Manager` / `CSKH CRM Admin` (toàn hệ thống), `Sales Manager` (nhánh nhóm), `Sales User` (chính mình).
   - `GET crm_cskh.api.ownership.history` (S2): chặn `CSKH BOD Viewer` & `Guest` ngay đầu hàm trước khi kiểm tra tồn tại `work_item` (`403 Forbidden`); giữ nguyên phạm vi cho `Admin` / `Sales Manager` / `Sales User`.
   - `GET crm_cskh.api.workflow.reconcile` (S3): chỉ cho phép `Administrator` / `System Manager` / `CSKH CRM Admin`; từ chối `CSKH BOD Viewer`, `Sales Manager`, `Sales User`, `Guest` (`403 Forbidden`).
   - **Quyền đọc trực tiếp Desk/REST (`CSKH Work Item` & `CSKH Assignment History`):** gỡ quyền đọc của `CSKH BOD Viewer` đồng bộ tại cả DocType JSON (`cskh_work_item.json`, `cskh_assignment_history.json`) và `p1_permissions.py` (`work_item_query_conditions`, `assignment_history_query_conditions`, `work_item_has_permission`, `assignment_history_has_permission`). Mọi truy cập trực tiếp của BOD qua `frappe.get_list`, `frappe.client.get`, `frappe.client.get_list`, `reportview`, `getdoc`, `has_permission` đều trả `PermissionError` (`403`) / rỗng.
2. **S4 — Báo cáo chất lượng P3 & Xuất CSV cho BOD (áp dụng đồng nhất cho API chính `crm_cskh.api.p3_reporting.*` và alias `crm_cskh.api.reporting.*`):**
   - `actor_scope`: bổ sung `allow_pii`, `pii_redacted`, `drilldown_allowed`, `detail_export_allowed` (`false` cho BOD, `true` cho các vai trò vận hành).
   - `get_employee_quality`:
     - BOD: `allow_pii = false`, `pii_redacted = true`; mỗi dòng `rows[i]` trả `employee_id = "CSKH-XXXXXXXX"` (trùng 1:1 với Tổng quan), `employee_name = "Nhân sự CSKH-XXXXXXXX"`, `is_anonymized = true`, `_tie_id = "CSKH-XXXXXXXX"`, làm sạch `team_id`/`team_name` nếu chứa `@`.
     - Lọc `employee` của BOD bắt buộc đúng định dạng `^CSKH-[0-9A-F]{8}$` (truyền email thô trả `400 InvalidRequest`; mã hợp lệ không khớp trả `rows = []`).
   - `get_filter_options`:
     - BOD: `employees[i]` trả `{"value": "CSKH-XXXXXXXX", "employee_id": "CSKH-XXXXXXXX", "label": "Nhân sự CSKH-XXXXXXXX", "is_anonymized": true, "team_id": ..., "team_name": ...}` sắp theo mã ẩn danh.
   - `get_metric_drilldown` (API chính & alias):
     - Chặn hoàn toàn `CSKH BOD Viewer` (`403 ForbiddenScope`) kể cả khi `include_pii = 0`/bỏ trống và bất kể trạng thái cờ P3 (mặc định, bật hay tắt).
   - Xuất CSV P3 (`request_export`, `execute_export_job_now`, `get_export_status`, `download_export` — API chính, alias & `/private/files/...`):
     - Cho phép BOD xuất các báo cáo tổng hợp (`executive_overview`, `team_comparison`, `employee_quality`, `campaign_quality`); CSV `employee_quality` dùng đúng dữ liệu đã ẩn danh `CSKH-XXXXXXXX` / `Nhân sự CSKH-XXXXXXXX` và gắn dấu `"bod_staff_anonymized": true` trong `filter_payload_json` (nếu `scope_type = "employee"`, `scope_id` chỉ lưu mã `CSKH-XXXXXXXX`).
     - Chặn BOD xuất CSV chi tiết (`metric_drilldown`) và `my_scorecard` ngay tại lúc yêu cầu (`request_export`), lúc worker chạy (`execute_export_job_now`), lúc xem trạng thái (`get_export_status`), lúc tải (`download_export`) và đường dẫn tệp riêng `/private/files/...` (`403 ForbiddenScope`).
     - **Chặn tải lại tệp tạo trước bản vá:** Mọi `CSKH Export Job` đã tồn tại từ trước của BOD có `report_type = "metric_drilldown"` hoặc `report_type = "employee_quality"` chưa có dấu `"bod_staff_anonymized": true` (hoặc `scope_type = "employee"` chứa email thô) bị `is_export_job_currently_authorized` thu hồi ngay (`403 ForbiddenScope`, cập nhật `status = "revoked"`, chặn cả `File.has_permission` / `is_export_file_downloadable`).
   - **Hướng dẫn UI P3 cho T1A:**
     - Khi `caps.pii === false` hoặc `actor_scope.drilldown_allowed === false`: ẩn nút `Drill down` (cả trên thẻ KPI lẫn bảng `/cskh/employee-quality`, `/cskh/quality-overview`, `/cskh/team-quality`, `/cskh/campaign-quality`, `/cskh/sla-operations`), chặn mở modal drilldown phòng thủ, ẩn nút xuất CSV trên `/cskh/sla-operations` (vì ánh xạ sang `metric_drilldown`), hiển thị mã/nhãn `Nhân sự CSKH-XXXXXXXX` sạch `@` trên bảng và dropdown nhân viên `/cskh/employee-quality`, vẫn giữ nút xuất CSV tổng hợp cho `executive_overview` / `team_comparison` / `employee_quality` / `campaign_quality`.


### 3.8. Cô lập Export, Đồng bộ KPI Run, Chặn Rule/Referrer & Bảo vệ `permlevel=1` (`R1–R5`)

1. **R1 — Cô lập `download_marketing_export`, sở hữu tệp & bằng chứng ẩn danh BOD:**
   - `crm_cskh.api.marketing_crm.download_marketing_export` chỉ phục vụ 3 loại báo cáo Marketing hợp lệ (`marketing_cskh_overview`, `marketing_placement_cohort`, `marketing_drilldown`) với `export_format = "xlsx"`; từ chối `403 Forbidden` mọi job P3 CSV (`metric_drilldown`, `employee_quality`, v.v.) hoặc định dạng không phải `.xlsx`.
   - Ngược lại, `crm_cskh.api.p3_reporting.download_export` / `get_export_status` (và alias `crm_cskh.api.reporting.*`) chỉ phục vụ báo cáo P3 hợp lệ định dạng `csv`; `is_export_file_downloadable` cũng chặn tệp Marketing `.xlsx` qua đường dẫn raw `/private/files/...` cho mọi vai trò phi hệ thống.
   - `export_marketing_excel` gắn liên kết sở hữu `File` (`owner = "Administrator"`, `attached_to_doctype = "CSKH Export Job"`, `attached_to_name = job_id`) và ghi bằng chứng ẩn danh BOD (`bod_staff_anonymized = true`, `bod_export_policy_version = 2`, `allow_pii = false`, `actor_role_profile = "bod"`, `sha256`) vào `filter_payload_json`.
   - Khi BOD tải qua `download_marketing_export`: xác minh `is_private = 1`, `File.owner = "Administrator"`, `File.attached_to_doctype = "CSKH Export Job"`, `File.attached_to_name = job_id`, khớp `file_url`, header ZIP `.xlsx` (`PK\x03\x04`), khớp `sha256`, và đầy đủ bằng chứng ẩn danh BOD. Tệp BOD cũ tạo trước bản vá (thiếu bằng chứng ẩn danh hoặc thiếu liên kết sở hữu) bị thu hồi (`status = "revoked"`) và trả `403 Forbidden`.
2. **R2 — Đồng bộ `get_kpi_run_status` với quyền đọc `CSKH KPI Run`:**
   - Dùng chung quy tắc `p3_permissions.is_kpi_run_readable_by_bod` cho cả `kpi_run_query_conditions`, `kpi_run_has_permission`, `kpi_runs.get_kpi_run_status` (qua cả `p3_reporting.get_run_status` lẫn `reporting.get_run_status`) và `report_query.get_filter_options` (`revisions` cho BOD).
   - BOD chỉ thấy lượt có `status = "completed"`, `is_latest_published = 1`, và `target_scope_type` thuộc phạm vi tổng hợp được phép (`all`, `company`, `team`, `campaign`). Mọi lượt `queued`/`running`/`failed`, lượt cũ (`is_latest_published = 0`), lượt `employee`, hoặc mã không tồn tại đều trả `403 ForbiddenScope` với thông điệp đồng nhất (không oracle).
3. **R3 / R4 — Chặn BOD đọc `CSKH Assignment Rule` & `CSKH Referrer` trên Desk/REST:**
   - Gỡ quyền đọc của `CSKH BOD Viewer` đồng bộ tại DocType JSON (`cskh_assignment_rule.json`, `cskh_referrer.json`) và hook quyền (`p1_permissions.rule_query_conditions` / `rule_has_permission`; `v6_permissions.referrer_query_conditions` / `referrer_has_permission` gắn riêng trong `hooks.py`), đồng thời đưa `V6_DOCTYPES` (gồm `CSKH Referrer`) vào `GUARDED_SEARCH_DOCTYPES` của `guarded_crm.py`.
   - Giữ nguyên quyền đọc của các vai trò vận hành (`System Manager`, `CSKH CRM Admin`, `Sales Manager` với `CSKH Assignment Rule`; thêm `Sales User` với `CSKH Referrer`).
4. **R5 — Bảo vệ `requested_by` (`Distribution Run`, `KPI Run`) và `import_batch` (`Distribution Run`):**
   - Đặt `"permlevel": 1` tại DocType JSON cho `CSKH Distribution Run.requested_by`, `CSKH Distribution Run.import_batch` và `CSKH KPI Run.requested_by`, đồng bộ vào `p1_permissions.PERMLEVEL_PROTECTED_FIELDS` và bộ lọc `guarded_crm.validate_link`.
   - Chỉ `System Manager` và `CSKH CRM Admin` được đọc các trường `permlevel = 1` qua Desk/REST; `CSKH BOD Viewer` và các vai trò phi quản trị bị lược bỏ trường khi đọc và bị chặn `PermissionError` khi lọc/oracle theo các trường này. Các API và bảng tổng hợp BOD (`get_cskh_overview`, `get_placement_cohort_report`, `dashboard.distribution`, `workflow.progress_summary`, `worker_intake.acceptance_board`, `run_history.runs`, `distribution.get_run`, `p3_reporting.*`) vẫn hoạt động bình thường với dữ liệu 0 PII.
