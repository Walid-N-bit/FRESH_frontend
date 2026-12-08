"""Discovery and representation of host communication paths."""

from __future__ import annotations

import logging
import socket
from dataclasses import dataclass, field

from shared.configuration import AppConfig
from shared.schemas import PathInfo

logger = logging.getLogger(__name__)


@dataclass
class NetworkPath:
    """One communication path bound to a host network interface/address."""

    path_id: str
    name: str
    target_host: str
    target_port: int
    interface: str | None = None
    source_ip: str | None = None
    available: bool = True
    last_error: str | None = None
    metadata: dict = field(default_factory=dict)

    def to_info(self) -> PathInfo:
        return PathInfo(
            path_id=self.path_id,
            name=self.name,
            interface=self.interface,
            source_ip=self.source_ip,
            target_host=self.target_host,
            target_port=self.target_port,
            available=self.available,
            last_error=self.last_error,
        )


def _is_usable_ipv4(address: str) -> bool:
    try:
        socket.inet_aton(address)
    except OSError:
        return False
    if address.startswith("127."):
        return False
    if address.startswith("169.254."):
        return False
    return True


class PathManager:
    """Builds the set of paths from manual configuration and host discovery.

    Manual paths take precedence over automatically discovered paths with the
    same identifier.  If no path is found, a single ``default`` path with no
    source-address binding is returned so that the client remains usable.
    """

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.default_host, self.default_port = config.probe_target()
        self._paths: dict[str, NetworkPath] = {}

    @property
    def paths(self) -> list[NetworkPath]:
        return list(self._paths.values())

    def get(self, path_id: str) -> NetworkPath | None:
        return self._paths.get(path_id)

    def discover(self) -> list[NetworkPath]:
        discovered: dict[str, NetworkPath] = {}

        if self.config.paths.auto_discover:
            discovered.update(self._auto_discover())

        for manual in self.config.paths.manual:
            if not manual.enabled:
                continue
            target_host = manual.target_host or self.default_host
            target_port = manual.target_port or self.default_port
            discovered[manual.path_id] = NetworkPath(
                path_id=manual.path_id,
                name=manual.name or manual.path_id,
                interface=manual.interface,
                source_ip=manual.source_ip,
                target_host=target_host,
                target_port=target_port,
                metadata={"source": "manual"},
            )

        if not discovered:
            logger.warning("No network paths discovered; falling back to the default route")
            discovered["default"] = NetworkPath(
                path_id="default",
                name="Default route",
                interface=None,
                source_ip=None,
                target_host=self.default_host,
                target_port=self.default_port,
                metadata={"source": "fallback"},
            )

        # Preserve availability/last-error state for unchanged paths.
        for path_id, path in discovered.items():
            previous = self._paths.get(path_id)
            if previous and previous.source_ip == path.source_ip:
                path.available = previous.available
                path.last_error = previous.last_error

        self._paths = discovered
        return list(self._paths.values())

    def _auto_discover(self) -> dict[str, NetworkPath]:
        include = set(self.config.paths.include_interfaces)
        exclude = set(self.config.paths.exclude_interfaces)
        result: dict[str, NetworkPath] = {}
        try:
            import psutil
        except ImportError:  # pragma: no cover - psutil is a declared dependency
            logger.warning("psutil is not installed; automatic path discovery is unavailable")
            return result

        try:
            addresses = psutil.net_if_addrs()
            stats = psutil.net_if_stats()
        except Exception as exc:  # pragma: no cover - platform dependent
            logger.warning("Network interface discovery failed: %s", exc)
            return result

        for interface, entries in addresses.items():
            if interface in exclude:
                continue
            if include and interface not in include:
                continue
            if interface == "lo" or interface.startswith("lo"):
                continue
            status = stats.get(interface)
            if status is not None and not status.isup:
                continue

            ipv4 = next(
                (
                    entry.address
                    for entry in entries
                    if getattr(entry, "family", None) == socket.AF_INET
                    and _is_usable_ipv4(entry.address)
                ),
                None,
            )
            if not ipv4:
                continue

            path_id = interface
            result[path_id] = NetworkPath(
                path_id=path_id,
                name=interface,
                interface=interface,
                source_ip=ipv4,
                target_host=self.config.paths.target_host or self.default_host,
                target_port=self.config.paths.target_port or self.default_port,
                metadata={"source": "discovered"},
            )
        return result
