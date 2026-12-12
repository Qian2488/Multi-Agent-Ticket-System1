"""CSV 导出：公式注入中和 + 统一编码。

坐席台与后台管理共用这一份实现。判定口径沿用安全报告 P2-5 / C3：
Excel 会先剥掉单元格开头的制表符/空格再解析公式，所以 "\\t=1+1"、" =1+1"
与 "=1+1" 等价；以 \\t/\\r 开头的值同样加前缀。
"""

from __future__ import annotations

import csv
import io
from typing import Any, Iterable, Mapping

FORMULA_PREFIXES = ("=", "+", "-", "@")
# Excel/CSV 导入器会忽略的不可见前缀（BOM、零宽字符）
_INVISIBLE_PREFIXES = "\ufeff\u200b\u200c\u200d"
_LEADING_CONTROL_PREFIXES = ("\t", "\r")


def _strip_ignorable_prefixes(value: str) -> str:
    """反复剥离前导空白/不可见字符，直到结果稳定。

    单次 lstrip() + lstrip(不可见字符) 会漏掉 "BOM + 空格 + =" 这类
    交替排列的前缀，因此必须循环到不再变化。
    """
    probe = value
    while True:
        normalized = probe.lstrip().lstrip(_INVISIBLE_PREFIXES)
        if normalized == probe:
            return probe
        probe = normalized


def _has_leading_tab_or_cr(value: str) -> bool:
    """首个可见字符前出现制表/回车时同样加前缀（Excel 会剥掉它们）。"""
    for char in value:
        if char in _LEADING_CONTROL_PREFIXES:
            return True
        if not (char.isspace() or char in _INVISIBLE_PREFIXES):
            return False
    return False


def csv_safe_value(value: Any) -> str:
    """导出 CSV 前中和公式注入：先去掉前导空白/不可见字符再判首字符。"""
    text_value = "" if value is None else str(value)
    probe = _strip_ignorable_prefixes(text_value)
    if probe[:1] in FORMULA_PREFIXES or _has_leading_tab_or_cr(text_value):
        return "'" + text_value
    return text_value


def rows_to_csv_bytes(
    rows: Iterable[Mapping[str, Any]],
    *,
    bom: bool = True,
) -> bytes:
    """把查询结果转成 CSV 字节串；空结果也返回带表头结构的最小文件。"""
    records = [{key: csv_safe_value(value) for key, value in dict(row).items()} for row in rows]
    fieldnames: list[str] = []
    for record in records:
        for key in record:
            if key not in fieldnames:
                fieldnames.append(key)

    buffer = io.StringIO()
    if fieldnames:
        writer = csv.DictWriter(buffer, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)
    payload = buffer.getvalue().encode("utf-8")
    return (b"\xef\xbb\xbf" + payload) if bom else payload
