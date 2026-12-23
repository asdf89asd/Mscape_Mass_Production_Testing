#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在 Windows（或任意系统）上零依赖一键构建标准 Jetson Debian (.deb) 离线安装包！

特性：
- 纯 Python 标准库实现标准 Debian ar + tar.gz 封装，无需 WSL、Docker 或 Linux 环境
- 自动转换所有文本/脚本为 Linux LF 换行符并设置正确的可执行权限 (0755)
- 内置 systemd 开机自启后台服务 (jetson-factory-tester.service)，产线工人点击桌面图标免输密码直达上位机
- 内置 offline_packages/ 离线依赖包，安装 .deb 后首次启动自动静默离线安装全部测试依赖
- 同时产出标准 .tar.gz 绿色包，方便灵活分发
"""

import io
import os
import sys
import tarfile
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DIST_DIR = os.path.join(BASE_DIR, "dist")
TEXT_EXTS = (".py", ".sh", ".json", ".html", ".css", ".js", ".md", ".desktop", ".service", ".txt")
EXEC_EXTS = (".sh",)

SYSTEMD_SERVICE = """[Unit]
Description=Jetson Multi-Model Factory Tester Service
After=network-online.target graphical.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/jetson_factory_tester
UnsetEnvironment=PYTHONHOME CONDA_PREFIX CONDA_DEFAULT_ENV VIRTUAL_ENV
ExecStart=/usr/bin/env -u PYTHONHOME /usr/bin/python3 /opt/jetson_factory_tester/server.py --host 0.0.0.0 --port 8686
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
"""

DESKTOP_ENTRY = """[Desktop Entry]
Version=1.0
Type=Application
Name=Jetson 产测上位机
Comment=Jetson 多型号自动化量产测试平台（免密码直达）
Exec=/usr/local/bin/jetson-factory-tester
Icon=utilities-system-monitor
Terminal=false
Categories=Utility;
"""

CLI_LAUNCHER = """#!/usr/bin/env bash
# 全环境通用桌面/CLI 启动器（参照系统问题排查上位机兼容实践）：
# 1. 隔离 Conda / venv (unset PYTHONHOME)，优先使用系统 /usr/bin/python3 以保证 GTK3/WebKit2 与 apt 依赖可用；
# 2. 兼容 sudo 启动时自动承接原用户 XAUTHORITY；
# 3. 兼容 Wayland 桌面环境回退 XWayland (GDK_BACKEND=x11 / QT_QPA_PLATFORM=xcb)；
# 4. 兼容 Ubuntu 18.04 / 20.04 / 22.04 / 24.04 及 Python 3.6 ~ 3.14。
set -e

if ! systemctl is-active --quiet jetson-factory-tester.service 2>/dev/null; then
    if command -v pkexec >/dev/null 2>&1 && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
        pkexec systemctl start jetson-factory-tester.service || true
    else
        sudo systemctl start jetson-factory-tester.service || sudo bash /opt/jetson_factory_tester/start_tester.sh --daemon
    fi
fi

# 兼容 sudo 执行时自动承接原用户的 XAUTHORITY
if [[ -n "${DISPLAY:-}" && -z "${XAUTHORITY:-}" && -n "${SUDO_USER:-}" ]]; then
    SUDO_UID_VAL="$(id -u "$SUDO_USER" 2>/dev/null || true)"
    SUDO_HOME_VAL="$(eval echo "~$SUDO_USER" 2>/dev/null || true)"
    for xauth_cand in "/run/user/${SUDO_UID_VAL}/gdm/Xauthority" "${SUDO_HOME_VAL}/.Xauthority"; do
        if [[ -r "$xauth_cand" ]]; then
            export XAUTHORITY="$xauth_cand"
            break
        fi
    done
fi

# Wayland 兼容处理：若同时存在 XWayland 且未显式指定后端，优先稳定使用 x11/xcb 防止 WebKit2/Qt 白屏
if [[ -n "${WAYLAND_DISPLAY:-}" && -n "${DISPLAY:-}" ]]; then
    export GDK_BACKEND="${GDK_BACKEND:-x11}"
    export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-xcb}"
fi

echo "Jetson 产测上位机已运行: http://127.0.0.1:8686"

if [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
    if [[ -x /usr/bin/python3 ]]; then
        exec env -u PYTHONHOME -u CONDA_PREFIX /usr/bin/python3 /opt/jetson_factory_tester/desktop_app.py http://127.0.0.1:8686
    fi
    for py in python3 python3.12 python3.11 python3.10 python3.9 python3.8 python3.7 python3.6; do
        if command -v "$py" >/dev/null 2>&1; then
            exec env -u PYTHONHOME "$py" /opt/jetson_factory_tester/desktop_app.py http://127.0.0.1:8686
        fi
    done
fi
"""

POSTINST_SCRIPT = """#!/usr/bin/env bash
set -e

mkdir -p /opt/jetson_factory_tester/logs /opt/jetson_factory_tester/assets /opt/jetson_factory_tester/backups
chmod +x /opt/jetson_factory_tester/*.sh /opt/jetson_factory_tester/server.py /opt/jetson_factory_tester/desktop_app.py /opt/jetson_factory_tester/assets/stress_bins/* /usr/local/bin/jetson-factory-tester 2>/dev/null || true

# 开启 systemd-journald 磁盘持久化，确保突然断电/重启后仍可通过 journalctl -b -1 追溯崩溃前内核与系统日志
mkdir -p /var/log/journal 2>/dev/null || true
systemd-tmpfiles --create --prefix /var/log/journal 2>/dev/null || true
systemctl kill -s SIGUSR1 systemd-journald 2>/dev/null || true

# 停止旧版手动启动在 /home/*/jetson_factory_tester 的实例，避免 8686 端口冲突
for pidfile in /home/*/jetson_factory_tester/logs/server.pid; do
    if [[ -f "$pidfile" ]]; then
        kill "$(cat "$pidfile" 2>/dev/null || true)" 2>/dev/null || true
    fi
done

# 启用并立即启动 systemd 常驻服务（开机自启 + 自动后台离线装依赖）
if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
    systemctl enable jetson-factory-tester.service || true
    systemctl restart jetson-factory-tester.service || true
fi

# 自动为所有桌面用户创建免密码桌面图标
for uhome in /home/*; do
    [[ -d "$uhome/Desktop" ]] || continue
    uname="$(basename "$uhome")"
    id "$uname" >/dev/null 2>&1 || continue
    target="$uhome/Desktop/Jetson产测上位机.desktop"
    cp /usr/share/applications/jetson-factory-tester.desktop "$target"
    chown "$uname:$uname" "$target"
    chmod +x "$target"
    su - "$uname" -c "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$(id -u "$uname")/bus gio set '$target' metadata::trusted true" 2>/dev/null || true
done

echo "============================================================"
echo "  ✅ Jetson 产测上位机安装完成！"
echo "  • 后台服务已开机自启，离线依赖将在后台自动完成安装"
echo "  • 产线工人直接双击桌面「Jetson 产测上位机」图标即可使用（免密码）"
echo "  • 局域网访问地址: http://<Jetson-IP>:8686"
echo "============================================================"
exit 0
"""

PRERM_SCRIPT = """#!/usr/bin/env bash
set -e
if [[ "$1" == "remove" || "$1" == "purge" ]]; then
    if command -v systemctl >/dev/null 2>&1; then
        systemctl stop jetson-factory-tester.service 2>/dev/null || true
        systemctl disable jetson-factory-tester.service 2>/dev/null || true
    fi
fi
exit 0
"""


def read_version() -> str:
    vf = os.path.join(BASE_DIR, "VERSION")
    if os.path.isfile(vf):
        with open(vf, "r", encoding="utf-8") as f:
            v = f.read().strip()
            if v:
                return v
    return "1.0.0"


def add_bytes_to_tar(tar: tarfile.TarFile, arcname: str, data: bytes, mode: int = 0o644, mtime: int = 0):
    ti = tarfile.TarInfo(name=arcname)
    ti.size = len(data)
    ti.mode = mode
    ti.uid = 0
    ti.gid = 0
    ti.uname = "root"
    ti.gname = "root"
    ti.mtime = mtime or int(time.time())
    tar.addfile(ti, io.BytesIO(data))


def add_dir_to_tar(tar: tarfile.TarFile, arcname: str, mode: int = 0o755, mtime: int = 0):
    ti = tarfile.TarInfo(name=arcname)
    ti.type = tarfile.DIRTYPE
    ti.mode = mode
    ti.uid = 0
    ti.gid = 0
    ti.uname = "root"
    ti.gname = "root"
    ti.mtime = mtime or int(time.time())
    tar.addfile(ti)


def _ar_member(name: str, data: bytes, mtime: int) -> bytes:
    header = f"{name:<16}{mtime:<12}{'0':<6}{'0':<6}{'100644':<8}{len(data):<10}`\n".encode("ascii")
    assert len(header) == 60
    pad = b"\n" if len(data) % 2 == 1 else b""
    return header + data + pad


def build_deb(version: str) -> str:
    os.makedirs(DIST_DIR, exist_ok=True)
    now = int(time.time())

    # 1. 构建 data.tar.gz
    data_buf = io.BytesIO()
    installed_bytes = 0
    include_roots = [
        "app", "web", "profiles", "templates", "assets", "offline_packages",
        "server.py", "desktop_app.py", "VERSION", "update_config.json", "branding.json",
        "start_tester.sh", "install.sh", "gui_install.sh", "README.md",
    ]

    with tarfile.open(fileobj=data_buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tar:
        for d in (
            "./opt",
            "./opt/jetson_factory_tester",
            "./opt/jetson_factory_tester/logs",
            "./opt/jetson_factory_tester/assets",
            "./opt/jetson_factory_tester/backups",
            "./etc",
            "./etc/mscape-tools.d",
            "./etc/systemd",
            "./etc/systemd/system",
            "./usr",
            "./usr/local",
            "./usr/local/bin",
            "./usr/share",
            "./usr/share/applications",
        ):
            add_dir_to_tar(tar, d, 0o755, now)

        # 添加项目源码与离线依赖包
        for entry in include_roots:
            src = os.path.join(BASE_DIR, entry)
            if not os.path.exists(src):
                continue
            if os.path.isfile(src):
                with open(src, "rb") as f:
                    raw = f.read()
                if entry.endswith(TEXT_EXTS) or entry == "VERSION":
                    raw = raw.replace(b"\r\n", b"\n")
                mode = 0o755 if (entry.endswith(EXEC_EXTS) or entry in ("server.py", "desktop_app.py")) else 0o644
                add_bytes_to_tar(tar, f"./opt/jetson_factory_tester/{entry}", raw, mode=mode, mtime=now)
                installed_bytes += len(raw)
            else:
                for root, dirs, files in os.walk(src):
                    dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", ".history"))
                    rel_dir = os.path.relpath(root, BASE_DIR).replace("\\", "/")
                    add_dir_to_tar(tar, f"./opt/jetson_factory_tester/{rel_dir}", 0o755, now)
                    for fn in sorted(files):
                        if fn.endswith(".pyc"):
                            continue
                        fpath = os.path.join(root, fn)
                        rel_file = os.path.relpath(fpath, BASE_DIR).replace("\\", "/")
                        with open(fpath, "rb") as f:
                            raw = f.read()
                        if fn.endswith(TEXT_EXTS):
                            raw = raw.replace(b"\r\n", b"\n")
                        mode = 0o755 if (fn.endswith(EXEC_EXTS) or "stress_bins/" in rel_file or "app/tools/" in rel_file) else 0o644
                        add_bytes_to_tar(tar, f"./opt/jetson_factory_tester/{rel_file}", raw, mode=mode, mtime=now)
                        installed_bytes += len(raw)

        # 添加 systemd 服务、桌面图标、CLI 命令与 MSCAPE 插件标准清单
        plugin_manifest = (
            '{\n'
            '  "schema_version": 1,\n'
            '  "package_name": "jetson-factory-tester",\n'
            '  "display_name": "量产测试上位机",\n'
            '  "category": "量产测试",\n'
            '  "description": "板端整机外设与接口产线自动化量产测试平台",\n'
            f'  "version": "{version}",\n'
            '  "service_name": "jetson-factory-tester.service",\n'
            '  "web_port": 8686,\n'
            '  "web_path": "/",\n'
            '  "health_endpoint": "/api/health",\n'
            '  "remote_install_dir": "/opt/jetson_factory_tester",\n'
            '  "desktop_cmd": "/usr/local/bin/jetson-factory-tester"\n'
            '}\n'
        )
        for arc, text, mode in [
            ("./etc/systemd/system/jetson-factory-tester.service", SYSTEMD_SERVICE, 0o644),
            ("./etc/mscape-tools.d/jetson-factory-tester.json", plugin_manifest, 0o644),
            ("./usr/share/applications/jetson-factory-tester.desktop", DESKTOP_ENTRY, 0o644),
            ("./usr/local/bin/jetson-factory-tester", CLI_LAUNCHER, 0o755),
        ]:
            b = text.replace("\r\n", "\n").encode("utf-8")
            add_bytes_to_tar(tar, arc, b, mode=mode, mtime=now)
            installed_bytes += len(b)

    data_tgz = data_buf.getvalue()

    # 2. 构建 control.tar.gz
    installed_kb = max(1, installed_bytes // 1024)
    control_text = (
        f"Package: jetson-factory-tester\n"
        f"Version: {version}\n"
        f"Section: utils\n"
        f"Priority: optional\n"
        f"Architecture: all\n"
        f"Installed-Size: {installed_kb}\n"
        f"Depends: python3\n"
        f"Maintainer: Mscape Test Team\n"
        f"Description: Jetson Multi-Model Offline Production Test Suite\n"
        f" All-in-one offline hardware test suite for NVIDIA Jetson (Orin/Xavier/Thor).\n"
        f" Includes systemd auto-start, zero-password desktop launcher, offline deb bundles,\n"
        f" 12 hardware test modules, and optional online Update support.\n"
    )

    ctrl_buf = io.BytesIO()
    with tarfile.open(fileobj=ctrl_buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tar:
        add_bytes_to_tar(tar, "./control", control_text.encode("utf-8"), mode=0o644, mtime=now)
        add_bytes_to_tar(tar, "./postinst", POSTINST_SCRIPT.replace("\r\n", "\n").encode("utf-8"), mode=0o755, mtime=now)
        add_bytes_to_tar(tar, "./prerm", PRERM_SCRIPT.replace("\r\n", "\n").encode("utf-8"), mode=0o755, mtime=now)
        add_bytes_to_tar(tar, "./conffiles", b"/opt/jetson_factory_tester/update_config.json\n", mode=0o644, mtime=now)
    ctrl_tgz = ctrl_buf.getvalue()

    # 3. 封装为标准 Debian ar 格式 .deb 文件
    deb_path = os.path.join(DIST_DIR, f"jetson-factory-tester_{version}_offline_all.deb")
    with open(deb_path, "wb") as out:
        out.write(b"!<arch>\n")
        out.write(_ar_member("debian-binary", b"2.0\n", now))
        out.write(_ar_member("control.tar.gz", ctrl_tgz, now))
        out.write(_ar_member("data.tar.gz", data_tgz, now))

    return deb_path


def main():
    version = sys.argv[1].strip() if len(sys.argv) > 1 else read_version()
    print(f">>> 开始在本地构建 Jetson 单文件离线安装包 (.deb), 版本: v{version}")
    deb_path = build_deb(version)
    size_mb = os.path.getsize(deb_path) / (1024 * 1024)
    print("\n[OK] 构建成功！")
    print("   输出文件: {} ({:.2f} MB)".format(deb_path, size_mb))
    print("\n>>> 产线交付方式（仅需拷贝这 1 个 .deb 文件到 Jetson）：")
    print("    1) 命令行安装: sudo dpkg -i {}".format(os.path.basename(deb_path)))
    print("    2) 或在 Jetson 桌面直接双击该 .deb 使用「软件安装」打开点击安装")
    print("    3) 安装完成后桌面自动出现「Jetson 产测上位机」图标，开机自启，工人点击免密码直接使用！")


if __name__ == "__main__":
    main()
