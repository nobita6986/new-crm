# CRM-CSKH

CRM chạy trên Frappe Framework + Frappe CRM, mở rộng bằng app `crm_cskh` trong cùng site và database MariaDB.

Sản phẩm phục vụ **bộ phận marketing quản lý và chăm sóc người lao động**. Điểm vào làm việc chính là `/cskh`: tổng quan hồ sơ cần chăm sóc, kết nối và lịch hẹn trong đúng phạm vi người dùng. Các trang tổng quan, doanh thu và giao dịch bán hàng gốc trong `/crm` không còn là luồng làm việc chính; người dùng được chuyển về tổng quan chăm sóc.

- [Quyết định chuyển trọng tâm sản phẩm và tiêu chí nghiệm thu](docs/architecture/adr-worker-care-product.md)
- Giữ nguyên tên kỹ thuật `CRM Lead`, `Sales User`, `Sales Manager` để bảo toàn dữ liệu và phân quyền. Trên giao diện dùng người lao động, nhân viên marketing và trưởng nhóm marketing.
- Các số liệu hiện có phản ánh **liên hệ và chăm sóc**. Số người nhận việc, đi làm và duy trì D7/D30 chỉ được bổ sung khi có mô hình và dữ liệu xác nhận riêng.

## Quy trình bàn giao hiện hành

T1A kiểm thử giao diện, T1B kiểm thử nghiệp vụ/API và T1C đối chiếu độc lập
bằng chứng trên cùng một commit. [CI kiểm thử mã](.github/workflows/ci.yml)
chạy các kiểm thử tự động. T0 chốt bàn giao nội bộ theo kết quả và danh sách
lỗi còn mở. Ký G04, UAT/G22 và các đợt diễn tập, gồm Pilot NT22, đã được loại
khỏi quy trình CRM.

Xem [kế hoạch P4 hiện hành](docs/root-plan/P4.md#19-cổng-kiểm-thử-và-bàn-giao).
Nếu triển khai VPS, dùng [runbook phát hành](docs/p4/release-runbook.md) cho
việc triển khai thực tế đã được phê duyệt.

Các mốc bên dưới là hồ sơ lịch sử của từng bản mã nguồn và image:

- **Trạng thái tích hợp trên `main` (`02/12/2026` — commit `f717b98`):** Đã hợp nhất hoàn chỉnh `P0`–`P4` cùng phân hệ **CRM Marketing / Chăm sóc Người lao động `v6`** (`NT01`–`NT21`, `170` API `@frappe.whitelist()`, quy tắc cứng `Trên 7 ngày >= 8 ngày công thực tế`), bộ công cụ Ops/DR (`deploy/ops/*`), script khởi tạo danh mục chuẩn Mục 14 ([seed_nt22_section14_defaults.py](deploy/ops/seed_nt22_section14_defaults.py)) và bộ hồ sơ thí điểm NT22 ([docs/operations/nt22-pilot/](docs/operations/nt22-pilot/00-dieu-kien-kich-hoat-va-tong-quan-nt22.md)).
- **Image ứng viên bất biến GHCR (`0` Critical CVE — `G04 = PASS`):** `ghcr.io/nobita6986/crm-cskh@sha256:3dbca861539efb53d25c2898c6129bcd055929863180ff251e13e8946b2971f3` ([Run #46817265855](https://github.com/nobita6986/new-crm/actions/runs/46817265855): `468/468` JUnit `PASS`, `11/11` `P4.md §9.2` `S1` benchmark `PASS`; [Run #46817270280](https://github.com/nobita6986/new-crm/actions/runs/46817270280): `NT06/NT20/NT21` `PASS`). Xem chi tiết tại [P4 Exit Report](docs/p4/P4-exit-report.md) và [Release Manifest](docs/p4/release-manifest.json).

**P0 đã nghiệm thu GO P1 ngày 2026-11-01.** PR #2 được merge tại `584cbc2`; CI trên `main` [#41320842991](https://github.com/nobita6986/new-crm/actions/runs/41320842991) đạt 99/99 JUnit, 8 auxiliary, HTTP 18/18, File-oracle 9/9 và remaining-gaps 74/74. Đây là mốc nghiệm thu DEV đã kiểm chứng, không phải xác nhận triển khai production.

- [Kế hoạch và phạm vi P0](docs/root-plan/P0.md)
- [Quyết định nghiệm thu và backlog P1](docs/architecture/p0-exit-report.md)
- [Kế hoạch P1](docs/root-plan/P1.md)
- [Version lock](docs/architecture/version-lock.md)

## Chạy DEV

Theo [quickstart](deploy/dev/README.md) hoặc [runbook đầy đủ](docs/operations/dev-setup.md). Dùng Docker Linux containers; bootstrap lấy upstream theo SHA đã ghim vào volume Linux. Repo được mount chỉ đọc để cung cấp app `crm_cskh` và các helper DEV có kiểm soát.

`INSTALL_CSKH=1` là bắt buộc: app chứa các permission/API guards, không phải thành phần tùy chọn. Nếu dùng `.env` cũ từ giai đoạn scaffold, cập nhật giá trị này trước khi bootstrap.

Hai tiến trình DEV cần chạy: `bench start` và Vite trong `apps/crm/frontend`. Cổng Vite host phải bằng cổng trong container; xem quickstart trước khi đổi cổng.

Tài khoản dữ liệu giả: `staff.a@dev.local`, mật khẩu `DevSeed-Only-2026!`. Chỉ dùng sau khi chạy seed DEV; quyền của Staff, Leader, CRM Admin và BOD khác nhau.

## Kiểm thử và API

- [CI và smoke/restore cô lập](docs/operations/smoke-deploy.md)
- [Hợp đồng API hiện hành](docs/architecture/api-contract.md)
- [Ma trận quyền](docs/architecture/permission-matrix.md)
- [Glossary tiếng Việt](docs/architecture/glossary-vi.md)

Chỉ dùng dữ liệu giả. Ownership service, BOD reporting, RA-05 HTTP đúng actor và hiệu năng import/index thuộc backlog P1 đã được phân owner; quyền chưa triển khai tiếp tục fail-closed.
