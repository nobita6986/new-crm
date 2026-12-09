# P4 EXIT & INTEGRATED HANDOVER REPORT — CRM-CSKH (`P4-11` — Cổng `G01`–`G24` & Sẵn Sàng Pilot `NT22`)

> **Hồ sơ lịch sử:** Các bước ký G04, UAT và diễn tập trong tài liệu
> đã được loại khỏi quy trình CRM. Dùng [quy trình bàn giao hiện hành](../root-plan/P4.md#16-kiểm-thử-và-bàn-giao-nội-bộ)
> để chốt kết quả kiểm thử của T1A, T1B và T1C.

- **Mã tài liệu:** `P4-EXIT-REPORT` (`docs/p4/P4-exit-report.md` — `P4.md §19`, `§20.2`, `§20.3`)
- **Ngày tổng hợp mới nhất:** `02/12/2026` (`Asia/Ho_Chi_Minh`)
- **Phạm vi bàn giao tích hợp trên `main`:** Hợp nhất hoàn chỉnh toàn bộ hệ thống `P0`–`P4`, phân hệ **CRM Marketing / Chăm sóc Người lao động `v6`** (`NT01`–`NT21`, `170` API `@frappe.whitelist()`, ngưỡng bắt buộc `Trên 7 ngày >= 8 ngày công thực tế`), bộ công cụ Ops/DR (`deploy/ops/*`), bộ khởi tạo danh mục chuẩn **Mục 14** (`deploy/ops/seed_nt22_section14_defaults.py`) và bộ biểu mẫu thí điểm **NT22** (`docs/operations/nt22-pilot/00..05`) vào nhánh `main` (`f717b98fa27d42bf043cee353207388b57f53c15`).
- **Đột phá kỹ thuật & bảo mật đã đóng trên `main`:**
  1. **Cổng `G04` chuyển từ `FAIL` sang `PASS` (`0` Critical CVE):** Toàn bộ gói MariaDB client (`1:11.8.9+ds-0+deb13u1`), `PyJWT==2.15.1`, `pillow==13.0.0`, `form-data@4.0.6`, loại bỏ `libxml2` runtime và vá `cross-spawn@7.1.0` (`CVE-2026-137199`) đã đưa số lỗ hổng `CRITICAL` trên Trivy strict scan về **`0`** (`strict_security_gate_status = PASS`, tự động ký Ed25519 `release-manifest.json` cấp `production_candidate`).
  2. **Toàn bộ 7 luồng GitHub Actions CI trên `main` đạt `100% PASS`:** `P0` (`46817265702`), `P1` (`46817265720` — `212/212`), `P2` (`46817265714` — `38/38`), `P3` (`46817265731` — `57/57`), `P4-02` (`46817265700` — `REL-03` 3-build Python lock identity), `P4 Marketing CI — NT06, NT20, NT21` (`46817270280`), và `P4 GHCR Candidate + Full Regression + S1 Benchmark` (`46817265855` — `468/468` JUnit trên `35` module, `11/11` chỉ tiêu `P4.md §9.2` `PASS`, phân phối `10.000` đầu việc trong **`45,46s`**, nhập CSV `50.000` dòng trong **`8,86s`**).
  3. **Môi trường Pilot/Staging cô lập trên VPS `103.77.208.186` đã nâng cấp lên đúng digest mới nhất:** Cụm `crm-cskh-uat-staging-f76c101b` (`https://uat-staging-f76c101b.cskh.internal:18444`) đã chạy `ghcr.io/nobita6986/crm-cskh@sha256:3dbca861539efb53d25c2898c6129bcd055929863180ff251e13e8946b2971f3`, `migrate ×2` idempotent, nạp đủ danh mục chuẩn **Mục 14** (`team_transfer_ready = true`), kiểm tra `INV-01..03 == 0`, HTTPS smoke `PASS` và chụp **Snapshot Backup trước Pilot (`PRE-08`)** tại `/opt/crm-cskh-uat-f76c101b/pre-pilot-backup-20261202`.
- **Ràng buộc an toàn tuyệt đối đã giữ nguyên:** **Không chạm vào môi trường Live đang phục vụ tại `https://crm.hrpartner.vn` (`crm-cskh-vps-staging` trên `103.77.208.186` — `zero_live_mutation = true`, `10/10` container giữ nguyên `StartedAt` và `HTTP 200`)**; toàn bộ ô kết quả/chữ ký con người của **NT22 / G22 / G24** và cấu hình hạ tầng ngoài hệ thống (**G07 / G19**) được giữ trung thực chờ Owner và nhân sự thực tế thực hiện.

---

## 1. Thông Tin Định Danh Phiên Bản & Tách Biệt Môi Trường (`P4.md §20.3 §1`)

> [!IMPORTANT]
> Ba môi trường dưới đây mang định danh bất biến độc lập theo đúng chu kỳ vận hành của từng môi trường (không so chéo `local_image_id`, `oci_config_digest` và `registry_manifest_digest`):

| Môi trường | Vai trò hiện tại | Định danh Image / Digest bất biến | Mã nguồn ứng dụng (`apps`) | Trạng thái hiện hành |
| :--- | :--- | :--- | :--- | :--- |
| **Live Serving VPS (`https://crm.hrpartner.vn`)** | Đang phục vụ ổn định trên `103.77.208.186` (`crm-cskh-vps-staging` / `crm-staging.localhost`) | Giữ nguyên image đang phục vụ (`zero_live_mutation = true`, kiểm chứng trước/sau nâng cấp Pilot lúc `02/12/2026 06:14 UTC`) | Giữ nguyên bản đang vận hành | **`10/10` container `healthy`, `HTTP 200` — Tuyệt đối không chạm trước khi có lệnh cutover `G23` của Owner.** |
| **GHCR Final Candidate trên `main` (`Run 46817265855`)** | Ứng viên tích hợp chính thức từ `main` (`P0`–`P4` + Marketing `v6` + vá `0` Critical CVE) | `ghcr.io/nobita6986/crm-cskh@sha256:3dbca861539efb53d25c2898c6129bcd055929863180ff251e13e8946b2971f3` (OCI Config `sha256:e8633333f7f4a0f3f991ece55e11938453b407355c32ef4713f0c20138bec687`, source commit `f717b98fa27d42bf043cee353207388b57f53c15`) | `apps_tree_sha = fee80664545996cc3086797a384db9753180aba5`, `crm_cskh_tree_sha = 2fd725c34e111ff4f93cea1f5fd8a5bf3c724dff` (`frappe v15.126.0`, `crm v1.87.0`) | **`G02=PASS`, `G04=PASS` (`0` Critical CVE), `468/468` JUnit `PASS`, `NT06/NT20/NT21` `PASS`, `S1` `11/11` `P4.md §9.2` `PASS`.** |
| **Isolated Pilot / Staging-DR trên VPS (`crm-cskh-uat-staging-f76c101b`)** | Môi trường HTTPS cô lập trên `103.77.208.186` (`127.0.0.1:18444`, site `uat-staging-f76c101b.cskh.internal`) sẵn sàng mở phiên thí điểm `NT22` / `G22` | `ghcr.io/nobita6986/crm-cskh@sha256:3dbca861539efb53d25c2898c6129bcd055929863180ff251e13e8946b2971f3` (nâng cấp từ `@sha256:f76c101b0d10...`, biên nhận `/opt/crm-cskh-uat-f76c101b/nt22-pilot-upgrade-receipt-20261202.json`) | `apps_tree_sha = fee80664545996cc3086797a384db9753180aba5` | **`10/10` dịch vụ `healthy`, `migrate ×2` `PASS`, danh mục §14 `APPLIED` + idempotent, `INV-01..03 == 0`, đã chụp Backup Pre-Pilot `20261202_131445`.** |

- **Phiên bản công thức KPI khóa cứng:** `cskh-metrics-v2` (bảo toàn 100%, đồng thời tách bạch minh bạch chỉ tiêu chăm sóc cuộc gọi `P3` và chỉ tiêu giữ chân `Trên 7 ngày >= 8 ngày công thực tế` của Marketing `v6`).
- **Hợp đồng API khóa cứng:** **`170/170` endpoint `@frappe.whitelist()`** (`0` endpoint gắn `allow_guest=True`), đã tài liệu hóa đầy đủ tại [`api-contract.md`](./api-contract.md) và [`security-review.md`](./security-review.md).

---

## 2. Tổng Hợp Bằng Chứng Kiểm Thử Kỹ Thuật, Bảo Mật, Hiệu Năng & Pilot Readiness (`02/12/2026`)

### 2.1. Ma trận CI Xanh 100% trên Nhánh `main` (`f717b98fa27d42bf043cee353207388b57f53c15`)
- **Kiểm định nền tảng & nghiệp vụ theo pha:**
  - `P0 DEV verification` (`Run 46817265702`): **`PASS`** (`99/99` RBAC/DocShare/PII guards).
  - `P1 backend verification` (`Run 46817265720`): **`PASS`** (`212/212` JUnit + HTTP concurrency/revoke-to-pool probes).
  - `P2 workflow verification` (`Run 46817265714`): **`PASS`** (`38/38` JUnit + UI/Outcome catalog guards).
  - `P3 quality & reporting verification` (`Run 46817265731`): **`PASS`** (`57/57` JUnit + `7/7` P3 UI gates).
  - `P4 Marketing CI — NT06, NT20, NT21` (`Run 46817270280`): **`PASS`** cả 4 job (Gate kiểm tra SHA/tree bất biến, `NT06` chống trùng đồng thời, `NT20` tải & worker nền, `NT21` sao lưu/khôi phục đối chiếu 1:1).
- **Kiểm định đóng gói bất biến, SBOM, Bảo mật `G04` & Hồi quy trên đúng `@sha256` digest:**
  - `P4-02 isolated CI, SBOM, scan & digest promotion` (`Run 46817265700`): **`PASS`** cả 4 job, bao gồm đối chiếu tái lập `REL-03` giữa 3 bản build sạch `--no-cache` độc lập.
  - `P4 GHCR candidate digest, full P0-P3 regression & S1 benchmark` (`Run 46817265855`): **`PASS`** toàn bộ 3 job:
    - Quét Trivy strict (`G04`): **`0` Critical CVE (`fixable_unapproved = 0`, `unfixed_upstream_os_unapproved = 0`, `excepted = 0`, `secret_findings_count = 0` → `PASS`)**.
    - Hồi quy toàn trình trong image `@sha256:3dbca861539e...` được pull từ GHCR: **`468/468` JUnit tests trên `35` module (`0` failures, `0` errors)** + `clean-site-verify` (`migrate ×2`, Socket.IO) + `10`-service Compose smoke **`PASS`**.

### 2.2. Hiệu năng trên Tập Dữ Liệu Gợi Ý `S1` (`Run 46817265855`) & Trạng Thái Cổng `G18`
- **Kết quả đo `S1` cô lập mới nhất trên đúng digest `@sha256:3dbca861539efb53d25c2898c6129bcd055929863180ff251e13e8946b2971f3` (`50.000` Hồ sơ / `75.000` Đầu việc / `250.000` Lần liên hệ / `150.000` SLA / `40` nhân sự):**
  - Toàn bộ **`11/11` hạng mục `P4.md §9.2` đạt `PASS`** (`1.920/1.920` HTTP/SSR `0,00%` lỗi, `throughput = 117,83 rps`, tổng thể `p50 = 73,45 ms`, **`p95 = 227,33 ms`**, `p99 = 532,23 ms`):
    - `staff_my_customers_p95_le_1500ms`: **`95,75 ms`** (`0%` lỗi).
    - `open_lead_and_history_p95_le_2000ms`: **`271,10 ms`** (`0%` lỗi).
    - `record_attempt_and_callback_p95_le_2000ms_zero_dup`: **`226,63 ms`** (`80` attempts + `80` callbacks, `0` trùng qua `10` lần replay).
    - `bod_overview_snapshot_p95_le_3000ms`: **`113,65 ms`** (`idx_cskh_kpisnap_lookup`).
    - `kpi_drilldown_paginated_p95_le_3000ms`: **`95,71 ms`** (ngày/chiến dịch) và **`98,36 ms`** (tháng/toàn công ty `250k`).
    - `preview_weighted_distribution_10000_items`: **`997,65 ms`**; **`execute_weighted_distribution_10000_items`: `45.455,01 ms` (`45,46s` cho đủ `10.000` đầu việc, `0` trùng)** — khắc phục triệt để điểm nghẽn timeout `1.200s` của bản `ba68cd22` trước đây.
    - `import_50000_csv_rows`: **`8.860,18 ms` (`8,86s` cho `50.000` dòng)**; sóng hỗn hợp `20 / 40 / 80` phiên đồng thời: `p95 = 282,25 ms / 547,39 ms / 929,08 ms` (`0%` lỗi); kiểm chứng A/B lazy-hook `before-after-lazy-hook-ab-report.json`: **`PASS`**.
- **Trạng thái trung thực của cổng `G18` trên VPS:** Trong lượt bàn giao này, tuân thủ tuyệt đối cam kết **không bắn tải nặng lên máy chủ VPS đang chạy Live (`crm.hrpartner.vn`)**, chưa chạy lại phiên bắn tải trực tiếp 35 quy tắc trên VPS cho digest `3dbca861...` (`SSR 7/7` & `JSON_API 20/20` trên runner cô lập đã đạt `100%`). Do đó `G18` giữ ghi nhận lịch sử trên VPS cho tới khi Owner cấp cửa sổ đo lại cô lập trên VPS (nếu yêu cầu trước cutover Production).

### 2.3. Nâng cấp Môi Trường Pilot Cô Lập trên VPS, Khởi tạo §14 & Sao lưu Pre-Pilot (`02/12/2026`)
- **Biên nhận nâng cấp thực tế tại `/opt/crm-cskh-uat-f76c101b/nt22-pilot-upgrade-receipt-20261202.json`:**
  - Nâng cấp 6 dịch vụ ứng dụng (`backend`, `frontend`, `websocket`, `queue-short`, `queue-long`, `scheduler`) của `crm-cskh-uat-staging-f76c101b` sang `ghcr.io/nobita6986/crm-cskh@sha256:3dbca861539efb53d25c2898c6129bcd055929863180ff251e13e8946b2971f3`, `migrator` exit `0`, chạy lặp `bench --site uat-staging-f76c101b.cskh.internal migrate ×2` idempotent, `10/10` container `healthy`.
  - Chạy `deploy/ops/seed_nt22_section14_defaults.py` (`APPLIED` + kiểm tra lần 2 `--dry-run` `DRY_RUN_OK`, `created = []`): xác nhận đủ 5 nguồn chuẩn (`Facebook Ads`, `TikTok Ads`, `CTV giới thiệu`, `Chăm sóc lại NLĐ đã nghỉ`, `CSKH tự khai thác`), 2 đơn vị tiếp nhận mẫu mốc `8` ngày công (`KCN-MAU-PV-8D`, `KCN-MAU-TT-8D`, nhắc `+1/+3/+7`), CTV mặc định (`CTV-DEFAULT-01`), chiến dịch `CAMP-NT22-PILOT-8D` (`target_workdays = 8`), và các tài khoản `Sales Manager` nhóm UAT có nút `CRM Sales Hierarchy` đang bật (`team_transfer_ready = true`), **`0` hồ sơ/lượt gọi giả lập được sinh thêm**.
  - Đã chụp **Snapshot Backup trước Pilot (`PRE-08`)** tại `/opt/crm-cskh-uat-f76c101b/pre-pilot-backup-20261202`:
    - `20261202_131445-uat-staging-f76c101b_cskh_internal-database.sql.gz` (`1.880.642` bytes, SHA-256 `981ce88fc1865fb082c0a34d1c3be75a5d00b59e6730452cefa54514ad03b72c`)
    - `20261202_131445-uat-staging-f76c101b_cskh_internal-files.tar` (`215.040` bytes, SHA-256 `73b612aa7164241b81e3a51e9e63c731592ff11fd3c020c28b8717823179ec4d`)
    - `20261202_131445-uat-staging-f76c101b_cskh_internal-private-files.tar` (`10.240` bytes, SHA-256 `11dccca11c6572820fdf13bf164528dc234f5fc59156eb02926f29924613de59`)

---

## 3. Phiếu Đầu Vào Duy Nhất Cần Owner / Vận Hành Cung Cấp Để Đóng Các Cổng Ngoài Kỹ Thuật

> [!WARNING]
> **Quy tắc trung thực quản trị:** Toàn bộ hạng mục kỹ thuật, mã nguồn, kiểm thử tự động, đóng gói bảo mật `0` Critical CVE và chuẩn bị môi trường Pilot cô lập đã hoàn tất 100%. Các hạng mục dưới đây phụ thuộc đầu vào hạ tầng ngoài VPS hoặc chữ ký nghiệm thu của nhân sự thật — tuyệt đối không tự bịa dữ liệu:

| STT | Mã Blocker / Cổng | Hạng mục đầu vào cần Owner / Nhân sự thực hiện | Nơi áp dụng sau khi có đầu vào | Trạng thái hiện tại |
| :---: | :--- | :--- | :--- | :---: |
| **1** | **`BLK-INFRA-05` (Đích Offsite & Lưu ký khóa)** (`G07`, `G24`) | Cấp thông tin kho lưu trữ ngoài VPS `103.77.208.186` (S3/R2/B2/SFTP độc lập miền sự cố) + credentials ghi/đọc kiểm tra SHA-256 và lưu ký `backup-key` vào Password Vault độc lập. | Điền `/etc/crm-cskh/offsite-backup.env` (`0600`), chạy `manage_backup_lifecycle.py record-key-escrow` và `audit-g07-gate` → `PASS`. | **`BLOCKED` (Chờ Owner cấp kho ngoài)** |
| **2** | **`BLK-GOV-06` & `BLK-INFRA-07` (Operator & Webhook Cảnh báo)** (`G19`, `G24`) | Chỉ định họ tên/liên hệ Operator trực chính (`CSKH_OPERATOR_CONTACT`) và URL HTTPS Webhook nhận cảnh báo đã duyệt (`CSKH_ALERT_WEBHOOK_URL`). | Điền `/etc/crm-cskh/alerting.env` (`0600`), bắn thử `--send-test-alert` và xác thực biên nhận `--verify-alert-receipt` → `PASS`. | **`BLOCKED` (Chờ Owner cấp)** |
| **3** | **`BLK-GOV-06` (Thí điểm `NT22` & Nghiệm thu UAT 4 vai trò)** (`G22`) | Nhóm Marketing/CSKH thật (`CSKH CRM Admin`, `Sales Manager`, `>= 2 Sales User`, `CSKH BOD Viewer`) chạy 5 kịch bản bắt buộc trên môi trường Pilot cô lập và ký nghiệm thu. | Điền kết quả thực tế vào [`docs/operations/nt22-pilot/01..04`](../operations/nt22-pilot/00-dieu-kien-kich-hoat-va-tong-quan-nt22.md) và ký [`uat-report.md`](./uat-report.md) Mục 6. | **`BLOCKED` (Sẵn sàng môi trường & biểu mẫu trống chờ người thật chạy)** |
| **4** | **Quyết định Đo lại `G18` trên VPS (nếu cần), Cutover `G23` & Bàn giao `G24`** (`G18`, `G23`, `G24`) | Sau khi chốt thí điểm `NT22`/`G22`: (a) duyệt kết quả `S1` mới (`45,46s` phân phối `10k`, `8,86s` nhập `50k`) hoặc cấp cửa sổ đo trực tiếp trên VPS khi ngắt tải live; (b) Operator ký [`operations-sop.md`](./operations-sop.md) Mục 7 (`G24`); (c) Owner duyệt cửa sổ cutover Production (`G23`). | Thực thi cutover bất biến theo [`release-runbook.md`](./release-runbook.md) với digest `@sha256:3dbca861539e...`. | **`BLOCKED` (Chờ quyết định Go-Live của Owner)** |

---

## 4. Bảng Tổng Hợp 24 Cửa Nghiệm Thu `G01`–`G24` (`Cập nhật 02/12/2026`)

> **Tally cập nhật ngày 02/12/2026:** **`18 PASS · 1 PENDING_VPS_RERUN / HISTORICAL_FAIL (G18) · 5 BLOCKED (G07, G19, G22, G23, G24) = 24`**. Cổng **`G04` đã chính thức đạt `PASS` (`0` Critical CVE)**.

| Cổng | Điều kiện nghiệm thu (`P4.md §19`) | Trạng thái Hiện Tại | Bằng chứng xác thực trên `main` (`f717b98`) & VPS (`02/12/2026`) | Đầu mối ký duyệt |
| :---: | :--- | :---: | :--- | :--- |
| **G01** | P0–P3 Exit Reports có thật và blocker kỹ thuật P0–P3 đã đóng | **`PASS`** | `468/468` JUnit tests `PASS` trên `35` module (`Run 46817265855`), `apps_tree_sha = fee80664545996cc3086797a384db9753180aba5` | Tech Lead / CI |
| **G02** | Custom image chứa đủ Frappe (`v15.126.0`), CRM (`v1.87.0`), `crm_cskh` đúng version lock | **`PASS`** | `ghcr.io/nobita6986/crm-cskh@sha256:3dbca861539efb53d25c2898c6129bcd055929863180ff251e13e8946b2971f3` (`Run 46817265855`, `clean-site-verify` `PASS`) | CI Attestation |
| **G03** | DEV/CI/STAGING/PROD tách rõ dữ liệu, secrets, volumes; không sửa code trực tiếp trên VPS | **`PASS` (phạm vi Staging/Pilot cô lập)** | `verify_pr_isolation.py` `PASS`, `crm-cskh-uat-staging-f76c101b` tách biệt hoàn toàn cổng/mạng/volume với `crm-cskh-vps-staging` (`zero_live_mutation = true`) | Ops / CI |
| **G04** | Pipeline CI pass test/lint/build/security và artifact tái lập được | **`PASS`** | **Đóng hoàn toàn CVE Critical (`CRITICAL = 0`)** trên `Run 46817265855` (`security-scan-strict.json` `status = PASS`, `REL-03` 3-clean-build Python lock identity `PASS` tại `Run 46817265700`, `release-manifest.json` cấp `production_candidate` đã ký Ed25519) | CI Strict Gate |
| **G05** | Staging chạy được cùng `@sha256` digest dự kiến lên Production | **`PASS` (Staging/Pilot cô lập)** | Cụm `crm-cskh-uat-staging-f76c101b` trên VPS `103.77.208.186` đang chạy đúng `@sha256:3dbca861539e...` (`10/10` `healthy`, HTTPS smoke `PASS`, Live không chạm) | Ops |
| **G06** | Schema migration & chạy lại `migrate ×2` an toàn trên bản sao `N-1` | **`PASS`** | `migrate ×2` `PASS` trên cả CI (`Run 46817265855`, `Run 46817270280` `NT21`) và trực tiếp trên site Pilot `uat-staging-f76c101b.cskh.internal` (bảo toàn dữ liệu legacy `< 8` ngày công) | Ops / CI |
| **G07** | Backup DB + public/private files + config/key đầy đủ, timer tự chạy & upload offsite tự động | **`BLOCKED`** (`BLK-INFRA-05`) | Timer và tạo gói sao lưu mã hóa cục bộ đã hoạt động; chờ Owner cấp đích lưu trữ ngoài VPS (`offsite-backup.env`) và kho lưu ký khóa độc lập | Chờ Owner cấp `BLK-INFRA-05` |
| **G08** | Restore drill `PASS` trên site cô lập kèm đo RTO thực tế | **`PASS`** | Khôi phục cô lập trên VPS (`142,598s`, Pha B Fernet Dương/Âm `PASS`) + kiểm chứng tự động `NT21` backup/restore đối chiếu 1:1 tại `Run 46817270280` | Ops / CI |
| **G09** | Cây quyết định Rollback / Feature disable / Forward-fix / Restore đã diễn tập | **`PASS`** | [`rollback-runbook.md`](./rollback-runbook.md) + diễn tập Cấp 1–4 (`N -> N-1` không hạ DB, Cấp 4 `all_post_restore_deltas_zero = true`) + Snapshot Pre-Pilot `20261202_131445` sẵn sàng khôi phục tức thì | Ops |
| **G10** | Không có lỗ hổng truy cập chéo PII theo P0–P3, `S01`–`S20` & Marketing `v6` | **`PASS`** | [`security-review.md`](./security-review.md), `g007=99/99 PASS`, kiểm thử ẩn PII sau bàn giao & `CSKH BOD Viewer` `0` PII trên UI + Excel | Security / CI |
| **G11** | Tài khoản bị khóa / điều chuyển `A → B → A` / đổi đội không để sót quyền thừa | **`PASS`** | `test_docshare_lifecycle`, `test_p1_ownership`, `marketing_crm.transfer_care_cycle` chuyển sạch `CRM Task`/lịch hẹn mở và thu hồi PII người cũ | Security / CI |
| **G12** | Toàn bộ `170` API, tệp riêng tư & xuất báo cáo có ủy quyền, kẹp trang, kiểm toán và khử PII | **`PASS`** | [`security-review.md`](./security-review.md) & [`api-contract.md`](./api-contract.md) (`170/170` `@frappe.whitelist()`, `0` `allow_guest=True`, chống CSV/XLSX formula injection) | Security / CI |
| **G13** | Nhập CSV/XLSX/XLS và phân phối trọng số không nhân đôi Lead, tối đa 1 đợt mở/NLĐ | **`PASS`** | `p1=212/212 PASS` (`Run 46817265720`), `NT06` đồng thời `PASS` (`Run 46817270280`), khóa duy nhất `active_lead_lock` & `INV-01 == 0` | Backend / CI |
| **G14** | `Contact Attempt`, `Call Log`, `CRM Task` & lịch phỏng vấn/nhận việc tách bạch, không đếm đôi | **`PASS`** | `p2=38/38 PASS` (`Run 46817265714`), `60/60` bài kiểm thử độc lập Marketing/KCN `PASS`, `INV-02..03 == 0` | Backend / CI |
| **G15** | SLA, QA, KPI `cskh-metrics-v2` & quy tắc cứng `Trên 7 ngày >= 8 ngày công thực tế` chính xác | **`PASS`** | `p3=57/57 PASS` (`Run 46817265731`), kiểm chứng Cohort `A + B + C + D = N` và chặn giả lập `7 ngày -> 8 ngày` | Backend / CI |
| **G16** | Dashboard & drill-down của `BOD`, `Leader`, `Staff` đúng phạm vi dữ liệu | **`PASS`** | `p3_ui=7/7 PASS`, đối chiếu 1:1 giữa Thẻ KPI ↔ Bảng nhân viên ↔ Danh sách chi tiết ↔ Xuất Excel | Backend / UI CI |
| **G17** | `scheduler`, hàng đợi RQ và tác vụ nền khởi động lại / chạy lại idempotent | **`PASS`** | Timer sức khỏe VPS + `NT20` kiểm chứng tiến trình nền & tải Marketing tại `Run 46817270280` `PASS` | Ops / CI |
| **G18** | Benchmark `S1` đo thực tế đầy đủ và trình ngưỡng SLO + sizing để phê duyệt | **`FAIL` (lịch sử VPS run4 cũ) / `PASS` `11/11` trên CI `S1` mới** | Trên digest mới `@sha256:3dbca861539e...` (`Run 46817265855`), toàn bộ **`11/11` `P4.md §9.2` đạt `PASS`** (`10k` phân phối trong `45,46s`, `50k` CSV trong `8,86s`, `SSR 7/7`, `JSON_API 20/20`). Chưa bắn tải lại trực tiếp trên VPS để bảo vệ tuyệt đối Live `crm.hrpartner.vn`; chờ cửa sổ đo VPS được Owner duyệt (nếu cần) | Chờ Owner duyệt kết quả mới / cửa sổ đo lại VPS |
| **G19** | Giám sát & cảnh báo hoạt động, đã kiểm chứng biên nhận trên kênh thực | **`BLOCKED`** (`BLK-GOV-06`, `BLK-INFRA-07`) | Timer giám sát nội bộ đã chạy; chờ Owner cấp `CSKH_OPERATOR_CONTACT` và `CSKH_ALERT_WEBHOOK_URL` vào `/etc/crm-cskh/alerting.env` để xác nhận biên nhận thật | Chờ Owner cấp `BLK-GOV-06` & `BLK-INFRA-07` |
| **G20** | Màn hình trọng yếu tiếng Việt đúng thuật ngữ tuyển dụng/chăm sóc NLĐ & khả năng truy cập | **`PASS`** | [`glossary-vi.md`](./glossary-vi.md), kiểm toán dịch thuật `missing = 0, untranslated = 0` (`1.670` dòng `vi.csv`) | UI / Localization |
| **G21** | Tài liệu hóa hợp đồng `170` API & chính sách tương thích schema migration | **`PASS`** | [`api-contract.md`](./api-contract.md) (`170/170` endpoints, `Class A/B/C/D`, `v6_0` additive migration) | Architecture / Ops |
| **G22** | Đại diện 4 vai trò nghiệp vụ (`BOD`, `CRM Admin`, `Leader`, `Staff`) thực hiện Pilot `NT22` & ký UAT | **`BLOCKED`** (`BLK-GOV-06`) | Môi trường Pilot cô lập (`uat-staging-f76c101b.cskh.internal:18444`), cấu hình mặc định §14, Backup Pre-Pilot và bộ biểu mẫu trống [`docs/operations/nt22-pilot/00..05`](../operations/nt22-pilot/00-dieu-kien-kich-hoat-va-tong-quan-nt22.md) + [`uat-report.md`](./uat-report.md) đã sẵn sàng 100% cho nhân sự thật thực hiện và ký | Chờ nhân sự 4 vai trò chạy Pilot & ký |
| **G23** | Phát hành Production bằng artifact bất biến đã duyệt, smoke & theo dõi sau phát hành đạt | **`BLOCKED`** *(Chưa thực hiện cutover Production theo chỉ đạo)* | Artifact bất biến `@sha256:3dbca861539e...` (`0` Critical CVE) và [`release-runbook.md`](./release-runbook.md) đã sẵn sàng; giữ nguyên `https://crm.hrpartner.vn` không chạm (`zero_live_mutation = true`) | Chờ quyết định Go-Live của Owner |
| **G24** | Operator nhận bàn giao vận hành riêng kèm bộ SOP, quyền hạn, sổ tay DR/sự cố và P4 Exit Report | **`BLOCKED`** (`BLK-INFRA-05`, `BLK-GOV-06`, `BLK-INFRA-07`) | Toàn bộ SOP [`operations-sop.md`](./operations-sop.md), [`backup-restore.md`](./backup-restore.md), [`monitoring-alerts.md`](./monitoring-alerts.md), [`release-runbook.md`](./release-runbook.md), [`rollback-runbook.md`](./rollback-runbook.md) đã hoàn chỉnh; chờ mở khóa `G07`/`G19` và Operator ký nhận | Chờ Owner & Operator ký nhận |

---

## 5. Sổ Tay Bàn Giao Vận Hành Day-2 & Mở Phiên Pilot `NT22`

1. **Thực hiện đợt thí điểm nghiệp vụ `NT22` / `G22` trên môi trường Pilot cô lập đã chuẩn bị sẵn:**
   - Môi trường `crm-cskh-uat-staging-f76c101b` (`https://uat-staging-f76c101b.cskh.internal:18444` trên `103.77.208.186`) đã chạy đúng image `@sha256:3dbca861539e...`, đã nạp danh mục chuẩn Mục 14 và đã có bản sao lưu trước Pilot (`20261202_131445`).
   - Quản trị CRM & Quản lý Marketing mở [`docs/operations/nt22-pilot/01-checklist-truoc-trong-sau-thi-diem-nt22.md`](../operations/nt22-pilot/01-checklist-truoc-trong-sau-thi-diem-nt22.md), thực hiện 5 kịch bản bắt buộc với nhân sự thật, ghi nhận vào biểu mẫu `03`, tổng hợp tại `04` và ký nghiệm thu 4 vai trò tại [`uat-report.md`](./uat-report.md) Mục 6.
2. **Kích hoạt Offsite Backup tự động (`G07`):**
   - Điền `/etc/crm-cskh/offsite-backup.env` (`0600`) từ [`offsite-backup.env.example`](../../deploy/compose/env/offsite-backup.env.example), lưu ký `backup-key` vào Password Vault độc lập và chạy `manage_backup_lifecycle.py record-key-escrow` + `audit-g07-gate`.
3. **Kích hoạt Kênh Cảnh báo Ngoài (`G19`):**
   - Điền `/etc/crm-cskh/alerting.env` (`0600`) từ [`alerting.env.example`](../../deploy/compose/env/alerting.env.example), bắn thử cảnh báo kiểm tra và xác thực bằng `check_health_and_invariants.py --verify-alert-receipt`.
4. **Ký nhận bàn giao Operator (`G24`) & Cutover Production (`G23`):**
   - Operator ký nhận tại [`operations-sop.md`](./operations-sop.md) Mục 7; khi Owner phê duyệt cửa sổ Go-Live, phát hành đúng digest bất biến `ghcr.io/nobita6986/crm-cskh@sha256:3dbca861539efb53d25c2898c6129bcd055929863180ff251e13e8946b2971f3` theo [`release-runbook.md`](./release-runbook.md).
