#!/usr/bin/env bash
set -euo pipefail

if (( EUID != 0 )); then
  echo '请在 Ubuntu 的 root 终端运行。' >&2
  exit 1
fi

if ! command -v python3 >/dev/null || ! command -v curl >/dev/null ||
   ! python3 -c 'import ensurepip' 2>/dev/null; then
  apt-get update
  apt-get install -y ca-certificates curl python3 python3-venv
fi

work=$(mktemp -d)
trap 'rm -f -- "$work/bot.py" "$work/relay_core.py" "$work/requirements.txt"; rmdir -- "$work"' EXIT
ref=${RELAY_REF:-main}
curl -fsSL --retry 3 "https://raw.githubusercontent.com/ocsy22/telegram-media-relay-bot/$ref/bot.py" -o "$work/bot.py"
curl -fsSL --retry 3 "https://raw.githubusercontent.com/ocsy22/telegram-media-relay-bot/$ref/relay_core.py" -o "$work/relay_core.py"
curl -fsSL --retry 3 "https://raw.githubusercontent.com/ocsy22/telegram-media-relay-bot/$ref/requirements.txt" -o "$work/requirements.txt"
python3 -c 'import pathlib, sys; [compile(pathlib.Path(name).read_bytes(), name, "exec") for name in sys.argv[1:]]' \
  "$work/bot.py" "$work/relay_core.py"

install -d -m 0700 /etc/telegram-media-relay-bot
config=/etc/telegram-media-relay-bot/service.env
if [[ ! -f "$config" || "${1:-}" == --configure ]]; then
  read -r -p '管理 Bot 的 Token（BotFather 获取，用于对话操作）: ' bot_token </dev/tty
  if [[ ! "$bot_token" =~ ^[1-9][0-9]{4,15}:[A-Za-z0-9_-]{20,100}$ ]]; then
    echo 'Bot Token 格式不正确。' >&2
    exit 1
  fi
  read -r -p '管理员 Telegram 数字 ID（留空则首次 /start 自动绑定）: ' admin_ids </dev/tty
  if [[ -n "$admin_ids" && ! "$admin_ids" =~ ^[0-9]+([,[:space:]][0-9]+)*$ ]]; then
    echo '管理员 ID 只能包含数字，多个用逗号分隔。' >&2
    exit 1
  fi
  read -r -p '可选 Telegram 代理 URL（HTTP 或 SOCKS5；直连请留空）: ' telegram_proxy </dev/tty
  if [[ -n "$telegram_proxy" && ! "$telegram_proxy" =~ ^(https?|socks4|socks5h?)://[^[:space:]]+$ ]]; then
    echo '代理 URL 格式不正确。' >&2
    exit 1
  fi
  tmp_config=$(mktemp /etc/telegram-media-relay-bot/.env.XXXXXX)
  printf 'BOT_TOKEN=%s\nADMIN_IDS=%s\nTELEGRAM_PROXY=%s\n' "$bot_token" "$admin_ids" "$telegram_proxy" > "$tmp_config"
  mv -f -- "$tmp_config" "$config"
  unset bot_token admin_ids telegram_proxy
fi

install -d -m 0755 /opt/telegram-media-relay-bot
python3 -m venv /opt/telegram-media-relay-bot/venv
/opt/telegram-media-relay-bot/venv/bin/python -m pip install --disable-pip-version-check \
  -r "$work/requirements.txt"
install -m 0644 "$work/bot.py" /opt/telegram-media-relay-bot/bot.py
install -m 0644 "$work/relay_core.py" /opt/telegram-media-relay-bot/relay_core.py
account=/etc/telegram-media-relay-bot/telegram-account.json
if [[ ! -e "$account" ]]; then
  install -m 0600 /dev/null "$account"
fi
cat > /etc/systemd/system/telegram-media-relay-bot.service <<'UNIT'
[Unit]
Description=Telegram Media Relay Bot
Wants=network-online.target
After=network-online.target

[Service]
DynamicUser=yes
StateDirectory=telegram-media-relay-bot
StateDirectoryMode=0700
EnvironmentFile=/etc/telegram-media-relay-bot/service.env
LoadCredential=telegram-account.json:/etc/telegram-media-relay-bot/telegram-account.json
Environment=DB_PATH=/var/lib/telegram-media-relay-bot/relay.sqlite3
ExecStart=/opt/telegram-media-relay-bot/venv/bin/python /opt/telegram-media-relay-bot/bot.py
Restart=on-failure
RestartSec=3
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable telegram-media-relay-bot.service
systemctl restart telegram-media-relay-bot.service
for attempt in {1..20}; do
  if systemctl is-active --quiet telegram-media-relay-bot.service; then
    printf '\n✅ 部署完成，服务已启动。\n'
    printf '现在在 Telegram 里打开你的管理 Bot，发送 /start 开始操作。\n'
    printf '服务日志：journalctl -u telegram-media-relay-bot -f\n'
    exit 0
  fi
  sleep 1
done
journalctl -u telegram-media-relay-bot.service -n 20 --no-pager >&2
exit 1
