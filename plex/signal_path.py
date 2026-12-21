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


def linn_stages(settings_xml, room=None):
    """The processing stages in a Linn's Exakt2 device settings: its Custom
    filters (as the Linn app calls them) and its Space Optimisation, in the
    order its DSP applies them. Empty if there are none or they cannot be read."""
    if not settings_xml:
        return []
    try:
        root = ET.fromstring(settings_xml)
    except ET.ParseError:
        return []
    return [s for s in (custom_filters(root), space_optimisation(root, room)) if s]


def _float(element, path):
    try:
        return float(element.findtext(path))
    except (TypeError, ValueError):
        return None


def _hz(value):
    return f"{value / 1000:g} kHz" if value >= 1000 else f"{value:g} Hz"


def _channels(element):
    """' (L)' or ' (R)' for a filter on one front channel only."""
    channels = set((element.findtext("Channel") or "").split(":")) - {""}
    if channels == {"FL"}:
        return " (L)"
    if channels == {"FR"}:
        return " (R)"
    return ""


def _sentence(parts):
    """Details are short (Plexamp cuts them off at about 45 characters)."""
    text = ", ".join(parts)
    return text[:1].upper() + text[1:]


def custom_filters(root):
    """The Custom filters stage (bass and treble shelves, roll-on), or None.
    The shelves' corner frequencies are left out to keep the detail short."""
    config = root.find(".//Configuration/CustomFilters")
    if config is None:
        return None
    parts = []
    for f in config:
        freq = _float(f, "F")
        gain = _float(f, "K")
        if f.tag == "BassShelf" and gain:
            parts.append(f"bass {_db(gain)}{_channels(f)}")
        elif f.tag == "TrebleShelf" and gain:
            parts.append(f"treble {_db(gain)}{_channels(f)}")
        elif f.tag == "SecondOrderRollOn" and freq:
            parts.append(f"roll-on {_hz(freq)}{_channels(f)}")
        elif f.tag not in ("Version", "BassShelf", "TrebleShelf", "SecondOrderRollOn") and len(f):
            parts.append(f.tag)
    if not parts:
        return None
    return {"type": "processing", "label": "Custom filters", "detail": _sentence(parts), "grade": "enhanced"}


def space_optimisation(root, room=None):
    """The Space Optimisation stage, or None if it is off or changes nothing.

    Described by the room it is for and its algorithm version, as the Linn app
    shows it. The name and date the app also shows are kept in the owner's
    Linn account, not on the player."""
    enabled = root.find(".//Configuration/Enabled")
    if enabled is None or (enabled.text or "").strip().lower() != "true":
        return None
    modes = _room_modes(root)
    boundary = [g for g in (_float(f, "GainDb") for f in root.findall(".//BoundaryOptimisation/Filter")) if g]
    if not modes and not boundary:
        return None
    algorithm = (root.find(".//Optimisation").get("algorithm") or "").strip() \
        if root.find(".//Optimisation") is not None else ""
    parts = []
    if room:
        parts.append(room if room.lower().endswith("room") else f"{room} room")
    if algorithm:
        parts.append(f"v{algorithm}")
    if parts:
        detail = ", ".join(parts)
    else:
        parts = [_modes_detail(modes)] if modes else []
        if boundary:
            parts.append(f"boundary {_db(min(boundary))}")
        detail = _sentence(parts).replace(", b", "; b")
    return {"type": "processing", "label": "Space Optimisation", "detail": detail, "grade": "enhanced"}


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
    return f"{round(value, 1):+g} dB".replace("-", "\u2212")


def _modes_detail(modes):
    """The room modes corrected, by frequency."""
    if len(modes) <= 3:
        return "modes " + ", ".join(f"{f:.0f}" for f, _ in modes) + " Hz"
    return f"{len(modes)} modes {modes[0][0]:.0f}\u2013{modes[-1][0]:.0f} Hz"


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
