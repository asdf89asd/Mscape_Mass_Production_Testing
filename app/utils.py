#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用工具：命令执行、桌面用户环境探测、日志与路径管理。"""

import os
try:
    import pwd
except ImportError:
    pwd = None  # Windows 本地测试兼容
import re
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROFILES_DIR = os.path.join(BASE_DIR, "profiles")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
ASSETS_DIR = os.path.join(BASE_DIR, "assets")
WEB_DIR = os.path.join(BASE_DIR, "web")

os.makedirs(PROFILES_DIR, exist_ok=True)
os.makedirs(LOGS_DIR, exist_ok=True)
os.makedirs(ASSETS_DIR, exist_ok=True)


def ts_now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def ts_file() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


class LogBus:
    """线程安全的全局实时日志总线，供前端轮询/SSE 与日志文件落盘。"""

    def __init__(self, maxlen: int = 3000):
        self._lock = threading.Lock()
        self._entries: deque = deque(maxlen=maxlen)
        self._channels: Dict[str, deque] = {}
        self._seq = 0
        self._session_file: Optional[str] = None
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []

    def add_listener(self, cb: Callable[[Dict[str, Any]], None]):
        with self._lock:
            if cb not in self._listeners:
                self._listeners.append(cb)

    def set_session_file(self, path: Optional[str]):
        with self._lock:
            self._session_file = path

    @staticmethod
    def _normalize_channel(module: str, message: str) -> str:
        m = (module or "").lower()
        if m == "serial":
            low_msg = (message or "").lower()
            if "rs232" in low_msg or "232" in low_msg:
                return "rs232"
            return "rs485"
        if m in ("network", "iperf3", "eth"):
            return "ethernet"
        return m

    def log(self, module: str, message: str, level: str = "INFO"):
        entry = {
            "seq": 0,
            "ts": ts_now(),
            "module": module,
            "channel": self._normalize_channel(module, str(message)),
            "level": level.upper(),
            "message": str(message),
        }
        with self._lock:
            self._seq += 1
            entry["seq"] = self._seq
            self._entries.append(entry)
            ch = entry["channel"]
            if ch:
                q = self._channels.get(ch)
                if q is None:
                    q = deque(maxlen=200)
                    self._channels[ch] = q
                q.append(entry)
            listeners = list(self._listeners)
            if self._session_file:
                try:
                    with open(self._session_file, "a", encoding="utf-8") as fp:
                        fp.write(f"[{entry['ts']}] [{entry['level']}] [{entry['module']}] {entry['message']}\n")
                except Exception:
                    pass
        for cb in listeners:
            try:
                cb(entry)
            except Exception:
                pass
        return entry

    def get_channel_logs(self, channels: List[str], limit: int = 80) -> Dict[str, List[Dict[str, Any]]]:
        with self._lock:
            out: Dict[str, List[Dict[str, Any]]] = {}
            for ch in channels:
                q = self._channels.get(ch)
                out[ch] = list(q)[-limit:] if q else []
            return out

    def clear_channel(self, channel: str = ""):
        with self._lock:
            if not channel:
                self._channels.clear()
            elif channel in self._channels:
                self._channels[channel].clear()

    def since(self, after_seq: int = 0, limit: int = 400) -> Dict[str, Any]:
        with self._lock:
            items = [e for e in self._entries if e["seq"] > after_seq]
            if len(items) > limit:
                items = items[-limit:]
            return {"last_seq": self._seq, "items": items}

    def clear(self):
        with self._lock:
            self._entries.clear()
            self._channels.clear()


LOG_BUS = LogBus()

_ACTIVE_CMD_LOCK = threading.Lock()
_ACTIVE_CMD_PROCS: Set[subprocess.Popen] = set()


def abort_active_commands():
    """强制终止当前所有通过 run_cmd 启动的子进程（用于点击「停止测试」瞬间生效）。"""
    with _ACTIVE_CMD_LOCK:
        procs = list(_ACTIVE_CMD_PROCS)
    for proc in procs:
        if proc.poll() is None:
            try:
                if hasattr(os, "killpg"):
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:
                    proc.terminate()
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
    time.sleep(0.1)
    for proc in procs:
        if proc.poll() is None:
            try:
                if hasattr(os, "killpg"):
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                else:
                    proc.kill()
            except Exception:
                pass


def run_cmd(
    cmd,
    timeout: float = 30.0,
    env: Optional[Dict[str, str]] = None,
    cwd: Optional[str] = None,
    shell: Optional[bool] = None,
    cancel_event: Optional[threading.Event] = None,
) -> subprocess.CompletedProcess:
    """执行系统命令并捕获 stdout/stderr，支持 cancel_event 毫秒级中止。"""
    if shell is None:
        shell = isinstance(cmd, str)
    if cancel_event and cancel_event.is_set():
        return subprocess.CompletedProcess(cmd, 130, "", "测试已停止")

    popen_kwargs: Dict[str, Any] = {
        "shell": shell,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "universal_newlines": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
        "cwd": cwd,
    }
    if hasattr(os, "setsid"):
        popen_kwargs["preexec_fn"] = os.setsid

    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
    except FileNotFoundError as e:
        return subprocess.CompletedProcess(cmd, 127, "", f"命令不存在: {e}")
    except Exception as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))

    with _ACTIVE_CMD_LOCK:
        _ACTIVE_CMD_PROCS.add(proc)

    deadline = time.time() + float(timeout)
    try:
        while proc.poll() is None:
            if cancel_event and cancel_event.is_set():
                try:
                    if hasattr(os, "killpg"):
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    else:
                        proc.terminate()
                except Exception:
                    proc.terminate()
                try:
                    out, err = proc.communicate(timeout=1.0)
                except Exception:
                    proc.kill()
                    out, err = proc.communicate()
                return subprocess.CompletedProcess(cmd, 130, out or "", "测试已被用户中止")
            if time.time() >= deadline:
                try:
                    if hasattr(os, "killpg"):
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    else:
                        proc.terminate()
                except Exception:
                    proc.terminate()
                try:
                    out, err = proc.communicate(timeout=1.0)
                except Exception:
                    proc.kill()
                    out, err = proc.communicate()
                return subprocess.CompletedProcess(cmd, 124, out or "", f"{err or ''}\n命令执行超时 ({timeout}s)".strip())
            time.sleep(0.08)
        out, err = proc.communicate()
        return subprocess.CompletedProcess(cmd, proc.returncode, out or "", err or "")
    finally:
        with _ACTIVE_CMD_LOCK:
            _ACTIVE_CMD_PROCS.discard(proc)


def detect_desktop_session() -> Dict[str, Any]:
    """探测 Jetson 图形桌面会话信息（用户、UID、DISPLAY、XAUTHORITY、XDG_RUNTIME_DIR）。"""
    info: Dict[str, Any] = {
        "user": os.environ.get("SUDO_USER") or os.environ.get("USER") or "mscape",
        "uid": 1000,
        "gid": 1000,
        "home": "/home/mscape",
        "display": os.environ.get("DISPLAY") or ":0",
        "xauthority": os.environ.get("XAUTHORITY") or "",
        "xdg_runtime_dir": "",
        "pulse_server": "",
    }

    # 1. 从 Xorg / gnome-shell 进程探测真实桌面用户与 XAUTHORITY
    ps = run_cmd("ps -eo user,uid,args | grep -E 'gnome-shell|xfce4-session|lxsession|Xorg' | grep -v grep", timeout=5)
    for line in ps.stdout.splitlines():
        if "Xorg" in line:
            m_auth = re.search(r"-auth\s+(\S+)", line)
            if m_auth and os.path.exists(m_auth.group(1)):
                info["xauthority"] = m_auth.group(1)
            m_disp = re.search(r"\s(:[0-9]+)\b", line)
            if m_disp:
                info["display"] = m_disp.group(1)
        elif any(k in line for k in ("gnome-shell", "xfce4-session", "lxsession")):
            parts = line.split()
            if len(parts) >= 2 and parts[0] != "root":
                info["user"] = parts[0]
                try:
                    info["uid"] = int(parts[1])
                except ValueError:
                    pass

    # 2. 解析用户 UID/GID/HOME（Windows 下 pwd 为 None，直接回退当前家目录）
    if pwd is not None:
        try:
            pw = pwd.getpwnam(info["user"])
            info["uid"] = pw.pw_uid
            info["gid"] = pw.pw_gid
            info["home"] = pw.pw_dir
        except KeyError:
            for candidate in ("mscape", "nvidia", "jetson", "ubuntu"):
                try:
                    pw = pwd.getpwnam(candidate)
                    info["user"] = candidate
                    info["uid"] = pw.pw_uid
                    info["gid"] = pw.pw_gid
                    info["home"] = pw.pw_dir
                    break
                except KeyError:
                    pass
    else:
        info["home"] = os.path.expanduser("~")

    # 3. 检查 XDG_RUNTIME_DIR 与 PulseAudio/PipeWire socket
    runtime_dir = f"/run/user/{info['uid']}"
    if os.path.isdir(runtime_dir):
        info["xdg_runtime_dir"] = runtime_dir
        pulse_sock = os.path.join(runtime_dir, "pulse", "native")
        if os.path.exists(pulse_sock):
            info["pulse_server"] = f"unix:{pulse_sock}"

    # 4. XAUTHORITY 兜底
    if not info["xauthority"] or not os.path.exists(info["xauthority"]):
        candidates = [
            f"/run/user/{info['uid']}/gdm/Xauthority",
            os.path.join(info["home"], ".Xauthority"),
        ]
        for c in candidates:
            if os.path.exists(c):
                info["xauthority"] = c
                break

    return info


def build_desktop_env(as_root: bool = False) -> Dict[str, str]:
    """构建可在 Jetson X11/PipeWire 桌面正常工作的环境变量。"""
    sess = detect_desktop_session()
    env = os.environ.copy()
    env["DISPLAY"] = sess["display"]
    if sess["xauthority"]:
        env["XAUTHORITY"] = sess["xauthority"]
    if sess["xdg_runtime_dir"]:
        env["XDG_RUNTIME_DIR"] = sess["xdg_runtime_dir"]
    if sess["pulse_server"]:
        env["PULSE_SERVER"] = sess["pulse_server"]
    if not as_root:
        env["HOME"] = sess["home"]
        env["USER"] = sess["user"]
    return env


def get_primary_mac() -> str:
    """获取主板主以太网卡 MAC 地址（用于日志命名）。"""
    net_dir = "/sys/class/net"
    if not os.path.isdir(net_dir):
        return "unknown"
    candidates = sorted(
        n for n in os.listdir(net_dir)
        if n.startswith(("eth", "mgbe", "enp", "eno"))
    )
    for iface in candidates:
        p = os.path.join(net_dir, iface, "address")
        if os.path.isfile(p):
            try:
                mac = open(p).read().strip().replace(":", "")
                if mac and mac != "000000000000":
                    return mac
            except Exception:
                pass
    return "unknown"


def read_text(path: str, default: str = "") -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except Exception:
        return default
