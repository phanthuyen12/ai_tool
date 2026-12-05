#!/usr/bin/env bash
# Deploy AI Video Studio bằng PM2 (thay cho `docker compose build`).
#
#   deployment/pm2/deploy.sh
#
# Thứ tự:
#   1. Chuẩn bị venv backend + cài dependencies (nếu chưa có)
#   2. pnpm install (nếu chưa có node_modules)
#   3. pnpm build (Next.js luôn build lại để lấy code mới nhất)
#   4. alembic upgrade head
#   5. pm2 start-or-reload + pm2 save
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "$0")/../.." && pwd)"
BACKEND_DIR="$ROOT_DIR/backend"
FRONTEND_DIR="$ROOT_DIR/frontend"
ECOSYSTEM="$ROOT_DIR/deployment/pm2/ecosystem.config.cjs"
VENV="$BACKEND_DIR/.venv"
PYTHON="$VENV/bin/python"

mkdir -p "$BACKEND_DIR/logs" "$FRONTEND_DIR/logs"

echo "[1/5] Preparing backend venv and dependencies..."
if [ ! -x "$PYTHON" ]; then
  python3 -m venv "$VENV"
  "$PYTHON" -m pip install --upgrade pip -q
fi
# Cài dependencies từ [project.dependencies] trong pyproject.toml (giống Dockerfile
# cũ cài bằng `uv pip install -r pyproject.toml`). Backend không cần đóng gói
# thành wheel: app được import qua cwd=backend trong PM2.
"$PYTHON" -m pip install -q tomli
"$PYTHON" - "$BACKEND_DIR" <<'PYEOF'
import subprocess, sys, tomli
backend_dir = sys.argv[1]
with open(f"{backend_dir}/pyproject.toml", "rb") as fh:
    deps = tomli.load(fh)["project"]["dependencies"]
subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", *deps])
PYEOF

if [ ! -d "$FRONTEND_DIR/node_modules" ]; then
  echo "[2/5] Installing frontend dependencies..."
  (cd "$FRONTEND_DIR" && pnpm install --frozen-lockfile)
else
  echo "[2/5] Frontend node_modules exists, skipping install."
fi

echo "[3/5] Building frontend..."
# Next.js rewrites destination được bake cứng vào routes-manifest lúc build.
# Chạy PM2 trên host -> backend là 127.0.0.1:8010 (KHÔNG phải "backend:8000" của Docker).
# Thiếu biến này thì mọi /api/v1/* sẽ thành EAI_AGAIN -> Internal Server Error khi login.
(cd "$FRONTEND_DIR" && INTERNAL_API_URL="${INTERNAL_API_URL:-http://127.0.0.1:8010}" pnpm build)

# `output: "standalone"` KHÔNG tự copy static assets vào .next/standalone.
# Dockerfile copy chúng sang thư mục runner; chạy trên host thì phải copy tại chỗ,
# nếu thiếu mọi URL /_next/static/* sẽ 404 và app kẹt ở màn hình loading.
echo "[3/5] Syncing static assets into standalone build..."
mkdir -p "$FRONTEND_DIR/.next/standalone/.next"
rm -rf "$FRONTEND_DIR/.next/standalone/.next/static"
cp -R "$FRONTEND_DIR/.next/static" "$FRONTEND_DIR/.next/standalone/.next/static"
if [ -d "$FRONTEND_DIR/public" ]; then
  rm -rf "$FRONTEND_DIR/.next/standalone/public"
  cp -R "$FRONTEND_DIR/public" "$FRONTEND_DIR/.next/standalone/public"
fi

echo "[4/5] Applying database migrations..."
(cd "$BACKEND_DIR" && "$PYTHON" -m alembic upgrade head)

echo "[5/5] Starting / reloading PM2 apps..."
if pm2 describe ai-studio-api >/dev/null 2>&1; then
  pm2 reload "$ECOSYSTEM" --update-env
else
  pm2 start "$ECOSYSTEM"
fi
pm2 save

echo ""
echo "Done. Check status: pm2 status"
echo "  - Web      : http://127.0.0.1:3010"
echo "  - API Docs : http://127.0.0.1:8010/docs"
