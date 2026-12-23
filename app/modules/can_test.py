#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块 (5) CAN / CANFD 分组测试：
- 自动检测系统 can* 接口
- 默认 can0 <-> can1，支持最多 3 组并行/顺序配置
- 支持经典 CAN 多档波特率 + CANFD 仲裁段(bitrate)/数据段(dbitrate) 组合测试
- 原生 Linux SocketCAN (AF_CAN / CAN_RAW / CAN_RAW_FD_FRAMES)，不依赖 python3-can 离线包
"""

import os
import secrets
import select
import socket
import struct
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..utils import LOG_BUS, read_text, run_cmd

_CAN_LOCK = threading.Lock()
_SOL_CAN_RAW = getattr(socket, "SOL_CAN_RAW", 101)
_CAN_RAW_FD_FRAMES = getattr(socket, "CAN_RAW_FD_FRAMES", 5)
_CAN_FMT = "<IB3x8s"          # struct can_frame (16 bytes)
_CANFD_FMT = "<IBB2x64s"      # struct canfd_frame (72 bytes)
_CANFD_BRS = 0x01             # Bit Rate Switch


def list_can_interfaces() -> List[Dict[str, Any]]:
    """扫描所有 CAN 网络接口及其状态/比特率。"""
    net_dir = "/sys/class/net"
    if not os.path.isdir(net_dir):
        return []
    result = []
    for name in sorted(n for n in os.listdir(net_dir) if n.startswith("can")):
        oper = read_text(os.path.join(net_dir, name, "operstate"), "down")
        det = run_cmd(f"ip -details link show {name}", timeout=4).stdout
        result.append({
            "iface": name,
            "state": oper.upper(),
            "details": " ".join(ln.strip() for ln in det.splitlines()[:3]),
        })
    return result


def configure_can_interface(iface: str, bitrate: int, fd: bool = False, dbitrate: int = 0) -> Tuple[bool, str]:
    """配置 CAN/CANFD 接口波特率并 UP。"""
    run_cmd(f"ip link set {iface} down", timeout=5)
    if fd:
        db = int(dbitrate) if dbitrate else int(bitrate) * 2
        cmd = f"ip link set {iface} up type can bitrate {int(bitrate)} dbitrate {db} berr-reporting on fd on"
    else:
        cmd = f"ip link set {iface} up type can bitrate {int(bitrate)} berr-reporting on"
    r = run_cmd(cmd, timeout=5)
    if r.returncode != 0:
        # 部分控制器不支持 berr-reporting，降级重试
        if fd:
            db = int(dbitrate) if dbitrate else int(bitrate) * 2
            cmd2 = f"ip link set {iface} up type can bitrate {int(bitrate)} dbitrate {db} fd on"
        else:
            cmd2 = f"ip link set {iface} up type can bitrate {int(bitrate)}"
        r = run_cmd(cmd2, timeout=5)
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or "配置失败").strip()
    return True, "OK"


def _open_raw_can(iface: str, fd: bool) -> socket.socket:
    sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    if fd:
        sock.setsockopt(_SOL_CAN_RAW, _CAN_RAW_FD_FRAMES, 1)
    sock.bind((iface,))
    sock.setblocking(False)
    return sock


def _pack_frame(can_id: int, payload: bytes, fd: bool) -> bytes:
    if fd:
        padded = payload.ljust(64, b"\x00")[:64]
        return struct.pack(_CANFD_FMT, can_id, len(payload), _CANFD_BRS, padded)
    padded = payload.ljust(8, b"\x00")[:8]
    return struct.pack(_CAN_FMT, can_id, len(payload), padded)


def _unpack_frame(raw: bytes, fd: bool) -> Tuple[int, bytes]:
    if len(raw) == 72:
        cid, length, _flags, data = struct.unpack(_CANFD_FMT, raw)
        return cid & 0x1FFFFFFF, data[:length]
    cid, length, data = struct.unpack(_CAN_FMT, raw[:16])
    return cid & 0x1FFFFFFF, data[:length]


def _send_and_verify_pair(
    tx_if: str,
    rx_if: str,
    frame_count: int,
    timeout_s: float,
    fd: bool,
    stop_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    tx_sock = rx_sock = None
    ok_cnt = 0
    latencies_ms: List[float] = []
    errors: List[str] = []
    payload_len = 16 if fd else 8
    test_id = 0x123
    proto = "CANFD" if fd else "CAN"

    try:
        tx_sock = _open_raw_can(tx_if, fd=fd)
        rx_sock = _open_raw_can(rx_if, fd=fd)
        # 清空残留缓存
        while select.select([rx_sock], [], [], 0.01)[0]:
            rx_sock.recv(128)

        for seq in range(frame_count):
            if stop_event and stop_event.is_set():
                errors.append("测试已中止")
                break
            payload = bytes([seq & 0xFF]) + secrets.token_bytes(payload_len - 1)
            frame = _pack_frame(test_id, payload, fd=fd)
            t0 = time.perf_counter()
            tx_sock.send(frame)
            deadline = time.time() + timeout_s
            matched = False
            lat_ms = 0.0
            while time.time() < deadline:
                if stop_event and stop_event.is_set():
                    break
                remain = min(0.1, max(0.01, deadline - time.time()))
                ready, _, _ = select.select([rx_sock], [], [], remain)
                if not ready:
                    continue
                raw = rx_sock.recv(128)
                got_id, got_data = _unpack_frame(raw, fd=fd)
                if got_id == test_id and got_data == payload:
                    matched = True
                    lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    latencies_ms.append(lat_ms)
                    break
            if matched:
                ok_cnt += 1
                if frame_count <= 20 or seq % max(1, frame_count // 10) == 0:
                    LOG_BUS.log(
                        "can",
                        "{} {}->{} id=0x{:X} seq={:02d} [{}] {}ms OK".format(
                            proto, tx_if, rx_if, test_id, seq, payload[:8].hex(), lat_ms
                        ),
                        "INFO",
                    )
            else:
                if stop_event and stop_event.is_set():
                    errors.append("测试已中止")
                    break
                err_s = "seq={} 超时/校验不匹配".format(seq)
                errors.append(err_s)
                LOG_BUS.log("can", "{} {}->{} id=0x{:X} {}".format(proto, tx_if, rx_if, test_id, err_s), "FAIL")
    except Exception as e:
        errors.append(str(e))
        LOG_BUS.log("can", "{} {}->{} 异常: {}".format(proto, tx_if, rx_if, e), "FAIL")
    finally:
        for s in (tx_sock, rx_sock):
            if s:
                try:
                    s.close()
                except Exception:
                    pass

    return {
        "direction": f"{tx_if} -> {rx_if}",
        "ok": ok_cnt,
        "total": frame_count,
        "passed": ok_cnt == frame_count and len(errors) == 0,
        "avg_latency_ms": round(sum(latencies_ms) / len(latencies_ms), 2) if latencies_ms else None,
        "errors": errors[:3],
    }


def run_can_test(can_cfg: Dict[str, Any], stop_event: Optional[threading.Event] = None) -> Dict[str, Any]:
    """执行 CAN/CANFD 分组（最多 3 组）多波特率组合双向收发测试。"""
    groups = [g for g in can_cfg.get("groups", [])[:3] if g.get("enabled", True)]
    profiles = [p for p in can_cfg.get("profiles", []) if p.get("enabled", True)]
    frame_count = max(1, int(can_cfg.get("frame_count", 10)))
    timeout_s = max(0.2, float(can_cfg.get("timeout_s", 1.0)))

    if not groups:
        return {"name": "CAN/CANFD 分组测试", "passed": False, "detail": "未启用任何 CAN 测试组", "results": []}
    if not profiles:
        profiles = [{"label": "CANFD 1M/5M", "fd": True, "bitrate": 1000000, "dbitrate": 5000000}]

    LOG_BUS.log("can", f"开始 CAN 测试：{len(groups)} 组 × {len(profiles)} 种波特率方案，每方向 {frame_count} 帧")
    all_records = []
    all_passed = True

    with _CAN_LOCK:
        for prof in profiles:
            if stop_event and stop_event.is_set():
                break
            label = prof.get("label") or (
                f"CANFD {prof.get('bitrate')}/{prof.get('dbitrate')}" if prof.get("fd") else f"CAN {prof.get('bitrate')}"
            )
            fd = bool(prof.get("fd", False))
            bitrate = int(prof.get("bitrate", 500000))
            dbitrate = int(prof.get("dbitrate", 0))

            for grp in groups:
                if stop_event and stop_event.is_set():
                    break
                gname = grp.get("name") or f"{grp.get('tx')} <-> {grp.get('rx')}"
                if_a = grp.get("tx", "can0").strip()
                if_b = grp.get("rx", "can1").strip()

                ok_a, msg_a = configure_can_interface(if_a, bitrate, fd=fd, dbitrate=dbitrate)
                ok_b, msg_b = configure_can_interface(if_b, bitrate, fd=fd, dbitrate=dbitrate)
                if not (ok_a and ok_b):
                    err = f"接口配置失败: {if_a}({msg_a}), {if_b}({msg_b})"
                    LOG_BUS.log("can", f"[{label}] {gname}: {err}", "FAIL")
                    all_passed = False
                    all_records.append({
                        "group": gname, "profile": label, "fd": fd,
                        "bitrate": bitrate, "dbitrate": dbitrate,
                        "passed": False, "detail": err, "ab": None, "ba": None,
                    })
                    continue

                time.sleep(0.25)
                ab = _send_and_verify_pair(if_a, if_b, frame_count, timeout_s, fd=fd, stop_event=stop_event)
                ba = _send_and_verify_pair(if_b, if_a, frame_count, timeout_s, fd=fd, stop_event=stop_event)
                passed = ab["passed"] and ba["passed"]
                if not passed:
                    all_passed = False
                detail = f"{if_a}->{if_b} {ab['ok']}/{frame_count}, {if_b}->{if_a} {ba['ok']}/{frame_count}"
                if ab.get("avg_latency_ms") is not None:
                    detail += f" (平均延迟 {ab['avg_latency_ms']}ms)"
                LOG_BUS.log("can", f"[{label}] {gname}: {detail}", "PASS" if passed else "FAIL")
                all_records.append({
                    "group": gname, "profile": label, "fd": fd,
                    "bitrate": bitrate, "dbitrate": dbitrate,
                    "passed": passed, "detail": detail, "ab": ab, "ba": ba,
                })

    ok_cnt = sum(1 for r in all_records if r["passed"])
    summary = f"{ok_cnt}/{len(all_records)} 项 CAN/CANFD 测试通过"
    return {
        "name": "CAN/CANFD 分组测试",
        "passed": all_passed,
        "detail": summary,
        "results": all_records,
    }
