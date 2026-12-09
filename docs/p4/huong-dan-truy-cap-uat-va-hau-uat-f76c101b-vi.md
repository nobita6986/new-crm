# Hướng Dẫn Truy Cập UAT Cô Lập & Quy Trình Vệ Sinh Hậu UAT (`G22` — `3d0c474` / `sha256:f76c101b…`)

> **Hồ sơ lịch sử.** Tham chiếu [quy trình bàn giao hiện hành](../../README.md#quy-trình-bàn-giao-hiện-hành).

> **Ứng viên nghiệm thu cuối đang chạy trên môi trường UAT cô lập:** Commit `3d0c47486c78c09a966a3ea9100c477f53fe6a79` / Digest **`ghcr.io/nobita6986/crm-cskh@sha256:f76c101b0d102977d3b185da531797c0c10b02bbdd648214fe6cef76525c1d7c`** *(đã thay thế stack UAT tiền nhiệm `a08d23e6…` sau khi hoàn tất nghiệm thu Staging `G03/G05/G06`, `G18 = PASS` `35/35` SLO và xác nhận nghiệm thu kỹ thuật của `T1C` tại `v1.70`; toàn bộ bằng chứng lịch sử của `a08d23e6…` và gói `G18` tại `895907d` được giữ nguyên bất biến)*.

---

## 1. Thông Tin Nhận Qua Kênh An Toàn Riêng (Không Đưa Lên Git / Nhóm Chung)

Mỗi người nghiệm thu được Owner chỉ định vào 4 vai trò (**BOD**, **Quản trị CRM**, **Trưởng nhóm**, **Nhân viên**) nhận riêng đúng gói vai trò của mình qua kênh an toàn 1-1:
1. Khóa SSH đường hầm riêng: `cskh_uat_tunnel_<vai_tro>_ed25519` *(chỉ cho phép forward cục bộ tới `127.0.0.1:18444`, không có quyền shell)*.
2. Tệp chứng chỉ gốc nội bộ tạm thời: `uat-ca.crt`
   - Dấu vân tay **SHA-256**: `F0:11:B7:C4:53:24:8D:23:B7:6D:B9:25:98:E2:30:D2:69:64:FD:85:FE:C0:52:1C:51:83:C7:07:D9:3A:3F:1C`
   - Dấu vân tay **SHA-1 (Windows Thumbprint)**: `ED33E13F2FF091082A8F8C8FC1C7C2953425AD04`
3. Tài khoản Frappe riêng (được gắn trực tiếp với họ tên người nhận cụ thể) & mật khẩu khởi tạo *(không dùng chung tài khoản, không dùng `Administrator`)*.

---

## 2. Ba Bước Kết Nối Từ Máy Người Nghiệm Thu

### Bước 2.1 — Khai báo tên miền UAT cô lập vào tệp `hosts`
- **Windows (PowerShell chạy quyền Administrator):**
  ```powershell
  Add-Content -Path "$env:SystemRoot\System32\drivers\etc\hosts" -Value "`n127.0.0.1 uat-staging-f76c101b.cskh.internal"
  ```
- **macOS / Linux:**
  ```bash
  echo "127.0.0.1 uat-staging-f76c101b.cskh.internal" | sudo tee -a /etc/hosts
  ```

### Bước 2.2 — Tin cậy chứng chỉ gốc nội bộ `uat-ca.crt`
Đối chiếu đúng SHA-256 `F0:11:B7:C4:53:24:8D:23:B7:6D:B9:25:98:E2:30:D2:69:64:FD:85:FE:C0:52:1C:51:83:C7:07:D9:3A:3F:1C`, sau đó cài đặt:
- **Windows (PowerShell thông thường — CurrentUser):**
  ```powershell
  Import-Certificate -FilePath .\uat-ca.crt -CertStoreLocation Cert:\CurrentUser\Root
  ```
- **macOS:**
  ```bash
  sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain ./uat-ca.crt
  ```
- **Ubuntu / Debian Linux:**
  ```bash
  sudo cp ./uat-ca.crt /usr/local/share/ca-certificates/cskh-uat-ca.crt && sudo update-ca-certificates
  ```

### Bước 2.3 — Mở đường hầm HTTPS có kiểm soát & Đăng nhập
1. Đặt quyền khóa riêng (trên macOS/Linux chạy `chmod 600 ./cskh_uat_tunnel_<vai_tro>_ed25519`) rồi giữ cửa sổ lệnh mở trong suốt phiên UAT:
   ```bash
   ssh -N -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes -L 127.0.0.1:18444:127.0.0.1:18444 -i ./cskh_uat_tunnel_<vai_tro>_ed25519 cskh-uat-tunnel@103.77.208.186
   ```
2. Mở trình duyệt truy cập **`https://uat-staging-f76c101b.cskh.internal:18444/login`** *(tách biệt hoàn toàn khỏi Live CRM `https://crm.hrpartner.vn`)* và đăng nhập bằng tài khoản vai trò được cấp riêng.
3. Khi tạm nghỉ hoặc kết thúc phiên, nhấn `Ctrl + C` tại cửa sổ lệnh `ssh` để đóng đường hầm.

---

## 3. Phân Công Thực Hiện `F01–F30` Theo 4 Vai Trò & Dữ Liệu Đối Chứng Sẵn Có

| Vai trò | Tài khoản riêng | Các ca `F01–F30` phụ trách | Dữ liệu mẫu UAT đã chuẩn bị sẵn trên `f76c101b…` |
| :--- | :--- | :--- | :--- |
| **BOD** | `uat.bod@cskh-staging.internal` | **`F02, F25, F26, F27, F29`** *(5 ca)* | `/cskh/quality-overview`, `/cskh/employee-quality`, xuất CSV `CSKH Export Job` |
| **Quản trị CRM** | `uat.crmadmin@cskh-staging.internal` | **`F03–F11, F19–F21, F24`** *(13 ca)* | Chiến dịch UAT `erait5tocc` (`CAMP-UAT-G22`), `/cskh/import`, `/cskh/campaigns`, điều chuyển `uat.staff` ↔ `uat.staff-peerb` |
| **Trưởng nhóm** | `uat.teamlead@cskh-staging.internal` | **`F23, F28`** *(2 ca)* | Nhóm phụ trách `TEAM-A` (`er5s5f9urq`); nhóm đối chứng bị chặn `403 FORBIDDEN_SCOPE`: `TEAM-B` (`er85t0qerm`) |
| **Nhân viên** | `uat.staff@cskh-staging.internal` | **`F01, F12–F18, F22, F30`** *(10 ca)* | `8` hồ sơ được giao sẵn tại `/cskh/my-customers` (`erik47l89c`, `erpdv3bm1f`, `errehfee97`, `ertpmsqn33`, …); hồ sơ đồng nghiệp bị chặn `403`: `es9sor3bgv` |

---

## 4. Ghi Nhận Kết Quả, Lỗi & Chữ Ký Thật (`G22`)

- Cổng `G22` chỉ đóng khi ghi nhận đầy đủ cho cả 4 vai trò: **họ tên người thực hiện thật**, **tài khoản vai trò riêng**, **digest `ghcr.io/nobita6986/crm-cskh@sha256:f76c101b0d102977d3b185da531797c0c10b02bbdd648214fe6cef76525c1d7c`**, **kết quả `30/30` ca `F01–F30`** và **thời điểm ký `signed_at` (ISO-8601)**.
- Bộ `25` kiểm tra RBAC/bảo mật tự động hiện có là **bằng chứng chuẩn bị UAT**, không thay thế nghiệm thu của người dùng thật.

---

## 5. Vệ Sinh Máy Trạm Người Nghiệm Thu Sau Khi Kết Thúc UAT (`Yêu Cầu Hậu UAT v1.61`)

Ngay sau khi hoàn tất và ký biên bản `G22`, mỗi người nghiệm thu gỡ bỏ chứng chỉ `uat-ca.crt`, dòng `hosts` và khóa SSH tạm trên máy cá nhân:

1. **Đóng đường hầm SSH:** Nhấn `Ctrl + C` ở cửa sổ `ssh` đang mở.
2. **Gỡ chứng chỉ gốc `uat-ca.crt` khỏi kho tin cậy của máy:**
   - **Windows (PowerShell thông thường):**
     ```powershell
     Get-ChildItem Cert:\CurrentUser\Root\ED33E13F2FF091082A8F8C8FC1C7C2953425AD04 | Remove-Item -Force
     ```
   - **macOS:**
     ```bash
     sudo security delete-certificate -Z F011B7C453248D23B76DB92598E230D26964FD85FEC0521C5183C707D93A3F1C /Library/Keychains/System.keychain
     ```
   - **Ubuntu / Debian Linux:**
     ```bash
     sudo rm -f /usr/local/share/ca-certificates/cskh-uat-ca.crt && sudo update-ca-certificates --fresh
     ```
3. **Gỡ dòng `uat-staging-f76c101b.cskh.internal` khỏi tệp `hosts` & xóa tệp khóa tạm:**
   - **Windows (PowerShell chạy quyền Administrator):**
     ```powershell
     $h = "$env:SystemRoot\System32\drivers\etc\hosts"
     (Get-Content $h | Where-Object { $_ -notmatch 'uat-staging-(a08d23e6|177df99a|f76c101b)\.cskh\.internal' }) | Set-Content -Path $h -Encoding ASCII
     Remove-Item .\cskh_uat_tunnel_*_ed25519, .\uat-ca.crt -Force -ErrorAction SilentlyContinue
     ```
   - **macOS:**
     ```bash
     sudo sed -i '' '/uat-staging-f76c101b\.cskh\.internal/d' /etc/hosts
     rm -f ./cskh_uat_tunnel_*_ed25519 ./uat-ca.crt
     ```
   - **Ubuntu / Debian Linux:**
     ```bash
     sudo sed -i '/uat-staging-f76c101b\.cskh\.internal/d' /etc/hosts
     rm -f ./cskh_uat_tunnel_*_ed25519 ./uat-ca.crt
     ```

---

## 6. Quy Trình Bảo Vệ Khóa CA, Thu Hồi Phiên & Hạ Stack Hậu UAT Trên VPS (`Dành Cho T1A / Ops — v1.61`)

### 6.1. Bảo vệ khóa riêng CA & TLS chỉ `root` đọc
- Khóa riêng CA (`ca.key`) được sinh trong thư mục tạm `root:root` khi khởi tạo TLS cho `crm-cskh-uat-staging-f76c101b` và **xóa ngay (`unlink`) ngay sau khi ký chứng chỉ lá `server.crt`** (`0` tệp `ca.key` trên đĩa VPS, đã kiểm chứng bằng quét hệ thống tệp JSON).
- Mọi tệp khóa riêng (`server.key` trong volume `crm-cskh-uat-staging-f76c101b_cert_data` và khóa đường hầm tại `/opt/crm-cskh-uat-f76c101b/secure-channel-bundles/`) thuộc sở hữu `root:root` với quyền `0400`/`0600` bên trong thư mục `0700 root:root`.

### 6.2. Phân biệt thu hồi một người nghiệm thu với thu hồi toàn bộ phiên đường hầm
- **(A) Thu hồi riêng MỘT người nghiệm thu (`Single-User Revocation` — giữ nguyên phiên của 3 vai trò còn lại):**
  1. Xóa đúng dòng khóa `g22-uat-tunnel-<vai_tro>@cskh-staging-20261121` trong `/home/cskh-uat-tunnel/.ssh/authorized_keys`.
  2. Khóa tài khoản Frappe `uat.<vai_tro>@cskh-staging.internal` (`User.enabled = 0` + xóa bảng `Sessions`) và chạy `kill -TERM <child_sshd_pid>` trên đúng tiến trình con `sshd: cskh-uat-tunnel` của người đó.
- **(B) Thu hồi TOÀN BỘ phiên đường hầm (`All-Session Revocation`):**
  `truncate -s 0 /home/cskh-uat-tunnel/.ssh/authorized_keys && usermod -L cskh-uat-tunnel && pkill -KILL -u cskh-uat-tunnel` + khóa toàn bộ `uat.*@cskh-staging.internal`.

### 6.3. Thu hồi quyền UAT, gỡ cấu hình SSH tạm và hạ stack UAT sau khi `G22` hoàn tất
Chỉ thực hiện **sau khi** `G22` được `T1C` xác nhận đạt yêu cầu và toàn bộ bằng chứng + chữ ký đã lưu đầy đủ:
```bash
truncate -s 0 /home/cskh-uat-tunnel/.ssh/authorized_keys
usermod -L cskh-uat-tunnel
pkill -KILL -u cskh-uat-tunnel || true
rm -f /etc/ssh/sshd_config.d/90-crm-cskh-uat-tunnel.conf
sshd -t && systemctl reload ssh
userdel -r cskh-uat-tunnel
docker compose --env-file /opt/crm-cskh-uat-f76c101b/staging-dr-https.env \
  -f /opt/crm-cskh-ops-releases/caf6a8ef-20261118/deploy/compose.yaml \
  -f /opt/crm-cskh-ops-releases/caf6a8ef-20261118/deploy/compose.cskh-dr-https.yaml \
  -p crm-cskh-uat-staging-f76c101b down -v --remove-orphans
rm -rf /opt/crm-cskh-uat-f76c101b
```
