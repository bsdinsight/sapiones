#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Công cụ của BSD quản lý tiền workspace SaaS (chạy trên VPS, cùng thư mục provision-api).

  python3 billing_admin.py list                         # workspace, đang dùng, kỳ, bản kê mở
  python3 billing_admin.py term <ws> <quản trị> <app> [3|6|12] [slip=<số>]   # lập bản kê kỳ mới: 3 tháng trả 3, 6 tháng giảm 5% / 12 tháng trả 10; trống = kỳ khách chọn
      <quản trị> <app> = số MUA, tính từ người thứ 1 (miễn phí chỉ khi ≤1 quản trị và tổng ≤10 người, khi đó không cần mua).
      Vd workspace dùng 3 quản trị + 25 app → term <ws> 3 25.
      slip = số người CHỈ nhận phiếu lương, không dùng app/web (giá theo số người). Vd term <ws> 1 300 6 slip=700.
  python3 billing_admin.py slip-price <ws> <đ>|-        # Enterprise: giá riêng mỗi người chỉ nhận phiếu lương; '-' = theo số người
  python3 billing_admin.py extra <ws>                   # lập bản kê dùng vượt + AI chưa tính (nếu có)
  python3 billing_admin.py paid <mã bản kê>             # xác nhận đã nhận chuyển khoản
  python3 billing_admin.py void <mã bản kê>             # huỷ bản kê lập nhầm
  python3 billing_admin.py show <mã bản kê>             # xem dòng + đường dẫn gửi khách
  python3 billing_admin.py enroll <ws>                  # cấp token cho workspace tạo trước khi có tính tiền
  python3 billing_admin.py price list                   # đơn giá đang có (theo ngày hiệu lực)
  python3 billing_admin.py price set <khoá> <đ> [từ YYYY-MM-DD]   # khoá: admin | mobile | ai | project | spend | slip_1..slip_4
  python3 billing_admin.py project <ws> on|off          # gói Dự án (mua thêm)
  python3 billing_admin.py spend <ws> on|off            # gói Chi phí công tác (mua thêm)
  python3 billing_admin.py api <ws> <mỗi khoá> <cả ws>  # giới hạn API lượt/phút; '-' = mặc định, 0 = tắt
  python3 billing_admin.py mst <ws> <mã số thuế>        # ghi MST → quỹ AI theo công ty (gộp quỹ cũ)
  python3 billing_admin.py credit <ws|email|mst|khoá> [số tiền đ] [ghi chú]   # xem / nạp tay credit AI
      (mua qua đường dẫn buy_url thì `paid <mã bản kê>` tự cộng credit)
  python3 billing_admin.py dns <tenant>                 # tạo bản ghi <tenant>.sapiones.com (tenant tạo tay)
  python3 billing_admin.py connects [email|mst|khoá]   # các bản cài đã Kết nối Sapiones
  python3 billing_admin.py revoke <id kết nối>          # thu hồi connect_token (vd máy bị lộ token)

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
            ('%s→%s %dQT/%dapp/%dphiếu' % (p['start'], p['end'], p['admin'], p['mobile'], p['slip'] or 0)) if p else 'miễn phí',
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
    if c == 'dns' and len(args) == 1:
        # Tenant tạo tay bằng provision.sh không có DNS (provision-api tạo sau khi script chạy xong).
        # Đọc .env cạnh script (CF_API_TOKEN/CF_ZONE_ID/CF_TUNNEL_CNAME) như dịch vụ systemd.
        env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
        if os.path.exists(env_file):
            for line in open(env_file, encoding='utf-8'):
                k, sep, v = line.strip().partition('=')
                if sep and k and not k.startswith('#'):
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        import app
        if not app._TENANT_ID_RE.match(args[0]):
            sys.exit('Tên tenant không hợp lệ: %s' % args[0])
        ok = app._create_tenant_dns(args[0])
        sys.exit(0 if ok else 'Không tạo được DNS cho %s (xem dòng DNS_* ở trên).' % args[0])
    with billing._lock, billing.db() as con:
        if c == 'list':
            cmd_list(con)
        elif c == 'term' and len([a for a in args if not a.startswith('slip=')]) in (3, 4):
            slip = sum(int(a[5:]) for a in args if a.startswith('slip='))
            args = [a for a in args if not a.startswith('slip=')]
            if not con.execute('SELECT 1 FROM tenants WHERE tenant=?', (args[0],)).fetchone():
                sys.exit('Workspace %s chưa đăng ký tính tiền (chạy enroll trước).' % args[0])
            ref = billing.create_term(con, args[0], int(args[1]), int(args[2]),
                                     months=int(args[3]) if len(args) == 4 else None, slip=slip)
            if slip > billing.SLIP_ENTERPRISE:
                print('LƯU Ý: trên %d người chỉ nhận phiếu lương là Enterprise; kiểm tra giá riêng (slip-price).'
                      % billing.SLIP_ENTERPRISE)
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
            if n:
                import ai
                if ai.mark_paid(ai.ensure(con), args[0]):
                    st = con.execute('SELECT tenant FROM statements WHERE ref=?', (args[0],)).fetchone()
                    print('Đã cộng credit AI cho %s: còn %s.' % (st[0], billing.vnd(ai.balance(con, st[0]))))
        elif c == 'void' and len(args) == 1:
            print('Đã huỷ %s.' % args[0] if billing.void_statement(con, args[0])
                  else 'Không huỷ được (không có / đã trả / đã huỷ).')
        elif c == 'connects' and len(args) <= 1:
            import connect
            con.executescript(connect.SCHEMA)
            q = (args[0] if args else '').lower()
            for r in con.execute('SELECT * FROM connects WHERE ? = \'\' OR company_key LIKE ? OR email LIKE ? '
                                 'ORDER BY id', (q, '%' + q + '%', '%' + q + '%')):
                print('%4d  %-24s %-28s %-24s %s%s' % (r['id'], r['company_key'], r['email'], r['company'] or '',
                                                     r['created_at'][:10], '  [THU HỒI]' if r['revoked'] else ''))
        elif c == 'revoke' and len(args) == 1:
            import connect
            con.executescript(connect.SCHEMA)
            n = con.execute('UPDATE connects SET revoked=1 WHERE id=? AND revoked=0', (int(args[0]),)).rowcount
            print('Đã thu hồi kết nối %s.' % args[0] if n else 'Không đổi (không có / đã thu hồi).')
        elif c == 'show' and len(args) == 1:
            show(con, args[0])
        elif c == 'enroll' and len(args) == 1:
            enroll(con, args[0])
        elif c == 'price' and args[:1] == ['list']:
            for r in con.execute('SELECT * FROM prices ORDER BY key, valid_from'):
                print('%-8s %15s  từ %s' % (r['key'], billing.vnd(r['value']), r['valid_from']))
        elif c == 'price' and args[:1] == ['set'] and len(args) in (3, 4):
            frm = args[3] if len(args) == 4 else billing.today().isoformat()
            dt.date.fromisoformat(frm)
            con.execute('INSERT OR REPLACE INTO prices(key, value, valid_from) VALUES (?,?,?)',
                        (args[1], int(args[2]), frm))
            print('Giá %s = %s từ %s (bản kê đã lập không đổi).' % (args[1], billing.vnd(int(args[2])), frm))
        elif c in ('project', 'spend') and len(args) == 2 and args[1] in ('on', 'off'):
            n = con.execute('UPDATE tenants SET %s_enabled=? WHERE tenant=?' % c,
                            (int(args[1] == 'on'), args[0])).rowcount
            label = 'Dự án' if c == 'project' else 'Chi phí công tác'
            print(('Gói %s %s: %s. Workspace nhận ở lần đồng bộ tới.' % (label, args[0], args[1])) if n
                  else 'Không có workspace %s.' % args[0])
        elif c == 'slip-price' and len(args) == 2:
            v = None if args[1] == '-' else int(args[1])
            n = con.execute('UPDATE tenants SET slip_price=? WHERE tenant=?', (v, args[0])).rowcount
            print('Giá người chỉ nhận phiếu lương %s: %s (bản kê đã lập không đổi).' % (
                args[0], 'theo số người' if v is None else billing.vnd(v)) if n else 'Không có workspace %s.' % args[0])
        elif c == 'api' and len(args) == 3:
            v = [None if a == '-' else int(a) for a in args[1:]]
            n = con.execute('UPDATE tenants SET api_rate_per_key=?, api_rate_per_workspace=? WHERE tenant=?',
                            (v[0], v[1], args[0])).rowcount
            print('Đã đặt giới hạn API %s.' % args[0] if n else 'Không có workspace %s.' % args[0])
        elif c == 'mst' and len(args) == 2:
            m = billing.norm_mst(args[1])
            if not m:
                sys.exit('MST không hợp lệ (cần ít nhất 10 chữ số).')
            old = billing._tenant_key(con, args[0])
            new = billing.company_key('', m)
            con.execute('UPDATE tenants SET mst=?, company_key=? WHERE tenant=?', (m, new, args[0]))
            # Gộp quỹ AI đã dùng theo email sang MST (lấy số lớn hơn, không cấp thêm lượt).
            used = con.execute('SELECT free_used FROM ai_quota WHERE company_key=?', (old,)).fetchone()
            if used:
                con.execute('INSERT INTO ai_quota(company_key, free_used) VALUES (?,?) ON CONFLICT(company_key) '
                            'DO UPDATE SET free_used=MAX(free_used, excluded.free_used)', (new, used[0]))
            # credit AI và ứng viên đã tính theo khoá cũ đi theo sang MST
            import ai
            ai.ensure(con)
            if old != new:
                con.execute('UPDATE ai_ledger SET company_key=? WHERE company_key=?', (new, old))
                con.execute('UPDATE OR IGNORE ai_cands SET company_key=? WHERE company_key=?', (new, old))
            print('Đã ghi MST %s cho %s.' % (m, args[0]))
        elif c == 'credit' and len(args) >= 1:
            import ai
            ai.ensure(con)
            key = args[0]
            if ':' not in key:   # tên workspace / email / MST → company_key
                t = con.execute('SELECT company_key FROM tenants WHERE tenant=?', (key,)).fetchone()
                key = t[0] if t else billing.company_key(key if '@' in key else '', '' if '@' in key else key)
            if len(args) >= 2:
                ai.topup(con, key, int(args[1]), note=' '.join(args[2:]) or 'nạp tay')
            q = ai.quota(con, key)
            print('%s: credit %s · còn %d/%d ứng viên miễn phí' % (key, billing.vnd(q['credit_balance']),
                                                                 q['free_left'], q['free_total']))
            for r in con.execute('SELECT * FROM ai_ledger WHERE company_key=? ORDER BY id DESC LIMIT 10', (key,)):
                print('   %s  %12s  %-7s %s' % (r['at'][:16], billing.vnd(r['amount']), r['kind'],
                                               r['ref'] or r['note'] or (r['candidate'] or '')[:12]))
        else:
            sys.exit(__doc__)


if __name__ == '__main__':
    main()
