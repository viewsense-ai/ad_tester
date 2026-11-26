import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

from app.errors import ApiError


def parse_public_url(raw: str):
    try:
        url = urlsplit(raw)
        if url.scheme not in ("http", "https"):
            raise ApiError(400, "INVALID_URL", "Use an absolute http:// or https:// URL.")
        if not url.hostname or url.username is not None or url.password is not None:
            raise ValueError("Missing host or embedded credentials")
        if any(character.isspace() for character in raw) or "\\" in raw:
            raise ValueError("Invalid URL characters")
        port = url.port or (443 if url.scheme == "https" else 80)
    except ValueError:
        raise ApiError(400, "INVALID_URL", "Enter a valid URL without embedded credentials.") from None

    hostname = url.hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith((".localhost", ".local", ".internal")):
        raise ApiError(400, "DESTINATION_BLOCKED", "Local and private destinations are blocked.")
    return hostname, port


def check_address(address: str):
    ip = ipaddress.ip_address(address.split("%")[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if not ip.is_global or ip.is_multicast:
        raise ApiError(400, "DESTINATION_BLOCKED", "Local and private destinations are blocked.")


async def validate_public_url(raw: str):
    hostname, port = parse_public_url(raw)
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        try:
            addresses = await asyncio.wait_for(
                asyncio.get_running_loop().getaddrinfo(hostname, port, type=socket.SOCK_STREAM),
                timeout=5,
            )
        except (OSError, TimeoutError):
            raise ApiError(502, "DNS_FAILED", "Could not resolve the website address.") from None
        if not addresses:
            raise ApiError(502, "DNS_FAILED", "Could not resolve the website address.")
        for address in addresses:
            check_address(address[4][0])
    else:
        check_address(hostname)
