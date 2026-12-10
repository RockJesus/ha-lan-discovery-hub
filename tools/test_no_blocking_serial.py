"""Pruning must not walk /dev or /sys from the event loop.

``SerialScanner.snapshot()`` reads ``/dev/serial/by-id`` and every
``/sys/bus/usb/devices/*/`` descriptor file. It is only ever awaited through
``hass.async_add_executor_job``, but pruning used to call ``active_keys()``,
which rebuilt the whole snapshot again — on the loop, once per scan, with HA
pointing at the traceback after the fact.

This test pins the contract: once a snapshot has been taken, ``active_keys()``
answers from memory and never touches a path again.
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
import tempfile
import types

ROOT = pathlib.Path(__file__).resolve().parents[1] / "custom_components"
sys.path.insert(0, str(ROOT))

for name in ("homeassistant", "homeassistant.core", "homeassistant.helpers"):
    sys.modules.setdefault(name, types.ModuleType(name))
pkg = types.ModuleType("lan_discovery_hub")
pkg.__path__ = [str(ROOT / "lan_discovery_hub")]
sys.modules["lan_discovery_hub"] = pkg
scanners_pkg = types.ModuleType("lan_discovery_hub.scanners")
scanners_pkg.__path__ = [str(ROOT / "lan_discovery_hub" / "scanners")]
sys.modules["lan_discovery_hub.scanners"] = scanners_pkg

from lan_discovery_hub.scanners import serial as s  # noqa: E402


class FakeHass:
    """Just enough Home Assistant for the serial scanner."""

    class config:
        language = "zh-Hans"

        class config_entries:  # noqa: D106 - only the name is probed
            @staticmethod
            def async_entries(_domain):
                return []

    async def async_add_executor_job(self, func, *args):
        return await asyncio.to_thread(func, *args)


async def _observe(_observation) -> None:
    return None


def main() -> int:
    tmp = pathlib.Path(tempfile.mkdtemp())
    by_id = tmp / "by-id"
    usb = tmp / "usb"
    by_id.mkdir()
    usb.mkdir()
    (usb / "1-1").mkdir()
    (usb / "1-1" / "idVendor").write_text("10c4", encoding="utf-8")
    (usb / "1-1" / "idProduct").write_text("ea60", encoding="utf-8")
    (usb / "1-1" / "manufacturer").write_text("ITead", encoding="utf-8")
    (usb / "1-1" / "product").write_text("Sonoff Zigbee 3.0 USB Dongle Plus", encoding="utf-8")
    (by_id / "usb-ITead_Sonoff_Zigbee_3.0_USB_Dongle_Plus_1e2f-if00-port0").touch()

    s.BY_ID_DIR = by_id
    s.USB_DIR = usb

    scanner = s.SerialScanner(FakeHass(), _observe)
    scanner.available = True

    observations = asyncio.run(_in_thread(scanner))
    if not observations:
        print("FAIL 夹具没产出任何串口观测")
        return 1

    original_iterdir = pathlib.Path.iterdir
    original_read_text = pathlib.Path.read_text

    def boom(*_args, **_kwargs):
        raise AssertionError("active_keys() 在事件循环里读了文件")

    keys_before = scanner.active_keys()
    pathlib.Path.iterdir = boom
    pathlib.Path.read_text = boom
    try:
        keys = scanner.active_keys()
        pathlib.Path.glob = boom
        keys_again = scanner.active_keys()
    finally:
        pathlib.Path.iterdir = original_iterdir
        pathlib.Path.read_text = original_read_text

    if not keys or keys != keys_before or keys_again != keys_before:
        print(f"FAIL 缓存不一致: before={keys_before} keys={keys} again={keys_again}")
        return 1

    print(f"OK: active_keys() 纯内存返回 {len(keys)} 个键，未读文件系统")
    return 0


async def _in_thread(scanner: s.SerialScanner):
    """Take the snapshot the way the hub does, off the loop."""
    return await asyncio.to_thread(scanner.snapshot)


if __name__ == "__main__":
    sys.exit(main())