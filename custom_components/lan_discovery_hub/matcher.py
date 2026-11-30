"""Resolve LAN fingerprints to Home Assistant integrations.

Three layers are consulted, in this order:

1. a user supplied map (``<config>/lan_discovery_hub_map.json``) so the owner
   can always override anything;
2. Home Assistant's own generated matcher tables, so a fingerprint is mapped to
   exactly the integration core would have used;
3. this repository's curated ``integration_map.json``, which covers third-party
   integrations that are not part of the core image — the gap the official
   discovery cannot fill.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatch
import json
import logging
from pathlib import Path
from typing import Any

from .i18n import EN, STRINGS
from .const import (
    SOURCE_BLE,
    SOURCE_MDNS,
    SOURCE_MQTT,
    SOURCE_PROBE,
    SOURCE_SERIAL,
    SOURCE_SSDP,
)

_LOGGER = logging.getLogger(__name__)

MATCH_CORE = "core"
MATCH_CURATED = "curated"
MATCH_USER = "user"

USER_MAP_FILENAME = "lan_discovery_hub_map.json"


@dataclass(slots=True)
class Match:
    """The integration a device should be added through."""

    domain: str
    integration: str | None
    repo: str | None
    source: str
    # "exact" comes from a fingerprint the device itself advertised; "weak" is
    # inferred from an open port and must never drive an install prompt.
    confidence: str = "exact"
    evidence: str = ""


# Open ports that a device cannot advertise any other way. Only integrations
# whose setup talks to that port are listed; everything else is a label for the
# panel, never a suggestion.
PORT_DOMAIN_HINTS: dict[int, tuple[str, str]] = {
    3493: ("nut", "NUT monitor"),
    1883: ("mqtt", "MQTT broker"),
    8883: ("mqtt", "MQTT over TLS"),
    32400: ("plex", "Plex media server"),
    5000: ("synology_dsm", "Synology DSM"),
    5001: ("synology_dsm", "Synology DSM (HTTPS)"),
    6053: ("esphome", "ESPHome native API"),
}



def _load_json(path: Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as err:
        _LOGGER.warning("无法读取映射文件 %s: %s", path, err)
        return []
    if not isinstance(raw, list):
        _LOGGER.warning("映射文件 %s 顶层必须是数组", path)
        return []
    return [entry for entry in raw if isinstance(entry, dict)]


class IntegrationMatcher:
    """Matches observations against known integrations."""

    def __init__(self, config_dir: str) -> None:
        """Load curated and user maps."""
        self._config_dir = Path(config_dir)
        # Loaded lazily (or ahead of time through async_load_maps) so setup
        # never does blocking file I/O inside the event loop.
        self._curated: list[dict[str, Any]] | None = None
        self._user: list[dict[str, Any]] | None = None
        # Filled once during setup, in the executor. Matching runs per
        # observation and must never touch the filesystem.
        self._display_names: dict[str, str] = {}
        self._installed: set[str] | None = None
        self._lang = EN

    def _read_maps(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        package_dir = Path(__file__).parent
        return (
            _load_json(package_dir / "integration_map.json"),
            _load_json(self._config_dir / USER_MAP_FILENAME),
        )

    def _ensure_maps(self) -> None:
        """Map access for callers that were never awaited through setup.

        It must not read files: this runs inside the event loop, and an
        unloaded map only means "no curated fingerprints yet", never a reason
        to block the loop.
        """
        if self._curated is None:
            self._curated = []
        if self._user is None:
            self._user = []

    async def async_load_maps(self, hass: Any) -> None:
        """Read the curated/user maps in the executor."""
        self._curated, self._user = await hass.async_add_executor_job(self._read_maps)

    def _scan_installed(self, config_dir: str | None) -> tuple[set[str], dict[str, str]]:
        """Domains that exist here and their manifest names (blocking, executor only).

        HA flags any ``Path.read_text`` that happens inside the event loop, so
        this runs once at setup and matching then works from plain dicts.
        """
        domains: set[str] = set()
        names: dict[str, str] = {}
        roots: list[Path] = []
        try:
            import homeassistant  # noqa: PLC0415

            core_dir = getattr(homeassistant, "__file__", None)
            if core_dir:
                roots.append(Path(core_dir).parent / "components")
        except (ImportError, OSError):  # pragma: no cover
            pass
        if config_dir:
            roots.append(Path(config_dir) / "custom_components")
        for root in roots:
            try:
                entries = list(root.iterdir())
            except OSError:  # pragma: no cover
                continue
            for entry in entries:
                if not entry.is_dir():
                    continue
                domains.add(entry.name)
                if entry.name in names:
                    continue
                manifest = entry / "manifest.json"
                try:
                    data = json.loads(manifest.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                label = data.get("name")
                if isinstance(label, str) and label:
                    names[entry.name] = label
        return domains, names

    async def async_load_installed(self, hass: Any) -> None:
        """Scan installed domains and manifest names off the event loop."""
        config_dir = None
        try:
            config_dir = hass.config.config_dir
        except AttributeError:  # pragma: no cover
            pass
        installed, names = await hass.async_add_executor_job(
            self._scan_installed, config_dir
        )
        self._installed = installed
        self._display_names = names

    # ------------------------------------------------------------------ core

    @staticmethod
    def _zeroconf_table() -> dict[str, list[dict[str, Any]]]:
        try:
            from homeassistant.generated.zeroconf import (  # noqa: PLC0415
                ZEROCONF as ZEROCONF_MATCHERS,
            )
        except ImportError:  # pragma: no cover - very old core
            return {}
        return ZEROCONF_MATCHERS if isinstance(ZEROCONF_MATCHERS, dict) else {}

    @staticmethod
    def _ssdp_table() -> dict[str, list[dict[str, Any]]]:
        try:
            from homeassistant.generated.ssdp import (  # noqa: PLC0415
                SSDP as SSDP_MATCHERS,
            )
        except ImportError:  # pragma: no cover - very old core
            return {}
        return SSDP_MATCHERS if isinstance(SSDP_MATCHERS, dict) else {}

    def mdns_service_types(self) -> list[str]:
        """Every mDNS service type worth browsing.

        The generated core table gives us the types HA itself would listen to;
        curated and user entries add third-party ones that core does not know.
        """
        types = {str(key) for key in self._zeroconf_table()}
        self._ensure_maps()
        for entry in (*self._curated, *self._user):
            if entry.get("source") != SOURCE_MDNS:
                continue
            kind = entry.get("kind")
            if kind and str(kind) != "*":
                types.add(str(kind))
        return sorted(types)

    # --------------------------------------------------------------- matching

    def resolve(self, observation: Any) -> Match | None:
        """Return the integration this observation belongs to."""
        if observation.source in (SOURCE_BLE, SOURCE_SERIAL):
            domain = observation.props.get("vendor_domain")
            if domain:
                return Match(
                    domain=str(domain),
                    integration=None,
                    repo=observation.props.get("vendor_repo"),
                    source=MATCH_CURATED,
                    evidence=self._t("evidence.vendor_domain"),
                )
            return None
        if observation.source == SOURCE_MQTT:
            # Anything announced on the broker is adopted by the MQTT integration
            # itself; the row is here so the owner can see it before it lands.
            return Match(
                domain="mqtt",
                integration=self._t("evidence.mqtt_claim"),
                repo=None,
                source=MATCH_CORE,
                evidence=self._t("evidence.mqtt_topic"),
            )

        for layer, entries in (
            (MATCH_USER, self._user or []),
            (MATCH_CURATED, self._curated or []),
        ):
            match = self._match_entries(entries, observation, layer)
            if match is not None:
                return match

        if observation.source == SOURCE_MDNS:
            return self._match_mdns_core(observation)
        if observation.source == SOURCE_SSDP:
            return self._match_ssdp_core(observation)
        if observation.source == SOURCE_PROBE:
            return self._match_ports(observation)
        return None

    def _match_ports(self, observation: Any) -> Match | None:
        """Infer an integration from the ports a probe found.

        A port is a much weaker signal than a service type, so the result is
        marked ``weak``: it may name a suggestion in the panel but is never
        allowed to trigger an install.
        """
        ports = observation.props.get("ports")
        if not isinstance(ports, (list, tuple)):
            return None
        for port in ports:
            try:
                number = int(port)
            except (TypeError, ValueError):
                continue
            hint = PORT_DOMAIN_HINTS.get(number)
            if hint is None:
                continue
            domain, label = hint
            from .registry import port_label  # noqa: PLC0415 - avoid an import cycle

            shown = port_label(number, self._lang) or label
            return Match(
                domain=domain,
                integration=None,
                repo=None,
                source=MATCH_CURATED,
                confidence="weak",
                evidence=self._t("evidence.port", port=number, label=shown),
            )
        return None

    def _match_mdns_core(self, observation: Any) -> Match | None:
        matchers = self._zeroconf_table().get(observation.kind) or []
        for matcher in matchers:
            domain = matcher.get("domain")
            if not domain:
                continue
            name_pattern = matcher.get("name")
            if name_pattern and not fnmatch(
                observation.detail.lower(), str(name_pattern).lower()
            ):
                continue
            if not self._props_match(matcher.get("properties"), observation.props):
                continue
            return Match(
                domain=domain,
                integration=None,
                repo=None,
                source=MATCH_CORE,
                evidence=f"mDNS {observation.kind}",
            )
        return None

    def _match_ssdp_core(self, observation: Any) -> Match | None:
        matchers = self._ssdp_table().get(observation.kind) or []
        headers = {
            "st": observation.kind,
            "usn": observation.detail,
            "server": str(observation.props.get("server") or ""),
            "manufacturer": str(observation.props.get("manufacturer") or ""),
            "model": str(observation.props.get("model") or ""),
            "devicetype": str(observation.props.get("device_type") or ""),
        }
        for matcher in matchers:
            domain = matcher.get("domain")
            if not domain:
                continue
            if self._ssdp_matcher_matches(matcher, headers):
                return Match(
                    domain=domain,
                    integration=None,
                    repo=None,
                    source=MATCH_CORE,
                    evidence=f"SSDP {observation.kind}",
                )
        return None

    @staticmethod
    def _ssdp_matcher_matches(
        matcher: dict[str, Any], headers: dict[str, str]
    ) -> bool:
        checked = False
        for key, pattern in matcher.items():
            if key == "domain":
                continue
            actual = headers.get(key.lower())
            if actual is None:
                return False
            checked = True
            expected = str(pattern).lower()
            if expected.endswith("*"):
                if not actual.lower().startswith(expected[:-1]):
                    return False
            elif actual.lower() != expected:
                return False
        return checked

    def _match_entries(
        self, entries: list[dict[str, Any]], observation: Any, layer: str
    ) -> Match | None:
        for entry in entries:
            source = entry.get("source")
            if source and source != observation.source:
                continue
            kind = entry.get("kind")
            if kind and str(kind) != "*" and not fnmatch(
                observation.kind.lower(), str(kind).lower()
            ):
                continue
            name_pattern = entry.get("name")
            if name_pattern and not fnmatch(
                observation.detail.lower(), str(name_pattern).lower()
            ):
                continue
            if not self._props_match(entry.get("props"), observation.props):
                continue
            domain = entry.get("domain")
            if not domain:
                continue
            return Match(
                domain=str(domain),
                integration=entry.get("integration"),
                repo=entry.get("repo"),
                source=layer,
                evidence=f"{observation.source} {observation.kind}"
                if observation.source in (SOURCE_MDNS, SOURCE_SSDP)
                else f"{observation.source} {observation.detail}",
            )
        return None

    @staticmethod
    def _props_match(
        expected: dict[str, Any] | None, actual: dict[str, Any]
    ) -> bool:
        if not expected:
            return True
        for key, pattern in expected.items():
            value = actual.get(key)
            if value is None:
                return False
            value_str = str(value).lower()
            pattern_str = str(pattern).lower()
            if pattern_str.endswith("*"):
                if not value_str.startswith(pattern_str[:-1]):
                    return False
            elif value_str != pattern_str:
                return False
        return True

    # ------------------------------------------------------------- available

    def integration_present(self, hass: Any, domain: str) -> bool:
        """Whether the integration exists in this installation at all.

        Answered from the set scanned at setup. An unknown answer returns True
        on purpose: telling the owner to install something already present is
        worse than offering the setup page of one that is missing.
        """
        if not domain:
            return False
        if self._installed is None:  # pragma: no cover - setup always fills it
            return True
        return domain in self._installed

    @property
    def installed_domains(self) -> set[str]:
        """Domains scanned at setup (empty before setup finishes)."""
        return set(self._installed or ())

    def set_language(self, lang: str) -> None:
        """Pick the language used for generated evidence text."""
        self._lang = lang

    def _t(self, key: str, **fmt: Any) -> str:
        text = (STRINGS.get(key) or {}).get(self._lang) or (STRINGS.get(key) or {}).get(EN, key)
        return text.format(**fmt) if fmt else text

    def display_name(self, hass: Any, domain: str) -> str | None:
        """Human readable integration name, from the setup-time scan only."""
        if not domain:
            return None
        return self._display_names.get(domain) or domain
