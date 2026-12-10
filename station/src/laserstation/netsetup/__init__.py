"""Wi-Fi auto-hotspot and captive portal service (``laserstation.netsetup``)."""

from __future__ import annotations

from laserstation.netsetup.config import (
    DEFAULT_NETSETUP_CONFIG,
    NetsetupConfig,
    default_hostname,
    load_netsetup_config,
    netsetup_config_from_dict,
    wifi_qr_payload,
)
from laserstation.netsetup.daemon import (
    NetsetupDaemon,
    connected_status_document,
    hotspot_status_document,
    write_status_file,
)
from laserstation.netsetup.nm import (
    HOTSPOT_CONN_NAME,
    ActiveConnection,
    AuthBackend,
    NetworkBackend,
    NmcliBackend,
    ScannedNetwork,
    WebdAuthBackend,
)
from laserstation.netsetup.portal import (
    CAPTIVE_PROBE_PATHS,
    ConnectRequest,
    PortalApp,
    PortalError,
    PortalServerHandle,
    PortalSnapshot,
)

__all__ = [
    "CAPTIVE_PROBE_PATHS",
    "DEFAULT_NETSETUP_CONFIG",
    "HOTSPOT_CONN_NAME",
    "ActiveConnection",
    "AuthBackend",
    "ConnectRequest",
    "NetsetupConfig",
    "NetsetupDaemon",
    "NetworkBackend",
    "NmcliBackend",
    "PortalApp",
    "PortalError",
    "PortalServerHandle",
    "PortalSnapshot",
    "ScannedNetwork",
    "WebdAuthBackend",
    "connected_status_document",
    "default_hostname",
    "hotspot_status_document",
    "load_netsetup_config",
    "netsetup_config_from_dict",
    "wifi_qr_payload",
    "write_status_file",
]
