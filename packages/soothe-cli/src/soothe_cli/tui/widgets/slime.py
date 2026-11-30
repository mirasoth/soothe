"""Pixel-art slime duet playing out across the thinking row's blank space.

Two slimes share the blank area right of the status hint: the green hero
hops the left half, the pink slime girl the right half. Occasionally they
approach each other — usually squashing together around a floating heart
and celebrating with a synchronized stretch hop, but sometimes they lose
nerve, brush past each other at the center, and keep going: each ends up
on the other's side of the row until the next encounter swaps them back.
After a celebration the girl may also wander off the right edge for a
while; while she is away the hero has the whole row to himself, and she
walks back in from the edge later. While the loop runs the duet keeps
hopping; when the loop ends both are handed to the tip row and doze off,
flattened, where they stopped — the girl curled up right next to the hero.

Sprites are authored as ASCII pixel grids (``#`` / ``.``) and converted to
braille characters at import time — each braille cell encodes a 2x4 pixel
block, so a single text row renders a 4-pixel-tall sprite.
"""

from __future__ import annotations

import enum
import random
from dataclasses import dataclass
from typing import Final

FILLED: Final = "#"
"""Pixel-on marker used inside the ASCII sprite grids."""

_BRAILLE_BASE: Final = 0x2800
"""Unicode base of the braille patterns block."""

# Braille dot bits per pixel row (left-column bit, right-column bit).
_DOT_BITS: Final = (
    (0x01, 0x08),
    (0x02, 0x10),
    (0x04, 0x20),
    (0x40, 0x80),
)


def _braille_sprite(rows: tuple[str, ...]) -> str:
    """Convert an ASCII pixel grid into a single-row braille string.

    Args:
    rows: Pixel rows (top to bottom), each ``#`` or ``.``. The height must
    not exceed 4 (one braille cell is 4 pixels tall).

    Returns:
    One braille character per 2-pixel-wide column of the grid.
    """
    width = len(rows[0])
    cells: list[str] = []
    for cx in range(0, width, 2):
        bits = 0
        for cy, row in enumerate(rows):
            for dx in (0, 1):
                px = cx + dx
                if px < width and row[px] == FILLED:
                    bits |= _DOT_BITS[cy][dx]
        cells.append(chr(_BRAILLE_BASE + bits))
    return "".join(cells)


# ---------------------------------------------------------------------------
# Hero slime (green)
# ---------------------------------------------------------------------------

# Mid-hop: stretched tall with eyes, bottom-anchored. 8x4 pixels (renders 4
# cells wide). The slime is symmetric — no facing variants.
_SLIME_JUMP: Final = (
    "..####..",
    ".#.##.#.",
    "########",
    "########",
)

# Squashed on landing: eyes ride down with the squash.
_SLIME_LAND: Final = (
    "........",
    "..####..",
    "##.##.##",
    "########",
)

# Dozing pose: flattened solid (eyes closed) with a baked-in "z" floating
# above-right. 14x4 pixels (renders 7 cells wide).
_SLIME_SLEEP: Final = (
    "..........###.",
    "..####.....#..",
    "########..###.",
    "########......",
)

RUN_FRAMES: Final = (_braille_sprite(_SLIME_JUMP), _braille_sprite(_SLIME_LAND))
"""Alternating hop frames (stretch, squash)."""

SLEEP_SPRITE: Final = _braille_sprite(_SLIME_SLEEP)

SLIME_SPRITE_WIDTH: Final = len(RUN_FRAMES[0])
"""Display width (in terminal cells) of the hopping slime."""


# ---------------------------------------------------------------------------
# Slime girl (pink)
# ---------------------------------------------------------------------------

# Mid-hop: two bow dots ride on top of the head.
_SLIME_GIRL_JUMP: Final = (
    "..#..#..",
    ".#.##.#.",
    "########",
    "########",
)

# Squashed on landing: the bow flattens away, eyes ride down (same shape as
# the hero's land frame — color carries the identity when squashed).
_SLIME_GIRL_LAND: Final = (
    "........",
    "..####..",
    "##.##.##",
    "########",
)

# Dozing pose: flattened with bow pixels still visible + a floating "z".
_SLIME_GIRL_SLEEP: Final = (
    "..........###.",
    ".#.##.#....#..",
    "########..###.",
    "########......",
)

GIRL_RUN_FRAMES: Final = (
    _braille_sprite(_SLIME_GIRL_JUMP),
    _braille_sprite(_SLIME_GIRL_LAND),
)
"""Alternating hop frames for the slime girl (stretch, squash)."""

GIRL_SLEEP_SPRITE: Final = _braille_sprite(_SLIME_GIRL_SLEEP)

# Heart shown between the pair while they meet. 6x4 pixels (3 cells wide).
_HEART: Final = (
    ".#..#.",
    "######",
    "######",
    "..##..",
)

HEART_SPRITE: Final = _braille_sprite(_HEART)

HEART_SPRITE_WIDTH: Final = len(HEART_SPRITE)
"""Display width (in terminal cells) of the heart sprite."""


@dataclass(frozen=True, slots=True)
class SlimeState:
    """Snapshot of the duet's hero position so it can doze off where it stopped.

    Attributes:
    x: Content column where the hero sprite starts.
    """

    x: int


@dataclass(frozen=True, slots=True)
class DuetFrame:
    """One rendered frame of the duet as padded left-to-right segments.

    Attributes:
    actors: `(role, segment)` pairs ordered by column — roles are
    `"hero"` / `"girl"` / `"heart"`, so consumers can color each actor
    regardless of which side of the row it currently occupies.
    """

    actors: tuple[tuple[str, str], ...]


ROLE_HERO: Final = "hero"
ROLE_GIRL: Final = "girl"
ROLE_HEART: Final = "heart"


class DuetPhase(enum.Enum):
    """Phases of the encounter story between the two slimes."""

    WANDER = "wander"
    """Each slime bounces inside its own half of the row (hero alone when the girl is away)."""
    APPROACH = "approach"
    """Both slimes walk toward the meet anchor at the row's center."""
    MEET = "meet"
    """Both squash around the heart between them."""
    CELEBRATE = "celebrate"
    """Both stretch-hop in sync, heart still floating."""
    ENTER = "enter"
    """The girl walks back in from the right edge after an absence."""
    EXIT = "exit"
    """The girl walks off the right edge to be away for a while."""


_AUTO_ENCOUNTER_TICKS: Final = 40
"""Wander ticks (≈8s at 5fps) before the slimes seek each other out."""

_ENCOUNTER_COOLDOWN_TICKS: Final = 30
"""Wander ticks after an encounter before another one may start."""

_MEET_TICKS: Final = 2
_CELEBRATE_TICKS: Final = 2

_PASS_BY_CHANCE: Final = 0.3
"""Chance an encounter ends in a shy near-miss instead of a heart."""

_GIRL_ABSENT_CHANCE: Final = 0.25
"""Chance the girl walks off after a celebration (and at duet start)."""

_GIRL_ABSENT_TICKS_MIN: Final = 20
_GIRL_ABSENT_TICKS_MAX: Final = 900
"""Absence span in ticks (4–180s at 5fps) when the girl walks off."""


def _chance(probability: float) -> bool:
    """Roll `True` with `probability` likelihood."""
    return random.random() < probability


def _absent_duration() -> int:
    """Roll how long the girl stays away, in ticks."""
    return random.randint(_GIRL_ABSENT_TICKS_MIN, _GIRL_ABSENT_TICKS_MAX)


class SlimeRunner:
    """Hop-and-frame state machine for one bouncing slime.

    Tracks the sprite's column within its range and flips direction at both
    edges.
    """

    def __init__(
        self, state: SlimeState | None = None, *, frames: tuple[str, ...] = RUN_FRAMES
    ) -> None:
        """Initialize from a previous snapshot (e.g. the spot where it dozed off).

        Args:
        state: Restored position, or `None` to start fresh.
        frames: Hop frame pair to cycle; the girl passes `GIRL_RUN_FRAMES`.
        """
        self._frames = frames
        self._x: int = state.x if state is not None else 0
        self._facing: int = 1
        self._frame: int = 0
        self._placed: bool = state is not None

    @property
    def x(self) -> int:
        """Current content column where the sprite starts."""
        return self._x

    @property
    def facing(self) -> int:
        """+1 while hopping right, -1 while hopping left."""
        return self._facing

    @property
    def placed(self) -> bool:
        """Whether the slime has ever had room to appear on the row."""
        return self._placed

    def advance(self, min_x: int, max_x: int) -> None:
        """Move one cell within `[min_x, max_x]`, bouncing at both edges.

        Args:
        min_x: Leftmost sprite start column.
        max_x: Rightmost sprite start column.
        """
        if max_x < min_x:
            return  # Not enough room on this row — hold still.
        if not self._placed:
            self._x = min_x
            self._facing = 1
            self._placed = True
            return
        self._frame ^= 1
        nxt = self._x + self._facing
        if nxt > max_x:
            self._facing = -1
            nxt = self._x - 1
        elif nxt < min_x:
            self._facing = 1
            nxt = self._x + 1
        self._x = max(min_x, min(max_x, nxt))

    def step_toward(self, target: int, min_x: int, max_x: int) -> bool:
        """Move one cell toward `target`, toggling the hop frame.

        Args:
        target: Sprite start column to walk to.
        min_x: Leftmost sprite start column.
        max_x: Rightmost sprite start column.

        Returns:
        `True` when the slime is standing on the target column.
        """
        if max_x < min_x or not self._placed:
            return False
        self._frame ^= 1
        if self._x == target:
            return True
        self._facing = 1 if target > self._x else -1
        self._x = max(min_x, min(max_x, self._x + self._facing))
        return self._x == target

    def sprite(self) -> str:
        """Get the braille sprite for the current hop frame."""
        return self._frames[self._frame]

    def state(self) -> SlimeState:
        """Snapshot the current position."""
        return SlimeState(x=self._x)


class SlimeDuet:
    """Encounter-story state machine for the hero + girl slime pair.

    The hero roams the left half of the blank area, the girl the right
    half; encounters walk them to the row's center meet anchor where they
    squash around a heart and celebrate before wandering apart.
    """

    def __init__(self, state: SlimeState | None = None) -> None:
        """Initialize from a previous hero snapshot (the girl re-enters fresh).

        Args:
        state: Restored hero position, or `None` to start from the left edge.
        """
        self._hero = SlimeRunner(state)
        self._girl = SlimeRunner(frames=GIRL_RUN_FRAMES)
        self._girl_x: int | None = None
        self._phase = DuetPhase.WANDER
        self._phase_ticks = 0
        self._cooldown = 0
        self._wander_ticks = 0
        self._serial = 0
        self._pass_by = False
        self._swapped = False
        self._absent_ticks = _absent_duration() if _chance(_GIRL_ABSENT_CHANCE) else 0

    @property
    def phase(self) -> DuetPhase:
        """Current story phase."""
        return self._phase

    @property
    def hero_x(self) -> int:
        """Content column where the hero sprite starts."""
        return self._hero.x

    @property
    def girl_x(self) -> int | None:
        """Content column where the girl sprite starts, or `None` when hidden."""
        return self._girl_x

    @property
    def heart_visible(self) -> bool:
        """Whether the heart floats between the pair this phase."""
        return self._phase in (DuetPhase.MEET, DuetPhase.CELEBRATE)

    @property
    def serial(self) -> int:
        """Monotonic tick counter (changes on every `advance`)."""
        return self._serial

    def request_encounter(self) -> bool:
        """Ask the pair to meet at the center (ignored outside WANDER/cooldown).

        Most encounters end in a heart meeting, but some roll as a shy
        near-miss: the pair walks up to each other and parts again without
        the heart ever appearing.

        Returns:
        `True` when an approach was started.
        """
        if self._phase is not DuetPhase.WANDER or self._cooldown > 0:
            return False
        if not self._hero.placed or self._girl_x is None:
            return False
        self._pass_by = _chance(_PASS_BY_CHANCE)
        self._phase = DuetPhase.APPROACH
        self._wander_ticks = 0
        return True

    def _enter_girl(self, max_x: int) -> None:
        """Place the girl at the right edge, walking back in from off-row."""
        self._girl = SlimeRunner(frames=GIRL_RUN_FRAMES)
        self._girl.advance(max_x, max_x)
        self._girl_x = self._girl.x

    def advance(self, min_x: int, max_x: int, meet_x: int | None) -> None:
        """Move the duet one tick within the row.

        Args:
        min_x: Leftmost hero sprite start column (just right of the hint).
        max_x: Rightmost girl sprite start column (flush with the row edge).
        meet_x: Hero meet anchor, or `None` when the row only fits the hero.
        """
        self._serial += 1
        if self._cooldown > 0:
            self._cooldown -= 1
        if meet_x is None:
            self._girl_x = None
            self._phase = DuetPhase.WANDER
            self._hero.advance(min_x, max_x)
            return
        girl_min_x = meet_x + SLIME_SPRITE_WIDTH + HEART_SPRITE_WIDTH
        if self._swapped:
            # After a near-miss the pair has crossed: the hero roams the right
            # half and the girl the left half until the next encounter.
            hero_min_x, hero_max_x = girl_min_x, max_x
            girl_lo, girl_hi = min_x, meet_x
        else:
            hero_min_x, hero_max_x = min_x, meet_x
            girl_lo, girl_hi = girl_min_x, max_x
        if self._phase is DuetPhase.WANDER:
            if self._absent_ticks > 0:
                # The girl is away: the hero has the whole row to himself.
                self._absent_ticks -= 1
                self._hero.advance(min_x, max_x)
                self._wander_ticks = 0
                if self._absent_ticks == 0:
                    self._enter_girl(max_x)
                    self._phase = DuetPhase.ENTER
                return
            self._hero.advance(hero_min_x, hero_max_x)
            # On the girl's placement tick `advance` parks her without a hop,
            # so the first render shows the stretch frame.
            self._girl.advance(girl_lo, girl_hi)
            self._girl_x = self._girl.x
            self._wander_ticks += 1
            if self._wander_ticks >= _AUTO_ENCOUNTER_TICKS:
                self.request_encounter()
        elif self._phase is DuetPhase.ENTER:
            self._hero.advance(hero_min_x, hero_max_x)
            # Walk in from the right edge to the inner anchor of whichever
            # half is currently hers.
            enter_target = girl_min_x if not self._swapped else meet_x
            if self._girl.step_toward(enter_target, min_x, max_x):
                self._phase = DuetPhase.WANDER
                self._wander_ticks = 0
            self._girl_x = self._girl.x
        elif self._phase is DuetPhase.EXIT:
            self._hero.advance(hero_min_x, hero_max_x)
            self._girl.step_toward(max_x, min_x, max_x)
            self._girl_x = self._girl.x
            if self._girl_x >= max_x:
                self._girl_x = None
                self._absent_ticks = _absent_duration()
                self._phase = DuetPhase.WANDER
        elif self._phase is DuetPhase.APPROACH:
            if self._pass_by:
                # Near miss: each walks clear across to the other side's
                # anchor, brushing past the other at the center.
                hero_target = girl_min_x if not self._swapped else meet_x
                girl_target = meet_x if not self._swapped else girl_min_x
            else:
                # Meeting: standard anchors, hero left of the heart, girl right.
                hero_target, girl_target = meet_x, girl_min_x
            hero_done = self._hero.step_toward(hero_target, min_x, max_x)
            girl_done = self._girl.step_toward(girl_target, min_x, max_x)
            self._girl_x = self._girl.x
            if hero_done and girl_done:
                if self._pass_by:
                    # They keep going — each now lives on the other's side of
                    # the row, no heart ever floating between them.
                    self._swapped = not self._swapped
                    self._phase = DuetPhase.WANDER
                    self._cooldown = _ENCOUNTER_COOLDOWN_TICKS
                    self._wander_ticks = 0
                else:
                    self._swapped = False
                    self._phase = DuetPhase.MEET
                    self._phase_ticks = _MEET_TICKS
        elif self._phase is DuetPhase.MEET:
            self._phase_ticks -= 1
            if self._phase_ticks <= 0:
                self._phase = DuetPhase.CELEBRATE
                self._phase_ticks = _CELEBRATE_TICKS
        else:  # CELEBRATE
            self._phase_ticks -= 1
            if self._phase_ticks <= 0:
                self._cooldown = _ENCOUNTER_COOLDOWN_TICKS
                self._wander_ticks = 0
                if _chance(_GIRL_ABSENT_CHANCE):
                    self._phase = DuetPhase.EXIT
                else:
                    self._phase = DuetPhase.WANDER

    def hero_sprite(self, *, seated: bool = False) -> str:
        """Get the hero sprite for the current phase.

        Args:
        seated: When `True`, always render the squashed pose (paused row).
        """
        if seated or self._phase is DuetPhase.MEET:
            return RUN_FRAMES[1]
        if self._phase is DuetPhase.CELEBRATE:
            return RUN_FRAMES[0]
        return self._hero.sprite()

    def girl_sprite(self, *, seated: bool = False) -> str:
        """Get the girl sprite for the current phase.

        Args:
        seated: When `True`, always render the squashed pose (paused row).
        """
        if seated or self._phase is DuetPhase.MEET:
            return GIRL_RUN_FRAMES[1]
        if self._phase is DuetPhase.CELEBRATE:
            return GIRL_RUN_FRAMES[0]
        return self._girl.sprite()

    def state(self) -> SlimeState | None:
        """Snapshot the hero's position, or `None` when it never appeared."""
        return self._hero.state() if self._hero.placed else None


def run_duet_segment(
    duet: SlimeDuet,
    prefix_cells: int,
    width: int,
    *,
    advance: bool = False,
    seated: bool = False,
) -> DuetFrame | None:
    """Build the padded duet segments appended after the status hint.

    Args:
    duet: The encounter state machine driving both slimes.
    prefix_cells: Display width of the rendered status line before the duet.
    width: Display width of the row the duet plays out across.
    advance: When `True`, move the duet one tick before rendering.
    seated: When `True`, render both slimes squashed and motionless (paused).

    Returns:
    The frame, or `None` when the row is too narrow even for the hero (or
    the prefix already reaches it).
    """
    min_x = prefix_cells + 2
    max_x = width - SLIME_SPRITE_WIDTH
    if max_x < min_x:
        return None
    duet_span = 2 * SLIME_SPRITE_WIDTH + HEART_SPRITE_WIDTH
    room = max_x - min_x + 1
    meet_x = min_x + (room - duet_span) // 2 if room >= duet_span else None
    if advance:
        duet.advance(min_x, max_x, meet_x)
    hero_pad = duet.hero_x - prefix_cells
    if hero_pad < 1:
        return None
    actors: list[tuple[int, str, str]] = [(duet.hero_x, ROLE_HERO, duet.hero_sprite(seated=seated))]
    if meet_x is not None and duet.girl_x is not None:
        actors.append((duet.girl_x, ROLE_GIRL, duet.girl_sprite(seated=seated)))
    actors.sort(key=lambda actor: actor[0])
    segments: list[tuple[str, str]] = []
    cursor = prefix_cells
    for x, role, sprite in actors:
        pad = max(0, x - cursor)
        segments.append((role, " " * pad + sprite))
        cursor = x + len(sprite)
        if role == ROLE_HERO and duet.heart_visible and len(actors) == 2:
            # The heart floats right after the hero (girl sits right of it in
            # the meet pose, where the anchors fix the ordering).
            segments.append((ROLE_HEART, HEART_SPRITE))
            cursor += len(HEART_SPRITE)
    return DuetFrame(actors=tuple(segments))


def sleeping_duet_segment(state: SlimeState, prefix_cells: int, width: int) -> DuetFrame | None:
    """Build the padded sleeping-duet segments for the tip row.

    The hero rests at the column where it stopped; the girl curls up right
    next to it. The pair is nudged right when a longer tip would overlap it.

    Args:
    state: Resting position captured when the loop ended.
    prefix_cells: Display width of the rendered tip text before the pair.
    width: Display width of the tip row.

    Returns:
    The frame, or `None` when even the hero cannot fit.
    """
    hero_min_x = prefix_cells + 1
    pair_width = len(SLEEP_SPRITE) + 1 + len(GIRL_SLEEP_SPRITE)
    x = min(max(state.x, hero_min_x), width - len(SLEEP_SPRITE))
    if x < hero_min_x:
        return None
    if x + pair_width > width:
        # Only the hero fits — the girl waits off-row.
        return DuetFrame(actors=((ROLE_HERO, " " * (x - prefix_cells) + SLEEP_SPRITE),))
    return DuetFrame(
        actors=(
            (ROLE_HERO, " " * (x - prefix_cells) + SLEEP_SPRITE),
            (ROLE_GIRL, " " + GIRL_SLEEP_SPRITE),
        )
    )
