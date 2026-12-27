"""Địa chỉ người gọi và bộ đếm giới hạn."""
import contextlib
import io
import ipaddress
import subprocess
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from tests import test_tenant_mail  # noqa: F401  — đặt sys.path

import gioi_han as g


def req(peer, cf=None):
    return NS(client=NS(host=peer), headers={'cf-connecting-ip': cf} if cf else {})


class TestGioiHan(unittest.TestCase):
    def setUp(self):
        g._found.update(ips=frozenset(), at=None, ok=None)

    def test_chi_tin_cloudflared(self):
        with patch.object(g, 'TRUSTED', [ipaddress.ip_network('172.18.0.5/32')]):
            self.assertEqual(g.client_ip(req('172.18.0.5', '203.0.113.7')), '203.0.113.7')
            self.assertEqual(g.client_ip(req('172.18.0.6', '203.0.113.7')), '172.18.0.6')
            self.assertEqual(g.client_ip(req('8.8.8.8', '203.0.113.7')), '8.8.8.8')
            self.assertIsNone(g.client_ip(req('172.18.0.5', 'linh tinh')))
            self.assertIsNone(g.client_ip(req('172.18.0.5')))
            self.assertEqual(g.client_ip(req('172.18.0.5', '2001:db8:1:2::9')), g.client_ip(req('172.18.0.5', '2001:db8:1:2:a::1')))

    def test_hoi_docker(self):
        goi = []

        def run(cmd, **kw):
            goi.append(cmd)
            return NS(stdout=self.out)
        with patch.object(g, 'TRUSTED', []), patch.object(g.subprocess, 'run', run):
            self.out = b'172.18.0.5 \n'
            self.assertEqual(g.client_ip(req('172.18.0.5', '203.0.113.7')), '203.0.113.7')
            for _i in range(5):
                self.assertEqual(g.client_ip(req('172.18.0.6', '203.0.113.7')), '172.18.0.6')
            self.assertEqual(len(goi), 1)
            self.out = b'172.18.0.6 \n'          # container khởi động lại, đổi địa chỉ
            g._found['at'] -= g._REFRESH
            self.assertEqual(g.client_ip(req('172.18.0.5', '203.0.113.7')), '172.18.0.5')
            self.assertEqual(g.client_ip(req('172.18.0.6', '203.0.113.7')), '203.0.113.7')

    def test_docker_hong(self):
        self.hong = True

        def run(cmd, **kw):
            if self.hong:
                raise subprocess.TimeoutExpired(cmd, 5)
            return NS(stdout=b'172.18.0.5')
        out = io.StringIO()
        with patch.object(g, 'TRUSTED', []), patch.object(g.subprocess, 'run', run), contextlib.redirect_stdout(out):
            for _i in range(4):
                g._found['at'] = None
                self.assertEqual(g.ip_rule(req('172.18.0.5', '203.0.113.7'), 'ip', 20, 60), [])
            self.assertEqual(g.client_ip(req('8.8.8.8', '203.0.113.7')), '8.8.8.8')
            h = g.GioiHan()       # 40 khách khác nhau vẫn vào được, mỗi email vẫn có giới hạn
            self.assertTrue(all(h.ok(*g.ip_rule(req('172.18.0.5'), 'ip', 20, 60), ('e%d' % i, 1, 60)) for i in range(40)))
            self.assertFalse(h.ok(*g.ip_rule(req('172.18.0.5'), 'ip', 20, 60), ('e1', 1, 60)))
            self.hong, g._found['at'] = False, None
            self.assertEqual(g.client_ip(req('172.18.0.5', '203.0.113.7')), '203.0.113.7')
        self.assertEqual((out.getvalue().count('TRUSTED_PROXY_NONE'), out.getvalue().count('TRUSTED_PROXY_OK')), (1, 1))

    def test_khong_cho_docker(self):
        vao, ra = threading.Event(), threading.Event()

        def run(cmd, **kw):
            vao.set()
            ra.wait(10)
            return NS(stdout=b'172.18.0.5')
        with patch.object(g, 'TRUSTED', []), patch.object(g.subprocess, 'run', run), contextlib.redirect_stdout(io.StringIO()):
            t = threading.Thread(target=g.client_ip, args=(req('172.18.0.5', '203.0.113.7'),))
            t.start()
            self.assertTrue(vao.wait(5))
            self.assertIsNone(g.client_ip(req('172.18.0.5', '203.0.113.8')))      # trả lời ngay khi Docker còn treo
            self.assertTrue(t.is_alive())
            ra.set()
            t.join(5)

    def test_bo_dem(self):
        h = g.GioiHan()
        self.assertTrue(h.ok(('ip', 2, 60), ('e1', 1, 60)))
        self.assertFalse(h.ok(('ip', 2, 60), ('e1', 1, 60)))       # e1 hết lượt: ip không bị trừ
        self.assertTrue(h.ok(('ip', 2, 60), ('e2', 1, 60)))
        self.assertFalse(h.ok(('ip', 2, 60), ('e3', 1, 60)))
        self.assertNotIn('e3', h.data)
        h.MAX_KEYS = 1
        with patch.object(g.time, 'time', lambda: 9e12):
            self.assertTrue(h.ok(('moi', 1, 60)))
        self.assertEqual(list(h.data), ['moi'])

    def test_dong_thoi(self):
        h, kq = g.GioiHan(), []
        ts = [threading.Thread(target=lambda: kq.append(h.ok(('k', 5, 60)))) for _i in range(40)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(kq.count(True), 5)


if __name__ == '__main__':
    unittest.main()
