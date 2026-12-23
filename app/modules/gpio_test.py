#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块 (1) GPIO 跑马灯测试：
- 支持形式1（物理引脚名称，如 PQ.04 / PZ.07，默认）与形式2（内核全局编号，如 677 / 300）切换
- 自动解析 /sys/kernel/debug/gpio 与 gpioinfo 建立 名称 <-> 编号 映射表
- 支持 1~8 组 DO/DI 灵活增减、单组输出/读取调试、跑马灯自动校验
"""

import os
import re
import shutil
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..utils import LOG_BUS, run_cmd

_GPIO_LOCK = threading.Lock()
_PIN_MAP_CACHE: Dict[str, Any] = {"ts": 0.0, "name_to_num": {}, "num_to_name": {}, "chips": []}


def parse_debug_gpio(force: bool = False) -> Dict[str, Any]:
    """解析 /sys/kernel/debug/gpio，返回 {name_to_num, num_to_name, chips}。"""
    now = time.time()
    if not force and _PIN_MAP_CACHE["name_to_num"] and (now - _PIN_MAP_CACHE["ts"] < 30):
        return _PIN_MAP_CACHE

    name_to_num: Dict[str, int] = {}
    num_to_name: Dict[int, str] = {}
    chips: List[Dict[str, Any]] = []

    raw = ""
    if os.path.isfile("/sys/kernel/debug/gpio"):
        try:
            with open("/sys/kernel/debug/gpio", "r", encoding="utf-8", errors="replace") as f:
                raw = f.read()
        except Exception:
            raw = ""
    if not raw:
        r = run_cmd("cat /sys/kernel/debug/gpio 2>/dev/null", timeout=5)
        raw = r.stdout

    for line in raw.splitlines():
        m_chip = re.match(r"^(gpiochip\d+):\s+GPIOs\s+(\d+)-(\d+),\s+(.*)$", line.strip())
        if m_chip:
            chips.append({
                "chip": m_chip.group(1),
                "base": int(m_chip.group(2)),
                "end": int(m_chip.group(3)),
                "desc": m_chip.group(4),
            })
            continue
        # 格式如:  gpio-512 (PAA.00              ) 或 gpio-517 (PAA.05 |Power )
        m_pin = re.match(r"^\s*gpio-(\d+)\s+\(([^|)]+)", line)
        if m_pin:
            num = int(m_pin.group(1))
            pname = m_pin.group(2).strip()
            if pname:
                name_to_num[pname] = num
                name_to_num[pname.upper()] = num
                num_to_name[num] = pname

    _PIN_MAP_CACHE.update({
        "ts": now,
        "name_to_num": name_to_num,
        "num_to_name": num_to_name,
        "chips": chips,
    })
    return _PIN_MAP_CACHE


def resolve_gpio_pin(mode: str, pin_name: str = "", pin_num: Optional[int] = None) -> Tuple[int, str]:
    """根据当前编号模式（name=形式1 / number=形式2）解析出 (全局编号, 显示名)。"""
    mapping = parse_debug_gpio()
    pname = (pin_name or "").strip()

    if mode == "number":
        if pin_num is None or str(pin_num).strip() == "":
            raise ValueError(f"形式2模式下缺少 GPIO 数字编号 (引脚名={pname})")
        num = int(pin_num)
        resolved_name = pname or mapping["num_to_name"].get(num, f"gpio{num}")
        return num, resolved_name

    # mode == "name" (形式1，默认)
    if pname:
        # 优先在 /sys/kernel/debug/gpio 中查找引脚名对应的全局内核编号
        if pname in mapping["name_to_num"]:
            return mapping["name_to_num"][pname], pname
        if pname.upper() in mapping["name_to_num"]:
            return mapping["name_to_num"][pname.upper()], pname
        # 如果当前系统未映射到该引脚名，但配置里带了数字编号（例如 N100 的 DO.00 对应 300），兜底使用配置编号
        if pin_num is not None and str(pin_num).strip() != "":
            return int(pin_num), pname
        # 如果用户直接在名称框里输入了纯数字
        if pname.isdigit():
            return int(pname), f"gpio{pname}"
        raise ValueError(f"未在 /sys/kernel/debug/gpio 中找到引脚名 '{pname}'，请检查名称或切换为形式2直接输入内核编号")

    if pin_num is not None and str(pin_num).strip() != "":
        num = int(pin_num)
        return num, mapping["num_to_name"].get(num, f"gpio{num}")
    raise ValueError("GPIO 引脚名称与编号均为空")


class SysfsGPIO:
    """兼容 Jetson 两种 sysfs 导出路径（/sys/class/gpio/<PQ.04> 与 /sys/class/gpio/gpio<num>）。"""

    def __init__(self, export_num: int, pin_name: str, direction: str):
        self.export_num = int(export_num)
        self.pin_name = (pin_name or "").strip()
        self.path = self._ensure_exported()
        with open(f"{self.path}/direction", "w", encoding="utf-8") as f:
            f.write(direction)

    def _candidate_paths(self) -> List[str]:
        paths = [f"/sys/class/gpio/gpio{self.export_num}"]
        if self.pin_name:
            paths.insert(0, f"/sys/class/gpio/{self.pin_name}")
        return paths

    def _find_existing(self) -> Optional[str]:
        for p in self._candidate_paths():
            if os.path.isdir(p):
                return p
        return None

    def _ensure_exported(self) -> str:
        existing = self._find_existing()
        if existing:
            return existing
        for _ in range(3):
            try:
                with open("/sys/class/gpio/export", "w", encoding="utf-8") as f:
                    f.write(str(self.export_num))
            except OSError:
                pass
            time.sleep(0.12)
            existing = self._find_existing()
            if existing:
                return existing
        raise FileNotFoundError(
            f"GPIO 导出失败: 编号={self.export_num}, 名称={self.pin_name or '-'}（请确认 root 权限、引脚未被内核占用且编号有效）"
        )

    def set_value(self, val: int):
        with open(f"{self.path}/value", "w", encoding="utf-8") as f:
            f.write("1" if int(val) else "0")

    def get_value(self) -> int:
        with open(f"{self.path}/value", "r", encoding="utf-8") as f:
            return int(f.read().strip())


class GpiodGPIO:
    """基于 libgpiod (gpioset/gpioget/gpiofind) 的现代 GPIO 驱动（适配 Thor / Ubuntu 24.04 等无 sysfs 或新内核）。"""

    def __init__(self, chip: Any, line: int, pin_name: str, direction: str, export_num: Optional[int] = None):
        self.chip = str(chip)
        self.line = int(line)
        self.pin_name = (pin_name or "").strip()
        self.direction = direction
        self.export_num = export_num
        self.path = "gpiod:{}:{}".format(self.chip, self.line)
        self._last_val = 0
        # 释放可能占用的 sysfs 导出，避免与 gpiod 冲突
        if export_num is not None and os.path.exists("/sys/class/gpio/gpio{}".format(export_num)):
            try:
                with open("/sys/class/gpio/unexport", "w", encoding="utf-8") as f:
                    f.write(str(export_num))
            except Exception:
                pass

    def set_value(self, val: int):
        v = 1 if int(val) else 0
        # 兼容 libgpiod v1 (--mode=exit) 与 v2 (-t 0 / 直接设置)
        r = run_cmd(["gpioset", "--mode=exit", self.chip, "{}={}".format(self.line, v)], timeout=3)
        if r.returncode != 0:
            r2 = run_cmd(["gpioset", "-c", self.chip, "-t", "0", "{}={}".format(self.line, v)], timeout=3)
            if r2.returncode != 0:
                raise RuntimeError("gpioset 失败 ({}:{}={}): {}".format(self.chip, self.line, v, (r.stderr or r2.stderr or "").strip()))
        self._last_val = v

    def get_value(self) -> int:
        r = run_cmd(["gpioget", self.chip, str(self.line)], timeout=3)
        if r.returncode != 0:
            r2 = run_cmd(["gpioget", "-c", self.chip, "--numeric", str(self.line)], timeout=3)
            if r2.returncode != 0:
                raise RuntimeError("gpioget 失败 ({}:{}): {}".format(self.chip, self.line, (r.stderr or r2.stderr or "").strip()))
            r = r2
        txt = (r.stdout or "").strip()
        m = re.search(r"([01])\s*$", txt)
        if m:
            return int(m.group(1))
        if "active" in txt.lower():
            return 0 if "inactive" in txt.lower() else 1
        raise RuntimeError("gpioget 输出无法解析: {}".format(txt))


def _resolve_gpiod_chip_line(pin_name: str, chip: Any = None, line: Any = None) -> Optional[Tuple[str, int]]:
    """优先使用配置给定的 (chip, line)，否则通过 gpiofind <pin_name> 查询。"""
    if chip is not None and str(chip).strip() != "" and line is not None and str(line).strip() != "":
        return str(chip).strip(), int(line)
    pname = (pin_name or "").strip()
    if pname and shutil.which("gpiofind"):
        r = run_cmd(["gpiofind", pname], timeout=3)
        parts = (r.stdout or "").strip().split()
        if r.returncode == 0 and len(parts) >= 2 and parts[1].isdigit():
            return parts[0], int(parts[1])
    return None


def _open_gpio_device(
    mode: str,
    pin_name: str,
    pin_num: Optional[int],
    direction: str,
    chip: Any = None,
    line: Any = None,
) -> Tuple[Any, int, str]:
    """统一打开 GPIO（支持 libgpiod + sysfs 双后端自动切换）。"""
    has_gpiod = bool(shutil.which("gpioset") and shutil.which("gpioget"))
    explicit_gpiod = (chip is not None and str(chip).strip() != "" and line is not None and str(line).strip() != "")

    num: Optional[int] = None
    label = (pin_name or "").strip()
    try:
        num, label = resolve_gpio_pin(mode, pin_name, pin_num)
    except Exception:
        if not has_gpiod:
            raise
        if pin_num is not None and str(pin_num).strip() != "":
            num = int(pin_num)
        label = label or (str(num) if num is not None else "gpio")

    # 1. 若配置显式带 chip/line 或系统无 /sys/class/gpio/export，则优先走 libgpiod
    sysfs_ok = os.path.exists("/sys/class/gpio/export")
    if has_gpiod and (explicit_gpiod or not sysfs_ok):
        cl = _resolve_gpiod_chip_line(label, chip=chip, line=line)
        if cl is not None:
            dev = GpiodGPIO(cl[0], cl[1], label, direction, export_num=num)
            return dev, (num if num is not None else cl[1]), label

    # 2. 尝试传统 sysfs，若导出失败且可用 libgpiod 则自动平滑降级到 libgpiod
    if num is not None and sysfs_ok:
        try:
            dev = SysfsGPIO(num, label, direction)
            return dev, num, label
        except Exception:
            if has_gpiod:
                cl = _resolve_gpiod_chip_line(label, chip=chip, line=line)
                if cl is not None:
                    dev = GpiodGPIO(cl[0], cl[1], label, direction, export_num=num)
                    return dev, num, label
            raise

    if has_gpiod:
        cl = _resolve_gpiod_chip_line(label, chip=chip, line=line)
        if cl is not None:
            dev = GpiodGPIO(cl[0], cl[1], label, direction, export_num=num)
            return dev, (num if num is not None else cl[1]), label

    raise FileNotFoundError(
        "GPIO 不可用: 名称={}, 编号={}（未找到 sysfs 导出节点且 gpiofind 未定位到引脚）".format(label or "-", num)
    )


def set_gpio_level(
    mode: str,
    pin_name: str,
    pin_num: Optional[int],
    level: int,
    chip: Any = None,
    line: Any = None,
) -> Dict[str, Any]:
    """设置单个 GPIO 输出电平（供 GPIO 调试及 RS485/RS232 模式切换共用，自动兼容 libgpiod 与 sysfs）。"""
    with _GPIO_LOCK:
        g, num, label = _open_gpio_device(mode, pin_name, pin_num, "out", chip=chip, line=line)
        g.set_value(1 if int(level) else 0)
        readback = int(level) if isinstance(g, GpiodGPIO) else g.get_value()
    return {"num": num, "name": label, "path": g.path, "level": readback}


def get_gpio_level(
    mode: str,
    pin_name: str,
    pin_num: Optional[int],
    chip: Any = None,
    line: Any = None,
) -> Dict[str, Any]:
    """读取单个 GPIO 输入电平（自动兼容 libgpiod 与 sysfs）。"""
    with _GPIO_LOCK:
        g, num, label = _open_gpio_device(mode, pin_name, pin_num, "in", chip=chip, line=line)
        val = g.get_value()
    return {"num": num, "name": label, "path": g.path, "level": val}


def get_gpio_catalog() -> Dict[str, Any]:
    """返回系统 /sys/kernel/debug/gpio 映射摘要，供前端自动补全与参考。"""
    data = parse_debug_gpio(force=True)
    pins = [{"num": num, "name": name} for num, name in sorted(data["num_to_name"].items())]
    return {
        "sysfs_available": os.path.exists("/sys/class/gpio/export"),
        "chips": data["chips"],
        "pin_count": len(pins),
        "pins": pins,
    }


def run_gpio_marquee_test(
    gpio_cfg: Dict[str, Any],
    stop_event: Optional[threading.Event] = None,
    state_cb=None,
) -> Dict[str, Any]:
    """执行一次完整的 GPIO 跑马灯（DO0..DOn 逐路拉高校验 -> 逐路拉低校验）。"""
    mode = gpio_cfg.get("mode", "name")
    settle_s = max(0.02, float(gpio_cfg.get("settle_ms", 100)) / 1000.0)
    marquee_delay_s = max(0.0, float(gpio_cfg.get("marquee_delay_ms", 150)) / 1000.0)
    groups = gpio_cfg.get("groups", [])[:8]

    LOG_BUS.log("gpio", f"开始 GPIO 跑马灯测试（模式={'形式1-引脚名' if mode == 'name' else '形式2-内核编号'}，共 {len(groups)} 组）")
    if not groups:
        return {"name": "GPIO 跑马灯测试", "passed": False, "detail": "未配置任何 DI/DO 组", "groups": []}

    group_results: List[Dict[str, Any]] = []
    errors: List[str] = []
    handles: List[Tuple[int, Dict[str, Any], Optional[SysfsGPIO], Optional[SysfsGPIO]]] = []

    with _GPIO_LOCK:
        # 1. 初始化并导出所有启用组的 DO / DI
        for idx, grp in enumerate(groups):
            gid = grp.get("id", idx)
            if not grp.get("enabled", True):
                group_results.append({
                    "id": gid, "enabled": False, "status": "SKIP",
                    "do_label": grp.get("do_name") or str(grp.get("do_num", "")),
                    "di_label": grp.get("di_name") or str(grp.get("di_num", "")),
                    "do_val": None, "di_val": None, "high_ok": None, "low_ok": None, "error": "已屏蔽",
                })
                continue
            try:
                do_dev, do_num, do_label = _open_gpio_device(
                    mode, grp.get("do_name", ""), grp.get("do_num"), "out",
                    chip=grp.get("do_chip"), line=grp.get("do_line"),
                )
                di_dev, di_num, di_label = _open_gpio_device(
                    mode, grp.get("di_name", ""), grp.get("di_num"), "in",
                    chip=grp.get("di_chip"), line=grp.get("di_line"),
                )
                item = {
                    "id": gid, "enabled": True, "status": "READY",
                    "do_num": do_num, "do_label": do_label,
                    "di_num": di_num, "di_label": di_label,
                    "do_val": 0, "di_val": 0,
                    "high_ok": None, "low_ok": None, "error": "",
                }
                group_results.append(item)
                handles.append((len(group_results) - 1, item, do_dev, di_dev))
            except Exception as e:
                err = f"组{gid} 初始化失败: {e}"
                errors.append(err)
                LOG_BUS.log("gpio", err, "FAIL")
                group_results.append({
                    "id": gid, "enabled": True, "status": "FAIL",
                    "do_label": grp.get("do_name") or str(grp.get("do_num", "")),
                    "di_label": grp.get("di_name") or str(grp.get("di_num", "")),
                    "do_val": None, "di_val": None, "high_ok": False, "low_ok": False, "error": str(e),
                })

        if state_cb:
            state_cb(group_results)

        # 2. 跑马灯阶段 A：依次拉高 DO -> 读 DI == 1
        for _, item, do_dev, di_dev in handles:
            if stop_event and stop_event.is_set():
                break
            try:
                do_dev.set_value(1)
                item["do_val"] = 1
                time.sleep(settle_s)
                actual = di_dev.get_value()
                item["di_val"] = actual
                item["high_ok"] = (actual == 1)
                if actual != 1:
                    msg = f"组{item['id']} 拉高 {item['do_label']}(#{item['do_num']})=1 -> {item['di_label']}(#{item['di_num']})={actual} (期望1)"
                    errors.append(msg)
                    item["error"] = msg
                    item["status"] = "FAIL"
                    LOG_BUS.log("gpio", msg, "FAIL")
                else:
                    item["status"] = "HIGH_OK"
                    LOG_BUS.log("gpio", f"组{item['id']} 跑马灯拉高: DO={item['do_label']}(1) -> DI={item['di_label']}(1) OK")
                if state_cb:
                    state_cb(group_results)
                if marquee_delay_s:
                    time.sleep(marquee_delay_s)
            except Exception as e:
                msg = f"组{item['id']} 拉高异常: {e}"
                errors.append(msg)
                item["error"] = msg
                item["high_ok"] = False
                item["status"] = "FAIL"

        # 3. 跑马灯阶段 B：依次拉低 DO -> 读 DI == 0
        for _, item, do_dev, di_dev in handles:
            if stop_event and stop_event.is_set():
                break
            try:
                do_dev.set_value(0)
                item["do_val"] = 0
                time.sleep(settle_s)
                actual = di_dev.get_value()
                item["di_val"] = actual
                item["low_ok"] = (actual == 0)
                if actual != 0:
                    msg = f"组{item['id']} 拉低 {item['do_label']}(#{item['do_num']})=0 -> {item['di_label']}(#{item['di_num']})={actual} (期望0)"
                    errors.append(msg)
                    item["error"] = (item["error"] + "; " + msg).strip("; ")
                    item["status"] = "FAIL"
                    LOG_BUS.log("gpio", msg, "FAIL")
                else:
                    if item["high_ok"]:
                        item["status"] = "PASS"
                    LOG_BUS.log("gpio", f"组{item['id']} 跑马灯拉低: DO={item['do_label']}(0) -> DI={item['di_label']}(0) OK")
                if state_cb:
                    state_cb(group_results)
                if marquee_delay_s:
                    time.sleep(marquee_delay_s)
            except Exception as e:
                msg = f"组{item['id']} 拉低异常: {e}"
                errors.append(msg)
                item["error"] = msg
                item["low_ok"] = False
                item["status"] = "FAIL"

    enabled_cnt = sum(1 for g in group_results if g["enabled"])
    pass_cnt = sum(1 for g in group_results if g["status"] == "PASS")
    passed = (len(errors) == 0 and enabled_cnt > 0)
    detail = f"{pass_cnt}/{enabled_cnt} 组跑马灯拉高/拉低校验通过" if passed else "; ".join(errors[:4])
    LOG_BUS.log("gpio", f"GPIO 跑马灯测试结束: {detail}", "PASS" if passed else "FAIL")
    return {
        "name": "GPIO 跑马灯测试",
        "passed": passed,
        "detail": detail,
        "mode": mode,
        "groups": group_results,
    }
