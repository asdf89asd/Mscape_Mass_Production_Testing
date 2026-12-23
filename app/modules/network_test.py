#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块 (11) ETH 网口测试 + (12) WiFi 连通与打流测试：
- 自动发现所有有线网口（eth* / mgbe* / enp* / eno*），展示 Link 状态、速率、双工、IP、MAC、型号驱动
- 支持单网口/多网口 Ping 测试
- 支持 iperf3 打流测试：支持 Jetson 作为 Client 或 Server（与 Windows/Linux 双向配合），支持单口与多口同时并发打流压测
- 支持 WiFi 热点扫描、nmcli 一键连接、Ping 连通性测试及 WiFi iperf3 打流测试
"""

import concurrent.futures
import json
import os
import re
import select
import shutil
import signal
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

from ..compat import is_virtual_net_iface
from ..utils import LOG_BUS, read_text, run_cmd

_IPERF_LOCK = threading.Lock()
_IPERF_SERVERS: Dict[str, Dict[str, Any]] = {}


def list_ethernet_interfaces() -> List[Dict[str, Any]]:
    """自动获取所有有线以太网口及其 Link/速率/IP/驱动信息。"""
    net_dir = "/sys/class/net"
    if not os.path.isdir(net_dir):
        return []
    items = []
    for iface in sorted(os.listdir(net_dir)):
        if is_virtual_net_iface(iface):
            continue
        if not iface.startswith(("eth", "mgbe", "enp", "eno", "ens")):
            continue
        if os.path.isdir(os.path.join(net_dir, iface, "wireless")):
            continue
        mac = read_text(os.path.join(net_dir, iface, "address"))
        oper = read_text(os.path.join(net_dir, iface, "operstate"), "unknown")
        carrier = read_text(os.path.join(net_dir, iface, "carrier"), "0")
        speed_raw = read_text(os.path.join(net_dir, iface, "speed"))

        et = run_cmd(f"ethtool {iface} 2>/dev/null", timeout=3).stdout
        m_spd = re.search(r"Speed:\s*(\S+)", et)
        m_dup = re.search(r"Duplex:\s*(\S+)", et)
        m_lnk = re.search(r"Link detected:\s*(\S+)", et)
        speed_str = m_spd.group(1) if m_spd else (f"{speed_raw}Mb/s" if speed_raw.isdigit() else "Unknown")
        speed_mbps = 0
        m_num = re.search(r"(\d+)", speed_str)
        if m_num:
            speed_mbps = int(m_num.group(1))
        link_up = (m_lnk.group(1).lower() == "yes") if m_lnk else (carrier == "1")

        et_i = run_cmd(f"ethtool -i {iface} 2>/dev/null", timeout=3).stdout
        driver = ""
        for ln in et_i.splitlines():
            if ln.startswith("driver:"):
                driver = ln.split(":", 1)[1].strip()
                break

        ip_out = run_cmd(f"ip -4 -br addr show {iface}", timeout=3).stdout
        m_ip = re.search(r"(\d+\.\d+\.\d+\.\d+)", ip_out)
        ip_addr = m_ip.group(1) if m_ip else ""

        items.append({
            "iface": iface,
            "link": link_up,
            "operstate": oper,
            "speed": speed_str,
            "speed_mbps": speed_mbps,
            "duplex": m_dup.group(1) if m_dup else "-",
            "ip": ip_addr,
            "mac": mac,
            "driver": driver or "-",
        })
    return items


def ping_interface(iface: str, target: str, count: int = 5, stop_event: Optional[threading.Event] = None) -> Dict[str, Any]:
    """指定网卡执行 Ping 测试，解析丢包率与平均延迟。"""
    target = (target or "223.5.5.5").strip()
    count = max(1, min(100, int(count)))
    cmd = ["ping", "-c", str(count), "-i", "0.2", "-W", "2"]
    if iface:
        cmd += ["-I", iface]
    cmd.append(target)

    r = run_cmd(cmd, timeout=max(10.0, count * 2.5), cancel_event=stop_event)
    out = r.stdout + "\n" + r.stderr
    m_loss = re.search(r"(\d+(?:\.\d+)?)%\s+packet loss", out)
    m_rtt = re.search(r"min/avg/max(?:/mdev)?\s*=\s*([0-9.]+)/([0-9.]+)/([0-9.]+)", out)
    loss = float(m_loss.group(1)) if m_loss else (0.0 if r.returncode == 0 else 100.0)
    avg_ms = float(m_rtt.group(2)) if m_rtt else None
    passed = (r.returncode == 0 and loss < 100.0)

    detail = f"{iface or '默认路由'} -> {target}: 丢包 {loss}%" + (f", 平均延迟 {avg_ms}ms" if avg_ms is not None else "")
    if not passed and r.stderr.strip():
        detail += f" ({r.stderr.strip()[:120]})"
    LOG_BUS.log("network", detail, "PASS" if passed else "FAIL")
    return {
        "iface": iface,
        "target": target,
        "passed": passed,
        "loss_pct": loss,
        "avg_ms": avg_ms,
        "detail": detail,
        "raw": out.strip()[-600:],
    }


def run_ethernet_check(eth_cfg: Dict[str, Any], selected_ifaces: Optional[List[str]] = None, stop_event: Optional[threading.Event] = None) -> Dict[str, Any]:
    """检测选定（或已连接）以太网口 Link、速率与 Ping。"""
    ifaces = list_ethernet_interfaces()
    if not ifaces:
        return {"name": "ETH 以太网测试", "passed": False, "detail": "未发现任何以太网口", "interfaces": []}

    target = eth_cfg.get("ping_target", "223.5.5.5")
    count = int(eth_cfg.get("ping_count", 5))
    min_speed = int(eth_cfg.get("min_speed_mbps", 1000))

    expected_ifaces = eth_cfg.get("expected_ifaces") or []
    iface_map = {i["iface"]: i for i in ifaces}
    results = []
    all_ok = True

    if selected_ifaces:
        targets = [iface_map[n] for n in selected_ifaces if n in iface_map]
    elif expected_ifaces:
        targets = []
        for req_name in expected_ifaces:
            if req_name in iface_map:
                targets.append(iface_map[req_name])
            else:
                all_ok = False
                results.append({"iface": req_name, "link": False, "speed": "-", "speed_mbps": 0, "passed": False, "ping": None, "detail": "网口不存在"})
    else:
        # 优先测已 Link 的接口，若全部未 Link 则全部报出
        linked = [i for i in ifaces if i["link"]]
        targets = linked if linked else ifaces
    for info in targets:
        if stop_event and stop_event.is_set():
            return {"name": "ETH 以太网测试", "passed": False, "detail": "测试已中止", "interfaces": results}
        iface = info["iface"]
        if not info["link"]:
            all_ok = False
            results.append({**info, "passed": False, "ping": None, "detail": "未插网线 / Link Down"})
            continue
        if min_speed > 0 and info["speed_mbps"] < min_speed:
            all_ok = False
            results.append({**info, "passed": False, "ping": None, "detail": f"速率 {info['speed']} 低于期望 {min_speed}Mb/s"})
            continue
        p = ping_interface(iface, target, count=count, stop_event=stop_event)
        if not p["passed"]:
            all_ok = False
        results.append({**info, "passed": p["passed"], "ping": p, "detail": f"{info['speed']} | {p['detail']}"})

    ok_cnt = sum(1 for r in results if r["passed"])
    summary = f"{ok_cnt}/{len(results)} 个以太网口检测通过"
    return {"name": "ETH 以太网测试", "passed": all_ok, "detail": summary, "interfaces": results}


# ==================== iperf3 打流（Client 单口/多口并发 + Server 管理） ====================
def list_iperf_servers() -> List[Dict[str, Any]]:
    with _IPERF_LOCK:
        out = []
        for key, info in list(_IPERF_SERVERS.items()):
            proc = info["proc"]
            if proc.poll() is None:
                out.append({
                    "id": key,
                    "port": info["port"],
                    "bind_ip": info["bind_ip"],
                    "pid": proc.pid,
                    "uptime_s": round(time.time() - info["start_ts"], 1),
                })
            else:
                _IPERF_SERVERS.pop(key, None)
        return out


def start_iperf_server(port: int = 5201, bind_ip: str = "") -> Dict[str, Any]:
    """在 Jetson 端启动 iperf3 服务端（支持按不同端口/网卡 IP 启动多个服务端）。"""
    if not shutil.which("iperf3"):
        return {"ok": False, "error": "系统未安装 iperf3"}
    port = int(port)
    bind_ip = (bind_ip or "").strip()
    key = f"{bind_ip or '0.0.0.0'}:{port}"

    with _IPERF_LOCK:
        if key in _IPERF_SERVERS and _IPERF_SERVERS[key]["proc"].poll() is None:
            return {"ok": True, "id": key, "pid": _IPERF_SERVERS[key]["proc"].pid, "message": "服务端已在运行"}
        cmd = ["iperf3", "-s", "-p", str(port)]
        if bind_ip:
            cmd += ["-B", bind_ip]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, preexec_fn=os.setsid)
        time.sleep(0.3)
        if proc.poll() is not None:
            err = proc.stdout.read() if proc.stdout else "启动失败"
            return {"ok": False, "error": err.strip()}
        _IPERF_SERVERS[key] = {"proc": proc, "port": port, "bind_ip": bind_ip or "0.0.0.0", "start_ts": time.time()}

    LOG_BUS.log("iperf3", f"已启动 Jetson iperf3 服务端: {key} (PID={proc.pid})", "PASS")
    return {"ok": True, "id": key, "pid": proc.pid, "port": port, "bind_ip": bind_ip or "0.0.0.0"}


def stop_iperf_server(server_id: str = "all") -> Dict[str, Any]:
    with _IPERF_LOCK:
        targets = list(_IPERF_SERVERS.keys()) if server_id == "all" else ([server_id] if server_id in _IPERF_SERVERS else [])
        for k in targets:
            proc = _IPERF_SERVERS.pop(k)["proc"]
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    proc.terminate()
        LOG_BUS.log("iperf3", f"已停止 iperf3 服务端: {targets}")
        return {"ok": True, "stopped": targets}


def _run_single_iperf_client(task: Dict[str, Any]) -> Dict[str, Any]:
    """执行单条 iperf3 客户端打流任务（JSON 输出解析吞吐率/重传/丢包）。"""
    if not shutil.which("iperf3"):
        return {"passed": False, "error": "未安装 iperf3", "iface": task.get("iface", "")}

    iface = (task.get("iface") or "").strip()
    server_ip = (task.get("server_ip") or "").strip()
    port = int(task.get("port", 5201))
    duration = max(1, min(3600, int(task.get("duration_s", 10))))
    parallel = max(1, min(32, int(task.get("parallel", 4))))
    protocol = (task.get("protocol") or "tcp").lower()
    reverse = bool(task.get("reverse", False))
    bidir = bool(task.get("bidir", False))
    udp_bw = (task.get("udp_bandwidth") or "100M").strip()

    if not server_ip:
        return {"passed": False, "error": "请填写 iperf3 服务端 IP", "iface": iface}

    bind_ip = (task.get("bind_ip") or "").strip()
    if not bind_ip and iface:
        ip_out = run_cmd(f"ip -4 -br addr show {iface}", timeout=3).stdout
        m_ip = re.search(r"(\d+\.\d+\.\d+\.\d+)", ip_out)
        if m_ip:
            bind_ip = m_ip.group(1)

    cmd = ["iperf3", "-c", server_ip, "-p", str(port), "-t", str(duration), "-P", str(parallel), "-J"]
    if bind_ip:
        cmd += ["-B", bind_ip]
    if protocol == "udp":
        cmd += ["-u", "-b", udp_bw]
    if bidir:
        cmd.append("--bidir")
    elif reverse:
        cmd.append("-R")

    LOG_BUS.log("iperf3", f"启动打流 [{iface or '默认'}({bind_ip or 'auto'}) -> {server_ip}:{port}] {'UDP' if protocol=='udp' else 'TCP'} P={parallel} t={duration}s {'-R' if reverse else ''}")
    r = run_cmd(cmd, timeout=duration + 25)
    try:
        data = json.loads(r.stdout)
    except Exception:
        err = (r.stderr or r.stdout or "iperf3 执行失败").strip()
        LOG_BUS.log("iperf3", f"打流失败 [{iface} -> {server_ip}:{port}]: {err[:200]}", "FAIL")
        return {"iface": iface, "bind_ip": bind_ip, "server": f"{server_ip}:{port}", "passed": False, "error": err[:300]}

    if "error" in data:
        LOG_BUS.log("iperf3", f"打流报错 [{iface}]: {data['error']}", "FAIL")
        return {"iface": iface, "bind_ip": bind_ip, "server": f"{server_ip}:{port}", "passed": False, "error": data["error"]}

    end = data.get("end", {})
    if protocol == "udp":
        s = end.get("sum", {})
        tx_mbps = round(s.get("bits_per_second", 0) / 1e6, 2)
        rx_mbps = tx_mbps
        jitter = round(s.get("jitter_ms", 0), 3)
        lost_pct = round(s.get("lost_percent", 0), 2)
        detail = f"UDP {tx_mbps} Mbps | 抖动 {jitter}ms | 丢包 {lost_pct}%"
    else:
        sent = end.get("sum_sent", {})
        recv = end.get("sum_received", {})
        tx_mbps = round(sent.get("bits_per_second", 0) / 1e6, 2)
        rx_mbps = round(recv.get("bits_per_second", 0) / 1e6, 2)
        retrans = sent.get("retransmits", 0)
        detail = f"发送 {tx_mbps} Mbps / 接收 {rx_mbps} Mbps | 重传 {retrans}"

    LOG_BUS.log("iperf3", f"打流完成 [{iface or '默认'} -> {server_ip}:{port}]: {detail}", "PASS")
    return {
        "iface": iface or "default",
        "bind_ip": bind_ip,
        "server": f"{server_ip}:{port}",
        "protocol": protocol.upper(),
        "direction": "双向" if bidir else ("下载(-R)" if reverse else "上传"),
        "tx_mbps": tx_mbps,
        "rx_mbps": rx_mbps,
        "passed": True,
        "detail": detail,
    }


def run_iperf_batch(tasks: List[Dict[str, Any]]) -> Dict[str, Any]:
    """支持单网口打流或多网口同时并发打流压测。"""
    if not tasks:
        return {"name": "iperf3 打流测试", "passed": False, "detail": "未配置任何打流任务", "results": []}

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futs = [pool.submit(_run_single_iperf_client, t) for t in tasks]
        for fut in futs:
            results.append(fut.result())

    ok_cnt = sum(1 for r in results if r.get("passed"))
    total_tx = round(sum(r.get("tx_mbps", 0) for r in results if r.get("passed")), 2)
    total_rx = round(sum(r.get("rx_mbps", 0) for r in results if r.get("passed")), 2)
    passed = ok_cnt == len(results)
    summary = f"{ok_cnt}/{len(results)} 路打流成功 | 汇总发送 {total_tx} Mbps / 接收 {total_rx} Mbps"
    return {
        "name": "iperf3 打流测试",
        "passed": passed,
        "detail": summary,
        "total_tx_mbps": total_tx,
        "total_rx_mbps": total_rx,
        "results": results,
    }


def _stream_single_tcp_iperf(
    iface: str,
    bind_ip: str,
    server_ip: str,
    port: int,
    duration: int,
    parallel: int,
    stop_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """逐秒流式输出 TCP iperf3 吞吐数据到 LOG_BUS('ethernet')，供并行老化窗口实时展示。"""
    cmd = ["iperf3", "-c", server_ip, "-p", str(port), "-t", str(duration), "-P", str(parallel), "-i", "1", "--forceflush"]
    if bind_ip:
        cmd += ["-B", bind_ip]
    tag = iface or (bind_ip or "default")
    LOG_BUS.log("ethernet", "TCP打流启动 [{}({}) -> {}:{}] P={} t={}s".format(tag, bind_ip or "auto", server_ip, port, parallel, duration))

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            preexec_fn=os.setsid if hasattr(os, "setsid") else None,
        )
    except Exception as e:
        LOG_BUS.log("ethernet", "[{}] 启动 iperf3 失败: {}".format(tag, e), "FAIL")
        return {"iface": tag, "passed": False, "detail": str(e)}

    last_mbps = 0.0
    summary_line = ""
    err_lines: List[str] = []
    try:
        assert proc.stdout is not None
        while True:
            if stop_event and stop_event.is_set():
                try:
                    if hasattr(os, "killpg"):
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    else:
                        proc.terminate()
                except Exception:
                    pass
                break
            # Linux 下使用 select 0.15s 超时避免对端卡顿时阻塞停止信号
            if os.name != "nt":
                ready, _, _ = select.select([proc.stdout], [], [], 0.15)
                if not ready:
                    if proc.poll() is not None:
                        break
                    continue
            raw_ln = proc.stdout.readline()
            if raw_ln == "":
                if proc.poll() is not None:
                    break
                continue
            ln = raw_ln.strip()
            if not ln:
                continue
            if "iperf3: error" in ln.lower() or "unable to" in ln.lower():
                err_lines.append(ln)
                LOG_BUS.log("ethernet", "[{}] {}".format(tag, ln), "FAIL")
                continue
            # 过滤出 SUM 或单流每秒速率行与最终 sender/receiver 行
            is_sum = ln.startswith("[SUM]")
            is_single_interval = (parallel == 1 and "sec" in ln and ("bits/sec" in ln))
            if is_sum or is_single_interval or "sender" in ln or "receiver" in ln:
                m_bw = re.search(r"([0-9.]+)\s+([KMG])bits/sec", ln)
                if m_bw:
                    val = float(m_bw.group(1))
                    unit = m_bw.group(2)
                    mbps = val * 1000.0 if unit == "G" else (val / 1000.0 if unit == "K" else val)
                    last_mbps = round(mbps, 2)
                if "sender" in ln or "receiver" in ln:
                    summary_line = ln
                LOG_BUS.log("ethernet", "[{}] {}".format(tag, ln), "PASS" if ("receiver" in ln or "sender" in ln) else "INFO")
        proc.wait(timeout=5)
    except Exception as e:
        err_lines.append(str(e))
    finally:
        if proc.poll() is None:
            try:
                if hasattr(os, "killpg"):
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                else:
                    proc.kill()
            except Exception:
                pass

    if stop_event and stop_event.is_set():
        return {"iface": tag, "passed": False, "detail": "TCP打流已中止", "mbps": last_mbps}
    ok = (proc.returncode == 0 and not err_lines and last_mbps > 0)
    detail = "{} Mbps{}".format(last_mbps, " (" + summary_line + ")" if summary_line else "") if ok else ("; ".join(err_lines[:2]) or "TCP打流失败")
    return {"iface": tag, "passed": ok, "mbps": last_mbps, "detail": detail}


def run_ethernet_aging_step(eth_cfg: Dict[str, Any], stop_event: Optional[threading.Event] = None) -> Dict[str, Any]:
    """全功能老化专用 ETH 测试：默认执行 TCP iperf3 实时打流（可配置对端 IP 或切换 Ping 模式）。"""
    mode = (eth_cfg.get("aging_mode") or "tcp").lower()
    server_ip = (eth_cfg.get("iperf_server_ip") or "").strip()
    if mode != "tcp":
        return run_ethernet_check(eth_cfg, stop_event=stop_event)

    if not shutil.which("iperf3"):
        LOG_BUS.log("ethernet", "未安装 iperf3，自动降级为 ETH Ping 连通检测", "WARN")
        return run_ethernet_check(eth_cfg, stop_event=stop_event)

    port = int(eth_cfg.get("iperf_port", 5201))
    duration = max(2, min(60, int(eth_cfg.get("iperf_duration_s", 5))))
    parallel = max(1, min(16, int(eth_cfg.get("iperf_parallel", 4))))

    ifaces = list_ethernet_interfaces()
    linked = [i for i in ifaces if i["link"] and i["ip"]]

    # 未填写外部 iperf3 Server IP 时，自动拉起本机 127.0.0.1 iperf3 服务端或回退 Ping，避免空白报错
    if not server_ip:
        LOG_BUS.log("ethernet", "未填写外部 iperf3 Server IP，自动在本机 127.0.0.1:{} 执行 TCP 环回打流（填入外部对端 IP 即切真网卡打流）".format(port), "WARN")
        start_iperf_server(port=port, bind_ip="127.0.0.1")
        r = _stream_single_tcp_iperf("lo-tcp", "127.0.0.1", "127.0.0.1", port, duration, parallel, stop_event=stop_event)
        return {
            "name": "ETH TCP 打流测试",
            "passed": r["passed"],
            "detail": "本机TCP环回 {} Mbps (建议填写对端IP进行物理网口打流)".format(r.get("mbps", 0)) if r["passed"] else r["detail"],
            "results": [r],
        }

    # 若外部对端 IP 为 127.0.0.1，确保本机 server 已启动
    if server_ip in ("127.0.0.1", "localhost"):
        start_iperf_server(port=port, bind_ip="127.0.0.1")
        r = _stream_single_tcp_iperf("lo-tcp", "127.0.0.1", "127.0.0.1", port, duration, parallel, stop_event=stop_event)
        return {"name": "ETH TCP 打流测试", "passed": r["passed"], "detail": "TCP {} Mbps".format(r.get("mbps", 0)), "results": [r]}

    if not linked:
        # 没有获取到 IP 的有线口时，直接不绑定 -B 走默认路由打流
        r = _stream_single_tcp_iperf("default", "", server_ip, port, duration, parallel, stop_event=stop_event)
        return {"name": "ETH TCP 打流测试", "passed": r["passed"], "detail": "TCP -> {}: {}".format(server_ip, r["detail"]), "results": [r]}

    # 选出能到达对端或已指定网口（多网口并发各占 port+idx 端口，或单网口直连 port）
    selected_ifaces = eth_cfg.get("selected_ifaces") or []
    targets = [i for i in linked if (not selected_ifaces or i["iface"] in selected_ifaces)]
    if not targets:
        targets = [linked[0]]

    # 默认若仅 1 个对端端口且多网口，只用与对端同网段/首个有 IP 的口，避免多口抢同一 iperf3 单端口（iperf3 服务端单端口同一时刻只接 1 个 client）
    chosen = targets[0]
    srv_prefix = ".".join(server_ip.split(".")[:3])
    for cand in targets:
        if cand["ip"].startswith(srv_prefix + "."):
            chosen = cand
            break

    r = _stream_single_tcp_iperf(chosen["iface"], chosen["ip"], server_ip, port, duration, parallel, stop_event=stop_event)
    summary = "TCP [{} -> {}:{}] {} Mbps".format(chosen["iface"], server_ip, port, r.get("mbps", 0)) if r["passed"] else r["detail"]
    return {
        "name": "ETH TCP 打流测试",
        "passed": r["passed"],
        "detail": summary,
        "results": [r],
    }


# ==================== WiFi 状态、扫描、连接、Ping 与打流 ====================
def get_wifi_status() -> Dict[str, Any]:
    """获取当前 WiFi 网卡、已连接 SSID、IP、信号强度与周边热点。"""
    net_dir = "/sys/class/net"
    wifi_ifs = []
    if os.path.isdir(net_dir):
        for n in sorted(os.listdir(net_dir)):
            if is_virtual_net_iface(n):
                continue
            if n.startswith(("wlan", "wlp")) or os.path.isdir(os.path.join(net_dir, n, "wireless")):
                wifi_ifs.append(n)

    iface = wifi_ifs[0] if wifi_ifs else ""
    active_ssid = ""
    signal_pct = ""
    ip_addr = ""
    if iface:
        ip_out = run_cmd(f"ip -4 -br addr show {iface}", timeout=3).stdout
        m_ip = re.search(r"(\d+\.\d+\.\d+\.\d+)", ip_out)
        ip_addr = m_ip.group(1) if m_ip else ""

        nm = run_cmd("nmcli -t -f ACTIVE,SSID,SIGNAL device wifi list 2>/dev/null", timeout=8).stdout
        for ln in nm.splitlines():
            if ln.startswith("yes:"):
                parts = ln.split(":")
                active_ssid = parts[1] if len(parts) > 1 else ""
                signal_pct = parts[2] if len(parts) > 2 else ""
                break

    return {
        "interfaces": wifi_ifs,
        "iface": iface,
        "connected_ssid": active_ssid,
        "signal": signal_pct,
        "ip": ip_addr,
    }


def scan_wifi_networks() -> List[Dict[str, str]]:
    """通过 nmcli 扫描周边 WiFi 热点列表。"""
    r = run_cmd("nmcli -t -f ACTIVE,SSID,SIGNAL,SECURITY,FREQ device wifi list --rescan yes 2>/dev/null", timeout=15)
    nets = []
    seen = set()
    for ln in r.stdout.splitlines():
        parts = ln.split(":")
        if len(parts) >= 4:
            ssid = parts[1].strip()
            if not ssid or ssid in seen:
                continue
            seen.add(ssid)
            nets.append({
                "active": parts[0] == "yes",
                "ssid": ssid,
                "signal": parts[2],
                "security": parts[3],
                "freq": parts[4] if len(parts) > 4 else "",
            })
    nets.sort(key=lambda x: int(x["signal"]) if x["signal"].isdigit() else 0, reverse=True)
    return nets


def connect_wifi(ssid: str, password: str = "", iface: str = "", stop_event: Optional[threading.Event] = None) -> Dict[str, Any]:
    """通过 nmcli 连接指定 WiFi 热点并等待 DHCP 获取 IPv4。"""
    if not shutil.which("nmcli"):
        return {"ok": False, "error": "系统未安装 nmcli"}
    ssid = (ssid or "").strip()
    if not ssid:
        return {"ok": False, "error": "请填写 WiFi SSID"}

    status = get_wifi_status()
    iface = iface or status["iface"]
    if not iface:
        return {"ok": False, "error": "未找到 WiFi 网卡"}

    run_cmd(f"ip link set {iface} up", timeout=5, cancel_event=stop_event)
    cmd = ["nmcli", "device", "wifi", "connect", ssid]
    if password:
        cmd += ["password", password]
    if iface:
        cmd += ["ifname", iface]
    LOG_BUS.log("wifi", f"正在连接 WiFi: {ssid} (网卡 {iface})...")
    r = run_cmd(cmd, timeout=25, cancel_event=stop_event)

    for _ in range(10):
        if stop_event and stop_event.is_set():
            return {"ok": False, "error": "已中止连接"}
        st = get_wifi_status()
        if st["connected_ssid"] == ssid and st["ip"]:
            LOG_BUS.log("wifi", f"WiFi 连接成功: {ssid}, IP={st['ip']}", "PASS")
            return {"ok": True, **st}
        for _s in range(15):
            if stop_event and stop_event.is_set():
                return {"ok": False, "error": "已中止连接"}
            time.sleep(0.1)

    err = (r.stderr or r.stdout or "连接超时或密码错误").strip()
    LOG_BUS.log("wifi", f"WiFi 连接失败: {err}", "FAIL")
    return {"ok": False, "error": err}


def run_wifi_test(wifi_cfg: Dict[str, Any], do_iperf: bool = False, stop_event: Optional[threading.Event] = None) -> Dict[str, Any]:
    """WiFi 综合测试：检查/连接热点 -> Ping 连通性 -> 可选 iperf3 打流。"""
    st = get_wifi_status()
    iface = st["iface"]
    if not iface:
        return {"name": "WiFi 连通与打流测试", "passed": False, "detail": "未检测到 WiFi 网卡"}

    ssid = (wifi_cfg.get("ssid") or "").strip()
    password = wifi_cfg.get("password") or ""
    if ssid and st["connected_ssid"] != ssid:
        conn = connect_wifi(ssid, password, iface=iface, stop_event=stop_event)
        if not conn.get("ok"):
            return {"name": "WiFi 连通与打流测试", "passed": False, "detail": f"连接 {ssid} 失败: {conn.get('error')}"}
        st = get_wifi_status()

    if stop_event and stop_event.is_set():
        return {"name": "WiFi 连通与打流测试", "passed": False, "detail": "测试已中止"}
    if not st["ip"]:
        return {"name": "WiFi 连通与打流测试", "passed": False, "detail": f"{iface} 未获取到 IP 地址"}

    ping_res = ping_interface(iface, wifi_cfg.get("ping_target", "www.baidu.com"), count=int(wifi_cfg.get("ping_count", 5)), stop_event=stop_event)
    iperf_res = None
    passed = ping_res["passed"]
    detail = f"SSID={st['connected_ssid'] or '当前热点'}({st['ip']}) | {ping_res['detail']}"

    if do_iperf and wifi_cfg.get("iperf_server_ip"):
        iperf_res = _run_single_iperf_client({
            "iface": iface,
            "server_ip": wifi_cfg["iperf_server_ip"],
            "port": wifi_cfg.get("iperf_port", 5201),
            "duration_s": wifi_cfg.get("iperf_duration_s", 10),
            "parallel": wifi_cfg.get("iperf_parallel", 4),
            "protocol": wifi_cfg.get("iperf_protocol", "tcp"),
            "reverse": wifi_cfg.get("iperf_reverse", False),
        })
        passed = passed and iperf_res.get("passed", False)
        detail += f" | iperf3: {iperf_res.get('detail') or iperf_res.get('error')}"

    if wifi_cfg.get("check_bluetooth"):
        bt_devs = []
        bt_sys = "/sys/class/bluetooth"
        if os.path.isdir(bt_sys):
            bt_devs = [d for d in sorted(os.listdir(bt_sys)) if d.startswith("hci")]
        bt_ok = len(bt_devs) > 0
        passed = passed and bt_ok
        detail += f" | 蓝牙: {'正常(' + ','.join(bt_devs) + ')' if bt_ok else '未检测到蓝牙控制器'}"

    return {
        "name": "WiFi 连通与打流测试",
        "passed": passed,
        "detail": detail,
        "status": st,
        "ping": ping_res,
        "iperf": iperf_res,
    }
