# -*- coding: utf-8 -*-
"""Thư tài khoản của workspace: quên mật khẩu, mã đăng nhập app, thư mời.

Workspace mới không có máy chủ thư, nên gọi về đây (module sapiones_auth_reset):

  POST /v1/mail/send {tenant, token, kind, email, code|link_token} → {ok}
    kind = reset    mã 6 số đặt lại mật khẩu
           app_otp  mã 6 số đăng nhập app nhân viên
           invite   link tạo mật khẩu cho người được mời        (link_token)
           relink   link đặt lại do quản trị viên gửi từ hồ sơ  (link_token)

Nội dung thư cố định và máy chủ tự ghép địa chỉ https://<tenant>.<miền>, nên không dùng để gửi nội dung tuỳ ý được.
Workspace tự sinh, tự kiểm mã; ở đây không lưu, không ghi mã vào log. Xác thực bằng token của workspace: token gửi thư
riêng (bảng mail_tokens) hoặc token tính tiền (billing.py).

  python3 tenant_mail.py enroll <ws>    cấp token gửi thư cho workspace chưa có token (không bật saas / tính tiền)
  python3 tenant_mail.py list           workspace nào đã gửi được (không in token)
"""
import os
import re
import subprocess
import sys
import threading
import time

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import billing

router = APIRouter()
CODE_TTL_MIN = 10          # khớp thời hạn mã trong Odoo
# kind: (mỗi email / giờ, mỗi workspace / giờ, mỗi workspace / ngày)
LIMITS = {
    'reset': (5, 60, 200),
    'app_otp': (10, 300, 1000),
    'invite': (3, 60, 200),
    'relink': (3, 60, 200),
}
# Workspace demo công khai: không gửi thư tài khoản.
BLOCKED = {t.strip() for t in os.environ.get('MAIL_BLOCKED_TENANTS', 'demo,may,fnb,nganhang,kpidemo').split(',')
           if t.strip()}
EMAIL_RE = re.compile(r'^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$')
LINK_TOKEN_RE = re.compile(r'[A-Za-z0-9_=-]{20,600}')
WS_RE = re.compile(r'^[a-z0-9][a-z0-9-]{2,30}$')
SCHEMA = ('CREATE TABLE IF NOT EXISTS mail_tokens (tenant TEXT PRIMARY KEY, token_hash TEXT NOT NULL, '
          'created_at TEXT NOT NULL);')

send_mail = None           # app.py gán: send_mail(to, tiêu đề, nội dung)
base_domain = 'sapiones.com'   # app.py gán theo BASE_DOMAIN
_RATE = {}
_rate_lock = threading.Lock()


def _err(code, error):
    return JSONResponse(status_code=code, content={'ok': False, 'error': error})


def _rate_ok(key, limit, window=3600):
    now = time.time()
    with _rate_lock:
        if len(_RATE) > 5000:
            for k in [k for k, v in _RATE.items() if not v or now - v[-1] > 86400]:
                _RATE.pop(k, None)
        arr = [t for t in _RATE.get(key, []) if now - t < window]
        ok = len(arr) < limit
        if ok:
            arr.append(now)
        _RATE[key] = arr
        return ok


def authed(tenant, token):
    if not tenant or not token:
        return False
    with billing._lock, billing.db() as con:
        con.execute(SCHEMA)
        row = con.execute('SELECT token_hash FROM mail_tokens WHERE tenant=?', (tenant,)).fetchone()
        if row and billing.secrets.compare_digest(row['token_hash'], billing._h(token)):
            return True
        return bool(billing._auth(con, tenant, token))


def compose(kind, tenant, value):
    site = 'https://%s.%s' % (tenant, base_domain)
    if kind == 'reset':
        return 'Sapiones — Mã đặt lại mật khẩu', (
            "Xin chào,\n\nMã đặt lại mật khẩu của bạn tại %s là: %s\n"
            "Mã dùng một lần, hết hạn sau %d phút. Không chia sẻ mã này cho ai.\n\n"
            "Nếu bạn không yêu cầu, hãy bỏ qua email này: mật khẩu của bạn không thay đổi.\n\n— Sapiones"
            % (site, value, CODE_TTL_MIN))
    if kind == 'app_otp':
        return 'Sapiones — Mã đăng nhập ứng dụng', (
            "Xin chào,\n\nMã đăng nhập ứng dụng Sapiones của bạn (%s) là: %s\n"
            "Mã hết hạn sau %d phút. Không chia sẻ mã này cho ai.\n\n"
            "Nếu bạn không yêu cầu đăng nhập, hãy bỏ qua email này.\n\n— Sapiones" % (site, value, CODE_TTL_MIN))
    if kind == 'invite':
        return 'Sapiones — Lời mời tạo tài khoản', (
            "Xin chào,\n\nCông ty bạn mời bạn dùng Sapiones tại %s\n\n"
            "Mở link sau để tạo mật khẩu và đăng nhập:\n%s/web/signup?token=%s\n\n"
            "Nếu bạn không quen công ty này, hãy bỏ qua email.\n\n— Sapiones" % (site, site, value))
    return 'Sapiones — Đặt lại mật khẩu', (
        "Xin chào,\n\nQuản trị viên gửi bạn link đặt lại mật khẩu tại %s\n\n"
        "%s/web/reset_password?token=%s\n\n"
        "Nếu bạn không yêu cầu, hãy hỏi quản trị viên của công ty.\n\n— Sapiones" % (site, site, value))


class SendIn(BaseModel):
    tenant: str
    token: str
    kind: str
    email: str
    code: str = ''
    link_token: str = ''


@router.post('/v1/mail/send')
def mail_send(body: SendIn):
    tenant, email, kind = body.tenant.strip(), body.email.strip().lower(), body.kind
    if not authed(tenant, body.token):
        return _err(403, 'unauthorized')
    if tenant in BLOCKED:
        return _err(403, 'blocked')
    if kind not in LIMITS or len(email) > 254 or not EMAIL_RE.match(email):
        return _err(400, 'bad_request')
    value, rule = ((body.code, r'[0-9]{6}') if kind in ('reset', 'app_otp') else (body.link_token, LINK_TOKEN_RE))
    if not re.fullmatch(rule, value):
        return _err(400, 'bad_request')
    per_email, per_hour, per_day = LIMITS[kind]
    # Kiểm email trước: một người bấm nhiều lần không ăn vào hạn mức chung của công ty.
    if not (_rate_ok('e:%s:%s' % (kind, email), per_email) and _rate_ok('h:%s:%s' % (kind, tenant), per_hour)
            and _rate_ok('d:%s:%s' % (kind, tenant), per_day, 86400)):
        print('TENANT_MAIL_LIMITED tenant=%s kind=%s' % (tenant, kind), flush=True)
        return _err(429, 'rate_limited')
    try:
        send_mail(email, *compose(kind, tenant, value))
    except Exception as e:
        print('TENANT_MAIL_FAILED tenant=%s kind=%s %s' % (tenant, kind, type(e).__name__), flush=True)
        return _err(502, 'mail_failed')
    return {'ok': True}


@router.post('/v1/reset/start')
@router.post('/v1/reset/verify')
def reset_old():
    """Luồng cũ, chưa trang nào dùng: đã thay bằng trang quên mật khẩu của từng workspace."""
    return JSONResponse(status_code=410, content={
        'ok': False, 'error': 'gone',
        'message': 'Vui lòng bấm "Quên mật khẩu" trên trang đăng nhập của công ty bạn.'})


def enroll(tenant):
    if not WS_RE.match(tenant):
        sys.exit('Tên workspace không hợp lệ.')
    token = billing.new_token()
    # Token đi qua stdin: không hiện trong danh sách tiến trình.
    sql = ("INSERT INTO ir_config_parameter(key, value, create_date, write_date) VALUES "
           "('sapiones_auth_reset.token','%s',now(),now()) "
           "ON CONFLICT (key) DO UPDATE SET value=excluded.value, write_date=now();" % token)
    cmd = 'psql -v ON_ERROR_STOP=1 -q -U "${POSTGRES_USER:-odoo}" -d "%s"' % tenant
    subprocess.run(['docker', 'compose', '-f', 'docker-compose.vps.yml', 'exec', '-T', 'db', 'bash', '-lc', cmd],
                   input=sql.encode(), cwd=os.environ.get('SAPIONES_REPO', '/root/sapiones'), check=True)
    with billing._lock, billing.db() as con:
        con.execute(SCHEMA)
        con.execute('INSERT OR REPLACE INTO mail_tokens VALUES (?,?,?)',
                    (tenant, billing._h(token), billing.dt.datetime.now().isoformat()))
    print('Đã cấp token gửi thư cho %s. Khởi động lại Odoo để nhận token (tham số được nhớ đệm).'
          % tenant)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'enroll':
        enroll(sys.argv[2])
    elif sys.argv[1:] == ['list']:
        with billing.db() as c:
            c.execute(SCHEMA)
            own = {r[0] for r in c.execute('SELECT tenant FROM mail_tokens')}
            for t in sorted(own | {r[0] for r in c.execute("SELECT tenant FROM tenants WHERE token_hash<>'-'")}):
                print(t, '| token riêng' if t in own else '| token tính tiền', '| demo: không gửi' if t in BLOCKED else '')
    else:
        sys.exit(__doc__)
