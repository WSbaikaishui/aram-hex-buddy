"""14-stat Stat Anvil (属性铁砧) recommendation engine adapted for ARAM: Mayhem.

Combines hero build style, enemy team composition threat profile, picked augment mechanics
(spell crit, health scaling, stat conversions, on-hit, heal/shield), and real-time live stats
(e.g., crit >= 90% overflow guard) to rank all 14 stat shard options.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping, Sequence

from hex_helper.data.augment_combos import get_augment_combo_db
from hex_helper.data.store import DataStore
from hex_helper.scoring.build_synergy import (
    DOUBLE_CRIT_HERO_IDS,
    EXEMPT_HYBRID_CRIT_AUGMENT_IDS,
    SENNA_HERO_ID,
    UPGRADE_IE_AUGMENT_ID,
)
from hex_helper.scoring.headliner_mode import get_headliner_mode
from hex_helper.scoring.matchup_optimizer import (
    MatchupThreatProfile,
    analyze_inventory_slots,
    infer_unified_hero_profile,
)

ANVIL_STATS: tuple[str, ...] = (
    "法术强度",
    "攻击力",
    "攻击速度",
    "暴击几率",
    "技能急速",
    "护甲穿透",
    "法术穿透",
    "最大生命值",
    "护甲",
    "魔法抗性",
    "全能吸血",
    "治疗和护盾强度",
    "移动速度",
    "韧性",
)

# Mechanism preference baselines per effective build style (ported & adapted from HexBuddy).
_STYLE_BASELINES: dict[str, tuple[float, ...]] = {
    "AP":        (100,   0,   8,   2,  88,   0,  72,  35,  12,  12,  44,   8,  56,  40),
    "AD_CRIT":   (  0, 100,  78,  95,  40,  72,   0,  35,  12,  12,  55,   0,  60,  40),
    "AD_ONHIT":  ( 20,  88, 105,  30,  35,  70,  30,  40,  15,  15,  65,   0,  60,  40),
    "AD_CASTER": (  0,  95,  35,  15, 105,  80,   0,  40,  15,  15,  45,   0,  65,  40),
    "TANK":      ( 15,  15,  15,   0,  75,   0,   0, 100,  90,  90,  30,  35,  55,  65),
    "SUPPORT":   ( 65,   0,  15,   0,  90,   0,  25,  55,  30,  30,  20, 105,  65,  50),
}

STAT_ANVIL_AUGMENT_IDS: frozenset[str] = frozenset({"1402", "1403", "1404"})
_ANVIL_NAME_RE = re.compile(r"^属性(?:叠属性)*[！!]$")
_ONHIT_ITEM_IDS: frozenset[str] = frozenset({"3153", "3124", "3302", "6672", "3091", "3115"})
_CRIT_ITEM_IDS: frozenset[str] = frozenset({"3031", "3094", "3085", "3046", "3036", "3033", "6676", "3032", "6675"})
_CASTER_AD_ITEM_IDS: frozenset[str] = frozenset({"3071", "3161", "3078", "6692", "6696", "6697", "3004", "3042"})


@dataclass(frozen=True)
class RankedAnvilStat:
    stat: str
    score: float
    tier: str  # "top" | "good" | "avoid"
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class StatAnvilAdvice:
    style: str
    primary: str
    secondary: str
    avoid: str
    reason: str
    ranked: tuple[RankedAnvilStat, ...]
    should_highlight: bool
    highlight_reason: str

    def compact_banner(self) -> str:
        """Return a 1-line compact overlay string suitable for the right-edge drawer."""
        base = f"⚒ 铁砧首选：{self.primary}"
        if self.secondary:
            base += f" · 次选：{self.secondary}"
        if self.avoid:
            avoid_short = self.avoid.split("；")[0]
            base += f" · 避：{avoid_short}"
        return base


def _normalize_crit_chance(raw_crit: float | int | None) -> float | None:
    if raw_crit is None:
        return None
    try:
        val = float(raw_crit)
    except (TypeError, ValueError):
        return None
    if val < 0:
        return None
    # Riot Live Client Data API reports critChance as either 0..1 or 0..100 depending on patch/mock.
    return val / 100.0 if val > 1.5 else val


def _resolve_anvil_style(
    store: DataStore | None,
    hero_id: str | None,
    selected_augments: Sequence[str],
    my_items: Sequence[str],
    active_profile: str = "",
) -> str:
    prof = (active_profile or "").strip().upper()
    if not prof and store is not None and hero_id:
        try:
            prof = infer_unified_hero_profile(
                hero_id,
                store,
                my_items=list(my_items),
                selected_augments=list(selected_augments),
            ).upper()
        except Exception:
            prof = "AP"
    if prof in ("AP", "TANK", "SUPPORT"):
        return prof

    # Refine AD / HYBRID into AD_CRIT, AD_ONHIT, or AD_CASTER using items + augment axes.
    owned = {str(x).strip() for x in my_items if str(x).strip()}
    crit_cnt = sum(1 for x in owned if x in _CRIT_ITEM_IDS)
    onhit_cnt = sum(1 for x in owned if x in _ONHIT_ITEM_IDS)
    caster_cnt = sum(1 for x in owned if x in _CASTER_AD_ITEM_IDS)

    combo_db = get_augment_combo_db()
    axes: set[str] = set()
    for aid in selected_augments:
        axes.update(combo_db.get_axes(str(aid)))

    if "AUTO_ONHIT" in axes or onhit_cnt >= max(2, crit_cnt + 1):
        return "AD_ONHIT"
    if "CRIT_ATTACK" in axes or crit_cnt >= max(1, caster_cnt):
        return "AD_CRIT"
    if prof == "HYBRID":
        return "AD_ONHIT" if onhit_cnt > 0 else "AP"
    if caster_cnt > 0 or "HASTE_LOOP" in axes:
        return "AD_CASTER"
    return "AD_CRIT"


def advise_stat_anvil(
    store: DataStore | None,
    hero_id: str | None,
    selected_augments: Sequence[str],
    my_items: Sequence[str],
    *,
    threat: MatchupThreatProfile | None = None,
    my_gold: float = 0.0,
    my_level: int = 0,
    my_stats: Mapping[str, Any] | None = None,
    active_profile: str = "",
    is_full_build: bool = False,
    headliner_mode: str = "normal",
) -> StatAnvilAdvice:
    """Compute ranked 14-stat Stat Anvil preferences and fountain visibility hint."""
    style = _resolve_anvil_style(store, hero_id, selected_augments, my_items, active_profile=active_profile)
    base_scores = _STYLE_BASELINES.get(style, _STYLE_BASELINES["AP"])
    rows: list[dict[str, Any]] = [
        {"stat": stat, "score": float(base_scores[idx]), "reasons": [f"{style}路线基线"], "avoid": False}
        for idx, stat in enumerate(ANVIL_STATS)
    ]
    by_stat = {r["stat"]: r for r in rows}

    def boost(stat: str, points: float, reason: str) -> None:
        row = by_stat[stat]
        row["score"] += float(points)
        if reason not in row["reasons"]:
            row["reasons"].append(reason)

    # 1. Enemy team composition adjustments
    if threat is not None:
        if threat.enemy_ap_ratio >= 0.65:
            boost("魔法抗性", 75, "敌方法伤占比较高")
        if threat.enemy_ad_ratio >= 0.68:
            boost("护甲", 75, "敌方物理伤害占比较高")
        if threat.enemy_armor_score >= 2.8 and style.startswith("AD_"):
            boost("护甲穿透", 65, "敌方多人堆护甲")
        if (threat.enemy_mr_score >= 2.5 or threat.enemy_mr_builder_count >= 2) and style in ("AP", "AD_ONHIT"):
            boost("法术穿透", 65, "敌方多人堆魔抗")
        if threat.enemy_cc_score >= 2.8:
            boost("韧性", 95, "敌方硬控密集")

    # 1.5 Headliner mode stat adjustments
    mode_spec = get_headliner_mode(headliner_mode)
    if mode_spec.mode_id == "arcade":
        boost("全能吸血", 20, "比特狂飙团战持续拉扯")

    # 2. Picked augment mechanism synergies
    combo_db = get_augment_combo_db()
    picked_ids: set[str] = set()
    picked_axes: set[str] = set()
    picked_names: list[str] = []
    has_anvil_augment = False
    for raw_aid in selected_augments:
        aid = str(raw_aid or "").strip()
        if not aid:
            continue
        picked_ids.add(aid)
        picked_axes.update(combo_db.get_axes(aid))
        name = ""
        if store is not None:
            aug = store.get_augment(aid)
            if aug is not None:
                name = aug.name
        if name:
            picked_names.append(name)
        if aid in STAT_ANVIL_AUGMENT_IDS or (name and _ANVIL_NAME_RE.match(name)):
            has_anvil_augment = True

    joined_names = " ".join(picked_names)
    has_upgrade_ie = (
        UPGRADE_IE_AUGMENT_ID in picked_ids
        or "升级：无尽之刃" in joined_names
        or "升级无尽" in joined_names
    )
    if (
        "CRIT_SPELL" in picked_axes
        or bool(picked_ids & EXEMPT_HYBRID_CRIT_AUGMENT_IDS)
        or any(k in joined_names for k in ("珠光护手", "珠光手镯", "易损", "会心防御", "会心治疗", "灵魂虹吸", "暴击律动"))
    ):
        boost("暴击几率", 120, "已拿技能/特效暴击机制")
    if has_upgrade_ie:
        boost("暴击几率", 35, "升级无尽高额放大暴击收益")
    if "TANK_HP" in picked_axes or any(k in joined_names for k in ("歌利亚巨人", "钢化你心", "坦克引擎")):
        boost("最大生命值", 65, "已拿生命成长机制")
    if "AUTO_ONHIT" in picked_axes:
        boost("攻击速度", 75, "已拿攻速特效机制")
    if "SHIELD_HEAL" in picked_axes:
        boost("治疗和护盾强度", 65, "已拿治疗/护盾机制")
    if "物理转魔法" in joined_names:
        boost("法术强度", 60, "物理转魔法优先法强")
        boost("攻击力", 30, "额外攻击力可转为法强")
    elif "魔法转物理" in joined_names:
        boost("攻击力", 60, "魔法转物理优先攻击力")
        boost("法术强度", 30, "法强可转为额外攻击力")
    elif "物法皆修" in joined_names:
        boost("法术强度", 40, "物法皆修双属性收益")
        boost("攻击力", 40, "物法皆修双属性收益")
        boost("攻击速度", 25, "攻击触发物法皆修成长")

    # 3. Overflow & squishy-ranged avoid rules
    hid = str(hero_id or "").strip()
    is_double_crit_hero = hid in DOUBLE_CRIT_HERO_IDS
    is_senna = hid == SENNA_HERO_ID
    stats_map = my_stats or {}
    crit = _normalize_crit_chance(stats_map.get("critChance"))
    attack_range = float(stats_map.get("attackRange") or 0.0)
    is_ranged_carry = style in ("AP", "AD_CRIT", "AD_ONHIT", "AD_CASTER") and (
        attack_range >= 300.0 or attack_range == 0.0
    )

    for row in rows:
        st = row["stat"]
        if st == "暴击几率" and crit is not None and crit >= 0.90:
            if has_upgrade_ie:
                row["score"] = max(45.0, row["score"] * 0.80)
                if "升级无尽满暴可溢转伤害" not in row["reasons"]:
                    row["reasons"].append("升级无尽满暴可溢转伤害")
            elif is_double_crit_hero:
                row["score"] = max(40.0, row["score"] * 0.65)
                if "满暴溢转额外攻击力" not in row["reasons"]:
                    row["reasons"].append("满暴溢转额外攻击力")
            elif is_senna:
                row["score"] = max(30.0, row["score"] * 0.50)
                if "满暴溢转生命偷取" not in row["reasons"]:
                    row["reasons"].append("满暴溢转生命偷取")
            else:
                row["avoid"] = True
                row["reasons"] = ["暴击近满防溢出"]
        elif is_ranged_carry and st in ("护甲", "魔法抗性"):
            row["avoid"] = True
            row["reasons"] = ["脆皮输出单抗收益有限"]
        elif row["score"] <= 0:
            row["avoid"] = True
            row["reasons"] = ["当前路线无对应收益"]

    rows.sort(key=lambda r: (1 if r["avoid"] else 0, -r["score"], ANVIL_STATS.index(r["stat"])))
    useful = [r for r in rows if not r["avoid"]]
    avoided = [r for r in rows if r["avoid"]]

    # 4. Fountain highlight trigger
    inv = analyze_inventory_slots(store, list(my_items)) if store is not None else None
    complete_cnt = len(inv.complete_items) if inv is not None else 0
    full_now = bool(is_full_build or (inv is not None and inv.is_full_build))

    highlight_reason = ""
    if has_anvil_augment:
        highlight_reason = "已拿属性铁砧海克斯"
    elif mode_spec.anvil_early_highlight:
        highlight_reason = f"{mode_spec.name}局：击杀/拆塔掉落属性与棱彩铁砧"
    elif full_now or complete_cnt >= 5:
        highlight_reason = "成装已齐，多余金币可买属性铁砧"
    elif int(my_level or 0) >= int(mode_spec.anvil_min_level) and float(my_gold or 0.0) >= 750.0:
        if mode_spec.anvil_min_level < 16:
            highlight_reason = f"{mode_spec.name}高经济局，余钱可买属性铁砧"
        else:
            highlight_reason = "高等级余钱可买属性铁砧"

    top_reasons: list[str] = []
    for r in useful[:2]:
        for reason in r["reasons"]:
            if reason not in top_reasons:
                top_reasons.append(reason)

    ranked = tuple(
        RankedAnvilStat(
            stat=r["stat"],
            score=round(float(r["score"]), 1),
            tier="avoid" if r["avoid"] else ("top" if i < 2 else "good"),
            reasons=tuple(r["reasons"]),
        )
        for i, r in enumerate(rows)
    )

    return StatAnvilAdvice(
        style=style,
        primary=" / ".join(r["stat"] for r in useful[:2]),
        secondary=" / ".join(r["stat"] for r in useful[2:4]),
        avoid="；".join(f"{r['stat']}({r['reasons'][0]})" for r in avoided[:2]),
        reason="；".join(top_reasons[:3]),
        ranked=ranked,
        should_highlight=bool(highlight_reason),
        highlight_reason=highlight_reason,
    )
