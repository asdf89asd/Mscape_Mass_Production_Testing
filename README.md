# Jetson 多型号自动化量产测试上位机（Jetson Factory Tester）

一套面向 **NVIDIA Jetson 全系列（Orin Nano/NX/AGX、Xavier、AGX Thor 等）** 的多型号上位机量产与老化测试平台。  
采用 **零外部 GUI 依赖的纯 Python 后端 + 工业风 Web 上位机界面**，同时支持：
- 直接在 **Jetson 图形桌面** 双击启动使用；
- 在 **Windows / 其他电脑浏览器** 中通过局域网 `http://<Jetson-IP>:8686` 实时同步查看与操作。

---

## 一、目录结构

```text
jetson_factory_tester/
├── server.py               # 上位机后端主服务（纯 Python 标准库，端口默认 8686）
├── start_tester.sh         # 一键启动脚本（自动 sudo 提权 + 桌面弹窗）
├── install.sh              # 环境检查/离线安装 + 创建 Jetson 桌面快捷方式
├── build_release.sh        # 一键构建离线分发 .tar.gz 包与 .deb 安装包
├── win_iperf3_helper.py    # Windows/Linux 对端 iperf3 多端口联动辅助工具
├── app/
│   ├── utils.py            # 命令执行、桌面会话探测、实时日志总线
│   ├── profiles.py         # 多型号 JSON 配置读写与管理
│   ├── runner.py           # 四大测试执行模式引擎 + 报告落盘
│   └── modules/            # 12 大硬件测试模块
│       ├── sysinfo.py      # (7) 版本信息 + (8) 已加载主要设备
│       ├── gpio_test.py    # (1) GPIO 跑马灯（形式1引脚名 / 形式2内核号）
│       ├── serial_test.py  # (2) 串口扫描 + RS485/RS232 + 高低电平 + CuteCom
│       ├── spi_test.py     # (3) SPI 扫描 + BME280 真实读数（含原生 ioctl 兜底）
│       ├── i2c_test.py     # (4) I2C 全总线扫描 + 0x3C OLED 点亮 + 0x6B GMSL
│       ├── can_test.py     # (5) CAN/CANFD 分组与多波特率测试（原生 SocketCAN）
│       ├── stress_test.py  # (6) CPU全核压测 / 自定义脚本 / D435 / GMSL
│       ├── usb_monitor.py  # (9) USB 实时热插拔监控与速率显示
│       ├── audio_test.py   # (10) 声卡/扬声器播放、进程显示、音量调节
│       └── network_test.py # (11) ETH Link/速率/Ping/iperf3 + (12) WiFi 连通与打流
├── web/                    # 上位机前端界面（index.html / styles.css / app.js，支持自适应字号与三档密度切换）
├── profiles/               # 多型号 JSON 配置文件（统一唯一配置格式，内置 N1100-A1.2/N100-A2/N201-A3/N202-A1.2/N203-A3/N60-A1/AGX-Thor）
├── templates/              # 标准唯一型号配置模板（model_template.json，支持一键下载导入）
├── assets/
│   ├── test_tone.wav       # 自动生成的内置标准测试音源
│   └── stress_bins/        # 内置 GPU 压测程序（matrixMulCUBLAS-thor / matrixMulCUBLAS）
├── tests/                  # 跨 Python / Ubuntu / Jetson 兼容性自动化测试套件 (test_compat.py)
└── logs/                   # 自动保存的产测日志与 JSON 测试报告
```

---

## 二、离线优先部署与启动（无网环境 GUI 直接安装）

本工具专为**产线离线场景**设计，整套文件夹（含 `offline_packages/` 离线依赖包）拷贝进全新的 Jetson 系统后，无需联网即可直接完成安装与全部硬件测试。

### 方式 A：GUI 图形界面双击安装（推荐产线人员）
1. 将整个 `jetson_factory_tester` 文件夹拷入 Jetson（如桌面或 `/home/mscape/`）。
2. 在图形界面打开文件夹，直接双击 **`双击安装并启动上位机.desktop`**（首次右键选择「允许运行 / Allow Launching」），弹窗输入一次密码即可：
   - 自动识别当前系统（如 `ubuntu22.04_arm64` / `ubuntu24.04_arm64`）并纯离线安装 `offline_packages/` 中的 `.deb` 测试依赖；
   - 自动创建桌面快捷方式 **「Jetson 产测上位机」**；
   - 自动启动后台服务并弹出上位机测试界面。
3. 也可以先直接启动上位机，在左侧进入 **「🧰 离线环境与更新」**，点击 **「⚡ 一键离线安装测试环境」**，实时查看 12 项依赖体检和安装进度。

### 方式 B：终端命令行安装与启动
```bash
cd /home/mscape/jetson_factory_tester
sudo bash install.sh             # 纯离线安装（自动匹配 offline_packages/<系统版本>/*.deb）
sudo bash start_tester.sh        # 启动上位机并自动在 Jetson 桌面打开界面
```
- **后台静默启动（仅通过 Windows 浏览器访问）**：
  ```bash
  sudo bash start_tester.sh --daemon
  ```
- **浏览器访问地址**：
  - Jetson 本机：`http://127.0.0.1:8686`
  - Windows / 局域网：`http://<Jetson-IP>:8686`（例如 `http://10.10.3.254:8686`）

---

## 三、联网更新（Update）与离线包制作

当 Jetson 接入外网后，进入上位机左侧 **「🧰 离线环境与更新」** 即可看到顶部状态变为 **「已联网 (可更新)」**，支持：

1. **联网更新系统测试依赖**：点击 **「⬆ 联网更新系统测试依赖 (apt)」** 自动执行 `apt-get update` 并补齐/更新最新工具包。
2. **联网获取上位机软件 Update**：
   - **HTTP 清单模式**：填写内网/公网 `version.json` 地址（格式：`{"version":"1.1.0","download_url":"http://.../jetson-factory-tester_1.1.0_offline.tar.gz","changelog":"更新说明"}`），点 **「🔍 联网检查上位机更新」 → 「🚀 立即拉取更新」**。
   - **Git 模式**：切换更新方式为 `Git 仓库` 即可一键 `git fetch / pull`。
   - **纯离线包升级**：无网时直接点击 **「📂 浏览」** 选择新版本 `.tar.gz`，点 **「📦 离线包升级上位机」**。
   - 所有升级均**自动备份旧版本至 `backups/`**，并**完整保留 `profiles/` 下的自定义机型配置和 `logs/` 历史报告**，升级后点 **「♻ 重启上位机服务」** 即可平滑生效。
3. **为新版本 Ubuntu/JetPack 制作离线依赖包**：在一台联网的目标系统 Jetson 上打开 **「🧰 离线环境与更新」**，点击 **「📥 在当前联网机采集制作离线包」**，程序会自动下载全部 `.deb` 到 `offline_packages/ubuntu<版本>_arm64/`，随后再打包即可离线分发给同系统所有板卡。

---

## 四、Windows 端一键构建单文件离线 `.deb`（推荐研发管理）

研发/测试工程师无需上 Linux、无需 WSL 或 Docker，直接在 **Windows** 上修改完代码或新增 `profiles/<新型号>.json` 后：

1. 直接双击 **`一键在Windows构建DEB.bat`**（或在终端执行 `python build_deb_on_windows.py`）；
2. 约 1 秒后即在 `dist/` 目录生成**单个完整离线包**：
   - `dist/jetson-factory-tester_<版本>_offline_all.deb`（约 4~5 MB，已包含程序本体 + 全部车型配置 + Ubuntu 22.04/24.04 离线依赖 + 开机自启服务 + 桌面免密码图标）。
3. **产线工人端极简操作（仅需拷这 1 个 `.deb`）**：
   - 拷进 Jetson 后双击该 `.deb` 点击安装（或执行一条 `sudo dpkg -i jetson-factory-tester_*.deb`）；
   - 安装完毕后自动启动 `systemd` 后台服务（开机自启）、自动在后台静默装完离线依赖，并在桌面生成 **「Jetson 产测上位机」** 图标；
   - **工人以后双击桌面图标即可直接测试，零命令行、免输 sudo 密码**。

> 如需在 Linux/Jetson 上构建 `.tar.gz` 压缩包，也可执行 `bash build_release.sh 1.0.0`。

---

## 四、如何快速添加新型号配置

以后每增加一款新主板型号，**无需修改任何一行代码**，两种方式任选：

1. **界面可视化新建（推荐）**：
   - 在顶部下拉框选择一个最相近的已有型号（如 `N201-A3`）；
   - 在各个模块页面修改 GPIO 组数/引脚、串口设备、CAN 组数、USB 期望数等参数；
   - 点击顶部 **「➕ 另存新机型」**，输入新机型名（如 `N300-A1`）即可自动生成 `profiles/N300-A1.json`。
2. **直接复制编辑 JSON 文件**：
   - 在 `profiles/` 目录复制一份已有 `.json` 文件，重命名为 `<新型号>.json`，修改其中的引脚与接口配置，刷新页面即可在下拉框中选中。

---

## 五、12 项标准测试模块操作说明

### 四种全局执行模式（顶部 & 产测总览页）
- **单次单项测试**：在「测试总览」或具体模块页点击 **▶ 单次**。
- **持续单项测试**：点击 **🔁 持续**（可设轮次 `0=无限` 与间隔秒数），随时可点 **⏹ 停止测试**。
- **全功能一次通过测试**：在「测试总览」勾选需要测试的项目，点击顶部 **▶ 全功能一次测试**。
- **全功能持续老化测试**：点击顶部 **🔁 全功能持续老化**，持续累计每项的 `通过 / 失败` 次数并自动保存报告到 `logs/`。

### 各模块要点
1. **(1) GPIO 跑马灯**：
   - 顶部提供 **形式1（物理引脚名，默认，如 `PQ.04`）** 与 **形式2（内核全局编号，如 `677`/`300`）** 一键切换按钮。
   - 形式1 会自动读取 `/sys/kernel/debug/gpio` 解析出对应内核编号并兼容 `/sys/class/gpio/<引脚名>` 与 `/sys/class/gpio/gpio<编号>` 两种节点路径。
   - 点击 **➕ 添加一组 / ➖ 减少一组** 可在 1~8 组之间增减；支持单组手动拉高/拉低及跑马灯指示灯动画。
2. **(2) COM 口（RS485 / RS232）**：
   - 点击 **🔄 扫描串口** 自动列出板载 UART（`ttyTHS*`/`ttyAMA*`）与 USB 串口（附带 `by-id` 说明方便识别 5G 模块口）。
   - 默认 **RS485=低电平(0)**、**RS232=高电平(1)**，可在顶部修改或对单组点击 **设低(0)/设高(1)** 切换。
   - RS485 支持双口差分互发（如 `COM1 ↔ COM3`），RS232 支持单口 RX-TX 自回环，均可自由增删组数；底部内置 **类 CuteCom 手动串口收发器**（ASCII/HEX）。
3. **(3) SPI**：自动扫描 `/dev/spidev*`，读取 BME280 真实温湿度气压与 ChipID，底部提供通用 SPI 原始 HEX 收发调试。
4. **(4) I2C**：自动扫描全部 `/dev/i2c-*` 总线并高亮 `0x3C`（OLED）与 `0x6B(UU)`（GMSL），一键点亮 OLED 屏幕。
5. **(5) CAN / CANFD**：默认测试 `can0 ↔ can1`，最多可添加 **3 组**；可勾选或新增任意 **经典 CAN** 及 **CANFD 仲裁段/数据段** 波特率组合（如 `500K`、`1M`、`500K/2M`、`1M/5M`）一键连测。
6. **(6) 压力测试 + 实时监控 (jtop 融合页) / D435 / GMSL**：
   - 顶部集成 **CPU / GPU / RAM / 总功耗** 四大实时监控 KPI 与负载进度条，中部整合 **CPU+GPU 双烤 / 内置 GPU 压测 / CPU 全核压测 / 自定义脚本 / D435 / GMSL** 控制栏，底部左右分栏展示 **每核实时频率利用率**、**INA3221/hwmon 电压电流功率轨**、**风扇与温度胶囊（自动过滤 Orin/Xavier PMIC-Die 100°C 门限误报）**；
   - 已内置两套 ARM64 GPU 压测程序：`matrixMulCUBLAS-thor`（AGX Thor 推荐）与 `matrixMulCUBLAS`（Orin/Xavier 通用），界面自动根据当前 Jetson 硬件平台高亮推荐，无需外部路径即可直接下拉选择运行。

---

## 六、全平台环境兼容性矩阵（参照《系统问题排查》实践加固）

| 维度 | 兼容范围 | 关键加固机制 |
| :--- | :--- | :--- |
| **Jetson 硬件代际** | Nano (Tegra210) / TX2 (Tegra186) / Xavier (Tegra194) / Orin・Orin NX・Orin Nano (Tegra234) / AGX Thor (Tegra264) | 统一 `app/compat.py` 动态解析 device-tree、`tegra_chip_id`、`/etc/nv_tegra_release`、`nv_boot_control.conf (TNSPEC)`；自动过滤 `-256°C/0°C` 及 `PMIC-Die 100°C` 门限误报、过滤 `l4tbr0/usb0/rndis0` 虚拟网口 |
| **Ubuntu / JetPack** | Ubuntu 18.04 / 20.04 / 22.04 / 24.04（JetPack 4 / 5 / 6 / 7） | 离线依赖按 `ubuntu<版本>_<架构>` 自动匹配；跳过 Ubuntu 24.04 未安装 Snap 的 `/usr/bin/firefox` 空壳脚本 |
| **Python 运行时** | Python 3.6 ~ 3.14 | 零 PEP 701 / 海象 `:=` / PEP 585 / `subprocess(text=)` 隐患；内置 `ThreadingHTTPServer` 与 `dataclass` 降级兼容层；`tests/test_compat.py` 全仓静态 AST 回归校验 |
| **Conda / 虚拟环境 & 桌面会话** | Miniconda / Anaconda / ROS / venv / X11 / Wayland / `sudo` | `systemd` 服务与启动器强制隔离 `PYTHONHOME`/`CONDA_PREFIX` 并优先 `/usr/bin/python3`；`sudo` 自动承接原用户 `XAUTHORITY`；Wayland 下自动稳定回退 `GDK_BACKEND=x11` / `QT_QPA_PLATFORM=xcb`；原生客户端支持 GTK3+WebKit2 → PyQt5/PySide6 WebEngine → 真实浏览器三级回退 |
7. **(7)(8) 版本信息 & 已加载主要设备**：自动获取 Jetson 型号、JetPack/L4T、Ubuntu、CPU 核数与频率、CUDA 版本与核心数、GPU 频率与温度，以及以太网卡、WiFi、蓝牙、NVMe/磁盘、5G 模块和 PCIe 驱动列表。
8. **(9) USB 实时监控**：默认每 1.5 秒刷新，新插入的 USB/Type-C 设备立即出现在列表中并标注协商速率（`480M/5000M/10000M`），拔出立即消失并记入热插拔事件历史。
9. **(10) 扬声器 / 音频**：列出全部 ALSA 声卡与 PipeWire/PulseAudio Sink，支持内置标准测试音或自选音频文件播放，实时显示当前调用的声卡/Sink 与播放程序 PID，支持滑动条实时调节音量与静音。
10. **(11) ETH 网口 & iperf3 双端打流**：
    - 自动识别所有有线口（包括 `mgbe*`/`eth*`/`enp*`），展示 Link 状态与协商速率；
    - 支持单网口 Ping、单网口 iperf3 打流，以及勾选多个网口 **同时并发打流压测**；
    - 支持在 Jetson 一键启动/停止 `iperf3` 服务端；
    - **Windows 端配合**：在 Windows 上运行 `python win_iperf3_helper.py server --base-port 5201 --count 4` 即可同时监听 4 个端口承接 Jetson 4 口并发打流。
11. **(12) WiFi 测试**：支持热点扫描、SSID/密码一键连接、Ping 连通性测试及 WiFi iperf3 上传/下载打流测试。
