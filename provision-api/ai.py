"""AI qua máy chủ Sapiones + credit trả trước (anh Đại chốt 15/12/2026; BA duyệt giao diện cùng ngày).

- Mọi kênh (SaaS, Odoo Apps, bản cài riêng) gọi AI qua đây; khách không nhập khoá AI.
- Đơn vị tính: ỨNG VIÊN. Mốc trừ tiền duy nhất là POST /v1/ai/start_interview, khi ứng viên trả lời
  câu đầu tiên. Mỗi công ty (company_key) được 10 ứng viên miễn phí MỘT lần; sau đó mỗi ứng viên trừ
  53.000 đ credit (bảng prices, khoá 'ai'). Một ứng viên chỉ trừ một lần dù gọi AI bao nhiêu lần.
- Credit mua theo gói (prices: credit_pack_1, credit_pack_2), không hết hạn, sổ ai_ledger.
- Sàng lọc CV, sinh câu hỏi, nhận xét phỏng vấn trực tiếp: không trừ tiền, có hạn mức chống lạm dụng.
- Nhật ký chỉ ghi số lượt / token / mã HTTP — KHÔNG ghi nội dung (dữ liệu ứng viên, Luật 91/2025).

Xác thực:
  SaaS:            Authorization: Bearer <tenant_token>  + X-Sapiones-Workspace: <tenant>
  Odoo Apps/cài:   Authorization: Bearer spc_…           (connect_token, connect.py)
  Cài riêng có mã: Authorization: License SAP1.…        (máy chủ kiểm chữ ký Ed25519)
"""
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import secrets
import time
from html import escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import billing
import connect

router = APIRouter()

AI_MODEL = os.environ.get('AI_MODEL', 'claude-sonnet-5-5')
AI_TIMEOUT = float(os.environ.get('AI_TIMEOUT', '120'))
PER_TOKEN_PER_MIN = int(os.environ.get('AI_RATE_PER_MIN', '60'))
PER_CANDIDATE = int(os.environ.get('AI_CALLS_PER_CANDIDATE', '60'))
NEW_CANDIDATES_PER_DAY = int(os.environ.get('AI_NEW_CANDIDATES_PER_DAY', '200'))
MAX_IMAGES, MAX_IMAGE_BYTES = 4, 4 * 1024 * 1024
MAX_TEXT, MAX_OUT_TOKENS = 200000, 4000
PURPOSES = {'screen_cv', 'gen_questions', 'interview', 'score', 'review', 'onboard_summary'}
NEED_START = {'interview', 'score'}
PACKS = ('credit_pack_1', 'credit_pack_2')
BSD_PUBLIC_KEY_HEX = '9a0e6005464b5f9194caad10088196b70edf83a6114151d06fbd0cfa209ff3a2'

SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT, company_key TEXT NOT NULL, amount INTEGER NOT NULL,
  kind TEXT NOT NULL, ref TEXT, channel TEXT, candidate TEXT, note TEXT, at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ai_ledger_key ON ai_ledger(company_key);
CREATE TABLE IF NOT EXISTS ai_cands (
  company_key TEXT NOT NULL, candidate TEXT NOT NULL, first_at TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0,
  started_at TEXT, charge TEXT, channel TEXT, PRIMARY KEY (company_key, candidate));
CREATE TABLE IF NOT EXISTS ai_log (
  at TEXT NOT NULL, company_key TEXT, channel TEXT, candidate TEXT, purpose TEXT,
  in_tokens INTEGER, out_tokens INTEGER, http INTEGER, ms INTEGER);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS ai_ledger_charge_ref ON ai_ledger(company_key, kind, ref)
  WHERE kind IN ('talent_invite');
"""
_RATE = {}


_ready = False


def ensure(con):
    global _ready
    connect.ensure(con)
    if not _ready:
        con.executescript(SCHEMA)
        _ready = True
    return con


def db():
    return ensure(billing.db())


def _err(code, error, message, **extra):
    return JSONResponse(status_code=code, content=dict({'ok': False, 'error': error, 'message': message}, **extra))


def _now():
    return dt.datetime.now().isoformat(timespec='seconds')


# ── Định danh ──────────────────────────────────────────────────────────────
def _verify_license(key):
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        parts = key.strip().split('.')
        if len(parts) != 3 or parts[0] != 'SAP1':
            return None
        b64 = lambda s: base64.urlsafe_b64decode(s + '=' * (-len(s) % 4))
        payload_b, sig = b64(parts[1]), b64(parts[2])
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(BSD_PUBLIC_KEY_HEX)).verify(sig, payload_b)
        payload = json.loads(payload_b.decode())
    except Exception:
        return None
    if payload.get('exp') and payload['exp'] < billing.today().isoformat():
        return None
    return payload


def identify(con, request):
    """→ (ident, None) hoặc (None, JSONResponse lỗi). ident = {company_key, channel, rate_key}."""
    auth = (request.headers.get('authorization') or '').strip()
    if not auth:
        return None, _err(401, 'not_connected', 'Chưa kết nối Sapiones. Bấm "Kết nối Sapiones (miễn phí)".')
    scheme, _, cred = auth.partition(' ')
    cred = cred.strip()
    if scheme.lower() == 'license':
        payload = _verify_license(cred)
        if payload and payload.get('cust'):
            return {'company_key': 'lic:' + str(payload['cust']).strip().lower(), 'channel': 'license',
                    'rate_key': 'l:' + hashlib.sha256(cred.encode()).hexdigest()[:16]}, None
    elif scheme.lower() == 'bearer' and cred.startswith('spc_'):
        row = connect.find_token(con, cred)
        if row:
            return {'company_key': row['company_key'], 'channel': 'connect', 'rate_key': 'c:%d' % row['id']}, None
    elif scheme.lower() == 'bearer':
        tenant = (request.headers.get('x-sapiones-workspace') or '').strip()
        row = billing._auth(con, tenant, cred)
        if row:
            return {'company_key': row['company_key'] or 'ws:' + tenant, 'channel': 'saas',
                    'rate_key': 't:' + tenant}, None
    return None, _err(401, 'bad_token', 'Mã kết nối không hợp lệ hoặc đã bị thu hồi. Kết nối lại hoặc liên hệ BSD.')


# ── Credit ─────────────────────────────────────────────────────────────────
def _secret(con):
    row = con.execute("SELECT value FROM settings WHERE key='buy_secret'").fetchone()
    if row:
        return row['value']
    val = secrets.token_hex(32)       # khoá nội bộ ký đường dẫn mua credit, tự sinh, không rời máy chủ
    con.execute("INSERT INTO settings(key, value) VALUES ('buy_secret', ?)", (val,))
    return val


def _sig(con, key):
    return hmac.new(_secret(con).encode(), key.encode(), hashlib.sha256).hexdigest()[:20]


def buy_url(con, key):
    return '%s/v1/ai/credit?c=%s&s=%s' % (billing.PUBLIC_BASE, key, _sig(con, key))


def balance(con, key):
    return con.execute('SELECT COALESCE(SUM(amount), 0) FROM ai_ledger WHERE company_key=?', (key,)).fetchone()[0]


def topup(con, key, amount, ref=None, note=''):
    con.execute('INSERT INTO ai_ledger(company_key, amount, kind, ref, note, at) VALUES (?,?,?,?,?,?)',
                (key, int(amount), 'topup', ref, note, _now()))


def quota(con, key):
    row = con.execute('SELECT free_used FROM ai_quota WHERE company_key=?', (key,)).fetchone()
    used = row['free_used'] if row else 0
    return {'free_total': billing.FREE_AI, 'free_left': max(0, billing.FREE_AI - used),
            'credit_balance': balance(con, key), 'price': billing.price(con, 'ai'), 'buy_url': buy_url(con, key),
            'invite_price': billing.price(con, 'talent_invite')}


CHARGE_KINDS = {'talent_invite'}   # khoản trừ credit theo sự kiện (không phải lượt AI)


def charge(con, ident, kind, ref):
    """Trừ credit một lần cho mỗi (công ty, kind, ref). Lời mời ứng tuyển (TD-3.3): ứng viên ĐÃ chấp nhận
    nên không chặn khi thiếu credit — vẫn ghi, số dư có thể âm, lần nạp sau bù vào (AI bị chặn tới khi dương)."""
    key = ident['company_key']
    row = con.execute('SELECT amount FROM ai_ledger WHERE company_key=? AND kind=? AND ref=?', (key, kind, ref)).fetchone()
    if row:
        return {'ok': True, 'charged': False, 'already': True, 'amount': -row['amount'], 'balance': balance(con, key)}
    amount = billing.price(con, kind) or 0
    con.execute('INSERT INTO ai_ledger(company_key, amount, kind, ref, channel, at) VALUES (?,?,?,?,?,?)',
                (key, -amount, kind, ref, ident['channel'], _now()))
    return {'ok': True, 'charged': True, 'already': False, 'amount': amount, 'balance': balance(con, key)}


def start_interview(con, ident, cand):
    """Mốc tính tiền. Idempotent theo (công ty, ứng viên)."""
    key = ident['company_key']
    row = con.execute('SELECT * FROM ai_cands WHERE company_key=? AND candidate=?', (key, cand)).fetchone()
    if row and row['started_at']:
        return dict(quota(con, key), ok=True, charged='already')
    q = quota(con, key)
    if q['free_left'] > 0:
        charge = 'free'
        con.execute('INSERT INTO ai_quota(company_key, free_used) VALUES (?,1) ON CONFLICT(company_key) '
                    'DO UPDATE SET free_used=free_used+1', (key,))
    elif q['credit_balance'] >= q['price']:
        charge = 'credit'
        con.execute('INSERT INTO ai_ledger(company_key, amount, kind, channel, candidate, at) VALUES (?,?,?,?,?,?)',
                    (key, -q['price'], 'charge', ident['channel'], cand, _now()))
    else:
        ever = con.execute("SELECT 1 FROM ai_ledger WHERE company_key=? AND kind='topup'", (key,)).fetchone()
        if ever:
            return _err(402, 'no_credit', 'Credit AI còn %s, không đủ cho một ứng viên (%s). Nạp thêm credit để tiếp tục.'
                        % (billing.vnd(q['credit_balance']), billing.vnd(q['price'])), buy_url=q['buy_url'],
                        credit_balance=q['credit_balance'], price=q['price'])
        return _err(402, 'need_credit', 'Đã dùng hết %d ứng viên phỏng vấn AI miễn phí. Mua credit để tiếp tục '
                    '(%s/ứng viên).' % (billing.FREE_AI, billing.vnd(q['price'])), buy_url=q['buy_url'],
                    credit_balance=q['credit_balance'], price=q['price'])
    con.execute('INSERT INTO ai_cands(company_key, candidate, first_at, started_at, charge, channel) '
                'VALUES (?,?,?,?,?,?) ON CONFLICT(company_key, candidate) DO UPDATE SET '
                'started_at=excluded.started_at, charge=excluded.charge', (key, cand, _now(), _now(), charge,
                                                                            ident['channel']))
    return dict(quota(con, key), ok=True, charged=charge)


# ── Gọi nhà cung cấp AI ─────────────────────────────────────────────────────
class AIUnavailable(Exception):
    pass


_client = None


def call_ai(system, messages, max_tokens):
    """→ (text, input_tokens, output_tokens). Lỗi tạm / chưa cấu hình → AIUnavailable (không trừ tiền).
    Khoá ANTHROPIC_API_KEY trong .env của provision-api (anh Đại tự đặt)."""
    global _client
    import anthropic
    if not os.environ.get('ANTHROPIC_API_KEY'):
        raise AIUnavailable('chưa cấu hình ANTHROPIC_API_KEY')
    if _client is None:
        _client = anthropic.Anthropic(timeout=AI_TIMEOUT, max_retries=2)
    kw = {'model': AI_MODEL, 'max_tokens': max_tokens, 'messages': messages}
    if system:
        kw['system'] = system
    try:
        msg = _client.messages.create(**kw)
    except (anthropic.APIConnectionError, anthropic.RateLimitError, anthropic.InternalServerError,
            anthropic.APIStatusError) as e:
        status = getattr(e, 'status_code', None)
        if status and 400 <= status < 500 and status not in (408, 409, 429):
            raise ValueError('nhà cung cấp AI từ chối yêu cầu (HTTP %s)' % status)
        raise AIUnavailable(type(e).__name__)
    text = ''.join(b.text for b in msg.content if getattr(b, 'type', '') == 'text')
    return text, msg.usage.input_tokens, msg.usage.output_tokens


def _convert(messages):
    """Kiểm giới hạn và đổi khối ảnh sang dạng của nhà cung cấp. → (messages, lỗi|None)."""
    if not isinstance(messages, list) or not messages:
        return None, ('bad_request', 'Thiếu messages.')
    out, n_img, n_text = [], 0, 0
    for m in messages:
        role = (m or {}).get('role')
        if role not in ('user', 'assistant'):
            return None, ('bad_request', 'role phải là user hoặc assistant.')
        content = m.get('content')
        blocks = [{'type': 'text', 'text': content}] if isinstance(content, str) else content
        if not isinstance(blocks, list):
            return None, ('bad_request', 'content phải là chuỗi hoặc danh sách khối.')
        conv = []
        for b in blocks:
            t = (b or {}).get('type')
            if t == 'text':
                n_text += len(b.get('text') or '')
                conv.append({'type': 'text', 'text': str(b.get('text') or '')})
            elif t == 'image':
                n_img += 1
                data = str(b.get('data') or '')
                if b.get('media_type') not in ('image/jpeg', 'image/png', 'image/gif', 'image/webp'):
                    return None, ('bad_request', 'Ảnh chỉ nhận JPEG, PNG, GIF, WEBP.')
                if len(data) * 3 // 4 > MAX_IMAGE_BYTES:
                    return None, ('too_large', 'Ảnh vượt 4 MB.')
                conv.append({'type': 'image', 'source': {'type': 'base64', 'media_type': b['media_type'],
                                                         'data': data}})
            else:
                return None, ('bad_request', 'Chỉ nhận khối text hoặc image (PDF thì trích chữ trước).')
        out.append({'role': role, 'content': conv})
    if n_img > MAX_IMAGES:
        return None, ('too_large', 'Tối đa %d ảnh mỗi lần gọi.' % MAX_IMAGES)
    if n_text > MAX_TEXT:
        return None, ('too_large', 'Nội dung vượt %d ký tự.' % MAX_TEXT)
    return out, None


def _rate_ok(key):
    now = time.time()
    arr = [t for t in _RATE.get(key, []) if now - t < 60]
    ok = len(arr) < PER_TOKEN_PER_MIN
    if ok:
        arr.append(now)
    _RATE[key] = arr
    return ok


def _log(con, ident, cand, purpose, http, ms, tin=0, tout=0):
    con.execute('INSERT INTO ai_log VALUES (?,?,?,?,?,?,?,?,?)',
                (_now(), ident and ident['company_key'], ident and ident['channel'], cand, purpose, tin, tout,
                 http, ms))


# ── Endpoint ───────────────────────────────────────────────────────────────
async def _json(request):
    try:
        body = await request.json()
        return body if isinstance(body, dict) else None
    except Exception:
        return None


def _cand(body):
    c = str(body.get('candidate_ref') or '').strip().lower()
    return c if 16 <= len(c) <= 128 and all(ch in '0123456789abcdef' for ch in c) else ''


@router.get('/v1/ai/quota')
def ai_quota_view(request: Request):
    with billing._lock, db() as con:
        ident, bad = identify(con, request)
        if bad:
            return bad
        return dict(quota(con, ident['company_key']), ok=True)


@router.post('/v1/ai/charge')
async def ai_charge_view(request: Request):
    body = await _json(request)
    if body is None:
        return _err(400, 'bad_request', 'JSON không hợp lệ.')
    kind, ref = str(body.get('kind') or ''), str(body.get('ref') or '').strip()
    if kind not in CHARGE_KINDS:
        return _err(400, 'bad_request', 'kind không hợp lệ.')
    if not (ref.startswith('inv-') and 5 <= len(ref) <= 80
            and all(ch.isalnum() or ch in '-_' for ch in ref)):
        return _err(400, 'bad_request', "ref phải dạng 'inv-<mã lời mời>' (chữ, số, - _; tối đa 80 ký tự).")
    with billing._lock, db() as con:
        ident, bad = identify(con, request)
        if bad:
            return bad
        res = charge(con, ident, kind, ref)
        print('AI_CHARGE key=%s kind=%s ref=%s charged=%s' % (ident['company_key'], kind, ref, res['charged']),
              flush=True)
        return res


@router.post('/v1/ai/start_interview')
async def ai_start_view(request: Request):
    body = await _json(request)
    if body is None:
        return _err(400, 'bad_request', 'JSON không hợp lệ.')
    cand = _cand(body)
    if not cand:
        return _err(400, 'bad_request', 'candidate_ref phải là sha256 (hex).')
    with billing._lock, db() as con:
        ident, bad = identify(con, request)
        if bad:
            return bad
        res = start_interview(con, ident, cand)
        print('AI_START key=%s charge=%s' % (ident['company_key'], getattr(res, 'status_code', None) or res['charged']),
              flush=True)
        return res


@router.post('/v1/ai/complete')
async def ai_complete_view(request: Request):
    t0 = time.time()
    body = await _json(request)
    if body is None:
        return _err(400, 'bad_request', 'JSON không hợp lệ.')
    cand, purpose = _cand(body), str(body.get('purpose') or '')
    if not cand or purpose not in PURPOSES:
        return _err(400, 'bad_request', 'Thiếu candidate_ref (sha256) hoặc purpose không hợp lệ.')
    try:
        max_tokens = min(int(body.get('max_tokens') or 2000), MAX_OUT_TOKENS)
    except (TypeError, ValueError):
        return _err(400, 'bad_request', 'max_tokens không hợp lệ.')
    messages, bad_msg = _convert(body.get('messages'))
    if bad_msg:
        return _err(413 if bad_msg[0] == 'too_large' else 400, bad_msg[0], bad_msg[1])
    system = str(body.get('system') or '')
    with billing._lock, db() as con:
        ident, bad = identify(con, request)
        if bad:
            return bad
        key = ident['company_key']
        if not _rate_ok(ident['rate_key']):
            _log(con, ident, cand, purpose, 429, 0)
            return _err(429, 'rate_limited', 'Gọi AI quá nhanh, thử lại sau ít giây.', retry_after=20)
        row = con.execute('SELECT * FROM ai_cands WHERE company_key=? AND candidate=?', (key, cand)).fetchone()
        if purpose in NEED_START and not (row and row['started_at']):
            _log(con, ident, cand, purpose, 409, 0)
            return _err(409, 'interview_not_started', 'Gọi start_interview trước khi chạy %s.' % purpose)
        if not row:
            today = billing.today().isoformat()
            n = con.execute('SELECT COUNT(*) FROM ai_cands WHERE company_key=? AND first_at>=? AND started_at IS NULL',
                            (key, today)).fetchone()[0]
            if n >= NEW_CANDIDATES_PER_DAY:
                _log(con, ident, cand, purpose, 429, 0)
                return _err(429, 'rate_limited', 'Đã chạy AI cho %d ứng viên mới hôm nay, thử lại ngày mai.'
                            % NEW_CANDIDATES_PER_DAY, retry_after=3600)
            con.execute('INSERT INTO ai_cands(company_key, candidate, first_at, channel) VALUES (?,?,?,?)',
                        (key, cand, _now(), ident['channel']))
        elif row['calls'] >= PER_CANDIDATE:
            _log(con, ident, cand, purpose, 429, 0)
            return _err(429, 'rate_limited', 'Ứng viên này đã dùng hết %d lượt gọi AI.' % PER_CANDIDATE)
        con.execute('UPDATE ai_cands SET calls=calls+1 WHERE company_key=? AND candidate=?', (key, cand))
    # Gọi AI ngoài khoá (có thể mất vài chục giây)
    try:
        text, tin, tout = call_ai(system, messages, max_tokens)
        status, res = 200, {'ok': True, 'text': text, 'usage': {'input_tokens': tin, 'output_tokens': tout}}
    except AIUnavailable as e:
        print('AI_UNAVAILABLE', e, flush=True)
        status, tin, tout = 503, 0, 0
        res = _err(503, 'ai_unavailable', 'Dịch vụ AI đang bận, thử lại sau. Lượt này không bị tính.', retry_after=30)
    except ValueError:
        status, tin, tout = 400, 0, 0
        res = _err(400, 'bad_request', 'Nhà cung cấp AI từ chối nội dung gửi lên.')
    with billing._lock, db() as con:
        if status != 200:   # lượt lỗi không tính vào hạn mức ứng viên
            con.execute('UPDATE ai_cands SET calls=MAX(0, calls-1) WHERE company_key=? AND candidate=?', (key, cand))
        _log(con, ident, cand, purpose, status, int((time.time() - t0) * 1000), tin, tout)
    return res


# ── Trang mua credit (đường dẫn buy_url, ký HMAC) ───────────────────────────
def _company_of(con, key):
    row = con.execute('SELECT company FROM connects WHERE company_key=? AND company IS NOT NULL '
                      'UNION ALL SELECT company FROM tenants WHERE company_key=? AND company IS NOT NULL LIMIT 1',
                      (key, key)).fetchone()
    return row['company'] if row else key.split(':', 1)[-1]


def _page(title, body):
    return HTMLResponse("""<!doctype html><html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>%s · Sapiones</title><style>
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;max-width:640px;margin:32px auto;padding:0 16px;color:#1f2937}
.pack{display:block;width:100%%;margin:10px 0;padding:14px;border:1px solid #d1d5db;border-radius:10px;background:#fff;
font-size:16px;text-align:left;cursor:pointer}.pack:hover{border-color:#2563eb}.muted{color:#6b7280;font-size:14px}
</style></head><body>%s<p class="muted">BSD · info@bsdinsight.com · sapiones.com</p></body></html>""" % (escape(title), body))


@router.get('/v1/ai/credit', response_class=HTMLResponse)
def ai_credit_page(c: str = '', s: str = ''):
    with billing._lock, db() as con:
        if not c or not s or not hmac.compare_digest(_sig(con, c), s):
            return _page('Không hợp lệ', '<h3>Đường dẫn không hợp lệ.</h3>')
        q = quota(con, c)
        packs = ''.join(
            '<button class="pack" name="pack" value="%s"><b>%s</b> · đủ cho %d ứng viên phỏng vấn AI</button>'
            % (p, billing.vnd(v), v // q['price']) for p, v in ((p, billing.price(con, p)) for p in PACKS) if v)
        return _page('Mua credit AI', """<h2>Mua credit phỏng vấn AI</h2><p>%s<br>Credit hiện có: <b>%s</b> ·
Còn %d/%d ứng viên miễn phí · %s/ứng viên</p>
<form method="post" action="/v1/ai/credit"><input type="hidden" name="c" value="%s"><input type="hidden" name="s" value="%s">
%s</form><p class="muted">Credit không hết hạn. Mỗi ứng viên chỉ trừ một lần, khi ứng viên trả lời câu hỏi đầu
tiên của buổi phỏng vấn AI. Chọn gói sẽ lập bản kê kèm mã QR chuyển khoản; credit được cộng khi BSD nhận tiền.</p>"""
                     % (escape(_company_of(con, c)), billing.vnd(q['credit_balance']), q['free_left'],
                        q['free_total'], billing.vnd(q['price']), escape(c), escape(s), packs))


@router.post('/v1/ai/credit')
async def ai_credit_buy(request: Request):
    form = await request.form()
    c, s, pack = str(form.get('c') or ''), str(form.get('s') or ''), str(form.get('pack') or '')
    with billing._lock, db() as con:
        if not c or not s or not hmac.compare_digest(_sig(con, c), s) or pack not in PACKS:
            return _page('Không hợp lệ', '<h3>Yêu cầu không hợp lệ.</h3>')
        amount = billing.price(con, pack)
        if not amount:
            return _page('Không hợp lệ', '<h3>Gói không còn bán.</h3>')
        # Bản kê mua credit chưa trả của chính gói này → dùng lại, tránh bấm nhiều lần sinh nhiều bản kê
        st = con.execute("SELECT ref, view_key FROM statements WHERE tenant=? AND kind='credit' AND amount=? "
                         "AND paid_at IS NULL AND void=0", (c, amount)).fetchone()
        if not st:
            ref = billing.create_statement(con, c, 'credit', [{'text': 'Credit phỏng vấn AI (không hết hạn)',
                                                                 'amount': amount}],
                                           due=billing.today() + dt.timedelta(days=7))
            st = con.execute('SELECT ref, view_key FROM statements WHERE ref=?', (ref,)).fetchone()
    return RedirectResponse('/v1/billing/statement/%s?k=%s' % (st['ref'], st['view_key']), 303)


def mark_paid(con, ref):
    """billing_admin paid: bản kê mua credit → cộng credit cho công ty."""
    st = con.execute("SELECT * FROM statements WHERE ref=?", (ref,)).fetchone()
    if st and st['kind'] == 'credit':
        if not con.execute("SELECT 1 FROM ai_ledger WHERE ref=? AND kind='topup'", (ref,)).fetchone():
            topup(con, st['tenant'], st['amount'], ref=ref, note='mua gói')
            return True
    return False
