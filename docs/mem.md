# rig mem

`rig mem` searches and checks the notes of your agents and the pages of `~/thoughts`.
Its hooks give an agent your profile and the notes that fit a prompt, and deny a tool call that names a private path in a work folder.
The folder that you run it from decides which notes it shows.

## Commands

| Command | What it does |
|---|---|
| `rig mem search [-n N] <words>...` | Prints two ranked lists, `Memories` and `Thoughts`, with at most `N` results each (default 5). A file matches when its name or its text holds any of the words. |
| `rig mem check` | Lists each note that names a missing `~/` path or that no `MEMORY.md` of its project lists. Lists each page of `~/thoughts/global/*/page-map.md` that was edited after its "Checked" date. It changes nothing. |
| `rig mem scope <note> shared\|private` | Moves a note between `~/memory/shared/projects/<project>/` and `~/memory/private/projects/<project>/`. It removes the line of the note from each `MEMORY.md` of the project that the note leaves. |
| `rig mem status` | Shows the state of the folder list and of the profile, and what the hooks did. It names no path and no note. |
| `rig mem hook start\|prompt\|compact --cli claude\|codex\|gemini` | Answers one hook of an agent CLI. See [Hooks](#hooks). |
| `rig mem hook guard --cli claude\|codex` | Answers the hook that runs before a tool call. See [The guard](#the-guard). |

Exit codes:

- `0`: a result, a finished check, or a note on the wanted side.
- `1`: `search` found nothing, or `scope` found no such note.
- `2`: wrong usage, a bad folder list, a note that `scope` cannot move, or a page that `check` could not read.

`status` and `hook` always exit with `0`.

## Layout of the notes

```
~/memory/
  shared/projects/<project>/    shared notes
  private/projects/<project>/   private notes
  private/pages/                private pages
  private/folders.txt           the folder list
~/.claude/projects/<name>/memory/   the note folders of Claude
```

`rig mem` reads each `.md` file below `~/memory/shared` and `~/memory/private`, and in each Claude note folder.
It does not follow a link at `<name>` or at `memory`: a note is found by its real project folder.
When such a link leads to a folder outside `~/.claude/projects` and `~/memory`, its notes are in no result.
It never reads `MEMORY.md` or `README.md` as a note.

A note in a subfolder of a project can be in the `MEMORY.md` of its own folder or of any folder above it, up to the project folder.
The link in the line is the path from the folder of that `MEMORY.md`, for example `(sub/note.md)`.

## Scope of a note

`rig mem` takes the first rule that fits:

1. Below an `exclude` path: never read.
2. Below `~/memory/private` or a `private` path: private.
3. Below `~/memory/shared`: shared.
4. In a Claude note folder of a `shared` path, or of a folder below it: shared.
5. All else: private.

A page of `~/thoughts` is private when it is below a `private` path or in a private Claude note folder. Else it is shared.

When a note or a page is a link, the rules apply to the place of the link and to its target.
It is never read when one of the two is below an `exclude` path, and it is private when one of the two is private.
A file that has a shared path and a private link to it is in the list one time, with its shared path.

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

## Hooks

An agent CLI runs `rig mem hook <word> --cli <name>` and gives it the hook data as JSON on stdin.
The hook reads `cwd`, `session_id` and `hook_event_name` from it.

| Word | What it does |
|---|---|
| `start` | Prints [the profile](#the-profile) when `source` is `startup`, `clear` or `compact`. With `compact`, the session can get each note again. It removes the data of sessions that are more than 30 days old. |
| `prompt` | Reads `prompt` and prints at most 3 notes that fit it. |
| `compact` | Prints nothing. The session can get each note again. |
| `guard` | Runs before a tool call, for Claude and Codex. It [denies a private path](#the-guard) and logs each opened note. |

A hook prints nothing or one JSON object, `{"hookSpecificOutput": {"hookEventName": ..., "additionalContext": ...}}`.
A denial of `guard` has `"permissionDecision": "deny"` and `permissionDecisionReason` in place of `additionalContext`. `guard` never prints `allow`.
It exits with `0` also after a failure, and it stops after 1 second.
A folder list that cannot be read makes each hook print nothing, so `guard` then allows each call.

Set `RIG_MEM_OFF=1` to turn off the profile and the recall of notes. With no value or an empty value they are on.
The hooks still remove old session data, and a session can still get each note again after a compaction.
`guard` stays on: it still denies and still logs each opened note.
Set `RIG_MEM_HOME` to a folder to use it in place of your home folder.

Small models such as Haiku can ignore the notes, also when a note bears on the task.

### Which notes a prompt gets

- The notes come from the ones that [the current folder sees](#what-each-folder-sees). A scratch folder gets shared notes only.
- A note must have at least 4 different words of the prompt in its name or description, or all 3 when the prompt has only 3 words that count. A prompt with fewer than 3 words that count gets no notes. Common English words do not count, and two forms of one word, such as `test` and `tests`, count as one word.
- A note of the current repo ranks higher, also from a worktree of the repo.
- A session gets each note one time.
- The text has at most 1,800 characters, and each description at most 300.
- Only the first 4,000 characters of the prompt count, and in them only the first 40 different words that count. Text in `<system-reminder>` or `<hook_context>` does not count, and a `<task-notification>` message gets no notes.

## The guard

`guard` denies a tool call when the session is in a folder that sees shared notes only, and the call names one of these paths:

- A `private` path of the folder list, or a path below it.
- A path below `~/memory`, except `~/memory/shared` and `~/memory/profile.md`. `~/memory` itself and the folder list are denied.
- The Claude note folder of a project below a `private` path, when it is a real folder and not a link.

It reads the fields `command`, `file_path`, `path`, `notebook_path` and `pattern` of the call, and the file lines of a Codex patch.
It follows `..` and links, also for a file that does not exist.
It does not read the text that a call writes into a file.
A shell command that only talks about a private path, for example in a commit message, is also denied.

The guard stops accidents and is not a sandbox.
A `cd` in one step, a script that opens a file, or a wide search such as `rg x ~` can still reach private files.
It also does not find:

- A shell word with no `/`, such as `rg x secret` in the parent folder of `secret`.
- A path typed with another upper or lower case.
- A glob or brace form of a path, such as `~/mem*/private` or `~/{memory,x}/private`.
- A path in a command so long that the check takes more than 1 second.

In each folder, `guard` logs a call that names a note that exists, below `~/memory/shared`, `~/memory/private` or in a Claude note folder.
A call of `Write`, `Edit`, `NotebookEdit`, `apply_patch` or `Glob` does not open a note, and a denied call opens none.
Gemini has no guard, so its opened notes are not counted.

## The profile

`~/memory/profile.md` holds what each session must know about you, in at most 2,000 characters.
A longer profile is not printed, and `rig mem status` shows that it is too long.

```
I like short answers.
I work in Python and keep each change small.
Before you ask the user for a fact, run rig mem search <words>.
```

## Status

```
folder list: ok
profile: present (131 characters)
30 days: 2 of 5 notes shown, 1 opened, 1 search, 3 never shown
gemini: opened notes are not counted, it has no guard
claude: last recall 2026-05-01 09:30, 2 notes; last error none
codex: last recall never; last error none
gemini: last recall never; last error none
```

`folder list` is `ok`, `missing` or `bad`. The counts are of shared notes only.

## State and logs

The hooks write to `~/.local/state/rig/mem/`:

- `sessions/<session>/<note>`: one empty file for each note that a session got. Both names are SHA-256 hashes.
- `log/claude.jsonl`, `log/codex.jsonl`, `log/gemini.jsonl`, `log/search.jsonl` and `log/unknown.jsonl`: one JSON object on each line, below 4 KB.

| Field | Contents |
|---|---|
| `time` | Seconds since 1970. |
| `event` | `start`, `prompt`, `compact`, `search`, `opened` or `unknown`. The error of a `guard` call has `guard`. |
| `session` | The session id, at most 80 characters. |
| `folder` | `private`, `scratch` or `work`. |
| `notes` | The paths of the notes. The path of a private note is the word `private`. |
| `ms` | The time that the hook took. |
| `error` | The type of an error, in place of `session`, `folder`, `notes` and `ms`. |

A log holds no prompt text, no search words and no error message.
