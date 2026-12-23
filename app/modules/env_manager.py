#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""环境管理模块：
- 检测当前 Jetson 的 Ubuntu 版本、架构、联网状态及 12 项产测环境依赖就绪情况
- 完全离线一键安装测试环境（自动匹配 offline_packages/ubuntu<ver>_<arch>/ 及历史 tar.gz 离线包）
- 在联网 Jetson 上一键采集/生成当前 Ubuntu 版本的离线 .deb 包集合
- 联网状态下支持：在线 apt 补装/更新测试工具 + 上位机软件在线检查更新与原地升级（保留 profiles/logs）
- 也支持在纯离线环境下通过导入本地 .tar.gz 升级包完成上位机升级
"""

import glob
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from ..utils import BASE_DIR, LOG_BUS, read_text, run_cmd, ts_file, ts_now

OFFLINE_DIR = os.path.join(BASE_DIR, "offline_packages")
VERSION_FILE = os.path.join(BASE_DIR, "VERSION")
UPDATE_CFG_FILE = os.path.join(BASE_DIR, "update_config.json")
BRANDING_FILE = os.path.join(BASE_DIR, "branding.json")
BACKUP_DIR = os.path.join(BASE_DIR, "backups")

os.makedirs(OFFLINE_DIR, exist_ok=True)
os.makedirs(BACKUP_DIR, exist_ok=True)

_ENV_LOCK = threading.Lock()
_ENV_TASK_STATE: Dict[str, Any] = {
    "running": False,
    "action": "",
    "progress": 0,
    "message": "空闲",
    "last_ok": None,
    "finished_at": "",
}

# 离线采集与在线安装的标准产测依赖包列表
CORE_APT_PACKAGES = [
    "python3-serial",
    "python3-spidev",
    "python3-can",
    "can-utils",
    "i2c-tools",
    "iperf3",
    "stress",
    "ethtool",
    "gpiod",
    "alsa-utils",
    "usbutils",
    "pciutils",
    "curl",
    "unzip",
]

# 依赖体检项定义
ENV_CHECK_ITEMS = [
    {"id": "python3", "kind": "cmd", "name": "python3", "module": "核心运行环境", "required": True, "fallback": ""},
    {"id": "pyserial", "kind": "py", "name": "serial", "module": "(2) COM口 485/232", "required": True, "fallback": ""},
    {"id": "spidev", "kind": "py", "name": "spidev", "module": "(3) SPI 传感器", "required": False, "fallback": "内置原生 ioctl 驱动可用"},
    {"id": "python_can", "kind": "py", "name": "can", "module": "(5) CAN/CANFD", "required": False, "fallback": "内置原生 SocketCAN 可用"},
    {"id": "can_utils", "kind": "cmd", "name": "candump", "module": "(5) CAN 命令行辅助", "required": False, "fallback": "内置 SocketCAN 可用"},
    {"id": "i2c_tools", "kind": "cmd", "name": "i2cdetect", "module": "(4) I2C 总线扫描", "required": True, "fallback": ""},
    {"id": "luma_oled", "kind": "py", "name": "luma.oled", "module": "(4) OLED 字符渲染", "required": False, "fallback": "内置原生 SSD1306 驱动可用"},
    {"id": "iperf3", "kind": "cmd", "name": "iperf3", "module": "(11)(12) ETH/WiFi 打流", "required": True, "fallback": ""},
    {"id": "stress", "kind": "cmd", "name": "stress", "module": "(6) CPU 全核压测", "required": False, "fallback": "内置 Python 多核满载兜底"},
    {"id": "ethtool", "kind": "cmd", "name": "ethtool", "module": "(8)(11) 网口 Link/速率", "required": True, "fallback": ""},
    {"id": "nmcli", "kind": "cmd", "name": "nmcli", "module": "(12) WiFi 扫描与连接", "required": True, "fallback": ""},
    {"id": "gpiod", "kind": "cmd", "name": "gpiodetect", "module": "(1) GPIO 芯片检测", "required": False, "fallback": "sysfs/debugfs 可用"},
    {"id": "audio_alsa", "kind": "cmd", "name": "aplay", "module": "(10) 扬声器 ALSA", "required": True, "fallback": ""},
    {"id": "audio_pulse", "kind": "cmd", "name": "pactl", "module": "(10) 音量与 Sink 调节", "required": False, "fallback": "amixer 兜底"},
    {"id": "gst", "kind": "cmd", "name": "gst-launch-1.0", "module": "(10) 音频/视频流播放", "required": False, "fallback": "paplay / aplay 可用"},
    {"id": "usbutils", "kind": "cmd", "name": "lsusb", "module": "(9) USB 实时监控", "required": True, "fallback": ""},
    {"id": "pciutils", "kind": "cmd", "name": "lspci", "module": "(8) PCIe 硬件识别", "required": True, "fallback": ""},
    {"id": "realsense", "kind": "cmd", "name": "realsense-viewer", "module": "(6) D435 相机测试", "required": False, "fallback": "按需安装 librealsense2-utils"},
]


def get_app_version() -> str:
    return read_text(VERSION_FILE, "1.0.2").splitlines()[0].strip()


def get_deb_package_info() -> Dict[str, str]:
    """实时查询本机已安装的 jetson-factory-tester DEB 包版本与状态。"""
    r = run_cmd("dpkg-query -W -f='${Package}|${Version}|${Status}' jetson-factory-tester 2>/dev/null", timeout=3)
    if r.returncode == 0 and "|" in r.stdout:
        parts = r.stdout.strip().split("|")
        return {
            "installed": "installed" in (parts[2] if len(parts) > 2 else ""),
            "package": parts[0],
            "version": parts[1] if len(parts) > 1 else get_app_version(),
            "status": parts[2] if len(parts) > 2 else "installed",
        }
    return {
        "installed": False,
        "package": "jetson-factory-tester",
        "version": get_app_version(),
        "status": "源码/绿色目录运行",
    }


def load_branding() -> Dict[str, Any]:
    default = {
        "app_title": "Jetson 产测上位机",
        "app_subtitle": "自动化量产测试系统",
        "company_name": "Mscape Test Suite",
        "logo_path": "/logo.svg",
        "show_logo": True,
        "show_subtitle": True,
    }
    if os.path.isfile(BRANDING_FILE):
        try:
            with open(BRANDING_FILE, "r", encoding="utf-8") as f:
                default.update(json.load(f))
        except Exception:
            pass
    return default


def save_branding(cfg: Dict[str, Any]) -> Dict[str, Any]:
    cur = load_branding()
    for k in ("app_title", "app_subtitle", "company_name", "logo_path", "show_logo", "show_subtitle"):
        if k in cfg:
            cur[k] = cfg[k]
    with open(BRANDING_FILE, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
    return cur


def save_custom_logo(data_url: str, filename: str = "custom_logo.png") -> Dict[str, Any]:
    """接收前端上传的 base64 DataURL 图片保存到 web/custom_logo.<ext> 并更新 branding.json。"""
    import base64
    from ..utils import WEB_DIR

    if "," not in (data_url or ""):
        raise ValueError("无效的图片数据格式")
    header, b64 = data_url.split(",", 1)
    ext = ".png"
    low = header.lower() + " " + (filename or "").lower()
    if "svg" in low:
        ext = ".svg"
    elif "jpeg" in low or "jpg" in low:
        ext = ".jpg"
    elif "webp" in low:
        ext = ".webp"
    raw = base64.b64decode(b64)
    if len(raw) > 5 * 1024 * 1024:
        raise ValueError("Logo 文件不能超过 5MB")
    target_name = f"custom_logo{ext}"
    target_path = os.path.join(WEB_DIR, target_name)
    with open(target_path, "wb") as f:
        f.write(raw)
    branding = save_branding({"logo_path": f"/{target_name}?t={int(time.time())}", "show_logo": True})
    LOG_BUS.log("branding", f"已更新自定义 Logo: {target_name} ({len(raw)} bytes)", "PASS")
    return {"ok": True, "branding": branding}


def load_update_config() -> Dict[str, Any]:
    default = {
        "update_mode": "http",
        "manifest_url": "",
        "git_repo": "",
        "git_branch": "main",
        "auto_check_on_online": True,
        "last_checked": "",
        "last_updated": "",
    }
    if os.path.isfile(UPDATE_CFG_FILE):
        try:
            with open(UPDATE_CFG_FILE, "r", encoding="utf-8") as f:
                default.update(json.load(f))
        except Exception:
            pass
    return default


def save_update_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    cur = load_update_config()
    cur.update({k: v for k, v in cfg.items() if k in cur})
    with open(UPDATE_CFG_FILE, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
    return cur


def get_distro_key() -> Dict[str, str]:
    """返回当前系统标识，例如 ubuntu24.04_arm64 / ubuntu22.04_arm64。"""
    os_rel = read_text("/etc/os-release")
    ver_id = "unknown"
    codename = ""
    pretty = ""
    for ln in os_rel.splitlines():
        if ln.startswith("VERSION_ID="):
            ver_id = ln.split("=", 1)[1].strip().strip('"')
        elif ln.startswith("VERSION_CODENAME="):
            codename = ln.split("=", 1)[1].strip().strip('"')
        elif ln.startswith("PRETTY_NAME="):
            pretty = ln.split("=", 1)[1].strip().strip('"')
    mach = platform.machine().lower()
    arch = "arm64" if mach in ("aarch64", "arm64") else mach
    return {
        "version_id": ver_id,
        "codename": codename,
        "pretty": pretty or f"Ubuntu {ver_id}",
        "arch": arch,
        "distro_key": f"ubuntu{ver_id}_{arch}",
    }


def check_internet(timeout: float = 2.0) -> Dict[str, Any]:
    """快速检测当前是否连通外网（TCP 探活，不依赖 ICMP 权限）。"""
    probes = [
        ("223.5.5.5", 53, "AliDNS"),
        ("114.114.114.114", 53, "114DNS"),
        ("1.1.1.1", 53, "Cloudflare"),
    ]
    for host, port, label in probes:
        t0 = time.perf_counter()
        try:
            with socket.create_connection((host, port), timeout=timeout):
                ms = round((time.perf_counter() - t0) * 1000, 1)
                return {"online": True, "probe": f"{label} ({host})", "latency_ms": ms}
        except OSError:
            continue
    return {"online": False, "probe": "离线模式", "latency_ms": None}


def list_offline_bundles() -> List[Dict[str, Any]]:
    """扫描 offline_packages/ 下所有可用的离线环境包目录。"""
    bundles = []
    if not os.path.isdir(OFFLINE_DIR):
        return bundles
    for name in sorted(os.listdir(OFFLINE_DIR)):
        full = os.path.join(OFFLINE_DIR, name)
        if not os.path.isdir(full):
            continue
        debs = sorted(glob.glob(os.path.join(full, "*.deb")))
        tars = sorted(glob.glob(os.path.join(full, "*.tar.gz")))
        total_mb = round(sum(os.path.getsize(p) for p in debs + tars) / (1024 * 1024), 2)
        bundles.append({
            "name": name,
            "path": full,
            "deb_count": len(debs),
            "tar_count": len(tars),
            "size_mb": total_mb,
            "debs": [os.path.basename(p) for p in debs[:30]],
        })
    return bundles


def get_env_status(check_net: bool = True) -> Dict[str, Any]:
    """返回完整环境体检报告、本地离线包信息、联网状态与后台任务进度。"""
    distro = get_distro_key()
    net = check_internet() if check_net else {"online": False, "probe": "未检测", "latency_ms": None}
    bundles = list_offline_bundles()
    matched_bundle = next((b for b in bundles if b["name"] == distro["distro_key"]), None)

    checks = []
    ready_cnt = 0
    missing_req = 0
    for item in ENV_CHECK_ITEMS:
        installed = False
        detail = ""
        if item["kind"] == "cmd":
            path = shutil.which(item["name"])
            installed = path is not None
            detail = path or (item["fallback"] if item["fallback"] else "未安装")
        else:
            try:
                __import__(item["name"])
                installed = True
                detail = "已安装"
            except ImportError:
                installed = False
                detail = item["fallback"] if item["fallback"] else "未安装"

        if installed:
            status = "OK"
            ready_cnt += 1
        elif item["fallback"]:
            status = "FALLBACK"
            ready_cnt += 1
        else:
            status = "MISSING"
            if item["required"]:
                missing_req += 1

        checks.append({
            **item,
            "installed": installed,
            "status": status,
            "detail": detail,
        })

    with _ENV_LOCK:
        task_copy = dict(_ENV_TASK_STATE)

    return {
        "app_version": get_app_version(),
        "deb_info": get_deb_package_info(),
        "branding": load_branding(),
        "distro": distro,
        "network": net,
        "update_config": load_update_config(),
        "offline_bundles": bundles,
        "matched_bundle": matched_bundle["name"] if matched_bundle else "",
        "checks": checks,
        "summary": {
            "total": len(checks),
            "ready": ready_cnt,
            "missing_required": missing_req,
            "all_ready": missing_req == 0,
        },
        "task": task_copy,
    }


def _set_task(running: bool, action: str, progress: int, message: str, last_ok: Optional[bool] = None):
    with _ENV_LOCK:
        _ENV_TASK_STATE["running"] = running
        _ENV_TASK_STATE["action"] = action
        _ENV_TASK_STATE["progress"] = progress
        _ENV_TASK_STATE["message"] = message
        if last_ok is not None:
            _ENV_TASK_STATE["last_ok"] = last_ok
        if not running:
            _ENV_TASK_STATE["finished_at"] = ts_now()


def start_offline_install(bundle_name: str = "") -> Dict[str, Any]:
    """后台执行完全离线的测试环境安装（无需联网）。"""
    with _ENV_LOCK:
        if _ENV_TASK_STATE["running"]:
            return {"ok": False, "error": f"已有环境任务正在执行: {_ENV_TASK_STATE['action']}"}

    distro = get_distro_key()
    target_name = bundle_name.strip() or distro["distro_key"]
    target_dir = os.path.join(OFFLINE_DIR, target_name)
    common_dir = os.path.join(OFFLINE_DIR, "common_all")

    def _worker():
        _set_task(True, "offline_install", 10, f"开始离线安装环境包 ({target_name})...")
        LOG_BUS.log("env", f"====== 开始离线环境安装: {target_name} ======")
        try:
            deb_files: List[str] = []
            tar_files: List[str] = []
            for d in (target_dir, common_dir):
                if os.path.isdir(d):
                    deb_files.extend(sorted(glob.glob(os.path.join(d, "*.deb"))))
                    tar_files.extend(sorted(glob.glob(os.path.join(d, "*.tar.gz"))))

            if not deb_files and not tar_files:
                msg = f"未找到离线包目录或包为空: {target_dir}"
                LOG_BUS.log("env", msg, "FAIL")
                _set_task(False, "offline_install", 100, msg, last_ok=False)
                return

            # 1. 若存在历史离线 tar.gz（如 offline_test_env_jammy_arm64.tar.gz），先解压安装
            for tf in tar_files:
                _set_task(True, "offline_install", 30, f"正在解压离线包 {os.path.basename(tf)}...")
                LOG_BUS.log("env", f"解压并执行离线包: {os.path.basename(tf)}")
                tmp = tempfile.mkdtemp(prefix="offline_env_")
                try:
                    with tarfile.open(tf, "r:gz") as tar:
                        tar.extractall(tmp)
                    scripts = glob.glob(os.path.join(tmp, "**", "install_offline_bundle.sh"), recursive=True)
                    if scripts:
                        r = run_cmd(["bash", scripts[0]], timeout=300)
                        LOG_BUS.log("env", f"离线脚本完成 rc={r.returncode}", "PASS" if r.returncode == 0 else "WARN")
                    else:
                        nested_debs = sorted(glob.glob(os.path.join(tmp, "**", "*.deb"), recursive=True))
                        if nested_debs:
                            run_cmd(["dpkg", "-i", "--force-confold", *nested_debs], timeout=180)
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)

            # 2. 批量离线安装 .deb 包（纯离线 dpkg -i，不联网）
            if deb_files:
                _set_task(True, "offline_install", 65, f"正在离线安装 {len(deb_files)} 个 .deb 依赖包...")
                LOG_BUS.log("env", f"执行离线 dpkg -i 安装 {len(deb_files)} 个 .deb 包...")
                env = os.environ.copy()
                env["DEBIAN_FRONTEND"] = "noninteractive"
                r = run_cmd(["dpkg", "-i", "--force-confold", "--skip-same-version", *deb_files], timeout=240, env=env)
                if r.returncode != 0:
                    # 离线尝试配置未配置完成的包
                    LOG_BUS.log("env", f"首次 dpkg 返回 {r.returncode}，尝试 dpkg --configure -a", "WARN")
                    run_cmd(["dpkg", "--configure", "-a"], timeout=120, env=env)
                    r2 = run_cmd(["dpkg", "-i", "--force-confold", *deb_files], timeout=180, env=env)
                    if r2.stdout:
                        LOG_BUS.log("env", r2.stdout.splitlines()[-1])
                    if r2.returncode != 0 and r2.stderr:
                        LOG_BUS.log("env", f"dpkg 警告: {r2.stderr.strip()[:300]}", "WARN")
                else:
                    LOG_BUS.log("env", f"全部 {len(deb_files)} 个离线 .deb 包安装成功！", "PASS")

            _set_task(True, "offline_install", 92, "校验已安装的测试工具与 Python 模块...")
            st = get_env_status(check_net=False)
            msg = f"离线安装完成！环境就绪 {st['summary']['ready']}/{st['summary']['total']} 项"
            ok = st["summary"]["missing_required"] == 0
            LOG_BUS.log("env", msg, "PASS" if ok else "WARN")
            _set_task(False, "offline_install", 100, msg, last_ok=ok)
        except Exception as e:
            LOG_BUS.log("env", f"离线安装异常: {e}", "FAIL")
            _set_task(False, "offline_install", 100, f"离线安装失败: {e}", last_ok=False)

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "bundle": target_name}


def start_collect_offline_packages(packages: Optional[List[str]] = None) -> Dict[str, Any]:
    """在联网 Jetson 上自动下载当前 Ubuntu 版本的全部核心 .deb 及其直接依赖，生成离线环境包目录。"""
    with _ENV_LOCK:
        if _ENV_TASK_STATE["running"]:
            return {"ok": False, "error": f"已有环境任务正在执行: {_ENV_TASK_STATE['action']}"}

    net = check_internet()
    if not net["online"]:
        return {"ok": False, "error": "当前未联网，无法采集离线包；请在联网机器上执行采集"}

    pkg_list = packages or list(CORE_APT_PACKAGES)
    distro = get_distro_key()
    out_dir = os.path.join(OFFLINE_DIR, distro["distro_key"])

    def _worker():
        _set_task(True, "collect_offline", 10, f"正在刷新 apt 索引并采集 {distro['distro_key']} 离线包...")
        LOG_BUS.log("env", f"开始为 {distro['distro_key']} 采集离线 .deb 依赖包...")
        os.makedirs(out_dir, exist_ok=True)
        try:
            run_cmd(["apt-get", "update", "-qq"], timeout=120)
            _set_task(True, "collect_offline", 30, "解析核心测试包及其非基础依赖...")

            # 解析所有包的候选依赖（排除 libc/gcc/systemd 等系统必带基础库，保持离线包轻量且纯净）
            base_skip = {
                "libc6", "libgcc-s1", "libstdc++6", "zlib1g", "debconf", "dpkg",
                "perl-base", "python3", "python3-minimal", "base-files", "bash",
                "init-system-helpers", "adduser", "systemd", "libsystemd0",
            }
            resolved = set(pkg_list)
            r_dep = run_cmd(
                ["apt-cache", "depends", "--recurse", "--no-recommends", "--no-suggests",
                 "--no-conflicts", "--no-breaks", "--no-replaces", "--no-enhances", *pkg_list],
                timeout=60,
            )
            for ln in r_dep.stdout.splitlines():
                ln = ln.strip()
                if ln.startswith("Depends:"):
                    dep = ln.split(":", 1)[1].strip()
                    if dep and not dep.startswith("<") and dep not in base_skip:
                        # 仅保留与这些工具紧密相关的库与 python3 模块
                        if dep.startswith(("python3-", "libiperf", "libi2c", "libgpiod", "libsocketcan", "libasound", "libfftw")):
                            resolved.add(dep)

            sorted_pkgs = sorted(resolved)
            _set_task(True, "collect_offline", 55, f"开始下载 {len(sorted_pkgs)} 个 .deb 包到 {distro['distro_key']}...")
            LOG_BUS.log("env", f"准备下载 {len(sorted_pkgs)} 个离线包: {', '.join(sorted_pkgs)}")

            downloaded = 0
            failed = []
            for idx, pkg in enumerate(sorted_pkgs, 1):
                r_dl = run_cmd(["apt-get", "download", pkg], cwd=out_dir, timeout=60)
                if r_dl.returncode == 0:
                    downloaded += 1
                else:
                    failed.append(pkg)
                pct = 55 + int(40 * idx / max(1, len(sorted_pkgs)))
                _set_task(True, "collect_offline", pct, f"下载中 ({idx}/{len(sorted_pkgs)}): {pkg}")

            debs = sorted(os.path.basename(p) for p in glob.glob(os.path.join(out_dir, "*.deb")))
            manifest = {
                "distro": distro,
                "collected_at": ts_now(),
                "packages": sorted_pkgs,
                "failed": failed,
                "files": debs,
            }
            with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False, indent=2)

            msg = f"离线包采集完成！目录 {distro['distro_key']} 共 {len(debs)} 个 .deb" + (f" (跳过 {len(failed)} 个)" if failed else "")
            LOG_BUS.log("env", msg, "PASS")
            _set_task(False, "collect_offline", 100, msg, last_ok=True)
        except Exception as e:
            LOG_BUS.log("env", f"离线包采集异常: {e}", "FAIL")
            _set_task(False, "collect_offline", 100, f"采集失败: {e}", last_ok=False)

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "target_dir": out_dir}


def start_online_env_update() -> Dict[str, Any]:
    """联网状态下通过 apt-get update 在线更新/补齐产测环境依赖。"""
    with _ENV_LOCK:
        if _ENV_TASK_STATE["running"]:
            return {"ok": False, "error": f"已有环境任务正在执行: {_ENV_TASK_STATE['action']}"}
    if not check_internet()["online"]:
        return {"ok": False, "error": "当前未联网，请使用「一键离线安装测试环境」"}

    def _worker():
        _set_task(True, "online_env_update", 15, "联网执行 apt-get update...")
        LOG_BUS.log("env", "开始联网更新测试环境依赖 (apt-get update + install)...")
        env = os.environ.copy()
        env["DEBIAN_FRONTEND"] = "noninteractive"
        try:
            r1 = run_cmd(["apt-get", "update", "-qq"], timeout=120, env=env)
            if r1.returncode != 0:
                LOG_BUS.log("env", f"apt-get update 警告: {r1.stderr.strip()[:200]}", "WARN")
            _set_task(True, "online_env_update", 50, "正在在线安装/更新核心产测工具包...")
            r2 = run_cmd(["apt-get", "install", "-y", "--no-install-recommends", *CORE_APT_PACKAGES], timeout=300, env=env)
            ok = r2.returncode == 0
            msg = "在线测试环境依赖更新成功！" if ok else f"部分包更新失败: {r2.stderr.strip()[:200]}"
            LOG_BUS.log("env", msg, "PASS" if ok else "FAIL")
            _set_task(False, "online_env_update", 100, msg, last_ok=ok)
        except Exception as e:
            LOG_BUS.log("env", f"在线更新环境异常: {e}", "FAIL")
            _set_task(False, "online_env_update", 100, f"在线更新失败: {e}", last_ok=False)

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True}


# ==================== 上位机软件更新（联网检查 Update + 本地离线升级包） ====================
def _parse_ver(v: str) -> Tuple[int, ...]:
    nums = []
    for part in (v or "0").strip().lstrip("v").split("."):
        try:
            nums.append(int(part))
        except ValueError:
            nums.append(0)
    return tuple(nums)


def check_app_update(cfg_override: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """联网检查上位机是否有新版本（支持 HTTP version.json 清单或 Git 仓库）。"""
    cfg = save_update_config(cfg_override) if cfg_override else load_update_config()
    cur_ver = get_app_version()
    net = check_internet()
    if not net["online"]:
        return {
            "ok": False,
            "online": False,
            "current_version": cur_ver,
            "has_update": False,
            "message": "当前处于离线状态（可直接离线使用，或在联网后检查更新，也可导入本地 .tar.gz 升级包）",
        }

    mode = cfg.get("update_mode", "http")
    cfg["last_checked"] = ts_now()
    save_update_config(cfg)

    if mode == "git":
        if os.path.isdir(os.path.join(BASE_DIR, ".git")):
            branch = cfg.get("git_branch", "main")
            r_fetch = run_cmd(["git", "fetch", "origin", branch], cwd=BASE_DIR, timeout=30)
            if r_fetch.returncode != 0:
                return {"ok": False, "online": True, "current_version": cur_ver, "message": f"git fetch 失败: {r_fetch.stderr.strip()}"}
            r_cnt = run_cmd(["git", "rev-list", f"HEAD..origin/{branch}", "--count"], cwd=BASE_DIR, timeout=10)
            behind = int(r_cnt.stdout.strip() or "0") if r_cnt.stdout.strip().isdigit() else 0
            r_log = run_cmd(["git", "log", f"HEAD..origin/{branch}", "--oneline", "-n", "5"], cwd=BASE_DIR, timeout=10)
            return {
                "ok": True,
                "online": True,
                "mode": "git",
                "current_version": cur_ver,
                "latest_version": f"origin/{branch} (+{behind} commits)" if behind > 0 else cur_ver,
                "has_update": behind > 0,
                "changelog": r_log.stdout.strip() or "已是最新版本",
                "message": f"发现 {behind} 个新提交可更新" if behind > 0 else "当前已是最新版本",
            }
        return {"ok": False, "online": True, "current_version": cur_ver, "message": "当前目录非 Git 仓库，请切换为 HTTP 清单源或使用本地升级包"}

    # HTTP version.json 清单模式
    url = (cfg.get("manifest_url") or "").strip()
    if not url:
        return {
            "ok": True,
            "online": True,
            "mode": "http",
            "current_version": cur_ver,
            "latest_version": cur_ver,
            "has_update": False,
            "message": "已联网！尚未配置在线更新地址 (version.json URL)，配置后即可一键拉取更新；您也可直接更新系统测试依赖或导入本地升级包。",
        }

    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"JetsonFactoryTester/{cur_ver}"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            manifest = json.loads(resp.read().decode("utf-8", errors="replace"))
        latest = str(manifest.get("version", cur_ver)).strip()
        has_upd = _parse_ver(latest) > _parse_ver(cur_ver)
        return {
            "ok": True,
            "online": True,
            "mode": "http",
            "current_version": cur_ver,
            "latest_version": latest,
            "has_update": has_upd,
            "download_url": manifest.get("download_url", ""),
            "changelog": manifest.get("changelog", ""),
            "message": f"发现新版本 v{latest}（当前 v{cur_ver}）" if has_upd else f"当前 v{cur_ver} 已是最新版本",
        }
    except Exception as e:
        return {"ok": False, "online": True, "current_version": cur_ver, "message": f"拉取更新清单失败: {e}"}


def _apply_tarball_update(tar_path: str) -> Tuple[bool, str]:
    """解压升级包并安全覆盖代码文件，严格保留用户 profiles/、logs/、offline_packages/、update_config.json。"""
    preserve = {"profiles", "logs", "offline_packages", "backups", "update_config.json", "branding.json"}
    tmp = tempfile.mkdtemp(prefix="jft_upd_")
    try:
        with tarfile.open(tar_path, "r:gz") as tar:
            tar.extractall(tmp)

        # 找到包含 server.py 的根目录
        src_root = None
        for root, _dirs, files in os.walk(tmp):
            if "server.py" in files:
                src_root = root
                break
        if not src_root:
            return False, "升级包格式无效：未找到 server.py"

        # 备份当前核心代码
        bk_path = os.path.join(BACKUP_DIR, f"backup_v{get_app_version()}_{ts_file()}.tar.gz")
        with tarfile.open(bk_path, "w:gz") as bk:
            for item in ("server.py", "VERSION", "app", "web", "install.sh", "start_tester.sh"):
                p = os.path.join(BASE_DIR, item)
                if os.path.exists(p):
                    bk.add(p, arcname=item)

        # 覆盖代码文件；profiles 中仅补充新增模板、不覆盖用户已有型号文件
        for entry in os.listdir(src_root):
            s = os.path.join(src_root, entry)
            d = os.path.join(BASE_DIR, entry)
            if entry in preserve:
                if entry == "profiles" and os.path.isdir(s):
                    os.makedirs(d, exist_ok=True)
                    for pf in os.listdir(s):
                        if not os.path.exists(os.path.join(d, pf)):
                            shutil.copy2(os.path.join(s, pf), os.path.join(d, pf))
                continue
            if os.path.isdir(s):
                if os.path.exists(d):
                    shutil.rmtree(d)
                shutil.copytree(s, d)
            else:
                shutil.copy2(s, d)

        for sh in glob.glob(os.path.join(BASE_DIR, "*.sh")):
            os.chmod(sh, 0o755)

        cfg = load_update_config()
        cfg["last_updated"] = ts_now()
        save_update_config(cfg)
        return True, f"升级成功！当前版本 v{get_app_version()}（已备份旧版至 {os.path.basename(bk_path)}），请点击「重启上位机」生效"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def apply_app_update(req: Dict[str, Any]) -> Dict[str, Any]:
    """执行上位机软件更新（支持 HTTP URL 下载升级 / Git pull / 本地 .tar.gz 离线升级包）。"""
    local_tar = (req.get("local_tar") or "").strip()
    if local_tar:
        if not os.path.isfile(local_tar):
            return {"ok": False, "error": f"升级包文件不存在: {local_tar}"}
        LOG_BUS.log("update", f"开始使用本地升级包升级: {local_tar}")
        ok, msg = _apply_tarball_update(local_tar)
        LOG_BUS.log("update", msg, "PASS" if ok else "FAIL")
        return {"ok": ok, "message": msg, "version": get_app_version()}

    cfg = load_update_config()
    mode = req.get("mode") or cfg.get("update_mode", "http")
    if mode == "git" and os.path.isdir(os.path.join(BASE_DIR, ".git")):
        branch = cfg.get("git_branch", "main")
        r = run_cmd(["git", "pull", "origin", branch], cwd=BASE_DIR, timeout=60)
        ok = r.returncode == 0
        msg = f"Git 更新成功: {r.stdout.strip()}" if ok else f"Git 更新失败: {r.stderr.strip()}"
        LOG_BUS.log("update", msg, "PASS" if ok else "FAIL")
        return {"ok": ok, "message": msg, "version": get_app_version()}

    download_url = (req.get("download_url") or "").strip()
    if not download_url:
        chk = check_app_update()
        download_url = chk.get("download_url", "")
        if not download_url:
            return {"ok": False, "error": chk.get("message", "未获取到可下载的更新包 URL")}

    tmp_tar = os.path.join(tempfile.gettempdir(), f"jft_dl_{ts_file()}.tar.gz")
    try:
        LOG_BUS.log("update", f"正在下载新版本: {download_url}")
        urllib.request.urlretrieve(download_url, tmp_tar)
        ok, msg = _apply_tarball_update(tmp_tar)
        LOG_BUS.log("update", msg, "PASS" if ok else "FAIL")
        return {"ok": ok, "message": msg, "version": get_app_version()}
    except Exception as e:
        return {"ok": False, "error": f"下载或更新失败: {e}"}
    finally:
        if os.path.exists(tmp_tar):
            os.remove(tmp_tar)


def _dpkg_lock_free() -> bool:
    """检查 dpkg 是否空闲（避免在 dpkg -i postinst 刚结束时抢锁）。"""
    r = run_cmd("fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock >/dev/null 2>&1", timeout=3)
    return r.returncode != 0


def auto_bootstrap_offline_if_needed():
    """供 .deb / systemd 首次启动时后台调用：若本机尚未完成离线依赖安装且存在匹配离线包，等待 dpkg 解锁后自动静默安装一次。"""
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        return
    distro = get_distro_key()
    marker = os.path.join(BASE_DIR, f".offline_bootstrapped_{distro['distro_key']}")
    if os.path.isfile(marker):
        return
    target_dir = os.path.join(OFFLINE_DIR, distro["distro_key"])
    if not os.path.isdir(target_dir) or not glob.glob(os.path.join(target_dir, "*.deb")):
        return

    def _boot():
        # 等待外层 dpkg -i 释放锁（最多等待 45 秒）
        for _ in range(30):
            if _dpkg_lock_free():
                break
            time.sleep(1.5)
        time.sleep(1.0)
        LOG_BUS.log("env", f"检测到首次部署 ({distro['distro_key']})，自动执行后台纯离线依赖安装...")
        start_offline_install(distro["distro_key"])
        # 等待安装完成写入标记
        for _ in range(90):
            time.sleep(1.5)
            with _ENV_LOCK:
                if not _ENV_TASK_STATE["running"]:
                    if _ENV_TASK_STATE.get("last_ok"):
                        try:
                            with open(marker, "w", encoding="utf-8") as f:
                                f.write(ts_now() + "\n")
                        except Exception:
                            pass
                    break

    threading.Thread(target=_boot, daemon=True).start()


_RESTART_CALLBACK = None


def register_restart_callback(cb):
    """供 server.py 注册优雅重启钩子（释放监听端口并落盘黑匣子正常退出标记）。"""
    global _RESTART_CALLBACK
    _RESTART_CALLBACK = cb


def schedule_server_restart(delay_s: float = 0.8) -> Dict[str, Any]:
    """延迟重启当前 server.py 进程（用于更新完成后平滑生效）。"""
    LOG_BUS.log("update", "正在优雅重启上位机服务，约 2 秒后自动刷新页面...", "WARN")

    def _restart():
        time.sleep(delay_s)
        if callable(_RESTART_CALLBACK):
            try:
                _RESTART_CALLBACK()
            except Exception:
                pass
        # 若由 systemd 托管（存在 INVOCATION_ID），正常退出由 systemd 秒级自动拉起避免端口复用冲突
        if os.environ.get("INVOCATION_ID"):
            os._exit(0)
        os.execv(sys.executable, [sys.executable] + sys.argv)

    threading.Thread(target=_restart, daemon=True).start()
    return {"ok": True, "message": "服务正在重启..."}
