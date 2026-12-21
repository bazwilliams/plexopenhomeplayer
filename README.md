# Plex Openhome Player

**The glue between Plexamp and your Linn.** Pick your streamer in Plexamp, hit
play, and the music plays straight from the Linn's own playlist: gapless,
instantly responsive, with artwork in the Linn app, and carrying on even when
your phone goes to sleep.

It works with any [OpenHome](http://www.openhome.org/) player, Linn or
otherwise, and any Plex app that can cast to a player.

Each player shows up in Plexamp's player list as a Plex player. Start an album or
playlist and the player plays it itself, gaplessly, while its own app (Linn App,
Kazoo and the like) shows the tracks and artwork and can skip around in them.

## How it works

Plexamp doesn't send a player the music, only a reference to a play queue on your
Plex server. Plex Openhome Player keeps a **window** of that queue in the player's
OpenHome playlist: the three tracks before the current one, the current one, and
the six after it. As the player moves to the next track, the Plex queue follows it
and the window moves along: played tracks are dropped and upcoming ones added.
Track links are created just before they go in, so their Plex tokens are always
fresh, and there is no limit on the queue's length.

The Plex queue stays the source of truth. Reorder, shuffle or add to it in Plexamp
and the window follows. Changes made in the player's own app are undone at the
next window update.

Everything a player reports arrives as OpenHome events (playlist, time, track
info and volume, and a Linn's filter settings), so players are never polled.

If the app restarts, each player carries on playing, and its queue is picked up
again from `sessions.json` in the config folder.

## Signal path

Plexamp 5 shows each player's signal path: the quality badge on the now playing
screen, and the stages behind it when you tap it. Plex Openhome Player fills it in
for every player, and it updates as you listen:

- **Source:** the file Plex has for the track (codec, bitrate, sample rate, bit
  depth and channels). Players are always given the original file, never a
  transcode.
- **Custom filters** and **Space Optimisation**, on Linn players that have them:
  the bass and treble shelves and roll-on set in the Linn app, and the room and
  algorithm version of the Space Optimisation. Switch either on or off and the
  path changes within a second or two.
- **The player:** what it says it is decoding, with its sample rate and bit depth.

Lossless sources the player decodes as they are show as Lossless, or as Enhanced
with Custom filters or Space Optimisation. If a player reports decoding something
other than the file (another sample rate or bit depth) the path drops to High
Quality and points at the player. Lossy files show as High Quality from 192 kbps,
and as Low Quality below that.

What a player does after decoding is not visible to it, so the path is never
shown as bit-perfect, and a Linn's volume is not included. The name and date the
Linn app shows for a Space Optimisation are kept in the Linn account, not on the
player, so the room and algorithm version are shown instead.

Older Plex apps ignore the signal path. Set `SIGNAL_PATH=false` to leave it out.

## Running it

Docker is the easiest way. It must use **host networking**, because finding
players (SSDP) and being found by Plex apps (Plex GDM) both rely on UDP
broadcasts on the local network.

```yaml
services:
  plexopenhomeplayer:
    container_name: plexopenhomeplayer
    image: ghcr.io/bazwilliams/plexopenhomeplayer:main
    restart: unless-stopped
    network_mode: host
    environment:
      - HOST_IP=192.168.1.10   # this machine's address on your LAN
    volumes:
      - ./plexopenhomeplayer:/config
```

The image is built for `amd64` and `arm64`. `:main` follows the latest code and
`:latest` the latest release; to stay on one release, use its version instead,
such as `ghcr.io/bazwilliams/plexopenhomeplayer:1.0.0` (or `:1` for any 1.x).

To build it yourself instead, clone this repository and use `build: .` in place of
`image:`, or run it directly with Python 3.12:

```
pip install -r requirements.txt
python3 main.py
```

### On a NAS (Synology, QNAP, Unraid)

It runs happily on a NAS, including alongside Plex Media Server on the same box.

On **Synology** (DSM 7.2 or later, on a model that runs Container Manager):

1. Create a folder for its settings, such as `/volume1/docker/plexopenhomeplayer`.
2. In **Container Manager → Project → Create**, choose that folder, select
   **Create docker-compose.yml** and paste the compose example above, with
   `HOST_IP` set to the NAS's LAN address and the volume as
   `- /volume1/docker/plexopenhomeplayer:/config`.
3. Build the project, then open `http://HOST_IP:32488/` to link the players.

On **QNAP** (Container Station) and **Unraid**, use the same compose settings,
again with host networking.

Things to check on any NAS:

- **Host networking is required.** Bridge networking hides the UDP broadcasts used
  to find players and to be found by Plex apps.
- **Set `HOST_IP`.** A NAS often has several network ports, bonded links or a VPN,
  and the players must be given the address on their own network.
- **Firewall.** If the NAS firewall is on, allow TCP on `HTTP_PORT` (32488 by
  default), which Plex apps use for control and players use to report what they're
  playing, UDP 32412, which Plex apps use to find the players, and UDP 1900, where
  players announce themselves (so a player that lost power is noticed at once).
- **Next to Plex Media Server.** Both use UDP port 32412 for discovery and share it
  without trouble, so no port changes are needed.

## Linking players to Plex

Plexamp only lists players registered to your plex.tv account, so each player has
to be linked once:

1. Open `http://HOST_IP:HTTP_PORT/` (port 32488 by default).
2. Press **Get PIN** on a player's row.
3. Enter the PIN at [plex.tv/link](https://plex.tv/link), signed in as the profile
   that should see the player.
4. Press **Check Linked** on the same row.

**Plex Home:** each Home profile has its own list of players, so link each player
once from every profile that should see it. Switch profile on plex.tv before
entering the PIN. The page shows which profiles each player is linked to.

plex.tv allows 25 new PINs every five minutes, so PINs are only created when you
ask for one, and each is kept until it is used or expires.

**If a linked player doesn't show up in Plexamp:** plex.tv occasionally lists a
linked player under a profile's devices but not among the players Plexamp reads.
Removing the player from that profile's **Settings → Authorized Devices** on
plex.tv and linking it again has fixed it every time.

## Configuration

Settings are environment variables. Usually only `HOST_IP` is needed.

| Variable | Description | Default |
| :-- | :-- | :-- |
| `HTTP_PORT` | Port for the web page and for Plex apps to reach the players | `32488` |
| `HOST_IP` | This machine's LAN address. Plex apps and players use `http://HOST_IP:HTTP_PORT` to reach it | guessed from the first request |
| `ONLY_DEVICES` | Only use these players, as a comma-separated list of uuids, names or IP addresses | all |
| `IGNORE_DEVICES` | Never use these players, same format | none |
| `ALIASES` | Names to show instead of the players' own, as `uuid:name,ip:name,original name:name` | none |
| `LOCATION_URL` | A single player's description URL, to use instead of discovery | none |
| `FORCE_HTTP` | Give players plain `http://` links to the Plex server instead of `https://….plex.direct`, for players that can't fetch https. The token is then sent unencrypted on your LAN | `false` |
| `PLEX_LAN_ADDRESS` | The Plex server's IPv4 LAN address, to use instead of looking it up (see below). Also used with `FORCE_HTTP` | looked up on plex.tv |
| `CONFIG_PATH` | Where links (`data.json`) and sessions (`sessions.json`) are stored | `/config` in Docker |
| `SIGNAL_PATH` | Report each player's [signal path](#signal-path) to Plexamp | `true` |

**IPv6:** a controller on IPv6 (Plexamp on a phone, for example) names the Plex
server by its IPv6 address, which many OpenHome players, Linn included, can't
fetch from. Players are then given the server's IPv4 address instead, still over
https. That address is looked up on plex.tv using a linked profile, choosing the
server's local address on the player's own network, and is checked again
hourly, so it follows the server if its address changes. Set `PLEX_LAN_ADDRESS`
only if the lookup can't find it.

Players are found by searching for the OpenHome Playlist service, so other UPnP
devices on the network are ignored. A player's uuid is shown in the log when it
is found.

## Players

Developed and tested with Linn streamers. Other players with the OpenHome
Product, Playlist, Time, Info and Volume services should work. Linn's Exakt2
service, where a player has it, adds Custom filters and Space Optimisation to the
signal path.

Two things about Linn players shaped the design:

- They can only handle a few connections at once. Another program polling the
  same player (such as a UPnP AV controller) can stop commands getting through,
  so run only one controller app against each player.
- They stop serving a kept-open connection without closing it, so every request
  uses a fresh connection.

## Credits

Built on [plexdlnaplayer](https://github.com/songchenwen/plexdlnaplayer) by
songchenwen, which provides the Plex player side: being discovered by Plex apps,
timelines, play queues and plex.tv linking. This project replaces its DLNA
renderer side with OpenHome.

Licensed under the GNU General Public License v3, as is plexdlnaplayer.
