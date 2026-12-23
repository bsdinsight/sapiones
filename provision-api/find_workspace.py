# -*- coding: utf-8 -*-
"""Quên địa chỉ công ty: gửi về email đã đăng ký danh sách địa chỉ workspace của email đó.

  POST /v1/workspace/find {email} → luôn {ok, message} giống nhau, dù email có đăng ký hay không.

Chỉ tra email người đăng ký (máy chủ này không có danh sách nhân viên). Thư gửi ở luồng riêng nên thời gian trả lời
không cho biết email có tồn tại. Email đi trong thân request, không ghi vào URL hay log.

  python3 find_workspace.py contact <ws>   khai email liên hệ cho workspace tạo trước khi có đăng ký tự động
                                           (nhập email khi được hỏi, không để trên dòng lệnh)
"""
import re
import sys
import threading

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import billing
import tenant_mail
from gioi_han import GioiHan, ip_rule

router = APIRouter()
PER_EMAIL, PER_IP, PER_ALL = 3, 20, 500       # mỗi giờ
MAX_LIST = 20
SCHEMA = 'CREATE TABLE IF NOT EXISTS tenant_contacts (tenant TEXT NOT NULL, email TEXT NOT NULL, PRIMARY KEY (tenant, email));'
MESSAGE = ('Nếu email này đã đăng ký Sapiones, địa chỉ công ty đã được gửi tới hộp thư đó. '
           'Nếu bạn là nhân viên, hãy hỏi quản trị viên của công ty.')

_LIMIT = GioiHan()        # riêng của trang này, không chung với đăng ký hay quên mật khẩu
workspace_exists = None   # app.py gán


def _err(code, error, message):
    return JSONResponse(status_code=code, content={'ok': False, 'error': error, 'message': message})


def workspaces_of(email):
    with billing._lock, billing.db() as con:
        con.execute(SCHEMA)
        rows = con.execute('SELECT tenant FROM tenants WHERE lower(trim(email))=? UNION '
                           'SELECT tenant FROM tenant_contacts WHERE email=? ORDER BY 1', (email, email)).fetchall()
    return [r[0] for r in rows if r[0] not in tenant_mail.BLOCKED]


def compose(names):
    lines = '\n'.join('  https://%s.%s' % (n, tenant_mail.base_domain) for n in names)
    return 'Sapiones — Địa chỉ công ty của bạn', (
        "Xin chào,\n\nEmail này đã đăng ký Sapiones cho địa chỉ sau:\n\n%s\n\n"
        "Mở địa chỉ để đăng nhập. Nếu quên mật khẩu, bấm \"Quên mật khẩu?\" ở trang đăng nhập.\n\n"
        "Nếu bạn không yêu cầu, hãy bỏ qua email này.\n\n— Sapiones" % lines)


def _work(email):
    try:
        names = [n for n in workspaces_of(email) if workspace_exists(n)][:MAX_LIST]
        if names:
            tenant_mail.send_mail(email, *compose(names))
    except Exception as e:
        print('FIND_WORKSPACE_FAILED %s' % type(e).__name__, flush=True)


class FindIn(BaseModel):
    email: str


@router.post('/v1/workspace/find')
def find(body: FindIn, request: Request):
    email = body.email.strip().lower()
    if len(email) > 254 or not tenant_mail.EMAIL_RE.match(email):
        return _err(400, 'email_invalid', 'Email không hợp lệ.')
    if not _LIMIT.ok(('all', PER_ALL, 3600), *ip_rule(request, 'ip', PER_IP, 3600), ('e:' + email, PER_EMAIL, 3600)):
        return _err(429, 'rate_limited', 'Bạn thử quá nhiều lần, vui lòng đợi một giờ.')
    threading.Thread(target=_work, args=(email,), name='find_workspace', daemon=True).start()
    return {'ok': True, 'message': MESSAGE}


def add_contact(tenant, email):
    email = email.strip().lower()
    if not tenant_mail.WS_RE.match(tenant) or not re.fullmatch(tenant_mail.EMAIL_RE, email):
        sys.exit('Tên workspace hoặc email không hợp lệ.')
    with billing._lock, billing.db() as con:
        con.execute(SCHEMA)
        con.execute('INSERT OR IGNORE INTO tenant_contacts VALUES (?,?)', (tenant, email))
    print('Đã khai email liên hệ cho %s.' % tenant)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'contact':
        add_contact(sys.argv[2], input('Email liên hệ: '))
    else:
        sys.exit(__doc__)
