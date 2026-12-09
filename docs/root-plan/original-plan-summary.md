# Kế hoạch gốc dự án CRM-CSKH

> **Hồ sơ lịch sử.** Tham chiếu [quy trình bàn giao hiện hành](../../README.md#quy-trình-bàn-giao-hiện-hành).

Mục tiêu gốc là xây một CRM web cho công ty tuyển dụng và cung ứng lao động: tập trung danh sách cần liên hệ, phân phối cho nhân viên, ghi nhận toàn bộ quá trình chăm sóc và giúp quản lý đánh giá chất lượng theo dữ liệu có thể kiểm tra lại.

Bản tóm lược này ghi lại master plan phiên bản 1.0 ngày **14/10/2026**, được đưa vào Git ngày **15/10/2026** tại commit `bc114d21cd099593c2dcb4396b040838f36a3cce`. Đây là kế hoạch và tiêu chí nghiệm thu gốc, không phải báo cáo tiến độ hay quyết định phát hành hiện tại. Các đề xuất tối ưu Marketing mới chưa được gộp vào bản này.

## 1. Mục tiêu nghiệp vụ

- Có một kho Lead/Contact tập trung, quản lý được nguồn và lịch sử tiếp nhận dữ liệu.
- Nhập danh sách hàng loạt, chuẩn hóa số điện thoại Việt Nam, phát hiện dữ liệu trùng hoặc sai, lưu rõ nguồn và đợt import.
- Phân phối theo tỷ lệ/trọng số, team và công suất; có thể tạm dừng, điều chỉnh, thu hồi hoặc chuyển người phụ trách.
- Nhân viên xem công việc được giao, liên hệ qua kênh phù hợp, ghi kết quả có cấu trúc và đặt lịch chăm sóc lại.
- Theo dõi thời hạn xử lý theo chính sách cấu hình, phát hiện việc chậm liên hệ hoặc bỏ sót lịch hẹn.
- BOD và trưởng nhóm đánh giá khối lượng, mức tuân thủ, kết nối và kết quả theo người, team, chiến dịch và kỳ báo cáo; truy ngược được đến dữ liệu gốc.
- Chuẩn bị API để có thể phát triển ứng dụng điện thoại trong một dự án sau.

Trong thuật ngữ gốc, “khách” hoặc “Lead” là hồ sơ cần liên hệ trong hoạt động tuyển dụng/CSKH. Các vai trò nhân viên được gọi là nhân viên tuyển dụng/CSKH; định hướng gọi là Marketing chăm sóc người lao động được bổ sung vào master plan ngày 26/11/2026.

## 2. Người sử dụng và trách nhiệm

- **Nhân viên tuyển dụng/CSKH:** xem hồ sơ và đầu việc được giao, ghi nhận liên hệ, lịch hẹn và KPI cá nhân.
- **Team Leader:** theo dõi nhân viên và hồ sơ thuộc team, giám sát quá hạn, điều chuyển hoặc can thiệp theo quyền.
- **Admin CRM:** quản lý nguồn, chiến dịch, người dùng, chính sách, phân phối và thu hồi công việc.
- **BOD:** xem số liệu và chất lượng toàn công ty bằng quyền báo cáo riêng; quyền quản trị được cấp theo nhu cầu thực tế.
- **QA/Supervisor, tùy chọn:** kiểm tra mẫu nhật ký và ghi kết quả kiểm định trong phạm vi được cấp.

## 3. Luồng nghiệp vụ xuyên suốt

1. Admin nhập danh sách vào kho, xem trước số hợp lệ, trùng, sai và đủ điều kiện phân phối.
2. Tạo chiến dịch, chính sách chăm sóc, chọn team/nhân viên, trọng số và công suất.
3. Xem trước kết quả phân phối, xác nhận và lưu lịch sử giao việc.
4. Nhân viên mở danh sách được giao, lọc hồ sơ mới, chưa liên hệ, cần gọi lại, quá hạn hoặc hoàn tất.
5. Xem hồ sơ và lịch sử, liên hệ qua gọi điện, SMS, Zalo, Facebook hoặc kênh khác.
6. Ghi một lần liên hệ mới với người thực hiện, thời điểm, kênh, kết quả, ghi chú và lịch hẹn tiếp nếu có.
7. Backend cập nhật đầu việc, lịch hẹn và dữ liệu thời hạn xử lý; giữ lịch sử khi chuyển người phụ trách hoặc đính chính.
8. Trưởng nhóm/BOD theo dõi tiến độ, chất lượng và kết quả; mở dữ liệu gốc từ báo cáo để kiểm tra.

Các trạng thái thử liên hệ, kết nối hai chiều, quan tâm và đạt mục tiêu được định nghĩa riêng. Cuộc gọi thất bại chỉ là một lần thử; bản ghi nhập tay mặc định là tự báo cáo. Mỗi lần liên hệ là một sự kiện mới, có liên kết với Call Log tương ứng để tránh đếm trùng.

## 4. Kiến trúc và nguyên tắc kỹ thuật

- **Ứng dụng web:** mọi vai trò dùng trình duyệt, cùng backend và cơ sở dữ liệu chính.
- **Nền tảng:** Frappe Framework + Frappe CRM, mở rộng bằng app riêng `crm_cskh` trong cùng site. Baseline khảo sát ban đầu là Frappe CRM `v1.87.0`; bộ phiên bản tương thích phải được khóa sau P0.
- **Dữ liệu:** MariaDB là nguồn dữ liệu chính; Redis hỗ trợ cache, queue và realtime.
- **Tái sử dụng:** ưu tiên metadata, custom fields, DocType, hooks, roles, tasks, scheduler và API sẵn có. Thay đổi core cần có lý do và kiểm thử hồi quy.
- **Nghiệp vụ:** validation, quyền, transaction, audit và chống thực hiện trùng nằm ở backend.
- **Môi trường:** DEV local → CI → Staging cô lập → Production. Chỉ phát hành artifact đã nghiệm thu; Staging tách DB và volume khỏi Production.
- **Vận hành đích:** VPS Ubuntu với Docker Compose, reverse proxy/HTTPS, app, MariaDB, Redis, workers/scheduler, realtime và storage; có backup ngoài VPS.
- **Việt hóa:** dùng cơ chế i18n và tài nguyên dịch sẵn có, nghiệm thu thuật ngữ theo nghiệp vụ trong từng phase.

Đề xuất tài nguyên ban đầu 8 vCPU, 16 GB RAM, 120–160 GB NVMe chỉ dùng lập dự toán cho khoảng vài chục nhân viên. Cấu hình triển khai phải được chốt bằng benchmark và nhu cầu thực tế.

## 5. Mô hình dữ liệu dự kiến

Các đối tượng tái sử dụng gồm `CRM Lead`, `CRM Lead Status`, `CRM Call Log`, `CRM Task`, `FCRM Note`, `CRM Sales Hierarchy`, `User`, `Role`, `ToDo` và `DocShare`.

App `crm_cskh` dự kiến bổ sung:

- **Import Batch:** nguồn, checksum, tệp, người nhập, thống kê hợp lệ/trùng/lỗi và trạng thái.
- **Campaign:** đợt chăm sóc, chính sách, thời gian và phạm vi áp dụng.
- **Assignment Rule và Assignment History:** trọng số/công suất, lịch sử giao/thu hồi/chuyển, người thực hiện, thời điểm và lý do.
- **Work Item:** công việc của một Lead trong một chiến dịch, người phụ trách và các mốc xử lý.
- **Contact Attempt và Outcome Code:** từng lần liên hệ và danh mục kết quả có quy tắc ghi chú, hẹn lại, kết nối hoặc kết thúc.
- **Policy:** giờ làm, hạn liên hệ, lịch nghỉ, nhắc lại và chính sách theo team/chiến dịch.
- **KPI Snapshot:** dữ liệu tổng hợp theo kỳ, người/team/chiến dịch, tử số, mẫu số và phiên bản công thức.
- **QA Review, tùy chọn:** kết quả kiểm tra mẫu, người kiểm định, nhận xét và bằng chứng.

Một Lead có thể tham gia nhiều chiến dịch theo thời gian. Một công việc active có một người phụ trách chính. Việc chuyển người phải bảo toàn lịch sử và thu hồi quyền cũ; chống trùng và xung đột phải có ràng buộc ở database/service.

## 6. Lộ trình P0–P4

Thứ tự phụ thuộc: **P0 → P1 → P2 → P3 → P4**.

### P0 — Nền tảng, phát triển local và cổng bảo mật

**Mục tiêu:** chứng minh nền Frappe chạy được, mở rộng được và có giải pháp phân quyền trước khi phát triển nghiệp vụ hàng loạt.

**Công việc:** khóa phiên bản; dựng DEV và dữ liệu giả đa vai trò; tạo app `crm_cskh`; kiểm migrations, Lead chỉ có số điện thoại, Call Log/Task; thử chuyển quyền; xác định cách mở rộng UI/dashboard trên bản ổn định; thiết lập Việt hóa, CI và image thử nghiệm.

**Đầu ra:** môi trường DEV, scaffold app, seed, ma trận quyền, quyết định kiến trúc, hướng dẫn local và danh sách rủi ro/blocker.

**Điều kiện chuyển tiếp:** phát triển/test được độc lập trên DEV; app cùng site và migrations ổn định; tạo Lead chỉ có điện thoại hợp lệ; có bằng chứng xử lý truy cập chéo và thu hồi quyền; cách mở rộng UI khả thi.

### P1 — Kho khách, team và phân phối theo trọng số

**Mục tiêu:** đưa dữ liệu vào hệ thống, giao được cho nhân viên và cho quản lý thấy lượng phân phối ngay.

**Công việc:** import CSV/XLSX có preview và lịch sử; chuẩn hóa/kiểm trùng; Campaign và điều kiện phân phối; user/team; trọng số/công suất; dry-run; phân phối an toàn khi retry hoặc chạy đồng thời; chuyển/thu hồi có lịch sử; My Customers tối thiểu và dashboard kho/phân phối.

**Đầu ra:** kho dữ liệu và luồng phân phối dùng được, UI/API/service và kiểm thử import, chống trùng, phân phối, quyền.

**Điều kiện chuyển tiếp:** xử lý minh bạch danh sách chỉ có số điện thoại; chia đúng theo trọng số trong điều kiện kiểm thử; retry/job đồng thời không giao trùng; mọi vai trò thấy đúng phạm vi; chuyển A → B bảo toàn lịch sử và thu hồi quyền cũ.

Ví dụ nghiệm thu 1.000 hồ sơ theo tỷ lệ 50/30/20 cho ra 500/300/200 là tình huống kiểm thử đủ điều kiện, không phải tỷ lệ mặc định của công ty. Dashboard P1 phản ánh kho và phân phối; dữ liệu chất lượng liên hệ được hoàn thiện ở các phase sau.

### P2 — Quy trình chăm sóc và hẹn lại

**Mục tiêu:** nhân viên ghi nhận đầy đủ quá trình chăm sóc, chủ động chọn kênh liên hệ.

**Công việc:** lifecycle Work Item; Outcome Code cấu hình; form ghi liên hệ; mapping Call Log → Contact Attempt; callback bằng CRM Task; timeline theo quyền; bộ lọc công việc; đính chính có audit; phân biệt tự báo cáo/đã xác minh; chính sách theo team/chiến dịch và Việt hóa luồng nhân viên.

**Đầu ra:** Contact Attempt service, form tác nghiệp, lịch hẹn, timeline và bộ kiểm thử workflow.

**Điều kiện chuyển tiếp:** đi được vòng mới giao → thử liên hệ → không nghe → hẹn → liên hệ lại → kết nối → hoàn tất; mọi sự kiện giữ thời điểm/kênh/người/kết quả; trạng thái kỹ thuật và kết quả nghiệp vụ tách rõ; chặn tạo hoặc sửa dữ liệu vượt quyền.

### P3 — SLA, QA và báo cáo chất lượng

**Mục tiêu:** đánh giá đúng chất lượng từng nhân viên, team và chiến dịch, giải thích được số liệu.

**Công việc:** thời hạn liên hệ đầu và callback theo chính sách/giờ làm; kiểm quá hạn và cảnh báo; KPI với mẫu số rõ, tính theo thời gian phụ trách; snapshot theo ngày/tuần/tháng/quý/năm; recompute có audit; dashboard cá nhân/team/BOD; drill-down/export theo quyền; QA mẫu tùy chọn.

**Đầu ra:** SLA/KPI engine, từ điển công thức, chính sách QA, dashboard và bộ dữ liệu/kiểm thử đối soát.

**Điều kiện chuyển tiếp:** công thức khớp dữ liệu tính tay; chuyển team/chuyển hồ sơ giữ đúng KPI lịch sử; giải thích được điểm và truy đến dữ liệu gốc; báo cáo thể hiện rõ dữ liệu tự báo cáo và được xác minh.

### P4 — Hoàn thiện độ ổn định, phát hành và vận hành

**Mục tiêu:** đưa hệ thống vào sử dụng ổn định, có khả năng nâng cấp, khôi phục và mở rộng tiếp.

**Công việc:** E2E toàn hành trình; hiệu năng import/phân phối/dashboard và nhiều phiên; bảo mật API/export/file/search; production image; migration và deploy/rollback; diễn tập backup/restore; monitoring; API contract; UAT, hướng dẫn sử dụng, SOP và đào tạo; hoàn thiện UX/Việt hóa/accessibility.

**Đầu ra:** production runbook, checklist UAT/release, báo cáo kiểm thử hiệu năng/bảo mật, API contract và tài liệu bàn giao.

**Điều kiện hoàn thành:** phát hành bản đã kiểm thử từ CI lên môi trường đích; backup/restore được kiểm chứng; xử lý lỗi quyền nghiêm trọng; chứng minh độ ổn định với dữ liệu/concurrency mục tiêu; có tài liệu migration, rollback và vận hành.

**Mốc giá trị:** P0 + P1 + P2 tạo MVP nghiệp vụ với quyền đạt chuẩn; thêm P3 tạo bộ quản trị chất lượng đầy đủ; P4 đáp ứng vận hành quy mô rộng.

## 7. Bộ chỉ số quản trị dự kiến

- Khối lượng được giao theo kỳ và lịch sử phụ trách.
- Tỷ lệ hồ sơ đã có ít nhất một lần thử liên hệ.
- Tỷ lệ kết nối thực tế trên hồ sơ đã thử liên hệ.
- Tỷ lệ liên hệ đầu và xử lý hẹn đúng hạn.
- Mức đầy đủ của dữ liệu kết quả.
- Tỷ lệ đạt mục tiêu theo mẫu số chiến dịch.
- Số công việc active quá hạn tại thời điểm đo.
- Tỷ lệ mẫu QA đạt, khi có QA đủ điều kiện.

Chất lượng được xem từ kết quả và tuân thủ quy trình; số cuộc gọi, tin nhắn hoặc giờ online chỉ là dữ liệu bổ trợ. Công thức điểm có phiên bản, quy tắc mẫu số và loại trừ; các trọng số ví dụ trong master plan chưa phải chính sách đã được công ty duyệt. Dữ liệu tự báo cáo được thể hiện riêng với dữ liệu được xác minh.

## 8. Yêu cầu xuyên suốt và điều kiện hoàn thành

- Hồ sơ được phân phối có nguồn, người nhận, thời điểm và lịch sử giao nhận.
- Mỗi sự kiện liên hệ có người thực hiện, thời điểm, kênh, kết quả và trạng thái xác minh; không ghi đè lịch sử.
- Quyền staff/team/BOD/Admin được kiểm chứng ở backend, gồm cả dữ liệu liên quan, tìm kiếm, file và export.
- Import/phân phối có thể retry an toàn, không sinh công việc trùng.
- Báo cáo khớp công thức, truy được dữ liệu gốc và giữ attribution lịch sử khi chuyển người/team.
- Các luồng chính được Việt hóa đúng nghiệp vụ.
- Phát triển và kiểm thử local, CI đạt, UAT trước khi phát hành; chỉ dùng dữ liệu giả trong test/demo.
- Có backup DB + site files + cấu hình ngoài VPS, kiểm chứng restore, monitoring và quy trình migration/rollback.
- API có hợp đồng rõ để phục vụ client tương lai.

Các mục tiêu “100% có nguồn/lịch sử/sự kiện hợp lệ” là tiêu chí tính đúng và truy vết dữ liệu, không phải yêu cầu nhân viên kết nối hoặc chuyển đổi thành công 100%.

## 9. Ngoài phạm vi kế hoạch gốc

- Ứng dụng desktop; ứng dụng điện thoại được định hướng cho dự án sau.
- Tổng đài/ghi âm bắt buộc; luồng tự báo cáo liên hệ phải hoạt động độc lập.
- Tự động gửi tin bằng tài khoản Zalo/Facebook cá nhân.
- Chấm công, tính lương, hoa hồng và KPI lương thưởng.
- Đưa toàn bộ HRP/ERP vào database CRM, backend CRM thứ hai hoặc hệ thống BI độc lập.

## 10. Cách quản lý thay đổi

Mỗi nhiệm vụ cần khảo sát chức năng sẵn có và chọn rõ tái sử dụng, cấu hình, mở rộng hoặc xây mới. Thay đổi dữ liệu/nghiệp vụ đi cùng migration, kiểm thử, quyền API và bản dịch. PR cần nêu tác động, kết quả kiểm thử, migration/rollback và rủi ro còn mở.

Master plan là định hướng chung; P0–P4 là đặc tả từng phase. Thay đổi lớn về kiến trúc, mô hình dữ liệu hoặc định nghĩa KPI phải cập nhật kế hoạch trước khi triển khai lệch thiết kế. Bản ghi này bảo toàn nội dung gốc, không tự thay thế master plan hiện hành hoặc cấp quyền thực thi mới.

## 11. Tài liệu nguồn

- [Master plan gốc tại commit bc114d2](https://github.com/nobita6986/new-crm/blob/bc114d21cd099593c2dcb4396b040838f36a3cce/docs/root-plan/master-plan.md).
- [Master plan trong repo](master-plan.md).
- Kế hoạch chi tiết: [P0](P0.md), [P1](P1.md), [P2](P2.md), [P3](P3.md), [P4](P4.md).

Bản ghi được lập ngày 28/11/2026 từ tài liệu và Git của dự án; không chứa bản sao lịch sử cuộc trò chuyện.
