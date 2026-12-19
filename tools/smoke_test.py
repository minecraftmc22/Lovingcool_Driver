#!/usr/bin/env python3
"""Loopback smoke test for reference/lcmonitor.py without any hardware.

Replaces the Win32 serial port with an in-memory fake that also plays the real
captured getDeviceInfo response, then runs the full connect() sequence, both
stream-exit paths (with and without restart), wait_reboot() and the recover
command, and finally re-parses everything that "went out on the wire".

Usage: python -I smoke_test.py      (takes about 15 seconds; most of it is the deliberate settle time)
"""
import argparse
import contextlib
import importlib.util
import io
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REF = os.path.join(os.path.dirname(HERE), "reference")
spec = importlib.util.spec_from_file_location("lcm", os.path.join(REF, "lcmonitor.py"))
lcm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lcm)

DEVINFO = bytes.fromhex(open(os.path.join(REF, "captured", "devinfo_resp.hex"), encoding="ascii").read().strip())
assert len(DEVINFO) == 267


class FakePort:
    """Records writes; answers known requests with the same frames the real device sent.

    purge_rx() deliberately does NOT clear the replies: like the real driver buffer, replies to
    wait=False commands (keepalive 0x11, backlight, 0x26) pile up unread, and command() must skip them.
    """
    def __init__(self, *a, **k):
        self.port, self.is_open, self.write_secs, self.out, self.rx = "COMX", False, 0.0, bytearray(), bytearray()
        self.stale_before_restart = None

    def open(self): self.is_open = True
    def close(self): self.is_open = False
    def purge_rx(self, quiet=0.03): return b""
    def write(self, data):
        if data == lcm.frame(lcm.Cmd.RESTART) and self.stale_before_restart is None:
            self.stale_before_restart = len(self.rx)      # unread replies sitting in the buffer at that moment
        self.out += data
        time.sleep(len(data) / 400_000.0)                  # pretend the link does ~400 KB/s
        self.write_secs = len(data) / 400_000.0
        if data == lcm.frame(lcm.Cmd.GET_INFO):
            self.rx += DEVINFO                             # exactly as captured from the real device
        elif data[:2] == lcm.SYNC and len(data) >= 7:
            self.rx += lcm.frame(data[4], b"\x00")         # every other command: status OK

    def read(self):
        chunk, self.rx = bytes(self.rx[:37]), self.rx[37:]  # deliver in awkward 37-byte pieces
        return chunk


lcm.SerialPort = FakePort
# fake "is the COM port present" for wait_reboot(): present, gone, back (no registry access).
# It also records whether the serial port was still open at each poll: it must already be closed.
_seq = iter([True, True, False, False, True])
state = {"dev": None, "open_while_waiting": [], "seen": []}


def _fake_presence(_port):
    def present():
        state["open_while_waiting"].append(state["dev"].port.is_open)
        value = next(_seq, True)
        state["seen"].append(value)
        return value
    return present


lcm._port_presence = _fake_presence
ok = True


def check(name, cond):
    global ok
    ok &= bool(cond)
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")


dev = lcm.Device("COMX")
state["dev"] = dev
info = dev.connect(light=80)
check("connect(): getDeviceInfo 解析出真机数据", (info["model"], info["width"], info["height"], info["version"])
      == ("TXW818-ST7701S-4.0inch", 480, 480, "4.5"))
check("connect(): fw >= 2.8 发了 setMotionTimeout 且应答 OK", dev.info and True)

wire = bytes(dev.port.out)
expect_head = (b"\xff\xd9\xff\xd9" + b"\x00\x00\x00\x00" + lcm.frame(lcm.Cmd.GET_INFO)
               + lcm.frame(lcm.Cmd.MOTION_TIMEOUT, bytes([0, 10])) + lcm.frame(lcm.Cmd.RT_PLAY_TIMEOUT, bytes([10]))
               + lcm.frame(lcm.Cmd.SET_LIGHT, bytes([80])))
check("connect(): 上线字节与官方连接序列一致", wire == expect_head)


def run_stream(jpeg, seconds, restart):
    """Stream once and return (bytes on the wire, measured fps, KB/s)."""
    dev.port.out.clear()
    dev.bytes_sent = 0
    log = io.StringIO()
    with contextlib.redirect_stdout(log):          # take the throughput numbers from the stream's own final report
        lcm._stream(dev, [jpeg], fps=30, seconds=seconds, restart=restart)
    text = log.getvalue()
    m = re.search(r"合计\s+([\d.]+)s\s+已发 (\d+) 帧\s+实际 ([\d.]+) fps\s+([\d.]+) KB/s", text)
    assert m, text
    return bytes(dev.port.out), float(m.group(3)), float(m.group(4)), text


def parse_wire(out, jpeg):
    """Split what went out on the wire into (live frames, command codes, end markers)."""
    i = live = other = 0
    cmds = []
    while i < len(out):
        if out[i:i + 2] == lcm.SYNC:
            n = int.from_bytes(out[i + 2:i + 4], "little")
            fr = out[i:i + n]
            assert (sum(fr[:-2]) & 0xFFFF) == int.from_bytes(fr[-2:], "little"), "command frame checksum"
            cmds.append(fr[4])
            i += n
        elif out[i:i + 4] == b"\xff\xd9\xff\xd9":
            other += 1
            i += 4
        else:
            n = int.from_bytes(out[i:i + 4], "little")
            assert 0 < n <= len(jpeg) and i + 6 + n <= len(out), "unparseable live frame"
            head_and_jpeg = out[i:i + 4 + n]
            checksum = out[i + 4 + n:i + 6 + n]
            assert (sum(head_and_jpeg) & 0xFFFF) == int.from_bytes(checksum, "little"), "live frame checksum"
            assert head_and_jpeg[4:] == jpeg, "payload is not the JPEG we pushed"
            live += 1
            i += 4 + n + 2
    assert i == len(out), "trailing garbage on the wire"
    return live, cmds, other


jpeg = lcm.jpeg_from_file(os.path.join(REF, "testpattern_480x480.jpg"), (480, 480), 85, 60)[0]

# --- path 1: --restart (opt-in) -------------------------------------------------------------------------
out, fps_measured, kbs, text = run_stream(jpeg, 2.0, restart=True)
live, cmds, other = parse_wire(out, jpeg)
check("推流 2 秒后线上只有合法的图像帧 / 命令帧 / 结束标记", other == 1)
check("每帧图像完整且校验正确", live > 0)
ka = cmds.count(lcm.Cmd.ENTER_LIVE)
check(f"保活:命令序列 {['0x%02x' % c for c in cmds]}(进入实时模式,2 秒后按 1.5 s 周期保活,最后 restart)",
      cmds[0] == lcm.Cmd.ENTER_LIVE and 1 <= ka <= 3 and all(c == lcm.Cmd.ENTER_LIVE for c in cmds[:-1]))
check(f"模拟 400 KB/s 链路:目标 30 fps,实际 {fps_measured:.1f} fps、{kbs:.0f} KB/s(被链路限制,且不积压)",
      330 < kbs < 420 and 22 <= live <= 30)
check("收尾:结束标记 + restart(0x01)且收到 OK", out.endswith(b"\xff\xd9\xff\xd9" + lcm.frame(lcm.Cmd.RESTART)))
stale = dev.port.stale_before_restart or 0
check(f"收尾时驱动里积压着 {stale} 字节旧应答(保活 0x11 / 背光 0x03 / 0x26 的应答没人读),"
      "command() 按命令码跳过它们才等到 0x01 的应答", stale > 0 and cmds[-1] == lcm.Cmd.RESTART)
seen = "".join("1" if v else "0" for v in state["seen"])
check(f"restart 后等重新枚举:看到的端口状态序列 {seen}(在 → 消失 → 回来),"
      f"轮询 {len(state['open_while_waiting'])} 次每次串口都已经是关着的",
      seen == "110011" and not any(state["open_while_waiting"]))
check("wait_reboot 返回后串口仍是关着的", not dev.port.is_open)

# --- path 2: default, no restart -------------------------------------------------------------------------
dev.connect(light=None)
out, _, _, text = run_stream(jpeg, 1.0, restart=False)
live, cmds, other = parse_wire(out, jpeg)
check(f"默认收尾(不加 --restart):结束标记 1 个、线上没有 0x01(命令序列 {['0x%02x' % c for c in cmds]})",
      other == 1 and lcm.Cmd.RESTART not in cmds and out.endswith(b"\xff\xd9\xff\xd9"))
check("默认收尾的提示语说明了默认不发重启", "默认不发重启命令" in text)
dev.close()
check("close() 后端口已关闭且写线程退出", not dev.port.is_open and not dev._tx_thread.is_alive())

# --- wait_reboot(): the port never comes back -----------------------------------------------------------
try:
    lcm.wait_reboot("COMX", present=lambda: False, timeout=0.3, settle=0.0)
    check("COM 口一直不回来:wait_reboot() 抛 TimeoutError,而不是假装成功", False)
except TimeoutError:
    check("COM 口一直不回来:wait_reboot() 抛 TimeoutError,而不是假装成功", True)

# --- recover: pnputil restart of the PnP device, then handshake ------------------------------------------
calls = []


class _FakePnputil:
    returncode, stdout, stderr = 0, "Microsoft PnP 实用程序\n正在重启设备实例...\n已成功重新启动设备实例。\n", ""


lcm.subprocess.run = lambda cmd, **k: (calls.append(list(cmd)), _FakePnputil())[1]
lcm.find_ports = lambda whitelist=None: [{"port": "COMX", "vid": "33C3", "pid": "7791",
                                          "instance": "USB\\VID_33C3&PID_7791\\TEST0001", "kernelDevice": "\\Device\\USBSER000"}]
_seq = iter([False, False, True])                   # port gone (being restarted), then back
state["open_while_waiting"].clear()
state["seen"].clear()
log = io.StringIO()
with contextlib.redirect_stdout(log):
    rc = lcm.cmd_recover(argparse.Namespace(port=None, dtr=True, rts=True))
check("recover:对屏的设备实例执行 pnputil /Restart-device", calls == [["pnputil", "/Restart-device", "USB\\VID_33C3&PID_7791\\TEST0001"]])
check(f"recover:等 COM 口 回来(看到 {''.join('1' if v else '0' for v in state['seen'])},期间不碰串口)再握手,报告恢复",
      rc == 0 and "屏已恢复应答" in log.getvalue() and "".join("1" if v else "0" for v in state["seen"]) == "0011"
      and not any(state["open_while_waiting"]))

calls.clear()


class _FakePnputilDenied:
    returncode, stdout, stderr = 259, "", "拒绝访问。"


lcm.subprocess.run = lambda cmd, **k: (calls.append(list(cmd)), _FakePnputilDenied())[1]
try:
    with contextlib.redirect_stdout(io.StringIO()):
        lcm.cmd_recover(argparse.Namespace(port=None, dtr=True, rts=True))
    check("recover:pnputil 失败(没管理员权限)时明确报错,不去握手", False)
except SystemExit as e:
    check("recover:pnputil 失败(没管理员权限)时明确报错,不去握手", "管理员" in str(e))

print("\n全部通过" if ok else "\n有失败项")
sys.exit(0 if ok else 1)
