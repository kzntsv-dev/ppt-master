# DeckCraft backend — dual export target (PPTX + DeckCraft)

Status: design note (fork `kzntsv-dev/ppt-master`, 2026-12-24).

## Goal

Keep the upstream pipeline exactly as it is (layout engine, text measurement, diagram
generators, narration, SRT), and make the **final output stage** pluggable:

- `--backend pptx` (default, unchanged): SVG → native DrawingML PPTX, byte-for-byte the
  upstream behaviour.
- `--backend deckcraft`: SVG → DeckCraft command script → `.deckcraft` → `.pptx`
  (`deckcraft-cli run --cmd-file … --save … --export …`).

Both backends are first-class. PowerPoint stays supported; DeckCraft is added, not
substituted.

## Why

- DeckCraft is free, headless (`deckcraft-cli`, 331 commands) and agent-driven, with a
  registry that already covers the objects this pipeline emits.
- One source of truth for the slide model: the same `.deckcraft` file can be re-opened,
  edited and re-exported without PowerPoint.
- Sound and timing are native in both targets: per-slide audio, autoplay, across-slides,
  auto-advance — verified on DeckCraft 0.20.0 (embedded `ppt/media/*`, `p:audio`,
  `advTm`).

## Seam

`skills/ppt-master/scripts/svg_to_pptx/pptx_package/cli.py::main` is the single entry
point (`svg_to_pptx.py` is a thin wrapper). Done in task:5931 as a transitional seam:

1. `--backend {pptx,deckcraft}` (default `pptx`).
2. `--backend deckcraft` dispatches to `svg_to_deckcraft.export_deckcraft(project_path,
   options) -> int` right after the flag-combination checks, before the upstream
   project validation. The stub reports not-implemented and exits with code 1.
3. Target interface (task:5932): move the dispatch behind the upstream validation
   and pass the resolved SVG pages — `export(svg_pages, project_ctx) -> artifacts`
   (`pptx` → existing `create_pptx_with_native_svg`, `deckcraft` → new package
   `svg_to_deckcraft/`, sibling of `svg_to_pptx/`).
4. Nothing upstream reads `--backend`: SVG quality gates, notes, animation config and
   delivery checks are backend-agnostic.

## Mapping: SVG → DeckCraft commands

Status of the SVG → command converter (`skills/ppt-master/scripts/svg_to_deckcraft/`,
MVP from task:5932). `done` = emitted today; `gap` = not emitted, see the gap list below.

| SVG / pipeline feature | DeckCraft command | Converter status |
|---|---|---|
| `<rect>`, `<circle>`, `<ellipse>`, `<line>`, `<polygon>`, `<polyline>`, `<path>` | `shape.insert` (presets), `shape.freeform` (points) | done; one `shape.freeform` per subpath; `rx`/`ry` → `shape.adjust` (`adj` = rx / short side) |
| `<text>`, `<tspan>` | `insert.textBox` + `format.*` (size, font, colour, bold, italic, align, transparency) | done; one text box per tspan line (tspan `x`/`y`/`dy`, own font-size/weight/fill), width from `text_measure.measure_text`, `wrap=false`, top = baseline − 0.9 em |
| `<image>` (data URI or project file) | `insert.picture` (`data` base64) | done |
| fills: solid, `fill-opacity`, `opacity` | `shape.fill {color, transparency}` | done; inherited from `<g>` and the root `<svg>` |
| fills: linear/radial gradient | `shape.fill {gradient}` | done (stops, angle for linear); `stop-opacity` and `xlink:href`-inherited stops: gap |
| stroke, `stroke-dasharray` | `shape.line` | done (dash maps to the nearest preset); `stroke-opacity`: gap |
| rotation | `shape.rotate {deg}` | done for bare `rotate(deg)`; `rotate(deg cx cy)`, `translate`, `scale` and `<g transform>`: gap |
| shadows | `shape.effects {shadow}` | done for `feDropShadow` only; every other filter: gap |
| transparency | `shape.fill` alpha, `format.textTransparency` | done |
| `clipPath`, `mask`, `<use>`, `<marker>`, `<symbol>` | — | gap (skipped) |
| `fill="none"` / gradient stroke on `<text>` | — | gap (text takes the default colour) |
| groups / z-order | `arrange.group`, `arrange.reorder`, `arrange.bringToFront` | later task (document order is kept as authored) |
| native chart slots | `insert.chart` + `chart.options` (title, legend, dataLabels, gridlines, textColor) + companion `insert.textBox` for metadata `notes` | done for `column`/`bar` (clustered, stacked), `area` (standard, stacked), `line` (standard), `pie`, `doughnut`, `radar`; data goes in `insert.chart` itself (`chart.data` not repeated); other types/groupings: **gap** — warning, fallback shapes kept |
| native table slots | `insert.table` + `table.options` (header row, banding) + `table.borders` + `table.columnWidth`/`table.rowHeight` (from `column_widths`/`row_heights`) + `table.merge` (`row_span`/`col_span`) + `text.set {cell}` with `format.*` per cell | done for `ppt-master.semantic-table.v2` (defaults/cell styles expanded by `semantic_table.expand_semantic_table_payload`); table-wide colour/padding style fields: gap |
| formulas (OMML) | — | **gap** — no equation command in DeckCraft 0.20.0; render to picture or text |
| animations (entrance/emphasis/path/exit) | `animation.add` (OOXML path strings accepted) | later task |
| slide transitions | `transition.set` (gallery: morph, fade, push, wipe, …) | later task |
| speaker notes | `slide.notes` | later task |
| narration audio | `insert.audio` + `media.options` (autoplay, acrossSlides, trim, fade) + `transition.timing {after}` | later task |
| template / master | `design.browseTheme` (.pptx/.potx/.thmx), `design.theme`, `design.colors` | later task |
| slide number / date | `insert.slideNumber`, `insert.dateTime` | later task |

### Converter surface

- `svg_to_pptx.py PROJECT --backend deckcraft [-s/--source DIR] [-o OUT.pptx]`: `-s`
  resolves through `svg_to_pptx.pptx_package.discovery.find_svg_files` with
  `allow_fallback=False` (`output` → `svg_output`, `final` → `svg_final`, or any
  project-relative directory name). Default is `output`; there is **no** silent
  `svg_output` → `svg_final` fallback — pass `-s final` explicitly.
- The intermediate command script is written for debugging to
  `PROJECT/validation/<output stem>.commands.txt`, never next to the deliverable.

## Gaps and how they are closed

- **No SVG import in DeckCraft** → this converter is the import path.
- **No equation/OMML commands** → formulas become pictures (upstream already has a
  formula→SVG renderer) or plain text. Open question for upstream parity.
- **No MP4 export** → PNG frames (`render --all`, transitions via
  `render-transition`) + `ffmpeg` + mixed audio. The PowerPoint native encoder stays
  the fallback for the `pptx` backend.
- **Path parsing stops on `A`/`S`/`T`** (arcs, smooth curves): points parsed so far are
  kept. Close when authored pages use them.
- **Transforms**: `translate`, `scale`, `matrix`, `rotate(deg cx cy)` and transforms on
  `<g>` are ignored; DeckCraft rotates about the shape centre only (`shape.rotate` has
  no pivot). Close in the converter by baking the transform into coordinates.
- **Inline style runs**: a `<tspan>` on the same line as its parent text collapses to
  that line's first style (no per-run formatting commands emitted yet).
- **tspan without `x`**: continues the previous line's column, not the glyph cursor.
- **Paint gaps**: `stroke-opacity`, `stop-opacity`, gradient `xlink:href` inheritance,
  `fill="none"` on `<text>`, filters other than `feDropShadow`, `clipPath`/`mask`/
  `<use>`/`<marker>` are not converted. `shape.line` has no transparency field, so
  `stroke-opacity` needs either a layering trick or a DeckCraft feature request.
- **Multi-subpath paths**: each subpath becomes its own `shape.freeform`, so an
  `evenodd` donut (outer + inner ring) fills solid; `fill-rule` is not carried over.
- **Elliptical corners**: `roundRect` carries a single adjustment value, so `rx != ry`
  collapses to one radius.
- **Nested `<tspan>` with `dy`** is flattened into its parent line; sibling `<tspan>`s
  on the same baseline merge into one text box (style of the first one).
- **CJK typeface**: `format.font` carries `family` (latin) plus `eastAsia`, both derived
  by `parse_font_family` from the SVG `font-family` stack; text is measured on the
  latin face. The converter has no deck language context, so `parse_font_family` is
  called without `language`: a Japanese deck whose stack names no CJK face gets the
  Chinese default `Microsoft YaHei` instead of the Japanese EA default.
- **Chart types without a DeckCraft mapping**: `treemap`, `waterfall`, `funnel`,
  `histogram`, `sunburst`, `boxWhisker`, `pareto` (ChartEx payload shapes: category
  levels + root `values`, no `series[]`), `scatter`/`bubble`, `combo`, `stock`,
  `radarMarkers`/`radarFilled`, `percentStacked*` groupings and `line` stacked. DeckCraft
  0.20.0 accepts an unknown `insert.chart` type name silently (it becomes a clustered
  column), so the converter keeps its own type map and, for any type outside it, prints
  a warning and draws the group's SVG fallback shapes unchanged — no content is lost.
- **Chart options not mapped**: `style.colors` (DeckCraft `chart.options palette` accepted
  the payload list but wrote no colour into `chart1.xml`, so series keep the theme
  accents), `plot_area`/manual layout, axis `minimum`/`maximum`/`major_unit`/`position`
  (DeckCraft auto-fits), `show_value_axis_labels: false`, `gap_width`/`overlap`,
  `line_style`/`marker_size`, `point_colors`, `style.chart_area_fill`/`plot_area_fill`,
  and the axis/legend/title font sizes. `data_labels` maps to the single boolean
  `dataLabels`, not to per-point labels, positions or number formats.
- **Table style fields not mapped**: `header_fill`/`header_text`, `body_fill`/`body_text`/
  `band_fill`, `padding`, `valign` at table level (only per-cell `valign`), per-side
  `borders`, `lang`, `table_style_id`. DeckCraft's own table style (its first-row look
  and borders) shows instead, so a fallback table drawn with a coloured header band
  differs visually.
- **Hidden markers**: upstream's `visible_active_native_markers` skips markers under
  `display:none` or an empty clip; the converter walks the SVG tree as drawn and does
  not check visibility, so a hidden marker would still become a native object. No
  authored page of the current generator emits one.

## Verification gate

1. Feature matrix: every upstream SVG construct and native slot marked
   `command` or `gap`.
2. Golden test: the same SVG page exported by both backends; DeckCraft PNG render
   (`render --all`) compared with the upstream reference render.
3. Sound check: exported `.pptx` contains `ppt/media/*`, `p:audio`, `advTm`.
4. Video check: PNG frames + audio → `mp4`, duration equals the sum of page timings.
5. Upstream test suite (`skills/ppt-master/scripts/tests/`) stays green for `--backend pptx`.

## Licensing boundary

Upstream is MIT (Copyright 2025–2026 Hugo He). Fork keeps `LICENSE` and
`THIRD_PARTY_NOTICES.md` (icons: CHUNK CC BY 4.0, Tabler/Phosphor MIT, Simple Icons
CC0 with trademark caveats; sounds: Kenney/BigSoundBank CC0).
