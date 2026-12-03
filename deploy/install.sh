#!/usr/bin/env bash
# 安装/卸载 AI 应急问答 Agent 的 launchd 托管任务。
#
# 为什么不手工复制 plist：plist 里的路径必须是绝对路径，而仓库路径随机器变化。
# 这个脚本把模板里的 __APP_ROOT__ / __LOG_DIR__ / __ALERT_WEBHOOK__ / __HEALTH_API_KEY__
# 渲染成实际值，写到 ~/Library/LaunchAgents/，再 bootstrap 进当前用户的 GUI 域。
#
# 用法：
#   deploy/install.sh                      # 安装全部 5 个任务
#   deploy/install.sh --only agent health  # 只装指定的
#   ALERT_WEBHOOK_URL=https://... HEALTH_API_KEY=ak_xxx:secret deploy/install.sh
#   deploy/install.sh --uninstall          # 卸载
#   deploy/install.sh --dry-run            # 只渲染到 dist/，不 bootstrap
#
# 装了什么（Label → 作用）：
#   com.yingji.agent   : 常驻 HTTP 服务，KeepAlive（被 kill 后自动拉起）
#   com.yingji.health  : 每 60s 探活 /health + /v1/status，失败告警
#   com.yingji.alerts  : 每 300s 跑 5 分钟窗口告警
#   com.yingji.backup  : 每天 02:30 备份（保留 14 份）
#   com.yingji.purge   : 每天 03:10 清理 180 天前的数据
set -euo pipefail

APP_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMPLATE_DIR="$APP_ROOT/deploy/launchd"
LOG_DIR="${YINGJI_LOG_DIR:-$HOME/Library/Logs/ai-yingji}"
AGENT_DIR="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"
ALL=(agent health alerts backup purge)
ONLY=()
UNINSTALL=0
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --only) shift; while [[ $# -gt 0 && "$1" != --* ]]; do ONLY+=("$1"); shift; done ;;
    --uninstall) UNINSTALL=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) sed -n '2,25p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "未知参数 $1" >&2; exit 2 ;;
  esac
done
[[ ${#ONLY[@]} -eq 0 ]] && ONLY=("${ALL[@]}")

render() {  # render <模板> <目标>
  sed -e "s|__APP_ROOT__|$APP_ROOT|g" \
      -e "s|__LOG_DIR__|$LOG_DIR|g" \
      -e "s|__ALERT_WEBHOOK__|${ALERT_WEBHOOK_URL:-}|g" \
      -e "s|__HEALTH_API_KEY__|${HEALTH_API_KEY:-}|g" \
      "$1" > "$2"
}

if [[ "$DRY_RUN" == "1" ]]; then
  AGENT_DIR="$APP_ROOT/deploy/dist"
fi
mkdir -p "$AGENT_DIR" "$LOG_DIR"

for name in "${ONLY[@]}"; do
  template="$TEMPLATE_DIR/com.yingji.$name.plist"
  target="$AGENT_DIR/com.yingji.$name.plist"
  [[ -f "$template" ]] || { echo "找不到模板 $template" >&2; exit 2; }
  if [[ "$UNINSTALL" == "1" ]]; then
    launchctl bootout "$DOMAIN/com.yingji.$name" 2>/dev/null || true
    rm -f "$target"
    echo "已卸载 com.yingji.$name"
    continue
  fi
  render "$template" "$target"
  echo "已渲染 $target"
  if [[ "$DRY_RUN" == "0" ]]; then
    launchctl bootout "$DOMAIN/com.yingji.$name" 2>/dev/null || true   # 覆盖安装先卸旧的
    launchctl bootstrap "$DOMAIN" "$target"
    echo "已加载 com.yingji.$name"
  fi
done

if [[ "$UNINSTALL" == "0" && "$DRY_RUN" == "0" ]]; then
  echo
  echo "检查：launchctl print $DOMAIN/com.yingji.agent | head -20"
  echo "日志：$LOG_DIR/"
  echo "恢复验证：pkill -f 'app.cli serve' && sleep 15 && curl -s http://127.0.0.1:8000/health"
fi
