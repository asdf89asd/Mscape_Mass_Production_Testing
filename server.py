#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jetson 多型号产测上位机 Web 服务（零外部依赖，纯 Python 标准库）。"""

import argparse
import json
import mimetypes
import os
import signal
import sys
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

from app import profiles
from app.compat import ThreadingHTTPServer
from app.modules import (
    audio_test,
    blackbox,
    can_test,
    diag_monitor,
    env_manager,
    gpio_test,
    i2c_test,
    network_test,
    serial_test,
    spi_test,
    stress_test,
    sysinfo,
    usb_monitor,
)
from app.runner import ITEM_LABELS, RUNNER
from app.utils import LOG_BUS, LOGS_DIR, WEB_DIR


class TesterRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args):
        # 静默常规 HTTP 访问日志，保持控制台清爽
        pass

    def _send_json(self, data, status: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8", errors="replace"))

    def _serve_static(self, rel_path: str):
        if rel_path in ("", "/"):
            rel_path = "index.html"
        rel_path = rel_path.lstrip("/")
        full_path = os.path.abspath(os.path.join(WEB_DIR, rel_path))
        if not full_path.startswith(os.path.abspath(WEB_DIR)) or not os.path.isfile(full_path):
            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
            return
        mime, _ = mimetypes.guess_type(full_path)
        if full_path.endswith(".js"):
            mime = "application/javascript; charset=utf-8"
        elif full_path.endswith(".css"):
            mime = "text/css; charset=utf-8"
        elif full_path.endswith(".html"):
            mime = "text/html; charset=utf-8"
        with open(full_path, "rb") as f:
            content = f.read()
        self.send_response(200)
        self.send_header("Content-Type", mime or "application/octet-stream")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def _serve_log_file(self, filename: str):
        safe = os.path.basename(filename)
        fpath = os.path.join(LOGS_DIR, safe)
        if not os.path.isfile(fpath):
            self.send_error(HTTPStatus.NOT_FOUND, "Log Not Found")
            return
        with open(fpath, "rb") as f:
            content = f.read()
        self.send_response(200)
        ctype = "application/json; charset=utf-8" if safe.endswith(".json") else "text/plain; charset=utf-8"
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Disposition", f'inline; filename="{safe}"')
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if not path.startswith("/api/"):
                if path.startswith("/logs/"):
                    return self._serve_log_file(path[len("/logs/"):])
                return self._serve_static(path)

            if path == "/api/health":
                return self._send_json({
                    "ok": True,
                    "is_root": os.geteuid() == 0 if hasattr(os, "geteuid") else False,
                    "version": env_manager.get_app_version(),
                    "deb_info": env_manager.get_deb_package_info(),
                    "branding": env_manager.load_branding(),
                    "items": ITEM_LABELS,
                })

            if path == "/api/branding":
                return self._send_json(env_manager.load_branding())

            if path == "/api/env/status":
                check_net = (qs.get("net") or ["1"])[0] != "0"
                return self._send_json(env_manager.get_env_status(check_net=check_net))

            if path == "/api/logs":
                after = int((qs.get("after") or ["0"])[0])
                return self._send_json(LOG_BUS.since(after))

            if path == "/api/reports":
                files = []
                if os.path.isdir(LOGS_DIR):
                    for fn in sorted(os.listdir(LOGS_DIR), reverse=True):
                        fp = os.path.join(LOGS_DIR, fn)
                        if os.path.isfile(fp):
                            st = os.stat(fp)
                            files.append({"name": fn, "size": st.st_size, "mtime": st.st_mtime})
                return self._send_json({"files": files[:100]})

            if path == "/api/profiles":
                profs = profiles.list_profiles()
                series_list = profiles.list_profile_series(profs)
                return self._send_json({"profiles": profs, "series_list": series_list})

            if path == "/api/profiles/template":
                tpl_bytes = profiles.get_json_template_text().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="jetson_model_template.json"')
                self.send_header("Content-Length", str(len(tpl_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(tpl_bytes)
                return

            if path.startswith("/api/profiles/"):
                pid = path[len("/api/profiles/"):]
                return self._send_json(profiles.load_profile(pid))

            if path == "/api/runner/status":
                return self._send_json(RUNNER.get_status())

            if path == "/api/runner/streams":
                raw_items = (qs.get("items") or [""])[0]
                ch_list = [x.strip() for x in raw_items.split(",") if x.strip()]
                limit = max(10, min(200, int((qs.get("limit") or ["60"])[0])))
                st = RUNNER.get_status()
                if not ch_list:
                    ch_list = st.get("selected_items") or list(ITEM_LABELS.keys())
                return self._send_json({
                    "status": st,
                    "streams": LOG_BUS.get_channel_logs(ch_list, limit=limit),
                })

            if path == "/api/sysinfo":
                return self._send_json(sysinfo.get_system_version_info())

            if path == "/api/devices":
                pid = (qs.get("profile") or [""])[0]
                prof = profiles.load_profile(pid) if pid else None
                return self._send_json(sysinfo.get_loaded_devices(prof))

            if path == "/api/gpio/catalog":
                return self._send_json(gpio_test.get_gpio_catalog())

            if path == "/api/serial/ports":
                return self._send_json({"ports": serial_test.scan_serial_ports()})

            if path == "/api/spi/scan":
                return self._send_json({"devices": spi_test.scan_spi_devices()})

            if path == "/api/i2c/scan":
                return self._send_json({"buses": i2c_test.scan_all_i2c_buses()})

            if path == "/api/can/interfaces":
                return self._send_json({"interfaces": can_test.list_can_interfaces()})

            if path == "/api/stress/status":
                return self._send_json(stress_test.list_stress_status())

            if path == "/api/files/browse":
                d = (qs.get("dir") or [""])[0]
                return self._send_json(stress_test.browse_files(d))

            if path == "/api/usb/snapshot":
                return self._send_json(usb_monitor.get_usb_snapshot())

            if path == "/api/audio/info":
                return self._send_json(audio_test.get_audio_info())

            if path == "/api/network/eth":
                return self._send_json({
                    "interfaces": network_test.list_ethernet_interfaces(),
                    "iperf_servers": network_test.list_iperf_servers(),
                })

            if path == "/api/network/wifi":
                return self._send_json(network_test.get_wifi_status())

            if path == "/api/network/wifi/scan":
                return self._send_json({"networks": network_test.scan_wifi_networks()})

            # 硬件诊断：类 jtop 监控 / 智能 dmesg / PCIe & USB 链路驱动拓扑
            if path == "/api/diag/jtop":
                return self._send_json(diag_monitor.get_jtop_metrics())

            if path == "/api/diag/dmesg":
                after = int((qs.get("after") or ["0"])[0])
                cat = (qs.get("category") or ["all"])[0]
                sev = (qs.get("severity") or ["all"])[0]
                only_imp = (qs.get("important") or ["1"])[0] != "0"
                kw = (qs.get("q") or [""])[0]
                return self._send_json(diag_monitor.DMESG_MONITOR.query(
                    after_seq=after, category=cat, only_important=only_imp, severity=sev, keyword=kw
                ))

            if path == "/api/diag/topology":
                return self._send_json(diag_monitor.get_full_topology())

            if path == "/api/blackbox/status":
                tail_n = int((qs.get("tail") or ["20"])[0])
                return self._send_json(blackbox.BLACKBOX.get_status(tail_n=max(5, min(200, tail_n))))

            return self._send_json({"error": f"Unknown GET endpoint: {path}"}, status=404)
        except FileNotFoundError as e:
            return self._send_json({"ok": False, "error": str(e)}, status=404)
        except Exception as e:
            traceback.print_exc()
            return self._send_json({"ok": False, "error": str(e)}, status=500)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json()

            if path == "/api/logs/clear":
                LOG_BUS.clear()
                return self._send_json({"ok": True})

            if path == "/api/logs/clear_channel":
                LOG_BUS.clear_channel(body.get("channel", ""))
                return self._send_json({"ok": True})

            if path == "/api/profiles/save":
                pid = body.get("id") or body.get("model") or "Custom"
                data = body.get("profile") or body
                saved = profiles.save_profile(pid, data)
                LOG_BUS.log("profile", f"已保存机型配置: {saved.get('model')} ({saved.get('_id')}.json)", "PASS")
                return self._send_json({"ok": True, "profile": saved})

            if path == "/api/profiles/derive":
                res = profiles.derive_profile(
                    base_id=body.get("base_id", ""),
                    new_model=body.get("model", ""),
                    new_product=body.get("product", ""),
                    new_hw_rev=body.get("hw_rev", ""),
                    new_series=body.get("series", ""),
                    new_description=body.get("description", ""),
                    overwrite=bool(body.get("overwrite", False)),
                )
                p = res["profile"]
                LOG_BUS.log("profile", f"已基于 [{body.get('base_id', '')}] 复制生成新配置 [{p.get('model')}] ({p.get('_id')}.json)", "PASS")
                return self._send_json(res)

            if path == "/api/profiles/diff":
                return self._send_json(profiles.diff_profiles(body.get("id_a", ""), body.get("id_b", "")))

            if path == "/api/profiles/delete":
                pid = body.get("id", "")
                ok = profiles.delete_profile(pid)
                return self._send_json({"ok": ok})

            if path == "/api/profiles/import":
                res = profiles.import_profile_content(body.get("content", ""), body.get("filename", "imported.json"))
                s = res["summary"]
                LOG_BUS.log(
                    "profile",
                    f"已导入型号 [{s['model']}]: GPIO={s['gpio_count']}组({s['gpio_mode']}), RS485={s['rs485_count']}组, RS232={s['rs232_count']}组, SPI={'开' if s['spi_enabled'] else '关'}, CAN={s['can_count']}组",
                    "PASS",
                )
                return self._send_json(res)

            if path == "/api/branding/save":
                saved = env_manager.save_branding(body)
                LOG_BUS.log("branding", f"已更新品牌显示配置: {saved.get('app_title')}", "PASS")
                return self._send_json({"ok": True, "branding": saved})

            if path == "/api/branding/logo":
                return self._send_json(env_manager.save_custom_logo(body.get("data_url", ""), body.get("filename", "logo.png")))

            # Runner 全局/单项执行（支持 parallel 并行老化）
            if path == "/api/runner/start":
                items = body.get("items") or []
                prof = body.get("profile") or {}
                loop = bool(body.get("loop", False))
                max_rounds = int(body.get("max_rounds", 1))
                interval_s = float(body.get("interval_s", 2.0))
                parallel = body.get("parallel")
                return self._send_json(RUNNER.start_run(
                    items, prof, loop=loop, max_rounds=max_rounds, interval_s=interval_s, parallel=parallel
                ))

            if path == "/api/runner/stop":
                RUNNER.stop()
                return self._send_json({"ok": True})

            # GPIO 单点调试 / 跑马灯（透传 chip/line 支持 libgpiod）
            if path == "/api/gpio/set":
                return self._send_json(gpio_test.set_gpio_level(
                    body.get("mode", "name"),
                    body.get("pin_name", ""),
                    body.get("pin_num"),
                    int(body.get("level", 0)),
                    chip=body.get("chip"),
                    line=body.get("line"),
                ))

            if path == "/api/gpio/get":
                return self._send_json(gpio_test.get_gpio_level(
                    body.get("mode", "name"),
                    body.get("pin_name", ""),
                    body.get("pin_num"),
                    chip=body.get("chip"),
                    line=body.get("line"),
                ))

            if path == "/api/gpio/marquee":
                return self._send_json(gpio_test.run_gpio_marquee_test(body))

            # 串口 / RS485 / RS232 / CuteCom
            if path == "/api/serial/mode_level":
                return self._send_json(serial_test.set_port_mode_level(body))

            if path == "/api/serial/test_rs485":
                return self._send_json(serial_test.run_rs485_test(body))

            if path == "/api/serial/test_rs232":
                return self._send_json(serial_test.run_rs232_test(body))

            if path == "/api/serial/cutecom":
                return self._send_json(serial_test.cutecom_transceive(body))

            # SPI
            if path == "/api/spi/test":
                return self._send_json(spi_test.run_spi_test(body))

            if path == "/api/spi/raw":
                return self._send_json(spi_test.spi_raw_xfer(body))

            # I2C
            if path == "/api/i2c/test":
                return self._send_json(i2c_test.run_i2c_test(body))

            if path == "/api/i2c/oled":
                bus = int(body.get("bus", 1))
                addr = int(str(body.get("addr", "0x3C")), 16)
                ok, msg = i2c_test.light_up_oled(bus, addr, text=body.get("text", "OLED OK"), hold_s=float(body.get("hold_s", 1.5)))
                return self._send_json({"ok": ok, "detail": msg})

            # CAN
            if path == "/api/can/test":
                return self._send_json(can_test.run_can_test(body))

            # 压力测试 & 相机
            if path == "/api/stress/cpu/start":
                return self._send_json(stress_test.start_cpu_stress(
                    duration_s=int(body.get("duration_s", 0)),
                    workers=int(body.get("workers", 0)),
                ))

            if path == "/api/stress/gpu/start":
                return self._send_json(stress_test.start_gpu_stress(
                    binary_id=body.get("binary_id", ""),
                    loop=bool(body.get("loop", True)),
                    duration_s=int(body.get("duration_s", 0)),
                    extra_args=body.get("extra_args", ""),
                ))

            if path == "/api/stress/dual/start":
                return self._send_json(stress_test.start_dual_stress(
                    cpu_workers=int(body.get("workers", 0)),
                    duration_s=int(body.get("duration_s", 0)),
                    gpu_binary=body.get("binary_id", ""),
                    gpu_loop=bool(body.get("loop", True)),
                ))

            if path == "/api/stress/stop":
                return self._send_json(stress_test.stop_stress_task(body.get("tag", "all")))

            if path == "/api/stress/d435":
                return self._send_json(stress_test.launch_d435_viewer(
                    cmd_str=body.get("cmd", "realsense-viewer"),
                    mode=body.get("mode", "auto"),
                    enable_ir=bool(body.get("enable_ir", False)),
                    priority=body.get("priority", "resolution"),
                    fullscreen=body.get("fullscreen", True) is not False,
                ))

            if path == "/api/stress/script":
                return self._send_json(stress_test.run_script_file(
                    tag=body.get("tag", "custom_script"),
                    script_path=body.get("path", ""),
                    in_terminal=bool(body.get("in_terminal", False)),
                ))

            # USB
            if path == "/api/usb/clear_history":
                usb_monitor.clear_usb_history()
                return self._send_json({"ok": True})

            if path == "/api/usb/test":
                return self._send_json(usb_monitor.run_usb_test(body))

            # 音频
            if path == "/api/audio/play":
                return self._send_json(audio_test.start_audio_playback(body))

            if path == "/api/audio/stop":
                return self._send_json(audio_test.stop_audio_playback())

            if path == "/api/audio/volume":
                return self._send_json(audio_test.set_audio_volume(
                    int(body.get("volume", 80)),
                    sink=body.get("sink", ""),
                    mute=body.get("mute"),
                ))

            # 网络 & WiFi & iperf3
            if path == "/api/network/ping":
                return self._send_json(network_test.ping_interface(
                    body.get("iface", ""), body.get("target", "223.5.5.5"), int(body.get("count", 5))
                ))

            if path == "/api/network/eth/test":
                return self._send_json(network_test.run_ethernet_check(body.get("config", body), body.get("ifaces")))

            if path == "/api/network/iperf/server/start":
                return self._send_json(network_test.start_iperf_server(
                    port=int(body.get("port", 5201)),
                    bind_ip=body.get("bind_ip", ""),
                ))

            if path == "/api/network/iperf/server/stop":
                return self._send_json(network_test.stop_iperf_server(body.get("id", "all")))

            if path == "/api/network/iperf/client":
                return self._send_json(network_test.run_iperf_batch(body.get("tasks", [])))

            if path == "/api/network/wifi/connect":
                return self._send_json(network_test.connect_wifi(
                    body.get("ssid", ""), body.get("password", ""), body.get("iface", "")
                ))

            if path == "/api/network/wifi/test":
                return self._send_json(network_test.run_wifi_test(body.get("config", body), do_iperf=bool(body.get("do_iperf", False))))

            # 环境管理：离线安装 / 采集离线包 / 在线更新环境 / 软件 Update / 重启
            if path == "/api/env/install_offline":
                return self._send_json(env_manager.start_offline_install(body.get("bundle", "")))

            if path == "/api/env/collect_offline":
                return self._send_json(env_manager.start_collect_offline_packages(body.get("packages")))

            if path == "/api/env/update_online":
                return self._send_json(env_manager.start_online_env_update())

            if path == "/api/update/config":
                return self._send_json({"ok": True, "config": env_manager.save_update_config(body)})

            if path == "/api/update/check":
                return self._send_json(env_manager.check_app_update(body if body else None))

            if path == "/api/update/apply":
                return self._send_json(env_manager.apply_app_update(body))

            if path == "/api/update/restart":
                return self._send_json(env_manager.schedule_server_restart())

            if path == "/api/diag/dmesg/clear":
                diag_monitor.DMESG_MONITOR.clear_buffer()
                return self._send_json({"ok": True})

            if path == "/api/blackbox/collect":
                rep = blackbox.BLACKBOX.manual_collect()
                return self._send_json({"ok": True, "report": rep})

            if path == "/api/blackbox/dismiss":
                blackbox.BLACKBOX.dismiss_alert()
                return self._send_json({"ok": True})

            if path == "/api/blackbox/enable_journal":
                return self._send_json(blackbox.enable_persistent_journal())

            return self._send_json({"error": f"Unknown POST endpoint: {path}"}, status=404)
        except Exception as e:
            traceback.print_exc()
            return self._send_json({"ok": False, "error": str(e)}, status=500)


def main():
    parser = argparse.ArgumentParser(description="Jetson 多型号产测上位机服务")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址 (默认 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8686, help="监听端口 (默认 8686)")
    args = parser.parse_args()

    # 预生成内置测试音频 + 首次 .deb 部署自动后台静默安装匹配离线依赖
    try:
        audio_test.ensure_builtin_test_wav()
    except Exception:
        pass
    try:
        env_manager.auto_bootstrap_offline_if_needed()
    except Exception:
        pass
    try:
        blackbox.BLACKBOX.start()
    except Exception:
        pass

    server = ThreadingHTTPServer((args.host, args.port), TesterRequestHandler)
    LOG_BUS.log("system", f"Jetson 产测上位机已启动: http://{args.host}:{args.port} (root={os.geteuid() == 0 if hasattr(os, 'geteuid') else False})", "PASS")
    print(f"=======================================================")
    print(f"  Jetson 多型号产测上位机已启动")
    print(f"  本机访问: http://127.0.0.1:{args.port}")
    print(f"  局域网访问: http://<Jetson-IP>:{args.port}")
    print(f"=======================================================", flush=True)

    def _cleanup_resources():
        try:
            blackbox.BLACKBOX.mark_clean_shutdown()
        except Exception:
            pass
        RUNNER.stop()
        stress_test.stop_stress_task("all")
        audio_test.stop_audio_playback()
        network_test.stop_iperf_server("all")

    def _graceful_restart_hook():
        _cleanup_resources()
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass

    env_manager.register_restart_callback(_graceful_restart_hook)

    def _handle_sig(_signum, _frame):
        _cleanup_resources()
        sys.exit(0)

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _handle_sig(signal.SIGINT, None)


if __name__ == "__main__":
    main()
