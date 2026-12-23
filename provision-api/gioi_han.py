# -*- coding: utf-8 -*-
"""Địa chỉ người gọi và giới hạn số lần, dùng chung cho các trang công khai.

- CF-Connecting-IP chỉ được dùng khi kết nối đến từ cloudflared; ngoài ra lấy IP kết nối thật.
  Địa chỉ cloudflared: TRUSTED_PROXIES trong .env (IP hoặc dải, cách nhau dấu phẩy); để trống thì hỏi Docker theo tên
  container CLOUDFLARED_CONTAINER (mặc định sapiones-cloudflared).
- IPv6 tính theo dải /64, vì một thuê bao thường được cấp cả dải.
- Mỗi trang có bộ đếm riêng. Kiểm hết các giới hạn rồi mới đếm: lượt bị từ chối không lưu gì.
"""
import ipaddress
import os
import subprocess
import threading
import time

TRUSTED = [ipaddress.ip_network(x.strip(), strict=False)
           for x in os.environ.get('TRUSTED_PROXIES', '').split(',') if x.strip()]
CONTAINER = os.environ.get('CLOUDFLARED_CONTAINER') or 'sapiones-cloudflared'
_REFRESH = 30          # giây giữa hai lần hỏi Docker
_lock = threading.Lock()
_found = {'ips': frozenset(), 'at': None}


def _docker_ips():
    try:
        out = subprocess.run(
            ['docker', 'inspect', '-f', '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}', CONTAINER],
            capture_output=True, timeout=5, check=True).stdout.decode().split()
        ips = frozenset(ipaddress.ip_address(x) for x in out)
    except Exception as e:
        ips = frozenset()
        print('TRUSTED_PROXY_LOOKUP_FAILED %s' % type(e).__name__, flush=True)
    if not ips:
        print('TRUSTED_PROXY_NONE: khách sẽ bị tính chung một IP, cần đặt TRUSTED_PROXIES trong .env', flush=True)
    return ips


def _trusted(peer):
    if TRUSTED:
        return any(peer in n for n in TRUSTED)
    if not peer.is_private:
        return False
    with _lock:
        now = time.monotonic()
        # Địa chỉ cloudflared đổi khi container khởi động lại, địa chỉ cũ có thể về container khác: hỏi lại định kỳ.
        if _found['at'] is None or now - _found['at'] >= _REFRESH:
            _found.update(ips=_docker_ips(), at=now)
        return peer in _found['ips']


def _ip(text):
    try:
        ip = ipaddress.ip_address((text or '').strip())
    except ValueError:
        return None
    return getattr(ip, 'ipv4_mapped', None) or ip


def client_ip(request):
    peer = _ip(request.client.host if request.client else '')
    if peer is None:
        return '?'
    ip = peer
    if _trusted(peer):
        ip = _ip(request.headers.get('cf-connecting-ip')) or peer
    return str(ipaddress.ip_network((ip, 64), strict=False)) if ip.version == 6 else str(ip)


class GioiHan:
    MAX_KEYS = 5000

    def __init__(self):
        self.data = {}
        self.lock = threading.Lock()

    def ok(self, *rules):
        """rules: (khoá, số lần, giây), kiểm lần lượt. Chỉ ghi khi tất cả còn lượt."""
        now = time.time()
        with self.lock:
            fresh = []
            for key, limit, window in rules:
                arr = [t for t, w in self.data.get(key, ()) if now - t < window]
                if len(arr) >= limit:
                    return False
                fresh.append((key, [(t, window) for t in arr] + [(now, window)]))
            if len(self.data) > self.MAX_KEYS:
                for k in [k for k, v in self.data.items() if now - v[-1][0] >= v[-1][1]]:
                    del self.data[k]
            self.data.update(fresh)
            return True
