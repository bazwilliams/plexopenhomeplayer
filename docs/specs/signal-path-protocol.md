# Signal path: what Plexamp 5 expects

Status: Findings from static analysis, not yet confirmed on the wire.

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

## Open questions

- Does Plexamp ask a third-party Companion player for `/player/signalPath` at all, or
  only players it recognises as Plexamp (by product name, or through the mesh)?
- The JSON schema: stage kinds, field names and grade values.
- What a player must advertise (in GDM, `/resources` or Companion capabilities) for
  Plexamp to try.

## Next step

Log every request the app receives for a path it does not handle, then open Signal Path
for a Linn in Plexamp 5. A request for `/player/signalPath` (or an event stream
subscription) answers the first question and shows the headers and parameters used.
