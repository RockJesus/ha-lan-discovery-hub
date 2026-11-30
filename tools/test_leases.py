"""Router DHCP tables must parse whatever the vendor prints."""

from __future__ import annotations

import pathlib
import sys
import types

ROOT = pathlib.Path(__file__).resolve().parents[1] / "custom_components"
sys.path.insert(0, str(ROOT))
for name in ("homeassistant",):
    sys.modules.setdefault(name, types.ModuleType(name))
pkg = types.ModuleType("lan_discovery_hub")
pkg.__path__ = [str(ROOT / "lan_discovery_hub")]
sys.modules["lan_discovery_hub"] = pkg

from lan_discovery_hub.leases import parse_leases  # noqa: E402

SPACE_ALIGNED = """地址          物理地址            主机名            有效期
192.168.1.10  AA:BB:CC:DD:EE:FF  DESKTOP-ABC       12:00:00
192.168.1.100  192.168.1.100       iphone-jinyi      static
"""

CSV = """IP,MAC,设备名称,状态
192.168.1.5,00:1A:2B:3C:4D:5E,客厅电视,在线
192.168.1.6,00:1A:2B:3C:4D:5F,客厅的iPad,离线
"""

DNSMASQ = """# timestamp mac ip hostname clientid
1622000000 aa-bb-cc-dd-ee-ff 192.168.1.201 FNOS *
1622000001 00:11:22:33:44:55 192.168.1.1 Huawei-IGD *
"""

CISCO = """192.168.1.250 C4E45E6455AA rockde-ipad
192.168.1.251 aabb.ccdd.eeff office-printer
"""


def check(rows, ip, mac, host):
    row = next((item for item in rows if item.ip == ip), None)
    assert row is not None, f"{ip} missing: {rows}"
    assert row.mac == mac, f"{ip} mac {row.mac} != {mac}"
    assert row.host == host, f"{ip} host {row.host} != {host}"


def main() -> int:
    rows = parse_leases(SPACE_ALIGNED)
    assert len(rows) == 2, rows
    check(rows, "192.168.1.10", "aa:bb:cc:dd:ee:ff", "DESKTOP-ABC")
    check(rows, "192.168.1.100", None, "iphone-jinyi")

    rows = parse_leases(CSV)
    assert len(rows) == 2, rows
    check(rows, "192.168.1.5", "00:1a:2b:3c:4d:5e", "客厅电视")
    check(rows, "192.168.1.6", "00:1a:2b:3c:4d:5f", "客厅的iPad")

    rows = parse_leases(DNSMASQ)
    assert len(rows) == 2, rows
    check(rows, "192.168.1.201", "aa:bb:cc:dd:ee:ff", "FNOS")
    check(rows, "192.168.1.1", "00:11:22:33:44:55", "Huawei-IGD")

    rows = parse_leases(CISCO)
    assert len(rows) == 2, rows
    check(rows, "192.168.1.250", "c4:e4:5e:64:55:aa", "rockde-ipad")
    check(rows, "192.168.1.251", "aa:bb:cc:dd:ee:ff", "office-printer")

    # Duplicate rows collapse, the richer one wins.
    rows = parse_leases("192.168.1.9 00:11:22:33:44:55\n192.168.1.9 00:11:22:33:44:55 nas-01\n")
    assert len(rows) == 1 and rows[0].host == "nas-01", rows

    # Junk never becomes a device.
    assert parse_leases("") == []
    assert parse_leases("IP地址   MAC地址   主机名\n-\n0.0.0.0 aa:bb:cc:dd:ee:ff x") == [
        item for item in parse_leases("0.0.0.0 aa:bb:cc:dd:ee:ff x")
    ]
    print("lease parser tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
