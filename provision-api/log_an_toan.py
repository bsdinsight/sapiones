# -*- coding: utf-8 -*-
"""Ghi log mà không lộ thông tin khách: chỉ loại lỗi, mã lỗi và bước đang chạy, không ghi nội dung lỗi."""
import json
import re

# Dòng cố định do provision.sh và provision_setup.py in ra → tên bước vừa bắt đầu hoặc vừa xong.
_STEPS = (('==> [1/2]', 'tao_db'), ('==> [2/2]', 'hau_xu_ly'), ('PROVISION TENANT:', 'dat_cong_ty'),
          ('  ✓ Công ty', 'dat_chu'), ('  ✓ Chủ', 'license'), ('  ✓ License', 'goi_dich_vu'),
          ('  ✓ Bản free', 'goi_dich_vu'), ('  ✓ Gói dịch vụ', 'hoan_tat'), ('✅ XONG', 'xong'))
_EXC = re.compile(r'^(?:[A-Za-z_]\w{0,40}\.){0,6}[A-Z][A-Za-z]{0,60}(?:Error|Exception|Violation|Exists)(?=:|\s*$)', re.M)


def ma_loi(e):
    """SMTPRecipientsRefused 550, HTTPError 403 ErrorAccessDenied…"""
    parts = [type(e).__name__]
    code = getattr(e, 'code', None) or getattr(e, 'smtp_code', None)
    refused = getattr(e, 'recipients', None)
    if not code and isinstance(refused, dict) and refused:
        code = next(iter(refused.values()))[0]
    if isinstance(code, int):
        parts.append(str(code))
    if hasattr(e, 'read'):
        try:
            name = json.loads(e.read().decode())['error']['code']
            if re.fullmatch(r'[A-Za-z0-9_.]{1,60}', name):
                parts.append(name)
        except Exception:
            pass
    return ' '.join(parts)


def buoc_loi(e, known=()):
    """Lỗi khi chạy provision.sh → 'rc=1 step=dat_chu error=ValueError'. known: giá trị khách nhập, không được ghi ra."""
    def text(raw):
        return (raw or b'').decode('utf-8', 'replace') if not isinstance(raw, str) else raw
    step = 'chua_bat_dau'
    for line in text(getattr(e, 'stdout', None)).splitlines():
        for mark, name in _STEPS:
            if line.startswith(mark):
                step = name
    names = _EXC.findall(text(getattr(e, 'stderr', None)))
    err = names[-1] if names else '-'
    if any(err.lower() in str(v).lower() or (len(str(v)) > 2 and str(v).lower() in err.lower()) for v in known if v):
        err = '-'
    return 'rc=%s step=%s error=%s' % (getattr(e, 'returncode', type(e).__name__), step, err)
