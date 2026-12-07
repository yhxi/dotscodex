#!/usr/bin/python3
"""Adapt the shared Codex runner to the mobile service's read-only checkout."""

import os
import sys


def mobile_args(arguments):
    args = list(arguments)
    if args and args[0] == "exec" and "--sandbox" in args:
        sandbox = args.index("--sandbox") + 1
        if sandbox < len(args) and args[sandbox] == "workspace-write":
            args[sandbox] = "read-only"
    return args


if __name__ == "__main__":
    codex = os.environ.get("MOBILE_CODEX_CLI", "/usr/local/bin/codex")
    os.execv(codex, [codex, *mobile_args(sys.argv[1:])])
