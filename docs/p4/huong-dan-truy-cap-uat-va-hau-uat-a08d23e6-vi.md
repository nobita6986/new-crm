# Hướng Dẫn Truy Cập UAT Cô Lập & Quy Trình Vệ Sinh Hậu UAT (`G22` — `sha256:a08d23e6…`, Cập Nhật Hậu Kiểm `v1.61`)

> **Hồ sơ lịch sử.** Tham chiếu [quy trình bàn giao hiện hành](../../README.md#quy-trình-bàn-giao-hiện-hành).

> **Tham chiếu:** Bản cập nhật bổ sung các yêu cầu vệ sinh bảo mật, thu hồi phiên và dọn dẹp hậu UAT của phiếu kiểm định `T1C v1.61` trên nền hướng dẫn gốc đã kiểm chứng tại `deploy/ops/evidence/p4-uat-access-and-ops-gates-from-2279a6e-20261121/UAT-access/03-huong-dan-ngan-truy-cap-uat-cho-nguoi-nghiem-thu-vi.md` (`Ops 7c8deda` / `manifest v58` giữ nguyên bất biến).

---

## 1. Thông Tin Nhận Qua Kênh An Toàn Riêng (Không Đưa Lên Git / Nhóm Chung)

Mỗi người nghiệm thu được Owner chỉ định vào 4 vai trò (**BOD**, **Quản trị CRM**, **Trưởng nhóm**, **Nhân viên**) nhận riêng đúng gói vai trò của mình qua kênh an toàn 1-1:
1. Khóa SSH đường hầm riêng: `cskh_uat_tunnel_<vai_tro>_ed25519` *(chỉ cho phép forward cục bộ tới `127.0.0.1:18444`, không có quyền shell)*.
2. Tệp chứng chỉ gốc nội bộ tạm thời: `uat-ca.crt`
   - Dấu vân tay **SHA-256**: `06:FF:11:51:DA:89:41:43:05:79:F1:B3:F3:80:F1:46:D3:A0:25:F7:20:F7:1E:58:F2:FC:78:F2:D8:CC:56:69`
   - Dấu vân tay **SHA-1 (Windows Thumbprint)**: `7C7C0D4161075186231D7B7A236E49445D67F6F1`
3. Tài khoản Frappe riêng (được gắn trực tiếp với họ tên người nhận cụ thể) & mật khẩu khởi tạo *(không dùng chung tài khoản, không dùng `Administrator`)*.

---

## 2. Ba Bước Kết Nối Từ Máy Người Nghiệm Thu

### Bước 2.1 — Khai báo tên miền UAT cô lập vào tệp `hosts`
- **Windows (PowerShell chạy quyền Administrator):**
  ```powershell
  Add-Content -Path "$env:SystemRoot\System32\drivers\etc\hosts" -Value "`n127.0.0.1 uat-staging-a08d23e6.cskh.internal"
  ```
- **macOS / Linux:**
  ```bash
  echo "127.0.0.1 uat-staging-a08d23e6.cskh.internal" | sudo tee -a /etc/hosts
  ```

### Bước 2.2 — Tin cậy chứng chỉ gốc nội bộ `uat-ca.crt`
Đối chiếu đúng SHA-256 `06:FF:11:51:DA:89:41:43:05:79:F1:B3:F3:80:F1:46:D3:A0:25:F7:20:F7:1E:58:F2:FC:78:F2:D8:CC:56:69`, sau đó cài đặt:
- **Windows (PowerShell thông thường — CurrentUser):**
  ```powershell
  Get-FileHash .\uat-ca.crt -Algorithm SHA256
  Import-Certificate -FilePath .\uat-ca.crt -CertStoreLocation Cert:\CurrentUser\Root
  ```
- **macOS:**
  ```bash
  shasum -a 256 ./uat-ca.crt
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
2. Mở trình duyệt truy cập **`https://uat-staging-a08d23e6.cskh.internal:18444/login`** *(tách biệt hoàn toàn khỏi Live CRM `https://crm.hrpartner.vn`)* và đăng nhập bằng tài khoản vai trò được cấp riêng.
3. Khi tạm nghỉ hoặc kết thúc phiên, nhấn `Ctrl + C` tại cửa sổ lệnh `ssh` để đóng đường hầm.

---

## 3. Phân Công Thực Hiện `F01–F30` Theo 4 Vai Trò & Dữ Liệu Đối Chứng Sẵn Có

| Vai trò | Tài khoản riêng | Các ca `F01–F30` phụ trách | Dữ liệu mẫu UAT đã chuẩn bị sẵn |
| :--- | :--- | :--- | :--- |
| **BOD** | `uat.bod@cskh-staging.internal` | **`F02, F25, F26, F27, F29`** *(5 ca)* | `/cskh/quality-overview`, `/cskh/employee-quality` (`Nhân viên A2` `86,47`, `Nhân viên B1` `N/A`), xuất CSV `CSKH Export Job` |
| **Quản trị CRM** | `uat.crmadmin@cskh-staging.internal` | **`F03–F11, F19–F21, F24`** *(13 ca)* | Chiến dịch UAT `k24id7va55` (`CAMP-UAT-G22`), `/cskh/import`, `/cskh/campaigns`, điều chuyển `uat.staff` ↔ `uat.staff-peerb` |
| **Trưởng nhóm** | `uat.teamlead@cskh-staging.internal` | **`F23, F28`** *(2 ca)* | Nhóm phụ trách `TEAM-A` (`9bua27djop`); nhóm đối chứng bị chặn `403 FORBIDDEN_SCOPE`: `TEAM-B` (`9c21eqe6k9`) |
| **Nhân viên** | `uat.staff@cskh-staging.internal` | **`F01, F12–F18, F22, F30`** *(10 ca)* | `8` hồ sơ được giao sẵn tại `/cskh/my-customers` (`29c00c703d`, `3399c4d0c5`, `34f1ee0a0a`, `3c32867411`, …); hồ sơ đồng nghiệp bị chặn `403`: `31542639cd` |

---

## 4. Ghi Nhận Kết Quả, Lỗi & Chữ Ký Thật (`G22`)

- Cổng `G22` chỉ đóng khi ghi nhận đầy đủ cho cả 4 vai trò: **họ tên người thực hiện thật**, **tài khoản vai trò riêng**, **digest `ghcr.io/nobita6986/crm-cskh@sha256:a08d23e6d9f60d4b2c6776fa3751e8616e629e24996a4acc9eb2a93c521eaaed`**, **kết quả `30/30` ca `F01–F30`** (nếu có lỗi phải ghi rõ bước lỗi, mức độ & bằng chứng khắc phục) và **thời điểm ký `signed_at` (ISO-8601)**.
- Bộ `25` kiểm tra RBAC/bảo mật tự động hiện có là **bằng chứng chuẩn bị UAT**, không thay thế nghiệm thu của người dùng thật.

---

## 5. Vệ Sinh Máy Trạm Người Nghiệm Thu Sau Khi Kết Thúc UAT (`Yêu Cầu Hậu UAT v1.61`)

Do `uat-ca.crt` là chứng chỉ gốc nội bộ tạm thời (TTL 30 ngày, không gắn `NameConstraints`), ngay sau khi hoàn tất và ký biên bản `G22`, **mỗi người nghiệm thu thực hiện gỡ bỏ chứng chỉ `uat-ca.crt`, dòng `hosts` và khóa SSH tạm trên máy cá nhân**:

1. **Đóng đường hầm SSH:** Nhấn `Ctrl + C` ở cửa sổ `ssh` đang mở.
2. **Gỡ chứng chỉ gốc `uat-ca.crt` khỏi kho tin cậy của máy:**
   - **Windows (PowerShell thông thường):**
     ```powershell
     Get-ChildItem Cert:\CurrentUser\Root\7C7C0D4161075186231D7B7A236E49445D67F6F1 | Remove-Item -Force
     ```
   - **macOS:**
     ```bash
     sudo security delete-certificate -Z 06FF1151DA8941430579F1B3F380F146D3A025F720F71E58F2FC78F2D8CC5669 /Library/Keychains/System.keychain
     ```
   - **Ubuntu / Debian Linux:**
     ```bash
     sudo rm -f /usr/local/share/ca-certificates/cskh-uat-ca.crt && sudo update-ca-certificates --fresh
     ```
3. **Gỡ dòng `uat-staging-a08d23e6.cskh.internal` khỏi tệp `hosts` & xóa tệp khóa tạm:**
   - **Windows (PowerShell chạy quyền Administrator):**
     ```powershell
     $h = "$env:SystemRoot\System32\drivers\etc\hosts"
     (Get-Content $h | Where-Object { $_ -notmatch 'uat-staging-a08d23e6\.cskh\.internal' }) | Set-Content -Path $h -Encoding ASCII
     Remove-Item .\cskh_uat_tunnel_*_ed25519, .\uat-ca.crt -Force -ErrorAction SilentlyContinue
     ```
   - **macOS:**
     ```bash
     sudo sed -i '' '/uat-staging-a08d23e6\.cskh\.internal/d' /etc/hosts
     rm -f ./cskh_uat_tunnel_*_ed25519 ./uat-ca.crt
     ```
   - **Ubuntu / Debian Linux:**
     ```bash
     sudo sed -i '/uat-staging-a08d23e6\.cskh\.internal/d' /etc/hosts
     rm -f ./cskh_uat_tunnel_*_ed25519 ./uat-ca.crt
     ```

---

## 6. Quy Trình Bảo Vệ Khóa CA, Thu Hồi Phiên & Hạ Stack Hậu UAT Trên VPS (`Dành Cho T1A / Ops — v1.61`)

### 6.1. Bảo vệ khóa riêng CA & TLS chỉ `root` đọc
- Khi khởi tạo TLS cho stack `crm-cskh-uat-staging-a08d23e6`, khóa riêng CA (`ca.key`) được sinh trong thư mục tạm `root:root` và **xóa ngay (`unlink`) sau khi ký chứng chỉ lá `server.crt`** (`0` tệp `ca.key` lưu lại trên đĩa VPS).
- Trong suốt thời gian vận hành UAT (hoặc nếu tái tạo CA tạm thời), mọi tệp khóa riêng CA/TLS (`ca.key` nếu có, `server.key` tại `/var/lib/docker/volumes/crm-cskh-uat-staging-a08d23e6_cert_data/_data/dynamic/server.key`, và khóa đường hầm tại `/opt/crm-cskh-uat-a08d23e6/secure-channel-bundles/`) **bắt buộc thuộc sở hữu `root:root` với quyền `0400`/`0600` bên trong thư mục `0700 root:root`** — tuyệt đối không cấp quyền đọc cho `group`, `other` hoặc tài khoản `cskh-uat-tunnel`.

### 6.2. Phân biệt thu hồi một người nghiệm thu với thu hồi toàn bộ phiên đường hầm
- **(A) Thu hồi riêng MỘT người nghiệm thu (`Single-User Revocation` — giữ nguyên phiên của 3 vai trò còn lại):**
  1. *Chặn kết nối SSH mới của vai trò đó:* Xóa đúng dòng khóa `g22-uat-tunnel-<vai_tro>@cskh-staging-20261121` khỏi `/home/cskh-uat-tunnel/.ssh/authorized_keys` *(lưu ý: xóa dòng `authorized_keys` chỉ chặn mở kết nối SSH mới, **không** tự cắt tiến trình `sshd` đang mở sẵn)*.
  2. *Ngắt tức thì phiên đang hoạt động của đúng người đó:*
     - Khóa tài khoản Frappe của đúng vai trò (`User.enabled = 0` và xóa phiên trong bảng `Sessions` đối với `uat.<vai_tro>@cskh-staging.internal` để thu hồi ngay mọi request HTTP/WebSocket đang mở theo cơ chế `F30`).
     - Nếu người đó vẫn đang mở đường hầm TCP, xác định đúng PID tiến trình con `sshd: cskh-uat-tunnel` của phiên đó (đối chiếu thời điểm/fingerprint khóa trong `journalctl -u ssh`) và chạy `kill -TERM <child_sshd_pid>` để chỉ đóng kết nối của người bị thu hồi, không làm gián đoạn 3 người còn lại.
- **(B) Thu hồi TOÀN BỘ phiên đường hầm (`All-Session Revocation` — cắt tức thì cả 4 vai trò):**
  1. Chặn mọi kết nối mới: `truncate -s 0 /home/cskh-uat-tunnel/.ssh/authorized_keys && usermod -L cskh-uat-tunnel`.
  2. Cắt tức thì mọi kết nối đường hầm SSH đang mở trên máy chủ: `pkill -KILL -u cskh-uat-tunnel`.
  3. Vô hiệu hóa toàn bộ tài khoản `uat.*@cskh-staging.internal` (`User.enabled = 0` + xóa toàn bộ session trên site UAT).

### 6.3. Thu hồi quyền UAT, gỡ cấu hình SSH tạm và hạ stack UAT sau khi `G22` hoàn tất
> **Điều kiện tiên quyết bắt buộc:** Chỉ thực hiện **sau khi** cổng `G22` đã được `T1C` xác nhận đạt yêu cầu và toàn bộ biên bản `F01–F30`, chữ ký thật của 4 vai trò, nhật ký kiểm thử cùng `SHA256SUMS.txt` đã được lưu trữ & kiểm chứng đầy đủ.

Trình tự dọn dẹp chuẩn trên `vps-3928` (tuyệt đối không chạm vào `crm-cskh-vps-staging`):
```bash
# 1. Thu hồi toàn bộ phiên và khóa đường hầm UAT đang mở
truncate -s 0 /home/cskh-uat-tunnel/.ssh/authorized_keys
usermod -L cskh-uat-tunnel
pkill -KILL -u cskh-uat-tunnel || true

# 2. Gỡ cấu hình SSH tạm, kiểm tra cú pháp sshd và xóa tài khoản bastion tạm
rm -f /etc/ssh/sshd_config.d/90-crm-cskh-uat-tunnel.conf
sshd -t && systemctl reload ssh
userdel -r cskh-uat-tunnel

# 3. Hạ toàn bộ stack UAT cô lập (kèm volumes) và xóa thư mục khóa/mật khẩu UAT tạm
docker compose --env-file /opt/crm-cskh-uat-a08d23e6/staging-dr-https.env \
  -f /opt/crm-cskh-ops-releases/caf6a8ef-20261118/deploy/compose.yaml \
  -f /opt/crm-cskh-ops-releases/caf6a8ef-20261118/deploy/compose.cskh-dr-https.yaml \
  -p crm-cskh-uat-staging-a08d23e6 down -v --remove-orphans
rm -rf /opt/crm-cskh-uat-a08d23e6

# 4. Xác minh cổng 18082/18444 đã đóng và Live CRM (10/10 containers) nguyên trạng
! ss -tln | grep -Eq ':18082\b|:18444\b'
docker ps --filter "name=crm-cskh-vps-staging" --format '{{.Names}}: {{.Status}}'
```
