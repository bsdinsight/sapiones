"""Máy chủ thư hỏng: chắc chắn chưa gửi thì trả lại lượt, không rõ thì vẫn tính."""
import contextlib
import io
import smtplib
import socket
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

from tests import test_tenant_mail as goc

import app
import billing
import tenant_mail as tm


def http(code):
    return urllib.error.HTTPError('u', code, 'm', {}, io.BytesIO(b''))


HONG = urllib.error.URLError(socket.gaierror('dns'))
TU_CHOI = smtplib.SMTPRecipientsRefused({'nv@example.com': (550, b'no')})
QUA_GIO = TimeoutError('timed out')


class TestGuiHong(unittest.TestCase):
    setUp, xoa_dem, da_gui, send = (getattr(goc.TestTenantMail, n) for n in ('setUp', 'xoa_dem', 'da_gui', 'send'))

    def hong(self, loi, cham=0):
        self.goi = 0

        def f(_msg):
            self.goi += 1
            time.sleep(cham)
            raise type(loi)(*loi.args) if not isinstance(loi, urllib.error.HTTPError) else http(loi.code)
        app._deliver = f

    def lan(self, n, **kw):
        kq = []
        for _i in range(n):
            tm._WAIT.clear()
            r = self.send(**kw)
            kq.append((r.status_code, r.json().get('error')))
        return kq

    def test_chac_chan_chua_gui(self):
        for loi in (HONG, ConnectionRefusedError(), http(503), TU_CHOI):
            self.xoa_dem()
            self.hong(loi)
            self.assertEqual(self.lan(8), [(502, 'mail_failed')] * 8, loi)
            self.assertEqual((self.da_gui('congtya', 'reset'), dict(tm._LIMIT.data, **{'h:congtya': 0})), (0, {'h:congtya': 0}))
            app._deliver = self.mail.append
            self.assertEqual([c for c, _e in self.lan(6)], [200] * 5 + [429])          # hoàn đúng: vẫn đủ 5 lượt, không hơn

    def test_khong_ro_van_tinh(self):
        for loi in (QUA_GIO, urllib.error.URLError(QUA_GIO), http(504), smtplib.SMTPServerDisconnected('x')):
            self.xoa_dem()
            self.hong(loi)
            self.assertEqual(self.lan(6), [(502, 'mail_failed')] * 5 + [(429, 'rate_limited')], loi)
            self.assertEqual(self.da_gui('congtya', 'reset'), 5)

    def dong_thoi(self, n, **kw):
        kq = []
        ts = [threading.Thread(target=lambda i=i: kq.append(self.send(**{'email': 'd%d@example.com' % i, **kw}).status_code))
              for i in range(n)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        return kq

    def test_dong_thoi(self):
        self.assertEqual(self.send(email='truoc@example.com').status_code, 200)
        self.hong(HONG, 0.1)
        self.assertEqual(set(self.dong_thoi(20)), {502})
        self.assertEqual(self.da_gui('congtya', 'reset'), 1)                            # lượt gửi được trước đó còn nguyên
        self.assertEqual(sum(len(v) for k, v in tm._LIMIT.data.items() if k.startswith('e:')), 1)
        self.xoa_dem()
        self.hong(QUA_GIO, 0.1)
        self.assertEqual(sorted(self.dong_thoi(20, email='nv@example.com')), [429] * 15 + [502] * 5)
        self.assertEqual(self.da_gui('congtya', 'reset'), 5)

    def test_gian_cach(self):
        self.hong(HONG)
        self.assertEqual({self.send(email='g%d@example.com' % i).status_code for i in range(30)}, {502})
        self.assertEqual(self.goi, 1)                                                   # máy chủ hỏng: không gọi dồn dập
        self.xoa_dem()
        self.hong(TU_CHOI)
        for _i in range(5):
            self.send()
        self.assertEqual(self.goi, 1)
        app._deliver = self.mail.append
        self.assertEqual(self.send(email='khac@example.com').status_code, 200)          # thư bị từ chối: email khác vẫn gửi được
        tm._WAIT.update({k: time.time() - 1 for k in tm._WAIT})
        self.assertEqual(self.send().status_code, 200)

    def test_tu_choi_tra_lai_co_han(self):
        self.hong(TU_CHOI)
        for i in range(25):
            self.send(email='t%d@example.com' % i)
        self.assertEqual(self.da_gui('congtya', 'reset'), 5)

    def test_hai_duong_gui(self):
        ca = ((http(400), HONG, 'thu'), (http(401), HONG, 'may_chu'), (http(401), TU_CHOI, 'thu'),
              (QUA_GIO, HONG, ''), (http(401), QUA_GIO, ''), (None, HONG, 'may_chu'))
        for graph, smtp, mong in ca:
            def nem(loi):
                def f(_m):
                    if hasattr(loi, 'chua_gui'):
                        del loi.chua_gui
                    raise loi
                return f
            ms = 'x' if graph else ''
            with patch.multiple(app, MS_TENANT_ID=ms, MS_CLIENT_ID=ms, MS_CLIENT_SECRET=ms, MS_SENDER=ms,
                                _send_graph=nem(graph), _send_smtp=nem(smtp)), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(Exception) as cm:
                    goc.DELIVER({})
            self.assertEqual(tm.chua_gui(cm.exception), mong, (graph, smtp))

    def test_truoc_khi_giao_thu(self):
        def qua_gio(*_a, **_k):
            raise TimeoutError('x')
        with patch.object(app, '_ms_token', qua_gio), self.assertRaises(TimeoutError) as cm:
            app._send_graph({'Reply-To': '', 'Subject': ''})
        self.assertEqual(tm.chua_gui(cm.exception), 'may_chu')
        with patch.object(app.smtplib, 'SMTP', qua_gio), self.assertRaises(TimeoutError) as cm:
            app._send_smtp({'Reply-To': 'x'})
        self.assertEqual(tm.chua_gui(cm.exception), 'may_chu')

    def test_trang_thai(self):
        goi = []

        def san_sang():
            goi.append(1)
            return False
        get = lambda: self.c.get('/v1/mail/status').json()
        self.addCleanup(tm._STATUS.update, ok=True, until=0.0)
        self.hong(HONG)
        with patch.object(app, '_mail_ready', lambda: True):
            tm._STATUS['until'] = 0
            self.send()
            self.assertEqual(get(), {'ok': True})                                       # không đổi theo lượt gửi hỏng
        with patch.object(app, '_mail_ready', san_sang):
            self.assertEqual(get(), {'ok': True})
            tm._STATUS['until'] = 0
            self.assertEqual([get() for _i in range(5)], [{'ok': False}] * 5)
        self.assertEqual(len(goi), 1)


if __name__ == '__main__':
    unittest.main()
