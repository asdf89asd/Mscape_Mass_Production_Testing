#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jetson 产测上位机 - 原生桌面窗口客户端 (GTK3 + WebKit2)。

优势：
- 利用 Ubuntu/Jetson GNOME 桌面自带的 python3-gi + gir1.2-webkit2-4.1/4.0，完全不依赖 Firefox/Chromium/Snap 浏览器
- 呈现独立原生上位机桌面窗口（无浏览器地址栏/标签栏），支持文件上传（导入配置/上传Logo）和文件下载（导出报告/CSV模板）
- 若在无 WebKit2 的精简环境，自动回退到本机真正可用的浏览器（自动跳过 Ubuntu 24.04 未安装 snap 的 /usr/bin/firefox 空壳）
"""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.request

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8686"


def wait_server_ready(url: str, timeout_s: float = 8.0):
    health = url.rstrip("/") + "/api/health"
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(health, timeout=1.5) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.3)
    return False


def launch_gtk_webkit(url: str) -> bool:
    try:
        import gi  # type: ignore

        gi.require_version("Gtk", "3.0")
        loaded_wk = False
        for ver in ("4.1", "4.0"):
            try:
                gi.require_version("WebKit2", ver)
                loaded_wk = True
                break
            except ValueError:
                continue
        if not loaded_wk:
            return False

        from gi.repository import Gtk, WebKit2, Gdk  # type: ignore

        win = Gtk.Window(title="Jetson 多型号自动化产测上位机")
        win.set_default_size(1360, 860)
        win.set_position(Gtk.WindowPosition.CENTER)

        webview = WebKit2.WebView()
        settings = webview.get_settings()
        settings.set_enable_developer_extras(True)
        settings.set_javascript_can_access_clipboard(True)

        # 允许前端 alert / confirm / prompt 弹窗正常工作
        def on_script_dialog(_wv, dialog):
            dtype = dialog.get_dialog_type()
            msg = dialog.get_message()
            if dtype == WebKit2.ScriptDialogType.ALERT:
                md = Gtk.MessageDialog(transient_for=win, flags=0, message_type=Gtk.MessageType.INFO, buttons=Gtk.ButtonsType.OK, text=msg)
                md.run()
                md.destroy()
                return True
            if dtype == WebKit2.ScriptDialogType.CONFIRM:
                md = Gtk.MessageDialog(transient_for=win, flags=0, message_type=Gtk.MessageType.QUESTION, buttons=Gtk.ButtonsType.OK_CANCEL, text=msg)
                resp = md.run()
                md.destroy()
                dialog.confirm_set_confirmed(resp == Gtk.ResponseType.OK)
                return True
            if dtype == WebKit2.ScriptDialogType.PROMPT:
                md = Gtk.Dialog(title="请输入", transient_for=win, flags=0)
                md.add_buttons("取消", Gtk.ResponseType.CANCEL, "确定", Gtk.ResponseType.OK)
                box = md.get_content_area()
                box.set_spacing(8)
                box.set_border_width(12)
                lbl = Gtk.Label(label=msg)
                lbl.set_xalign(0)
                entry = Gtk.Entry()
                entry.set_text(dialog.prompt_get_default_text() or "")
                entry.set_activates_default(True)
                md.set_default_response(Gtk.ResponseType.OK)
                box.add(lbl)
                box.add(entry)
                md.show_all()
                resp = md.run()
                val = entry.get_text()
                md.destroy()
                if resp == Gtk.ResponseType.OK:
                    dialog.prompt_set_text(val)
                return True
            return False

        webview.connect("script-dialog", on_script_dialog)

        # 处理 target="_blank" 新窗口请求（例如历史报告 / 取证 JSON 预览链接）
        def on_create_popup(_wv, nav_action):
            req = nav_action.get_request() if hasattr(nav_action, "get_request") else None
            target_uri = req.get_uri() if req else ""
            pop_win = Gtk.Window(title="查看报告 / 日志")
            pop_win.set_default_size(980, 720)
            pop_win.set_transient_for(win)
            pop_win.set_position(Gtk.WindowPosition.CENTER_ON_PARENT)
            pop_wv = WebKit2.WebView.new_with_related_view(webview)
            pop_win.add(pop_wv)
            if target_uri:
                pop_wv.load_uri(target_uri)
            pop_win.show_all()
            return pop_wv

        webview.connect("create", on_create_popup)

        # 支持文件下载（导出 JSON / CSV 模板 / dmesg 日志），保存到 ~/Downloads，允许覆盖并弹窗反馈
        def on_download_started(_ctx, download):
            saved_dest = {"path": ""}

            def on_decide_dest(dl, suggested_name):
                dl_dir = os.path.expanduser("~/Downloads")
                os.makedirs(dl_dir, exist_ok=True)
                safe_name = os.path.basename(suggested_name or "export.dat")
                dest = os.path.join(dl_dir, safe_name)
                saved_dest["path"] = dest
                if hasattr(dl, "set_allow_overwrite"):
                    dl.set_allow_overwrite(True)
                dl.set_destination(Path(dest).as_uri())
                return True

            def on_dl_finished(_dl):
                if saved_dest["path"]:
                    md = Gtk.MessageDialog(
                        transient_for=win, flags=0,
                        message_type=Gtk.MessageType.INFO, buttons=Gtk.ButtonsType.OK,
                        text="文件已导出保存：\n" + saved_dest["path"],
                    )
                    md.run()
                    md.destroy()

            def on_dl_failed(_dl, err):
                md = Gtk.MessageDialog(
                    transient_for=win, flags=0,
                    message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.OK,
                    text="文件导出失败：{}".format(err),
                )
                md.run()
                md.destroy()

            download.connect("decide-destination", on_decide_dest)
            download.connect("finished", on_dl_finished)
            download.connect("failed", on_dl_failed)

        webview.get_context().connect("download-started", on_download_started)

        # 快捷键 F5 刷新 / F11 全屏
        def on_key(_w, ev):
            if ev.keyval == Gdk.KEY_F5:
                webview.reload_bypass_cache()
                return True
            if ev.keyval == Gdk.KEY_F11:
                if win.get_window() and (win.get_window().get_state() & Gdk.WindowState.FULLSCREEN):
                    win.unfullscreen()
                else:
                    win.fullscreen()
                return True
            return False

        win.connect("key-press-event", on_key)
        win.connect("destroy", Gtk.main_quit)

        win.add(webview)
        webview.load_uri(url)
        win.show_all()
        Gtk.main()
        return True
    except Exception as e:
        print(f"[desktop_app] WebKit2 启动失败，尝试回退浏览器: {e}", file=sys.stderr)
        return False


def _is_real_browser(cmd: str) -> bool:
    path = shutil.which(cmd)
    if not path:
        return False
    # 跳过 Ubuntu 24.04 未安装 snap 的 firefox 空壳脚本
    if cmd == "firefox" and path == "/usr/bin/firefox":
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                head = f.read(300)
            if "requires the firefox snap" in head and not os.path.exists("/snap/bin/firefox"):
                return False
        except Exception:
            pass
    return True


def launch_browser_fallback(url: str) -> bool:
    for b, args in [
        ("chromium-browser", ["--app=" + url]),
        ("chromium", ["--app=" + url]),
        ("google-chrome", ["--app=" + url]),
        ("firefox", ["--new-window", url]),
        ("firefox-esr", ["--new-window", url]),
        ("epiphany-browser", [url]),
    ]:
        if _is_real_browser(b):
            subprocess.Popen([b] + args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    return False


def launch_qt_webview(url: str) -> bool:
    """备选原生窗口方案：若系统缺少 WebKit2 但安装了 PyQt5/PySide6 WebEngine，则用 Qt 打开独立窗口。"""
    for mod_name in ("PyQt5", "PySide6", "PyQt6"):
        try:
            if mod_name == "PyQt5":
                from PyQt5.QtCore import QUrl  # type: ignore
                from PyQt5.QtWidgets import QApplication  # type: ignore
                from PyQt5.QtWebEngineWidgets import QWebEngineView  # type: ignore
            elif mod_name == "PySide6":
                from PySide6.QtCore import QUrl  # type: ignore
                from PySide6.QtWidgets import QApplication  # type: ignore
                from PySide6.QtWebEngineWidgets import QWebEngineView  # type: ignore
            else:
                from PyQt6.QtCore import QUrl  # type: ignore
                from PyQt6.QtWidgets import QApplication  # type: ignore
                from PyQt6.QtWebEngineWidgets import QWebEngineView  # type: ignore

            app = QApplication(sys.argv)
            view = QWebEngineView()
            view.setWindowTitle("Jetson 多型号自动化产测上位机")
            view.resize(1360, 860)
            view.load(QUrl(url))
            view.show()
            app.exec_() if hasattr(app, "exec_") else app.exec()
            return True
        except Exception:
            continue
    return False


def main():
    wait_server_ready(URL, timeout_s=6.0)
    if launch_gtk_webkit(URL):
        return 0
    if launch_qt_webview(URL):
        return 0
    if launch_browser_fallback(URL):
        return 0
    if shutil.which("zenity"):
        subprocess.run([
            "zenity", "--info", "--title=Jetson 产测上位机",
            "--text=后台服务已运行！\n请使用浏览器访问：\n{}".format(URL),
        ])
    return 1


if __name__ == "__main__":
    sys.exit(main())
