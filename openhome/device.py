import asyncio
import base64
from time import monotonic
import html
import re
import struct
from urllib.parse import urljoin, urlparse
from xml.sax.saxutils import escape

import aiohttp

from settings import settings

OPENHOME_PREFIX = "urn:av-openhome-org:service:"

# What PlexLinn needs from a player: Playlist holds the window, Time and Info
# report progress and the current track, Product selects the Playlist source,
# Volume does volume and mute. All five are evented, which is what lets PlexLinn
# follow the player without polling it.
REQUIRED_SERVICES = ("Product", "Playlist", "Time", "Info", "Volume")
EVENTED_SERVICES = REQUIRED_SERVICES
# Linn's own services, used when a player has them: Exakt2 holds its Space
# Optimisation settings and says when they change.
LINN_PREFIX = "urn:linn-co-uk:service:"
LINN_SERVICES = ("Exakt2",)

SUBSCRIBE_SECONDS = 300
# How soon to try again after a subscription failed.
RETRY_SECONDS = 15
# The least time between checks prompted by the player announcing itself. It
# announces itself as it boots, and again every few minutes.
CHECK_SECONDS = 60
# The longest wait between attempts to reach a player that is not answering,
# such as one switched off. Its announcement when it comes back is what gets
# it picked up again promptly; this only covers a missed announcement.
MAX_RETRY_SECONDS = 300

# Linn players can stop answering control requests for 20 seconds or more
# while still playing and still sending events, so a request is given that long
# before it counts as failed. Requests are not retried: an Insert that was
# applied but whose answer was lost would add the track twice.
CONTROL_TIMEOUT = 30

devices = []

_session = None


def session():
    """The HTTP session for talking to players, one connection per request.

    Linn players stop serving a kept-alive connection while leaving it open,
    so a request sent on a reused connection waits unread until it times out,
    while a fresh connection is answered at once. Seen live: a playlist load
    stuck for 30 seconds behind 649 unread bytes.
    """
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(force_close=True))
    return _session


class OpenHomeError(Exception):
    pass


def decode_id_array(value):
    """Playlist.IdArray: base64 of big-endian 32-bit track ids."""
    raw = base64.b64decode(value or "")
    return list(struct.unpack(f">{len(raw) // 4}I", raw[:len(raw) // 4 * 4]))


def parse_properties(body: str):
    """The properties of a GENA event, as {name: value}.

    OpenHome events carry each state variable as its own element, unlike the
    LastChange document UPnP AV uses. An empty value can arrive self-closed.
    """
    props = {k: html.unescape(v) for k, v in
             re.findall(r"<e:property>\s*<(\w+)>(.*?)</\1>\s*</e:property>", body, re.S)}
    for k in re.findall(r"<e:property>\s*<(\w+)\s*/>\s*</e:property>", body):
        props.setdefault(k, "")
    return props


def parse_response(body: str):
    """A SOAP response's output arguments: its only unprefixed elements."""
    return {k: html.unescape(v) for k, v in re.findall(r"<(\w+)>([^<]*)</\1>", body)}


class OpenHomeDevice(object):

    def __init__(self, location_url):
        self.location_url = location_url
        self.name = None
        self.model = settings.product
        self.uuid = None
        self.ip = None
        self.services = {}
        # Called as listener(service, properties) for every event received.
        self.listeners = []
        self._sids = {}
        self._subscribe_task = None
        # Set when a subscription was lost (the player restarted, lost power,
        # or stopped answering), until a listener has seen what the player
        # holds now. A player that lost power comes back with an empty
        # playlist.
        self.lost_contact = False
        self._check = asyncio.Event()
        self._last_check = 0
        # Consecutive rounds in which no subscription could be made, and the
        # last error, so an absent player is logged once, not every attempt.
        self._failed_rounds = 0
        self._last_error = None
        self._said_goodbye = False

    async def get_data(self):
        if self.services:
            return
        async with session().get(self.location_url, timeout=aiohttp.ClientTimeout(total=10)) as response:
            response.raise_for_status()
            xml = await response.text()
        udn = re.search(r"<UDN>\s*uuid:([^<\s]+)", xml)
        name = re.search(r"<friendlyName>([^<]*)", xml)
        services = {}
        for block in re.findall(r"<service>(.*?)</service>", xml, re.S):
            service_type = re.search(r"<serviceType>\s*([^<\s]+)", block)
            if not service_type:
                continue
            kind = service_type.group(1)
            if not kind.startswith(OPENHOME_PREFIX) and not (
                    kind.startswith(LINN_PREFIX) and kind.split(":")[-2] in LINN_SERVICES):
                continue
            control = re.search(r"<controlURL>\s*([^<\s]+)", block)
            event = re.search(r"<eventSubURL>\s*([^<\s]+)", block)
            services[service_type.group(1).split(":")[-2]] = dict(
                type=service_type.group(1),
                control=urljoin(self.location_url, control.group(1)) if control else None,
                event=urljoin(self.location_url, event.group(1)) if event else None)
        missing = [s for s in REQUIRED_SERVICES if s not in services]
        if not udn or not name or missing:
            raise OpenHomeError(f"not an OpenHome player {self.location_url}"
                                + (f", missing {', '.join(missing)}" if missing else ""))
        self.uuid = udn.group(1)
        self.ip = urlparse(self.location_url).hostname
        self.name = settings.dlna_name_alias(self.uuid, html.unescape(name.group(1)), self.ip)
        self.services = services

    async def action(self, service: str, action: str, **args):
        """Invoke an action and return its output arguments."""
        s = self.services[service]
        body = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in args.items())
        envelope = ('<?xml version="1.0" encoding="utf-8"?>'
                    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                    's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
                    f'<u:{action} xmlns:u="{s["type"]}">{body}</u:{action}></s:Body></s:Envelope>')
        headers = {"Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"{s["type"]}#{action}"'}
        async with session().post(s["control"], data=envelope.encode("utf-8"), headers=headers,
                               timeout=aiohttp.ClientTimeout(total=CONTROL_TIMEOUT)) as response:
            text = await response.text()
            if response.status != 200:
                reason = re.search(r"<errorDescription>([^<]*)", text)
                raise OpenHomeError(f"{self.name} {service}.{action} failed {response.status}"
                                    + (f": {reason.group(1)}" if reason else ""))
        return parse_response(text)

    def callback_url(self, service):
        return f"http://{settings.host_ip}:{settings.http_port}/openhome/callback/{self.uuid}/{service}"

    def start(self):
        if self._subscribe_task is None or self._subscribe_task.done():
            self._subscribe_task = asyncio.create_task(self._subscribe_loop(), name=f"openhome sub {self.name}")

    async def _subscribe_loop(self):
        while True:
            evented = self.evented_services
            await asyncio.gather(*[self._subscribe(s) for s in evented])
            # A failed renewal leaves the old subscription running out half way
            # through the usual wait, so one more failure would mean a gap in
            # events. Try again soon instead.
            missing = [s for s in evented if not self._sids.get(s)]
            await self._wait(self._next_wait(missing))

    @property
    def evented_services(self):
        """The services to follow: OpenHome's, and Linn's where it has them."""
        return EVENTED_SERVICES + tuple(s for s in LINN_SERVICES if s in (self.services or {}))

    def _next_wait(self, missing):
        """How long until the next round, logging a player going and coming back."""
        if not missing:
            if self._failed_rounds:
                print(f"{self.name} is answering again")
            self._failed_rounds = 0
            self._said_goodbye = False
            return SUBSCRIBE_SECONDS // 2
        if len(missing) < len(self.evented_services):
            # Some subscriptions made: a busy player, not an absent one.
            return RETRY_SECONDS
        self._failed_rounds += 1
        if self._failed_rounds == 1:
            print(f"{self.name} is not answering ({self._last_error!r}), will keep trying")
        if self._said_goodbye:
            return MAX_RETRY_SECONDS
        return min(RETRY_SECONDS * 2 ** (self._failed_rounds - 1), MAX_RETRY_SECONDS)

    def said_goodbye(self):
        """The player announced it is going away (ssdp:byebye): stop trying to
        reach it until it announces itself again."""
        if not self._said_goodbye:
            print(f"{self.name} said goodbye")
        self._said_goodbye = True
        # Its subscriptions go with it, and when it is back it may have lost
        # its playlist.
        self.lost_contact = True
        for listener in list(self.listeners):
            try:
                listener("Goodbye", {})
            except Exception as e:
                print(f"{self.name} goodbye handler error {e!r}")

    async def _wait(self, seconds):
        """Wait until the subscriptions are next due, or a check is asked for."""
        try:
            await asyncio.wait_for(self._check.wait(), seconds)
        except asyncio.TimeoutError:
            pass
        self._check.clear()

    def check_soon(self):
        """Renew the subscriptions now, as the player has announced itself.

        A player that lost power forgets its subscriptions and its playlist.
        Renewing at once finds that out (the player answers 412) as soon as
        it is back, rather than at the next renewal, minutes later. Its boot
        id cannot tell a restart from its routine announcements (Linn players
        always send 1), so every announcement prompts a check, at most one a
        minute.
        """
        if monotonic() - self._last_check < CHECK_SECONDS and not self._failed_rounds:
            return
        self._last_check = monotonic()
        self._said_goodbye = False
        self._check.set()

    async def _subscribe(self, service):
        """Subscribe, or renew the existing subscription, to one service's events."""
        if not settings.host_ip:
            return
        sid = self._sids.get(service)
        headers = {"TIMEOUT": f"Second-{SUBSCRIBE_SECONDS}"}
        if sid:
            headers["SID"] = sid
        else:
            headers.update({"CALLBACK": f"<{self.callback_url(service)}>", "NT": "upnp:event"})
        try:
            async with session().request("SUBSCRIBE", self.services[service]["event"], headers=headers,
                                      timeout=aiohttp.ClientTimeout(total=CONTROL_TIMEOUT)) as response:
                if response.status == 412 and sid:
                    # The player has forgotten the subscription (it restarted,
                    # or a renewal came too late): start a new one.
                    self._sids.pop(service, None)
                    self.lost_contact = True
                    return await self._subscribe(service)
                response.raise_for_status()
                self._sids[service] = response.headers.get("SID")
        except Exception as e:
            # Start again from scratch next time round rather than renew a
            # subscription that may no longer exist.
            self._sids.pop(service, None)
            self.lost_contact = True
            self._last_error = e
            if not self._failed_rounds:
                print(f"{self.name} {service} subscribe failed, retrying: {e!r}")

    def on_event(self, service, body: str):
        props = parse_properties(body)
        for listener in list(self.listeners):
            try:
                listener(service, props)
            except Exception as e:
                print(f"{self.name} {service} event handler error {e!r}")

    async def close(self):
        if self._subscribe_task is not None:
            self._subscribe_task.cancel()
            self._subscribe_task = None

        async def unsubscribe(service, sid):
            try:
                async with session().request("UNSUBSCRIBE", self.services[service]["event"], headers={"SID": sid},
                                          timeout=aiohttp.ClientTimeout(total=5)):
                    pass
            except Exception:
                pass

        await asyncio.gather(*[unsubscribe(s, sid) for s, sid in self._sids.items() if sid])
        self._sids.clear()

    def __str__(self):
        return self.name

    def __repr__(self):
        return f"OpenHome Device {self.name} {self.ip}"

    def __eq__(self, other):
        return isinstance(other, OpenHomeDevice) and self.uuid == other.uuid

    def __hash__(self):
        return hash(self.uuid)


async def get_device_data():
    await asyncio.gather(*[device.get_data() for device in devices], return_exceptions=True)


async def get_device_by_uuid(uuid):
    for device in devices:
        if device.uuid == uuid:
            return device
    return None
