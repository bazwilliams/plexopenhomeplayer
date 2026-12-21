import asyncio
import json
import unittest
import xml.etree.ElementTree as ET

from dotmap import DotMap

import plex.signal_path as sp
from plex.subscribe import TIMELINE_PLAYING
from tests.test_openhome import FakeQueue, adapter, event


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


if __name__ == "__main__":
    unittest.main()
