# Jetson 型号配置文件 (.json) 极简填写说明

## 1. 最快上手（已支持直接写 `//` 中文注释！）
- 推荐直接复制 `templates/model_template.json`（内部每一段都带中文注释，并标出了**新增组复制哪一整行**），改名为 `机型-版本.json`（如 `N210-A1D2-7.2.1.json`）。
- **分类规则**：上位机自动按**纯主型号**归类（例如 `N210-A1.0`、`N210-A1D2-7.2.1`、`N210-A2D1` 都会归在 **`N210`** 下面，不会把带后缀的建成分类）。
- **免删注释**：导入或放进 `profiles/` 目录时，上位机会自动兼容 `// 单行注释`、`/* 块注释 */` 和数组/对象末尾多余逗号。

## 2. 核心字段速查

| 模块 | 关键字段 | 说明 / 示例 |
| :--- | :--- | :--- |
| **身份信息** | `model`, `series`, `product`, `description` | 如 `"N210-A1D2-7.2.1"`, `"N系列"`, `"N210"`（`product` 只写纯主型号） |
| **GPIO** | `mode` / `groups[]` | `"name"`(引脚名) 或 `"number"`(内核号)；复制一整行即增 1 组；Thor 可追加 `do_chip/do_line/di_chip/di_line` |
| **COM 串口** | `rs485_groups[]` / `rs232_groups[]` | `rs485_level` 0/1；Orin 多为 `/dev/ttyTHS*`，Thor 多为 `/dev/ttyAMA*`；复制一整行即增 1 组 |
| **SPI / I2C** | `spi.enabled` / `i2c.oled_buses` | 无 SPI 设 `"enabled": false`；`oled_buses: []` 自动全扫；无 GMSL 设 `"check_gmsl": false` |
| **CAN** | `groups[]` / `profiles[]` | `tx`/`rx` 填实际网口名（`can0`/`can1` 或 `can2`/`can3`）；复制一整行即增 1 组或波特率 |
| **USB 口** | `ports[]`（推荐）或 `expected_usb3_count` / `expected_usb2_count` | **模式A(推荐)**：样机插满口后在上位机 USB 页点「🎯 一键抓取」写入固定物理口 `ports[]`（逐口测 3.0+ 或 2.0 键鼠）；**模式B**：`ports` 留空 `[]` 时按 3.0/2.0 总数校验并自动排除 `ignore_keywords` 内部模块 |
