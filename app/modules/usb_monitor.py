#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块 (9) USB 接口实时识别、物理拓扑锁定与速率校验：
- 优先读取 /sys/bus/usb/devices 获取每个物理 USB 口永久不变的拓扑路径（如 2-2.1 / 1-2.1），
  自动配对同一物理座子（含 Type-C / 板载 Hub）的 USB3.0 与 USB2.0 伴生通道；不可用时回退 lsusb -t 层级栈解析
- 完整保留热插拔实时监控与事件历史记录
- 支持两种产测校验模式（按型号配置自动切换）：
  * 模式 A（推荐）：配置了固定物理口清单 usb.ports 时，逐口校验（支持 USB3.0+ ≥5000M / USB2.0 兼容键鼠与U盘 / USB2.0 高速 ≥480M），精准报出坏口与降速口
  * 模式 B（兜底）：usb.ports 为空时，按 expected_usb3_count / expected_usb2_count 数量校验，同时支持按 ignore_keywords 排除板载内部模块（如 5G/蓝牙）
"""

import os
import re
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from ..utils import LOG_BUS, run_cmd, ts_now

_USB_LOCK = threading.Lock()
_LAST_SNAPSHOT: Dict[str, Dict[str, Any]] = {}
_EVENT_HISTORY: List[Dict[str, Any]] = []

SYSFS_USB_ROOT = "/sys/bus/usb/devices"

_IFACE_CLASS_MAP = {
    "01": "Audio",
    "02": "CDC/通信",
    "03": "HID(键鼠)",
    "06": "Imaging",
    "07": "Printer",
    "08": "Mass Storage",
    "09": "Hub",
    "0a": "CDC-Data",
    "0e": "Video",
    "e0": "Wireless/蓝牙",
    "ef": "Misc",
    "fe": "App Specific",
    "ff": "Vendor Specific",
}

_INTERNAL_HINTS = (
    ("rm500", "疑似板载5G模组"),
    ("quectel", "疑似板载5G/LTE模组"),
    ("fibocom", "疑似板载5G/LTE模组"),
    ("sierra wireless", "疑似板载蜂窝模组"),
    ("bluetooth", "疑似板载蓝牙"),
    ("btusb", "疑似板载蓝牙"),
    ("realtek semiconductor corp. bluetooth", "疑似板载蓝牙"),
)


def _read_sysfs(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read().strip()
    except Exception:
        return ""


def _parse_speed(raw: str) -> Any:
    txt = str(raw or "").strip().rstrip("Mm")
    if not txt:
        return 0
    try:
        v = float(txt)
        return int(v) if v.is_integer() else v
    except Exception:
        return 0


def _proto_label(speed_mbps: Any) -> str:
    try:
        s = float(speed_mbps or 0)
    except Exception:
        s = 0.0
    if s >= 20000:
        return "USB3.2 20G"
    if s >= 10000:
        return "USB3.2 10G"
    if s >= 5000:
        return "USB3.0 5G"
    if s >= 480:
        return "USB2.0 480M"
    if s >= 12:
        return "USB1.1 12M"
    if s > 0:
        return "USB1.0 1.5M"
    return "未知"


def _detect_internal_hint(desc: str, classes: List[str], drivers: List[str]) -> str:
    hay = " ".join([desc or ""] + list(classes or []) + list(drivers or [])).lower()
    for kw, tip in _INTERNAL_HINTS:
        if kw in hay:
            return tip
    return ""


def _parse_lsusb_names() -> Dict[str, Dict[str, Any]]:
    """解析 lsusb 输出为 {'Bus2-Dev2': {bus, dev, vid_pid, desc}}。"""
    out = run_cmd("lsusb", timeout=5).stdout
    info: Dict[str, Dict[str, Any]] = {}
    for ln in out.splitlines():
        m = re.match(r"Bus\s+(\d+)\s+Device\s+(\d+):\s+ID\s+([0-9a-fA-F:]+)\s*(.*)", ln.strip())
        if m:
            bus = int(m.group(1))
            dev = int(m.group(2))
            key = "Bus{}-Dev{}".format(bus, dev)
            info[key] = {
                "bus": bus,
                "dev": dev,
                "vid_pid": m.group(3),
                "desc": m.group(4).strip() or m.group(3),
            }
    return info


def _peer_port_to_dev_path(peer_name: str) -> str:
    """将内核端口目录名（如 usb1-port1 或 1-2-port3）转换为设备物理路径（如 1-1 或 1-2.3）。"""
    m_root = re.match(r"^usb(\d+)-port(\d+)$", peer_name)
    if m_root:
        return "{}-{}".format(int(m_root.group(1)), int(m_root.group(2)))
    m_hub = re.match(r"^(\d+-[\d.]+)-port(\d+)$", peer_name)
    if m_hub:
        return "{}.{}".format(m_hub.group(1), int(m_hub.group(2)))
    return ""


def _find_sysfs_companion(dev_path: str, bus: int, port_suffix: str, peer_bus_map: Dict[int, int]) -> str:
    """查找同一物理 USB 座子（含 Type-C 与板载 Hub）的 3.0/2.0 伴生路径。"""
    # 1. 优先读取 Linux 内核原生的 port/peer 软链
    parts = port_suffix.split(".")
    last_port = parts[-1]
    if len(parts) == 1:
        port_dir = os.path.join(SYSFS_USB_ROOT, "usb{}".format(bus), "{}-0:1.0".format(bus), "usb{}-port{}".format(bus, last_port))
    else:
        parent_dev = "{}-{}".format(bus, ".".join(parts[:-1]))
        port_dir = os.path.join(SYSFS_USB_ROOT, parent_dev, "{}:1.0".format(parent_dev), "{}-port{}".format(parent_dev, last_port))
    peer_link = os.path.join(port_dir, "peer")
    if os.path.islink(peer_link) or os.path.exists(peer_link):
        try:
            target = os.path.basename(os.path.realpath(peer_link))
            mapped = _peer_port_to_dev_path(target)
            if mapped and mapped != dev_path:
                return mapped
        except Exception:
            pass

    # 2. 次选：根据同一颗 xHCI 控制器下配对的另一条 RootHub Bus 推导
    other_bus = peer_bus_map.get(bus)
    if other_bus:
        return "{}-{}".format(other_bus, port_suffix)
    return ""


def _collect_from_sysfs(lsusb_names: Dict[str, Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """从 /sys/bus/usb/devices 精确采集控制器、设备物理拓扑路径与伴生口映射。"""
    controllers: List[Dict[str, Any]] = []
    ctrl_by_pci: Dict[str, List[Dict[str, Any]]] = {}
    entries = sorted(os.listdir(SYSFS_USB_ROOT))

    # 1. 扫描 Root Hub 控制器（usb1, usb2, ...），同一 PCI 父设备下的 USB2/USB3 RootHub 互为伴生
    for name in entries:
        m_root = re.match(r"^usb(\d+)$", name)
        if not m_root:
            continue
        bus = int(m_root.group(1))
        full = os.path.join(SYSFS_USB_ROOT, name)
        spd = _parse_speed(_read_sysfs(os.path.join(full, "speed")))
        drv_link = os.path.join(full, "driver")
        drv = os.path.basename(os.path.realpath(drv_link)) if os.path.exists(drv_link) else "xhci_hcd"
        try:
            pci_parent = os.path.dirname(os.path.realpath(full))
        except Exception:
            pci_parent = ""
        ctrl_info = {
            "bus": bus,
            "driver": drv,
            "max_speed": "{}M".format(spd) if spd else "unknown",
            "speed_mbps": spd,
            "pci_parent": pci_parent,
        }
        controllers.append(ctrl_info)
        if pci_parent:
            ctrl_by_pci.setdefault(pci_parent, []).append(ctrl_info)

    # 构建同控制器 USB2 Bus <-> USB3 Bus 配对映射
    peer_bus_map: Dict[int, int] = {}
    for grp in ctrl_by_pci.values():
        if len(grp) == 2:
            b1, b2 = grp[0]["bus"], grp[1]["bus"]
            peer_bus_map[b1] = b2
            peer_bus_map[b2] = b1
        elif len(grp) > 2:
            hs = [c["bus"] for c in grp if c["speed_mbps"] < 5000]
            ss = [c["bus"] for c in grp if c["speed_mbps"] >= 5000]
            for hb, sb in zip(sorted(hs), sorted(ss)):
                peer_bus_map[hb] = sb
                peer_bus_map[sb] = hb

    ctrl_drv_map = {c["bus"]: c["driver"] for c in controllers}

    # 2. 扫描物理 USB 设备目录（形如 2-1, 2-2.1, 1-2.3）
    devices_by_path: Dict[str, Dict[str, Any]] = {}
    for name in entries:
        m_dev = re.match(r"^(\d+)-(\d+(?:\.\d+)*)$", name)
        if not m_dev:
            continue
        bus = int(m_dev.group(1))
        port_suffix = m_dev.group(2)
        last_port = int(port_suffix.split(".")[-1])
        full = os.path.join(SYSFS_USB_ROOT, name)
        if not os.path.isdir(full):
            continue

        devnum_s = _read_sysfs(os.path.join(full, "devnum"))
        dev = int(devnum_s) if devnum_s.isdigit() else 0
        speed = _parse_speed(_read_sysfs(os.path.join(full, "speed")))
        vid = _read_sysfs(os.path.join(full, "idVendor"))
        pid = _read_sysfs(os.path.join(full, "idProduct"))
        vid_pid = "{}:{}".format(vid, pid) if vid and pid else ""
        bdev_cls = _read_sysfs(os.path.join(full, "bDeviceClass")).lower()

        ls_meta = lsusb_names.get("Bus{}-Dev{}".format(bus, dev), {})
        if not vid_pid:
            vid_pid = ls_meta.get("vid_pid", "")
        manuf = _read_sysfs(os.path.join(full, "manufacturer"))
        prod = _read_sysfs(os.path.join(full, "product"))
        sys_desc = " ".join([x for x in (manuf, prod) if x]).strip()
        desc = ls_meta.get("desc") or sys_desc or vid_pid or name

        classes: List[str] = []
        drivers: List[str] = []
        if bdev_cls == "09":
            classes.append("Hub")

        # 扫描接口目录（如 2-2.1:1.0）
        iface_prefix = name + ":"
        for sub in entries:
            if not sub.startswith(iface_prefix):
                continue
            sub_dir = os.path.join(SYSFS_USB_ROOT, sub)
            icls = _read_sysfs(os.path.join(sub_dir, "bInterfaceClass")).lower()
            cname = _IFACE_CLASS_MAP.get(icls, icls or "Unknown")
            if cname and cname not in classes:
                classes.append(cname)
            drv_p = os.path.join(sub_dir, "driver")
            if os.path.exists(drv_p):
                dname = os.path.basename(os.path.realpath(drv_p))
                if dname and dname not in drivers:
                    drivers.append(dname)

        if not classes:
            classes = ["Unknown"]
        if not drivers:
            drivers = ["(none)"]

        is_hub = (bdev_cls == "09") or ("Hub" in classes) or ("hub" in drivers)
        is_usb3 = float(speed or 0) >= 5000.0
        is_hid = ("HID(键鼠)" in classes) or any(d in ("usbhid", "hid-generic") for d in drivers)
        is_storage_or_cam = ("Mass Storage" in classes) or ("Video" in classes) or any(d in ("usb-storage", "uas", "uvcvideo") for d in drivers)
        companion = _find_sysfs_companion(name, bus, port_suffix, peer_bus_map)
        internal_hint = "" if is_hub else _detect_internal_hint(desc, classes, drivers)

        devices_by_path[name] = {
            "key": name,
            "path": name,
            "companion_path": companion,
            "port_suffix": port_suffix,
            "bus": bus,
            "port": last_port,
            "dev": dev,
            "controller": ctrl_drv_map.get(bus, "xhci_hcd"),
            "vid_pid": vid_pid,
            "desc": desc,
            "classes": classes,
            "drivers": drivers,
            "speed_mbps": speed,
            "proto_label": _proto_label(speed),
            "is_usb3": is_usb3,
            "is_usb2": (not is_usb3) and (not is_hub),
            "is_hid": is_hid,
            "is_hub": is_hub,
            "is_storage_or_cam": is_storage_or_cam,
            "internal_hint": internal_hint,
        }

    # 去掉辅助字段 pci_parent/speed_mbps，保持精简干净
    clean_ctrls = [
        {"bus": c["bus"], "driver": c["driver"], "max_speed": c["max_speed"]}
        for c in sorted(controllers, key=lambda x: x["bus"])
    ]
    return clean_ctrls, devices_by_path


def _parse_lsusb_tree(tree_text: str, lsusb_names: Dict[str, Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """lsusb -t 回退解析器：基于缩进层级栈完整还原多级 Hub 物理路径（如 2-2.1）。"""
    controllers: List[Dict[str, Any]] = []
    devices_by_path: Dict[str, Dict[str, Any]] = {}
    current_bus = 0
    current_ctrl = ""
    # stack 元素: (indent, port_suffix)
    port_stack: List[Tuple[int, str]] = []

    for raw in (tree_text or "").splitlines():
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()

        if "Class=root_hub" in line:
            m = re.search(r"Bus\s+(\d+)\.Port\s+\d+:\s+Dev\s+\d+,\s+Class=root_hub,\s+Driver=([^,]+),\s+(\S+)", line)
            if m:
                current_bus = int(m.group(1))
                current_ctrl = m.group(2).strip()
                port_stack = []
                controllers.append({
                    "bus": current_bus,
                    "driver": current_ctrl,
                    "max_speed": m.group(3).strip(),
                })
            continue

        m_dev = re.search(r"Port\s+(\d+):\s+Dev\s+(\d+),(?:\s+If\s+(\d+),)?\s+Class=([^,]+),\s+Driver=([^,]+),\s+([\d.]+)M", line)
        if m_dev and current_bus > 0:
            port = int(m_dev.group(1))
            dev = int(m_dev.group(2))
            cls = m_dev.group(4).strip()
            drv = m_dev.group(5).strip()
            speed = _parse_speed(m_dev.group(6))

            while port_stack and port_stack[-1][0] >= indent:
                port_stack.pop()
            parent_suffix = port_stack[-1][1] if port_stack else ""
            port_suffix = "{}.{}".format(parent_suffix, port) if parent_suffix else str(port)
            dev_path = "{}-{}".format(current_bus, port_suffix)
            if cls == "Hub":
                port_stack.append((indent, port_suffix))

            if dev_path not in devices_by_path:
                meta = lsusb_names.get("Bus{}-Dev{}".format(current_bus, dev), {})
                desc = meta.get("desc", "{} ({})".format(cls, drv))
                is_hub = cls == "Hub"
                is_usb3 = float(speed or 0) >= 5000.0
                is_hid = (cls == "Human Interface Device") or (drv in ("usbhid", "hid-generic"))
                is_sc = (cls == "Mass Storage" and drv in ("usb-storage", "uas")) or cls in ("Application Specific Interface", "Video")
                devices_by_path[dev_path] = {
                    "key": dev_path,
                    "path": dev_path,
                    "companion_path": "",
                    "port_suffix": port_suffix,
                    "bus": current_bus,
                    "port": port,
                    "dev": dev,
                    "controller": current_ctrl,
                    "vid_pid": meta.get("vid_pid", ""),
                    "desc": desc,
                    "classes": [cls],
                    "drivers": [drv],
                    "speed_mbps": speed,
                    "proto_label": _proto_label(speed),
                    "is_usb3": is_usb3,
                    "is_usb2": (not is_usb3) and (not is_hub),
                    "is_hid": is_hid,
                    "is_hub": is_hub,
                    "is_storage_or_cam": is_sc,
                    "internal_hint": "" if is_hub else _detect_internal_hint(desc, [cls], [drv]),
                }
            else:
                d = devices_by_path[dev_path]
                if cls not in d["classes"]:
                    d["classes"].append(cls)
                if drv not in d["drivers"]:
                    d["drivers"].append(drv)
                if float(speed or 0) > float(d["speed_mbps"] or 0):
                    d["speed_mbps"] = speed
                    d["proto_label"] = _proto_label(speed)
                    d["is_usb3"] = float(speed or 0) >= 5000.0
                    d["is_usb2"] = (not d["is_usb3"]) and (not d["is_hub"])
                if cls == "Human Interface Device" or drv in ("usbhid", "hid-generic"):
                    d["is_hid"] = True
                if (cls == "Mass Storage" and drv in ("usb-storage", "uas")) or cls in ("Application Specific Interface", "Video"):
                    d["is_storage_or_cam"] = True
                if not d["is_hub"] and not d["internal_hint"]:
                    d["internal_hint"] = _detect_internal_hint(d["desc"], d["classes"], d["drivers"])

    return controllers, devices_by_path


def get_usb_snapshot() -> Dict[str, Any]:
    """获取当前所有 USB 控制器与挂载设备（含物理拓扑路径），并记录热插拔变化历史。"""
    names = _parse_lsusb_names()
    if os.path.isdir(SYSFS_USB_ROOT):
        try:
            controllers, devices_by_path = _collect_from_sysfs(names)
        except Exception:
            tree = run_cmd("lsusb -t", timeout=5).stdout
            controllers, devices_by_path = _parse_lsusb_tree(tree, names)
    else:
        tree = run_cmd("lsusb -t", timeout=5).stdout
        controllers, devices_by_path = _parse_lsusb_tree(tree, names)

    # 记录热插拔事件（拔掉即从当前在线列表消失，并记入历史，位置使用永久物理路径）
    with _USB_LOCK:
        curr_map = {"{}|{}".format(p, d.get("vid_pid", "")): d for p, d in devices_by_path.items()}
        prev_keys: Set[str] = set(_LAST_SNAPSHOT.keys())
        curr_keys: Set[str] = set(curr_map.keys())

        if prev_keys:
            for added in sorted(curr_keys - prev_keys):
                d = curr_map[added]
                ev = {
                    "ts": ts_now(), "action": "接入",
                    "key": d["path"], "desc": d["desc"], "speed_mbps": d["speed_mbps"],
                }
                _EVENT_HISTORY.insert(0, ev)
                LOG_BUS.log("usb", "USB 接入 [{}]: {} ({}M)".format(d["path"], d["desc"], d["speed_mbps"]))
            for removed in sorted(prev_keys - curr_keys):
                d = _LAST_SNAPSHOT[removed]
                ev = {
                    "ts": ts_now(), "action": "拔出",
                    "key": d["path"], "desc": d["desc"], "speed_mbps": d["speed_mbps"],
                }
                _EVENT_HISTORY.insert(0, ev)
                LOG_BUS.log("usb", "USB 拔出 [{}]: {}".format(d["path"], d["desc"]))
            del _EVENT_HISTORY[100:]

        _LAST_SNAPSHOT.clear()
        _LAST_SNAPSHOT.update(curr_map)
        history_copy = list(_EVENT_HISTORY[:30])

    devices = sorted(devices_by_path.values(), key=lambda x: (x["bus"], x["port_suffix"], x["dev"]))
    non_hub = [d for d in devices if not d["is_hub"]]
    usb3_non_hub = [d for d in non_hub if d["is_usb3"]]
    usb2_non_hub = [d for d in non_hub if not d["is_usb3"]]
    usb3_storage_cam = [d for d in usb3_non_hub if d["is_storage_or_cam"]]
    usb2_storage = [d for d in usb2_non_hub if float(d["speed_mbps"] or 0) >= 480 and "Mass Storage" in d["classes"]]

    return {
        "controllers": controllers,
        "devices": devices,
        "stats": {
            "total_devices": len(devices),
            "external_devices": len(non_hub),
            "usb3_devices": len(usb3_non_hub),
            "usb2_devices": len(usb2_non_hub),
            "usb3_storage_cam": len(usb3_storage_cam),
            "usb2_storage": len(usb2_storage),
        },
        "history": history_copy,
    }


def clear_usb_history():
    with _USB_LOCK:
        _EVENT_HISTORY.clear()


def _matches_ignore(dev: Dict[str, Any], ignore_keywords: List[str]) -> bool:
    if not ignore_keywords:
        return False
    hay = " ".join([
        str(dev.get("desc") or ""),
        str(dev.get("vid_pid") or ""),
        str(dev.get("path") or ""),
        " ".join(dev.get("classes") or []),
        " ".join(dev.get("drivers") or []),
    ]).lower()
    for kw in ignore_keywords:
        k = str(kw or "").strip().lower()
        if k and k in hay:
            return True
    return False


def evaluate_usb_test(snap: Dict[str, Any], usb_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """根据当前 USB 快照与型号配置执行产测校验：
    - 若 usb_cfg.ports 非空（已配置固定物理口）：按每个固定物理口逐口判定 PASS/FAIL（支持 3.0+ / 2.0 兼容 / 2.0 高速）
    - 若 usb_cfg.ports 为空：按 expected_usb3_count / expected_usb2_count 数量兜底判定，并排除 ignore_keywords 内部设备
    """
    cfg = usb_cfg or {}
    devices = snap.get("devices") or []
    min_speed = float(cfg.get("min_speed_mbps", 5000) or 5000)
    raw_ports = cfg.get("ports") or []
    active_ports = [p for p in raw_ports if isinstance(p, dict) and p.get("enabled", True) is not False and str(p.get("path") or "").strip()]

    # ==================== 模式 A：固定物理口逐口精准校验 ====================
    if active_ports:
        by_path = {d.get("path", ""): d for d in devices if not d.get("is_hub") and d.get("path")}
        port_results: List[Dict[str, Any]] = []
        fail_msgs: List[str] = []

        for idx, p in enumerate(active_ports):
            pname = str(p.get("name") or "USB{}".format(idx + 1)).strip()
            main_path = str(p.get("path") or "").strip()
            comp_path = str(p.get("companion_path") or "").strip()
            mode = str(p.get("mode") or "usb3").strip().lower()

            # 同时检查主物理路径与同座子伴生 2.0/3.0 路径（兼容同一座子插 3.0 U盘 或 2.0 键鼠）
            cand_paths = [main_path] + ([comp_path] if comp_path and comp_path != main_path else [])
            matched: Optional[Dict[str, Any]] = None
            matched_path = ""
            for cp in cand_paths:
                if cp in by_path:
                    matched = by_path[cp]
                    matched_path = cp
                    break

            if not matched:
                reason = "未检测到设备"
                port_results.append({
                    "name": pname, "path": main_path, "companion_path": comp_path, "mode": mode,
                    "passed": False, "matched_path": "", "desc": "", "speed_mbps": 0, "reason": reason,
                })
                fail_msgs.append("{}({}) {}".format(pname, main_path, reason))
                LOG_BUS.log("usb", "[FAIL] {} ({}): {}".format(pname, main_path, reason), "FAIL")
                continue

            spd = float(matched.get("speed_mbps") or 0)
            desc = matched.get("desc") or matched.get("vid_pid") or "USB设备"
            if mode == "usb3":
                ok = spd >= min_speed
                reason = "{}M 达标 ({})".format(matched["speed_mbps"], desc) if ok else "降速为 {}M (<{}M, {})".format(matched["speed_mbps"], int(min_speed), desc)
            elif mode == "usb2_hs":
                ok = spd >= 480.0
                reason = "{}M 达标 ({})".format(matched["speed_mbps"], desc) if ok else "速率 {}M (<480M, {})".format(matched["speed_mbps"], desc)
            else:
                # mode == "usb2" 或任意兼容：键鼠(1.5M/12M)、2.0 U盘(480M) 或 3.0 设备均可
                ok = spd > 0
                reason = "已识别 {}M ({})".format(matched["speed_mbps"], desc) if ok else "速率异常 ({})".format(desc)

            port_results.append({
                "name": pname, "path": main_path, "companion_path": comp_path, "mode": mode,
                "passed": ok, "matched_path": matched_path, "desc": desc, "speed_mbps": matched["speed_mbps"], "reason": reason,
            })
            if ok:
                LOG_BUS.log("usb", "[PASS] {} [{}]: {}".format(pname, matched_path, reason), "PASS")
            else:
                fail_msgs.append("{}({}) {}".format(pname, matched_path, reason))
                LOG_BUS.log("usb", "[FAIL] {} [{}]: {}".format(pname, matched_path, reason), "FAIL")

        pass_cnt = sum(1 for r in port_results if r["passed"])
        total_cnt = len(port_results)
        passed = (pass_cnt == total_cnt) and total_cnt > 0
        if passed:
            detail = "固定物理口逐口校验 {}/{} 全部达标".format(pass_cnt, total_cnt)
        else:
            detail = "固定物理口校验 {}/{} 达标，异常: {}".format(pass_cnt, total_cnt, "；".join(fail_msgs[:4]))

        # 可选：全系统独立校验指定 USB 设备（如 Realtek USB RGB Camera 0bda:5b01）
        req_devs = cfg.get("required_devices") or []
        if req_devs:
            missing = []
            for req in req_devs:
                if not isinstance(req, dict):
                    continue
                r_vid = str(req.get("vid") or "").strip().lower()
                r_pid = str(req.get("pid") or "").strip().lower()
                r_kw = str(req.get("keyword") or "").strip().lower()
                r_name = str(req.get("name") or f"{r_vid}:{r_pid}" or r_kw).strip()
                found = False
                for d in devices:
                    d_vid = str(d.get("vid") or "").strip().lower()
                    d_pid = str(d.get("pid") or "").strip().lower()
                    d_txt = f"{d.get('manufacturer', '')} {d.get('product', '')} {d.get('name', '')}".lower()
                    if r_vid and r_pid and d_vid == r_vid and d_pid == r_pid:
                        found = True
                        break
                    if r_kw and r_kw in d_txt:
                        found = True
                        break
                if not found:
                    missing.append(r_name)
            if missing:
                passed = False
                detail += "；缺失指定设备: " + ", ".join(missing)
            else:
                detail += f"；指定USB设备({len(req_devs)}个)全部在位"

        LOG_BUS.log("usb", detail, "PASS" if passed else "FAIL")
        return {
            "name": "USB 固定口校验",
            "passed": passed,
            "detail": detail,
            "mode": "fixed_ports",
            "port_results": port_results,
            "data": snap,
        }

    # ==================== 模式 B：总数量 + 速率兜底校验（含 2.0 键鼠/U盘 & 内部模块过滤） ====================
    ignore_kws = cfg.get("ignore_keywords") or []
    if isinstance(ignore_kws, str):
        ignore_kws = [x.strip() for x in re.split(r"[,，;\s]+", ignore_kws) if x.strip()]

    non_hub = [d for d in devices if not d.get("is_hub")]
    ignored_devs = [d for d in non_hub if _matches_ignore(d, ignore_kws)]
    valid_devs = [d for d in non_hub if not _matches_ignore(d, ignore_kws)]

    usb3_devs = [d for d in valid_devs if float(d.get("speed_mbps") or 0) >= min_speed]
    usb2_devs = [d for d in valid_devs if float(d.get("speed_mbps") or 0) < min_speed]

    exp3 = int(cfg.get("expected_usb3_count", 0) or 0)
    exp2 = int(cfg.get("expected_usb2_count", 0) or 0)

    checks = []
    passed = True
    if exp3 > 0:
        ok3 = len(usb3_devs) >= exp3
        passed = passed and ok3
        checks.append("USB3.0+(≥{}M): 实测 {}/期望 {}".format(int(min_speed), len(usb3_devs), exp3))
    if exp2 > 0:
        ok2 = len(usb2_devs) >= exp2
        passed = passed and ok2
        checks.append("USB2.0/键鼠: 实测 {}/期望 {}".format(len(usb2_devs), exp2))

    if exp3 <= 0 and exp2 <= 0:
        passed = len(valid_devs) > 0
        detail = "实时扫描到外接 USB 设备 {} 个（USB3.0+ {} 个，USB2.0/键鼠 {} 个）".format(len(valid_devs), len(usb3_devs), len(usb2_devs))
    else:
        detail = "数量校验 " + ("通过" if passed else "未达标") + "：" + "；".join(checks)
    if ignored_devs:
        detail += "（已排除 {} 个板载内部设备）".format(len(ignored_devs))

    LOG_BUS.log("usb", detail, "PASS" if passed else "FAIL")
    return {
        "name": "USB 接口识别测试",
        "passed": passed,
        "detail": detail,
        "mode": "count",
        "port_results": [],
        "data": snap,
    }


def run_usb_test(usb_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """按型号配置执行 USB 产测校验（优先固定物理口逐口校验，未配则自动按数量兜底）。"""
    snap = get_usb_snapshot()
    return evaluate_usb_test(snap, usb_cfg)
