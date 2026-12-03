# Dự Thảo Phụ Lục `P4-ADR-03-AMENDMENT-B0089DD3`: Ký Ngoại Tuyến Có Kiểm Soát & CI `Verify-Only` Cho Ứng Viên `main` (`cca2d911` / `b0089dd3`)

- **Mã tài liệu:** `P4-ADR-03-AMENDMENT-B0089DD3`
- **Trạng thái hiệu lực:** `PROPOSED_NOT_APPROVED` (`CEREMONY_AUTHORIZATION_PENDING` — **dừng ở bước chuẩn bị hồ sơ; chưa truy cập khóa riêng, chưa ký, chưa push và chưa phát sinh quyết định phê duyệt hay xác nhận chấp thuận vai trò của con người cho ứng viên này**)
- **Liên kết chuẩn:**
  - [`docs/p4/P4-ADR-03-ci-registry-and-promotion.md`](../../../docs/p4/P4-ADR-03-ci-registry-and-promotion.md) (§2.1, §2.3)
  - [`docs/root-plan/P4.md`](../../../docs/root-plan/P4.md) (§4.1, §4.3, §19 cổng `G04`, `G23`)
  - [`docs/p4/p4-02-pipeline-input-contract.md`](../../../docs/p4/p4-02-pipeline-input-contract.md) (§1, §4, §5)

---

## 1. Bối Cảnh & Phạm Vi Áp Dụng Độc Lập (Không Kế Thừa Chéo)

Theo [`docs/p4/P4-ADR-03-ci-registry-and-promotion.md`](../../../docs/p4/P4-ADR-03-ci-registry-and-promotion.md) (§2.1), luồng chuẩn ký `release-manifest.json` phạm vi `production_candidate` bên trong GitHub Environment `registry-build` yêu cầu phiên quản trị chủ kho `nobita6986` (`admin: true`). Khi chưa mở luồng quản trị `registry-build` trực tiếp trên kho cho lần phát hành này, phụ lục đề xuất cơ chế ký ngoại tuyến có kiểm soát đi kèm CI chỉ đọc (`Verify-Only`) **chỉ dành riêng** cho cặp ứng viên đã merge trên `main` và vượt qua kiểm định đầy đủ tại Run `47058824991`:

- **Source Commit SHA (`MAIN_SHA` trên `main`):** `cca2d911d3e4903c84052870c46dacbc333daa51`
  - `root_tree_sha`: `ef2815aa7cfb7d8356642288622b4cd5b5ae991b`
  - `apps_tree_sha`: `9ef72338137eea0b5842a532a230feee86e8332b`
  - `crm_cskh_tree_sha`: `320a84f3d972d89d8f89336984db93790c88e01c`
- **Canonical GHCR Digest (`APP_IMAGE`):** `ghcr.io/nobita6986/crm-cskh@sha256:b0089dd37ebebfdb142335298304c653e80e9be43d53c0ce4fc9c6318818684e`
- **OCI Config Image ID:** `sha256:ab0406865f0d3d2aa37e6c1a79cb8e28a896bd50bc1192fa1d571e8400e8bd78`
- **Bằng chứng kiểm định ứng viên gốc:** GitHub Actions Run [`47058824991`](https://github.com/nobita6986/new-crm/actions/runs/47058824991) (`p4-candidate-verify.yml`, `run_mode=full` trên `main`, `3/3` jobs `SUCCESS`, `415/415` bài kiểm P0–P3 `PASS`, `11/11` ma trận benchmark S1 `PASS`, `strict` security scan `PASS` với `CRITICAL = 0`, `secrets = 0`).
- **Khóa công khai chính thức (`key_id = cskh-prod-ed25519-20261119`):**
  - `PEM SHA-256`: `6354f031f1128495f06227e21a0afe9bdba7d33c6f42487841ba7e6b53edd308`
  - `DER SPKI SHA-256`: `b1ed6b9e26baa2ef6e415e96a99456d59020111c434c70a7bb73b96ca0627931`
- **Cờ phạm vi triển khai khóa cứng:** `deploy_to_staging = false` (phạm vi chỉ dừng ở ký và kiểm chứng `release-manifest.json`; không tự động triển khai Staging/Pilot/Production, không thao tác VPS, không mở NT22).

### 1.1. Định Danh Phát Hành Ở Trạng Thái Đề Xuất (`PROPOSED`) & Căn Cứ Xác Minh

Hai trường định danh chuỗi phát hành dưới đây được ghi nhận tường minh ở trạng thái **`PROPOSED`** để `System_Owner` / `T0` phê duyệt trước nghi thức ký:

1. **`release_id` (`PROPOSED`):** `crm-cskh-20261203-001`
   - **Căn cứ:** Ứng viên phát hành chính thức đầu tiên được tạo trực tiếp từ `main` (`cca2d911d3e4903c84052870c46dacbc333daa51`) ngày `2026-12-03` tại Run `47058824991`, tuân thủ biểu thức chính quy hợp lệ của `release_manifest.py` (`^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$`).
2. **`previous_release_id` (`PROPOSED`):** `null` (đầu vào CLI `--previous-release-id ""`)
   - **Trạng thái chuỗi phát hành:** `PREVIOUS_PRODUCTION_RELEASE_UNRESOLVED` (`initial_go_live_asserted = false` cho đến khi `System_Owner` / `T0` chốt quyết định phát hành đầu tiên).
   - **Căn cứ đối soát thực chứng 3 lớp trên kho chính thức `nobita6986/new-crm`:**
     - **Lớp 1 — Git Tags (`git tag -l`):** `0` tag phát hành tồn tại trên kho.
     - **Lớp 2 — GitHub Releases (`gh release list --repo nobita6986/new-crm`):** `0` bản phát hành chính thức đã công bố.
     - **Lớp 3 — Lịch sử workflow phát hành P4 (`p4-release.yml` và `p4-production.yml`):** `0` lần chạy (`total_count = 0`); chưa từng có `release-manifest.json` phạm vi `production_candidate` nào được ký bằng khóa chính thức `cskh-prod-ed25519-20261119` và triển khai Production trước thời điểm lập hồ sơ này (phiên bản tiền-P4 đang chạy trên môi trường thực tế không thuộc chuỗi manifest P4 có chữ ký Ed25519).
3. **Thông số kỹ thuật khóa theo mã nguồn `main` (`cca2d911`):**
   - `environment_scope = production_candidate`
   - `migration_revision = crm_cskh.patches.v6_0.marketing_crm_lifecycle`
   - `kpi_formula_version = cskh-metrics-v2`

### 1.2. Điều Khoản Không Kế Thừa Chéo

PR #18 (`codex/offline-release-verification`) chỉ được dùng làm tài liệu tham chiếu kiến trúc kiểm chứng. Phụ lục này **không** gộp nguyên PR #18 và **tuyệt đối không** mang sang bất kỳ gói ký, chữ ký, quyết định ủy quyền, xác nhận chấp thuận lưu ký hay mã băm ghim nào của các ứng viên trước đây. Mọi văn bản phê duyệt hoặc chấp thuận trước thời điểm hình thành ứng viên `b0089dd3` (`2026-12-03T07:42:23Z`) đều bị bộ kiểm chứng từ chối tự động (`fail-closed`).

---

## 2. Các Kiểm Soát Bù Đắp Bắt Buộc (`Fail-Closed Controls`)

1. **Phê duyệt trước khi ký (`PRE_SIGNING_APPROVAL`) & Xác minh độc lập của `T1C`:**
   - Phải có quyết định phê duyệt phụ lục `P4-ADR-03-AMENDMENT-B0089DD3` được ban hành **trước thời điểm bắt đầu nghi thức ký** (`2026-12-03T07:42:23Z <= decided_at_utc < ceremony_started_at_utc`; cấm `POST_SIGNING_APPROVAL`), chốt rõ `release_id`, `previous_release_id`, `deploy_to_staging = false`, danh tính người thực thi ký (`authorized_operator_identity`), người giữ khóa (`appointed_custodian_identity`) và chế độ lưu ký khóa (`accepted_custody_mode`).
   - `T1C` kiểm tra độc lập nguồn gốc phê duyệt và hồ sơ xác nhận vai trò trước khi mở nghi thức ký (`t1c_pre_signing_verified_at_utc <= ceremony_started_at_utc`), đồng thời hậu kiểm biên nhận nghi thức ký sau khi ký (`ceremony_completed_at_utc <= verified_at_utc`). Bộ kiểm chứng từ chối mọi trường hợp tự neo thẩm quyền bằng cờ hoặc mã băm tự tính.
2. **Xác nhận vai trò Người giữ khóa / Người ký & Tuyên bố trung thực về lưu ký:**
   - Cá nhân được chỉ định làm Người giữ khóa (`custodian_identity`) và Người ký (`operator_identity`) phải ký xác nhận từ mẫu `custody-and-operator-acceptance.template.json` thành bản thực thi `custody-and-operator-acceptance.json` trước khi mở khóa (`owner_decided_at_utc <= custody_accepted_at_utc <= ceremony_started_at_utc`).
   - **Tuyên bố trung thực về lưu ký khóa cục bộ:** Quyền truy cập NTFS ACL và bản sao mã hóa Windows DPAPI trên cùng máy/profile (`DUONGPC\Admin`) **không phải** bản sao lưu ngoại tuyến độc lập ngoài máy, không tương đương HSM/enclave phần cứng và không đồng nhất với việc chạy GitHub Environment `registry-build`. Nếu chọn `independent_owner_offline_backup_verified`, bản sao mã hóa phải nằm ngoài thư mục khóa máy trạm và khác mã băm DPAPI cùng máy; nếu chọn `owner_accepted_same_machine_dpapi_custody`, người có thẩm quyền phê duyệt phải ghi nhận rõ việc chấp nhận rủi ro mất máy/profile đơn điểm và giữ nguyên vật liệu khóa hiện hành (`authorize_delete_plaintext_release_signing_key = false`).
3. **Tách biệt 12 Tệp Core Bundle, Hồ Sơ Tiền Ký và Annex Quản Trị 4 Tệp:**
   - **Public Inputs / Core Bundle (`bundles/b0089dd3/`):** Ở giai đoạn chuẩn bị chỉ chứa đúng **9 đầu vào công khai** khóa bởi `PUBLIC_INPUTS_SHA256SUMS.txt` (`0` tệp ký). Sau nghi thức ký hợp lệ mới niêm phong đúng **12 tệp cốt lõi** (`9` đầu vào công khai + `release-manifest.json` + `release-manifest.json.sig` + `release-manifest.envelope.json`) khóa bởi `SHA256SUMS.txt` (`FINAL_BUNDLE_SUMS_SHA`).
   - **Pre-Ceremony Staging (`pre_ceremony_staging/b0089dd3/`):** Chứa hồ sơ tiền ký `pre-ceremony-dossier.json`, bản dự thảo chưa ký `release-manifest.json` và 2 mẫu chưa thực thi (`owner-offline-signing-approval.template.json`, `custody-and-operator-acceptance.template.json`).
   - **Governance Annex (`governance/b0089dd3/`):** Khi hoàn tất nghi thức ký và hậu kiểm, chứa đúng **4 tệp JSON quản trị** (`owner-offline-signing-approval.json`, `custody-and-operator-acceptance.json`, `ceremony-execution-receipt.json`, `t1c-independent-ceremony-verification.json`) khóa bởi `GOVERNANCE_ANNEX_SHA256SUMS.txt` (`PINNED_GOVERNANCE_ANNEX_SUMS_SHA`).
4. **CI `Verify-Only` Không Secret & Quét Trivy Tươi `<= 24h` (`DK-03`):**
   - Workflow `.github/workflows/p4-offline-signed-verify.yml` chạy với `permissions: contents: read`, `persist-credentials: false`, không gắn bất kỳ GitHub Environment hay secret đặc quyền nào, ghim toàn bộ GitHub Actions theo commit SHA 40 ký tự, checkout tách biệt `cca2d911d3e4903c84052870c46dacbc333daa51` để chạy bộ kiểm định gốc, đối chiếu trực tiếp manifest + OCI config blob + labels trên GHCR, và quét trực tiếp `ghcr.io/nobita6986/crm-cskh@sha256:b0089dd37ebebfdb142335298304c653e80e9be43d53c0ce4fc9c6318818684e` với tuổi Trivy DB `<= 24h`, `PyJWT 2.15.1` metadata khớp băm, `CRITICAL == 0`, `secrets == 0`, `exceptions == []` (kiểm cứng `VerifiedCandidateOciConfigDigest == IMAGE_ID` và `Metadata.ImageID == IMAGE_ID` trên cả `overlay2` lẫn `containerd`).

---

## 3. Trạng Thái Phê Duyệt & Thực Thi Hiện Tại

- **Quyết định phê duyệt của `System_Owner` / `T0`:** `PENDING` *(mẫu đã lập tại `pre_ceremony_staging/b0089dd3/owner-offline-signing-approval.template.json`, chưa ban hành)*
- **Xác nhận vai trò Người giữ khóa / Người ký:** `PENDING` *(mẫu đã lập tại `pre_ceremony_staging/b0089dd3/custody-and-operator-acceptance.template.json`, chưa thực thi)*
- **Xác minh độc lập của `T1C`:** `PENDING` *(hồ sơ tiền ký đang bàn giao để `T1C` rà soát)*
- **Truy cập khóa riêng / Ký ngoại tuyến / Push lên `origin`:** `NOT_EXECUTED` (`key_access_performed = false`, `signing_performed = false`, `push_performed = false`)
- **`deploy_to_staging`:** `false`
- **Cổng `G04` / `G23`:** Giữ nguyên `G04` chưa đóng theo phụ lục này và `G23 = NO-GO`.
