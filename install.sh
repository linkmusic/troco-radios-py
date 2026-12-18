#!/usr/bin/env bash
# Troço Rádios Py — instalador/atualizador para Ubuntu/Debian.
# Uso: curl -fsSL https://raw.githubusercontent.com/linkmusic/troco-radios-py/main/install.sh | sudo bash
# Rodar de novo atualiza o código preservando data/ e .env.
set -euo pipefail

REPO_URL="${TROCO_REPO_URL:-https://github.com/linkmusic/troco-radios-py.git}"
BRANCH="${TROCO_BRANCH:-main}"
INSTALL_DIR="${TROCO_INSTALL_DIR:-/opt/troco-radios-py}"
SERVICE_USER="troco-radios"
PORT_VALUE="${PORT:-8000}"
ADMIN_EMAIL="${TROCO_ADMIN_EMAIL:-admin@localhost}"
LOCALE_VALUE="${TROCO_LOCALE:-pt_BR}"

if [ "$(id -u)" -ne 0 ]; then
  echo "Rode como root: sudo bash install.sh" >&2
  exit 1
fi

echo "== Dependências do sistema =="
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip ffmpeg git curl ca-certificates openssl espeak-ng >/dev/null

if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$INSTALL_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
fi
mkdir -p "$INSTALL_DIR"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || echo "")"
echo "== Código =="
if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/app/main.py" ] && [ "$SCRIPT_DIR" != "$INSTALL_DIR" ]; then
  # Instalando a partir de um clone local: copia sem dados nem venv.
  tar -C "$SCRIPT_DIR" \
    --exclude='./data' --exclude='./.venv' --exclude='./.git' \
    --exclude='./frontend/maps' --exclude='./.env' \
    -cf - . | tar -C "$INSTALL_DIR" -xf -
elif [ -d "$INSTALL_DIR/.git" ]; then
  git -C "$INSTALL_DIR" fetch --quiet origin "$BRANCH"
  git -C "$INSTALL_DIR" checkout --quiet "$BRANCH"
  git -C "$INSTALL_DIR" pull --quiet --ff-only origin "$BRANCH"
else
  TMP_CLONE="$(mktemp -d)"
  trap 'rm -rf "$TMP_CLONE"' EXIT
  git clone --quiet --branch "$BRANCH" --depth 1 "$REPO_URL" "$TMP_CLONE/repo"
  tar -C "$TMP_CLONE/repo" --exclude='./data' --exclude='./.venv' -cf - . \
    | tar -C "$INSTALL_DIR" -xf -
fi

echo "== Ambiente Python =="
if [ ! -x "$INSTALL_DIR/.venv/bin/python" ]; then
  python3 -m venv "$INSTALL_DIR/.venv"
fi
"$INSTALL_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$INSTALL_DIR/.venv/bin/pip" install --quiet -r "$INSTALL_DIR/requirements.txt"

FIRST_INSTALL=0
if [ ! -f "$INSTALL_DIR/.env" ]; then
  FIRST_INSTALL=1
  ADMIN_PASSWORD="${TROCO_ADMIN_PASSWORD:-$(openssl rand -base64 24 | tr -d '/+=' | head -c 28)}"
  umask 077
  cat > "$INSTALL_DIR/.env" <<EOF
HOST=0.0.0.0
PORT=$PORT_VALUE
TROCO_ADMIN_EMAIL=$ADMIN_EMAIL
TROCO_ADMIN_PASSWORD=$ADMIN_PASSWORD
TROCO_SFTP_PORT=2022
TROCO_LOCALE=$LOCALE_VALUE
ENABLE_TUNNEL=0
EOF
  chmod 600 "$INSTALL_DIR/.env"
fi

mkdir -p "$INSTALL_DIR/data"
chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR"
chmod 600 "$INSTALL_DIR/.env"

echo "== Serviço systemd =="
cat > /etc/systemd/system/troco-radios.service <<EOF
[Unit]
Description=Troço Rádios Py — painel de rádio web
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$INSTALL_DIR/.env
ExecStart=$INSTALL_DIR/.venv/bin/python $INSTALL_DIR/main.py
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --quiet troco-radios
systemctl restart troco-radios

echo "== Conferindo =="
for _ in $(seq 1 30); do
  if curl -fsS "http://127.0.0.1:$PORT_VALUE/api/health" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
curl -fsS "http://127.0.0.1:$PORT_VALUE/api/health" >/dev/null

SERVER_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo
echo "Troço Rádios Py no ar: http://${SERVER_IP:-SEU-SERVIDOR}:$PORT_VALUE/login"
echo "Portas: $PORT_VALUE painel/streams · 8001 encoder ao vivo · 2022 SFTP"
if [ "$FIRST_INSTALL" -eq 1 ]; then
  echo "Login inicial: $ADMIN_EMAIL"
  echo "Senha inicial: $ADMIN_PASSWORD"
  echo "Anote agora e troque em Administração > Usuários."
fi
echo "Logs: journalctl -u troco-radios -f"
echo "Coloque HTTPS (Caddy/Nginx/Cloudflare) na frente antes de expor o painel."
