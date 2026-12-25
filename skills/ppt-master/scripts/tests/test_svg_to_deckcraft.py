#!/usr/bin/env python3
"""Tests for the SVG -> DeckCraft command converter (primitives MVP)."""

from __future__ import annotations

import base64
import io
import json
import math
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import wave
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from svg_to_deckcraft import _svg_pages, export_deckcraft, find_deckcraft_cli  # noqa: E402
from svg_to_deckcraft.converter import (  # noqa: E402
    build_script,
    command_file_text,
    convert_svg,
    shape_ids_from_answers,
)
from svg_to_deckcraft.motion import resolve_motion, slide_motion  # noqa: E402
from svg_to_deckcraft.narration import (  # noqa: E402
    audio_duration,
    resolve_narration,
    slide_narration,
)
from svg_to_deckcraft.video import (  # noqa: E402
    DEFAULT_SLIDE_MS,
    VideoSlide,
    concat_list_text,
    export_video,
    ffmpeg_command,
    filter_graph_text,
    slide_specs,
    sort_frames,
)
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

    def test_partial_title_box_warns_once_and_keeps_the_chart_title(self) -> None:
        payload = {**BASE_CHART, 'title': {'text': 'Target', 'x': 96}}
        plan = convert_svg(_chart_svg(payload))
        options = [p for cmd, p in plan.commands if cmd == 'chart.options'][0]
        self.assertEqual(options['title'], 'Target')
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('title', plan.warnings[0])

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

    def test_command_file_collects_page_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / 'p01.svg'
            page.write_text(TREEMAP_SVG, encoding='utf-8')
            warnings: list[str] = []
            err = io.StringIO()
            with redirect_stderr(err):
                command_file_text([page], warnings)
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0].startswith('p01.svg: '))
        self.assertIn('treemap', warnings[0])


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
    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_fallback_page_writes_a_warnings_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'demo'
            svg_dir = project / 'svg_output'
            svg_dir.mkdir(parents=True)
            (svg_dir / 'p01.svg').write_text(TREEMAP_SVG, encoding='utf-8')
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(output=None, source=None))
            self.assertEqual(rc, 0, err.getvalue())
            warning_file = project / 'validation' / 'demo_DECKCRAFT.warnings.txt'
            self.assertTrue(warning_file.is_file(), err.getvalue())
            self.assertIn('treemap', warning_file.read_text(encoding='utf-8'))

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


CHART_SVG = _page(
    '<g id="c1" data-pptx-replace-with="chart" data-pptx-bounds="96 246 724 336">'
    '<metadata type="application/json">{'
    '"x":96,"y":246,"width":724,"height":336,"type":"column","grouping":"clustered",'
    '"categories":["2021","2022"],"series":[{"name":"A","values":[1,2]},'
    '{"name":"B","values":[3.5,4]}],"title":"Target","show_legend":true,'
    '"legend_position":"top","data_labels":true,'
    '"axes":{"category":{"kind":"text"},"value":{"kind":"value","major_gridlines":true}},'
    '"style":{"colors":["#9FB6CE","#004EA1"],"text_color":"#1A1A1A"}}'
    '</metadata>'
    '<g id="c1-bars"><rect x="157" y="318" width="44" height="222" fill="#9FB6CE"/></g>'
    '</g>'
)

TABLE_SVG = _page(
    '<g id="t1" data-pptx-replace-with="table" data-pptx-bounds="96 242 1112 388">'
    '<metadata type="application/json">{'
    '"schema":"ppt-master.semantic-table.v2","x":96,"y":242,"width":1112,"height":388,'
    '"header_rows":1,"columns":["H1","H2"],"rows":[["a","b"]],'
    '"style":{"font_family":"Arial","font_size":18,"band_row":false,'
    '"border_color":"#DDE3E9","border_width":1}}'
    '</metadata>'
    '<g id="t1-grid"><rect x="96" y="242" width="1112" height="60" fill="#004EA1"/></g>'
    '</g>'
)

TREEMAP_SVG = _page(
    '<g id="c2" data-pptx-replace-with="chart" data-pptx-bounds="96 250 604 320">'
    '<metadata type="application/json">{'
    '"x":96,"y":250,"width":604,"height":320,"type":"treemap",'
    '"categories":[["a","x"],["a","y"]],"values":[1,2]}'
    '</metadata>'
    '<g id="c2-tiles"><rect x="96" y="250" width="200" height="100" fill="#123456"/></g>'
    '</g>'
)


BASE_CHART = {
    'x': 96, 'y': 246, 'width': 724, 'height': 336, 'type': 'column', 'grouping': 'clustered',
    'categories': ['2021', '2022'], 'series': [{'name': 'A', 'values': [1, 2]}],
}


def _chart_svg(payload: dict) -> str:
    return _page(
        '<g id="c1" data-pptx-replace-with="chart" data-pptx-bounds="96 246 724 336">'
        f'<metadata type="application/json">{json.dumps(payload)}</metadata>'
        '<g id="c1-fallback"><rect x="96" y="246" width="724" height="336" fill="#9FB6CE"/></g></g>'
    )


def _table_svg(payload: dict) -> str:
    return _page(
        '<g id="t1" data-pptx-replace-with="table">'
        f'<metadata type="application/json">{json.dumps(payload)}</metadata>'
        '<g id="t1-fallback"><rect x="96" y="96" width="400" height="200" fill="#004EA1"/></g></g>'
    )


class NativeObjectTests(unittest.TestCase):
    def test_chart_group_becomes_insert_chart_with_points_rect(self) -> None:
        plan = convert_svg(CHART_SVG)
        charts = [payload for cmd, payload in plan.commands if cmd == 'insert.chart']
        self.assertEqual(len(charts), 1)
        self.assertEqual(charts[0], {
            'type': 'column',
            'rect': [72.0, 184.5, 543.0, 252.0],
            'categories': ['2021', '2022'],
            'series': [{'name': 'A', 'values': [1, 2]}, {'name': 'B', 'values': [3.5, 4]}],
        })
        options = [payload for cmd, payload in plan.commands if cmd == 'chart.options']
        self.assertEqual(len(options), 1)
        self.assertEqual(options[0]['title'], 'Target')
        self.assertEqual(options[0]['legend'], 't')
        self.assertTrue(options[0]['dataLabels'])
        self.assertTrue(options[0]['gridlines'])
        self.assertEqual(options[0]['textColor'], '#1A1A1A')
        self.assertEqual(plan.warnings, [])
        # The SVG fallback shapes inside the replaced group are not drawn again.
        self.assertEqual([cmd for cmd, _ in plan.commands if cmd.startswith('shape.')], [])

    def test_table_group_becomes_insert_table_and_cells(self) -> None:
        plan = convert_svg(TABLE_SVG)
        tables = [payload for cmd, payload in plan.commands if cmd == 'insert.table']
        self.assertEqual(tables, [{'rows': 2, 'cols': 2, 'rect': [72.0, 181.5, 834.0, 291.0]}])
        cells = [payload for cmd, payload in plan.commands if cmd == 'text.set']
        self.assertEqual(cells, [
            {'cell': [0, 0], 'text': 'H1'}, {'cell': [0, 1], 'text': 'H2'},
            {'cell': [1, 0], 'text': 'a'}, {'cell': [1, 1], 'text': 'b'},
        ])
        self.assertIn(('table.options', {'headerRow': True, 'bandedRows': False}), plan.commands)
        self.assertIn(('table.borders', {'which': 'all', 'color': '#DDE3E9', 'width': 0.75}), plan.commands)
        self.assertIn(('format.size', {'size': 13.5}), plan.commands)
        self.assertEqual(plan.warnings, [])
        self.assertEqual([cmd for cmd, _ in plan.commands if cmd.startswith('shape.')], [])

    def test_merged_cells_emit_table_merge(self) -> None:
        svg = _page(
            '<g id="t2" data-pptx-replace-with="table">'
            '<metadata type="application/json">{'
            '"schema":"ppt-master.semantic-table.v2","x":96,"y":96,"width":400,"height":200,'
            '"columns":[{"text":"Head","col_span":2},{}],'
            '"rows":[["a",{"text":"span","row_span":2}],["b",{}]]'
            '}</metadata></g>'
        )
        plan = convert_svg(svg)
        merges = [payload for cmd, payload in plan.commands if cmd == 'table.merge']
        self.assertIn({'from': [0, 0], 'to': [0, 1]}, merges)
        self.assertIn({'from': [1, 1], 'to': [2, 1]}, merges)

    def test_cell_formatting_is_scoped_by_a_cell_selection(self) -> None:
        plan = convert_svg(_table_svg({
            'schema': 'ppt-master.semantic-table.v2', 'x': 96, 'y': 242, 'width': 1112, 'height': 388,
            'header_rows': 1,
            'columns': ['H1', {'text': 'H2', 'bold': True, 'color': '#FF0000', 'font_size': 24}],
            'rows': [['a', 'b']],
            'style': {'font_family': 'Arial', 'font_size': 18},
        }))
        selected = None
        for name, payload in plan.commands:
            if name in ('insert.table', 'text.set', 'table.selectCells'):
                selected = (name, payload)
            elif name.startswith('format.'):
                # DeckCraft formats the current selection or, without one, every cell written.
                self.assertIsNotNone(selected)
                self.assertEqual(
                    selected[0], 'table.selectCells',
                    f'{name} {payload} would leak to the whole table',
                )
        self.assertIn(('table.selectCells', {'from': [0, 1], 'to': [0, 1]}), plan.commands)
        self.assertIn(('format.color', {'color': '#FF0000'}), plan.commands)
        self.assertIn(('format.bold', {'on': True}), plan.commands)

    def test_table_merge_out_of_grid_keeps_fallback_and_warns(self) -> None:
        plan = convert_svg(_table_svg({
            'schema': 'ppt-master.semantic-table.v2', 'x': 96, 'y': 96, 'width': 400, 'height': 200,
            'columns': [{'text': 'Head', 'col_span': 3}], 'rows': [['a', 'b']],
        }))
        self.assertEqual([cmd for cmd, _ in plan.commands if cmd == 'insert.table'], [])
        self.assertIn('shape.insert', [cmd for cmd, _ in plan.commands])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('merge', plan.warnings[0])
        self.assertIn('fallback', plan.warnings[0])

    def test_table_merge_overlap_keeps_fallback_and_warns(self) -> None:
        plan = convert_svg(_table_svg({
            'schema': 'ppt-master.semantic-table.v2', 'x': 96, 'y': 96, 'width': 400, 'height': 200,
            'columns': ['H1', 'H2'],
            'rows': [
                [{'text': 'a', 'col_span': 2, 'row_span': 2}, {'text': 'b', 'row_span': 2}],
                ['c', 'd'],
            ],
        }))
        self.assertEqual([cmd for cmd, _ in plan.commands if cmd == 'insert.table'], [])
        self.assertIn('shape.insert', [cmd for cmd, _ in plan.commands])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('overlaps', plan.warnings[0])

    def test_negative_header_rows_keeps_fallback_and_warns(self) -> None:
        plan = convert_svg(_table_svg({
            'schema': 'ppt-master.semantic-table.v2', 'x': 96, 'y': 96, 'width': 400, 'height': 200,
            'header_rows': -1,
            'columns': ['H1', 'H2'], 'rows': [['a', 'b']],
        }))
        self.assertEqual([cmd for cmd, _ in plan.commands if cmd == 'insert.table'], [])
        self.assertEqual([cmd for cmd, _ in plan.commands if cmd.startswith('table.')], [])
        self.assertIn('shape.insert', [cmd for cmd, _ in plan.commands])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('header_rows', plan.warnings[0])

    def test_header_rows_beyond_the_grid_keeps_fallback_and_warns(self) -> None:
        plan = convert_svg(_table_svg({
            'schema': 'ppt-master.semantic-table.v2', 'x': 96, 'y': 96, 'width': 400, 'height': 200,
            'header_rows': 5,
            'columns': ['H1', 'H2'], 'rows': [['a', 'b']],
        }))
        self.assertEqual([cmd for cmd, _ in plan.commands if cmd == 'insert.table'], [])
        self.assertIn('shape.insert', [cmd for cmd, _ in plan.commands])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('header_rows', plan.warnings[0])

    def test_conflicting_metadata_kind_keeps_fallback_and_warns(self) -> None:
        plan = convert_svg(_page(
            '<g id="t1" data-pptx-replace-with="table">'
            '<metadata type="application/json" data-pptx-kind="chart">'
            '{"schema":"ppt-master.semantic-table.v2","x":96,"y":96,"width":400,"height":200,'
            '"columns":["H1"],"rows":[["a"]]}</metadata>'
            '<g id="t1-fallback"><rect x="96" y="96" width="400" height="200" fill="#004EA1"/></g></g>'
        ))
        self.assertEqual([cmd for cmd, _ in plan.commands if cmd == 'insert.table'], [])
        self.assertIn('shape.insert', [cmd for cmd, _ in plan.commands])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('fallback', plan.warnings[0])

    def test_bounds_come_from_marker_attributes_when_payload_omits_them(self) -> None:
        payload = {key: value for key, value in BASE_CHART.items()
                   if key not in ('x', 'y', 'width', 'height')}
        plan = convert_svg(_page(
            '<g id="c1" data-pptx-replace-with="chart" data-pptx-x="96" data-pptx-y="246" '
            'data-pptx-width="724" data-pptx-height="336">'
            f'<metadata type="application/json">{json.dumps(payload)}</metadata>'
            '<rect x="96" y="246" width="724" height="336" fill="#9FB6CE"/></g>'
        ))
        chart = [payload for cmd, payload in plan.commands if cmd == 'insert.chart'][0]
        self.assertEqual(chart['rect'], [72.0, 184.5, 543.0, 252.0])

    def test_bounds_are_inferred_from_the_fallback_geometry(self) -> None:
        payload = {key: value for key, value in BASE_CHART.items()
                   if key not in ('x', 'y', 'width', 'height')}
        plan = convert_svg(_page(
            '<g id="c1" data-pptx-replace-with="chart">'
            f'<metadata type="application/json">{json.dumps(payload)}</metadata>'
            '<rect x="96" y="246" width="724" height="336" fill="#9FB6CE"/></g>'
        ))
        chart = [payload for cmd, payload in plan.commands if cmd == 'insert.chart'][0]
        self.assertEqual(chart['rect'], [72.0, 184.5, 543.0, 252.0])

    def test_string_series_values_are_coerced_to_numbers(self) -> None:
        payload = {**BASE_CHART, 'series': [{'name': 'A', 'values': ['1', '2.5', 3]}]}
        plan = convert_svg(_chart_svg(payload))
        chart = [payload for cmd, payload in plan.commands if cmd == 'insert.chart'][0]
        self.assertEqual(chart['series'], [{'name': 'A', 'values': [1, 2.5, 3]}])
        self.assertEqual(plan.warnings, [])

    def test_non_numeric_series_value_keeps_fallback_and_warns(self) -> None:
        payload = {**BASE_CHART, 'series': [{'name': 'A', 'values': [1, 'n/a']}]}
        plan = convert_svg(_chart_svg(payload))
        self.assertEqual([cmd for cmd, _ in plan.commands if cmd == 'insert.chart'], [])
        self.assertIn('shape.insert', [cmd for cmd, _ in plan.commands])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('numeric', plan.warnings[0])

    def test_garbage_series_keeps_fallback_and_warns(self) -> None:
        payload = {**BASE_CHART, 'series': ['A', 1]}
        plan = convert_svg(_chart_svg(payload))
        self.assertEqual([cmd for cmd, _ in plan.commands if cmd == 'insert.chart'], [])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('series', plan.warnings[0])
        self.assertIn('fallback', plan.warnings[0])

    def test_chart_type_and_grouping_aliases_normalize_like_upstream(self) -> None:
        cases = [
            ({'type': 'column', 'stacked': True}, 'stackedColumn'),
            ({'type': 'columnStacked'}, 'stackedColumn'),
            ({'type': 'Column', 'grouping': 'STACKED'}, 'stackedColumn'),
            ({'chart_type': 'bar', 'chart_grouping': 'stacked'}, 'stackedBar'),
            ({'type': 'donut'}, 'doughnut'),
            ({'type': 'line', 'grouping': 'stacked'}, None),
        ]
        for extra, expected in cases:
            with self.subTest(extra=extra):
                payload = {key: value for key, value in BASE_CHART.items()
                           if key not in ('type', 'grouping')}
                payload.update(extra)
                plan = convert_svg(_chart_svg(payload))
                charts = [payload for cmd, payload in plan.commands if cmd == 'insert.chart']
                if expected is None:
                    self.assertEqual(charts, [])
                    self.assertTrue(any('fallback' in warning for warning in plan.warnings))
                else:
                    self.assertEqual(charts[0]['type'], expected)

    def test_bounded_title_becomes_a_companion_textbox(self) -> None:
        payload = {
            **BASE_CHART, 'style': {'font_family': 'Arial', 'font_size': 18},
            'title': {'text': 'Target', 'x': 96, 'y': 200, 'width': 300, 'height': 30},
        }
        plan = convert_svg(_chart_svg(payload))
        options = [payload for cmd, payload in plan.commands if cmd == 'chart.options'][0]
        self.assertIsNone(options['title'])
        box = [p for cmd, p in plan.commands if cmd == 'insert.textBox' and p['text'] == 'Target'][0]
        width = measure_text('Target', size=13.5, family='Arial', weight='bold', include_headroom=False)
        self.assertAlmostEqual(box['rect'][0], round(72.0 + (225.0 - width) / 2, 2), places=1)
        self.assertEqual(box['rect'][1], 150.0)
        self.assertIn(('format.bold', {'on': True}), plan.commands)
        self.assertIn(('format.align', {'align': 'center'}), plan.commands)

    def test_companion_texts_become_textboxes(self) -> None:
        payload = {
            **BASE_CHART, 'caption': 'Figure 1', 'source': {'text': 'Source: model'},
            'notes': [
                {'text': 'explicit', 'x': 162, 'y': 292, 'width': 90, 'height': 24, 'align': 'l'},
                {'text': 'unboxed note'},
            ],
        }
        plan = convert_svg(_chart_svg(payload))
        boxes = {payload['text']: payload['rect'] for cmd, payload in plan.commands
                 if cmd == 'insert.textBox'}
        self.assertEqual(boxes['Figure 1'], [72.0, 439.5, 543.0, 12.0])
        self.assertEqual(boxes['Source: model'], [72.0, 453.0, 543.0, 12.0])
        self.assertEqual(boxes['explicit'], [121.5, 219.0, 67.5, 18.0])
        self.assertEqual(boxes['unboxed note'], [72.0, 480.0, 543.0, 12.0])

    def test_centred_note_is_centred_in_its_box(self) -> None:
        payload = {
            **BASE_CHART, 'style': {'font_family': 'Arial'},
            'notes': [{'text': '91.79%', 'x': 162, 'y': 292, 'width': 90, 'height': 24,
                       'font_size': 18, 'bold': True, 'align': 'ctr', 'color': '#4A5568'}],
        }
        plan = convert_svg(_chart_svg(payload))
        box = [payload for cmd, payload in plan.commands if cmd == 'insert.textBox'][0]
        width = measure_text('91.79%', size=13.5, family='Arial', weight='bold', include_headroom=False)
        self.assertAlmostEqual(box['rect'][0], round(162 * 0.75 + (90 * 0.75 - width) / 2, 2), places=1)
        self.assertIn(('format.align', {'align': 'center'}), plan.commands)

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_exported_pptx_keeps_per_cell_table_styles(self) -> None:
        svg = _table_svg({
            'schema': 'ppt-master.semantic-table.v2', 'x': 96, 'y': 242, 'width': 1112, 'height': 388,
            'header_rows': 1, 'columns': ['H1', {'text': 'H2', 'bold': True, 'color': '#FF0000'}],
            'rows': [['a', 'b']],
            'style': {'font_family': 'Arial', 'font_size': 18},
        })
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'styled'
            svg_dir = project / 'svg_output'
            svg_dir.mkdir(parents=True)
            (svg_dir / 'p01.svg').write_text(svg, encoding='utf-8')
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(output=None, source=None))
            self.assertEqual(rc, 0, err.getvalue())
            with zipfile.ZipFile(project / 'exports' / 'styled_DECKCRAFT.pptx') as archive:
                slide = archive.read('ppt/slides/slide1.xml').decode('utf-8')
        cells = re.findall(r'<a:tc>(.*?)</a:tc>', slide, re.S)
        self.assertEqual(len(cells), 4)
        self.assertNotIn('b="1"', cells[0])
        self.assertNotIn('FF0000', cells[0])
        self.assertIn('b="1"', cells[1])
        self.assertIn('FF0000', cells[1])
        self.assertNotIn('b="1"', cells[2])
        self.assertNotIn('b="1"', cells[3])

    def test_unsupported_chart_type_keeps_fallback_shapes_and_warns(self) -> None:
        plan = convert_svg(TREEMAP_SVG)
        self.assertEqual([cmd for cmd, _ in plan.commands if cmd == 'insert.chart'], [])
        self.assertIn(('shape.insert', {'preset': 'rect', 'rect': [72.0, 187.5, 150.0, 75.0]}), plan.commands)
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('treemap', plan.warnings[0])
        self.assertIn('fallback', plan.warnings[0])

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_fixture_chart_page_exports_native_chart_xml(self) -> None:
        fixture = SCRIPTS_DIR / 'tests' / 'fixtures' / 'native_projection' / '06_1145_completion.svg'
        svg_text = fixture.read_text(encoding='utf-8')
        metadata = json.loads(svg_text.split('<metadata type="application/json">', 1)[1].split('</metadata>', 1)[0])
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'native'
            svg_dir = project / 'svg_output'
            svg_dir.mkdir(parents=True)
            (svg_dir / '01_chart.svg').write_text(svg_text, encoding='utf-8')
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(output=None, source=None))
            self.assertEqual(rc, 0, err.getvalue())
            pptx = project / 'exports' / 'native_DECKCRAFT.pptx'
            with zipfile.ZipFile(pptx) as archive:
                slide = archive.read('ppt/slides/slide1.xml').decode('utf-8')
                chart = archive.read('ppt/charts/chart1.xml').decode('utf-8')
        self.assertIn('<p:graphicFrame>', slide)
        self.assertIn('c:chart', slide)
        self.assertIn('<c:barChart>', chart)
        for series in metadata['series']:
            for value in series['values']:
                self.assertIn(f'<c:v>{value}</c:v>', chart)
        for category in metadata['categories']:
            self.assertIn(f'<c:v>{category}</c:v>', chart)
        # A centred companion note must stay centred on its authored box after export.
        sp = next(sp for sp in re.findall(r'<p:sp>.*?</p:sp>', slide, re.S) if '91.79%' in sp)
        off = re.search(r'<a:off x="(-?\d+)" y="(-?\d+)"/>', sp)
        width = measure_text('91.79%', size=13.5, family='Arial', weight='bold', include_headroom=False)
        self.assertAlmostEqual(int(off.group(1)) / 12700, 162 * 0.75 + (90 * 0.75 - width) / 2, delta=1.0)


FORMULA_LATEX = r'\frac{-b \pm \sqrt{b^2-4ac}}{2a}'
FORMULA_PREVIEW = '(-b ± √(b²−4ac)) / 2a'
FORMULA_TEXT = (
    f'<text x="640" y="345" text-anchor="middle" font-size="42" fill="#173B57">{FORMULA_PREVIEW}</text>'
)
INLINE_FORMULA_TEXT = (
    '<text x="100" y="600" font-size="28" fill="#173B57">The ratio '
    '<tspan data-pptx-inline-formula="\\frac{a_i}{b_i}">aᵢ/bᵢ</tspan> remains stable.</text>'
)


def _block_formula(preview: str = FORMULA_TEXT, payload: dict | str | None = None) -> str:
    """Authoring block-formula marker from native-formula.md §2.2 with the given preview body."""
    if payload is None:
        payload = {
            'latex': FORMULA_LATEX, 'display': 'block', 'font_size': 42,
            'color': '#173B57', 'align': 'center',
        }
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    return (
        '<g id="quadratic-formula" data-pptx-replace-with="formula" '
        'data-pptx-x="190" data-pptx-y="245" data-pptx-width="900" data-pptx-height="180" '
        'data-pptx-bounds="190 245 900 180">'
        '<metadata type="application/json"><![CDATA[' + raw + ']]></metadata>'
        + preview + '</g>'
    )


class FormulaFallbackTests(unittest.TestCase):
    """DeckCraft 0.20.0 has no equation/OMML command, so the authored SVG preview ships."""

    def _texts(self, plan) -> list[str]:
        return [payload['text'] for command, payload in plan.commands if command == 'insert.textBox']

    def test_block_formula_preview_text_is_kept_and_the_gap_is_warned(self) -> None:
        plan = convert_svg(_page(_block_formula()))
        self.assertEqual(self._texts(plan), [FORMULA_PREVIEW])
        self.assertIn(('format.align', {'align': 'center'}), plan.commands)
        self.assertIn(('format.color', {'color': '#173B57'}), plan.commands)
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('formula quadratic-formula', plan.warnings[0])
        self.assertIn('OMML', plan.warnings[0])

    def test_vector_preview_shapes_are_drawn_unchanged(self) -> None:
        preview = (
            '<text x="520" y="300" text-anchor="middle" font-size="36" fill="#173B57">'
            '−b ± √(b²−4ac)</text>'
            '<line x1="420" y1="318" x2="820" y2="318" stroke="#173B57" stroke-width="3"/>'
            '<text x="620" y="360" text-anchor="middle" font-size="36" fill="#173B57">2a</text>'
        )
        plan = convert_svg(_page(_block_formula(preview)))
        self.assertEqual(self._texts(plan), ['−b ± √(b²−4ac)', '2a'])
        self.assertTrue(any(command == 'shape.freeform' for command, _ in plan.commands))
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('formula quadratic-formula', plan.warnings[0])

    def test_formula_preview_text_inside_defs_is_not_reported_as_lost(self) -> None:
        preview = '<defs><text>hidden template</text></defs><text>a = 1</text>'
        plan = convert_svg(_page(_block_formula(preview)))
        self.assertEqual(self._texts(plan), ['a = 1'])
        self.assertEqual(len(plan.warnings), 1)
        self.assertNotIn('was not converted', plan.warnings[0])

    def test_formula_marker_without_bounds_says_it_cannot_draw_the_derived_preview(self) -> None:
        svg = _block_formula('', {'latex': r'\frac{a}{b}', 'display': 'block'})
        svg = svg.replace('data-pptx-x="190" ', '').replace('data-pptx-y="245" ', '')
        svg = svg.replace('data-pptx-width="900" ', '').replace('data-pptx-height="180" ', '')
        svg = svg.replace('data-pptx-bounds="190 245 900 180"', '')
        plan = convert_svg(_page(svg))
        self.assertEqual(self._texts(plan), [])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('no bounds', plan.warnings[0])

    def test_formula_marker_without_preview_draws_the_readable_latex_preview(self) -> None:
        payload = {'latex': r'\frac{a}{b}', 'display': 'block', 'font_size': 36,
                   'color': '#173B57', 'align': 'center'}
        plan = convert_svg(_page(_block_formula('', payload)))
        self.assertEqual(self._texts(plan), ['(a)/(b)'])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('derived', plan.warnings[0])

    def test_formula_with_missing_latex_warns_and_keeps_the_preview(self) -> None:
        plan = convert_svg(_page(_block_formula(payload={'display': 'block'})))
        self.assertEqual(self._texts(plan), [FORMULA_PREVIEW])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('formula quadratic-formula', plan.warnings[0])
        self.assertIn('latex', plan.warnings[0])

    def test_formula_with_invalid_metadata_json_warns_and_keeps_the_preview(self) -> None:
        plan = convert_svg(_page(_block_formula(payload='{not json')))
        self.assertEqual(self._texts(plan), [FORMULA_PREVIEW])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('not valid JSON', plan.warnings[0])

    def test_inline_formula_preview_text_is_kept_and_warned(self) -> None:
        plan = convert_svg(_page(INLINE_FORMULA_TEXT))
        self.assertEqual(self._texts(plan), ['The ratio aᵢ/bᵢ remains stable.'])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn('inline formula', plan.warnings[0])
        self.assertIn('OMML', plan.warnings[0])

    def test_inline_formula_with_empty_preview_draws_the_readable_latex_preview(self) -> None:
        svg = _page(
            '<text x="100" y="600" font-size="28" fill="#173B57">a '
            '<tspan data-pptx-inline-formula="x_i^2"></tspan> b</text>'
        )
        plan = convert_svg(svg)
        self.assertEqual(self._texts(plan), ['a x_(i)^(2) b'])
        self.assertTrue(any('requires non-empty visible SVG preview text' in w for w in plan.warnings))
        self.assertTrue(any('derived' in w for w in plan.warnings))

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_exported_pptx_keeps_the_formulas_as_preview_shapes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'formula'
            svg_dir = project / 'svg_output'
            svg_dir.mkdir(parents=True)
            (svg_dir / 'p01.svg').write_text(_page(
                '<rect x="0" y="0" width="1280" height="720" fill="#FFFFFF"/>'
                + _block_formula() + INLINE_FORMULA_TEXT
            ), encoding='utf-8')
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(output=None, source=None))
            self.assertEqual(rc, 0, err.getvalue())
            pptx = project / 'exports' / 'formula_DECKCRAFT.pptx'
            with zipfile.ZipFile(pptx) as archive:
                slide = archive.read('ppt/slides/slide1.xml').decode('utf-8')
            warnings = (project / 'validation' / 'formula_DECKCRAFT.warnings.txt').read_text(
                encoding='utf-8')
        self.assertIn(FORMULA_PREVIEW, slide)
        self.assertIn('The ratio aᵢ/bᵢ remains stable.', slide)
        self.assertNotIn('oMath', slide)
        self.assertIn('formula quadratic-formula', warnings)
        self.assertIn('inline formula', warnings)


MOTION_SVG = _page(
    '<g id="title"><text x="60" y="90" font-size="44" fill="#111111">Title</text></g>'
    '<g id="chart"><rect x="100" y="200" width="400" height="200" fill="#336699"/></g>'
)


def _motion_page(tmp: str, svg: str = MOTION_SVG, config: dict | str | None = None,
                 name: str = 'p01.svg') -> tuple[Path, Path]:
    project = Path(tmp) / 'demo'
    (project / 'svg_output').mkdir(parents=True, exist_ok=True)
    page = project / 'svg_output' / name
    page.write_text(svg, encoding='utf-8')
    if config is not None:
        text = config if isinstance(config, str) else json.dumps(config)
        (project / 'animations.json').write_text(text, encoding='utf-8')
    return project, page


def _slide_motion(tmp: str, options, config=None, svg=MOTION_SVG, name='p01.svg'):
    project, page = _motion_page(tmp, svg, config, name)
    settings = resolve_motion(project, options)
    plan = convert_svg(page.read_text(encoding='utf-8'), page.parent)
    slide, _ = slide_motion(settings, page.stem, plan)
    return slide, settings


class TransitionMappingTests(unittest.TestCase):
    def _slide(self, options, config=None):
        with tempfile.TemporaryDirectory() as tmp:
            return _slide_motion(tmp, options, config)

    def test_cli_transition_becomes_transition_set_with_duration(self) -> None:
        slide, settings = self._slide(SimpleNamespace(transition='push', transition_duration=1.5))
        self.assertEqual(
            slide.commands,
            [('transition.set', {'kind': 'push', 'duration': 1500, 'option': 'r'})],
        )
        self.assertEqual(settings.warnings, [])

    def test_default_transition_is_fade_400_ms(self) -> None:
        slide, _ = self._slide(SimpleNamespace())
        self.assertEqual(slide.commands, [('transition.set', {'kind': 'fade', 'duration': 400})])

    def test_legacy_transition_alias_warns_and_uses_the_canonical_kind(self) -> None:
        slide, settings = self._slide(SimpleNamespace(transition='wedge'))
        self.assertEqual(slide.commands, [('transition.set', {'kind': 'clock', 'duration': 400})])
        self.assertTrue(any('wedge' in warning for warning in settings.warnings))

    def test_unknown_transition_warns_and_falls_back_to_fade(self) -> None:
        slide, settings = self._slide(SimpleNamespace(transition='bogus'))
        self.assertEqual(slide.commands, [('transition.set', {'kind': 'fade', 'duration': 400})])
        self.assertTrue(any('bogus' in warning for warning in settings.warnings))

    def test_sidecar_defaults_carry_effect_duration_and_auto_advance(self) -> None:
        config = {
            'version': 1,
            'defaults': {'transition': {'effect': 'wipe', 'duration': 2, 'auto_advance': 5}},
        }
        slide, _ = self._slide(SimpleNamespace(), config)
        self.assertEqual(slide.commands, [
            ('transition.set', {'kind': 'wipe', 'duration': 2000}),
            ('transition.timing', {'after': 5000}),
        ])

    def test_slide_transition_overrides_the_sidecar_defaults(self) -> None:
        config = {
            'version': 1,
            'defaults': {'transition': {'effect': 'wipe', 'duration': 2}},
            'slides': {'p01': {'transition': {'effect': 'cover', 'duration': 1.2, 'auto_advance': 0}}},
        }
        slide, settings = self._slide(SimpleNamespace(), config)
        self.assertEqual(slide.commands, [
            ('transition.set', {'kind': 'cover', 'duration': 1200, 'option': 'r'}),
            ('transition.timing', {'after': 0}),
        ])
        self.assertEqual(settings.warnings, [])

    def test_cli_transition_beats_the_slide_effect_but_keeps_its_duration(self) -> None:
        config = {'version': 1, 'slides': {'p01': {'transition': {'effect': 'cover', 'duration': 1.2}}}}
        slide, _ = self._slide(SimpleNamespace(transition='push'), config)
        self.assertEqual(
            slide.commands,
            [('transition.set', {'kind': 'push', 'duration': 1200, 'option': 'r'})],
        )

    def test_none_transition_keeps_only_the_auto_advance_timing(self) -> None:
        slide, _ = self._slide(SimpleNamespace(transition='none', auto_advance=3))
        self.assertEqual(slide.commands, [('transition.timing', {'after': 3000})])

    def test_no_animations_keeps_the_sidecar_auto_advance(self) -> None:
        config = {
            'version': 1,
            'defaults': {'transition': {'effect': 'wipe', 'duration': 2, 'auto_advance': 5}},
            'slides': {'p01': {'transition': {'auto_advance': 3}, 'groups': {
                'title': {'effect': 'entrance_fade'},
            }}},
        }
        slide, settings = self._slide(SimpleNamespace(no_animations=True), config)
        self.assertEqual(slide.commands, [('transition.timing', {'after': 3000})])
        self.assertEqual(slide.animations, [])
        self.assertEqual(settings.warnings, [])

    def test_no_animations_rejects_motion_overrides(self) -> None:
        for options in (
            {'no_animations': True, 'transition': 'push'},
            {'no_animations': True, 'transition_duration': 1.0},
            {'no_animations': True, 'animation': 'auto'},
            {'no_animations': True, 'animation_duration': 1.0},
            {'no_animations': True, 'animation_trigger': 'on-click'},
            {'no_animations': True, 'animation_stagger': 0.5},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self._slide(SimpleNamespace(**options))

    def test_kiosk_emits_the_show_setup_command(self) -> None:
        slide, settings = self._slide(SimpleNamespace(kiosk=True, auto_advance=2))
        self.assertEqual(slide.commands, [
            ('transition.set', {'kind': 'fade', 'duration': 400}),
            ('transition.timing', {'after': 2000}),
        ])
        self.assertEqual(settings.deck_commands, [('show.setup', {'type': 'kiosk', 'loop': True})])
        self.assertEqual(settings.warnings, [])

    def test_command_script_places_the_show_setup_after_file_new(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, page = _motion_page(tmp)
            settings = resolve_motion(project, SimpleNamespace(kiosk=True))
            script = build_script([page], motion=settings)
        self.assertTrue(script.lines[0].startswith('file.new='))
        self.assertEqual(script.lines[1], 'show.setup={"type":"kiosk","loop":true}')
        self.assertTrue(script.lines[2].startswith('slide.new='))

    def test_transition_effect_options_warn_and_keep_the_kind(self) -> None:
        config = {
            'version': 1,
            'slides': {'p01': {'transition': {'effect': 'push', 'effect_options': {'direction': 'left'}}}},
        }
        slide, settings = self._slide(SimpleNamespace(), config)
        self.assertEqual(
            slide.commands,
            [('transition.set', {'kind': 'push', 'duration': 400, 'option': 'r'})],
        )
        self.assertTrue(any('effect_options' in warning for warning in slide.warnings + settings.warnings))

    def test_transition_default_options_reproduce_the_upstream_preset(self) -> None:
        cases = (
            ('page_curl', 'pageCurlDouble', 'singleR'),
            ('push', 'push', 'r'),
            ('split', 'split', 'horzOut'),
            ('reveal', 'reveal', 'smoothlyRight'),
            ('shred', 'shred', 'stripsOut'),
            ('fall_over', 'fallOver', 'r'),
            ('wind', 'wind', 'r'),
            ('pan', 'pan', 'r'),
            ('ferris_wheel', 'ferris', 'r'),
            ('orbit', 'orbit', 'r'),
            ('window', 'window', 'horz'),
        )
        for upstream, kind, option in cases:
            with self.subTest(transition=upstream):
                slide, settings = self._slide(SimpleNamespace(transition=upstream))
                self.assertEqual(
                    slide.commands,
                    [('transition.set', {'kind': kind, 'duration': 400, 'option': option})],
                )
                self.assertEqual(settings.warnings, [])

    def test_transition_without_an_upstream_option_difference_keeps_the_default(self) -> None:
        for upstream, kind in (('fade', 'fade'), ('wipe', 'wipe'), ('blinds', 'blinds'), ('clock', 'clock')):
            with self.subTest(transition=upstream):
                slide, _ = self._slide(SimpleNamespace(transition=upstream))
                self.assertEqual(slide.commands, [('transition.set', {'kind': kind, 'duration': 400})])


class AnimationMappingTests(unittest.TestCase):
    def _slide(self, options, config=None, svg=MOTION_SVG):
        with tempfile.TemporaryDirectory() as tmp:
            return _slide_motion(tmp, options, config, svg)

    def test_auto_mode_maps_title_and_chart_with_delay_order(self) -> None:
        slide, settings = self._slide(SimpleNamespace(animation='auto'))
        self.assertEqual([row.payload for row in slide.animations], [
            {'effect': 'fade', 'class': 'entrance', 'start': 'afterPrevious', 'duration': 400, 'delay': 0},
            {'effect': 'wipe', 'class': 'entrance', 'option': 't',
             'start': 'afterPrevious', 'duration': 400, 'delay': 200},
        ])
        self.assertEqual([row.refs for row in slide.animations], [(0,), (1,)])
        self.assertEqual(settings.warnings + slide.warnings, [])

    def test_with_previous_trigger_starts_every_group_together(self) -> None:
        slide, _ = self._slide(SimpleNamespace(animation='auto', animation_trigger='with-previous'))
        self.assertEqual(
            [(row.payload['start'], row.payload['delay']) for row in slide.animations],
            [('withPrevious', 0), ('withPrevious', 0)],
        )

    def test_explicit_animation_applies_to_every_group(self) -> None:
        slide, _ = self._slide(SimpleNamespace(animation='entrance_fly'))
        self.assertEqual([row.payload['effect'] for row in slide.animations], ['fly', 'fly'])

    def test_auto_mode_skips_chrome_groups(self) -> None:
        svg = _page(
            '<g id="background"><rect x="0" y="0" width="1280" height="720" fill="#FFFFFF"/></g>'
            '<g id="title"><text x="60" y="90" font-size="44" fill="#111111">Title</text></g>'
        )
        slide, _ = self._slide(SimpleNamespace(animation='auto'), svg=svg)
        self.assertEqual([row.payload['effect'] for row in slide.animations], ['fade'])

    def test_sidecar_group_effects_override_order_and_timing(self) -> None:
        config = {
            'version': 1,
            'slides': {'p01': {
                'animation': {'effect': 'none'},
                'groups': {
                    'chart': {'effect': 'entrance_zoom', 'order': 1, 'duration': 0.8,
                              'delay': 0.5, 'trigger': 'on-click'},
                    'title': {'effect': 'entrance_fade', 'order': 2},
                },
            }},
        }
        slide, _ = self._slide(SimpleNamespace(), config)
        self.assertEqual([row.payload for row in slide.animations], [
            {'effect': 'zoom', 'class': 'entrance', 'start': 'onClick', 'duration': 800, 'delay': 500},
            {'effect': 'fade', 'class': 'entrance', 'start': 'afterPrevious', 'duration': 400, 'delay': 200},
        ])

    def test_sidecar_group_effects_work_without_a_deck_animation(self) -> None:
        config = {
            'version': 1,
            'slides': {'p01': {'groups': {'title': {'effect': 'entrance_fade'}}}},
        }
        slide, _ = self._slide(SimpleNamespace(), config)
        self.assertEqual([row.payload['effect'] for row in slide.animations], ['fade'])

    def test_sidecar_effects_envelope_marks_the_group_explicit_without_a_deck_animation(self) -> None:
        config = {
            'version': 1,
            'slides': {'p01': {'groups': {
                'title': {'effects': [{'effect': 'entrance_fade', 'order': 1}]},
                'chart': {'effects': [
                    {'effect': 'entrance_zoom', 'order': 2, 'duration': 0.8},
                    {'effect': 'exit_fade', 'order': 3},
                ]},
            }}},
        }
        slide, settings = self._slide(SimpleNamespace(), config)
        self.assertEqual(
            [(row.payload['effect'], row.payload['duration'], row.refs) for row in slide.animations],
            [('fade', 400, (0,)), ('zoom', 800, (1,)), ('fadeOut', 400, (1,))],
        )
        self.assertEqual(settings.warnings + slide.warnings, [])

    def test_animation_default_option_matches_the_upstream_preset(self) -> None:
        for effect, option in (
            ('entrance_split', 'vertIn'),
            ('entrance_strips', 'ld'),
            ('entrance_wipe', 't'),
        ):
            with self.subTest(effect=effect):
                slide, settings = self._slide(SimpleNamespace(animation=effect))
                self.assertEqual(
                    [(row.payload['effect'], row.payload['option']) for row in slide.animations],
                    [(slide.animations[0].payload['effect'], option)] * 2,
                )
                self.assertEqual(settings.warnings + slide.warnings, [])

    def test_fly_direction_alias_maps_to_the_deckcraft_option(self) -> None:
        slide, settings = self._slide(SimpleNamespace(animation='fly_left'))
        self.assertEqual(
            [(row.payload['effect'], row.payload['option']) for row in slide.animations],
            [('fly', 'l'), ('fly', 'l')],
        )
        self.assertEqual(settings.warnings + slide.warnings, [])

    def test_peek_direction_maps_to_the_deckcraft_option(self) -> None:
        config = {
            'version': 1,
            'slides': {'p01': {'groups': {
                'title': {'effect': 'entrance_peek', 'effect_options': {'direction': 'up'}},
                'chart': {'effect': 'exit_peek', 'effect_options': {'direction': 'right'}},
            }}},
        }
        slide, _ = self._slide(SimpleNamespace(), config)
        self.assertEqual(
            [(row.payload['effect'], row.payload.get('option')) for row in slide.animations],
            [('peek', 't'), ('peekOut', 'r')],
        )
        self.assertEqual(slide.warnings, [])

    def test_group_direction_option_maps_and_unmapped_options_warn(self) -> None:
        config = {
            'version': 1,
            'slides': {'p01': {'groups': {
                'title': {'effect': 'entrance_fly', 'effect_options': {'direction': 'right'}},
                'chart': {'effect': 'emphasis_grow_shrink', 'effect_options': {'size': 150}},
            }}},
        }
        slide, _ = self._slide(SimpleNamespace(), config)
        self.assertEqual(
            [(row.payload['effect'], row.payload.get('option')) for row in slide.animations],
            [('fly', 'r'), ('growShrink', None)],
        )
        self.assertTrue(any(
            'effect_options' in warning and 'size' in warning for warning in slide.warnings
        ))

    def test_duplicate_top_level_group_id_warns(self) -> None:
        svg = _page(
            '<g id="title"><text x="60" y="90" font-size="44" fill="#111111">A</text></g>'
            '<g id="title"><rect x="100" y="200" width="200" height="80" fill="#336699"/></g>'
        )
        slide, _ = self._slide(SimpleNamespace(animation='auto'), svg=svg)
        self.assertTrue(any(
            'title' in warning and 'more than one' in warning for warning in slide.warnings
        ))

    def test_unmapped_effect_warns_and_keeps_the_other_rows(self) -> None:
        config = {
            'version': 1,
            'slides': {'p01': {'groups': {
                'chart': {'effect': 'entrance_plus'},
                'title': {'effect': 'entrance_fade'},
            }}},
        }
        slide, _ = self._slide(SimpleNamespace(), config)
        self.assertEqual([row.payload['effect'] for row in slide.animations], ['fade'])
        self.assertTrue(any('entrance_plus' in warning for warning in slide.warnings))

    def test_unknown_animation_request_warns_and_disables_object_animations(self) -> None:
        slide, settings = self._slide(SimpleNamespace(animation='bogus'))
        self.assertEqual(slide.animations, [])
        self.assertTrue(any('bogus' in warning for warning in settings.warnings))

    def test_invalid_sidecar_json_warns_and_is_ignored(self) -> None:
        slide, settings = self._slide(SimpleNamespace(), config='{not json')
        self.assertEqual(slide.commands, [('transition.set', {'kind': 'fade', 'duration': 400})])
        self.assertTrue(any('animations.json' in warning for warning in settings.warnings))

    def test_empty_sidecar_config_keeps_the_defaults(self) -> None:
        slide, settings = self._slide(SimpleNamespace(animation='auto'), config={})
        self.assertEqual(slide.commands, [('transition.set', {'kind': 'fade', 'duration': 400})])
        self.assertTrue(slide.animations)
        self.assertEqual(settings.warnings, [])

    def test_sidecar_group_missing_from_the_slide_warns(self) -> None:
        config = {
            'version': 1,
            'slides': {'p01': {'groups': {'ghost': {'effect': 'entrance_fade'}}}},
        }
        slide, _ = self._slide(SimpleNamespace(), config)
        self.assertEqual(slide.animations, [])
        self.assertTrue(any('ghost' in warning for warning in slide.warnings))

    def test_command_script_renders_animation_add_with_resolved_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, page = _motion_page(tmp)
            settings = resolve_motion(project, SimpleNamespace(animation='auto'))
            script = build_script([page], motion=settings)
            self.assertEqual(len(script.animations), 1)
            position, name, _rows = script.animations[0]
            self.assertEqual((position, name), (len(script.lines), 'p01.svg'))
            text = script.render({0: 258, 1: 259})
        lines = [line for line in text.splitlines() if line.startswith('animation.add=')]
        payloads = [json.loads(line.split('=', 1)[1]) for line in lines]
        self.assertEqual(payloads, [
            {'effect': 'fade', 'class': 'entrance', 'start': 'afterPrevious',
             'duration': 400, 'delay': 0, 'ids': [258]},
            {'effect': 'wipe', 'class': 'entrance', 'option': 't', 'start': 'afterPrevious',
             'duration': 400, 'delay': 200, 'ids': [259]},
        ])

    def test_multi_shape_group_animates_every_shape_with_previous(self) -> None:
        svg = _page(
            '<g id="title">'
            '<rect x="10" y="10" width="100" height="50" fill="#123456"/>'
            '<text x="60" y="90" font-size="44" fill="#111111">Title</text>'
            '</g>'
        )
        with tempfile.TemporaryDirectory() as tmp:
            project, page = _motion_page(tmp, svg=svg)
            settings = resolve_motion(project, SimpleNamespace(animation='auto'))
            script = build_script([page], motion=settings)
            text = script.render({0: 258, 1: 259})
        payloads = [
            json.loads(line.split('=', 1)[1])
            for line in text.splitlines() if line.startswith('animation.add=')
        ]
        self.assertEqual(
            [(payload['effect'], payload['start'], payload['ids']) for payload in payloads],
            [('fade', 'afterPrevious', [258]), ('fade', 'withPrevious', [259])],
        )

    def test_path_preset_reuses_the_upstream_motion_path_string(self) -> None:
        config = {'version': 1, 'slides': {'p01': {'groups': {'title': {'effect': 'path_right'}}}}}
        slide, _ = self._slide(SimpleNamespace(), config)
        self.assertEqual(slide.animations[0].payload, {
            'effect': 'customPath', 'class': 'path', 'path': 'M 0 0 L 0.25 0 E',
            'start': 'afterPrevious', 'duration': 400, 'delay': 0,
        })

    def test_unmapped_timing_modifiers_warn_and_keep_the_row(self) -> None:
        config = {
            'version': 1,
            'slides': {'p01': {'groups': {'chart': {
                'effect': 'entrance_fade', 'repeat_count': 2, 'after_effect': 'hide',
            }}}},
        }
        slide, _ = self._slide(SimpleNamespace(), config)
        self.assertEqual([row.payload['effect'] for row in slide.animations], ['fade'])
        self.assertTrue(any('repeat_count' in warning for warning in slide.warnings))
        self.assertTrue(any('after_effect' in warning for warning in slide.warnings))

    def test_identical_warnings_are_reported_once_across_slides(self) -> None:
        config = {'version': 1, 'defaults': {'transition': {
            'effect': 'push', 'effect_options': {'direction': 'left'},
        }}}
        with tempfile.TemporaryDirectory() as tmp:
            project, page = _motion_page(tmp, config=config)
            second = page.with_name('p02.svg')
            second.write_text(MOTION_SVG, encoding='utf-8')
            settings = resolve_motion(project, SimpleNamespace())
            warnings: list[str] = []
            with redirect_stderr(io.StringIO()) as err:
                build_script([page, second], warnings, settings)
        self.assertEqual(len(warnings), 1)
        self.assertIn('effect_options', warnings[0])
        self.assertEqual(err.getvalue().count('effect_options'), 1)

    def test_probe_answers_map_shape_refs_to_ids(self) -> None:
        output = (
            'file.new → {"document":1,"slides":0}\n'
            'slide.new → {"id":257,"index":0}\n'
            'shape.insert → {"id":258}\n'
            'format.wrap → null\n'
        )
        self.assertEqual(shape_ids_from_answers(output, 4, [2]), {0: 258})
        self.assertIsNone(shape_ids_from_answers(output, 5, [2]))
        self.assertIsNone(shape_ids_from_answers('not an answer line\n', 1, [0]))

    def test_probe_answers_ignore_extra_stdout_lines(self) -> None:
        output = (
            'DeckCraft CLI 0.20.0\n'
            'file.new → {"document":1,"slides":0}\n'
            'slide.new → {"id":257,"index":0}\n'
            'shape.insert → {"id":258}\n'
            'format.wrap → null\n'
        )
        self.assertEqual(shape_ids_from_answers(output, 4, [2]), {0: 258})
        self.assertIsNone(shape_ids_from_answers(output + 'shape.insert → oops\n', 4, [2]))

    def test_render_warns_when_a_shape_id_is_missing(self) -> None:
        svg = _page(
            '<g id="title">'
            '<rect x="10" y="10" width="100" height="50" fill="#123456"/>'
            '<text x="60" y="90" font-size="44" fill="#111111">Title</text>'
            '</g>'
        )
        with tempfile.TemporaryDirectory() as tmp:
            project, page = _motion_page(tmp, svg=svg)
            settings = resolve_motion(project, SimpleNamespace(animation='auto'))
            script = build_script([page], motion=settings)
            warnings: list[str] = []
            text = script.render({0: 258}, warnings)
        self.assertEqual(len(warnings), 1)
        self.assertIn('DeckCraft shape id', warnings[0])
        self.assertEqual(
            [line for line in text.splitlines() if line.startswith('animation.add=')],
            ['animation.add=' + json.dumps({
                'effect': 'fade', 'class': 'entrance', 'start': 'afterPrevious',
                'duration': 400, 'delay': 0, 'ids': [258],
            }, separators=(',', ':'))],
        )


class ExportMotionTests(unittest.TestCase):
    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_exported_pptx_has_transition_and_animation_xml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _motion_page(tmp)
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(
                    output=None, source=None, transition='push', transition_duration=0.6,
                    animation='auto',
                ))
            self.assertEqual(rc, 0, err.getvalue())
            pptx = project / 'exports' / 'demo_DECKCRAFT.pptx'
            with zipfile.ZipFile(pptx) as archive:
                slide = archive.read('ppt/slides/slide1.xml').decode('utf-8')
        self.assertIn('<p:transition', slide)
        self.assertIn('p14:dur="600"', slide)
        self.assertIn('<p:timing', slide)
        self.assertTrue('<p:animEffect' in slide or '<p:par' in slide)
        self.assertIn('<p:spTgt spid=', slide)

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_exported_pptx_records_auto_advance_timing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _motion_page(tmp)
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(
                    output=None, source=None, transition='none', auto_advance=2.5,
                ))
            self.assertEqual(rc, 0, err.getvalue())
            pptx = project / 'exports' / 'demo_DECKCRAFT.pptx'
            with zipfile.ZipFile(pptx) as archive:
                slide = archive.read('ppt/slides/slide1.xml').decode('utf-8')
        self.assertIn('advTm="2500"', slide)
        self.assertNotIn('<p:push', slide)

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_probe_failure_is_reported_and_keeps_the_warnings_file(self) -> None:
        from unittest import mock

        config = {'version': 1, 'slides': {'p01': {'transition': {'effect': 'bogus'}}}}
        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _motion_page(tmp, config=config)
            failed = subprocess.CompletedProcess([], 1, '', 'probe exploded')
            err = io.StringIO()
            with mock.patch('svg_to_deckcraft.subprocess.run', return_value=failed):
                with redirect_stderr(err):
                    rc = export_deckcraft(project, SimpleNamespace(
                        output=None, source=None, animation='auto',
                    ))
            warning_file = project / 'validation' / 'demo_DECKCRAFT.warnings.txt'
            self.assertEqual(rc, 1)
            self.assertIn('probe', err.getvalue())
            self.assertTrue(warning_file.is_file())
            self.assertIn('bogus', warning_file.read_text(encoding='utf-8'))

    def test_no_animations_conflict_fails_before_running_deckcraft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _motion_page(tmp)
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(
                    output=None, source=None, no_animations=True, transition='push',
                ))
            self.assertFalse((project / 'validation' / 'demo_DECKCRAFT.commands.txt').exists())
        self.assertEqual(rc, 1)
        self.assertIn('--no-animations', err.getvalue())

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_kiosk_export_writes_the_kiosk_show_setting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _motion_page(tmp)
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(
                    output=None, source=None, kiosk=True, auto_advance=2,
                ))
            self.assertEqual(rc, 0, err.getvalue())
            with zipfile.ZipFile(project / 'exports' / 'demo_DECKCRAFT.pptx') as archive:
                pres = archive.read('ppt/presProps.xml').decode('utf-8')
                slide = archive.read('ppt/slides/slide1.xml').decode('utf-8')
        self.assertIn('<p:kiosk/>', pres)
        self.assertIn('loop="1"', pres)
        self.assertIn('advTm="2000"', slide)

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_transition_default_option_is_written_into_the_slide_xml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _motion_page(tmp)
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(
                    output=None, source=None, transition='page_curl',
                ))
            self.assertEqual(rc, 0, err.getvalue())
            with zipfile.ZipFile(project / 'exports' / 'demo_DECKCRAFT.pptx') as archive:
                slide = archive.read('ppt/slides/slide1.xml').decode('utf-8')
        self.assertIn('prst="pageCurlSingle"', slide)
        self.assertIn('invX="1"', slide)

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_invalid_sidecar_warns_but_the_export_succeeds(self) -> None:
        config = {
            'version': 1,
            'slides': {'p01': {
                'transition': {'effect': 'bogus'},
                'groups': {'title': {'effect': 'bogus_enter'}},
            }},
        }
        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _motion_page(tmp, config=config)
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(output=None, source=None))
            self.assertEqual(rc, 0, err.getvalue())
            self.assertTrue((project / 'exports' / 'demo_DECKCRAFT.pptx').is_file())
            warning_file = project / 'validation' / 'demo_DECKCRAFT.warnings.txt'
            self.assertTrue(warning_file.is_file(), err.getvalue())
            self.assertIn('animations.json', warning_file.read_text(encoding='utf-8'))


MP3_FRAME_SECONDS = 1152 / 44100
AUDIO_MARKER_RECT = [-36.0, -36.0, 36.0, 36.0]
MEDIA_OPTIONS = {'autoplay': True, 'acrossSlides': False, 'hide': True}


def _mp3_frames(count: int) -> bytes:
    """`count` MPEG1 Layer III 128 kbps 44.1 kHz frames (417 bytes each, no audio payload)."""
    return (b'\xff\xfb\x90\xc0' + b'\x00' * 413) * count


def _wav_bytes(seconds: float, rate: int = 24000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b'\x00\x00' * int(seconds * rate))
    return buffer.getvalue()


def _iso_box(kind: bytes, body: bytes) -> bytes:
    return struct.pack('>I4s', 8 + len(body), kind) + body


def _m4a_bytes(timescale: int, duration: int, version: int = 0) -> bytes:
    """ftyp + moov/mvhd in the 32-bit (version 0) or 64-bit (version 1) layout."""
    if version == 1:
        body = b'\x01\x00\x00\x00' + b'\x00' * 16 + struct.pack('>IQ', timescale, duration)
    else:
        body = b'\x00\x00\x00\x00' + b'\x00' * 8 + struct.pack('>II', timescale, duration)
    ftyp = _iso_box(b'ftyp', b'M4A \x00\x00\x00\x00M4A isom')
    return ftyp + _iso_box(b'moov', _iso_box(b'mvhd', body))


def _narration_project(tmp: str, pages: tuple[str, ...] = ('p01.svg',),
                       audio: dict[str, bytes] | None = None) -> tuple[Path, list[Path]]:
    project = Path(tmp) / 'demo'
    svg_dir = project / 'svg_output'
    svg_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name in pages:
        page = svg_dir / name
        page.write_text(MOTION_SVG, encoding='utf-8')
        paths.append(page)
    if audio:
        (project / 'audio').mkdir(parents=True, exist_ok=True)
        for name, data in audio.items():
            (project / 'audio' / name).write_bytes(data)
    return project, paths


class NarrationMappingTests(unittest.TestCase):
    def _settings(self, tmp: str, pages, audio, options):
        project, paths = _narration_project(tmp, pages, audio)
        return project, paths, resolve_narration(project, options, paths)

    def test_two_mp3_pages_get_audio_options_and_audio_advance(self) -> None:
        options = SimpleNamespace(
            narration_audio_dir='audio', use_narration_timings=True,
            narration_start_floor=0.8, narration_padding=0.5,
        )
        with tempfile.TemporaryDirectory() as tmp:
            project, _, settings = self._settings(
                tmp, ('p01.svg', 'p02.svg'),
                {'p01.mp3': _mp3_frames(50), 'p02.mp3': _mp3_frames(100)}, options,
            )
            first = slide_narration(settings, 'p01', 400)
            second = slide_narration(settings, 'p02', 400)
            audio_dir = (project / 'audio').resolve()
        self.assertEqual(first.commands, [
            ('insert.audio', {'path': str(audio_dir / 'p01.mp3'), 'rect': AUDIO_MARKER_RECT}),
            ('media.options', MEDIA_OPTIONS),
            ('transition.timing', {
                'after': int((0.4 + 50 * MP3_FRAME_SECONDS + 0.5) * 1000), 'onClick': False,
            }),
        ])
        self.assertEqual(second.commands[-1], ('transition.timing', {
            'after': int((0.4 + 100 * MP3_FRAME_SECONDS + 0.5) * 1000), 'onClick': False,
        }))
        self.assertEqual(len(settings.warnings), 1)
        self.assertIn('no start delay', settings.warnings[0])

    def test_numbered_audio_names_match_pages_in_order(self) -> None:
        options = SimpleNamespace(narration_audio_dir='audio')
        with tempfile.TemporaryDirectory() as tmp:
            _, _, settings = self._settings(
                tmp, ('p01.svg', 'p02.svg'),
                {'01_cover.mp3': _mp3_frames(40), '02_market.mp3': _mp3_frames(60)}, options,
            )
        self.assertEqual(settings.files['p01'].name, '01_cover.mp3')
        self.assertEqual(settings.files['p02'].name, '02_market.mp3')

    def test_audio_dir_without_timings_only_embeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, settings = self._settings(
                tmp, ('p01.svg',), {'p01.wav': _wav_bytes(1.0)},
                SimpleNamespace(narration_audio_dir='audio'),
            )
            slide = slide_narration(settings, 'p01', 400)
        self.assertFalse(settings.timings)
        self.assertEqual([name for name, _ in slide.commands], ['insert.audio', 'media.options'])

    def test_wav_duration_comes_from_the_riff_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'page.wav'
            path.write_bytes(_wav_bytes(1.25))
            self.assertAlmostEqual(audio_duration(path), 1.25, places=3)

    def test_unreadable_audio_has_no_duration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'page.wav'
            path.write_bytes(b'not audio at all')
            self.assertIsNone(audio_duration(path))
            self.assertIsNone(audio_duration(Path(tmp) / 'missing.mp3'))

    def test_m4a_duration_comes_from_the_mvhd_box(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for name, data, expected in (
                ('v0.m4a', _m4a_bytes(1000, 1500), 1.5),
                ('v1.m4a', _m4a_bytes(44100, 88200, version=1), 2.0),
            ):
                path = Path(tmp) / name
                path.write_bytes(data)
                with self.subTest(name=name):
                    self.assertAlmostEqual(audio_duration(path), expected, places=3)

    def test_malformed_m4a_has_no_duration(self) -> None:
        ftyp = _iso_box(b'ftyp', b'M4A \x00\x00\x00\x00M4A isom')
        # An empty mvhd box whose following box bytes would read as timescale 1000,
        # duration 990 (0.99 s) if the mvhd body bounds were ignored.
        empty_mvhd = _iso_box(b'mvhd', b'')
        trailing = _iso_box(b'free', b'\x00' * 4 + struct.pack('>II', 1000, 990) + b'\x00' * 20)
        cases = {
            'no_ftyp.m4a': b'\x00\x00\x00\x20moov\x00\x00\x00\x08mvhd',
            'short_mvhd.m4a': ftyp + b'\x00\x00\x00\x20moov\x00\x00\x00\x08mvhd',
            'empty_mvhd.m4a': ftyp + _iso_box(b'moov', empty_mvhd + trailing),
            'no_mvhd.m4a': ftyp,
        }
        with tempfile.TemporaryDirectory() as tmp:
            for name, data in cases.items():
                path = Path(tmp) / name
                path.write_bytes(data)
                with self.subTest(name=name):
                    self.assertIsNone(audio_duration(path))

    def test_mp3_duration_skips_the_id3v1_footer(self) -> None:
        # The ID3v1 tag can carry a false MPEG sync (0xFF 0xFB ...); it is no audio.
        tag = b'TAG' + b'\xff\xfb\x90\xc0' + b'\x00' * 121
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'page.mp3'
            path.write_bytes(_mp3_frames(50) + tag)
            self.assertAlmostEqual(audio_duration(path), 50 * MP3_FRAME_SECONDS, places=6)

    def test_start_floor_warning_is_silent_without_a_floor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, settings = self._settings(
                tmp, ('p01.svg',), {'p01.wav': _wav_bytes(1.0)},
                SimpleNamespace(
                    narration_audio_dir='audio', use_narration_timings=True,
                    narration_start_floor=0,
                ),
            )
        self.assertEqual(settings.warnings, [])

    def test_recorded_narration_advance_truncates_like_upstream_ms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, pages = _narration_project(tmp, ('p01.svg',), {'p01.wav': _wav_bytes(0.7, rate=44100)})
            settings = resolve_narration(project, SimpleNamespace(
                recorded_narration='audio', narration_start_floor=0.8, narration_padding=0.5,
            ), pages)
            slide = slide_narration(settings, 'p01', 400)
        # 0.4 + 30869/44100 + 0.5 = 1.599977 s: upstream _seconds_to_ms truncates to 1599.
        self.assertEqual(slide.commands[-1], ('transition.timing', {'after': 1599, 'onClick': False}))

    def test_recorded_narration_rejects_unreadable_audio_durations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, pages = _narration_project(tmp, ('p01.svg',), {'p01.m4a': b'not audio'})
            with self.assertRaises(ValueError) as ctx:
                resolve_narration(project, SimpleNamespace(recorded_narration='audio'), pages)
        self.assertIn('readable audio durations', str(ctx.exception))
        self.assertIn('p01', str(ctx.exception))

    def test_recorded_narration_requires_audio_for_every_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, pages = _narration_project(tmp, ('p01.svg', 'p02.svg'), {'p01.mp3': _mp3_frames(50)})
            with self.assertRaises(ValueError) as ctx:
                resolve_narration(project, SimpleNamespace(recorded_narration='audio'), pages)
        self.assertIn('p02', str(ctx.exception))

    def test_recorded_narration_turns_timings_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, pages = _narration_project(tmp, ('p01.svg',), {'p01.wav': _wav_bytes(1.0)})
            settings = resolve_narration(project, SimpleNamespace(recorded_narration='audio'), pages)
            slide = slide_narration(settings, 'p01', 400)
        self.assertTrue(settings.timings)
        self.assertEqual(slide.commands[-1], ('transition.timing', {'after': 1900, 'onClick': False}))

    def test_corrupt_audio_file_warns_and_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, settings = self._settings(
                tmp, ('p01.svg',), {'p01.wav': b'not audio'},
                SimpleNamespace(narration_audio_dir='audio', use_narration_timings=True),
            )
            slide = slide_narration(settings, 'p01', 400)
        self.assertEqual(slide.commands, [])
        self.assertIn('p01.wav', slide.warnings[0])

    def test_missing_audio_dir_warns_but_keeps_the_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, pages = _narration_project(tmp, ('p01.svg',))
            settings = resolve_narration(project, SimpleNamespace(narration_audio_dir='audio'), pages)
        self.assertEqual(settings.files, {})
        self.assertIn('does not exist', settings.warnings[0])

    def test_page_without_audio_keeps_its_own_timing_and_warns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, pages = _narration_project(tmp, ('p01.svg', 'p02.svg'), {'p01.mp3': _mp3_frames(50)})
            settings = resolve_narration(project, SimpleNamespace(
                narration_audio_dir='audio', use_narration_timings=True), pages)
            motion = resolve_motion(project, SimpleNamespace(auto_advance=3.0))
            warnings: list[str] = []
            with redirect_stderr(io.StringIO()):
                script = build_script(pages, warnings, motion, settings)
        self.assertEqual(
            settings.warnings[0],
            'Narration audio matched 1/2 slide(s); unmatched slides export without audio',
        )
        starts = [i for i, line in enumerate(script.lines) if line.startswith('slide.new=')]
        slide_two = script.lines[starts[1]:]
        self.assertTrue(any(line.startswith('insert.audio=') for line in script.lines[:starts[1]]))
        self.assertFalse(any(line.startswith('insert.audio=') for line in slide_two))
        self.assertIn('transition.timing={"after":3000}', slide_two)
        self.assertFalse(any('onClick' in line for line in slide_two))

    def test_audio_commands_follow_the_shapes_and_win_over_auto_advance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, pages = _narration_project(tmp, ('p01.svg',), {'p01.mp3': _mp3_frames(50)})
            settings = resolve_narration(project, SimpleNamespace(
                narration_audio_dir='audio', use_narration_timings=True), pages)
            motion = resolve_motion(project, SimpleNamespace(auto_advance=1.0))
            script = build_script(pages, None, motion, settings)
        names = [line.split('=', 1)[0] for line in script.lines]
        audio_at = names.index('insert.audio')
        self.assertLess(names.index('shape.insert'), audio_at)
        self.assertLess(names.index('transition.set'), audio_at)
        self.assertEqual(names[audio_at:audio_at + 3], ['insert.audio', 'media.options', 'transition.timing'])
        self.assertTrue(script.lines[-1].startswith('transition.timing={'))
        self.assertIn('"onClick":false', script.lines[-1])


class ExportNarrationTests(unittest.TestCase):
    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_exported_pptx_embeds_narration_and_audio_advance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _narration_project(
                tmp, ('01_cover.svg',), {'01_cover.wav': _wav_bytes(1.0)})
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(
                    output=None, source=None, recorded_narration='audio',
                ))
            with zipfile.ZipFile(project / 'exports' / 'demo_DECKCRAFT.pptx') as archive:
                media = [
                    name for name in archive.namelist()
                    if name.startswith('ppt/media/') and name.endswith('.wav')
                ]
                slide = archive.read('ppt/slides/slide1.xml').decode('utf-8')
        self.assertEqual(rc, 0, err.getvalue())
        self.assertEqual(len(media), 1)
        self.assertIn('<a:audioFile', slide)
        self.assertIn('<p:cMediaNode', slide)
        self.assertIn('<p:cond delay="0"/>', slide)
        self.assertIn('advTm="1900"', slide)
        self.assertIn('advClick="0"', slide)
        self.assertIn('<a:off x="-457200" y="-457200"/>', slide)

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_corrupt_audio_warns_and_the_export_still_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _narration_project(tmp, ('p01.svg',), {'p01.wav': b'not audio at all'})
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(
                    output=None, source=None,
                    narration_audio_dir='audio', use_narration_timings=True,
                ))
            with zipfile.ZipFile(project / 'exports' / 'demo_DECKCRAFT.pptx') as archive:
                slide = archive.read('ppt/slides/slide1.xml').decode('utf-8')
            warning_file = project / 'validation' / 'demo_DECKCRAFT.warnings.txt'
            self.assertTrue(warning_file.is_file(), err.getvalue())
            warn_text = warning_file.read_text(encoding='utf-8')
        self.assertEqual(rc, 0, err.getvalue())
        self.assertIn('p01.wav', warn_text)
        self.assertNotIn('advTm=', slide)
        self.assertNotIn('<a:audioFile', slide)

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_recorded_narration_with_unreadable_audio_exits_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _narration_project(tmp, ('p01.svg',), {'p01.m4a': b'not audio'})
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(
                    output=None, source=None, recorded_narration='audio',
                ))
        self.assertEqual(rc, 1)
        self.assertIn('readable audio durations', err.getvalue())
        self.assertIn('p01', err.getvalue())

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_recorded_narration_rejects_on_click_animations(self) -> None:
        cases = (
            ('cli', dict(animation='auto', animation_trigger='on-click'), None),
            ('sidecar', {}, {
                'version': 1,
                'slides': {'p01': {'animation': {'effect': 'auto', 'trigger': 'on-click'}}},
            }),
        )
        for label, extra, config in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                project, _ = _narration_project(
                    tmp, ('p01.svg',), {'p01.mp3': _mp3_frames(50)})
                if config is not None:
                    (project / 'animations.json').write_text(json.dumps(config), encoding='utf-8')
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = export_deckcraft(project, SimpleNamespace(
                        output=None, source=None, recorded_narration='audio', **extra,
                    ))
                self.assertEqual(rc, 1)
                self.assertIn('on-click object animations', err.getvalue())
                self.assertIn('p01', err.getvalue())

    @unittest.skipUnless(find_deckcraft_cli(), 'deckcraft-cli not found in PATH')
    def test_narration_and_object_animations_share_one_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _narration_project(tmp, ('p01.svg',), {'p01.mp3': _mp3_frames(50)})
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(
                    output=None, source=None, recorded_narration='audio', animation='auto',
                ))
            with zipfile.ZipFile(project / 'exports' / 'demo_DECKCRAFT.pptx') as archive:
                slide = archive.read('ppt/slides/slide1.xml').decode('utf-8')
            commands = (project / 'validation' / 'demo_DECKCRAFT.commands.txt').read_text(encoding='utf-8')
        self.assertEqual(rc, 0, err.getvalue())
        self.assertIn('<a:audioFile', slide)
        self.assertIn('animation.add', commands)
        self.assertTrue('<p:animEffect' in slide or '<p:anim' in slide)
        self.assertIn('advTm="2206"', slide)


VIDEO_LINES = (
    'file.new={"blank":true}',
    'slide.new={"layout":"blank"}',
    'transition.set={"kind":"fade","duration":400}',
    'transition.timing={"after":3000}',
    'insert.audio={"path":"C:/repo/audio/p01.wav","rect":[-36.0,-36.0,36.0,36.0]}',
    'media.options={"autoplay":true,"acrossSlides":false,"hide":true}',
    'transition.timing={"after":1900,"onClick":false}',
    'slide.new={"layout":"blank"}',
    'transition.timing={"after":2500}',
    'slide.new={"layout":"blank"}',
)


def _ffprobe(path: Path) -> dict:
    result = subprocess.run(
        [
            shutil.which('ffprobe'), '-v', 'error', '-show_entries',
            'format=duration:stream=codec_type,codec_name,width,height,pix_fmt',
            '-of', 'json', str(path),
        ],
        capture_output=True, text=True, encoding='utf-8', errors='replace', check=True,
    )
    return json.loads(result.stdout)


class VideoPlanTests(unittest.TestCase):
    def test_last_transition_timing_wins_and_audio_stays_on_its_slide(self) -> None:
        self.assertEqual(slide_specs(list(VIDEO_LINES)), [
            (1900, Path('C:/repo/audio/p01.wav')),
            (2500, None),
            (DEFAULT_SLIDE_MS, None),
        ])

    def test_zero_advance_falls_back_to_the_default_hold(self) -> None:
        lines = ['slide.new={"layout":"blank"}', 'transition.timing={"after":0}']
        self.assertEqual(slide_specs(lines), [(DEFAULT_SLIDE_MS, None)])


class VideoCommandTests(unittest.TestCase):
    def test_command_concats_slides_and_delays_narration_to_its_slide(self) -> None:
        slides = [
            VideoSlide(Path('a.png'), 1900, Path('a.wav')),
            VideoSlide(Path('b.png'), 2500, None),
            VideoSlide(Path('c.png'), 1000, Path('c.wav')),
        ]
        cmd = ffmpeg_command('ffmpeg', slides, Path('out.mp4'), Path('list.txt'), Path('filter.txt'))
        self.assertEqual(cmd[0], 'ffmpeg')
        self.assertEqual(cmd[cmd.index('-f') + 1], 'concat')
        self.assertEqual(cmd[cmd.index('-safe') + 1], '0')
        # The graph goes into a file: argv must stay short on narrated decks.
        self.assertEqual(cmd[cmd.index('-/filter_complex') + 1], 'filter.txt')
        self.assertEqual(
            [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '-i'],
            ['list.txt', 'a.wav', 'c.wav'],
        )
        self.assertEqual(filter_graph_text(slides), (
            '[0:v]fps=30,format=yuv420p[v];'
            '[1:a]atrim=duration=1.900,aresample=48000,aformat=channel_layouts=stereo,'
            'adelay=0:all=1[a0];'
            '[2:a]atrim=duration=1.000,aresample=48000,aformat=channel_layouts=stereo,'
            'adelay=4400:all=1[a2];'
            '[a0][a2]amix=inputs=2:normalize=0,apad[a]'
        ))
        pairs = list(zip(cmd, cmd[1:]))
        for pair in (('-map', '[v]'), ('-map', '[a]'), ('-c:v', 'libx264'),
                     ('-pix_fmt', 'yuv420p'), ('-movflags', '+faststart'), ('-t', '5.400')):
            self.assertIn(pair, pairs)

    def test_command_without_audio_maps_only_the_video(self) -> None:
        slides = [VideoSlide(Path('a.png'), 2000), VideoSlide(Path('b.png'), 2000)]
        cmd = ffmpeg_command('ffmpeg', slides, Path('out.mp4'), Path('list.txt'), Path('filter.txt'))
        self.assertEqual(filter_graph_text(slides), '[0:v]fps=30,format=yuv420p[v]')
        self.assertEqual([cmd[i + 1] for i, arg in enumerate(cmd) if arg == '-i'], ['list.txt'])
        self.assertNotIn('[a]', cmd)
        self.assertNotIn('-c:a', cmd)
        self.assertIn(('-t', '4.000'), list(zip(cmd, cmd[1:])))

    def test_narrated_command_stays_short_at_300_slides(self) -> None:
        slides = [
            VideoSlide(Path(f'slide-{index}.png'), 1000, Path(f'audio/{index:03d}.mp3'))
            for index in range(1, 301)
        ]
        cmd = ffmpeg_command('ffmpeg', slides, Path('out.mp4'), Path('l.txt'), Path('f.txt'))
        # Only the per-slide audio inputs grow with N; the graph is a fixed-length path.
        self.assertLess(len(' '.join(cmd)), 31000)
        self.assertGreater(len(filter_graph_text(slides)), 31000)

    def test_concat_list_holds_each_slide_and_repeats_the_last_file(self) -> None:
        slides = [
            VideoSlide(Path("it's.png"), 1900),
            VideoSlide(Path('b.png'), 2500, Path('b.wav')),
        ]
        self.assertEqual(concat_list_text(slides), (
            "file 'it'\\''s.png'\n"
            'duration 1.900\n'
            "file 'b.png'\n"
            'duration 2.500\n'
            "file 'b.png'\n"
        ))

    def test_frames_sort_numerically_past_slide_99(self) -> None:
        names = [f'slide-{index}.png' for index in (1, 2, 10, 11, 98, 99, 100, 101)]
        shuffled = [Path(name) for name in reversed(names)]
        self.assertEqual([path.name for path in sort_frames(shuffled)], names)

HAS_VIDEO_TOOLS = bool(find_deckcraft_cli() and shutil.which('ffmpeg') and shutil.which('ffprobe'))


class ExportVideoTests(unittest.TestCase):
    @unittest.skipUnless(HAS_VIDEO_TOOLS, 'deckcraft-cli, ffmpeg or ffprobe not found in PATH')
    def test_narrated_deck_becomes_an_mp4_with_audio(self) -> None:
        from svg_to_pptx.pptx_package.cli import main

        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _narration_project(
                tmp, ('01_cover.svg', '02_body.svg'),
                {'01_cover.wav': _wav_bytes(1.0), '02_body.wav': _wav_bytes(1.0)},
            )
            out = Path(tmp) / 'video' / 'demo.mp4'
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                rc = main([
                    str(project), '--backend', 'deckcraft', '--recorded-narration', 'audio',
                    '--deckcraft-video', str(out),
                ])
            self.assertEqual(rc, 0, err.getvalue())
            info = _ffprobe(out)
        streams = {stream['codec_type']: stream for stream in info['streams']}
        self.assertEqual(sorted(streams), ['audio', 'video'])
        self.assertEqual(streams['video']['codec_name'], 'h264')
        self.assertEqual(streams['video']['pix_fmt'], 'yuv420p')
        self.assertEqual((streams['video']['width'], streams['video']['height']), (1920, 1080))
        self.assertEqual(streams['audio']['codec_name'], 'aac')
        # 2 x (0.4 s lead-in + 1.0 s wav + 0.5 s padding) = 3.8 s
        self.assertAlmostEqual(float(info['format']['duration']), 3.8, delta=0.15)

    @unittest.skipUnless(HAS_VIDEO_TOOLS, 'deckcraft-cli, ffmpeg or ffprobe not found in PATH')
    def test_deck_without_narration_becomes_a_video_without_audio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _narration_project(tmp, ('p01.svg', 'p02.svg'))
            out = Path(tmp) / 'demo.mp4'
            err = io.StringIO()
            with redirect_stderr(err):
                rc = export_deckcraft(project, SimpleNamespace(
                    output=None, source=None, auto_advance=2.0, deckcraft_video=str(out),
                ))
            self.assertEqual(rc, 0, err.getvalue())
            info = _ffprobe(out)
        self.assertEqual([stream['codec_type'] for stream in info['streams']], ['video'])
        self.assertAlmostEqual(float(info['format']['duration']), 4.0, delta=0.15)


    @unittest.skipUnless(HAS_VIDEO_TOOLS, 'deckcraft-cli, ffmpeg or ffprobe not found in PATH')
    def test_partially_narrated_deck_video_uses_compact_audio_inputs(self) -> None:
        from svg_to_pptx.pptx_package.cli import main

        with tempfile.TemporaryDirectory() as tmp:
            project, _ = _narration_project(
                tmp, ('p01.svg', 'p02.svg'), {'p02.wav': _wav_bytes(1.0)},
            )
            out = Path(tmp) / 'demo.mp4'
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                rc = main([
                    str(project), '--backend', 'deckcraft',
                    '--narration-audio-dir', 'audio', '--use-narration-timings',
                    '--auto-advance', '2.0', '--deckcraft-video', str(out),
                ])
            self.assertEqual(rc, 0, err.getvalue())
            info = _ffprobe(out)
        streams = {stream['codec_type']: stream for stream in info['streams']}
        self.assertEqual(sorted(streams), ['audio', 'video'])
        # p01 holds --auto-advance 2.0 s; p02 holds 0.4 + 1.0 + 0.5 = 1.9 s.
        self.assertAlmostEqual(float(info['format']['duration']), 3.9, delta=0.2)

class VideoErrorTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg not found in PATH')
    def test_render_failure_reports_the_error_and_writes_no_video(self) -> None:
        failed = subprocess.CompletedProcess([], 1, '', 'render boom')
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'demo.mp4'
            err = io.StringIO()
            with mock.patch('svg_to_deckcraft.video.subprocess.run', return_value=failed), \
                    redirect_stderr(err):
                rc = export_video(Path(tmp) / 'demo.pptx', list(VIDEO_LINES), out, 'deckcraft-cli')
            leftovers = sorted(path.name for path in Path(tmp).iterdir())
        self.assertEqual(rc, 1)
        self.assertIn('render failed', err.getvalue())
        self.assertIn('render boom', err.getvalue())
        self.assertEqual(leftovers, [])

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg not found in PATH')
    def test_ffmpeg_failure_reports_the_error_and_leaves_no_partial_file(self) -> None:
        def fake_run(argv, **kwargs):
            if argv[1] == 'render':
                frames = Path(argv[-1])
                frames.mkdir(parents=True, exist_ok=True)
                for index in (1, 2, 3):
                    (frames / f'slide-{index:02d}.png').write_bytes(b'png')
                return subprocess.CompletedProcess(argv, 0, '', '')
            return subprocess.CompletedProcess(argv, 1, '', 'ffmpeg boom')

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'demo.mp4'
            err = io.StringIO()
            with mock.patch('svg_to_deckcraft.video.subprocess.run', side_effect=fake_run), \
                    redirect_stderr(err):
                rc = export_video(Path(tmp) / 'demo.pptx', list(VIDEO_LINES), out, 'deckcraft-cli')
            leftovers = sorted(path.name for path in Path(tmp).iterdir())
        self.assertEqual(rc, 1)
        self.assertIn('ffmpeg failed', err.getvalue())
        self.assertIn('ffmpeg boom', err.getvalue())
        self.assertEqual(leftovers, [])

    def test_video_flag_requires_the_deckcraft_backend(self) -> None:
        from svg_to_pptx.pptx_package.cli import main

        err = io.StringIO()
        with redirect_stderr(err):
            rc = main(['C:/nonexistent/project', '--deckcraft-video', 'demo.mp4'])
        self.assertEqual(rc, 1)
        self.assertIn('--deckcraft-video requires --backend deckcraft', err.getvalue())


if __name__ == '__main__':
    unittest.main()
