# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the OpenTimelineIO project

from pathlib import Path
import copy
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET

import opentimelineio as otio
import pytest

from otio_fcpxml_adapter.fcpxml import (
    META_NAMESPACE,
    SUPPORTED_VERSIONS,
    _format_name_from_csv,
    _frame_rate_from_format_element,
    _parse_text_rate_from_name,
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
    xmllint = shutil.which("xmllint")
    assert xmllint, "xmllint is required for DTD validation"
    with tempfile.NamedTemporaryFile(
        "w", suffix=".fcpxml", delete=False, encoding="utf-8"
    ) as handle:
        handle.write(xml_string)
        temp_path = Path(handle.name)
    try:
        result = subprocess.run(
            [
                xmllint,
                "--noout",
                "--dtdvalid",
                _dtd_path(version).resolve().as_uri(),
                str(temp_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        if temp_path.exists():
            temp_path.unlink()
    assert "Could not parse DTD" not in result.stderr, result.stderr
    assert "parser error" not in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr


def _validation_errors(xml_string, version):
    xmllint = shutil.which("xmllint")
    assert xmllint, "xmllint is required for DTD validation"
    with tempfile.NamedTemporaryFile(
        "w", suffix=".fcpxml", delete=False, encoding="utf-8"
    ) as handle:
        handle.write(xml_string)
        temp_path = Path(handle.name)
    try:
        result = subprocess.run(
            [
                xmllint,
                "--noout",
                "--dtdvalid",
                _dtd_path(version).resolve().as_uri(),
                str(temp_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        if temp_path.exists():
            temp_path.unlink()
    assert "Could not parse DTD" not in result.stderr, result.stderr
    assert "parser error" not in result.stderr, result.stderr
    return [line for line in result.stderr.splitlines() if "validity error :" in line]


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
    _assert_valid_dtd(out_114, "1.14")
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
    _assert_valid_dtd(out_110, "1.10")
    assert ET.fromstring(out_110).find(".//live-drawing") is None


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
    _assert_valid_dtd(out_xml, "1.11")
    roundtrip = read_from_string(out_xml)
    assert [t.name for t in roundtrip.video_tracks()] == ["0"]
    assert [t.name for t in roundtrip.audio_tracks()] == ["-1", "-2", "-3"]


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
    _assert_valid_dtd(out_xml, "1.11")
    assert [el.tag for el in ET.fromstring(out_xml).findall("./project/sequence/spine/*")] == [
        "clip",
        "clip",
        "clip",
    ]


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
    _assert_valid_dtd(out_xml, "1.11")
    root = ET.fromstring(out_xml)
    assert root.find("./project/sequence").get("tcStart") == "3600s"
    clips = root.findall("./project/sequence/spine/clip")
    assert [c.get("offset") for c in clips] == ["3600s", "3604s"]

    ep_path = SAMPLE_DIR / "erinsborough_high_ep_1.v1.8.fcpxml"
    ep_orig_errs = _validation_errors(ep_path.read_text(encoding="utf-8-sig"), "1.8")
    ep_coll = read_from_file(ep_path)
    ep_tl = ep_coll.find_children(descended_from_type=otio.schema.Timeline)[0]
    assert ep_tl.global_start_time.to_seconds() == pytest.approx(3600.0)
    assert 1300.0 < ep_tl.video_tracks()[0].duration().to_seconds() < 1320.0
    ep_rt = write_to_string(ep_coll, fcpxml_version="1.8")
    ep_rt_errs = _validation_errors(ep_rt, "1.8")
    assert set(ep_rt_errs) - set(ep_orig_errs) == set()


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
    _assert_valid_dtd(out_xml, "1.11")
    sync_el = ET.fromstring(out_xml).find(".//spine/sync-clip")
    assert sync_el is not None
    assert sync_el.get("tcStart") == "3600s"
    assert sync_el.find("./marker").get("note") == "Take 2"
    assert sync_el.find(".//spine[@lane='-1']") is not None
    rt_sync = read_from_string(out_xml).video_tracks()[0][0]
    assert [c.name for c in rt_sync[1]] == ["Boom1", "Boom2"]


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
    _assert_valid_dtd(out_114, "1.14")
    root_114 = ET.fromstring(out_114)
    assert len(root_114.findall("./event")) == 2
    assert root_114.find("./library") is None

    out_14 = write_to_string(ev_coll, fcpxml_version="1.4")
    _assert_valid_dtd(out_14, "1.4")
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
    _assert_valid_dtd(proj_out, "1.14")
    assert len(ET.fromstring(proj_out).findall("./project")) == 2


def test_legacy_versions_write_single_timeline_collection_and_reject_multi():
    tl1 = otio.schema.Timeline(name="OnlyCut")
    tl1.tracks.append(otio.schema.Track(name="0", children=[_make_clip("A")]))
    ev = otio.schema.SerializableCollection(name="Event1", children=[tl1])
    ev.metadata[META_NAMESPACE] = {"event": {"attrs": {"name": "Event1"}}}
    lib = otio.schema.SerializableCollection(name="Lib1", children=[ev])
    lib.metadata[META_NAMESPACE] = {"library": {"attrs": {}}}

    for version in ("1.0", "1.2", "1.3"):
        out_xml = write_to_string(lib, fcpxml_version=version)
        _assert_valid_dtd(out_xml, version)
        assert ET.fromstring(out_xml).find("./project/sequence") is not None

    tl2 = otio.schema.Timeline(name="SecondCut")
    tl2.tracks.append(otio.schema.Track(name="0", children=[_make_clip("B")]))
    ev.append(tl2)
    with pytest.raises(NotImplementedError):
        write_to_string(lib, fcpxml_version="1.2")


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
    _assert_valid_dtd(out_xml, "1.14")
    root = ET.fromstring(out_xml)
    ids = [el.get("id") for el in root.findall("./resources/*")]
    assert len(ids) == len(set(ids))
    assert len(root.findall("./resources/asset")) == 6
    assert len(root.findall("./resources/effect")) == 2
    assert len(root.findall("./resources/media")) == 2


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
    _assert_valid_dtd(out_xml, "1.14")
    root = ET.fromstring(out_xml)
    v_el = root.find(".//spine/clip[@name='Vid']/video")
    a_el = root.find(".//spine//clip[@name='Aud']/audio")
    assert v_el is not None and v_el.get("offset") == "10s" and v_el.get("start") == "10s"
    assert a_el is not None and a_el.get("offset") == "10s" and a_el.get("start") == "10s"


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
    _assert_valid_dtd(out_xml, "1.14")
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
    _assert_valid_dtd(out_114, "1.14")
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
    _assert_valid_dtd(out_19, "1.9")
    root_19 = ET.fromstring(out_19)
    assert root_19.find(".//object-tracker") is None
    assert not [el for el in root_19.iter() if "tracking" in el.attrib]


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
    _assert_valid_dtd(out_18, "1.8")
    assert ET.fromstring(out_18).find(".//marker").get("note") == "Updated note"
    assert read_from_string(out_18).video_tracks()[0][0].markers[0].comment == "Updated note"

    out_10 = write_to_string(tl, fcpxml_version="1.0")
    _assert_valid_dtd(out_10, "1.0")
    assert ET.fromstring(out_10).find(".//marker").get("note") is None


def test_cross_version_downgrades_and_v10_upgrade():
    v14_obj = read_from_file(SAMPLE_DIR / "fcpx_version_1_14.fcpxml")
    for version in ("1.0", "1.2", "1.4", "1.8", "1.14"):
        assert version in SUPPORTED_VERSIONS
        converted = write_to_string(v14_obj, fcpxml_version=version)
        _assert_valid_dtd(converted, version)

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
    _assert_valid_dtd(v10_xml, "1.0")
    upgraded = write_to_string(read_from_string(v10_xml), fcpxml_version="1.14")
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
    _assert_valid_dtd(out_xml, "1.14")
    root = ET.fromstring(out_xml)
    aud = root.find("./project/sequence/spine/audition")
    assert aud is not None
    assert aud.find("./ref-clip[@name='ActiveComp']/clip[@lane='-1']") is not None
    assert aud.find("./asset-clip[@name='AltTake']") is not None


def test_format_name_parsing_frame_duration_and_portrait_dimensions():
    assert _parse_text_rate_from_name("FFVideoFormat1080p2997") == pytest.approx(30000 / 1001)
    assert _parse_text_rate_from_name("FFVideoFormat1080i5994") == pytest.approx(60000 / 1001)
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
    _assert_valid_dtd(out_xml, "1.14")
    text_el = ET.fromstring(out_xml).find(".//title/text")
    assert text_el is not None
    assert "".join(text_el.itertext()) == "Hello World"
    assert [child.text for child in list(text_el)] == ["Hello ", "World"]


def test_empty_gap_empty_clip_updated_target_url_bom_and_fcpxmld(tmp_path):
    gap_empty = otio.schema.Gap(name="ZeroGap")
    clip_empty = otio.schema.Clip(name="Empty")
    tl = otio.schema.Timeline(
        name="EdgeItems",
        tracks=[otio.schema.Track(name="0", children=[gap_empty, clip_empty])],
    )
    edge_xml = write_to_string(tl, fcpxml_version="1.14")
    _assert_valid_dtd(edge_xml, "1.14")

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
    _assert_valid_dtd(relink_out, "1.11")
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
