#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""断电/异常重启黑匣子与崩溃取证模块：
1. 实时黑匣子落盘：每 2 秒同步记录 CPU/GPU 负载、各温区温度、INA3221 电压/电流/总功耗、内存余量与当前压测/产测任务，
   并执行 flush + os.fsync()，确保突然拔电/宕机也能保留重启前最后 1~2 秒的硬件状态。
2. 关键运行日志同步落盘：挂钩 LOG_BUS 持久化保存至 logs/blackbox_runtime.log（自动轮转）。
3. 异常重启自动侦测与 6 维系统级取证：
   - Jetson PMC 硬件复位原因寄存器（过温关机 / 看门狗复位 / 外部掉电 / 软件重启）
   - Linux pstore / ramoops 内核 Panic 残存日志
   - journalctl -b -1 上次启动关机前的内核与系统错误日志（安装时自动开启 /var/log/journal 持久化）
   - last -x 开关机与 crash 历史记录
   - 黑匣子断电前最后 30 条温度/功耗/任务遥测快照与最后 40 条运行日志
   - 自动根因智能研判与中文排查建议，落盘保存为 logs/crash_forensics_<时间>.json
"""

import glob
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

from ..utils import LOG_BUS, LOGS_DIR, read_text, run_cmd, ts_file, ts_now

TELEMETRY_FILE = os.path.join(LOGS_DIR, "blackbox_telemetry.jsonl")
RUNTIME_LOG_FILE = os.path.join(LOGS_DIR, "blackbox_runtime.log")
STATE_FILE = os.path.join(LOGS_DIR, ".blackbox_state.json")

MAX_TELEMETRY_LINES = 2000
TRIM_KEEP_LINES = 1400
MAX_RUNTIME_LOG_BYTES = 2 * 1024 * 1024

_RESET_REASON_PATHS = [
    "/sys/devices/platform/tegra_pmc/reset_reason",
    "/sys/kernel/tegra_pmc/reset_reason",
    "/sys/pmc/reset_reason",
    "/proc/device-tree/chosen/reset-reason",
    "/sys/firmware/devicetree/base/chosen/reset-reason",
]


def _get_boot_id() -> str:
    bid = read_text("/proc/sys/kernel/random/boot_id").strip()
    if bid:
        return bid
    return "local-host"


def _get_uptime_s() -> float:
    raw = read_text("/proc/uptime")
    if raw:
        try:
            return round(float(raw.split()[0]), 1)
        except Exception:
            pass
    return 0.0


def _read_hardware_reset_reason() -> Dict[str, str]:
    """读取 Jetson PMC 硬件复位原因寄存器并翻译为中文含义。"""
    raw = ""
    src = ""
    for p in _RESET_REASON_PATHS:
        txt = read_text(p).replace("\x00", "").strip()
        if txt:
            raw = txt
            src = p
            break
    if not raw:
        # 兜底从 /proc/cmdline 中查找 reset_reason / rst_status
        cmdline = read_text("/proc/cmdline")
        m = re.search(r"(?:reset_reason|rst_status|tegra_reset)=([^\s]+)", cmdline)
        if m:
            raw = m.group(1)
            src = "/proc/cmdline"

    low = raw.lower()
    if not raw:
        cn = "未暴露 PMC 寄存器（请结合下方 journalctl -b -1 与黑匣子遥测判断）"
    elif "thermal" in low or "aotag" in low or "tegra_aotag" in low or "overtemp" in low:
        cn = "硬件过温保护关机/复位（Thermal / AOTAG）— 芯片温度触及硬件关机阈值"
    elif "wdt" in low or "watchdog" in low:
        cn = "看门狗超时强制复位（Watchdog）— 内核死锁、驱动卡死或系统无响应"
    elif "power_on" in low or "por" in low or "sys_reset" in low or "pmic" in low or "brownout" in low:
        cn = "供电掉电 / PMIC 复位（Power-On / Brownout）— 电源瞬降、峰值电流超限或外部断电"
    elif "software" in low or "sw_" in low or "tegra_sw" in low or "warm" in low:
        cn = "软件触发重启（Software Reset）— 内核 Panic 自动重启或系统命令重启"
    else:
        cn = "硬件复位码: {}".format(raw)
    return {"raw": raw or "N/A", "source": src or "-", "meaning": cn}


def _check_persistent_journal() -> Dict[str, Any]:
    """检查 /var/log/journal 持久化日志是否开启以及是否存在上一次启动日志 (-b -1)。"""
    has_dir = os.path.isdir("/var/log/journal") and bool(os.listdir("/var/log/journal")) if os.path.isdir("/var/log/journal") else False
    boots_r = run_cmd("journalctl --list-boots --no-pager 2>/dev/null | tail -n 6", timeout=5)
    boots = [ln.strip() for ln in (boots_r.stdout or "").splitlines() if ln.strip()]
    has_prev_boot = len(boots) >= 2
    return {
        "persistent_enabled": has_dir,
        "boot_count_visible": len(boots),
        "has_prev_boot_log": has_prev_boot,
        "recent_boots": boots,
    }


def enable_persistent_journal() -> Dict[str, Any]:
    """一键开启 systemd-journald 磁盘持久化，确保重启后可通过 journalctl -b -1 查崩溃前日志。"""
    try:
        os.makedirs("/var/log/journal", exist_ok=True)
        run_cmd("systemd-tmpfiles --create --prefix /var/log/journal 2>/dev/null || true", timeout=8)
        run_cmd("killall -USR1 systemd-journald 2>/dev/null || systemctl kill -s SIGUSR1 systemd-journald 2>/dev/null || true", timeout=5)
        st = _check_persistent_journal()
        LOG_BUS.log("blackbox", "已启用 systemd 持久化系统日志 (/var/log/journal)", "PASS")
        return {"ok": True, **st}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _read_pstore_ramoops() -> List[Dict[str, str]]:
    """收集 /sys/fs/pstore 下的内核 Panic / ramoops 崩溃残存文件。"""
    items: List[Dict[str, str]] = []
    if not os.path.isdir("/sys/fs/pstore"):
        return items
    for p in sorted(glob.glob("/sys/fs/pstore/*")):
        if not os.path.isfile(p):
            continue
        txt = read_text(p)
        if txt:
            items.append({
                "file": os.path.basename(p),
                "tail": txt[-4000:],
            })
    return items


def _read_tail_jsonl(path: str, limit: int = 30) -> List[Dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    out: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-limit:]
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                out.append(json.loads(ln))
            except Exception:
                continue
    except Exception:
        pass
    return out


def _read_tail_lines(path: str, limit: int = 40) -> List[str]:
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return [ln.rstrip("\r\n") for ln in f.readlines()[-limit:]]
    except Exception:
        return []


def _diagnose_crash_causes(
    reset_info: Dict[str, str],
    pstore_items: List[Dict[str, str]],
    prev_err_lines: List[str],
    prev_tail_lines: List[str],
    telemetry_tail: List[Dict[str, Any]],
) -> List[Dict[str, str]]:
    """综合硬件复位码、内核错误日志、pstore 与断电前黑匣子遥测，自动研判疑似崩溃原因。"""
    findings: List[Dict[str, str]] = []
    joined_log = "\n".join(prev_err_lines + prev_tail_lines).lower()
    raw_reset = (reset_info.get("raw") or "").lower()

    if pstore_items or "kernel panic" in joined_log or "unable to handle kernel" in joined_log or "internal error: oops" in joined_log:
        findings.append({
            "severity": "HIGH",
            "cause": "Linux 内核崩溃 (Kernel Panic / Oops)",
            "advice": "重点检查下方 pstore/ramoops 或 journalctl -b -1 中的调用栈及触发驱动模块（常见于 PCIe/相机/GPU 驱动）。",
        })

    if "thermal" in raw_reset or "aotag" in raw_reset or "thermal shutdown" in joined_log or "critical temperature" in joined_log:
        findings.append({
            "severity": "HIGH",
            "cause": "芯片过温触发硬件/内核热保护关机 (Thermal Shutdown)",
            "advice": "检查散热模组贴合度、风扇转速与 PWM 策略，核对断电前黑匣子遥测中的最高温区曲线。",
        })

    if "out of memory" in joined_log or "oom-killer" in joined_log or "killed process" in joined_log:
        findings.append({
            "severity": "HIGH",
            "cause": "内存耗尽触发 OOM Killer",
            "advice": "检查压测脚本或业务进程内存泄漏，观察黑匣子断电前内存可用量变化。",
        })

    if any(k in joined_log for k in ("over-current", "under-voltage", "undervoltage", "oc1", "oc2", "oc3", "throttl", "soctherm")):
        findings.append({
            "severity": "HIGH",
            "cause": "电源过流/欠压告警 (OC / Undervoltage)",
            "advice": "满载双烤时峰值功率拉低输入电压，请检查直流电源额定功率、线材压降及主板供电电感/电容。",
        })

    if "wdt" in raw_reset or "watchdog" in raw_reset or "watchdog" in joined_log or "soft lockup" in joined_log or "hard lockup" in joined_log:
        findings.append({
            "severity": "HIGH",
            "cause": "看门狗超时 / CPU 软硬死锁 (Watchdog / Lockup)",
            "advice": "检查高负载下是否存在实时内核锁死、中断风暴或外设总线卡死（如 PCIe/I2C/CAN 驱动）。",
        })

    if telemetry_tail:
        last = telemetry_tail[-1]
        max_t = last.get("max_temp_c")
        pwr = last.get("total_power_w")
        if isinstance(max_t, (int, float)) and max_t >= 88.0:
            findings.append({
                "severity": "WARN",
                "cause": "断电前芯片温度偏高（最后记录 {}°C）".format(max_t),
                "advice": "重启前温度已逼近过温降频/关机门限，高度疑似散热不足导致热保护。",
            })
        if isinstance(pwr, (int, float)) and pwr >= 55.0 and ("power_on" in raw_reset or "por" in raw_reset or "pmic" in raw_reset):
            findings.append({
                "severity": "WARN",
                "cause": "高功耗负载下发生供电复位（最后记录功耗 {}W）".format(pwr),
                "advice": "建议换用更大功率电源并监测 12V/19V 输入电压纹波，排查高负载瞬态掉电。",
            })

    if not findings:
        if "power_on" in raw_reset or "por" in raw_reset:
            findings.append({
                "severity": "WARN",
                "cause": "疑似外部突然断电或电源适配器保护（PMC: {}）".format(reset_info.get("raw")),
                "advice": "未发现内核软崩溃记录，请重点排查外部供电稳定性、电源线接触及压测峰值过流保护。",
            })
        else:
            findings.append({
                "severity": "INFO",
                "cause": "未命中明确 Panic/过温特征，已保存全部重启前遥测与系统日志供人工分析",
                "advice": "建议核对下方「断电前黑匣子最后状态」与「上次启动 journalctl -b -1」尾部记录。",
            })
    return findings


def collect_crash_forensics(
    prev_state: Optional[Dict[str, Any]] = None,
    auto_triggered: bool = False,
    save_report: bool = True,
) -> Dict[str, Any]:
    """执行 6 维系统级崩溃/异常重启取证，并落盘保存 JSON 报告。"""
    reset_info = _read_hardware_reset_reason()
    journal_info = _check_persistent_journal()
    pstore_items = _read_pstore_ramoops()

    prev_err_r = run_cmd("journalctl -b -1 -p 0..4 --no-pager -n 100 2>/dev/null", timeout=8)
    prev_err_lines = [ln for ln in (prev_err_r.stdout or "").splitlines() if ln.strip()][-100:]

    prev_tail_r = run_cmd("journalctl -b -1 --no-pager -n 60 2>/dev/null", timeout=8)
    prev_tail_lines = [ln for ln in (prev_tail_r.stdout or "").splitlines() if ln.strip()][-60:]

    last_r = run_cmd("last -x -n 8 reboot shutdown 2>/dev/null", timeout=5)
    last_lines = [ln for ln in (last_r.stdout or "").splitlines() if ln.strip()][:8]

    telemetry_tail = _read_tail_jsonl(TELEMETRY_FILE, limit=30)
    runtime_tail = _read_tail_lines(RUNTIME_LOG_FILE, limit=40)

    findings = _diagnose_crash_causes(reset_info, pstore_items, prev_err_lines, prev_tail_lines, telemetry_tail)

    report: Dict[str, Any] = {
        "captured_at": ts_now(),
        "auto_triggered": auto_triggered,
        "current_boot_id": _get_boot_id(),
        "current_uptime_s": _get_uptime_s(),
        "prev_session": prev_state or {},
        "reset_reason": reset_info,
        "journal_status": journal_info,
        "findings": findings,
        "pstore_ramoops": pstore_items,
        "prev_boot_errors": prev_err_lines,
        "prev_boot_tail": prev_tail_lines,
        "last_reboots": last_lines,
        "telemetry_before_crash": telemetry_tail,
        "runtime_log_tail": runtime_tail,
        "report_file": "",
    }

    if save_report:
        fname = "crash_forensics_{}.json".format(ts_file())
        fpath = os.path.join(LOGS_DIR, fname)
        try:
            with open(fpath, "w", encoding="utf-8") as f:
                json.dump(report, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            report["report_file"] = fname
        except Exception:
            pass

    return report


class BlackboxRecorder:
    """常驻黑匣子守护线程：持续同步落盘硬件遥测与运行日志，开机自动侦测异常重启。"""

    def __init__(self, interval_s: float = 2.0):
        self.interval_s = max(1.0, float(interval_s))
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._started = False
        self._boot_id = _get_boot_id()
        self._sample_count = 0
        self._unclean_detected = False
        self._alert_dismissed = False
        self._latest_forensics: Optional[Dict[str, Any]] = None
        self._last_sample: Optional[Dict[str, Any]] = None

    def _write_state(self, clean_shutdown: bool = False, active_tasks: Optional[List[str]] = None):
        payload = {
            "boot_id": self._boot_id,
            "pid": os.getpid(),
            "last_seen_ts": ts_now(),
            "uptime_s": _get_uptime_s(),
            "clean_shutdown": clean_shutdown,
            "active_tasks": active_tasks or [],
        }
        tmp = STATE_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, STATE_FILE)
        except Exception:
            pass

    def _on_log_entry(self, entry: Dict[str, Any]):
        """LOG_BUS 实时落盘回调：写入 blackbox_runtime.log，关键日志强制 fsync。"""
        line = "[{}] [{}] [{}] {}\n".format(
            entry.get("ts", ""), entry.get("level", "INFO"), entry.get("module", ""), entry.get("message", "")
        )
        need_sync = entry.get("level") in ("FAIL", "WARN", "ERROR") or entry.get("module") in ("stress", "runner", "blackbox", "system")
        with self._lock:
            try:
                if os.path.isfile(RUNTIME_LOG_FILE) and os.path.getsize(RUNTIME_LOG_FILE) > MAX_RUNTIME_LOG_BYTES:
                    backup = RUNTIME_LOG_FILE + ".1"
                    try:
                        os.replace(RUNTIME_LOG_FILE, backup)
                    except Exception:
                        pass
                with open(RUNTIME_LOG_FILE, "a", encoding="utf-8") as f:
                    f.write(line)
                    f.flush()
                    if need_sync:
                        os.fsync(f.fileno())
            except Exception:
                pass

    def start(self):
        if self._started:
            return
        self._started = True

        # 1. 启动前先检查上次会话是否存在异常断电/重启
        prev_state: Optional[Dict[str, Any]] = None
        if os.path.isfile(STATE_FILE):
            try:
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    prev_state = json.load(f)
            except Exception:
                prev_state = None

        pstore_exists = bool(_read_pstore_ramoops())
        if prev_state:
            prev_boot = prev_state.get("boot_id", "")
            was_clean = bool(prev_state.get("clean_shutdown", True))
            if (prev_boot and prev_boot != self._boot_id and not was_clean) or pstore_exists:
                self._unclean_detected = True
                self._latest_forensics = collect_crash_forensics(prev_state=prev_state, auto_triggered=True, save_report=True)
                top_cause = (self._latest_forensics.get("findings") or [{}])[0].get("cause", "未知原因")
                LOG_BUS.log(
                    "blackbox",
                    "检测到上次运行发生异常关机/重启！已自动完成黑匣子取证 [{}] -> {}".format(
                        self._latest_forensics.get("report_file", ""), top_cause
                    ),
                    "WARN",
                )

        # 2. 注册 LOG_BUS 持久化钩子
        LOG_BUS.add_listener(self._on_log_entry)

        # 3. 写入本次启动心跳状态并启动后台采样线程
        self._write_state(clean_shutdown=False, active_tasks=[])
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._loop, name="blackbox-recorder", daemon=True)
        self._thread.start()

    def mark_clean_shutdown(self):
        self._stop_ev.set()
        self._write_state(clean_shutdown=True, active_tasks=[])

    def dismiss_alert(self):
        self._alert_dismissed = True

    def manual_collect(self) -> Dict[str, Any]:
        rep = collect_crash_forensics(prev_state=None, auto_triggered=False, save_report=True)
        self._latest_forensics = rep
        LOG_BUS.log("blackbox", "已手动完成崩溃/重启取证并保存: {}".format(rep.get("report_file", "")), "PASS")
        return rep

    def _collect_one_sample(self) -> Dict[str, Any]:
        from . import diag_monitor, stress_test
        from ..runner import RUNNER

        jt = diag_monitor.get_jtop_metrics()
        st = stress_test.list_stress_status()
        rn = RUNNER.get_status()

        active_tasks: List[str] = []
        if rn.get("running"):
            active_tasks.append("产测:{}({})".format(rn.get("model") or "-", rn.get("current_item") or rn.get("mode")))
        for t in (st.get("tasks") or []):
            active_tasks.append("压测:{}".format(t.get("tag")))

        valid_temps = [t["temp_c"] for t in (jt.get("thermals") or []) if not t.get("pmic_dummy")]
        max_temp = round(max(valid_temps), 1) if valid_temps else None
        hot_zone = ""
        for t in (jt.get("thermals") or []):
            if not t.get("pmic_dummy") and t["temp_c"] == max_temp:
                hot_zone = t["zone"]
                break

        rails_brief = []
        for r in (jt.get("power_rails") or [])[:6]:
            rails_brief.append({
                "ch": r.get("channel"),
                "v": r.get("voltage_v"),
                "ma": r.get("current_ma"),
                "w": r.get("power_w"),
            })

        return {
            "ts": ts_now(),
            "uptime_s": _get_uptime_s(),
            "cpu_pct": jt.get("cpu", {}).get("total_pct"),
            "gpu_pct": jt.get("gpu", {}).get("util_pct"),
            "gpu_mhz": jt.get("gpu", {}).get("cur_mhz"),
            "gpu_temp_c": jt.get("gpu", {}).get("temp_c"),
            "ram_pct": jt.get("memory", {}).get("ram_pct"),
            "ram_used_gb": jt.get("memory", {}).get("ram_used_gb"),
            "ram_total_gb": jt.get("memory", {}).get("ram_total_gb"),
            "total_power_w": jt.get("total_power_w"),
            "max_temp_c": max_temp,
            "hot_zone": hot_zone,
            "load_avg": jt.get("load_avg"),
            "active_tasks": active_tasks,
            "rails": rails_brief,
        }

    def _append_sample(self, sample: Dict[str, Any]):
        line = json.dumps(sample, ensure_ascii=False) + "\n"
        with self._lock:
            try:
                with open(TELEMETRY_FILE, "a", encoding="utf-8") as f:
                    f.write(line)
                    f.flush()
                    os.fsync(f.fileno())
                self._sample_count += 1
                self._last_sample = sample
                # 定期裁剪环形文件，防止长期老化撑爆存储
                if self._sample_count % 120 == 0 and os.path.isfile(TELEMETRY_FILE):
                    with open(TELEMETRY_FILE, "r", encoding="utf-8", errors="replace") as f:
                        lines = f.readlines()
                    if len(lines) > MAX_TELEMETRY_LINES:
                        tmp = TELEMETRY_FILE + ".tmp"
                        with open(tmp, "w", encoding="utf-8") as wf:
                            wf.writelines(lines[-TRIM_KEEP_LINES:])
                            wf.flush()
                            os.fsync(wf.fileno())
                        os.replace(tmp, TELEMETRY_FILE)
            except Exception:
                pass

    def _loop(self):
        while not self._stop_ev.is_set():
            try:
                sample = self._collect_one_sample()
                self._append_sample(sample)
                self._write_state(clean_shutdown=False, active_tasks=sample.get("active_tasks") or [])
            except Exception:
                pass
            self._stop_ev.wait(self.interval_s)

    def get_status(self, tail_n: int = 20) -> Dict[str, Any]:
        tail = _read_tail_jsonl(TELEMETRY_FILE, limit=tail_n)
        # 若内存中还没有最新取证报告，尝试从 logs/ 读取最近一份历史取证
        latest = self._latest_forensics
        if latest is None and os.path.isdir(LOGS_DIR):
            cands = sorted(glob.glob(os.path.join(LOGS_DIR, "crash_forensics_*.json")), reverse=True)
            if cands:
                try:
                    with open(cands[0], "r", encoding="utf-8") as f:
                        latest = json.load(f)
                except Exception:
                    latest = None

        return {
            "recording": self._started and not self._stop_ev.is_set(),
            "interval_s": self.interval_s,
            "boot_id": self._boot_id,
            "uptime_s": _get_uptime_s(),
            "sample_count": self._sample_count,
            "telemetry_file": os.path.basename(TELEMETRY_FILE),
            "runtime_log_file": os.path.basename(RUNTIME_LOG_FILE),
            "unclean_detected": self._unclean_detected and not self._alert_dismissed,
            "reset_reason": _read_hardware_reset_reason(),
            "journal_status": _check_persistent_journal(),
            "recent_telemetry": tail,
            "latest_forensics": latest,
        }


BLACKBOX = BlackboxRecorder(interval_s=2.0)
