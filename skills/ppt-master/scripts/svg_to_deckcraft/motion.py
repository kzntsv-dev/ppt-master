#!/usr/bin/env python3
"""
PPT Master - DeckCraft Motion Mapping

Maps the upstream page-transition and object-animation model (CLI flags plus
the project's `animations.json` sidecar, see references/animations.md) onto
DeckCraft `transition.set` / `transition.timing` / `animation.add` payloads.

Usage:
    Imported by `svg_to_deckcraft.converter.build_script`; not a standalone CLI.
    settings = resolve_motion(project_path, options)
    slide, offset = slide_motion(settings, page.stem, plan, rng, offset)

Examples:
    from svg_to_deckcraft.motion import resolve_motion, slide_motion
    settings = resolve_motion(Path("projects/demo"), SimpleNamespace(transition="push"))
    slide, _ = slide_motion(settings, "p01", convert_svg(svg_text))

Dependencies:
    Standard library plus the upstream `pptx_animations` / `pptx_transitions` /
    `svg_to_pptx.animation_config` modules (effect, trigger and sidecar rules are
    reused, never re-invented).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from random import Random
from typing import Any

from pptx_animations import (
    ANIMATION_MODES,
    NATIVE_ANIMATIONS,
    animation_seconds_to_milliseconds,
    normalize_animation_effect,
    normalize_animation_effect_request,
    normalize_animation_trigger,
    pick_animation_effect,
)
from pptx_transitions import (
    DEFAULT_TRANSITION_DURATION,
    normalize_transition_effect,
    validate_seconds,
)
from svg_to_pptx.animation_config import (
    advance_only_config,
    animation_group_effect_entries,
    load_animation_config,
    ordered_animation_effects,
    resolve_slide_animation_config,
    validate_animation_config_errors,
    validate_transition_config,
)

# Upstream canonical transition key -> DeckCraft `transition.list` id
# (verified on deckcraft-cli 0.20.0; `random_bars` -> `randomBar`,
# `page_curl` -> `pageCurlDouble`, `ferris_wheel` -> `ferris`, ...).
_TRANSITIONS = {
    'morph': 'morph',
    'fade': 'fade',
    'push': 'push',
    'wipe': 'wipe',
    'split': 'split',
    'reveal': 'reveal',
    'cut': 'cut',
    'random_bars': 'randomBar',
    'shape': 'shape',
    'uncover': 'uncover',
    'cover': 'cover',
    'flash': 'flash',
    'fall_over': 'fallOver',
    'drape': 'drape',
    'curtains': 'curtains',
    'wind': 'wind',
    'prestige': 'prestige',
    'fracture': 'fracture',
    'crush': 'crush',
    'peel_off': 'peelOff',
    'page_curl': 'pageCurlDouble',
    'airplane': 'airplane',
    'origami': 'origami',
    'dissolve': 'dissolve',
    'checkerboard': 'checker',
    'blinds': 'blinds',
    'clock': 'clock',
    'ripple': 'ripple',
    'honeycomb': 'honeycomb',
    'glitter': 'glitter',
    'vortex': 'vortex',
    'shred': 'shred',
    'switch': 'switch',
    'flip': 'flip',
    'gallery': 'gallery',
    'cube': 'cube',
    'doors': 'doors',
    'box': 'box',
    'comb': 'comb',
    'zoom': 'zoom',
    'random': 'random',
    'pan': 'pan',
    'ferris_wheel': 'ferris',
    'conveyor': 'conveyor',
    'rotate': 'rotate',
    'window': 'window',
    'orbit': 'orbit',
    'fly_through': 'flythrough',
}

# DeckCraft `transition.set.option` needed so the exported `<p:transition>` matches
# the upstream default preset (verified on deckcraft-cli 0.20.0 by exporting each
# kind and comparing the resulting XML with upstream `pptx_transitions` specs).
# The values below normalise DeckCraft's own defaults: DeckCraft defaults to `l` for
# cover/uncover/vortex/cube/orbit, `u` for pan, `invX="1"` for wind/airplane/origami;
# the option `r` (or the derived option) removes those differences. Kinds not listed
# already default to the upstream preset.
_TRANSITION_OPTIONS = {
    'push': 'r',
    'split': 'horzOut',
    'reveal': 'smoothlyRight',
    'uncover': 'r',
    'cover': 'r',
    'fallOver': 'r',
    'drape': 'r',
    'peelOff': 'r',
    'wind': 'r',
    'airplane': 'r',
    'origami': 'r',
    'pageCurlDouble': 'singleR',
    'shred': 'stripsOut',
    'vortex': 'r',
    'switch': 'r',
    'flip': 'r',
    'gallery': 'r',
    'cube': 'r',
    'pan': 'r',
    'ferris': 'r',
    'conveyor': 'r',
    'rotate': 'r',
    'orbit': 'r',
    'window': 'horz',
}

# Upstream canonical object-animation key -> (DeckCraft effect id, class).
# Only presets the DeckCraft gallery actually has; every other upstream preset
# warns and its row is skipped (motion paths map through `_motion_path`).
_EFFECTS = {
    'entrance_appear': ('appear', 'entrance'),
    'entrance_blinds': ('blinds', 'entrance'),
    'entrance_bounce': ('bounce', 'entrance'),
    'entrance_box': ('box', 'entrance'),
    'entrance_checkerboard': ('checkerboard', 'entrance'),
    'entrance_circle': ('circle', 'entrance'),
    'entrance_diamond': ('diamond', 'entrance'),
    'entrance_dissolve': ('dissolve', 'entrance'),
    'entrance_expand': ('expand', 'entrance'),
    'entrance_fade': ('fade', 'entrance'),
    'entrance_fly': ('fly', 'entrance'),
    'entrance_float': ('float', 'entrance'),
    'entrance_grow_and_turn': ('grow', 'entrance'),
    'entrance_peek': ('peek', 'entrance'),
    'entrance_random_bars': ('randomBars', 'entrance'),
    'entrance_rise_up': ('rise', 'entrance'),
    'entrance_spinner': ('spinner', 'entrance'),
    'entrance_split': ('split', 'entrance'),
    'entrance_strips': ('strips', 'entrance'),
    'entrance_swivel': ('swivel', 'entrance'),
    'entrance_wheel': ('wheel', 'entrance'),
    'entrance_wipe': ('wipe', 'entrance'),
    'entrance_zoom': ('zoom', 'entrance'),
    'emphasis_bold_flash': ('boldFlash', 'emphasis'),
    'emphasis_change_fill_color': ('fillColor', 'emphasis'),
    'emphasis_change_font_color': ('fontColor', 'emphasis'),
    'emphasis_change_line_color': ('lineColor', 'emphasis'),
    'emphasis_complementary_color': ('complementaryColor', 'emphasis'),
    'emphasis_darken': ('darken', 'emphasis'),
    'emphasis_desaturate': ('desaturate', 'emphasis'),
    'emphasis_grow_shrink': ('growShrink', 'emphasis'),
    'emphasis_lighten': ('lighten', 'emphasis'),
    'emphasis_spin': ('spin', 'emphasis'),
    'emphasis_teeter': ('teeter', 'emphasis'),
    'emphasis_transparency': ('transparency', 'emphasis'),
    'emphasis_wave': ('wave', 'emphasis'),
    'exit_appear': ('disappear', 'exit'),
    'exit_blinds': ('blindsOut', 'exit'),
    'exit_bounce': ('bounceOut', 'exit'),
    'exit_box': ('boxOut', 'exit'),
    'exit_checkerboard': ('checkerboardOut', 'exit'),
    'exit_diamond': ('diamondOut', 'exit'),
    'exit_dissolve': ('dissolveOut', 'exit'),
    'exit_expand': ('contract', 'exit'),
    'exit_fade': ('fadeOut', 'exit'),
    'exit_float': ('floatOut', 'exit'),
    'exit_fly': ('flyOut', 'exit'),
    'exit_grow_and_turn': ('shrinkTurn', 'exit'),
    'exit_peek': ('peekOut', 'exit'),
    'exit_random_bars': ('randomBarsOut', 'exit'),
    'exit_rise_up': ('sinkDown', 'exit'),
    'exit_spinner': ('spinnerOut', 'exit'),
    'exit_split': ('splitOut', 'exit'),
    'exit_strips': ('stripsOut', 'exit'),
    'exit_swivel': ('swivelOut', 'exit'),
    'exit_wheel': ('wheelOut', 'exit'),
    'exit_wipe': ('wipeOut', 'exit'),
    'exit_zoom': ('zoomOut', 'exit'),
}

_START = {
    'on-click': 'onClick',
    'with-previous': 'withPrevious',
    'after-previous': 'afterPrevious',
}

# DeckCraft effect id -> {upstream effect_options.direction -> `animation.add.option`}
# (verified on deckcraft-cli 0.20.0 by exporting every option and comparing the
# `animEffect filter` with the upstream preset rowXml). Effects missing here have
# no DeckCraft direction option for the same filter (peek slides instead of wipes).
_DIRECTION_OPTIONS = {
    'fly': {
        'up': 't', 'right': 'r', 'down': 'b', 'left': 'l',
        'up_left': 'lt', 'up_right': 'rt', 'down_right': 'rb', 'down_left': 'lb',
    },
    'flyOut': {
        'up': 't', 'right': 'r', 'down': 'b', 'left': 'l',
        'up_left': 'lt', 'up_right': 'rt', 'down_right': 'rb', 'down_left': 'lb',
    },
    'wipe': {'up': 'b', 'down': 't', 'left': 'r', 'right': 'l'},
    'wipeOut': {'up': 'b', 'down': 't', 'left': 'r', 'right': 'l'},
    'split': {
        'horizontal_in': 'horzIn', 'horizontal_out': 'horzOut',
        'vertical_in': 'vertIn', 'vertical_out': 'vertOut',
    },
    'splitOut': {
        'horizontal_in': 'horzIn', 'horizontal_out': 'horzOut',
        'vertical_in': 'vertIn', 'vertical_out': 'vertOut',
    },
    'strips': {'up_left': 'lu', 'up_right': 'ru', 'down_right': 'rd', 'down_left': 'ld'},
    'stripsOut': {'up_left': 'lu', 'up_right': 'ru', 'down_right': 'rd', 'down_left': 'ld'},
    # DeckCraft peek slides with the same subtype numbering as fly's directions.
    'peek': {'up': 't', 'right': 'r', 'down': 'b', 'left': 'l'},
    'peekOut': {'up': 't', 'right': 'r', 'down': 'b', 'left': 'l'},
}
# DeckCraft's own default option differs from the upstream preset default for these.
_DEFAULT_OPTIONS = {
    'wipe': 't',
    'wipeOut': 't',
    'split': 'vertIn',
    'splitOut': 'vertIn',
    'strips': 'ld',
    'stripsOut': 'ld',
}
# Upstream timing/media fields DeckCraft's animation.add has no slot for.
_UNMAPPED_ANIMATION_FIELDS = (
    'repeat_count', 'repeat_duration', 'auto_reverse', 'rewind', 'accelerate',
    'decelerate', 'bounce_end', 'restart', 'after_effect', 'sound',
)
_PATH_RE = re.compile(r'\bpath="([^"]*)"')
# Upstream falls back to top-level primitives only below this count.
_PRIMITIVE_FALLBACK_CAP = 8


@dataclass
class AnimationRequest:
    """One DeckCraft `animation.add` payload still missing its shape ids."""

    payload: dict[str, Any]
    refs: tuple[int, ...]


@dataclass
class SlideMotion:
    """DeckCraft motion commands and animation rows for one slide."""

    commands: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    animations: list[AnimationRequest] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class MotionSettings:
    """Deck-wide transition and object-animation settings for one export."""

    transition_request: Any = None
    transition_kind: str | None = None
    transition_duration_ms: int = 0
    auto_advance_ms: int | None = None
    animation: str | None = None
    animation_duration_ms: int = 400
    animation_stagger_ms: int = 200
    animation_trigger: str = 'after-previous'
    cli_overrides: dict[str, bool] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    # deck-level commands that go right after `file.new` (e.g. show.setup)
    deck_commands: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


def _section(config: dict[str, Any], key: str) -> dict[str, Any]:
    value = config.get(key) if isinstance(config, dict) else None
    return value if isinstance(value, dict) else {}


def _slide_config(config: dict[str, Any], slide_name: str) -> dict[str, Any]:
    slides = _section(config, 'slides')
    value = slides.get(slide_name)
    return value if isinstance(value, dict) else {}


def _transition_kind(requested: object, warnings: list[str]) -> str | None:
    """Translate an upstream transition name into a DeckCraft gallery id."""
    try:
        canonical = normalize_transition_effect(requested)
    except ValueError:
        warnings.append(f'transition {requested!r} is not a PowerPoint transition; used fade')
        canonical = 'fade'
    if canonical is None:
        return None
    deckcraft = _TRANSITIONS.get(canonical)
    if deckcraft is None:
        warnings.append(f'transition {canonical!r} has no DeckCraft transition; used fade')
        return 'fade'
    if isinstance(requested, str) and requested != canonical:
        # Legacy alias: upstream also desugars an effect option (e.g. wedge shape);
        # DeckCraft keeps the canonical kind with its default option.
        warnings.append(f'transition alias {requested!r} mapped to {canonical!r} with its default option')
    return deckcraft


def _motion_path(effect: str) -> str | None:
    """Return the OOXML motion-path string of an upstream path preset."""
    spec = NATIVE_ANIMATIONS.get(effect)
    if not spec:
        return None
    match = _PATH_RE.search(str(spec.get('rowXml') or ''))
    return match.group(1) if match else None


def _deckcraft_effect(effect: str, warnings: list[str]) -> dict[str, str] | None:
    """DeckCraft effect payload (effect, class, optional path) for an upstream key."""
    mapped = _EFFECTS.get(effect)
    if mapped is not None:
        return {'effect': mapped[0], 'class': mapped[1]}
    if effect.startswith('path_'):
        path = _motion_path(effect)
        if path:
            return {'effect': 'customPath', 'class': 'path', 'path': path}
    warnings.append(f'animation effect {effect!r} has no DeckCraft counterpart; row skipped')
    return None


def _effect_option(
    deckcraft_effect: str,
    options: dict[str, Any],
    warnings: list[str],
    group_id: str,
) -> str | None:
    """DeckCraft `option` for an upstream direction; warn about the options it cannot carry."""
    direction = options.get('direction')
    option = None
    if direction is not None:
        option = _DIRECTION_OPTIONS.get(deckcraft_effect, {}).get(str(direction))
    handled = {'direction'} if option is not None else set()
    unmapped = sorted(set(options) - handled)
    if unmapped:
        fallback = 'the mapped direction option' if option is not None else 'the DeckCraft default option'
        warnings.append(
            f'animation effect_options {", ".join(unmapped)} for group {group_id!r} '
            f'are not mapped; {fallback} is used',
        )
    return option or _DEFAULT_OPTIONS.get(deckcraft_effect)


def _explicit_groups(groups_cfg: dict[str, Any], slide_name: str) -> bool:
    """Upstream explicit-group rule: one of the group's rows names a non-none effect."""
    for group_id, cfg in groups_cfg.items():
        if not isinstance(cfg, dict):
            continue
        path = (
            f'slides[{json.dumps(slide_name, ensure_ascii=False)}]'
            f'.groups[{json.dumps(str(group_id), ensure_ascii=False)}]'
        )
        if any(
            entry.get('effect') != 'none' and 'effect' in entry
            for _path, entry in animation_group_effect_entries(cfg, path=path)
        ):
            return True
    return False


def resolve_motion(project_path: Path, options: Any) -> MotionSettings:
    """Resolve CLI flags and the project's animations.json into motion settings.

    Mirrors the upstream CLI defaults (fade 0.4 s, object animation off, Start
    after-previous, duration 0.4 s, stagger 0.2 s); an invalid sidecar or flag
    warns and falls back instead of aborting the DeckCraft export.
    """
    settings = MotionSettings()
    warnings = settings.warnings

    def option(name: str) -> Any:
        return getattr(options, name, None)

    no_animations = bool(option('no_animations'))
    if no_animations:
        # Upstream refuses to combine --no-animations with explicit motion flags.
        if any(
            option(name) is not None
            for name in (
                'transition', 'transition_duration', 'animation',
                'animation_duration', 'animation_trigger', 'animation_stagger',
            )
        ):
            raise ValueError(
                '--no-animations cannot be combined with transition or '
                'object-animation overrides',
            )
    config: dict[str, Any] = {}
    try:
        loaded = load_animation_config(project_path, option('animation_config'))
    except (OSError, ValueError) as exc:
        warnings.append(f'animations.json: {exc}; motion config ignored')
        loaded = None
    if loaded and no_animations:
        # Upstream keeps the sidecar's auto_advance timings when motion is off.
        loaded = advance_only_config(loaded)
    if loaded:
        errors = validate_transition_config(loaded) + validate_animation_config_errors(loaded)
        if errors:
            warnings.extend(errors)
            warnings.append('animations.json ignored because of the errors above')
        else:
            config = loaded
    settings.config = config

    settings.cli_overrides = {
        name: option(name) is not None
        for name in (
            'transition', 'transition_duration', 'auto_advance', 'animation',
            'animation_duration', 'animation_stagger', 'animation_trigger',
        )
    }
    transition_defaults = _section(_section(config, 'defaults'), 'transition')
    animation_defaults = _section(_section(config, 'defaults'), 'animation')

    requested = option('transition')
    if requested is None:
        requested = transition_defaults.get('effect', 'fade')
    if no_animations:
        requested = 'none'
    settings.transition_request = requested
    settings.transition_kind = _transition_kind(requested, warnings)

    duration = option('transition_duration')
    if duration is None:
        duration = transition_defaults.get('duration', DEFAULT_TRANSITION_DURATION)
    if no_animations:
        duration = 0.0
    try:
        seconds = validate_seconds(
            duration, 'transition duration', allow_zero=settings.transition_kind is None,
        )
    except ValueError as exc:
        warnings.append(f'{exc}; used {DEFAULT_TRANSITION_DURATION}s')
        seconds = DEFAULT_TRANSITION_DURATION
    settings.transition_duration_ms = int(round(seconds * 1000))

    advance = option('auto_advance')
    if advance is None:
        advance = transition_defaults.get('auto_advance')
    if advance is not None:
        try:
            settings.auto_advance_ms = animation_seconds_to_milliseconds(
                advance, 'transition auto_advance', allow_zero=True,
            )
        except ValueError as exc:
            warnings.append(f'{exc}; slide auto-advance dropped')

    if bool(option('kiosk')):
        # DeckCraft writes it to ppt/presProps.xml as
        # `<p:showPr loop="1"><p:kiosk/>`.
        settings.deck_commands.append(('show.setup', {'type': 'kiosk', 'loop': True}))

    requested = option('animation')
    if requested is None:
        requested = animation_defaults.get('effect', 'none')
    if no_animations:
        requested = 'none'
    try:
        canonical = normalize_animation_effect(requested, allow_none=True, allow_modes=True)
    except ValueError as exc:
        warnings.append(f'{exc}; object animations disabled')
        canonical = None
    settings.animation = None if canonical is None else str(requested)

    duration = option('animation_duration')
    if duration is None:
        duration = animation_defaults.get('duration', 0.4)
    try:
        settings.animation_duration_ms = animation_seconds_to_milliseconds(
            duration, 'animation duration', allow_zero=False,
        )
    except ValueError as exc:
        warnings.append(f'{exc}; used 0.4s')
        settings.animation_duration_ms = 400

    stagger = option('animation_stagger')
    if stagger is None:
        stagger = animation_defaults.get('stagger', 0.2)
    try:
        settings.animation_stagger_ms = animation_seconds_to_milliseconds(
            stagger, 'animation stagger', allow_zero=True,
        )
    except ValueError as exc:
        warnings.append(f'{exc}; used 0.2s')

    trigger = option('animation_trigger')
    if trigger is None:
        trigger = animation_defaults.get('trigger', 'after-previous')
    try:
        settings.animation_trigger = normalize_animation_trigger(trigger)
    except ValueError as exc:
        warnings.append(f'{exc}; used after-previous')
    return settings


def _slide_transition(settings: MotionSettings, transition_cfg: dict[str, Any], slide: SlideMotion) -> None:
    """Append the DeckCraft transition commands of one slide's sidecar block."""
    warnings = slide.warnings

    request = settings.transition_request
    if not settings.cli_overrides.get('transition') and 'effect' in transition_cfg:
        request = transition_cfg['effect']
    kind = _transition_kind(request, warnings)

    duration_ms = settings.transition_duration_ms
    if not settings.cli_overrides.get('transition_duration') and 'duration' in transition_cfg:
        try:
            seconds = validate_seconds(
                transition_cfg['duration'], 'transition duration', allow_zero=kind is None,
            )
            duration_ms = int(round(seconds * 1000))
        except ValueError as exc:
            warnings.append(f'{exc}; used {duration_ms} ms')

    advance_ms = settings.auto_advance_ms
    if not settings.cli_overrides.get('auto_advance') and 'auto_advance' in transition_cfg:
        try:
            advance_ms = animation_seconds_to_milliseconds(
                transition_cfg['auto_advance'], 'transition auto_advance', allow_zero=True,
            )
        except ValueError as exc:
            warnings.append(f'{exc}; slide auto-advance dropped')

    deck_cfg = _section(_section(settings.config, 'defaults'), 'transition')
    inherits_deck = (
        not settings.cli_overrides.get('transition') and 'effect' not in transition_cfg
    )
    if (
        (transition_cfg.get('effect_options') and not settings.cli_overrides.get('transition'))
        or (inherits_deck and deck_cfg.get('effect_options'))
    ):
        warnings.append('transition effect_options are not mapped; the kind default option is used')
    for sound in (
        transition_cfg.get('sound'),
        deck_cfg.get('sound') if inherits_deck else None,
    ):
        if sound is not None:
            warnings.append(f'transition sound {sound!r} is not mapped (no DeckCraft command used here)')
            break
    if kind is not None:
        payload: dict[str, Any] = {'kind': kind, 'duration': duration_ms}
        option = _TRANSITION_OPTIONS.get(kind)
        if option:
            payload['option'] = option
        slide.commands.append(('transition.set', payload))
    if advance_ms is not None:
        slide.commands.append(('transition.timing', {'after': advance_ms}))


def _slide_animation_settings(
    settings: MotionSettings,
    slide_cfg: dict[str, Any],
    warnings: list[str],
) -> tuple[str | None, dict[str, Any], int, int, str]:
    """Slide-level animation effect, options, stagger/trigger/duration, per the upstream rules."""
    raw_slide = slide_cfg.get('animation')
    if raw_slide is not None and not isinstance(raw_slide, dict):
        warnings.append('animations.json slide animation must be an object; ignored')
        raw_slide = None
    anim_cfg = raw_slide or {}
    defaults = _section(_section(settings.config, 'defaults'), 'animation')
    resolved_cfg = resolve_slide_animation_config(defaults, anim_cfg)
    ignored = sorted(set(resolved_cfg) & set(_UNMAPPED_ANIMATION_FIELDS))
    if ignored:
        warnings.append(f'animation {", ".join(ignored)} not mapped; ignored')

    raw_effect = (
        settings.animation if settings.cli_overrides.get('animation')
        else resolved_cfg.get('effect', settings.animation)
    )
    try:
        effect, options = normalize_animation_effect_request(
            raw_effect, resolved_cfg.get('effect_options'), allow_none=True, allow_modes=True,
        )
    except ValueError as exc:
        warnings.append(f'animation effect: {exc}; object animations skipped for this slide')
        effect, options = None, {}

    duration_ms = settings.animation_duration_ms
    if not settings.cli_overrides.get('animation_duration') and 'duration' in anim_cfg:
        try:
            duration_ms = animation_seconds_to_milliseconds(
                anim_cfg['duration'], 'animation duration', allow_zero=False,
            )
        except ValueError as exc:
            warnings.append(f'{exc}; used {duration_ms} ms')
    stagger_ms = settings.animation_stagger_ms
    if not settings.cli_overrides.get('animation_stagger') and 'stagger' in anim_cfg:
        try:
            stagger_ms = animation_seconds_to_milliseconds(
                anim_cfg['stagger'], 'animation stagger', allow_zero=True,
            )
        except ValueError as exc:
            warnings.append(f'{exc}; used {stagger_ms} ms')
    trigger = settings.animation_trigger
    if not settings.cli_overrides.get('animation_trigger') and 'trigger' in anim_cfg:
        try:
            trigger = normalize_animation_trigger(anim_cfg['trigger'])
        except ValueError as exc:
            warnings.append(f'{exc}; used {trigger}')
    return effect, options, duration_ms, stagger_ms, trigger


def _slide_animations(
    settings: MotionSettings,
    slide_name: str,
    plan: Any,
    slide_cfg: dict[str, Any],
    slide: SlideMotion,
    rng: Random | None,
    offset: int,
) -> int:
    """Append this slide's animation rows to ``slide``; return the new mode offset."""
    warnings = slide.warnings
    groups_cfg = slide_cfg.get('groups')
    if groups_cfg is not None and not isinstance(groups_cfg, dict):
        warnings.append('animations.json slide groups must be an object; ignored')
        groups_cfg = None
    groups_cfg = groups_cfg or {}
    if 'morph' in slide_cfg:
        warnings.append('Morph pairs (animations.json morph) are not mapped; DeckCraft matches by shape name')

    targets = [group for group in plan.groups if not group.chrome or group.id in groups_cfg]
    if not targets and not plan.groups and 0 < len(plan.primitives) <= _PRIMITIVE_FALLBACK_CAP:
        targets = list(plan.primitives)
    target_ids: set[str] = set()
    for target in targets:
        if target.id in target_ids:
            warnings.append(
                f'animation target id {target.id!r} is used by more than one group; '
                'every row that names it animates the last group only',
            )
        target_ids.add(target.id)
    for group_id in groups_cfg:
        if group_id not in target_ids:
            warnings.append(
                f'animations.json references a missing or non-animatable group {group_id!r}; ignored',
            )
    if not targets:
        return offset

    effect, slide_options, duration_ms, stagger_ms, trigger = _slide_animation_settings(
        settings, slide_cfg, warnings,
    )
    try:
        if effect is None and not _explicit_groups(groups_cfg, slide_name):
            return offset
        rows = ordered_animation_effects(
            [target.id for target in targets], slide_name, groups_cfg, effect,
        )
    except ValueError as exc:
        warnings.append(f'{exc}; object animations skipped for this slide')
        return offset

    by_id = {target.id: target for target in targets}
    main_count = 0
    for seq_idx, row in enumerate(rows):
        group_cfg = row.config
        ignored = sorted(set(group_cfg) & set(_UNMAPPED_ANIMATION_FIELDS))
        if ignored:
            warnings.append(
                f'animation group {row.group_id!r}: {", ".join(ignored)} not mapped; ignored',
            )
        if group_cfg.get('trigger_shape') is not None:
            warnings.append(
                f'animation row for group {row.group_id!r} uses trigger_shape; '
                'not mapped, row skipped',
            )
            continue
        if 'effect' in group_cfg:
            try:
                upstream_request, effect_options = normalize_animation_effect_request(
                    group_cfg['effect'], group_cfg.get('effect_options'),
                    allow_none=True, allow_modes=True,
                )
            except ValueError as exc:
                warnings.append(f'animation effect: {exc}; row skipped for group {row.group_id!r}')
                continue
            if upstream_request in ANIMATION_MODES:
                upstream = pick_animation_effect(
                    str(upstream_request), seq_idx, offset, group_id=row.group_id, rng=rng,
                )
                effect_options = {}
            else:
                upstream = str(upstream_request)
        else:
            if 'effect_options' in group_cfg:
                try:
                    _effect, effect_options = normalize_animation_effect_request(
                        effect, group_cfg['effect_options'],
                        allow_none=True, allow_modes=True,
                    )
                except ValueError as exc:
                    warnings.append(
                        f'animation effect: {exc}; row skipped for group {row.group_id!r}',
                    )
                    continue
            else:
                effect_options = slide_options
            upstream = pick_animation_effect(
                str(effect), seq_idx, offset, group_id=row.group_id, rng=rng,
            )
        raw_trigger = group_cfg.get('trigger', trigger)
        try:
            resolved_trigger = normalize_animation_trigger(raw_trigger)
        except ValueError as exc:
            warnings.append(f'{exc}; used {trigger}')
            resolved_trigger = trigger
        default_delay = (
            stagger_ms
            if resolved_trigger == 'after-previous' and main_count > 0
            else 0
        )
        delay_ms = default_delay
        if 'delay' in group_cfg:
            try:
                delay_ms = animation_seconds_to_milliseconds(
                    group_cfg['delay'], 'animation delay', allow_zero=True,
                )
            except ValueError as exc:
                warnings.append(f'{exc}; used {default_delay} ms')
        item_duration = duration_ms
        if 'duration' in group_cfg:
            try:
                item_duration = animation_seconds_to_milliseconds(
                    group_cfg['duration'], 'animation duration', allow_zero=False,
                )
            except ValueError as exc:
                warnings.append(f'{exc}; used {duration_ms} ms')
        main_count += 1
        mapped = _deckcraft_effect(upstream, warnings)
        target = by_id.get(row.group_id)
        if mapped is None or target is None or not target.refs:
            continue
        payload: dict[str, Any] = {
            **mapped,
            'start': _START[resolved_trigger],
            'duration': item_duration,
            'delay': delay_ms,
        }
        option = _effect_option(mapped['effect'], effect_options, warnings, row.group_id)
        if option:
            payload['option'] = option
        slide.animations.append(AnimationRequest(payload, target.refs))

    if effect == 'mixed':
        mixed_count = sum(1 for row in rows if row.effect == 'mixed')
    elif effect == 'auto':
        mixed_count = len(rows)
    else:
        mixed_count = sum(
            1
            for seq_idx, row in enumerate(rows)
            if row.effect == 'auto' or (row.effect == 'mixed' and seq_idx > 0)
        )
    return offset + mixed_count


def slide_motion(
    settings: MotionSettings,
    slide_name: str,
    plan: Any,
    rng: Random | None = None,
    offset: int = 0,
) -> tuple[SlideMotion, int]:
    """Resolve DeckCraft transition and animation commands for one slide.

    ``plan`` is a converter ``PagePlan``: its top-level ``<g id>`` groups (or
    the top-level primitives fallback) carry the shape refs animation rows target.
    """
    slide = SlideMotion()
    slide_cfg = _slide_config(settings.config, slide_name)
    transition_cfg = slide_cfg.get('transition')
    if transition_cfg is not None and not isinstance(transition_cfg, dict):
        slide.warnings.append('animations.json slide transition must be an object; ignored')
        transition_cfg = {}
    _slide_transition(settings, transition_cfg or {}, slide)
    offset = _slide_animations(settings, slide_name, plan, slide_cfg, slide, rng, offset)
    return slide, offset
