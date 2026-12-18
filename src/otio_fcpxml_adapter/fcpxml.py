# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the OpenTimelineIO project

"""OpenTimelineIO FCPXML Adapter."""

from __future__ import annotations

from collections import namedtuple
import copy
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
from fractions import Fraction
from functools import lru_cache
from xml.parsers import expat
from urllib.parse import quote, unquote
from xml.etree import ElementTree
from xml.sax.saxutils import escape as xml_escape

import opentimelineio as otio

META_NAMESPACE = "fcpx"
SUPPORTED_VERSIONS = tuple(f"1.{minor}" for minor in range(15))
SUPPORTED_WRITE_VERSION = "1.14"
DEFAULT_FRAME_RATE = 24.0
PROJECT_RESOURCES_VERSION_MAX = "1.3"
GENERIC_FILTER_VERSION_MAX = "1.2"
LEGACY_TRANSITION_VERSION_MAX = "1.2"
LIBRARY_ROOT_ONLY_VERSIONS = {"1.4", "1.5"}
ASSET_FORMAT_VERSION_MIN = "1.3"
REF_CLIP_VERSION_MIN = "1.2"
ASSET_CLIP_VERSION_MIN = "1.6"
SYNC_CLIP_VERSION_MIN = "1.6"
MEDIA_REP_VERSION_MIN = "1.9"
FCPXMLD_INFO_FILENAME = "Info.fcpxml"

STORY_ITEM_TAGS = {
    "clip",
    "mc-clip",
    "audition",
    "asset-clip",
    "ref-clip",
    "sync-clip",
    "title",
    "video",
    "audio",
    "gap",
    "transition",
    "live-drawing",
}
TIMELINE_ITEM_TAGS = STORY_ITEM_TAGS - {"transition"}
UNSUPPORTED_ACTIVE_STORY_TAGS = set()
MARKER_TAGS = {
    "marker",
    "keyword",
    "rating",
    "chapter-marker",
    "analysis-marker",
    "hidden-clip-marker",
}
FILTER_TAG_PREFIXES = ("filter-", "adjust-")
FRAME_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)s")
FORMAT_RATE_RE = re.compile(r"([pi])(\d+(?:\.\d+)?)$")
_FORMAT_NAME_RATE_TOKENS = {
    "2398": 24000 / 1001,
    "2997": 30000 / 1001,
    "4795": 48000 / 1001,
    "5994": 60000 / 1001,
    "11988": 120000 / 1001,
}
LANE_CAPABLE_TAGS = {
    "clip",
    "mc-clip",
    "audition",
    "asset-clip",
    "ref-clip",
    "sync-clip",
    "title",
    "video",
    "audio",
    "live-drawing",
}
FRAMERATE_FRAMEDURATION = {
    23.98: "1001/24000s",
    24.0: "25/600s",
    25.0: "1/25s",
    29.97: "1001/30000s",
    30.0: "100/3000s",
    47.95: "1001/48000s",
    48.0: "1/48s",
    50.0: "1/50s",
    59.94: "1001/60000s",
    60.0: "1/60s",
    90.0: "1/90s",
    100.0: "1/100s",
    119.88: "1001/120000s",
    120.0: "1/120s",
}

# CommandPost writes the exact rational (30000/1001 and friends) as a double.
# Those values are not equal to the short keys above, so matching is by distance
# to the canonical rate. 1e-3 separates each NTSC rate from its integer neighbour.
_CANONICAL_FRAME_RATES = (
    (Fraction(24000, 1001), "1001/24000s", "2398"),
    (Fraction(24, 1), "25/600s", "24"),
    (Fraction(25, 1), "1/25s", "25"),
    (Fraction(30000, 1001), "1001/30000s", "2997"),
    (Fraction(30, 1), "100/3000s", "30"),
    (Fraction(48000, 1001), "1001/48000s", "4795"),
    (Fraction(48, 1), "1/48s", "48"),
    (Fraction(50, 1), "1/50s", "50"),
    (Fraction(60000, 1001), "1001/60000s", "5994"),
    (Fraction(60, 1), "1/60s", "60"),
    (Fraction(90, 1), "1/90s", "90"),
    (Fraction(100, 1), "1/100s", "100"),
    (Fraction(120000, 1001), "1001/120000s", "11988"),
    (Fraction(120, 1), "1/120s", "120"),
)
_FRAME_RATE_MATCH_EPSILON = 1e-3
# XML 1.0 forbids C0 controls (except tab, LF, CR), surrogates, and U+FFFE/U+FFFF.
_ILLEGAL_XML_CHARS = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\uD800-\uDFFF\uFFFE\uFFFF]")
_DISSOLVE_EFFECT_UID = "FxPlug:4731E73A-8DAC-4113-9A30-AE85B1761265"
_AUDIO_CROSSFADE_UID = "FFAudioTransition"
_DEFAULT_FORMAT_WIDTH = "1920"
_DEFAULT_FORMAT_HEIGHT = "1080"

_MARKER_CHILD_TAGS = (
    "marker",
    "chapter-marker",
    "rating",
    "keyword",
    "analysis-marker",
    "hidden-clip-marker",
)
_ANCHOR_INSERT_BEFORE = set(_MARKER_CHILD_TAGS) | {
    "audio-channel-source",
    "audio-role-source",
    "sync-source",
    "filter-video",
    "filter-video-mask",
    "filter-audio",
    "filter",
    "metadata",
}


def _xml_text(value):
    """Drop XML 1.0 control characters. Tab, newline and carriage return stay."""

    if value is None:
        return ""
    return _ILLEGAL_XML_CHARS.sub("", str(value))


def _sanitize_xml_tree(element):
    for key, value in list(element.attrib.items()):
        cleaned = _xml_text(value)
        if cleaned != value:
            element.set(key, cleaned)
    if element.text:
        element.text = _xml_text(element.text)
    if element.tail:
        element.tail = _xml_text(element.tail)
    for child in list(element):
        _sanitize_xml_tree(child)


def _match_frame_rate(rate):
    """Return ``(frameDuration, name token)`` for an OTIO rate, or None."""

    try:
        rate_value = float(rate)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(rate_value) or rate_value <= 0:
        return None

    best = None
    best_delta = None
    for fps, frame_duration, token in _CANONICAL_FRAME_RATES:
        delta = abs(rate_value - float(fps))
        if delta <= _FRAME_RATE_MATCH_EPSILON and (best_delta is None or delta < best_delta):
            best = (frame_duration, token)
            best_delta = delta
    if best is not None:
        return best

    # 23.98 and 47.95 are the historical dictionary keys. They sit just outside
    # 1e-3 of 24000/1001 and 48000/1001, so keep an exact-key fallback.
    for key, frame_duration in FRAMERATE_FRAMEDURATION.items():
        if abs(rate_value - float(key)) <= 1e-6:
            if float(key).is_integer():
                token = str(int(key))
            else:
                token = f"{float(key):.2f}".replace(".", "")
            return frame_duration, token
    return None


def _encode_uri_path(path):
    """Percent-encode a URI path without double-encoding existing ``%XX`` escapes."""

    pieces = re.split(r"(%[0-9A-Fa-f]{2})", path)
    encoded = []
    for piece in pieces:
        if re.fullmatch(r"%[0-9A-Fa-f]{2}", piece):
            encoded.append(piece)
        else:
            encoded.append(quote(piece, safe="/"))
    return "".join(encoded)


def _normalize_file_uri(value):
    """Turn ``file:`` URIs into ``file:///`` form and encode raw spaces."""

    raw = value[5:]
    if raw.startswith("//"):
        rest = raw[2:]
        if rest.startswith("/"):
            return "file://" + _encode_uri_path(rest)
        slash = rest.find("/")
        if slash < 0:
            return "file://" + rest
        return "file://" + rest[:slash] + _encode_uri_path(rest[slash:])
    if not raw.startswith("/"):
        raw = "/" + raw
    return "file://" + _encode_uri_path(raw)


def _fcpx_media_src(target_url, fallback_name="media"):
    """Return an FCP ``src`` value.

    Absolute POSIX paths and ``file:`` URIs become percent-encoded
    ``file:///`` URIs. Relative paths and other URLs, including
    ``http(s)://`` with spaces, are left unchanged so they keep pointing at
    the same media.
    """

    safe_name = _xml_text(fallback_name).strip() or "media"
    fallback = "file:///tmp/" + quote(safe_name, safe="")
    if target_url is None:
        return fallback
    value = _xml_text(str(target_url)).strip()
    if not value:
        return fallback
    lowered = value.lower()
    if lowered.startswith("file:"):
        return _xml_text(_normalize_file_uri(value))
    path = os.path.expanduser(value) if value.startswith("~") else value
    if not path.startswith("/"):
        return _xml_text(value)
    return "file://" + quote(_xml_text(path), safe="/")


def _time_seconds(rational_time):
    if rational_time is None:
        return 0.0
    rate = float(getattr(rational_time, "rate", 0) or DEFAULT_FRAME_RATE)
    if rate == 0:
        return 0.0
    return float(rational_time.value) / rate


def _rational_fraction(rational_time):
    """Exact seconds as a Fraction, so a transition pre-roll does not drift."""

    if rational_time is None:
        return Fraction(0, 1)
    value_float = float(getattr(rational_time, "value", 0) or 0)
    if not math.isfinite(value_float) or value_float == 0:
        return Fraction(0, 1)
    rate_float = float(getattr(rational_time, "rate", None) or DEFAULT_FRAME_RATE)
    if not math.isfinite(rate_float) or rate_float <= 0:
        rate_float = DEFAULT_FRAME_RATE
    seconds = Fraction(str(value_float)) / Fraction(str(rate_float))
    # Prefer simple frame/sample fractions when the discrepancy is confined
    # to floating point noise. Otherwise allow the full signed XML timebase.
    simple = seconds.limit_denominator()
    if abs(simple - seconds) <= abs(seconds) / 10**14:
        return simple
    return seconds.limit_denominator(2147483647)


def _seconds_to_rational_time(seconds, rate):
    rate_value = float(rate or DEFAULT_FRAME_RATE)
    if rate_value <= 0:
        rate_value = DEFAULT_FRAME_RATE
    return otio.opentime.RationalTime(float(seconds) * rate_value, rate_value)


def _clamp_time_range(start, duration, bound_start=None, bound_end=None):
    """Keep a marker range inside ``[bound_start, bound_end]``.

    A range that is already inside the bounds is returned unchanged so frame
    counts are not rebuilt through binary floating point.
    """

    rate = getattr(start, "rate", None) or DEFAULT_FRAME_RATE
    start_seconds = _time_seconds(start)
    duration_seconds = _time_seconds(duration)
    lower = 0.0 if bound_start is None else _time_seconds(bound_start)
    upper = None if bound_end is None else _time_seconds(bound_end)
    inside = start_seconds >= lower - 1e-9 and duration_seconds >= -1e-9
    if inside and upper is not None:
        inside = start_seconds <= upper + 1e-9 and start_seconds + max(duration_seconds, 0.0) <= upper + 1e-9
    if inside and duration_seconds >= 0:
        return start, duration

    duration_seconds = max(0.0, duration_seconds)
    if start_seconds < lower:
        duration_seconds -= lower - start_seconds
        start_seconds = lower
    if duration_seconds < 0:
        duration_seconds = 0.0
    if upper is not None:
        if start_seconds > upper:
            start_seconds = upper
            duration_seconds = 0.0
        elif start_seconds + duration_seconds > upper:
            duration_seconds = max(0.0, upper - start_seconds)
    return (
        _seconds_to_rational_time(start_seconds, rate),
        _seconds_to_rational_time(duration_seconds, rate),
    )


_ChildRule = namedtuple("_ChildRule", "rank limit optional choices")


def _child_rules(model):
    """Compile an Expat content model into stable sort keys and occurrence limits.

    Sequence partitions have a defined order. A choice or a repeating group
    shares one position, so interleaved spine items and markers never move.
    """
    rules = {}

    def visit(node, position=(), repeat=False, grouped=False, optional=False, choices=()):
        kind, quantifier, name, children = node
        repeat = repeat or quantifier in (expat.model.XML_CQUANT_REP, expat.model.XML_CQUANT_PLUS)
        optional = optional or quantifier in (expat.model.XML_CQUANT_REP, expat.model.XML_CQUANT_OPT)
        if name:
            previous = rules.get(name, _ChildRule(position, 0, True, ()))
            limit = None if repeat or previous.limit is None else previous.limit + 1
            rules[name] = _ChildRule(previous.rank, limit, optional and previous.optional, choices)
        else:
            grouped = grouped or repeat or kind != expat.model.XML_CTYPE_SEQ
            for index, child in enumerate(children):
                branches = choices
                if kind == expat.model.XML_CTYPE_CHOICE and not repeat:
                    # A selected branch can itself repeat (e.g. event*).
                    branches += ((position, index),)
                visit(child, position if grouped else position + (index,), repeat, grouped, optional, branches)
    visit(model)
    return rules


_DtdRules = namedtuple("_DtdRules", "children attributes empty")


@lru_cache(maxsize=len(SUPPORTED_VERSIONS))
def _dtd_rules(version):
    """Read only the bundled DTD. Never resolve a document's external subset."""
    filename = "FCPXMLv{}.dtd".format(_validate_version(version).replace(".", "_"))
    path = Path(__file__).resolve().with_name("DTDs") / filename
    if not path.is_file():  # Source tree or editable installation.
        path = Path(__file__).resolve().parents[2] / "tests" / "sample_data" / "DTDs" / filename
    parser = expat.ParserCreate()
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_ALWAYS)
    subset = parser.ExternalEntityParserCreate(None)
    children = {}
    attributes = {}
    empty = set()

    def element_decl(tag, model):
        children[tag] = _child_rules(model)
        if model[0] == expat.model.XML_CTYPE_EMPTY:
            empty.add(tag)

    def attribute_decl(tag, key, kind, default, required):
        choices = frozenset(kind[1:-1].split("|")) if kind.startswith("(") else None
        attributes.setdefault(tag, {})[key] = (choices, default, required)

    subset.ElementDeclHandler = element_decl
    subset.AttlistDeclHandler = attribute_decl
    subset.Parse(path.read_bytes(), True)
    return _DtdRules(children, attributes, empty)


def _allowed_format_attrs(version):
    return set(_dtd_rules(version).attributes["format"])


def _reorder_fcpx_children(element, version):
    children = _dtd_rules(version).children
    for node in element.iter():
        if len(node) >= 2:
            ranks = children.get(node.tag, {})
            node[:] = sorted(node, key=lambda child: ranks.get(child.tag, ((999,), None))[0])


def _asset_clip_has_av(attrs, asset):
    return (attrs.get("srcEnable", "all") == "all"
            and asset.get("hasVideo") == "1" and asset.get("hasAudio") == "1")


def _normalize_document(root, version):
    """Apply the target declarations to authored and opaque XML alike."""
    models, attributes, empty = _dtd_rules(version)
    assets = {node.get("id"): node for node in root.iter("asset")}

    def normalize(node, optional=False):
        tag = node.tag
        allowed = attributes.get(tag, {})
        if tag == "timept":
            node.attrib.setdefault("interp", "smooth2" if "smooth2" in allowed["interp"][0] else "smooth")
        if tag == "text" and "text-style" not in models[tag]:
            node.text = "".join(node.itertext())
            node[:] = []
        for key, value in list(node.attrib.items()):
            if key not in allowed:
                del node.attrib[key]
                continue
            choices, default, required = allowed[key]
            if choices and value not in choices:
                if key == "interp" and "smooth" in choices:
                    node.set(key, "smooth")
                elif key == "frameSampling" and value.startswith("optical-flow") and "optical-flow" in choices:
                    node.set(key, "optical-flow")
                elif required and default is None:
                    if optional:
                        return False
                    raise ValueError(f"Invalid {tag}/@{key} for FCPXML {version}: {value!r}")
                else:
                    del node.attrib[key]

        if tag == "live-drawing":
            # This host cannot own a tracker. Do not let a copied adjustment
            # bind to a shape on another clip that happens to share its ID.
            for descendant in node.iter():
                descendant.attrib.pop("tracking", None)
        rules = models[tag]
        counts = {}
        selected = {}
        kept = []
        for child in node:
            if child.tag == "asset-clip" and "asset-clip" not in rules and "clip" in rules:
                ref = child.get("ref")
                asset = assets.get(ref)
                child.tag = "clip"
                child.attrib.setdefault("duration", asset.get("duration", "0s") if asset is not None else "0s")
                audio = child.get("srcEnable") == "audio" or (
                    asset is not None and asset.get("hasAudio") == "1" and asset.get("hasVideo") != "1"
                )
                component_attrs = {"ref": ref, "duration": child.get("duration")}
                child.insert(0, ElementTree.Element("audio" if audio else "video", component_attrs))
                if asset is not None and _asset_clip_has_av(child.attrib, asset):
                    child.insert(1, ElementTree.Element("audio", component_attrs))
                if child.get("srcEnable") == "video":
                    child.attrib.pop("audioStart", None)
                    child.attrib.pop("audioDuration", None)
            if child.tag in {"filter-video", "filter-audio"} and "filter" in rules:
                child.tag = "filter"
            if child.tag not in rules:
                continue
            rule = rules[child.tag]
            count = counts.get(child.tag, 0)
            if rule.limit is not None and count >= rule.limit:
                continue
            if any(selected.get(group, branch) != branch for group, branch in rule.choices):
                continue
            if not normalize(child, rule.optional):
                continue
            counts[child.tag] = count + 1
            selected.update(rule.choices)
            kept.append(child)
        node[:] = kept
        # Removing the final child can leave indentation behind, which
        # counts as character content even in an EMPTY declaration.
        if tag in empty and node.text and not node.text.strip():
            node.text = None
        return True

    normalize(root)
    _reorder_fcpx_children(root, version)


def _indent_xml(element, level=0, indent="    "):
    """Indent XML in place without injecting whitespace inside <text> blocks."""

    if element.tag == "text":
        return
    children = list(element)
    if not children:
        if level and (not element.tail or not element.tail.strip()):
            element.tail = "\n" + level * indent
        return
    if not element.text or not element.text.strip():
        element.text = "\n" + (level + 1) * indent
    for index, child in enumerate(children):
        _indent_xml(child, level + 1, indent)
        if not child.tail or not child.tail.strip():
            next_level = level if index == len(children) - 1 else level + 1
            child.tail = "\n" + next_level * indent
    if level == 0:
        element.tail = None


def _remap_resource_refs(element, id_map):
    if not id_map:
        return
    for node in element.iter():
        for attr in ("ref", "format", "dataLocator"):
            if attr == "ref" and node.tag == "text-style":
                continue
            val = node.get(attr)
            if val in id_map:
                node.set(attr, id_map[val])


def _resource_signature(element):
    return (
        element.tag,
        tuple(sorted((k, v) for k, v in element.attrib.items() if k != "id")),
        tuple(_raw_xml(child) for child in element),
    )


def _safe_item_duration(item):
    try:
        return item.duration()
    except (otio.exceptions.CannotComputeAvailableRangeError, ValueError):
        sr = getattr(item, "source_range", None)
        if sr is not None:
            return sr.duration
        if isinstance(item, otio.schema.Track):
            children = [
                child
                for child in item
                if not isinstance(child, otio.schema.Transition)
            ]
            if not children:
                return otio.opentime.RationalTime(0, DEFAULT_FRAME_RATE)
            durations = [_safe_item_duration(child) for child in children]
            rate = next(
                (dur.rate for dur in durations if dur.rate and dur.rate > 0),
                DEFAULT_FRAME_RATE,
            )
            total_seconds = sum(_rational_fraction(dur) for dur in durations)
            return otio.opentime.RationalTime(
                float(total_seconds * Fraction(str(rate))),
                rate,
            )
        if isinstance(item, otio.schema.Stack):
            children = list(item)
            if not children:
                return otio.opentime.RationalTime(0, DEFAULT_FRAME_RATE)
            durations = [_safe_item_duration(child) for child in children]
            return max(durations, key=_rational_fraction)
        return otio.opentime.RationalTime(0, DEFAULT_FRAME_RATE)


def _strip_primary_story_lanes(element):
    """Primary storyline items do not carry a lane. Connected items do."""

    for parent in element.iter():
        if parent.tag not in {"sequence", "sync-clip", "mc-angle"}:
            continue
        for child in parent:
            if child.tag != "spine":
                continue
            for story_item in child:
                story_item.attrib.pop("lane", None)


def _version_key(version):
    return tuple(int(part) for part in version.split("."))


def _validate_version(version):
    if version not in SUPPORTED_VERSIONS:
        raise ValueError(
            f"Unsupported FCPXML version '{version}'. Supported versions: "
            f"{', '.join(SUPPORTED_VERSIONS)}."
        )
    return version


def _version_at_least(version, minimum_version):
    return _version_key(version) >= _version_key(minimum_version)


def _version_at_most(version, maximum_version):
    return _version_key(version) <= _version_key(maximum_version)


def _package_info_path(package_path):
    if not package_path.exists():
        raise FileNotFoundError(f"FCPXML package does not exist: '{package_path}'.")
    if not package_path.is_dir():
        raise NotADirectoryError(
            f"FCPXML package path is not a directory: '{package_path}'."
        )

    info_path = package_path / FCPXMLD_INFO_FILENAME
    if not info_path.is_file():
        raise FileNotFoundError(
            f"FCPXML package is missing '{FCPXMLD_INFO_FILENAME}': '{package_path}'."
        )

    return info_path


def _readable_fcpx_path(filepath):
    path = Path(filepath)
    if path.is_dir() or path.suffix.lower() == ".fcpxmld":
        return _package_info_path(path)
    return path


def _media_path_for_probe(path):
    if not path:
        return ""
    value = str(path)
    lowered = value.lower()
    if lowered.startswith("file:"):
        raw = value[5:]
        if raw.startswith("//"):
            rest = raw[2:]
            if rest.startswith("/"):
                local = rest
            else:
                slash = rest.find("/")
                local = rest[slash:] if slash >= 0 else ""
        else:
            local = raw if raw.startswith("/") else "/" + raw
        return unquote(local)
    return unquote(value)


def _probe_video_csv(path):
    """Return ffprobe ``widthxheight`` for ``path``, or an empty string."""

    local = _media_path_for_probe(path)
    if not local or not os.path.exists(local):
        return ""
    try:
        frame_size = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=height,width",
                "-of",
                "csv=s=x:p=0",
                local,
            ]
        ).decode("utf-8")
    except (subprocess.CalledProcessError, OSError):
        return ""
    frame_size = frame_size.strip()
    if not frame_size:
        return ""
    return frame_size.splitlines()[0].strip()


def _format_rate_label(frame_rate):
    matched = _match_frame_rate(frame_rate)
    if matched:
        return matched[1]
    try:
        numeric = float(frame_rate)
    except (TypeError, ValueError):
        return str(frame_rate)
    if numeric.is_integer():
        return str(int(numeric))
    return str(frame_rate)


def _format_name_from_csv(frame_rate, frame_size):
    width, height = _dimensions_from_csv(frame_size)
    if not width or not height:
        return ""
    name_size = f"{width}x{height}"
    if name_size == "1920x1080":
        name_size = "1080"
    return f"FFVideoFormat{name_size}p{_format_rate_label(frame_rate)}"


def _dimensions_from_csv(frame_size):
    if not frame_size or "x" not in frame_size:
        return "", ""
    width, height = frame_size.split("x", 1)
    width = width.strip()
    height_parts = height.strip().split()
    if not height_parts:
        return "", ""
    height = height_parts[0]
    if not width.isdigit() or not height.isdigit():
        return "", ""
    return width, height


def format_name(frame_rate, path):
    """Probe a path with ffprobe and build an FCP format name."""

    return _format_name_from_csv(frame_rate, _probe_video_csv(path))


def _nonnegative_fcpx_time(value):
    """Clamp a negative FCP time attribute to ``0s``."""

    if value is None:
        return "0s"
    text = str(value)
    try:
        if _to_fraction_seconds(text) < 0:
            return "0s"
    except (ValueError, ZeroDivisionError, IndexError):
        return text
    return text


def _signed_fraction_to_fcpx_time(value):
    if value is None or value == 0:
        return "0s"
    sign = "-" if value < 0 else ""
    return sign + _fraction_to_fcpx_time(abs(value))


def _fraction_to_fcpx_time(value):
    if value is None or value <= 0:
        return "0s"
    if isinstance(value, Fraction) and value.denominator <= 2147483647:
        result = value
    else:
        result = Fraction(value).limit_denominator(2147483647)
    if result.denominator == 1:
        return f"{int(result.numerator)}s"
    return f"{int(result.numerator)}/{int(result.denominator)}s"


def _to_fraction_seconds(value):
    if value is None:
        return Fraction(0, 1)
    if isinstance(value, Fraction):
        return value
    if isinstance(value, (int, float)):
        return Fraction(value).limit_denominator()
    text = str(value).strip()
    if not text or text == "0s":
        return Fraction(0, 1)
    if text.endswith("s"):
        text = text[:-1].strip()
    if "/" in text:
        numerator, denominator = text.split("/", 1)
        return Fraction(numerator) / Fraction(denominator)
    return Fraction(text)


def to_rational_time(rational_number, fps):
    """Convert an FCP time string into an OTIO RationalTime."""

    rate = float(fps or DEFAULT_FRAME_RATE)
    if not math.isfinite(rate) or rate <= 0:
        rate = DEFAULT_FRAME_RATE
    frames = float(_to_fraction_seconds(rational_number) * Fraction(str(rate)))
    return otio.opentime.RationalTime(frames, rate)


def from_rational_time(rational_time):
    """Convert an OTIO RationalTime into an FCP time string."""

    return _signed_fraction_to_fcpx_time(_rational_fraction(rational_time))


def _lane(element):
    try:
        return int(element.get("lane", "0"))
    except ValueError as exc:
        raise ValueError(f"Invalid {element.tag}/@lane: {element.get('lane')!r}") from exc


def _seconds(element, attr, default="0s"):
    try:
        return _to_fraction_seconds(element.get(attr, default))
    except (ZeroDivisionError, ValueError) as exc:
        raise ValueError(f"Invalid {element.tag}/@{attr}: {element.get(attr)!r}") from exc


def _contained_media(element):
    # Detached audio can live inside an unlaned gap, on its own local lane.
    for tag in ("video", "audio"):
        for child in element.findall(tag):
            if not _lane(child) and child.get("ref"):
                return child
    for gap in element.findall("gap"):
        if not _lane(gap):
            for child in gap:
                if child.tag in ("audio", "video") and child.get("ref"):
                    return child
    return None


def _original_media(asset):
    reps = asset.findall("media-rep")
    return next((rep for rep in reps if rep.get("kind", "original-media") == "original-media"),
                reps[0] if reps else None)


def _filter_data(element):
    return [{"attrs": dict(child.attrib), "text": child.text or ""} for child in element.findall("data")]


def _time_range_from_values(start_value, duration_value, rate):
    return otio.opentime.TimeRange(
        start_time=to_rational_time(start_value, rate),
        duration=to_rational_time(duration_value, rate),
    )


def _raw_xml(element):
    return ElementTree.tostring(element, encoding="unicode")


def _append_raw_xml(parent, raw_xml_strings):
    for raw_xml in raw_xml_strings or []:
        parent.append(ElementTree.fromstring(raw_xml))


def _with_attrs(tag, attrs=None):
    return ElementTree.Element(tag, {k: v for k, v in (attrs or {}).items() if v != ""})


def _find_child_by_attr(parent, attr_name, value, tag=None):
    if parent is None or not value:
        return None
    for child in parent:
        if tag is not None and child.tag != tag:
            continue
        if child.get(attr_name) == value:
            return child
    return None


def _parse_text_rate_from_name(name):
    if not name:
        return None
    match = FORMAT_RATE_RE.search(name)
    if not match:
        return None
    scan, token = match.groups()
    rate = _FORMAT_NAME_RATE_TOKENS.get(token, float(token))
    return rate / 2 if scan == "i" else rate


def _frame_rate_from_format_element(format_element, fallback=DEFAULT_FRAME_RATE):
    if format_element is None:
        return fallback
    frame_duration = format_element.get("frameDuration")
    if frame_duration:
        try:
            duration = _to_fraction_seconds(frame_duration)
            if duration > 0:
                return float(Fraction(1, 1) / duration)
        except (ValueError, ZeroDivisionError):
            pass
    return _parse_text_rate_from_name(format_element.get("name")) or fallback


def _params_payload(element):
    params = element.findall("./param")
    payload = {"params": [dict(param.attrib) for param in params]}
    if any(len(param) > 0 for param in params):
        payload["params_xml"] = [_raw_xml(param) for param in params]
    return payload


class _ResourceIndex:
    def __init__(self, resources_element):
        self.resources_element = resources_element
        self.formats = {}
        self.assets = {}
        self.effects = {}
        self.media = {}
        self.locators = {}
        if resources_element is None:
            return
        for child in resources_element:
            child_id = child.get("id")
            if not child_id:
                continue
            if child.tag == "format":
                self.formats[child_id] = child
            elif child.tag == "asset":
                self.assets[child_id] = child
            elif child.tag == "effect":
                self.effects[child_id] = child
            elif child.tag == "media":
                self.media[child_id] = child
            elif child.tag == "locator":
                self.locators[child_id] = child

    def format_rate(self, format_id, fallback=DEFAULT_FRAME_RATE):
        if not format_id:
            return fallback
        return _frame_rate_from_format_element(self.formats.get(format_id), fallback=fallback)

    def format_attrs(self, format_id):
        format_element = self.formats.get(format_id)
        if format_element is None:
            return {}
        return dict(format_element.attrib)

    def asset_source(self, asset_element):
        source = asset_element.get("src")
        if source:
            return source
        original_media = _original_media(asset_element)
        if original_media is None:
            return ""
        return original_media.get("src", "")


class FcpxXml:
    """Convert FCPXML into OTIO."""

    def __init__(self, xml_string):
        self.fcpx_xml = ElementTree.fromstring(xml_string)
        self.version = _validate_version(
            self.fcpx_xml.get("version") or SUPPORTED_WRITE_VERSION
        )
        self.child_parent_map = {child: parent for parent in self.fcpx_xml.iter() for child in parent}
        self._expanding_media = set()
        resources_element = self.fcpx_xml.find("./resources")
        if resources_element is None:
            project_element = self.fcpx_xml.find("./project")
            if project_element is not None:
                resources_element = project_element.find("./resources")
        self.resources = _ResourceIndex(resources_element)

    def to_otio(self):
        library_element = self.fcpx_xml.find("./library")
        if library_element is not None:
            return self._from_library(library_element)
        root_events = self.fcpx_xml.findall("./event")
        if root_events:
            if len(root_events) == 1:
                return self._from_event(root_events[0])
            container = otio.schema.SerializableCollection()
            container.metadata.setdefault(META_NAMESPACE, {})["events_root"] = {}
            for event in root_events:
                container.append(self._from_event(event))
            return container
        content_items = [
            child
            for child in self.fcpx_xml
            if child.tag not in {"resources", "import-options"}
        ]
        if len(content_items) == 1 and content_items[0].tag == "project":
            return self._from_project(content_items[0])
        return self._from_collection_items(self.fcpx_xml)

    def _from_library(self, library_element):
        container = otio.schema.SerializableCollection(
            name=library_element.get("location", "")
        )
        container.metadata.setdefault(META_NAMESPACE, {})["library"] = {
            "attrs": dict(library_element.attrib),
            "raw_items": [
                _raw_xml(child)
                for child in library_element
                if child.tag != "event"
            ],
        }
        for event_element in library_element.findall("./event"):
            container.append(self._from_event(event_element))
        return container

    def _from_event(self, event_element):
        container = otio.schema.SerializableCollection(
            name=event_element.get("name", "")
        )
        container.metadata.setdefault(META_NAMESPACE, {})["event"] = {
            "attrs": dict(event_element.attrib),
            "raw_items": [],
        }
        for child in event_element:
            if child.tag == "project":
                container.append(self._from_project(child))
                continue
            if child.tag in STORY_ITEM_TAGS:
                container.append(self._parse_collection_item(child, None))
                continue
            container.metadata[META_NAMESPACE]["event"]["raw_items"].append(_raw_xml(child))
        return container

    def _from_project(self, project_element):
        timeline = otio.schema.Timeline(name=project_element.get("name", ""))
        timeline.metadata.setdefault(META_NAMESPACE, {})["project"] = {
            "attrs": dict(project_element.attrib)
        }
        sequence_element = project_element.find("./sequence")
        if sequence_element is None:
            collection = self._from_collection_items(project_element)
            collection.name = timeline.name
            collection.metadata[META_NAMESPACE] = {"project": {"attrs": dict(project_element.attrib)}}
            return collection
        timeline.metadata[META_NAMESPACE]["sequence"] = {
            "imported": True,
            "attrs": dict(sequence_element.attrib),
            "format": self.resources.format_attrs(sequence_element.get("format")),
        }
        tc_start = _seconds(sequence_element, "tcStart")
        if tc_start:
            seq_rate = self.resources.format_rate(sequence_element.get("format"))
            timeline.global_start_time = to_rational_time(tc_start, seq_rate)
        timeline.tracks = self._sequence_to_stack(sequence_element, tc_start=tc_start)
        return timeline

    def _from_collection_items(self, parent_element):
        collection = otio.schema.SerializableCollection()
        for child in parent_element:
            if child.tag in {"resources", "import-options"}:
                continue
            if child.tag == "project":
                collection.append(self._from_project(child))
                continue
            if child.tag in STORY_ITEM_TAGS:
                collection.append(self._parse_collection_item(child, None))
                continue
        return collection

    def _sequence_to_stack(self, sequence_element, name="", source_range=None, tc_start=None):
        stack = otio.schema.Stack(name=name, source_range=source_range)
        stack.metadata.setdefault(META_NAMESPACE, {})["sequence"] = {
            "attrs": dict(sequence_element.attrib),
            "format": self.resources.format_attrs(sequence_element.get("format")),
        }
        spine_element = sequence_element.find("./spine")
        if spine_element is None:
            return stack

        if tc_start is None:
            tc_start = _seconds(sequence_element, "tcStart")
        if "duration" in sequence_element.attrib:
            _seconds(sequence_element, "duration")
        items = []
        self._collect_story_items(spine_element, sequence_element.get("format"), items, origin=tc_start)
        primary = [entry["offset"] for entry in items if not entry["lane"] and not entry["transition"]]
        shift = tc_start if primary and min(primary) >= tc_start else Fraction(0)
        for entry in items:
            entry["offset"] -= shift

        lanes = sorted({entry["lane"] for entry in items}, key=lambda lane: (lane < 0, abs(lane)))
        for lane in lanes:
            lane_items = [entry for entry in items if entry["lane"] == lane]
            for group in self._pack_lane(lane_items):
                track = otio.schema.Track(name=str(lane), kind=self._track_kind(group))
                track.metadata[META_NAMESPACE] = {"lane": lane}
                cursor = Fraction(0)
                for entry in group:
                    item = entry["composable"]
                    diff = entry["offset"] - cursor
                    if diff > 0:
                        track.append(otio.schema.Gap(duration=to_rational_time(diff, entry["rate"])))
                        cursor += diff
                    track.append(item)
                    cursor += entry["duration"]
                stack.append(track)
        return stack

    def _pack_lane(self, items):
        """Colour intervals by start time, treating each spine as one unit.

        Lane numbers identify positions relative to a parent. Independent
        anchors with the same number may overlap anywhere in the sequence.
        """
        units = {}
        for entry in items:
            units.setdefault(entry["unit"], []).append(entry)
        # Classify entire units so gaps and transitions stay with their media.
        # A title and an audio clip may use the same (even negative) lane.
        buckets = {otio.schema.TrackKind.Video: [], otio.schema.TrackKind.Audio: []}
        for unit in units.values():
            buckets[self._track_kind(unit)].append(unit)
        for bucket in buckets.values():
            tracks = []
            ends = []
            for unit in sorted(bucket, key=lambda group: group[0]["offset"]):
                start = unit[0]["offset"]
                for index, end in enumerate(ends):
                    # Packing across an edge fade turns it into a crossfade.
                    if end < start or (end == start and not tracks[index][-1]["transition"]
                                       and not unit[0]["transition"]):
                        break
                else:
                    index = len(tracks)
                    tracks.append([])
                    ends.append(start)
                if tracks[index] and ends[index] == start:
                    # Preserve the cut between independent connected storylines
                    # even when no OTIO gap separates them.
                    unit[0]["composable"].metadata[META_NAMESPACE]["new_anchor"] = True
                tracks[index].extend(unit)
                ends[index] = max(entry["offset"] + entry["duration"] for entry in unit)
            yield from tracks

    def _element_duration_seconds(self, element):
        if element.tag == "audition":
            active = next((child for child in element if child.tag in TIMELINE_ITEM_TAGS), None)
            if active is not None:
                return self._element_duration_seconds(active)
        if element.tag == "asset-clip" and "duration" not in element.attrib:
            asset = self.resources.assets.get(element.get("ref"))
            if asset is not None:
                return _seconds(asset, "duration")
        return _seconds(element, "duration")

    def _collect_story_items(self, parent, default_format_id, items, origin, in_spine=True):
        # All arithmetic stays in sequence seconds. A connected spine has a
        # local zero, while a direct anchor is relative to its parent's start.
        cursor = origin
        children = [child for child in parent if child.tag in STORY_ITEM_TAGS or child.tag == "spine"]
        for index, child in enumerate(children):
            if not in_spine and not _lane(child):
                continue
            if child.tag == "spine":
                self._collect_story_items(child, default_format_id, items, origin + _seconds(child, "offset"))
                continue
            lane = _lane(parent) if in_spine and _lane(parent) else _lane(child)
            transition = child.tag == "transition"
            rate = self._format_rate_for_element(child, default_format_id)
            duration = self._element_duration_seconds(child)
            local_zero = origin if not in_spine or _lane(parent) else Fraction(0)
            offset = local_zero + _seconds(child, "offset") if "offset" in child.attrib else cursor
            if transition:
                if not in_spine:
                    continue
                # OTIO places a transition at a cut, not at the beginning
                # of its overlap. Leading transitions have no incoming media.
                if index == 0 and len(children) > 1:
                    following = children[1]
                    if "offset" in following.attrib:
                        cursor = local_zero + _seconds(following, "offset")
                item = self._build_transition(child, default_format_id)
                if index == 0:
                    incoming = Fraction(0)
                elif "offset" in child.attrib and 0 < cursor - offset <= duration:
                    incoming = cursor - offset
                else:
                    incoming = duration / 2
                item.in_offset = to_rational_time(incoming, rate)
                item.out_offset = to_rational_time(duration - incoming, rate)
                offset = cursor
                duration = Fraction(0)
            else:
                item = self._build_story_item(child, default_format_id)
                if in_spine:
                    cursor = offset + duration
            items.append({
                "lane": lane,
                "unit": parent if in_spine else child,
                "offset": offset,
                "duration": duration,
                "rate": rate,
                "composable": item,
                "audio_only": self._audio_only(child),
                "transition": transition,
            })
            active = child
            if child.tag == "audition":
                active = next((take for take in child if take.tag in TIMELINE_ITEM_TAGS), None)
            if active is not None and active.tag in TIMELINE_ITEM_TAGS - {"sync-clip"}:
                self._collect_story_items(
                    active, default_format_id, items, offset - _seconds(active, "start"), in_spine=False
                )

    def _build_story_item(self, element, default_format_id):
        if element.tag == "gap":
            gap = otio.schema.Gap(
                source_range=self._time_range(
                    element,
                    self._format_rate_for_element(element, default_format_id),
                )
            )
            self._apply_common_metadata(gap, element, default_format_id)
            return gap

        if element.tag == "title":
            return self._build_title(element, default_format_id)

        if element.tag == "audition":
            return self._build_audition(element, default_format_id)

        if element.tag == "mc-clip":
            return self._build_mc_clip(element, default_format_id)

        if element.tag == "ref-clip":
            return self._build_ref_clip(element, default_format_id)

        if element.tag == "sync-clip":
            return self._build_sync_clip(element, default_format_id)

        source_range = self._time_range(
            element,
            self._format_rate_for_element(element, default_format_id),
        )
        clip = otio.schema.Clip(
            name=element.get("name", ""),
            media_reference=self._media_reference_for_element(element, default_format_id),
            source_range=source_range,
        )
        self._apply_common_metadata(clip, element, default_format_id)
        return clip

    def _build_audition(self, element, default_format_id):
        alternatives = [
            child
            for child in list(element)
            if child.tag in STORY_ITEM_TAGS and child.tag != "transition"
        ]
        if not alternatives:
            clip = otio.schema.Clip(
                name=element.get("name", ""),
                media_reference=otio.schema.MissingReference(),
                source_range=self._time_range(
                    element,
                    self._format_rate_for_element(element, default_format_id),
                ),
            )
            clip.metadata.setdefault(META_NAMESPACE, {})["audition"] = {
                "attrs": dict(element.attrib),
                "alternatives_xml": [],
            }
            self._apply_common_metadata(clip, element, default_format_id)
            return clip

        active_element = alternatives[0]
        active_item = self._build_story_item(active_element, default_format_id)
        active_item.metadata.setdefault(META_NAMESPACE, {})["audition"] = {
            "attrs": dict(element.attrib),
            "alternatives_xml": [_raw_xml(child) for child in alternatives[1:]],
            "resource_xml": self._resource_xml_for_elements(alternatives[1:]),
        }
        return active_item

    def _build_mc_clip(self, element, default_format_id):
        clip = otio.schema.Clip(
            name=element.get("name", ""),
            media_reference=otio.schema.MissingReference(),
            source_range=self._time_range(
                element,
                self._format_rate_for_element(element, default_format_id),
            ),
        )
        fcpx_meta = clip.metadata.setdefault(META_NAMESPACE, {})
        fcpx_meta["mc_clip"] = {
            "attrs": dict(element.attrib),
            "mc_source_xml": [
                _raw_xml(child) for child in element if child.tag == "mc-source"
            ],
        }
        fcpx_meta["mc_source_xml"] = list(fcpx_meta["mc_clip"]["mc_source_xml"])
        media_ref = ElementTree.Element("mc-clip", dict(element.attrib))
        fcpx_meta["mc_clip"]["resource_xml"] = self._resource_xml_for_elements(
            [media_ref] + element.findall("mc-source")
        )
        fcpx_meta["resource_xml"] = list(fcpx_meta["mc_clip"]["resource_xml"])

        media_element = self.resources.media.get(element.get("ref", ""))
        if media_element is not None:
            fcpx_meta["media"] = {"attrs": dict(media_element.attrib)}
            sequence_element = media_element.find("./sequence")
            multicam_element = media_element.find("./multicam")
            if sequence_element is not None:
                fcpx_meta["media_sequence_xml"] = _raw_xml(sequence_element)
            if multicam_element is not None:
                fcpx_meta["multicam_xml"] = _raw_xml(multicam_element)

        self._apply_common_metadata(clip, element, default_format_id)
        return clip

    def _build_title(self, element, default_format_id):
        effect_element = self.resources.effects.get(element.get("ref", ""))
        parameters = {
            "text_xml": [
                _raw_xml(child) for child in element.findall("./text")
            ],
            "text_style_def_xml": [
                _raw_xml(child) for child in element.findall("./text-style-def")
            ],
            "param_xml": [
                _raw_xml(child) for child in element.findall("./param")
            ],
        }
        if effect_element is not None:
            parameters.update(
                {
                    "effect_name": effect_element.get("name", ""),
                    "effect_uid": effect_element.get("uid", ""),
                    "effect_src": effect_element.get("src", ""),
                }
            )
        generator = otio.schema.GeneratorReference(
            name=parameters.get("effect_name") or element.get("name", ""),
            generator_kind="fcpx.title",
            parameters=parameters,
            metadata={META_NAMESPACE: {"title_effect_ref": element.get("ref", "")}},
        )
        clip = otio.schema.Clip(
            name=element.get("name", ""),
            media_reference=generator,
            source_range=self._time_range(
                element,
                self._format_rate_for_element(element, default_format_id),
            ),
        )
        self._apply_common_metadata(clip, element, default_format_id)
        return clip

    def _build_ref_clip(self, element, default_format_id):
        media_element = self.resources.media.get(element.get("ref", ""))
        sequence_element = None if media_element is None else media_element.find("./sequence")
        stack = otio.schema.Stack(
            name=element.get("name", ""),
            source_range=self._time_range(
                element,
                self._format_rate_for_element(element, default_format_id),
            ),
        )
        stack.metadata.setdefault(META_NAMESPACE, {})["container"] = "ref-clip"
        if media_element is not None:
            stack.metadata[META_NAMESPACE]["media"] = {"attrs": dict(media_element.attrib)}
        if sequence_element is not None:
            media_id = element.get("ref")
            if media_id in self._expanding_media:
                raise ValueError(f"Cyclic media reference in ref-clip: {media_id}")
            self._expanding_media.add(media_id)
            try:
                inner = self._sequence_to_stack(sequence_element, name=element.get("name", ""))
            finally:
                self._expanding_media.remove(media_id)
            for child in inner:
                stack.append(copy.deepcopy(child))
            stack.metadata[META_NAMESPACE]["sequence"] = copy.deepcopy(inner.metadata[META_NAMESPACE]["sequence"])
        self._apply_common_metadata(stack, element, default_format_id)
        return stack

    def _sync_child_extent(self, element):
        if element.tag != "spine":
            return self._element_duration_seconds(element)
        cursor = Fraction(0)
        for item in element:
            if item.tag in TIMELINE_ITEM_TAGS:
                cursor = _seconds(item, "offset", cursor) + self._element_duration_seconds(item)
        return cursor

    def _build_sync_clip(self, element, default_format_id):
        stack = otio.schema.Stack(
            name=element.get("name", ""),
            source_range=self._time_range(
                element,
                self._format_rate_for_element(element, default_format_id),
            ),
        )
        stack.metadata.setdefault(META_NAMESPACE, {})["container"] = "sync-clip"
        stack.metadata[META_NAMESPACE]["sync_clip"] = {"attrs": dict(element.attrib)}
        fake_sequence = _with_attrs(
            "sequence",
            {"format": element.get("format", default_format_id) or default_format_id},
        )
        copied_spine = ElementTree.SubElement(fake_sequence, "spine")
        anchors = []
        cursor = _seconds(element, "tcStart")
        origin = None
        for child in element:
            if child.tag not in STORY_ITEM_TAGS and child.tag != "spine":
                continue
            if _lane(child):
                anchors.append(copy.deepcopy(child))
                continue
            if child.tag == "spine":
                spine_origin = _seconds(child, "offset", cursor)
                if "offset" in child.attrib and not len(copied_spine):
                    origin = cursor
                cursor = spine_origin
            for original in (child if child.tag == "spine" else [child]):
                part = copy.deepcopy(original)
                if child.tag == "spine" and "offset" in child.attrib and "offset" in part.attrib:
                    part.set("offset", _signed_fraction_to_fcpx_time(spine_origin + _seconds(part, "offset")))
                if part.tag != "transition":
                    offset = _seconds(part, "offset", cursor)
                    part.set("offset", _signed_fraction_to_fcpx_time(offset))
                    cursor = offset + self._element_duration_seconds(part)
                copied_spine.append(part)

        targets = [child for child in copied_spine if child.tag != "transition"]
        if not targets and anchors:
            start = _seconds(element, "tcStart", _seconds(element, "start"))
            end = max(_seconds(child, "offset") + self._sync_child_extent(child) for child in anchors)
            targets.append(ElementTree.SubElement(copied_spine, "gap", {
                "offset": _signed_fraction_to_fcpx_time(start),
                "start": _signed_fraction_to_fcpx_time(start),
                "duration": _fraction_to_fcpx_time(end - start),
            }))
        for child in anchors:
            offset = _seconds(child, "offset")
            target = next((part for part in targets if _seconds(part, "offset") <= offset
                           < _seconds(part, "offset") + self._element_duration_seconds(part)), targets[0])
            local = offset - _seconds(target, "offset") + _seconds(target, "start")
            child.set("offset", _signed_fraction_to_fcpx_time(local))
            target.append(child)
        if targets:
            if origin is None:
                origin = _seconds(element, "tcStart", min(_seconds(part, "offset") for part in targets))
            fake_sequence.set("tcStart", _signed_fraction_to_fcpx_time(origin))

        temp_map = {
            child: parent
            for parent in fake_sequence.iter()
            for child in parent
        }
        self.child_parent_map.update(temp_map)
        try:
            inner = self._sequence_to_stack(
                fake_sequence,
                name=element.get("name", ""),
                source_range=stack.source_range,
            )
        finally:
            for key in temp_map:
                self.child_parent_map.pop(key, None)

        for child in inner:
            stack.append(copy.deepcopy(child))
        for effect in inner.effects:
            stack.effects.append(copy.deepcopy(effect))
        if inner.metadata.get(META_NAMESPACE, {}).get("sequence"):
            stack.metadata[META_NAMESPACE]["sequence"] = copy.deepcopy(
                inner.metadata[META_NAMESPACE]["sequence"]
            )
        self._apply_common_metadata(stack, element, default_format_id)
        return stack

    def _build_transition(self, element, default_format_id):
        rate = self._format_rate_for_element(element, default_format_id)
        duration = to_rational_time(element.get("duration"), rate)
        half_duration = otio.opentime.RationalTime(duration.value / 2.0, duration.rate)
        transition_type = otio.schema.TransitionTypes.Custom
        filter_video = element.find("./filter-video")
        if filter_video is not None:
            fv_resource = self.resources.effects.get(filter_video.get("ref", ""))
            if "Dissolve" in filter_video.get("name", "") or (
                fv_resource is not None and fv_resource.get("uid") == _DISSOLVE_EFFECT_UID
            ):
                transition_type = otio.schema.TransitionTypes.SMPTE_Dissolve
        elif element.get("ref"):
            resource = self.resources.effects.get(element.get("ref", ""))
            if resource is not None and (
                "Dissolve" in resource.get("name", "")
                or resource.get("uid") == _DISSOLVE_EFFECT_UID
            ):
                transition_type = otio.schema.TransitionTypes.SMPTE_Dissolve
        transition = otio.schema.Transition(
            name=element.get("name", ""),
            transition_type=transition_type,
            in_offset=half_duration,
            out_offset=half_duration,
            metadata={META_NAMESPACE: {"transition": {"attrs": dict(element.attrib)}}},
        )
        payload = self._extract_fcpx_payload(element)
        payload["marker_xml"] = [_raw_xml(child) for child in element
                                 if child.tag in MARKER_TAGS or child.tag == "metadata"]
        transition.metadata[META_NAMESPACE]["transition"].update(payload)
        transition.metadata[META_NAMESPACE].update(payload)
        return transition

    def _apply_common_metadata(self, item, element, default_format_id):
        fcpx_meta = item.metadata.setdefault(META_NAMESPACE, {})
        fcpx_meta.setdefault("story", {})
        fcpx_meta["story"]["tag"] = element.tag
        story = fcpx_meta["story"]
        story["attrs"] = dict(element.attrib)
        if element.tag in {"clip", "audio", "video", "asset-clip"}:
            story["audio_only"] = self._audio_only(element)
        if element.tag == "clip":
            # OTIO has one active reference. Retain the component tree (and
            # dependencies other than that reference) for split edits, channel
            # routing, and locally nested detached audio.
            components = [child for child in element if child.tag in {"video", "audio", "gap"} and not _lane(child)]
            if components:
                primary_ref = self._reference_id_for_story(element)
                story["component_ref"] = primary_ref
                story["components"] = [_raw_xml(child) for child in components]
                story["dependencies"] = self._resource_xml_for_elements(components, exclude_ref=primary_ref)
        captions = element.findall("caption")
        if captions:
            fcpx_meta["captions"] = [_raw_xml(child) for child in captions]
        if element.tag == "live-drawing":
            param_nodes = element.findall("./param")
            if param_nodes:
                fcpx_meta["story"]["param_xml"] = [
                    _raw_xml(param) for param in param_nodes
                ]

        if element.get("enabled", "1") == "0":
            item.enabled = False

        note = element.find("./note")
        if note is not None and note.text:
            fcpx_meta["note"] = note.text

        metadata_entries = self._metadata_entries(element.find("./metadata"))
        if metadata_entries:
            fcpx_meta["metadata"] = metadata_entries

        keywords = [dict(keyword.attrib) for keyword in element.findall("./keyword")]
        if keywords:
            fcpx_meta["keywords"] = keywords

        ratings = [dict(rating.attrib) for rating in element.findall("./rating")]
        if ratings:
            fcpx_meta["ratings"] = ratings

        raw_marker_items = [
            _raw_xml(child)
            for child in element
            if child.tag in {"chapter-marker", "analysis-marker", "hidden-clip-marker"}
        ]
        if raw_marker_items:
            fcpx_meta["raw_marker_items"] = raw_marker_items

        for marker in element.findall("./marker"):
            item.markers.append(self._marker(marker, default_format_id))

        raw_audio_channel_source = [
            _raw_xml(child)
            for child in element
            if child.tag == "audio-channel-source"
        ]
        if raw_audio_channel_source:
            fcpx_meta["audio_channel_source_xml"] = raw_audio_channel_source

        raw_audio_role_source = [
            _raw_xml(child)
            for child in element
            if child.tag == "audio-role-source"
        ]
        if raw_audio_role_source:
            fcpx_meta["audio_role_source_xml"] = raw_audio_role_source

        legacy_audio_source = [
            _raw_xml(child)
            for child in element
            if child.tag in {"audio-source", "audio-aux-source"}
        ]
        if legacy_audio_source:
            fcpx_meta["legacy_audio_source_xml"] = legacy_audio_source

        raw_sync_source = [
            _raw_xml(child)
            for child in element
            if child.tag == "sync-source"
        ]
        if raw_sync_source:
            fcpx_meta["sync_source_xml"] = raw_sync_source

        audio_source_resources = {}
        for tag in ("audio-channel-source", "audio-role-source", "sync-source"):
            for src_el in element.findall(f"./{tag}"):
                for fa in src_el.findall(".//filter-audio"):
                    ref = fa.get("ref", "")
                    res = self.resources.effects.get(ref)
                    if ref and res is not None:
                        audio_source_resources[ref] = dict(res.attrib)
        if audio_source_resources:
            fcpx_meta["audio_source_resources"] = audio_source_resources

        effects, extra_meta = self._effects_for_element(element, default_format_id)
        item.effects.extend(effects)
        fcpx_meta.update(extra_meta)

    def _effects_for_element(self, element, default_format_id):
        effects = []
        extra_meta = {}
        sequence_rate = self._sequence_rate_for_element(element, default_format_id)

        conform_rate_element = element.find("./conform-rate")
        if conform_rate_element is not None:
            conform_attrs = dict(conform_rate_element.attrib)
            extra_meta["conform_rate"] = conform_attrs
            src_frame_rate = conform_attrs.get("srcFrameRate")
            if src_frame_rate and conform_attrs.get("scaleEnabled", "1") != "0":
                try:
                    src_rate = float(src_frame_rate)
                except (TypeError, ValueError):
                    src_rate = 0.0
                if math.isfinite(src_rate) and src_rate > 0:
                    effects.append(
                        otio.schema.LinearTimeWarp(
                            name="conform-rate",
                            time_scalar=sequence_rate / src_rate,
                            metadata={META_NAMESPACE: {"conform_rate": conform_attrs,
                                                       "imported_scalar": sequence_rate / src_rate}},
                        )
                    )

        time_map_element = element.find("./timeMap")
        if time_map_element is not None:
            time_map_payload = {
                "attrs": dict(time_map_element.attrib),
                "points": [dict(point.attrib) for point in time_map_element.findall("./timept")],
            }
            parsed = self._time_effect_from_time_map(time_map_payload)
            if parsed is not None:
                effects.append(parsed)
            else:
                extra_meta["time_map"] = time_map_payload

        for child in list(element):
            if child.tag in {"filter", "object-tracker"} or child.tag.startswith(
                FILTER_TAG_PREFIXES
            ):
                if child.tag in {"conform-rate", "timeMap"}:
                    continue
                effect = self._effect_from_xml(child)
                if effect is not None:
                    effects.append(effect)
        return effects, extra_meta

    def _time_effect_from_time_map(self, payload):
        points = payload.get("points") or []
        if len(points) < 2:
            return None
        try:
            first_time = _to_fraction_seconds(points[0]["time"])
            last_time = _to_fraction_seconds(points[-1]["time"])
            first_value = _to_fraction_seconds(points[0]["value"])
            last_value = _to_fraction_seconds(points[-1]["value"])
        except (KeyError, ZeroDivisionError, ValueError):
            return None

        adjusted_duration = last_time - first_time
        source_duration = last_value - first_value
        if adjusted_duration == 0:
            return None
        if source_duration == 0:
            try:
                values = [_to_fraction_seconds(point["value"]) for point in points]
            except (KeyError, ZeroDivisionError, ValueError):
                return None
            if all(value == first_value for value in values):
                return otio.schema.FreezeFrame(
                    name="FreezeFrame",
                    metadata={META_NAMESPACE: {"time_map": payload}},
                )
            return None
        if len(points) != 2:
            return None
        scalar = float(source_duration / adjusted_duration)
        return otio.schema.LinearTimeWarp(
            name="LinearTimeWarp",
            time_scalar=scalar,
            metadata={META_NAMESPACE: {"time_map": payload, "imported_scalar": scalar}},
        )

    def _effect_from_xml(self, element):
        if element.tag in {"filter", "filter-video", "filter-audio"}:
            resource = self.resources.effects.get(element.get("ref", ""))
            effect_name = (
                resource.get("name")
                if resource is not None and resource.get("name")
                else element.get("name", "")
            )
            effect_meta = {
                "element": element.tag,
                "attrs": dict(element.attrib),
                **_params_payload(element),
                "resource": {} if resource is None else dict(resource.attrib),
            }
            effect_meta["data"] = _filter_data(element)
            return otio.schema.Effect(
                name=element.get("name", effect_name),
                effect_name=effect_name or element.tag,
                metadata={META_NAMESPACE: effect_meta},
            )

        if element.tag == "filter-video-mask":
            filter_resources = {}
            for fv in element.findall("./filter-video"):
                ref = fv.get("ref", "")
                res = self.resources.effects.get(ref)
                if ref and res is not None:
                    filter_resources[ref] = dict(res.attrib)
            return otio.schema.Effect(
                name=element.tag,
                effect_name=element.tag,
                metadata={
                    META_NAMESPACE: {
                        "element": element.tag,
                        "raw_xml": _raw_xml(element),
                        "filter_resources": filter_resources,
                    }
                },
            )

        if element.tag == "object-tracker":
            locator_resources = {}
            for shape in element.findall("./tracking-shape"):
                loc_id = shape.get("dataLocator", "")
                loc_el = self.resources.locators.get(loc_id)
                if loc_id and loc_el is not None:
                    locator_resources[loc_id] = _raw_xml(loc_el)
            return otio.schema.Effect(
                name=element.tag,
                effect_name=element.tag,
                metadata={
                    META_NAMESPACE: {
                        "element": element.tag,
                        "raw_xml": _raw_xml(element),
                        "locator_resources": locator_resources,
                    }
                },
            )

        if element.tag.startswith("adjust-"):
            locator = self.resources.locators.get(element.get("dataLocator"))
            return otio.schema.Effect(
                name=element.tag,
                effect_name=element.tag,
                metadata={
                    META_NAMESPACE: {
                        "element": element.tag,
                        "attrs": dict(element.attrib),
                        **_params_payload(element),
                        "locator_xml": _raw_xml(locator) if locator is not None else "",
                        "raw_children": [
                            _raw_xml(child) for child in list(element) if child.tag != "param"
                        ],
                    }
                },
            )
        return None

    def _extract_fcpx_payload(self, element):
        payload = {}
        if element.get("ref"):
            resource = self.resources.effects.get(element.get("ref", ""))
            payload["resource"] = {} if resource is None else dict(resource.attrib)
        for tag, key in (("filter-video", "filter_video"), ("filter-audio", "filter_audio")):
            filter_el = element.find(f"./{tag}")
            if filter_el is not None:
                resource = self.resources.effects.get(filter_el.get("ref", ""))
                entry = {
                    "name": filter_el.get("name", ""),
                    "attrs": dict(filter_el.attrib),
                    **_params_payload(filter_el),
                    "resource": {} if resource is None else dict(resource.attrib),
                }
                data_items = _filter_data(filter_el)
                if data_items:
                    entry["data"] = data_items
                payload[key] = entry
        return payload

    def _marker(self, element, default_format_id):
        if element.get("completed") == "1":
            color = otio.schema.MarkerColor.GREEN
        elif element.get("completed") == "0":
            color = otio.schema.MarkerColor.RED
        else:
            color = otio.schema.MarkerColor.PURPLE
        rate = self._sequence_rate_for_element(element, default_format_id)
        return otio.schema.Marker(
            name=element.get("value", ""),
            marked_range=_time_range_from_values(
                _seconds(element, "start"),
                _seconds(element, "duration"),
                rate,
            ),
            color=color,
            comment=element.get("note", ""),
            metadata={META_NAMESPACE: {"attrs": dict(element.attrib)}},
        )

    def _metadata_entries(self, metadata_element):
        if metadata_element is None:
            return []
        entries = []
        for md in metadata_element.findall("./md"):
            entry = dict(md.attrib)
            array = md.find("./array")
            if array is not None:
                entry["array"] = [
                    {
                        "tag": child.tag,
                        "text": child.text or "",
                        "attrs": dict(child.attrib),
                    }
                    for child in list(array)
                ]
            entries.append(entry)
        return entries

    def _media_reference_for_element(self, element, default_format_id):
        asset_id = self._reference_id_for_story(element)
        if not asset_id:
            return otio.schema.MissingReference()

        asset = self.resources.assets.get(asset_id)
        if asset is None:
            effect = self.resources.effects.get(asset_id)
            if effect is not None:
                param_parent = element
                if element.tag == "clip":
                    video_child = _contained_media(element)
                    if video_child is not None:
                        param_parent = video_child
                effect_name = effect.get("name", "")
                parameters = {
                    "effect_name": effect_name,
                    "effect_uid": effect.get("uid", ""),
                    "effect_src": effect.get("src", ""),
                    "param_xml": [
                        _raw_xml(param) for param in param_parent.findall("./param")
                    ],
                }
                return otio.schema.GeneratorReference(
                    name=effect_name or element.get("name", ""),
                    generator_kind="fcpx.generator",
                    parameters=parameters,
                )
            locator = self.resources.locators.get(asset_id)
            if locator is not None and locator.get("url"):
                return otio.schema.ExternalReference(
                    target_url=locator.get("url"),
                    metadata={
                        META_NAMESPACE: {
                            "locator": {
                                "attrs": dict(locator.attrib),
                                "raw_xml": _raw_xml(locator),
                            }
                        }
                    },
                )
            return otio.schema.MissingReference()

        source = self.resources.asset_source(asset)
        if not source:
            return otio.schema.MissingReference()

        format_id = asset.get("format", default_format_id)
        rate = self.resources.format_rate(format_id)
        media_reference = otio.schema.ExternalReference(
            target_url=source,
            available_range=_time_range_from_values(
                _seconds(asset, "start"),
                _seconds(asset, "duration"),
                rate,
            ),
            metadata={
                META_NAMESPACE: {
                    "asset": {
                        "attrs": dict(asset.attrib),
                        "format": self.resources.format_attrs(format_id),
                        "media_reps": [dict(rep.attrib) for rep in asset.findall("media-rep")],
                        "rep_bookmarks": [[_raw_xml(mark) for mark in rep.findall("bookmark")]
                                          for rep in asset.findall("media-rep")],
                        "bookmark_xml": [
                            _raw_xml(bookmark) for bookmark in asset.findall("./bookmark")
                        ],
                        "metadata": self._metadata_entries(asset.find("./metadata")),
                    }
                }
            },
        )

        top_level_asset_clip = self._top_level_asset_clip_by_ref(asset_id)
        if top_level_asset_clip is not None:
            media_reference.metadata[META_NAMESPACE]["asset_clip"] = self._collection_item_payload(
                top_level_asset_clip
            )
        return media_reference

    def _collection_item_payload(self, element):
        payload = {"attrs": dict(element.attrib)}
        note = element.find("./note")
        if note is not None and note.text:
            payload["note"] = note.text
        metadata_entries = self._metadata_entries(element.find("./metadata"))
        if metadata_entries:
            payload["metadata"] = metadata_entries
        keywords = [dict(keyword.attrib) for keyword in element.findall("./keyword")]
        if keywords:
            payload["keywords"] = keywords
        ratings = [dict(rating.attrib) for rating in element.findall("./rating")]
        if ratings:
            payload["ratings"] = ratings
        return payload

    def _resource_xml_for_elements(self, elements, exclude_ref=None):
        resource_xml = []
        seen_ids = set()
        visited_media_ids = set()

        def append_resource(resource_element):
            if resource_element is None:
                return
            resource_id = resource_element.get("id")
            if not resource_id or resource_id in seen_ids:
                return
            seen_ids.add(resource_id)
            resource_xml.append(_raw_xml(resource_element))

        def collect_resource_refs(element):
            if element.get("format"):
                append_resource(self.resources.formats.get(element.get("format")))

            if element.tag in {"asset-clip", "video", "audio"} and element.get("ref"):
                asset = self.resources.assets.get(element.get("ref"))
                if element.get("ref") != exclude_ref:
                    if asset is not None:
                        append_resource(asset)
                        if asset.get("format"):
                            append_resource(self.resources.formats.get(asset.get("format")))
                    else:
                        append_resource(self.resources.effects.get(element.get("ref")))
            elif element.tag == "clip":
                asset_id = self._reference_id_for_story(element)
                asset = self.resources.assets.get(asset_id or "")
                if asset is not None:
                    append_resource(asset)
                    if asset.get("format"):
                        append_resource(self.resources.formats.get(asset.get("format")))
                elif asset_id:
                    append_resource(self.resources.effects.get(asset_id))
            elif element.tag in {"live-drawing", "tracking-shape", "adjust-cinematic"} and element.get(
                "dataLocator"
            ):
                append_resource(self.resources.locators.get(element.get("dataLocator")))
            elif element.tag in {"ref-clip", "mc-clip"} and element.get("ref"):
                media_id = element.get("ref")
                media = self.resources.media.get(media_id)
                append_resource(media)
                if media is not None and media_id not in visited_media_ids:
                    visited_media_ids.add(media_id)
                    sequence = media.find("./sequence")
                    multicam = media.find("./multicam")
                    if sequence is not None and sequence.get("format"):
                        append_resource(self.resources.formats.get(sequence.get("format")))
                    if multicam is not None and multicam.get("format"):
                        append_resource(self.resources.formats.get(multicam.get("format")))
                    for child in media:
                        collect_resource_refs(child)

            if (
                element.tag in {"filter", "filter-video", "filter-audio", "transition", "title"}
                and element.get("ref")
            ):
                append_resource(self.resources.effects.get(element.get("ref")))

            for child in list(element):
                collect_resource_refs(child)

        for element in elements:
            collect_resource_refs(element)
        return resource_xml

    def _parse_collection_item(self, element, default_format_id):
        if element.tag == "transition":
            return self._build_transition(element, default_format_id)
        return self._build_story_item(element, default_format_id)

    def _top_level_asset_clip_by_ref(self, asset_id):
        parents = [
            self.fcpx_xml,
            *self.fcpx_xml.findall("./event"),
            *self.fcpx_xml.findall("./library/event"),
        ]
        for parent in parents:
            asset_clip = _find_child_by_attr(parent, "ref", asset_id, tag="asset-clip")
            if asset_clip is not None:
                return asset_clip
        return None

    def _reference_id_for_story(self, element):
        if element.tag in {"asset-clip", "video", "audio"}:
            return element.get("ref")
        if element.tag == "clip":
            child = _contained_media(element)
            if child is not None:
                return child.get("ref")
        if element.tag == "live-drawing":
            return element.get("dataLocator")
        return None

    def _time_range(self, element, rate):
        return _time_range_from_values(
            _seconds(element, "start"),
            self._element_duration_seconds(element),
            rate,
        )

    def _format_id_for_element(self, element, default_format_id):
        if element is None:
            return default_format_id
        if element.tag == "sequence":
            return element.get("format", default_format_id)
        if element.tag == "mc-clip":
            media = self.resources.media.get(element.get("ref", ""))
            if media is not None:
                multicam = media.find("./multicam")
                if multicam is not None:
                    return multicam.get("format", default_format_id)
                sequence = media.find("./sequence")
                if sequence is not None:
                    return sequence.get("format", default_format_id)
        if element.tag in {"video", "audio", "asset-clip"} and element.get("ref"):
            asset = self.resources.assets.get(element.get("ref"))
            if asset is not None:
                return asset.get("format", default_format_id)
        if element.tag == "clip":
            ref_id = self._reference_id_for_story(element)
            if ref_id:
                asset = self.resources.assets.get(ref_id)
                if asset is not None:
                    return asset.get("format", default_format_id)
        if element.tag == "ref-clip":
            media = self.resources.media.get(element.get("ref", ""))
            sequence = None if media is None else media.find("./sequence")
            if sequence is not None:
                return sequence.get("format", default_format_id)
        return element.get("format", default_format_id)

    def _format_rate_for_element(self, element, default_format_id):
        return self.resources.format_rate(
            self._format_id_for_element(element, default_format_id),
            fallback=DEFAULT_FRAME_RATE,
        )

    def _sequence_rate_for_element(self, element, default_format_id):
        current = element
        while current is not None and current.tag != "sequence":
            current = self.child_parent_map.get(current)
        if current is not None:
            return self.resources.format_rate(current.get("format"), DEFAULT_FRAME_RATE)
        return self.resources.format_rate(default_format_id, DEFAULT_FRAME_RATE)

    def _audio_only(self, element):
        if element.tag == "audio":
            return True
        if element.tag in {"video", "title", "live-drawing"}:
            return False
        if element.tag == "audition":
            active = next((child for child in element if child.tag in TIMELINE_ITEM_TAGS), None)
            return active is not None and self._audio_only(active)
        if element.get("srcEnable") in ("audio", "video"):
            return element.get("srcEnable") == "audio"
        if element.tag == "clip":
            component = _contained_media(element)
            if component is not None:
                return component.tag == "audio"
        asset = self.resources.assets.get(self._reference_id_for_story(element))
        if asset is not None:
            if asset.get("hasVideo") == "1":
                return False
            if asset.get("hasAudio") == "1":
                return True
        parent = self.child_parent_map.get(element)
        if parent is not None and parent.tag == "spine" and _lane(parent):
            return _lane(parent) < 0
        return _lane(element) < 0

    @staticmethod
    def _track_kind(lane_items):
        editorial_items = [
            item
            for item in lane_items
            if not item["transition"]
            and not isinstance(item["composable"], otio.schema.Gap)
        ]
        if editorial_items and all(item["audio_only"] for item in editorial_items):
            return otio.schema.TrackKind.Audio
        return otio.schema.TrackKind.Video


class FcpxOtio:
    """Convert OTIO into FCPXML."""

    def __init__(self, input_otio, fcpxml_version=SUPPORTED_WRITE_VERSION):
        self.fcpxml_version = _validate_version(fcpxml_version)
        self.input_otio = input_otio
        self.fcpx_xml = ElementTree.Element("fcpxml", version=self.fcpxml_version)
        self.resource_element = None
        self.resource_count = 0
        self.used_resource_ids = set()
        self.format_ids = {}
        self.asset_ids = {}
        self.effect_ids = {}
        self.media_ids = {}
        self.compound_ids = {}
        self.locator_ids = {}
        self.preserved_resources = {}
        self.text_style_id_count = 0
        self._primary_gap_synthesized = False
        self._current_tc_start = Fraction(0, 1)

    def to_xml(self):
        if isinstance(self.input_otio, otio.schema.Timeline):
            if self.fcpxml_version in LIBRARY_ROOT_ONLY_VERSIONS:
                self._append_collection(self._wrap_timeline_in_library(self.input_otio), self.fcpx_xml)
            else:
                self.fcpx_xml.append(self._project_element(self.input_otio))
        elif isinstance(self.input_otio, otio.schema.SerializableCollection):
            if _version_at_most(self.fcpxml_version, PROJECT_RESOURCES_VERSION_MAX):
                self.fcpx_xml.append(self._legacy_project_for_collection(self.input_otio))
            elif self.fcpxml_version in LIBRARY_ROOT_ONLY_VERSIONS:
                self._append_collection(self._wrap_collection_in_library(self.input_otio), self.fcpx_xml)
            else:
                self._append_collection(self.input_otio, self.fcpx_xml)
        else:
            raise TypeError("Unsupported OTIO root type for fcpxml adapter.")

        _strip_primary_story_lanes(self.fcpx_xml)
        if _version_at_most(self.fcpxml_version, LEGACY_TRANSITION_VERSION_MAX):
            # Raw transitions in preserved media bypass _element_for_transition.
            # Allocate their resources before normalizing the resources subtree.
            for transition in self.fcpx_xml.iter("transition"):
                if not transition.get("ref"):
                    ref = next((f.get("ref") for f in transition
                                if f.tag in {"filter-video", "filter-audio"} and f.get("ref")), None)
                    transition.set("ref", ref or self._ensure_effect_resource(
                        "Cross Dissolve", {"uid": _DISSOLVE_EFFECT_UID}
                    ))
        _normalize_document(self.fcpx_xml, self.fcpxml_version)
        self._resolve_document_ids()
        _sanitize_xml_tree(self.fcpx_xml)
        _indent_xml(self.fcpx_xml)
        xml = ElementTree.tostring(self.fcpx_xml, encoding="unicode", method="xml")
        return '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + xml + '\n'

    def _ensure_resource_element(self, project_element=None):
        if self.resource_element is not None:
            return self.resource_element
        if _version_at_most(self.fcpxml_version, PROJECT_RESOURCES_VERSION_MAX):
            if project_element is None:
                raise RuntimeError("Project-scoped resources require a project element.")
            self.resource_element = ElementTree.SubElement(project_element, "resources")
        else:
            self.resource_element = ElementTree.SubElement(self.fcpx_xml, "resources")
        return self.resource_element

    def _wrap_timeline_in_library(self, timeline):
        collection = otio.schema.SerializableCollection(name=timeline.name)
        collection.metadata[META_NAMESPACE] = {"library": {"attrs": {}}}
        event_collection = otio.schema.SerializableCollection(name=timeline.name or "Event")
        event_collection.metadata[META_NAMESPACE] = {
            "event": {"attrs": {"name": timeline.name or "Event"}}
        }
        event_collection.append(timeline)
        collection.append(event_collection)
        return collection

    def _wrap_collection_in_library(self, collection):
        fcpx_meta = collection.metadata.get(META_NAMESPACE, {})
        if "library" in fcpx_meta or self._looks_like_library(collection):
            return collection
        library = otio.schema.SerializableCollection(name=collection.name)
        library.metadata[META_NAMESPACE] = {"library": {"attrs": {}}}
        if "events_root" in fcpx_meta:
            for child in collection:
                library.append(child)
            return library
        if "event" in fcpx_meta:
            library.append(collection)
            return library
        event = otio.schema.SerializableCollection(name=collection.name or "Event")
        event.metadata[META_NAMESPACE] = {
            "event": {"attrs": {"name": collection.name or "Event"}}
        }
        for child in collection:
            event.append(child)
        library.append(event)
        return library

    def _flatten_collection_items(self, collection):
        items = []
        for child in collection:
            if isinstance(child, otio.schema.SerializableCollection):
                items.extend(self._flatten_collection_items(child))
            else:
                items.append(child)
        return items

    def _legacy_project_for_collection(self, collection):
        flat_items = self._flatten_collection_items(collection)
        timelines = [child for child in flat_items if isinstance(child, otio.schema.Timeline)]
        if timelines:
            if len(flat_items) != 1:
                raise NotImplementedError(
                    "FCPXML versions 1.0-1.3 can only write a single top-level timeline."
                )
            return self._project_element(timelines[0])
        project_attrs = dict(collection.metadata.get(META_NAMESPACE, {}).get("project", {}).get("attrs", {}))
        project_attrs["name"] = collection.name
        project_element = ElementTree.Element(
            "project",
            {k: v for k, v in project_attrs.items() if v},
        )
        self._ensure_resource_element(project_element)
        for child in flat_items:
            project_element.append(self._element_for_collection_item(child, top_level=True))
        return project_element

    def _append_loose_items_event(self, items, name, library_element):
        event_collection = otio.schema.SerializableCollection(name=name or "Event")
        event_collection.metadata[META_NAMESPACE] = {
            "event": {"attrs": {"name": name or "Event"}}
        }
        for item in items:
            event_collection.append(item)
        self._append_event(event_collection, library_element)

    def _append_collection(self, collection, parent_element):
        if not _version_at_most(self.fcpxml_version, PROJECT_RESOURCES_VERSION_MAX):
            self._ensure_resource_element()
        fcpx_meta = collection.metadata.get(META_NAMESPACE, {})
        if "library" in fcpx_meta or self._looks_like_library(collection):
            library_attrs = dict(fcpx_meta.get("library", {}).get("attrs", {}))
            library_element = ElementTree.SubElement(parent_element, "library", library_attrs)
            loose_items = []
            for child in collection:
                if isinstance(child, otio.schema.SerializableCollection):
                    if loose_items:
                        self._append_loose_items_event(loose_items, collection.name, library_element)
                        loose_items = []
                    self._append_event(child, library_element)
                elif isinstance(child, otio.schema.Timeline):
                    if loose_items:
                        self._append_loose_items_event(loose_items, collection.name, library_element)
                        loose_items = []
                    self._append_loose_items_event([child], collection.name, library_element)
                else:
                    loose_items.append(child)
            if loose_items:
                self._append_loose_items_event(loose_items, collection.name, library_element)
            raw_items = fcpx_meta.get("library", {}).get("raw_items") or []
            if _version_at_most(self.fcpxml_version, "1.4"):
                raw_items = [
                    raw
                    for raw in raw_items
                    if ElementTree.fromstring(raw).tag != "smart-collection"
                ]
            _append_raw_xml(library_element, raw_items)
            return

        if "events_root" in fcpx_meta:
            for child in collection:
                if isinstance(child, otio.schema.SerializableCollection):
                    self._append_event(child, parent_element)
                elif isinstance(child, otio.schema.Timeline):
                    parent_element.append(self._project_element(child))
                else:
                    parent_element.append(self._element_for_collection_item(child, top_level=True))
            return

        if "event" in fcpx_meta:
            self._append_event(collection, parent_element)
            return

        for child in collection:
            if isinstance(child, otio.schema.SerializableCollection):
                if "event" in child.metadata.get(META_NAMESPACE, {}):
                    self._append_event(child, parent_element)
                else:
                    self._append_collection(child, parent_element)
            else:
                parent_element.append(self._element_for_collection_item(child, top_level=True))

    def _append_event(self, collection, parent_element):
        event_attrs = dict(collection.metadata.get(META_NAMESPACE, {}).get("event", {}).get("attrs", {}))
        if not event_attrs.get("name") and collection.name:
            event_attrs["name"] = collection.name
        event_element = ElementTree.SubElement(parent_element, "event", event_attrs)
        for child in collection:
            if isinstance(child, otio.schema.Timeline):
                event_element.append(self._project_element(child))
            else:
                event_element.append(self._element_for_collection_item(child, top_level=True))
        _append_raw_xml(
            event_element,
            collection.metadata.get(META_NAMESPACE, {}).get("event", {}).get("raw_items"),
        )

    def _looks_like_library(self, collection):
        fcpx_meta = collection.metadata.get(META_NAMESPACE, {})
        if "events_root" in fcpx_meta:
            return False
        if not len(collection):
            return False
        return all(
            isinstance(child, otio.schema.SerializableCollection)
            and META_NAMESPACE in child.metadata
            and "event" in child.metadata[META_NAMESPACE]
            for child in collection
        )

    def _project_element(self, timeline):
        project_attrs = dict(timeline.metadata.get(META_NAMESPACE, {}).get("project", {}).get("attrs", {}))
        if timeline.name:
            project_attrs["name"] = timeline.name
        else:
            project_attrs.setdefault("name", "")
        project_element = ElementTree.Element("project", {k: v for k, v in project_attrs.items() if v != ""})
        self._ensure_resource_element(
            project_element if _version_at_most(self.fcpxml_version, PROJECT_RESOURCES_VERSION_MAX) else None
        )
        project_element.append(self._stack_to_sequence(timeline.tracks, timeline))
        return project_element

    def _stack_to_sequence(self, stack, timeline=None):
        sequence_meta = {}
        if timeline is not None:
            sequence_meta = timeline.metadata.get(META_NAMESPACE, {}).get("sequence", {}).get("attrs", {})
        elif stack.metadata.get(META_NAMESPACE, {}).get("sequence"):
            sequence_meta = stack.metadata[META_NAMESPACE]["sequence"]["attrs"]

        format_id = self._ensure_format_for_stack(stack, timeline=timeline)
        sequence_attrs = dict(sequence_meta)
        sequence_attrs["format"] = format_id
        # A compound's source_range trims the use, never its media resource.
        stack_duration = max(
            (self._track_extent(track) for track in stack),
            key=_rational_fraction,
            default=otio.opentime.RationalTime(0, DEFAULT_FRAME_RATE),
        )
        sequence_attrs["duration"] = from_rational_time(stack_duration)
        if timeline is not None and (
            timeline.global_start_time is not None
            or timeline.metadata.get(META_NAMESPACE, {}).get("sequence", {}).get("imported")
        ):
            sequence_attrs["tcStart"] = from_rational_time(timeline.global_start_time)
        else:
            sequence_attrs.setdefault("tcStart", "0s")
        sequence_attrs.setdefault("tcFormat", "NDF")
        if any(track.kind == otio.schema.TrackKind.Audio for track in stack):
            sequence_attrs.setdefault("audioLayout", "stereo")
            sequence_attrs.setdefault("audioRate", "48k")
        sequence_element = ElementTree.Element("sequence", sequence_attrs)
        spine = ElementTree.SubElement(sequence_element, "spine")

        tc_before = self._current_tc_start
        synthesized_before = self._primary_gap_synthesized
        try:
            self._current_tc_start = _to_fraction_seconds(sequence_attrs["tcStart"])
            self._append_tracks_to_spine(stack, spine, format_id)
            if timeline is not None:
                self._primary_gap_synthesized = False
                self._attach_stack_markers(stack, spine, format_id)
            spine_items = self._primary_story_items(spine)
            if spine_items:
                spine_end = max(
                    _to_fraction_seconds(child.get("offset", "0s"))
                    + self._element_duration_seconds(child)
                    - self._current_tc_start
                    for child in spine_items
                )
                # Split audio can run beyond the final picture frame. Its
                # start is expressed in the same source coordinates as start.
                for child in spine_items:
                    if child.get("audioDuration") and child.get("srcEnable") != "video":
                        start = _seconds(child, "start")
                        split_end = (_seconds(child, "offset") - self._current_tc_start
                                     + _seconds(child, "audioStart", start) - start + _seconds(child, "audioDuration"))
                        spine_end = max(spine_end, split_end)
                if spine_end > _rational_fraction(stack_duration):
                    sequence_element.set("duration", _fraction_to_fcpx_time(spine_end))
        finally:
            self._current_tc_start = tc_before
            self._primary_gap_synthesized = synthesized_before
        return sequence_element

    @staticmethod
    def _track_extent(track):
        duration = _safe_item_duration(track)
        # OTIO includes leading transition pre-roll in available_range(),
        # but the first clip already begins at the FCP sequence origin.
        if len(track) and track.source_range is None and isinstance(track[0], otio.schema.Transition):
            duration -= track[0].in_offset
        return duration

    def _append_tracks_to_spine(self, stack, spine_element, default_format_id):
        video_tracks = [track for track in stack if track.kind == otio.schema.TrackKind.Video]
        audio_tracks = [track for track in stack if track.kind == otio.schema.TrackKind.Audio]
        tracks = video_tracks + audio_tracks
        if not tracks:
            return
        primary = next((track for track in tracks if track.name == "0"), tracks[0])
        synthesized_before = self._primary_gap_synthesized
        self._primary_gap_synthesized = False
        try:
            self._append_track_items(primary, spine_element, 0, default_format_id)
            for group, sign in ((video_tracks, 1), (audio_tracks, -1)):
                for index, track in enumerate((t for t in group if t is not primary), 1):
                    lane = track.metadata.get(META_NAMESPACE, {}).get("lane") or sign * index
                    self._append_track_items(track, spine_element, lane, default_format_id)
            # Hole bridging rewrites preserved offsets. Only do it after this spine
            # actually synthesized a primary gap; a nested sync-clip spine keeps its own flag.
            if self._primary_gap_synthesized:
                self._close_primary_spine_holes(spine_element, default_format_id)
        finally:
            self._primary_gap_synthesized = synthesized_before

    def _append_track_items(self, track, spine_element, lane_id, default_format_id):
        items = list(track)
        if not items:
            return

        if lane_id == 0:
            for item in items:
                spine_element.append(
                    self._element_for_track_item(
                        item,
                        default_format_id,
                        track_kind=track.kind,
                    )
                )
            return

        for segment in self._non_gap_track_segments(items):
            story_items = [
                item for item in segment if not isinstance(item, otio.schema.Transition)
            ]
            if any(isinstance(item, otio.schema.Transition) for item in segment) or len(story_items) > 1:
                self._append_storyline_segment(
                    track,
                    segment,
                    spine_element,
                    lane_id,
                    default_format_id,
                )
                continue
            if story_items:
                self._anchor_item(
                    track,
                    story_items[0],
                    spine_element,
                    lane_id,
                    default_format_id,
                )

    @staticmethod
    def _non_gap_track_segments(items):
        segments = []
        current_segment = []
        for item in items:
            gap = isinstance(item, otio.schema.Gap)
            if gap or item.metadata.get(META_NAMESPACE, {}).get("new_anchor"):
                if current_segment:
                    segments.append(current_segment)
                    current_segment = []
            if gap:
                continue
            current_segment.append(item)
        if current_segment:
            segments.append(current_segment)
        return segments

    def _element_duration_seconds(self, element):
        if element.tag == "audition" and len(element) > 0:
            return _to_fraction_seconds(element[0].get("duration", "0s"))
        return _to_fraction_seconds(element.get("duration", "0s"))

    def _anchor_target_element(self, parent_element):
        if parent_element.tag == "audition" and len(parent_element) > 0:
            return parent_element[0]
        return parent_element

    def _track_to_sequence_seconds(self, rational_time):
        return _rational_fraction(rational_time) + self._current_tc_start

    def _primary_offset(self, item, duration=None):
        parent = item.parent()
        if parent is None:
            if self._current_tc_start:
                return _signed_fraction_to_fcpx_time(self._current_tc_start)
            dur = duration if duration is not None else _safe_item_duration(item)
            rate = dur.rate or DEFAULT_FRAME_RATE
            return from_rational_time(otio.opentime.RationalTime(0, rate))
        if isinstance(parent, otio.schema.Track):
            start = self._track_item_start(parent, item)
        else:
            try:
                start = item.trimmed_range_in_parent().start_time
            except (otio.exceptions.CannotComputeAvailableRangeError, ValueError):
                dur = duration if duration is not None else _safe_item_duration(item)
                start = otio.opentime.RationalTime(0, dur.rate or DEFAULT_FRAME_RATE)
        if self._current_tc_start != 0:
            return _signed_fraction_to_fcpx_time(
                _rational_fraction(start) + self._current_tc_start
            )
        return _nonnegative_fcpx_time(from_rational_time(start))

    def _append_storyline_segment(
        self,
        track,
        segment,
        spine_element,
        lane_id,
        default_format_id,
    ):
        anchor_start = self._segment_anchor_time(track, segment)
        # A leading transition's in-offset is before 0s. Clamp before the parent
        # search so that pre-roll cannot become a negative primary gap.
        if _rational_fraction(anchor_start) < 0:
            anchor_start = otio.opentime.RationalTime(0, anchor_start.rate or DEFAULT_FRAME_RATE)
        seq_anchor = self._track_to_sequence_seconds(anchor_start)
        parent_element = self._find_parent_element(
            spine_element,
            seq_anchor,
            default_format_id,
        )
        if parent_element is None:
            # A multi-clip segment past the primary storyline extends that spine,
            # matching _anchor_item. Fallback is only for a zero-duration item
            # sitting on the anchor, which the half-open range search misses.
            parent_element = self._zero_duration_edge_parent(
                spine_element,
                seq_anchor,
                default_format_id,
            )

        if parent_element is None:
            end = self._segment_bounds(track, segment)[1]
            # Anchor on the first real clip, not the transition pre-roll, so a
            # fade that reaches back into V1 does not overlap the primary item.
            gap_span = max(
                Fraction(0, 1),
                _rational_fraction(end) - _rational_fraction(anchor_start),
            )
            parent_element = self._insert_primary_gap(
                spine_element,
                seq_anchor,
                gap_span,
                default_format_id,
                rate=anchor_start.rate or DEFAULT_FRAME_RATE,
            )

        nested_spine = self._find_or_create_nested_spine(parent_element, lane_id, seq_anchor)
        # Segments contain no gaps. Build local cuts from the serialized
        # durations so subtracting large timeline times cannot invent a gap.
        cursor = Fraction(0)
        for item in segment:
            item_element = self._element_for_track_item(
                item,
                default_format_id,
                track_kind=track.kind,
            )
            item_element.attrib.pop("lane", None)
            if isinstance(item, otio.schema.Transition):
                offset = cursor - _rational_fraction(item.in_offset)
            else:
                offset = cursor
                cursor += self._element_duration_seconds(item_element)
            item_element.set("offset", _fraction_to_fcpx_time(offset))
            nested_spine.append(item_element)

    @staticmethod
    def _track_item_start(track, item):
        try:
            return track.trimmed_range_of_child(item).start_time
        except (otio.exceptions.CannotComputeAvailableRangeError, ValueError):
            durations = []
            for child in track:
                if child is item:
                    break
                if not isinstance(child, otio.schema.Transition):
                    durations.append(_safe_item_duration(child))
            rate = next(
                (dur.rate for dur in durations if dur.rate and dur.rate > 0),
                _safe_item_duration(item).rate or DEFAULT_FRAME_RATE,
            )
            start_seconds = sum(_rational_fraction(dur) for dur in durations)
            return otio.opentime.RationalTime(
                float(start_seconds * Fraction(str(rate))),
                rate,
            )

    def _segment_anchor_time(self, track, segment):
        anchor_item = next(
            (item for item in segment if not isinstance(item, otio.schema.Transition)),
            segment[0],
        )
        return self._track_item_start(track, anchor_item)

    def _zero_duration_edge_parent(self, spine_element, absolute_start, default_format_id):
        candidate = self._find_fallback_parent_element(
            spine_element,
            absolute_start,
            default_format_id,
        )
        if candidate is None:
            return None
        target_seconds = (
            absolute_start
            if isinstance(absolute_start, Fraction)
            else self._track_to_sequence_seconds(absolute_start)
        )
        offset = _to_fraction_seconds(candidate.get("offset", "0s"))
        duration = self._element_duration_seconds(candidate)
        if duration != 0:
            return None
        if abs(offset - target_seconds) > Fraction(1, 1000000):
            return None
        return candidate

    def _find_fallback_parent_element(self, spine_element, absolute_start, default_format_id):
        del default_format_id
        target_seconds = (
            absolute_start
            if isinstance(absolute_start, Fraction)
            else self._track_to_sequence_seconds(absolute_start)
        )
        fallback = None
        first_candidate = None
        tol = Fraction(1, 1000000)
        for item in spine_element:
            if item.tag == "transition" or item.get("lane") is not None:
                continue
            item_offset = _to_fraction_seconds(item.get("offset", "0s"))
            if first_candidate is None:
                first_candidate = item
            if item_offset <= target_seconds + tol:
                fallback = item
                continue
            if fallback is not None:
                break
        return fallback if fallback is not None else first_candidate

    def _find_parent_element(self, spine_element, absolute_start, default_format_id):
        del default_format_id
        target = (
            absolute_start
            if isinstance(absolute_start, Fraction)
            else self._track_to_sequence_seconds(absolute_start)
        )
        tol = Fraction(1, 1000000)
        for item in spine_element:
            if item.tag == "transition":
                continue
            if item.get("lane") is not None:
                continue
            offset = _to_fraction_seconds(item.get("offset", "0s"))
            duration = self._element_duration_seconds(item)
            if offset - tol <= target < offset + duration - tol:
                return item
        return None

    def _find_or_create_nested_spine(self, parent_element, lane_id, anchor_start=None):
        # Each disjoint segment gets its own spine. Reusing the first spine on
        # this lane would drop the gap that separates later clips.
        target = self._anchor_target_element(parent_element)
        offset = target.get("start", "0s")
        if anchor_start is not None:
            parent_offset = _to_fraction_seconds(parent_element.get("offset", "0s"))
            target_start = _to_fraction_seconds(target.get("start", "0s"))
            seq_anchor = (
                anchor_start
                if isinstance(anchor_start, Fraction)
                else self._track_to_sequence_seconds(anchor_start)
            )
            offset = _signed_fraction_to_fcpx_time(seq_anchor - parent_offset + target_start)
        nested_spine = ElementTree.Element(
            "spine",
            {
                "lane": str(lane_id),
                "offset": offset,
            },
        )
        self._insert_anchored_child(target, nested_spine)
        return nested_spine

    def _insert_anchored_child(self, parent_element, child_element):
        insert_at = len(parent_element)
        for index, child in enumerate(list(parent_element)):
            if child.tag in _ANCHOR_INSERT_BEFORE:
                insert_at = index
                break
        parent_element.insert(insert_at, child_element)

    def _segment_bounds(self, track, segment):
        ranges = []
        for item in segment:
            try:
                ranges.append(track.trimmed_range_of_child(item))
            except Exception:
                continue
        if not ranges:
            rate = DEFAULT_FRAME_RATE
            origin = otio.opentime.RationalTime(0, rate)
            return origin, otio.opentime.RationalTime(1, rate)
        start = min(ranges, key=lambda item: _time_seconds(item.start_time)).start_time
        end = max(ranges, key=lambda item: _time_seconds(item.end_time_exclusive())).end_time_exclusive()
        return start, end

    def _anchor_item(self, track, item, spine_element, lane_id, default_format_id):
        anchor_start = self._track_item_start(track, item)
        seq_anchor = self._track_to_sequence_seconds(anchor_start)
        parent_element = self._find_parent_element(
            spine_element,
            seq_anchor,
            default_format_id,
        )
        if parent_element is None:
            try:
                duration = track.trimmed_range_of_child(item).duration
            except Exception:
                duration = otio.opentime.RationalTime(1, anchor_start.rate or DEFAULT_FRAME_RATE)
            parent_element = self._insert_primary_gap(
                spine_element,
                seq_anchor,
                _rational_fraction(duration),
                default_format_id,
                rate=anchor_start.rate or DEFAULT_FRAME_RATE,
            )
        item_element = self._element_for_track_item(
            item,
            default_format_id,
            track_kind=track.kind,
        )
        if item_element.tag not in LANE_CAPABLE_TAGS:
            return
        item_element.set("lane", str(lane_id))
        self._set_relative_offset(item_element, anchor_start, parent_element, default_format_id)
        self._insert_anchored_child(self._anchor_target_element(parent_element), item_element)

    def _insert_primary_gap(self, spine_element, start, duration, default_format_id, rate=None):
        del default_format_id
        rate_val = rate or (
            getattr(start, "rate", None) if not isinstance(start, Fraction) else None
        ) or DEFAULT_FRAME_RATE
        rate_float = float(rate_val) if math.isfinite(float(rate_val)) and float(rate_val) > 0 else DEFAULT_FRAME_RATE
        min_frame = Fraction(1, 1) / Fraction(str(rate_float)).limit_denominator()
        start_fraction = start if isinstance(start, Fraction) else self._track_to_sequence_seconds(start)
        duration_fraction = duration if isinstance(duration, Fraction) else _rational_fraction(duration)
        if start_fraction < self._current_tc_start:
            duration_fraction += start_fraction - self._current_tc_start
            start_fraction = self._current_tc_start
            if duration_fraction <= 0:
                existing = self._find_parent_element(spine_element, start_fraction, None)
                if existing is not None:
                    return existing
                duration_fraction = min_frame
        end_fraction = start_fraction + max(duration_fraction, min_frame)
        for child in spine_element:
            if child.tag == "transition" or child.get("lane") is not None:
                continue
            child_offset = _to_fraction_seconds(child.get("offset", "0s"))
            if start_fraction < child_offset < end_fraction:
                end_fraction = child_offset
        if end_fraction <= start_fraction:
            end_fraction = start_fraction + min_frame
        gap_element = ElementTree.Element(
            "gap",
            {
                "name": "Gap",
                "offset": _signed_fraction_to_fcpx_time(start_fraction),
                "start": "0s",
                "duration": _fraction_to_fcpx_time(end_fraction - start_fraction),
            },
        )
        insert_at = len(spine_element)
        for index, child in enumerate(list(spine_element)):
            if child.tag == "transition":
                continue
            child_offset = _to_fraction_seconds(child.get("offset", "0s"))
            if child_offset >= start_fraction:
                insert_at = index
                break
        spine_element.insert(insert_at, gap_element)
        self._primary_gap_synthesized = True
        return gap_element

    def _primary_story_items(self, spine_element):
        return [
            child
            for child in list(spine_element)
            if child.tag != "transition" and child.get("lane") is None
        ]

    def _last_primary_item(self, spine_element, default_format_id):
        del default_format_id
        best = None
        best_end = None
        for child in self._primary_story_items(spine_element):
            offset = _to_fraction_seconds(child.get("offset", "0s"))
            duration = self._element_duration_seconds(child)
            end = offset + duration
            if best_end is None or end >= best_end:
                best = child
                best_end = end
        return best

    def _close_primary_spine_holes(self, spine_element, default_format_id):
        """Fill gaps so each primary item starts where the previous one ends."""

        del default_format_id
        cursor = self._current_tc_start
        holes = []
        for child in self._primary_story_items(spine_element):
            offset = _to_fraction_seconds(child.get("offset", "0s"))
            duration = self._element_duration_seconds(child)
            if offset < self._current_tc_start:
                continue
            if offset > cursor:
                holes.append((cursor, offset - cursor, child))
            # Preserved metadata offsets can sit behind the serial cursor.
            # Still consume this item's duration so the next clip is not a hole.
            cursor = max(offset, cursor) + max(duration, Fraction(0, 1))
        for start, duration, before in reversed(holes):
            if duration <= 0:
                continue
            gap_element = ElementTree.Element(
                "gap",
                {
                    "name": "Gap",
                    "offset": _signed_fraction_to_fcpx_time(start),
                    "start": "0s",
                    "duration": _fraction_to_fcpx_time(duration),
                },
            )
            spine_element.insert(list(spine_element).index(before), gap_element)

    def _attach_stack_markers(self, stack, spine_element, default_format_id):
        spine_end_seconds = _time_seconds(_safe_item_duration(stack))
        for marker in list(getattr(stack, "markers", []) or []):
            marked_range = getattr(marker, "marked_range", None)
            if marked_range is None:
                continue
            rate = marked_range.start_time.rate or DEFAULT_FRAME_RATE
            start_seconds = _time_seconds(marked_range.start_time)
            if start_seconds < 0:
                clamped = otio.opentime.RationalTime(0, rate)
            elif start_seconds > spine_end_seconds:
                clamped = _seconds_to_rational_time(spine_end_seconds, rate)
            else:
                clamped = marked_range.start_time
            at_end = spine_end_seconds > 0 and _time_seconds(clamped) >= spine_end_seconds - 1e-9
            outside = start_seconds < -1e-9 or start_seconds > spine_end_seconds + 1e-9
            seq_clamped = self._track_to_sequence_seconds(clamped)
            parent_element = None
            if not at_end:
                parent_element = self._find_parent_element(
                    spine_element,
                    seq_clamped,
                    default_format_id,
                )
            if parent_element is None and (at_end or outside):
                parent_element = self._last_primary_item(spine_element, default_format_id)
            if parent_element is None and not outside:
                duration = marked_range.duration
                if _time_seconds(duration) <= 0:
                    duration = otio.opentime.RationalTime(1, rate)
                parent_element = self._insert_primary_gap(
                    spine_element,
                    seq_clamped,
                    _rational_fraction(duration),
                    default_format_id,
                    rate=rate,
                )
                self._close_primary_spine_holes(spine_element, default_format_id)
            if parent_element is None:
                continue
            self._append_marker_on_parent(
                parent_element,
                marker,
                default_format_id,
                start_time=clamped,
            )

    def _append_marker_on_parent(self, parent_element, marker, default_format_id, start_time=None):
        target = self._anchor_target_element(parent_element)
        rate = self._element_rate(target, default_format_id)
        parent_offset = _to_fraction_seconds(parent_element.get("offset", "0s"))
        target_start = _to_fraction_seconds(target.get("start", "0s"))
        target_duration = self._element_duration_seconds(parent_element)
        marker_start = start_time if start_time is not None else marker.marked_range.start_time
        seq_marker_start = self._track_to_sequence_seconds(marker_start)
        local_start = _seconds_to_rational_time(
            float(seq_marker_start - parent_offset + target_start),
            rate,
        )
        local_duration = _seconds_to_rational_time(
            max(0.0, _time_seconds(marker.marked_range.duration)),
            rate,
        )
        bound_start = _seconds_to_rational_time(float(target_start), rate)
        bound_end = _seconds_to_rational_time(float(target_start + target_duration), rate)
        local_start, local_duration = _clamp_time_range(
            local_start,
            local_duration,
            bound_start,
            bound_end,
        )
        target.append(self._marker_element_from_times(marker, local_start, local_duration))

    def _set_relative_offset(self, item_element, absolute_start, parent_element, default_format_id):
        del default_format_id
        target = self._anchor_target_element(parent_element)
        parent_offset = _to_fraction_seconds(parent_element.get("offset", "0s"))
        target_start = _to_fraction_seconds(target.get("start", "0s"))
        seq_start = self._track_to_sequence_seconds(absolute_start)
        item_element.set("offset", _signed_fraction_to_fcpx_time(seq_start - parent_offset + target_start))

    def _element_for_collection_item(self, item, top_level=False):
        if isinstance(item, otio.schema.Timeline):
            return self._project_element(item)
        return self._element_for_track_item(item, None, top_level=top_level)

    def _element_for_track_item(self, item, default_format_id, top_level=False, track_kind=None):
        if item.metadata.get(META_NAMESPACE, {}).get("audition"):
            return self._element_for_audition(
                item,
                default_format_id,
                top_level=top_level,
                track_kind=track_kind,
            )
        if isinstance(item, otio.schema.Transition):
            return self._element_for_transition(item, track_kind=track_kind)
        if isinstance(item, otio.schema.Gap):
            return self._element_for_gap(item)
        if isinstance(item, otio.schema.Stack):
            return self._element_for_stack(item)
        if isinstance(item, otio.schema.Clip):
            return self._element_for_clip(item, top_level=top_level, track_kind=track_kind)
        raise TypeError(f"Unsupported OTIO item: {type(item)}")

    def _transition_offset(self, transition):
        parent = transition.parent()
        local = Fraction(0)
        if parent is not None:
            local = max(local, _rational_fraction(self._track_item_start(parent, transition)))
        return _signed_fraction_to_fcpx_time(local + self._current_tc_start)

    def _element_for_transition(self, transition, track_kind=None):
        attrs = dict(transition.metadata.get(META_NAMESPACE, {}).get("transition", {}).get("attrs", {}))
        if not attrs.get("name"):
            attrs["name"] = transition.name or "Cross Dissolve"
        attrs["duration"] = from_rational_time(transition.in_offset + transition.out_offset)
        attrs["offset"] = self._transition_offset(transition)
        payload = transition.metadata.get(META_NAMESPACE, {}).get("transition", {})
        if _version_at_most(self.fcpxml_version, LEGACY_TRANSITION_VERSION_MAX):
            payload = transition.metadata.get(META_NAMESPACE, {}).get("transition", {})
            resource = (
                payload.get("resource")
                or payload.get("filter_video", {}).get("resource")
                or {"name": transition.name or "Cross Dissolve"}
            )
            attrs["ref"] = self._ensure_effect_resource(
                resource.get("name", transition.name or "Cross Dissolve"),
                resource,
            )
            element = ElementTree.Element("transition", attrs)
            _append_raw_xml(element, payload.get("marker_xml"))
            return element
        attrs.pop("ref", None)
        element = ElementTree.Element("transition", attrs)

        payload = transition.metadata.get(META_NAMESPACE, {}).get("transition", {})
        filter_video = payload.get("filter_video")
        if filter_video:
            element.append(self._effect_xml_from_payload("filter-video", filter_video))
        filter_audio = payload.get("filter_audio")
        if filter_audio:
            element.append(self._effect_xml_from_payload("filter-audio", filter_audio))
        if element.find("./filter-video") is None and element.find("./filter-audio") is None:
            if payload.get("resource"):
                tag = "filter-audio" if track_kind == otio.schema.TrackKind.Audio else "filter-video"
                legacy = {"resource": payload["resource"], "name": payload["resource"].get("name", "")}
                element.append(self._effect_xml_from_payload(tag, legacy))
            else:
                self._append_default_transition_filters(element, transition, track_kind)
        _append_raw_xml(element, payload.get("marker_xml"))
        return element

    def _append_default_transition_filters(self, element, transition, track_kind):
        audio_only = track_kind == otio.schema.TrackKind.Audio
        if audio_only:
            element.append(
                self._effect_xml_from_payload(
                    "filter-audio",
                    {
                        "name": "Audio Crossfade",
                        "resource": {
                            "name": "Audio Crossfade",
                            "uid": _AUDIO_CROSSFADE_UID,
                        },
                    },
                )
            )
            return
        effect_name = transition.name or "Cross Dissolve"
        dissolve = (
            transition.transition_type == otio.schema.TransitionTypes.SMPTE_Dissolve
            or not transition.name
        )
        element.append(
            self._effect_xml_from_payload(
                "filter-video",
                {
                    "name": effect_name,
                    "resource": {
                        "name": effect_name,
                        "uid": _DISSOLVE_EFFECT_UID if dissolve else f"otio.transition.{effect_name}",
                    },
                },
            )
        )

    def _effect_xml_from_payload(self, tag, payload):
        attrs = dict(payload.get("attrs", {}))
        attrs.setdefault("name", payload.get("name", ""))
        attrs["ref"] = self._ensure_effect_resource(
            attrs.get("name", ""),
            payload.get("resource", {}),
        )
        element = ElementTree.Element(tag, {k: v for k, v in attrs.items() if v != ""})
        for datum in payload.get("data", []):
            data_element = ElementTree.SubElement(element, "data")
            if isinstance(datum, str):
                data_element.text = datum
            else:
                data_element.attrib.update(dict(datum.get("attrs", {})))
                data_element.text = datum.get("text", "")
        params_xml = payload.get("params_xml")
        if params_xml:
            _append_raw_xml(element, params_xml)
        else:
            for param in payload.get("params", []):
                ElementTree.SubElement(element, "param", dict(param))
        return element

    def _element_for_gap(self, gap):
        duration = _safe_item_duration(gap)
        attrs = {
            "name": gap.name or "Gap",
            "offset": self._primary_offset(gap, duration),
            "start": (
                from_rational_time(gap.source_range.start_time)
                if gap.source_range is not None
                else "0s"
            ),
            "duration": from_rational_time(duration),
        }
        element = ElementTree.Element("gap", attrs)
        self._append_common_children(element, gap)
        return element

    def _element_for_stack(self, stack):
        container_type = stack.metadata.get(META_NAMESPACE, {}).get("container", "ref-clip")
        if container_type == "sync-clip":
            return self._element_for_sync_clip(stack)
        if not _version_at_least(self.fcpxml_version, REF_CLIP_VERSION_MIN):
            raise NotImplementedError(
                "FCPXML versions 1.0-1.1 do not support ref-clip containers."
            )
        if container_type in UNSUPPORTED_ACTIVE_STORY_TAGS:
            raise NotImplementedError(
                f"Writing '{container_type}' containers is not supported yet."
            )
        return self._element_for_ref_clip(stack)

    def _element_for_ref_clip(self, stack):
        media_id = self._ensure_media_resource(stack)
        attrs = dict(stack.metadata.get(META_NAMESPACE, {}).get("story", {}).get("attrs", {}))
        attrs["ref"] = media_id
        if stack.name:
            attrs["name"] = stack.name
        else:
            attrs.setdefault("name", "")
        duration = _safe_item_duration(stack)
        attrs["duration"] = from_rational_time(duration)
        if stack.parent() is not None:
            attrs["offset"] = self._primary_offset(stack, duration)
        else:
            attrs.setdefault("offset", self._primary_offset(stack, duration))
        if stack.source_range is not None:
            attrs["start"] = from_rational_time(stack.source_range.start_time)
        element = ElementTree.Element("ref-clip", {k: v for k, v in attrs.items() if v != ""})
        self._append_common_children(element, stack)
        return element

    def _element_for_sync_clip(self, stack):
        if not _version_at_least(self.fcpxml_version, SYNC_CLIP_VERSION_MIN):
            raise NotImplementedError(
                f"FCPXML v{self.fcpxml_version} does not support sync-clip items."
            )
        attrs = dict(stack.metadata.get(META_NAMESPACE, {}).get("sync_clip", {}).get("attrs", {}))
        if stack.name:
            attrs["name"] = stack.name
        else:
            attrs.setdefault("name", "")
        duration = _safe_item_duration(stack)
        attrs["duration"] = from_rational_time(duration)
        if stack.parent() is not None:
            attrs["offset"] = self._primary_offset(stack, duration)
        else:
            attrs.setdefault("offset", self._primary_offset(stack, duration))
        if stack.source_range is not None:
            attrs["start"] = from_rational_time(stack.source_range.start_time)
        format_id = self._ensure_format_for_stack(stack)
        attrs["format"] = format_id
        element = ElementTree.Element("sync-clip", {k: v for k, v in attrs.items() if v != ""})
        inner_spine = ElementTree.SubElement(element, "spine")
        sync_tc_start = (
            stack.metadata.get(META_NAMESPACE, {})
            .get("sequence", {})
            .get("attrs", {})
            .get("tcStart", "0s")
        )
        tc_before = self._current_tc_start
        try:
            self._current_tc_start = _to_fraction_seconds(sync_tc_start)
            self._append_tracks_to_spine(stack, inner_spine, format_id)
            self._append_common_children(element, stack, include_markers=True)
        finally:
            self._current_tc_start = tc_before
        return element

    def _element_for_clip(self, clip, top_level=False, track_kind=None):
        if clip.metadata.get(META_NAMESPACE, {}).get("mc_clip"):
            return self._element_for_mc_clip(clip)
        if isinstance(clip.media_reference, otio.schema.GeneratorReference):
            if clip.media_reference.generator_kind == "fcpx.title":
                return self._element_for_title(clip)
            return self._element_for_generator(clip)

        effective_kind = track_kind
        if effective_kind is None and clip.parent() is not None:
            effective_kind = getattr(clip.parent(), "kind", None)

        story = clip.metadata.get(META_NAMESPACE, {}).get("story", {})
        story_tag = story.get("tag", "clip")
        attrs = story.get("attrs", {})
        if attrs.get("srcEnable") in {"video", "audio"}:
            effective_kind = (otio.schema.TrackKind.Audio if attrs["srcEnable"] == "audio"
                              else otio.schema.TrackKind.Video)
        elif "audio_only" in story:
            effective_kind = otio.schema.TrackKind.Audio if story["audio_only"] else otio.schema.TrackKind.Video
        if story_tag == "live-drawing" and _version_at_least(self.fcpxml_version, "1.11"):
            return self._element_for_live_drawing(clip, track_kind=effective_kind)
        if top_level and story_tag == "asset-clip" and _version_at_least(
            self.fcpxml_version,
            ASSET_CLIP_VERSION_MIN,
        ):
            return self._element_for_asset_clip(clip, track_kind=effective_kind)

        duration = _safe_item_duration(clip)
        element = ElementTree.Element(
            "clip",
            {
                "name": clip.name,
                "offset": self._primary_offset(clip, duration),
                "duration": from_rational_time(duration),
            },
        )
        for key in ("audioStart", "audioDuration", "tcStart", "tcFormat", "modDate"):
            if key in {"audioStart", "audioDuration"} and attrs.get("srcEnable") == "video":
                continue
            if key in attrs:
                element.set(key, attrs[key])
        available_range = self._available_range_for_clip(clip)
        effective_range = clip.source_range or available_range
        if effective_range.start_time.value:
            element.set("start", from_rational_time(effective_range.start_time))

        ref_id = self._ensure_asset_resource(clip, track_kind=effective_kind)
        media_start = from_rational_time(available_range.start_time)
        media_duration = from_rational_time(
            available_range.duration if available_range.duration.value > 0 else duration
        )
        child_tag = "audio" if effective_kind == otio.schema.TrackKind.Audio else "video"
        child_attrs = {
            "ref": ref_id,
            "offset": media_start,
            "duration": media_duration,
        }
        if available_range.start_time.value != 0:
            child_attrs["start"] = media_start
        if not self._append_components(element, story, ref_id, duration):
            tags = [child_tag]
            if story_tag == "asset-clip":
                asset = clip.media_reference.metadata.get(META_NAMESPACE, {}).get("asset", {}).get("attrs", {})
                if _asset_clip_has_av(attrs, asset):
                    tags = ["video", "audio"]
            for tag in tags:
                component = ElementTree.SubElement(element, tag, child_attrs)
                for key in ("srcCh", "outCh", "srcID", "role"):
                    if key in attrs:
                        component.set(key, attrs[key])
                if tag + "Role" in attrs:
                    component.set("role", attrs[tag + "Role"])
        self._append_common_children(element, clip, track_kind=effective_kind)
        return element

    def _append_components(self, element, story, ref_id, duration):
        if not story.get("components"):
            return False
        refs = self._append_preserved_resource_xml(story.get("dependencies"))
        if story.get("component_ref"):
            refs[story["component_ref"]] = ref_id
        for raw in story["components"]:
            child = ElementTree.fromstring(raw)
            _remap_resource_refs(child, refs)
            if child.tag in {"video", "audio"} and _seconds(child, "duration") <= 0:
                child.set("duration", from_rational_time(duration))
            element.append(child)
        return True

    def _element_for_mc_clip(self, clip):
        if not _version_at_least(self.fcpxml_version, "1.1"):
            raise NotImplementedError(
                "FCPXML v1.0 does not support mc-clip items."
            )
        id_map = self._append_preserved_resource_xml(
            clip.metadata.get(META_NAMESPACE, {}).get("resource_xml")
        )
        media_id = self._ensure_raw_media_resource(clip, id_map=id_map)
        attrs = dict(clip.metadata.get(META_NAMESPACE, {}).get("mc_clip", {}).get("attrs", {}))
        if clip.name:
            attrs["name"] = clip.name
        else:
            attrs.setdefault("name", "")
        attrs["ref"] = media_id
        duration = _safe_item_duration(clip)
        attrs["duration"] = from_rational_time(duration)
        if clip.parent() is not None:
            attrs["offset"] = self._primary_offset(clip, duration)
        else:
            attrs.setdefault("offset", self._primary_offset(clip, duration))
        if clip.source_range is not None:
            attrs["start"] = from_rational_time(clip.source_range.start_time)
        element = ElementTree.Element("mc-clip", {k: v for k, v in attrs.items() if v != ""})
        self._append_common_children(
            element,
            clip,
            anchor_xml_keys=("mc_source_xml", "anchor_xml"),
            resource_id_map=id_map,
        )
        return element

    def _element_for_audition(self, item, default_format_id, top_level=False, track_kind=None):
        audition_meta = item.metadata.get(META_NAMESPACE, {}).get("audition", {})
        raw_attrs = dict(audition_meta.get("attrs", {}))
        allowed = {"lane", "offset"}
        if _version_at_least(self.fcpxml_version, "1.6"):
            allowed.add("modDate")
        attrs = {k: v for k, v in raw_attrs.items() if k in allowed and v != ""}
        if item.parent() is not None:
            attrs["offset"] = self._primary_offset(item, _safe_item_duration(item))
        id_map = self._append_preserved_resource_xml(audition_meta.get("resource_xml"))
        element = ElementTree.Element("audition", attrs)
        active_item = copy.deepcopy(item)
        active_item.metadata.setdefault(META_NAMESPACE, {}).pop("audition", None)
        active_element = self._element_for_track_item(
            active_item,
            default_format_id,
            top_level=top_level,
            track_kind=track_kind,
        )
        if item.parent() is not None and not attrs.get("offset"):
            element.set("offset", active_element.get("offset", "0s"))
        active_element.attrib.pop("offset", None)
        active_element.attrib.pop("lane", None)
        element.append(active_element)
        for raw_xml in audition_meta.get("alternatives_xml") or []:
            alt_element = ElementTree.fromstring(raw_xml)
            _remap_resource_refs(alt_element, id_map)
            element.append(alt_element)
        return element

    def _element_for_asset_clip(self, clip, track_kind=None):
        ref_id = self._ensure_asset_resource(clip, track_kind=track_kind)
        story_attrs = dict(clip.metadata.get(META_NAMESPACE, {}).get("story", {}).get("attrs", {}))
        asset_clip_attrs = {}
        if clip.media_reference is not None:
            asset_clip_attrs = dict(
                clip.media_reference.metadata.get(META_NAMESPACE, {})
                .get("asset_clip", {})
                .get("attrs", {})
            )
        attrs = {**story_attrs, **asset_clip_attrs}
        if attrs.get("srcEnable") == "video":
            attrs.pop("audioStart", None)
            attrs.pop("audioDuration", None)
        if clip.name:
            attrs["name"] = clip.name
        else:
            attrs.setdefault("name", "")
        attrs["ref"] = ref_id
        duration = _safe_item_duration(clip)
        attrs["duration"] = from_rational_time(duration)
        if clip.parent() is not None:
            attrs["offset"] = self._primary_offset(clip, duration)
        effective = clip.source_range or self._available_range_for_clip(clip)
        attrs["start"] = from_rational_time(effective.start_time)
        if _version_at_least(self.fcpxml_version, ASSET_CLIP_VERSION_MIN):
            attrs["format"] = self._ensure_format_for_clip(clip)
        else:
            attrs.pop("format", None)
        element = ElementTree.Element("asset-clip", {k: v for k, v in attrs.items() if v != ""})
        self._append_common_children(element, clip, track_kind=track_kind)
        return element

    def _element_for_live_drawing(self, clip, track_kind=None):
        fcpx_meta = clip.metadata.get(META_NAMESPACE, {})
        story_meta = fcpx_meta.get("story", {})
        story_attrs = dict(story_meta.get("attrs", {}))
        story_attrs.pop("lane", None)
        allowed_attrs = {
            "name",
            "offset",
            "start",
            "duration",
            "enabled",
            "role",
            "animationType",
        }
        attrs = {k: v for k, v in story_attrs.items() if k in allowed_attrs and v != ""}
        duration = _safe_item_duration(clip)
        if clip.name:
            attrs["name"] = clip.name
        else:
            attrs.setdefault("name", "")
        attrs["duration"] = from_rational_time(duration)
        if clip.parent() is not None:
            attrs["offset"] = self._primary_offset(clip, duration)
        else:
            attrs.setdefault("offset", self._primary_offset(clip, duration))
        if clip.source_range is not None and clip.source_range.start_time.value != 0:
            attrs["start"] = from_rational_time(clip.source_range.start_time)
        media_ref = getattr(clip, "media_reference", None)
        if isinstance(media_ref, otio.schema.ExternalReference) and media_ref.target_url:
            locator_meta = media_ref.metadata.get(META_NAMESPACE, {}).get("locator", {})
            attrs["dataLocator"] = self._ensure_locator_resource(
                raw_locator_xml=locator_meta.get("raw_xml"),
                url=media_ref.target_url,
                attrs=locator_meta.get("attrs"),
            )
        element = ElementTree.Element(
            "live-drawing", {k: v for k, v in attrs.items() if v != ""}
        )
        _append_raw_xml(element, story_meta.get("param_xml"))
        self._append_common_children(element, clip, track_kind=track_kind)
        return element

    def _element_for_generator(self, clip):
        generator = clip.media_reference
        parameters = generator.parameters or {}
        effect_name = parameters.get("effect_name") or generator.name or clip.name or "Generator"
        effect_uid = parameters.get("effect_uid") or generator.generator_kind or effect_name
        if not effect_uid or effect_uid == "fcpx.title":
            effect_uid = effect_name
        effect_id = self._ensure_effect_resource(
            effect_name,
            {
                "name": effect_name,
                "uid": effect_uid,
                "src": parameters.get("effect_src", ""),
            },
        )
        duration = _safe_item_duration(clip)
        element = ElementTree.Element(
            "clip",
            {
                "name": _xml_text(clip.name or effect_name),
                "offset": self._primary_offset(clip, duration),
                "duration": from_rational_time(duration),
            },
        )
        media_start = None
        if clip.source_range is not None and clip.source_range.start_time.value != 0:
            media_start = from_rational_time(clip.source_range.start_time)
            element.set("start", media_start)
        video_attrs = {
            "ref": effect_id,
            "offset": media_start or "0s",
            "duration": from_rational_time(duration),
        }
        if media_start:
            video_attrs["start"] = media_start
        story = clip.metadata.get(META_NAMESPACE, {}).get("story", {})
        if self._append_components(element, story, effect_id, duration):
            self._append_common_children(element, clip)
            return element
        video_el = ElementTree.SubElement(element, "video", video_attrs)
        if self.fcpxml_version == "1.0" or _version_at_least(self.fcpxml_version, "1.3"):
            _append_raw_xml(video_el, parameters.get("param_xml"))
        self._append_common_children(element, clip)
        return element

    def _element_for_title(self, clip):
        generator = clip.media_reference
        parameters = generator.parameters or {}
        effect_name = parameters.get("effect_name") or generator.name or clip.name or "Basic Title"
        effect_uid = parameters.get("effect_uid") or ""
        if not effect_uid or effect_uid == "fcpx.title":
            effect_uid = effect_name
        effect_resource = {
            "name": effect_name,
            "uid": effect_uid,
            "src": parameters.get("effect_src", ""),
        }
        effect_id = self._ensure_effect_resource(effect_resource["name"], effect_resource)
        attrs = dict(clip.metadata.get(META_NAMESPACE, {}).get("story", {}).get("attrs", {}))
        if clip.name:
            attrs["name"] = clip.name
        else:
            attrs.setdefault("name", "")
        attrs["ref"] = effect_id
        duration = _safe_item_duration(clip)
        attrs["duration"] = from_rational_time(duration)
        if clip.parent() is not None:
            attrs["offset"] = self._primary_offset(clip, duration)
        else:
            attrs.setdefault("offset", self._primary_offset(clip, duration))
        if clip.source_range is not None and clip.source_range.start_time.value != 0:
            attrs["start"] = from_rational_time(clip.source_range.start_time)
        element = ElementTree.Element("title", {k: v for k, v in attrs.items() if v != ""})
        text_xml = parameters.get("text_xml")
        text_style_def_xml = parameters.get("text_style_def_xml")
        if not text_xml:
            text_xml, text_style_def_xml = self._default_title_text(
                _xml_text(clip.name or generator.name or "Title") or "Title"
            )
        if _version_at_most(self.fcpxml_version, "1.2"):
            flattened = []
            for raw_xml in text_xml:
                text_el = ElementTree.fromstring(raw_xml)
                if len(text_el) > 0 or text_el.attrib:
                    flat = ElementTree.Element("text")
                    flat.text = "".join(text_el.itertext())
                    flattened.append(_raw_xml(flat))
                else:
                    flattened.append(raw_xml)
            text_xml = flattened
            text_style_def_xml = []
        if _version_at_least(self.fcpxml_version, "1.3"):
            _append_raw_xml(element, parameters.get("param_xml"))
        _append_raw_xml(element, text_xml)
        if _version_at_least(self.fcpxml_version, "1.3"):
            _append_raw_xml(element, text_style_def_xml)
        self._append_common_children(
            element,
            clip,
            leading_children_position="append",
        )
        return element

    def _default_title_text(self, text_value):
        if not _version_at_least(self.fcpxml_version, "1.3"):
            return [f"<text>{xml_escape(_xml_text(text_value))}</text>"], []
        style_id = "ts_default"
        text_style_def = (
            f'<text-style-def id="{style_id}">'
            '<text-style font="Helvetica" fontSize="63"/>'
            "</text-style-def>"
        )
        text_xml = (
            f'<text><text-style ref="{style_id}">{xml_escape(_xml_text(text_value))}</text-style></text>'
        )
        return [text_xml], [text_style_def]

    def _append_audio_source_xml(self, parent, raw_xml_strings, resource_map):
        for raw_xml in raw_xml_strings or []:
            source_el = ElementTree.fromstring(raw_xml)
            for fa in source_el.findall(".//filter-audio"):
                orig_ref = fa.get("ref", "")
                if orig_ref in resource_map:
                    res_payload = dict(resource_map[orig_ref])
                    fa.set(
                        "ref",
                        self._ensure_effect_resource(
                            res_payload.get("name", fa.get("name", "")),
                            res_payload,
                        ),
                    )
            parent.append(source_el)

    def _append_common_children(
        self,
        element,
        item,
        include_markers=True,
        anchor_xml_keys=(),
        leading_children_position="prepend",
        track_kind=None,
        resource_id_map=None,
    ):
        fcpx_meta = item.metadata.get(META_NAMESPACE, {})
        leading_children = []
        trailing_filter_children = []

        if not getattr(item, "enabled", True):
            element.set("enabled", "0")

        note = fcpx_meta.get("note")
        if note:
            note_element = ElementTree.SubElement(element, "note")
            note_element.text = note
            leading_children.append(note_element)
            element.remove(note_element)

        emitted_tags = set()
        for effect in getattr(item, "effects", []):
            category, effect_element = self._effect_element(
                effect,
                item=item,
                track_kind=track_kind,
            )
            if effect_element is None:
                continue
            emitted_tags.add(effect_element.tag)
            if category == "pre_story":
                leading_children.append(effect_element)
            else:
                trailing_filter_children.append(effect_element)

        if (
            "conform-rate" not in emitted_tags
            and "timeMap" not in emitted_tags
            and fcpx_meta.get("conform_rate")
            and _version_at_least(self.fcpxml_version, "1.3")
        ):
            leading_children.append(
                ElementTree.Element("conform-rate", dict(fcpx_meta["conform_rate"]))
            )
        if "timeMap" not in emitted_tags and fcpx_meta.get("time_map"):
            time_map_el = self._time_map_element(fcpx_meta["time_map"])
            if time_map_el is not None:
                leading_children.append(time_map_el)

        if leading_children_position == "prepend":
            for child in reversed(leading_children):
                element.insert(0, child)
        else:
            for child in leading_children:
                element.append(child)

        if _version_at_least(self.fcpxml_version, "1.8"):
            _append_raw_xml(element, fcpx_meta.get("captions"))
        for key in anchor_xml_keys:
            for raw_xml in fcpx_meta.get(key) or []:
                anchor_el = ElementTree.fromstring(raw_xml)
                _remap_resource_refs(anchor_el, resource_id_map)
                element.append(anchor_el)

        if include_markers:
            for marker in getattr(item, "markers", []):
                if getattr(marker, "marked_range", None) is None:
                    continue
                element.append(self._marker_element(marker, item))
            _append_raw_xml(element, fcpx_meta.get("raw_marker_items"))
            if fcpx_meta.get("keywords"):
                for keyword in fcpx_meta["keywords"]:
                    kw_attrs = dict(keyword)
                    if self.fcpxml_version == "1.0":
                        kw_attrs.pop("note", None)
                    ElementTree.SubElement(element, "keyword", kw_attrs)
            if fcpx_meta.get("ratings"):
                for rating in fcpx_meta["ratings"]:
                    rt_attrs = dict(rating)
                    if self.fcpxml_version == "1.0":
                        rt_attrs.pop("note", None)
                    if _version_at_most(self.fcpxml_version, "1.2"):
                        rt_attrs.pop("name", None)
                    ElementTree.SubElement(element, "rating", rt_attrs)

        audio_res_map = fcpx_meta.get("audio_source_resources", {})
        if _version_at_least(self.fcpxml_version, "1.2") and _version_at_most(
            self.fcpxml_version, "1.5"
        ):
            if element.tag in {"clip", "ref-clip"}:
                _append_raw_xml(element, fcpx_meta.get("legacy_audio_source_xml"))
        if _version_at_least(self.fcpxml_version, "1.6"):
            if element.tag in {"clip", "asset-clip"}:
                self._append_audio_source_xml(
                    element,
                    fcpx_meta.get("audio_channel_source_xml"),
                    audio_res_map,
                )
            if element.tag == "ref-clip":
                self._append_audio_source_xml(
                    element,
                    fcpx_meta.get("audio_role_source_xml"),
                    audio_res_map,
                )
            if element.tag == "sync-clip":
                self._append_audio_source_xml(
                    element,
                    fcpx_meta.get("sync_source_xml"),
                    audio_res_map,
                )

        for filter_element in trailing_filter_children:
            element.append(filter_element)

        metadata_entries = fcpx_meta.get("metadata")
        if metadata_entries and _version_at_least(self.fcpxml_version, "1.2"):
            element.append(self._metadata_element(metadata_entries))

    def _normalize_preserved_resource(self, resource_element):
        if resource_element.tag == "asset":
            if not _version_at_least(self.fcpxml_version, ASSET_FORMAT_VERSION_MIN):
                resource_element.attrib.pop("format", None)
            if _version_at_least(self.fcpxml_version, MEDIA_REP_VERSION_MIN):
                src = resource_element.attrib.pop("src", None)
                if resource_element.find("./media-rep") is None:
                    rep = ElementTree.Element(
                        "media-rep",
                        {
                            "kind": "original-media",
                            "src": _fcpx_media_src(
                                src,
                                resource_element.get("name") or "media",
                            ),
                        },
                    )
                    resource_element.insert(0, rep)
                for bookmark in list(resource_element.findall("./bookmark")):
                    resource_element.remove(bookmark)
            else:
                if not resource_element.get("src"):
                    rep = _original_media(resource_element)
                    resource_element.set(
                        "src",
                        _fcpx_media_src(
                            None if rep is None else rep.get("src"),
                            resource_element.get("name") or "media",
                        ),
                    )
                for rep in list(resource_element.findall("./media-rep")):
                    resource_element.remove(rep)
                if _version_at_most(self.fcpxml_version, "1.1"):
                    for child in list(resource_element):
                        if child.tag in {"bookmark", "metadata"}:
                            resource_element.remove(child)
        elif resource_element.tag == "effect":
            if _version_at_most(self.fcpxml_version, "1.5"):
                resource_element.attrib.pop("src", None)
            if not resource_element.get("uid"):
                resource_element.set(
                    "uid",
                    resource_element.get("name")
                    or resource_element.get("id")
                    or "effect",
                )
        elif resource_element.tag == "format":
            allowed_format = _allowed_format_attrs(self.fcpxml_version)
            for key in list(resource_element.attrib):
                if key not in allowed_format:
                    resource_element.attrib.pop(key, None)

    def _append_preserved_resource_xml(self, raw_resource_xml):
        # References can point forward, including from one media to another.
        # Reserve the entire bundle before touching any IDREF in its subtrees.
        bundle = tuple(raw_resource_xml or ())
        if not bundle:
            return {}
        if bundle in self.preserved_resources:
            return self.preserved_resources[bundle].copy()
        resources = self._ensure_resource_element()
        parsed = [ElementTree.fromstring(raw) for raw in bundle]
        allowed = _dtd_rules(self.fcpxml_version).children["resources"]
        parsed = [node for node in parsed if node.tag in allowed]
        remap = {}
        pending = []
        reserved = {node.get("id") for node in parsed}
        self.used_resource_ids.update(reserved)
        for node in parsed:
            self._normalize_preserved_resource(node)
            original = node.get("id")
            if node.tag == "locator":
                remap[original] = self._ensure_locator_resource(_raw_xml(node))
                continue
            existing = self._resource_with_id(original)
            if existing is not None:
                # A matching subtree is reusable only if its own references
                # cannot change during this pass.
                dependent = any(key in part.attrib for part in node.iter() for key in ("format", "ref", "dataLocator"))
                if not dependent and _resource_signature(existing) == _resource_signature(node):
                    continue
                new_id = self._resource_id_generator()
                self.used_resource_ids.add(new_id)
                remap[original] = new_id
                node.set("id", new_id)
            pending.append(node)
        for node in pending:
            _remap_resource_refs(node, remap)
            resources.append(node)
        self.preserved_resources[bundle] = remap.copy()
        return remap

    def _resource_with_id(self, resource_id):
        if not resource_id or self.resource_element is None:
            return None
        return _find_child_by_attr(self.resource_element, "id", resource_id)

    def _synthesize_time_map(self, item, time_scalar):
        duration = (
            _safe_item_duration(item)
            if item is not None
            else otio.opentime.RationalTime(1, DEFAULT_FRAME_RATE)
        )
        rate = duration.rate or DEFAULT_FRAME_RATE
        start_time = (
            item.source_range.start_time
            if item is not None and getattr(item, "source_range", None) is not None
            else otio.opentime.RationalTime(0, rate)
        )
        start_frac = _rational_fraction(start_time)
        dur_frac = max(_rational_fraction(duration), Fraction(0, 1))
        if dur_frac == 0:
            dur_frac = Fraction(1, 1)
        try:
            scalar_float = float(time_scalar)
        except (TypeError, ValueError):
            scalar_float = 1.0
        if not math.isfinite(scalar_float):
            scalar_float = 1.0
        scalar = Fraction(str(scalar_float)).limit_denominator(1000000)
        end_frac = start_frac + (dur_frac * scalar)
        return self._time_map_element(
            {
                "attrs": {},
                "points": [
                    {
                        "time": "0s",
                        "value": _signed_fraction_to_fcpx_time(start_frac),
                        "interp": "linear",
                    },
                    {
                        "time": _fraction_to_fcpx_time(dur_frac),
                        "value": _signed_fraction_to_fcpx_time(end_frac),
                        "interp": "linear",
                    },
                ],
            }
        )

    def _effect_element(self, effect, item=None, track_kind=None):
        if isinstance(effect, otio.schema.FreezeFrame):
            time_map = effect.metadata.get(META_NAMESPACE, {}).get("time_map")
            if time_map:
                return "pre_story", self._time_map_element(time_map)
            return "pre_story", self._synthesize_time_map(item, 0.0)
        if isinstance(effect, otio.schema.LinearTimeWarp):
            fcpx_meta = effect.metadata.get(META_NAMESPACE, {})
            if effect.time_scalar != fcpx_meta.get("imported_scalar", effect.time_scalar):
                return "pre_story", self._synthesize_time_map(item, effect.time_scalar)
            if fcpx_meta.get("conform_rate"):
                if _version_at_least(self.fcpxml_version, "1.3"):
                    return "pre_story", ElementTree.Element(
                        "conform-rate",
                        dict(fcpx_meta["conform_rate"]),
                    )
                return "pre_story", self._synthesize_time_map(item, effect.time_scalar)
            if fcpx_meta.get("time_map"):
                return "pre_story", self._time_map_element(fcpx_meta.get("time_map"))
            return "pre_story", self._synthesize_time_map(item, effect.time_scalar)

        fcpx_meta = effect.metadata.get(META_NAMESPACE, {})
        tag = fcpx_meta.get("element")
        if tag in {"filter", "filter-video", "filter-audio"}:
            if _version_at_most(self.fcpxml_version, GENERIC_FILTER_VERSION_MAX):
                return "filter", self._legacy_filter_element(fcpx_meta)
            out_tag = tag
            if tag == "filter":
                out_tag = (
                    "filter-audio"
                    if track_kind == otio.schema.TrackKind.Audio
                    else "filter-video"
                )
            return "filter", self._effect_xml_from_payload(out_tag, fcpx_meta)
        if tag == "object-tracker":
            if not _version_at_least(self.fcpxml_version, "1.10"):
                return None, None
            raw_xml = fcpx_meta.get("raw_xml")
            if not raw_xml:
                return None, None
            ot_el = ElementTree.fromstring(raw_xml)
            locator_resources = fcpx_meta.get("locator_resources", {})
            for shape in ot_el.findall("./tracking-shape"):
                orig_loc = shape.get("dataLocator", "")
                if orig_loc and orig_loc in locator_resources:
                    shape.set(
                        "dataLocator",
                        self._ensure_locator_resource(
                            raw_locator_xml=locator_resources[orig_loc]
                        ),
                    )
            return "pre_story", ot_el
        if tag == "filter-video-mask":
            if not _version_at_least(self.fcpxml_version, "1.5"):
                return None, None
            raw_xml = fcpx_meta.get("raw_xml")
            if not raw_xml:
                return None, None
            mask_el = ElementTree.fromstring(raw_xml)
            filter_resources = fcpx_meta.get("filter_resources", {})
            for fv in mask_el.findall("./filter-video"):
                orig_ref = fv.get("ref", "")
                res_payload = dict(filter_resources.get(orig_ref, {}))
                fv.set(
                    "ref",
                    self._ensure_effect_resource(
                        res_payload.get("name", fv.get("name", "")),
                        res_payload,
                    ),
                )
            if _version_at_most(self.fcpxml_version, "1.9"):
                for node in mask_el.iter():
                    node.attrib.pop("tracking", None)
            return "filter", mask_el
        if tag and tag.startswith("adjust-"):
            if tag not in _dtd_rules(self.fcpxml_version).children:
                return None, None
            adjust_element = ElementTree.Element(
                tag,
                dict(fcpx_meta.get("attrs", {})),
            )
            adjust_element.attrib.pop("dataLocator", None)
            if fcpx_meta.get("locator_xml"):
                adjust_element.set("dataLocator", self._ensure_locator_resource(fcpx_meta["locator_xml"]))
            params_xml = fcpx_meta.get("params_xml")
            if params_xml:
                _append_raw_xml(adjust_element, params_xml)
            else:
                for param in fcpx_meta.get("params", []):
                    ElementTree.SubElement(adjust_element, "param", dict(param))
            _append_raw_xml(adjust_element, fcpx_meta.get("raw_children"))
            if _version_at_most(self.fcpxml_version, "1.9"):
                for node in adjust_element.iter():
                    node.attrib.pop("tracking", None)
            return "pre_story", adjust_element
        return None, None

    def _legacy_filter_element(self, payload):
        resource = payload.get("resource", {})
        attrs = dict(payload.get("attrs", {}))
        attrs["ref"] = self._ensure_effect_resource(
            resource.get("name", attrs.get("name", "")),
            resource,
        )
        element = ElementTree.Element("filter", {k: v for k, v in attrs.items() if k != "name" and v != ""})
        if self.fcpxml_version == "1.0":
            params_xml = payload.get("params_xml")
            if params_xml:
                _append_raw_xml(element, params_xml)
            else:
                for param in payload.get("params", []):
                    ElementTree.SubElement(element, "param", dict(param))
        return element

    def _time_map_element(self, payload):
        if not payload:
            return None
        time_map = ElementTree.Element("timeMap", dict(payload.get("attrs", {})))
        for point in payload.get("points", []):
            point_attrs = dict(point)
            point_attrs.setdefault("interp", "smooth2")
            if _version_at_most(self.fcpxml_version, "1.2"):
                if point_attrs.get("interp") == "smooth2":
                    point_attrs["interp"] = "smooth"
                point_attrs.pop("inTime", None)
                point_attrs.pop("outTime", None)
            ElementTree.SubElement(time_map, "timept", point_attrs)
        return time_map

    def _marker_element(self, marker, item=None):
        start = marker.marked_range.start_time
        duration = marker.marked_range.duration
        bounds = None
        if item is not None and getattr(item, "source_range", None) is not None:
            bounds = item.source_range
        bound_start = (
            bounds.start_time
            if bounds is not None
            else otio.opentime.RationalTime(0, start.rate or DEFAULT_FRAME_RATE)
        )
        bound_end = bounds.end_time_exclusive() if bounds is not None else None
        start, duration = _clamp_time_range(start, duration, bound_start, bound_end)
        return self._marker_element_from_times(marker, start, duration)

    def _marker_element_from_times(self, marker, start, duration):
        value = _xml_text(marker.name) or "Marker"
        attrs = {
            "start": from_rational_time(start),
            "duration": from_rational_time(duration),
            "value": value,
        }
        if marker.color == otio.schema.MarkerColor.GREEN:
            attrs["completed"] = "1"
        elif marker.color == otio.schema.MarkerColor.RED:
            attrs["completed"] = "0"
        if _version_at_least(self.fcpxml_version, "1.1"):
            note = getattr(marker, "comment", None)
            if note is None:
                note = marker.metadata.get(META_NAMESPACE, {}).get("attrs", {}).get("note", "")
            cleaned_note = _xml_text(note)
            if cleaned_note:
                attrs["note"] = cleaned_note
        return ElementTree.Element("marker", attrs)

    def _metadata_element(self, metadata_entries):
        metadata_element = ElementTree.Element("metadata")
        for entry in metadata_entries:
            md_attrs = {k: str(v) for k, v in entry.items() if k != "array" and v is not None}
            md_element = ElementTree.SubElement(metadata_element, "md", md_attrs)
            if "array" in entry and entry["array"] is not None:
                array_element = ElementTree.SubElement(md_element, "array")
                for child in entry["array"]:
                    child_element = ElementTree.SubElement(
                        array_element,
                        child.get("tag", "string"),
                        dict(child.get("attrs", {})),
                    )
                    child_element.text = child.get("text", "")
        return metadata_element

    def _ensure_media_resource(self, stack):
        if id(stack) in self.media_ids:
            return self.media_ids[id(stack)]
        media_attrs = dict(stack.metadata.get(META_NAMESPACE, {}).get("media", {}).get("attrs", {}))
        preserved_media_id = media_attrs.pop("id", "")
        preserved_uid = media_attrs.get("uid", "")
        sequence = None
        if preserved_media_id and not preserved_uid:
            # References have independent trims and display names. Share the
            # resource only while their underlying sequences still agree.
            self.used_resource_ids.add(preserved_media_id)
            sequence = self._stack_to_sequence(stack)
            key = (preserved_media_id, tuple(sorted(media_attrs.items())), _resource_signature(sequence))
            if key in self.compound_ids:
                self.media_ids[id(stack)] = self.compound_ids[key]
                return self.compound_ids[key]
        media_id = preserved_media_id or self._resource_id_generator()
        existing_media = self._resource_with_id(media_id)
        if existing_media is not None:
            if (
                existing_media.tag == "media"
                and preserved_uid
                and existing_media.get("uid") == preserved_uid
            ):
                self.media_ids[id(stack)] = media_id
                self.used_resource_ids.add(media_id)
                return media_id
            media_id = self._resource_id_generator()
        media_attrs["id"] = media_id
        if not preserved_media_id:
            media_attrs.setdefault("name", stack.name)
        self.used_resource_ids.add(media_id)
        media_element = ElementTree.SubElement(self._ensure_resource_element(), "media", media_attrs)
        if sequence is None:
            sequence = self._stack_to_sequence(stack)
        else:
            self.compound_ids[key] = media_id
        media_element.append(sequence)
        self.media_ids[id(stack)] = media_id
        return media_id

    def _ensure_raw_media_resource(self, clip, id_map=None):
        if id(clip) in self.media_ids:
            return self.media_ids[id(clip)]
        fcpx_meta = clip.metadata.get(META_NAMESPACE, {})
        media_attrs = dict(fcpx_meta.get("media", {}).get("attrs", {}))
        preserved_media_id = media_attrs.pop("id", "")
        if id_map and preserved_media_id in id_map:
            preserved_media_id = id_map[preserved_media_id]
        media_id = preserved_media_id or self._resource_id_generator()
        existing_media = self._resource_with_id(media_id)
        preserved_uid = media_attrs.get("uid", "")
        if existing_media is not None:
            if (
                existing_media.tag == "media"
                and (not preserved_uid or existing_media.get("uid") == preserved_uid)
                and existing_media.get("name", "") == media_attrs.get("name", "")
            ):
                self.media_ids[id(clip)] = media_id
                self.used_resource_ids.add(media_id)
                return media_id
            media_id = self._resource_id_generator()
        media_attrs["id"] = media_id
        media_attrs.setdefault("name", clip.name)
        self.used_resource_ids.add(media_id)
        media_element = ElementTree.SubElement(self._ensure_resource_element(), "media", media_attrs)
        if fcpx_meta.get("multicam_xml"):
            child_el = ElementTree.fromstring(fcpx_meta["multicam_xml"])
            _remap_resource_refs(child_el, id_map)
            media_element.append(child_el)
        elif fcpx_meta.get("media_sequence_xml"):
            child_el = ElementTree.fromstring(fcpx_meta["media_sequence_xml"])
            _remap_resource_refs(child_el, id_map)
            media_element.append(child_el)
        else:
            raise NotImplementedError(
                "mc-clip items require preserved media or multicam metadata to write."
            )
        self.media_ids[id(clip)] = media_id
        return media_id

    def _ensure_effect_resource(self, name, resource_payload):
        resource_payload = dict(resource_payload or {})
        uid = resource_payload.get("uid") or name
        src = resource_payload.get("src", "") if _version_at_least(self.fcpxml_version, "1.6") else ""
        key = (name, uid, src)
        if key in self.effect_ids:
            return self.effect_ids[key]
        effect_id = resource_payload.pop("id", "") or self._resource_id_generator()
        if not uid:
            uid = effect_id
        existing_effect = self._resource_with_id(effect_id)
        if existing_effect is not None:
            if (
                existing_effect.tag == "effect"
                and existing_effect.get("name", "") == name
                and existing_effect.get("uid", "") == uid
                and existing_effect.get("src", "") == src
            ):
                self.effect_ids[key] = effect_id
                self.used_resource_ids.add(effect_id)
                return effect_id
            effect_id = self._resource_id_generator()
            if not resource_payload.get("uid") and not name:
                uid = effect_id
        effect_attrs = {
            "id": effect_id,
            "name": name,
            "uid": uid,
        }
        if src:
            effect_attrs["src"] = src
        ElementTree.SubElement(self._ensure_resource_element(), "effect", effect_attrs)
        self.effect_ids[key] = effect_id
        self.used_resource_ids.add(effect_id)
        return effect_id

    def _ensure_locator_resource(self, raw_locator_xml=None, url=None, attrs=None):
        if raw_locator_xml:
            locator_element = ElementTree.fromstring(raw_locator_xml)
            if url:
                locator_element.set("url", url)
        else:
            locator_attrs = {
                k: v for k, v in dict(attrs or {}).items() if v is not None and v != ""
            }
            if url is not None:
                locator_attrs["url"] = url
            locator_element = ElementTree.Element("locator", locator_attrs)
        signature = _resource_signature(locator_element)
        if signature in self.locator_ids:
            return self.locator_ids[signature]
        locator_id = locator_element.get("id") or self._resource_id_generator()
        existing = self._resource_with_id(locator_id)
        if existing is not None:
            if _resource_signature(existing) == signature:
                self.locator_ids[signature] = locator_id
                self.used_resource_ids.add(locator_id)
                return locator_id
            locator_id = self._resource_id_generator()
        locator_element.set("id", locator_id)
        self._ensure_resource_element().append(locator_element)
        self.locator_ids[signature] = locator_id
        self.used_resource_ids.add(locator_id)
        return locator_id

    @staticmethod
    def _asset_element_source(asset_element):
        source = asset_element.get("src")
        if source:
            return source
        original_media = _original_media(asset_element)
        if original_media is None:
            return ""
        return original_media.get("src", "")

    def _ensure_asset_resource(self, clip, track_kind=None):
        media_reference = clip.media_reference
        available_range = self._available_range_for_clip(clip)
        format_id = self._ensure_format_for_clip(clip)
        start_str = from_rational_time(available_range.start_time)
        dur_str = from_rational_time(available_range.duration)
        if media_reference is None or media_reference.is_missing_reference:
            key = (clip.name, "missing", start_str, dur_str, format_id)
            target_url = _fcpx_media_src(None, clip.name or "media")
            asset_meta = {}
        else:
            asset_meta = media_reference.metadata.get(META_NAMESPACE, {}).get("asset", {})
            raw_target_url = getattr(media_reference, "target_url", None)
            target_url = _fcpx_media_src(raw_target_url, clip.name or "media")
            key = (target_url, start_str, dur_str, format_id)

        if key in self.asset_ids:
            asset_id = self.asset_ids[key]
            self._upgrade_asset_av_flags(asset_id, clip, track_kind=track_kind)
            return asset_id

        asset_attrs = dict(asset_meta.get("attrs", {}))
        preserved_asset_id = asset_attrs.pop("id", "")
        asset_attrs.pop("src", None)
        asset_id = preserved_asset_id or self._resource_id_generator()
        existing_asset = self._resource_with_id(asset_id)
        if existing_asset is not None:
            if (
                existing_asset.tag == "asset"
                and self._asset_element_source(existing_asset) == target_url
                and existing_asset.get("start", "0s") == start_str
                and existing_asset.get("duration", "0s") == dur_str
            ):
                self.asset_ids[key] = asset_id
                self.used_resource_ids.add(asset_id)
                self._upgrade_asset_av_flags(asset_id, clip, track_kind=track_kind)
                return asset_id
            asset_id = self._resource_id_generator()
        asset_attrs["id"] = asset_id
        asset_attrs.setdefault("name", clip.name)
        if _version_at_least(self.fcpxml_version, ASSET_FORMAT_VERSION_MIN):
            asset_attrs["format"] = format_id
        else:
            asset_attrs.pop("format", None)
        asset_attrs["start"] = start_str
        asset_attrs["duration"] = dur_str
        asset_attrs.setdefault("hasVideo", "0")
        asset_attrs.setdefault("hasAudio", "0")
        effective_kind = (
            track_kind
            if track_kind is not None
            else (getattr(clip.parent(), "kind", None) if clip.parent() is not None else None)
        )
        if clip.parent() is None and track_kind is None:
            asset_attrs["hasVideo"] = "1"
            asset_attrs["hasAudio"] = "1"
        elif effective_kind == otio.schema.TrackKind.Audio:
            asset_attrs["hasAudio"] = "1"
        else:
            asset_attrs["hasVideo"] = "1"
        asset_element = ElementTree.SubElement(self._ensure_resource_element(), "asset", asset_attrs)

        if _version_at_least(self.fcpxml_version, MEDIA_REP_VERSION_MIN):
            stored_reps = asset_meta.get("media_reps") or []
            if stored_reps:
                media_reps = [dict(rep) for rep in stored_reps]
                if (
                    media_reference is not None
                    and not getattr(media_reference, "is_missing_reference", True)
                    and getattr(media_reference, "target_url", None)
                ):
                    updated_original = False
                    for rep in media_reps:
                        if rep.get("kind", "original-media") == "original-media":
                            rep["src"] = target_url
                            updated_original = True
                            break
                    if not updated_original:
                        media_reps[0]["src"] = target_url
            else:
                media_reps = [
                    {
                        "kind": "original-media",
                        "src": target_url or f"file:///tmp/{clip.name}",
                    }
                ]
            bookmarks = asset_meta.get("rep_bookmarks", [])
            for index, media_rep in enumerate(media_reps):
                rep_attrs = dict(media_rep)
                rep_attrs.setdefault("kind", "original-media")
                rep_attrs["src"] = _fcpx_media_src(
                    rep_attrs.get("src") or target_url,
                    clip.name or "media",
                )
                rep = ElementTree.SubElement(asset_element, "media-rep", rep_attrs)
                if index < len(bookmarks) and rep_attrs["src"] == stored_reps[index].get("src"):
                    _append_raw_xml(rep, bookmarks[index])
        else:
            asset_element.set("src", target_url or _fcpx_media_src(None, clip.name or "media"))
            if _version_at_least(self.fcpxml_version, "1.2"):
                _append_raw_xml(asset_element, asset_meta.get("bookmark_xml"))

        metadata_entries = asset_meta.get("metadata")
        if metadata_entries and _version_at_least(self.fcpxml_version, "1.2"):
            asset_element.append(self._metadata_element(metadata_entries))

        self.asset_ids[key] = asset_id
        self.used_resource_ids.add(asset_id)
        return asset_id

    def _upgrade_asset_av_flags(self, asset_id, clip, track_kind=None):
        """A shared asset must advertise every media kind that references it."""

        asset = self._resource_with_id(asset_id)
        if asset is None or asset.tag != "asset":
            return
        parent = clip.parent()
        effective_kind = (
            track_kind
            if track_kind is not None
            else (getattr(parent, "kind", None) if parent is not None else None)
        )
        if parent is None and track_kind is None:
            wants_video = True
            wants_audio = True
        elif effective_kind == otio.schema.TrackKind.Audio:
            wants_video = False
            wants_audio = True
        else:
            wants_video = True
            wants_audio = False
        if wants_video:
            asset.set("hasVideo", "1")
        if wants_audio:
            asset.set("hasAudio", "1")

    def _ensure_format_for_stack(self, stack, timeline=None):
        seq_meta = {}
        if timeline is not None:
            seq_meta = timeline.metadata.get(META_NAMESPACE, {}).get("sequence", {})
        if not seq_meta.get("format"):
            seq_meta = stack.metadata.get(META_NAMESPACE, {}).get("sequence", {})
        saved_format = seq_meta.get("format")
        if saved_format:
            rate = _frame_rate_from_format_element(
                ElementTree.Element("format", dict(saved_format)),
                DEFAULT_FRAME_RATE,
            )
            return self._ensure_format(
                saved_format,
                rate,
                saved_format.get("name", "FFVideoFormatRateUndefined"),
            )

        ordered_tracks = [
            track for track in stack if track.kind == otio.schema.TrackKind.Video
        ] + [
            track for track in stack if track.kind != otio.schema.TrackKind.Video
        ]
        fallback_rate = DEFAULT_FRAME_RATE
        for track in ordered_tracks:
            for item in track:
                if isinstance(item, otio.schema.Clip):
                    return self._ensure_format_for_clip(item)
                if isinstance(item, otio.schema.Stack):
                    return self._ensure_format_for_stack(item)
                if fallback_rate == DEFAULT_FRAME_RATE:
                    dur = _safe_item_duration(item)
                    if dur.rate and math.isfinite(dur.rate) and dur.rate > 0:
                        fallback_rate = dur.rate
        return self._ensure_format({}, fallback_rate, "FFVideoFormatRateUndefined")

    def _ensure_format_for_clip(self, clip):
        format_attrs = {}
        if clip.media_reference is not None and not clip.media_reference.is_missing_reference:
            format_attrs = clip.media_reference.metadata.get(META_NAMESPACE, {}).get("asset", {}).get("format", {})
        if not format_attrs:
            format_attrs = clip.metadata.get(META_NAMESPACE, {}).get("format", {})
        rate = _safe_item_duration(clip).rate or DEFAULT_FRAME_RATE
        probed_width = ""
        probed_height = ""
        if format_attrs.get("name"):
            name = format_attrs.get("name")
        elif format_attrs:
            name = format_name(rate, getattr(getattr(clip, "media_reference", None), "target_url", "") or "")
        else:
            target = getattr(getattr(clip, "media_reference", None), "target_url", "") or ""
            probed_csv = _probe_video_csv(target)
            probed_width, probed_height = _dimensions_from_csv(probed_csv)
            name = _format_name_from_csv(rate, probed_csv)
        return self._ensure_format(format_attrs, rate, name, probed_width, probed_height)

    def _ensure_format(self, format_attrs, rate, fallback_name, probed_width="", probed_height=""):
        attrs = dict(format_attrs)
        preserved_format_id = attrs.pop("id", "")
        explicit_format = bool(format_attrs)
        matched = _match_frame_rate(rate)
        frame_duration = matched[0] if matched else None
        rate_token = matched[1] if matched else None
        if "frameDuration" not in attrs and frame_duration:
            attrs["frameDuration"] = frame_duration
        probed_name = fallback_name or ""
        if not explicit_format:
            if probed_name and probed_name != "FFVideoFormatRateUndefined":
                attrs["name"] = probed_name
                if probed_width and "width" not in attrs:
                    attrs["width"] = probed_width
                if probed_height and "height" not in attrs:
                    attrs["height"] = probed_height
            elif rate_token:
                attrs["name"] = f"FFVideoFormat1080p{rate_token}"
                if "width" not in attrs:
                    attrs["width"] = _DEFAULT_FORMAT_WIDTH
                if "height" not in attrs:
                    attrs["height"] = _DEFAULT_FORMAT_HEIGHT
            else:
                attrs["name"] = "FFVideoFormatRateUndefined"
        else:
            if not attrs.get("name"):
                attrs["name"] = probed_name or "FFVideoFormatRateUndefined"
        attrs.setdefault("name", "FFVideoFormatRateUndefined")
        allowed_format = _allowed_format_attrs(self.fcpxml_version) - {"id"}
        attrs = {k: v for k, v in attrs.items() if k in allowed_format}
        key = tuple(sorted(attrs.items()))
        if key in self.format_ids:
            return self.format_ids[key]
        format_id = preserved_format_id or self._resource_id_generator()
        existing_format = self._resource_with_id(format_id)
        if existing_format is not None:
            if existing_format.tag == "format" and {
                k: v for k, v in existing_format.attrib.items() if k != "id"
            } == attrs:
                self.format_ids[key] = format_id
                self.used_resource_ids.add(format_id)
                return format_id
            format_id = self._resource_id_generator()
        attrs["id"] = format_id
        ElementTree.SubElement(self._ensure_resource_element(), "format", attrs)
        self.format_ids[key] = format_id
        self.used_resource_ids.add(format_id)
        return format_id

    def _available_range_for_clip(self, clip):
        media_reference = getattr(clip, "media_reference", None)
        available_range = None
        if media_reference is not None and not getattr(media_reference, "is_missing_reference", False):
            available_range = getattr(media_reference, "available_range", None)
        if available_range is not None:
            return available_range
        if getattr(clip, "source_range", None) is not None:
            return clip.source_range
        try:
            duration = clip.duration()
        except Exception:
            duration = otio.opentime.RationalTime(1, DEFAULT_FRAME_RATE)
        rate = duration.rate or DEFAULT_FRAME_RATE
        if duration.value <= 0:
            duration = otio.opentime.RationalTime(1, rate)
        return otio.opentime.TimeRange(
            start_time=otio.opentime.RationalTime(0, rate),
            duration=duration,
        )

    def _element_rate(self, element, default_format_id):
        format_id = element.get("format", default_format_id)
        if element.tag in {"asset-clip", "video", "audio"} and element.get("ref"):
            format_id = self._asset_format_id_for_resource(element.get("ref")) or format_id
        elif element.tag == "clip":
            child = _contained_media(element)
            if child is not None and child.get("ref"):
                format_id = self._asset_format_id_for_resource(child.get("ref")) or format_id
        return self._format_rate_from_id(format_id)

    def _asset_format_id_for_resource(self, asset_id):
        asset_element = _find_child_by_attr(self.resource_element, "id", asset_id, tag="asset")
        if asset_element is None:
            return None
        return asset_element.get("format")

    def _format_rate_from_id(self, format_id):
        format_element = _find_child_by_attr(self.resource_element, "id", format_id, tag="format")
        return _frame_rate_from_format_element(format_element, DEFAULT_FRAME_RATE)

    def _resource_id_generator(self):
        while True:
            self.resource_count += 1
            candidate = f"r{self.resource_count}"
            if candidate in self.used_resource_ids:
                continue
            return candidate

    def _resolve_document_ids(self):
        """Reserve every definition, then resolve references in instance scope.

        Resource IDs were allocated during construction. Projects, tracker
        shapes and styles share their namespace. A copied take or title may
        have its own copy of a definition, even when the reference comes first.
        """
        scopes = {}
        defaults = {("locator", loc.get("id")): loc.get("id") for loc in self.fcpx_xml.findall(".//resources/locator")}
        definitions = {"project", "tracking-shape", "text-style-def"}
        hosts = STORY_ITEM_TAGS | {"caption", "project"}

        def reserve(node, host):
            if node.tag in hosts:
                host = node
            if node.tag in definitions and node.get("id"):
                old = node.get("id")
                if node.tag == "text-style-def":
                    while True:
                        self.text_style_id_count += 1
                        new = f"ts_otio_{self.text_style_id_count}"
                        if new not in self.used_resource_ids:
                            break
                else:
                    new = old if old not in self.used_resource_ids else self._resource_id_generator()
                self.used_resource_ids.add(new)
                node.set("id", new)
                key = (node.tag, old)
                scopes.setdefault(host, {})[key] = new
                defaults.setdefault(key, new)
            for child in node:
                reserve(child, host)

        def resolve(node, scope):
            if node in scopes:
                scope = scope.copy()
                scope.update(scopes[node])
            for attr, tag in (("projectRef", "project"), ("tracking", "tracking-shape"), ("dataLocator", "locator"),
                              ("ref", "text-style-def")):
                if attr not in node.attrib or (attr == "ref" and node.tag != "text-style"):
                    continue
                key = (tag, node.get(attr))
                target = scope.get(key, defaults.get(key))
                if target:
                    node.set(attr, target)
                else:
                    del node.attrib[attr]
            for child in node:
                resolve(child, scope)

        reserve(self.fcpx_xml, self.fcpx_xml)
        resolve(self.fcpx_xml, {})


def read_from_string(input_str):
    """OTIO adapter entrypoint."""

    return FcpxXml(input_str).to_otio()


def read_from_file(filepath):
    """OTIO adapter entrypoint."""

    return read_from_string(_readable_fcpx_path(filepath).read_text(encoding="utf-8-sig"))


def write_to_string(input_otio, fcpxml_version=SUPPORTED_WRITE_VERSION):
    """OTIO adapter entrypoint."""

    return FcpxOtio(input_otio, fcpxml_version=fcpxml_version).to_xml()


def write_to_file(input_otio, filepath, fcpxml_version=SUPPORTED_WRITE_VERSION):
    """OTIO adapter entrypoint."""

    output_path = Path(filepath)
    is_package = output_path.suffix.lower() == ".fcpxmld"
    if is_package:
        if output_path.exists():
            raise FileExistsError(f"'{output_path}' exists, will not overwrite.")
        if not output_path.parent.exists():
            raise FileNotFoundError(
                f"Directory '{output_path.parent}' does not exist, cannot create "
                f"'{output_path}'."
            )
        if not output_path.parent.is_dir():
            raise NotADirectoryError(
                f"'{output_path.parent}' is not a directory, cannot create "
                f"'{output_path}'."
            )

    xml_string = write_to_string(input_otio, fcpxml_version=fcpxml_version)

    with tempfile.TemporaryDirectory(dir=str(output_path.parent)) as staging:
        staged = Path(staging) / output_path.name
        if is_package:
            staged.mkdir()
            (staged / FCPXMLD_INFO_FILENAME).write_text(xml_string, encoding="utf-8")
            if output_path.exists():
                raise FileExistsError(f"'{output_path}' exists, will not overwrite.")
            staged.rename(output_path)
        else:
            staged.write_text(xml_string, encoding="utf-8")
            staged.replace(output_path)
    return str(output_path)
