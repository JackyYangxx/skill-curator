---
name: skill-curator
description: Audit, clean up, and update installed Claude Code skills. Use this skill whenever the user says they have too many skills, asks which skills they haven't used, wants to review or delete unused skills, asks whether their skills are outdated, mentions a skill inventory/audit/cleanup, or wants a periodic skills review — even if they don't use the words "curator" or "audit". It scans local session history and plugin metadata, generates a single-file HTML checklist (6-month usage window by default) with update status, backs up before deleting, and never uninstalls plugins or deletes without explicit confirmation.
---

# Skill Curator

Manage the skills installed in Claude Code: find the ones that haven't been used, let the user decide what to keep, delete the rest safely, and surface skills whose source has changed upstream.

The heavy lifting lives in two scripts. `audit_skills.py` is read-only: it scans, checks for updates, and writes an HTML checklist. `apply_selection.py` is the only thing that deletes, and it backs up first.

## Safety contract

These rules are not optional; they are what makes the tool safe to run on someone's machine.

- Generate the checklist first. Never delete based on a guess about what the user wants.
- Only delete after the user has reviewed the HTML and exported a selection, and after they confirm the dry-run plan.
- Back up every skills root before the first deletion. `apply_selection.py` does this automatically.
- Never delete plugin-provided skills. They cannot be removed individually; uninstalling the plugin would also remove skills the user kept. Report them instead.
- Never uninstall a plugin to remove a single skill.
- Never update skills or plugins without asking. Plugin updates also require restarting Claude Code.
- Never delete `skill-curator` itself.
- If the selection file is incomplete or doesn't match the audit, re-export instead of guessing.

## Workflow

### 1. Confirm scope

Defaults are usually right: user-level skills, the current project's `.claude/skills`, plugin skills, and a 6-month usage window. Ask only if the user's request suggests something else (for example, "only my personal skills" or "the last year").

### 2. Run the audit

```bash
SKILL_DIR="$HOME/.claude/skills/skill-curator"
HTML="$HOME/skill-audit-$(date +%Y%m%d-%H%M).html"
python3 "$SKILL_DIR/scripts/audit_skills.py" --months 6 --output "$HTML"
```

If the skill is installed somewhere else, replace `SKILL_DIR` with the directory containing this `SKILL.md`.

The script refreshes marketplace metadata and compares upstream `SKILL.md` files by default, so it needs network access. Add `--no-refresh` for a fast offline run. Other useful flags:

- `--project /path/to/project` (repeatable) to include project-level skills other than the current directory
- `--no-project` or `--no-plugins` to narrow the scope
- `--selection-out /path.json` to also write the default selection, useful for automation

It prints a JSON summary with the output path, totals, and any warnings. If the skill count looks wrong, read the warnings before continuing.

### 3. Open the checklist and let the user decide

```bash
open "$HTML"        # macOS
xdg-open "$HTML"    # Linux
```

Explain the page briefly:

- Checked means keep; unchecked means deletion candidate.
- The default is "used within the window" plus the curator itself.
- Update badges: `最新`, `有更新`, `内容不同`, `未知`, `本地来源`, `未跟踪`.
- `内容不同` can mean upstream changed or the user edited the file locally; it needs a human look.
- Plugin skills are read-only. Their checkboxes are disabled because they cannot be removed individually; the page still shows their usage and update status.

Wait for the user to review. Do not rush them.

### 4. Read the exported selection

The page has an **导出选择** button. It downloads `skill-selection-<date>.json` (usually to `~/Downloads`) and copies the same JSON to the clipboard.

Ask the user to click it, then read the newest matching file:

```bash
ls -t ~/Downloads/skill-selection-*.json | head -1
```

If they paste the JSON into the chat instead, write it to a temporary file and use that path.

Validate before acting:

- `tool` is `skill-curator`
- `skills` is an array
- every audited skill in the HTML is present
- the keep/delete counts match what the user described

If anything is off, ask them to re-export. Do not fill gaps from memory.

### 5. Dry-run, confirm, then apply

```bash
python3 "$SKILL_DIR/scripts/apply_selection.py" --selection "$SELECTION"
```

Show the user the planned deletions, the skipped plugin skills, and the backup path. Ask explicitly: "确认删除这 N 个吗？备份会写到 ..."

Only after they confirm:

```bash
python3 "$SKILL_DIR/scripts/apply_selection.py" --selection "$SELECTION" --apply --yes
```

The script backs up each skills root, deletes one item at a time, re-checks that each path is gone, and stops reporting failures if any occur. Keep the backup until the user confirms everything still works.

### 6. Review updates

The page's **更新命令** tab lists what it found:

- Plugins: `claude plugin update <plugin@marketplace>`
- Lockfile-managed personal skills: `npx skills update <name> -g`
- Local or untracked skills: no command; check the source manually

Ask before running any of them. A plugin update requires restarting Claude Code. For `内容不同`, suggest diffing the local `SKILL.md` against the upstream file before updating, since the difference may be the user's own edit.

### 7. Report

Give a short summary:

- HTML path and window
- kept / deleted / skipped (plugin) counts
- backup path
- updates run or still pending
- reminder to restart Claude Code if plugins changed

## What the audit measures

- **Usage**: `~/.claude.json` → `skillUsage` (cumulative count + last-used timestamp), plus `Skill` tool calls and `<command-name>` blocks in `~/.claude/projects/**/*.jsonl`, plus slash commands in `~/.claude/history.jsonl`. `skillUsage` is what makes a 6-month window reliable even though transcripts are retained for only ~35 days. Names are matched by basename, so `superpowers:brainstorming` and `brainstorming` count as the same skill.
- **Plugin updates**: installed version from `installed_plugins.json` vs. the marketplace manifest version. If the manifest has no version, it tries the local marketplace git commit.
- **Personal skill updates**: `~/.agents/.skill-lock.json` records the GitHub source and skill path; the script fetches the upstream `SKILL.md` and compares its hash with the local file.
- **Caveats**: session transcripts are usually retained for about 35 days, so "no record" does not mean "never used". Update checks compare only `SKILL.md`; changes in bundled scripts or references are not detected. A network failure shows as `未知`, not as "up to date".
- **The skills CLI can undo deletions**: running `npx skills update` or other skills CLI commands may recreate symlinks from `~/.agents/.skill-lock.json`, including skills the user deleted earlier. If the user runs it after cleanup, re-check `~/.claude/skills`.

## Selection JSON

```json
{
  "tool": "skill-curator",
  "window_months": 6,
  "cutoff": "2026-06-02",
  "skills": [
    {
      "name": "pdf",
      "display": "pdf",
      "source": "personal",
      "path": "/Users/.../.claude/skills/pdf",
      "root": "/Users/.../.claude/skills",
      "plugin_id": null,
      "is_symlink": false,
      "is_command": false,
      "keep": false,
      "locked": false
    }
  ]
}
```

`apply_selection.py` refuses paths that are not direct children of a known skills root, refuses plugin sources, and refuses to delete the curator.

## Troubleshooting

- **`no skills directory`**: check `CLAUDE_CONFIG_DIR`; the default is `~/.claude`.
- **Update status is `未知` everywhere**: the machine may be offline or GitHub raw may be blocked. The checklist still works; run with `--no-refresh` to skip the delay.
- **A skill is missing from the page**: it may live in a project `.claude/skills` that wasn't passed with `--project`, or in a plugin that isn't in `installed_plugins.json`.
- **The user changed their mind after exporting**: re-run the audit and re-export; the page's localStorage key includes the audit date, so a new run starts from fresh defaults.
- **A deletion failed**: stop, keep the backup, and inspect the path. Do not retry with broader paths.
