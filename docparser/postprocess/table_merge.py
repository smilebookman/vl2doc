"""跨页表格合并的规则模块。

本模块改编自以下上游实现，并做了 HTML/DOM 接口适配和项目内调整：

- MinerU 3.4.4 `mineru/utils/table_merge.py`、`mineru/utils/table_continuation.py`
  Copyright (c) Opendatalab. All rights reserved.
  许可证：MinerU Open Source License（基于 Apache-2.0 并带附加条款），
  全文见 `licenses/MinerU-LICENSE.md` 与 `licenses/Apache-2.0.txt`；
- DocVortex 0.9.0 `src/docvortex/content/table/` 下的表格模型、HTML 扫描和合并规则
  Copyright (c) 2026 DocVortex contributors.
  许可证：MIT，全文见 `licenses/DocVortex-LICENSE.md`。

上游代码的版权和许可证继续适用于相应部分；本项目的修改按根目录 `LICENSE` 分发。
完整说明见 README 的“许可证与第三方组件”章节。本模块不引入 MinerU/DocVortex 的运行时依赖。
"""

from __future__ import annotations

import importlib
import logging
import math
import re
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from bs4 import BeautifulSoup, Tag

logger = logging.getLogger(__name__)

MAX_HEADER_ROWS = 5

CONTINUATION_MARKERS = (
    "(续)",
    "(续表)",
    "(续上表)",
    "(continued)",
    "(cont.)",
    "(cont’d)",
    "(…continued)",
    "continued",
    "续表",
)

_CONTINUATION_CJK_MARKERS = ("续表", "续上表")
_NORMALIZED_MARKERS = tuple(
    "".join(chr(ord(char) - 0xFEE0) if 0xFF01 <= ord(char) <= 0xFF5E else char for char in marker)
    .lower()
    .replace("’", "'")
    for marker in CONTINUATION_MARKERS
)
_WIDTH_TOLERANCE = 0.10
_NUMERIC_RE = re.compile(r"^[¥￥$€£]?\s*[-+]?\d[\d,.\s]*%?$")
_MAX_SPAN = 100


@dataclass(frozen=True)
class RowMetrics:
    """单行的有效列数、实际列数和视觉列数。"""

    row_idx: int
    effective_cols: int
    actual_cols: int
    visual_cols: int


@dataclass(frozen=True)
class RowSignature:
    """表头检测使用的行结构与文本签名。"""

    effective_cols: int
    colspans: tuple[int, ...]
    rowspans: tuple[int, ...]
    normalized_texts: tuple[str, ...]
    display_texts: tuple[str, ...]

    @property
    def cell_count(self) -> int:
        """显式单元格数量。"""

        return len(self.colspans)


@dataclass
class TableMergeState:
    """一张表格的 DOM 与行列结构快照。"""

    soup: BeautifulSoup
    table: Tag
    tbody: Tag | None
    rows: list[Tag]
    total_cols: int
    front_header_info: list[RowSignature]
    front_first_data_row_metrics: dict[int, RowMetrics]
    last_data_row_metrics: RowMetrics | None
    row_effective_cols: list[int]
    tail_occupied: dict[int, set[int]]
    row_metrics: list[RowMetrics] = field(default_factory=list)
    initial_occupied: dict[int, set[int]] = field(default_factory=dict)


@dataclass
class _RowScanResult:
    row_effective_cols: list[int]
    row_metrics: list[RowMetrics]
    total_cols: int
    last_nonempty_row_metrics: RowMetrics | None
    tail_occupied: dict[int, set[int]]


def _full_to_half(text: str) -> str:
    """全角 ASCII 字母、数字和标点转半角。"""

    return "".join(
        chr(ord(char) - 0xFEE0) if 0xFF01 <= ord(char) <= 0xFF5E else char for char in text
    )


def _matches_end_marker(text: str, marker: str) -> bool:
    """判断续表后缀；英文词标记按词边界避免 discontinued 误命中。"""

    if not text.endswith(marker):
        return False
    if marker[:1].isalnum():
        start = len(text) - len(marker)
        return start == 0 or not text[start - 1].isalnum()
    return True


def is_continuation_text(text: str) -> bool:
    """判断文本是否表达续表语义。"""

    if text is None:
        return False
    normalized = _full_to_half(str(text).strip()).lower().replace("’", "'")
    if not normalized:
        return False

    if any(_matches_end_marker(normalized, marker) for marker in _NORMALIZED_MARKERS):
        return True
    # 括号标记可以内联出现，例如 "Table 2 (continued) notes"。
    if any(marker.startswith("(") and marker in normalized for marker in _NORMALIZED_MARKERS):
        return True
    # 中文续表标记常见于 caption 开头或结尾，例如 "续表 表2" / "表2 续上表"。
    return any(
        normalized.startswith(marker) or normalized.endswith(marker)
        for marker in _CONTINUATION_CJK_MARKERS
    )


def _span(cell: Tag, attr: str) -> int:
    """读取 colspan/rowspan；非法值按解析失败处理。"""

    raw = cell.get(attr)
    if raw is None:
        return 1
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else "1"
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"非法 {attr}: {raw!r}") from exc
    if value < 1 or value > _MAX_SPAN:
        raise ValueError(f"非法 {attr}: {raw!r}")
    return value


def _colspan(cell: Tag) -> int:
    return _span(cell, "colspan")


def _rowspan(cell: Tag) -> int:
    return _span(cell, "rowspan")


def _normalize_cell_text(cell: Tag) -> str:
    """表头匹配使用的半角无空白文本。"""

    return "".join(_full_to_half(cell.get_text()).split())


def _display_cell_text(cell: Tag) -> str:
    """保留内部空白的半角展示文本。"""

    return _full_to_half(cell.get_text().strip())


def _scan_rows(
    rows: Sequence[Tag],
    initial_occupied: dict[int, set[int]] | None = None,
    start_row_idx: int = 0,
) -> _RowScanResult:
    """扫描行并记录有效列、实际列、显式单元格数和跨行占位。

    ``initial_occupied`` 用相对首行的偏移记录从上一页延续来的 rowspan
    占位；返回值中的 ``tail_occupied`` 使用相对表格末尾的偏移，便于传给
    下一张表。
    """

    occupied: dict[int, dict[int, bool]] = {}
    max_cols = 0

    for row_offset, cols in (initial_occupied or {}).items():
        if not isinstance(row_offset, int) or row_offset < 0:
            continue
        valid_cols = {col for col in cols if isinstance(col, int) and col >= 0}
        if not valid_cols:
            continue
        occupied[row_offset] = dict.fromkeys(valid_cols, True)
        max_cols = max(max_cols, max(valid_cols) + 1)

    row_effective_cols: list[int] = []
    row_metrics: list[RowMetrics] = []
    last_nonempty_row_metrics: RowMetrics | None = None

    for local_idx, row in enumerate(rows):
        occupied_row = occupied.setdefault(local_idx, {})
        col_idx = 0
        cells = row.find_all(["td", "th"])
        actual_cols = 0

        for cell in cells:
            while col_idx in occupied_row:
                col_idx += 1

            colspan = _colspan(cell)
            rowspan = _rowspan(cell)
            actual_cols += colspan

            for row_offset in range(rowspan):
                occupied_target = occupied.setdefault(local_idx + row_offset, {})
                for col in range(col_idx, col_idx + colspan):
                    occupied_target[col] = True

            col_idx += colspan
            max_cols = max(max_cols, col_idx)

        effective_cols = max(occupied_row) + 1 if occupied_row else 0
        row_effective_cols.append(effective_cols)
        max_cols = max(max_cols, effective_cols)

        metrics = RowMetrics(
            row_idx=start_row_idx + local_idx,
            effective_cols=effective_cols,
            actual_cols=actual_cols,
            visual_cols=len(cells),
        )
        row_metrics.append(metrics)
        if cells:
            last_nonempty_row_metrics = metrics

    tail_occupied = {
        row_idx - len(rows): set(cols)
        for row_idx, cols in occupied.items()
        if row_idx >= len(rows) and cols
    }

    return _RowScanResult(
        row_effective_cols=row_effective_cols,
        row_metrics=row_metrics,
        total_cols=max_cols,
        last_nonempty_row_metrics=last_nonempty_row_metrics,
        tail_occupied=tail_occupied,
    )


def _build_row_signature(row: Tag, effective_cols: int) -> RowSignature:
    cells = row.find_all(["td", "th"])
    return RowSignature(
        effective_cols=effective_cols,
        colspans=tuple(_colspan(cell) for cell in cells),
        rowspans=tuple(_rowspan(cell) for cell in cells),
        normalized_texts=tuple(_normalize_cell_text(cell) for cell in cells),
        display_texts=tuple(_display_cell_text(cell) for cell in cells),
    )


def _build_front_cache(
    rows: Sequence[Tag], max_header_rows: int = MAX_HEADER_ROWS
) -> tuple[list[RowSignature], dict[int, RowMetrics]]:
    """缓存表头签名与首批数据行指标（不套用上一页占位）。"""

    front_limit = min(len(rows), max_header_rows + 1)
    front_rows = list(rows[:front_limit])
    front_scan = _scan_rows(front_rows)
    front_header_info = [
        _build_row_signature(front_rows[idx], front_scan.row_effective_cols[idx])
        for idx in range(min(len(front_rows), max_header_rows))
    ]
    return front_header_info, dict(enumerate(front_scan.row_metrics))


def build_table_state(
    html: str,
    *,
    initial_occupied: dict[int, set[int]] | None = None,
) -> TableMergeState | None:
    """解析 HTML 中的第一个表格并构建结构状态。"""

    if not isinstance(html, str) or not html.strip():
        return None
    try:
        soup = BeautifulSoup(html, "html.parser")
        table = soup.find("table")
        if table is None:
            return None
        rows = table.find_all("tr")
        if not rows:
            return None

        occupied: dict[int, set[int]] = {}
        for row_offset, cols in (initial_occupied or {}).items():
            if not isinstance(row_offset, int) or row_offset < 0:
                continue
            valid_cols = {col for col in cols if isinstance(col, int) and col >= 0}
            if valid_cols:
                occupied[row_offset] = valid_cols

        scan = _scan_rows(rows, initial_occupied=occupied)
        if scan.total_cols <= 0 or scan.last_nonempty_row_metrics is None:
            return None
        front_header_info, front_first_data_row_metrics = _build_front_cache(rows)

        return TableMergeState(
            soup=soup,
            table=table,
            tbody=table.find("tbody"),
            rows=list(rows),
            total_cols=scan.total_cols,
            front_header_info=front_header_info,
            front_first_data_row_metrics=front_first_data_row_metrics,
            last_data_row_metrics=scan.last_nonempty_row_metrics,
            row_effective_cols=scan.row_effective_cols,
            tail_occupied=scan.tail_occupied,
            row_metrics=scan.row_metrics,
            initial_occupied={key: set(value) for key, value in occupied.items()},
        )
    except Exception:
        logger.debug("解析表格失败", exc_info=True)
        return None


def _refresh_table_state_metrics(state: TableMergeState) -> None:
    """DOM 调整后刷新行列指标。"""

    scan = _scan_rows(state.rows)
    state.row_effective_cols = scan.row_effective_cols
    state.row_metrics = scan.row_metrics
    state.total_cols = scan.total_cols
    state.last_data_row_metrics = scan.last_nonempty_row_metrics
    state.tail_occupied = scan.tail_occupied
    (
        state.front_header_info,
        state.front_first_data_row_metrics,
    ) = _build_front_cache(state.rows)
    state.initial_occupied = {}


def _scan_row_visual_sources(
    rows: Sequence[Tag],
    target_row_index: int,
    initial_occupied: dict[int, set[int]] | None = None,
) -> tuple[dict[int, tuple[int, int]], int]:
    """记录目标行每个视觉列的来源单元格，供渲染段计算使用。"""

    if target_row_index < 0:
        target_row_index += len(rows)
    if target_row_index < 0 or target_row_index >= len(rows):
        return {}, 0

    occupied: dict[int, dict[int, tuple[int, int]]] = {}
    total_cols = 0
    for row_offset, cols in (initial_occupied or {}).items():
        if not cols:
            continue
        occupied[row_offset] = {col: (-1, col) for col in cols}
        total_cols = max(total_cols, max(cols) + 1)

    for row_idx in range(target_row_index + 1):
        occupied_row = occupied.setdefault(row_idx, {})
        col_idx = 0
        cells = rows[row_idx].find_all(["td", "th"])
        for cell_idx, cell in enumerate(cells):
            while col_idx in occupied_row:
                col_idx += 1
            colspan = _colspan(cell)
            rowspan = _rowspan(cell)
            source_marker = (row_idx, cell_idx)
            for row_offset in range(rowspan):
                occupied_target = occupied.setdefault(row_idx + row_offset, {})
                for col in range(col_idx, col_idx + colspan):
                    occupied_target[col] = source_marker
            col_idx += colspan
            total_cols = max(total_cols, col_idx)

    return occupied.get(target_row_index, {}), total_cols


def build_visual_col_mapping(
    rows: Sequence[Tag],
    target_row_index: int,
    initial_occupied: dict[int, set[int]] | None = None,
) -> list[int]:
    """返回目标行每个显式单元格的起始视觉列。"""

    if target_row_index < 0:
        target_row_index += len(rows)
    if target_row_index < 0 or target_row_index >= len(rows):
        return []

    target_occupied, _ = _scan_row_visual_sources(
        rows, target_row_index, initial_occupied=initial_occupied
    )
    col_idx = 0
    mapping: list[int] = []
    for cell in rows[target_row_index].find_all(["td", "th"]):
        while col_idx in target_occupied and target_occupied[col_idx][0] < target_row_index:
            col_idx += 1
        mapping.append(col_idx)
        col_idx += _colspan(cell)
    return mapping


def calculate_row_rendered_segments(
    rows: Sequence[Tag],
    target_row_index: int,
    initial_occupied: dict[int, set[int]] | None = None,
) -> int:
    """计算目标行渲染后的单元格段数（colspan 只算一段，rowspan 继承也计段）。"""

    target_occupied, total_cols = _scan_row_visual_sources(
        rows, target_row_index, initial_occupied=initial_occupied
    )
    if total_cols == 0:
        return 0

    segment_count = 0
    previous_marker: tuple[int, int] | None = None
    for col_idx in range(total_cols):
        marker = target_occupied.get(col_idx)
        if marker is None:
            previous_marker = None
            continue
        if marker != previous_marker:
            segment_count += 1
            previous_marker = marker
    return segment_count


def calculate_visual_columns(row: Tag) -> int:
    """显式 td/th 单元格数量。"""

    return len(row.find_all(["td", "th"]))


def calculate_row_columns(row: Tag) -> int:
    """colspan 之和（实际列数）。"""

    return sum(_colspan(cell) for cell in row.find_all(["td", "th"]))


def detect_table_headers(
    prev: TableMergeState,
    curr: TableMergeState,
    max_header_rows: int = MAX_HEADER_ROWS,
) -> tuple[int, bool]:
    """检测两表开头连续匹配的重复表头行数。"""

    prev_rows = prev.front_header_info[:max_header_rows]
    curr_rows = curr.front_header_info[:max_header_rows]
    limit = min(len(prev_rows), len(curr_rows), max_header_rows)

    matched = 0
    for row_idx in range(limit):
        row1 = prev_rows[row_idx]
        row2 = curr_rows[row_idx]
        strict_match = (
            row1.cell_count == row2.cell_count
            and row1.effective_cols == row2.effective_cols
            and row1.colspans == row2.colspans
            and row1.rowspans == row2.rowspans
            and row1.normalized_texts == row2.normalized_texts
        )
        if strict_match:
            matched += 1
        else:
            break
    if matched > 0:
        return matched, True

    # 严格签名未命中时，按“规范化文本 + 渲染段数”做视觉降级匹配。
    for row_idx in range(limit):
        row1 = prev_rows[row_idx]
        row2 = curr_rows[row_idx]
        if row1.normalized_texts == row2.normalized_texts and calculate_row_rendered_segments(
            prev.rows, row_idx
        ) == calculate_row_rendered_segments(curr.rows, row_idx):
            matched += 1
        else:
            break
    return matched, matched > 0


def _expand_header_count_by_rowspan(rows: Sequence[Tag], header_count: int) -> int:
    """按表头 rowspan 覆盖范围扩展需要跳过的行数。"""

    if header_count <= 0 or not rows:
        return max(header_count, 0)
    expanded = min(header_count, len(rows))
    row_idx = 0
    while row_idx < expanded:
        for cell in rows[row_idx].find_all(["td", "th"]):
            rowspan = _rowspan(cell)
            if rowspan > 1:
                expanded = min(max(expanded, row_idx + rowspan), len(rows))
        row_idx += 1
    return expanded


def _metrics_at_row(state: TableMergeState, row_idx: int) -> RowMetrics | None:
    if row_idx < 0 or row_idx >= len(state.rows):
        return None
    cached = state.front_first_data_row_metrics.get(row_idx)
    if cached is not None:
        return cached
    scan = _scan_rows(state.rows[: row_idx + 1])
    if row_idx >= len(scan.row_metrics):
        return None
    return scan.row_metrics[row_idx]


def check_rows_match(
    prev: TableMergeState,
    curr: TableMergeState,
    header_count: int | None = None,
) -> bool:
    """比较前表最后数据行与后表跳过表头后的第一数据行。"""

    if prev.last_data_row_metrics is None:
        return False
    if header_count is None:
        header_count, _ = detect_table_headers(prev, curr)
        header_count = _expand_header_count_by_rowspan(curr.rows, header_count)

    first_data_metrics = _metrics_at_row(curr, header_count)
    if first_data_metrics is None:
        return False

    last_metrics = prev.last_data_row_metrics
    return (
        last_metrics.effective_cols == first_data_metrics.effective_cols
        or last_metrics.actual_cols == first_data_metrics.actual_cols
        or calculate_row_rendered_segments(prev.rows, last_metrics.row_idx)
        == calculate_row_rendered_segments(curr.rows, first_data_metrics.row_idx)
    )


def _bbox_width(bbox: Any) -> float | None:
    """读取 bbox 宽度；非法 bbox 返回 None。"""

    value = bbox
    if not isinstance(value, (list, tuple)) and hasattr(value, "bbox"):
        value = value.bbox
    if isinstance(value, (list, tuple)) and len(value) == 4:
        coords = list(value)
    elif (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and all(isinstance(point, (list, tuple)) and len(point) >= 2 for point in value)
    ):
        coords = [value[0][0], value[0][1], value[1][0], value[1][1]]
    else:
        return None
    if any(isinstance(coord, bool) or not isinstance(coord, (int, float)) for coord in coords):
        return None
    x0, y0, x1, y1 = (float(coord) for coord in coords)
    if not all(math.isfinite(coord) for coord in (x0, y0, x1, y1)):
        return None
    width = x1 - x0
    if width <= 0:
        return None
    return width


def _looks_like_header(row: Tag) -> bool:
    """首行是否像表头：至少 2 个非空单元格且数值单元格占比 < 50%。"""

    texts = [
        text for text in (_normalize_cell_text(cell) for cell in row.find_all(["td", "th"])) if text
    ]
    if len(texts) < 2:
        return False
    numeric = sum(1 for text in texts if _NUMERIC_RE.match(text))
    return numeric / len(texts) < 0.5


def _first_row_text(row: Tag) -> str:
    return "|".join(_normalize_cell_text(cell) for cell in row.find_all(["td", "th"]))


def can_merge_tables(
    prev: TableMergeState,
    curr: TableMergeState,
    *,
    prev_bbox: Any = None,
    curr_bbox: Any = None,
    prev_caption_texts: Sequence[str] = (),
    curr_caption_texts: Sequence[str] = (),
    prev_footnote_count: int = 0,
    reject_header_like_first_row: bool = False,
) -> bool:
    """根据 caption/footnote、宽度和行列结构判断两表是否可合并。"""

    del prev_caption_texts  # 前表 caption 不参与跨页合并判定，保留接口对称性。
    try:
        captions = [
            str(text) for text in curr_caption_texts if text is not None and str(text).strip()
        ]
        if captions:
            if not any(is_continuation_text(text) for text in captions):
                return False
            if prev_footnote_count > 1:
                return False
        elif prev_footnote_count > 0:
            return False

        if prev_bbox is not None and curr_bbox is not None:
            prev_width = _bbox_width(prev_bbox)
            curr_width = _bbox_width(curr_bbox)
            if prev_width is None or curr_width is None:
                return False
            if abs(prev_width - curr_width) / min(prev_width, curr_width) >= _WIDTH_TOLERANCE:
                return False

        if prev.total_cols <= 0 or curr.total_cols <= 0:
            return False
        if prev.last_data_row_metrics is None or curr.last_data_row_metrics is None:
            return False

        header_count, headers_match = detect_table_headers(prev, curr)
        header_count = _expand_header_count_by_rowspan(curr.rows, header_count)
        # PDF 跨页路径对齐 DocVortex：不因续表首行“像表头”而拒绝。
        # Word 相邻表仍启用更严格的表头一致性保护，避免合并不同表。
        if (
            reject_header_like_first_row
            and not headers_match
            and prev.rows
            and curr.rows
            and _looks_like_header(curr.rows[0])
            and _first_row_text(curr.rows[0]) != _first_row_text(prev.rows[0])
        ):
            return False

        if prev.total_cols == curr.total_cols:
            return True
        return check_rows_match(prev, curr, header_count=header_count)
    except Exception:
        logger.debug("判断表格是否可合并失败", exc_info=True)
        return False


def _cell_has_semantic_content(cell: Tag) -> bool:
    if cell.get_text(strip=True):
        return True
    return (
        cell.find(["img", "svg", "math", "eq", "table", "figure", "object", "embed", "canvas"])
        is not None
    )


def _insert_cell_before_visual_column(
    rows: list[Tag], target_row_index: int, start_vcol: int, cell: Tag
) -> None:
    target_row = rows[target_row_index]
    target_cells = target_row.find_all(["td", "th"])
    target_vcol_map = build_visual_col_mapping(rows, target_row_index)
    for idx, target_start_vcol in enumerate(target_vcol_map):
        if target_start_vcol >= start_vcol:
            target_cells[idx].insert_before(cell)
            return
    target_row.append(cell)


def _clip_overlapped_blank_rowspan_cells(
    rows: Sequence[Tag],
    initial_occupied: dict[int, set[int]],
) -> bool:
    """裁剪被上页 rowspan 覆盖的当前页空白占位单元格。"""

    if not rows or not initial_occupied:
        return False

    rows_list = list(rows)
    cells_to_remove: list[Tag] = []
    cells_to_move: list[tuple[int, int, Tag]] = []

    for row_idx, row in enumerate(rows_list):
        cells = row.find_all(["td", "th"])
        visual_col_map = build_visual_col_mapping(rows_list, row_idx)
        for cell, start_vcol in zip(cells, visual_col_map, strict=False):
            if _cell_has_semantic_content(cell):
                continue
            rowspan = _rowspan(cell)
            colspan = _colspan(cell)
            occupied_cols = set(range(start_vcol, start_vcol + colspan))
            if not occupied_cols:
                continue

            overlap_rows = 0
            while overlap_rows < rowspan:
                covered_cols = initial_occupied.get(row_idx + overlap_rows, set())
                if not occupied_cols.issubset(covered_cols):
                    break
                overlap_rows += 1
            if overlap_rows == 0:
                continue

            remaining_rowspan = rowspan - overlap_rows
            target_row_idx = row_idx + overlap_rows
            if remaining_rowspan > 0 and target_row_idx >= len(rows_list):
                continue

            cells_to_remove.append(cell)
            if remaining_rowspan > 0:
                moved_cell = deepcopy(cell)
                if remaining_rowspan > 1:
                    moved_cell["rowspan"] = str(remaining_rowspan)
                else:
                    moved_cell.attrs.pop("rowspan", None)
                cells_to_move.append((target_row_idx, start_vcol, moved_cell))

    if not cells_to_remove:
        return False

    for cell in cells_to_remove:
        cell.extract()

    for target_row_idx, start_vcol, moved_cell in sorted(
        cells_to_move, key=lambda item: (item[0], item[1]), reverse=True
    ):
        _insert_cell_before_visual_column(rows_list, target_row_idx, start_vcol, moved_cell)
    return True


def check_row_columns_match(row1: Tag, row2: Tag) -> bool:
    """判断两行显式单元格数与 colspan 结构是否一致。"""

    cells1 = row1.find_all(["td", "th"])
    cells2 = row2.find_all(["td", "th"])
    if len(cells1) != len(cells2):
        return False
    return all(
        _colspan(cell1) == _colspan(cell2) for cell1, cell2 in zip(cells1, cells2, strict=True)
    )


def adjust_table_rows_colspan(
    rows: list[Tag],
    start_idx: int,
    end_idx: int,
    row_effective_cols: Sequence[int],
    reference_structure: Sequence[int],
    reference_visual_cols: int,
    target_cols: int,
    match_reference_row: Tag,
) -> None:
    """按 MinerU 思路调整行 colspan，使跨页两侧列数对齐。"""

    reference_row_copy = deepcopy(match_reference_row)
    end_idx = min(end_idx, len(rows))
    for row_idx in range(max(start_idx, 0), end_idx):
        row = rows[row_idx]
        cells = row.find_all(["td", "th"])
        if not cells or row_idx >= len(row_effective_cols):
            continue
        current_effective_cols = row_effective_cols[row_idx]
        current_row_cols = calculate_row_columns(row)
        if current_effective_cols >= target_cols or current_row_cols >= target_cols:
            continue

        if calculate_visual_columns(row) == reference_visual_cols and check_row_columns_match(
            row, reference_row_copy
        ):
            if len(cells) <= len(reference_structure):
                for cell_idx, cell in enumerate(cells):
                    if cell_idx < len(reference_structure) and reference_structure[cell_idx] > 1:
                        cell["colspan"] = str(reference_structure[cell_idx])
        else:
            cols_diff = target_cols - current_effective_cols
            if cols_diff > 0:
                last_cell = cells[-1]
                last_cell["colspan"] = str(_colspan(last_cell) + cols_diff)


def _merge_tables(prev_state: TableMergeState, curr_state: TableMergeState) -> str | None:
    header_count, _ = detect_table_headers(prev_state, curr_state)
    header_count = _expand_header_count_by_rowspan(curr_state.rows, header_count)
    if header_count >= len(curr_state.rows):
        return None

    current_merge_rows = curr_state.rows[header_count:]
    _clip_overlapped_blank_rowspan_cells(current_merge_rows, prev_state.tail_occupied)
    _refresh_table_state_metrics(curr_state)
    if header_count >= len(curr_state.rows):
        return None

    prev_rows = prev_state.rows
    if not prev_rows:
        return None
    last_row1 = prev_rows[-1]
    first_data_row2 = curr_state.rows[header_count]
    prev_total = prev_state.total_cols
    curr_total = curr_state.total_cols

    if prev_total > curr_total:
        reference_structure = [_colspan(cell) for cell in last_row1.find_all(["td", "th"])]
        adjust_table_rows_colspan(
            curr_state.rows,
            header_count,
            len(curr_state.rows),
            curr_state.row_effective_cols,
            reference_structure,
            calculate_visual_columns(last_row1),
            prev_total,
            first_data_row2,
        )
    elif curr_total > prev_total:
        reference_structure = [_colspan(cell) for cell in first_data_row2.find_all(["td", "th"])]
        adjust_table_rows_colspan(
            prev_rows,
            0,
            len(prev_rows),
            prev_state.row_effective_cols,
            reference_structure,
            calculate_visual_columns(first_data_row2),
            curr_total,
            last_row1,
        )
        _refresh_table_state_metrics(prev_state)

    appended_rows = curr_state.rows[header_count:]
    if not appended_rows:
        return None

    tbody = prev_state.table.find("tbody")
    if tbody is None:
        tbody = prev_state.soup.new_tag("tbody")
        prev_state.table.append(tbody)
    for row in appended_rows:
        row.extract()
        tbody.append(row)
    prev_state.rows.extend(appended_rows)
    prev_state.tbody = tbody
    return str(prev_state.soup)


def try_merge_tables(
    prev_html: str,
    curr_html: str,
    *,
    prev_bbox: Any = None,
    curr_bbox: Any = None,
    prev_caption_texts: Sequence[str] = (),
    curr_caption_texts: Sequence[str] = (),
    prev_footnote_count: int = 0,
    reject_header_like_first_row: bool = False,
) -> str | None:
    """尝试把后表并入前表，返回合并后的 HTML；不合规则返回 None。"""

    try:
        prev_state = build_table_state(prev_html)
        if prev_state is None:
            return None
        curr_state = build_table_state(curr_html, initial_occupied=prev_state.tail_occupied)
        if curr_state is None:
            return None
        if not can_merge_tables(
            prev_state,
            curr_state,
            prev_bbox=prev_bbox,
            curr_bbox=curr_bbox,
            prev_caption_texts=prev_caption_texts,
            curr_caption_texts=curr_caption_texts,
            prev_footnote_count=prev_footnote_count,
            reject_header_like_first_row=reject_header_like_first_row,
        ):
            return None
        return _merge_tables(prev_state, curr_state)
    except Exception:
        logger.debug("合并表格失败，保持原表", exc_info=True)
        return None


_TRANSPARENT_LABELS = frozenset(
    {
        "header",
        "header_image",
        "footer",
        "footer_image",
        "number",
        "aside_text",
        "seal",
        "footnote",
        "vision_footnote",
    }
)
_CAPTION_LABELS = frozenset({"table_title", "figure_title"})
_FOOTNOTE_LABELS = frozenset({"footnote", "vision_footnote"})
_OFFICIAL_MERGE_MODULE = "paddlex.inference.pipelines.layout_parsing.merge_table"


def _find_prev_table_index(blocks: Sequence[Any]) -> int | None:
    """从页尾向前跳过透明块与 caption，定位边界表格。"""

    for index in range(len(blocks) - 1, -1, -1):
        label = getattr(blocks[index], "label", None)
        if label in _TRANSPARENT_LABELS or label in _CAPTION_LABELS:
            continue
        if label == "table":
            return index
        return None
    return None


def _find_curr_table_index(blocks: Sequence[Any]) -> int | None:
    """从页首向后跳过透明块与 caption，定位边界表格。"""

    for index, block in enumerate(blocks):
        label = getattr(block, "label", None)
        if label in _TRANSPARENT_LABELS or label in _CAPTION_LABELS:
            continue
        if label == "table":
            return index
        return None
    return None


def _front_caption_blocks(blocks: Sequence[Any], table_index: int) -> list[Any]:
    """收集紧邻表格之前的 caption 块（跳过透明块，不取表下方的 caption）。"""

    captions: list[Any] = []
    for index in range(table_index - 1, -1, -1):
        block = blocks[index]
        label = getattr(block, "label", None)
        if label in _TRANSPARENT_LABELS:
            continue
        if label in _CAPTION_LABELS:
            captions.append(block)
            continue
        break
    captions.reverse()
    return captions


def _count_footnotes_after(blocks: Sequence[Any], table_index: int) -> int:
    """统计表格之后的 footnote/vision_footnote 数量。"""

    return sum(
        1
        for block in blocks[table_index + 1 :]
        if getattr(block, "label", None) in _FOOTNOTE_LABELS
    )


def _page_index(blocks: Sequence[Any]) -> int | None:
    for block in blocks:
        value = getattr(block, "page_index", None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _pages_are_adjacent(prev_page: Sequence[Any], curr_page: Sequence[Any]) -> bool:
    """有 page_index 时要求页码连续；缺失时按调用方给的页顺序视为连续。"""

    prev_index = _page_index(prev_page)
    curr_index = _page_index(curr_page)
    if prev_index is None or curr_index is None:
        return True
    return curr_index - prev_index == 1


def _propagate_group_ids(pages: Sequence[Sequence[Any]]) -> None:
    """把链式合并产生的 group 引用归并到最终根块。"""

    blocks_by_id: dict[Any, Any] = {}
    for page in pages:
        for block in page:
            block_id = getattr(block, "global_block_id", None)
            if block_id is not None and block_id not in blocks_by_id:
                blocks_by_id[block_id] = block
    if not blocks_by_id:
        return

    for page in pages:
        for block in page:
            block_id = getattr(block, "global_block_id", None)
            group_id = getattr(block, "global_group_id", None)
            if block_id is None or group_id is None or block_id == group_id:
                continue
            seen: set[Any] = set()
            current = group_id
            while current != block_id and current not in seen:
                seen.add(current)
                target = blocks_by_id.get(current)
                if target is None:
                    break
                next_group = getattr(target, "global_group_id", None)
                if next_group is None or next_group == current:
                    break
                current = next_group
            block.global_group_id = current


def _delegate_official_merge(
    blocks_by_page: Sequence[Sequence[Any]],
    soup_factory: Any,
    table_merger: Any,
) -> list[list[Any]] | None:
    """把 doc-postprocess 桥接调用委托给官方实现；导入失败返回 None。"""

    try:
        module = importlib.import_module(_OFFICIAL_MERGE_MODULE)
        official = module.merge_tables_across_pages
    except Exception as exc:
        logger.warning("无法加载官方跨页表格合并实现，回退本项目规则: %s", exc)
        return None
    return official(blocks_by_page, soup_factory=soup_factory, table_merger=table_merger)


def merge_tables_across_pages(
    blocks_by_page: Sequence[Sequence[Any]],
    *,
    soup_factory: Any = None,
    table_merger: Any = None,
) -> list[list[Any]]:
    """跨页表格合并（兼容官方 PaddleX 的 blocks_by_page 输入与块对象）。

    ``soup_factory``/``table_merger`` 任一非 None 时视为官方 doc-postprocess
    桥接调用，委托官方 ``layout_parsing.merge_table`` 实现；否则使用本项目规则。
    """

    if soup_factory is not None or table_merger is not None:
        delegated = _delegate_official_merge(blocks_by_page, soup_factory, table_merger)
        if delegated is not None:
            return delegated

    pages = [list(page) for page in blocks_by_page]
    for page_index in range(len(pages) - 1, 0, -1):
        curr_page = pages[page_index]
        prev_page = pages[page_index - 1]
        if not _pages_are_adjacent(prev_page, curr_page):
            continue
        prev_table_index = _find_prev_table_index(prev_page)
        curr_table_index = _find_curr_table_index(curr_page)
        if prev_table_index is None or curr_table_index is None:
            continue

        prev_block = prev_page[prev_table_index]
        curr_block = curr_page[curr_table_index]
        prev_captions = _front_caption_blocks(prev_page, prev_table_index)
        curr_captions = _front_caption_blocks(curr_page, curr_table_index)
        merged = try_merge_tables(
            getattr(prev_block, "content", ""),
            getattr(curr_block, "content", ""),
            prev_bbox=getattr(prev_block, "bbox", None),
            curr_bbox=getattr(curr_block, "bbox", None),
            prev_caption_texts=tuple(getattr(block, "content", "") for block in prev_captions),
            curr_caption_texts=tuple(getattr(block, "content", "") for block in curr_captions),
            prev_footnote_count=_count_footnotes_after(prev_page, prev_table_index),
        )
        if merged is None:
            continue

        prev_block.content = merged
        curr_block.content = ""
        curr_block.global_group_id = getattr(prev_block, "global_block_id", None)
        for caption in curr_captions:
            if is_continuation_text(getattr(caption, "content", "")):
                caption.content = ""

    _propagate_group_ids(pages)
    return pages


merge_tables_across_pages._vl2doc_table_merge = True
_vl2doc_table_merge = True
