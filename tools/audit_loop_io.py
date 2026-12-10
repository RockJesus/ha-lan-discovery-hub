#!/usr/bin/env python3
"""Fail the build if blocking IO sneaks back into the event loop.

Home Assistant only tells you about a blocking call *after* it has already
stalled your loop and kicked every websocket client with
"No PONG received" — the traceback arrives too late to be useful. So the rule
is enforced statically instead: every synchronous filesystem, network or
socket call has to live in a function that this file declares executor-only.

Run it before every release:

    python3 tools/audit_loop_io.py
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "custom_components" / "lan_discovery_hub"

# Call names that block the event loop when executed on it.
BLOCKING_ATTRS = {
    "read_text",
    "read_bytes",
    "write_text",
    "write_bytes",
    "iterdir",
    "glob",
    "rglob",
    "scandir",
    "listdir",
    "urlopen",
    "connect",
    "connect_ex",
    "getaddrinfo",
}
# Bare function calls that read or touch the filesystem.
BLOCKING_NAMES = {"open"}

# (file, function) -> why it is allowed to block. Each of these must be called
# through hass.async_add_executor_job (or be self-guarded), never awaited.
ALLOWED: dict[tuple[str, str], str] = {
    ("matcher.py", "_load_json"): "只从 _read_maps 调用，_read_maps 走 executor",
    ("matcher.py", "_scan_installed"): "async_load_installed → async_add_executor_job",
    ("registry.py", "vendor_for_mac"): "有 get_running_loop() 守卫，循环内直接返回 None",
    ("catalog.py", "_download"): "IntegrationCatalog.async_load → async_add_executor_job",
    ("scanners/probe.py", "local_ipv4"): "hub 内经 async_add_executor_job 调用",
    ("scanners/probe.py", "read_arp_cache"): "_async_collect_arp → async_add_executor_job",
    ("scanners/serial.py", "usb_inventory"): "只从 snapshot 调用，snapshot 走 executor",
    ("scanners/serial.py", "snapshot"): "_async_collect_serial → async_add_executor_job",
}

# Socket bind() on a fresh UDP socket is a fast syscall the loop itself relies
# on; HA does not flag it. Kept visible so the decision is written down.
IGNORED_ATTRS = {"bind", "setsockopt"}


class Visitor(ast.NodeVisitor):
    """Collect blocking calls together with their enclosing function."""

    def __init__(self, filename: str) -> None:
        self.filename = filename
        self.stack: list[str] = []
        self.found: list[tuple[str, int, str]] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
        name = ""
        func = node.func
        if isinstance(func, ast.Attribute):
            name = func.attr
            blocking = name in BLOCKING_ATTRS
        elif isinstance(func, ast.Name):
            name = func.id
            blocking = name in BLOCKING_NAMES
        else:
            blocking = False
        if blocking:
            owner = self.stack[-1] if self.stack else "<module>"
            self.found.append((owner, node.lineno, name))
        self.generic_visit(node)


def main() -> int:
    """Return 0 when every blocking call is provably off the loop."""
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()

    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(PACKAGE).as_posix()
        visitor = Visitor(relative)
        visitor.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        for owner, lineno, name in visitor.found:
            key = (relative, owner)
            seen.add(key)
            if key in ALLOWED:
                continue
            problems.append(f"{relative}:{lineno} {owner}() 调用 {name}()")

    stale = [f"{f} {fn}" for f, fn in ALLOWED if (f, fn) not in seen]

    if problems:
        print("事件循环里存在同步 IO：")
        for line in problems:
            print("  FAIL", line)
    if stale:
        print("以下白名单条目已失效，请清理：")
        for line in stale:
            print("  STALE", line)

    if problems or stale:
        return 1
    print(f"OK: 同步 IO 全部位于 executor，白名单 {len(ALLOWED)} 条仍有效")
    return 0


if __name__ == "__main__":
    sys.exit(main())