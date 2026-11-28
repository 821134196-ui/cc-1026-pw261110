"""Render a drill report as readable text or JSON.

Chinese characters are double-width in a terminal, so plain ``:<12`` padding
misaligns columns.  ``_pad`` pads by display width instead.
"""

from __future__ import annotations

import json
import unicodedata
from typing import Any

ACTION_LABEL = {
    "restart": "重启",
    "preserve": "保全",
    "contain": "隔离",
    "escalate": "升级人工",
    "defer": "暂停中",
    "none": "未处置",
}

STATUS_LABEL = {
    "executed": "已执行",
    "escalated": "已升级",
    "deferred": "已暂缓",
    "none": "无",
}


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in text)


def _pad(text: str, width: int, right: bool = False) -> str:
    fill = " " * max(0, width - _width(text))
    return fill + text if right else text + fill


def _secs(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v:.0f}s"


def _rows(v: int | float) -> str:
    return f"{int(v):,}"


def _row(cells: list[tuple[str, int, bool]]) -> str:
    return "".join(_pad(t, width, right) for t, width, right in cells)


def render_text(report: dict[str, Any]) -> str:
    out: list[str] = []
    w = out.append
    w(f"演练：{report['scenario']}  策略：{report['mode']}（{report['policy']}）")
    w(f"时长：{_secs(report['duration_s'])}")
    w("")
    w("== 每个故障的处置与保住了什么 ==")
    header = [("故障", 12, False), ("实例", 18, False), ("判据", 8, False),
              ("处置", 20, False), ("状态", 8, False), ("保住行", 9, True),
              ("丢失行", 9, True), ("恢复", 7, True), ("暂停", 9, True)]
    w(_row(header) + "  备注")
    for inc in report["incidents"]:
        ev = inc["evidence"]
        cells = [
            (inc["id"], 12, False),
            (inc["instance"], 18, False),
            (f"{inc['value']}/10", 8, False),
            (ACTION_LABEL.get(inc["action"], inc["action"]), 20, False),
            (STATUS_LABEL.get(inc["status"], inc["status"]), 8, False),
            (_rows(ev["kept_rows"]), 9, True),
            (_rows(ev["lost_rows"]), 9, True),
            (_secs(inc["recovery_s"]), 7, True),
            (_secs(inc["pause_delay_s"]), 9, True),
        ]
        w(_row(cells) + " " + inc["note"])
        for c in inc["collateral"]:
            w(f"{'':<12}└─ 波及 {c['instance']}（{c['fault_domain']}）："
              f"{c['detail']}，丢失 {_rows(c['rows_lost'])} 行")
    w("")
    w("== 故障域 ==")
    w(_row([("域", 24, False), ("实例", 32, False),
            ("停机", 8, True), ("影响分", 10, True)]) + "  证据保留")
    for name, d in report["domains"].items():
        w(_row([(name, 24, False), (",".join(d["instances"]), 32, False),
                (f"{d['downtime_s']:.0f}s", 8, True),
                (f"{d['impact_s']:.0f}", 10, True), ("", 2, False)])
          + f"{_rows(d['rows_kept'])}/{_rows(d['rows_initial'])}")
    w("")
    t = report["totals"]
    w("== 汇总 ==")
    w(f"证据：初始 {_rows(t['evidence_rows_initial'])} 行，"
      f"保住 {_rows(t['evidence_rows_kept'])} 行，"
      f"丢失 {_rows(t['evidence_rows_lost'])} 行"
      f"（其中跨域波及丢失 {_rows(t['collateral_rows_lost'])} 行）")
    w(f"动作：重启 {t['restarts_ok']}/{t['restart_attempts']} 成功，"
      f"保全 {t['preserves_ok']} 成功 / {t['preserves_failed']} 失败，"
      f"隔离 {t['contains']}，升级 {t['escalations']}，暂缓 {t['deferred']}")
    w(f"跨故障域动作：{t['out_of_domain_actions']} 次")
    w(f"恢复时间：平均 {_secs(t['recovery_avg_s'])}，最长 {_secs(t['recovery_max_s'])}")
    w(f"可用性影响分：{t['total_impact']}（停机合计 {_secs(t['total_downtime'])}）")

    paused = [d for d in report.get("decisions", []) if d["status"] == "deferred"]
    if paused:
        w("")
        w("== 暂停期间的记录（未执行）==")
        for d in paused:
            w(f"  {_secs(d['t'])}  {d['instance']}  {d['cls']}  {d['note']}")

    w("")
    w("== 时间线 ==")
    for ev in report["events"]:
        if ev["kind"] == "scene":
            continue
        w(f"  {_secs(ev['t']):>6}  [{ev['kind']}] {ev['text']}")
    return "\n".join(out)


def render_json(report: dict[str, Any], indent: int = 2) -> str:
    return json.dumps(report, ensure_ascii=False, indent=indent)


def render_compare(a: dict[str, Any], b: dict[str, Any]) -> str:
    out: list[str] = []
    w = out.append
    w(f"对比：{a['scenario']}")
    w(_row([("指标", 24, False), ("naive", 14, True), ("guard", 14, True)]))
    ta, tb = a["totals"], b["totals"]

    def line(label: str, key: str, fmt=str) -> None:
        va = fmt(ta.get(key))
        vb = fmt(tb.get(key))
        w(_row([(label, 24, False), (va, 14, True), (vb, 14, True)]))

    line("保住证据行", "evidence_rows_kept", _rows)
    line("丢失证据行", "evidence_rows_lost", _rows)
    line("跨域波及丢失行", "collateral_rows_lost", _rows)
    line("重启次数", "restart_attempts")
    line("隔离次数", "contains")
    line("升级次数", "escalations")
    line("暂缓次数", "deferred")
    line("跨域动作", "out_of_domain_actions")
    line("平均恢复时间", "recovery_avg_s", _secs)
    line("最长恢复时间", "recovery_max_s", _secs)
    line("可用性影响分", "total_impact", lambda v: f"{v:.0f}")

    w("")
    w("逐故障（保住行 / 恢复耗时）：")
    by_id_a = {i["id"]: i for i in a["incidents"]}
    by_id_b = {i["id"]: i for i in b["incidents"]}
    for inc_id, ia in by_id_a.items():
        ib = by_id_b.get(inc_id)
        if ib is None:
            continue
        left = (f"naive {ACTION_LABEL.get(ia['action'], ia['action'])} "
                f"{_rows(ia['evidence']['kept_rows'])} 行 / "
                f"{_secs(ia['recovery_s'])}")
        right = (f"guard {ACTION_LABEL.get(ib['action'], ib['action'])} "
                 f"{_rows(ib['evidence']['kept_rows'])} 行 / "
                 f"{_secs(ib['recovery_s'])}")
        w(f"  {_pad(inc_id, 12)}{_pad(ia['instance'], 18)}"
          f"{_pad(left, 34)}|  {right}")
    return "\n".join(out)
