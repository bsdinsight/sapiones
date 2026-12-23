"""Kết nối Sapiones (miễn phí) — MỘT connect_token cho bản cài từ Odoo Apps / bản cài riêng,
dùng chung cho đăng tin trên sàn tuyển dụng và AI (BA chốt 15/12/2026).

Luồng: POST /v1/connect/start {email, company, mst?} → mã OTP qua email
       POST /v1/connect/verify {request_id, code} → {connect_token} (chỉ trả MỘT lần)
       POST /v1/connect/introspect (máy chủ sàn gọi) → company_key của token

company_key: 'mst:<MST>' nếu có MST, không thì 'email:<email>' (billing.company_key).
MST đã có người kết nối bằng email khác: cùng tên miền công ty (không phải hộp thư miễn phí) thì vào
chung công ty; khác tên miền thì 409 company_exists kèm email cũ đã che.
"""
import datetime as dt
import os
import secrets
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import billing
from log_an_toan import ma_loi

router = APIRouter()

CODE_TTL = int(os.environ.get('CODE_TTL', '600'))
FREE_MAIL = {'gmail.com', 'googlemail.com', 'yahoo.com', 'yahoo.com.vn', 'outlook.com', 'hotmail.com',
             'live.com', 'msn.com', 'icloud.com', 'me.com', 'mac.com'}
# Khoá máy chủ sàn tuyển dụng gọi introspect — anh Đại tự đặt trong .env, không commit.
JOBBOARD_SERVER_KEY = os.environ.get('JOBBOARD_SERVER_KEY', '')

SCHEMA = """
CREATE TABLE IF NOT EXISTS connects (
  id INTEGER PRIMARY KEY AUTOINCREMENT, company_key TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
  email TEXT NOT NULL, company TEXT, mst TEXT, created_at TEXT NOT NULL, last_seen TEXT,
  revoked INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS connects_key ON connects(company_key);
"""

# app.py gán hàm gửi mã (dùng chung đường M365 → SMTP của đăng ký workspace)
send_code = None
_REQ = {}
_RATE = {}


def _err(code, error, message, **extra):
    return JSONResponse(status_code=code, content=dict({'ok': False, 'error': error, 'message': message}, **extra))


def _rate_ok(key, limit, window):
    now = time.time()
    arr = [t for t in _RATE.get(key, []) if now - t < window]
    ok = len(arr) < limit
    if ok:
        arr.append(now)
    _RATE[key] = arr
    return ok


def _domain(email):
    return (email or '').rsplit('@', 1)[-1].lower()


def mask_email(email):
    local, _, dom = (email or '').partition('@')
    return '%s***@%s' % (local[:1], dom)


_ready = False


def ensure(con):
    global _ready
    if not _ready:
        con.executescript(SCHEMA)
        _ready = True
    return con


def db():
    return ensure(billing.db())


def find_token(con, token):
    """Hàng connects của token còn hiệu lực, hoặc None."""
    if not token:
        return None
    return con.execute('SELECT * FROM connects WHERE token_hash=? AND revoked=0', (billing._h(token),)).fetchone()


def _known_emails(con, key):
    rows = con.execute('SELECT email, created_at FROM connects WHERE company_key=? AND revoked=0 '
                       'UNION ALL SELECT email, created_at FROM tenants WHERE company_key=? AND email IS NOT NULL '
                       'ORDER BY created_at', (key, key)).fetchall()
    return [r['email'].lower() for r in rows if r['email']]


def check_company(con, key, email):
    """None nếu email được vào company_key; không thì email cũ (đã che) để báo 409."""
    if not key.startswith('mst:'):
        return None
    known = _known_emails(con, key)
    if not known or email in known:
        return None
    dom = _domain(email)
    if dom not in FREE_MAIL and any(_domain(e) == dom for e in known):
        return None
    return mask_email(known[0])


def is_paid(con, key):
    """Công ty đã từng trả tiền (bản kê đã thanh toán hoặc đã nạp credit) — huy hiệu trên sàn."""
    if con.execute('SELECT 1 FROM statements s JOIN tenants t USING (tenant) '
                   'WHERE t.company_key=? AND s.paid_at IS NOT NULL AND s.void=0 LIMIT 1', (key,)).fetchone():
        return True
    has_ledger = con.execute("SELECT 1 FROM sqlite_master WHERE name='ai_ledger'").fetchone()
    return bool(has_ledger and con.execute("SELECT 1 FROM ai_ledger WHERE company_key=? AND kind='topup' LIMIT 1",
                                           (key,)).fetchone())


class StartIn(BaseModel):
    email: str
    company: str
    mst: str = ''
    name: str = ''


class VerifyIn(BaseModel):
    request_id: str
    code: str


@router.post('/v1/connect/start')
def connect_start(body: StartIn, request: Request):
    email = (body.email or '').strip().lower()
    if '@' not in email or '.' not in _domain(email) or ' ' in email:
        return _err(400, 'email_invalid', 'Email không hợp lệ.')
    company = (body.company or '').strip()
    if len(company) < 2:
        return _err(400, 'company_required', 'Vui lòng nhập tên công ty.')
    raw_mst = (body.mst or '').strip()
    mst = billing.norm_mst(raw_mst)
    if raw_mst and not mst:
        return _err(400, 'mst_invalid', 'Mã số thuế không hợp lệ (10 hoặc 13 số).')
    key = billing.company_key(email, mst)
    with billing._lock, db() as con:
        old = check_company(con, key, email)
    if old:   # báo sớm, trước khi gửi mã
        return _err(409, 'company_exists', 'Mã số thuế này đã được kết nối bởi %s. Dùng email cùng tên miền công ty '
                    'hoặc liên hệ người đó / BSD.' % old, owner_hint=old)
    ip = request.headers.get('cf-connecting-ip') or (request.client.host if request.client else '?')
    if not _rate_ok('e:' + email, 3, 3600) or not _rate_ok('ip:' + ip, 20, 3600):
        return _err(429, 'rate_limited', 'Bạn thử quá nhiều lần, vui lòng đợi.')
    code = '%06d' % secrets.randbelow(1000000)
    rid = secrets.token_urlsafe(9)
    _REQ[rid] = {'email': email, 'company': company, 'mst': mst, 'code': code,
                 'exp': time.time() + CODE_TTL, 'tries': 0}
    try:
        send_code(email, (body.name or '').strip(), code)
    except Exception as e:
        print('CONNECT_MAIL_FAILED:', ma_loi(e), flush=True)
        _REQ.pop(rid, None)
        return _err(502, 'mail_failed', 'Không gửi được email xác nhận. Thử lại sau.')
    return {'ok': True, 'request_id': rid, 'expires_in': CODE_TTL}


@router.post('/v1/connect/verify')
def connect_verify(body: VerifyIn):
    r = _REQ.get(body.request_id)
    if not r:
        return _err(400, 'request_invalid', 'Yêu cầu không tồn tại, vui lòng làm lại.')
    if time.time() > r['exp']:
        _REQ.pop(body.request_id, None)
        return _err(400, 'otp_expired', 'Mã đã hết hạn, vui lòng làm lại.')
    r['tries'] += 1
    if r['tries'] > 5:
        _REQ.pop(body.request_id, None)
        return _err(429, 'too_many', 'Sai mã nhiều lần, vui lòng làm lại.')
    if (body.code or '').strip() != r['code']:
        return _err(400, 'otp_wrong', 'Mã không đúng.')
    key = billing.company_key(r['email'], r['mst'])
    token = 'spc_' + secrets.token_urlsafe(32)
    with billing._lock, db() as con:
        old = check_company(con, key, r['email'])   # kiểm lại: có thể người khác vừa kết nối
        if old:
            _REQ.pop(body.request_id, None)
            return _err(409, 'company_exists', 'Mã số thuế này đã được kết nối bởi %s.' % old, owner_hint=old)
        con.execute('INSERT INTO connects(company_key, token_hash, email, company, mst, created_at) '
                    'VALUES (?,?,?,?,?,?)', (key, billing._h(token), r['email'], r['company'], r['mst'] or None,
                                             dt.datetime.now().isoformat()))
    _REQ.pop(body.request_id, None)
    print('CONNECT_OK key=%s' % key, flush=True)
    return {'ok': True, 'connect_token': token, 'company_key': key, 'company': r['company']}


@router.post('/v1/connect/introspect')
def connect_introspect(request: Request):
    """Máy chủ sàn tuyển dụng kiểm connect_token. Header X-Sapiones-Server-Key + Authorization: Bearer."""
    if not JOBBOARD_SERVER_KEY:
        return _err(503, 'disabled', 'Chưa cấu hình khoá máy chủ sàn.')
    if not secrets.compare_digest(request.headers.get('x-sapiones-server-key', ''), JOBBOARD_SERVER_KEY):
        return _err(403, 'forbidden', 'Sai khoá máy chủ.')
    auth = request.headers.get('authorization', '')
    token = auth[7:].strip() if auth.lower().startswith('bearer ') else ''
    with billing._lock, db() as con:
        row = find_token(con, token)
        if not row:
            return _err(401, 'bad_token', 'Token không hợp lệ hoặc đã thu hồi.')
        con.execute('UPDATE connects SET last_seen=? WHERE id=?', (dt.datetime.now().isoformat(), row['id']))
        return {'ok': True, 'company_key': row['company_key'], 'company': row['company'], 'mst': row['mst'],
                'email': row['email'], 'paid': is_paid(con, row['company_key'])}
