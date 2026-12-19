#!/usr/bin/env python3
"""Pull protocol-relevant lines out of an electron-log main.log (read-only).

Usage: python -I extract_log.py <main.log> [--last N]
"""
import re
import sys

PATTERNS = [
    ("chunk", re.compile(r"收到新数据chunk")),
    ("confirm", re.compile(r"ComfirmStr")),
    ("result", re.compile(r"Result data")),
    ("send", re.compile(r"\bsendData")),
    ("value", re.compile(r"\bvalue:")),
    ("bind", re.compile(r"\bbind .* -> ")),
    ("devinfo", re.compile(r"getDeviceInfo result")),
]


def main():
    path = sys.argv[1]
    last = int(sys.argv[sys.argv.index("--last") + 1]) if "--last" in sys.argv else 6
    buckets = {k: [] for k, _ in PATTERNS}
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.rstrip("\r\n")
            for key, rx in PATTERNS:
                if rx.search(line):
                    buckets[key].append(line)
                    break
    for key, lines in buckets.items():
        print(f"\n===== {key}  ({len(lines)} lines, showing last {min(last, len(lines))}) =====")
        for line in lines[-last:]:
            # strip the electron-log timestamp prefix for readability
            print(line)
    # unique payload shapes for the framed responses
    print("\n===== unique response frames (ComfirmStr payload hex -> ascii) =====")
    seen = {}
    for line in buckets["confirm"]:
        m = re.search(r"ComfirmStr:\s*([0-9A-Fa-f]+)\s+([0-9A-Fa-f]+)", line)
        if not m:
            continue
        code, frame = m.group(1), m.group(2)
        try:
            payload = bytes.fromhex(frame)[5:-2].decode("utf-8", "replace")
        except ValueError:
            payload = "?"
        seen.setdefault((code, payload), 0)
        seen[(code, payload)] += 1
    for (code, payload), n in sorted(seen.items(), key=lambda kv: -kv[1])[:25]:
        print(f"x{n:<4} cmd=0x{code}  payload={payload}")


if __name__ == "__main__":
    main()
