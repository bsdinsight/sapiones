# -*- coding: utf-8 -*-
"""Hỗ trợ khách: workspace gửi yêu cầu → provision-api chuyển tiếp thành ticket trên bsdinsight.com.

Workspace chỉ giữ token tính tiền (billing.py); khoá provisioner và access_token của bsdinsight
nằm trên VPS. Lần gửi đầu, provision-api tự đăng ký instance với bsd_open_core:
  POST https://bsdinsight.com/bsd/api/register  (header X-BSD-Provisioner-Key → tự duyệt)
  POST https://bsdinsight.com/bsd/api/ticket
Domain = tên miền email người đăng ký workspace (đã qua OTP), để người dùng @congty.com xem
ticket trên cổng /my/tickets. Email miễn phí (gmail…) bị bsdinsight từ chối → dùng instance
chung của Sapiones (domain sapiones.com); BSD trả lời qua email người gửi.
"""
import json
import os
import urllib.error
import urllib.request

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import billing

BSD_API = os.environ.get('BSD_OPEN_CORE_URL', 'https://bsdinsight.com')
PROVISIONER_KEY = os.environ.get('BSD_PROVISIONER_KEY', '')
SHARED_TENANT = '_sapiones_chung'
SHARED_DOMAIN = os.environ.get('SUPPORT_SHARED_DOMAIN', 'sapiones.com')
SHARED_EMAIL = os.environ.get('SUPPORT_SHARED_EMAIL', 'noreply@sapiones.com')
UA = 'Sapiones-Provision/1.0 (+https://sapiones.com)'
PRIORITIES = {'low', 'medium', 'high', 'urgent'}

router = APIRouter()


def _post(path, body, headers=None):
    req = urllib.request.Request(BSD_API.rstrip('/') + path, data=json.dumps(body).encode(), method='POST',
                                 headers={'Content-Type': 'application/json', 'User-Agent': UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read().decode() or '{}')
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or '{}')
        except ValueError:
            return e.code, {}


def _ensure_columns(con):
    cols = {r[1] for r in con.execute('PRAGMA table_info(tenants)')}
    for c in ('oc_uuid', 'oc_token', 'oc_domain'):
        if c not in cols:
            con.execute('ALTER TABLE tenants ADD COLUMN %s TEXT' % c)


def _domain_of(email):
    return (email or '').split('@')[-1].strip().lower() if '@' in (email or '') else ''


def _register(con, tenant, email, company):
    """Đăng ký instance với bsd_open_core. Trả (uuid, token, domain) hoặc (None, lỗi, None)."""
    domain = _domain_of(email)
    uuid = 'sapiones-saas-%s' % tenant
    body = {'instance_uuid': uuid, 'product': 'sapiones', 'version': 'saas', 'domain': domain,
            'admin_email': email, 'company_name': company or domain, 'environment': 'production'}
    headers = {'X-BSD-Provisioner-Key': PROVISIONER_KEY} if PROVISIONER_KEY else {}
    code, data = _post('/bsd/api/register', body, headers)
    if code != 200 or not data.get('access_token'):
        return None, 'register %s: %s' % (code, data.get('error') or data), None
    con.execute('UPDATE tenants SET oc_uuid=?, oc_token=?, oc_domain=? WHERE tenant=?',
                (uuid, data['access_token'], domain, tenant))
    print('SUPPORT_REGISTER tenant=%s domain=%s auto_approved=%s' % (
        tenant, domain, data.get('auto_approved')), flush=True)
    return uuid, data['access_token'], domain


def _instance_for(con, row):
    """Instance riêng theo domain công ty; email miễn phí → instance chung của Sapiones."""
    if row['oc_token']:
        return row['oc_uuid'], row['oc_token'], row['oc_domain']
    uuid, tok, dom = _register(con, row['tenant'], row['email'], row['company'])
    if uuid:
        return uuid, tok, dom
    shared = con.execute('SELECT * FROM tenants WHERE tenant=?', (SHARED_TENANT,)).fetchone()
    if not shared:
        con.execute('INSERT INTO tenants(tenant, token_hash, email, company, created_at) VALUES (?,?,?,?,datetime())',
                    (SHARED_TENANT, '-', SHARED_EMAIL, 'Sapiones (khách dùng email cá nhân)'))
        shared = con.execute('SELECT * FROM tenants WHERE tenant=?', (SHARED_TENANT,)).fetchone()
    if shared['oc_token']:
        res = shared['oc_uuid'], shared['oc_token'], shared['oc_domain']
    else:
        res = _register(con, SHARED_TENANT, SHARED_EMAIL, shared['company'])
    if res[0]:   # nhớ để lần sau không thử đăng ký domain miễn phí nữa
        con.execute('UPDATE tenants SET oc_uuid=?, oc_token=?, oc_domain=? WHERE tenant=?', (*res, row['tenant']))
    return res


@router.post('/v1/support/ticket')
async def support_ticket(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({'ok': False, 'error': 'bad_json'}, status_code=400)
    with billing._lock, billing.db() as con:
        _ensure_columns(con)
        row = billing._auth(con, str(body.get('tenant') or ''), str(body.get('token') or ''))
        if not row:
            return JSONResponse({'ok': False, 'error': 'unauthorized'}, status_code=403)
        uuid, tok, domain = _instance_for(con, row)
    if not uuid:
        print('SUPPORT_REGISTER_FAILED tenant=%s %s' % (row['tenant'], tok), flush=True)
        return JSONResponse({'ok': False, 'error': 'support_unavailable'}, status_code=502)
    priority = body.get('priority') if body.get('priority') in PRIORITIES else 'medium'
    ticket = {'instance_uuid': uuid, 'access_token': tok,
              'subject': str(body.get('subject') or '')[:250],
              'description': str(body.get('description') or ''),
              'requester_email': str(body.get('requester_email') or ''),
              'requester_name': str(body.get('requester_name') or ''),
              'priority': priority, 'attachments': body.get('attachments') or [],
              'context': {'workspace': '%s.%s' % (row['tenant'], 'sapiones.com'),
                          **(body.get('context') or {})}}
    code, data = _post('/bsd/api/ticket', ticket)
    if code == 403:   # token bị thu hồi / instance xoá → đăng ký lại một lần
        with billing._lock, billing.db() as con:
            con.execute('UPDATE tenants SET oc_token=NULL WHERE tenant IN (?,?) AND oc_uuid=?',
                        (row['tenant'], SHARED_TENANT, uuid))
            r2 = con.execute('SELECT * FROM tenants WHERE tenant=?', (row['tenant'],)).fetchone()
            uuid, tok, domain = _instance_for(con, r2)
        if uuid:
            ticket.update(instance_uuid=uuid, access_token=tok)
            code, data = _post('/bsd/api/ticket', ticket)
    if code != 200 or not data.get('ok'):
        print('SUPPORT_TICKET_FAILED tenant=%s code=%s %s' % (row['tenant'], code, data.get('error')), flush=True)
        status = 400 if code == 400 else 502
        return JSONResponse({'ok': False, 'error': data.get('error') or 'ticket_failed'}, status_code=status)
    # Người gửi xem được trên cổng chỉ khi email cùng domain công ty đã đăng ký.
    same_domain = _domain_of(ticket['requester_email']) == domain and domain != SHARED_DOMAIN
    print('SUPPORT_TICKET tenant=%s number=%s' % (row['tenant'], data.get('ticket_number')), flush=True)
    return {'ok': True, 'ticket_number': data.get('ticket_number'),
            'portal_url': data.get('portal_url') if same_domain else None}
