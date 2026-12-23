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
from log_an_toan import che_email, ma_loi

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
        self.assertEqual(che_email('login email: %s, (<%s>)' % (A, A)), 'login email: [email], (<[email]>)')
        self.assertEqual(ma_loi(urllib.error.HTTPError('u', 502, 'm', {}, io.BytesIO(b'<html>'))), 'HTTPError 502')


if __name__ == '__main__':
    unittest.main()
