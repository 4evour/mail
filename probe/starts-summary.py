#!/usr/bin/env python3
"""Medians and ranges of the paired starts, and each side against the base."""
import csv
import statistics
import sys

rows = [row for row in csv.DictReader(open(sys.argv[1]), delimiter="\t") if not row["side"].startswith("warm")]
sides = {}
for row in rows:
    try:
        values = (int(row["total_ms"]), int(row["pss_kb"]))
    except (TypeError, ValueError):
        print("unreadable row:", row)
        continue
    sides.setdefault(row["side"], {})[row["round"]] = values
for side, rounds in sides.items():
    for index, name in ((0, "start ms"), (1, "PSS KiB")):
        values = [value[index] for value in rounds.values()]
        print(f"{side:9} {name}: median {statistics.median(values):.0f}, "
              f"{min(values)} to {max(values)}, n={len(values)}")
base = sides.get("base", {})
for side in ("own", "material"):
    for index, name in ((0, "start ms"), (1, "PSS KiB")):
        differences = [sides[side][key][index] - base[key][index]
                       for key in sides.get(side, {}) if key in base]
        if differences:
            print(f"{side:9} minus base, {name}: median {statistics.median(differences):+.0f}, "
                  f"{min(differences):+d} to {max(differences):+d}, n={len(differences)}")
