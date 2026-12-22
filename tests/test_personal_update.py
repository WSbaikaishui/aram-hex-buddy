"""Personal release transport, overlay preferences and restart guard."""
import hashlib
import shutil
import threading
from types import SimpleNamespace
import zipfile

import httpx
import pytest

from hex_helper import app
from hex_helper.cloud import updater as up
from hex_helper.config import AppConfig, load_config, save_config
from hex_helper.game.lcu_client import parse_champ_select_session
from hex_helper.setup.preflight import fullscreen_hint
from hex_helper.ui.augment_overlay import AugmentBadgeRenderItem, prioritize_cards


def manifest():
    v = "1.10.0-personal"
    meta = {"size": 4, "sha256": hashlib.sha256(b"good").hexdigest()}
    return {"version": v, "changelog": "新版", "artifacts": {
        "portable_zip": dict(meta, name=f"HexHelper_v{v}_win64_portable.zip"),
        "setup_exe": dict(meta, name=f"HexHelper_Setup_v{v}_win64.exe"),
    }}


def test_personal_version_and_manifest():
    data = manifest()
    info = up.parse_personal_manifest(data, "v1.9.9-personal")
    assert info.personal and info.update_available and not info.force_update
    assert info.download_url.endswith("_portable.zip")
    assert not up.parse_personal_manifest(data, "1.10.0").update_available
    assert not up.parse_personal_manifest(data, "2.0.0").update_available
    with pytest.raises(ValueError):
        up.personal_version("1.6.8-rc")
    for key, value in (("size", 0), ("sha256", "abc"), ("name", "../bad.zip")):
        data = manifest()
        data["artifacts"]["portable_zip"][key] = value
        with pytest.raises(up.UpdateVerificationError):
            up.parse_personal_manifest(data, "1.0.0")


def mock_routes(monkeypatch, handler):
    client = httpx.Client
    calls = []

    def factory(**kwargs):
        calls.append(kwargs["trust_env"])
        return client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(up.httpx, "Client", factory)
    return calls


def test_manifest_mirrors_must_agree(monkeypatch):
    data = manifest()

    def handler(req):
        if req.url.host == "github.com":
            return httpx.Response(429)
        return httpx.Response(200, json=data if req.url.host == "ghfast.top" else manifest())

    calls = mock_routes(monkeypatch, handler)
    assert up.check_personal_update("1.6.6").update_available
    assert calls == [False, True, True, True]
    data["artifacts"]["portable_zip"]["sha256"] = "0" * 64
    with pytest.raises(up.UpdateError):
        up.check_personal_update("1.6.6")


@pytest.mark.parametrize("success", [False, True])
def test_verified_fallback(monkeypatch, tmp_path, success):
    def handler(req):
        valid = req.url.host == "gh-proxy.com" and success
        return httpx.Response(200, content=b"good" if valid else b"evil",
                              headers={"content-disposition": "attachment; filename=bad.exe"})

    calls = mock_routes(monkeypatch, handler)
    info = up.parse_personal_manifest(manifest(), "1.0.0")
    if success:
        result = up.download_and_verify_update(info, tmp_path)
        assert result.suffix == ".zip" and result.read_bytes() == b"good"
        assert calls == [False, True]
    else:
        with pytest.raises(up.UpdateVerificationError):
            up.download_and_verify_update(info, tmp_path)
        assert not list(tmp_path.iterdir())


def test_personal_stage_only_replaces_program(tmp_path):
    archive = tmp_path / "app.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for name in ("HexHelper.exe", "_internal/lib", "config.json", "records/db"):
            z.writestr(name, "sample")
    stage = up.prepare_update_zip(archive, personal=True)
    try:
        assert {p.name for p in stage.iterdir()} == {"HexHelper.exe", "_internal"}
    finally:
        shutil.rmtree(stage)


def test_personal_clean_defaults_and_highlight(tmp_path):
    cfg = AppConfig()
    assert cfg.clean_overlay_mode and cfg.picker_recognition_enabled
    cfg.clean_overlay_mode = cfg.picker_recognition_enabled = False
    path = tmp_path / "config.json"
    save_config(cfg, path)
    assert not load_config(path).clean_overlay_mode
    assert not load_config(path).picker_recognition_enabled
    cards = [AugmentBadgeRenderItem(i, SimpleNamespace(tier="S+"), (0, 0, 1, 1),
                                    is_best=True, ai_recommended=i == 1) for i in range(3)]
    assert [c.is_best for c in prioritize_cards(cards)] == [False, True, False]


def test_side_and_fullscreen(tmp_path):
    for team, side in ((1, "蓝方"), (200, "红方"), (0, "")):
        state = parse_champ_select_session({"localPlayerCellId": 0, "myTeam": [{"cellId": 0, "team": team}]})
        assert state.team_side == side
    cfg = tmp_path / "Config" / "game.cfg"
    cfg.parent.mkdir()
    cfg.write_text("[General]\nWindowMode=0")
    assert "无边框" in fullscreen_hint(str(tmp_path))
    cfg.write_text("[General]\nWindowMode=2")
    assert not fullscreen_hint(str(tmp_path))


def test_restart_waits_for_both_state_and_lcu(monkeypatch, tmp_path):
    ctl = object.__new__(app.HexHelperController)
    ctl._stop_event = threading.Event()
    ctl.sm = SimpleNamespace(state=app.GameState.IDLE)
    ctl._personal_stage = tmp_path
    ctl._last_lcu_phase = "Lobby"
    ctl._resolve_app_dir = lambda: tmp_path
    events = []
    ctl.shutdown = lambda: events.append("shutdown")
    ctl._personal_notice = lambda text: None
    monkeypatch.setattr(app, "find_game_window", lambda: None)
    monkeypatch.setattr(app, "QTimer", SimpleNamespace(singleShot=lambda *args: events.append("wait")))
    monkeypatch.setattr(app, "launch_staged_update", lambda *a, **kw: events.append("launch"))
    for phase in ("ChampSelect", "GameStart", "InProgress", "Reconnect"):
        ctl._finish_personal_restart(phase)
    ctl.sm.state = app.GameState.IN_GAME
    ctl._finish_personal_restart("Lobby")
    assert events == ["wait"] * 5
    ctl.sm.state = app.GameState.IDLE
    ctl._finish_personal_restart("EndOfGame")
    ctl._finish_personal_restart("Lobby")
    assert events[5:] == ["launch", "shutdown"]


def test_silent_personal_check_only_updates_actions(monkeypatch):
    from PySide6.QtWidgets import QApplication, QPushButton
    from hex_helper.ui.lookup_window import LookupWindow

    qt = QApplication.instance() or QApplication([])
    win = LookupWindow(AppConfig())
    ctl = object.__new__(app.HexHelperController)
    ctl._stop_event = threading.Event()
    ctl._update_check_manual_pending = False
    ctl._update_prompt_open = False
    ctl._deferred_update_info = None
    ctl._dismissed_optional_version = ""
    ctl._last_lcu_phase = "Lobby"
    ctl.sm = SimpleNamespace(state=app.GameState.IDLE)
    ctl.lookup_window = win
    notices = []
    prompted = []
    ctl._tray_upgrade = SimpleNamespace(setText=notices.append)
    ctl._prompt_update_dialog = lambda info: prompted.append(info.latest_version)
    try:
        win.resize(940, 610)
        win.show()
        win._switch_page(3, force=True)
        info = up.parse_personal_manifest(manifest(), "1.6.7")

        # 1. Idle background check pops up update dialog once and updates action buttons
        ctl._on_update_check_result(info, silent=True)
        qt.processEvents()
        assert prompted == ["1.10.0-personal"]
        assert "一键升级" in win.update_action.text() and "1.10.0" in win.update_action.text()
        assert notices and "一键升级" in notices[0]

        # 2. If user dismissed that version, subsequent silent checks do not nag again
        ctl._dismissed_optional_version = "1.10.0-personal"
        ctl._on_update_check_result(info, silent=True)
        assert prompted == ["1.10.0-personal"]

        # 3. Mid-match silent check defers popup until match ends (never interrupts gameplay)
        ctl._dismissed_optional_version = ""
        ctl.sm.state = app.GameState.IN_GAME
        ctl._on_update_check_result(info, silent=True)
        assert prompted == ["1.10.0-personal"]
        assert ctl._deferred_update_info is info
        ctl.sm.state = app.GameState.IDLE
        ctl._flush_deferred_update()
        assert prompted == ["1.10.0-personal", "1.10.0-personal"]

        assert win.clean_chk.isVisible() and not win.cal_btn.isVisible()
        next(b for b in win.findChildren(QPushButton) if b.text().startswith("进阶设置")).click()
        qt.processEvents()
        assert win.cal_btn.isVisible() and win.open_hotkeys_btn.isVisible()
    finally:
        win.close()


def test_clean_pill_is_lazy_and_resets():
    from PySide6.QtWidgets import QApplication
    from hex_helper.ui.augment_combo_overlay import AugmentComboOverlay

    qt = QApplication.instance() or QApplication([])
    overlay = AugmentComboOverlay()
    for kind, label in (("jackpot", "联动"), ("conflict", "冲突"), ("neutral", "常规")):
        overlay.enter_picker_mode(SimpleNamespace(cards=[SimpleNamespace(verdict=kind)]), auto_expand=False)
        assert not overlay.is_expanded and overlay.top_pill_lbl.text() == label
        assert overlay.pill_tag_lbl.text() == label
    overlay.exit_picker_mode()
    assert overlay.top_pill_lbl.text() == "联动"
    overlay.close()
    qt.processEvents()


def test_build_manifest_matches_real_portable_archive(tmp_path, monkeypatch):
    import importlib.util
    import json
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "scripts" / "build_windows_release.py"
    spec = importlib.util.spec_from_file_location("personal_test_builder", script)
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    original = builder.EDITION_FILE.read_bytes()
    dist = tmp_path / "dist"
    dist.mkdir()
    builder.ROOT = tmp_path
    builder.EDITION_FILE = tmp_path / "edition.py"
    builder.EDITION_FILE.write_bytes(original)
    builder.DIST_DIR = dist
    builder.PAYLOAD_ZIP = tmp_path / "payload.zip"
    builder.stage_bundled_seed = lambda *_: (0, 0)

    def freeze(cmd, **kwargs):
        assert 'APP_VERSION = "1.10.0-personal"' in builder.EDITION_FILE.read_text(encoding="utf-8")
        if cmd[-1].endswith("installer.spec"):
            (dist / "HexHelper_Setup_v1.10.0-personal_win64.exe").write_bytes(b"setup")
        else:
            folder = dist / "HexHelper"
            (folder / "_internal").mkdir(parents=True)
            (folder / "HexHelper.exe").write_bytes(b"app")
            (folder / "_internal" / "lib").write_bytes(b"runtime")

    monkeypatch.setattr(builder.subprocess, "run", freeze)
    monkeypatch.setenv("HEX_RELEASE_NOTES", "本次更新")
    builder.main(["--edition", "dev", "--version", "1.10.0-personal", "--build-setup-exe"])
    data = json.loads((dist / "update-manifest.json").read_text(encoding="utf-8"))
    info = up.parse_personal_manifest(data, "1.9.0")
    assert info.changelog == "本次更新" and info.update_available
    for asset in data["artifacts"].values():
        content = (dist / asset["name"]).read_bytes()
        assert asset["size"] == len(content) and asset["sha256"] == hashlib.sha256(content).hexdigest()
    assert builder.EDITION_FILE.read_bytes() == original
