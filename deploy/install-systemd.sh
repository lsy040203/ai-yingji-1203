#!/usr/bin/env bash
# 安装/卸载 AI 应急问答 Agent 的 systemd 托管任务（Linux；对应 deploy/install.sh 的 macOS 版）。
#
# 默认装**系统级** unit（/etc/systemd/system，需要 sudo）。给不方便用 sudo 的场景留了
# `--user`：装到 ~/.config/systemd/user，用 `systemctl --user` 管理（需要
# `loginctl enable-linger $USER` 才能在没人登录时也常驻）。
#
# 用法：
#   sudo deploy/install-systemd.sh                        # 系统级，服务用户取当前 sudo 调用者
#   sudo deploy/install-systemd.sh --run-user yingji      # 指定运行账号
#   deploy/install-systemd.sh --user                      # 用户级
#   sudo deploy/install-systemd.sh --uninstall
#
# 装了什么：
#   yingji-agent.service                 常驻 HTTP 服务，Restart=always
#   yingji-health.service + .timer       每 60s 探活
#   yingji-alerts.service + .timer       每 5 分钟窗口告警
#   yingji-backup.service + .timer       每天 02:30 备份（保留 14 份）
#   yingji-purge.service + .timer        每天 03:10 清理 180 天前的数据
set -euo pipefail

APP_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMPLATE_DIR="$APP_ROOT/deploy/systemd"
RUN_USER="${SUDO_USER:-$(id -un)}"
SCOPE="system"
UNINSTALL=0
UNITS=(yingji-agent.service yingji-health.service yingji-health.timer
       yingji-alerts.service yingji-alerts.timer
       yingji-backup.service yingji-backup.timer
       yingji-purge.service yingji-purge.timer)

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user) SCOPE="user"; shift ;;
    --run-user) RUN_USER="$2"; shift 2 ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) sed -n '2,22p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "未知参数 $1" >&2; exit 2 ;;
  esac
done

if [[ "$SCOPE" == "system" ]]; then
  TARGET_DIR="/etc/systemd/system"
  SYSTEMCTL=(systemctl)
  [[ "$(id -u)" == "0" ]] || { echo "系统级安装需要 sudo（或用 --user）" >&2; exit 2; }
else
  TARGET_DIR="$HOME/.config/systemd/user"
  SYSTEMCTL=(systemctl --user)
  mkdir -p "$TARGET_DIR"
fi

if [[ "$UNINSTALL" == "1" ]]; then
  "${SYSTEMCTL[@]}" disable --now "${UNITS[@]}" 2>/dev/null || true
  for unit in "${UNITS[@]}"; do rm -f "$TARGET_DIR/$unit"; done
  "${SYSTEMCTL[@]}" daemon-reload
  echo "已卸载：${UNITS[*]}"
  exit 0
fi

for unit in "${UNITS[@]}"; do
  sed -e "s|__APP_ROOT__|$APP_ROOT|g" -e "s|__RUN_USER__|$RUN_USER|g" \
      "$TEMPLATE_DIR/$unit" > "$TARGET_DIR/$unit"
  echo "已渲染 $TARGET_DIR/$unit"
done

"${SYSTEMCTL[@]}" daemon-reload
"${SYSTEMCTL[@]}" enable --now yingji-agent.service \
    yingji-health.timer yingji-alerts.timer yingji-backup.timer yingji-purge.timer
echo
echo "状态：${SYSTEMCTL[*]} status yingji-agent --no-pager"
echo "定时：${SYSTEMCTL[*]} list-timers 'yingji-*' --no-pager"
echo "恢复验证：sudo systemctl kill -s KILL yingji-agent && sleep 20 && curl -s http://127.0.0.1:8000/health"
