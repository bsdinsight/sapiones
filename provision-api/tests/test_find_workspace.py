"""Chạy: cd provision-api && python3 -m unittest tests.test_find_workspace. Không gửi thư thật."""
import contextlib
import io
import threading
import unittest

from tests import test_tenant_mail  # noqa: F401  — đặt BILLING_DB tạm và sys.path
from fastapi.testclient import TestClient

import app
import billing
import find_workspace as fw
import gioi_han


class TestFind(unittest.TestCase):
    def setUp(self):
        fw._LIMIT.data.clear()
        self.mail = []
        app._deliver = self.mail.append
        fw.workspace_exists = lambda n: n != 'daxoa'
        gioi_han.TRUSTED = [gioi_han.ipaddress.ip_network('172.18.0.5/32')]
        self.c = TestClient(app.app, client=('172.18.0.5', 5000))
        for ws, e in (('hai-a', 'Chu@Example.com'), ('hai-b', 'chu@example.com'), ('daxoa', 'chu@example.com'),
                      ('khac', 'khac@example.com'), ('may', 'demo@example.com')):
            billing.register_tenant(ws, 'tok-' + ws, e, ws)

    def find(self, email, ip='198.51.100.1'):
        r = self.c.post('/v1/workspace/find', json={'email': email}, headers={'cf-connecting-ip': ip})
        for t in threading.enumerate():
            if t.name.endswith('(_work)'):
                t.join(5)
        return r

    def test_gui_dung_danh_sach(self):
        self.assertEqual(self.find(' CHU@example.com ').status_code, 200)
        self.assertEqual(len(self.mail), 1)
        text = self.mail[0].get_content()
        self.assertEqual(self.mail[0]['To'], 'chu@example.com')
        self.assertIn('https://hai-a.', text)
        self.assertIn('https://hai-b.', text)
        self.assertNotIn('daxoa', text)
        self.assertNotIn('khac', text)

    def test_tra_loi_giong_nhau(self):
        a, b, d = self.find('chu@example.com'), self.find('la@example.com'), self.find('demo@example.com')
        self.assertEqual((a.status_code, a.content), (b.status_code, b.content))
        self.assertEqual(a.content, d.content)
        self.assertEqual(len(self.mail), 1)

    def test_gioi_han_nhu_nhau(self):
        for e in ('chu@example.com', 'la@example.com'):
            self.assertEqual([self.find(e, ip='198.51.100.%d' % len(e)).status_code for _i in range(4)], [200] * 3 + [429])
        self.assertEqual([self.find('x%d@example.com' % i, ip='203.0.113.9').status_code for i in range(21)], [200] * 20 + [429])

    def test_bi_tu_choi_thi_khong_luu(self):
        for i in range(fw.PER_ALL):
            fw._LIMIT.ok(('all', fw.PER_ALL, 3600))
        for i in range(30):
            self.assertEqual(self.find('m%d@example.com' % i, ip='100.64.0.%d' % i).status_code, 429)
        self.assertEqual(list(fw._LIMIT.data), ['all'])
        # Trang này hết lượt không ảnh hưởng đăng ký
        r = self.c.post('/v1/register/start', json={'email': 'moi@example.com', 'company': 'Cong ty QA rieng'})
        self.assertNotEqual(r.status_code, 429)

    def test_log_khong_co_email(self):
        def hong(_m):
            raise RuntimeError('chu@example.com')
        app._deliver = hong
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.find('chu@example.com').status_code, 200)
        self.assertIn('FIND_WORKSPACE_FAILED', out.getvalue())
        self.assertNotIn('chu@', out.getvalue())

    def test_email_sai_va_khai_lien_he(self):
        for e in ('', 'abc', 'a@x.vn,b@x.vn', 'a@x.vn\nBcc: b@x.vn'):
            self.assertEqual(self.find(e).status_code, 400, e)
        with contextlib.redirect_stdout(io.StringIO()):
            fw.add_contact('khachcu', 'Cu@Example.com')
        self.find('cu@example.com')
        self.assertIn('https://khachcu.', self.mail[-1].get_content())


if __name__ == '__main__':
    unittest.main()
