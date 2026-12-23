"""Sandbox entrypoint for predicted-stocks-week-01 (Northstar Quality Momentum).

The make.fun sandbox runs this file twice in a network-isolated container and
compares /output/PREDICTED.json byte-for-byte between runs. The live trading
bot itself runs on the entrant's own infrastructure (see bot.py); nothing here
trades. This entrypoint only copies the bind receipt PREDICTED.json from the
repository mount (/bot/PREDICTED.json) to the output directory
(/output/PREDICTED.json), preserving its bytes exactly.

Fallbacks keep the same behaviour runnable locally: if /bot/PREDICTED.json is
absent, the PREDICTED.json beside this file is used; if /output does not exist
and cannot be created, ./output next to the working directory is used.
Standard library only.
"""

import os
import shutil
import sys


def source_path():
    """Return the first existing PREDICTED.json candidate, or None."""
    candidates = [
        "/bot/PREDICTED.json",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "PREDICTED.json"),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def output_path():
    """Return the destination path, preferring /output when usable."""
    if os.path.isdir("/output") or os.access("/", os.W_OK):
        return "/output/PREDICTED.json"
    return os.path.join(os.getcwd(), "output", "PREDICTED.json")


def main():
    src = source_path()
    if src is None:
        print("PREDICTED.json not found in /bot or beside main.py", file=sys.stderr)
        return 1
    dst = output_path()
    dst_dir = os.path.dirname(dst)
    os.makedirs(dst_dir, exist_ok=True)
    # Copy through a temp file in the destination directory and rename, so a
    # crash mid-copy never leaves a truncated PREDICTED.json behind; then
    # verify the byte count matches the source exactly.
    tmp = os.path.join(dst_dir, ".PREDICTED.json.tmp")
    shutil.copyfile(src, tmp)
    if os.path.getsize(tmp) != os.path.getsize(src):
        os.unlink(tmp)
        print("copy size mismatch; refusing to publish output", file=sys.stderr)
        return 1
    os.replace(tmp, dst)
    print(f"copied {src} -> {dst} ({os.path.getsize(dst)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
