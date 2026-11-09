#!/usr/bin/env bash
# llama灵境 开发启动脚本：同时启动 FastAPI 后端和 Vite 前端（HMR）。
# 生产/日常使用 ./run.sh（单进程 :8000，托管 frontend/dist 构建产物）。
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f config/config.yaml ]; then
  echo "提示：config/config.yaml 不存在（可选，仅全局配置）。"
  echo "      主机请在界面【主机管理】中添加；可 cp config/config.example.yaml config/config.yaml。"
fi

if [ ! -x frontend/node_modules/.bin/vite ]; then
  echo "前端依赖未安装，开始 npm ci..."
  (cd frontend && npm ci)
fi

# Vite 的代理目标固定为 8000（见 frontend/vite.config.js）。
PORT="$(python3 -c 'from backend.config import resolve_port; print(resolve_port())')"

python3 -m uvicorn backend.main:app --host 0.0.0.0 --port "$PORT" --timeout-graceful-shutdown 10 &
BACKEND_PID=$!

(
  cd frontend
  exec ./node_modules/.bin/vite --host 0.0.0.0 --port 5173 --strictPort
) &
FRONTEND_PID=$!

cleanup() {
  kill "$FRONTEND_PID" "$BACKEND_PID" 2>/dev/null || true
  wait "$FRONTEND_PID" "$BACKEND_PID" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "FastAPI 后端: http://0.0.0.0:${PORT}"
echo "Vite 前端:   http://0.0.0.0:5173"
# 任一服务退出时，清理另一个服务并让脚本退出。
wait -n "$BACKEND_PID" "$FRONTEND_PID"
