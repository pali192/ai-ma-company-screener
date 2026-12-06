import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit


def public_ip(address: str) -> str:
    ip = ipaddress.ip_address(address)
    if ip.version == 6 and (
        ip.ipv4_mapped
        or ip.sixtofour
        or ip.teredo
        or ip in ipaddress.ip_network("64:ff9b::/96")
        or ip in ipaddress.ip_network("64:ff9b:1::/48")
    ):
        raise ValueError("Translated IP addresses are prohibited")
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise ValueError("Only public unicast IP addresses are allowed")
    return str(ip)


def normalize_url(value: str) -> str:
    value = value.strip()
    if (
        not value
        or len(value) > 2048
        or any(ord(char) < 33 or ord(char) == 127 for char in value)
        or "\\" in value
    ):
        raise ValueError("Enter a valid website URL")
    try:
        parts = urlsplit(value if "://" in value else "https://" + value)
        host = (parts.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
        port = parts.port
    except (ValueError, UnicodeError) as error:
        raise ValueError("Enter a valid website URL") from error
    if (
        parts.scheme not in ("http", "https")
        or parts.username is not None
        or port not in (None, 443 if parts.scheme == "https" else 80)
    ):
        raise ValueError("Use HTTP(S) without credentials or a custom port")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if (
            len(host) > 253
            or len(labels) < 2
            or not re.search(r"[a-z]", labels[-1])
            or re.fullmatch(r"0x[0-9a-f]+", labels[-1])
            or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
            or labels[-1] in {"localhost", "local", "internal", "home", "lan", "onion"}
        ):
            raise ValueError("Enter a public website hostname")
    else:
        host = public_ip(str(address))
    authority = f"[{host}]" if ":" in host else host
    return urlunsplit((parts.scheme, authority, parts.path or "/", parts.query, ""))


def site_key(website: str) -> str:
    return (urlsplit(website).hostname or "").removeprefix("www.")
