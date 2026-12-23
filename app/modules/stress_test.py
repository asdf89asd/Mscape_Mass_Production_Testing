#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块 (6) 压力测试：
- 选择并执行本地压力测试脚本 (.sh / .py)
- 自动识别 CPU 核心数并拉满 (stress -c <核心数> / 兜底多进程满载)
- D435 相机测试：在图形桌面以 root 权限打开终端执行 realsense-viewer
- GMSL 接口测试：在图形桌面或后台执行指定 GMSL .sh 脚本并列出 /dev/video*
"""

import glob
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional

from ..compat import detect_jetson_platform
from ..utils import ASSETS_DIR, BASE_DIR, LOG_BUS, build_desktop_env, detect_desktop_session, read_text, run_cmd

_STRESS_LOCK = threading.Lock()
_ACTIVE_PROCS: Dict[str, Dict[str, Any]] = {}
STRESS_BINS_DIR = os.path.join(ASSETS_DIR, "stress_bins")

BUILTIN_GPU_BINS = [
    {"id": "matrixMulCUBLAS-thor", "label": "内置: matrixMulCUBLAS-thor (AGX Thor 推荐)", "arch_hint": "thor"},
    {"id": "matrixMulCUBLAS", "label": "内置: matrixMulCUBLAS (Orin / Xavier 通用)", "arch_hint": "orin"},
]


def list_builtin_gpu_bins() -> Dict[str, Any]:
    """列出内置 GPU 压测程序，并通过跨代际平台识别自动推荐默认选项。"""
    plat = detect_jetson_platform()
    recommended = "matrixMulCUBLAS-thor" if plat["is_thor"] else "matrixMulCUBLAS"
    items = []
    for meta in BUILTIN_GPU_BINS:
        fpath = os.path.join(STRESS_BINS_DIR, meta["id"])
        exists = os.path.isfile(fpath)
        items.append({
            **meta,
            "path": fpath,
            "exists": exists,
            "recommended": meta["id"] == recommended,
        })
    return {"recommended": recommended, "items": items}


def _stream_proc_output(tag: str, proc: subprocess.Popen):
    if not proc.stdout:
        return
    for line in iter(proc.stdout.readline, ""):
        txt = line.rstrip()
        if txt:
            LOG_BUS.log("stress", f"[{tag}] {txt}")


def _terminate_proc(tag: str):
    info = _ACTIVE_PROCS.pop(tag, None)
    if not info:
        return False
    proc = info.get("proc")
    if proc and proc.poll() is None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=3)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass
    LOG_BUS.log("stress", f"已停止任务: {tag}")
    return True


def list_stress_status() -> Dict[str, Any]:
    """查询 CPU 核心数、当前运行中的压测任务、视频设备与 D435 状态。"""
    with _STRESS_LOCK:
        tasks = {}
        for tag, info in list(_ACTIVE_PROCS.items()):
            proc = info["proc"]
            running = proc.poll() is None
            tasks[tag] = {
                "pid": proc.pid,
                "cmd": info["cmd"],
                "running": running,
                "elapsed_s": round(time.time() - info["start_ts"], 1),
                "returncode": proc.returncode,
            }
            if not running:
                _ACTIVE_PROCS.pop(tag, None)

    videos = sorted(glob.glob("/dev/video*"))
    lsusb_out = run_cmd("lsusb", timeout=4).stdout
    d435_lines = [ln.strip() for ln in lsusb_out.splitlines() if "Intel Corp." in ln and ("RealSense" in ln or "8086:0b" in ln.lower())]
    return {
        "cpu_cores": os.cpu_count() or 1,
        "has_stress": shutil.which("stress") is not None,
        "has_stress_ng": shutil.which("stress-ng") is not None,
        "has_realsense_viewer": shutil.which("realsense-viewer") is not None,
        "d435_devices": d435_lines,
        "video_devices": videos,
        "builtin_gpu_bins": list_builtin_gpu_bins(),
        "active_tasks": tasks,
    }


def start_gpu_stress(binary_id: str = "", loop: bool = True, duration_s: int = 0, extra_args: str = "") -> Dict[str, Any]:
    """运行内置 GPU 压测程序（matrixMulCUBLAS-thor / matrixMulCUBLAS），支持循环持续烤机与定时。"""
    bins_info = list_builtin_gpu_bins()
    bid = (binary_id or "").strip() or bins_info["recommended"]
    target_path = os.path.join(STRESS_BINS_DIR, os.path.basename(bid))
    if not os.path.isfile(target_path):
        return {"ok": False, "error": f"内置 GPU 压测文件不存在: {target_path}"}

    try:
        os.chmod(target_path, 0o755)
    except Exception:
        pass

    dur = max(0, int(duration_s))
    args_str = (extra_args or "").strip()
    run_line = f"'{target_path}' {args_str}".strip()

    if loop:
        if dur > 0:
            shell_cmd = f"END=$((SECONDS+{dur})); while [ $SECONDS -lt $END ]; do {run_line} || break; done"
        else:
            shell_cmd = f"while true; do {run_line} || break; done"
    else:
        shell_cmd = run_line

    env = os.environ.copy()
    cuda_lib = "/usr/local/cuda/lib64:/usr/lib/aarch64-linux-gnu/nvidia"
    env["LD_LIBRARY_PATH"] = f"{cuda_lib}:{env.get('LD_LIBRARY_PATH', '')}".strip(":")

    with _STRESS_LOCK:
        _terminate_proc("gpu_stress")
        proc = subprocess.Popen(
            ["bash", "-c", shell_cmd],
            cwd=STRESS_BINS_DIR,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            preexec_fn=os.setsid,
        )
        mode_tag = "循环烤机" if loop else "单次"
        dur_tag = " {}s".format(dur) if dur else ""
        _ACTIVE_PROCS["gpu_stress"] = {
            "proc": proc,
            "cmd": "{} ({}{})".format(os.path.basename(target_path), mode_tag, dur_tag),
            "start_ts": time.time(),
        }
        threading.Thread(target=_stream_proc_output, args=(f"GPU压测:{os.path.basename(target_path)}", proc), daemon=True).start()

    LOG_BUS.log("stress", f"已启动内置 GPU 压测: {os.path.basename(target_path)} (循环={loop}, 时长={dur or '持续'}s, PID={proc.pid})", "PASS")
    return {"ok": True, "pid": proc.pid, "binary": os.path.basename(target_path)}


def start_dual_stress(cpu_workers: int = 0, duration_s: int = 0, gpu_binary: str = "", gpu_loop: bool = True) -> Dict[str, Any]:
    """一键同时启动 CPU 全核满载 + GPU 内置程序双烤压测。"""
    r_cpu = start_cpu_stress(duration_s=duration_s, workers=cpu_workers)
    r_gpu = start_gpu_stress(binary_id=gpu_binary, loop=gpu_loop, duration_s=duration_s)
    return {
        "ok": bool(r_cpu.get("ok") and r_gpu.get("ok")),
        "cpu": r_cpu,
        "gpu": r_gpu,
        "error": r_gpu.get("error") or r_cpu.get("error") or "",
    }


def start_cpu_stress(duration_s: int = 0, workers: int = 0) -> Dict[str, Any]:
    """启动全核 CPU 压力测试（stress -c <cores>）。duration_s=0 表示持续运行直到手动停止。"""
    cores = int(workers) if workers and int(workers) > 0 else (os.cpu_count() or 1)
    dur = max(0, int(duration_s))

    with _STRESS_LOCK:
        _terminate_proc("cpu_stress")
        if shutil.which("stress"):
            cmd = ["stress", "-c", str(cores)]
            if dur > 0:
                cmd += ["--timeout", f"{dur}s"]
        elif shutil.which("stress-ng"):
            cmd = ["stress-ng", "--cpu", str(cores)]
            if dur > 0:
                cmd += ["--timeout", f"{dur}s"]
        else:
            # 纯 Python 多进程满载兜底
            py_code = (
                f"import multiprocessing, time; "
                f"stop = time.time() + {dur} if {dur} > 0 else 1e18; "
                f"def burn():\n"
                f" while time.time() < stop: x = 1234567 * 7654321\n"
                f"ps = [multiprocessing.Process(target=burn) for _ in range({cores})]; "
                f"[p.start() for p in ps]; [p.join() for p in ps]"
            )
            cmd = ["python3", "-c", py_code]

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            preexec_fn=os.setsid,
        )
        _ACTIVE_PROCS["cpu_stress"] = {
            "proc": proc,
            "cmd": " ".join(cmd),
            "start_ts": time.time(),
        }
        threading.Thread(target=_stream_proc_output, args=("CPU压测", proc), daemon=True).start()

    LOG_BUS.log("stress", f"已启动 CPU 满载压测: {cores} 核, 时长={'持续' if dur == 0 else f'{dur}s'} (PID={proc.pid})")
    return {"ok": True, "pid": proc.pid, "cores": cores, "cmd": " ".join(cmd)}


def stop_stress_task(tag: str = "all") -> Dict[str, Any]:
    """停止指定压测任务（cpu_stress / custom_script / gmsl_script / d435 / all）。"""
    with _STRESS_LOCK:
        if tag == "all":
            stopped = list(_ACTIVE_PROCS.keys())
            for k in stopped:
                _terminate_proc(k)
            return {"ok": True, "stopped": stopped}
        ok = _terminate_proc(tag)
        return {"ok": ok, "stopped": [tag] if ok else []}


def _launch_in_desktop_terminal(tag: str, shell_cmd: str, as_root: bool = True) -> Dict[str, Any]:
    """在 Jetson X11 图形界面中打开终端执行命令（用于 realsense-viewer / GMSL 预览脚本）。"""
    sess = detect_desktop_session()
    env = build_desktop_env(as_root=as_root)

    # 放行本机 root 访问当前 X11 Display，避免 root 跑 GUI 报 Authorization required
    user_env = build_desktop_env(as_root=False)
    run_cmd(f"su - {sess['user']} -c 'DISPLAY={sess['display']} xhost +SI:localuser:root >/dev/null 2>&1 || true'", timeout=4)

    wrapped = f"{shell_cmd}; echo ''; echo '--- 执行结束，按回车关闭窗口 ---'; read -r _"
    term_cmd: List[str]
    if shutil.which("gnome-terminal"):
        term_cmd = ["gnome-terminal", "--title", f"Jetson产测 - {tag}", "--", "bash", "-c", wrapped]
    elif shutil.which("x-terminal-emulator"):
        term_cmd = ["x-terminal-emulator", "-e", f"bash -c {wrapped!r}"]
    elif shutil.which("xterm"):
        term_cmd = ["xterm", "-title", tag, "-e", f"bash -c {wrapped!r}"]
    else:
        # 无终端程序时直接后台执行
        term_cmd = ["bash", "-c", shell_cmd]

    with _STRESS_LOCK:
        _terminate_proc(tag)
        proc = subprocess.Popen(
            term_cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            preexec_fn=os.setsid,
        )
        _ACTIVE_PROCS[tag] = {
            "proc": proc,
            "cmd": shell_cmd,
            "start_ts": time.time(),
        }
        threading.Thread(target=_stream_proc_output, args=(tag, proc), daemon=True).start()

    LOG_BUS.log("stress", f"已在桌面({sess['display']})启动 {tag}: {shell_cmd} (PID={proc.pid})")
    return {"ok": True, "pid": proc.pid, "display": sess["display"], "cmd": shell_cmd}


def _prepare_realsense_viewer_config(homes: List[str], fullscreen: bool = True):
    """安全更新 ~/.realsense-config.json，使原版 realsense-viewer 打开即为 2D 视图 + 最大化全屏布局。"""
    for hdir in homes:
        if not hdir or not os.path.isdir(hdir):
            continue
        cfg_path = os.path.join(hdir, ".realsense-config.json")
        data: Dict[str, Any] = {}
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8", errors="ignore") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}
        data["viewer_model.is_3d_view"] = False
        if fullscreen:
            data["window.is_maximized"] = True
        try:
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass


def launch_d435_viewer(
    cmd_str: str = "realsense-viewer",
    mode: str = "auto",
    enable_ir: bool = False,
    priority: str = "resolution",
    fullscreen: bool = True,
) -> Dict[str, Any]:
    """启动 D435 相机预览：
    - mode == 'auto'（默认推荐）：启动内置全屏 2D 自动预览器，自动识别 D435、自动开启 Stereo(Depth/IR) + RGB 最高分辨率/帧率、自适应整齐排版
    - mode == 'viewer'：打开原版 realsense-viewer（手动开关流），同时自动预设 2D 视图与全屏/最大化排版
    """
    run_mode = str(mode or "auto").strip().lower()
    prio = "fps" if str(priority or "").strip().lower() == "fps" else "resolution"

    if run_mode == "auto":
        viewer_script = os.path.join(BASE_DIR, "app", "tools", "d435_auto_viewer.py")
        if not os.path.isfile(viewer_script):
            return {"ok": False, "error": "缺少内置自动预览脚本: {}".format(viewer_script)}

        sess = detect_desktop_session()
        env = build_desktop_env(as_root=True)
        run_cmd("su - {} -c 'DISPLAY={} xhost +SI:localuser:root >/dev/null 2>&1 || true'".format(sess["user"], sess["display"]), timeout=4)

        cmd_args = [sys.executable or "python3", viewer_script, "--priority", prio]
        if enable_ir:
            cmd_args.append("--enable-ir")
        if not fullscreen:
            cmd_args.append("--no-fullscreen")

        with _STRESS_LOCK:
            _terminate_proc("d435")
            proc = subprocess.Popen(
                cmd_args,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                universal_newlines=True,
                preexec_fn=os.setsid if hasattr(os, "setsid") else None,
            )
            desc_cmd = "d435-auto-viewer ({}, {}, IR={})".format(
                "全屏2D" if fullscreen else "窗口2D",
                "高帧率优先" if prio == "fps" else "最高分辨率优先",
                "开" if enable_ir else "关",
            )
            _ACTIVE_PROCS["d435"] = {
                "proc": proc,
                "cmd": desc_cmd,
                "start_ts": time.time(),
            }
            threading.Thread(target=_stream_proc_output, args=("d435", proc), daemon=True).start()

        LOG_BUS.log("stress", "已启动 D435 自动全屏 2D 预览: {} (PID={})".format(desc_cmd, proc.pid), "PASS")
        return {"ok": True, "pid": proc.pid, "display": sess["display"], "mode": "auto", "cmd": desc_cmd}

    # 原版 realsense-viewer 模式：预设 2D 与最大化全屏布局 + 可选 wmctrl 辅助全屏
    cmd_str = (cmd_str or "realsense-viewer").strip()
    binary = cmd_str.split()[0]
    if not shutil.which(binary):
        msg = "系统中未找到 '{}'，请先安装 librealsense2-utils（或改用上方「自动模式 Auto」）".format(binary)
        LOG_BUS.log("stress", msg, "FAIL")
        return {"ok": False, "error": msg}

    sess = detect_desktop_session()
    homes = ["/root", sess.get("home", "")]
    _prepare_realsense_viewer_config(homes, fullscreen=fullscreen)

    launch_cmd = cmd_str
    if fullscreen and shutil.which("wmctrl"):
        # 启动后异步把原版 RealSense Viewer 窗口切换为全屏，不影响主命令
        launch_cmd = "(sleep 2.5; wmctrl -r 'Intel RealSense Viewer' -b add,maximized_vert,maximized_horz >/dev/null 2>&1 || true; wmctrl -r 'Intel RealSense Viewer' -b add,fullscreen >/dev/null 2>&1 || true) & {}".format(cmd_str)

    res = _launch_in_desktop_terminal("d435", launch_cmd, as_root=True)
    res["mode"] = "viewer"
    return res


def run_script_file(tag: str, script_path: str, in_terminal: bool = False) -> Dict[str, Any]:
    """执行指定的压力测试脚本或 GMSL 脚本 (.sh / .py)。"""
    script_path = (script_path or "").strip()
    if not script_path:
        return {"ok": False, "error": "请先选择或填写脚本路径"}
    if not os.path.isfile(script_path):
        return {"ok": False, "error": f"脚本文件不存在: {script_path}"}

    if script_path.endswith(".py"):
        shell_cmd = f"python3 '{script_path}'"
    else:
        shell_cmd = f"bash '{script_path}'"

    if in_terminal:
        return _launch_in_desktop_terminal(tag, shell_cmd, as_root=True)

    with _STRESS_LOCK:
        _terminate_proc(tag)
        proc = subprocess.Popen(
            ["bash", "-c", shell_cmd],
            cwd=os.path.dirname(os.path.abspath(script_path)),
            env=build_desktop_env(as_root=True),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            preexec_fn=os.setsid,
        )
        _ACTIVE_PROCS[tag] = {
            "proc": proc,
            "cmd": shell_cmd,
            "start_ts": time.time(),
        }
        threading.Thread(target=_stream_proc_output, args=(tag, proc), daemon=True).start()

    LOG_BUS.log("stress", f"已启动脚本 [{tag}]: {script_path} (PID={proc.pid})")
    return {"ok": True, "pid": proc.pid, "cmd": shell_cmd}


def browse_files(directory: str = "") -> Dict[str, Any]:
    """供前端文件选择器浏览本机目录（选脚本或音频文件，自动适配不同用户名目录）。"""
    req_dir = (directory or "").strip()
    candidates = []
    if req_dir:
        candidates.append(os.path.abspath(os.path.expanduser(req_dir)))
    try:
        sess = detect_desktop_session()
        if sess.get("home"):
            candidates.append(sess["home"])
    except Exception:
        pass
    candidates.extend([os.path.expanduser("~"), "/home", "/"])
    d = "/"
    for cand in candidates:
        if cand and os.path.isdir(cand):
            d = cand
            break
    entries = []
    try:
        for name in sorted(os.listdir(d)):
            full = os.path.join(d, name)
            is_dir = os.path.isdir(full)
            entries.append({
                "name": name,
                "path": full,
                "is_dir": is_dir,
                "size": 0 if is_dir else (os.path.getsize(full) if os.path.exists(full) else 0),
            })
    except PermissionError:
        return {"ok": False, "path": d, "error": "无权访问该目录", "entries": []}
    return {
        "ok": True,
        "path": d,
        "parent": os.path.dirname(d),
        "entries": entries,
    }
