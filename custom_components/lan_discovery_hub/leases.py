"""Parse DHCP client tables copied out of a router.

Routers know every device they have ever leased an address to, including the
hostname the device reported. Home Assistant cannot read those tables (no
router protocol, no admin credentials), so the panel takes the one thing the
user can always get: the text of the page.

Every format in the wild is a table of rows; the only differences are the
separators and which column comes first. So instead of matching a fixed
layout per vendor, each row is tokenised and the tokens are classified:

* an IPv4 literal becomes the address,
* a MAC literal becomes the hardware address,
* the remaining word that looks like a hostname becomes the name,
* numbers and status words are ignored.

That handles dnsmasq lease files, OpenWrt/pfSense style `IP MAC name` rows,
and the space-aligned tables most consumer routers render, including the
Chinese ones where the header and status columns are in Chinese.

The module imports nothing from Home Assistant so it can be unit tested.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

IPV4_RE = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")
# aa:bb:cc:dd:ee:ff / aa-bb-... / cisco aabb.ccdd.eeff / 12 bare hex digits.
MAC_COLON_RE = re.compile(r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}")
MAC_CISCO_RE = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{4}\.[0-9A-Fa-f]{4}\.[0-9A-Fa-f]{4}")
MAC_BARE_RE = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{12}(?![0-9A-Za-z])")
# \w is Unicode-aware, so router tables that name devices in Chinese
# ("客厅电视", "客厅的iPad") parse just like ASCII hostnames.
HOST_RE = re.compile(r"^[\w][\w.\-]{0,63}$")

# Tokens that appear in tables but are never hostnames.
STOP_WORDS = {
    "ip", "ipv4", "address", "addr", "mac", "mac地址", "物理地址", "主机", "主机名",
    "host", "hostname", "name", "dhcp", "lease", "leases", "租约", "有效期",
    "expires", "expiry", "static", "dynamic", "auto", "自动", "手动", "type",
    "类型", "status", "状态", "online", "offline", "在线", "离线", "unknown",
    "未知", "default", "gateway", "网关", "reserved", "保留", "used", "using",
    "client", "客户端", "*", "-", "—", "none", "null", "n/a",
}



@dataclass(slots=True)
class Lease:
    """One row of the table."""

    ip: str
    mac: str | None
    host: str | None


def normalize_mac(value: str | None) -> str | None:
    """Return ``aa:bb:cc:dd:ee:ff`` in lower case, or None."""
    if not value:
        return None
    raw = value.strip()
    for pattern in (MAC_COLON_RE, MAC_CISCO_RE, MAC_BARE_RE):
        match = pattern.search(raw)
        if not match:
            continue
        text = match.group(0).replace(":", "").replace("-", "").replace(".", "")
        if len(text) != 12:
            continue
        pairs = [text[index : index + 2].lower() for index in range(0, 12, 2)]
        mac = ":".join(pairs)
        if mac == "00:00:00:00:00:00" or mac == "ff:ff:ff:ff:ff:ff":
            return None
        return mac
    return None


def normalize_ip(value: str | None) -> str | None:
    """Return a dotted IPv4 address, or None for placeholders."""
    if not value:
        return None
    match = IPV4_RE.search(value)
    if not match:
        return None
    parts = match.group(0).split(".")
    if len(parts) != 4:
        return None
    try:
        numbers = [int(part) for part in parts]
    except ValueError:
        return None
    if any(number > 255 for number in numbers):
        return None
    ip = ".".join(str(number) for number in numbers)
    if ip in ("0.0.0.0", "255.255.255.255"):
        return None
    return ip


def _host_candidate(token: str) -> str | None:
    """The hostname-looking word in a token, if there is one."""
    text = token.strip().strip("\"'`()[]{}<>,;:").replace("\u3000", "").strip()
    if not text or len(text) > 64:
        return None
    if text.lower() in STOP_WORDS:
        return None
    if not HOST_RE.match(text):
        return None
    # A pure number (lease timestamp, port, index) is never a hostname.
    if text.isdigit():
        return None
    # 12 bare hex characters are a MAC, not a name.
    if re.fullmatch(r"[0-9A-Fa-f]{12}", text):
        return None
    # Timestamps like 12:34:56 or a bare duration.
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return None
    if not re.search(r"[A-Za-z\u4e00-\u9fff]", text):
        return None
    # A MAC printed with dashes or dots is still a MAC, never a hostname.
    if normalize_mac(text) or normalize_ip(text):
        return None
    return text


def parse_line(line: str) -> Lease | None:
    """Turn one table row into a lease, or None when it is not a device row."""
    raw = line.strip()
    if not raw or raw.startswith("#"):
        return None
    if raw.startswith(("//", "--", ">")):
        return None
    ip = normalize_ip(raw)
    mac = normalize_mac(raw)
    if ip is None:
        return None
    tokens = re.split(r"[,\t;|\s]+", raw)
    host: str | None = None
    best_quality = -1
    for token in tokens:
        candidate = _host_candidate(token)
        if not candidate:
            continue
        # Prefer names with a letter over status words already filtered; the
        # longest readable one wins when a vendor prints two labels.
        quality = len(candidate) - (0 if re.search(r"[^\W\d_]", candidate) else 5)
        if quality > best_quality:
            best_quality = quality
            host = candidate
    # A row with neither a hardware address nor a name is a header or a
    # separator, not a device.
    if mac is None and host is None:
        return None
    return Lease(ip=ip, mac=mac, host=host)


def parse_leases(text: str) -> list[Lease]:
    """Parse a pasted table into one lease per address.

    Rows are de-duplicated by address: routers often list an address twice
    (once as a reservation, once as an active lease) and the richer row wins.
    """
    by_ip: dict[str, Lease] = {}
    for line in (text or "").splitlines():
        lease = parse_line(line)
        if lease is None:
            continue
        known = by_ip.get(lease.ip)
        if known is None:
            by_ip[lease.ip] = lease
            continue
        # Keep whichever row carried more identity.
        if known.mac is None and lease.mac:
            known.mac = lease.mac
        if known.host is None and lease.host:
            known.host = lease.host
    return list(by_ip.values())
