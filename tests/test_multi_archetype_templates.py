"""Tests for multi-archetype build templates, Round-1 pivot, zombie purge, Late Heartsteel guard, & pill UI."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QPushButton

from hex_helper.app import GameState, HexHelperController, HexStateMachine
from hex_helper.bridge.protocol import CoachRequestPayload
from hex_helper.coach.gemini_coach import build_high_snr_prompt_payload
from hex_helper.config import AppConfig, load_config, resolve_thinking_level, save_config
from hex_helper.data.provider import AugmentInfo, CoreBuild, DatasetDescriptor, HeroAugmentStat, ItemStaticInfo
from hex_helper.data.static_assets import StaticAssetsManager
from hex_helper.data.store import DataStore
from hex_helper.game.companion_actions import CompanionActions, PRESET_FILENAMES, build_item_sets, write_item_sets
from hex_helper.game.models import ChampSelectState, PlayerLiveInfo
from hex_helper.scoring.augment_combo import (
    build_combo_plan, evaluate_picker_combos, infer_match_build_profile, recommend_playstyle_augments,
)
from hex_helper.scoring.tier import rank_picker_cards, score_hero_augment
from hex_helper.scoring.matchup_optimizer import (
    HeroBuildTemplate,
    build_next_buy_plan,
    get_hero_build_templates,
    infer_unified_hero_profile,
    optimize_next_items,
    reconcile_match_build_plan_with_trace,
)
from hex_helper.ui.champ_select_ui import ChampSelectOverlay
from hex_helper.ui.edge_drawer import EdgeBuildDrawer
from hex_helper.ui.lookup_window import LookupWindow

SERVER_ROOT = Path(__file__).resolve().parent.parent / "server"
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))


def _qt_app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _make_archetype_store(tmp_path: Path) -> DataStore:
    static = StaticAssetsManager(cache_dir=tmp_path, fetcher=lambda u: b"{}")
    static.items = {
        "3084": ItemStaticInfo("3084", "心之钢", 3000, ("Health",), {"FlatHPPoolMod": 900}, "", "complete_equipment"),
        "3083": ItemStaticInfo("3083", "狂徒铠甲", 3100, ("Health",), {"FlatHPPoolMod": 1000}, "", "complete_equipment"),
        "3119": ItemStaticInfo("3119", "凛冬之临", 2400, ("Health", "Mana"), {"FlatHPPoolMod": 550, "FlatMPPoolMod": 860}, "", "complete_equipment"),
        "2502": ItemStaticInfo("2502", "无终恨意", 2800, ("Health", "Armor"), {"FlatHPPoolMod": 400, "FlatArmorMod": 60}, "", "complete_equipment"),
        "3075": ItemStaticInfo("3075", "荆棘之甲", 2450, ("Health", "Armor"), {"FlatHPPoolMod": 150, "FlatArmorMod": 75}, "重伤", "complete_equipment", has_grievous=True),
        "3065": ItemStaticInfo("3065", "振奋盔甲", 2700, ("Health", "SpellBlock"), {"FlatHPPoolMod": 400, "FlatSpellBlockMod": 50}, "", "complete_equipment"),
        "2501": ItemStaticInfo("2501", "霸王血铠", 3300, ("Health", "Damage"), {"FlatHPPoolMod": 500, "FlatPhysicalDamageMod": 30}, "", "complete_equipment"),
        "3110": ItemStaticInfo("3110", "冰霜之心", 2500, ("Armor", "Mana", "Aura"), {"FlatArmorMod": 75, "FlatMPPoolMod": 400}, "", "complete_equipment"),
        "3118": ItemStaticInfo("3118", "残疫", 2700, ("SpellDamage", "Mana"), {"FlatMagicDamageMod": 85, "FlatMPPoolMod": 600}, "", "complete_equipment"),
        "4645": ItemStaticInfo("4645", "影焰", 3200, ("SpellDamage", "MagicPenetration"), {"FlatMagicDamageMod": 115}, "", "complete_equipment"),
        "4646": ItemStaticInfo("4646", "风暴狂涌", 2800, ("SpellDamage", "MagicPenetration"), {"FlatMagicDamageMod": 90}, "", "complete_equipment"),
        "3089": ItemStaticInfo("3089", "灭世者的死亡之帽", 3600, ("SpellDamage",), {"FlatMagicDamageMod": 130}, "", "complete_equipment"),
        "3135": ItemStaticInfo("3135", "虚空之杖", 3000, ("SpellDamage", "MagicPenetration"), {"FlatMagicDamageMod": 95}, "", "complete_equipment"),
        "6655": ItemStaticInfo("6655", "卢登的回声", 2850, ("SpellDamage", "Mana"), {"FlatMagicDamageMod": 100, "FlatMPPoolMod": 600}, "", "complete_equipment"),
        "2503": ItemStaticInfo("2503", "黯炎火炬", 2800, ("SpellDamage", "Mana"), {"FlatMagicDamageMod": 80, "FlatMPPoolMod": 600}, "", "complete_equipment"),
        "3157": ItemStaticInfo("3157", "中娅沙漏", 3250, ("SpellDamage", "Armor"), {"FlatMagicDamageMod": 105, "FlatArmorMod": 50}, "", "complete_equipment"),
        "3020": ItemStaticInfo("3020", "法师之靴", 1100, ("Boots",), {"FlatMovementSpeedMod": 45}, "", "boots"),
        "3111": ItemStaticInfo("3111", "水银之靴", 1250, ("Boots",), {"FlatMovementSpeedMod": 45, "FlatSpellBlockMod": 25}, "", "boots"),
        "3047": ItemStaticInfo("3047", "铁板靴", 1200, ("Boots",), {"FlatMovementSpeedMod": 45, "FlatArmorMod": 25}, "", "boots"),
        "3158": ItemStaticInfo("3158", "明朗之靴", 900, ("Boots",), {"FlatMovementSpeedMod": 45}, "", "boots"),
        "3031": ItemStaticInfo("3031", "无尽之刃", 3600, ("Damage", "CriticalStrike"), {"FlatPhysicalDamageMod": 70, "FlatCritChanceMod": 0.25}, "", "complete_equipment"),
        "3142": ItemStaticInfo("3142", "幽梦之灵", 2800, ("Damage",), {"FlatPhysicalDamageMod": 55}, "", "complete_equipment"),
        "6676": ItemStaticInfo("6676", "收集者", 3000, ("Damage", "CriticalStrike"), {"FlatPhysicalDamageMod": 50, "FlatCritChanceMod": 0.25}, "", "complete_equipment"),
    }
    ds_dir = tmp_path / "ds"
    ds_dir.mkdir()
    (ds_dir / "heroes.json").write_text(
        json.dumps({
            "53": {"name": "布里茨", "title": "蒸汽机器人", "games": 200000, "wins": 104000, "win_rate": 0.52, "pick_rate": 0.05, "rank": 20},
            "36": {"name": "蒙多医生", "title": "祖安狂人", "games": 200000, "wins": 104000, "win_rate": 0.52, "pick_rate": 0.05, "rank": 25},
            "3": {"name": "加里奥", "title": "正义巨像", "games": 200000, "wins": 104000, "win_rate": 0.52, "pick_rate": 0.05, "rank": 22},
        }),
        encoding="utf-8",
    )
    (ds_dir / "augments.json").write_text(
        json.dumps({
            "1068": {"name": "循环往复", "rarity": "silver"},
            "1388": {"name": "无限循环往复", "rarity": "gold"},
            "1053": {"name": "恶火小斧", "rarity": "gold"},
            "1152": {"name": "钢化你心", "rarity": "gold"},
        }),
        encoding="utf-8",
    )
    (ds_dir / "hero_augments.json").write_text(
        json.dumps({
            "53": {
                "1068": {"games": 10000, "wins": 5400, "win_rate": 0.54, "low_sample": False},
                "1388": {"games": 9000, "wins": 5040, "win_rate": 0.56, "low_sample": False},
            },
            "36": {"1152": {"games": 15000, "wins": 8400, "win_rate": 0.56, "low_sample": False}},
            "3": {},
        }),
        encoding="utf-8",
    )
    (ds_dir / "core_builds.json").write_text(
        json.dumps({
            "53": [
                {"items": ["3084", "3119", "3083"], "ordered": True, "games": 45000, "wins": 24300, "win": 0.54, "pick": 0.35},
                {"items": ["3084", "3083", "2502"], "ordered": True, "games": 32000, "wins": 16960, "win": 0.53, "pick": 0.25},
                {"items": ["3118", "4645", "3089"], "ordered": True, "games": 18000, "wins": 9540, "win": 0.53, "pick": 0.14},
            ],
            "36": [
                {"items": ["3084", "3083", "3065", "2502"], "ordered": True, "games": 50000, "wins": 27000, "win": 0.54, "pick": 0.45},
            ],
            "3": [
                {"items": ["3084", "2502", "3083"], "ordered": True, "games": 40000, "wins": 21200, "win": 0.53, "pick": 0.40},
            ],
        }),
        encoding="utf-8",
    )
    (ds_dir / "hero_item_recommendations.json").write_text(
        json.dumps({
            "53": {
                "3084": {"games": 60000, "wins": 33000, "win_rate": 0.55, "low_sample": False},
                "3083": {"games": 35000, "wins": 18900, "win_rate": 0.54, "low_sample": False},
                "3119": {"games": 30000, "wins": 16200, "win_rate": 0.54, "low_sample": False},
                "3118": {"games": 18000, "wins": 9720, "win_rate": 0.54, "low_sample": False},
                "4645": {"games": 16000, "wins": 8480, "win_rate": 0.53, "low_sample": False},
                "4646": {"games": 14000, "wins": 7420, "win_rate": 0.53, "low_sample": False},
                "3089": {"games": 15000, "wins": 8250, "win_rate": 0.55, "low_sample": False},
                "3135": {"games": 10000, "wins": 5300, "win_rate": 0.53, "low_sample": False},
                "6655": {"games": 11000, "wins": 5830, "win_rate": 0.53, "low_sample": False},
            },
            "36": {
                "3084": {"games": 50000, "wins": 27000, "win_rate": 0.54, "low_sample": False},
                "3083": {"games": 32000, "wins": 17600, "win_rate": 0.55, "low_sample": False},
                "3065": {"games": 28000, "wins": 15400, "win_rate": 0.55, "low_sample": False},
                "2502": {"games": 26000, "wins": 14560, "win_rate": 0.56, "low_sample": False},
                "3075": {"games": 24000, "wins": 13200, "win_rate": 0.55, "low_sample": False},
                "2501": {"games": 20000, "wins": 11000, "win_rate": 0.55, "low_sample": False},
            },
            "3": {
                "3084": {"games": 40000, "wins": 21200, "win_rate": 0.53, "low_sample": False},
                "2502": {"games": 25000, "wins": 13250, "win_rate": 0.53, "low_sample": False},
                "4646": {"games": 6000, "wins": 3180, "win_rate": 0.53, "low_sample": False},
                "4645": {"games": 6000, "wins": 3180, "win_rate": 0.53, "low_sample": False},
                "3089": {"games": 5500, "wins": 3025, "win_rate": 0.55, "low_sample": False},
            },
        }),
        encoding="utf-8",
    )
    store = DataStore(static)
    store.load_from_dir(DatasetDescriptor("16.23", "normal", "常规", "patches/16.23/normal", "", False), ds_dir)
    return store


def _squishy_roster() -> tuple[list[PlayerLiveInfo], list[PlayerLiveInfo]]:
    allies = [PlayerLiveInfo("me", "布里茨", "Blitzcrank", "ORDER", False, 10, 4, 3, 8, ())]
    enemies = [
        PlayerLiveInfo("e1", "卢锡安", "Lucian", "CHAOS", False, 10, 5, 3, 4, ("3031",)),
        PlayerLiveInfo("e2", "派克", "Pyke", "CHAOS", False, 10, 4, 4, 4, ("3142",)),
        PlayerLiveInfo("e3", "烬", "Jhin", "CHAOS", False, 10, 3, 4, 5, ("6676",)),
        PlayerLiveInfo("e4", "奥莉安娜", "Orianna", "CHAOS", False, 10, 3, 4, 6, ("6655",)),
    ]
    return allies, enemies


def test_get_hero_build_templates_bigdata_and_preset(tmp_path: Path) -> None:
    store = _make_archetype_store(tmp_path)
    blitz_tmpls = get_hero_build_templates(store, "53")
    assert [(t.profile, t.source) for t in blitz_tmpls] == [("TANK", "bigdata"), ("AP", "bigdata")]

    galio_tmpls = get_hero_build_templates(store, "3")
    assert [(t.profile, t.source) for t in galio_tmpls] == [("TANK", "bigdata"), ("AP", "preset")]
    assert galio_tmpls[1].label == "AP核弹流"


def test_blitzcrank_round1_recursion_pivot_to_ap_no_heartsteel(tmp_path: Path) -> None:
    store = _make_archetype_store(tmp_path)
    allies, enemies = _squishy_roster()
    assert infer_unified_hero_profile("53", store, my_items=[], selected_augments=[]) == "TANK"
    assert infer_unified_hero_profile("53", store, my_items=[], selected_augments=["1068"]) == "AP"

    _, recs = optimize_next_items(store, "53", [], 1400.0, ["1068"], allies, enemies, game_time=18.7)
    ids = [r.item_id for r in recs]
    assert "3084" not in ids
    assert recs[0].item_id == "3118"
    assert set(ids).issubset({"3118", "4645", "4646", "3089", "3135", "6655", "2503", "3157", "3110"})

    plan = build_next_buy_plan(store, "53", [], 1400.0, recs, selected_augments=["1068"], game_time=18.7)
    assert plan is not None
    assert plan.active_profile == "AP"
    assert "3084" not in plan.remaining_build_ids


def test_ap_drift_zombie_tank_queue_purge_and_no_heartsteel_at_third_item(tmp_path: Path) -> None:
    store = _make_archetype_store(tmp_path)
    allies, enemies = _squishy_roster()
    my_items = ["4646", "4645"]
    augs = ["1068", "1388"]
    prof = infer_unified_hero_profile("53", store, my_items=my_items, selected_augments=augs)
    assert prof == "AP"

    _, recs = optimize_next_items(
        store,
        "53",
        my_items,
        2200.0,
        augs,
        allies,
        enemies,
        committed_plan=["3084", "3118", "3083"],
        locked_next_item="3084",
        game_time=493.5,
    )
    assert all(r.item_id not in ("3084", "3083", "3119") for r in recs)

    plan = build_next_buy_plan(store, "53", my_items, 2200.0, recs, selected_augments=augs, game_time=493.5)
    assert plan is not None
    assert plan.active_profile == "AP"
    assert "3084" not in plan.remaining_build_ids

    new_lock, new_plan, trace = reconcile_match_build_plan_with_trace(
        store,
        my_items,
        ["3084", "3118", "3083"],
        "3084",
        list(plan.remaining_build_ids),
        allow_overhaul=False,
        hero_id="53",
        selected_augments=augs,
        active_profile=plan.active_profile,
    )
    assert new_lock != "3084"
    assert "3084" not in new_plan
    assert "3083" not in new_plan
    assert trace["overridden"] is True
    assert trace["override_reason"] == "profile_drift_cleanup"


def test_late_heartsteel_penalty_at_two_completes_or_eight_minutes(tmp_path: Path) -> None:
    store = _make_archetype_store(tmp_path)
    allies = [PlayerLiveInfo("me", "蒙多医生", "DrMundo", "ORDER", False, 10, 4, 3, 8, ())]
    enemies = [
        PlayerLiveInfo("e1", "卢锡安", "Lucian", "CHAOS", False, 10, 4, 3, 4, ("3031",)),
        PlayerLiveInfo("e2", "奥莉安娜", "Orianna", "CHAOS", False, 10, 4, 3, 5, ("6655",)),
    ]
    _, recs_late = optimize_next_items(
        store, "36", ["3075", "3065"], 3000.0, [], allies, enemies, limit=8, game_time=500.0, collect_breakdown=True
    )
    hs_late = next((r for r in recs_late if r.item_id == "3084"), None)
    assert recs_late[0].item_id != "3084"
    if hs_late is not None:
        assert "顺位过晚" in hs_late.tags
        assert hs_late.score_breakdown["penalties"] <= -6.5

    # Exempt with Steel Your Heart (1152) at <=1 complete and <720s
    _, recs_1152 = optimize_next_items(
        store, "36", ["3075"], 3000.0, ["1152"], allies, enemies, limit=4, game_time=500.0, collect_breakdown=True
    )
    assert recs_1152[0].item_id == "3084"
    assert "顺位过晚" not in recs_1152[0].tags


def test_manual_preferred_profile_overrides_optimizer_and_combo(tmp_path: Path) -> None:
    store = _make_archetype_store(tmp_path)
    allies, enemies = _squishy_roster()
    assert infer_unified_hero_profile("53", store, my_items=[], selected_augments=[], preferred_profile="AP") == "AP"

    _, recs = optimize_next_items(store, "53", [], 1400.0, [], allies, enemies, preferred_profile="AP")
    assert recs[0].item_id == "3118"
    assert all(r.item_id != "3084" for r in recs)

    plan = build_next_buy_plan(store, "53", [], 1400.0, recs, preferred_profile="AP")
    assert plan is not None and plan.active_profile == "AP"

    bp = infer_match_build_profile(store, "53", [], [], preferred_profile="AP")
    assert bp.primary_profile == "AP"
    assert "AP" in bp.direction_label or "法" in bp.direction_label or "爆发" in bp.direction_label
    combo = build_combo_plan(store, "53", [], [], preferred_profile="AP")
    assert combo.profile.primary_profile == "AP"
    assert combo.recommended_targets or combo.opening_combos or combo.profile.direction_label


def test_edge_drawer_archetype_pills_switch_and_nofocus() -> None:
    _qt_app()
    selected: list[str] = []
    drawer = EdgeBuildDrawer(on_select_archetype=lambda p: selected.append(p))
    opts = [
        HeroBuildTemplate("TANK", "重装坦", ("3084", "3119", "3083"), "bigdata"),
        HeroBuildTemplate("AP", "AP法强", ("3118", "4645", "3089"), "bigdata"),
    ]
    drawer.set_archetype_options(opts, "TANK", is_manual=False)
    assert not drawer.archetype_bar_wrap.isHidden()
    assert len(drawer._archetype_btns) == 2
    assert all(b.focusPolicy() == Qt.FocusPolicy.NoFocus for b in drawer._archetype_btns)

    ap_btn = next(b for b in drawer._archetype_btns if b.property("archetype_profile") == "AP")
    ap_btn.click()
    assert selected == ["AP"]

    # Fewer than 2 templates hides the switcher cleanly
    drawer.set_archetype_options(opts[:1], "TANK", is_manual=False)
    assert drawer.archetype_bar_wrap.isHidden()
    drawer.close()


@pytest.fixture
def archetype_diet(tmp_path: Path) -> dict:
    store = _make_archetype_store(tmp_path)
    req = CoachRequestPayload(
        request_id="arch-req-1",
        trigger_reason="archetype_switched",
        timestamp="2026-11-28T12:00:00Z",
        dataset_patch="16.23",
        my_hero={"hero_id": "53", "name": "布里茨", "gold": 1400, "items": []},
        selected_augments=[],
        allies=[],
        enemies=[{"champion": "卢锡安", "kda": "1/0/0", "items": ["无尽之刃"]}],
        committed_build_plan={
            "owned_complete": [],
            "locked_next_item": {"item_id": "3118", "name": "残疫"},
            "remaining_plan": ["残疫", "影焰", "灭世者的死亡之帽"],
            "allow_overhaul": True,
            "overhaul_reason": "手动流派：AP法强",
            "selected_archetype": "AP",
            "available_archetypes": ["重装坦", "AP法强"],
        },
    )
    return build_high_snr_prompt_payload(req, store)


def test_high_snr_payload_preserves_diet_and_honors_selected_archetype(archetype_diet: dict) -> None:
    diet = archetype_diet
    keys = list(diet.keys())
    assert keys[:4] == ["dataset_patch", "hero_static", "hero_big_data_top_builds", "item_glossary"]
    assert keys.index("item_glossary") < keys.index("trigger_reason")
    assert len(json.dumps(diet, ensure_ascii=False, separators=(",", ":"))) <= 2150
    assert "3084" not in diet["item_glossary"]
    assert any(k in diet["item_glossary"] for k in ("3118", "4645", "3089"))
    assert diet["committed_build_plan"]["selected_archetype"] == "AP"
    assert resolve_thinking_level("high", "archetype_switched", adaptive=True) == "low"


@pytest.mark.skipif(not SERVER_ROOT.is_dir(), reason="Personal checkout has no commercial server")
def test_server_honors_selected_archetype(archetype_diet: dict) -> None:
    from hex_server import coach_gateway as server_gw

    sliced = server_gw.slice_prompt_payload_high_snr(archetype_diet, "archetype_switched")
    assert sliced["committed_build_plan"]["selected_archetype"] == "AP"
    assert sliced["committed_build_plan"]["available_archetypes"] == ["重装坦", "AP法强"]
    assert server_gw.resolve_server_thinking_level("archetype_switched") == "low"


def _core(page: dict) -> tuple[str, ...]:
    block = next(b for b in page["blocks"] if b["type"] == "核心出装")
    return tuple(i["id"] for i in block["items"])


def test_shop_routes_prioritize_distinct_profiles_and_preserve_real_sample(tmp_path):
    store = _make_archetype_store(tmp_path)
    store._core_builds["3"].append(CoreBuild(("3084", "3083", "2502"), True, 50, 20, .4, .02))
    pages = build_item_sets(store, "3", "Galio", "all", "AP")
    assert len(pages) == 2
    assert "首选 AP核弹流" in pages[0]["title"] and "玩法预设" in pages[0]["title"]
    assert "%" not in pages[0]["title"] and "场" not in pages[0]["title"]
    assert _core(pages[0]) == ("4646", "4645", "3089")
    assert _core(pages[1]) == ("3084", "2502", "3083")
    assert "重装坦" in pages[1]["title"] and "53.0% / 40000场" in pages[1]["title"]
    assert "3084" not in {i["id"] for block in pages[0]["blocks"] for i in block["items"]}
    assert "4645" not in {i["id"] for block in pages[1]["blocks"] for i in block["items"]}
    assert any(b["type"] == "防物理爆发" for b in pages[0]["blocks"])
    assert _core(build_item_sets(store, "3", "Galio", "all")[0]) == _core(pages[1])
    for page in pages:
        ids = [i["id"] for block in page["blocks"] for i in block["items"]]
        assert len(ids) == len(set(ids))


def test_shop_chooses_one_of_each_before_variants_and_keeps_mode_ids(tmp_path):
    store = _make_archetype_store(tmp_path)
    store._core_builds["53"][2] = CoreBuild(("3118", "4645", "3089"), True, 18000, 8100, .45, .14)
    pages = build_item_sets(store, "53", "Blitzcrank", "all")
    assert len(pages) == 3
    assert [_core(page)[0] for page in pages] == ["3084", "3118", "3084"]
    store.static.items["126697"] = ItemStaticInfo(
        "126697", "狂妄", 3000, ("Damage", "ArmorPenetration"), {"FlatPhysicalDamageMod": 60}
    )
    store._core_builds["53"] = [CoreBuild(("126697", "6676", "3031"), True, 200, 100, .5, .1)]
    pages = build_item_sets(store, "53", "Blitzcrank", "all", "AD")
    assert _core(pages[0])[0] == "126697" and "AD暴击" in pages[0]["title"]


def test_shop_keeps_representative_order_and_rejects_incomplete_samples(tmp_path):
    store = _make_archetype_store(tmp_path)
    # The smaller permutation wins more often, but is not the representative sample.
    store._core_builds["3"].append(CoreBuild(("3083", "3084", "2502"), True, 500, 400, .8, .01))
    store._core_builds["3"].append(CoreBuild(("3084", "3084", "3083"), True, 20000, 16000, .8, .1))
    store.static.items["3003"] = ItemStaticInfo("3003", "大天使之杖", 3000, ("SpellDamage",))
    store.static.items["3004"] = ItemStaticInfo("3004", "魔宗", 3000, ("Damage",))
    store._core_builds["3"].append(CoreBuild(("3003", "3004", "3089"), True, 20000, 16000, .8, .1))
    templates = get_hero_build_templates(store, "3")
    assert [t.source for t in templates] == ["bigdata", "preset"]
    pages = build_item_sets(store, "3", "Galio", "all", "TANK")
    assert len(pages) == 2
    assert _core(pages[0]) == templates[0].items == ("3084", "2502", "3083")
    assert "53.0% / 40000场" in pages[0]["title"]


def test_same_damage_profile_can_switch_opening_cards_and_next_purchase(tmp_path):
    store = _make_archetype_store(tmp_path)
    store._core_builds["53"] = [
        CoreBuild(("3118", "4645", "3089"), True, 18000, 9720, .54, .45),
        CoreBuild(("2503", "4645", "3089"), True, 12000, 6360, .53, .25),
    ]
    templates = get_hero_build_templates(store, "53")
    assert [t.choice_id for t in templates] == ["AP_BURST", "AP_BURN"]
    for aid, name in (("1045", "炼狱导管"), ("1048", "珠光护手")):
        store._augments[aid] = AugmentInfo(aid, name, "prismatic")
        store._hero_augments["53"][aid] = HeroAugmentStat(aid, 1000, 550, .55)
    offered = [(0, store.get_augment("1045")), (1, store.get_augment("1048"))]
    for template, target in zip(templates, ("1048", "1045")):
        choice = template.choice_id
        cfg = AppConfig.from_dict({"hero_playstyles": {"53": choice}})
        sm = HexStateMachine(store)
        sm.sync_playstyle("53", cfg.hero_playstyles["53"], "all")
        assert sm.manual_profile_override == choice
        assert infer_unified_hero_profile("53", store, preferred_profile=choice) == "AP"
        hint = template.to_coach_hint(store, ())
        assert template.label in hint["archetype"] and template.items[0] in hint["starter_items"][0]
        pages = build_item_sets(store, "53", "Blitzcrank", "all", choice)
        assert _core(pages[0]) == template.items
        assert template.label in pages[0]["title"]
        _, recs = optimize_next_items(store, "53", (), 1400.0, (), (), (), preferred_profile=choice)
        assert recs[0].item_id == template.items[0] and "所选流派核心" in recs[0].tags
        picks = recommend_playstyle_augments(store, "53", choice)
        assert picks[0].base_score.augment_id == target
        verdict = evaluate_picker_combos(store, "53", (), (), offered, preferred_profile=choice, round_index=1)
        scores = [(i, score_hero_augment(a.augment_id, a.name, a.rarity, .52, 550, 1000)) for i, a in offered]
        ranked, reroll = rank_picker_cards(scores, {c.slot_index: c for c in verdict.cards}, round_index=1)
        assert not reroll
        assert [r.base_score.augment_id for r in ranked if r.is_best] == [target]
    store._core_builds["53"].pop()
    sm = HexStateMachine(store)
    sm.sync_playstyle("53", "AP_BURN", "all")
    assert not sm.manual_profile_override


def test_conditional_preset_surfaces_required_card_without_inventing_stats(tmp_path):
    store = _make_archetype_store(tmp_path)
    store._heroes["350"] = store._heroes["3"]
    for iid, name in (("8010", "血色诅咒"), ("8020", "深渊面具")):
        store.static.items[iid] = ItemStaticInfo(iid, name, 2700, ("Health",), {"FlatHPPoolMod": 400},
                                                "", "complete_equipment")
    store._augments["1015"] = AugmentInfo("1015", "死亡之环", "prismatic")
    store._hero_augments["350"] = {
        "1015": HeroAugmentStat("1015", 1000, 520, .52),
        "1152": HeroAugmentStat("1152", 3000, 1800, .6),
    }
    t = next(t for t in get_hero_build_templates(store, "350") if t.profile == "TANK")
    assert t.required_augment_id == "1015" and t.win_rate is None
    assert "starter_items" not in t.to_coach_hint(store, ())
    assert "starter_items" in t.to_coach_hint(store, ("1015",))
    picks = recommend_playstyle_augments(store, "350", "TANK")
    assert picks[0].base_score.augment_id == "1015"
    assert "玩法核心" in picks[0].shift_reason
    store.is_augment_eligible_for_hero = lambda hid, aid: aid != "1015"
    assert all(d.base_score.augment_id != "1015" for d in recommend_playstyle_augments(store, "350", "TANK"))


def test_only_prune_managed_pages_and_never_touch_custom_sets(tmp_path):
    store = _make_archetype_store(tmp_path)
    (tmp_path / "LeagueClient.exe").touch()
    pages = build_item_sets(store, "53", "Blitzcrank", "all")
    first, second, third = write_item_sets(tmp_path, "Blitzcrank", pages)
    custom = first.with_name("my_custom.json")
    custom.write_bytes(b'{"title":"my custom set"}')
    second.write_bytes(b'{"title":"my imported page","champion":"Blitzcrank"}')
    write_item_sets(tmp_path, "Blitzcrank", pages[:1])
    assert first.exists() and not third.exists()
    assert b"my custom set" in custom.read_bytes() and b"my imported page" in second.read_bytes()
    second.write_bytes(b"not JSON")
    write_item_sets(tmp_path, "Blitzcrank", pages)
    assert second.read_bytes() == b"not JSON"
    assert third.exists()


def test_champ_select_choice_rewrites_once_then_resets_without_changing_favourite(tmp_path):
    store = _make_archetype_store(tmp_path)
    store.static.get_champion_alias = lambda _: "Galio"
    (tmp_path / "LeagueClient.exe").touch()
    cfg = AppConfig(hero_playstyles={"3": "AP"}, shop_sets_enabled=True, lol_install_dir=str(tmp_path))
    cs = ChampSelectState(queue_id=2400, is_mayhem=True, my_hero_id="3", game_id=42)
    actions, notify = CompanionActions(), Mock()
    def tick():
        actions.tick("ChampSelect", cs, cfg, None, store, notify)
        return json.loads(next(tmp_path.rglob(PRESET_FILENAMES[0])).read_text(encoding="utf8"))["title"]
    assert "首选 AP核弹流" in tick()
    actions.set_shop_choice(42, "3", "TANK")
    assert "首选 重装坦" in tick()
    tick()
    assert notify.call_count == 2
    actions.set_shop_choice(42, "3", "")
    assert "首选" not in tick()
    actions.tick("InProgress", None, cfg, None, store, notify)
    assert "首选 AP核弹流" in tick()
    assert cfg.hero_playstyles == {"3": "AP"}
    actions.set_shop_choice(41, "3", "TANK")
    assert "首选 AP核弹流" in tick()


def test_favourites_are_validated_and_session_auto_survives_poll_and_reconnect(tmp_path):
    store = _make_archetype_store(tmp_path)
    cfg = AppConfig.from_dict({"hero_playstyles": {"3": "AP", "53": "TANK", "x": "AD", "0": "TANK", "36": ["AP"]}})
    path = tmp_path / "config.json"
    save_config(cfg, path)
    assert load_config(path).hero_playstyles == {"3": "AP", "53": "TANK"}
    assert not AppConfig.from_dict({"hero_playstyles": []}).hero_playstyles
    sm = HexStateMachine(store)
    sm.current_hero_id = "3"
    sm.sync_playstyle("3", "AP", "all")
    assert sm.manual_profile_override == "AP"
    sm.manual_profile_override = ""
    sm.sync_playstyle("3", "AP", "all")
    assert not sm.manual_profile_override
    sm.sync_playstyle("3", "AP", "high")
    assert not sm.manual_profile_override
    ctrl = HexHelperController.__new__(HexHelperController)
    ctrl.sm, ctrl.store = sm, store
    ctrl._match_state_path = tmp_path / "match_state.json"
    ctrl._match_state_path.write_text(json.dumps({
        "match_key": "gid:42", "hero_id": "3", "manual_profile_override": "", "saved_at": time.time(),
    }), encoding="utf8")
    sm.manual_profile_override = "AP"
    assert ctrl._restore_match_state_if_matching("gid:42")
    assert not sm.manual_profile_override
    sm.sync_playstyle("53", "TANK", "all")
    assert sm.manual_profile_override == "TANK"
    sm.sync_playstyle("36", "AP", "all")
    assert not sm.manual_profile_override
    sm.reset_match()
    assert not sm.profile_hero_id


def test_opening_cards_follow_player_without_rewriting_stats_or_reroll_rules(tmp_path):
    store = _make_archetype_store(tmp_path)
    offered = [(0, AugmentInfo("1068", "循环往复", "silver")), (1, AugmentInfo("1057", "山脉龙魂", "silver"))]
    def rank(profile, wins=550, games=1000):
        verdict = evaluate_picker_combos(store, "3", (), (), offered, preferred_profile=profile, round_index=1)
        scores = [(n, score_hero_augment(a.augment_id, a.name, a.rarity, .52, wins, games)) for n, a in offered]
        return rank_picker_cards(scores, {c.slot_index: c for c in verdict.cards}, round_index=1)
    ap, _ = rank("AP")
    tank, _ = rank("TANK")
    assert [d.is_best for d in ap] == [True, False]
    assert [d.is_best for d in tank] == [False, True]
    assert "AP核弹流" in ap[0].shift_reason and "重装坦" in tank[1].shift_reason
    assert ap[0].base_score == tank[0].base_score
    assert ap[0].base_score.raw_win_rate == .55
    poor, reroll = rank("AP", 400)
    assert reroll and not any(c.is_best for c in poor)
    few, _ = rank("AP", 18, 20)
    assert not few[0].is_best and few[0].combo_shift == 0
    tank_opener = [(0, AugmentInfo("1041", "歌利亚巨人", "silver"))]
    assert evaluate_picker_combos(store, "3", (), (), tank_opener, preferred_profile="AP").cards[0].combo_delta == 0
    assert evaluate_picker_combos(store, "3", (), (), tank_opener, preferred_profile="TANK").cards[0].verdict == "gamble"
    late = evaluate_picker_combos(store, "3", (), (), [(0, store.get_augment("1152"))],
                                  preferred_profile="TANK", round_index=4, game_time_s=800)
    assert late.cards[0].combo_delta < 0


def test_preview_excludes_bonus_events_low_samples_and_ineligible_cards(tmp_path):
    store = _make_archetype_store(tmp_path)
    for aid, games in (("1068", 1000), ("1388", 29), ("3173", 2000), ("1041", 1500)):
        store._augments[aid] = AugmentInfo(aid, "测试", "gold")
        store._hero_augments["3"][aid] = HeroAugmentStat(aid, games, int(games * .6), .6)
    assert [d.base_score.augment_id for d in recommend_playstyle_augments(store, "3", "AP")] == ["1068"]
    assert [d.base_score.augment_id for d in recommend_playstyle_augments(store, "3", "TANK")] == ["1041"]
    store.is_augment_eligible_for_hero = lambda hid, aid: aid != "1068"
    assert not recommend_playstyle_augments(store, "3", "AP")


def test_switch_during_active_picker_rerenders_and_invalidates_old_ai(tmp_path):
    ctrl = HexHelperController.__new__(HexHelperController)
    ctrl.store = _make_archetype_store(tmp_path)
    ctrl.sm, ctrl.cfg = HexStateMachine(ctrl.store), AppConfig()
    ctrl.sm.current_hero_id = "3"
    ctrl.sm.state = GameState.AUGMENT_PICKING
    ctrl.sm.active_cards = (object(),)
    ctrl._last_combo_verdict = object()
    ctrl._latest_picker_advice = object()
    ctrl._overlays_hidden_by_user = False
    ctrl._is_full_locked = lambda: False
    ctrl._is_any_coach_online = lambda: False
    ctrl._cancel_inflight_picker_coach = Mock()
    ctrl._render_augment_badges = Mock()
    ctrl._refresh_drawer_view = Mock()
    ctrl._save_match_state = Mock()
    ctrl.edge_drawer = Mock()
    ctrl._on_select_archetype("AP")
    assert ctrl.sm.manual_profile_override == "AP"
    assert ctrl._last_combo_verdict is None and ctrl._latest_picker_advice is None
    ctrl._render_augment_badges.assert_called_once_with(ctrl.sm.active_cards)
    ctrl._on_select_archetype("AP")
    assert not ctrl.sm.manual_profile_override
    assert not ctrl.cfg.hero_playstyles


def test_playstyle_ui_preview_favourite_and_temporary_choice(tmp_path):
    app = _qt_app()
    store = _make_archetype_store(tmp_path)
    cfg = AppConfig()
    save = Mock()
    w = LookupWindow(cfg=cfg, on_favourite_playstyle=save)
    w._icon_cache = {hid: QPixmap(32, 32) for hid in ("3", "36", "53")}
    w.bind_store(store)
    w.search_edit.setText("加里奥")
    w.hero_list.setCurrentRow(0)
    w.detail_container.findChild(QPushButton, "playstyle_AP").click()
    save.assert_not_called()
    assert "玩法预设" in w.detail_container.findChild(QLabel, "playstyle_core").text()
    w.detail_container.findChild(QPushButton, "favourite_playstyle").click()
    save.assert_called_once_with("3", "AP")
    choice = {}
    ov = ChampSelectOverlay(
        on_select_playstyle=lambda h, p: choice.update({h: p}),
        current_playstyle=lambda: choice.get("3", ""), initial_size=[310, 540],
    )
    cs = ChampSelectState(my_hero_id="3", queue_id=2400, is_mayhem=True)
    ov.update_state(cs, store)
    btn = ov.playstyle_strip.findChild(QPushButton, "playstyle_AP")
    assert btn.focusPolicy() == Qt.FocusPolicy.NoFocus
    btn.click()
    app.processEvents()
    assert choice == {"3": "AP"}
    ov.playstyle_strip.findChild(QPushButton, "playstyle_auto").click()
    assert choice == {"3": ""}
    ov.update_state(ChampSelectState(my_hero_id="3", queue_id=420), store)
    assert ov.playstyle_strip.isHidden()
