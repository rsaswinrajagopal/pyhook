"""The SSRF check: an endpoint URL must not point PyHook at its own network."""

import asyncio
import socket
from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit

from pyhook.config import ENVIRONMENT, MOCK_RECEIVER_URL

BLOCKED_NETWORKS = [
    ip_network("10.0.0.0/8"),
    ip_network("172.16.0.0/12"),
    ip_network("192.168.0.0/16"),
    ip_network("127.0.0.0/8"),
    ip_network("169.254.0.0/16"),  # includes the cloud metadata address 169.254.169.254
    ip_network("::1/128"),
    ip_network("fc00::/7"),
]


async def is_public_url(url: str) -> bool:
    """True if the URL is https and every address its host resolves to is public."""
    if ENVIRONMENT == "dev" and url.startswith(MOCK_RECEIVER_URL + "/"):
        return True
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            return False
        loop = asyncio.get_running_loop()
        addresses = await loop.getaddrinfo(parts.hostname, parts.port or 443)
    except ValueError, socket.gaierror:
        return False
    for _family, _type, _proto, _canonname, socket_address in addresses:
        address = ip_address(socket_address[0])
        for network in BLOCKED_NETWORKS:
            if address in network:
                return False
    return True
