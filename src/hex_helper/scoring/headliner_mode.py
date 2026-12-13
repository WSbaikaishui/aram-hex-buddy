"""ARAM: Mayhem Season 4 (26.21–26.24) Headliner / in-game match mode catalog & scoring hooks.

Covers official seasonal Headliner band/event modes (K/DA, True Damage, HEARTSTEEL, Pentakill,
Command Line, Maestro, Arcade, Debonair, La Ilusión, Space Groove Disco, Bees, Cafe Cuties)
plus First-Prismatic and Normal matches.

Provides pure, UI-independent helpers for:
- Mode metadata & compact tactical guidance
- Threat-profile adjustments (e.g. anti-shield in La Ilusión, anti-heal in Cafe Cuties / Bees)
- Augment picker weighting & reroll/mode hints (e.g. Command Line first-reroll upgrade reminder)
- Stat Anvil highlight threshold overrides (e.g. early highlight in True Damage / Debonair / Disco)
- High-SNR CoachRequestPayload context export for AI coach prompts
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Sequence

if TYPE_CHECKING:
    from hex_helper.scoring.matchup_optimizer import MatchupThreatProfile


@dataclass(frozen=True)
class HeadlinerModeSpec:
    """Metadata and deterministic engine modifiers for one ARAM: Mayhem match mode."""

    mode_id: str
    name: str
    short_name: str
    rule: str
    tactical_tip: str
    coach_focus: str
    picker_hint: str = ""
    accent_color: str = "#0AC8B9"
    # Engine hooks
    anvil_early_highlight: bool = False
    anvil_min_level: int = 16
    enemy_shield_boost: float = 0.0
    enemy_heal_boost: float = 0.0
    combo_shift_mult: float = 1.0
    threat_tag: str = ""


HEADLINER_MODES: tuple[HeadlinerModeSpec, ...] = (
    HeadlinerModeSpec(
        mode_id="normal",
        name="常规对局",
        short_name="常规",
        rule="标准海克斯大乱斗规则，按常规节奏选卡与出装。",
        tactical_tip="",
        coach_focus="",
        accent_color="#94A3B8",
    ),
    HeadlinerModeSpec(
        mode_id="first_prismatic",
        name="首次必棱彩",
        short_name="首棱彩",
        rule="首轮必出棱彩海克斯",
        tactical_tip="首棱彩定盘，前两件围绕彩卡出",
        coach_focus="首轮必棱彩局：围绕开局彩卡定盘变阵，优先高协同核心装",
        picker_hint="★ 首棱彩局：优先定流派彩卡",
        accent_color="#E879F9",
        threat_tag="首棱彩局",
    ),
    HeadlinerModeSpec(
        mode_id="true_damage",
        name="真实伤害",
        short_name="真伤铁砧",
        rule="击杀/拆塔掉铁砧",
        tactical_tip="多参团捡铁砧，注意暴击防溢出",
        coach_focus="真实伤害铁砧局：全员额外属性铁砧成长快，优先参团滚雪球、避免冗余暴击与单抗装",
        picker_hint="⚒ 真伤铁砧局：优先吃属性成长卡",
        accent_color="#F59E0B",
        anvil_early_highlight=True,
        anvil_min_level=3,
        threat_tag="真伤掉铁砧",
    ),
    HeadlinerModeSpec(
        mode_id="kda",
        name="K/DA",
        short_name="K/DA·5卡",
        rule="集4卡多1海克斯位",
        tactical_tip="捡4张卡多1槽，优先追联动套装",
        coach_focus="K/DA 5海克斯局：多1个海克斯槽位，套装与跨系质变联动上限显著拉高，优先追核心连招",
        picker_hint="★ K/DA 5槽：优先追联动套装",
        accent_color="#C084FC",
        combo_shift_mult=1.22,
        threat_tag="K/DA多1海克斯",
    ),
    HeadlinerModeSpec(
        mode_id="command_line",
        name="命令行",
        short_name="命令行",
        rule="首刷必升阶",
        tactical_tip="非T0卡必用首刷，白嫖升阶",
        coach_focus="命令行升阶局：每轮首次刷新必升阶，选卡除非已有T0核心卡否则积极提示利用首刷升阶",
        picker_hint="⚡ 命令行：非T0建议首刷升阶",
        accent_color="#38BDF8",
        threat_tag="命令行首刷升阶",
    ),
    HeadlinerModeSpec(
        mode_id="maestro",
        name="音乐大师",
        short_name="4选1",
        rule="每轮海克斯4选1",
        tactical_tip="4选1容错高，果断追核心连招",
        coach_focus="音乐大师4选1局：每轮多1个选项，更容易成型高联动套装，可更果断追求上限路线",
        picker_hint="★ 4选1局：果断追联动组合",
        accent_color="#2DD4BF",
        combo_shift_mult=1.18,
        threat_tag="音乐大师4选1",
    ),
    HeadlinerModeSpec(
        mode_id="heartsteel",
        name="心之钢",
        short_name="心之钢",
        rule="选卡带贴纸加成",
        tactical_tip="留意成员贴纸词条，同档优先贴纸",
        coach_focus="心之钢贴纸局：选卡附带成员贴纸额外增益，整体数值与滚雪球节奏更快",
        picker_hint="★ 心之钢：留意卡面贴纸加成",
        accent_color="#FB7185",
        threat_tag="心之钢贴纸局",
    ),
    HeadlinerModeSpec(
        mode_id="pentakill",
        name="五杀摇滚",
        short_name="杀五社",
        rule="开局/18级强化技能",
        tactical_tip="围绕强化主力技能堆急速/暴击",
        coach_focus="五杀摇滚技能强化局：开局强化主力小技能、18级再强化第二技能(含R)，优先堆技能急速与主力技能收益装",
        picker_hint="★ 杀五社：优先主力技能急速卡",
        accent_color="#F87171",
        threat_tag="杀五社强化技能",
    ),
    HeadlinerModeSpec(
        mode_id="arcade",
        name="比特狂飙",
        short_name="比特复活",
        rule="4代币阵亡原地复活",
        tactical_tip="团战长，优先吸血续航与收割",
        coach_focus="比特狂飙复活局：4代币原地复活拉长团战，优先续航/全能吸血/收割装，防敌方起身反打",
        picker_hint="★ 比特复活：续航/收割卡加分",
        accent_color="#A78BFA",
        threat_tag="比特4币复活",
    ),
    HeadlinerModeSpec(
        mode_id="debonair",
        name="执事乐队",
        short_name="执事爆金",
        rule="海克斯额外爆金币",
        tactical_tip="高经济直奔高价大件+铁砧",
        coach_focus="执事爆金局：海克斯额外产金，全员神装提速，优先高上限大件(大帽/无尽/高价核心)并提前规划铁砧",
        picker_hint="★ 执事爆金：后期大核卡收益高",
        accent_color="#FBBF24",
        anvil_min_level=12,
        threat_tag="执事高经济局",
    ),
    HeadlinerModeSpec(
        mode_id="la_ilusion",
        name="彼岸灵花",
        short_name="灵花护盾",
        rule="阵亡掉蜡烛给群盾",
        tactical_tip="护盾偏多，物理早补巨蛇之牙",
        coach_focus="彼岸灵花护盾局：阵亡蜡烛带来高频群体护盾，敌方盾量显著上升，物理位可提前补巨蛇之牙(6695)",
        picker_hint="★ 灵花护盾：破盾/持续输出优",
        accent_color="#F472B6",
        enemy_shield_boost=1.4,
        threat_tag="灵花护盾局",
    ),
    HeadlinerModeSpec(
        mode_id="disco",
        name="迪斯科",
        short_name="迪斯科",
        rule="舞池跳舞每人+1000G",
        tactical_tip="+1000G提速，更快出高价核心装",
        coach_focus="迪斯科+1000G局：前中期爆发式补经济，核心大件提前成型，可更快衔接高价爆发核心",
        picker_hint="★ 迪斯科+1000G：高上限核心优",
        accent_color="#22D3EE",
        anvil_min_level=13,
        threat_tag="迪斯科+1000G",
    ),
    HeadlinerModeSpec(
        mode_id="bees",
        name="小蜜蜂",
        short_name="小蜜蜂",
        rule="捡蜂蜜回20%血+200G",
        tactical_tip="捡蜂蜜躲蜜蜂，高回局早重伤",
        coach_focus="小蜜蜂局：捡蜂蜜提供回血与额外金币，线上续航偏高，敌方高回复时适当提前重伤",
        picker_hint="★ 小蜜蜂：兼顾拉扯与重伤",
        accent_color="#FACC15",
        enemy_heal_boost=0.8,
        threat_tag="小蜜蜂续航局",
    ),
    HeadlinerModeSpec(
        mode_id="cafe_cuties",
        name="咖啡甜心",
        short_name="咖啡血包",
        rule="血包+20%已损回血与移速",
        tactical_tip="续航极强，重伤优先级提高",
        coach_focus="咖啡甜心血包局：双方血包续航与移速拉扯极强，显著提高重伤装优先级并围绕血包打消耗",
        picker_hint="★ 咖啡血包：优先爆发或重伤",
        accent_color="#FB923C",
        enemy_heal_boost=1.3,
        threat_tag="咖啡强回血包",
    ),
)

_MODE_BY_ID: dict[str, HeadlinerModeSpec] = {m.mode_id: m for m in HEADLINER_MODES}

_MODE_ALIASES: dict[str, str] = {
    "": "normal",
    "normal": "normal",
    "default": "normal",
    "常规": "normal",
    "常规对局": "normal",
    "first-prismatic": "first_prismatic",
    "first_prismatic": "first_prismatic",
    "首棱彩": "first_prismatic",
    "首棱彩局": "first_prismatic",
    "首次必棱彩": "first_prismatic",
    "true-damage": "true_damage",
    "true_damage": "true_damage",
    "真实伤害": "true_damage",
    "真伤": "true_damage",
    "kda": "kda",
    "k/da": "kda",
    "command-line": "command_line",
    "command_line": "command_line",
    "命令行": "command_line",
    "maestro": "maestro",
    "音乐大师": "maestro",
    "4选1": "maestro",
    "heartsteel": "heartsteel",
    "心之钢": "heartsteel",
    "心钢": "heartsteel",
    "pentakill": "pentakill",
    "五杀摇滚": "pentakill",
    "杀五社": "pentakill",
    "五杀": "pentakill",
    "arcade": "arcade",
    "比特狂飙": "arcade",
    "电玩": "arcade",
    "debonair": "debonair",
    "执事": "debonair",
    "执事乐队": "debonair",
    "la_ilusion": "la_ilusion",
    "la-ilusion": "la_ilusion",
    "彼岸灵花": "la_ilusion",
    "灵花": "la_ilusion",
    "disco": "disco",
    "space_groove": "disco",
    "space-groove": "disco",
    "迪斯科": "disco",
    "太空律动": "disco",
    "bees": "bees",
    "小蜜蜂": "bees",
    "cafe_cuties": "cafe_cuties",
    "cafe-cuties": "cafe_cuties",
    "咖啡甜心": "cafe_cuties",
}


def normalize_headliner_id(raw: str | None) -> str:
    """Normalize a Headliner mode ID or CN/EN alias to a canonical mode_id ('normal' fallback)."""
    key = str(raw or "").strip().lower()
    if key in _MODE_BY_ID:
        return key
    return _MODE_ALIASES.get(key, "normal")


def get_headliner_mode(mode_id: str | None) -> HeadlinerModeSpec:
    """Return the HeadlinerModeSpec for mode_id (defaults to normal)."""
    return _MODE_BY_ID[normalize_headliner_id(mode_id)]


def list_headliner_modes() -> tuple[HeadlinerModeSpec, ...]:
    """Return all supported ARAM: Mayhem match modes in display order."""
    return HEADLINER_MODES


def apply_headliner_to_threat(
    threat: MatchupThreatProfile,
    mode_id: str | None,
) -> MatchupThreatProfile:
    """Return a mode-adjusted copy of MatchupThreatProfile without mutating the input."""
    spec = get_headliner_mode(mode_id)
    if spec.mode_id == "normal":
        return threat

    new_shield = float(threat.enemy_shield_score) + float(spec.enemy_shield_boost)
    new_heal = float(threat.enemy_heal_score) + float(spec.enemy_heal_boost)
    tags = list(threat.summary_tags)

    if spec.enemy_shield_boost > 0 and new_shield >= 2.2 and not any("护盾" in t for t in tags):
        tags.append(f"{spec.short_name}(护盾偏多)" if not threat.ally_has_shield_break else f"{spec.short_name}(已有破盾)")
    elif spec.enemy_heal_boost > 0 and new_heal >= 2.2 and not any("回复" in t for t in tags):
        tags.append(f"{spec.short_name}(回复偏高)" if not threat.ally_has_grievous else f"{spec.short_name}(已有重伤)")
    elif spec.threat_tag and spec.threat_tag not in tags:
        tags.append(spec.threat_tag)

    return replace(
        threat,
        enemy_shield_score=round(new_shield, 2),
        enemy_heal_score=round(new_heal, 2),
        summary_tags=tuple(tags),
    )


def format_headliner_picker_hint(
    mode_id: str | None,
    *,
    cards: Sequence[Any] = (),
    decisions: Sequence[Any] = (),
    reroll_banner: str = "",
) -> str:
    """Build a concise mode-aware picker hint/banner for the Augment overlay."""
    spec = get_headliner_mode(mode_id)
    if spec.mode_id == "normal":
        return reroll_banner

    if spec.mode_id == "command_line":
        # Command Line upgrades one card on the first reroll: remind whenever no clear S+ jackpot exists
        # and at least one offered card can still be upgraded (non-prismatic).
        has_upgradeable = any(
            str(getattr(getattr(c, "augment", c), "rarity", "") or "").lower() in ("silver", "gold")
            for c in cards
        ) if cards else True
        best_hex = max(
            (float(getattr(d, "final_hex_score", 0.0) or 0.0) for d in decisions),
            default=0.0,
        )
        has_s_plus = any(
            str(getattr(getattr(d, "base_score", None), "tier", "") or "") == "S+"
            and float(getattr(d, "final_hex_score", 0.0) or 0.0) >= 84.0
            for d in decisions
        )
        if has_upgradeable and not has_s_plus and best_hex < 86.0:
            cmd_tip = "⚡ 命令行：首刷必升阶，建议先刷1次"
            if reroll_banner:
                return f"{reroll_banner} · 首刷升阶"
            return cmd_tip

    if reroll_banner:
        return reroll_banner
    return spec.picker_hint


def export_headliner_coach_context(mode_id: str | None) -> dict[str, str]:
    """Export a compact high-SNR dict for AI Coach payloads (empty dict for normal mode)."""
    spec = get_headliner_mode(mode_id)
    if spec.mode_id == "normal":
        return {}
    return {
        "id": spec.mode_id,
        "name": spec.name,
        "rule": spec.rule,
        "focus": spec.coach_focus,
    }
