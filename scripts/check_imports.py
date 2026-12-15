#!/usr/bin/env python3
"""Fail on any import outside the standard library and the allowlist below.

Run by `make lint`. The counterpart of golangci-lint's depguard: a new
dependency needs the user's OK, and then an entry here in the same change.
"""

import ast
import subprocess
import sys

# The third-party modules this project may import, each with why.
ALLOWED = {
    "gateway",  # Hermes Agent's gateway: the host that loads this plugin
}


def main() -> int:
    # git from PATH, the same one make and the hooks run.
    files = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.py"],  # noqa: S607 - a dev tool, run in the checkout
        capture_output=True,
        check=True,
        text=True,
    ).stdout.split("\0")
    files = [f for f in files if f]
    # The project's own modules and packages, imported by name from tests.
    local = {f.rsplit("/", 1)[-1].removesuffix(".py") for f in files}
    local |= {part for f in files for part in f.split("/")[:-1]}
    ok = set(sys.stdlib_module_names) | ALLOWED | local
    bad = 0
    for path in files:
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                if name.split(".")[0] not in ok:
                    print(f"{path}:{node.lineno}: import {name} is not stdlib or allowed", file=sys.stderr)
                    bad += 1
    if bad:
        print("check-imports: add a dependency only with the user's OK, then to ALLOWED", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
