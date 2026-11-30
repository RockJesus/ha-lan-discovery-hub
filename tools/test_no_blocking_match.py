"""Matching must never touch the filesystem.

HA logs every in-loop ``Path.read_text`` with a traceback and stalls every
client while it runs. This test fails if the matcher reads a file from the
event loop, even on the first call after a fresh start.
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
import types

ROOT = pathlib.Path(__file__).resolve().parents[1] / "custom_components"
sys.path.insert(0, str(ROOT))

for name in ("homeassistant", "homeassistant.core", "homeassistant.helpers"):
    sys.modules.setdefault(name, types.ModuleType(name))
pkg = types.ModuleType("lan_discovery_hub")
pkg.__path__ = [str(ROOT / "lan_discovery_hub")]
sys.modules["lan_discovery_hub"] = pkg

from lan_discovery_hub import matcher as m  # noqa: E402


class FakeHass:
    """Only the two attributes the matcher needs."""

    class config:
        config_dir = ""

    async def async_add_executor_job(self, func, *args):
        return await asyncio.to_thread(func, *args)


def main() -> int:
    original = pathlib.Path.read_text
    import json
    import tempfile

    tmp = pathlib.Path(tempfile.mkdtemp())
    custom = tmp / "custom_components"
    for domain, label in (("demo_one", "Demo One"), ("demo_two", "演示二号")):
        folder = custom / domain
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text(
            json.dumps({"domain": domain, "name": label}), encoding="utf-8"
        )
    FakeHass.config.config_dir = str(tmp)

    async def run():
        inst = m.IntegrationMatcher(str(tmp))
        await inst.async_load_installed(FakeHass())

        def boom(*_a, **_k):
            raise AssertionError("matcher read a file on the event loop")

        pathlib.Path.read_text = boom
        try:
            inst.display_name(None, "hue")
            inst.display_name(None, "does_not_exist")
            inst.integration_present(None, "hue")
            inst.integration_present(None, "")
            inst._ensure_maps()
            inst.mdns_service_types()
        finally:
            pathlib.Path.read_text = original
        return inst

    inst = asyncio.run(run())
    assert inst.display_name(None, "demo_one") == "Demo One", inst._display_names
    assert inst.display_name(None, "demo_two") == "演示二号", inst._display_names
    assert inst.integration_present(None, "demo_one") is True
    assert inst.integration_present(None, "nope_missing") is False
    print("display names loaded:", len(inst._display_names))
    print("installed domains:", len(inst.installed_domains))
    print("no-blocking matcher test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
