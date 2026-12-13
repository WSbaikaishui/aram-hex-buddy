"""Artisan League of Legends V16.23 Hextech custom QPainter widgets (zero software-blur lag, 60fps animations)."""

from __future__ import annotations

from PySide6.QtCore import (
    QEasingCurve,
    QPointF,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
)
from PySide6.QtWidgets import QAbstractButton, QFrame

from hex_helper.ui.theme import display_font, latin_serif_font, load_app_pixmap


def attach_hextech_shadow(widget, **_kwargs) -> None:
    """No-op shim: shadows are now directly hardware-friendly QPainter layered strokes (0ms CPU blur cost)."""
    return None


class _AnimatedHextechButton(QAbstractButton):
    """Base button with smooth 60fps hover glow, press sink, and 45-degree specular light sheen."""

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setText(text)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)

        self._hover_t: float = 0.0
        self._press_t: float = 0.0
        self._sheen_t: float = -0.4

        self._hover_anim = QVariantAnimation(self)
        self._hover_anim.setDuration(165)
        self._hover_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._hover_anim.valueChanged.connect(self._on_hover_val)

        self._sheen_anim = QVariantAnimation(self)
        self._sheen_anim.setDuration(460)
        self._sheen_anim.setEasingCurve(QEasingCurve.Type.OutQuad)
        self._sheen_anim.valueChanged.connect(self._on_sheen_val)

    def _on_hover_val(self, val) -> None:
        self._hover_t = float(val)
        self.update()

    def _on_sheen_val(self, val) -> None:
        self._sheen_t = float(val)
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover_anim.stop()
        self._hover_anim.setStartValue(self._hover_t)
        self._hover_anim.setEndValue(1.0)
        self._hover_anim.start()

        self._sheen_anim.stop()
        self._sheen_anim.setStartValue(-0.35)
        self._sheen_anim.setEndValue(1.35)
        self._sheen_anim.start()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover_anim.stop()
        self._hover_anim.setStartValue(self._hover_t)
        self._hover_anim.setEndValue(0.0)
        self._hover_anim.start()
        self._press_t = 0.0
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_t = 1.0
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._press_t = 0.0
        self.update()
        super().mouseReleaseEvent(event)

    def _draw_sheen(self, p: QPainter, clip_path: QPainterPath, rect: QRectF, tint: QColor) -> None:
        if self._sheen_t <= -0.3 or self._sheen_t >= 1.3:
            return
        p.save()
        p.setClipPath(clip_path)
        cx = rect.left() + rect.width() * self._sheen_t
        band_w = rect.width() * 0.28
        grad = QLinearGradient(cx - band_w, rect.top(), cx + band_w, rect.bottom())
        c_mid = QColor(tint.red(), tint.green(), tint.blue(), int(78 * max(0.35, self._hover_t)))
        c_zero = QColor(tint.red(), tint.green(), tint.blue(), 0)
        grad.setColorAt(0.0, c_zero)
        grad.setColorAt(0.5, c_mid)
        grad.setColorAt(1.0, c_zero)
        p.fillRect(rect, QBrush(grad))
        p.restore()


class HextechPlayButton(_AnimatedHextechButton):
    """Modern dark-glass pill CTA with inset emblem (toggles in-game Edge Drawer)."""

    def __init__(self, text: str = "PLAY", parent=None) -> None:
        super().__init__(text, parent)
        self.setFixedSize(148, 40)
        self._emblem = load_app_pixmap(28)

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.42)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        w, h = float(self.width()), float(self.height())
        t = self._hover_t
        sink = 1.0 if self._press_t > 0.5 else 0.0

        rect = QRectF(1.5, 1.5 + sink * 0.6, w - 3.0, h - 3.0)
        pill = QPainterPath()
        pill.addRoundedRect(rect, 10.0, 10.0)

        if t > 0.02:
            p.setPen(QPen(QColor(45, 212, 191, int(55 * t)), 3.5))
            p.drawPath(pill)

        bg = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.bottom())
        bg.setColorAt(0.0, QColor(int(14 + 6 * t), int(46 + 44 * t), int(64 + 44 * t), 240))
        bg.setColorAt(1.0, QColor(int(10 + 4 * t), int(30 + 34 * t), int(48 + 42 * t), 245))
        p.fillPath(pill, QBrush(bg))

        # Subtle inner top glass highlight
        p.save()
        p.setClipPath(pill)
        p.setPen(QPen(QColor(255, 255, 255, int(24 + 30 * t)), 1.0))
        p.drawLine(QPointF(rect.left() + 8.0, rect.top() + 1.0), QPointF(rect.right() - 8.0, rect.top() + 1.0))
        p.restore()

        self._draw_sheen(p, pill, rect, QColor("#99F6E4"))

        rim = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.bottom())
        rim.setColorAt(0.0, QColor("#5EEAD4" if t > 0.4 else "#2DD4BF"))
        rim.setColorAt(1.0, QColor("#38BDF8" if t > 0.4 else "#0284C7"))
        p.setPen(QPen(QBrush(rim), 1.35))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(pill)

        # Left circular app emblem with subtle cyan ambient halo
        emblem_cx, emblem_cy = 22.0, h * 0.5 + sink * 0.4
        aura = QRadialGradient(QPointF(emblem_cx, emblem_cy), 18.0)
        aura.setColorAt(0.0, QColor(45, 212, 191, int(64 + 55 * t)))
        aura.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(aura))
        p.drawEllipse(QPointF(emblem_cx, emblem_cy), 18.0, 18.0)
        p.drawPixmap(8, int(round((h - 28) * 0.5 + sink * 0.4)), self._emblem)

        font = display_font(11, bold=True, letter_spacing=0.6)
        p.setFont(font)
        text_rect = QRectF(40.0, rect.top(), w - 48.0, rect.height())
        p.setPen(QColor("#FFFFFF") if t > 0.45 else QColor("#F1F5F9"))
        p.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, self.text())
        p.end()


class HextechActionButton(_AnimatedHextechButton):
    """Modern rounded esports-UI button (cyan gradient primary or elevated dark-slate secondary)."""

    def __init__(
        self,
        text: str,
        variant: str = "gold",
        pointed_right: bool = False,
        height: int = 34,
        parent=None,
    ) -> None:
        super().__init__(text, parent)
        self.variant = variant
        self.pointed_right = pointed_right
        self._font_pt: int | None = None
        self.setFixedHeight(height)
        self.setMinimumWidth(max(74, len(text) * 13 + 28))

    def set_scaled_metrics(
        self,
        *,
        height: int,
        min_width: int | None = None,
        font_pt: int | None = None,
    ) -> None:
        """Dynamically rescale button height, minimum width, and label point size for adaptive overlays."""
        self.setFixedHeight(max(18, int(height)))
        if min_width is not None:
            self.setMinimumWidth(max(22, int(min_width)))
        self._font_pt = max(8, int(font_pt)) if font_pt is not None else None
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.42)

        w, h = float(self.width()), float(self.height())
        t = self._hover_t
        sink = 1.0 if self._press_t > 0.5 else 0.0
        is_cyan = self.variant == "cyan"

        rect = QRectF(1.0, 1.0 + sink * 0.5, w - 2.0, h - 2.5)
        radius = min(8.0, max(5.0, rect.height() * 0.26))
        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)

        if t > 0.02 and is_cyan:
            p.setPen(QPen(QColor(45, 212, 191, int(52 * t)), 3.0))
            p.drawPath(path)

        grad = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.bottom())
        if is_cyan:
            grad.setColorAt(0.0, QColor(int(13 + 12 * t), int(148 + 36 * t), int(136 + 34 * t)))
            grad.setColorAt(1.0, QColor(int(8 + 8 * t), int(126 + 36 * t), int(164 + 34 * t)))
        else:
            grad.setColorAt(0.0, QColor(int(26 + 12 * t), int(35 + 16 * t), int(53 + 20 * t), 240))
            grad.setColorAt(1.0, QColor(int(18 + 10 * t), int(25 + 14 * t), int(40 + 18 * t), 245))
        p.fillPath(path, QBrush(grad))

        # Subtle top glass edge
        p.save()
        p.setClipPath(path)
        p.setPen(QPen(QColor(255, 255, 255, int((38 if is_cyan else 18) + 28 * t)), 1.0))
        p.drawLine(QPointF(rect.left() + radius, rect.top() + 0.8), QPointF(rect.right() - radius, rect.top() + 0.8))
        p.restore()

        self._draw_sheen(
            p,
            path,
            rect,
            QColor("#CCFBF1") if is_cyan else QColor("#BAE6FD"),
        )

        if is_cyan:
            b_color = QColor(94, 234, 212, int(155 + 85 * t))
        else:
            b_color = QColor(
                int(148 + (56 - 148) * t),
                int(163 + (189 - 163) * t),
                int(184 + (248 - 184) * t),
                int(58 + 115 * t),
            )
        p.setPen(QPen(b_color, 1.15))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)

        pt = self._font_pt if self._font_pt is not None else (9 if h < 28 else 10)
        font = display_font(pt, bold=True, letter_spacing=0.4)
        p.setFont(font)
        t_rect = QRectF(rect.left() + 6.0, rect.top(), rect.width() - 12.0, rect.height())
        p.setPen(QColor("#FFFFFF") if (is_cyan or t > 0.5) else QColor("#E2E8F0"))
        p.drawText(t_rect, Qt.AlignmentFlag.AlignCenter, self.text())
        p.end()


class HextechNavButton(_AnimatedHextechButton):
    """Modern frosted pill topbar navigation tab with crisp bottom cyan active indicator."""

    def __init__(self, text: str, active: bool = False, parent=None) -> None:
        super().__init__(text, parent)
        self._active = active
        self.setFixedHeight(38)
        self.setMinimumWidth(max(74, len(text) * 14 + 26))

    def set_active(self, active: bool) -> None:
        if self._active != active:
            self._active = active
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.42)
        w, h = float(self.width()), float(self.height())
        rect = QRectF(1.0, 1.0, w - 2.0, h - 2.0)

        if self._active:
            pill = QPainterPath()
            pill.addRoundedRect(rect, 9.0, 9.0)
            p.fillPath(pill, QColor(20, 184, 166, 30))
            p.setPen(QPen(QColor(45, 212, 191, 96), 1.0))
            p.drawPath(pill)

            # Sleek glowing rounded bottom bar
            bar_w = min(w - 22.0, max(22.0, w * 0.42))
            bar_rect = QRectF((w - bar_w) * 0.5, h - 4.0, bar_w, 2.5)
            bar_path = QPainterPath()
            bar_path.addRoundedRect(bar_rect, 1.25, 1.25)
            p.fillPath(bar_path, QColor("#2DD4BF"))
        elif self._hover_t > 0.02:
            pill = QPainterPath()
            pill.addRoundedRect(rect, 9.0, 9.0)
            p.fillPath(pill, QColor(148, 163, 184, int(24 * self._hover_t)))

        font = display_font(11, bold=self._active, letter_spacing=0.4)
        p.setFont(font)
        if self._active:
            fg = QColor("#F8FAFC")
        else:
            r = int(148 + (241 - 148) * self._hover_t)
            g = int(163 + (245 - 163) * self._hover_t)
            b = int(184 + (249 - 184) * self._hover_t)
            fg = QColor(r, g, b)
        p.setPen(fg)
        p.drawText(QRectF(0.0, 0.0, w, h - (1.5 if self._active else 0.0)), Qt.AlignmentFlag.AlignCenter, self.text())
        p.end()


class HextechModeTab(_AnimatedHextechButton):
    """Modern segmented pill mode selector with subtle active dot indicator."""

    def __init__(self, text: str, active: bool = False, parent=None) -> None:
        super().__init__(text, parent)
        self._active = active
        self.setFixedHeight(28)
        self.setMinimumWidth(len(text) * 11 + 30)

    def set_active(self, active: bool) -> None:
        self._active = active
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.42)
        w, h = float(self.width()), float(self.height())
        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        pill = QPainterPath()
        pill.addRoundedRect(rect, 7.0, 7.0)

        if self._active:
            p.fillPath(pill, QColor(14, 165, 233, 30))
            p.setPen(QPen(QColor(45, 212, 191, 130), 1.0))
            p.drawPath(pill)
        elif self._hover_t > 0.02:
            p.fillPath(pill, QColor(148, 163, 184, int(20 * self._hover_t)))
            p.setPen(QPen(QColor(148, 163, 184, int(45 * self._hover_t)), 1.0))
            p.drawPath(pill)

        cx, cy = 12.0, h * 0.5
        p.setPen(Qt.PenStyle.NoPen)
        if self._active:
            p.setBrush(QColor(45, 212, 191, 70))
            p.drawEllipse(QPointF(cx, cy), 5.0, 5.0)
            p.setBrush(QColor("#2DD4BF"))
            p.drawEllipse(QPointF(cx, cy), 2.7, 2.7)
        else:
            p.setBrush(QColor(100, 116, 139, int(150 + 80 * self._hover_t)))
            p.drawEllipse(QPointF(cx, cy), 2.2, 2.2)

        font = display_font(10, bold=self._active, letter_spacing=0.3)
        p.setFont(font)
        fg = QColor("#F8FAFC") if self._active else QColor(
            int(148 + 80 * self._hover_t),
            int(163 + 75 * self._hover_t),
            int(184 + 65 * self._hover_t),
        )
        p.setPen(fg)
        p.drawText(QRectF(22.0, 0.0, w - 28.0, h), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text())
        p.end()


class HextechInteractiveCard(QFrame):
    """Modern dark-slate glass card with 10px rounded corners, crisp hairline border & 60fps hover accent."""

    def __init__(self, accent_color: str = "#2DD4BF", parent=None) -> None:
        super().__init__(parent)
        self._accent = QColor(accent_color)
        self._hover_t = 0.0
        self.setMouseTracking(True)
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(150)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_val)

    def _on_val(self, val) -> None:
        self._hover_t = float(val)
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._anim.stop()
        self._anim.setStartValue(self._hover_t)
        self._anim.setEndValue(1.0)
        self._anim.start()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._anim.stop()
        self._anim.setStartValue(self._hover_t)
        self._anim.setEndValue(0.0)
        self._anim.start()
        super().leaveEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.42)
        w, h = float(self.width()), float(self.height())
        t = self._hover_t

        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        card_path = QPainterPath()
        card_path.addRoundedRect(rect, 10.0, 10.0)

        bg = QLinearGradient(0.0, 0.0, 0.0, h)
        bg.setColorAt(0.0, QColor(int(18 + 7 * t), int(26 + 9 * t), int(43 + 13 * t), 232))
        bg.setColorAt(1.0, QColor(int(13 + 5 * t), int(20 + 7 * t), int(34 + 10 * t), 240))
        p.fillPath(card_path, QBrush(bg))

        # Soft left accent ambient wash on hover
        p.save()
        p.setClipPath(card_path)
        if t > 0.03:
            glow = QLinearGradient(0.0, 0.0, 72.0, 0.0)
            glow.setColorAt(0.0, QColor(self._accent.red(), self._accent.green(), self._accent.blue(), int(36 * t)))
            glow.setColorAt(1.0, QColor(self._accent.red(), self._accent.green(), self._accent.blue(), 0))
            p.fillRect(QRectF(0.0, 0.0, 72.0, h), QBrush(glow))

        # Crisp top subtle glass specular hairline
        p.setPen(QPen(QColor(255, 255, 255, int(14 + 20 * t)), 1.0))
        p.drawLine(QPointF(12.0, 1.0), QPointF(w - 12.0, 1.0))
        p.restore()

        # Subtle modern slate border transitioning gently toward accent on hover
        ar, ag, ab = self._accent.red(), self._accent.green(), self._accent.blue()
        border_c = QColor(
            int(148 + (ar - 148) * 0.65 * t),
            int(163 + (ag - 163) * 0.65 * t),
            int(184 + (ab - 184) * 0.65 * t),
            int(36 + 96 * t),
        )
        p.setPen(QPen(border_c, 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(card_path)

        # Modern inset rounded vertical accent pill on the left
        inset = min(10.0, max(5.0, h * 0.16))
        if h > inset * 2.0 + 4.0:
            pill = QPainterPath()
            pill.addRoundedRect(QRectF(1.5, inset, 3.0, h - inset * 2.0), 1.5, 1.5)
            p.fillPath(pill, QColor(ar, ag, ab, int(185 + 70 * t)))
        p.end()


class HextechShimmerBar(QFrame):
    """Lightweight Hextech cyan-gold accent progress bar (static zero-flush by default for game overlays)."""

    def __init__(
        self,
        height: int = 3,
        accent: str = "#0AC8B9",
        parent=None,
        *,
        animated: bool = False,
    ) -> None:
        super().__init__(parent)
        self._accent = QColor(accent)
        self._phase: float = 0.50
        self._active = False
        self._animated = bool(animated)
        self.setFixedHeight(height)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self._anim = QVariantAnimation(self)
        self._anim.setDuration(1150)
        self._anim.setStartValue(-0.35)
        self._anim.setEndValue(1.35)
        self._anim.setLoopCount(-1)
        self._anim.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._anim.valueChanged.connect(self._on_val)

    def _on_val(self, val) -> None:
        self._phase = float(val)
        self.update()

    def is_active(self) -> bool:
        return self._active

    def set_active(self, active: bool) -> None:
        active = bool(active)
        if self._active == active:
            return
        self._active = active
        if active and self._animated:
            self._anim.start()
        else:
            if self._anim.state() == QVariantAnimation.State.Running:
                self._anim.stop()
            self._phase = 0.50 if active else -0.35
        self.update()

    def hideEvent(self, event) -> None:  # noqa: N802
        if self._anim.state() == QVariantAnimation.State.Running:
            self._anim.stop()
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        if self._active and self._animated and self._anim.state() != QVariantAnimation.State.Running:
            self._anim.start()
        super().showEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802
        if not self._active:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = float(self.width()), float(self.height())
        p.fillRect(QRectF(0.0, 0.0, w, h), QColor(10, 42, 58, 120))
        if not self._animated:
            grad = QLinearGradient(0.0, 0.0, w, 0.0)
            c0 = QColor(self._accent.red(), self._accent.green(), self._accent.blue(), 40)
            c1 = QColor(self._accent.red(), self._accent.green(), self._accent.blue(), 220)
            c2 = QColor(240, 230, 210, 235)
            grad.setColorAt(0.0, c0)
            grad.setColorAt(0.28, c1)
            grad.setColorAt(0.50, c2)
            grad.setColorAt(0.72, c1)
            grad.setColorAt(1.0, c0)
            p.fillRect(QRectF(0.0, 0.0, w, h), QBrush(grad))
            p.end()
            return
        cx = w * self._phase
        band = max(48.0, w * 0.34)
        grad = QLinearGradient(cx - band, 0.0, cx + band, 0.0)
        c0 = QColor(self._accent.red(), self._accent.green(), self._accent.blue(), 0)
        c1 = QColor(self._accent.red(), self._accent.green(), self._accent.blue(), 220)
        c2 = QColor(240, 230, 210, 235)
        grad.setColorAt(0.0, c0)
        grad.setColorAt(0.35, c1)
        grad.setColorAt(0.50, c2)
        grad.setColorAt(0.65, c1)
        grad.setColorAt(1.0, c0)
        p.fillRect(QRectF(0.0, 0.0, w, h), QBrush(grad))
        p.end()


class HextechPulseFrame(QFrame):
    """QFrame capable of firing a crisp low-overhead stepped rim pulse on live state updates."""

    _PULSE_STEPS = (0.65, 0.30, 0.0)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._pulse_t: float = 0.0
        self._pulse_color = QColor("#0AC8B9")
        self._pulse_step_idx: int = 0
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(75)
        self._pulse_timer.timeout.connect(self._on_pulse_step)

    def _on_pulse_step(self) -> None:
        if self._pulse_step_idx >= len(self._PULSE_STEPS):
            self._pulse_timer.stop()
            self._pulse_t = 0.0
            self.update()
            return
        self._pulse_t = self._PULSE_STEPS[self._pulse_step_idx]
        self._pulse_step_idx += 1
        if self._pulse_t <= 0.0:
            self._pulse_timer.stop()
        self.update()

    def trigger_pulse(self, color_hex: str = "#0AC8B9", duration_ms: int = 240) -> None:
        self._pulse_color = QColor(color_hex)
        self._pulse_t = 1.0
        self._pulse_step_idx = 0
        step_ms = max(40, int(max(120, int(duration_ms)) / (len(self._PULSE_STEPS) + 1)))
        self._pulse_timer.setInterval(step_ms)
        self._pulse_timer.start()
        self.update()

    def hideEvent(self, event) -> None:  # noqa: N802
        if self._pulse_timer.isActive():
            self._pulse_timer.stop()
            self._pulse_t = 0.0
        super().hideEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if self._pulse_t <= 0.01:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = float(self.width()), float(self.height())
        t = self._pulse_t
        c = self._pulse_color
        pulse_path = QPainterPath()
        pulse_path.addRoundedRect(QRectF(1.0, 1.0, w - 2.0, h - 2.0), 8.0, 8.0)
        p.fillPath(pulse_path, QColor(c.red(), c.green(), c.blue(), int(38 * t)))
        p.setPen(QPen(QColor(c.red(), c.green(), c.blue(), int(225 * t)), 1.8))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(pulse_path)
        p.end()


class HextechGoldRingIcon(QFrame):
    """Compact item icon ringed by a live gold-readiness progress arc (zero idle 60fps repaints)."""

    def __init__(self, size: int = 34, parent=None) -> None:
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size, size)
        self._pixmap: QPixmap | None = None
        self.progress: float = 0.0
        self.ready: bool = False
        self._fallback: str = "?"
        self._breath_t: float = 0.0
        self._state_sig: tuple[int, float, bool, str] | None = None

        # Retained idle for API compatibility; never runs continuously on translucent overlays
        self._breath_anim = QVariantAnimation(self)
        self._breath_anim.setDuration(1400)
        self._breath_anim.setStartValue(0.0)
        self._breath_anim.setEndValue(1.0)
        self._breath_anim.setLoopCount(-1)
        self._breath_anim.setEasingCurve(QEasingCurve.Type.InOutSine)

    def set_state(
        self,
        pixmap: QPixmap | None,
        progress: float,
        ready: bool,
        fallback_text: str = "?",
    ) -> None:
        clamped = max(0.0, min(1.0, float(progress)))
        is_ready = bool(ready)
        fb = (fallback_text or "?")[:1]
        pm_key = int(pixmap.cacheKey()) if (pixmap is not None and not pixmap.isNull()) else 0
        sig = (pm_key, round(clamped, 2), is_ready, fb)
        self._pixmap = pixmap
        self.progress = clamped
        self.ready = is_ready
        self._fallback = fb
        if sig == self._state_sig:
            return
        self._state_sig = sig
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.42)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        s = float(self._size)
        pad = 3.0
        inner = QRectF(pad, pad, s - pad * 2.0, s - pad * 2.0)

        clip = QPainterPath()
        clip.addEllipse(inner)
        p.save()
        p.setClipPath(clip)
        p.fillRect(inner, QColor("#091428"))
        if self._pixmap is not None and not self._pixmap.isNull():
            p.drawPixmap(inner.toRect(), self._pixmap)
        else:
            p.setPen(QColor("#C8AA6E"))
            p.setFont(display_font(10, bold=True))
            p.drawText(inner, Qt.AlignmentFlag.AlignCenter, self._fallback)
        p.restore()

        ring_rect = QRectF(2.0, 2.0, s - 4.0, s - 4.0)
        p.setPen(QPen(QColor(70, 55, 20, 185), 2.2))
        p.drawEllipse(ring_rect)

        if self.ready:
            # Crisp static emerald highlight ring (zero 60fps DWM layered-window thrash)
            p.setPen(QPen(QColor("#10B981"), 2.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawEllipse(ring_rect)
        elif self.progress > 0.02:
            p.setPen(QPen(QColor("#C89B3C"), 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(ring_rect, 90 * 16, -int(round(self.progress * 360 * 16)))
        p.end()
