# -*- coding: utf-8 -*-
"""Thư tài khoản của workspace: quên mật khẩu, mã đăng nhập app, thư mời.

Workspace mới không có máy chủ thư, nên gọi về đây (module sapiones_auth_reset):

  POST /v1/mail/send {tenant, token, kind, email, code|link_token} → {ok}
    kind = reset    mã 6 số đặt lại mật khẩu
           app_otp  mã 6 số đăng nhập app nhân viên
           invite   link tạo mật khẩu cho người được mời        (link_token)
           relink   link đặt lại do quản trị viên gửi từ hồ sơ  (link_token)

  GET /v1/mail/status → {ok}: máy chủ thư có đăng nhập được không (tự kiểm, không dựa vào các lượt gửi).

Gửi chắc chắn không đi (502) thì trả lại lượt; không rõ thư đã đi chưa thì vẫn tính. Sau lỗi chắc chắn, giãn cách ngắn
rồi mới thử gửi tiếp; trong lúc đó trả 502 ngay và không tính lượt.

Nội dung thư cố định và máy chủ tự ghép địa chỉ https://<tenant>.<miền>, nên không dùng để gửi nội dung tuỳ ý được.
Workspace tự sinh, tự kiểm mã; ở đây không lưu, không ghi mã vào log. Xác thực bằng token của workspace: token gửi thư
riêng (bảng mail_tokens) hoặc token tính tiền (billing.py).

  python3 tenant_mail.py enroll <ws>    cấp token gửi thư cho workspace chưa có token (không bật saas / tính tiền)
  python3 tenant_mail.py list           workspace nào đã gửi được, hạn mức ngày (không in token)
  python3 tenant_mail.py lock <ws>      ngừng gửi thư cho workspace NGAY (không cần khởi động lại); mở lại: unlock <ws>
  python3 tenant_mail.py cap <ws> <n>   đặt riêng hạn mức mỗi loại thư mỗi ngày (n = 0: về cách tính mặc định)

Hạn mức ngày mỗi loại thư: workspace dùng thử TRIAL_CAPS; workspace đã mua hoặc do BSD cấp token thì theo số người dùng
đang hoạt động, không quá trần cứng ở LIMITS. Số thư trong ngày ghi ở billing.db nên khởi động lại không mất.
"""
import base64
import contextlib
import json
import os
import re
import smtplib
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import billing
from gioi_han import GioiHan

router = APIRouter()
CODE_TTL_MIN = 10          # khớp thời hạn mã trong Odoo
# kind: (mỗi email của một workspace / giờ, số thư / ngày cho mỗi người dùng, trần cứng / ngày của một workspace)
LIMITS = {
    'reset': (5, 1, 200),
    'app_otp': (10, 2, 1000),
    'invite': (3, 1, 200),
    'relink': (3, 1, 200),
}
MIN_CAP = 50               # mức thấp nhất / ngày của workspace đã mua hoặc do BSD cấp token
TRIAL_CAPS = {'reset': 50, 'app_otp': 50, 'invite': 20, 'relink': 20}   # workspace dùng thử, mỗi ngày
TRIAL_SHARED = ('invite', 'relink')      # workspace dùng thử: hai loại này tính gộp vào một hạn mức
MAX_CAP = 2000             # trần khi đặt riêng bằng lệnh cap
LINK_MAX_DAYS = 60
TRIAL_EMAIL_ALL = 10       # một email nhận từ mọi workspace dùng thử cộng lại, mỗi loại / giờ
# Workspace demo công khai: không gửi thư tài khoản.
BLOCKED = {t.strip() for t in os.environ.get('MAIL_BLOCKED_TENANTS', 'demo,may,fnb,nganhang,kpidemo').split(',')
           if t.strip()}
EMAIL_RE = re.compile(r'^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$')
WS_RE = re.compile(r'^[a-z0-9][a-z0-9-]{2,30}$')
SCHEMA = ('CREATE TABLE IF NOT EXISTS mail_tokens (tenant TEXT PRIMARY KEY, token_hash TEXT NOT NULL, '
          'created_at TEXT NOT NULL);'
          'CREATE TABLE IF NOT EXISTS mail_policy (tenant TEXT PRIMARY KEY, locked INTEGER NOT NULL DEFAULT 0, '
          'cap INTEGER NOT NULL DEFAULT 0);'
          'CREATE TABLE IF NOT EXISTS mail_sent (tenant TEXT NOT NULL, kind TEXT NOT NULL, at REAL NOT NULL);'
          'CREATE INDEX IF NOT EXISTS mail_sent_idx ON mail_sent (tenant, kind, at);')

send_mail = None           # app.py gán: send_mail(to, tiêu đề, nội dung)
base_domain = 'sapiones.com'   # app.py gán theo BASE_DOMAIN
mail_ready = None          # app.py gán: True khi đăng nhập được máy chủ thư
_LIMIT = GioiHan()
WAIT_EMAIL, WAIT_SERVER = 30, 10     # giây giãn cách sau khi gửi hỏng: cùng email / máy chủ thư hỏng (chung)
MAX_REFUND = 20            # thư bị từ chối (không phải máy chủ hỏng): số lượt được trả lại mỗi workspace / giờ
STATUS_TTL = 30            # giây dùng lại kết quả kiểm máy chủ thư
_WAIT = {}                 # {khoá: hết giãn cách lúc}
_STATUS = {'ok': True, 'until': 0.0}
_STATUS_LOCK = threading.Lock()


@contextlib.contextmanager
def truoc_khi_gui():
    """Bước trước khi giao thư (lấy token, đăng nhập): lỗi ở đây thì chắc chắn thư chưa đi."""
    try:
        yield
    except Exception as e:
        e.chua_gui = 'may_chu'
        raise


def chua_gui(e):
    """'may_chu': chắc chắn chưa gửi, do máy chủ thư; 'thu': chắc chắn chưa gửi, thư bị từ chối; '': không rõ."""
    if hasattr(e, 'chua_gui'):
        return e.chua_gui
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (401, 403, 429, 503):
            return 'may_chu'
        return 'thu' if 400 <= e.code < 500 and e.code != 408 else ''
    if isinstance(e, urllib.error.URLError):
        e = e.reason
    if isinstance(e, (socket.gaierror, ConnectionRefusedError, ssl.SSLCertVerificationError)):
        return 'may_chu'
    return 'thu' if isinstance(e, (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError)) else ''


def waiting(*keys):
    now = time.time()
    return any(_WAIT.get(k, 0) > now for k in keys)


def wait(key, seconds):
    now = time.time()
    if len(_WAIT) > GioiHan.MAX_KEYS:
        for k in [k for k, t in list(_WAIT.items()) if t <= now]:
            _WAIT.pop(k, None)
    _WAIT[key] = now + seconds


def _err(code, error):
    return JSONResponse(status_code=code, content={'ok': False, 'error': error})


def authed(tenant, token):
    if not tenant or not token:
        return False
    with billing._lock, billing.db() as con:
        con.executescript(SCHEMA)
        row = con.execute('SELECT token_hash FROM mail_tokens WHERE tenant=?', (tenant,)).fetchone()
        if row and billing.secrets.compare_digest(row['token_hash'], billing._h(token)):
            return True
        return bool(billing._auth(con, tenant, token))


def policy(tenant):
    """(đang khoá, là workspace dùng thử, {loại thư: hạn mức ngày})."""
    with billing._lock, billing.db() as con:
        con.executescript(SCHEMA)
        row = con.execute('SELECT locked, cap FROM mail_policy WHERE tenant=?', (tenant,)).fetchone()
        ours = con.execute('SELECT 1 FROM mail_tokens WHERE tenant=?', (tenant,)).fetchone()
        paid = con.execute('SELECT 1 FROM periods WHERE tenant=? AND end>=?',
                           (tenant, billing.dt.date.today().isoformat())).fetchone()
        t = con.execute('SELECT admin_now, mobile_now FROM tenants WHERE tenant=?', (tenant,)).fetchone()
    users = (t['admin_now'] or 0) + (t['mobile_now'] or 0) if t else 0
    trial, caps = not (ours or paid), {}
    for kind, (_per_email, per_user, hard) in LIMITS.items():
        if row and row['cap']:
            caps[kind] = min(row['cap'], MAX_CAP)
        else:
            caps[kind] = TRIAL_CAPS[kind] if trial else max(MIN_CAP, min(users * per_user, hard))
    return bool(row and row['locked']), trial, caps


def reserve(tenant, kind, email, trial, cap, luot=None):
    """None khi được gửi (đã trừ lượt), không thì mã lỗi. Lượt bị từ chối ở bất kỳ mức nào không trừ vào mức nào.
    luot: list nhận các lượt vừa ghi, để refund() trả lại."""
    now = time.time()
    rules = [('e:%s:%s:%s' % (kind, tenant, email), LIMITS[kind][0], 3600)]
    if trial:      # chỉ đếm và chặn workspace dùng thử: không làm công ty khác mất thư
        rules.append(('E:%s:%s' % (kind, email), TRIAL_EMAIL_ALL, 3600))
    with billing._lock, billing.db() as con:
        con.executescript(SCHEMA)
        con.execute('DELETE FROM mail_sent WHERE at<?', (now - 86400,))
        kinds = TRIAL_SHARED if trial and kind in TRIAL_SHARED else (kind,)
        if con.execute('SELECT count(*) FROM mail_sent WHERE tenant=? AND kind IN (%s)' % ','.join('?' * len(kinds)),
                       (tenant, *kinds)).fetchone()[0] >= cap:
            return 'tenant_limited'
        if _LIMIT.hit(*rules, luot=luot) is not None:
            return 'rate_limited'
        row = con.execute('INSERT INTO mail_sent VALUES (?,?,?)', (tenant, kind, now)).lastrowid
    if luot is not None:
        luot.append((row, tenant, kind, now))


def refund(luot):
    *hours, (row, tenant, kind, at) = luot
    _LIMIT.tra(hours)
    with billing._lock, billing.db() as con:
        con.execute('DELETE FROM mail_sent WHERE rowid=? AND tenant=? AND kind=? AND at=?', (row, tenant, kind, at))


def link_ok(kind, token):
    """Đúng dạng token đăng ký của Odoo (tools.hash_sign, phạm vi signup) và đúng loại thư, không mang nội dung khác.
    Chữ ký do workspace tự kiểm khi mở link; ở đây chỉ kiểm cấu trúc."""
    if not re.fullmatch(r'[A-Za-z0-9_-]{60,600}', token):
        return False
    try:
        raw = base64.urlsafe_b64decode(token + '=' * (-len(token) % 4))
        if raw[:1] != b'\x01' or base64.urlsafe_b64encode(raw).decode().rstrip('=') != token:
            return False
        left = int.from_bytes(raw[1:9], 'little') - time.time()
        text = raw[41:].decode('ascii')
        value = json.loads(text)
        partner, users, login_date, signup_type = value
    except (ValueError, TypeError):
        return False
    return (0 < left < LINK_MAX_DAYS * 86400 and json.dumps(value) == text
            and type(partner) is int and type(users) is list and all(type(u) is int for u in users)
            and (login_date in (None, 'None') or type(login_date) is int)
            and signup_type == ('signup' if kind == 'invite' else 'reset'))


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
    if kind in ('reset', 'app_otp'):
        value, good = body.code, re.fullmatch(r'[0-9]{6}', body.code)
    else:
        value, good = body.link_token, link_ok(kind, body.link_token)
    if not good:
        return _err(400, 'bad_request')
    locked, trial, caps = policy(tenant)
    if locked:
        print('TENANT_MAIL_LOCKED tenant=%s kind=%s' % (tenant, kind), flush=True)
        return _err(403, 'locked')
    wait_key = 'e:%s:%s:%s' % (kind, tenant, email)
    if waiting('may_chu', wait_key):
        return _err(502, 'mail_failed')
    luot = []
    error = reserve(tenant, kind, email, trial, caps[kind], luot)
    if error:
        print('TENANT_MAIL_LIMITED tenant=%s kind=%s %s' % (tenant, kind, error), flush=True)
        return _err(429, error)
    try:
        send_mail(email, *compose(kind, tenant, value))
    except Exception as e:
        why = chua_gui(e)
        if why:
            wait(wait_key, WAIT_EMAIL)
            if why == 'may_chu':
                wait('may_chu', WAIT_SERVER)
            if why == 'may_chu' or _LIMIT.ok(('h:' + tenant, MAX_REFUND, 3600)):
                refund(luot)
        print('TENANT_MAIL_FAILED tenant=%s kind=%s %s %s' % (tenant, kind, type(e).__name__, why or 'khong_ro'), flush=True)
        return _err(502, 'mail_failed')
    return {'ok': True}


@router.get('/v1/mail/status')
def mail_status():
    """Chỉ dựa vào lần tự kiểm, KHÔNG dựa vào thư gửi hỏng: người ngoài không suy ra được email nào vừa được gửi."""
    if time.time() >= _STATUS['until'] and _STATUS_LOCK.acquire(blocking=False):
        try:
            _STATUS['ok'] = bool(mail_ready())
            _STATUS['until'] = time.time() + STATUS_TTL
        finally:
            _STATUS_LOCK.release()
    return {'ok': _STATUS['ok']}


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
        con.executescript(SCHEMA)
        con.execute('INSERT OR REPLACE INTO mail_tokens VALUES (?,?,?)',
                    (tenant, billing._h(token), billing.dt.datetime.now().isoformat()))
    print('Đã cấp token gửi thư cho %s. Khởi động lại Odoo để nhận token (tham số được nhớ đệm).'
          % tenant)


def set_policy(tenant, field, value):
    if not WS_RE.match(tenant):
        sys.exit('Tên workspace không hợp lệ.')
    with billing._lock, billing.db() as con:
        con.executescript(SCHEMA)
        if not con.execute('SELECT 1 FROM tenants WHERE tenant=? UNION SELECT 1 FROM mail_tokens WHERE tenant=?',
                           (tenant, tenant)).fetchone():
            sys.exit('Không có workspace %s.' % tenant)
        con.execute('INSERT OR IGNORE INTO mail_policy(tenant) VALUES (?)', (tenant,))
        con.execute('UPDATE mail_policy SET %s=? WHERE tenant=?' % field, (value, tenant))
    locked, _trial, caps = policy(tenant)
    print('%s: %s | hạn mức ngày %s' % (tenant, 'ĐANG KHOÁ gửi thư' if locked else 'đang gửi được', caps))


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'enroll':
        enroll(sys.argv[2])
    elif len(sys.argv) == 3 and sys.argv[1] in ('lock', 'unlock'):
        set_policy(sys.argv[2], 'locked', int(sys.argv[1] == 'lock'))
    elif len(sys.argv) == 4 and sys.argv[1] == 'cap' and sys.argv[3].isdigit() and int(sys.argv[3]) <= MAX_CAP:
        set_policy(sys.argv[2], 'cap', int(sys.argv[3]))
    elif sys.argv[1:] == ['list']:
        with billing.db() as c:
            c.executescript(SCHEMA)
            own = {r[0] for r in c.execute('SELECT tenant FROM mail_tokens')}
            names = sorted(own | {r[0] for r in c.execute("SELECT tenant FROM tenants WHERE token_hash<>'-'")})
        for t in names:
            locked, _trial, caps = policy(t)
            print(t, '| token riêng' if t in own else '| token tính tiền',
                  '| demo: không gửi' if t in BLOCKED else '| ĐANG KHOÁ' if locked else '| hạn mức ngày %s' % caps)
    else:
        sys.exit(__doc__)
