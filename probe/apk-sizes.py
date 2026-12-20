#!/usr/bin/env python3
"""Print a package's size and what each native library takes in it."""
import os
import sys
import zipfile

path = sys.argv[1]
print(f"{os.path.getsize(path):>12} bytes  {os.path.basename(path)}")
with zipfile.ZipFile(path) as archive:
    packed = unpacked = 0
    for info in sorted(archive.infolist(), key=lambda item: item.filename):
        if info.filename.startswith("lib/") and info.filename.endswith(".so"):
            packed += info.compress_size
            unpacked += info.file_size
            print(f"{info.compress_size:>12} packed {info.file_size:>12} unpacked  {info.filename}")
    print(f"{packed:>12} packed {unpacked:>12} unpacked  all libraries")
