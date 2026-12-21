from pydantic import BaseSettings
from pathlib import Path
import json


class Settings(BaseSettings):
    http_port = 32488
    host_ip: str = None
    product = "Plex Openhome Player"
    aliases: str = ""
    # Only register these renderers, as `uuid,name,ip` - empty means all.
    only_devices: str = ""
    # Never register these renderers, same format. Applied after only_devices.
    ignore_devices: str = ""
    location_url: str = None
    version = "1"
    platform = "Linux"
    platform_version = "1"
    plex_notify_interval = 0.5
    # Rewrite the Plex server's https plex.direct URL to a plain http LAN URL, for
    # renderers that cannot fetch TLS. Off by default.
    force_http = False
    # Address to use instead of the plex.direct hostname when force_http is on.
    # Required when the controller reaches Plex over IPv6, since the IPv6 form of
    # a plex.direct name cannot be turned into a usable LAN address on its own.
    plex_lan_address: str = None
    config_path = "config"
    # Experimental (feature/signal-path): answer /player/signalPath, and change
    # what players advertise to controllers, to find what makes Plexamp 5 ask
    # for a signal path. ADVERTISE is `name=value;name=value` with the names
    # product, version, deviceClass, platform and protocolCapabilities.
    signal_path_experimental = False
    advertise: str = ""
    data_file_name = "data.json"

    def advertised(self, name, default):
        """What players advertise as `name`, unless ADVERTISE overrides it."""
        for part in (self.advertise or "").split(";"):
            key, _, value = part.partition("=")
            if key.strip() == name and value.strip():
                return value.strip()
        return default

    def dlna_name_alias(self, uuid: str, name: str, ip: str):
        data = self.load_data()
        alias = data.get(uuid, {}).get("alias", None)
        if alias is not None:
            return alias
        if not settings.aliases:
            return name
        aliases = settings.aliases.split(",")
        for alias in aliases:
            k, v = alias.split(":")
            if k.strip() in [uuid.strip(), name.strip(), ip.strip()]:
                return v.strip()
        return name

    def device_allowed(self, uuid: str, name: str, ip: str):
        """Whether a discovered renderer should be registered.

        Matched the same way as aliases: against the uuid, the name or the ip.
        """
        keys = {(uuid or "").strip(), (name or "").strip(), (ip or "").strip()}

        def listed(raw):
            return {k.strip() for k in raw.split(",") if k.strip()} & keys

        if self.only_devices and not listed(self.only_devices):
            return False
        if self.ignore_devices and listed(self.ignore_devices):
            return False
        return True

    def save_dlna_name_alias(self, uuid, alias):
        data = self.load_data()
        info = data.get(uuid, {})
        info["alias"] = alias
        data[uuid] = info
        self.save_data(data)

    def load_data(self):
        p = Path(self.config_path).joinpath(self.data_file_name)
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.exists():
            return {}
        try:
            with open(p) as f:
                j = json.load(f)
                return j
        except Exception:
            return {}

    def save_data(self, data):
        p = Path(self.config_path).joinpath(self.data_file_name)
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.exists():
            p.touch()
        with open(p, mode="w") as f:
            json.dump(data, f, indent=4)

    def remember_device(self, uuid, name, location_url):
        """Record a renderer that registered successfully, so a later start can
        go straight to its description URL instead of waiting on discovery.

        Discovery only learns about a renderer when it answers an M-SEARCH or
        announces itself. A renderer that is asleep, or that simply misses the
        search, is invisible until the next sweep, which is why the first play
        after a cold start often has nothing to talk to.
        """
        data = self.load_data()
        info = data.get(uuid, {})
        known = info.get("known_device", {})
        if known.get("location_url") == location_url and known.get("name") == name:
            return
        info["known_device"] = {"name": name, "location_url": location_url}
        data[uuid] = info
        self.save_data(data)

    def known_device_urls(self):
        """Description URLs of every renderer that has registered before."""
        urls = []
        for info in self.load_data().values():
            if not isinstance(info, dict):
                continue
            url = (info.get("known_device") or {}).get("location_url")
            if url and url not in urls:
                urls.append(url)
        return urls

    def get_token_for_uuid(self, uuid):
        links = self.get_links_for_uuid(uuid)
        return links[0]["token"] if links else None

    def set_token_for_uuid(self, uuid, token):
        d = self.load_data()
        info = d.get(uuid, {})
        info["token"] = token
        d[uuid] = info
        self.save_data(d)

    def get_links_for_uuid(self, uuid):
        """Every Plex user a renderer is linked to, as {"token", "user"} dicts.

        Plex Home profiles each have their own token and their own device list
        on plex.tv, so a renderer linked only to one profile is invisible to the
        others. The single "token" from before multiple links counts as one.
        """
        info = self.load_data().get(uuid, {})
        links = [dict(link) for link in info.get("links", []) if link.get("token")]
        legacy = info.get("token")
        if legacy and all(link["token"] != legacy for link in links):
            links.insert(0, {"token": legacy, "user": None})
        return links

    def add_link_for_uuid(self, uuid, token, user=None):
        """Link a renderer to another Plex user, replacing that user's old link."""
        links = [link for link in self.get_links_for_uuid(uuid)
                 if link["token"] != token and not (user and link["user"] == user)]
        links.append({"token": token, "user": user})
        self._save_links(uuid, links)

    def name_link_for_uuid(self, uuid, token, user):
        """Record which user an existing link belongs to."""
        links = self.get_links_for_uuid(uuid)
        for link in links:
            if link["token"] == token:
                link["user"] = user
        self._save_links(uuid, links)

    def _save_links(self, uuid, links):
        d = self.load_data()
        info = d.get(uuid, {})
        info["links"] = links
        # Folded into links by get_links_for_uuid, so drop it rather than
        # have a replaced token come back from it.
        info.pop("token", None)
        d[uuid] = info
        self.save_data(d)

    # Sessions: what each player is playing, so a restart can pick it up again.
    # Their own file, since they change on every track and data.json holds the
    # links, which must not be at risk from that churn.
    sessions_file_name = "sessions.json"

    def _sessions_path(self):
        return Path(self.config_path).joinpath(self.sessions_file_name)

    def load_sessions(self):
        p = self._sessions_path()
        try:
            with open(p) as f:
                return json.load(f)
        except Exception:
            return {}

    def get_session(self, uuid):
        return self.load_sessions().get(uuid)

    def save_session(self, uuid, session):
        sessions = self.load_sessions()
        if session is None:
            if uuid not in sessions:
                return
            sessions.pop(uuid)
        else:
            sessions[uuid] = session
        p = self._sessions_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        # Written aside and renamed into place, so a crash part way through
        # cannot leave a truncated file behind.
        tmp = p.with_suffix(".tmp")
        with open(tmp, mode="w") as f:
            json.dump(sessions, f, indent=4)
        tmp.replace(p)


settings = Settings()
