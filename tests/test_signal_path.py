import asyncio
import json
import unittest
import xml.etree.ElementTree as ET

from dotmap import DotMap

import plex.signal_path as sp
from plex.subscribe import TIMELINE_PLAYING
from unittest import mock

import openhome.device as od
from tests.test_openhome import FakeQueue, FakeResponse, DESCRIPTION, adapter, event, service


def flac_track(i=1, rate=44100, bits=16, codec="flac", kbps=792):
    stream = {"streamType": 2, "codec": codec, "channels": 2, "bitrate": kbps}
    if rate:
        stream["samplingRate"] = rate
    if bits:
        stream["bitDepth"] = bits
    # As the app gets it: a DotMap made from Plex's JSON.
    return DotMap({"playQueueItemID": 1000 + i, "key": f"/library/metadata/{i}", "ratingKey": str(i),
                   "title": f"T{i}", "duration": 200000,
                   "Media": [{"audioCodec": codec, "bitrate": kbps, "audioChannels": 2,
                              "Part": [{"key": f"/library/parts/{i}/file.{codec}", "Stream": [stream]}]}]})


def info(codec="FLAC", rate=44100, bits=16, lossless=1):
    return {"CodecName": codec, "SampleRate": str(rate), "BitDepth": str(bits), "Lossless": str(lossless)}


class SourceFormatTest(unittest.TestCase):
    def test_reads_the_stream_details(self):
        f = sp.source_format(flac_track(rate=96000, bits=24, kbps=2900))
        self.assertEqual((f.codec, f.rate, f.bits, f.channels, f.kbps, f.lossless),
                         ("flac", 96000, 24, 2, 2900, True))

    def test_lossy_without_bit_depth(self):
        f = sp.source_format(flac_track(codec="mp3", bits=None, kbps=320))
        self.assertEqual((f.codec, f.bits, f.lossless), ("mp3", None, False))

    def test_no_media(self):
        self.assertIsNone(sp.source_format(DotMap(Media=[])))


class BuildTest(unittest.TestCase):
    def build(self, track, details=None):
        return sp.build(sp.source_format(track), sp.decoded_format(details), "Linn HiFi")

    def test_lossless_and_decoded_as_is(self):
        path = self.build(flac_track(), info())
        self.assertEqual(path["grade"], "lossless")
        self.assertFalse(path["bitPerfect"])
        self.assertNotIn("gradeCause", path)
        source, output = path["stages"]
        self.assertEqual(source["label"], "FLAC")
        self.assertEqual(source["detail"], "792 kbps")
        self.assertEqual(source["out"], {"rate": 44100, "channels": 2, "bits": 16, "encoding": "int16"})
        self.assertEqual(output["label"], "Linn HiFi")
        self.assertEqual(output["detail"], "OpenHome, decoding FLAC")
        self.assertEqual(output["in"], source["out"])
        self.assertEqual(output["out"], {"rate": 44100, "channels": 2, "bits": 16, "encoding": "int16"})

    def test_hi_res(self):
        path = self.build(flac_track(rate=192000, bits=24), info(rate=192000, bits=24))
        self.assertEqual(path["grade"], "lossless")
        self.assertEqual(path["stages"][1]["in"]["encoding"], "int24")

    def test_player_decoding_something_else_is_marked_down(self):
        path = self.build(flac_track(rate=96000, bits=24), info(rate=48000, bits=24))
        self.assertEqual(path["grade"], "highQuality")
        self.assertEqual(path["gradeCause"], {"stage": 1})
        self.assertEqual(path["stages"][1]["in"]["rate"], 48000)

    def test_not_yet_reported(self):
        path = self.build(flac_track())
        self.assertEqual(path["grade"], "lossless")
        self.assertEqual(path["stages"][1]["detail"], "OpenHome")
        self.assertEqual(path["stages"][1]["in"]["rate"], 44100)

    def test_lossy_sources(self):
        high = self.build(flac_track(codec="mp3", bits=None, kbps=320), info("MP3", bits=24, lossless=0))
        self.assertEqual(high["grade"], "highQuality")
        self.assertEqual(high["gradeCause"], {"stage": 0})
        self.assertEqual(high["stages"][0]["label"], "MP3")
        self.assertNotIn("bits", high["stages"][0]["out"])
        # A lossy decode at a different bit depth is not a mismatch.
        self.assertEqual(high["stages"][1]["grade"], "highQuality")
        low = self.build(flac_track(codec="aac", bits=None, kbps=128))
        self.assertEqual(low["grade"], "lowQuality")

    def test_no_source(self):
        self.assertIsNone(sp.build(None, None, "Linn HiFi"))


class TimelineAttributeTest(unittest.TestCase):
    def test_absent_without_a_path(self):
        self.assertEqual(sp.timeline_attribute(None), "")

    def test_round_trips_through_the_timeline_xml(self):
        path = sp.build(sp.source_format(flac_track()), None, 'Linn "Den" & <Desk>')
        xml = TIMELINE_PLAYING.format(parameters='state="playing" time="0"',
                                      signal_path=sp.timeline_attribute(path), command_id="{command_id}")
        # As the subscription code does, for each controller.
        xml = xml.format(command_id="7")
        music = ET.fromstring(xml.strip()).find("Timeline[@type='music']")
        self.assertEqual(json.loads(music.get("signalPath")), path)


class AdapterTest(unittest.TestCase):
    def setUp(self):
        self.queue = FakeQueue()
        self.queue.tracks = [flac_track(i) for i in range(5)]
        self.a, _ = adapter(self.queue)

    def path(self):
        return asyncio.run(self.a.signal_path())

    def uri(self, i):
        return f"http://pms/library/parts/{i}/file.flac?X-Plex-Token=tok"

    def test_uses_details_for_the_current_track(self):
        event(self.a, "Info", Uri=self.uri(0), **info(rate=48000))
        self.assertEqual(self.path()["stages"][1]["in"]["rate"], 48000)

    def test_ignores_details_for_another_track(self):
        event(self.a, "Info", Uri=self.uri(3), **info(rate=48000))
        output = self.path()["stages"][1]
        self.assertEqual(output["detail"], "OpenHome")
        self.assertEqual(output["in"]["rate"], 44100)

    def test_a_new_track_drops_the_previous_details(self):
        event(self.a, "Info", Uri=self.uri(0), **info(rate=48000))
        event(self.a, "Info", Uri=self.uri(0) + "&next")
        self.assertEqual(self.a._decoding, {"Uri": self.uri(0) + "&next"})
        event(self.a, "Info", SampleRate=44100)
        self.assertEqual(self.a._decoding["SampleRate"], "44100")

    def test_details_wake_controllers(self):
        async def run():
            waiting = asyncio.create_task(self.a.wait_for_event(1, interesting_fields=["signal_path"]))
            await asyncio.sleep(0)
            event(self.a, "Info", Uri=self.uri(0), **info())
            await asyncio.wait_for(waiting, 0.5)
        asyncio.run(run())

    def test_no_queue(self):
        self.a.queue = None
        self.assertIsNone(self.path())


def exakt_settings(enabled=True, room_filters=2, sos=2, modes=None, boundary=(-4.06, -3.291), custom="",
                   algorithm=""):
    modes = modes if modes is not None else [(58.349, -3.407), (70.313, -5.027)][:room_filters]
    bells = "".join(f"<FilterBell><FrequencyHz>{f}</FrequencyHz><Q>12</Q><GainDb>{g}</GainDb></FilterBell>"
                    for f, g in modes)
    bounds = "".join(f"<SpeakerOpt><BoundaryOptimisation version=\"1\"><Filter><FrequencyHz>123</FrequencyHz>"
                     f"<Q>1.5</Q><GainDb>{g}</GainDb></Filter></BoundaryOptimisation></SpeakerOpt>" for g in boundary)
    # Unused filter slots (type 0) pad each channel, as on a Linn.
    sos_xml = "".join("<sos><type>6</type><f1>120</f1></sos>" for _ in range(sos)) \
        + "<sos><type>0</type><f1>1</f1></sos>" * 3
    return (f"<Settings><DeviceSettings><id>linn.co.uk/internal</id><info><eq>"
            f"<design><channel><index>1</index>{sos_xml}</channel></design>"
            f"<Optimisation version=\"7\"{f' algorithm=\"{algorithm}\"' if algorithm else ''}><RoomModeOptimisations><RoomModeOpt><Channel>FrontLeft</Channel>"
            f"<AdjustedFilters>{bells}</AdjustedFilters></RoomModeOpt></RoomModeOptimisations>"
            f"<SpeakerOptimisations>{bounds}</SpeakerOptimisations><CustomFilters /></Optimisation>"
            f"<Configuration version=\"2\"><Enabled>{'true' if enabled else 'false'}</Enabled>"
            f"<CustomFilters><Version>1</Version>{custom}</CustomFilters></Configuration>"
            f"</eq></info></DeviceSettings></Settings>")


# The HiFi's, as set on 2026-12-21.
HIFI_CUSTOM = ("<BassShelf><F>80</F><K>1</K></BassShelf><TrebleShelf><F>10000</F><K>0.5</K></TrebleShelf>"
               "<SecondOrderRollOn><Channel>FL:FR</Channel><F>30</F></SecondOrderRollOn>")


def labels(stages):
    return {s["label"]: s["detail"] for s in stages}


class LinnStagesTest(unittest.TestCase):
    def test_space_optimisation(self):
        stages = sp.linn_stages(exakt_settings())
        self.assertEqual(stages, [{"type": "processing", "label": "Space Optimisation",
                                   "detail": "Modes 58, 70 Hz; boundary −4.1 dB",
                                   "grade": "enhanced"}])

    def test_named_by_room_and_version(self):
        stages = sp.linn_stages(exakt_settings(algorithm="3.0.1"), room="Snug")
        self.assertEqual(labels(stages)["Space Optimisation"], "Snug room, v3.0.1")
        stages = sp.linn_stages(exakt_settings(algorithm="3.0.1"), room="Living Room")
        self.assertEqual(labels(stages)["Space Optimisation"], "Living Room, v3.0.1")
        self.assertEqual(labels(sp.linn_stages(exakt_settings(algorithm="3.0.1")))["Space Optimisation"], "v3.0.1")
        self.assertEqual(labels(sp.linn_stages(exakt_settings(), room="Snug"))["Space Optimisation"], "Snug room")

    def test_both_channels_count_once(self):
        stages = sp.linn_stages(exakt_settings(modes=[(70.313, -5.027), (58.349, -3.407),
                                                      (70.556, -5.057), (58.349, -3.407)], boundary=()))
        self.assertEqual(labels(stages)["Space Optimisation"], "Modes 58, 70 Hz")

    def test_many_modes_are_summarised(self):
        stages = sp.linn_stages(exakt_settings(modes=[(42, -2), (58, -3.4), (70, -5), (95, -6.2)], boundary=()))
        self.assertEqual(labels(stages)["Space Optimisation"], "4 modes 42–95 Hz")

    def test_boundary_only(self):
        self.assertEqual(labels(sp.linn_stages(exakt_settings(room_filters=0)))["Space Optimisation"],
                         "Boundary −4.1 dB")

    def test_off(self):
        self.assertEqual(sp.linn_stages(exakt_settings(enabled=False)), [])

    def test_on_but_changing_nothing(self):
        self.assertEqual(sp.linn_stages(exakt_settings(room_filters=0, boundary=())), [])

    def test_custom_filters(self):
        stages = sp.linn_stages(exakt_settings(custom=HIFI_CUSTOM))
        self.assertEqual([s["label"] for s in stages], ["Custom filters", "Space Optimisation"])
        self.assertEqual(stages[0]["detail"],
                         "Bass +1 dB, treble +0.5 dB, roll-on 30 Hz")
        self.assertEqual(stages[0]["grade"], "enhanced")

    def test_custom_filters_on_one_speaker(self):
        stages = sp.linn_stages(exakt_settings(
            enabled=False, custom="<BassShelf><Channel>FL</Channel><F>80</F><K>-2</K></BassShelf>"))
        self.assertEqual(labels(stages), {"Custom filters": "Bass −2 dB (L)"})

    def test_shelves_at_zero_are_not_filters(self):
        stages = sp.linn_stages(exakt_settings(
            enabled=False, custom="<BassShelf><F>100</F><K>0</K></BassShelf><TrebleShelf><F>10000</F><K>0</K></TrebleShelf>"))
        self.assertEqual(stages, [])

    def test_details_fit_on_the_phone(self):
        for stage in sp.linn_stages(exakt_settings(custom=HIFI_CUSTOM,
                                                   modes=[(42, -2), (58, -3.4), (70, -5), (95, -6.2)])):
            self.assertLessEqual(len(stage["detail"]), 42, stage["detail"])

    def test_unreadable(self):
        self.assertEqual(sp.linn_stages(None), [])
        self.assertEqual(sp.linn_stages("<Settings>"), [])
        self.assertEqual(sp.linn_stages("<Settings/>"), [])

    def test_in_the_path(self):
        stages = sp.linn_stages(exakt_settings(custom=HIFI_CUSTOM))
        path = sp.build(sp.source_format(flac_track()), sp.decoded_format(info()), "Linn HiFi", stages)
        self.assertEqual([s["type"] for s in path["stages"]], ["source", "processing", "processing", "output"])
        self.assertEqual(path["grade"], "enhanced")
        self.assertEqual(path["gradeCause"], {"stage": 1})
        self.assertEqual(path["stages"][1]["in"], path["stages"][3]["in"])
        # The stages passed in are not changed.
        self.assertNotIn("in", stages[0])

    def test_a_mismatch_still_counts_for_more(self):
        path = sp.build(sp.source_format(flac_track(rate=96000, bits=24)), sp.decoded_format(info(rate=48000)),
                        "Linn HiFi", sp.linn_stages(exakt_settings()))
        self.assertEqual(path["grade"], "highQuality")
        self.assertEqual(path["gradeCause"], {"stage": 2})


class ExaktAdapterTest(unittest.TestCase):
    def setUp(self):
        self.queue = FakeQueue()
        self.queue.tracks = [flac_track(i) for i in range(3)]
        self.a, self.player = adapter(self.queue)
        self.settings = exakt_settings()
        self.reads = 0
        base = self.player.action

        async def action(service, name, **args):
            if service == "Exakt2" and name == "GetDeviceSettings":
                self.reads += 1
                if isinstance(self.settings, Exception):
                    raise self.settings
                return {"Settings": self.settings}
            return await base(service, name, **args)
        self.player.action = action

    def run_events(self, *seqs):
        async def run():
            for seq in seqs:
                event(self.a, "Exakt2", SettingsChangedSeq=seq)
                await asyncio.sleep(0.01)
            return await self.a.signal_path()
        return asyncio.run(run())

    def test_read_when_the_player_reports_its_settings(self):
        path = self.run_events(1)
        self.assertEqual([s["label"] for s in path["stages"]], ["FLAC", "Space Optimisation", "Amp"])
        self.assertEqual(path["grade"], "enhanced")

    def test_named_by_the_room_the_player_reports(self):
        self.settings = exakt_settings(algorithm="3.0.1")
        event(self.a, "Product", ProductRoom="Snug")
        path = self.run_events(1)
        self.assertEqual(path["stages"][1]["detail"], "Snug room, v3.0.1")
        event(self.a, "Product", ProductRoom="Den")
        self.assertEqual(asyncio.run(self.a.signal_path())["stages"][1]["detail"], "Den room, v3.0.1")

    def test_read_again_only_when_they_change(self):
        self.run_events(1, 1, 1)
        self.assertEqual(self.reads, 1)
        self.settings = exakt_settings(enabled=False)
        path = self.run_events(2)
        self.assertEqual(self.reads, 2)
        self.assertEqual(len(path["stages"]), 2)

    def test_a_player_without_exakt2_has_no_step(self):
        path = asyncio.run(self.a.signal_path())
        self.assertEqual(self.reads, 0)
        self.assertEqual([s["type"] for s in path["stages"]], ["source", "output"])

    def test_a_failed_read_leaves_the_step_out(self):
        self.settings = RuntimeError("player busy")
        path = self.run_events(1)
        self.assertEqual(len(path["stages"]), 2)


def linn_service(name):
    return (f"<service><serviceType>urn:linn-co-uk:service:{name}:4</serviceType>"
            f"<controlURL>/dev/{name}/control</controlURL><eventSubURL>/dev/{name}/event</eventSubURL></service>")


class ExaktServiceTest(unittest.TestCase):
    def device(self, extra=""):
        d = od.OpenHomeDevice("http://10.0.0.5:55178/x/device.xml")
        services = "".join(service(s) for s in ("Product", "Playlist", "Time", "Info", "Volume")) + extra
        http = mock.Mock(get=lambda *a, **k: FakeResponse(DESCRIPTION.format(services=services)))
        with mock.patch.object(od, "session", lambda: http):
            asyncio.run(d.get_data())
        return d

    def test_followed_where_the_player_has_it(self):
        d = self.device(linn_service("Exakt2") + linn_service("Configuration"))
        self.assertIn("Exakt2", d.services)
        self.assertNotIn("Configuration", d.services)
        self.assertEqual(d.evented_services, od.EVENTED_SERVICES + ("Exakt2",))

    def test_not_otherwise(self):
        d = self.device()
        self.assertEqual(d.evented_services, od.EVENTED_SERVICES)


if __name__ == "__main__":
    unittest.main()
