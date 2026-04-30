#!/bin/bash
set -e

cd "$(dirname "$0")"

if [ ! -f .env ]; then
  echo "⚠️  未找到 .env 文件"
  echo "正在从 .env.example 创建一份模板..."
  cp .env.example .env
  echo ""
  echo "请编辑 .env 填入："
  echo "  - TWITTERAPI_KEY     (从 https://twitterapi.io 获取)"
  echo "  - DEEPSEEK_API_KEY   (从 https://platform.deepseek.com 获取)"
  echo "  - TELEGRAM_BOT_TOKEN (可选，用于 Smart Alerts 推送)"
  exit 1
fi

echo "📦 安装依赖..."
pip3 install -r backend/requirements.txt --quiet

echo ""
echo "🚀 WeLike Social Listening 启动中..."
echo "   访问：http://localhost:8000"
echo ""

cd backend
python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
