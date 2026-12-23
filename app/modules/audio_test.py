#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块 (10) 扬声器/音频测试：
- 自动查询 Jetson Linux 声卡 (aplay -l) 与 PulseAudio/PipeWire 输出设备 (pactl list short sinks)
- 自动生成或加载内置标准测试 WAV 音源，也支持自选音频文件播放
- 实时展示当前调用的声卡/Sink、播放程序名、命令行与 PID
- 支持实时调节音量大小与静音开关
"""

import math
import os
import re
import shutil
import signal
import struct
import subprocess
import threading
import time
import wave
from typing import Any, Dict, List, Optional

from ..utils import ASSETS_DIR, LOG_BUS, build_desktop_env, detect_desktop_session, run_cmd

_AUDIO_LOCK = threading.Lock()
_AUDIO_STATE: Dict[str, Any] = {
    "proc": None,
    "player": "",
    "cmd": "",
    "device": "",
    "file": "",
    "start_ts": 0.0,
}


def ensure_builtin_test_wav() -> str:
    """若 assets/test_tone.wav 不存在，自动生成 10 秒清晰双音阶测试音源（约 880KB）。"""
    wav_path = os.path.join(ASSETS_DIR, "test_tone.wav")
    if os.path.isfile(wav_path) and os.path.getsize(wav_path) > 10000:
        return wav_path

    sample_rate = 44100
    duration_s = 8
    notes = [523.25, 659.25, 783.99, 1046.50, 783.99, 659.25, 523.25, 440.0]  # C5 E5 G5 C6 ...
    frames = bytearray()
    for i in range(sample_rate * duration_s):
        t = i / sample_rate
        freq = notes[int(t) % len(notes)]
        # 左右声道轻微差异，方便听辨立体声
        env = min(1.0, (t % 1.0) * 20.0, (1.0 - (t % 1.0)) * 10.0)
        amp = 0.45 * max(0.0, env)
        val_l = int(32767 * amp * math.sin(2.0 * math.pi * freq * t))
        val_r = int(32767 * amp * math.sin(2.0 * math.pi * (freq * 1.002) * t))
        frames += struct.pack("<hh", val_l, val_r)

    with wave.open(wav_path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return wav_path


def _run_as_audio_user(cmd: str, timeout: float = 5.0) -> subprocess.CompletedProcess:
    """确保以桌面用户上下文访问 PipeWire/PulseAudio（防止 sudo root 下找不到会话）。"""
    sess = detect_desktop_session()
    env = build_desktop_env(as_root=False)
    if hasattr(os, "geteuid") and os.geteuid() == 0 and sess["user"] != "root":
        full = f"XDG_RUNTIME_DIR={sess['xdg_runtime_dir']} PULSE_SERVER={sess['pulse_server']} {cmd}"
        return run_cmd(["su", "-", sess["user"], "-c", full], timeout=timeout, shell=False)
    return run_cmd(cmd, timeout=timeout, env=env)


def get_audio_info() -> Dict[str, Any]:
    """查询 ALSA 硬件播放设备、PulseAudio/PipeWire Sinks、当前音量与正在运行的播放进程。"""
    alsa_cards: List[Dict[str, str]] = []
    aplay_out = run_cmd("aplay -l 2>/dev/null", timeout=4).stdout
    for ln in aplay_out.splitlines():
        m = re.match(r"card\s+(\d+):\s+(\S+)\s+\[([^\]]+)\],\s+device\s+(\d+):\s+([^\[]+)\[([^\]]+)\]", ln.strip())
        if m:
            alsa_cards.append({
                "card": m.group(1),
                "card_id": m.group(2),
                "card_name": m.group(3),
                "device": m.group(4),
                "dev_name": m.group(6),
                "alsa_hw": f"plughw:{m.group(1)},{m.group(4)}",
            })

    sinks: List[Dict[str, Any]] = []
    default_sink = ""
    current_volume = 80
    muted = False

    info_r = _run_as_audio_user("pactl info 2>/dev/null", timeout=4)
    for ln in info_r.stdout.splitlines():
        if "Default Sink:" in ln:
            default_sink = ln.split(":", 1)[1].strip()

    sinks_r = _run_as_audio_user("pactl list short sinks 2>/dev/null", timeout=4)
    for ln in sinks_r.stdout.splitlines():
        parts = ln.split("\t")
        if len(parts) >= 2:
            sinks.append({
                "index": parts[0],
                "name": parts[1],
                "driver": parts[2] if len(parts) > 2 else "",
                "spec": parts[3] if len(parts) > 3 else "",
                "state": parts[4] if len(parts) > 4 else "",
                "is_default": parts[1] == default_sink,
            })

    vol_r = _run_as_audio_user("pactl get-sink-volume @DEFAULT_SINK@ 2>/dev/null", timeout=4)
    m_vol = re.search(r"(\d+)%", vol_r.stdout)
    if m_vol:
        current_volume = int(m_vol.group(1))
    mute_r = _run_as_audio_user("pactl get-sink-mute @DEFAULT_SINK@ 2>/dev/null", timeout=4)
    muted = "yes" in mute_r.stdout.lower()

    with _AUDIO_LOCK:
        proc = _AUDIO_STATE.get("proc")
        playing = proc is not None and proc.poll() is None
        playback = {
            "playing": playing,
            "pid": proc.pid if playing else None,
            "player": _AUDIO_STATE["player"] if playing else "",
            "cmd": _AUDIO_STATE["cmd"] if playing else "",
            "device": _AUDIO_STATE["device"] if playing else "",
            "file": _AUDIO_STATE["file"] if playing else "",
            "elapsed_s": round(time.time() - _AUDIO_STATE["start_ts"], 1) if playing else 0,
        }

    return {
        "alsa_cards": alsa_cards,
        "sinks": sinks,
        "default_sink": default_sink,
        "volume": current_volume,
        "muted": muted,
        "builtin_wav": ensure_builtin_test_wav(),
        "playback": playback,
    }


def set_audio_volume(volume: int, sink: str = "", mute: Optional[bool] = None) -> Dict[str, Any]:
    """调节系统音量 (0~150%) 或静音状态。"""
    vol = max(0, min(150, int(volume)))
    target = sink.strip() if sink else "@DEFAULT_SINK@"
    r = _run_as_audio_user(f"pactl set-sink-volume '{target}' {vol}%", timeout=4)
    if mute is not None:
        _run_as_audio_user(f"pactl set-sink-mute '{target}' {'1' if mute else '0'}", timeout=4)
    if r.returncode != 0:
        # 兜底尝试 amixer
        run_cmd(f"amixer set Master {vol}% >/dev/null 2>&1 || amixer sset PCM {vol}% >/dev/null 2>&1", timeout=4)
    LOG_BUS.log("audio", f"设置音量: {vol}% (设备={target}, 静音={mute})")
    return {"ok": True, "volume": vol, "sink": target, "muted": mute}


def stop_audio_playback() -> Dict[str, Any]:
    with _AUDIO_LOCK:
        proc = _AUDIO_STATE.get("proc")
        if proc and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                proc.wait(timeout=2)
            except Exception:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    pass
        _AUDIO_STATE.update({"proc": None, "player": "", "cmd": "", "device": "", "file": "", "start_ts": 0.0})
    LOG_BUS.log("audio", "已停止音频播放")
    return {"ok": True}


def start_audio_playback(audio_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """开始播放测试音频（优先使用选中声卡/Sink，明确返回调用的声卡与播放程序）。"""
    stop_audio_playback()

    wav_path = (audio_cfg.get("audio_file") or "").strip()
    if not wav_path or not os.path.isfile(wav_path):
        wav_path = ensure_builtin_test_wav()

    if "volume" in audio_cfg and audio_cfg["volume"] is not None:
        set_audio_volume(int(audio_cfg["volume"]), sink=audio_cfg.get("sink", ""))

    alsa_hw = (audio_cfg.get("alsa_hw") or "").strip()
    sink = (audio_cfg.get("sink") or "").strip()
    sess = detect_desktop_session()

    # 决定播放程序与目标设备
    cmd_list: List[str] = []
    player_name = ""
    device_label = ""
    run_as_user = False

    if alsa_hw and shutil.which("aplay") and wav_path.lower().endswith(".wav"):
        player_name = "aplay"
        device_label = f"ALSA {alsa_hw}"
        cmd_list = ["aplay", "-D", alsa_hw, wav_path]
    elif shutil.which("paplay"):
        player_name = "paplay"
        device_label = f"PulseAudio/PipeWire ({sink or '默认输出'})"
        base = f"paplay {'--device=' + sink if sink else ''} '{wav_path}'"
        run_as_user = True
        cmd_list = ["su", "-", sess["user"], "-c", f"XDG_RUNTIME_DIR={sess['xdg_runtime_dir']} PULSE_SERVER={sess['pulse_server']} {base}"] if (hasattr(os, "geteuid") and os.geteuid() == 0 and sess["user"] != "root") else ["bash", "-c", base]
    elif shutil.which("gst-launch-1.0"):
        player_name = "gst-launch-1.0"
        device_label = f"GStreamer playbin ({sink or '默认声卡'})"
        base = f"gst-launch-1.0 playbin uri='file://{wav_path}'"
        run_as_user = True
        cmd_list = ["su", "-", sess["user"], "-c", f"XDG_RUNTIME_DIR={sess['xdg_runtime_dir']} PULSE_SERVER={sess['pulse_server']} {base}"] if (hasattr(os, "geteuid") and os.geteuid() == 0 and sess["user"] != "root") else ["bash", "-c", base]
    elif shutil.which("aplay"):
        player_name = "aplay"
        device_label = "ALSA default"
        cmd_list = ["aplay", wav_path]
    else:
        return {"name": "扬声器音频测试", "passed": False, "detail": "未找到可用的音频播放器 (paplay / gst-launch-1.0 / aplay)"}

    env = build_desktop_env(as_root=not run_as_user)
    try:
        proc = subprocess.Popen(
            cmd_list,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
            preexec_fn=os.setsid,
        )
        time.sleep(0.4)
        if proc.poll() is not None:
            err = proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr else ""
            # 若 PipeWire/paplay 失败，自动回退到 gst-launch-1.0（保留桌面用户会话上下文）
            if player_name == "paplay" and shutil.which("gst-launch-1.0"):
                player_name = "gst-launch-1.0"
                base_gst = f"gst-launch-1.0 playbin uri='file://{wav_path}'"
                if hasattr(os, "geteuid") and os.geteuid() == 0 and sess["user"] != "root":
                    cmd_list = ["su", "-", sess["user"], "-c", f"XDG_RUNTIME_DIR={sess['xdg_runtime_dir']} PULSE_SERVER={sess['pulse_server']} {base_gst}"]
                else:
                    cmd_list = ["gst-launch-1.0", "playbin", f"uri=file://{wav_path}"]
                proc = subprocess.Popen(cmd_list, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env, preexec_fn=os.setsid)
                time.sleep(0.4)
            if proc.poll() is not None:
                err2 = proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr else err
                LOG_BUS.log("audio", f"音频启动失败: {err2}", "FAIL")
                return {"name": "扬声器音频测试", "passed": False, "detail": f"{player_name} 启动失败: {err2}"}

        cmd_display = " ".join(cmd_list)
        with _AUDIO_LOCK:
            _AUDIO_STATE.update({
                "proc": proc,
                "player": player_name,
                "cmd": cmd_display,
                "device": device_label,
                "file": wav_path,
                "start_ts": time.time(),
            })

        detail = f"正在播放 {os.path.basename(wav_path)} | 程序={player_name}(PID={proc.pid}) | 设备={device_label}"
        LOG_BUS.log("audio", detail, "PASS")
        return {
            "name": "扬声器音频测试",
            "passed": True,
            "detail": detail,
            "playback": get_audio_info()["playback"],
        }
    except Exception as e:
        LOG_BUS.log("audio", f"音频播放异常: {e}", "FAIL")
        return {"name": "扬声器音频测试", "passed": False, "detail": str(e)}


def run_mic_capture_test(audio_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """可选麦克风回采测试（如 T40-XH AIUI USB 麦：优先 12 通道，失败自动降级 8 通道）。"""
    import shutil
    import struct
    import subprocess

    arecord = shutil.which("arecord")
    if not arecord:
        return {"passed": False, "detail": "未找到 arecord 命令"}

    device = str(audio_cfg.get("mic_device") or "hw:CARD=AIUIUSBMC,DEV=0").strip()
    channels_list = audio_cfg.get("mic_channels") or [12, 8]
    sample_rate = int(audio_cfg.get("mic_rate") or 16000)
    duration = int(audio_cfg.get("mic_duration_s") or 2)
    errors = []
    temp_files = []

    try:
        for ch in channels_list:
            ch = int(ch)
            out_file = f"/tmp/jetson_mic_{ch}.wav"
            temp_files.append(out_file)
            if os.path.exists(out_file):
                try:
                    os.remove(out_file)
                except OSError:
                    pass
            cmd = [
                arecord, "-D", device, "-f", "S16_LE",
                "-r", str(sample_rate), "-c", str(ch), "-d", str(duration), out_file,
            ]
            LOG_BUS.log("audio", f"尝试麦克风 {ch} 通道回采: {' '.join(cmd)}", "INFO")
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=max(10, duration + 8))
            except subprocess.TimeoutExpired:
                errors.append(f"{ch}通道超时")
                continue
            if res.returncode != 0:
                errors.append(f"{ch}通道失败: {(res.stderr or '').strip()[-160:]}")
                continue
            if not os.path.isfile(out_file) or os.path.getsize(out_file) <= 44:
                errors.append(f"{ch}通道无有效音频数据")
                continue
            with open(out_file, "rb") as wf:
                hdr = wf.read(44)
            if len(hdr) < 44 or hdr[:4] != b"RIFF" or hdr[8:12] != b"WAVE":
                errors.append(f"{ch}通道WAV头无效")
                continue
            actual_ch = struct.unpack_from("<H", hdr, 22)[0]
            actual_rate = struct.unpack_from("<I", hdr, 24)[0]
            bits = struct.unpack_from("<H", hdr, 34)[0]
            frames = (os.path.getsize(out_file) - 44) // max(1, actual_ch * max(bits // 8, 1))
            if actual_ch != ch or actual_rate != sample_rate or frames <= 0:
                errors.append(f"{ch}通道参数异常(ch={actual_ch},rate={actual_rate},frames={frames})")
                continue
            detail = f"麦克风{ch}通道回采通过({sample_rate}Hz, {frames}帧)"
            LOG_BUS.log("audio", detail, "PASS")
            return {"passed": True, "detail": detail}
        err_msg = "麦克风回采失败: " + "; ".join(errors)
        LOG_BUS.log("audio", err_msg, "FAIL")
        return {"passed": False, "detail": err_msg}
    finally:
        for tf in temp_files:
            if os.path.exists(tf):
                try:
                    os.remove(tf)
                except OSError:
                    pass


def run_audio_cycle(audio_cfg: Dict[str, Any], stop_event: Optional[threading.Event] = None, hold_s: int = 8) -> Dict[str, Any]:
    """执行一轮音频播放并实时输出心跳流（若启用 mic_enabled 则追加麦克风回采校验）。"""
    res = start_audio_playback(audio_cfg)
    if not res.get("passed"):
        return res
    pb = res.get("playback") or {}
    fname = os.path.basename(pb.get("file") or "test_tone.wav")
    pid = pb.get("pid")
    player = pb.get("player") or ""
    dev = pb.get("device") or ""
    deadline = time.time() + max(2, int(hold_s))
    last_hb = time.time()
    play_detail = "持续播音 {}s 正常 ({})".format(hold_s, fname)
    while time.time() < deadline:
        if stop_event and stop_event.is_set():
            stop_audio_playback()
            return {"name": "扬声器音频测试", "passed": True, "detail": "音频播放已停止"}
        with _AUDIO_LOCK:
            proc = _AUDIO_STATE.get("proc")
            alive = bool(proc and proc.poll() is None)
        if not alive:
            LOG_BUS.log("audio", "音频循环一曲播放完成: {} (准备无缝续播)".format(fname), "PASS")
            play_detail = "完成一轮播放 {} ({})".format(fname, dev)
            break
        now = time.time()
        if now - last_hb >= 2.0:
            last_hb = now
            LOG_BUS.log("audio", "持续播音中: {} | {} PID={} | {}".format(fname, player, pid, dev), "INFO")
        time.sleep(0.2)
    stop_audio_playback()

    if audio_cfg.get("mic_enabled"):
        mic_res = run_mic_capture_test(audio_cfg)
        return {
            "name": "扬声器/麦克风音频测试",
            "passed": bool(mic_res.get("passed")),
            "detail": f"{play_detail} | {mic_res.get('detail', '')}",
        }
    return {"name": "扬声器音频测试", "passed": True, "detail": play_detail}
