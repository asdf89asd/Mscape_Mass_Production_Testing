#!/usr/bin/env bash
# Jetson 多型号产测上位机 - 离线优先环境安装 + 桌面快捷方式部署脚本
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
DESKTOP_USER="${SUDO_USER:-mscape}"

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    exec sudo bash "$0" "$@"
fi

echo "=================================================="
echo "  Jetson 多型号产测上位机 - 离线环境安装"
echo "=================================================="

mkdir -p "$DIR/assets" "$DIR/logs" "$DIR/offline_packages" "$DIR/backups"
chmod +x "$DIR/start_tester.sh" "$DIR/gui_install.sh" "$DIR/build_release.sh" "$DIR/server.py" 2>/dev/null || true

# 1. 自动识别当前 Ubuntu 版本与架构，匹配离线依赖包
VER_ID="$(. /etc/os-release 2>/dev/null && echo "${VERSION_ID:-unknown}" || echo unknown)"
ARCH_RAW="$(uname -m)"
ARCH="$( [[ "$ARCH_RAW" == "aarch64" ]] && echo arm64 || echo "$ARCH_RAW" )"
DISTRO_KEY="ubuntu${VER_ID}_${ARCH}"
echo ">>> 当前系统识别为: ${DISTRO_KEY}"

install_deb_dir() {
    local d="$1"
    if [[ -d "$d" ]] && ls "$d"/*.deb >/dev/null 2>&1; then
        local cnt
        cnt="$(ls -1 "$d"/*.deb | wc -l)"
        echo ">>> 正在纯离线安装 $d 中的 ${cnt} 个 .deb 包..."
        DEBIAN_FRONTEND=noninteractive dpkg -i --force-confold --skip-same-version "$d"/*.deb || true
        DEBIAN_FRONTEND=noninteractive dpkg --configure -a || true
    fi
}

# 支持匹配系统版本目录 + 通用目录 + 兼容旧 offline_debs
install_deb_dir "$DIR/offline_packages/${DISTRO_KEY}"
install_deb_dir "$DIR/offline_packages/common_all"
install_deb_dir "$DIR/offline_debs"

# 若存在历史 tar.gz 离线环境包（如 offline_test_env_jammy_arm64.tar.gz），也自动支持
if [[ -d "$DIR/offline_packages/${DISTRO_KEY}" ]]; then
    for tf in "$DIR/offline_packages/${DISTRO_KEY}"/*.tar.gz; do
        [[ -f "$tf" ]] || continue
        echo ">>> 发现离线压缩包 $(basename "$tf")，正在解压安装..."
        TMP_D="$(mktemp -d)"
        tar -xzf "$tf" -C "$TMP_D"
        SH_F="$(find "$TMP_D" -name "install_offline_bundle.sh" -type f | head -n 1 || true)"
        if [[ -n "$SH_F" ]]; then
            bash "$SH_F" || true
        fi
        rm -rf "$TMP_D"
    done
fi

# 2. 若用户显式传 --online 且联网，可在线补齐/升级依赖
if [[ "${1:-}" == "--online" ]]; then
    echo ">>> 在线模式：执行 apt-get update 并补齐产测工具包..."
    DEBIAN_FRONTEND=noninteractive apt-get update -qq || true
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        python3-serial python3-spidev python3-can can-utils i2c-tools iperf3 \
        stress ethtool gpiod alsa-utils usbutils pciutils curl unzip || true
fi

# 3. 环境自检输出
echo ">>> 检查核心工具与 Python 模块状态："
for cmd in python3 iperf3 stress i2cdetect ethtool nmcli lsusb lspci aplay pactl gst-launch-1.0 gpiodetect candump; do
    if command -v "$cmd" >/dev/null 2>&1; then
        printf "  [OK]   %-16s (%s)\n" "$cmd" "$(command -v "$cmd")"
    else
        printf "  [MISS] %-16s (可从上位机界面一键离线安装或联网更新)\n" "$cmd"
    fi
done

python3 - <<'PY'
for mod, note in [
    ("serial", "pyserial - 串口/RS485/RS232 测试"),
    ("spidev", "python3-spidev - SPI（缺失时自动使用内置 ioctl 驱动）"),
    ("can", "python3-can - CAN/CANFD（缺失时自动使用内置原生 SocketCAN）"),
    ("luma.oled", "luma.oled - OLED（缺失时自动使用内置原生 SSD1306 驱动）"),
]:
    try:
        __import__(mod)
        print(f"  [OK]   Python {mod:10s} - {note}")
    except ImportError:
        print(f"  [INFO] Python {mod:10s} 未安装 - {note}")
PY

# 4. 为桌面用户创建桌面双击启动快捷方式
if id "$DESKTOP_USER" >/dev/null 2>&1; then
    USER_HOME="$(eval echo "~$DESKTOP_USER")"
    DESKTOP_DIR="$USER_HOME/Desktop"
    if [[ -d "$DESKTOP_DIR" ]]; then
        SHORTCUT="$DESKTOP_DIR/Jetson产测上位机.desktop"
        cat > "$SHORTCUT" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=Jetson 产测上位机
Comment=Jetson 多型号自动化量产测试平台（离线可用 / 联网可更新）
Exec=gnome-terminal --title="Jetson产测上位机" -- bash -c "sudo bash '${DIR}/start_tester.sh'; read -p '按回车退出...'"
Icon=utilities-system-monitor
Terminal=false
Categories=Utility;Development;
EOF
        chown "$DESKTOP_USER:$DESKTOP_USER" "$SHORTCUT"
        chmod +x "$SHORTCUT"
        su - "$DESKTOP_USER" -c "gio set '$SHORTCUT' metadata::trusted true" 2>/dev/null || true
        echo ">>> 已创建桌面快捷方式: $SHORTCUT"
    fi
fi

echo "=================================================="
echo "  离线部署完成！启动方式："
echo "    1) 双击桌面图标「Jetson 产测上位机」"
echo "    2) 或执行: sudo bash $DIR/start_tester.sh"
echo "=================================================="
