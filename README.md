# Agent Skill Manager

`skillctl` manages one portable, curated set of global skills for Codex and
Claude. Source repositories stay intact under `sources/`; agents receive one
filesystem link per enabled skill.

The repository intentionally keeps agent discovery directories flat. Logical
grouping such as `engineering/android-official` lives in `manifest.json` and in
CLI output, while each target contains `<target>/<skill-name>` directly.

## Requirements

- Python 3.10 or newer
- Git
- Windows, Linux, or macOS
- PowerShell is only required when using `skillctl.ps1`

Link implementation:

- Windows: directory junctions (no Developer Mode required)
- Linux and macOS: directory symlinks

## Managed targets

| Agent | Global target |
| --- | --- |
| Codex | `~/.agents/skills` |
| Claude | `~/.claude/skills` |

Codex documents `~/.agents/skills` as the user-level local skill location and
supports linked skill folders. See the
[official OpenAI skill documentation](https://learn.chatgpt.com/docs/build-skills).

## First setup on a new machine

Clone this manager repository, then run:

```powershell
# Windows
.\skillctl.cmd setup

# Or, when PowerShell script execution is enabled
.\skillctl.ps1 setup
```

```sh
# Linux or macOS
chmod +x ./skillctl
./skillctl setup
```

`setup` clones any missing source repositories using the URL and branch in
`manifest.json`, validates every selected `SKILL.md`, and creates links for all
enabled targets. Use `--agent codex` or `--agent claude` to operate on only one
target.

## Daily commands

```text
skillctl catalog                  List configured collections and skills
skillctl plan                     Preview link changes
skillctl sync                     Apply manifest changes
skillctl status                   Show local repository and link state
skillctl doctor                   Validate repos, metadata, collisions, and links
skillctl update --check           Fetch and report available upstream changes
skillctl update                   Fast-forward sources, validate, and sync
skillctl disable <name>           Persistently exclude a skill and remove its links
skillctl enable <name>            Re-enable an excluded skill and recreate its links
skillctl clean                    Remove only links owned by skillctl
```

Every mutating link command supports target selection with `--agent`. `plan`,
`sync`, and `clean` support dry-run behavior (`plan` is always read-only;
`sync --dry-run` and `clean --dry-run` are explicit).

## Selection policy

The initial manifest installs 46 skills:

- 20 explicitly selected skills from Google's Android repository;
- all 17 skills under the community Android repository's `.github/skills`;
- five explicitly selected Amplitude product skills;
- four explicitly selected Borghei analytics/product skills.

The community Android collection uses `"include": "all"`, so a newly published
upstream skill becomes desired after a manual update. Explicit collections,
including Google's, do not automatically grow.

`discover-opportunities` is kept in the requested set, but it expects Amplitude
analytics data and tools. `doctor` reports this as a non-blocking warning because
the current product analytics stack is Firebase.

## Disable or remove a skill

Use the CLI when possible:

```sh
./skillctl disable play-policy-insights
./skillctl enable play-policy-insights
```

This writes the skill path to or removes it from the collection's `exclude`
array, then synchronizes both agent targets. The exclusion is part of
`manifest.json`, so it can be committed and carried to another machine.

You can edit `manifest.json` manually and run `skillctl sync` instead. Deleting
only the filesystem link is temporary: the next sync recreates it while the
manifest still enables the skill.

## Add another source repository

Add a source under `sources` in `manifest.json`, then add a collection that
references it. `skillctl` supports two catalog strategies:

- `codex-plugin`: read explicit skill paths from a plugin manifest;
- `scan`: recursively find `SKILL.md` below one or more constrained roots.

Use `"include": "all"` for a trusted collection that should grow with upstream,
or list exact relative skill directory paths for a fixed allowlist. A later
`skillctl setup` clones the new source; `skillctl update` keeps following its
configured latest branch.

## Update safety

Updates are never scheduled or automatic:

1. `skillctl update --check` fetches the configured branch and reports ahead /
   behind counts without changing a working tree.
2. `skillctl update` refuses dirty repositories and unexpected branches.
3. Updates use fast-forward-only Git merges.
4. Skills are revalidated before links are synchronized.

Because links expose source changes immediately, review upstream changes before
running the mutating update command.

## Ownership and cleanup safety

Runtime ownership is recorded in `.skillctl/state.json` (gitignored). `skillctl`
removes a path only when all of these remain true:

- the path was recorded as tool-managed;
- it is still a junction or symlink;
- it still resolves to the recorded source directory.

Real files/directories, unmanaged links, retargeted links, source repositories,
and built-in agent content are never removed by `sync` or `clean`.

## Repository layout

```text
.
├── manifest.json
├── skillctl.py
├── skillctl.cmd
├── skillctl.ps1
├── skillctl
├── tests/
└── sources/                 # gitignored working trees
    ├── android-official/
    ├── android-community/
    ├── amplitude/
    └── borghei/
```
