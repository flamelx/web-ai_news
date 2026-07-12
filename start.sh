#!/bin/bash
# ═══════════════════════════════════════════════════════
# AI News Hub — 一键启动脚本
# ═══════════════════════════════════════════════════════

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BACKEND_DIR="$SCRIPT_DIR/backend"
FRONTEND_DIR="$SCRIPT_DIR/frontend"
DATA_DIR="$SCRIPT_DIR/data"
PID_FILE="$SCRIPT_DIR/.server.pid"

RED='\033[0;31m'
GREEN='\033[0;32m'
BLUE='\033[0;34m'
PURPLE='\033[0;35m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

echo -e "${PURPLE}"
echo "   ╔═══════════════════════════════════════════╗"
echo "   ║        ⚡  AI News Hub  ⚡                 ║"
echo "   ║   全球 AI 资讯聚合平台                      ║"
echo "   ╚═══════════════════════════════════════════╝"
echo -e "${NC}"

# 检查 Python
if ! command -v python3 &> /dev/null; then
    echo -e "${RED}❌ 未找到 python3，请先安装 Python 3.10+${NC}"
    exit 1
fi

# 创建数据目录
mkdir -p "$DATA_DIR"

# 安装依赖
echo -e "${BLUE}📦 检查依赖...${NC}"
pip install -r "$BACKEND_DIR/requirements.txt" -q 2>/dev/null || {
    echo -e "${YELLOW}⚠ 依赖安装有问题，尝试继续...${NC}"
}

# 停止旧进程
if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE")
    if kill -0 "$OLD_PID" 2>/dev/null; then
        echo -e "${YELLOW}🛑 停止旧服务 (PID: $OLD_PID)...${NC}"
        kill "$OLD_PID" 2>/dev/null || true
        sleep 1
    fi
    rm "$PID_FILE"
fi

# 启动服务
cd "$BACKEND_DIR"
echo -e "${GREEN}🚀 启动 AI News Hub...${NC}"
python3 main.py &
SERVER_PID=$!
echo "$SERVER_PID" > "$PID_FILE"

# 等待服务就绪
echo -e "${BLUE}⏳ 等待服务就绪...${NC}"
for i in $(seq 1 20); do
    if curl -s http://localhost:8000/api/health > /dev/null 2>&1; then
        echo -e "${GREEN}✅ 服务已启动！${NC}"
        break
    fi
    sleep 1
done

echo ""
echo -e "${PURPLE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${GREEN}  🌐 访问地址:  ${BLUE}http://localhost:8000${NC}"
echo -e "${GREEN}  📖 API 文档:  ${BLUE}http://localhost:8000/docs${NC}"
echo -e "${GREEN}  🛑 停止服务:  ${BLUE}kill \$(cat $PID_FILE)${NC}"
echo -e "${PURPLE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo ""
echo -e "${YELLOW}💡 提示: 服务启动 10 秒后将自动开始首次数据抓取${NC}"
echo -e "${YELLOW}   (之后每 ${SCRAPE_INTERVAL_HOURS:-2} 小时自动刷新一次)${NC}"
echo ""
