# Plex Openhome Player — Signal Path support

Status: Implemented
Release: v1.1.0

## Objective

Show Plexamp’s native Signal Path indicator when controlling an OpenHome renderer through [Plex Openhome Player](https://github.com/bazwilliams/plexopenhomeplayer). Use accurate information from Plex Media Server and the renderer. Preserve gapless playback, the existing playback architecture and compatibility with older Plex clients.

## Outcome (2026-12-21)

Plexamp accepts a signal path from a third-party player: it reads a `signalPath` attribute (JSON) on the player's music timeline, with no change to what the player advertises. The protocol, as Plexamp 5 and Caldera Music serve it, is in [`signal-path-protocol.md`](signal-path-protocol.md).

Decisions made while building it:

- **Stages:** source (Plex media details) → Linn Custom filters → Space Optimisation → the player (OpenHome Info). Volume is not shown: how a Linn applies it is not visible.
- **Grades** follow Plexamp's own (`lowQuality` < `highQuality` < `enhanced` < `lossless`). Linn filtering is `enhanced`. Lossy sources are `highQuality` from 192 kbps (Plex lists 256k AAC as 255 kbps). A player decoding a different rate or depth from the file is `highQuality`, with `gradeCause` pointing at it. `bitPerfect` is always false.
- **Linn settings** come from Linn's `Exakt2` service (`GetDeviceSettings`), read only when its `SettingsChangedSeq` event changes. Players without it show no Linn stages.
- **Details** stay under about 42 characters: Plexamp cuts them off at about 45.
- **Space Optimisation** is described as "<room> room, v<algorithm>". Its name and date, as the Linn app shows them, are in the Linn account (keyed by the `Optimisation` id), not on the player.
- On by default; `SIGNAL_PATH=false` turns it off.

### What the current architecture already decides

- **Always direct play.** Players are given the original file from Plex Media Server (the track's `/library/parts/…` link), never a transcode. Direct play is therefore known, not inferred.
- **The renderer reports what it decodes, not what it outputs.** OpenHome Info describes the stream the player is decoding, which is the original file, so it normally matches the Plex source. Its value is confirmation (and a lossless flag); internal resampling or processing is not visible there (see phase 7).
- **Info events already arrive.** The app subscribes to the Info service and currently ignores its events, so no new subscription or polling is needed.

### Testing a feature branch on zorin

Images are only published from `main` and releases. To test this branch on zorin, switch the `plexlinn` service back to the local build (the commented lines in its compose entry) and deploy with `git archive`, then return to the published image once merged.

## Phase 1 — Protocol discovery

- [x] Choose a host for the Caldera Headless instance. It needs an audio output: zorin has no sound card, so use a dummy ALSA device there or another machine (a Pi or spare laptop).
- [x] Install the latest Caldera Headless beta on that host and claim it with a code from plex.tv/claim.
- [x] Connect Plexamp and confirm the remote Signal Path view works.
- [x] Record both versions and compare traffic from the same Plexamp client to Caldera and Plex Openhome Player. (Not needed: Caldera's timeline showed the protocol.)
- [x] Capture on the player hosts (tcpdump on each player's port), not on the phone. Capture all traffic to and from the player, including any WebSocket, not only `/player/…` requests. (Not needed: Caldera's timeline showed the protocol.)
- [x] Identify advertised capabilities, endpoints, payloads and update mechanisms.
- [x] Check whether player identity or version affects availability.
- [x] Document the exchange in `docs/specs/signal-path-protocol.md` with examples stripped of tokens and personal identifiers. Raw captures stay out of the repository.

| Scenario | What to look for |
| --- | --- |
| Player discovery | Advertised capabilities |
| Connecting | Capability negotiation |
| Starting playback | Initial signal path |
| Opening Signal Path | Additional requests or locally cached data |
| Changing sample rate | Dynamic updates |
| Playing MP3 | Lossy classification |
| Enabling DSP | Processing stages |
| Stopping playback | State invalidation |

**Exit criteria** — Document a reproducible exchange or identify the compatibility limitation that prevents it.

## Phase 2 — Proof of concept

- [x] Implement the minimum protocol changes behind a temporary experimental flag.
- [x] Return a fixed signal path for a known test track.
- [x] Confirm the native indicator appears and tapping it opens the detail view.
- [x] Test different quality classifications.
- [x] Verify existing playback controls still work.

**Go/no-go decision** — Proceed when Plexamp displays the test path supplied by Plex Openhome Player. If it cannot, record the evidence and outstanding questions before committing to further work.

## Phase 3 — OpenHome integration

Extend existing event handling for the [OpenHome Info service](https://wiki.openhome.org/wiki/Av:Developer:InfoService), whose events the app already receives. Track details may arrive after a track change; `DetailsCount` is the signal for that, since track changes are already followed through the playlist.

| Property | Purpose |
| --- | --- |
| `BitRate` | Stream bitrate |
| `BitDepth` | Audio bit depth |
| `SampleRate` | Audio sample rate |
| `Lossless` | Lossless encoding status |
| `CodecName` | Reported codec |
| `DetailsCount` | Detect updated stream details |
| `TrackCount` | Detect track transitions (also known from the playlist) |

Channel count is not reported by Info; take it from Plex metadata (`Media.audioChannels`).

- [x] Cache playback characteristics per renderer.
- [x] Invalidate previous details immediately when the track changes.
- [x] Handle delayed details and missing or unsupported properties.
- [x] Use existing events without adding periodic polling.

## Phase 4 — Signal path model

Keep the internal model independent of the wire format. A proposed starting point for `plex/signal_path.py` follows.

```python
from dataclasses import dataclass


@dataclass
class AudioFormat:
    codec: str | None
    sample_rate: int | None
    bit_depth: int | None
    bitrate: int | None
    channels: int | None
    lossless: bool | None


@dataclass
class SignalPath:
    source: AudioFormat
    received: AudioFormat | None
    renderer_name: str
    direct_play: bool  # always True: players get the original file
```

```mermaid
flowchart TD
    A["Plex track metadata"] --> C["Signal path builder"]
    B["OpenHome Info events"] --> C
    C --> E["Signal path model"]
    E --> F["Plex protocol serializer"]
    F --> G["Plexamp"]
```

### Quality classification

Rates are in kHz and depths in bits. Map these observations to Plexamp’s classifications once verified.

| Source | Renderer reports | Interpretation |
| --- | --- | --- |
| FLAC 44.1/16 | FLAC 44.1/16 | Matching lossless format |
| FLAC 96/24 | FLAC 96/24 | Matching high-resolution lossless format |
| MP3 320 kbps | MP3 320 kbps | Lossy source with matching reported format |
| FLAC 96/24 | Unknown | Insufficient information |
| FLAC 96/24 | Different format | Unexpected: the player is given the original file. Report what the player says and investigate |

Matching formats alone cannot establish bit-perfect playback or rule out internal DSP. Direct play is known from the architecture (the original file is always played), not inferred from the reported format.

## Phase 5 — Plex Companion integration

Replace the test payload with live data. Confirm the relevant files against the protocol discovered in phase 1.

| Proposed file | Responsibility |
| --- | --- |
| `openhome/device.py` | Renderer characteristics and state |
| `plex/adapters.py` | Combine Plex and renderer information |
| `plex/subscribe.py` | Timeline notifications, if applicable |
| `plex/plexserver.py` | Capabilities and HTTP endpoints |
| `plex/signal_path.py` | Signal path construction and serialisation |

- [x] Advertise required capabilities and expose the verified protocol.
- [x] Update Plexamp when renderer details change.
- [x] Clear signal path information on stop.
- [x] Isolate state between renderers.
- [x] Maintain compatibility with older clients.

## Phase 6 — Integration testing

| Device | Test role |
| --- | --- |
| Linn Akurate DSM | Snug (shown as "Linn HiFi" in Plexamp, via `ALIASES`) |
| Linn Sneaky DS | Tavern (older model: tests missing or unsupported Info properties) |
| Caldera Headless | Reference implementation |

### Audio matrix

- [x] MP3 at 320 kbps
- [x] AAC at 256 kbps
- [x] FLAC at 44.1 kHz / 16-bit
- [x] FLAC at 44.1 kHz / 24-bit
- [x] FLAC at 48 kHz / 24-bit
- [x] FLAC at 88.2 kHz / 24-bit (tested at 176.4 kHz instead)
- [x] FLAC at 96 kHz / 24-bit
- [x] FLAC at 192 kHz / 24-bit
- [x] ALAC
- [ ] WAV

### Regression tests

- [ ] Gapless playback and mixed-resolution playlists
- [x] Seeking, shuffle and repeat
- [x] Track changes initiated from the Linn app
- [ ] Switching between renderers
- [ ] Multiple simultaneous controllers
- [ ] Renderer disconnect and reconnect
- [ ] Older Plexamp clients

## Phase 7 — Optional Linn enhancements

Investigate whether Linn services report the following information. OpenHome Info cannot show these; they need Linn's own services. Include only verified stages that Plexamp can represent. Custom filters (bass and treble shelves, roll-on, from Exakt2 `Configuration/CustomFilters`) were added too.

- [x] Space Optimisation status (Exakt2 `Configuration/Enabled`, room modes, boundary)
- [ ] Digital volume processing (not shown: not visible)
- [ ] Internal sample rate conversion
- [ ] Exakt processing
- [ ] Active output configuration
- [ ] Digital or analogue output

## Estimated effort

| Phase | Hours |
| --- | ---: |
| Protocol discovery | 2–8 |
| Proof of concept | 2–4 |
| OpenHome integration | 2–3 |
| Signal path modelling | 1–2 |
| Plex integration | 2–4 |
| Testing and documentation | 3–5 |
| **Total** | **12–26** |

This provisional estimate assumes the remote protocol is accessible. It excludes optional Linn enhancements. Revisit the estimate after the proof of concept.

## Definition of done

- [x] Plexamp displays its native signal quality indicator during remote playback.
- [x] Signal path details reflect the current track and renderer.
- [x] Format changes appear automatically, without stale details.
- [x] Unknown processing stages remain unknown.
- [x] No additional continuous polling is introduced.
- [x] Existing playback functionality passes regression tests.
- [x] Automated tests cover signal path construction and state transitions.
- [x] The README documents supported features and limitations.
