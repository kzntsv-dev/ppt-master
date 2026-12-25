#!/usr/bin/env python3
"""
PPT Master - DeckCraft Export Backend

Alternative final stage for `--backend deckcraft`: authored SVG pages become a
DeckCraft command script (`svg_to_deckcraft/converter.py`), saved as
`.deckcraft` and exported to `.pptx` through `deckcraft-cli`. Design note:
docs/deckcraft-backend.md.

Usage:
    from svg_to_deckcraft import export_deckcraft
    code = export_deckcraft(Path("projects/demo"), options)  # options: cli args namespace

Examples:
    python3 skills/ppt-master/scripts/svg_to_pptx.py projects/demo --backend deckcraft
    python3 skills/ppt-master/scripts/svg_to_pptx.py projects/demo --backend deckcraft --deckcraft-video demo.mp4

Dependencies:
    External `deckcraft-cli` (0.20+); Python standard library only.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from svg_to_pptx.pptx_package.discovery import find_svg_files  # noqa: E402
from svg_to_deckcraft.converter import build_script, shape_ids_from_answers  # noqa: E402
from svg_to_deckcraft.motion import resolve_motion  # noqa: E402
from svg_to_deckcraft.narration import resolve_narration  # noqa: E402
from svg_to_deckcraft.video import export_video  # noqa: E402


class DeckcraftBackendError(RuntimeError):
    """Raised when the DeckCraft backend cannot export a project."""


def find_deckcraft_cli() -> str | None:
    """Locate deckcraft-cli: DECKCRAFT_CLI, PATH, or the default Windows install."""
    candidates = [
        os.environ.get('DECKCRAFT_CLI'),
        shutil.which('deckcraft-cli'),
        shutil.which('deckcraft-cli.exe'),
        Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'DeckCraft' / 'deckcraft-cli.exe',
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return None


def _svg_pages(project_path: Path, source: str | None) -> list[Path]:
    """Resolve the SVG page roster with the CLI's `-s/--source` contract.

    `source` is project-relative (`output` -> `svg_output`, `final` -> `svg_final`);
    the default is `output` with no fallback to `svg_final` — pass `final` for those.
    """
    pages, _ = find_svg_files(project_path, source or 'output', allow_fallback=False)
    return pages


def export_deckcraft(project_path: Path, options: Any) -> int:
    """Export a project through DeckCraft; returns a process exit code."""
    project_path = Path(project_path)
    source = getattr(options, 'source', None) or 'output'
    pages = _svg_pages(project_path, source)
    if not pages:
        print(
            f'Error: DeckCraft backend: no SVG pages found in {project_path}/{source} '
            '(pass -s/--source to pick another source directory); generate the SVG pages first.',
            file=sys.stderr,
        )
        return 1
    cli = find_deckcraft_cli()
    if cli is None:
        print(
            'Error: DeckCraft backend: deckcraft-cli not found; install DeckCraft 0.20+ '
            'or set DECKCRAFT_CLI to the executable.',
            file=sys.stderr,
        )
        return 1
    output = getattr(options, 'output', None)
    if output:
        pptx_path = Path(output)
        if pptx_path.suffix.lower() != '.pptx':
            pptx_path = pptx_path.with_suffix('.pptx')
    else:
        pptx_path = project_path / 'exports' / f'{project_path.name}_DECKCRAFT.pptx'
    deckcraft_path = pptx_path.with_suffix('.deckcraft')
    pptx_path.parent.mkdir(parents=True, exist_ok=True)
    # Diagnostics stay in the project's validation/ tree, not next to the deliverable.
    command_file = project_path / 'validation' / f'{pptx_path.stem}.commands.txt'
    command_file.parent.mkdir(parents=True, exist_ok=True)
    warning_file = command_file.with_name(f'{pptx_path.stem}.warnings.txt')
    try:
        motion = resolve_motion(project_path, options)
    except ValueError as exc:
        print(f'Error: DeckCraft backend: {exc}', file=sys.stderr)
        return 1
    try:
        narration = resolve_narration(project_path, options, pages)
    except ValueError as exc:
        print(f'Error: DeckCraft backend: {exc}', file=sys.stderr)
        return 1
    warnings: list[str] = []
    for warning in [*motion.warnings, *narration.warnings]:
        print(f'Warning: deckcraft converter: {warning}', file=sys.stderr)
        warnings.append(warning)

    def write_warnings() -> None:
        if warnings:
            warning_file.write_text('\n'.join(warnings) + '\n', encoding='utf-8')
        elif warning_file.exists():
            warning_file.unlink()

    try:
        script = build_script(pages, warnings, motion, narration)
    except (OSError, ValueError) as exc:
        raise DeckcraftBackendError(f'DeckCraft backend: cannot convert SVG pages: {exc}') from exc
    if narration.recorded:
        # Upstream exits 1 too: recorded narration cannot wait for a presenter click.
        on_click = [
            name for _index, name, rows in script.animations
            if any(row.payload.get('start') == 'onClick' for row in rows)
        ]
        if on_click:
            print(
                'Error: DeckCraft backend: --recorded-narration cannot be used with '
                'on-click object animations; use after-previous / with-previous for '
                'authored animation rows.',
                file=sys.stderr,
            )
            for name in on_click[:20]:
                print(f'  on-click trigger: {name}', file=sys.stderr)
            return 1
    command_file.write_text(script.render(), encoding='utf-8')
    if script.animations:
        # Object animations target DeckCraft shape ids, which only exist once the
        # commands run; a --print probe run reads them back before the real export
        # (a second full CLI run for every animated deck).
        probe = subprocess.run(
            [cli, 'run', '--cmd-file', str(command_file.resolve()), '--print'],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
        )
        if probe.returncode != 0:
            detail = (probe.stderr or probe.stdout).strip()
            warnings.append(f'DeckCraft backend: probe run failed (exit {probe.returncode}): {detail}')
            write_warnings()
            print(
                f'Error: deckcraft-cli probe run failed (exit {probe.returncode}): {detail}',
                file=sys.stderr,
            )
            return 1
        shape_ids = shape_ids_from_answers(probe.stdout, len(script.lines), script.shape_lines)
        if shape_ids is None:
            warnings.append(
                'DeckCraft backend: object animations skipped; shape ids could not be read '
                'from the deckcraft-cli --print answers',
            )
            print(f'Warning: deckcraft converter: {warnings[-1]}', file=sys.stderr)
        else:
            command_file.write_text(script.render(shape_ids, warnings), encoding='utf-8')
    write_warnings()
    result = subprocess.run(
        [
            cli, 'run', '--cmd-file', str(command_file.resolve()),
            '--save', str(deckcraft_path.resolve()), '--export', str(pptx_path.resolve()),
        ],
        capture_output=True, text=True, encoding='utf-8', errors='replace',
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        print(f'Error: deckcraft-cli run failed (exit {result.returncode}): {detail}', file=sys.stderr)
        return 1
    print(f'DeckCraft export: {pptx_path} (+ {deckcraft_path.name})', file=sys.stderr)
    video = getattr(options, 'deckcraft_video', None)
    if video:
        return export_video(pptx_path, script.lines, Path(video), cli)
    return 0


__all__ = ['DeckcraftBackendError', 'export_deckcraft', 'find_deckcraft_cli']
