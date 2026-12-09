# Đối chiếu Kế hoạch vs UI/API thực tế & Hồ sơ bàn giao T0 / T1B (Trước thí điểm NT22)

> **Hồ sơ lịch sử.** Tham chiếu [quy trình bàn giao hiện hành](../../../README.md#quy-trình-bàn-giao-hiện-hành).

> **Cập nhật trạng thái kiểm định trước thí điểm NT22:** Cả hai finding `F-NT22-PREP-01` và `F-NT22-PREP-02` dưới đây (cùng `F-NT22-PREP-03/04/05`, bản vá `S1` trên `work-item.js` và các cổng `NT06`, `NT20`, `NT21`) **đã được khắc phục và kiểm định kỹ thuật trên App SHA `c23c196ee2f5b411683bff55a272d1689451d97e` và Run ID `46795411696`** (CI SHA `c590a62069dadb3998fd8f9c4fe0960b2b51d9ff`). Nội dung bên dưới được lưu giữ nguyên vẹn làm hồ sơ truy vết lúc phát hiện trên `73a3e2f674cdece41f9c4d1ce4f365301b4c3994` và làm căn cứ đối chiếu nghiệm thu trên môi trường pilot.
>
> **Phạm vi tài liệu gốc:** Đối chiếu chi tiết 02 điểm lệch giữa Kế hoạch CRM Marketing (`KẾ HOẠCH XÂY DỰNG WEB CRM MARKETING.txt`) và hành vi UI/API ban đầu trên nhánh ứng dụng (`73a3e2f674cdece41f9c4d1ce4f365301b4c3994`), xác định cách cấu hình an toàn trước thí điểm, đánh giá mức độ chặn (**Blocker**), và bàn giao đầy đủ **Các bước tái hiện (Reproduction) + Tiêu chí nghiệm thu (Acceptance Criteria)** cho **T0 / T1B**.
> **Nguyên tắc tuân thủ:** Giữ trống toàn bộ kết quả thí điểm; **chỉ mở thực thi NT22 trên môi trường được T0/Owner cấp phép và đã xác minh chạy đúng candidate `c23c196ee2f5b411683bff55a272d1689451d97e`**.

---

## 1. Bảng tóm tắt đối chiếu & kết luận Blocker

| Hạng mục đối chiếu | Quy định theo Kế hoạch | Hành vi thực tế của UI & API hiện tại | Vai trò được phép theo Kế hoạch | Đánh giá sai lệch & Mức độ Blocker |
| :--- | :--- | :--- | :--- | :--- |
| **Điểm 1:**<br>Ngưỡng **“Trên 7 ngày”** (`>= 8` ngày công xác nhận vs mặc định UI `7`) | **§7 & §13 NT13:** “Trên 7 ngày” nghĩa là số ngày đi làm thực tế được xác nhận `> 7` (đơn vị ngày nguyên là **`>= 8` ngày**). Xác nhận `7` ngày **không** đạt mốc; `>= 8` ngày hợp lệ tạo đúng 1 mốc. | • **Tầng lõi Marketing (`v6_models.py`, `marketing_placement.py`, `/cskh`, `/cskh/work-item`):** Đã khóa cứng `MIN_MILESTONE_CONFIRMED_WORKDAYS = 8` và `milestone_check_offset_days >= 8`. Xác nhận `7` ngày hiện cảnh báo chưa đạt.<br>• **Tầng Chiến dịch (`/cskh/campaigns`, `api/campaigns.py`, `cskh_campaign.json`) & nhánh `reopen` (`worker_intake.py`):** Vẫn để mặc định `target_workdays = 7` và cho phép lưu `min = 1` (`< 8`). | • **Thiết lập tham số / chiến dịch / danh mục:** Quản trị hệ thống (`CSKH CRM Admin` / `System Manager`) và Quản lý được cấp quyền danh mục (§3.1, §3.2).<br>• **Ghi nhận ngày công thực tế:** Nhân viên CSKH (`Sales User`) & Quản lý (§3.2, §3.3). | • **Xác nhận là sai lệch sản phẩm (`F-NT22-PREP-01`, mức `S2`).**<br>• **Không phải Blocker chặn mở NT22** *nếu* Admin nhập tay `8` cho mọi chiến dịch trước pilot (`PRE-06`), vì logic tính mốc & KPI/Cohort đã khóa cứng `>= 8`.<br>• **Cần sửa trước Go-Live** để triệt tiêu nguy cơ cấu hình nhầm `< 8`. |
| **Điểm 2:**<br>Chuyển quyền phụ trách / thu hồi trên UI (`CSKH CRM Admin` vs `Sales Manager` theo `CRM Sales Hierarchy`) | **§3.2, §3.3, §5.2, §13 NT08 & NT22:** **Quản lý Marketing / Trưởng nhóm CSKH** được *“phân công và chuyển hồ sơ”* trong phạm vi nhóm được giao (có lý do, chuyển việc chưa hoàn thành, giữ nguyên tác giả/kết quả lịch sử). Quản trị hệ thống có quyền cấp hệ thống. Nhân viên CSKH không được tự chuyển. | • **UI `/cskh/my-customers` (`my-customers.js`, `ownership_ui.py`) & `api/ownership.py`:** Khóa cứng nút *Chuyển người phụ trách* / *Thu hồi* cho **`CSKH CRM Admin` / `System Manager`**. `Sales Manager` bị ẩn nút và nếu gọi `ownership.reassign` bị `403`. Ngoài ra `ownership.reassign` không cập nhật `owner_user` trên lịch phỏng vấn/nhận việc `pending` (`CSKH Interview/Joining Appointment`).<br>• **API chuẩn `marketing_crm.transfer_care_cycle` (`marketing_placement.py`):** Đã hỗ trợ đúng cả `system` (`Admin`) và `team` (`Sales Manager` theo `CRM Sales Hierarchy`) + đồng bộ lịch hẹn `pending`, **nhưng chưa được nối vào bất kỳ nút UI nào**. | • **Chuyển người phụ trách đợt đang mở (`A -> B`):** Cả **Quản trị CRM (`CSKH CRM Admin` / `System Manager`)** (toàn hệ thống) **và Quản lý / Trưởng nhóm (`Sales Manager` gắn `CRM Sales Hierarchy`)** (trong phạm vi nhóm).<br>• **Thu hồi về kho chung (`revoke`):** Quản trị CRM (`CSKH CRM Admin` / `System Manager`) điều phối kho `/cskh/pool`.<br>• **Bị cấm:** `Sales User`, `CSKH BOD Viewer`. | • **Xác nhận là sai lệch sản phẩm (`F-NT22-PREP-02`, mức `S1`).**<br>• **LÀ BLOCKER chức năng** đối với việc nghiệm thu Kịch bản 5 bằng tài khoản **`Sales Manager` tách biệt** (không kiêm Admin) và các ca chuyển giao đang có lịch phỏng vấn/nhận việc `pending`.<br>• Chỉ có thể chạy tạm phần khác bằng `CSKH CRM Admin` (trên ca không có lịch hẹn `pending`) nếu T0 chấp nhận workaround kiêm nhiệm (§3.2), nhưng **bắt buộc T1B sửa và kiểm lại trước khi đóng nghiệm thu NT22 / Go-Live**. |

> **Ràng buộc cổng cứng:** Dù áp dụng cấu hình an toàn hay sửa mã trước, **tuyệt đối không mở thí điểm NT22 trước khi NT20 đạt** (đồng thời NT06 và NT21 đạt).

---

## 2. Phân tích chi tiết Điểm 1 — Ngưỡng “Trên 7 ngày” (`F-NT22-PREP-01`)

### 2.1. Bằng chứng đối chiếu mã nguồn & Kế hoạch

1. **Quy chuẩn Kế hoạch:**
   - Mục 7 (dòng 178): *“`Trên 7 ngày` nghĩa là số ngày thực tế đi làm được xác nhận lớn hơn 7; với đơn vị ngày nguyên, mốc đạt từ 8 ngày.”*
   - Mục 13 `NT13` (dòng 399): *“Xác nhận 7 ngày không đạt >7; xác nhận 8 ngày và tình trạng làm việc hợp lệ tạo đúng một mốc.”*
2. **Phần đã đúng chuẩn `>= 8` ngày công:**
   - `apps/crm_cskh/crm_cskh/v6_models.py` (dòng 40, 101–104, 223): `MIN_MILESTONE_CONFIRMED_WORKDAYS = 8`; kiểm tra `milestone_check_offset_days >= 8` trên `CSKH Receiving Unit` và chặn tạo sự kiện mốc nếu `< 8`.
   - `apps/crm_cskh/crm_cskh/services/marketing_placement.py` (dòng 468–485, 1618, 1834, 2253) & `api/marketing_crm.py` (dòng 139, 187): toàn bộ tính toán đạt mốc `Trên 7 ngày`, Cohort `A/B/C/D` và đơn vị tiếp nhận đều dùng ngưỡng `>= 8`.
   - `apps/crm_cskh/crm_cskh/crm_cskh/doctype/cskh_work_item/cskh_work_item.json` (dòng 239–244): trường `target_workdays` trên `CSKH Work Item` có `"default": "8"`.
3. **Phần đang lệch (`7` thay vì `8`):**
   - `apps/crm_cskh/crm_cskh/www/cskh/campaigns.html` (dòng 61): `<input id="campaign-target-workdays" class="cskh-input" type="number" min="1" max="60" value="7">`.
   - `apps/crm_cskh/crm_cskh/public/cskh/campaigns.js` (dòng 258, 320, 342, 1292): hiển thị `(campaign.target_workdays || 7) + ' ngày công'`, reset form về `'7'` sau khi hủy/lưu và fallback payload `7`.
   - `apps/crm_cskh/crm_cskh/crm_cskh/doctype/cskh_campaign/cskh_campaign.json` (dòng 45–50): `"default": "7"`, mô tả *"mặc định 7 ngày công"*.
   - `apps/crm_cskh/crm_cskh/api/campaigns.py` (dòng 91, 145–146): trả về `int(row.get("target_workdays") or 7)` và `parse_int(target_workdays, default=7, minimum=1, field="target_workdays")` (cho phép lưu `< 8`).
   - `apps/crm_cskh/crm_cskh/services/worker_intake.py` (dòng 424, 577): nhánh `reopen` Work Item lấy `max(cint(camp_doc.get("target_workdays") or 7), 1)` mà không kẹp `max(..., 8)` như nhánh tạo mới ở dòng 617 (`max(target_days, 8)`).

### 2.2. Cách cấu hình an toàn trước Pilot (khi chưa sửa mã)

1. Đăng nhập tài khoản `CSKH CRM Admin`, mở `/cskh/campaigns`.
2. Kiểm tra toàn bộ chiến dịch đang ở trạng thái `Draft` hoặc `Active`: nếu cột **Mốc ngày công nghiệm thu** đang hiện `< 8` (ví dụ `7 ngày công`), bấm sửa chiến dịch và đổi ô **Mốc ngày công nghiệm thu** (`#campaign-target-workdays`) thành **`8`** (hoặc số `>= 8` theo thỏa thuận nhà máy), sau đó bấm **Lưu**.
3. Khi tạo bất kỳ chiến dịch mới nào cho đợt thí điểm, luôn sửa giá trị mặc định từ `7` lên **`8`** trước khi bấm **Tạo chiến dịch**.
4. Tại danh mục Đơn vị tiếp nhận (`/cskh/settings` / API `save_receiving_unit`), giữ `milestone_check_offset_days >= 8` (mặc định đã là `8`).

### 2.3. Reproduction & Tiêu chí nghiệm thu bàn giao T0 / T1B (`F-NT22-PREP-01`)

- **Các bước tái hiện (Reproduction):**
  1. Đăng nhập bằng `CSKH CRM Admin`, truy cập `/cskh/campaigns`.
  2. Quan sát biểu mẫu *Chiến dịch chăm sóc mới*: ô `Mốc ngày công nghiệm thu` (`#campaign-target-workdays`) tự điền sẵn `7` và cho phép nhập giá trị `1..7`.
  3. Nhập Mã + Tên chiến dịch, giữ nguyên giá trị `7` (hoặc nhập `5`), bấm **Tạo chiến dịch**.
  4. Hệ thống lưu thành công `target_workdays = 7` (hoặc `5`) và hiển thị `7 ngày công` trong bảng chiến dịch, trái với ngưỡng cứng `>= 8` ngày công thực tế của hệ thống (`NT13`).
- **Tiêu chí nghiệm thu cho T1B (`Acceptance Criteria`):**
  - `AC-01.1`: Trên `/cskh/campaigns` (`campaigns.html` & `campaigns.js`), giá trị mặc định và giá trị khi đặt lại form của `#campaign-target-workdays` là `8`, thuộc tính `min="8"`.
  - `AC-01.2`: Trong `cskh_campaign.json` và `api/campaigns.py`, mặc định `target_workdays` là `8` và máy chủ từ chối mọi yêu cầu tạo/sửa chiến dịch có `target_workdays < 8` (`InvalidRequest`, `minimum=8`).
  - `AC-01.3`: Trong `worker_intake.py` (cả nhánh `insert` lẫn `reopen`) và `worker_lifecycle.py`, `target_workdays` luôn đảm bảo `>= 8` (đồng bộ `MIN_MILESTONE_CONFIRMED_WORKDAYS = 8`).
  - `AC-01.4`: Migration/backfill cập nhật an toàn các bản ghi chiến dịch mẫu/mới chưa khóa nếu cần mà không làm hỏng lịch sử các bản ghi legacy đã đánh dấu `legacy_7d_rule = 1`.

---

## 3. Phân tích chi tiết Điểm 2 — Phân quyền & Giao diện Chuyển người phụ trách (`F-NT22-PREP-02`)

### 3.1. Bằng chứng đối chiếu mã nguồn & Kế hoạch

1. **Quy chuẩn Kế hoạch:**
   - Mục 3.2 (dòng 44–46): **Quản lý Marketing hoặc trưởng nhóm CSKH** có quyền *“phân công và chuyển hồ sơ”* trong phạm vi được giao.
   - Mục 3.3 (dòng 54): **Nhân viên CSKH** *“không tự chuyển người phụ trách”*.
   - Mục 5.2 (dòng 97) & `NT08` (dòng 394): Chuyển người phụ trách bắt buộc lưu người giao, người nhận, thời điểm, lý do; chuyển toàn bộ việc chưa hoàn thành (`CRM Task` đang mở); giữ nguyên tác giả nhật ký (`performed_by`) và người ghi nhận kết quả lịch sử (`result_owner`, `owner_at_placement`).
   - Mục 13 `NT22` (dòng 408): Kịch bản bắt buộc số 5 là *“chuyển người phụ trách giữa quá trình”*.
2. **Hành vi thực tế đang bị chia tách thành 2 luồng không khớp nhau:**
   - **Luồng giao diện hiện có (`/cskh/my-customers` → P1 `ownership`):**
     - `www/cskh/my-customers.html` (dòng 229), `public/cskh/my-customers.js` (dòng 12–19, 1045, 1111–1130) và `api/ownership_ui.py` (dòng 52–58, 173, 234) chỉ cấp `can_manage = true` cho `CSKH CRM Admin` / `System Manager`.
     - Khi bấm **Chuyển người phụ trách**, UI gọi `POST crm_cskh.api.ownership.reassign` (`api/ownership.py` dòng 15–21, 66), hàm này chặn `403 Forbidden` đối với `Sales Manager`.
     - Trong `services/ownership.py` (dòng 651–798), `reassign` có chuyển `CSKH Work Item.assigned_to` và các `CRM Task` đang mở, nhưng **không** cập nhật `owner_user` trên các bản ghi `CSKH Interview Appointment` / `CSKH Joining Appointment` đang ở trạng thái `pending` và không ghi `CSKH Audit Event` (`owner_changed`) như luồng Marketing v6.
   - **Luồng API chuẩn CRM Marketing (`marketing_crm.transfer_care_cycle`) chưa có nút trên UI:**
     - `api/marketing_crm.py` (dòng 101, 652–663) và `services/marketing_placement.py` (dòng 787–916) đã cài đặt hoàn chỉnh `transfer_care_cycle` cho cả `system` (`CSKH CRM Admin` / `System Manager`) và `team` (`Sales Manager` có nút trong `CRM Sales Hierarchy`, kiểm tra chặt cả hồ sơ nguồn và `to_user` đều thuộc cây nhóm quản lý, chặn chuyển chéo ra ngoài nhóm).
     - Hàm này đồng thời chuyển toàn bộ `CRM Task` đang mở, cập nhật `owner_user` trên `CSKH Interview Appointment` / `CSKH Joining Appointment` đang `pending` (giữ bất biến `result_owner`, `owner_at_placement`), đồng bộ `DocShare`/`ToDo` (ẩn PII đối với người cũ) và ghi `CSKH Audit Event` (`owner_changed`).
     - Tuy nhiên, toàn bộ `public/cskh/*.js` và `www/cskh/*.html` hiện **chưa có nút hay hộp thoại nào gọi `crm_cskh.api.marketing_crm.transfer_care_cycle`**.

### 3.2. Cách cấu hình & vận hành an toàn trước khi sửa mã

- **Khuyến nghị ưu tiên:** T0 giao T1B hoàn tất nối UI `F-NT22-PREP-02` **trước khi chạy Kịch bản 5 của NT22** (trong thời gian chờ NT20 hoàn tất), để Trưởng nhóm (`Sales Manager`) trực tiếp thao tác đúng vai trò thực tế và đồng bộ trọn vẹn lịch hẹn `pending`.
- **Trường hợp chạy kiểm tra với bản hiện tại (chưa sửa mã) theo mô hình kiêm nhiệm §3.2 dòng 48:**
  1. Thao tác **Chuyển người phụ trách** trên giao diện `/cskh/my-customers` chỉ thực hiện được bằng tài khoản có role `CSKH CRM Admin`.
  2. Không dùng nút `Chuyển người phụ trách` hiện tại của `/cskh/my-customers` trên hồ sơ đang có lịch phỏng vấn hoặc lịch nhận việc ở trạng thái `pending` (chưa chốt kết quả), nhằm tránh lệch `owner_user` của lịch hẹn `pending`.
  3. Tách bạch rõ nghiệp vụ: **Thu hồi về kho (`Thu hồi` / `revoke`)** tiếp tục giữ độc quyền cho `CSKH CRM Admin` để bảo vệ kho chung `/cskh/pool`; còn **Chuyển người phụ trách (`A -> B`)** phải mở cho cả `Sales Manager` (trong nhánh `CRM Sales Hierarchy`) và `CSKH CRM Admin` khi nghiệm thu chính thức.

### 3.3. Reproduction & Tiêu chí nghiệm thu bàn giao T0 / T1B (`F-NT22-PREP-02`)

- **Các bước tái hiện (Reproduction):**
  1. Chuẩn bị `Leader A` có vai trò `Sales Manager` (không có `CSKH CRM Admin`), gắn hợp lệ vào nút nhóm `Team A` trong `CRM Sales Hierarchy` quản lý `Staff A1` và `Staff A2`.
  2. `Staff A1` đang phụ trách 01 đợt chăm sóc đang mở (`work_item`), có 01 lịch phỏng vấn `pending` và 01 việc gọi lại đang mở.
  3. Đăng nhập bằng `Leader A`, mở `/cskh/my-customers` (thẻ phạm vi quản lý), `/cskh/work-item?name=<work_item>` và ngăn kéo hồ sơ trên `/cskh`:
     - **Quan sát 1:** Trên `/cskh/my-customers`, dòng thông báo ghi *"Chỉ Quản trị CRM được chuyển hoặc thu hồi quyền phụ trách"* và không có nút **Chuyển người phụ trách** (`can_manage = false`). Trên `/cskh/work-item` cũng không có nút chuyển người phụ trách.
     - **Quan sát 2:** Nếu gọi trực tiếp `POST /api/method/crm_cskh.api.ownership.reassign` bằng phiên `Leader A`, máy chủ trả về `403 Forbidden`. Ngược lại, `POST /api/method/crm_cskh.api.marketing_crm.transfer_care_cycle` cho phép `Leader A` chuyển từ `Staff A1` sang `Staff A2`, nhưng người dùng không có giao diện để bấm.
     - **Quan sát 3:** Nếu đăng nhập `CSKH CRM Admin` và bấm **Chuyển người phụ trách** trên `/cskh/my-customers` (gọi `ownership.reassign`), `CSKH Work Item` chuyển sang `Staff A2` nhưng bản ghi `CSKH Interview Appointment` đang `pending` vẫn giữ `owner_user = Staff A1`.
- **Tiêu chí nghiệm thu cho T1B (`Acceptance Criteria`):**
  - `AC-02.1` (**Mở đúng quyền chuyển phụ trách trên UI**): Cả `CSKH CRM Admin` (`scope = system`) và `Sales Manager` có nút nhóm hợp lệ trong `CRM Sales Hierarchy` (`scope = team`) đều thấy và thao tác được nút **Chuyển người phụ trách** (trên `/cskh/work-item` và/hoặc danh sách phạm vi `/cskh/my-customers`), bắt buộc chọn người nhận hợp lệ và nhập lý do (`>= 3` ký tự).
  - `AC-02.2` (**Thống nhất gọi API chuẩn Marketing / đồng bộ dữ liệu**): Thao tác chuyển người phụ trách đi qua `crm_cskh.api.marketing_crm.transfer_care_cycle` (hoặc hợp nhất logic tương đương vào cùng dịch vụ) để đảm bảo: (a) chuyển toàn bộ `CRM Task` chưa hoàn thành sang người mới, (b) cập nhật `owner_user` trên `CSKH Interview Appointment` & `CSKH Joining Appointment` đang `pending`, (c) giữ bất biến `performed_by`, `result_owner`, `owner_at_placement`, (d) thu hồi quyền đọc PII của người cũ (`[Đã ẩn PII sau bàn giao]`), (e) ghi đủ `CSKH Assignment History` + `CSKH Audit Event` (`owner_changed`).
  - `AC-02.3` (**Chặn vượt phạm vi & fail-closed**):
    - `Sales Manager` chỉ chọn và chuyển được giữa các nhân viên `Sales User` đang hoạt động thuộc nhánh `CRM Sales Hierarchy` của mình (chuyển hồ sơ ngoài nhóm hoặc chuyển cho người nhận ngoài nhóm phải bị máy chủ từ chối `403 Forbidden`).
    - `Sales Manager` thiếu liên kết nút nhóm trong `CRM Sales Hierarchy` tự động hạ về `self` và không được chuyển người phụ trách.
    - `Sales User` và `CSKH BOD Viewer` không thấy nút và bị chặn `403` ở API.
  - `AC-02.4` (**Giữ tách biệt quyền Thu hồi về kho**): Thao tác **Thu hồi** (`revoke` về kho `/cskh/pool`) tiếp tục chỉ mở cho `CSKH CRM Admin` / `System Manager` (trừ khi Chủ trì dự án có yêu cầu thay đổi riêng).
