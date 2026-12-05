// PM2 deploy cho AI Video Studio (chạy trực tiếp trên host, không dùng Docker build).
//
//   pm2 start deployment/pm2/ecosystem.config.cjs
//   pm2 save
//
// Hạ tầng (Postgres/Redis) chạy bằng Docker, xem deployment/docker-compose.infra.yml:
//   docker compose -f deployment/docker-compose.infra.yml up -d
//   - PostgreSQL : 127.0.0.1:5432
//   - Redis      : 127.0.0.1:6379
const path = require("node:path");

const ROOT = path.resolve(__dirname, "../..");
const BACKEND = path.join(ROOT, "backend");
const FRONTEND = path.join(ROOT, "frontend");

// Pyproject trong backend chưa có lockfile versioned, nên cài bằng 1 venv riêng trên host.
const BACKEND_PYTHON = process.env.BACKEND_PYTHON || path.join(BACKEND, ".venv", "bin", "python");

const sharedEnv = {
  APP_ENV: "production",
  // .env đã trỏ sẵn 127.0.0.1 cho DB/Redis (host). Giá trị ở đây chỉ là fallback
  // khi biến không có trong .env hoặc process.env.
  DATABASE_URL: process.env.DATABASE_URL || "postgresql+psycopg://postgres:postgres@127.0.0.1:5432/ai_video_studio",
  REDIS_URL: process.env.REDIS_URL || "redis://127.0.0.1:6379/0",
  // Docker backend chạy LOCAL_STORAGE_DIR=/app/storage_local (volume deployment_local_storage).
  // Trên host phải dùng ĐÚNG volume đó để không mất file cũ (610MB) và tránh 404
  // /api/v1/media/files/*. Giá trị để trong ngoặc kép một dòng để chặn
  // pydantic-settings đọc root .env (đang trỏ /app/storage_local của container).
  LOCAL_STORAGE_DIR:
    process.env.LOCAL_STORAGE_DIR || '"/var/lib/docker/volumes/deployment_local_storage/_data"',
  TEMP_WORKSPACE_DIR: process.env.TEMP_WORKSPACE_DIR || "/tmp/ai-video-studio",
};

module.exports = {
  apps: [
    {
      name: "ai-studio-api",
      cwd: BACKEND,
      script: BACKEND_PYTHON,
      args: "-m uvicorn app.main:app --host 127.0.0.1 --port 8010 --workers 2 --proxy-headers",
      interpreter: "none",
      env: sharedEnv,
      autorestart: true,
      max_memory_restart: "512M",
      exp_backoff_restart_delay: 1000,
      out_file: path.join(ROOT, "backend/logs/pm2-api.out.log"),
      error_file: path.join(ROOT, "backend/logs/pm2-api.err.log"),
      merge_logs: true,
      time: true,
    },
    {
      name: "ai-studio-worker",
      cwd: BACKEND,
      script: BACKEND_PYTHON,
      args: "-m dramatiq app.workers.tasks app.workers.project_pipeline --processes 1 --threads 2",
      interpreter: "none",
      env: sharedEnv,
      autorestart: true,
      // FFmpeg xfade/encode 1080x1920 cần nhiều RAM; trần cao để không bị kill giữa render.
      max_memory_restart: "1536M",
      exp_backoff_restart_delay: 1000,
      out_file: path.join(ROOT, "backend/logs/pm2-worker.out.log"),
      error_file: path.join(ROOT, "backend/logs/pm2-worker.err.log"),
      merge_logs: true,
      time: true,
    },
    {
      name: "ai-studio-web",
      cwd: FRONTEND,
      // Bản Next.js standalone (giống Dockerfile) — `next start` không hỗ trợ
      // `output: "standalone"`, phải chạy server.js đã bundle.
      script: ".next/standalone/server.js",
      interpreter: "node",
      env: {
        NODE_ENV: "production",
        PORT: "3010",
        HOSTNAME: "127.0.0.1",
        // Cùng origin qua Nginx: rewrite /api/v1/* -> FastAPI trên host.
        INTERNAL_API_URL: process.env.INTERNAL_API_URL || "http://127.0.0.1:8010",
        NEXT_TELEMETRY_DISABLED: "1",
      },
      autorestart: true,
      // Next.js cache render có thể phình; build mới sẽ nạp lại.
      max_memory_restart: "768M",
      exp_backoff_restart_delay: 1000,
      out_file: path.join(ROOT, "frontend/logs/pm2-web.out.log"),
      error_file: path.join(ROOT, "frontend/logs/pm2-web.err.log"),
      merge_logs: true,
      time: true,
    },
  ],
};
