"""Log không chứa địa chỉ email khi gửi thư hoặc tạo workspace hỏng."""
import contextlib
import io
import json
import smtplib
import subprocess
import unittest
import urllib.error
from unittest.mock import patch

from tests import test_tenant_mail  # noqa: F401  — đặt BILLING_DB tạm và sys.path

import app
from log_an_toan import buoc_loi, ma_loi

A = 'nguoi.nhan+1@cong-ty.example.com'


class TestLog(unittest.TestCase):
    def test_m365_tu_choi(self):
        body = json.dumps({'error': {'code': 'ErrorInvalidRecipients', 'message': 'Bad recipient ' + A}}).encode()

        def graph(_m):
            raise urllib.error.HTTPError('https://graph/' + A, 400, 'Bad ' + A, {}, io.BytesIO(body))

        def smtp(_m):
            raise smtplib.SMTPRecipientsRefused({A: (550, b'no ' + A.encode())})
        out = io.StringIO()
        with patch.multiple(app, MS_TENANT_ID='x', MS_CLIENT_ID='x', MS_CLIENT_SECRET='x', MS_SENDER='x',
                            _send_graph=graph, _send_smtp=smtp, _deliver=test_tenant_mail.DELIVER), \
                patch.object(app, '_tenant_db_exists', lambda n: False), contextlib.redirect_stdout(out):
            from fastapi.testclient import TestClient
            r = TestClient(app.app).post('/v1/register/start', json={'email': A, 'company': 'Cong ty QA log'})
        self.assertEqual(r.status_code, 502)
        self.assertIn('MAIL_M365_FAILED (dự phòng SMTP): HTTPError 400 ErrorInvalidRecipients', out.getvalue())
        self.assertIn('MAIL_FAILED: SMTPRecipientsRefused 550', out.getvalue())
        self.assertNotIn('@', out.getvalue())

    def test_ham(self):
        self.assertEqual(ma_loi(subprocess.TimeoutExpired(['provision.sh', A], 240)), 'TimeoutExpired')
        self.assertEqual(ma_loi(urllib.error.HTTPError('u', 502, 'm', {}, io.BytesIO(b'<html>'))), 'HTTPError 502')

    def test_tao_workspace_hong(self):
        kh = {'email': A, 'company': 'Công ty Bí Mật', 'name': 'Người Liên Hệ', 'phone': '0905123456', 'province': ''}
        ra = ('==> [1/2] Clone\n==> [2/2] Hậu xử lý\nPROVISION TENANT: %(company)s | email: %(email)s\n'
              '  ✓ Công ty → %(company)s\n  (lỗi set login: %(name)s %(phone)s )\n' % kh).encode()
        loi = ('Traceback\npsycopg2.errors.UniqueViolation: Key (login)=(%(email)s) %(phone)s %(name)s\n' % kh).encode()

        def chay(cmd, **kw):
            raise (subprocess.TimeoutExpired(cmd, 240, ra, loi) if self.qua_gio
                   else subprocess.CalledProcessError(1, cmd, ra, loi))
        from fastapi.testclient import TestClient
        for self.qua_gio, dau in ((False, 'rc=1'), (True, 'rc=TimeoutExpired')):
            app._REQ['rid'] = dict(kh, code='123456', exp=9e12, tries=0, subdomain='qa-log')
            out = io.StringIO()
            with patch.object(app.subprocess, 'run', chay), contextlib.redirect_stdout(out):
                r = TestClient(app.app).post('/v1/register/verify', json={'request_id': 'rid', 'code': '123456'})
            self.assertEqual(r.status_code, 500)
            self.assertIn('ws=qa-log %s step=dat_chu error=psycopg2.errors.UniqueViolation' % dau, out.getvalue())
            for v in (A, 'Bí Mật', 'Liên Hệ', '0905123456'):
                self.assertNotIn(v, out.getvalue())
        self.assertIn('error=-', buoc_loi(subprocess.CalledProcessError(1, 'x', b'', b'BiMatError: x'), ['BiMat']))


if __name__ == '__main__':
    unittest.main()
