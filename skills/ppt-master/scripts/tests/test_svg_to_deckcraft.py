#!/usr/bin/env python3
"""Tests for the SVG -> DeckCraft command converter (primitives MVP)."""

from __future__ import annotations

import base64
import io
import json
import math
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from svg_to_deckcraft import _svg_pages, export_deckcraft, find_deckcraft_cli  # noqa: E402
from svg_to_deckcraft.converter import command_file_text, convert_svg  # noqa: E402
from text_measure import measure_text  # noqa: E402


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
        self.assertIn(('format.font', {'family': 'Inter', 'eastAsia': 'Microsoft YaHei'}), self.commands)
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


def _text_groups(commands: list[tuple[str, dict]]) -> list[dict]:
    """Group the format commands that follow each insert.textBox."""
    groups: list[dict] = []
    for name, payload in commands:
        if name == 'insert.textBox':
            groups.append({'box': payload, 'cmds': []})
        elif groups and name.startswith('format.'):
            groups[-1]['cmds'].append((name, payload))
    return groups


class TextLineTests(unittest.TestCase):
    def test_multiline_tspan_becomes_one_textbox_per_line(self) -> None:
        plan = convert_svg(_page(
            '<text x="272" y="352" font-family="Arial" font-size="24" fill="#1A1A1A">'
            '老旧小区、<tspan x="272" dy="24">公益性水利</tspan></text>'
        ))
        boxes = [payload for cmd, payload in plan.commands if cmd == 'insert.textBox']
        self.assertEqual([box['text'] for box in boxes], ['老旧小区、', '公益性水利'])
        # Both lines keep the column x (272 * 0.75) and drop 24 SVG units (18 pt).
        self.assertEqual([box['rect'][0] for box in boxes], [204.0, 204.0])
        self.assertEqual([box['rect'][1] for box in boxes], [247.8, 265.8])

    def test_tspan_own_font_size_weight_and_fill_style_its_line(self) -> None:
        plan = convert_svg(_page(
            '<text x="100" y="100" font-family="Arial" font-size="20" fill="#111111">first'
            '<tspan dy="30" font-size="40" font-weight="bold" fill="#FF0000">second</tspan></text>'
        ))
        groups = _text_groups(plan.commands)
        self.assertEqual(len(groups), 2)
        self.assertEqual(groups[0]['box']['text'], 'first')
        self.assertIn(('format.size', {'size': 15.0}), groups[0]['cmds'])
        self.assertIn(('format.color', {'color': '#111111'}), groups[0]['cmds'])
        self.assertNotIn(('format.bold', {'on': True}), groups[0]['cmds'])
        self.assertEqual(groups[1]['box']['text'], 'second')
        self.assertIn(('format.size', {'size': 30.0}), groups[1]['cmds'])
        self.assertIn(('format.color', {'color': '#FF0000'}), groups[1]['cmds'])
        self.assertIn(('format.bold', {'on': True}), groups[1]['cmds'])

    def test_inline_tspan_stays_on_one_line(self) -> None:
        plan = convert_svg(_page(
            '<text x="0" y="100" font-size="20" fill="#000000">Hello <tspan fill="#FF0000">World</tspan></text>'
        ))
        boxes = [payload for cmd, payload in plan.commands if cmd == 'insert.textBox']
        self.assertEqual([box['text'] for box in boxes], ['Hello World'])

    def test_centred_text_uses_measured_width_and_height(self) -> None:
        content = '风险类别风险类别'
        plan = convert_svg(_page(
            f'<text x="640" y="360" font-family="Microsoft YaHei" font-size="32" fill="#000000" '
            f'text-anchor="middle">{content}</text>'
        ))
        box = [payload for cmd, payload in plan.commands if cmd == 'insert.textBox'][0]
        width = measure_text(content, size=24.0, family='Microsoft YaHei', weight='normal', include_headroom=False)
        self.assertAlmostEqual(box['rect'][2], round(width, 2), places=1)
        self.assertAlmostEqual(box['rect'][0], round(640 * 0.75 - width / 2, 2), places=1)
        # The old len*0.6*size heuristic gave a box far narrower than the CJK ink.
        self.assertGreater(box['rect'][2], len(content) * 0.6 * 24.0)
        self.assertIn(('format.align', {'align': 'center'}), plan.commands)

    def test_end_anchored_bold_text_uses_measured_width(self) -> None:
        content = 'Revenue bridge by segment'
        plan = convert_svg(_page(
            f'<text x="1200" y="100" font-family="Arial" font-size="40" font-weight="bold" fill="#000000" '
            f'text-anchor="end">{content}</text>'
        ))
        box = [payload for cmd, payload in plan.commands if cmd == 'insert.textBox'][0]
        width = measure_text(content, size=30.0, family='Arial', weight='bold', include_headroom=False)
        self.assertAlmostEqual(box['rect'][2], round(width, 2), places=1)
        self.assertAlmostEqual(box['rect'][0], round(1200 * 0.75 - width, 2), places=1)
        self.assertIn(('format.align', {'align': 'right'}), plan.commands)

    def test_text_box_top_leaves_ascender_above_the_baseline(self) -> None:
        plan = convert_svg(_page('<text x="0" y="100" font-size="40" fill="#000000">Hi</text>'))
        box = [payload for cmd, payload in plan.commands if cmd == 'insert.textBox'][0]
        # baseline 75 pt, Arial ascent ~0.9 em of the 30 pt font.
        self.assertEqual(box['rect'][1], 48.0)
        self.assertEqual(box['rect'][3], 36.0)

    def test_group_fill_opacity_is_inherited_by_shapes_and_text(self) -> None:
        plan = convert_svg(_page(
            '<g fill="#FF0000" fill-opacity="0.5">'
            '<rect x="0" y="0" width="80" height="40"/><text x="0" y="100" font-size="20">Hi</text></g>'
        ))
        self.assertIn(('shape.fill', {'color': '#FF0000', 'transparency': 0.5}), plan.commands)
        self.assertIn(('format.textTransparency', {'value': 0.5}), plan.commands)

    def test_root_presentation_attributes_are_inherited(self) -> None:
        plan = convert_svg(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720" font-family="Georgia" '
            'font-size="32" fill="#00AA00" fill-opacity="0.5">'
            '<rect x="0" y="0" width="80" height="40"/><text x="10" y="100">Hi</text></svg>'
        )
        self.assertIn(('shape.fill', {'color': '#00AA00', 'transparency': 0.5}), plan.commands)
        self.assertIn(('format.size', {'size': 24.0}), plan.commands)
        self.assertIn(('format.font', {'family': 'Georgia', 'eastAsia': 'SimSun'}), plan.commands)
        self.assertIn(('format.color', {'color': '#00AA00'}), plan.commands)
        self.assertIn(('format.textTransparency', {'value': 0.5}), plan.commands)


class PrimitiveCoverageTests(unittest.TestCase):
    def test_ellipse_polygon_and_polyline(self) -> None:
        plan = convert_svg(_page(
            '<ellipse cx="640" cy="360" rx="100" ry="50" fill="#0000FF"/>'
            '<polygon points="0,0 100,0 100,100" fill="#00FF00"/>'
            '<polyline points="0,0 50,50 100,0" fill="none" stroke="#000000"/>'
        ))
        self.assertIn(('shape.insert', {'preset': 'ellipse', 'rect': [405.0, 232.5, 150.0, 75.0]}), plan.commands)
        freeforms = [payload for cmd, payload in plan.commands if cmd == 'shape.freeform']
        self.assertEqual(freeforms[0], {
            'points': [[0.0, 0.0], [75.0, 0.0], [75.0, 75.0]], 'closed': True,
        })
        self.assertEqual(freeforms[1], {
            'points': [[0.0, 0.0], [37.5, 37.5], [75.0, 0.0]], 'closed': False,
        })

    def test_cubic_and_quadratic_curves_are_sampled(self) -> None:
        plan = convert_svg(_page(
            '<path d="M 0 0 C 0 100 100 100 100 0" fill="none" stroke="#000000"/>'
            '<path d="M 0 0 Q 100 0 100 100" fill="none" stroke="#000000"/>'
        ))
        cubic, quad = [payload['points'] for cmd, payload in plan.commands if cmd == 'shape.freeform']
        self.assertEqual(cubic[0], [0.0, 0.0])
        self.assertEqual(cubic[-1], [75.0, 0.0])
        self.assertIn([37.5, 56.25], cubic)
        self.assertEqual(quad[-1], [75.0, 75.0])
        self.assertIn([56.25, 18.75], quad)

    def test_radial_gradient_becomes_radial_fill(self) -> None:
        plan = convert_svg(_page(
            '<defs><radialGradient id="r1"><stop offset="0" stop-color="#FFFFFF"/>'
            '<stop offset="100%" stop-color="#000000"/></radialGradient></defs>'
            '<rect x="0" y="0" width="64" height="64" fill="url(#r1)"/>'
        ))
        self.assertIn(
            {'gradient': {'stops': [[0.0, '#FFFFFF'], [1.0, '#000000']], 'kind': 'radial'}},
            [payload for cmd, payload in plan.commands if cmd == 'shape.fill'],
        )

    def test_image_from_project_file_becomes_picture(self) -> None:
        payload = b'\x89PNG\r\n\x1a\nfake'
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'pic.png').write_bytes(payload)
            plan = convert_svg(
                _page('<image x="0" y="0" width="128" height="64" href="pic.png"/>'), base_dir=Path(tmp),
            )
        picture = [p for cmd, p in plan.commands if cmd == 'insert.picture'][0]
        self.assertEqual(base64.b64decode(picture['data']), payload)
        self.assertEqual(picture['rect'], [0.0, 0.0, 96.0, 48.0])

    def test_round_rect_keeps_corner_radius(self) -> None:
        plan = convert_svg(_page(
            '<rect x="0" y="0" width="320" height="120" rx="16" fill="#112233"/>'
            '<rect x="0" y="0" width="200" height="100" rx="100" fill="#112233"/>'
        ))
        adjusts = [payload for cmd, payload in plan.commands if cmd == 'shape.adjust']
        # OOXML roundRect adj is 1/100000 of the short side, clamped at 50000 (a pill).
        self.assertEqual(adjusts, [{'index': 0, 'value': 13333}, {'index': 0, 'value': 50000}])

    def test_multi_subpath_path_becomes_separate_freeforms(self) -> None:
        plan = convert_svg(_page(
            '<path d="M 0 0 L 100 0 L 100 100 Z M 200 200 L 300 200 L 300 300 Z" fill="#123456"/>'
        ))
        freeforms = [payload for cmd, payload in plan.commands if cmd == 'shape.freeform']
        self.assertEqual(len(freeforms), 2)
        self.assertEqual(freeforms[1]['points'], [[150.0, 150.0], [225.0, 150.0], [225.0, 225.0]])
        self.assertTrue(all(item['closed'] for item in freeforms))

    def test_stray_path_tokens_after_close_do_not_hang(self) -> None:
        done = threading.Event()
        box: list = []

        def run() -> None:
            box.append(convert_svg(_page('<path d="M 0 0 L 10 0 Z 5 5" fill="#000000"/>')))
            done.set()

        threading.Thread(target=run, daemon=True).start()
        self.assertTrue(done.wait(3.0), '_flatten_path did not terminate on stray tokens')
        freeforms = [payload for cmd, payload in box[0].commands if cmd == 'shape.freeform']
        self.assertEqual(freeforms, [{'points': [[0.0, 0.0], [7.5, 0.0]], 'closed': True}])


class FontStackTests(unittest.TestCase):
    def test_font_stack_fills_latin_and_east_asian_typefaces(self) -> None:
        page = _page(
            '<text x="10" y="40" font-family="Arial, \'Microsoft YaHei\', sans-serif" '
            'font-size="20" fill="#000000">\u6587\u5b57</text>'
        )
        plan = convert_svg(page)
        self.assertIn(
            ('format.font', {'family': 'Arial', 'eastAsia': 'Microsoft YaHei'}),
            plan.commands,
        )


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

    def test_command_file_records_non_default_page_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / 'p01.svg'
            page.write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 800">'
                '<rect x="0" y="0" width="1280" height="800" fill="#FFFFFF"/></svg>',
                encoding='utf-8',
            )
            lines = command_file_text([page]).splitlines()
        self.assertEqual(json.loads(lines[0].split('=', 1)[1]), {'blank': True, 'size': [960.0, 600.0]})


class SourceResolutionTests(unittest.TestCase):
    def test_source_aliases_resolve_project_relative_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'demo'
            (project / 'svg_output').mkdir(parents=True)
            (project / 'svg_final').mkdir()
            out = project / 'svg_output' / 'p01.svg'
            out.write_text(_page('<rect x="0" y="0" width="10" height="10"/>'), encoding='utf-8')
            final = project / 'svg_final' / 'p01.svg'
            final.write_text(_page('<rect x="0" y="0" width="10" height="10"/>'), encoding='utf-8')
            self.assertEqual(_svg_pages(project, None), [out])
            self.assertEqual(_svg_pages(project, 'output'), [out])
            self.assertEqual(_svg_pages(project, 'svg_output'), [out])
            self.assertEqual(_svg_pages(project, 'final'), [final])
            self.assertEqual(_svg_pages(project, 'svg_final'), [final])
            self.assertEqual(_svg_pages(project, 'no_such_dir'), [])

    def test_default_source_does_not_fall_back_to_svg_final(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'demo'
            svg_final = project / 'svg_final'
            svg_final.mkdir(parents=True)
            (svg_final / 'p01.svg').write_text(_page('<rect x="0" y="0" width="10" height="10"/>'), encoding='utf-8')
            self.assertEqual(_svg_pages(project, None), [])
            self.assertEqual(len(_svg_pages(project, 'final')), 1)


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

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_cli_source_flag_and_validation_command_file(self) -> None:
        from svg_to_pptx.pptx_package.cli import main

        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'demo'
            svg_dir = project / 'svg_output'
            svg_dir.mkdir(parents=True)
            (svg_dir / 'p01.svg').write_text(
                _page('<rect x="0" y="0" width="1280" height="720" fill="#FFFFFF"/>'), encoding='utf-8')
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main([str(project), '--backend', 'deckcraft', '-s', 'svg_output'])
            self.assertEqual(rc, 0, err.getvalue())
            self.assertTrue((project / 'exports' / 'demo_DECKCRAFT.pptx').is_file(), err.getvalue())
            self.assertFalse((project / 'exports' / 'demo_DECKCRAFT.commands.txt').exists())
            self.assertTrue((project / 'validation' / 'demo_DECKCRAFT.commands.txt').is_file())


if __name__ == '__main__':
    unittest.main()
