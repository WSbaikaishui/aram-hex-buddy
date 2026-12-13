"""Top-Elo seed BFS crawler (queueId 2400/2401/2402) and read-only CN LCU endpoint probe."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import random
import time
from typing import Any, Mapping, Protocol, Sequence
from urllib.parse import quote

import httpx

from hex_helper.aram_elo.engine import PlayerEloState
from hex_helper.aram_elo.protocol import (
    CLASSIC_ARAM_QUEUE_ID,
    DEFAULT_PUUID_HASH_SALT,
    FlywheelMatchRecord,
    MAYHEM_VALID_QUEUE_IDS,
    MIN_VALID_DURATION_S,
    extract_flywheel_match_from_lcu,
    hash_puuid,
)
from hex_helper.aram_elo.timeline_items import CompletedItemCatalog
from hex_helper.game.lockfile import find_lcu_credentials

logger = logging.getLogger(__name__)

# Documented CN LCU read-only endpoint contracts & permission boundaries
CN_LCU_READONLY_CONTRACTS: tuple[dict[str, Any], ...] = (
    {
        "endpoint": "/lol-summoner/v1/current-summoner",
        "method": "GET",
        "purpose": "验证本地 LCU 只读会话活态并获取当前登录账号基础标识",
        "key_fields": ["puuid", "summonerId", "gameName", "tagLine"],
        "cn_boundary": "需已启动 LeagueClient；只读本地回环 HTTPS (Basic riot:<lockfile_pw>)",
    },
    {
        "endpoint": "/lol-summoner/v1/alias/lookup?gameName={gameName}&tagLine={tagLine}",
        "method": "GET",
        "purpose": "将海斗大赛榜/车队种子的 Riot ID (昵称#编号) 解析为只读 puuid",
        "key_fields": ["puuid", "summonerId"],
        "cn_boundary": "仅同大区可见；不存在或跨区返回 404，0 重试直接跳过",
    },
    {
        "endpoint": "/lol-match-history/v1/products/lol/{puuid}/matches?begIndex=0&endIndex={n}",
        "method": "GET",
        "purpose": "拉取种子/候选玩家近期对局摘要列表（筛选 queueId in {2400,2401,2402}）",
        "key_fields": ["games.games[].gameId", "queueId", "gameDuration", "gameCreation", "participants[0].stats"],
        "cn_boundary": "国服开启隐藏战绩(WeGame隐私)时返回 403/404 或空列表；仅返回查询者单人 stats 摘要",
    },
    {
        "endpoint": "/lol-match-history/v1/games/{gameId}",
        "method": "GET",
        "purpose": "拉取单局完整 10 人对战明细、胜负、终局装备与海克斯字段（解决 eog_stats_block 他人空装问题）",
        "key_fields": ["gameId", "queueId", "gameDuration", "gameVersion", "participantIdentities", "participants"],
        "cn_boundary": "即使同局部分玩家隐藏个人战绩，只要通过公开战绩种子拿到 gameId，仍可只读返回全员 10 人对局明细",
    },
    {
        "endpoint": "/lol-match-history/v1/game-timelines/{gameId}",
        "method": "GET",
        "purpose": "拉取帧级事件流重建第 1 / 第 2 / 第 3 件成装真实购买顺序（ITEM_PURCHASED/ITEM_UNDO/ITEM_SOLD）",
        "key_fields": ["frames[].timestamp", "frames[].events[].type", "participantId", "itemId", "beforeId", "afterId"],
        "cn_boundary": "部分历史旧局或特殊模式可能 404，缺失时平滑降级为空 slot 序列，严禁从终局 6 格伪造顺序",
    },
)


_TIMELINE_PII_KEYS: frozenset[str] = frozenset(
    {
        "puuid",
        "summonername",
        "gamename",
        "tagline",
        "riotidgamename",
        "riotidtagline",
        "riotid",
        "summonerid",
        "accountid",
    }
)


def inspect_cn_timeline_structure(timeline_payload: Any) -> dict[str, Any]:
    """Inspect CN LCU match timeline structure and classify event availability (zero PII)."""
    is_mapping = isinstance(timeline_payload, Mapping)
    top_keys = sorted(str(k) for k in timeline_payload.keys()) if is_mapping else []
    raw_frames = timeline_payload.get("frames") if is_mapping else None
    if not isinstance(raw_frames, list):
        return {
            "ok": False,
            "verdict": "TIMELINE_UNAVAILABLE",
            "frames_count": 0,
            "total_events": 0,
            "has_item_purchased": False,
            "has_item_undo": False,
            "has_item_sold": False,
            "item_event_types": [],
            "event_type_counts": {},
            "sample_item_event_keys": [],
            "top_keys": top_keys,
        }

    counts: Counter[str] = Counter()
    total_events = 0
    first_item_purchased_event: Mapping[str, Any] | None = None
    first_any_item_event: Mapping[str, Any] | None = None

    for frame in raw_frames:
        if not isinstance(frame, Mapping):
            continue
        events = frame.get("events")
        if not isinstance(events, list):
            continue
        for ev in events:
            if not isinstance(ev, Mapping):
                continue
            total_events += 1
            ev_type = str(ev.get("type") or "").strip().upper()
            if not ev_type:
                continue
            counts[ev_type] += 1
            if "ITEM" in ev_type:
                if first_any_item_event is None:
                    first_any_item_event = ev
                if ev_type == "ITEM_PURCHASED" and first_item_purchased_event is None:
                    first_item_purchased_event = ev

    sorted_counts = {k: counts[k] for k in sorted(counts)}
    item_event_types = [k for k in sorted_counts if "ITEM" in k]
    has_item_purchased = sorted_counts.get("ITEM_PURCHASED", 0) > 0
    has_item_undo = sorted_counts.get("ITEM_UNDO", 0) > 0
    has_item_sold = sorted_counts.get("ITEM_SOLD", 0) > 0

    sample_ev = first_item_purchased_event if first_item_purchased_event is not None else first_any_item_event
    sample_item_event_keys = (
        sorted(str(k) for k in sample_ev.keys() if str(k).lower() not in _TIMELINE_PII_KEYS)
        if sample_ev is not None
        else []
    )

    if total_events == 0:
        verdict = "TIMELINE_EMPTY_ON_CN_2400"
    elif item_event_types:
        verdict = "TIMELINE_EVENTS_PRESENT"
    else:
        verdict = "TIMELINE_NO_ITEM_EVENTS"

    return {
        "ok": True,
        "verdict": verdict,
        "frames_count": len(raw_frames),
        "total_events": total_events,
        "has_item_purchased": has_item_purchased,
        "has_item_undo": has_item_undo,
        "has_item_sold": has_item_sold,
        "item_event_types": item_event_types,
        "event_type_counts": sorted_counts,
        "sample_item_event_keys": sample_item_event_keys,
        "top_keys": top_keys,
    }


class ReadOnlyMatchSource(Protocol):
    """Strictly read-only interface for LCU match-history & timeline retrieval (GET-only)."""

    def resolve_riot_id(self, game_name: str, tag_line: str) -> str | None: ...

    def fetch_player_matches(self, puuid: str, *, beg_index: int = 0, end_index: int = 19) -> list[dict[str, Any]]: ...

    def fetch_game_detail(self, game_id: int) -> dict[str, Any] | None: ...

    def fetch_game_timeline(self, game_id: int) -> dict[str, Any] | None: ...


class LcuMatchHistoryAdapter:
    """Strictly read-only HTTP GET adapter for CN LCU match-history & timeline APIs."""

    def __init__(
        self,
        *,
        preferred_lockfile: str = "",
        http_client: httpx.Client | None = None,
        min_interval_s: float = 0.25,
        jitter_s: float = 0.0,
        stop_on_429: bool = False,
        max_transient_retries: int = 2,
        timeout_s: float = 4.0,
    ) -> None:
        self.preferred_lockfile = preferred_lockfile
        self._injected_client = http_client
        self._client: httpx.Client | None = http_client
        self._min_interval_s = max(0.0, float(min_interval_s))
        self._jitter_s = max(0.0, float(jitter_s))
        self._stop_on_429 = bool(stop_on_429)
        self._max_transient_retries = max(0, int(max_transient_retries))
        self._timeout_s = max(1.0, float(timeout_s))
        self._last_req_ts: float = 0.0
        self.last_error: str = ""
        self.request_count: int = 0
        self.rate_limited: bool = False

    def close(self) -> None:
        if self._client is not None and self._client is not self._injected_client:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

    def _ensure_client(self) -> httpx.Client | None:
        if self._client is not None:
            return self._client
        creds = find_lcu_credentials(self.preferred_lockfile)
        if creds is None:
            self.last_error = "未检测到 LeagueClient lockfile"
            return None
        import base64

        token = base64.b64encode(f"riot:{creds.password}".encode("utf-8")).decode("ascii")
        self._client = httpx.Client(
            base_url=f"{creds.protocol}://127.0.0.1:{creds.port}",
            headers={"Authorization": f"Basic {token}", "Accept": "application/json"},
            verify=False,
            timeout=self._timeout_s,
            trust_env=False,
        )
        self.last_error = ""
        return self._client

    def _pace(self) -> None:
        if self._min_interval_s <= 0.0 and self._jitter_s <= 0.0:
            return
        now = time.monotonic()
        target_gap = self._min_interval_s + (random.uniform(0.0, self._jitter_s) if self._jitter_s > 0.0 else 0.0)
        elapsed = now - self._last_req_ts
        if self._last_req_ts > 0.0 and elapsed < target_gap:
            time.sleep(target_gap - elapsed)
        self._last_req_ts = time.monotonic()

    def _get_json(self, path: str) -> tuple[int, Any | None]:
        """Execute strictly read-only HTTP GET with bounded backoff on 5xx, 0-retry on 403/404, and optional 429 circuit breaker."""
        if self._stop_on_429 and self.rate_limited:
            return 429, None
        client = self._ensure_client()
        if client is None:
            return 0, None

        for attempt in range(self._max_transient_retries + 1):
            self._pace()
            self.request_count += 1
            try:
                resp = client.get(path)
                code = int(resp.status_code)
                if code == 200:
                    self.last_error = ""
                    return code, resp.json()
                if code == 429 and self._stop_on_429:
                    self.rate_limited = True
                    self.last_error = "HTTP 429"
                    return code, None
                if code in (400, 401, 403, 404):
                    self.last_error = f"HTTP {code}"
                    return code, None
                if code in (429, 500, 502, 503, 504) and attempt < self._max_transient_retries:
                    time.sleep(min(2.0, 0.35 * (2 ** attempt)))
                    continue
                self.last_error = f"HTTP {code}"
                return code, None
            except Exception as exc:
                self.last_error = str(exc)
                if attempt < self._max_transient_retries:
                    time.sleep(min(2.0, 0.35 * (2 ** attempt)))
                    continue
                return 0, None
        return 0, None

    def get_current_summoner(self) -> dict[str, Any] | None:
        code, data = self._get_json("/lol-summoner/v1/current-summoner")
        return data if code == 200 and isinstance(data, dict) else None

    def resolve_riot_id(self, game_name: str, tag_line: str) -> str | None:
        gn = str(game_name or "").strip()
        tl = str(tag_line or "").strip()
        if not gn or not tl:
            return None
        path = f"/lol-summoner/v1/alias/lookup?gameName={quote(gn)}&tagLine={quote(tl)}"
        code, data = self._get_json(path)
        if code == 200 and isinstance(data, dict):
            puuid = str(data.get("puuid") or "").strip()
            return puuid or None
        return None

    def fetch_player_matches(self, puuid: str, *, beg_index: int = 0, end_index: int = 19) -> list[dict[str, Any]]:
        pid = str(puuid or "").strip()
        if not pid:
            return []
        beg = max(0, int(beg_index))
        end = max(beg, min(beg + 19, int(end_index)))
        safe_pid = quote(pid, safe="-_")
        code, data = self._get_json(
            f"/lol-match-history/v1/products/lol/{safe_pid}/matches?begIndex={beg}&endIndex={end}"
        )
        if code != 200 or not isinstance(data, dict):
            return []
        games_field = data.get("games")
        if isinstance(games_field, dict):
            games = games_field.get("games")
        elif isinstance(games_field, list):
            games = games_field
        else:
            games = None
        return [g for g in games if isinstance(g, dict)] if isinstance(games, list) else []

    def fetch_game_detail(self, game_id: int) -> dict[str, Any] | None:
        gid = int(game_id)
        if gid <= 0:
            return None
        code, data = self._get_json(f"/lol-match-history/v1/games/{gid}")
        return data if code == 200 and isinstance(data, dict) else None

    def fetch_game_timeline(self, game_id: int) -> dict[str, Any] | None:
        gid = int(game_id)
        if gid <= 0:
            return None
        code, data = self._get_json(f"/lol-match-history/v1/game-timelines/{gid}")
        return data if code == 200 and isinstance(data, dict) else None

    def _probe_single_game(self, gid: int) -> tuple[dict[str, Any], dict[str, Any]]:
        """Probe game detail and timeline structure for a single match ID (zero PII)."""
        detail = self.fetch_game_detail(gid)
        if isinstance(detail, dict):
            parts = detail.get("participants") or []
            sample_stats_keys = (
                sorted((parts[0].get("stats") or {}).keys())
                if parts and isinstance(parts[0], dict) and isinstance(parts[0].get("stats"), dict)
                else []
            )
            aug_keys_present = [k for k in sample_stats_keys if "augment" in k.lower()]
            detail_probe: dict[str, Any] = {
                "ok": True,
                "game_id": gid,
                "queue_id": int(detail.get("queueId") or 0),
                "participants_count": len(parts),
                "has_participant_identities": bool(detail.get("participantIdentities")),
                "augment_stat_keys": aug_keys_present,
                "top_keys": sorted(detail.keys()),
            }
        else:
            detail_probe = {"ok": False, "game_id": gid, "error": self.last_error}

        timeline = self.fetch_game_timeline(gid)
        timeline_probe = inspect_cn_timeline_structure(timeline)
        timeline_probe["game_id"] = gid
        if not timeline_probe["ok"] and self.last_error:
            timeline_probe["error"] = self.last_error
        return detail_probe, timeline_probe

    def probe_endpoints(self, *, game_id: int | None = None) -> dict[str, Any]:
        """Probe live LCU read-only endpoints (zero PII in output); gracefully reports offline state."""
        explicit_gid = int(game_id) if game_id is not None else None
        report: dict[str, Any] = {
            "online": False,
            "reason": "",
            "target_game_id": explicit_gid,
            "probes": {},
            "contracts": list(CN_LCU_READONLY_CONTRACTS),
        }

        if self._ensure_client() is None:
            report["reason"] = self.last_error or "LeagueClient 未运行或无法读取只读会话"
            return report

        me = self.get_current_summoner()
        has_summoner = isinstance(me, dict) and bool(str(me.get("puuid") or "").strip())
        if has_summoner and isinstance(me, dict):
            my_puuid = str(me.get("puuid") or "").strip()
            report["online"] = True
            report["reason"] = "ok"
            report["probes"]["current_summoner"] = {
                "ok": True,
                "keys": sorted(me.keys()),
                "puuid_hash": hash_puuid(my_puuid),
            }
        elif explicit_gid is None:
            report["reason"] = self.last_error or "LeagueClient 未运行或无法读取只读会话"
            return report

        if explicit_gid is not None:
            if explicit_gid <= 0:
                err_msg = f"invalid_game_id:{explicit_gid}"
                tl_invalid = inspect_cn_timeline_structure(None)
                tl_invalid["game_id"] = explicit_gid
                tl_invalid["error"] = err_msg
                report["probes"]["game_detail"] = {"ok": False, "game_id": explicit_gid, "error": err_msg}
                report["probes"]["game_timeline"] = tl_invalid
                if not report["online"]:
                    report["reason"] = err_msg
                return report

            detail_probe, timeline_probe = self._probe_single_game(explicit_gid)
            report["probes"]["game_detail"] = detail_probe
            report["probes"]["game_timeline"] = timeline_probe
            if detail_probe.get("ok") or timeline_probe.get("ok"):
                report["online"] = True
                report["reason"] = "ok"
            elif not report["online"]:
                report["reason"] = self.last_error or "LeagueClient 未运行或无法读取只读会话"
            return report

        my_puuid = str(me["puuid"]).strip()  # type: ignore[index]
        matches = self.fetch_player_matches(my_puuid, beg_index=0, end_index=4)
        queue_ids_seen = [int(g.get("queueId") or 0) for g in matches]
        report["probes"]["match_history"] = {
            "ok": len(matches) > 0,
            "returned_count": len(matches),
            "queue_ids_seen": queue_ids_seen,
            "sample_keys": sorted(matches[0].keys()) if matches else [],
        }

        target_game = next(
            (g for g in matches if int(g.get("queueId") or 0) in MAYHEM_VALID_QUEUE_IDS),
            matches[0] if matches else None,
        )
        if isinstance(target_game, dict) and int(target_game.get("gameId") or 0) > 0:
            gid = int(target_game["gameId"])
            report["target_game_id"] = gid
            detail_probe, timeline_probe = self._probe_single_game(gid)
            report["probes"]["game_detail"] = detail_probe
            report["probes"]["game_timeline"] = timeline_probe

        return report


@dataclass(frozen=True)
class SeedAccount:
    """Top-Elo seed entry (tournament leaderboard or verified high-Elo premade account)."""

    source: str = "tournament_top"  # "tournament_top" | "high_elo_premade"
    puuid: str = ""
    riot_id: str = ""  # Optional "GameName#TagLine" resolved via read-only alias lookup
    anchor_rating: float = 4350.0


@dataclass(frozen=True)
class SeedCrawlConfig:
    """Bounded BFS crawl configuration enforcing strict queueId=2400/2401/2402 & duration>=300s."""

    max_depth: int = 2
    matches_per_player: int = 20
    max_players: int = 200
    max_matches: int = 1000
    min_cooccurrence_for_hop: int = 1
    min_candidate_wr_for_hop: float = 0.0
    fetch_timelines: bool = True
    salt: str = DEFAULT_PUUID_HASH_SALT
    platform_id: str = "cn"


@dataclass
class CrawlStats:
    """Audit counters proving strict queue/duration filtering and zero-PII hygiene."""

    seeds_resolved: int = 0
    seeds_unresolved: int = 0
    players_expanded: int = 0
    hidden_history_players: int = 0
    valid_matches_collected: int = 0
    duplicate_matches_skipped: int = 0
    dropped_queue_450: int = 0
    dropped_other_queue: int = 0
    dropped_short_duration: int = 0
    dropped_early_surrender: int = 0
    dropped_invalid_payload: int = 0
    timeline_hits: int = 0
    timeline_misses: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "seeds_resolved": self.seeds_resolved,
            "seeds_unresolved": self.seeds_unresolved,
            "players_expanded": self.players_expanded,
            "hidden_history_players": self.hidden_history_players,
            "valid_matches_collected": self.valid_matches_collected,
            "duplicate_matches_skipped": self.duplicate_matches_skipped,
            "dropped_queue_450": self.dropped_queue_450,
            "dropped_other_queue": self.dropped_other_queue,
            "dropped_short_duration": self.dropped_short_duration,
            "dropped_early_surrender": self.dropped_early_surrender,
            "dropped_invalid_payload": self.dropped_invalid_payload,
            "timeline_hits": self.timeline_hits,
            "timeline_misses": self.timeline_misses,
        }


@dataclass(frozen=True)
class CrawlResult:
    """Output of a bounded BFS top-Elo seed crawl (strictly zero raw PUUIDs in persisted data)."""

    matches: tuple[FlywheelMatchRecord, ...]
    seed_anchors: dict[str, float]  # puuid_hash -> anchor_rating
    seed_sources: dict[str, str]  # puuid_hash -> source
    player_depths: dict[str, int]  # puuid_hash -> shortest BFS hop distance from seed
    stats: CrawlStats


def _parse_riot_id(riot_id: str) -> tuple[str, str]:
    text = str(riot_id or "").strip()
    if "#" not in text:
        return "", ""
    name, tag = text.split("#", 1)
    return name.strip(), tag.strip()


def _extract_raw_puuids_from_game_detail(game_detail: Mapping[str, Any]) -> list[tuple[str, int]]:
    """Return in-memory-only list of (raw_puuid, won) for BFS frontier discovery; never persisted."""
    pid_to_won: dict[int, int] = {}
    for part in game_detail.get("participants") or []:
        if not isinstance(part, Mapping):
            continue
        pid = int(part.get("participantId") or 0)
        stats = part.get("stats") if isinstance(part.get("stats"), Mapping) else {}
        if pid > 0 and "win" in stats:
            pid_to_won[pid] = 1 if bool(stats.get("win")) else 0

    out: list[tuple[str, int]] = []
    seen: set[str] = set()
    for ident in game_detail.get("participantIdentities") or []:
        if not isinstance(ident, Mapping):
            continue
        pid = int(ident.get("participantId") or 0)
        player = ident.get("player")
        if not isinstance(player, Mapping):
            continue
        raw = str(player.get("puuid") or "").strip()
        if raw and raw not in seen:
            seen.add(raw)
            out.append((raw, pid_to_won.get(pid, 0)))
    return out


class TopEloSeedCrawler:
    """BFS 10-player snowball crawler starting from top-Elo tournament & premade seed accounts."""

    def __init__(
        self,
        source: ReadOnlyMatchSource,
        *,
        catalog: CompletedItemCatalog | None = None,
        config: SeedCrawlConfig | None = None,
    ) -> None:
        self.source = source
        self.catalog = catalog or CompletedItemCatalog.default()
        self.config = config or SeedCrawlConfig()

    def crawl(
        self,
        seeds: Sequence[SeedAccount],
        *,
        output_jsonl_path: Path | str | None = None,
    ) -> CrawlResult:
        stats = CrawlStats()
        cfg = self.config

        # Pre-load previously collected matches when resuming a zero-PII JSONL checkpoint
        collected: list[FlywheelMatchRecord] = []
        seen_game_ids: set[int] = set()
        seen_match_keys: set[str] = set()
        out_path = Path(output_jsonl_path) if output_jsonl_path else None
        if out_path is not None and out_path.is_file():
            for line in out_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = FlywheelMatchRecord.from_dict(json.loads(line))
                    if rec.match_key and rec.match_key not in seen_match_keys:
                        seen_match_keys.add(rec.match_key)
                        if rec.game_id > 0:
                            seen_game_ids.add(rec.game_id)
                        collected.append(rec)
                except Exception:
                    continue

        seed_anchors: dict[str, float] = {}
        seed_sources: dict[str, str] = {}
        player_depths: dict[str, int] = {}

        # In-memory-only BFS queue storing (raw_puuid, puuid_hash, depth); never written to disk
        queue: deque[tuple[str, str, int]] = deque()
        queued_or_visited: set[str] = set()

        for s in seeds:
            raw_puuid = str(s.puuid or "").strip()
            if not raw_puuid and s.riot_id:
                gn, tl = _parse_riot_id(s.riot_id)
                if gn and tl:
                    raw_puuid = self.source.resolve_riot_id(gn, tl) or ""
            if not raw_puuid:
                stats.seeds_unresolved += 1
                continue
            p_hash = hash_puuid(raw_puuid, salt=cfg.salt)
            stats.seeds_resolved += 1
            seed_anchors[p_hash] = float(s.anchor_rating)
            seed_sources[p_hash] = str(s.source or "tournament_top")
            player_depths[p_hash] = 0
            if p_hash not in queued_or_visited:
                queued_or_visited.add(p_hash)
                queue.append((raw_puuid, p_hash, 0))

        # Candidate stats for next-hop BFS admission filtering
        cand_raw_puuid: dict[str, str] = {}
        cand_cooccur: dict[str, int] = defaultdict(int)
        cand_wins: dict[str, int] = defaultdict(int)
        cand_min_depth: dict[str, int] = {}

        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)

        while queue and stats.players_expanded < cfg.max_players and len(collected) < cfg.max_matches:
            raw_puuid, p_hash, depth = queue.popleft()
            stats.players_expanded += 1

            end_idx = max(0, min(19, cfg.matches_per_player - 1))
            summaries = self.source.fetch_player_matches(raw_puuid, beg_index=0, end_index=end_idx)
            if not summaries:
                stats.hidden_history_players += 1
                continue

            for summary in summaries:
                if len(collected) >= cfg.max_matches:
                    break
                gid = int(summary.get("gameId") or 0)
                if gid <= 0:
                    stats.dropped_invalid_payload += 1
                    continue
                if gid in seen_game_ids:
                    stats.duplicate_matches_skipped += 1
                    continue

                qid = int(summary.get("queueId") or 0)
                if qid == CLASSIC_ARAM_QUEUE_ID:
                    stats.dropped_queue_450 += 1
                    continue
                if qid not in MAYHEM_VALID_QUEUE_IDS:
                    stats.dropped_other_queue += 1
                    continue

                dur = int(summary.get("gameDuration") or 0)
                if dur > 86400:
                    dur //= 1000
                if dur < MIN_VALID_DURATION_S:
                    stats.dropped_short_duration += 1
                    continue

                seen_game_ids.add(gid)
                detail = self.source.fetch_game_detail(gid)
                if not isinstance(detail, dict):
                    stats.dropped_invalid_payload += 1
                    continue

                timeline = self.source.fetch_game_timeline(gid) if cfg.fetch_timelines else None
                if cfg.fetch_timelines:
                    if isinstance(timeline, dict) and timeline.get("frames"):
                        stats.timeline_hits += 1
                    else:
                        stats.timeline_misses += 1

                rec, reason = extract_flywheel_match_from_lcu(
                    detail,
                    timeline=timeline,
                    catalog=self.catalog,
                    salt=cfg.salt,
                    platform_id=cfg.platform_id,
                )
                if rec is None:
                    if reason == "early_surrender":
                        stats.dropped_early_surrender += 1
                    elif reason.startswith("duration_too_short"):
                        stats.dropped_short_duration += 1
                    elif reason == f"unsupported_queue_id:{CLASSIC_ARAM_QUEUE_ID}":
                        stats.dropped_queue_450 += 1
                    elif reason.startswith("unsupported_queue_id"):
                        stats.dropped_other_queue += 1
                    else:
                        stats.dropped_invalid_payload += 1
                    continue

                if rec.match_key in seen_match_keys:
                    stats.duplicate_matches_skipped += 1
                    continue

                seen_match_keys.add(rec.match_key)
                collected.append(rec)
                stats.valid_matches_collected += 1

                if out_path is not None:
                    with out_path.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(rec.to_dict(), ensure_ascii=False) + "\n")

                # Discover co-occurring 9 players for next BFS hop
                next_depth = depth + 1
                if next_depth <= cfg.max_depth:
                    for peer_raw, peer_won in _extract_raw_puuids_from_game_detail(detail):
                        peer_hash = hash_puuid(peer_raw, salt=cfg.salt)
                        if peer_hash not in player_depths or next_depth < player_depths[peer_hash]:
                            player_depths[peer_hash] = next_depth
                        if peer_hash in queued_or_visited:
                            continue
                        cand_raw_puuid[peer_hash] = peer_raw
                        cand_cooccur[peer_hash] += 1
                        cand_wins[peer_hash] += peer_won
                        if peer_hash not in cand_min_depth or next_depth < cand_min_depth[peer_hash]:
                            cand_min_depth[peer_hash] = next_depth

                        co_cnt = cand_cooccur[peer_hash]
                        cand_wr = cand_wins[peer_hash] / max(1, co_cnt)
                        if (
                            co_cnt >= cfg.min_cooccurrence_for_hop
                            and cand_wr >= cfg.min_candidate_wr_for_hop
                            and len(queued_or_visited) < cfg.max_players
                        ):
                            queued_or_visited.add(peer_hash)
                            queue.append((peer_raw, peer_hash, cand_min_depth[peer_hash]))

        return CrawlResult(
            matches=tuple(collected),
            seed_anchors=seed_anchors,
            seed_sources=seed_sources,
            player_depths=player_depths,
            stats=stats,
        )


def select_top_band_matches(
    matches: Sequence[FlywheelMatchRecord],
    states: Mapping[str, PlayerEloState],
    *,
    top_pct: float = 0.05,
    min_match_avg_elo: float | None = None,
    min_known_players: int = 6,
) -> tuple[list[FlywheelMatchRecord], float]:
    """Slice top 1%-5% matches (or >= min_match_avg_elo) by 10-player average HexElo for bands/high/."""
    scored: list[tuple[float, FlywheelMatchRecord]] = []
    for m in matches:
        ratings = [states[p.puuid_hash].rating for p in m.players if p.puuid_hash in states]
        if len(ratings) < min_known_players:
            continue
        avg_elo = sum(ratings) / len(ratings)
        scored.append((avg_elo, m))

    if not scored:
        return [], 0.0

    scored.sort(key=lambda pair: pair[0], reverse=True)
    if min_match_avg_elo is not None:
        selected = [m for avg, m in scored if avg >= float(min_match_avg_elo)]
        threshold = float(min_match_avg_elo)
        return selected, threshold

    clamped_pct = max(0.01, min(1.0, float(top_pct)))
    take_n = max(1, int(round(len(scored) * clamped_pct)))
    chosen = scored[:take_n]
    threshold = round(chosen[-1][0], 2)
    return [m for _, m in chosen], threshold
