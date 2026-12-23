#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jetson 产测上位机 - 跨 Python (3.6~3.14)、跨 Ubuntu (18.04~24.04)、跨 Jetson (Nano/TX2/Xavier/Orin/Thor) 兼容性自动化测试。"""

import ast
import json
import os
import sys
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from app import compat  # noqa: E402
from app.modules import blackbox, spi_test, stress_test, usb_monitor  # noqa: E402
from app import profiles  # noqa: E402
from app.tools import d435_auto_viewer  # noqa: E402
from app.utils import LogBus  # noqa: E402


def _iter_project_py_files():
    """遍历项目下所有生产 Python 源文件（排除 dist/backups/tests/__pycache__）。"""
    skip_dirs = {"dist", "backups", "__pycache__", "offline_packages", ".git", "tests"}
    for root, dirs, files in os.walk(ROOT_DIR):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for fn in sorted(files):
            if fn.endswith(".py"):
                yield os.path.join(root, fn)


class TestPythonVersionCompatAST(unittest.TestCase):
    """静态 AST 扫描：确保全部源码在 Python 3.6 ~ 3.14 下无语法/API 隐患。"""

    def test_no_py37_plus_subprocess_or_syntax_hazards(self):
        issues = []
        for fpath in _iter_project_py_files():
            rel = os.path.relpath(fpath, ROOT_DIR)
            with open(fpath, "r", encoding="utf-8") as f:
                src = f.read()
            tree = ast.parse(src, filename=rel)

            for node in ast.walk(tree):
                # 1. 禁止海象运算符 := (Py3.8+)
                if hasattr(ast, "NamedExpr") and isinstance(node, ast.NamedExpr):
                    issues.append("{}:{}: 使用了海象运算符 := (Py3.8+)".format(rel, node.lineno))

                # 2. 禁止直接 subprocess(..., text=True / capture_output=True) (Py3.7+)
                if isinstance(node, ast.Call):
                    func_name = ""
                    if isinstance(node.func, ast.Attribute):
                        func_name = node.func.attr
                    elif isinstance(node.func, ast.Name):
                        func_name = node.func.id

                    if func_name in ("Popen", "run", "check_output", "check_call"):
                        for kw in node.keywords:
                            if kw.arg in ("text", "capture_output"):
                                issues.append("{}:{}: subprocess.{} 使用了 {}= (Py3.7+)".format(rel, node.lineno, func_name, kw.arg))

                    if func_name == "read_text":
                        for kw in node.keywords:
                            if kw.arg == "errors":
                                issues.append("{}:{}: read_text(errors=...) 不兼容 Py3.6~3.8".format(rel, node.lineno))

                # 3. 检查非 compat.py 直接导入 Py3.7+ 的 ThreadingHTTPServer / dataclasses
                if rel.replace("\\", "/") != "app/compat.py":
                    if isinstance(node, ast.ImportFrom):
                        if node.module == "http.server" and any(a.name == "ThreadingHTTPServer" for a in node.names):
                            issues.append("{}:{}: 应通过 app.compat 导入 ThreadingHTTPServer".format(rel, node.lineno))
                        if node.module == "dataclasses":
                            issues.append("{}:{}: 应通过 app.compat 导入 dataclass".format(rel, node.lineno))

        self.assertEqual(issues, [], "发现跨 Python 版本兼容性隐患:\n" + "\n".join(issues))

    def test_no_pep585_runtime_generics(self):
        """确保未在无 from __future__ import annotations 下使用 list[int] / dict[str, Any] (Py3.9+)。"""
        builtin_generics = {"list", "dict", "set", "tuple", "frozenset", "type"}
        issues = []
        for fpath in _iter_project_py_files():
            rel = os.path.relpath(fpath, ROOT_DIR)
            with open(fpath, "r", encoding="utf-8") as f:
                src = f.read()
            tree = ast.parse(src, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, (ast.AnnAssign, ast.arg, ast.FunctionDef)):
                    ann = getattr(node, "annotation", None) or getattr(node, "returns", None)
                    if ann is None:
                        continue
                    for sub in ast.walk(ann):
                        if isinstance(sub, ast.Subscript) and isinstance(sub.value, ast.Name):
                            if sub.value.id in builtin_generics:
                                issues.append("{}:{}: 类型注解使用了 PEP 585 {}[...] (Py3.9+)".format(rel, sub.lineno, sub.value.id))
        self.assertEqual(issues, [], "发现 PEP 585 运行时泛型隐患:\n" + "\n".join(issues))


class TestJetsonPlatformDetection(unittest.TestCase):
    """覆盖 Jetson Nano / TX2 / Xavier / Orin / Orin NX / Orin Nano / AGX Thor 与通用 Linux 识别。"""

    def test_agx_thor_jp7_u2404(self):
        p = compat.detect_jetson_platform(
            dt_model="NVIDIA Jetson AGX Thor Developer Kit",
            dt_compat="nvidia,p3834-0008+p4071-0000 nvidia,tegra264",
            tegra_release="# R39 (release), REVISION: 2.1, GCID: 40000000, BOARD: generic, EABI: aarch64",
            boot_control="TNSPEC 3834-400-0008--1-1-jetson-agx-thor-devkit-",
            chip_id="0x26",
        )
        self.assertTrue(p["is_jetson"])
        self.assertTrue(p["is_thor"])
        self.assertFalse(p["is_orin"])
        self.assertEqual(p["soc_name"], "Tegra264")
        self.assertEqual(p["l4t_version"], "R39.2.1")
        self.assertEqual(p["jetpack_gen"], "JetPack 7+")
        self.assertIn("Thor", p["module_hint"])

    def test_orin_nx_jp6_u2204(self):
        p = compat.detect_jetson_platform(
            dt_model="NVIDIA Jetson Orin NX Engineering Reference Developer Kit",
            dt_compat="nvidia,p3768-0000+p3767-0000 nvidia,tegra234",
            tegra_release="# R36 (release), REVISION: 4.3, GCID: 38968081, BOARD: generic, EABI: aarch64",
            boot_control="TNSPEC 3767-300-0000-M.1-1-1-jetson-orin-nano-devkit-",
            chip_id="0x23",
        )
        self.assertTrue(p["is_jetson"])
        self.assertTrue(p["is_orin"])
        self.assertFalse(p["is_thor"])
        self.assertEqual(p["soc_name"], "Tegra234")
        self.assertEqual(p["jetpack_gen"], "JetPack 6")
        self.assertEqual(p["module_hint"], "Jetson Orin NX 16GB")

    def test_orin_nano_jp5_u2004(self):
        p = compat.detect_jetson_platform(
            dt_model="NVIDIA Orin Nano Developer Kit",
            dt_compat="nvidia,tegra234",
            tegra_release="# R35 (release), REVISION: 4.1, BOARD: t186ref",
            boot_control="TNSPEC 3767-300-0005-K.2-1-1-jetson-orin-nano-devkit-",
            chip_id="35",
        )
        self.assertTrue(p["is_jetson"])
        self.assertTrue(p["is_orin"])
        self.assertEqual(p["jetpack_gen"], "JetPack 5")
        self.assertIn("Orin Nano", p["module_hint"])

    def test_xavier_nx_jp4_u1804(self):
        p = compat.detect_jetson_platform(
            dt_model="NVIDIA Jetson Xavier NX Developer Kit",
            dt_compat="nvidia,p3509-0000+p3668-0000 nvidia,tegra194",
            tegra_release="# R32 (release), REVISION: 7.4, BOARD: t186ref",
            boot_control="TNSPEC 3668-300-0001-G.0-1-2-jetson-xavier-nx-devkit-emmc-mmcblk0p1",
            chip_id="0x19",
        )
        self.assertTrue(p["is_jetson"])
        self.assertFalse(p["is_orin"])
        self.assertFalse(p["is_thor"])
        self.assertEqual(p["soc_name"], "Tegra194")
        self.assertEqual(p["jetpack_gen"], "JetPack 4")
        self.assertIn("Xavier NX", p["module_hint"])

    def test_nano_jp4_u1804(self):
        p = compat.detect_jetson_platform(
            dt_model="NVIDIA Jetson Nano Developer Kit",
            dt_compat="nvidia,p3449-0000-b00+p3448-0000-b00 nvidia,tegra210",
            tegra_release="# R32 (release), REVISION: 7.1",
            boot_control="TNSPEC 3448-300-0000-F.0-1-0-jetson-nano-devkit-",
            chip_id="0x21",
        )
        self.assertTrue(p["is_jetson"])
        self.assertEqual(p["soc_name"], "Tegra210")
        self.assertIn("Nano", p["module_hint"])

    def test_generic_linux_host(self):
        p = compat.detect_jetson_platform(
            dt_model="",
            dt_compat="",
            tegra_release="",
            boot_control="",
            chip_id="",
        )
        self.assertFalse(p["is_jetson"])
        self.assertEqual(p["soc_name"], "Unknown")


class TestThermalAndVirtualNetRules(unittest.TestCase):
    """验证传感器防误报与虚拟网口过滤规则。"""

    def test_thermal_filters(self):
        self.assertFalse(compat.is_valid_thermal("tj-thermal", -256.0))
        self.assertFalse(compat.is_valid_thermal("unused", 0.0))
        self.assertFalse(compat.is_valid_thermal("bad", 200.0))
        self.assertTrue(compat.is_valid_thermal("cpu-thermal", 45.2))
        self.assertTrue(compat.is_valid_thermal("PMIC-Die", 100.0))
        self.assertTrue(compat.is_pmic_dummy_thermal("PMIC-Die", 100.0))
        self.assertFalse(compat.is_pmic_dummy_thermal("gpu-thermal", 99.5))

    def test_virtual_net_filter(self):
        for v in ("lo", "l4tbr0", "usb0", "rndis0", "docker0", "br-1234", "veth0", "ap0", "p2p0", "wifi-aware0", "can0"):
            self.assertTrue(compat.is_virtual_net_iface(v), "应过滤虚拟接口: " + v)
        for phys in ("eth0", "eth1", "mgbe0_0", "enp1s0", "eno1", "wlan0", "wlp2s0"):
            self.assertFalse(compat.is_virtual_net_iface(phys), "不应过滤物理接口: " + phys)


class TestTemplatesAndBuiltinStressBins(unittest.TestCase):
    """验证唯一标准 JSON 配置模板、紧凑单行格式及内置 GPU 压测程序完整性。"""

    def test_json_only_template_and_compact_format(self):
        # 确认已彻底移除冗余 CSV 模板，全系统只保留唯一标准 JSON 模板
        csv_path = os.path.join(ROOT_DIR, "templates", "model_template.csv")
        self.assertFalse(os.path.exists(csv_path))

        json_path = os.path.join(ROOT_DIR, "templates", "model_template.json")
        self.assertTrue(os.path.isfile(json_path))
        with open(json_path, "r", encoding="utf-8") as f:
            tpl_raw = f.read()
        # 确认模板内含 // 中文注释与加组复制提示，且可通过 parse_jsonc 无损解析
        self.assertIn("//", tpl_raw)
        self.assertIn("复制", tpl_raw)
        data = profiles.parse_jsonc(tpl_raw)
        self.assertIn("model", data)
        self.assertIn("gpio", data)
        self.assertIn("serial", data)
        self.assertIn("can", data)
        self.assertIn("usb", data)

        # 验证 // 注释、/* 块注释 */、字符串内斜杠与多余尾逗号均可安全解析
        jsonc_sample = '''
        {
          // 顶部单行注释
          "model": "N210-A1D2-7.2.1",
          "url": "http://10.10.0.193:8686/test", /* 行内块注释 */
          "arr": [1, 2, 3,],
        }
        '''
        parsed = profiles.parse_jsonc(jsonc_sample)
        self.assertEqual(parsed["model"], "N210-A1D2-7.2.1")
        self.assertEqual(parsed["url"], "http://10.10.0.193:8686/test")
        self.assertEqual(parsed["arr"], [1, 2, 3])

        # 验证紧凑单行排版无损可解析且每组 GPIO 仅占单行
        formatted = profiles.format_profile_json(data)
        self.assertEqual(json.loads(formatted), data)
        self.assertIn('"do_name": "PQ.04"', formatted)

        # 验证非 JSON（如旧 CSV）被清晰拦截提示
        with self.assertRaises(ValueError):
            profiles.import_profile_content("MODEL,Test,Demo", "bad.csv")

    def test_multi_version_profile_metadata_and_sorting(self):
        # 验证纯主型号归类（绝不把 A1D2 / A2D1 等后缀带进分类名）
        m1 = profiles.infer_model_meta("N210-A1.0")
        self.assertEqual((m1["series"], m1["product"]), ("N系列", "N210"))
        m2 = profiles.infer_model_meta("N210-A1D2-7.2.1")
        self.assertEqual((m2["series"], m2["product"]), ("N系列", "N210"))
        m3 = profiles.infer_model_meta("N210-A2D1", {"product": "N210-A2D1"})
        self.assertEqual((m3["series"], m3["product"]), ("N系列", "N210"))
        m4 = profiles.infer_model_meta("AGX-Thor-Default")
        self.assertEqual((m4["series"], m4["product"]), ("AGX/Jetson系列", "AGX-Thor"))
        m5 = profiles.infer_model_meta("AGX-Thor-7.2.1")
        self.assertEqual((m5["series"], m5["product"]), ("AGX/Jetson系列", "AGX-Thor"))

        # 验证内置配置文件自然排序与结构干净（无多余后缀或版本号字段）
        plist = profiles.list_profiles()
        self.assertGreaterEqual(len(plist), 7)
        n_ids = [p["id"] for p in plist if p["series"] == "N系列"]
        self.assertEqual(n_ids[:6], ["N60-A1", "N100-A2", "N201-A3", "N202-A1.2", "N203-A3", "N1100-A1.2"])
        for p in plist:
            self.assertIn("summary", p)
            self.assertIn("filename", p)
            self.assertNotIn("hw_rev", p)
            self.assertNotIn("config_version", p)

    def test_usb_fixed_ports_and_count_modes(self):
        """验证 USB 多级 Hub 物理路径解析、固定口逐口校验（3.0/降速/缺失/2.0键鼠伴生口）与数量兜底模式。"""
        fake_tree = """
/:  Bus 02.Port 1: Dev 1, Class=root_hub, Driver=tegra-xusb/4p, 10000M
    |__ Port 2: Dev 2, If 0, Class=Hub, Driver=hub/4p, 5000M
        |__ Port 1: Dev 3, If 0, Class=Mass Storage, Driver=usb-storage, 5000M
        |__ Port 2: Dev 4, If 0, Class=Mass Storage, Driver=usb-storage, 10000M
    |__ Port 3: Dev 5, If 0, Class=Vendor Specific Class, Driver=option, 5000M
/:  Bus 01.Port 1: Dev 1, Class=root_hub, Driver=tegra-xusb/4p, 480M
    |__ Port 2: Dev 2, If 0, Class=Hub, Driver=hub/4p, 480M
        |__ Port 3: Dev 6, If 0, Class=Mass Storage, Driver=usb-storage, 480M
        |__ Port 4: Dev 7, If 0, Class=Human Interface Device, Driver=usbhid, 12M
"""
        fake_names = {
            "Bus2-Dev2": {"vid_pid": "05e3:0626", "desc": "Genesys Logic USB3 Hub"},
            "Bus2-Dev3": {"vid_pid": "0781:5581", "desc": "SanDisk Ultra USB3"},
            "Bus2-Dev4": {"vid_pid": "0951:1666", "desc": "Kingston 10G SSD"},
            "Bus2-Dev5": {"vid_pid": "2c7c:0900", "desc": "Quectel RM500U-CNV 5G"},
            "Bus1-Dev2": {"vid_pid": "05e3:0610", "desc": "Genesys Logic USB2 Hub"},
            "Bus1-Dev6": {"vid_pid": "13fe:4300", "desc": "USB2 Flash Disk"},
            "Bus1-Dev7": {"vid_pid": "046d:c077", "desc": "Logitech USB Mouse"},
        }
        ctrls, dev_map = usb_monitor._parse_lsusb_tree(fake_tree, fake_names)
        self.assertEqual(len(ctrls), 2)
        self.assertIn("2-2.1", dev_map)
        self.assertIn("2-2.2", dev_map)
        self.assertIn("1-2.3", dev_map)
        self.assertIn("1-2.4", dev_map)
        self.assertTrue(dev_map["1-2.4"]["is_hid"])
        self.assertTrue(dev_map["2-3"]["internal_hint"])  # 识别出板载 5G 模组提示

        snap = {"controllers": ctrls, "devices": list(dev_map.values())}

        # 1) 固定口模式：USB1(3.0达标) + USB2(3.0达标) + USB4(2.0键鼠走伴生口1-2.4达标) -> 全通过
        cfg_ok = {
            "min_speed_mbps": 5000,
            "ports": [
                {"name": "USB1", "enabled": True, "path": "2-2.1", "companion_path": "1-2.1", "mode": "usb3"},
                {"name": "USB2", "enabled": True, "path": "2-2.2", "companion_path": "1-2.2", "mode": "usb3"},
                {"name": "USB4", "enabled": True, "path": "2-2.4", "companion_path": "1-2.4", "mode": "usb2"},
            ],
        }
        res_ok = usb_monitor.evaluate_usb_test(snap, cfg_ok)
        self.assertTrue(res_ok["passed"], res_ok["detail"])
        self.assertEqual(res_ok["mode"], "fixed_ports")

        # 2) 固定口模式：USB3 要求 3.0，但实际插在伴生口 1-2.3 仅 480M -> 精准报降速 FAIL；USB5 未插 -> 报未检测到设备
        cfg_bad = {
            "min_speed_mbps": 5000,
            "ports": [
                {"name": "USB3", "enabled": True, "path": "2-2.3", "companion_path": "1-2.3", "mode": "usb3"},
                {"name": "USB5", "enabled": True, "path": "2-4", "companion_path": "1-4", "mode": "usb3"},
            ],
        }
        res_bad = usb_monitor.evaluate_usb_test(snap, cfg_bad)
        self.assertFalse(res_bad["passed"])
        self.assertIn("降速", res_bad["detail"])
        self.assertIn("未检测到设备", res_bad["detail"])

        # 3) 数量兜底模式：排除板载 RM500 后，实测 USB3=2、USB2/键鼠=2，期望 2+1 应通过；期望 USB3=3 应失败（RM500 不得凑数）
        res_cnt_ok = usb_monitor.evaluate_usb_test(snap, {
            "expected_usb3_count": 2,
            "expected_usb2_count": 1,
            "ignore_keywords": ["RM500"],
            "ports": [],
        })
        self.assertTrue(res_cnt_ok["passed"], res_cnt_ok["detail"])
        self.assertIn("已排除 1 个板载内部设备", res_cnt_ok["detail"])

        res_cnt_fail = usb_monitor.evaluate_usb_test(snap, {
            "expected_usb3_count": 3,
            "expected_usb2_count": 0,
            "ignore_keywords": ["RM500"],
            "ports": [],
        })
        self.assertFalse(res_cnt_fail["passed"])

    def test_d435_auto_viewer_profile_selection_and_layout(self):
        """验证 D435 自动预览器的最高分辨率/帧率选择、自适应网格排版及原版 2D/全屏配置预设。"""
        import tempfile
        cands = [
            {"width": 640, "height": 480, "fps": 60},
            {"width": 1280, "height": 720, "fps": 15},
            {"width": 1280, "height": 720, "fps": 30},
            {"width": 1920, "height": 1080, "fps": 30},
            {"width": 848, "height": 480, "fps": 90},
        ]
        by_res = d435_auto_viewer.select_best_stream_candidates(cands, priority="resolution")
        self.assertEqual((by_res[0]["width"], by_res[0]["height"], by_res[0]["fps"]), (1920, 1080, 30))
        self.assertEqual((by_res[1]["width"], by_res[1]["height"], by_res[1]["fps"]), (1280, 720, 30))

        by_fps = d435_auto_viewer.select_best_stream_candidates(cands, priority="fps")
        self.assertEqual((by_fps[0]["width"], by_fps[0]["height"], by_fps[0]["fps"]), (848, 480, 90))
        self.assertEqual((by_fps[1]["width"], by_fps[1]["height"], by_fps[1]["fps"]), (640, 480, 60))

        # 验证自适应网格计算
        self.assertEqual(d435_auto_viewer.compute_adaptive_grid(1), (1, 1))
        self.assertEqual(d435_auto_viewer.compute_adaptive_grid(2), (1, 2))
        self.assertEqual(d435_auto_viewer.compute_adaptive_grid(3), (2, 2))
        self.assertEqual(d435_auto_viewer.compute_adaptive_grid(4), (2, 2))
        self.assertEqual(d435_auto_viewer.compute_adaptive_grid(6), (2, 3))

        # 验证原版 realsense-viewer 配置安全合并（保留旧项，只写入 2D 与最大化全屏）
        with tempfile.TemporaryDirectory() as tmpd:
            cfg_p = os.path.join(tmpd, ".realsense-config.json")
            with open(cfg_p, "w", encoding="utf-8") as f:
                json.dump({"custom.keep": 123, "viewer_model.is_3d_view": True}, f)
            stress_test._prepare_realsense_viewer_config([tmpd], fullscreen=True)
            with open(cfg_p, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["custom.keep"], 123)
            self.assertIs(saved["viewer_model.is_3d_view"], False)
            self.assertIs(saved["window.is_maximized"], True)

    def test_spi_logs_only_valid_devices_when_found(self):
        """验证 SPI 读到真实传感器设备时，仅输出该设备日志，不再刷出其余空口/异常口日志；全失败时保留诊断日志。"""
        from unittest import mock
        from app.utils import LOG_BUS

        class _FakeBmeValid:
            def __init__(self, _spi): pass
            def chip_id(self): return 0x60
            def soft_reset(self): pass
            def configure(self): pass
            def read_compensated(self): return (26.5, 1012.3, 48.2)

        class _FakeBmeEmpty:
            def __init__(self, _spi): pass
            def chip_id(self): return 0xFF
            def soft_reset(self): pass
            def configure(self): pass
            def read_compensated(self): return (0.0, 0.0, 0.0)

        class _DummySpi:
            def __init__(self, path): self.path = path
            def close(self): pass

        def _fake_open(path, speed_hz=2000000, mode=0):
            if path == "/dev/spidev1.0":
                raise OSError("bus error")
            return _DummySpi(path), "mock-spi"

        def _fake_bme_factory(spi):
            return _FakeBmeValid(spi) if spi.path == "/dev/spidev0.0" else _FakeBmeEmpty(spi)

        # 场景 1：spidev0.0 读到真实值，spidev0.1 空口，spidev1.0 报错 -> 日志与 devices 只保留 spidev0.0
        LOG_BUS.clear_channel("spi")
        with mock.patch.object(spi_test, "scan_spi_devices", return_value=[{"path": "/dev/spidev0.0"}, {"path": "/dev/spidev0.1"}, {"path": "/dev/spidev1.0"}]), \
             mock.patch.object(spi_test.os.path, "exists", return_value=True), \
             mock.patch.object(spi_test, "_open_spi", side_effect=_fake_open), \
             mock.patch.object(spi_test, "_BME280SPI", side_effect=_fake_bme_factory), \
             mock.patch.object(spi_test.time, "sleep", return_value=None):
            res = spi_test.run_spi_test({"enabled": True, "auto_scan": True})
        self.assertTrue(res["passed"])
        self.assertEqual([d["path"] for d in res["devices"]], ["/dev/spidev0.0"])
        spi_logs = LOG_BUS.get_channel_logs(["spi"], limit=20)["spi"]
        joined = "\n".join(x["message"] for x in spi_logs)
        self.assertIn("/dev/spidev0.0", joined)
        self.assertNotIn("/dev/spidev0.1", joined)
        self.assertNotIn("/dev/spidev1.0", joined)

        # 场景 2：全部 SPI 口均无有效值 -> 保留失败诊断日志以便排障
        LOG_BUS.clear_channel("spi")
        with mock.patch.object(spi_test, "scan_spi_devices", return_value=[{"path": "/dev/spidev0.1"}, {"path": "/dev/spidev1.0"}]), \
             mock.patch.object(spi_test.os.path, "exists", return_value=True), \
             mock.patch.object(spi_test, "_open_spi", side_effect=_fake_open), \
             mock.patch.object(spi_test, "_BME280SPI", side_effect=lambda s: _FakeBmeEmpty(s)), \
             mock.patch.object(spi_test.time, "sleep", return_value=None):
            res_fail = spi_test.run_spi_test({"enabled": True, "auto_scan": True})
        self.assertFalse(res_fail["passed"])
        spi_logs_fail = LOG_BUS.get_channel_logs(["spi"], limit=20)["spi"]
        joined_fail = "\n".join(x["message"] for x in spi_logs_fail)
        self.assertIn("/dev/spidev0.1", joined_fail)
        self.assertIn("/dev/spidev1.0", joined_fail)

    def test_builtin_gpu_stress_bins_are_aarch64_elf(self):
        bins_dir = os.path.join(ROOT_DIR, "assets", "stress_bins")
        for fn in ("matrixMulCUBLAS-thor", "matrixMulCUBLAS"):
            p = os.path.join(bins_dir, fn)
            self.assertTrue(os.path.isfile(p), "缺少内置压测文件: " + fn)
            with open(p, "rb") as f:
                hdr = f.read(20)
            # ELF magic + 64-bit little-endian + EM_AARCH64 (183 = 0xb7)
            self.assertEqual(hdr[:4], b"\x7fELF", fn + " 不是有效 ELF 可执行文件")
            self.assertEqual(hdr[4], 2, fn + " 不是 64-bit ELF")
            self.assertEqual(hdr[18], 0xB7, fn + " 不是 ARM64 (aarch64) 架构")

        info = stress_test.list_builtin_gpu_bins()
        ids = {b["id"] for b in info["items"] if b["exists"]}
        self.assertIn("matrixMulCUBLAS-thor", ids)
        self.assertIn("matrixMulCUBLAS", ids)

    def test_n1100_a12_profile_integrity(self):
        p = profiles.load_profile("N1100-A1.2")
        self.assertEqual(p["model"], "N1100-A1.2")
        self.assertEqual(len(p["gpio"]["groups"]), 4)
        self.assertEqual(p["gpio"]["groups"][0]["do_name"], "PQ.04")
        self.assertEqual(p["gpio"]["groups"][0]["do_chip"], 2)
        self.assertEqual(p["gpio"]["groups"][0]["do_line"], 106)
        self.assertEqual(p["gpio"]["groups"][0]["di_name"], "PB.07")
        self.assertEqual(p["gpio"]["groups"][3]["do_name"], "PZ.07")
        self.assertEqual(p["gpio"]["groups"][3]["di_name"], "PY.01")
        rs485 = p["serial"]["rs485_groups"][0]
        self.assertEqual(rs485["port_a"], "/dev/ttyAMA9")
        self.assertEqual(rs485["port_b"], "/dev/ttyAMA10")
        self.assertEqual(rs485["gpio_a_name"], "PY.04")
        self.assertEqual(rs485["gpio_b_name"], "PQ.07")
        self.assertEqual(p["can"]["groups"][0]["tx"], "can2")
        self.assertEqual(p["can"]["groups"][0]["rx"], "can3")

    def test_blackbox_crash_diagnosis(self):
        findings = blackbox._diagnose_crash_causes(
            {"raw": "TEGRA_AOTAG", "meaning": "过温"},
            [],
            ["Out of memory: Killed process 1234", "soctherm: OC1 throttled"],
            [],
            [{"max_temp_c": 94.5, "total_power_w": 62.0}],
        )
        causes = " | ".join(f["cause"] for f in findings)
        self.assertIn("过温", causes)
        self.assertIn("OOM", causes)
        self.assertIn("过流/欠压", causes)

    def test_runner_parallel_execution(self):
        import time as _t
        from app.runner import TestRunner
        runner = TestRunner()
        timestamps = {}

        def _fake_dispatch(item_key, profile, is_aging=False):
            timestamps[item_key] = _t.time()
            _t.sleep(0.25)
            return {"name": item_key, "passed": True, "detail": "mock ok " + item_key}

        runner._dispatch_item = _fake_dispatch  # type: ignore
        t0 = _t.time()
        res = runner.start_run(["gpio", "rs485", "spi", "i2c", "can", "ethernet"], {"model": "Mock"}, loop=False, parallel=True)
        self.assertTrue(res["ok"])
        self.assertTrue(res["parallel"])
        runner._thread.join(timeout=5)
        elapsed = _t.time() - t0
        # 6 个各耗时 0.25s 的任务并行运行，总耗时应远小于串行 1.5s
        self.assertLess(elapsed, 0.9, "并行老化未并发执行，耗时={:.2f}s".format(elapsed))
        st = runner.get_status()
        self.assertEqual(len(st["results"]), 6)
        self.assertTrue(all(v["passed"] for v in st["results"].values()))

    def test_logbus_channel_routing(self):
        bus = LogBus(maxlen=100)
        bus.log("gpio", "DO0=1 -> DI0=1 OK", "PASS")
        bus.log("serial", "RS485 COM1->COM2 OK", "PASS")
        bus.log("serial", "RS232 COM1 自回环 OK", "PASS")
        bus.log("iperf3", "[eth0] 940 Mbits/sec", "PASS")
        bus.log("audio", "播放中 test_tone.wav", "INFO")
        ch = bus.get_channel_logs(["gpio", "rs485", "rs232", "ethernet", "audio"], limit=10)
        self.assertEqual(len(ch["gpio"]), 1)
        self.assertEqual(len(ch["rs485"]), 1)
        self.assertEqual(len(ch["rs232"]), 1)
        self.assertEqual(len(ch["ethernet"]), 1)
        self.assertEqual(len(ch["audio"]), 1)


if __name__ == "__main__":
    unittest.main()
