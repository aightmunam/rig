# Agent hooks and diagnostics

[Back to rig mem](mem.md)

## Install the hooks

```sh
rig mem install           # all three CLIs
rig mem install codex     # one CLI
rig mem install --check   # change nothing, and list what is not in order
rig mem uninstall         # remove the hooks from all three
```

| CLI | File | Events |
|---|---|---|
| Claude | `~/.claude/settings.json` | `SessionStart`, `UserPromptSubmit`, `PreToolUse` |
| Codex | `~/.codex/hooks.json` | `SessionStart`, `UserPromptSubmit`, `PreToolUse` |
| Gemini | `~/.gemini/settings.json` | `SessionStart`, `BeforeAgent`, `PreCompress` |

Each hook runs `"$HOME/.nix-profile/bin/rig" mem hook <word> --cli <name> || true`.
If your `rig` is at another place, set `RIG_MEM_BIN` to its full path. The file must have the name `rig`.
`install` first checks that this `rig` has a `mem` command.

`install` keeps your other hooks where they are and adds its own after them.
A second run changes nothing. A run after an update of a hook replaces that hook where it is.
Before it changes a file, it saves a copy as `<file>.before-mem-<date>-<time>`.
When the file is a link, it writes the file that the link leads to.

Codex runs a new hook only after you trust it. Start `codex` and trust the hooks in `/hooks`.
Until then, `install --check` and `status` say `not trusted`. They see that Codex has a trust entry for the place of the hook, not that the entry fits the current command.

`install --check` prints one line for each hook that is not in order, for example `codex PreToolUse: missing`.
The words are `missing`, `changed` and `not trusted`.

`uninstall` removes only the hooks of `rig mem`.
Codex stores trust by the position of a hook, so `uninstall` moves no hook of another tool.
When another hook or group comes after ours, a hook that runs `true` or an empty group stays in our place.

## Hooks

An agent CLI runs `rig mem hook <word> --cli <name>` and gives it the hook data as JSON on stdin.
The hook reads `cwd`, `session_id` and `hook_event_name` from it.

| Word | What it does |
|---|---|
| `start` | Prints [the profile](#the-profile) when `source` is `startup`, `clear` or `compact`. With `compact`, the session can get each note again. It removes the data of sessions that are more than 30 days old. For Claude, it then [links the note folders](mem-link.md#link-the-notes-of-claude) of new projects. |
| `prompt` | Reads `prompt` and prints at most 3 notes that fit it. |
| `compact` | Prints nothing. The session can get each note again. |
| `guard` | Runs before a tool call, for Claude and Codex. It [denies a private path](#the-guard) and logs each opened note. |

A hook prints nothing or one JSON object, `{"hookSpecificOutput": {"hookEventName": ..., "additionalContext": ...}}`.
A denial of `guard` has `"permissionDecision": "deny"` and `permissionDecisionReason` in place of `additionalContext`. `guard` never prints `allow`.
It exits with `0` also after a failure, and it stops after 1 second.
A folder list that cannot be read makes each hook print nothing, so `guard` then allows each call.

Set `RIG_MEM_OFF=1` to turn off the profile and the recall of notes. With no value or an empty value they are on.
The hooks still remove old session data and link new note folders, and a session can still get each note again after a compaction.
`guard` stays on: it still denies and still logs each opened note.
Set `RIG_MEM_HOME` to a folder to use it in place of your home folder.

Small models such as Haiku can ignore the notes, also when a note bears on the task.

### Which notes a prompt gets

- The notes come from the ones that [the current folder sees](mem.md#what-each-folder-sees). A scratch folder gets shared notes only.
- The name or description must match at least four distinct prompt words. With exactly three words, all three must match. Shorter prompts get no notes. The count excludes common English words and treats forms such as `test` and `tests` as one word.
- A note of the current repo ranks higher, also from a worktree of the repo.
- A session gets each note one time.
- The text has at most 1,800 characters, and each description at most 300.
- Only the first 4,000 characters of the prompt count, and in them only the first 40 different words that count. Text in `<system-reminder>` or `<hook_context>` does not count, and a `<task-notification>` message gets no notes.

## The guard

`guard` denies a tool call when the session is in a folder that sees shared notes only, and the call names one of these paths:

- A `private` path of the folder list, or a path below it.
- `~/memory` itself and all paths below it, including the folder list, except `~/memory/shared` and `~/memory/profile.md`.
- A real Claude note folder for a project under a `private` path. The guard also denies links inside that folder. For paths through those links, it checks the destination.

It reads the fields `command`, `file_path`, `path`, `notebook_path` and `pattern` of the call, and the file lines of a Codex patch.
It follows `..` and links, also for a file that does not exist.
It does not read the text that a call writes into a file.
A shell command that only talks about a private path, for example in a commit message, is also denied.

The guard stops accidents and is not a sandbox.
A `cd` in one step, a script that opens a file, or a wide search such as `rg x ~` can still reach private files.
It also does not find:

- A shell word with no `/`, such as `rg x secret` in the parent folder of `secret`.
- A path typed with another upper or lower case, or in another Unicode form.
- A path from a shell variable other than `$HOME`, or from a command, such as `$PWD/x`, `$(pwd)/x` or `$P/x`.
- A flag with no space before its path, such as `-f/path` or `-C/path`.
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
notes outside ~/memory: 0
last sync: 2026-05-01T07:00:00+00:00 ok
claude hooks: installed
codex hooks: not trusted
gemini hooks: installed
```

`folder list` is `ok`, `missing` or `bad`. The counts are of shared notes only.
`last sync` is `never`, or the time with `ok` or `failed at <step>`.
The hooks of a CLI are `installed`, `missing`, `changed`, `not trusted` or `cannot be read`.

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
