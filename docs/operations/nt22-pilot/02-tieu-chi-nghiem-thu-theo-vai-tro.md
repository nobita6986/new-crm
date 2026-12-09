# Tiêu chí nghiệm thu theo vai trò — Thí điểm NT22

> **Hồ sơ lịch sử.** Tham chiếu [quy trình bàn giao hiện hành](../../../README.md#quy-trình-bàn-giao-hiện-hành).

> **Mục tiêu:** Quy định rõ ràng các tiêu chí Đạt / Không đạt cho từng vai trò khi nghiệm thu nghiệp vụ, số liệu và an toàn phân quyền trong đợt **thí điểm NT22**.
> **Quy ước:** Mỗi dòng chỉ đánh dấu `[ ] Đạt` hoặc `[ ] Không đạt` sau khi người đúng vai trò đã thao tác thực tế và đối chiếu trên giao diện `/cskh/*` + dữ liệu xuất ra.

---

## 1. Vai trò Nhân viên CSKH (`Sales User` — Phạm vi `self`, PII chỉ trên hồ sơ sở hữu)

### 1.1. Điều kiện nghiệm thu chức năng chính

| Mã TC | Nhóm nghiệp vụ | Thao tác thực hiện khi thí điểm | Tiêu chuẩn nghiệm thu (`Đạt` khi thỏa toàn bộ) | Kết quả (`Đạt`/`Lỗi`) | Bằng chứng / Mã hồ sơ |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **SU-01** | Truy cập đúng màn hình theo vai trò | Mở thanh điều hướng trên `/cskh` | Thấy và mở được: `/cskh` (chỉ số của bản thân), `/cskh/my-customers`, `/cskh/callbacks`, `/cskh/progress`, `/cskh/work-item` (hồ sơ sở hữu), `/cskh/import` (chế độ `self_sourced`) | `[ ]` | `[Để trống]` |
| **SU-02** | Tự thêm SĐT bảo hộ & lọc trùng | Nhập SĐT mới tại `/cskh/my-customers`, sau đó nhập lại đúng SĐT của **Nhân viên B** | SĐT mới tạo được hồ sơ/đợt bảo hộ; SĐT của người khác bị chặn theo trạng thái `protected_other` và hiển thị **0 PII** (không lộ tên, lịch sử gọi hay đơn vị đang tư vấn của người khác) | `[ ]` | `[Để trống]` |
| **SU-03** | Nhập file từ Excel/CSV cá nhân | Vào `/cskh/import` tải file mẫu nguồn tự khai thác | Chọn được sheet, dòng tiêu đề (hoặc không tiêu đề), cảnh báo cột `CCCD`/`Mã NV` dễ nhầm SĐT, khớp `1:1` bốn bộ đếm kết quả và tải được file `.xlsx` dòng lỗi | `[ ]` | `[Để trống]` |
| **SU-04** | Ghi nhận liên hệ & đặt lịch gọi lại | Vào `/cskh/work-item` ghi kết quả `Không nghe máy`, `Máy bận`, `Có quan tâm` và đặt lịch gọi lại | Lịch sử giữ bất biến (append-only, không ghi đè lần trước); tổng lượt chăm sóc và lượt kết nối cập nhật đúng theo loại kết quả; lịch hẹn xuất hiện ở `/cskh/callbacks` | `[ ]` | `[Để trống]` |
| **SU-05** | Cập nhật KCN & tách biệt ngày | Thao tác phỏng vấn (Mục A) & nhận việc (Mục B) | Tách biệt rõ 3 lớp thông tin: **Ngày dự kiến**, **Ngày thực tế** (không cho nhập ngày tương lai `> hôm nay`), **Số ngày đã xác nhận**; dời lịch / `no_show` không cộng nhầm thành lượt phỏng vấn/nhận việc thực tế | `[ ]` | `[Để trống]` |
| **SU-06** | Xác nhận 7 ngày vs `>= 8` ngày & nghỉ việc | Xác nhận `7` ngày thực tế, rồi nâng lên `8` ngày có căn cứ; thử ca nghỉ việc & mở đợt chăm sóc lại | Tại `7` ngày hiện cảnh báo chưa đạt mốc `Trên 7 ngày`; chỉ khi đủ `>= 8` ngày thực tế có nguồn/căn cứ mới tính đạt 1 mốc; mở đợt mới trả `Số ngày xác nhận = 0` và giữ nguyên lịch sử đợt cũ | `[ ]` | `[Để trống]` |
| **SU-07** | Gửi yêu cầu hiệu chỉnh / vô hiệu | Bấm `Yêu cầu hiệu chỉnh / vô hiệu` trên một lần liên hệ ghi nhầm | Gửi thành công trạng thái chờ duyệt kèm lý do; bản ghi gốc vẫn nằm trong dòng thời gian lịch sử, không tự sửa đè trực tiếp | `[ ]` | `[Để trống]` |
| **SU-08** | Xuất Excel theo phạm vi cá nhân | Xuất file `.xlsx` từ `/cskh` hoặc màn hình đang lọc | Chỉ xuất được các hồ sơ thuộc quyền `self` theo đúng bộ lọc đang mở trên màn hình; số dòng khớp 1:1 | `[ ]` | `[Để trống]` |

### 1.2. Kiểm thử chặn quyền bắt buộc đối với Nhân viên CSKH (`Negative Tests`)

| Mã TC | Hành vi bị cấm | Cách kiểm chứng | Kết quả bắt buộc | Kết quả (`Đạt`/`Lỗi`) |
| :--- | :--- | :--- | :--- | :---: |
| **SU-NEG-01** | Truy cập màn hình quản trị | Nhập trực tiếp URL `/cskh/pool`, `/cskh/campaigns`, `/cskh/dashboard`, `/cskh/settings` | Hệ thống từ chối (`403`), không lộ dữ liệu quản trị | `[ ]` |
| **SU-NEG-02** | Tự duyệt hiệu chỉnh / tự điều chỉnh mốc | Thử tự duyệt yêu cầu hiệu chỉnh hoặc điều chỉnh mốc quản trị trên hồ sơ của mình | Bị chặn quyền, bắt buộc Quản lý hoặc Admin duyệt | `[ ]` |
| **SU-NEG-03** | Chuyển quyền sở hữu / mở lại DNC | Thử chuyển sở hữu hồ sơ cho người khác hoặc mở lại hồ sơ đã đánh dấu `Không liên hệ nữa` | Không có quyền thực hiện (`CSKH CRM Admin` / phạm vi quản lý mới được phép theo phân quyền) | `[ ]` |
| **SU-NEG-04** | Xem PII sau khi đã bàn giao cho người khác | Mở lại hồ sơ đã chuyển sang Nhân viên B trong Kịch bản 5 | PII của đợt đã bàn giao bị che/ẩn khỏi Nhân viên A; Nhân viên A không sửa tiếp được đợt của B | `[ ]` |

---

## 2. Vai trò Quản lý Marketing / Trưởng nhóm CSKH (`Sales Manager` + `CRM Sales Hierarchy`)

> **Điều kiện cấu hình tiên quyết:** Tài khoản `Sales Manager` **phải gắn đúng nút nhóm đang bật (`enabled = 1`) trong `CRM Sales Hierarchy`**. Nếu chưa gắn nút nhóm hoặc nút nhóm bị tắt, hệ thống tự hạ về `self` (fail-closed).

| Mã TC | Nhóm nghiệp vụ | Thao tác thực hiện khi thí điểm | Tiêu chuẩn nghiệm thu (`Đạt` khi thỏa toàn bộ) | Kết quả (`Đạt`/`Lỗi`) | Bằng chứng / Ghi chú |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **SM-01** | Phạm vi giám sát toàn đội (`team`) | Mở `/cskh`, `/cskh/my-customers`, `/cskh/callbacks`, `/cskh/progress` | Xem đầy đủ dữ liệu và PII của nhân viên trong nhánh `CRM Sales Hierarchy` mình quản lý; không thấy PII của nhóm ngoài phạm vi | `[ ]` | `[Để trống]` |
| **SM-02** | Fail-closed & ẩn PII sau bàn giao | (a) Kiểm thử tài khoản thiếu nút nhóm (trước/ngoài ca chính); (b) Xem hồ sơ đã bàn giao chéo phạm vi | Thiếu nút nhóm bị hạ về `self`; hồ sơ đã chuyển ra khỏi phạm vi hiển thị thông báo ẩn PII (`[Đã ẩn PII sau bàn giao]`) | `[ ]` | `[Để trống]` |
| **SM-03** | Bộ lọc 7 chiều, danh sách chi tiết & Excel | Thử lọc theo thời gian (`Hôm nay / 7 ngày / 30 ngày / Tất cả`), nhân viên, nguồn, chiến dịch, CTV, đơn vị tiếp nhận; bấm vào số KPI rồi xuất `.xlsx` | Bộ lọc giữ nguyên khi chuyển/quay lại; danh sách chi tiết (`drilldown`) và file `.xlsx` xuất ra khớp **1:1** với con số trên thẻ và bảng nhân viên | `[ ]` | `[Để trống]` |
| **SM-04** | Duyệt Hàng chờ xung đột SĐT | Mở `/cskh/import` → Hàng chờ xử lý xung đột SĐT, xử lý ít nhất 1 ca trùng từ file nhập | Duyệt gán chủ sở hữu / giải quyết xung đột thành công; có dấu vết người duyệt và thời điểm; không phát sinh 2 đợt active song song cho cùng SĐT | `[ ]` | `[Để trống]` |
| **SM-05** | Duyệt hiệu chỉnh log & điều chỉnh mốc | Duyệt `Yêu cầu hiệu chỉnh / vô hiệu` của nhân viên và thực hiện `Điều chỉnh mốc` kèm lý do | Yêu cầu hiệu chỉnh cập nhật đúng vào thống kê sau duyệt; điều chỉnh mốc bắt buộc nhập lý do mới lưu được | `[ ]` | `[Để trống]` |
| **SM-06** | Chuyển người phụ trách trong nhóm & quy công KPI | (a) Theo Kế hoạch §3.2 & `NT08`, `Sales Manager` thực hiện **Chuyển người phụ trách** giữa 2 nhân viên trong nhánh `CRM Sales Hierarchy` hợp lệ kèm lý do (và thử chuyển ra ngoài nhóm / phân công hồ sơ `queued` để kiểm tra bị chặn); (b) Kiểm tra bảng nhân viên & Cohort `A+B+C+D=N` | Chuyển thành công trong nhóm (bao gồm `CRM Task` đang mở + lịch hẹn `pending`), chặn `403` ngoài nhóm và chặn hồ sơ `queued`; không được phép `Thu hồi` về kho chung; quy công giữ nguyên `owner_at_placement`, `performed_by`, `result_owner` | `[ ]` | `[Để trống]` |
| **SM-07** | Giới hạn quyền quản trị hệ thống | Thử sửa cấu hình trên `/cskh/settings`, tạo/phân phối trên `/cskh/campaigns` hoặc `Thu hồi` hồ sơ về kho `/cskh/pool` | Chỉ được xem đọc (read-only) ở những mục mở xem, bị chặn mọi thao tác thay đổi cấu hình hệ thống và thu hồi kho (`CSKH CRM Admin` only) | `[ ]` | `[Để trống]` |

---

## 3. Vai trò Quản trị CRM / Hệ thống (`CSKH CRM Admin` / `System Manager` — Phạm vi `system`)

| Mã TC | Nhóm nghiệp vụ | Thao tác thực hiện khi thí điểm | Tiêu chuẩn nghiệm thu (`Đạt` khi thỏa toàn bộ) | Kết quả (`Đạt`/`Lỗi`) | Bằng chứng / Ghi chú |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **AD-01** | Quản trị danh mục & chính sách | Cấu hình đầy đủ trên `/cskh/settings`: nguồn, lý do kết quả/dời lịch/nghỉ, Đơn vị tiếp nhận (`milestone_check_offset_days = 8`), CTV | Lưu và tải lại chuẩn xác; giao diện nhân viên phản ánh ngay danh mục vừa cập nhật | `[ ]` | `[Để trống]` |
| **AD-02** | Quản lý Kho & Chiến dịch phân công (`>= 8` ngày công) | Mở `/cskh/pool` và `/cskh/campaigns`, tạo chiến dịch và phân phối từ kho | Phân phối đúng nhân viên `Sales User` đang bật; kiểm chứng `F-NT22-PREP-01` (đã được kiểm định trên **App SHA `c23c196ee2f5b411683bff55a272d1689451d97e`** và **Run ID `46795411696`**): mặc định UI `target_workdays = 8` (`min = 8`), chặn `< 8` khi tạo mới/mở chu kỳ mới và giữ nguyên hiển thị lịch sử chiến dịch legacy `< 8` | `[ ]` | `[Để trống]` |
| **AD-03** | Quản lý `CRM Sales Hierarchy`, chuyển phụ trách & thu hồi kho | Gắn nhân viên/trưởng nhóm vào cây phân cấp; thực hiện **Chuyển người phụ trách** toàn hệ thống và **Thu hồi** về kho kèm lý do | Kiểm chứng `F-NT22-PREP-02` (đã được kiểm định trên **App SHA `c23c196ee2f5b411683bff55a272d1689451d97e`** và **Run ID `46795411696`**): chuyển giao `CRM Task` đang mở và lịch phỏng vấn/nhận việc `pending` sang người mới, ghi đủ lịch sử chuyển giao, người cũ mất PII; phân công hồ sơ `queued` và **Thu hồi về kho** chỉ `CSKH CRM Admin` thực hiện được | `[ ]` | `[Để trống]` |
| **AD-04** | Mở khóa DNC (`do_not_contact`) có kiểm soát | Thực hiện mở lại 1 hồ sơ đang bị đánh dấu `Không liên hệ nữa` kèm lý do | Chỉ `CSKH CRM Admin` thực hiện được; bắt buộc lý do; ghi nhật ký kiểm toán đầy đủ | `[ ]` | `[Để trống]` |
| **AD-05** | Toàn vẹn Excel & Nhật ký kiểm toán | Kiểm tra file `.xlsx` chứa chuỗi mở đầu `=`, `+`, `-`, `@` và kiểm tra log thao tác | Ký tự nguy hiểm được trung hòa an toàn trong Excel; lịch sử liên hệ, chuyển giao, hiệu chỉnh và điều chỉnh mốc không bị xóa hoặc sửa âm thầm | `[ ]` | `[Để trống]` |

---

## 4. Vai trò Ban Giám đốc (`CSKH BOD Viewer` — Phạm vi `all`, **0 PII**)

| Mã TC | Nhóm nghiệp vụ | Thao tác thực hiện khi thí điểm | Tiêu chuẩn nghiệm thu (`Đạt` khi thỏa toàn bộ) | Kết quả (`Đạt`/`Lỗi`) | Bằng chứng / Ghi chú |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **BOD-01** | Truy cập báo cáo tổng quan đọc | Đăng nhập mở `/cskh`, `/cskh/progress`, `/cskh/dashboard`, `/cskh/pool`, `/cskh/campaigns` | Mở được bình thường; thanh điều hướng và trang không hiển thị chức năng thêm SĐT, nhập file hay ghi nhận chăm sóc | `[ ]` | `[Để trống]` |
| **BOD-02** | Kiểm chứng **0 PII tuyệt đối** trên UI | Kiểm tra 6 thẻ, bảng nhân viên, danh sách chi tiết (`drilldown`), ngăn kéo hồ sơ (nếu mở được) | Tuyệt đối **không** hiển thị họ tên thật đầy đủ hay SĐT chưa che của người lao động | `[ ]` | `[Để trống]` |
| **BOD-03** | Kiểm chứng chặn tuyến & xuất PII | Thử vào `/cskh/callbacks`, `/cskh/import`, hoặc bấm xuất Excel chứa PII / gọi API ghi | Bị chặn `403` ở các trang tác nghiệp/nhập liệu; không thể tải về file Excel có danh sách PII | `[ ]` | `[Để trống]` |
| **BOD-04** | Minh bạch chỉ số kinh doanh & Cohort | Kiểm tra bộ lọc hôm nay không có dữ liệu (`mẫu số = 0`), kiểm tra tỷ lệ giữ chân có `C + D > 0` và bảng tổng hợp 4 nguồn | Mẫu số `0` hiển thị `"Chưa xác định"` (không hiện `0%` giả); tỷ lệ chưa chốt có nhãn `"Tạm tính"`; phương trình `A + B + C + D = N` cân bằng chính xác | `[ ]` | `[Để trống]` |

---

## 5. Xác nhận phối hợp Vận hành / Kỹ thuật cho cổng trước NT22

| Mã xác minh | Hạng mục kỹ thuật bắt buộc | Tiêu chuẩn | Trạng thái | Ghi chú |
| :--- | :--- | :--- | :---: | :--- |
| **OPS-01** | Đối chiếu cổng kỹ thuật trước mở thí điểm (`NT06`, `NT20`, `NT21`, `F-NT22-PREP-01`, `F-NT22-PREP-02`) | Đối chiếu bằng chứng kiểm định kỹ thuật trên **App SHA `c23c196ee2f5b411683bff55a272d1689451d97e`** và **Run ID `46795411696`**, đồng thời xác nhận môi trường/URL pilot đang chạy đúng SHA này | `[ ]` | `[Để trống]` |
| **OPS-02** | Tiến trình nền & nhắc lịch thực tế | `bench worker` và `bench schedule` chạy liên tục trong suốt thời gian thí điểm, sinh đúng nhắc việc `+1/+3/+7` và đến hạn mốc 8 ngày | `[ ]` | `[Để trống]` |
| **OPS-03** | Sao lưu trước & sau thí điểm | Có ít nhất 01 bản backup trước ngày mở và 01 bản backup sau ngày chốt thí điểm | `[ ]` | `[Để trống]` |
