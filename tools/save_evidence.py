#!/usr/bin/env python3
"""Save protocol evidence from the app's electron-log main.log into the evidence folder.

Usage: python -I save_evidence.py <main.log> <out_dir>
Writes:
  devinfo_resp.hex      full 55AA frame the device answered to cmd 0x06 (getDeviceInfo)
  setmotion_resp.hex    frame answered to cmd 0x15
  session.txt           one complete connect session, in order (long hex trimmed)
"""
import os
import re
import sys


def main():
    log, out = sys.argv[1], sys.argv[2]
    os.makedirs(out, exist_ok=True)
    with open(log, "r", encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()

    chunks = [m.group(1) for l in lines if (m := re.search(r"收到新数据chunk:\s*([0-9A-Fa-f]+)", l))]
    # line shape: "... [info]  21 ComfirmStr: 00 55aa080015001c01"  -> decimal cmd, payload, full frame
    conf = [m.groups() for l in lines if (m := re.search(r"(\d+) ComfirmStr:\s*([0-9A-Fa-f]+)\s+([0-9A-Fa-f]+)", l))]

    devinfo = [c for c in chunks if c.lower().startswith("55aa")][-1]
    with open(os.path.join(out, "devinfo_resp.hex"), "w", encoding="ascii") as f:
        f.write(devinfo.lower() + "\n")
    # the app logs the request cmd as a decimal number ("21" == 0x15)
    setmotion = [frame for cmd, _payload, frame in conf if int(cmd) == 0x15][-1]
    with open(os.path.join(out, "setmotion_resp.hex"), "w", encoding="ascii") as f:
        f.write(setmotion.lower() + "\n")

    # one full connect session: from the last "设备插入" up to the first live keep-alive
    starts = [i for i, l in enumerate(lines) if "设备插入" in l]
    s = starts[-1]
    e = next((i for i in range(s, len(lines)) if "sendData: 17" in lines[i]), len(lines) - 1)
    with open(os.path.join(out, "session.txt"), "w", encoding="utf-8") as f:
        f.write("# one complete connect session of the official app (LOVINGCOOL MONITOR v2.3.50),\n"
                "# copied verbatim from %APPDATA%\\LOVINGCOOL_MONITOR_INTERNAL\\logs\\main.log\n"
                "# ('ComfirmStr' is the app's own typo for the request cmd number + raw response hex)\n")
        for l in lines[s:e + 1]:
            f.write(re.sub(r"([0-9A-Fa-f]{64})[0-9A-Fa-f]{16,}", r"\1...", l) + "\n")
    print("devinfo frame bytes :", len(devinfo) // 2)
    print("setmotion frame     :", setmotion)
    print("session lines       :", e + 1 - s)


if __name__ == "__main__":
    main()
