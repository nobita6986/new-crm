# Áp dụng kế hoạch CRM Marketing và chăm sóc người lao động

Ngày áp dụng: 29/11/2026. Nguồn nghiệp vụ: kế hoạch phiên bản 1.0 ngày 28/11/2026 do người dùng cung cấp, lưu nguyên bản tại [source-plan-20261128.txt](source-plan-20261128.txt). Nhánh triển khai: `codex/marketing-plan-20261129`, nền `8eb93881b25ed01a397e760d32dfac11c1eb0cbb`.

## Quyết định tích hợp

Một ứng dụng web CSKH trên Frappe CRM + `crm_cskh`, cùng MariaDB và hệ thống queue/scheduler hiện có. Tái sử dụng đăng nhập, role/hierarchy, `CRM Lead`, identity index, active claim, Work Item, assignment history, Contact Attempt, CRM Task, audit và cơ chế import preview/confirm. Các chức năng mới là phần mở rộng của CRM, không hình thành backend hoặc cơ sở dữ liệu thứ hai.

Phần công nghệ Next.js/PostgreSQL trong mục 10.4 của nguồn là phương án đề xuất cho dự án mới; áp dụng cùng nguyên tắc quyền máy chủ, transaction và constraint trên Frappe/MariaDB để tận dụng nền hiện hữu theo chỉ thị người dùng.

## Phạm vi được áp dụng

- Nguồn Facebook Ads, TikTok Ads, CTV giới thiệu và chăm sóc lại; giữ nguồn tiếp nhận gốc riêng với nguồn từng đợt.
- Import file có xem trước, lựa chọn sheet/cột/dòng tiêu đề, xử lý trùng/xung đột, kết quả từng dòng, retry an toàn và quyền dữ liệu.
- Hồ sơ người lao động có ID cố định; số điện thoại là thông tin liên hệ và tín hiệu kiểm trùng, không mặc định là danh tính tuyệt đối.
- Một đợt chăm sóc active cho mỗi người, owner hoặc hàng đợi chưa phân công; tuyển lại có chủ đích và lịch sử riêng.
- Lịch phỏng vấn và lịch hẹn nhận việc tách riêng với lần nhận việc thực tế. Dời cùng lịch không tạo thêm thành tích.
- Xác nhận số ngày thực tế là snapshot có ngày kiểm tra, nguồn/người xác nhận và căn cứ. Bản đầu xử lý số ngày nguyên; quy ước ca/nửa ngày phải được chốt trước vận hành tương ứng.
- Mốc trên 7 ngày chỉ tạo khi số ngày hợp lệ lớn hơn 7 và đủ điều kiện xác nhận; 7 không đạt, 8 có thể đạt. Nhắc +1/+3/+7 là lịch chăm sóc đề xuất, không tự tăng số ngày hoặc tự xác nhận mốc.
- Nghỉ việc, tuyển lại/chuyển đơn vị giữ từng lần nhận việc và attribution lịch sử; không cộng dồn ngày giữa các lần.
- Báo cáo hoạt động riêng với cohort nhận việc; cohort có bốn nhóm A/B/C/D và danh sách cấu thành, mẫu số 0 hiển thị chưa xác định.
- Export có quyền, bộ lọc và audit; xử lý nội dung có thể trở thành công thức khi mở bảng tính.

## Chuyển tiếp dữ liệu và hành vi cũ

Source nền có luồng `completed_7_days` đóng Work Item khi đủ 7 và thao tác tăng ngày. Luồng đó không đáp ứng định nghĩa mới. Chặn việc công nhận mốc mới bằng outcome nhập tay/đếm ngày lịch; giao diện phải dùng xác nhận có căn cứ. Dữ liệu hoàn thành 7 ngày cũ được giữ là lịch sử theo quy tắc cũ, không tự nâng thành đạt trên 7 ngày. Thêm schema bằng migration idempotent; không xóa dữ liệu hoặc viết lại sự kiện cũ để đạt KPI mới.

Các mã API/role/DocType cũ tiếp tục được tái sử dụng khi phù hợp. Lifecycle nghiệp vụ có sự kiện riêng; việc lên lịch, cập nhật ngày làm hoặc sửa ghi chú không được tự tăng số lượt đã liên hệ. Source/image đã niêm phong trong nhánh phát hành cũ không thay đổi; thay đổi ứng dụng này cần một ứng viên và kiểm định phát hành mới khi được giao.

## Báo cáo và quyền

Hoạt động gắn tác giả; tồn việc gắn current owner; nhận việc gắn owner tại ngày nhận việc; thành tích mốc gắn người chịu trách nhiệm lúc xác nhận. Trong cohort nhận việc, N và A/B/C/D cùng dùng owner tại nhận việc, kể cả sau chuyển chủ. A giữ kết quả đạt dù sau đó nghỉ. B cần xác nhận nghỉ trước mốc; trường hợp thiếu căn cứ thuộc D. Chỉ công bố tỷ lệ toàn cohort A/N như kết quả cuối khi C=D=0; tỷ lệ A/(A+B) luôn kèm độ bao phủ (A+B)/N.

Nhân viên xử lý hồ sơ được giao; trưởng nhóm theo phạm vi team; quản trị theo action; BOD chỉ số tổng hợp theo quyền đã có. Quyền được kiểm ở API và DocType, bao gồm đường truy cập trực tiếp. Không dùng ẩn nút để thay permission. Lịch sử sau chuyển chủ vẫn có attribution nhưng không cấp lại PII ngoài quyền hiện tại.

## Trình tự thực hiện và đối chiếu nghiệm thu

1. Khóa nguyên tắc trên và ánh xạ các thực thể vào nền sẵn có; ghi riêng các cấu hình chưa được doanh nghiệp xác nhận.
2. Mở rộng import và điều phối theo NT01–NT08; giữ bảo hộ/transaction/idempotency đang có.
3. Mở rộng lifecycle, appointment, ngày làm, nghỉ/tuyển lại theo NT09–NT15; chống bypass qua API cũ.
4. Báo cáo cohort, drill-down/export và giao diện tác nghiệp theo NT16–NT19; không trộn công thức KPI P3 lịch sử.
5. Kiểm thử đơn vị/tích hợp và hồi quy; NT20–NT22 cần benchmark, restore và UAT trên môi trường được cấp quyền trước đưa vào sử dụng.

Mỗi NT chỉ được đánh dấu đạt theo bằng chứng kiểm thử tương ứng. Unit/stub test không thay thế thử constraint/concurrency trong MariaDB, migration/restore, browser UAT hoặc nghiệm thu dữ liệu thật. Chưa tự mở các thao tác VPS, triển khai hoặc dùng khóa ký từ công việc triển khai tính năng này.

## Cấu hình và đầu vào cần xác nhận trước thí điểm

- File mẫu .xlsx/.xls/.csv thực tế, quy mô nhập và các trường hợp số dùng chung/thay số.
- Nhóm, người được phân công/xuất, danh mục KCN/đơn vị/CTV và quy tắc nguồn tự khai thác.
- Quy ước ngày làm và nguồn xác nhận được chấp nhận ở từng đơn vị; lịch kiểm tra và người có quyền đính chính.
- Lịch nhắc +1/+3/+7, giới hạn 10 MB/10.000 dòng, tải 20 phiên/100.000 hồ sơ/1.000.000 nhật ký, p95 3s/5s, backup 30 ngày/RPO 24h/RTO một ngày đều là đề xuất cần đo hoặc xác nhận, không tự trở thành cam kết vận hành.
- Thời gian 5–7 tuần là dự toán của tài liệu nguồn, không phải tiến độ đã được xác nhận cho nền dự án hiện tại.
