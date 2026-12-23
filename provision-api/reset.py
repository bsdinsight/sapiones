# -*- coding: utf-8 -*-
"""Quên mật khẩu workspace: máy chủ này CHỈ gửi thư chứa mã.

Khách bấm "Quên mật khẩu" ngay trên trang đăng nhập của công ty mình. Workspace (module sapiones_auth_reset) tự tìm
tài khoản, sinh mã, kiểm mã và đổi mật khẩu trong DB của chính nó, rồi gọi:

  POST /v1/reset/send {tenant, token, email, code} → {ok}

Vì vậy máy chủ này không biết mật khẩu mới, không cần mở odoo shell, và không thư nào được gửi tới email không có tài
khoản. Xác thực bằng token của workspace: token gửi thư riêng (bảng reset_tokens) hoặc token tính tiền (billing.py).

  python3 reset.py enroll <ws>    cấp token gửi thư cho workspace chưa có token (không bật chế độ saas / tính tiền)
  python3 reset.py list           workspace nào đã gửi được (không in token)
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
CODE_TTL_MIN = 10          # khớp TTL_MIN trong sapiones_auth_reset
TENANT_PER_HOUR = int(os.environ.get('RESET_TENANT_PER_HOUR', '60'))
EMAIL_PER_HOUR = int(os.environ.get('RESET_EMAIL_PER_HOUR', '5'))
# Workspace demo công khai: không gửi mã đổi mật khẩu.
BLOCKED = {t.strip() for t in os.environ.get('RESET_BLOCKED_TENANTS', 'demo,may,fnb,nganhang,kpidemo').split(',')
           if t.strip()}
EMAIL_RE = re.compile(r'^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$')
WS_RE = re.compile(r'^[a-z0-9][a-z0-9-]{2,30}$')
SCHEMA = ('CREATE TABLE IF NOT EXISTS reset_tokens (tenant TEXT PRIMARY KEY, token_hash TEXT NOT NULL, '
          'created_at TEXT NOT NULL);')

send_code = None           # app.py gán: send_code(to, tenant, code)
_RATE = {}
_rate_lock = threading.Lock()


def _err(code, error):
    return JSONResponse(status_code=code, content={'ok': False, 'error': error})


def _rate_ok(key, limit, window=3600):
    now = time.time()
    with _rate_lock:
        if len(_RATE) > 5000:
            for k in [k for k, v in _RATE.items() if not v or now - v[-1] > window]:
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
        row = con.execute('SELECT token_hash FROM reset_tokens WHERE tenant=?', (tenant,)).fetchone()
        if row and billing.secrets.compare_digest(row['token_hash'], billing._h(token)):
            return True
        return bool(billing._auth(con, tenant, token))


class SendIn(BaseModel):
    tenant: str
    token: str
    email: str
    code: str


@router.post('/v1/reset/send')
def reset_send(body: SendIn):
    tenant, email = body.tenant.strip(), body.email.strip().lower()
    if not authed(tenant, body.token):
        return _err(403, 'unauthorized')
    if tenant in BLOCKED:
        return _err(403, 'blocked')
    if not EMAIL_RE.match(email) or not re.fullmatch(r'[0-9]{6}', body.code):
        return _err(400, 'bad_request')
    if not _rate_ok('t:' + tenant, TENANT_PER_HOUR) or not _rate_ok('e:' + email, EMAIL_PER_HOUR):
        return _err(429, 'rate_limited')
    try:
        send_code(email, tenant, body.code)
    except Exception as e:
        print('RESET_MAIL_FAILED tenant=%s %s' % (tenant, type(e).__name__), flush=True)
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
        con.execute('INSERT OR REPLACE INTO reset_tokens VALUES (?,?,?)',
                    (tenant, billing._h(token), billing.dt.datetime.now().isoformat()))
    print('Đã cấp token gửi thư đặt lại mật khẩu cho %s. Khởi động lại Odoo để nhận token (tham số được nhớ đệm).'
          % tenant)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'enroll':
        enroll(sys.argv[2])
    elif sys.argv[1:] == ['list']:
        with billing.db() as c:
            c.execute(SCHEMA)
            own = {r[0] for r in c.execute('SELECT tenant FROM reset_tokens')}
            for t in sorted(own | {r[0] for r in c.execute("SELECT tenant FROM tenants WHERE token_hash<>'-'")}):
                print(t, '| token riêng' if t in own else '| token tính tiền', '| demo: không gửi' if t in BLOCKED else '')
    else:
        sys.exit(__doc__)
