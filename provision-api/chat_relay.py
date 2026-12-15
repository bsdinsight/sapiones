# -*- coding: utf-8 -*-
"""Bộ chuyển tiếp bot chat (Slack / Microsoft Teams / Google Chat) cho Sapiones SaaS.

Đặc tả: docs/tai_lieu_du_an/tich_hop_proxy_bot_dac_ta.md (BA duyệt 14/12/2026).

- Một ứng dụng chung mỗi nền tảng; nền tảng gọi về auth.sapiones.com/integration/...
- Kiểm chữ ký TRƯỚC, rồi chuyển nguyên byte về Odoo của tenant (theo Host). Tenant kiểm lại.
- Khoá ứng dụng chỉ nằm ở đây (.env). Tenant gửi tin qua POST /v1/chat/send bằng khoá riêng
  (HMAC, có timestamp, xoay / thu hồi được), chỉ tới workspace và hội thoại đã gắn với chính nó.
- Nhật ký không lưu nội dung, header Authorization hay mã người dùng.
"""
import base64
import datetime as dt
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html import escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

import billing

router = APIRouter()
_lock = threading.RLock()   # log() có thể được gọi khi đang giữ khoá

ENV = os.environ.get
SLACK_SIGNING_SECRET = ENV('SLACK_SIGNING_SECRET', '')
SLACK_CLIENT_ID = ENV('SLACK_CLIENT_ID', '')
SLACK_CLIENT_SECRET = ENV('SLACK_CLIENT_SECRET', '')
TEAMS_APP_ID = ENV('TEAMS_APP_ID', '')
TEAMS_APP_SECRET = ENV('TEAMS_APP_SECRET', '')
GCHAT_PROJECT_NUMBER = ENV('GCHAT_PROJECT_NUMBER', '')
GCHAT_SA_JSON = ENV('GCHAT_SA_JSON', '')          # đường dẫn tệp JSON hoặc chính JSON
RELAY_SECRET = ENV('RELAY_SECRET', '')
RELAY_ODOO_URL = ENV('RELAY_ODOO_URL', '')        # vd http://172.25.0.2:8069; trống → docker inspect
RELAY_ODOO_CONTAINER = ENV('RELAY_ODOO_CONTAINER', 'sapiones-odoo')
BASE_DOMAIN = ENV('BASE_DOMAIN', 'sapiones.com')
RELAY_PUBLIC = ENV('RELAY_PUBLIC_BASE', 'https://auth.%s' % BASE_DOMAIN)
UA = 'Sapiones-Chat-Relay/1'
FORWARD_TIMEOUT = 8
LOG_DAYS = 30
SKEW = 300

TEAMS_OPENID = 'https://login.botframework.com/v1/.well-known/openidconfiguration'
TEAMS_ISSUER = 'https://api.botframework.com'
TEAMS_SERVICE_HOSTS = ('botframework.com', 'trafficmanager.net', 'teams.microsoft.com')
GCHAT_JWKS = 'https://www.googleapis.com/service_accounts/v1/jwk/chat@system.gserviceaccount.com'
GCHAT_ISSUER = 'chat@system.gserviceaccount.com'

PATHS = {
    'slack': ('/integration/slack/events', '/integration/slack/interact'),
    'teams': ('/integration/teams/messages',),
    'gchat': ('/integration/gchat/events',),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_routes (
  platform TEXT NOT NULL, workspace TEXT NOT NULL, tenant TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (platform, workspace));
CREATE TABLE IF NOT EXISTS chat_convs (
  platform TEXT NOT NULL, workspace TEXT NOT NULL, conv TEXT NOT NULL, service_url TEXT,
  seen_at TEXT NOT NULL, PRIMARY KEY (platform, workspace, conv));
CREATE TABLE IF NOT EXISTS chat_tenant_keys (
  key_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, key_enc TEXT NOT NULL,
  created_at TEXT NOT NULL, expires_at TEXT, revoked_at TEXT);
CREATE TABLE IF NOT EXISTS chat_slack_tokens (
  workspace TEXT PRIMARY KEY, token_enc TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chat_replay (
  key_id TEXT NOT NULL, sig TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (key_id, sig));
CREATE TABLE IF NOT EXISTS chat_relay_log (
  at TEXT NOT NULL, platform TEXT, workspace TEXT, tenant TEXT, path TEXT, op TEXT, key_id TEXT,
  result TEXT NOT NULL, http_status INTEGER, ms INTEGER, ip_net TEXT);
CREATE INDEX IF NOT EXISTS chat_relay_log_at ON chat_relay_log(at);
"""


def db():
    con = billing.db()
    con.executescript(SCHEMA)
    return con


def now_iso():
    return dt.datetime.now().isoformat(timespec='seconds')


def _rate_ok(key, limit, window):
    from app import _rate_ok as rate   # app.py nạp module này; nhập muộn để khỏi vòng lặp
    return rate(key, limit, window)


def _ip(request):
    return request.headers.get('cf-connecting-ip') or (request.client.host if request.client else '')


def _ip_net(ip):
    try:
        a = ipaddress.ip_address(ip)
        return str(ipaddress.ip_network('%s/%d' % (ip, 24 if a.version == 4 else 48), strict=False))
    except ValueError:
        return ''


def log(result, *, platform='', workspace='', tenant='', path='', op='', key_id='', status=0, t0=None, ip=''):
    try:
        with _lock, db() as con:
            con.execute('INSERT INTO chat_relay_log VALUES (?,?,?,?,?,?,?,?,?,?,?)', (
                now_iso(), platform, workspace, tenant, path, op, key_id, result, status,
                int((time.time() - t0) * 1000) if t0 else 0, _ip_net(ip)))
            if secrets.randbelow(200) == 0:
                cut = (dt.datetime.now() - dt.timedelta(days=LOG_DAYS)).isoformat()
                con.execute('DELETE FROM chat_relay_log WHERE at < ?', (cut,))
                con.execute('DELETE FROM chat_replay WHERE at < ?', (time.time() - 600,))
    except Exception as e:   # nhật ký không được làm hỏng lời gọi
        print('CHAT_LOG_ERROR', repr(e), flush=True)


def _err(status, error):
    return JSONResponse({'error': error}, status_code=status)


# ---------------------------------------------------------------- mã hoá khoá lưu trữ
def _fernet():
    from cryptography.fernet import Fernet
    if not RELAY_SECRET:
        raise RuntimeError('RELAY_SECRET chưa đặt')
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(('enc:' + RELAY_SECRET).encode()).digest()))


def enc(s):
    return _fernet().encrypt(s.encode()).decode()


def dec(s):
    return _fernet().decrypt(s.encode()).decode()


def _sign_relay(data):
    raw = base64.urlsafe_b64encode(json.dumps(data, separators=(',', ':')).encode()).rstrip(b'=').decode()
    mac = hmac.new(('link:' + RELAY_SECRET).encode(), raw.encode(), hashlib.sha256).hexdigest()[:32]
    return raw + '.' + mac


def _verify_relay(code):
    try:
        raw, mac = code.rsplit('.', 1)
    except (ValueError, AttributeError):
        return None
    good = hmac.new(('link:' + RELAY_SECRET).encode(), raw.encode(), hashlib.sha256).hexdigest()[:32]
    if not RELAY_SECRET or not hmac.compare_digest(good, mac):
        return None
    data = json.loads(base64.urlsafe_b64decode(raw + '=' * (-len(raw) % 4)))
    return data if data.get('exp', 0) > time.time() else None


# ---------------------------------------------------------------- kiểm chữ ký nền tảng
def slack_valid(body, ts, sig, now=None):
    if not SLACK_SIGNING_SECRET:
        return False
    try:
        if abs((now or time.time()) - int(ts)) > SKEW:
            return False
    except (TypeError, ValueError):
        return False
    expect = 'v0=' + hmac.new(SLACK_SIGNING_SECRET.encode(), b'v0:' + ts.encode() + b':' + body,
                              hashlib.sha256).hexdigest()
    return hmac.compare_digest(expect, sig or '')


_JWKS = {}


def _jwk_client(url):
    import jwt
    hit = _JWKS.get(url)
    if hit and hit[0] > time.time():
        return hit[1]
    client = jwt.PyJWKClient(url, cache_keys=True, lifespan=6 * 3600, headers={'User-Agent': UA})
    _JWKS[url] = (time.time() + 6 * 3600, client)
    return client


def _teams_jwks_url():
    hit = _JWKS.get('teams_cfg')
    if hit and hit[0] > time.time():
        return hit[1]
    req = urllib.request.Request(TEAMS_OPENID, headers={'User-Agent': UA})
    url = json.loads(urllib.request.urlopen(req, timeout=10).read())['jwks_uri']
    _JWKS['teams_cfg'] = (time.time() + 6 * 3600, url)
    return url


def jwt_claims(token, jwks_url, audience, issuer):
    import jwt
    key = _jwk_client(jwks_url).get_signing_key_from_jwt(token).key
    return jwt.decode(token, key, algorithms=['RS256'], audience=audience, issuer=issuer, leeway=SKEW)


def teams_claims(request, body):
    if not TEAMS_APP_ID:
        return None
    auth = request.headers.get('authorization', '')
    if not auth.startswith('Bearer '):
        return None
    try:
        claims = jwt_claims(auth[7:], _teams_jwks_url(), TEAMS_APP_ID, TEAMS_ISSUER)
    except Exception:
        return None
    act = json.loads(body or b'{}')
    su = (claims.get('serviceurl') or '').rstrip('/')
    if su and su != (act.get('serviceUrl') or '').rstrip('/'):
        return None
    return act


def gchat_ok(request):
    if not GCHAT_PROJECT_NUMBER:
        return False
    auth = request.headers.get('authorization', '')
    if not auth.startswith('Bearer '):
        return False
    try:
        jwt_claims(auth[7:], GCHAT_JWKS, GCHAT_PROJECT_NUMBER, GCHAT_ISSUER)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- định tuyến
def route_of(platform, workspace):
    if not workspace:
        return None
    with db() as con:
        row = con.execute('SELECT tenant FROM chat_routes WHERE platform=? AND workspace=?',
                          (platform, workspace)).fetchone()
    return row['tenant'] if row else None


def seen_conv(platform, workspace, conv, service_url=None):
    if not conv:
        return
    with _lock, db() as con:
        con.execute('INSERT INTO chat_convs VALUES (?,?,?,?,?) ON CONFLICT(platform, workspace, conv) '
                    'DO UPDATE SET seen_at=excluded.seen_at, service_url=coalesce(excluded.service_url, service_url)',
                    (platform, workspace, conv, service_url, now_iso()))


_ODOO = {}


def odoo_url():
    if RELAY_ODOO_URL:
        return RELAY_ODOO_URL.rstrip('/')
    hit = _ODOO.get('url')
    if hit and hit[0] > time.time():
        return hit[1]
    ip = subprocess.run(['docker', 'inspect', '-f', '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}',
                         RELAY_ODOO_CONTAINER], capture_output=True, text=True, timeout=5).stdout.split()[0]
    url = 'http://%s:8069' % ip
    _ODOO['url'] = (time.time() + 300, url)
    return url


KEEP_HEADERS = ('content-type', 'authorization', 'x-slack-signature', 'x-slack-request-timestamp',
                'x-slack-retry-num', 'x-slack-retry-reason')


def forward(request, body, tenant):
    """Chuyển nguyên byte về Odoo của tenant; trả nguyên phản hồi."""
    host = '%s.%s' % (tenant, BASE_DOMAIN)
    headers = {k: v for k, v in request.headers.items() if k.lower() in KEEP_HEADERS}
    headers.update({'Host': host, 'X-Forwarded-Host': host, 'X-Forwarded-Proto': 'https', 'User-Agent': UA})
    req = urllib.request.Request(odoo_url() + request.url.path, data=body, headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=FORWARD_TIMEOUT) as r:
            return r.status, r.read(), r.headers.get('Content-Type', 'application/json')
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers.get('Content-Type', 'text/plain')


def _relay(request, body, platform, workspace, t0, ip):
    tenant = route_of(platform, workspace)
    if not tenant:
        return None, tenant
    if not _rate_ok('chatws:%s:%s' % (platform, workspace), 120, 60):
        log('rate_limited', platform=platform, workspace=workspace, tenant=tenant, path=request.url.path,
            status=429, t0=t0, ip=ip)
        return Response(status_code=429), tenant
    try:
        status, content, ctype = forward(request, body, tenant)
    except Exception:
        log('timeout', platform=platform, workspace=workspace, tenant=tenant, path=request.url.path,
            status=200, t0=t0, ip=ip)
        return Response(status_code=200), tenant
    log('ok' if status < 500 else 'tenant_error', platform=platform, workspace=workspace, tenant=tenant,
        path=request.url.path, status=status, t0=t0, ip=ip)
    return Response(content=content, status_code=status, media_type=ctype), tenant


_BAD = {}   # mạng /24 → [thời điểm gửi sai chữ ký]
BAD_LIMIT, BAD_WINDOW = 30, 600


def _bad_sig(request, platform, t0, ip):
    log('bad_signature', platform=platform, path=request.url.path, status=401, t0=t0, ip=ip)
    net, now = _ip_net(ip), time.time()
    _BAD[net] = [t for t in _BAD.get(net, []) if now - t < BAD_WINDOW] + [now]
    return Response(status_code=401)


def _banned(ip):
    """Quá 30 lần sai chữ ký trong 10 phút từ cùng mạng → 429 tới khi số lần trong cửa sổ giảm."""
    net, now = _ip_net(ip), time.time()
    return len([t for t in _BAD.get(net, []) if now - t < BAD_WINDOW]) >= BAD_LIMIT


# ---------------------------------------------------------------- lời gọi vào: Slack
@router.post('/integration/slack/events')
@router.post('/integration/slack/interact')
async def slack_in(request: Request):
    t0, ip = time.time(), _ip(request)
    if _banned(ip):
        return Response(status_code=429)
    body = await request.body()
    if not slack_valid(body, request.headers.get('x-slack-request-timestamp'), request.headers.get('x-slack-signature')):
        return _bad_sig(request, 'slack', t0, ip)
    team = ''
    if request.url.path.endswith('/events'):
        data = json.loads(body or b'{}')
        if data.get('type') == 'url_verification':
            log('ok', platform='slack', path=request.url.path, status=200, t0=t0, ip=ip)
            return JSONResponse({'challenge': data.get('challenge')})
        team = data.get('team_id') or ''
        ev = data.get('event') or {}
        if ev.get('channel_type') == 'im':
            seen_conv('slack', team, ev.get('channel'))
    else:
        form = urllib.parse.parse_qs(body.decode())
        payload = json.loads((form.get('payload') or ['{}'])[0])
        team = (payload.get('team') or {}).get('id') or ''
    resp, tenant = _relay(request, body, 'slack', team, t0, ip)
    if resp is None:
        log('no_route', platform='slack', workspace=team, path=request.url.path, status=200, t0=t0, ip=ip)
        return Response(status_code=200)
    return resp


# ---------------------------------------------------------------- lời gọi vào: Teams
def _teams_token():
    hit = _JWKS.get('teams_token')
    if hit and hit[0] > time.time():
        return hit[1]
    data = urllib.parse.urlencode({'grant_type': 'client_credentials', 'client_id': TEAMS_APP_ID,
                                   'client_secret': TEAMS_APP_SECRET,
                                   'scope': 'https://api.botframework.com/.default'}).encode()
    req = urllib.request.Request('https://login.microsoftonline.com/botframework.com/oauth2/v2.0/token',
                                 data=data, headers={'User-Agent': UA})
    tok = json.loads(urllib.request.urlopen(req, timeout=10).read())
    _JWKS['teams_token'] = (time.time() + int(tok.get('expires_in', 3600)) - 120, tok['access_token'])
    return tok['access_token']


def _service_url_ok(url):
    host = (urllib.parse.urlparse(url or '').hostname or '').lower()
    return urllib.parse.urlparse(url or '').scheme == 'https' and any(
        host == h or host.endswith('.' + h) for h in TEAMS_SERVICE_HOSTS)


def _http_json(method, url, payload, token):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method=method, headers={
        'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json', 'User-Agent': UA})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        return e.code, {}


def connect_url(platform, workspace):
    return '%s/chat/connect?c=%s' % (RELAY_PUBLIC, urllib.parse.quote(_sign_relay(
        {'p': platform, 'w': workspace, 'exp': int(time.time()) + 86400})))


def connect_card(platform, workspace):
    url = connect_url(platform, workspace)
    text = ('Sapiones chưa được kết nối với không gian làm việc này. Quản trị Sapiones của công ty bấm '
            '"Kết nối" để bắt đầu.')
    if platform == 'teams':
        return {'type': 'message', 'attachments': [{'contentType': 'application/vnd.microsoft.card.adaptive',
                'content': {'type': 'AdaptiveCard', 'version': '1.4',
                            'body': [{'type': 'TextBlock', 'text': text, 'wrap': True}],
                            'actions': [{'type': 'Action.OpenUrl', 'title': 'Kết nối', 'url': url}]}}]}
    return {'text': text, 'cardsV2': [{'cardId': 'sapiones-connect', 'card': {'sections': [{'widgets': [
        {'textParagraph': {'text': text}},
        {'buttonList': {'buttons': [{'text': 'Kết nối', 'onClick': {'openLink': {'url': url}}}]}}]}]}}]}


@router.post('/integration/teams/messages')
async def teams_in(request: Request):
    t0, ip = time.time(), _ip(request)
    if _banned(ip):
        return Response(status_code=429)
    body = await request.body()
    act = teams_claims(request, body)
    if act is None:
        return _bad_sig(request, 'teams', t0, ip)
    conv = act.get('conversation') or {}
    tenant_id = conv.get('tenantId') or ((act.get('channelData') or {}).get('tenant') or {}).get('id') or ''
    if conv.get('conversationType') in (None, 'personal') and _service_url_ok(act.get('serviceUrl')):
        seen_conv('teams', tenant_id, conv.get('id'), act.get('serviceUrl'))
    resp, tenant = _relay(request, body, 'teams', tenant_id, t0, ip)
    if resp is not None:
        return resp
    log('no_route', platform='teams', workspace=tenant_id, path=request.url.path, status=200, t0=t0, ip=ip)
    if (act.get('type') in ('message', 'conversationUpdate') and TEAMS_APP_SECRET and tenant_id
            and _service_url_ok(act.get('serviceUrl')) and _rate_ok('chatconn:teams:%s' % tenant_id, 5, 3600)):
        try:
            _http_json('POST', '%s/v3/conversations/%s/activities' % (act['serviceUrl'].rstrip('/'), conv.get('id')),
                       connect_card('teams', tenant_id), _teams_token())
        except Exception as e:
            print('CHAT_CONNECT_TEAMS_ERROR', repr(e), flush=True)
    return Response(status_code=200)


@router.post('/integration/gchat/events')
async def gchat_in(request: Request):
    t0, ip = time.time(), _ip(request)
    if _banned(ip):
        return Response(status_code=429)
    body = await request.body()
    if not gchat_ok(request):
        return _bad_sig(request, 'gchat', t0, ip)
    ev = json.loads(body or b'{}')
    domain = (ev.get('user') or {}).get('domainId') or ''
    space = (ev.get('space') or {}).get('name')
    seen_conv('gchat', domain, space)
    resp, tenant = _relay(request, body, 'gchat', domain, t0, ip)
    if resp is not None:
        return resp
    log('no_route', platform='gchat', workspace=domain, path=request.url.path, status=200, t0=t0, ip=ip)
    if not domain:
        return JSONResponse({'text': 'Sapiones chỉ dùng được với tài khoản Google Workspace của công ty.'})
    return JSONResponse(connect_card('gchat', domain))


# ---------------------------------------------------------------- trang "Kết nối"
CONNECT_HTML = """<!doctype html><html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Kết nối Sapiones</title>
<style>body{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;background:#f4f6f9;margin:0}
.c{max-width:480px;margin:40px auto;background:#fff;border-radius:10px;padding:22px;box-shadow:0 1px 3px rgba(0,0,0,.08)}
input{width:100%%;box-sizing:border-box;padding:10px;font-size:16px;border:1px solid #d0d5dd;border-radius:6px}
button{margin-top:12px;width:100%%;padding:12px;border:0;border-radius:6px;background:#1f6feb;color:#fff;font-size:16px}
.e{color:#b42318;margin-bottom:10px}.m{color:#667085;font-size:14px}</style></head><body><div class="c">
<h2>Kết nối với Sapiones</h2>%(err)s
<p class="m">Nhập địa chỉ Sapiones của công ty. Bạn sẽ được chuyển tới đó để <b>quản trị</b> xác nhận.</p>
<form method="post"><input type="hidden" name="c" value="%(c)s">
<input name="tenant" placeholder="congty.%(base)s" autofocus required><button>Tiếp tục</button></form>
</div></body></html>"""


@router.get('/chat/connect', response_class=HTMLResponse)
def connect_page(c: str = ''):
    if not _verify_relay(c):
        return HTMLResponse('<p>Liên kết không còn hiệu lực. Nhắn lại cho bot để nhận liên kết mới.</p>', 400)
    return HTMLResponse(CONNECT_HTML % {'err': '', 'c': escape(c), 'base': BASE_DOMAIN})


@router.post('/chat/connect')
async def connect_post(request: Request):
    ip = _ip(request)
    form = urllib.parse.parse_qs((await request.body()).decode())
    c = (form.get('c') or [''])[0]
    raw = (form.get('tenant') or [''])[0].strip().lower()
    if not _rate_ok('chatconnect:%s' % ip, 10, 60):
        return HTMLResponse('Quá nhiều lần thử, đợi một phút.', 429)
    if not _verify_relay(c):
        return HTMLResponse('<p>Liên kết không còn hiệu lực.</p>', 400)
    host = urllib.parse.urlparse(raw if '://' in raw else 'https://' + raw).hostname or ''
    tenant = host[:-len('.' + BASE_DOMAIN)] if host.endswith('.' + BASE_DOMAIN) else host
    with db() as con:
        ok = con.execute('SELECT 1 FROM tenants WHERE tenant=?', (tenant,)).fetchone()
    if not ok:
        return HTMLResponse(CONNECT_HTML % {'err': '<p class="e">Không tìm thấy địa chỉ này.</p>', 'c': escape(c),
                                            'base': BASE_DOMAIN}, 404)
    return RedirectResponse('https://%s.%s/integration/chat/claim?c=%s' % (tenant, BASE_DOMAIN,
                                                                         urllib.parse.quote(c)), 302)


# ---------------------------------------------------------------- API cho tenant (token tính tiền)
async def _tenant_body(request):
    body = await request.json()
    tenant, token = str(body.get('tenant') or ''), str(body.get('token') or '')
    if not _rate_ok('chattenant:%s' % tenant, 30, 3600):
        return None, None, _err(429, 'rate_limited')
    with db() as con:
        row = billing._auth(con, tenant, token)   # trả None khi sai — KHÔNG ném lỗi
    if not row:
        return None, None, _err(401, 'unauthorized')
    return tenant, body, None


def _put_route(con, tenant, platform, workspace):
    row = con.execute('SELECT tenant FROM chat_routes WHERE platform=? AND workspace=?',
                      (platform, workspace)).fetchone()
    if row and row['tenant'] != tenant:
        return False
    con.execute('INSERT INTO chat_routes VALUES (?,?,?,?,?) ON CONFLICT(platform, workspace) '
                'DO UPDATE SET updated_at=excluded.updated_at', (platform, workspace, tenant, now_iso(), now_iso()))
    return True


@router.post('/v1/chat/routes')
async def routes_add(request: Request):
    tenant, body, err = await _tenant_body(request)
    if err:
        return err
    platform, workspace = body.get('platform'), str(body.get('workspace') or '')
    if platform not in PATHS or not workspace:
        return _err(400, 'bad_request')
    if platform == 'slack':
        return _err(400, 'slack_routes_via_oauth')   # Slack chỉ ghi route qua OAuth (mã team do Slack trả)
    with _lock, db() as con:
        ok = _put_route(con, tenant, platform, workspace)
    log('route_add' if ok else 'route_taken', platform=platform, workspace=workspace, tenant=tenant)
    return JSONResponse({'ok': True}) if ok else _err(409, 'workspace_taken')


@router.post('/v1/chat/routes/del')
async def routes_del(request: Request):
    tenant, body, err = await _tenant_body(request)
    if err:
        return err
    with _lock, db() as con:
        con.execute('DELETE FROM chat_routes WHERE platform=? AND workspace=? AND tenant=?',
                    (body.get('platform'), str(body.get('workspace') or ''), tenant))
    log('route_del', platform=body.get('platform') or '', workspace=str(body.get('workspace') or ''), tenant=tenant)
    return JSONResponse({'ok': True})


@router.post('/v1/chat/claim')
async def claim(request: Request):
    tenant, body, err = await _tenant_body(request)
    if err:
        return err
    data = _verify_relay(str(body.get('c') or ''))
    if not data or data.get('p') not in ('teams', 'gchat'):
        return _err(400, 'bad_code')
    with _lock, db() as con:
        ok = _put_route(con, tenant, data['p'], data['w'])
    log('claim' if ok else 'route_taken', platform=data['p'], workspace=data['w'], tenant=tenant)
    return JSONResponse({'ok': True, 'platform': data['p'], 'workspace': data['w']}) if ok \
        else _err(409, 'workspace_taken')


@router.post('/v1/chat/config')
async def chat_config(request: Request):
    """Khoá CÔNG KHAI tenant cần để kiểm chữ ký lần hai; không có khoá gửi tin."""
    tenant, body, err = await _tenant_body(request)
    if err:
        return err
    return JSONResponse({'relay_base': RELAY_PUBLIC, 'slack_signing_secret': SLACK_SIGNING_SECRET,
                         'slack_client_id': SLACK_CLIENT_ID, 'teams_app_id': TEAMS_APP_ID,
                         'gchat_audience': GCHAT_PROJECT_NUMBER})


@router.post('/v1/chat/key')
async def key_issue(request: Request):
    """Cấp khoá gửi tin cho tenant (trả MỘT lần). Tối đa 2 khoá dùng được; khoá cũ hết hạn sau 24 giờ."""
    tenant, body, err = await _tenant_body(request)
    if err:
        return err
    key_id, key = 'k_' + secrets.token_hex(6), secrets.token_urlsafe(32)
    soon = (dt.datetime.now() + dt.timedelta(hours=24)).isoformat(timespec='seconds')
    with _lock, db() as con:
        live = con.execute('SELECT key_id FROM chat_tenant_keys WHERE tenant=? AND revoked_at IS NULL '
                           'ORDER BY created_at DESC', (tenant,)).fetchall()
        for i, r in enumerate(live):
            if i == 0:
                con.execute('UPDATE chat_tenant_keys SET expires_at=? WHERE key_id=? AND expires_at IS NULL',
                            (soon, r['key_id']))
            else:
                con.execute('UPDATE chat_tenant_keys SET revoked_at=? WHERE key_id=?', (now_iso(), r['key_id']))
        con.execute('INSERT INTO chat_tenant_keys VALUES (?,?,?,?,NULL,NULL)', (key_id, tenant, enc(key), now_iso()))
    log('key_issue', tenant=tenant, key_id=key_id)
    return JSONResponse({'key_id': key_id, 'key': key})


@router.post('/v1/chat/key/revoke')
async def key_revoke(request: Request):
    tenant, body, err = await _tenant_body(request)
    if err:
        return err
    with _lock, db() as con:
        con.execute('UPDATE chat_tenant_keys SET revoked_at=? WHERE key_id=? AND tenant=? AND revoked_at IS NULL',
                    (now_iso(), str(body.get('key_id') or ''), tenant))
    log('key_revoke', tenant=tenant, key_id=str(body.get('key_id') or ''))
    return JSONResponse({'ok': True})


def _key_for(key_id, tenant):
    with db() as con:
        row = con.execute('SELECT * FROM chat_tenant_keys WHERE key_id=? AND tenant=?', (key_id, tenant)).fetchone()
    if not row or row['revoked_at'] or (row['expires_at'] and row['expires_at'] < now_iso()):
        return None
    return dec(row['key_enc'])


def sign_send(key, ts, body):
    return 'v1=' + hmac.new(key.encode(), str(ts).encode() + b'.' + body, hashlib.sha256).hexdigest()


@router.post('/v1/chat/slack/oauth')
async def slack_oauth(request: Request):
    """Tenant chuyển code OAuth; bộ chuyển tiếp đổi lấy token bot và giữ token. Tenant chỉ nhận team."""
    tenant, body, err = await _tenant_body(request)
    if err:
        return err
    data = urllib.parse.urlencode({'code': str(body.get('code') or ''), 'client_id': SLACK_CLIENT_ID,
                                   'client_secret': SLACK_CLIENT_SECRET,
                                   'redirect_uri': str(body.get('redirect_uri') or '')}).encode()
    req = urllib.request.Request('https://slack.com/api/oauth.v2.access', data=data, headers={'User-Agent': UA})
    r = json.loads(urllib.request.urlopen(req, timeout=10).read())
    if not r.get('ok'):
        return _err(400, 'slack_%s' % r.get('error'))
    team = r.get('team') or {}
    with _lock, db() as con:
        if not _put_route(con, tenant, 'slack', team.get('id')):
            log('route_taken', platform='slack', workspace=team.get('id'), tenant=tenant)
            return _err(409, 'workspace_taken')
        con.execute('INSERT INTO chat_slack_tokens VALUES (?,?,?) ON CONFLICT(workspace) DO UPDATE SET '
                    'token_enc=excluded.token_enc, updated_at=excluded.updated_at',
                    (team.get('id'), enc(r['access_token']), now_iso()))
    log('slack_install', platform='slack', workspace=team.get('id'), tenant=tenant)
    return JSONResponse({'ok': True, 'team_id': team.get('id'), 'team_name': team.get('name')})


# ---------------------------------------------------------------- gửi tin thay tenant
def _gchat_token():
    import jwt
    hit = _JWKS.get('gchat_token')
    if hit and hit[0] > time.time():
        return hit[1]
    raw = GCHAT_SA_JSON
    sa = json.loads(open(raw).read() if raw and not raw.strip().startswith('{') else raw)
    now = int(time.time())
    assertion = jwt.encode({'iss': sa['client_email'], 'scope': 'https://www.googleapis.com/auth/chat.bot',
                            'aud': 'https://oauth2.googleapis.com/token', 'iat': now, 'exp': now + 3600},
                           sa['private_key'], algorithm='RS256', headers={'kid': sa.get('private_key_id')})
    data = urllib.parse.urlencode({'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
                                   'assertion': assertion}).encode()
    tok = json.loads(urllib.request.urlopen(urllib.request.Request(
        'https://oauth2.googleapis.com/token', data=data, headers={'User-Agent': UA}), timeout=10).read())
    _JWKS['gchat_token'] = (now + int(tok.get('expires_in', 3600)) - 120, tok['access_token'])
    return tok['access_token']


def _conv_known(platform, workspace, conv):
    with db() as con:
        return con.execute('SELECT service_url FROM chat_convs WHERE platform=? AND workspace=? AND conv=?',
                           (platform, workspace, conv)).fetchone()


@router.post('/v1/chat/send')
async def send(request: Request):
    t0, ip = time.time(), _ip(request)
    h = request.headers
    tenant, key_id = h.get('x-sapiones-tenant', ''), h.get('x-sapiones-key-id', '')
    ts, sig = h.get('x-sapiones-timestamp', ''), h.get('x-sapiones-signature', '')
    body = await request.body()
    key = _key_for(key_id, tenant)
    try:
        fresh = abs(time.time() - int(ts)) <= SKEW
    except ValueError:
        fresh = False
    if not key or not fresh or not hmac.compare_digest(sign_send(key, ts, body), sig):
        log('bad_signature', tenant=tenant, key_id=key_id, path='/v1/chat/send', op='send', status=401, t0=t0, ip=ip)
        return _err(401, 'unauthorized')
    with _lock, db() as con:
        try:
            con.execute('INSERT INTO chat_replay VALUES (?,?,?)', (key_id, sig, time.time()))
        except Exception:
            return _err(409, 'replay')
    if not (_rate_ok('chatsend:m:%s' % tenant, 60, 60) and _rate_ok('chatsend:h:%s' % tenant, 600, 3600)):
        log('rate_limited', tenant=tenant, key_id=key_id, op='send', status=429, t0=t0, ip=ip)
        return _err(429, 'rate_limited')
    msg = json.loads(body or b'{}')
    platform, workspace, op = msg.get('platform'), str(msg.get('workspace') or ''), msg.get('op', 'post')
    target, payload = (msg.get('target') or {}).get(platform) or {}, msg.get('payload') or {}
    if route_of(platform, workspace) != tenant:
        log('forbidden', platform=platform or '', workspace=workspace, tenant=tenant, key_id=key_id, op=op,
            status=403, t0=t0, ip=ip)
        return _err(403, 'not_your_workspace')
    status, ref = 0, ''
    try:
        if platform == 'slack':
            ch = target.get('channel')
            if not _conv_known('slack', workspace, ch):
                return _err(403, 'unknown_conversation')
            with db() as con:
                row = con.execute('SELECT token_enc FROM chat_slack_tokens WHERE workspace=?', (workspace,)).fetchone()
            if not row:
                return _err(409, 'slack_not_installed')
            url = 'https://slack.com/api/chat.update' if op == 'update' else 'https://slack.com/api/chat.postMessage'
            p = dict(payload, channel=ch, **({'ts': target.get('ts')} if op == 'update' else {}))
            status, r = _http_json('POST', url, p, dec(row['token_enc']))
            if not r.get('ok'):
                status = 502
            ref = '%s|%s' % (r.get('channel', ch), r.get('ts', target.get('ts', '')))
        elif platform == 'teams':
            conv = target.get('conversation')
            known = _conv_known('teams', workspace, conv)
            if not known or not _service_url_ok(known['service_url']):
                return _err(403, 'unknown_conversation')
            url = '%s/v3/conversations/%s/activities' % (known['service_url'].rstrip('/'), conv)
            if op == 'update':
                url += '/%s' % target.get('activity')
            status, r = _http_json('PUT' if op == 'update' else 'POST', url, payload, _teams_token())
            ref = r.get('id', target.get('activity', ''))
        elif platform == 'gchat':
            space = target.get('space') or ''
            if not _conv_known('gchat', workspace, space):
                return _err(403, 'unknown_conversation')
            if op == 'update':
                m = target.get('message') or ''
                if not m.startswith(space + '/messages/'):
                    return _err(403, 'unknown_conversation')
                status, r = _http_json('PATCH', 'https://chat.googleapis.com/v1/%s?updateMask=cardsV2' % m,
                                       payload, _gchat_token())
            else:
                status, r = _http_json('POST', 'https://chat.googleapis.com/v1/%s/messages' % space, payload,
                                       _gchat_token())
            ref = r.get('name', target.get('message', ''))
        else:
            return _err(400, 'bad_platform')
    except Exception as e:
        print('CHAT_SEND_ERROR', platform, repr(e), flush=True)
        status = 502
    ok = 200 <= status < 300
    log('ok' if ok else 'send_error', platform=platform, workspace=workspace, tenant=tenant, key_id=key_id,
        op=op, status=status, t0=t0, ip=ip)
    return JSONResponse({'ok': True, 'ref': ref}) if ok else _err(502, 'platform_error_%s' % status)
