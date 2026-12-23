#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块 (4) I2C 测试：
- 自动扫描全部 /dev/i2c-* 总线及在线设备地址
- 自动定位 0x3C（及 0x3D）SSD1306 OLED 并真实点亮（优先 luma.oled，缺失时内置原生 /dev/i2c-* SSD1306 驱动兜底）
- 支持 GMSL 0x6B 驱动绑定 (UU) 检测
"""

import concurrent.futures
try:
    import fcntl
except ImportError:
    fcntl = None  # Windows 单元测试兼容
import glob
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from ..utils import LOG_BUS, read_text, run_cmd

_I2C_SLAVE = 0x0703


def list_i2c_buses() -> List[Dict[str, Any]]:
    """枚举全部 /dev/i2c-* 总线与适配器名称。"""
    buses = []
    for path in sorted(glob.glob("/dev/i2c-*"), key=lambda p: int(p.split("-")[-1]) if p.split("-")[-1].isdigit() else 999):
        suffix = path.split("-")[-1]
        if not suffix.isdigit():
            continue
        bus_num = int(suffix)
        adapter_name = read_text(f"/sys/class/i2c-adapter/i2c-{bus_num}/name", "i2c-adapter")
        buses.append({"bus": bus_num, "path": path, "name": adapter_name})
    return buses


_SKIP_SLOW_ADAPTER_KEYWORDS = ("igb bb", "nvidia i2c adapter", "dp aux", "ddc")


def _is_slow_internal_bus(adapter_name: str) -> bool:
    low = (adapter_name or "").lower()
    return any(k in low for k in _SKIP_SLOW_ADAPTER_KEYWORDS)


def scan_i2c_bus(bus: int, include_slow: bool = False) -> Dict[str, Any]:
    """扫描单条 I2C 总线，返回发现的所有地址及 UU 状态。"""
    adapter_name = read_text(f"/sys/class/i2c-adapter/i2c-{bus}/name", "i2c-adapter")
    if not include_slow and _is_slow_internal_bus(adapter_name):
        return {
            "bus": bus,
            "path": f"/dev/i2c-{bus}",
            "name": f"{adapter_name} (内部网卡/显示总线，已跳过)",
            "devices": [],
            "has_3c": False,
            "has_6b_uu": False,
            "skipped": True,
        }
    r = run_cmd(["i2cdetect", "-y", "-r", str(bus)], timeout=3.0)
    addrs: List[Dict[str, str]] = []
    if r.returncode == 0:
        for line in r.stdout.splitlines()[1:]:
            if ":" not in line:
                continue
            prefix, rest = line.split(":", 1)
            prefix = prefix.strip()
            if len(prefix) != 2:
                continue
            row_base = int(prefix, 16)
            cells = rest.split()
            for col, cell in enumerate(cells):
                if cell in ("--", ""):
                    continue
                addr = row_base + col
                addrs.append({
                    "addr": f"0x{addr:02X}",
                    "status": "UU" if cell.upper() == "UU" else "ACK",
                })
    return {
        "bus": bus,
        "path": f"/dev/i2c-{bus}",
        "name": adapter_name,
        "devices": addrs,
        "has_3c": any(a["addr"] in ("0x3C", "0x3D") for a in addrs),
        "has_6b_uu": any(a["addr"] == "0x6B" and a["status"] == "UU" for a in addrs),
        "skipped": False,
    }


def scan_all_i2c_buses() -> List[Dict[str, Any]]:
    """并发扫描系统中所有 I2C 总线，大幅缩短多总线（如 Thor 17 条总线）耗时。"""
    buses = list_i2c_buses()
    if not buses:
        return []
    results: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(buses))) as pool:
        futs = [pool.submit(scan_i2c_bus, b["bus"]) for b in buses]
        for fut in futs:
            try:
                results.append(fut.result())
            except Exception:
                pass
    results.sort(key=lambda x: x["bus"])
    return results


def _native_ssd1306_light_up(bus: int, addr: int, hold_s: float = 1.5) -> Tuple[bool, str]:
    """零依赖原生 /dev/i2c-* SSD1306 点亮测试（全亮棋盘格闪烁后清屏，验证屏幕与总线真实通讯）。"""
    path = f"/dev/i2c-{bus}"
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.ioctl(fd, _I2C_SLAVE, addr)
        init_cmds = [
            0xAE, 0x20, 0x00, 0xB0, 0xC8, 0x00, 0x10, 0x40,
            0x81, 0xCF, 0xA1, 0xA6, 0xA8, 0x3F, 0xA4, 0xD3,
            0x00, 0xD5, 0x80, 0xD9, 0xF1, 0xDA, 0x12, 0xDB,
            0x40, 0x8D, 0x14, 0xAF,
        ]
        os.write(fd, bytes([0x00] + init_cmds))
        # 写入点亮图案（全亮边框 + 斑马纹）
        for page in range(8):
            os.write(fd, bytes([0x00, 0xB0 + page, 0x00, 0x10]))
            pattern = 0xFF if page in (0, 7) else 0xAA
            os.write(fd, bytes([0x40] + [pattern] * 128))
        time.sleep(hold_s)
        # 清屏并休眠
        for page in range(8):
            os.write(fd, bytes([0x00, 0xB0 + page, 0x00, 0x10]))
            os.write(fd, bytes([0x40] + [0x00] * 128))
        os.write(fd, bytes([0x00, 0xAE]))
        return True, f"原生 I2C 驱动成功点亮 SSD1306 (i2c-{bus} 0x{addr:02X})"
    finally:
        os.close(fd)


def light_up_oled(bus: int, addr: int = 0x3C, text: str = "OLED PASS", hold_s: float = 1.5) -> Tuple[bool, str]:
    """优先使用 luma.oled 点亮显示文字与时间；未安装时自动切换原生 SSD1306 驱动。"""
    try:
        from luma.core.interface.serial import i2c as luma_i2c  # type: ignore
        from luma.core.render import canvas  # type: ignore
        from luma.oled.device import ssd1306  # type: ignore
        from PIL import ImageFont  # type: ignore

        for attempt in range(3):
            try:
                serial_if = luma_i2c(port=bus, address=addr)
                device = ssd1306(serial_if)
                try:
                    font = ImageFont.truetype("DejaVuSansMono.ttf", 14)
                except Exception:
                    font = ImageFont.load_default()
                now_time = datetime.now().astimezone(timezone(timedelta(hours=8)))
                with canvas(device) as draw:
                    draw.rectangle(device.bounding_box, outline="white", fill="black")
                    draw.text((2, 2), text[:18], fill="white", font=font)
                    draw.text((2, 22), f"i2c-{bus} 0x{addr:02X}", fill="white", font=font)
                    draw.text((2, 42), now_time.strftime("%H:%M:%S"), fill="white", font=font)
                time.sleep(hold_s)
                device.clear()
                device.cleanup()
                return True, f"luma.oled 成功点亮 i2c-{bus} 0x{addr:02X}"
            except OSError as e:
                if e.errno == 16 and attempt < 2:
                    time.sleep(0.5)
                    continue
                return False, str(e)
    except ImportError:
        try:
            return _native_ssd1306_light_up(bus, addr, hold_s=hold_s)
        except Exception as e:
            return False, str(e)
    except Exception as e:
        return False, str(e)
    return False, "OLED 点亮超时"


def run_i2c_test(i2c_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """扫描所有 I2C 总线，自动寻找 0x3C 并点亮，同时按配置校验 GMSL 0x6B(UU)。"""
    target_addr = int(str(i2c_cfg.get("oled_addr", "0x3C")), 16)
    oled_buses = i2c_cfg.get("oled_buses") or []
    check_gmsl = bool(i2c_cfg.get("check_gmsl", False))
    gmsl_buses = i2c_cfg.get("gmsl_buses") or [2]
    oled_text = i2c_cfg.get("oled_text", "TEST PASS")

    LOG_BUS.log("i2c", f"开始全总线 I2C 扫描（目标 OLED=0x{target_addr:02X}，检查GMSL={check_gmsl}）")
    all_buses = scan_all_i2c_buses()
    active_bus_logs = []
    for b in all_buses:
        if b["devices"]:
            addrs = ",".join(d["addr"] + ("(UU)" if d["status"] == "UU" else "") for d in b["devices"][:8])
            active_bus_logs.append("i2c-{}:[{}]".format(b["bus"], addrs))
    if active_bus_logs:
        LOG_BUS.log("i2c", "发现设备总线: " + " | ".join(active_bus_logs[:6]), "INFO")

    # 1. 查找 0x3C / 0x3D
    found_oled_hits: List[Tuple[int, int]] = []
    for b in all_buses:
        if oled_buses and b["bus"] not in oled_buses:
            continue
        for d in b["devices"]:
            a_val = int(d["addr"], 16)
            if a_val in (target_addr, 0x3C, 0x3D):
                found_oled_hits.append((b["bus"], a_val))

    oled_ok = False
    oled_detail = "未在任何 I2C 总线上扫描到 0x3C 设备"
    for bnum, addr in found_oled_hits:
        ok, msg = light_up_oled(bnum, addr, text=oled_text, hold_s=1.2)
        if ok:
            oled_ok = True
            oled_detail = msg
            LOG_BUS.log("i2c", msg, "PASS")
            break
        else:
            oled_detail = f"i2c-{bnum} 0x{addr:02X} 点亮失败: {msg}"

    # 2. 检查 GMSL 0x6B UU
    gmsl_ok = True
    gmsl_detail = "未启用 GMSL 0x6B 校验"
    if check_gmsl:
        bus_map = {b["bus"]: b for b in all_buses}
        missing = [f"i2c-{gb}" for gb in gmsl_buses if not bus_map.get(gb, {}).get("has_6b_uu")]
        if missing:
            gmsl_ok = False
            gmsl_detail = f"GMSL 0x6B 未绑定(UU): {', '.join(missing)}"
            LOG_BUS.log("i2c", gmsl_detail, "FAIL")
        else:
            gmsl_detail = f"GMSL 0x6B(UU) 通过: {', '.join(f'i2c-{g}' for g in gmsl_buses)}"
            LOG_BUS.log("i2c", gmsl_detail, "PASS")

    passed = oled_ok and gmsl_ok
    detail = f"OLED: {oled_detail}" + (f" | {gmsl_detail}" if check_gmsl else "")
    LOG_BUS.log("i2c", f"I2C 测试完成: {detail}", "PASS" if passed else "FAIL")
    return {
        "name": "I2C 总线 & 0x3C OLED 测试",
        "passed": passed,
        "detail": detail,
        "oled_ok": oled_ok,
        "gmsl_ok": gmsl_ok,
        "buses": all_buses,
    }
