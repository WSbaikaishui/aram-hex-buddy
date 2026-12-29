"""Evidence must come from a single participant's recorded end-of-game state."""
from __future__ import annotations

import json
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QTableWidget

from hex_helper.app import GameState, HexHelperController
from hex_helper.aram_elo.local_puzzle_store import LocalEloPuzzleStore
from hex_helper.aram_elo.protocol import FlywheelMatchRecord, FlywheelPlayerRecord, build_match_key
from hex_helper.config import AppConfig
from hex_helper.data.playstyle_stats import (
    EMPTY_SAMPLE, MAX_SCORE_SHIFT, MIN_GROUP_GAMES, CardComparison, Outcomes, PlaystyleHistory,
)
from hex_helper.data.provider import DatasetDescriptor, ItemStaticInfo
from hex_helper.data.static_assets import StaticAssetsManager
from hex_helper.data.store import DataStore
from hex_helper.scoring.augment_combo import evaluate_picker_combos, recommend_playstyle_augments
from hex_helper.scoring.matchup_optimizer import get_hero_build_templates
from hex_helper.scoring.tier import rank_picker_cards, score_hero_augment
from hex_helper.ui.augment_overlay import AugmentBadgeRenderItem, _SingleBadgeCard
from hex_helper.ui.lookup_window import LookupWindow
from hex_helper.ui.playstyle import comparison_tip, difference_text, outcome_text

CORE = ("3084", "2502", "3083")
PATCH = "16.24"


def _game(n=1, *, won=True, cards=("1057",), items=CORE, mode="normal", patch=PATCH):
    players = tuple(
        FlywheelPlayerRecord(
            puuid_hash=f"{i + 1:032x}", team_id=100 if i < 5 else 200, won=int(won if i < 5 else not won),
            hero_id="3" if not i else str(100 + i), final_items=items if not i else (),
            selected_augments=cards if not i else (),
        )
        for i in range(10)
    )
    return FlywheelMatchRecord(
        match_key=build_match_key(n), game_id=n, queue_id=2400, duration_s=1100, players=players,
        dataset_patch=patch, dataset_mode=mode,
    )


def _strong_sample():
    return PlaystyleHistory.from_matches(
        _game(i + 1, won=i < 27 or 30 <= i < 33, cards=("1057",) if i < 30 else ("1068",))
        for i in range(60)
    )


def _dataset(base: Path, patch: str, mode: str = "normal") -> Path:
    ds = base / patch / mode
    ds.mkdir(parents=True)
    files = {
        "meta": {"patch": patch, "excluded_augments": {"1337": "可被替换的任务奖励"}},
        "heroes": {"3": {"name": "加里奥", "title": "正义巨像", "games": 100000, "wins": 52000,
                         "win_rate": .52, "rank": 20}},
        "augments": {
            "1057": {"name": "山脉龙魂", "rarity": "silver"},
            "1068": {"name": "循环往复", "rarity": "silver"},
            "1337": {"name": "任务奖励", "rarity": "gold"},
        },
        "hero_augments": {"3": {
            "1057": {"games": 10000, "wins": 5500, "win_rate": .55},
            "1068": {"games": 10000, "wins": 5500, "win_rate": .55},
        }},
        "core_builds": {"3": [{"items": CORE, "ordered": True, "games": 40000, "wins": 21200,
                               "win": .53, "pick": .4}]},
    }
    for name, data in files.items():
        (ds / (name + ".json")).write_text(json.dumps(data), encoding="utf8")
    return ds


@pytest.fixture
def store(tmp_path):
    static = StaticAssetsManager(tmp_path, fetcher=lambda _: b"{}")
    static.items = {
        i: ItemStaticInfo(i, name, 3000, ("Health",), {"FlatHPPoolMod": 700}, "", "complete_equipment")
        for i, name in zip(CORE, ("心之钢", "无终恨意", "狂徒铠甲"))
    }
    data = DataStore(static)
    data.load_from_dir(DatasetDescriptor(PATCH, "normal", "常规", "", "", False), _dataset(tmp_path, PATCH))
    return data


def test_one_player_must_own_all_three_items_and_cards_in_same_match():
    partial = _game(3, items=CORE[:2], cards=("1068",))
    other = replace(partial.players[1], final_items=CORE, selected_augments=("1068",))
    split = replace(partial, players=(partial.players[0], other, *partial.players[2:]))
    first = _game(1, cards=("1057", "1057", "3173", "1402"), items=("223083", "1001", "3084", "2502"))
    second = _game(2, won=False, cards=("1068", "1015"))
    source = [first, second, split, first, _game(4, cards=()), _game(5, cards=("3171", "1403"))]
    hist = PlaystyleHistory.from_matches(source)
    assert hist.match_count(PATCH, "normal") == 3
    sample = hist.lookup(PATCH, "normal", "3", CORE)
    assert sample.total == Outcomes(2, 1)
    assert sample.cards == {"1057": Outcomes(1, 1), "1068": Outcomes(1, 0), "1015": Outcomes(1, 0)}
    assert sample.compare("1057") == CardComparison(Outcomes(1, 1), Outcomes(1, 0))
    assert sample.compare("2222") == CardComparison(Outcomes(), sample.total)
    assert hist.lookup(PATCH, "normal", "3", CORE[::-1]) is sample
    assert hist.lookup(PATCH, "normal", "3", CORE, "1015").total == Outcomes(1, 0)
    assert hist.lookup(PATCH, "normal", "101", CORE).total == Outcomes(1, 1)
    assert hist.lookup(PATCH, "normal", "3", CORE[:2]) is EMPTY_SAMPLE
    assert hist.lookup(PATCH, "normal", "3", ("3084", "3084", "2502")) is EMPTY_SAMPLE
    with pytest.raises(TypeError):
        sample.cards["1057"] = Outcomes()


def test_patch_mode_and_match_validation_do_not_leak_between_cohorts():
    first = _game(1, patch="16.24.12.2345")
    duplicate = replace(first.players[1], hero_id="3")
    games = [
        first, _game(2, won=False, mode="first-prismatic"), _game(3, won=False, patch="16.23"),
        _game(4, patch=""), _game(5, mode="other"), replace(_game(6), queue_id=420),
        replace(_game(7), early_surrender=True), replace(_game(8), duration_s=100),
        replace(_game(9), players=first.players[:9]),
        replace(_game(10), players=(first.players[0], duplicate, *first.players[2:])),
        replace(_game(11), players=(replace(first.players[0], won=0), *first.players[1:])),
    ]
    hist = PlaystyleHistory.from_matches(games)
    assert hist.match_count(PATCH, "normal") == 1
    assert hist.lookup(PATCH, "normal", "3", CORE).total == Outcomes(1, 1)
    assert hist.lookup(PATCH, "first-prismatic", "3", CORE).total == Outcomes(1, 0)
    assert hist.lookup("16.23", "normal", "3", CORE).total == Outcomes(1, 0)
    assert hist.lookup("16.23", "first-prismatic", "3", CORE) is EMPTY_SAMPLE


def test_stacked_tear_equivalence_catalog_and_conditional_builds():
    hist = PlaystyleHistory.from_matches([
        _game(1, items=("223121", "3083", "2502", "3084"), cards=("1015", "1068")),
        _game(2, items=("3119", "2502", "3083"), cards=("1057",)),
    ])
    core = ("3119", "2502", "3083", "3084")
    assert hist.lookup(PATCH, "normal", "3", core).total.games == 2
    anchored = hist.lookup(PATCH, "normal", "3", core, "1015")
    assert anchored.total.games == 1
    assert anchored.compare("1015").absent == Outcomes()
    assert anchored.compare("1015").difference is None
    assert hist.lookup(PATCH, "normal", "3", core, "1015", catalog=frozenset({"1068"})) is EMPTY_SAMPLE
    assert hist.lookup(PATCH, "normal", "3", core, catalog=frozenset({"1057"})).total.games == 1


def test_dataset_excludes_event_markers_and_old_prismatic_cache(store, tmp_path):
    store.playstyle_history = PlaystyleHistory.from_matches([
        _game(1, cards=("3176", "1057", "1337")), _game(2, cards=("3176", "1337")),
        _game(3, mode="first-prismatic"), _game(4, mode="first-prismatic", patch="16.23", won=False),
    ])
    assert store.get_build_sample("3", CORE).cards == {"1057": Outcomes(1, 1)}
    assert store.get_build_sample("3", CORE).total == Outcomes(1, 1)
    assert store.preload_alternate_mode(_dataset(tmp_path, "16.23", "first-prismatic"), "first-prismatic")
    assert store.switch_match_mode("first-prismatic")
    assert store.descriptor.patch == "16.23"
    assert store.local_match_count == 1 and store.get_build_sample("3", CORE).total == Outcomes(1, 0)
    assert store.switch_match_mode("normal")
    assert store.get_build_sample("3", CORE).total == Outcomes(1, 1)


def test_wilson_comparison_is_bounded_symmetric_and_honest_about_small_samples():
    assert MIN_GROUP_GAMES == 30
    assert Outcomes().rate is None and Outcomes().wilson_interval() == (0, 1)
    assert Outcomes(100, 50).wilson_interval() == pytest.approx((.4038, .5962), abs=.0001)
    small = CardComparison(Outcomes(29, 29), Outcomes(100, 1))
    assert small.difference is None and small.score_shift == 0
    assert "%" not in outcome_text(small.held)
    assert "样本不足" in difference_text(small)
    overlap = CardComparison(Outcomes(30, 18), Outcomes(30, 16))
    assert overlap.difference == pytest.approx(2 / 30)
    assert overlap.score_shift == 0 and difference_text(overlap) == "+6.7 个百分点"
    strong = CardComparison(Outcomes(30, 30), Outcomes(30, 0))
    assert strong.score_shift == MAX_SCORE_SHIFT == 2
    assert CardComparison(strong.absent, strong.held).score_shift == -MAX_SCORE_SHIFT
    moderate = CardComparison(Outcomes(100, 61), Outcomes(100, 39))
    assert 0 < moderate.score_shift < MAX_SCORE_SHIFT
    assert "61.0%" in comparison_tip(moderate) and "+22.0 个百分点" in comparison_tip(moderate)


def test_preview_and_live_picker_share_measured_evidence_without_changing_public_rates(store):
    store.playstyle_history = _strong_sample()
    route = get_hero_build_templates(store, "3")[0]
    assert route.choice_id == "TANK"
    assert (route.games, route.win_rate) == (40000, .53)

    def offer(choice, band="all"):
        return evaluate_picker_combos(
            store, "3", (), (), [(0, store.get_augment("1057"))], preferred_profile=choice,
            data_band_mode=band, round_index=1,
        ).cards[0]

    card = offer("TANK")
    assert card.local_comparison == CardComparison(Outcomes(30, 27), Outcomes(30, 3))
    assert offer("").local_comparison is None
    assert offer("AP").local_comparison is None
    assert offer("TANK", "high").local_comparison is None
    assert offer("TANK", "blended").local_comparison is None
    preview = recommend_playstyle_augments(store, "3", "TANK")
    assert preview[0].local_comparison == card.local_comparison
    assert preview[0].local_shift == MAX_SCORE_SHIFT
    assert preview[0].base_score.raw_win_rate == .55 and preview[0].base_score.games == 10000
    store.active_band = "high"
    assert offer("TANK").local_comparison is None
    store.active_band = ""
    store.is_augment_eligible_for_hero = lambda hid, aid: False
    assert offer("TANK").local_comparison is None


def test_local_score_breaks_tie_but_leaves_pair_and_combo_terms_unchanged():
    sample = _strong_sample().lookup(PATCH, "normal", "3", CORE)
    scores = [(i, score_hero_augment(a, "卡", "silver", .5, 530, 1000)) for i, a in enumerate(("1068", "1057"))]
    advice = {i: SimpleNamespace(verdict="neutral", local_comparison=sample.compare(s.augment_id))
              for i, s in scores}
    baseline, _ = rank_picker_cards(scores)
    measured, _ = rank_picker_cards(scores, advice)
    assert [d.is_best for d in baseline] == [True, False]
    assert [d.is_best for d in measured] == [False, True]
    assert [d.local_shift for d in measured] == [-2, 2]
    for initial, updated in zip(baseline, measured):
        assert updated.base_score == initial.base_score
        assert updated.combo_shift == updated.pair_shift == 0
        assert updated.final_hex_score == pytest.approx(initial.final_hex_score + updated.local_shift)
        assert "同套" in updated.shift_label


@pytest.mark.parametrize("verdict,delta", [("conflict", -8), ("round_decay", -12), ("gamble", 4), ("jackpot", 7)])
def test_local_results_cannot_override_special_verdicts(verdict, delta):
    sc = score_hero_augment("1057", "卡", "silver", .5, 540, 1000)
    adv = SimpleNamespace(verdict=verdict, combo_delta=delta)
    baseline, _ = rank_picker_cards([(0, sc)], {0: adv})
    adv.local_comparison = CardComparison(Outcomes(40, 35), Outcomes(40, 5))
    changed, _ = rank_picker_cards([(0, sc)], {0: adv})
    assert changed[0].local_shift == 0
    assert changed[0].final_hex_score == baseline[0].final_hex_score


def test_no_local_boost_for_weak_small_public_or_conflicting_pair():
    strong = CardComparison(Outcomes(40, 35), Outcomes(40, 5))
    advice = {0: SimpleNamespace(verdict="neutral", local_comparison=strong)}
    weak = score_hero_augment("1057", "卡", "silver", .5, 400, 1000)
    few = score_hero_augment("1057", "卡", "silver", .5, 180, 200)
    normal = score_hero_augment("1057", "卡", "silver", .5, 530, 1000)
    choices, banner = rank_picker_cards([(0, weak)], advice)
    assert banner and not choices[0].is_best and choices[0].local_shift == 0
    assert rank_picker_cards([(0, few)], advice)[0][0].local_shift == 0
    assert rank_picker_cards([(0, normal)], advice, {"1057": (-.04, 80)})[0][0].local_shift == 0
    advice[0].local_comparison = CardComparison(Outcomes(2, 2), Outcomes(40, 5))
    assert rank_picker_cards([(0, normal)], advice)[0][0].local_shift == 0


def test_merge_deduplicates_rejects_invalid_outcomes_and_reload_is_read_only(tmp_path):
    first = _game().to_dict()
    invalid = _game(3, won=False).to_dict()
    del invalid["participants"][0]["won"]
    malformed = _game(4).to_dict()
    malformed["participants"][0]["selected_augments"] = "1057"
    bad_mode = _game(5).to_dict()
    bad_mode["dataset_mode"] = "not-a-mode"
    file = tmp_path / "friend.jsonl"
    payloads = (first, first, invalid, malformed, bad_mode, None, _game(2, won=False).to_dict())
    file.write_text("\n".join(json.dumps(m) for m in payloads) + "\n{", encoding="utf-8-sig")
    local = LocalEloPuzzleStore(tmp_path / "local")
    added, summary = local.merge_matches_jsonl(file)
    assert added == summary.matches_count == 2
    assert local.playstyle_history.lookup(PATCH, "normal", "3", CORE).total == Outcomes(2, 1)
    assert local.merge_matches_jsonl(file)[0] == 0
    assert local.export_matches_jsonl(tmp_path / "out.jsonl") == 2
    with local.matches_path.open("a", encoding="utf8") as output:
        output.write(json.dumps(first) + "\nbroken\n")
    before = {p: p.read_bytes() for p in local.matches_path.parent.iterdir()}
    new = LocalEloPuzzleStore(tmp_path / "local")
    new.load_playstyle_history()
    assert new.playstyle_history.match_count(PATCH, "normal") == 2
    assert before == {p: p.read_bytes() for p in new.matches_path.parent.iterdir()}


def _detail():
    return {
        "gameId": 100, "gameVersion": "16.24.1111", "queueId": 2400, "gameDuration": 1100,
        "participants": [
            {"participantId": i + 1, "teamId": 100 if i < 5 else 200, "puuid": f"test-only-id-{i}",
             "championId": 100 + i if i else 3, "stats": {
                 "win": i < 5, "item0": 3084, "item1": 3083, "item2": 2502, "playerAugment1": 1057,
             }} for i in range(10)
        ],
    }


def test_postgame_lcu_snapshot_reaches_ui_once_and_does_not_persist_player_names(store, tmp_path):
    ctrl = HexHelperController.__new__(HexHelperController)
    ctrl.store = store
    ctrl.local_elo_store = LocalEloPuzzleStore(tmp_path / "puzzle")
    ctrl._stop_event = threading.Event()
    ctrl.ui_invoker = SimpleNamespace(invoke=SimpleNamespace(emit=lambda fn: fn()))
    ctrl.lookup_window = Mock()
    ctrl.champ_overlay = Mock()
    ctrl.sm = SimpleNamespace(state=GameState.CHAMP_SELECT)
    assert store.preload_alternate_mode(_dataset(tmp_path, PATCH, "first-prismatic"), "first-prismatic")
    ctrl._on_passive_game_detail(_detail(), dataset_mode="first-prismatic")
    ctrl._on_passive_game_detail(_detail(), dataset_mode="first-prismatic")
    ctrl._publish_local_playstyles()
    ctrl.lookup_window.refresh_playstyle_history.assert_called_once_with()
    ctrl.champ_overlay.refresh_playstyle.assert_called_once_with()
    assert "test-only-id" not in ctrl.local_elo_store.matches_path.read_text(encoding="utf8")
    assert store.local_match_count == 0
    assert store.switch_match_mode("first-prismatic")
    assert store.local_match_count == 1
    assert store.get_build_sample("3", CORE).cards == {"1057": Outcomes(1, 1)}
    ctrl._stop_event.set()
    ctrl.local_elo_store.playstyle_history = PlaystyleHistory()
    ctrl._publish_local_playstyles()
    assert store.local_match_count == 1


def test_history_shortcut_preserves_favourites_and_updates_in_place(store):
    app = QApplication.instance() or QApplication([])
    favourite = Mock()
    config = AppConfig(hero_playstyles={"3": "AP"})
    w = LookupWindow(cfg=config, on_favourite_playstyle=favourite)
    w._icon_cache = {"3": QPixmap(32, 32)}
    w.bind_store(store)
    combo = w.local_builds_combo
    assert combo.isHidden()
    store.playstyle_history = PlaystyleHistory.from_matches([_game()])
    w.refresh_playstyle_history()
    assert combo.count() == 1 and combo.itemData(0) == ("3", "TANK")
    assert not combo.isHidden() and "1 局" in combo.placeholderText()
    w.search_edit.setText("无此英雄")
    combo.activated.emit(0)
    app.processEvents()
    assert not w.search_edit.text() and combo.currentIndex() == -1
    assert w.detail_container.findChild(QPushButton, "playstyle_TANK").isChecked()
    summary = w.detail_container.findChild(QPushButton, "playstyle_history_summary")
    assert "1 胜 / 1 场" in summary.text() and "样本不足" in summary.text()
    table = w.detail_container.findChild(QTableWidget, "playstyle_history_table")
    assert table.item(0, 0).text() == "山脉龙魂"
    assert table.item(0, 2).text() == "—" and table.item(0, 3).text() == "样本不足"
    summary.click()
    assert not w._history_expanded
    combo.activated.emit(0)
    store.playstyle_history = _strong_sample()
    w.refresh_playstyle_history()
    app.processEvents()
    table = w.detail_container.findChild(QTableWidget, "playstyle_history_table")
    assert table.rowCount() == 2 and table.item(0, 3).text() == "+80.0 个百分点"
    assert "90.0%" in table.item(0, 1).text()
    config.data_band_mode = "high"
    w.refresh_playstyle_history()
    assert "仅供查看" in w.detail_container.findChild(QPushButton, "playstyle_history_summary").text()
    w.detail_container.findChild(QPushButton, "playstyle_auto").click()
    assert not w.detail_container.findChild(QPushButton, "playstyle_history_summary")
    assert config.hero_playstyles == {"3": "AP"}
    favourite.assert_not_called()
    w.deleteLater()


def test_clean_warning_retains_binding_and_keeps_local_counts_separate():
    app = QApplication.instance() or QApplication([])
    score = score_hero_augment("3081", "命运之武器", "gold", .52, 532, 1000)
    comparison = CardComparison(Outcomes(3, 1), Outcomes(3, 2))
    advice = SimpleNamespace(verdict="neutral", local_comparison=comparison)
    decisions, _ = rank_picker_cards([(0, score)], {0: advice})
    item = AugmentBadgeRenderItem(
        0, score, (0, 0, 180, 200), unified=decisions[0], is_best=True,
        destiny_hint="◈ 绑定首选：心之钢 (-2.3%)", destiny_warning="▽ 绑定收益偏弱 · 慎选",
    )
    for width in (168, 258):
        badge = _SingleBadgeCard(item, card_width=width, clean=True)
        badge.adjustSize()
        texts = [label.text() for label in badge.findChildren(QLabel)]
        assert any("心之钢" in t and "-2.3%" in t for t in texts)
        assert item.destiny_warning in texts and "胜率 53.2%" in texts
        assert "本机同套" in badge.toolTip() and "样本不足" in badge.toolTip()
        assert "1 胜 / 3 场" in badge.toolTip() and "2 胜 / 3 场" in badge.toolTip()
        badge.deleteLater()
    app.processEvents()
