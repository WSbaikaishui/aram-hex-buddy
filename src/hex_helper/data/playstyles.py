"""Stable keys shared by local preferences, build planning and augment ranking."""
from __future__ import annotations

from dataclasses import dataclass

STAT_ANVIL_IDS = frozenset({"1402", "1403", "1404"})
BONUS_EVENT_CHOICE_IDS = frozenset({"3170", "3171", "3172", "3173"})
NON_AUGMENT_CHOICE_IDS = STAT_ANVIL_IDS | BONUS_EVENT_CHOICE_IDS


@dataclass(frozen=True)
class Playstyle:
    key: str
    profile: str
    label: str
    axes: tuple[str, ...]


PLAYSTYLES = {s.key: s for s in (
    Playstyle("AD", "AD", "物理AD", ("AD_ATTACK",)),
    Playstyle("AD_CRIT", "AD", "AD暴击", ("AD_ATTACK", "CRIT_ATTACK")),
    Playstyle("AD_ONHIT", "AD", "攻速特效", ("AD_ATTACK", "AUTO_ONHIT")),
    Playstyle("AD_PEN", "AD", "AD穿甲", ("AD_ATTACK",)),
    Playstyle("AP", "AP", "AP法强", ("AP_SPELL",)),
    Playstyle("AP_BURN", "AP", "AP灼烧", ("AP_SPELL", "BURN_DOT")),
    Playstyle("AP_BURST", "AP", "AP爆发", ("AP_SPELL", "CRIT_SPELL")),
    Playstyle("TANK", "TANK", "重装坦", ("TANK_HP",)),
    Playstyle("TANK_ONHIT", "TANK", "特效半肉", ("TANK_HP", "AUTO_ONHIT")),
    Playstyle("SUPPORT", "SUPPORT", "软辅", ("SHIELD_HEAL",)),
    Playstyle("HYBRID", "HYBRID", "双修", ("AP_SPELL", "AD_ATTACK")),
)}


def base_profile(choice: str) -> str:
    """Keep item filters and the coach protocol on their broad damage profiles."""
    style = PLAYSTYLES.get((choice or "").strip().upper())
    return style.profile if style else ""
