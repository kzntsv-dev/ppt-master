#!/usr/bin/env python3
"""
PPT Master - SVG to DeckCraft Command Converter

Converts one authored SVG page (subset of SVG) into DeckCraft `run` commands
(`id={json}` lines for `deckcraft-cli run --cmd-file`). The mapping table lives
in docs/deckcraft-backend.md. Primitives (shapes, text, images, fills, strokes,
effects, rotation) plus the `data-pptx-replace-with` chart/table groups, which
become native DeckCraft charts and tables instead of their fallback shapes.
Formula markers (`data-pptx-replace-with="formula"`, `data-pptx-inline-formula`)
stay their authored SVG preview: DeckCraft 0.20.0 has no equation/OMML command.
Slide transitions and object animations are resolved by `svg_to_deckcraft.motion`
from the CLI flags and the project's `animations.json`; page narration audio is
resolved by `svg_to_deckcraft.narration` from the `--recorded-narration` /
`--narration-audio-dir` flags.

Usage:
    Imported by `svg_to_deckcraft.export_deckcraft`; not a standalone CLI.

Examples:
    from svg_to_deckcraft.converter import command_file_text, convert_svg
    plan = convert_svg(Path("projects/demo/svg_output/p01.svg").read_text(encoding="utf-8"))
    text = command_file_text([Path("projects/demo/svg_output/p01.svg")])

Dependencies:
    Standard library plus the shared `text_measure.measure_text` width estimator.
"""

from __future__ import annotations

import base64
import json
import math
import random
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from svg_to_pptx.drawingml.utils import parse_font_family  # noqa: E402
# Upstream already owns marker discovery, payload loading and chart normalization;
# reuse, never re-parse here.
from svg_to_pptx.animation_config import is_chrome_id  # noqa: E402
from svg_to_pptx.native_objects.chart_data import (  # noqa: E402
    _chart_grouping,
    _chart_kind,
    _chart_point_value,
)
from svg_to_pptx.native_objects.chart_style import (  # noqa: E402
    _chart_companion_entries,
    _chart_title_is_bounded,
)
from svg_to_pptx.native_objects.formula import validate_formula_payload  # noqa: E402
from svg_to_pptx.native_objects.inline_formula import (  # noqa: E402
    INLINE_FORMULA_ATTR,
    inline_formula_marker_errors,
)
from svg_to_pptx.native_objects.marker_attributes import (  # noqa: E402
    NativeMarkerAttributeError,
    native_replacement_kind,
)
from svg_to_pptx.native_objects.marker_common import _inferred_bounds, _load_payload  # noqa: E402
from svg_to_pptx.semantic_markers import is_static_page_frame  # noqa: E402
from semantic_table import expand_semantic_table_payload  # noqa: E402
from svg_to_pptx.native_objects.table import _table_header_rows  # noqa: E402
from svg_to_deckcraft.motion import AnimationRequest, slide_motion  # noqa: E402
from svg_to_deckcraft.narration import slide_narration  # noqa: E402
from text_measure import measure_text  # noqa: E402

SLIDE_WIDTH = 960.0
SLIDE_HEIGHT = 540.0
# Line-box top sits this many em above the SVG baseline (Arial ascent 0.905 em).
_TEXT_ASCENT_EM = 0.9
_TEXT_LINE_EM = 1.2
_XLINK_HREF = '{http://www.w3.org/1999/xlink}href'
_INHERITED = (
    'fill', 'fill-opacity', 'stroke', 'stroke-width', 'stroke-dasharray',
    'font-family', 'font-size', 'font-weight', 'font-style', 'text-anchor',
)
# The colour names hand-authored pages actually use; anything else must be #hex or rgb().
_NAMED_COLORS = {
    'black': '#000000', 'white': '#FFFFFF', 'red': '#FF0000', 'green': '#008000',
    'blue': '#0000FF', 'gray': '#808080', 'grey': '#808080', 'yellow': '#FFFF00',
}
_NUMBER_RE = re.compile(r'[-+]?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?')
_PATH_TOKEN_RE = re.compile(r'[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?')
_URL_RE = re.compile(r'url\(\s*#([^)]+)\)')
_NON_RENDERED = {
    'defs', 'title', 'desc', 'style', 'metadata', 'linearGradient', 'radialGradient',
    'filter', 'symbol', 'marker', 'clipPath', 'mask',
}
def _rendered_text_nodes(root: ET.Element):
    """<text> nodes a renderer would show: anything under defs/symbol/clipPath is not."""
    def walk(elem: ET.Element):
        for child in elem:
            if _local(child.tag) in _NON_RENDERED:
                continue
            if _local(child.tag) == 'text':
                yield child
            yield from walk(child)
    return walk(root)


# DeckCraft `insert.chart` types verified on deckcraft-cli 0.20.0; an unknown name
# silently becomes a clustered column, so every type outside this map stays fallback
# shapes. Keys are the normalized (type, grouping) that upstream `_chart_kind` /
# `_chart_grouping` return; pie-family charts carry an empty grouping.
_CHART_TYPES = {
    ('column', 'clustered'): 'column',
    ('column', 'stacked'): 'stackedColumn',
    ('bar', 'clustered'): 'bar',
    ('bar', 'stacked'): 'stackedBar',
    ('area', 'standard'): 'area',
    ('area', 'stacked'): 'stackedArea',
    ('line', 'standard'): 'line',
    ('pie', ''): 'pie',
    ('doughnut', ''): 'doughnut',
    ('radar', ''): 'radar',
}
_LEGEND_POSITIONS = {'top': 't', 'bottom': 'b', 'left': 'l', 'right': 'r'}
_TABLE_ALIGN = {'l': 'left', 'ctr': 'center', 'c': 'center', 'r': 'right'}
_BOX_KEYS = ('x', 'y', 'width', 'height')
# Every command that inserts exactly one DeckCraft shape (and so consumes one
# shape id); used to map SVG groups onto DeckCraft ids.
_SHAPE_COMMANDS = frozenset({
    'shape.insert', 'shape.freeform', 'insert.textBox', 'insert.picture',
    'insert.chart', 'insert.table',
})


@dataclass
class ShapeGroup:
    """One top-level SVG group (or primitive fallback) and the shapes it emitted."""

    id: str
    refs: tuple[int, ...]
    chrome: bool = False


@dataclass
class PagePlan:
    """Slide size in points, DeckCraft commands and converter warnings for one SVG page."""

    size: tuple[float, float]
    commands: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # command index of every shape-creating command, in order (ref -> index)
    shape_commands: list[int] = field(default_factory=list)
    groups: list[ShapeGroup] = field(default_factory=list)
    primitives: list[ShapeGroup] = field(default_factory=list)


def _local(tag: str) -> str:
    return tag.rsplit('}', 1)[-1]


def _num(value: str | None, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _color(value: str | None) -> str | None:
    """Normalise an SVG paint colour to #RRGGBB, or None when not a plain colour."""
    text = (value or '').strip()
    low = text.lower()
    if low in ('', 'none', 'transparent'):
        return None
    if low in _NAMED_COLORS:
        return _NAMED_COLORS[low]
    if text.startswith('#'):
        digits = text[1:]
        if len(digits) == 3:
            digits = ''.join(ch * 2 for ch in digits)
        if len(digits) == 6 and all(ch in '0123456789abcdefABCDEF' for ch in digits):
            return '#' + digits.upper()
        return None
    if low.startswith('rgb(') and text.endswith(')'):
        parts = [part.strip() for part in text[4:-1].split(',')]
        if len(parts) == 3 and all(part.isdigit() for part in parts):
            return '#%02X%02X%02X' % tuple(int(part) for part in parts)
    return None


def _attrs(elem: ET.Element) -> dict[str, str]:
    """Presentation attributes of one element, `style` declarations winning."""
    out = {key: value for key, value in elem.attrib.items() if not key.startswith('{')}
    href = elem.attrib.get('href') or elem.attrib.get(_XLINK_HREF)
    if href:
        out['href'] = href
    for decl in out.pop('style', '').split(';'):
        if ':' in decl:
            key, value = decl.split(':', 1)
            out[key.strip()] = value.strip()
    return out


def _readable_formula_preview(latex: Any, inline: bool = False) -> str:
    """Readable one-line preview derived from LaTeX, the way upstream `Slide.formula` derives one."""
    if not isinstance(latex, str) or not latex.strip():
        return ''
    # Local import: the pptx_to_svg importer is only needed when a preview is missing.
    from pptx_to_svg.formula_import import _preview_root
    from svg_to_pptx.native_objects.formula_compiler import (
        compile_latex_to_inline_omml,
        compile_latex_to_omml,
    )
    try:
        omml = (compile_latex_to_inline_omml if inline else compile_latex_to_omml)(latex)
        return ' '.join(_preview_root(ET.fromstring(omml)).split())
    except (ValueError, SyntaxError):
        return ''


def _cell_text(cell: Any) -> str:
    """Plain cell text of a canonical semantic-table cell (paragraphs joined by newlines)."""
    if isinstance(cell, str):
        return cell
    if not isinstance(cell, dict):
        return ''
    paragraphs = cell.get('paragraphs')
    if isinstance(paragraphs, list):
        lines = []
        for paragraph in paragraphs:
            if isinstance(paragraph, str):
                lines.append(paragraph)
            elif isinstance(paragraph, dict):
                runs = paragraph.get('runs') or []
                lines.append(paragraph.get('text') or ''.join(
                    str(run.get('text', '')) for run in runs if isinstance(run, dict)
                ))
        return '\n'.join(lines)
    return str(cell.get('text') or '')


def _sample_cubic(points: list[tuple[float, float]], p0, p1, p2, p3, steps: int) -> None:
    for step in range(1, steps + 1):
        t = step / steps
        mt = 1.0 - t
        points.append((
            mt ** 3 * p0[0] + 3 * mt * mt * t * p1[0] + 3 * mt * t * t * p2[0] + t ** 3 * p3[0],
            mt ** 3 * p0[1] + 3 * mt * mt * t * p1[1] + 3 * mt * t * t * p2[1] + t ** 3 * p3[1],
        ))


def _sample_quad(points: list[tuple[float, float]], p0, p1, p2, steps: int) -> None:
    for step in range(1, steps + 1):
        t = step / steps
        mt = 1.0 - t
        points.append((
            mt * mt * p0[0] + 2 * mt * t * p1[0] + t * t * p2[0],
            mt * mt * p0[1] + 2 * mt * t * p1[1] + t * t * p2[1],
        ))


def _flatten_path(d: str, curve_steps: int = 8) -> list[tuple[list[tuple[float, float]], bool]]:
    """Flatten M/L/H/V/C/Q/Z path data into subpaths of sampled points.

    Each `M` starts a new subpath. The loop always consumes a token, so stray
    numbers after `Z` end the parse instead of looping.

    shortcut: A/S/T arc/smooth commands stop the parse (points so far are kept);
    upgrade when real pages rely on them.
    """
    tokens = _PATH_TOKEN_RE.findall(d or '')
    subpaths: list[tuple[list[tuple[float, float]], bool]] = []
    points: list[tuple[float, float]] = []
    closed = False
    x = y = start_x = start_y = 0.0
    cmd = ''
    index = 0

    def take(count: int) -> list[float] | None:
        nonlocal index
        chunk = tokens[index:index + count]
        if len(chunk) < count or any(token[0].isalpha() for token in chunk):
            return None
        index += count
        return [float(token) for token in chunk]

    while index < len(tokens):
        token = tokens[index]
        if token[0].isalpha():
            cmd = token
            index += 1
            if cmd in 'Zz':
                closed = True
                x, y = start_x, start_y
                continue
            if cmd not in 'MmLlHhVvCcQq':
                break
        elif not cmd or cmd in 'Zz':
            break  # numbers with no drawing command, or a stray number after Z
        rel = cmd.islower()
        op = cmd.upper()
        if op == 'M':
            values = take(2)
            if values is None:
                break
            if points:
                subpaths.append((points, closed))
                points, closed = [], False
            x, y = (x + values[0], y + values[1]) if rel else (values[0], values[1])
            start_x, start_y = x, y
            points.append((x, y))
            cmd = 'l' if rel else 'L'
        elif op == 'L':
            values = take(2)
            if values is None:
                break
            x, y = (x + values[0], y + values[1]) if rel else (values[0], values[1])
            points.append((x, y))
        elif op == 'H':
            values = take(1)
            if values is None:
                break
            x = x + values[0] if rel else values[0]
            points.append((x, y))
        elif op == 'V':
            values = take(1)
            if values is None:
                break
            y = y + values[0] if rel else values[0]
            points.append((x, y))
        elif op == 'C':
            values = take(6)
            if values is None:
                break
            p0 = (x, y)
            if rel:
                values = [value + (x if i % 2 == 0 else y) for i, value in enumerate(values)]
            p1, p2, p3 = (values[0], values[1]), (values[2], values[3]), (values[4], values[5])
            _sample_cubic(points, p0, p1, p2, p3, curve_steps)
            x, y = p3
        elif op == 'Q':
            values = take(4)
            if values is None:
                break
            p0 = (x, y)
            if rel:
                values = [value + (x if i % 2 == 0 else y) for i, value in enumerate(values)]
            p1, p2 = (values[0], values[1]), (values[2], values[3])
            _sample_quad(points, p0, p1, p2, curve_steps)
            x, y = p2
    if points:
        subpaths.append((points, closed))
    return subpaths


class _PageConverter:
    """Walks one SVG tree and records DeckCraft commands in document order."""

    def __init__(self, root: ET.Element, base_dir: Path | None) -> None:
        self.root = root
        self.base_dir = base_dir
        self.plan = PagePlan(size=(SLIDE_WIDTH, SLIDE_HEIGHT))
        self.defs = {
            child.get('id'): child
            for child in root.iter()
            if child.get('id') and _local(child.tag) in ('linearGradient', 'radialGradient', 'filter')
        }
        viewbox = [float(part) for part in re.split(r'[\s,]+', (root.get('viewBox') or '').strip()) if part]
        if len(viewbox) != 4:
            viewbox = [0.0, 0.0, _num(root.get('width'), SLIDE_WIDTH), _num(root.get('height'), SLIDE_HEIGHT)]
        self.vx, self.vy, self.vw, self.vh = viewbox
        if self.vw <= 0 or self.vh <= 0:
            raise ValueError('SVG viewBox must have a positive width and height')
        self.scale = SLIDE_WIDTH / self.vw
        self.plan.size = (SLIDE_WIDTH, round(self.vh * self.scale, 2))

    def _pt(self, x: float, y: float) -> list[float]:
        return [round((x - self.vx) * self.scale, 2), round((y - self.vy) * self.scale, 2)]

    def _box(self, x: float, y: float, width: float, height: float) -> list[float]:
        return [
            round((x - self.vx) * self.scale, 2),
            round((y - self.vy) * self.scale, 2),
            round(width * self.scale, 2),
            round(height * self.scale, 2),
        ]

    def _add(self, command: str, payload: dict[str, Any]) -> None:
        if command in _SHAPE_COMMANDS:
            self.plan.shape_commands.append(len(self.plan.commands))
        self.plan.commands.append((command, payload))

    def convert(self) -> PagePlan:
        root = _attrs(self.root)
        root_props = {key: value for key, value in root.items() if key in _INHERITED}
        alpha = _num(root.get('opacity'), 1.0)
        self._inline_formulas()
        for child in self.root:
            before = len(self.plan.shape_commands)
            self._walk_one(child, root_props, alpha)
            refs = tuple(range(before, len(self.plan.shape_commands)))
            if not refs:
                continue
            tag = _local(child.tag)
            if tag == 'g':
                group = self._shape_group(child, refs)
                if group is not None:
                    self.plan.groups.append(group)
            elif tag not in _NON_RENDERED:
                self.plan.primitives.append(ShapeGroup(child.get('id') or tag, refs))
        return self.plan

    def _shape_group(self, elem: ET.Element, refs: tuple[int, ...]) -> ShapeGroup | None:
        """Animatable top-level group: named, non-structural, chrome flagged like upstream."""
        elem_id = (elem.get('id') or '').strip()
        if not elem_id or elem.get('data-pptx-layer') is not None:
            return None
        role, placeholder = elem.get('data-pptx-role'), elem.get('data-pptx-placeholder')
        chrome = (
            is_static_page_frame(role, placeholder)
            if role is not None or placeholder is not None
            else is_chrome_id(elem_id)
        )
        return ShapeGroup(elem_id, refs, chrome)

    def _walk(self, elem: ET.Element, inherited: dict[str, str], alpha: float) -> None:
        for child in elem:
            self._walk_one(child, inherited, alpha)

    def _walk_one(self, child: ET.Element, inherited: dict[str, str], alpha: float) -> None:
        tag = _local(child.tag)
        if tag in _NON_RENDERED:
            return
        own = _attrs(child)
        props = {**inherited, **{key: value for key, value in own.items() if key in _INHERITED}}
        child_alpha = alpha * _num(own.get('opacity'), 1.0) if 'opacity' in own else alpha
        if tag in ('g', 'a', 'svg'):
            if tag == 'g' and self._native_object(child, props, child_alpha):
                return
            self._walk(child, props, child_alpha)
            return
        handler = getattr(self, f'_el_{tag}', None)
        if handler is None:
            return  # shortcut: unsupported elements (<use>, <mask>, ...) are skipped
        handler(child, own, props, child_alpha)

    def _paint(self, own: dict[str, str], props: dict[str, str], alpha: float, closed: bool) -> None:
        self._fill(own, props, alpha, closed)
        self._stroke(props)
        # shortcut: only a bare rotate(deg) maps; rotate(deg cx cy), translate and
        # scale are ignored (DeckCraft rotates about the shape centre); upgrade when
        # real pages position shapes through transforms.
        rotate = re.search(r'rotate\(\s*([-+\d.eE]+)', own.get('transform', ''))
        if rotate:
            self._add('shape.rotate', {'deg': round(float(rotate.group(1)), 2)})
        effects = self._effects(own.get('filter', ''))
        if effects:
            self._add('shape.effects', effects)

    def _fill(self, own: dict[str, str], props: dict[str, str], alpha: float, closed: bool) -> None:
        fill = props.get('fill')
        fill_alpha = alpha * _num(props.get('fill-opacity'), 1.0)
        payload: dict[str, Any] = {}
        if fill is None:
            if not closed:
                return
            payload['color'] = '#000000'
        elif fill.strip().lower() == 'none':
            self._add('shape.fill', {'none': True})
            return
        else:
            url = _URL_RE.match(fill.strip())
            if url:
                gradient = self._gradient(url.group(1))
                if gradient is None:
                    return
                payload['gradient'] = gradient
            else:
                color = _color(fill)
                if color is None:
                    return
                payload['color'] = color
        if fill_alpha < 1:
            payload['transparency'] = round(1 - fill_alpha, 3)
        self._add('shape.fill', payload)

    def _stroke(self, props: dict[str, str]) -> None:
        stroke = props.get('stroke')
        if not stroke or stroke.strip().lower() == 'none':
            return
        color = _color(stroke)
        if color is None:
            return
        payload: dict[str, Any] = {
            'color': color, 'width': round(_num(props.get('stroke-width'), 1.0) * self.scale, 2),
        }
        dash = (props.get('stroke-dasharray') or '').strip().lower()
        if dash and dash != 'none':
            payload['dash'] = 'dash'  # shortcut: dash lengths map to the nearest preset pattern
        self._add('shape.line', payload)

    def _gradient(self, gid: str) -> dict[str, Any] | None:
        elem = self.defs.get(gid)
        if elem is None:
            return None
        tag = _local(elem.tag)
        if tag not in ('linearGradient', 'radialGradient'):
            return None
        stops: list[list[Any]] = []
        for stop in elem:
            if _local(stop.tag) != 'stop':
                continue
            attrs = _attrs(stop)
            offset = (attrs.get('offset') or '0').strip()
            position = _num(offset.rstrip('%'), 0.0) / (100.0 if offset.endswith('%') else 1.0)
            color = _color(attrs.get('stop-color'))
            if color is None:
                continue
            stops.append([round(position, 3), color])
        if len(stops) < 2:
            return None
        spec: dict[str, Any] = {'stops': stops, 'kind': 'linear' if tag == 'linearGradient' else 'radial'}
        if tag == 'linearGradient':
            x1, y1 = _num(elem.get('x1'), 0.0), _num(elem.get('y1'), 0.0)
            x2, y2 = _num(elem.get('x2'), 1.0), _num(elem.get('y2'), 0.0)
            angle = round(math.degrees(math.atan2(y2 - y1, x2 - x1)), 1)
            if angle:
                spec['angle'] = angle
        return spec

    def _effects(self, filter_attr: str) -> dict[str, Any] | None:
        url = _URL_RE.match((filter_attr or '').strip())
        elem = self.defs.get(url.group(1)) if url else None
        if elem is None:
            return None
        for child in elem:
            if _local(child.tag) != 'feDropShadow':
                continue
            dx = _num(child.get('dx')) * self.scale
            dy = _num(child.get('dy')) * self.scale
            return {'shadow': {
                'color': _color(child.get('flood-color')) or '#000000',
                'blur': round(_num(child.get('stdDeviation')) * self.scale, 2),
                'dist': round(math.hypot(dx, dy), 2),
                'dir': round(math.degrees(math.atan2(dy, dx)) % 360, 1),
            }}
        return None  # shortcut: only feDropShadow maps to shape.effects

    def _native_object(self, elem: ET.Element, inherited: dict[str, str], alpha: float) -> bool:
        """Convert a marker group natively (chart, table) or as its formula preview; False keeps the fallback."""
        try:
            kind = native_replacement_kind(elem)
        except NativeMarkerAttributeError as exc:
            self.plan.warnings.append(f'{exc}; kept the fallback shapes')
            return False
        if kind == 'formula':
            self._formula(elem, inherited, alpha)
            return True
        if kind not in ('chart', 'table'):
            return False
        try:
            payload = _load_payload(elem, kind)
        except (RuntimeError, NativeMarkerAttributeError) as exc:
            self.plan.warnings.append(f'{kind} group: {exc}; kept the fallback shapes')
            return False
        bounds = self._native_bounds(elem, payload)
        if bounds is None:
            self.plan.warnings.append(
                f'{kind} group {elem.get("id") or "<unnamed>"}: no bounds; '
                'kept the fallback shapes'
            )
            return False
        if kind == 'chart':
            return self._native_chart(elem, payload, bounds)
        return self._native_table(elem, payload, bounds)

    def _native_bounds(self, elem, payload) -> tuple[float, float, float, float] | None:
        """Bounds from the payload, the marker attributes, data-pptx-bounds or the
        fallback geometry, in the same order upstream resolves them."""
        raw = {key: payload.get(key, elem.get(f'data-pptx-{key}')) for key in _BOX_KEYS}
        if all(raw[key] is not None for key in _BOX_KEYS):
            x, y, width, height = (_num(raw[key]) for key in _BOX_KEYS)
        else:
            parts = _NUMBER_RE.findall(elem.get('data-pptx-bounds') or '')
            if len(parts) == 4:
                x, y, width, height = (float(part) for part in parts)
            else:
                try:
                    inferred = _inferred_bounds(elem)
                except (RuntimeError, ValueError):
                    inferred = None
                if inferred is None:
                    return None
                x, y = inferred[0], inferred[1]
                width, height = inferred[2] - x, inferred[3] - y
        return (x, y, width, height) if width > 0 and height > 0 else None

    def _inline_formulas(self) -> None:
        """Report inline formula runs: DeckCraft has no OMML, the preview text is kept."""
        markers = [node for node in self.root.iter() if node.get(INLINE_FORMULA_ATTR) is not None]
        if not markers:
            return
        for error in inline_formula_marker_errors(self.root):
            self.plan.warnings.append(f'inline formula: {error}')
        self.plan.warnings.append(
            f'inline formula: DeckCraft has no OMML/equation command, '
            f'kept the preview text of {len(markers)} marker(s)'
        )

    def _formula(self, elem: ET.Element, inherited: dict[str, str], alpha: float) -> None:
        """Keep a block formula as its authored SVG preview: DeckCraft 0.20.0 has no OMML.

        Upstream ships the same preview as the fallback for non-PowerPoint clients, so
        the walk itself is unchanged; the marker is validated with upstream's contract,
        the preview text is checked against what was drawn, and a blank preview gets a
        readable one derived from the LaTeX instead of a silent hole on the slide.
        """
        label = elem.get('id') or '<unnamed>'
        start = len(self.plan.commands)
        self._walk(elem, inherited, alpha)
        payload: dict[str, Any] = {}
        notes: list[str] = []
        try:
            payload = _load_payload(elem, 'formula')
            validate_formula_payload(payload, preview=elem)
        except (RuntimeError, NativeMarkerAttributeError) as exc:
            notes.append(str(exc))
        if len(self.plan.commands) == start:
            text = _readable_formula_preview(payload.get('latex'))
            if text and self._draw_formula_text(elem, payload, text):
                notes.append('the preview is empty, drew the readable preview derived from the LaTeX')
            elif text:
                notes.append('the preview is empty and the marker has no bounds for a derived preview')
            else:
                notes.append('the preview is empty and no readable preview could be derived')
        drawn = ''.join(
            ''.join(str(body.get('text', '')).split())
            for command, body in self.plan.commands[start:] if command == 'insert.textBox'
        )
        # shortcut: only preview <text> is checked against the output; preview vector
        # geometry keeps the converter's general path/element gaps.
        for node in _rendered_text_nodes(elem):
            content = ''.join(''.join(node.itertext()).split())
            if content and content not in drawn:
                notes.append(f'preview text {content!r} was not converted')
        notes.append('DeckCraft has no OMML/equation command, kept the SVG preview shapes')
        self.plan.warnings.append(f'formula {label}: ' + '; '.join(notes))

    def _draw_formula_text(self, elem: ET.Element, payload: dict[str, Any], text: str) -> bool:
        """Draw a readable formula preview inside the marker bounds; False without a box."""
        bounds = self._native_bounds(elem, payload)
        if bounds is None:
            return False
        x, y, width, height = bounds
        size = _num(payload.get('font_size'), 28)
        measured = measure_text(text, size=size, family='Cambria Math', include_headroom=False)
        if measured > 0:
            # Same fit as upstream `Slide.formula`: keep the line inside the marker box.
            size = min(size, size * width / measured, height / _TEXT_LINE_EM)
        align = str(payload.get('align') or 'center').strip().lower()
        self._emit_text_line(text, {'left': x, 'right': x + width}.get(align, x + width / 2),
                             y + height / 2 + 0.25 * size, {
                                 'font-size': str(size),
                                 'text-anchor': {'left': 'start', 'right': 'end'}.get(align, 'middle'),
                                 'fill': str(payload.get('color') or '#000000'),
                                 'font-family': 'Cambria Math',
                             }, 1.0)
        return True

    def _native_chart(self, elem, payload, bounds) -> bool:
        label = payload.get('name') or elem.get('id') or '<unnamed>'
        raw_type = payload.get('type') or payload.get('chart_type') or ''
        try:
            chart_type, alias_grouping, _ = _chart_kind(payload)
            if chart_type in ('bar', 'column', 'line', 'area'):
                # Upstream aliases bare 'column'/'bar' to clustered, which hides a
                # `stacked: true` flag; without an explicit grouping the flag wins.
                explicit = payload.get('grouping') or payload.get('chart_grouping')
                alias = alias_grouping if explicit or not payload.get('stacked') else None
                grouping = _chart_grouping(chart_type, payload, alias)
            else:
                grouping = ''
        except RuntimeError as exc:
            self.plan.warnings.append(f'chart {label}: {exc}; kept the fallback shapes')
            return False
        deckcraft_type = _CHART_TYPES.get((chart_type, grouping))
        categories = payload.get('categories')
        if deckcraft_type is None or not isinstance(categories, list) or not categories:
            self.plan.warnings.append(
                f'chart {label}: type {raw_type!r} grouping {grouping!r} has no DeckCraft '
                'insert.chart mapping; kept the fallback shapes'
            )
            return False
        series = self._chart_series(label, payload.get('series'))
        if series is None:
            return False
        self._add('insert.chart', {
            'type': deckcraft_type,
            'rect': self._box(*bounds),
            'categories': categories,
            # shortcut: insert.chart already carries the data, so chart.data is not repeated;
            # emit chart.data when DeckCraft stops accepting series in insert.chart.
            'series': series,
        })
        bounded_title = self._chart_title_bounded(payload, label)
        options = self._chart_options(payload, label, bounded_title)
        if options:
            self._add('chart.options', options)
        self._emit_companions(payload, bounds, label, bounded_title)
        return True

    def _chart_series(self, label: str, raw: Any) -> list[dict[str, Any]] | None:
        """Numeric series for insert.chart, or None with a warning to keep the fallback."""
        if not isinstance(raw, list) or not raw or not all(isinstance(item, dict) for item in raw):
            self.plan.warnings.append(
                f'chart {label}: series must be a non-empty list of objects; '
                'kept the fallback shapes'
            )
            return None
        series = []
        for item in raw:
            values = item.get('values')
            if not isinstance(values, list) or not values:
                self.plan.warnings.append(
                    f'chart {label}: series {item.get("name")!r} has no values list; '
                    'kept the fallback shapes'
                )
                return None
            try:
                # DeckCraft 0.20.0 turns an unparsable value into an empty numCache and
                # still exits 0, so strings are coerced with upstream's own rule.
                normalized = [_chart_point_value(value) for value in values]
            except RuntimeError as exc:
                self.plan.warnings.append(f'chart {label}: {exc}; kept the fallback shapes')
                return None
            series.append({'name': item.get('name', ''), 'values': normalized})
        return series

    def _chart_options(self, payload, label: str = '', bounded_title: bool | None = None) -> dict[str, Any]:
        options: dict[str, Any] = {'title': None}
        title = payload.get('title')
        if isinstance(title, dict):
            # A titled object with an explicit box is a companion text box upstream, not c:title.
            if bounded_title is None:
                bounded_title = self._chart_title_bounded(payload, label)
            title = None if bounded_title else title.get('text')
        if isinstance(title, str) and title.strip():
            options['title'] = title
        options['legend'] = (
            _LEGEND_POSITIONS.get(str(payload.get('legend_position') or 'bottom').lower(), 'b')
            if payload.get('show_legend') else None
        )
        if payload.get('data_labels'):
            options['dataLabels'] = True
        axes = payload.get('axes')
        if isinstance(axes, dict):
            options['gridlines'] = any(
                axis.get('major_gridlines') for axis in axes.values() if isinstance(axis, dict)
            )
        style = payload.get('style') if isinstance(payload.get('style'), dict) else {}
        text_color = _color(style.get('text_color'))
        if text_color:
            options['textColor'] = text_color
        return options

    def _chart_title_bounded(self, payload: dict[str, Any], label: str = '') -> bool:
        try:
            return _chart_title_is_bounded(payload)
        except RuntimeError as exc:
            self.plan.warnings.append(f'chart {label}: {exc}; title stays the chart title')
            return False

    def _emit_companions(self, payload: dict[str, Any], bounds, label: str,
                         bounded_title: bool | None = None) -> None:
        """Emit bounded title, subtitle, caption, source and notes as text boxes.

        Entries without an explicit box go to upstream's default slot: the title over
        the chart frame, everything else below it, 18 px apart.
        shortcut: an unboxed companion is not matched back to its fallback <text> like
        upstream `_chart_companion_matches`; upgrade when pages drop the note box.
        """
        if bounded_title is None:
            bounded_title = self._chart_title_bounded(payload, label)
        entries = _chart_companion_entries(
            payload, include_title=bounded_title, include_subtitle=True,
        )
        style = payload.get('style') if isinstance(payload.get('style'), dict) else {}
        chart_x, chart_y, chart_width, chart_height = bounds
        below = 0
        for item in entries:
            role = str(item.get('role') or 'note')
            box = [chart_x, chart_y, chart_width, 28] if role == 'title' else [
                chart_x, chart_y + chart_height + 4 + 18 * below, chart_width, 16,
            ]
            if all(item.get(key) is not None for key in _BOX_KEYS):
                box = [_num(item[key]) for key in _BOX_KEYS]
            elif item.get('width') is not None:
                box[2] = _num(item['width'])
            elif any(item.get(key) is not None for key in ('x', 'y', 'height')):
                self.plan.warnings.append(
                    f'chart {label}: companion {role} {item.get("text")!r} needs '
                    'x/y/width/height together; placed in the default slot'
                )
            if role != 'title':
                below += 1
            self._emit_note(item, box, style)

    def _emit_note(self, note: dict[str, Any], box, style: dict[str, Any]) -> None:
        text = str(note.get('text') or '').strip()
        x, y, width, height = box
        if not text or width <= 0 or height <= 0:
            return
        size = note.get('font_size') or style.get('font_size')
        size_pt = round(_num(size) * self.scale, 2) if size else None
        faces = parse_font_family(str(note.get('font_family') or style.get('font_family') or ''))
        bold = bool(note.get('bold', note.get('role') == 'title'))
        align = _TABLE_ALIGN.get(str(note.get('align') or ('ctr' if note.get('role') == 'title' else '')))
        left = (x - self.vx) * self.scale
        box_width = width * self.scale
        if align in ('center', 'right'):
            # format.wrap=false shrinks the exported box to the measured text width from
            # its left edge, so a centred/right box must be shifted before the export.
            text_width = measure_text(
                text, size=size_pt or 18.0, family=faces['latin'] or 'Calibri',
                weight='bold' if bold else 'normal', include_headroom=False,
            )
            left += (box_width - text_width) / 2 if align == 'center' else box_width - text_width
        self._add('insert.textBox', {
            'rect': [
                round(left, 2), round((y - self.vy) * self.scale, 2),
                round(box_width, 2), round(height * self.scale, 2),
            ],
            'text': text,
        })
        self._add('format.margins', {'left': 0, 'top': 0, 'right': 0, 'bottom': 0})
        self._add('format.wrap', {'on': False})
        if size_pt:
            self._add('format.size', {'size': size_pt})
        if faces['latin']:
            self._add('format.font', {'family': faces['latin'], 'eastAsia': faces['ea']})
        color = _color(note.get('color'))
        if color:
            self._add('format.color', {'color': color})
        if bold:
            self._add('format.bold', {'on': True})
        if align:
            self._add('format.align', {'align': align})

    def _native_table(self, elem, payload, bounds) -> bool:
        label = payload.get('name') or elem.get('id') or '<unnamed>'
        try:
            payload = expand_semantic_table_payload(payload)
        except RuntimeError as exc:
            self.plan.warnings.append(f'table {label}: {exc}; kept the fallback shapes')
            return False
        columns = payload.get('columns') or []
        rows = payload.get('rows') or []
        grid = ([list(columns)] if columns else []) + [list(row) for row in rows]
        if not grid or not all(isinstance(row, list) for row in rows):
            self.plan.warnings.append(f'table {label}: no grid to convert; kept the fallback shapes')
            return False
        cols = max(len(row) for row in grid)
        try:
            header_rows = _table_header_rows(payload, len(grid))
        except RuntimeError as exc:
            self.plan.warnings.append(f'table {label}: {exc}; kept the fallback shapes')
            return False
        merges = self._table_merges(label, grid, cols)
        if merges is None:
            return False
        style = payload.get('style') if isinstance(payload.get('style'), dict) else {}
        x, y, width, height = bounds
        self._add('insert.table', {'rows': len(grid), 'cols': cols, 'rect': self._box(*bounds)})
        self._add('table.options', {
            'headerRow': header_rows >= 1,
            'bandedRows': bool(style.get('band_row', True)),
        })
        border_color = _color(style.get('border_color'))
        if border_color:
            self._add('table.borders', {
                'which': 'all', 'color': border_color,
                'width': round(_num(style.get('border_width'), 1.0) * self.scale, 2),
            })
        for span, expected, extent, command, index_key, value_key in (
            ('column_widths', cols, width, 'table.columnWidth', 'col', 'width'),
            ('row_heights', len(grid), height, 'table.rowHeight', 'row', 'height'),
        ):
            weights = payload.get(span)
            if not isinstance(weights, list) or len(weights) != expected:
                continue
            total = sum(_num(weight) for weight in weights)
            if total <= 0:
                continue
            for position, weight in enumerate(weights):
                measure = round(extent * self.scale * _num(weight) / total, 2)
                self._add(command, {index_key: position, value_key: measure})
        for row_index, col_index, row_span, col_span in merges:
            self._add('table.merge', {
                'from': [row_index, col_index],
                'to': [row_index + row_span - 1, col_index + col_span - 1],
            })
        texts = []
        for row_index, row in enumerate(grid):
            for col_index in range(cols):
                cell = row[col_index] if col_index < len(row) else None
                text = _cell_text(cell).strip()
                if text:
                    self._add('text.set', {'cell': [row_index, col_index], 'text': text})
                    texts.append((row_index, col_index, cell))
        if texts:
            self._emit_cell_formats(grid, cols, header_rows, style, texts)
        for row_index, row in enumerate(grid):
            for col_index in range(cols):
                cell = row[col_index] if col_index < len(row) else None
                if not isinstance(cell, dict):
                    continue
                fill = _color(cell.get('fill'))
                if fill:
                    self._add('table.cellFill', {'color': fill, 'cells': [[row_index, col_index]]})
                align = _TABLE_ALIGN.get(str(cell.get('align') or ''))
                anchor = cell.get('valign') or style.get('valign')
                if align or anchor:
                    payload: dict[str, Any] = {'cells': [[row_index, col_index]]}
                    if align:
                        payload['align'] = align
                    if anchor:
                        payload['anchor'] = anchor
                    self._add('table.cellAlign', payload)
        return True

    def _table_merges(self, label: str, grid, cols: int):
        """Validated (row, col, row_span, col_span) merges, or None to keep the fallback.

        DeckCraft rejects an out-of-grid or overlapping table.merge with exit code 1
        and loses the whole export, so the grid is checked before anything is emitted.
        """
        merges = []
        covered: set[tuple[int, int]] = set()
        for row_index, row in enumerate(grid):
            for col_index, cell in enumerate(row):
                if not isinstance(cell, dict):
                    continue
                row_span = int(_num(cell.get('row_span'), 1))
                col_span = int(_num(cell.get('col_span'), 1))
                if row_span == 1 and col_span == 1:
                    continue
                last_row, last_col = row_index + row_span - 1, col_index + col_span - 1
                cells = {
                    (r, c)
                    for r in range(row_index, row_index + max(row_span, 0))
                    for c in range(col_index, col_index + max(col_span, 0))
                }
                reason = ''
                if row_span < 1 or col_span < 1 or last_row >= len(grid) or last_col >= cols:
                    reason = f'has an out-of-grid span in the {len(grid)}x{cols} grid'
                elif cells & covered:
                    reason = 'overlaps another merge'
                if reason:
                    self.plan.warnings.append(
                        f'table {label}: merge [{row_index},{col_index}] -> '
                        f'[{last_row},{last_col}] {reason}; kept the fallback shapes'
                    )
                    return None
                covered |= cells
                merges.append((row_index, col_index, row_span, col_span))
        return merges

    def _emit_cell_formats(self, grid, cols: int, header_rows: int, style, texts) -> None:
        """Font once, one size per header/body band, then per-cell overrides.

        DeckCraft applies `format.*` to the current selection or, without one, to every
        cell already written (the last value wins), so each format is preceded by the
        `table.selectCells` range it belongs to.
        """
        faces = parse_font_family(str(style.get('font_family') or ''))
        if faces['latin']:
            self._add('table.selectCells', {'from': [0, 0], 'to': [len(grid) - 1, cols - 1]})
            self._add('format.font', {'family': faces['latin'], 'eastAsia': faces['ea']})
        header_size = style.get('header_font_size') or style.get('font_size')
        body_size = style.get('font_size')
        bands = []
        if header_rows > 0:
            bands.append([0, min(header_rows, len(grid)) - 1, header_size])
        if header_rows < len(grid):
            bands.append([header_rows, len(grid) - 1, body_size])
        if len(bands) == 2 and bands[0][2] == bands[1][2]:
            bands = [[0, len(grid) - 1, bands[0][2]]]
        for first, last, size in bands:
            if not size:
                continue
            self._add('table.selectCells', {'from': [first, 0], 'to': [last, cols - 1]})
            self._add('format.size', {'size': round(_num(size) * self.scale, 2)})
        for row_index, col_index, cell in texts:
            band_size = header_size if row_index < header_rows else body_size
            cell_size = cell.get('font_size') if isinstance(cell, dict) else None
            bold = isinstance(cell, dict) and cell.get('bold') is True
            color = _color(cell.get('color')) if isinstance(cell, dict) else None
            override_size = bool(cell_size) and _num(cell_size) != _num(band_size)
            if not (override_size or bold or color):
                continue
            self._add('table.selectCells', {'from': [row_index, col_index], 'to': [row_index, col_index]})
            if override_size:
                self._add('format.size', {'size': round(_num(cell_size) * self.scale, 2)})
            if bold:
                self._add('format.bold', {'on': True})
            if color:
                self._add('format.color', {'color': color})

    def _el_rect(self, elem, own, props, alpha) -> None:
        width, height = _num(own.get('width')), _num(own.get('height'))
        if width <= 0 or height <= 0:
            return
        rounded = _num(own.get('rx'), _num(own.get('ry')))
        self._add('shape.insert', {
            'preset': 'roundRect' if rounded > 0 else 'rect',
            'rect': self._box(_num(own.get('x')), _num(own.get('y')), width, height),
        })
        if rounded > 0:
            # OOXML roundRect adj: 1/100000 of the short side, capped at half of it.
            adjust = min(50000, round(rounded / min(width, height) * 100000))
            self._add('shape.adjust', {'index': 0, 'value': adjust})
        self._paint(own, props, alpha, closed=True)

    def _emit_ellipse(self, own, props, alpha, cx: float, cy: float, rx: float, ry: float) -> None:
        if rx <= 0 or ry <= 0:
            return
        self._add('shape.insert', {'preset': 'ellipse', 'rect': self._box(cx - rx, cy - ry, rx * 2, ry * 2)})
        self._paint(own, props, alpha, closed=True)

    def _el_circle(self, elem, own, props, alpha) -> None:
        radius = _num(own.get('r'))
        self._emit_ellipse(own, props, alpha, _num(own.get('cx')), _num(own.get('cy')), radius, radius)

    def _el_ellipse(self, elem, own, props, alpha) -> None:
        self._emit_ellipse(
            own, props, alpha, _num(own.get('cx')), _num(own.get('cy')),
            _num(own.get('rx')), _num(own.get('ry')),
        )

    def _el_line(self, elem, own, props, alpha) -> None:
        self._add('shape.freeform', {
            'points': [
                self._pt(_num(own.get('x1')), _num(own.get('y1'))),
                self._pt(_num(own.get('x2')), _num(own.get('y2'))),
            ],
            'closed': False,
        })
        self._paint(own, props, alpha, closed=False)

    def _emit_points(self, raw: str, closed: bool, own, props, alpha) -> None:
        numbers = [float(token) for token in _NUMBER_RE.findall(raw or '')]
        points = [self._pt(numbers[i], numbers[i + 1]) for i in range(0, len(numbers) - 1, 2)]
        if len(points) < 2:
            return
        self._add('shape.freeform', {'points': points, 'closed': closed})
        self._paint(own, props, alpha, closed=closed)

    def _el_polygon(self, elem, own, props, alpha) -> None:
        self._emit_points(own.get('points', ''), True, own, props, alpha)

    def _el_polyline(self, elem, own, props, alpha) -> None:
        self._emit_points(own.get('points', ''), False, own, props, alpha)

    def _el_path(self, elem, own, props, alpha) -> None:
        for points, closed in _flatten_path(own.get('d', '')):
            if len(points) < 2:
                continue
            self._add('shape.freeform', {
                'points': [self._pt(x, y) for x, y in points], 'closed': closed,
            })
            self._paint(own, props, alpha, closed=closed)

    def _text_lines(self, elem: ET.Element, own: dict[str, str], props: dict[str, str]):
        """Split a <text> element into rendered lines (tspan x/y/dy and own style)."""
        cursor_y = _num(own.get('y'))
        line_x, line_y = _num(own.get('x')), cursor_y
        line_props = props
        parts = [elem.text] if elem.text else []
        lines: list[tuple[list[str], float, float, dict[str, str]]] = []
        for child in elem:
            if _local(child.tag) != 'tspan':
                continue
            child_own = _attrs(child)
            child_props = {**props, **{key: value for key, value in child_own.items() if key in _INHERITED}}
            next_x = _num(child_own['x']) if 'x' in child_own else None
            next_y = _num(child_own['y']) if 'y' in child_own else cursor_y + _num(child_own.get('dy'))
            # shortcut: a tspan without x continues the previous line's column, not
            # the glyph cursor; upgrade if hand-authored pages rely on inline flow.
            if next_y != line_y or (next_x is not None and next_x != line_x):
                lines.append((parts, line_x, line_y, line_props))
                parts = []
                line_x = next_x if next_x is not None else line_x
                line_props = child_props
            elif not parts and next_x is not None:
                line_x = next_x
                line_props = child_props
            line_y = next_y
            cursor_y = next_y
            content = ''.join(child.itertext())
            if not content.strip() and child.get(INLINE_FORMULA_ATTR) is not None:
                # An inline marker without preview text would leave a hole where the math was:
                # draw the readable preview derived from its LaTeX instead.
                content = _readable_formula_preview(child.get(INLINE_FORMULA_ATTR), inline=True)
                if content:
                    self.plan.warnings.append(
                        f'inline formula: <tspan> preview text is empty, drew the readable '
                        f'preview derived from the LaTeX {content!r}'
                    )
            parts.append(content)
            if child.tail:
                parts.append(child.tail)
        lines.append((parts, line_x, line_y, line_props))
        for line_parts, x, y, line_styles in lines:
            content = ' '.join(''.join(line_parts).split())
            if content:
                yield content, x, y, line_styles

    def _el_text(self, elem, own, props, alpha) -> None:
        for content, x, y, line_props in self._text_lines(elem, own, props):
            self._emit_text_line(content, x, y, line_props, alpha)

    def _emit_text_line(self, content: str, x: float, y: float, props: dict[str, str], alpha: float) -> None:
        size = _num(props.get('font-size'), 16.0)
        size_pt = round(size * self.scale, 2)
        anchor = props.get('text-anchor', 'start')
        faces = parse_font_family(props.get('font-family') or '')
        family = faces['latin']
        weight = (props.get('font-weight') or '').strip().lower()
        bold = weight in ('bold', 'bolder') or (weight.isdigit() and int(weight) >= 600)
        # SVG text never wraps, so the box is the measured advance: DeckCraft shrinks
        # a wrap=none box to the real text width, keeping its left edge.
        width = measure_text(
            content, size=size_pt, family=family or 'Calibri',
            weight='bold' if bold else 'normal', include_headroom=False,
        )
        left = (x - self.vx) * self.scale - (
            width / 2 if anchor == 'middle' else width if anchor == 'end' else 0.0
        )
        self._add('insert.textBox', {
            'rect': [
                round(left, 2), round((y - self.vy - size * _TEXT_ASCENT_EM) * self.scale, 2),
                round(width, 2), round(size * self.scale * _TEXT_LINE_EM, 2),
            ],
            'text': content,
        })
        self._add('format.margins', {'left': 0, 'top': 0, 'right': 0, 'bottom': 0})
        self._add('format.wrap', {'on': False})
        self._add('format.size', {'size': size_pt})
        self._add('format.font', {'family': family, 'eastAsia': faces['ea']})
        color = _color(props.get('fill'))
        if color:
            self._add('format.color', {'color': color})
        if bold:
            self._add('format.bold', {'on': True})
        if (props.get('font-style') or '').strip().lower() == 'italic':
            self._add('format.italic', {'on': True})
        if anchor in ('middle', 'end'):
            self._add('format.align', {'align': 'center' if anchor == 'middle' else 'right'})
        text_alpha = alpha * _num(props.get('fill-opacity'), 1.0)
        if text_alpha < 1:
            self._add('format.textTransparency', {'value': round(1 - text_alpha, 3)})

    def _el_image(self, elem, own, props, alpha) -> None:
        href = (own.get('href') or '').strip()
        data = href.split(',', 1)[-1] if href.startswith('data:') else ''
        if not data and href:
            path = Path(href) if re.match(r'^[A-Za-z]:[/\\]', href) else (self.base_dir or Path('.')) / href
            try:
                data = base64.b64encode(path.read_bytes()).decode('ascii')
            except OSError:
                return
        width, height = _num(own.get('width')), _num(own.get('height'))
        if not data or width <= 0 or height <= 0:
            return
        self._add('insert.picture', {
            'data': data, 'rect': self._box(_num(own.get('x')), _num(own.get('y')), width, height),
        })


def _line(command: str, payload: dict[str, Any]) -> str:
    return f'{command}={json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}'


def convert_svg(svg_text: str, base_dir: Path | None = None) -> PagePlan:
    """Convert one SVG page into a slide size and its DeckCraft commands."""
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError as exc:
        raise ValueError(f'cannot parse SVG: {exc}') from exc
    if _local(root.tag) != 'svg':
        raise ValueError('root element is not <svg>')
    return _PageConverter(root, base_dir).convert()


def _warn(page_name: str, message: str, warnings: list[str] | None,
          seen: set[str] | None = None) -> None:
    if seen is not None:
        if message in seen:
            return
        seen.add(message)
    print(f'Warning: deckcraft converter, {page_name}: {message}', file=sys.stderr)
    if warnings is not None:
        warnings.append(f'{page_name}: {message}')


@dataclass
class CommandScript:
    """DeckCraft command lines plus animation rows waiting for their shape ids."""

    lines: list[str]
    # global shape ref -> line index of the command that creates the shape
    shape_lines: list[int] = field(default_factory=list)
    # (insert line, page name, rows); each row's refs are global shape refs
    animations: list[tuple[int, str, list[AnimationRequest]]] = field(default_factory=list)

    def render(self, shape_ids: dict[int, int] | None = None,
               warnings: list[str] | None = None) -> str:
        """Render the command text; with shape ids, insert the animation.add lines."""
        lines = list(self.lines)
        if shape_ids is not None:
            for position, page_name, rows in reversed(self.animations):
                additions: list[str] = []
                for row in rows:
                    ids = [shape_ids[ref] for ref in row.refs if ref in shape_ids]
                    if not ids:
                        if warnings is not None:
                            warnings.append(f'{page_name}: animation skipped, DeckCraft shape id unknown')
                        continue
                    if len(ids) < len(row.refs) and warnings is not None:
                        warnings.append(
                            f'{page_name}: animation row lost {len(row.refs) - len(ids)} shape(s) '
                            'with no DeckCraft shape id',
                        )
                    additions.append(_line('animation.add', {**row.payload, 'ids': [ids[0]]}))
                    for shape_id in ids[1:]:
                        # Extra shapes of one SVG group join the group's animation step.
                        additions.append(_line('animation.add', {
                            **row.payload, 'start': 'withPrevious', 'ids': [shape_id],
                        }))
                lines[position:position] = additions
        return '\n'.join(lines) + '\n'


def build_script(pages: list[Path], warnings: list[str] | None = None,
                 motion: Any = None, narration: Any = None) -> CommandScript:
    """Convert the SVG pages into DeckCraft commands plus the pending motion rows.

    `narration` (`svg_to_deckcraft.narration.NarrationSettings`) appends each page's
    `insert.audio` / `media.options` / narration `transition.timing` after its shapes
    and `transition.set`, so a narrated page's advance time wins over `--auto-advance`.
    """
    lines: list[str] = []
    shape_lines: list[int] = []
    animations: list[tuple[int, str, list[AnimationRequest]]] = []
    seen_warnings: set[str] = set()
    rng: random.Random | None = None
    offset = 0
    if motion is not None:
        seed = json.dumps({
            'animation': motion.animation,
            'config': motion.config,
            'slides': [page.name for page in pages],
        }, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        rng = random.Random(seed)
    for index, page in enumerate(pages):
        plan = convert_svg(page.read_text(encoding='utf-8'), page.parent)
        for warning in plan.warnings:
            _warn(page.name, warning, warnings, seen_warnings)
        if index == 0:
            opening: dict[str, Any] = {'blank': True}
            if abs(plan.size[1] - SLIDE_HEIGHT) > 0.01:
                opening['size'] = list(plan.size)
            lines.append(_line('file.new', opening))
            if motion is not None:
                lines.extend(_line(command, payload) for command, payload in motion.deck_commands)
        lines.append(_line('slide.new', {'layout': 'blank'}))
        base = len(lines)
        shape_base = len(shape_lines)
        shape_lines.extend(base + command_index for command_index in plan.shape_commands)
        lines.extend(_line(command, payload) for command, payload in plan.commands)
        transition_ms = 0
        if motion is not None:
            slide, offset = slide_motion(motion, page.stem, plan, rng, offset)
            for warning in slide.warnings:
                _warn(page.name, warning, warnings, seen_warnings)
            lines.extend(_line(command, payload) for command, payload in slide.commands)
            transition_ms = next((
                payload.get('duration', 0)
                for command, payload in slide.commands if command == 'transition.set'
            ), 0)
        if narration is not None:
            audio = slide_narration(narration, page.stem, transition_ms)
            for warning in audio.warnings:
                _warn(page.name, warning, warnings, seen_warnings)
            lines.extend(_line(command, payload) for command, payload in audio.commands)
        if motion is not None and slide.animations:
            animations.append((len(lines), page.name, [
                AnimationRequest(row.payload, tuple(shape_base + ref for ref in row.refs))
                for row in slide.animations
            ]))
    return CommandScript(lines, shape_lines, animations)


def shape_ids_from_answers(output: str, command_count: int,
                           shape_lines: list[int]) -> dict[int, int] | None:
    """Map shape refs to DeckCraft ids from a `deckcraft-cli run --print` transcript.

    Answers are the `command → json` lines; any other stdout line (banner, progress)
    is ignored, and a malformed answer line fails the whole probe.
    """
    answers: list[Any] = []
    for line in output.splitlines():
        _, separator, tail = line.partition(' → ')
        if not separator:
            continue
        try:
            answers.append(json.loads(tail))
        except ValueError:
            return None
    if len(answers) != command_count:
        return None
    ids: dict[int, int] = {}
    for ref, line_index in enumerate(shape_lines):
        answer = answers[line_index]
        if isinstance(answer, dict) and isinstance(answer.get('id'), int):
            ids[ref] = answer['id']
    return ids or None


def command_file_text(pages: list[Path], warnings: list[str] | None = None,
                      motion: Any = None, shape_ids: dict[int, int] | None = None) -> str:
    """Build the `deckcraft-cli run --cmd-file` text for the given SVG page files.

    Converter warnings go to stderr and, when `warnings` is given, are appended there
    as `<page>: <message>` so the caller can persist them next to the command file.
    `motion` adds `transition.*` commands; `shape_ids` (resolved from a `--print`
    probe run) adds the `animation.add` commands.
    """
    return build_script(pages, warnings, motion).render(shape_ids, warnings)
