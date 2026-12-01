# Bảo mật triển khai Rice Reborn

## Whitelist IP và mã hóa

Cài mới mặc định dùng SSH tunnel: backend chỉ nghe `127.0.0.1:8080`, máy nhà mở `http://127.0.0.1:18080` sau khi chạy lệnh tunnel được launcher in ra. Cloud Firewall chỉ mở cổng SSH cho IP public nhà, không mở public 8080. Khi IP nhà đổi, người vận hành cập nhật rule cloud. Script không tự thay firewall. Cập nhật giữ nguyên mode đã lưu; chọn menu **4 → 4 → 1** hoặc `rice-rebornctl access-set ssh` để chuyển bản cũ sang tunnel.

Whitelist ở security group/firewall VPS giới hạn nguồn kết nối. IP public nhà thường đại diện cả mạng nhà sau NAT, không định danh riêng một máy. Dùng đúng IP public/32 và cập nhật khi ISP đổi IP; kiểm tra rule IPv4/IPv6 và các cổng đang lắng nghe.

HTTP trực tiếp vẫn truyền mật khẩu, cookie và credentials nhập vào UI mà không mã hóa. Whitelist không chống được đọc/sửa traffic trên đường truyền. Dùng HTTPS hoặc SSH tunnel khi quản trị qua Internet.

| Điểm kiểm soát | IP cần cho phép |
|---|---|
| Firewall cổng UI/SSH của VPS | IP public nhà người vận hành |
| Trusted IP của Binance API key | IP outbound VPS dùng gọi Binance |

Binance REST, WebSocket tài khoản và Telegram dùng outbound TCP 443. Luồng giá Binance hiện dùng outbound TCP 9443. Whitelist UI và trusted IP ở Binance là hai cấu hình độc lập.

## Ba mode trong launcher

- **direct**: HTTP, bind 0.0.0.0, mặc định port 8080; người vận hành tự mở cổng web và whitelist IP ở firewall. Không coi HTTP là đường truyền bí mật.
- **ssh**: bind 127.0.0.1, HTTP ở hai đầu loopback; SSH mã hóa đoạn Internet. Không cần domain hoặc mở public 8080.
- **https**: bind 127.0.0.1, bật Secure cookie; reverse proxy TLS/chứng chỉ cấu hình riêng. Whitelist cổng public của proxy và chặn backend từ Internet.

```bash
sudo rice-rebornctl access-set ssh
sudo rice-rebornctl access-set direct
sudo rice-rebornctl access-set https
```

Mỗi lệnh tạm dừng/restart backend, BOT khởi động OFF. Không đổi firewall, SSH, SELinux, timezone hoặc tự cài chứng chỉ.

Trên máy nhà:

```powershell
ssh -N -L 127.0.0.1:18080:127.0.0.1:8080 user@IP-VPS
```

Đăng nhập `http://127.0.0.1:18080`. Bind 127.0.0.1 ở máy nhà giúp không chia sẻ tunnel cho cả LAN. Dùng SSH key; firewall SSH cũng giới hạn IP nhà.

RICE_ALLOWED_IPS là lớp phụ ở app, hỗ trợ IP/CIDR. App không tin X-Forwarded-For do client gửi. Loopback được phép cho health check/tunnel/proxy. Khi dùng proxy local, phải whitelist ở firewall/proxy; không dựa riêng vào allowlist của app.

## Các lớp bảo vệ trong mã

- CLI tạo mật khẩu bằng hash scrypt/Werkzeug; giới hạn thử đăng nhập, session 8 giờ. Đổi mật khẩu qua launcher yêu cầu dừng backend; session cũ bị thu hồi khi chạy lại.
- Cookie HttpOnly, SameSite=Strict; Secure ở mode HTTPS. CSRF cho mọi thao tác thay đổi; CSP/no-store và escape dữ liệu UI.
- Backend khóa ghi lệnh REAL mặc định, kể cả với một key có Spot Trade. Trong môi trường đã mở khóa, quyền key, trạng thái tài khoản, độ mới của giá và các kiểm tra nghiệp vụ vẫn áp dụng. Gateway chỉ có chức năng ghi lệnh Spot.
- Service user riêng rice, code/venv thuộc root. Unit có NoNewPrivileges, bỏ capabilities, chỉ cho ghi data, chặn home/devices/kernel và giới hạn RAM/tasks.
- Runtime lock chặn hai backend dùng cùng dữ liệu. Launcher khóa các thao tác triển khai chạy đồng thời, chuẩn bị venv và unit riêng, rồi sao lưu trước khi chuyển bản. `/readyz` kiểm tra khởi tạo và heartbeat local, cùng mã build được launcher đối chiếu. `/api/status` yêu cầu đăng nhập để xem tình trạng các kết nối.

## Giới hạn còn lại

- API secret, Telegram token, session signing key và backup là plaintext được bảo vệ bằng quyền filesystem, **chưa mã hóa at rest**. .env/session/backup quyền 600, thư mục backup 700. Root hoặc process chiếm quyền user app vẫn đọc được secret; sandbox không thay bảo vệ host.
- API Read giảm hậu quả tài chính nhưng vẫn đọc được dữ liệu tài khoản theo quyền key. Khi cấp Trade, key bị lộ có thể gây mất vốn qua giao dịch dù không bật rút tiền.
- Lock package cố định phiên bản đã kiểm thử, không bảo đảm không có CVE. Chỉ cài source/kho package tin cậy và tiếp tục cập nhật bảo mật.
- Launcher giữ các venv và backup cũ; người vận hành theo dõi dung lượng. Backup chứa env/session và database v1. `backup-verify` kiểm checksum và tính nhất quán SQLite trong thư mục tạm. Mã hóa bản sao trước khi mang ra khỏi VPS và giữ khóa giải mã tại máy quản trị. Logs và backtest được lưu riêng.
- Kiểm tra firewall, systemd sandbox, Binance Read và Telegram trên chính VPS theo quy trình nghiệm thu trong README.

Nguồn: [Ubuntu firewall](https://documentation.ubuntu.com/server/how-to/security/firewalls/), [OWASP TLS](https://cheatsheetseries.owasp.org/cheatsheets/Transport_Layer_Security_Cheat_Sheet.html), [Binance API key](https://www.binance.com/en/support/faq/detail/360002502072), [systemd sandbox](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html).
