#!/usr/bin/env bash
# One-step deploy of the QC app on a plain VPS, with HTTPS in front.
#
#   DOMAIN=qc.example.com bash deploy.sh          # Caddy + automatic certificate
#   bash deploy.sh                                # no domain: plain HTTP on PORT
#   PREFIX=/srv/qc PORT=9000 bash deploy.sh
#
# Needs only python3 (3.9+) for the app. Caddy is installed only when DOMAIN is
# set. Data lives in one SQLite file inside the app directory. Nothing paid.
set -euo pipefail

PREFIX="${PREFIX:-/opt/qc}"
PORT="${PORT:-8080}"
DOMAIN="${DOMAIN:-}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

command -v python3 >/dev/null || { echo "python3 is required"; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)' || {
  echo "python3 3.9 or newer is required"; exit 1; }

mkdir -p "$PREFIX/qcapp" "$PREFIX/data"
cp "$HERE"/report_parser.py "$PREFIX"/
cp "$HERE"/qcapp/*.py "$PREFIX/qcapp"/
cp "$HERE"/data.js "$PREFIX" 2>/dev/null || true

ENV_FILE="$PREFIX/qc.env"
BIND="0.0.0.0"
[ -n "$DOMAIN" ] && BIND="127.0.0.1"

if [ ! -f "$ENV_FILE" ]; then
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  cat > "$ENV_FILE" <<EOF
# QC app configuration. Edit and restart to apply.
QC_DB=$PREFIX/data/qc.db
PORT=$PORT
HOST=$BIND
QC_TOKEN=$TOKEN
QC_TIMEZONE=Africa/Cairo
QC_ENV_FILE=$ENV_FILE
EOF
  chmod 600 "$ENV_FILE"
fi

set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
export PREFIX QC_ENV_FILE="$ENV_FILE"

python3 - <<'PY'
import os, sys
sys.path.insert(0, os.path.join(os.environ["PREFIX"], "qcapp"))
sys.path.insert(0, os.environ["PREFIX"])
import db
conn = db.init(os.environ["QC_DB"])
if not db.get_setting(conn, "api_token"):
    db.set_setting(conn, "api_token", os.environ.get("QC_TOKEN", ""), actor="deploy")
conn.close()
print("database ready:", os.environ["QC_DB"])
PY

if [ "$(id -u)" = "0" ] && command -v systemctl >/dev/null; then
  cat > /etc/systemd/system/qc.service <<EOF
[Unit]
Description=QC app
After=network.target

[Service]
Type=simple
EnvironmentFile=$ENV_FILE
WorkingDirectory=$PREFIX/qcapp
ExecStart=/usr/bin/python3 $PREFIX/qcapp/server.py --port \$PORT --db \$QC_DB --host \$HOST
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable --now qc
  echo "app started with systemd: systemctl status qc"
else
  cd "$PREFIX/qcapp"
  nohup python3 server.py --port "$PORT" --db "$QC_DB" --host "$BIND" > "$PREFIX/qc.log" 2>&1 &
  echo "app started without systemd, pid $! (log: $PREFIX/qc.log)"
fi

if [ -n "$DOMAIN" ]; then
  if ! command -v caddy >/dev/null; then
    if command -v apt-get >/dev/null; then
      echo "installing Caddy from the official repository"
      apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg >/dev/null
      curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
        | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
      curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
        > /etc/apt/sources.list.d/caddy-stable.list
      apt-get update -y >/dev/null
      apt-get install -y caddy >/dev/null
    else
      echo "Caddy is not installed and apt-get is missing: install Caddy, then re-run"
      exit 1
    fi
  fi
  mkdir -p /etc/caddy
  cat > /etc/caddy/Caddyfile <<EOF
# QC app: automatic HTTPS certificate, proxy to the app on localhost.
$DOMAIN {
    encode gzip
    reverse_proxy 127.0.0.1:$PORT
}
EOF
  systemctl enable --now caddy >/dev/null 2>&1 || true
  systemctl reload caddy 2>/dev/null || systemctl restart caddy
  echo "Caddy is serving https://$DOMAIN (certificate issued automatically)"
fi

echo
if [ -n "$DOMAIN" ]; then
  echo "URL:   https://$DOMAIN/?token=$QC_TOKEN"
  echo "API:   https://$DOMAIN/api/qc/health"
else
  echo "URL:   http://<server-ip>:$PORT/?token=$QC_TOKEN"
  echo "API:   http://<server-ip>:$PORT/api/qc/health"
  echo "HTTPS: re-run with DOMAIN=qc.example.com to put Caddy in front"
fi
echo "Token: stored in $ENV_FILE (never printed again; regenerate it in the app under بيانات الدخول)"
