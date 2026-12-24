#!/usr/bin/env python3
"""Tests for the --backend switch of the svg_to_pptx CLI (PPTX + DeckCraft)."""

from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from svg_to_pptx.pptx_package.cli import main  # noqa: E402


class BackendSwitchTests(unittest.TestCase):
    def test_unknown_backend_rejected(self) -> None:
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                main(['/nonexistent/project', '--backend', 'bogus'])
        self.assertEqual(ctx.exception.code, 2)

    def test_deckcraft_backend_dispatches_to_exporter(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(['/nonexistent/project', '--backend', 'deckcraft'])
        self.assertEqual(rc, 1)
        self.assertIn('DeckCraft', err.getvalue())
        # The exporter owns the failure, not the upstream project validation.
        self.assertIn('no SVG pages', err.getvalue())

    def test_explicit_pptx_backend_keeps_pptx_path(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(['/nonexistent/project', '--backend', 'pptx'])
        self.assertNotEqual(rc, 0)
        self.assertNotIn('DeckCraft', err.getvalue())

    def test_default_backend_is_pptx(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(['/nonexistent/project'])
        self.assertNotEqual(rc, 0)
        self.assertNotIn('DeckCraft', err.getvalue())


if __name__ == '__main__':
    unittest.main()
