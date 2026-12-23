#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块 (2) COM 口测试（RS485 差分回环 / RS232 自回环 / 高低电平切换 / 类 CuteCom 调试）。"""

import glob
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..utils import LOG_BUS
from .gpio_test import set_gpio_level

FRAME_HEAD = b"\xAA\x55"
_SERIAL_LOCK = threading.Lock()


def scan_serial_ports() -> List[Dict[str, str]]:
    """自动扫描系统已有串口，并关联 /dev/serial/by-id 描述。"""
    by_id_map: Dict[str, str] = {}
    for link in sorted(glob.glob("/dev/serial/by-id/*")):
        real = os.path.realpath(link)
        by_id_map[real] = os.path.basename(link)

    patterns = ["/dev/ttyTHS*", "/dev/ttyAMA*", "/dev/ttyUSB*", "/dev/ttyACM*", "/dev/ttyS*"]
    seen = set()
    ports: List[Dict[str, str]] = []
    for pat in patterns:
        for path in sorted(glob.glob(pat)):
            if path in seen:
                continue
            # 过滤 ttyS4+ 等无效空设备（保留 ttyS0-3）
            if path.startswith("/dev/ttyS"):
                suffix = path.replace("/dev/ttyS", "")
                if suffix.isdigit() and int(suffix) > 3:
                    continue
            seen.add(path)
            desc = by_id_map.get(path, "")
            if not desc:
                if "ttyTHS" in path or "ttyAMA" in path:
                    desc = "Jetson 板载 UART"
                elif "ttyUSB" in path:
                    desc = "USB 转串口"
                elif "ttyACM" in path:
                    desc = "USB CDC ACM 串口"
                else:
                    desc = "标准串口"
            ports.append({
                "device": path,
                "name": os.path.basename(path),
                "desc": desc,
            })
    return ports


def _crc8_sum(data: bytes) -> int:
    return sum(data) & 0xFF


def _make_frame(seq8: int, payload: bytes) -> bytes:
    body = bytes([seq8 & 0xFF, len(payload)]) + payload
    return FRAME_HEAD + body + bytes([_crc8_sum(FRAME_HEAD + body)])


def _try_parse_frame(buf: bytearray) -> Optional[Tuple[int, bytes]]:
    idx = buf.find(FRAME_HEAD)
    if idx < 0:
        if len(buf) > 1024:
            del buf[:-1]
        return None
    if idx > 0:
        del buf[:idx]
    if len(buf) < 5:
        return None
    seq8 = buf[2]
    ln = buf[3]
    frame_len = 2 + 2 + ln + 1
    if len(buf) < frame_len:
        return None
    raw = bytes(buf[:frame_len])
    del buf[:frame_len]
    if raw[-1] != _crc8_sum(raw[:-1]):
        return None
    return seq8, raw[4:-1]


def _recv_frame(ser, seq8: int, timeout: float) -> Optional[bytes]:
    buf = bytearray()
    deadline = time.time() + timeout
    while time.time() < deadline:
        chunk = ser.read(256)
        if chunk:
            buf += chunk
            while True:
                parsed = _try_parse_frame(buf)
                if not parsed:
                    break
                if parsed[0] == seq8:
                    return parsed[1]
        else:
            time.sleep(0.002)
    return None


def _apply_mode_gpio(
    gpio_mode: str,
    pin_name: str,
    pin_num: Optional[int],
    level: int,
    tag: str,
    chip: Any = None,
    line: Any = None,
):
    if not (pin_name or "").strip() and (pin_num is None or str(pin_num).strip() == "") and (chip is None or line is None):
        return
    res = set_gpio_level(gpio_mode, pin_name, pin_num, level, chip=chip, line=line)
    LOG_BUS.log("serial", f"设置 {tag} 模式控制脚 {res['name']}(#{res['num']}) = {level}")


def set_port_mode_level(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """手动设置某个串口的模式控制 GPIO 高/低电平（默认 RS485=0, RS232=1）。"""
    gpio_mode = cfg.get("gpio_mode", "name")
    pin_name = cfg.get("gpio_name", "")
    pin_num = cfg.get("gpio_num")
    chip = cfg.get("chip")
    line = cfg.get("line")
    level = int(cfg.get("level", 0))
    res = set_gpio_level(gpio_mode, pin_name, pin_num, level, chip=chip, line=line)
    LOG_BUS.log("serial", f"手动切换串口电平: {res['name']}(#{res['num']}) -> {'高电平(1)' if level else '低电平(0)'}")
    return {"ok": True, **res}


def run_rs485_test(serial_cfg: Dict[str, Any], stop_event: Optional[threading.Event] = None) -> Dict[str, Any]:
    """RS485 差分对双向收发测试（支持自定义多组、自定义高低电平）。"""
    try:
        import serial
    except ImportError:
        return {"name": "RS485 双向测试", "passed": False, "detail": "未安装 pyserial (python3-serial)", "groups": []}

    baud = int(serial_cfg.get("baudrate", 115200))
    frame_count = int(serial_cfg.get("frame_count", 5))
    timeout_s = float(serial_cfg.get("timeout_s", 1.0))
    level = int(serial_cfg.get("rs485_level", 0))  # 默认低电平 0
    gpio_mode = serial_cfg.get("gpio_mode", "name")
    groups = [g for g in serial_cfg.get("rs485_groups", []) if g.get("enabled", True)]

    LOG_BUS.log("rs485", f"开始 RS485 测试: {len(groups)} 组, 波特率={baud}, 模式电平={level}")
    if not groups:
        return {"name": "RS485 双向测试", "passed": False, "detail": "未启用任何 RS485 测试组", "groups": []}

    results = []
    all_ok = True

    with _SERIAL_LOCK:
        for grp in groups:
            if stop_event and stop_event.is_set():
                break
            gname = grp.get("name") or f"{grp.get('port_a')} <-> {grp.get('port_b')}"
            port_a = grp.get("port_a", "").strip()
            port_b = grp.get("port_b", "").strip()
            g_errors = []
            ab_ok = 0
            ba_ok = 0
            ser_a = ser_b = None
            try:
                _apply_mode_gpio(
                    gpio_mode, grp.get("gpio_a_name", ""), grp.get("gpio_a_num"), level,
                    f"RS485 {gname}-A", chip=grp.get("gpio_a_chip"), line=grp.get("gpio_a_line"),
                )
                _apply_mode_gpio(
                    gpio_mode, grp.get("gpio_b_name", ""), grp.get("gpio_b_num"), level,
                    f"RS485 {gname}-B", chip=grp.get("gpio_b_chip"), line=grp.get("gpio_b_line"),
                )
                time.sleep(0.12)

                ser_a = serial.Serial(port_a, baud, timeout=0.05)
                ser_b = serial.Serial(port_b, baud, timeout=0.05)
                ser_a.reset_input_buffer()
                ser_b.reset_input_buffer()

                for direction, tx_name, rx_name, tx_ser, rx_ser in (
                    ("A->B", os.path.basename(port_a), os.path.basename(port_b), ser_a, ser_b),
                    ("B->A", os.path.basename(port_b), os.path.basename(port_a), ser_b, ser_a),
                ):
                    if stop_event and stop_event.is_set():
                        break
                    rx_ser.reset_input_buffer()
                    for seq in range(frame_count):
                        if stop_event and stop_event.is_set():
                            break
                        seq8 = seq & 0xFF
                        payload = bytes([seq8]) + b"\x55\xAA\x33\xCC\x12\x34\x56"
                        frame = _make_frame(seq8, payload)
                        tx_ser.write(frame)
                        tx_ser.flush()
                        time.sleep(0.005)
                        got = _recv_frame(rx_ser, seq8, timeout_s)
                        if got == payload:
                            if direction == "A->B":
                                ab_ok += 1
                            else:
                                ba_ok += 1
                            LOG_BUS.log("rs485", f"TX/RX {tx_name}->{rx_name} seq={seq8:02d} [{frame.hex()}] OK ({len(frame)}B)", "INFO")
                        else:
                            err_s = f"{direction} seq={seq8} 失败(收={got.hex() if got else '无'})"
                            g_errors.append(err_s)
                            LOG_BUS.log("rs485", f"TX/RX {tx_name}->{rx_name} {err_s}", "FAIL")
            except Exception as e:
                g_errors.append(str(e))
            finally:
                for s in (ser_a, ser_b):
                    if s:
                        try:
                            s.close()
                        except Exception:
                            pass

            passed = len(g_errors) == 0 and ab_ok == frame_count and ba_ok == frame_count
            if not passed:
                all_ok = False
            detail = f"{port_a}->{port_b}: {ab_ok}/{frame_count}, {port_b}->{port_a}: {ba_ok}/{frame_count}"
            if g_errors:
                detail += " | " + "; ".join(g_errors[:2])
            LOG_BUS.log("rs485", f"RS485 {gname}: {detail}", "PASS" if passed else "FAIL")
            results.append({
                "name": gname, "port_a": port_a, "port_b": port_b,
                "ab_ok": ab_ok, "ba_ok": ba_ok, "total": frame_count,
                "passed": passed, "detail": detail,
            })

    pass_cnt = sum(1 for r in results if r["passed"])
    summary = f"{pass_cnt}/{len(results)} 组 RS485 双向回环通过"
    return {"name": "RS485 双向测试", "passed": all_ok, "detail": summary, "groups": results}


def run_rs232_test(serial_cfg: Dict[str, Any], stop_event: Optional[threading.Event] = None) -> Dict[str, Any]:
    """RS232 单口自回环测试（RX-TX 短接，支持自定义多组、默认高电平 1）。"""
    try:
        import serial
    except ImportError:
        return {"name": "RS232 自回环测试", "passed": False, "detail": "未安装 pyserial (python3-serial)", "groups": []}

    baud = int(serial_cfg.get("baudrate", 115200))
    frame_count = int(serial_cfg.get("frame_count", 5))
    timeout_s = float(serial_cfg.get("timeout_s", 1.0))
    level = int(serial_cfg.get("rs232_level", 1))  # 默认高电平 1
    gpio_mode = serial_cfg.get("gpio_mode", "name")
    groups = [g for g in serial_cfg.get("rs232_groups", []) if g.get("enabled", True)]

    LOG_BUS.log("rs232", f"开始 RS232 自回环测试: {len(groups)} 组, 波特率={baud}, 模式电平={level}")
    if not groups:
        return {"name": "RS232 自回环测试", "passed": False, "detail": "未启用任何 RS232 测试组", "groups": []}

    results = []
    all_ok = True

    with _SERIAL_LOCK:
        for grp in groups:
            if stop_event and stop_event.is_set():
                break
            gname = grp.get("name") or grp.get("port", "")
            port = grp.get("port", "").strip()
            g_errors = []
            ok_cnt = 0
            ser = None
            try:
                _apply_mode_gpio(
                    gpio_mode, grp.get("gpio_name", ""), grp.get("gpio_num"), level,
                    f"RS232 {gname}", chip=grp.get("gpio_chip"), line=grp.get("gpio_line"),
                )
                time.sleep(0.12)
                ser = serial.Serial(port, baud, timeout=0.05)
                ser.reset_input_buffer()
                ser.reset_output_buffer()

                for seq in range(frame_count):
                    if stop_event and stop_event.is_set():
                        break
                    seq8 = seq & 0xFF
                    payload = bytes([seq8]) + b"\xA5\x5A\x23\x20\xDE\xAD\xBE"
                    frame = _make_frame(seq8, payload)
                    ser.write(frame)
                    ser.flush()
                    time.sleep(0.005)
                    got = _recv_frame(ser, seq8, timeout_s)
                    if got == payload:
                        ok_cnt += 1
                        LOG_BUS.log("rs232", f"TX/RX {os.path.basename(port)} seq={seq8:02d} [{frame.hex()}] OK ({len(frame)}B)", "INFO")
                    else:
                        err_s = f"seq={seq8} 失败(收={got.hex() if got else '无'})"
                        g_errors.append(err_s)
                        LOG_BUS.log("rs232", f"TX/RX {os.path.basename(port)} {err_s}", "FAIL")
            except Exception as e:
                g_errors.append(str(e))
            finally:
                if ser:
                    try:
                        ser.close()
                    except Exception:
                        pass

            passed = len(g_errors) == 0 and ok_cnt == frame_count
            if not passed:
                all_ok = False
            detail = f"{port} 自回环 {ok_cnt}/{frame_count}" + (f" | {'; '.join(g_errors[:2])}" if g_errors else "")
            LOG_BUS.log("rs232", f"RS232 {gname}: {detail}", "PASS" if passed else "FAIL")
            results.append({
                "name": gname, "port": port, "ok_cnt": ok_cnt, "total": frame_count,
                "passed": passed, "detail": detail,
            })

    pass_cnt = sum(1 for r in results if r["passed"])
    summary = f"{pass_cnt}/{len(results)} 组 RS232 自回环通过"
    return {"name": "RS232 自回环测试", "passed": all_ok, "detail": summary, "groups": results}


def cutecom_transceive(req: Dict[str, Any]) -> Dict[str, Any]:
    """类 CuteCom 串口调试：打开指定串口发送 ASCII/HEX 数据并读取返回。"""
    try:
        import serial
    except ImportError:
        return {"ok": False, "error": "未安装 pyserial"}

    port = req.get("port", "").strip()
    baud = int(req.get("baudrate", 115200))
    data_str = req.get("data", "")
    is_hex = bool(req.get("hex", False))
    append_crlf = bool(req.get("crlf", False))
    wait_ms = max(50, min(5000, int(req.get("wait_ms", 300))))

    if not port:
        return {"ok": False, "error": "请选择串口设备"}

    try:
        if is_hex:
            clean_hex = data_str.replace(" ", "").replace("0x", "").replace(",", "")
            tx_bytes = bytes.fromhex(clean_hex) if clean_hex else b""
        else:
            tx_bytes = data_str.encode("utf-8")
            if append_crlf:
                tx_bytes += b"\r\n"
    except Exception as e:
        return {"ok": False, "error": f"发送数据格式错误: {e}"}

    with _SERIAL_LOCK:
        ser = None
        try:
            ser = serial.Serial(port, baud, timeout=0.05)
            ser.reset_input_buffer()
            if tx_bytes:
                ser.write(tx_bytes)
                ser.flush()
            deadline = time.time() + wait_ms / 1000.0
            rx = bytearray()
            while time.time() < deadline:
                chunk = ser.read(512)
                if chunk:
                    rx += chunk
                else:
                    time.sleep(0.01)
            rx_bytes = bytes(rx)
            LOG_BUS.log("serial", f"CuteCom [{port}@{baud}] TX({len(tx_bytes)}B) RX({len(rx_bytes)}B)")
            return {
                "ok": True,
                "port": port,
                "baudrate": baud,
                "tx_hex": " ".join("{:02X}".format(b) for b in tx_bytes),
                "tx_len": len(tx_bytes),
                "rx_hex": " ".join("{:02X}".format(b) for b in rx_bytes),
                "rx_text": rx_bytes.decode("utf-8", errors="replace"),
                "rx_len": len(rx_bytes),
            }
        except Exception as e:
            return {"ok": False, "error": str(e)}
        finally:
            if ser:
                try:
                    ser.close()
                except Exception:
                    pass
