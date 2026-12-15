#!/usr/bin/env python3
"""Print the project's version or, given one, write it.

The one place that knows where the version lives. The Makefile and the
release workflow read it; `make release-*` writes it, then commits and tags.
"""

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
# The file and line that hold the version, and how to write that line.
FILE = ROOT / "zulip" / "plugin.yaml"
LINE = re.compile(r"^version: *(?P<v>\S+) *$", re.MULTILINE)
FORMAT = "version: {}"

SEMVER = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$")


def main(argv: list[str]) -> int:
    text = FILE.read_text(encoding="utf-8")
    found = [m.group("v") for m in LINE.finditer(text)]
    if len(found) != 1:
        print(f"version: expected one version line in {FILE}, found {len(found)}", file=sys.stderr)
        return 1
    if not argv:
        print(found[0])
        return 0
    new = argv[0].removeprefix("v")
    if not SEMVER.match(new):
        print(f"version: not X.Y.Z: {argv[0]!r}", file=sys.stderr)
        return 1
    FILE.write_text(LINE.sub(lambda _: FORMAT.format(new), text, count=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
