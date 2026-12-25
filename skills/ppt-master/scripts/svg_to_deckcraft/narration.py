#!/usr/bin/env python3
"""
PPT Master - DeckCraft Narration Mapping

Maps the upstream per-page narration audio (`<project>/audio/<stem>.mp3|.m4a|.wav`,
see docs/audio-narration.md) onto DeckCraft commands: `insert.audio` off-canvas,
`media.options {autoplay, acrossSlides, hide}` and, when timings are on, a page
auto-advance from the audio length (same formula as upstream recorded narration:
start floor, audio duration, page tail padding).

Usage:
    Imported by `svg_to_deckcraft.export_deckcraft`; not a standalone CLI.
    settings = resolve_narration(project_path, options, pages)
    slide = slide_narration(settings, page.stem, transition_ms)

Examples:
    from svg_to_deckcraft.narration import resolve_narration, slide_narration
    settings = resolve_narration(Path("projects/demo"), SimpleNamespace(recorded_narration="audio"), pages)
    slide = slide_narration(settings, "01_cover", 400)

Dependencies:
    Standard library plus the upstream `svg_to_pptx.pptx_package.narration` rules
    (audio discovery, the start-floor rule) and `pptx_transitions.validate_seconds`.
    Durations are read from the container headers here, so no ffprobe is needed.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pptx_transitions import validate_seconds
from svg_to_pptx.pptx_package.narration import (
    DEFAULT_NARRATION_START_FLOOR,
    find_narration_files,
    narration_lead_in_seconds,
)

# 36 pt square, placed off-canvas: the same marker geometry upstream writes
# (AUDIO_MARKER_OFF_CANVAS_EMU / AUDIO_MARKER_SIZE_EMU = -36 pt / 36 pt).
_AUDIO_RECT = [-36.0, -36.0, 36.0, 36.0]
_MP3_BITRATES = {
    (1, 1): (32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
    (1, 2): (32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
    (1, 3): (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    (2, 1): (32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
    (2, 2): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
    (2, 3): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
_MP3_SAMPLE_RATES = {
    1: (44100, 48000, 32000),
    2: (22050, 24000, 16000),
    25: (11025, 12000, 8000),
}


@dataclass
class NarrationSettings:
    """Narration audio matched to SVG stems plus the page-timing options."""

    files: dict[str, Path] = field(default_factory=dict)
    timings: bool = False
    recorded: bool = False
    start_floor: float = DEFAULT_NARRATION_START_FLOOR
    padding: float = 0.5
    warnings: list[str] = field(default_factory=list)


@dataclass
class SlideNarration:
    """DeckCraft narration commands for one slide."""

    commands: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _seconds(value: Any, default: float, label: str, warnings: list[str]) -> float:
    if value is None:
        return default
    try:
        return validate_seconds(value, label, allow_zero=True)
    except ValueError as exc:
        warnings.append(f'{exc}; used {default}s')
        return default


def resolve_narration(project_path: Path, options: Any, pages: list[Path]) -> NarrationSettings:
    """Resolve the narration flags and the audio files matched to the SVG pages.

    Mirrors upstream: `--recorded-narration DIR` needs one audio file per page and
    turns the page timings on, `--narration-audio-dir DIR` allows partial coverage
    (timings only with `--use-narration-timings`), and a relative DIR is resolved
    from the project root. Unlike `--backend pptx`, nothing qualifies the export
    file name (`_narrated`): the DeckCraft deliverable keeps its own name.
    """
    settings = NarrationSettings()
    warnings = settings.warnings

    def option(name: str) -> Any:
        return getattr(options, name, None)

    recorded = bool(option('recorded_narration'))
    settings.recorded = recorded
    settings.timings = recorded or bool(option('use_narration_timings'))
    settings.start_floor = _seconds(
        option('narration_start_floor'), DEFAULT_NARRATION_START_FLOOR,
        'narration start floor', warnings,
    )
    settings.padding = _seconds(option('narration_padding'), 0.5, 'narration padding', warnings)

    directory = option('recorded_narration') or option('narration_audio_dir')
    if not directory:
        return settings
    audio_dir = Path(directory)
    if not audio_dir.is_absolute():
        audio_dir = Path(project_path) / audio_dir
    if not audio_dir.is_dir():
        if recorded:
            raise ValueError(f'Recorded narration directory does not exist: {audio_dir}')
        warnings.append(f'narration audio directory does not exist: {audio_dir}; narration skipped')
        return settings
    try:
        settings.files = find_narration_files(audio_dir, list(pages))
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    missing = [page.stem for page in pages if page.stem not in settings.files]
    if recorded and missing:
        raise ValueError(
            'Recorded narration requires one supported audio file per slide. '
            f'Matched {len(settings.files)}/{len(pages)} slide(s). '
            f'Missing audio for: {", ".join(missing[:20])}',
        )
    if recorded:
        unreadable = [
            f'{page.stem}: {settings.files[page.stem]}'
            for page in pages
            if audio_duration(settings.files[page.stem]) is None
        ]
        if unreadable:
            # Upstream: `Recorded narration requires readable audio durations` -> exit 1.
            raise ValueError(
                'Recorded narration requires readable audio durations (replace the listed '
                f'audio files): {"; ".join(unreadable[:20])}',
            )
    if not recorded and missing:
        warnings.append(
            f'Narration audio matched {len(settings.files)}/{len(pages)} slide(s); '
            'unmatched slides export without audio',
        )
    if settings.timings and settings.files and settings.start_floor > 0:
        # DeckCraft 0.20.0 has no start delay for autoplay media (`media.options`
        # only trims and fades), so the floor silence is not in the audio track:
        # the page just advances that much later.
        warnings.append(
            'DeckCraft autoplay starts narration at the slide transition (no start delay); '
            'the narration start floor is added to the page auto-advance only',
        )
    return settings


def _wav_duration(data: bytes) -> float | None:
    if data[:4] != b'RIFF' or data[8:12] != b'WAVE':
        return None
    byte_rate = data_bytes = None
    offset = 12
    while offset + 8 <= len(data):
        chunk_id = data[offset:offset + 4]
        size = struct.unpack('<I', data[offset + 4:offset + 8])[0]
        if chunk_id == b'fmt ' and offset + 20 <= len(data):
            byte_rate = struct.unpack('<I', data[offset + 16:offset + 20])[0]
        elif chunk_id == b'data':
            data_bytes = min(size, len(data) - offset - 8)
            break
        offset += 8 + size + (size & 1)
    if not byte_rate or not data_bytes:
        return None
    return data_bytes / byte_rate


def _mp3_duration(data: bytes) -> float | None:
    # Sums MPEG frame durations; a leading Xing/Info frame is counted, so an ffmpeg
    # mp3 reads ~3 frames (~70 ms) longer than ffprobe.
    end = len(data)
    if end >= 128 and data[end - 128:end - 125] == b'TAG':
        end -= 128  # the ID3v1 footer is no audio and can hold a false sync
    offset = 0
    if data[:3] == b'ID3' and len(data) >= 10:
        size = data[6:10]
        offset = 10 + (size[0] << 21 | size[1] << 14 | size[2] << 7 | size[3])
    seconds = 0.0
    frames = 0
    while offset + 4 <= end:
        b1, b2 = data[offset + 1], data[offset + 2]
        if data[offset] != 0xFF or b1 & 0xE0 != 0xE0:
            offset += 1
            continue
        version = {3: 1, 2: 2, 0: 25}.get((b1 >> 3) & 3)
        layer = {3: 1, 2: 2, 1: 3}.get((b1 >> 1) & 3)
        bitrate_id, rate_id = (b2 >> 4) & 0xF, (b2 >> 2) & 3
        if version is None or layer is None or bitrate_id in (0, 15) or rate_id == 3:
            offset += 1
            continue
        bitrate = _MP3_BITRATES[(1 if version == 1 else 2, layer)][bitrate_id - 1] * 1000
        rate = _MP3_SAMPLE_RATES[version][rate_id]
        samples = {1: 384, 2: 1152}.get(layer, 1152 if version == 1 else 576)
        length = samples // 8 * bitrate // rate + ((b2 >> 1) & 1) * (4 if layer == 1 else 1)
        if length < 4:
            offset += 1
            continue
        seconds += samples / rate
        frames += 1
        offset += length
    return seconds if frames else None


def _iso_boxes(data: bytes, start: int, end: int):
    offset = start
    while offset + 8 <= end:
        size, kind = struct.unpack('>I4s', data[offset:offset + 8])
        header = 8
        if size == 1 and offset + 16 <= end:
            size = struct.unpack('>Q', data[offset + 8:offset + 16])[0]
            header = 16
        elif size == 0:
            size = end - offset
        if size < header:
            return
        yield kind, offset + header, min(offset + size, end)
        offset += size


def _m4a_duration(data: bytes) -> float | None:
    """Duration from the `moov/mvhd` timescale and duration fields."""
    if data[4:8] != b'ftyp':
        return None
    for kind, body, end in _iso_boxes(data, 0, len(data)):
        if kind != b'moov':
            continue
        for child, child_body, child_end in _iso_boxes(data, body, end):
            if child != b'mvhd' or child_body >= child_end:
                continue
            if data[child_body] == 1 and child_body + 32 <= child_end:
                timescale, duration = struct.unpack('>IQ', data[child_body + 20:child_body + 32])
            elif child_body + 20 <= child_end:
                timescale, duration = struct.unpack('>II', data[child_body + 12:child_body + 20])
            else:
                return None
            return duration / timescale if timescale and duration else None
    return None


def audio_duration(path: Path) -> float | None:
    """Narration length in seconds read from the container header; None when unreadable.

    DeckCraft aborts the whole run on an audio file it cannot probe (`insert.audio`
    exits 1), so an unreadable file also means "do not embed it".
    """
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    suffix = Path(path).suffix.lower()
    try:
        if suffix == '.wav':
            return _wav_duration(data)
        if suffix == '.mp3':
            return _mp3_duration(data)
        if suffix == '.m4a':
            return _m4a_duration(data)
    except (struct.error, IndexError):
        return None
    return None


def slide_narration(settings: NarrationSettings, page_stem: str, transition_ms: int = 0) -> SlideNarration:
    """DeckCraft `insert.audio` / `media.options` / `transition.timing` for one slide.

    The advance time is upstream recorded narration's
    `lead_in(start_floor, transition) + audio length + page tail padding`.
    """
    slide = SlideNarration()
    path = settings.files.get(page_stem)
    if path is None:
        return slide
    duration = audio_duration(path)
    if duration is None:
        slide.warnings.append(
            f'narration audio {path.name} has no readable duration (corrupt or unsupported); '
            'slide exported without narration',
        )
        return slide
    slide.commands.append(('insert.audio', {'path': str(path.resolve()), 'rect': list(_AUDIO_RECT)}))
    slide.commands.append(('media.options', {'autoplay': True, 'acrossSlides': False, 'hide': True}))
    if settings.timings:
        lead_in = narration_lead_in_seconds(transition_ms / 1000, start_floor=settings.start_floor)
        # Upstream `_seconds_to_ms` truncates (`int`), so total.srt/narration_sync stay exact.
        advance_ms = int((lead_in + duration + settings.padding) * 1000)
        # advClick=0 like upstream recorded narration; DeckCraft starts the audio
        # at the transition (delay 0), so only the advance carries the lead-in.
        slide.commands.append(('transition.timing', {'after': advance_ms, 'onClick': False}))
    return slide
