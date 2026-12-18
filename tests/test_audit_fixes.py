# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the OpenTimelineIO project

from collections import Counter
from pathlib import Path
import copy
import shutil
import subprocess
import xml.etree.ElementTree as ET

import opentimelineio as otio
import pytest

from otio_fcpxml_adapter.fcpxml import (
    META_NAMESPACE,
    SUPPORTED_VERSIONS,
    _format_name_from_csv,
    _frame_rate_from_format_element,
    _parse_text_rate_from_name,
    from_rational_time,
    to_rational_time,
    read_from_file,
    read_from_string,
    write_to_file,
    write_to_string,
)


TEST_DIR = Path(__file__).resolve().parent
SAMPLE_DIR = TEST_DIR / "sample_data"
DTD_DIR = SAMPLE_DIR / "DTDs"


def _dtd_path(version):
    return DTD_DIR / "FCPXMLv{}.dtd".format(version.replace(".", "_"))


def _assert_valid_dtd(xml_string, version):
    assert not _validation_errors(xml_string, version)


def _validation_errors(xml_string, version):
    xmllint = shutil.which("xmllint")
    if not xmllint:
        pytest.skip("xmllint is required for DTD validation")
    result = subprocess.run(
        [xmllint, "--noout", "--dtdvalid", _dtd_path(version).resolve().as_uri(), "-"],
        input=xml_string.encode("utf-8"),
        capture_output=True,
        check=False,
    )
    stderr = result.stderr.decode("utf-8", errors="replace")
    assert "Could not parse DTD" not in stderr and "parser error" not in stderr, stderr
    errors = Counter(
        line.split("validity error :", 1)[1].strip()
        for line in stderr.splitlines() if "validity error :" in line
    )
    assert not result.returncode or errors, f"xmllint failed without validity errors: {stderr}"
    return errors


def _make_clip(name, rate=25, start_frames=0, dur_frames=50, target_url=None):
    mr = otio.schema.ExternalReference(
        target_url=target_url or f"file:///tmp/{name}.mov",
        available_range=otio.opentime.TimeRange(
            start_time=otio.opentime.RationalTime(start_frames, rate),
            duration=otio.opentime.RationalTime(dur_frames + start_frames, rate),
        ),
    )
    return otio.schema.Clip(
        name=name,
        media_reference=mr,
        source_range=otio.opentime.TimeRange(
            start_time=otio.opentime.RationalTime(start_frames, rate),
            duration=otio.opentime.RationalTime(dur_frames, rate),
        ),
    )


def test_detached_audio_gap_wrapper_does_not_leak_primary_gap():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.11">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <asset id="r2" name="Picture" start="0s" duration="10s" hasVideo="1" format="r1">
            <media-rep kind="original-media" src="file:///tmp/picture.mov"/>
        </asset>
        <asset id="r3" name="Dialogue" start="0s" duration="6s" hasAudio="1" audioSources="1" audioChannels="2" audioRate="48000">
            <media-rep kind="original-media" src="file:///tmp/dialogue.wav"/>
        </asset>
    </resources>
    <project name="DetachedAudio">
        <sequence duration="10s" format="r1" tcStart="0s" tcFormat="NDF">
            <spine>
                <asset-clip ref="r2" offset="0s" name="Picture" duration="10s" format="r1">
                    <clip lane="-1" offset="2s" name="DetachedWrapper" duration="4s">
                        <gap name="AudioHolder" offset="0s" duration="4s">
                            <audio lane="-1" offset="0s" ref="r3" duration="4s"/>
                        </gap>
                    </clip>
                </asset-clip>
            </spine>
        </sequence>
    </project>
</fcpxml>
"""
    timeline = read_from_string(xml)
    assert isinstance(timeline, otio.schema.Timeline)
    video_tracks = timeline.video_tracks()
    assert len(video_tracks) == 1
    assert [type(item) for item in video_tracks[0]] == [otio.schema.Clip]
    audio_tracks = timeline.audio_tracks()
    assert len(audio_tracks) == 1
    audio_clips = [c for c in audio_tracks[0] if isinstance(c, otio.schema.Clip)]
    assert len(audio_clips) == 1
    assert isinstance(audio_clips[0].media_reference, otio.schema.ExternalReference)
    assert audio_clips[0].media_reference.target_url == "file:///tmp/dialogue.wav"
    assert audio_tracks[0].trimmed_range_of_child(audio_clips[0]).start_time.to_seconds() == pytest.approx(2.0)

    out_xml = write_to_string(timeline, fcpxml_version="1.11")
    _assert_valid_dtd(out_xml, "1.11")


def test_connected_av_children_and_anchored_items_on_primary_video():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.11">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <asset id="r2" name="Picture" start="0s" duration="10s" hasVideo="1" format="r1">
            <media-rep kind="original-media" src="file:///tmp/picture.mov"/>
        </asset>
        <asset id="r3" name="Sound" start="0s" duration="10s" hasAudio="1" audioSources="1" audioChannels="2" audioRate="48000">
            <media-rep kind="original-media" src="file:///tmp/sound.wav"/>
        </asset>
        <effect id="r4" name="Basic Title" uid=".../Titles.localized/Bumper:Opener.localized/Basic Title.localized/Basic Title.moti"/>
    </resources>
    <project name="NestedAV">
        <sequence duration="12s" format="r1" tcStart="0s" tcFormat="NDF">
            <spine>
                <video ref="r2" offset="0s" duration="6s">
                    <title name="OnVideo" lane="2" offset="1s" duration="2s" ref="r4">
                        <text><text-style ref="ts1">Overlay</text-style></text>
                        <text-style-def id="ts1"><text-style font="Helvetica" fontSize="63"/></text-style-def>
                    </title>
                </video>
                <clip name="Main" offset="6s" duration="6s" format="r1">
                    <video ref="r2" offset="0s" duration="6s"/>
                    <video lane="1" ref="r2" offset="2s" duration="2s"/>
                    <audio lane="-1" ref="r3" offset="3s" duration="2s"/>
                </clip>
            </spine>
        </sequence>
    </project>
</fcpxml>
"""
    timeline = read_from_string(xml)
    track_by_name = {track.name: track for track in timeline.tracks}
    assert set(track_by_name) == {"0", "1", "2", "-1"}
    assert track_by_name["0"].kind == otio.schema.TrackKind.Video
    assert track_by_name["1"].kind == otio.schema.TrackKind.Video
    assert track_by_name["2"].kind == otio.schema.TrackKind.Video
    assert track_by_name["-1"].kind == otio.schema.TrackKind.Audio

    title_clip = next(c for c in track_by_name["2"] if isinstance(c, otio.schema.Clip))
    assert title_clip.name == "OnVideo"
    assert track_by_name["2"].trimmed_range_of_child(title_clip).start_time.to_seconds() == pytest.approx(1.0)
    broll_clip = next(c for c in track_by_name["1"] if isinstance(c, otio.schema.Clip))
    assert track_by_name["1"].trimmed_range_of_child(broll_clip).start_time.to_seconds() == pytest.approx(8.0)
    sfx_clip = next(c for c in track_by_name["-1"] if isinstance(c, otio.schema.Clip))
    assert track_by_name["-1"].trimmed_range_of_child(sfx_clip).start_time.to_seconds() == pytest.approx(9.0)

    out_xml = write_to_string(timeline, fcpxml_version="1.11")
    _assert_valid_dtd(out_xml, "1.11")


def test_generator_and_live_drawing_roundtrip_and_downgrade():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.14">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <effect id="r2" name="CustomGen" uid=".../Generators.localized/Solids.localized/CustomGen.motn"/>
        <locator id="r3" url="Contents/Drawings/sketch.drawing">
            <bookmark>Zm9v</bookmark>
        </locator>
    </resources>
    <project name="GeneratorsAndDrawings">
        <sequence duration="5s" format="r1" tcStart="0s" tcFormat="NDF">
            <spine>
                <video name="GenClip" ref="r2" offset="0s" duration="3s">
                    <param name="Color" key="9999/1" value="1 0 0"/>
                </video>
                <live-drawing name="Sketch1" offset="3s" duration="2s" role="video" dataLocator="r3" animationType="draw">
                    <param name="Width" key="1" value="2"/>
                </live-drawing>
            </spine>
        </sequence>
    </project>
</fcpxml>
"""
    timeline = read_from_string(xml)
    vtrack = timeline.video_tracks()[0]
    assert len(vtrack) == 2
    assert isinstance(vtrack[0].media_reference, otio.schema.GeneratorReference)
    assert vtrack[0].media_reference.generator_kind == "fcpx.generator"
    assert isinstance(vtrack[1].media_reference, otio.schema.ExternalReference)
    assert vtrack[1].media_reference.target_url == "Contents/Drawings/sketch.drawing"

    out_114 = write_to_string(timeline, fcpxml_version="1.14")
    root_114 = ET.fromstring(out_114)
    ld = root_114.find(".//spine/live-drawing")
    assert ld is not None
    loc_id = ld.get("dataLocator")
    loc_el = root_114.find(f"./resources/locator[@id='{loc_id}']")
    assert loc_el is not None
    assert loc_el.get("url") == "Contents/Drawings/sketch.drawing"
    assert loc_el.findtext("./bookmark") == "Zm9v"
    assert root_114.find(".//spine/clip/video/param[@name='Color']") is not None

    out_110 = write_to_string(timeline, fcpxml_version="1.10")
    assert ET.fromstring(out_110).find(".//live-drawing") is None
    _assert_valid_dtd(out_114, "1.14")
    _assert_valid_dtd(out_110, "1.10")


def test_audio_spine_classification_and_negative_lane_order_roundtrip():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.11">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <asset id="r2" name="VO" start="0s" duration="10s" hasAudio="1" audioSources="1" audioChannels="2" audioRate="48000">
            <media-rep kind="original-media" src="file:///tmp/vo.wav"/>
        </asset>
        <media id="r3" name="AudioCompound">
            <sequence duration="4s" format="r1">
                <spine>
                    <asset-clip ref="r2" offset="0s" name="VOInside" duration="4s" format="r1"/>
                </spine>
            </sequence>
        </media>
    </resources>
    <project name="AudioLanes">
        <sequence duration="8s" format="r1" tcStart="0s" tcFormat="NDF">
            <spine>
                <gap name="PrimaryGap" offset="0s" duration="8s">
                    <spine lane="-1" offset="0s">
                        <ref-clip name="CompAudio" ref="r3" offset="0s" duration="4s"/>
                    </spine>
                    <spine lane="-2" offset="1s">
                        <asset-clip name="Track2" ref="r2" offset="0s" duration="4s" format="r1"/>
                    </spine>
                    <spine lane="-3" offset="2s">
                        <asset-clip name="Track3" ref="r2" offset="0s" duration="4s" format="r1"/>
                    </spine>
                </gap>
            </spine>
        </sequence>
    </project>
</fcpxml>
"""
    timeline = read_from_string(xml)
    assert [t.name for t in timeline.video_tracks()] == ["0"]
    assert [t.name for t in timeline.audio_tracks()] == ["-1", "-2", "-3"]
    assert all(t.kind == otio.schema.TrackKind.Audio for t in timeline.audio_tracks())

    out_xml = write_to_string(timeline, fcpxml_version="1.11")
    roundtrip = read_from_string(out_xml)
    assert [t.name for t in roundtrip.video_tracks()] == ["0"]
    assert [t.name for t in roundtrip.audio_tracks()] == ["-1", "-2", "-3"]
    _assert_valid_dtd(out_xml, "1.11")


def test_mixed_frame_rates_avoid_spurious_gaps_and_keep_order():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.11">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <format id="r2" name="FFVideoFormat1080p50" frameDuration="1/50s" width="1920" height="1080"/>
        <asset id="r3" name="Clip25" start="0s" duration="10s" hasVideo="1" format="r1">
            <media-rep kind="original-media" src="file:///tmp/c25.mov"/>
        </asset>
        <asset id="r4" name="Clip50" start="0s" duration="10s" hasVideo="1" format="r2">
            <media-rep kind="original-media" src="file:///tmp/c50.mov"/>
        </asset>
    </resources>
    <project name="MixedRates">
        <sequence duration="2s" format="r1" tcStart="0s" tcFormat="NDF">
            <spine>
                <asset-clip name="A25" ref="r3" offset="0s" duration="1/3s" format="r1"/>
                <asset-clip name="B50" ref="r4" offset="1/3s" duration="1/3s" format="r2"/>
                <asset-clip name="C25" ref="r3" offset="2/3s" duration="1/3s" format="r1"/>
            </spine>
        </sequence>
    </project>
</fcpxml>
"""
    timeline = read_from_string(xml)
    vtrack = timeline.video_tracks()[0]
    assert [item.name for item in vtrack] == ["A25", "B50", "C25"]
    assert all(isinstance(item, otio.schema.Clip) for item in vtrack)
    out_xml = write_to_string(timeline, fcpxml_version="1.11")
    assert [el.tag for el in ET.fromstring(out_xml).findall("./project/sequence/spine/*")] == [
        "clip",
        "clip",
        "clip",
    ]
    _assert_valid_dtd(out_xml, "1.11")


def test_nonzero_tcstart_and_erinsborough_fixture_preserve_offsets():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.11">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <asset id="r2" name="Clip1" start="0s" duration="10s" hasVideo="1" format="r1">
            <media-rep kind="original-media" src="file:///tmp/c1.mov"/>
        </asset>
    </resources>
    <project name="OneHourStart">
        <sequence duration="7s" format="r1" tcStart="3600s" tcFormat="NDF">
            <spine>
                <asset-clip name="First" ref="r2" offset="3600s" duration="4s" format="r1"/>
                <asset-clip name="Second" ref="r2" offset="3604s" duration="3s" format="r1"/>
            </spine>
        </sequence>
    </project>
</fcpxml>
"""
    timeline = read_from_string(xml)
    assert timeline.global_start_time == otio.opentime.RationalTime(3600 * 25, 25)
    vtrack = timeline.video_tracks()[0]
    assert [c.name for c in vtrack] == ["First", "Second"]
    assert vtrack.duration().to_seconds() == pytest.approx(7.0)

    out_xml = write_to_string(timeline, fcpxml_version="1.11")
    root = ET.fromstring(out_xml)
    assert root.find("./project/sequence").get("tcStart") == "3600s"
    clips = root.findall("./project/sequence/spine/clip")
    assert [c.get("offset") for c in clips] == ["3600s", "3604s"]

    ep_path = SAMPLE_DIR / "erinsborough_high_ep_1.v1.8.fcpxml"
    ep_coll = read_from_file(ep_path)
    ep_tl = ep_coll.find_children(descended_from_type=otio.schema.Timeline)[0]
    assert ep_tl.global_start_time.to_seconds() == pytest.approx(3600.0)
    assert 1300.0 < ep_tl.video_tracks()[0].duration().to_seconds() < 1320.0
    ep_rt = write_to_string(ep_coll, fcpxml_version="1.8")
    assert ep_tl.duration().to_seconds() == pytest.approx(1312.05375)
    ep_orig_errs = _validation_errors(ep_path.read_text(encoding="utf-8-sig"), "1.8")
    ep_rt_errs = _validation_errors(ep_rt, "1.8")
    assert not ep_rt_errs - ep_orig_errs
    _assert_valid_dtd(out_xml, "1.11")


def test_sync_clip_multiple_clips_audio_spine_markers_and_tcstart():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.11">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <asset id="r2" name="CamA" start="0s" duration="10s" hasVideo="1" format="r1">
            <media-rep kind="original-media" src="file:///tmp/cama.mov"/>
        </asset>
        <asset id="r3" name="ExtAudio" start="0s" duration="10s" hasAudio="1" audioSources="1" audioChannels="2" audioRate="48000">
            <media-rep kind="original-media" src="file:///tmp/ext.wav"/>
        </asset>
    </resources>
    <project name="SyncProject">
        <sequence duration="5s" format="r1" tcStart="0s" tcFormat="NDF">
            <spine>
                <sync-clip name="SyncTake" offset="0s" start="3600s" duration="5s" format="r1" tcStart="3600s">
                    <asset-clip name="CamPart1" ref="r2" offset="3600s" duration="2s" format="r1"/>
                    <asset-clip name="CamPart2" ref="r2" offset="3602s" duration="3s" format="r1"/>
                    <spine lane="-1" offset="3600s">
                        <asset-clip name="Boom1" ref="r3" offset="0s" duration="2s" format="r1"/>
                        <asset-clip name="Boom2" ref="r3" offset="2s" duration="3s" format="r1"/>
                    </spine>
                    <marker start="3601s" duration="1/25s" value="Slate" note="Take 2"/>
                </sync-clip>
            </spine>
        </sequence>
    </project>
</fcpxml>
"""
    timeline = read_from_string(xml)
    sync_stack = timeline.video_tracks()[0][0]
    assert isinstance(sync_stack, otio.schema.Stack)
    assert sync_stack.metadata[META_NAMESPACE]["container"] == "sync-clip"
    assert [c.name for c in sync_stack[0] if isinstance(c, otio.schema.Clip)] == [
        "CamPart1",
        "CamPart2",
    ]
    assert len(sync_stack) == 2
    assert sync_stack[1].kind == otio.schema.TrackKind.Audio
    assert [c.name for c in sync_stack[1]] == ["Boom1", "Boom2"]
    assert len(sync_stack.markers) == 1
    assert sync_stack.markers[0].name == "Slate"
    assert sync_stack.markers[0].comment == "Take 2"

    out_xml = write_to_string(timeline, fcpxml_version="1.11")
    sync_el = ET.fromstring(out_xml).find(".//spine/sync-clip")
    assert sync_el is not None
    assert sync_el.get("tcStart") == "3600s"
    assert sync_el.find("./marker").get("note") == "Take 2"
    assert sync_el.find(".//spine[@lane='-1']") is not None
    rt_sync = read_from_string(out_xml).video_tracks()[0][0]
    assert [c.name for c in rt_sync[1]] == ["Boom1", "Boom2"]
    _assert_valid_dtd(out_xml, "1.11")


def test_multiple_root_events_and_multiple_root_projects():
    multi_event_xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.14">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <asset id="r2" name="ClipA" start="0s" duration="5s" hasVideo="1" format="r1">
            <media-rep kind="original-media" src="file:///tmp/a.mov"/>
        </asset>
    </resources>
    <event name="Ev1">
        <project name="Proj1">
            <sequence duration="2s" format="r1"><spine><asset-clip ref="r2" offset="0s" duration="2s"/></spine></sequence>
        </project>
    </event>
    <event name="Ev2">
        <project name="Proj2">
            <sequence duration="3s" format="r1"><spine><asset-clip ref="r2" offset="0s" duration="3s"/></spine></sequence>
        </project>
    </event>
</fcpxml>
"""
    ev_coll = read_from_string(multi_event_xml)
    assert "events_root" in ev_coll.metadata[META_NAMESPACE]
    assert [child.name for child in ev_coll] == ["Ev1", "Ev2"]

    out_114 = write_to_string(ev_coll, fcpxml_version="1.14")
    root_114 = ET.fromstring(out_114)
    assert len(root_114.findall("./event")) == 2
    assert root_114.find("./library") is None

    out_14 = write_to_string(ev_coll, fcpxml_version="1.4")
    root_14 = ET.fromstring(out_14)
    assert len(root_14.findall("./library/event")) == 2

    multi_project_xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.14">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <asset id="r2" name="ClipA" start="0s" duration="5s" hasVideo="1" format="r1">
            <media-rep kind="original-media" src="file:///tmp/a.mov"/>
        </asset>
    </resources>
    <project name="Cut1">
        <sequence duration="2s" format="r1"><spine><asset-clip ref="r2" offset="0s" duration="2s"/></spine></sequence>
    </project>
    <project name="Cut2">
        <sequence duration="3s" format="r1"><spine><asset-clip ref="r2" offset="0s" duration="3s"/></spine></sequence>
    </project>
</fcpxml>
"""
    proj_coll = read_from_string(multi_project_xml)
    assert isinstance(proj_coll, otio.schema.SerializableCollection)
    assert [t.name for t in proj_coll] == ["Cut1", "Cut2"]
    proj_out = write_to_string(proj_coll, fcpxml_version="1.14")
    assert len(ET.fromstring(proj_out).findall("./project")) == 2
    _assert_valid_dtd(out_114, "1.14")
    _assert_valid_dtd(out_14, "1.4")
    _assert_valid_dtd(proj_out, "1.14")


def test_legacy_versions_write_single_timeline_collection_and_reject_multi():
    tl1 = otio.schema.Timeline(name="OnlyCut")
    tl1.tracks.append(otio.schema.Track(name="0", children=[_make_clip("A")]))
    ev = otio.schema.SerializableCollection(name="Event1", children=[tl1])
    ev.metadata[META_NAMESPACE] = {"event": {"attrs": {"name": "Event1"}}}
    lib = otio.schema.SerializableCollection(name="Lib1", children=[ev])
    lib.metadata[META_NAMESPACE] = {"library": {"attrs": {}}}

    documents = []
    for version in ("1.0", "1.2", "1.3"):
        out_xml = write_to_string(lib, fcpxml_version=version)
        documents.append((out_xml, version))
        assert ET.fromstring(out_xml).find("./project/sequence") is not None

    tl2 = otio.schema.Timeline(name="SecondCut")
    tl2.tracks.append(otio.schema.Track(name="0", children=[_make_clip("B")]))
    ev.append(tl2)
    with pytest.raises(NotImplementedError):
        write_to_string(lib, fcpxml_version="1.2")
    for document, version in documents:
        _assert_valid_dtd(document, version)


def test_resource_id_collisions_are_reassigned_cleanly():
    clip_a = _make_clip("A", rate=25, dur_frames=50, target_url="file:///tmp/a.mov")
    clip_a.metadata[META_NAMESPACE] = {
        "story": {"tag": "clip", "attrs": {}},
    }
    clip_a.media_reference.metadata[META_NAMESPACE] = {
        "asset": {
            "attrs": {"id": "r2", "name": "A"},
            "format": {"id": "r1", "name": "FFVideoFormat1080p25", "frameDuration": "1/25s", "width": "1920", "height": "1080"},
        }
    }
    clip_a.effects.append(
        otio.schema.Effect(
            name="FX_A",
            effect_name="FX_A",
            metadata={
                META_NAMESPACE: {
                    "element": "filter-video",
                    "attrs": {"name": "FX_A", "ref": "r3"},
                    "params": [],
                    "resource": {"id": "r3", "name": "FX_A", "uid": "uid.a"},
                }
            },
        )
    )

    clip_b = _make_clip("B", rate=25, dur_frames=50, target_url="file:///tmp/b.mov")
    clip_b.media_reference.metadata[META_NAMESPACE] = {
        "asset": {
            "attrs": {"id": "r2", "name": "B"},
            "format": {"id": "r1", "name": "FFVideoFormat720p25", "frameDuration": "1/25s", "width": "1280", "height": "720"},
        }
    }
    clip_b.effects.append(
        otio.schema.Effect(
            name="FX_B",
            effect_name="FX_B",
            metadata={
                META_NAMESPACE: {
                    "element": "filter-video",
                    "attrs": {"name": "FX_B", "ref": "r3"},
                    "params": [],
                    "resource": {"id": "r3", "name": "FX_B", "uid": "uid.b"},
                }
            },
        )
    )

    stack1 = otio.schema.Stack(
        name="Comp1",
        children=[otio.schema.Track(name="0", children=[_make_clip("S1")])],
        metadata={META_NAMESPACE: {"container": "ref-clip", "media": {"attrs": {"id": "r4", "name": "Comp1", "uid": "uid-comp-1"}}}},
    )
    stack2 = otio.schema.Stack(
        name="Comp2",
        children=[otio.schema.Track(name="0", children=[_make_clip("S2")])],
        metadata={META_NAMESPACE: {"container": "ref-clip", "media": {"attrs": {"id": "r4", "name": "Comp2", "uid": "uid-comp-2"}}}},
    )

    audition_clip = _make_clip("AudMain")
    audition_clip.metadata[META_NAMESPACE] = {
        "audition": {
            "attrs": {"offset": "0s"},
            "alternatives_xml": ['<asset-clip name="Alt" ref="r1" offset="0s" duration="2s"/>'],
            "resource_xml": [
                '<asset id="r1" name="CollidingAlt" start="0s" duration="4s" hasVideo="1" format="r9"><media-rep kind="original-media" src="file:///tmp/alt.mov"/></asset>',
                '<format id="r9" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>',
            ],
        }
    }

    tl = otio.schema.Timeline(
        name="Collisions",
        tracks=[otio.schema.Track(name="0", children=[clip_a, clip_b, stack1, stack2, audition_clip])],
    )
    out_xml = write_to_string(tl, fcpxml_version="1.14")
    root = ET.fromstring(out_xml)
    ids = [el.get("id") for el in root.findall("./resources/*")]
    assert len(ids) == len(set(ids))
    assert len(root.findall("./resources/asset")) == 6
    assert len(root.findall("./resources/effect")) == 2
    assert len(root.findall("./resources/media")) == 2
    _assert_valid_dtd(out_xml, "1.14")


def test_nonzero_available_range_sets_video_and_audio_offset_and_start():
    video_clip = _make_clip("Vid", rate=25, start_frames=275, dur_frames=50, target_url="file:///tmp/vid.mov")
    video_clip.media_reference.available_range = otio.opentime.TimeRange(
        start_time=otio.opentime.RationalTime(250, 25),
        duration=otio.opentime.RationalTime(500, 25),
    )
    audio_clip = _make_clip("Aud", rate=25, start_frames=300, dur_frames=50, target_url="file:///tmp/aud.wav")
    audio_clip.media_reference.available_range = otio.opentime.TimeRange(
        start_time=otio.opentime.RationalTime(250, 25),
        duration=otio.opentime.RationalTime(500, 25),
    )
    tl = otio.schema.Timeline(
        name="NonZeroAvail",
        tracks=[
            otio.schema.Track(name="0", kind=otio.schema.TrackKind.Video, children=[video_clip]),
            otio.schema.Track(name="-1", kind=otio.schema.TrackKind.Audio, children=[audio_clip]),
        ],
    )
    out_xml = write_to_string(tl, fcpxml_version="1.14")
    root = ET.fromstring(out_xml)
    v_el = root.find(".//spine/clip[@name='Vid']/video")
    a_el = root.find(".//spine//clip[@name='Aud']/audio")
    assert v_el is not None and v_el.get("offset") == "10s" and v_el.get("start") == "10s"
    assert a_el is not None and a_el.get("offset") == "10s" and a_el.get("start") == "10s"
    _assert_valid_dtd(out_xml, "1.14")


def test_timewarps_speed_ramp_object_tracker_and_keyframe_animation():
    warp_clip = _make_clip("Warp", rate=25, dur_frames=50)
    warp_clip.effects.append(otio.schema.LinearTimeWarp(name="Fast", time_scalar=2.0))
    freeze_clip = _make_clip("Hold", rate=25, dur_frames=50)
    freeze_clip.effects.append(otio.schema.FreezeFrame(name="Hold"))

    tl = otio.schema.Timeline(
        name="Effects",
        tracks=[otio.schema.Track(name="0", children=[warp_clip, freeze_clip])],
    )
    out_xml = write_to_string(tl, fcpxml_version="1.14")
    rt_tl = read_from_string(out_xml)
    rt_warp = next(e for e in rt_tl.video_tracks()[0][0].effects if isinstance(e, otio.schema.LinearTimeWarp))
    assert rt_warp.time_scalar == pytest.approx(2.0)
    assert any(isinstance(e, otio.schema.FreezeFrame) for e in rt_tl.video_tracks()[0][1].effects)

    ramp_and_track_xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.11">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <asset id="r2" name="Shot" start="0s" duration="10s" hasVideo="1" format="r1">
            <media-rep kind="original-media" src="file:///tmp/shot.mov"/>
        </asset>
        <effect id="r3" name="Shape Mask" uid=".../Effects.localized/Masks.localized/Shape Mask.moef"/>
        <effect id="r4" name="Gaussian Blur" uid=".../Effects.localized/Blur.localized/Gaussian.moef"/>
        <locator id="r5" url="Contents/Effects/ObjectTracking/track.plist"/>
    </resources>
    <project name="RampAndTrack">
        <sequence duration="4s" format="r1">
            <spine>
                <clip name="TrackedRamp" offset="0s" duration="4s" format="r1">
                    <timeMap>
                        <timept time="0s" value="0s" interp="smooth2"/>
                        <timept time="2s" value="3s" interp="smooth2"/>
                        <timept time="4s" value="0s" interp="smooth2"/>
                    </timeMap>
                    <object-tracker>
                        <tracking-shape id="tr1" name="Track" analysisMethod="automatic" dataLocator="r5"/>
                    </object-tracker>
                    <adjust-transform tracking="tr1" position="0 0"/>
                    <video ref="r2" offset="0s" duration="10s"/>
                    <filter-video-mask>
                        <filter-video ref="r4" name="Gaussian Blur">
                            <param name="Amount" key="9999/1" value="10">
                                <keyframeAnimation>
                                    <keyframe time="0s" value="10"/>
                                    <keyframe time="2s" value="40"/>
                                </keyframeAnimation>
                            </param>
                        </filter-video>
                        <mask-shape name="Shape Mask" enabled="1" tracking="tr1"/>
                    </filter-video-mask>
                </clip>
            </spine>
        </sequence>
    </project>
</fcpxml>
"""
    tracked_tl = read_from_string(ramp_and_track_xml)
    clip = tracked_tl.video_tracks()[0][0]
    assert not any(isinstance(e, otio.schema.FreezeFrame) for e in clip.effects)
    assert "time_map" in clip.metadata[META_NAMESPACE]

    # Duplicate the tracked clip in OTIO and ensure tr IDs deduplicate consistently.
    tracked_tl.video_tracks()[0].append(copy.deepcopy(clip))
    out_114 = write_to_string(tracked_tl, fcpxml_version="1.14")
    root_114 = ET.fromstring(out_114)
    shape_ids = [el.get("id") for el in root_114.findall(".//tracking-shape")]
    assert len(shape_ids) == 2 and len(set(shape_ids)) == 2
    clips_out = root_114.findall("./project/sequence/spine/clip")
    for c_el, sid in zip(clips_out, shape_ids):
        assert c_el.find("./adjust-transform").get("tracking") == sid
        assert c_el.find("./filter-video-mask/mask-shape").get("tracking") == sid
        assert [child.tag for child in c_el.find("./filter-video-mask")] == [
            "mask-shape",
            "filter-video",
        ]
    assert len(root_114.findall(".//keyframeAnimation/keyframe")) == 4

    out_19 = write_to_string(tracked_tl, fcpxml_version="1.9")
    root_19 = ET.fromstring(out_19)
    assert root_19.find(".//object-tracker") is None
    assert not [el for el in root_19.iter() if "tracking" in el.attrib]
    _assert_valid_dtd(out_xml, "1.14")
    _assert_valid_dtd(out_114, "1.14")
    _assert_valid_dtd(out_19, "1.9")


def test_marker_comment_roundtrip_and_v10_omission():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.14">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <asset id="r2" name="ClipA" start="0s" duration="5s" hasVideo="1" format="r1">
            <media-rep kind="original-media" src="file:///tmp/a.mov"/>
        </asset>
    </resources>
    <project name="MarkerNote">
        <sequence duration="5s" format="r1">
            <spine>
                <asset-clip name="ClipA" ref="r2" offset="0s" duration="5s">
                    <marker start="1s" duration="1/25s" value="Fix" note="Camera bump"/>
                </asset-clip>
            </spine>
        </sequence>
    </project>
</fcpxml>
"""
    tl = read_from_string(xml)
    marker = tl.video_tracks()[0][0].markers[0]
    assert marker.comment == "Camera bump"
    marker.comment = "Updated note"
    marker.metadata.clear()

    out_18 = write_to_string(tl, fcpxml_version="1.8")
    assert ET.fromstring(out_18).find(".//marker").get("note") == "Updated note"
    assert read_from_string(out_18).video_tracks()[0][0].markers[0].comment == "Updated note"

    out_10 = write_to_string(tl, fcpxml_version="1.0")
    assert ET.fromstring(out_10).find(".//marker").get("note") is None
    _assert_valid_dtd(out_18, "1.8")
    _assert_valid_dtd(out_10, "1.0")


def test_cross_version_downgrades_and_v10_upgrade():
    v14_obj = read_from_file(SAMPLE_DIR / "fcpx_version_1_14.fcpxml")
    documents = []
    for version in SUPPORTED_VERSIONS:
        assert version in SUPPORTED_VERSIONS
        converted = write_to_string(v14_obj, fcpxml_version=version)
        assert ET.fromstring(converted).get("version") == version
        documents.append((converted, version))

    v10_xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.0">
    <project name="LegacyV10">
        <resources>
            <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
            <asset id="r2" name="Shot" src="file:///tmp/shot.mov" start="0s" duration="5s" hasVideo="1"/>
        </resources>
        <sequence duration="5s" format="r1">
            <spine>
                <clip name="Shot" offset="0s" duration="5s">
                    <video ref="r2" offset="0s" duration="5s"/>
                    <marker start="1s" duration="1/25s" value="LegacyMark"/>
                </clip>
            </spine>
        </sequence>
    </project>
</fcpxml>
"""
    upgraded = write_to_string(read_from_string(v10_xml), fcpxml_version="1.14")
    assert ET.fromstring(upgraded).find(".//marker").get("value") == "LegacyMark"
    for document, version in documents:
        _assert_valid_dtd(document, version)
    _assert_valid_dtd(v10_xml, "1.0")
    _assert_valid_dtd(upgraded, "1.14")


def test_audition_with_connected_audio_and_stack_marker():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.14">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <asset id="r2" name="TakeA" start="0s" duration="5s" hasVideo="1" format="r1">
            <media-rep kind="original-media" src="file:///tmp/take_a.mov"/>
        </asset>
        <asset id="r3" name="TakeB" start="0s" duration="5s" hasVideo="1" format="r1">
            <media-rep kind="original-media" src="file:///tmp/take_b.mov"/>
        </asset>
        <asset id="r4" name="Dial" start="0s" duration="5s" hasAudio="1" audioSources="1" audioChannels="2" audioRate="48000">
            <media-rep kind="original-media" src="file:///tmp/dial.wav"/>
        </asset>
        <media id="r5" name="CompTake">
            <sequence duration="4s" format="r1">
                <spine><asset-clip name="Inner" ref="r2" offset="0s" duration="4s"/></spine>
            </sequence>
        </media>
    </resources>
    <project name="AuditionTest">
        <sequence duration="4s" format="r1">
            <spine>
                <audition offset="0s">
                    <ref-clip name="ActiveComp" ref="r5" offset="0s" duration="4s">
                        <asset-clip lane="-1" name="AudAudio" ref="r4" offset="1s" duration="2s"/>
                        <marker start="1s" duration="1/25s" value="Pick"/>
                    </ref-clip>
                    <asset-clip name="AltTake" ref="r3" offset="0s" duration="4s"/>
                </audition>
            </spine>
        </sequence>
    </project>
</fcpxml>
"""
    tl = read_from_string(xml)
    assert tl.video_tracks()[0][0].name == "ActiveComp"
    assert len(tl.audio_tracks()) == 1
    assert [m.name for m in tl.video_tracks()[0][0].markers] == ["Pick"]

    out_xml = write_to_string(tl, fcpxml_version="1.14")
    root = ET.fromstring(out_xml)
    aud = root.find("./project/sequence/spine/audition")
    assert aud is not None
    assert aud.find("./ref-clip[@name='ActiveComp']/clip[@lane='-1']") is not None
    assert aud.find("./asset-clip[@name='AltTake']") is not None
    _assert_valid_dtd(out_xml, "1.14")


def test_format_name_parsing_frame_duration_and_portrait_dimensions():
    assert _parse_text_rate_from_name("FFVideoFormat1080p2997") == pytest.approx(30000 / 1001)
    assert _parse_text_rate_from_name("FFVideoFormat1080i5994") == pytest.approx(30000 / 1001)
    assert _parse_text_rate_from_name("FFVideoFormat1080i50") == 25
    assert _frame_rate_from_format_element(
        ET.fromstring('<format id="r1" frameDuration="1s"/>')
    ) == pytest.approx(1.0)
    assert _format_name_from_csv(25, "1080x1920") == "FFVideoFormat1080x1920p25"
    assert _format_name_from_csv(25, "720x1280") == "FFVideoFormat720x1280p25"
    assert _format_name_from_csv(25, "1920x1080") == "FFVideoFormat1080p25"
    assert _format_name_from_csv(25, "1920x") == ""


def test_multi_text_style_whitespace_preserved_across_roundtrip():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.14">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <effect id="r2" name="Basic Title" uid=".../Titles.localized/Bumper:Opener.localized/Basic Title.localized/Basic Title.moti"/>
    </resources>
    <project name="TextSpace">
        <sequence duration="3s" format="r1">
            <spine>
                <title name="MultiStyle" ref="r2" offset="0s" duration="3s">
                    <text><text-style ref="ts1">Hello </text-style><text-style ref="ts2">World</text-style></text>
                    <text-style-def id="ts1"><text-style font="Helvetica" fontSize="63"/></text-style-def>
                    <text-style-def id="ts2"><text-style font="Helvetica" fontSize="63" bold="1"/></text-style-def>
                </title>
            </spine>
        </sequence>
    </project>
</fcpxml>
"""
    out_xml = write_to_string(read_from_string(xml), fcpxml_version="1.14")
    text_el = ET.fromstring(out_xml).find(".//title/text")
    assert text_el is not None
    assert "".join(text_el.itertext()) == "Hello World"
    assert [child.text for child in list(text_el)] == ["Hello ", "World"]
    _assert_valid_dtd(out_xml, "1.14")


def test_empty_gap_empty_clip_updated_target_url_bom_and_fcpxmld(tmp_path):
    gap_empty = otio.schema.Gap(name="ZeroGap")
    clip_empty = otio.schema.Clip(name="Empty")
    tl = otio.schema.Timeline(
        name="EdgeItems",
        tracks=[otio.schema.Track(name="0", children=[gap_empty, clip_empty])],
    )
    edge_xml = write_to_string(tl, fcpxml_version="1.14")

    src_xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.11">
    <resources>
        <format id="r1" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
        <asset id="r2" name="Shot" start="0s" duration="4s" hasVideo="1" format="r1">
            <media-rep kind="original-media" src="file:///tmp/old.mov"/>
        </asset>
    </resources>
    <project name="Relink">
        <sequence duration="4s" format="r1">
            <spine><asset-clip ref="r2" name="Shot" offset="0s" duration="4s"/></spine>
        </sequence>
    </project>
</fcpxml>
"""
    bom_path = tmp_path / "bom.fcpxml"
    bom_path.write_bytes(b"\xef\xbb\xbf" + src_xml.encode("utf-8"))
    relink_tl = read_from_file(bom_path)
    relink_tl.video_tracks()[0][0].media_reference.target_url = "file:///tmp/new.mov"
    relink_out = write_to_string(relink_tl, fcpxml_version="1.11")
    assert (
        ET.fromstring(relink_out).find("./resources/asset/media-rep").get("src")
        == "file:///tmp/new.mov"
    )

    missing_parent = tmp_path / "no_such_dir" / "Pkg.fcpxmld"
    with pytest.raises(FileNotFoundError):
        write_to_file(tl, missing_parent)

    bad_pkg = tmp_path / "Bad.fcpxmld"
    with pytest.raises(TypeError):
        write_to_file("not_an_otio_object", bad_pkg)
    assert not bad_pkg.exists()
    _assert_valid_dtd(edge_xml, "1.14")
    _assert_valid_dtd(relink_out, "1.11")


# Round 1 review regressions. Keep focused XML examples small enough that
# timing and resource identity can be checked independently of the writer.
def _project(spine, resources="", sequence_attrs="", project_attrs=""):
    return f"""<fcpxml version="1.14"><resources>
        <format id="fmt" frameDuration="1/25s"/>
        <asset id="v" hasVideo="1" duration="10s" format="fmt"><media-rep src="file:///v.mov"/></asset>
        <asset id="a" hasAudio="1" duration="10s"><media-rep src="file:///a.wav"/></asset>
        <effect id="fx" name="Grade" uid="GradeID"/>
        {resources}
    </resources><project name="Test" {project_attrs}>
        <sequence format="fmt" {sequence_attrs}><spine>{spine}</spine></sequence>
    </project></fcpxml>"""


def _project_spine(xml):
    return ET.fromstring(xml).find("./project/sequence/spine")


def _start(track, item):
    return track.trimmed_range_of_child(item).start_time.to_seconds()


def test_parent_relative_overlaps_pack_whole_connected_spines():
    source = _project("""
        <gap duration="2s"><audio ref="a" name="Long" lane="-1" offset="1s" duration="5s"/></gap>
        <gap duration="5s" start="20s" offset="2s"><spine lane="-1" offset="21s">
            <audio ref="a" name="One" duration="1s"/>
            <transition duration="1s"/>
            <audio ref="a" name="Two" duration="1s"/>
        </spine></gap>""")
    timeline = read_from_string(source)
    out = write_to_string(timeline)
    for tl in (timeline, read_from_string(out)):
        assert len(tl.audio_tracks()) == 2
        first, second = tl.audio_tracks()
        assert first.metadata["fcpx"]["lane"] == second.metadata["fcpx"]["lane"] == -1
        assert _start(first, first[-1]) == 1
        assert _start(second, second[-3]) == 3
        assert isinstance(second[-2], otio.schema.Transition)
        assert _start(second, second[-1]) == 4
        assert tl.duration().to_seconds() == 7
    _assert_valid_dtd(out, "1.14")


def test_cornerstone_dialogue_and_multicam_tail_fixtures():
    checks = [
        ("LNFJ10740_Cornerstone_Creative_NDY_v1.11.fcpxml", "1.11", 143.88),
        ("deakin_virtual_tours_warrnambool.v1.8.fcpxml", "1.8", 336.4),
    ]
    documents = []
    for name, version, duration in checks:
        obj = read_from_file(SAMPLE_DIR / name)
        timeline = obj.find_children(descended_from_type=otio.schema.Timeline)[0]
        out = write_to_string(timeline, version)
        documents.append((out, version))
        for tl in (timeline, read_from_string(out)):
            assert tl.duration().to_seconds() == pytest.approx(duration, abs=1e-6)
            if version == "1.11":
                starts = [_start(track, item) for track in tl.audio_tracks() for item in track
                          if item.name == "B081C001_230922XU"]
                assert min(starts) == pytest.approx(3.120378, abs=1e-6)
        assert to_rational_time(ET.fromstring(out).find("./project/sequence").get("duration"), 25).to_seconds() == pytest.approx(duration)
    for doc, version in documents:
        _assert_valid_dtd(doc, version)


@pytest.mark.parametrize("lane", ["", 'lane="0"', 'lane="00"'])
def test_contained_audio_with_anchored_video_stays_primary(lane):
    xml = _project(f"""<clip name="Voice" duration="3s">
        <audio {lane} ref="a" duration="3s" srcCh="2"/>
        <video ref="v" lane="1" offset="1s" duration="1s"/>
    </clip>""")
    tl = read_from_string(xml)
    assert len(tl.tracks) == 2 and tl.tracks[0].kind == otio.schema.TrackKind.Audio
    assert tl.tracks[0][0].media_reference.target_url == "file:///a.wav"
    assert tl.duration().to_seconds() == 3
    out = write_to_string(tl)
    primary = _project_spine(out)
    assert len(primary) == 1 and primary[0].get("name") == "Voice"
    assert primary[0].find("audio").get("srcCh") == "2"
    assert primary[0].find('./clip[@lane="1"]/video').get("ref") == "v"
    _assert_valid_dtd(out, "1.14")


def test_split_components_and_per_item_selection_on_mixed_track():
    tl = read_from_string(_project("""
        <clip duration="3s" audioStart="1/2s" audioDuration="1s">
            <video ref="v" lane="0" duration="10s"/>
            <audio ref="a" srcCh="2" duration="10s"/>
            <asset-clip lane="-1" ref="v" duration="2s" srcEnable="video" offset="0s"/>
        </clip>
        <asset-clip ref="a" duration="2s" offset="3s"/>"""))
    assert tl.duration().to_seconds() == 5 and tl.tracks[1].kind == otio.schema.TrackKind.Video
    out = write_to_string(tl)
    first, second = _project_spine(out)
    assert (first.get("audioStart"), first.get("audioDuration")) == ("1/2s", "1s")
    assert first.find("video").get("ref") == "v"
    assert first.find("audio").get("srcCh") == "2"
    assert first.find('./clip[@lane="-1"]/video').get("ref") == "v"
    assets = {asset.get("id"): asset for asset in ET.fromstring(out).findall("resources/asset")}
    for audio in (first.find("audio"), second.find("audio")):
        assert assets[audio.get("ref")].find("media-rep").get("src") == "file:///a.wav"
    assert assets["v"].get("hasAudio") == "0"
    _assert_valid_dtd(out, "1.14")


def test_asset_duration_default_explicit_zero_and_active_take():
    tl = read_from_string(_project("""
        <asset-clip ref="v"/>
        <asset-clip ref="v" duration="0s"/>
        <audition><asset-clip ref="v"/><asset-clip ref="a" duration="2s"/></audition>"""))
    assert [item.duration().to_seconds() for item in tl.tracks[0]] == [10, 0, 10]
    out = write_to_string(tl)
    assert ET.fromstring(out).find("project/sequence").get("duration") == "20s"
    _assert_valid_dtd(out, "1.14")


_MC = """<media id="m" name="Multi"><multicam format="fmt"><mc-angle angleID="1">
    <asset-clip ref="v" duration="2s"/>
</mc-angle></multicam></media>"""


def test_multicam_anchor_extends_tail_without_duplicate_and_split_audio_extent():
    tl = read_from_string(_project("""
        <mc-clip ref="m" duration="2s" start="10s">
            <audio lane="-1" name="Tail" ref="a" offset="11s" duration="4s"/>
        </mc-clip>""", _MC))
    assert tl.duration().to_seconds() == 5
    out = write_to_string(tl)
    assert len(_project_spine(out).findall('.//*[@name="Tail"]')) == 1
    assert ET.fromstring(out).find("project/sequence").get("duration") == "5s"
    split = write_to_string(read_from_string(_project(
        '<mc-clip ref="m" duration="2s" start="10s" audioStart="11s" audioDuration="2s"/>', _MC)))
    assert ET.fromstring(split).find("project/sequence").get("duration") == "3s"
    _assert_valid_dtd(out, "1.14")
    _assert_valid_dtd(split, "1.14")


def test_compounds_keep_inner_format_timecode_and_duration_and_detect_cycles():
    media = """<format id="fast" frameDuration="1/50s"/>
        <media id="m" uid="Compound"><sequence format="fast" tcStart="3600s" duration="10s" keywords="full">
        <spine><asset-clip ref="v" offset="3600s" duration="10s"/></spine></sequence></media>"""
    uses = '<ref-clip ref="m" start="3602s" duration="2s"/><ref-clip ref="m" start="3605s" duration="3s" offset="2s"/>'
    tl = read_from_string(_project(uses, media))
    assert tl.duration().to_seconds() == 5
    out = write_to_string(tl)
    root = ET.fromstring(out)
    inner = root.find("./resources/media/sequence")
    assert (inner.get("duration"), inner.get("tcStart"), inner.get("keywords")) == ("10s", "3600s", "full")
    assert inner.find("spine/clip").get("offset") == "3600s"
    assert root.find('./resources/format[@id="{}"]'.format(inner.get("format"))).get("frameDuration") == "1/50s"
    assert [(c.get("start"), c.get("duration")) for c in _project_spine(out)] == [("3602s", "2s"), ("3605s", "3s")]
    with pytest.raises(ValueError, match="Cyclic.*m"):
        read_from_string(_project(uses, media.replace('asset-clip ref="v"', 'ref-clip ref="m"')))
    _assert_valid_dtd(out, "1.14")


def test_sync_spines_direct_items_and_laned_only_offsets():
    tl = read_from_string(_project("""
        <sync-clip duration="6s" format="fmt">
            <spine><asset-clip ref="v" name="First" duration="2s"/></spine>
            <asset-clip ref="v" name="Second" offset="2s" duration="3s"/>
            <spine><asset-clip ref="v" name="Third" offset="5s" duration="1s"/></spine>
        </sync-clip>
        <sync-clip duration="6s" format="fmt" offset="6s">
            <spine lane="-1" offset="2s"><audio ref="a" duration="4s"/></spine>
            <audio ref="a" lane="-2" offset="3s" duration="2s"/>
        </sync-clip>"""))
    out = write_to_string(tl)
    for timeline in (tl, read_from_string(out)):
        first, second = timeline.tracks[0]
        assert [item.name for item in first[0]] == ["First", "Second", "Third"]
        assert len(second[0]) == 1 and second[0].duration().to_seconds() == 6
        assert [_start(track, track[-1]) for track in list(second)[1:]] == [2, 3]
    _assert_valid_dtd(out, "1.14")


def test_edges_missing_offsets_and_changed_or_cleared_timecode():
    timeline = read_from_string(_project("""
        <transition duration="1s" offset="10s"/>
        <asset-clip ref="v" duration="3s" offset="10s"/>
        <transition duration="2s"/>
        <asset-clip ref="v" duration="2s"/>""", sequence_attrs='tcStart="10s"'))
    assert timeline.duration().to_seconds() == 5
    # A hand-authored OTIO transition can still have pre-roll at the first cut.
    timeline.tracks[0][0].in_offset = to_rational_time("1/2s", 25)
    timeline.tracks[0][0].out_offset = to_rational_time("1/2s", 25)
    documents = []
    for origin in (20, -10, None):
        timeline.global_start_time = None if origin is None else to_rational_time(origin, 25)
        out = write_to_string(timeline)
        documents.append(out)
        seq = ET.fromstring(out).find("project/sequence")
        assert seq.get("tcStart") == f"{origin or 0}s" and seq.get("duration") == "5s"
        assert [node.get("offset") for node in seq.find("spine")] == [f"{(origin or 0) + delta}s" for delta in (0, 0, 2, 3)]
        assert read_from_string(out).duration().to_seconds() == 5
    for doc in documents:
        _assert_valid_dtd(doc, "1.14")


def test_short_connected_gap_rebases_transition_to_cut():
    timeline = read_from_string(_project("""
        <gap duration="6s"><spine lane="-1" offset="1s">
            <gap duration="1/4s"/>
            <audio ref="a" offset="1/4s" duration="2s"/>
            <transition offset="7/4s" duration="1s"/>
            <audio ref="a" offset="9/4s" duration="2s"/>
        </spine></gap>"""))
    out = write_to_string(timeline)
    nested = _project_spine(out).find("gap/spine")
    assert nested.get("offset") == "5/4s"
    assert nested.find("transition").get("offset") == "3/2s"
    _assert_valid_dtd(out, "1.14")


def test_forward_media_collision_project_and_local_shape_style_ids():
    media = """<media id="outer" name="Outer" projectRef="r3"><multicam format="fmt">
        <mc-angle angleID="angle"><ref-clip name="InnerRef" ref="r1" duration="2s"/></mc-angle>
    </multicam></media>
    <media id="r1" name="Inner"><sequence format="fmt"><spine><asset-clip ref="v" duration="2s"/></spine></sequence></media>
    <locator id="loc" url="file:///tracker"/>"""
    xml = _project("""
        <title ref="fx" duration="2s"><text>Header</text></title>
        <mc-clip name="Instance" ref="outer" offset="2s" duration="2s"/>
        <audition offset="4s"><asset-clip ref="v" duration="2s"/>
            <asset-clip ref="v" duration="2s">
                <object-tracker><tracking-shape id="r2" dataLocator="loc"/></object-tracker>
                <adjust-transform tracking="r2"/>
            </asset-clip>
        </audition>""", media, project_attrs='id="r3"')
    tl = read_from_string(xml)
    # Also exercise the raw anchor_xml path used by existing OTIO files.
    mc = tl.tracks[0][1]
    mc.metadata["fcpx"]["anchor_xml"] = [
        '<title ref="fx" lane="1" duration="1s"><text><text-style ref="ts_otio_1">A</text-style></text>'
        '<text-style-def id="ts_otio_1"><text-style font="Helvetica"/></text-style-def></title>'
    ]
    mc.metadata["fcpx"]["resource_xml"].append('<effect id="fx" uid="Title" name="Title"/>')
    tl.tracks[0].append(copy.deepcopy(mc))
    tl.tracks[0].append(copy.deepcopy(tl.tracks[0][2]))
    out = write_to_string(tl)
    root = ET.fromstring(out)
    ids = [node.get("id") for node in root.iter() if node.get("id")]
    assert len(ids) == len(set(ids))
    resources = {node.get("id"): node for node in root.find("resources")}
    angle_ref = root.find('.//mc-angle/ref-clip')
    assert resources[angle_ref.get("ref")].tag == "media"
    assert resources[angle_ref.get("ref")].get("name") == "Inner"
    assert root.find('./resources/media[@name="Outer"]').get("projectRef") == root.find("project").get("id")
    assert len(root.findall(".//audition")) == len(root.findall(".//mc-clip/title")) == 2
    for take in root.findall(".//audition/asset-clip"):
        assert take.find("adjust-transform").get("tracking") == take.find(".//tracking-shape").get("id")
    for title in root.findall(".//mc-clip/title"):
        assert title.find("text/text-style").get("ref") == title.find("text-style-def").get("id")
    old = write_to_string(tl, "1.5")
    legacy = ET.fromstring(old)
    assert legacy.find(".//object-tracker") is None and not legacy.findall(".//*[@tracking]")
    assert len(legacy.findall(".//audition/clip")) == 4
    assert legacy.find(".//mc-angle/ref-clip") is not None
    _assert_valid_dtd(out, "1.14")
    _assert_valid_dtd(old, "1.5")


def _rich_document():
    return _project(
        """<audition modDate="2025-12-01 11:00:00 +0000">
            <asset-clip ref="rich" duration="2s">
                <conform-rate srcFrameRate="120" scaleEnabled="0" frameSampling="optical-flow-frc"/>
                <timeMap frameSampling="optical-flow-frc" preservesPitch="1">
                    <timept time="0s" value="0s"/><timept time="2s" value="4s"/>
                </timeMap>
                <object-tracker><tracking-shape id="r1" dataLocator="location"/></object-tracker>
                <adjust-transform tracking="r1"/>
                <adjust-cinematic dataLocator="location" aperture="2.8"/>
                <caption lane="1" offset="1s" duration="1s">
                    <text><text-style ref="cap">Important</text-style></text>
                    <text-style-def id="cap"><text-style font="Helvetica"/></text-style-def>
                </caption>
                <filter-video ref="fx" nameOverride="Test"><data key="one">abc</data><data key="two">xyz</data></filter-video>
                <filter-audio ref="fx" nameOverride="Audio"><data key="sound">eq</data></filter-audio>
            </asset-clip>
            <asset-clip ref="rich" duration="2s"><adjust-cinematic dataLocator="location"/></asset-clip>
        </audition>
        <title ref="fx" offset="2s" duration="1s"><text>Hello</text><keyword start="0s" duration="1s" value="K"/></title>
        <gap duration="1s" offset="3s"><rating start="0s" duration="1s" value="favorite"/></gap>""",
        """<locator id="location" url="file:///cinematic"/>
        <asset id="rich" format="fmt" hasVideo="1" hasAudio="1" duration="5s"
            videoSources="1" auxVideoFlags="1" heroEyeOverride="left">
            <media-rep src="file:///rich.mov"/>
        </asset>""",
        sequence_attrs='duration="4s" keywords="Example" audioLayout="mono"',
        project_attrs='id="r2" modDate="2025-12-01 11:00:00 +0000"')


@pytest.mark.parametrize("version", SUPPORTED_VERSIONS)
def test_rich_document_attributes_and_child_models_all_dtds(version):
    source = _rich_document()
    timeline = read_from_string(source)
    for item in list(timeline.tracks[0])[1:]:
        item.effects.append(otio.schema.LinearTimeWarp(time_scalar=2))
    out = write_to_string(timeline, version)
    root = ET.fromstring(out)
    minor = int(version.split(".")[1])
    assert root.find(".//project/sequence").get("duration") == "4s"
    assert root.find(".//gap/timeMap") is None
    if minor >= 3:
        assert root.find(".//title/timeMap") is None
        assert len(root.findall(".//filter-video/data")) == (1 if minor <= 8 else 2)
        assert root.find(".//filter-video/data").get("key") == "one"
        assert root.find(".//filter-audio/data").text == "eq"
        assert (root.find(".//filter-video").get("nameOverride") is not None) == (minor >= 12)
    else:
        assert root.find(".//title/keyword") is None and root.find(".//gap/rating") is None
    assert ("modDate" in root.find(".//audition").attrib) == (minor >= 6)
    assert (root.find(".//caption") is not None) == (minor >= 8)
    if minor >= 8:
        caption = root.find(".//caption")
        assert caption.get("offset") == "1s" and caption.find("text/text-style").text == "Important"
        assert caption.find("text/text-style").get("ref") == caption.find("text-style-def").get("id")
    if minor == 14:
        assert len(root.findall(".//adjust-cinematic")) == 2
        assert len(root.findall(".//locator")) == 1
        for node in root.findall(".//adjust-cinematic"):
            assert node.get("dataLocator") == root.find(".//locator").get("id")
        assert root.find(".//adjust-transform").get("tracking") == root.find(".//tracking-shape").get("id")
        _assert_valid_dtd(source, "1.14")
    _assert_valid_dtd(out, version)


def test_default_upgrade_removes_retired_16_attributes():
    out = write_to_string(read_from_file(SAMPLE_DIR / "80_collins_commercial.v1.6.fcpxml"))
    root = ET.fromstring(out)
    assert root.get("version") == "1.14"
    assert not root.findall(".//asset[@customLogOverride]") and not root.findall(".//sequence[@renderColorSpace]")
    _assert_valid_dtd(out, "1.14")


def test_nested_audio_source_order_and_live_drawing_cleanup():
    timeline = read_from_string(_project("""
        <sync-clip duration="2s" format="fmt">
            <asset-clip ref="v" duration="2s"/>
            <sync-source sourceID="connected"><audio-role-source role="dialogue">
                <adjust-volume amount="2dB"/><adjust-voiceIsolation amount="0.5"/>
                <adjust-loudness amount="2" uniformity="3"/>
            </audio-role-source></sync-source>
        </sync-clip>
        <live-drawing duration="2s" offset="2s" dataLocator="loc" align="left" modDate="yesterday">
            <object-tracker><tracking-shape id="shape"/></object-tracker>
            <adjust-transform tracking="shape"/>
        </live-drawing>
        <mc-clip ref="m" duration="1s" offset="4s"><adjust-transform/><filter-video ref="fx"/></mc-clip>
        """, _MC + '<locator id="loc" url="file:///drawing"/>'))
    timeline.tracks[0][1].media_reference = otio.schema.MissingReference()
    timeline.tracks[0][2].metadata["fcpx"]["anchor_xml"] = [
        '<live-drawing duration="1s" lane="1" dataLocator="loc"/>'
    ]
    timeline.tracks[0][2].metadata["fcpx"]["resource_xml"].append('<locator id="loc" url="file:///drawing"/>')
    modern = write_to_string(timeline)
    old = write_to_string(timeline, "1.10")
    root = ET.fromstring(modern)
    drawing = _project_spine(modern).find("live-drawing")
    assert not {"dataLocator", "align", "modDate"} & set(drawing.attrib)
    assert drawing.find("object-tracker") is None and not drawing.findall(".//*[@tracking]")
    assert not root.findall(".//mc-clip/adjust-transform") and not root.findall(".//mc-clip/filter-video")
    assert [n.tag for n in root.find(".//audio-role-source")] == ["adjust-loudness", "adjust-voiceIsolation", "adjust-volume"]
    legacy = ET.fromstring(old)
    assert legacy.find(".//live-drawing") is None and legacy.find(".//adjust-voiceIsolation") is None
    assert [n.tag for n in legacy.find(".//audio-role-source")] == ["adjust-loudness", "adjust-volume"]
    _assert_valid_dtd(modern, "1.14")
    _assert_valid_dtd(old, "1.10")


def test_legacy_transition_resource_and_modern_markers_and_filter_data():
    legacy = """<fcpxml version="1.0"><project><resources>
        <format id="fmt" frameDuration="1/25s"/><effect id="e" name="Wipe" uid="WipeID"/>
        </resources><sequence format="fmt"><spine><gap duration="2s"/>
        <transition name="Wipe" ref="e" offset="1s" duration="2s"/>
        <gap offset="2s" duration="2s"/></spine></sequence></project></fcpxml>"""
    upgraded = write_to_string(read_from_string(legacy))
    ref = _project_spine(upgraded).find("transition/filter-video").get("ref")
    assert ET.fromstring(upgraded).find('resources/effect[@id="{}"]'.format(ref)).get("uid") == "WipeID"
    xml = _project("""
        <gap duration="2s"/><transition duration="2s" offset="1s">
            <filter-video ref="fx"><data key="a">first</data><data key="b">second</data></filter-video>
            <filter-audio ref="fx"><data key="eq">wave</data></filter-audio>
            <marker start="1s" duration="1/25s" value="Cut" note="Keep"/>
        </transition><gap duration="2s" offset="2s"/>""")
    tl = read_from_string(xml)
    out = write_to_string(tl)
    transition = _project_spine(out).find("transition")
    assert transition.find("marker").get("note") == "Keep"
    assert [(d.get("key"), d.text) for d in transition.findall(".//data")] == [
        ("a", "first"), ("b", "second"), ("eq", "wave")
    ]
    older = write_to_string(tl, "1.8")
    assert [d.text for d in _project_spine(older).findall("transition/filter-video/data")] == ["first"]
    _assert_valid_dtd(upgraded, "1.14")
    _assert_valid_dtd(out, "1.14")
    _assert_valid_dtd(older, "1.8")


def test_untrimmed_start_and_zero_length_still_asset():
    clip = _make_clip("Untrimmed")
    clip.media_reference.available_range = otio.opentime.TimeRange(
        otio.opentime.RationalTime(250, 25), otio.opentime.RationalTime(75, 25))
    clip.source_range = None
    tl = read_from_string(_project('<asset-clip ref="still" duration="5s"/>',
                                   '<asset id="still" duration="0s" hasVideo="1"><media-rep src="file:///still.jpg"/></asset>'))
    tl.tracks[0].append(clip)
    out = write_to_string(tl)
    still, normal = _project_spine(out)
    assert still.find("video").get("duration") == "5s"
    assert ET.fromstring(out).find('resources/asset[@id="still"]').get("duration") == "0s"
    assert normal.get("start") == normal.find("video").get("start") == "10s"
    assert read_from_string(out).tracks[0][1].source_range.start_time.to_seconds() == 10
    _assert_valid_dtd(out, "1.14")


def test_original_media_default_kind_proxy_and_bookmarks():
    xml = _project('<asset-clip ref="p" duration="1s"/>', """
        <asset id="p" duration="10s" hasVideo="1">
            <media-rep kind="proxy-media" src="file:///proxy"><bookmark>proxy</bookmark></media-rep>
            <media-rep src="file:///real"><bookmark>original</bookmark></media-rep>
        </asset>""")
    tl = read_from_string(xml)
    mr = tl.tracks[0][0].media_reference
    assert mr.target_url == "file:///real"
    out = write_to_string(tl)
    assert [mark.text for mark in ET.fromstring(out).findall(".//media-rep/bookmark")] == ["proxy", "original"]
    mr.target_url = "file:///edited"
    relinked = write_to_string(tl)
    reps = ET.fromstring(relinked).findall(".//media-rep")
    assert [rep.get("src") for rep in reps] == ["file:///proxy", "file:///edited"]
    assert reps[0].find("bookmark").text == "proxy" and reps[1].find("bookmark") is None
    _assert_valid_dtd(out, "1.14")
    _assert_valid_dtd(relinked, "1.14")


def test_retime_default_and_edit_live_scalar():
    tl = read_from_string(_project("""
        <asset-clip ref="v" duration="2s"><timeMap>
            <timept time="0s" value="0s"/><timept time="1s" value="2s"/><timept time="2s" value="1s"/>
        </timeMap></asset-clip>
        <asset-clip ref="v" offset="2s" duration="2s"><timeMap>
            <timept time="0s" value="0s" interp="linear"/><timept time="2s" value="4s" interp="linear"/>
        </timeMap></asset-clip>"""))
    warp = tl.tracks[0][1].effects[0]
    assert warp.time_scalar == 2
    warp.time_scalar = 0.5
    out = write_to_string(tl)
    ramp, linear = _project_spine(out)
    assert [p.get("interp") for p in ramp.find("timeMap")] == ["smooth2"] * 3
    assert linear.find("timeMap")[-1].get("value") == "1s"
    assert read_from_string(out).tracks[0][1].effects[0].time_scalar == 0.5
    old = write_to_string(tl, "1.2")
    assert ET.fromstring(old).find(".//timept").get("interp") == "smooth"
    _assert_valid_dtd(out, "1.14")
    _assert_valid_dtd(old, "1.2")


@pytest.mark.parametrize("version", ["1.0", "1.1", "1.2", "1.3"])
def test_legacy_project_clip_collection(version):
    obj = read_from_string(f"""<fcpxml version="{version}"><project name="Loose"><resources>
        <asset id="a" src="file:///loose.mov" duration="2s" hasVideo="1"/></resources>
        <clip name="Loose clip" duration="2s"><video ref="a" duration="2s"/></clip>
        <audition><clip duration="2s"><video ref="a" duration="2s"/></clip></audition>
        </project></fcpxml>""")
    assert isinstance(obj, otio.schema.SerializableCollection)
    assert obj.name == "Loose" and len(obj) == 2
    assert obj[0].media_reference.target_url == "file:///loose.mov"
    out = write_to_string(obj, version)
    project = ET.fromstring(out).find("project")
    assert [n.tag for n in project] == ["resources", "clip", "audition"]
    assert project.find("clip").get("duration") == "2s"
    _assert_valid_dtd(out, version)


@pytest.mark.parametrize("suffix", [".fcpxml", ".fcpxmld"])
def test_write_failure_rolls_back_and_retries(tmp_path, monkeypatch, suffix):
    timeline = read_from_string(_project('<gap duration="1s"/>'))
    path = tmp_path / ("Write" + suffix)
    if suffix == ".fcpxml":
        path.write_text("original", encoding="utf-8")
    original_write = Path.write_text

    def fail_after_partial_write(self, *args, **kwargs):
        original_write(self, "partial", encoding="utf-8")
        raise OSError("simulated failure")

    monkeypatch.setattr(Path, "write_text", fail_after_partial_write)
    with pytest.raises(OSError, match="simulated failure"):
        write_to_file(timeline, path)
    if suffix == ".fcpxml":
        assert path.read_text(encoding="utf-8") == "original" and list(tmp_path.iterdir()) == [path]
    else:
        assert not list(tmp_path.iterdir())
    monkeypatch.setattr(Path, "write_text", original_write)
    write_to_file(timeline, path)
    assert read_from_file(path).duration().to_seconds() == 1
    if suffix == ".fcpxmld":
        with pytest.raises(FileExistsError):
            write_to_file(timeline, path)


def test_high_resolution_rates_cleared_notes_and_timing_diagnostics():
    assert from_rational_time(to_rational_time("1/35280000s", 24000 / 1001)) == "1/35280000s"
    for rate in (float("nan"), float("inf"), 0, -12):
        assert to_rational_time("1s", rate).rate == 24
    for attrs, name in [('duration="NaNs"', "duration"), ('offset="1/0s"', "offset"), ('lane="side"', "lane")]:
        with pytest.raises(ValueError, match=f"asset-clip/@{name}"):
            read_from_string(_project(f'<asset-clip ref="v" {attrs}/>'))
    with pytest.raises(ValueError, match="sequence/@tcStart"):
        read_from_string(_project('<gap duration="1s"/>', sequence_attrs='tcStart="1/0s"'))
    tl = read_from_string(_project('<asset-clip ref="v" duration="1s"><marker start="0s" value="M" note="Delete"/></asset-clip>'))
    tl.tracks[0][0].markers[0].comment = ""
    out = write_to_string(tl)
    assert "note" not in ET.fromstring(out).find(".//marker").attrib
    _assert_valid_dtd(out, "1.14")


def test_validation_counts_and_unexplained_exit(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "xmllint")
    messages = b"a.xml:1: validity error : invalid key\nb.xml:42: validity error : invalid key\n"

    def failed(*args, **kwargs):
        return subprocess.CompletedProcess([], 1, stderr=messages)

    monkeypatch.setattr(subprocess, "run", failed)
    assert _validation_errors("", "1.14") == Counter({"invalid key": 2})
    messages = b"aborted"
    with pytest.raises(AssertionError, match="without validity errors"):
        _validation_errors("", "1.14")


# Round 2 regressions
@pytest.mark.parametrize("parent", ["gap", "sync-clip", "clip"])
def test_negative_parent_coordinates_for_anchors_and_connected_spines(parent):
    start = -5 if parent == "clip" else -10
    children = f"""
        <audio ref="a" lane="-1" offset="{start + 2}s" duration="2s"/>
        <spine lane="-2" offset="{start + 1}s">
            <audio ref="a" duration="1s"/><audio ref="a" duration="1s"/>
        </spine>"""
    if parent == "sync-clip":
        xml = _project(f'<sync-clip tcStart="-10s" duration="5s">{children}</sync-clip>')
    elif parent == "gap":
        xml = _project(f'<gap offset="-10s" start="-10s" duration="5s">{children}</gap>', sequence_attrs='tcStart="-10s"')
    else:
        xml = _project(f'<clip start="-5s" duration="5s"><video ref="v" duration="5s"/>{children}</clip>')
    timeline = read_from_string(xml)
    out = write_to_string(timeline)
    root = ET.fromstring(out)
    assert root.find('.//clip[@lane="-1"]').get("offset") == f"{start + 2}s"
    assert root.find('.//spine[@lane="-2"]').get("offset") == f"{start + 1}s"
    for tl in (timeline, read_from_string(out)):
        stack = tl.tracks[0][0] if parent == "sync-clip" else tl.tracks
        assert _start(stack[1], stack[1][-1]) == 2
        assert _start(stack[2], stack[2][-2]) == 1
    _assert_valid_dtd(out, "1.14")


def test_downgrade_drops_only_unsupported_smart_collection_properties():
    source = """<fcpxml version="1.14"><library><smart-collection name="Query" match="all">
        <match-property key="cinematic" rule="is" value="1"/>
        <match-property key="projection" rule="is" value="1"/>
        <match-property key="scene" rule="is" value="4"/>
        <match-property key="stereoscopic" rule="is" value="1"/>
    </smart-collection></library></fcpxml>"""
    out = write_to_string(read_from_string(source), "1.8")
    matches = ET.fromstring(out).findall(".//smart-collection/match-property")
    assert [(m.get("key"), m.get("value")) for m in matches] == [("scene", "4")]
    _assert_valid_dtd(source, "1.14")
    _assert_valid_dtd(out, "1.8")


@pytest.mark.parametrize("leading", [True, False])
def test_abutting_anchor_keeps_connected_edge_transition(leading):
    clip = '<audio ref="a" name="Faded" duration="2s"/>'
    other = '<audio ref="a" lane="-1" name="Other" offset="0s" duration="2s"/>'
    fade = '<transition duration="1s" offset="{}s"/>'.format(0 if leading else 1)
    spine = '<spine lane="-1" offset="0s">{}</spine>'.format(fade + clip if leading else clip + fade)
    parts = (other, spine) if leading else (spine, other)
    timeline = read_from_string(_project("".join(f'<gap duration="2s">{part}</gap>' for part in parts)))
    documents = []
    for _ in range(2):
        out = write_to_string(timeline)
        documents.append(out)
        primary = _project_spine(out)
        assert primary.find('gap/clip[@name="Other"]').get("lane") == "-1"
        nested = primary.find("gap/spine")
        assert [c.tag for c in nested] == (["transition", "clip"] if leading else ["clip", "transition"])
        timeline = read_from_string(out)
        assert len(timeline.audio_tracks()) == 2
        track, transition = next((t, c) for t in timeline.audio_tracks() for c in t if isinstance(c, otio.schema.Transition))
        assert (_start(track, transition), transition.in_offset.to_seconds(), transition.out_offset.to_seconds()) == (
            (2, 0, 1) if leading else (1, 1, 0)
        )
    for doc in documents:
        _assert_valid_dtd(doc, "1.14")


def test_abutting_connected_spines_do_not_merge_at_cut():
    timeline = read_from_string(_project("""
        <gap duration="4s">
            <spine lane="1" offset="0s"><video ref="v" duration="1s"/><video ref="v" duration="1s"/></spine>
            <spine lane="1" offset="2s"><video ref="v" duration="1s"/><video ref="v" duration="1s"/></spine>
        </gap>"""))
    out = write_to_string(timeline)
    assert [(s.get("offset"), len(s)) for s in _project_spine(out).findall("gap/spine")] == [("0s", 2), ("2s", 2)]
    _assert_valid_dtd(out, "1.14")


def test_connected_spine_fractional_cut_does_not_create_a_gap_after_transition():
    # Episode 5 has subframe audio cuts more than 1,200s into the timeline.
    timeline = read_from_string(_project("""
        <gap duration="1260s"><spine lane="-2" offset="31251/25s">
            <audio ref="a" duration="583393/180000s"/>
            <transition offset="489793/180000s" duration="1s"/>
            <audio ref="a" duration="1280579/360000s"/>
        </spine></gap>"""))
    out = write_to_string(timeline)
    first, fade, second = _project_spine(out).find("gap/spine")
    assert fade.get("offset") == "489793/180000s"
    assert first.get("duration") == second.get("offset") == "583393/180000s"
    roundtrip = read_from_string(out)
    assert [type(c) for c in roundtrip.audio_tracks()[0]] == [
        otio.schema.Gap, otio.schema.Clip, otio.schema.Transition, otio.schema.Clip
    ]
    _assert_valid_dtd(out, "1.14")


def test_same_lane_title_and_audio_keep_independent_track_kinds():
    timeline = read_from_string(_project("""
        <gap duration="6s">
            <audio ref="a" lane="-1" offset="0s" name="VO" duration="2s"/>
            <title ref="fx" lane="-1" offset="2s" name="Caption" duration="3s"><text>Scene</text></title>
            <audio ref="a" lane="-1" offset="2s" name="Music" duration="4s"/>
        </gap>"""))
    for _ in range(3):
        assert [(t.kind, t.name, c.name, _start(t, c)) for t in timeline.tracks for c in t if isinstance(c, otio.schema.Clip)] == [
            ("Video", "-1", "Caption", 2), ("Audio", "-1", "VO", 0), ("Audio", "-1", "Music", 2)
        ]
        out = write_to_string(timeline)
        timeline = read_from_string(out)
    _assert_valid_dtd(out, "1.14")


_AV_ASSET = """<asset id="av" format="fmt" duration="20s" hasVideo="1" hasAudio="1">
    <media-rep src="file:///av.mov"/></asset>"""


def test_video_only_selection_ignores_disabled_split_audio_extent():
    source = _project('<asset-clip ref="av" srcEnable="video" duration="5s" audioStart="6s" audioDuration="5s"/>', _AV_ASSET)
    out = write_to_string(read_from_string(source))
    seq = ET.fromstring(out).find("project/sequence")
    assert seq.get("duration") == "5s"
    clip = seq.find("spine/clip")
    assert {"audioStart", "audioDuration"}.isdisjoint(clip.attrib)
    assert clip.find("video") is not None and clip.find("audio") is None
    _assert_valid_dtd(out, "1.14")


@pytest.mark.parametrize("version", SUPPORTED_VERSIONS)
def test_asset_clip_keeps_both_enabled_components(version):
    source = _project("""
        <asset-clip ref="av" duration="2s" videoRole="Picture" audioRole="Dialogue"/>
        <asset-clip ref="av" duration="2s" srcEnable="all" start="3s"/>
        <asset-clip ref="av" duration="2s" srcEnable="audio"/>
        """, _AV_ASSET)
    out = write_to_string(read_from_string(source), version)
    first, second, audio = ET.fromstring(out).find(".//project/sequence/spine")
    for clip in (first, second):
        assert clip.find("video").get("ref") == clip.find("audio").get("ref") == "av"
    assert first.find("video").get("role") == "Picture"
    assert first.find("audio").get("role") == "Dialogue"
    assert audio.find("audio").get("ref") == "av" and audio.find("video") is None
    _assert_valid_dtd(out, version)


def test_cleared_and_unresolved_data_locators_are_removed():
    source = _project("""
        <asset-clip ref="v" duration="2s"><adjust-cinematic aperture="2.8" dataLocator="loc"/></asset-clip>
        <asset-clip ref="v" duration="2s"><adjust-cinematic dataLocator="loc"/></asset-clip>
        <audition><asset-clip ref="v" duration="1s"/>
            <asset-clip ref="v" duration="1s"><adjust-cinematic dataLocator="missing"/></asset-clip>
        </audition>""", '<locator id="loc" url="file:///cinematic"/>')
    timeline = read_from_string(source)
    timeline.tracks[0][0].effects[0].metadata[META_NAMESPACE]["locator_xml"] = ""
    out = write_to_string(timeline)
    root = ET.fromstring(out)
    cleared, valid, unresolved = root.iter("adjust-cinematic")
    assert cleared.attrib == {"aperture": "2.8"}
    assert valid.get("dataLocator") == root.find("resources/locator").get("id")
    assert "dataLocator" not in unresolved.attrib
    _assert_valid_dtd(out, "1.14")


@pytest.mark.parametrize("version", ["1.3", "1.4", "1.5", "1.6", "1.14"])
def test_mutually_exclusive_equalizers_keep_first_supported_choice(version):
    eq = '<adjust-EQ mode="flat"/><adjust-matchEQ><data>abc</data></adjust-matchEQ>'
    if version in {"1.3", "1.4", "1.5"}:
        host = "clip"
        content = eq
    else:
        host = "audio-channel-source"
        content = f'<audio-channel-source srcCh="1">{eq}</audio-channel-source>'
    source = _project(f'<asset-clip ref="a" duration="1s">{content}</asset-clip>')
    out = write_to_string(read_from_string(source), version)
    parent = ET.fromstring(out).find(f".//{host}")
    assert [c.tag for c in parent if c.tag.startswith("adjust-")] == ["adjust-EQ"]
    _assert_valid_dtd(out, version)


def test_legacy_multicam_bare_transition_gets_effect_reference():
    media = _MC.replace("</mc-angle>", '<transition offset="1s" duration="1s"/></mc-angle>')
    timeline = read_from_string(_project('<mc-clip ref="m" duration="2s"/>', media))
    out = write_to_string(timeline, "1.2")
    root = ET.fromstring(out)
    ref = root.find(".//mc-angle/transition").get("ref")
    assert ref and root.find(f'.//resources/effect[@id="{ref}"]').get("name") == "Cross Dissolve"
    _assert_valid_dtd(out, "1.2")


def test_unnamed_multicam_media_is_reused_despite_clip_name():
    media = _MC.replace(' name="Multi"', "")
    out = write_to_string(read_from_string(_project('<mc-clip name="Camera" ref="m" duration="2s"/>', media)))
    root = ET.fromstring(out)
    assert [m.get("id") for m in root.findall("resources/media")] == [root.find(".//mc-clip").get("ref")]
    _assert_valid_dtd(out, "1.14")


def test_repeated_compound_without_uid_shares_only_unchanged_sequence():
    media = """<media id="m"><sequence format="fmt"><spine>
        <asset-clip ref="v" name="Inner" duration="10s"/>
    </spine></sequence></media>"""
    timeline = read_from_string(_project("""
        <ref-clip ref="m" name="First" duration="2s"/>
        <ref-clip ref="m" name="Second" start="3s" duration="2s"/>""", media))
    out = write_to_string(timeline)
    assert len(ET.fromstring(out).findall("resources/media")) == 1
    assert [c.get("ref") for c in _project_spine(out)] == ["m", "m"]
    timeline.tracks[0][1][0][0].name = "Edited"
    edited = write_to_string(timeline)
    assert len({c.get("ref") for c in _project_spine(edited)}) == 2
    assert [c.get("name") for c in ET.fromstring(edited).findall("resources/media/sequence/spine/clip")] == ["Inner", "Edited"]
    _assert_valid_dtd(out, "1.14")
    _assert_valid_dtd(edited, "1.14")


def test_sync_clip_unlaned_spine_offset_and_laned_start_fallback():
    timeline = read_from_string(_project("""
        <sync-clip duration="5s">
            <spine offset="2s"><asset-clip ref="v" name="Delayed" duration="3s"/></spine>
        </sync-clip>
        <sync-clip start="3600s" duration="5s">
            <audio lane="-1" name="Mic" ref="a" offset="3601s" duration="4s"/>
        </sync-clip>"""))
    out = write_to_string(timeline)
    for tl in (timeline, read_from_string(out)):
        delayed, laned = tl.tracks[0]
        assert delayed[0][-1].name == "Delayed" and _start(delayed[0], delayed[0][-1]) == 2
        assert laned[0][0].duration().to_seconds() == 5
        assert laned[1][-1].name == "Mic" and _start(laned[1], laned[1][-1]) == 1
    _assert_valid_dtd(out, "1.14")
