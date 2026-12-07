# Dự thảo phụ lục P4-ADR-03-AMENDMENT-ED8B69C2

**Trạng thái** `PROPOSED_NOT_APPROVED`. Phạm vi chuẩn là [docs/p4/P4-ADR-03-ci-registry-and-promotion.md](../../../docs/p4/P4-ADR-03-ci-registry-and-promotion.md).

## Ứng viên

- Source `d99c0bfbbccc1b2f0dc751660e611e9e9b2a7ee8`
- Root tree `443e311508c097f898d42125303ef12ad19d7e68`
- Apps tree `846816fc6147489147b89b0c1f9df0233cb80630`
- CRM-CSKH tree `15a425d463fe221090ae527ed35435a57a5434c4`
- Image `ghcr.io/nobita6986/crm-cskh@sha256:ed8b69c25a96b6a6b07ab265db75ee79caa50847062c26e8deac53157df9f4e3`
- OCI config `sha256:361e8b1bd7d2ce4c1dd4fe037e806f3c09bfdfa0cd2b19598833436d2fbb1e22`
- Khóa công khai chính thức `cskh-prod-ed25519-20261119` với DER SPKI SHA-256 `b1ed6b9e26baa2ef6e415e96a99456d59020111c434c70a7bb73b96ca0627931`
- Release ID đề xuất `crm-cskh-20261207-001` và `deploy_to_staging = false`

GitHub Actions đã xác nhận CI kiểm tra mã ở lượt 47825734627 và build, hồi quy, S1 ở lượt 47825734847. Chữ ký CI dùng cho kiểm tra ứng viên. Lượt Verify-Only chính thức cần chữ ký Ed25519 từ khóa công khai được định danh ở trên.

## Thứ tự thực thi

1. Xác minh file công khai, source, cây Git, OCI config, SBOM và strict scan. Lưu kết luận độc lập trước khi chốt quyết định cho riêng digest này.
2. Ghi nhận quyết định `PRE_SIGNING_APPROVAL` của Owner hoặc T0 theo ủy quyền và xác nhận riêng của người giữ khóa/người ký. Ghi rõ phương án lưu ký và tình trạng bản sao khôi phục. Bản DPAPI cùng máy và profile thuộc phạm vi lưu ký cục bộ.
3. Người ký thực hiện trên máy trạm đã cô lập mạng, giữ nguyên PEM, xác minh tại chỗ rồi bàn giao đầu ra công khai. Bên kiểm định độc lập đối chiếu biên nhận, chữ ký và các hash trước khi neo bundle và annex.
4. Verify-Only chạy với quyền đọc, kiểm hash và chữ ký, rồi quét đúng digest bằng Trivy DB cập nhật trong 24 giờ. Kết luận G04 chỉ được ghi khi bản kiểm định chính thức đạt. G18, NT22 và G23 cần các cổng riêng.

## Lịch sử phát hành

GitHub không ghi nhận tag phát hành, GitHub Release hoặc lượt workflow P4 release/production tại thời điểm rà soát. Ứng viên `b0089dd3` từng được ký và kiểm chứng như một ứng viên; kho không ghi nhận việc đưa ứng viên đó lên Production. Lịch sử Production chưa được giải quyết đầy đủ. Đề xuất giữ `previous_release_id = null`, `PREVIOUS_PRODUCTION_RELEASE_UNRESOLVED` và `initial_go_live_asserted = false`. Quyết định, xác nhận vai trò, chữ ký và trust anchors dành cho `b0089dd3` có phạm vi riêng.
