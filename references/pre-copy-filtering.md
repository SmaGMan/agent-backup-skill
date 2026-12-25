# Pre-copy filtering procedure

The native-Git approach below has been exercised in isolated mirror fixtures. Verify live-source behavior and deployment separately.

## 1. Freeze the baseline

Copy scripts/tests to a self-owned staging directory and retain baseline hashes. Inspect mirror, sanitation, scanner and chunking boundaries. Preserve approved includes/excludes. Use the actual embedded mirror Python in fixtures rather than a separately reimplemented copier.

## 2. Remove repeated filesystem probes

Count `Path.is_dir()` calls over many rules and paths. Remove unused type probes from per-pattern matching or cache genuinely needed type information once per path. Assert a linear probe budget and compare old/new custom-filter decisions, including hard exclusions, directory prefixes and included descendants. Keep timing claims confined to the measured section.

## 3. Match Git rules natively

Initialize temporary Git metadata and run one persistent `git check-ignore --no-index -z -v --non-matching --stdin` against the source worktree. The source need not be a Git repository. Isolate inherited Git variables, global/system config and `core.excludesFile`; do not accidentally apply source `info/exclude` or its index. `--no-index` intentionally applies ignore rules even to tracked source files: document that policy.

Use NUL-delimited requests and four-field responses; validate the returned path and distinguish negated rules from ignored matches. Enable flushing, bound waits and close/reap the worker on all exits. Assert constant subprocess count, not a process per file.

Keep priority: hard exclusions → explicit includes → custom excludes → `.gitignore`. The user-approved `cache/scratch/` exclusion is hard: prune it before descent, ignore-rule reads or file selection, and never let `includes.txt` restore it. Traverse other ignored parents when explicitly included descendants require it, while excluding unrelated siblings. Prune excluded trees before reading ignore rules. Preserve the custom matcher instead of replacing its syntax with Git syntax.

## 4. Fail before destination cleanup

Finish selection and ignore validation before replacing the previous mirror. Reject unreadable/nonregular/symlink rule files and Git failures or warnings rather than treating them as empty rules. Do not traverse directory symlinks or the nested destination. Keep temporary checker metadata out of useful backup contents. Preflight protects the destination against selection failure but does not make a live-tree backup atomic; selected paths consume memory proportional to eligible files.

## 5. Verify and deliver

Build RED→GREEN tests for nested/anchored rules, negation, escapes, `**`, directory-only rules, spaces/newlines, tracked files, inherited Git config, includes through ignored parents, custom pruning, symlinks, unreadable rules and worker failure. Assert ignored payloads never reach copying/chunking, `cache/scratch/` is pruned even with a force-include and an unsafe nested `.gitignore`, and selection failures preserve an existing destination sentinel. Label `.gitignore` exclusions separately in the audit log.

Run `python3 -B -m unittest discover -s tests -v` with isolated HOME/TMPDIR and a whitelisted environment, plus `bash -n scripts/backup.sh`. Compare scanner/sanitation sections and run existing secret-redaction regressions; preserve approved false-positive exceptions rather than inventing a new scanner policy.

Review final hashes and diff before installation. Report fixture execution, live-source checks, installation and full backup/push as separate stages. A blocked live check supplies no evidence about live-tree compatibility.
