#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""前端按钮、事件绑定、DOM ID 与后端 HTTP 路由全量回归测试。"""

import json
import os
import re
import socket
import threading
import unittest
import urllib.error
import urllib.request

import server as tester_server
from app import profiles as tester_profiles
from app.compat import ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML_PATH = os.path.join(BASE_DIR, "web", "index.html")
JS_PATH = os.path.join(BASE_DIR, "web", "app.js")
SERVER_PATH = os.path.join(BASE_DIR, "server.py")


class TestUiButtonsAndBindings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(HTML_PATH, "r", encoding="utf-8") as f:
            cls.html = f.read()
        with open(JS_PATH, "r", encoding="utf-8") as f:
            cls.js = f.read()
        with open(SERVER_PATH, "r", encoding="utf-8") as f:
            cls.srv = f.read()

    def test_tabs_match_sections(self):
        """所有左侧导航 Tab 与内容区 section 一一对应。"""
        nav_tabs = set(re.findall(r'data-tab="([^"]+)"', self.html))
        section_ids = set(re.findall(r'id="tab-([^"]+)"', self.html))
        self.assertGreaterEqual(len(nav_tabs), 17)
        self.assertEqual(nav_tabs, section_ids)

    def test_all_static_buttons_have_handler_or_id(self):
        """所有静态 <button> 均绑定了 onclick 或 id。"""
        buttons = re.findall(r"<button\b[^>]*>.*?</button>", self.html, flags=re.S)
        self.assertGreaterEqual(len(buttons), 130)
        for btn in buttons:
            self.assertTrue(
                ("onclick=" in btn) or ("id=" in btn),
                "存在未绑定交互事件的按钮: " + re.sub(r"\s+", " ", btn)[:100],
            )

    def test_all_inline_handlers_call_defined_functions(self):
        """HTML 与 JS 模板中所有内联事件调用的函数均已在 app.js 中定义。"""
        defined_fns = set(re.findall(r"\b(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", self.js))
        builtin_ok = {
            "document", "window", "event", "this", "console", "alert", "confirm", "prompt",
            "Number", "String", "Boolean", "Array", "JSON", "Math", "Date", "encodeURIComponent",
            "getElementById", "stopPropagation", "click", "splice", "push", "trim",
        }
        missing = []
        for src_name, src in (("index.html", self.html), ("app.js", self.js)):
            for m in re.finditer(r'\b(on(?:click|change|input))="([^"]+)"', src):
                expr = m.group(2)
                for fn in re.findall(r"(?<![.\w$])([A-Za-z_$][\w$]*)\s*\(", expr):
                    if fn in builtin_ok:
                        continue
                    if fn not in defined_fns:
                        missing.append((src_name, fn, expr))
        self.assertEqual(missing, [], "存在未定义的内联事件函数: " + str(missing))

    def test_all_get_element_by_id_exist(self):
        """app.js 引用的所有静态 DOM ID 均存在于 index.html 或动态模板中。"""
        html_ids = set(re.findall(r'\bid="([^"]+)"', self.html))
        dyn_exact = set()
        dyn_prefixes = set()
        for m in re.finditer(r'\bid="([^"]+)"', self.js):
            val = m.group(1)
            if "${" in val:
                dyn_prefixes.add(val.split("${")[0])
            else:
                dyn_exact.add(val)
        all_static = html_ids | dyn_exact
        js_ids = sorted(set(re.findall(r'getElementById\s*\(\s*["\']([^"\']+)["\']\s*\)', self.js)))
        missing = [
            gid for gid in js_ids
            if gid not in all_static and not any(gid.startswith(p) for p in dyn_prefixes)
        ]
        self.assertEqual(missing, [], "缺失 DOM ID: " + str(missing))

    def test_all_frontend_api_calls_match_server_routes(self):
        """app.js 中全部 /api/* 请求路径与 HTTP 方法均与 server.py 路由匹配。"""
        get_block = self.srv.split("def do_GET(self):")[1].split("def do_POST(self):")[0]
        post_block = self.srv.split("def do_POST(self):")[1].split("def main():")[0]
        get_exact = set(re.findall(r'path\s*==\s*"([^"]+)"', get_block))
        get_prefix = set(re.findall(r'path\.startswith\("([^"]+)"\)', get_block))
        post_exact = set(re.findall(r'path\s*==\s*"([^"]+)"', post_block))
        post_prefix = set(re.findall(r'path\.startswith\("([^"]+)"\)', post_block))

        calls = set()
        for m in re.finditer(r'api\(\s*([`"\'])(/api/[^`"\']*)\1(?:\s*,\s*\{([^}]*)\})?', self.js, flags=re.S):
            opts = m.group(3) or ""
            method = "POST" if re.search(r'method\s*:\s*["\']POST["\']', opts) else "GET"
            calls.add((method, m.group(2).split("?")[0]))
        for m in re.finditer(r'api\(\s*"(/api/[^"]+)"\s*\+', self.js):
            calls.add(("GET", m.group(1).split("?")[0]))
        for m in re.finditer(r'`(/api/[^`?]+)\?', self.js):
            calls.add(("GET", m.group(1)))

        bad = []
        for method, url_path in sorted(calls):
            exact = get_exact if method == "GET" else post_exact
            prefix = get_prefix if method == "GET" else post_prefix
            ok = (url_path in exact) or any(url_path.startswith(p) or p.startswith(url_path) for p in prefix)
            if not ok:
                bad.append((method, url_path))
        self.assertEqual(bad, [], "前端 API 调用在 server.py 中未匹配: " + str(bad))

    def test_no_unguarded_current_profile_access(self):
        """检查未选择型号时，所有操作 currentProfile 的函数均已做判空保护。"""
        func_blocks = list(re.finditer(r"(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{", self.js))
        allowed = {"loadProfile", "updateNavBadges"}  # loadProfile 内部在赋值后访问；updateNavBadges 在 if(... && currentProfile) 中访问
        unguarded = []
        for i, m in enumerate(func_blocks):
            fname = m.group(1)
            if fname in allowed:
                continue
            start = m.end()
            end = func_blocks[i + 1].start() if i + 1 < len(func_blocks) else len(self.js)
            body = self.js[start:end]
            if "currentProfile." in body:
                has_guard = bool(
                    re.search(r"if\s*\(\s*!currentProfile\b", body)
                    or re.search(r"if\s*\(\s*currentProfile\b", body)
                    or re.search(r"const\s+hasModel\s*=\s*Boolean\s*\(\s*currentProfile\s*\)", body)
                )
                if not has_guard:
                    unguarded.append(fname)
        self.assertEqual(unguarded, [], "以下函数访问 currentProfile. 前缺少判空保护: " + str(unguarded))


class TestLocalHttpEndpoints(unittest.TestCase):
    """启动本地真实 HTTP 服务端实例，验证所有核心按钮对应接口响应码与数据结构。"""

    @classmethod
    def setUpClass(cls):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        cls.port = sock.getsockname()[1]
        sock.close()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", cls.port), tester_server.TesterRequestHandler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:{}".format(cls.port)
        cls.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _req(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        with self.opener.open(req, timeout=10) as resp:
            raw = resp.read()
            ct = resp.headers.get("Content-Type", "")
            if "json" in ct:
                return resp.status, json.loads(raw.decode("utf-8"))
            return resp.status, raw.decode("utf-8", errors="replace")

    def test_static_and_health_and_profiles_crud(self):
        code, html = self._req("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("Jetson", html)

        code, health = self._req("GET", "/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(health["ok"])
        self.assertIn("version", health)

        code, plist = self._req("GET", "/api/profiles")
        self.assertEqual(code, 200)
        self.assertTrue(len(plist["profiles"]) >= 1)

        # 验证带中文 // 注释的标准 JSON 模板下载接口
        code, tpl_text = self._req("GET", "/api/profiles/template")
        self.assertEqual(code, 200)
        self.assertIsInstance(tpl_text, str)
        self.assertIn("//", tpl_text)
        tpl = tester_profiles.parse_jsonc(tpl_text)
        self.assertIsInstance(tpl, dict)
        self.assertIn("gpio", tpl)
        self.assertIn("usb", tpl)

        # 带 // 注释及尾逗号的 JSON 导入 -> 保存 -> 读取 -> 删除 闭环测试
        json_sample = """
        {
          // 允许保留中文注释直接导入
          "model": "_UNITTEST_MODEL",
          "description": "自动校验",
          "gpio": {
            "mode": "name",
            "groups": [
              {"id": 0, "enabled": true, "do_name": "PQ.04", "do_num": 677, "di_name": "PB.07", "di_num": 555},
            ],
          },
        }
        """
        code, imp = self._req("POST", "/api/profiles/import", {"content": json_sample, "filename": "_UNITTEST_MODEL.json"})
        self.assertEqual(code, 200)
        self.assertTrue(imp["ok"])
        self.assertEqual(imp["summary"]["gpio_count"], 1)

        code, loaded = self._req("GET", "/api/profiles/_UNITTEST_MODEL")
        self.assertEqual(code, 200)
        self.assertEqual(loaded["model"], "_UNITTEST_MODEL")

        code, saved = self._req("POST", "/api/profiles/save", {"id": "_UNITTEST_MODEL", "profile": loaded})
        self.assertEqual(code, 200)
        self.assertTrue(saved["ok"])

        code, deleted = self._req("POST", "/api/profiles/delete", {"id": "_UNITTEST_MODEL"})
        self.assertEqual(code, 200)
        self.assertTrue(deleted["ok"])

    def test_profile_derive_and_diff_lifecycle(self):
        """验证纯主型号归类管理：导入 N210-A1.0 -> 复制生成 N210-A1D2-7.2.1 -> 修改引脚 -> 差异对比 -> 清理删除。"""
        base_id = "_UTN210-A1.0"
        rev2_id = "_UTN210-A1D2-7.2.1"
        try:
            sample = json.dumps({
                "model": base_id,
                "series": "N系列",
                "product": "_UTN210",
                "description": "自动化测试基准版本",
                "gpio": {
                    "mode": "name",
                    "groups": [
                        {"id": 0, "enabled": True, "do_name": "PQ.04", "do_num": 452, "di_name": "PA.01", "di_num": 349},
                    ],
                },
            }, ensure_ascii=False)
            code, imp = self._req("POST", "/api/profiles/import", {"content": sample, "filename": base_id + ".json"})
            self.assertEqual(code, 200)
            self.assertTrue(imp["ok"])

            # 基于 A1.0 复制生成 _UTN210-A1D2-7.2.1（验证不会错把 _UTN210-A1D2 当分类）
            code, drv = self._req("POST", "/api/profiles/derive", {
                "base_id": base_id,
                "model": rev2_id,
                "series": "N系列",
                "description": "A1D2-7.2.1 改了第0组DO引脚",
            })
            self.assertEqual(code, 200)
            self.assertTrue(drv["ok"])
            self.assertEqual(drv["profile"]["_id"], rev2_id)
            self.assertEqual(drv["profile"]["product"], "_UTN210")

            # 修改 A1D2-7.2.1 的 GPIO 引脚并保存
            prof_b = drv["profile"]
            prof_b["gpio"]["groups"][0]["do_name"] = "PQ.05"
            code, saved = self._req("POST", "/api/profiles/save", {"id": rev2_id, "profile": prof_b})
            self.assertEqual(code, 200)
            self.assertTrue(saved["ok"])

            # 对比两版本差异
            code, diff = self._req("POST", "/api/profiles/diff", {"id_a": base_id, "id_b": rev2_id})
            self.assertEqual(code, 200)
            self.assertTrue(diff["ok"])
            self.assertFalse(diff["identical"])
            self.assertEqual(diff["diff_count"], 1)
            self.assertEqual(diff["diffs"][0]["module"], "GPIO")
            self.assertIn("CAN", diff["same_modules"])

            # 验证列表归类均在纯主型号 _UTN210 下且不含 hw_rev
            code, plist = self._req("GET", "/api/profiles")
            self.assertEqual(code, 200)
            self.assertIn("N系列", plist.get("series_list", []))
            found = {p["id"]: p for p in plist["profiles"]}
            self.assertIn(base_id, found)
            self.assertIn(rev2_id, found)
            self.assertEqual(found[rev2_id]["product"], "_UTN210")
            self.assertNotIn("hw_rev", found[rev2_id])
        finally:
            self._req("POST", "/api/profiles/delete", {"id": base_id})
            self._req("POST", "/api/profiles/delete", {"id": rev2_id})

    def test_readonly_module_endpoints(self):
        for ep in (
            "/api/branding",
            "/api/logs?after=0",
            "/api/reports",
            "/api/runner/status",
            "/api/runner/streams?items=gpio,rs485,spi,i2c,can,audio,ethernet&limit=20",
            "/api/files/browse?dir=",
            "/api/blackbox/status?tail=10",
            "/api/env/status?net=0",
            "/api/audio/info",
        ):
            code, data = self._req("GET", ep)
            self.assertEqual(code, 200, "GET {} 应返回 200".format(ep))
            self.assertIsInstance(data, dict)

    def test_post_control_endpoints(self):
        code, d = self._req("POST", "/api/logs/clear_channel", {"channel": "spi"})
        self.assertEqual(code, 200)
        self.assertTrue(d["ok"])

        code, d = self._req("POST", "/api/runner/stop", {})
        self.assertEqual(code, 200)
        self.assertTrue(d["ok"])

        code, d = self._req("POST", "/api/blackbox/dismiss", {})
        self.assertEqual(code, 200)
        self.assertTrue(d["ok"])


if __name__ == "__main__":
    unittest.main()
