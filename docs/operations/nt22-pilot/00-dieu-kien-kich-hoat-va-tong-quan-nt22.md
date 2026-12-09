# Hồ sơ điều kiện kích hoạt và tổng quan thí điểm NT22 — CRM Marketing / CSKH

> **Hồ sơ lịch sử:** Các bước ký G04, UAT và diễn tập trong tài liệu
> đã được loại khỏi quy trình CRM. Dùng [quy trình bàn giao hiện hành](../../root-plan/P4.md#16-kiểm-thử-và-bàn-giao-nội-bộ)
> để chốt kết quả kiểm thử của T1A, T1B và T1C.

> **Mục đích tài liệu:** Chuẩn hóa điều kiện tiên quyết, cấu hình đầu vào cần khóa trước, thành phần tham gia và cấu trúc bộ tài liệu vận hành cho đợt **thí điểm NT22** trên hệ thống CRM Marketing / CSKH.
> **Nguyên tắc sử dụng:** Đây là **bộ mẫu và hướng dẫn thực hiện**, tuyệt đối **không** chứa kết quả thí điểm giả lập. Toàn bộ ô kết quả, số liệu đối soát, lỗi phát sinh và chữ ký chỉ được điền khi nhóm Marketing/CSKH thực sự chạy thí điểm **sau khi NT06, NT20, NT21 đủ điều kiện**.

---

## 1. Cấu trúc bộ hồ sơ thí điểm NT22

| Tệp tài liệu | Nội dung chính | Người dùng chính |
| :--- | :--- | :--- |
| [00-dieu-kien-kich-hoat-va-tong-quan-nt22.md](./00-dieu-kien-kich-hoat-va-tong-quan-nt22.md) | Cổng kích hoạt (NT06, NT20, NT21), danh mục quyết định §14, phân công vai trò, lưu ý vận hành | Chủ trì dự án, Admin CRM, Vận hành kỹ thuật |
| [01-checklist-truoc-trong-sau-thi-diem-nt22.md](./01-checklist-truoc-trong-sau-thi-diem-nt22.md) | Checklist Trước – Trong – Sau thí điểm & hướng dẫn thao tác 5 kịch bản bắt buộc NT22 | Quản lý Marketing, Trưởng nhóm CSKH, Nhân viên CSKH, Admin CRM |
| [02-tieu-chi-nghiem-thu-theo-vai-tro.md](./02-tieu-chi-nghiem-thu-theo-vai-tro.md) | Tiêu chí nghiệm thu (Pass/Fail) & kiểm thử phân quyền theo từng vai trò hệ thống | Admin CRM, Quản lý/Trưởng nhóm, CSKH, BOD Viewer |
| [03-mau-ghi-nhan-loi-va-y-kien-nhan-vien.md](./03-mau-ghi-nhan-loi-va-y-kien-nhan-vien.md) | Biểu mẫu trống ghi nhận lỗi kỹ thuật/sai lệch KPI và phiếu góp ý trải nghiệm nhân viên | Nhân viên CSKH, Quản lý/Trưởng nhóm, QA/Vận hành |
| [04-mau-tong-hop-ket-qua-thi-diem-nt22.md](./04-mau-tong-hop-ket-qua-thi-diem-nt22.md) | Biểu mẫu tổng hợp kết quả thí điểm, đối soát 1:1 số liệu & Cohort `A+B+C+D=N`, chốt Go/No-Go | Quản lý Marketing, Admin CRM, Đại diện CSKH, BOD, Kỹ thuật |
| [05-doi-chieu-sai-lech-ui-api-va-ban-giao-t0-t1b.md](./05-doi-chieu-sai-lech-ui-api-va-ban-giao-t0-t1b.md) | Hồ sơ truy vết đối chiếu `F-NT22-PREP-01` & `F-NT22-PREP-02` (đã được kiểm định trên App SHA `c23c196ee2f5b411683bff55a272d1689451d97e` / Run ID `46795411696`) | T0, T1B, T1C, Admin CRM, Quản lý Marketing, QA |

---

## 2. Cổng điều kiện kích hoạt & Các đầu vào trước pilot còn chờ

> **Quy tắc cứng:** Tuyệt đối **không mở phiên thí điểm NT22** khi chưa hội đủ các đầu vào vận hành trước pilot dưới đây:
> 1. **Môi trường / URL được T0/Owner cấp phép & xác minh runtime đúng nhánh `main` SHA `f717b98fa27d42bf043cee353207388b57f53c15`** (`ghcr.io/nobita6986/crm-cskh@sha256:3dbca861539efb53d25c2898c6129bcd055929863180ff251e13e8946b2971f3`, đã kiểm định `NT06`, `NT20`, `NT21` tại **Run ID `46817270280`** và hồi quy đầy đủ + `S1` tại **Run ID `46817265855`**; kế thừa baseline `c23c196ee2f5b411683bff55a272d1689451d97e` / Run ID `46795411696`, hiện đã triển khai sẵn trên cụm Pilot cô lập `crm-cskh-uat-staging-f76c101b` / `uat-staging-f76c101b.cskh.internal:18444` kèm danh mục mặc định §14 và bản sao lưu Pre-Pilot `20261202_131445`).
> 2. **Cấu hình §14** đã được chốt và khai báo trên hệ thống (Mục 3 bên dưới).
> 3. **Danh sách người tham gia và lịch thực hiện** (đủ 4 nhóm role nghiệp vụ + Kỹ thuật/QA, trong đó `Sales Manager` gắn nút `enabled = 1` trong `CRM Sales Hierarchy` — Mục 5 bên dưới).
> 4. **Bộ file mẫu thực tế** (`.xlsx` / `.xls` / `.csv` gồm 3–5 biến thể thật của phòng Marketing/CSKH).
> 5. **Snapshot Backup trước pilot** (`DB + Files` có mã `Backup ID` xác nhận trước giờ mở phiên).
>
> Mọi ô trạng thái, bằng chứng, số liệu đối soát và chữ ký trong bộ hồ sơ **phải giữ trống** cho đến khi mở/chốt đợt thí điểm thực tế.

| Mã cổng / Đầu vào | Yêu cầu theo Kế hoạch | Nội dung đối chiếu trước khi mở NT22 | Trạng thái (`Đạt` / `Chưa đạt`) | Tham chiếu Run / Bằng chứng | Người xác nhận | Ngày xác nhận |
| :--- | :--- | :--- | :---: | :--- | :--- | :--- |
| **NT06, NT20, NT21 & Finding Pre-Pilot** | Chống trùng đồng thời (`NT06`), tải & tiến trình nền (`NT20`), sao lưu/khôi phục (`NT21`), `F-NT22-PREP-01` & `F-NT22-PREP-02` | Đối chiếu kết quả kiểm định kỹ thuật trên **App SHA `c23c196ee2f5b411683bff55a272d1689451d97e`**, **CI SHA `c590a62069dadb3998fd8f9c4fe0960b2b51d9ff`**, **Run ID `46795411696`** | `[ ]` | `[Để trống]` | `[Để trống]` | `[Để trống]` |
| **1. MÔI TRƯỜNG / URL & RUNTIME ĐÚNG SHA** | Hạ tầng vận hành thí điểm được cấp phép | Có **ủy quyền môi trường/URL của T0/Owner**; xác minh runtime đang chạy đúng **App SHA `c23c196ee2f5b411683bff55a272d1689451d97e`**; múi giờ `Asia/Ho_Chi_Minh`; HTTPS; `bench worker` & `bench schedule` ổn định | `[ ]` | `[Để trống]` | `[Để trống]` | `[Để trống]` |
| **2. CẤU HÌNH §14** | Khóa quy tắc nghiệp vụ đầu vào | Đã chốt và cấu hình đủ 5 nhóm quyết định đầu vào tại Mục 3 bên dưới | `[ ]` | `[Để trống]` | `[Để trống]` | `[Để trống]` |
| **3. NGƯỜI THAM GIA & LỊCH** | Nhân sự & phân quyền theo vai trò | Đã chốt danh sách người tham gia, tài khoản, cây `CRM Sales Hierarchy` (`enabled = 1`) và lịch tập huấn + chạy thí điểm tại Mục 5 | `[ ]` | `[Để trống]` | `[Để trống]` | `[Để trống]` |
| **4. BỘ FILE MẪU THỰC TẾ** | Dữ liệu nhập thử nghiệm | Đã chuẩn bị bộ 3–5 biến thể file `.xlsx`/`.xls`/`.csv` thật (đa sheet, tiêu đề lệch dòng 1, không tiêu đề, cột `CCCD`/`Mã NV` dễ nhầm SĐT) | `[ ]` | `[Để trống]` | `[Để trống]` | `[Để trống]` |
| **5. BACKUP TRƯỚC PILOT** | Điểm khôi phục an toàn trước mở phiên | Đã chụp **Snapshot Backup (`DB + Files`)** trên môi trường được cấp phép ngay trước giờ mở phiên thí điểm | `[ ]` | `[Để trống]` | `[Để trống]` | `[Để trống]` |

---

## 3. Bảng chốt quyết định cấu hình đầu vào (Theo §14 Kế hoạch)

Trước khi bước vào ngày thí điểm đầu tiên, Quản lý Marketing / Quản trị CRM cần điền và chốt dứt điểm 5 nhóm thông tin thực tế sau:

| Nhóm cấu hình | Nội dung cần chốt rõ cho thí điểm NT22 | Giá trị chốt thực tế (Điền trước ngày mở thí điểm) | Đã cấu hình trên hệ thống? |
| :--- | :--- | :--- | :--- |
| **1. Tập file mẫu thực tế (3–5 biến thể)** | Chọn bộ file `.xlsx` / `.xls` / `.csv` thật hay dùng (bao gồm: file nhiều sheet, dòng tiêu đề không nằm ở dòng 1, file không có dòng tiêu đề, file có cột `CCCD` / `Mã NV` dễ nhầm thành SĐT) | `[Liệt kê tên/loại file mẫu, không dán PII vào tài liệu công khai]` | `[ ] Chưa` |
| **2. Danh mục chuẩn & tham số nhà máy** | Chốt danh sách: (a) 4 nhóm nguồn chuẩn, (b) Danh mục Đơn vị tiếp nhận / Nhà máy / KCN (`có phỏng vấn hay không`, `số ngày đến hạn kiểm tra mốc`, `mốc nhắc +1/+3/+7`), (c) Danh mục CTV / Người giới thiệu, (d) Bảng lý do từ chối / dời lịch / nghỉ việc / chuyển quyền | `[Điền văn bản/danh mục đã phê duyệt]` | `[ ] Chưa` |
| **3. Quy tắc ngày công & mốc `> 7 ngày`** | Chốt quy ước ca ngày/ca đêm, nửa công hay nghỉ phép có tính là 1 ngày đi làm thực tế không; thứ tự nguồn xác nhận hợp lệ (chấm công nhà máy / CTV / NLĐ xác nhận) và **bắt buộc mốc `Trên 7 ngày` chỉ đạt từ `>= 8` ngày đi làm thực tế đã xác nhận có căn cứ** | `[Ghi rõ quy ước chấm công & căn cứ hợp lệ]` | `[ ] Chưa` |
| **4. Quy tắc bảo hộ, xung đột & DNC** | Chốt điều kiện nhân viên tự khai thác được bảo hộ SĐT, quy trình duyệt hàng chờ xung đột SĐT trên `/cskh/import`, quy trình chuyển phụ trách giữa kỳ và thẩm quyền mở lại SĐT đã đánh dấu `Không liên hệ nữa` (DNC) | `[Ghi rõ SLA duyệt xung đột & người có quyền chốt]` | `[ ] Chưa` |
| **5. Chính sách xuất Excel & sao lưu** | Chốt ai được quyền xuất file Excel chứa PII trong thí điểm, quy định lưu giữ tệp xuất, lịch sao lưu hằng ngày và phương án xử lý dữ liệu thử nghiệm sau khi kết thúc thí điểm | `[Ghi rõ chính sách bảo mật PII & lịch backup]` | `[ ] Chưa` |

---

## 4. Trạng thái xử lý các điểm lệch trước pilot trên Candidate `c23c196ee2f5b411683bff55a272d1689451d97e`

Lịch sử đối chiếu ban đầu được lưu tại [05-doi-chieu-sai-lech-ui-api-va-ban-giao-t0-t1b.md](./05-doi-chieu-sai-lech-ui-api-va-ban-giao-t0-t1b.md). Hai finding `F-NT22-PREP-01` và `F-NT22-PREP-02` (cùng `F-NT22-PREP-03..05`, `S1` và các cổng `NT06`, `NT20`, `NT21`) **đã được kiểm định kỹ thuật trên App SHA `c23c196ee2f5b411683bff55a272d1689451d97e` và Run ID `46795411696`** (CI SHA `c590a62069dadb3998fd8f9c4fe0960b2b51d9ff`), và sẽ được nhóm thí điểm kiểm chứng nghiệp vụ trực tiếp khi mở phiên:

1. **Điểm 1 — Ngưỡng `Trên 7 ngày` (`F-NT22-PREP-01` + bảo toàn campaign legacy):**
   - Chiến dịch tạo mới trên `/cskh/campaigns` đã đặt mặc định `target_workdays = 8`, `min = 8`, kèm hướng dẫn *“Trên 7 ngày = từ 8 ngày công đã xác nhận”*.
   - Chiến dịch legacy `< 8` ngày công vẫn giữ hiển thị lịch sử, nhưng **không được dùng để mở chu kỳ mới/reopen** nếu chưa chủ ý bấm *“Nâng lên 8 ngày công”*. Khi chuẩn bị pilot, `CSKH CRM Admin` dùng chiến dịch có ngưỡng `>= 8` ngày công và giữ `milestone_check_offset_days >= 8` trên Đơn vị tiếp nhận.
2. **Điểm 2 — Phân quyền & giao diện Chuyển người phụ trách / Thu hồi (`F-NT22-PREP-02..05` + `S1`):**
   - Nút **Chuyển người phụ trách** (`marketing_crm.transfer_care_cycle`) đã mở cho cả `CSKH CRM Admin` (toàn hệ thống) và `Sales Manager` có nút đang bật (`enabled = 1`) trong `CRM Sales Hierarchy` (trong phạm vi nhóm, khớp `campaign.team_scope` và hạn mức `capacity_limit`).
   - Phân công lần đầu hồ sơ `queued` và thao tác **Thu hồi về kho** (`revoke`) chỉ dành cho `CSKH CRM Admin`.
   - Khi chuyển người phụ trách giữa kỳ (Kịch bản 5), hệ thống chuyển toàn bộ `CRM Task` đang mở và lịch phỏng vấn/nhận việc `pending` sang người mới, che PII đối với người cũ, đồng thời giữ nguyên quy công lịch sử (`performed_by`, `result_owner`, `owner_at_placement`).
3. **Điều kiện fail-closed đối với Quản lý / Trưởng nhóm (`Sales Manager`):**
   - Tài khoản `Sales Manager` **bắt buộc phải gắn vào một nút nhóm đang bật (`enabled = 1`) trong `CRM Sales Hierarchy`**. Nếu thiếu liên kết nhóm hoặc nút nhóm bị tắt, hệ thống tự động hạ phạm vi xem về `self` (fail-closed) và ẩn quyền chuyển phụ trách.

---

## 5. Danh sách tài khoản và phân công tham gia thí điểm (Điền trước ngày T-0)

| STT | Vai trò nghiệp vụ | Role hệ thống tương ứng | Phạm vi dữ liệu | Họ và tên | Tài khoản đăng nhập | Nhóm trong `CRM Sales Hierarchy` | Đầu mối kịch bản phụ trách |
| :---: | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | Quản trị CRM | `CSKH CRM Admin` / `System Manager` | Toàn hệ thống (`system`), đầy đủ PII | `[Để trống]` | `[Để trống]` | `[Không bắt buộc / Toàn bộ]` | Cấu hình, danh mục, chiến dịch, chuyển sở hữu, mở lại DNC |
| 2 | Quản lý Marketing / Trưởng nhóm CSKH | `Sales Manager` | Theo nhóm (`team`), có PII trong nhóm | `[Để trống]` | `[Để trống]` | `[Bắt buộc điền tên nút nhóm]` | Giám sát dashboard, duyệt xung đột SĐT, duyệt hiệu chỉnh, điều chỉnh mốc |
| 3 | Nhân viên CSKH 1 (Chính) | `Sales User` | Cá nhân (`self`), chỉ PII hồ sơ sở hữu | `[Để trống]` | `[Để trống]` | `[Nhóm trực thuộc]` | Tự thêm SĐT, nhập file `self_sourced`, thực hiện Kịch bản 1–4, là Người A trong Kịch bản 5 |
| 4 | Nhân viên CSKH 2 (Phối hợp nhận chuyển giao / kiểm trùng) | `Sales User` | Cá nhân (`self`), chỉ PII hồ sơ sở hữu | `[Để trống]` | `[Để trống]` | `[Nhóm trực thuộc]` | Kiểm thử chặn trùng SĐT của người khác (`protected_other`), là Người B nhận bàn giao trong Kịch bản 5 |
| 5 | Ban Giám đốc (Xem báo cáo) | `CSKH BOD Viewer` | Toàn hệ thống đọc (`all`), **0 PII** | `[Để trống]` | `[Để trống]` | `[Không yêu cầu]` | Kiểm chứng báo cáo tổng hợp và xác nhận ẩn 100% PII |
| 6 | Kỹ thuật / QA giám sát | Điều phối kỹ thuật | Theo dõi log, backup, hiệu năng | `[Để trống]` | `[Không dùng tài khoản kinh doanh]` | `—` | Thu thập lỗi hệ thống, kiểm tra background worker, đối soát backup |
