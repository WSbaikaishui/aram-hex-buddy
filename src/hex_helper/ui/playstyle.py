"""Compact, non-activating playstyle choices shared by lookup and champion select."""
from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from hex_helper.data.playstyle_stats import MIN_GROUP_GAMES, BuildSample, CardComparison, Outcomes
from hex_helper.data.store import DataStore
from hex_helper.scoring.matchup_optimizer import HeroBuildTemplate


def playstyle_buttons(
    store: DataStore,
    templates: Sequence[HeroBuildTemplate],
    active: str,
    on_select: Callable[[str], None],
    *,
    compact: bool = False,
    hero_id: str = "",
) -> QWidget:
    row = QWidget()
    row.setStyleSheet("background: transparent; border: none;")
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(4 if compact else 7)
    label = QLabel("本局" if compact else "我想玩")
    label.setStyleSheet("color: #ADBDCD; font-weight: bold; font-size: 11px;")
    layout.addWidget(label)
    choices = [("", "自动", "根据已选海克斯和已购装备自动调整")]
    for t in templates:
        core = " → ".join(store.display_item_name(i) for i in t.items)
        stat = f"核心出装 {t.win_rate:.1%} · {t.games:,} 场" if t.games and t.win_rate is not None else "玩法预设"
        if hero_id:
            local = store.get_build_sample(hero_id, t.items, t.required_augment_id)
            if local.total.games:
                stat += f"\n本机同套 · {outcome_text(local.total)}"
        choices.append((t.choice_id, t.label, f"{t.label} · {stat}\n{core}"))
    for key, title, tip in choices:
        short = title.split("(")[0] if compact else title
        btn = QPushButton(short)
        btn.setObjectName("playstyle_" + (key or "auto"))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn.setFixedHeight(22 if compact else 27)
        btn.setToolTip(tip + ("\n只影响本局的海克斯和出装" if compact else "\n点选预览，收藏后下次自动使用"))
        btn.setCheckable(True)
        btn.setChecked(active == key)
        btn.setStyleSheet(
            "QPushButton {color:#B9C8D5; background:rgba(26,42,60,185);"
            "border:1px solid rgba(125,155,184,55); border-radius:5px;"
            f"padding:0 {5 if compact else 9}px; font-size:{10 if compact else 12}px;}}"
            "QPushButton:hover {color:#ECFDFB; border-color:#4B928F;}"
            "QPushButton:checked {color:#A2F8E7; background:rgba(12,139,132,60);"
            "border-color:#27998E; font-weight:bold;}"
        )
        btn.clicked.connect(lambda _=False, p=key: on_select(p))
        layout.addWidget(btn)
    layout.addStretch(1)
    return row


def outcome_text(result: Outcomes) -> str:
    if not result.games:
        return "—"
    value = f"{result.wins:,} 胜 / {result.games:,} 场"
    return f"{result.rate:.1%} · {value}" if result.games >= MIN_GROUP_GAMES else value


def difference_text(comparison: CardComparison) -> str:
    diff = comparison.difference
    if diff is None:
        return "样本不足"
    return f"{diff * 100:+.1f} 个百分点"


def comparison_tip(comparison: CardComparison) -> str:
    return (f"本机同套 · 持有 {outcome_text(comparison.held)}\n"
            f"同套未持有 {outcome_text(comparison.absent)}\n"
            f"胜率差 {difference_text(comparison)}")


def _sample_table(store: DataStore, sample: BuildSample) -> QTableWidget:
    rows = sorted(sample.cards.items(), key=lambda pair: (-pair[1].games, pair[0]))
    table = QTableWidget(len(rows), 4)
    table.setObjectName("playstyle_history_table")
    table.setHorizontalHeaderLabels(["海克斯", "持有", "未持有", "胜率差"])
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    table.setWordWrap(False)
    table.setShowGrid(False)
    table.setAlternatingRowColors(True)
    table.verticalHeader().hide()
    table.verticalHeader().setMinimumSectionSize(22)
    table.verticalHeader().setDefaultSectionSize(26)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    table.horizontalHeader().setFixedHeight(26)
    table.setFixedHeight(28 + 26 * min(6, len(rows)))
    table.setStyleSheet(
        "QTableWidget {background:#101D2D; alternate-background-color:#132337;"
        "color:#D6E5F0; border:none; font-size:11px;}"
        "QHeaderView::section {background:#192C3E; color:#9EB7CA; border:none; font-size:11px;}"
    )
    for row, (aid, _) in enumerate(rows):
        aug = store.get_augment(aid)
        name = store.display_augment_name(aid, aug.name) if aug else f"库外海克斯 #{aid}"
        comparison = sample.compare(aid)
        values = (name, outcome_text(comparison.held), outcome_text(comparison.absent),
                  difference_text(comparison))
        for col, value in enumerate(values):
            cell = QTableWidgetItem(value)
            cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            cell.setToolTip(name + "\n" + comparison_tip(comparison))
            if col == 3:
                color = "#93A9BB"
                if comparison.score_shift:
                    color = "#8ADCCD" if comparison.score_shift > 0 else "#F1A396"
                cell.setForeground(QColor(color))
            table.setItem(row, col, cell)
    return table


def build_history_panel(
    store: DataStore, sample: BuildSample, *, expanded: bool, on_expand: Callable[[bool], None],
    required_id: str = "", all_ranks: bool = True,
) -> QWidget:
    """Keep only one line visible until the player explicitly requests a breakdown."""
    panel = QWidget()
    panel.setMinimumWidth(0)
    layout = QVBoxLayout(panel)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(5)
    n = sample.total.games
    summary = f"本机同套 · {outcome_text(sample.total)}" if n else "本机同套 · 暂无记录"
    if not n:
        note = "赛后自动积累，当前按英雄统计和玩法规则推荐"
    elif not all_ranks:
        note = "本机不限分段，仅供查看"
    elif not any(sample.compare(a).difference is not None for a in sample.cards):
        note = "样本不足，不影响推荐"
    elif not any(sample.compare(a).score_shift for a in sample.cards):
        note = "差异较小，不影响推荐"
    else:
        note = "仅微调接近的选项"
    btn = QPushButton()
    btn.setObjectName("playstyle_history_summary")
    btn.setFixedHeight(28)
    btn.setCursor(Qt.CursorShape.PointingHandCursor if n else Qt.CursorShape.ArrowCursor)
    btn.setCheckable(bool(n))
    btn.setEnabled(bool(n))
    btn.setStyleSheet(
        "QPushButton {background:rgba(33,71,84,115); color:#ACDFD9; border:none;"
        "border-radius:5px; text-align:left; padding:0 9px; font-size:11px;}"
        "QPushButton:hover {background:#19384A; color:#D5F6F0;}"
        "QPushButton:disabled {background:rgba(34,51,69,105); color:#9AAFC0;}"
    )
    layout.addWidget(btn)
    context = "本机及导入记录，不限分段。同版本、同模式、同英雄，结算时同时持有上方前三件核心装，不限顺序。"
    if required_id:
        aug = store.get_augment(required_id)
        context += f"还须持有「{aug.name if aug else required_id}」。"
    context += "每张卡单独比较，同一场可出现在多行。"
    if not n:
        context += "也可在「十人隐藏分」导入亲友的对局拼图。"
    btn.setToolTip(context)
    content = QWidget()
    content_layout = QVBoxLayout(content)
    content_layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(content)

    def show_rows(opened: bool) -> None:
        label = ("收起明细  ▴" if opened else "查看明细  ▾") if n else ""
        btn.setText(f"{summary}     {note}     {label}")
        if opened and not content_layout.count():
            content_layout.addWidget(_sample_table(store, sample))
            hint = QLabel(context + f"两组各满 {MIN_GROUP_GAMES} 场后显示胜率差，差异不代表因果。")
            hint.setWordWrap(True)
            hint.setStyleSheet("color:#93A9BB; font-size:10px; border:none;")
            hint.setToolTip("仅全体分段采用本机修正。持有与未持有两组的 95% Wilson 区间分离时，"
                            "单卡评分最多调整 2 分。互斥、末轮折价等优先。")
            content_layout.addWidget(hint)
        content.setVisible(opened)

    btn.setChecked(bool(n and expanded))
    show_rows(btn.isChecked())
    btn.toggled.connect(show_rows)
    btn.toggled.connect(on_expand)
    return panel
