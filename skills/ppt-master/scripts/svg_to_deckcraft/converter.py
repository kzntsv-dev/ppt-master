#!/usr/bin/env python3
"""
PPT Master - SVG to DeckCraft Command Converter

Converts one authored SVG page (subset of SVG) into DeckCraft `run` commands
(`id={json}` lines for `deckcraft-cli run --cmd-file`). The mapping table lives
in docs/deckcraft-backend.md. Primitives only: shapes, text, images, fills and
gradients, strokes, effects, rotation; charts and tables are a later task.

Usage:
    Imported by `svg_to_deckcraft.export_deckcraft`; not a standalone CLI.

Examples:
    from svg_to_deckcraft.converter import command_file_text, convert_svg
    plan = convert_svg(Path("projects/demo/svg_output/p01.svg").read_text(encoding="utf-8"))
    text = command_file_text([Path("projects/demo/svg_output/p01.svg")])

Dependencies:
    None (only uses standard library)
"""

from __future__ import annotations

import base64
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

SLIDE_WIDTH = 960.0
SLIDE_HEIGHT = 540.0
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


@dataclass
class PagePlan:
    """Slide size in points plus the DeckCraft commands for one SVG page."""

    size: tuple[float, float]
    commands: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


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


def _flatten_path(d: str, curve_steps: int = 8) -> tuple[list[tuple[float, float]], bool]:
    """Flatten M/L/H/V/C/Q/Z path data to a point list (curves are sampled).

    shortcut: A/S/T arc/smooth commands stop the parse (points so far are kept);
    upgrade when real pages rely on them.
    """
    tokens = _PATH_TOKEN_RE.findall(d or '')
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
        if tokens[index][0].isalpha():
            cmd = tokens[index]
            index += 1
            if cmd in 'Zz':
                closed = True
                x, y = start_x, start_y
                continue
            if cmd not in 'MmLlHhVvCcQq':
                break
        if not cmd:
            break
        rel = cmd.islower()
        op = cmd.upper()
        if op == 'M':
            values = take(2)
            if values is None:
                break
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
    return points, closed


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
        self.plan.commands.append((command, payload))

    def convert(self) -> PagePlan:
        self._walk(self.root, {}, 1.0)
        return self.plan

    def _walk(self, elem: ET.Element, inherited: dict[str, str], alpha: float) -> None:
        for child in elem:
            tag = _local(child.tag)
            if tag in _NON_RENDERED:
                continue
            own = _attrs(child)
            props = {**inherited, **{key: value for key, value in own.items() if key in _INHERITED}}
            child_alpha = alpha * _num(own.get('opacity'), 1.0) if 'opacity' in own else alpha
            if tag in ('g', 'a', 'svg'):
                self._walk(child, props, child_alpha)
                continue
            handler = getattr(self, f'_el_{tag}', None)
            if handler is None:
                continue  # shortcut: unsupported elements (<use>, <mask>, ...) are skipped
            handler(child, own, props, child_alpha)

    def _paint(self, own: dict[str, str], props: dict[str, str], alpha: float, closed: bool) -> None:
        self._fill(own, props, alpha, closed)
        self._stroke(props)
        rotate = re.search(r'rotate\(\s*([-+\d.eE]+)', own.get('transform', ''))
        if rotate:
            self._add('shape.rotate', {'deg': round(float(rotate.group(1)), 2)})
        effects = self._effects(own.get('filter', ''))
        if effects:
            self._add('shape.effects', effects)

    def _fill(self, own: dict[str, str], props: dict[str, str], alpha: float, closed: bool) -> None:
        fill = props.get('fill')
        fill_alpha = alpha * _num(own.get('fill-opacity'), 1.0)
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

    def _el_rect(self, elem, own, props, alpha) -> None:
        width, height = _num(own.get('width')), _num(own.get('height'))
        if width <= 0 or height <= 0:
            return
        rounded = _num(own.get('rx'), _num(own.get('ry')))
        self._add('shape.insert', {
            'preset': 'roundRect' if rounded > 0 else 'rect',
            'rect': self._box(_num(own.get('x')), _num(own.get('y')), width, height),
        })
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
        points, closed = _flatten_path(own.get('d', ''))
        if len(points) < 2:
            return
        self._add('shape.freeform', {
            'points': [self._pt(x, y) for x, y in points], 'closed': closed,
        })
        self._paint(own, props, alpha, closed=closed)

    def _el_text(self, elem, own, props, alpha) -> None:
        content = ' '.join(''.join(elem.itertext()).split())
        if not content:
            return
        x, y = _num(own.get('x')), _num(own.get('y'))
        size = _num(props.get('font-size'), 16.0)
        anchor = props.get('text-anchor', 'start')
        # shortcut: no text measurement — average glyph advance is approximated
        width = max(size, len(content) * size * 0.6)
        left = x - (width / 2 if anchor == 'middle' else width if anchor == 'end' else 0.0)
        self._add('insert.textBox', {
            'rect': self._box(left, y - size * 0.8, width, size * 1.2), 'text': content,
        })
        self._add('format.margins', {'left': 0, 'top': 0, 'right': 0, 'bottom': 0})
        self._add('format.wrap', {'on': False})
        self._add('format.size', {'size': round(size * self.scale, 2)})
        family = props.get('font-family')
        if family:
            self._add('format.font', {'family': family.split(',')[0].strip().strip('"\'')})
        color = _color(props.get('fill'))
        if color:
            self._add('format.color', {'color': color})
        weight = (props.get('font-weight') or '').strip().lower()
        if weight in ('bold', 'bolder') or (weight.isdigit() and int(weight) >= 600):
            self._add('format.bold', {'on': True})
        if (props.get('font-style') or '').strip().lower() == 'italic':
            self._add('format.italic', {'on': True})
        if anchor in ('middle', 'end'):
            self._add('format.align', {'align': 'center' if anchor == 'middle' else 'right'})
        text_alpha = alpha * _num(own.get('fill-opacity'), 1.0)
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


def command_file_text(pages: list[Path]) -> str:
    """Build the `deckcraft-cli run --cmd-file` text for the given SVG page files."""
    lines: list[str] = []
    for index, page in enumerate(pages):
        plan = convert_svg(page.read_text(encoding='utf-8'), page.parent)
        if index == 0:
            opening: dict[str, Any] = {'blank': True}
            if abs(plan.size[1] - SLIDE_HEIGHT) > 0.01:
                opening['size'] = list(plan.size)
            lines.append(_line('file.new', opening))
        lines.append(_line('slide.new', {'layout': 'blank'}))
        lines.extend(_line(command, payload) for command, payload in plan.commands)
    return '\n'.join(lines) + '\n'
