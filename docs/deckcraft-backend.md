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

| SVG / pipeline feature | DeckCraft command |
|---|---|
| `<rect>`, `<circle>`, `<ellipse>`, `<line>`, polygons | `shape.insert` (presets), `shape.freeform` (paths) |
| `<text>`, `<tspan>` | `insert.textBox` + `format.*` (size, font, colour, bold, bullets) |
| `<image>` (data or path) | `insert.picture` (`data` base64) |
| fills: solid | `shape.fill {color}` |
| fills: linear/radial gradient | `shape.fill {gradient}` |
| stroke, shadow, glow, soft edges, bevel | `shape.line`, `shape.effects` |
| rotation / flips | `shape.rotate`, `shape.flip` |
| transparency | `shape.fill` alpha, `format.textTransparency` |
| groups / z-order | `arrange.group`, `arrange.reorder`, `arrange.bringToFront` |
| native chart slots | `insert.chart` + `chart.data` / `chart.options` |
| native table slots | `insert.table` + `table.*` |
| formulas (OMML) | **gap** — no equation command in DeckCraft 0.20.0; render to picture or text |
| animations (entrance/emphasis/path/exit) | `animation.add` (OOXML path strings accepted) |
| slide transitions | `transition.set` (gallery: morph, fade, push, wipe, …) |
| speaker notes | `slide.notes` |
| narration audio | `insert.audio` + `media.options` (autoplay, acrossSlides, trim, fade) + `transition.timing {after}` |
| template / master | `design.browseTheme` (.pptx/.potx/.thmx), `design.theme`, `design.colors` |
| slide number / date | `insert.slideNumber`, `insert.dateTime` |

## Gaps and how they are closed

- **No SVG import in DeckCraft** → this converter is the import path.
- **No equation/OMML commands** → formulas become pictures (upstream already has a
  formula→SVG renderer) or plain text. Open question for upstream parity.
- **No MP4 export** → PNG frames (`render --all`, transitions via
  `render-transition`) + `ffmpeg` + mixed audio. The PowerPoint native encoder stays
  the fallback for the `pptx` backend.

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
