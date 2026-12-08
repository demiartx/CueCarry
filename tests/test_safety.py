# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 CueCarry contributors
"""File safety regressions that run without Qt or ffmpeg."""
from pathlib import Path
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from app import cli, core, encoder


def make_library(tmp_path, names):
    music = tmp_path / "Music"
    music.mkdir()
    tracks = {}
    for i, name in enumerate(names):
        path = music / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"original audio")
        el = ET.Element("TRACK", TrackID=str(i), Location=core.path_to_loc(str(path)))
        tracks[str(i)] = core.Track(str(i), str(path), path.suffix.lower(), el)
    xml = tmp_path / "collection.xml"
    xml.write_text('<DJ_PLAYLISTS><COLLECTION /></DJ_PLAYLISTS>', encoding="utf-8")
    lib = core.Library(str(xml), tracks, core.PlaylistNode("ROOT", True))
    settings = core.Settings(xml_path=str(xml), src_root=str(music))
    return lib, settings


@pytest.mark.parametrize("names", [("track.flac", "track.wav"), ("track.flac", "TRACK.wav")])
def test_colliding_mp3_paths_rejected_before_encoding(tmp_path, names):
    lib, settings = make_library(tmp_path, names)
    with pytest.raises(ValueError, match="same path"):
        core.make_plan(lib, settings)
    assert not (tmp_path / "Music MP3").exists()
    assert all(Path(t.path).read_bytes() == b"original audio" for t in lib.tracks.values())


def test_reimported_mp3s_do_not_block_the_next_run(tmp_path):
    # Name with an accent and brackets: rekordbox writes these escapes in
    # lowercase (%c3%b6, %5b), unlike path_to_loc.
    lib, settings = make_library(tmp_path, ["Altöm/track [feat. X].flac"])
    mp3 = tmp_path / "Music MP3" / "Altöm" / "track [feat. X].mp3"
    mp3.parent.mkdir(parents=True)
    mp3.write_bytes(b"earlier output")
    location = re.sub(r"%[0-9A-F]{2}", lambda m: m.group().lower(), core.path_to_loc(str(mp3)))
    assert location != core.path_to_loc(str(mp3))
    # What rekordbox's next export holds: the MP3 is a track too, new TrackID.
    tracks = "".join(f'<TRACK TrackID="{t.track_id}" Location="{t.element.get("Location")}" />'
                     for t in lib.tracks.values())
    tracks += f'<TRACK TrackID="99" Kind="MP3 File" Location="{location}" />'
    Path(settings.xml_path).write_text(
        f'<DJ_PLAYLISTS><COLLECTION>{tracks}</COLLECTION><PLAYLISTS><NODE Type="0" Name="ROOT" />'
        '</PLAYLISTS></DJ_PLAYLISTS>', encoding="utf-8")
    lib = core.load_library(settings.xml_path)

    plan = core.make_plan(lib, settings)

    assert [j.dst for j in plan.jobs] == [core.norm(str(mp3))]
    assert plan.keep == []                        # listed once, as the job
    assert plan.todo(overwrite=False) == []       # already converted: skipped
    assert mp3.read_bytes() == b"earlier output"


def test_reimport_does_not_unprotect_other_mp3s(tmp_path):
    # An MP3 that is NOT a planned output stays protected and kept.
    lib, settings = make_library(tmp_path, ["track.flac", "other.mp3"])
    plan = core.make_plan(lib, settings)
    assert [t.path for t in plan.keep] == [str(tmp_path / "Music" / "other.mp3")]
    settings.out_xml = str(tmp_path / "Music" / "other.mp3")
    with pytest.raises(ValueError, match="source file"):
        core.make_plan(lib, settings)


def make_folder_link(link, target):
    """A Windows junction (no admin needed) or a POSIX symlink."""
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True)
    else:
        os.symlink(target, link, target_is_directory=True)


@pytest.mark.parametrize("case", ["absolute", "relative root", "root via link", "track via link"])
def test_mp3_paths_keep_subfolders_however_the_source_is_reached(tmp_path, monkeypatch, case):
    lib, settings = make_library(tmp_path, ["Artist/a.flac"])
    track = next(iter(lib.tracks.values()))
    settings.dst_root = str(tmp_path / "Out")
    if case == "relative root":
        monkeypatch.chdir(tmp_path)
        settings.src_root = "Music"
    elif case in ("root via link", "track via link"):
        make_folder_link(tmp_path / "DJ", tmp_path / "Music")
        if case == "root via link":
            settings.src_root = str(tmp_path / "DJ")
        else:
            track.path = str(tmp_path / "DJ" / "Artist" / "a.flac")
    plan = core.make_plan(lib, settings)
    assert [j.dst for j in plan.jobs] == [core.norm(str(tmp_path / "Out" / "Artist" / "a.mp3"))]
    assert plan.skipped == []


def test_mp3_paths_keep_the_xml_spelling(tmp_path):
    # The XML says "SOSA", the folder on disk is "Sosa" (case-insensitive disks).
    lib, settings = make_library(tmp_path, ["Sosa/a.flac"])
    track = next(iter(lib.tracks.values()))
    track.path = str(tmp_path / "Music" / "SOSA" / "a.flac")
    if not os.path.exists(track.path):
        pytest.skip("case-sensitive file system")
    settings.dst_root = str(tmp_path / "Out")
    plan = core.make_plan(lib, settings)
    assert [j.dst for j in plan.jobs] == [core.norm(str(tmp_path / "Out" / "SOSA" / "a.mp3"))]


def test_mp3_path_for_matches_the_plan(tmp_path):
    music = tmp_path / "Music"
    assert core.mp3_path_for(str(music / "A" / "b.flac"), str(music), "/out") == "/out/A/b.mp3"
    with pytest.raises(ValueError, match="Not inside"):
        core.mp3_path_for(str(tmp_path / "Elsewhere" / "b.flac"), str(music), "/out")


@pytest.mark.parametrize("target", ["source", "mp3", "part", "failures", "xml part", "record part"])
def test_custom_xml_cannot_replace_audio_or_encoder_files(tmp_path, target):
    lib, settings = make_library(tmp_path, ["track.flac"])
    mp3 = str(tmp_path / "Music MP3" / "track.mp3")
    if target == "source":
        settings.out_xml = next(iter(lib.tracks.values())).path
    elif target == "failures":
        # The failure report would overwrite an original file, even though
        # that original isn't a format CueCarry converts.
        path = tmp_path / "Music" / "export_failures.txt"
        path.write_bytes(b"original audio")
        lib.tracks["extra"] = core.Track("extra", str(path), ".txt", ET.Element("TRACK"))
        settings.out_xml = str(path.with_name("export.xml"))
    elif target == "xml part":
        # The XML's own temp file would replace a source file.
        settings.out_xml = str(Path(next(iter(lib.tracks.values())).path).with_suffix(""))
        Path(settings.out_xml + ".part").write_bytes(b"original audio")
        lib.tracks["extra"] = core.Track("extra", settings.out_xml + ".part", ".part", ET.Element("TRACK"))
    elif target == "record part":
        settings.out_xml = mp3 + ".cuecarry.json.part"
    else:
        settings.out_xml = mp3 + (".part" if target == "part" else "")
    with pytest.raises(ValueError, match="source file|same path"):
        core.make_plan(lib, settings)


def test_dot_segments_cannot_hide_output_inside_source(tmp_path):
    lib, settings = make_library(tmp_path, ["track.flac"])
    settings.dst_root = str(tmp_path / "other" / ".." / "Music" / "copy")
    with pytest.raises(ValueError, match="inside the source"):
        core.make_plan(lib, settings)


def test_dot_segments_cannot_escape_source_scope(tmp_path):
    lib, settings = make_library(tmp_path, ["track.flac"])
    track = next(iter(lib.tracks.values()))
    track.path = str(tmp_path / "Music" / ".." / "elsewhere.flac")
    plan = core.make_plan(lib, settings)
    assert not plan.jobs
    assert plan.skipped == [(track, "outside the source folder")]


def test_collection_alias_is_protected(tmp_path):
    lib, settings = make_library(tmp_path, ["track.flac"])
    settings.out_xml = str(tmp_path / "Music" / ".." / "collection.xml")
    with pytest.raises(ValueError, match="collection XML|source file"):
        core.make_plan(lib, settings)


@pytest.mark.parametrize("field,value", [("jobs", 0), ("trim_samples", -1), ("mode", "unknown")])
def test_invalid_settings_are_rejected_during_planning(tmp_path, field, value):
    lib, settings = make_library(tmp_path, ["track.flac"])
    setattr(settings, field, value)
    with pytest.raises(ValueError):
        core.make_plan(lib, settings)


@pytest.mark.parametrize("fail_at", ["serialize", "replace"])
def test_failed_xml_export_preserves_previous_export(tmp_path, monkeypatch, fail_at):
    lib, settings = make_library(tmp_path, ["track.flac"])
    plan = core.make_plan(lib, settings)
    out = tmp_path / "Music MP3" / core.DEFAULT_OUT_NAME
    out.parent.mkdir()
    out.write_bytes(b"previous complete XML")

    def fail(*args, **kwargs):
        raise OSError("simulated write failure")

    if fail_at == "serialize":
        monkeypatch.setattr(ET.ElementTree, "write", fail)
    else:
        monkeypatch.setattr(core.os, "replace", fail)
    with pytest.raises(OSError, match="simulated"):
        core.write_xml(lib, plan, settings, lambda path: False)
    assert out.read_bytes() == b"previous complete XML"
    assert list(out.parent.iterdir()) == [out]


def test_successful_xml_export_is_parseable(tmp_path):
    lib, settings = make_library(tmp_path, ["track.mp3"])
    plan = core.make_plan(lib, settings)
    assert core.write_xml(lib, plan, settings, lambda path: False) == (1, 0)
    assert ET.parse(plan.out_xml).find("COLLECTION").get("Entries") == "1"


def test_stopped_runner_does_not_launch_another_process(tmp_path, monkeypatch):
    lib, settings = make_library(tmp_path, ["track.flac"])
    runner = encoder.Runner("ffmpeg", core.make_plan(lib, settings), settings, lambda *args: None)
    runner.stop()

    def unexpected(*args, **kwargs):
        pytest.fail("A stopped runner must not start ffmpeg")

    monkeypatch.setattr(encoder.subprocess, "Popen", unexpected)
    assert runner._run_cmd(["ffmpeg"])[0] != 0
    assert runner.run().cancelled


@pytest.mark.parametrize("content", [None, "<broken", "<OTHER />"])
def test_cli_reports_unreadable_collection_without_traceback(tmp_path, capsys, content):
    xml = tmp_path / "collection.xml"
    if content is not None:
        xml.write_text(content, encoding="utf-8")
    assert cli.main([str(xml), "--dry-run"]) == 2
    assert "Could not open the collection XML" in capsys.readouterr().err
