# -*- coding: utf-8 -*-
"""Tính tiền workspace SaaS Sapiones (trang Cây tài liệu 1498, anh Đại duyệt 10/12/2026).

- Giá niêm yết theo tháng (VND, tỷ giá cố định 26.500 đ/USD):
  795.000 đ/người quản trị, 79.500 đ/nhân viên dùng app, 53.000 đ/ứng viên dùng AI.
- Miễn phí: 1 người quản trị + 10 nhân viên app + 10 ứng viên AI (một lần).
- Thu theo kỳ trả trước: kỳ đầu 6 tháng (tính đủ), các kỳ sau 12 tháng (trả 10).
- Dùng vượt + AI cộng vào bản kê kỳ sau; cộng dồn quá 2.000.000 đ thì lập bản kê bổ sung.
- Bản kê quá hạn 14 ngày → khoá mềm (workspace vẫn xem/xuất dữ liệu được).
- Không chịu thuế GTGT.

Workspace gọi POST /v1/billing/sync (cron 6 giờ/lần) với token riêng cấp lúc tạo workspace.
BSD lập bản kê kỳ và xác nhận đã nhận tiền bằng billing_admin.py trên VPS.
"""
import datetime as dt
import hashlib
import json
import os
import secrets
import sqlite3
import threading
from html import escape
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

DB_PATH = os.environ.get('BILLING_DB', os.path.join(os.path.dirname(__file__), 'billing.db'))
PUBLIC_BASE = os.environ.get('BILLING_PUBLIC_BASE', 'https://register.sapiones.com')

PRICE_ADMIN = int(os.environ.get('PRICE_ADMIN', '795000'))
PRICE_MOBILE = int(os.environ.get('PRICE_MOBILE', '79500'))
PRICE_AI = int(os.environ.get('PRICE_AI', '53000'))
FREE_ADMIN = int(os.environ.get('FREE_ADMIN', '1'))
FREE_MOBILE = int(os.environ.get('FREE_MOBILE', '10'))
FREE_AI = int(os.environ.get('FREE_AI', '10'))
EXTRA_THRESHOLD = int(os.environ.get('BILLING_EXTRA_THRESHOLD', '2000000'))
LOCK_AFTER_DAYS = int(os.environ.get('BILLING_LOCK_AFTER_DAYS', '14'))

# Tài khoản nhận tiền (VietQR). Trống thì trang bản kê không hiện mã QR.
BANK_BIN = os.environ.get('BANK_BIN', '')
BANK_ACCOUNT = os.environ.get('BANK_ACCOUNT', '')
BANK_ACCOUNT_NAME = os.environ.get('BANK_ACCOUNT_NAME', '')
BANK_NAME = os.environ.get('BANK_NAME', '')

router = APIRouter()
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
  tenant TEXT PRIMARY KEY, token_hash TEXT NOT NULL, email TEXT, company TEXT,
  created_at TEXT NOT NULL, last_sync TEXT, admin_now INTEGER DEFAULT 0, mobile_now INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS periods (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
  admin INTEGER NOT NULL, mobile INTEGER NOT NULL, statement_ref TEXT);
CREATE TABLE IF NOT EXISTS usage (
  tenant TEXT NOT NULL, month TEXT NOT NULL, admin_peak INTEGER DEFAULT 0, mobile_peak INTEGER DEFAULT 0,
  admin_billed INTEGER DEFAULT 0, mobile_billed INTEGER DEFAULT 0, PRIMARY KEY (tenant, month));
CREATE TABLE IF NOT EXISTS ai_usage (
  tenant TEXT NOT NULL, candidate TEXT NOT NULL, used_at TEXT NOT NULL, billed_ref TEXT,
  PRIMARY KEY (tenant, candidate));
CREATE TABLE IF NOT EXISTS statements (
  ref TEXT PRIMARY KEY, tenant TEXT NOT NULL, kind TEXT NOT NULL, issued TEXT NOT NULL, due TEXT NOT NULL,
  amount INTEGER NOT NULL, lines TEXT NOT NULL, view_key TEXT NOT NULL, paid_at TEXT, void INTEGER DEFAULT 0,
  billed TEXT);
"""


def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def void_statement(con, ref):
    """Huỷ bản kê chưa trả: trả lại đúng phần dùng vượt / AI nó đã tính, bỏ kỳ gắn với nó."""
    st = con.execute('SELECT * FROM statements WHERE ref=? AND paid_at IS NULL AND void=0', (ref,)).fetchone()
    if not st:
        return False
    for _, month, da, dm in json.loads(st['billed'] or '[]'):
        con.execute('UPDATE usage SET admin_billed=MAX(0, admin_billed-?), mobile_billed=MAX(0, mobile_billed-?) '
                    'WHERE tenant=? AND month=?', (da, dm, st['tenant'], month))
    con.execute('UPDATE ai_usage SET billed_ref=NULL WHERE billed_ref=?', (ref,))
    con.execute('DELETE FROM periods WHERE statement_ref=?', (ref,))
    con.execute('UPDATE statements SET void=1 WHERE ref=?', (ref,))
    return True


def _h(token):
    return hashlib.sha256((token or '').encode()).hexdigest()


def today():
    return dt.date.today()


def month_key(d):
    return d.strftime('%Y-%m')


def vnd(n):
    return '{:,}'.format(int(n)).replace(',', '.') + ' đ'


# ── Đăng ký workspace ────────────────────────────────────────────────────
def new_token():
    return secrets.token_urlsafe(32)


def register_tenant(tenant, token, email='', company=''):
    with _lock, db() as con:
        con.execute('INSERT OR REPLACE INTO tenants(tenant, token_hash, email, company, created_at) '
                    'VALUES (?,?,?,?,?)', (tenant, _h(token), email, company, dt.datetime.now().isoformat()))


def _auth(con, tenant, token):
    row = con.execute('SELECT * FROM tenants WHERE tenant=?', (tenant,)).fetchone()
    if not row or not token or not secrets.compare_digest(row['token_hash'], _h(token)):
        return None
    return row


# ── Gói đang có và phần dùng vượt ─────────────────────────────────────────
def period_on(con, tenant, day):
    return con.execute('SELECT * FROM periods WHERE tenant=? AND start<=? AND end>=? ORDER BY id DESC LIMIT 1',
                       (tenant, day.isoformat(), day.isoformat())).fetchone()


def allowed_for_month(con, tenant, month):
    """Số được dùng trong tháng = miễn phí + đã mua của kỳ phủ ngày 1 tháng đó."""
    y, m = map(int, month.split('-'))
    p = period_on(con, tenant, dt.date(y, m, 1))
    return FREE_ADMIN + (p['admin'] if p else 0), FREE_MOBILE + (p['mobile'] if p else 0)


def unbilled_lines(con, tenant):
    """Dòng dùng vượt + AI chưa lập bản kê. Trả (lines, amount, updates) — updates ghi khi lập bản kê."""
    lines, amount, upd = [], 0, []
    for u in con.execute('SELECT * FROM usage WHERE tenant=? ORDER BY month', (tenant,)):
        aa, am = allowed_for_month(con, tenant, u['month'])
        over_a = max(0, u['admin_peak'] - aa) - u['admin_billed']
        over_m = max(0, u['mobile_peak'] - am) - u['mobile_billed']
        mm = '%s/%s' % (u['month'][5:], u['month'][:4])
        # over > 0: dùng vượt chưa tính. over < 0: đã tính vượt nhưng sau đó kỳ mua phủ lại tháng này → trừ lại.
        for over, price, who in ((over_a, PRICE_ADMIN, 'người quản trị'), (over_m, PRICE_MOBILE, 'nhân viên app')):
            if over > 0:
                lines.append({'text': 'Dùng vượt tháng %s: %d %s × %s' % (mm, over, who, vnd(price)),
                              'amount': over * price})
            elif over < 0:
                lines.append({'text': 'Trừ dùng vượt tháng %s đã tính (nay thuộc kỳ đã mua): %d %s' % (mm, -over, who),
                              'amount': over * price})
            amount += over * price
        if over_a or over_m:
            upd.append(('usage', u['month'], over_a, over_m))   # phần tính thêm / trừ lại (delta)
    # AI: 10 ứng viên đầu tiên của workspace miễn phí (một lần)
    ai = con.execute('SELECT candidate, billed_ref FROM ai_usage WHERE tenant=? ORDER BY used_at', (tenant,)).fetchall()
    chargeable = [r['candidate'] for i, r in enumerate(ai) if i >= FREE_AI and not r['billed_ref']]
    if chargeable:
        lines.append({'text': 'Ứng viên dùng AI: %d × %s' % (len(chargeable), vnd(PRICE_AI)),
                      'amount': len(chargeable) * PRICE_AI})
        amount += len(chargeable) * PRICE_AI
        upd.append(('ai', chargeable))
    return lines, amount, upd


def _new_ref(con):
    prefix = 'SAP%s' % today().strftime('%y%m')
    n = con.execute("SELECT COUNT(*) FROM statements WHERE ref LIKE ?", (prefix + '%',)).fetchone()[0]
    return '%s%03d' % (prefix, n + 1)


def create_statement(con, tenant, kind, lines, due=None, extra_upd=None):
    """Lập bản kê. Mã bản kê (vd SAP2612001) cũng là nội dung chuyển khoản."""
    ref = _new_ref(con)
    amount = sum(l['amount'] for l in lines)
    con.execute('INSERT INTO statements(ref, tenant, kind, issued, due, amount, lines, view_key, billed) '
                'VALUES (?,?,?,?,?,?,?,?,?)',
                (ref, tenant, kind, today().isoformat(), (due or today()).isoformat(), amount,
                 json.dumps(lines, ensure_ascii=False), secrets.token_urlsafe(16),
                 json.dumps([u for u in extra_upd or [] if u[0] == 'usage'])))
    for u in extra_upd or []:
        if u[0] == 'usage':
            con.execute('UPDATE usage SET admin_billed=admin_billed+?, mobile_billed=mobile_billed+? '
                        'WHERE tenant=? AND month=?', (u[2], u[3], tenant, u[1]))
        elif u[0] == 'ai':
            con.executemany('UPDATE ai_usage SET billed_ref=? WHERE tenant=? AND candidate=?',
                            [(ref, tenant, c) for c in u[1]])
    return ref


def add_months(d, n):
    y, m = divmod(d.month - 1 + n, 12)
    return dt.date(d.year + y, m + 1, 1)


def create_term(con, tenant, admin, mobile, start=None):
    """Lập bản kê kỳ mới. Kỳ đầu tiên của workspace: 6 tháng tính đủ; từ kỳ hai: 12 tháng trả 10.
    Kỳ bắt đầu ngày 1 của tháng; cộng thêm dùng vượt + AI chưa tính."""
    first = con.execute('SELECT COUNT(*) FROM periods WHERE tenant=?', (tenant,)).fetchone()[0] == 0
    if start is None:
        last = con.execute('SELECT end FROM periods WHERE tenant=? ORDER BY end DESC LIMIT 1', (tenant,)).fetchone()
        start = (dt.date.fromisoformat(last['end']) + dt.timedelta(days=1)) if last and \
            dt.date.fromisoformat(last['end']) >= today() else today().replace(day=1)
    months, billed = (6, 6) if first else (12, 10)
    end = add_months(start, months) - dt.timedelta(days=1)
    span = '%s – %s' % (start.strftime('%d/%m/%Y'), end.strftime('%d/%m/%Y'))
    lines = []
    if admin:
        lines.append({'text': 'Người quản trị: %d × %s × %d tháng (%s)' % (admin, vnd(PRICE_ADMIN), billed, span),
                      'amount': admin * PRICE_ADMIN * billed})
    if mobile:
        lines.append({'text': 'Nhân viên dùng app: %d × %s × %d tháng (%s)' % (mobile, vnd(PRICE_MOBILE), billed, span),
                      'amount': mobile * PRICE_MOBILE * billed})
    if not first:
        lines.append({'text': 'Kỳ 12 tháng: trả 10 tháng, tặng 2 tháng', 'amount': 0})
    # Ghi kỳ trước rồi mới tính dùng vượt: tháng nằm trong kỳ mới được tính theo số đã mua.
    pid = con.execute('INSERT INTO periods(tenant, start, end, admin, mobile) VALUES (?,?,?,?,?)',
                      (tenant, start.isoformat(), end.isoformat(), admin, mobile)).lastrowid
    extra, _, upd = unbilled_lines(con, tenant)
    lines += extra
    due = max(start, today())   # gia hạn lập trước: hạn = ngày bắt đầu kỳ mới
    ref = create_statement(con, tenant, 'term', lines, due=due, extra_upd=upd)
    con.execute('UPDATE periods SET statement_ref=? WHERE id=?', (ref, pid))
    return ref


# ── Trạng thái trả về cho workspace ───────────────────────────────────────
def state_for(con, tenant):
    p = period_on(con, tenant, today())
    # Kỳ đã mua chỉ có hiệu lực khi bản kê của kỳ đã thanh toán hoặc chưa quá hạn khoá.
    open_st = con.execute('SELECT * FROM statements WHERE tenant=? AND paid_at IS NULL AND void=0 '
                          'ORDER BY due LIMIT 1', (tenant,)).fetchone()
    locked = bool(open_st and dt.date.fromisoformat(open_st['due']) + dt.timedelta(days=LOCK_AFTER_DAYS) < today())
    res = {'ok': True, 'paid_admin': p['admin'] if p else 0, 'paid_mobile': p['mobile'] if p else 0,
           'period_start': p['start'] if p else None, 'period_end': p['end'] if p else None,
           'locked': locked, 'due_ref': None, 'due_amount': 0, 'due_date': None, 'due_url': None}
    if open_st:
        res.update({'due_ref': open_st['ref'], 'due_amount': open_st['amount'], 'due_date': open_st['due'],
                    'due_url': '%s/v1/billing/statement/%s?k=%s' % (PUBLIC_BASE, open_st['ref'], open_st['view_key'])})
    return res


@router.post('/v1/billing/sync')
async def billing_sync(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({'ok': False, 'error': 'bad_json'}, status_code=400)
    tenant, token = str(body.get('tenant') or ''), str(body.get('token') or '')
    with _lock, db() as con:
        row = _auth(con, tenant, token)
        if not row:
            return JSONResponse({'ok': False, 'error': 'unauthorized'}, status_code=403)
        counts = body.get('counts') or {}
        con.execute('UPDATE tenants SET last_sync=?, admin_now=?, mobile_now=? WHERE tenant=?',
                    (dt.datetime.now().isoformat(), int(counts.get('admin') or 0),
                     int(counts.get('mobile') or 0), tenant))
        for u in (body.get('usage') or [])[:24]:
            month = str(u.get('month') or '')[:7]
            if len(month) != 7:
                continue
            con.execute('INSERT INTO usage(tenant, month, admin_peak, mobile_peak) VALUES (?,?,?,?) '
                        'ON CONFLICT(tenant, month) DO UPDATE SET '
                        'admin_peak=MAX(admin_peak, excluded.admin_peak), '
                        'mobile_peak=MAX(mobile_peak, excluded.mobile_peak)',
                        (tenant, month, int(u.get('admin_peak') or 0), int(u.get('mobile_peak') or 0)))
        # Ngưỡng an toàn: phần chưa tính quá 2.000.000 đ → lập bản kê bổ sung ngay
        has_open = con.execute('SELECT 1 FROM statements WHERE tenant=? AND paid_at IS NULL AND void=0',
                               (tenant,)).fetchone()
        has_period = con.execute('SELECT 1 FROM periods WHERE tenant=?', (tenant,)).fetchone()
        # Khách còn miễn phí dùng vượt: không tự lập; BSD liên hệ và lập kỳ đầu (term).
        if has_period and not has_open:
            lines, amount, upd = unbilled_lines(con, tenant)
            if amount > EXTRA_THRESHOLD:
                ref = create_statement(con, tenant, 'extra', lines, extra_upd=upd)
                print('BILLING_EXTRA tenant=%s ref=%s amount=%s' % (tenant, ref, amount), flush=True)
        return state_for(con, tenant)


@router.get('/v1/billing/statement/{ref}', response_class=HTMLResponse)
def billing_statement(ref: str, k: str = ''):
    with db() as con:
        st = con.execute('SELECT s.*, t.company, t.email FROM statements s JOIN tenants t USING (tenant) '
                         'WHERE ref=?', (ref,)).fetchone()
    if not st or not k or not secrets.compare_digest(st['view_key'], k):
        return HTMLResponse('<h3>Không tìm thấy bản kê.</h3>', status_code=404)
    rows = ''.join('<tr><td>%s</td><td class="r">%s</td></tr>' % (escape(l['text']), vnd(l['amount']))
                   for l in json.loads(st['lines']))
    if st['paid_at']:
        pay = '<p class="paid">Đã thanh toán ngày %s. Cảm ơn quý khách.</p>' % \
              dt.date.fromisoformat(st['paid_at'][:10]).strftime('%d/%m/%Y')
    elif BANK_BIN and BANK_ACCOUNT:
        qr = 'https://img.vietqr.io/image/%s-%s-compact2.png?amount=%d&addInfo=%s&accountName=%s' % (
            BANK_BIN, BANK_ACCOUNT, st['amount'], quote(st['ref']), quote(BANK_ACCOUNT_NAME))
        pay = ('<h3>Chuyển khoản</h3><p>%s · Số tài khoản <b>%s</b> · %s<br>Số tiền <b>%s</b> · '
               'Nội dung <b>%s</b></p><img src="%s" width="260" alt="Mã QR chuyển khoản">') % (
            escape(BANK_NAME), escape(BANK_ACCOUNT), escape(BANK_ACCOUNT_NAME), vnd(st['amount']),
            escape(st['ref']), qr)
    else:
        pay = '<p>Thông tin chuyển khoản: vui lòng liên hệ info@bsdinsight.com.</p>'
    d = lambda s: dt.date.fromisoformat(s[:10]).strftime('%d/%m/%Y')
    html = """<!doctype html><html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>Bản kê %(ref)s · Sapiones</title><style>
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;max-width:720px;margin:32px auto;padding:0 16px;color:#1f2937}
table{width:100%%;border-collapse:collapse}td{padding:8px;border-bottom:1px solid #e5e7eb}.r{text-align:right;white-space:nowrap}
tfoot td{font-weight:700;border-top:2px solid #111}.muted{color:#6b7280;font-size:14px}.paid{color:#047857;font-weight:600}
</style></head><body>
<h2>Bản kê dịch vụ Sapiones %(ref)s</h2>
<p>%(company)s · workspace <b>%(tenant)s.sapiones.com</b><br>
Ngày lập %(issued)s · Hạn thanh toán %(due)s</p>
<table><tbody>%(rows)s</tbody><tfoot><tr><td>Tổng cộng</td><td class="r">%(total)s</td></tr></tfoot></table>
<p class="muted">Dịch vụ phần mềm Sapiones, không chịu thuế GTGT. Quá hạn %(lock)d ngày chưa thanh toán,
workspace bị khoá mềm (vẫn xem và xuất được dữ liệu).</p>
%(pay)s
<p class="muted">BSD · info@bsdinsight.com · sapiones.com</p></body></html>""" % {
        'ref': escape(st['ref']), 'company': escape(st['company'] or ''), 'tenant': escape(st['tenant']),
        'issued': d(st['issued']), 'due': d(st['due']), 'rows': rows, 'total': vnd(st['amount']),
        'lock': LOCK_AFTER_DAYS, 'pay': pay}
    return HTMLResponse(html)
