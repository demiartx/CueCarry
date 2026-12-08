# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 CueCarry contributors
"""
core.py - the engine: read a rekordbox XML, plan the conversion, write the new XML.

This file has no user interface code. Both the window (gui.py) and the command
line (cli.py) call into it, the way a C++ program might keep its logic in a
library that two front ends link against.

C++ reading notes
  - A `@dataclass` is a struct whose constructor is written for you.
  - `list`, `dict`, `set` are roughly std::vector, std::unordered_map, std::unordered_set.
  - `Optional[str]` means "a string or None" (None is Python's nullptr).
  - Indentation is the block structure: there are no braces.
"""

from __future__ import annotations

import os
import math
import posixpath
import re
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set

from . import outputs

# =============================================================================
# 1. Constants
# What:  File types the app understands, and the MP3 encoder's start delay.
# Why:   Every decision below keys off these, so they live in one place.
# If it goes wrong: a file type missing here is reported as "unsupported" in
#        the preview instead of being converted.
# =============================================================================

PREFIX = "file://localhost"
URL_SAFE = "/:,()!;+#="          # characters rekordbox leaves unencoded in Location

LOSSLESS_EXTS = {".flac", ".wav", ".aif", ".aiff"}   # always converted
PROBE_EXTS = {".m4a", ".mp4", ".alac"}               # ALAC is converted, AAC is kept
KEEP_EXTS = {".mp3"}                                 # already MP3: used where it is

# LAME (the MP3 encoder inside ffmpeg) puts 1105 samples of extra audio at the
# start of every MP3: 576 samples of encoder delay plus 529 of decoder delay.
# Measured in rekordbox 7.2: it does not skip them, so MP3 audio plays
# 25.1 ms (44.1 kHz) / 23.0 ms (48 kHz) later than the source.
ENCODER_DELAY_SAMPLES = 1105

MODES = ("compensate", "align", "offset")
MODE_LABELS = {
    "compensate": "Compensate (recommended): keep all audio, shift cues",
    "align": "Align: trim the delay off the audio",
    "offset": "Fixed offset: shift cues by a set number of ms",
}


# =============================================================================
# 2. Paths and rekordbox "Location" URLs
# What:  Convert between rekordbox's file://localhost/... URLs and normal paths.
# Why:   rekordbox stores every track as a URL; ffmpeg needs a file path.
# If it goes wrong: tracks show up as "source file missing". Check that the
#        XML was exported on the same computer that runs the conversion.
# =============================================================================

def loc_to_path(loc: str) -> str:
    """rekordbox Location URL -> file path with forward slashes.

    Windows:  file://localhost/J:/Music/a.flac  ->  J:/Music/a.flac
    macOS:    file://localhost/Users/me/a.flac  ->  /Users/me/a.flac
    """
    p = loc[len(PREFIX):] if loc.startswith(PREFIX) else loc.replace("file://", "", 1)
    p = urllib.parse.unquote(p)
    if re.match(r"^/[A-Za-z]:/", p):
        p = p[1:]
    return p


def path_to_loc(p: str) -> str:
    """File path -> rekordbox Location URL (the reverse of loc_to_path)."""
    p = p.replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    return PREFIX + urllib.parse.quote(p, safe=URL_SAFE)


def norm(p: str) -> str:
    return posixpath.normpath(p.replace("\\", "/")).rstrip("/")


def _resolved(p: str) -> str:
    """Actual location: absolute, directory links followed, forward slashes."""
    return os.path.realpath(os.path.abspath(p)).replace("\\", "/").rstrip("/")


def _path_key(p: str) -> str:
    """Compare actual locations, including relative paths and directory links."""
    return _resolved(p).casefold()


def _lexical(p: str) -> str:
    """Absolute path as spelled (no links followed), forward slashes."""
    return norm(os.path.abspath(p))


def _below(parts: List[str], root_parts: List[str]) -> Optional[str]:
    if len(parts) < len(root_parts) or any(
            a.casefold() != b.casefold() for a, b in zip(parts, root_parts)):
        return None
    return "/".join(parts[len(root_parts):])


def _root(root: str) -> tuple:
    return _resolved(root).split("/"), _lexical(root).split("/")


def _rel(path: str, root: tuple) -> Optional[str]:
    """The part of `path` below a `_root(...)` folder ("" for the folder
    itself), or None if outside. Folder by folder, case-insensitive."""
    resolved = _below(_resolved(path).split("/"), root[0])
    if resolved is None:
        return None
    # Keep the spelling from the XML when it names the same place: if "SOSA"
    # became "Sosa" (its case on disk), rekordbox could see a new track.
    lexical = _below(_lexical(path).split("/"), root[1])
    return lexical if lexical is not None and lexical.casefold() == resolved.casefold() else resolved


def rel_under(path: str, root: str) -> Optional[str]:
    """`path` relative to folder `root`, both resolved the same way, or None.
    Deciding "inside?" and building the MP3 path from this one answer keeps
    them from disagreeing (relative roots, junctions, symlinks, mapped drives)."""
    return _rel(path, _root(root))


def is_under(path: str, root: str) -> bool:
    """True if `path` is inside folder `root`. Case-insensitive, like Windows."""
    return rel_under(path, root) is not None


def common_folder(paths: List[str]) -> str:
    """Deepest folder that contains every path (case-insensitive compare)."""
    if not paths:
        return ""
    split = [norm(posixpath.dirname(norm(p))).split("/") for p in paths]
    first = split[0]
    n = len(first)
    for parts in split[1:]:
        n = min(n, len(parts))
        for i in range(n):
            if parts[i].lower() != first[i].lower():
                n = i
                break
    return "/".join(first[:n]) or "/"


def _volume(path: str) -> str:
    """Which drive a path is on: 'j:' on Windows, '/volumes/usb' or '/users' on macOS."""
    parts = norm(path).lower().split("/")
    if re.match(r"^[a-z]:$", parts[0]):
        return parts[0]
    if path.startswith("//") and len(parts) > 2:
        return "//" + parts[2]                       # network share
    if len(parts) > 2 and parts[1] == "volumes":
        return "/volumes/" + parts[2]
    return "/" + (parts[1] if len(parts) > 1 else "")


def detect_src_root(paths: List[str]) -> str:
    """Common folder of the tracks on the drive that holds the most of them.

    Tracks on other drives (for example rekordbox's sampler sounds on C:) are
    then reported as "outside the source folder" instead of forcing the
    source folder up to nothing.
    """
    if not paths:
        return ""
    groups: Dict[str, List[str]] = {}
    for p in paths:
        groups.setdefault(_volume(p), []).append(p)
    biggest = max(groups.values(), key=len)
    return common_folder(biggest)


def _mp3_for_rel(rel: str, dst_root: str) -> str:
    stem, _ = posixpath.splitext(rel)
    return posixpath.join(norm(dst_root), stem + ".mp3")


def mp3_path_for(src: str, src_root: str, dst_root: str) -> str:
    """Same subfolders under dst_root, extension changed to .mp3."""
    rel = rel_under(src, src_root)
    if not rel:
        raise ValueError(f"Not inside the source folder: {src}")
    return _mp3_for_rel(rel, dst_root)


# =============================================================================
# 3. Reading the collection
# What:  Load the XML into Track objects and a playlist tree.
# Why:   The window shows playlists as checkboxes and the plan needs per-track
#        file paths; parsing once and keeping the elements avoids re-reading.
# If it goes wrong: "Not a rekordbox collection XML" means the file has no
#        COLLECTION section. Export it again with File > Export Collection in
#        xml format.
# =============================================================================

@dataclass
class Track:
    track_id: str
    path: str                  # source file path
    ext: str                   # ".flac", ".wav", ...
    element: ET.Element        # the original <TRACK> element, kept for copying


@dataclass
class PlaylistNode:
    name: str
    is_folder: bool
    track_ids: List[str] = field(default_factory=list)
    children: List["PlaylistNode"] = field(default_factory=list)


@dataclass
class Library:
    xml_path: str
    tracks: Dict[str, Track]
    playlist_root: PlaylistNode

    def playlists(self) -> List[PlaylistNode]:
        """Every playlist (not folders), depth-first."""
        out: List[PlaylistNode] = []

        def walk(n: PlaylistNode) -> None:
            for c in n.children:
                if c.is_folder:
                    walk(c)
                else:
                    out.append(c)
        walk(self.playlist_root)
        return out


def load_library(xml_path: str) -> Library:
    root = ET.parse(xml_path).getroot()
    col = root.find("COLLECTION")
    if col is None:
        raise ValueError("Not a rekordbox collection XML (no COLLECTION section).")
    tracks: Dict[str, Track] = {}
    for el in col.findall("TRACK"):
        loc = el.get("Location", "")
        path = loc_to_path(loc)
        tracks[el.get("TrackID")] = Track(el.get("TrackID"), path,
                                          posixpath.splitext(path)[1].lower(), el)

    def build(node: ET.Element) -> PlaylistNode:
        if node.get("Type") == "0":
            pn = PlaylistNode(node.get("Name", ""), True)
            pn.children = [build(c) for c in node.findall("NODE")]
            return pn
        return PlaylistNode(node.get("Name", ""), False,
                            [t.get("Key") for t in node.findall("TRACK")])

    pl = root.find("PLAYLISTS")
    top = pl.find("NODE") if pl is not None else None
    proot = build(top) if top is not None else PlaylistNode("ROOT", True)
    return Library(xml_path, tracks, proot)


# =============================================================================
# 4. Settings and the plan
# What:  `Settings` holds every option; `make_plan` decides, per track, whether
#        it is converted, kept as-is, or skipped (with a reason).
# Why:   The preview, the conversion and the XML writer all work from the same
#        plan, so what you preview is what runs.
# If it goes wrong: tracks "outside the source folder" are skipped. Choose a
#        source folder that contains all of them (for example the drive root).
#        The output XML can go anywhere except over the collection XML itself.
# =============================================================================

DEFAULT_OUT_NAME = "rekordbox_mp3.xml"


@dataclass
class Settings:
    xml_path: str
    src_root: Optional[str] = None       # None = detect automatically
    dst_root: Optional[str] = None       # None = "<src_root> MP3"
    out_xml: Optional[str] = None        # None = "<dst_root>/rekordbox_mp3.xml"; a folder = that name inside it
    playlists: Set[str] = field(default_factory=set)   # empty = whole collection
    only_playlists: bool = False
    mode: str = "compensate"
    offset_ms: float = 0.0
    trim_samples: int = ENCODER_DELAY_SAMPLES
    bitrate: str = "320k"
    jobs: int = max(1, (os.cpu_count() or 2) - 1)
    overwrite: bool = False
    xml_only: bool = False
    normalize: bool = False
    loudness_low: float = -12.0
    loudness_high: float = -8.0
    true_peak: float = -1.0
    max_boost: float = 6.0
    max_cut: float = 6.0


@dataclass
class Job:
    track: Track
    dst: str                   # MP3 path
    probe: bool                # True for .m4a: convert only if the codec is ALAC


@dataclass
class Plan:
    src_root: str
    dst_root: str
    out_xml: str
    jobs: List[Job]
    keep: List[Track]          # used at their current location
    skipped: List[tuple]       # (Track, reason)

    def todo(self, overwrite: bool, settings: Optional[Settings] = None) -> List[Job]:
        if settings is None:
            return [j for j in self.jobs if overwrite or not os.path.exists(j.dst)]
        return [j for j in self.jobs if overwrite or not outputs.matches(j, settings)]


def tracks_in_scope(lib: Library, s: Settings) -> Set[str]:
    if s.playlists:
        ids: Set[str] = set()
        for p in lib.playlists():
            if p.name in s.playlists:
                ids.update(p.track_ids)
        return ids
    if s.only_playlists:
        return {k for p in lib.playlists() for k in p.track_ids}
    return set(lib.tracks)


def make_plan(lib: Library, s: Settings) -> Plan:
    if s.mode not in MODES:
        raise ValueError("Please choose a valid cue timing mode.")
    if s.jobs < 1 or s.trim_samples < 0:
        raise ValueError("Worker count must be positive and trim samples cannot be negative.")
    if not math.isfinite(s.offset_ms):
        raise ValueError("The cue offset must be a finite number.")
    if s.normalize:
        # Unused when matching is off; the GUI disables these controls then,
        # so a leftover bad value must not block an ordinary conversion.
        values = (s.loudness_low, s.loudness_high, s.true_peak, s.max_boost, s.max_cut)
        if not all(math.isfinite(v) for v in values):
            raise ValueError("Loudness settings must be finite numbers.")
        if not -30 <= s.loudness_low < s.loudness_high <= -5:
            raise ValueError("Choose a loudness range between -30 and -5 LUFS, with the lower edge first.")
        if not -6 <= s.true_peak <= -0.5 or not 0 <= s.max_boost <= 12 or not 0 <= s.max_cut <= 12:
            raise ValueError("Choose peak headroom from -6 to -0.5 dBTP and adjustment caps from 0 to 12 dB.")
        if s.xml_only:
            raise ValueError("Turn off XML only to match track loudness; this option needs audio analysis and encoding.")
    convertible = [t for t in lib.tracks.values() if t.ext in LOSSLESS_EXTS | PROBE_EXTS]
    # Detect the source folder from the WHOLE collection, not just the chosen
    # playlists, so a test run and the full run put files in the same place.
    paths = [t.path for t in convertible] or [t.path for t in lib.tracks.values()]
    src_root = (norm(s.src_root) if s.src_root else
                detect_src_root(paths) or norm(os.path.dirname(os.path.abspath(lib.xml_path))))
    dst_root = norm(s.dst_root) if s.dst_root else src_root + (" MP3 Matched" if s.normalize else " MP3")
    if is_under(dst_root, src_root):
        raise ValueError("The MP3 folder must not be inside the source folder.")
    if s.out_xml:
        out_xml = norm(os.path.abspath(s.out_xml))
        if os.path.isdir(out_xml):            # a folder was given: default file name inside it
            out_xml = posixpath.join(out_xml, DEFAULT_OUT_NAME)
    else:
        out_xml = posixpath.join(dst_root, DEFAULT_OUT_NAME)
    if os.path.normcase(os.path.abspath(out_xml)) == os.path.normcase(os.path.abspath(s.xml_path)):
        raise ValueError("The output XML must not be the collection XML you opened.")

    jobs: List[Job] = []
    keep: List[Track] = []
    skipped: List[tuple] = []
    root = _root(src_root)                           # resolved once, not per track
    for tid in tracks_in_scope(lib, s):
        t = lib.tracks.get(tid)
        if t is None:
            continue
        if t.ext in KEEP_EXTS:
            keep.append(t)
        elif t.ext in LOSSLESS_EXTS | PROBE_EXTS:
            rel = _rel(t.path, root)
            if rel:
                jobs.append(Job(t, _mp3_for_rel(rel, dst_root), t.ext in PROBE_EXTS))
            else:
                skipped.append((t, "outside the source folder"))
        else:
            skipped.append((t, f"unsupported file type ({t.ext or 'none'})"))
    jobs.sort(key=lambda j: j.track.path.lower())
    # MP3s from an earlier run that were imported into rekordbox and exported
    # again sit exactly where their jobs write. They are this tool's output,
    # not sources: list them once (as the job) and don't guard them as sources.
    # Plan.todo still skips them unless overwrite is on.
    planned = {_path_key(j.dst) for j in jobs}
    earlier = {t.track_id for t in lib.tracks.values()
               if t.ext in KEEP_EXTS and _path_key(t.path) in planned}
    keep = [t for t in keep if t.track_id not in earlier]
    # Check before starting any workers: two source formats can share a stem,
    # and a custom XML path must never replace audio (or an encoder's .part).
    protected = {_path_key(t.path) for t in lib.tracks.values() if t.track_id not in earlier}
    protected.update((_path_key(lib.xml_path), _path_key(s.xml_path)))
    output_paths = [out_xml, out_xml + ".part", os.path.splitext(out_xml)[0] + "_failures.txt"]
    output_paths.extend(p for j in jobs for p in (j.dst, j.dst + ".part", outputs.record_path(j.dst),
                                                  outputs.record_path(j.dst) + ".part"))
    seen: Set[str] = set()
    for path in output_paths:
        key = _path_key(path)
        if key in protected:
            raise ValueError(f"An output would replace a source file: {path}. Please choose another output location.")
        if key in seen:
            raise ValueError(f"More than one output uses the same path: {path}. Please give the tracks distinct filenames or choose another output XML.")
        seen.add(key)
    return Plan(src_root, dst_root, out_xml, jobs, keep, skipped)


# =============================================================================
# 5. Cue shifting
# What:  How far to move every cue, loop and grid point for one track.
# Why:   The MP3 starts later than the source by the encoder delay (section 1).
#        "compensate" removes the header so every player sees that same delay,
#        then shifts by exactly 1105 samples at the MP3's sample rate.
# If it goes wrong: cues land early or late by ~25 ms. Run Tools > Make
#        calibration tracks to measure what your rekordbox does.
# =============================================================================

def mp3_sample_rate(source_rate: int) -> int:
    """MP3 tops out at 48 kHz; higher rates are resampled (see encoder.py)."""
    if source_rate <= 48000:
        return source_rate
    return 44100 if source_rate % 44100 == 0 else 48000


def cue_shift_seconds(track: Track, s: Settings, sample_rate: Optional[int] = None) -> float:
    if s.mode == "compensate":
        rate = sample_rate or mp3_sample_rate(int(float(track.element.get("SampleRate") or 44100)))
        return ENCODER_DELAY_SAMPLES / rate
    if s.mode == "offset":
        return s.offset_ms / 1000.0
    return 0.0  # align: the audio itself is moved, cues stay put


# =============================================================================
# 6. Writing the new XML
# What:  Build a rekordbox XML with only the MP3 tracks, every playlist copied
#        into a folder named "MP3", and cues shifted.
# Why:   rekordbox imports tracks with their cues and grid from an XML; this is
#        the only supported way to hand it that data.
# If it goes wrong: if rekordbox already has these MP3s, it can keep the old
#        cue data. Remove them from the Collection, then import again.
# =============================================================================

def _shift(el: ET.Element, attr: str, sec: float) -> None:
    v = el.get(attr)
    if v is not None:
        el.set(attr, f"{max(0.0, float(v) + sec):.3f}")


def mp3_track_element(t: Track, mp3_path: str, shift: float, bitrate_kbps: int,
                      sample_rate: Optional[int] = None) -> ET.Element:
    el = ET.Element("TRACK", dict(t.element.attrib))
    el.set("Kind", "MP3 File")
    el.set("Location", path_to_loc(mp3_path))
    el.set("BitRate", str(bitrate_kbps))
    el.set("Size", str(os.path.getsize(mp3_path)))
    rate = sample_rate or mp3_sample_rate(int(float(t.element.get("SampleRate") or 44100)))
    el.set("SampleRate", str(rate))
    for child in t.element:
        c = ET.SubElement(el, child.tag, dict(child.attrib))
        if shift:
            if child.tag == "TEMPO":
                _shift(c, "Inizio", shift)
            elif child.tag == "POSITION_MARK":
                _shift(c, "Start", shift)
                _shift(c, "End", shift)
    return el


def _copy_tree(node: PlaylistNode, keep_ids: Set[str], wanted: Set[str]) -> List[ET.Element]:
    out: List[ET.Element] = []
    for n in node.children:
        if n.is_folder:
            kids = _copy_tree(n, keep_ids, wanted)
            if kids:
                f = ET.Element("NODE", {"Type": "0", "Name": n.name, "Count": str(len(kids))})
                f.extend(kids)
                out.append(f)
        elif not wanted or n.name in wanted:
            keys = [k for k in n.track_ids if k in keep_ids]
            p = ET.Element("NODE", {"Name": n.name + " (MP3)", "Type": "1",
                                    "KeyType": "0", "Entries": str(len(keys))})
            for k in keys:
                ET.SubElement(p, "TRACK", {"Key": k})
            out.append(p)
    return out


def write_xml(lib: Library, plan: Plan, s: Settings,
              is_alac: Callable[[str], bool],
              is_aac: Optional[Callable[[str], bool]] = None) -> tuple:
    """Write plan.out_xml. Returns (number of tracks, number of playlists).

    is_alac(path) decides .m4a files that were never converted: ALAC files
    without an MP3 yet are left out; AAC files are kept as they are.
    """
    kbps = int(re.sub(r"\D", "", s.bitrate) or 320)
    tracks: List[ET.Element] = []
    ids: Set[str] = set()
    for j in plan.jobs:
        if outputs.matches(j, s):
            record = outputs.read_record(j.dst) if s.normalize else None
            rate = record["sample_rate"] if record else None
            tracks.append(mp3_track_element(j.track, j.dst, cue_shift_seconds(j.track, s, rate), kbps, rate))
            ids.add(j.track.track_id)
        elif (j.probe and os.path.exists(j.track.path) and
              (is_aac(j.track.path) if is_aac else not is_alac(j.track.path))):
            tracks.append(j.track.element)     # AAC: keep where it is
            ids.add(j.track.track_id)
    for t in plan.keep:
        tracks.append(t.element)
        ids.add(t.track_id)

    out = ET.Element("DJ_PLAYLISTS", {"Version": "1.0.0"})
    ET.SubElement(out, "PRODUCT", {"Name": "rekordbox", "Version": "7", "Company": "AlphaTheta"})
    col = ET.SubElement(out, "COLLECTION", {"Entries": str(len(tracks))})
    col.extend(tracks)
    pls = ET.SubElement(out, "PLAYLISTS")
    root = ET.SubElement(pls, "NODE", {"Type": "0", "Name": "ROOT", "Count": "1"})
    kids = _copy_tree(lib.playlist_root, ids, s.playlists)
    folder = ET.SubElement(root, "NODE", {"Type": "0", "Name": "MP3", "Count": str(len(kids))})
    folder.extend(kids)
    ET.indent(out)
    os.makedirs(os.path.dirname(plan.out_xml) or ".", exist_ok=True)
    # Publish only a complete XML, preserving the previous export on failure.
    # A fixed temp name: a leftover from a crash is replaced by the next export.
    tmp = plan.out_xml + ".part"
    try:
        with open(tmp, "wb") as stream:
            ET.ElementTree(out).write(stream, encoding="UTF-8", xml_declaration=True)
        os.replace(tmp, plan.out_xml)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return len(tracks), _count_playlists(kids)


def _count_playlists(nodes: List[ET.Element]) -> int:
    return sum(_count_playlists(list(n)) if n.get("Type") == "0" else 1 for n in nodes)


# =============================================================================
# 7. Reading calibration results
# What:  Find the four calibration tracks in an exported collection XML and
#        report how far each one's beat grid sits from the FLAC reference.
# Why:   rekordbox's grid start (TEMPO Inizio) is precise to 1 ms, which beats
#        judging waveforms by eye.
# If it goes wrong: "not found" means rekordbox hasn't analyzed the tracks yet,
#        or the collection was exported before they were imported.
# =============================================================================

def read_calibration(xml_path: str) -> List[tuple]:
    """Returns [(title, grid start in s or None, shift vs reference in ms or None)]."""
    lib = load_library(xml_path)
    found: Dict[str, Optional[float]] = {}
    for t in lib.tracks.values():
        title = t.element.get("Name", "")
        if title.startswith("CAL ") and t.element.get("Artist") == "Calibration":
            tempo = t.element.find("TEMPO")
            found[title] = float(tempo.get("Inizio")) if tempo is not None else None
    ref = next((v for k, v in found.items() if k.startswith("CAL A")), None)
    rows = []
    for title in sorted(found):
        v = found[title]
        shift = None
        if v is not None and ref is not None:
            d = (v - ref) % 0.5          # beats are 0.5 s apart at 120 BPM
            if d > 0.25:
                d -= 0.5
            shift = round(d * 1000, 1)
        rows.append((title, v, shift))
    return rows
