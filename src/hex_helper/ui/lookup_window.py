"""Authentic League of Legends V16.23 Client-styled Frameless Main Window with custom Hextech widgets, fonts, shadows & 60fps motion."""

from __future__ import annotations

import math
import threading
from typing import Any, Callable

from PySide6.QtCore import (
    QEasingCurve,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRectF,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QIcon,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QScrollBar,
    QSpinBox,
    QSizeGrip,
    QSizePolicy,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from hex_helper.bridge.protocol import CoachAdvicePayload
from hex_helper.config import (
    DATA_BAND_MODES,
    GEMINI_MODELS,
    GEMINI_THINKING_LEVELS,
    AppConfig,
    HotkeyConfig,
    format_display_patch,
    get_app_data_dir,
    mask_api_key,
)
from hex_helper.data.hero_signatures import get_hero_signature_db
from hex_helper.data.locale_pack import (
    CLIENT_LOCALES,
    CLIENT_LOCALE_LABELS,
    normalize_client_locale,
    t2s_normalize,
)
from hex_helper.data.playstyle_stats import EMPTY_SAMPLE
from hex_helper.data.provider import DatasetDescriptor
from hex_helper.data.special_builds import SpecialAugmentBuild, get_special_augment_db
from hex_helper.data.store import DataStore
from hex_helper.game.companion_actions import shop_routes
from hex_helper.edition import APP_VERSION, is_commercial_edition
from hex_helper.game.lobby_scout import LobbyScoutSnapshot, PlayerScoutCard
from hex_helper.game.lol_locator import clear_locator_cache, detect_primary_lol_install, validate_lol_install_dir
from hex_helper.setup.preflight import check_locale_ocr_readiness, trigger_install_ocr_pack
from hex_helper.scoring.build_synergy import normalize_item_id
from hex_helper.scoring.augment_combo import recommend_playstyle_augments
from hex_helper.scoring.matchup_optimizer import get_hero_build_templates, selected_template
from hex_helper.scoring.destiny import rank_destiny_items
from hex_helper.scoring.tier import score_hero_augment, score_hero_tier
from hex_helper.ui.account_dialogs import (
    ESTIMATED_CREDITS_PER_MATCH,
    estimate_remaining_matches,
    format_balance_match_friendly,
    is_paid_community_unlocked,
    resolve_community_qq_group,
)
from hex_helper.ui.data_band_status import resolve_lookup_band_hint
from hex_helper.ui.playstyle import build_history_panel, comparison_tip, playstyle_buttons
from hex_helper.ui.external_rating_panel import EmbeddedRatingPanel
from hex_helper.ui.legacy_telemetry_notice import (
    LEGACY_TELEMETRY_NOTICE_ID,
    LegacyTelemetryNoticeBar,
    should_show_legacy_telemetry_notice,
)
from hex_helper.ui.hex_seal_overlay import (
    CoreEnergyState,
    CoreLifecycleSnapshot,
    HextechSealOverlay,
    HextechSealSandboxDialog,
    SealMode,
)
from hex_helper.ui.hextech_widgets import (
    HextechActionButton,
    HextechInteractiveCard,
    HextechModeTab,
    HextechNavButton,
    HextechPlayButton,
    HextechPulseFrame,
    HextechShimmerBar,
    attach_hextech_shadow,
)
from hex_helper.ui.hotkey_settings import format_hotkeys_summary
from hex_helper.ui.theme import (
    BASE_OVERLAY_QSS,
    RARITY_COLORS,
    display_font,
    init_hextech_fonts,
    latin_serif_font,
    load_app_icon,
    load_app_pixmap,
    tier_badge_qss,
)
from hex_helper.ui.win32_window import UiBridgeInvoker


def _circular_icon(path_str: str, size: int = 62, border_hex: str = "#38BDF8") -> QPixmap:
    src = QPixmap(path_str)
    if src.isNull():
        return QPixmap()
    scaled = src.scaled(
        size,
        size,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    clip = QPainterPath()
    clip.addEllipse(QRectF(1.5, 1.5, size - 3.0, size - 3.0))
    p.setClipPath(clip)
    p.drawPixmap(0, 0, scaled)
    p.setClipping(False)
    # Crisp modern subtle ring
    ring = QLinearGradient(0, 0, size, size)
    ring.setColorAt(0.0, QColor(border_hex))
    ring.setColorAt(1.0, QColor("#1E293B"))
    p.setPen(QPen(QBrush(ring), 1.8))
    p.drawEllipse(QRectF(1.5, 1.5, size - 3.0, size - 3.0))
    p.end()
    return out


class _HextechCanvasWidget(QWidget):
    """Paints a modern obsidian-slate dark glass backdrop into a cached QPixmap for 0.2ms blits."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._bg_cache: QPixmap | None = None

    def resizeEvent(self, event) -> None:  # noqa: N802
        self._bg_cache = None
        super().resizeEvent(event)

    def _rebuild_cache(self) -> QPixmap:
        w, h = max(1, self.width()), max(1, self.height())
        pm = QPixmap(w, h)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        bg = QLinearGradient(0.0, 0.0, 0.0, float(h))
        bg.setColorAt(0.0, QColor("#0B1120"))
        bg.setColorAt(0.45, QColor("#0F172A"))
        bg.setColorAt(1.0, QColor("#070B14"))
        p.fillRect(0, 0, w, h, QBrush(bg))

        # Subtle modern ambient cool-teal & indigo corner wash
        glow_teal = QRadialGradient(QPointF(w * 0.18, h * 0.12), max(w, h) * 0.42)
        glow_teal.setColorAt(0.0, QColor(20, 184, 166, 26))
        glow_teal.setColorAt(0.55, QColor(14, 116, 144, 10))
        glow_teal.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.fillRect(0, 0, w, h, QBrush(glow_teal))

        glow_indigo = QRadialGradient(QPointF(w * 0.84, h * 0.24), max(w, h) * 0.44)
        glow_indigo.setColorAt(0.0, QColor(56, 189, 248, 22))
        glow_indigo.setColorAt(0.55, QColor(99, 102, 241, 10))
        glow_indigo.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.fillRect(0, 0, w, h, QBrush(glow_indigo))

        # Crisp translucent outer window hairline
        p.setPen(QPen(QColor(148, 163, 184, 48), 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0))

        # Subtle top cyan-to-sky 1.5px accent hairline
        top_accent = QLinearGradient(0.0, 0.0, float(w), 0.0)
        top_accent.setColorAt(0.0, QColor(45, 212, 191, 0))
        top_accent.setColorAt(0.25, QColor(45, 212, 191, 165))
        top_accent.setColorAt(0.50, QColor(56, 189, 248, 210))
        top_accent.setColorAt(0.75, QColor(99, 102, 241, 140))
        top_accent.setColorAt(1.0, QColor(56, 189, 248, 0))
        p.fillRect(QRectF(0.0, 0.0, float(w), 1.5), QBrush(top_accent))
        p.end()
        self._bg_cache = pm
        return pm

    def paintEvent(self, _event) -> None:  # noqa: N802
        pm = self._bg_cache or self._rebuild_cache()
        p = QPainter(self)
        p.drawPixmap(0, 0, pm)
        p.end()


class HextechDevLabBadge(QPushButton):
    """LOL V16.23 Hextech-styled topbar badge for local DevLab Flight Recorder status."""

    _IDLE_BORDER = "#785A28"
    _ACTIVE_BORDER = "#0AC8B9"
    _TEXT_GOLD = "#C8AA6E"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("◆ LAB REC · 待机", parent)
        self.setObjectName("HextechDevLabBadge")
        self.setFixedHeight(26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        font = latin_serif_font(9, bold=True, letter_spacing=0.6)
        fams = list(font.families())
        for fallback in ("Microsoft YaHei UI", "Noto Sans SC", "Segoe UI Symbol"):
            if fallback not in fams:
                fams.append(fallback)
        font.setFamilies(fams)
        self.setFont(font)

        self._recording: bool = False
        self._apply_style()
        self.setToolTip("HexHelper DevLab 黑匣子 · 待机中（点击打开录制目录）")

    @property
    def is_recording(self) -> bool:
        return self._recording

    @property
    def indicator_color(self) -> str:
        return self._ACTIVE_BORDER if self._recording else self._IDLE_BORDER

    def _apply_style(self) -> None:
        border = self._ACTIVE_BORDER if self._recording else self._IDLE_BORDER
        hover_border = "#5EEAD4" if self._recording else "#C8AA6E"
        hover_top = "#062234" if self._recording else "#08182C"
        self.setStyleSheet(
            "QPushButton#HextechDevLabBadge {"
            "  background-color: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #040E1A, stop:1 #091428);"
            f"  border: 1px solid {border};"
            "  border-radius: 2px;"
            f"  color: {self._TEXT_GOLD};"
            "  padding: 0px 10px 0px 16px;"
            "  font-weight: bold;"
            "}"
            "QPushButton#HextechDevLabBadge:hover {"
            f"  background-color: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {hover_top}, stop:1 #091428);"
            f"  border-color: {hover_border};"
            "  color: #F0E6D2;"
            "}"
        )

    def update_status(self, status: dict[str, Any] | None) -> None:
        st = status if isinstance(status, dict) else {}
        seq_raw = st.get("active_match_seq")
        recording = bool(st.get("recording_match")) or (seq_raw is not None)
        seq = int(seq_raw or 0)
        events = max(0, int(st.get("event_count") or 0))

        text = f"◆ REC #{seq:04d} · {events} evt" if recording else "◆ LAB REC · 待机"
        if recording != self._recording:
            self._recording = recording
            self._apply_style()
            self.update()
        if self.text() != text:
            self.setText(text)
            self.adjustSize()

        q_depth = max(0, int(st.get("queue_depth") or 0))
        max_q = max(0, int(st.get("max_queue_depth") or 0))
        dropped_ev = max(0, int(st.get("dropped_events") or 0))
        dropped_roi = max(0, int(st.get("dropped_roi") or 0))
        roi_cnt = max(0, int(st.get("roi_count") or 0))
        roi_cap = max(1, int(st.get("roi_cap") or 15))
        roi_mb = max(0.0, float(st.get("roi_disk_bytes") or 0.0)) / (1024.0 * 1024.0)
        disk_mb = max(0.0, float(st.get("disk_bytes") or 0.0)) / (1024.0 * 1024.0)
        m_cnt = max(0, int(st.get("match_count") or 0))
        m_max = max(1, int(st.get("max_matches") or 120))

        state_line = f"录制中 #{seq:04d}（{events} evt）" if recording else "待机中"
        tip = (
            "HexHelper DevLab 黑匣子（点击打开录制目录）\n"
            f"状态：{state_line}\n"
            f"队列水位：{q_depth}（峰值 {max_q}） · 丢弃：{dropped_ev} evt / {dropped_roi} roi\n"
            f"异常 ROI：{roi_cnt}/{roi_cap}（总计 {roi_mb:.2f} MB / 30 MB）\n"
            f"磁盘占用：{disk_mb:.2f} MB / 250 MB（已录 {m_cnt}/{m_max} 局）"
        )
        if self.toolTip() != tip:
            self.setToolTip(tip)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx = 8.5
        cy = float(self.height()) * 0.5
        p.setPen(Qt.PenStyle.NoPen)
        if self._recording:
            p.setBrush(QColor(10, 200, 185, 72))
            p.drawEllipse(QPointF(cx, cy), 4.2, 4.2)
            p.setBrush(QColor(self._ACTIVE_BORDER))
        else:
            p.setBrush(QColor(self._IDLE_BORDER))
        # Crisp 4px diameter indicator dot (radius = 2.0px)
        p.drawEllipse(QPointF(cx, cy), 2.0, 2.0)
        p.end()


class LookupWindow(QWidget):
    """Modern dark-glass frameless desktop companion window for ARAM: Mayhem."""

    _TAB_NAMES: tuple[str, ...] = ("英雄速查", "流派库", "对局参谋", "设置诊断", "十人隐藏分")
    devlab_badge_clicked = Signal()

    def __init__(
        self,
        cfg: AppConfig,
        on_save_settings: Callable[[AppConfig], None] | None = None,
        on_sync_now: Callable[[], None] | None = None,
        on_open_calibration: Callable[[], None] | None = None,
        on_test_coach: Callable[[], None] | None = None,
        on_test_gemini: Callable[[AppConfig], None] | None = None,
        on_toggle_drawer: Callable[[], None] | None = None,
        on_toggle_combo: Callable[[], None] | None = None,
        on_switch_dataset: Callable[[str, str, str], None] | None = None,
        on_login_click: Callable[[], None] | None = None,
        on_logout_click: Callable[[], None] | None = None,
        on_recharge_click: Callable[[], None] | None = None,
        on_switch_tier: Callable[[str], None] | None = None,
        on_check_update: Callable[[], None] | None = None,
        on_rescan_lol: Callable[[], None] | None = None,
        on_open_recap: Callable[[], None] | None = None,
        on_open_recap_settings: Callable[[], None] | None = None,
        on_core_action: Callable[[str], None] | None = None,
        on_unseal_complete: Callable[[], None] | None = None,
        on_dismiss_newbie_banner: Callable[[], None] | None = None,
        on_open_hotkeys: Callable[[], None] | None = None,
        on_open_feedback: Callable[[], None] | None = None,
        on_open_community_group: Callable[[], None] | None = None,
        on_reset_overlay_sizes: Callable[[], None] | None = None,
        on_refresh_lobby_scout: Callable[[], None] | None = None,
        on_toggle_snowball_crawl: Callable[[], None] | None = None,
        on_import_elo_puzzle: Callable[[str], None] | None = None,
        on_export_elo_puzzle: Callable[[str], None] | None = None,
        *,
        devlab_active: bool = False,
        on_refresh_assets: Callable[[], None] | None = None,
        on_devlab_badge_clicked: Callable[[], None] | None = None,
        on_search_settled: Callable[[int, int, str], None] | None = None,
        on_tab_changed: Callable[[int, str], None] | None = None,
        on_settings_changed: Callable[[dict[str, Any]], None] | None = None,
        on_ack_telemetry_notice: Callable[[], None] | None = None,
        on_opt_out_telemetry: Callable[[], None] | None = None,
        on_favourite_playstyle: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__()
        init_hextech_fonts()
        self._cfg = cfg
        self._commercial = is_commercial_edition()
        self._devlab_active = bool(devlab_active and not self._commercial)
        self._on_save_settings = on_save_settings
        self._on_favourite_playstyle = on_favourite_playstyle
        self._preview_profile: str = ""
        self._history_expanded = False
        self._on_sync_now = on_sync_now
        self._on_refresh_assets = on_refresh_assets
        self._on_open_calibration = on_open_calibration
        self._on_test_coach = on_test_coach
        self._on_test_gemini = on_test_gemini
        self._on_toggle_drawer = on_toggle_drawer
        self._on_toggle_combo = on_toggle_combo
        self._on_switch_dataset = on_switch_dataset
        self._on_login_click = on_login_click
        self._on_logout_click = on_logout_click
        self._on_recharge_click = on_recharge_click
        self._on_switch_tier = on_switch_tier
        self._on_check_update = on_check_update
        self._on_rescan_lol = on_rescan_lol
        self._on_open_recap = on_open_recap
        self._on_open_recap_settings = on_open_recap_settings
        self._on_core_action = on_core_action
        self._on_unseal_complete = on_unseal_complete
        self._on_dismiss_newbie_banner = on_dismiss_newbie_banner
        self._on_open_hotkeys = on_open_hotkeys
        self._on_open_feedback = on_open_feedback
        self._on_open_community_group = on_open_community_group
        self._on_reset_overlay_sizes = on_reset_overlay_sizes
        self._on_refresh_lobby_scout = on_refresh_lobby_scout
        self._on_toggle_snowball_crawl = on_toggle_snowball_crawl
        self._on_import_elo_puzzle = on_import_elo_puzzle
        self._on_export_elo_puzzle = on_export_elo_puzzle
        self._puzzle_crawling: bool = False
        self._puzzle_summary_cache: Any = None
        self._on_devlab_badge_clicked = on_devlab_badge_clicked
        self._on_search_settled = on_search_settled
        self._on_tab_changed = on_tab_changed
        self._on_settings_changed = on_settings_changed
        self._on_ack_telemetry_notice = on_ack_telemetry_notice
        self._on_opt_out_telemetry = on_opt_out_telemetry
        self._search_settle_timer: QTimer | None = None
        self._pending_search_payload: tuple[int, int, str] | None = None
        self._last_hero_search_query: str = ""
        self._last_special_search_query: str = ""
        self._ui_ready: bool = False
        self.devlab_badge: HextechDevLabBadge | None = None
        self.tab2_push_btn: HextechActionButton | None = None
        self.hotkeys_summary_lbl: QLabel | None = None
        self.open_hotkeys_btn: HextechActionButton | None = None
        self.diag_hdr_lbl: QLabel | None = None
        self._lifecycle: CoreLifecycleSnapshot | None = None
        self._lobby_seal_cards: list[HextechPulseFrame] = []
        self._lobby_seals: list[HextechSealOverlay] = []
        self.seal_shelf_wrap: QWidget | None = None
        self.seal_active_bar: QFrame | None = None
        self.newbie_welcome_bar: QFrame | None = None
        self.legacy_telemetry_notice_bar: LegacyTelemetryNoticeBar | None = None
        self._domino_unseal_in_progress: bool = False
        self._recap_available: bool = False
        self._recap_summary: str = ""
        self._store: DataStore | None = None
        self._datasets: list[DatasetDescriptor] = []
        self._drag_offset: QPoint | None = None
        self._selected_hero_id: str | None = None
        self._ui_invoker = UiBridgeInvoker()
        self._icon_cache: dict[str, QPixmap] = {}
        self._item_icon_cache: dict[tuple[str, int], QPixmap] = {}
        self._fetching_item_icons: set[str] = set()
        self._fade_anim: QPropertyAnimation | None = None
        self._fade_target: QWidget | None = None
        self._normal_patch: str = "latest"
        self._prism_patch: str = "latest"
        self._high_band_patch: str = "16.22"
        self._special_category_filter: str = "全部"
        self._gemini_form_collapsed: bool = False if self._commercial else bool(cfg.active_direct_coach_provider())
        self._coach_history: list[dict[str, str]] = []
        self._cutoff_code: str = ""
        self._cutoff_policy: str = "ai_only"
        self._is_full_locked: bool = False
        self._update_available: bool = False
        self._lol_rescan_in_flight: bool = False
        self._closed: bool = False
        self._account_username: str | None = None
        self._account_wallet: dict[str, Any] | None = None
        self._lobby_scout_snapshot: LobbyScoutSnapshot | None = None
        self._lobby_scout_source: str = ""
        self._lobby_scout_loading: bool = False
        self._lobby_scout_error: str = ""
        self._scout_submode: str = "web"  # "web" (embedded direct score) | "radar" (LCU 10-player)
        self._current_riot_id: str = ""
        self.rating_web_panel: EmbeddedRatingPanel | None = None
        self.scout_subpages: QStackedWidget | None = None
        self._scout_icon_cache: dict[str, QPixmap] = {}
        self._fetching_scout_icons: set[str] = set()

        # Dev-only references (kept None in commercial mode so zero API/proxy widgets exist)
        self.gemini_config_card = None
        self.gemini_fields_widget = None
        self.openai_fields_widget = None
        self.agy_fields_widget = None
        self.gemini_key_edit = None
        self.gemini_base_url_edit = None
        self.gemini_model_combo = None
        self.gemini_thinking_combo = None
        self.openai_base_url_edit = None
        self.openai_key_edit = None
        self.toggle_openai_key_btn = None
        self.openai_model_combo = None
        self.agy_cli_path_edit = None
        self.agy_model_edit = None
        self.coach_mode_combo = None
        self.test_gemini_btn = None
        self.gemini_adaptive_chk = None
        self.toggle_gemini_form_btn = None
        self.gemini_conn_status_lbl = None
        self.proxy_edit = None

        # Commercial-only references
        self.account_card = None
        self.tier_auto_btn = None
        self.tier_a_btn = None
        self.tier_b_btn = None
        self.tier_info_card = None
        self.tier_info_lbl = None
        self.login_btn = None
        self.recharge_btn = None
        self.logout_btn = None
        self.check_update_btn = None
        self.rescan_lol_btn = None
        self.community_group_btn: HextechActionButton | None = None
        self.account_group_btn: QPushButton | None = None

        self.setWindowTitle(f"HexHelper v{APP_VERSION} · 海克斯大乱斗客户端")
        self.setWindowIcon(load_app_icon())
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window)
        self.resize(1140, 730)
        self.setMinimumSize(940, 610)

        self.setStyleSheet(
            BASE_OVERLAY_QSS
            + """
            QLabel {
                color: #E2E8F0;
            }
            QLineEdit, QComboBox {
                background-color: rgba(15, 23, 42, 230);
                border: 1px solid rgba(148, 163, 184, 52);
                border-radius: 8px;
                padding: 4px 10px;
                color: #F8FAFC;
                selection-background-color: #0E7490;
            }
            QLineEdit:hover, QComboBox:hover {
                border: 1px solid rgba(148, 163, 184, 96);
            }
            QLineEdit:focus, QComboBox:focus {
                border: 1px solid #2DD4BF;
                background-color: rgba(15, 27, 46, 245);
            }
            QComboBox::drop-down {
                subcontrol-origin: padding;
                subcontrol-position: top right;
                border-left: 1px solid rgba(148, 163, 184, 34);
                background-color: rgba(30, 41, 59, 175);
                border-top-right-radius: 8px;
                border-bottom-right-radius: 8px;
                width: 24px;
            }
            QComboBox::down-arrow {
                width: 6px;
                height: 6px;
                background-color: #94A3B8;
                border: none;
                border-radius: 3px;
            }
            QComboBox QAbstractItemView {
                background-color: #0F172A;
                border: 1px solid rgba(148, 163, 184, 65);
                border-radius: 8px;
                color: #F1F5F9;
                selection-background-color: rgba(20, 184, 166, 65);
                selection-color: #FFFFFF;
                padding: 4px;
            }
            QCheckBox {
                color: #E2E8F0;
                spacing: 8px;
            }
            QCheckBox::indicator {
                width: 15px;
                height: 15px;
                border: 1px solid rgba(148, 163, 184, 88);
                background-color: rgba(15, 23, 42, 235);
                border-radius: 4px;
            }
            QCheckBox::indicator:hover {
                border-color: #2DD4BF;
            }
            QCheckBox::indicator:checked {
                border: 1px solid #2DD4BF;
                background-color: #0D9488;
            }
            QPushButton#WinCtrlBtn {
                background-color: rgba(30, 41, 59, 120);
                border: 1px solid rgba(148, 163, 184, 32);
                border-radius: 7px;
                color: #94A3B8;
                font-size: 13px;
                font-weight: bold;
            }
            QPushButton#WinCtrlBtn:hover {
                background-color: rgba(51, 65, 85, 210);
                border-color: rgba(148, 163, 184, 85);
                color: #F8FAFC;
            }
            QPushButton#WinCloseBtn {
                background-color: rgba(30, 41, 59, 120);
                border: 1px solid rgba(148, 163, 184, 32);
                border-radius: 7px;
                color: #94A3B8;
                font-size: 14px;
                font-weight: bold;
            }
            QPushButton#WinCloseBtn:hover {
                background-color: rgba(225, 29, 72, 190);
                border-color: rgba(251, 113, 133, 180);
                color: #FFFFFF;
            }
            QListWidget {
                background-color: rgba(13, 21, 36, 228);
                border: 1px solid rgba(148, 163, 184, 38);
                border-radius: 10px;
                padding: 4px;
                outline: 0;
            }
            QListWidget::item {
                padding: 8px 10px;
                margin: 1px 0px;
                border-radius: 7px;
                border: 1px solid transparent;
                color: #CBD5E1;
            }
            QListWidget::item:hover {
                background-color: rgba(30, 41, 59, 195);
                color: #F8FAFC;
            }
            QListWidget::item:selected {
                background-color: rgba(20, 184, 166, 38);
                border: 1px solid rgba(45, 212, 191, 110);
                color: #FFFFFF;
            }
            QTextEdit {
                background-color: rgba(10, 16, 29, 232);
                border: 1px solid rgba(148, 163, 184, 36);
                border-radius: 8px;
                padding: 6px;
                color: #CBD5E1;
            }
            QScrollBar:vertical {
                width: 6px;
                background: transparent;
                border: none;
                margin: 2px 0px;
            }
            QScrollBar::handle:vertical {
                background: rgba(100, 116, 139, 125);
                border-radius: 3px;
                min-height: 28px;
            }
            QScrollBar::handle:vertical:hover {
                background: rgba(148, 163, 184, 195);
            }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                background: transparent;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            """
        )

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.canvas = _HextechCanvasWidget()
        outer.addWidget(self.canvas)

        root = QVBoxLayout(self.canvas)
        root.setContentsMargins(1, 2, 1, 1)
        root.setSpacing(0)

        # === 1. Sleek Modern Top Navigation Bar ===
        self.topbar = QFrame()
        self.topbar.setFixedHeight(60)
        self.topbar.setStyleSheet(
            "QFrame { background-color: rgba(11, 17, 32, 236); "
            "border-bottom: 1px solid rgba(148, 163, 184, 28); }"
        )
        tb = QHBoxLayout(self.topbar)
        tb.setContentsMargins(14, 0, 12, 0)
        tb.setSpacing(6)

        self.play_btn = HextechPlayButton("局内浮窗")
        self.play_btn.setToolTip("点击展开 / 收起局内出装悬浮抽屉 (Alt+B)")
        self.play_btn.clicked.connect(lambda: self._on_toggle_drawer and self._on_toggle_drawer())
        tb.addWidget(self.play_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        tb.addSpacing(8)

        self.nav_btns: list[HextechNavButton] = []
        for idx, label in enumerate(self._TAB_NAMES):
            btn = HextechNavButton(label, active=(idx == 0))
            btn.clicked.connect(lambda _=False, i=idx: self._switch_page(i))
            self.nav_btns.append(btn)
            tb.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)

        tb.addStretch(1)

        if self._devlab_active:
            self.devlab_badge = HextechDevLabBadge(self.topbar)
            self.devlab_badge.clicked.connect(self._handle_devlab_badge_clicked)
            tb.addWidget(self.devlab_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        # Right Status Pill (clickable to jump to AI Coach / Account page)
        self.status_box = HextechPulseFrame()
        self.status_box.setObjectName("TopStatusBox")
        self.status_box.setCursor(Qt.CursorShape.PointingHandCursor)
        self.status_box.setToolTip("点击前往对局参谋 / 账号状态页")
        self.status_box.setStyleSheet(
            "QFrame#TopStatusBox { background-color: rgba(18, 27, 46, 225); "
            "border: 1px solid rgba(148, 163, 184, 38); border-radius: 9px; }"
            "QFrame#TopStatusBox:hover { background-color: rgba(24, 37, 62, 240); "
            "border: 1px solid rgba(45, 212, 191, 130); }"
        )
        self.status_box.mousePressEvent = lambda ev: self._on_status_box_clicked(ev)  # type: ignore[method-assign]
        sb_lay = QVBoxLayout(self.status_box)
        sb_lay.setContentsMargins(10, 5, 10, 5)
        sb_lay.setSpacing(1)
        self.status_title_lbl = QLabel("HEXHELPER · 26.23")
        self.status_title_lbl.setFont(display_font(9, bold=True, letter_spacing=0.8))
        self.status_title_lbl.setStyleSheet("border: none; background: transparent; color: #F1F5F9;")
        self.coach_badge_lbl = QLabel(
            "领 450 积分体验 · 点击登录" if self._commercial else "● 本地 5ms 引擎运行中"
        )
        self.coach_badge_lbl.setStyleSheet("border: none; background: transparent; color: #2DD4BF; font-size: 11px;")
        sb_lay.addWidget(self.status_title_lbl)
        sb_lay.addWidget(self.coach_badge_lbl)
        tb.addWidget(self.status_box, 0, Qt.AlignmentFlag.AlignVCenter)

        min_btn = QPushButton("—")
        min_btn.setObjectName("WinCtrlBtn")
        min_btn.setFixedSize(28, 28)
        min_btn.clicked.connect(self.showMinimized)
        close_btn = QPushButton("×")
        close_btn.setObjectName("WinCloseBtn")
        close_btn.setFixedSize(28, 28)
        close_btn.setToolTip("最小化到托盘")
        close_btn.clicked.connect(self.hide)
        tb.addWidget(min_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        tb.addWidget(close_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(self.topbar)

        # === 2. Modern Segmented Mode Sub-Bar ===
        subbar = QFrame()
        subbar.setFixedHeight(40)
        subbar.setStyleSheet(
            "QFrame { background-color: rgba(13, 20, 36, 195); border-bottom: 1px solid rgba(148, 163, 184, 22); }"
        )
        sb = QHBoxLayout(subbar)
        sb.setContentsMargins(16, 0, 14, 0)
        sb.setSpacing(8)

        self.mode_normal_btn = HextechModeTab("26.23 常规模式", active=True)
        self.mode_normal_btn.clicked.connect(lambda: self._trigger_mode_switch(self._normal_patch, "normal", ""))
        self.mode_prism_btn = HextechModeTab("26.23 首次必棱彩", active=False)
        self.mode_prism_btn.clicked.connect(lambda: self._trigger_mode_switch(self._prism_patch, "first-prismatic", ""))
        self.mode_high_btn = HextechModeTab("26.22 前5%高分段", active=False)
        self.mode_high_btn.clicked.connect(lambda: self._trigger_mode_switch(self._high_band_patch, "normal", "high"))

        self.status_lbl = QLabel("数据加载中...")
        self.status_lbl.setStyleSheet("border: none; background: transparent; color: #94A3B8; font-size: 11px;")

        self.recap_btn = QPushButton("🏆 战报卡")
        self.recap_btn.setFixedHeight(26)
        self.recap_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.recap_btn.clicked.connect(self._handle_recap_clicked)
        self.set_recap_available(False)

        self.recap_settings_btn = QPushButton("⚙")
        self.recap_settings_btn.setFixedSize(26, 26)
        self.recap_settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.recap_settings_btn.setToolTip("自定义战报卡显示项与清晰度")
        self.recap_settings_btn.setStyleSheet(
            "QPushButton { background-color: rgba(24, 34, 54, 210); border: 1px solid rgba(148, 163, 184, 48); "
            "border-radius: 6px; padding: 0px; color: #94A3B8; font-size: 12px; font-weight: bold; }"
            "QPushButton:hover { border-color: #2DD4BF; color: #F8FAFC; background-color: rgba(30, 48, 72, 236); }"
            "QPushButton:pressed { background-color: rgba(15, 28, 46, 245); border-color: #5EEAD4; }"
        )
        self.recap_settings_btn.clicked.connect(self._handle_recap_settings_clicked)

        recap_group = QWidget(subbar)
        recap_group.setStyleSheet("background: transparent; border: none;")
        rg_lay = QHBoxLayout(recap_group)
        rg_lay.setContentsMargins(0, 0, 0, 0)
        rg_lay.setSpacing(4)
        rg_lay.addWidget(self.recap_btn)
        rg_lay.addWidget(self.recap_settings_btn)

        sb.addWidget(self.mode_normal_btn)
        sb.addWidget(self.mode_prism_btn)
        sb.addWidget(self.mode_high_btn)
        sb.addStretch(1)
        if not self._commercial:
            self.update_action = HextechActionButton("检查更新", height=26)
            self.update_action.clicked.connect(lambda: self._on_check_update and self._on_check_update())
            sb.addWidget(self.update_action)
        sb.addWidget(self.status_lbl)
        sb.addWidget(recap_group)
        root.addWidget(subbar)
        from hex_helper.setup.preflight import fullscreen_hint
        hint = fullscreen_hint(self._cfg.lol_install_dir)
        if hint:
            guide = QLabel(hint)
            guide.setStyleSheet("padding: 5px 16px; color: #FDE68A; background: #252332;")
            root.addWidget(guide)

        # === 3. Main Stacked Pages ===
        self.pages = QStackedWidget()
        self.pages.setStyleSheet("background: transparent;")
        root.addWidget(self.pages, 1)

        self._build_hero_browser_page()
        self._build_special_builds_page()
        self._build_coach_page()
        self._build_settings_page()
        self._build_lobby_scout_page()

        # === 4. Clean Modern Footer Action Bar ===
        footer = QFrame()
        footer.setFixedHeight(48)
        footer.setStyleSheet(
            "QFrame { background-color: rgba(9, 14, 24, 242); "
            "border-top: 1px solid rgba(148, 163, 184, 26); }"
        )
        fl = QHBoxLayout(footer)
        fl.setContentsMargins(16, 6, 12, 6)
        fl.setSpacing(8)

        self.cal_btn = HextechActionButton("校准三选一 F8", variant="gold", height=32)
        self.cal_btn.clicked.connect(lambda: self._on_open_calibration and self._on_open_calibration())
        sync_btn = HextechActionButton("同步最新数据", variant="gold", height=32)
        sync_btn.clicked.connect(lambda: self._on_sync_now and self._on_sync_now())
        self.feedback_btn = HextechActionButton("问题反馈", variant="gold", height=32)
        self.feedback_btn.setToolTip("遇到识别异常或报错？点击一键反馈并附带最近 20 局脱敏运行日志")
        self.feedback_btn.clicked.connect(lambda: self._on_open_feedback and self._on_open_feedback())
        if self._commercial:
            self.community_group_btn = HextechActionButton("玩家交流群", variant="gold", height=32)
            self.community_group_btn.setToolTip("付费用户可解锁官方玩家交流群（点击查看说明）")
            self.community_group_btn.clicked.connect(
                lambda: self._on_open_community_group and self._on_open_community_group()
            )
        self.footer_coach_btn = HextechActionButton("呼叫参谋推演 F6", variant="cyan", pointed_right=True, height=32)
        self.footer_coach_btn.setMinimumWidth(156)
        self.footer_coach_btn.clicked.connect(lambda: self._on_test_coach and self._on_test_coach())

        self.version_lbl = QLabel(f"v{APP_VERSION} · 26.23")
        self.version_lbl.setFont(display_font(9, bold=True, letter_spacing=0.6))
        self.version_lbl.setStyleSheet("border: none; background: transparent; color: #64748B;")
        grip = QSizeGrip(self)
        grip.setFixedSize(14, 14)

        self.advanced_layout.addWidget(self.cal_btn)
        fl.addWidget(sync_btn)
        fl.addWidget(self.feedback_btn)
        if self.community_group_btn is not None:
            fl.addWidget(self.community_group_btn)
        fl.addStretch(1)
        fl.addWidget(self.footer_coach_btn)
        fl.addSpacing(12)
        fl.addWidget(self.version_lbl)
        fl.addWidget(grip)
        root.addWidget(footer)

        self.footer_disclaimer_bar = QFrame()
        self.footer_disclaimer_bar.setFixedHeight(20)
        self.footer_disclaimer_bar.setStyleSheet(
            "QFrame { background-color: #070B14; border-top: 1px solid rgba(148, 163, 184, 18); }"
        )
        fdl = QHBoxLayout(self.footer_disclaimer_bar)
        fdl.setContentsMargins(16, 0, 16, 0)
        fdl.setSpacing(0)
        self.footer_disclaimer_lbl = QLabel(
            "提示：本助手基于对局数据库与 AI 能力开发，所有建议均源于大数据统计与 AI 推演，可能与个人游戏经验存在差异，仅供对局参考与娱乐体验。"
        )
        self.footer_disclaimer_lbl.setStyleSheet(
            "border: none; background: transparent; color: #7C8594; font-size: 10px;"
        )
        self.footer_disclaimer_lbl.setToolTip(
            "本助手基于对局统计数据库与 AI 能力开发，所有海克斯选卡、出装与战术建议均源于大数据统计及 AI 结合大数据的实时推演，可能与个人游戏经验或临场手感存在差异，仅供对局参考与娱乐体验（情绪价值），不构成胜率承诺。"
        )
        fdl.addWidget(self.footer_disclaimer_lbl, 1)
        root.addWidget(self.footer_disclaimer_bar)
        self.update_hotkeys_display(self._cfg.hotkeys)
        self._ui_ready = True

    def _handle_devlab_badge_clicked(self) -> None:
        self.devlab_badge_clicked.emit()
        if self._on_devlab_badge_clicked is not None:
            self._on_devlab_badge_clicked()

    def update_devlab_badge(self, status: dict[str, Any] | None) -> None:
        """Update topbar HextechDevLabBadge text, border state, and quota tooltip (no-op if disabled)."""
        if self.devlab_badge is None:
            return
        self.devlab_badge.update_status(status)

    def get_tracked_scrollbars(self) -> dict[str, QScrollBar]:
        """Return key internal vertical scrollbars for optional DevLab overflow observation."""
        result: dict[str, QScrollBar] = {}
        if hasattr(self, "detail_scroll") and self.detail_scroll is not None:
            result["lookup.detail"] = self.detail_scroll.verticalScrollBar()
        if hasattr(self, "coach_history_scroll") and self.coach_history_scroll is not None:
            result["lookup.coach_history"] = self.coach_history_scroll.verticalScrollBar()
        return result

    def _schedule_search_settled(self, query_len: int, result_count: int, zero_hit_query: str) -> None:
        if self._on_search_settled is None:
            return
        safe_zero = zero_hit_query[:24] if (result_count == 0 and zero_hit_query) else ""
        self._pending_search_payload = (max(0, int(query_len)), max(0, int(result_count)), safe_zero)
        if self._search_settle_timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(600)
            timer.timeout.connect(self._flush_search_settled)
            self._search_settle_timer = timer
        self._search_settle_timer.start(600)

    def _flush_search_settled(self) -> None:
        payload = self._pending_search_payload
        self._pending_search_payload = None
        if payload is None or self._on_search_settled is None or self._closed:
            return
        self._on_search_settled(*payload)

    def _safe_settings_snapshot(self) -> dict[str, Any]:
        """Collect only safe boolean/enum setting values (never secrets, API keys, proxy URLs, or paths)."""
        snap: dict[str, Any] = {
            "auto_peek_on_death": bool(self._cfg.auto_peek_on_death),
            "combo_overlay_enabled": bool(self._cfg.combo_overlay_enabled),
            "force_all_modes": bool(self._cfg.force_all_modes),
            "auto_trigger_coach": bool(self._cfg.auto_trigger_coach),
            "auto_first_prismatic_mode": bool(self._cfg.auto_first_prismatic_mode),
            "smart_picker_ai_gate": bool(self._cfg.smart_picker_ai_gate),
            "telemetry_enabled": bool(self._cfg.telemetry_enabled),
            "allow_screen_recording_overlays": bool(getattr(self._cfg, "allow_screen_recording_overlays", False)),
            "drawer_show_build_recs": bool(getattr(self._cfg, "drawer_show_build_recs", True)),
            "data_band_mode": str(getattr(self._cfg, "data_band_mode", "all") or "all"),
            "client_locale": normalize_client_locale(getattr(self._cfg, "client_locale", "zh_cn")),
            "coach_mode": str(self._cfg.coach_mode or ""),
            "coach_tier": str(self._cfg.coach_tier or ""),
        }
        if not self._commercial:
            snap["gemini_model"] = str(self._cfg.gemini_model or "")
            snap["gemini_thinking_level"] = str(self._cfg.gemini_thinking_level or "")
            snap["gemini_adaptive_thinking"] = bool(self._cfg.gemini_adaptive_thinking)
        return snap

    def _build_lock_all_notice_card(self, section_title: str) -> tuple[HextechInteractiveCard, QLabel, HextechActionButton]:
        card = HextechInteractiveCard("#F59E0B")
        card.setFixedWidth(540)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(32, 32, 32, 32)
        cl.setSpacing(14)
        cl.setAlignment(Qt.AlignmentFlag.AlignCenter)

        ttl = QLabel(f"◈ {section_title}已暂停访问")
        ttl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ttl.setFont(display_font(15, bold=True, letter_spacing=1.0))
        ttl.setStyleSheet("border: none; background: transparent; color: #FDE68A;")

        desc = QLabel("当前账号未登录或算力额度不足，请先登录或补充算力以解锁全部功能")
        desc.setWordWrap(True)
        desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        desc.setStyleSheet("border: none; background: transparent; color: #F0E6D2; font-size: 13px;")

        btn_row = QHBoxLayout()
        btn_row.setSpacing(12)
        btn_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
        act_btn = HextechActionButton("立即补充算力", variant="cyan", pointed_right=True, height=34)
        act_btn.setMinimumWidth(132)
        act_btn.clicked.connect(self._handle_cutoff_action)
        goto_btn = HextechActionButton("前往账号与算力页", variant="gold", height=34)
        goto_btn.setMinimumWidth(148)
        goto_btn.clicked.connect(lambda: self._switch_page(2, force=True))
        btn_row.addWidget(act_btn)
        btn_row.addWidget(goto_btn)

        cl.addWidget(ttl)
        cl.addWidget(desc)
        cl.addLayout(btn_row)
        card.hide()
        return card, desc, act_btn

    def _build_hero_browser_page(self) -> None:
        page = QWidget()
        outer_lay = QVBoxLayout(page)
        outer_lay.setContentsMargins(14, 12, 14, 12)
        outer_lay.setSpacing(8)

        # Gentle dismissible guest welcome strip (Tab 0 only for S0 unauthenticated, zero locks on heroes!)
        if self._commercial:
            nb = QFrame()
            nb.setFixedHeight(32)
            nb.setStyleSheet(
                "QFrame { background-color: rgba(6, 26, 40, 224); border: 1px solid rgba(10, 200, 185, 130); "
                "border-left: 3px solid #C8AA6E; border-radius: 2px; }"
            )
            nbl = QHBoxLayout(nb)
            nbl.setContentsMargins(10, 2, 8, 2)
            nbl.setSpacing(10)
            nl = QLabel("◈ 英雄大数据与本地 5ms 出装永久免费 · 新人注册即赠 450 积分（约 2 局智能 AI 开局定盘与精准散件）")
            nl.setStyleSheet("border: none; background: transparent; color: #E2D9C5; font-size: 11px; font-weight: bold;")
            claim_btn = HextechActionButton("免费领 450 积分", variant="cyan", height=22)
            claim_btn.clicked.connect(lambda: self._emit_core_action("register"))
            close_nb_btn = QPushButton("×")
            close_nb_btn.setFixedSize(20, 20)
            close_nb_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            close_nb_btn.setToolTip("永久关闭此提示")
            close_nb_btn.setStyleSheet(
                "QPushButton { background: transparent; border: none; color: #A09B8C; font-size: 13px; }"
                "QPushButton:hover { color: #F0E6D2; }"
            )
            close_nb_btn.clicked.connect(self._dismiss_newbie_welcome)
            nbl.addWidget(nl, 1)
            nbl.addWidget(claim_btn)
            nbl.addWidget(close_nb_btn)
            nb.setVisible(not self._cfg.newbie_banner_dismissed)
            self.newbie_welcome_bar = nb
            outer_lay.addWidget(nb)

        tel_notice = LegacyTelemetryNoticeBar(
            self,
            on_open_agreement=self._open_user_agreement_dialog,
            on_opt_out=self._handle_opt_out_telemetry_notice,
            on_acknowledge=self._handle_ack_telemetry_notice,
        )
        tel_notice.setVisible(should_show_legacy_telemetry_notice(self._cfg))
        self.legacy_telemetry_notice_bar = tel_notice
        outer_lay.addWidget(tel_notice)

        self.hero_browser_body = QWidget()
        self.hero_browser_body.setStyleSheet("background: transparent;")
        lay = QHBoxLayout(self.hero_browser_body)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(14)

        left_col = QVBoxLayout()
        left_col.setSpacing(8)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索英雄（中文名 / 称号）...")
        self.search_edit.setFixedHeight(36)
        self.search_edit.textChanged.connect(self._filter_heroes)
        self.hero_list = QListWidget()
        self.hero_list.setFixedWidth(242)
        self.hero_list.currentItemChanged.connect(self._on_hero_selected)
        attach_hextech_shadow(self.hero_list, blur_radius=16.0, y_offset=4.0)
        left_col.addWidget(self.search_edit)
        self.local_builds_combo = QComboBox()
        self.local_builds_combo.setObjectName("local_builds_combo")
        self.local_builds_combo.setFixedSize(242, 30)
        self.local_builds_combo.setMaxVisibleItems(12)
        # Native menu popups can ignore both the dark palette and the row limit.
        self.local_builds_combo.setStyleSheet("QComboBox { combobox-popup: 0; }")
        self.local_builds_combo.setView(QListView())
        self.local_builds_combo.view().setStyleSheet(
            "QListView {border:1px solid #36536C; background:#122337; color:#EDF4FA; padding:3px;}"
            "QListView::item {border:none; background:#122337; color:#CEDDEB; min-height:27px; padding-left:8px;}"
            "QListView::item:selected, QListView::item:hover {background:#17494C; color:#B3FFF0;}"
        )
        self.local_builds_combo.setToolTip("跳到本版本已有本机样本的玩法，按场次排序。不会更改常用玩法。"
                                          "\n赛后自动积累，也可以在「十人隐藏分」导入亲友的对局拼图。")
        self.local_builds_combo.activated.connect(self._jump_to_local_build)
        self.local_builds_combo.hide()
        left_col.addWidget(self.local_builds_combo)
        left_col.addWidget(self.hero_list, 1)
        lay.addLayout(left_col)

        self.detail_scroll = QScrollArea()
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.detail_scroll.viewport().setStyleSheet("background: transparent;")
        self.detail_container = QWidget()
        self.detail_container.setStyleSheet("background: transparent;")
        self.detail_lay = QVBoxLayout(self.detail_container)
        self.detail_lay.setContentsMargins(4, 2, 10, 10)
        self.detail_lay.setSpacing(10)
        self.detail_scroll.setWidget(self.detail_container)
        lay.addWidget(self.detail_scroll, 1)

        placeholder = QLabel("选一名英雄，看看不同玩法适合哪些海克斯和装备")
        placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        placeholder.setFont(display_font(12, bold=False, letter_spacing=0.6))
        placeholder.setStyleSheet("color: #64748B; padding: 60px;")
        self.detail_lay.addWidget(placeholder)

        self.hero_locked_card, self._hero_locked_desc_lbl, self._hero_locked_action_btn = (
            self._build_lock_all_notice_card("英雄速查")
        )
        outer_lay.addWidget(self.hero_browser_body, 1)
        outer_lay.addWidget(self.hero_locked_card, 1, Qt.AlignmentFlag.AlignCenter)
        self.pages.addWidget(page)

    def _build_special_builds_page(self) -> None:
        page = QWidget()
        outer_lay = QVBoxLayout(page)
        outer_lay.setContentsMargins(16, 14, 16, 14)
        outer_lay.setSpacing(0)

        self.special_builds_body = QWidget()
        self.special_builds_body.setStyleSheet("background: transparent;")
        lay = QHBoxLayout(self.special_builds_body)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(14)

        left = QVBoxLayout()
        left.setSpacing(8)
        self.special_search = QLineEdit()
        self.special_search.setPlaceholderText("搜索特殊海克斯 / 俗称 (如: 小蝴蝶 / 小蜜蜂 / 死亡之环 / 装甲冲击 / 没法力)...")
        self.special_search.setFixedHeight(34)
        self.special_search.textChanged.connect(self._filter_special_list)
        left.addWidget(self.special_search)

        # Category filter pills (全部 / 奶盾 / 灼烧 / 坦度 / 攻速暴击 / 蓝量 / 质变)
        cat_wrap = QWidget()
        cat_wrap.setStyleSheet("background: transparent;")
        cat_grid = QGridLayout(cat_wrap)
        cat_grid.setContentsMargins(0, 0, 0, 0)
        cat_grid.setSpacing(4)
        self._special_cat_btns: dict[str, QPushButton] = {}
        categories = ("全部", "奶盾", "灼烧", "坦度", "攻速暴击", "蓝量", "质变")
        for idx, cat in enumerate(categories):
            btn = QPushButton(cat)
            btn.setFixedHeight(24)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, c=cat: self._set_special_category(c))
            self._special_cat_btns[cat] = btn
            cat_grid.addWidget(btn, idx // 4, idx % 4)
        left.addWidget(cat_wrap)

        self.special_list = QListWidget()
        self.special_list.setFixedWidth(256)
        self.special_list.currentRowChanged.connect(self._on_special_selected)
        left.addWidget(self.special_list, 1)
        lay.addLayout(left)

        right_col = QVBoxLayout()
        right_col.setSpacing(10)
        self.special_detail_card = HextechInteractiveCard("#0AC8B9")
        dl = QVBoxLayout(self.special_detail_card)
        dl.setContentsMargins(16, 14, 16, 14)
        dl.setSpacing(9)

        self.sp_title_lbl = QLabel("请选择左侧特殊海克斯")
        self.sp_title_lbl.setFont(display_font(16, bold=True, letter_spacing=0.8))
        self.sp_title_lbl.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")

        self.sp_sub_lbl = QLabel("")
        self.sp_sub_lbl.setWordWrap(True)
        self.sp_sub_lbl.setStyleSheet("border: none; background: transparent; color: #0AC8B9; font-size: 12px; font-weight: bold;")

        self.sp_mech_lbl = QLabel("")
        self.sp_mech_lbl.setWordWrap(True)
        self.sp_mech_lbl.setStyleSheet("border: none; background: transparent; color: #E2E8F0; font-size: 13px;")

        self.sp_items_hdr = QLabel("◈ 26.23 专属推荐出装（本地引擎 + 参谋同步生效）")
        self.sp_items_hdr.setStyleSheet("border: none; background: transparent; color: #C8AA6E; font-weight: bold; font-size: 12px;")

        self.sp_items_icons_wrap = QWidget()
        self.sp_items_icons_wrap.setStyleSheet("background: transparent; border: none;")
        self.sp_items_icons_lay = QGridLayout(self.sp_items_icons_wrap)
        self.sp_items_icons_lay.setContentsMargins(0, 2, 0, 2)
        self.sp_items_icons_lay.setHorizontalSpacing(8)
        self.sp_items_icons_lay.setVerticalSpacing(6)

        self.sp_items_lbl = QLabel("")
        self.sp_items_lbl.setWordWrap(True)
        self.sp_items_lbl.setStyleSheet(
            "background-color: rgba(15, 23, 42, 220); border: 1px solid rgba(251, 191, 36, 95); "
            "border-radius: 8px; padding: 8px 12px; color: #FDE68A; font-size: 12px; font-weight: bold;"
        )

        self.sp_avoid_lbl = QLabel("")
        self.sp_avoid_lbl.setWordWrap(True)
        self.sp_avoid_lbl.setStyleSheet(
            "background-color: rgba(15, 28, 46, 210); border: 1px solid rgba(56, 189, 248, 85); "
            "border-radius: 8px; padding: 8px 12px; color: #E2E8F0; font-size: 12px;"
        )

        self.sp_tip_lbl = QLabel("")
        self.sp_tip_lbl.setWordWrap(True)
        self.sp_tip_lbl.setStyleSheet("border: none; background: transparent; color: #94A3B8; font-size: 12px;")

        dl.addWidget(self.sp_title_lbl)
        dl.addWidget(self.sp_sub_lbl)
        dl.addWidget(self.sp_mech_lbl)
        dl.addWidget(self.sp_items_hdr)
        dl.addWidget(self.sp_items_icons_wrap)
        dl.addWidget(self.sp_items_lbl)
        dl.addWidget(self.sp_avoid_lbl)
        dl.addWidget(self.sp_tip_lbl)
        right_col.addWidget(self.special_detail_card)

        db = get_special_augment_db()
        db_hint = QLabel(
            f"◈ 已加载 {len(db.entries)} 个 Patch {db.patch or '26.23'} 特殊海克斯流派配方"
            f" · 支持在 {get_app_data_dir() / 'special_augment_builds.json'} 增量自定义覆盖"
        )
        db_hint.setWordWrap(True)
        db_hint.setStyleSheet("color: #A09B8C; font-size: 11px;")
        right_col.addWidget(db_hint)
        right_col.addStretch(1)
        lay.addLayout(right_col, 1)

        self._special_entries: list[SpecialAugmentBuild] = []
        self._set_special_category("全部")

        self.special_locked_card, self._special_locked_desc_lbl, self._special_locked_action_btn = (
            self._build_lock_all_notice_card("特殊流派库")
        )
        outer_lay.addWidget(self.special_builds_body, 1)
        outer_lay.addWidget(self.special_locked_card, 1, Qt.AlignmentFlag.AlignCenter)
        self.pages.addWidget(page)

    @staticmethod
    def _matches_special_category(entry: SpecialAugmentBuild, cat: str) -> bool:
        if cat == "全部":
            return True
        blob = f"{entry.name} {entry.archetype} {entry.mechanic} {entry.playstyle_tip}"
        if cat == "奶盾":
            return any(k in blob for k in ("奶", "盾", "治疗", "护盾", "蝴蝶", "蜜蜂"))
        if cat == "灼烧":
            return any(k in blob for k in ("灼烧", "火焰", "烧", "持续伤害", "导管", "炎"))
        if cat == "坦度":
            return any(k in blob for k in ("坦", "护甲", "魔抗", "心之钢", "装甲", "生命值", "体型"))
        if cat == "攻速暴击":
            return any(k in blob for k in ("暴击", "攻速", "普攻", "特效", "射手", "穿甲"))
        if cat == "蓝量":
            return any(k in blob for k in ("法力", "蓝量", "蓝", "冷却", "技能急速"))
        if cat == "质变":
            return bool(entry.shifts_profile) or any(k in blob for k in ("质变", "转", "双修", "魔武", "变阵"))
        return True

    def _set_special_category(self, cat: str) -> None:
        self._special_category_filter = cat
        for c, btn in self._special_cat_btns.items():
            if c == cat:
                btn.setStyleSheet(
                    "QPushButton { background-color: rgba(20, 184, 166, 48); border: 1px solid #2DD4BF; "
                    "color: #F8FAFC; font-size: 11px; font-weight: bold; padding: 0px 6px; border-radius: 6px; }"
                )
            else:
                btn.setStyleSheet(
                    "QPushButton { background-color: rgba(15, 23, 42, 215); border: 1px solid rgba(148, 163, 184, 42); "
                    "color: #94A3B8; font-size: 11px; padding: 0px 6px; border-radius: 6px; }"
                    "QPushButton:hover { border-color: rgba(56, 189, 248, 130); color: #F8FAFC; }"
                )
        self._filter_special_list(self.special_search.text())

    def _filter_special_list(self, text: str) -> None:
        db = get_special_augment_db()
        clean_q = (text or "").strip()
        if not clean_q or self._store is None or self._store.client_locale == "zh_cn":
            base = db.search(clean_q)
        else:
            q_low = clean_q.lower()
            q_fold = t2s_normalize(q_low).lower()
            base_cn = {e.augment_id: e for e in db.search(clean_q)}
            base_fold = {e.augment_id: e for e in db.search(t2s_normalize(clean_q))}
            matched: list[SpecialAugmentBuild] = []
            seen_ids: set[str] = set()
            for e in db.all_entries():
                disp_nm = self._store.display_augment_name(e.augment_id, e.name)
                disp_low = disp_nm.lower()
                disp_fold = t2s_normalize(disp_nm).lower()
                if (
                    e.augment_id in base_cn
                    or e.augment_id in base_fold
                    or q_low in disp_low
                    or (q_fold and q_fold in disp_fold)
                ) and e.augment_id not in seen_ids:
                    seen_ids.add(e.augment_id)
                    matched.append(e)
            base = matched
        self._special_entries = [e for e in base if self._matches_special_category(e, self._special_category_filter)]
        self.special_list.clear()
        for e in self._special_entries:
            r_label = RARITY_COLORS.get(e.rarity, ("#C8AA6E", ""))[1]
            disp_nm = self._store.display_augment_name(e.augment_id, e.name) if self._store is not None else e.name
            alias_s = f" ({'/'.join(e.aliases[:2])})" if e.aliases else ""
            item = QListWidgetItem(f"[{r_label}] {disp_nm}{alias_s}")
            item.setData(Qt.ItemDataRole.UserRole, e.augment_id)
            if disp_nm != e.name:
                item.setToolTip(f"{disp_nm}（国服：{e.name}）")
            self.special_list.addItem(item)
        if self._special_entries:
            self.special_list.setCurrentRow(0)
        if self._ui_ready and self._on_search_settled is not None:
            clean = (text or "").strip()
            if clean != self._last_special_search_query:
                self._last_special_search_query = clean
                if clean:
                    cnt = len(self._special_entries)
                    self._schedule_search_settled(len(clean), cnt, clean[:24] if cnt == 0 else "")

    def _on_special_selected(self, row: int) -> None:
        if row < 0 or row >= len(self._special_entries):
            return
        e = self._special_entries[row]
        r_label = RARITY_COLORS.get(e.rarity, ("#C8AA6E", ""))[1]
        disp_nm = self._store.display_augment_name(e.augment_id, e.name) if self._store is not None else e.name
        aliases = f"  ·  俗称：{' / '.join(e.aliases)}" if e.aliases else ""
        self.sp_title_lbl.setText(f"{disp_nm}  [{r_label}]")
        tags = []
        if e.transformative:
            tags.append("⚡ 触发自动允许变阵")
        if e.allow_off_profile:
            tags.append("支持跨系出装豁免")
        if e.shifts_profile:
            tags.append(f"定位切至 {e.shifts_profile}")
        self.sp_sub_lbl.setText(f"流派：{e.archetype}{aliases}  |  {' · '.join(tags)}")
        self.sp_mech_lbl.setText(f"机制：{e.mechanic}")

        def _fmt_item(iid: str) -> str:
            if self._store is not None:
                info = self._store.get_item_info(iid)
                d_name = self._store.display_item_name(iid, info.name)
                return f"{d_name}({info.gold}G)" if info.gold > 0 else d_name
            return iid

        # Render real DDragon item icon strip for force_items + core_items
        while self.sp_items_icons_lay.count():
            it = self.sp_items_icons_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        ordered_ids: list[tuple[str, bool]] = [(i, True) for i in e.force_items]
        for i in e.core_items:
            if i not in e.force_items:
                ordered_ids.append((i, False))
        for idx_it, (iid, is_force) in enumerate(ordered_ids[:6]):
            cell = QFrame()
            border_c = "rgba(45, 212, 191, 140)" if is_force else "rgba(148, 163, 184, 52)"
            cell.setMinimumWidth(0)
            cell.setStyleSheet(
                f"QFrame {{ background-color: rgba(15, 23, 42, 228); border: 1px solid {border_c}; border-radius: 7px; }}"
            )
            cl = QHBoxLayout(cell)
            cl.setContentsMargins(6, 4, 8, 4)
            cl.setSpacing(6)
            ico = QLabel()
            ico.setFixedSize(26, 26)
            ico.setAlignment(Qt.AlignmentFlag.AlignCenter)
            pm = self._get_item_pixmap(iid, 24)
            nm_short = (
                self._store.display_item_name(iid, self._store.get_item_info(iid).name)
                if self._store
                else iid
            )
            if pm is not None:
                ico.setPixmap(pm)
            else:
                ico.setText(nm_short[:1])
                ico.setStyleSheet("color: #C8AA6E; font-weight: bold; font-size: 11px; border: none;")
            txt = QLabel(f"{'★' if is_force else ''}{nm_short}")
            txt.setMinimumWidth(0)
            txt.setStyleSheet(
                "border: none; background: transparent; color: #F0E6D2; font-size: 11px; font-weight: bold;"
                if is_force
                else "border: none; background: transparent; color: #CBD5E1; font-size: 11px;"
            )
            cl.addWidget(ico)
            cl.addWidget(txt, 1)
            self.sp_items_icons_lay.addWidget(cell, idx_it // 3, idx_it % 3)
        for col in range(3):
            self.sp_items_icons_lay.setColumnStretch(col, 1)
        self.sp_items_icons_wrap.setVisible(bool(ordered_ids))

        parts: list[str] = []
        if e.force_items:
            parts.append("【必出】" + " + ".join(_fmt_item(i) for i in e.force_items))
        if e.core_items:
            rest = [i for i in e.core_items if i not in e.force_items]
            if rest:
                parts.append("【核心】" + " › ".join(_fmt_item(i) for i in rest))
        if not parts:
            parts.append("按 26.23 全英雄实测绑定胜率榜动态匹配")
        self.sp_items_lbl.setText("\n".join(parts))
        self.sp_avoid_lbl.setText(f"出装要点：{e.avoid_note}")
        self.sp_tip_lbl.setText(f"打法思路：{e.playstyle_tip}")

    def _build_coach_page(self) -> None:
        if self._commercial:
            self._build_commercial_coach_page()
            return

        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(20, 14, 20, 14)
        lay.setSpacing(10)

        # Compact Top Status Banner with 1-click Collapse/Expand Config Toggle
        banner = HextechInteractiveCard("#0AC8B9")
        bl = QHBoxLayout(banner)
        bl.setContentsMargins(16, 10, 16, 10)
        left = QVBoxLayout()
        left.setSpacing(3)
        self.coach_page_status = QLabel("GEMINI 4 HYDROGEN · 独立 AI 参谋")
        self.coach_page_status.setFont(display_font(12, bold=True, letter_spacing=1.0))
        self.coach_page_status.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")
        self.gemini_conn_status_lbl = QLabel(self._format_initial_key_hint())
        self.gemini_conn_status_lbl.setWordWrap(True)
        self.gemini_conn_status_lbl.setStyleSheet("border: none; background: transparent; color: #0AC8B9; font-size: 11px;")
        left.addWidget(self.coach_page_status)
        left.addWidget(self.gemini_conn_status_lbl)
        bl.addLayout(left, 1)

        self.toggle_gemini_form_btn = HextechActionButton("修改配置", variant="gold", height=32)
        self.toggle_gemini_form_btn.setMinimumWidth(86)
        self.toggle_gemini_form_btn.clicked.connect(lambda: self.set_gemini_form_collapsed(not self._gemini_form_collapsed))
        bl.addWidget(self.toggle_gemini_form_btn)

        push_btn = HextechActionButton("立即推演 F6", variant="cyan", pointed_right=True, height=34)
        push_btn.clicked.connect(lambda: self._on_test_coach and self._on_test_coach())
        self.tab2_push_btn = push_btn
        bl.addWidget(push_btn)
        lay.addWidget(banner)

        # Collapsible Direct Gemini API Configuration Card (auto-collapsed once Key is saved!)
        self.gemini_config_card = HextechInteractiveCard("#C8AA6E")
        gl = QVBoxLayout(self.gemini_config_card)
        gl.setContentsMargins(16, 12, 16, 12)
        gl.setSpacing(9)

        g_hdr = QLabel("◈ AI 参谋后端配置（支持 Gemini 直连 / Antigravity CLI / OpenAI 兼容接口）")
        g_hdr.setFont(display_font(10, bold=True, letter_spacing=0.8))
        g_hdr.setStyleSheet("border: none; background: transparent; color: #C8AA6E;")
        gl.addWidget(g_hdr)

        row1 = QHBoxLayout()
        row1.setSpacing(10)

        m_lbl = QLabel("参谋模式：")
        m_lbl.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")
        self.coach_mode_combo = QComboBox()
        for code, label in (
            ("auto", "自动（优先 Gemini → OpenAI 兼容 → 外部桥接）"),
            ("gemini", "Gemini API 直连（官方 Key / 中转）"),
            ("agy_cli", "Antigravity CLI（本机 agy 登录态）"),
            ("openai", "OpenAI 兼容接口（DeepSeek / OpenRouter / 中转 / Ollama）"),
            ("antigravity", "仅外部本地桥接 (18421)"),
            ("off", "关闭 AI（仅本地 5ms 大数据引擎）"),
        ):
            self.coach_mode_combo.addItem(label, code)
        idx_mode = self.coach_mode_combo.findData(self._cfg.coach_mode)
        self.coach_mode_combo.setCurrentIndex(idx_mode if idx_mode >= 0 else 0)

        th_lbl = QLabel("思考深度：")
        th_lbl.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")
        self.gemini_thinking_combo = QComboBox()
        thinking_labels = {
            "medium": "medium（均衡 · 推荐）",
            "low": "low（低延迟）",
            "minimal": "minimal（极简 · 仅Flash）",
            "high": "high（高思考 · 运行时封顶medium）",
            "xhigh": "xhigh（已废弃 · 运行时封顶medium）",
        }
        for lvl in GEMINI_THINKING_LEVELS:
            self.gemini_thinking_combo.addItem(thinking_labels.get(lvl, lvl), lvl)
        idx_th = self.gemini_thinking_combo.findData(self._cfg.gemini_thinking_level)
        self.gemini_thinking_combo.setCurrentIndex(idx_th if idx_th >= 0 else 0)

        save_gemini_btn = HextechActionButton("保存配置", variant="gold", height=30)
        save_gemini_btn.clicked.connect(self._save_clicked)

        self.test_gemini_btn = HextechActionButton("测试连通性", variant="cyan", pointed_right=True, height=30)
        self.test_gemini_btn.clicked.connect(self._test_gemini_clicked)

        row1.addWidget(m_lbl)
        row1.addWidget(self.coach_mode_combo, 1)
        row1.addWidget(th_lbl)
        row1.addWidget(self.gemini_thinking_combo)
        row1.addWidget(save_gemini_btn)
        row1.addWidget(self.test_gemini_btn)
        gl.addLayout(row1)

        # Provider panel 1: Gemini API direct / relay
        self.gemini_fields_widget = QWidget()
        self.gemini_fields_widget.setStyleSheet("background: transparent; border: none;")
        g_lay = QVBoxLayout(self.gemini_fields_widget)
        g_lay.setContentsMargins(0, 2, 0, 0)
        g_lay.setSpacing(6)

        row_g1 = QHBoxLayout()
        row_g1.setSpacing(8)
        mod_lbl = QLabel("Gemini 模型：")
        mod_lbl.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")
        self.gemini_model_combo = QComboBox()
        self.gemini_model_combo.setEditable(True)
        for m in GEMINI_MODELS:
            self.gemini_model_combo.addItem(m)
        if self._cfg.gemini_model not in GEMINI_MODELS:
            self.gemini_model_combo.addItem(self._cfg.gemini_model)
        self.gemini_model_combo.setCurrentText(self._cfg.gemini_model)
        self.gemini_model_combo.setMinimumWidth(175)

        k_lbl = QLabel("API Key：")
        k_lbl.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")
        self.gemini_key_edit = QLineEdit(self._cfg.gemini_api_key)
        self.gemini_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.gemini_key_edit.setPlaceholderText("粘贴 AIza... Key（留空自动读取环境变量 GEMINI_API_KEY）")

        self.toggle_key_btn = HextechActionButton("显示", variant="gold", height=28)
        self.toggle_key_btn.setFixedWidth(54)
        self.toggle_key_btn.clicked.connect(self._toggle_api_key_visibility)

        row_g1.addWidget(mod_lbl)
        row_g1.addWidget(self.gemini_model_combo)
        row_g1.addWidget(k_lbl)
        row_g1.addWidget(self.gemini_key_edit, 1)
        row_g1.addWidget(self.toggle_key_btn)
        g_lay.addLayout(row_g1)

        row_base = QHBoxLayout()
        row_base.setSpacing(8)
        b_lbl = QLabel("Gemini 接口地址（可选）：")
        b_lbl.setStyleSheet("border: none; background: transparent; color: #C8AA6E;")
        self.gemini_base_url_edit = QLineEdit(getattr(self._cfg, "gemini_base_url", ""))
        self.gemini_base_url_edit.setPlaceholderText("留空走 Google 官方直连；填中转/反代地址如 https://your-relay.example.com（也可设 GEMINI_BASE_URL）")
        row_base.addWidget(b_lbl)
        row_base.addWidget(self.gemini_base_url_edit, 1)
        g_lay.addLayout(row_base)
        gl.addWidget(self.gemini_fields_widget)

        # Provider panel 2: Antigravity CLI (official headless mode)
        self.agy_fields_widget = QWidget()
        self.agy_fields_widget.setStyleSheet("background: transparent; border: none;")
        agy_lay = QVBoxLayout(self.agy_fields_widget)
        agy_lay.setContentsMargins(0, 2, 0, 0)
        agy_lay.setSpacing(6)

        row_agy = QHBoxLayout()
        row_agy.setSpacing(8)
        agy_path_lbl = QLabel("agy 路径（可选）：")
        agy_path_lbl.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")
        self.agy_cli_path_edit = QLineEdit(getattr(self._cfg, "agy_cli_path", ""))
        self.agy_cli_path_edit.setPlaceholderText("留空自动查找系统 PATH 中的 agy；需先在终端运行 agy 登录")

        agy_mod_lbl = QLabel("模型覆盖（可选）：")
        agy_mod_lbl.setStyleSheet("border: none; background: transparent; color: #C8AA6E;")
        self.agy_model_edit = QLineEdit(getattr(self._cfg, "agy_model", ""))
        self.agy_model_edit.setPlaceholderText("留空用默认模型，如 gemini-3-flash")
        self.agy_model_edit.setMinimumWidth(180)

        row_agy.addWidget(agy_path_lbl)
        row_agy.addWidget(self.agy_cli_path_edit, 1)
        row_agy.addWidget(agy_mod_lbl)
        row_agy.addWidget(self.agy_model_edit)
        agy_lay.addLayout(row_agy)
        gl.addWidget(self.agy_fields_widget)

        # Provider panel 3: OpenAI-compatible (/v1/chat/completions)
        from hex_helper.coach.external_providers import OPENAI_PRESET_MODELS

        self.openai_fields_widget = QWidget()
        self.openai_fields_widget.setStyleSheet("background: transparent; border: none;")
        oa_lay = QVBoxLayout(self.openai_fields_widget)
        oa_lay.setContentsMargins(0, 2, 0, 0)
        oa_lay.setSpacing(6)

        row_oa1 = QHBoxLayout()
        row_oa1.setSpacing(8)
        oa_url_lbl = QLabel("OpenAI Base URL：")
        oa_url_lbl.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")
        self.openai_base_url_edit = QLineEdit(getattr(self._cfg, "openai_base_url", ""))
        self.openai_base_url_edit.setPlaceholderText("如 https://api.deepseek.com/v1、https://openrouter.ai/api/v1 或 http://127.0.0.1:11434/v1")

        oa_mod_lbl = QLabel("模型：")
        oa_mod_lbl.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")
        self.openai_model_combo = QComboBox()
        self.openai_model_combo.setEditable(True)
        for om in OPENAI_PRESET_MODELS:
            self.openai_model_combo.addItem(om)
        cur_om = self._cfg.resolved_openai_model()
        if cur_om not in OPENAI_PRESET_MODELS:
            self.openai_model_combo.addItem(cur_om)
        self.openai_model_combo.setCurrentText(cur_om)
        self.openai_model_combo.setMinimumWidth(175)

        row_oa1.addWidget(oa_url_lbl)
        row_oa1.addWidget(self.openai_base_url_edit, 1)
        row_oa1.addWidget(oa_mod_lbl)
        row_oa1.addWidget(self.openai_model_combo)
        oa_lay.addLayout(row_oa1)

        row_oa2 = QHBoxLayout()
        row_oa2.setSpacing(8)
        oa_key_lbl = QLabel("OpenAI API Key：")
        oa_key_lbl.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")
        self.openai_key_edit = QLineEdit(getattr(self._cfg, "openai_api_key", ""))
        self.openai_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.openai_key_edit.setPlaceholderText("粘贴 sk-... Key（本地 Ollama 可留空；也支持环境变量 OPENAI_API_KEY）")

        self.toggle_openai_key_btn = HextechActionButton("显示", variant="gold", height=28)
        self.toggle_openai_key_btn.setFixedWidth(54)
        self.toggle_openai_key_btn.clicked.connect(self._toggle_openai_key_visibility)

        row_oa2.addWidget(oa_key_lbl)
        row_oa2.addWidget(self.openai_key_edit, 1)
        row_oa2.addWidget(self.toggle_openai_key_btn)
        oa_lay.addLayout(row_oa2)
        gl.addWidget(self.openai_fields_widget)

        self.coach_mode_combo.currentIndexChanged.connect(self._sync_coach_provider_fields_visibility)
        self._sync_coach_provider_fields_visibility()

        self.gemini_adaptive_chk = QCheckBox(
            "分场景自适应思考提速（三选一 low 极速 · 阵亡/选牌 medium 均衡 · 按 F6 用上方设定档位）"
        )
        self.gemini_adaptive_chk.setChecked(self._cfg.gemini_adaptive_thinking)
        gl.addWidget(self.gemini_adaptive_chk)

        lay.addWidget(self.gemini_config_card)
        self.set_gemini_form_collapsed(self._gemini_form_collapsed)

        lay.addWidget(self._build_coach_output_card(), 1)
        self.pages.addWidget(page)

    def _build_commercial_coach_page(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(18, 8, 18, 8)
        lay.setSpacing(6)

        self.account_card = HextechInteractiveCard("#0AC8B9")
        al = QVBoxLayout(self.account_card)
        al.setContentsMargins(14, 7, 14, 7)
        al.setSpacing(5)

        info_col = QVBoxLayout()
        info_col.setSpacing(2)
        self.coach_page_status = QLabel("云端 AI 实时参谋 · 待登录")
        self.coach_page_status.setFont(display_font(12, bold=True, letter_spacing=0.8))
        self.coach_page_status.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")

        user_row = QHBoxLayout()
        user_row.setContentsMargins(0, 0, 0, 0)
        user_row.setSpacing(10)
        self.account_user_lbl = QLabel("账号：未登录（登录后可使用云端 AI 参谋）")
        self.account_user_lbl.setStyleSheet("border: none; background: transparent; color: #C8AA6E; font-size: 12px; font-weight: bold;")
        self.account_group_btn = QPushButton("🔒 交流群（付费解锁）")
        self.account_group_btn.setFixedHeight(22)
        self.account_group_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.account_group_btn.clicked.connect(
            lambda: self._on_open_community_group and self._on_open_community_group()
        )
        self._refresh_community_group_ui(None)
        user_row.addWidget(self.account_user_lbl)
        user_row.addStretch(1)
        user_row.addWidget(self.account_group_btn)

        wallet_line = QHBoxLayout()
        wallet_line.setSpacing(14)
        self.account_balance_lbl = QLabel("余额：待登录同步")
        self.account_balance_lbl.setStyleSheet("border: none; background: transparent; color: #0AC8B9; font-size: 13px; font-weight: bold;")
        self.account_est_lbl = QLabel("基础大数据 / 3-4符文识别 / 组合路线 永久免费")
        self.account_est_lbl.setStyleSheet("border: none; background: transparent; color: #A09B8C; font-size: 11px;")
        wallet_line.addWidget(self.account_balance_lbl)
        wallet_line.addWidget(self.account_est_lbl)
        wallet_line.addStretch(1)

        info_col.addWidget(self.coach_page_status)
        info_col.addLayout(user_row)
        info_col.addLayout(wallet_line)
        al.addLayout(info_col)

        # Dedicated action row below account summary so buttons NEVER overlap at 940px minimum width
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.login_btn = HextechActionButton("登录 / 注册", variant="cyan", pointed_right=True, height=30)
        self.login_btn.clicked.connect(lambda: self._on_login_click and self._on_login_click())
        self.recharge_btn = HextechActionButton("补充算力", variant="gold", height=30)
        self.recharge_btn.clicked.connect(lambda: self._on_recharge_click and self._on_recharge_click())
        self.logout_btn = HextechActionButton("切换账号 / 退出", variant="gold", height=30)
        self.logout_btn.clicked.connect(lambda: self._on_logout_click and self._on_logout_click())
        self.logout_btn.hide()
        self.check_update_btn = HextechActionButton("检查更新", variant="gold", height=30)
        self.check_update_btn.clicked.connect(lambda: self._on_check_update and self._on_check_update())
        push_btn = HextechActionButton("立即推演 F6", variant="cyan", pointed_right=True, height=30)
        push_btn.clicked.connect(lambda: self._on_test_coach and self._on_test_coach())
        self.tab2_push_btn = push_btn

        for b in (self.login_btn, self.recharge_btn, self.logout_btn, self.check_update_btn):
            btn_row.addWidget(b)
        btn_row.addStretch(1)
        btn_row.addWidget(push_btn)
        al.addLayout(btn_row)

        # Auto / A / B Triple-Tier Segmented Switcher
        tier_row = QHBoxLayout()
        tier_row.setSpacing(6)
        tier_hdr = QLabel("AI 副驾档位：")
        tier_hdr.setStyleSheet("border: none; background: transparent; color: #C8AA6E; font-size: 11px; font-weight: bold;")
        self.tier_auto_btn = QPushButton("Auto 智能混合 (约320-400分/局)")
        self.tier_auto_btn.setToolTip(
            "推荐默认：开局简报与质变大变阵走旗舰推理档，日常反制走极速经济档；常规约 320-400 积分/局，会随游戏时长与按 F6 次数增加"
        )
        self.tier_a_btn = QPushButton("A档 · 节能 (约150-190分/局)")
        self.tier_a_btn.setToolTip(
            "全程走极速经济档，晚间及周末常规约 150-190 积分/局（工作日白天高峰 09:00-12:00 / 14:00-18:00 随算力峰谷浮动）"
        )
        self.tier_b_btn = QPushButton("B档 · 顶配旗舰 (土豪随意)")
        self.tier_b_btn.setToolTip(
            "全程拉满旗舰深度推理，常规约 900-1,300 积分/局，适合五排硬仗或不在乎消耗的玩家"
        )
        for tb in (self.tier_auto_btn, self.tier_a_btn, self.tier_b_btn):
            tb.setFixedHeight(26)
            tb.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tier_auto_btn.clicked.connect(lambda: self._handle_tier_clicked("auto"))
        self.tier_a_btn.clicked.connect(lambda: self._handle_tier_clicked("a"))
        self.tier_b_btn.clicked.connect(lambda: self._handle_tier_clicked("b"))

        tier_row.addWidget(tier_hdr)
        tier_row.addWidget(self.tier_auto_btn)
        tier_row.addWidget(self.tier_a_btn)
        tier_row.addWidget(self.tier_b_btn)
        tier_row.addStretch(1)
        al.addLayout(tier_row)

        # Compact single-line Free vs Paid + Auto hybrid tier boundary strip (eliminates 3x duplicate copy)
        self.tier_info_card = QFrame()
        self.tier_info_card.setStyleSheet(
            "QFrame { background-color: rgba(4, 14, 26, 210); border: 1px solid #463714; "
            "border-left: 2px solid #09C269; border-radius: 2px; }"
        )
        til = QVBoxLayout(self.tier_info_card)
        til.setContentsMargins(10, 4, 10, 4)
        til.setSpacing(2)
        self.tier_info_lbl = QLabel(
            "✓ 永久免费不锁：英雄大数据 / 3-4卡识别 / 组合路线 / 本地 5ms 出装  |  ◈ Auto 智能混合：开局定盘与质变走旗舰推理档，日常反制走极速经济档（约 320-400 积分/局，随时长增加 · 服务期内有效）"
        )
        self.tier_info_lbl.setWordWrap(True)
        self.tier_info_lbl.setStyleSheet(
            "border: none; background: transparent; color: #E2D9C5; font-size: 11px;"
        )
        til.addWidget(self.tier_info_lbl)
        al.addWidget(self.tier_info_card)

        self.update_status_lbl = QLabel("")
        self.update_status_lbl.setWordWrap(True)
        self.update_status_lbl.setStyleSheet("border: none; background: transparent; color: #A09B8C; font-size: 11px;")
        self.update_status_lbl.hide()
        al.addWidget(self.update_status_lbl)

        lay.addWidget(self.account_card)
        self.set_coach_tier(self._cfg.coach_tier)

        # Unified status / seal container: hosts either hard system gate bar or 3-column Hextech Seal shelf
        self.cutoff_banner = QFrame()
        self.cutoff_banner.setStyleSheet("QFrame { background: transparent; border: none; }")
        cb_outer = QVBoxLayout(self.cutoff_banner)
        cb_outer.setContentsMargins(0, 0, 0, 0)
        cb_outer.setSpacing(6)

        self.cutoff_gate_bar = QFrame()
        self.cutoff_gate_bar.setStyleSheet(
            "QFrame { background-color: rgba(6, 20, 34, 224); border: 1px solid #785A28; "
            "border-left: 3px solid #0AC8B9; border-radius: 2px; }"
        )
        cb_lay = QHBoxLayout(self.cutoff_gate_bar)
        cb_lay.setContentsMargins(12, 5, 12, 5)
        cb_lay.setSpacing(10)
        self.cutoff_banner_lbl = QLabel("本地 5ms 大数据持续免费护航 · 充能后立即唤醒云端 AI 参谋")
        self.cutoff_banner_lbl.setStyleSheet("border: none; background: transparent; color: #E2D9C5; font-size: 11px; font-weight: bold;")
        self.cutoff_action_btn = HextechActionButton("充能唤醒", variant="cyan", height=26)
        self.cutoff_action_btn.clicked.connect(self._handle_cutoff_action)
        cb_lay.addWidget(self.cutoff_banner_lbl, 1)
        cb_lay.addWidget(self.cutoff_action_btn)
        cb_outer.addWidget(self.cutoff_gate_bar)
        self.cutoff_banner.hide()
        lay.addWidget(self.cutoff_banner)

        # Independent 3-Column Hextech AI Core Seal Showcase Shelf (S0 claim / S2 weathered seal / S3 domino shatter)
        self.seal_shelf_wrap = QWidget()
        self.seal_shelf_wrap.setStyleSheet("background: transparent; border: none;")
        ss_lay = QHBoxLayout(self.seal_shelf_wrap)
        ss_lay.setContentsMargins(0, 0, 0, 0)
        ss_lay.setSpacing(8)
        self._lobby_seal_cards.clear()
        self._lobby_seals.clear()
        seal_specs = (
            ("opening_brief", "开局 10 人 5 秒定盘", "敌方威胁 · 海克斯目标 · 出门对策", "敌方 3AP + 高回血\n优先抗压装 + 抓突进卡"),
            ("augment_decision", "72 质变重构与焦灼选牌", "胜率胶着结合 10 人阵容拍板", "迷人蝴蝶 53.2% 胜出\n后续出装全盘切换特效流"),
            ("death_counter", "阵亡精准散件 & F6 急救", "按精确金币配双散件 + 团战站位", "1,650G 买湮灭宝珠+红水晶\n针对 8/2 剑魔留控断二段Q"),
        )
        for sid, stitle, ssub, skel_txt in seal_specs:
            scard = HextechPulseFrame()
            scard.setFixedHeight(82)
            scard.setStyleSheet(
                "QFrame { background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, "
                "stop:0 rgba(6, 30, 44, 230), stop:1 rgba(9, 20, 40, 232)); "
                "border: 1px solid #0397AB; border-top: 2px solid #C8AA6E; border-radius: 2px; }"
            )
            scl = QVBoxLayout(scard)
            scl.setContentsMargins(10, 6, 10, 6)
            scl.setSpacing(3)
            st_lbl = QLabel(f"◈ {stitle}")
            st_lbl.setFont(display_font(10, bold=True))
            st_lbl.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")
            sb_lbl = QLabel(skel_txt)
            sb_lbl.setWordWrap(True)
            sb_lbl.setStyleSheet("border: none; background: transparent; color: #CBD5E1; font-size: 10px;")
            scl.addWidget(st_lbl)
            scl.addWidget(sb_lbl, 1)

            seal = HextechSealOverlay(
                scard,
                seal_id=sid,
                title=stitle,
                subtitle=ssub,
                compact=False,
                allow_idle_ambient=True,
            )
            seal.unseal_settled.connect(lambda _s, c=scard: c.trigger_pulse("#0AC8B9", 400))
            seal.seal_clicked.connect(self._on_lobby_seal_clicked)
            self._lobby_seal_cards.append(scard)
            self._lobby_seals.append(seal)
            ss_lay.addWidget(scard, 1)
        self.seal_shelf_wrap.hide()
        lay.addWidget(self.seal_shelf_wrap)

        # Collapsed 26px active ribbon when AI core is unlocked (reclaims 70%+ vertical area for timeline!)
        self.seal_active_bar = QFrame()
        self.seal_active_bar.setFixedHeight(26)
        self.seal_active_bar.setStyleSheet(
            "QFrame { background-color: rgba(6, 26, 38, 215); border: 1px solid rgba(10, 200, 185, 130); "
            "border-left: 3px solid #C8AA6E; border-radius: 2px; }"
        )
        sabl = QHBoxLayout(self.seal_active_bar)
        sabl.setContentsMargins(10, 2, 10, 2)
        self.seal_active_lbl = QLabel("◈ 云端 AI 三重参谋已激活：开局 10 人定盘  ·  72 套质变重构  ·  阵亡精准双散件 & F6 急救")
        self.seal_active_lbl.setStyleSheet("border: none; background: transparent; color: #5EEAD4; font-size: 10px; font-weight: bold;")
        sabl.addWidget(self.seal_active_lbl, 1)
        self.seal_active_bar.hide()
        lay.addWidget(self.seal_active_bar)

        lay.addWidget(self._build_coach_output_card(), 1)
        self.pages.addWidget(page)

    def _build_coach_output_card(self) -> HextechInteractiveCard:
        # Match Coach Timeline & Live Output Viewport (reclaims 70% area for post-game review!)
        self.coach_output_card = HextechInteractiveCard("#0397AB")
        cl = QVBoxLayout(self.coach_output_card)
        cl.setContentsMargins(16, 12, 16, 12)
        cl.setSpacing(8)

        hdr_row = QHBoxLayout()
        ttl = QLabel("◈ 本局实时参谋推演时间轴（自动归档每次选牌与出装决策，便于赛后复盘）")
        ttl.setFont(display_font(11, bold=True, letter_spacing=1.0))
        ttl.setStyleSheet("border: none; background: transparent; color: #C8AA6E;")
        clear_hist_btn = QPushButton("清空记录")
        clear_hist_btn.setFixedHeight(22)
        clear_hist_btn.setStyleSheet(
            "QPushButton { padding: 0px 8px; font-size: 10px; color: #A09B8C; border: 1px solid #463714; background: transparent; }"
            "QPushButton:hover { color: #F0E6D2; border-color: #C8AA6E; }"
        )
        clear_hist_btn.clicked.connect(self._clear_coach_history)
        hdr_row.addWidget(ttl)
        hdr_row.addStretch(1)
        hdr_row.addWidget(clear_hist_btn)
        cl.addLayout(hdr_row)

        self.coach_page_body = QLabel("暂未收到参谋回写。进局开打、三选一或按 F6 后，此处将实时记录每一步推演与耗时。")
        self.coach_page_body.setWordWrap(True)
        self.coach_page_body.setStyleSheet(
            "background-color: rgba(1, 10, 19, 175); border: 1px solid rgba(10, 200, 185, 110); "
            "border-radius: 2px; padding: 8px 10px; color: #F0E6D2; font-size: 12px;"
        )
        cl.addWidget(self.coach_page_body)

        self.coach_history_scroll = QScrollArea()
        self.coach_history_scroll.setWidgetResizable(True)
        self.coach_history_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.coach_history_scroll.viewport().setStyleSheet("background: transparent;")
        self.coach_history_container = QWidget()
        self.coach_history_container.setStyleSheet("background: transparent;")
        self.coach_history_lay = QVBoxLayout(self.coach_history_container)
        self.coach_history_lay.setContentsMargins(0, 2, 4, 4)
        self.coach_history_lay.setSpacing(6)
        self.coach_history_lay.addStretch(1)
        self.coach_history_scroll.setWidget(self.coach_history_container)
        cl.addWidget(self.coach_history_scroll, 1)

        self.coach_disclaimer_lbl = QLabel(
            "免责声明：本助手基于对局统计数据库与 AI 能力开发，所有选卡与出装建议均源于大数据统计及 AI 推演，可能与个人游戏经验存在差异，仅供对局参考与娱乐体验。"
        )
        self.coach_disclaimer_lbl.setWordWrap(True)
        self.coach_disclaimer_lbl.setStyleSheet(
            "border: none; background: transparent; color: #7C8594; font-size: 10px;"
        )
        self.coach_disclaimer_lbl.setToolTip(
            "本助手基于对局统计数据库与 AI 能力开发，所有海克斯选卡、出装与战术建议均源于大数据统计及 AI 结合大数据的实时推演，可能与个人游戏经验或临场手感存在差异，仅供对局参考与娱乐体验（情绪价值），不构成胜率承诺。"
        )
        cl.addWidget(self.coach_disclaimer_lbl)

        return self.coach_output_card

    def set_gemini_form_collapsed(self, collapsed: bool) -> None:
        if self._commercial or self.gemini_config_card is None or self.toggle_gemini_form_btn is None:
            return
        self._gemini_form_collapsed = bool(collapsed)
        self.gemini_config_card.setVisible(not self._gemini_form_collapsed)
        self.toggle_gemini_form_btn.setText("修改配置" if self._gemini_form_collapsed else "收起配置")

    def _handle_recap_clicked(self) -> None:
        if self._recap_available and self._on_open_recap is not None:
            self._on_open_recap()

    def _handle_recap_settings_clicked(self) -> None:
        if self._on_open_recap_settings is not None:
            self._on_open_recap_settings()
        elif self._recap_available and self._on_open_recap is not None:
            self._on_open_recap()

    def set_recap_available(self, available: bool, summary: str = "") -> None:
        """Toggle the top bar post-match Hextech recap card button state & tooltip."""
        self._recap_available = bool(available)
        self._recap_summary = (summary or "").strip()
        self.recap_btn.setEnabled(self._recap_available)
        if self._recap_available:
            tip = "点击查看并一键复制本局海克斯战报图"
            if self._recap_summary:
                tip = f"{tip}\n{self._recap_summary}"
            self.recap_btn.setToolTip(tip)
            self.recap_btn.setStyleSheet(
                "QPushButton { background-color: rgba(200, 170, 110, 30); "
                "border: 1px solid #C8AA6E; border-radius: 6px; padding: 0px 10px; "
                "color: #F8FAFC; font-size: 11px; font-weight: bold; }"
                "QPushButton:hover { background-color: rgba(20, 184, 166, 56); "
                "border-color: #2DD4BF; color: #FFFFFF; }"
                "QPushButton:pressed { background-color: rgba(13, 148, 136, 90); }"
            )
        else:
            self.recap_btn.setToolTip("完成一局海克斯大乱斗后自动生成赛后战报卡")
            self.recap_btn.setStyleSheet(
                "QPushButton { background-color: rgba(15, 23, 42, 160); border: 1px solid rgba(148, 163, 184, 34); "
                "border-radius: 6px; padding: 0px 10px; color: #64748B; font-size: 11px; font-weight: bold; }"
            )

    def _refresh_account_balance_labels(self, wallet: dict[str, Any]) -> None:
        bal_credits = float(wallet.get("balance_credits") or 0.0)
        bal_cny = float(
            wallet.get("balance_cny")
            if wallet.get("balance_cny") is not None
            else (bal_credits / 1000.0)
        )
        norm_tier = self._cfg.coach_tier if self._cfg.coach_tier in ESTIMATED_CREDITS_PER_MATCH else "auto"
        est_auto = estimate_remaining_matches(bal_credits, "auto")
        est_a = estimate_remaining_matches(bal_credits, "a")
        est_b = estimate_remaining_matches(bal_credits, "b")
        self.account_balance_lbl.setText(
            f"{format_balance_match_friendly(bal_credits, norm_tier)} · ¥{bal_cny:.2f}"
        )
        self.account_est_lbl.setText(
            f"混合约 {est_auto} 局 · A档约 {est_a} 局 · B档约 {est_b} 局 · 服务期内有效"
        )

    def _handle_tier_clicked(self, tier: str) -> None:
        raw = (tier or "a").strip().lower()
        norm = raw if raw in ("a", "b", "auto") else "a"
        prev_tier = self._cfg.coach_tier
        self.set_coach_tier(norm)
        if self._on_settings_changed is not None and norm != prev_tier:
            self._on_settings_changed({"coach_tier": norm})
        if self._on_switch_tier:
            self._on_switch_tier(norm)

    def _on_status_box_clicked(self, event) -> None:
        if event is not None and event.button() != Qt.MouseButton.LeftButton:
            return
        if self._commercial:
            st = self._lifecycle.state if self._lifecycle is not None else None
            if st == CoreEnergyState.GUEST_UNCLAIMED:
                self._emit_core_action("register")
                return
            if st == CoreEnergyState.CORRODED_TRIAL_END:
                self._switch_page(2, force=True)
                self._emit_core_action("preview")
                return
            if st == CoreEnergyState.CORRODED_RETURNING:
                self._switch_page(2, force=True)
                self._emit_core_action("recharge")
                return
        self._switch_page(2, force=True)

    def _emit_core_action(self, action: str) -> None:
        if self._on_core_action is not None:
            self._on_core_action(action)
            return
        if action in ("register", "login") and self._on_login_click is not None:
            self._on_login_click()
        elif action in ("preview", "recharge") and self._on_recharge_click is not None:
            self._on_recharge_click()

    def _dismiss_newbie_welcome(self) -> None:
        self._cfg.newbie_banner_dismissed = True
        if self.newbie_welcome_bar is not None:
            self.newbie_welcome_bar.hide()
        if self._on_dismiss_newbie_banner is not None:
            self._on_dismiss_newbie_banner()

    def _record_acknowledged_notice(self, notice_id: str) -> None:
        notices = list(getattr(self._cfg, "acknowledged_notices", None) or ())
        if notice_id not in notices:
            notices.append(notice_id)
        self._cfg.acknowledged_notices = notices

    def _handle_ack_telemetry_notice(self) -> None:
        self._record_acknowledged_notice(LEGACY_TELEMETRY_NOTICE_ID)
        if self._on_ack_telemetry_notice is not None:
            self._on_ack_telemetry_notice()

    def _handle_opt_out_telemetry_notice(self) -> None:
        self._cfg.telemetry_enabled = False
        self._record_acknowledged_notice(LEGACY_TELEMETRY_NOTICE_ID)
        if hasattr(self, "telemetry_chk") and self.telemetry_chk is not None:
            was_blocked = self.telemetry_chk.blockSignals(True)
            try:
                self.telemetry_chk.setChecked(False)
            finally:
                self.telemetry_chk.blockSignals(was_blocked)
        if self._on_opt_out_telemetry is not None:
            self._on_opt_out_telemetry()

    def refresh_legacy_telemetry_notice(self, wallet: dict[str, Any] | None = None) -> None:
        if isinstance(wallet, dict):
            self._account_wallet = dict(wallet)
        effective_wallet = wallet if wallet is not None else getattr(self, "_account_wallet", None)
        if self.legacy_telemetry_notice_bar is not None:
            self.legacy_telemetry_notice_bar.setVisible(
                should_show_legacy_telemetry_notice(self._cfg, effective_wallet)
            )

    def open_seal_sandbox(self) -> None:
        dlg = HextechSealSandboxDialog(parent=self)
        dlg.exec()

    def set_game_active(self, active: bool) -> None:
        """Freeze lobby seal idle dust timer during live LOL games to guarantee 0 FPS overhead."""
        for seal in self._lobby_seals:
            seal.set_game_active(active)

    def _on_lobby_seal_clicked(self, seal_id: str, mode_val: str) -> None:
        if mode_val == SealMode.CHARGED_READY.value:
            self.trigger_domino_unseal(starting_seal_id=seal_id)
            return
        if mode_val == SealMode.GUEST_CLAIM.value:
            self._emit_core_action("register")
        elif mode_val == SealMode.RETURNING_DORMANT.value:
            self._emit_core_action("recharge")
        else:
            self._emit_core_action("preview")

    def trigger_domino_unseal(self, starting_seal_id: str = "") -> None:
        """Trigger 90ms-staggered domino shatter across all 3 lobby AI core seals, then settle into active bar."""
        if not self._lobby_seals:
            return
        self._domino_unseal_in_progress = True
        ordered: list[HextechSealOverlay] = []
        for s in self._lobby_seals:
            if s.seal_id == starting_seal_id:
                ordered.insert(0, s)
            else:
                ordered.append(s)

        delay = 0
        for idx, seal in enumerate(ordered):
            if seal.mode == SealMode.UNSEALING:
                delay = max(delay, 90)
                continue
            if idx == 0 and starting_seal_id and seal.seal_id == starting_seal_id:
                delay = 90
                continue
            QTimer.singleShot(delay, lambda s=seal: s.play_unseal(fast=False))
            delay += 90

        total_wait_ms = max(760, delay + 720)
        QTimer.singleShot(total_wait_ms, self._finish_domino_unseal)

    def _finish_domino_unseal(self) -> None:
        self._domino_unseal_in_progress = False
        if self._closed:
            return
        if self.seal_shelf_wrap is not None:
            self.seal_shelf_wrap.hide()
        if hasattr(self, "cutoff_banner") and self.cutoff_banner is not None and not self._cutoff_code:
            self.cutoff_banner.hide()
        if self.seal_active_bar is not None:
            self.seal_active_bar.show()
        self.status_box.trigger_pulse("#0AC8B9", 520)
        if self._on_unseal_complete is not None:
            self._on_unseal_complete()

    def _style_cutoff_banner(self, *, is_system_gate: bool) -> None:
        if not hasattr(self, "cutoff_gate_bar") or self.cutoff_gate_bar is None:
            return
        if is_system_gate:
            self.cutoff_gate_bar.setStyleSheet(
                "QFrame { background-color: rgba(120, 28, 28, 215); border: 1px solid #F59E0B; border-radius: 2px; }"
            )
            self.cutoff_banner_lbl.setStyleSheet(
                "border: none; background: transparent; color: #FEF3C7; font-size: 11px; font-weight: bold;"
            )
        else:
            self.cutoff_gate_bar.setStyleSheet(
                "QFrame { background-color: rgba(6, 20, 34, 224); border: 1px solid #785A28; "
                "border-left: 3px solid #0AC8B9; border-radius: 2px; }"
            )
            self.cutoff_banner_lbl.setStyleSheet(
                "border: none; background: transparent; color: #E2D9C5; font-size: 11px; font-weight: bold;"
            )

    def set_core_lifecycle(self, snapshot: CoreLifecycleSnapshot | None) -> None:
        """Synchronize topbar clickable status card, Tab 0 welcome strip, and Tab 2 3-card seal shelf."""
        if not self._commercial:
            return
        self._lifecycle = snapshot
        if snapshot is None:
            return

        st = snapshot.state
        if self.newbie_welcome_bar is not None:
            show_nb = (
                st == CoreEnergyState.GUEST_UNCLAIMED
                and not self._cfg.newbie_banner_dismissed
                and not snapshot.snoozed
                and not self._is_full_locked
            )
            self.newbie_welcome_bar.setVisible(show_nb)

        if self.seal_shelf_wrap is None or self.seal_active_bar is None:
            return
        if self._domino_unseal_in_progress:
            return

        if st in (CoreEnergyState.SYSTEM_GATE, CoreEnergyState.DISABLED_BY_USER, CoreEnergyState.SYNCING):
            self.seal_shelf_wrap.hide()
            self.seal_active_bar.hide()
            if hasattr(self, "cutoff_gate_bar"):
                self.cutoff_gate_bar.setVisible(st == CoreEnergyState.SYSTEM_GATE)
            return

        if st == CoreEnergyState.GUEST_UNCLAIMED:
            self.seal_active_bar.hide()
            for seal in self._lobby_seals:
                seal.set_snoozed(snapshot.snoozed)
                seal.set_seal_mode(SealMode.GUEST_CLAIM, cta_text="领 450 积分")
            self.seal_shelf_wrap.setVisible(not self._is_full_locked)
            if hasattr(self, "cutoff_gate_bar"):
                self.cutoff_gate_bar.setVisible(self._is_full_locked)
            self.cutoff_banner.show()
            self.coach_badge_lbl.setText("◇ 领 450 积分体验 · 点击登录")
            self.coach_badge_lbl.setStyleSheet(
                "border: none; background: transparent; color: #5EEAD4; font-size: 11px; font-weight: bold;"
            )
        elif st == CoreEnergyState.CORRODED_TRIAL_END:
            self.seal_active_bar.hide()
            for seal in self._lobby_seals:
                seal.set_snoozed(snapshot.snoozed)
                seal.set_seal_mode(SealMode.CORRODED, cta_text="查看实战差异")
            self.seal_shelf_wrap.setVisible(not self._is_full_locked)
            if hasattr(self, "cutoff_gate_bar"):
                self.cutoff_gate_bar.setVisible(self._is_full_locked)
            self.cutoff_banner.show()
            self.coach_badge_lbl.setText("◇ 核心休眠封印 · 点击充能")
            self.coach_badge_lbl.setStyleSheet(
                "border: none; background: transparent; color: #C8AA6E; font-size: 11px; font-weight: bold;"
            )
        elif st == CoreEnergyState.CORRODED_RETURNING:
            self.seal_active_bar.hide()
            for seal in self._lobby_seals:
                seal.set_snoozed(snapshot.snoozed)
                seal.set_seal_mode(SealMode.RETURNING_DORMANT, cta_text="快速补能")
            self.seal_shelf_wrap.setVisible(not self._is_full_locked)
            if hasattr(self, "cutoff_gate_bar"):
                self.cutoff_gate_bar.setVisible(self._is_full_locked)
            self.cutoff_banner.show()
            self.coach_badge_lbl.setText("◇ 核心待补能 · 点击续充")
            self.coach_badge_lbl.setStyleSheet(
                "border: none; background: transparent; color: #C8AA6E; font-size: 11px; font-weight: bold;"
            )
        elif st == CoreEnergyState.READY_TO_UNSEAL:
            self.seal_active_bar.hide()
            for seal in self._lobby_seals:
                seal.set_snoozed(False)
                seal.set_seal_mode(
                    SealMode.CHARGED_READY,
                    subtitle="能量已注入 · 点击击碎封印",
                    cta_text="✦ 点击破封",
                )
            self.seal_shelf_wrap.setVisible(not self._is_full_locked)
            self.cutoff_banner.hide()
            self.coach_badge_lbl.setText(f"✦ 核心已充能 · 约剩{snapshot.est_matches}局 · 点此破封")
            self.coach_badge_lbl.setStyleSheet(
                "border: none; background: transparent; color: #0AC8B9; font-size: 11px; font-weight: bold;"
            )
        else:
            # S1 (TRIAL_ACTIVE / TRIAL_LOW) or S4 (ACTIVE_PAID / PAID_LOW): compact 26px active ribbon
            for seal in self._lobby_seals:
                seal.set_seal_mode(SealMode.UNLOCKED)
            self.seal_shelf_wrap.hide()
            if hasattr(self, "cutoff_gate_bar"):
                self.cutoff_gate_bar.show()
            self.cutoff_banner.hide()
            if st == CoreEnergyState.TRIAL_LOW:
                self.seal_active_lbl.setText(
                    f"✦ 免费体验核心余能（约剩 {snapshot.est_matches} 局）· 本局结束后 AI 将休眠，本地 5ms 永久免费"
                )
                self.seal_active_lbl.setStyleSheet(
                    "border: none; background: transparent; color: #FDE68A; font-size: 10px; font-weight: bold;"
                )
            elif st == CoreEnergyState.PAID_LOW:
                self.seal_active_lbl.setText(
                    f"✦ 云端 AI 三重参谋运行中（约剩 {snapshot.est_matches} 局 · 点击右上角或上方按钮随时续充）"
                )
                self.seal_active_lbl.setStyleSheet(
                    "border: none; background: transparent; color: #FDE68A; font-size: 10px; font-weight: bold;"
                )
            else:
                self.seal_active_lbl.setText(
                    "◈ 云端 AI 三重参谋已激活：开局 10 人定盘  ·  72 套质变重构  ·  阵亡精准双散件 & F6 急救"
                )
                self.seal_active_lbl.setStyleSheet(
                    "border: none; background: transparent; color: #5EEAD4; font-size: 10px; font-weight: bold;"
                )
            self.seal_active_bar.show()

    def _handle_cutoff_action(self) -> None:
        if self._cutoff_code in ("SERVICE_LOCKED", "CLIENT_UPDATE_REQUIRED"):
            if self._on_check_update:
                self._on_check_update()
        elif self._cutoff_code == "NOT_LOGGED_IN":
            if self._on_login_click:
                self._on_login_click()
        else:
            if self._on_recharge_click:
                self._on_recharge_click()

    def update_pricing_summary(self, pricing: dict[str, Any] | None) -> None:
        if not isinstance(pricing, dict) or self.tier_a_btn is None or self.tier_b_btn is None:
            return
        try:
            a_in = pricing.get("tier_a_input_credits_per_1k")
            a_out = pricing.get("tier_a_output_credits_per_1k")
            b_in = pricing.get("input_credits_per_1k")
            b_out = pricing.get("output_credits_per_1k")
            if a_in is not None and a_out is not None:
                self.tier_a_btn.setToolTip(
                    f"全程极速 DeepSeek 模型，约 2 毛/局（{a_in:g} / {a_out:g} 积分/1K tokens）"
                )
            if b_in is not None and b_out is not None:
                self.tier_b_btn.setToolTip(
                    f"全程顶配 Gemini 旗舰推理，约 1.1 元/局（{b_in:g} / {b_out:g} 积分/1K tokens）"
                )
        except Exception:
            pass

    def set_coach_tier(self, tier: str) -> None:
        raw = (tier or "a").strip().lower()
        norm = raw if raw in ("a", "b", "auto") else "a"
        self._cfg.coach_tier = norm
        if self.tier_a_btn is None or self.tier_b_btn is None:
            return
        active_qss = (
            "QPushButton { background-color: rgba(10, 200, 185, 58); border: 1px solid #0AC8B9; "
            "color: #F0E6D2; font-weight: bold; font-size: 11px; padding: 0px 10px; border-radius: 2px; }"
        )
        idle_qss = (
            "QPushButton { background-color: rgba(8, 18, 32, 195); border: 1px solid #463714; "
            "color: #A09B8C; font-size: 11px; padding: 0px 10px; border-radius: 2px; }"
            "QPushButton:hover { border-color: #C8AA6E; color: #F0E6D2; }"
        )
        if self.tier_auto_btn is not None:
            self.tier_auto_btn.setStyleSheet(active_qss if norm == "auto" else idle_qss)
        self.tier_a_btn.setStyleSheet(active_qss if norm == "a" else idle_qss)
        self.tier_b_btn.setStyleSheet(active_qss if norm == "b" else idle_qss)
        if (
            self._commercial
            and self._account_username
            and isinstance(self._account_wallet, dict)
            and hasattr(self, "account_balance_lbl")
        ):
            self._refresh_account_balance_labels(self._account_wallet)
            if not self._cutoff_code:
                bal_credits = float(self._account_wallet.get("balance_credits") or 0.0)
                est_cur = estimate_remaining_matches(bal_credits, norm)
                tier_lbl = {"auto": "智能混合", "b": "B档旗舰", "a": "A档极速"}.get(norm, "智能混合")
                tier_short = {"auto": "智能", "b": "B档", "a": "A档"}.get(norm, "智能")
                uname_compact = (
                    (self._account_username[:8] + "…")
                    if len(self._account_username) > 8
                    else self._account_username
                )
                self.coach_page_status.setText(f"云端 AI 实时参谋 · ● {tier_lbl}已就绪")
                self.coach_badge_lbl.setText(f"● {uname_compact} · 约剩{est_cur}局 · {tier_short}")
                self.coach_badge_lbl.setToolTip(
                    f"{self._account_username} · {format_balance_match_friendly(bal_credits, norm)} · {tier_lbl}"
                )

    def _apply_lock_all_ui(
        self,
        locked: bool,
        *,
        reason: str = "",
        code: str = "",
        update_available: bool | None = None,
    ) -> None:
        self._is_full_locked = bool(self._commercial and locked)
        if update_available is not None:
            self._update_available = bool(update_available)
        self.hero_browser_body.setVisible(not self._is_full_locked)
        self.hero_locked_card.setVisible(self._is_full_locked)
        self.special_builds_body.setVisible(not self._is_full_locked)
        self.special_locked_card.setVisible(self._is_full_locked)

        if len(self.nav_btns) >= 2:
            self.nav_btns[0].setEnabled(not self._is_full_locked)
            self.nav_btns[1].setEnabled(not self._is_full_locked)
        self.mode_normal_btn.setEnabled(not self._is_full_locked)
        self.mode_prism_btn.setEnabled(not self._is_full_locked)
        self.mode_high_btn.setEnabled(not self._is_full_locked)

        if self._is_full_locked:
            eff_code = code or self._cutoff_code or "INSUFFICIENT_CREDITS"
            if eff_code == "SERVICE_LOCKED":
                msg = reason or "服务维护升级中，请稍候或更新至最新版本"
                btn_txt = "立即更新" if self._update_available else "刷新状态 / 检查更新"
                show_btn = True
            elif eff_code == "CLIENT_UPDATE_REQUIRED":
                msg = reason or "当前版本已停用，请立即更新至最新版本"
                btn_txt = "立即更新"
                show_btn = True
            elif eff_code == "NOT_LOGGED_IN":
                msg = reason or "当前策略要求先登录 HexHelper 账号以解锁本地查表与云端 AI 参谋"
                btn_txt = "登录 / 注册"
                show_btn = True
            elif eff_code == "ACCOUNT_DISABLED":
                msg = reason or "当前账号已被限制，功能已暂停使用"
                btn_txt = ""
                show_btn = False
            else:
                msg = reason or "当前账号算力额度不足，全功能已锁定 · 请补充算力后立即解锁"
                btn_txt = "立即补充算力"
                show_btn = True
            self._hero_locked_desc_lbl.setText(msg)
            self._special_locked_desc_lbl.setText(msg)
            self._hero_locked_action_btn.setText(btn_txt)
            self._special_locked_action_btn.setText(btn_txt)
            self._hero_locked_action_btn.setVisible(show_btn)
            self._special_locked_action_btn.setVisible(show_btn)
            if self.pages.currentIndex() in (0, 1):
                self._switch_page(2, force=True)

    def _refresh_community_group_ui(self, wallet: dict[str, Any] | None) -> None:
        if not self._commercial:
            return
        unlocked = is_paid_community_unlocked(wallet)
        qq = resolve_community_qq_group(wallet) if unlocked else ""
        if unlocked and qq:
            if self.account_group_btn is not None:
                self.account_group_btn.setText(f"◈ 交流群：{qq}")
                self.account_group_btn.setToolTip(
                    f"已解锁付费玩家交流群 QQ：{qq}（点击弹窗一键复制群号）"
                )
                self.account_group_btn.setStyleSheet(
                    "QPushButton { background-color: rgba(10, 200, 185, 34); border: 1px solid #0AC8B9; "
                    "border-radius: 2px; padding: 0px 10px; color: #5EEAD4; font-size: 11px; font-weight: bold; }"
                    "QPushButton:hover { background-color: rgba(10, 200, 185, 58); color: #FFFFFF; }"
                )
            if self.community_group_btn is not None:
                self.community_group_btn.setToolTip(
                    f"已解锁付费玩家交流群 QQ：{qq}（点击弹窗查看与一键复制）"
                )
        else:
            if self.account_group_btn is not None:
                self.account_group_btn.setText("🔒 交流群（付费解锁）")
                self.account_group_btn.setToolTip(
                    "完成任意一笔算力充值即可解锁 QQ 交流群（无注册门槛防脚本刷群策略，点击查看详情）"
                )
                self.account_group_btn.setStyleSheet(
                    "QPushButton { background-color: rgba(9, 20, 40, 210); border: 1px solid #785A28; "
                    "border-radius: 2px; padding: 0px 10px; color: #C8AA6E; font-size: 11px; font-weight: bold; }"
                    "QPushButton:hover { border-color: #C8AA6E; color: #F0E6D2; background-color: rgba(18, 34, 58, 230); }"
                )
            if self.community_group_btn is not None:
                self.community_group_btn.setToolTip(
                    "付费用户可解锁官方玩家交流群（点击查看说明）"
                )

    def set_account_state(
        self,
        username: str | None,
        wallet: dict[str, Any] | None,
        tier: str = "a",
        cutoff_reason: str = "",
        cutoff_code: str = "",
        cutoff_policy: str | None = None,
        update_available: bool = False,
    ) -> None:
        if not self._commercial or self.account_card is None:
            return
        self._account_username = username
        self._account_wallet = dict(wallet) if isinstance(wallet, dict) else None
        self.refresh_legacy_telemetry_notice(self._account_wallet)
        self._update_available = bool(update_available)
        self.set_coach_tier(tier)

        pol = str(
            cutoff_policy
            if cutoff_policy is not None
            else ((wallet or {}).get("cutoff_policy") or "")
        ).strip().lower()
        if pol in ("ai_only", "lock_all"):
            self._cutoff_policy = pol

        logged_in = bool(username)
        self.login_btn.setVisible(not logged_in)
        self.logout_btn.setVisible(logged_in)
        self._refresh_community_group_ui(wallet if (logged_in and isinstance(wallet, dict)) else None)

        if cutoff_code in ("SERVICE_LOCKED", "CLIENT_UPDATE_REQUIRED"):
            self._cutoff_code = cutoff_code
            if logged_in and isinstance(wallet, dict):
                self.account_user_lbl.setText(f"账号：{username}")
                self._refresh_account_balance_labels(wallet)
            elif logged_in:
                self.account_user_lbl.setText(f"账号：{username}")
                self.account_balance_lbl.setText("余额：-")
                self.account_est_lbl.setText("服务维护或版本升级中")
            else:
                self.account_user_lbl.setText("账号：未登录")
                self.account_balance_lbl.setText("余额：-")
                self.account_est_lbl.setText("服务维护或版本升级中")

            is_lock = cutoff_code == "SERVICE_LOCKED"
            default_msg = (
                "服务维护升级中，请稍候或更新至最新版本"
                if is_lock
                else "当前版本已停用，请立即更新至最新版本"
            )
            banner_msg = (cutoff_reason or "").strip() or default_msg
            self.coach_page_status.setText("云端服务维护锁定" if is_lock else "客户端需要强制更新")
            self.coach_badge_lbl.setText("● 服务维护锁定" if is_lock else "● 需强制更新")
            self.coach_badge_lbl.setStyleSheet(
                "border: none; background: transparent; color: #F87171; font-size: 11px; font-weight: bold;"
            )
            self.cutoff_banner_lbl.setText(banner_msg)
            self._style_cutoff_banner(is_system_gate=True)
            self.cutoff_action_btn.setText(
                "立即更新" if (self._update_available or not is_lock) else "刷新状态 / 检查更新"
            )
            self.cutoff_action_btn.setVisible(True)
            self.cutoff_banner.show()
            self._apply_lock_all_ui(
                True,
                reason=banner_msg,
                code=cutoff_code,
                update_available=self._update_available,
            )
            return

        if not logged_in:
            self._cutoff_code = cutoff_code or "NOT_LOGGED_IN"
            full_locked = self._cutoff_policy == "lock_all"
            self.account_user_lbl.setText("账号：未登录")
            self.account_balance_lbl.setText("初始晶核：注册即赠 450 积分（约 1.5-2 局体验）")
            self.account_est_lbl.setText(
                "当前策略要求登录后解锁全部功能"
                if full_locked
                else "国内节点直连 · 按量分摊算力 · 服务期内有效"
            )
            self.coach_page_status.setText("云端 AI 实时参谋 · 初始晶核待认领")
            self.coach_badge_lbl.setText(
                "● 未登录 · 功能已锁定" if full_locked else "◇ 领 450 积分体验 · 点击登录"
            )
            self.coach_badge_lbl.setStyleSheet(
                f"border: none; background: transparent; color: {'#F59E0B' if full_locked else '#5EEAD4'}; font-size: 11px; font-weight: bold;"
            )
            self._style_cutoff_banner(is_system_gate=full_locked)
            self.cutoff_banner_lbl.setText(
                cutoff_reason
                or (
                    "请先登录 HexHelper 账号以解锁全部功能"
                    if full_locked
                    else "新用户 10 秒注册即赠 450 积分（约 2 局智能 AI）· 本地大数据引擎永久免费"
                )
            )
            self.cutoff_action_btn.setText("领 450 积分")
            self.cutoff_action_btn.setVisible(True)
            self.cutoff_banner.show()
            self._apply_lock_all_ui(
                full_locked,
                reason=self.cutoff_banner_lbl.text(),
                code=self._cutoff_code,
            )
            return

        if wallet is None and not cutoff_reason:
            self._cutoff_code = ""
            self.account_user_lbl.setText(f"账号：{username}")
            self.account_balance_lbl.setText("积分余额：同步中...")
            self.account_est_lbl.setText("预计可推演：正在获取账户信息...")
            self.coach_page_status.setText("云端 AI 实时参谋 · 同步账户中...")
            self.coach_badge_lbl.setText(f"● {username} · 同步中...")
            self.coach_badge_lbl.setStyleSheet(
                "border: none; background: transparent; color: #FBBF24; font-size: 11px; font-weight: bold;"
            )
            self.cutoff_banner.hide()
            self._apply_lock_all_ui(False)
            return

        w = wallet or {}
        bal_credits = float(w.get("balance_credits") or 0.0)
        ai_cutoff = bool(cutoff_reason or w.get("ai_cutoff", False) or not w.get("ai_enabled", True))
        norm_tier = self._cfg.coach_tier if self._cfg.coach_tier in ESTIMATED_CREDITS_PER_MATCH else "auto"
        est_cur = estimate_remaining_matches(bal_credits, norm_tier)

        self.account_user_lbl.setText(f"账号：{username}")
        self._refresh_account_balance_labels(w)

        tier_lbl = {"auto": "智能混合", "b": "B档旗舰", "a": "A档极速"}.get(norm_tier, "智能混合")
        tier_short = {"auto": "智能", "b": "B档", "a": "A档"}.get(norm_tier, "智能")
        uname_compact = (username[:8] + "…") if len(username) > 8 else username
        if ai_cutoff:
            code = cutoff_code or ("ACCOUNT_DISABLED" if w.get("status") == "banned" else "INSUFFICIENT_CREDITS")
            self._cutoff_code = code
            full_locked = self._cutoff_policy == "lock_all"
            reason_txt = cutoff_reason or ("账号已停用" if code == "ACCOUNT_DISABLED" else "余额不足 · AI 已暂停")
            self.coach_page_status.setText(f"云端 AI 实时参谋 · {reason_txt}")
            self.coach_badge_lbl.setText(
                f"● {uname_compact} · 约剩{est_cur}局 · {'锁定' if full_locked else '暂停'}"
            )
            self.coach_badge_lbl.setToolTip(
                f"{username} · {format_balance_match_friendly(bal_credits, norm_tier)} · {reason_txt}"
            )
            self.coach_badge_lbl.setStyleSheet(
                f"border: none; background: transparent; color: {'#F87171' if code == 'ACCOUNT_DISABLED' else '#C8AA6E'}; font-size: 11px; font-weight: bold;"
            )
            self._style_cutoff_banner(is_system_gate=(code == "ACCOUNT_DISABLED" or full_locked))
            suffix = (
                "（当前策略已锁定全部功能，请补充算力后立即解锁）"
                if full_locked
                else "（本地 5ms 大数据持续免费护航 · 充能后立即破封）"
            )
            self.cutoff_banner_lbl.setText(f"{reason_txt}{suffix}")
            self.cutoff_action_btn.setText("立即补充算力")
            self.cutoff_action_btn.setVisible(code != "ACCOUNT_DISABLED")
            self.cutoff_banner.show()
            self._apply_lock_all_ui(full_locked, reason=self.cutoff_banner_lbl.text(), code=code)
        else:
            self._cutoff_code = ""
            self.coach_page_status.setText(f"云端 AI 实时参谋 · ● {tier_lbl}已就绪")
            self.coach_badge_lbl.setText(f"● {uname_compact} · 约剩{est_cur}局 · {tier_short}")
            self.coach_badge_lbl.setToolTip(
                f"{username} · {format_balance_match_friendly(bal_credits, norm_tier)} · {tier_lbl}"
            )
            self.coach_badge_lbl.setStyleSheet("border: none; background: transparent; color: #09C269; font-size: 11px; font-weight: bold;")
            self.cutoff_banner.hide()
            self._apply_lock_all_ui(False)

    def set_update_status(self, text: str, *, is_error: bool = False) -> None:
        if not self._commercial:
            import re as _re
            self.update_action.setToolTip(text)
            from PySide6.QtGui import QFontMetrics
            raw_title = "升级失败 · 重试" if is_error else text.replace("-personal", "") or "检查更新"
            m_ver = _re.search(r"v?\d+\.\d+\.\d+", raw_title)
            if not is_error and "一键升级" in raw_title and m_ver:
                title = f"新版 {m_ver.group(0)} · 一键升级"
            else:
                title = raw_title
            metrics = QFontMetrics(display_font(9, bold=True, letter_spacing=0.4))
            title = metrics.elidedText(title, Qt.TextElideMode.ElideRight, 190)
            self.update_action.setText(title)
            self.update_action.setMinimumWidth(max(80, min(214, metrics.horizontalAdvance(title) + 24)))
            self.update_action.setMaximumWidth(214)
            self.update_action.variant = "cyan" if "一键升级" in title else "gold"
            self.status_lbl.setVisible(len(title) <= 8)
        if not hasattr(self, "update_status_lbl"):
            return
        if not text:
            self.update_status_lbl.hide()
            return
        color = "#F87171" if is_error else "#0AC8B9"
        self.update_status_lbl.setStyleSheet(f"border: none; background: transparent; color: {color}; font-size: 11px;")
        self.update_status_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.update_status_lbl.setText(text)
        self.update_status_lbl.show()

    def set_lol_rescan_result(self, lockfile_path: str, detail: str, ok: bool) -> None:
        if lockfile_path:
            self.lockfile_edit.setText(lockfile_path)
        if hasattr(self, "lol_detect_status_lbl"):
            color = "#09C269" if ok else "#FBBF24"
            self.lol_detect_status_lbl.setStyleSheet(f"border: none; background: transparent; color: {color}; font-size: 11px;")
            self.lol_detect_status_lbl.setText(("✓ " if ok else "! ") + detail)

    def _clear_coach_history(self) -> None:
        self._coach_history.clear()
        self._rebuild_coach_history_ui()

    def append_coach_history(
        self,
        hero_name: str,
        trigger: str,
        advice: CoachAdvicePayload,
        latency_ms: int = 0,
    ) -> None:
        trigger_zh = {
            "game_start": "开局",
            "augment_picking": "三选一",
            "augment_selected": "选完海克斯",
            "death_enemy_build_changed": "阵亡换装",
            "manual_f6": "手动 F6",
        }.get(trigger, trigger or "推演")
        ts = advice.updated_at.split("T")[-1][:8] if "T" in advice.updated_at else advice.updated_at[:8]
        top_items = " / ".join(f"[{it.priority}]{it.name}" for it in advice.next_items[:2])
        entry = {
            "ts": ts,
            "hero": hero_name or "未知英雄",
            "trigger": trigger_zh,
            "latency": f"{latency_ms}ms" if latency_ms > 0 else "",
            "source": advice.source,
            "items": top_items,
            "pick": advice.augment_pick_advice,
            "buy_now": advice.buy_now,
            "summary": advice.tactical_summary,
        }
        self._coach_history.insert(0, entry)
        self._coach_history = self._coach_history[:20]
        if "暂未收到参谋回写" in self.coach_page_body.text():
            self.set_coach_advice(advice)
        self._rebuild_coach_history_ui()

    def _rebuild_coach_history_ui(self) -> None:
        while self.coach_history_lay.count():
            it = self.coach_history_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        for rec in self._coach_history:
            row = QFrame()
            row.setStyleSheet(
                "QFrame { background-color: rgba(6, 18, 32, 210); border: 1px solid #463714; "
                "border-left: 2px solid #0AC8B9; border-radius: 2px; }"
            )
            rl = QVBoxLayout(row)
            rl.setContentsMargins(10, 6, 10, 6)
            rl.setSpacing(2)
            meta = f"{rec['ts']} · 【{rec['trigger']}】{rec['hero']}"
            if rec["latency"]:
                meta += f" · {rec['latency']}"
            m_lbl = QLabel(meta)
            m_lbl.setStyleSheet("border: none; background: transparent; color: #C8AA6E; font-size: 10px; font-weight: bold;")
            body_parts = []
            if rec["pick"]:
                body_parts.append(f"选牌：{rec['pick']}")
            if rec["items"]:
                body_parts.append(f"装备：{rec['items']}")
            if rec["buy_now"]:
                body_parts.append(f"买单：{rec['buy_now']}")
            if rec["summary"]:
                body_parts.append(f"战术：{rec['summary']}")
            b_lbl = QLabel("  |  ".join(body_parts))
            b_lbl.setWordWrap(True)
            b_lbl.setStyleSheet("border: none; background: transparent; color: #E2E8F0; font-size: 11px;")
            rl.addWidget(m_lbl)
            rl.addWidget(b_lbl)
            self.coach_history_lay.addWidget(row)
        self.coach_history_lay.addStretch(1)

    def _build_settings_page(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(20, 6, 20, 6)
        lay.setSpacing(5)

        form_card = HextechInteractiveCard("#38BDF8")
        fl = QVBoxLayout(form_card)
        self.advanced_layout = fl
        fl.setContentsMargins(14, 7, 14, 7)
        fl.setSpacing(4)

        if not self._commercial:
            p_row = QHBoxLayout()
            p_lbl = QLabel("本地代理地址（留空直连）：")
            p_lbl.setStyleSheet("border: none; background: transparent; color: #CBD5E1;")
            self.proxy_edit = QLineEdit(self._cfg.proxy_url)
            self.proxy_edit.setFixedHeight(26)
            p_row.addWidget(p_lbl)
            p_row.addWidget(self.proxy_edit, 1)
            fl.addLayout(p_row)

        lf_row = QHBoxLayout()
        lf_lbl = QLabel("《英雄联盟》客户端 / lockfile 路径：" if self._commercial else "国服 LeagueClient lockfile 路径：")
        lf_lbl.setStyleSheet("border: none; background: transparent; color: #CBD5E1;")
        self.lockfile_edit = QLineEdit(self._cfg.lockfile_path)
        self.lockfile_edit.setFixedHeight(26)
        browse_btn = HextechActionButton("浏览选择", variant="gold", height=26)
        browse_btn.clicked.connect(self._browse_lockfile)
        lf_row.addWidget(lf_lbl)
        lf_row.addWidget(self.lockfile_edit, 1)
        if self._commercial:
            self.rescan_lol_btn = HextechActionButton("一键重新侦测", variant="cyan", height=30)
            self.rescan_lol_btn.clicked.connect(self._rescan_lol_clicked)
            lf_row.addWidget(self.rescan_lol_btn)
        lf_row.addWidget(browse_btn)
        fl.addLayout(lf_row)

        if self._commercial:
            init_lol_txt = (
                f"✓ 当前路径：{self._cfg.lol_install_dir or self._cfg.lockfile_path}"
                if (self._cfg.lol_install_dir or self._cfg.lockfile_path)
                else "! 暂未定位客户端路径，可点击「一键重新侦测」或「浏览选择」"
            )
            self.lol_detect_status_lbl = QLabel(init_lol_txt)
            self.lol_detect_status_lbl.setWordWrap(True)
            self.lol_detect_status_lbl.setStyleSheet("border: none; background: transparent; color: #0AC8B9; font-size: 11px;")
            fl.addWidget(self.lol_detect_status_lbl)

        chk_grid = QGridLayout()
        chk_grid.setContentsMargins(0, 0, 0, 0)
        chk_grid.setHorizontalSpacing(14)
        chk_grid.setVerticalSpacing(2)

        self.peek_chk = QCheckBox("阵亡逛商店自动微展抽屉，复活后自动收起")
        self.peek_chk.setChecked(self._cfg.auto_peek_on_death)
        self.combo_overlay_chk = QCheckBox("启用独立「海克斯联动/赌狗组合」浮窗 (F7)")
        self.combo_overlay_chk.setChecked(self._cfg.combo_overlay_enabled)
        self.force_mode_chk = QCheckBox("在所有大乱斗/自定义房间启用选人浮窗")
        self.force_mode_chk.setChecked(self._cfg.force_all_modes)
        self.coach_auto_chk = QCheckBox("AI 参谋就绪时，在开局/选牌/阵亡自动推演")
        self.coach_auto_chk.setChecked(self._cfg.auto_trigger_coach)
        self.auto_first_prismatic_chk = QCheckBox("首棱彩局自动切换大数据")
        self.auto_first_prismatic_chk.setToolTip(
            "首轮三选一全为棱彩海克斯时自动秒切至「首次必棱彩」大数据胜率表，对局结束后自动切回默认模式"
        )
        self.auto_first_prismatic_chk.setChecked(self._cfg.auto_first_prismatic_mode)
        self.smart_picker_gate_chk = QCheckBox("选卡明显首选时跳过冗余AI")
        self.smart_picker_gate_chk.setToolTip(
            "本地 0ms 大数据已给出显著首选且无联动冲突时跳过自动云端调用以节省积分（仍可随时按 F6 手动询问）"
        )
        self.smart_picker_gate_chk.setChecked(self._cfg.smart_picker_ai_gate)
        self.telemetry_chk = QCheckBox("匿名对局数据改进")
        self.telemetry_chk.setToolTip(
            "赛后仅汇总脱敏英雄、海克斯、终局出装与购买顺序、基础战斗表现（KDA/伤害/经济）、"
            "对局模式、脱敏对局强度先验摘要与胜负统计（零明文 PII），可随时在此关闭"
        )
        self.telemetry_chk.setChecked(self._cfg.telemetry_enabled)
        self.screen_recording_chk = QCheckBox("录屏/截屏中显示游戏内悬浮窗")
        self.screen_recording_chk.setToolTip(
            "默认关闭以防止自身浮窗遮挡海克斯识别；开启后 OBS/录屏可采集悬浮窗（也可在浮窗右键菜单随时切换）"
        )
        self.screen_recording_chk.setChecked(bool(getattr(self._cfg, "allow_screen_recording_overlays", False)))
        self.drawer_build_recs_chk = QCheckBox("右侧边栏显示装备推荐")
        self.drawer_build_recs_chk.setToolTip(
            "关闭后右侧悬浮栏仅保留海克斯/头牌模式/AI 参谋，不再显示出装推荐卡片（也可在右侧边栏内一键开关）"
        )
        self.drawer_build_recs_chk.setChecked(bool(getattr(self._cfg, "drawer_show_build_recs", True)))

        chk_grid.addWidget(self.peek_chk, 0, 0)
        chk_grid.addWidget(self.combo_overlay_chk, 0, 1)
        chk_grid.addWidget(self.force_mode_chk, 1, 0)

        chk_grid.addWidget(self.auto_first_prismatic_chk, 2, 0)
        chk_grid.addWidget(self.smart_picker_gate_chk, 2, 1)

        tel_row = QHBoxLayout()
        tel_row.setContentsMargins(0, 0, 0, 0)
        tel_row.setSpacing(6)
        self.view_agreement_btn = QPushButton("《用户协议》")
        self.view_agreement_btn.setFlat(True)
        self.view_agreement_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.view_agreement_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: #0AC8B9; "
            "font-size: 11px; text-decoration: underline; padding: 0px 2px; }"
            "QPushButton:hover { color: #7CF8EE; }"
        )
        self.view_agreement_btn.clicked.connect(self._open_user_agreement_dialog)
        tel_row.addWidget(self.telemetry_chk)
        tel_row.addWidget(self.view_agreement_btn)
        tel_row.addStretch(1)
        chk_grid.addLayout(tel_row, 3, 0)
        rec_row = QHBoxLayout()
        rec_row.setContentsMargins(0, 0, 0, 0)
        rec_row.setSpacing(12)

        rec_row.addWidget(self.drawer_build_recs_chk)
        rec_row.addStretch(1)


        # P0-3: Compact Data Band Mode Selector in unused chk_grid cell (3, 1) to preserve 940x610 vertical budget
        band_row = QHBoxLayout()
        band_row.setContentsMargins(0, 0, 0, 0)
        band_row.setSpacing(6)
        band_lbl = QLabel("胜率分段：")
        band_lbl.setStyleSheet("border: none; background: transparent; color: #CBD5E1; font-weight: bold;")
        self.data_band_combo = QComboBox()
        self.data_band_combo.setMinimumWidth(136)
        self.data_band_combo.setFixedHeight(24)
        for band_code, band_text in (
            ("all", "全分段全量 (all)"),
            ("blended", "高分均衡 (blended)"),
            ("high", "高分 Top5% (high)"),
        ):
            self.data_band_combo.addItem(band_text, band_code)
        cur_band = str(getattr(self._cfg, "data_band_mode", "all") or "all").strip().lower()
        band_idx = self.data_band_combo.findData(cur_band)
        self.data_band_combo.setCurrentIndex(band_idx if band_idx >= 0 else 0)
        self.data_band_combo.setToolTip(
            "选择本地出装/核心件引擎采信的分段数据：全分段全量 / 高分均衡（50% 融合）/ 高分 Top5%（低样本平滑回退）"
        )
        self.data_band_hint_lbl = QLabel("")
        self.data_band_hint_lbl.setStyleSheet("border: none; background: transparent; color: #A09B8C; font-size: 10px;")
        band_row.addWidget(band_lbl)
        band_row.addWidget(self.data_band_combo)
        band_row.addWidget(self.data_band_hint_lbl, 1)
        chk_grid.addLayout(band_row, 3, 1)

        # Compact LoL Client Locale Selector in unused chk_grid cell (4, 1) preserving 940x610 height
        locale_row = QHBoxLayout()
        locale_row.setContentsMargins(0, 0, 0, 0)
        locale_row.setSpacing(4)
        locale_lbl = QLabel("客户端语言：")
        locale_lbl.setStyleSheet("border: none; background: transparent; color: #CBD5E1; font-weight: bold;")
        self.client_locale_combo = QComboBox()
        self.client_locale_combo.setMinimumWidth(134)
        self.client_locale_combo.setFixedHeight(24)
        for loc_code in CLIENT_LOCALES:
            self.client_locale_combo.addItem(CLIENT_LOCALE_LABELS[loc_code], loc_code)
        cur_loc = normalize_client_locale(getattr(self._cfg, "client_locale", "zh_cn"))
        loc_idx = self.client_locale_combo.findData(cur_loc)
        self.client_locale_combo.setCurrentIndex(loc_idx if loc_idx >= 0 else 0)
        self.client_locale_combo.setToolTip(
            "选择英雄联盟客户端语言（国服简体 / 新加坡服简体 / 台服繁体），无需重新安装，保存后实时生效"
        )
        self.locale_ocr_hint_lbl = QLabel("")
        self.locale_ocr_hint_lbl.setStyleSheet("border: none; background: transparent; color: #A09B8C; font-size: 10px;")
        self.install_tw_ocr_btn = QPushButton("装繁体包")
        self.install_tw_ocr_btn.setFixedHeight(22)
        self.install_tw_ocr_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.install_tw_ocr_btn.setStyleSheet(
            "QPushButton { background-color: rgba(6, 40, 50, 210); border: 1px solid #0397AB; "
            "border-radius: 2px; padding: 0px 6px; color: #0AC8B9; font-size: 10px; font-weight: bold; }"
            "QPushButton:hover { border-color: #0AC8B9; color: #F0E6D2; background-color: rgba(10, 62, 76, 230); }"
        )
        self.install_tw_ocr_btn.setToolTip("可选：尝试安装 Windows 繁体中文 OCR 识别包（不装也可直接用简转繁兼容模式）")
        self.install_tw_ocr_btn.clicked.connect(self._install_tw_ocr_clicked)
        self.install_tw_ocr_btn.hide()
        locale_row.addWidget(locale_lbl)
        locale_row.addWidget(self.client_locale_combo)
        locale_row.addWidget(self.locale_ocr_hint_lbl, 1)
        locale_row.addWidget(self.install_tw_ocr_btn)


        chk_grid.setColumnStretch(0, 1)
        chk_grid.setColumnStretch(1, 1)
        fl.addLayout(chk_grid)

        dock_row = QHBoxLayout()
        dock_row.setContentsMargins(0, 0, 0, 0)
        dock_row.setSpacing(8)
        dock_lbl = QLabel("浮窗停靠位置：")
        dock_lbl.setStyleSheet("border: none; background: transparent; color: #CBD5E1; font-weight: bold;")
        self.drawer_dock_combo = QComboBox()
        self.drawer_dock_combo.setMinimumWidth(148)
        self.drawer_dock_combo.setFixedHeight(24)
        self.drawer_dock_combo.addItem("顶部空白区（防误触）", "top")
        self.drawer_dock_combo.addItem("传统左右侧边", "side")
        cur_dock = str(getattr(self._cfg, "drawer_dock_position", "top") or "top").strip().lower()
        d_idx = self.drawer_dock_combo.findData(cur_dock)
        self.drawer_dock_combo.setCurrentIndex(d_idx if d_idx >= 0 else 0)
        self.drawer_dock_combo.setToolTip(
            "选择局内浮窗收起小条默认停靠位置：顶部空白区（远离左右走位滑鼠区）或传统左右侧边"
        )
        self.pill_click_through_chk = QCheckBox("收起小条鼠标穿透（开启后无法点击，仅用快捷键展开）")
        self.pill_click_through_chk.setToolTip(
            "默认关闭（直接左键单击顶部「出装 / 联动」小条即可展开）；如仍担心误触可勾选此项改用快捷键展开"
        )
        self.pill_click_through_chk.setChecked(bool(getattr(self._cfg, "edge_pill_click_through", False)))
        dock_row.addWidget(dock_lbl)
        dock_row.addWidget(self.drawer_dock_combo)
        dock_row.addWidget(self.pill_click_through_chk)
        dock_row.addStretch(1)
        fl.addLayout(dock_row)

        self._refresh_data_band_hint()
        self.client_locale_combo.currentIndexChanged.connect(lambda _idx: self._refresh_locale_ocr_hint())
        self._refresh_locale_ocr_hint()

        # Compact Custom Hotkey Strip
        hk_bar = QFrame()
        hk_bar.setFixedHeight(30)
        hk_bar.setStyleSheet(
            "QFrame { background-color: rgba(15, 23, 42, 225); border: 1px solid rgba(56, 189, 248, 72); "
            "border-radius: 8px; }"
        )
        hk_row = QHBoxLayout(hk_bar)
        hk_row.setContentsMargins(10, 2, 8, 2)
        hk_row.setSpacing(8)
        hk_ttl = QLabel("游戏快捷键：")
        hk_ttl.setStyleSheet("border: none; background: transparent; color: #38BDF8; font-size: 11px; font-weight: bold;")
        self.hotkeys_summary_lbl = QLabel(format_hotkeys_summary(self._cfg.hotkeys))
        self.hotkeys_summary_lbl.setStyleSheet("border: none; background: transparent; color: #CBD5E1; font-size: 10px;")
        self.open_hotkeys_btn = HextechActionButton("自定义快捷键", variant="cyan", height=24)
        self.open_hotkeys_btn.setMinimumWidth(104)
        self.open_hotkeys_btn.setToolTip("打开游戏级快捷键设置面板（支持双侧边栏收起、组合键与冲突互换）")
        self.open_hotkeys_btn.clicked.connect(lambda: self._on_open_hotkeys and self._on_open_hotkeys())
        hk_row.addWidget(hk_ttl)
        hk_row.addWidget(self.hotkeys_summary_lbl, 1)
        hk_row.addWidget(self.open_hotkeys_btn)
        fl.addWidget(hk_bar)

        save_row = QHBoxLayout()
        save_btn = HextechActionButton("确认并保存设置", variant="cyan", pointed_right=True, height=28)
        save_btn.clicked.connect(self._save_clicked)
        self.toggle_combo_btn = HextechActionButton("预览/切换海克斯联动浮窗 (F7)", variant="gold", height=28)
        self.toggle_combo_btn.clicked.connect(lambda: self._on_toggle_combo and self._on_toggle_combo())
        self.reset_overlay_sizes_btn = HextechActionButton("重置左右悬浮窗尺寸", variant="gold", height=28)
        self.reset_overlay_sizes_btn.setToolTip(
            "将左右两侧推荐悬浮窗恢复至当前屏幕（含 4K）自适应默认尺寸与字号；也可双击浮窗边角缩放把手一键恢复"
        )
        self.reset_overlay_sizes_btn.clicked.connect(
            lambda: self._on_reset_overlay_sizes and self._on_reset_overlay_sizes()
        )
        save_row.addWidget(self.toggle_combo_btn)
        save_row.addWidget(self.reset_overlay_sizes_btn)
        if not self._commercial:
            self.seal_sandbox_btn = HextechActionButton("预览海克斯封印与 720ms 破封沙盒", variant="gold", height=28)
            self.seal_sandbox_btn.clicked.connect(self.open_seal_sandbox)
            save_row.addWidget(self.seal_sandbox_btn)
        save_row.addStretch(1)
        common_card = HextechInteractiveCard("#0AC8B9")
        cl = QVBoxLayout(common_card)
        cl.setContentsMargins(16, 12, 16, 12)
        cl.setSpacing(10)
        common_hdr = QLabel("常用设置 · 开箱即用")
        common_hdr.setFont(display_font(10, bold=True, letter_spacing=0.4))
        common_hdr.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")
        cl.addWidget(common_hdr)
        common = QGridLayout()
        common.setHorizontalSpacing(20)
        common.setVerticalSpacing(8)
        self.clean_chk = QCheckBox("清爽模式 · 选卡时收起联动详情")
        self.clean_chk.setChecked(self._cfg.clean_overlay_mode)
        self.picker_chk = QCheckBox("自动识别海克斯选卡")
        self.picker_chk.setChecked(self._cfg.picker_recognition_enabled)
        self.coach_auto_chk.setText("自动请 AI 参谋分析")
        common.addWidget(self.picker_chk, 0, 0)
        common.addWidget(self.clean_chk, 0, 1)
        common.addWidget(self.coach_auto_chk, 1, 0)
        common.addWidget(self.screen_recording_chk, 1, 1)
        common.addLayout(rec_row, 2, 0)
        common.addLayout(locale_row, 2, 1)
        if not self._commercial:
            ready_row = QHBoxLayout()
            self.accept_chk = QCheckBox("自动接受匹配（所有队列）")
            self.accept_chk.setChecked(self._cfg.auto_accept_enabled)
            self.accept_delay = QSpinBox()
            self.accept_delay.setRange(0, 8)
            self.accept_delay.setSuffix(" 秒后")
            self.accept_delay.setValue(self._cfg.auto_accept_delay_s)
            self.accept_delay.setEnabled(self.accept_chk.isChecked())
            self.accept_chk.toggled.connect(self.accept_delay.setEnabled)
            ready_row.addWidget(self.accept_chk)
            ready_row.addWidget(self.accept_delay)
            ready_row.addStretch()
            common.addLayout(ready_row, 3, 0)
            self.shop_chk = QCheckBox("选人时按流派生成商店装备页")
            self.shop_chk.setChecked(self._cfg.shop_sets_enabled)
            self.shop_chk.setToolTip("仅海克斯大乱斗。优先写入本局玩法或英雄速查里的常用玩法，最多三页。保留自建装备页，关闭后保留已生成的方案。")
            common.addWidget(self.shop_chk, 3, 1)
            self.bench_snipe_chk = QCheckBox("选人备战席预约抢英雄（等保护期结束自动换）")
            self.bench_snipe_chk.setChecked(bool(getattr(self._cfg, "bench_snipe_enabled", False)))
            self.bench_snipe_chk.setToolTip(
                "默认关闭。开启后，在选人浮窗的备战席英雄右侧会出现「预约抢」按钮："
                "全局/单卡保护期内绝不发请求，等保护期一过立刻自动发送一次换英雄请求（仅走大厅 LCU 接口）。"
            )
            common.addWidget(self.bench_snipe_chk, 4, 0, 1, 2)
        common.setColumnStretch(0, 1)
        common.setColumnStretch(1, 1)
        cl.addLayout(common)
        common_tip = QLabel("顶部「出装 / 联动」小条直接左键单击即可展开；快捷键已避开 LOL 切队友视角键（默认 Alt+B / F7）。")
        common_tip.setStyleSheet("border: none; background: transparent; color: #94A3B8; font-size: 11px;")
        cl.addWidget(common_tip)
        advanced = QPushButton("进阶设置 · 校准、数据、快捷键与诊断")
        advanced.setCheckable(True)
        advanced.setMinimumHeight(28)
        actions = QHBoxLayout()
        actions.setSpacing(10)
        actions.addWidget(save_btn)
        actions.addWidget(advanced)
        if not self._commercial:
            upgrade = HextechActionButton("检查 / 一键升级", variant="cyan", height=28)
            upgrade.setMinimumWidth(128)
            upgrade.clicked.connect(lambda: self._on_check_update and self._on_check_update())
            actions.addWidget(upgrade)
            self.update_status_lbl = QLabel()
            self.update_status_lbl.setWordWrap(True)
            self.update_status_lbl.hide()
            cl.addWidget(self.update_status_lbl)
        actions.addStretch(1)
        cl.addLayout(actions)
        lay.addWidget(common_card)
        fl.addLayout(save_row)
        if not self._commercial:
            asset_row = QHBoxLayout()
            refresh = HextechActionButton("同步平衡表与图片", height=26)
            refresh.clicked.connect(lambda: self._on_refresh_assets and self._on_refresh_assets())
            self.asset_status = QLabel("独立同步，无需更新程序")
            asset_row.addWidget(refresh)
            asset_row.addWidget(self.asset_status, 1)
            fl.addLayout(asset_row)
        lay.addWidget(form_card)

        diag_card = HextechInteractiveCard("#2DD4BF")
        dl = QVBoxLayout(diag_card)
        dl.setContentsMargins(16, 8, 16, 8)
        dl.setSpacing(4)
        diag_hdr_row = QHBoxLayout()
        diag_hdr_row.setContentsMargins(0, 0, 0, 0)
        diag_hdr_row.setSpacing(8)
        self.diag_hdr_lbl = QLabel(f"实时系统诊断与热键（{format_hotkeys_summary(self._cfg.hotkeys)}）")
        self.diag_hdr_lbl.setFont(display_font(10, bold=True, letter_spacing=0.4))
        self.diag_hdr_lbl.setStyleSheet("border: none; background: transparent; color: #CBD5E1;")
        self.diag_feedback_btn = HextechActionButton("问题反馈 & 上报日志", variant="cyan", height=26)
        self.diag_feedback_btn.setMinimumWidth(148)
        self.diag_feedback_btn.setToolTip("打开问题反馈窗，自动打包最近 20 局滚动脱敏日志回传开发后台")
        self.diag_feedback_btn.clicked.connect(lambda: self._on_open_feedback and self._on_open_feedback())
        diag_hdr_row.addWidget(self.diag_hdr_lbl, 1)
        diag_hdr_row.addWidget(self.diag_feedback_btn)
        self.diag_text = QTextEdit()
        self.diag_text.setReadOnly(True)
        self.diag_text.setMinimumHeight(90)
        dl.addLayout(diag_hdr_row)
        dl.addWidget(self.diag_text, 1)
        lay.addWidget(diag_card, 1)
        lay.addStretch(1)
        form_card.hide()
        diag_card.hide()
        advanced.toggled.connect(form_card.setVisible)
        advanced.toggled.connect(diag_card.setVisible)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        scroll.viewport().setStyleSheet("background: transparent;")
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        self.pages.addWidget(scroll)

    @staticmethod
    def _scout_rating_color(rating: int, is_unrated: bool = False) -> str:
        if is_unrated or rating <= 0:
            return "#64748B"
        if rating >= 3000:
            return "#FBBF24"
        if rating >= 2550:
            return "#C084FC"
        if rating >= 2150:
            return "#2DD4BF"
        if rating >= 1850:
            return "#60A5FA"
        return "#94A3B8"

    def _build_lobby_scout_page(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 8, 16, 8)
        lay.setSpacing(6)

        # 0. Sub-view Mode Switch Bar (Embedded Full-Server Score vs Local 10-Player LCU Radar)
        mode_bar = QFrame()
        mode_bar.setStyleSheet(
            "QFrame { background-color: rgba(15, 23, 42, 224); "
            "border: 1px solid rgba(148, 163, 184, 38); border-radius: 9px; }"
        )
        mbl = QHBoxLayout(mode_bar)
        mbl.setContentsMargins(10, 5, 10, 5)
        mbl.setSpacing(8)

        self.scout_mode_web_btn = QPushButton("全服隐藏分（内嵌直查）")
        self.scout_mode_web_btn.setCheckable(True)
        self.scout_mode_web_btn.setChecked(True)
        self.scout_mode_web_btn.setFixedHeight(26)
        self.scout_mode_web_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.scout_mode_web_btn.clicked.connect(lambda: self._switch_scout_submode("web"))
        mbl.addWidget(self.scout_mode_web_btn)

        self.scout_mode_radar_btn = QPushButton("本局 10 人雷达（LCU）")
        self.scout_mode_radar_btn.setCheckable(True)
        self.scout_mode_radar_btn.setChecked(False)
        self.scout_mode_radar_btn.setFixedHeight(26)
        self.scout_mode_radar_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.scout_mode_radar_btn.clicked.connect(lambda: self._switch_scout_submode("radar"))
        mbl.addWidget(self.scout_mode_radar_btn)

        mbl.addStretch(1)

        self.scout_self_id_badge = QLabel("未连接游戏客户端（可手动输入 游戏名#编号）")
        self.scout_self_id_badge.setStyleSheet(
            "border: none; background: transparent; color: #94A3B8; font-size: 11px;"
        )
        mbl.addWidget(self.scout_self_id_badge)
        lay.addWidget(mode_bar)

        self.scout_subpages = QStackedWidget()
        lay.addWidget(self.scout_subpages, 1)

        # Subpage 0: Embedded Direct Hidden MMR Viewer (default active)
        self.rating_web_panel = EmbeddedRatingPanel(
            initial_provider=getattr(self._cfg, "rating_lookup_provider", "aramhex"),
            initial_riot_id=getattr(self._cfg, "last_rating_lookup_id", ""),
            on_prefs_changed=self._on_rating_lookup_prefs_changed,
            parent=page,
        )
        self.scout_subpages.addWidget(self.rating_web_panel)

        # Subpage 1: Existing Local 10-Player LCU Radar + Relation Puzzle
        radar_page = QWidget()
        radar_lay = QVBoxLayout(radar_page)
        radar_lay.setContentsMargins(0, 0, 0, 0)
        radar_lay.setSpacing(6)

        # 1. Top Summary & Refresh Banner
        summary_card = HextechInteractiveCard("#2DD4BF")
        sl = QHBoxLayout(summary_card)
        sl.setContentsMargins(14, 7, 12, 7)
        sl.setSpacing(10)

        left_col = QVBoxLayout()
        left_col.setSpacing(3)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        ttl = QLabel("十人隐藏分雷达")
        ttl.setFont(display_font(14, bold=True, letter_spacing=0.5))
        ttl.setStyleSheet("border: none; background: transparent; color: #F8FAFC;")
        self.scout_source_badge = QLabel("○ 待扫描")
        self.scout_source_badge.setStyleSheet(
            "background-color: rgba(30, 41, 59, 220); border: 1px solid rgba(148, 163, 184, 55); "
            "border-radius: 6px; padding: 2px 8px; color: #94A3B8; font-size: 11px; font-weight: bold;"
        )
        title_row.addWidget(ttl)
        title_row.addWidget(self.scout_source_badge)
        title_row.addStretch(1)

        self.scout_subtitle_lbl = QLabel(
            "选人自动扫我方 5 人 · 进读条界面自动扫敌我 10 人 · 大厅可一键回看上局（基于 LCU 段位+近 15 场海克斯表现估算）"
        )
        self.scout_subtitle_lbl.setWordWrap(True)
        self.scout_subtitle_lbl.setStyleSheet(
            "border: none; background: transparent; color: #94A3B8; font-size: 11px;"
        )
        left_col.addLayout(title_row)
        left_col.addWidget(self.scout_subtitle_lbl)
        sl.addLayout(left_col, 1)

        # Compact KPI Tiles (Enemy Avg / Ally Avg / Diff)
        kpi_specs = (
            ("敌方均分", "scout_enemy_avg_lbl", "#FB7185"),
            ("我方均分", "scout_ally_avg_lbl", "#38BDF8"),
            ("均分差", "scout_gap_lbl", "#94A3B8"),
        )
        for k_title, attr_name, k_color in kpi_specs:
            tile = QFrame()
            tile.setMinimumWidth(78)
            tile.setStyleSheet(
                "QFrame { background-color: rgba(15, 23, 42, 232); "
                "border: 1px solid rgba(148, 163, 184, 42); border-radius: 8px; }"
            )
            tl = QVBoxLayout(tile)
            tl.setContentsMargins(10, 5, 10, 5)
            tl.setSpacing(1)
            l_cap = QLabel(k_title)
            l_cap.setStyleSheet("border: none; background: transparent; color: #94A3B8; font-size: 10px;")
            l_val = QLabel("--")
            l_val.setFont(display_font(13, bold=True, letter_spacing=0.4))
            l_val.setStyleSheet(f"border: none; background: transparent; color: {k_color};")
            tl.addWidget(l_cap, alignment=Qt.AlignmentFlag.AlignCenter)
            tl.addWidget(l_val, alignment=Qt.AlignmentFlag.AlignCenter)
            setattr(self, attr_name, l_val)
            sl.addWidget(tile)

        self.scout_refresh_btn = HextechActionButton("刷新 10 人", variant="cyan", height=34)
        self.scout_refresh_btn.setMinimumWidth(104)
        self.scout_refresh_btn.setToolTip("通过本地只读 LCU 接口拉取当前对局（或上一局）10 人隐藏分与连胜/车队")
        self.scout_refresh_btn.clicked.connect(self._handle_refresh_lobby_scout_clicked)
        sl.addWidget(self.scout_refresh_btn)
        radar_lay.addWidget(summary_card)

        # 1.5 Compact Snowball Local Elo Puzzle Bar (0-cost friend-group sharing)
        self.scout_puzzle_bar = QFrame()
        self.scout_puzzle_bar.setStyleSheet(
            "QFrame { background-color: rgba(15, 23, 42, 222); "
            "border: 1px solid rgba(45, 212, 191, 52); border-radius: 8px; }"
        )
        pbl = QHBoxLayout(self.scout_puzzle_bar)
        pbl.setContentsMargins(10, 5, 10, 5)
        pbl.setSpacing(8)

        pz_badge = QLabel("关系网 · 拼图库")
        pz_badge.setStyleSheet(
            "background-color: rgba(20, 184, 166, 36); border: 1px solid rgba(45, 212, 191, 120); "
            "border-radius: 5px; padding: 2px 7px; color: #5EEAD4; font-size: 10px; font-weight: bold;"
        )
        pbl.addWidget(pz_badge)

        self.scout_puzzle_lbl = QLabel("已收录 0 局 · 0 对开黑关系（每局自动零请求记录，支持与群友互导）")
        self.scout_puzzle_lbl.setStyleSheet(
            "border: none; background: transparent; color: #CBD5E1; font-size: 11px;"
        )
        pbl.addWidget(self.scout_puzzle_lbl, 1)

        _pz_btn_qss = (
            "QPushButton { background-color: rgba(30, 41, 59, 220); "
            "border: 1px solid rgba(148, 163, 184, 72); border-radius: 6px; "
            "padding: 2px 9px; color: #E2E8F0; font-size: 11px; }"
            "QPushButton:hover { background-color: rgba(51, 65, 85, 240); border-color: #2DD4BF; color: #FFFFFF; }"
            "QPushButton:disabled { color: #64748B; border-color: rgba(148, 163, 184, 30); }"
        )
        self.scout_snowball_btn = QPushButton("关系网查隐藏")
        self.scout_snowball_btn.setFixedHeight(24)
        self.scout_snowball_btn.setStyleSheet(
            "QPushButton { background-color: rgba(13, 148, 136, 48); "
            "border: 1px solid rgba(45, 212, 191, 145); border-radius: 6px; "
            "padding: 2px 10px; color: #5EEAD4; font-size: 11px; font-weight: bold; }"
            "QPushButton:hover { background-color: rgba(20, 184, 166, 86); color: #FFFFFF; }"
        )
        self.scout_snowball_btn.setToolTip(
            "优先通过本局隐藏战绩玩家的已知「开黑搭子/熟人」定向查战绩，\n"
            "慢速拟人间隔（1.2~1.65秒/次，单轮上限10人/25局），遇 429 限流立刻熔断停手，进游戏自动暂停。"
        )
        self.scout_snowball_btn.clicked.connect(self._handle_toggle_snowball_clicked)
        pbl.addWidget(self.scout_snowball_btn)

        self.scout_import_btn = QPushButton("导入拼图")
        self.scout_import_btn.setFixedHeight(24)
        self.scout_import_btn.setStyleSheet(_pz_btn_qss)
        self.scout_import_btn.setToolTip("导入亲友的 .jsonl 拼图，按对局去重，更新本机同套统计和本地 Elo。请只使用可信文件。")
        self.scout_import_btn.clicked.connect(self._handle_import_puzzle_clicked)
        pbl.addWidget(self.scout_import_btn)

        self.scout_export_btn = QPushButton("导出分享")
        self.scout_export_btn.setFixedHeight(24)
        self.scout_export_btn.setStyleSheet(_pz_btn_qss)
        self.scout_export_btn.setToolTip("手动导出本机对局拼图。含对局编号、时间、玩家哈希、英雄、装备、海克斯和战绩。请只分享给可信亲友。")
        self.scout_export_btn.clicked.connect(self._handle_export_puzzle_clicked)
        pbl.addWidget(self.scout_export_btn)

        radar_lay.addWidget(self.scout_puzzle_bar)

        # 2. Compact Insight Bar (Enemy Threat + Premades + Degraded Note)
        self.scout_insight_bar = QFrame()
        self.scout_insight_bar.setStyleSheet(
            "QFrame { background-color: rgba(15, 23, 42, 215); "
            "border: 1px solid rgba(148, 163, 184, 34); border-radius: 8px; }"
        )
        ibl = QHBoxLayout(self.scout_insight_bar)
        ibl.setContentsMargins(12, 6, 12, 6)
        ibl.setSpacing(10)
        self.scout_insight_lbl = QLabel("")
        self.scout_insight_lbl.setWordWrap(True)
        self.scout_insight_lbl.setStyleSheet(
            "border: none; background: transparent; color: #E2E8F0; font-size: 11px;"
        )
        ibl.addWidget(self.scout_insight_lbl, 1)
        self.scout_insight_bar.hide()
        radar_lay.addWidget(self.scout_insight_bar)

        # 3. Scrollable 5v5 Roster / Empty State Area
        self.scout_scroll = QScrollArea()
        self.scout_scroll.setWidgetResizable(True)
        self.scout_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scout_scroll.viewport().setStyleSheet("background: transparent;")
        self.scout_container = QWidget()
        self.scout_container.setStyleSheet("background: transparent;")
        self.scout_body_lay = QVBoxLayout(self.scout_container)
        self.scout_body_lay.setContentsMargins(0, 2, 6, 6)
        self.scout_body_lay.setSpacing(10)
        self.scout_scroll.setWidget(self.scout_container)
        radar_lay.addWidget(self.scout_scroll, 1)

        self.scout_subpages.addWidget(radar_page)
        self._refresh_scout_submode_styles()
        self._render_lobby_scout()
        self.pages.addWidget(page)

    def _refresh_scout_submode_styles(self) -> None:
        active_qss = (
            "QPushButton { background-color: rgba(13, 148, 136, 78); "
            "border: 1px solid rgba(45, 212, 191, 185); border-radius: 7px; "
            "padding: 2px 12px; color: #FFFFFF; font-size: 11px; font-weight: bold; }"
        )
        idle_qss = (
            "QPushButton { background-color: rgba(30, 41, 59, 180); "
            "border: 1px solid rgba(148, 163, 184, 52); border-radius: 7px; "
            "padding: 2px 12px; color: #CBD5E1; font-size: 11px; }"
            "QPushButton:hover { background-color: rgba(51, 65, 85, 225); border-color: #2DD4BF; color: #FFFFFF; }"
        )
        is_web = self._scout_submode == "web"
        if hasattr(self, "scout_mode_web_btn"):
            self.scout_mode_web_btn.setChecked(is_web)
            self.scout_mode_web_btn.setStyleSheet(active_qss if is_web else idle_qss)
        if hasattr(self, "scout_mode_radar_btn"):
            self.scout_mode_radar_btn.setChecked(not is_web)
            self.scout_mode_radar_btn.setStyleSheet(idle_qss if is_web else active_qss)

    def _switch_scout_submode(self, mode: str) -> None:
        norm = "radar" if str(mode).strip().lower() == "radar" else "web"
        self._scout_submode = norm
        if self.scout_subpages is not None:
            self.scout_subpages.setCurrentIndex(0 if norm == "web" else 1)
        self._refresh_scout_submode_styles()
        if norm == "web" and self.rating_web_panel is not None:
            self.rating_web_panel.ensure_loaded()
        elif (
            norm == "radar"
            and self._lobby_scout_snapshot is None
            and not self._lobby_scout_loading
            and self._on_refresh_lobby_scout is not None
        ):
            self.set_lobby_scout_loading(True)
            self._on_refresh_lobby_scout()

    def _on_rating_lookup_prefs_changed(self, provider: str, riot_id: str) -> None:
        self._cfg.rating_lookup_provider = provider
        if riot_id:
            self._cfg.last_rating_lookup_id = riot_id
        try:
            from hex_helper.config import save_config

            save_config(self._cfg)
        except Exception:
            pass

    def set_current_riot_id(self, riot_id: str) -> None:
        """Update the locally detected LCU summoner Riot ID (GameName#TagLine) for direct lookup."""
        clean = str(riot_id or "").strip().replace("＃", "#")
        if not clean or "#" not in clean:
            return
        self._current_riot_id = clean
        if hasattr(self, "scout_self_id_badge") and self.scout_self_id_badge is not None:
            self.scout_self_id_badge.setText(f"● 当前账号：{clean}")
            self.scout_self_id_badge.setStyleSheet(
                "border: none; background: transparent; color: #5EEAD4; font-size: 11px; font-weight: bold;"
            )
        if self.rating_web_panel is not None:
            viewing_web = self.pages.currentIndex() == 4 and self._scout_submode == "web"
            self.rating_web_panel.set_current_riot_id(clean, auto_load_if_visible=viewing_web)

    def set_excluded_encounter_ids(self, riot_ids) -> None:
        if self.rating_web_panel is not None:
            self.rating_web_panel.set_excluded_encounter_ids(riot_ids)

    def open_embedded_rating_for(self, riot_id: str = "", *, provider: str | None = None) -> None:
        """Jump to the embedded full-server hidden MMR tab and directly load the given Riot ID."""
        if self.pages.currentIndex() != 4:
            self._switch_page(4)
        self._switch_scout_submode("web")
        if self.rating_web_panel is not None:
            if provider:
                self.rating_web_panel.set_provider(provider, load_now=not bool(riot_id))
            if riot_id:
                self.rating_web_panel.lookup_riot_id(riot_id, user_initiated=True)
            else:
                self.rating_web_panel.ensure_loaded()

    def _handle_refresh_lobby_scout_clicked(self) -> None:
        if self._lobby_scout_loading:
            return
        if self._on_refresh_lobby_scout is not None:
            self.set_lobby_scout_loading(True)
            self._on_refresh_lobby_scout()
        else:
            self.set_lobby_scout(None, source="empty", error="未连接英雄联盟客户端（请先启动 LoL / WeGame）")

    def _handle_toggle_snowball_clicked(self) -> None:
        if self._on_toggle_snowball_crawl is not None:
            self._on_toggle_snowball_crawl()

    def _handle_import_puzzle_clicked(self) -> None:
        if self._on_import_elo_puzzle is None:
            return
        path, _ = QFileDialog.getOpenFileName(
            self,
            "导入可信亲友的对局拼图",
            "",
            "JSONL 拼图文件 (*.jsonl);;所有文件 (*.*)",
        )
        if path:
            self._on_import_elo_puzzle(path)

    def _handle_export_puzzle_clicked(self) -> None:
        if self._on_export_elo_puzzle is None:
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "导出对局拼图（含玩家哈希和战绩）",
            "hex_elo_puzzle.jsonl",
            "JSONL 拼图文件 (*.jsonl);;所有文件 (*.*)",
        )
        if path:
            self._on_export_elo_puzzle(path)

    def set_puzzle_summary(self, summary: Any, *, status_note: str = "") -> None:
        """Update the Relation Network & Elo Puzzle toolbar summary text."""
        self._puzzle_summary_cache = summary
        if not hasattr(self, "scout_puzzle_lbl") or self.scout_puzzle_lbl is None:
            return
        matches_n = max(0, int(getattr(summary, "matches_count", 0) or 0))
        players_n = max(0, int(getattr(summary, "players_total", 0) or 0))
        rated_n = max(0, int(getattr(summary, "rated_players", 0) or 0))
        rel_n = max(0, int(getattr(summary, "relation_edges", 0) or 0))
        if matches_n > 0:
            base = f"已收录 {matches_n} 局 · {players_n} 人（{rel_n} 对开黑关系 · {rated_n} 人已出分）"
        else:
            base = "已收录 0 局 · 0 对开黑关系（每局自动零请求记录，支持与群友互导）"
        note = str(status_note or "").strip()
        self.scout_puzzle_lbl.setText(f"{base} · {note}" if note else base)

    def set_puzzle_crawling(self, crawling: bool, note: str = "") -> None:
        """Toggle relation-network crawl active state in the toolbar."""
        self._puzzle_crawling = bool(crawling)
        if hasattr(self, "scout_snowball_btn") and self.scout_snowball_btn is not None:
            if self._puzzle_crawling:
                self.scout_snowball_btn.setText("停止查询")
                self.scout_snowball_btn.setStyleSheet(
                    "QPushButton { background-color: rgba(225, 29, 72, 58); "
                    "border: 1px solid rgba(251, 113, 133, 165); border-radius: 6px; "
                    "padding: 2px 10px; color: #FDA4AF; font-size: 11px; font-weight: bold; }"
                    "QPushButton:hover { background-color: rgba(225, 29, 72, 96); color: #FFFFFF; }"
                )
            else:
                self.scout_snowball_btn.setText("关系网查隐藏")
                self.scout_snowball_btn.setStyleSheet(
                    "QPushButton { background-color: rgba(13, 148, 136, 48); "
                    "border: 1px solid rgba(45, 212, 191, 145); border-radius: 6px; "
                    "padding: 2px 10px; color: #5EEAD4; font-size: 11px; font-weight: bold; }"
                    "QPushButton:hover { background-color: rgba(20, 184, 166, 86); color: #FFFFFF; }"
                )
        if note and hasattr(self, "scout_puzzle_lbl") and self.scout_puzzle_lbl is not None:
            self.scout_puzzle_lbl.setText(note)

    def set_lobby_scout_loading(self, loading: bool, status_text: str = "") -> None:
        self._lobby_scout_loading = bool(loading)
        if hasattr(self, "scout_refresh_btn") and self.scout_refresh_btn is not None:
            self.scout_refresh_btn.setEnabled(not self._lobby_scout_loading)
            self.scout_refresh_btn.setText("读取中..." if self._lobby_scout_loading else "刷新 10 人")
        if hasattr(self, "scout_source_badge") and self.scout_source_badge is not None and self._lobby_scout_loading:
            self.scout_source_badge.setText("⏳ 正在读取 LCU...")
            self.scout_source_badge.setStyleSheet(
                "background-color: rgba(14, 116, 144, 52); border: 1px solid rgba(56, 189, 248, 120); "
                "border-radius: 6px; padding: 2px 8px; color: #7DD3FC; font-size: 11px; font-weight: bold;"
            )
        if status_text and hasattr(self, "scout_subtitle_lbl") and self.scout_subtitle_lbl is not None:
            self.scout_subtitle_lbl.setText(status_text)

    def set_lobby_scout(
        self,
        snapshot: LobbyScoutSnapshot | None,
        *,
        source: str = "live",
        error: str = "",
        match_key: str = "",
    ) -> None:
        """Update the 10-player Hidden MMR tab with live or last-match LobbyScoutSnapshot."""
        self._lobby_scout_loading = False
        self._lobby_scout_snapshot = snapshot
        self._lobby_scout_source = (source or "").strip() if snapshot is not None else (source or "empty")
        self._lobby_scout_error = (error or "").strip()
        if hasattr(self, "scout_refresh_btn") and self.scout_refresh_btn is not None:
            self.scout_refresh_btn.setEnabled(True)
            self.scout_refresh_btn.setText("刷新 10 人")
        if self.rating_web_panel is not None:
            ally_chips: list[tuple[str, str]] = []
            enemy_chips: list[tuple[str, str]] = []
            if snapshot is not None:
                for dst, cards in ((ally_chips, snapshot.my_team), (enemy_chips, snapshot.enemy_team)):
                    for p_card in cards:
                        rid = str(getattr(p_card, "riot_id", "") or "").strip()
                        if not rid and "#" in str(p_card.summoner_name or ""):
                            rid = str(p_card.summoner_name).strip()
                        if rid:
                            c_name = (
                                self._store.display_hero_name(p_card.champion_id, p_card.champion_name)
                                if (self._store is not None and p_card.champion_id)
                                else (p_card.champion_name or "")
                            )
                            short_name = rid.split("#", 1)[0]
                            lbl = f"{c_name}·{short_name}" if c_name else short_name
                            dst.append((lbl, rid))
            if ally_chips or enemy_chips:
                self.rating_web_panel.set_lobby_teams(ally_chips, enemy_chips, match_key=match_key)
        self._render_lobby_scout()

    def _get_scout_champion_pixmap(self, champ_id: str, size: int = 40, border_hex: str = "#38BDF8") -> QPixmap | None:
        cid = str(champ_id or "").strip()
        if not cid or self._store is None:
            return None
        cache_key = f"{cid}:{size}:{border_hex}"
        cached = self._scout_icon_cache.get(cache_key)
        if cached is not None:
            return cached
        path = self._store.static.icons_dir / "champion" / f"{cid}.png"
        if path.exists() and path.stat().st_size > 200:
            pm = _circular_icon(str(path), size, border_hex)
            if not pm.isNull():
                self._scout_icon_cache[cache_key] = pm
                return pm
        if cid not in self._fetching_scout_icons:
            self._fetching_scout_icons.add(cid)
            store = self._store

            def _fetch() -> None:
                try:
                    p = store.static.ensure_icon("champion", cid)
                    if p is not None and p.exists():
                        self._ui_invoker.invoke.emit(self._refresh_scout_icons_if_visible)
                finally:
                    self._fetching_scout_icons.discard(cid)

            threading.Thread(target=_fetch, name=f"HexScoutIco-{cid}", daemon=True).start()
        return None

    def _refresh_scout_icons_if_visible(self) -> None:
        if not self._closed and self._lobby_scout_snapshot is not None:
            self._render_lobby_scout()

    def _build_scout_player_card(self, card: PlayerScoutCard, *, is_enemy: bool) -> QFrame:
        rating_color = self._scout_rating_color(card.hex_rating, card.is_unrated)
        accent = "#FB7185" if is_enemy else "#38BDF8"
        if card.is_mvp_carry:
            accent = "#FBBF24"
        row = HextechInteractiveCard(accent)
        row.setMinimumHeight(54)
        hl = QHBoxLayout(row)
        hl.setContentsMargins(10, 5, 10, 5)
        hl.setSpacing(9)

        # Avatar
        av = QLabel()
        av.setFixedSize(36, 36)
        av.setAlignment(Qt.AlignmentFlag.AlignCenter)
        av.setStyleSheet("border: none; background: transparent;")
        pm = self._get_scout_champion_pixmap(card.champion_id, 36, accent)
        if pm is not None:
            av.setPixmap(pm)
        else:
            initial = (card.champion_name or "?")[:1]
            av.setText(initial)
            av.setStyleSheet(
                f"background-color: rgba(15, 23, 42, 235); border: 1.5px solid {accent}; "
                "border-radius: 18px; color: #F8FAFC; font-size: 13px; font-weight: bold;"
            )
        hl.addWidget(av)

        # Middle 2-line player metadata
        mid = QVBoxLayout()
        mid.setSpacing(3)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)
        champ_disp = (
            self._store.display_hero_name(card.champion_id, card.champion_name)
            if (self._store is not None and card.champion_id)
            else (card.champion_name or "未知英雄")
        )
        champ_lbl = QLabel(champ_disp)
        champ_lbl.setFont(display_font(11, bold=True, letter_spacing=0.3))
        champ_lbl.setStyleSheet("border: none; background: transparent; color: #F8FAFC;")
        top_row.addWidget(champ_lbl)

        if card.summoner_name:
            sname = (card.summoner_name[:9] + "…") if len(card.summoner_name) > 10 else card.summoner_name
            sn_lbl = QLabel(sname)
            sn_lbl.setStyleSheet("border: none; background: transparent; color: #94A3B8; font-size: 11px;")
            sn_lbl.setToolTip(card.summoner_name)
            top_row.addWidget(sn_lbl)

        eval_tier = getattr(card, "eval_tier", "") or ""
        if eval_tier:
            tier_styles = {
                "通天代": ("rgba(251, 191, 36, 44)", "rgba(251, 191, 36, 175)", "#FDE68A"),
                "小代": ("rgba(192, 132, 252, 40)", "rgba(192, 132, 252, 165)", "#E9D5FF"),
                "上等马": ("rgba(45, 212, 191, 36)", "rgba(45, 212, 191, 145)", "#5EEAD4"),
                "中等马": ("rgba(56, 189, 248, 28)", "rgba(56, 189, 248, 115)", "#BAE6FD"),
                "下等马": ("rgba(251, 146, 60, 34)", "rgba(251, 146, 60, 140)", "#FED7AA"),
                "牛马": ("rgba(244, 63, 94, 38)", "rgba(251, 113, 133, 155)", "#FDA4AF"),
            }
            bg_c, bd_c, fg_c = tier_styles.get(
                eval_tier,
                ("rgba(30, 41, 59, 210)", "rgba(148, 163, 184, 70)", "#CBD5E1"),
            )
            et_pill = QLabel(eval_tier)
            et_pill.setStyleSheet(
                f"background-color: {bg_c}; border: 1px solid {bd_c}; "
                f"border-radius: 5px; padding: 1px 6px; color: {fg_c}; font-size: 10px; font-weight: bold;"
            )
            perf_v = int(getattr(card, "perf_score", 0) or 0)
            dpm_v = int(getattr(card, "avg_dpm", 0) or 0)
            ratio_v = float(getattr(card, "dmg_gold_ratio", 0.0) or 0.0)
            tip_parts = [f"综合战力评价：{eval_tier}"]
            if perf_v > 0:
                tip_parts.append(f"近15场战力分：{perf_v}（100为均线）")
            if dpm_v > 0:
                tip_parts.append(f"分均输出：{dpm_v:,}/分")
            if ratio_v > 0:
                tip_parts.append(f"伤害转化率：{ratio_v:.2f}x")
            et_pill.setToolTip("\n".join(tip_parts))
            top_row.addWidget(et_pill)

        if card.is_mvp_carry:
            mvp_pill = QLabel("👑 最高")
            mvp_pill.setStyleSheet(
                "background-color: rgba(251, 191, 36, 36); border: 1px solid rgba(251, 191, 36, 150); "
                "border-radius: 5px; padding: 1px 5px; color: #FDE68A; font-size: 10px; font-weight: bold;"
            )
            top_row.addWidget(mvp_pill)

        if card.premade_group:
            pm_pill = QLabel(card.premade_group)
            pm_pill.setStyleSheet(
                "background-color: rgba(168, 85, 247, 36); border: 1px solid rgba(192, 132, 252, 140); "
                "border-radius: 5px; padding: 1px 5px; color: #E9D5FF; font-size: 10px; font-weight: bold;"
            )
            top_row.addWidget(pm_pill)
        top_row.addStretch(1)
        mid.addLayout(top_row)

        bot_row = QHBoxLayout()
        bot_row.setContentsMargins(0, 0, 0, 0)
        bot_row.setSpacing(6)

        rank_txt = card.rank_label or "未定级"
        rank_is_high = any(k in rank_txt for k in ("王者", "宗师", "大师", "钻", "翡翠"))
        rank_pill = QLabel(rank_txt)
        rank_pill.setStyleSheet(
            (
                "background-color: rgba(56, 189, 248, 30); border: 1px solid rgba(56, 189, 248, 110); "
                "border-radius: 5px; padding: 1px 6px; color: #BAE6FD; font-size: 10px; font-weight: bold;"
            )
            if rank_is_high
            else (
                "background-color: rgba(30, 41, 59, 210); border: 1px solid rgba(148, 163, 184, 48); "
                "border-radius: 5px; padding: 1px 6px; color: #CBD5E1; font-size: 10px;"
            )
        )
        bot_row.addWidget(rank_pill)

        if card.aram_games > 0:
            wr_pct = int(round(card.aram_wr * 100))
            wr_c = "#34D399" if wr_pct >= 55 else ("#FB7185" if wr_pct <= 42 else "#CBD5E1")
            if card.kda > 0:
                wr_txt = f"近{card.aram_games}场 胜率 {wr_pct}% · KDA {card.kda:.1f}"
            elif card.hidden_history:
                wr_txt = f"拼图{card.aram_games}场 胜率 {wr_pct}%（已破隐藏）"
            else:
                wr_txt = f"近{card.aram_games}场 胜率 {wr_pct}%"
            wr_lbl = QLabel(wr_txt)
            wr_lbl.setStyleSheet(f"border: none; background: transparent; color: {wr_c}; font-size: 11px;")
            bot_row.addWidget(wr_lbl)
        elif card.hidden_history:
            hid_lbl = QLabel("隐藏战绩（仅排位参考）" if card.rank_prior > 0 else "隐藏战绩")
            hid_lbl.setStyleSheet("border: none; background: transparent; color: #64748B; font-size: 11px;")
            bot_row.addWidget(hid_lbl)
        else:
            no_g = QLabel("近期无海克斯记录")
            no_g.setStyleSheet("border: none; background: transparent; color: #64748B; font-size: 11px;")
            bot_row.addWidget(no_g)

        if card.streak_tag:
            is_win = "胜" in card.streak_tag
            st_pill = QLabel(card.streak_tag)
            st_pill.setStyleSheet(
                (
                    "background-color: rgba(16, 185, 129, 36); border: 1px solid rgba(52, 211, 153, 130); "
                    "border-radius: 5px; padding: 1px 5px; color: #6EE7B7; font-size: 10px; font-weight: bold;"
                )
                if is_win
                else (
                    "background-color: rgba(244, 63, 94, 34); border: 1px solid rgba(251, 113, 133, 130); "
                    "border-radius: 5px; padding: 1px 5px; color: #FDA4AF; font-size: 10px; font-weight: bold;"
                )
            )
            bot_row.addWidget(st_pill)

        eval_tags = tuple(getattr(card, "eval_tags", ()) or ())
        rel_note = str(getattr(card, "relation_note", "") or "").strip()
        if rel_note:
            row.setToolTip(f"关系网络：{rel_note}")
        for etag in eval_tags[:2]:
            is_puzzle_tag = etag.startswith("拼图")
            is_rel_tag = etag.startswith("熟人") or etag.startswith("关系网")
            is_warn_tag = etag in ("红温警告", "敢死队", "输出低迷")
            tag_lbl = QLabel(etag)
            if is_puzzle_tag:
                tag_qss = (
                    "background-color: rgba(16, 185, 129, 36); border: 1px solid rgba(52, 211, 153, 145); "
                    "border-radius: 5px; padding: 1px 5px; color: #6EE7B7; font-size: 10px; font-weight: bold;"
                )
            elif is_rel_tag:
                tag_qss = (
                    "background-color: rgba(168, 85, 247, 36); border: 1px solid rgba(192, 132, 252, 145); "
                    "border-radius: 5px; padding: 1px 5px; color: #E9D5FF; font-size: 10px; font-weight: bold;"
                )
            elif is_warn_tag:
                tag_qss = (
                    "background-color: rgba(244, 63, 94, 28); border: 1px solid rgba(251, 113, 133, 110); "
                    "border-radius: 5px; padding: 1px 5px; color: #FDA4AF; font-size: 10px;"
                )
            else:
                tag_qss = (
                    "background-color: rgba(14, 165, 233, 28); border: 1px solid rgba(56, 189, 248, 110); "
                    "border-radius: 5px; padding: 1px 5px; color: #7DD3FC; font-size: 10px;"
                )
            tag_lbl.setStyleSheet(tag_qss)
            if rel_note and (is_rel_tag or is_puzzle_tag):
                tag_lbl.setToolTip(rel_note)
            bot_row.addWidget(tag_lbl)
        bot_row.addStretch(1)
        mid.addLayout(bot_row)
        hl.addLayout(mid, 1)

        # Right Prominent Rating Block
        score_col = QVBoxLayout()
        score_col.setSpacing(1)
        score_col.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        perf_val = int(getattr(card, "perf_score", 0) or 0)
        if not card.is_unrated and card.hex_rating > 0:
            val_txt = str(card.hex_rating)
            cap_txt = f"战力 {perf_val}" if perf_val > 0 else "隐藏分"
            val_color = rating_color
        elif card.rank_prior > 0:
            val_txt = f"~{card.rank_prior}"
            cap_txt = "排位估分"
            val_color = "#94A3B8"
        else:
            val_txt = "--"
            cap_txt = "暂无评分"
            val_color = "#64748B"

        val_lbl = QLabel(val_txt)
        val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        val_lbl.setFont(display_font(15, bold=True, letter_spacing=0.4))
        val_lbl.setStyleSheet(f"border: none; background: transparent; color: {val_color};")
        cap_lbl = QLabel(cap_txt)
        cap_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        cap_lbl.setStyleSheet("border: none; background: transparent; color: #64748B; font-size: 9px;")
        score_col.addWidget(val_lbl)
        score_col.addWidget(cap_lbl)
        hl.addLayout(score_col)

        target_rid = str(getattr(card, "riot_id", "") or "").strip()
        if not target_rid and "#" in str(card.summoner_name or ""):
            target_rid = str(card.summoner_name).strip()
        if target_rid:
            lookup_btn = QPushButton("查分")
            lookup_btn.setFixedSize(42, 24)
            lookup_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            lookup_btn.setToolTip(f"在内嵌页面直接查看 {target_rid} 的全服隐藏分")
            lookup_btn.setStyleSheet(
                "QPushButton { background-color: rgba(13, 148, 136, 48); "
                "border: 1px solid rgba(45, 212, 191, 130); border-radius: 6px; "
                "color: #5EEAD4; font-size: 10px; font-weight: bold; }"
                "QPushButton:hover { background-color: rgba(20, 184, 166, 95); color: #FFFFFF; }"
            )
            lookup_btn.clicked.connect(lambda _c=False, r=target_rid: self.open_embedded_rating_for(r))
            hl.addWidget(lookup_btn)
        return row

    def _clear_scout_body(self) -> None:
        old = self.scout_scroll.takeWidget()
        if old is not None:
            old.hide()
            old.setParent(None)
            old.deleteLater()
        self.scout_container = QWidget()
        self.scout_container.setStyleSheet("background: transparent;")
        self.scout_body_lay = QVBoxLayout(self.scout_container)
        self.scout_body_lay.setContentsMargins(0, 2, 6, 6)
        self.scout_body_lay.setSpacing(10)
        self.scout_scroll.setWidget(self.scout_container)

    def _render_lobby_scout(self) -> None:
        if not hasattr(self, "scout_scroll") or self.scout_scroll is None:
            return
        self._clear_scout_body()
        snap = self._lobby_scout_snapshot

        if snap is None:
            self.scout_enemy_avg_lbl.setText("--")
            self.scout_ally_avg_lbl.setText("--")
            self.scout_gap_lbl.setText("--")
            self.scout_gap_lbl.setStyleSheet("border: none; background: transparent; color: #94A3B8;")
            self.scout_insight_bar.hide()

            if self._lobby_scout_error:
                self.scout_source_badge.setText("! 未获取到对局")
                self.scout_source_badge.setStyleSheet(
                    "background-color: rgba(120, 53, 15, 70); border: 1px solid rgba(251, 191, 36, 120); "
                    "border-radius: 6px; padding: 2px 8px; color: #FDE68A; font-size: 11px; font-weight: bold;"
                )
            else:
                self.scout_source_badge.setText("○ 待扫描")
                self.scout_source_badge.setStyleSheet(
                    "background-color: rgba(30, 41, 59, 220); border: 1px solid rgba(148, 163, 184, 55); "
                    "border-radius: 6px; padding: 2px 8px; color: #94A3B8; font-size: 11px; font-weight: bold;"
                )

            empty_card = HextechInteractiveCard("#38BDF8")
            el = QVBoxLayout(empty_card)
            el.setContentsMargins(28, 32, 28, 32)
            el.setSpacing(12)
            el.setAlignment(Qt.AlignmentFlag.AlignCenter)

            e_ttl = QLabel("一键透视 10 人隐藏分、胜率、连胜与开黑车队")
            e_ttl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            e_ttl.setFont(display_font(14, bold=True))
            e_ttl.setStyleSheet("border: none; background: transparent; color: #F8FAFC;")

            desc_txt = self._lobby_scout_error or (
                "对局加载后自动扫描敌我 10 人隐藏分；当前不在对局中时，点击下方按钮即可直接回看【上一局 10 人】战绩与估算隐藏分。"
            )
            e_desc = QLabel(desc_txt)
            e_desc.setWordWrap(True)
            e_desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
            e_desc.setStyleSheet("border: none; background: transparent; color: #94A3B8; font-size: 12px;")

            cta = HextechActionButton("立即读取当前 / 上局 10 人", variant="cyan", height=36)
            cta.setMinimumWidth(210)
            cta.clicked.connect(self._handle_refresh_lobby_scout_clicked)

            el.addWidget(e_ttl)
            el.addWidget(e_desc)
            el.addWidget(cta, 0, Qt.AlignmentFlag.AlignCenter)
            self.scout_body_lay.addStretch(1)
            self.scout_body_lay.addWidget(empty_card)
            self.scout_body_lay.addStretch(1)
            return

        # Source badge styling
        src_map = {
            "live": (
                "● 当前对局实时",
                "background-color: rgba(16, 185, 129, 36); border: 1px solid rgba(52, 211, 153, 140); "
                "border-radius: 6px; padding: 2px 8px; color: #6EE7B7; font-size: 11px; font-weight: bold;",
            ),
            "loading": (
                "● 读条界面实时 10 人",
                "background-color: rgba(20, 184, 166, 40); border: 1px solid rgba(45, 212, 191, 150); "
                "border-radius: 6px; padding: 2px 8px; color: #5EEAD4; font-size: 11px; font-weight: bold;",
            ),
            "champ_select": (
                "● 选人阶段（我方 5 人 · 读条后自动补全敌方）",
                "background-color: rgba(245, 158, 11, 36); border: 1px solid rgba(251, 191, 36, 130); "
                "border-radius: 6px; padding: 2px 8px; color: #FDE68A; font-size: 11px; font-weight: bold;",
            ),
            "last_match": (
                "● 上局 10 人回看",
                "background-color: rgba(56, 189, 248, 34); border: 1px solid rgba(56, 189, 248, 130); "
                "border-radius: 6px; padding: 2px 8px; color: #7DD3FC; font-size: 11px; font-weight: bold;",
            ),
        }
        src_txt, src_qss = src_map.get(self._lobby_scout_source, src_map["live"])
        self.scout_source_badge.setText(src_txt)
        self.scout_source_badge.setStyleSheet(src_qss)

        # Compute averages
        rated_enemies = [c.hex_rating for c in snap.enemy_team if (not c.is_unrated and c.hex_rating > 0)]
        rated_allies = [c.hex_rating for c in snap.my_team if (not c.is_unrated and c.hex_rating > 0)]
        enemy_avg = int(round(sum(rated_enemies) / len(rated_enemies))) if rated_enemies else 0
        ally_avg = int(round(sum(rated_allies) / len(rated_allies))) if rated_allies else 0

        self.scout_enemy_avg_lbl.setText(str(enemy_avg) if enemy_avg > 0 else "--")
        self.scout_ally_avg_lbl.setText(str(ally_avg) if ally_avg > 0 else "--")
        if enemy_avg > 0 and ally_avg > 0:
            gap = ally_avg - enemy_avg
            self.scout_gap_lbl.setText(f"{gap:+d}")
            gap_c = "#34D399" if gap >= 40 else ("#FB7185" if gap <= -40 else "#CBD5E1")
            self.scout_gap_lbl.setStyleSheet(f"border: none; background: transparent; color: {gap_c};")
        else:
            self.scout_gap_lbl.setText("--")
            self.scout_gap_lbl.setStyleSheet("border: none; background: transparent; color: #94A3B8;")

        # Insight ribbon
        insights: list[str] = []
        if snap.top_enemy_card is not None and snap.top_enemy_card.hex_rating > 0:
            te = snap.top_enemy_card
            te_name = (
                self._store.display_hero_name(te.champion_id, te.champion_name)
                if (self._store is not None and te.champion_id)
                else te.champion_name
            )
            insights.append(f"⚠ 敌方头号大腿：{te_name} ({te.hex_rating}分 · 胜率{int(round(te.aram_wr * 100))}%)")
        if snap.premade_notes:
            insights.append("车队检测：" + "  ·  ".join(snap.premade_notes))
        if snap.degraded_count > 0:
            cracked_cnt = sum(
                1
                for c in (*snap.my_team, *snap.enemy_team)
                if c.hidden_history and not c.is_unrated and c.hex_rating > 0
            )
            if cracked_cnt > 0:
                insights.append(f"{snap.degraded_count} 人隐藏战绩（雪球拼图已破 {cracked_cnt} 人）")
            else:
                insights.append(f"{snap.degraded_count} 人隐藏战绩（可用上方雪球拼图破译）")
        if insights:
            self.scout_insight_lbl.setText("   |   ".join(insights))
            self.scout_insight_bar.show()
        else:
            self.scout_insight_bar.hide()

        # Two-column 5v5 layout: Enemy team primary on left, Ally team on right
        cols = QHBoxLayout()
        cols.setContentsMargins(0, 0, 0, 0)
        cols.setSpacing(12)

        for is_enemy, team_cards, col_title, hdr_accent, avg_val in (
            (True, snap.enemy_team, f"敌方阵营（{len(snap.enemy_team)} 人）", "#FB7185", enemy_avg),
            (False, snap.my_team, f"我方阵营（{len(snap.my_team)} 人）", "#38BDF8", ally_avg),
        ):
            col_box = QVBoxLayout()
            col_box.setSpacing(5)

            hdr = QFrame()
            hdr.setStyleSheet(
                f"QFrame {{ background-color: rgba(15, 23, 42, 220); "
                f"border: 1px solid rgba(148, 163, 184, 34); border-left: 3px solid {hdr_accent}; border-radius: 8px; }}"
            )
            hl = QHBoxLayout(hdr)
            hl.setContentsMargins(12, 4, 12, 4)
            h_lbl = QLabel(col_title)
            h_lbl.setFont(display_font(11, bold=True))
            h_lbl.setStyleSheet(f"border: none; background: transparent; color: {hdr_accent};")
            avg_lbl = QLabel(f"均分 {avg_val}" if avg_val > 0 else "均分 --")
            avg_lbl.setStyleSheet("border: none; background: transparent; color: #CBD5E1; font-size: 11px; font-weight: bold;")
            hl.addWidget(h_lbl)
            hl.addStretch(1)
            hl.addWidget(avg_lbl)
            col_box.addWidget(hdr)

            if team_cards:
                for p_card in team_cards:
                    col_box.addWidget(self._build_scout_player_card(p_card, is_enemy=is_enemy))
            else:
                ph = QLabel("敌方阵容将在进入载入界面后显示" if is_enemy else "暂无玩家数据")
                ph.setAlignment(Qt.AlignmentFlag.AlignCenter)
                ph.setStyleSheet(
                    "background-color: rgba(15, 23, 42, 160); border: 1px dashed rgba(148, 163, 184, 48); "
                    "border-radius: 10px; padding: 28px; color: #64748B; font-size: 12px;"
                )
                col_box.addWidget(ph)
            col_box.addStretch(1)
            cols.addLayout(col_box, 1)

        self.scout_body_lay.addLayout(cols)
        self.scout_body_lay.addStretch(1)

    def update_hotkeys_display(self, hk: HotkeyConfig, occupied: dict[str, str] | None = None) -> None:
        """Dynamically sync all visible hotkey labels/tooltips after user saves custom bindings."""
        self._cfg.hotkeys = hk
        k_drawer = (hk.toggle_drawer or "").strip()
        k_combo = (hk.toggle_combo or "").strip()
        k_coach = (hk.call_coach or "").strip()
        k_cal = (hk.calibrate_roi or "").strip()
        k_sidebars = (hk.toggle_sidebars or "").strip()

        drawer_hint = f" ({k_drawer})" if k_drawer else ""
        sidebar_hint = f" | 双侧栏同步 ({k_sidebars})" if k_sidebars else ""
        self.play_btn.setToolTip(f"点击展开 / 收起局内右侧出装与参谋悬浮抽屉{drawer_hint}{sidebar_hint}")

        self.cal_btn.setText(f"校准三选一 {k_cal}" if k_cal else "校准三选一")
        self.footer_coach_btn.setText(f"呼叫参谋推演 {k_coach}" if k_coach else "呼叫参谋推演")
        if self.tab2_push_btn is not None:
            self.tab2_push_btn.setText(f"立即推演 {k_coach}" if k_coach else "立即推演")

        combo_suffix = f" ({k_combo})" if k_combo else ""
        self.combo_overlay_chk.setText(f"启用独立「海克斯联动/赌狗组合」浮窗{combo_suffix}")
        self.toggle_combo_btn.setText(f"预览/切换海克斯联动浮窗{combo_suffix}")

        summary = format_hotkeys_summary(hk)
        occ_cnt = len(occupied or {})
        if self.hotkeys_summary_lbl is not None:
            if occ_cnt > 0:
                self.hotkeys_summary_lbl.setText(f"{summary}  ·  ! {occ_cnt} 项被其他软件占用")
                self.hotkeys_summary_lbl.setStyleSheet(
                    "border: none; background: transparent; color: #FCA5A5; font-size: 10px; font-weight: bold;"
                )
            else:
                self.hotkeys_summary_lbl.setText(summary)
                self.hotkeys_summary_lbl.setStyleSheet(
                    "border: none; background: transparent; color: #CBD5E1; font-size: 10px;"
                )
            self.hotkeys_summary_lbl.setToolTip(summary)
        if self.diag_hdr_lbl is not None:
            self.diag_hdr_lbl.setText(f"实时系统诊断与热键（{summary}）")

    def _switch_page(self, idx: int, *, force: bool = False) -> None:
        if not force and 0 <= idx < len(self.nav_btns) and not self.nav_btns[idx].isEnabled():
            return
        if self.pages.currentIndex() == idx:
            return
        self.pages.setCurrentIndex(idx)
        for i, btn in enumerate(self.nav_btns):
            btn.set_active(i == idx)
        if self._on_tab_changed is not None:
            tab_name = self._TAB_NAMES[idx] if 0 <= idx < len(self._TAB_NAMES) else str(idx)
            self._on_tab_changed(idx, tab_name)
        if idx == 4:
            if self._scout_submode == "web" and self.rating_web_panel is not None:
                self.rating_web_panel.ensure_loaded()
            if self._lobby_scout_snapshot is None and not self._lobby_scout_loading and self._on_refresh_lobby_scout is not None:
                self.set_lobby_scout_loading(True)
                self._on_refresh_lobby_scout()
        # Smooth OutCubic fade-in transition on page change (stop prior anim first to prevent dangling Qt C++ pointers).
        # Skip QGraphicsOpacityEffect on the embedded WebEngine tab to avoid Qt6 Windows GPU compositing flicker/blank view.
        self._stop_page_fade_anim()
        w = self.pages.currentWidget()
        skip_fade_for_web = (
            idx == 4
            and self.rating_web_panel is not None
            and self.rating_web_panel.has_live_webengine
        )
        if w is not None and not self._closed and not skip_fade_for_web:
            eff = QGraphicsOpacityEffect(w)
            w.setGraphicsEffect(eff)
            anim = QPropertyAnimation(eff, b"opacity", self)
            anim.setDuration(190)
            anim.setStartValue(0.25)
            anim.setEndValue(1.0)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            self._fade_target = w
            self._fade_anim = anim
            anim.finished.connect(lambda target=w, finished_anim=anim: self._finish_page_fade_anim(target, finished_anim))
            anim.start()

    def _finish_page_fade_anim(self, target: QWidget, anim: QPropertyAnimation) -> None:
        if self._fade_anim is anim:
            self._fade_anim = None
        if self._fade_target is target:
            self._fade_target = None
        if self._closed:
            return
        try:
            from shiboken6 import isValid as _qt_is_valid

            if not _qt_is_valid(self) or not _qt_is_valid(target):
                return
        except ImportError:
            pass
        try:
            target.setGraphicsEffect(None)
        except RuntimeError:
            pass

    def _stop_page_fade_anim(self) -> None:
        anim = getattr(self, "_fade_anim", None)
        target = getattr(self, "_fade_target", None)
        self._fade_anim = None
        self._fade_target = None
        if anim is not None:
            try:
                anim.stop()
            except RuntimeError:
                pass
        if target is not None:
            try:
                from shiboken6 import isValid as _qt_is_valid

                if _qt_is_valid(target):
                    target.setGraphicsEffect(None)
            except (ImportError, RuntimeError):
                pass

    def _trigger_mode_switch(self, patch: str, mode: str, band: str) -> None:
        self.mode_normal_btn.set_active(mode == "normal" and not band)
        self.mode_prism_btn.set_active(mode == "first-prismatic")
        self.mode_high_btn.set_active(band == "high")
        if self._on_switch_dataset:
            self._on_switch_dataset(patch, mode, band)

    def _sync_coach_provider_fields_visibility(self) -> None:
        if self.coach_mode_combo is None:
            return
        mode = str(self.coach_mode_combo.currentData() or "auto").strip().lower()
        show_gemini = mode in ("auto", "gemini")
        show_agy = mode == "agy_cli"
        show_openai = mode == "openai" or (mode == "auto" and self._cfg.is_openai_configured() and not self._cfg.resolved_gemini_api_key())
        if self.gemini_fields_widget is not None:
            self.gemini_fields_widget.setVisible(show_gemini)
        if self.agy_fields_widget is not None:
            self.agy_fields_widget.setVisible(show_agy)
        if self.openai_fields_widget is not None:
            self.openai_fields_widget.setVisible(show_openai)

    def _format_initial_key_hint(self) -> str:
        provider = self._cfg.active_direct_coach_provider()
        proxy_s = self._cfg.proxy_url or "直连（无代理）"
        if provider == "openai":
            o_key = self._cfg.resolved_openai_api_key()
            key_s = mask_api_key(o_key) if o_key else "本地免Key"
            url_s = self._cfg.resolved_openai_base_url() or "https://api.openai.com/v1"
            return f"✓ OpenAI 兼容已就绪（{key_s}） · 模型：{self._cfg.resolved_openai_model()} · 地址：{url_s}"
        if provider == "agy_cli":
            exe = self._cfg.resolved_agy_cli_path()
            m_s = self._cfg.resolved_agy_model() or "默认模型"
            return f"✓ Antigravity CLI 已就绪（{exe}） · 模型：{m_s}"
        eff_key = self._cfg.resolved_gemini_api_key()
        if eff_key:
            src = "本地配置" if self._cfg.gemini_api_key.strip() else "环境变量 GEMINI_API_KEY"
            th_s = (
                f"自适应(最高 {self._cfg.gemini_thinking_level})"
                if self._cfg.gemini_adaptive_thinking
                else self._cfg.gemini_thinking_level
            )
            return f"✓ 已加载 Gemini Key（{mask_api_key(eff_key)} · {src}） · 模型：{self._cfg.gemini_model} · 思考：{th_s} · 代理：{proxy_s}"
        if self._cfg.coach_mode == "agy_cli":
            return "◇ 未检测到 agy 可执行文件：请先安装并运行 agy 完成登录，或手动填写 agy.exe 路径"
        if self._cfg.coach_mode == "openai":
            return "◇ 尚未配置 OpenAI 兼容 Key 或本地地址（如 DeepSeek / OpenRouter / Ollama）"
        return f"◇ 尚未配置 AI 参谋（支持 Gemini / Antigravity CLI / OpenAI 兼容 · 代理：{proxy_s}），当前纯本地 5ms 大数据引擎已生效"

    def _toggle_api_key_visibility(self) -> None:
        if self.gemini_key_edit.echoMode() == QLineEdit.EchoMode.Password:
            self.gemini_key_edit.setEchoMode(QLineEdit.EchoMode.Normal)
            self.toggle_key_btn.setText("隐藏")
        else:
            self.gemini_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.toggle_key_btn.setText("显示")

    def _toggle_openai_key_visibility(self) -> None:
        if self.openai_key_edit is None or self.toggle_openai_key_btn is None:
            return
        if self.openai_key_edit.echoMode() == QLineEdit.EchoMode.Password:
            self.openai_key_edit.setEchoMode(QLineEdit.EchoMode.Normal)
            self.toggle_openai_key_btn.setText("隐藏")
        else:
            self.openai_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.toggle_openai_key_btn.setText("显示")

    def _collect_cfg_from_ui(self) -> AppConfig:
        self._cfg.lockfile_path = self.lockfile_edit.text().strip()
        self._cfg.auto_peek_on_death = self.peek_chk.isChecked()
        self._cfg.combo_overlay_enabled = self.combo_overlay_chk.isChecked()
        self._cfg.force_all_modes = self.force_mode_chk.isChecked()
        if not self._commercial:
            self._cfg.auto_accept_enabled = self.accept_chk.isChecked()
            self._cfg.auto_accept_delay_s = self.accept_delay.value()
            self._cfg.shop_sets_enabled = self.shop_chk.isChecked()
            if hasattr(self, "bench_snipe_chk") and self.bench_snipe_chk is not None:
                self._cfg.bench_snipe_enabled = self.bench_snipe_chk.isChecked()
        self._cfg.clean_overlay_mode = self.clean_chk.isChecked()
        self._cfg.combo_auto_popup_on_picker = not self._cfg.clean_overlay_mode
        self._cfg.picker_recognition_enabled = self.picker_chk.isChecked()
        self._cfg.auto_trigger_coach = self.coach_auto_chk.isChecked()
        self._cfg.auto_first_prismatic_mode = self.auto_first_prismatic_chk.isChecked()
        self._cfg.smart_picker_ai_gate = self.smart_picker_gate_chk.isChecked()
        self._cfg.telemetry_enabled = self.telemetry_chk.isChecked()
        self._cfg.allow_screen_recording_overlays = self.screen_recording_chk.isChecked()
        self._cfg.drawer_show_build_recs = self.drawer_build_recs_chk.isChecked()
        if hasattr(self, "drawer_dock_combo") and self.drawer_dock_combo is not None:
            dock_val = str(self.drawer_dock_combo.currentData() or "top").strip().lower()
            self._cfg.drawer_dock_position = dock_val if dock_val in ("top", "side") else "top"
        if hasattr(self, "pill_click_through_chk") and self.pill_click_through_chk is not None:
            self._cfg.edge_pill_click_through = self.pill_click_through_chk.isChecked()
        if hasattr(self, "data_band_combo") and self.data_band_combo is not None:
            band_val = str(self.data_band_combo.currentData() or "all").strip().lower()
            self._cfg.data_band_mode = band_val if band_val in DATA_BAND_MODES else "all"
        if hasattr(self, "client_locale_combo") and self.client_locale_combo is not None:
            self._cfg.client_locale = normalize_client_locale(self.client_locale_combo.currentData())
        if self._commercial:
            self._cfg.proxy_url = ""
            self._cfg.bridge_enabled = False
            self._cfg.coach_mode = "off" if self._cfg.coach_mode == "off" else "cloud"
            return self._cfg

        if self.proxy_edit is not None:
            self._cfg.proxy_url = self.proxy_edit.text().strip()
        if self.coach_mode_combo is not None:
            self._cfg.coach_mode = str(self.coach_mode_combo.currentData() or "auto")
        if self.gemini_key_edit is not None:
            self._cfg.gemini_api_key = self.gemini_key_edit.text().strip()
        if self.gemini_base_url_edit is not None:
            self._cfg.gemini_base_url = self.gemini_base_url_edit.text().strip().rstrip("/")
        if self.gemini_model_combo is not None:
            self._cfg.gemini_model = self.gemini_model_combo.currentText().strip() or "gemini-4-hydrogen"
        if self.gemini_thinking_combo is not None:
            self._cfg.gemini_thinking_level = str(self.gemini_thinking_combo.currentData() or "medium")
        if self.gemini_adaptive_chk is not None:
            self._cfg.gemini_adaptive_thinking = self.gemini_adaptive_chk.isChecked()
        if self.openai_base_url_edit is not None:
            self._cfg.openai_base_url = self.openai_base_url_edit.text().strip().rstrip("/")
        if self.openai_key_edit is not None:
            self._cfg.openai_api_key = self.openai_key_edit.text().strip()
        if self.openai_model_combo is not None:
            self._cfg.openai_model = self.openai_model_combo.currentText().strip() or "deepseek-chat"
        if self.agy_cli_path_edit is not None:
            self._cfg.agy_cli_path = self.agy_cli_path_edit.text().strip()
        if self.agy_model_edit is not None:
            self._cfg.agy_model = self.agy_model_edit.text().strip()
        return self._cfg

    def _test_gemini_clicked(self) -> None:
        if self._commercial or self.test_gemini_btn is None or self.gemini_conn_status_lbl is None:
            return
        cfg = self._collect_cfg_from_ui()
        self.refresh_legacy_telemetry_notice()
        if self._on_save_settings:
            self._on_save_settings(cfg)
        self.test_gemini_btn.setEnabled(False)
        provider = cfg.selected_test_coach_provider()
        if provider == "openai":
            target_url = cfg.resolved_openai_base_url() or "https://api.openai.com/v1"
            self.gemini_conn_status_lbl.setText(
                f"⏳ 正在验证 OpenAI 兼容接口 {cfg.resolved_openai_model()} ({target_url})..."
            )
        elif provider == "agy_cli":
            m_desc = cfg.resolved_agy_model() or "默认模型"
            self.gemini_conn_status_lbl.setText(
                f"⏳ 正在调用本机 Antigravity CLI (agy · {m_desc}) 验证登录态与无头输出..."
            )
        else:
            test_lbl = "自适应快速自检 low" if cfg.gemini_adaptive_thinking else cfg.gemini_thinking_level
            self.gemini_conn_status_lbl.setText(
                f"⏳ 正在通过 {cfg.proxy_url or '直连'} 验证 {cfg.gemini_model} ({test_lbl}) 并预热长连接..."
            )
        self.gemini_conn_status_lbl.setStyleSheet("border: none; background: transparent; color: #FBBF24; font-size: 11px;")
        if self._on_test_gemini:
            self._on_test_gemini(cfg)

    def set_test_connection_result(self, ok: bool, message: str) -> None:
        if self._commercial or self.test_gemini_btn is None or self.gemini_conn_status_lbl is None:
            return
        self.test_gemini_btn.setEnabled(True)
        self.gemini_conn_status_lbl.setText(("✓ " if ok else "✕ ") + message)
        color = "#09C269" if ok else "#F87171"
        self.gemini_conn_status_lbl.setStyleSheet(f"border: none; background: transparent; color: {color}; font-size: 11px;")

    def set_coach_online(
        self,
        online: bool,
        badge_text: str = "",
        banner_text: str = "",
    ) -> None:
        if online:
            self.coach_badge_lbl.setText(badge_text or "● AI 参谋在线")
            self.coach_badge_lbl.setStyleSheet("border: none; background: transparent; color: #09C269; font-size: 11px; font-weight: bold;")
            self.coach_page_status.setText(banner_text or "AI 实时参谋 · ● 在线已就绪")
        else:
            self.coach_badge_lbl.setText(badge_text or "● 本地 5ms 引擎运行中")
            self.coach_badge_lbl.setStyleSheet("border: none; background: transparent; color: #0AC8B9; font-size: 11px;")
            self.coach_page_status.setText(banner_text or "AI 实时参谋 · 待配置或接入")

    def set_coach_advice(self, advice: CoachAdvicePayload | None) -> None:
        if advice is None:
            return
        lines: list[str] = []
        if advice.augment_pick_advice:
            lines.append(f"【三选一建议】{advice.augment_pick_advice}")
        for it in advice.next_items:
            lines.append(f"◈ [{it.priority}] {it.name} — {it.reason}")
        if advice.tactical_summary:
            lines.append(f"\n战术思路：{advice.tactical_summary}")
        lines.append(f"\n更新时间：{advice.updated_at}（来源：{advice.source}）")
        self.coach_page_body.setText("\n".join(lines))

    def set_datasets(self, datasets: list[DatasetDescriptor]) -> None:
        self._datasets = list(datasets)
        normal_ds = next((ds for ds in self._datasets if ds.mode == "normal"), None)
        if normal_ds is not None:
            self._normal_patch = "latest"
            disp = format_display_patch(normal_ds.patch).split("（")[0]
            self.mode_normal_btn.setText(f"{disp} 常规模式")
        prism_ds = next((ds for ds in self._datasets if ds.mode == "first-prismatic"), None)
        if prism_ds is not None:
            self._prism_patch = prism_ds.patch
            disp = format_display_patch(prism_ds.patch).split("（")[0]
            self.mode_prism_btn.setText(f"{disp} 首次必棱彩")
        for ds in self._datasets:
            if ds.mode == "normal" and ds.bands:
                self._high_band_patch = ds.patch
                disp = format_display_patch(ds.patch).split("（")[0]
                self.mode_high_btn.setText(f"{disp} 前5%高分段")
                break

    def _get_item_pixmap(self, item_id: str, size: int = 26) -> QPixmap | None:
        norm = normalize_item_id(item_id)
        if not norm or self._store is None:
            return None
        key = (norm, size)
        cached = self._item_icon_cache.get(key)
        if cached is not None:
            return cached
        path = self._store.static.icons_dir / "item" / f"{norm}.png"
        if path.exists() and path.stat().st_size > 200:
            pm = QPixmap(str(path))
            if not pm.isNull():
                scaled = pm.scaled(
                    size,
                    size,
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation,
                )
                self._item_icon_cache[key] = scaled
                return scaled
        if norm not in self._fetching_item_icons:
            self._fetching_item_icons.add(norm)
            store = self._store

            def _fetch() -> None:
                try:
                    p = store.static.ensure_icon("item", norm)
                    if p is not None and p.exists():
                        self._ui_invoker.invoke.emit(self._refresh_current_item_icons)
                finally:
                    self._fetching_item_icons.discard(norm)

            threading.Thread(target=_fetch, name=f"HexLwItem-{norm}", daemon=True).start()
        return None

    def _refresh_current_item_icons(self) -> None:
        if self._selected_hero_id and self.pages.currentIndex() == 0:
            self._render_hero_detail(self._selected_hero_id)
        elif self.pages.currentIndex() == 1 and self.special_list.currentRow() >= 0:
            self._on_special_selected(self.special_list.currentRow())

    def _refresh_locale_ocr_hint(self) -> None:
        if not hasattr(self, "client_locale_combo") or self.client_locale_combo is None:
            return
        loc = normalize_client_locale(self.client_locale_combo.currentData())
        try:
            info = check_locale_ocr_readiness(loc)
        except Exception:
            info = {
                "ok": True,
                "mode": "sc_t2s_fallback" if loc == "zh_tw" else "native_cn",
                "can_install_tw": loc == "zh_tw",
                "summary": "已就绪",
            }
        mode = str(info.get("mode") or "")
        summary = str(info.get("summary") or "")
        if mode == "native_cn":
            short_txt, color = "简体就绪", "#0AC8B9"
        elif mode == "native_tw":
            short_txt, color = "繁中就绪", "#0AC8B9"
        elif mode == "sc_t2s_fallback":
            short_txt, color = "免装简转繁", "#C8AA6E"
        else:
            from importlib.util import find_spec
            if find_spec("rapidocr_onnxruntime") is not None:
                short_txt, color = "AI 备选", "#C8AA6E"
                summary = "Windows OCR 不可用，使用本地 PP-OCRv4 识别"
            else:
                short_txt, color = "缺OCR包", "#FCA5A5"
        if hasattr(self, "locale_ocr_hint_lbl") and self.locale_ocr_hint_lbl is not None:
            self.locale_ocr_hint_lbl.setText(short_txt)
            self.locale_ocr_hint_lbl.setStyleSheet(
                f"border: none; background: transparent; color: {color}; font-size: 10px;"
            )
            self.locale_ocr_hint_lbl.setToolTip(summary or short_txt)
        if hasattr(self, "install_tw_ocr_btn") and self.install_tw_ocr_btn is not None:
            self.install_tw_ocr_btn.setVisible(bool(loc == "zh_tw" and info.get("can_install_tw")))

    def _open_user_agreement_dialog(self) -> None:
        from hex_helper.ui.account_dialogs import UserAgreementDialog

        UserAgreementDialog(self).exec()

    def _install_tw_ocr_clicked(self) -> None:
        ok, msg = trigger_install_ocr_pack("zh-TW")
        if hasattr(self, "locale_ocr_hint_lbl") and self.locale_ocr_hint_lbl is not None:
            short = "已发起安装" if ok else "请手动安装"
            color = "#0AC8B9" if ok else "#FBBF24"
            self.locale_ocr_hint_lbl.setText(short)
            self.locale_ocr_hint_lbl.setStyleSheet(
                f"border: none; background: transparent; color: {color}; font-size: 10px;"
            )
            self.locale_ocr_hint_lbl.setToolTip(msg)

    def _refresh_data_band_hint(self) -> None:
        if not hasattr(self, "data_band_hint_lbl") or self.data_band_hint_lbl is None:
            return
        text, color, tooltip = resolve_lookup_band_hint(self._store)
        self.data_band_hint_lbl.setText(text)
        self.data_band_hint_lbl.setStyleSheet(
            f"border: none; background: transparent; color: {color}; font-size: 10px;"
        )
        self.data_band_hint_lbl.setToolTip(tooltip)

    def bind_store(self, store: DataStore) -> None:
        self._store = store
        self._refresh_data_band_hint()
        if hasattr(self, "client_locale_combo") and self.client_locale_combo is not None:
            target_loc = normalize_client_locale(getattr(store, "client_locale", getattr(self._cfg, "client_locale", "zh_cn")))
            idx_l = self.client_locale_combo.findData(target_loc)
            if idx_l >= 0 and self.client_locale_combo.currentIndex() != idx_l:
                self.client_locale_combo.blockSignals(True)
                self.client_locale_combo.setCurrentIndex(idx_l)
                self.client_locale_combo.blockSignals(False)
            self._refresh_locale_ocr_hint()
        if store.descriptor:
            disp = format_display_patch(store.descriptor.patch)
            short_ver = disp.split("（")[0]
            mode = "首次必棱彩" if store.descriptor.mode == "first-prismatic" else "常规"
            band = f" · {store.active_band}" if store.active_band else ""
            self.status_title_lbl.setText(f"HEXHELPER · {short_ver}")
            self.status_lbl.setText(
                f"{disp} · {mode}{band}  |  {len(store.all_heroes())} 英雄 · {len(store.all_augments())} 海克斯"
            )
            self.version_lbl.setText(f"v{APP_VERSION} · {short_ver}")
        self._populate_local_builds()
        self._filter_heroes(self.search_edit.text())
        if self._selected_hero_id:
            self._render_hero_detail(self._selected_hero_id)
        if self.hero_list.count() > 0 and self.hero_list.currentRow() < 0:
            self.hero_list.setCurrentRow(0)
        self._filter_special_list(self.special_search.text())
        if self.special_list.currentRow() >= 0:
            self._on_special_selected(self.special_list.currentRow())

    def update_diagnostics(self, lines: list[str]) -> None:
        self.diag_text.setPlainText("\n".join(lines))

    def _populate_local_builds(self) -> None:
        combo = self.local_builds_combo
        combo.clear()
        if self._store is None or not getattr(self._store, "local_match_count", 0):
            combo.hide()
            return
        routes = []
        for hero in self._store.all_heroes():
            hid = hero.hero_id
            for t in get_hero_build_templates(self._store, hid, data_band_mode=self._cfg.data_band_mode):
                n = self._store.get_build_sample(hid, t.items, t.required_augment_id).total.games
                if n:
                    name = self._store.display_hero_name(hid, hero.name)
                    routes.append((-n, name, t.label.split("(")[0], hid, t.choice_id))
        for neg_n, name, label, hid, choice in sorted(routes):
            combo.addItem(f"{name} · {label}  {-neg_n:,} 场", (hid, choice))
        combo.setPlaceholderText(f"本机记录 {self._store.local_match_count:,} 局 · 查看 {len(routes)} 套")
        combo.setCurrentIndex(-1)
        combo.setVisible(bool(routes))

    def refresh_playstyle_history(self) -> None:
        self._populate_local_builds()
        if self._store is not None and self._selected_hero_id:
            self._render_hero_detail(self._selected_hero_id)

    def _jump_to_local_build(self, index: int) -> None:
        target = self.local_builds_combo.itemData(index)
        if not target:
            return
        hid, choice = target
        self.search_edit.clear()
        for row in range(self.hero_list.count()):
            if str(self.hero_list.item(row).data(Qt.ItemDataRole.UserRole)) == hid:
                # Prime the preview before currentItemChanged renders the new hero.
                self._selected_hero_id = hid
                self._history_expanded = True
                self._preview_profile = choice
                if self.hero_list.currentRow() == row:
                    self._render_hero_detail(hid)
                else:
                    self.hero_list.setCurrentRow(row)
                break
        self.local_builds_combo.setCurrentIndex(-1)

    def _filter_heroes(self, query: str) -> None:
        self.hero_list.clear()
        if self._store is None:
            return
        q = query.strip().lower()
        q_fold = t2s_normalize(q).lower()
        for h in self._store.all_heroes():
            disp_name = self._store.display_hero_name(h.hero_id, h.name)
            disp_low = disp_name.lower()
            disp_fold = t2s_normalize(disp_name).lower()
            if q and (
                q not in disp_low
                and q not in h.name.lower()
                and q not in h.title.lower()
                and (not q_fold or q_fold not in disp_fold)
            ):
                continue
            tier = score_hero_tier(h.win_rate)
            item = QListWidgetItem(f"[{tier:<2}]  #{h.rank:<3}  {disp_name}    {h.win_rate * 100:.2f}%")
            item.setData(Qt.ItemDataRole.UserRole, h.hero_id)
            if disp_name != h.name:
                item.setToolTip(f"{disp_name}（国服：{h.name}）")
            cached_pm = self._icon_cache.get(h.hero_id)
            if cached_pm is not None:
                item.setIcon(QIcon(cached_pm))
            self.hero_list.addItem(item)
        if self._ui_ready and self._on_search_settled is not None:
            clean = (query or "").strip()
            if clean != self._last_hero_search_query:
                self._last_hero_search_query = clean
                if clean:
                    cnt = self.hero_list.count()
                    self._schedule_search_settled(len(clean), cnt, clean[:24] if cnt == 0 else "")

    def _clear_detail(self) -> None:
        old = self.detail_scroll.takeWidget()
        if old is not None:
            old.hide()
            old.setParent(None)
            old.deleteLater()
        self.detail_container = QWidget()
        self.detail_container.setStyleSheet("background: transparent;")
        self.detail_lay = QVBoxLayout(self.detail_container)
        self.detail_lay.setContentsMargins(4, 2, 10, 10)
        self.detail_lay.setSpacing(10)
        self.detail_scroll.setWidget(self.detail_container)

    def _on_hero_selected(self, cur: QListWidgetItem | None, _prev=None) -> None:
        if cur is None or self._store is None:
            return
        hid = str(cur.data(Qt.ItemDataRole.UserRole))
        if self._selected_hero_id != hid:
            self._history_expanded = False
            self._preview_profile = self._cfg.hero_playstyles.get(hid, "")
        self._selected_hero_id = hid
        self._render_hero_detail(hid)

        if hid not in self._icon_cache:
            store = self._store

            def fetch_icon() -> None:
                path = store.static.ensure_icon("champion", hid)
                if path is not None:
                    def apply_icon() -> None:
                        pm = _circular_icon(str(path), 62, "#C8AA6E")
                        if not pm.isNull():
                            self._icon_cache[hid] = pm
                            if self._selected_hero_id == hid:
                                self._render_hero_detail(hid)

                    self._ui_invoker.invoke.emit(apply_icon)

            threading.Thread(target=fetch_icon, daemon=True).start()

    def _show_playstyle(self, hid: str, profile: str) -> None:
        if hid == self._selected_hero_id:
            self._preview_profile = profile
            self._render_hero_detail(hid)

    def _favourite_playstyle(self, hid: str, profile: str) -> None:
        if hid != self._selected_hero_id or self._on_favourite_playstyle is None:
            return
        self._on_favourite_playstyle(hid, profile)
        self._render_hero_detail(hid)

    def _render_hero_detail(self, hid: str) -> None:
        if self._store is None:
            return
        band = self._cfg.data_band_mode
        hero = self._store.get_hero(hid, band_mode=band)
        if hero is None:
            return

        self._clear_detail()
        tier = score_hero_tier(hero.win_rate)

        # 1. Hero Showcase Banner Card with Shadow & Sculpted Serif Title
        banner = HextechInteractiveCard("#C8AA6E")
        banner.setMinimumWidth(0)
        bh = QHBoxLayout(banner)
        bh.setContentsMargins(12, 10, 12, 10)
        bh.setSpacing(10)

        avatar = QLabel()
        avatar.setFixedSize(56, 56)
        avatar.setStyleSheet("border: none; background: transparent;")
        pm = self._icon_cache.get(hid)
        if pm is None:
            disk_ico = self._store.static.icons_dir / "champion" / f"{hid}.png"
            if disk_ico.exists() and disk_ico.stat().st_size > 200:
                loaded_pm = _circular_icon(str(disk_ico), 54, "#C8AA6E")
                if not loaded_pm.isNull():
                    self._icon_cache[hid] = loaded_pm
                    pm = loaded_pm
        avatar.setPixmap(pm if pm is not None else load_app_pixmap(54))
        bh.addWidget(avatar)

        title_col = QVBoxLayout()
        title_col.setSpacing(4)
        top_line = QHBoxLayout()
        t_badge = QLabel(tier)
        t_badge.setFont(latin_serif_font(10, bold=True, letter_spacing=0.8))
        t_badge.setStyleSheet(tier_badge_qss(tier))
        hero_disp = self._store.display_hero_name(hid, hero.name)
        name_lbl = QLabel(hero_disp)
        name_lbl.setFont(display_font(16, bold=True, letter_spacing=1.0))
        name_lbl.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")
        if hero_disp != hero.name:
            name_lbl.setToolTip(f"{hero_disp}（国服：{hero.name}）")
        sub_lbl = QLabel(f"·  {hero.title}")
        sub_lbl.setMinimumWidth(0)
        sub_lbl.setFont(display_font(10, bold=False, letter_spacing=0.4))
        sub_lbl.setStyleSheet("border: none; background: transparent; color: #A09B8C;")
        top_line.addWidget(t_badge)
        top_line.addWidget(name_lbl)
        top_line.addWidget(sub_lbl)
        top_line.addStretch(1)
        title_col.addLayout(top_line)
        from hex_helper.data.aram_balance import balance_detail
        summary = balance_detail(hid)
        if summary:
            balance = QLabel(summary)
            balance.setToolTip("普通大乱斗基础数值，海克斯模式可能另有调整，以游戏内为准。")
            balance.setWordWrap(True)
            balance.setStyleSheet("color: #BAD6ED; border: none; background: transparent; font-size: 11px;")
            title_col.addWidget(balance)

        spells = self._store.get_hero_spells(hid)[:2]
        if spells:
            sp_txt = "  |  ".join(
                f"{self._store.static.get_spell_name(s.spell_ids[0])}+{self._store.static.get_spell_name(s.spell_ids[1])} ({s.win_rate * 100:.1f}%)"
                for s in spells
            )
            sp_lbl = QLabel(f"推荐召唤师技能：{sp_txt}")
            sp_lbl.setWordWrap(True)
            sp_lbl.setMinimumWidth(0)
            sp_lbl.setStyleSheet("border: none; background: transparent; color: #2DD4BF; font-size: 11px;")
            title_col.addWidget(sp_lbl)
        bh.addLayout(title_col, 1)

        # Modern KPI Tiles (compact padding so 940px never clips!)
        for k_title, k_val, k_color in (
            ("版本胜率", f"{hero.win_rate * 100:.2f}%", "#2DD4BF" if hero.win_rate >= 0.50 else "#F1F5F9"),
            ("全英雄排名", f"#{hero.rank}", "#FBBF24"),
            ("有效场次", f"{hero.games:,}", "#E2E8F0"),
        ):
            kpi = QFrame()
            kpi.setStyleSheet(
                "QFrame { background-color: rgba(15, 23, 42, 228); "
                "border: 1px solid rgba(148, 163, 184, 42); border-radius: 8px; }"
            )
            kl = QVBoxLayout(kpi)
            kl.setContentsMargins(10, 6, 10, 6)
            kl.setSpacing(2)
            l1 = QLabel(k_title)
            l1.setStyleSheet("border: none; background: transparent; color: #94A3B8; font-size: 9px;")
            l2 = QLabel(k_val)
            l2.setFont(display_font(12, bold=True, letter_spacing=0.4))
            l2.setStyleSheet(f"border: none; background: transparent; color: {k_color};")
            kl.addWidget(l1, alignment=Qt.AlignmentFlag.AlignCenter)
            kl.addWidget(l2, alignment=Qt.AlignmentFlag.AlignCenter)
            bh.addWidget(kpi)

        self.detail_lay.addWidget(banner)

        templates = get_hero_build_templates(self._store, hid, data_band_mode=band)
        chosen = selected_template(templates, self._preview_profile)
        profile = chosen.choice_id if chosen else ""
        if templates:
            style_row = QHBoxLayout()
            style_row.addWidget(playstyle_buttons(
                self._store, templates, profile, lambda p: self._show_playstyle(hid, p),
                hero_id=hid,
            ), 1)
            favourite = self._cfg.hero_playstyles.get(hid, "")
            if self._on_favourite_playstyle and (profile or favourite):
                clear = not profile or profile == favourite
                save_btn = QPushButton("★ 取消常用" if clear else "☆ 设为常用")
                save_btn.setObjectName("favourite_playstyle")
                save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                save_btn.setFixedHeight(27)
                save_btn.setToolTip("只记住这个英雄的玩法。选人时可临时改动，已开始的对局不受影响。")
                save_btn.setStyleSheet(
                    "QPushButton {color:#E7CC91; border:none; background:transparent; font-size:12px;}"
                    "QPushButton:hover {color:#FFF1C9;}"
                )
                save_btn.clicked.connect(lambda _=False: self._favourite_playstyle(hid, "" if clear else profile))
                style_row.addWidget(save_btn)
            self.detail_lay.addLayout(style_row)
        sample = EMPTY_SAMPLE
        if chosen:
            core_text = "  →  ".join(self._store.display_item_name(i) for i in chosen.items)
            info = (f"核心出装胜率 {chosen.win_rate:.1%} · {chosen.games:,} 场"
                    if chosen.games and chosen.win_rate is not None else "玩法预设 · 无独立胜率")
            core_line = QLabel(f"{core_text}    {info}")
            core_line.setObjectName("playstyle_core")
            core_line.setWordWrap(True)
            core_line.setStyleSheet("color:#C4D2E4; font-size:12px;")
            self.detail_lay.addWidget(core_line)
            sample = self._store.get_build_sample(hid, chosen.items, chosen.required_augment_id)
            self.detail_lay.addWidget(build_history_panel(
                self._store, sample, expanded=self._history_expanded, required_id=chosen.required_augment_id,
                all_ranks=band == "all" and not self._store.active_band,
                on_expand=lambda opened: setattr(self, "_history_expanded", opened),
            ))

        # 2. Top 10 Augments 2-Column Tactile Hextech Grid
        scored = []
        for aid, st in self._store.get_hero_augments(hid).items():
            aug = self._store.get_augment(aid)
            if not aug:
                continue
            if band != "all":
                st = self._store.get_hero_augment_stat(hid, aid, band_mode=band) or st
            rdist = self._store.get_hero_rarity_distribution(hid, aug.rarity)
            scored.append(
                score_hero_augment(
                    aid,
                    aug.name,
                    aug.rarity,
                    hero.win_rate,
                    st.wins,
                    st.games,
                    st.low_sample,
                    rarity_dist=rdist,
                )
            )
        scored.sort(key=lambda s: s.delta, reverse=True)

        preview = recommend_playstyle_augments(self._store, hid, profile, data_band_mode=band) if profile else []
        matches = {d.base_score.augment_id: d for d in preview}
        if preview:
            heading = f"{chosen.label} · 适配海克斯   /   胜率按英雄统计"
        elif chosen:
            heading = "适配样本不足 · 先看英雄综合推荐"
        else:
            heading = "英雄综合推荐 · 海克斯 TOP 10"
        aug_hdr = QLabel(heading)
        aug_hdr.setObjectName("playstyle_heading")
        aug_hdr.setWordWrap(True)
        aug_hdr.setFont(display_font(11, bold=True, letter_spacing=0.6))
        aug_hdr.setStyleSheet("color: #CBD5E1; padding-top: 4px;")
        self.detail_lay.addWidget(aug_hdr)

        grid_wrap = QWidget()
        grid_wrap.setMinimumWidth(0)
        grid_wrap.setStyleSheet("background: transparent;")
        grid = QGridLayout(grid_wrap)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(8)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        display_scores = [d.base_score for d in preview] if preview else scored[:10]
        for idx, s in enumerate(display_scores):
            r_color, r_label = RARITY_COLORS.get(s.rarity, ("#785A28", ""))
            card = HextechInteractiveCard(r_color)
            card.setMinimumWidth(0)
            card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            cl = QHBoxLayout(card)
            cl.setContentsMargins(8, 6, 8, 6)
            cl.setSpacing(6)

            tb = QLabel(s.tier)
            tb.setFixedWidth(34)
            tb.setAlignment(Qt.AlignmentFlag.AlignCenter)
            tb.setFont(display_font(9, bold=True, letter_spacing=0.4))
            tb.setStyleSheet(tier_badge_qss(s.tier))

            mid = QVBoxLayout()
            mid.setSpacing(1)
            aug_disp = self._store.display_augment_name(s.augment_id, s.name)
            nm = QLabel(aug_disp)
            nm.setMinimumWidth(0)
            nm.setFont(display_font(10, bold=True, letter_spacing=0.4))
            nm.setStyleSheet("border: none; background: transparent; color: #F0E6D2;")
            if aug_disp != s.name:
                nm.setToolTip(f"{aug_disp}（国服：{s.name}）")
            match = matches.get(s.augment_id)
            meta = QLabel(f"{r_label} · {s.sample_label}")
            if match:
                match_reason = match.shift_reason or "与所选玩法的机制契合"
                tooltip = f"{match_reason}\n上方胜率按{hero_disp}的所有玩法统计"
                if s.augment_id in sample.cards:
                    tooltip += "\n" + comparison_tip(sample.compare(s.augment_id))
                if match.local_shift:
                    tooltip += f"\n本机同套评分修正 {match.local_shift:+.1f} 分"
                meta.setToolTip(tooltip)
                card.setToolTip(tooltip)
                if match_reason.startswith("玩法核心"):
                    meta.setText(f"玩法核心 · {s.sample_label}")
                elif idx == 0:
                    meta.setText(f"优先看 · {r_label} · {s.sample_label}")
                if match.local_shift:
                    meta.setText(f"同套 {match.local_shift:+.1f} 分 · {s.sample_label}")
            meta.setMinimumWidth(0)
            meta.setStyleSheet("border: none; background: transparent; color: #A09B8C; font-size: 10px;")
            mid.addWidget(nm)
            mid.addWidget(meta)

            right = QVBoxLayout()
            right.setSpacing(1)
            dl = QLabel(f"{s.delta * 100:+.2f}%")
            dl.setAlignment(Qt.AlignmentFlag.AlignRight)
            dl.setFont(display_font(10, bold=True, letter_spacing=0.4))
            delta_color = "#0AC8B9" if s.delta >= 0 else "#E49F91"
            dl.setStyleSheet(f"border: none; background: transparent; color: {delta_color};")
            wl = QLabel(f"胜率 {s.raw_win_rate * 100:.1f}%")
            wl.setAlignment(Qt.AlignmentFlag.AlignRight)
            wl.setStyleSheet("border: none; background: transparent; color: #F0E6D2; font-size: 10px;")
            right.addWidget(dl)
            right.addWidget(wl)

            cl.addWidget(tb)
            cl.addLayout(mid, 1)
            cl.addLayout(right)
            grid.addWidget(card, idx // 2, idx % 2)
        self.detail_lay.addWidget(grid_wrap)

        # 3. Destiny's Weapon Showcase
        destiny = rank_destiny_items(self._store, hid, limit=4, profile=chosen.profile if chosen else "")
        if destiny:
            d_card = HextechInteractiveCard("#C89B3C")
            d_card.setMinimumWidth(0)
            dl = QVBoxLayout(d_card)
            dl.setContentsMargins(12, 8, 12, 8)
            dl.setSpacing(6)
            dh = QLabel("命运之武器（3081）专属绑定装胜率榜")
            dh.setFont(display_font(10, bold=True, letter_spacing=0.5))
            dh.setStyleSheet("border: none; background: transparent; color: #F8FAFC;")
            dl.addWidget(dh)
            d_grid = QGridLayout()
            d_grid.setSpacing(6)
            for d_idx, d in enumerate(destiny):
                d_disp = self._store.display_item_name(d.item_id, d.name)
                pill = QLabel(f"{d_disp}  {d.win_rate * 100:.1f}% ({d.delta * 100:+.1f}%)")
                pill.setMinimumWidth(0)
                if d_disp != d.name:
                    pill.setToolTip(f"{d_disp}（国服：{d.name}）")
                pill.setStyleSheet(
                    "background-color: rgba(15, 23, 42, 215); border: 1px solid rgba(251, 191, 36, 95); "
                    "border-radius: 7px; padding: 5px 10px; color: #F8FAFC; font-weight: bold; font-size: 11px;"
                )
                d_grid.addWidget(pill, d_idx // 2, d_idx % 2)
            d_grid.setColumnStretch(0, 1)
            d_grid.setColumnStretch(1, 1)
            dl.addLayout(d_grid)
            self.detail_lay.addWidget(d_card)

        # 4. Ordered Core 3-Item Builds Top 3
        builds = shop_routes(self._store, hid, band, profile)
        sig = get_hero_signature_db().get(hid, hero.name)
        if sig is not None and not profile:
            sig_names = " › ".join(self._store.display_item_name(i) for i in sig.signature_items[:5])
            sig_lbl = QLabel(f"海克斯招牌定位（低权重参考，以大数据为准）：【{sig.archetype}】{sig_names} — {sig.note}")
            sig_lbl.setWordWrap(True)
            sig_lbl.setStyleSheet(
                "background-color: rgba(15, 28, 46, 210); border: 1px solid rgba(56, 189, 248, 72); "
                "border-radius: 8px; padding: 7px 12px; color: #E2E8F0; font-size: 11px;"
            )
            self.detail_lay.addWidget(sig_lbl)
        if builds:
            b_hdr = QLabel("商店装备页预览" if self._cfg.shop_sets_enabled else "装备页预览 · 可在设置中开启写入商店")
            b_hdr.setFont(display_font(11, bold=True, letter_spacing=0.6))
            b_hdr.setStyleSheet("color: #CBD5E1; padding-top: 4px;")
            self.detail_lay.addWidget(b_hdr)

            for b in builds:
                bc = HextechInteractiveCard("#38BDF8")
                bl = QHBoxLayout(bc)
                bl.setContentsMargins(12, 7, 12, 7)
                bl.setSpacing(6)
                label = QLabel(b.label.split("(")[0])
                local_n = self._store.get_build_sample(hid, b.items, b.required_augment_id).total.games
                label.setToolTip(b.label + (f"\n本机同套 {local_n:,} 场 · 按结算时持有的三件核心装统计" if local_n else ""))
                label.setStyleSheet("border:none; color:#9CDDD9; font-size:11px; font-weight:bold;")
                bl.addWidget(label)
                for idx_i, iid in enumerate(b.items):
                    if idx_i > 0:
                        sep = QLabel("›")
                        sep.setStyleSheet("border: none; background: transparent; color: #64748B; font-weight: bold; font-size: 13px;")
                        bl.addWidget(sep)
                    info = self._store.get_item_info(iid)
                    it_disp = self._store.display_item_name(iid, info.name)
                    ico = QLabel()
                    ico.setFixedSize(28, 28)
                    ico.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    ico.setStyleSheet("background-color: #0F172A; border: 1px solid rgba(148, 163, 184, 65); border-radius: 6px;")
                    ipm = self._get_item_pixmap(iid, 24)
                    if ipm is not None:
                        ico.setPixmap(ipm)
                    else:
                        ico.setText(it_disp[:1])
                    ico.setToolTip(f"{it_disp} ({info.gold}G)" if it_disp == info.name else f"{it_disp}（国服：{info.name} · {info.gold}G）")
                    nm_lbl = QLabel(it_disp)
                    nm_lbl.setStyleSheet("border: none; background: transparent; color: #F0E6D2; font-weight: bold; font-size: 12px;")
                    bl.addWidget(ico)
                    nm_lbl.setMinimumWidth(0)
                    nm_lbl.setToolTip(f"{it_disp}（国服：{info.name}）" if it_disp != info.name else it_disp)
                    bl.addWidget(nm_lbl)
                ml = QLabel(b.stats)
                ml.setStyleSheet("border: none; background: transparent; color: #0AC8B9; font-size: 11px;")
                bl.addStretch(1)
                bl.addWidget(ml)
                self.detail_lay.addWidget(bc)

        # 5. Bottom 4 Traps
        if not profile and len(scored) >= 4:
            trap_names = "   |   ".join(
                f"{self._store.display_augment_name(s.augment_id, s.name)} ({s.delta * 100:+.1f}%)"
                for s in scored[-4:]
            )
            trap_lbl = QLabel(f"避坑海克斯：{trap_names}")
            trap_lbl.setWordWrap(True)
            trap_lbl.setStyleSheet(
                "background-color: rgba(127, 29, 29, 105); border: 1px solid rgba(248, 113, 113, 110); "
                "border-radius: 8px; padding: 8px 12px; color: #FCA5A5; font-size: 11px;"
            )
            self.detail_lay.addWidget(trap_lbl)

        self.detail_lay.addStretch(1)

    def _on_rescan_lol_done(self, info, err: str = "") -> None:
        self._lol_rescan_in_flight = False
        if self._closed:
            return
        if self.rescan_lol_btn is not None:
            self.rescan_lol_btn.setEnabled(True)
        if err:
            self.set_lol_rescan_result("", f"侦测客户端失败：{err}", False)
            return
        if info is not None:
            self._cfg.lockfile_path = str(info.lockfile_path)
            self._cfg.lol_install_dir = str(info.install_dir)
            self.set_lol_rescan_result(str(info.lockfile_path), f"已定位：{info.install_dir} [{info.source}]", True)
            if self._on_save_settings:
                self._on_save_settings(self._collect_cfg_from_ui())
        else:
            self.set_lol_rescan_result("", "未自动检测到《英雄联盟》客户端，请点「浏览选择」手动指定", False)

    def _rescan_lol_clicked(self) -> None:
        if self._on_rescan_lol:
            self._on_rescan_lol()
            return
        if self._lol_rescan_in_flight:
            return
        self._lol_rescan_in_flight = True
        if self.rescan_lol_btn is not None:
            self.rescan_lol_btn.setEnabled(False)
        if hasattr(self, "lol_detect_status_lbl"):
            self.lol_detect_status_lbl.setStyleSheet("border: none; background: transparent; color: #FBBF24; font-size: 11px;")
            self.lol_detect_status_lbl.setText("⏳ 正在全盘侦测《英雄联盟》客户端路径...")
        preferred = self.lockfile_edit.text().strip()

        def worker() -> None:
            try:
                clear_locator_cache()
                info = detect_primary_lol_install(preferred_path=preferred, allow_disk_scan=True)
                self._ui_invoker.invoke.emit(lambda r=info: self._on_rescan_lol_done(r))
            except Exception as exc:
                self._ui_invoker.invoke.emit(lambda e=str(exc): self._on_rescan_lol_done(None, err=e))

        threading.Thread(target=worker, name="HexLolRescan", daemon=True).start()

    def _browse_lockfile(self) -> None:
        if self._commercial:
            chosen_dir = QFileDialog.getExistingDirectory(self, "选择《英雄联盟》安装根目录或 LeagueClient 目录")
            if chosen_dir:
                from pathlib import Path

                info = validate_lol_install_dir(Path(chosen_dir), source="manual")
                if info is not None:
                    self._cfg.lol_install_dir = str(info.install_dir)
                    self._cfg.lockfile_path = str(info.lockfile_path)
                    self.set_lol_rescan_result(str(info.lockfile_path), f"已手动定位：{info.install_dir}", True)
                    if self._on_save_settings:
                        self._on_save_settings(self._collect_cfg_from_ui())
                    return
                self.set_lol_rescan_result(
                    "",
                    f"所选目录未检测到 LeagueClient.exe / League of Legends.exe：{chosen_dir}，请重新选择《英雄联盟》安装目录",
                    False,
                )
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择 LeagueClient lockfile")
        if path:
            self.lockfile_edit.setText(path)

    def sync_screen_recording_checkbox(self, allowed: bool) -> None:
        """Synchronize the screen-recording checkbox and backing config with overlay menu toggles."""
        flag = bool(allowed)
        self._cfg.allow_screen_recording_overlays = flag
        chk = getattr(self, "screen_recording_chk", None)
        if chk is not None:
            was_blocked = chk.blockSignals(True)
            try:
                chk.setChecked(flag)
            finally:
                chk.blockSignals(was_blocked)

    def sync_drawer_build_recs_checkbox(self, enabled: bool) -> None:
        """Synchronize the drawer build-recommendations checkbox with right-sidebar toggles."""
        flag = bool(enabled)
        self._cfg.drawer_show_build_recs = flag
        chk = getattr(self, "drawer_build_recs_chk", None)
        if chk is not None:
            was_blocked = chk.blockSignals(True)
            try:
                chk.setChecked(flag)
            finally:
                chk.blockSignals(was_blocked)

    def _save_clicked(self) -> None:
        before = self._safe_settings_snapshot() if self._on_settings_changed is not None else None
        cfg = self._collect_cfg_from_ui()
        self.refresh_legacy_telemetry_notice()
        if self._on_save_settings:
            self._on_save_settings(cfg)
        if before is not None and self._on_settings_changed is not None:
            after = self._safe_settings_snapshot()
            changed = {k: after[k] for k in after if before.get(k) != after.get(k)}
            if changed:
                self._on_settings_changed(changed)
        if not self._commercial and self.gemini_conn_status_lbl is not None:
            self.gemini_conn_status_lbl.setText(self._format_initial_key_hint())
            color = "#09C269" if cfg.active_direct_coach_provider() else "#0AC8B9"
            self.gemini_conn_status_lbl.setStyleSheet(f"border: none; background: transparent; color: {color}; font-size: 11px;")

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closed = True
        self._stop_page_fade_anim()
        if self._search_settle_timer is not None and self._search_settle_timer.isActive():
            self._search_settle_timer.stop()
        if self.rating_web_panel is not None:
            self.rating_web_panel.shutdown_webview()
        super().closeEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and event.position().y() <= 68:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._drag_offset is not None:
            self.move(event.globalPosition().toPoint() - self._drag_offset)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._drag_offset = None
