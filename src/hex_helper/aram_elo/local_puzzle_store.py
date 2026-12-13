"""Local zero-PII snowball BFS Elo puzzle library for cracking hidden-history ARAM: Mayhem players.

Reuses TopEloSeedCrawler (read-only LCU GET with strict rate limiting) and solve_batch_ratings
(5v5 Team Bradley-Terry MAP solver). Supports 0-cost friend-group sharing by exporting/merging
deduplicated zero-PII matches.jsonl bundles.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable, Mapping

from hex_helper.aram_elo.engine import EloConfig, solve_batch_ratings
from hex_helper.aram_elo.protocol import (
    DEFAULT_PUUID_HASH_SALT,
    FlywheelMatchRecord,
    hash_puuid,
)
from hex_helper.aram_elo.seed_crawler import (
    LcuMatchHistoryAdapter,
    ReadOnlyMatchSource,
    SeedAccount,
    SeedCrawlConfig,
    TopEloSeedCrawler,
)
from hex_helper.config import get_app_data_dir

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LocalPuzzleSummary:
    """Compact status summary for the UI toolbar."""

    matches_count: int = 0
    players_total: int = 0
    rated_players: int = 0
    updated_at: int = 0


class LocalEloPuzzleStore:
    """Thread-safe local storage + snowball BFS runner + friend-bundle merger for ARAM: Mayhem Elo."""

    def __init__(self, base_dir: Path | None = None, *, min_games_for_lookup: int = 2) -> None:
        self._dir = Path(base_dir) if base_dir is not None else (get_app_data_dir() / "local_elo")
        self._matches_path = self._dir / "matches.jsonl"
        self._ratings_path = self._dir / "ratings.json"
        self._min_games = max(1, int(min_games_for_lookup))
        self._lock = threading.RLock()
        self._lookup: dict[str, dict[str, Any]] = {}
        self._summary = LocalPuzzleSummary()
        self.load()

    @property
    def matches_path(self) -> Path:
        return self._matches_path

    @property
    def ratings_path(self) -> Path:
        return self._ratings_path

    def summary(self) -> LocalPuzzleSummary:
        with self._lock:
            return self._summary

    def to_elo_lookup(self) -> dict[str, dict[str, Any]]:
        """Return shallow copy of puuid_hash -> rating entry compatible with LobbyScout elo_lookup."""
        with self._lock:
            return dict(self._lookup)

    def load(self) -> LocalPuzzleSummary:
        with self._lock:
            self._lookup = {}
            if not self._ratings_path.is_file():
                self._summary = LocalPuzzleSummary()
                return self._summary
            try:
                raw = json.loads(self._ratings_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    self._summary = LocalPuzzleSummary()
                    return self._summary
                entries = raw.get("players")
                if isinstance(entries, dict):
                    for k, v in entries.items():
                        if isinstance(v, dict) and k:
                            self._lookup[str(k)] = dict(v)
                meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
                self._summary = LocalPuzzleSummary(
                    matches_count=max(0, int(meta.get("matches_count") or 0)),
                    players_total=max(0, int(meta.get("players_total") or len(self._lookup))),
                    rated_players=max(
                        0,
                        int(
                            meta.get("rated_players")
                            or sum(1 for v in self._lookup.values() if bool(v.get("rated")))
                        ),
                    ),
                    updated_at=max(0, int(meta.get("updated_at") or 0)),
                )
            except Exception as exc:
                logger.debug("LocalEloPuzzleStore load failed: %s", exc)
                self._lookup = {}
                self._summary = LocalPuzzleSummary()
            return self._summary

    def _load_matches_unlocked(self) -> list[FlywheelMatchRecord]:
        if not self._matches_path.is_file():
            return []
        out: list[FlywheelMatchRecord] = []
        seen: set[str] = set()
        for line in self._matches_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = FlywheelMatchRecord.from_dict(json.loads(line))
                if rec.match_key and rec.match_key not in seen:
                    seen.add(rec.match_key)
                    out.append(rec)
            except Exception:
                continue
        return out

    def rebuild_ratings(
        self,
        *,
        seed_anchors: Mapping[str, float] | None = None,
        seed_sources: Mapping[str, str] | None = None,
    ) -> LocalPuzzleSummary:
        """Re-solve Bradley-Terry Elo across all locally persisted deduplicated matches."""
        with self._lock:
            matches = self._load_matches_unlocked()
            if not matches:
                self._lookup = {}
                self._summary = LocalPuzzleSummary()
                return self._summary

            report = solve_batch_ratings(
                matches,
                seed_anchors=seed_anchors,
                seed_sources=seed_sources,
                config=EloConfig(min_rated_games=self._min_games),
            )
            players_map: dict[str, dict[str, Any]] = {}
            rated_cnt = 0
            for ph, st in report.states.items():
                games = int(st.games_count)
                is_rated = games >= self._min_games
                # Lightly shrink ratings for 2-4 game samples toward base 2000 for stability
                if games < 5:
                    conf = max(0.35, games / 5.0)
                    disp_rating = int(round(2000.0 + (float(st.rating) - 2000.0) * conf))
                else:
                    disp_rating = int(round(float(st.rating)))
                disp_rating = max(1200, min(4200, disp_rating))
                if is_rated:
                    rated_cnt += 1
                players_map[ph] = {
                    "rated": is_rated,
                    "rating": disp_rating,
                    "games": games,
                    "wins": int(st.wins_count),
                    "wr": round(st.win_rate, 4),
                    "source": "local_puzzle",
                }

            now_ts = int(time.time())
            summary = LocalPuzzleSummary(
                matches_count=len(matches),
                players_total=len(players_map),
                rated_players=rated_cnt,
                updated_at=now_ts,
            )
            payload = {
                "meta": {
                    "matches_count": summary.matches_count,
                    "players_total": summary.players_total,
                    "rated_players": summary.rated_players,
                    "updated_at": summary.updated_at,
                },
                "players": players_map,
            }
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self._ratings_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp_path.replace(self._ratings_path)
            self._lookup = players_map
            self._summary = summary
            return summary

    def merge_matches_jsonl(self, src_path: Path | str) -> tuple[int, LocalPuzzleSummary]:
        """Merge a friend's zero-PII matches.jsonl bundle into local store and re-solve Elo."""
        src = Path(src_path)
        if not src.is_file():
            raise FileNotFoundError(f"未找到拼图文件: {src}")
        with self._lock:
            existing = self._load_matches_unlocked()
            seen_keys = {m.match_key for m in existing if m.match_key}
            added: list[FlywheelMatchRecord] = []
            for line in src.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = FlywheelMatchRecord.from_dict(json.loads(line))
                except Exception:
                    continue
                if rec.match_key and rec.match_key not in seen_keys:
                    seen_keys.add(rec.match_key)
                    added.append(rec)

            if added:
                self._dir.mkdir(parents=True, exist_ok=True)
                with self._matches_path.open("a", encoding="utf-8") as fh:
                    for rec in added:
                        fh.write(json.dumps(rec.to_dict(), ensure_ascii=False) + "\n")
            summary = self.rebuild_ratings()
            return len(added), summary

    def export_matches_jsonl(self, dst_path: Path | str) -> int:
        """Export deduplicated zero-PII matches.jsonl so friends can merge puzzle graphs."""
        dst = Path(dst_path)
        with self._lock:
            matches = self._load_matches_unlocked()
            dst.parent.mkdir(parents=True, exist_ok=True)
            lines = [json.dumps(m.to_dict(), ensure_ascii=False) for m in matches]
            dst.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
            return len(matches)

    def run_snowball_crawl(
        self,
        *,
        preferred_lockfile: str = "",
        extra_riot_ids: list[str] | None = None,
        max_players: int = 35,
        max_matches: int = 120,
        max_depth: int = 2,
        min_interval_s: float = 0.25,
        source_override: ReadOnlyMatchSource | None = None,
        seed_puuid_override: str = "",
        seed_anchor_rating: float = 2000.0,
        should_stop: Callable[[], bool] | None = None,
    ) -> tuple[int, LocalPuzzleSummary]:
        """Run a rate-limited read-only BFS snowball crawl from local player + optional friend Riot IDs."""
        adapter: LcuMatchHistoryAdapter | None = None
        source: ReadOnlyMatchSource
        if source_override is not None:
            source = source_override
        else:
            adapter = LcuMatchHistoryAdapter(
                preferred_lockfile=preferred_lockfile,
                min_interval_s=max(0.18, float(min_interval_s)),
            )
            source = adapter

        try:
            seeds: list[SeedAccount] = []
            local_puuid = str(seed_puuid_override or "").strip()
            if not local_puuid and adapter is not None:
                me = adapter.get_current_summoner()
                if isinstance(me, dict):
                    local_puuid = str(me.get("puuid") or "").strip()
            if local_puuid:
                seeds.append(
                    SeedAccount(
                        source="local_player",
                        puuid=local_puuid,
                        anchor_rating=float(seed_anchor_rating),
                    )
                )
            for rid in extra_riot_ids or []:
                clean_rid = str(rid or "").strip()
                if "#" in clean_rid:
                    seeds.append(
                        SeedAccount(
                            source="friend_seed",
                            riot_id=clean_rid,
                            anchor_rating=float(seed_anchor_rating),
                        )
                    )
            if not seeds:
                raise RuntimeError("未检测到已登录的英雄联盟客户端，请先打开客户端再滚雪球扩展。")

            class _StoppableSource:
                def __init__(self, inner: ReadOnlyMatchSource) -> None:
                    self._inner = inner

                def _stopped(self) -> bool:
                    return bool(should_stop is not None and should_stop())

                def resolve_riot_id(self, game_name: str, tag_line: str) -> str | None:
                    return None if self._stopped() else self._inner.resolve_riot_id(game_name, tag_line)

                def fetch_player_matches(self, puuid: str, *, beg_index: int = 0, end_index: int = 19) -> list[dict[str, Any]]:
                    return [] if self._stopped() else self._inner.fetch_player_matches(puuid, beg_index=beg_index, end_index=end_index)

                def fetch_game_detail(self, game_id: int) -> dict[str, Any] | None:
                    return None if self._stopped() else self._inner.fetch_game_detail(game_id)

                def fetch_game_timeline(self, game_id: int) -> dict[str, Any] | None:
                    return None if self._stopped() else self._inner.fetch_game_timeline(game_id)

            existing_before = len(self._load_matches_unlocked())
            cfg = SeedCrawlConfig(
                max_depth=max(1, min(3, int(max_depth))),
                matches_per_player=15,
                max_players=max(5, min(200, int(max_players))),
                max_matches=existing_before + max(10, min(400, int(max_matches))),
                min_cooccurrence_for_hop=1,
                min_candidate_wr_for_hop=0.0,
                fetch_timelines=False,
                salt=DEFAULT_PUUID_HASH_SALT,
            )
            crawler = TopEloSeedCrawler(_StoppableSource(source), config=cfg)
            result = crawler.crawl(seeds, output_jsonl_path=self._matches_path)
            summary = self.rebuild_ratings(
                seed_anchors=result.seed_anchors,
                seed_sources=result.seed_sources,
            )
            return int(result.stats.valid_matches_collected), summary
        finally:
            if adapter is not None:
                adapter.close()
