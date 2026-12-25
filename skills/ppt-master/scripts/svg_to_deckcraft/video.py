#!/usr/bin/env python3
"""
PPT Master - DeckCraft Video Export

Turns one DeckCraft export into an MP4: `deckcraft-cli render --all` draws one
PNG per slide, each held for the slide's advance time (`transition.timing.after`
of the generated command lines, the value DeckCraft exports as `advTm`), and
`ffmpeg` joins the frames, starting every page's narration audio at its slide.
Transitions and object animations are not drawn frame by frame: a slide is its
static PNG.

Usage:
    Imported by `svg_to_deckcraft.export_deckcraft` for `--deckcraft-video OUT.mp4`;
    not a standalone CLI.
    code = export_video(deck_path, lines, out_path, cli)

Examples:
    python3 skills/ppt-master/scripts/svg_to_pptx.py projects/demo --backend deckcraft --deckcraft-video demo.mp4

Dependencies:
    External `deckcraft-cli` (0.20+) and `ffmpeg` (libx264, aac) on PATH.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

# A slide without an auto-advance (`advTm`) has no hold time in the deck model.
DEFAULT_SLIDE_MS = 3000
FPS = 30
# A 960x540 pt slide at 2 px/pt is 1920x1080.
SCALE = 2


@dataclass
class VideoSlide:
    """One video slide: its rendered PNG, hold time and narration audio."""

    image: Path
    milliseconds: int
    audio: Path | None = None


def slide_specs(lines: list[str], default_ms: int = DEFAULT_SLIDE_MS) -> list[tuple[int, Path | None]]:
    """(hold ms, narration audio) per slide, read from the DeckCraft command lines.

    The hold time is the slide's last `transition.timing.after` — the value DeckCraft
    exports as `advTm`; narration timings are emitted last and so win over a sidecar
    or `--auto-advance` timing. A slide without a positive advance holds `default_ms`.
    """
    specs: list[tuple[int, Path | None]] = []
    for line in lines:
        command, separator, payload = line.partition('=')
        if not separator:
            continue
        if command == 'slide.new':
            specs.append((default_ms, None))
        elif command == 'transition.timing' and specs:
            after = json.loads(payload).get('after')
            if isinstance(after, (int, float)) and after > 0:
                specs[-1] = (int(after), specs[-1][1])
        elif command == 'insert.audio' and specs:
            specs[-1] = (specs[-1][0], Path(json.loads(payload)['path']))
    return specs


def _frame_sort_key(path: Path) -> int:
    """Numeric slide index of `slide-NN.png` (`render --all` does not zero-pad past 99)."""
    match = re.search(r'(\d+)$', path.stem)
    return int(match.group(1)) if match else 0


def sort_frames(paths: list[Path]) -> list[Path]:
    """Frames in slide order; lexical sort would put slide-100 before slide-11."""
    return sorted(paths, key=_frame_sort_key)


def concat_list_text(slides: list[VideoSlide]) -> str:
    """ffmpeg concat-demuxer list: one image per slide with its hold time.

    The last file is repeated without a duration: the demuxer ignores a trailing
    `duration` entry, so the repeat gives the final slide its full hold time. A concat
    list keeps the command line short (one `-i` instead of one input per slide, which
    overflows the Windows 32k command line at ~200 slides).
    """
    lines: list[str] = []
    for slide in slides:
        quoted = str(slide.image).replace("'", "'\\''")
        lines.append(f"file '{quoted}'")
        lines.append(f'duration {slide.milliseconds / 1000:.3f}')
    if slides:
        quoted = str(slides[-1].image).replace("'", "'\\''")
        lines.append(f"file '{quoted}'")
    return '\n'.join(lines) + '\n'


def filter_graph_text(slides: list[VideoSlide], fps: int = FPS) -> str:
    """Filter graph: video from the concat list, narration delayed to its slide start.

    Written to a file (`-/filter_complex FILE`): the graph is ~105 characters per
    narrated slide, which overflowed the Windows 32k command line at ~195 slides.
    """
    chains = [f'[0:v]fps={fps},format=yuv420p[v]']
    labels: list[str] = []
    start_ms = 0
    audio_count = 0
    for index, slide in enumerate(slides):
        if slide.audio is not None:
            labels.append(f'[a{index}]')
            # Inputs are only the narrated slides, so the input index counts audio, not
            # slides: a partially narrated deck would otherwise point past the inputs.
            chains.append(
                f'[{1 + audio_count}:a]atrim=duration={slide.milliseconds / 1000:.3f},'
                f'aresample=48000,aformat=channel_layouts=stereo,'
                f'adelay={start_ms}:all=1[a{index}]',
            )
            audio_count += 1
        start_ms += slide.milliseconds
    if labels:
        # apad + `-t` keep the audio stream as long as the video on a quiet tail.
        chains.append(''.join(labels) + f'amix=inputs={len(labels)}:normalize=0,apad[a]')
    return ';'.join(chains)


def ffmpeg_command(ffmpeg: str, slides: list[VideoSlide], out_path: Path, list_path: Path, filter_path: Path, fps: int = FPS) -> list[str]:
    """ffmpeg argv: the concat list drives the video, narration is delayed per slide."""
    args = [ffmpeg, '-y', '-loglevel', 'error', '-f', 'concat', '-safe', '0', '-i', str(list_path)]
    has_audio = False
    for slide in slides:
        if slide.audio is not None:
            args.extend(['-i', str(slide.audio)])
            has_audio = True
    args.extend(['-/filter_complex', str(filter_path), '-map', '[v]'])
    if has_audio:
        args.extend(['-map', '[a]', '-c:a', 'aac'])
    total_ms = sum(slide.milliseconds for slide in slides)
    args.extend([
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-movflags', '+faststart',
        '-t', f'{total_ms / 1000:.3f}', str(out_path),
    ])
    return args


def export_video(deck_path: Path, lines: list[str], out_path: Path, cli: str) -> int:
    """Render `deck_path` and encode the MP4 `out_path`; returns a process exit code."""
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg is None:
        print(
            'Error: DeckCraft video: ffmpeg not found on PATH; install ffmpeg (libx264/aac).',
            file=sys.stderr,
        )
        return 1
    specs = slide_specs(lines)
    if not specs:
        print('Error: DeckCraft video: no slides in the DeckCraft command script.', file=sys.stderr)
        return 1
    out_path = Path(out_path)
    if not out_path.suffix:
        out_path = out_path.with_suffix('.mp4')
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # ffmpeg writes a sibling `.part` file that only replaces the target on success,
    # so a failed encode leaves no half MP4 behind.
    partial = out_path.with_name(f'{out_path.stem}.part{out_path.suffix}')
    try:
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [cli, 'render', str(deck_path), '--all', '--scale', str(SCALE), tmp],
                capture_output=True, text=True, encoding='utf-8', errors='replace',
            )
            frames = sort_frames(list(Path(tmp).glob('slide-*.png')))
            if result.returncode != 0 or len(frames) != len(specs):
                detail = (result.stderr or result.stdout).strip()
                suffix = f': {detail}' if detail else ''
                print(
                    f'Error: DeckCraft video: deckcraft-cli render failed (exit {result.returncode}, '
                    f'{len(frames)} of {len(specs)} slides drawn){suffix}',
                    file=sys.stderr,
                )
                return 1
            slides = [
                VideoSlide(image, milliseconds, audio)
                for image, (milliseconds, audio) in zip(frames, specs)
            ]
            list_path = Path(tmp) / 'slides.concat.txt'
            list_path.write_text(concat_list_text(slides), encoding='utf-8')
            filter_path = Path(tmp) / 'filter.txt'
            filter_path.write_text(filter_graph_text(slides), encoding='utf-8')
            command = ffmpeg_command(ffmpeg, slides, partial, list_path, filter_path)
            # shortcut: only the per-slide audio inputs still grow with N (~60 chars each);
            # switch them to a concat-style input if narrated decks pass ~400 slides.
            command_length = len(' '.join(command))
            if command_length > 31000:
                print(
                    'Error: DeckCraft video: ffmpeg command line too long for Windows '
                    f'({command_length} chars, limit 32767); split the deck.',
                    file=sys.stderr,
                )
                return 1
            result = subprocess.run(
                command,
                capture_output=True, text=True, encoding='utf-8', errors='replace',
            )
            if result.returncode != 0 or not partial.is_file():
                detail = (result.stderr or result.stdout).strip()
                suffix = f': {detail}' if detail else ''
                print(
                    f'Error: DeckCraft video: ffmpeg failed (exit {result.returncode}){suffix}',
                    file=sys.stderr,
                )
                return 1
            partial.replace(out_path)
    finally:
        partial.unlink(missing_ok=True)
    total = sum(milliseconds for milliseconds, _audio in specs) / 1000
    print(f'DeckCraft video: {out_path} ({total:.1f} s)', file=sys.stderr)
    return 0
