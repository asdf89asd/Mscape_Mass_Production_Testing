#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows / Linux 对端 iperf3 联动助手（配合 Jetson 产测上位机做双向单口/多口并发打流）。

用法示例:
  1) 在 Windows 启动 4 个服务端端口 (5201~5204)，供 Jetson 4 路网口同时并发打流:
       python win_iperf3_helper.py server --base-port 5201 --count 4
  2) 从 Windows 主动向 Jetson 服务端打流:
       python win_iperf3_helper.py client --host 10.10.3.254 --port 5201 --time 10 --parallel 4
"""

import argparse
import shutil
import subprocess
import sys
import time


def find_iperf3() -> str:
    exe = shutil.which("iperf3") or shutil.which("iperf3.exe")
    if not exe:
        print("错误: 未在 PATH 中找到 iperf3 / iperf3.exe。")
        print("Windows 下载地址: https://files.budman.pw/ 或 https://iperf.fr/iperf-download.php")
        print("解压后将 iperf3.exe 放到本脚本同目录或系统 PATH 中即可。")
        sys.exit(1)
    return exe


def run_servers(base_port: int, count: int, bind_ip: str):
    exe = find_iperf3()
    procs = []
    print(f">>> 启动 {count} 个 iperf3 服务端: 端口 {base_port} ~ {base_port + count - 1}")
    try:
        for i in range(count):
            port = base_port + i
            cmd = [exe, "-s", "-p", str(port)]
            if bind_ip:
                cmd += ["-B", bind_ip]
            p = subprocess.Popen(cmd)
            procs.append((port, p))
            print(f"  [OK] 服务端已监听端口 {port} (PID={p.pid})")
        print(">>> 按 Ctrl+C 停止全部服务端...")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n>>> 正在停止全部 iperf3 服务端...")
        for _, p in procs:
            p.terminate()


def run_client(host: str, port: int, duration: int, parallel: int, reverse: bool, udp: bool, bw: str):
    exe = find_iperf3()
    cmd = [exe, "-c", host, "-p", str(port), "-t", str(duration), "-P", str(parallel)]
    if reverse:
        cmd.append("-R")
    if udp:
        cmd += ["-u", "-b", bw]
    print(">>> 执行命令:", " ".join(cmd))
    subprocess.run(cmd)


def main():
    parser = argparse.ArgumentParser(description="Windows/Linux 对端 iperf3 联动工具")
    sub = parser.add_subparsers(dest="mode", required=True)

    ps = sub.add_parser("server", help="启动一个或多个 iperf3 服务端")
    ps.add_argument("--base-port", type=int, default=5201, help="起始端口 (默认 5201)")
    ps.add_argument("--count", type=int, default=4, help="并发监听端口数 (默认 4，适配 4 口并发打流)")
    ps.add_argument("--bind", default="", help="可选绑定本机 IP")

    pc = sub.add_parser("client", help="作为客户端向 Jetson iperf3 服务端打流")
    pc.add_argument("--host", required=True, help="Jetson IP 地址")
    pc.add_argument("--port", type=int, default=5201, help="目标端口")
    pc.add_argument("--time", type=int, default=10, help="打流时长(秒)")
    pc.add_argument("--parallel", type=int, default=4, help="并发流数 (-P)")
    pc.add_argument("--reverse", action="store_true", help="反向下载模式 (-R)")
    pc.add_argument("--udp", action="store_true", help="使用 UDP 打流")
    pc.add_argument("--bw", default="100M", help="UDP 带宽限制 (默认 100M)")

    args = parser.parse_args()
    if args.mode == "server":
        run_servers(args.base_port, args.count, args.bind)
    else:
        run_client(args.host, args.port, args.time, args.parallel, args.reverse, args.udp, args.bw)


if __name__ == "__main__":
    main()
