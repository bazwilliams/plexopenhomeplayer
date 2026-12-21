from fastapi import FastAPI, Request, Header, Query, HTTPException, Form
from fastapi.responses import Response, RedirectResponse
import uvicorn

from openhome import get_device_by_uuid, get_device_data, SsdpDiscover, devices, OpenHomeDevice
from plex.subscribe import sub_man
from utils import plex_server_response_headers, timeline_poll_headers, g, fallback_charset, brief_error
from settings import settings
import asyncio
import json
from plex.adapters import adapter_by_device
from plex.gdm import PlexGDM
from fastapi.templating import Jinja2Templates
from plex import pin_login
from datetime import datetime, timedelta
import aiohttp
import logging


XML_HEADER = '<?xml version="1.0" encoding="UTF-8"?>\n'
XML_OK = XML_HEADER + '<Response code="200" status="OK"/>'

templates = Jinja2Templates(directory="templates")

plex_server = FastAPI()
s = plex_server


# Description URLs whose registration is still awaiting get_data().
_registering = set()


async def on_new_device(location_url):
    """Register a player. Returns False when the URL is not one, so discovery
    can stop offering it on every sweep."""
    for d in devices:
        if d.location_url == location_url:
            return True
    # The same URL can be offered again while its description is still being
    # fetched (e.g. the remembered-device probe and a discovery sweep at
    # startup). Without this, both pass the check above and the renderer is
    # registered twice.
    if location_url in _registering:
        return True
    _registering.add(location_url)
    try:
        device = OpenHomeDevice(location_url)
        try:
            await device.get_data()
        except (asyncio.TimeoutError, aiohttp.ClientError) as e:
            # A renderer that is busy or waking up, not one that is unsupported.
            # Returning True keeps discovery from remembering it as rejected, so
            # the next sweep tries again instead of leaving it out until restart.
            print(f"{location_url} not reachable yet, will retry: {e!r}")
            return True
        except Exception as e:
            # Without a reason here an unsupported renderer is indistinguishable from
            # one that was never discovered.
            print(f"ignoring {location_url}: {e}")
            return False
    finally:
        _registering.discard(location_url)
    # The same renderer can also answer at a second URL.
    if any(d.uuid == device.uuid for d in devices):
        return True
    if not settings.device_allowed(device.uuid, device.name, device.ip):
        print(f"skipping {device.name}, excluded by ONLY_DEVICES/IGNORE_DEVICES")
        return False
    print(f"found {device.name} at {device.ip} ({device.uuid})")
    settings.remember_device(device.uuid, device.name, device.location_url)
    devices.append(device)
    # The adapter first, so it is listening before the first events arrive.
    adapter = adapter_by_device(device)
    device.start()
    asyncio.create_task(adapter.restore_session(), name=f"resume {device.name}")
    adapter.start_plex_tv_notify()
    gdm = PlexGDM(device)
    gdm.run()
    return True


discover = SsdpDiscover(on_new_device)


async def register_known_devices(quiet=False):
    """Go straight to renderers that have registered here before.

    Discovery only learns about a renderer when it answers an M-SEARCH or
    announces itself, and the sweep repeats every 30 seconds, so after a restart
    the player can be missing from Plex for a while even with the amp sitting
    there awake. Trying the remembered description URLs directly closes that gap.

    Failures are ignored on purpose: a renderer that is off or has moved is
    exactly what discovery is for, and it gets picked up the usual way.
    """
    registered = {d.location_url for d in devices}
    urls = [u for u in settings.known_device_urls() if u not in registered]
    if not urls:
        return
    if not quiet:
        print(f"trying {len(urls)} remembered player(s)")

    async def probe(url):
        try:
            await on_new_device(url)
        except Exception as e:
            if not quiet:
                print(f"remembered device {url} not reachable: {e}")

    await asyncio.gather(*[probe(u) for u in urls])


async def ready_adapter(device, query_params=None):
    """The device's adapter, once it is ready to answer controllers."""
    adapter = adapter_by_device(device, query_params)
    await adapter.wait_ready()
    return adapter


def guess_host_ip(request: Request):
    if settings.host_ip is not None:
        return
    # A loopback request says nothing about how the LAN reaches us.
    if request.url.hostname in ("localhost", "::1") or request.url.hostname.startswith("127."):
        return
    settings.host_ip = request.url.hostname
    print(f"guessed host ip {settings.host_ip}")
    for device in devices:
        adapter = adapter_by_device(device)
        asyncio.create_task(adapter.update_plex_tv_connection())


async def build_response(content: str, device: OpenHomeDevice = None, target_uuid: str = None, status_code: int = 200,
                         headers=None):
    if device is None and target_uuid is None:
        raise Exception("device and target uuid cannot both be none")
    if device is None:
        device = await get_device_by_uuid(target_uuid)
    if device is None:
        if headers is None:
            headers = {
                'Accept': '*/*',
                'Connection': 'keep-alive',
                'Accept-Language': 'en'}
            if target_uuid is not None:
                headers['X-Plex-Client-Identifier'] = target_uuid
    if headers is None:
        headers = plex_server_response_headers(device)
    return Response(content=content,
                    status_code=status_code,
                    headers=headers)


class QuietAccessLog(logging.Filter):
    """Keeps the access log to commands.

    Controllers ask every player for its timeline about once a second and
    players send an event for every change, which buried everything else.
    Query strings are dropped too: Plex passes tokens in them.
    """
    ROUTINE = ("/player/timeline/poll", "/resources", "/openhome/callback/", "/favicon.ico")

    def filter(self, record):
        args = record.args
        if not isinstance(args, tuple) or len(args) < 5:
            return True
        path = str(args[2]).split("?", 1)[0]
        if path.startswith(self.ROUTINE) or (path == "/" and args[1] == "GET"):
            return False
        record.args = args[:2] + (path,) + args[3:]
        return True


@s.on_event("startup")
async def on_startup():
    # Here rather than at import: uvicorn sets up its loggers when it starts.
    logging.getLogger("uvicorn.access").addFilter(QuietAccessLog())
    g.http = aiohttp.ClientSession(fallback_charset_resolver=fallback_charset)
    asyncio.create_task(register_known_devices(), name="known devices")
    await discover.discover()
    asyncio.create_task(sub_man.start())
    await get_device_data()


@s.on_event("shutdown")
async def on_shutdown():
    sub_man.stop()
    # Players are left playing: the window in their playlist carries on, and
    # the next start picks them up again.
    await asyncio.gather(*[device.close() for device in devices])
    if g.http:
        await g.http.close()


@s.get("/")
async def link_page(request: Request):
    guess_host_ip(request)

    async def row(d):
        links = settings.get_links_for_uuid(d.uuid)
        for link in links:
            # Links made before users were recorded: look the user up once.
            if link["user"] is None:
                link["user"] = await pin_login.get_user_title(link["token"], d)
                if link["user"]:
                    settings.name_link_for_uuid(d.uuid, link["token"], link["user"])
        entry = dict(name=d.name, uuid=d.uuid, binded=bool(links),
                     users=[link["user"] or "an earlier link" for link in links],
                     error=_pin_errors.pop(d.uuid, None))
        # Only a PIN someone asked for: plex.tv rate-limits PIN creation, and a
        # PIN for every renderer on every load soon hit the limit.
        pin = pin_login.cached_pin(d.uuid)
        if pin:
            entry["pin"], entry["pin_id"] = pin
        return entry

    ds = await asyncio.gather(*[row(d) for d in list(devices)])
    return templates.TemplateResponse("bind.html", {'devices': ds, 'request': request})


# Why a PIN could not be issued, shown once on the next page load.
_pin_errors = {}


@s.post("/")
async def link_device(request: Request,
                      name: str = Form(default=None),
                      uuid: str = Form(...),
                      pin_id: str = Form(default=None),
                      action: str = Form(default="check")):
    device = await get_device_by_uuid(uuid)
    if device is None:
        raise HTTPException(404, f"device not found {uuid}")
    adapter = adapter_by_device(device)
    if action == "pin":
        try:
            await pin_login.pin_for(device)
        except Exception as e:
            # One renderer plex.tv will not issue a PIN for should not take
            # the whole page down with it.
            print(f"could not get a plex.tv pin: {brief_error(e)}")
            limited = getattr(e, "status", None) == 429
            _pin_errors[uuid] = "plex.tv is limiting requests, try again in a few minutes" \
                if limited else "plex.tv did not issue a PIN, try again"
    elif pin_id:
        try:
            token = await pin_login.check_pin(pin_id, device)
        except pin_login.PinError as e:
            print(f"could not check plex.tv pin: {brief_error(e)}")
            token = None
        if token:
            user = await pin_login.get_user_title(token, device)
            settings.add_link_for_uuid(uuid, token, user)
            pin_login.forget_pin(uuid)
            print(f"linked {device.name} to plex.tv user {user or 'unknown'}")
            await adapter.update_plex_tv_connection()
    if name and name != device.name:
        device.name = name
        settings.save_dlna_name_alias(uuid, name)
        await adapter.update_plex_tv_connection()
    # Redirect rather than render, so reloading the page cannot resubmit the
    # form and spend another plex.tv request.
    return RedirectResponse("/", status_code=303)


@s.api_route("/openhome/callback/{uuid}/{service}", methods=["NOTIFY"])
async def openhome_event(request: Request, uuid: str, service: str):
    device = await get_device_by_uuid(uuid)
    if device is not None:
        device.on_event(service, (await request.body()).decode("utf-8", errors="replace"))
    return ""


@s.get("/player/playback/playMedia")
async def play_media(request: Request,
                     commandID: int,
                     containerKey: str,
                     key: str,
                     offset: int = 0,
                     paused: bool = False,
                     type_: str = Query("music", alias="type"),
                     target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
                     client_uuid: str = Header(None, alias="x-plex-client-identifier")):
    guess_host_ip(request)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404)
    adapter = await ready_adapter(device, request.query_params)
    if type_ == "music":
        await adapter.play_media(containerKey, key=key, offset=offset, paused=paused, query_params=request.query_params)
    else:
        await adapter.stop()
    return await build_response("", device=device)


@s.get("/player/playback/refreshPlayQueue")
async def refresh_play_queue(commandID: int,
                             playQueueID: int,
                             target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
                             client_uuid: str = Header(None, alias="x-plex-client-identifier")):
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404)
    adapter = await ready_adapter(device)
    await adapter.refresh_queue(playQueueID)
    return await build_response("", device=device)


@s.get("/player/playback/play")
async def play(commandID: int,
               type_: str = Query("music", alias="type"),
               target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
               client_uuid: str = Header(None, alias="x-plex-client-identifier")):
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404)
    adapter = await ready_adapter(device)
    if type_ == "music":
        await adapter.play()
    else:
        await adapter.stop()
    return await build_response("", device=device)


@s.get("/player/playback/pause")
async def pause(commandID: int,
                type_: str = Query("music", alias="type"),
                target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
                client_uuid: str = Header(None, alias="x-plex-client-identifier")):
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404)
    adapter = await ready_adapter(device)
    if type_ == "music":
        await adapter.pause()
    return await build_response("", device=device)


@s.get("/player/playback/stop")
async def stop(request: Request,
               commandID: int,
               type_: str = Query("music", alias="type"),
               target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
               client_uuid: str = Header(None, alias="x-plex-client-identifier")):
    guess_host_ip(request)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    if type_ == "music":
        device = await get_device_by_uuid(target_uuid)
        adapter = await ready_adapter(device)
        await adapter.stop(source=client_uuid)
    return await build_response(XML_OK, target_uuid=target_uuid)


@s.get("/player/playback/skipNext")
async def next_(commandID: int,
                type_: str = Query("music", alias="type"),
                target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
                client_uuid: str = Header(None, alias="x-plex-client-identifier")):
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    if type_ == "music":
        device = await get_device_by_uuid(target_uuid)
        if device is None:
            raise HTTPException(404, f"device not found {target_uuid}")
        adapter = await ready_adapter(device)
        await adapter.next()
    return await build_response("", target_uuid=target_uuid)


@s.get("/player/playback/skipPrevious")
async def prev(commandID: int,
               type_: str = Query("music", alias="type"),
               target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
               client_uuid: str = Header(None, alias="x-plex-client-identifier")):
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    if type_ == "music":
        device = await get_device_by_uuid(target_uuid)
        if device is None:
            raise HTTPException(404, f"device not found {target_uuid}")
        adapter = await ready_adapter(device)
        await adapter.prev()
    return await build_response("", target_uuid=target_uuid)


@s.get("/player/playback/seekTo")
async def seek(commandID: int,
               offset: int,
               type_: str = Query("music", alias="type"),
               target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
               client_uuid: str = Header(None, alias="x-plex-client-identifier")):
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    if type_ == "music":
        device = await get_device_by_uuid(target_uuid)
        if device is None:
            raise HTTPException(404, f"device not found {target_uuid}")
        adapter = await ready_adapter(device)
        await adapter.seek(offset)
    return await build_response("", target_uuid=target_uuid)


@s.get("/player/playback/skipTo")
async def skip_to(commandID: int,
                  key: str,
                  type_: str = Query("music", alias="type"),
                  target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
                  client_uuid: str = Header(None, alias="x-plex-client-identifier")):
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    if type_ == "music":
        device = await get_device_by_uuid(target_uuid)
        if device is None:
            raise HTTPException(404, f"device not found {target_uuid}")
        adapter = await ready_adapter(device)
        await adapter.skip_to_track(key)
    return await build_response("", target_uuid=target_uuid)


@s.get("/player/playback/setParameters")
async def set_parameters(commandID: int,
                         type_: str = Query("music", alias="type"),
                         shuffle: int = None,
                         repeat: int = None,
                         volume: float = None,
                         target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
                         client_uuid: str = Header(None, alias="x-plex-client-identifier")):
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    if type_ == 'music':
        device = await get_device_by_uuid(target_uuid)
        if device is None:
            raise HTTPException(404, f"device not found {target_uuid}")
        adapter = await ready_adapter(device)
        if shuffle is not None:
            try:
                await adapter.set_shuffle(shuffle)
            except Exception as e:
                print(f"{device.name} could not change shuffle: {brief_error(e)}")
        if repeat is not None and adapter.queue is not None:
            adapter.queue.repeat = repeat
        adapter.save_session()
        if volume is not None:
            await adapter.set_volume(int(volume))
    return await build_response("", target_uuid=target_uuid)


@s.get("/player/timeline/poll")
async def timeline_poll(request: Request,
                        commandID: int,
                        wait: int = 0,
                        target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
                        client_uuid: str = Header(None, alias="x-plex-client-identifier")):
    guess_host_ip(request)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404, f"device not found {target_uuid}")
    adapter = await ready_adapter(device)
    if wait == 1:
        await adapter.wait_for_event(settings.plex_notify_interval * 20, interesting_fields=[
            'state', 'volume', 'current_uri', 'elapsed_jump'])
    msg = await sub_man.msg_for_device(device)
    while msg is None:
        print(f"waiting for msg {target_uuid}")
        await asyncio.sleep(settings.plex_notify_interval)
        msg = await sub_man.msg_for_device(device)
    msg = msg.format(command_id=commandID)
    asyncio.create_task(sub_man.notify_server_device(device, force=True))
    return await build_response(msg, device=device, headers=timeline_poll_headers(device))


@s.get("/player/timeline/subscribe")
async def subscribe(request: Request,
                    commandID: int,
                    port: int,
                    protocol: str = "http",
                    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
                    client_uuid: str = Header(None, alias="x-plex-client-identifier")):
    guess_host_ip(request)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404, f"device not found {target_uuid}")
    sub_man.add_subscriber(target_uuid, client_uuid, request.client.host, port, protocol=protocol, command_id=commandID)
    return await build_response(XML_OK, target_uuid=target_uuid)


@s.get("/player/timeline/unsubscribe")
async def unsubscribe(request: Request,
                      commandID: int,
                      target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
                      client_uuid: str = Header(None, alias="x-plex-client-identifier")):
    guess_host_ip(request)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    await sub_man.remove_subscriber(client_uuid, target_uuid=target_uuid)
    return await build_response(XML_OK, target_uuid=target_uuid)


@s.get("/resources")
async def resources(request: Request, target_uuid: str = Header(None, alias="x-plex-target-client-identifier")):
    guess_host_ip(request)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404, f"no device {target_uuid}")
    res = "<MediaContainer>"
    adv = settings.advertised
    res += f'<Player title="{device.name}" protocol="plex" protocolVersion="1" ' \
           f'protocolCapabilities="{adv("protocolCapabilities", "timeline,playback,playqueues")}" ' \
           f'machineIdentifier="{device.uuid}" product="{adv("product", device.model)}" ' \
           f'platform="{adv("platform", settings.platform)}" ' \
           f'platformVersion="{settings.platform_version}" ' \
           f'version="{adv("version", settings.version)}" deviceClass="{adv("deviceClass", "stb")}"/>'
    res += "</MediaContainer>"
    return await build_response(res, device=device)


@s.get("/player/signalPath")
async def signal_path(request: Request, target_uuid: str = Header(None, alias="x-plex-target-client-identifier")):
    """Experimental: a fixed signal path, to find out whether Plexamp 5 asks
    this player for one and shows it."""
    who = f"{request.headers.get('x-plex-product')} {request.headers.get('x-plex-version')}"
    print(f"signal path asked for {target_uuid} by {who}")
    device = await get_device_by_uuid(target_uuid)
    if not settings.signal_path_experimental or device is None:
        raise HTTPException(404, "no signal path")
    pcm = {"rate": 44100, "channels": 2, "bits": 16, "encoding": "int16"}
    body = {
        "version": 1, "bitPerfect": True, "grade": "lossless", "gradeCause": {"stage": 0},
        "stages": [
            {"type": "source", "label": "FLAC", "detail": "test path", "out": pcm, "grade": "lossless"},
            {"type": "output", "label": device.name, "detail": "OpenHome", "in": pcm,
             "out": {"rate": 44100, "channels": 2}, "grade": "lossless"},
        ],
    }
    return Response(json.dumps(body), media_type="application/json",
                    headers=plex_server_response_headers(device))


@s.get("/player/mirror/details")
async def mirror(target_uuid: str = Header(None, alias="x-plex-target-client-identifier")):
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404, f'device not found {target_uuid}')
    return await build_response("", target_uuid=target_uuid)


def start_plex_server(port=None):
    if port is None:
        port = settings.http_port
    return uvicorn.run("plex:plex_server", host="0.0.0.0", port=port)


if __name__ == "__main__":
    start_plex_server(settings.http_port)
