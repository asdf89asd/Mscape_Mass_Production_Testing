#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jetson 产测上位机 - 内置 Intel RealSense D435 全屏 2D 自动预览器 (Auto 模式)。

特性：
1. 自动识别所有已接入的 Intel RealSense 相机（优先 D435/D435i/D400，支持单台或多台）
2. 自动开启 Stereo Module（Depth 深度伪彩 + 可选 Infrared 红外）与 RGB Camera
3. 自动枚举传感器全部支持的 Profile，按策略挑选「最高分辨率 + 最高帧率」，带宽冲突自动优雅降档
4. 默认全屏、2D 自适应整齐网格排版（1路全屏、2路左右等分、3~4路整齐四宫格、多路自动网格），保持原画幅绝不拉伸错乱
5. 三级无缝采集引擎：
   - 引擎 1：pyrealsense2（若已安装）
   - 引擎 2：纯标准库 ctypes 直调系统 librealsense2.so（装了 librealsense2-utils 即可用，零 Python 第三方包依赖）
   - 引擎 3：V4L2 (/sys/class/video4linux/video*) + OpenCV 兜底
"""

import argparse
import ctypes
import ctypes.util
import glob
import math
import os
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple


def select_best_stream_candidates(
    profiles: List[Dict[str, Any]],
    priority: str = "resolution",
) -> List[Dict[str, Any]]:
    """根据策略对某个流的所有候选 (width, height, fps) 去重排序（从高到低）。
    - priority == 'resolution': 像素数最高优先，同分辨率下帧率最高优先（如 1920x1080@30, 1280x720@30）
    - priority == 'fps': 帧率最高优先，同帧率下像素数最高优先（如 848x480@90, 1280x720@30）
    """
    best_by_key: Dict[Tuple[int, int, int], Dict[str, Any]] = {}
    for p in profiles or []:
        w = int(p.get("width", 0) or 0)
        h = int(p.get("height", 0) or 0)
        fps = int(p.get("fps", 0) or 0)
        if w <= 0 or h <= 0 or fps <= 0:
            continue
        k = (w, h, fps)
        if k not in best_by_key:
            best_by_key[k] = dict(p)

    items = list(best_by_key.values())
    if priority == "fps":
        items.sort(key=lambda x: (int(x["fps"]), int(x["width"]) * int(x["height"]), int(x["width"])), reverse=True)
    else:
        items.sort(key=lambda x: (int(x["width"]) * int(x["height"]), int(x["fps"]), int(x["width"])), reverse=True)
    return items


def compute_adaptive_grid(stream_count: int) -> Tuple[int, int]:
    """根据当前需要显示的 2D 画面路数，计算最整齐的自适应 (rows, cols) 网格。"""
    n = max(1, int(stream_count or 1))
    if n == 1:
        return (1, 1)
    if n == 2:
        return (1, 2)  # Stereo + RGB 左右对称并排
    if n <= 4:
        return (2, 2)  # Depth + IR + RGB 或双机 2x2 整齐四宫格
    cols = int(math.ceil(math.sqrt(n)))
    rows = int(math.ceil(n / float(cols)))
    return (rows, cols)


def _gray8_to_rgb24(gray_bytes: bytes) -> bytes:
    """将单通道 Y8 红外灰度字节高效扩展为 RGB24（纯标准库实现，不强依赖 numpy）。"""
    try:
        import numpy as np  # type: ignore
        arr = np.frombuffer(gray_bytes, dtype=np.uint8)
        return np.repeat(arr[:, None], 3, axis=1).tobytes()
    except Exception:
        out = bytearray(len(gray_bytes) * 3)
        out[0::3] = gray_bytes
        out[1::3] = gray_bytes
        out[2::3] = gray_bytes
        return bytes(out)


def _bgr24_to_rgb24(bgr_bytes: bytes) -> bytes:
    try:
        import numpy as np  # type: ignore
        arr = np.frombuffer(bgr_bytes, dtype=np.uint8).reshape(-1, 3)
        return arr[:, ::-1].tobytes()
    except Exception:
        b = bytearray(bgr_bytes)
        b[0::3], b[2::3] = b[2::3], b[0::3]
        return bytes(b)


def _depth_z16_to_pseudo_rgb(z16_bytes: bytes, width: int, height: int) -> Tuple[bytes, Optional[float]]:
    """纯 fallback 伪彩深度着色（当无法调用 librealsense colorizer 时使用），同时返回中心点距离(米)。"""
    center_m: Optional[float] = None
    try:
        import numpy as np  # type: ignore
        arr = np.frombuffer(z16_bytes, dtype=np.uint16).reshape((height, width))
        cv = int(arr[height // 2, width // 2])
        if cv > 0:
            center_m = round(cv / 1000.0, 2)
        valid = arr > 0
        norm = np.clip(arr.astype(np.float32) / 4000.0, 0.0, 1.0)
        # 蓝近红远 Jet 近似伪彩
        r = np.clip(1.5 - np.abs(4.0 * norm - 3.0), 0.0, 1.0) * 255.0
        g = np.clip(1.5 - np.abs(4.0 * norm - 2.0), 0.0, 1.0) * 255.0
        b = np.clip(1.5 - np.abs(4.0 * norm - 1.0), 0.0, 1.0) * 255.0
        rgb = np.stack([r, g, b], axis=-1).astype(np.uint8)
        rgb[~valid] = 0
        return rgb.tobytes(), center_m
    except Exception:
        # 极简无 numpy 兜底：取高字节灰阶
        hi = z16_bytes[1::2]
        return _gray8_to_rgb24(hi), center_m


# ============================================================================
# 引擎 1：pyrealsense2（优先）
# ============================================================================
class PyRealSenseBackend:
    name = "pyrealsense2"

    def __init__(self, want_ir: bool = False, priority: str = "resolution"):
        import pyrealsense2 as rs  # type: ignore
        self.rs = rs
        self.want_ir = want_ir
        self.priority = priority
        self.pipelines: List[Dict[str, Any]] = []

    def discover_and_start(self) -> List[Dict[str, Any]]:
        rs = self.rs
        ctx = rs.context()
        devs = list(ctx.query_devices())
        if not devs:
            return []

        started: List[Dict[str, Any]] = []
        for idx, dev in enumerate(devs):
            try:
                dname = dev.get_info(rs.camera_info.name)
            except Exception:
                dname = "Intel RealSense #{}".format(idx + 1)
            try:
                serial = dev.get_info(rs.camera_info.serial_number)
            except Exception:
                serial = str(idx + 1)
            try:
                usb_type = dev.get_info(rs.camera_info.usb_type_descriptor)
            except Exception:
                usb_type = "?"

            depth_profs: List[Dict[str, Any]] = []
            ir_profs: List[Dict[str, Any]] = []
            color_profs: List[Dict[str, Any]] = []

            for sensor in dev.query_sensors():
                for sp in sensor.get_stream_profiles():
                    if not sp.is_video_stream_profile():
                        continue
                    vsp = sp.as_video_stream_profile()
                    st = vsp.stream_type()
                    fmt = vsp.format()
                    item = {"width": vsp.width(), "height": vsp.height(), "fps": vsp.fps(), "index": vsp.stream_index()}
                    if st == rs.stream.depth and fmt == rs.format.z16:
                        depth_profs.append(item)
                    elif st == rs.stream.infrared and fmt == rs.format.y8 and vsp.stream_index() in (0, 1):
                        ir_profs.append(item)
                    elif st == rs.stream.color and fmt == rs.format.rgb8:
                        color_profs.append(item)

            d_cands = select_best_stream_candidates(depth_profs, self.priority)
            c_cands = select_best_stream_candidates(color_profs, self.priority)
            ir_cands = select_best_stream_candidates(ir_profs, self.priority) if self.want_ir else []

            # 按从高到低组合尝试启动（最高分辨率/帧率优先，USB 带宽不足自动优雅降档）
            combo_plans: List[Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]] = []
            d_try = d_cands[:6] or [None]
            c_try = c_cands[:6] or [None]
            for dp in d_try:
                ir_match = None
                if ir_cands and dp:
                    for ip in ir_cands:
                        if ip["width"] == dp["width"] and ip["height"] == dp["height"] and ip["fps"] == dp["fps"]:
                            ir_match = ip
                            break
                for cp in c_try:
                    combo_plans.append((dp, ir_match, cp))
            # 兜底：允许放弃红外或单独降档
            if self.want_ir:
                for dp in d_try[:4]:
                    for cp in c_try[:4]:
                        combo_plans.append((dp, None, cp))
            if d_cands:
                combo_plans.append((d_cands[0], None, None))
            if c_cands:
                combo_plans.append((None, None, c_cands[0]))

            pipe = rs.pipeline(ctx)
            active_info = None
            for dp, ip, cp in combo_plans:
                cfg = rs.config()
                cfg.enable_device(serial)
                try:
                    if dp:
                        cfg.enable_stream(rs.stream.depth, dp["width"], dp["height"], rs.format.z16, dp["fps"])
                    if ip:
                        cfg.enable_stream(rs.stream.infrared, ip.get("index", 1), ip["width"], ip["height"], rs.format.y8, ip["fps"])
                    if cp:
                        cfg.enable_stream(rs.stream.color, cp["width"], cp["height"], rs.format.rgb8, cp["fps"])
                    prof = pipe.start(cfg)
                    active_info = {"depth": dp, "ir": ip, "color": cp, "profile": prof}
                    break
                except Exception:
                    try:
                        pipe.stop()
                    except Exception:
                        pass
                    continue

            if not active_info:
                continue

            colorizer = rs.colorizer()
            entry = {
                "name": dname,
                "serial": serial,
                "usb_type": usb_type,
                "pipe": pipe,
                "colorizer": colorizer,
                "streams": active_info,
            }
            self.pipelines.append(entry)
            started.append(entry)
        return started

    def poll_frames(self, timeout_ms: int = 1200) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for entry in self.pipelines:
            pipe = entry["pipe"]
            colorizer = entry["colorizer"]
            try:
                frames = pipe.wait_for_frames(timeout_ms)
            except Exception:
                continue
            prefix = entry["name"] if len(self.pipelines) == 1 else "{} ({})".format(entry["name"], entry["serial"][-4:])

            df = frames.get_depth_frame()
            if df:
                w, h = df.get_width(), df.get_height()
                dist_m = None
                try:
                    d_val = df.get_distance(w // 2, h // 2)
                    if d_val and d_val > 0:
                        dist_m = round(float(d_val), 2)
                except Exception:
                    pass
                cf_depth = colorizer.colorize(df)
                raw = bytes(cf_depth.get_data())
                prof = entry["streams"].get("depth") or {}
                out.append({
                    "key": "{}_depth".format(entry["serial"]),
                    "title": "{} · Stereo Module (Depth)".format(prefix),
                    "width": w,
                    "height": h,
                    "target_fps": prof.get("fps", 0),
                    "rgb_bytes": raw,
                    "extra": "中心距 {:.2f}m".format(dist_m) if dist_m is not None else "",
                    "kind": "depth",
                })

            if entry["streams"].get("ir"):
                irf = frames.get_infrared_frame(entry["streams"]["ir"].get("index", 1)) or frames.get_infrared_frame()
                if irf:
                    w, h = irf.get_width(), irf.get_height()
                    raw = _gray8_to_rgb24(bytes(irf.get_data()))
                    prof = entry["streams"].get("ir") or {}
                    out.append({
                        "key": "{}_ir".format(entry["serial"]),
                        "title": "{} · Stereo Module (Infrared)".format(prefix),
                        "width": w,
                        "height": h,
                        "target_fps": prof.get("fps", 0),
                        "rgb_bytes": raw,
                        "extra": "IR",
                        "kind": "ir",
                    })

            cf = frames.get_color_frame()
            if cf:
                w, h = cf.get_width(), cf.get_height()
                raw = bytes(cf.get_data())
                prof = entry["streams"].get("color") or {}
                out.append({
                    "key": "{}_color".format(entry["serial"]),
                    "title": "{} · RGB Camera".format(prefix),
                    "width": w,
                    "height": h,
                    "target_fps": prof.get("fps", 0),
                    "rgb_bytes": raw,
                    "extra": "RGB8",
                    "kind": "color",
                })
        return out

    def stop(self):
        for entry in self.pipelines:
            try:
                entry["pipe"].stop()
            except Exception:
                pass
        self.pipelines.clear()


# ============================================================================
# 引擎 2：纯标准库 ctypes 直调系统 librealsense2.so（免装 pyrealsense2！）
# ============================================================================
def _find_librealsense_so() -> Optional[str]:
    cand = ctypes.util.find_library("realsense2")
    if cand:
        return cand
    for pat in (
        "/usr/lib/aarch64-linux-gnu/librealsense2.so*",
        "/usr/lib/x86_64-linux-gnu/librealsense2.so*",
        "/usr/local/lib/librealsense2.so*",
        "/usr/lib/librealsense2.so*",
    ):
        matches = sorted(glob.glob(pat))
        if matches:
            return matches[0]
    return None


class CtypesRealSenseBackend:
    name = "librealsense2.so (ctypes)"

    def __init__(self, want_ir: bool = False, priority: str = "resolution"):
        so_path = _find_librealsense_so()
        if not so_path:
            raise RuntimeError("未找到 librealsense2.so 动态库")
        self.lib = ctypes.CDLL(so_path)
        self.want_ir = want_ir
        self.priority = priority
        self._bind_api()
        self._resolve_enums()
        self.ctx = None
        self.pipelines: List[Dict[str, Any]] = []

    def _bind_api(self):
        L = self.lib
        vp = ctypes.c_void_p
        vpp = ctypes.POINTER(ctypes.c_void_p)
        ci = ctypes.c_int
        cp = ctypes.c_char_p

        L.rs2_get_api_version.argtypes = [vpp]
        L.rs2_get_api_version.restype = ci
        L.rs2_get_error_message.argtypes = [vp]
        L.rs2_get_error_message.restype = cp
        L.rs2_free_error.argtypes = [vp]

        L.rs2_stream_to_string.argtypes = [ci]
        L.rs2_stream_to_string.restype = cp
        L.rs2_format_to_string.argtypes = [ci]
        L.rs2_format_to_string.restype = cp
        L.rs2_camera_info_to_string.argtypes = [ci]
        L.rs2_camera_info_to_string.restype = cp

        L.rs2_create_context.argtypes = [ci, vpp]
        L.rs2_create_context.restype = vp
        L.rs2_delete_context.argtypes = [vp]

        L.rs2_query_devices.argtypes = [vp, vpp]
        L.rs2_query_devices.restype = vp
        L.rs2_get_device_count.argtypes = [vp, vpp]
        L.rs2_get_device_count.restype = ci
        L.rs2_create_device.argtypes = [vp, ci, vpp]
        L.rs2_create_device.restype = vp
        L.rs2_delete_device.argtypes = [vp]
        L.rs2_delete_device_list.argtypes = [vp]

        L.rs2_supports_device_info.argtypes = [vp, ci, vpp]
        L.rs2_supports_device_info.restype = ci
        L.rs2_get_device_info.argtypes = [vp, ci, vpp]
        L.rs2_get_device_info.restype = cp

        L.rs2_query_sensors.argtypes = [vp, vpp]
        L.rs2_query_sensors.restype = vp
        L.rs2_get_sensors_count.argtypes = [vp, vpp]
        L.rs2_get_sensors_count.restype = ci
        L.rs2_create_sensor.argtypes = [vp, ci, vpp]
        L.rs2_create_sensor.restype = vp
        L.rs2_delete_sensor.argtypes = [vp]
        L.rs2_delete_sensor_list.argtypes = [vp]

        L.rs2_get_stream_profiles.argtypes = [vp, vpp]
        L.rs2_get_stream_profiles.restype = vp
        L.rs2_get_stream_profiles_count.argtypes = [vp, vpp]
        L.rs2_get_stream_profiles_count.restype = ci
        L.rs2_get_stream_profile.argtypes = [vp, ci, vpp]
        L.rs2_get_stream_profile.restype = vp
        L.rs2_delete_stream_profiles_list.argtypes = [vp]
        L.rs2_get_stream_profile_data.argtypes = [vp, ctypes.POINTER(ci), ctypes.POINTER(ci), ctypes.POINTER(ci), ctypes.POINTER(ci), ctypes.POINTER(ci), vpp]
        L.rs2_get_video_stream_resolution.argtypes = [vp, ctypes.POINTER(ci), ctypes.POINTER(ci), vpp]

        L.rs2_create_pipeline.argtypes = [vp, vpp]
        L.rs2_create_pipeline.restype = vp
        L.rs2_delete_pipeline.argtypes = [vp]
        L.rs2_create_config.argtypes = [vpp]
        L.rs2_create_config.restype = vp
        L.rs2_delete_config.argtypes = [vp]
        L.rs2_config_enable_device.argtypes = [vp, cp, vpp]
        L.rs2_config_enable_stream.argtypes = [vp, ci, ci, ci, ci, ci, ci, vpp]
        L.rs2_pipeline_start_with_config.argtypes = [vp, vp, vpp]
        L.rs2_pipeline_start_with_config.restype = vp
        L.rs2_pipeline_stop.argtypes = [vp, vpp]
        L.rs2_delete_pipeline_profile.argtypes = [vp]
        L.rs2_pipeline_wait_for_frames.argtypes = [vp, ctypes.c_uint, vpp]
        L.rs2_pipeline_wait_for_frames.restype = vp

        L.rs2_embedded_frames_count.argtypes = [vp, vpp]
        L.rs2_embedded_frames_count.restype = ci
        L.rs2_extract_frame.argtypes = [vp, ci, vpp]
        L.rs2_extract_frame.restype = vp
        L.rs2_get_frame_stream_profile.argtypes = [vp, vpp]
        L.rs2_get_frame_stream_profile.restype = vp
        L.rs2_get_frame_width.argtypes = [vp, vpp]
        L.rs2_get_frame_width.restype = ci
        L.rs2_get_frame_height.argtypes = [vp, vpp]
        L.rs2_get_frame_height.restype = ci
        L.rs2_get_frame_data.argtypes = [vp, vpp]
        L.rs2_get_frame_data.restype = vp
        L.rs2_get_frame_data_size.argtypes = [vp, vpp]
        L.rs2_get_frame_data_size.restype = ci
        L.rs2_release_frame.argtypes = [vp]

        # Colorizer + FrameQueue 用于将 Z16 深度图硬件着色为 RGB8
        L.rs2_create_colorizer.argtypes = [vpp]
        L.rs2_create_colorizer.restype = vp
        L.rs2_delete_processing_block.argtypes = [vp]
        L.rs2_create_frame_queue.argtypes = [ci, vpp]
        L.rs2_create_frame_queue.restype = vp
        L.rs2_delete_frame_queue.argtypes = [vp]
        L.rs2_start_processing_queue.argtypes = [vp, vp, vpp]
        L.rs2_process_frame.argtypes = [vp, vp, vpp]
        L.rs2_poll_for_frame.argtypes = [vp, vpp, vpp]
        L.rs2_poll_for_frame.restype = ci

    def _chk(self, err: ctypes.c_void_p):
        if err and err.value:
            msg = self.lib.rs2_get_error_message(err)
            text = msg.decode("utf-8", errors="replace") if msg else "librealsense2 error"
            self.lib.rs2_free_error(err)
            raise RuntimeError(text)

    def _resolve_enums(self):
        self.stream_ids: Dict[str, int] = {}
        self.format_ids: Dict[str, int] = {}
        self.info_ids: Dict[str, int] = {}
        for i in range(1, 20):
            s = self.lib.rs2_stream_to_string(i)
            if s:
                self.stream_ids[s.decode("utf-8", errors="ignore").lower()] = i
        for i in range(1, 45):
            s = self.lib.rs2_format_to_string(i)
            if s:
                self.format_ids[s.decode("utf-8", errors="ignore").lower()] = i
        for i in range(0, 20):
            s = self.lib.rs2_camera_info_to_string(i)
            if s:
                self.info_ids[s.decode("utf-8", errors="ignore").lower()] = i

    def _dev_info(self, dev: ctypes.c_void_p, key: str, default: str = "") -> str:
        cid = self.info_ids.get(key.lower())
        if cid is None:
            return default
        err = ctypes.c_void_p()
        sup = self.lib.rs2_supports_device_info(dev, cid, ctypes.byref(err))
        if err.value:
            self.lib.rs2_free_error(err)
            return default
        if not sup:
            return default
        val = self.lib.rs2_get_device_info(dev, cid, ctypes.byref(err))
        if err.value:
            self.lib.rs2_free_error(err)
            return default
        return val.decode("utf-8", errors="replace") if val else default

    def discover_and_start(self) -> List[Dict[str, Any]]:
        err = ctypes.c_void_p()
        api_ver = self.lib.rs2_get_api_version(ctypes.byref(err))
        self._chk(err)
        self.ctx = self.lib.rs2_create_context(api_ver, ctypes.byref(err))
        self._chk(err)

        dev_list = self.lib.rs2_query_devices(self.ctx, ctypes.byref(err))
        self._chk(err)
        cnt = self.lib.rs2_get_device_count(dev_list, ctypes.byref(err))
        self._chk(err)

        st_depth = self.stream_ids.get("depth", 1)
        st_color = self.stream_ids.get("color", 2)
        st_ir = self.stream_ids.get("infrared", 3)
        fmt_z16 = self.format_ids.get("z16", 1)
        fmt_rgb8 = self.format_ids.get("rgb8", 5)
        fmt_y8 = self.format_ids.get("y8", 9)

        started: List[Dict[str, Any]] = []
        try:
            for idx in range(cnt):
                dev = self.lib.rs2_create_device(dev_list, idx, ctypes.byref(err))
                self._chk(err)
                try:
                    dname = self._dev_info(dev, "name", "Intel RealSense #{}".format(idx + 1))
                    serial = self._dev_info(dev, "serial number", str(idx + 1))
                    usb_type = self._dev_info(dev, "usb type descriptor", "?")

                    depth_profs: List[Dict[str, Any]] = []
                    ir_profs: List[Dict[str, Any]] = []
                    color_profs: List[Dict[str, Any]] = []

                    slist = self.lib.rs2_query_sensors(dev, ctypes.byref(err))
                    self._chk(err)
                    scnt = self.lib.rs2_get_sensors_count(slist, ctypes.byref(err))
                    self._chk(err)
                    try:
                        for si in range(scnt):
                            sensor = self.lib.rs2_create_sensor(slist, si, ctypes.byref(err))
                            self._chk(err)
                            try:
                                plist = self.lib.rs2_get_stream_profiles(sensor, ctypes.byref(err))
                                self._chk(err)
                                pcnt = self.lib.rs2_get_stream_profiles_count(plist, ctypes.byref(err))
                                self._chk(err)
                                try:
                                    for pi in range(pcnt):
                                        sp = self.lib.rs2_get_stream_profile(plist, pi, ctypes.byref(err))
                                        if err.value:
                                            self.lib.rs2_free_error(err)
                                            err = ctypes.c_void_p()
                                            continue
                                        st_v, fmt_v, idx_v, uid_v, fps_v = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
                                        self.lib.rs2_get_stream_profile_data(sp, ctypes.byref(st_v), ctypes.byref(fmt_v), ctypes.byref(idx_v), ctypes.byref(uid_v), ctypes.byref(fps_v), ctypes.byref(err))
                                        if err.value:
                                            self.lib.rs2_free_error(err)
                                            err = ctypes.c_void_p()
                                            continue
                                        w_v, h_v = ctypes.c_int(), ctypes.c_int()
                                        self.lib.rs2_get_video_stream_resolution(sp, ctypes.byref(w_v), ctypes.byref(h_v), ctypes.byref(err))
                                        if err.value:
                                            self.lib.rs2_free_error(err)
                                            err = ctypes.c_void_p()
                                            continue
                                        item = {"width": w_v.value, "height": h_v.value, "fps": fps_v.value, "index": idx_v.value}
                                        if st_v.value == st_depth and fmt_v.value == fmt_z16:
                                            depth_profs.append(item)
                                        elif st_v.value == st_ir and fmt_v.value == fmt_y8 and idx_v.value in (0, 1):
                                            ir_profs.append(item)
                                        elif st_v.value == st_color and fmt_v.value == fmt_rgb8:
                                            color_profs.append(item)
                                finally:
                                    self.lib.rs2_delete_stream_profiles_list(plist)
                            finally:
                                self.lib.rs2_delete_sensor(sensor)
                    finally:
                        self.lib.rs2_delete_sensor_list(slist)
                finally:
                    self.lib.rs2_delete_device(dev)

                d_cands = select_best_stream_candidates(depth_profs, self.priority)
                c_cands = select_best_stream_candidates(color_profs, self.priority)
                ir_cands = select_best_stream_candidates(ir_profs, self.priority) if self.want_ir else []

                combo_plans: List[Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]] = []
                d_try = d_cands[:6] or [None]
                c_try = c_cands[:6] or [None]
                for dp in d_try:
                    ir_match = None
                    if ir_cands and dp:
                        for ip in ir_cands:
                            if ip["width"] == dp["width"] and ip["height"] == dp["height"] and ip["fps"] == dp["fps"]:
                                ir_match = ip
                                break
                    for cp in c_try:
                        combo_plans.append((dp, ir_match, cp))
                if self.want_ir:
                    for dp in d_try[:4]:
                        for cp in c_try[:4]:
                            combo_plans.append((dp, None, cp))
                if d_cands:
                    combo_plans.append((d_cands[0], None, None))
                if c_cands:
                    combo_plans.append((None, None, c_cands[0]))

                pipe = self.lib.rs2_create_pipeline(self.ctx, ctypes.byref(err))
                self._chk(err)
                active_prof = None
                active_info = None
                for dp, ip, cp in combo_plans:
                    cfg = self.lib.rs2_create_config(ctypes.byref(err))
                    self._chk(err)
                    try:
                        self.lib.rs2_config_enable_device(cfg, serial.encode("utf-8"), ctypes.byref(err))
                        self._chk(err)
                        if dp:
                            self.lib.rs2_config_enable_stream(cfg, st_depth, 0, dp["width"], dp["height"], fmt_z16, dp["fps"], ctypes.byref(err))
                            self._chk(err)
                        if ip:
                            self.lib.rs2_config_enable_stream(cfg, st_ir, ip.get("index", 1), ip["width"], ip["height"], fmt_y8, ip["fps"], ctypes.byref(err))
                            self._chk(err)
                        if cp:
                            self.lib.rs2_config_enable_stream(cfg, st_color, 0, cp["width"], cp["height"], fmt_rgb8, cp["fps"], ctypes.byref(err))
                            self._chk(err)
                        active_prof = self.lib.rs2_pipeline_start_with_config(pipe, cfg, ctypes.byref(err))
                        self._chk(err)
                        active_info = {"depth": dp, "ir": ip, "color": cp}
                        break
                    except Exception:
                        err = ctypes.c_void_p()
                    finally:
                        self.lib.rs2_delete_config(cfg)

                if not active_info:
                    self.lib.rs2_delete_pipeline(pipe)
                    continue

                colorizer = self.lib.rs2_create_colorizer(ctypes.byref(err))
                self._chk(err)
                queue = self.lib.rs2_create_frame_queue(2, ctypes.byref(err))
                self._chk(err)
                self.lib.rs2_start_processing_queue(colorizer, queue, ctypes.byref(err))
                self._chk(err)

                entry = {
                    "name": dname,
                    "serial": serial,
                    "usb_type": usb_type,
                    "pipe": pipe,
                    "pipe_profile": active_prof,
                    "colorizer": colorizer,
                    "queue": queue,
                    "streams": active_info,
                    "st_depth": st_depth,
                    "st_color": st_color,
                    "st_ir": st_ir,
                }
                self.pipelines.append(entry)
                started.append(entry)
        finally:
            self.lib.rs2_delete_device_list(dev_list)
        return started

    def poll_frames(self, timeout_ms: int = 1200) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for entry in self.pipelines:
            err = ctypes.c_void_p()
            frameset = self.lib.rs2_pipeline_wait_for_frames(entry["pipe"], int(timeout_ms), ctypes.byref(err))
            if err.value or not frameset:
                if err.value:
                    self.lib.rs2_free_error(err)
                continue
            prefix = entry["name"] if len(self.pipelines) == 1 else "{} ({})".format(entry["name"], entry["serial"][-4:])
            try:
                fcnt = self.lib.rs2_embedded_frames_count(frameset, ctypes.byref(err))
                if err.value:
                    self.lib.rs2_free_error(err)
                    continue
                for i in range(fcnt):
                    fr = self.lib.rs2_extract_frame(frameset, i, ctypes.byref(err))
                    if err.value or not fr:
                        if err.value:
                            self.lib.rs2_free_error(err)
                            err = ctypes.c_void_p()
                        continue
                    try:
                        sp = self.lib.rs2_get_frame_stream_profile(fr, ctypes.byref(err))
                        st_v, fmt_v, idx_v, uid_v, fps_v = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
                        self.lib.rs2_get_stream_profile_data(sp, ctypes.byref(st_v), ctypes.byref(fmt_v), ctypes.byref(idx_v), ctypes.byref(uid_v), ctypes.byref(fps_v), ctypes.byref(err))
                        w = self.lib.rs2_get_frame_width(fr, ctypes.byref(err))
                        h = self.lib.rs2_get_frame_height(fr, ctypes.byref(err))
                        if err.value or w <= 0 or h <= 0:
                            if err.value:
                                self.lib.rs2_free_error(err)
                                err = ctypes.c_void_p()
                            continue

                        if st_v.value == entry["st_depth"]:
                            # 通过 librealsense colorizer 着色为 RGB8；注意 rs2_process_frame 接管 fr 所有权
                            self.lib.rs2_process_frame(entry["colorizer"], fr, ctypes.byref(err))
                            fr = None  # 已移交所有权
                            if err.value:
                                self.lib.rs2_free_error(err)
                                err = ctypes.c_void_p()
                                continue
                            cfr = ctypes.c_void_p()
                            got = self.lib.rs2_poll_for_frame(entry["queue"], ctypes.byref(cfr), ctypes.byref(err))
                            if err.value:
                                self.lib.rs2_free_error(err)
                                err = ctypes.c_void_p()
                                continue
                            if got and cfr.value:
                                try:
                                    ptr = self.lib.rs2_get_frame_data(cfr, ctypes.byref(err))
                                    sz = self.lib.rs2_get_frame_data_size(cfr, ctypes.byref(err))
                                    if ptr and sz >= w * h * 3:
                                        raw = ctypes.string_at(ptr, w * h * 3)
                                        out.append({
                                            "key": "{}_depth".format(entry["serial"]),
                                            "title": "{} · Stereo Module (Depth)".format(prefix),
                                            "width": w,
                                            "height": h,
                                            "target_fps": fps_v.value,
                                            "rgb_bytes": raw,
                                            "extra": "Z16伪彩",
                                            "kind": "depth",
                                        })
                                finally:
                                    self.lib.rs2_release_frame(cfr)
                        elif st_v.value == entry["st_ir"]:
                            ptr = self.lib.rs2_get_frame_data(fr, ctypes.byref(err))
                            sz = self.lib.rs2_get_frame_data_size(fr, ctypes.byref(err))
                            if ptr and sz >= w * h:
                                raw = _gray8_to_rgb24(ctypes.string_at(ptr, w * h))
                                out.append({
                                    "key": "{}_ir".format(entry["serial"]),
                                    "title": "{} · Stereo Module (Infrared)".format(prefix),
                                    "width": w,
                                    "height": h,
                                    "target_fps": fps_v.value,
                                    "rgb_bytes": raw,
                                    "extra": "IR",
                                    "kind": "ir",
                                })
                        elif st_v.value == entry["st_color"]:
                            ptr = self.lib.rs2_get_frame_data(fr, ctypes.byref(err))
                            sz = self.lib.rs2_get_frame_data_size(fr, ctypes.byref(err))
                            if ptr and sz >= w * h * 3:
                                raw = ctypes.string_at(ptr, w * h * 3)
                                out.append({
                                    "key": "{}_color".format(entry["serial"]),
                                    "title": "{} · RGB Camera".format(prefix),
                                    "width": w,
                                    "height": h,
                                    "target_fps": fps_v.value,
                                    "rgb_bytes": raw,
                                    "extra": "RGB8",
                                    "kind": "color",
                                })
                    finally:
                        if fr:
                            self.lib.rs2_release_frame(fr)
            finally:
                self.lib.rs2_release_frame(frameset)
        return out

    def stop(self):
        for entry in self.pipelines:
            err = ctypes.c_void_p()
            try:
                self.lib.rs2_pipeline_stop(entry["pipe"], ctypes.byref(err))
            except Exception:
                pass
            for fn_name, key in (
                ("rs2_delete_pipeline_profile", "pipe_profile"),
                ("rs2_delete_pipeline", "pipe"),
                ("rs2_delete_processing_block", "colorizer"),
                ("rs2_delete_frame_queue", "queue"),
            ):
                if entry.get(key):
                    try:
                        getattr(self.lib, fn_name)(entry[key])
                    except Exception:
                        pass
        self.pipelines.clear()
        if self.ctx:
            try:
                self.lib.rs2_delete_context(self.ctx)
            except Exception:
                pass
            self.ctx = None


# ============================================================================
# 引擎 3：V4L2 + OpenCV 兜底（无 librealsense2 时仍能打开 D435）
# ============================================================================
class V4L2FallbackBackend:
    name = "V4L2/OpenCV 兜底"

    def __init__(self, want_ir: bool = False, priority: str = "resolution"):
        import cv2  # type: ignore
        self.cv2 = cv2
        self.want_ir = want_ir
        self.caps: List[Dict[str, Any]] = []

    def discover_and_start(self) -> List[Dict[str, Any]]:
        cv2 = self.cv2
        rs_nodes: List[Tuple[str, str]] = []
        for p in sorted(glob.glob("/sys/class/video4linux/video*")):
            try:
                with open(os.path.join(p, "name"), "r", encoding="utf-8", errors="ignore") as f:
                    nm = f.read().strip()
            except Exception:
                nm = ""
            if "realsense" in nm.lower() or "d435" in nm.lower():
                rs_nodes.append(("/dev/" + os.path.basename(p), nm))

        if not rs_nodes:
            return []

        opened: List[Dict[str, Any]] = []
        # 优先寻找 1 个彩色口 + 1 个深度/红外口
        for dev_path, nm in rs_nodes:
            cap = cv2.VideoCapture(dev_path, cv2.CAP_V4L2)
            if not cap.isOpened():
                continue
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1920)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)
            cap.set(cv2.CAP_PROP_FPS, 60)
            ok, frame = cap.read()
            if not ok or frame is None:
                cap.release()
                continue
            h, w = frame.shape[:2]
            fps = int(cap.get(cv2.CAP_PROP_FPS) or 30)
            kind = "color" if (len(frame.shape) == 3 and frame.shape[2] == 3) else "depth"
            entry = {
                "name": nm,
                "serial": dev_path,
                "usb_type": "V4L2",
                "dev_path": dev_path,
                "cap": cap,
                "width": w,
                "height": h,
                "fps": fps,
                "kind": kind,
            }
            self.caps.append(entry)
            opened.append(entry)
            if len(self.caps) >= 3:
                break
        return opened

    def poll_frames(self, timeout_ms: int = 500) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for entry in self.caps:
            ok, frame = entry["cap"].read()
            if not ok or frame is None:
                continue
            h, w = frame.shape[:2]
            if len(frame.shape) == 2:
                if frame.dtype.itemsize == 2:
                    raw, dist = _depth_z16_to_pseudo_rgb(frame.tobytes(), w, h)
                    extra = "中心距 {:.2f}m".format(dist) if dist else "Depth"
                else:
                    raw = _gray8_to_rgb24(frame.tobytes())
                    extra = "IR"
            else:
                raw = _bgr24_to_rgb24(frame.tobytes())
                extra = "RGB"
            out.append({
                "key": entry["dev_path"],
                "title": "{} ({})".format(entry["name"], entry["dev_path"]),
                "width": w,
                "height": h,
                "target_fps": entry["fps"],
                "rgb_bytes": raw,
                "extra": extra,
                "kind": entry["kind"],
            })
        return out

    def stop(self):
        for entry in self.caps:
            try:
                entry["cap"].release()
            except Exception:
                pass
        self.caps.clear()


def _create_backend(want_ir: bool, priority: str):
    errors: List[str] = []
    for cls in (PyRealSenseBackend, CtypesRealSenseBackend, V4L2FallbackBackend):
        try:
            be = cls(want_ir=want_ir, priority=priority)
            devs = be.discover_and_start()
            if devs:
                return be, devs, errors
            be.stop()
            errors.append("{}: 未扫描到已接入的 RealSense 设备".format(cls.name))
        except Exception as e:
            errors.append("{}: {}".format(cls.name, e))
    return None, [], errors


def run_gtk_viewer(args):
    """GTK3 原生全屏 2D 自适应预览界面（保持原始比例、不拉伸、不重叠）。"""
    import gi  # type: ignore
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # type: ignore

    css = Gtk.CssProvider()
    css.load_from_data(b"""
        window { background-color: #070b14; color: #e2e8f0; }
        .top-bar { background-color: #0f172a; border-bottom: 1px solid #1e293b; padding: 6px 12px; }
        .tile-box { background-color: #0b1222; border: 1px solid #1e293b; border-radius: 6px; }
        .tile-head { background-color: #131f36; border-bottom: 1px solid #1e293b; padding: 4px 10px; }
        .tile-title { color: #38bdf8; font-weight: bold; font-size: 13px; }
        .tile-meta { color: #86efac; font-family: monospace; font-size: 12px; }
        .status-lbl { color: #cbd5e1; font-size: 13px; }
        .warn-lbl { color: #fbbf24; font-size: 16px; font-weight: bold; }
        button { background: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 5px; padding: 4px 10px; }
        button:hover { border-color: #38bdf8; color: #ffffff; }
        .btn-danger { background: #7f1d1d; border-color: #ef4444; color: #fecaca; }
    """)
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    state: Dict[str, Any] = {
        "running": True,
        "fullscreen": bool(args.fullscreen),
        "backend": None,
        "want_ir": bool(args.enable_ir),
        "priority": args.priority,
        "show_depth": True,
        "show_ir": bool(args.enable_ir),
        "show_color": True,
        "tiles": {},       # key -> {box, img, meta_lbl, title_lbl, fps_times}
        "tile_order": [],
        "worker": None,
    }

    win = Gtk.Window(title="Jetson 产测 · RealSense D435 自动全屏 2D 预览")
    win.set_default_size(1440, 860)

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    win.add(root)

    # 顶部紧凑控制栏
    bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    bar.get_style_context().add_class("top-bar")
    root.pack_start(bar, False, False, 0)

    status_lbl = Gtk.Label(label="正在扫描 Intel RealSense D435 相机并自动开启最高分辨率 2D 流...")
    status_lbl.set_xalign(0.0)
    status_lbl.get_style_context().add_class("status-lbl")
    bar.pack_start(status_lbl, True, True, 0)

    chk_depth = Gtk.CheckButton(label="Stereo 深度")
    chk_depth.set_active(True)
    chk_ir = Gtk.CheckButton(label="Stereo 红外")
    chk_ir.set_active(bool(args.enable_ir))
    chk_color = Gtk.CheckButton(label="RGB 彩色")
    chk_color.set_active(True)
    bar.pack_start(chk_depth, False, False, 0)
    bar.pack_start(chk_ir, False, False, 0)
    bar.pack_start(chk_color, False, False, 0)

    btn_rescan = Gtk.Button(label="🔄 重新扫描")
    btn_fs = Gtk.Button(label="⛶ 全屏/窗口 (F11)")
    btn_orig = Gtk.Button(label="🔧 原版 Viewer")
    btn_close = Gtk.Button(label="✕ 关闭 (ESC)")
    btn_close.get_style_context().add_class("btn-danger")
    for b in (btn_rescan, btn_fs, btn_orig, btn_close):
        bar.pack_start(b, False, False, 0)

    # 主内容自适应网格容器
    grid = Gtk.Grid(row_spacing=8, column_spacing=8)
    grid.set_row_homogeneous(True)
    grid.set_column_homogeneous(True)
    grid.set_margin_top(8)
    grid.set_margin_bottom(8)
    grid.set_margin_start(8)
    grid.set_margin_end(8)
    root.pack_start(grid, True, True, 0)

    empty_lbl = Gtk.Label(label="正在检测 RealSense D435 相机...")
    empty_lbl.get_style_context().add_class("warn-lbl")
    grid.attach(empty_lbl, 0, 0, 1, 1)

    def _rebuild_grid_layout():
        for child in list(grid.get_children()):
            grid.remove(child)
        visible_keys = []
        for k in state["tile_order"]:
            t = state["tiles"].get(k)
            if not t:
                continue
            kind = t["kind"]
            if (kind == "depth" and not state["show_depth"]) or (kind == "ir" and not state["show_ir"]) or (kind == "color" and not state["show_color"]):
                continue
            visible_keys.append(k)
        if not visible_keys:
            grid.attach(empty_lbl, 0, 0, 1, 1)
            empty_lbl.show()
            return
        rows, cols = compute_adaptive_grid(len(visible_keys))
        for idx, k in enumerate(visible_keys):
            r = idx // cols
            c = idx % cols
            box = state["tiles"][k]["box"]
            grid.attach(box, c, r, 1, 1)
            box.show_all()

    def _update_frames_ui(frames: List[Dict[str, Any]]):
        if not state["running"]:
            return False
        now = time.time()
        layout_dirty = False
        for fr in frames:
            k = fr["key"]
            if k not in state["tiles"]:
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
                box.get_style_context().add_class("tile-box")
                head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                head.get_style_context().add_class("tile-head")
                t_lbl = Gtk.Label(label=fr["title"])
                t_lbl.set_xalign(0.0)
                t_lbl.get_style_context().add_class("tile-title")
                m_lbl = Gtk.Label(label="")
                m_lbl.set_xalign(1.0)
                m_lbl.get_style_context().add_class("tile-meta")
                head.pack_start(t_lbl, True, True, 0)
                head.pack_start(m_lbl, False, False, 0)
                img = Gtk.Image()
                img.set_hexpand(True)
                img.set_vexpand(True)
                box.pack_start(head, False, False, 0)
                box.pack_start(img, True, True, 0)
                state["tiles"][k] = {
                    "box": box,
                    "img": img,
                    "title_lbl": t_lbl,
                    "meta_lbl": m_lbl,
                    "kind": fr["kind"],
                    "fps_times": [],
                }
                state["tile_order"].append(k)
                layout_dirty = True

            tile = state["tiles"][k]
            ts_list = tile["fps_times"]
            ts_list.append(now)
            while len(ts_list) > 25 or (ts_list and now - ts_list[0] > 2.0):
                ts_list.pop(0)
            real_fps = (len(ts_list) - 1) / max(0.001, ts_list[-1] - ts_list[0]) if len(ts_list) >= 2 else 0.0

            w, h = fr["width"], fr["height"]
            extra = (" · " + fr["extra"]) if fr.get("extra") else ""
            tile["meta_lbl"].set_text("{}×{} @{}fps (实测 {:.1f} fps){}".format(w, h, fr.get("target_fps", 0), real_fps, extra))

            # 等比自适应缩放填充当前格子，绝不拉伸、不挤压、不撑破全屏布局
            alloc = tile["img"].get_allocation()
            max_w = max(240, alloc.width - 6)
            max_h = max(180, alloc.height - 6)
            scale = min(max_w / float(w), max_h / float(h))
            dst_w = max(16, int(w * scale))
            dst_h = max(16, int(h * scale))
            try:
                gbytes = GLib.Bytes.new(fr["rgb_bytes"])
                pb = GdkPixbuf.Pixbuf.new_from_bytes(gbytes, GdkPixbuf.Colorspace.RGB, False, 8, w, h, w * 3)
                if dst_w != w or dst_h != h:
                    pb = pb.scale_simple(dst_w, dst_h, GdkPixbuf.InterpType.BILINEAR)
                tile["img"].set_from_pixbuf(pb)
            except Exception:
                pass

        if layout_dirty:
            _rebuild_grid_layout()
        return False

    def _stop_backend():
        be = state.get("backend")
        state["backend"] = None
        if be:
            try:
                be.stop()
            except Exception:
                pass

    def _capture_loop():
        while state["running"]:
            be = state.get("backend")
            if be is None:
                GLib.idle_add(status_lbl.set_text, "🔍 正在扫描已接入的 Intel RealSense D435 相机...")
                be, devs, errs = _create_backend(want_ir=state["want_ir"], priority=state["priority"])
                if not state["running"]:
                    if be:
                        be.stop()
                    return
                if not be or not devs:
                    tip = "⚠ 未检测到 Intel RealSense D435 相机，请插入 USB3.0 口（自动重连中）\n" + " | ".join(errs[:2])
                    GLib.idle_add(status_lbl.set_text, "⚠ 未检测到 D435 相机，每 2 秒自动重连...")
                    GLib.idle_add(empty_lbl.set_text, tip)
                    time.sleep(2.0)
                    continue
                state["backend"] = be
                names = ", ".join("{} [USB {}]".format(d.get("name", "D435"), d.get("usb_type", "?")) for d in devs)
                GLib.idle_add(status_lbl.set_text, "✅ 已自动开启 2D 流 ({})：{}".format(be.name, names))

            try:
                frames = be.poll_frames(timeout_ms=1000)
                if frames and state["running"]:
                    GLib.idle_add(_update_frames_ui, frames)
            except Exception:
                _stop_backend()
                time.sleep(1.0)

    def _on_toggle(_w):
        state["show_depth"] = chk_depth.get_active()
        new_ir = chk_ir.get_active()
        state["show_color"] = chk_color.get_active()
        if new_ir != state["want_ir"]:
            state["want_ir"] = new_ir
            state["show_ir"] = new_ir
            # 切换红外需重启 pipeline
            state["tiles"].clear()
            state["tile_order"].clear()
            _stop_backend()
        else:
            state["show_ir"] = new_ir
        _rebuild_grid_layout()

    def _on_rescan(_w):
        state["tiles"].clear()
        state["tile_order"].clear()
        _rebuild_grid_layout()
        _stop_backend()

    def _toggle_fs(_w=None):
        if state["fullscreen"]:
            win.unfullscreen()
            state["fullscreen"] = False
        else:
            win.fullscreen()
            state["fullscreen"] = True

    def _open_original_viewer(_w):
        _quit_all()
        try:
            subprocess.Popen(["realsense-viewer"])
        except Exception:
            pass

    def _quit_all(_w=None, _ev=None):
        state["running"] = False
        _stop_backend()
        Gtk.main_quit()

    def _on_key(_w, ev):
        if ev.keyval == Gdk.KEY_Escape:
            _quit_all()
            return True
        if ev.keyval == Gdk.KEY_F11:
            _toggle_fs()
            return True
        return False

    chk_depth.connect("toggled", _on_toggle)
    chk_ir.connect("toggled", _on_toggle)
    chk_color.connect("toggled", _on_toggle)
    btn_rescan.connect("clicked", _on_rescan)
    btn_fs.connect("clicked", _toggle_fs)
    btn_orig.connect("clicked", _open_original_viewer)
    btn_close.connect("clicked", _quit_all)
    win.connect("key-press-event", _on_key)
    win.connect("destroy", _quit_all)

    win.show_all()
    if state["fullscreen"]:
        win.fullscreen()

    t = threading.Thread(target=_capture_loop, daemon=True)
    state["worker"] = t
    t.start()
    Gtk.main()


def main():
    parser = argparse.ArgumentParser(description="Jetson RealSense D435 自动全屏 2D 预览器")
    parser.add_argument("--enable-ir", action="store_true", help="同时开启 Stereo 红外流 (Infrared)")
    parser.add_argument("--priority", choices=("resolution", "fps"), default="resolution", help="高分辨率优先或高帧率优先")
    parser.add_argument("--no-fullscreen", dest="fullscreen", action="store_false", default=True, help="窗口模式打开（默认全屏）")
    args = parser.parse_args()

    try:
        run_gtk_viewer(args)
    except Exception as e:
        print("[ERROR] D435 自动预览启动异常: {}".format(e), flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
