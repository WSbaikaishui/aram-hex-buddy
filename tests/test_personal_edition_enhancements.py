"""Tests for personal/friends edition enhancements:
- Privacy-first defaults (no telemetry, no hardcoded proxy, direct Gemini enabled + custom base_url)
- CN jsDelivr mirror fallback chain in AramHexSyncer
- 14-stat Stat Anvil (属性铁砧) recommendation engine & EdgeDrawer strip
- Shop pinyin-initial search code labels
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from hex_helper.coach.gemini_coach import GeminiCoachClient
from hex_helper.config import AppConfig
from hex_helper.data.aramhex_sync import ARAMHEX_MIRROR_BASES, ARAMHEX_RAW_BASE, AramHexSyncer
from hex_helper.edition import is_commercial_edition
from hex_helper.scoring.matchup_optimizer import MatchupThreatProfile
from hex_helper.scoring.stat_anvil import ANVIL_STATS, advise_stat_anvil
from hex_helper.ui.pinyin_match import format_shop_item_label, shop_item_search_code


def test_personal_edition_privacy_and_gemini_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEX_EDITION", raising=False)
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)
    assert is_commercial_edition() is False

    cfg = AppConfig()
    assert cfg.telemetry_enabled is False
    assert cfg.proxy_url == ""
    assert cfg.bridge_enabled is False
    assert cfg.gemini_base_url == ""
    assert cfg.resolved_gemini_base_url() == ""

    monkeypatch.setenv("GEMINI_BASE_URL", "https://relay.example.com/")
    assert cfg.resolved_gemini_base_url() == "https://relay.example.com"

    loaded = AppConfig.from_dict({"gemini_base_url": " https://my-gemini.example.com/v1/ "})
    assert loaded.gemini_base_url == "https://my-gemini.example.com/v1"
    assert loaded.resolved_gemini_base_url() == "https://my-gemini.example.com/v1"


def test_gemini_client_threads_custom_base_url() -> None:
    seen: list[tuple] = []

    class _FakeInteractions:
        def create(self, **kwargs):
            return SimpleNamespace(
                status="completed",
                output_text='{"ok": true, "model": "gemini-4-hydrogen"}',
                usage=SimpleNamespace(total_tokens=10, total_thought_tokens=2, total_input_tokens=5),
            )

    def _factory_4(api_key: str, proxy_url: str, timeout_s: float, base_url: str = ""):
        seen.append((api_key, proxy_url, timeout_s, base_url))
        return SimpleNamespace(interactions=_FakeInteractions())

    client = GeminiCoachClient(client_factory=_factory_4)
    ok, msg, _ms = client.test_connection(
        api_key="AIzaDummyKey",
        model="gemini-4-hydrogen",
        proxy_url="",
        base_url="https://relay.example.com/",
    )
    assert ok is True
    assert "连通成功" in msg
    assert seen == [("AIzaDummyKey", "", 45.0, "https://relay.example.com")]


def test_aramhex_syncer_cn_mirror_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    syncer = AramHexSyncer(tmp_path)
    assert syncer.proxy_url == ""
    assert syncer._mirror_bases == ARAMHEX_MIRROR_BASES
    assert ARAMHEX_RAW_BASE in syncer._mirror_bases

    payload = json.dumps({"datasets": []}).encode("utf-8")
    tried_urls: list[str] = []

    def _fake_cached(url: str, cache_file: Path, *, proxy_url: str = "", timeout: float = 15.0, client=None):
        tried_urls.append(url)
        if "cdn.jsdelivr.net" in url:
            raise OSError("simulated primary mirror failure")
        return payload, False

    monkeypatch.setattr("hex_helper.data.aramhex_sync.http_get_cached", _fake_cached)
    datasets = syncer.fetch_index()
    assert datasets == []
    assert len(tried_urls) == 2
    assert tried_urls[0].startswith("https://cdn.jsdelivr.net/")
    assert tried_urls[1].startswith("https://fastly.jsdelivr.net/")
    assert syncer._active_base_url == "https://fastly.jsdelivr.net/gh/czgreat/aramhex-data@main"


def test_shop_item_search_code_and_locale() -> None:
    assert shop_item_search_code("莫雷洛秘典") == "mllmd"
    assert shop_item_search_code("无尽之刃") == "wjzr"
    assert shop_item_search_code("中娅沙漏") == "zysl"
    assert format_shop_item_label("莫雷洛秘典", locale="zh_cn") == "莫雷洛秘典 · mllmd"
    assert format_shop_item_label("莫雷洛秘典", locale="zh_tw") == "莫雷洛秘典"
    assert format_shop_item_label("Infinity Edge", locale="zh_cn") == "Infinity Edge"


def _make_threat(**overrides) -> MatchupThreatProfile:
    defaults = dict(
        enemy_armor_score=1.0,
        enemy_hp_score=1.0,
        enemy_mr_score=1.0,
        enemy_ad_ratio=0.5,
        enemy_ap_ratio=0.5,
        enemy_heal_score=0.5,
        enemy_shield_score=0.5,
        enemy_cc_score=1.0,
        ally_has_grievous=False,
        ally_has_shield_break=False,
        top_threat_name="",
        top_threat_kda="",
        top_threat_type="MIXED",
        summary_tags=(),
        enemy_tank_count=1,
        enemy_mr_builder_count=0,
    )
    defaults.update(overrides)
    return MatchupThreatProfile(**defaults)


def test_stat_anvil_ranks_all_14_stats_and_respects_mechanics() -> None:
    # 1. AP mage with Jeweled Gauntlet (spell crit) vs heavy CC enemy -> crit + tenacity boosted
    class _FakeStore:
        def get_augment(self, aid: str):
            mapping = {
                "1020": SimpleNamespace(name="珠光护手"),
                "1404": SimpleNamespace(name="属性！"),
            }
            return mapping.get(aid)

        def get_item_info(self, iid: str):
            return SimpleNamespace(name="帽", gold=3600, category="complete_equipment")

    threat_cc = _make_threat(enemy_cc_score=3.5, enemy_mr_builder_count=2)
    advice = advise_stat_anvil(
        _FakeStore(),
        "99",
        selected_augments=["1020", "1404"],
        my_items=("3089",),
        threat=threat_cc,
        active_profile="AP",
        my_stats={"critChance": 0.25, "attackRange": 550.0},
    )
    assert len(advice.ranked) == len(ANVIL_STATS)
    assert advice.should_highlight is True
    assert "暴击几率" in advice.primary or "韧性" in advice.primary
    assert "护甲" in advice.avoid or "魔法抗性" in advice.avoid
    assert "⚒ 铁砧首选：" in advice.compact_banner()

    # 2. Crit overflow guard: AD crit carry already at >=90% crit avoids crit shard
    advice_overflow = advise_stat_anvil(
        None,
        "51",
        selected_augments=[],
        my_items=("3031", "3094", "3036", "3032"),
        threat=_make_threat(enemy_armor_score=3.5),
        active_profile="AD",
        my_level=17,
        my_gold=900,
        my_stats={"critChance": 95.0, "attackRange": 650.0},
    )
    assert advice_overflow.should_highlight is True
    assert "暴击几率" in advice_overflow.avoid
    assert "暴击几率" not in advice_overflow.primary

    # 3. Early game without anvil augment -> hidden (no UI clutter)
    advice_early = advise_stat_anvil(
        None,
        "51",
        selected_augments=[],
        my_items=("3031",),
        threat=_make_threat(),
        active_profile="AD",
        my_level=7,
        my_gold=500,
    )
    assert advice_early.should_highlight is False

    # 4. Upgrade: Infinity Edge (1336) exempts crit >= 90% from avoid because excess crit converts to damage
    advice_uie = advise_stat_anvil(
        None,
        "51",
        selected_augments=["1336", "1404"],
        my_items=("3031", "3094", "3036", "3032"),
        threat=_make_threat(),
        active_profile="AD",
        my_stats={"critChance": 100.0, "attackRange": 650.0},
    )
    assert "暴击几率" not in advice_uie.avoid
    crit_entry = next(r for r in advice_uie.ranked if r.stat == "暴击几率")
    assert crit_entry.tier != "avoid"
    assert any("升级无尽" in rsn for rsn in crit_entry.reasons)

    # 5. Yasuo (157) / Yone (777) & Senna (235) also exempt crit >= 90% from hard avoid
    advice_yasuo = advise_stat_anvil(
        None,
        "157",
        selected_augments=["1404"],
        my_items=("3031", "3046"),
        threat=_make_threat(),
        active_profile="AD",
        my_stats={"critChance": 100.0, "attackRange": 175.0},
    )
    assert "暴击几率" not in advice_yasuo.avoid
    yasuo_crit = next(r for r in advice_yasuo.ranked if r.stat == "暴击几率")
    assert any("溢转额外攻击力" in rsn for rsn in yasuo_crit.reasons)

    advice_senna = advise_stat_anvil(
        None,
        "235",
        selected_augments=["1404"],
        my_items=("3031", "3094"),
        threat=_make_threat(),
        active_profile="AD",
        my_stats={"critChance": 100.0, "attackRange": 650.0},
    )
    assert "暴击几率" not in advice_senna.avoid


def test_openai_url_normalization_and_json_extraction() -> None:
    from hex_helper.coach.external_providers import (
        extract_json_object,
        is_local_openai_base_url,
        normalize_openai_chat_url,
    )

    assert normalize_openai_chat_url("") == "https://api.openai.com/v1/chat/completions"
    assert normalize_openai_chat_url("https://api.deepseek.com") == "https://api.deepseek.com/v1/chat/completions"
    assert normalize_openai_chat_url("https://api.deepseek.com/v1/") == "https://api.deepseek.com/v1/chat/completions"
    assert normalize_openai_chat_url("https://ark.cn-beijing.volces.com/api/v3") == (
        "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
    )
    assert normalize_openai_chat_url("https://generativelanguage.googleapis.com/v1beta/openai") == (
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )
    assert normalize_openai_chat_url("https://relay.example.com/v1/chat/completions") == (
        "https://relay.example.com/v1/chat/completions"
    )

    assert is_local_openai_base_url("http://127.0.0.1:11434/v1") is True
    assert is_local_openai_base_url("http://localhost:1234/v1") is True
    assert is_local_openai_base_url("https://api.deepseek.com/v1") is False

    raw = '<think>let me compare augments</think>\n```json\n{"pick_slot": 1, "action": "pick"}\n```'
    assert extract_json_object(raw) == {"pick_slot": 1, "action": "pick"}


def test_openai_compat_provider_retry_and_local_keyless() -> None:
    from hex_helper.coach.external_providers import call_openai_compat_json

    calls: list[tuple[str, dict, dict]] = []

    def _fake_post(url: str, headers: dict, payload: dict, timeout: float, proxy: str) -> tuple[int, str]:
        calls.append((url, dict(headers), dict(payload)))
        if "response_format" in payload:
            return 400, '{"error":{"message":"response_format json_object is not supported"}}'
        return 200, json.dumps(
            {
                "model": "deepseek-chat",
                "choices": [{"message": {"content": '<think>ok</think>{"ok": true, "model": "deepseek-chat"}'}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32},
            }
        )

    resp = call_openai_compat_json(
        api_key="",
        base_url="http://127.0.0.1:11434",
        model="deepseek-chat",
        system_instruction="test",
        prompt_text="ping",
        http_post=_fake_post,
    )
    assert len(calls) == 2
    assert calls[0][0] == "http://127.0.0.1:11434/v1/chat/completions"
    assert "Authorization" not in calls[0][1]
    assert "response_format" in calls[0][2]
    assert "response_format" not in calls[1][2]
    assert resp.parsed == {"ok": True, "model": "deepseek-chat"}
    assert resp.total_tokens == 32


def test_agy_cli_provider_flags_structured_output_and_auth_error(tmp_path: Path) -> None:
    import subprocess
    from hex_helper.coach.external_providers import call_agy_cli_json

    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\n", encoding="utf-8")

    captured: list[list[str]] = []

    def _fake_runner(cmd: list[str], **kwargs):
        captured.append(list(cmd))
        schema_idx = cmd.index("--json-schema") + 1
        assert Path(cmd[schema_idx]).is_file()
        envelope = {
            "status": "SUCCESS",
            "response": '{"ok": true}',
            "structured_output": {"ok": True},
            "usage": {"input_tokens": 100, "output_tokens": 15, "thinking_tokens": 8, "total_tokens": 115},
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(envelope), stderr="")

    resp = call_agy_cli_json(
        agy_cli_path=str(fake_agy),
        model="gemini-3-flash",
        thinking_level="low",
        system_instruction="sys",
        prompt_text="ping",
        response_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
        runner=_fake_runner,
    )
    assert resp.parsed == {"ok": True}
    assert resp.model == "gemini-3-flash"
    assert resp.total_tokens == 115
    assert resp.thought_tokens == 8
    assert "--output-format" in captured[0] and "json" in captured[0]
    assert "--disable-slash-commands" in captured[0]
    assert "--model" in captured[0] and "gemini-3-flash" in captured[0]

    def _auth_fail_runner(cmd: list[str], **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="authentication required")

    with pytest.raises(RuntimeError, match="未登录"):
        call_agy_cli_json(
            agy_cli_path=str(fake_agy),
            system_instruction="sys",
            prompt_text="ping",
            runner=_auth_fail_runner,
        )


def test_multi_provider_config_routing_and_coach_client_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hex_helper.bridge.protocol import CoachRequestPayload
    from hex_helper.coach.external_providers import ExternalCoachResponse

    monkeypatch.delenv("HEX_EDITION", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("AGY_CLI_PATH", raising=False)

    fake_agy = tmp_path / "agy.exe"
    fake_agy.write_text("stub", encoding="utf-8")

    cfg_openai = AppConfig.from_dict(
        {
            "coach_mode": "openai",
            "openai_base_url": "https://api.deepseek.com/v1/",
            "openai_api_key": "sk-test-1234",
            "openai_model": "deepseek-chat",
        }
    )
    assert cfg_openai.active_direct_coach_provider() == "openai"
    assert cfg_openai.selected_test_coach_provider() == "openai"
    assert cfg_openai.resolved_openai_base_url() == "https://api.deepseek.com/v1"

    cfg_agy = AppConfig.from_dict({"coach_mode": "agy_cli", "agy_cli_path": str(fake_agy), "agy_model": "gemini-3-flash"})
    assert cfg_agy.active_direct_coach_provider() == "agy_cli"
    assert cfg_agy.selected_test_coach_provider() == "agy_cli"

    # Commercial mode strips all personal provider credentials cleanly
    monkeypatch.setenv("HEX_EDITION", "commercial")
    cfg_comm = AppConfig.from_dict(
        {
            "coach_mode": "openai",
            "openai_api_key": "sk-secret",
            "openai_base_url": "https://api.deepseek.com/v1",
            "agy_cli_path": str(fake_agy),
        }
    )
    assert cfg_comm.coach_mode == "cloud"
    assert cfg_comm.openai_api_key == ""
    assert cfg_comm.agy_cli_path == ""
    assert cfg_comm.active_direct_coach_provider() == ""
    monkeypatch.delenv("HEX_EDITION", raising=False)

    # Dispatch through GeminiCoachClient.advise for both openai and agy_cli
    req = CoachRequestPayload(
        request_id="req-ext-1",
        timestamp="2026-12-13T00:00:00Z",
        trigger_reason="augment_picking",
        dataset_patch="16.24",
        my_hero={"hero_id": "51", "name": "凯特琳"},
        offered_augments=[{"augment_id": "1020", "name": "珠光护手", "hex_score": 82.0, "is_local_best": True}],
    )
    monkeypatch.setattr(
        "hex_helper.coach.external_providers.call_openai_compat_json",
        lambda **kw: ExternalCoachResponse(
            parsed=(
                {"ok": True, "model": "deepseek-chat"}
                if "Connectivity check" in str(kw.get("system_instruction", ""))
                else {
                    "pick_slot": 1,
                    "action": "pick",
                    "augment_pick_advice": "直拿珠光护手爆发拉满",
                    "tactical_summary": "卡射程打暴击消耗",
                }
            ),
            raw_text="{}",
            model="deepseek-chat",
            latency_ms=420,
            total_tokens=210,
        ),
    )
    monkeypatch.setattr(
        "hex_helper.coach.external_providers.call_agy_cli_json",
        lambda **kw: ExternalCoachResponse(
            parsed=(
                {"ok": True}
                if "Connectivity check" in str(kw.get("system_instruction", ""))
                else {
                    "pick_slot": 1,
                    "action": "pick",
                    "augment_pick_advice": "Antigravity 推荐珠光护手",
                    "tactical_summary": "站后排打技能暴击",
                }
            ),
            raw_text="{}",
            model="gemini-3-flash",
            latency_ms=3200,
            total_tokens=850,
            thought_tokens=120,
        ),
    )

    client = GeminiCoachClient()
    ok_oa, msg_oa, _ = client.test_connection(
        provider="openai",
        openai_api_key="sk-test",
        openai_base_url="https://api.deepseek.com/v1",
        openai_model="deepseek-chat",
    )
    assert ok_oa is True
    assert "OpenAI 兼容" in msg_oa

    ok_agy, msg_agy, _ = client.test_connection(
        provider="agy_cli",
        agy_cli_path=str(fake_agy),
        agy_model="gemini-3-flash",
    )
    assert ok_agy is True
    assert "Antigravity CLI" in msg_agy

    adv_oa, st_oa = client.advise(
        req,
        None,
        provider="openai",
        openai_api_key="sk-test",
        openai_base_url="https://api.deepseek.com/v1",
        openai_model="deepseek-chat",
    )
    assert adv_oa.pick_slot == 1
    assert "珠光护手" in adv_oa.augment_pick_advice
    assert st_oa.model == "deepseek-chat"
    assert st_oa.total_tokens == 210

    adv_agy, st_agy = client.advise(
        req,
        None,
        provider="agy_cli",
        agy_cli_path=str(fake_agy),
        agy_model="gemini-3-flash",
    )
    assert adv_agy.pick_slot == 1
    assert "珠光护手" in adv_agy.augment_pick_advice
    assert st_agy.model == "gemini-3-flash"
    assert st_agy.thought_tokens == 120


def test_headliner_catalog_aliases_and_hooks() -> None:
    from hex_helper.scoring.headliner_mode import (
        apply_headliner_to_threat,
        export_headliner_coach_context,
        format_headliner_picker_hint,
        get_headliner_mode,
        list_headliner_modes,
        normalize_headliner_id,
    )
    from hex_helper.scoring.tier import AugmentScore, rank_picker_cards

    modes = list_headliner_modes()
    mode_ids = {m.mode_id for m in modes}
    for expected in (
        "normal",
        "first_prismatic",
        "true_damage",
        "kda",
        "command_line",
        "maestro",
        "heartsteel",
        "pentakill",
        "arcade",
        "debonair",
        "la_ilusion",
        "disco",
        "bees",
        "cafe_cuties",
    ):
        assert expected in mode_ids

    assert normalize_headliner_id("K/DA") == "kda"
    assert normalize_headliner_id("真实伤害") == "true_damage"
    assert normalize_headliner_id("命令行") == "command_line"
    assert normalize_headliner_id("4选1") == "maestro"
    assert normalize_headliner_id("彼岸灵花") == "la_ilusion"
    assert normalize_headliner_id("unknown-xyz") == "normal"

    assert export_headliner_coach_context("normal") == {}
    td_ctx = export_headliner_coach_context("true_damage")
    assert td_ctx["id"] == "true_damage"
    assert "铁砧" in td_ctx["rule"]
    assert td_ctx["focus"]

    # 1. Threat profile adjustment: La Ilusión boosts enemy shields; Cafe Cuties boosts enemy healing
    base_threat = _make_threat(enemy_shield_score=1.0, enemy_heal_score=1.0)
    ilusion_threat = apply_headliner_to_threat(base_threat, "la_ilusion")
    assert base_threat.enemy_shield_score == 1.0  # immutable
    assert ilusion_threat.enemy_shield_score >= 2.4
    assert any("护盾" in t for t in ilusion_threat.summary_tags)

    cafe_threat = apply_headliner_to_threat(base_threat, "cafe_cuties")
    assert cafe_threat.enemy_heal_score >= 2.3
    assert any("回复" in t for t in cafe_threat.summary_tags)

    # 2. Stat Anvil early highlight in True Damage (even at lvl 5, 0 complete items, no anvil augment)
    td_anvil = advise_stat_anvil(
        None,
        "51",
        selected_augments=[],
        my_items=(),
        threat=base_threat,
        active_profile="AD",
        my_level=5,
        my_gold=300,
        headliner_mode="true_damage",
    )
    assert td_anvil.should_highlight is True
    assert "真实伤害" in td_anvil.highlight_reason

    # Debonair lowers level highlight threshold to 12 (>=750G)
    deb_anvil = advise_stat_anvil(
        None,
        "51",
        selected_augments=[],
        my_items=("3031",),
        threat=base_threat,
        active_profile="AD",
        my_level=12,
        my_gold=800,
        headliner_mode="debonair",
    )
    assert deb_anvil.should_highlight is True
    norm_anvil = advise_stat_anvil(
        None,
        "51",
        selected_augments=[],
        my_items=("3031",),
        threat=base_threat,
        active_profile="AD",
        my_level=12,
        my_gold=800,
        headliner_mode="normal",
    )
    assert norm_anvil.should_highlight is False

    # 3. Picker combo weighting in K/DA + Command Line reroll upgrade banner
    sc0 = AugmentScore(
        augment_id="1001",
        name="普卡A",
        rarity="gold",
        tier="B",
        raw_win_rate=0.51,
        smoothed_win_rate=0.51,
        delta=0.01,
        games=500,
        low_sample=False,
    )
    sc1 = AugmentScore(
        augment_id="1002",
        name="联动卡B",
        rarity="gold",
        tier="A",
        raw_win_rate=0.52,
        smoothed_win_rate=0.52,
        delta=0.02,
        games=500,
        low_sample=False,
    )
    fake_combo = {1: SimpleNamespace(verdict="synergy", verdict_label="联动", combo_delta=6.0, reason="套装联动")}
    dec_norm, _ = rank_picker_cards([(0, sc0), (1, sc1)], combo_by_slot=fake_combo, headliner_mode="normal")
    dec_kda, _ = rank_picker_cards([(0, sc0), (1, sc1)], combo_by_slot=fake_combo, headliner_mode="kda")
    assert dec_kda[1].combo_shift > dec_norm[1].combo_shift

    cmd_banner = format_headliner_picker_hint(
        "command_line",
        cards=[SimpleNamespace(augment=SimpleNamespace(rarity="gold"))],
        decisions=dec_norm,
        reroll_banner="",
    )
    assert "命令行" in cmd_banner and "升阶" in cmd_banner
    assert get_headliner_mode("maestro").short_name == "4选1"


def test_headliner_coach_payload_injection_all_routes() -> None:
    from hex_helper.bridge.protocol import CoachRequestPayload
    from hex_helper.coach.gemini_coach import (
        build_coach_prompt_payload,
        build_high_snr_prompt_payload,
        build_picker_fast_prompt_payload,
    )
    from hex_helper.config import resolve_thinking_level
    from hex_helper.scoring.headliner_mode import export_headliner_coach_context

    assert resolve_thinking_level("medium", "headliner_switched", adaptive=True) == "low"

    hl_ctx = export_headliner_coach_context("kda")
    for reason in ("game_start", "augment_picking", "augment_selected"):
        req = CoachRequestPayload(
            request_id=f"req-{reason}",
            trigger_reason=reason,
            timestamp="2026-12-13T14:00:00+08:00",
            dataset_patch="26.24",
            my_hero={"hero_id": "99", "name": "拉克丝", "gold": 1400, "level": 3, "items": []},
            match_headliner=hl_ctx,
        )
        restored = CoachRequestPayload.from_dict(req.to_dict())
        assert restored.match_headliner["id"] == "kda"

        hi = build_high_snr_prompt_payload(restored, None)
        assert hi["match_headliner"]["id"] == "kda"
        assert "海克斯" in hi["match_headliner"]["rule"]

        legacy = build_coach_prompt_payload(restored, None, high_snr=False)
        assert legacy["match_headliner"]["id"] == "kda"

    fast = build_picker_fast_prompt_payload(
        CoachRequestPayload(
            request_id="req-normal",
            trigger_reason="augment_picking",
            timestamp="2026-12-13T14:00:00+08:00",
            dataset_patch="26.24",
            my_hero={"hero_id": "99", "name": "拉克丝"},
            match_headliner={},
        ),
        None,
    )
    assert "match_headliner" not in fast


def test_edge_drawer_headliner_switcher_and_anvil_link(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QApplication
    from hex_helper.data.static_assets import StaticAssetsManager
    from hex_helper.data.store import DataStore
    from hex_helper.ui.edge_drawer import EdgeBuildDrawer

    _app = QApplication.instance() or QApplication([])
    picked: list[str] = []
    drawer = EdgeBuildDrawer(on_select_headliner=picked.append)
    try:
        assert "常规" in drawer.headliner_btn.text()

        drawer._handle_headliner_select("true_damage")
        assert picked == ["true_damage"]
        assert "真伤铁砧" in drawer.headliner_btn.text()
        assert "铁砧" in drawer.headliner_tip_lbl.text()

        store = DataStore(StaticAssetsManager(tmp_path, fetcher=lambda _u: b"{}"))
        drawer.refresh_match_view(
            store=store,
            hero_id="99",
            selected_augments=[],
            my_items=(),
            my_gold=500.0,
            threat=_make_threat(),
            dynamic_recs=[],
            next_plan=None,
            my_level=5,
            my_stats={"attackRange": 550.0},
            active_profile="AP",
            headliner_mode="true_damage",
        )
        assert not drawer.anvil_hint_lbl.isHidden()
        assert "⚒ 铁砧首选：" in drawer.anvil_hint_lbl.text()

        drawer.set_headliner_mode("kda", is_manual=True)
        drawer.refresh_match_view(
            store=store,
            hero_id="99",
            selected_augments=["1001"],
            my_items=(),
            my_gold=500.0,
            threat=_make_threat(),
            dynamic_recs=[],
            next_plan=None,
            my_level=5,
            active_profile="AP",
            headliner_mode="kda",
        )
        assert "(1/5)" in drawer.aug_hdr_lbl.text()

        # F6 peek expands drawer and auto-collapses when timeout fires after advice arrives
        drawer.set_expanded(False)
        drawer.peek_for_coach()
        assert drawer.is_expanded is True
        from hex_helper.bridge.protocol import CoachAdvicePayload

        drawer.set_coach_advice(
            CoachAdvicePayload(
                request_id="req-f6",
                tactical_summary="先打前排",
            ),
            allow_auto_expand=False,
            auto_collapse_after=True,
        )
        assert drawer._coach_auto_collapse_timer.isActive() is True
        drawer._on_coach_auto_collapse_timeout()
        assert drawer.is_expanded is False
    finally:
        drawer.close()
        drawer.deleteLater()


def test_screen_capturer_clear_cache_releases_4k_frames() -> None:
    import numpy as np
    from hex_helper.vision.capture import ScreenCapturer

    cap = ScreenCapturer(prefer_dxcam=False, lazy=True)
    dummy = np.zeros((1080, 1920, 3), dtype=np.uint8)
    cap._store_dx_cache(dummy, (0, 0, 1920, 1080))
    assert cap._last_dx_frame is not None
    assert cap._last_dx_full is not None
    cap.clear_cache()
    assert cap._last_dx_frame is None
    assert cap._last_dx_full is None
    assert cap._last_dx_region is None
    assert cap._last_dx_full_bbox is None


def test_drawer_toggle_build_recs_off_hides_item_cards_and_persists_config(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QApplication
    from hex_helper.data.store import DataStore
    from hex_helper.data.static_assets import StaticAssetsManager
    from hex_helper.ui.edge_drawer import EdgeBuildDrawer

    cfg = AppConfig.from_dict({"drawer_show_build_recs": False})
    assert cfg.drawer_show_build_recs is False
    assert AppConfig.from_dict({}).drawer_show_build_recs is True

    _app = QApplication.instance() or QApplication([])
    toggled: list[bool] = []
    drawer = EdgeBuildDrawer(on_toggle_build_recs=toggled.append, show_build_recs=True)
    try:
        assert not drawer.next_buy_card.isHidden()
        assert not drawer.roadmap_card.isHidden()
        assert drawer.build_recs_toggle_btn.text() == "出装:开"

        drawer._toggle_build_recs_clicked()
        assert toggled == [False]
        assert drawer.build_recs_toggle_btn.text() == "出装:关"
        assert drawer.next_buy_card.isHidden()
        assert drawer.roadmap_card.isHidden()
        assert drawer.destiny_card.isHidden()
        assert not drawer.headliner_bar.isHidden()
        assert not drawer.coach_card.isHidden()
        assert not drawer.aug_frame.isHidden()
        assert drawer.pill_gold_lbl.text() == "海克斯"

        # Live match refreshes must keep item recommendation cards hidden while off
        store = DataStore(StaticAssetsManager(tmp_path, fetcher=lambda _u: b"{}"))
        drawer.refresh_match_view(
            store=store,
            hero_id="99",
            selected_augments=["1001"],
            my_items=(),
            my_gold=1800.0,
            threat=_make_threat(),
            dynamic_recs=[],
            next_plan=None,
            my_level=7,
            active_profile="AP",
        )
        assert drawer.next_buy_card.isHidden()
        assert drawer.roadmap_card.isHidden()
        assert not drawer.aug_frame.isHidden()

        # AI coach tactical summary still updates concisely even when item recs are off
        from hex_helper.bridge.protocol import CoachAdvicePayload

        drawer.set_coach_advice(
            CoachAdvicePayload(
                request_id="req-concise",
                tactical_summary="先打前排控爆发再切后排输出位避免被对方刺客直接秒杀",
            ),
            allow_auto_expand=False,
        )
        assert "先打前排" in drawer.coach_content_lbl.text()
        assert len(drawer.coach_content_lbl.text()) <= 24

        # Re-enabling restores build cards immediately
        drawer._toggle_build_recs_clicked()
        assert toggled == [False, True]
        assert drawer.build_recs_toggle_btn.text() == "出装:开"
        assert not drawer.next_buy_card.isHidden()
        assert not drawer.roadmap_card.isHidden()
    finally:
        drawer.close()
        drawer.deleteLater()


def test_hotkey_manager_ipc_wake_and_hwnd_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    import ctypes
    from PySide6.QtWidgets import QApplication
    from hex_helper.ui import win32_window as w32

    _app = QApplication.instance() or QApplication([])
    woke: list[str] = []
    fired: list[str] = []
    reg_calls: list[tuple[int | None, int]] = []
    unreg_calls: list[tuple[int | None, int]] = []

    monkeypatch.setattr(w32._user32, "IsWindow", lambda h: bool(h))
    monkeypatch.setattr(
        w32._user32,
        "RegisterHotKey",
        lambda hwnd, hk_id, _mods, _vk: (reg_calls.append((hwnd, hk_id)) or True),
    )
    monkeypatch.setattr(
        w32._user32,
        "UnregisterHotKey",
        lambda hwnd, hk_id: (unreg_calls.append((hwnd, hk_id)) or True),
    )

    mgr = w32.GlobalHotkeyManager(
        on_activate_instance=lambda: woke.append("ok"),
        enable_ipc_sink=True,
    )
    try:
        hk_id = mgr.register("F6", lambda: fired.append("f6"))
        assert hk_id is not None
        assert len(reg_calls) == 1
        assert reg_calls[0][0] is not None  # bound to hidden HWND, never NULL

        # WM_HOTKEY dispatches callback
        msg_hk = w32._MSG(hwnd=reg_calls[0][0], message=w32.WM_HOTKEY, wParam=hk_id, lParam=0)
        handled, _ = mgr.nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(msg_hk))
        assert handled is True
        assert fired == ["f6"]

        # WM_APP_ACTIVATE_INSTANCE wakes existing instance even while hotkeys suspended
        mgr.set_suspended(True)
        msg_wake = w32._MSG(hwnd=reg_calls[0][0], message=w32.WM_APP_ACTIVATE_INSTANCE, wParam=0, lParam=0)
        handled_w, _ = mgr.nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(msg_wake))
        assert handled_w is True
        assert woke == ["ok"]
    finally:
        mgr.close()
    assert len(unreg_calls) == 1
    assert unreg_calls[0] == reg_calls[0]


def test_manual_f6_never_silent_on_unlocked_or_unconfigured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication
    from hex_helper.app import HexHelperController, GameState
    from hex_helper.ui.edge_drawer import EdgeBuildDrawer

    _app = QApplication.instance() or QApplication([])
    drawer = EdgeBuildDrawer()
    try:
        ctl = HexHelperController.__new__(HexHelperController)
        ctl._devlab_active = False
        ctl._commercial = False
        ctl._cloud_ai_cutoff = False
        ctl._overlays_hidden_by_user = False
        ctl._is_full_locked = lambda: False
        ctl.sm = SimpleNamespace(state=GameState.IDLE, is_degraded_2999=False, active_cards=[], selected_augments=[])
        ctl._active_hero_id = lambda: ""
        ctl.edge_drawer = drawer
        ctl.lookup_window = SimpleNamespace()
        ctl._latest_advice = None

        drawer.set_expanded(False)
        res = ctl.trigger_coach_request("manual_f6")
        assert res is None
        assert drawer.is_expanded is True
        assert "锁定英雄" in drawer.coach_content_lbl.text()
        assert drawer._coach_auto_collapse_timer.isActive() is True

        # Closing right drawer only hides drawer itself, never global overlays (picker badges stay alive)
        ctl._drawer_hidden_by_user = False
        ctl._mark_overlay_close = lambda *_a, **_kw: None
        ctl._on_drawer_closed_by_user()
        assert ctl._drawer_hidden_by_user is True
        assert ctl._overlays_hidden_by_user is False
    finally:
        drawer.close()
        drawer.deleteLater()


def test_grievous_wounds_prefers_800g_component_over_full_item_early(tmp_path: Path) -> None:
    from hex_helper.data.provider import DatasetDescriptor
    from hex_helper.data.static_assets import ItemStaticInfo, StaticAssetsManager
    from hex_helper.data.store import DataStore
    from hex_helper.game.models import PlayerLiveInfo
    from hex_helper.scoring.matchup_optimizer import optimize_next_items

    ds_dir = tmp_path / "ds_gw"
    ds_dir.mkdir(parents=True, exist_ok=True)
    (ds_dir / "meta.json").write_text(json.dumps({"patch": "16.24", "mode": "normal", "matches": 100000}), encoding="utf-8")
    (ds_dir / "heroes.json").write_text(json.dumps({"99": {"name": "拉克丝", "games": 50000, "wins": 26500, "win_rate": 0.53}}), encoding="utf-8")
    (ds_dir / "augments.json").write_text("{}", encoding="utf-8")
    (ds_dir / "hero_augments.json").write_text("{}", encoding="utf-8")
    (ds_dir / "hero_spells.json").write_text("{}", encoding="utf-8")
    (ds_dir / "core_builds.json").write_text(json.dumps({"99": [{"items": ["6655", "4645", "3089"], "ordered": True, "games": 20000, "wins": 11000, "win": 0.55, "pick": 0.4}]}), encoding="utf-8")
    (ds_dir / "hero_augment_items.json").write_text("{}", encoding="utf-8")
    (ds_dir / "hero_item_recommendations.json").write_text(
        json.dumps(
            {
                "99": {
                    "6655": {"games": 20000, "wins": 10800, "win_rate": 0.54},
                    "4645": {"games": 18000, "wins": 9720, "win_rate": 0.54},
                    "3089": {"games": 16000, "wins": 8960, "win_rate": 0.56},
                    "3165": {"games": 9000, "wins": 4590, "win_rate": 0.51},
                }
            }
        ),
        encoding="utf-8",
    )
    (ds_dir / "item_metadata.json").write_text("{}", encoding="utf-8")

    static = StaticAssetsManager(tmp_path, fetcher=lambda _u: b"{}")
    static.items = {
        "6655": ItemStaticInfo("6655", "卢登的伙伴", 2850, ("SpellDamage",), {"FlatMagicDamageMod": 100.0}, "", "complete_equipment"),
        "4645": ItemStaticInfo("4645", "影焰", 3200, ("SpellDamage",), {"FlatMagicDamageMod": 115.0}, "", "complete_equipment"),
        "3089": ItemStaticInfo("3089", "灭世者的死亡之帽", 3600, ("SpellDamage",), {"FlatMagicDamageMod": 130.0}, "", "complete_equipment"),
        "3165": ItemStaticInfo("3165", "莫雷洛秘典", 2850, ("SpellDamage", "Health"), {"FlatMagicDamageMod": 75.0}, "重伤", "complete_equipment", has_grievous=True),
        "3916": ItemStaticInfo("3916", "湮灭宝珠", 800, ("SpellDamage",), {"FlatMagicDamageMod": 25.0}, "重伤", "component", has_grievous=True),
    }
    store = DataStore(static)
    store.load_from_dir(DatasetDescriptor("16.24", "normal", "常规", "patches/16.24/normal", "", False), ds_dir)

    allies = [PlayerLiveInfo("me", "拉克丝", "Lux", "ORDER", False, 10, 3, 2, 5, ("6655",))]
    enemies = [
        PlayerLiveInfo("e1", "亚托克斯", "Aatrox", "CHAOS", False, 11, 6, 2, 3, ("2517",)),
        PlayerLiveInfo("e2", "索拉卡", "Soraka", "CHAOS", False, 10, 1, 2, 10, ("6617",)),
        PlayerLiveInfo("e3", "弗拉基米尔", "Vladimir", "CHAOS", False, 11, 5, 2, 4, ()),
    ]
    # Without GW yet: 800G Oblivion Orb (3916) must outrank full Morello (3165)!
    _, recs = optimize_next_items(store, "99", ("6655",), my_gold=1600.0, selected_augments=[], allies=allies, enemies=enemies, limit=6)
    ids = [r.item_id for r in recs]
    assert "3916" in ids
    assert ids.index("3916") < (ids.index("3165") if "3165" in ids else 99)

    # Once player already holds 3916 (800G): core AP items outrank finishing Morello (3165)!
    _, recs_owned = optimize_next_items(store, "99", ("6655", "3916"), my_gold=2600.0, selected_augments=[], allies=allies, enemies=enemies, limit=6)
    assert recs_owned[0].item_id in ("4645", "3089")


def test_lobby_scout_last_match_readonly_and_active_fallback() -> None:
    from hex_helper.game.lobby_scout import (
        scout_active_or_last_match_readonly,
        scout_last_match_readonly,
    )

    class _FakeOutOfGameLcu:
        def get_gameflow_session(self):
            return None

        def get_current_summoner(self):
            return {"puuid": "me-1"}

        def get_match_history(self, puuid: str, count: int = 15):
            if puuid == "me-1":
                return [
                    {"gameId": 5001, "queueId": 2400, "gameCreation": 2000, "participants": [{"stats": {"win": True, "kills": 10, "deaths": 4, "assists": 12}}]},
                    {"gameId": 4999, "queueId": 2400, "gameCreation": 1000, "participants": [{"stats": {"win": True, "kills": 8, "deaths": 3, "assists": 10}}]},
                ]
            if puuid in ("e1", "e2"):
                # Share last game 5001 plus 2 earlier games (4800, 4801) -> genuine duo premade
                return [
                    {"gameId": 5001, "queueId": 2400, "gameCreation": 2000, "participants": [{"stats": {"win": False, "kills": 12, "deaths": 5, "assists": 8}}]},
                    {"gameId": 4801, "queueId": 2400, "gameCreation": 1800, "participants": [{"stats": {"win": True, "kills": 14, "deaths": 3, "assists": 10}}]},
                    {"gameId": 4800, "queueId": 2400, "gameCreation": 1500, "participants": [{"stats": {"win": True, "kills": 11, "deaths": 4, "assists": 9}}]},
                ]
            # e3 shares ONLY game 5001 and 1 extra game -> must NOT be falsely grouped with e1/e2
            return [
                {"gameId": 5001, "queueId": 2400, "gameCreation": 2000, "participants": [{"stats": {"win": False, "kills": 5, "deaths": 7, "assists": 8}}]},
                {"gameId": 4801, "queueId": 2400, "gameCreation": 1800, "participants": [{"stats": {"win": False, "kills": 4, "deaths": 6, "assists": 7}}]},
            ]

        def get_match_history_game_detail(self, game_id: int):
            assert game_id == 5001
            return {
                "gameId": 5001,
                "participantIdentities": [
                    {"participantId": 1, "player": {"puuid": "me-1", "gameName": "我方主力"}},
                    {"participantId": 2, "player": {"puuid": "a2", "gameName": "队友B"}},
                    {"participantId": 6, "player": {"puuid": "e1", "gameName": "敌方大腿"}},
                    {"participantId": 7, "player": {"puuid": "e2", "gameName": "敌方双排"}},
                    {"participantId": 8, "player": {"puuid": "e3", "gameName": "敌方路人"}},
                ],
                "participants": [
                    {"participantId": 1, "teamId": 200, "championId": 120},
                    {"participantId": 2, "teamId": 200, "championId": 236},
                    {"participantId": 6, "teamId": 100, "championId": 134},
                    {"participantId": 7, "teamId": 100, "championId": 55},
                    {"participantId": 8, "teamId": 100, "championId": 1},
                ],
            }

        def get_ranked_stats(self, puuid: str):
            tiers = {
                "me-1": {"queueMap": {"RANKED_SOLO_5x5": {"tier": "DIAMOND", "division": "II"}}},
                "e1": {"queueMap": {"RANKED_SOLO_5x5": {"tier": "MASTER", "division": "I"}}},
                "e2": {"queueMap": {"RANKED_SOLO_5x5": {"tier": "EMERALD", "division": "I"}}},
            }
            return tiers.get(puuid)

    lcu = _FakeOutOfGameLcu()
    snap = scout_last_match_readonly(lcu, store=None, pace_s=0.0)  # type: ignore[arg-type]
    assert snap is not None
    # Local player me-1 is on teamId=200 (CHAOS), so enemies are teamId=100 (ORDER)
    assert len(snap.my_team) == 2
    assert len(snap.enemy_team) == 3
    assert any(c.puuid == "me-1" for c in snap.my_team)
    e1 = next(c for c in snap.enemy_team if c.puuid == "e1")
    e2 = next(c for c in snap.enemy_team if c.puuid == "e2")
    e3 = next(c for c in snap.enemy_team if c.puuid == "e3")
    assert e1.hex_rating >= 2800
    assert e1.premade_group != "" and e1.premade_group == e2.premade_group
    # e3 only shared 1 game outside the reviewed match 5001 -> NOT grouped as premade
    assert e3.premade_group == ""

    snap2, source = scout_active_or_last_match_readonly(lcu, store=None, pace_s=0.0)  # type: ignore[arg-type]
    assert snap2 is not None
    assert source == "last_match"


def test_lookup_window_hidden_mmr_tab_and_settings_layout_940x610() -> None:
    from PySide6.QtWidgets import QApplication

    from hex_helper.config import AppConfig
    from hex_helper.game.lobby_scout import LobbyScoutSnapshot, PlayerScoutCard
    from hex_helper.ui.lookup_window import LookupWindow

    app = QApplication.instance() or QApplication([])
    refresh_calls: list[bool] = []
    lw = LookupWindow(
        cfg=AppConfig(),
        on_refresh_lobby_scout=lambda: refresh_calls.append(True),
    )
    try:
        assert len(lw.nav_btns) == 5
        assert lw.nav_btns[4].text() == "十人隐藏分"
        assert lw.pages.count() == 5

        # Switching to Tab 4 auto-triggers initial scout refresh once
        lw.resize(940, 610)
        lw._switch_page(4, force=True)
        lw._stop_page_fade_anim()
        lw.show()
        app.processEvents()
        assert len(refresh_calls) == 1
        assert lw.scout_refresh_btn.isEnabled() is False

        snap = LobbyScoutSnapshot(
            my_team=(
                PlayerScoutCard("a1", "我方一号", "120", "战争之影", "ORDER", 2600, "翡翠一", 0.60, 15, 3.8, "3连胜", "", False, False, False, 2560),
            ),
            enemy_team=(
                PlayerScoutCard("e1", "敌方大腿", "134", "暗黑元首", "CHAOS", 3100, "钻一", 0.73, 15, 4.9, "6连胜", "车队A", False, True, False, 2910),
                PlayerScoutCard("e2", "敌方路人", "55", "不祥之刃", "CHAOS", 0, "暂无评分", 0.0, 0, 0.0, "", "车队A", True, False, True, 2200),
            ),
            mvp_card=PlayerScoutCard("e1", "敌方大腿", "134", "暗黑元首", "CHAOS", 3100, "钻一", 0.73, 15, 4.9, "6连胜", "车队A", False, True, False, 2910),
            mvp_lead_gap=500,
            top_enemy_card=PlayerScoutCard("e1", "敌方大腿", "134", "暗黑元首", "CHAOS", 3100, "钻一", 0.73, 15, 4.9, "6连胜", "车队A", False, True, False, 2910),
            premade_notes=("敌方2人车队(暗黑元首+不祥之刃)",),
            degraded_count=1,
        )
        lw.set_lobby_scout(snap, source="last_match")
        app.processEvents()

        assert lw.scout_refresh_btn.isEnabled() is True
        assert "上局" in lw.scout_source_badge.text()
        assert lw.scout_enemy_avg_lbl.text() == "3100"
        assert lw.scout_ally_avg_lbl.text() == "2600"
        assert lw.scout_gap_lbl.text() == "-500"
        assert "暗黑元首" in lw.scout_insight_lbl.text()

        # Verify Tab 3 (Settings) has zero overlap between screen_recording_chk, drawer_build_recs_chk, and client_locale_combo at 940x610
        lw._switch_page(3, force=True)
        lw._stop_page_fade_anim()
        app.processEvents()
        g_rec = lw.screen_recording_chk.geometry()
        g_bdr = lw.drawer_build_recs_chk.geometry()
        g_loc = lw.client_locale_combo.geometry()
        assert not g_rec.intersects(g_bdr)
        assert not g_bdr.intersects(g_loc)
        assert lw.diag_text.height() >= 80
    finally:
        lw.close()
        app.processEvents()


def test_lobby_scout_performance_eval_tiers_tags_and_champ_select_allies() -> None:
    from hex_helper.game.lobby_scout import (
        scout_champ_select_allies_readonly,
        scout_lobby_readonly,
    )

    class _FakeEvalLcu:
        def get_current_summoner(self):
            return {"puuid": "p_god"}

        def get_champ_select_session(self):
            return {
                "myTeam": [
                    {"puuid": "p_god", "summonerName": "通天代玩家", "championId": 134},
                    {"summonerId": 999, "championId": 111},
                ]
            }

        def get_summoner_by_id(self, sid: int):
            if sid == 999:
                return {"puuid": "p_tilt", "gameName": "红温队友"}
            return None

        def get_gameflow_session(self):
            return {
                "gameData": {
                    "teamOne": [
                        {"puuid": "p_god", "summonerName": "通天代玩家", "championId": 134},
                        {"puuid": "p_tilt", "summonerName": "红温队友", "championId": 111},
                    ],
                    "teamTwo": [
                        {"puuid": "e_tank", "summonerName": "敌方前排", "championId": 53},
                    ],
                }
            }

        def get_ranked_stats(self, puuid: str):
            if puuid == "p_god":
                return {"queueMap": {"RANKED_SOLO_5x5": {"tier": "MASTER", "division": "I"}}}
            return {"queueMap": {"RANKED_SOLO_5x5": {"tier": "GOLD", "division": "III"}}}

        def get_match_history(self, puuid: str, count: int = 15):
            if puuid == "p_god":
                return [
                    {
                        "gameId": 9100 + i,
                        "queueId": 2400,
                        "gameDuration": 1200,
                        "gameCreation": 1_797_000_000_000 - i * 1_800_000,
                        "participants": [
                            {
                                "championId": 134,
                                "stats": {
                                    "win": True,
                                    "kills": 20,
                                    "deaths": 4,
                                    "assists": 22,
                                    "totalDamageDealtToChampions": 95000,
                                    "goldEarned": 22000,
                                    "pentaKills": 1 if i == 0 else 0,
                                },
                            }
                        ],
                    }
                    for i in range(6)
                ]
            if puuid == "p_tilt":
                return [
                    {
                        "gameId": 9200 + i,
                        "queueId": 2400,
                        "gameDuration": 1200,
                        "gameCreation": 1_797_000_000_000 - i * 1_800_000,
                        "participants": [
                            {
                                "championId": 111,
                                "stats": {
                                    "win": False,
                                    "kills": 2,
                                    "deaths": 14,
                                    "assists": 5,
                                    "totalDamageDealtToChampions": 12000,
                                    "goldEarned": 15000,
                                },
                            }
                        ],
                    }
                    for i in range(6)
                ]
            return [
                {
                    "gameId": 9300 + i,
                    "queueId": 2400,
                    "gameDuration": 1200,
                    "gameCreation": 1_797_000_000_000 - i * 1_800_000,
                    "participants": [
                        {
                            "championId": 53,
                            "stats": {
                                "win": i % 2 == 0,
                                "kills": 5,
                                "deaths": 7,
                                "assists": 24,
                                "totalDamageDealtToChampions": 22000,
                                "totalDamageTaken": 58000,
                                "damageSelfMitigated": 55000,
                                "goldEarned": 17000,
                            },
                        }
                    ],
                }
                for i in range(6)
            ]

    lcu = _FakeEvalLcu()
    cs_snap = scout_champ_select_allies_readonly(lcu, store=None, pace_s=0.0)  # type: ignore[arg-type]
    assert cs_snap is not None
    assert len(cs_snap.my_team) == 2
    assert len(cs_snap.enemy_team) == 0

    god = next(c for c in cs_snap.my_team if c.puuid == "p_god")
    tilt = next(c for c in cs_snap.my_team if c.puuid == "p_tilt")
    assert god.eval_tier == "通天代"
    assert god.perf_score >= 158
    assert "绝活" in god.eval_tags
    assert "五杀狂魔" in god.eval_tags
    assert god.avg_dpm >= 4500

    assert tilt.eval_tier in ("牛马", "下等马")
    assert tilt.perf_score < 85
    assert "红温警告" in tilt.eval_tags

    full = scout_lobby_readonly(lcu, store=None, pace_s=0.0)  # type: ignore[arg-type]
    assert full is not None
    tank = next(c for c in full.enemy_team if c.puuid == "e_tank")
    assert "铁血前排" in tank.eval_tags
    assert tank.eval_tier in ("中等马", "上等马")


def test_app_loading_scout_caches_and_reuses_snapshot_on_match_start() -> None:
    import time as _t
    from hex_helper.app import HexHelperController
    from hex_helper.config import AppConfig
    from hex_helper.game.lobby_scout import LobbyScoutSnapshot, PlayerScoutCard

    ctl = HexHelperController.__new__(HexHelperController)
    ctl.cfg = AppConfig()
    ctl._lobby_scout_match_key = ""
    ctl._lobby_scout = None
    ctl._lobby_scout_in_flight = False
    ready_calls: list[tuple[str, LobbyScoutSnapshot | None]] = []
    ctl._on_lobby_scout_ready = lambda mk, s: ready_calls.append((mk, s))

    cached_snap = LobbyScoutSnapshot(
        my_team=(PlayerScoutCard("a1", "我方", "120", "战争之影", "ORDER", 2400, "翡翠一", 0.6, 10, 3.5, "", "", False),),
        enemy_team=(PlayerScoutCard("e1", "敌方", "134", "暗黑元首", "CHAOS", 2600, "钻四", 0.6, 10, 4.0, "", "", False),),
        mvp_card=None,
        mvp_lead_gap=0,
        top_enemy_card=None,
        premade_notes=(),
        degraded_count=0,
    )
    ctl._pregame_lobby_scout = (_t.monotonic(), cached_snap)
    ctl._make_lobby_scout_lcu = lambda: (_ for _ in ()).throw(AssertionError("Should reuse cached loading scout!"))

    ctl._maybe_start_lobby_scout("match-123")
    assert len(ready_calls) == 1
    assert ready_calls[0] == ("match-123", cached_snap)
    assert ctl._pregame_lobby_scout is None


def test_top_dock_and_collapsed_click_through_for_edge_and_combo_overlays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtWidgets import QApplication

    from hex_helper.config import AppConfig
    from hex_helper.ui import augment_combo_overlay as combo_mod
    from hex_helper.ui import edge_drawer as drawer_mod
    from hex_helper.ui.augment_combo_overlay import AugmentComboOverlay
    from hex_helper.ui.edge_drawer import EdgeBuildDrawer

    app = QApplication.instance() or QApplication([])
    cfg = AppConfig()
    assert cfg.drawer_dock_position == "top"
    assert cfg.edge_pill_click_through is False
    assert cfg.auto_peek_on_death is True
    assert cfg.hotkeys.toggle_drawer == "Alt+B"

    drawer_shows: list[bool] = []
    combo_shows: list[bool] = []
    monkeypatch.setattr(
        drawer_mod,
        "show_no_activate",
        lambda w, click_through=False, **_kw: (drawer_shows.append(bool(click_through)), w.show()),
    )
    monkeypatch.setattr(
        combo_mod,
        "show_no_activate",
        lambda w, click_through=False, **_kw: (combo_shows.append(bool(click_through)), w.show()),
    )

    drawer = EdgeBuildDrawer(dock_position="top", pill_click_through=True)
    combo = AugmentComboOverlay(dock_position="top", pill_click_through=True)
    try:
        drawer.show_overlay()
        combo.show_overlay()
        app.processEvents()

        # Both collapsed top pills sit near y=4 in top empty zones and use click_through=True
        assert drawer.width() == EdgeBuildDrawer.TOP_PILL_W
        assert drawer.height() == EdgeBuildDrawer.TOP_PILL_H
        assert drawer.y() <= 16
        assert drawer_shows[-1] is True

        assert combo.width() == AugmentComboOverlay.TOP_PILL_W
        assert combo.height() == AugmentComboOverlay.TOP_PILL_H
        assert combo.y() <= 16
        assert combo_shows[-1] is True

        # Expanding disables click_through so user can interact; collapsing restores click_through=True
        drawer.set_expanded(True)
        app.processEvents()
        assert drawer_shows[-1] is False
        assert drawer.y() >= EdgeBuildDrawer.TOP_PILL_H

        drawer.set_expanded(False)
        app.processEvents()
        assert drawer_shows[-1] is True
        assert drawer.width() == EdgeBuildDrawer.TOP_PILL_W

        combo.set_expanded(True)
        app.processEvents()
        assert combo_shows[-1] is False
        combo.set_expanded(False)
        app.processEvents()
        assert combo_shows[-1] is True

        # Default clickable top pill: single left-click (no drag) expands both drawer and combo
        drawer.set_pill_click_through(False)
        combo.set_pill_click_through(False)
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        for w in (drawer, combo):
            assert not w.is_expanded
            press = QMouseEvent(
                QEvent.Type.MouseButtonPress,
                QPointF(16, 12),
                QPointF(16, 12),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            rel = QMouseEvent(
                QEvent.Type.MouseButtonRelease,
                QPointF(16, 12),
                QPointF(16, 12),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            )
            w.mousePressEvent(press)
            w.mouseReleaseEvent(rel)
            app.processEvents()
            assert w.is_expanded is True
    finally:
        drawer.close()
        combo.close()
        app.processEvents()


def test_v1610_load_config_migrates_legacy_f3_and_unclickable_pill(tmp_path: Path) -> None:
    import json
    from hex_helper.config import load_config

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "first_run_completed": True,
                "edge_pill_click_through": True,
                "hotkeys": {
                    "force_scan": "F2",
                    "toggle_drawer": "F3",
                    "toggle_all": "F4",
                    "call_coach": "F6",
                    "toggle_combo": "F7",
                },
            }
        ),
        encoding="utf-8",
    )
    migrated = load_config(cfg_path)
    assert migrated.edge_pill_click_through is False
    assert migrated.hotkeys.toggle_drawer == "Alt+B"
    assert migrated.hotkeys.force_scan == "F10"
    assert migrated.hotkeys.toggle_all == "Alt+H"
    assert "v1610_ux_pill_hotkey_migrated" in migrated.acknowledged_notices

    # Subsequent manual opt-in to click-through is preserved and not overwritten again
    migrated.edge_pill_click_through = True
    from hex_helper.config import save_config
    save_config(migrated, cfg_path)
    reloaded = load_config(cfg_path)
    assert reloaded.edge_pill_click_through is True


def test_local_elo_puzzle_snowball_cracks_hidden_history_and_merges_friend_bundle(tmp_path: Path) -> None:
    from hex_helper.aram_elo.local_puzzle_store import LocalEloPuzzleStore
    from hex_helper.game.lobby_scout import scout_lobby_readonly

    puuids_team1 = ["puuid_me", "puuid_hidden", "puuid_a3", "puuid_a4", "puuid_a5"]
    puuids_team2 = ["puuid_public", "puuid_e2", "puuid_e3", "puuid_e4", "puuid_e5"]

    def _make_game(gid: int, t1_win: bool) -> dict:
        idents = []
        parts = []
        for idx, p in enumerate(puuids_team1 + puuids_team2, start=1):
            tid = 100 if idx <= 5 else 200
            won = t1_win if tid == 100 else (not t1_win)
            idents.append({"participantId": idx, "player": {"puuid": p, "gameName": f"P{idx}"}})
            parts.append(
                {
                    "participantId": idx,
                    "teamId": tid,
                    "championId": 100 + idx,
                    "stats": {
                        "win": won,
                        "kills": 10 if won else 4,
                        "deaths": 4 if won else 9,
                        "assists": 14,
                        "totalDamageDealtToChampions": 32000,
                        "goldEarned": 13000,
                    },
                }
            )
        return {
            "gameId": gid,
            "platformId": "HN1",
            "queueId": 2400,
            "gameMode": "KIWI",
            "gameVersion": "26.24.1",
            "gameDuration": 900,
            "gameCreation": 1_760_000_000_000 + gid * 1000,
            "participantIdentities": idents,
            "participants": parts,
        }

    games_by_id = {
        7001: _make_game(7001, True),
        7002: _make_game(7002, True),
        7003: _make_game(7003, False),
    }

    class _FakeSource:
        def resolve_riot_id(self, game_name: str, tag_line: str):
            return None

        def fetch_player_matches(self, puuid: str, *, beg_index: int = 0, end_index: int = 19):
            if puuid == "puuid_hidden":
                return []  # Hidden history!
            return list(games_by_id.values())

        def fetch_game_detail(self, game_id: int):
            return games_by_id.get(game_id)

        def fetch_game_timeline(self, game_id: int):
            return None

    store_a = LocalEloPuzzleStore(base_dir=tmp_path / "store_a", min_games_for_lookup=2)
    added, summary = store_a.run_snowball_crawl(
        source_override=_FakeSource(),
        seed_puuid_override="puuid_me",
        max_players=15,
        max_matches=10,
        max_depth=2,
    )
    assert added == 3
    assert summary.matches_count == 3
    assert summary.rated_players == 10

    # Zero-PII check: raw PUUID strings must never be written to disk
    raw_matches_txt = store_a.matches_path.read_text(encoding="utf-8")
    raw_ratings_txt = store_a.ratings_path.read_text(encoding="utf-8")
    assert "puuid_hidden" not in raw_matches_txt
    assert "puuid_hidden" not in raw_ratings_txt
    assert "puuid_me" not in raw_matches_txt

    # Export and merge into a friend's store cleanly (idempotent dedup)
    bundle = tmp_path / "friend_share.jsonl"
    assert store_a.export_matches_jsonl(bundle) == 3
    store_b = LocalEloPuzzleStore(base_dir=tmp_path / "store_b", min_games_for_lookup=2)
    merged_first, sum_b = store_b.merge_matches_jsonl(bundle)
    assert merged_first == 3
    assert sum_b.matches_count == 3
    merged_second, _ = store_b.merge_matches_jsonl(bundle)
    assert merged_second == 0

    # LobbyScout cracks puuid_hidden using friend-merged puzzle store while keeping public high-elo player intact
    public_hist = [_make_game(8000 + i, True) for i in range(5)]

    class _FakeLcu:
        def get_gameflow_session(self):
            return {
                "gameData": {
                    "teamOne": [
                        {"puuid": "puuid_me", "summonerName": "Me", "championId": 101},
                        {"puuid": "puuid_hidden", "summonerName": "ShadowPlayer", "championId": 102},
                    ],
                    "teamTwo": [
                        {"puuid": "puuid_public", "summonerName": "PublicMaster", "championId": 106},
                    ],
                }
            }

        def get_ranked_stats(self, puuid: str):
            if puuid == "puuid_public":
                return {"queueMap": {"RANKED_SOLO_5x5": {"tier": "MASTER", "division": "I", "leaguePoints": 200}}}
            return {}

        def get_match_history(self, puuid: str, count: int = 15):
            if puuid == "puuid_hidden":
                return []  # Hidden history!
            return public_hist

    snap = scout_lobby_readonly(
        _FakeLcu(),
        None,
        my_puuid="puuid_me",
        pace_s=0.0,
        elo_lookup=store_b.to_elo_lookup(),
    )
    assert snap is not None
    hidden_card = next(c for c in snap.my_team if c.puuid == "puuid_hidden")
    public_card = snap.enemy_team[0]

    assert hidden_card.hidden_history is True
    assert hidden_card.is_unrated is False
    assert hidden_card.hex_rating >= 1800
    assert hidden_card.aram_games == 3
    assert any(t.startswith("拼图3场") for t in hidden_card.eval_tags)
    assert hidden_card.eval_tier != ""

    # Public Master player with 5 visible games must NOT be downgraded to small-sample puzzle score (~2000)
    assert public_card.hex_rating >= 2900
    assert not any(t.startswith("拼图") for t in public_card.eval_tags)


def test_lookup_window_puzzle_toolbar_updates_and_renders_cracked_tag() -> None:
    from PySide6.QtWidgets import QApplication, QLabel
    from hex_helper.aram_elo.local_puzzle_store import LocalPuzzleSummary
    from hex_helper.game.lobby_scout import LobbyScoutSnapshot, PlayerScoutCard
    from hex_helper.ui.lookup_window import LookupWindow

    app = QApplication.instance() or QApplication([])
    toggled: list[str] = []
    lw = LookupWindow(
        AppConfig(),
        on_toggle_snowball_crawl=lambda: toggled.append("snowball"),
    )
    try:
        lw.set_puzzle_summary(
            LocalPuzzleSummary(matches_count=42, players_total=168, rated_players=95, relation_edges=19),
            status_note="本次新增 12 局",
        )
        assert "42 局" in lw.scout_puzzle_lbl.text()
        assert "19 对开黑关系" in lw.scout_puzzle_lbl.text()
        assert "95 人已出分" in lw.scout_puzzle_lbl.text()
        assert "本次新增 12 局" in lw.scout_puzzle_lbl.text()

        lw.set_puzzle_crawling(True, "关系网查隐藏中...")
        assert lw.scout_snowball_btn.text() == "停止查询"
        assert "关系网查隐藏" in lw.scout_puzzle_lbl.text()
        lw.set_puzzle_crawling(False)
        assert lw.scout_snowball_btn.text() == "关系网查隐藏"

        lw.scout_snowball_btn.click()
        assert toggled == ["snowball"]

        cracked = PlayerScoutCard(
            puuid="p_hid",
            summoner_name="藏分高手",
            champion_id="238",
            champion_name="影流之主",
            team="CHAOS",
            hex_rating=2420,
            rank_label="未定级",
            aram_wr=0.67,
            aram_games=3,
            kda=0.0,
            streak_tag="",
            premade_group="车队A",
            hidden_history=True,
            is_unrated=False,
            eval_tier="上等马",
            eval_tags=("拼图3场", "熟人3局"),
            relation_buddies=2,
            relation_note="曾与你同局3场（同队2场胜率100%）",
        )
        snap = LobbyScoutSnapshot(
            my_team=(),
            enemy_team=(cracked,),
            mvp_card=cracked,
            mvp_lead_gap=0,
            top_enemy_card=cracked,
            premade_notes=(),
            degraded_count=1,
        )
        lw.set_lobby_scout(snap, source="live")
        app.processEvents()
        labels = [lbl.text() for lbl in lw.scout_container.findChildren(QLabel)]
        assert any("已破隐藏" in t for t in labels)
        assert any("拼图3场" in t for t in labels)
        assert any("熟人3局" in t for t in labels)
        assert not any("KDA 0.0" in t for t in labels)
    finally:
        lw.close()
        lw.deleteLater()
        app.processEvents()


def test_relation_network_passive_record_hidden_premade_and_429_circuit_breaker(tmp_path: Path) -> None:
    import httpx
    from hex_helper.aram_elo.local_puzzle_store import LocalEloPuzzleStore
    from hex_helper.aram_elo.seed_crawler import LcuMatchHistoryAdapter
    from hex_helper.game.lobby_scout import scout_lobby_readonly

    # 1. Verify HTTP 429 hard circuit breaker (0 retries + immediate short-circuit on next call)
    calls = {"n": 0}

    def _handler(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429, json={"message": "Rate limit exceeded"})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="https://127.0.0.1:9999")
    adapter = LcuMatchHistoryAdapter(
        http_client=client, min_interval_s=0.0, jitter_s=0.0, stop_on_429=True, max_transient_retries=2
    )
    assert adapter.fetch_player_matches("p1") == []
    assert adapter.rate_limited is True
    assert calls["n"] == 1
    # Subsequent call must short-circuit without sending any HTTP request
    assert adapter.fetch_game_detail(12345) is None
    assert calls["n"] == 1

    # 2. Passive zero-extra-request recording builds co-play Relationship Graph (zero raw PUUID on disk)
    team1 = ["puuid_me", "puuid_hid_duo", "puuid_pub_buddy", "puuid_a4", "puuid_a5"]
    team2 = ["puuid_e1", "puuid_e2", "puuid_e3", "puuid_e4", "puuid_e5"]

    def _mk_detail(gid: int) -> dict:
        idents, parts = [], []
        for idx, p in enumerate(team1 + team2, start=1):
            tid = 100 if idx <= 5 else 200
            idents.append({"participantId": idx, "player": {"puuid": p, "gameName": f"G{idx}"}})
            parts.append(
                {
                    "participantId": idx,
                    "teamId": tid,
                    "championId": 100 + idx,
                    "stats": {"win": tid == 100, "kills": 8, "deaths": 4, "assists": 12},
                }
            )
        return {
            "gameId": gid,
            "platformId": "HN1",
            "queueId": 2400,
            "gameMode": "KIWI",
            "gameVersion": "26.24.1",
            "gameDuration": 860,
            "gameCreation": 1_760_100_000_000 + gid * 1000,
            "participantIdentities": idents,
            "participants": parts,
        }

    store = LocalEloPuzzleStore(base_dir=tmp_path / "rel_store", min_games_for_lookup=2)
    added1, _ = store.record_lcu_game_detail(_mk_detail(9001))
    added2, summary = store.record_lcu_game_detail(_mk_detail(9002))
    added_dup, _ = store.record_lcu_game_detail(_mk_detail(9002))
    assert added1 is True
    assert added2 is True
    assert added_dup is False
    assert summary.matches_count == 2
    assert summary.relation_edges >= 20  # C(5,2)*2 = 20 same-team pairs across both teams

    # Zero raw PUUID in relations.json
    rel_disk = store.relations_path.read_text(encoding="utf-8")
    assert "puuid_hid_duo" not in rel_disk
    assert "puuid_pub_buddy" not in rel_disk

    # Buddy-first priority lookup resolves public buddy for hidden player from session bridge
    buddies = store.resolve_priority_buddy_puuids(["puuid_hid_duo"], candidate_public_puuids=["puuid_e1"])
    assert "puuid_pub_buddy" in buddies

    # 3. LobbyScout catches HIDDEN-HISTORY premade duo & familiar face tag via relation_lookup with 0 extra HTTP!
    class _FakeLcu:
        def get_gameflow_session(self):
            return {
                "gameData": {
                    "teamOne": [
                        {"puuid": "puuid_me", "summonerName": "Me", "championId": 101},
                        {"puuid": "puuid_hid_duo", "summonerName": "HiddenDuo", "championId": 102},
                        {"puuid": "puuid_pub_buddy", "summonerName": "PublicBuddy", "championId": 103},
                    ],
                    "teamTwo": [
                        {"puuid": "puuid_e1", "summonerName": "Rival", "championId": 106},
                    ],
                }
            }

        def get_ranked_stats(self, _puuid: str):
            return {}

        def get_match_history(self, _puuid: str, count: int = 15):
            return []  # Even if ALL match histories are hidden/empty, relation graph catches premade!

    snap = scout_lobby_readonly(
        _FakeLcu(),
        None,
        my_puuid="puuid_me",
        pace_s=0.0,
        elo_lookup=store.to_elo_lookup(),
        relation_lookup=store.to_relation_lookup(),
    )
    assert snap is not None
    hid_card = next(c for c in snap.my_team if c.puuid == "puuid_hid_duo")
    buddy_card = next(c for c in snap.my_team if c.puuid == "puuid_pub_buddy")
    assert hid_card.premade_group != ""
    assert hid_card.premade_group == buddy_card.premade_group
    assert hid_card.relation_buddies >= 1
    assert "历史同队2局" in hid_card.relation_note
    assert any(t.startswith("熟人2局") or t.startswith("拼图2场") for t in hid_card.eval_tags)
