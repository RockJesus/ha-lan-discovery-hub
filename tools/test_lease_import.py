"""Lease import must land on the scanned record and undo must let go of it."""

from __future__ import annotations

import pathlib
import sys
import types

ROOT = pathlib.Path(__file__).resolve().parents[1] / "custom_components"
sys.path.insert(0, str(ROOT))
sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
pkg = types.ModuleType("lan_discovery_hub")
pkg.__path__ = [str(ROOT / "lan_discovery_hub")]
sys.modules["lan_discovery_hub"] = pkg

from lan_discovery_hub.registry import DeviceRegistry, Observation  # noqa: E402


def main() -> int:
    registry = DeviceRegistry()
    record, _ = registry.upsert(
        Observation(
            source="arp",
            kind="neighbour",
            detail="neighbour",
            ip="192.168.1.201",
            mac="aa:bb:cc:dd:ee:01",
        )
    )
    assert len(registry.records) == 1

    # What hub.async_import_leases does for a matched device.
    registry.upsert(
        Observation(
            source="lease",
            kind="dhcp",
            detail="FNOS-ROUTER-TEST",
            host="FNOS-ROUTER-TEST",
            ip=record.ip,
            mac=record.mac,
            props={"hostname": "FNOS-ROUTER-TEST"},
        )
    )
    assert len(registry.records) == 1, "the lease created a second record"
    assert "lease" in {service.source for service in record.services.values()}

    registry.set_identity(
        record.device_id,
        hostname="FNOS-ROUTER-TEST",
        host="FNOS-ROUTER-TEST",
        name="FNOS-ROUTER-TEST",
    )
    assert record.name.lower() == "fnos-router-test", record.name
    assert record.hostname == "fnos-router-test"

    cleared = registry.drop_lease_identity()
    assert cleared == 1
    assert record.hostname is None, record.hostname
    assert record.host is None, record.host
    assert record.name == "192.168.1.201", record.name
    assert "lease" not in {service.source for service in record.services.values()}
    print("lease import flow tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
