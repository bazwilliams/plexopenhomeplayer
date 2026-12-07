import asyncio
import base64
import struct
import tempfile
import unittest
from unittest import mock

from dotmap import DotMap

import plex.adapters as pa
import plex.server_address as sa
import openhome.device as od


def id_array(*ids):
    return base64.b64encode(struct.pack(f">{len(ids)}I", *ids)).decode()


class AccessLogTest(unittest.TestCase):

    def _record(self, method, path):
        import logging
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                                 ("10.0.0.9:5000", method, path, "1.1", 200), None)

    def test_routine_requests_are_dropped(self):
        import plex.plexserver as ps
        f = ps.QuietAccessLog()
        for method, path in (("GET", "/player/timeline/poll?wait=1&commandID=3"), ("GET", "/resources"),
                             ("NOTIFY", "/openhome/callback/u1/Time"), ("GET", "/")):
            self.assertFalse(f.filter(self._record(method, path)), path)

    def test_commands_are_kept_without_their_tokens(self):
        import plex.plexserver as ps
        record = self._record("GET", "/player/playback/playMedia?token=transient-secret&key=1")
        self.assertTrue(ps.QuietAccessLog().filter(record))
        self.assertNotIn("secret", record.getMessage())
        self.assertIn("/player/playback/playMedia", record.getMessage())


class PlexAddressTest(unittest.TestCase):
    """Observed live 2026-12-04: Plexamp on a phone gave the server's IPv6
    plex.direct name, the Linn could not fetch the tracks, and sat stopped."""

    HASH = "27f3dbf01b8946ee921b3589eefc4d27"

    def _url(self, address, lan=None, force_http=False):
        lib = pa.PlexLib()
        lib.protocol, lib.address, lib.port, lib.token = "https", address, 32400, "tok"
        with mock.patch.object(pa.settings, "plex_lan_address", lan), \
                mock.patch.object(pa.settings, "force_http", force_http):
            return lib.build_url("/library/parts/1/file.flac")

    def test_an_ipv6_name_becomes_the_ipv4_name_keeping_https(self):
        self.assertEqual(self._url(f"fd13-d3de-bcbb-4246-a2b3-ccff-fee1-7af4.{self.HASH}.plex.direct", "192.168.1.166"),
                         f"https://192-168-1-166.{self.HASH}.plex.direct:32400/library/parts/1/file.flac?X-Plex-Token=tok")

    def test_an_ipv4_name_is_left_alone(self):
        address = f"10-0-0-14.{self.HASH}.plex.direct"
        self.assertEqual(self._url(address, "192.168.1.166"),
                         f"https://{address}:32400/library/parts/1/file.flac?X-Plex-Token=tok")

    def test_nothing_changes_without_a_lan_address(self):
        address = f"fd13-d3de-bcbb-4246-a2b3-ccff-fee1-7af4.{self.HASH}.plex.direct"
        self.assertIn(address, self._url(address))

    def test_force_http_still_uses_the_lan_address(self):
        self.assertEqual(self._url(f"fd13-d3de-bcbb-4246-a2b3-ccff-fee1-7af4.{self.HASH}.plex.direct", "192.168.1.166",
                                   force_http=True),
                         "http://192.168.1.166:32400/library/parts/1/file.flac?X-Plex-Token=tok")


class ServerAddressTest(unittest.TestCase):
    """The server's IPv4 address looked up on plex.tv, rather than configured."""

    MACHINE = "5c0b1e6ed8aefec2401d34b3eb54f6dd2bdbe3de"
    HASH = "27f3dbf01b8946ee921b3589eefc4d27"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_path = pa.settings.config_path
        pa.settings.config_path = self.tmp.name
        sa._cache.clear()
        pa.settings.add_link_for_uuid("u1", "stale-token", "Louise")
        pa.settings.add_link_for_uuid("u2", "good-token", "Barry")

    def tearDown(self):
        pa.settings.config_path = self._old_path
        sa._cache.clear()
        self.tmp.cleanup()

    def _resources(self):
        import json
        conn = lambda address, local=True, ipv6=False, relay=False: dict(
            address=address, local=local, IPv6=ipv6, relay=relay, protocol="https", port=32400)
        return json.dumps([
            dict(clientIdentifier="someone-else", connections=[conn("10.9.9.9")]),
            dict(clientIdentifier=self.MACHINE, connections=[
                conn("192.168.1.166"), conn("172.17.0.1"), conn("172.18.0.1"),
                conn("fd13:d3de:bcbb:4246:a2b3:ccff:fee1:7af4", ipv6=True),
                conn("217.155.22.125", local=False), conn("10.0.0.1", relay=True)])])

    def _http(self, calls):
        def get(url, headers=None, **kwargs):
            calls.append(headers["X-Plex-Token"])
            if headers["X-Plex-Token"] == "stale-token":
                return FakeResponse(status=401)
            return FakeResponse(self._resources())
        return mock.Mock(get=get)

    def test_the_address_on_the_players_network_is_chosen(self):
        """Seen live: the server also lists two Docker bridge addresses."""
        self.assertEqual(sa.closest(["172.17.0.1", "192.168.1.166", "172.18.0.1"], "192.168.1.236"), "192.168.1.166")

    def test_local_ipv4_addresses_are_found_trying_each_profile(self):
        calls = []
        with mock.patch.object(sa.g, "http", self._http(calls)):
            found = asyncio.run(sa.local_ipv4_addresses(self.MACHINE, preferred_uuid="u1"))
            again = asyncio.run(sa.local_ipv4_addresses(self.MACHINE))
        self.assertEqual(found, ["192.168.1.166", "172.17.0.1", "172.18.0.1"])
        self.assertEqual(again, found)
        self.assertEqual(calls, ["stale-token", "good-token"], "the second lookup should come from the cache")

    def _play_from_ipv6(self, lan_setting=None):
        async def run():
            a, player = adapter(FakeQueue(selected=0))
            a.device.ip = "192.168.1.236"
            a.plex_lib.get_queue = lambda key: a.queue
            a.queue.get_info = mock.AsyncMock()
            query = {"protocol": "https", "port": "32400", "token": "tok", "machineIdentifier": self.MACHINE,
                     "address": f"fd13-d3de-bcbb-4246-a2b3-ccff-fee1-7af4.{self.HASH}.plex.direct"}
            lookup = mock.AsyncMock(return_value=["172.17.0.1", "192.168.1.166"])
            with mock.patch.object(sa, "local_ipv4_addresses", lookup), \
                    mock.patch.object(pa.settings, "plex_lan_address", lan_setting):
                await a.play_media("/playQueues/1", query_params=query)
            return a, player, lookup

        return asyncio.run(run())

    def test_a_controller_on_ipv6_gets_tracks_on_the_ipv4_name(self):
        a, player, lookup = self._play_from_ipv6()
        self.assertEqual(a.plex_lib.lan_address, "192.168.1.166")
        self.assertTrue(a.plex_lib.build_url("/library/parts/1/file.flac").startswith(
            f"https://192-168-1-166.{self.HASH}.plex.direct:32400/"))

    def test_plex_lan_address_still_overrides(self):
        a, player, lookup = self._play_from_ipv6(lan_setting="10.1.1.1")
        lookup.assert_not_called()
        with mock.patch.object(pa.settings, "plex_lan_address", "10.1.1.1"):
            url = a.plex_lib.build_url("/library/parts/1/file.flac")
        self.assertTrue(url.startswith(f"https://10-1-1-1.{self.HASH}.plex.direct:32400/"))

    def test_another_server_forgets_the_address(self):
        lib = pa.PlexLib()
        lib.update({"machineIdentifier": "a", "port": "32400"})
        lib.lan_address = "192.168.1.166"
        lib.update({"machineIdentifier": "b", "port": "32400"})
        self.assertIsNone(lib.lan_address)


class ParsingTest(unittest.TestCase):

    def test_event_properties(self):
        body = ('<?xml version="1.0"?><e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">'
                '<e:property><Id>78</Id></e:property>'
                '<e:property><TransportState>Playing</TransportState></e:property>'
                '<e:property><Metadata>&lt;dc:title&gt;A &amp;amp; B&lt;/dc:title&gt;</Metadata></e:property>'
                '<e:property><Uri/></e:property></e:propertyset>')
        self.assertEqual(od.parse_properties(body), {
            "Id": "78", "TransportState": "Playing", "Metadata": "<dc:title>A &amp; B</dc:title>", "Uri": ""})

    def test_id_array(self):
        self.assertEqual(od.decode_id_array(id_array(84, 85, 4000000000)), [84, 85, 4000000000])
        self.assertEqual(od.decode_id_array(""), [])

    def test_response_arguments(self):
        body = ('<?xml version="1.0"?><s:Envelope xmlns:s="x"><s:Body><u:InsertResponse xmlns:u="y">'
                '<NewId>78</NewId></u:InsertResponse></s:Body></s:Envelope>')
        self.assertEqual(od.parse_response(body), {"NewId": "78"})


DESCRIPTION = """<?xml version="1.0"?><root><device><friendlyName>Linn Living Room</friendlyName>
<UDN>uuid:4c494e4e-0026-0f21-e768-01357060013f</UDN><serviceList>{services}</serviceList></device></root>"""


def service(name, event=True):
    return (f"<service><serviceType>urn:av-openhome-org:service:{name}:1</serviceType>"
            f"<controlURL>/dev/{name}/control</controlURL>"
            + (f"<eventSubURL>/dev/{name}/event</eventSubURL>" if event else "<eventSubURL/>")
            + "</service>")


class FakeResponse:
    def __init__(self, text="", status=200, headers=None):
        self._text, self.status, self.headers = text, status, headers or {}
        self.ok = status < 400

    async def text(self):
        return self._text

    async def json(self):
        import json
        return json.loads(self._text)

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status}")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class DeviceDescriptionTest(unittest.TestCase):

    def _device(self, services):
        d = od.OpenHomeDevice("http://10.0.0.5:55178/x/device.xml")
        http = mock.Mock(get=lambda *a, **k: FakeResponse(DESCRIPTION.format(services=services)))
        with mock.patch.object(od, "session", lambda: http):
            asyncio.run(d.get_data())
        return d

    def test_an_openhome_player_is_read(self):
        d = self._device("".join(service(s) for s in ("Product", "Playlist", "Time", "Info", "Volume"))
                         + service("Pins", event=False))
        self.assertEqual((d.uuid, d.name, d.ip), ("4c494e4e-0026-0f21-e768-01357060013f", "Linn Living Room",
                                                  "10.0.0.5"))
        self.assertEqual(d.services["Playlist"]["control"], "http://10.0.0.5:55178/dev/Playlist/control")
        self.assertIsNone(d.services["Pins"]["event"])

    def test_a_device_without_a_playlist_is_not_a_player(self):
        """The renderers' plain UPnP AV devices answer the same search."""
        with self.assertRaises(od.OpenHomeError):
            self._device("".join(service(s) for s in ("Product", "Time", "Info", "Volume")))


class SessionTest(unittest.TestCase):

    def test_connections_to_players_are_not_reused(self):
        async def run():
            s = od.session()
            closed = s.connector.force_close
            await s.close()
            return closed

        self.assertTrue(asyncio.run(run()))


class SubscriptionTest(unittest.TestCase):

    def _device(self):
        d = od.OpenHomeDevice("http://10.0.0.5/x.xml")
        d.name, d.uuid = "Amp", "u1"
        d.services = {s: dict(type=s, control=f"http://10.0.0.5/{s}/c", event=f"http://10.0.0.5/{s}/e")
                      for s in od.EVENTED_SERVICES}
        return d

    def test_a_failed_subscribe_is_tried_again_from_scratch(self):
        d = self._device()
        d._sids["Time"] = "uuid:old"
        calls = []

        def request(method, url, headers=None, **k):
            calls.append(headers)
            if len(calls) == 1:
                raise ConnectionError("player went away")
            return FakeResponse(headers={"SID": "uuid:new"})

        with mock.patch.object(od.settings, "host_ip", "10.0.0.2"), \
                mock.patch.object(od, "session", lambda: mock.Mock(request=request)):
            asyncio.run(d._subscribe("Time"))
            self.assertNotIn("Time", d._sids)
            asyncio.run(d._subscribe("Time"))
        self.assertEqual(calls[0]["SID"], "uuid:old")
        self.assertIn("CALLBACK", calls[1])
        self.assertEqual(d._sids["Time"], "uuid:new")

    def test_a_failed_subscription_is_retried_soon(self):
        """Observed live 2026-12-04: renewals timing out while the player
        stalled. Waiting the usual 150s left the old subscription expiring
        before the next attempt."""
        d = self._device()
        sleeps = []

        async def subscribe(service):
            if service != "Product" or sleeps:
                d._sids[service] = "uuid:ok"
            else:
                d._sids.pop(service, None)

        async def wait(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:
                raise asyncio.CancelledError

        d._subscribe = subscribe
        d._wait = wait
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(d._subscribe_loop())
        self.assertEqual(sleeps, [od.RETRY_SECONDS, od.SUBSCRIBE_SECONDS // 2])

    def test_a_forgotten_subscription_is_replaced(self):
        d = self._device()
        d._sids["Time"] = "uuid:old"
        answers = [FakeResponse(status=412), FakeResponse(headers={"SID": "uuid:new"})]
        with mock.patch.object(od.settings, "host_ip", "10.0.0.2"), \
                mock.patch.object(od, "session", lambda: mock.Mock(request=lambda *a, **k: answers.pop(0))):
            asyncio.run(d._subscribe("Time"))
        self.assertEqual(d._sids["Time"], "uuid:new")
        # The player may have restarted and lost its playlist.
        self.assertTrue(d.lost_contact)


class WindowOffsetsTest(unittest.TestCase):

    def test_at_the_start(self):
        self.assertEqual(pa.window_offsets(0, 100), [0, 1, 2, 3, 4, 5, 6])

    def test_in_the_middle(self):
        self.assertEqual(pa.window_offsets(10, 100), list(range(7, 17)))

    def test_near_the_end(self):
        self.assertEqual(pa.window_offsets(98, 100), [95, 96, 97, 98, 99])

    def test_endless_queue(self):
        self.assertEqual(pa.window_offsets(5, pa.UNLIMITED), list(range(2, 12)))

    def test_repeat_all_runs_on_into_the_start(self):
        self.assertEqual(pa.window_offsets(98, 100, wrap=True), [95, 96, 97, 98, 99, 0, 1, 2, 3, 4])

    def test_repeat_all_short_queue_appears_once(self):
        self.assertEqual(sorted(pa.window_offsets(1, 4, wrap=True)), [0, 1, 2, 3])


def track(i):
    return DotMap(playQueueItemID=1000 + i, key=f"/library/metadata/{i}", ratingKey=str(i), title=f"T{i}",
                  grandparentTitle="Artist", parentTitle="Album", duration=200000,
                  Media=[DotMap(audioCodec="flac", Part=[DotMap(key=f"/library/parts/{i}/file.flac")])])


class FakeQueue:
    """The parts of PlayQueue the adapter uses, over a fixed list of tracks."""

    def __init__(self, n=20, selected=0):
        self.tracks = [track(i) for i in range(n)]
        self.start_offset = 0
        self.repeat = 0
        self.container_key = "/playQueues/1?own=1"
        self.shuffled_order = None
        self.info = DotMap(playQueueID=1, playQueueSelectedItemID=self.tracks[selected].playQueueItemID,
                           playQueueSelectedItemOffset=selected)

    async def selected_offset(self):
        return self.info.playQueueSelectedItemOffset

    async def set_selected_offset(self, offset):
        self.info.playQueueSelectedItemOffset = offset
        self.info.playQueueSelectedItemID = self.tracks[offset].playQueueItemID

    async def total_count(self):
        return len(self.tracks)

    async def track(self, offset):
        return self.tracks[offset]

    async def available_tracks(self):
        return self.tracks

    async def available_count(self):
        return len(self.tracks)

    async def get_info(self):
        return self.info

    async def more(self, after=True):
        pass

    async def refresh_queue(self, queue_id):
        """The server reordered everything after the selected track."""
        if self.shuffled_order is not None:
            selected = self.info.playQueueSelectedItemOffset
            self.tracks = self.tracks[:selected + 1] + self.shuffled_order(self.tracks[selected + 1:])
            self.info.playQueueShuffled = self.shuffled_order is not list

    async def selected_track(self):
        return self.tracks[self.info.playQueueSelectedItemOffset]

    async def select_track_key(self, key):
        for i, t in enumerate(self.tracks):
            if t.key == key:
                await self.set_selected_offset(i)

    async def get_track_info(self):
        t = await self.selected_track()
        return {'duration': t.duration, 'key': t.key, 'playQueueItemID': t.playQueueItemID}

    async def allow_shuffle(self):
        return True

    def url_for_track(self, t):
        return f"http://pms{t.Media[0].Part[0].key}?X-Plex-Token=tok"


class FakePlayer:
    """A player's Playlist service, enough to check what the adapter makes it hold."""

    def __init__(self):
        self.name, self.uuid, self.model = "Amp", "u1", "PlexLinn"
        self.listeners = []
        self.playlist = []
        self.uris = {}
        self.next_id = 100
        self.calls = []
        self.transport = "Playing"
        self.current = 0

    async def action(self, service, action, **args):
        self.calls.append((action, args.get("Value", args.get("AfterId"))))
        if action == "DeleteAll":
            self.playlist = []
        elif action == "Insert":
            self.next_id += 1
            after = args["AfterId"]
            self.playlist.insert(self.playlist.index(after) + 1 if after else 0, self.next_id)
            self.uris[self.next_id] = args["Uri"]
            return {"NewId": str(self.next_id)}
        elif action == "DeleteId":
            self.playlist.remove(args["Value"])
        elif action == "TransportState":
            return {"Value": self.transport}
        elif action == "IdArray":
            return {"Array": id_array(*self.playlist)}
        elif action == "Id":
            return {"Value": str(self.current)}
        return {}

    def held(self):
        """The Plex track numbers in the playlist, in order."""
        return [int(self.uris[i].split("/parts/")[1].split("/")[0]) for i in self.playlist]


def adapter(queue=None):
    player = FakePlayer()
    a = pa.PlexLinnAdapter(player)
    a.queue = queue or FakeQueue()
    a.plex_lib.protocol, a.plex_lib.address, a.plex_lib.port = "http", "pms", 32400
    return a, player


def event(a, service, **props):
    a.on_event(service, {k: str(v) for k, v in props.items()})


class WindowTest(unittest.TestCase):

    def test_loading_puts_the_window_around_the_selected_track(self):
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            await a._load()
            return a, player

        a, player = asyncio.run(run())
        self.assertEqual(player.held(), [2, 3, 4, 5, 6, 7, 8, 9, 10, 11])
        # The selected track goes in first, into the empty playlist, so it is
        # the one that starts.
        self.assertEqual(player.calls[3], ("Insert", 0))
        self.assertEqual(player.uris[player.playlist[3]], "http://pms/library/parts/5/file.flac?X-Plex-Token=tok")

    def test_the_window_follows_the_player_and_the_queue_follows_it(self):
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            await a._load()
            player.calls.clear()
            playing = player.playlist[4]  # track 6
            event(a, "Playlist", Id=playing)
            await asyncio.sleep(0.01)
            async with a._lock:
                pass
            return a, player

        a, player = asyncio.run(run())
        self.assertEqual(a.queue.info.playQueueSelectedItemOffset, 6)
        self.assertEqual(player.held(), [3, 4, 5, 6, 7, 8, 9, 10, 11, 12])
        self.assertEqual([c[0] for c in player.calls], ["DeleteId", "Insert"])

    def test_the_end_of_the_queue_is_not_padded(self):
        async def run():
            a, player = adapter(FakeQueue(n=8, selected=6))
            await a._load()
            return player

        self.assertEqual(asyncio.run(run()).held(), [3, 4, 5, 6, 7])

    def test_a_reordered_queue_is_reordered_around_the_playing_track(self):
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            await a._load()
            event(a, "Playlist", Id=player.playlist[3])
            await asyncio.sleep(0.01)
            q = a.queue
            # Shuffle everything after the playing track.
            q.tracks = q.tracks[:6] + list(reversed(q.tracks[6:]))
            async with a._lock:
                await a._reconcile()
            return a, player

        a, player = asyncio.run(run())
        self.assertEqual(player.held(), [2, 3, 4, 5, 19, 18, 17, 16, 15, 14])

    def test_the_playing_track_is_never_removed(self):
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            await a._load()
            playing = player.playlist[3]
            event(a, "Playlist", Id=playing)
            await asyncio.sleep(0.01)
            # The playing track has gone from the Plex queue.
            del a.queue.tracks[5]
            async with a._lock:
                await a._reconcile()
            return playing, player

        playing, player = asyncio.run(run())
        self.assertIn(playing, player.playlist)

    def test_tracks_removed_in_the_players_app_are_forgotten(self):
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            await a._load()
            event(a, "Playlist", IdArray=id_array(*player.playlist))
            removed = player.playlist[8]
            player.playlist.remove(removed)
            event(a, "Playlist", IdArray=id_array(*player.playlist))
            async with a._lock:
                await a._reconcile()
            return player

        self.assertEqual(asyncio.run(run()).held(), [2, 3, 4, 5, 6, 7, 8, 9, 10, 11])

    def test_a_late_playlist_report_does_not_put_tracks_in_twice(self):
        """Observed live 2026-12-04: after a load, the player's IdArray event
        still listed only the first track, the next reconcile took the other
        six as removed and inserted them again, and the player held 13."""
        async def run():
            a, player = adapter(FakeQueue(selected=0))
            first_only = []
            orig = player.action

            async def action(service, name, **args):
                r = await orig(service, name, **args)
                if name == "Insert" and not first_only:
                    first_only.append(player.playlist[0])
                return r

            player.action = action
            await a._load()
            event(a, "Playlist", IdArray=id_array(*first_only))
            event(a, "Playlist", Id=first_only[0])
            await asyncio.sleep(0.01)
            async with a._lock:
                pass
            return player

        self.assertEqual(asyncio.run(run()).held(), [0, 1, 2, 3, 4, 5, 6])

    def test_tracks_the_adapter_did_not_add_are_removed(self):
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            await a._load()
            event(a, "Playlist", IdArray=id_array(*player.playlist))
            player.next_id += 1
            stray = player.next_id
            player.playlist.append(stray)
            player.uris[stray] = "http://elsewhere/parts/99/x.flac"
            event(a, "Playlist", IdArray=id_array(*player.playlist))
            async with a._lock:
                await a._reconcile()
            return stray, player

        stray, player = asyncio.run(run())
        self.assertNotIn(stray, player.playlist)
        self.assertEqual(player.held(), [2, 3, 4, 5, 6, 7, 8, 9, 10, 11])

    def test_a_late_playlist_report_does_not_delete_tracks_twice(self):
        """Observed live 2026-12-04: after the window moved on, the player's
        next IdArray still listed the tracks just deleted, and the tidy-up
        deleted each again, getting 'Id not found' every time."""
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            await a._load()
            stale = list(player.playlist)
            event(a, "Playlist", IdArray=id_array(*stale))
            event(a, "Playlist", Id=player.playlist[4])
            await asyncio.sleep(0.01)
            async with a._lock:
                pass
            player.calls.clear()
            event(a, "Playlist", IdArray=id_array(*stale))
            async with a._lock:
                await a._reconcile()
            return player

        self.assertEqual([c for c in asyncio.run(run()).calls if c[0] == "DeleteId"], [])

    def test_repeat_one_goes_back_when_a_track_runs_to_its_end(self):
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            await a._load()
            first = player.playlist[3]
            event(a, "Playlist", Id=first)
            await asyncio.sleep(0.01)
            a.queue.repeat = 1
            event(a, "Time", Duration=200, Seconds=199)
            player.calls.clear()
            event(a, "Playlist", Id=player.playlist[4])
            await asyncio.sleep(0.01)
            async with a._lock:
                pass
            return first, player

        first, player = asyncio.run(run())
        self.assertEqual(player.calls, [("SeekId", first)])

    def test_a_load_starts_the_selected_track_itself(self):
        """Observed live 2026-12-04: a player that had not started the first
        track of its emptied playlist by itself sat stopped after a load."""
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            player.transport = "Buffering"
            await a._load()
            return a, player

        a, player = asyncio.run(run())
        self.assertIn(("SeekId", a._entry(item_id=1005).linn_id), player.calls)

    def test_a_load_seeks_only_once_the_track_is_playing(self):
        """Observed live 2026-12-04: a handoff from Plexamp at 176s played
        from the start, the seek having gone in while the player buffered."""
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            orig = player.action
            order = []

            async def action(service, name, **args):
                r = await orig(service, name, **args)
                order.append((name, a.state.state))
                if name == "SeekId":
                    loop = asyncio.get_running_loop()
                    loop.call_later(0.05, lambda: event(a, "Playlist", Id=args["Value"], TransportState="Playing"))
                return r

            player.action = action
            await a._load(offset=176000)
            return order

        order = asyncio.run(run())
        self.assertIn(("SeekSecondAbsolute", "PLAYING"), order)

    def test_a_paused_load_is_paused(self):
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            with mock.patch.object(pa, "SEEK_WAIT_SECONDS", 0.05):
                await a._load(paused=True, offset=30500)
            return player

        calls = asyncio.run(run()).calls
        self.assertIn(("Pause", None), calls)
        self.assertIn(("SeekSecondAbsolute", 30), calls)


class SessionTest(unittest.TestCase):
    """A restart forgot which Plex queue each player was playing, so the
    window stopped moving and controllers saw nothing until play was pressed
    again, although the player played on."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_path = pa.settings.config_path
        pa.settings.config_path = self.tmp.name

    def tearDown(self):
        pa.settings.config_path = self._old_path
        self.tmp.cleanup()

    def _played(self):
        """A player that had queue 1 loaded, playing track 6, before a restart."""
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            a.plex_lib.token = "tok"
            await a._load()
            event(a, "Playlist", Id=player.playlist[4])
            await asyncio.sleep(0.01)
            async with a._lock:
                pass
            player.current = player.playlist[3]  # it has moved on to track 6
            return player

        return asyncio.run(run())

    def _restart(self, player, queue):
        """A new adapter for the same player, as after a restart."""
        async def run():
            a = pa.PlexLinnAdapter(player)
            a.plex_lib.get_queue = lambda key: queue
            player.calls.clear()
            await a.restore_session()
            return a

        return asyncio.run(run())

    def test_the_session_is_saved_as_the_window_moves(self):
        player = self._played()
        session = pa.settings.get_session("u1")
        self.assertEqual(session["container_key"], "/playQueues/1?own=1")
        self.assertEqual(session["plex"]["token"], "tok")
        self.assertEqual([i for i, _ in session["window"]], player.playlist)

    def test_a_restart_picks_up_where_the_player_is(self):
        player = self._played()
        a = self._restart(player, FakeQueue(selected=0))
        self.assertEqual(a.queue.info.playQueueSelectedItemOffset, 6)
        self.assertEqual(a.plex_lib.token, "tok")
        self.assertEqual(player.held(), [3, 4, 5, 6, 7, 8, 9, 10, 11, 12])
        # Topped up from where it was, not loaded again.
        self.assertNotIn(("DeleteAll", None), player.calls)

    def test_a_resumed_queue_reports_the_servers_shuffle(self):
        player = self._played()
        queue = FakeQueue(selected=0)
        queue.info.playQueueShuffled = True
        a = self._restart(player, queue)
        self.assertEqual(a.shuffle, 1)

    def test_a_player_now_playing_something_else_is_left_alone(self):
        player = self._played()
        player.current = 9999
        player.playlist.append(9999)
        a = self._restart(player, FakeQueue(selected=0))
        self.assertIsNone(a.queue)
        self.assertEqual(player.calls[-2:], [("IdArray", None), ("Id", None)])
        self.assertIsNone(pa.settings.get_session("u1"))

    def test_a_stopped_player_still_holding_the_window_is_resumed_stopped(self):
        """Observed live 2026-12-04: Stop leaves the player on Id 0 with its
        playlist in place, and that was taken for something else playing."""
        player = self._played()
        player.current = 0
        held = list(player.playlist)
        a = self._restart(player, FakeQueue(selected=6))
        self.assertIsNotNone(a.queue)
        self.assertEqual(a.queue.info.playQueueSelectedItemOffset, 6)
        self.assertEqual(player.playlist, held)
        self.assertEqual([c[0] for c in player.calls], ["IdArray", "Id"])
        self.assertIsNotNone(pa.settings.get_session("u1"))

        async def press_play():
            await a.play()

        player.calls.clear()
        asyncio.run(press_play())
        self.assertEqual(player.calls, [("SeekId", a._entry(item_id=1006).linn_id)])

    def test_a_stopped_player_with_another_playlist_is_left_alone(self):
        player = self._played()
        player.current = 0
        player.playlist = [5001, 5002]
        a = self._restart(player, FakeQueue(selected=6))
        self.assertIsNone(a.queue)

    def test_a_queue_that_has_gone_is_not_resumed(self):
        player = self._played()
        queue = FakeQueue(selected=0)

        async def gone():
            raise RuntimeError("404 Not Found")

        queue.get_info = gone
        a = self._restart(player, queue)
        self.assertIsNone(a.queue)
        self.assertIsNone(pa.settings.get_session("u1"))


class ShuffleTest(unittest.TestCase):
    """Observed live 2026-12-04: Plexamp's shuffle button changed nothing,
    because the setting was only recorded, and an artist mix that starts
    shuffled was reported unshuffled."""

    def _shuffling(self, shuffled_from_start=False):
        async def run(toggles):
            a, player = adapter(FakeQueue(selected=5))
            a.queue.info.playQueueShuffled = shuffled_from_start
            a.queue.shuffled_order = lambda rest: list(reversed(rest))
            await a._load()
            a._shuffle_from_queue()
            puts = []

            def put(url, **kwargs):
                puts.append(url.split("?")[0])
                return FakeResponse("{}")

            with mock.patch.object(pa.g, "http", mock.Mock(put=put)), \
                    mock.patch.object(type(pa.settings), "save_session"):
                for t in toggles:
                    await a.set_shuffle(t)
            return a, player, puts
        return run

    def test_turning_shuffle_on_reshuffles_on_the_server_and_reloads_whats_next(self):
        a, player, puts = asyncio.run(self._shuffling()([1]))
        self.assertEqual(puts, ["http://pms:32400/playQueues/1/shuffle"])
        self.assertEqual(player.held(), [2, 3, 4, 5, 19, 18, 17, 16, 15, 14])
        self.assertEqual(a.shuffle, 1)

    def test_a_queue_that_starts_shuffled_is_reported_shuffled(self):
        a, player, puts = asyncio.run(self._shuffling(shuffled_from_start=True)([1]))
        self.assertEqual(a.shuffle, 1)
        self.assertEqual(puts, [], "already shuffled, so nothing to do")

    def test_turning_shuffle_off_unshuffles(self):
        a, player, puts = asyncio.run(self._shuffling(shuffled_from_start=True)([0]))
        self.assertEqual(puts, ["http://pms:32400/playQueues/1/unshuffle"])
        self.assertEqual(a.shuffle, 0)


class ReportingTest(unittest.TestCase):

    def test_states(self):
        async def run():
            a, _ = adapter()
            seen = []
            for s in ("Buffering", "Playing", "Paused", "Stopped"):
                event(a, "Playlist", TransportState=s)
                seen.append(a.plex_state)
            return seen

        self.assertEqual(asyncio.run(run()), ["playing", "playing", "paused", "stopped"])

    def test_loading_hides_the_stop_the_player_passes_through(self):
        async def run():
            a, player = adapter()
            seen = []
            orig = player.action

            async def action(service, name, **args):
                if name == "DeleteAll":
                    event(a, "Playlist", TransportState="Stopped")
                    seen.append(a.plex_state)
                return await orig(service, name, **args)

            player.action = action
            await a._load()
            return seen

        self.assertEqual(asyncio.run(run()), ["playing"])

    def test_a_late_stopped_after_the_load_is_still_hidden(self):
        """Observed live 2026-12-04: the Stopped sent when the playlist was
        cleared arrived after the load had finished, and Plexamp sent stop."""
        async def run():
            a, player = adapter()
            await a._load()
            event(a, "Playlist", TransportState="Stopped")
            during = a.plex_state
            event(a, "Playlist", Id=a.window[0].linn_id, TransportState="Playing")
            event(a, "Playlist", TransportState="Stopped")
            return during, a.plex_state

        self.assertEqual(asyncio.run(run()), ("playing", "stopped"))

    def test_the_load_grace_runs_out(self):
        async def run():
            a, player = adapter()
            await a._load()
            event(a, "Playlist", TransportState="Stopped")
            with mock.patch.object(pa, "monotonic", return_value=pa.monotonic() + pa.LOAD_GRACE_SECONDS + 1):
                return a.plex_state

        self.assertEqual(asyncio.run(run()), "stopped")

    def test_tracks_cleared_by_a_load_are_not_deleted_again(self):
        """Observed live 2026-12-04: an IdArray from before the playlist was
        cleared arrived during the load, and the tidy-up deleted each old
        track again, getting Id not found."""
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            event(a, "Playlist", IdArray=id_array(1, 2, 3))
            player.calls.clear()
            await a._load()
            return player

        self.assertEqual([c for c in asyncio.run(run()).calls if c[0] == "DeleteId"], [])

    def test_repeated_stops_reach_the_player_once(self):
        """Observed live 2026-12-04: a Plexamp sent stop about once a second
        for a minute, and passing each on made the player flap."""
        async def run():
            a, player = adapter()
            event(a, "Playlist", TransportState="Playing")
            await a.stop(source="phone")
            event(a, "Playlist", TransportState="Stopped")
            for _ in range(5):
                await a.stop(source="phone")
            event(a, "Playlist", TransportState="Playing")
            await a.stop(source="phone")
            return [c for c in player.calls if c[0] == "Stop"]

        self.assertEqual(len(asyncio.run(run())), 2)

    def test_controllers_wait_until_a_restart_has_resumed(self):
        """Observed live 2026-12-04: answered as stopped before the player's
        state was known, a Plexamp sent stop and the music stopped."""
        async def run():
            a, player = adapter()
            waiter = asyncio.create_task(a.wait_ready(timeout=2))
            await asyncio.sleep(0.05)
            early = waiter.done()
            a._ready.set()
            await asyncio.sleep(0.05)
            before_state = waiter.done()
            event(a, "Playlist", TransportState="Playing")
            await asyncio.wait_for(waiter, 1)
            return early, before_state

        self.assertEqual(asyncio.run(run()), (False, False))

    def test_volume_is_scaled_to_percent(self):
        async def run():
            a, player = adapter()
            event(a, "Volume", VolumeMax=80, Volume=40, Mute="false")
            await a.set_volume(50)
            return a, player

        a, player = asyncio.run(run())
        self.assertEqual((a.state.volume, a.state.muted), (50, "0"))
        self.assertEqual(player.calls[-1], ("SetVolume", 40))

    def test_play_after_stop_starts_the_selected_track(self):
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            await a._load()
            event(a, "Playlist", Id=0, TransportState="Stopped")
            await asyncio.sleep(0.01)
            player.calls.clear()
            await a.play()
            return a, player

        a, player = asyncio.run(run())
        self.assertEqual(player.calls, [("SeekId", a._entry(item_id=1005).linn_id)])

    def test_a_stalled_player_does_not_hold_up_the_controller(self):
        async def run():
            a, player = adapter()

            async def stalled(*args, **kwargs):
                await asyncio.sleep(1)

            player.action = stalled
            with mock.patch.object(pa, "RESPOND_WITHIN", 0.05):
                start = asyncio.get_running_loop().time()
                await a.pause()
                return asyncio.get_running_loop().time() - start

        self.assertLess(asyncio.run(run()), 0.5)


class PowerCutTest(unittest.TestCase):
    """A player that loses power comes back stopped, in standby, with an empty
    playlist. The queue goes back in, paused, so Plexamp keeps showing it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_path = pa.settings.config_path
        pa.settings.config_path = self.tmp.name

    def tearDown(self):
        pa.settings.config_path = self._old_path
        self.tmp.cleanup()

    def _playing(self, a, player, seconds=42):
        current = a._entry(item_id=1005).linn_id
        player.current = current
        event(a, "Playlist", TransportState="Playing", Id=current, IdArray=id_array(*player.playlist))
        event(a, "Time", Seconds=seconds, Duration=200)

    def _power_cut(self, a, player, lost_contact=True):
        player.playlist, player.current, player.transport = [], 0, "Stopped"
        player.lost_contact = lost_contact
        player.calls.clear()
        event(a, "Playlist", TransportState="Stopped", Id=0, IdArray=id_array())
        event(a, "Time", Seconds=0, Duration=0)

    def _run(self, after=None, lost_contact=True, playing=True):
        async def run():
            with mock.patch.object(pa, "RESTORE_SETTLE_SECONDS", 0.05), \
                    mock.patch.object(pa, "SEEK_WAIT_SECONDS", 0.05):
                a, player = adapter(FakeQueue(selected=5))
                await a._load()
                await asyncio.sleep(0.01)
                self._playing(a, player)
                await asyncio.sleep(0.01)
                if not playing:
                    event(a, "Playlist", TransportState="Stopped", Id=0)
                    await asyncio.sleep(0.01)
                self._power_cut(a, player, lost_contact)
                await asyncio.sleep(0.1)
                if after:
                    await after(a, player)
                return a, player, await a.get_state()
        return asyncio.run(run())

    def test_the_queue_goes_back_paused_from_the_current_track(self):
        a, player, state = self._run()
        self.assertEqual(player.held(), [5, 6, 7, 8, 9, 10, 11])
        self.assertEqual((state["state"], state["time"]), ("paused", 42000))
        # Nothing played or woke the player.
        self.assertFalse([c for c in player.calls if c[0] not in ("Insert",)])

    def test_play_carries_on_where_the_music_stopped(self):
        async def play(a, player):
            player.calls.clear()
            await a.play()
            await asyncio.sleep(0.1)

        a, player, state = self._run(play)
        actions = [c[0] for c in player.calls]
        self.assertEqual(actions[:3], ["SetStandby", "SetSourceBySystemName", "DeleteAll"])
        self.assertIn(("SeekId", a._entry(item_id=1005).linn_id), player.calls)
        self.assertIn(("SeekSecondAbsolute", 42), player.calls)
        self.assertIsNone(a._resume_from)

    def test_stop_forgets_the_restored_queue(self):
        async def stop(a, player):
            player.calls.clear()
            await a.stop("plexamp")

        a, player, state = self._run(stop)
        self.assertEqual(state["state"], "stopped")
        self.assertEqual(player.calls, [])

    def test_a_seek_moves_where_play_will_start(self):
        async def seek(a, player):
            await a.seek(90500)

        a, player, state = self._run(seek)
        self.assertEqual((state["state"], state["time"]), ("paused", 90000))

    def test_a_player_that_starts_by_itself_is_stopped(self):
        async def run():
            with mock.patch.object(pa, "RESTORE_SETTLE_SECONDS", 0.5):
                a, player = adapter(FakeQueue(selected=5))
                await a._load()
                await asyncio.sleep(0.01)
                self._playing(a, player)
                await asyncio.sleep(0.01)
                self._power_cut(a, player)
                await asyncio.sleep(0.05)
                event(a, "Playlist", TransportState="Playing", Id=player.playlist[0])
                await asyncio.sleep(0.05)
                return a, player
        a, player = asyncio.run(run())
        self.assertIn(("Stop", None), player.calls)
        self.assertEqual(a._resume_from, 42)

    def test_a_goodbye_reports_the_queue_paused_at_once(self):
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            await a._load()
            await asyncio.sleep(0.01)
            self._playing(a, player)
            await asyncio.sleep(0.01)
            a.on_event("Goodbye", {})
            return a, player, await a.get_state()
        a, player, state = asyncio.run(run())
        self.assertEqual((state["state"], state["time"]), ("paused", 42000))

    def test_after_a_goodbye_the_queue_goes_back_when_it_returns(self):
        async def run():
            with mock.patch.object(pa, "RESTORE_SETTLE_SECONDS", 0.05):
                a, player = adapter(FakeQueue(selected=5))
                await a._load()
                await asyncio.sleep(0.01)
                self._playing(a, player)
                await asyncio.sleep(0.01)
                a.on_event("Goodbye", {})
                self._power_cut(a, player)
                await asyncio.sleep(0.1)
                return a, player, await a.get_state()
        a, player, state = asyncio.run(run())
        self.assertEqual(player.held(), [5, 6, 7, 8, 9, 10, 11])
        self.assertEqual((state["state"], state["time"]), ("paused", 42000))

    def test_a_playlist_cleared_in_the_players_app_is_left_alone(self):
        a, player, state = self._run(lost_contact=False)
        self.assertEqual(player.playlist, [])
        self.assertEqual(state["state"], "stopped")

    def test_a_player_that_was_stopped_is_left_alone(self):
        a, player, state = self._run(playing=False)
        self.assertEqual(player.playlist, [])
        self.assertEqual(state["state"], "stopped")

    def test_contact_lost_but_playlist_kept_changes_nothing(self):
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            await a._load()
            await asyncio.sleep(0.01)
            self._playing(a, player)
            await asyncio.sleep(0.01)
            player.lost_contact = True
            player.calls.clear()
            event(a, "Playlist", TransportState="Playing", IdArray=id_array(*player.playlist))
            await asyncio.sleep(0.05)
            return a, player
        a, player = asyncio.run(run())
        self.assertEqual(player.calls, [])
        self.assertFalse(player.lost_contact)
        self.assertIsNone(a._resume_from)


class AnnouncementTest(unittest.TestCase):
    """A Linn that lost power announced itself as it booted, but was only
    noticed at the next subscription renewal, minutes later, while Plexamp
    went on showing it playing."""

    def _announce(self, location, nts="ssdp:alive"):
        return (f"NOTIFY * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nNT: upnp:rootdevice\r\n"
                f"NTS: {nts}\r\nLOCATION: {location}\r\nBOOTID.UPNP.ORG: 1\r\n\r\n").encode()

    def test_a_player_announcing_itself_is_checked_at_once(self):
        import openhome.discover as odisc
        player = mock.Mock(location_url="http://10.0.0.5/d.xml")
        discover = odisc.SsdpDiscover(mock.AsyncMock())
        with mock.patch.object(odisc, "devices", [player]):
            odisc.AnnouncementProtocol(discover).datagram_received(self._announce("http://10.0.0.5/d.xml"), None)
            odisc.AnnouncementProtocol(discover).datagram_received(
                self._announce("http://10.0.0.5/d.xml", "ssdp:byebye"), None)
        player.check_soon.assert_called_once_with()

    def test_checks_are_at_most_one_a_minute(self):
        async def run():
            d = od.OpenHomeDevice("http://10.0.0.5/d.xml")
            d.check_soon()
            first = d._check.is_set()
            d._check.clear()
            d.check_soon()
            return first, d._check.is_set()
        self.assertEqual(asyncio.run(run()), (True, False))

    def test_a_check_cuts_the_wait_short(self):
        async def run():
            d = od.OpenHomeDevice("http://10.0.0.5/d.xml")
            loop = asyncio.get_running_loop()
            start = loop.time()
            asyncio.get_running_loop().call_later(0.05, d.check_soon)
            await d._wait(5)
            return loop.time() - start, d._check.is_set()
        elapsed, still_set = asyncio.run(run())
        self.assertLess(elapsed, 1)
        self.assertFalse(still_set)


SOURCE_XML = ("<SourceList><Source><Name>Playlist</Name><Type>Playlist</Type><Visible>true</Visible></Source>"
              "<Source><Name>Radio</Name><Type>Radio</Type><Visible>true</Visible></Source>"
              "<Source><Name>Computer</Name><Type>Digital</Type><Visible>true</Visible></Source></SourceList>")


class SourceSwitchTest(unittest.TestCase):
    """Seen live: a home automation switched a Linn to its optical input while
    it played. The playlist stopped, Plexamp was told stopped, and dropped the
    queue, so the music could not be resumed from it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_path = pa.settings.config_path
        pa.settings.config_path = self.tmp.name

    def tearDown(self):
        pa.settings.config_path = self._old_path
        self.tmp.cleanup()

    def _run(self, *steps, after=None, wait=0.05):
        async def run():
            with mock.patch.object(pa, "SOURCE_SWITCH_SECONDS", 0.2), \
                    mock.patch.object(pa, "SEEK_WAIT_SECONDS", 0.05):
                a, player = adapter(FakeQueue(selected=5))
                event(a, "Product", SourceXml=SOURCE_XML, SourceIndex=0, Standby="false")
                await a._load()
                await asyncio.sleep(0.01)
                current = a._entry(item_id=1005).linn_id
                event(a, "Playlist", TransportState="Playing", Id=current)
                event(a, "Time", Seconds=42, Duration=200)
                await asyncio.sleep(0.01)
                for step in steps:
                    step(a)
                await asyncio.sleep(wait)
                if after:
                    await after(a, player)
                return a, player, await a.get_state()
        return asyncio.run(run())

    def _input(self, a):
        event(a, "Product", SourceIndex=2)
        event(a, "Time", Seconds=166, Duration=0)

    def _stopped(self, a):
        event(a, "Playlist", TransportState="Stopped", Id=0)

    def test_a_switch_to_an_input_keeps_the_queue_paused(self):
        a, player, state = self._run(self._input, self._stopped)
        self.assertEqual((state["state"], state["time"]), ("paused", 42000))

    def test_the_switch_can_be_reported_after_the_stop(self):
        a, player, state = self._run(self._stopped, self._input)
        self.assertEqual((state["state"], state["time"]), ("paused", 42000))

    def test_while_waiting_for_a_switch_controllers_are_told_paused(self):
        a, player, state = self._run(self._stopped, wait=0.01)
        self.assertEqual(state["state"], "paused")

    def test_a_stop_with_no_switch_is_reported_once_the_wait_is_over(self):
        a, player, state = self._run(self._stopped, wait=0.3)
        self.assertEqual(state["state"], "stopped")

    def test_a_stop_asked_for_is_reported_at_once(self):
        async def stop(a, player):
            await a.stop("plexamp")
            event(a, "Playlist", TransportState="Stopped", Id=0)
        a, player, state = self._run(after=stop)
        self.assertEqual(state["state"], "stopped")

    def test_play_selects_the_playlist_again_and_carries_on(self):
        async def play(a, player):
            player.calls.clear()
            await a.play()
            await asyncio.sleep(0.1)
        a, player, state = self._run(self._input, self._stopped, after=play)
        self.assertIn(("SetSourceBySystemName", "Playlist"), player.calls)
        self.assertIn(("SeekSecondAbsolute", 42), player.calls)

    def _standby(self, a):
        event(a, "Product", Standby="true")

    def test_standby_keeps_the_queue_paused(self):
        """Seen live: standby stopped the playlist, Plexamp was told stopped
        and dropped the queue."""
        a, player, state = self._run(self._standby, self._stopped)
        self.assertEqual((state["state"], state["time"]), ("paused", 42000))

    def test_standby_reported_after_the_stop_keeps_the_queue_paused(self):
        a, player, state = self._run(self._stopped, self._standby, wait=0.3)
        self.assertEqual((state["state"], state["time"]), ("paused", 42000))

    def test_play_after_standby_wakes_the_player_and_carries_on(self):
        async def play(a, player):
            player.calls.clear()
            await a.play()
            await asyncio.sleep(0.1)
        a, player, state = self._run(self._standby, self._stopped, after=play)
        self.assertEqual(player.calls[0], ("SetStandby", "false"))
        self.assertIn(("SeekSecondAbsolute", 42), player.calls)

    def test_switching_while_stopped_changes_nothing(self):
        async def run():
            a, player = adapter(FakeQueue(selected=5))
            event(a, "Product", SourceXml=SOURCE_XML, SourceIndex=0)
            event(a, "Playlist", TransportState="Stopped", Id=0)
            event(a, "Product", SourceIndex=2)
            return await a.get_state()
        self.assertEqual(asyncio.run(run())["state"], "stopped")

    def test_the_playlist_source_is_found(self):
        self.assertEqual(pa.playlist_source_index(SOURCE_XML), 0)
        self.assertIsNone(pa.playlist_source_index(""))


class AbsentPlayerTest(unittest.TestCase):
    """Seen live: a Linn switched off at the wall was logged five times every
    18 seconds, nearly 6,000 lines in a morning."""

    def _device(self):
        d = od.OpenHomeDevice("http://10.0.0.5/x.xml")
        d.name, d.uuid = "Amp", "u1"
        return d

    def test_an_absent_player_is_tried_less_and_less_often(self):
        d = self._device()
        all_missing = list(od.EVENTED_SERVICES)
        with mock.patch("builtins.print") as printed:
            waits = [d._next_wait(all_missing) for _ in range(7)]
        self.assertEqual(waits, [15, 30, 60, 120, 240, 300, 300])
        self.assertEqual(printed.call_count, 1)

    def test_coming_back_is_logged_and_resets_the_wait(self):
        d = self._device()
        with mock.patch("builtins.print") as printed:
            for _ in range(3):
                d._next_wait(list(od.EVENTED_SERVICES))
            self.assertEqual(d._next_wait([]), od.SUBSCRIBE_SECONDS // 2)
            self.assertEqual(d._next_wait(list(od.EVENTED_SERVICES)), od.RETRY_SECONDS)
        self.assertIn("answering again", printed.call_args_list[1].args[0])

    def test_a_player_that_said_goodbye_is_left_until_it_is_back(self):
        d = self._device()
        with mock.patch("builtins.print"):
            d.said_goodbye()
            self.assertEqual(d._next_wait(list(od.EVENTED_SERVICES)), od.MAX_RETRY_SECONDS)

    def test_goodbye_is_heard_by_uuid(self):
        import openhome.discover as odisc
        player = mock.Mock(uuid="4c494e4e-1")
        discover = odisc.SsdpDiscover(mock.AsyncMock())
        bye = (b"NOTIFY * HTTP/1.1\r\nNT: upnp:rootdevice\r\nNTS: ssdp:byebye\r\n"
               b"USN: uuid:4c494e4e-1::upnp:rootdevice\r\n\r\n")
        with mock.patch.object(odisc, "devices", [player]):
            odisc.AnnouncementProtocol(discover).datagram_received(bye, None)
        player.said_goodbye.assert_called_once_with()

    def test_an_absent_player_announcing_itself_is_checked_at_once(self):
        async def run():
            d = self._device()
            with mock.patch("builtins.print"):
                d._next_wait(list(od.EVENTED_SERVICES))
            d._last_check = 0
            d.check_soon()
            d._check.clear()
            d.check_soon()  # within the minute, but the player was absent
            return d._check.is_set()
        self.assertTrue(asyncio.run(run()))


if __name__ == "__main__":
    unittest.main()
