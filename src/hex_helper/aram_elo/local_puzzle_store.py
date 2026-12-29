"""Local zero-PII co-play relationship network & Elo puzzle library for ARAM: Mayhem.

Architecture:
1. Passive zero-extra-request recording: every finished match / viewed match detail is
   persisted as a zero-PII FlywheelMatchRecord (hashed PUUIDs only), automatically growing
   both the 5v5 Bradley-Terry Elo table (ratings.json) and the co-play Social Relationship
   Network (relations.json).
2. Zero-PII friend-group sharing: friends export/merge deduplicated matches.jsonl files to
   jointly expand the shared MMR-bracket relationship graph with zero server cost.
3. Safe Buddy-First targeted lookup: when cracking hidden-history players, prioritizes
   their known frequent co-play buddies (same_team_games >= 2) at human-like pacing
   (1.2s + random jitter) with an immediate HTTP 429 circuit breaker.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterable, Mapping

from hex_helper.aram_elo.engine import EloConfig, solve_batch_ratings
from hex_helper.aram_elo.protocol import (
    DEFAULT_PUUID_HASH_SALT,
    FlywheelMatchRecord,
    extract_flywheel_match_from_lcu,
    hash_puuid,
    validate_flywheel_match,
)
from hex_helper.aram_elo.seed_crawler import (
    LcuMatchHistoryAdapter,
    ReadOnlyMatchSource,
    SeedAccount,
    SeedCrawlConfig,
    TopEloSeedCrawler,
)
from hex_helper.config import get_app_data_dir
from hex_helper.data.playstyle_stats import PlaystyleHistory

logger = logging.getLogger(__name__)


def _parse_local_match(line: str) -> FlywheelMatchRecord | None:
    """Reject incomplete outcomes before the legacy decoder can coerce them to losses."""
    try:
        raw = json.loads(line)
        rows = raw.get("participants") or raw.get("players")
        if not isinstance(rows, list) or len(rows) != 10:
            return None
        if raw.get("dataset_mode", "normal") not in ("normal", "first-prismatic"):
            return None
        for row in rows:
            if not isinstance(row, dict) or row.get("won") not in (0, 1, "0", "1"):
                return None
            if any(not isinstance(row.get(k, []), list) for k in ("final_items", "selected_augments")):
                return None
        rec = FlywheelMatchRecord.from_dict(raw)
        return rec if validate_flywheel_match(rec)[0] else None
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        return None


@dataclass(frozen=True)
class LocalPuzzleSummary:
    """Compact status summary for the UI toolbar."""

    matches_count: int = 0
    players_total: int = 0
    rated_players: int = 0
    relation_edges: int = 0
    updated_at: int = 0


def _normalize_hash_key(puuid_or_hash: str) -> str:
    clean = str(puuid_or_hash or "").strip()
    if not clean:
        return ""
    if len(clean) == 32 and all(c in "0123456789abcdef" for c in clean.lower()):
        return clean.lower()
    try:
        return hash_puuid(clean)
    except ValueError:
        return clean.lower()


def _build_coplay_relations(
    matches: list[FlywheelMatchRecord],
) -> tuple[dict[str, dict[str, dict[str, int]]], int]:
    """Construct compact zero-PII co-play adjacency graph from deduplicated match records.

    Retains edges with ``co_games >= 2`` so the on-disk JSON stays tiny and focused on
    recurring buddies/rivals in the user's MMR bracket.
    """
    pair_stats: dict[tuple[str, str], list[int]] = {}
    for rec in matches:
        ts = int(rec.played_at_ms or 0)
        parts = [p for p in rec.players if p.puuid_hash]
        n = len(parts)
        for i in range(n):
            pa = parts[i]
            for j in range(i + 1, n):
                pb = parts[j]
                if pa.puuid_hash == pb.puuid_hash:
                    continue
                key = (pa.puuid_hash, pb.puuid_hash) if pa.puuid_hash < pb.puuid_hash else (pb.puuid_hash, pa.puuid_hash)
                acc = pair_stats.get(key)
                if acc is None:
                    acc = [0, 0, 0, 0]  # [co_games, same_team_games, same_team_wins, last_ts]
                    pair_stats[key] = acc
                acc[0] += 1
                if pa.team_id == pb.team_id and pa.team_id in (100, 200):
                    acc[1] += 1
                    if bool(pa.won):
                        acc[2] += 1
                if ts > acc[3]:
                    acc[3] = ts

    adj: dict[str, dict[str, dict[str, int]]] = defaultdict(dict)
    premade_edge_count = 0
    for (a, b), (co, st, sw, last_ts) in pair_stats.items():
        if co < 2 and st < 2:
            continue
        if st >= 2:
            premade_edge_count += 1
        edge = {"co": co, "st": st, "sw": sw, "ts": last_ts}
        adj[a][b] = edge
        adj[b][a] = dict(edge)

    return dict(adj), premade_edge_count


class LocalEloPuzzleStore:
    """Thread-safe local storage + passive recorder + relationship graph + safe buddy crawler."""

    def __init__(self, base_dir: Path | None = None, *, min_games_for_lookup: int = 2) -> None:
        self._dir = Path(base_dir) if base_dir is not None else (get_app_data_dir() / "local_elo")
        self._matches_path = self._dir / "matches.jsonl"
        self._ratings_path = self._dir / "ratings.json"
        self._relations_path = self._dir / "relations.json"
        self._min_games = max(1, int(min_games_for_lookup))
        self._lock = threading.RLock()
        self._lookup: dict[str, dict[str, Any]] = {}
        self._relations: dict[str, dict[str, dict[str, int]]] = {}
        # RAM-only bridge (puuid_hash -> live puuid seen in current session); NEVER written to disk.
        self._session_puuid_by_hash: dict[str, str] = {}
        self._summary = LocalPuzzleSummary()
        self.playstyle_history = PlaystyleHistory()
        self.last_rate_limited: bool = False
        self.load()

    @property
    def matches_path(self) -> Path:
        return self._matches_path

    @property
    def ratings_path(self) -> Path:
        return self._ratings_path

    @property
    def relations_path(self) -> Path:
        return self._relations_path

    def summary(self) -> LocalPuzzleSummary:
        with self._lock:
            return self._summary

    def to_elo_lookup(self) -> dict[str, dict[str, Any]]:
        """Return shallow copy of puuid_hash -> rating entry compatible with LobbyScout elo_lookup."""
        with self._lock:
            return dict(self._lookup)

    def to_relation_lookup(self) -> dict[str, dict[str, dict[str, int]]]:
        """Return shallow copy of puuid_hash -> {peer_hash: {co, st, sw, ts}} for LobbyScout."""
        with self._lock:
            return {k: dict(v) for k, v in self._relations.items()}

    def register_session_puuids(self, puuids: Iterable[str]) -> None:
        """Remember hash -> raw PUUID in RAM only (never persisted to disk) for targeted buddy lookups."""
        with self._lock:
            for raw in puuids:
                clean = str(raw or "").strip()
                if not clean:
                    continue
                try:
                    ph = hash_puuid(clean)
                except ValueError:
                    continue
                self._session_puuid_by_hash[ph] = clean

    def get_top_buddies(
        self,
        puuid_or_hash: str,
        *,
        min_same_team: int = 2,
        limit: int = 5,
    ) -> list[tuple[str, int, int]]:
        """Return [(buddy_hash, same_team_games, same_team_wins)] sorted by strongest co-play bond."""
        ph = _normalize_hash_key(puuid_or_hash)
        if not ph:
            return []
        with self._lock:
            peers = self._relations.get(ph)
            if not peers:
                return []
            ranked: list[tuple[str, int, int, int]] = []
            for peer_h, info in peers.items():
                st = int(info.get("st") or 0)
                if st >= min_same_team:
                    ranked.append((peer_h, st, int(info.get("sw") or 0), int(info.get("ts") or 0)))
            ranked.sort(key=lambda item: (-item[1], -item[3], item[0]))
            return [(h, st, sw) for h, st, sw, _ in ranked[: max(1, int(limit))]]

    def resolve_priority_buddy_puuids(
        self,
        hidden_puuids: Iterable[str],
        *,
        candidate_public_puuids: Iterable[str] = (),
        limit: int = 6,
    ) -> list[str]:
        """Resolve known public-history buddy PUUIDs for hidden players from RAM-only bridge & current lobby."""
        hidden_hashes = {_normalize_hash_key(p) for p in hidden_puuids if str(p or "").strip()}
        if not hidden_hashes:
            return []
        pub_by_hash: dict[str, str] = {}
        for p in candidate_public_puuids:
            clean = str(p or "").strip()
            if not clean:
                continue
            try:
                ph = hash_puuid(clean)
            except ValueError:
                continue
            if ph not in hidden_hashes:
                pub_by_hash[ph] = clean

        scored_puuids: list[tuple[int, str]] = []
        seen: set[str] = set()
        with self._lock:
            for hh in hidden_hashes:
                peers = self._relations.get(hh) or {}
                for peer_h, info in peers.items():
                    if peer_h in hidden_hashes:
                        continue
                    st = int(info.get("st") or 0)
                    co = int(info.get("co") or 0)
                    raw_p = pub_by_hash.get(peer_h) or self._session_puuid_by_hash.get(peer_h)
                    if raw_p and raw_p not in seen:
                        seen.add(raw_p)
                        scored_puuids.append((st * 3 + co, raw_p))
        scored_puuids.sort(key=lambda item: (-item[0], item[1]))
        out = [p for _, p in scored_puuids[: max(1, int(limit))]]
        # Fall back to public teammates from the same lobby if no prior edges exist yet
        if len(out) < limit:
            for raw_p in pub_by_hash.values():
                if raw_p not in seen:
                    seen.add(raw_p)
                    out.append(raw_p)
                    if len(out) >= limit:
                        break
        return out

    def load(self) -> LocalPuzzleSummary:
        with self._lock:
            self._lookup = {}
            self._relations = {}
            rel_edges = 0
            if self._relations_path.is_file():
                try:
                    raw_rel = json.loads(self._relations_path.read_text(encoding="utf-8"))
                    if isinstance(raw_rel, dict):
                        adj = raw_rel.get("edges")
                        if isinstance(adj, dict):
                            for k, peers in adj.items():
                                if isinstance(peers, dict) and k:
                                    self._relations[str(k)] = {
                                        str(pk): dict(pv) for pk, pv in peers.items() if isinstance(pv, dict)
                                    }
                        rmeta = raw_rel.get("meta") if isinstance(raw_rel.get("meta"), dict) else {}
                        rel_edges = max(0, int(rmeta.get("relation_edges") or 0))
                except Exception as exc:
                    logger.debug("LocalEloPuzzleStore load relations failed: %s", exc)
                    self._relations = {}

            if not self._ratings_path.is_file():
                self._summary = LocalPuzzleSummary(relation_edges=rel_edges)
                return self._summary
            try:
                raw = json.loads(self._ratings_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    self._summary = LocalPuzzleSummary(relation_edges=rel_edges)
                    return self._summary
                entries = raw.get("players")
                if isinstance(entries, dict):
                    for k, v in entries.items():
                        if isinstance(v, dict) and k:
                            self._lookup[str(k)] = dict(v)
                meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
                if rel_edges <= 0:
                    rel_edges = max(0, int(meta.get("relation_edges") or 0))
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
                    relation_edges=rel_edges,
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
        with self._matches_path.open(encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                rec = _parse_local_match(line)
                if rec and rec.match_key not in seen:
                    seen.add(rec.match_key)
                    out.append(rec)
        return out

    def load_playstyle_history(self) -> None:
        """Build off the GUI thread. Readers see the previous snapshot until the swap."""
        with self._lock:
            self.playstyle_history = PlaystyleHistory.from_matches(self._load_matches_unlocked())

    def record_lcu_game_detail(
        self,
        detail: Mapping[str, Any],
        *,
        allow_non_mayhem: bool = False,
        dataset_mode: str = "normal",
    ) -> tuple[bool, LocalPuzzleSummary]:
        """Passively record one already-fetched LCU 10-player match detail (0 extra HTTP calls!)."""
        if not isinstance(detail, Mapping):
            return False, self.summary()

        # Cache live PUUIDs in RAM only (never persisted to disk)
        raw_puuids: list[str] = []
        for ident in detail.get("participantIdentities") or []:
            if isinstance(ident, Mapping):
                pl = ident.get("player")
                if isinstance(pl, Mapping):
                    p = str(pl.get("puuid") or "").strip()
                    if p:
                        raw_puuids.append(p)
        for part in detail.get("participants") or []:
            if isinstance(part, Mapping):
                p = str(part.get("puuid") or "").strip()
                if p:
                    raw_puuids.append(p)
        if raw_puuids:
            self.register_session_puuids(raw_puuids)

        rec, _reason = extract_flywheel_match_from_lcu(
            dict(detail),
            salt=DEFAULT_PUUID_HASH_SALT,
            dataset_mode=dataset_mode,
        )
        if rec is None:
            return False, self.summary()

        with self._lock:
            existing = self._load_matches_unlocked()
            seen_keys = {m.match_key for m in existing if m.match_key}
            if rec.match_key in seen_keys:
                return False, self._summary
            self._dir.mkdir(parents=True, exist_ok=True)
            with self._matches_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec.to_dict(), ensure_ascii=False) + "\n")
            summary = self.rebuild_ratings()
            return True, summary

    def rebuild_ratings(
        self,
        *,
        seed_anchors: Mapping[str, float] | None = None,
        seed_sources: Mapping[str, str] | None = None,
    ) -> LocalPuzzleSummary:
        """Re-solve Bradley-Terry Elo and rebuild co-play Relationship Graph across local matches."""
        with self._lock:
            matches = self._load_matches_unlocked()
            self.playstyle_history = PlaystyleHistory.from_matches(matches)
            if not matches:
                self._lookup = {}
                self._relations = {}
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

            relations_adj, rel_edges = _build_coplay_relations(matches)

            now_ts = int(time.time())
            summary = LocalPuzzleSummary(
                matches_count=len(matches),
                players_total=len(players_map),
                rated_players=rated_cnt,
                relation_edges=rel_edges,
                updated_at=now_ts,
            )
            ratings_payload = {
                "meta": {
                    "matches_count": summary.matches_count,
                    "players_total": summary.players_total,
                    "rated_players": summary.rated_players,
                    "relation_edges": summary.relation_edges,
                    "updated_at": summary.updated_at,
                },
                "players": players_map,
            }
            relations_payload = {
                "meta": {
                    "matches_count": summary.matches_count,
                    "relation_edges": summary.relation_edges,
                    "updated_at": summary.updated_at,
                },
                "edges": relations_adj,
            }
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp_r = self._ratings_path.with_suffix(".json.tmp")
            tmp_r.write_text(json.dumps(ratings_payload, ensure_ascii=False), encoding="utf-8")
            tmp_r.replace(self._ratings_path)

            tmp_rel = self._relations_path.with_suffix(".json.tmp")
            tmp_rel.write_text(json.dumps(relations_payload, ensure_ascii=False), encoding="utf-8")
            tmp_rel.replace(self._relations_path)

            self._lookup = players_map
            self._relations = relations_adj
            self._summary = summary
            return summary

    def merge_matches_jsonl(self, src_path: Path | str) -> tuple[int, LocalPuzzleSummary]:
        """Merge a friend's zero-PII matches.jsonl bundle and rebuild Elo + Relationship Network."""
        src = Path(src_path)
        if not src.is_file():
            raise FileNotFoundError(f"未找到拼图文件: {src}")
        with self._lock:
            existing = self._load_matches_unlocked()
            seen_keys = {m.match_key for m in existing if m.match_key}
            added: list[FlywheelMatchRecord] = []
            with src.open(encoding="utf-8-sig", errors="replace") as fh:
                for line in fh:
                    rec = _parse_local_match(line)
                    if rec and rec.match_key not in seen_keys:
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
        """Export deduplicated zero-PII matches.jsonl so friends can merge puzzle & relation graphs."""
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
        priority_buddy_puuids: list[str] | None = None,
        max_players: int = 10,
        max_matches: int = 25,
        max_depth: int = 2,
        min_interval_s: float = 1.2,
        jitter_s: float = 0.45,
        stop_on_429: bool = True,
        source_override: ReadOnlyMatchSource | None = None,
        seed_puuid_override: str = "",
        seed_anchor_rating: float = 2000.0,
        should_stop: Callable[[], bool] | None = None,
    ) -> tuple[int, LocalPuzzleSummary]:
        """Run a low-rate, buddy-prioritized read-only crawl with hard HTTP 429 circuit breaker."""
        self.last_rate_limited = False
        adapter: LcuMatchHistoryAdapter | None = None
        source: ReadOnlyMatchSource
        if source_override is not None:
            source = source_override
        else:
            adapter = LcuMatchHistoryAdapter(
                preferred_lockfile=preferred_lockfile,
                min_interval_s=max(0.8, float(min_interval_s)),
                jitter_s=max(0.0, float(jitter_s)),
                stop_on_429=bool(stop_on_429),
                max_transient_retries=1,
            )
            source = adapter

        try:
            seeds: list[SeedAccount] = []
            seen_seed_puuids: set[str] = set()

            # Priority 1: Known public buddies of hidden players in the current lobby
            for bp in priority_buddy_puuids or []:
                clean_bp = str(bp or "").strip()
                if clean_bp and clean_bp not in seen_seed_puuids:
                    seen_seed_puuids.add(clean_bp)
                    seeds.append(
                        SeedAccount(
                            source="relation_buddy",
                            puuid=clean_bp,
                            anchor_rating=float(seed_anchor_rating),
                        )
                    )

            # Priority 2: Local logged-in player
            local_puuid = str(seed_puuid_override or "").strip()
            if not local_puuid and adapter is not None:
                me = adapter.get_current_summoner()
                if isinstance(me, dict):
                    local_puuid = str(me.get("puuid") or "").strip()
            if local_puuid and local_puuid not in seen_seed_puuids:
                seen_seed_puuids.add(local_puuid)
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
                raise RuntimeError("未检测到已登录的英雄联盟客户端，请先打开客户端再查询。")

            self.register_session_puuids(seen_seed_puuids)

            class _StoppableSource:
                def __init__(self, inner: ReadOnlyMatchSource) -> None:
                    self._inner = inner

                def _stopped(self) -> bool:
                    if adapter is not None and adapter.rate_limited:
                        return True
                    if getattr(self._inner, "rate_limited", False):
                        return True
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
            # Prefer recurring co-play buddies (co >= 2) once we have >= 3 local matches; else allow 1 on cold start
            min_co = 2 if (existing_before >= 3 and not priority_buddy_puuids) else 1
            cfg = SeedCrawlConfig(
                max_depth=max(1, min(2, int(max_depth))),
                matches_per_player=10,
                max_players=max(3, min(30, int(max_players))),
                max_matches=existing_before + max(5, min(60, int(max_matches))),
                min_cooccurrence_for_hop=min_co,
                min_candidate_wr_for_hop=0.0,
                fetch_timelines=False,
                salt=DEFAULT_PUUID_HASH_SALT,
            )
            crawler = TopEloSeedCrawler(_StoppableSource(source), config=cfg)
            result = crawler.crawl(seeds, output_jsonl_path=self._matches_path)
            self.last_rate_limited = bool(
                (adapter is not None and adapter.rate_limited)
                or getattr(source, "rate_limited", False)
            )
            summary = self.rebuild_ratings(
                seed_anchors=result.seed_anchors,
                seed_sources=result.seed_sources,
            )
            return int(result.stats.valid_matches_collected), summary
        finally:
            if adapter is not None:
                adapter.close()
