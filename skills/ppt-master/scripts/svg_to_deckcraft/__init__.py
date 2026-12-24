"""DeckCraft export backend for PPT Master (sibling of svg_to_pptx).

The backend turns the same authored SVG pages into a DeckCraft command script,
saves `.deckcraft`, and exports `.pptx` through `deckcraft-cli`.

Status: transitional seam (task:5931). `export_deckcraft` is wired into the CLI
`--backend deckcraft` switch and raises `DeckcraftBackendError` until the
converter lands (task:5932), at which point it returns a process exit code.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


class DeckcraftBackendError(RuntimeError):
    """Raised when the DeckCraft backend cannot export a project."""


def export_deckcraft(project_path: Path, options: Any) -> int:
    """Export a project through DeckCraft; returns a process exit code.

    TODO(task:5932): SVG -> DeckCraft commands -> `.deckcraft` -> `.pptx`.
    """
    raise DeckcraftBackendError(
        'DeckCraft backend is not implemented yet: '
        f'cannot export {project_path} (task:5931 seam, converter is task:5932).'
    )


__all__ = ['DeckcraftBackendError', 'export_deckcraft']
