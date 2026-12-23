"""Chạy: cd provision-api && python3 -m unittest tests.test_reset  (cần fastapi, httpx). Không gửi thư thật."""
import contextlib
import io
import os
import sys
import tempfile
import unittest

os.environ['BILLING_DB'] = os.path.join(tempfile.mkdtemp(), 'b.db')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi.testclient import TestClient  # noqa: E402

import app  # noqa: E402
import billing  # noqa: E402
import reset  # noqa: E402


class TestReset(unittest.TestCase):
    def setUp(self):
        reset._RATE.clear()
        self.mail = []
        app._deliver = self.mail.append
        self.c = TestClient(app.app)
        billing.register_tenant('congtya', 'tok-a', 'a@example.com', 'A')
        billing.register_tenant('may', 'tok-may', 'm@example.com', 'May')

    def send(self, **kw):
        return self.c.post('/v1/reset/send', json={'tenant': 'congtya', 'token': 'tok-a', 'email': 'nv@example.com',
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

    def test_token_gui_thu_rieng(self):
        with billing.db() as con:
            con.execute(reset.SCHEMA)
            con.execute('INSERT OR REPLACE INTO reset_tokens VALUES (?,?,?)', ('congtyb', billing._h('tok-b'), 'x'))
        self.assertEqual(self.send(tenant='congtyb', token='tok-b').status_code, 200)
        r = self.c.post('/v1/billing/sync', json={'tenant': 'congtyb', 'token': 'tok-b'})
        self.assertNotEqual(r.status_code, 200)      # token gửi thư không dùng được cho tính tiền

    def test_gioi_han(self):
        self.assertEqual([self.send().status_code for _i in range(6)], [200] * 5 + [429])
        reset._RATE.clear()
        codes = [self.send(email='n%d@example.com' % i).status_code for i in range(61)]
        self.assertEqual((codes[59], codes[60]), (200, 429))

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
