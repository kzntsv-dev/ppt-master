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
| native chart slots | `insert.chart` + `chart.options` (title, legend, dataLabels, gridlines, textColor) + companion `insert.textBox` for the bounded `title`, `subtitle`, `caption`, `source` and `note`/`notes`/`footnote` entries | done for `column`/`bar` (clustered, stacked), `area` (standard, stacked), `line` (standard), `pie`, `doughnut`, `radar`; the type and grouping are normalized by upstream `_chart_kind`/`_chart_grouping` (aliases `columnStacked`, `donut`, case, `chart_grouping`, `{"type":"column","stacked":true}`); series values are coerced to numbers with upstream `_chart_point_value`, and a non-numeric value or a malformed `series` keeps the fallback with a warning; data goes in `insert.chart` itself (`chart.data` not repeated); other types/groupings: **gap** — warning, fallback shapes kept |
| native table slots | `insert.table` + `table.options` (header row, banding) + `table.borders` + `table.columnWidth`/`table.rowHeight` (from `column_widths`/`row_heights`) + `table.merge` (`row_span`/`col_span`) + `text.set {cell}` with `table.selectCells` + `format.*` per cell | done for `ppt-master.semantic-table.v2` (defaults/cell styles expanded by `semantic_table.expand_semantic_table_payload`); formatting is scoped by `table.selectCells` — DeckCraft applies `format.*` to the current selection or, without one, to every written cell; invalid `table.merge` (out-of-grid, overlapping) keeps the fallback with a warning; table-wide colour/padding style fields: gap |
| formulas (OMML) | — (preview shapes/text) | **gap, no content loss**: DeckCraft 0.20.0 has no equation/OMML command, so the marker keeps its authored SVG preview (the fallback upstream ships for non-PowerPoint clients) — `data-pptx-replace-with="formula"` → its preview's own `insert.textBox`/`shape.*` commands, `data-pptx-inline-formula` → the preview run inside its line's text box; every marker warns, and a blank preview gets a readable one derived from the LaTeX — see Formulas |
| animations (entrance/emphasis/path/exit) | `animation.add {effect, class, option, start, duration, delay, ids}` | done for the upstream presets with a DeckCraft counterpart and for every `path_*` preset (upstream OOXML path string via `effect:"customPath", class:"path"`); sources: `-a/--animation` (`auto`, `mixed`, `random`, one effect, `none`), `--animation-duration`, `--animation-trigger`, `--animation-stagger`, `animations.json` `defaults.animation` / `slides.<stem>.animation` (`effect`, `effect_options.direction`, `duration`, `stagger`, `trigger`) and `slides.<stem>.groups.<group id>` (legacy single-effect object or the `effects[]` envelope, each row with `effect`, `effect_options.direction`, `duration`, `delay`, `order`, `trigger`); a group is explicit, like upstream, when any of its rows names a non-`none` effect (`animation_group_effect_entries`), so `groups.<id>.effects: [{effect: …}]` animates even under the CLI-default `-a none`; targets are the top-level `<g id>` groups upstream animates (chrome skipped unless named in the sidecar, top-level primitives fallback ≤ 8); order, Start mode, default stagger delay and per-group overrides reuse upstream `ordered_animation_effects` / `pick_animation_effect`; `option` reproduces the upstream preset default (`split`→`vertIn`, `strips`→`ld`, `wipe`→`t`) and the upstream direction (`fly`/`wipe`/`split`/`strips`, incl. legacy aliases such as `-a fly_left` → `fly` `l`), verified against the exported `animEffect filter`; unmapped presets, `trigger_shape`, other `effect_options` (amount, size, color, `relative`, …), Morph pairs and timing modifiers: **gap** — warning, that row is left out (or plays with the DeckCraft default option) |
| slide transitions | `transition.set {kind, duration, option}`, `transition.timing {after}`, `show.setup {type: "kiosk", loop: true}` | done: `-t/--transition` and `--transition-duration`, then `animations.json` `defaults.transition` / `slides.<stem>.transition` (`effect`, `duration`, `auto_advance`); the 48 canonical upstream keys map onto the DeckCraft gallery (`random_bars`→`randomBar`, `page_curl`→`pageCurlDouble`, `ferris_wheel`→`ferris`, `fly_through`→`flythrough`, `checkerboard`→`checker`, …) and `option` is sent wherever DeckCraft's default preset differs from upstream (`page_curl`→`pageCurlDouble` `singleR`, `push` `r`, `split` `horzOut`, `reveal` `smoothlyRight`, `cover`/`uncover`/`vortex`/`switch`/`flip`/`gallery`/`cube`/`rotate`/`orbit`/`ferris`/`conveyor`/`pan` `r`, `fall_over`/`drape`/`peel_off`/`wind`/`airplane`/`origami` `r`, `shred` `stripsOut`, `window` `horz`); `--kiosk` emits `show.setup {type: "kiosk", loop: true}` once after `file.new` (`ppt/presProps.xml`: `<p:showPr loop="1"><p:kiosk/>`); `--no-animations` suppresses transition and object motion but still reads the sidecar for `auto_advance` (upstream `advance_only_config`) and, like upstream, refuses to combine with `-t`, `--transition-duration`, `-a`, `--animation-duration`, `--animation-trigger` or `--animation-stagger`; `-t none` emits no `transition.set`, only `transition.timing` when auto-advance is set; an unknown kind warns and falls back to fade; transition `effect_options`, option-carrying aliases and sounds: **gap** (see below) |
| speaker notes | `slide.notes` | later task |
| narration audio | `insert.audio {path, rect}` + `media.options {autoplay, acrossSlides, hide}` + `transition.timing {after, onClick}` | done (task:5935): `--recorded-narration DIR` (one audio file per page, page timings on) or `--narration-audio-dir DIR` (partial coverage allowed, timings only with `--use-narration-timings`), a relative DIR resolved from the project root — same flag contract as `--backend pptx`, so `<project>/audio/` is **not** read without a flag; audio is matched to the pages by upstream `find_narration_files` (exact stem, then normalized title, then the leading page number, so `audio/01_cover.mp3` works); durations are read natively from the container header (WAV RIFF `fmt `/`data`, MP3 MPEG frame walk, M4A `moov/mvhd`), no ffprobe; per page: `insert.audio {path, rect: [-36,-36,36,36]}` (the 36 pt off-canvas marker upstream uses — `hide: true` is stored by DeckCraft 0.20.0 but writes nothing into the exported slide, so the off-canvas rect is what keeps the icon out of sight), `media.options {autoplay: true, acrossSlides: false, hide: true}`, then, with timings on, `transition.timing {after, onClick: false}` where `after` = upstream recorded narration's `max(0, narration_start_floor - transition duration) + audio length + narration padding` (defaults 0.8 s / 0.5 s; `--narration-padding`, not `--narration-page-tail`) and `onClick: false` writes `advClick="0"` like upstream; the narration timing is emitted after the slide's `transition.set` and after the sidecar/`--auto-advance` timing, so it wins for narrated pages; a page without audio keeps its own timing; an unreadable/corrupt audio file fails `--recorded-narration` (exit 1, `Recorded narration requires readable audio durations` with the files listed, like upstream) and is skipped with a warning under `--narration-audio-dir` (the page keeps no narration timing; DeckCraft also exits 1 on `insert.audio` of a file it cannot probe); `--recorded-narration` with on-click object animations (`--animation-trigger on-click`, or a sidecar/default `trigger: "on-click"` on an emitted row) exits 1 and lists the slides, as upstream does; `after` truncates to whole milliseconds like upstream `_seconds_to_ms`; **gap**: DeckCraft autoplay always writes `<p:cond delay="0"/>`, so narration starts at the transition, not after the start floor (no delay option in `media.options`; `trimStart` trims media and cannot shift start) — the floor is kept in the page auto-advance so the total page time still matches upstream, and the export warns about it once whenever the start floor is above 0 |
| template / master | `design.browseTheme` (.pptx/.potx/.thmx), `design.theme`, `design.colors` | later task |
| slide number / date | `insert.slideNumber`, `insert.dateTime` | later task |

### Converter surface

- `svg_to_pptx.py PROJECT --backend deckcraft [-s/--source DIR] [-o OUT.pptx]`: `-s`
  resolves through `svg_to_pptx.pptx_package.discovery.find_svg_files` with
  `allow_fallback=False` (`output` → `svg_output`, `final` → `svg_final`, or any
  project-relative directory name). Default is `output`; there is **no** silent
  `svg_output` → `svg_final` fallback — pass `-s final` explicitly.
- `--deckcraft-video OUT.mp4` (deckcraft backend only) additionally encodes the export
  to an MP4; see the Video export section.
- The intermediate command script is written for debugging to
  `PROJECT/validation/<output stem>.commands.txt`, never next to the deliverable.
- Converter warnings (a page whose native chart/table fell back to its SVG shapes, a formula
  kept as its SVG preview) go
  to stderr and to `PROJECT/validation/<output stem>.warnings.txt`; the file is
  rewritten per export and removed when the export has no warnings. An identical
  message coming from several slides is reported once (first slide wins).
- Native object bounds come from the payload `x`/`y`/`width`/`height`, then the marker
  attributes `data-pptx-x`/`-y`/`-width`/`-height`, then `data-pptx-bounds`, then
  upstream `_inferred_bounds` over the visible fallback geometry — the same order
  upstream `_resolved_bounds` uses.
- Motion (`svg_to_deckcraft/motion.py`): `resolve_motion(project_path, options)` reads
  the CLI flags (`-t/--transition`, `--transition-duration`, `--auto-advance`, `--kiosk`,
  `-a/--animation`, `--animation-duration`, `--animation-trigger`, `--animation-stagger`,
  `--animation-config`, `--no-animations`) plus `<project>/animations.json` (or the
  `--animation-config` path; version 1, validated with upstream
  `validate_transition_config` / `validate_animation_config_errors`), and
  `slide_motion(settings, slide_name, plan)` turns one slide into its `transition.*` /
  `animation.add` rows; `settings.deck_commands` carries the deck-level `show.setup`
  emitted once after `file.new`. `--no-animations` still loads the sidecar and keeps
  only `auto_advance` (upstream `advance_only_config`), and a conflicting `-t`/`-a`/
  duration/trigger/stagger flag fails the export the way upstream does. An invalid
  sidecar or flag warns and falls back (default transition, sidecar ignored) instead of
  failing the export; an explicit `--animation-config` that does not exist also only
  warns here (upstream exits 1).
- Narration (`svg_to_deckcraft/narration.py`): `resolve_narration(project_path, options,
  pages)` reads `--recorded-narration DIR`, `--narration-audio-dir DIR`,
  `--use-narration-timings`, `--narration-start-floor` and `--narration-padding`, matches
  the audio to the pages with upstream `find_narration_files`, and
  `slide_narration(settings, page_stem, transition_ms)` returns that page's
  `insert.audio` / `media.options` / `transition.timing` rows; `build_script` appends
  them after the page's shapes and `transition.set`, and their `transition.timing`
  (with `onClick: false`) is the last timing of the page, so it overrides a sidecar
  `auto_advance` or `--auto-advance`. `--recorded-narration` fails the export (exit 1)
  when the directory is missing, when an audio file matches two pages, when a page has
  no audio or when an audio file has no readable duration (`Recorded narration requires
  readable audio durations`, listing the files like upstream); it also exits 1 when the
  exported animation rows start `on-click` (`--animation-trigger on-click` or a
  sidecar/default `trigger: "on-click"`), listing the slides, as upstream rejects
  recorded narration with on-click object animations. `--narration-audio-dir` allows
  partial coverage and warns about the unmatched pages, a missing directory warns
  instead of failing, and an unreadable or unsupported file is skipped with a warning
  while the export still succeeds — DeckCraft 0.20.0 exits 1 on `insert.audio` of a
  file it cannot probe, so the converter never sends one it could not read. Durations
  are read from the file itself (WAV RIFF header, MP3 frame walk, M4A `moov/mvhd`) so no
  ffprobe is required; a container that cannot be parsed (M4A without `ftyp`, a
  truncated or empty `mvhd`) counts as unreadable instead of raising. The export file
  name is unchanged (no upstream `_narrated` suffix or timestamp).
- Object animations target DeckCraft shape ids, which only exist once the commands run.
  When a slide has animation rows the export first writes the command file without them,
  runs a `deckcraft-cli run --print` probe, maps the probe answers back to the SVG groups
  (every `shape.insert` / `shape.freeform` / `insert.*` command answers with one id) and
  only then writes and runs the final script with the `animation.add` lines appended at
  the end of each slide's commands. `PROJECT/validation/<stem>.commands.txt` holds the
  final text. Answers are the `command → json` lines of stdout; other stdout lines are
  ignored and the answer count must equal the command count. An animated deck therefore
  runs `deckcraft-cli` twice (probe + export). A probe that fails to run reports
  `deckcraft-cli probe run failed`, writes the warnings file and exits 1; a probe whose
  answers cannot be read warns and exports the deck without object animations.
- A top-level `<g id>` group with several shapes gets one `animation.add` per shape: the
  first carries the row's Start mode, the rest join the same step with `start: withPrevious`
  and the same delay/duration (DeckCraft has no SVG-group object to target). A shape whose
  probe answer carries no id is skipped with a warning. Two top-level `<g>` elements with
  the same id keep today's last-one-wins mapping and warn that only the last group is
  animated.

## Video export (`--deckcraft-video`)

`svg_to_pptx.py PROJECT --backend deckcraft --deckcraft-video OUT.mp4 [narration flags]`
also encodes the deck to an MP4 (task:5936, `svg_to_deckcraft/video.py`). The flag
is inert without `--backend deckcraft` only in that it is rejected (exit 1:
`--deckcraft-video requires --backend deckcraft`); without the flag nothing changes.
Needs `deckcraft-cli` and `ffmpeg` (libx264/aac) on `PATH`.

Pipeline, after the `.pptx` is written:

1. `deckcraft-cli render <exported .pptx> --all --scale 2 <tmpdir>`: one `slide-NN.png`
   per slide at 1920x1080 (a 960x540 pt slide at 2 px/pt). The frame count must equal
   the slide count.
2. Hold time per slide = that slide's last `transition.timing.after` in the generated
   command lines — the value DeckCraft exports as `advTm` (verified: `after: 1900` →
   `advTm="1900"`). No PPTX/zip parsing: the timing comes from the same motion/narration
   data that produced the deck. Narration timings are emitted last for a narrated page,
   so they win over a sidecar `auto_advance` or `--auto-advance`. A slide with no
   timing (or `after: 0`) holds 3.0 s (`DEFAULT_SLIDE_MS`). The transition duration is
   not added.
3. Audio: every page that emitted `insert.audio` contributes its file at its slide
   start (sum of the previous holds), trimmed at that slide's end (`atrim`), resampled
   to 48 kHz stereo and mixed (`amix normalize=0`, `apad` to the video length). This is
   the model DeckCraft plays: audio begins at the slide transition, no start delay (see
   the narration start-floor gap above).
4. ffmpeg: the PNGs are joined through a concat-demuxer list (`file '<png>'` +
   `duration <hold>` per slide, last file repeated), `fps=30`, `libx264`, `yuv420p`,
   `-movflags +faststart`, output capped at the total hold by `-t`. A concat list keeps
   the command line at one `-i` instead of one input per slide (argv overflowed the
   Windows 32k limit at ~200 slides). The filter graph is written to a file
   (`-/filter_complex FILE`), so only the per-slide narration `-i` inputs still grow
   with N (~60 chars each; ~400 narrated slides hit the limit, where the export fails
   with a clear message instead of a Windows error). Frames are sorted by their numeric
   index so `slide-100.png` does not sort before `slide-11.png`.
5. A deck without narration audio gives a video with **no audio stream** (not a silent
   track).
6. Output is written as `<stem>.part.mp4` and renamed on success, so a render or ffmpeg
   failure leaves no half file; failures print `Error: DeckCraft video: …` to stderr and
   exit 1 (the `.pptx` from the same run stays valid). Success prints
   `DeckCraft video: <path> (<seconds> s)`.

Limits (gaps):

- **Static slides**: each slide is one PNG of the slide's final state. Object
  animations (`animation.add`) and slide transitions are not rendered frame by frame —
  `deckcraft-cli render-transition` can draw transition frames at given `--t` times,
  but the video does not call it and adds no ffmpeg fade. A transition costs nothing in
  the timeline.
- **No `--scale` / fps options**: 1920x1080 at 30 fps are fixed.
- **Mono narration is ~3 dB quieter**: `aformat=channel_layouts=stereo` upmixes mono
  with 0.707 per channel (a common swresample rule); stereo sources are unchanged.
- **Only in the exporting run**: the video is built from the command lines of the export
  that just ran (`--deckcraft-video` needs `--backend deckcraft`); there is no mode that
  encodes an existing `.pptx`/`.deckcraft` without exporting it again.

## Formulas

DeckCraft 0.20.0 has no equation/OMML command in its registry (`deckcraft-cli commands |
grep -i equation` is empty), so a formula cannot be editable math in this backend.
Upstream `--backend pptx` compiles the marker's LaTeX to OMML (`a14:m` + `m:oMath`) and
keeps the authored SVG preview as its `mc:Fallback` shapes; the DeckCraft backend ships
**that preview** (task:5937, `_formula` / `_inline_formulas` in
`svg_to_deckcraft/converter.py`).

| SVG formula source | DeckCraft output | Converter status |
|---|---|---|
| `<g data-pptx-replace-with="formula">` with `<metadata type="application/json">` and a preview (`<text>`, shapes, lines, paths) | the preview's own commands in z-order — `insert.textBox` + `format.*` per `<text>` line, `shape.*` per preview shape; the group keeps its `<g id>` so it stays animatable | done; the marker is validated with upstream `validate_formula_payload` (payload, LaTeX, non-empty preview, no raw LaTeX), one warning per marker |
| inline `<tspan data-pptx-inline-formula="…">aᵢ/bᵢ</tspan>` | the preview run inside its line's `insert.textBox` | done; validated with upstream `inline_formula_marker_errors`, one warning per page |
| broken marker: no preview content | readable one-line preview derived from the LaTeX with upstream `_preview_root(compile_latex_to_omml(latex))` (the same preview `Slide.formula` writes for the same LaTeX), fitted into the marker bounds | done; the warning names the cause and says the preview was derived |
| broken marker: invalid/missing metadata, missing `latex`, empty or raw-LaTeX preview | the preview shapes as authored | warning carries the upstream error; nothing is dropped silently |
| editable math (OMML) | — | **gap**: not representable in DeckCraft 0.20.0 |

Why the preview rather than a picture or plain text:

- The preview **is** the authoring contract (`references/native-formula.md` §2.2: "preview
  is ordinary SVG … no `<image>` … no visible raw LaTeX commands") and the exact thing
  upstream puts in `mc:Fallback` for clients without Office Math, so a DeckCraft deck
  shows what a non-PowerPoint viewer of the PPTX shows. No new dependency, no network.
- PNG is not available offline: `latex_render.py` fetches PNGs from external LaTeX
  providers over the network (Pillow only measures them, via a manifest), and the venv has
  no local LaTeX renderer (no `latex`/`pdflatex` on `PATH`, matplotlib not installed, only
  Pillow); a picture would also be less editable than preview text, not more.
- Raw LaTeX text is rejected by the contract (`\frac{…}` must never be visible); the
  Unicode preview text is what the author already supplied.

What is lost: math editability (PowerPoint's equation editor / OMML) and the exact math
typography (stretchy fraction bars, radicals) — the preview is the linear text and/or
the shapes the author drew. A centred vector preview (fraction bar `<line>` + two
`<text>` runs) converts shape for shape and stays editable text.

Checks that nothing is dropped silently:

1. every block marker warns `formula <id>: … DeckCraft has no OMML/equation command, kept
   the SVG preview shapes`; inline markers warn once per page `inline formula: DeckCraft
   has no OMML/equation command, kept the preview text of N marker(s)`;
2. every `<text>` inside a block marker must appear (whitespace-insensitive) in the
   `insert.textBox` text emitted for that marker, otherwise the warning names the missing
   string (`preview text '…' was not converted`);
3. a marker that emitted no shape at all gets the derived readable preview (block: inside
   the marker bounds, inline: substituted into its line) or a warning saying nothing
   could be derived;
4. the marker is validated with the upstream formula contract before the warning claims
   the preview is kept (`validate_formula_payload(payload, preview=elem)`,
   `inline_formula_marker_errors(root)`).

Gaps:

- **No editable math**: DeckCraft 0.20.0 writes no `a14:m`/`m:oMath`. Close when DeckCraft
  gains an equation command: emit `compile_latex_to_omml(latex)` for the marker instead of
  the preview shapes.
- **Preview geometry limits are inherited**: a preview `<path>` with `A`/`S`/`T` stops at
  the arc (see the path gap below), `<use>` inside a preview is skipped, and preview text
  nested in `<a>` is not walked — all rare in authored previews (`Slide.formula` writes one
  `<text>`; pptx→svg import writes one `<text>`).
- **Preview font**: `Slide.formula`'s preview carries no `font-family` unless the page sets
  one, so DeckCraft uses its own default face (e.g. Segoe UI) instead of Cambria Math —
  the face upstream writes into the OMML runs.
- **Payload style fields**: `display`/`font_size`/`color`/`align` do not restyle the slide —
  only the preview is drawn; they style the derived preview when the authored one is missing.
- **Inline preview text is flattened** into its line's text box like any `<tspan>` (inline
  style runs are a converter-wide gap): no per-run font/size around the formula.

## Gaps and how they are closed

- **No SVG import in DeckCraft** → this converter is the import path.
- **No equation/OMML commands** (task:5937) → a formula keeps its authored SVG preview
  (the same shapes upstream ships as its `mc:Fallback`), validated and warned with
  `validate_formula_payload` / `inline_formula_marker_errors`, and a blank preview gets
  the readable preview derived from its LaTeX; editable math stays a gap until DeckCraft
  has an equation command. See the Formulas section.
- **MP4 export is static slides** (task:5936) → `--deckcraft-video OUT.mp4`: PNG per
  slide (`render --all --scale 2`) + `ffmpeg` + mixed narration audio, done; slide
  transitions and object animations are not drawn frame by frame (see the Video export
  section). The PowerPoint native encoder stays the fallback for the `pptx` backend.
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
- **Chart companion placement**: a companion (`title` with a box, `subtitle`, `caption`,
  `source`, `note`/`notes`/`footnote`) with an explicit `x`/`y`/`width`/`height` box
  keeps that box; one without a box is placed in upstream's default slot (the title over
  the chart frame, the rest below it, 18 px apart, one `width` honoured). Upstream also
  re-anchors an unboxed companion onto the matching fallback `<text>` element
  (`_chart_companion_matches`); the converter does not, so such a companion sits in the
  default slot instead of on its authored baseline. A companion with a partial box
  (some of `x`/`y`/`width`/`height`) warns: non-title roles take the default slot, a
  partial `title` box keeps the chart title (`c:title`).
- **Companion font size**: only `font_size` / `style.font_size` is read; the
  role-specific keys upstream understands (`title_font_size`, `note_font_size`,
  `caption_font_size`, `subtitle_font_size`) and upstream defaults (title 16 pt,
  note/caption 12 pt) are not applied — unboxed companions keep the DeckCraft default.
- **Table `header_rows`** is validated with upstream `_table_header_rows`; a negative or
  out-of-grid value warns and keeps the fallback shapes instead of letting
  `table.selectCells` fail the whole export.
- **Table style fields not mapped**: `header_fill`/`header_text`, `body_fill`/`body_text`/
  `band_fill`, `padding`, per-side `borders`, `lang`, `table_style_id`. `valign` is
  mapped: a cell's own `valign`, else the table-level `style.valign`, becomes the
  `anchor` of `table.cellAlign`. DeckCraft's own table style (its first-row look and
  borders) shows instead, so a fallback table drawn with a coloured header band differs
  visually.
- **Table cell text is plain**: a cell's `paragraphs`/`runs` are flattened to one
  `text.set` string (newline-joined), so per-run bold/colour/size inside a cell are lost;
  `align: "just"` is not in the alignment map (cell and text alignment map
  `l`/`ctr`/`c`/`r` only), and upstream's default centring of the header row is not
  reproduced — DeckCraft's own table default applies unless a cell sets `align`.
- **Charts carry data cache only**: `insert.chart` writes the series into the chart
  parts' `numCache`/`strCache`; the exported `.pptx` has no `ppt/embeddings/*.xlsx`
  workbook, so PowerPoint's "Edit Data" is unavailable for a DeckCraft-exported chart.
  Limitation of DeckCraft 0.20.0, not of the converter.
- **Hidden markers**: upstream's `visible_active_native_markers` skips markers under
  `display:none` or an empty clip; the converter walks the SVG tree as drawn and does
  not check visibility, so a hidden marker would still become a native object. No
  authored page of the current generator emits one.
- **Transition options**: `transition.effect_options` and the option behind a legacy
  transition alias (`wedge` → clock wedge, `diamond` → shape diamond, …) are not mapped to
  a per-slide `option`; the converter sends the option that reproduces the upstream
  *default* preset (table above) and warns about the ignored sidecar options.
  `transition.sound` is not mapped either (warning). DeckCraft kinds whose default still
  differs from upstream and that have no option to match it: `box` (DeckCraft writes
  `p14:prism dir="l" isInverted="1"`, upstream `<p:zoom/>`). Mapped default directions
  were verified by exporting each kind and comparing the `<p:transition>` child with
  upstream `pptx_transitions` specs; DeckCraft's option letters follow its own naming
  (`wipe` `r` yields `filter="wipe(left)"`). Object-animation directions are verified
  against the exported `animEffect filter`; DeckCraft's `presetSubtype` for `wipe`/
  `split` directions can be mirrored relative to PowerPoint, so the Effect Options menu
  may show the opposite direction while playback matches.
- **Narration start floor**: DeckCraft 0.20.0 writes every autoplay medium as
  `<p:audio>…<p:cond delay="0"/>`, and `media.options` has no start delay (`trimStart`
  cuts the media, it does not shift its start), so the upstream
  `max(0, narration_start_floor - transition duration)` silence is not in the exported
  audio: narration begins with the slide transition. The converter keeps the floor in
  the page auto-advance (`after` = lead-in + audio length + padding) so a narrated
  page's total time and `advTm` still match upstream and the `total.srt` math stays
  valid, and warns once per narrated export when the start floor is above 0 (a 0 floor
  is no divergence). Until DeckCraft can delay autoplay, the
  alternatives are padding the audio with leading silence or accepting the overlap.
- **Narration media options DeckCraft drops**: `media.options hide: true` is stored in
  the `.deckcraft` document (`media.info` reports it) but the exported slide carries no
  `hidden` flag and the icon stays on-canvas at the `rect` given to `insert.audio`; the
  converter therefore passes the upstream off-canvas marker rect `[-36, -36, 36, 36]`
  (`-457200`/`457200` EMU, the same as upstream `AUDIO_MARKER_*`). `insert.audio name`
  is ignored on export too (the picture keeps DeckCraft's `Audio N`), so the upstream
  `PPT Master narration: <file>` marker name and `narration_shapes` round-trip
  detection do not exist here. DeckCraft also has no per-page narration subtitle
  (`.srt`) embedding — upstream keeps subtitles external as well.
- **Narration duration**: upstream measures with `ffprobe`; the converter reads the
  container header, so an MP3 reads ~3 frames / ~70 ms longer than `ffprobe` for an
  ffmpeg mp3 (its leading Xing/Info frame plus the LAME delay/padding frames are counted
  as audio; the trailing ID3v1 `TAG` footer is skipped). The page timing absorbs that
  (0.5 s padding) and the WAV/M4A paths agree with `ffprobe` in the probes run here
  (`a.wav` 1.0 s, `a.m4a` 1.0 s, `a.mp3` 1.08 s / 41 frames vs 1.0 s). `after` is
  truncated to whole milliseconds like upstream `_seconds_to_ms` (`int((lead_in +
  duration + padding) * 1000)`), so `total.srt` / `narration_sync` math is identical. A
  page whose audio duration cannot be read gets no narration and no timing (see above).
- **Narration without a flag**: like `--backend pptx`, `<project>/audio/` is only read
  when `--recorded-narration` or `--narration-audio-dir` names it; there is no implicit
  pickup of an existing `audio/` directory.
- **`show.setup useTimings` / `showNarration`**: DeckCraft's default export already
  writes `<p:showPr showNarration="1">` in `ppt/presProps.xml`, and
  `show.setup {useTimings: true}` changed nothing in the exported `presProps.xml` in the
  probes run here, so the narration path sends no `show.setup`; PowerPoint treats a
  missing `useTimings` as true. `--recorded-narration` still does not set the upstream
  `_narrated` file-name suffix.
- **`--kiosk`**: emitted as `show.setup {type: "kiosk", loop: true}` right after
  `file.new`, which DeckCraft writes into `ppt/presProps.xml` as
  `<p:showPr loop="1"><p:kiosk/>`. Upstream's `[KIOSK][WARNING]` for a slide with neither
  auto-advance nor a slide-jump hyperlink is not reproduced; auto-advance timings still
  come from `--auto-advance` / the sidecar (`transition.timing {after}` → `advTm`).
- **Object-animation gaps**: `trigger_shape` rows, `animations.json` `morph` pairs
  (DeckCraft Morph matches by shape name, not SVG group id), `effect_options` other than
  `direction` for `fly`/`wipe`/`split`/`strips` (amount, size, color, `font_name`,
  `relative`, …), and the timing modifiers (`repeat_count`/`repeat_duration`,
  `auto_reverse`, `rewind`, `accelerate`, `decelerate`, `bounce_end`, `restart`,
  `after_effect`, per-row `sound`) warn; the row still plays with the DeckCraft default
  option, a `trigger_shape` row is skipped. `effect_options.direction` maps only where
  DeckCraft offers a matching option (`fly`, `wipe`, `split`, `strips`, `peek` and their
  exit twins); `peek`/`peekOut` use DeckCraft's slide option with the same subtype
  numbering as `fly` (`t`/`r`/`b`/`l`), though DeckCraft slides where upstream wipes
  (`wipe(up)` / `wipe(down)`). Emphasis colour changes also use another `presetSubtype`
  in DeckCraft.
  Upstream
  presets without a DeckCraft counterpart (`entrance_crawl`, `entrance_plus`,
  `entrance_stretch`, `entrance_wedge`, `entrance_ascend` and the 3D / credits / pinwheel
  presets, `exit_circle`, `exit_plus`, `exit_wedge`, `emphasis_change_font`/`..._size`/
  `..._style`, …) warn and their row is skipped while the slide's other rows stay. The
  upstream `mixed`/`random` pools include `entrance_ascend` and `entrance_wedge`, so
  about one row in eight of a `mixed`/`random` slide is skipped with that row-level
  warning. Path presets ignore `effect_options.relative`. Direction options given at
  slide/deck level (`defaults.animation.effect_options`, `slides.<stem>.animation`)
  apply to every row that inherits them.
- **Animation targets**: the converter does not detect `display:none` groups (see Hidden
  markers) and animates every named top-level `<g>` that is not chrome; a hyperlink-wrapped
  group is not excluded the way upstream checks triggers. Nested `<g id>` groups are not
  targets (upstream animates top-level groups only) and `data-pptx-layer` groups are
  skipped. Top-level primitives are animated only when the page has no named top-level
  `<g>` and they number 1..8 (upstream's fallback cap); their name is the `id` or tag.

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
