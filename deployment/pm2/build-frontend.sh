#!/usr/bin/env sh
# Build Next.js frontend rồi đồng bộ static assets vào bản standalone và restart PM2.
#
# `output: "standalone"` KHÔNG tự copy `.next/static` và `public` vào
# `.next/standalone`, nên nếu build mà quên bước copy thì mọi URL
# /_next/static/* sẽ 404 và trang mất CSS (kẹt ở màn hình loading).
set -eu

ROOT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
FRONTEND_DIR="$ROOT_DIR/frontend"

echo "[1/3] Building frontend..."
(cd "$FRONTEND_DIR" && INTERNAL_API_URL="${INTERNAL_API_URL:-http://127.0.0.1:8010}" npm run build)

echo "[2/3] Syncing static assets into standalone build..."
mkdir -p "$FRONTEND_DIR/.next/standalone/.next"
rm -rf "$FRONTEND_DIR/.next/standalone/.next/static"
cp -R "$FRONTEND_DIR/.next/static" "$FRONTEND_DIR/.next/standalone/.next/static"
if [ -d "$FRONTEND_DIR/public" ]; then
  rm -rf "$FRONTEND_DIR/.next/standalone/public"
  cp -R "$FRONTEND_DIR/public" "$FRONTEND_DIR/.next/standalone/public"
fi

echo "[3/3] Restarting ai-studio-web..."
if command -v pm2 >/dev/null 2>&1; then
  pm2 restart ai-studio-web --update-env
else
  echo "pm2 not found; start the web app manually."
fi

echo "Frontend build & static sync complete."
