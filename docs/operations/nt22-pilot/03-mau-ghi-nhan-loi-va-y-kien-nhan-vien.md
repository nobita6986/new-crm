# Mẫu ghi nhận lỗi và ý kiến nhân viên — Thí điểm NT22

> **Hồ sơ lịch sử.** Tham chiếu [quy trình bàn giao hiện hành](../../../README.md#quy-trình-bàn-giao-hiện-hành).

> **Hướng dẫn sử dụng:** Khi gặp bất kỳ lỗi thao tác, sai lệch số liệu, trục trặc phân quyền hoặc vướng mắc trải nghiệm trong quá trình chạy thí điểm NT22, nhân viên CSKH / Quản lý ghi trực tiếp vào **Mẫu A** (Lỗi / Sai lệch) và **Mẫu B** (Ý kiến trải nghiệm).
> **Lưu ý bảo mật dữ liệu:** Khi chia sẻ nhật ký ra ngoài phạm vi xử lý nội bộ, **không dán nguyên văn SĐT/CCCD thật của người lao động** — dùng `Mã Work Item / Batch ID / 4 số cuối SĐT` để tham chiếu.

---

## 1. Quy ước phân loại mức độ lỗi (Theo §13 Kế hoạch)

| Mức độ | Tên gọi | Tiêu chí phân loại | Yêu cầu xử lý trước khi chốt thí điểm |
| :---: | :--- | :--- | :--- |
| **S0** | **Nghiêm trọng (Blocker)** | Lộ PII sai vai trò (lộ cho `CSKH BOD Viewer` hoặc chéo nhân viên/nhóm ngoài phạm vi); mất hoặc nhân bản trùng SĐT vượt qua bảo hộ; sai logic cốt lõi mốc `>= 8 ngày`, Cohort `A+B+C+D=N` hoặc cộng nhầm `no_show`; mất dữ liệu. | **Chặn tuyệt đối (`0` lỗi mở mới được Go-Live)** — Dừng ca lỗi, báo Kỹ thuật xử lý ngay. |
| **S1** | **Cao (Major)** | Kẹt một trong 5 kịch bản bắt buộc NT22; lệch số liệu giữa thẻ KPI – bảng nhân viên – danh sách chi tiết – Excel; lỗi nhập/xuất file mẫu thực tế; phản hồi chậm vượt mục tiêu (`> 3s` thao tác thường hoặc `> 5s` báo cáo/nhập-xuất); lịch nhắc việc không chạy. | **Bắt buộc khắc phục & kiểm lại đạt (`0` lỗi S1 còn mở theo §13)**. |
| **S2** | **Trung bình (Minor)** | Vướng mắc có cách xử lý tạm an toàn; thông báo cảnh báo chưa đủ rõ; lỗi nhỏ không làm sai số liệu hoặc phân quyền. | Chốt lịch sửa trước hoặc ngay sau nghiệm thu tùy quyết định Chủ trì. |
| **S3** | **Thấp (UI/UX & Góp ý)** | Đề xuất đổi câu chữ, bố cục bảng/nút, sắp xếp cột, cải tiến thao tác nhanh cho nhân viên CSKH. | Tổng hợp đưa vào danh sách tối ưu sau thí điểm. |

---

## 2. Mẫu A — Nhật ký tổng hợp lỗi kỹ thuật & sai lệch nghiệp vụ (Để trống để điền)

| Mã lỗi | Ngày giờ phát hiện | Người báo & Vai trò | Màn hình `/cskh/...` | Kịch bản / Luồng liên quan | Mô tả ngắn vấn đề (Thực tế vs Kỳ vọng) | Mức độ (`S0`/`S1`/`S2`/`S3`) | Mã lỗi hệ thống / Work Item / Batch ID | Người xử lý | Trạng thái (`Mở`/`Đang sửa`/`Đã kiểm lại`) | Ngày đóng |
| :--- | :--- | :--- | :--- | :--- | :--- | :---: | :--- | :--- | :--- | :--- |
| `ERR-001` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[ ]` | `[Để trống]` | `[Để trống]` | `[ ]` | `[Để trống]` |
| `ERR-002` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[ ]` | `[Để trống]` | `[Để trống]` | `[ ]` | `[Để trống]` |
| `ERR-003` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[ ]` | `[Để trống]` | `[Để trống]` | `[ ]` | `[Để trống]` |
| `ERR-004` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[ ]` | `[Để trống]` | `[Để trống]` | `[ ]` | `[Để trống]` |
| `ERR-005` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[Để trống]` | `[ ]` | `[Để trống]` | `[Để trống]` | `[ ]` | `[Để trống]` |

### Phiếu mô tả chi tiết lỗi (Nhân bản cho mỗi lỗi mức `S0` / `S1`)

```markdown
- Mã lỗi: ERR-[___] | Mức độ: [ ] S0  [ ] S1  [ ] S2  [ ] S3
- Thời điểm xảy ra: [YYYY-MM-DD HH:mm] (Asia/Ho_Chi_Minh)
- Tài khoản & Vai trò gặp lỗi: [Tên tài khoản] — [ ] CSKH CRM Admin  [ ] Sales Manager  [ ] Sales User  [ ] CSKH BOD Viewer
- Đường dẫn màn hình: [/cskh/...]
- Bộ lọc đang áp dụng (nếu có): [Khoảng thời gian / Nguồn / Nhân viên / Chiến dịch / CTV / Đơn vị tiếp nhận]
- Mã tham chiếu (không dán PII đầy đủ): [Work Item ID / Batch ID / Tên file mẫu / 4 số cuối]
- Các bước tái hiện:
  1. [...]
  2. [...]
  3. [...]
- Kết quả thực tế (kèm thông báo lỗi chính xác trên màn hình nếu có): [...]
- Kết quả kỳ vọng theo Kế hoạch / Nghiệp vụ: [...]
- Tệp đính kèm / Ảnh chụp màn hình: [Tên tệp đính kèm]
- Kết quả kiểm tra lại sau khi sửa: [ ] Đạt  [ ] Chưa đạt — Người kiểm lại: [...] — Ngày: [...]
```

---

## 3. Mẫu B — Phiếu ghi nhận ý kiến & trải nghiệm nhân viên thí điểm

> Mỗi nhân viên CSKH, Quản lý/Trưởng nhóm, Quản trị CRM hoặc đại diện BOD tham gia thí điểm điền 01 phiếu khi kết thúc đợt thí điểm (hoặc bổ sung giữa kỳ).

### B1. Thông tin người góp ý (Điền khi thực hiện)

- **Họ tên / Tài khoản:** `[Để trống]`
- **Vai trò sử dụng trong thí điểm:** `[ ] Nhân viên CSKH` | `[ ] Quản lý / Trưởng nhóm` | `[ ] Quản trị CRM` | `[ ] Ban Giám đốc`
- **Số ngày trực tiếp thao tác trong thí điểm:** `[___] ngày`

### B2. Đánh giá từng màn hình & cảm nhận thao tác (Để trống đánh dấu)

| Màn hình / Quy trình | Mức độ dễ hiểu & dễ thao tác (`1–5`) | Tốc độ phản hồi cảm nhận | Điểm còn vướng / Dễ thao tác nhầm | Đề xuất chỉnh sửa cụ thể |
| :--- | :---: | :--- | :--- | :--- |
| **`/cskh`** (Tổng quan, bộ lọc nhanh, bảng CSKH, phễu, xuất Excel) | `[ ] / 5` | `[ ] Nhanh (<=3s)  [ ] Hơi chậm  [ ] Chậm (>5s)` | `[Để trống]` | `[Để trống]` |
| **`/cskh/my-customers`** (Tự thêm SĐT, kiểm trùng, danh sách phụ trách) | `[ ] / 5` | `[ ] Nhanh  [ ] Hơi chậm  [ ] Chậm` | `[Để trống]` | `[Để trống]` |
| **`/cskh/work-item`** (Hồ sơ, ghi lần liên hệ, tách 3 ngày, cập nhật KCN 7 vs `>=8` ngày) | `[ ] / 5` | `[ ] Nhanh  [ ] Hơi chậm  [ ] Chậm` | `[Để trống]` | `[Để trống]` |
| **`/cskh/callbacks`** (Lịch gọi lại, nhắc `+1/+3/+7`, việc đến hạn/quá hạn) | `[ ] / 5` | `[ ] Nhanh  [ ] Hơi chậm  [ ] Chậm` | `[Để trống]` | `[Để trống]` |
| **`/cskh/progress`** (Theo dõi KCN, đi làm, đến hạn kiểm mốc) | `[ ] / 5` | `[ ] Nhanh  [ ] Hơi chậm  [ ] Chậm` | `[Để trống]` | `[Để trống]` |
| **`/cskh/import`** (Chọn sheet, dòng tiêu đề/không tiêu đề, cảnh báo CCCD, xung đột, tải dòng lỗi) | `[ ] / 5` | `[ ] Nhanh (<=5s)  [ ] Hơi chậm  [ ] Chậm` | `[Để trống]` | `[Để trống]` |
| **`/cskh/pool`, `/cskh/campaigns`, `/cskh/settings`** *(nếu có quyền)* | `[ ] / 5` | `[ ] Nhanh  [ ] Hơi chậm  [ ] Chậm` | `[Để trống]` | `[Để trống]` |

### B3. Câu hỏi trọng tâm về tính rõ ràng nghiệp vụ (Theo §13–§14 Kế hoạch)

1. Nhân viên CSKH có phân biệt rõ **Ghi nhận lần liên hệ** và **Cập nhật KCN** ngay từ lần đầu thao tác không? Nếu chưa, cần sửa nhãn ở đâu?
   → Trả lời: `[Để trống]`
2. Giao diện hồ sơ và bảng chỉ số có làm rõ được sự khác nhau giữa **Ngày dự kiến** – **Ngày thực tế** – **Số ngày đã xác nhận** và mốc **7 ngày (chưa đạt)** vs **>= 8 ngày (đạt mốc Trên 7 ngày)** không?
   → Trả lời: `[Để trống]`
3. Thao tác nào lặp lại nhiều lần khiến nhân viên mất nhiều thời gian nhất trong ca làm việc thực tế?
   → Trả lời: `[Để trống]`
4. Kiến nghị bổ sung/điều chỉnh quy tắc nghiệp vụ hoặc biểu mẫu trước khi triển khai toàn phòng ban:
   → Trả lời: `[Để trống]`
