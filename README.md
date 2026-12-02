# skill-curator

A Claude Code skill for auditing and curating installed skills.

It scans personal, project, and plugin skills, estimates usage over a 6-month window, checks for updates, and generates a single-file HTML checklist. You decide what to keep. It never deletes or updates anything without explicit confirmation.

## What it does

- Inventories `~/.claude/skills`, `<project>/.claude/skills`, and installed plugins.
- Merges usage from `~/.claude.json` → `skillUsage`, session transcripts (`~/.claude/projects/**/*.jsonl`), and slash-command history (`~/.claude/history.jsonl`).
- Checks plugin versions against marketplace manifests, and compares upstream `SKILL.md` for skills tracked in `~/.agents/.skill-lock.json`.
- Produces an HTML checklist: checked = keep, unchecked = deletion candidate. You can search, select by group, export a `skill-selection.json`, and preview delete/update commands.
- Applies a selection with `scripts/apply_selection.py`: dry-run by default, full backup before the first deletion, one-by-one deletion with per-item verification.
- Plugin-provided skills are read-only (they cannot be removed individually), and the curator never deletes itself.

## Install

Clone the repo somewhere and link or copy it into your personal skills directory:

```bash
git clone https://github.com/JackyYangxx/skill-curator.git ~/Documents/skill-curator
mkdir -p ~/.claude/skills
ln -s ~/Documents/skill-curator ~/.claude/skills/skill-curator
```

Or copy it:

```bash
cp -R ~/Documents/skill-curator ~/.claude/skills/skill-curator
```

Restart Claude Code so the skill list refreshes.

## Usage

Invoke it explicitly:

```text
/skill-curator
```

Or just describe the task:

- "帮我清理一下半年没用的 skills"
- "看看我安装的 skills 有没有更新"
- "skills 太多了，先给我一个清单，我确认后再删"

Typical flow:

1. The skill runs `scripts/audit_skills.py` and opens an HTML checklist.
2. You review it and click **导出选择** (export selection).
3. Give the downloaded `skill-selection-*.json` back to Claude.
4. Claude runs `scripts/apply_selection.py` as a dry run and shows the planned deletions plus the backup path.
5. Only after you confirm does it delete, one item at a time, verifying each path.

## Requirements

- Python 3.8+
- Claude Code
- `claude` CLI for plugin update checks (optional; the audit falls back gracefully)
- Network access for update checks; add `--no-refresh` for an offline run

## Files

```text
SKILL.md
scripts/audit_skills.py
scripts/apply_selection.py
evals/evals.json
```

## Notes and limitations

- The audit itself is read-only.
- Session transcripts are typically retained for about 35 days. `~/.claude.json` → `skillUsage` supplies older last-used timestamps, but "no record" still does not prove a skill was never used.
- Update checks compare `SKILL.md` only; changes in bundled scripts or references are not detected.
- `claude plugin marketplace update` can be slow. If it times out, the checklist warns and uses cached marketplace metadata; re-run later for fresher version data.
- Personal skills that are not in `~/.agents/.skill-lock.json` are marked as untracked and need a manual update check.
- Running `npx skills update` can recreate symlinks from `~/.agents/.skill-lock.json`, including skills you deleted earlier. Re-check `~/.claude/skills` after running it.
