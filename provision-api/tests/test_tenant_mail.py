"""Chạy: cd provision-api && python3 -m unittest tests.test_tenant_mail  (cần fastapi, httpx). Không gửi thư thật."""
import contextlib
import io
import os
import sys
import tempfile
import threading
import unittest

os.environ['BILLING_DB'] = os.path.join(tempfile.mkdtemp(), 'b.db')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi.testclient import TestClient  # noqa: E402

import base64  # noqa: E402
import json  # noqa: E402
import time  # noqa: E402

import app  # noqa: E402
import billing  # noqa: E402
import tenant_mail as tm  # noqa: E402

DELIVER = app._deliver     # hàm thật, trước khi test thay


def link(loai='signup', values=None, het=3600, dau=b'\x01', text=None):
    """Như tools.hash_sign của Odoo 19."""
    text = text or json.dumps([7, [9], 'None', loai] if values is None else values)
    raw = dau + int(time.time() + het).to_bytes(8, 'little') + b'\x05' * 32 + text.encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


class TestTenantMail(unittest.TestCase):
    def setUp(self):
        self.xoa_dem()
        self.mail = []
        app._deliver = self.mail.append
        self.c = TestClient(app.app)
        billing.register_tenant('congtya', 'tok-a', 'a@example.com', 'A')
        billing.register_tenant('may', 'tok-may', 'm@example.com', 'May')

    def xoa_dem(self):
        tm._LIMIT.data.clear()
        tm._WAIT.clear()
        with billing.db() as con:
            con.executescript(tm.SCHEMA)
            con.execute('DELETE FROM mail_sent')

    def da_gui(self, tenant, kind):
        with billing.db() as con:
            return con.execute('SELECT count(*) FROM mail_sent WHERE tenant=? AND kind=?', (tenant, kind)).fetchone()[0]

    def send(self, **kw):
        return self.c.post('/v1/mail/send', json={'kind': 'reset', 'tenant': 'congtya', 'token': 'tok-a', 'email': 'nv@example.com',
                                                   'code': '012345', **kw})

    def test_gui(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.send().status_code, 200)
        m = self.mail[0]
        self.assertEqual(m['To'], 'nv@example.com')
        self.assertNotIn('012345', m['Subject'])
        self.assertIn('012345', m.get_content())
        self.assertIn('https://congtya.', m.get_content())
        self.assertNotIn('012345', out.getvalue())

    def test_tu_choi(self):
        for kw, code in (({'token': 'sai'}, 403), ({'token': ''}, 403), ({'tenant': 'khongco'}, 403),
                         ({'tenant': 'may', 'token': 'tok-may'}, 403), ({'tenant': 'may'}, 403),
                         ({'code': '12345'}, 400), ({'code': '１２３４５６'}, 400), ({'code': '12345\n'}, 400),
                         ({'email': 'a@x.vn,b@x.vn'}, 400), ({'email': 'a@x.vn\nBcc: b@x.vn'}, 400)):
            self.assertEqual(self.send(**kw).status_code, code, kw)
        self.assertFalse(self.mail)

    def test_link_va_ma_app(self):
        for kind, loai, path in (('invite', 'signup', '/web/signup?token='), ('relink', 'reset', '/web/reset_password?token=')):
            tok = link(loai)
            self.assertEqual(self.send(kind=kind, code='', link_token=tok).status_code, 200)
            self.assertIn('https://congtya.%s%s%s' % (tm.base_domain, path, tok), self.mail[-1].get_content())
            khac = 'reset' if loai == 'signup' else 'signup'
            for xau in ('', 'http://xau.example.com/aaaaaaaaaaaaaaaa', tok + '\n', tok + ' x', tok + '=', 'A' * 80,
                        link(khac), link(loai, het=-5), link(loai, het=90 * 86400), link(loai, dau=b'\x02'),
                        link(values=[7, [9], 'mua hang tai day', loai]), link(values=['x', [9], 1, loai]),
                        link(values=[7, ['x'], 1, loai]), link(values=[7, [9], 1, loai, 'them']), link(values={'a': 1}),
                        link(text='[7,  [9], 1, "%s"]' % loai), link(values=[True, [9], 1, loai])):
                self.assertEqual(self.send(kind=kind, code='', link_token=xau).status_code, 400, xau)
            self.assertEqual(self.send(kind=kind, link_token=link(values=[7, [9, 10], 1766480000, loai])).status_code, 200)
        self.assertEqual(self.send(kind='app_otp').status_code, 200)
        self.assertIn('012345', self.mail[-1].get_content())
        self.assertNotIn('012345', self.mail[-1]['Subject'])
        self.assertEqual(self.send(kind='tuychon').status_code, 400)

    def nhieu(self, n, **kw):
        return [self.send(email='n%d@example.com' % i, **kw) for i in range(n)]

    def test_dung_thu_50_moi_loai(self):
        for kind in ('reset', 'app_otp'):
            r = self.nhieu(51, kind=kind)
            self.assertEqual([x.status_code for x in r], [200] * 50 + [429], kind)
            self.assertEqual(r[-1].json()['error'], 'tenant_limited')
        self.assertEqual([x.status_code for x in self.nhieu(12, kind='invite', link_token=link())], [200] * 12)
        r = self.nhieu(9, kind='relink', link_token=link('reset'))                  # thư mời + link đặt lại: gộp 20
        self.assertEqual([x.status_code for x in r], [200] * 8 + [429])
        self.assertEqual(r[-1].json()['error'], 'tenant_limited')
        self.assertEqual(self.send(kind='invite', link_token=link()).json()['error'], 'tenant_limited')
        self.assertNotIn('e:reset:congtya:n50@example.com', tm._LIMIT.data)      # bị từ chối: không tạo khoá

    def test_theo_nguoi_dung(self):
        with billing.db() as con:
            con.executescript(tm.SCHEMA)
            con.execute('UPDATE tenants SET admin_now=5, mobile_now=115 WHERE tenant=?', ('congtya',))
        self.assertEqual(tm.policy('congtya')[2], tm.TRIAL_CAPS)             # tự khai số người không nâng được mức dùng thử
        with billing.db() as con:
            con.execute("INSERT INTO periods(tenant,start,end,admin,mobile) VALUES ('congtya','2020-01-01','2999-01-01',5,115)")
        self.assertEqual(tm.policy('congtya')[2], {'reset': 120, 'app_otp': 240, 'invite': 120, 'relink': 120})
        with billing.db() as con:
            con.execute('UPDATE tenants SET mobile_now=99999 WHERE tenant=?', ('congtya',))
        self.assertEqual(tm.policy('congtya')[2], {'reset': 200, 'app_otp': 1000, 'invite': 200, 'relink': 200})
        with billing.db() as con:
            con.execute("DELETE FROM periods WHERE tenant='congtya'")
            con.execute('UPDATE tenants SET admin_now=0, mobile_now=0')

    def test_khoa_va_dat_rieng(self):
        with contextlib.redirect_stdout(io.StringIO()):
            tm.set_policy('congtya', 'locked', 1)
            r = self.send()
            self.assertEqual((r.status_code, r.json()['error']), (403, 'locked'))
            self.assertFalse(tm._LIMIT.data)
            tm.set_policy('congtya', 'locked', 0)
            self.assertEqual(self.send().status_code, 200)
            tm.set_policy('congtya', 'cap', 2)
            self.assertEqual([x.status_code for x in self.nhieu(2)], [200, 429])
            tm.set_policy('congtya', 'cap', 0)
            with self.assertRaises(SystemExit):
                tm.set_policy('khongco', 'locked', 1)
        self.assertEqual(self.send().status_code, 200)

    def test_token_gui_thu_rieng(self):
        with billing.db() as con:
            con.executescript(tm.SCHEMA)
            con.execute('INSERT OR REPLACE INTO mail_tokens VALUES (?,?,?)', ('congtyb', billing._h('tok-b'), 'x'))
        self.assertEqual(self.send(tenant='congtyb', token='tok-b').status_code, 200)
        r = self.c.post('/v1/billing/sync', json={'tenant': 'congtyb', 'token': 'tok-b'})
        self.assertNotEqual(r.status_code, 200)      # token gửi thư không dùng được cho tính tiền

    def test_moi_email(self):
        r = [self.send() for _i in range(20)]
        self.assertEqual([x.status_code for x in r], [200] * 5 + [429] * 15)
        self.assertEqual(r[-1].json()['error'], 'rate_limited')
        self.assertEqual(self.da_gui('congtya', 'reset'), 5)               # bấm nhiều lần không ăn hạn mức công ty

    def test_dung_thu_khong_chan_cong_ty_that(self):
        for i in range(5):
            billing.register_tenant('cty%d' % i, 'tok-%d' % i, 'x@example.com', 'x')
        with billing.db() as con:
            con.execute('INSERT OR REPLACE INTO mail_tokens VALUES (?,?,?)', ('khachthat', billing._h('tok-kt'), 'x'))
        billing.register_tenant('damua', 'tok-dm', 'x@example.com', 'x')
        with billing.db() as con:
            con.execute("INSERT INTO periods(tenant,start,end,admin,mobile) VALUES ('damua','2020-01-01','2999-01-01',1,9)")
        for kind, moi in (('reset', 5), ('app_otp', 10)):
            gui = lambda ws, tok: self.send(tenant=ws, token=tok, kind=kind).status_code
            r = [gui('cty%d' % i, 'tok-%d' % i) for i in range(5) for _j in range(moi)]
            self.assertEqual(r.count(200), tm.TRIAL_EMAIL_ALL, kind)
            for ws, tok in (('khachthat', 'tok-kt'), ('damua', 'tok-dm')):
                self.assertEqual([gui(ws, tok) for _i in range(moi + 1)], [200] * moi + [429], (kind, ws))
            self.assertEqual(gui('congtya', 'tok-a'), 429)                         # nạn nhân cũng đang dùng thử: chung trần
        self.xoa_dem()                                                             # chiều ngược lại
        for _i in range(5):
            self.send(tenant='khachthat', token='tok-kt')
        self.assertFalse([k for k in tm._LIMIT.data if k.startswith('E:')])

    def test_khoi_dong_lai_khong_mat_dem(self):
        self.nhieu(50)
        tm._LIMIT.data.clear()                                                     # như khởi động lại dịch vụ
        self.assertEqual(self.send(email='moi@example.com').json()['error'], 'tenant_limited')
        with billing.db() as con:
            self.assertNotIn('@', str([tuple(x) for x in con.execute('SELECT * FROM mail_sent')]))
            con.execute('UPDATE mail_sent SET at=at-86401')
        self.assertEqual(self.send(email='moi@example.com').status_code, 200)
        self.assertEqual(self.da_gui('congtya', 'reset'), 1)

    def test_gui_dong_thoi_khong_vuot(self):
        kq = []
        ts = [threading.Thread(target=lambda i=i: kq.append(tm.reserve('congtya', 'invite', 'd%d@example.com' % i, True, 10)))
              for i in range(30)]
        [x.start() for x in ts]
        [x.join() for x in ts]
        self.assertEqual((kq.count(None), self.da_gui('congtya', 'invite')), (10, 10))

    def test_loi_gui_khong_lo_ma(self):
        def hong(msg):
            raise RuntimeError(msg.get_content())
        app._deliver = hong
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.send().status_code, 502)
        self.assertNotIn('012345', out.getvalue())

    def test_duong_cu_da_dong(self):
        for p in ('start', 'verify'):
            self.assertEqual(self.c.post('/v1/reset/' + p, json={'tenant_id': 'congtya', 'email': 'a@example.com'}).status_code, 410)
        self.assertFalse(self.mail)


if __name__ == '__main__':
    unittest.main()
