# rig mem

`rig mem` searches and checks the notes of your agents and the pages of `~/thoughts`.
The folder that you run it from decides which notes it shows.

## Commands

| Command | What it does |
|---|---|
| `rig mem search [-n N] <words>...` | Prints two ranked lists, `Memories` and `Thoughts`, with at most `N` results each (default 5). A file matches when its name or its text holds any of the words. |
| `rig mem check` | Lists each note that names a missing `~/` path or that its `MEMORY.md` does not list. Lists each page of `~/thoughts/global/*/page-map.md` that was edited after its "Checked" date. It changes nothing. |
| `rig mem scope <note> shared\|private` | Moves a note between `~/memory/shared/projects/<project>/` and `~/memory/private/projects/<project>/`. It removes the line of the note from the `MEMORY.md` that the note leaves. |

Exit codes:

- `0`: a result, a finished check, or a note on the wanted side.
- `1`: `search` found nothing, or `scope` found no such note.
- `2`: wrong usage, a bad folder list, a note that `scope` cannot move, or a page that `check` could not read.

## Layout of the notes

```
~/memory/
  shared/projects/<project>/    shared notes
  private/projects/<project>/   private notes
  private/pages/                private pages
  private/folders.txt           the folder list
~/.claude/projects/<name>/memory/   the note folders of Claude
```

`rig mem` reads each `.md` file below `~/memory/shared` and `~/memory/private`, and in each Claude note folder that is not a link.
It never reads `MEMORY.md` or `README.md` as a note.

## Scope of a note

`rig mem` follows links first, then takes the first rule that fits:

1. Below an `exclude` path: never read.
2. Below `~/memory/private` or a `private` path: private.
3. Below `~/memory/shared`: shared.
4. In a Claude note folder of a `shared` path, or of a folder below it: shared.
5. All else: private.

A page of `~/thoughts` is private when it is below a `private` path, or when it links to a private note.

## What each folder sees

| Current folder | `search` and `check` show | `scope` can move |
|---|---|---|
| A `private` path or below, or `~` itself | shared and private notes | each note |
| A `scratch` path or below | shared and private notes, each private one marked `[private]` | each note |
| All other folders, also one that was deleted | shared notes only | shared notes only |

In the last row, a private note looks the same as a note that does not exist.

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
A path that does not exist has no effect, so check each `private` line for typos.

## Limit of the Claude folder names

Claude names a note folder after its project path, with each character outside `A-Z`, `a-z` and `0-9` changed to `-`.
The name `-home-me-code-diary-tools` can stand for `~/code/diary-tools`, `~/code/diary/tools` or `~/code/diary.tools`.
When a name fits a `private` or `scratch` path and also a `shared` path, `rig mem` takes it as private.
So a shared project whose name starts with the name of a private folder, plus `-`, counts as private.
