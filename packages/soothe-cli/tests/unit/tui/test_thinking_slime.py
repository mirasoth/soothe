"""Pixel-slime thinking-row animation: sprites, hop logic, and widget wiring."""

from __future__ import annotations

import pytest

from soothe_cli.tui.widgets import slime as slime_module
from soothe_cli.tui.widgets.loading import LoadingWidget, TipRow
from soothe_cli.tui.widgets.slime import (
    _AUTO_ENCOUNTER_TICKS,
    _BRAILLE_BASE,
    _DOT_BITS,
    _GIRL_ABSENT_CHANCE,
    _HEART,
    _SLIME_GIRL_JUMP,
    _SLIME_GIRL_LAND,
    _SLIME_GIRL_SLEEP,
    _SLIME_JUMP,
    _SLIME_LAND,
    _SLIME_SLEEP,
    GIRL_RUN_FRAMES,
    GIRL_SLEEP_SPRITE,
    HEART_SPRITE,
    HEART_SPRITE_WIDTH,
    RUN_FRAMES,
    SLEEP_SPRITE,
    SLIME_SPRITE_WIDTH,
    DuetFrame,
    DuetPhase,
    SlimeDuet,
    SlimeRunner,
    SlimeState,
    _braille_sprite,
    run_duet_segment,
    sleeping_duet_segment,
)

_GRIDS = (
    _SLIME_JUMP,
    _SLIME_LAND,
    _SLIME_SLEEP,
    _SLIME_GIRL_JUMP,
    _SLIME_GIRL_LAND,
    _SLIME_GIRL_SLEEP,
    _HEART,
)


def _plain(renderable: object) -> str:
    """Extract plain text from a Content or plain-string renderable."""
    if hasattr(renderable, "plain"):
        return str(renderable.plain)  # type: ignore[attr-defined]
    return str(renderable)


def _segment(frame: DuetFrame, role: str) -> str | None:
    """Padded segment for `role` in a frame, or `None` when not rendered."""
    return next((segment for frame_role, segment in frame.actors if frame_role == role), None)


@pytest.fixture(autouse=True)
def _deterministic_duet(monkeypatch: pytest.MonkeyPatch) -> None:
    """No near-misses and no absences unless a test opts in."""
    monkeypatch.setattr(slime_module, "_chance", lambda probability: False)


# ---------------------------------------------------------------------------
# Sprite authoring invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("grid", _GRIDS)
def test_pixel_grids_are_four_rows_of_equal_even_width(grid: tuple[str, ...]) -> None:
    """Pixel grids must be 4 rows of equal even width so braille cells tile exactly."""
    assert len(grid) == 4
    widths = {len(row) for row in grid}
    assert len(widths) == 1
    width = widths.pop()
    assert width % 2 == 0
    assert any("#" in row for row in grid)


def test_braille_sprite_converts_known_grid() -> None:
    """A 2x4 grid maps to one cell with the expected dot bits."""
    sprite = _braille_sprite(("#.", "..", ".#", ".."))
    assert len(sprite) == 1
    # dot1 (row0 left) + dot6 (row2 right)
    assert sprite == chr(0x2800 + 0x01 + 0x20)


@pytest.mark.parametrize("grid", _GRIDS)
def test_braille_sprite_round_trips_pixel_grids(grid: tuple[str, ...]) -> None:
    """Decoding an authored sprite back to pixels must reproduce the grid."""
    sprite = _braille_sprite(grid)
    width = len(grid[0])
    for cy in range(4):
        for px in range(width):
            bit = _DOT_BITS[cy][px % 2]
            on = (ord(sprite[px // 2]) - _BRAILLE_BASE) & bit != 0
            assert on == (grid[cy][px] == "#")


def test_sprite_widths() -> None:
    """Geometry math needs sane sprite widths (hop 4 cells, sleep 7 cells)."""
    assert SLIME_SPRITE_WIDTH == 4
    assert len(RUN_FRAMES) == 2
    assert len(SLEEP_SPRITE) == 7
    assert len(GIRL_RUN_FRAMES) == 2
    assert len(GIRL_SLEEP_SPRITE) == 7
    assert HEART_SPRITE_WIDTH == 3


def test_girl_sprites_differ_from_hero_on_distinct_poses() -> None:
    """Bow pixels distinguish the girl's stretch and sleep poses from the hero's."""
    assert GIRL_RUN_FRAMES[0] != RUN_FRAMES[0]
    assert GIRL_SLEEP_SPRITE != SLEEP_SPRITE


# ---------------------------------------------------------------------------
# SlimeRunner hop logic
# ---------------------------------------------------------------------------


def test_runner_places_slime_at_left_edge_on_first_advance() -> None:
    """First advance parks the slime right after the status hint, hopping right."""
    runner = SlimeRunner()
    runner.advance(min_x=30, max_x=60)
    assert runner.placed
    assert runner.x == 30
    assert runner.facing == 1


def test_runner_bounces_between_edges() -> None:
    """The slime hops right, flips at the right edge, and returns to the left edge."""
    runner = SlimeRunner()
    min_x, max_x = 10, 13
    runner.advance(min_x, max_x)
    assert runner.x == 10
    runner.advance(min_x, max_x)
    assert runner.x == 11
    runner.advance(min_x, max_x)
    runner.advance(min_x, max_x)
    runner.advance(min_x, max_x)
    assert runner.facing == -1
    assert runner.x == 12
    runner.advance(min_x, max_x)
    runner.advance(min_x, max_x)
    assert runner.x == 10
    runner.advance(min_x, max_x)
    assert runner.facing == 1


def test_runner_alternates_hop_frames() -> None:
    """Each hop toggles between the stretch and squash sprites."""
    runner = SlimeRunner()
    runner.advance(0, 80)
    assert runner.sprite() == RUN_FRAMES[0]
    runner.advance(0, 80)
    assert runner.sprite() == RUN_FRAMES[1]
    runner.advance(0, 80)
    assert runner.sprite() == RUN_FRAMES[0]


def test_runner_holds_still_when_row_is_too_narrow() -> None:
    """No room means no placement and no movement."""
    runner = SlimeRunner()
    runner.advance(min_x=30, max_x=20)
    assert not runner.placed
    runner.advance(min_x=30, max_x=20)
    assert not runner.placed


def test_runner_restores_position_from_sleep_snapshot() -> None:
    """A woken slime resumes from where it dozed off, hopping right."""
    runner = SlimeRunner(SlimeState(x=42))
    assert runner.placed
    runner.advance(min_x=5, max_x=60)
    assert runner.x == 43
    assert runner.facing == 1


def test_runner_step_toward_walks_and_reports_arrival() -> None:
    """`step_toward` walks one cell per tick and reports when the target is reached."""
    runner = SlimeRunner(SlimeState(x=10))
    assert runner.step_toward(12, min_x=5, max_x=20) is False
    assert runner.x == 11
    assert runner.step_toward(12, min_x=5, max_x=20) is True
    assert runner.x == 12
    # Already at the target: stays put but still reports arrival.
    assert runner.step_toward(12, min_x=5, max_x=20) is True


# ---------------------------------------------------------------------------
# SlimeDuet encounter story
# ---------------------------------------------------------------------------


def test_duet_wanders_in_two_halves_without_heart() -> None:
    """During WANDER the hero roams left of the meet anchor, the girl right of it."""
    duet = SlimeDuet()
    prefix_cells, width = 30, 80
    min_x = prefix_cells + 2
    max_x = width - SLIME_SPRITE_WIDTH
    duet_span = 2 * SLIME_SPRITE_WIDTH + HEART_SPRITE_WIDTH
    meet_x = min_x + ((max_x - min_x + 1) - duet_span) // 2
    girl_min_x = meet_x + SLIME_SPRITE_WIDTH + HEART_SPRITE_WIDTH
    frame = run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
    assert frame is not None
    assert _segment(frame, "hero") is not None
    assert _segment(frame, "hero").endswith(RUN_FRAMES[0])  # type: ignore[union-attr]
    assert _segment(frame, "girl") is not None
    assert _segment(frame, "girl").endswith(GIRL_RUN_FRAMES[0])  # type: ignore[union-attr]
    assert _segment(frame, "heart") is None
    assert duet.phase is DuetPhase.WANDER
    for _ in range(10):
        run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
        assert duet.hero_x <= meet_x
        assert duet.girl_x is not None and duet.girl_x >= girl_min_x


def test_duet_degrades_to_hero_only_on_narrow_rows() -> None:
    """A row too small for hero + heart + girl hides the girl but keeps the hero."""
    duet = SlimeDuet()
    frame = run_duet_segment(duet, prefix_cells=30, width=40, advance=True)
    assert frame is not None
    assert _segment(frame, "hero") is not None
    assert _segment(frame, "girl") is None
    assert _segment(frame, "heart") is None
    assert duet.girl_x is None


def test_duet_hidden_when_row_too_narrow_for_hero() -> None:
    """No room at all means no segments."""
    duet = SlimeDuet()
    assert run_duet_segment(duet, prefix_cells=40, width=40, advance=True) is None


def test_duet_encounter_walks_meets_celebrates_and_cooldowns() -> None:
    """request_encounter drives APPROACH → MEET → CELEBRATE → WANDER with a cooldown."""
    duet = SlimeDuet()
    prefix_cells, width = 30, 80
    min_x = prefix_cells + 2
    max_x = width - SLIME_SPRITE_WIDTH
    duet_span = 2 * SLIME_SPRITE_WIDTH + HEART_SPRITE_WIDTH
    meet_x = min_x + ((max_x - min_x + 1) - duet_span) // 2
    girl_min_x = meet_x + SLIME_SPRITE_WIDTH + HEART_SPRITE_WIDTH
    # Place both slimes first.
    run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
    assert duet.request_encounter() is True

    # APPROACH: both walk to the meet anchors, hop frames toggling.
    for _ in range(40):
        run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
        if duet.phase is not DuetPhase.APPROACH:
            break
    assert duet.phase is DuetPhase.MEET
    assert duet.hero_x == meet_x
    assert duet.girl_x == girl_min_x

    # MEET: heart floats between them, both squash.
    frame = run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
    assert frame is not None
    assert _segment(frame, "heart") == HEART_SPRITE
    assert _segment(frame, "hero").endswith(RUN_FRAMES[1])  # type: ignore[union-attr]
    assert _segment(frame, "girl").endswith(GIRL_RUN_FRAMES[1])  # type: ignore[union-attr]

    # CELEBRATE: synchronized stretch hop, heart still up.
    run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
    assert duet.phase is DuetPhase.CELEBRATE
    frame = run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
    assert frame is not None
    assert _segment(frame, "heart") == HEART_SPRITE
    assert _segment(frame, "hero").endswith(RUN_FRAMES[0])  # type: ignore[union-attr]

    # Back to WANDER; heart gone; an immediate encounter request is cooled down.
    run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
    assert duet.phase is DuetPhase.WANDER
    frame = run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
    assert frame is not None
    assert _segment(frame, "heart") is None
    assert duet.request_encounter() is False


def test_duet_request_encounter_ignored_before_placement() -> None:
    """No encounter until both slimes have appeared on the row."""
    duet = SlimeDuet()
    assert duet.request_encounter() is False


def test_duet_auto_encounters_after_long_wander() -> None:
    """Wandering long enough starts an approach without an explicit request."""
    duet = SlimeDuet()
    for _ in range(_AUTO_ENCOUNTER_TICKS + 1):
        run_duet_segment(duet, prefix_cells=30, width=80, advance=True)
        if duet.phase is not DuetPhase.WANDER:
            break
    assert duet.phase is DuetPhase.APPROACH


def test_duet_serial_advances_per_tick() -> None:
    """The serial counter increments on every advance so renders can be memoized."""
    duet = SlimeDuet()
    run_duet_segment(duet, prefix_cells=30, width=80, advance=True)
    first = duet.serial
    run_duet_segment(duet, prefix_cells=30, width=80, advance=True)
    assert duet.serial == first + 1


def test_duet_hero_sprite_seated_pose() -> None:
    """`seated` renders the squashed pose regardless of the phase."""
    duet = SlimeDuet()
    run_duet_segment(duet, prefix_cells=30, width=80, advance=True)
    assert duet.hero_sprite(seated=True) == RUN_FRAMES[1]
    assert duet.girl_sprite(seated=True) == GIRL_RUN_FRAMES[1]


def test_duet_pass_by_crosses_and_swaps_sides(monkeypatch: pytest.MonkeyPatch) -> None:
    """A near-miss brushes them past each other and swaps their wander halves."""
    monkeypatch.setattr(
        slime_module, "_chance", lambda probability: probability > _GIRL_ABSENT_CHANCE
    )
    duet = SlimeDuet()
    prefix_cells, width = 30, 80
    min_x = prefix_cells + 2
    max_x = width - SLIME_SPRITE_WIDTH
    duet_span = 2 * SLIME_SPRITE_WIDTH + HEART_SPRITE_WIDTH
    meet_x = min_x + ((max_x - min_x + 1) - duet_span) // 2
    girl_min_x = meet_x + SLIME_SPRITE_WIDTH + HEART_SPRITE_WIDTH
    run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
    assert duet.request_encounter() is True

    for _ in range(40):
        run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
        if duet.phase is DuetPhase.WANDER:
            break
    assert duet.phase is DuetPhase.WANDER
    # They crossed: the hero now lives on the right, the girl on the left.
    assert duet.hero_x == girl_min_x
    assert duet.girl_x == meet_x
    frame = run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
    assert frame is not None
    assert _segment(frame, "heart") is None
    # Cooldown still applies after a near-miss.
    assert duet.request_encounter() is False

    # Wandering continues inside the swapped halves (hero right, girl left).
    for _ in range(10):
        run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
        assert duet.hero_x >= girl_min_x
        assert duet.girl_x is not None and duet.girl_x <= meet_x

    # Wait out the cooldown — the next near-miss encounter crosses them back
    # to their original halves.
    for _ in range(50):
        run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
        if duet.phase is DuetPhase.APPROACH:
            break
    assert duet.phase is DuetPhase.APPROACH
    for _ in range(40):
        run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
        if duet.phase is DuetPhase.WANDER:
            break
    assert duet.hero_x == meet_x
    assert duet.girl_x == girl_min_x


def test_duet_girl_absent_at_start_then_walks_back_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rolled absence keeps the girl off-row; the hero roams the full row."""
    monkeypatch.setattr(
        slime_module, "_chance", lambda probability: probability <= _GIRL_ABSENT_CHANCE
    )
    monkeypatch.setattr(slime_module, "_absent_duration", lambda: 3)
    duet = SlimeDuet()
    assert duet.girl_x is None

    prefix_cells, width = 30, 80
    min_x = prefix_cells + 2
    max_x = width - SLIME_SPRITE_WIDTH
    duet_span = 2 * SLIME_SPRITE_WIDTH + HEART_SPRITE_WIDTH
    meet_x = min_x + ((max_x - min_x + 1) - duet_span) // 2
    girl_min_x = meet_x + SLIME_SPRITE_WIDTH + HEART_SPRITE_WIDTH

    # Three absent ticks: girl hidden while the countdown runs, hero free to
    # roam the whole row; the third tick's end places her at the right edge.
    for _ in range(2):
        run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
        assert duet.girl_x is None
        assert duet.hero_x <= max_x
        assert duet.request_encounter() is False
    # Third tick ends the absence: she is placed at the right edge.
    run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
    # Absence over: she walks in from the right edge.
    assert duet.phase is DuetPhase.ENTER
    assert duet.girl_x == max_x
    for _ in range(60):
        run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
        if duet.phase is DuetPhase.WANDER:
            break
    assert duet.phase is DuetPhase.WANDER
    assert duet.girl_x == girl_min_x


def test_duet_girl_exits_after_celebration(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a celebration the girl may walk off the edge for a while."""
    # Roll order: initial absence (no), pass-by (no), post-celebration absence (yes).
    rolls = iter([False, False, True])
    monkeypatch.setattr(slime_module, "_chance", lambda probability: next(rolls))
    monkeypatch.setattr(slime_module, "_absent_duration", lambda: 2)
    duet = SlimeDuet()
    prefix_cells, width = 30, 80
    run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
    assert duet.request_encounter() is True
    for _ in range(40):
        run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
        if duet.phase is DuetPhase.WANDER:
            break
    # The stub answers True only for the absence roll (== chance), so the
    # encounter met (no pass-by) and the girl now walks off the right edge.
    assert duet.phase is DuetPhase.EXIT
    for _ in range(30):
        run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
        if duet.girl_x is None:
            break
    assert duet.girl_x is None
    # Two absent ticks, then she walks back in.
    assert duet.phase is DuetPhase.WANDER
    run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
    run_duet_segment(duet, prefix_cells=prefix_cells, width=width, advance=True)
    assert duet.phase is DuetPhase.ENTER
    assert duet.girl_x is not None


# ---------------------------------------------------------------------------
# Sleeping-pair segment builders
# ---------------------------------------------------------------------------


def test_sleep_segment_rests_at_saved_column_with_girl_beside() -> None:
    """The hero stays at the captured column; the girl curls up right of it."""
    frame = sleeping_duet_segment(SlimeState(x=40), prefix_cells=10, width=80)
    assert frame is not None
    assert _segment(frame, "hero") == " " * 30 + SLEEP_SPRITE
    assert _segment(frame, "girl") == " " + GIRL_SLEEP_SPRITE
    assert _segment(frame, "heart") is None


def test_sleep_segment_shifts_right_when_tip_grows_over_it() -> None:
    """A longer tip nudges the sleeping pair right instead of overlapping it."""
    frame = sleeping_duet_segment(SlimeState(x=5), prefix_cells=20, width=80)
    assert frame is not None
    # Starts at min_x = prefix + 1, i.e. one gap column after the tip text.
    assert _segment(frame, "hero") == " " + SLEEP_SPRITE


def test_sleep_segment_girl_hidden_when_only_hero_fits() -> None:
    """A row that fits the hero but not the pair hides the girl."""
    # pair width = 7 + 1 + 7 = 15 → prefix 26, width 38 leaves hero at 27..33, pair needs 27..41.
    frame = sleeping_duet_segment(SlimeState(x=27), prefix_cells=26, width=38)
    assert frame is not None
    assert _segment(frame, "hero") is not None
    assert _segment(frame, "girl") is None


def test_sleep_segment_fully_hidden_when_row_tiny() -> None:
    """Not even the hero fits."""
    assert sleeping_duet_segment(SlimeState(x=2), prefix_cells=34, width=38) is None


# ---------------------------------------------------------------------------
# Widget wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_loading_widget_renders_duet_after_hint() -> None:
    """Both slimes hop to the right of the status hint on the thinking row."""
    from textual.app import App, ComposeResult
    from textual.containers import Container

    class _Harness(App[None]):
        def compose(self) -> ComposeResult:
            yield Container(id="thinking-status")

    app = _Harness()
    async with app.run_test(size=(100, 10)) as pilot:
        container = app.query_one("#thinking-status", Container)
        widget = LoadingWidget("Thinking")
        await container.mount(widget)
        await pilot.pause(0.3)

        content = widget._build_content().plain
        slime_index = next((content.find(f) for f in RUN_FRAMES if content.find(f) != -1), -1)
        assert slime_index != -1, content
        girl_index = next((content.find(f) for f in GIRL_RUN_FRAMES if content.find(f) != -1), -1)
        assert girl_index != -1, content
        # Right of " <spinner> Thinking... · <elapsed>s" — never over the hint.
        assert slime_index > len(" Thinking... ")
        assert girl_index > slime_index

        dormant = widget.dormant_duet_state()
        assert dormant is not None


@pytest.mark.asyncio
async def test_loading_widget_activate_status_starts_encounter() -> None:
    """A phase-label change (step boundary) makes the girl start an approach."""
    from textual.app import App, ComposeResult
    from textual.containers import Container

    class _Harness(App[None]):
        def compose(self) -> ComposeResult:
            yield Container(id="thinking-status")

    app = _Harness()
    async with app.run_test(size=(100, 10)) as pilot:
        container = app.query_one("#thinking-status", Container)
        widget = LoadingWidget("Thinking")
        await container.mount(widget)
        await pilot.pause(0.3)
        widget.activate_status("Reading files", show_interrupt_hint=False)
        assert widget._duet.phase is DuetPhase.APPROACH


@pytest.mark.asyncio
async def test_loading_widget_without_goal_shows_no_slimes() -> None:
    """`animate_slime=False` (no goal submitted yet) renders no slimes at all.

    The daemon-connect wait is an idle row: the spinner still animates, but
    the duet must neither render nor advance, and the row hands nothing to
    the tip row when it is removed.
    """
    from textual.app import App, ComposeResult
    from textual.containers import Container

    class _Harness(App[None]):
        def compose(self) -> ComposeResult:
            yield Container(id="thinking-status")

    app = _Harness()
    async with app.run_test(size=(100, 10)) as pilot:
        container = app.query_one("#thinking-status", Container)
        widget = LoadingWidget("Waiting", animate_slime=False)
        await container.mount(widget)
        await pilot.pause(0.3)

        content = widget._build_content().plain
        for sprite in (*RUN_FRAMES, *GIRL_RUN_FRAMES, SLEEP_SPRITE, GIRL_SLEEP_SPRITE):
            assert sprite not in content, content

        serial = widget._duet.serial
        widget._update_animation()
        widget._update_animation()
        assert widget._duet.serial == serial

        assert widget.dormant_duet_state() is None


@pytest.mark.asyncio
async def test_set_animate_slime_toggles_duet_rendering() -> None:
    """A widget created while idle starts animating once a goal turn reuses it."""
    from textual.app import App, ComposeResult
    from textual.containers import Container

    class _Harness(App[None]):
        def compose(self) -> ComposeResult:
            yield Container(id="thinking-status")

    app = _Harness()
    async with app.run_test(size=(100, 10)) as pilot:
        container = app.query_one("#thinking-status", Container)
        widget = LoadingWidget("Waiting", animate_slime=False)
        await container.mount(widget)
        await pilot.pause(0.3)

        widget.set_animate_slime(True)
        await pilot.pause()
        content = widget._build_content(advance_slime=True).plain
        slime_index = next((content.find(f) for f in RUN_FRAMES if content.find(f) != -1), -1)
        assert slime_index != -1, content
        assert widget.dormant_duet_state() is not None

        widget.set_animate_slime(False)
        await pilot.pause()
        assert widget.dormant_duet_state() is None
        content = widget._build_content().plain
        for sprite in (*RUN_FRAMES, *GIRL_RUN_FRAMES):
            assert sprite not in content, content


@pytest.mark.asyncio
async def test_tip_row_parks_sleeping_pair_and_hands_it_back() -> None:
    """The tip row shows the sleeping pair, and take_slime_state clears it."""
    from textual.app import App, ComposeResult
    from textual.containers import Container

    class _Harness(App[None]):
        def compose(self) -> ComposeResult:
            yield Container(id="thinking-status")

    app = _Harness()
    async with app.run_test(size=(100, 10)) as pilot:
        container = app.query_one("#thinking-status", Container)
        tip_row = TipRow()
        await container.mount(tip_row)
        tip_row.set_tip("rotate tips freely")
        await pilot.pause()

        state = SlimeState(x=60)
        tip_row.display_sleeping_duet(state)
        await pilot.pause()
        rendered = _plain(tip_row.render())
        assert SLEEP_SPRITE in rendered
        assert GIRL_SLEEP_SPRITE in rendered

        handed_back = tip_row.take_slime_state()
        assert handed_back == state
        await pilot.pause()
        rendered = _plain(tip_row.render())
        assert SLEEP_SPRITE not in rendered


@pytest.mark.asyncio
async def test_sleeping_pair_survives_hidden_handoff() -> None:
    """Handoff while the tip row is hidden must show the pair once re-shown.

    Loop end parks the duet while the spinner owns the row (tip row
    `display=False`, `content_size.width == 0`); the show-time repaint must
    lay the pair out against the real width.
    """
    from textual.app import App, ComposeResult
    from textual.containers import Container

    class _Harness(App[None]):
        def compose(self) -> ComposeResult:
            yield Container(id="thinking-status")

    app = _Harness()
    async with app.run_test(size=(80, 10)) as pilot:
        container = app.query_one("#thinking-status", Container)
        tip_row = TipRow()
        await container.mount(tip_row)
        tip_row.set_tip("rotate tips freely")
        await pilot.pause()

        # Loop active: the caller hides the tip row before the spinner mounts.
        tip_row.display = False
        await pilot.pause()
        tip_row.display_sleeping_duet(SlimeState(x=30))
        await pilot.pause()
        # Hidden render has no reliable width — the pair is only guaranteed
        # after the row becomes visible again.
        tip_row.display = True
        await pilot.pause()
        rendered = _plain(tip_row.render())
        assert SLEEP_SPRITE in rendered, rendered
        assert GIRL_SLEEP_SPRITE in rendered, rendered


@pytest.mark.asyncio
async def test_long_tip_truncates_to_make_room_for_sleeping_pair() -> None:
    """Decorative tips yield room for the pair; the stored tip stays intact."""
    from textual.app import App, ComposeResult
    from textual.containers import Container

    class _Harness(App[None]):
        def compose(self) -> ComposeResult:
            yield Container(id="thinking-status")

    app = _Harness()
    async with app.run_test(size=(80, 10)) as pilot:
        container = app.query_one("#thinking-status", Container)
        tip_row = TipRow()
        await container.mount(tip_row)
        long_tip = "Press ctrl+x to compose prompts in your external editor instead"
        tip_row.set_tip(long_tip)
        await pilot.pause()
        tip_row.display = False
        await pilot.pause()
        tip_row.display_sleeping_duet(SlimeState(x=30))
        tip_row.display = True
        await pilot.pause()

        rendered = _plain(tip_row.render())
        assert SLEEP_SPRITE in rendered, rendered
        assert GIRL_SLEEP_SPRITE in rendered, rendered
        # Only the render is trimmed; the stored tip rotates back untouched.
        assert tip_row._tip_text == long_tip


@pytest.mark.asyncio
async def test_notification_keeps_full_text_without_pair() -> None:
    """Notices never truncate — the pair waits off-row when there is no room."""
    from textual.app import App, ComposeResult
    from textual.containers import Container

    class _Harness(App[None]):
        def compose(self) -> ComposeResult:
            yield Container(id="thinking-status")

    app = _Harness()
    async with app.run_test(size=(60, 10)) as pilot:
        container = app.query_one("#thinking-status", Container)
        tip_row = TipRow()
        await container.mount(tip_row)
        notice = "Daemon connection lost; retrying with backoff — check the logs"
        tip_row.set_notification(notice)
        await pilot.pause()
        tip_row.display_sleeping_duet(SlimeState(x=30))
        await pilot.pause()

        rendered = _plain(tip_row.render())
        assert notice in rendered, rendered
        assert SLEEP_SPRITE not in rendered
