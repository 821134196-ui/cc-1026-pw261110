"""Command-line entry point for the local incident-remediation drill."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import scenarios as scenario_mod
from .engine import Engine
from .report import render_compare, render_json, render_text


def _load(name_or_path: str) -> dict:
    path = Path(name_or_path)
    if path.is_file():
        return scenario_mod.load(path)
    return scenario_mod.builtin(name_or_path)


def main(argv: list[str] | None = None) -> int:
    names = scenario_mod.available()
    parser = argparse.ArgumentParser(
        prog="sim",
        description="本地演练：自动修复的重启/保全/隔离取舍",
    )
    parser.add_argument("scenario", nargs="?", default="night-shift",
                        help="场景文件名（不含 .json）或 JSON 路径"
                             f"（可用：{', '.join(names) or '无'}）")
    parser.add_argument("--mode", choices=["guard", "naive"], default="guard",
                        help="guard=值守策略（默认），naive=立即重启基线")
    parser.add_argument("--compare", action="store_true",
                        help="同一场景对比 naive 与 guard")
    parser.add_argument("--list", action="store_true", help="列出可用场景")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("-o", "--out", help="将结果写入文件")
    args = parser.parse_args(argv)

    if args.list:
        for name in names:
            try:
                desc = scenario_mod.builtin(name).get("description", "")
            except (ValueError, KeyError) as exc:  # pragma: no cover
                desc = f"(无法加载: {exc})"
            print(f"{name:<14}{desc.splitlines()[0] if desc else ''}")
        return 0

    try:
        sc = _load(args.scenario)
    except (KeyError, ValueError, OSError) as exc:
        print(f"加载场景失败：{exc}", file=sys.stderr)
        return 2

    if args.compare:
        naive = Engine(sc, "naive").run()
        guard = Engine(sc, "guard").run()
        text = render_json({"naive": naive, "guard": guard}) if args.json \
            else render_compare(naive, guard)
    else:
        report = Engine(sc, args.mode).run()
        text = render_json(report) if args.json else render_text(report)

    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"已写入 {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
