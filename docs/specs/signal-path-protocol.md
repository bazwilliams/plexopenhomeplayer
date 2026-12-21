# Signal path: what Plexamp 5 expects

Status: Payload confirmed on the wire from Plexamp 5.0.0 on iOS. How Plexamp chooses which remote players to ask is still open.

Source: the strings in Plexamp 5.0.0 beta 10 for Android (`assets/index.android.bundle`,
Hermes bytecode version 98), read without running the app. Plexamp 4.13.2 (desktop,
headless) has no signal path support at all; its quality label is worked out by the
controller from the track's own Plex metadata.

## Names found

| Name | What it suggests |
| --- | --- |
| `/player/signalPath` | A player endpoint, listed with the other Companion paths (`/player/playback/…`, `/player/timeline/poll`). Most likely the controller asks a remote player for its signal path here. |
| `remoteSignalPath`, `refreshSignalPath`, `getSignalPath`, `followSignalPath` | The controller fetches and refreshes a remote player's signal path. |
| `timelineSignalPath` | Signal path data may also travel with timelines. |
| `event: signalPath` with `data: ` | Server-Sent Events. A player can push signal path updates as an event stream. |
| `parseSignalPaths`, `parseSignalChain`, `src/shared/utils/signalPathJson` | The payload is JSON describing a chain of stages. |
| `Signal path: {grade}`, `currentSignalGrade`, `grades`, `gradeName` | The chain is summarised as a grade, shown in the indicator. |
| `Resampled to {rate}`, `bit-perfect`, `BitPerfectMixer`, `Lossless`, `enhanced` | Wording and stages shown in the detail view. |
| `Signal path: not playing yet`, `Could not read the signal path.` | Messages for a player with no path, and for a failed read. |
| `/:/eventsource/notifications/mesh?includeSinks=` | Plexamp 5 also has a "mesh" of players reached through Plex Media Server's event source. Signal paths may travel that way between Plexamp devices. |

## Confirmed: the payload

A Plexamp 5 player (here the iOS app, which serves Companion on port 32500) answers
`GET /player/signalPath` with JSON. Stopped, it returns
`{"version":1,"bitPerfect":false,"stages":[]}`. Playing a 44.1 kHz / 16-bit FLAC through
the phone's speaker, it returned:

```json
{
 "version": 1,
 "bitPerfect": false,
 "grade": "highQuality",
 "gradeCause": {"stage": 2},
 "stages": [
  {"type": "source", "label": "FLAC", "detail": "522 kbps",
   "out": {"rate": 44100, "channels": 2, "bits": 16, "encoding": "int16"}, "grade": "lossless"},
  {"type": "decoder", "label": "Decoder", "lossless": true,
   "in": {"rate": 44100, "channels": 2, "bits": 16, "encoding": "int16"},
   "out": {"rate": 44100, "channels": 2, "bits": 32, "encoding": "float32"}, "grade": "lossless"},
  {"type": "resampler", "label": "Resampler",
   "in": {"rate": 44100, "channels": 2, "bits": 32, "encoding": "float32"},
   "out": {"rate": 48000, "channels": 2, "bits": 32, "encoding": "float32"}, "grade": "highQuality"},
  {"type": "mixer", "label": "Mixer",
   "in": {"rate": 48000, "channels": 2, "bits": 32, "encoding": "float32"},
   "out": {"rate": 48000, "channels": 2, "bits": 32, "encoding": "float32"}, "grade": "lossless"},
  {"type": "output", "label": "Core Audio", "detail": "Speaker (45 ms)",
   "in": {"rate": 48000, "channels": 2, "bits": 32, "encoding": "float32"},
   "out": {"rate": 48000, "channels": 2}, "grade": "lossless"}
 ]
}
```

- `stages` run from source to output. Each has a `type`, a `label`, an optional `detail`,
  `in` and `out` formats (`rate`, `channels`, `bits`, `encoding`) and its own `grade`.
  A source has only `out`; the output's `out` has no `bits` or `encoding`.
- The overall `grade` is the worst stage's; `gradeCause.stage` is that stage's index.
- Grades seen: `lossless`, `highQuality`. Others still to find (likely a lossy grade and
  a bit-perfect one; the string `enhanced` also appears).
- Asking with `Accept: text/event-stream` still returns plain JSON, so the
  `event: signalPath` stream is served somewhere else.

The phone's `/resources` entry identifies it as `product="Plexamp"`, `version="5.0.0"`,
`deviceClass="mobile"`, with capabilities `timeline,playback,playqueues,playqueues-creation`.
Its music timeline adds `leveling`, `equalizer` and `sweetFades` attributes, but no signal
path fields.

## What Plexamp does with Plex Openhome Player

Controlling a Linn from Plexamp 5 on iOS shows no signal quality indicator, and Plexamp
sends no request for `/player/signalPath` (nor anything else unhandled). It decides from
something it already knows about the player, such as its product name, version or device
class in `/resources`, or whether it is a "mesh" player (`isPlayerMeshPlayer`), before
asking. Plex Openhome Player currently advertises `product="Plex Openhome Player"` and no
`version`.

## Tried: advertising as Plexamp (2026-12-21)

With `/player/signalPath` served, the Linns advertised in GDM, `/resources` and their
Plex headers first as `product=Plexamp`, `version=5.0.0`, then also as `platform=Linux`,
`deviceClass=pc` with capabilities `timeline,playback,playqueues,playqueues-creation`.
The iPhone (reopened each time) kept polling the players' timelines but never asked for a
signal path, and showed no quality indicator.

plex.tv still listed the Linns as before, because their registration there was made when
they were linked:

| | product | version | provides | presence |
| --- | --- | --- | --- | --- |
| iPhone | Plexamp | 5.0.0 | client,player,pubsub-player | 1 |
| Linns | Plex Openhome Player | 1 | player,pubsub-player | 0 |

So Plexamp may judge players by their plex.tv entry, by a live plex.tv presence, or
through the Plexamp "mesh", none of which the test changed. Copying Plexamp's identity on
plex.tv would mean relinking every profile under a false product name, which is not a
direction worth taking. The next step is to watch a genuine remote Plexamp 5 player
(Caldera headless beta on a Raspberry Pi) being opened in Plexamp, to see how Plexamp
reaches its signal path.

## Confirmed: Caldera Music (Plexamp 5 headless) carries it in the timeline (2026-12-21)

Caldera Music 1.2.0-beta.38, run in WSL2 (mirrored networking, ALSA to WSLg PulseAudio),
advertises in `/resources`:

```
product="Caldera Music" deviceClass="speaker" platform="Linux"
protocolCapabilities="timeline,playback,playqueues,playqueues-creation,mesh"
```

Plexamp on iOS shows it with a speaker icon. While it played, the iPhone sent only
`/resources`, timeline polls, `playMedia` and `setSinkVolume` (with a `sink=` mesh UUID):
it never requested `/player/signalPath`. The path reaches Plexamp as a **`signalPath`
attribute on the music `<Timeline>`**, holding the same JSON (XML-escaped) that
`/player/signalPath` returns. The timeline also carries a `queueState` JSON attribute and
`controllable` adds `shuffle,dj,autoplay,queueState`.

Caldera's path, playing a 44.1 kHz / 16-bit FLAC with leveling on:

| # | type | label | detail | grade |
| --- | --- | --- | --- | --- |
| 0 | source | FLAC | 940 kbps (`kbps`, `lossless: true`, `service: "zorin"`) | lossless |
| 1 | formatConversion | Format Conversion | | lossless |
| 2 | processing | Volume Leveling | -7.4 dB (`gainDb`) | enhanced |
| 3 | mixer | Mixer | 64-bit float | lossless |
| 4 | processing | Volume | | highQuality |
| 5 | processing | Limiter | -1 dB ceiling | enhanced |
| 6 | output | ALSA | System Default (50.0 ms) | lossless |

Top level: `"bitPerfect": false, "grade": "highQuality", "gradeCause": {"volume": 0.2}`.
So `gradeCause` names either a stage index (`{"stage": 2}` on iOS) or a cause such as
software volume below 100%. Grades seen so far: `lossless`, `enhanced`, `highQuality`.

Caldera also runs a "Snapjack" mesh (UDP multicast 224.0.0.234:44201, plus Sendspin on
TCP 9998) and lists the Linns as UPnP AV speakers it can cast to.

## Confirmed: Plexamp shows a Linn's signal path from the timeline alone (2026-12-21)

With `SIGNAL_PATH_EXPERIMENTAL` on and nothing changed in what the players advertise
(`product="Plex Openhome Player"`, `deviceClass="stb"`, no `mesh`), the fixed path in the
HiFi's music timeline appeared in Plexamp 5 on iOS as a quality label. Its detail view
showed "Source: FLAC, test path, 44.1 kHz / 16-bit int / Stereo" and "Output: Linn HiFi,
OpenHome, 44.1 kHz / Stereo". No disguise, device class or mesh support is needed, and
`/player/signalPath` is not used by Plexamp for this.

Note: the timeline is a template formatted again per controller (`commandID`), so the
attribute's braces are written as `&#123;` / `&#125;`.

## Grades and causes (from the Caldera Music binary)

Grades, worst first: `lowQuality`, `highQuality`, `enhanced`, `lossless`; the path's
`grade` is its worst stage's. `bitPerfect` is a separate flag. `gradeCause` names one
of `stage` (an index), `volume`, `resampled`, `downmixed` or `closeness`. Stage types
seen: `source`, `decoder`, `formatConversion`, `resampler`, `processing`, `mixer`,
`output`. Plexamp shows each stage's `label` and `detail` (cut off at about 45
characters) and its `out` format; the output's bit depth only appears if its `out`
has `bits`.

## Linn processing (Exakt2)

Linn players (Akurate DSM, Sneaky DSM, Sneaky Music DS here) have
`urn:linn-co-uk:service:Exakt2:4`. Its evented `SettingsChangedSeq` changes when the
filters change; `GetDeviceSettings(DeviceId=linn.co.uk/internal)` returns XML with:

- `eq/Optimisation` (`version`, `algorithm`, `id`): Space Optimisation's room modes
  (`RoomModeOptimisations//FilterBell`: `FrequencyHz`, `Q`, `GainDb`) and boundary
  correction (`SpeakerOptimisations//BoundaryOptimisation/Filter`).
- `eq/Configuration`: `Enabled` (Space Optimisation on or off) and `CustomFilters`,
  the Linn app's Custom filters: `BassShelf` and `TrebleShelf` (`F` Hz, `K` dB) and
  `SecondOrderRollOn` (`F` Hz), each with an optional `Channel` (`FL`, `FR`, `FL:FR`).
- `eq/design/channel/sos`: the filters loaded in the DSP, 26 slots a channel, unused
  ones `type` 0. Shelves are types 10 and 11, the roll-on type 2, bells type 6.
- `eq/info/date`: when the DSP's filters were last rebuilt (any change), not when the
  optimisation was made.

Turning Space Optimisation off sets `Enabled` to false and unloads its filters; the
Custom filters stay loaded. The name, date and level the Linn app shows for an
optimisation come from the Linn account, keyed by the `Optimisation` `id`.

## Open questions

- Does Plexamp ask a third-party Companion player for `/player/signalPath` at all, or
  only players it recognises as Plexamp (by product name, or through the mesh)?
- How Plexamp's own players grade lossy sources (the 192 kbps line here is a guess).
- What a player must advertise (in GDM, `/resources` or Companion capabilities) for
  Plexamp to try.

## Next step

Build the real path: the source stage from the Plex track's media (codec, bitrate, sample
rate, bit depth, channels), and the output stage from what the Linn reports through its
OpenHome Info service, with grades worked out from the two (phase 2 of the spec). Drop
the `ADVERTISE` experiment.
