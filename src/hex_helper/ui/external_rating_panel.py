"""Embedded official web-page hidden MMR viewer (AramHex / ARAMKit / Hexdata) for LookupWindow & in-game overlay.

Strictly loads each platform's own public shareable URL inside a visible QWebEngineView
(or gracefully falls back to opening the system browser when QtWebEngine is unavailable or
running under QT_QPA_PLATFORM=offscreen). Never bypasses login, CAPTCHA, Turnstile, or PoW.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import webbrowser
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import quote

from PySide6.QtCore import QPoint, QRect, Qt, QTimer, QUrl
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
_RATE_LIMIT_KEYWORDS: tuple[str, ...] = ("上限", "限流", "频繁", "429", "次数", "明日", "稍后再试", "关闭")

_EXTRACT_SCORE_JS = """
(() => {
  const msgEl = document.querySelector('#msg');
  const msgTxt = (msgEl && !msgEl.hidden ? (msgEl.innerText || '') : '').trim();
  const isErr = !!(msgEl && msgEl.classList && msgEl.classList.contains('err') && msgTxt);
  const bigEl = document.querySelector('#res .rcard.main .big') || document.querySelector('#res .rcard .big');
  const bandEl = document.querySelector('#res .rcard.main .band') || document.querySelector('#res .rcard .band');
  const warnEl = document.querySelector('#res .rcard.main .sample-warning');
  let score = bigEl ? (bigEl.innerText || '').replace(/\\s+/g, '') : '';
  let band = bandEl ? (bandEl.innerText || '').trim() : '';
  let warn = warnEl ? (warnEl.innerText || '').trim() : '';
  if (!score && !warn && !isErr) {
    const body = (document.body && document.body.innerText) ? document.body.innerText : '';
    const m = body.match(/(?:隐藏分|评分|Rating|MMR|分数)[^\\d]{0,10}(\\d{3,4})/i);
    if (m) score = m[1] + '分';
  }
  return { score, band, warn, err: isErr ? msgTxt : '', pending: msgTxt.includes('查询中') };
})();
"""


def _local_today_str(today: str | None = None) -> str:
    if today and str(today).strip():
        return str(today).strip()
    return time.strftime("%Y-%m-%d")


def _normalize_excluded_set(riot_ids: Iterable[str] | None) -> frozenset[str]:
    if not riot_ids:
        return frozenset()
    out: set[str] = set()
    for raw in riot_ids:
        cid, gn, tl = normalize_riot_id(raw)
        if gn and tl:
            out.add(cid.casefold())
    return frozenset(out)


def _extract_champ_from_label(label: str, canonical_riot_id: str) -> str:
    raw = str(label or "").strip()
    if "·" not in raw:
        return ""
    left = raw.split("·", 1)[0].strip()
    game_name = canonical_riot_id.split("#", 1)[0].strip() if canonical_riot_id else ""
    if not left or left == game_name:
        return ""
    return left


class RatingHistoryStore:
    """100% local persistent JSON store for same-day external score dedup & player encounter history."""

    CACHE_FILENAME = "rating_score_cache.json"
    SCORE_RETENTION_DAYS = 14
    MAX_ENCOUNTERS = 3000

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {"version": 1, "scores": {}, "encounters": {}}
        self._load()

    def _load(self) -> None:
        with self._lock:
            if not self.path.is_file():
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    scores = raw.get("scores")
                    encounters = raw.get("encounters")
                    self._data = {
                        "version": 1,
                        "scores": scores if isinstance(scores, dict) else {},
                        "encounters": encounters if isinstance(encounters, dict) else {},
                    }
            except Exception as exc:
                logger.debug("Ignoring unreadable rating cache %s: %s", self.path, exc)

    def _prune_locked(self, today_str: str) -> None:
        try:
            ref_day = date.fromisoformat(today_str)
            cutoff = (ref_day - timedelta(days=self.SCORE_RETENTION_DAYS)).isoformat()
        except Exception:
            cutoff = ""

        scores = self._data.get("scores")
        if isinstance(scores, dict) and cutoff:
            for prov, bucket in list(scores.items()):
                if not isinstance(bucket, dict):
                    scores.pop(prov, None)
                    continue
                for cid, entry in list(bucket.items()):
                    if not isinstance(entry, dict) or str(entry.get("date") or "") < cutoff:
                        bucket.pop(cid, None)

        encounters = self._data.get("encounters")
        if isinstance(encounters, dict) and len(encounters) > self.MAX_ENCOUNTERS:
            ordered = sorted(
                encounters.items(),
                key=lambda kv: int(kv[1].get("last_ts", 0)) if isinstance(kv[1], dict) else 0,
                reverse=True,
            )
            self._data["encounters"] = dict(ordered[: self.MAX_ENCOUNTERS])

    def _save_locked(self, today_str: str) -> None:
        self._prune_locked(today_str)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as exc:
            logger.debug("Failed to persist rating cache %s: %s", self.path, exc)

    def get_today_score(
        self,
        provider: str,
        riot_id: str,
        *,
        today: str | None = None,
    ) -> dict[str, Any] | None:
        prov = normalize_provider_key(provider)
        cid, gn, tl = normalize_riot_id(riot_id)
        if not (gn and tl):
            return None
        day = _local_today_str(today)
        with self._lock:
            entry = self._data.get("scores", {}).get(prov, {}).get(cid)
            if not isinstance(entry, dict):
                return None
            if str(entry.get("date") or "") != day:
                return None
            badge = str(entry.get("badge") or "").strip()
            if not badge:
                return None
            return dict(entry)

    def get_today_badge(
        self,
        provider: str,
        riot_id: str,
        *,
        today: str | None = None,
    ) -> str:
        entry = self.get_today_score(provider, riot_id, today=today)
        return str(entry.get("badge") or "") if entry else ""

    def get_last_known_score(self, provider: str, riot_id: str) -> dict[str, Any] | None:
        prov = normalize_provider_key(provider)
        cid, gn, tl = normalize_riot_id(riot_id)
        if not (gn and tl):
            return None
        with self._lock:
            scores = self._data.get("scores", {})
            entry = scores.get(prov, {}).get(cid)
            if isinstance(entry, dict) and str(entry.get("badge") or "").strip():
                return dict(entry)
            best: dict[str, Any] | None = None
            for bucket in scores.values():
                if not isinstance(bucket, dict):
                    continue
                cand = bucket.get(cid)
                if isinstance(cand, dict) and str(cand.get("badge") or "").strip():
                    if best is None or int(cand.get("updated_at", 0)) > int(best.get("updated_at", 0)):
                        best = dict(cand)
            return best

    def set_today_score(
        self,
        provider: str,
        riot_id: str,
        badge: str,
        *,
        band: str = "",
        today: str | None = None,
    ) -> None:
        prov = normalize_provider_key(provider)
        cid, gn, tl = normalize_riot_id(riot_id)
        clean_badge = str(badge or "").strip()
        if not (gn and tl and clean_badge):
            return
        day = _local_today_str(today)
        with self._lock:
            bucket = self._data.setdefault("scores", {}).setdefault(prov, {})
            bucket[cid] = {
                "date": day,
                "badge": clean_badge,
                "band": str(band or "").strip(),
                "updated_at": int(time.time()),
            }
            self._save_locked(day)

    def record_match_encounters(
        self,
        match_key: str,
        allies: list[tuple[str, str]],
        enemies: list[tuple[str, str]],
        *,
        self_riot_id: str = "",
        excluded_riot_ids: Iterable[str] | None = None,
        today: str | None = None,
    ) -> int:
        """Record non-self, non-friend/premade players met in a distinct match (idempotent per match_key)."""
        mk = str(match_key or "").strip()
        if not mk:
            return 0
        self_cid, _, _ = normalize_riot_id(self_riot_id)
        self_cf = self_cid.casefold() if self_cid else ""
        excluded_cf = _normalize_excluded_set(excluded_riot_ids)
        day = _local_today_str(today)
        now_ts = int(time.time())
        recorded = 0
        changed = False
        seen_in_call: set[str] = set()

        with self._lock:
            encounters = self._data.setdefault("encounters", {})
            for side, group in (("ally", allies), ("enemy", enemies)):
                for label, raw_rid in group or ():
                    cid, gn, tl = normalize_riot_id(raw_rid)
                    cid_cf = cid.casefold()
                    if not (gn and tl) or cid_cf == self_cf or cid_cf in excluded_cf or cid in seen_in_call:
                        continue
                    seen_in_call.add(cid)
                    champ = _extract_champ_from_label(label, cid)
                    rec = encounters.get(cid)
                    if isinstance(rec, dict) and str(rec.get("last_match_key") or "") == mk:
                        # Same match synced again (e.g. loading -> live): fill missing champ only, never double-count
                        if champ and not str(rec.get("last_champ") or ""):
                            rec["last_champ"] = champ
                            changed = True
                        continue
                    if isinstance(rec, dict) and int(rec.get("count", 0)) > 0:
                        prev_date = str(rec.get("last_date") or "")
                        prev_champ = str(rec.get("last_champ") or "")
                        prev_side = str(rec.get("last_side") or "")
                        cnt = int(rec.get("count", 0)) + 1
                        ally_cnt = int(rec.get("ally_count", 0)) + (1 if side == "ally" else 0)
                        enemy_cnt = int(rec.get("enemy_count", 0)) + (1 if side == "enemy" else 0)
                    else:
                        prev_date = ""
                        prev_champ = ""
                        prev_side = ""
                        cnt = 1
                        ally_cnt = 1 if side == "ally" else 0
                        enemy_cnt = 1 if side == "enemy" else 0
                    encounters[cid] = {
                        "count": cnt,
                        "ally_count": ally_cnt,
                        "enemy_count": enemy_cnt,
                        "last_match_key": mk,
                        "last_date": day,
                        "last_ts": now_ts,
                        "last_champ": champ,
                        "last_side": side,
                        "prev_date": prev_date,
                        "prev_champ": prev_champ,
                        "prev_side": prev_side,
                    }
                    recorded += 1
                    changed = True
            if changed:
                self._save_locked(day)
        return recorded

    def get_prior_encounter(
        self,
        riot_id: str,
        *,
        current_match_key: str = "",
        self_riot_id: str = "",
        excluded_riot_ids: Iterable[str] | None = None,
    ) -> dict[str, Any] | None:
        """Return prior-match encounter info if this stranger was met before the current match."""
        cid, gn, tl = normalize_riot_id(riot_id)
        if not (gn and tl):
            return None
        cid_cf = cid.casefold()
        self_cid, _, _ = normalize_riot_id(self_riot_id)
        if self_cid and cid_cf == self_cid.casefold():
            return None
        if excluded_riot_ids and cid_cf in _normalize_excluded_set(excluded_riot_ids):
            return None
        mk = str(current_match_key or "").strip()
        with self._lock:
            rec = self._data.get("encounters", {}).get(cid)
            if not isinstance(rec, dict):
                return None
            total = int(rec.get("count", 0))
            if total <= 0:
                return None
            if mk and str(rec.get("last_match_key") or "") == mk:
                prior_count = total - 1
                if prior_count <= 0:
                    return None
                cur_side = str(rec.get("last_side") or "")
                prior_ally = max(0, int(rec.get("ally_count", 0)) - (1 if cur_side == "ally" else 0))
                prior_enemy = max(0, int(rec.get("enemy_count", 0)) - (1 if cur_side == "enemy" else 0))
                return {
                    "prior_count": prior_count,
                    "ally_count": prior_ally,
                    "enemy_count": prior_enemy,
                    "last_date": str(rec.get("prev_date") or ""),
                    "last_champ": str(rec.get("prev_champ") or ""),
                    "last_side": str(rec.get("prev_side") or ""),
                }
            return {
                "prior_count": total,
                "ally_count": max(0, int(rec.get("ally_count", 0))),
                "enemy_count": max(0, int(rec.get("enemy_count", 0))),
                "last_date": str(rec.get("last_date") or ""),
                "last_champ": str(rec.get("last_champ") or ""),
                "last_side": str(rec.get("last_side") or ""),
            }


_SHARED_HISTORY_STORE: RatingHistoryStore | None = None
_SHARED_HISTORY_LOCK = threading.Lock()


def get_rating_history_store() -> RatingHistoryStore:
    """Return process-wide RatingHistoryStore bound to the active get_app_data_dir()."""
    global _SHARED_HISTORY_STORE
    target = get_app_data_dir() / RatingHistoryStore.CACHE_FILENAME
    with _SHARED_HISTORY_LOCK:
        if _SHARED_HISTORY_STORE is None or _SHARED_HISTORY_STORE.path != target:
            _SHARED_HISTORY_STORE = RatingHistoryStore(target)
        return _SHARED_HISTORY_STORE


def reset_rating_history_store_cache() -> None:
    """Drop in-memory store handle (mainly for isolated tests)."""
    global _SHARED_HISTORY_STORE
    with _SHARED_HISTORY_LOCK:
        _SHARED_HISTORY_STORE = None


def _format_encounter_when(date_str: str, today_str: str) -> str:
    ds = str(date_str or "").strip()
    if not ds:
        return ""
    if ds == today_str:
        return "今天"
    if len(ds) >= 10 and ds[4] == "-" and ds[7] == "-":
        return ds[5:10]
    return ds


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
    """Self-contained embedded web rating viewer with gentle 1-by-1 slow-scan and fallback."""

    SLOW_SCAN_INTERVAL_MS = 12_500  # 12.5s/player (< 5/min, safely under AramHex 6/min limit)
    _DOM_POLL_DELAY_MS = 1_600
    _DOM_POLL_MAX_TRIES = 4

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
        self._chip_meta: dict[str, tuple[QPushButton, str, str]] = {}
        self._lobby_order: list[str] = []
        self._current_match_key: str = ""
        self._excluded_encounter_ids: frozenset[str] = frozenset()
        self._slow_scan_active: bool = False
        self._slow_scan_queue: list[str] = []
        self._slow_scan_total: int = 0
        self._slow_scan_done: int = 0
        self._slow_scan_timer = QTimer(self)
        self._slow_scan_timer.setSingleShot(True)
        self._slow_scan_timer.timeout.connect(self._step_slow_scan)
        self._dom_poll_timer = QTimer(self)
        self._dom_poll_timer.setSingleShot(True)
        self._dom_poll_timer.timeout.connect(self._poll_rendered_score)
        self._dom_poll_tries: int = 0
        self._dom_poll_riot_id: str = ""
        self._dom_poll_provider: str = ""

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

        self.slow_scan_btn = QPushButton("慢查全员")
        self.slow_scan_btn.setFixedHeight(btn_h)
        self.slow_scan_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.slow_scan_btn.setStyleSheet(_btn_qss)
        self.slow_scan_btn.setToolTip("每 12.5 秒温和查 1 位本局玩家并把分数标到名片上（当日内本地持久缓存不重查，遇限流自动停止）")
        self.slow_scan_btn.clicked.connect(self.toggle_slow_scan)
        self.slow_scan_btn.hide()
        row2.addWidget(self.slow_scan_btn)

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

        # Familiar-player ("遇到过") banner shown whenever >=1 player in current lobby was met in a prior match
        self.encounter_banner_lbl = QLabel("")
        self.encounter_banner_lbl.setWordWrap(True)
        self.encounter_banner_lbl.setStyleSheet(
            "QLabel { background-color: rgba(124, 58, 237, 42); "
            "border: 1px solid rgba(167, 139, 250, 125); border-radius: 6px; "
            "padding: 3px 8px; color: #EDE9FE; font-size: 10px; }"
        )
        self.encounter_banner_lbl.hide()
        bl.addWidget(self.encounter_banner_lbl)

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
            if not self._slow_scan_active:
                self.status_lbl.setText(f"已加载 · {spec.short_label}{id_note}")
                self.status_lbl.setStyleSheet("border: none; background: transparent; color: #5EEAD4; font-size: 11px;")
            if self._active_riot_id and spec.supports_direct_id and self._web_view is not None:
                self._dom_poll_tries = 0
                self._dom_poll_riot_id = self._active_riot_id
                self._dom_poll_provider = self._provider
                self._dom_poll_timer.start(self._DOM_POLL_DELAY_MS)
        else:
            self.status_lbl.setText("加载失败，可点「刷新」或切换查分源")
            self.status_lbl.setStyleSheet("border: none; background: transparent; color: #FDA4AF; font-size: 11px;")

    @staticmethod
    def _history_store() -> RatingHistoryStore:
        return get_rating_history_store()

    @classmethod
    def _get_cached_badge(cls, provider: str, riot_id: str) -> str:
        return cls._history_store().get_today_badge(provider, riot_id)

    @classmethod
    def _set_cached_badge(cls, provider: str, riot_id: str, badge_text: str, *, band: str = "") -> None:
        cls._history_store().set_today_score(provider, riot_id, badge_text, band=band)

    def _chip_style_for(self, accent_border: str, *, encountered: bool) -> str:
        if encountered:
            return (
                "QPushButton { background-color: rgba(88, 28, 135, 118); "
                "border: 1px solid rgba(196, 181, 253, 195); border-radius: 5px; "
                "padding: 1px 6px; color: #F5F3FF; font-size: 10px; font-weight: bold; }"
                "QPushButton:hover { background-color: rgba(124, 58, 237, 155); border-color: #DDD6FE; color: #FFFFFF; }"
            )
        return (
            f"QPushButton {{ background-color: rgba(30, 41, 59, 205); "
            f"border: 1px solid {accent_border}; border-radius: 5px; "
            f"padding: 1px 6px; color: #E2E8F0; font-size: 10px; }}"
            f"QPushButton:hover {{ background-color: rgba(13, 148, 136, 85); border-color: #2DD4BF; color: #FFFFFF; }}"
        )

    def _apply_chip_badge(self, riot_id: str, badge_text: str) -> None:
        meta = self._chip_meta.get(riot_id)
        if meta is None:
            return
        btn, base_short, accent_border = meta
        store = self._history_store()
        prior = store.get_prior_encounter(
            riot_id,
            current_match_key=self._current_match_key,
            self_riot_id=self._current_self_riot_id,
            excluded_riot_ids=self._excluded_encounter_ids,
        )
        parts = [base_short]
        if badge_text:
            parts.append(badge_text)
        if prior is not None:
            parts.append(f"遇{prior['prior_count']}")
        btn.setText("·".join(parts))
        btn.setStyleSheet(self._chip_style_for(accent_border, encountered=(prior is not None)))

        today_s = _local_today_str()
        tip_parts = [riot_id]
        if badge_text:
            today_entry = store.get_today_score(self._provider, riot_id, today=today_s)
            band_note = f"({today_entry['band']})" if (today_entry and today_entry.get("band")) else ""
            tip_parts.append(f"今日分 {badge_text}{band_note}")
        else:
            last_known = store.get_last_known_score(self._provider, riot_id)
            if last_known and last_known.get("badge"):
                when_s = _format_encounter_when(str(last_known.get("date") or ""), today_s)
                tip_parts.append(f"上次分 {last_known['badge']}" + (f"({when_s})" if when_s else ""))
        if prior is not None:
            split_bits: list[str] = []
            if prior["ally_count"] > 0:
                split_bits.append(f"队友{prior['ally_count']}")
            if prior["enemy_count"] > 0:
                split_bits.append(f"对手{prior['enemy_count']}")
            split_str = f"（{'/'.join(split_bits)}）" if split_bits else ""
            side_cn = "队友" if prior["last_side"] == "ally" else ("对手" if prior["last_side"] == "enemy" else "")
            when_cn = _format_encounter_when(prior["last_date"], today_s)
            champ_cn = prior["last_champ"]
            last_detail = "".join(x for x in (when_cn, side_cn, champ_cn) if x)
            enc_desc = f"之前遇过 {prior['prior_count']} 次{split_str}"
            if last_detail:
                enc_desc += f" · 上次{last_detail}"
            tip_parts.append(enc_desc)
        btn.setToolTip(" · ".join(tip_parts) + "（点击查看完整详情）")

    def _refresh_encounter_banner(self) -> None:
        store = self._history_store()
        today_s = _local_today_str()
        items: list[str] = []
        for rid in self._lobby_order:
            prior = store.get_prior_encounter(
                rid,
                current_match_key=self._current_match_key,
                self_riot_id=self._current_self_riot_id,
                excluded_riot_ids=self._excluded_encounter_ids,
            )
            if prior is None:
                continue
            short_name = rid.split("#", 1)[0]
            side_cn = "队友" if prior["last_side"] == "ally" else ("对手" if prior["last_side"] == "enemy" else "")
            when_cn = _format_encounter_when(prior["last_date"], today_s)
            champ_cn = prior["last_champ"]
            detail_bits = [f"遇过{prior['prior_count']}次"]
            last_desc = "".join(x for x in (when_cn, side_cn, champ_cn) if x)
            if last_desc:
                detail_bits.append(f"上次{last_desc}")
            score_entry = store.get_today_score(self._provider, rid, today=today_s) or store.get_last_known_score(
                self._provider, rid
            )
            if score_entry and score_entry.get("badge"):
                b = str(score_entry["badge"])
                detail_bits.append(f"{b}分" if b.isdigit() else b)
            items.append(f"{short_name}({'·'.join(detail_bits)})")
        if items:
            self.encounter_banner_lbl.setText(f"⚡ 本局遇到熟人（{len(items)}人）：" + " ｜ ".join(items[:4]) + (" …" if len(items) > 4 else ""))
            self.encounter_banner_lbl.show()
        else:
            self.encounter_banner_lbl.setText("")
            self.encounter_banner_lbl.hide()

    def first_uncached_lobby_player(self) -> str:
        """Return the first lobby player without today's cached score (prioritizing self)."""
        ordered = list(self._lobby_order)
        if self._current_self_riot_id and self._current_self_riot_id in ordered:
            ordered.remove(self._current_self_riot_id)
            ordered.insert(0, self._current_self_riot_id)
        for rid in ordered:
            if not self._get_cached_badge(self._provider, rid):
                return rid
        return ""

    def _poll_rendered_score(self) -> None:
        if self._cleaned_up or self._web_view is None:
            return
        if self._dom_poll_riot_id != self._active_riot_id or self._dom_poll_provider != self._provider:
            return
        page = self._web_view.page()
        if page is None:
            return
        rid = self._dom_poll_riot_id
        prov = self._dom_poll_provider
        try:
            page.runJavaScript(
                _EXTRACT_SCORE_JS,
                lambda res, r=rid, p=prov: self._on_dom_score_extracted(r, p, res),
            )
        except Exception:
            pass

    def _on_dom_score_extracted(self, riot_id: str, provider: str, result: Any) -> None:
        if self._cleaned_up or riot_id != self._active_riot_id or provider != self._provider:
            return
        data = result if isinstance(result, dict) else {}
        err_txt = str(data.get("err") or "").strip()
        score_txt = str(data.get("score") or "").strip()
        band_txt = str(data.get("band") or "").strip()
        warn_txt = str(data.get("warn") or "").strip()
        pending = bool(data.get("pending"))

        if err_txt:
            if any(k in err_txt for k in _RATE_LIMIT_KEYWORDS):
                self.stop_slow_scan(
                    reason=f"{_PROVIDER_BY_KEY[provider].short_label} 触发限流/上限，已暂停 · 点顶部可切其他查分源"
                )
            return

        if score_txt:
            badge = score_txt.replace("分", "")
            self._set_cached_badge(provider, riot_id, badge, band=band_txt)
            self._apply_chip_badge(riot_id, badge)
            self._refresh_encounter_banner()
            return

        if warn_txt:
            self._set_cached_badge(provider, riot_id, "少局")
            self._apply_chip_badge(riot_id, "少局")
            self._refresh_encounter_banner()
            return

        self._dom_poll_tries += 1
        if (pending or self._dom_poll_tries < self._DOM_POLL_MAX_TRIES) and self._dom_poll_tries <= self._DOM_POLL_MAX_TRIES:
            self._dom_poll_timer.start(self._DOM_POLL_DELAY_MS)

    def _sync_slow_scan_button(self) -> None:
        spec = _PROVIDER_BY_KEY[self._provider]
        can_scan = bool(spec.supports_direct_id and len(self._lobby_order) > 1)
        self.slow_scan_btn.setVisible(can_scan)
        if not can_scan:
            return
        if self._slow_scan_active:
            self.slow_scan_btn.setText("暂停慢查")
            self.slow_scan_btn.setStyleSheet(
                "QPushButton { background-color: rgba(217, 119, 6, 65); "
                "border: 1px solid #F59E0B; border-radius: 6px; "
                "padding: 2px 8px; color: #FEF3C7; font-size: 11px; font-weight: bold; }"
                "QPushButton:hover { background-color: rgba(217, 119, 6, 110); color: #FFFFFF; }"
            )
        else:
            self.slow_scan_btn.setText("慢查全员")
            self.slow_scan_btn.setStyleSheet(
                "QPushButton { background-color: rgba(13, 148, 136, 52); "
                "border: 1px solid rgba(45, 212, 191, 140); border-radius: 6px; "
                "padding: 2px 8px; color: #CCFBF1; font-size: 11px; font-weight: bold; }"
                "QPushButton:hover { background-color: rgba(20, 184, 166, 98); color: #FFFFFF; }"
            )

    @property
    def is_slow_scan_active(self) -> bool:
        return self._slow_scan_active

    def start_slow_scan(self, *, auto: bool = False) -> bool:
        """Gently step through uncached lobby players one by one (12.5s interval, zero burst)."""
        spec = _PROVIDER_BY_KEY[self._provider]
        if not spec.supports_direct_id or not self._lobby_order:
            return False
        queue: list[str] = []
        cached_count = 0
        # Prioritize current user first, then remaining lobby players in order
        ordered = list(self._lobby_order)
        if self._current_self_riot_id and self._current_self_riot_id in ordered:
            ordered.remove(self._current_self_riot_id)
            ordered.insert(0, self._current_self_riot_id)
        for rid in ordered:
            cached = self._get_cached_badge(self._provider, rid)
            if cached:
                self._apply_chip_badge(rid, cached)
                cached_count += 1
            else:
                queue.append(rid)

        self._slow_scan_total = len(ordered)
        self._slow_scan_done = cached_count
        self._slow_scan_queue = queue
        if not queue:
            self._slow_scan_active = False
            self._slow_scan_timer.stop()
            self._sync_slow_scan_button()
            self.status_lbl.setText(f"本局 {self._slow_scan_total}/{self._slow_scan_total} 今日已缓存（免重查）")
            self.status_lbl.setStyleSheet("border: none; background: transparent; color: #5EEAD4; font-size: 11px;")
            return False

        self._slow_scan_active = True
        self._sync_slow_scan_button()
        # If the first queued player is ALREADY loaded right now, wait 12.5s before moving to the next one
        if self._loaded_once and queue[0] == self._active_riot_id:
            self._slow_scan_queue.pop(0)
            self._slow_scan_done += 1
            if not self._slow_scan_queue:
                self.stop_slow_scan(reason=f"已完成本局慢查 ({self._slow_scan_done}/{self._slow_scan_total})")
                return True
            self.status_lbl.setText(
                f"慢查 {self._slow_scan_done}/{self._slow_scan_total} · {self.SLOW_SCAN_INTERVAL_MS // 1000}秒后查下一位"
            )
            self.status_lbl.setStyleSheet("border: none; background: transparent; color: #7DD3FC; font-size: 11px;")
            self._slow_scan_timer.start(self.SLOW_SCAN_INTERVAL_MS)
        else:
            if auto:
                # Delay slightly on auto-start so initial render finishes calmly
                self._slow_scan_timer.start(1500)
            else:
                self._step_slow_scan()
        return True

    def stop_slow_scan(self, *, reason: str = "") -> None:
        self._slow_scan_active = False
        self._slow_scan_timer.stop()
        self._slow_scan_queue.clear()
        self._sync_slow_scan_button()
        if reason:
            self.status_lbl.setText(reason)
            self.status_lbl.setStyleSheet(
                "border: none; background: transparent; color: #FDE68A; font-size: 11px;"
                if ("限流" in reason or "上限" in reason)
                else "border: none; background: transparent; color: #5EEAD4; font-size: 11px;"
            )

    def toggle_slow_scan(self) -> None:
        self._notify_user_interacted()
        if self._slow_scan_active:
            self.stop_slow_scan(reason=f"已暂停慢查 ({self._slow_scan_done}/{self._slow_scan_total})")
        else:
            self.start_slow_scan(auto=False)

    def _step_slow_scan(self) -> None:
        if self._cleaned_up or not self._slow_scan_active:
            return
        while self._slow_scan_queue:
            nxt = self._slow_scan_queue.pop(0)
            cached = self._get_cached_badge(self._provider, nxt)
            if cached:
                self._apply_chip_badge(nxt, cached)
                self._slow_scan_done += 1
                continue
            self._slow_scan_done += 1
            self._active_riot_id = nxt
            self.id_edit.setText(nxt)
            self.load_current(force=True)
            if self._slow_scan_queue:
                self.status_lbl.setText(
                    f"慢查 {self._slow_scan_done}/{self._slow_scan_total} · {nxt.split('#', 1)[0]}（{self.SLOW_SCAN_INTERVAL_MS // 1000}秒后下一位）"
                )
                self.status_lbl.setStyleSheet("border: none; background: transparent; color: #7DD3FC; font-size: 11px;")
                self._slow_scan_timer.start(self.SLOW_SCAN_INTERVAL_MS)
            else:
                self._slow_scan_active = False
                self._sync_slow_scan_button()
                self.status_lbl.setText(f"本局慢查完成 ({self._slow_scan_done}/{self._slow_scan_total})")
                self.status_lbl.setStyleSheet("border: none; background: transparent; color: #5EEAD4; font-size: 11px;")
            return
        self.stop_slow_scan(reason=f"本局慢查完成 ({self._slow_scan_done}/{self._slow_scan_total})")

    def set_excluded_encounter_ids(self, riot_ids: Iterable[str]) -> None:
        """Exclude local LCU friends & premade lobby members from '遇到过' badges (score lookup stays unaffected)."""
        normalized: set[str] = set()
        for raw in riot_ids or ():
            cid, gn, tl = normalize_riot_id(raw)
            if gn and tl:
                normalized.add(cid)
        new_set = frozenset(normalized)
        if new_set == self._excluded_encounter_ids:
            return
        self._excluded_encounter_ids = new_set
        if self._chip_meta:
            for rid in list(self._chip_meta.keys()):
                self._apply_chip_badge(rid, self._get_cached_badge(self._provider, rid))
            self._refresh_encounter_banner()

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
        if self._chip_meta:
            for rid in list(self._chip_meta.keys()):
                self._apply_chip_badge(rid, self._get_cached_badge(self._provider, rid))
            self._refresh_encounter_banner()

    def _clear_quick_players(self) -> None:
        while self._quick_players_lay.count():
            item = self._quick_players_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._quick_player_buttons.clear()
        self._chip_meta.clear()
        self._lobby_order.clear()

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

        max_len = 9 if self._compact else 12
        for label, canonical in valid[:limit]:
            short = (label[: max_len - 1] + "…") if len(label) > max_len else label
            btn = QPushButton(short)
            btn.setFixedHeight(21)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, r=canonical: self._on_quick_chip_clicked(r))
            rl.addWidget(btn)
            self._quick_player_buttons.append(btn)
            self._chip_meta[canonical] = (btn, short, accent_border)
            if canonical not in self._lobby_order:
                self._lobby_order.append(canonical)
            self._apply_chip_badge(canonical, self._get_cached_badge(self._provider, canonical))

        rl.addStretch(1)
        self._quick_players_lay.addWidget(row_w)
        return len(valid[:limit])

    def _on_quick_chip_clicked(self, riot_id: str) -> None:
        self._notify_user_interacted()
        if self._slow_scan_active:
            self.stop_slow_scan()
        self.lookup_riot_id(riot_id, user_initiated=True)

    def set_lobby_players(self, players: list[tuple[str, str]], *, match_key: str = "") -> None:
        """Populate a single flat row of clickable lobby chips: list of (display_label, riot_id)."""
        self._current_match_key = str(match_key or "").strip()
        if self._current_match_key:
            self._history_store().record_match_encounters(
                self._current_match_key,
                players,
                [],
                self_riot_id=self._current_self_riot_id,
                excluded_riot_ids=self._excluded_encounter_ids,
            )
        self._clear_quick_players()
        added = self._add_player_chip_row(
            "本局快查:",
            players,
            accent_border="rgba(148, 163, 184, 62)",
            accent_text="#94A3B8",
            limit=8,
        )
        self.quick_players_bar.setVisible(added > 0)
        self._refresh_encounter_banner()
        self._sync_slow_scan_button()

    def set_lobby_teams(
        self,
        allies: list[tuple[str, str]],
        enemies: list[tuple[str, str]],
        *,
        match_key: str = "",
    ) -> None:
        """Populate two team-colored rows (我方 cyan / 敌方 rose) of clickable 10-player lookup chips."""
        self._current_match_key = str(match_key or "").strip()
        if self._current_match_key:
            self._history_store().record_match_encounters(
                self._current_match_key,
                allies,
                enemies,
                self_riot_id=self._current_self_riot_id,
                excluded_riot_ids=self._excluded_encounter_ids,
            )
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
        self._refresh_encounter_banner()
        self._sync_slow_scan_button()

    def set_provider(self, provider_key: str, *, load_now: bool = True, emit_prefs: bool = True) -> None:
        norm = normalize_provider_key(provider_key)
        changed = norm != self._provider
        if changed and self._slow_scan_active:
            self.stop_slow_scan()
        self._provider = norm
        self._refresh_provider_styles()
        for rid in list(self._chip_meta.keys()):
            self._apply_chip_badge(rid, self._get_cached_badge(self._provider, rid))
        self._refresh_encounter_banner()
        self._sync_slow_scan_button()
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
        self._slow_scan_active = False
        self._slow_scan_timer.stop()
        self._dom_poll_timer.stop()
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
        self._slow_scan_started_for_match: bool = False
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

        self.phase_hint_lbl = QLabel("读条/开局自动加载 · 当日同人不重查 · 遇过熟人自动标出")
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
        self._slow_scan_started_for_match = False
        self._last_interaction_mono = 0.0
        self.panel.stop_slow_scan()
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
        *,
        match_key: str = "",
    ) -> None:
        self.panel.set_lobby_teams(allies, enemies, match_key=match_key)
        if (
            self.isVisible()
            and self._auto_opened
            and not self._slow_scan_started_for_match
            and self.panel.has_live_webengine
            and len(self.panel._lobby_order) > 1
        ):
            self._slow_scan_started_for_match = True
            self.panel.start_slow_scan(auto=True)

    def set_current_riot_id(self, riot_id: str) -> None:
        self.panel.set_current_riot_id(riot_id, auto_load_if_visible=self.isVisible())

    def set_excluded_encounter_ids(self, riot_ids: Iterable[str]) -> None:
        self.panel.set_excluded_encounter_ids(riot_ids)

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
            self.phase_hint_lbl.setText("读条/开局自动加载 · 当日同人不重查 · 遇过熟人自动标出")
        else:
            self.phase_hint_lbl.setText("点上方我方/敌方名片可切换查分 · 紫色名片为之前遇到过的熟人")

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
            # Avoid burning a same-day duplicate request on an already-cached player during auto-popup
            if auto_popup and self.panel.active_riot_id and self.panel._get_cached_badge(
                self.panel.active_provider, self.panel.active_riot_id
            ):
                next_uncached = self.panel.first_uncached_lobby_player()
                if next_uncached:
                    self.panel._active_riot_id = next_uncached
                    self.panel.id_edit.setText(next_uncached)
            self.panel.ensure_loaded()
            if (
                auto_popup
                and not self._slow_scan_started_for_match
                and self.panel.has_live_webengine
                and len(self.panel._lobby_order) > 1
            ):
                self._slow_scan_started_for_match = True
                self.panel.start_slow_scan(auto=True)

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
        self.panel.stop_slow_scan()
        self.hide()
        self._auto_opened = False
        return True

    def _handle_close_clicked(self) -> None:
        self._dismissed_for_match = True
        self._auto_opened = False
        self._hidden_by_game_unfocus = False
        self.panel.stop_slow_scan()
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
