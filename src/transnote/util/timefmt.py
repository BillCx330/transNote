"""时间格式化工具。全项目内部一律用毫秒整数，只在渲染时转字符串。"""

from __future__ import annotations


def ms_to_ts(ms: int, *, always_hours: bool = False) -> str:
    """毫秒 → mm:ss 或 h:mm:ss。

    always_hours=False 时，不足 1 小时不显示小时位：00:12 / 01:02:03
    """
    if ms is None:
        return "--:--"
    ms = max(0, int(ms))
    total_s, _ = divmod(ms, 1000)
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    if h or always_hours:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def ts_to_ms(ts: str) -> int:
    """'01:02:03' / '02:03' / '02:03.500' → 毫秒。"""
    ts = ts.strip().replace(",", ".")
    if not ts:
        raise ValueError("空时间串")
    parts = ts.split(":")
    if len(parts) > 3:
        raise ValueError(f"无法解析时间：{ts}")
    seconds = float(parts[-1])
    minutes = int(parts[-2]) if len(parts) >= 2 else 0
    hours = int(parts[-3]) if len(parts) == 3 else 0
    return int(round((hours * 3600 + minutes * 60 + seconds) * 1000))


def human_duration(ms: int) -> str:
    """给人看的时长：1 小时 23 分 / 12 分 30 秒。"""
    if not ms:
        return "未知"
    total_s = int(ms // 1000)
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} 小时 {m} 分" if m else f"{h} 小时"
    if m:
        return f"{m} 分 {s} 秒" if s else f"{m} 分"
    return f"{s} 秒"
