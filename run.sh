#!/usr/bin/env bash
# llama灵境 启动脚本：构建前端（若缺失）+ 启动 FastAPI 单进程（托管 frontend/dist）
# 开发模式（Vite HMR + 前后端分离）请用 ./run-dev.sh
# v2.0：主机统一存数据库（data/llama_ctl.db），首次启动自动从 config/config.yaml 导入（若存在 hosts 段）
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f config/config.yaml ]; then
  echo "提示：config/config.yaml 不存在（可选，仅全局配置）。"
  echo "      主机请在界面【主机管理】中添加；可 cp config/config.example.yaml config/config.yaml。"
fi

if [ ! -f frontend/dist/index.html ]; then
  echo "frontend/dist 未构建，开始构建前端（首次较慢）..."
  (cd frontend && npm install && npm run build)
else
  # 构建产物过期检查：单进程模式服务的是 dist 里的旧包，源码改了但没 build
  # 就会出现"代码在、界面看不到"（2026-11-08 实测：dist 停在 10-09，功耗 Tab 不上线）。
  # 只提示不自动构建：完整 build 慢，启动路径不该顺手改动仓库状态。
  if [ -n "$(find frontend/src frontend/index.html -type f -newer frontend/dist/index.html -print -quit 2>/dev/null)" ]; then
    echo "警告：frontend/src 有比 frontend/dist 更新的源码，当前将服务旧构建产物。"
    echo "      需要更新界面请先执行：(cd frontend && npm run build)"
  fi
fi

# 端口：环境变量 PORT > config/config.yaml server.port > 8000
PORT="$(python3 -c 'from backend.config import resolve_port; print(resolve_port())')"
# --timeout-graceful-shutdown：存在半死 WS 客户端时，优雅关闭最多等 10s 后强制结束，避免进程卡在关闭阶段
exec python3 -m uvicorn backend.main:app --host 0.0.0.0 --port "$PORT" --timeout-graceful-shutdown 10
