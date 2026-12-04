import re
from time import monotonic

from openhome import OpenHomeDevice
from utils import pms_header, xml2dict, g, brief_error

PINS = 'https://plex.tv/api/v2/pins'
CHECKPINS = 'https://plex.tv/api/v2/pins/{pin_id}'
USER = 'https://plex.tv/api/v2/user'


class PinError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# plex.tv rate-limits PIN creation, so each renderer keeps its PIN until it
# expires or is used instead of getting a new one on every page load.
# uuid -> (code, pin id, monotonic expiry)
_pins = {}
# plex.tv PINs last 15 minutes; stop offering one a minute before that.
PIN_LIFETIME_SECONDS = 14 * 60


async def _raise_for_status(response, device: OpenHomeDevice):
    # plex.tv explains a rejection in the body (e.g. "X-Plex-Client-Identifier is
    # missing"), which raise_for_status() throws away.
    if response.ok:
        return
    body = await response.text()
    reasons = re.findall(r'message="([^"]*)"', body)
    reason = "; ".join(reasons) or body.strip()[:200] or response.reason
    raise PinError(f"plex.tv {response.status} for {device.name} "
                   f"(uuid={device.uuid!r}, model={device.model!r}): {reason}", response.status)


def cached_pin(uuid):
    """The unexpired PIN already issued for a renderer, as (code, id), or None."""
    pin = _pins.get(uuid)
    if pin is None or monotonic() >= pin[2]:
        _pins.pop(uuid, None)
        return None
    return pin[0], pin[1]


def forget_pin(uuid):
    _pins.pop(uuid, None)


async def pin_for(device: OpenHomeDevice):
    """The renderer's current PIN, asking plex.tv for one only if it has none."""
    pin = cached_pin(device.uuid)
    if pin is None:
        code, pin_id = await get_pin(device)
        _pins[device.uuid] = (code, pin_id, monotonic() + PIN_LIFETIME_SECONDS)
        pin = code, pin_id
    return pin


async def get_pin(device: OpenHomeDevice):
    async with g.http.post(PINS, headers=pms_header(device)) as p:
        await _raise_for_status(p, device)
        d = xml2dict(await p.text())
        return d.pin['@code'], d.pin['@id']


async def get_user_title(token, device: OpenHomeDevice):
    """The Plex user (Home profile) a token belongs to, or None if unknown."""
    try:
        async with g.http.get(USER, headers={**pms_header(device), 'X-Plex-Token': token}) as p:
            if not p.ok:
                return None
            d = xml2dict(await p.text())
            return d.user['@title'] or d.user['@username'] or None
    except Exception as e:
        print(f"could not look up the plex.tv user for {device.name}: {brief_error(e)}")
        return None


async def check_pin(pin_id, device: OpenHomeDevice):
    async with g.http.get(CHECKPINS.format(pin_id=pin_id), headers=pms_header(device)) as p:
        await _raise_for_status(p, device)
        d = xml2dict(await p.text())
        return d.pin['@authToken']
