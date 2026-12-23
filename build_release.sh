#!/usr/bin/env bash
# 一键构建可纯离线分发的完整发布包（含 offline_packages 离线依赖包、GUI 安装器与 .deb 安装包）
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
DEFAULT_VER="$(cat "$DIR/VERSION" 2>/dev/null | tr -d '[:space:]' || echo '1.0.0')"
VERSION="${1:-$DEFAULT_VER}"
OUT_DIR="$DIR/dist"
PKG_NAME="jetson-factory-tester_${VERSION}_offline"

mkdir -p "$OUT_DIR" "$DIR/assets" "$DIR/logs" "$DIR/offline_packages" "$DIR/backups"

BASE_NAME="$(basename "$DIR")"
echo ">>> [1/2] 构建完整离线分发包: $OUT_DIR/${PKG_NAME}.tar.gz"
tar -czf "$OUT_DIR/${PKG_NAME}.tar.gz" \
    --exclude="${BASE_NAME}/dist" \
    --exclude="${BASE_NAME}/logs/*" \
    --exclude="${BASE_NAME}/backups/*" \
    --exclude="__pycache__" \
    --exclude="*.pyc" \
    -C "$(dirname "$DIR")" "$BASE_NAME"

echo "✅ 已生成完整离线包: $OUT_DIR/${PKG_NAME}.tar.gz"

if command -v dpkg-deb >/dev/null 2>&1; then
    echo ">>> [2/2] 构建标准 Debian 安装包 (.deb)..."
    STAGE="/tmp/${PKG_NAME}_deb"
    rm -rf "$STAGE"
    mkdir -p "$STAGE/DEBIAN" "$STAGE/opt/jetson_factory_tester" "$STAGE/usr/local/bin" "$STAGE/usr/share/applications"

    cp -r "$DIR/app" "$DIR/web" "$DIR/profiles" "$DIR/templates" "$DIR/assets" "$DIR/offline_packages" \
          "$DIR/server.py" "$DIR/desktop_app.py" "$DIR/VERSION" "$DIR/update_config.json" "$DIR/branding.json" \
          "$DIR/start_tester.sh" "$DIR/install.sh" "$DIR/gui_install.sh" \
          "$DIR/README.md" "$STAGE/opt/jetson_factory_tester/"
    mkdir -p "$STAGE/opt/jetson_factory_tester/logs" "$STAGE/opt/jetson_factory_tester/backups"
    chmod +x "$STAGE/opt/jetson_factory_tester/"*.sh "$STAGE/opt/jetson_factory_tester/server.py" \
             "$STAGE/opt/jetson_factory_tester/desktop_app.py" \
             "$STAGE/opt/jetson_factory_tester/assets/stress_bins/"* 2>/dev/null || true

    cat > "$STAGE/usr/local/bin/jetson-factory-tester" <<'EOF'
#!/usr/bin/env bash
exec sudo bash /opt/jetson_factory_tester/start_tester.sh "$@"
EOF
    chmod +x "$STAGE/usr/local/bin/jetson-factory-tester"

    cat > "$STAGE/usr/share/applications/jetson-factory-tester.desktop" <<'EOF'
[Desktop Entry]
Version=1.0
Type=Application
Name=Jetson 产测上位机
Comment=Jetson 多型号离线自动化量产测试平台
Exec=bash /opt/jetson_factory_tester/gui_install.sh
Icon=utilities-system-monitor
Terminal=false
Categories=Utility;Development;
EOF

    # 安装后自动执行离线依赖安装（postinst）
    cat > "$STAGE/DEBIAN/postinst" <<'EOF'
#!/usr/bin/env bash
set -e
echo ">>> Jetson 产测上位机已安装到 /opt/jetson_factory_tester"
echo ">>> 可在桌面应用菜单打开「Jetson 产测上位机」，或执行: jetson-factory-tester"
EOF
    chmod 0755 "$STAGE/DEBIAN/postinst"

    cat > "$STAGE/DEBIAN/control" <<EOF
Package: jetson-factory-tester
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: all
Depends: python3
Maintainer: Mscape Test Team
Description: Jetson Multi-Model Offline Production Test Suite (GUI + 12 Hardware Modules + Online Update)
EOF

    dpkg-deb --build "$STAGE" "$OUT_DIR/${PKG_NAME}_all.deb"
    rm -rf "$STAGE"
    echo "✅ 已生成 .deb 安装包: $OUT_DIR/${PKG_NAME}_all.deb"
    echo "   目标机离线安装命令: sudo dpkg -i ${PKG_NAME}_all.deb && jetson-factory-tester"
else
    echo ">>> 未检测到 dpkg-deb，跳过 .deb 构建。"
fi
