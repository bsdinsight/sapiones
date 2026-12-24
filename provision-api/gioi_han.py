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
_found = {'ips': frozenset(), 'at': None, 'ok': None}


def _docker_ips():
    try:
        out = subprocess.run(
            ['docker', 'inspect', '-f', '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}', CONTAINER],
            capture_output=True, timeout=5, check=True).stdout.decode().split()
        return frozenset(ipaddress.ip_address(x) for x in out)
    except Exception:
        return frozenset()


def _proxies():
    """Địa chỉ cloudflared, hỏi lại Docker định kỳ vì container khởi động lại có thể đổi địa chỉ. Một yêu cầu đi hỏi, các
    yêu cầu khác dùng kết quả đang có, không phải chờ."""
    with _lock:
        now = time.monotonic()
        due = _found['at'] is None or now - _found['at'] >= _REFRESH
        if due:
            _found['at'] = now
    if due:
        ips = _docker_ips()
        with _lock:
            changed = _found['ok'] is not bool(ips)
            _found.update(ips=ips, ok=bool(ips))
        if changed and ips:
            print('TRUSTED_PROXY_OK', flush=True)
        elif changed:
            print('TRUSTED_PROXY_NONE: không tìm được cloudflared, tạm bỏ giới hạn theo IP. '
                  'Đặt CLOUDFLARED_CONTAINER hoặc TRUSTED_PROXIES trong .env', flush=True)
    return _found['ips']


def _ip(text):
    try:
        ip = ipaddress.ip_address((text or '').strip())
    except ValueError:
        return None
    return getattr(ip, 'ipv4_mapped', None) or ip


def client_ip(request):
    """IP người gọi; None khi không xác định được (không gộp mọi khách vào IP của cloudflared)."""
    ip = _ip(request.client.host if request.client else '')
    if ip is None:
        return None
    if TRUSTED:
        trusted = any(ip in n for n in TRUSTED)
    elif ip.is_private:
        ips = _proxies()
        if not ips:
            return None
        trusted = ip in ips
    else:
        trusted = False
    if trusted:
        ip = _ip(request.headers.get('cf-connecting-ip'))
        if ip is None:
            return None
    return str(ipaddress.ip_network((ip, 64), strict=False)) if ip.version == 6 else str(ip)


def ip_rule(request, prefix, limit, window):
    """Giới hạn theo IP cho GioiHan.ok(*...); rỗng khi không xác định được IP, các giới hạn khác vẫn áp dụng."""
    ip = client_ip(request)
    return [('%s:%s' % (prefix, ip), limit, window)] if ip else []


class GioiHan:
    MAX_KEYS = 5000

    def __init__(self):
        self.data = {}
        self.lock = threading.Lock()

    def ok(self, *rules):
        return self.hit(*rules) is None

    def hit(self, *rules, luot=None):
        """rules: (khoá, số lần, giây), kiểm lần lượt. Trả khoá đầu tiên đã hết lượt (không ghi gì), None khi còn lượt."""
        now = time.time()
        with self.lock:
            fresh = []
            for key, limit, window in rules:
                arr = [t for t, w in self.data.get(key, ()) if now - t < window]
                if len(arr) >= limit:
                    return key
                fresh.append((key, [(t, window) for t in arr] + [(now, window)]))
            if len(self.data) > self.MAX_KEYS:
                for k in [k for k, v in self.data.items() if now - v[-1][0] >= v[-1][1]]:
                    del self.data[k]
            self.data.update(fresh)
            for key, limit, window in rules if luot is not None else ():
                luot.append((key, (now, window)))
            return None

    def tra(self, luot):
        """Trả lại các lượt mà hit(..., luot=[]) vừa ghi, đúng từng lượt một."""
        with self.lock:
            for key, dau in luot:
                arr = self.data.get(key, [])
                if dau in arr:
                    arr.remove(dau)
                if not arr:
                    self.data.pop(key, None)
