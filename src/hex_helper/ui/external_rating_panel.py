"""Embedded official web-page hidden MMR viewer (AramHex / ARAMKit / Hexdata) for LookupWindow & in-game overlay.

Strictly loads each platform's own public shareable URL inside a visible QWebEngineView
(or gracefully falls back to opening the system browser when QtWebEngine is unavailable or
running under QT_QPA_PLATFORM=offscreen). Never bypasses login, CAPTCHA, Turnstile, or PoW.
"""

from __future__ import annotations

import logging
import os
import time
import webbrowser
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote

from PySide6.QtCore import QPoint, QRect, Qt, QUrl
from PySide6.QtGui import QColor, QGuiApplication, QMouseEvent, QScreen
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from hex_helper.config import get_app_data_dir
from hex_helper.ui.win32_window import apply_capture_exclusion, clamp_to_screen_rect, show_no_activate

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RatingProviderSpec:
    key: str
    label: str
    short_label: str
    base_url: str
    hint: str
    supports_direct_id: bool = True


RATING_PROVIDERS: tuple[RatingProviderSpec, ...] = (
    RatingProviderSpec(
        key="aramhex",
        label="AramHex（免登录直出）",
        short_label="AramHex",
        base_url="https://aramhex.com/rank/",
        hint="免登录 · 自动带入游戏名#编号直接加载本区隐藏分与排名",
        supports_direct_id=True,
    ),
    RatingProviderSpec(
        key="aramkit",
        label="ARAMKit（免登录直出）",
        short_label="ARAMKit",
        base_url="https://aramkit.cn/zh-CN/rating",
        hint="免登录 · 自动带入游戏名#编号加载隐藏分、表现分与近期对局",
        supports_direct_id=True,
    ),
    RatingProviderSpec(
        key="hexdata",
        label="Hexdata（海斗查分）",
        short_label="Hexdata",
        base_url="https://hexdata.com.cn/matchmaking-position",
        hint="需在下方登录免费账号（登录态自动记住），带组队修正与海斗位次",
        supports_direct_id=False,
    ),
)

_PROVIDER_BY_KEY: dict[str, RatingProviderSpec] = {p.key: p for p in RATING_PROVIDERS}
DEFAULT_RATING_PROVIDER = "aramhex"
VALID_RATING_PROVIDERS: frozenset[str] = frozenset(_PROVIDER_BY_KEY.keys())

# Shared persistent QWebEngineProfile prevents Chromium SQLite storage lock conflicts across panels
_SHARED_RATING_PROFILE: Any = None


def _get_shared_rating_profile() -> Any:
    global _SHARED_RATING_PROFILE
    if _SHARED_RATING_PROFILE is not None:
        return _SHARED_RATING_PROFILE
    from PySide6.QtWebEngineCore import QWebEngineProfile

    profile_dir = get_app_data_dir() / "web_profile"
    cache_dir = profile_dir / "cache"
    storage_dir = profile_dir / "storage"
    cache_dir.mkdir(parents=True, exist_ok=True)
    storage_dir.mkdir(parents=True, exist_ok=True)

    profile = QWebEngineProfile("HexHelperRating")
    profile.setPersistentStoragePath(str(storage_dir))
    profile.setCachePath(str(cache_dir))
    profile.setPersistentCookiesPolicy(
        QWebEngineProfile.PersistentCookiesPolicy.AllowPersistentCookies
    )
    _SHARED_RATING_PROFILE = profile
    return profile


def shutdown_shared_rating_profile() -> None:
    """Release the shared QWebEngineProfile after all views and pages have been destroyed."""
    global _SHARED_RATING_PROFILE
    prof = _SHARED_RATING_PROFILE
    _SHARED_RATING_PROFILE = None
    if prof is not None:
        try:
            prof.deleteLater()
        except Exception:
            pass


def normalize_provider_key(provider_key: str | None) -> str:
    norm = str(provider_key or "").strip().lower()
    return norm if norm in _PROVIDER_BY_KEY else DEFAULT_RATING_PROVIDER


def normalize_riot_id(raw: str | None) -> tuple[str, str, str]:
    """Parse 'GameName#TagLine' (supporting full-width '＃') into (canonical_id, game_name, tag_line)."""
    text = str(raw or "").strip().replace("＃", "#")
    if not text:
        return "", "", ""
    if "#" not in text:
        clean_name = text.strip()
        return clean_name, clean_name, ""
    left, right = text.split("#", 1)
    game_name = left.strip()
    tag_line = right.strip().lstrip("#").strip()
    if game_name and tag_line:
        return f"{game_name}#{tag_line}", game_name, tag_line
    if game_name:
        return game_name, game_name, ""
    return "", "", ""


def build_rating_url(provider_key: str | None, riot_id: str | None = "") -> str:
    """Construct the official public shareable URL for the selected rating provider."""
    key = normalize_provider_key(provider_key)
    spec = _PROVIDER_BY_KEY[key]
    canonical, game_name, tag_line = normalize_riot_id(riot_id)
    if key == "aramhex":
        if game_name and tag_line:
            return f"{spec.base_url}#{quote(canonical, safe='')}"
        return spec.base_url
    if key == "aramkit":
        if game_name and tag_line:
            return (
                f"{spec.base_url}?gameName={quote(game_name, safe='')}"
                f"&tagLine={quote(tag_line, safe='')}"
            )
        return spec.base_url
    return spec.base_url


def is_webengine_supported() -> bool:
    """Return True iff QtWebEngineWidgets can be safely instantiated in the current runtime."""
    qpa = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()
    if qpa in ("offscreen", "minimal", "minimalegl"):
        return False
    if os.environ.get("HEX_DISABLE_WEBENGINE", "").strip().lower() in ("1", "true", "yes"):
        return False
    try:
        import PySide6.QtWebEngineWidgets  # noqa: F401
        import PySide6.QtWebEngineCore  # noqa: F401
    except Exception:
        return False
    return True


def _make_webengine_page_cls() -> type[Any] | None:
    try:
        from PySide6.QtWebEngineCore import QWebEnginePage
    except Exception:
        return None

    class _RatingWebPage(QWebEnginePage):
        """Route target=_blank links inside the same view cleanly."""

        def createWindow(self, _win_type):  # noqa: N802
            return self

    return _RatingWebPage


class EmbeddedRatingPanel(QWidget):
    """Self-contained embedded web rating viewer with direct auto-load and fallback."""

    def __init__(
        self,
        *,
        initial_provider: str = DEFAULT_RATING_PROVIDER,
        initial_riot_id: str = "",
        compact: bool = False,
        on_prefs_changed: Callable[[str, str], None] | None = None,
        on_user_interacted: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._compact: bool = bool(compact)
        self._provider: str = normalize_provider_key(initial_provider)
        canonical_init, _, _ = normalize_riot_id(initial_riot_id)
        self._current_self_riot_id: str = ""
        self._active_riot_id: str = canonical_init
        self._on_prefs_changed = on_prefs_changed
        self._on_user_interacted = on_user_interacted
        self._loaded_once: bool = False
        self._last_loaded_url: str = ""
        self._pending_nav_url: str = ""
        self._user_manually_queried: bool = False
        self._cleaned_up: bool = False

        self._web_page: Any = None
        self._web_view: Any = None
        self._provider_btns: dict[str, QPushButton] = {}
        self._quick_player_buttons: list[QPushButton] = []

        self._build_ui()

    @property
    def active_provider(self) -> str:
        return self._provider

    @property
    def active_riot_id(self) -> str:
        return self._active_riot_id

    @property
    def last_loaded_url(self) -> str:
        return self._last_loaded_url

    @property
    def has_live_webengine(self) -> bool:
        return self._web_view is not None

    def _notify_user_interacted(self) -> None:
        if self._on_user_interacted is not None:
            try:
                self._on_user_interacted()
            except Exception:
                pass

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(5 if self._compact else 6)

        # 1. Compact Toolbar (Provider Switcher + Riot ID Input + Actions)
        bar = QFrame()
        bar.setStyleSheet(
            "QFrame { background-color: rgba(15, 23, 42, 234); "
            "border: 1px solid rgba(45, 212, 191, 58); border-radius: 8px; }"
        )
        bl = QVBoxLayout(bar)
        bl.setContentsMargins(8 if self._compact else 10, 5 if self._compact else 7, 8 if self._compact else 10, 5 if self._compact else 7)
        bl.setSpacing(5 if self._compact else 6)

        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(5 if self._compact else 6)

        if not self._compact:
            src_cap = QLabel("查分源")
            src_cap.setStyleSheet("border: none; background: transparent; color: #94A3B8; font-size: 11px; font-weight: bold;")
            row1.addWidget(src_cap)

        for spec in RATING_PROVIDERS:
            btn = QPushButton(spec.short_label if self._compact else spec.label)
            btn.setCheckable(True)
            btn.setChecked(spec.key == self._provider)
            btn.setFixedHeight(23 if self._compact else 25)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(spec.hint)
            btn.clicked.connect(lambda _checked=False, k=spec.key: self._on_provider_clicked(k))
            self._provider_btns[spec.key] = btn
            row1.addWidget(btn)

        row1.addStretch(1)

        self.status_lbl = QLabel("打开即自动加载")
        self.status_lbl.setStyleSheet("border: none; background: transparent; color: #5EEAD4; font-size: 11px;")
        row1.addWidget(self.status_lbl)
        bl.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(5 if self._compact else 6)

        self.id_edit = QLineEdit()
        self.id_edit.setPlaceholderText(
            "游戏名#编号（连上游戏自动填入）"
            if self._compact
            else "输入 游戏名#编号（如 提莫#12345），连上游戏后会自动填入你的账号"
        )
        self.id_edit.setFixedHeight(26 if self._compact else 28)
        self.id_edit.setText(self._active_riot_id)
        self.id_edit.returnPressed.connect(self._on_submit_id)
        row2.addWidget(self.id_edit, 1)

        btn_h = 26 if self._compact else 28
        _btn_qss = (
            "QPushButton { background-color: rgba(30, 41, 59, 230); "
            "border: 1px solid rgba(148, 163, 184, 72); border-radius: 6px; "
            "padding: 2px 8px; color: #E2E8F0; font-size: 11px; }"
            "QPushButton:hover { background-color: rgba(51, 65, 85, 240); border-color: #2DD4BF; color: #FFFFFF; }"
            "QPushButton:disabled { color: #64748B; border-color: rgba(148, 163, 184, 28); }"
        )
        _primary_qss = (
            "QPushButton { background-color: rgba(13, 148, 136, 72); "
            "border: 1px solid rgba(45, 212, 191, 165); border-radius: 6px; "
            "padding: 2px 10px; color: #CCFBF1; font-size: 11px; font-weight: bold; }"
            "QPushButton:hover { background-color: rgba(20, 184, 166, 115); color: #FFFFFF; }"
        )

        self.query_btn = QPushButton("查分")
        self.query_btn.setFixedHeight(btn_h)
        self.query_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.query_btn.setStyleSheet(_primary_qss)
        self.query_btn.clicked.connect(self._on_submit_id)
        row2.addWidget(self.query_btn)

        self.self_btn = QPushButton("查自己")
        self.self_btn.setFixedHeight(btn_h)
        self.self_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.self_btn.setStyleSheet(_btn_qss)
        self.self_btn.setToolTip("切回当前英雄联盟客户端登录的账号")
        self.self_btn.clicked.connect(self._on_query_self)
        self.self_btn.setEnabled(False)
        row2.addWidget(self.self_btn)

        self.copy_btn = QPushButton("复制ID")
        self.copy_btn.setFixedHeight(btn_h)
        self.copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_btn.setStyleSheet(_btn_qss)
        self.copy_btn.setToolTip("复制当前 游戏名#编号（切到 Hexdata 时可直接粘贴）")
        self.copy_btn.clicked.connect(self._on_copy_id)
        row2.addWidget(self.copy_btn)

        self.reload_btn = QPushButton("刷新")
        self.reload_btn.setFixedHeight(btn_h)
        self.reload_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reload_btn.setStyleSheet(_btn_qss)
        self.reload_btn.clicked.connect(self.reload_current)
        row2.addWidget(self.reload_btn)

        self.ext_btn = QPushButton("浏览器")
        self.ext_btn.setFixedHeight(btn_h)
        self.ext_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ext_btn.setStyleSheet(_btn_qss)
        self.ext_btn.setToolTip("在系统默认浏览器中打开当前查分页")
        self.ext_btn.clicked.connect(self.open_in_external_browser)
        row2.addWidget(self.ext_btn)

        bl.addLayout(row2)

        # Quick lobby player chips container (supports 1 flat row or 2 team rows: 我方 / 敌方)
        self.quick_players_bar = QWidget()
        self.quick_players_bar.setStyleSheet("background: transparent; border: none;")
        self._quick_players_lay = QVBoxLayout(self.quick_players_bar)
        self._quick_players_lay.setContentsMargins(0, 0, 0, 0)
        self._quick_players_lay.setSpacing(3)
        self.quick_players_bar.hide()
        bl.addWidget(self.quick_players_bar)

        root.addWidget(bar)

        # 2. Embedded View Host Container (QWebEngineView created lazily on first open)
        self.view_host = QFrame()
        self.view_host.setStyleSheet(
            "QFrame { background-color: #0B1120; "
            "border: 1px solid rgba(148, 163, 184, 48); border-radius: 9px; }"
        )
        self._host_lay = QVBoxLayout(self.view_host)
        self._host_lay.setContentsMargins(1, 1, 1, 1)
        self._host_lay.setSpacing(0)

        self.placeholder_box = QWidget()
        self.placeholder_box.setStyleSheet("background: transparent; border: none;")
        phl = QVBoxLayout(self.placeholder_box)
        phl.setContentsMargins(20, 20, 20, 20)
        phl.setSpacing(8)
        phl.addStretch(1)

        self.placeholder_title = QLabel("全服隐藏分内嵌查分")
        self.placeholder_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.placeholder_title.setStyleSheet("color: #F8FAFC; font-size: 13px; font-weight: bold;")
        phl.addWidget(self.placeholder_title)

        self.placeholder_desc = QLabel("正在准备内嵌网页视图，自动加载分数中…")
        self.placeholder_desc.setWordWrap(True)
        self.placeholder_desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.placeholder_desc.setStyleSheet("color: #94A3B8; font-size: 11px;")
        phl.addWidget(self.placeholder_desc)

        self.placeholder_open_btn = QPushButton("用系统浏览器打开查分页")
        self.placeholder_open_btn.setFixedHeight(30)
        self.placeholder_open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.placeholder_open_btn.setStyleSheet(_primary_qss)
        self.placeholder_open_btn.clicked.connect(self.open_in_external_browser)
        phl.addWidget(self.placeholder_open_btn, alignment=Qt.AlignmentFlag.AlignCenter)
        phl.addStretch(1)

        self._host_lay.addWidget(self.placeholder_box, 1)
        root.addWidget(self.view_host, 1)

        self._refresh_provider_styles()

    def _on_provider_clicked(self, key: str) -> None:
        self._notify_user_interacted()
        self.set_provider(key, load_now=True)

    def _refresh_provider_styles(self) -> None:
        for key, btn in self._provider_btns.items():
            active = key == self._provider
            btn.setChecked(active)
            if active:
                btn.setStyleSheet(
                    "QPushButton { background-color: rgba(13, 148, 136, 78); "
                    "border: 1px solid rgba(45, 212, 191, 185); border-radius: 6px; "
                    "padding: 2px 9px; color: #FFFFFF; font-size: 11px; font-weight: bold; }"
                )
            else:
                btn.setStyleSheet(
                    "QPushButton { background-color: rgba(30, 41, 59, 190); "
                    "border: 1px solid rgba(148, 163, 184, 52); border-radius: 6px; "
                    "padding: 2px 9px; color: #CBD5E1; font-size: 11px; }"
                    "QPushButton:hover { background-color: rgba(51, 65, 85, 230); border-color: #2DD4BF; color: #FFFFFF; }"
                )

    def _ensure_web_view(self) -> bool:
        if self._cleaned_up:
            return False
        if self._web_view is not None:
            return True
        if not is_webengine_supported():
            self.placeholder_desc.setText(
                "当前环境未启用内置网页内核（如无头模式或精简构建），请点击下方按钮在系统浏览器中直接查看。"
            )
            return False
        try:
            from PySide6.QtWebEngineCore import QWebEngineSettings
            from PySide6.QtWebEngineWidgets import QWebEngineView

            profile = _get_shared_rating_profile()
            page_cls = _make_webengine_page_cls()
            page = page_cls(profile, self) if page_cls is not None else None
            view = QWebEngineView(self.view_host)
            if page is not None:
                page.setBackgroundColor(QColor("#0B1120"))
                view.setPage(page)
            settings = view.settings()
            settings.setAttribute(QWebEngineSettings.WebAttribute.LocalStorageEnabled, True)
            settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, True)
            settings.setAttribute(QWebEngineSettings.WebAttribute.ScrollAnimatorEnabled, True)
            if self._compact:
                view.setZoomFactor(0.90)
            view.loadStarted.connect(self._on_load_started)
            view.loadProgress.connect(self._on_load_progress)
            view.loadFinished.connect(self._on_load_finished)

            self._web_page = page
            self._web_view = view
            self.placeholder_box.hide()
            self._host_lay.addWidget(view, 1)
            return True
        except Exception as exc:
            logger.warning("Failed to initialize embedded QWebEngineView: %s", exc)
            self.placeholder_desc.setText(
                f"内置网页视图初始化失败（{type(exc).__name__}），可点击下方按钮在系统浏览器打开。"
            )
            return False

    def _on_load_started(self) -> None:
        if self._cleaned_up:
            return
        spec = _PROVIDER_BY_KEY[self._provider]
        self.status_lbl.setText(f"正在加载 {spec.short_label}…")
        self.status_lbl.setStyleSheet("border: none; background: transparent; color: #7DD3FC; font-size: 11px;")

    def _on_load_progress(self, pct: int) -> None:
        if self._cleaned_up:
            return
        if 0 < pct < 100:
            self.status_lbl.setText(f"加载中 {pct}%…")

    def _on_load_finished(self, ok: bool) -> None:
        if self._cleaned_up:
            return
        if self._pending_nav_url and self._web_view is not None:
            target = self._pending_nav_url
            self._pending_nav_url = ""
            self._web_view.setUrl(QUrl(target))
            return
        spec = _PROVIDER_BY_KEY[self._provider]
        if ok:
            id_note = f" · {self._active_riot_id}" if self._active_riot_id else ""
            self.status_lbl.setText(f"已加载 · {spec.short_label}{id_note}")
            self.status_lbl.setStyleSheet("border: none; background: transparent; color: #5EEAD4; font-size: 11px;")
        else:
            self.status_lbl.setText("加载失败，可点「刷新」或切换查分源")
            self.status_lbl.setStyleSheet("border: none; background: transparent; color: #FDA4AF; font-size: 11px;")

    def set_current_riot_id(self, riot_id: str, *, auto_load_if_visible: bool = True) -> None:
        """Update the locally detected LCU Riot ID; auto-loads if user hasn't queried someone else."""
        canonical, game_name, tag_line = normalize_riot_id(riot_id)
        if not (game_name and tag_line):
            return
        prev_self = self._current_self_riot_id
        self._current_self_riot_id = canonical
        self.self_btn.setEnabled(True)
        self.self_btn.setToolTip(f"切回当前客户端账号：{canonical}")

        if not self._user_manually_queried or not self._active_riot_id or self._active_riot_id == prev_self:
            changed = self._active_riot_id != canonical
            self._active_riot_id = canonical
            self.id_edit.setText(canonical)
            if auto_load_if_visible and self.isVisible() and (changed or not self._loaded_once):
                self.load_current()

    def _clear_quick_players(self) -> None:
        while self._quick_players_lay.count():
            item = self._quick_players_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._quick_player_buttons.clear()

    def _add_player_chip_row(
        self,
        caption: str,
        players: list[tuple[str, str]],
        *,
        accent_border: str,
        accent_text: str,
        limit: int = 5,
    ) -> int:
        seen: set[str] = set()
        valid: list[tuple[str, str]] = []
        for label, rid in players:
            canonical, gn, tl = normalize_riot_id(rid)
            if not (gn and tl) or canonical in seen:
                continue
            seen.add(canonical)
            valid.append((label or canonical, canonical))
        if not valid:
            return 0

        row_w = QWidget()
        row_w.setStyleSheet("background: transparent; border: none;")
        rl = QHBoxLayout(row_w)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(4)

        cap = QLabel(caption)
        cap.setStyleSheet(
            f"border: none; background: transparent; color: {accent_text}; font-size: 10px; font-weight: bold;"
        )
        rl.addWidget(cap)

        chip_qss = (
            f"QPushButton {{ background-color: rgba(30, 41, 59, 205); "
            f"border: 1px solid {accent_border}; border-radius: 5px; "
            f"padding: 1px 6px; color: #E2E8F0; font-size: 10px; }}"
            f"QPushButton:hover {{ background-color: rgba(13, 148, 136, 85); border-color: #2DD4BF; color: #FFFFFF; }}"
        )
        max_len = 9 if self._compact else 12
        for label, canonical in valid[:limit]:
            short = (label[: max_len - 1] + "…") if len(label) > max_len else label
            btn = QPushButton(short)
            btn.setFixedHeight(21)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(chip_qss)
            btn.setToolTip(f"点击直接查看 {canonical} 的全服隐藏分")
            btn.clicked.connect(lambda _c=False, r=canonical: self._on_quick_chip_clicked(r))
            rl.addWidget(btn)
            self._quick_player_buttons.append(btn)

        rl.addStretch(1)
        self._quick_players_lay.addWidget(row_w)
        return len(valid[:limit])

    def _on_quick_chip_clicked(self, riot_id: str) -> None:
        self._notify_user_interacted()
        self.lookup_riot_id(riot_id, user_initiated=True)

    def set_lobby_players(self, players: list[tuple[str, str]]) -> None:
        """Populate a single flat row of clickable lobby chips: list of (display_label, riot_id)."""
        self._clear_quick_players()
        added = self._add_player_chip_row(
            "本局快查:",
            players,
            accent_border="rgba(148, 163, 184, 62)",
            accent_text="#94A3B8",
            limit=8,
        )
        self.quick_players_bar.setVisible(added > 0)

    def set_lobby_teams(
        self,
        allies: list[tuple[str, str]],
        enemies: list[tuple[str, str]],
    ) -> None:
        """Populate two team-colored rows (我方 cyan / 敌方 rose) of clickable 10-player lookup chips."""
        self._clear_quick_players()
        n1 = self._add_player_chip_row(
            "我方:",
            allies,
            accent_border="rgba(56, 189, 248, 95)",
            accent_text="#38BDF8",
            limit=5,
        )
        n2 = self._add_player_chip_row(
            "敌方:",
            enemies,
            accent_border="rgba(251, 113, 133, 95)",
            accent_text="#FB7185",
            limit=5,
        )
        self.quick_players_bar.setVisible((n1 + n2) > 0)

    def set_provider(self, provider_key: str, *, load_now: bool = True, emit_prefs: bool = True) -> None:
        norm = normalize_provider_key(provider_key)
        changed = norm != self._provider
        self._provider = norm
        self._refresh_provider_styles()
        if changed and emit_prefs and self._on_prefs_changed is not None:
            self._on_prefs_changed(self._provider, self._active_riot_id)
        if load_now:
            self.load_current(force=True)

    def lookup_riot_id(self, riot_id: str, *, user_initiated: bool = True, emit_prefs: bool = True) -> None:
        canonical, _, _ = normalize_riot_id(riot_id)
        if not canonical:
            return
        self._active_riot_id = canonical
        if user_initiated:
            self._user_manually_queried = True
        self.id_edit.setText(canonical)
        if emit_prefs and self._on_prefs_changed is not None:
            self._on_prefs_changed(self._provider, self._active_riot_id)
        self.load_current(force=True)

    def reset_manual_query_flag(self) -> None:
        self._user_manually_queried = False

    def ensure_loaded(self) -> None:
        """Lazily create embedded WebView and automatically load current URL once visible."""
        if not self._loaded_once:
            self.load_current(force=True)
        elif self._web_view is None and is_webengine_supported():
            self.load_current(force=True)

    def load_current(self, *, force: bool = False) -> str:
        url = build_rating_url(self._provider, self._active_riot_id)
        if not force and self._loaded_once and url == self._last_loaded_url:
            return url
        self._last_loaded_url = url
        self._loaded_once = True

        spec = _PROVIDER_BY_KEY[self._provider]
        if self._ensure_web_view() and self._web_view is not None:
            # AramHex parses location.hash once on initial load; navigate via about:blank when only the hash changed
            cur_url = self._web_view.url().toString()
            if self._provider == "aramhex" and cur_url.startswith(spec.base_url) and cur_url != url:
                self._pending_nav_url = url
                self._web_view.setUrl(QUrl("about:blank"))
            else:
                self._pending_nav_url = ""
                self._web_view.setUrl(QUrl(url))
        else:
            self.placeholder_title.setText(f"{spec.label} · {self._active_riot_id or '未填账号'}")
            self.placeholder_desc.setText(f"{spec.hint}\n目标页面：{url}")
            self.status_lbl.setText("已就绪（外部浏览器兜底）")
        return url

    def reload_current(self) -> None:
        self._notify_user_interacted()
        if self._web_view is not None:
            self._web_view.reload()
        else:
            self.load_current(force=True)

    def open_in_external_browser(self) -> None:
        self._notify_user_interacted()
        url = build_rating_url(self._provider, self._active_riot_id)
        if self._active_riot_id:
            self._copy_text_to_clipboard(self._active_riot_id)
        try:
            webbrowser.open(url)
        except Exception as exc:
            logger.debug("Failed to open rating URL in external browser: %s", exc)

    def _on_submit_id(self) -> None:
        self._notify_user_interacted()
        raw = self.id_edit.text().strip()
        canonical, game_name, tag_line = normalize_riot_id(raw)
        if not canonical:
            self.load_current(force=True)
            return
        if not tag_line:
            self.status_lbl.setText("请填写完整 游戏名#编号（例如 提莫#12345）")
            self.status_lbl.setStyleSheet("border: none; background: transparent; color: #FDE68A; font-size: 11px;")
            return
        self.lookup_riot_id(canonical, user_initiated=True)

    def _on_query_self(self) -> None:
        self._notify_user_interacted()
        if not self._current_self_riot_id:
            return
        self._user_manually_queried = False
        self._active_riot_id = self._current_self_riot_id
        self.id_edit.setText(self._current_self_riot_id)
        if self._on_prefs_changed is not None:
            self._on_prefs_changed(self._provider, self._active_riot_id)
        self.load_current(force=True)

    def _on_copy_id(self) -> None:
        self._notify_user_interacted()
        target = self.id_edit.text().strip() or self._active_riot_id or self._current_self_riot_id
        if not target:
            self.status_lbl.setText("暂无可复制的 ID")
            return
        self._copy_text_to_clipboard(target)
        self.status_lbl.setText(f"已复制 {target}")
        self.status_lbl.setStyleSheet("border: none; background: transparent; color: #5EEAD4; font-size: 11px;")

    @staticmethod
    def _copy_text_to_clipboard(text: str) -> None:
        app = QApplication.instance()
        if app is not None and hasattr(app, "clipboard"):
            cb = app.clipboard()
            if cb is not None:
                cb.setText(text)

    def shutdown_webview(self) -> None:
        """Destroy WebEngineView -> WebEnginePage in strict Qt6 order (shared profile released at app exit)."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        view = self._web_view
        page = self._web_page
        self._web_view = None
        self._web_page = None
        if view is not None:
            try:
                view.stop()
                view.setPage(None)
                view.setParent(None)
                view.deleteLater()
            except Exception:
                pass
        if page is not None:
            try:
                page.deleteLater()
            except Exception:
                pass


class InGameRatingOverlay(QWidget):
    """Frameless topmost in-game overlay that auto-loads hidden MMR on game entry without Alt-Tab."""

    DEFAULT_W = 680
    DEFAULT_H = 520
    AUTO_HIDE_GAME_TIME_S = 95.0
    USER_INTERACTION_GRACE_S = 20.0

    def __init__(
        self,
        *,
        initial_provider: str = DEFAULT_RATING_PROVIDER,
        initial_riot_id: str = "",
        on_prefs_changed: Callable[[str, str], None] | None = None,
        on_closed_by_user: Callable[[], None] | None = None,
        on_request_restore_game_focus: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self._on_closed_by_user = on_closed_by_user
        self._on_request_restore_game_focus = on_request_restore_game_focus
        self._allow_screen_recording: bool = False
        self._target_screen: QScreen | None = None
        self._drag_offset: QPoint | None = None
        self._user_moved: bool = False
        self._auto_opened: bool = False
        self._dismissed_for_match: bool = False
        self._shown_for_match: bool = False
        self._hidden_by_game_unfocus: bool = False
        self._last_interaction_mono: float = 0.0

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        # Do NOT enable WA_TranslucentBackground on a top-level window hosting QWebEngineView:
        # Windows DWM layered surfaces break Chromium GPU compositing and render blank on many GPUs.
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setStyleSheet("QWidget { background-color: #0B1120; }")
        self.resize(self.DEFAULT_W, self.DEFAULT_H)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self.shell = QFrame()
        self.shell.setObjectName("InGameRatingShell")
        self.shell.setStyleSheet(
            "QFrame#InGameRatingShell { "
            "background-color: rgba(11, 17, 32, 244); "
            "border: 1px solid rgba(45, 212, 191, 130); "
            "border-top: 2px solid #2DD4BF; "
            "border-radius: 10px; }"
            "QLineEdit { background-color: rgba(15, 23, 42, 238); "
            "border: 1px solid rgba(148, 163, 184, 70); border-radius: 6px; "
            "padding: 2px 8px; color: #F8FAFC; font-size: 11px; }"
            "QLineEdit:focus { border-color: #2DD4BF; }"
        )
        sl = QVBoxLayout(self.shell)
        sl.setContentsMargins(8, 6, 8, 8)
        sl.setSpacing(5)

        # Compact draggable title bar
        hdr = QHBoxLayout()
        hdr.setContentsMargins(2, 0, 2, 0)
        hdr.setSpacing(6)

        self.title_lbl = QLabel("◈ 局内隐藏分（免切屏直看）")
        self.title_lbl.setStyleSheet(
            "border: none; background: transparent; color: #F8FAFC; font-size: 12px; font-weight: bold;"
        )
        hdr.addWidget(self.title_lbl)

        self.phase_hint_lbl = QLabel("读条/开局自动加载 · 点我方/敌方名片即查 · 开打后自动收起")
        self.phase_hint_lbl.setStyleSheet(
            "border: none; background: transparent; color: #94A3B8; font-size: 10px;"
        )
        hdr.addWidget(self.phase_hint_lbl, 1)

        self.close_btn = QPushButton("收起 ×")
        self.close_btn.setFixedHeight(22)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setToolTip("收起局内隐藏分窗（随时可在右侧十人雷达重新打开）")
        self.close_btn.setStyleSheet(
            "QPushButton { background-color: rgba(30, 41, 59, 215); "
            "border: 1px solid rgba(148, 163, 184, 65); border-radius: 5px; "
            "padding: 1px 8px; color: #CBD5E1; font-size: 10px; font-weight: bold; }"
            "QPushButton:hover { background-color: rgba(225, 29, 72, 175); border-color: #FB7185; color: #FFFFFF; }"
        )
        self.close_btn.clicked.connect(self._handle_close_clicked)
        hdr.addWidget(self.close_btn)
        sl.addLayout(hdr)

        self.panel = EmbeddedRatingPanel(
            initial_provider=initial_provider,
            initial_riot_id=initial_riot_id,
            compact=True,
            on_prefs_changed=on_prefs_changed,
            on_user_interacted=self._mark_user_interacted,
            parent=self.shell,
        )
        sl.addWidget(self.panel, 1)
        outer.addWidget(self.shell)

    @property
    def dismissed_for_match(self) -> bool:
        return self._dismissed_for_match

    @property
    def shown_for_match(self) -> bool:
        return self._shown_for_match

    def _mark_user_interacted(self) -> None:
        self._last_interaction_mono = time.monotonic()
        self._auto_opened = False

    def set_target_screen(self, screen: QScreen | None) -> None:
        self._target_screen = screen

    def set_screen_recording_allowed(self, allowed: bool) -> None:
        self._allow_screen_recording = bool(allowed)
        if self.isVisible():
            apply_capture_exclusion(self, exclude=(not self._allow_screen_recording))

    def reset_for_new_match(self) -> None:
        self._dismissed_for_match = False
        self._shown_for_match = False
        self._auto_opened = False
        self._hidden_by_game_unfocus = False
        self._last_interaction_mono = 0.0
        self.panel.reset_manual_query_flag()
        if self.isVisible():
            self.hide()

    def hide_for_game_unfocus(self) -> None:
        """Temporarily hide when player Alt-Tabs out of LoL so it restores cleanly on return."""
        if self.isVisible():
            self._hidden_by_game_unfocus = True
            self.hide()

    def restore_after_game_focus(self) -> bool:
        """Restore overlay if it was only temporarily hidden because the game lost focus."""
        if not self._hidden_by_game_unfocus or self._dismissed_for_match:
            return False
        self._hidden_by_game_unfocus = False
        show_no_activate(self, click_through=False)
        apply_capture_exclusion(self, exclude=(not self._allow_screen_recording))
        return True

    def sync_lobby_teams(
        self,
        allies: list[tuple[str, str]],
        enemies: list[tuple[str, str]],
    ) -> None:
        self.panel.set_lobby_teams(allies, enemies)

    def set_current_riot_id(self, riot_id: str) -> None:
        self.panel.set_current_riot_id(riot_id, auto_load_if_visible=self.isVisible())

    def _position_on_screen(self) -> None:
        if self._user_moved:
            return
        scr = self._target_screen or QGuiApplication.primaryScreen()
        if scr is None:
            return
        avail: QRect = scr.availableGeometry()
        w = min(self.DEFAULT_W, max(480, avail.width() - 80))
        h = min(self.DEFAULT_H, max(380, avail.height() - 100))
        self.resize(w, h)
        # Anchor cleanly near left-upper side so it avoids center cards and right-edge build drawer
        x = avail.left() + 26
        y = avail.top() + max(56, int((avail.height() - h) * 0.22))
        cx, cy = clamp_to_screen_rect(x, y, w, h, avail)
        self.move(cx, cy)

    def show_for_game(
        self,
        *,
        riot_id: str = "",
        auto_popup: bool = False,
        phase_hint: str = "",
    ) -> None:
        """Display overlay over the game and immediately load the requested (or local) Riot ID."""
        if auto_popup and self._dismissed_for_match:
            return
        if phase_hint:
            self.phase_hint_lbl.setText(phase_hint)
        elif auto_popup:
            self.phase_hint_lbl.setText("读条/开局自动加载 · 点我方/敌方名片即查 · 开打后自动收起")
        else:
            self.phase_hint_lbl.setText("点上方我方/敌方名片可切换查分 · 点右上角可随时收起")

        self._position_on_screen()
        self._shown_for_match = True
        self._hidden_by_game_unfocus = False
        self._auto_opened = bool(auto_popup)
        if not auto_popup:
            self._dismissed_for_match = False
            self._last_interaction_mono = time.monotonic()

        if riot_id:
            self.panel.lookup_riot_id(riot_id, user_initiated=(not auto_popup))
        else:
            self.panel.ensure_loaded()

        if auto_popup:
            show_no_activate(self, click_through=False)
        else:
            self.show()
            self.raise_()
        apply_capture_exclusion(self, exclude=(not self._allow_screen_recording))

    def maybe_auto_hide_for_combat(self, game_time_s: float) -> bool:
        """Auto-hide once combat begins (~50s) if this overlay was auto-opened and idle."""
        if not self.isVisible() or not self._auto_opened:
            return False
        if float(game_time_s or 0.0) < self.AUTO_HIDE_GAME_TIME_S:
            return False
        if (time.monotonic() - self._last_interaction_mono) < self.USER_INTERACTION_GRACE_S:
            return False
        self.hide()
        self._auto_opened = False
        return True

    def _handle_close_clicked(self) -> None:
        self._dismissed_for_match = True
        self._auto_opened = False
        self._hidden_by_game_unfocus = False
        self.hide()
        if self._on_closed_by_user is not None:
            try:
                self._on_closed_by_user()
            except Exception:
                pass
        if self._on_request_restore_game_focus is not None:
            try:
                self._on_request_restore_game_focus()
            except Exception:
                pass

    def closeEvent(self, event) -> None:  # noqa: N802
        self.panel.shutdown_webview()
        super().closeEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and event.position().y() <= 34:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._mark_user_interacted()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._drag_offset is not None:
            self._user_moved = True
            self.move(event.globalPosition().toPoint() - self._drag_offset)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._drag_offset = None
