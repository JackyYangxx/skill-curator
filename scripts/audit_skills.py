#!/usr/bin/env python3
"""Audit installed Claude Code skills.

Reads local session history, skill directories and plugin metadata, then writes
a single-file HTML checklist. Nothing is deleted or updated by this script.

Usage:
  python3 audit_skills.py --months 6 --output ~/skill-audit.html
  python3 audit_skills.py --months 6 --no-refresh
  python3 audit_skills.py --selection-out ~/skill-selection.json
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

SELF_NAME = "skill-curator"
SOURCE_ORDER = {"personal": 0, "project": 1, "plugin": 2}
STATUS_TEXT = {
    "up-to-date": "最新",
    "update-available": "有更新",
    "differs": "内容不同",
    "unknown": "未知",
    "local": "本地来源",
    "untracked": "未跟踪",
    "offline": "未检查",
}


# ---------------------------------------------------------------------------
# Paths and small helpers
# ---------------------------------------------------------------------------

def config_dir() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".claude").resolve()


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def parse_frontmatter(path: Path) -> dict:
    text = read_text(path)
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    block = text[3:end].strip().splitlines()
    data = {}
    i = 0
    while i < len(block):
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", block[i])
        if not m:
            i += 1
            continue
        key, value = m.group(1), m.group(2).strip()
        if value in ("|", ">"):
            buf = []
            i += 1
            while i < len(block) and (block[i].startswith((" ", "\t")) or not block[i].strip()):
                piece = block[i].strip()
                if piece:
                    buf.append(piece)
                i += 1
            data[key] = " ".join(buf)
            continue
        if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
            value = value[1:-1]
        data[key] = value
        i += 1
    return data


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").strip().encode("utf-8")).hexdigest()


def parse_timestamp(value: str):
    if not value:
        return None
    try:
        # Session timestamps are UTC; history timestamps are already local.
        # Convert everything to local time so dates and cutoff comparisons agree.
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
    except ValueError:
        return None


def version_key(value):
    parts = re.findall(r"\d+", str(value or ""))
    return tuple(int(p) for p in parts) if parts else ()


def compare_versions(installed, latest):
    a, b = version_key(installed), version_key(latest)
    if not a or not b:
        return "unknown"
    width = max(len(a), len(b))
    a = a + (0,) * (width - len(a))
    b = b + (0,) * (width - len(b))
    if b > a:
        return "update-available"
    return "up-to-date"


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

def make_entry(path: Path, source: str, display: str, root: Path,
               plugin_id: str = None, version: str = None,
               is_command: bool = False) -> dict:
    skill_file = path if is_command else (path / "SKILL.md")
    fm = parse_frontmatter(skill_file) if skill_file.is_file() else {}
    name = path.stem if is_command else path.name
    real = path.resolve()
    return {
        "id": f"{source}:{display}:{root}",
        "name": name,
        "display": display,
        "source": source,
        "path": str(path),
        "real_path": str(real),
        "root": str(root),
        "is_symlink": path.is_symlink(),
        "is_command": is_command,
        "plugin_id": plugin_id,
        "plugin_name": plugin_id.split("@")[0] if plugin_id else None,
        "version": version,
        "description": fm.get("description", "")[:220],
    }


def discover_personal(config: Path) -> list:
    root = config / "skills"
    out = []
    if not root.is_dir():
        return out
    for child in sorted(root.iterdir()):
        if child.name.startswith("."):
            continue
        if (child / "SKILL.md").is_file():
            out.append(make_entry(child, "personal", child.name, root))
    return out


def discover_projects(projects: list) -> list:
    out = []
    for project in projects:
        root = Path(project).expanduser().resolve() / ".claude" / "skills"
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if child.name.startswith("."):
                continue
            if (child / "SKILL.md").is_file():
                out.append(make_entry(child, "project", child.name, root))
    return out


def discover_plugins(config: Path) -> list:
    manifest = config / "plugins" / "installed_plugins.json"
    if not manifest.is_file():
        return []
    try:
        data = json.loads(read_text(manifest))
    except json.JSONDecodeError:
        return []
    out = []
    for plugin_id, installs in data.get("plugins", {}).items():
        plugin_name = plugin_id.split("@")[0]
        for inst in installs:
            install_path = Path(inst.get("installPath", "")).expanduser()
            version = inst.get("version")
            skills_dir = install_path / "skills"
            if not skills_dir.is_dir() and (install_path / "plugin" / "skills").is_dir():
                skills_dir = install_path / "plugin" / "skills"
            if skills_dir.is_dir():
                for child in sorted(skills_dir.iterdir()):
                    if child.is_dir() and (child / "SKILL.md").is_file():
                        out.append(make_entry(
                            child, "plugin", f"{plugin_name}:{child.name}", skills_dir,
                            plugin_id=plugin_id, version=version))
            commands_dir = install_path / "commands"
            if commands_dir.is_dir():
                for cmd in sorted(commands_dir.glob("*.md")):
                    out.append(make_entry(
                        cmd, "plugin", f"{plugin_name}:{cmd.stem}", commands_dir,
                        plugin_id=plugin_id, version=version, is_command=True))
    return out


def discover(config: Path, projects: list, include_plugins: bool) -> list:
    entries = discover_personal(config) + discover_projects(projects)
    if include_plugins:
        entries += discover_plugins(config)
    # Keep duplicates: a personal copy and a plugin copy are different installs.
    entries.sort(key=lambda e: (SOURCE_ORDER.get(e["source"], 9), e["display"].lower()))
    return entries


# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------

COMMAND_RE = re.compile(r"<command-name>\s*/?([^\s<]+)\s*</command-name>")


def collect_events(config: Path) -> list:
    events = []
    projects_dir = config / "projects"
    if projects_dir.is_dir():
        for fp in projects_dir.rglob("*.jsonl"):
            try:
                with open(fp, "r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if '"Skill"' not in line and "<command-name>" not in line:
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        when = parse_timestamp(rec.get("timestamp"))
                        message = rec.get("message") or {}
                        content = message.get("content")
                        if isinstance(content, list):
                            for block in content:
                                if not isinstance(block, dict):
                                    continue
                                if block.get("type") == "tool_use" and block.get("name") == "Skill":
                                    skill = (block.get("input") or {}).get("skill")
                                    if skill:
                                        events.append((when, skill))
                                elif block.get("type") == "text":
                                    for found in COMMAND_RE.findall(block.get("text") or ""):
                                        events.append((when, found))
                        elif isinstance(content, str):
                            for found in COMMAND_RE.findall(content):
                                events.append((when, found))
            except OSError:
                continue

    history = config / "history.jsonl"
    if history.is_file():
        try:
            with open(history, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    display = (rec.get("display") or "").strip()
                    if not display.startswith("/"):
                        continue
                    token = display[1:].split()[0] if len(display) > 1 else ""
                    if not token:
                        continue
                    try:
                        when = dt.datetime.fromtimestamp(rec["timestamp"] / 1000.0)
                    except (KeyError, TypeError, ValueError, OSError):
                        when = None
                    events.append((when, token))
        except OSError:
            pass

    return events


def build_usage(events: list, cutoff: dt.datetime) -> dict:
    usage = {}
    for when, raw in events:
        name = raw.split(":")[-1]
        if not name:
            continue
        slot = usage.setdefault(name, {"last": None, "count": 0})
        if when is None:
            continue
        if slot["last"] is None or when > slot["last"]:
            slot["last"] = when
        if when >= cutoff:
            slot["count"] += 1
    return usage


def merge_config_usage(config: Path, usage: dict, cutoff: dt.datetime) -> bool:
    """Merge ~/.claude.json skillUsage into the transcript-derived usage.

    skillUsage keeps a cumulative count and a last-used timestamp that can be
    older than the transcript retention window. It cannot tell us how many
    times a skill was used inside the window, but it does tell us whether the
    last use falls inside it. That is enough to avoid calling a skill unused.
    """
    candidates = [Path.home() / ".claude.json", config.parent / ".claude.json", config / ".claude.json"]
    seen = set()
    for path in candidates:
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        try:
            data = json.loads(read_text(path))
        except json.JSONDecodeError:
            continue
        records = data.get("skillUsage") or {}
        if not isinstance(records, dict):
            continue
        for raw_name, record in records.items():
            if not isinstance(record, dict):
                continue
            stamp = record.get("lastUsedAt")
            if not stamp:
                continue
            try:
                when = dt.datetime.fromtimestamp(float(stamp) / 1000.0)
            except (TypeError, ValueError, OSError):
                continue
            name = str(raw_name).split(":")[-1]
            if not name:
                continue
            slot = usage.setdefault(name, {"last": None, "count": 0})
            if slot["last"] is None or when > slot["last"]:
                slot["last"] = when
            if when >= cutoff:
                slot["count"] = max(slot["count"], 1)
        return True
    return False


# ---------------------------------------------------------------------------
# Update checks
# ---------------------------------------------------------------------------

def refresh_marketplaces(timeout: int) -> str:
    claude = shutil.which("claude")
    if not claude:
        return "未找到 claude CLI，跳过 marketplace 刷新"
    try:
        proc = subprocess.run(
            [claude, "plugin", "marketplace", "update"],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return "marketplace 刷新超时"
    except OSError as exc:
        return f"marketplace 刷新失败：{exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")[:240]
        return f"marketplace 刷新失败：{detail}"
    return ""


def load_marketplaces(config: Path) -> dict:
    out = {}
    root = config / "plugins" / "marketplaces"
    if not root.is_dir():
        return out
    for folder in root.iterdir():
        manifest = folder / ".claude-plugin" / "marketplace.json"
        if not manifest.is_file():
            continue
        try:
            data = json.loads(read_text(manifest))
        except json.JSONDecodeError:
            continue
        out[folder.name] = {"path": folder, "data": data}
    return out


def git_head(folder: Path):
    try:
        proc = subprocess.run(
            ["git", "-C", str(folder), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def check_plugins(config: Path, refresh: bool, timeout: int) -> tuple:
    warning = refresh_marketplaces(timeout) if refresh else ""
    manifest = config / "plugins" / "installed_plugins.json"
    if not manifest.is_file():
        return {}, warning
    try:
        installed = json.loads(read_text(manifest)).get("plugins", {})
    except json.JSONDecodeError:
        return {}, warning
    marketplaces = load_marketplaces(config)
    result = {}

    for plugin_id, installs in installed.items():
        plugin_name, _, marketplace = plugin_id.partition("@")
        inst = installs[0] if installs else {}
        installed_version = inst.get("version")
        installed_sha = (inst.get("gitCommitSha") or "")[:12]
        entry = None
        market = marketplaces.get(marketplace)
        if market:
            for candidate in market["data"].get("plugins", []):
                if candidate.get("name") == plugin_name:
                    entry = candidate
                    break

        # Some plugins are keyed to one marketplace id but listed in another
        # (for example superpowers@claude-plugins-official). Fall back to a
        # same-name manifest with a concrete version before reporting "unknown".
        if entry is None or not entry.get("version"):
            for other in marketplaces.values():
                for candidate in other["data"].get("plugins", []):
                    if candidate.get("name") == plugin_name and candidate.get("version"):
                        entry = candidate
                        market = other
                        break
                if entry is not None and entry.get("version"):
                    break

        latest_version = entry.get("version") if entry else None
        status = "unknown"
        note = ""
        if latest_version and installed_version:
            status = compare_versions(installed_version, latest_version)
            note = f"{installed_version} → {latest_version}" if status == "update-available" else f"已安装 {installed_version}"
        elif market:
            source = (entry or {}).get("source")
            local_source = isinstance(source, str) and source.startswith(".")
            head = git_head(market["path"]) if local_source else None
            if head and installed_sha:
                if head.startswith(installed_sha) or installed_sha.startswith(head[:12]):
                    status, note = "up-to-date", f"commit {installed_sha}"
                else:
                    status, note = "update-available", f"commit {installed_sha} → {head[:12]}"
            else:
                status, note = "unknown", "manifest 未提供版本号"
        else:
            status, note = "unknown", "未找到 marketplace 清单"

        result[plugin_id] = {
            "status": status,
            "note": note,
            "command": f"claude plugin update {plugin_id}" if status == "update-available" else "",
            "installed_version": installed_version,
            "latest_version": latest_version,
        }
    return result, warning


def raw_url_candidates(source_url: str, skill_path: str, name: str) -> list:
    match = re.match(r"https?://github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$", source_url or "")
    if not match:
        return []
    owner, repo = match.group(1), match.group(2)
    paths = []
    for candidate in (skill_path, f"skills/{name}/SKILL.md", f"{name}/SKILL.md", "SKILL.md"):
        if candidate and candidate not in paths:
            paths.append(candidate)
    return [f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/{p.lstrip('/')}" for p in paths]


def fetch_text(url: str, timeout: int):
    request = urllib.request.Request(url, headers={"User-Agent": "skill-curator/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


def compare_upstream(name: str, record: dict, local_skill: Path, timeout: int) -> dict:
    local_file = local_skill if local_skill.is_file() else local_skill / "SKILL.md"
    local_text = read_text(local_file)
    if not local_text:
        return {"status": "unknown", "note": "本地 SKILL.md 不可读", "command": ""}
    urls = raw_url_candidates(record.get("sourceUrl", ""), record.get("skillPath", ""), name)
    if not urls:
        return {"status": "untracked", "note": "来源不是 GitHub 仓库", "command": ""}
    last_error = ""
    for url in urls:
        try:
            remote_text = fetch_text(url, timeout)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
            last_error = str(exc)[:120]
            continue
        if sha256_text(remote_text) == sha256_text(local_text):
            return {"status": "up-to-date", "note": "SKILL.md 与上游一致", "command": ""}
        return {
            "status": "differs",
            "note": "上游 SKILL.md 与本地不同（可能已更新，也可能本地改过）",
            "command": f"npx skills update {name} -g",
        }
    return {"status": "unknown", "note": f"拉取上游失败：{last_error}", "command": ""}


def check_locked_skills(config: Path, entries: list, refresh: bool, timeout: int) -> tuple:
    lock_path = Path.home() / ".agents" / ".skill-lock.json"
    if not lock_path.is_file():
        return {}, "未找到 ~/.agents/.skill-lock.json，个人 skill 更新状态无法判断"
    try:
        records = json.loads(read_text(lock_path)).get("skills", {})
    except json.JSONDecodeError:
        return {}, "skill lockfile 解析失败"

    personal = {e["name"]: e for e in entries if e["source"] == "personal"}
    results = {}
    jobs = []
    for name, record in records.items():
        entry = personal.get(name)
        if not entry:
            continue
        source_type = record.get("sourceType")
        if source_type == "local":
            results[name] = {"status": "local", "note": "本地目录来源，无上游", "command": ""}
        elif source_type == "github" and refresh:
            jobs.append((name, record, Path(entry["path"])))
        elif source_type == "github":
            results[name] = {"status": "offline", "note": "未检查（--no-refresh）", "command": ""}
        else:
            results[name] = {"status": "untracked", "note": "来源类型未知", "command": ""}

    if jobs:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futures = {
                pool.submit(compare_upstream, name, record, path, timeout): name
                for name, record, path in jobs
            }
            for future in concurrent.futures.as_completed(futures):
                name = futures[future]
                try:
                    results[name] = future.result()
                except Exception as exc:  # noqa: BLE001 - report, don't crash
                    results[name] = {"status": "unknown", "note": str(exc)[:120], "command": ""}
    return results, ""


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

HTML_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title>Skill 审计清单 · Skill Curator</title>
<style>
  :root{
    --paper:#efe9dc; --paper-2:#faf6ec; --ink:#17150f; --ink-soft:#5a5445;
    --rule:#d6ccb8; --red:#b53227; --red-dark:#8d241b; --green:#2e6749;
    --amber:#9a6a12; --gold:#a07d2a;
    --display:"Bodoni 72","Didot","Songti SC","STSong",Georgia,serif;
    --serif:"Songti SC","STSong","Noto Serif CJK SC",Georgia,serif;
    --mono:"SFMono-Regular","SF Mono",Menlo,Consolas,"Courier New",monospace;
    --shadow:0 1px 0 rgba(23,21,15,.08),0 14px 36px -22px rgba(23,21,15,.45);
  }
  *{box-sizing:border-box}
  html{scroll-behavior:smooth}
  body{margin:0;padding-bottom:140px;color:var(--ink);font-family:var(--serif);
    background:radial-gradient(1200px 620px at 88% -12%,#fff9ea 0,transparent 62%),
      radial-gradient(900px 520px at -8% 108%,#e6dac2 0,transparent 58%),var(--paper);}
  body::before{content:"";position:fixed;inset:0;pointer-events:none;z-index:0;
    background:repeating-linear-gradient(to bottom,transparent 0 31px,rgba(23,21,15,.045) 31px 32px);
    mask-image:linear-gradient(to bottom,rgba(0,0,0,.5),rgba(0,0,0,.12));}
  .grain{position:fixed;inset:0;pointer-events:none;z-index:60;opacity:.18;mix-blend-mode:multiply;
    background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='220' height='220'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.82' numOctaves='3' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)' opacity='0.3'/%3E%3C/svg%3E");}
  .wrap{position:relative;z-index:1;max-width:1180px;margin:0 auto;padding:0 32px}
  .masthead{display:grid;grid-template-columns:1fr auto;gap:32px;align-items:end;
    padding:54px 0 24px;border-bottom:2px solid var(--ink);position:relative}
  .masthead::after{content:"";position:absolute;left:0;right:0;bottom:-7px;height:1px;background:var(--ink);opacity:.32}
  .eyebrow{font-family:var(--mono);font-size:10.5px;letter-spacing:.3em;text-transform:uppercase;color:var(--ink-soft);margin:0 0 16px}
  h1{font-family:var(--display);font-weight:400;font-size:clamp(48px,7vw,92px);line-height:.92;letter-spacing:-.025em;margin:0}
  h1 .accent{font-style:italic;color:var(--red);margin-left:.08em}
  .lede{font-size:15px;line-height:1.85;color:var(--ink-soft);max-width:640px;margin:18px 0 0}
  .lede strong{color:var(--ink);font-weight:600;border-bottom:2px solid var(--gold);padding-bottom:1px}
  .mast-right{display:flex;flex-direction:column;align-items:center;gap:14px;padding-bottom:6px}
  .stamp-big{width:130px;height:130px;border:2px solid var(--red);border-radius:50%;color:var(--red);
    display:grid;place-content:center;text-align:center;transform:rotate(-11deg);position:relative}
  .stamp-big::before{content:"";position:absolute;inset:6px;border:1px solid var(--red);border-radius:50%;opacity:.55}
  .stamp-big .num{font-family:var(--display);font-size:44px;line-height:1;display:block}
  .stamp-big .cap{font-family:var(--mono);font-size:8px;letter-spacing:.22em;line-height:1.6;margin-top:5px;display:block}
  .stamp-note{font-family:var(--mono);font-size:10px;line-height:1.7;letter-spacing:.06em;color:var(--ink-soft);text-align:center;margin:0}
  .stats{display:flex;gap:26px;flex-wrap:wrap;padding:18px 0 4px;font-family:var(--mono);font-size:11px;color:var(--ink-soft)}
  .stats b{font-family:var(--display);font-size:22px;font-weight:400;color:var(--ink);margin-right:4px}
  .stats .warn b{color:var(--amber)}
  .stats .del b{color:var(--red)}
  .toolbar{display:flex;flex-wrap:wrap;gap:14px 22px;align-items:center;justify-content:space-between;padding:16px 0 12px;border-top:1px solid var(--rule);border-bottom:1px solid var(--rule)}
  .search{flex:1;min-width:240px;display:flex;align-items:center;gap:10px}
  .search .mark{font-family:var(--mono);font-size:14px;color:var(--red)}
  .search input{width:100%;border:0;border-bottom:1px solid var(--ink);background:transparent;color:var(--ink);font-family:var(--mono);font-size:13px;padding:9px 2px;outline:none}
  .search input::placeholder{color:var(--ink-soft);opacity:.65}
  .search input:focus{border-bottom-color:var(--red)}
  .tool-right{display:flex;align-items:center;gap:16px;flex-wrap:wrap}
  .legend{display:flex;gap:16px;align-items:center;font-family:var(--mono);font-size:10.5px;color:var(--ink-soft)}
  .legend span{display:inline-flex;align-items:center;gap:6px}
  .legend i{width:10px;height:10px;border-radius:2px;display:inline-block}
  .legend .keep-dot{background:var(--green)}
  .legend .del-dot{background:transparent;border:1.5px solid var(--red)}
  .reset{font-family:var(--mono);font-size:10.5px;border:1px solid var(--rule);background:transparent;color:var(--ink-soft);padding:5px 11px;border-radius:99px;cursor:pointer}
  .reset:hover{border-color:var(--ink);color:var(--ink)}
  .card{background:var(--paper-2);border:1px solid var(--rule);border-top:3px solid var(--ink);padding:18px 22px 16px;margin:24px 0;box-shadow:var(--shadow);
    animation:rise .5s cubic-bezier(.2,.7,.2,1) both;animation-delay:calc(var(--i) * 60ms)}
  @keyframes rise{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
  .card-head{display:flex;align-items:flex-start;gap:14px;padding-bottom:10px;border-bottom:1px dashed var(--rule);margin-bottom:12px}
  .idx{font-family:var(--display);font-size:32px;line-height:.9;color:var(--red);min-width:52px}
  .card h2{font-size:21px;font-weight:600;margin:0}
  .en{font-family:var(--mono);font-size:9.5px;letter-spacing:.2em;color:var(--ink-soft);margin:5px 0 0;text-transform:uppercase}
  .card-actions{margin-left:auto;display:flex;gap:10px;align-items:center;font-family:var(--mono);font-size:11px;color:var(--ink-soft);white-space:nowrap}
  .link{background:none;border:0;font-family:var(--mono);font-size:11px;color:var(--ink-soft);cursor:pointer;padding:2px 3px;border-bottom:1px solid transparent}
  .link:hover{color:var(--red);border-bottom-color:var(--red)}
  .items{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:7px 22px}
  .item{display:grid;grid-template-columns:20px 1fr auto;gap:12px;align-items:center;padding:9px 10px;border:1px solid transparent;border-radius:3px;cursor:pointer;transition:background .18s,border-color .18s,transform .18s;position:relative}
  .item:hover{background:rgba(23,21,15,.04);transform:translateX(2px)}
  .item input{position:absolute;opacity:0;width:1px;height:1px}
  .box{width:18px;height:18px;border:1.5px solid var(--ink-soft);border-radius:2px;display:grid;place-items:center;transition:.18s}
  .box svg{width:13px;height:13px;color:#fff;opacity:0;transition:.18s}
  .item input:focus-visible + .box{outline:2px solid var(--gold);outline-offset:2px}
  .item input:disabled + .box{opacity:.55}
  .body{min-width:0}
  .top{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
  .name{font-family:var(--mono);font-size:13px}
  .badge{font-family:var(--mono);font-size:8.5px;letter-spacing:.06em;border:1px solid var(--rule);color:var(--ink-soft);padding:1px 6px;border-radius:99px;white-space:nowrap}
  .badge.plugin{border-color:rgba(181,50,39,.35);color:var(--red)}
  .badge.locked{border-color:rgba(160,125,42,.45);color:var(--gold)}
  .meta{display:block;font-family:var(--mono);font-size:10.5px;color:var(--ink-soft);margin-top:3px}
  .meta .none{opacity:.7}
  .up{display:inline-block;font-family:var(--mono);font-size:8.5px;letter-spacing:.04em;border-radius:99px;padding:0 6px;margin-left:6px;border:1px solid transparent;white-space:nowrap}
  .up.ok{color:var(--green);border-color:rgba(46,103,73,.35)}
  .up.new{color:var(--amber);border-color:rgba(154,106,18,.45)}
  .up.diff{color:var(--red);border-color:rgba(181,50,39,.35)}
  .up.unk{color:var(--ink-soft);border-color:var(--rule)}
  .stamp{font-family:var(--mono);font-size:9.5px;letter-spacing:.18em;color:var(--green);border:1.5px solid var(--green);padding:3px 6px;border-radius:2px;transform:rotate(-8deg) scale(.88);opacity:0;transition:.22s;margin-left:auto}
  .item.keep{background:linear-gradient(90deg,rgba(46,103,73,.10),rgba(46,103,73,.025));border-color:rgba(46,103,73,.4)}
  .item.keep .box{background:var(--green);border-color:var(--green)}
  .item.keep .box svg{opacity:1}
  .item.keep .stamp{opacity:1;transform:rotate(-8deg) scale(1)}
  .hidden{display:none !important}
  footer{margin:40px 0 18px;padding-top:16px;border-top:1px solid var(--rule);font-size:12.5px;line-height:1.9;color:var(--ink-soft)}
  footer h3{font-family:var(--mono);font-size:10px;letter-spacing:.2em;color:var(--ink);text-transform:uppercase;margin:0 0 8px}
  footer p{margin:0 0 6px}
  footer code{font-family:var(--mono);font-size:11px;background:rgba(23,21,15,.06);padding:1px 5px;border-radius:2px}
  .dock{position:fixed;left:0;right:0;bottom:0;z-index:50;display:flex;justify-content:space-between;align-items:center;gap:16px;padding:13px clamp(16px,4vw,40px);background:rgba(250,246,236,.9);backdrop-filter:blur(12px);border-top:1px solid var(--ink);box-shadow:0 -14px 34px -24px rgba(23,21,15,.55)}
  .counts{display:flex;gap:10px;align-items:baseline;font-family:var(--mono);font-size:12px;color:var(--ink-soft)}
  .counts b{font-family:var(--display);font-size:24px;font-weight:400;color:var(--ink);margin-right:3px}
  .counts .del b{color:var(--red)}
  .counts .total{border-left:1px solid var(--rule);padding-left:12px;margin-left:2px;font-size:10.5px}
  .dock-actions{display:flex;gap:8px;align-items:center}
  .btn{font-family:var(--mono);font-size:11.5px;letter-spacing:.05em;border:1px solid var(--ink);background:transparent;color:var(--ink);padding:9px 14px;border-radius:2px;cursor:pointer;transition:.18s}
  .btn:hover{background:var(--ink);color:var(--paper-2)}
  .btn.primary{background:var(--red);border-color:var(--red);color:#fff}
  .btn.primary:hover{background:var(--red-dark);border-color:var(--red-dark)}
  dialog{border:1px solid var(--ink);background:var(--paper-2);color:var(--ink);padding:0;max-width:800px;width:calc(100% - 32px);box-shadow:0 40px 100px -25px rgba(0,0,0,.6)}
  dialog::backdrop{background:rgba(23,21,15,.58);backdrop-filter:blur(3px)}
  .dlg-head{display:flex;justify-content:space-between;align-items:center;padding:16px 22px;border-bottom:2px solid var(--ink)}
  .dlg-head h3{margin:0;font-family:var(--display);font-size:23px;font-weight:400}
  .x{background:none;border:1px solid var(--ink);border-radius:2px;font-family:var(--mono);font-size:11px;padding:6px 10px;cursor:pointer;color:var(--ink)}
  .x:hover{background:var(--ink);color:var(--paper-2)}
  .dlg-body{padding:16px 22px 22px}
  .tabs{display:flex;gap:8px;margin-bottom:12px}
  .tab{font-family:var(--mono);font-size:11px;border:1px solid var(--rule);background:transparent;color:var(--ink-soft);padding:6px 10px;border-radius:2px;cursor:pointer}
  .tab.on{background:var(--ink);border-color:var(--ink);color:var(--paper-2)}
  .lede{font-size:13.5px;line-height:1.8;color:var(--ink-soft);margin:0 0 10px}
  .lede strong{color:var(--red)}
  .warn{display:block;margin:8px 0 12px;padding:9px 12px;border-left:3px solid var(--amber);background:rgba(154,106,18,.08);font-family:var(--mono);font-size:11.5px;color:var(--amber);line-height:1.6}
  .warn[hidden]{display:none}
  pre{background:#1b1915;color:#e9e1cf;margin:0 0 14px;padding:16px;border-radius:2px;overflow:auto;max-height:44vh;font-family:var(--mono);font-size:11.5px;line-height:1.65;white-space:pre-wrap;word-break:break-word}
  .dlg-actions{display:flex;gap:10px;flex-wrap:wrap}
  .dlg-note{font-family:var(--mono);font-size:10.5px;line-height:1.7;color:var(--ink-soft);margin:14px 0 0}
  .toast{position:fixed;left:50%;bottom:96px;transform:translateX(-50%) translateY(12px);background:var(--ink);color:var(--paper-2);font-family:var(--mono);font-size:12px;padding:9px 16px;border-radius:2px;opacity:0;pointer-events:none;transition:.25s;z-index:80}
  .toast.on{opacity:1;transform:translateX(-50%) translateY(0)}
  @media (max-width:720px){
    .wrap{padding:0 18px}.masthead{grid-template-columns:1fr;padding-top:32px}.mast-right{display:none}
    h1{font-size:52px}.dock{flex-direction:column;align-items:stretch;gap:10px}.counts{justify-content:center}
    .dock-actions{display:flex;gap:8px}.dock-actions .btn{flex:1;padding:10px 6px}
    .card-actions{flex-wrap:wrap;justify-content:flex-end}.items{grid-template-columns:1fr}
  }
  @media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important;scroll-behavior:auto!important}}
  @media print{body{background:#fff;padding-bottom:0}body::before,.grain,.toolbar,.dock,dialog{display:none!important}.card{box-shadow:none;break-inside:avoid;animation:none}.item{break-inside:avoid}}
</style>
</head>
<body>
<div class="grain" aria-hidden="true"></div>
<div class="wrap">
  <header class="masthead">
    <div>
      <p class="eyebrow">Skill Curator · Audit · __DATE__</p>
      <h1>Skill 审计<span class="accent">清单</span></h1>
      <p class="lede">
        统计窗口 <strong>__WINDOW__</strong>。窗口内使用过的技能默认勾选保留；
        未勾选的个人/项目技能会进入删除命令，但<strong>不会自动执行</strong>。
        插件内置技能在清单中只读，不会被删除，也不会卸载插件。
      </p>
    </div>
    <div class="mast-right">
      <div class="stamp-big"><span class="num" id="stampNum">0</span><span class="cap">TO<br>REVIEW</span></div>
      <p class="stamp-note">共 __TOTAL__ 个安装项<br>去重后 __UNIQUE__ 个技能名</p>
    </div>
  </header>

  <div class="stats">
    <span>安装项 <b id="totalN">0</b></span>
    <span>去重 <b id="uniqueN">0</b></span>
    <span>保留 <b id="keptN">0</b></span>
    <span class="del">可删候选 <b id="delN">0</b></span>
    <span>插件只读 <b id="pluginN">0</b></span>
    <span class="warn">可更新 <b id="upN">0</b></span>
    <span>数据截止 <b style="font-size:13px">__CUTOFF__</b></span>
  </div>

  <section class="toolbar">
    <label class="search">
      <span class="mark" aria-hidden="true">⌕</span>
      <input id="search" type="search" placeholder="筛选技能名 / 来源…" autocomplete="off" aria-label="筛选技能">
    </label>
    <div class="tool-right">
      <div class="legend" aria-hidden="true">
        <span><i class="keep-dot"></i>勾选 = 保留</span>
        <span><i class="del-dot"></i>未勾选 = 删除候选</span>
      </div>
      <button class="reset" id="resetBtn" type="button">↺ 恢复默认</button>
    </div>
  </section>

  <main id="groups"></main>

  <footer>
    <h3>统计口径与安全边界</h3>
    <p>使用记录来自 <code>~/.claude.json</code> 的 <code>skillUsage</code>（累计次数 + 最后使用时间）、<code>~/.claude/projects/**/*.jsonl</code>（通常保留约 35 天）和 <code>~/.claude/history.jsonl</code>（斜杠命令）。<code>skillUsage</code> 能补上早于会话记录保留期的最后使用时间，但不能给出窗口内的精确次数。</p>
    <p>更新状态：插件对比已安装版本与 marketplace 清单；个人技能对比 <code>~/.agents/.skill-lock.json</code> 记录的 GitHub 来源与本地 <code>SKILL.md</code>。只比较 SKILL.md，脚本和附件的改动不会体现在这里；<code>内容不同</code> 可能是上游更新，也可能是你本地改过。</p>
    <p>本页面不执行任何删除或更新。删除请使用 <code>apply_selection.py</code>，它会在删除前备份并逐个校验；插件技能在清单中只读，不能单独删除。</p>
    <p>注意：运行 <code>npx skills update</code> 或其他 skills CLI 命令时，CLI 可能会根据 lockfile 重新创建你之前删掉的符号链接。清理后如果再次运行它，请重新检查 <code>~/.claude/skills</code>。</p>
  </footer>
</div>

<div class="dock">
  <div class="counts" aria-live="polite">
    <span>保留 <b id="keptN2">0</b></span>
    <span class="del">可删 <b id="delN2">0</b></span>
    <span class="total">共 <b id="totalN2">0</b> 个安装项</span>
  </div>
  <div class="dock-actions">
    <button class="btn" id="keepAll" type="button">全部保留</button>
    <button class="btn" id="clearAll" type="button">全部清空</button>
    <button class="btn" id="exportBtn" type="button">导出选择</button>
    <button class="btn primary" id="cmdBtn" type="button">命令</button>
  </div>
</div>

<dialog id="dlg">
  <div class="dlg-head">
    <h3 id="dlgTitle">命令</h3>
    <button class="x" id="dlgClose" type="button">关闭</button>
  </div>
  <div class="dlg-body">
    <div class="tabs">
      <button class="tab on" data-tab="delete" type="button">删除命令</button>
      <button class="tab" data-tab="update" type="button">更新命令</button>
      <button class="tab" data-tab="json" type="button">选择 JSON</button>
    </div>
    <p class="lede" id="dlgLede"></p>
    <span class="warn" id="dlgWarn" hidden></span>
    <pre id="dlgPre"></pre>
    <div class="dlg-actions">
      <button class="btn primary" id="copyBtn" type="button">复制当前内容</button>
      <button class="btn" id="downloadBtn" type="button">下载</button>
    </div>
    <p class="dlg-note" id="dlgNote"></p>
  </div>
</dialog>
<div class="toast" id="toast"></div>

<script>
const DATA = __PAYLOAD__;
const SOURCE_LABEL = {personal:"个人目录", project:"项目", plugin:"插件"};
const STORE_KEY = "skill-curator.v1:" + DATA.generated_date + ":" + DATA.months;
const items = DATA.skills;
const byId = Object.fromEntries(items.map(x => [x.id, x]));
let state = {};

try {
  const saved = JSON.parse(localStorage.getItem(STORE_KEY) || "{}");
  items.forEach(x => { state[x.id] = (x.id in saved) ? !!saved[x.id] : !!x.default_keep; });
} catch (e) {
  items.forEach(x => { state[x.id] = !!x.default_keep; });
}

const groupsEl = document.getElementById("groups");
const searchEl = document.getElementById("search");
const dlg = document.getElementById("dlg");
const dlgPre = document.getElementById("dlgPre");
const dlgTitle = document.getElementById("dlgTitle");
const dlgLede = document.getElementById("dlgLede");
const dlgWarn = document.getElementById("dlgWarn");
const dlgNote = document.getElementById("dlgNote");
const copyBtn = document.getElementById("copyBtn");
const downloadBtn = document.getElementById("downloadBtn");
const toast = document.getElementById("toast");
let activeTab = "delete";

function esc(value) {
  return String(value).replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
}
function sourceBadge(x) {
  if (x.source === "plugin") return `<span class="badge plugin">插件${x.is_command ? " · 命令" : ""}</span>`;
  if (x.source === "project") return `<span class="badge">项目</span>`;
  return `<span class="badge">个人目录${x.is_command ? " · 命令" : ""}</span>`;
}
function updateBadge(x) {
  const map = {
    "up-to-date": ["ok","最新"], "update-available": ["new","有更新"],
    "differs": ["diff","内容不同"], "local": ["unk","本地来源"],
    "untracked": ["unk","未跟踪"], "offline": ["unk","未检查"]
  };
  const [cls, label] = map[x.update_status] || ["unk","未知"];
  return `<span class="up ${cls}" title="${esc(x.update_note || "")}">${label}</span>`;
}
function lastUsed(x) {
  return x.last_used ? "最后使用 · " + esc(x.last_used) : '最后使用 · <span class="none">可查记录中无</span>';
}
function itemHTML(x, showUpdate) {
  const locked = !!x.locked;
  const lockLabel = x.lock_reason === "self" ? "本工具" : "";
  const stampLabel = x.lock_reason === "plugin" ? "只读" : "保留";
  return `
    <label class="item ${state[x.id] ? "keep" : ""}" data-id="${esc(x.id)}" data-search="${esc((x.display + " " + x.source + " " + (x.plugin_name || "") + " " + (x.description || "")).toLowerCase())}">
      <input type="checkbox" data-id="${esc(x.id)}" ${state[x.id] ? "checked" : ""} ${locked ? "disabled" : ""} aria-label="保留 ${esc(x.display)}">
      <span class="box" aria-hidden="true"><svg viewBox="0 0 16 16"><path d="M3 8.5l3.2 3.2L13 4.5" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg></span>
      <span class="body">
        <span class="top">
          <span class="name">${esc(x.display)}</span>
          ${sourceBadge(x)}
          ${lockLabel ? `<span class="badge locked">${lockLabel}</span>` : ""}
          ${x.is_symlink ? '<span class="badge">↗ 链接</span>' : ""}
        </span>
        <span class="meta">${lastUsed(x)}${showUpdate && x.source !== "plugin" ? updateBadge(x) : ""}</span>
      </span>
      <span class="stamp" aria-hidden="true">${stampLabel}</span>
    </label>`;
}
function groupItems(key) {
  if (key === "personal") return items.filter(x => x.source === "personal");
  if (key.indexOf("project:") === 0) {
    const root = key.slice(8);
    return items.filter(x => x.source === "project" && x.root === root);
  }
  return [];
}
function cardSpecs() {
  const specs = [];
  const personal = items.filter(x => x.source === "personal");
  if (personal.length) specs.push({key:"personal", title:"个人 Skills", en:"Personal Skills", items:personal, actions:true});
  const roots = [...new Set(items.filter(x => x.source === "project").map(x => x.root))];
  roots.forEach(root => specs.push({
    key:"project:" + root, title:"项目 Skills", en:root,
    items: items.filter(x => x.source === "project" && x.root === root), actions:true
  }));
  const plugins = [...new Set(items.filter(x => x.source === "plugin").map(x => x.plugin_id))];
  plugins.forEach(pid => specs.push({
    key:"plugin:" + pid, title:(pid || "").split("@")[0] || "插件", en:pid || "",
    items: items.filter(x => x.source === "plugin" && x.plugin_id === pid),
    actions:false, plugin:true
  }));
  return specs;
}
function render() {
  const specs = cardSpecs();
  groupsEl.innerHTML = specs.map((spec, i) => {
    const first = spec.items[0] || {};
    return `
      <section class="card" style="--i:${i}">
        <div class="card-head">
          <span class="idx">${String(i + 1).padStart(2, "0")}</span>
          <div><h2>${esc(spec.title)}</h2><p class="en">${esc(spec.en)}</p></div>
          <div class="card-actions">
            ${spec.plugin ? updateBadge(first) : ""}
            <span data-gcount="${esc(spec.key)}"></span>
            ${spec.actions ? `<button class="link" data-group-keep="${esc(spec.key)}" type="button">全选</button>
            <button class="link" data-group-clear="${esc(spec.key)}" type="button">清空</button>` : ""}
          </div>
        </div>
        <div class="items">${spec.items.map(x => itemHTML(x, !spec.plugin)).join("")}</div>
      </section>`;
  }).join("");
  sync();
}
function updateCount() {
  const keys = new Set();
  items.forEach(x => {
    if (x.source === "plugin" && x.update_status === "update-available") keys.add("p:" + x.plugin_id);
    if (x.source !== "plugin" && (x.update_status === "update-available" || x.update_status === "differs")) keys.add("s:" + x.name);
  });
  return keys.size;
}
function sync() {
  const kept = items.filter(x => state[x.id]).length;
  const deletable = items.filter(x => !state[x.id] && x.source !== "plugin").length;
  const pluginCount = items.filter(x => x.source === "plugin").length;
  document.getElementById("totalN").textContent = items.length;
  document.getElementById("uniqueN").textContent = DATA.stats.unique_names;
  document.getElementById("keptN").textContent = kept;
  document.getElementById("delN").textContent = deletable;
  document.getElementById("pluginN").textContent = pluginCount;
  document.getElementById("upN").textContent = updateCount();
  document.getElementById("keptN2").textContent = kept;
  document.getElementById("delN2").textContent = deletable;
  document.getElementById("totalN2").textContent = items.length;
  document.getElementById("stampNum").textContent = deletable;
  document.querySelectorAll("[data-gcount]").forEach(el => {
    const list = groupItems(el.dataset.gcount);
    if (list.length) el.textContent = `${list.filter(x => state[x.id]).length}/${list.length} 保留`;
  });
}
function save() { try { localStorage.setItem(STORE_KEY, JSON.stringify(state)); } catch (e) {} }
function setItem(input) {
  state[input.dataset.id] = input.checked;
  input.closest(".item").classList.toggle("keep", input.checked);
  save(); sync();
}
function setGroup(key, value) {
  groupItems(key).filter(x => !x.locked).forEach(x => {
    state[x.id] = value;
    const input = groupsEl.querySelector(`input[data-id="${CSS.escape(x.id)}"]`);
    if (input) { input.checked = value; input.closest(".item").classList.toggle("keep", value); }
  });
  save(); sync();
}
function setAll(value) {
  items.filter(x => !x.locked).forEach(x => { state[x.id] = value; });
  groupsEl.querySelectorAll("input[type=checkbox]:not(:disabled)").forEach(input => {
    input.checked = value;
    input.closest(".item").classList.toggle("keep", value);
  });
  save(); sync();
}
function resetDefaults() {
  items.forEach(x => { state[x.id] = x.locked ? true : !!x.default_keep; });
  groupsEl.querySelectorAll("input[type=checkbox]").forEach(input => {
    const value = !!state[input.dataset.id];
    input.checked = value;
    input.closest(".item").classList.toggle("keep", value);
  });
  save(); sync();
}
groupsEl.addEventListener("change", e => {
  const input = e.target.closest('input[type="checkbox"]');
  if (input) setItem(input);
});
groupsEl.addEventListener("click", e => {
  const keep = e.target.closest("[data-group-keep]");
  const clear = e.target.closest("[data-group-clear]");
  if (keep) setGroup(keep.dataset.groupKeep, true);
  if (clear) setGroup(clear.dataset.groupClear, false);
});
document.getElementById("keepAll").addEventListener("click", () => setAll(true));
document.getElementById("clearAll").addEventListener("click", () => setAll(false));
document.getElementById("resetBtn").addEventListener("click", resetDefaults);
searchEl.addEventListener("input", () => {
  const q = searchEl.value.trim().toLowerCase();
  document.querySelectorAll(".item").forEach(el => el.classList.toggle("hidden", !!q && !el.dataset.search.includes(q)));
  document.querySelectorAll(".card").forEach(card => {
    const any = card.querySelectorAll(".item:not(.hidden)").length;
    card.classList.toggle("hidden", !!q && !any);
  });
});

function selectionObject() {
  return {
    tool: "skill-curator",
    generated_at: DATA.generated_at,
    window_months: DATA.months,
    cutoff: DATA.cutoff,
    skills: items.map(x => ({
      id: x.id, name: x.name, display: x.display, source: x.source,
      path: x.path, root: x.root, plugin_id: x.plugin_id,
      is_symlink: x.is_symlink, is_command: x.is_command,
      keep: !!state[x.id], locked: !!x.locked
    }))
  };
}
function deleteScript() {
  const roots = [...new Set(items.filter(x => !state[x.id] && (x.source === "personal" || x.source === "project")).map(x => x.root))];
  const lines = ["#!/usr/bin/env bash", "# 由 skill-curator 生成。推荐改用 apply_selection.py（自动备份、逐个校验）。", "# 先把下面的备份命令执行一遍："];
  roots.forEach(root => lines.push(`cp -R "${root}" "${root}.bak.$(date +%Y%m%d-%H%M%S)"`));
  lines.push("", "# ── 删除个人 / 项目技能 ──");
  let count = 0;
  items.forEach(x => {
    if (state[x.id] || x.source === "plugin") return;
    count += 1;
    lines.push(`rm -rf "${x.path}"${x.is_symlink ? "   # 符号链接，只删链接" : ""}`);
  });
  if (!count) lines.push("# （没有需要删除的个人或项目技能）");
  lines.push("", "# 插件技能在清单中只读，未包含在删除命令里。");
  return lines.join("\n");
}
function updateScript() {
  const lines = ["#!/usr/bin/env bash", "# 更新命令。执行前请确认；插件更新后需要重启 Claude Code。"];
  const plugins = items.filter(x => x.update_status === "update-available" && x.plugin_id);
  const seen = new Set();
  plugins.forEach(x => {
    if (seen.has(x.plugin_id)) return;
    seen.add(x.plugin_id);
    lines.push(`claude plugin update ${x.plugin_id}`);
  });
  const skills = items.filter(x => x.update_status === "differs");
  if (skills.length) {
    lines.push("", "# 个人技能：先对比再更新");
    skills.forEach(x => lines.push(`npx skills update ${x.name} -g   # ${x.update_note}`));
  }
  if (!plugins.length && !skills.length) lines.push("# （没有检测到可更新项）");
  return lines.join("\n");
}
function currentContent() {
  if (activeTab === "delete") return deleteScript();
  if (activeTab === "update") return updateScript();
  return JSON.stringify(selectionObject(), null, 2);
}
function openDialog(tab) {
  activeTab = tab || "delete";
  document.querySelectorAll(".tab").forEach(t => t.classList.toggle("on", t.dataset.tab === activeTab));
  dlgTitle.textContent = activeTab === "delete" ? "删除命令" : activeTab === "update" ? "更新命令" : "选择 JSON";
  dlgPre.textContent = currentContent();
  const del = items.filter(x => !state[x.id] && x.source !== "plugin").length;
  const deletableTotal = items.filter(x => x.source !== "plugin").length;
  const plugins = items.filter(x => x.source === "plugin").length;
  dlgLede.innerHTML = activeTab === "delete"
    ? `将删除 <strong>${del}</strong> 个个人/项目技能；<strong>${plugins}</strong> 个插件技能在清单中只读，不会删除。`
    : activeTab === "update"
      ? `检测到 <strong>${updateCount()}</strong> 个需要人工确认的更新项。`
      : `复制这段 JSON 保存为文件，或直接贴回 Claude。`;
  dlgWarn.hidden = !(activeTab === "delete" && del === deletableTotal && deletableTotal > 0);
  dlgWarn.textContent = dlgWarn.hidden ? "" : "⚠ 当前所有个人/项目技能都未勾选，命令会删除它们，请务必先备份。";
  dlgNote.textContent = activeTab === "delete"
    ? "推荐运行：python3 scripts/apply_selection.py --selection <json>，先 dry-run，再加 --apply --yes。"
    : "本页面不会自动执行这些命令。";
  dlg.showModal();
}
document.querySelectorAll(".tab").forEach(tab => tab.addEventListener("click", () => {
  activeTab = tab.dataset.tab;
  document.querySelectorAll(".tab").forEach(t => t.classList.toggle("on", t === tab));
  dlgTitle.textContent = activeTab === "delete" ? "删除命令" : activeTab === "update" ? "更新命令" : "选择 JSON";
  dlgPre.textContent = currentContent();
}));
document.getElementById("cmdBtn").addEventListener("click", () => openDialog("delete"));
document.getElementById("exportBtn").addEventListener("click", () => {
  const text = JSON.stringify(selectionObject(), null, 2);
  const blob = new Blob([text], {type:"application/json;charset=utf-8"});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "skill-selection-" + DATA.generated_date + ".json";
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1500);
  copyText(text);
  toast.textContent = "已下载并复制选择 JSON";
  toast.classList.add("on");
  setTimeout(() => toast.classList.remove("on"), 2200);
});
document.getElementById("dlgClose").addEventListener("click", () => dlg.close());
dlg.addEventListener("click", e => { if (e.target === dlg) dlg.close(); });
copyBtn.addEventListener("click", () => { copyText(dlgPre.textContent); copyBtn.textContent = "已复制 ✓"; setTimeout(() => copyBtn.textContent = "复制当前内容", 1500); });
downloadBtn.addEventListener("click", () => {
  const text = dlgPre.textContent;
  const ext = activeTab === "json" ? "json" : "sh";
  const blob = new Blob([text], {type:"text/plain;charset=utf-8"});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "skill-curator-" + activeTab + "." + ext;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1500);
});
async function copyText(text) {
  try { await navigator.clipboard.writeText(text); }
  catch (e) {
    const ta = document.createElement("textarea");
    ta.value = text; document.body.appendChild(ta); ta.select();
    document.execCommand("copy"); ta.remove();
  }
}
render();
</script>
</body>
</html>
"""


def build_payload(config: Path, args) -> dict:
    now = dt.datetime.now()
    cutoff = now - dt.timedelta(days=args.months * 30 + (args.months // 2))
    entries = discover(config, args.project, not args.no_plugins)
    events = collect_events(config)
    usage = build_usage(events, cutoff)
    had_config_usage = merge_config_usage(config, usage, cutoff)

    plugin_status, plugin_warning = check_plugins(config, not args.no_refresh, args.refresh_timeout)
    lock_status, lock_warning = check_locked_skills(config, entries, not args.no_refresh, args.refresh_timeout)

    skills = []
    for entry in entries:
        used = usage.get(entry["name"], {})
        last = used.get("last")
        in_window = bool(last and last >= cutoff)
        is_self = entry["name"] == SELF_NAME and entry["source"] == "personal"
        is_plugin = entry["source"] == "plugin"
        # Plugin skills cannot be removed individually, so they are read-only:
        # checking them has no effect except documenting that they are wanted.
        locked = is_self or is_plugin
        lock_reason = "self" if is_self else ("plugin" if is_plugin else None)
        if entry["source"] == "plugin":
            status = plugin_status.get(entry["plugin_id"], {"status": "unknown", "note": "无插件状态", "command": ""})
        elif entry["source"] == "personal":
            status = lock_status.get(entry["name"], {"status": "untracked", "note": "不在 skill lockfile 中", "command": ""})
        else:
            status = {"status": "unknown", "note": "项目内技能，未跟踪来源", "command": ""}
        skills.append({
            **entry,
            "last_used": last.strftime("%Y-%m-%d %H:%M") if last else None,
            "used_in_window": in_window,
            "default_keep": in_window or locked,
            "locked": locked,
            "lock_reason": lock_reason,
            "update_status": status["status"],
            "update_note": status.get("note", ""),
            "update_command": status.get("command", ""),
        })

    skills.sort(key=lambda x: (SOURCE_ORDER.get(x["source"], 9), x["display"].lower()))
    unique_names = {x["name"] for x in skills}
    candidates = [x for x in skills if not x["default_keep"] and x["source"] != "plugin"]
    plugin_unchecked = [x for x in skills if not x["default_keep"] and x["source"] == "plugin"]
    update_keys = set()
    for item in skills:
        if item["source"] == "plugin" and item["update_status"] == "update-available":
            update_keys.add(("plugin", item["plugin_id"]))
        elif item["source"] != "plugin" and item["update_status"] in ("update-available", "differs"):
            update_keys.add(("skill", item["name"]))
    warnings = [w for w in (plugin_warning, lock_warning) if w]
    if not events:
        warnings.append("未找到会话记录或历史记录，使用次数可能不准确")
    if not had_config_usage:
        warnings.append("未找到 ~/.claude.json skillUsage，6 个月前的最后使用时间可能缺失")

    return {
        "tool": "skill-curator",
        "generated_at": now.isoformat(timespec="seconds"),
        "generated_date": now.strftime("%Y-%m-%d"),
        "months": args.months,
        "cutoff": cutoff.strftime("%Y-%m-%d"),
        "skills": skills,
        "stats": {
            "total": len(skills),
            "unique_names": len(unique_names),
            "personal": sum(1 for x in skills if x["source"] == "personal"),
            "project": sum(1 for x in skills if x["source"] == "project"),
            "plugin": sum(1 for x in skills if x["source"] == "plugin"),
            "default_keep": sum(1 for x in skills if x["default_keep"]),
            "candidates": len(candidates),
            "plugin_unchecked": len(plugin_unchecked),
            "updates": len(update_keys),
        },
        "warnings": warnings,
        "refresh": not args.no_refresh,
    }


def render_html(payload: dict, config: Path) -> str:
    window = f"{payload['cutoff']} — {payload['generated_date']}"
    html = HTML_TEMPLATE
    html = html.replace("__PAYLOAD__", json.dumps(payload, ensure_ascii=False).replace("</", "<\\/"))
    html = html.replace("__DATE__", payload["generated_at"][:10])
    html = html.replace("__WINDOW__", window)
    html = html.replace("__TOTAL__", str(payload["stats"]["total"]))
    html = html.replace("__UNIQUE__", str(payload["stats"]["unique_names"]))
    html = html.replace("__KEEP__", str(payload["stats"]["default_keep"]))
    html = html.replace("__CUTOFF__", payload["cutoff"])
    return html


def write_selection(payload: dict, path: Path) -> None:
    selection = {
        "tool": "skill-curator",
        "generated_at": payload["generated_at"],
        "window_months": payload["months"],
        "cutoff": payload["cutoff"],
        "skills": [
            {
                "id": x["id"], "name": x["name"], "display": x["display"],
                "source": x["source"], "path": x["path"], "root": x["root"],
                "plugin_id": x["plugin_id"], "is_symlink": x["is_symlink"],
                "is_command": x["is_command"], "keep": x["default_keep"],
                "locked": x["locked"], "lock_reason": x.get("lock_reason"),
            }
            for x in payload["skills"]
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(selection, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Audit installed Claude Code skills and generate an HTML checklist.")
    parser.add_argument("--months", type=int, default=6, help="usage window in months (default: 6)")
    parser.add_argument("--output", default=None, help="HTML output path")
    parser.add_argument("--project", action="append", default=[], help="project root to scan for .claude/skills (repeatable; default: cwd)")
    parser.add_argument("--no-project", action="store_true", help="skip project-level skills")
    parser.add_argument("--no-plugins", action="store_true", help="skip plugin skills")
    parser.add_argument("--no-refresh", action="store_true", help="skip network update checks")
    parser.add_argument("--refresh-timeout", type=int, default=45, help="timeout in seconds for marketplace refresh (default: 45)")
    parser.add_argument("--selection-out", default=None, help="also write the default selection JSON to this path")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv or sys.argv[1:])
    if args.no_project:
        args.project = []
    elif not args.project:
        args.project = [os.getcwd()]

    config = config_dir()
    if not (config / "skills").is_dir():
        print(f"error: no skills directory at {config / 'skills'}", file=sys.stderr)
        return 2

    payload = build_payload(config, args)
    output = Path(args.output).expanduser() if args.output else Path.cwd() / f"skill-audit-{dt.datetime.now():%Y%m%d-%H%M%S}.html"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_html(payload, config), encoding="utf-8")

    if args.selection_out:
        write_selection(payload, Path(args.selection_out).expanduser())

    stats = payload["stats"]
    print(json.dumps({
        "output": str(output),
        "total": stats["total"],
        "default_keep": stats["default_keep"],
        "candidates": stats["candidates"],
        "updates": stats["updates"],
        "refresh": payload["refresh"],
        "warnings": payload["warnings"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
