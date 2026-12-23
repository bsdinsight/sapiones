# Sapiones Provisioning API

FastAPI nhỏ chạy **trên HOST** của VPS, biến form `sapiones.com/dang-ky` thành tenant
chạy được: xác thực email → clone DB template → tạo DNS Cloudflare. ~10–20s, không thao tác tay.

## Endpoint (khớp form BSD Website)
- `POST /v1/register/start` `{email,name,company,province,phone}` → gửi **mã 6 số** qua email → `{request_id}`
- `POST /v1/register/verify` `{request_id,code,password}` → provision → `{tenant_id, url}`
- `POST /v1/mail/send` `{tenant,token,kind,email,code|link_token}` → thư tài khoản của workspace: quên mật khẩu, mã đăng
  nhập app, thư mời (`tenant_mail.py`). Workspace tạo trước khi có token: `python3 tenant_mail.py enroll <ws>`.
  `/v1/reset/start|verify` cũ trả 410.
- `POST /v1/workspace/find` `{email}` → gửi về email đó danh sách địa chỉ workspace đã đăng ký; luôn trả lời giống nhau
  (`find_workspace.py`). Workspace không có email đăng ký: `python3 find_workspace.py contact <ws>`.
- `GET /v1/mail/status` → `{ok}`: máy chủ thư có đăng nhập được không, kết quả dùng lại 30 giây.
- `GET /v1/health`

## Cài trên VPS
```bash
cd /root/sapiones/provision-api
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && nano .env        # điền SMTP (Resend) + CF token + BIND_HOST
sudo cp sapiones-provision-api.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now sapiones-provision-api
```

## BIND_HOST — quan trọng
provision-api bind vào **IP gateway của docker network `sapiones_default`** (vd `172.18.0.1`),
KHÔNG `0.0.0.0` (khỏi lộ port ra internet) và KHÔNG `127.0.0.1` (cloudflared trong container
không tới được localhost của host). Lấy IP:
```bash
docker network inspect sapiones_default --format '{{range .IPAM.Config}}{{.Gateway}}{{end}}'
```
Nếu VPS bật `ufw` (default deny) → mở cho subnet docker:
```bash
ufw allow from 172.18.0.0/16 to any port 8088 proto tcp
```

## IP người gọi
Giới hạn số lần theo IP dùng `CF-Connecting-IP`, và chỉ tin header này khi kết nối đến từ cloudflared (`gioi_han.py`).
Mặc định dịch vụ hỏi Docker địa chỉ container `sapiones-cloudflared`; container tên khác thì đặt `CLOUDFLARED_CONTAINER`,
cloudflared chạy ngoài Docker thì đặt `TRUSTED_PROXIES` (IP hoặc dải) trong `.env`. Log có `TRUSTED_PROXY_NONE` nghĩa là
chưa tìm được cloudflared: giới hạn theo IP tạm bỏ, giới hạn theo email và giới hạn chung vẫn áp dụng. Tìm lại được thì log
có `TRUSTED_PROXY_OK`. Hai dòng này chỉ in khi trạng thái đổi.

## Hạn mức thư tài khoản
Số thư trong ngày ghi ở `billing.db` (không ghi email), khởi động lại dịch vụ không mất. Mức theo giờ của từng email giữ
trong bộ nhớ, khởi động lại thì về 0. Xem, đặt riêng, ngừng gửi: `python3 tenant_mail.py list | cap | lock | unlock`.

Gửi hỏng (502): chắc chắn thư chưa đi thì trả lại lượt giờ và lượt ngày; không rõ (hết giờ chờ) thì vẫn tính. Sau đó giãn
cách 30 giây với email đó, 10 giây với mọi thư nếu máy chủ thư hỏng. Thư bị từ chối riêng lẻ: trả lại tối đa 20 lượt mỗi
workspace mỗi giờ.

## Log khi tạo workspace lỗi
`PROVISION_FAILED ws=… rc=… step=… error=…`: `step` là bước **vừa bắt đầu** khi lỗi xảy ra (`tao_db`, `hau_xu_ly`,
`dat_cong_ty`, `dat_chu`, `license`, `goi_dich_vu`, `hoan_tat`). Log không ghi nội dung lỗi và thông tin khách.

## Cloudflare
- Tunnel **ingress** thêm route `register.sapiones.com → http://<BIND_HOST>:8088` (api chạy trên host)
  và route `*.sapiones.com → http://odoo:8069` (wildcard ingress — mọi gói đều dùng được).
- DNS: tạo proxied CNAME `register.sapiones.com → <tunnel-uuid>.cfargotunnel.com`. Mỗi tenant,
  app tự tạo CNAME `<id>.sapiones.com` qua CF API (token Zone.DNS:Edit cho sapiones.com).

## Test
```bash
curl -s http://<BIND_HOST>:8088/v1/health
curl -s -X POST https://register.sapiones.com/v1/register/start \
  -H 'Content-Type: application/json' \
  -d '{"email":"ban@congty.vn","name":"Chị Lan","company":"Công ty May ABC"}'
```
