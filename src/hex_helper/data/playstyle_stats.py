"""Local, same-participant evidence for a specific core build and augment.

End-of-game inventories establish joint ownership, not purchase order or causality.
These counts are never pooled with public marginal win rates.
"""
from __future__ import annotations

import math
import re
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Iterable, Mapping, Sequence

from hex_helper.data.playstyles import NON_AUGMENT_CHOICE_IDS

if TYPE_CHECKING:
    from hex_helper.aram_elo.protocol import FlywheelMatchRecord


MIN_GROUP_GAMES = 30
MAX_SCORE_SHIFT = 2.0


@dataclass(frozen=True)
class Outcomes:
    games: int = 0
    wins: int = 0

    @property
    def rate(self) -> float | None:
        return self.wins / self.games if self.games else None

    def wilson_interval(self) -> tuple[float, float]:
        """95% Wilson score interval, also defined at zero wins or zero losses."""
        if not self.games:
            return 0.0, 1.0
        z = 1.96
        p = self.wins / self.games
        z2_n = z * z / self.games
        center = (p + z2_n / 2) / (1 + z2_n)
        margin = z * math.sqrt((p * (1 - p) + z2_n / 4) / self.games) / (1 + z2_n)
        return max(0.0, center - margin), min(1.0, center + margin)


@dataclass(frozen=True)
class CardComparison:
    held: Outcomes
    absent: Outcomes

    @property
    def difference(self) -> float | None:
        if min(self.held.games, self.absent.games) < MIN_GROUP_GAMES:
            return None
        return self.held.wins / self.held.games - self.absent.wins / self.absent.games

    @property
    def score_shift(self) -> float:
        """Only a separated pair of intervals may slightly break a ranking tie."""
        diff = self.difference
        if diff is None:
            return 0.0
        lo, hi = self.held.wilson_interval()
        other_lo, other_hi = self.absent.wilson_interval()
        gap = max(lo - other_hi, other_lo - hi, 0.0)
        if not gap:
            return 0.0
        # Weight the remaining gap, never the raw difference. Units are score points.
        return round(math.copysign(min(MAX_SCORE_SHIFT, gap * 20.0), diff), 1)


@dataclass(frozen=True)
class BuildSample:
    total: Outcomes
    cards: Mapping[str, Outcomes]

    def compare(self, augment_id: str) -> CardComparison:
        held = self.cards.get(augment_id, Outcomes())
        return CardComparison(held, Outcomes(self.total.games - held.games, self.total.wins - held.wins))


EMPTY_SAMPLE = BuildSample(Outcomes(), MappingProxyType({}))
_HeroKey = tuple[str, str, str]  # patch, mode, champion
_Observation = tuple[frozenset[str], frozenset[str], int]  # final items, held augments, outcome


class PlaystyleHistory:
    """Read-only snapshot. Retain no player IDs, match IDs, times or team membership."""

    def __init__(self) -> None:
        self._rows: dict[_HeroKey, list[_Observation]] = defaultdict(list)
        self._matches: Counter[tuple[str, str]] = Counter()
        self._results: dict[tuple[_HeroKey, frozenset[str], str, frozenset[str] | None], BuildSample] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_matches(cls, matches: Iterable[FlywheelMatchRecord]) -> PlaystyleHistory:
        # Local imports avoid a store -> timeline -> store cycle at startup.
        from hex_helper.aram_elo.protocol import normalize_patch_version, validate_flywheel_match
        from hex_helper.scoring.build_synergy import normalize_item_id

        index = cls()
        seen: set[str] = set()
        for game in matches:
            if game.match_key in seen or not validate_flywheel_match(game)[0]:
                continue
            patch = normalize_patch_version(game.dataset_patch)
            mode = game.dataset_mode
            if not re.fullmatch(r"[0-9]+[.][0-9]+", patch) or mode not in ("normal", "first-prismatic"):
                continue
            seen.add(game.match_key)
            heroes = Counter(p.hero_id for p in game.players)
            used = False
            for p in game.players:
                if heroes[p.hero_id] != 1 or not p.hero_id.isdigit() or p.hero_id == "0":
                    continue
                items = frozenset(normalize_item_id(i) for i in p.final_items if i.isdigit() and i != "0")
                augs = frozenset(a for a in p.selected_augments
                                 if a.isdigit() and a != "0" and a not in NON_AUGMENT_CHOICE_IDS)
                # Missing augment data cannot establish membership in the "without" cohort.
                if len(items) < 3 or not augs:
                    continue
                index._rows[patch, mode, p.hero_id].append((items, augs, p.won))
                used = True
            if used:
                index._matches[patch, mode] += 1
        return index

    def match_count(self, patch: str, mode: str) -> int:
        return self._matches[patch, mode]

    def lookup(
        self, patch: str, mode: str, hero_id: str, items: Sequence[str], required_augment_id: str = "",
        *, catalog: frozenset[str] | None = None,
    ) -> BuildSample:
        """Match all three core items on one champion in one game, in any order."""
        hero_key = (patch, mode, str(hero_id))
        rows = self._rows.get(hero_key)
        if not rows or len(items) < 3:
            return EMPTY_SAMPLE
        from hex_helper.scoring.build_synergy import normalize_item_id

        core = frozenset(normalize_item_id(i) for i in items[:3])
        if len(core) != 3:
            return EMPTY_SAMPLE
        key = (hero_key, core, required_augment_id, catalog)
        with self._lock:
            if key in self._results:
                return self._results[key]
        games = wins = 0
        held: Counter[str] = Counter()
        won: Counter[str] = Counter()
        for owned, augs, win in rows:
            if not core.issubset(owned):
                continue
            # The active patch excludes events (e.g. Pentakill #3176) and
            # replaced quest rewards. A marker alone is not a usable record.
            if catalog is not None:
                augs = augs.intersection(catalog)
            if not augs or (required_augment_id and required_augment_id not in augs):
                continue
            games += 1
            wins += win
            held.update(augs)
            if win:
                won.update(augs)
        cards = {a: Outcomes(n, won[a]) for a, n in held.items()}
        sample = BuildSample(Outcomes(games, wins), MappingProxyType(cards)) if games else EMPTY_SAMPLE
        with self._lock:
            self._results[key] = sample
        return sample
