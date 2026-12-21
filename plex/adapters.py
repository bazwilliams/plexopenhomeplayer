import asyncio
import re
from time import monotonic
from urllib.parse import quote
from xml.sax.saxutils import escape

import aiohttp
from dotmap import DotMap
from starlette.datastructures import QueryParams

from openhome.device import OpenHomeError, decode_id_array
from plex import server_address, signal_path
from plex.play_queue import PlayQueue, UNLIMITED
from utils import g, pms_header, clamp_elapsed, brief_error
from settings import settings

adapters = {}


class PlexLib(object):

    def __init__(self):
        self.protocol = ''
        self.address = ''
        self.port = ''
        self.token = ''
        self.machine_id = ''
        # The server's IPv4 address on the player's network, when the
        # controller gave its IPv6 name. PLEX_LAN_ADDRESS overrides it.
        self.lan_address = None

    def build_url(self, resource, token=True):
        protocol, address = self.protocol, self.address
        lan_address = settings.plex_lan_address or self.lan_address
        if settings.force_http and address and address.endswith(".plex.direct"):
            # plex.direct encodes the server address in its first label, as
            # 10-0-0-14.<hash>.plex.direct for IPv4 and the dashed form of the
            # address for IPv6.
            head = address.split(".")[0]
            if lan_address:
                address = lan_address
                protocol = "http"
            elif head.count("-") == 3 and head.replace("-", "").isdigit():
                address = head.replace("-", ".")
                protocol = "http"
            else:
                # An IPv6 plex.direct name cannot be rewritten to something a
                # renderer can fetch without being told the address to use.
                print(f"FORCE_HTTP is set but no LAN address can be derived from "
                      f"{address}; set PLEX_LAN_ADDRESS to the server's LAN address")
        elif address and address.endswith(".plex.direct") and lan_address:
            # A controller on IPv6 names the server by its IPv6 address, and
            # players that only do IPv4 (Linn among them) then cannot fetch
            # anything from it. The same plex.direct name for the LAN IPv4
            # address keeps https, as the certificate covers every name under
            # the server's hash.
            head, rest = address.split(".", 1)
            if not (head.count("-") == 3 and head.replace("-", "").isdigit()):
                address = f"{lan_address.replace('.', '-')}.{rest}"
        url = f"{protocol}://{address}:{self.port}{resource}"
        if token:
            if "?" in resource:
                url += f"&X-Plex-Token={self.token}"
            else:
                url += f"?X-Plex-Token={self.token}"
        return url

    def update(self, query: QueryParams):
        if query is None:
            return
        self.protocol = query.get("protocol", self.protocol)
        self.address = query.get("address", self.address)
        self.port = int(query.get("port", self.port))
        self.token = query.get("token", self.token)
        machine_id = query.get("machineIdentifier", self.machine_id)
        if machine_id != self.machine_id:
            self.lan_address = None
        self.machine_id = machine_id

    def needs_lan_address(self):
        """Whether the server is named by an address an IPv4-only player can't use."""
        if not self.address or not self.address.endswith(".plex.direct"):
            return False
        head = self.address.split(".")[0]
        return not (head.count("-") == 3 and head.replace("-", "").isdigit())

    def get_info(self):
        return dict(protocol=self.protocol,
                    address=self.address,
                    port=self.port,
                    machineIdentifier=self.machine_id)

    def get_queue(self, container_key):
        return PlayQueue(container_key, self)

    def get_timeline(self):
        return self.build_url("/:/timeline", token=False)



# The window of the Plex play queue kept in the player's playlist: a few played
# tracks behind the current one, so "previous" works from the player's own app,
# and enough ahead that the player always has the next track ready and a
# player that stops answering for a while never runs dry. Every track URL is
# built just before it goes in, so its Plex token is always fresh.
HISTORY = 3
AHEAD = 6

# How long a controller's command waits for the player before it is answered.
# Linn players can stall for 20 seconds or more; past this the command carries
# on in the background and the controller is answered anyway, rather than left
# spinning.
RESPOND_WITHIN = 8

# After a load, how long controllers go on being told playing (or paused) until
# the player reports the new track. Its events lag behind, and the Stopped it
# sent when its playlist was cleared can arrive after the load has finished;
# a controller shown that sends stop. Only a cap: the new track ends it.
LOAD_GRACE_SECONDS = 15
# How long to watch a player after putting its queue back, in case it starts
# playing by itself.
RESTORE_SETTLE_SECONDS = 3
# How long after the playlist stops by itself a switch to another source (an
# input, radio) still counts as the reason. The player reports the two
# separately, in either order. Until then controllers are told paused, not
# stopped, since stopped makes Plexamp drop the queue.
SOURCE_SWITCH_SECONDS = 3

# The player itself, in a Linn's Exakt2 device list (as against Exakt speakers).
EXAKT_INTERNAL_DEVICE = "linn.co.uk/internal"
ACTIVE_STATES = ("PLAYING", "PAUSED_PLAYBACK", "TRANSITIONING")

# How long a load waits for the player to start the track before seeking into
# it. A seek sent while the player is still buffering the track is accepted and
# then ignored, so the track plays from the start.
SEEK_WAIT_SECONDS = 10

TRANSPORT_STATES = {"Playing": "PLAYING", "Paused": "PAUSED_PLAYBACK",
                    "Stopped": "STOPPED", "Buffering": "TRANSITIONING"}
PLEX_STATES = {"PLAYING": "playing", "TRANSITIONING": "playing",
               "PAUSED_PLAYBACK": "paused", "STOPPED": "stopped"}

MIME_TYPES = {"flac": "audio/x-flac", "mp3": "audio/mpeg", "aac": "audio/mp4", "alac": "audio/mp4",
              "m4a": "audio/mp4", "mp4": "audio/mp4", "ogg": "audio/ogg", "vorbis": "audio/ogg",
              "opus": "audio/ogg", "wav": "audio/wav", "aiff": "audio/aiff", "dsf": "audio/dsf"}


def adapter_by_device(device, query_params: QueryParams = None):
    a = adapters.get(device.uuid, None)
    if a is None:
        a = PlexLinnAdapter(device, query_params)
        adapters[device.uuid] = a
    elif query_params is not None:
        a.plex_lib.update(query_params)
    return a


def remove_adapter(adapter):
    adapter.stop_plex_tv_notify()
    del adapters[adapter.device.uuid]


def playlist_source_index(source_xml):
    """The index of the Playlist source in Product's SourceXml, or None."""
    sources = re.findall(r"<Source>(.*?)</Source>", source_xml or "", re.S)
    for i, source in enumerate(sources):
        if re.search(r"<Type>\s*Playlist\s*</Type>", source):
            return i
    return None


def window_offsets(current, total, wrap=False):
    """The queue offsets the player's playlist should hold, in play order.

    With wrap (repeat all) the window runs on past the end of the queue into
    its start, and a queue shorter than the window appears once.
    """
    if wrap and total not in (0, UNLIMITED):
        offsets = []
        for d in range(-HISTORY, AHEAD + 1):
            o = (current + d) % total
            if o not in offsets:
                offsets.append(o)
        return offsets
    return [o for o in range(max(0, current - HISTORY), current + AHEAD + 1) if o < total]


def didl_for(track, uri, art_uri=None):
    """DIDL-Lite for a Plex track, which is what the player shows in its app."""
    media = track.Media[0] if track.Media else DotMap()
    codec = str(media.audioCodec or media.container or "").lower()
    mime = MIME_TYPES.get(codec, "*")
    seconds = int(track.duration or 0) // 1000
    duration = f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"
    artist = track.originalTitle or track.grandparentTitle or ""
    parts = [
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">',
        f'<item id="{escape(str(track.ratingKey or ""))}" parentID="{escape(str(track.parentRatingKey or ""))}" '
        'restricted="1">',
        f'<dc:title>{escape(str(track.title or ""))}</dc:title>',
        f'<upnp:artist>{escape(str(artist))}</upnp:artist>',
        f'<upnp:album>{escape(str(track.parentTitle or ""))}</upnp:album>',
    ]
    if track.grandparentTitle:
        parts.append(f'<upnp:albumArtist>{escape(str(track.grandparentTitle))}</upnp:albumArtist>')
    if track.index:
        parts.append(f'<upnp:originalTrackNumber>{track.index}</upnp:originalTrackNumber>')
    if art_uri:
        parts.append(f'<upnp:albumArtURI>{escape(art_uri)}</upnp:albumArtURI>')
    parts.append('<upnp:class>object.item.audioItem.musicTrack</upnp:class>')
    parts.append(f'<res protocolInfo="http-get:*:{mime}:*" duration="{duration}">{escape(uri)}</res>')
    parts.append('</item></DIDL-Lite>')
    return "".join(parts)


class LinnState(object):
    """What the player last reported, from its events."""

    def __init__(self):
        self.state = None
        self.volume = None
        self.muted = None
        self.elapsed = 0
        self.duration = 0
        self.track_id = 0
        self.id_array = None
        self.source_index = None
        self.standby = None


class WindowEntry(object):

    def __init__(self, linn_id, item_id):
        self.linn_id = linn_id
        self.item_id = item_id
        # Whether the player has listed this track in its IdArray yet. IdArray
        # events lag behind inserts, so a track missing from one only counts
        # as removed if an earlier one showed it.
        self.confirmed = False

    def __repr__(self):
        return f"{self.linn_id}:{self.item_id}"


class PlexLinnAdapter(object):

    def __init__(self, device, query: QueryParams = None):
        self.device = device
        self.plex_lib = PlexLib()
        if query is not None:
            self.plex_lib.update(query)
        self.queue = None
        self.state = LinnState()
        self.shuffle = 0
        self.plex_bind_token = None
        self.no_notice = False
        self.wait_state_change_events = []
        self._plex_tv_task = None
        # The player's playlist, as this adapter filled it, in play order.
        self.window = []
        self._volume_max = 100
        # "playing" or "paused" while a new queue is being loaded, reported to
        # controllers instead of the stopped state the player passes through.
        self._loading = None
        # Once a load has finished: until when _loading still stands, and the
        # playlist entry whose arrival ends it.
        self._loading_until = 0
        self._loading_id = None
        # Seconds into the track at the last Time event, to tell a track that
        # ran to its end from one that was skipped.
        self._last_seconds = 0
        # Tracks this adapter deleted that the player's IdArray may still list,
        # since its events lag behind; the tidy-up must not delete them again.
        self._deleted = set()
        self._lock = asyncio.Lock()
        # Set once a restart's session has been resumed (or found absent), so
        # controllers are not answered from an adapter that knows nothing yet.
        self._ready = asyncio.Event()
        self._ignoring_stops = False
        # Seconds into the current track when the player lost its playlist
        # (it lost power or restarted) while playing. The queue is put back in
        # its playlist and reported paused there until played or stopped.
        self._resume_from = None
        self._restoring = False
        # Which of the player's sources is its playlist, from its SourceXml.
        self._playlist_source = None
        # Seconds into the track, as the playlist last reported it; Time
        # events from other sources are not counted.
        self._playlist_seconds = 0
        # (when, seconds into the track) after the playlist stopped without
        # being told to, while that may yet turn out to be a source switch.
        self._unexpected_stop = None
        self._stop_requested_at = 0
        # What the player's Info service last said it is decoding, with the
        # Uri it said it for, so details from the previous track are not
        # reported against the next one.
        self._decoding = {}
        # A Linn's processing stages from its Exakt2 settings (Custom filters,
        # Space Optimisation; none when they are off or the player has no
        # Exakt2 service), and the settings change count they were read at.
        self._linn_stages = []
        self._exakt_seq = None
        self._exakt_settings = None
        # The room the player says it is in, which Space Optimisation is for.
        self._room = None
        device.listeners.append(self.on_event)

    # --- events from the player -------------------------------------------------

    def on_event(self, service, props):
        changed = set()
        s = self.state
        if service == "Playlist":
            before = s.state
            if "TransportState" in props:
                new = TRANSPORT_STATES.get(props["TransportState"], s.state)
                if new != s.state:
                    s.state = new
                    changed.add("state")
                    if new != "STOPPED":
                        self._ignoring_stops = False
                    if new == "PLAYING" and not self._restoring:
                        # Played from the player's own app.
                        self._resume_from = None
                        self._unexpected_stop = None
                    if new == "STOPPED" and before in ACTIVE_STATES and not self._loading \
                            and monotonic() - self._stop_requested_at > SOURCE_SWITCH_SECONDS:
                        self._stopped_by_itself()
            if "IdArray" in props:
                s.id_array = decode_id_array(props["IdArray"])
                present = set(s.id_array)
                if getattr(self.device, "lost_contact", False):
                    self.device.lost_contact = False
                    if self._playlist_lost(present, before):
                        if self._resume_from is None:
                            self._resume_from = self._last_seconds
                        changed.add("state")
                        asyncio.create_task(self._restore_playlist())
                self._deleted &= present
                for e in self.window:
                    if e.linn_id in present:
                        e.confirmed = True
            if "Id" in props:
                new_id = int(props["Id"] or 0)
                if new_id != s.track_id:
                    s.track_id = new_id
                    changed.add("current_uri")
                    asyncio.create_task(self._on_track_changed(new_id))
        elif service == "Info":
            if self._on_info(props):
                changed.add("signal_path")
        elif service == "Exakt2":
            seq = props.get("SettingsChangedSeq")
            if seq is not None and seq != self._exakt_seq:
                self._exakt_seq = seq
                asyncio.create_task(self._read_optimisation())
        elif service == "Goodbye":
            if self._gone_away():
                changed.add("state")
        elif service == "Product":
            if "ProductRoom" in props and props["ProductRoom"] != self._room:
                self._room = props["ProductRoom"] or None
                if self._update_linn_stages():
                    changed.add("signal_path")
            if "SourceXml" in props:
                self._playlist_source = playlist_source_index(props["SourceXml"])
            if "SourceIndex" in props:
                was_on = self._on_playlist()
                s.source_index = int(props["SourceIndex"] or 0)
                if was_on is not False and self._on_playlist() is False and self._left_playlist():
                    changed.add("state")
            if "Standby" in props:
                was_standby = s.standby
                s.standby = props["Standby"] in ("true", "1")
                # Standby stops the playlist, which is no reason to drop the
                # queue: keep it paused, as for another source.
                if s.standby and was_standby is False and self._left_playlist():
                    changed.add("state")
        elif service == "Time" and self._on_playlist() is False:
            # Another source's time, such as an input's.
            pass
        elif service == "Time":
            if "Duration" in props:
                s.duration = int(props["Duration"] or 0) * 1000
            if "Seconds" in props:
                seconds = int(props["Seconds"] or 0)
                if not 0 <= seconds - s.elapsed // 1000 <= 2:
                    changed.add("elapsed_jump")
                if seconds:
                    self._last_seconds = seconds
                s.elapsed = seconds * 1000
                self._playlist_seconds = seconds
        elif service == "Volume":
            if "VolumeMax" in props and int(props["VolumeMax"] or 0) > 0:
                self._volume_max = int(props["VolumeMax"])
            if "Volume" in props:
                s.volume = round(int(props["Volume"] or 0) * 100 / self._volume_max)
                changed.add("volume")
            if "Mute" in props:
                s.muted = "1" if props["Mute"] in ("true", "1") else "0"
                changed.add("volume")
        if self._loading:
            self._settle_loading()
        if changed:
            self._wake(changed)

    INFO_DETAILS = ("CodecName", "SampleRate", "BitDepth", "Lossless")

    def _on_info(self, props):
        """Keep what the player says it is decoding. A new Uri starts afresh:
        its details arrive with it or in a later event."""
        before = dict(self._decoding)
        if "Uri" in props and props["Uri"] != self._decoding.get("Uri"):
            self._decoding = {"Uri": props["Uri"]}
        for key in self.INFO_DETAILS:
            if key in props:
                self._decoding[key] = props[key]
        return self._decoding != before

    def _decoding_for(self, track):
        """The Info details, if they are for this track's file."""
        uri = self._decoding.get("Uri") or ""
        try:
            part = track.Media[0].Part[0].key
        except (IndexError, KeyError, AttributeError, TypeError):
            return None
        if not part or str(part) not in uri:
            return None
        return self._decoding

    async def _read_optimisation(self):
        """Read a Linn's processing settings, after they changed."""
        settings_xml = None
        try:
            res = await self.device.action("Exakt2", "GetDeviceSettings", DeviceId=EXAKT_INTERNAL_DEVICE)
            settings_xml = next((v for v in res.values() if isinstance(v, str) and "<" in v), None)
        except Exception as e:
            print(f"{self.device.name}: could not read its Linn settings: {brief_error(e)}")
        self._exakt_settings = settings_xml
        if self._update_linn_stages():
            self._wake({"signal_path"})

    def _update_linn_stages(self):
        """Work out the Linn stages again; whether they changed."""
        stages = signal_path.linn_stages(self._exakt_settings, room=self._room)
        if stages == self._linn_stages:
            return False
        self._linn_stages = stages
        return True

    async def signal_path(self):
        """The current track's signal path for Plexamp, or None."""
        if self.queue is None:
            return None
        track = await self.queue.selected_track()
        return signal_path.build(signal_path.source_format(track),
                                 signal_path.decoded_format(self._decoding_for(track)),
                                 self.device.name, self._linn_stages)

    def _gone_away(self):
        """The player said goodbye, as a Linn does when it loses power. If it
        was playing the queue, report it paused there at once, rather than
        playing until it is back; when it is back it gets its queue again."""
        if self.queue is None or self._loading or self.state.state not in ACTIVE_STATES:
            return False
        self._resume_from = self._playlist_seconds
        self.state.state = "STOPPED"
        print(f"{self.device.name} went away while playing, keeping its queue paused "
              f"{self._resume_from}s in")
        return True

    def _on_playlist(self):
        """Whether the player is on its playlist source; None if not known."""
        if self.state.source_index is None or self._playlist_source is None:
            return None
        return self.state.source_index == self._playlist_source

    def _stopped_by_itself(self):
        """The playlist stopped without being told to: at the end of the queue,
        from the player's app, or because another source was selected."""
        on_playlist = self._on_playlist()
        if on_playlist is False or self.state.standby:
            # The switch (or standby) was reported first.
            self._switched_away(self._playlist_seconds)
            return
        if on_playlist is None:
            # A player that does not say which source it is on.
            return
        self._unexpected_stop = (monotonic(), self._playlist_seconds)
        try:
            # Tell controllers stopped once the wait is over, unless a source
            # switch turned up meanwhile.
            asyncio.get_running_loop().call_later(SOURCE_SWITCH_SECONDS, self._wake, {"state"})
        except RuntimeError:
            pass

    def _left_playlist(self):
        """The player switched from its playlist to another source. Returns
        whether controllers are now to be told paused."""
        if self.queue is None or self._loading:
            return False
        recent = self._recent_unexpected_stop()
        if recent is not None:
            self._switched_away(recent)
            return True
        if self.state.state in ACTIVE_STATES:
            # The playlist's Stopped is still to come.
            self._switched_away(self._playlist_seconds)
            return True
        return False

    def _switched_away(self, seconds):
        """Something else took the player over, such as an input selected by
        a home automation. Keep the queue, paused where it was, so play carries
        on: it reloads the playlist there and selects it again."""
        self._unexpected_stop = None
        if self.queue is None or self._resume_from is not None:
            return
        self._resume_from = seconds
        print(f"{self.device.name} left its playlist (standby or another source), keeping its queue paused {seconds}s in")

    def _recent_unexpected_stop(self):
        if self._unexpected_stop and monotonic() - self._unexpected_stop[0] < SOURCE_SWITCH_SECONDS:
            return self._unexpected_stop[1]
        return None

    def _playlist_lost(self, present, before):
        """Whether the player came back from losing contact (a power cut or a
        restart) without the playlist it was playing from."""
        return (self.queue is not None and not self._loading and bool(self.window)
                and (before in ACTIVE_STATES or self._resume_from is not None)
                and not any(e.linn_id in present for e in self.window))

    async def _restore_playlist(self):
        """Put the queue back in a player that lost its playlist, without
        playing it.

        The current track goes first, so playing from the player's own app
        starts there; the tracks before it come back as the window moves on.
        Plexamp is told the queue is paused, so it keeps showing it and play
        carries on from where the music stopped.
        """
        name = self.device.name
        self._restoring = True
        try:
            async with self._lock:
                if self.queue is None or self._resume_from is None:
                    return
                current = await self.queue.selected_offset()
                total = await self.queue.total_count()
                offsets = window_offsets(current, total, wrap=self.queue.repeat == 2)
                offsets = offsets[offsets.index(current):] if current in offsets else [current]
                self.window = []
                self._deleted = set()
                after = 0
                for o in offsets:
                    track = await self.queue.track(o)
                    after = await self._insert(after, track)
                    self.window.append(WindowEntry(after, track.playQueueItemID))
                self.save_session()
                print(f"{name} lost its playlist (power cut or restart), put the queue back, "
                      f"paused at position {current}, {self._resume_from}s in")
            # A player can start an empty playlist's first track by itself as
            # it goes in. Music starting on its own after a power cut is not
            # wanted, so stop it if it does.
            deadline = monotonic() + RESTORE_SETTLE_SECONDS
            while monotonic() < deadline:
                if self.state.state in ("PLAYING", "TRANSITIONING"):
                    await self._try("stop", self.device.action("Playlist", "Stop"))
                    break
                await self.wait_for_event(deadline - monotonic(), interesting_fields=["state"])
        except Exception as e:
            print(f"{name} could not put its queue back after losing its playlist: {brief_error(e)}")
            self._resume_from = None
            self._wake({"state"})
        finally:
            self._restoring = False

    async def _on_track_changed(self, linn_id):
        """The player moved to another track: follow it in the Plex queue, then
        move the window along."""
        try:
            await self._follow_track(linn_id)
        except Exception as e:
            # A background task: without this, a failure here shows only as
            # "Task exception was never retrieved" and controllers go on
            # showing the previous track.
            print(f"{self.device.name} could not follow the player to its next track: {brief_error(e)}")

    async def _follow_track(self, linn_id):
        async with self._lock:
            entry = self._entry(linn_id=linn_id)
            if entry is None or self.queue is None:
                return
            previous = self._entry(item_id=self._current_item_id())
            if self.queue.repeat == 1 and previous is not None and previous is not entry \
                    and self._ran_to_end():
                # Repeat one: the player went on to the next track as usual,
                # so send it back to the one that just finished.
                await self._try("repeat", self.device.action("Playlist", "SeekId", Value=previous.linn_id))
                return
            offset = await self._offset_of(entry.item_id)
            if offset is not None:
                await self.queue.set_selected_offset(offset)
            await self._reconcile()

    def _ran_to_end(self):
        return self.state.duration and self._last_seconds * 1000 >= self.state.duration - 3000

    # --- the window ---------------------------------------------------------------

    def _entry(self, linn_id=None, item_id=None):
        for e in self.window:
            if (linn_id is not None and e.linn_id == linn_id) or (item_id is not None and e.item_id == item_id):
                return e
        return None

    def _current_item_id(self):
        if self.queue is None or self.queue.info is None:
            return None
        return self.queue.info.playQueueSelectedItemID

    async def _offset_of(self, item_id):
        for idx, track in enumerate(await self.queue.available_tracks()):
            if track.playQueueItemID == item_id:
                return self.queue.start_offset + idx
        return None

    async def _insert(self, after, track):
        uri = self.queue.url_for_track(track)
        thumb = track.thumb or track.parentThumb or track.grandparentThumb
        art = self.plex_lib.build_url(f"/photo/:/transcode?width=600&height=600&minSize=1&upscale=1&url="
                                      f"{quote(str(thumb), safe='')}") if thumb else None
        r = await self.device.action("Playlist", "Insert", AfterId=after, Uri=uri, Metadata=didl_for(track, uri, art))
        return int(r["NewId"])

    async def _reconcile(self):
        """Make the player's playlist hold the window around the selected track.

        Called with the lock held. Edits only what differs, and never removes
        the track that is playing, so playback carries on through it.
        """
        if self.queue is None:
            return
        current = await self.queue.selected_offset()
        total = await self.queue.total_count()
        wanted = [await self.queue.track(o)
                  for o in window_offsets(current, total, wrap=self.queue.repeat == 2)]
        wanted_ids = [t.playQueueItemID for t in wanted]
        playing = self.state.track_id

        # Tracks removed in the player's own app are gone from its playlist.
        # Only ones the player has already listed: IdArray events lag behind
        # inserts, and treating a just-inserted track as removed put it in
        # again, so the player played it twice.
        if self.state.id_array is not None:
            present = set(self.state.id_array)
            self.window = [e for e in self.window
                           if e.linn_id in present or not e.confirmed or e.linn_id == playing]
            # And anything in the playlist this adapter did not put there, such
            # as tracks added in the player's app or left by an earlier load.
            ours = {e.linn_id for e in self.window}
            for linn_id in present - ours - self._deleted - {playing}:
                self._deleted.add(linn_id)
                await self._try("tidy", self.device.action("Playlist", "DeleteId", Value=linn_id))

        async def delete(entry):
            await self.device.action("Playlist", "DeleteId", Value=entry.linn_id)
            self.window.remove(entry)
            self._deleted.add(entry.linn_id)

        for e in list(self.window):
            if e.item_id not in wanted_ids and e.linn_id != playing:
                await delete(e)
        # What is left must already be in queue order. If it is not (the queue
        # was reordered or shuffled), take everything but the playing track out
        # and put it back in order.
        kept = [e.item_id for e in self.window if e.item_id in wanted_ids]
        if kept != [i for i in wanted_ids if i in kept]:
            for e in list(self.window):
                if e.linn_id != playing:
                    await delete(e)

        after = 0
        for track in wanted:
            entry = self._entry(item_id=track.playQueueItemID)
            if entry is None:
                new_id = await self._insert(after, track)
                position = next((i + 1 for i, e in enumerate(self.window) if e.linn_id == after), 0)
                entry = WindowEntry(new_id, track.playQueueItemID)
                self.window.insert(position, entry)
            after = entry.linn_id
        self.save_session()

    # --- surviving a restart ------------------------------------------------------

    def save_session(self):
        """Record what this player is playing, so a restart can pick it up.

        The queue itself lives on the Plex server; what would otherwise be lost
        is which queue it is, how to reach the server, and which playlist
        entry is which queue item.
        """
        if self.queue is None:
            return
        lib = self.plex_lib
        settings.save_session(self.device.uuid, {
            "container_key": self.queue.container_key,
            "plex": {"protocol": lib.protocol, "address": lib.address, "port": lib.port,
                     "token": lib.token, "machine_id": lib.machine_id},
            "window": [[e.linn_id, e.item_id] for e in self.window],
            "repeat": self.queue.repeat,
            "shuffle": self.shuffle,
        })

    async def restore_session(self):
        """Pick up the queue this player was playing before a restart.

        Only if the player is still on one of the tracks this adapter put in
        its playlist, or is stopped with that playlist still in place. If it
        has moved on to something else, such as an album started from its own
        app, the session is dropped and its playlist left alone.
        """
        try:
            await self._restore_session()
        finally:
            self._ready.set()

    async def wait_ready(self, timeout=5):
        """Wait, briefly, until a restart's session is resumed and the player
        has reported its state.

        Until then the adapter would report the player stopped, and a
        controller that thinks it is playing answers that with stop: seen
        live, a restart of this app stopped the music that way.
        """
        deadline = monotonic() + timeout
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except asyncio.TimeoutError:
            return
        while self.state.state is None and monotonic() < deadline:
            await self.wait_for_event(deadline - monotonic(), interesting_fields=["state"])

    async def _restore_session(self):
        session = settings.get_session(self.device.uuid)
        if not session:
            return
        name = self.device.name
        async with self._lock:
            if self.queue is not None:
                # A controller got in first.
                return
            try:
                lib = session["plex"]
                self.plex_lib.protocol, self.plex_lib.address = lib["protocol"], lib["address"]
                self.plex_lib.port, self.plex_lib.token = lib["port"], lib["token"]
                self.plex_lib.machine_id = lib["machine_id"]
                await self._find_lan_address()
                queue = self.plex_lib.get_queue(session["container_key"])
                await queue.get_info()
                ids = decode_id_array((await self.device.action("Playlist", "IdArray")).get("Array"))
                current = int((await self.device.action("Playlist", "Id")).get("Value") or 0)
            except Exception as e:
                # The queue has gone, its token has expired, or the player is
                # not answering: nothing to resume.
                print(f"{name} could not resume its last queue: {brief_error(e)}")
                settings.save_session(self.device.uuid, None)
                return
            saved = {linn_id: item_id for linn_id, item_id in session.get("window", [])}
            # Stop leaves the player on no track (Id 0) with its playlist in
            # place, which is still ours to resume, stopped.
            stopped_on_ours = current == 0 and any(i in saved for i in ids)
            if not stopped_on_ours and (current not in saved or current not in ids):
                print(f"{name} is playing something else now, not resuming its last queue")
                settings.save_session(self.device.uuid, None)
                return
            self.window = [WindowEntry(i, saved[i]) for i in ids if i in saved]
            for e in self.window:
                e.confirmed = True
            queue.repeat = session.get("repeat", 0)
            self.shuffle = session.get("shuffle", 0)
            self.queue = queue
            self._shuffle_from_queue()
            self.state.id_array = ids
            self.state.track_id = current
            if stopped_on_ours:
                # Where the server last had it, from the timelines it was sent.
                offset = await self.queue.selected_offset()
                print(f"{name} resumed {session['container_key']}, stopped at position {offset}")
                self._wake({"state", "current_uri"})
                return
            offset = await self._find_offset(saved[current])
            if offset is None:
                print(f"{name} last queue no longer has its current track, not resuming")
                self.queue = None
                self.window = []
                settings.save_session(self.device.uuid, None)
                return
            await self.queue.set_selected_offset(offset)
            await self._reconcile()
            print(f"{name} resumed {session['container_key']} at position {offset}")
        self._wake({"state", "current_uri"})

    async def _find_offset(self, item_id, pages=20):
        """The queue offset of an item, fetching more of the queue to find it."""
        offset = await self._offset_of(item_id)
        for after in (True, False):
            for _ in range(pages):
                if offset is not None:
                    return offset
                before = await self.queue.available_count()
                await self.queue.more(after=after)
                if await self.queue.available_count() == before:
                    break
                offset = await self._offset_of(item_id)
        return offset

    async def _load(self, paused=False, offset=0):
        """Replace the player's playlist with the window around the selected track."""
        async with self._lock:
            self._loading = "paused" if paused else "playing"
            self._loading_until = 0
            self._resume_from = None
            self._wake({"state"})
            loaded = False
            try:
                await self.device.action("Product", "SetStandby", Value="false")
                await self.device.action("Product", "SetSourceBySystemName", Value="Playlist")
                await self.device.action("Playlist", "DeleteAll")
                self.window = []
                # Gone now, though IdArray events sent before the clear may
                # still list them.
                self._deleted = set(self.state.id_array or [])
                track = await self.queue.selected_track()
                # The selected track goes in first and the rest around it.
                linn_id = await self._insert(0, track)
                self.window = [WindowEntry(linn_id, track.playQueueItemID)]
                self._loading_id = linn_id
                if paused:
                    try:
                        await self.device.action("Playlist", "Pause")
                    except OpenHomeError:
                        await self.device.action("Playlist", "Stop")
                else:
                    # Always, rather than counting on the player to start the
                    # first track of an empty playlist by itself: one seen
                    # buffering a moment later had not, and sat stopped.
                    await self.device.action("Playlist", "SeekId", Value=linn_id)
                if offset >= 1000:
                    await self._wait_until_started(linn_id, paused)
                    await self._try("seek", self.device.action("Playlist", "SeekSecondAbsolute",
                                                               Value=offset // 1000))
                await self._reconcile()
                loaded = True
            finally:
                if loaded:
                    self._loading_until = monotonic() + LOAD_GRACE_SECONDS
                    self._settle_loading()
                else:
                    self._loading = None
                self._wake({"state"})

    async def _wait_until_started(self, linn_id, paused=False):
        """Wait for the player to be playing (or paused on) a track, briefly."""
        wanted = "PAUSED_PLAYBACK" if paused else "PLAYING"
        deadline = monotonic() + SEEK_WAIT_SECONDS
        while not (self.state.track_id == linn_id and self.state.state == wanted):
            remaining = deadline - monotonic()
            if remaining <= 0:
                print(f"{self.device.name} track not started after {SEEK_WAIT_SECONDS}s, seeking anyway")
                return
            await self.wait_for_event(remaining, interesting_fields=["state", "current_uri"])

    def _settle_loading(self):
        """End the loading state once the player shows the loaded track."""
        if not self._loading or not self._loading_until:
            return
        arrived = self.state.track_id == self._loading_id and (
            self.state.state == "PLAYING" or
            (self._loading == "paused" and self.state.state == "PAUSED_PLAYBACK"))
        if arrived or monotonic() >= self._loading_until:
            self._loading = None

    async def _try(self, what, coro):
        try:
            return await coro
        except (OpenHomeError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            print(f"{self.device.name} {what} failed: {brief_error(e)}")
            return None

    async def _respond_within(self, what, coro):
        """Run a command, but answer the controller after RESPOND_WITHIN seconds
        even if the player has not finished, rather than leave it spinning."""
        task = asyncio.create_task(self._try(what, coro))
        try:
            await asyncio.wait_for(asyncio.shield(task), RESPOND_WITHIN)
        except asyncio.TimeoutError:
            print(f"{self.device.name} {what} still waiting on the player, answering the controller anyway")

    # --- commands from controllers ----------------------------------------------

    async def _find_lan_address(self):
        """Look up the server's IPv4 address on this player's network, when the
        controller named it by IPv6 and PLEX_LAN_ADDRESS is not set."""
        lib = self.plex_lib
        if settings.plex_lan_address or not lib.machine_id or not lib.needs_lan_address():
            return
        addresses = await server_address.local_ipv4_addresses(lib.machine_id, preferred_uuid=self.device.uuid)
        found = server_address.closest(addresses, self.device.ip)
        if found and found != lib.lan_address:
            print(f"{self.device.name} will reach the Plex server at {found}")
        elif not found:
            print(f"{self.device.name} could not find the Plex server's IPv4 address on plex.tv; "
                  f"set PLEX_LAN_ADDRESS if tracks will not play")
        lib.lan_address = found

    async def play_media(self, container_key, key=None, offset=0, paused=False, query_params: QueryParams = None):
        if query_params is not None:
            self.plex_lib.update(query_params)
        await self._find_lan_address()
        self.queue = self.plex_lib.get_queue(container_key)
        await self.queue.get_info()
        self._shuffle_from_queue()
        print(f"{self.device.name} load queue {container_key} at {offset}ms{' paused' if paused else ''}")
        await self._respond_within("load", self._load(paused=paused, offset=offset))

    async def refresh_queue(self, playQueueID):
        await self.queue.refresh_queue(playQueueID)
        self._shuffle_from_queue()

        async def reconcile():
            async with self._lock:
                await self._reconcile()

        await self._respond_within("refresh", reconcile())
        self._wake({"state"})

    def _shuffle_from_queue(self):
        """Report shuffle as the server has the queue, not as last set here.

        Some queues, such as Plexamp's artist mixes, start shuffled, and
        reporting them unshuffled left the controller's button the wrong way
        round.
        """
        info = self.queue.info if self.queue is not None else None
        if info is not None and info.get("playQueueShuffled") is not None:
            self.shuffle = 1 if info.playQueueShuffled else 0

    async def set_shuffle(self, shuffle):
        """Shuffle or unshuffle the queue on the server, then follow it.

        A controller only says what it wants; reordering the queue is the
        player's job, done by the server, which keeps the current track and
        reorders what comes after it.
        """
        shuffle = 1 if int(shuffle) else 0
        if self.queue is None or self.queue.info is None:
            self.shuffle = shuffle
            return
        if shuffle == self.shuffle:
            return
        queue_id = self.queue.info.playQueueID
        action = "shuffle" if shuffle else "unshuffle"
        url = self.plex_lib.build_url(f"/playQueues/{queue_id}/{action}")
        async with g.http.put(url, headers={"Accept": "application/json"}) as r:
            r.raise_for_status()
        print(f"{self.device.name} {action}d queue {queue_id}")
        await self.refresh_queue(queue_id)
        self.shuffle = shuffle
        self.save_session()

    def _resuming(self):
        """Whether the player is stopped with a restored queue to carry on."""
        return self._resume_from is not None and self.state.state in ("STOPPED", None)

    async def play(self):
        if self._resuming():
            # Reload rather than play what was put back: the player comes back
            # from a power cut in standby, and the load wakes it, selects the
            # playlist and seeks to where the music stopped.
            offset = self._resume_from * 1000
            self._loading = "playing"
            self._resume_from = None
            await self._respond_within("play", self._load(offset=offset))
            return
        current = self._entry(item_id=self._current_item_id())
        if self.state.track_id == 0 and current is not None:
            await self._respond_within("play", self.device.action("Playlist", "SeekId", Value=current.linn_id))
        else:
            await self._respond_within("play", self.device.action("Playlist", "Play"))

    async def pause(self):
        if self._resuming():
            return
        await self._respond_within("pause", self.device.action("Playlist", "Pause"))

    async def stop(self, source=None):
        """Stop, unless the player is already stopped with nothing loading.

        Controllers can send stop about once a second for a minute (seen live
        when one Plexamp took a queue over from another), and passing each one
        on made the player flap.
        """
        redundant = self.state.state == "STOPPED" and not self._loading
        self._loading = None
        self._stop_requested_at = monotonic()
        self._unexpected_stop = None
        if self._resume_from is not None:
            # Stopping a restored queue: it was only reported paused.
            self._resume_from = None
            self._wake({"state"})
        if redundant:
            if not self._ignoring_stops:
                print(f"{self.device.name} already stopped, ignoring repeated stop from {source}")
                self._ignoring_stops = True
            return
        print(f"{self.device.name} stop from {source}: player {self.state.state}, "
              f"elapsed {self.state.elapsed // 1000}s")
        await self._respond_within("stop", self.device.action("Playlist", "Stop"))

    async def next(self):
        await self._respond_within("next", self.device.action("Playlist", "Next"))

    async def prev(self):
        if self.state.elapsed > 5000:
            await self.seek(0)
        else:
            await self._respond_within("previous", self.device.action("Playlist", "Previous"))

    async def skip_to_track(self, key):
        await self.queue.select_track_key(key)
        entry = self._entry(item_id=self._current_item_id())
        if entry is not None:
            await self._respond_within("skip", self.device.action("Playlist", "SeekId", Value=entry.linn_id))
        else:
            await self._respond_within("skip", self._load())

    async def seek(self, offset):
        if self._resuming():
            self._resume_from = max(0, int(offset)) // 1000
            self._wake({"state"})
            return
        await self._respond_within("seek", self.device.action("Playlist", "SeekSecondAbsolute",
                                                              Value=max(0, int(offset)) // 1000))

    async def set_volume(self, volume):
        value = round(max(0, min(100, volume)) * self._volume_max / 100)
        await self._respond_within("volume", self.device.action("Volume", "SetVolume", Value=value))

    # --- waiting for changes ----------------------------------------------------

    def _wake(self, changed):
        def wanted(e):
            fields = e['interesting_fields']
            return not fields or any(f in changed for f in fields)

        woken = [e for e in self.wait_state_change_events if wanted(e)]
        for e in woken:
            e['event'].set()
        self.wait_state_change_events = [e for e in self.wait_state_change_events if e not in woken]

    async def wait_for_event(self, timeout=None, interesting_fields=None):
        event = asyncio.Event()
        self.wait_state_change_events.append(dict(event=event, interesting_fields=interesting_fields))
        if len(self.wait_state_change_events) > 3:
            e = self.wait_state_change_events.pop(0)
            e['event'].set()
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    # --- plex.tv ------------------------------------------------------------------

    def start_plex_tv_notify(self):
        if self._plex_tv_task is not None and not self._plex_tv_task.done():
            return
        self._plex_tv_task = asyncio.create_task(self._update_plex_tv_connection_loop())

    def stop_plex_tv_notify(self):
        if self._plex_tv_task is not None:
            self._plex_tv_task.cancel()
            self._plex_tv_task = None

    async def _update_plex_tv_connection_loop(self):
        while True:
            try:
                await self.update_plex_tv_connection()
            except Exception:
                pass
            await asyncio.sleep(60)

    async def update_plex_tv_connection(self):
        """Register this player's address with plex.tv for every linked user.

        Each Plex Home profile only lists players registered under its own
        token, so one registration per link.
        """
        if not settings.host_ip:
            return
        links = settings.get_links_for_uuid(self.device.uuid)
        self.plex_bind_token = links[0]["token"] if links else None

        async def register(token):
            try:
                await g.http.put(f"https://plex.tv/devices/{self.device.uuid}?X-Plex-Token={token}",
                                 data={"Connection[][uri]": f"http://{settings.host_ip}:{settings.http_port}"},
                                 headers=pms_header(self.device))
            except Exception as e:
                # One user's failure must not stop the others being registered.
                print(f"plex.tv registration failed for {self.device.name}: {brief_error(e)}")

        await asyncio.gather(*[register(link["token"]) for link in links])

    # --- what controllers and the server are told -------------------------------

    @property
    def plex_state(self):
        if self._loading:
            self._settle_loading()
        if self._loading:
            return self._loading
        if self._resuming():
            return "paused"
        if self.state.state == "STOPPED" and self._recent_unexpected_stop() is not None:
            # Perhaps a source switch, still to be reported.
            return "paused"
        return PLEX_STATES.get(self.state.state)

    async def get_pms_state(self):
        d = await self.get_state()
        keys = ['state', 'ratingKey', 'key', 'time', 'duration', 'playQueueItemID', 'shuffle', 'repeat',
                'containerKey']
        d = {k: v for k, v in d.items() if k in keys}
        d['X-Plex-Token'] = self.plex_lib.token
        return d

    def _reported_elapsed(self):
        if self._resuming():
            return self._resume_from * 1000
        if self.state.state == "STOPPED" and self._recent_unexpected_stop() is not None:
            return self._recent_unexpected_stop() * 1000
        return self.state.elapsed

    async def get_state(self):
        if self.queue is None:
            return {}
        shuffle = self.shuffle
        if shuffle > 0 and not await self.queue.allow_shuffle():
            shuffle = 0
        track_info = await self.queue.get_track_info()
        state = {
            'state': self.plex_state,
            'time': clamp_elapsed(self._reported_elapsed(), track_info.get('duration')),
            'volume': self.state.volume,
            'mute': self.state.muted,
            'shuffle': shuffle,
            'repeat': self.queue.repeat
        }
        state.update(track_info)
        state.update(self.plex_lib.get_info())
        return state
