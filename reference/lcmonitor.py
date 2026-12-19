#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
"""LOVINGCOOL MONITOR(宏泰 HT_LCD 公版固件)串口屏协议参考实现 —— 零第三方依赖。

协议来源:静态逆向 resources/app.asar 里的 main/_baseClass/device.js,
并用官方程序日志中的 84 个真实收发帧逐字节校验(见 selftest 与 captured/ 目录)。
本文件只依赖标准库;Pillow 可选,用于把图片缩放/压缩成设备分辨率。

    python lcmonitor.py list                              # 找屏(VID_33C3&PID_7788 / 7791)
    python lcmonitor.py info                              # 读设备信息(型号/分辨率/固件);只有一个屏时不用写 --port
    python lcmonitor.py light    --value 80               # 背光 0~100
    python lcmonitor.py demo     [--fps 60] [--seconds 20] [--restart]  # 推动画测试卡(方向箭头 + 弹跳小球 + 帧计数),默认 30 fps
    python lcmonitor.py show     --image a.jpg b.jpg --fps 5 [--restart]
    python lcmonitor.py restart                           # 发重启命令 0x01 并等屏重新枚举(慎用,见 docs/02 §6)
    python lcmonitor.py recover                           # 屏枚举正常但不应答时:重启即插即用设备(需要管理员)
    python lcmonitor.py selftest                          # 不接设备也能跑

真机上踩出来的几个要点(细节都在 docs/02_串口屏协议.md):
  1. 打开串口必须拉高 DTR,否则屏对任何命令都不应答(RTS 无关)。默认已拉高,--no-dtr 可关。
  2. restart(0x01)会让屏真的重启并脱离 USB(推流状态下发的话):COM 口消失,约 12 秒后回来。重启期间占着串口,
     见过屏之后数十秒到数分钟不应答(端口能打开,但不回任何数据),要用 recover 或拔插 USB 恢复。
     所以 demo / show 默认不发 restart;要发就加 --restart,程序收到应答后立刻关串口、等端口回来、再留 3 秒才返回。
  3. 串口用重叠 I/O + 自己的超时:屏不响应时,同步的 WriteFile / GetCommState 会无限期卡住,重叠 I/O 不会。
  4. 保活 0x11 有应答,推流期间会积压在缓冲里;command() 按命令码匹配应答,读到旧应答会跳过。
COM 口是独占的:运行前先退出托盘里的官方程序,否则打开会报"拒绝访问"。
已在真机(TXW818-ST7701S-4.0inch,固件 4.5,480×480)上验证:info、demo(5 / 30 / 60 fps、全速)、restart、recover。

许可证:MIT,见仓库根目录的 LICENSE。可以自由使用和修改(包括闭源项目),保留版权声明和许可声明即可。
"""
from __future__ import annotations

import argparse
import ctypes
import io
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import winreg
from ctypes import wintypes

# --------------------------------------------------------------------------- constants
BAUD = 2_000_000                      # serialport.js: baudRate 0x1E8480
VID_PID_WHITELIST = {("33C3", "7788"), ("33C3", "7791")}   # APP_MAP.LOVINGCOOL_MONITOR_INTERNAL 的 vidWhiteList/pidWhiteList
# 其它品牌 build 还认 33C3:7792~7820、125F:7603 等,见 appConstant.js 的 allVidWhiteList / allPidWhiteList
HERE = os.path.dirname(os.path.abspath(__file__))
CAPTURED_DIR = os.path.join(HERE, "captured")


class Cmd:
    """命令码 = 55AA 帧的第 5 个字节(见 docs/02_串口屏协议.md)。"""
    RESTART = 0x01            # 重启(退出实时模式后恢复)          等应答
    SET_LIGHT = 0x03          # 背光, payload=[0..100]             不等应答
    GET_INFO = 0x06           # 读设备信息, 应答为 JSON            等应答
    OTA_BEGIN = 0x0C          # 固件升级起始(危险, 本实现不提供)
    ENTER_LIVE = 0x11         # 进入/保活实时推流模式              不等应答
    MOTION_BEFORE_OFF = 0x14  # 息屏前动作, payload=[a, b]
    MOTION_TIMEOUT = 0x15     # 无操作超时, payload=[a, b]         等应答  (fw >= 2.8)
    SET_REGION = 0x20         # 写 region 字符串(utf8)
    CLOSE = 0x21              # 关闭实时模式                       等应答  (fw >= 3.1)
    SET_SERIAL = 0x23         # 写序列号
    SET_MOTOR = 0x25          # 电机开/关, payload=[1|2]
    RT_PLAY_TIMEOUT = 0x26    # 实时播放超时秒数, payload=[n]      不等应答 (fw >= 4.1)


STATUS_TEXT = {               # DeviceConstant.receivedCode: 应答 payload 为单字节时
    0x00: "OK",
    0x01: "操作失败",
    0x02: "内存不足",
    0x03: "内部存储已满",
    0x04: "SD卡存储已满",
    0x05: "文件不存在",
    0x06: "文件打开失败",
    0x07: "文件写入失败",
}

SYNC = b"\x55\xAA"
FRAME_OVERHEAD = 7            # 55 AA + len(2) + cmd(1) + sum(2)
FRAME_END = b"\xFF\xD9\xFF\xD9"      # 两个 JPEG EOI:让固件丢弃/结束当前这帧图像
STREAM_RESET = b"\x00\x00\x00\x00"   # 官方程序紧接着发的 4 个 0


# --------------------------------------------------------------------------- codec
def frame(cmd: int, payload: bytes = b"") -> bytes:
    """命令帧: 55 AA | u16le(len = len(payload)+7) | cmd | payload | u16le(sum16 of all previous bytes).

    len 不含 cmd 本身 —— 源码是 value.length + 7,value 是不含命令码的 payload;
    真机应答 55AA 08 00 15 00 1C 01(1 字节 payload, len=8)也印证了这一点。
    """
    body = bytes([cmd & 0xFF]) + bytes(payload)
    head = SYNC + (len(payload) + FRAME_OVERHEAD).to_bytes(2, "little") + body
    return head + (sum(head) & 0xFFFF).to_bytes(2, "little")


def live_frame(jpeg: bytes) -> bytes:
    """实时图像帧(fw > 2.8): u32le(jpeg_len) | jpeg | u16le(sum16 of len+jpeg)。fw <= 2.8 时直接发 jpeg。"""
    body = len(jpeg).to_bytes(4, "little") + bytes(jpeg)
    return body + (sum(body) & 0xFFFF).to_bytes(2, "little")


class FrameParser:
    """从串口字节流里切出完整的 55AA 应答帧(可任意分片)。"""

    def __init__(self) -> None:
        self.buf = bytearray()

    def reset(self) -> None:
        self.buf.clear()

    def feed(self, data: bytes) -> None:
        self.buf += data

    def pop(self):
        """返回 (cmd, payload);还没有完整帧则返回 None。"""
        while True:
            i = self.buf.find(SYNC)
            if i < 0:
                # 末尾那个字节可能恰好是被切开的 0x55,留着
                if len(self.buf) > 1:
                    del self.buf[:-1]
                return None
            if i:
                del self.buf[:i]
            if len(self.buf) < FRAME_OVERHEAD:
                return None
            total = int.from_bytes(self.buf[2:4], "little")
            if total < FRAME_OVERHEAD:
                del self.buf[0]          # 假同步头
                continue
            if len(self.buf) < total:
                return None
            raw = bytes(self.buf[:total])
            if (sum(raw[:-2]) & 0xFFFF) != int.from_bytes(raw[-2:], "little"):
                del self.buf[0]          # 校验不过,丢一个字节重新找同步头
                continue
            del self.buf[:total]
            return raw[4], raw[5:-2]


def interpret(payload: bytes):
    """应答 payload -> 0(OK)/1..7(错误码)/dict(JSON)。"""
    if not payload:
        return 0
    if payload[:1] == b"{":
        return json.loads(payload.decode("utf-8"))
    return payload[0]


# --------------------------------------------------------------------------- win32 serial
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
ERROR_ACCESS_DENIED = 5
ERROR_IO_PENDING = 997
ERROR_OPERATION_ABORTED = 995
WAIT_OBJECT_0 = 0
FILE_FLAG_OVERLAPPED = 0x40000000

if sys.platform == "win32":
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class DCB(ctypes.Structure):
        _fields_ = [
            ("DCBlength", wintypes.DWORD), ("BaudRate", wintypes.DWORD), ("flags", wintypes.DWORD),
            ("wReserved", wintypes.WORD), ("XonLim", wintypes.WORD), ("XoffLim", wintypes.WORD),
            ("ByteSize", ctypes.c_ubyte), ("Parity", ctypes.c_ubyte), ("StopBits", ctypes.c_ubyte),
            ("XonChar", ctypes.c_char), ("XoffChar", ctypes.c_char), ("ErrorChar", ctypes.c_char),
            ("EofChar", ctypes.c_char), ("EvtChar", ctypes.c_char), ("wReserved1", wintypes.WORD),
        ]

    class COMMTIMEOUTS(ctypes.Structure):
        _fields_ = [
            ("ReadIntervalTimeout", wintypes.DWORD), ("ReadTotalTimeoutMultiplier", wintypes.DWORD),
            ("ReadTotalTimeoutConstant", wintypes.DWORD), ("WriteTotalTimeoutMultiplier", wintypes.DWORD),
            ("WriteTotalTimeoutConstant", wintypes.DWORD),
        ]

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE),
        ]

    def _proto(func, restype, *argtypes):
        func.restype, func.argtypes = restype, argtypes
        return func

    _CreateFileW = _proto(k32.CreateFileW, wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _CloseHandle = _proto(k32.CloseHandle, wintypes.BOOL, wintypes.HANDLE)
    _GetCommState = _proto(k32.GetCommState, wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(DCB))
    _SetCommState = _proto(k32.SetCommState, wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(DCB))
    _SetCommTimeouts = _proto(k32.SetCommTimeouts, wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(COMMTIMEOUTS))
    _SetupComm = _proto(k32.SetupComm, wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD)
    _WriteFile = _proto(k32.WriteFile, wintypes.BOOL, wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(OVERLAPPED))
    _ReadFile = _proto(k32.ReadFile, wintypes.BOOL, wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                       ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(OVERLAPPED))
    _CreateEventW = _proto(k32.CreateEventW, wintypes.HANDLE, ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
    _ResetEvent = _proto(k32.ResetEvent, wintypes.BOOL, wintypes.HANDLE)
    _WaitForSingleObject = _proto(k32.WaitForSingleObject, wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
    _GetOverlappedResult = _proto(k32.GetOverlappedResult, wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(OVERLAPPED),
                                  ctypes.POINTER(wintypes.DWORD), wintypes.BOOL)
    _CancelIoEx = _proto(k32.CancelIoEx, wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(OVERLAPPED))

    # DCB.flags 位域(见 winbase.h 的 DCB 定义)
    _F_BINARY = 1 << 0
    _F_PARITY = 1 << 1
    _F_OUTX_CTS = 1 << 2
    _F_OUTX_DSR = 1 << 3
    _M_DTR = 0x3 << 4          # 0=DISABLE 1=ENABLE 2=HANDSHAKE
    _F_DSR_SENS = 1 << 6
    _F_TXCONTXOFF = 1 << 7
    _F_OUTX = 1 << 8
    _F_INX = 1 << 9
    _F_ERRCHAR = 1 << 10
    _F_NULL = 1 << 11
    _M_RTS = 0x3 << 12         # 0=DISABLE 1=ENABLE 2=HANDSHAKE 3=TOGGLE
    _F_ABORT = 1 << 14

    _PINNED = []               # 关闭句柄线程还在跑的 SerialPort 对象,保证驱动仍可能引用的缓冲区不被回收


class SerialPort:
    """串口:重叠 I/O(overlapped)+ 自己的超时。只用 Win32 API,不依赖 pyserial。

    为什么不用同步读写:真机上见过屏不应答时同步调用无限期阻塞 —— WriteFile 卡住 60 秒,
    GetCommState 永不返回(进程被杀后还残留成僵尸)。node-serialport 用的也是异步 I/O。
    这里每一步等待都有上限:
      open_timeout   打开 + 配置(放线程里做)的上限
      write_timeout  单次写入完成的上限
    读请求一直挂在驱动里,read(timeout) 只是在等它完成,没有额外的等待开销。
    """

    def __init__(self, port: str, baud: int = BAUD, dtr: bool = True, rts: bool = True,
                 open_timeout: float = 8.0, write_timeout: float = 5.0) -> None:
        # DTR 必须拉高:屏的固件只在 DTR 置位后才处理主机发来的数据(真机实测:
        # 不拉 DTR → 任何命令都无应答;只拉 RTS 也无应答)。node-serialport 的默认值同样是 dtr/rts = true。
        self.port, self.baud, self.dtr, self.rts = port, baud, dtr, rts
        self.open_timeout, self.write_timeout = open_timeout, write_timeout
        self.write_secs = 0.0      # 最近一次 write() 从提交到完成花的时间
        self._h = None
        self._ov_w = self._ov_r = None
        self._rbuf = None
        self._read_pending = self._write_pending = False
        self._abandon = False      # open() 等超时后放弃,迟到的句柄要立刻关掉

    @property
    def is_open(self) -> bool:
        return self._h is not None

    # -- 打开
    def open(self) -> None:
        if self.is_open:
            return
        done, box = threading.Event(), {}

        def worker():
            try:
                self._configure()
                box["ok"] = True
            except OSError as e:
                box["err"] = e
            finally:
                done.set()
                if self._abandon and self._h is not None:      # 调用方已经不等了:别留下句柄
                    self._drop_handle()

        self._abandon = False
        threading.Thread(target=worker, name="lcmonitor-open", daemon=True).start()
        if not done.wait(self.open_timeout):
            self._abandon = True
            if done.is_set() and self._h is not None:
                self._drop_handle()
            raise TimeoutError(f"打开 {self.port} 的步骤在 {self.open_timeout:.0f} 秒内没有完成:"
                               "屏可能正在重启或已无响应(见 docs/02 §6)")
        if "err" in box:
            raise box["err"]

    def _configure(self) -> None:
        path = self.port if self.port.startswith("\\\\.\\") else "\\\\.\\" + self.port
        h = _CreateFileW(path, 0xC0000000, 0, None, 3, FILE_FLAG_OVERLAPPED, None)   # GENERIC_READ|WRITE, 不共享, OPEN_EXISTING
        if h is None or h == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            hint = "  <- COM 口被其它程序占用(官方程序在托盘运行?)" if err == ERROR_ACCESS_DENIED else ""
            raise OSError(err, f"打开 {self.port} 失败: {ctypes.FormatError(err).strip()}{hint}")
        try:
            dcb = DCB()
            dcb.DCBlength = ctypes.sizeof(DCB)
            if not _GetCommState(h, ctypes.byref(dcb)):
                raise ctypes.WinError(ctypes.get_last_error())
            dcb.BaudRate = self.baud
            clear = (_F_PARITY | _F_OUTX_CTS | _F_OUTX_DSR | _M_DTR | _F_DSR_SENS | _F_TXCONTXOFF
                     | _F_OUTX | _F_INX | _F_ERRCHAR | _F_NULL | _M_RTS | _F_ABORT)
            dcb.flags = (dcb.flags & ~clear) | _F_BINARY | (int(self.dtr) << 4) | (int(self.rts) << 12)
            dcb.ByteSize, dcb.Parity, dcb.StopBits = 8, 0, 0
            if not _SetCommState(h, ctypes.byref(dcb)):
                raise ctypes.WinError(ctypes.get_last_error())
            # ReadIntervalTimeout=20ms:字节到齐一小段就算一次读完成;读写都不设总超时,由我们自己的等待控制
            if not _SetCommTimeouts(h, ctypes.byref(COMMTIMEOUTS(20, 0, 0, 0, 0))):
                raise ctypes.WinError(ctypes.get_last_error())
            _SetupComm(h, 1 << 16, 1 << 20)                            # 64K 收 / 1M 发缓冲,失败无所谓
            self._ov_w = OVERLAPPED()
            self._ov_r = OVERLAPPED()
            self._ov_w.hEvent = _CreateEventW(None, True, False, None)   # 手动复位事件
            self._ov_r.hEvent = _CreateEventW(None, True, False, None)
            self._rbuf = ctypes.create_string_buffer(65536)
        except BaseException:
            _CloseHandle(h)
            raise
        self._h = h

    # -- 关闭
    def _drop_handle(self, wait: float = 3.0) -> None:
        h, self._h = self._h, None
        if h is None or h == INVALID_HANDLE_VALUE:
            return
        _CancelIoEx(h, None)                                    # 取消这个句柄上所有未决 I/O
        deadline = time.monotonic() + wait                      # 等它们真的结束(驱动不再引用我们的缓冲区)
        for ov, pending in ((self._ov_r, self._read_pending), (self._ov_w, self._write_pending)):
            if pending and ov is not None:
                left = max(0, int((deadline - time.monotonic()) * 1000))
                _WaitForSingleObject(ov.hEvent, left)
        self._read_pending = self._write_pending = False
        _PINNED.append(self)
        threading.Thread(target=self._close_handle, args=(h,), name="lcmonitor-close", daemon=True).start()

    def _close_handle(self, h) -> None:
        try:
            _CloseHandle(h)                 # 设备无响应时这一步可能阻塞很久,所以放线程里
        finally:
            try:
                _PINNED.remove(self)
            except ValueError:
                pass

    def close(self) -> None:
        self._abandon = True
        self._drop_handle()

    # -- 写
    def write(self, data: bytes) -> None:
        if self._h is None:
            raise OSError(6, "串口未打开")
        ov, n = self._ov_w, wintypes.DWORD(0)
        buf = ctypes.create_string_buffer(bytes(data), len(data))
        _ResetEvent(ov.hEvent)
        t0 = time.perf_counter()
        if not _WriteFile(self._h, buf, len(data), ctypes.byref(n), ctypes.byref(ov)):
            err = ctypes.get_last_error()
            if err != ERROR_IO_PENDING:
                raise OSError(err, f"写 {self.port} 失败: {ctypes.FormatError(err).strip()}")
        self._write_pending = True
        try:
            if _WaitForSingleObject(ov.hEvent, int(self.write_timeout * 1000)) != WAIT_OBJECT_0:
                _CancelIoEx(self._h, ctypes.byref(ov))
                _WaitForSingleObject(ov.hEvent, 3000)
                raise TimeoutError(f"写入 {len(data)} 字节超过 {self.write_timeout:.0f} 秒未完成:屏没有在接收数据")
            if not _GetOverlappedResult(self._h, ctypes.byref(ov), ctypes.byref(n), False):
                err = ctypes.get_last_error()
                if err == ERROR_OPERATION_ABORTED:
                    raise TimeoutError(f"写入 {len(data)} 字节被取消") from None
                raise OSError(err, f"写 {self.port} 失败: {ctypes.FormatError(err).strip()}")
        finally:
            self._write_pending = False
        self.write_secs = time.perf_counter() - t0
        if n.value != len(data):
            raise OSError(0, f"只写出 {n.value}/{len(data)} 字节")

    # -- 读
    def _arm_read(self) -> None:
        ov, n = self._ov_r, wintypes.DWORD(0)
        _ResetEvent(ov.hEvent)
        if not _ReadFile(self._h, self._rbuf, len(self._rbuf), ctypes.byref(n), ctypes.byref(ov)):
            err = ctypes.get_last_error()
            if err != ERROR_IO_PENDING:
                if err == ERROR_OPERATION_ABORTED:
                    return                      # 正在关闭
                raise OSError(err, f"读 {self.port} 失败: {ctypes.FormatError(err).strip()}")
        self._read_pending = True

    def read(self, timeout: float = 0.05) -> bytes:
        """已到达的字节;timeout 秒内没有就返回 b''。"""
        if self._h is None:
            return b""
        if not self._read_pending:
            self._arm_read()
        ov, n = self._ov_r, wintypes.DWORD(0)
        if _WaitForSingleObject(ov.hEvent, max(0, int(timeout * 1000))) != WAIT_OBJECT_0:
            return b""
        self._read_pending = False
        if not _GetOverlappedResult(self._h, ctypes.byref(ov), ctypes.byref(n), False):
            return b""                          # 被取消 / 设备断开:当作没有数据,由随后的写入报错
        return self._rbuf.raw[:n.value]

    def purge_rx(self, quiet: float = 0.03) -> bytes:
        """丢掉已经到达但还没读走的数据,返回丢掉的内容(诊断用)。

        不用 PurgeComm —— 那是同步调用,设备无响应时可能阻塞。驱动里已经积压的数据一提交读就会立刻完成;
        quiet 秒内没有新数据就认为清空了,读请求继续挂在驱动里留给下一次 read()。"""
        dropped = bytearray()
        if self._h is None:
            return b""
        if not self._read_pending:
            self._arm_read()
        deadline = time.monotonic() + 0.5                        # 硬上限
        while self._read_pending and time.monotonic() < deadline:
            if _WaitForSingleObject(self._ov_r.hEvent, int(quiet * 1000)) != WAIT_OBJECT_0:
                break
            self._read_pending = False
            n = wintypes.DWORD(0)
            if not _GetOverlappedResult(self._h, ctypes.byref(self._ov_r), ctypes.byref(n), False):
                break                                           # 被取消 / 设备断开
            dropped += self._rbuf.raw[:n.value]
            if n.value:
                self._arm_read()
        return bytes(dropped)


# --------------------------------------------------------------------------- discovery
def find_ports(whitelist=None) -> list:
    """当前在线、且 VID/PID 在白名单里的 COM 口。只读注册表,不需要管理员。"""
    whitelist = whitelist or VID_PID_WHITELIST
    present = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as k:
            i = 0
            while True:
                try:
                    dev_name, com, _ = winreg.EnumValue(k, i)
                except OSError:
                    break
                i += 1
                present[com.upper()] = dev_name
    except OSError:
        pass
    found = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\USB") as usb:
            i = 0
            while True:
                try:
                    dev = winreg.EnumKey(usb, i)
                except OSError:
                    break
                i += 1
                m = re.match(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})", dev, re.I)
                if not m:
                    continue
                vid, pid = m.group(1).upper(), m.group(2).upper()
                if (vid, pid) not in whitelist:
                    continue
                with winreg.OpenKey(usb, dev) as dk:
                    j = 0
                    while True:
                        try:
                            inst = winreg.EnumKey(dk, j)
                        except OSError:
                            break
                        j += 1
                        try:
                            with winreg.OpenKey(dk, inst + r"\Device Parameters") as pk:
                                com, _ = winreg.QueryValueEx(pk, "PortName")
                        except OSError:
                            continue
                        if com.upper() in present:
                            found.append({"port": com, "vid": vid, "pid": pid,
                                          "instance": f"USB\\{dev}\\{inst}", "kernelDevice": present[com.upper()]})
    except OSError:
        pass
    return found


def pick_port(arg: str | None, wait: float = 12.0) -> str:
    """--port 给了就直接用;否则在白名单设备里找。只找到一个时自动选它。

    屏重启(restart 0x01 / 拔插)后要重新枚举 USB,COM 口会消失一会儿(真机实测约 12 秒),
    所以没找到时会在 wait 秒内持续等待,而不是立刻报错。
    """
    if arg:
        return arg
    deadline = time.monotonic() + wait
    found = []
    while True:
        found = find_ports()
        if len(found) == 1:
            return found[0]["port"]
        if len(found) > 1:
            sys.exit("找到多个屏,请用 --port 指定: " + ", ".join(f["port"] for f in found))
        if time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    sys.exit(f"没有找到在线的屏(VID_33C3&PID_7791 / 7788),已等 {wait:.0f} 秒。检查 USB 线和设备管理器里的 COM 口;"
             "若刚发过 restart 或拔插过,再等一会儿。")


def _port_presence(port: str):
    """返回 present() 函数:该 COM 口当前是否在线。只读注册表,不碰串口。"""
    target = port.upper()

    def present() -> bool:
        return any(f["port"].upper() == target for f in find_ports())
    return present


def wait_reboot(port: str, present=None, timeout: float = 20.0, settle: float = 3.0, poll: float = 0.05,
                _sleep=time.sleep, _clock=time.monotonic) -> float:
    """restart(0x01) 之后调用:等屏把 USB 重新枚举完 —— COM 口先消失再出现 —— 再留 settle 秒余量。

    只读注册表,绝不打开串口。返回总耗时(秒);COM 口到 timeout 秒还没回来则抛 TimeoutError。
    真机实测:端口约 0.05 ~ 0.2 秒消失、约 12 秒回来(本机 4 次 11.8 ~ 12.5 秒,另有过 1 次 1.7 秒)。
    settle 取 3 秒:回来后马上就连的几次里,屏出现过长时间不应答(见 docs/02 §6),宁可多等。
    """
    present = present or _port_presence(port)
    t0 = _clock()
    while present() and _clock() - t0 < 3.0:       # 等它消失;固件若没重启(端口一直在)最多等 3 秒
        _sleep(poll)
    while not present() and _clock() - t0 < timeout:
        _sleep(poll)
    if not present():
        raise TimeoutError(f"COM 口 {port} 在 {timeout:.0f} 秒内没有重新出现(屏可能卡在启动里;拔插 USB 线)。")
    _sleep(settle)
    return _clock() - t0


# --------------------------------------------------------------------------- device
class Device:
    def __init__(self, port: str, baud: int = BAUD, dtr: bool = True, rts: bool = True) -> None:
        self.port = SerialPort(port, baud, dtr, rts)
        self.info: dict = {}
        self._rx = FrameParser()
        self._tx: queue.Queue = queue.Queue()
        self._tx_lock = threading.Lock()
        self._tx_thread = threading.Thread(target=self._tx_loop, name="lcmonitor-tx", daemon=True)
        self._ka_stop = threading.Event()
        self._ka_thread = None
        self.bytes_sent = 0
        self.tx_error: OSError | None = None    # 写线程遇到的第一个错误(设备被拔掉等)

    # -- 版本门槛(与官方 JS 的 deviceInfo.version >= x.y 判断一致)
    @property
    def fw(self) -> float:
        try:
            return float(self.info.get("version", 0))
        except (TypeError, ValueError):
            return 0.0

    @property
    def size(self) -> tuple:
        return int(self.info.get("width", 480)), int(self.info.get("height", 480))

    # -- 生命周期(with / connect 都会调用,重复调用无副作用)
    def open(self) -> None:
        if not self.port.is_open:
            self.port.open()
        if not self._tx_thread.is_alive():       # Thread 对象不能重复 start,每次新建
            self._tx_thread = threading.Thread(target=self._tx_loop, name="lcmonitor-tx", daemon=True)
            self._tx_thread.start()

    def close(self) -> None:
        self.stop_keepalive()
        if self._tx_thread.is_alive():
            self._tx.put(None)
            self._tx_thread.join(3)
        self.port.close()

    def _reset(self) -> None:
        """关掉端口并清空发送状态,以便重新 connect()(屏重启 / 被拔插之后)。"""
        self.close()
        with self._tx.mutex:
            self._tx.queue.clear()
        self._tx.unfinished_tasks = 0
        self._rx.reset()
        self.tx_error = None

    def __enter__(self):
        return self          # 不在这里打开端口:connect() 自带重试,打开失败(设备正在重新枚举)应该由它来重试

    def __exit__(self, *exc):
        self.close()

    # -- 发送:所有写入都走一个线程,保证一帧图像不会被保活帧从中间切开
    def _tx_loop(self):
        while True:
            data = self._tx.get()
            try:
                if data is None:
                    return
                if self.tx_error is not None:
                    continue        # 已经出错,后续数据直接丢弃,避免越积越多
                with self._tx_lock:
                    self.port.write(data)
                    self.bytes_sent += len(data)
            except OSError as e:
                self.tx_error = self.tx_error or e
                print(f"[tx] {e}", file=sys.stderr)
            finally:
                self._tx.task_done()

    def send_async(self, data: bytes) -> None:
        if self._tx_thread.is_alive():
            self._tx.put(data)
        else:
            self._write_now(data)        # 写线程没启动(未 open)时退化为同步写

    def flush(self) -> None:
        """阻塞到队列里 pending 的数据全部写完。"""
        if self._tx_thread.is_alive():
            self._tx.join()

    def send_sync(self, data: bytes) -> None:
        self.flush()
        self._write_now(data)

    def _write_now(self, data: bytes) -> None:
        with self._tx_lock:
            self.port.write(data)
            self.bytes_sent += len(data)

    def _read_frame(self, timeout: float, cmd: int | None = None):
        """等一帧应答。给了 cmd 就只认这个命令码的应答,其它命令码的是之前 wait=False 发出去、没人读的旧应答,丢掉。"""
        deadline = time.monotonic() + timeout
        stale = []
        while True:
            got = self._rx.pop()
            if got:
                if cmd is None or got[0] == cmd:
                    return got
                stale.append(got[0])
                continue
            left = deadline - time.monotonic()
            if left <= 0:
                if stale:
                    print(f"[rx] 等待 0x{cmd:02X} 的应答期间丢弃了旧应答: " + " ".join(f"0x{c:02X}" for c in stale),
                          file=sys.stderr)
                return None
            chunk = self.port.read()
            if chunk:
                self._rx.feed(chunk)

    def command(self, cmd: int, payload: bytes = b"", wait: bool = True, timeout: float = 3.0):
        """发一条命令帧。wait=True 时等应答并返回 0/错误码/JSON;否则返回 None。

        保活(0x11)、背光这些是 wait=False 发的,屏的应答没人读;发下一条命令时读到它们不算错,按命令码跳过。"""
        self._rx.reset()
        self.port.purge_rx()
        self.send_sync(frame(cmd, payload))
        if not wait:
            return None
        got = self._read_frame(timeout, cmd)
        if got is None:
            raise TimeoutError(f"命令 0x{cmd:02X} 在 {timeout * 1000:.0f} ms 内没有应答(收到 {len(self._rx.buf)} 字节残片)")
        rcmd, rpayload = got
        return interpret(rpayload)

    # -- 官方程序连接后的初始化序列(util/deviceList.js connectDevice + _baseClass/device.js connect)
    def connect(self, light: int | None = None, tune: bool = True, timeout: float = 12.0) -> dict:
        """打开端口并走官方的初始化序列,返回 getDeviceInfo 的 data。

        握手失败(端口打不开 / 无应答)时关掉重来,直到 timeout 用尽 —— 官方 connect(id, retry, attempt) 也是这样重试的。
        官方日志里 55 次握手有 14 次第一次失败(刚关端口就重连、或设备刚插回),隔 4 ~ 8 秒重试都成功,所以默认给 12 秒。
        刚发过 restart 的话,请先等 wait_reboot() 返回再调用(见 docs/02 §6)。
        """
        deadline = time.monotonic() + timeout
        last = None
        while True:
            try:
                self.open()
                time.sleep(0.5)                           # deviceClear 前 wait(500)
                self.send_async(FRAME_END)
                self.send_async(STREAM_RESET)
                time.sleep(0.2)                           # wait(200) 再查信息
                res = self.command(Cmd.GET_INFO)
                if not isinstance(res, dict):
                    raise RuntimeError(f"getDeviceInfo 应答异常: {res!r}")
                self.info = res.get("data", res)
                break
            except (OSError, TimeoutError, RuntimeError) as e:
                last = e
                self._reset()
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"屏在 {timeout:.0f} 秒内没有完成握手({e})。"
                                       "常见原因:官方程序还在运行占着口;屏刚重启过还没缓过来(等 30 秒再试);"
                                       "一直无应答:以管理员身份运行  python lcmonitor.py recover,或拔插 USB 线。") from e
                time.sleep(1.0)
        if tune:
            if self.fw >= 2.8:
                self.command(Cmd.MOTION_TIMEOUT, bytes([0, 10]))
            if self.fw >= 4.1:
                self.command(Cmd.RT_PLAY_TIMEOUT, bytes([10]), wait=False)
        if light is not None:
            self.set_light(light)
        return self.info

    def set_light(self, value: int) -> None:
        self.command(Cmd.SET_LIGHT, bytes([max(0, min(100, value))]), wait=False)

    # -- 实时推流
    def start_live(self, keepalive: float = 1.5) -> None:
        self.send_sync(frame(Cmd.ENTER_LIVE))
        self._ka_stop.clear()
        self._ka_thread = threading.Thread(target=self._keepalive_loop, args=(keepalive,), daemon=True)
        self._ka_thread.start()

    def _keepalive_loop(self, interval: float) -> None:
        # 官方 keepSending():进入实时模式 2s 后开始,每 1500ms 发一次 0x11
        if self._ka_stop.wait(2.0):
            return
        while True:
            self.send_async(frame(Cmd.ENTER_LIVE))
            if self._ka_stop.wait(interval):
                return

    def stop_keepalive(self) -> None:
        self._ka_stop.set()
        if self._ka_thread:
            self._ka_thread.join(2)
            self._ka_thread = None

    def push_jpeg(self, jpeg: bytes) -> None:
        """入队一帧图像;fw > 2.8 带 u32 长度前缀和 u16 校验,否则裸 JPEG。"""
        self.send_async(live_frame(jpeg) if self.fw > 2.8 else bytes(jpeg))

    def stop_live(self) -> None:
        """官方 'stop' = 停保活 + 等待发完 + (fw >= 2.8) 发 FF D9 FF D9。"""
        self.stop_keepalive()
        self.flush()
        if self.fw >= 2.8:
            self.send_sync(FRAME_END)

    def restart(self) -> None:
        """官方退出流程的收尾动作:'stop' 之后 'restart'(命令 0x01,等应答)。

        慎用:屏会真的重启并重新枚举 USB。真机上见过重启后数十秒到数分钟不应答
        (枚举正常、任何命令无回应;用  python lcmonitor.py recover  或拔插 USB 恢复)。
        发完立刻调用 wait_reboot():它先关串口再等屏重新枚举,返回之前不要再打开这个串口。"""
        self.command(Cmd.RESTART)

    def wait_reboot(self, present=None, timeout: float = 20.0, settle: float = 3.0) -> float:
        """restart 之后调用:先关掉串口(别在屏重启时占着它),再等屏重新枚举完。返回耗时(秒)。

        COM 口没回来会抛 TimeoutError。"""
        port = self.port.port
        self.close()
        return wait_reboot(port, present=present, timeout=timeout, settle=settle)


# --------------------------------------------------------------------------- jpeg helpers (Pillow optional)
def limit_jpeg(encode, quality: int, max_kb: float | None):
    """复刻 getSizeBt():体积超限就把质量 -2 重编,最低到 1。encode(quality) -> bytes。"""
    while True:
        data = encode(quality)
        if max_kb is None or len(data) / 1024 <= max_kb or quality <= 1:
            return data, quality
        quality = max(1, quality - 2)


def jpeg_from_file(path: str, size: tuple, quality: int, max_kb: float | None):
    try:
        from PIL import Image
    except ImportError:
        with open(path, "rb") as f:
            data = f.read()
        print("[warn] 未安装 Pillow,图片原样发送(必须已是设备分辨率的标准 JPEG)", file=sys.stderr)
        return data, quality
    img = Image.open(path).convert("RGB")
    if img.size != size:
        img = img.resize(size, Image.LANCZOS)
    return limit_jpeg(lambda q: _encode(img, q), quality, max_kb)


def _encode(img, q: int) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=q)
    return buf.getvalue()


def default_profile(profile: str) -> dict:
    """resources/main/region.json 里 region "" 的渲染档位(本机 4.0 寸屏)。"""
    return {"highPerformance": {"maxSize": 30, "liveRate": 25},
            "balanced": {"maxSize": 60, "liveRate": 30},
            "highQuality": {"maxSize": 80, "liveRate": 60}}.get(profile, {})


# --------------------------------------------------------------------------- CLI
def _show_info(info: dict) -> None:
    keys = ("uid", "model", "version", "shape", "width", "height", "angle", "brightness", "diplay_on",
            "region", "i_blocks", "i_block_size", "i_block_free", "i_path")
    for k in keys:
        if k in info:
            print(f"  {k:<13}: {info[k]}")
    try:
        ver = float(info.get("version", 0))
    except (TypeError, ValueError):
        ver = 0.0
    print(f"  {'fw gates':<13}: live帧带长度前缀/校验={ver > 2.8}  close(0x21)={ver >= 3.1}  rtPlayTimeout(0x26)={ver >= 4.1}")


def cmd_list(_args) -> int:
    found = find_ports()
    if not found:
        print("没有找到在线的屏。")
        return 1
    for f in found:
        print(f"{f['port']:<7} VID_{f['vid']}&PID_{f['pid']}  {f['instance']}  ({f['kernelDevice']})")
    return 0


def cmd_info(args) -> int:
    with Device(pick_port(args.port), dtr=args.dtr, rts=args.rts) as dev:
        info = dev.connect(light=None)
        _show_info(info)
    return 0


def cmd_light(args) -> int:
    with Device(pick_port(args.port), dtr=args.dtr, rts=args.rts) as dev:
        dev.connect()
        dev.set_light(args.value)
        time.sleep(0.2)
    print(f"背光已设为 {args.value}")
    return 0


def cmd_restart(args) -> int:
    with Device(pick_port(args.port), dtr=args.dtr, rts=args.rts) as dev:
        dev.connect()
        elapsed = dev.wait_reboot(present=_port_presence(dev.port.port))    # 发 0x01 → 立刻关串口 → 等重新枚举
    print(f"已发送重启命令(0x01)。等了 {elapsed:.1f} 秒(等端口消失 → 等它回来 → 留 3 秒余量;屏没重启的话就是 3 + 3 秒),现在可以连接了。")
    print("注意:真机上见过重启后数十秒到数分钟不应答的情况。这段时间不要反复重连;"
          "一直无应答就用管理员运行  python lcmonitor.py recover,或拔插 USB 线。")
    return 0


def cmd_recover(args) -> int:
    """屏枚举正常但不应答时的恢复手段:重启即插即用设备(需要管理员)。
    等价于设备管理器里对这个设备"禁用 → 启用",真机上用它恢复过不应答的屏。"""
    found = [f for f in find_ports() if not args.port or f["port"].upper() == args.port.upper()]
    if not found:
        sys.exit("没有找到在线的屏。若设备管理器里也没有这个 COM 口,请拔插 USB 线。")
    port = found[0]["port"]
    inst = found[0]["instance"]
    print(f"重启即插即用设备: {inst}")
    r = subprocess.run(["pnputil", "/Restart-device", inst], capture_output=True, text=True, errors="replace")
    out = (r.stdout + r.stderr).strip()
    if r.returncode != 0 or "成功" not in out and "success" not in out.lower():
        sys.exit(f"pnputil 没有成功(返回 {r.returncode}):{out}\n请用管理员身份重试,或拔插 USB 线。")
    try:
        elapsed = wait_reboot(port, timeout=30.0)       # 端口可能已经回来,也可能还要一会儿
    except TimeoutError as e:
        sys.exit(str(e))
    print(f"  设备已重启,COM 口在线(用时 {elapsed:.1f} 秒)。握手 ...")
    with Device(port, dtr=args.dtr, rts=args.rts) as dev:
        _show_info(dev.connect(timeout=20.0))
    print("屏已恢复应答。")
    return 0


def _stream(dev: Device, frames: list, fps: float, seconds: float | None, restart: bool) -> None:
    """按目标帧率循环推 frames。串口跟不上时不追帧、不积压(同一时刻最多 1 帧在途),实际帧率自然降下来。"""
    dev.start_live()
    period = 1.0 / fps
    t_start = next_t = time.monotonic()
    sent = 0
    last_report = t_start
    try:
        while seconds is None or time.monotonic() - t_start < seconds:
            for jpeg in frames:
                dev.flush()
                if dev.tx_error:
                    raise dev.tx_error
                dev.push_jpeg(jpeg)
                sent += 1
                next_t += period
                pause = next_t - time.monotonic()
                if pause > 0:
                    time.sleep(pause)
                else:
                    next_t = time.monotonic()          # 跟不上目标帧率:顺延,不追帧
                now = time.monotonic()
                if now - last_report >= 5:
                    _report(dev, sent, now - t_start)
                    last_report = now
        dev.flush()
        _report(dev, sent, time.monotonic() - t_start, final=True)
    except KeyboardInterrupt:
        print("\n中断,正在退出实时模式...")
    finally:
        try:
            dev.stop_live()
            if restart:
                dev.restart()
                elapsed = dev.wait_reboot(present=_port_presence(dev.port.port))
                print(f"已发重启命令(0x01),屏已重新枚举(用时 {elapsed:.1f} 秒)。"
                      "之后若一直不应答,别反复重连:用管理员运行  python lcmonitor.py recover(见 docs/02 §6)。")
            else:
                print("已停止推流并关闭串口(默认不发重启命令;要重启屏请加 --restart)。")
        except TimeoutError as e:
            print(f"重启命令已发,但没等到屏回来:{e}", file=sys.stderr)
        except OSError as e:
            print(f"收尾时串口出错(设备已断开?): {e}", file=sys.stderr)


def _report(dev: Device, sent: int, elapsed: float, final: bool = False) -> None:
    tag = "合计" if final else "    "
    print(f"  {tag} {elapsed:5.1f}s  已发 {sent} 帧  实际 {sent / elapsed:4.1f} fps  "
          f"{dev.bytes_sent / elapsed / 1024:6.1f} KB/s  最近一次 WriteFile {dev.port.write_secs * 1000:5.1f} ms")


def jpeg_from_image(img, quality: int, max_kb: float | None):
    return limit_jpeg(lambda q: _encode(img, q), quality, max_kb)


def demo_frames(size: tuple, count: int = 60) -> list:
    """动画测试卡(需要 Pillow):顶部方向箭头 + 弹跳小球(一周期横向一圈、纵向两圈)+ 旋转刻度 + 帧计数。
    每帧不同,用来肉眼确认画面在动、方向对不对、流畅度如何。"""
    import math
    from PIL import Image, ImageDraw, ImageFont
    w, h = size
    s = h / 480.0                                    # 按 480 高做等比缩放
    try:
        small = ImageFont.load_default(size=max(10, int(30 * s)))
    except TypeError:                                # 旧版 Pillow 没有 size 参数
        small = ImageFont.load_default()
    frames = []
    for i in range(count):
        t = i / count
        im = Image.new("RGB", size, (14, 20, 38))
        d = ImageDraw.Draw(im)
        cx = w / 2
        d.polygon([(cx, 24 * s), (cx - 55 * s, 120 * s), (cx - 25 * s, 120 * s), (cx - 25 * s, 165 * s),
                   (cx + 25 * s, 165 * s), (cx + 25 * s, 120 * s), (cx + 55 * s, 120 * s)],
                  fill=(255, 255, 255), outline=(0, 0, 0))
        d.text((cx, 172 * s), "TOP", fill=(255, 255, 255), font=small, anchor="ma", stroke_width=2, stroke_fill=(0, 0, 0))
        bx = cx + (w / 2 - 40 * s) * math.sin(2 * math.pi * t)
        by = 300 * s + 75 * s * math.cos(4 * math.pi * t)     # 只在画面中部活动,避开箭头和计数器
        r = 16 * s
        d.ellipse((bx - r, by - r, bx + r, by + r), fill=(255, 196, 0), outline=(0, 0, 0), width=2)
        a = 2 * math.pi * t - math.pi / 2            # 旋转刻度:一个周期转一圈
        d.line((cx, h - 70 * s, cx + 24 * s * math.cos(a), h - 70 * s + 24 * s * math.sin(a)), fill=(80, 220, 255), width=3)
        d.text((cx, h - 30 * s), f"{i:02d}/{count}", fill=(255, 255, 255), font=small, anchor="ma")
        frames.append(im)
    return frames


def cmd_show(args) -> int:
    with Device(pick_port(args.port), dtr=args.dtr, rts=args.rts) as dev:
        info = dev.connect(light=args.light)
        _show_info(info)
        w, h = dev.size
        profile = default_profile(args.profile)
        max_kb = args.max_kb if args.max_kb is not None else profile.get("maxSize")
        sources, frames = list(args.image), []
        if getattr(args, "animated", False):
            sources = demo_frames((w, h))
        for src in sources:
            if isinstance(src, str):
                data, q = jpeg_from_file(src, (w, h), args.quality, max_kb)
                label = os.path.basename(src)
            else:
                data, q = jpeg_from_image(src, args.quality, max_kb)
                label = "frame"
            print(f"  {label} -> {w}x{h} q={q} {len(data) / 1024:.1f} KB")
            frames.append(data)
        kind = "动画 " if getattr(args, "animated", False) else ""
        print(f"推流中: {kind}{len(frames)} 帧, {args.fps} fps, 档位 {args.profile}(单帧上限 {max_kb} KB)。Ctrl+C 退出。")
        _stream(dev, frames, args.fps, args.seconds, args.restart)
    return 0


def cmd_demo(args) -> int:
    args.animated = not args.static
    if args.animated:
        try:
            import PIL  # noqa: F401
        except ImportError:
            print("[warn] 未安装 Pillow,改用静态测试图", file=sys.stderr)
            args.animated = False
    if not args.animated:
        args.image = [os.path.join(HERE, "testpattern_480x480.jpg")]
    return cmd_show(args)


def cmd_selftest(_args) -> int:
    ok = True

    def check(name, cond):
        nonlocal ok
        ok &= bool(cond)
        print(f"  [{'ok' if cond else 'FAIL'}] {name}")

    # 1) 请求帧编码(len = payload+7,不含 cmd;校验为前面全部字节的 16 位和)
    check("getDeviceInfo  55 aa 07 00 06 0c 01", frame(Cmd.GET_INFO).hex(" ") == "55 aa 07 00 06 0c 01")
    check("setLight(90)    55 aa 08 00 03 5a 64 01", frame(Cmd.SET_LIGHT, bytes([90])).hex(" ") == "55 aa 08 00 03 5a 64 01")
    check("enterLive       55 aa 07 00 11 17 01", frame(Cmd.ENTER_LIVE).hex(" ") == "55 aa 07 00 11 17 01")
    check("motionTimeout   55 aa 09 00 15 00 0a 27 01", frame(Cmd.MOTION_TIMEOUT, bytes([0, 10])).hex(" ") == "55 aa 09 00 15 00 0a 27 01")

    # 2) 真机应答帧解码(来自官方日志,见 captured/)
    p = os.path.join(CAPTURED_DIR, "devinfo_resp.hex")
    with open(p, encoding="ascii") as f:
        raw = bytes.fromhex(f.read().strip())
    parser = FrameParser()
    parser.feed(raw)
    cmd, payload = parser.pop()
    obj = interpret(payload)
    check("应答帧 -> cmd 0x06 / JSON", cmd == 0x06 and isinstance(obj, dict))
    data = obj.get("data", {})
    check("型号/分辨率/固件", (data.get("model"), data.get("width"), data.get("height"), data.get("version"))
          == ("TXW818-ST7701S-4.0inch", 480, 480, "4.5"))
    rebuilt = frame(cmd, json.dumps(obj, separators=(",", ":")).encode())
    check("解码后重编码逐字节一致", rebuilt == raw)

    p = os.path.join(CAPTURED_DIR, "setmotion_resp.hex")
    with open(p, encoding="ascii") as f:
        raw2 = bytes.fromhex(f.read().strip())
    parser = FrameParser()
    parser.feed(raw2)
    cmd2, payload2 = parser.pop()
    check("setMotionTimeout 应答 -> 0x15 / 状态 0", cmd2 == Cmd.MOTION_TIMEOUT and interpret(payload2) == 0)

    # 3) 分片 + 噪声
    for chunk in (1, 2, 3, 7, 16, 64, 1000):
        parser = FrameParser()
        for i in range(0, len(raw), chunk):
            parser.feed(b"\x00\x11" if i == 0 else b"")     # 开头塞两个垃圾字节
            parser.feed(raw[i:i + chunk])
        check(f"分片 {chunk} 字节 + 前导噪声", parser.pop() == (0x06, payload))
    parser = FrameParser()
    parser.feed(raw[:20])
    check("半帧不产出", parser.pop() is None)
    parser.feed(raw[20:])
    check("补齐后产出", parser.pop() == (0x06, payload))

    # 4) 粘包:两帧连着来
    parser = FrameParser()
    parser.feed(raw2 + raw)
    check("粘包两帧", parser.pop() == (0x15, b"\x00") and parser.pop() == (0x06, payload))

    # 5) 实时图像帧包装
    jpeg = b"\xff\xd8" + bytes(range(256)) * 4 + b"\xff\xd9"
    lf = live_frame(jpeg)
    check("live 帧: u32le 长度前缀", lf[:4] == len(jpeg).to_bytes(4, "little") and lf[4:4 + len(jpeg)] == jpeg)
    check("live 帧: u16le 校验", lf[-2:] == (sum(lf[:-2]) & 0xFFFF).to_bytes(2, "little"))
    check("live 帧: 与独立公式一致", int.from_bytes(lf[-2:], "little") == (sum(lf[:-2]) & 0xFFFF))

    print("\n全部通过" if ok else "\n有失败项")
    return 0 if ok else 1


def main(argv=None) -> int:
    if sys.platform != "win32":
        sys.exit("本脚本只用到了 Win32 串口 API,请在 Windows 上运行。")
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="LOVINGCOOL MONITOR 串口屏协议参考实现")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出在线的屏").set_defaults(func=cmd_list)
    sub.add_parser("selftest", help="用真机抓包帧验证编解码(不需要设备)").set_defaults(func=cmd_selftest)

    def with_port(p):
        p.add_argument("--port", help="COM 口,如 COM10;只有一个屏时可省略")
        p.add_argument("--no-dtr", dest="dtr", action="store_false", help="打开时不拉高 DTR(屏需要 DTR,一般别关)")
        p.add_argument("--no-rts", dest="rts", action="store_false", help="打开时不拉高 RTS(对屏无影响)")

    p = sub.add_parser("info", help="读设备信息")
    with_port(p)
    p.set_defaults(func=cmd_info)
    p = sub.add_parser("restart", help="发送重启命令(0x01) 并等屏重新枚举(慎用,见 docs/02 §6)")
    with_port(p)
    p.set_defaults(func=cmd_restart)
    p = sub.add_parser("recover", help="屏枚举正常但不应答时:重启即插即用设备(需要管理员)")
    with_port(p)
    p.set_defaults(func=cmd_recover)

    p = sub.add_parser("light", help="设置背光")
    with_port(p)
    p.add_argument("--value", type=int, required=True, help="0~100")
    p.set_defaults(func=cmd_light)

    for name, help_text in (("show", "把图片按设定帧率推到屏上"), ("demo", "推内置测试动画(方向箭头 + 弹跳小球 + 帧计数)")):
        p = sub.add_parser(name, help=help_text)
        with_port(p)
        p.add_argument("--image", nargs="*", default=[], help="JPEG/PNG 文件,可多张轮播")
        p.add_argument("--fps", type=float, default=30.0, help="目标帧率(默认 30;链路跟不上时会自动降下来,不会积压)")
        p.add_argument("--quality", type=int, default=85, help="JPEG 质量 1~100(默认 85)")
        p.add_argument("--max-kb", type=float, default=None, help="单帧体积上限 KB(默认取档位值)")
        p.add_argument("--profile", choices=["highPerformance", "balanced", "highQuality"], default="balanced",
                       help="渲染档位(默认 balanced: 60KB/30fps)")
        p.add_argument("--seconds", type=float, default=None, help="推多少秒后自动退出")
        p.add_argument("--light", type=int, default=None, help="推流前把背光设为该值")
        p.add_argument("--restart", action="store_true",
                       help="退出时发重启命令(0x01),屏会重启并掉线约 12 秒。默认不发:重启期间占着串口会让屏之后长时间不应答,"
                            "详见 docs/02 §6")
        p.add_argument("--static", action="store_true", help="demo 专用:改推静态测试图")
        p.set_defaults(func=cmd_show)
    sub.choices["demo"].set_defaults(func=cmd_demo, image=[])
    sub.choices["show"].set_defaults(static=True)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except (OSError, TimeoutError, RuntimeError) as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
