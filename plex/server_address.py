"""Finding a Plex server's IPv4 address on the local network.

A controller on IPv6 names the server by its IPv6 plex.direct address, which
players that only do IPv4 cannot fetch from. plex.tv lists every address a
server can be reached at, so the server's local IPv4 address can be looked up
there instead of having to be configured, and follows the server if its
address changes.
"""
import ipaddress
from time import monotonic

import aiohttp

from settings import settings
from utils import g, brief_error

RESOURCES = "https://plex.tv/api/v2/resources?includeHttps=1&includeIPv6=1"

# How long a server's addresses are trusted before plex.tv is asked again.
CACHE_SECONDS = 3600

# machine id -> (monotonic expiry, [local IPv4 addresses])
_cache = {}


def _tokens(preferred_uuid=None):
    """Linked plex.tv tokens, those for one player first, one per user."""
    data = settings.load_data()
    uuids = ([preferred_uuid] if preferred_uuid in data else []) + [u for u in data if u != preferred_uuid]
    tokens, users = [], set()
    for uuid in uuids:
        for link in settings.get_links_for_uuid(uuid):
            if link["user"] not in users or link["user"] is None:
                users.add(link["user"])
                tokens.append(link["token"])
    return tokens


def _local_ipv4(connections):
    found = []
    for c in connections or []:
        if not c.get("local") or c.get("relay") or c.get("IPv6"):
            continue
        try:
            address = str(ipaddress.IPv4Address(c.get("address")))
        except ValueError:
            continue
        if address not in found:
            found.append(address)
    return found


async def local_ipv4_addresses(machine_id, preferred_uuid=None):
    """The server's local IPv4 addresses as plex.tv lists them, or []."""
    cached = _cache.get(machine_id)
    if cached and monotonic() < cached[0]:
        return cached[1]
    for token in _tokens(preferred_uuid):
        headers = {"X-Plex-Token": token, "X-Plex-Client-Identifier": settings.product,
                   "X-Plex-Product": settings.product, "Accept": "application/json"}
        try:
            async with g.http.get(RESOURCES, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status != 200:
                    continue
                resources = await r.json()
        except Exception as e:
            print(f"could not ask plex.tv for the server's addresses: {brief_error(e)}")
            continue
        for resource in resources:
            if resource.get("clientIdentifier") == machine_id:
                addresses = _local_ipv4(resource.get("connections"))
                _cache[machine_id] = (monotonic() + CACHE_SECONDS, addresses)
                return addresses
    return []


def closest(addresses, player_ip):
    """The address sharing the longest prefix with the player's.

    A server usually lists more than one local IPv4 address, such as Docker
    bridges alongside its LAN address, and only the one on the player's
    network is any use to it.
    """
    if not addresses:
        return None
    try:
        player = int(ipaddress.IPv4Address(player_ip))
    except (ValueError, TypeError):
        return addresses[0]
    return min(addresses, key=lambda a: int(ipaddress.IPv4Address(a)) ^ player)
