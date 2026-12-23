#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全局测试执行引擎：
支持 4 种模式：
1. 单项单次测试 (single_once)
2. 单项持续循环测试 (single_loop)
3. 全功能一键一次通过测试 (suite_once)
4. 全功能持续老化测试 (suite_loop)
并自动保存 JSON 与 HTML 可视化测试报告到 logs/ 目录。
"""

import json
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .modules import (
    audio_test,
    can_test,
    gpio_test,
    i2c_test,
    network_test,
    serial_test,
    spi_test,
    stress_test,
    sysinfo,
    usb_monitor,
)
from .utils import LOG_BUS, LOGS_DIR, abort_active_commands, get_primary_mac, ts_file, ts_now

ITEM_LABELS = {
    "gpio": "GPIO 跑马灯测试",
    "rs485": "RS485 双向回环测试",
    "rs232": "RS232 自回环测试",
    "spi": "SPI 设备读数测试",
    "i2c": "I2C & 0x3C OLED 测试",
    "can": "CAN/CANFD 分组测试",
    "usb": "USB 识别与速率校验",
    "audio": "扬声器音频测试",
    "ethernet": "ETH 网口连通测试",
    "wifi": "WiFi 连通测试",
}


class TestRunner:
    def __init__(self):
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.state: Dict[str, Any] = {
            "running": False,
            "parallel": True,
            "mode": "",
            "model": "",
            "current_item": "",
            "active_items": [],
            "selected_items": [],
            "round": 0,
            "max_rounds": 1,
            "interval_s": 2.0,
            "started_at": "",
            "finished_at": "",
            "results": {},        # item_key -> latest result dict
            "stats": {},          # item_key -> {pass, fail, rounds, running, last_detail, last_ts}
            "gpio_live": [],      # GPIO 跑马灯实时灯态
            "last_report": "",
        }

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self.state, ensure_ascii=False))

    def stop(self):
        self._stop_event.set()
        LOG_BUS.log("runner", "收到停止指令，正在立即中止全部并行测试与后台子进程...", "WARN")
        try:
            abort_active_commands()
        except Exception:
            pass
        try:
            audio_test.stop_audio_playback()
        except Exception:
            pass
        try:
            stress_test.stop_stress_task("all")
        except Exception:
            pass
        with self._lock:
            self.state["stopping"] = True

    def _dispatch_item(self, item_key: str, profile: Dict[str, Any], is_aging: bool = False) -> Dict[str, Any]:
        if item_key == "gpio":
            def _cb(groups_state):
                with self._lock:
                    self.state["gpio_live"] = json.loads(json.dumps(groups_state))
            return gpio_test.run_gpio_marquee_test(profile.get("gpio", {}), self._stop_event, state_cb=_cb)
        if item_key == "rs485":
            return serial_test.run_rs485_test(profile.get("serial", {}), stop_event=self._stop_event)
        if item_key == "rs232":
            return serial_test.run_rs232_test(profile.get("serial", {}), stop_event=self._stop_event)
        if item_key == "spi":
            return spi_test.run_spi_test(profile.get("spi", {}))
        if item_key == "i2c":
            return i2c_test.run_i2c_test(profile.get("i2c", {}))
        if item_key == "can":
            return can_test.run_can_test(profile.get("can", {}), stop_event=self._stop_event)
        if item_key == "usb":
            return usb_monitor.run_usb_test(profile.get("usb", {}))
        if item_key == "audio":
            dur = min(30, max(3, int(profile.get("audio", {}).get("duration_s", 8 if is_aging else 5))))
            return audio_test.run_audio_cycle(profile.get("audio", {}), stop_event=self._stop_event, hold_s=dur)
        if item_key == "ethernet":
            eth_cfg = dict(profile.get("ethernet", {}) or {})
            mode_val = (eth_cfg.get("aging_mode") or "").lower()
            # 显式指定 ping 时强制执行全口 Ping；在多口老化或显式 tcp 模式下执行 TCP iperf3 打流
            if mode_val == "ping":
                return network_test.run_ethernet_check(eth_cfg, stop_event=self._stop_event)
            if is_aging or mode_val == "tcp":
                return network_test.run_ethernet_aging_step(eth_cfg, stop_event=self._stop_event)
            return network_test.run_ethernet_check(eth_cfg, stop_event=self._stop_event)
        if item_key == "wifi":
            return network_test.run_wifi_test(profile.get("wifi", {}), do_iperf=False, stop_event=self._stop_event)
        return {"name": item_key, "passed": False, "detail": f"未知测试项: {item_key}"}

    def _record_item_result(self, key: str, res: Dict[str, Any], item_round: int):
        with self._lock:
            self.state["results"][key] = res
            st = self.state["stats"].get(key)
            if st is not None:
                if res.get("passed"):
                    st["pass"] += 1
                else:
                    st["fail"] += 1
                st["rounds"] = item_round
                st["last_passed"] = bool(res.get("passed"))
                st["last_detail"] = res.get("detail", "")
                st["last_ts"] = ts_now()
            if item_round > self.state["round"]:
                self.state["round"] = item_round

    def _set_item_active(self, key: str, active: bool):
        with self._lock:
            st = self.state["stats"].get(key)
            if st is not None:
                st["running"] = active
            act = list(self.state.get("active_items") or [])
            if active and key not in act:
                act.append(key)
            elif not active and key in act:
                act.remove(key)
            self.state["active_items"] = act
            self.state["current_item"] = act[0] if act else ""

    def start_run(
        self,
        items: List[str],
        profile: Dict[str, Any],
        loop: bool = False,
        max_rounds: int = 1,
        interval_s: float = 2.0,
        parallel: Optional[bool] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if self.state["running"]:
                return {"ok": False, "error": "当前已有测试正在运行，请先停止"}
            self._stop_event.clear()
            model = profile.get("model", "Jetson")
            use_parallel = (len(items) > 1) if parallel is None else (bool(parallel) and len(items) > 1)
            if len(items) > 1:
                if loop:
                    mode_name = "suite_parallel_loop" if use_parallel else "suite_loop"
                else:
                    mode_name = "suite_parallel_once" if use_parallel else "suite_once"
            else:
                mode_name = "single_loop" if loop else "single_once"

            eff_max = 0 if (loop and max_rounds <= 0) else (max_rounds if loop else 1)
            self.state.update({
                "running": True,
                "stopping": False,
                "parallel": use_parallel,
                "mode": mode_name,
                "model": model,
                "current_item": "",
                "active_items": [],
                "selected_items": list(items),
                "round": 0,
                "max_rounds": eff_max,
                "interval_s": max(0.2, float(interval_s)),
                "started_at": ts_now(),
                "finished_at": "",
                "results": {},
                "stats": {
                    k: {
                        "label": ITEM_LABELS.get(k, k),
                        "pass": 0,
                        "fail": 0,
                        "rounds": 0,
                        "running": False,
                        "last_passed": None,
                        "last_detail": "",
                        "last_ts": "",
                    }
                    for k in items
                },
                "last_report": "",
            })

        mac = get_primary_mac()
        log_path = os.path.join(LOGS_DIR, f"test_{model}_{ts_file()}_{mac}.log")
        LOG_BUS.set_session_file(log_path)
        LOG_BUS.log(
            "runner",
            f"====== 启动测试 [{mode_name}] 型号={model} 并行={use_parallel} 项目={items} ======",
        )

        is_aging_run = bool(loop or use_parallel)

        def _sleep_interruptible(sec: float):
            end_w = time.time() + sec
            while time.time() < end_w and not self._stop_event.is_set():
                time.sleep(0.15)

        def _run_lane(lane_keys: List[str]):
            """单个并行通道的工作循环（通常为 1 个独立接口；若同时勾选 rs485+rs232 则在同一串口互斥通道交替执行）。"""
            lane_round = 0
            while not self._stop_event.is_set():
                lane_round += 1
                for key in lane_keys:
                    if self._stop_event.is_set():
                        break
                    self._set_item_active(key, True)
                    try:
                        res = self._dispatch_item(key, profile, is_aging=is_aging_run)
                    except Exception as e:
                        res = {"name": ITEM_LABELS.get(key, key), "passed": False, "detail": f"执行异常: {e}"}
                        LOG_BUS.log(key, res["detail"], "FAIL")
                    finally:
                        self._set_item_active(key, False)
                    if self._stop_event.is_set() and not res.get("passed") and "中止" in str(res.get("detail", "")):
                        break
                    self._record_item_result(key, res, lane_round)
                if not loop:
                    break
                if eff_max > 0 and lane_round >= eff_max:
                    break
                _sleep_interruptible(self.state["interval_s"])

        def _coordinator():
            try:
                if use_parallel:
                    # 串口 rs485 与 rs232 共用物理端口，若同时勾选则编入同一互斥通道，其他接口全部独立并发！
                    lanes: List[List[str]] = []
                    serial_lane = [k for k in items if k in ("rs485", "rs232")]
                    for k in items:
                        if k in ("rs485", "rs232"):
                            continue
                        lanes.append([k])
                    if serial_lane:
                        lanes.append(serial_lane)

                    LOG_BUS.log("runner", f"⚡ 已启动 {len(lanes)} 条并行老化通道: {lanes}", "PASS")
                    threads: List[threading.Thread] = []
                    for lane in lanes:
                        t = threading.Thread(target=_run_lane, args=(lane,), name="lane-" + "-".join(lane), daemon=True)
                        t.start()
                        threads.append(t)
                    for t in threads:
                        t.join()
                else:
                    _run_lane(list(items))
            finally:
                try:
                    audio_test.stop_audio_playback()
                except Exception:
                    pass
                report_name = self._save_report(model, mac)
                with self._lock:
                    self.state["running"] = False
                    self.state["stopping"] = False
                    self.state["current_item"] = ""
                    self.state["active_items"] = []
                    for st in self.state["stats"].values():
                        st["running"] = False
                    self.state["finished_at"] = ts_now()
                    self.state["last_report"] = report_name
                LOG_BUS.log("runner", f"====== 测试结束，报告已保存: {report_name} ======")
                LOG_BUS.set_session_file(None)

        self._thread = threading.Thread(target=_coordinator, daemon=True)
        self._thread.start()
        return {"ok": True, "mode": self.state["mode"], "parallel": use_parallel, "items": items}

    def _save_report(self, model: str, mac: str) -> str:
        snap = self.get_status()
        fname = f"report_{model}_{ts_file()}_{mac}.json"
        fpath = os.path.join(LOGS_DIR, fname)
        try:
            with open(fpath, "w", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return fname


RUNNER = TestRunner()
