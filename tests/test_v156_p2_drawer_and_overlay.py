"""Tests for v1.5.6 P2 EdgeBuildDrawer & AugmentBadgesOverlay UI guards."""

from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import QRect
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QWidget

from hex_helper.bridge.protocol import CoachAdviceItem, CoachAdvicePayload
from hex_helper.data.provider import ItemStaticInfo
from hex_helper.data.static_assets import StaticAssetsManager
from hex_helper.data.store import DataStore
from hex_helper.game.lobby_scout import LobbyScoutSnapshot, PlayerScoutCard
from hex_helper.scoring.matchup_optimizer import (
    DynamicItemRec,
    FullBuildSwapAnalysis,
    FullBuildSwapCandidate,
    NextBuyPlan,
)
from hex_helper.scoring.tier import AugmentScore, UnifiedAugmentDecision
from hex_helper.ui.augment_overlay import (
    AugmentBadgeRenderItem,
    AugmentBadgesOverlay,
    _SingleBadgeCard,
)
from hex_helper.ui.edge_drawer import EdgeBuildDrawer


def _qt_app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _patch_screen(monkeypatch) -> None:
    class _FakeScreen:
        def geometry(self) -> QRect:
            return QRect(0, 0, 1920, 1080)

        def devicePixelRatio(self) -> float:  # noqa: N802
            return 1.0

    fake_scr = _FakeScreen()
    monkeypatch.setattr(EdgeBuildDrawer, "_active_screen", lambda self: fake_scr)
    monkeypatch.setattr(QGuiApplication, "screenAt", staticmethod(lambda _pt: fake_scr))


def _make_store(tmp_path: Path) -> DataStore:
    static = StaticAssetsManager(tmp_path, fetcher=lambda _u: b"{}")
    static.items = {
        "3802": ItemStaticInfo("3802", "失落章节", 1200, ("SpellDamage", "Mana"), {}, "", "other"),
        "1052": ItemStaticInfo("1052", "增幅典籍", 400, ("SpellDamage",), {}, "", "other"),
        "1058": ItemStaticInfo("1058", "无用大棒", 1200, ("SpellDamage",), {}, "", "other"),
        "6655": ItemStaticInfo(
            "6655",
            "卢登的伙伴",
            2850,
            ("SpellDamage", "Mana"),
            {"FlatMagicDamageMod": 100.0},
            "",
            "complete_equipment",
            components=("3802", "1052"),
        ),
        "3089": ItemStaticInfo(
            "3089",
            "灭世者的死亡之帽",
            3600,
            ("SpellDamage",),
            {"FlatMagicDamageMod": 130.0},
            "",
            "complete_equipment",
            components=("1058", "1058"),
        ),
        "3165": ItemStaticInfo(
            "3165",
            "莫雷洛秘典",
            2850,
            ("SpellDamage",),
            {"FlatMagicDamageMod": 75.0},
            "重伤",
            "complete_equipment",
            has_grievous=True,
        ),
        "3033": ItemStaticInfo(
            "3033",
            "凡性的提醒",
            3000,
            ("Damage",),
            {"FlatPhysicalDamageMod": 35.0},
            "重伤",
            "complete_equipment",
            has_grievous=True,
        ),
        "3042": ItemStaticInfo("3042", "魔切", 2900, ("Damage",), {}, "", "complete_equipment"),
        "2510": ItemStaticInfo("2510", "禁忌时机", 2700, ("Damage",), {}, "", "complete_equipment"),
        "3087": ItemStaticInfo("3087", "斯塔缇克电刃", 3000, ("AttackSpeed",), {}, "", "complete_equipment"),
        "4633": ItemStaticInfo("4633", "峡谷制造者", 3100, ("SpellDamage",), {}, "", "complete_equipment"),
        "3153": ItemStaticInfo("3153", "破败王者之刃", 3200, ("Damage",), {}, "", "complete_equipment"),
        "3124": ItemStaticInfo("3124", "鬼索的狂暴之刃", 3000, ("AttackSpeed",), {}, "", "complete_equipment"),
        "6333": ItemStaticInfo("6333", "死亡之舞", 3300, ("Damage", "Armor"), {}, "", "complete_equipment"),
    }
    return DataStore(static)


def _make_unrated_card(
    *,
    puuid: str,
    champ_id: str,
    champ_name: str,
    team: str,
    hex_rating: int = 0,
    is_mvp_carry: bool = False,
) -> PlayerScoutCard:
    kwargs: dict[str, object] = {}
    if "is_unrated" in PlayerScoutCard.__dataclass_fields__:
        kwargs["is_unrated"] = True
    card = PlayerScoutCard(
        puuid=puuid,
        summoner_name="路人甲",
        champion_id=champ_id,
        champion_name=champ_name,
        team=team,
        hex_rating=hex_rating,
        rank_label="",
        aram_wr=0.0,
        aram_games=0,
        kda=0.0,
        streak_tag="",
        premade_group="",
        hidden_history=True,
        is_mvp_carry=is_mvp_carry,
        **kwargs,
    )
    if "is_unrated" not in PlayerScoutCard.__dataclass_fields__:
        object.__setattr__(card, "is_unrated", True)
    return card


def test_opening_brief_keepalive_and_picker_restore_timer_restart(tmp_path: Path, monkeypatch) -> None:
    app = _qt_app()
    _patch_screen(monkeypatch)
    store = _make_store(tmp_path)
    drawer = EdgeBuildDrawer()
    try:
        rec = DynamicItemRec("6655", "卢登的伙伴", 2850, False, 1650, 9.0, 0.54, 4000, ("核心",), ())
        plan = NextBuyPlan(rec, 2850, False, 1650, "先买失落章节", ("卢登的伙伴",), ("6655",))
        drawer.refresh_match_view(store, "103", [], (), 1200.0, None, [rec], next_plan=plan)
        drawer.set_live_vital_state(is_dead=False, game_time_s=20.0)
        drawer.show()
        app.processEvents()

        opening_adv = CoachAdvicePayload(
            request_id="req-ob-1",
            next_items=[CoachAdviceItem("6655", "卢登的伙伴", "下件必出", "爆发清线")],
            opening_brief={
                "enemy_threat": "敌方双突进强开",
                "augment_goal": "追珠光护手",
                "opening_buy": "失落章节出门",
            },
        )
        drawer.set_coach_advice(opening_adv, allow_auto_expand=True)
        app.processEvents()
        assert drawer.BRIEF_KEEPALIVE_S == 90.0
        assert drawer.is_expanded is True
        assert drawer.opening_brief_card.isHidden() is False
        assert drawer._opening_brief_shown_mono > 0.0

        # Empty follow-up advice within <90s keeps opening_brief visible
        later_adv = CoachAdvicePayload(
            request_id="req-mid-1",
            next_items=[CoachAdviceItem("6655", "卢登的伙伴", "下件必出", "延续路线")],
            opening_brief={},
        )
        drawer.set_coach_advice(later_adv, allow_auto_expand=False)
        app.processEvents()
        assert drawer.opening_brief_card.isHidden() is False

        # Simulate picker open -> auto-collapse -> 35s elapsed -> picker close -> restore drawer
        drawer._opening_brief_shown_mono = time.monotonic() - 35.0
        drawer.set_picker_active(True)
        drawer.set_expanded(False)
        assert drawer._brief_auto_collapse_timer.isActive() is False

        drawer.set_picker_active(False)
        drawer.set_expanded(True)
        app.processEvents()
        assert drawer._brief_auto_collapse_timer.isActive() is True
        assert 50_000 <= drawer._brief_auto_collapse_timer.interval() <= 56_000

        # Clamp floor at 5000ms near the 90s boundary
        drawer._opening_brief_shown_mono = time.monotonic() - 88.5
        drawer.set_picker_active(True)
        drawer.set_picker_active(False)
        assert drawer._brief_auto_collapse_timer.isActive() is True
        assert drawer._brief_auto_collapse_timer.interval() == 5000

        # After >=90s elapsed, empty follow-up hides opening_brief cleanly
        drawer._opening_brief_shown_mono = time.monotonic() - 95.0
        drawer.set_coach_advice(later_adv, allow_auto_expand=False)
        app.processEvents()
        assert drawer.opening_brief_card.isHidden() is True
    finally:
        drawer.close()
        app.processEvents()


def test_normal_buy_uses_local_compute_item_buy_now_over_hallucinated_adv_buy_now(
    tmp_path: Path, monkeypatch
) -> None:
    app = _qt_app()
    _patch_screen(monkeypatch)
    store = _make_store(tmp_path)
    drawer = EdgeBuildDrawer()
    try:
        drawer.set_expanded(True)
        drawer.show()

        rec = DynamicItemRec("6655", "卢登的伙伴", 2850, True, 0, 9.0, 0.55, 5000, ("核心",), ())
        plan = NextBuyPlan(rec, 1650, True, 0, "直接合成【卢登的伙伴】(1650G)", ("卢登的伙伴",), ("6655",))
        # Owns Lost Chapter (3802, 1200G) + has 1650G -> exact remaining cost is 1650G
        drawer.refresh_match_view(store, "103", [], ("3802",), 1650.0, None, [rec], next_plan=plan)
        drawer.set_coach_advice(
            CoachAdvicePayload(
                request_id="req-buy-math",
                next_items=[CoachAdviceItem("6655", "卢登的伙伴", "下件必出", "爆发清线")],
                buy_now="还差9999G买无用大棒(777G)",
            ),
            allow_auto_expand=False,
        )
        app.processEvents()

        assert "9999" not in drawer.buy_now_lbl.text()
        assert "777" not in drawer.buy_now_lbl.text()
        assert "直接合成【卢登的伙伴】(1650G)" in drawer.buy_now_lbl.text()

        # When store/target price is unavailable (live_hint empty), fall back to adv.buy_now
        drawer.refresh_match_view(store, "103", [], (), 500.0, None, [rec], next_plan=plan)
        drawer.set_coach_advice(
            CoachAdvicePayload(
                request_id="req-buy-fallback",
                next_items=[CoachAdviceItem("999999", "未知神装", "推荐", "测试回退")],
                buy_now="回退文案买散件(400G)",
            ),
            allow_auto_expand=False,
        )
        app.processEvents()
        assert "回退文案买散件(400G)" in drawer.buy_now_lbl.text()
    finally:
        drawer.close()
        app.processEvents()


def test_full_build_swap_sell_id_deterministic_gold_math(tmp_path: Path, monkeypatch) -> None:
    app = _qt_app()
    _patch_screen(monkeypatch)
    store = _make_store(tmp_path)
    drawer = EdgeBuildDrawer()
    try:
        drawer.set_expanded(True)
        drawer.show()

        full_6 = ("3042", "2510", "3087", "4633", "3153", "3124")
        dd_rec = DynamicItemRec("6333", "死亡之舞", 3300, False, 200, 95.0, 0.54, 4000, ("抗爆发",), ())
        sa = FullBuildSwapAnalysis(
            is_full_build=True,
            full_build_mode="six_complete",
            recommended_swap=FullBuildSwapCandidate(
                sell_item_id="3087",
                sell_item_name="斯塔缇克电刃",
                sell_refund=2100,
                buy_item_id="6333",
                buy_item_name="死亡之舞",
                buy_price=3300,
                net_gold_needed=1200,
                affordable_now=False,
                gap_type="anti_ad_burst",
                urgency="critical",
                reason="卖【斯塔缇克电刃】→换【死亡之舞】：防敌方高物理爆发",
            ),
            prefer_elixir=False,
        )
        plan = NextBuyPlan(
            target=dd_rec,
            effective_cost=3300,
            affordable_now=False,
            gold_gap=200,
            buy_now_hint="卖电刃换死亡之舞",
            remaining_build_path=(),
            is_full_build=True,
            full_build_mode="six_complete",
            swap_analysis=sa,
        )

        # 3087 = 3000G -> 70% refund = 2100G; 6333 = 3300G -> net = 1200G; gold = 1000G -> gap 200G
        drawer.refresh_match_view(store, "106", [], full_6, 1000.0, None, [dd_rec], next_plan=plan)
        drawer.set_coach_advice(
            CoachAdvicePayload(
                request_id="req-swap-det-1",
                next_items=[CoachAdviceItem("6333", "死亡之舞", "必须换装", "防刺客爆发")],
                buy_now="幻觉文本：差5000G",
                swap_sell_id="3087",
            ),
            allow_auto_expand=False,
        )
        app.processEvents()
        assert "卖【斯塔缇克电刃】→换【死亡之舞】" in drawer.buy_now_lbl.text()
        assert "差 200G" in drawer.buy_now_lbl.text()
        assert "差 200G" in drawer.next_cost_badge.text()
        assert "5000" not in drawer.buy_now_lbl.text()

        # Gold rises to 1500G >= 1200G -> deterministically switches to "可直换" at 0ms
        drawer.refresh_match_view(store, "106", [], full_6, 1500.0, None, [dd_rec], next_plan=plan)
        app.processEvents()
        assert "卖【斯塔缇克电刃】→换【死亡之舞】" in drawer.buy_now_lbl.text()
        assert "可直换" in drawer.buy_now_lbl.text()
        assert "可直买 1200G" in drawer.next_cost_badge.text()
    finally:
        drawer.close()
        app.processEvents()


def test_stale_ai_90s_auto_yields_to_local_urgent_gw_counter(tmp_path: Path, monkeypatch) -> None:
    app = _qt_app()
    _patch_screen(monkeypatch)
    store = _make_store(tmp_path)
    drawer = EdgeBuildDrawer()
    try:
        drawer.set_expanded(True)
        drawer.show()

        gw_rec = DynamicItemRec(
            "3165",
            "莫雷洛秘典",
            2850,
            True,
            0,
            98.0,
            0.56,
            4000,
            ("敌方高回复补重伤",),
            ("重伤",),
        )
        gw_plan = NextBuyPlan(gw_rec, 2850, True, 0, "直接合成【莫雷洛秘典】(2850G)", ("莫雷洛秘典",), ("3165",))
        drawer.refresh_match_view(store, "103", [], (), 2900.0, None, [gw_rec], next_plan=gw_plan)

        # Fresh AI (<90s) retains AI primary item (6655 卢登的伙伴)
        drawer.set_coach_advice(
            CoachAdvicePayload(
                request_id="req-stale-gw",
                next_items=[CoachAdviceItem("6655", "卢登的伙伴", "下件必出", "先手清线爆发")],
                buy_now="直接合成卢登的伙伴",
            ),
            allow_auto_expand=False,
        )
        app.processEvents()
        assert "卢登的伙伴" in drawer.next_item_title_lbl.text()
        assert drawer.next_source_lbl.text() == "参谋"

        # Simulate >=90s stale AI -> auto-yields to local urgent GW counter (3165)
        drawer._advice_received_mono = time.monotonic() - 95.0
        drawer.refresh_match_view(store, "103", [], (), 2900.0, None, [gw_rec], next_plan=gw_plan)
        app.processEvents()
        assert "莫雷洛秘典" in drawer.next_item_title_lbl.text()
        assert drawer.next_source_lbl.text() == "本地"

        # If AI primary already provides GW (3033 凡性的提醒), do NOT yield
        drawer.set_coach_advice(
            CoachAdvicePayload(
                request_id="req-stale-already-gw",
                next_items=[CoachAdviceItem("3033", "凡性的提醒", "下件必出", "重伤穿甲")],
            ),
            allow_auto_expand=False,
        )
        drawer._advice_received_mono = time.monotonic() - 95.0
        drawer.refresh_match_view(store, "103", [], (), 3100.0, None, [gw_rec], next_plan=gw_plan)
        app.processEvents()
        assert "凡性的提醒" in drawer.next_item_title_lbl.text()
        assert drawer.next_source_lbl.text() == "参谋"
    finally:
        drawer.close()
        app.processEvents()


def test_unrated_lobby_radar_renders_zanwu_pingfen(monkeypatch) -> None:
    app = _qt_app()
    _patch_screen(monkeypatch)
    drawer = EdgeBuildDrawer()
    try:
        drawer.set_expanded(True)
        drawer.show()

        ally = _make_unrated_card(
            puuid="a1", champ_id="103", champ_name="九尾妖狐", team="ORDER", hex_rating=0, is_mvp_carry=True
        )
        enemy = _make_unrated_card(
            puuid="e1", champ_id="266", champ_name="暗裔剑魔", team="CHAOS", hex_rating=0, is_mvp_carry=False
        )
        snap = LobbyScoutSnapshot(
            my_team=(ally,),
            enemy_team=(enemy,),
            mvp_card=ally,
            mvp_lead_gap=0,
            top_enemy_card=enemy,
            premade_notes=(),
            degraded_count=2,
        )
        drawer.set_lobby_scout(snap, game_time_s=15.0)
        app.processEvents()

        assert "暂无评分" in drawer.radar_summary_lbl.text()
        assert "0" not in drawer.radar_summary_lbl.text().replace("RANK 01", "")

        drawer.radar_detail_btn.click()
        app.processEvents()
        detail_texts = [lbl.text() for lbl in drawer.radar_detail_wrap.findChildren(QLabel)]
        assert any("暂无评分" in t for t in detail_texts)
        assert not any(t.startswith("0") for t in detail_texts)

        # Collapse radar after 90s -> top_threat_lbl & tooltip also show "暂无评分"
        drawer.set_lobby_scout(snap, game_time_s=95.0)
        app.processEvents()
        assert drawer.radar_card.isHidden() is True
        assert "暂无评分" in drawer.top_threat_lbl.text()
        assert "暂无评分" in drawer.top_threat_lbl.toolTip()
        assert "暂无评分分" not in drawer.top_threat_lbl.toolTip()
    finally:
        drawer.close()
        app.processEvents()


def test_augment_overlay_ai_override_badges_and_reroll_tip_styling() -> None:
    app = _qt_app()
    ov = AugmentBadgesOverlay()
    try:
        s_ai = AugmentScore("1045", "炼狱导管", "prismatic", "A", 0.525, 0.52, 0.015, 8000, False, percentile=74.0)
        s_local = AugmentScore("1048", "珠光护手", "prismatic", "S", 0.55, 0.54, 0.03, 15000, False, percentile=90.0)
        u_local = UnifiedAugmentDecision(
            slot_index=1,
            base_score=s_local,
            base_hex_score=86.0,
            combo_shift=2.0,
            pair_shift=0.0,
            final_hex_score=88.0,
            effective_delta=0.03,
            shift_kind="synergy",
            shift_label="联动 ↑2.0",
            shift_reason="高胜率单卡",
            is_best=True,
            overridden_by_combo=True,
        )

        # 1. Normal width: AI pick shows "◈ AI 对位首选" + cyan-gold border; downgraded local best drops "首选"
        items = [
            AugmentBadgeRenderItem(
                slot_index=0,
                score=s_ai,
                screen_box=(360, 420, 620, 460),
                is_best=True,
                ai_recommended=True,
            ),
            AugmentBadgeRenderItem(
                slot_index=1,
                score=s_local,
                screen_box=(820, 420, 1080, 460),
                is_best=True,
                unified=u_local,
                ai_downgraded_local_best=True,
            ),
        ]
        ov.render_cards(items, screen_rect=(0, 0, 1920, 1080), coach_augment_tip="🎲 本轮整体偏弱，建议刷新换卡")
        app.processEvents()

        labels = [lbl.text() for lbl in ov.findChildren(QLabel)]
        assert "◈ AI 对位首选" in labels
        assert "本地数据高胜率" in labels
        assert not any("联动反超首选" in t or "S 首选" in t for t in labels)

        # Verify cyan border on AI-recommended card (no yellow tint)
        roots = ov.findChildren(QFrame, "PanelRoot")
        assert any("border: 2px solid #0AC8B9; border-top: 3px solid #5EEAD4;" in w.styleSheet() for w in roots)

        # Verify amber reroll banner styling from coach_augment_tip ("🎲" / "建议刷新" / "骰子")
        assert ov._coach_banner is not None
        assert "#F59E0B" in ov._coach_banner.styleSheet()
        assert ov._coach_banner_lbl is not None
        assert "#FEF3C7" in ov._coach_banner_lbl.styleSheet()

        # Verify render_sig detects changes to ai_recommended / ai_downgraded_local_best
        ids_before = [id(b) for b in ov._badges]
        ov.render_cards(items, screen_rect=(0, 0, 1920, 1080), coach_augment_tip="🎲 本轮整体偏弱，建议刷新换卡")
        assert [id(b) for b in ov._badges] == ids_before

        flipped = [
            AugmentBadgeRenderItem(slot_index=0, score=s_ai, screen_box=(360, 420, 620, 460), is_best=False),
            AugmentBadgeRenderItem(
                slot_index=1,
                score=s_local,
                screen_box=(820, 420, 1080, 460),
                is_best=True,
                unified=u_local,
                ai_recommended=True,
            ),
        ]
        ov.render_cards(flipped, screen_rect=(0, 0, 1920, 1080), coach_augment_tip="建议用骰子刷新")
        app.processEvents()
        assert [id(b) for b in ov._badges] != ids_before
        assert "◈ AI 对位首选" in [lbl.text() for lbl in ov.findChildren(QLabel)]
        assert "#F59E0B" in ov._coach_banner.styleSheet()

        # 2. Compact / ultra_compact card widths keep clean labels with zero clipping
        for width in (258, 226, 207, 196, 180, 168):
            for case_item in items:
                card = _SingleBadgeCard(case_item, animate_sheen=False, card_width=width)
                card.setParent(ov)
                card.ensurePolished()
                card.adjustSize()
                lay = card.layout()
                if lay is not None:
                    lay.activate()
                assert card.minimumSizeHint().width() <= width
                if case_item.ai_recommended:
                    expected_lbl = "◈AI首选" if width <= 180 else "◈ AI 对位首选"
                    assert any(lbl.text() == expected_lbl for lbl in card.findChildren(QLabel))
                if case_item.ai_downgraded_local_best:
                    expected_lbl = "S 本地高胜" if width <= 214 else "本地数据高胜率"
                    assert any(lbl.text() == expected_lbl for lbl in card.findChildren(QLabel))
                card.setParent(None)
                card.deleteLater()

        styles = " ".join(w.styleSheet() for w in ov.findChildren(QWidget) if w.styleSheet())
        assert "#FF5A1F" not in styles.upper()
    finally:
        ov.close()
        app.processEvents()
