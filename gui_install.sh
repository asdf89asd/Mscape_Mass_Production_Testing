#!/usr/bin/env bash
# Jetson 图形界面一键离线安装与启动向导（专为产线直接在桌面双击使用）
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PORT="${PORT:-8686}"

# 自动检测桌面环境并用 pkexec / sudo 提权
run_privileged() {
    if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
        bash "$@"
    elif command -v pkexec >/dev/null 2>&1 && [[ -n "${DISPLAY:-}" ]]; then
        pkexec env DISPLAY="${DISPLAY:-:0}" XAUTHORITY="${XAUTHORITY:-}" SUDO_USER="$USER" bash "$@"
    else
        sudo bash "$@"
    fi
}

if command -v zenity >/dev/null 2>&1 && [[ -n "${DISPLAY:-}" ]]; then
    zenity --question \
        --title="Jetson 产测上位机 - 离线一键安装" \
        --width=460 \
        --text="即将安装【Jetson 多型号产测上位机】及离线测试环境：\n\n1. 自动匹配当前 Ubuntu 版本的离线依赖包（无需联网）\n2. 创建桌面快捷方式「Jetson 产测上位机」\n3. 启动上位机并打开图形测试界面\n\n是否立即开始安装？" \
        --ok-label="一键离线安装并启动" \
        --cancel-label="取消" || exit 0

    (
        echo "15"; echo "# 正在安装离线测试环境与桌面快捷方式..."
        run_privileged "$DIR/install.sh" >/tmp/jft_gui_install.log 2>&1
        echo "75"; echo "# 离线环境部署完成，正在启动上位机服务..."
        run_privileged "$DIR/start_tester.sh" --daemon >/tmp/jft_gui_start.log 2>&1 || true
        echo "100"; echo "# 启动完成，正在打开界面..."
        sleep 1
    ) | zenity --progress \
        --title="Jetson 产测上位机安装进度" \
        --width=460 \
        --percentage=0 \
        --auto-close

    if curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
        nohup python3 "$DIR/desktop_app.py" "http://127.0.0.1:${PORT}" >/dev/null 2>&1 &
        zenity --info --title="安装成功" --width=420 \
            --text="✅ 上位机及离线测试环境已安装并启动！\n\n本机地址：http://127.0.0.1:${PORT}\n以后可直接双击桌面图标「Jetson 产测上位机」运行。"
    else
        zenity --error --title="启动异常" --width=480 \
            --text="安装或启动过程中出现问题，日志如下：\n$(tail -n 20 /tmp/jft_gui_install.log /tmp/jft_gui_start.log 2>/dev/null)"
        exit 1
    fi
else
    # 无 zenity 时退化到终端安装启动
    run_privileged "$DIR/install.sh"
    exec run_privileged "$DIR/start_tester.sh"
fi
