# Mẫu tổng hợp kết quả thí điểm NT22 — CRM Marketing / CSKH

> **Hồ sơ lịch sử.** Tham chiếu [quy trình bàn giao hiện hành](../../../README.md#quy-trình-bàn-giao-hiện-hành).

> **Lưu ý quan trọng:** Biểu mẫu này là **khung tổng hợp nghiệm thu trống**. Mọi con số, ngày tháng, danh tính người ký và kết luận Go / No-Go chỉ được điền **sau khi đợt thí điểm NT22 kết thúc thực tế**, dựa trên bằng chứng đối soát từ hệ thống thật.

---

## 1. Thông tin chung đợt thí điểm

| Trường thông tin | Giá trị thực tế (Điền khi mở / chốt thí điểm) |
| :--- | :--- |
| **Mã đợt thí điểm** | `[VD: PILOT-NT22-YYYYMMDD]` |
| **Thời gian thực hiện** | Từ ngày `[YYYY-MM-DD]` đến ngày `[YYYY-MM-DD]` (Múi giờ `Asia/Ho_Chi_Minh`) |
| **Môi trường & URL vận hành** | `[Tên môi trường / URL]` |
| **Phiên bản phần mềm (Commit SHA / Image Digest)** | `[Để trống]` |
| **Phạm vi dữ liệu thật sử dụng** | `[Mô tả nguồn dữ liệu, khoảng số lượng hồ sơ/file mẫu — không chứa PII nhạy cảm]` |
| **Số lượng người tham gia thực tế** | Admin: `[__]` \| Quản lý/Team Lead: `[__]` \| CSKH: `[__]` \| BOD Viewer: `[__]` |
| **Mã bản Backup trước & sau thí điểm** | Trước: `[Backup ID]` \| Sau: `[Backup ID]` |

---

## 2. Xác nhận điều kiện tiên quyết trước ngày mở thí điểm

> **Chặn mở thí điểm:** Chỉ mở phiên **NT22** trên môi trường được T0/Owner cấp phép, đã xác minh runtime chạy đúng **App SHA `c23c196ee2f5b411683bff55a272d1689451d97e`** (baseline đã kiểm định `NT06`, `NT20`, `NT21` cùng hai finding `F-NT22-PREP-01`, `F-NT22-PREP-02` tại **Run ID `46795411696`** — xem [05-doi-chieu-sai-lech-ui-api-va-ban-giao-t0-t1b.md](./05-doi-chieu-sai-lech-ui-api-va-ban-giao-t0-t1b.md)), và đã hoàn tất đủ các đầu vào vận hành bên dưới. Giữ trống các ô kết quả cho tới khi mở/chốt biên bản thực tế.

| Cổng bắt buộc | Kết quả (`Đạt` / `Không đạt`) | Run ID / Tham chiếu bằng chứng | Ghi chú |
| :--- | :---: | :--- | :--- |
| **NT06** — Chống trùng & race condition khi thao tác/nhập song song *(đối chiếu App SHA `c23c196ee2f5b411683bff55a272d1689451d97e` / Run ID `46795411696`)* | `[ ]` | `[Để trống]` | `[Để trống]` |
| **NT20** — Kiểm thử tải & hiệu năng (`p95 <= 3s / 5s`, `bench worker`/`schedule`) *(đối chiếu App SHA `c23c196ee2f5b411683bff55a272d1689451d97e` / Run ID `46795411696`)* | `[ ]` | `[Để trống]` | `[Để trống]` |
| **NT21** — Diễn tập backup kèm tệp → restore sạch → migrate lặp & RBAC (`0` skip) *(đối chiếu App SHA `c23c196ee2f5b411683bff55a272d1689451d97e` / Run ID `46795411696`)* | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Hai finding `F-NT22-PREP-01` & `F-NT22-PREP-02`** — Đã được kiểm định kỹ thuật trên **App SHA `c23c196ee2f5b411683bff55a272d1689451d97e`** và **Run ID `46795411696`** ([05-doi-chieu-sai-lech-ui-api-va-ban-giao-t0-t1b.md](./05-doi-chieu-sai-lech-ui-api-va-ban-giao-t0-t1b.md)); xác nhận môi trường/URL được cấp phép đang chạy đúng SHA | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Đầu vào vận hành trước pilot** — Đã có đủ: (1) môi trường/URL & xác minh runtime đúng SHA, (2) cấu hình §14, (3) danh sách người tham gia & lịch, (4) bộ file mẫu thực tế, (5) Snapshot Backup trước pilot | `[ ]` | `[Để trống]` | `[Để trống]` |

---

## 3. Tổng hợp kết quả thực hiện kịch bản bắt buộc NT22 & kiểm soát

| Hạng mục kiểm chứng | Số lượt / ca thực hiện | Kết quả (`Đạt` / `Không đạt`) | Mã lỗi liên quan (nếu có) | Nhận xét |
| :--- | :---: | :---: | :--- | :--- |
| **Kịch bản 1:** Không nghe máy → Hẹn gọi lại (`no_answer` + `callback`) | `[___]` | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Kịch bản 2:** Phỏng vấn dời lịch & `no_show` (không đếm trùng, không cộng PV thực tế) | `[___]` | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Kịch bản 3:** Hẹn nhận việc nhưng không đến (`no_show` — không cộng nhận việc thực tế) | `[___]` | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Kịch bản 4:** Nhận việc → Xác nhận 7 ngày (chưa đạt) → Xác nhận 8 ngày (`>=8` đạt) → Nghỉ việc → Mở đợt chăm sóc lại / Đổi đơn vị | `[___]` | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Kịch bản 5:** Chuyển người phụ trách giữa quá trình (ẩn PII người cũ, giữ quy công lịch sử `owner_at_placement` / `performed_by`) | `[___]` | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Nhập file `.xlsx`/`.xls`/`.csv`:** đa sheet, tiêu đề/không tiêu đề, cảnh báo CCCD, đối soát 4 bộ đếm, tải dòng lỗi & duyệt xung đột SĐT | `[___]` | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Phân quyền 4 vai trò & `CSKH BOD Viewer` 0 PII:** kiểm tra chặn `403`, `protected_other`, ẩn PII chéo phạm vi, BOD không thấy PII trên UI/Excel | `[___]` | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Hiệu chỉnh log, điều chỉnh mốc & mở lại DNC:** đúng thẩm quyền, bất biến lịch sử, bắt buộc lý do | `[___]` | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Tiến trình nền nhắc lịch thực tế:** nhắc `+1/+3/+7` ngày làm việc & nhắc đến hạn kiểm mốc 8 ngày | `[___]` | `[ ]` | `[Để trống]` | `[Để trống]` |

---

## 4. Bảng đối soát số liệu cuối kỳ (1:1 & Cohort giữ chân)

### 4.1. Đối soát nhất quán trên cùng bộ lọc chuẩn (Ghi rõ bộ lọc đã chọn: `[Khoảng ngày / Nguồn / Nhân viên / ... ]`)

| Chỉ số đối chiếu | Thẻ / Bảng `/cskh` | Danh sách chi tiết (`Drilldown`) | File Excel `.xlsx` xuất ra | Chênh lệch (Bắt buộc `= 0`) | Đạt? |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Tổng SĐT được giao / trong kỳ** | `[___]` | `[___]` | `[___]` | `[___]` | `[ ]` |
| **SĐT đã liên hệ** | `[___]` | `[___]` | `[___]` | `[___]` | `[ ]` |
| **Tổng lượt chăm sóc đã ghi nhận** | `[___]` | `[___]` | `[___]` | `[___]` | `[ ]` |
| **Hẹn phỏng vấn** | `[___]` | `[___]` | `[___]` | `[___]` | `[ ]` |
| **Phỏng vấn thực tế** | `[___]` | `[___]` | `[___]` | `[___]` | `[ ]` |
| **Hẹn nhận việc** | `[___]` | `[___]` | `[___]` | `[___]` | `[ ]` |
| **Đã đi làm nhận việc thực tế (`N`)** | `[___]` | `[___]` | `[___]` | `[___]` | `[ ]` |
| **Đã đạt mốc Trên 7 ngày (`>= 8` ngày công xác nhận)** | `[___]` | `[___]` | `[___]` | `[___]` | `[ ]` |
| **Đã nghỉ có thể chăm sóc lại** | `[___]` | `[___]` | `[___]` | `[___]` | `[ ]` |

### 4.2. Đối soát phương trình Cohort giữ chân & quy tắc hiển thị tỷ lệ

| Thành phần Cohort / Quy tắc hiển thị | Số lượng / Giá trị quan sát được | Trạng thái (`Đạt` / `Không đạt`) | Ghi chú |
| :--- | :---: | :---: | :--- |
| **Nhóm A** — Đã xác nhận đạt trên 7 ngày (`>= 8` ngày thực tế) | `[___]` | `—` | `[Để trống]` |
| **Nhóm B** — Đã nghỉ trước mốc trên 7 ngày (đã có kết luận) | `[___]` | `—` | `[Để trống]` |
| **Nhóm C** — Đang làm, chưa tới hạn kiểm tra mốc | `[___]` | `—` | `[Để trống]` |
| **Nhóm D** — Đã tới hạn / nghỉ chưa rõ số ngày, chưa xác minh mốc | `[___]` | `—` | `[Để trống]` |
| **Tổng `A + B + C + D` vs Tổng nhận việc thực tế (`N`)** | `[___]` vs `[___]` | `[ ]` | Bắt buộc bằng nhau tuyệt đối (`A + B + C + D = N`) |
| **Kiểm tra bộ lọc có mẫu số `= 0`** | Hiển thị: `[Để trống]` | `[ ]` | Bắt buộc hiển thị `"Chưa xác định"` |
| **Kiểm tra tỷ lệ khi `C + D > 0`** | Nhãn hiển thị: `[Để trống]` | `[ ]` | Bắt buộc có nhãn `"Tạm tính"` |

---

## 5. Tổng hợp lỗi phát sinh & phản hồi nhân viên

| Nhóm ghi nhận | Tổng phát sinh | Đã sửa & kiểm lại đạt | Còn mở | Điều kiện ngưỡng theo §13 Kế hoạch |
| :--- | :---: | :---: | :---: | :--- |
| **Lỗi S0 (Nghiêm trọng / Blocker)** | `[___]` | `[___]` | `[___]` | Bắt buộc còn mở `= 0` |
| **Lỗi S1 (Cao / Chặn luồng chính)** | `[___]` | `[___]` | `[___]` | Bắt buộc còn mở `= 0` |
| **Lỗi S2 (Trung bình)** | `[___]` | `[___]` | `[___]` | Đã có kế hoạch xử lý / chấp nhận rủi ro |
| **Lỗi S3 (Thấp / UI-UX & Góp ý)** | `[___]` | `[___]` | `[___]` | Tổng hợp vào lộ trình cải tiến |

- **Số phiếu góp ý trải nghiệm nhân viên đã thu thập (Mẫu B):** `[___]` phiếu.
- **Tóm tắt nhận xét chính về tốc độ phản hồi & mức độ dễ thao tác:** `[Để trống]`
- **Danh sách điều chỉnh cấu hình / nhãn / quy trình đề xuất trước khi mở rộng toàn đội:** `[Để trống]`

---

## 6. Kết luận nghiệm thu thí điểm NT22 & Khung xác nhận (Để trống)

### 6.1. Quyết định tổng kết

- `[ ]` **ĐẠT (GO)** — Đủ điều kiện nhân rộng vận hành (NT06, NT20, NT21 đạt; 5 kịch bản NT22 đạt; số liệu khớp 1:1; `0` lỗi S0/S1 còn mở).
- `[ ]` **ĐẠT CÓ ĐIỀU KIỆN (CONDITIONAL GO)** — Ghi rõ điều kiện và thời hạn khắc phục trước khi nhân rộng: `[Để trống]`.
- `[ ]` **CHƯA ĐẠT (NO-GO)** — Ghi rõ lý do dừng và hạng mục phải làm lại: `[Để trống]`.

### 6.2. Khung ký xác nhận của các bên tham gia thí điểm

| Vai trò xác nhận | Họ và tên | Kết luận đồng thuận | Chữ ký / Xác nhận | Ngày ký |
| :--- | :--- | :--- | :--- | :--- |
| **Quản lý Marketing / Trưởng nhóm CSKH** | `[Để trống]` | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Quản trị CRM (`CSKH CRM Admin`)** | `[Để trống]` | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Đại diện Nhân viên CSKH thí điểm** | `[Để trống]` | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Vận hành Kỹ thuật / QA** | `[Để trống]` | `[ ]` | `[Để trống]` | `[Để trống]` |
| **Ban Giám đốc / Chủ trì dự án** | `[Để trống]` | `[ ]` | `[Để trống]` | `[Để trống]` |
