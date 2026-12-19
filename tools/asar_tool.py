#!/usr/bin/env python3
"""Minimal Electron asar reader (list / extract) with no third-party deps.

Usage:
  python -I asar_tool.py list   <app.asar> [max_depth]
  python -I asar_tool.py extract <app.asar> <out_dir> [prefix_filter]
"""
import json
import os
import struct
import sys


def read_header(path):
    with open(path, "rb") as f:
        f.seek(0)
        # pickle: [u32 size=4][u32 header_pickle_size][u32 str_field_size][u32 json_len][json][pad]
        _, header_pickle_size, _, json_len = struct.unpack("<IIII", f.read(16))
        header = json.loads(f.read(json_len).decode("utf-8"))
    data_start = 8 + header_pickle_size
    return header, data_start


def walk(node, prefix=""):
    """Yield (relpath, entry) for every file below node."""
    for name, child in node.get("files", {}).items():
        rel = prefix + name
        if "files" in child:
            yield from walk(child, rel + "/")
        else:
            yield rel, child


def cmd_list(path, max_depth=3):
    header, data_start = read_header(path)
    total = 0
    unpacked = 0
    for rel, ent in walk(header):
        size = int(ent.get("size", 0))
        if ent.get("unpacked"):
            unpacked += size
            continue
        total += size
        depth = rel.count("/")
        if depth < max_depth:
            flags = "".join(k[0] for k in ("unpacked", "executable", "link") if ent.get(k))
            print(f"{size:>12}  {flags:<3} {rel}")
    print(f"\ndata_start=0x{data_start:x}  packed_total={total}  unpacked_total={unpacked}")


def cmd_extract(path, out_dir, prefix_filter=None):
    header, data_start = read_header(path)
    n = 0
    skipped = 0
    with open(path, "rb") as f:
        for rel, ent in walk(header):
            if ent.get("unpacked") or ent.get("link"):
                skipped += 1
                continue
            if prefix_filter and not rel.startswith(prefix_filter):
                skipped += 1
                continue
            dest = os.path.join(out_dir, *rel.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            size = int(ent["size"])
            if size:
                f.seek(data_start + int(ent["offset"]))
                with open(dest, "wb") as o:
                    remaining = size
                    while remaining:
                        chunk = f.read(min(1 << 20, remaining))
                        if not chunk:
                            raise IOError(f"short read for {rel}")
                        o.write(chunk)
                        remaining -= len(chunk)
            else:
                open(dest, "wb").close()
            n += 1
    print(f"extracted={n} skipped={skipped} -> {out_dir}")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    if sys.argv[1] == "list":
        cmd_list(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 3)
    elif sys.argv[1] == "extract":
        cmd_extract(sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else None)
    else:
        print(__doc__)
        sys.exit(1)
