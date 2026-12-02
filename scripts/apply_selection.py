#!/usr/bin/env python3
"""Apply a skill-curator selection: back up, then delete unchecked skills.

Safety rules:
  - Plugin-provided skills are never deleted.
  - skill-curator itself is never deleted.
  - Every path must be a direct child of a known skills root.
  - The whole root is backed up before the first deletion.
  - Dry-run is the default; --apply --yes is required to delete.

Usage:
  python3 apply_selection.py --selection ~/Downloads/skill-selection-2026-12-02.json
  python3 apply_selection.py --selection ... --apply --yes
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import sys
from pathlib import Path

SELF_NAME = "skill-curator"


def config_dir() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".claude").resolve()


def is_under_known_root(path: Path, root: Path, source: str, config: Path) -> bool:
    if path.parent != root:
        return False
    if source == "personal":
        return root == config / "skills"
    if source == "project":
        return root.name == "skills" and root.parent.name == ".claude"
    return False


def unique_backup_path(root: Path) -> Path:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = root.parent / f"{root.name}.bak.{stamp}"
    counter = 1
    while candidate.exists():
        candidate = root.parent / f"{root.name}.bak.{stamp}-{counter}"
        counter += 1
    return candidate


def load_selection(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"无法读取选择文件：{exc}")
    if data.get("tool") != "skill-curator":
        raise SystemExit("选择文件不是 skill-curator 生成的")
    if not isinstance(data.get("skills"), list):
        raise SystemExit("选择文件缺少 skills 数组")
    return data


def build_plan(selection: dict, config: Path) -> tuple:
    roots = {}
    plan = []
    skipped = []

    for item in selection["skills"]:
        if item.get("keep"):
            continue
        source = item.get("source")
        name = item.get("name") or ""
        if item.get("locked") or name == SELF_NAME:
            skipped.append((name, "本工具，始终保留"))
            continue
        if source == "plugin":
            skipped.append((name, "插件内置，无法单独删除"))
            continue
        if source not in ("personal", "project"):
            skipped.append((name, f"未知来源 {source}"))
            continue

        raw_path = item.get("path") or ""
        raw_root = item.get("root") or ""
        if not raw_path or not raw_root:
            skipped.append((name, "缺少路径信息"))
            continue
        path = Path(raw_path).expanduser()
        root = Path(raw_root).expanduser()
        if not path.is_absolute() or not root.is_absolute():
            skipped.append((name, "路径不是绝对路径"))
            continue
        path = path.resolve(strict=False) if not path.is_symlink() else path
        root = root.resolve(strict=False)
        if not is_under_known_root(path, root, source, config):
            skipped.append((name, "路径不在已知 skills 根目录下"))
            continue
        if name != (path.stem if item.get("is_command") else path.name):
            skipped.append((name, "名称与路径不一致"))
            continue
        if not os.path.lexists(path):
            skipped.append((name, "路径已不存在"))
            continue
        if path.is_dir() and item.get("is_command"):
            skipped.append((name, "命令条目却是目录"))
            continue
        if path.is_file() and not item.get("is_command"):
            skipped.append((name, "技能条目却是文件"))
            continue

        dedupe = str(path)
        if dedupe in {str(p) for p, _, _ in plan}:
            continue
        plan.append((path, root, source))
        roots.setdefault(str(root), {"root": root, "source": source, "count": 0})
        roots[str(root)]["count"] += 1

    return plan, list(roots.values()), skipped


def backup_roots(root_infos: list, dry_run: bool) -> dict:
    backups = {}
    for info in root_infos:
        root = info["root"]
        backup = unique_backup_path(root)
        backups[str(root)] = str(backup)
        if dry_run:
            continue
        if not root.is_dir():
            raise SystemExit(f"备份失败：根目录不存在 {root}")
        shutil.copytree(root, backup, symlinks=True)
    return backups


def delete_one(path: Path) -> str:
    if path.is_symlink():
        os.unlink(path)
        return "symlink"
    if path.is_dir():
        shutil.rmtree(path)
        return "dir"
    os.remove(path)
    return "file"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Delete unchecked skills from a skill-curator selection.")
    parser.add_argument("--selection", required=True, help="path to skill-selection-*.json")
    parser.add_argument("--apply", action="store_true", help="actually delete (default is dry-run)")
    parser.add_argument("--yes", action="store_true", help="confirm deletion; required with --apply")
    args = parser.parse_args(argv)

    selection_path = Path(args.selection).expanduser()
    selection = load_selection(selection_path)
    config = config_dir()

    if args.apply and not args.yes:
        raise SystemExit("拒绝执行：加 --yes 明确确认，或去掉 --apply 只看 dry-run")

    plan, roots, skipped = build_plan(selection, config)
    print(f"选择文件：{selection_path}")
    print(f"计划删除：{len(plan)} 个")
    for path, root, source in plan:
        kind = "symlink" if path.is_symlink() else ("dir" if path.is_dir() else "file")
        print(f"  [{source}] {path.name}  ({kind})  {path}")
    if skipped:
        print(f"\n跳过：{len(skipped)} 个")
        for name, reason in skipped:
            print(f"  {name}: {reason}")

    if not plan:
        print("\n没有需要删除的技能。")
        return 0

    dry_run = not args.apply
    print("\n备份：")
    for info in roots:
        print(f"  {info['root']}  →  {unique_backup_path(info['root'])}  ({info['count']} 个)")

    if dry_run:
        print("\nDRY RUN：未做任何修改。确认后运行：")
        print(f"  python3 {Path(__file__).resolve()} --selection {selection_path} --apply --yes")
        return 0

    backups = backup_roots(roots, dry_run=False)
    print("\n备份完成。开始逐个删除。")
    deleted, failed = [], []
    for path, root, source in plan:
        try:
            kind = delete_one(path)
        except OSError as exc:
            failed.append((str(path), str(exc)))
            print(f"  FAILED  {path}  {exc}")
            continue
        if os.path.lexists(path):
            failed.append((str(path), "删除后路径仍存在"))
            print(f"  FAILED  {path}  删除后仍存在")
        else:
            deleted.append({"path": str(path), "source": source, "kind": kind})
            print(f"  OK      {path.name}  ({kind})")

    print("\n结果：")
    print(json.dumps({
        "deleted": len(deleted),
        "failed": len(failed),
        "backups": backups,
        "failures": failed,
    }, ensure_ascii=False, indent=2))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
