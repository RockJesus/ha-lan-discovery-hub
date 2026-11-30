"""Device aggregation.

The v0.1 integration keyed every record by ``service_type::instance name``, so
one physical device (an Apple TV with `_airplay`, `_raop` and `_companion-link`)
produced three entries and the "how many devices are on my LAN" number was
meaningless. This module merges observations into one record per device.

Identity is resolved with a priority order — MAC, then IP, then hostname, then
the announcing service — and every alias ever seen is kept in an index so that
a later observation through another protocol lands on the same record.

The module is deliberately free of Home Assistant imports so it can be unit
tested with plain Python.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import asyncio
import hashlib
import pathlib
import re
from typing import Any, Final

from .i18n import EN, STRINGS, ZH, kind_label, t


# What usually listens on a port. Used purely as a label under a device that
# has no service type to announce itself with.
PORT_LABELS: dict[int, str] = {
    22: "SSH",
    53: "DNS",
    80: "HTTP",
    139: "SMB",
    443: "HTTPS",
    445: "SMB file share",
    554: "RTSP stream",
    631: "IPP printing",
    1883: "MQTT",
    32400: "Plex",
    3493: "NUT",
    5000: "Synology DSM",
    5001: "Synology DSM HTTPS",
    6053: "ESPHome API",
    7000: "AirPlay",
    8008: "Chromecast",
    8009: "Chromecast",
    8123: "Home Assistant",
    9100: "Print service",
    49152: "Private port",
}




def port_label(number: int, lang: str = EN) -> str | None:
    """Localised service name for a port, falling back to the technical name."""
    key = f"port.{number}"
    entry = STRINGS.get(key)
    if entry:
        return entry.get(lang) or entry.get(EN)
    return PORT_LABELS.get(number)


def describe_ports(ports: Any, lang: str = EN) -> str:
    """Render a port list with the service that usually owns each port."""
    if isinstance(ports, (int, float)):
        ports = [ports]
    if not isinstance(ports, (list, tuple)):
        return ""
    labels: list[str] = []
    for port in ports:
        try:
            number = int(port)
        except (TypeError, ValueError):
            continue
        label = port_label(number, lang)
        labels.append(f"{number} {label}" if label else str(number))
    return " / ".join(labels)

MAC_RE = re.compile(r"^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$")

# Vendor lookup for MAC addresses. The table is the IEEE OUI registry as
# published in nmap-mac-prefixes (45k prefixes); Home Assistant ships no such
# table, so this is one place where the ledger can say more than core discovery.
_OUI: dict[str, str] | None = None
IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")

# Device states, in ascending order of "the user should look at this".
STATE_CONFIGURED = "configured"  # a matching integration entry already exists
STATE_AVAILABLE = "available"  # matching integration is present and can be set up
STATE_INSTALLABLE = "installable"  # matching integration is third-party and missing
STATE_UNKNOWN = "unknown"  # nothing recognised the device

STATE_ORDER = {
    STATE_UNKNOWN: 0,
    STATE_INSTALLABLE: 1,
    STATE_AVAILABLE: 2,
    STATE_CONFIGURED: 3,
}


def vendor_for_mac(mac: str | None) -> str | None:
    """Manufacturer behind a MAC address, read from the bundled OUI table."""
    global _OUI
    if not mac:
        return None
    key = mac.replace(":", "").replace("-", "").lower()
    if len(key) < 6:
        return None
    if _OUI is None:
        # The table is loaded once at setup inside the executor. Any call that
        # still finds it empty is on the event loop, where a 45k-line read
        # would stall every client; answer "unknown" instead of blocking.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            return None
        table: dict[str, str] = {}
        try:
            path = pathlib.Path(__file__).with_name("oui.tsv")
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if "\t" not in line:
                    continue
                prefix, vendor = line.split("\t", 1)
                table[prefix] = vendor.strip()
        except (OSError, ValueError):
            pass
        _OUI = table
    return _OUI.get(key[:6]) or _OUI.get(key[:8])


def normalize_mac(value: Any) -> str | None:
    """Return a lower-case ``aa:bb:cc:dd:ee:ff`` MAC, or None."""
    if not value or not isinstance(value, str):
        return None
    candidate = value.strip().lower().replace("-", ":")
    if MAC_RE.match(candidate):
        return candidate
    return None


def normalize_ip(value: Any) -> str | None:
    """Return a plausible IPv4 address, or None."""
    if not value or not isinstance(value, str):
        return None
    candidate = value.strip()
    if IPV4_RE.match(candidate):
        parts = [int(part) for part in candidate.split(".")]
        if all(0 <= part <= 255 for part in parts):
            return candidate
    return None


def normalize_host(value: Any) -> str | None:
    """Return a lower-case hostname without the trailing dot."""
    if not value or not isinstance(value, str):
        return None
    return value.strip().lower().rstrip(".") or None


_UUID_LIKE = re.compile(r"^[0-9a-fA-F-]{20,}$")
_IP_LIKE = re.compile(r"^[0-9]{1,3}(\.[0-9]{1,3}){3}$")


def _name_quality(name: str | None) -> int:
    """Rank how readable a device name is; higher wins."""
    if not name:
        return 0
    text = name.strip()
    if not text or text in ("未知设备", "Unknown device"):
        return 0
    if _IP_LIKE.match(text):
        return 1
    # SSDP identifiers look like "uuid:…::upnp:rootdevice" and device types like
    # "urn:schemas-upnp-org:device:…": a human name never contains a colon.
    collapsed = text.split("::")[0].lower()
    stripped = re.sub(r"^uuid:", "", collapsed)
    if ":" in text or _UUID_LIKE.match(stripped) or "upnp" in collapsed:
        return 1
    if text.lower().endswith(".local"):
        return 2
    # Defaults that devices ship with say nothing about whose device it is:
    # an Apple TV's UPnP friendly name is literally "computer", and a Hostname
    # taken from a random suffix ("74563ca029490000") is equally anonymous.
    bare = text[:-6] if text.lower().endswith(".local") else text
    if (
        text.lower() in _JUNK_NAMES
        or _HEX_ONLY.match(bare)
        or _HEX_PREFIXED.match(bare)
    ):
        return 1
    return 3


def _kind_words(kinds: set[str]) -> set[str]:
    """Turn service types into the bare words they are built from.

    ``_mass._tcp.local.`` announces itself as ``mass``; that word names the
    service, not the device.
    """
    words: set[str] = set()
    for kind in kinds:
        for part in kind.split("."):
            token = part.strip("_").lower()
            if token and not token.isdigit():
                words.add(token)
    return words


def _is_service_word(name: str | None, kinds: set[str]) -> bool:
    """A label that is just the protocol's own service name is not a device name."""
    if not name:
        return False
    text = name.strip().lower()
    if text.endswith(".local"):
        text = text[:-6]
    return text in _kind_words(kinds)


# Devices that never publish an address are only reachable through one of the
# hub's own channels; grouping by that channel is what makes them readable.
CHANNEL_LABELS = {
    "mdns": "LAN · mDNS",
    "ssdp": "LAN · SSDP",
    "probe": "LAN · port probe",
    "mqtt": "MQTT device",
    "ble": "Bluetooth device",
    "serial": "Serial device",
    "arp": "LAN · ARP neighbour",
}


def channel_label(channel: str | None, lang: str = EN) -> str:
    """Localised label for a discovery channel."""
    key = f"channel.{channel or 'none'}"
    entry = STRINGS.get(key)
    if entry is None:
        return channel or ""
    return entry.get(lang) or entry.get(EN)
_LAN_CHANNELS = ("mdns", "ssdp", "probe", "arp", "lease")
_OFFLAN_CHANNELS = ("mqtt", "ble", "serial")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _stable_id(primary_alias: str) -> str:
    return hashlib.sha1(primary_alias.encode("utf-8")).hexdigest()[:12]


@dataclass(slots=True)
class Observation:
    """One sighting of a device through one protocol."""

    source: str
    kind: str
    detail: str
    name: str | None = None
    ip: str | None = None
    mac: str | None = None
    host: str | None = None
    manufacturer: str | None = None
    model: str | None = None
    hint: str | None = None
    props: dict[str, Any] = field(default_factory=dict)
    # Only a real announced service instance (mDNS instance name) may act as a
    # merge key. Synthetic sightings (ARP neighbour rows, TCP port probes) reuse
    # one label for every device, so they must never be matched on.
    unique_instance: bool = False

    @property
    def service_key(self) -> str:
        """Stable identifier of the announced service."""
        return f"{self.source}:{self.kind}:{self.detail}"

    def aliases(self) -> list[str]:
        """All identity keys this observation can be matched by."""
        out: list[str] = []
        mac = normalize_mac(self.mac)
        if mac:
            out.append(f"mac:{mac}")
        ip = normalize_ip(self.ip)
        if ip:
            out.append(f"ip:{ip}")
        host = normalize_host(self.host)
        if host:
            out.append(f"host:{host}")
        if self.unique_instance:
            out.append(f"svc:{self.service_key}")
        return out


@dataclass(slots=True)
class ServiceRecord:
    """Bookkeeping for one announced service."""

    source: str
    kind: str
    detail: str
    props: dict[str, Any]
    first_seen: str
    last_seen: str
    instance: bool = False

    @property
    def key(self) -> str:
        """Stable identifier."""
        return f"{self.source}:{self.kind}:{self.detail}"

    def as_dict(self) -> dict[str, Any]:
        """Serialize for storage."""
        return {
            "source": self.source,
            "kind": self.kind,
            "detail": self.detail,
            "props": dict(self.props),
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "instance": self.instance,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ServiceRecord:
        """Restore from storage."""
        return cls(
            source=data.get("source", ""),
            kind=data.get("kind", ""),
            detail=data.get("detail", ""),
            props=dict(data.get("props") or {}),
            first_seen=data.get("first_seen") or _now(),
            last_seen=data.get("last_seen") or _now(),
            instance=bool(data.get("instance")),
        )


@dataclass(slots=True)
class DeviceRecord:
    """One physical device, as seen through one or more protocols."""

    device_id: str
    name: str
    first_seen: str
    last_seen: str
    ip: str | None = None
    mac: str | None = None
    host: str | None = None
    manufacturer: str | None = None
    model: str | None = None
    # What the thing actually is (tv / nas / printer / …), plus what it calls
    # itself on the network. All optional: unknown stays unknown.
    kind: str | None = None
    hostname: str | None = None
    web_title: str | None = None
    web_note: str | None = None
    state: str = STATE_UNKNOWN
    domain: str | None = None
    integration_name: str | None = None
    repo: str | None = None
    match_source: str | None = None
    vendor: str | None = None
    match_evidence: str | None = None
    match_support: int = 0
    acknowledged: bool = False
    name_override: str | None = None
    ignored: bool = False
    hints: set[str] = field(default_factory=set)
    services: dict[str, ServiceRecord] = field(default_factory=dict)

    @property
    def channel(self) -> str | None:
        """The channel this device is (mainly) seen through."""
        sources = {service.source for service in self.services.values()}
        order = _LAN_CHANNELS + _OFFLAN_CHANNELS if self.ip else _OFFLAN_CHANNELS + _LAN_CHANNELS
        for name in order:
            if name in sources:
                return name
        return next(iter(sources), None)

    def _detail_line(self, lang: str = ZH) -> str:
        """A short, honest description when the name is just a hardware handle."""
        channel = self.channel
        if channel == "ble":
            for service in self.services.values():
                rssi = service.props.get("rssi")
                if isinstance(rssi, (int, float)):
                    text = STRINGS["detail.ble_rssi"].get(lang) or STRINGS["detail.ble_rssi"][EN]
                    return text.format(rssi=rssi)
            return STRINGS["detail.ble_plain"].get(lang) or STRINGS["detail.ble_plain"][EN]
        if channel == "mqtt":
            for service in self.services.values():
                for key in ("manufacturer", "model"):
                    value = service.props.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
            return STRINGS["detail.mqtt_auto"].get(lang) or STRINGS["detail.mqtt_auto"][EN]
        if channel == "serial":
            for service in self.services.values():
                port = service.detail or service.props.get("port")
                if isinstance(port, str) and port:
                    return port
            return STRINGS["detail.serial"].get(lang) or STRINGS["detail.serial"][EN]
        if channel == "probe":
            for service in self.services.values():
                ports = service.props.get("ports")
                described = describe_ports(ports, lang)
                if described:
                    text = STRINGS["detail.ports"].get(lang) or STRINGS["detail.ports"][EN]
                    return text.format(ports=described)
        return self.host or ""

    def as_dict(self, lang: str = ZH) -> dict[str, Any]:
        """Serialize for storage and for the websocket API."""
        channel = self.channel
        return {
            "device_id": self.device_id,
            "name": self.name,
            "ip": self.ip,
            "mac": self.mac,
            "host": self.host,
            "manufacturer": self.manufacturer,
            "model": self.model,
            "kind": self.kind,
            "kind_label": kind_label(self.kind, lang),
            "hostname": self.hostname,
            "web_title": self.web_title,
            "web_note": self.web_note,
            "state": self.state,
            "domain": self.domain,
            "integration_name": self.integration_name,
            "repo": self.repo,
            "match_source": self.match_source,
            "vendor": self.vendor,
            "match_evidence": self.match_evidence,
            "match_support": self.match_support,
            "acknowledged": self.acknowledged,
            "name_override": self.name_override,
            "ignored": self.ignored,
            "hints": sorted(self.hints),
            "channel": channel,
            "channel_label": channel_label(channel, lang),
            "detail_line": self._detail_line(lang),
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "services": {
                key: service.as_dict() for key, service in self.services.items()
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeviceRecord:
        """Restore from storage."""
        record = cls(
            device_id=data["device_id"],
            name=data.get("name") or data["device_id"],
            first_seen=data.get("first_seen") or _now(),
            last_seen=data.get("last_seen") or _now(),
            ip=data.get("ip"),
            mac=data.get("mac"),
            host=data.get("host"),
            manufacturer=data.get("manufacturer"),
            model=data.get("model"),
            kind=data.get("kind"),
            hostname=data.get("hostname"),
            web_title=data.get("web_title"),
            web_note=data.get("web_note"),
            state=data.get("state", STATE_UNKNOWN),
            domain=data.get("domain"),
            integration_name=data.get("integration_name"),
            repo=data.get("repo"),
            match_source=data.get("match_source"),
            vendor=data.get("vendor") or vendor_for_mac(data.get("mac")),
            match_evidence=data.get("match_evidence"),
            match_support=int(data.get("match_support") or 0),
            acknowledged=bool(data.get("acknowledged")),
            name_override=data.get("name_override") or None,
            ignored=bool(data.get("ignored")),
            hints=set(data.get("hints") or []),
        )
        for key, service in (data.get("services") or {}).items():
            record.services[key] = ServiceRecord.from_dict(service)
        return record


# How much a protocol's own name is worth when several disagree.
_JUNK_NAMES: Final = {
    "computer",
    "localhost",
    "unknown",
    "generic",
    "device",
    "default",
    "home",
    "server",
    "nas",
}
# Matter/Thread node ids and other machine handles: "AE774E6EA872D696-0000000".
_HEX_ONLY: Final = re.compile(r"^[0-9a-f]{8,}[-_0-9a-f]*$", re.IGNORECASE)
# AirPlay hands out instances such as "4d3fa0f5-airplay-5": a hex prefix glued
# to a service suffix, never a name anybody typed.
_HEX_PREFIXED: Final = re.compile(r"^[0-9a-f]{8,}-[0-9a-z_-]+$", re.IGNORECASE)

_KIND_WEIGHT: Final = {
    "host": 4,
    "ssdp": 3,
    "mdns": 2,
    "nut": 2,
    "smb": 2,
    "mqtt": 2,
    "serial": 2,
    "probe": 2,
    "ble": 1,
}


class DeviceRegistry:
    """Holds device records and keeps the alias index in sync."""

    def __init__(self) -> None:
        """Initialize an empty registry."""
        self.records: dict[str, DeviceRecord] = {}
        self._index: dict[str, str] = {}

    # ------------------------------------------------------------------ load

    def load(self, payload: Any) -> None:
        """Restore a registry from ``Store`` payload."""
        self.records = {}
        self._index = {}
        if not isinstance(payload, dict):
            return
        for raw in payload.get("devices") or []:
            try:
                record = DeviceRecord.from_dict(raw)
            except (KeyError, TypeError):
                continue
            self.records[record.device_id] = record
            self._reindex(record)

    def as_payload(self) -> dict[str, Any]:
        """Serialize for ``Store``."""
        return {"schema": 3, "devices": [r.as_dict() for r in self.records.values()]}

    # ------------------------------------------------------------------ index

    def _reindex(self, record: DeviceRecord) -> None:
        if record.mac:
            self._index[f"mac:{record.mac}"] = record.device_id
        if record.ip:
            self._index[f"ip:{record.ip}"] = record.device_id
        if record.host:
            self._index[f"host:{record.host}"] = record.device_id
        for service in record.services.values():
            if service.instance:
                self._index[f"svc:{service.key}"] = record.device_id

    # ------------------------------------------------------------------ upsert

    def upsert(self, observation: Observation) -> tuple[DeviceRecord, bool]:
        """Fold one observation into the registry.

        Returns the record plus a flag telling the caller whether this is a
        device it had not seen before.
        """
        now = _now()
        observation.mac = normalize_mac(observation.mac) or observation.mac
        observation.ip = normalize_ip(observation.ip) or observation.ip
        observation.host = normalize_host(observation.host) or observation.host

        aliases = observation.aliases()
        # An observation with no address identity at all (synthetic sighting on
        # a nameless device) can only be keyed by its own service label.
        identity = aliases or [f"svc:{observation.service_key}"]
        candidates = {self._index[alias] for alias in aliases if alias in self._index}

        candidates.discard(None)

        # A matching IP never overrides a contradicting MAC: two different
        # physical devices can reuse an address (DHCP lease moved), and folding
        # them together would silently corrupt the whole inventory.
        mac = normalize_mac(observation.mac)
        if mac:
            candidates = {
                cid
                for cid in candidates
                if cid in self.records
                and (self.records[cid].mac in (None, mac))
            }

        created = not candidates
        if created:
            record = DeviceRecord(
                device_id=_stable_id(identity[0]),
                name=self._pick_name(observation, None),
                first_seen=now,
                last_seen=now,
            )
            self.records[record.device_id] = record
            target = record
        else:
            target = self._merge_candidates(candidates, observation, identity)

        self._apply(target, observation, now)
        self._reindex(target)
        return target, created

    def _merge_candidates(
        self,
        candidates: set[str],
        observation: Observation,
        identity: list[str],
    ) -> DeviceRecord:
        """Merge every candidate record into the strongest one."""
        records = [self.records[cid] for cid in candidates if cid in self.records]
        if not records:
            record = DeviceRecord(
                device_id=_stable_id(identity[0]),
                name=self._pick_name(observation, None),
                first_seen=_now(),
                last_seen=_now(),
            )
            self.records[record.device_id] = record
            return record

        def rank(item: DeviceRecord) -> tuple[int, str]:
            # A record with a MAC is the strongest identity we can have; the
            # oldest record wins ties so history is preserved.
            return (0 if item.mac else 1, item.first_seen)

        target = sorted(records, key=rank)[0]
        for other in records:
            if other.device_id == target.device_id:
                continue
            self._absorb(target, other)
            # Every alias of the absorbed record must now point at the target.
            for alias, device_id in list(self._index.items()):
                if device_id == other.device_id:
                    self._index[alias] = target.device_id
            self.records.pop(other.device_id, None)
        return target

    def _absorb(self, target: DeviceRecord, other: DeviceRecord) -> None:
        """Copy everything useful from ``other`` into ``target``."""
        target.first_seen = min(target.first_seen, other.first_seen)
        target.last_seen = max(target.last_seen, other.last_seen)
        target.ip = target.ip or other.ip
        target.mac = target.mac or other.mac
        target.host = target.host or other.host
        target.manufacturer = target.manufacturer or other.manufacturer
        target.vendor = target.vendor or other.vendor
        target.model = target.model or other.model
        target.hints |= other.hints
        target.services.update(other.services)
        target.acknowledged = target.acknowledged or other.acknowledged
        target.name_override = target.name_override or other.name_override
        if STATE_ORDER[other.state] > STATE_ORDER.get(target.state, 0):
            target.state = other.state
            target.domain = other.domain or target.domain
            target.integration_name = other.integration_name or target.integration_name
            target.repo = other.repo or target.repo
            target.match_source = other.match_source or target.match_source
            target.match_evidence = other.match_evidence or target.match_evidence
            target.match_support = max(target.match_support, other.match_support)

    def _apply(
        self, record: DeviceRecord, observation: Observation, now: str
    ) -> None:
        """Apply a single observation to ``record``."""
        record.last_seen = max(record.last_seen, now)
        # Names arrive piecemeal (USN first, friendlyName later), so replace a
        # machine-generated label as soon as something readable shows up.
        candidate = DeviceRegistry._pick_name(observation, None)
        if (
            not record.name_override
            and _name_quality(candidate) > _name_quality(record.name)
        ):
            record.name = candidate
        if observation.mac:
            if record.mac and record.mac != observation.mac:
                self._index.pop(f"mac:{record.mac}", None)
            record.mac = observation.mac
        if observation.ip:
            # The old address may now belong to another device, so the alias
            # must not keep pointing here.
            if record.ip and record.ip != observation.ip:
                if self._index.get(f"ip:{record.ip}") == record.device_id:
                    self._index.pop(f"ip:{record.ip}", None)
            record.ip = observation.ip
        if observation.host:
            record.host = observation.host
        record.manufacturer = record.manufacturer or observation.manufacturer
        record.vendor = record.vendor or vendor_for_mac(record.mac)
        record.model = record.model or observation.model
        if observation.hint:
            record.hints.add(observation.hint)

        # One entry per (source, kind) per device: a device that moved to a new
        # address or re-registered its service keeps a single line, not history.
        for existing in [
            key
            for key, service in record.services.items()
            if service.source == observation.source and service.kind == observation.kind
        ]:
            stale = record.services.pop(existing, None)
            if stale is not None and stale.instance:
                if self._index.get(f"svc:{stale.key}") == record.device_id:
                    self._index.pop(f"svc:{stale.key}", None)

        service = ServiceRecord(
            source=observation.source,
            kind=observation.kind,
            detail=observation.detail,
            props=dict(observation.props),
            first_seen=now,
            last_seen=now,
            instance=observation.unique_instance,
        )
        record.services[service.key] = service

        chosen = self._pick_name(observation, record)
        # A protocol may announce a machine handle ("AE774E6EA872D696-...")
        # where it used to announce a hostname; never let that displace the
        # readable label already on the record.
        kinds = {service.kind.lower() for service in record.services.values()}
        if (
            chosen
            and not record.name_override
            and not _is_service_word(chosen, kinds)
            and _name_quality(chosen) > _name_quality(record.name)
        ):
            record.name = chosen

    @staticmethod
    def _pick_name(
        observation: Observation, record: DeviceRecord | None
    ) -> str:
        """Choose the most human friendly name available."""
        host = observation.host.split(".")[0] if observation.host else None
        named = observation.name.strip() if observation.name else None
        # A UUID-looking instance name loses to the announced hostname, which
        # humans can actually recognise ("rockde-ipad" beats a HomeKit id).
        best: str | None = None
        for candidate in (named, host):
            if not candidate:
                continue
            if best is None or _name_quality(candidate) > _name_quality(best):
                best = candidate
        if best:
            return best
        if record is not None and record.name:
            return record.name
        if observation.ip:
            return observation.ip
        return t(self.hass, "registry.unknown")

    # ------------------------------------------------------------------ updates

    def set_match(
        self,
        device_id: str,
        *,
        state: str,
        domain: str | None,
        integration_name: str | None,
        repo: str | None,
        match_source: str | None,
        match_evidence: str | None = None,
        match_support: int = 0,
    ) -> DeviceRecord | None:
        """Store the integration match decided by the matcher."""
        record = self.records.get(device_id)
        if record is None:
            return None
        record.state = state
        record.domain = domain
        record.integration_name = integration_name
        record.repo = repo
        record.match_source = match_source
        record.match_evidence = match_evidence
        record.match_support = match_support
        return record

    def rename(self, device_id: str, name: str | None) -> bool:
        """Pin a name to a device (empty clears it)."""
        record = self.get(device_id)
        if record is None:
            return False
        clean = (name or "").strip()[:64]
        record.name_override = clean or None
        if clean:
            record.name = clean
        return True

    def acknowledge(self, device_id: str, acknowledged: bool = True) -> bool:
        """Mark a device as acknowledged by the user."""
        record = self.records.get(device_id)
        if record is None:
            return False
        record.acknowledged = acknowledged
        return True

    def normalize_names(self) -> int:
        """Re-derive names from everything already known about each device."""
        changed = 0
        for record in self.records.values():
            # A name the owner typed always wins: on some boxes two device-level
            # names are equally valid ("fnos" vs a music-server's own label) and
            # no heuristic can pick for them.
            if record.name_override:
                if record.name != record.name_override:
                    record.name = record.name_override
                    changed += 1
                continue
            # A label several protocols agree on is the device's own name; a
            # media-service instance ("飞牛音乐-Lite") only speaks for itself.
            support: dict[str, set[str]] = {}
            # A name that only ever came from a protocol *instance* ("飞牛音乐
            # -Lite") describes one service; it must never outrank the name the
            # device itself carries, or the label flips between scans.
            instance_only: set[str] = set()
            for service in record.services.values():
                from_instance = service.instance
                for candidate in (
                    [service.detail] if from_instance else []
                ) + [
                    value
                    for key in ("friendly_name", "model")
                    if isinstance((value := service.props.get(key)), str)
                ]:
                    if candidate and candidate.strip():
                        key = candidate.strip()
                        support.setdefault(key, set()).add(service.kind)
                        if from_instance:
                            instance_only.add(key)
            if record.host:
                support.setdefault(record.host.split(".")[0], set()).add("host")

            kinds = {service.kind.lower() for service in record.services.values()}
            best = record.name
            score = (
                1 if _is_service_word(record.name, kinds) else _name_quality(record.name),
                record.name not in instance_only,
                len(support.get(record.name, ())),
                -len(record.name or ""),
            )
            for candidate in support:
                proposed = (
                    1 if _is_service_word(candidate, kinds) else _name_quality(candidate),
                    candidate not in instance_only,
                    len(support[candidate]),
                    -len(candidate),
                )
                if proposed > score:
                    best, score = candidate, proposed
            if score[0] <= 1 and record.ip and best is not None:
                best, score = record.ip, (1, True, 0, 0)
            if best != record.name:
                record.name = best
                changed += 1
        return changed

    def drop_noise(self, predicate) -> list[str]:
        """Remove records whose address is not part of the real network."""
        removed: list[str] = []
        for device_id, record in list(self.records.items()):
            if predicate(record.ip) and not any(
                service.source in ("mdns", "ssdp")
                for service in record.services.values()
            ):
                self.remove(device_id)
                removed.append(device_id)
        return removed

    def drop_source_only(self, source: str, active_keys: set[str]) -> list[str]:
        """Drop records seen through one channel only, when that channel no longer lists them.

        Used by the push-style channels (MQTT announcements, BLE advertisements):
        a device that stopped being announced there should not linger in the
        ledger just because it was once stored.
        """
        removed: list[str] = []
        for device_id, record in list(self.records.items()):
            if not record.services:
                continue
            if {service.source for service in record.services.values()} != {source}:
                continue
            if any(key in active_keys for key in record.services):
                continue
            self.remove(device_id)
            removed.append(device_id)
        return removed

    def ignore(self, device_id: str, ignored: bool = True) -> bool:
        """Hide a device from the panel; scans keep refreshing it underneath."""
        record = self.get(device_id)
        if record is None:
            return False
        record.ignored = ignored
        return True

    def remove(self, device_id: str) -> bool:
        """Drop a device and forget its aliases."""
        record = self.records.pop(device_id, None)
        if record is None:
            return False
        for alias, mapped in list(self._index.items()):
            if mapped == device_id:
                self._index.pop(alias, None)
        return True

    def find(
        self, *, mac: str | None = None, ip: str | None = None
    ) -> DeviceRecord | None:
        """Look a record up by MAC or address without creating anything."""
        for alias in (
            f"mac:{normalize_mac(mac)}" if mac else "",
            f"ip:{normalize_ip(ip)}" if ip else "",
        ):
            if not alias:
                continue
            record = self.records.get(self._index.get(alias, ""))
            if record is not None:
                return record
        return None

    def set_identity(
        self,
        device_id: str,
        *,
        hostname: str | None = None,
        host: str | None = None,
        name: str | None = None,
    ) -> bool:
        """Record what the DHCP table says about a device.

        Only fields that were empty are filled: a live scan is better evidence
        than a lease row, so nothing observed on the wire is overwritten.
        """
        record = self.get(device_id)
        if record is None:
            return False
        changed = False
        hostname = normalize_host(hostname)
        if hostname and record.hostname != hostname:
            record.hostname = hostname
            changed = True
        if host and record.host != host:
            record.host = normalize_host(host) or record.host
            changed = True
        if name and not record.name_override and _name_quality(name) > _name_quality(record.name):
            record.name = name
            changed = True
        return changed

    def drop_lease_identity(self) -> int:
        """Forget everything a pasted DHCP table claimed.

        Hostnames learned from a lease are dropped, but only when the stored
        value still equals what the lease said: a hostname a live scan proved
        afterwards must not be thrown away with it.
        """
        cleared = 0
        for record in self.records.values():
            keys = [
                key for key, service in record.services.items() if service.source == "lease"
            ]
            if not keys:
                continue
            claimed = {
                normalize_host(service.props.get("hostname"))
                for key in keys
                for service in (record.services.get(key),)
                if service is not None
            }
            claimed.discard(None)
            for key in keys:
                record.services.pop(key, None)
            # Compare in the same normalised form the lease was stored in:
            # the table keeps the device's capitalisation, the record does not.
            if record.hostname and normalize_host(record.hostname) in claimed:
                record.hostname = None
            if record.host and normalize_host(record.host) in claimed:
                record.host = None
            if record.name and normalize_host(record.name) in claimed:
                record.name = ""
            cleared += 1
        if cleared:
            self.normalize_names()
        return cleared

    def get(self, device_id: str) -> DeviceRecord | None:
        """Return a record by id."""
        return self.records.get(device_id)
