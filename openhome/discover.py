import asyncio
import socket

from settings import settings
from openhome.device import devices

SSDP_BROADCAST_PORT = 1900
SSDP_BROADCAST_ADDR = "239.255.255.250"

# Only OpenHome players answer this, so printers, light bridges and the
# renderers' plain UPnP AV devices never have their descriptions fetched.
SEARCH_TARGET = "urn:av-openhome-org:service:Playlist:1"

SSDP_BROADCAST_PARAMS = [
    "M-SEARCH * HTTP/1.1",
    "HOST: {0}:{1}".format(SSDP_BROADCAST_ADDR, SSDP_BROADCAST_PORT),
    "MAN: \"ssdp:discover\"", "MX: 10", f"ST: {SEARCH_TARGET}", "", ""]
SSDP_BROADCAST_MSG = "\r\n".join(SSDP_BROADCAST_PARAMS)


SEND_INTERVAL_SECS = 30


def parse_ssdp(data):
    """An SSDP message's first line and headers (lower-cased names), or None.

    Anything on the network may send a payload that is not UTF-8.
    """
    try:
        text = data.decode("UTF-8")
    except UnicodeDecodeError:
        return None
    lines = text.split("\r\n")
    info = [a.split(":", 1) for a in lines[1:]]
    return lines[0], dict([(a[0].strip().lower(), a[1].strip()) for a in info if len(a) >= 2])


class AnnouncementProtocol(object):
    """Hears players announce themselves on the SSDP port.

    A player announces itself as it boots, and one that lost power comes back
    having forgotten its playlist and its event subscriptions. Hearing the
    announcement lets that be found out within seconds instead of at the next
    subscription renewal.
    """

    def __init__(self, discover):
        self.discover = discover

    def connection_made(self, transport):
        pass

    def datagram_received(self, data, addr):
        parsed = parse_ssdp(data)
        if parsed is None:
            return
        first, headers = parsed
        if not first.startswith("NOTIFY"):
            return
        if headers.get("nts") == "ssdp:byebye":
            # Carries no location, only the device's uuid.
            usn = headers.get("usn", "")
            if usn.startswith("uuid:"):
                self.discover.on_goodbye(usn[5:].split("::")[0])
            return
        location = headers.get("location")
        if headers.get("nts") == "ssdp:alive" and location:
            self.discover.on_announcement(location)

    def error_received(self, exc):
        pass

    def connection_lost(self, exc):
        pass


def get_protocol(discover):

    class SsdpProtocol(object):

        def __init__(self):
            self.transport = None
            discover.protocol = self
            self.is_connected = False

        def connection_made(self, transport):
            self.transport = transport
            self.is_connected = True
            print("openhome discover connected")
            asyncio.create_task(self.send_loop())

        async def send_loop(self):
            while self.is_connected:
                # sendto raises while the interface is down or changing, and an
                # escape here ends discovery for the life of the process: no
                # M-SEARCH is ever broadcast again and no renderer is found.
                try:
                    self.transport.sendto(SSDP_BROADCAST_MSG.encode("UTF-8"),
                                          (SSDP_BROADCAST_ADDR, SSDP_BROADCAST_PORT))
                except Exception as e:
                    print(f"openhome discover broadcast failed {e.__class__.__name__} {e}")
                await asyncio.sleep(SEND_INTERVAL_SECS)

        def datagram_received(self, data, addr):
            # The socket is joined to the multicast group, so this receives
            # NOTIFY traffic as well as answers to our M-SEARCH. ssdp:byebye
            # carries no LOCATION.
            parsed = parse_ssdp(data)
            if parsed is None:
                return
            location = parsed[1].get('location')
            if not location:
                return
            asyncio.create_task(discover.on_new_device(location))

        def error_received(self, exc):
            print('Error received:', exc)

        def connection_lost(self, exc):
            print("Socket closed, stop the event loop")
            self.is_connected = False
            self.transport = None

    return SsdpProtocol


class SsdpDiscover(object):

    def __init__(self, new_device_callback):
        self.new_device_callback = new_device_callback
        self.device_locations = []
        self.protocol = None
        self.socket = None
        self.listen_socket = None

    async def on_new_device(self, location_url):
        """Hand a discovered URL to the callback unless it was turned away before.

        Only rejected URLs are remembered. They are the expensive ones: every
        sweep would otherwise re-fetch the description of every printer and light
        bridge on the network. A URL the callback accepted costs nothing to offer
        again, because the callback already returns immediately for a renderer it
        holds, and offering it again is what lets a renderer that was removed
        after ERROR_COUNT_TO_REMOVE failures come back on the next sweep instead
        of staying missing until the bridge restarts.
        """
        if location_url in self.device_locations:
            return
        # Claim the URL before awaiting. SSDP answers arrive in bursts and
        # datagram_received starts a task per packet, so leaving the mark until
        # after the callback lets every task in a burst past this check and
        # fetch the same description several times over.
        self.device_locations.append(location_url)
        if await self.new_device_callback(location_url):
            self.device_locations.remove(location_url)

    def on_announcement(self, location_url):
        """A device announced itself: if it is one of our players, check on it
        now; otherwise it may be a player not found yet."""
        for device in devices:
            if device.location_url == location_url:
                device.check_soon()
                return
        asyncio.create_task(self.on_new_device(location_url))

    def on_goodbye(self, uuid):
        for device in devices:
            if device.uuid == uuid:
                device.said_goodbye()

    def init_listen_socket(self):
        """A socket on the SSDP port itself, where announcements go.

        Shared with whatever else listens there (Plex Media Server's DLNA
        server does), so every listener gets each multicast announcement.
        """
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        s.bind(("", SSDP_BROADCAST_PORT))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(SSDP_BROADCAST_ADDR) +
                     socket.inet_aton('0.0.0.0'))
        s.setblocking(False)
        self.listen_socket = s

    def init_socket(self):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        except Exception as e:
            print(f"socket reuse failed {e}")

        # Any free port: answers to an M-SEARCH come back to the port it was sent
        # from. A fixed port shared with another SSDP client on the same host
        # (such as plexdlnaplayer) would have the kernel hand some of our
        # answers to it.
        self.socket.bind(("", 0))
        self.socket.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
        self.socket.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(SSDP_BROADCAST_ADDR) +
                               socket.inet_aton('0.0.0.0'))
        self.socket.setblocking(False)

    async def discover(self, loop=None):
        if settings.location_url is not None and len(settings.location_url) > 0:
            await self.on_new_device(settings.location_url)
            return
        self.init_socket()
        if loop is None:
            loop = asyncio.get_running_loop()
        await loop.create_datagram_endpoint(get_protocol(self), sock=self.socket)
        try:
            self.init_listen_socket()
            await loop.create_datagram_endpoint(lambda: AnnouncementProtocol(self), sock=self.listen_socket)
        except OSError as e:
            # Players are still found by searching, and a restarted one is
            # still noticed at its next subscription renewal, only later.
            print(f"cannot listen for player announcements on port {SSDP_BROADCAST_PORT}: {e}")
