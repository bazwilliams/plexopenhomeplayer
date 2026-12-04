import asyncio
import tempfile
import unittest
from unittest import mock

import plex.adapters as pa  # noqa: F401
import plex.plexserver as ps
from settings import settings


class LinksTest(unittest.TestCase):
    """A renderer linked to several Plex Home profiles.

    Each profile has its own token and only lists players registered under
    it, so a renderer linked to one profile was invisible to the others.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_path = settings.config_path
        settings.config_path = self.tmp.name

    def tearDown(self):
        settings.config_path = self._old_path
        self.tmp.cleanup()

    def tokens(self, uuid="u1"):
        return [(link["token"], link["user"]) for link in settings.get_links_for_uuid(uuid)]

    def test_a_link_from_before_multiple_links_still_counts(self):
        settings.set_token_for_uuid("u1", "old")
        self.assertEqual(self.tokens(), [("old", None)])
        self.assertEqual(settings.get_token_for_uuid("u1"), "old")

    def test_a_second_profile_is_added_alongside(self):
        settings.set_token_for_uuid("u1", "old")
        settings.add_link_for_uuid("u1", "louise-tok", "Louise")
        self.assertEqual(self.tokens(), [("old", None), ("louise-tok", "Louise")])

    def test_relinking_a_profile_replaces_its_token(self):
        settings.add_link_for_uuid("u1", "a", "Louise")
        settings.add_link_for_uuid("u1", "b", "Barry")
        settings.add_link_for_uuid("u1", "c", "Louise")
        self.assertEqual(self.tokens(), [("b", "Barry"), ("c", "Louise")])

    def test_naming_a_link_keeps_the_others(self):
        settings.set_token_for_uuid("u1", "old")
        settings.add_link_for_uuid("u1", "new", "Barry")
        settings.name_link_for_uuid("u1", "old", "Barry")
        self.assertEqual(self.tokens(), [("old", "Barry"), ("new", "Barry")])

    def test_links_do_not_lose_other_device_data(self):
        settings.save_dlna_name_alias("u1", "Living Room")
        settings.add_link_for_uuid("u1", "a", "Louise")
        self.assertEqual(settings.load_data()["u1"]["alias"], "Living Room")

    def test_registers_under_every_linked_profile(self):
        settings.set_token_for_uuid("u1", "old")
        settings.add_link_for_uuid("u1", "louise-tok", "Louise")
        put = mock.Mock(side_effect=lambda *a, **k: asyncio.sleep(0))
        adapter = pa.PlexLinnAdapter.__new__(pa.PlexLinnAdapter)
        adapter.device = mock.Mock(uuid="u1", model="PlexLinn", name="Amp")
        with mock.patch.object(settings, "host_ip", "10.0.0.2"), \
                mock.patch.object(pa.g, "http", mock.Mock(put=put)):
            asyncio.run(adapter.update_plex_tv_connection())
        urls = sorted(call.args[0] for call in put.call_args_list)
        self.assertEqual(urls, ["https://plex.tv/devices/u1?X-Plex-Token=louise-tok",
                                "https://plex.tv/devices/u1?X-Plex-Token=old"])

    def test_one_failing_registration_does_not_stop_the_others(self):
        settings.add_link_for_uuid("u1", "bad", "Barry")
        settings.add_link_for_uuid("u1", "good", "Louise")
        done = []

        async def put(url, **kwargs):
            if "bad" in url:
                raise OSError("plex.tv unreachable")
            done.append(url)

        adapter = pa.PlexLinnAdapter.__new__(pa.PlexLinnAdapter)
        adapter.device = mock.Mock(uuid="u1", model="PlexLinn", name="Amp")
        with mock.patch.object(settings, "host_ip", "10.0.0.2"), \
                mock.patch.object(pa.g, "http", mock.Mock(put=put)):
            asyncio.run(adapter.update_plex_tv_connection())
        self.assertEqual(done, ["https://plex.tv/devices/u1?X-Plex-Token=good"])

    def _page(self, device):
        captured = {}

        def render(template, context):
            captured.update(context)
            return "page"

        with mock.patch.object(ps, "devices", [device]), \
                mock.patch.object(ps, "guess_host_ip"), \
                mock.patch.object(ps.templates, "TemplateResponse", side_effect=render):
            asyncio.run(ps.link_page(mock.Mock()))
        return captured["devices"][0]

    def _press(self, device, **form):
        with mock.patch.object(ps, "get_device_by_uuid", mock.AsyncMock(return_value=device)), \
                mock.patch.object(ps, "adapter_by_device",
                                  return_value=mock.Mock(update_plex_tv_connection=mock.AsyncMock())):
            return asyncio.run(ps.link_device(mock.Mock(), name=device.name, uuid=device.uuid, **form))

    def _device(self):
        device = mock.Mock(uuid="u1")
        device.name = "Amp"
        ps.pin_login.forget_pin("u1")
        return device

    def test_loading_the_page_asks_plex_tv_for_nothing(self):
        """Observed live 2026-11-29: a PIN for every renderer on every load
        hit plex.tv's rate limit within a few reloads."""
        settings.add_link_for_uuid("u1", "tok", "Barry")
        device = self._device()
        get_pin = mock.AsyncMock(return_value=("ABCD", "42"))
        with mock.patch.object(ps.pin_login, "get_pin", get_pin):
            row = self._page(device)
        get_pin.assert_not_called()
        self.assertEqual((row.get("pin"), row["users"]), (None, ["Barry"]))

    def test_a_pin_is_issued_on_request_and_reused(self):
        device = self._device()
        get_pin = mock.AsyncMock(return_value=("ABCD", "42"))
        with mock.patch.object(ps.pin_login, "get_pin", get_pin):
            response = self._press(device, action="pin")
            self._press(device, action="pin")
            row = self._page(device)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(get_pin.await_count, 1)
        self.assertEqual((row["pin"], row["pin_id"]), ("ABCD", "42"))

    def test_a_rate_limited_pin_request_says_so(self):
        device = self._device()
        limited = ps.pin_login.PinError("plex.tv 429", 429)
        with mock.patch.object(ps.pin_login, "get_pin", mock.AsyncMock(side_effect=limited)):
            self._press(device, action="pin")
            row = self._page(device)
        self.assertIn("limiting", row["error"])
        self.assertIsNone(self._page(device)["error"])

    def test_a_used_pin_is_dropped_once_linked(self):
        device = self._device()
        with mock.patch.object(ps.pin_login, "get_pin", mock.AsyncMock(return_value=("ABCD", "42"))), \
                mock.patch.object(ps.pin_login, "check_pin", mock.AsyncMock(return_value="louise-tok")), \
                mock.patch.object(ps.pin_login, "get_user_title", mock.AsyncMock(return_value="Louise")):
            self._press(device, action="pin")
            self._press(device, action="check", pin_id="42")
            row = self._page(device)
        self.assertEqual((row.get("pin"), row["users"]), (None, ["Louise"]))


if __name__ == "__main__":
    unittest.main()
