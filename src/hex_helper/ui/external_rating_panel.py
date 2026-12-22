"""10-player external hidden MMR board + on-demand embedded web viewer (AramHex / ARAMKit / Hexdata).

Design:
- Default view is a native 10-player scoreboard (我方 5 人 vs 敌方 5 人) powered by a shared,
  respectful background queue (`AramHexBatchFetcher`) that queries ONLY uncached lobby players
  one-by-one via AramHex's official public `/api/rank` endpoint at >=11.5s spacing (< 6/min limit),
  respects `/config.json` `rank.enabled` kill-switch and HTTP 429 rate limits (halts immediately,
  never bypasses CAPTCHA/Turnstile/login/limits), and keeps running cleanly even after the in-game
  overlay auto-hides so all 10 players finish populating.
- Same-day persistent local cache (`%LOCALAPPDATA%\\HexHelper\\rating_score_cache.json`) guarantees
  the same player is never re-queried on the same local calendar day (even across restarts).
- Familiar-stranger ("遇到过 / 老熟人") tracking records non-self, non-friend, non-premade players
  once per distinct match and highlights them on both the 10-player board and detail chips.
- Clicking any player's "网页" button or toggling "单人网页" opens the optional lazy QWebEngineView
  pointing to official public pages (AramHex / ARAMKit / Hexdata).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import quote

from PySide6.QtCore import QObject, QPoint, QRect, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QGuiApplication, QMouseEvent, QScreen
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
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
        label="ARAMKit（免登录）",
        short_label="ARAMKit",
        base_url="https://aramkit.cn/zh-CN/rating",
        hint="免登录 · 点单人即在可见网页加载隐藏分与近期战绩（若触发验证请手动完成）",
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

ARAMHEX_CONFIG_URL = "https://aramhex.com/config.json"
ARAMHEX_RANK_API_URL = "https://aramhex.com/api/rank"

# Shared persistent QWebEngineProfile prevents Chromium SQLite storage lock conflicts across panels
_SHARED_RATING_PROFILE: Any = None
_RATE_LIMIT_KEYWORDS: tuple[str, ...] = ("上限", "限流", "频繁", "429", "次数", "明日", "稍后再试", "关闭")

_BAND_COLORS: dict[str, tuple[str, str, str]] = {
    "top": ("#FBBF24", "rgba(245, 158, 11, 46)", "rgba(251, 191, 36, 150)"),      # 顶尖 gold
    "high": ("#38BDF8", "rgba(14, 165, 233, 42)", "rgba(56, 189, 248, 145)"),     # 高分 cyan
    "mid": ("#34D399", "rgba(16, 185, 129, 38)", "rgba(52, 211, 153, 130)"),      # 中分 emerald
    "casual": ("#94A3B8", "rgba(100, 116, 139, 36)", "rgba(148, 163, 184, 100)"), # 娱乐 slate
}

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
    // ARAMKit visible overview tile (read strictly from user-opened visible page)
    const tiles = document.querySelectorAll('.rating-overview-tile');
    for (const tile of tiles) {
      const lbl = ((tile.querySelector('.rating-overview-label') || {}).innerText || '').trim();
      const val = ((tile.querySelector('.rating-stat-value') || {}).innerText || '').trim();
      if (/(?:隐藏分|推算|Rating|MMR)/i.test(lbl)) {
        const nm = val.match(/\\d{3,4}/);
        if (nm) {
          score = nm[0] + '分';
          if (/推算/.test(lbl)) band = '推算';
          break;
        }
      }
    }
  }
  if (!score && !warn && !isErr) {
    const body = (document.body && document.body.innerText) ? document.body.innerText : '';
    const m = body.match(/(?:当前隐藏分|推算隐藏分|隐藏分|评分|Rating|MMR|分数)[^\\d]{0,12}(\\d{3,4})/i);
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


def _format_top_pct(top_pct: float | None) -> str:
    if top_pct is None:
        return ""
    v = float(top_pct)
    if v < 1.0:
        return f"前{v:.2f}%"
    if v < 10.0:
        return f"前{v:.1f}%"
    return f"前{v:.0f}%"


def _format_encounter_when(date_str: str, today_str: str) -> str:
    ds = str(date_str or "").strip()
    if not ds:
        return ""
    if ds == today_str:
        return "今天"
    if len(ds) >= 10 and ds[4] == "-" and ds[7] == "-":
        return ds[5:10]
    return ds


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


def is_auto_batch_fetch_allowed() -> bool:
    """Disable real internet auto-fetching under headless/offscreen test environments."""
    qpa = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()
    if qpa in ("offscreen", "minimal", "minimalegl"):
        return False
    if os.environ.get("HEX_DISABLE_AUTO_RATING_FETCH", "").strip().lower() in ("1", "true", "yes"):
        return False
    return True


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
            status = str(entry.get("status") or "").strip()
            if not badge and status not in ("low_sample", "no_data"):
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
                if str(entry.get("status") or "ok") != "no_data":
                    return dict(entry)
            best: dict[str, Any] | None = None
            for bucket in scores.values():
                if not isinstance(bucket, dict):
                    continue
                cand = bucket.get(cid)
                if isinstance(cand, dict) and str(cand.get("badge") or "").strip():
                    if str(cand.get("status") or "ok") == "no_data":
                        continue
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
        score: int | None = None,
        band_name: str = "",
        top_pct: float | None = None,
        games: int | None = None,
        region_name: str = "",
        solo_top_pct: float | None = None,
        status: str = "ok",
        today: str | None = None,
    ) -> None:
        prov = normalize_provider_key(provider)
        cid, gn, tl = normalize_riot_id(riot_id)
        clean_badge = str(badge or "").strip()
        clean_status = str(status or "ok").strip()
        if not (gn and tl) or (not clean_badge and clean_status not in ("low_sample", "no_data")):
            return
        if score is None and clean_badge.isdigit():
            score = int(clean_badge)
        day = _local_today_str(today)
        with self._lock:
            bucket = self._data.setdefault("scores", {}).setdefault(prov, {})
            bucket[cid] = {
                "date": day,
                "badge": clean_badge,
                "score": score,
                "band": str(band or "").strip(),
                "band_name": str(band_name or band or "").strip(),
                "top_pct": top_pct,
                "games": games,
                "region_name": str(region_name or "").strip(),
                "solo_top_pct": solo_top_pct,
                "status": clean_status,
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


def _http_get_json_direct_first(url: str, headers: dict[str, str], timeout_s: float = 12.0) -> tuple[int, dict[str, Any]]:
    """Perform read-only GET preferring direct connection (no stale local proxy), falling back to system proxy."""
    req = urllib.request.Request(url, headers=headers)
    openers = [
        urllib.request.build_opener(urllib.request.ProxyHandler({})),
        urllib.request.build_opener(),
    ]
    last_exc: Exception | None = None
    for idx, opener in enumerate(openers):
        try:
            with opener.open(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8", "replace")
                data = json.loads(raw) if raw.strip() else {}
                return int(getattr(resp, "status", 200)), (data if isinstance(data, dict) else {})
        except urllib.error.HTTPError as http_err:
            raw = ""
            try:
                raw = http_err.read().decode("utf-8", "replace")
            except Exception:
                pass
            try:
                data = json.loads(raw) if raw.strip() else {}
            except Exception:
                data = {"error": raw.strip()} if raw.strip() else {}
            return int(http_err.code), (data if isinstance(data, dict) else {})
        except Exception as exc:
            last_exc = exc
            if idx == 0:
                continue
    raise last_exc or RuntimeError("HTTP GET failed")


def fetch_aramhex_rank_config(timeout_s: float = 8.0) -> tuple[bool, str, str]:
    """Read AramHex public /config.json kill-switch -> (enabled, message, api_url)."""
    try:
        code, body = _http_get_json_direct_first(
            ARAMHEX_CONFIG_URL,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36"},
            timeout_s=timeout_s,
        )
        if code == 200 and isinstance(body, dict):
            rank_cfg = body.get("rank")
            if isinstance(rank_cfg, dict):
                enabled = rank_cfg.get("enabled", True) is not False
                msg = str(rank_cfg.get("message") or "").strip()
                api_url = str(rank_cfg.get("api") or ARAMHEX_RANK_API_URL).strip() or ARAMHEX_RANK_API_URL
                return enabled, msg, api_url
    except Exception:
        pass
    return True, "", ARAMHEX_RANK_API_URL


def fetch_aramhex_player_rank(riot_id: str, *, api_url: str = ARAMHEX_RANK_API_URL, timeout_s: float = 12.0) -> dict[str, Any]:
    """Fetch one player's public AramHex rank JSON and normalize into a clean result dict."""
    cid, gn, tl = normalize_riot_id(riot_id)
    if not (gn and tl):
        return {"outcome": "invalid", "error": "invalid riot id"}
    url = f"{api_url.rstrip('?')}?id={quote(cid, safe='')}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Referer": "https://aramhex.com/rank/",
        "X-AramHex": "web",
        "X-AramHex-Score-Policy": "v2",
    }
    try:
        code, body = _http_get_json_direct_first(url, headers=headers, timeout_s=timeout_s)
    except Exception as exc:
        return {"outcome": "error", "error": f"网络异常: {type(exc).__name__}"}

    err_msg = str(body.get("error") or body.get("message") or "").strip()
    if code == 429 or (err_msg and any(k in err_msg for k in _RATE_LIMIT_KEYWORDS)):
        return {"outcome": "rate_limited", "error": err_msg or "今日查询额度已达上限"}

    if code == 200:
        results = body.get("results")
        if isinstance(results, list) and results:
            r = results[0] if isinstance(results[0], dict) else {}
            games = int(r.get("games") or 0)
            region_name = str(r.get("region_name") or "").strip()
            band = str(r.get("band") or "").strip()
            band_name = str(r.get("band_name") or "").strip()
            eligible = r.get("score_eligible") is not False and r.get("top") is not None
            if eligible:
                raw_score = r.get("score")
                score_val = int(round(float(raw_score))) if raw_score is not None else None
                top_pct = round(float(r["top"]) * 100.0, 2)
                solo_top_pct = (
                    round(float(r["solo_top"]) * 100.0, 2)
                    if r.get("solo_top") is not None
                    else None
                )
                badge = str(score_val) if score_val is not None else _format_top_pct(top_pct)
                return {
                    "outcome": "ok",
                    "badge": badge,
                    "score": score_val,
                    "band": band,
                    "band_name": band_name,
                    "top_pct": top_pct,
                    "games": games,
                    "region_name": region_name,
                    "solo_top_pct": solo_top_pct,
                    "status": "ok",
                }
            return {
                "outcome": "low_sample",
                "badge": "少局",
                "score": None,
                "band": "",
                "band_name": "样本较少",
                "top_pct": None,
                "games": games,
                "region_name": region_name,
                "solo_top_pct": None,
                "status": "low_sample",
            }
        return {"outcome": "no_data", "badge": "无数据", "status": "no_data"}

    if code == 404 or any(w in err_msg for w in ("未找到", "没有", "暂无", "不存在", "无记录")):
        return {"outcome": "no_data", "badge": "无数据", "status": "no_data"}

    return {"outcome": "error", "error": err_msg or f"查询失败 ({code})"}


class AramHexBatchFetcher:
    """Shared gentle 1-by-1 background fetcher for all 10 lobby players (respects 6/min & 429 limits)."""

    DEFAULT_PACE_S = 11.5  # <= 5.2 req/min, strictly below AramHex 6 req/min limit

    def __init__(
        self,
        *,
        pace_s: float = DEFAULT_PACE_S,
        fetch_fn: Callable[[str], dict[str, Any]] | None = None,
        config_fn: Callable[[], tuple[bool, str, str]] | None = None,
        store_getter: Callable[[], RatingHistoryStore] = get_rating_history_store,
    ) -> None:
        self._pace_s = max(0.0, float(pace_s))
        self._custom_fetch_fn = fetch_fn
        self._custom_config_fn = config_fn
        self._store_getter = store_getter

        self._cond = threading.Condition()
        self._listeners: list[Callable[[], None]] = []
        self._match_key: str = ""
        self._all_targets: list[str] = []
        self._queue: list[str] = []
        self._current_riot_id: str = ""
        self._active: bool = False
        self._paused: bool = False
        self._shutdown: bool = False
        self._rate_limited: bool = False
        self._rate_limit_msg: str = ""
        self._transient_errors: dict[str, str] = {}
        self._last_net_mono: float = -9999.0
        self._last_config_check_mono: float = -9999.0
        self._api_url: str = ARAMHEX_RANK_API_URL
        self._worker: threading.Thread | None = None

    def add_listener(self, callback: Callable[[], None]) -> None:
        with self._cond:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[], None]) -> None:
        with self._cond:
            self._listeners = [cb for cb in self._listeners if cb is not callback]

    def _notify(self) -> None:
        with self._cond:
            cbs = list(self._listeners)
        for cb in cbs:
            try:
                cb()
            except Exception:
                pass

    def _ensure_worker_locked(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(
            target=self._run_loop,
            name="HexAramHex10Batch",
            daemon=True,
        )
        self._worker.start()

    def set_targets(
        self,
        riot_ids: Iterable[str],
        *,
        match_key: str = "",
        self_riot_id: str = "",
        auto_start: bool = True,
    ) -> int:
        """Register lobby Riot IDs for gentle 1-by-1 background lookup; skips anyone cached today."""
        ordered: list[str] = []
        seen: set[str] = set()
        for raw in riot_ids or ():
            cid, gn, tl = normalize_riot_id(raw)
            if gn and tl and cid not in seen:
                seen.add(cid)
                ordered.append(cid)
        self_cid, s_gn, s_tl = normalize_riot_id(self_riot_id)
        if s_gn and s_tl and self_cid in ordered:
            ordered.remove(self_cid)
            ordered.insert(0, self_cid)

        store = self._store_getter()
        uncached: list[str] = [rid for rid in ordered if store.get_today_score("aramhex", rid) is None]
        mk = str(match_key or "").strip()

        with self._cond:
            same_match = bool(mk and mk == self._match_key)
            if not same_match and mk:
                self._match_key = mk
                self._transient_errors.clear()
                self._all_targets = list(ordered)
                self._queue = [rid for rid in uncached if rid != self._current_riot_id]
            else:
                if mk:
                    self._match_key = mk
                self._all_targets = list(ordered)
                # Append any newly discovered uncached targets (e.g. champ select -> loading 10 players)
                existing = set(self._queue)
                if self._current_riot_id:
                    existing.add(self._current_riot_id)
                # Prune targets no longer in lobby
                target_set = set(ordered)
                self._queue = [rid for rid in self._queue if rid in target_set and store.get_today_score("aramhex", rid) is None]
                for rid in uncached:
                    if rid not in existing:
                        self._queue.append(rid)

            can_run = self._custom_fetch_fn is not None or is_auto_batch_fetch_allowed()
            if auto_start and can_run and not self._rate_limited and not self._paused and self._queue:
                self._active = True
                self._ensure_worker_locked()
                self._cond.notify_all()
            elif not self._queue and not self._current_riot_id:
                self._active = False
            pending_count = len(self._queue)

        self._notify()
        return pending_count

    def start(self, *, reset_rate_limit: bool = False) -> bool:
        store = self._store_getter()
        with self._cond:
            if reset_rate_limit:
                self._rate_limited = False
                self._rate_limit_msg = ""
            if self._rate_limited:
                return False
            self._paused = False
            self._transient_errors.clear()
            self._queue = [
                rid
                for rid in self._all_targets
                if rid != self._current_riot_id and store.get_today_score("aramhex", rid) is None
            ]
            if not self._queue and not self._current_riot_id:
                self._active = False
                self._notify()
                return False
            can_run = self._custom_fetch_fn is not None or is_auto_batch_fetch_allowed()
            if not can_run:
                return False
            self._active = True
            self._ensure_worker_locked()
            self._cond.notify_all()
        self._notify()
        return True

    def pause(self) -> None:
        with self._cond:
            self._paused = True
            self._active = False
            self._cond.notify_all()
        self._notify()

    def clear_for_new_match(self) -> None:
        with self._cond:
            self._match_key = ""
            self._all_targets.clear()
            self._queue.clear()
            self._transient_errors.clear()
            self._active = False
            self._cond.notify_all()
        self._notify()

    def shutdown(self) -> None:
        with self._cond:
            self._shutdown = True
            self._active = False
            self._queue.clear()
            self._cond.notify_all()
        w = self._worker
        if w is not None and w.is_alive():
            try:
                w.join(timeout=1.5)
            except Exception:
                pass

    @property
    def is_active(self) -> bool:
        with self._cond:
            return bool(self._active and (self._queue or self._current_riot_id))

    def snapshot_state(self) -> dict[str, Any]:
        store = self._store_getter()
        with self._cond:
            targets = list(self._all_targets)
            done = sum(1 for rid in targets if store.get_today_score("aramhex", rid) is not None)
            wait_s = max(0.0, self._pace_s - (time.monotonic() - self._last_net_mono)) if self._active else 0.0
            return {
                "active": bool(self._active and (self._queue or self._current_riot_id)),
                "paused": bool(self._paused),
                "current_riot_id": self._current_riot_id,
                "queued": tuple(self._queue),
                "total": len(targets),
                "done": done,
                "rate_limited": bool(self._rate_limited),
                "rate_limit_msg": self._rate_limit_msg,
                "next_wait_s": wait_s,
                "transient_errors": dict(self._transient_errors),
            }

    def _run_loop(self) -> None:
        while True:
            rid = ""
            with self._cond:
                while not self._shutdown:
                    if not self._active or self._paused or self._rate_limited or not self._queue:
                        self._active = False
                        self._cond.wait(timeout=1.0)
                        continue
                    wait_s = self._pace_s - (time.monotonic() - self._last_net_mono)
                    if wait_s > 0.02:
                        self._cond.wait(timeout=min(wait_s, 1.0))
                        continue
                    rid = self._queue.pop(0)
                    # Skip if cached by another trigger while waiting
                    if self._store_getter().get_today_score("aramhex", rid) is not None:
                        rid = ""
                        if not self._queue:
                            self._active = False
                        continue
                    self._current_riot_id = rid
                    break
                if self._shutdown:
                    self._current_riot_id = ""
                    return

            self._notify()

            # Respect AramHex /config.json rank.enabled kill-switch (checked at most once/hour)
            now_m = time.monotonic()
            if (now_m - self._last_config_check_mono) >= 3600.0:
                self._last_config_check_mono = now_m
                cfg_fn = self._custom_config_fn or fetch_aramhex_rank_config
                try:
                    enabled, off_msg, api_url = cfg_fn()
                except Exception:
                    enabled, off_msg, api_url = True, "", ARAMHEX_RANK_API_URL
                if api_url:
                    self._api_url = api_url
                if not enabled:
                    with self._cond:
                        self._current_riot_id = ""
                        self._rate_limited = True
                        self._rate_limit_msg = off_msg or "AramHex 查分服务暂时关闭，请稍后再试"
                        self._active = False
                        self._queue.clear()
                    self._notify()
                    continue

            # Perform single respectful rank lookup
            try:
                if self._custom_fetch_fn is not None:
                    res = self._custom_fetch_fn(rid)
                else:
                    res = fetch_aramhex_player_rank(rid, api_url=self._api_url)
            except Exception as exc:
                res = {"outcome": "error", "error": f"查询异常: {type(exc).__name__}"}

            self._last_net_mono = time.monotonic()
            outcome = str((res or {}).get("outcome") or "error")
            store = self._store_getter()

            if outcome in ("ok", "low_sample", "no_data"):
                store.set_today_score(
                    "aramhex",
                    rid,
                    str(res.get("badge") or ("少局" if outcome == "low_sample" else "无数据")),
                    band=str(res.get("band") or ""),
                    score=res.get("score"),
                    band_name=str(res.get("band_name") or ""),
                    top_pct=res.get("top_pct"),
                    games=res.get("games"),
                    region_name=str(res.get("region_name") or ""),
                    solo_top_pct=res.get("solo_top_pct"),
                    status=str(res.get("status") or outcome),
                )
                with self._cond:
                    self._transient_errors.pop(rid, None)
                    self._current_riot_id = ""
                    if not self._queue:
                        self._active = False
            elif outcome == "rate_limited":
                with self._cond:
                    self._current_riot_id = ""
                    self._rate_limited = True
                    self._rate_limit_msg = str(res.get("error") or "AramHex 今日免费查分额度已满")
                    self._active = False
                    self._queue.clear()
            else:
                with self._cond:
                    self._transient_errors[rid] = str(res.get("error") or "请求失败")
                    self._current_riot_id = ""
                    if not self._queue:
                        self._active = False

            self._notify()


_SHARED_BATCH_FETCHER: AramHexBatchFetcher | None = None
_SHARED_BATCH_LOCK = threading.Lock()


def get_aramhex_batch_fetcher() -> AramHexBatchFetcher:
    global _SHARED_BATCH_FETCHER
    with _SHARED_BATCH_LOCK:
        if _SHARED_BATCH_FETCHER is None:
            _SHARED_BATCH_FETCHER = AramHexBatchFetcher()
        return _SHARED_BATCH_FETCHER


def shutdown_aramhex_batch_fetcher() -> None:
    global _SHARED_BATCH_FETCHER
    with _SHARED_BATCH_LOCK:
        fetcher = _SHARED_BATCH_FETCHER
        _SHARED_BATCH_FETCHER = None
    if fetcher is not None:
        fetcher.shutdown()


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


class _BatchSignalRelay(QObject):
    """Thread-safe Qt signal relay from AramHexBatchFetcher worker thread to UI thread."""

    updated = Signal()


class EmbeddedRatingPanel(QWidget):
    """10-player external hidden MMR scoreboard (default) + on-demand embedded web detail viewer."""

    SLOW_SCAN_INTERVAL_MS = 11_500
    _DOM_POLL_DELAY_MS = 1_600
    _DOM_POLL_MAX_TRIES = 8

    def __init__(
        self,
        *,
        initial_provider: str = DEFAULT_RATING_PROVIDER,
        initial_riot_id: str = "",
        compact: bool = False,
        on_prefs_changed: Callable[[str, str], None] | None = None,
        on_user_interacted: Callable[[], None] | None = None,
        batch_fetcher: AramHexBatchFetcher | None = None,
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
        self._batch_fetcher: AramHexBatchFetcher = batch_fetcher or get_aramhex_batch_fetcher()
        self._view_mode: str = "board"  # "board" (10-player auto-board, default) | "web" (single-player detail page)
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
        self._ally_players: list[tuple[str, str]] = []
        self._enemy_players: list[tuple[str, str]] = []
        self._lobby_order: list[str] = []
        self._current_match_key: str = ""
        self._excluded_encounter_ids: frozenset[str] = frozenset()
        self._auto_enemies_only: bool = False
        self._next_uncached_cursor: str = ""
        self._board_rows: dict[str, dict[str, Any]] = {}

        self._dom_poll_timer = QTimer(self)
        self._dom_poll_timer.setSingleShot(True)
        self._dom_poll_timer.timeout.connect(self._poll_rendered_score)
        self._dom_poll_tries: int = 0
        self._dom_poll_riot_id: str = ""
        self._dom_poll_provider: str = ""

        self._batch_relay = _BatchSignalRelay(self)
        self._batch_relay.updated.connect(self._on_batch_updated, Qt.ConnectionType.QueuedConnection)
        self._batch_listener = self._emit_batch_update
        self._batch_fetcher.add_listener(self._batch_listener)

        self._build_ui()
        self._refresh_board_view()

    def _emit_batch_update(self) -> None:
        if not self._cleaned_up:
            try:
                self._batch_relay.updated.emit()
            except Exception:
                pass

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

    @property
    def view_mode(self) -> str:
        return self._view_mode

    @property
    def is_slow_scan_active(self) -> bool:
        return self._batch_fetcher.is_active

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
        btn_h = 24 if self._compact else 26

        # 1. Unified Top Mode & Progress Bar
        top_bar = QFrame()
        top_bar.setStyleSheet(
            "QFrame { background-color: rgba(15, 23, 42, 236); "
            "border: 1px solid rgba(45, 212, 191, 58); border-radius: 8px; }"
        )
        tbl = QVBoxLayout(top_bar)
        tbl.setContentsMargins(8 if self._compact else 10, 5 if self._compact else 6, 8 if self._compact else 10, 5 if self._compact else 6)
        tbl.setSpacing(4)

        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(5)

        self.mode_board_btn = QPushButton("十人总览")
        self.mode_board_btn.setCheckable(True)
        self.mode_board_btn.setChecked(True)
        self.mode_board_btn.setFixedHeight(btn_h)
        self.mode_board_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mode_board_btn.clicked.connect(lambda: self.set_view_mode("board", user_initiated=True))
        mode_row.addWidget(self.mode_board_btn)

        self.mode_web_btn = QPushButton("单人网页")
        self.mode_web_btn.setCheckable(True)
        self.mode_web_btn.setChecked(False)
        self.mode_web_btn.setFixedHeight(btn_h)
        self.mode_web_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mode_web_btn.clicked.connect(lambda: self.set_view_mode("web", user_initiated=True))
        mode_row.addWidget(self.mode_web_btn)

        mode_row.addStretch(1)

        self.status_lbl = QLabel("进局自动查全员 10 人（当日同人不重查）")
        self.status_lbl.setStyleSheet("border: none; background: transparent; color: #5EEAD4; font-size: 11px;")
        mode_row.addWidget(self.status_lbl)

        self.next_uncached_btn = QPushButton("查下一位")
        self.next_uncached_btn.setFixedHeight(btn_h)
        self.next_uncached_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.next_uncached_btn.setToolTip(
            "每点一次在可见网页打开下一位今日未出分玩家（1次点击查1人，出分后自动同步回十人总览与当日缓存）"
        )
        self.next_uncached_btn.clicked.connect(self.lookup_next_uncached_player)
        self.next_uncached_btn.hide()
        mode_row.addWidget(self.next_uncached_btn)

        self.enemies_only_btn = QPushButton("仅查敌方")
        self.enemies_only_btn.setCheckable(True)
        self.enemies_only_btn.setChecked(False)
        self.enemies_only_btn.setFixedHeight(btn_h)
        self.enemies_only_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.enemies_only_btn.setToolTip("开启后后台仅自动查敌方 5 人（更省 AramHex 每日 30 人免费额度，己方可随时点「查分」单查）")
        self.enemies_only_btn.clicked.connect(self._on_toggle_enemies_only)
        self.enemies_only_btn.hide()
        mode_row.addWidget(self.enemies_only_btn)

        self.slow_scan_btn = QPushButton("自动查全员")
        self.slow_scan_btn.setFixedHeight(btn_h)
        self.slow_scan_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.slow_scan_btn.setStyleSheet(_btn_qss)
        self.slow_scan_btn.setToolTip("后台按 11.5 秒/人温和自动查完本局 10 人隐藏分（当日本地缓存不重查，遇限流自动停止）")
        self.slow_scan_btn.clicked.connect(self.toggle_slow_scan)
        self.slow_scan_btn.hide()
        mode_row.addWidget(self.slow_scan_btn)

        tbl.addLayout(mode_row)

        # Familiar-stranger ("遇到过") banner — shared across board & detail views
        self.encounter_banner_lbl = QLabel("")
        self.encounter_banner_lbl.setWordWrap(True)
        self.encounter_banner_lbl.setStyleSheet(
            "QLabel { background-color: rgba(124, 58, 237, 42); "
            "border: 1px solid rgba(167, 139, 250, 125); border-radius: 6px; "
            "padding: 3px 8px; color: #EDE9FE; font-size: 10px; }"
        )
        self.encounter_banner_lbl.hide()
        tbl.addWidget(self.encounter_banner_lbl)

        root.addWidget(top_bar)

        # 2. Stacked Content Area: Page 0 = 10-Player Board (default), Page 1 = Single-Player Web Detail
        self.mode_stack = QStackedWidget()
        root.addWidget(self.mode_stack, 1)

        # --- Page 0: Native 10-Player Hidden MMR Board ---
        self.board_page = QWidget()
        bpl = QVBoxLayout(self.board_page)
        bpl.setContentsMargins(0, 0, 0, 0)
        bpl.setSpacing(5)

        self.team_summary_lbl = QLabel("等待对局 10 人信息 · 进选人/读条/局内后自动后台查完全员隐藏分")
        self.team_summary_lbl.setStyleSheet(
            "QLabel { background-color: rgba(15, 23, 42, 215); "
            "border: 1px solid rgba(148, 163, 184, 52); border-radius: 7px; "
            "padding: 5px 10px; color: #CBD5E1; font-size: 11px; font-weight: bold; }"
        )
        bpl.addWidget(self.team_summary_lbl)

        self.board_scroll = QScrollArea()
        self.board_scroll.setWidgetResizable(True)
        self.board_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.board_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.board_grid_host = QWidget()
        self.board_grid_host.setStyleSheet("background: transparent;")
        self._board_grid_lay = QHBoxLayout(self.board_grid_host)
        self._board_grid_lay.setContentsMargins(0, 0, 0, 0)
        self._board_grid_lay.setSpacing(6)

        # Left column: 我方
        self.ally_col_frame = QFrame()
        self.ally_col_frame.setStyleSheet(
            "QFrame { background-color: rgba(15, 23, 42, 224); "
            "border: 1px solid rgba(56, 189, 248, 72); border-radius: 8px; }"
        )
        self._ally_col_lay = QVBoxLayout(self.ally_col_frame)
        self._ally_col_lay.setContentsMargins(7, 6, 7, 6)
        self._ally_col_lay.setSpacing(4)
        self.ally_hdr_lbl = QLabel("我方")
        self.ally_hdr_lbl.setStyleSheet("border: none; background: transparent; color: #38BDF8; font-size: 11px; font-weight: bold;")
        self._ally_col_lay.addWidget(self.ally_hdr_lbl)
        self._ally_rows_wrap = QWidget()
        self._ally_rows_wrap.setStyleSheet("background: transparent; border: none;")
        self._ally_rows_lay = QVBoxLayout(self._ally_rows_wrap)
        self._ally_rows_lay.setContentsMargins(0, 0, 0, 0)
        self._ally_rows_lay.setSpacing(4)
        self._ally_col_lay.addWidget(self._ally_rows_wrap)
        self._ally_col_lay.addStretch(1)
        self._board_grid_lay.addWidget(self.ally_col_frame, 1)

        # Right column: 敌方
        self.enemy_col_frame = QFrame()
        self.enemy_col_frame.setStyleSheet(
            "QFrame { background-color: rgba(15, 23, 42, 224); "
            "border: 1px solid rgba(251, 113, 133, 72); border-radius: 8px; }"
        )
        self._enemy_col_lay = QVBoxLayout(self.enemy_col_frame)
        self._enemy_col_lay.setContentsMargins(7, 6, 7, 6)
        self._enemy_col_lay.setSpacing(4)
        self.enemy_hdr_lbl = QLabel("敌方")
        self.enemy_hdr_lbl.setStyleSheet("border: none; background: transparent; color: #FB7185; font-size: 11px; font-weight: bold;")
        self._enemy_col_lay.addWidget(self.enemy_hdr_lbl)
        self._enemy_rows_wrap = QWidget()
        self._enemy_rows_wrap.setStyleSheet("background: transparent; border: none;")
        self._enemy_rows_lay = QVBoxLayout(self._enemy_rows_wrap)
        self._enemy_rows_lay.setContentsMargins(0, 0, 0, 0)
        self._enemy_rows_lay.setSpacing(4)
        self._enemy_col_lay.addWidget(self._enemy_rows_wrap)
        self._enemy_col_lay.addStretch(1)
        self._board_grid_lay.addWidget(self.enemy_col_frame, 1)

        self.board_scroll.setWidget(self.board_grid_host)
        bpl.addWidget(self.board_scroll, 1)

        self.board_footer_lbl = QLabel(
            "后台自动查：AramHex（11.5 秒/人，当日本地缓存不重查） · 点任意玩家「查分」即可在单人网页一键手查 ARAMKit / Hexdata 并自动同步回总览"
        )
        self.board_footer_lbl.setWordWrap(True)
        self.board_footer_lbl.setStyleSheet("border: none; background: transparent; color: #64748B; font-size: 10px; padding: 0 2px;")
        bpl.addWidget(self.board_footer_lbl)

        self.mode_stack.addWidget(self.board_page)

        # --- Page 1: On-Demand Single-Player Official Web Page Viewer ---
        self.web_page = QWidget()
        wpl = QVBoxLayout(self.web_page)
        wpl.setContentsMargins(0, 0, 0, 0)
        wpl.setSpacing(5)

        bar = QFrame()
        bar.setStyleSheet(
            "QFrame { background-color: rgba(15, 23, 42, 234); "
            "border: 1px solid rgba(148, 163, 184, 58); border-radius: 8px; }"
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

        wb_h = 26 if self._compact else 28
        self.query_btn = QPushButton("查分")
        self.query_btn.setFixedHeight(wb_h)
        self.query_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.query_btn.setStyleSheet(_primary_qss)
        self.query_btn.clicked.connect(self._on_submit_id)
        row2.addWidget(self.query_btn)

        self.self_btn = QPushButton("查自己")
        self.self_btn.setFixedHeight(wb_h)
        self.self_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.self_btn.setStyleSheet(_btn_qss)
        self.self_btn.setToolTip("切回当前英雄联盟客户端登录的账号")
        self.self_btn.clicked.connect(self._on_query_self)
        self.self_btn.setEnabled(False)
        row2.addWidget(self.self_btn)

        self.copy_btn = QPushButton("复制ID")
        self.copy_btn.setFixedHeight(wb_h)
        self.copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_btn.setStyleSheet(_btn_qss)
        self.copy_btn.setToolTip("复制当前 游戏名#编号（切到 Hexdata 时可直接粘贴）")
        self.copy_btn.clicked.connect(self._on_copy_id)
        row2.addWidget(self.copy_btn)

        self.reload_btn = QPushButton("刷新")
        self.reload_btn.setFixedHeight(wb_h)
        self.reload_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reload_btn.setStyleSheet(_btn_qss)
        self.reload_btn.clicked.connect(self.reload_current)
        row2.addWidget(self.reload_btn)

        self.ext_btn = QPushButton("浏览器")
        self.ext_btn.setFixedHeight(wb_h)
        self.ext_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ext_btn.setStyleSheet(_btn_qss)
        self.ext_btn.setToolTip("在系统默认浏览器中打开当前查分页")
        self.ext_btn.clicked.connect(self.open_in_external_browser)
        row2.addWidget(self.ext_btn)

        bl.addLayout(row2)

        # Quick lobby player chips container inside detail view
        self.quick_players_bar = QWidget()
        self.quick_players_bar.setStyleSheet("background: transparent; border: none;")
        self._quick_players_lay = QVBoxLayout(self.quick_players_bar)
        self._quick_players_lay.setContentsMargins(0, 0, 0, 0)
        self._quick_players_lay.setSpacing(3)
        self.quick_players_bar.hide()
        bl.addWidget(self.quick_players_bar)

        wpl.addWidget(bar)

        # Embedded View Host Container (QWebEngineView created lazily ONLY when viewing web tab)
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

        self.placeholder_title = QLabel("单人全服隐藏分网页详情")
        self.placeholder_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.placeholder_title.setStyleSheet("color: #F8FAFC; font-size: 13px; font-weight: bold;")
        phl.addWidget(self.placeholder_title)

        self.placeholder_desc = QLabel("点十人总览里任意玩家右侧「网页」，即可在这里直接打开官方详情页。")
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
        wpl.addWidget(self.view_host, 1)

        self.mode_stack.addWidget(self.web_page)

        self._refresh_mode_styles()
        self._refresh_provider_styles()

    def set_view_mode(self, mode: str, *, user_initiated: bool = False) -> None:
        norm = "web" if str(mode or "").strip().lower() == "web" else "board"
        if user_initiated:
            self._notify_user_interacted()
        self._view_mode = norm
        self.mode_stack.setCurrentIndex(0 if norm == "board" else 1)
        self._refresh_mode_styles()
        if norm == "web":
            self.load_current(force=(not self._loaded_once or self._web_view is None))

    def _refresh_mode_styles(self) -> None:
        _active_qss = (
            "QPushButton { background-color: rgba(13, 148, 136, 85); "
            "border: 1px solid rgba(45, 212, 191, 190); border-radius: 6px; "
            "padding: 2px 10px; color: #FFFFFF; font-size: 11px; font-weight: bold; }"
        )
        _idle_qss = (
            "QPushButton { background-color: rgba(30, 41, 59, 195); "
            "border: 1px solid rgba(148, 163, 184, 52); border-radius: 6px; "
            "padding: 2px 10px; color: #CBD5E1; font-size: 11px; }"
            "QPushButton:hover { background-color: rgba(51, 65, 85, 230); border-color: #2DD4BF; color: #FFFFFF; }"
        )
        is_board = self._view_mode == "board"
        self.mode_board_btn.setChecked(is_board)
        self.mode_web_btn.setChecked(not is_board)
        self.mode_board_btn.setStyleSheet(_active_qss if is_board else _idle_qss)
        self.mode_web_btn.setStyleSheet(_idle_qss if is_board else _active_qss)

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
        if self._cleaned_up or self._view_mode != "web":
            return
        spec = _PROVIDER_BY_KEY[self._provider]
        self.status_lbl.setText(f"正在加载 {spec.short_label} 详情页…")
        self.status_lbl.setStyleSheet("border: none; background: transparent; color: #7DD3FC; font-size: 11px;")

    def _on_load_progress(self, pct: int) -> None:
        if self._cleaned_up or self._view_mode != "web":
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
            if self._view_mode == "web":
                id_note = f" · {self._active_riot_id}" if self._active_riot_id else ""
                self.status_lbl.setText(f"已加载 · {spec.short_label}{id_note}")
                self.status_lbl.setStyleSheet("border: none; background: transparent; color: #5EEAD4; font-size: 11px;")
            if self._active_riot_id and spec.supports_direct_id and self._web_view is not None:
                self._dom_poll_tries = 0
                self._dom_poll_riot_id = self._active_riot_id
                self._dom_poll_provider = self._provider
                self._dom_poll_timer.start(self._DOM_POLL_DELAY_MS)
        elif self._view_mode == "web":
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

    def _build_player_tooltip(self, riot_id: str, entry: dict[str, Any] | None, prior: dict[str, Any] | None) -> str:
        store = self._history_store()
        today_s = _local_today_str()
        tip_parts = [riot_id]
        if entry is not None:
            st = str(entry.get("status") or "ok")
            badge = str(entry.get("badge") or "")
            if st == "ok" and badge:
                band_n = str(entry.get("band_name") or entry.get("band") or "")
                top_s = _format_top_pct(entry.get("top_pct"))
                reg = str(entry.get("region_name") or "")
                games = entry.get("games")
                bits = [f"今日分 {badge}"]
                if band_n:
                    bits.append(band_n)
                if top_s:
                    bits.append(top_s)
                if reg:
                    bits.append(reg)
                if games:
                    bits.append(f"近30天{games}局")
                tip_parts.append(" · ".join(bits))
            elif st == "low_sample":
                g = entry.get("games")
                tip_parts.append(f"样本较少（近30天{g}局）" if g is not None else "样本较少")
            elif st == "no_data":
                tip_parts.append("AramHex 暂无近30天大乱斗数据")
        else:
            last_known = store.get_last_known_score("aramhex", riot_id)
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
        return " · ".join(tip_parts) + "（点「网页」查看完整详情）"

    def _best_today_entry(self, riot_id: str) -> tuple[str, dict[str, Any] | None]:
        """Return (source_provider, entry) preferring a real numeric/ok score across today's caches."""
        store = self._history_store()
        order: list[str] = ["aramhex", "aramkit", "hexdata"]
        if self._provider in order:
            # Prefer AramHex first when both exist (consistent 10-player scale), but upgrade low/no_data via ARAMKit
            pass
        fallback: tuple[str, dict[str, Any]] | None = None
        for prov in order:
            entry = store.get_today_score(prov, riot_id)
            if entry is None:
                continue
            if str(entry.get("status") or "ok") == "ok":
                return prov, entry
            if fallback is None:
                fallback = (prov, entry)
        if fallback is not None:
            return fallback
        return "", None

    def _apply_chip_badge(self, riot_id: str, badge_text: str) -> None:
        meta = self._chip_meta.get(riot_id)
        if meta is None:
            return
        btn, base_short, accent_border = meta
        store = self._history_store()
        _src, best_entry = self._best_today_entry(riot_id)
        entry = store.get_today_score(self._provider, riot_id) or best_entry
        if not badge_text and entry:
            badge_text = str(entry.get("badge") or "")
        prior = store.get_prior_encounter(
            riot_id,
            current_match_key=self._current_match_key,
            self_riot_id=self._current_self_riot_id,
            excluded_riot_ids=self._excluded_encounter_ids,
        )
        parts = [base_short]
        if badge_text and badge_text != "无数据":
            parts.append(badge_text)
        if prior is not None:
            parts.append(f"遇{prior['prior_count']}")
        btn.setText("·".join(parts))
        btn.setStyleSheet(self._chip_style_for(accent_border, encountered=(prior is not None)))
        btn.setToolTip(self._build_player_tooltip(riot_id, entry, prior))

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
            score_entry = (
                store.get_today_score("aramhex", rid, today=today_s)
                or store.get_today_score(self._provider, rid, today=today_s)
                or store.get_last_known_score("aramhex", rid)
            )
            if score_entry and score_entry.get("badge") and str(score_entry.get("status") or "ok") != "no_data":
                b = str(score_entry["badge"])
                detail_bits.append(f"{b}分" if b.isdigit() else b)
            items.append(f"{short_name}({'·'.join(detail_bits)})")
        if items:
            self.encounter_banner_lbl.setText(
                f"⚡ 本局遇到路人熟人（{len(items)}人）："
                + " ｜ ".join(items[:4])
                + (" …" if len(items) > 4 else "")
            )
            self.encounter_banner_lbl.show()
        else:
            self.encounter_banner_lbl.setText("")
            self.encounter_banner_lbl.hide()

    def _clear_layout_widgets(self, lay: QVBoxLayout) -> None:
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _rebuild_board_rows(self) -> None:
        self._clear_layout_widgets(self._ally_rows_lay)
        self._clear_layout_widgets(self._enemy_rows_lay)
        self._board_rows.clear()

        def _populate(lay: QVBoxLayout, players: list[tuple[str, str]], side: str) -> None:
            seen: set[str] = set()
            valid: list[tuple[str, str]] = []
            for label, rid in players:
                cid, gn, tl = normalize_riot_id(rid)
                if not (gn and tl) or cid in seen:
                    continue
                seen.add(cid)
                valid.append((label or cid, cid))
            if not valid:
                empty = QLabel("等待加载…" if self._lobby_order else "暂无对局玩家")
                empty.setStyleSheet("border: none; background: transparent; color: #64748B; font-size: 11px; padding: 14px 4px;")
                empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
                lay.addWidget(empty)
                return

            for label, cid in valid[:5]:
                row_frame = QFrame()
                rl = QHBoxLayout(row_frame)
                rl.setContentsMargins(7, 5, 6, 5)
                rl.setSpacing(6)

                # Left: Hero + Name + Tags
                left_box = QVBoxLayout()
                left_box.setContentsMargins(0, 0, 0, 0)
                left_box.setSpacing(1)
                name_lbl = QLabel(label)
                name_lbl.setStyleSheet("border: none; background: transparent; color: #F8FAFC; font-size: 11px; font-weight: bold;")
                left_box.addWidget(name_lbl)
                sub_lbl = QLabel(cid)
                sub_lbl.setStyleSheet("border: none; background: transparent; color: #94A3B8; font-size: 9px;")
                left_box.addWidget(sub_lbl)
                rl.addLayout(left_box, 1)

                # Middle: Score + Band Pill
                mid_box = QVBoxLayout()
                mid_box.setContentsMargins(0, 0, 0, 0)
                mid_box.setSpacing(1)
                mid_box.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                score_lbl = QLabel("排队中")
                score_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
                mid_box.addWidget(score_lbl)
                meta_lbl = QLabel("")
                meta_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
                meta_lbl.setStyleSheet("border: none; background: transparent; color: #94A3B8; font-size: 9px;")
                mid_box.addWidget(meta_lbl)
                rl.addLayout(mid_box)

                # Right: On-demand 1-click Webpage lookup button
                web_btn = QPushButton("查分")
                web_btn.setFixedSize(38, 22)
                web_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                web_btn.setToolTip(f"点一下在可见网页查看 {cid}（支持 ARAMKit / AramHex / Hexdata，查完自动同步回总览）")
                web_btn.setStyleSheet(
                    "QPushButton { background-color: rgba(13, 148, 136, 48); "
                    "border: 1px solid rgba(45, 212, 191, 115); border-radius: 5px; "
                    "color: #CCFBF1; font-size: 10px; font-weight: bold; padding: 0; }"
                    "QPushButton:hover { background-color: rgba(13, 148, 136, 135); border-color: #2DD4BF; color: #FFFFFF; }"
                )
                web_btn.clicked.connect(lambda _c=False, r=cid: self._open_player_web_detail(r))
                rl.addWidget(web_btn)

                lay.addWidget(row_frame)
                self._board_rows[cid] = {
                    "frame": row_frame,
                    "name_lbl": name_lbl,
                    "sub_lbl": sub_lbl,
                    "score_lbl": score_lbl,
                    "meta_lbl": meta_lbl,
                    "web_btn": web_btn,
                    "base_label": label,
                    "side": side,
                }

        _populate(self._ally_rows_lay, self._ally_players, "ally")
        _populate(self._enemy_rows_lay, self._enemy_players, "enemy")

    def _open_player_web_detail(self, riot_id: str, *, prefer_aramkit_when_busy: bool = False) -> None:
        self._notify_user_interacted()
        # If AramHex hit daily limit, has no_data/low_sample for this player, or is busy with background queue,
        # route this manual single-player lookup to ARAMKit (free, no login, independent quota)
        st = self._batch_fetcher.snapshot_state()
        ah_entry = self._history_store().get_today_score("aramhex", riot_id)
        if self._provider == "aramhex" and (
            bool(st.get("rate_limited"))
            or (prefer_aramkit_when_busy and bool(st.get("active")))
            or (ah_entry is not None and str(ah_entry.get("status") or "") in ("no_data", "low_sample"))
        ):
            self.set_provider("aramkit", load_now=False, emit_prefs=False)
        self.set_view_mode("web", user_initiated=False)
        self.lookup_riot_id(riot_id, user_initiated=True)

    def _on_batch_updated(self) -> None:
        if self._cleaned_up:
            return
        self._refresh_board_view()
        for rid in list(self._chip_meta.keys()):
            self._apply_chip_badge(rid, self._get_cached_badge("aramhex", rid))
        self._refresh_encounter_banner()

    def _refresh_board_view(self) -> None:
        store = self._history_store()
        st = self._batch_fetcher.snapshot_state()
        cur_query_rid = str(st.get("current_riot_id") or "")
        queued_set = set(st.get("queued") or ())
        transient_errs: dict[str, str] = st.get("transient_errors") or {}
        rate_limited = bool(st.get("rate_limited"))
        rate_limit_msg = str(st.get("rate_limit_msg") or "")

        ally_scores: list[int] = []
        enemy_scores: list[int] = []
        ally_total = 0
        enemy_total = 0
        done_count = 0

        for cid, row in self._board_rows.items():
            side = row["side"]
            if side == "ally":
                ally_total += 1
            else:
                enemy_total += 1

            entry_src, entry = self._best_today_entry(cid)
            prior = store.get_prior_encounter(
                cid,
                current_match_key=self._current_match_key,
                self_riot_id=self._current_self_riot_id,
                excluded_riot_ids=self._excluded_encounter_ids,
            )
            is_self = bool(self._current_self_riot_id and cid.casefold() == self._current_self_riot_id.casefold())
            is_querying = cid == cur_query_rid

            # Card border & background
            if prior is not None:
                row["frame"].setStyleSheet(
                    "QFrame { background-color: rgba(88, 28, 135, 78); "
                    "border: 1px solid rgba(196, 181, 253, 175); border-radius: 7px; }"
                )
            elif is_querying:
                row["frame"].setStyleSheet(
                    "QFrame { background-color: rgba(13, 148, 136, 46); "
                    "border: 1px solid rgba(45, 212, 191, 165); border-radius: 7px; }"
                )
            elif is_self:
                row["frame"].setStyleSheet(
                    "QFrame { background-color: rgba(14, 116, 144, 52); "
                    "border: 1px solid rgba(56, 189, 248, 130); border-radius: 7px; }"
                )
            else:
                row["frame"].setStyleSheet(
                    "QFrame { background-color: rgba(30, 41, 59, 175); "
                    "border: 1px solid rgba(148, 163, 184, 38); border-radius: 7px; }"
                )

            # Name & subtitle
            name_text = str(row["base_label"])
            tags: list[str] = []
            if is_self:
                tags.append("我")
            if prior is not None:
                tags.append(f"遇{prior['prior_count']}")
            if tags:
                name_text = f"{name_text}  [{'·'.join(tags)}]"
            row["name_lbl"].setText(name_text)

            if prior is not None:
                side_cn = "队友" if prior["last_side"] == "ally" else ("对手" if prior["last_side"] == "enemy" else "")
                when_cn = _format_encounter_when(prior["last_date"], _local_today_str())
                row["sub_lbl"].setText(f"熟人 · 上次{when_cn}{side_cn}{prior['last_champ']}".strip())
                row["sub_lbl"].setStyleSheet("border: none; background: transparent; color: #DDD6FE; font-size: 9px;")
            else:
                row["sub_lbl"].setText(cid)
                row["sub_lbl"].setStyleSheet("border: none; background: transparent; color: #94A3B8; font-size: 9px;")

            # Score & band pill
            if entry is not None:
                done_count += 1
                status = str(entry.get("status") or "ok")
                score_val = entry.get("score")
                if score_val is None and str(entry.get("badge") or "").isdigit():
                    score_val = int(entry["badge"])
                if status == "ok":
                    if score_val is not None:
                        if side == "ally":
                            ally_scores.append(int(score_val))
                        else:
                            enemy_scores.append(int(score_val))
                    band_key = str(entry.get("band") or "").lower()
                    band_name = str(entry.get("band_name") or "").strip()
                    fg, _bg, _bd = _BAND_COLORS.get(band_key, ("#5EEAD4", "", ""))
                    badge_s = str(entry.get("badge") or "")
                    score_txt = f"{badge_s} 分" if badge_s.isdigit() else badge_s
                    if band_name:
                        score_txt = f"{score_txt} · {band_name}"
                    elif entry_src == "aramkit":
                        score_txt = f"{score_txt} · ARAMKit"
                    row["score_lbl"].setText(score_txt)
                    row["score_lbl"].setStyleSheet(
                        f"border: none; background: transparent; color: {fg}; font-size: 12px; font-weight: bold;"
                    )
                    meta_bits: list[str] = []
                    top_s = _format_top_pct(entry.get("top_pct"))
                    if top_s:
                        meta_bits.append(top_s)
                    if entry.get("games"):
                        meta_bits.append(f"{entry['games']}局")
                    if entry.get("region_name"):
                        meta_bits.append(str(entry["region_name"]))
                    if not meta_bits:
                        meta_bits.append("ARAMKit 已同步" if entry_src == "aramkit" else "今日已缓存")
                    row["meta_lbl"].setText(" · ".join(meta_bits))
                elif status == "low_sample":
                    row["score_lbl"].setText("样本较少")
                    row["score_lbl"].setStyleSheet("border: none; background: transparent; color: #FDE68A; font-size: 11px; font-weight: bold;")
                    g = entry.get("games")
                    row["meta_lbl"].setText(f"近30天 {g} 局" if g is not None else "对局不足")
                else:
                    row["score_lbl"].setText("暂无数据")
                    row["score_lbl"].setStyleSheet("border: none; background: transparent; color: #64748B; font-size: 11px;")
                    row["meta_lbl"].setText("点「查分」试 ARAMKit")
            elif is_querying:
                row["score_lbl"].setText("查询中…")
                row["score_lbl"].setStyleSheet("border: none; background: transparent; color: #5EEAD4; font-size: 11px; font-weight: bold;")
                row["meta_lbl"].setText("正在请求 AramHex")
            elif cid in transient_errs:
                row["score_lbl"].setText("网络异常")
                row["score_lbl"].setStyleSheet("border: none; background: transparent; color: #FDA4AF; font-size: 10px;")
                row["meta_lbl"].setText("点「查分」可手查")
            elif rate_limited:
                row["score_lbl"].setText("今日额度满")
                row["score_lbl"].setStyleSheet("border: none; background: transparent; color: #FDE68A; font-size: 10px;")
                row["meta_lbl"].setText("点「查下一位」切 ARAMKit")
            elif cid in queued_set:
                row["score_lbl"].setText("排队中")
                row["score_lbl"].setStyleSheet("border: none; background: transparent; color: #94A3B8; font-size: 10px;")
                row["meta_lbl"].setText("自动依次查询")
            else:
                row["score_lbl"].setText("未查询")
                row["score_lbl"].setStyleSheet("border: none; background: transparent; color: #64748B; font-size: 10px;")
                row["meta_lbl"].setText("点「自动查全员」")

            row["frame"].setToolTip(self._build_player_tooltip(cid, entry, prior))

        # Team headers & summary strip
        ally_avg = int(round(sum(ally_scores) / len(ally_scores))) if ally_scores else 0
        enemy_avg = int(round(sum(enemy_scores) / len(enemy_scores))) if enemy_scores else 0
        self.ally_hdr_lbl.setText(
            f"我方（{ally_total}人）" + (f" · 均分 {ally_avg}" if ally_avg > 0 else "")
        )
        self.enemy_hdr_lbl.setText(
            f"敌方（{enemy_total}人）" + (f" · 均分 {enemy_avg}" if enemy_avg > 0 else "")
        )

        total_players = len(self._board_rows)
        if total_players == 0:
            self.team_summary_lbl.setText("等待对局 10 人信息 · 进选人 / 读条 / 局内后自动后台查完全员隐藏分")
        else:
            parts: list[str] = [f"本局已查 {done_count}/{total_players}"]
            if ally_avg > 0 and enemy_avg > 0:
                diff = ally_avg - enemy_avg
                sign = "+" if diff >= 0 else ""
                parts.append(f"我方均分 {ally_avg} vs 敌方均分 {enemy_avg}（{sign}{diff}）")
            elif ally_avg > 0:
                parts.append(f"我方均分 {ally_avg}")
            elif enemy_avg > 0:
                parts.append(f"敌方均分 {enemy_avg}")
            if rate_limited:
                parts.append(f"⚠ {rate_limit_msg or 'AramHex 今日额度已满'}")
            elif st["active"]:
                cur_short = cur_query_rid.split("#", 1)[0] if cur_query_rid else ""
                if cur_short:
                    parts.append(f"正在查 {cur_short}…")
                else:
                    w = int(round(float(st.get("next_wait_s") or 0.0)))
                    parts.append(f"{max(1, w)}秒后查下一位")
            elif done_count >= total_players:
                parts.append("全部完成（当日缓存生效）")
            self.team_summary_lbl.setText("  ·  ".join(parts))

        # Top status pill (when on board view) & toggle button
        if self._view_mode == "board":
            if rate_limited:
                self.status_lbl.setText(f"{rate_limit_msg or 'AramHex 今日额度满'} · 点「查下一位」手查")
                self.status_lbl.setStyleSheet("border: none; background: transparent; color: #FDE68A; font-size: 11px;")
            elif total_players == 0:
                self.status_lbl.setText("进局自动查全员 10 人（当日同人不重查）")
                self.status_lbl.setStyleSheet("border: none; background: transparent; color: #5EEAD4; font-size: 11px;")
            elif st["active"]:
                self.status_lbl.setText(f"后台查分 {done_count}/{total_players}（11.5秒/位）")
                self.status_lbl.setStyleSheet("border: none; background: transparent; color: #7DD3FC; font-size: 11px;")
            elif done_count >= total_players:
                self.status_lbl.setText(f"✅ 本局 {total_players}/{total_players} 今日已查完")
                self.status_lbl.setStyleSheet("border: none; background: transparent; color: #5EEAD4; font-size: 11px;")
            elif st["paused"]:
                self.status_lbl.setText(f"已暂停 ({done_count}/{total_players})")
                self.status_lbl.setStyleSheet("border: none; background: transparent; color: #FDE68A; font-size: 11px;")
            else:
                self.status_lbl.setText(f"已查 {done_count}/{total_players}")
                self.status_lbl.setStyleSheet("border: none; background: transparent; color: #94A3B8; font-size: 11px;")

        self._sync_slow_scan_button()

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
            self._refresh_board_view()
            self._refresh_encounter_banner()
            return

        if warn_txt:
            self._set_cached_badge(provider, riot_id, "少局")
            self._apply_chip_badge(riot_id, "少局")
            self._refresh_board_view()
            self._refresh_encounter_banner()
            return

        self._dom_poll_tries += 1
        if (pending or self._dom_poll_tries < self._DOM_POLL_MAX_TRIES) and self._dom_poll_tries <= self._DOM_POLL_MAX_TRIES:
            self._dom_poll_timer.start(self._DOM_POLL_DELAY_MS)

    def _sync_slow_scan_button(self) -> None:
        has_lobby = len(self._lobby_order) > 0
        self.slow_scan_btn.setVisible(has_lobby)
        self.enemies_only_btn.setVisible(has_lobby and bool(self._enemy_players))
        self._sync_next_uncached_button()
        if self._auto_enemies_only:
            self.enemies_only_btn.setChecked(True)
            self.enemies_only_btn.setStyleSheet(
                "QPushButton { background-color: rgba(225, 29, 72, 68); "
                "border: 1px solid rgba(251, 113, 133, 175); border-radius: 6px; "
                "padding: 2px 8px; color: #FFE4E6; font-size: 11px; font-weight: bold; }"
            )
        else:
            self.enemies_only_btn.setChecked(False)
            self.enemies_only_btn.setStyleSheet(
                "QPushButton { background-color: rgba(30, 41, 59, 210); "
                "border: 1px solid rgba(148, 163, 184, 65); border-radius: 6px; "
                "padding: 2px 8px; color: #CBD5E1; font-size: 11px; }"
                "QPushButton:hover { border-color: #FB7185; color: #FFFFFF; }"
            )
        if not has_lobby:
            return
        if self._batch_fetcher.is_active:
            self.slow_scan_btn.setText("暂停查分")
            self.slow_scan_btn.setStyleSheet(
                "QPushButton { background-color: rgba(217, 119, 6, 65); "
                "border: 1px solid #F59E0B; border-radius: 6px; "
                "padding: 2px 8px; color: #FEF3C7; font-size: 11px; font-weight: bold; }"
                "QPushButton:hover { background-color: rgba(217, 119, 6, 110); color: #FFFFFF; }"
            )
        else:
            self.slow_scan_btn.setText("自动查敌方" if self._auto_enemies_only else "自动查全员")
            self.slow_scan_btn.setStyleSheet(
                "QPushButton { background-color: rgba(13, 148, 136, 52); "
                "border: 1px solid rgba(45, 212, 191, 140); border-radius: 6px; "
                "padding: 2px 8px; color: #CCFBF1; font-size: 11px; font-weight: bold; }"
                "QPushButton:hover { background-color: rgba(20, 184, 166, 98); color: #FFFFFF; }"
            )

    def _batch_target_ids(self) -> list[str]:
        if self._auto_enemies_only and self._enemy_players:
            out: list[str] = []
            for _lbl, rid in self._enemy_players:
                cid, gn, tl = normalize_riot_id(rid)
                if gn and tl and cid not in out:
                    out.append(cid)
            return out
        return list(self._lobby_order)

    def set_auto_enemies_only(self, enabled: bool) -> None:
        flag = bool(enabled)
        if flag == self._auto_enemies_only:
            return
        self._auto_enemies_only = flag
        targets = self._batch_target_ids()
        if targets:
            self._batch_fetcher.set_targets(
                targets,
                match_key=self._current_match_key,
                self_riot_id="" if self._auto_enemies_only else self._current_self_riot_id,
                auto_start=self._batch_fetcher.is_active,
            )
        self._refresh_board_view()

    def _on_toggle_enemies_only(self) -> None:
        self._notify_user_interacted()
        self.set_auto_enemies_only(self.enemies_only_btn.isChecked())

    def start_slow_scan(self, *, auto: bool = False) -> bool:
        """Start or resume the gentle 1-by-1 background AramHex queue (all 10 or enemies-only)."""
        targets = self._batch_target_ids()
        if not targets:
            return False
        self._batch_fetcher.set_targets(
            targets,
            match_key=self._current_match_key,
            self_riot_id="" if self._auto_enemies_only else self._current_self_riot_id,
            auto_start=False,
        )
        ok = self._batch_fetcher.start(reset_rate_limit=(not auto))
        self._refresh_board_view()
        return ok

    def stop_slow_scan(self, *, reason: str = "") -> None:
        self._batch_fetcher.pause()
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
        if self._batch_fetcher.is_active:
            self.stop_slow_scan()
        else:
            self.start_slow_scan(auto=False)

    def uncached_manual_candidates(self) -> list[str]:
        """Return lobby players who do not yet have a valid ('ok') cached score today.

        Prioritizes enemies first when ``仅查敌方`` is active (followed by any uncached allies),
        otherwise preserves lobby order with the local player first if uncached.
        """
        ordered: list[str] = []
        if self._auto_enemies_only and self._enemy_players:
            for _lbl, rid in self._enemy_players:
                cid, gn, tl = normalize_riot_id(rid)
                if gn and tl and cid not in ordered:
                    ordered.append(cid)
            for rid in self._lobby_order:
                if rid not in ordered:
                    ordered.append(rid)
        else:
            ordered = list(self._lobby_order)
            if self._current_self_riot_id and self._current_self_riot_id in ordered:
                ordered.remove(self._current_self_riot_id)
                ordered.insert(0, self._current_self_riot_id)

        out: list[str] = []
        for rid in ordered:
            _src, entry = self._best_today_entry(rid)
            if entry is None or str(entry.get("status") or "ok") != "ok":
                out.append(rid)
        return out

    def _sync_next_uncached_button(self) -> None:
        has_lobby = len(self._lobby_order) > 0
        self.next_uncached_btn.setVisible(has_lobby)
        if not has_lobby:
            return
        rem = len(self.uncached_manual_candidates())
        if rem > 0:
            self.next_uncached_btn.setEnabled(True)
            self.next_uncached_btn.setText(f"查下一位 (剩{rem})")
            self.next_uncached_btn.setStyleSheet(
                "QPushButton { background-color: rgba(2, 132, 199, 78); "
                "border: 1px solid rgba(56, 189, 248, 175); border-radius: 6px; "
                "padding: 2px 9px; color: #E0F2FE; font-size: 11px; font-weight: bold; }"
                "QPushButton:hover { background-color: rgba(14, 165, 233, 130); border-color: #7DD3FC; color: #FFFFFF; }"
            )
        else:
            self.next_uncached_btn.setEnabled(False)
            self.next_uncached_btn.setText("全员已查")
            self.next_uncached_btn.setStyleSheet(
                "QPushButton { background-color: rgba(16, 185, 129, 32); "
                "border: 1px solid rgba(52, 211, 153, 95); border-radius: 6px; "
                "padding: 2px 9px; color: #6EE7B7; font-size: 11px; font-weight: bold; }"
            )

    def lookup_next_uncached_player(self) -> str:
        """Open strictly ONE next uncached lobby player in the visible single-player webpage per user click."""
        self._notify_user_interacted()
        cands = self.uncached_manual_candidates()
        if not cands:
            self._sync_next_uncached_button()
            self.status_lbl.setText("✅ 本局全员今日均已出分")
            self.status_lbl.setStyleSheet("border: none; background: transparent; color: #5EEAD4; font-size: 11px;")
            return ""
        if self._next_uncached_cursor in cands and len(cands) > 1:
            idx = (cands.index(self._next_uncached_cursor) + 1) % len(cands)
            target = cands[idx]
        else:
            target = cands[0]
        self._next_uncached_cursor = target
        self._open_player_web_detail(target, prefer_aramkit_when_busy=True)
        self._sync_next_uncached_button()
        return target

    def first_uncached_lobby_player(self) -> str:
        """Return the first lobby player without today's cached score (prioritizing self)."""
        cands = self.uncached_manual_candidates()
        return cands[0] if cands else ""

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
                self._apply_chip_badge(rid, self._get_cached_badge("aramhex", rid))
        self._refresh_board_view()
        self._refresh_encounter_banner()

    def set_current_riot_id(self, riot_id: str, *, auto_load_if_visible: bool = True) -> None:
        """Update the locally detected LCU Riot ID."""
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
                self._apply_chip_badge(rid, self._get_cached_badge("aramhex", rid))
        self._refresh_board_view()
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
            self._apply_chip_badge(canonical, self._get_cached_badge("aramhex", canonical))

        rl.addStretch(1)
        self._quick_players_lay.addWidget(row_w)
        return len(valid[:limit])

    def _on_quick_chip_clicked(self, riot_id: str) -> None:
        self._notify_user_interacted()
        self.set_view_mode("web", user_initiated=False)
        self.lookup_riot_id(riot_id, user_initiated=True)

    def set_lobby_players(self, players: list[tuple[str, str]], *, match_key: str = "") -> None:
        """Populate a single flat row of clickable lobby chips and queue background 10-player lookup."""
        self.set_lobby_teams(players, [], match_key=match_key)

    def set_lobby_teams(
        self,
        allies: list[tuple[str, str]],
        enemies: list[tuple[str, str]],
        *,
        match_key: str = "",
    ) -> None:
        """Populate 10-player board + detail chips and auto-start gentle background 1-by-1 AramHex lookup."""
        if not allies and not enemies and self._lobby_order:
            return
        new_match_key = str(match_key or "").strip()
        if new_match_key != self._current_match_key:
            self._next_uncached_cursor = ""
        self._current_match_key = new_match_key
        self._ally_players = list(allies or ())
        self._enemy_players = list(enemies or ())
        if self._current_match_key:
            self._history_store().record_match_encounters(
                self._current_match_key,
                self._ally_players,
                self._enemy_players,
                self_riot_id=self._current_self_riot_id,
                excluded_riot_ids=self._excluded_encounter_ids,
            )
        self._clear_quick_players()
        n1 = self._add_player_chip_row(
            "我方:",
            self._ally_players,
            accent_border="rgba(56, 189, 248, 95)",
            accent_text="#38BDF8",
            limit=5,
        )
        n2 = self._add_player_chip_row(
            "敌方:",
            self._enemy_players,
            accent_border="rgba(251, 113, 133, 95)",
            accent_text="#FB7185",
            limit=5,
        )
        self.quick_players_bar.setVisible((n1 + n2) > 0)
        self._rebuild_board_rows()
        targets = self._batch_target_ids()
        if targets:
            self._batch_fetcher.set_targets(
                targets,
                match_key=self._current_match_key,
                self_riot_id="" if self._auto_enemies_only else self._current_self_riot_id,
                auto_start=True,
            )
        self._refresh_board_view()
        self._refresh_encounter_banner()
        self._sync_slow_scan_button()

    def set_provider(self, provider_key: str, *, load_now: bool = True, emit_prefs: bool = True) -> None:
        norm = normalize_provider_key(provider_key)
        changed = norm != self._provider
        self._provider = norm
        self._refresh_provider_styles()
        for rid in list(self._chip_meta.keys()):
            self._apply_chip_badge(rid, self._get_cached_badge(self._provider, rid))
        self._refresh_encounter_banner()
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
            self.set_view_mode("web", user_initiated=False)
        self.id_edit.setText(canonical)
        if emit_prefs and self._on_prefs_changed is not None:
            self._on_prefs_changed(self._provider, self._active_riot_id)
        self.load_current(force=True)

    def reset_manual_query_flag(self) -> None:
        self._user_manually_queried = False
        self._next_uncached_cursor = ""

    def ensure_loaded(self) -> None:
        """Prepare URL state; lazily instantiates QWebEngineView only when the user is on the web detail view."""
        if not self._loaded_once:
            self.load_current(force=True)
        elif self._view_mode == "web" and self._web_view is None and is_webengine_supported():
            self.load_current(force=True)

    def load_current(self, *, force: bool = False) -> str:
        url = build_rating_url(self._provider, self._active_riot_id)
        if not force and self._loaded_once and url == self._last_loaded_url and (self._view_mode != "web" or self._web_view is not None):
            return url
        self._last_loaded_url = url
        self._loaded_once = True

        spec = _PROVIDER_BY_KEY[self._provider]
        # Keep QWebEngineView completely dormant on the 10-player board tab (zero single-person page flickering!)
        if self._view_mode == "web" and self._ensure_web_view() and self._web_view is not None:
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
            if self._view_mode == "web":
                self.status_lbl.setText("已就绪（外部浏览器兜底）")
        return url

    def reload_current(self) -> None:
        self._notify_user_interacted()
        if self._web_view is not None and self._view_mode == "web":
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
        """Disconnect batch listener and destroy WebEngineView -> WebEnginePage in strict Qt6 order."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._batch_fetcher.remove_listener(self._batch_listener)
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
    """Frameless topmost in-game 10-player hidden MMR scoreboard that finishes querying quietly in background."""

    DEFAULT_W = 780
    DEFAULT_H = 470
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
        batch_fetcher: AramHexBatchFetcher | None = None,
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
            "background-color: rgba(11, 17, 32, 246); "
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

        self.title_lbl = QLabel("◈ 局内十人隐藏分（自动后台查全员）")
        self.title_lbl.setStyleSheet(
            "border: none; background: transparent; color: #F8FAFC; font-size: 12px; font-weight: bold;"
        )
        hdr.addWidget(self.title_lbl)

        self.phase_hint_lbl = QLabel("收起后后台继续查完全员 · 当日同人不重查 · 路人熟人自动标紫")
        self.phase_hint_lbl.setStyleSheet(
            "border: none; background: transparent; color: #94A3B8; font-size: 10px;"
        )
        hdr.addWidget(self.phase_hint_lbl, 1)

        self.close_btn = QPushButton("收起 ×")
        self.close_btn.setFixedHeight(22)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setToolTip("收起窗口（后台会继续查完剩余玩家，随时点右侧「隐藏分」即可重看全员）")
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
            batch_fetcher=batch_fetcher,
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
        self.panel.set_view_mode("board", user_initiated=False)
        if self.isVisible():
            self.hide()

    def hide_for_game_unfocus(self) -> None:
        """Temporarily hide when player Alt-Tabs out of LoL (background 10-player lookup keeps running)."""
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
        w = min(self.DEFAULT_W, max(540, avail.width() - 80))
        h = min(self.DEFAULT_H, max(360, avail.height() - 100))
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
        """Display the 10-player board (or single-player detail if riot_id is given) over the game."""
        if auto_popup and self._dismissed_for_match:
            return
        if phase_hint:
            self.phase_hint_lbl.setText(phase_hint)
        elif auto_popup:
            self.phase_hint_lbl.setText("后台自动逐个查完 10 人 · 收起后继续查询 · 路人熟人自动标紫")
        else:
            self.phase_hint_lbl.setText("十人总览实时更新 · 点右侧「网页」可看单人官方页")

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
            if auto_popup:
                self.panel.set_view_mode("board", user_initiated=False)
            self.panel.ensure_loaded()
            self.panel._refresh_board_view()

        if auto_popup:
            show_no_activate(self, click_through=False)
        else:
            self.show()
            self.raise_()
        apply_capture_exclusion(self, exclude=(not self._allow_screen_recording))

    def maybe_auto_hide_for_combat(self, game_time_s: float) -> bool:
        """Auto-hide once combat begins (~95s) if idle; background 10-player lookup keeps finishing cleanly."""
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
        # Do NOT pause background 10-player lookup when collapsing — let remaining players finish!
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
