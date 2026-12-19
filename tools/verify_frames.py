#!/usr/bin/env python3
"""Verify the 55AA frame format + 16-bit sum checksum against frames captured in the app log.

Usage: python -I verify_frames.py <main.log>
"""
import json
import re
import sys


def frame(cmd: int, payload: bytes = b"") -> bytes:
    """len = len(payload) + 7 (cmd not counted), checksum = u16 sum of all preceding bytes."""
    body = bytes([cmd]) + payload
    head = bytes([0x55, 0xAA]) + (len(payload) + 7).to_bytes(2, "little") + body
    return head + (sum(head) & 0xFFFF).to_bytes(2, "little")


def parse(buf: bytes):
    """Return (cmd, payload, ok, consumed) if buf starts with a valid frame."""
    if len(buf) < 7 or buf[0:2] != b"\x55\xAA":
        return None
    total = int.from_bytes(buf[2:4], "little")
    if len(buf) < total:
        return None
    fr = buf[:total]
    return fr[4], fr[5:total - 2], (sum(fr[:-2]) & 0xFFFF) == int.from_bytes(fr[-2:], "little"), total


def main():
    log = sys.argv[1]
    rx = re.compile(r"ComfirmStr:\s*([0-9A-Fa-f]+)\s+([0-9A-Fa-f]+)")
    rx_chunk = re.compile(r"收到新数据chunk:\s*([0-9A-Fa-f]+)")
    rx_tx = re.compile(r"sendData:\s*(\d+)")
    stats = {"frames": 0, "ok": 0, "bad": 0}
    kinds = {}
    with open(log, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    for line in lines:
        m = rx.search(line)
        if not m:
            m = rx_chunk.search(line)
            if not m:
                continue
            req = None
            raw = m.group(1)
        else:
            req = int(m.group(1))
            raw = m.group(2)
        r = parse(bytes.fromhex(raw))
        if not r:
            continue
        cmd, payload, ok, _ = r
        stats["frames"] += 1
        stats["ok" if ok else "bad"] += 1
        try:
            text = payload.decode("utf-8")
            is_json = text.startswith("{")
        except UnicodeDecodeError:
            text, is_json = payload.hex(), False
        key = (req, cmd, "json" if is_json else payload.hex(), ok)
        kinds[key] = kinds.get(key, 0) + 1
    print("frames seen in log:", stats)
    print("\nreq_cmd -> resp_cmd : payload : checksum_ok : count")
    for (req, cmd, text, ok), n in sorted(kinds.items(), key=lambda kv: (kv[0][0] if kv[0][0] is not None else -1, kv[0][1])):
        t = text if len(text) <= 110 else text[:110] + "..."
        req_s = "raw-chunk" if req is None else f"0x{req:02X}"
        print(f"{req_s:>9} -> 0x{cmd:02X} : {t} : {ok} : x{n}")

    # Round-trip: rebuild the exact request bytes the app would send and show them.
    print("\n=== request frames rebuilt from the reverse-engineered encoder ===")
    demos = [
        ("restart", frame(0x01)),
        ("setLight(90)", frame(0x03, bytes([90]))),
        ("getDeviceInfo", frame(0x06)),
        ("enterLive / keepalive", frame(0x11)),
        ("setMotionTimeout [0,10]", frame(0x15, bytes([0, 10]))),
        ("setRegion ''", frame(0x20, b"")),
        ("close (fw>=3.1)", frame(0x21)),
        ("setRealTimePlayTimeout [10]", frame(0x26, bytes([10]))),
        ("setMotionBeforeOffScreen [0,0]", frame(0x14, bytes([0, 0]))),
    ]
    for name, b in demos:
        print(f"{name:<30} {b.hex(' ')}")

    # Live-mode frame wrapper (fw > 2.8): u32 LE length + JPEG + u16 LE sum.
    jpeg = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffdb004300" + "10" * 60 + "ffd9")
    wrapped = len(jpeg).to_bytes(4, "little") + jpeg
    wrapped += (sum(wrapped) & 0xFFFF).to_bytes(2, "little")
    print(f"\nlive frame wrapper (len={len(jpeg)}): head={wrapped[:6].hex(' ')} ... tail={wrapped[-4:].hex(' ')}")

    # The JSON the device returned for cmd 06 on the user's unit.
    info = json.loads('{"cmd":"info","data":{"uid":"045868142D47","width":480,"height":480,"diplay_on":true,'
                      '"brightness":100,"i_blocks":4096,"i_block_size":2048,"i_block_free":63979,"i_path":"",'
                      '"model":"TXW818-ST7701S-4.0inch","version":"4.5","shape":"0BB1","region":"","angle":270}}')
    built = frame(0x06, json.dumps(info, separators=(",", ":")).encode())
    # compare against the last real 0x06 response actually captured in the log
    captured = None
    with open(log, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = re.search(r"收到新数据chunk:\s*([0-9A-Fa-f]+)", line)
            if m and m.group(1).lower().startswith("55aa"):
                captured = bytes.fromhex(m.group(1))
    print("\nrebuilt getDeviceInfo response:", built.hex())
    print("identical to captured frame :", built == captured)


if __name__ == "__main__":
    main()
