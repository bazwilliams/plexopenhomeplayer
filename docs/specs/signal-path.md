# Plex Openhome Player — Signal Path support

Status: Draft
Release: (not yet)

## Objective

Show Plexamp’s native Signal Path indicator when controlling an OpenHome renderer through [Plex Openhome Player](https://github.com/bazwilliams/plexopenhomeplayer). Use accurate information from Plex Media Server and the renderer. Preserve gapless playback, the existing playback architecture and compatibility with older Plex clients.

Start on `feature/signal-path`. Complete phases 1 and 2 before investing in production integration. Whether Plexamp accepts signal path data from a third-party Plex Companion player remains unknown.

### What the current architecture already decides

- **Always direct play.** Players are given the original file from Plex Media Server (the track's `/library/parts/…` link), never a transcode. Direct play is therefore known, not inferred.
- **The renderer reports what it decodes, not what it outputs.** OpenHome Info describes the stream the player is decoding, which is the original file, so it normally matches the Plex source. Its value is confirmation (and a lossless flag); internal resampling or processing is not visible there (see phase 7).
- **Info events already arrive.** The app subscribes to the Info service and currently ignores its events, so no new subscription or polling is needed.

### Testing a feature branch on zorin

Images are only published from `main` and releases. To test this branch on zorin, switch the `plexlinn` service back to the local build (the commented lines in its compose entry) and deploy with `git archive`, then return to the published image once merged.

## Phase 1 — Protocol discovery

- [ ] Choose a host for the Caldera Headless instance. It needs an audio output: zorin has no sound card, so use a dummy ALSA device there or another machine (a Pi or spare laptop).
- [ ] Install the latest Caldera Headless beta on that host and claim it with a code from plex.tv/claim.
- [ ] Connect Plexamp and confirm the remote Signal Path view works.
- [ ] Record both versions and compare traffic from the same Plexamp client to Caldera and Plex Openhome Player.
- [ ] Capture on the player hosts (tcpdump on each player's port), not on the phone. Capture all traffic to and from the player, including any WebSocket, not only `/player/…` requests.
- [ ] Identify advertised capabilities, endpoints, payloads and update mechanisms.
- [ ] Check whether player identity or version affects availability.
- [ ] Document the exchange in `docs/specs/signal-path-protocol.md` with examples stripped of tokens and personal identifiers. Raw captures stay out of the repository.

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

- [ ] Implement the minimum protocol changes behind a temporary experimental flag.
- [ ] Return a fixed signal path for a known test track.
- [ ] Confirm the native indicator appears and tapping it opens the detail view.
- [ ] Test different quality classifications.
- [ ] Verify existing playback controls still work.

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

- [ ] Cache playback characteristics per renderer.
- [ ] Invalidate previous details immediately when the track changes.
- [ ] Handle delayed details and missing or unsupported properties.
- [ ] Use existing events without adding periodic polling.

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

- [ ] Advertise required capabilities and expose the verified protocol.
- [ ] Update Plexamp when renderer details change.
- [ ] Clear signal path information on stop.
- [ ] Isolate state between renderers.
- [ ] Maintain compatibility with older clients.

## Phase 6 — Integration testing

| Device | Test role |
| --- | --- |
| Linn Akurate DSM | Snug (shown as "Linn HiFi" in Plexamp, via `ALIASES`) |
| Linn Sneaky DS | Tavern (older model: tests missing or unsupported Info properties) |
| Caldera Headless | Reference implementation |

### Audio matrix

- [ ] MP3 at 320 kbps
- [ ] AAC at 256 kbps
- [ ] FLAC at 44.1 kHz / 16-bit
- [ ] FLAC at 44.1 kHz / 24-bit
- [ ] FLAC at 48 kHz / 24-bit
- [ ] FLAC at 88.2 kHz / 24-bit
- [ ] FLAC at 96 kHz / 24-bit
- [ ] FLAC at 192 kHz / 24-bit
- [ ] ALAC
- [ ] WAV

### Regression tests

- [ ] Gapless playback and mixed-resolution playlists
- [ ] Seeking, shuffle and repeat
- [ ] Track changes initiated from the Linn app
- [ ] Switching between renderers
- [ ] Multiple simultaneous controllers
- [ ] Renderer disconnect and reconnect
- [ ] Older Plexamp clients

## Phase 7 — Optional Linn enhancements

Investigate whether Linn services report the following information. OpenHome Info cannot show these; they need Linn's own services. Include only verified stages that Plexamp can represent.

- [ ] Space Optimisation status
- [ ] Digital volume processing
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

- [ ] Plexamp displays its native signal quality indicator during remote playback.
- [ ] Signal path details reflect the current track and renderer.
- [ ] Format changes appear automatically, without stale details.
- [ ] Unknown processing stages remain unknown.
- [ ] No additional continuous polling is introduced.
- [ ] Existing playback functionality passes regression tests.
- [ ] Automated tests cover signal path construction and state transitions.
- [ ] The README documents supported features and limitations.
