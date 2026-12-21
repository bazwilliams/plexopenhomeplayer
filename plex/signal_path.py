"""Signal path reporting for Plexamp 5.

Plexamp 5 reads a player's signal path from a `signalPath` attribute on its
music timeline, holding the JSON that `/player/signalPath` also returns. See
docs/specs/signal-path-protocol.md for the format, as Plexamp's own players
send it.

A player's path starts with the source, from the Plex track's media details,
and ends with the OpenHome player, from what its Info service says it is
decoding. Players are always given the original file. In between come any
processing stages the player is known to apply: a Linn's Space Optimisation,
read from its Exakt2 service. Anything else a player does after decoding (its
volume, sample rate conversion) is not visible, so the path is never
reported bit-perfect.
"""
import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Optional
from xml.sax.saxutils import quoteattr

# Plexamp's grades, worst first. A path is graded by its worst stage.
GRADES = ("lowQuality", "highQuality", "enhanced", "lossless")

LOSSLESS_CODECS = {"flac", "alac", "wav", "aiff", "aif", "pcm", "ape", "wavpack", "wv", "dsd", "dsf", "dff"}

# Lossy sources at or above this bitrate are graded highQuality, below it
# lowQuality. Plex lists 256k AAC as 255 kbps, so the line sits lower.
# Not yet checked against Plexamp's own players.
HIGH_QUALITY_KBPS = 192

CODEC_LABELS = {"aac": "AAC", "alac": "ALAC", "mp3": "MP3", "flac": "FLAC", "vorbis": "Ogg Vorbis",
                "opus": "Opus", "wav": "WAV", "aiff": "AIFF", "wma": "WMA", "ape": "APE"}


@dataclass
class AudioFormat:
    codec: Optional[str] = None
    rate: Optional[int] = None
    bits: Optional[int] = None
    channels: Optional[int] = None
    kbps: Optional[int] = None
    lossless: Optional[bool] = None


def _int(value):
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def source_format(track):
    """The track's audio as Plex describes it, from its play queue entry."""
    media = track.Media[0] if track.Media else None
    if not media:
        return None
    stream = None
    for part in media.Part or []:
        for s in part.Stream or []:
            if str(s.streamType) == "2":
                stream = s
                break
        if stream:
            break
    stream = stream or {}
    codec = str(stream.get("codec") or media.audioCodec or media.container or "").lower() or None
    return AudioFormat(
        codec=codec,
        rate=_int(stream.get("samplingRate")),
        bits=_int(stream.get("bitDepth")),
        channels=_int(stream.get("channels") or media.audioChannels),
        kbps=_int(media.bitrate or stream.get("bitrate")),
        lossless=codec in LOSSLESS_CODECS if codec else None,
    )


def decoded_format(details):
    """What an OpenHome player's Info service says it is decoding."""
    if not details:
        return None
    lossless = details.get("Lossless")
    found = AudioFormat(
        codec=(details.get("CodecName") or "").lower() or None,
        rate=_int(details.get("SampleRate")),
        bits=_int(details.get("BitDepth")),
        lossless=None if lossless in (None, "") else lossless in ("1", "true", "True"),
    )
    return found if found.rate or found.codec else None


def _label(codec):
    return CODEC_LABELS.get(codec or "", (codec or "Unknown").upper())


def _pcm(fmt, channels):
    """A stage's `in`/`out` format."""
    out = {}
    if fmt.rate:
        out["rate"] = fmt.rate
    if channels:
        out["channels"] = channels
    if fmt.bits and fmt.lossless:
        out["bits"] = fmt.bits
        out["encoding"] = f"int{fmt.bits}"
    return out


def _source_grade(source):
    if source.lossless:
        return "lossless"
    if source.kbps and source.kbps >= HIGH_QUALITY_KBPS:
        return "highQuality"
    return "lowQuality"


def _matches(source, decoded):
    """Whether the player is decoding the source as it is."""
    if source.rate and decoded.rate and source.rate != decoded.rate:
        return False
    if source.lossless and source.bits and decoded.bits and source.bits != decoded.bits:
        return False
    return True


def space_optimisation(settings_xml):
    """A Space Optimisation stage from a Linn's Exakt2 device settings, or None
    if it is off or changes nothing."""
    if not settings_xml:
        return None
    try:
        root = ET.fromstring(settings_xml)
    except ET.ParseError:
        return None
    enabled = root.find(".//Configuration/Enabled")
    if enabled is None or (enabled.text or "").strip().lower() != "true":
        return None
    modes = _room_modes(root)
    # Each channel has a fixed number of filter slots; unused ones are type 0.
    in_use = [s for s in root.findall(".//eq/design/channel/sos") if (s.findtext("type") or "0").strip() != "0"]
    if not modes and not in_use:
        return None
    return {"type": "processing", "label": "Space Optimisation", "detail": _modes_detail(modes),
            "grade": "enhanced"}


def _room_modes(root):
    """The room modes corrected, as [(Hz, dB)], merging the channels' filters
    for the same mode (within 2 Hz) and keeping the deeper cut."""
    modes = []
    for bell in root.findall(".//RoomModeOptimisations//FilterBell"):
        try:
            hz, db = float(bell.findtext("FrequencyHz")), float(bell.findtext("GainDb"))
        except (TypeError, ValueError):
            continue
        for i, (f, g) in enumerate(modes):
            if abs(f - hz) <= 2:
                modes[i] = (f, min(g, db))
                break
        else:
            modes.append((hz, db))
    return sorted(modes)


def _db(value):
    return f"{value:+.1f} dB".replace("-", "\u2212")


def _modes_detail(modes):
    if not modes:
        return "Linn"
    if len(modes) <= 3:
        return ", ".join(f"{f:.0f} Hz {_db(g)}" for f, g in modes)
    deepest = min(g for _, g in modes)
    return f"{len(modes)} room modes, {modes[0][0]:.0f}\u2013{modes[-1][0]:.0f} Hz, up to {_db(deepest)}"


def build(source, decoded, renderer_name, processing=()):
    """The signal path in Plexamp's format, or None without a source.

    `processing` holds the stages the player applies after decoding, each
    with its type, label, detail and grade; their formats are filled in."""
    if source is None:
        return None
    channels = source.channels
    source_grade = _source_grade(source)
    stage = {"type": "source", "label": _label(source.codec), "out": _pcm(source, channels),
             "grade": source_grade}
    if source.kbps:
        stage["detail"] = f"{source.kbps} kbps"
        stage["kbps"] = source.kbps
    if source.lossless is not None:
        stage["lossless"] = source.lossless
    stages = [stage]

    output = {"type": "output", "label": renderer_name, "detail": "OpenHome", "grade": source_grade}
    if decoded is None:
        received = source
    else:
        received = AudioFormat(codec=decoded.codec or source.codec, rate=decoded.rate or source.rate,
                               bits=decoded.bits or source.bits, lossless=source.lossless)
        output["detail"] = f"OpenHome, decoding {_label(decoded.codec or source.codec)}"
        if not _matches(source, decoded):
            output["grade"] = "highQuality"
    output["in"] = _pcm(received, channels)
    # With the bit depth, which Plexamp shows against the output.
    output["out"] = dict(output["in"])
    for step in processing:
        stages.append(dict(step, **{"in": dict(output["in"]), "out": dict(output["in"])}))
    stages.append(output)

    worst = min(range(len(stages)), key=lambda i: GRADES.index(stages[i]["grade"]))
    path = {"version": 1, "bitPerfect": False, "grade": stages[worst]["grade"], "stages": stages}
    if path["grade"] != "lossless":
        path["gradeCause"] = {"stage": worst}
    return path


def empty():
    return {"version": 1, "bitPerfect": False, "stages": []}


def timeline_attribute(path):
    """` signalPath="…"` for the music timeline, or "" without a path.

    Braces are written as character references: the timeline is a template
    that is formatted again later (for each controller's commandID), and raw
    braces would be taken as placeholders. XML readers decode them back.
    """
    if not path:
        return ""
    value = quoteattr(json.dumps(path, separators=(',', ':')))
    return " signalPath=" + value.replace("{", "&#123;").replace("}", "&#125;")
