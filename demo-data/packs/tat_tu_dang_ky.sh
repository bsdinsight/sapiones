#!/usr/bin/env bash
# Tắt tự đăng ký tài khoản (/web/signup) cho mẫu + workspace. Link mời và quên mật khẩu vẫn dùng được.
#   tat_tu_dang_ky.sh sapiones_tpl <ws1> <ws2> → CHỈ XEM giá trị hiện tại
#   tat_tu_dang_ky.sh --ghi sapiones_tpl <ws1> <ws2> → đổi sang b2b (chỉ theo lời mời)
#   tat_tu_dang_ky.sh --hoan-tac sapiones_tpl <ws1> <ws2> → trả lại b2c
# Sau khi ghi: khởi động lại Odoo (tham số được nhớ đệm). Kiểm: https://<ws>.sapiones.com/web/signup phải là 404.
set -euo pipefail
MODE=xem
case "${1:-}" in --ghi) MODE=b2b; shift;; --hoan-tac) MODE=b2c; shift;; esac
[ $# -gt 0 ] || { sed -n 2,6p "$0"; exit 1; }
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
DC="${DC:-docker compose -f docker-compose.vps.yml}"
sql() { $DC exec -T db bash -lc "psql -v ON_ERROR_STOP=1 -U \"\${POSTGRES_USER:-odoo}\" -d \"$1\" -tAq" ; }
for ID in "$@"; do
  printf '%s' "$ID" | grep -Eq '^[a-z0-9][a-z0-9_-]{2,30}$' || { echo "✗ tên không hợp lệ: $ID" >&2; exit 1; }
  if [ "$MODE" != xem ]; then
    echo "INSERT INTO ir_config_parameter(key,value,create_date,write_date) VALUES ('auth_signup.invitation_scope','$MODE',now(),now())
          ON CONFLICT (key) DO UPDATE SET value=excluded.value, write_date=now();" | sql "$ID"
  fi
  echo "$ID: $(echo "SELECT coalesce((SELECT value FROM ir_config_parameter WHERE key='auth_signup.invitation_scope'),'(trống = b2b)')
        || ', tài khoản cổng đang bật: ' || (SELECT count(*) FROM res_users WHERE active AND share)" | sql "$ID")"
done
