#!/usr/bin/env python3
"""Tests for the SVG -> DeckCraft command converter (primitives MVP)."""

from __future__ import annotations

import io
import json
import math
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from svg_to_deckcraft import export_deckcraft, find_deckcraft_cli  # noqa: E402
from svg_to_deckcraft.converter import command_file_text, convert_svg  # noqa: E402


MINI_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720">'
    '<defs>'
    '<linearGradient id="g1" x1="0" y1="0" x2="1" y2="0">'
    '<stop offset="0" stop-color="#000000"/><stop offset="1" stop-color="#FFFFFF"/>'
    '</linearGradient>'
    '</defs>'
    '<rect x="64" y="48" width="320" height="120" rx="16" fill="#112233" opacity="0.5"/>'
    '<circle cx="640" cy="360" r="80" fill="#FF0000" stroke="#FFFFFF" stroke-width="4"/>'
    '<text x="640" y="600" font-family="Inter" font-size="40" fill="#FFFFFF" '
    'text-anchor="middle" font-weight="bold">Hello <tspan>World</tspan></text>'
    '<image x="100" y="400" width="200" height="100" href="data:image/png;base64,AAAA"/>'
    '<rect x="700" y="100" width="200" height="100" fill="url(#g1)"/>'
    '</svg>'
)


def _page(body: str) -> str:
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720">{body}</svg>'


class ConverterParserTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = convert_svg(MINI_SVG)
        self.commands = self.plan.commands
        self.names = [name for name, _ in self.commands]

    def _payloads(self, name: str) -> list[dict]:
        return [payload for cmd, payload in self.commands if cmd == name]

    def test_slide_size_follows_viewbox(self) -> None:
        self.assertEqual(self.plan.size, (960.0, 540.0))

    def test_round_rect_maps_to_roundrect_preset_in_points(self) -> None:
        self.assertIn(
            ('shape.insert', {'preset': 'roundRect', 'rect': [48.0, 36.0, 240.0, 90.0]}),
            self.commands,
        )

    def test_fill_opacity_becomes_transparency(self) -> None:
        self.assertIn(
            ('shape.fill', {'color': '#112233', 'transparency': 0.5}),
            self.commands,
        )

    def test_circle_maps_to_ellipse_with_stroke(self) -> None:
        self.assertIn(
            ('shape.insert', {'preset': 'ellipse', 'rect': [420.0, 210.0, 120.0, 120.0]}),
            self.commands,
        )
        self.assertIn(('shape.line', {'color': '#FFFFFF', 'width': 3.0}), self.commands)

    def test_text_becomes_textbox_with_format_commands(self) -> None:
        self.assertEqual(self._payloads('insert.textBox')[0]['text'], 'Hello World')
        self.assertIn(('format.size', {'size': 30.0}), self.commands)
        self.assertIn(('format.font', {'family': 'Inter'}), self.commands)
        self.assertIn(('format.color', {'color': '#FFFFFF'}), self.commands)
        self.assertIn(('format.bold', {'on': True}), self.commands)
        self.assertIn(('format.align', {'align': 'center'}), self.commands)
        # The text box is anchored to the SVG baseline, not a default inset box.
        self.assertIn(('format.margins', {'left': 0, 'top': 0, 'right': 0, 'bottom': 0}), self.commands)
        # SVG text never re-wraps: a narrow estimated box must not break the line.
        self.assertIn(('format.wrap', {'on': False}), self.commands)

    def test_data_uri_image_becomes_picture(self) -> None:
        pictures = self._payloads('insert.picture')
        self.assertEqual(len(pictures), 1)
        self.assertEqual(pictures[0]['data'], 'AAAA')
        self.assertEqual(pictures[0]['rect'], [75.0, 300.0, 150.0, 75.0])

    def test_linear_gradient_becomes_gradient_fill(self) -> None:
        self.assertIn(
            {'gradient': {'stops': [[0.0, '#000000'], [1.0, '#FFFFFF']], 'kind': 'linear'}},
            self._payloads('shape.fill'),
        )

    def test_group_attributes_are_inherited(self) -> None:
        plan = convert_svg(_page('<g fill="#00FF00" opacity="0.25"><rect x="0" y="0" width="80" height="40"/></g>'))
        self.assertIn(('shape.fill', {'color': '#00FF00', 'transparency': 0.75}), plan.commands)

    def test_none_fill_is_explicit(self) -> None:
        plan = convert_svg(_page('<rect x="0" y="0" width="80" height="40" fill="none" stroke="#222222"/>'))
        self.assertIn(('shape.fill', {'none': True}), plan.commands)
        self.assertIn(('shape.line', {'color': '#222222', 'width': 0.75}), plan.commands)

    def test_path_becomes_closed_freeform(self) -> None:
        plan = convert_svg(_page('<path d="M 0 0 L 100 0 L 100 100 Z" fill="#123456"/>'))
        self.assertIn(
            ('shape.freeform', {'points': [[0.0, 0.0], [75.0, 0.0], [75.0, 75.0]], 'closed': True}),
            plan.commands,
        )

    def test_line_and_rotation(self) -> None:
        plan = convert_svg(
            _page('<line x1="0" y1="0" x2="100" y2="50" stroke="#000000"/>'
                  '<rect x="10" y="10" width="50" height="50" transform="rotate(30)" fill="#000000"/>')
        )
        self.assertIn(
            ('shape.freeform', {'points': [[0.0, 0.0], [75.0, 37.5]], 'closed': False}),
            plan.commands,
        )
        self.assertIn(('shape.rotate', {'deg': 30.0}), plan.commands)

    def test_drop_shadow_filter_becomes_effect(self) -> None:
        plan = convert_svg(_page(
            '<defs><filter id="f1"><feDropShadow dx="4" dy="8" stdDeviation="6" flood-color="#000000"/>'
            '</filter></defs>'
            '<rect x="0" y="0" width="80" height="40" fill="#000000" filter="url(#f1)"/>'
        ))
        effects = [payload for cmd, payload in plan.commands if cmd == 'shape.effects']
        self.assertEqual(len(effects), 1)
        shadow = effects[0]['shadow']
        self.assertEqual(shadow['color'], '#000000')
        self.assertAlmostEqual(shadow['dist'], math.hypot(4, 8) * 0.75, places=1)


class CommandFileTests(unittest.TestCase):
    def test_command_file_has_file_new_and_one_slide_per_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pages = []
            for index in (1, 2):
                page = Path(tmp) / f'p{index:02d}.svg'
                page.write_text(_page('<rect x="0" y="0" width="1280" height="720" fill="#FFFFFF"/>'),
                                encoding='utf-8')
                pages.append(page)
            lines = command_file_text(pages).splitlines()
        self.assertTrue(lines[0].startswith('file.new='))
        self.assertEqual(json.loads(lines[0].split('=', 1)[1]), {'blank': True})
        self.assertEqual(sum(line.startswith('slide.new=') for line in lines), 2)


class ExportDeckcraftTests(unittest.TestCase):
    def test_missing_svg_pages_returns_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'demo'
            (project / 'svg_output').mkdir(parents=True)
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(output=None, source=None))
        self.assertEqual(rc, 1)
        self.assertIn('DeckCraft', err.getvalue())
        self.assertIn('no SVG pages', err.getvalue())

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_three_pages_export_to_deckcraft_and_pptx(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'demo'
            svg_dir = project / 'svg_output'
            svg_dir.mkdir(parents=True)
            for index in (1, 2, 3):
                (svg_dir / f'p{index:02d}.svg').write_text(
                    _page(
                        '<rect x="0" y="0" width="1280" height="720" fill="#FFFFFF"/>'
                        f'<rect x="64" y="64" width="400" height="120" fill="#112233"/>'
                        f'<text x="64" y="300" font-size="40" fill="#000000">Page {index}</text>'
                    ),
                    encoding='utf-8',
                )
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(output=None, source=None))
            pptx = project / 'exports' / 'demo_DECKCRAFT.pptx'
            deckcraft = project / 'exports' / 'demo_DECKCRAFT.deckcraft'
            self.assertEqual(rc, 0, err.getvalue())
            self.assertTrue(pptx.is_file(), err.getvalue())
            self.assertTrue(deckcraft.is_file(), err.getvalue())
            info = subprocess.run(
                [find_deckcraft_cli(), 'info', str(pptx.resolve())],
                capture_output=True, text=True, encoding='utf-8', errors='replace', check=True,
            )
            self.assertEqual(len(json.loads(info.stdout)['slides']), 3)

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_output_option_redirects_pptx(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'demo'
            svg_dir = project / 'svg_output'
            svg_dir.mkdir(parents=True)
            (svg_dir / 'p01.svg').write_text(
                _page('<rect x="0" y="0" width="1280" height="720" fill="#FFFFFF"/>'), encoding='utf-8')
            target = Path(tmp) / 'out' / 'custom.pptx'
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(output=str(target), source=None))
            self.assertEqual(rc, 0, err.getvalue())
            self.assertTrue(target.is_file())
            self.assertTrue(target.with_suffix('.deckcraft').is_file())


if __name__ == '__main__':
    unittest.main()
