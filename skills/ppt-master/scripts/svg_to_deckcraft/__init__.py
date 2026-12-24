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

from slide_roster import discover_slide_svgs  # noqa: E402
from svg_to_deckcraft.converter import command_file_text  # noqa: E402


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
    directories = [Path(source)] if source else [project_path / 'svg_output', project_path / 'svg_final']
    for directory in directories:
        if directory.is_dir():
            pages = discover_slide_svgs(directory)
            if pages:
                return pages
    return []


def export_deckcraft(project_path: Path, options: Any) -> int:
    """Export a project through DeckCraft; returns a process exit code."""
    project_path = Path(project_path)
    pages = _svg_pages(project_path, getattr(options, 'source', None))
    if not pages:
        print(
            f'Error: DeckCraft backend: no SVG pages found in {project_path}/svg_output '
            '(or svg_final); generate the SVG pages first.',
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
    command_file = pptx_path.with_suffix('.commands.txt')
    try:
        command_file.write_text(command_file_text(pages), encoding='utf-8')
    except (OSError, ValueError) as exc:
        raise DeckcraftBackendError(f'DeckCraft backend: cannot convert SVG pages: {exc}') from exc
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
    return 0


__all__ = ['DeckcraftBackendError', 'export_deckcraft', 'find_deckcraft_cli']
