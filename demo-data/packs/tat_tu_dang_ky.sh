#!/usr/bin/env bash
# Tắt tự đăng ký tài khoản (/web/signup) cho mẫu + workspace. Link mời và quên mật khẩu vẫn dùng được.
#   tat_tu_dang_ky.sh sapiones_tpl <ws1> <ws2> → CHỈ XEM giá trị hiện tại
#   tat_tu_dang_ky.sh --ghi sapiones_tpl <ws1> <ws2> → lưu giá trị cũ rồi đổi sang b2b (chỉ theo lời mời)
#   tat_tu_dang_ky.sh --hoan-tac sapiones_tpl <ws1> <ws2> → trả đúng giá trị cũ đã lưu
# Giá trị cũ lưu ở $LUU (mặc định /root/backups/tu-dang-ky), mỗi DB một tệp. DB không có hoặc chưa lưu: báo lỗi, không đổi gì.
# Sau khi ghi: khởi động lại Odoo (tham số được nhớ đệm). Kiểm: https://<ws>.sapiones.com/web/signup phải là 404.
set -euo pipefail
MODE=xem
case "${1:-}" in --ghi) MODE=ghi; shift;; --hoan-tac) MODE=hoan-tac; shift;; esac
[ $# -gt 0 ] || { sed -n 2,7p "$0"; exit 1; }
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
DC="${DC:-docker compose -f docker-compose.vps.yml}"
LUU="${LUU:-/root/backups/tu-dang-ky}"
K="auth_signup.invitation_scope"
sql() { $DC exec -T db bash -lc "psql -v ON_ERROR_STOP=1 -U \"\${POSTGRES_USER:-odoo}\" -d \"$1\" -tAq"; }
hien_tai() { echo "SELECT coalesce((SELECT 'co:' || value FROM ir_config_parameter WHERE key='$K'), 'khong')" | sql "$1"; }
loi() { echo "✗ $1" >&2; exit 1; }

# Kiểm hết trước, có lỗi thì chưa đổi DB nào.
for ID in "$@"; do
  printf '%s' "$ID" | grep -Eq '^[a-z0-9][a-z0-9_-]{2,30}$' || loi "tên không hợp lệ: $ID"
  V=$(hien_tai "$ID") || loi "$ID: không đọc được (DB không tồn tại hoặc không phải workspace)"
  case "$V" in khong|co:b2b|co:b2c) ;; *) loi "$ID: giá trị lạ, xem lại bằng tay";; esac
  if [ "$MODE" = hoan-tac ]; then
    [ -s "$LUU/$ID" ] || loi "$ID: chưa có giá trị cũ ở $LUU/$ID"
    case "$(cat "$LUU/$ID")" in khong|co:b2b|co:b2c) ;; *) loi "$ID: tệp lưu $LUU/$ID không đúng dạng";; esac
  fi
done

for ID in "$@"; do
  if [ "$MODE" = ghi ]; then
    mkdir -p "$LUU"
    [ -s "$LUU/$ID" ] || hien_tai "$ID" > "$LUU/$ID"      # chạy --ghi lần hai không đè giá trị cũ
    MOI=co:b2b
  elif [ "$MODE" = hoan-tac ]; then
    MOI=$(cat "$LUU/$ID")
  fi
  if [ "$MODE" != xem ]; then
    if [ "$MOI" = khong ]; then
      echo "DELETE FROM ir_config_parameter WHERE key='$K';" | sql "$ID"
    else
      echo "INSERT INTO ir_config_parameter(key,value,create_date,write_date) VALUES ('$K','${MOI#co:}',now(),now())
            ON CONFLICT (key) DO UPDATE SET value=excluded.value, write_date=now();" | sql "$ID"
    fi
    [ "$(hien_tai "$ID")" = "$MOI" ] || loi "$ID: đã chạy nhưng giá trị chưa đúng"
    [ "$MODE" != hoan-tac ] || rm "$LUU/$ID"
  fi
  V=$(hien_tai "$ID"); N=$(echo "SELECT count(*) FROM res_users WHERE active AND share" | sql "$ID")
  [ "$V" = khong ] && V="(trống = b2b)"
  echo "$ID: ${V#co:}, tài khoản cổng đang bật: $N"
done
