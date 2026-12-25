# Agent State Backup Skill

Reusable Hermes Agent skill for backing up `/opt/data` into a private GitHub repository while keeping this skill itself publishable in a public repository.

## What it backs up

By default the backup script copies most of `/opt/data` into `/opt/data/git/agent-state-backup`, then removes/redacts secrets before commit and push.

Known explicit excludes are stored in the skill repo's `excludes.txt` file, not in the backup repo. Current defaults:

- `auth.json`
- `google_client_secret.json`
- `google_token.json`
- `keys/`
- `/opt/data/git/` — all local git repositories, including this public skill repo and the private backup repo
- `/opt/data/cache/scratch/` — volatile temporary workspaces; pruned before traversal/copy and not force-includable
- local runtime files for this skill
- `cache/uv/` — rebuildable uv package downloads under `/opt/data/cache/uv/`; other cache directories and application state are unaffected

For `/opt/hermes`, `scripts/generate-hermes-patch.py` compares against the matching published Docker image, not a Git checkout. The first run downloads and verifies layers, then the cached file hashes and original bytes allow offline patch creation. See [image selection, cache and patch-only checks](SKILL.md#image-patch-baseline). Apply an image-based patch to a copy of that image's tree, not the upstream Git revision.

Exclude rules affect future snapshots only: they do not delete the live cache or erase older backup history. The `/opt/hermes` customization-patch generator separately excludes its entire root `tools/` and `uv-cache/` trees; this does not exclude `/opt/data/tools/` from state backups.

Do not add broad state directories such as `sessions/` to `excludes.txt` unless the user explicitly asks to stop backing them up.

The script also removes standalone key/token/secret files and redacts `TELEGRAM_BOT_TOKEN`, `GITHUB_TOKEN`, `GH_TOKEN`, and other common secret variables in text config files.

## Pre-copy filtering

The mirror applies `.gitignore` files **before copying payloads**, using native
`git check-ignore --no-index` semantics, including nested rules, anchored patterns,
negation, escapes and `**`. The source need not be a Git repository. This is a
backup policy, not `git status`: **tracked source files are also omitted when a
`.gitignore` rule matches**. Source `.git/info/exclude`, global ignore files and
inherited Git configuration/environment are deliberately not consulted.

Priority remains: hard `.git`/bytecode/`cache/scratch/` exclusions, then `includes.txt` overrides,
then custom `excludes.txt` rules, then `.gitignore`. Includes override both kinds
of soft exclusions; `cache/scratch/` is a hard exclusion and cannot be force-included.
An explicitly included descendant keeps its parent traversal
open even if the parent is ignored; unrelated ignored siblings remain excluded.
The existing custom-pattern syntax is unchanged (it is not Git's syntax).

`cache/scratch/` is pruned before entering that subtree: its files and nested
`.gitignore` rules are not enumerated, checked or copied. Custom-excluded directory trees are pruned before ignore checks. Native matching
uses two Git subprocesses per mirror (temporary repository initialization and one
persistent NUL-delimited checker), not a subprocess per path. The temporary Git
metadata never modifies the source repository. Per-pattern `Path.is_dir()` calls
have been removed; file-type checks no longer multiply by the number of rules.

The complete selection/ignore preflight finishes before the previous destination
contents are removed. Git failures/warnings and unreadable or non-regular
`.gitignore` files abort the mirror; symlinked rule files are rejected rather than
followed outside the source. Directory symlinks are not traversed (existing copy
behavior is unchanged). Pruned subtrees do not require reading their ignore files.
The selected path list uses memory proportional to eligible files. As before,
this is a live-tree backup rather than an atomic filesystem snapshot; avoid
changing rules while a backup is running.

Ignored entries are recorded under `.gitignore` in `excluded.txt`. Redaction,
secret-scanner gates, chunking and restore behavior remain unchanged, including
the approved path exceptions from `includes.txt`. The root `state.db` and
`profiles/*/state.db` (one profile directory) are backed up unchanged.
Scanner findings there, including real secrets, do not block the backup.
Never add real credentials to `includes.txt`.

## Quick start

```bash
cd /path/to/agent-state-backup-skill
./scripts/initialize.sh
./scripts/backup.sh
```

`initialize.sh` will ask for the private backup repo URL if it is not configured yet.

Recommended private repo URL formats:

```text
git@github.com:OWNER/agent-state-backup.git
https://github.com/OWNER/agent-state-backup.git
```

## GitHub auth

Preferred auth methods:

1. `gh auth login` if GitHub CLI is installed.
2. SSH key added to GitHub.
3. Fine-grained PAT scoped only to the private backup repo and public skill repo.

Do not paste tokens into Telegram. Enter them only in a local terminal/device flow.

## Cron

During initialization, the script offers to create a Hermes cron job. Default schedule:

```cron
5 2 * * *
```

That is 02:05 UTC daily.

The job runs in `--no-agent` mode. On success it stays silent. On error it emits a concise message and writes a local `last_error.log`.

## Backup

```bash
./scripts/backup.sh
```

The script:

- mirrors `/opt/data` into `/opt/data/git/agent-state-backup`, respecting `./excludes.txt` from this skill repo;
- removes known secrets;
- redacts `.env` and common config assignments;
- runs `gitleaks` every time;
- runs `trufflehog` before the first push from this skill checkout;
- commits as `backup YYYY-MM-DD HH:MM UTC`;
- pushes to `origin`.

Scanner binaries are installed locally to `./bin/` if missing. `./bin/` is ignored by git.

## Restore

```bash
./scripts/restore.sh
```

The restore script shows recent backup commits, asks which one to restore, checks it out, and copies files back to `/opt/data`.

Restore uses `excluded.txt` from the selected backup commit as the snapshot-specific audit trail for manual follow-up. The skill repo's current `excludes.txt` is for future backup runs only, not for deciding what an old snapshot contained.

Secrets are preserved from the current machine where possible. For example, if current `/opt/data/.env` has `TELEGRAM_BOT_TOKEN`, restore will not overwrite that value with a redacted or empty value from backup.

After restore, manually re-add intentionally excluded secrets:

- GitHub auth / SSH keys if needed;
- model provider API keys;
- Telegram bot token;
- Google OAuth token/client secret files;
- any files listed in `excluded.txt`.

## Risk note

This workflow intentionally favors broad state recovery over a strict allowlist. There remains a non-zero risk that an unknown secret format could leak. The scripts reduce that risk with explicit excludes, heuristic redaction, `gitleaks`, and `trufflehog`.
