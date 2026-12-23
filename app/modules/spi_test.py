#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块 (3) SPI 测试：
- 自动扫描 /dev/spidev* 全部设备
- 兼容 python3-spidev 与纯 Python Linux ioctl (SPI_IOC_MESSAGE) 双栈，离线无 spidev 包也能读出真实值
- 支持 BME280 温湿度气压真实读数与通用 SPI 寄存器/回环读数
"""

import array
import ctypes
try:
    import fcntl
except ImportError:
    fcntl = None  # Windows 单元测试兼容
import glob
import os
import re
import struct
import time
from ..compat import dataclass
from typing import Any, Dict, List, Optional, Tuple

from ..utils import LOG_BUS

# Linux SPI ioctl 常量 (asm-generic/ioctl.h, 64-bit ARM/x86)
_SPI_IOC_WR_MODE = 0x40016B01
_SPI_IOC_WR_BITS_PER_WORD = 0x40016B03
_SPI_IOC_WR_MAX_SPEED_HZ = 0x40046B04
_SPI_IOC_MESSAGE_1 = 0x40206B00


class _SpiIocTransfer(ctypes.Structure):
    _fields_ = [
        ("tx_buf", ctypes.c_uint64),
        ("rx_buf", ctypes.c_uint64),
        ("len", ctypes.c_uint32),
        ("speed_hz", ctypes.c_uint32),
        ("delay_usecs", ctypes.c_uint16),
        ("bits_per_word", ctypes.c_uint8),
        ("cs_change", ctypes.c_uint8),
        ("tx_nbits", ctypes.c_uint8),
        ("rx_nbits", ctypes.c_uint8),
        ("word_delay_usecs", ctypes.c_uint8),
        ("pad", ctypes.c_uint8),
    ]


class _IoctlSpiDev:
    """纯 Python 标准库 Linux spidev 驱动（不依赖 python3-spidev）。"""

    def __init__(self, path: str, speed_hz: int = 2_000_000, mode: int = 0):
        self.path = path
        self.speed_hz = int(speed_hz)
        self.mode = int(mode)
        self.fd = os.open(path, os.O_RDWR)
        fcntl.ioctl(self.fd, _SPI_IOC_WR_MODE, struct.pack("B", self.mode))
        fcntl.ioctl(self.fd, _SPI_IOC_WR_BITS_PER_WORD, struct.pack("B", 8))
        fcntl.ioctl(self.fd, _SPI_IOC_WR_MAX_SPEED_HZ, struct.pack("I", self.speed_hz))

    def xfer2(self, data: List[int]) -> List[int]:
        tx = array.array("B", data)
        rx = array.array("B", [0] * len(data))
        tr = _SpiIocTransfer(
            tx_buf=tx.buffer_info()[0],
            rx_buf=rx.buffer_info()[0],
            len=len(data),
            speed_hz=self.speed_hz,
            bits_per_word=8,
        )
        fcntl.ioctl(self.fd, _SPI_IOC_MESSAGE_1, tr)
        return list(rx)

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def _open_spi(path: str, speed_hz: int = 2_000_000, mode: int = 0):
    try:
        import spidev  # type: ignore

        m = re.search(r"spidev(\d+)\.(\d+)$", path)
        if not m:
            raise ValueError(f"非法 SPI 设备路径: {path}")
        spi = spidev.SpiDev()
        spi.open(int(m.group(1)), int(m.group(2)))
        spi.max_speed_hz = int(speed_hz)
        spi.mode = int(mode)
        spi.no_cs = False
        return spi, "python-spidev"
    except ImportError:
        return _IoctlSpiDev(path, speed_hz=speed_hz, mode=mode), "native-ioctl"


def scan_spi_devices() -> List[Dict[str, Any]]:
    """自动扫描 /dev/spidev* 设备。"""
    devs = []
    for path in sorted(glob.glob("/dev/spidev*")):
        m = re.search(r"spidev(\d+)\.(\d+)$", path)
        devs.append({
            "path": path,
            "bus": int(m.group(1)) if m else -1,
            "cs": int(m.group(2)) if m else -1,
            "readable": os.access(path, os.R_OK | os.W_OK),
        })
    return devs


def _u16(lsb: int, msb: int) -> int:
    return (msb << 8) | lsb


def _s16(lsb: int, msb: int) -> int:
    v = _u16(lsb, msb)
    return v - 65536 if v & 0x8000 else v


@dataclass
class _BME280Calib:
    dig_T1: int; dig_T2: int; dig_T3: int
    dig_P1: int; dig_P2: int; dig_P3: int; dig_P4: int; dig_P5: int; dig_P6: int; dig_P7: int; dig_P8: int; dig_P9: int
    dig_H1: int; dig_H2: int; dig_H3: int; dig_H4: int; dig_H5: int; dig_H6: int


class _BME280SPI:
    def __init__(self, spi):
        self.spi = spi
        self.t_fine = 0
        self.calib = self._read_calibration()

    def _xfer(self, out: bytes) -> bytes:
        return bytes(self.spi.xfer2(list(out)))

    def read_reg(self, reg: int, n: int) -> bytes:
        return self._xfer(bytes([reg | 0x80]) + b"\x00" * n)[1:]

    def write_reg(self, reg: int, data: bytes) -> None:
        self._xfer(bytes([reg & 0x7F]) + data)

    def chip_id(self) -> int:
        return self.read_reg(0xD0, 1)[0]

    def soft_reset(self) -> None:
        self.write_reg(0xE0, b"\xB6")
        time.sleep(0.01)

    def configure(self) -> None:
        self.write_reg(0xF2, bytes([0x01]))
        self.write_reg(0xF4, bytes([0x27]))
        self.write_reg(0xF5, bytes([0x00]))

    def _read_calibration(self) -> _BME280Calib:
        c1 = self.read_reg(0x88, 26)
        dig_H1 = c1[25]
        c2 = self.read_reg(0xE1, 7)
        dig_H4 = (c2[3] << 4) | (c2[4] & 0x0F)
        dig_H5 = (c2[5] << 4) | (c2[4] >> 4)
        if dig_H4 & 0x800:
            dig_H4 -= 4096
        if dig_H5 & 0x800:
            dig_H5 -= 4096
        dig_H6 = c2[6] - 256 if c2[6] & 0x80 else c2[6]
        return _BME280Calib(
            dig_T1=_u16(c1[0], c1[1]), dig_T2=_s16(c1[2], c1[3]), dig_T3=_s16(c1[4], c1[5]),
            dig_P1=_u16(c1[6], c1[7]), dig_P2=_s16(c1[8], c1[9]), dig_P3=_s16(c1[10], c1[11]),
            dig_P4=_s16(c1[12], c1[13]), dig_P5=_s16(c1[14], c1[15]), dig_P6=_s16(c1[16], c1[17]),
            dig_P7=_s16(c1[18], c1[19]), dig_P8=_s16(c1[20], c1[21]), dig_P9=_s16(c1[22], c1[23]),
            dig_H1=dig_H1, dig_H2=_s16(c2[0], c2[1]), dig_H3=c2[2],
            dig_H4=dig_H4, dig_H5=dig_H5, dig_H6=dig_H6,
        )

    def read_compensated(self) -> Tuple[float, float, float]:
        d = self.read_reg(0xF7, 8)
        adc_p = (d[0] << 12) | (d[1] << 4) | (d[2] >> 4)
        adc_t = (d[3] << 12) | (d[4] << 4) | (d[5] >> 4)
        adc_h = (d[6] << 8) | d[7]
        c = self.calib
        var1 = (adc_t / 16384.0 - c.dig_T1 / 1024.0) * c.dig_T2
        var2 = ((adc_t / 131072.0 - c.dig_T1 / 8192.0) ** 2) * c.dig_T3
        self.t_fine = int(var1 + var2)
        temp = (var1 + var2) / 5120.0

        p1 = self.t_fine / 2.0 - 64000.0
        p2 = p1 * p1 * c.dig_P6 / 32768.0 + p1 * c.dig_P5 * 2.0
        p2 = p2 / 4.0 + c.dig_P4 * 65536.0
        p1 = (c.dig_P3 * p1 * p1 / 524288.0 + c.dig_P2 * p1) / 524288.0
        p1 = (1.0 + p1 / 32768.0) * c.dig_P1
        if p1 == 0:
            press = 0.0
        else:
            p = (1048576.0 - adc_p - p2 / 4096.0) * 6250.0 / p1
            p1 = c.dig_P9 * p * p / 2147483648.0
            p2 = p * c.dig_P8 / 32768.0
            press = (p + (p1 + p2 + c.dig_P7) / 16.0) / 100.0

        h = self.t_fine - 76800.0
        h = (adc_h - (c.dig_H4 * 64.0 + c.dig_H5 / 16384.0 * h)) * (
            c.dig_H2 / 65536.0 * (1.0 + c.dig_H6 / 67108864.0 * h * (1.0 + c.dig_H3 / 67108864.0 * h))
        )
        h = max(0.0, min(100.0, h * (1.0 - c.dig_H1 * h / 524288.0)))
        return temp, press, h


def run_spi_test(spi_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """扫描 /dev/spidev* 或按型号配置读取连接设备的真实数值（BME280 / 芯片ID）。"""
    if spi_cfg.get("enabled") is False:
        LOG_BUS.log("spi", "当前型号配置未启用 SPI 测试，已跳过", "WARN")
        return {"name": "SPI 设备测试", "passed": True, "detail": "当前型号未配置 SPI（跳过）", "devices": []}
    speed_hz = int(spi_cfg.get("speed_hz", 2_000_000))
    mode = int(spi_cfg.get("mode", 0))
    auto_scan = bool(spi_cfg.get("auto_scan", True))
    scanned = [d["path"] for d in scan_spi_devices()]
    cfg_devs = list(spi_cfg.get("devices") or [])
    candidates = scanned if auto_scan else (cfg_devs or scanned)

    if not candidates:
        LOG_BUS.log("spi", "未在 /dev 下发现任何 spidev 设备", "FAIL")
        return {"name": "SPI 设备测试", "passed": False, "detail": "未在 /dev 下发现任何 spidev 设备", "devices": []}

    items = []
    fail_logs = []
    any_valid = False
    for path in candidates:
        if not os.path.exists(path):
            items.append({"path": path, "valid": False, "detail": "设备节点不存在"})
            fail_logs.append(("WARN", "{}: 设备节点不存在".format(path)))
            continue
        spi = None
        try:
            spi, backend = _open_spi(path, speed_hz=speed_hz, mode=mode)
            bme = _BME280SPI(spi)
            chip_id = bme.chip_id()
            bme.soft_reset()
            bme.configure()
            time.sleep(0.1)
            temp, press, hum = bme.read_compensated()
            valid = abs(temp) > 1.0 and 0.0 <= hum <= 100.0 and chip_id not in (0x00, 0xFF)
            if valid:
                any_valid = True
                detail = f"ChipID=0x{chip_id:02X} | 温度={temp:.2f}°C 湿度={hum:.2f}% 气压={press:.2f}hPa ({backend})"
                # 仅在读到真实有效值时立即输出 PASS 日志
                LOG_BUS.log("spi", f"{path}: {detail}", "PASS")
            else:
                detail = f"未读到有效 BME280 数据 (ChipID=0x{chip_id:02X}, temp={temp:.2f}, hum={hum:.2f})"
                fail_logs.append(("WARN", f"{path}: {detail}"))
            items.append({
                "path": path,
                "backend": backend,
                "chip_id": f"0x{chip_id:02X}",
                "temp_c": round(temp, 2),
                "humidity_pct": round(hum, 2),
                "pressure_hpa": round(press, 2),
                "valid": valid,
                "detail": detail,
            })
        except Exception as e:
            fail_logs.append(("FAIL", f"{path} 读取异常: {e}"))
            items.append({"path": path, "valid": False, "detail": str(e)})
        finally:
            if spi:
                try:
                    spi.close()
                except Exception:
                    pass

    valid_items = [i for i in items if i.get("valid")]
    if any_valid:
        # 已读到真实值的 SPI 设备：不再输出其余无效/空口设备日志，结果表也只保留有效设备
        summary = " | ".join(f"{i['path']}: {i['temp_c']}°C / {i['humidity_pct']}% / {i['pressure_hpa']}hPa" for i in valid_items)
        return {"name": "SPI 设备测试", "passed": True, "detail": summary, "devices": valid_items}

    # 全部设备均未读到真实值时，再输出诊断日志以便定位硬件问题
    LOG_BUS.log("spi", f"SPI 全口均未读到有效值（已扫描 {candidates}）：", "FAIL")
    for lvl, msg in fail_logs:
        LOG_BUS.log("spi", msg, lvl)
    return {
        "name": "SPI 设备测试",
        "passed": False,
        "detail": f"共扫描 {len(items)} 个 SPI 设备，未读到有效传感器真实值",
        "devices": items,
    }


def spi_raw_xfer(req: Dict[str, Any]) -> Dict[str, Any]:
    """通用 SPI 原始字节收发/自回环调试（支持 MOSI-MISO 短接或读任意寄存器）。"""
    path = req.get("path", "").strip()
    speed_hz = int(req.get("speed_hz", 2_000_000))
    mode = int(req.get("mode", 0))
    hex_str = (req.get("tx_hex") or "D0 00").replace(" ", "").replace(",", "")
    if not path or not os.path.exists(path):
        return {"ok": False, "error": f"SPI 设备不存在: {path}"}
    try:
        tx_bytes = list(bytes.fromhex(hex_str))
    except Exception as e:
        return {"ok": False, "error": f"HEX 格式错误: {e}"}

    spi = None
    try:
        spi, backend = _open_spi(path, speed_hz=speed_hz, mode=mode)
        rx_bytes = spi.xfer2(tx_bytes)
        return {
            "ok": True,
            "path": path,
            "backend": backend,
            "tx_hex": " ".join("{:02X}".format(b) for b in tx_bytes),
            "rx_hex": " ".join("{:02X}".format(b) for b in rx_bytes),
            "loopback_match": tx_bytes == rx_bytes,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if spi:
            try:
                spi.close()
            except Exception:
                pass
