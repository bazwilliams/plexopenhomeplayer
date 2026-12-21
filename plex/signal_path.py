"""Signal path reporting for Plexamp 5 (experimental).

Plexamp 5 reads a player's signal path from a `signalPath` attribute on its
music timeline: the JSON that `/player/signalPath` also returns. See
docs/specs/signal-path-protocol.md.
"""
import json
from xml.sax.saxutils import quoteattr

from settings import settings


def fixed_signal_path(device):
    """A made-up path, to find out what Plexamp shows. Not yet the real one."""
    pcm = {"rate": 44100, "channels": 2, "bits": 16, "encoding": "int16"}
    return {
        "version": 1, "bitPerfect": True, "grade": "lossless", "gradeCause": {"stage": 0},
        "stages": [
            {"type": "source", "label": "FLAC", "detail": "test path", "out": pcm, "grade": "lossless"},
            {"type": "output", "label": device.name, "detail": "OpenHome", "in": pcm,
             "out": {"rate": 44100, "channels": 2}, "grade": "lossless"},
        ],
    }


def timeline_attribute(device):
    """` signalPath="…"` for the music timeline, or "" when switched off.

    Braces are written as character references: the timeline is a template
    that is formatted again later (for each controller's commandID), and raw
    braces would be taken as placeholders. XML readers decode them back.
    """
    if not settings.signal_path_experimental:
        return ""
    value = quoteattr(json.dumps(fixed_signal_path(device), separators=(',', ':')))
    return " signalPath=" + value.replace("{", "&#123;").replace("}", "&#125;")
