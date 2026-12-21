"""One-time Hextech notice bar and v1.5.8 User Agreement constants for legacy telemetry users."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import re
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QWidget

from hex_helper.ui.hextech_widgets import HextechActionButton
from hex_helper.ui.theme import body_font

if TYPE_CHECKING:
    from hex_helper.config import AppConfig

USER_AGREEMENT_VERSION = "v1.5.8-202612"
LEGACY_TELEMETRY_NOTICE_ID = "telemetry_flywheel_notice_v158"

USER_AGREEMENT_FALLBACK = (
    "HexHelper 用户服务协议（v1.5.8-202612）\n\n"
    "1. 默认只读，亲友版可选通过 LCU 接受匹配和写入商店装备方案，不注入内存或修改封包，与 Riot 及腾讯无官方关联。\n"
    "2. 匿名数据改进：仅海克斯大乱斗（2400/2401/2402）满 300 秒正常对局汇总脱敏英雄、海克斯、终局出装与购买顺序、"
    "基础战斗表现（KDA、伤害与经济）、对局模式（常规或首棱彩）、脱敏对局强度先验摘要与胜负统计，零明文 PII，设置可随时关闭。\n"
    "3. 主动反馈边界：不在后台静默回传本地日志文件或电脑桌面截屏，仅主动提交问题反馈时附带必要诊断信息。\n"
    "4. 计费与风控：本地查表与基础推荐永久免费，云端 AI 消耗账户积分，严禁脚本刷号或恶意探测。\n"
    "5. 免责声明：推荐路线与海斗分均为统计模型参考，不构成胜率担保。"
)

_AGREEMENT_VER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-_+].*)?$", re.IGNORECASE)


def _is_agreement_version_current(terms_version: str) -> bool:
    """Return True if the accepted terms version is v1.5.8-202612 or newer."""
    clean = str(terms_version or "").strip()
    if not clean:
        return False
    if clean == USER_AGREEMENT_VERSION:
        return True
    parsed = _AGREEMENT_VER_RE.match(clean)
    target = _AGREEMENT_VER_RE.match(USER_AGREEMENT_VERSION)
    if parsed and target:
        cur_tuple = (int(parsed.group(1)), int(parsed.group(2)), int(parsed.group(3)))
        tgt_tuple = (int(target.group(1)), int(target.group(2)), int(target.group(3)))
        return cur_tuple >= tgt_tuple
    return False


def should_show_legacy_telemetry_notice(
    cfg: AppConfig | Any,
    wallet: Mapping[str, Any] | None = None,
) -> bool:
    """Decide whether the one-time v1.5.8 telemetry upgrade notice should be displayed."""
    if cfg is None:
        return False
    if not bool(getattr(cfg, "telemetry_enabled", True)):
        return False

    ack_raw = getattr(cfg, "acknowledged_notices", None) or ()
    acknowledged = {str(item).strip() for item in ack_raw if str(item).strip()}
    if LEGACY_TELEMETRY_NOTICE_ID in acknowledged:
        return False

    if isinstance(wallet, Mapping):
        terms_ver = str(wallet.get("terms_version") or "").strip()
        if _is_agreement_version_current(terms_ver):
            return False

    return True


class LegacyTelemetryNoticeBar(QFrame):
    """Dismissible LOL Hextech notice strip informing legacy users of v1.5.8 telemetry scope."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        on_open_agreement: Callable[[], None] | None = None,
        on_opt_out: Callable[[], None] | None = None,
        on_acknowledge: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_open_agreement = on_open_agreement
        self._on_opt_out = on_opt_out
        self._on_acknowledge = on_acknowledge

        self.setObjectName("LegacyTelemetryNoticeBar")
        self.setMinimumHeight(34)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.setStyleSheet(
            "QFrame#LegacyTelemetryNoticeBar {"
            " background-color: rgba(6, 26, 40, 224);"
            " border: 1px solid rgba(10, 200, 185, 145);"
            " border-top: 1px solid #0AC8B9;"
            " border-left: 3px solid #C8AA6E;"
            " border-radius: 2px;"
            "}"
        )

        row = QHBoxLayout(self)
        row.setContentsMargins(10, 5, 10, 5)
        row.setSpacing(8)

        self.notice_lbl = QLabel(
            "◈ 赛后统计升级（v1.5.8）：对局结算后仅汇总脱敏英雄、海克斯、终局出装、"
            "战斗表现、对局模式与强度先验（零明文 PII），可查看协议或一键关闭。",
            self,
        )
        self.notice_lbl.setWordWrap(True)
        self.notice_lbl.setFont(body_font(9, bold=True))
        self.notice_lbl.setMinimumWidth(180)
        self.notice_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.notice_lbl.setStyleSheet(
            "QLabel { border: none; background: transparent; color: #E2D9C5; font-size: 11px; font-weight: bold; }"
        )

        self.agree_btn = HextechActionButton("《用户协议》", variant="gold", height=26, parent=self)
        self.agree_btn.setToolTip("查看完整《用户服务协议》")
        self.agree_btn.clicked.connect(self._handle_agree)

        self.opt_out_btn = HextechActionButton("一键关闭上报", variant="gold", height=26, parent=self)
        self.opt_out_btn.setToolTip("立即关闭赛后匿名对局数据改进上报")
        self.opt_out_btn.clicked.connect(self._handle_opt_out)

        self.ack_btn = HextechActionButton("知道了", variant="cyan", height=26, parent=self)
        self.ack_btn.setToolTip("确认知悉本次说明并关闭此提示条")
        self.ack_btn.clicked.connect(self._handle_acknowledge)

        row.addWidget(self.notice_lbl, 1)
        row.addWidget(self.agree_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.opt_out_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.ack_btn, 0, Qt.AlignmentFlag.AlignVCenter)

    def _handle_agree(self) -> None:
        if self._on_open_agreement is not None:
            self._on_open_agreement()

    def _handle_opt_out(self) -> None:
        self.hide()
        if self._on_opt_out is not None:
            self._on_opt_out()

    def _handle_acknowledge(self) -> None:
        self.hide()
        if self._on_acknowledge is not None:
            self._on_acknowledge()
