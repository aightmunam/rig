# rig mem

Use `rig mem search <words>` to find agent notes and pages in `~/thoughts`.
The current folder determines which notes you can see.

## Set up

1. Define [shared, private, scratch and excluded paths](#the-folder-list) before you move notes.
2. Write an optional [profile](mem-hooks.md#the-profile) for new sessions.
3. [Install the hooks](mem-hooks.md#install-the-hooks) for the CLIs you use. Check them with `rig mem install --check`.
4. Preview the [Claude note moves](mem-link.md#link-the-notes-of-claude) with `rig mem link --dry-run`. Review the counts before you run `rig mem link`.
5. To share notes across machines, [set up a private remote](mem-sync.md). Moving a note to private storage leaves any previously pushed copy in Git history.

## Commands

| Command | What it does |
|---|---|
| `rig mem search [-n N] <words>...` | Prints two ranked lists, `Memories` and `Thoughts`, with at most `N` results each (default 5). A file matches when its name or its text holds any of the words. |
| `rig mem check` | Reports missing paths, unlisted notes and stale pages. See [What check reports](mem-access.md#what-check-reports). |
| `rig mem scope <note> shared\|private` | Moves a note between `~/memory/shared/projects/<project>/` and `~/memory/private/projects/<project>/`. It takes the note out of each `MEMORY.md` of the project that the note leaves. See [Index lines](mem-link.md#index-lines). |
| `rig mem install [--check] [claude\|codex\|gemini ...]` | Adds the hooks to the config of the agent CLIs. See [Install the hooks](mem-hooks.md#install-the-hooks). |
| `rig mem uninstall` | Removes those hooks. |
| `rig mem link [--dry-run]` | Moves the note folders of Claude to `~/memory` and leaves links. See [Link the notes of Claude](mem-link.md#link-the-notes-of-claude). |
| `rig mem unlink` | Puts the note folders of Claude back. A note that would become shared there stays private in `~/memory`. |
| `rig mem sync [-m <message>]` | Pushes and pulls the shared side of `~/memory`. See [Sync the shared side](mem-sync.md#sync-the-shared-side). |
| `rig mem status` | Shows the state of the folder list, the profile, the links, the sync and the hooks, and what the hooks did. It names no path and no note. |
| `rig mem hook start\|prompt\|compact --cli claude\|codex\|gemini` | Answers one hook of an agent CLI. See [Hooks](mem-hooks.md#hooks). |
| `rig mem hook guard --cli claude\|codex` | Answers the hook that runs before a tool call. See [The guard](mem-hooks.md#the-guard). |

Exit codes:

- `0`: a result, a finished check, or a note on the wanted side.
- `1`: `search` found nothing, `scope` found no such note, `install --check` found a hook that is not in order, or a `git` step of `sync` failed.
- `2`: Invalid arguments, a bad folder list or a refused sync. This also covers unreadable pages, config write failures and note move conflicts.
  A stale shared link or private notes without a folder list during `unlink` also return `2`.
  Only one of `scope`, `link` and `unlink` can run at a time. A concurrent call returns `2`.
- `75`: `sync` waited too long for another sync.

`status` and `hook` always exit with `0`.

## What each folder sees

| Current folder | `search` and `check` show | `scope` can move |
|---|---|---|
| A `private` path or below, or `~` itself | shared and private notes | each note |
| A `scratch` path or below | shared and private notes, each private one marked `[private]` | each note |
| All other folders, including folders that no longer exist | shared notes only | shared notes only |

In the last row, a private note looks the same as a note that does not exist.
`rig mem scope <note> private` is the exception: it stops with an error when the private side has a note at the same place.

## The folder list

`~/memory/private/folders.txt` holds one folder on each line: a word, then a path that starts with `/` or `~/`.
The words are `shared`, `private`, `scratch` and `exclude`. `#` starts a comment, so a path cannot contain it.

```
shared  ~/code
shared  ~/notes-tools
private ~/code/diary     # inside a shared folder, and still private
scratch ~/tmp/sessions
exclude ~/.claude/projects/-home-me-code-old-app/memory
```

With no list file, each note outside `~/memory/shared` is private, and each folder except `~` sees shared notes only.
A line that `rig mem` cannot read stops each command with exit code 2.

Write each path with the same upper and lower case as the folder has.
A mistyped path protects nothing, so check each `private` line.
`rig mem` compares names, so a folder rule still applies to Claude notes after you remove the folder.

See [note locations and scope rules](mem-access.md) for path matching, links and long Claude folder names.
See [status and logs](mem-hooks.md#status) to diagnose missing notes or hooks.
