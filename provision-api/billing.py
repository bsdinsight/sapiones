# -*- coding: utf-8 -*-
"""Tính tiền workspace SaaS Sapiones (trang Cây tài liệu 1498, anh Đại duyệt 10/12/2026;
cách tính đợt 2 chốt 15/12/2026, trang 1606 "Tính giá").

Đợt 2 (15/12/2026):
- Nhân viên tính phí = có phiếu lương HOẶC dùng app/web/cổng trong tháng, mỗi người một lần
  (workspace gửi tổng + phần tách: có lương / chỉ dùng).
- Dự án là gói mua thêm: cờ project_enabled; tính thêm theo người dùng Dự án trong tháng.
- AI: 10 ứng viên miễn phí MỘT LẦN cho mỗi CÔNG TY (company_key = MST, chưa có thì email quản trị),
  xoá workspace đăng ký lại cùng công ty dùng chung quỹ. Tính khi ứng viên bắt đầu phỏng vấn.
- Đơn giá trong bảng prices (có ngày hiệu lực), đổi bằng billing_admin.py price, không sửa code.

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

# Giá khởi tạo bảng prices (lần đầu chạy). Sau đó đổi giá bằng billing_admin.py price set.
DEFAULT_PRICES = {'admin': 795000, 'mobile': 79500, 'ai': 53000}   # 'project': chưa có giá (chờ anh Đại)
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
CREATE TABLE IF NOT EXISTS prices (
  key TEXT NOT NULL, value INTEGER NOT NULL, valid_from TEXT NOT NULL, PRIMARY KEY (key, valid_from));
CREATE TABLE IF NOT EXISTS ai_quota (
  company_key TEXT PRIMARY KEY, free_used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS statements (
  ref TEXT PRIMARY KEY, tenant TEXT NOT NULL, kind TEXT NOT NULL, issued TEXT NOT NULL, due TEXT NOT NULL,
  amount INTEGER NOT NULL, lines TEXT NOT NULL, view_key TEXT NOT NULL, paid_at TEXT, void INTEGER DEFAULT 0,
  billed TEXT);
"""


# Cột thêm ở đợt 2 (bảng cũ trên VPS không có): thêm nếu thiếu.
_COLUMNS = {
    'tenants': [('mst', 'TEXT'), ('company_key', 'TEXT'), ('project_enabled', 'INTEGER DEFAULT 0'),
                ('project_now', 'INTEGER DEFAULT 0'),
                ('api_rate_per_key', 'INTEGER'), ('api_rate_per_workspace', 'INTEGER')],
    'usage': [('payslip_peak', 'INTEGER DEFAULT 0'), ('use_only_peak', 'INTEGER DEFAULT 0'),
              ('project_peak', 'INTEGER DEFAULT 0'), ('project_billed', 'INTEGER DEFAULT 0')],
    'ai_usage': [('free', 'INTEGER')],
}
_ready = False


def _migrate(con):
    for table, cols in _COLUMNS.items():
        have = {r[1] for r in con.execute('PRAGMA table_info(%s)' % table)}
        for name, decl in cols:
            if name not in have:
                con.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, name, decl))
    if not con.execute('SELECT 1 FROM prices LIMIT 1').fetchone():
        con.executemany('INSERT INTO prices(key, value, valid_from) VALUES (?,?,?)',
                        [(k, int(os.environ.get('PRICE_' + k.upper(), v)), '2000-01-01')
                         for k, v in DEFAULT_PRICES.items()])
    # company_key cho tenant cũ; lượt AI cũ: 10 ứng viên đầu của workspace là miễn phí (cách tính cũ).
    for t in con.execute('SELECT tenant, email, mst FROM tenants WHERE company_key IS NULL').fetchall():
        con.execute('UPDATE tenants SET company_key=? WHERE tenant=?',
                    (company_key(t['email'], t['mst']) or 'ws:' + t['tenant'], t['tenant']))
    for t in con.execute('SELECT DISTINCT tenant FROM ai_usage WHERE free IS NULL').fetchall():
        rows = con.execute('SELECT candidate FROM ai_usage WHERE tenant=? ORDER BY used_at', (t[0],)).fetchall()
        for i, r in enumerate(rows):
            con.execute('UPDATE ai_usage SET free=? WHERE tenant=? AND candidate=?', (int(i < FREE_AI), t[0], r[0]))
        key = _tenant_key(con, t[0])
        used = sum(1 for i in range(len(rows)) if i < FREE_AI)
        con.execute('INSERT INTO ai_quota(company_key, free_used) VALUES (?,?) ON CONFLICT(company_key) '
                    'DO UPDATE SET free_used=MAX(free_used, excluded.free_used)', (key, used))


def db():
    global _ready
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    if not _ready:
        con.executescript(SCHEMA)
        with con:
            _migrate(con)
        _ready = True
    return con


# ── Đơn giá (bảng prices) ─────────────────────────────────────────────────
def price(con, key, on=None):
    """Đơn giá hiệu lực tại ngày `on` (mặc định hôm nay). None = chưa có giá (vd Dự án chờ anh chốt)."""
    row = con.execute('SELECT value FROM prices WHERE key=? AND valid_from<=? ORDER BY valid_from DESC LIMIT 1',
                      (key, (on or today()).isoformat())).fetchone() \
        or con.execute('SELECT value FROM prices WHERE key=? ORDER BY valid_from LIMIT 1', (key,)).fetchone()
    return row['value'] if row else None


# ── Định danh công ty (quỹ AI dùng chung, chống lách bằng xoá / tạo lại workspace) ──
def norm_mst(mst):
    """MST chỉ giữ chữ số và dấu '-' của mã chi nhánh (vd 0101234567-001)."""
    s = ''.join(ch for ch in str(mst or '') if ch.isdigit() or ch == '-').strip('-')
    return s if len(s.replace('-', '')) >= 10 else ''


def company_key(email, mst=''):
    m = norm_mst(mst)
    if m:
        return 'mst:' + m
    e = (email or '').strip().lower()
    return ('email:' + e) if e else ''


def _tenant_key(con, tenant):
    row = con.execute('SELECT company_key FROM tenants WHERE tenant=?', (tenant,)).fetchone()
    return (row and row['company_key']) or 'ws:' + tenant


def void_statement(con, ref):
    """Huỷ bản kê chưa trả: trả lại đúng phần dùng vượt / AI nó đã tính, bỏ kỳ gắn với nó."""
    st = con.execute('SELECT * FROM statements WHERE ref=? AND paid_at IS NULL AND void=0', (ref,)).fetchone()
    if not st:
        return False
    for u in json.loads(st['billed'] or '[]'):
        _, month, da, dm = u[:4]
        dp = u[4] if len(u) > 4 else 0
        con.execute('UPDATE usage SET admin_billed=MAX(0, admin_billed-?), mobile_billed=MAX(0, mobile_billed-?), '
                    'project_billed=MAX(0, project_billed-?) WHERE tenant=? AND month=?',
                    (da, dm, dp, st['tenant'], month))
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


def register_tenant(tenant, token, email='', company='', mst=''):
    with _lock, db() as con:
        con.execute('INSERT OR REPLACE INTO tenants(tenant, token_hash, email, company, created_at, mst, company_key) '
                    'VALUES (?,?,?,?,?,?,?)', (tenant, _h(token), email, company, dt.datetime.now().isoformat(),
                                               norm_mst(mst) or None, company_key(email, mst) or 'ws:' + tenant))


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
    """Dòng dùng vượt + Dự án + AI chưa lập bản kê. Trả (lines, amount, updates) — updates ghi khi lập bản kê."""
    lines, amount, upd = [], 0, []
    p_admin, p_mobile, p_project = price(con, 'admin'), price(con, 'mobile'), price(con, 'project')
    project_on = bool((con.execute('SELECT project_enabled FROM tenants WHERE tenant=?', (tenant,)).fetchone()
                       or {'project_enabled': 0})['project_enabled'])
    for u in con.execute('SELECT * FROM usage WHERE tenant=? ORDER BY month', (tenant,)):
        aa, am = allowed_for_month(con, tenant, u['month'])
        over_a = max(0, u['admin_peak'] - aa) - u['admin_billed']
        over_m = max(0, u['mobile_peak'] - am) - u['mobile_billed']
        mm = '%s/%s' % (u['month'][5:], u['month'][:4])
        split = ''
        if u['payslip_peak'] or u['use_only_peak']:
            split = ' (tháng có %d nhân viên tính phí: %d có phiếu lương, %d chỉ dùng app/web)' % (
                u['mobile_peak'], u['payslip_peak'], u['use_only_peak'])
        # over > 0: dùng vượt chưa tính. over < 0: đã tính vượt nhưng sau đó kỳ mua phủ lại tháng này → trừ lại.
        for over, pr, who, note in ((over_a, p_admin, 'người quản trị', ''),
                                    (over_m, p_mobile, 'nhân viên', split)):
            if over > 0:
                lines.append({'text': 'Dùng vượt tháng %s: %d %s × %s%s' % (mm, over, who, vnd(pr), note),
                              'amount': over * pr})
            elif over < 0:
                lines.append({'text': 'Trừ dùng vượt tháng %s đã tính (nay thuộc kỳ đã mua): %d %s' % (mm, -over, who),
                              'amount': over * pr})
            amount += over * pr
        # Dự án: gói mua thêm, tính ngoài phí nhân viên theo người dùng Dự án trong tháng.
        # Chưa có giá (anh chưa chốt) thì để nguyên, không đánh dấu đã tính.
        over_p = 0
        if project_on and p_project:
            over_p = u['project_peak'] - u['project_billed']
            if over_p > 0:
                lines.append({'text': 'Dự án tháng %s: %d người dùng × %s' % (mm, over_p, vnd(p_project)),
                              'amount': over_p * p_project})
                amount += over_p * p_project
            else:
                over_p = 0
        if over_a or over_m or over_p:
            upd.append(('usage', u['month'], over_a, over_m, over_p))   # phần tính thêm / trừ lại (delta)
    # AI: quỹ miễn phí theo công ty đã trừ lúc dùng (cột free); ở đây chỉ tính lượt không miễn phí.
    ai = con.execute('SELECT candidate, free, billed_ref FROM ai_usage WHERE tenant=? ORDER BY used_at',
                     (tenant,)).fetchall()
    chargeable = [r['candidate'] for r in ai if not r['free'] and not r['billed_ref']]
    if chargeable:
        p_ai = price(con, 'ai')
        free_used = sum(1 for r in ai if r['free'])
        lines.append({'text': 'Ứng viên phỏng vấn AI: %d × %s (đã dùng %d ứng viên miễn phí)' % (
            len(chargeable), vnd(p_ai), free_used), 'amount': len(chargeable) * p_ai})
        amount += len(chargeable) * p_ai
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
            con.execute('UPDATE usage SET admin_billed=admin_billed+?, mobile_billed=mobile_billed+?, '
                        'project_billed=project_billed+? WHERE tenant=? AND month=?',
                        (u[2], u[3], u[4] if len(u) > 4 else 0, tenant, u[1]))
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
    p_admin, p_mobile = price(con, 'admin', start), price(con, 'mobile', start)
    if admin:
        lines.append({'text': 'Người quản trị: %d × %s × %d tháng (%s)' % (admin, vnd(p_admin), billed, span),
                      'amount': admin * p_admin * billed})
    if mobile:
        lines.append({'text': 'Nhân viên (có phiếu lương hoặc dùng app/web): %d × %s × %d tháng (%s)' % (
            mobile, vnd(p_mobile), billed, span), 'amount': mobile * p_mobile * billed})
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
    t = con.execute('SELECT * FROM tenants WHERE tenant=?', (tenant,)).fetchone()
    if t:
        res['project_enabled'] = bool(t['project_enabled'])
        for k in ('api_rate_per_key', 'api_rate_per_workspace'):
            if t[k] is not None:          # NULL = mặc định phía Odoo; 0 = tắt giới hạn
                res[k] = t[k]
    res.update(ai_quota(con, tenant))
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
        con.execute('UPDATE tenants SET last_sync=?, admin_now=?, mobile_now=?, project_now=? WHERE tenant=?',
                    (dt.datetime.now().isoformat(), int(counts.get('admin') or 0),
                     int(counts.get('mobile') or 0), int(counts.get('project') or 0), tenant))
        for u in (body.get('usage') or [])[:24]:
            month = str(u.get('month') or '')[:7]
            if len(month) != 7:
                continue
            mobile = int(u.get('mobile_peak') or 0)
            con.execute('INSERT INTO usage(tenant, month, admin_peak, mobile_peak, payslip_peak, use_only_peak, '
                        'project_peak) VALUES (?,?,?,?,?,?,?) '
                        'ON CONFLICT(tenant, month) DO UPDATE SET '
                        'admin_peak=MAX(admin_peak, excluded.admin_peak), '
                        # phần tách đi theo lần tổng cao nhất
                        'payslip_peak=CASE WHEN excluded.mobile_peak>mobile_peak THEN excluded.payslip_peak '
                        '  ELSE payslip_peak END, '
                        'use_only_peak=CASE WHEN excluded.mobile_peak>mobile_peak THEN excluded.use_only_peak '
                        '  ELSE use_only_peak END, '
                        'mobile_peak=MAX(mobile_peak, excluded.mobile_peak), '
                        'project_peak=MAX(project_peak, excluded.project_peak)',
                        (tenant, month, int(u.get('admin_peak') or 0), mobile, int(u.get('payslip_peak') or 0),
                         int(u.get('use_only_peak') or 0), int(u.get('project_peak') or 0)))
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


# ── AI: quỹ 10 ứng viên miễn phí theo công ty (anh Đại chốt 15/12/2026) ─────────────────
def ai_quota(con, tenant):
    key = _tenant_key(con, tenant)
    row = con.execute('SELECT free_used FROM ai_quota WHERE company_key=?', (key,)).fetchone()
    used = row['free_used'] if row else 0
    return {'ai_free_total': FREE_AI, 'ai_free_left': max(0, FREE_AI - used), 'ai_price': price(con, 'ai')}


def ai_use(con, tenant, candidate, confirm=False):
    """Ghi một ứng viên bắt đầu phỏng vấn AI (trả lời câu đầu). Một lần cho mỗi ứng viên dù chuyển
    web ↔ app hay hẹn lại; đã ghi thì không hoàn lại kể cả khi xoá ứng viên.
    Hết lượt miễn phí: chưa ghi, trả needs_confirm để màn hình báo phí trước; gọi lại với confirm=True."""
    old = con.execute('SELECT free FROM ai_usage WHERE tenant=? AND candidate=?', (tenant, candidate)).fetchone()
    if old:
        return dict(ai_quota(con, tenant), ok=True, recorded=True, already=True, charged=not old['free'])
    q = ai_quota(con, tenant)
    free = q['ai_free_left'] > 0
    if not free and not confirm:
        has_paid = bool(con.execute('SELECT 1 FROM periods WHERE tenant=?', (tenant,)).fetchone())
        return dict(q, ok=True, recorded=False, needs_confirm=True, has_paid_plan=has_paid)
    con.execute('INSERT INTO ai_usage(tenant, candidate, used_at, free) VALUES (?,?,?,?)',
                (tenant, candidate, dt.datetime.now().isoformat(), int(free)))
    if free:
        con.execute('INSERT INTO ai_quota(company_key, free_used) VALUES (?,1) ON CONFLICT(company_key) '
                    'DO UPDATE SET free_used=free_used+1', (_tenant_key(con, tenant),))
    return dict(ai_quota(con, tenant), ok=True, recorded=True, already=False, charged=not free)


async def _ai_body(request):
    try:
        body = await request.json()
    except Exception:
        return None, None, JSONResponse({'ok': False, 'error': 'bad_json'}, status_code=400)
    return body, str(body.get('tenant') or ''), None


@router.post('/v1/ai/quota')
async def ai_quota_view(request: Request):
    body, tenant, bad = await _ai_body(request)
    if bad:
        return bad
    with _lock, db() as con:
        if not _auth(con, tenant, str(body.get('token') or '')):
            return JSONResponse({'ok': False, 'error': 'unauthorized'}, status_code=403)
        return dict(ai_quota(con, tenant), ok=True)


@router.post('/v1/ai/use')
async def ai_use_view(request: Request):
    body, tenant, bad = await _ai_body(request)
    if bad:
        return bad
    cand = str(body.get('candidate_ref') or '').strip()[:128]
    if not cand:
        return JSONResponse({'ok': False, 'error': 'candidate_required'}, status_code=400)
    with _lock, db() as con:
        if not _auth(con, tenant, str(body.get('token') or '')):
            return JSONResponse({'ok': False, 'error': 'unauthorized'}, status_code=403)
        return ai_use(con, tenant, cand, bool(body.get('confirm')))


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
