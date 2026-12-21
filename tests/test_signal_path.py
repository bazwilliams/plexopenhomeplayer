import asyncio
import json
import unittest
from unittest import mock

from fastapi import HTTPException

import plex.plexserver as ps
from plex.gdm import PlexGDM
from settings import settings
from utils import pms_header


class FakeDevice:
    uuid = "4c494e4e-0000-0000-0000-00000000013f"
    name = "Linn Den Desk"
    model = "Plex Openhome Player"


class FakeRequest:
    def __init__(self):
        self.headers = {"x-plex-product": "Plexamp", "x-plex-version": "5.0.0"}
        self.client = mock.Mock(host="192.168.1.194")


class AdvertisedTest(unittest.TestCase):
    def tearDown(self):
        settings.advertise = ""

    def test_defaults_when_not_set(self):
        settings.advertise = ""
        self.assertEqual(settings.advertised("product", "Plex Openhome Player"), "Plex Openhome Player")

    def test_overrides_named_values_only(self):
        settings.advertise = "product=Plexamp; version=5.0.0 ;deviceClass="
        self.assertEqual(settings.advertised("product", "x"), "Plexamp")
        self.assertEqual(settings.advertised("version", "1"), "5.0.0")
        self.assertEqual(settings.advertised("deviceClass", "stb"), "stb")
        self.assertEqual(settings.advertised("platform", "Linux"), "Linux")

    def test_everywhere_a_player_describes_itself(self):
        settings.advertise = "product=Plexamp;version=5.0.0;deviceClass=pc;protocolCapabilities=timeline,playback"
        device = FakeDevice()
        self.assertEqual(pms_header(device)["X-Plex-Product"], "Plexamp")
        gdm = PlexGDM.__new__(PlexGDM)
        gdm.device, gdm.server_port = device, 32489
        data = gdm.client_data
        for line in ("Product: Plexamp", "Version: 5.0.0", "Device-Class: pc",
                     "Protocol-Capabilities: timeline,playback"):
            self.assertIn(line, data)
        with mock.patch.object(ps, "get_device_by_uuid", mock.AsyncMock(return_value=device)), \
                mock.patch.object(ps, "guess_host_ip"):
            res = asyncio.run(ps.resources(FakeRequest(), target_uuid=device.uuid))
        body = res.body.decode()
        for attr in ('product="Plexamp"', 'version="5.0.0"', 'deviceClass="pc"',
                     'protocolCapabilities="timeline,playback"'):
            self.assertIn(attr, body)


class SignalPathEndpointTest(unittest.TestCase):
    def tearDown(self):
        settings.signal_path_experimental = False

    def call(self):
        with mock.patch.object(ps, "get_device_by_uuid", mock.AsyncMock(return_value=FakeDevice())):
            return asyncio.run(ps.signal_path(FakeRequest(), target_uuid=FakeDevice.uuid))

    def test_not_served_unless_switched_on(self):
        settings.signal_path_experimental = False
        with self.assertRaises(HTTPException) as e:
            self.call()
        self.assertEqual(e.exception.status_code, 404)

    def test_serves_a_path_in_plexamps_format(self):
        settings.signal_path_experimental = True
        body = json.loads(self.call().body)
        self.assertEqual(body["version"], 1)
        self.assertEqual(body["grade"], "lossless")
        self.assertEqual([s["type"] for s in body["stages"]], ["source", "output"])
        self.assertEqual(body["stages"][-1]["label"], "Linn Den Desk")
        self.assertNotIn("bits", body["stages"][-1]["out"])



class TimelineAttributeTest(unittest.TestCase):
    def tearDown(self):
        settings.signal_path_experimental = False

    def test_absent_when_switched_off(self):
        from plex.signal_path import timeline_attribute
        settings.signal_path_experimental = False
        self.assertEqual(timeline_attribute(FakeDevice()), "")

    def test_round_trips_through_the_timeline_xml(self):
        import xml.etree.ElementTree as ET
        from plex.signal_path import timeline_attribute, fixed_signal_path
        from plex.subscribe import TIMELINE_PLAYING
        settings.signal_path_experimental = True
        xml = TIMELINE_PLAYING.format(parameters='state="playing" time="0"',
                                      signal_path=timeline_attribute(FakeDevice()),
                                      command_id="{command_id}")
        # As the subscription code does, for each controller.
        xml = xml.format(command_id="7")
        music = ET.fromstring(xml.strip()).find("Timeline[@type='music']")
        self.assertEqual(json.loads(music.get("signalPath")), fixed_signal_path(FakeDevice()))


if __name__ == "__main__":
    unittest.main()
