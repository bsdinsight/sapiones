# -*- coding: utf-8 -*-
"""Ghi log mà không lộ địa chỉ email."""
import json
import re

_EMAIL = re.compile(r'[^\s@<>"\'=:,;()\[\]{}]+@[^\s@<>"\'=:,;()\[\]{}]+')


def che_email(text):
    return _EMAIL.sub('[email]', str(text))


def ma_loi(e):
    """Chỉ loại lỗi và mã lỗi, không lấy nội dung lỗi: SMTPRecipientsRefused 550, HTTPError 403 ErrorAccessDenied…"""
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
