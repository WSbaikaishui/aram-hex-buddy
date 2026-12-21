"""Pure read-only LCU 10-player LobbyScout (strength rating, streak/premade detection, zero-PII AI export)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
import hashlib
import logging
import math
import time
from typing import TYPE_CHECKING, Any, Callable

from hex_helper.aram_elo.protocol import hash_puuid

if TYPE_CHECKING:
    from hex_helper.data.store import DataStore
    from hex_helper.game.lcu_client import LcuClient

logger = logging.getLogger(__name__)

ARAM_SCOUT_QUEUE_IDS: frozenset[int] = frozenset({2400, 2401, 2402})
ARAM_SCOUT_GAME_MODES: frozenset[str] = frozenset({"KIWI", "MAYHEM"})

DEFAULT_UNRANKED_RATING = 0
UNRATED_LABEL = "暂无评分"
MIN_HEX_RATING = 1200
MAX_HEX_RATING = 4200

_TIER_BASE_RATINGS: dict[str, int] = {
    "IRON": 1350,
    "BRONZE": 1550,
    "SILVER": 1750,
    "GOLD": 2000,
    "PLATINUM": 2250,
    "EMERALD": 2500,
    "DIAMOND": 2850,
    "MASTER": 3250,
    "GRANDMASTER": 3550,
    "CHALLENGER": 3850,
}

_APEX_TIERS: frozenset[str] = frozenset({"MASTER", "GRANDMASTER", "CHALLENGER"})

_DIVISION_OFFSETS: dict[str, int] = {
    "IV": -60,
    "4": -60,
    "III": -20,
    "3": -20,
    "II": 20,
    "2": 20,
    "I": 60,
    "1": 60,
}

_TIER_SHORT_CN: dict[str, str] = {
    "IRON": "铁",
    "BRONZE": "铜",
    "SILVER": "银",
    "GOLD": "金",
    "PLATINUM": "铂",
    "EMERALD": "翡翠",
    "DIAMOND": "钻",
    "MASTER": "大师",
    "GRANDMASTER": "宗师",
    "CHALLENGER": "王者",
}

_TIER_FULL_CN: dict[str, str] = {
    "IRON": "黑铁",
    "BRONZE": "青铜",
    "SILVER": "白银",
    "GOLD": "黄金",
    "PLATINUM": "铂金",
    "EMERALD": "翡翠",
    "DIAMOND": "钻石",
    "MASTER": "大师",
    "GRANDMASTER": "宗师",
    "CHALLENGER": "王者",
}

_DIVISION_CN: dict[str, str] = {
    "I": "一",
    "1": "一",
    "II": "二",
    "2": "二",
    "III": "三",
    "3": "三",
    "IV": "四",
    "4": "四",
}

_PREMADE_LABELS: tuple[str, ...] = ("车队A", "车队B", "车队C", "车队D")


@dataclass(frozen=True)
class PlayerScoutCard:
    """Read-only pre-game strength profile for a single lobby participant."""

    puuid: str
    summoner_name: str
    champion_id: str
    champion_name: str
    team: str  # "ORDER" | "CHAOS"
    hex_rating: int
    rank_label: str
    aram_wr: float
    aram_games: int
    kda: float
    streak_tag: str
    premade_group: str
    hidden_history: bool
    is_mvp_carry: bool = False
    is_unrated: bool = False
    rank_prior: int = 0
    perf_score: int = 0
    eval_tier: str = ""
    eval_tags: tuple[str, ...] = ()
    avg_dpm: int = 0
    dmg_gold_ratio: float = 0.0
    relation_buddies: int = 0
    relation_note: str = ""
    riot_id: str = ""


def _is_rated_card(card: PlayerScoutCard) -> bool:
    return (not card.is_unrated) and card.hex_rating > 0


def _same_scout_card(a: PlayerScoutCard, b: PlayerScoutCard | None) -> bool:
    if b is None:
        return False
    if a is b:
        return True
    if a.puuid and b.puuid:
        return a.puuid == b.puuid
    return (a.team, a.champion_id, a.champion_name, a.hex_rating) == (
        b.team,
        b.champion_id,
        b.champion_name,
        b.hex_rating,
    )


def _card_rank_key(card: PlayerScoutCard) -> tuple[int, int, float, int, float]:
    return (
        0 if (card.is_unrated or card.hex_rating <= 0) else 1,
        card.hex_rating,
        card.aram_wr,
        card.aram_games,
        card.kda,
    )


def _format_enemy_tag(card: PlayerScoutCard) -> str:
    parts: list[str] = []
    if card.rank_label:
        parts.append(card.rank_label)
    if card.aram_games > 0:
        parts.append(f"WR{int(round(card.aram_wr * 100))}%({card.aram_games}场)")
    elif card.hidden_history:
        parts.append("隐藏战绩")
    if card.streak_tag:
        parts.append(card.streak_tag)
    if card.premade_group:
        parts.append(card.premade_group)
    return "·".join(parts)


@dataclass(frozen=True)
class LobbyScoutSnapshot:
    """10-player read-only lobby intelligence snapshot with zero-PII coach export."""

    my_team: tuple[PlayerScoutCard, ...]
    enemy_team: tuple[PlayerScoutCard, ...]
    mvp_card: PlayerScoutCard | None
    mvp_lead_gap: int
    top_enemy_card: PlayerScoutCard | None
    premade_notes: tuple[str, ...]
    degraded_count: int

    def to_coach_context(self) -> dict[str, Any]:
        """Export compact tactical lobby context strictly stripped of raw PUUIDs and summoner names."""
        rated_enemies = [c for c in self.enemy_team if _is_rated_card(c)]
        rated_allies = [c for c in self.my_team if _is_rated_card(c)]

        top_enemy = self.top_enemy_card
        if top_enemy is not None and not _is_rated_card(top_enemy):
            top_enemy = None
        if top_enemy is None and rated_enemies:
            top_enemy = max(rated_enemies, key=_card_rank_key)

        ally_mvp = max(rated_allies, key=_card_rank_key) if rated_allies else None

        enemy_groups: dict[str, list[str]] = defaultdict(list)
        for card in self.enemy_team:
            if card.premade_group:
                enemy_groups[card.premade_group].append(card.champion_name or f"英雄#{card.champion_id}")

        enemy_premades: list[str] = []
        for grp in sorted(enemy_groups.keys()):
            members = enemy_groups[grp]
            if len(members) >= 2:
                enemy_premades.append(f"{len(members)}黑({'+'.join(members)})")

        unrated_enemy_count = sum(1 for c in self.enemy_team if not _is_rated_card(c))
        if rated_allies and rated_enemies:
            avg_my = sum(c.hex_rating for c in rated_allies) / len(rated_allies)
            avg_enemy = sum(c.hex_rating for c in rated_enemies) / len(rated_enemies)
            team_elo_gap = int(round(avg_my - avg_enemy))
        else:
            team_elo_gap = 0

        weak_candidates = [
            c for c in rated_enemies
            if c.aram_games >= 3 or "连败" in c.streak_tag
        ]
        enemy_weak_link = ""
        if weak_candidates:
            weakest = min(weak_candidates, key=_card_rank_key)
            if not _same_scout_card(weakest, top_enemy):
                champ_disp = weakest.champion_name or (f"英雄#{weakest.champion_id}" if weakest.champion_id else "")
                if champ_disp:
                    streak_part = f",{weakest.streak_tag}" if weakest.streak_tag else ""
                    enemy_weak_link = f"{champ_disp}({weakest.hex_rating}{streak_part})"

        ctx: dict[str, Any] = {
            "top_enemy_champion": top_enemy.champion_name if top_enemy is not None else "",
            "top_enemy_rating": int(top_enemy.hex_rating) if top_enemy is not None else 0,
            "top_enemy_tag": _format_enemy_tag(top_enemy) if top_enemy is not None else "",
            "enemy_premades": enemy_premades,
            "ally_mvp_champion": ally_mvp.champion_name if ally_mvp is not None else "",
            "ally_mvp_rating": int(ally_mvp.hex_rating) if ally_mvp is not None else 0,
            "unrated_enemy_count": unrated_enemy_count,
            "team_elo_gap": team_elo_gap,
        }
        if enemy_weak_link:
            ctx["enemy_weak_link"] = enemy_weak_link
        return ctx


def _extract_ranked_entry(ranked_stats: dict[str, Any] | None) -> tuple[str, str]:
    if not isinstance(ranked_stats, dict):
        return "", ""

    queue_map = ranked_stats.get("queueMap")
    candidates: list[Any] = []
    if isinstance(queue_map, dict):
        candidates.append(queue_map.get("RANKED_SOLO_5x5"))
        candidates.append(queue_map.get("RANKED_FLEX_SR"))
    candidates.append(ranked_stats.get("highestRankedEntrySR"))
    candidates.append(ranked_stats.get("highestRankedEntry"))

    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        tier = str(entry.get("tier") or "").strip().upper()
        if tier in _TIER_BASE_RATINGS:
            division = str(entry.get("division") or "").strip().upper()
            return tier, division
    return "", ""


def _compute_tier_base_and_label(ranked_stats: dict[str, Any] | None) -> tuple[int, str]:
    tier, division = _extract_ranked_entry(ranked_stats)
    if not tier:
        return DEFAULT_UNRANKED_RATING, "未定级"

    base = _TIER_BASE_RATINGS[tier]
    if tier in _APEX_TIERS:
        return base, _TIER_FULL_CN[tier]

    div_offset = _DIVISION_OFFSETS.get(division, 0)
    div_cn = _DIVISION_CN.get(division, "")
    label = f"{_TIER_SHORT_CN[tier]}{div_cn}" if div_cn else _TIER_FULL_CN[tier]
    return base + div_offset, label


def _safe_int(val: Any, default: int = 0) -> int:
    """Safely parse untrusted LCU JSON values into int, rejecting bool and non-finite floats."""
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) else default
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return default
        try:
            return int(text)
        except ValueError:
            try:
                fval = float(text)
            except ValueError:
                return default
            return int(fval) if math.isfinite(fval) else default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _order_games_newest_first(games: list[dict[str, Any]]) -> list[dict[str, Any]]:
    timestamps: list[int] = []
    for g in games:
        ts = _safe_int(g.get("gameCreation"), 0)
        if ts > 0:
            timestamps.append(ts)
    if len(timestamps) >= 2 and len(set(timestamps)) > 1:
        return sorted(games, key=lambda g: _safe_int(g.get("gameCreation"), 0), reverse=True)
    return list(games)


def _extract_player_participant(game: dict[str, Any], puuid: str) -> dict[str, Any] | None:
    participants = game.get("participants")
    if not isinstance(participants, list) or not participants:
        return None

    if len(participants) == 1:
        first = participants[0]
        return first if isinstance(first, dict) else None

    target_pid: int | None = None
    identities = game.get("participantIdentities")
    if isinstance(identities, list) and puuid:
        for ident in identities:
            if not isinstance(ident, dict):
                continue
            player = ident.get("player")
            if isinstance(player, dict) and str(player.get("puuid") or "").strip() == puuid:
                pid_val = ident.get("participantId")
                if isinstance(pid_val, int) and not isinstance(pid_val, bool):
                    target_pid = pid_val
                    break

    for part in participants:
        if not isinstance(part, dict):
            continue
        if target_pid is not None and part.get("participantId") == target_pid:
            return part
        if puuid and str(part.get("puuid") or "").strip() == puuid:
            return part
    return None


def _extract_player_stats(game: dict[str, Any], puuid: str) -> dict[str, Any] | None:
    part = _extract_player_participant(game, puuid)
    if not isinstance(part, dict):
        return None
    stats = part.get("stats")
    return stats if isinstance(stats, dict) else None


def _analyze_match_history(
    games: list[dict[str, Any]],
    puuid: str,
) -> tuple[float, int, float, str, set[int]]:
    """Return (aram_wr, aram_games, kda, streak_tag, recent_game_ids)."""
    if not games:
        return 0.0, 0, 0.0, "", set()

    ordered = _order_games_newest_first(games)
    game_ids: set[int] = set()
    outcomes: list[bool] = []
    kills_sum = 0
    deaths_sum = 0
    assists_sum = 0

    for game in ordered:
        gid_int = _safe_int(game.get("gameId"), 0)
        if gid_int > 0:
            game_ids.add(gid_int)

        qid_int = _safe_int(game.get("queueId"), 0)
        if qid_int == 450:
            continue
        mode_str = str(game.get("gameMode") or "").strip().upper()
        if qid_int not in ARAM_SCOUT_QUEUE_IDS and mode_str not in ARAM_SCOUT_GAME_MODES:
            continue

        stats = _extract_player_stats(game, puuid)
        if not stats:
            continue
        if "win" not in stats:
            continue
        outcomes.append(bool(stats.get("win")))
        kills_sum += max(0, _safe_int(stats.get("kills"), 0))
        deaths_sum += max(0, _safe_int(stats.get("deaths"), 0))
        assists_sum += max(0, _safe_int(stats.get("assists"), 0))

    aram_games = len(outcomes)
    if aram_games == 0:
        return 0.0, 0, 0.0, "", game_ids

    aram_wr = round(sum(1 for w in outcomes if w) / aram_games, 4)
    kda = round((kills_sum + assists_sum) / max(1, deaths_sum), 2)

    first_outcome = outcomes[0]
    streak = 0
    for outcome in outcomes:
        if outcome == first_outcome:
            streak += 1
        else:
            break
    streak_tag = ""
    if streak >= 3:
        streak_tag = f"{streak}连胜" if first_outcome else f"{streak}连败"

    return aram_wr, aram_games, kda, streak_tag, game_ids


def _map_eval_tier(perf_score: int, hex_rating: int, aram_wr: float, aram_games: int) -> str:
    """Map composite Mayhem performance score to community horse-tier label (hh-lol-prophet / LeagueAkari style)."""
    if aram_games <= 0 or perf_score <= 0:
        return ""
    if perf_score >= 158 or (hex_rating >= 3200 and aram_wr >= 0.65 and perf_score >= 142):
        return "通天代"
    if perf_score >= 136 or (hex_rating >= 2850 and perf_score >= 126):
        return "小代"
    if perf_score >= 116:
        return "上等马"
    if perf_score >= 98:
        return "中等马"
    if perf_score >= 82:
        return "下等马"
    return "牛马"


def _compute_player_evaluation(
    games: list[dict[str, Any]],
    puuid: str,
    *,
    current_champ_id: str = "",
    hex_rating: int = 0,
    aram_wr: float = 0.0,
    aram_games: int = 0,
    streak_tag: str = "",
) -> tuple[int, str, tuple[str, ...], int, float]:
    """Compute multi-dimensional ARAM: Mayhem performance score, horse tier, and playstyle tags.

    Combines recency-weighted win/KDA/damage-per-gold/tank-heal contribution and multi-kill spikes
    directly from read-only LCU match history (zero extra HTTP calls).
    """
    if not games or aram_games <= 0:
        return 0, "", (), 0, 0.0

    ordered = _order_games_newest_first(games)
    now_ms = int(time.time() * 1000)
    valid_ts = [_safe_int(g.get("gameCreation"), 0) for g in ordered if _safe_int(g.get("gameCreation"), 0) > 0]
    ref_ts = now_ms
    if valid_ts and abs(now_ms - max(valid_ts)) > 7 * 86400 * 1000:
        ref_ts = max(valid_ts)

    weighted_score_sum = 0.0
    weight_sum = 0.0
    total_dmg = 0
    total_gold = 0
    total_dur_min = 0.0
    total_taken_mit = 0
    total_heal = 0
    total_deaths = 0
    dmg_games = 0
    dur_games = 0
    penta_total = 0
    quadra_total = 0
    champ_games = 0
    champ_wins = 0
    counted = 0

    for idx_g, game in enumerate(ordered):
        qid_int = _safe_int(game.get("queueId"), 0)
        if qid_int == 450:
            continue
        mode_str = str(game.get("gameMode") or "").strip().upper()
        if qid_int not in ARAM_SCOUT_QUEUE_IDS and mode_str not in ARAM_SCOUT_GAME_MODES:
            continue

        part = _extract_player_participant(game, puuid)
        if not isinstance(part, dict):
            continue
        stats = part.get("stats")
        if not isinstance(stats, dict) or "win" not in stats:
            continue

        counted += 1
        won = bool(stats.get("win"))
        k = max(0, _safe_int(stats.get("kills"), 0))
        d = max(0, _safe_int(stats.get("deaths"), 0))
        a = max(0, _safe_int(stats.get("assists"), 0))
        g_kda = (k + a) / max(1, d)
        total_deaths += d

        p_cid = str(_safe_int(part.get("championId"), 0) or "")
        if current_champ_id and p_cid == current_champ_id:
            champ_games += 1
            if won:
                champ_wins += 1

        dmg = max(0, _safe_int(stats.get("totalDamageDealtToChampions"), 0))
        gold = max(0, _safe_int(stats.get("goldEarned"), 0))
        taken = max(0, _safe_int(stats.get("totalDamageTaken"), 0))
        mitigated = max(0, _safe_int(stats.get("damageSelfMitigated"), 0))
        heal = max(0, _safe_int(stats.get("totalHeal"), 0))
        dur_s = max(0, _safe_int(game.get("gameDuration"), 0))
        if dur_s > 86400:
            dur_s //= 1000
        dur_min = dur_s / 60.0 if dur_s >= 180 else 0.0

        p_penta = max(0, _safe_int(stats.get("pentaKills"), 0))
        p_quadra = max(0, _safe_int(stats.get("quadraKills"), 0))
        p_triple = max(0, _safe_int(stats.get("tripleKills"), 0))
        penta_total += p_penta
        quadra_total += p_quadra

        # Per-game composite score centered at 100
        g_score = 100.0
        g_score += 13.0 if won else -11.0
        g_score += max(-22.0, min(36.0, (g_kda - 2.75) * 11.5))

        if dmg > 0 and gold > 0:
            dmg_games += 1
            total_dmg += dmg
            total_gold += gold
            ratio = dmg / max(1.0, float(gold))
            frontline_or_support = (taken + mitigated) >= 55000 or heal >= 18000
            if ratio >= 2.2:
                g_score += min(24.0, (ratio - 2.2) * 12.0)
            elif ratio < 1.5 and not frontline_or_support:
                g_score -= min(14.0, (1.5 - ratio) * 18.0)

        if dur_min > 0.0:
            dur_games += 1
            total_dur_min += dur_min
            total_taken_mit += taken + mitigated
            total_heal += heal
            tank_pm = (taken + mitigated) / dur_min
            heal_pm = heal / dur_min
            if tank_pm >= 4200.0:
                g_score += min(10.0, (tank_pm - 4200.0) / 500.0)
            if heal_pm >= 1100.0:
                g_score += min(10.0, (heal_pm - 1100.0) / 250.0)

        if p_penta > 0:
            g_score += 16.0
        elif p_quadra > 0:
            g_score += 9.0
        elif p_triple > 0:
            g_score += 4.0
        if k >= 18:
            g_score += 5.0
        if d >= 14:
            g_score -= 5.0

        # Recency decay weighting (recent 5h carries stronger weight like hh-lol-prophet)
        ts = _safe_int(game.get("gameCreation"), 0)
        if ts > 0 and ref_ts >= ts:
            age_h = (ref_ts - ts) / 3_600_000.0
            w = 1.35 if age_h <= 5.0 else (1.15 if age_h <= 24.0 else 1.0)
        else:
            w = 1.25 if idx_g < 3 else 1.0

        weighted_score_sum += g_score * w
        weight_sum += w

    if counted <= 0 or weight_sum <= 0.0:
        return 0, "", (), 0, 0.0

    # Shrink lightly toward 100 when sample size < 5 so 1-2 fluke games don't over-label
    raw_perf = weighted_score_sum / weight_sum
    conf = min(1.0, counted / 5.0)
    shrunk_perf = 100.0 + (raw_perf - 100.0) * conf
    perf_score = int(round(max(55.0, min(200.0, shrunk_perf))))

    avg_dpm = int(round(total_dmg / total_dur_min)) if (dur_games > 0 and total_dur_min > 0.0 and total_dmg > 0) else 0
    dmg_gold_ratio = round(total_dmg / max(1, total_gold), 2) if (dmg_games > 0 and total_gold > 0) else 0.0
    avg_deaths = total_deaths / max(1, counted)
    avg_tank_pm = (total_taken_mit / total_dur_min) if (dur_games > 0 and total_dur_min > 0.0) else 0.0
    avg_heal_pm = (total_heal / total_dur_min) if (dur_games > 0 and total_dur_min > 0.0) else 0.0

    eval_tier = _map_eval_tier(perf_score, hex_rating, aram_wr, counted)

    tags: list[str] = []
    if champ_games >= 3 or (champ_games >= 2 and (champ_wins / champ_games) >= 0.60):
        tags.append("绝活")
    if penta_total >= 1:
        tags.append("五杀狂魔")
    elif quadra_total >= 2:
        tags.append("多杀收割")
    if "连败" in streak_tag:
        try:
            streak_n = int(streak_tag.replace("连败", ""))
        except ValueError:
            streak_n = 0
        if streak_n >= 4:
            tags.append("红温警告")
    elif "连胜" in streak_tag:
        try:
            streak_n = int(streak_tag.replace("连胜", ""))
        except ValueError:
            streak_n = 0
        if streak_n >= 4:
            tags.append("手感火热")
    if avg_dpm >= 2600 and dmg_gold_ratio >= 2.6:
        tags.append("火力全开")
    elif avg_heal_pm >= 1200.0:
        tags.append("高能奶盾")
    elif avg_tank_pm >= 4400.0:
        tags.append("铁血前排")
    if avg_deaths >= 12.5 and counted >= 3:
        tags.append("敢死队")
    elif dmg_games >= 3 and dmg_gold_ratio < 1.35 and avg_tank_pm < 3200.0 and avg_heal_pm < 700.0 and aram_wr < 0.45:
        tags.append("输出低迷")

    return perf_score, eval_tier, tuple(tags[:2]), avg_dpm, dmg_gold_ratio


def _estimate_hex_rating(base_rating: int, aram_wr: float, aram_games: int, kda: float) -> int:
    if aram_games <= 0:
        return int(max(MIN_HEX_RATING, min(MAX_HEX_RATING, base_rating)))
    confidence = min(1.0, aram_games / 10.0)
    wr_adj = (aram_wr - 0.50) * 900.0 * confidence
    kda_adj = min(240.0, max(-160.0, (kda - 2.6) * 65.0)) * confidence
    raw = base_rating + wr_adj + kda_adj
    return int(round(max(MIN_HEX_RATING, min(MAX_HEX_RATING, raw))))


def _resolve_champion_name(
    champion_id: str,
    member: dict[str, Any],
    store: DataStore | None,
) -> str:
    if store is not None and champion_id:
        try:
            hero = store.get_hero(champion_id)
            if hero is not None and hero.name:
                return hero.name
        except Exception:
            pass
        static = getattr(store, "static", None)
        if static is not None:
            cn_map = getattr(static, "hero_cn_names", None)
            if isinstance(cn_map, dict) and cn_map.get(champion_id):
                return str(cn_map[champion_id])
            alias_fn = getattr(static, "get_champion_alias", None)
            if callable(alias_fn):
                alias = str(alias_fn(champion_id) or "").strip()
                if alias:
                    return alias

    explicit_name = str(member.get("championName") or "").strip()
    if explicit_name:
        return explicit_name
    if champion_id:
        return f"英雄#{champion_id}"
    return "未知英雄"


def _extract_summoner_name(member: dict[str, Any]) -> str:
    for key in ("summonerName", "riotIdGameName", "gameName", "summonerInternalName"):
        val = str(member.get(key) or "").strip()
        if val:
            return val
    return ""


def _extract_riot_id(member: dict[str, Any]) -> str:
    """Extract canonical 'gameName#tagLine' from an LCU member/summoner payload when available."""
    game_name = str(member.get("riotIdGameName") or member.get("gameName") or "").strip()
    tag_line = str(member.get("riotIdTagLine") or member.get("tagLine") or "").strip().lstrip("#").strip()
    if game_name and tag_line:
        return f"{game_name}#{tag_line}"
    for key in ("riotId", "summonerName", "displayName"):
        raw = str(member.get(key) or "").strip().replace("＃", "#")
        if "#" in raw:
            left, right = raw.split("#", 1)
            left = left.strip()
            right = right.strip().lstrip("#").strip()
            if left and right:
                return f"{left}#{right}"
    return ""


def _build_selection_lookup(game_data: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    by_puuid: dict[str, str] = {}
    by_sid: dict[str, str] = {}
    for sel in game_data.get("playerChampionSelections") or []:
        if not isinstance(sel, dict):
            continue
        cid = _safe_int(sel.get("championId"), 0)
        if cid <= 0:
            continue
        cid_str = str(cid)
        puuid = str(sel.get("puuid") or "").strip()
        if puuid:
            by_puuid[puuid] = cid_str
        sid = sel.get("summonerId")
        if sid is not None and str(sid).strip():
            by_sid[str(sid).strip()] = cid_str
    return by_puuid, by_sid


def _hash_puuid_safe(puuid: str) -> str:
    clean = str(puuid or "").strip()
    if not clean:
        return ""
    try:
        return hash_puuid(clean)
    except ValueError:
        return ""


def _assign_team_premades(
    cards: list[PlayerScoutCard],
    game_ids_by_idx: list[set[int]],
    *,
    exclude_game_id: int = 0,
    relation_lookup: dict[str, dict[str, dict[str, int]]] | None = None,
) -> tuple[list[PlayerScoutCard], list[list[PlayerScoutCard]]]:
    n = len(cards)
    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    filtered_ids: list[set[int]] = [
        (gids - {exclude_game_id}) if exclude_game_id > 0 else gids
        for gids in game_ids_by_idx
    ]
    hashes: list[str] = [_hash_puuid_safe(c.puuid) for c in cards]
    graph_linked_notes: dict[int, list[str]] = defaultdict(list)

    for i in range(n):
        for j in range(i + 1, n):
            linked_live = len(filtered_ids[i]) >= 2 and len(filtered_ids[j]) >= 2 and len(filtered_ids[i] & filtered_ids[j]) >= 2
            linked_graph = False
            st_games = 0
            if isinstance(relation_lookup, dict) and hashes[i] and hashes[j]:
                edge = (relation_lookup.get(hashes[i]) or {}).get(hashes[j])
                if isinstance(edge, dict):
                    st_games = int(edge.get("st") or 0)
                    if st_games >= 2:
                        linked_graph = True
            if linked_live or linked_graph:
                _union(i, j)
                if linked_graph and st_games >= 2:
                    graph_linked_notes[i].append(f"与{cards[j].champion_name}历史同队{st_games}局")
                    graph_linked_notes[j].append(f"与{cards[i].champion_name}历史同队{st_games}局")

    comps: dict[int, list[int]] = defaultdict(list)
    for idx in range(n):
        comps[_find(idx)].append(idx)

    multi_comps = sorted((idxs for idxs in comps.values() if len(idxs) >= 2), key=lambda idxs: idxs[0])
    label_by_idx: dict[int, str] = {}
    for grp_i, idxs in enumerate(multi_comps):
        label = _PREMADE_LABELS[grp_i] if grp_i < len(_PREMADE_LABELS) else f"车队{grp_i + 1}"
        for idx in idxs:
            label_by_idx[idx] = label

    updated_cards: list[PlayerScoutCard] = []
    for idx, card in enumerate(cards):
        note_parts = graph_linked_notes.get(idx) or []
        note = " · ".join(note_parts[:2]) if note_parts else card.relation_note
        updated_cards.append(
            replace(card, premade_group=label_by_idx.get(idx, ""), relation_note=note)
        )
    groups = [[updated_cards[idx] for idx in idxs] for idxs in multi_comps]
    return updated_cards, groups


def _enrich_cards_with_relations(
    cards: list[PlayerScoutCard],
    *,
    my_puuid: str,
    relation_lookup: dict[str, dict[str, dict[str, int]]] | None,
) -> list[PlayerScoutCard]:
    """Attach zero-HTTP-cost relationship-network tags and tooltips (buddies, familiar faces, hidden premades)."""
    if not isinstance(relation_lookup, dict) or not relation_lookup:
        return cards
    my_ph = _hash_puuid_safe(my_puuid)
    out: list[PlayerScoutCard] = []
    for card in cards:
        ph = _hash_puuid_safe(card.puuid)
        peers = relation_lookup.get(ph) if ph else None
        if not isinstance(peers, dict) or not peers:
            out.append(card)
            continue
        buddies = sum(1 for info in peers.values() if isinstance(info, dict) and int(info.get("st") or 0) >= 2)
        notes: list[str] = [card.relation_note] if card.relation_note else []
        tags = list(card.eval_tags)

        if my_ph and ph != my_ph:
            me_edge = peers.get(my_ph)
            if isinstance(me_edge, dict):
                co_me = int(me_edge.get("co") or 0)
                st_me = int(me_edge.get("st") or 0)
                sw_me = int(me_edge.get("sw") or 0)
                if co_me >= 2:
                    if st_me >= 2:
                        wr_pct = int(round((sw_me / max(1, st_me)) * 100))
                        notes.append(f"曾与你同局{co_me}场（同队{st_me}场胜率{wr_pct}%）")
                    else:
                        notes.append(f"曾与你同局{co_me}场")
                    fam_tag = f"熟人{co_me}局"
                    if fam_tag not in tags:
                        tags.append(fam_tag)

        if buddies > 0:
            notes.append(f"关系网收录 {buddies} 位开黑搭子")
        if card.hidden_history and card.premade_group and not any(t.startswith("关系网") for t in tags):
            tags.append("关系网车队")

        out.append(
            replace(
                card,
                relation_buddies=buddies,
                relation_note=" | ".join(notes),
                eval_tags=tuple(tags[:2]),
            )
        )
    return out


def _lookup_elo_entry(
    elo_lookup: dict[str, dict[str, Any]] | None,
    puuid: str,
) -> tuple[bool, int, int, float, str]:
    """Resolve optional pre-fetched Elo entry by raw puuid or sha256 puuid_hash.

    Returns ``(rated, rating, games, wr, source)``.
    """
    if not isinstance(elo_lookup, dict) or not elo_lookup or not puuid:
        return False, 0, 0, 0.0, ""
    clean = puuid.strip()
    if not clean:
        return False, 0, 0, 0.0, ""
    candidates: list[str] = [clean, clean.lower()]
    try:
        candidates.append(hash_puuid(clean))
    except ValueError:
        pass
    raw_sha = hashlib.sha256(clean.encode("utf-8")).hexdigest()
    candidates.append(raw_sha)
    candidates.append(raw_sha[:32])
    for key in candidates:
        entry = elo_lookup.get(key)
        if not isinstance(entry, dict):
            continue
        rated_flag = entry.get("rated") if "rated" in entry else entry.get("is_rated")
        rating_raw = entry.get("rating") if "rating" in entry else entry.get("display_rating")
        rating_val = _safe_int(rating_raw, 0)
        if bool(rated_flag) and rating_val > 0:
            games_val = max(0, _safe_int(entry.get("games"), 0))
            try:
                wr_val = max(0.0, min(1.0, float(entry.get("wr") or 0.0)))
            except (TypeError, ValueError):
                wr_val = 0.0
            src_val = str(entry.get("source") or "").strip()
            return True, rating_val, games_val, wr_val, src_val
    return False, 0, 0, 0.0, ""


def _resolve_my_puuid(lcu: LcuClient, my_puuid: str = "") -> str:
    resolved = str(my_puuid or "").strip()
    if resolved:
        return resolved
    get_curr = getattr(lcu, "get_current_summoner", None)
    if callable(get_curr):
        try:
            curr = get_curr()
            if isinstance(curr, dict):
                return str(curr.get("puuid") or "").strip()
        except Exception:
            return ""
    return ""


def _scout_teams_readonly(
    lcu: LcuClient,
    store: DataStore | None,
    team_one_raw: list[dict[str, Any]],
    team_two_raw: list[dict[str, Any]],
    *,
    resolved_my_puuid: str = "",
    sel_by_puuid: dict[str, str] | None = None,
    sel_by_sid: dict[str, str] | None = None,
    pace_s: float = 0.08,
    elo_lookup: dict[str, dict[str, Any]] | None = None,
    relation_lookup: dict[str, dict[str, dict[str, int]]] | None = None,
    exclude_premade_game_id: int = 0,
) -> LobbyScoutSnapshot | None:
    if not team_one_raw and not team_two_raw:
        return None

    sel_puuid = sel_by_puuid or {}
    sel_sid = sel_by_sid or {}
    degraded_count = 0
    total_players = len(team_one_raw) + len(team_two_raw)
    scouted_idx = 0

    def _scout_member(member: dict[str, Any], side: str) -> tuple[PlayerScoutCard, set[int]]:
        nonlocal degraded_count, scouted_idx
        puuid = str(member.get("puuid") or "").strip()
        summoner_name = _extract_summoner_name(member)
        riot_id = _extract_riot_id(member)

        cid_int = _safe_int(member.get("championId"), 0)
        champ_id = str(cid_int) if cid_int > 0 else ""
        if not champ_id and puuid:
            champ_id = sel_puuid.get(puuid, "")
        if not champ_id and member.get("summonerId") is not None:
            champ_id = sel_sid.get(str(member.get("summonerId")).strip(), "")
        champ_name = _resolve_champion_name(champ_id, member, store)

        ranked_stats: dict[str, Any] | None = None
        history: list[dict[str, Any]] = []
        if puuid:
            try:
                ranked_stats = lcu.get_ranked_stats(puuid)
            except Exception as exc:
                logger.debug("LobbyScout ranked stats failed for slot: %s", exc)
            try:
                raw_hist = lcu.get_match_history(puuid, count=15)
                if isinstance(raw_hist, list):
                    history = [g for g in raw_hist if isinstance(g, dict)]
            except Exception as exc:
                logger.debug("LobbyScout match history failed for slot: %s", exc)

        scouted_idx += 1
        if pace_s > 0 and scouted_idx < total_players:
            time.sleep(pace_s)

        base_rating, rank_label = _compute_tier_base_and_label(ranked_stats)
        hidden_history = len(history) == 0
        if hidden_history:
            degraded_count += 1

        try:
            aram_wr, aram_games, kda, streak_tag, game_ids = _analyze_match_history(history, puuid)
        except Exception as exc:
            logger.debug("LobbyScout history analysis failed for slot: %s", exc)
            aram_wr, aram_games, kda, streak_tag, game_ids = 0.0, 0, 0.0, "", set()
            if not hidden_history:
                hidden_history = True
                degraded_count += 1

        elo_rated, elo_rating, elo_games, elo_wr, elo_source = _lookup_elo_entry(elo_lookup, puuid)
        use_puzzle_fallback = (
            elo_rated and elo_source == "local_puzzle" and (hidden_history or aram_games < 3)
        )
        if elo_rated and (elo_source != "local_puzzle" or use_puzzle_fallback):
            hex_rating = int(elo_rating)
            is_unrated = False
        elif aram_games <= 0:
            hex_rating = DEFAULT_UNRANKED_RATING
            is_unrated = True
            if hidden_history or rank_label == "未定级":
                rank_label = UNRATED_LABEL
        else:
            eff_base = base_rating if base_rating > 0 else 2000
            hex_rating = _estimate_hex_rating(eff_base, aram_wr, aram_games, kda)
            is_unrated = False

        perf_score, eval_tier, eval_tags, avg_dpm, dmg_gold_ratio = _compute_player_evaluation(
            history,
            puuid,
            current_champ_id=champ_id,
            hex_rating=hex_rating,
            aram_wr=aram_wr,
            aram_games=aram_games,
            streak_tag=streak_tag,
        )
        if use_puzzle_fallback:
            puzzle_tag = f"拼图{elo_games}场" if elo_games > 0 else "拼图命中"
            eval_tags = tuple([puzzle_tag, *list(eval_tags)][:2])
            if aram_games <= 0 and elo_games > 0:
                aram_games = elo_games
                aram_wr = elo_wr
            if not eval_tier:
                if hex_rating >= 2900:
                    eval_tier = "小代"
                elif hex_rating >= 2350:
                    eval_tier = "上等马"
                elif hex_rating >= 1900:
                    eval_tier = "中等马"
                else:
                    eval_tier = "下等马"

        card = PlayerScoutCard(
            puuid=puuid,
            summoner_name=summoner_name,
            champion_id=champ_id,
            champion_name=champ_name,
            team=side,
            hex_rating=hex_rating,
            rank_label=rank_label,
            aram_wr=aram_wr,
            aram_games=aram_games,
            kda=kda,
            streak_tag=streak_tag,
            premade_group="",
            hidden_history=hidden_history,
            is_mvp_carry=False,
            is_unrated=is_unrated,
            rank_prior=int(base_rating or 0),
            perf_score=perf_score,
            eval_tier=eval_tier,
            eval_tags=eval_tags,
            avg_dpm=avg_dpm,
            dmg_gold_ratio=dmg_gold_ratio,
            riot_id=riot_id,
        )
        return card, game_ids

    team_one_cards: list[PlayerScoutCard] = []
    team_one_gids: list[set[int]] = []
    for member in team_one_raw:
        c, gids = _scout_member(member, "ORDER")
        team_one_cards.append(c)
        team_one_gids.append(gids)

    team_two_cards: list[PlayerScoutCard] = []
    team_two_gids: list[set[int]] = []
    for member in team_two_raw:
        c, gids = _scout_member(member, "CHAOS")
        team_two_cards.append(c)
        team_two_gids.append(gids)

    team_one_cards, team_one_premades = _assign_team_premades(
        team_one_cards,
        team_one_gids,
        exclude_game_id=exclude_premade_game_id,
        relation_lookup=relation_lookup,
    )
    team_two_cards, team_two_premades = _assign_team_premades(
        team_two_cards,
        team_two_gids,
        exclude_game_id=exclude_premade_game_id,
        relation_lookup=relation_lookup,
    )
    team_one_cards = _enrich_cards_with_relations(
        team_one_cards, my_puuid=resolved_my_puuid, relation_lookup=relation_lookup
    )
    team_two_cards = _enrich_cards_with_relations(
        team_two_cards, my_puuid=resolved_my_puuid, relation_lookup=relation_lookup
    )

    local_on_team_two = bool(
        resolved_my_puuid and any(c.puuid == resolved_my_puuid for c in team_two_cards)
    )
    if local_on_team_two:
        my_cards_raw, enemy_cards_raw = team_two_cards, team_one_cards
        my_premades, enemy_premades = team_two_premades, team_one_premades
    else:
        my_cards_raw, enemy_cards_raw = team_one_cards, team_two_cards
        my_premades, enemy_premades = team_one_premades, team_two_premades

    # Sort each team descending by strength for clean UI display
    my_sorted = sorted(my_cards_raw, key=_card_rank_key, reverse=True)
    enemy_sorted = sorted(enemy_cards_raw, key=_card_rank_key, reverse=True)

    # Identify global MVP across all players and mark is_mvp_carry=True on that exact slot
    combined: list[tuple[str, int, PlayerScoutCard]] = [
        ("my", idx, c) for idx, c in enumerate(my_sorted)
    ] + [("enemy", idx, c) for idx, c in enumerate(enemy_sorted)]
    combined_ranked = sorted(combined, key=lambda item: _card_rank_key(item[2]), reverse=True)

    rated_all = [item for item in combined_ranked if _is_rated_card(item[2])]
    mvp_card: PlayerScoutCard | None = None
    mvp_lead_gap = 0
    if rated_all:
        mvp_side, mvp_idx, mvp_raw = rated_all[0]
        marked_mvp = replace(mvp_raw, is_mvp_carry=True)
        if mvp_side == "my":
            my_sorted[mvp_idx] = marked_mvp
        else:
            enemy_sorted[mvp_idx] = marked_mvp
        mvp_card = marked_mvp
        if len(rated_all) >= 2:
            mvp_lead_gap = max(0, marked_mvp.hex_rating - rated_all[1][2].hex_rating)

    top_enemy_card = next((c for c in enemy_sorted if _is_rated_card(c)), None)

    premade_notes_list: list[str] = []
    for grp in enemy_premades:
        names = "+".join(m.champion_name for m in grp if m.champion_name)
        premade_notes_list.append(f"敌方{len(grp)}人车队({names})" if names else f"敌方{len(grp)}人车队")
    for grp in my_premades:
        names = "+".join(m.champion_name for m in grp if m.champion_name)
        premade_notes_list.append(f"我方{len(grp)}人车队({names})" if names else f"我方{len(grp)}人车队")

    return LobbyScoutSnapshot(
        my_team=tuple(my_sorted),
        enemy_team=tuple(enemy_sorted),
        mvp_card=mvp_card,
        mvp_lead_gap=mvp_lead_gap,
        top_enemy_card=top_enemy_card,
        premade_notes=tuple(premade_notes_list),
        degraded_count=degraded_count,
    )


def scout_lobby_readonly(
    lcu: LcuClient,
    store: DataStore | None,
    my_puuid: str = "",
    pace_s: float = 0.08,
    elo_lookup: dict[str, dict[str, Any]] | None = None,
    relation_lookup: dict[str, dict[str, dict[str, int]]] | None = None,
) -> LobbyScoutSnapshot | None:
    """Scout all 10 lobby players using strictly read-only LCU GET calls with graceful degradation."""
    try:
        session = lcu.get_gameflow_session()
    except Exception as exc:
        logger.debug("LobbyScout get_gameflow_session failed: %s", exc)
        return None
    if not isinstance(session, dict):
        return None

    game_data = session.get("gameData")
    if not isinstance(game_data, dict):
        return None

    team_one_raw = [m for m in (game_data.get("teamOne") or []) if isinstance(m, dict)]
    team_two_raw = [m for m in (game_data.get("teamTwo") or []) if isinstance(m, dict)]
    if not team_one_raw and not team_two_raw:
        return None

    resolved_my_puuid = _resolve_my_puuid(lcu, my_puuid)
    sel_by_puuid, sel_by_sid = _build_selection_lookup(game_data)
    return _scout_teams_readonly(
        lcu,
        store,
        team_one_raw,
        team_two_raw,
        resolved_my_puuid=resolved_my_puuid,
        sel_by_puuid=sel_by_puuid,
        sel_by_sid=sel_by_sid,
        pace_s=pace_s,
        elo_lookup=elo_lookup,
        relation_lookup=relation_lookup,
    )


def scout_last_match_readonly(
    lcu: LcuClient,
    store: DataStore | None,
    my_puuid: str = "",
    pace_s: float = 0.05,
    elo_lookup: dict[str, dict[str, Any]] | None = None,
    relation_lookup: dict[str, dict[str, dict[str, int]]] | None = None,
    on_game_detail: Callable[[dict[str, Any]], None] | None = None,
) -> LobbyScoutSnapshot | None:
    """Fallback read-only scout for the most recent completed match (10 players) when not in-game."""
    resolved_my_puuid = _resolve_my_puuid(lcu, my_puuid)
    if not resolved_my_puuid:
        return None

    get_hist = getattr(lcu, "get_match_history", None)
    get_detail = getattr(lcu, "get_match_history_game_detail", None)
    if not callable(get_hist) or not callable(get_detail):
        return None

    try:
        games = get_hist(resolved_my_puuid, count=6)
    except Exception as exc:
        logger.debug("LobbyScout last-match history failed: %s", exc)
        return None
    if not isinstance(games, list) or not games:
        return None

    ordered = _order_games_newest_first([g for g in games if isinstance(g, dict)])
    chosen_game: dict[str, Any] | None = None
    for g in ordered:
        qid = _safe_int(g.get("queueId"), 0)
        mode_s = str(g.get("gameMode") or "").strip().upper()
        if qid in ARAM_SCOUT_QUEUE_IDS or mode_s in ARAM_SCOUT_GAME_MODES:
            chosen_game = g
            break
    if chosen_game is None and ordered:
        chosen_game = ordered[0]
    if chosen_game is None:
        return None

    game_id = _safe_int(chosen_game.get("gameId"), 0)
    if game_id <= 0:
        return None

    try:
        detail = get_detail(game_id)
    except Exception as exc:
        logger.debug("LobbyScout last-match detail failed: %s", exc)
        return None
    if not isinstance(detail, dict):
        return None
    if callable(on_game_detail):
        try:
            on_game_detail(detail)
        except Exception:
            pass

    ident_by_pid: dict[int, dict[str, Any]] = {}
    for ident in detail.get("participantIdentities") or []:
        if not isinstance(ident, dict):
            continue
        pid = _safe_int(ident.get("participantId"), 0)
        player = ident.get("player")
        if pid > 0 and isinstance(player, dict):
            ident_by_pid[pid] = player

    team_one_raw: list[dict[str, Any]] = []
    team_two_raw: list[dict[str, Any]] = []
    for part in detail.get("participants") or []:
        if not isinstance(part, dict):
            continue
        pid = _safe_int(part.get("participantId"), 0)
        player = ident_by_pid.get(pid, {})
        member = {
            "puuid": str(player.get("puuid") or part.get("puuid") or "").strip(),
            "summonerName": str(
                player.get("gameName")
                or player.get("summonerName")
                or part.get("summonerName")
                or ""
            ).strip(),
            "gameName": str(player.get("gameName") or player.get("riotIdGameName") or "").strip(),
            "tagLine": str(player.get("tagLine") or player.get("riotIdTagLine") or "").strip(),
            "summonerId": player.get("summonerId"),
            "championId": _safe_int(part.get("championId"), 0),
        }
        tid = _safe_int(part.get("teamId"), 0)
        if tid == 200:
            team_two_raw.append(member)
        else:
            team_one_raw.append(member)

    if not team_one_raw and not team_two_raw:
        return None

    return _scout_teams_readonly(
        lcu,
        store,
        team_one_raw,
        team_two_raw,
        resolved_my_puuid=resolved_my_puuid,
        pace_s=pace_s,
        elo_lookup=elo_lookup,
        relation_lookup=relation_lookup,
        exclude_premade_game_id=game_id,
    )


def scout_champ_select_allies_readonly(
    lcu: LcuClient,
    store: DataStore | None,
    my_puuid: str = "",
    pace_s: float = 0.04,
    elo_lookup: dict[str, dict[str, Any]] | None = None,
    relation_lookup: dict[str, dict[str, dict[str, int]]] | None = None,
) -> LobbyScoutSnapshot | None:
    """Read-only scout of local team (5 allies) during ChampSelect (enemies are hidden by Riot)."""
    get_cs = getattr(lcu, "get_champ_select_session", None)
    if not callable(get_cs):
        return None
    try:
        cs = get_cs()
    except Exception as exc:
        logger.debug("LobbyScout get_champ_select_session failed: %s", exc)
        return None
    if not isinstance(cs, dict):
        return None

    my_team_raw = [m for m in (cs.get("myTeam") or []) if isinstance(m, dict)]
    if not my_team_raw:
        return None

    get_by_id = getattr(lcu, "get_summoner_by_id", None)
    members: list[dict[str, Any]] = []
    for entry in my_team_raw:
        puuid = str(entry.get("puuid") or "").strip()
        sname = _extract_summoner_name(entry)
        riot_id = _extract_riot_id(entry)
        sid = entry.get("summonerId")
        if (not puuid or not riot_id) and sid is not None and callable(get_by_id):
            try:
                summ = get_by_id(sid)
                if isinstance(summ, dict):
                    if not puuid:
                        puuid = str(summ.get("puuid") or "").strip()
                    if not sname:
                        sname = _extract_summoner_name(summ)
                    if not riot_id:
                        riot_id = _extract_riot_id(summ)
            except Exception:
                pass
        cid = _safe_int(entry.get("championId"), 0)
        if cid <= 0:
            cid = _safe_int(entry.get("championPickIntent"), 0)
        members.append(
            {
                "puuid": puuid,
                "summonerName": sname,
                "riotId": riot_id,
                "summonerId": sid,
                "championId": cid,
            }
        )

    if not any(m.get("puuid") for m in members):
        return None

    resolved_my_puuid = _resolve_my_puuid(lcu, my_puuid)
    return _scout_teams_readonly(
        lcu,
        store,
        members,
        [],
        resolved_my_puuid=resolved_my_puuid,
        pace_s=pace_s,
        elo_lookup=elo_lookup,
        relation_lookup=relation_lookup,
    )


def scout_active_or_last_match_readonly(
    lcu: LcuClient,
    store: DataStore | None,
    my_puuid: str = "",
    pace_s: float = 0.05,
    elo_lookup: dict[str, dict[str, Any]] | None = None,
    relation_lookup: dict[str, dict[str, dict[str, int]]] | None = None,
    on_game_detail: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[LobbyScoutSnapshot | None, str]:
    """Scout active game if in-game/loading, allies if in ChampSelect, else last completed match.

    Returns ``(snapshot, source)`` where ``source`` is ``"live"``, ``"loading"``,
    ``"champ_select"``, ``"last_match"``, or ``"empty"``.
    """
    live = scout_lobby_readonly(
        lcu, store, my_puuid=my_puuid, pace_s=pace_s, elo_lookup=elo_lookup, relation_lookup=relation_lookup
    )
    if live is not None and len(live.enemy_team) > 0:
        return live, "live"
    if live is not None and len(live.my_team) > 0:
        return live, "champ_select"
    cs_allies = scout_champ_select_allies_readonly(
        lcu, store, my_puuid=my_puuid, pace_s=pace_s, elo_lookup=elo_lookup, relation_lookup=relation_lookup
    )
    if cs_allies is not None and len(cs_allies.my_team) > 0:
        return cs_allies, "champ_select"
    last = scout_last_match_readonly(
        lcu,
        store,
        my_puuid=my_puuid,
        pace_s=pace_s,
        elo_lookup=elo_lookup,
        relation_lookup=relation_lookup,
        on_game_detail=on_game_detail,
    )
    if last is not None:
        return last, "last_match"
    return None, "empty"
