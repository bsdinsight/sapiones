#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Công cụ của BSD quản lý tiền workspace SaaS (chạy trên VPS, cùng thư mục provision-api).

  python3 billing_admin.py list                         # workspace, đang dùng, kỳ, bản kê mở
  python3 billing_admin.py term <ws> <quản trị> <app>   # lập bản kê kỳ mới (kỳ đầu 6 tháng, sau 12 trả 10)
      <quản trị> <app> = số MUA THÊM ngoài phần miễn phí (1 quản trị + 10 app luôn được miễn).
      Vd workspace dùng 3 quản trị + 25 app → term <ws> 2 15.
  python3 billing_admin.py extra <ws>                   # lập bản kê dùng vượt + AI chưa tính (nếu có)
  python3 billing_admin.py paid <mã bản kê>             # xác nhận đã nhận chuyển khoản
  python3 billing_admin.py void <mã bản kê>             # huỷ bản kê lập nhầm
  python3 billing_admin.py show <mã bản kê>             # xem dòng + đường dẫn gửi khách
  python3 billing_admin.py enroll <ws>                  # cấp token cho workspace tạo trước khi có tính tiền

Workspace tự đồng bộ 6 giờ/lần; muốn thấy ngay thì vào Cài đặt › Gói dịch vụ Sapiones › Đồng bộ ngay.
"""
import datetime as dt
import json
import os
import subprocess
import sys

import billing

REPO_DIR = os.environ.get('SAPIONES_REPO', '/root/sapiones')


def cmd_list(con):
    today = billing.today()
    for t in con.execute('SELECT * FROM tenants ORDER BY tenant'):
        p = billing.period_on(con, t['tenant'], today)
        st = con.execute('SELECT ref, amount, due FROM statements WHERE tenant=? AND paid_at IS NULL AND void=0',
                         (t['tenant'],)).fetchall()
        _, unbilled, _ = billing.unbilled_lines(con, t['tenant'])
        print('%-24s dùng %2d QT/%3d app | kỳ %s | chưa tính %s | mở: %s | sync %s' % (
            t['tenant'], t['admin_now'], t['mobile_now'],
            ('%s→%s %dQT/%dapp' % (p['start'], p['end'], p['admin'], p['mobile'])) if p else 'miễn phí',
            billing.vnd(unbilled), ', '.join('%s %s hạn %s' % (s['ref'], billing.vnd(s['amount']), s['due'])
                                             for s in st) or '—', (t['last_sync'] or '—')[:16]))


def show(con, ref):
    st = con.execute('SELECT * FROM statements WHERE ref=?', (ref,)).fetchone()
    if not st:
        sys.exit('Không có bản kê %s' % ref)
    print('%s  %s  %s  lập %s  hạn %s  %s' % (st['ref'], st['tenant'], st['kind'], st['issued'], st['due'],
                                             'ĐÃ TRẢ ' + st['paid_at'][:10] if st['paid_at'] else
                                             ('HUỶ' if st['void'] else 'CHƯA TRẢ')))
    for l in json.loads(st['lines']):
        print('  %-90s %15s' % (l['text'], billing.vnd(l['amount'])))
    print('  %-90s %15s' % ('TỔNG', billing.vnd(st['amount'])))
    print('Gửi khách:', '%s/v1/billing/statement/%s?k=%s' % (billing.PUBLIC_BASE, st['ref'], st['view_key']))


def enroll(con, tenant):
    token = billing.new_token()
    sql = ("INSERT INTO ir_config_parameter(key, value, create_date, write_date) VALUES "
           "('sapiones_license.mode','saas',now(),now()),('sapiones_license.tenant_token','%s',now(),now()) "
           "ON CONFLICT (key) DO UPDATE SET value=excluded.value, write_date=now();" % token)
    subprocess.run(['docker', 'compose', '-f', 'docker-compose.vps.yml', 'exec', '-T', 'db', 'bash', '-lc',
                    'psql -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-odoo}" -d "%s" -qc "$SQL"' % tenant],
                   cwd=REPO_DIR, check=True, env={**os.environ, 'SQL': sql})
    billing.register_tenant(tenant, token)
    print('Đã cấp token cho %s (chế độ saas).' % tenant)


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    c, args = sys.argv[1], sys.argv[2:]
    with billing._lock, billing.db() as con:
        if c == 'list':
            cmd_list(con)
        elif c == 'term' and len(args) == 3:
            if not con.execute('SELECT 1 FROM tenants WHERE tenant=?', (args[0],)).fetchone():
                sys.exit('Workspace %s chưa đăng ký tính tiền (chạy enroll trước).' % args[0])
            ref = billing.create_term(con, args[0], int(args[1]), int(args[2]))
            show(con, ref)
        elif c == 'extra' and len(args) == 1:
            lines, amount, upd = billing.unbilled_lines(con, args[0])
            if not amount:
                sys.exit('Không có dùng vượt / AI chưa tính.')
            show(con, billing.create_statement(con, args[0], 'extra', lines, extra_upd=upd))
        elif c == 'paid' and len(args) == 1:
            n = con.execute('UPDATE statements SET paid_at=? WHERE ref=? AND paid_at IS NULL AND void=0',
                            (dt.datetime.now().isoformat(), args[0])).rowcount
            print('Đã ghi nhận thanh toán %s.' % args[0] if n else 'Không đổi (không có / đã trả / đã huỷ).')
        elif c == 'void' and len(args) == 1:
            print('Đã huỷ %s.' % args[0] if billing.void_statement(con, args[0])
                  else 'Không huỷ được (không có / đã trả / đã huỷ).')
        elif c == 'show' and len(args) == 1:
            show(con, args[0])
        elif c == 'enroll' and len(args) == 1:
            enroll(con, args[0])
        else:
            sys.exit(__doc__)


if __name__ == '__main__':
    main()
