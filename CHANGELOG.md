# 量产测试上位机 (`jetson-factory-tester`) 变更记录

> 本文件随 `01_量产测试_deb` 独立项目保存，切换至 `01_量产测试_deb` 专属会话或独立 Git 仓库时可直接承接全部改动记录。

## v1.1.14 (2026-12-23)
- **太阳（浅色有光圈）↔ 月亮（暗灰无光圈）小图标主题切换钮**：取消文字按钮，改为 `32×32` 圆形矢量动效图标按钮（浅色显示带柔光圈与光芒的太阳，点击切换暗灰后光圈与光芒收拢消失并旋转为纯净弯月）；同步将暗色主题微调为柔和暗灰工业色阶（`#131720`/`#1d2330`）。
- 产物：`dist/jetson-factory-tester_1.1.14_offline_all.deb`。

## v1.1.13 (2026-12-23)

> 注：本版本属于 MSCAPE 全套上位机统一浅/暗双主题同步升级，后续量产测试业务迭代请在 `01_量产测试_deb` 独立会话/仓库中推进。

### 变更明细
1. **默认浅色主题 + 一键浅/暗切换**
   - `web/index.html`：`<head>` 内置防闪烁主题初始化脚本（默认 `data-theme="light"`，记忆 `localStorage["mscape_theme"]`）；顶部控制栏右侧新增「暗色 / 浅色」切换按钮（SVG 月亮/太阳图标）；移除内联硬编码深色样式并改用语义 CSS 变量。
   - `web/styles.css`：重构完整浅色默认 Token（`#f1f5f9` 画布、`#ffffff` 卡片与清晰 `#94a3b8`/`#cbd5e1` 按钮及表格边框、WCAG AA+ 对比度文本）与 `:root[data-theme="dark"]` 暗色 Token；浅色模式下自动将透明纯白 `mscape_logo.png` 滤镜着色为深海蓝。
   - `web/app.js`：新增 `toggleTheme()` / `applyTheme()` 与顶部型号树下拉、配置对比弹窗、日志预览等动态 DOM 全面变量化适配。
2. **接入 MSCAPE 标准插件清单**
   - `build_deb_on_windows.py`：打包时自动写入 `/etc/mscape-tools.d/jetson-factory-tester.json`（`web_port: 8686`、`service_name: jetson-factory-tester.service`），统一总控台无需硬编码即可自动发现。
   - `VERSION` 升级至 `1.1.13`，产物：`dist/jetson-factory-tester_1.1.13_offline_all.deb`（旧版 `1.1.12` 已清理）。
