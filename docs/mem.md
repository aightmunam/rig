# rig mem

`rig mem` searches and checks the notes of your agents and the pages of `~/thoughts`.
Its hooks give an agent your profile and the notes that fit a prompt, and deny a tool call that names a private path in a work folder.
The folder that you run it from decides which notes it shows.
It can also keep the notes of Claude in `~/memory` and sync the shared ones with a private repo of yours.

## Set up

1. Write [the folder list](#the-folder-list) and [the profile](#the-profile).
2. Run [`rig mem install`](#install-the-hooks) to add the hooks to your agent CLIs.
3. Run [`rig mem link`](#link-the-notes-of-claude) to move the notes of Claude to `~/memory`.
4. To keep the shared notes on another machine too, [set up the sync](#sync-the-shared-side).

## Commands

| Command | What it does |
|---|---|
| `rig mem search [-n N] <words>...` | Prints two ranked lists, `Memories` and `Thoughts`, with at most `N` results each (default 5). A file matches when its name or its text holds any of the words. |
| `rig mem check` | Lists each note that names a missing `~/` path or that no `MEMORY.md` of its project lists. Lists each page of `~/thoughts/global/*/page-map.md` that was edited after its "Checked" date. The helper `~/.agents/bin/atl` reads the date of the last edit. Without it, the note checks still run, but the command prints `could not be read` for each page and exits with `2`. It changes nothing. |
| `rig mem scope <note> shared\|private` | Moves a note between `~/memory/shared/projects/<project>/` and `~/memory/private/projects/<project>/`. It takes the note out of each `MEMORY.md` of the project that the note leaves. See [Index lines](#index-lines). |
| `rig mem install [--check] [claude\|codex\|gemini ...]` | Adds the hooks to the config of the agent CLIs. See [Install the hooks](#install-the-hooks). |
| `rig mem uninstall` | Removes those hooks. |
| `rig mem link [--dry-run]` | Moves the note folders of Claude to `~/memory` and leaves links. See [Link the notes of Claude](#link-the-notes-of-claude). |
| `rig mem unlink` | Puts the note folders of Claude back. A note that would become shared there stays private in `~/memory`. |
| `rig mem sync [-m <message>]` | Pushes and pulls the shared side of `~/memory`. See [Sync the shared side](#sync-the-shared-side). |
| `rig mem status` | Shows the state of the folder list, the profile, the links, the sync and the hooks, and what the hooks did. It names no path and no note. |
| `rig mem hook start\|prompt\|compact --cli claude\|codex\|gemini` | Answers one hook of an agent CLI. See [Hooks](#hooks). |
| `rig mem hook guard --cli claude\|codex` | Answers the hook that runs before a tool call. See [The guard](#the-guard). |

Exit codes:

- `0`: a result, a finished check, or a note on the wanted side.
- `1`: `search` found nothing, `scope` found no such note, `install --check` found a hook that is not in order, or a `git` step of `sync` failed.
- `2`: wrong usage, a bad folder list, a note that `scope` or `link` cannot move, a folder that is linked to the shared side and not shared, an `unlink` with private notes and no folder list, a page that `check` could not read, a config that `install` cannot change, a `sync` that is refused, or a `scope`, `link` or `unlink` while another one of them runs.
- `75`: `sync` waited too long for another sync.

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

## Index lines

When `scope` or `link` moves a note to the other side, it takes the note out of each `MEMORY.md` that the note leaves.
These stay as they are, with no message: a `MEMORY.md` below an `exclude` path, a private `MEMORY.md` that is a link to any file, and a private `MEMORY.md` when you run `link`, or `scope` in a folder that does not see private notes.
A `MEMORY.md` that is a link to a private file is private.
A line that links only this note goes.
A line that also links other notes, such as `- Trees: [oak](oak.md) needs sun; [elm](elm.md)`, keeps them when all of these are true:

- `; ` splits the line into parts, and each part links exactly one note.
- The link of each part that stays is the path of a file below the folder of the `MEMORY.md`, spelled as on the disk. A file that the run may not see counts as missing. An encoded path (`my%20elm.md`), an absolute path, a path with `~` or `..` and the path of a missing file do not count.
- Each part after the first starts with the link of its note.
- The parts that stay do not have the name of a file that leaves, without its extension, as a word. `rig mem` also looks in the text without percent codes.

`rig mem` then removes the parts of the note that leaves. It also removes the text before the first link (`Trees: `), because that text can be about any of the notes.
The line above becomes `- [elm](elm.md)` when `oak.md` moves.

Else `rig mem` is not sure which text is about which note, so it removes the whole line.
`scope` and `link` then print the index and the other notes of the line, and you add a line for each of them again.
They do not print a link that holds the name of a file that leaves, and the link of a session start prints nothing. `rig mem check` lists each note that lost its line as `not in MEMORY.md`.

A link whose path has a `)` is not seen as a link to another note, so that note can lose its line with no message.
A `MEMORY.md` that itself moves to the private side keeps its lines.

### Lines that can still tell about a note

A line with no link to the note stays, also when it can tell about a note that went to the private side.
After a move to the private side, `scope` and `link` name these lines in each `MEMORY.md` of the shared project, with the numbers they have then:

```
~/memory/shared/projects/app/MEMORY.md: lines 3, 7 can still tell about a note that went to the private side. Correct them
```

A line is named when one of these is true:

- It holds the file name of the note, without its extension, as a whole word, such as `[[pay]]`, `` `pay.md` `` or `~/notes/pay.md`. Upper and lower case do not matter. `rig mem` also looks without percent codes and without the `\` of Markdown escapes.
- For `scope` only: it holds the `name` of the note from its frontmatter. `link` looks for file names only, because it can run in a folder that cannot read the note.
- It is indented deeper than a line from which this run took the link of the note, with no line of the same or a smaller indent between them. Blank lines do not count.

`rig mem` changes none of these lines, so read and correct them. It prints no text of a line and no name of a note.
These messages do not look in a `MEMORY.md` that is not shared, and do not name it.
The link of a session start names no line.

## Scope of a note

`rig mem` takes the first rule that fits:

1. Below an `exclude` path: never read.
2. Below `~/memory/private` or a `private` path: private.
3. Below `~/memory/shared`: shared.
4. In a Claude note folder of a `shared` path, or of a folder below it: shared.
5. All else: private.

A Claude folder name has a `-` for each `/`, so rule 4 cannot tell a folder below a path from a folder with a longer name.
When `~/x/app` is `shared` and `~/x/app-secret` is not in the list, the Claude notes of `~/x/app-secret` count as shared.
Add the line `private ~/x/app-secret` to keep them private.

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
The line of a deleted folder still counts for its Claude notes, because `rig mem` compares names.

## Limit of the Claude folder names

Claude names a note folder after its project path, in Unicode form NFC, with each character outside `A-Z`, `a-z` and `0-9` changed to `-`.
A character above U+FFFF, such as most emoji, gives two `-`.
A name of more than 200 characters is cut to its first 200, and gets `-` and a hash of the path. `rig mem` uses the same rule.
The name `-home-me-code-diary-tools` can stand for `~/code/diary-tools`, `~/code/diary/tools` or `~/code/diary.tools`.
When a name fits a `private` or `scratch` path and also a `shared` path, `rig mem` takes it as private.
So a shared project whose name starts with the name of a private folder, plus `-`, counts as private.

A hash hides the rest of a cut name. After a listed path whose name has 200 or more characters, `rig mem` cannot see if a cut name stands for a folder below that path or for another folder.
It again takes the private side. When the first 200 characters are the same:

- For a `private` or `scratch` path, the cut name counts as below it.
- For a `shared` path, only the name of that path counts. So a folder below such a path is private.

When the name of the listed path has less than 200 characters, a cut name that starts with it, plus `-`, counts as below it, as each other name does.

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

## Link the notes of Claude

```sh
rig mem link --dry-run    # count the notes of each project, and change nothing
rig mem link
rig mem unlink
```

`link` moves each note folder of Claude to `~/memory/shared/projects/<project>/` or `~/memory/private/projects/<project>/`, and puts a link in its old place.
Claude then reads and writes the same notes through the link.

- A project is shared when the [scope rules](#scope-of-a-note) say so for its note folder. A note with its own `private` line goes to the private side, also in a shared project.
- The project name is the Claude folder name without the part for your home folder. The notes of sessions in `~` itself go to `_home`.
- A folder with an `exclude` path stays where it is.
- A folder with no note stays too, unless its project is in `~/memory`. Then the folder gets its link, also when it is missing. So a second `link` finishes one that stopped.
- When the target folder exists, `link` merges the two. It adds to `MEMORY.md` the lines that the target does not have.
- A note that goes to the private side leaves the `MEMORY.md` of its shared project. See [Index lines](#index-lines).
- `link` never writes over a file. When two different notes have one name, it moves nothing in that folder, names both and exits with `2`. It does this on each run until you rename or merge one of them.
- With no folder list, `link` does nothing.
- When a folder is linked to the shared side and the folder list does not share it now, `link` names it and exits with `2`. It still links the other folders. See [Change the side of a linked project](#change-the-side-of-a-linked-project).

After the install, the start of each Claude session links the note folders of new projects.

A note of a private project is then below `~/memory/private`.
In a folder that sees shared notes only, [the guard](#the-guard) denies a tool call that names it, also from the project that wrote it.
This is the case for each folder that is not in the folder list: its notes are private, and the guard denies Claude its own notes there.
To correct this, add a `private` line for that folder: its sessions then see private notes. To share its notes, [change its side](#change-the-side-of-a-linked-project).

`unlink` puts a real folder with the notes of both sides in the place of each link.
It does the same for each project of `~/memory` that has a Claude project folder and no link, so a second `unlink` finishes one that stopped.
It never writes over a file: when two different notes have one name, it moves nothing in that folder, names both and exits with `2`.

A private note stays in `~/memory/private/projects/<project>/` when the rules would call it shared in the Claude folder, for example a note that you moved with `scope`.
`unlink` prints how many stay. A later `link` keeps them private.
The opposite is not kept: a note of a private project that you made shared with `scope` is private again after `unlink` and `link`. Run `scope` again for it.

Change the folder list before `unlink`, never between `unlink` and `link`.
`unlink` uses the list to decide which private notes can go back to the Claude folder. After it, only the list keeps these notes private. When the changed list shares their folder, `link` moves them to the shared side, and the next `sync` pushes them.

With no folder list, `unlink` cannot tell which notes must stay private. When `~/memory/private/projects` has a note, it then moves nothing and exits with `2`. Restore the list first.

The next Claude session links the folders again, unless you run `uninstall` first.

`unlink` takes the shared notes out of `~/memory/shared`, so the next `rig mem sync` deletes them from the remote, and then from your other machines.
Turn off each schedule of `rig mem sync` before you run `unlink`. When `~/memory` has a remote, `unlink` prints a warning about this.

### Change the side of a linked project

A changed line in the folder list does not move the notes of a project that is linked. Do these steps:

1. Turn off each schedule of `rig mem sync`.
2. Write down each note that you made shared with `scope` from a private project, in all projects. These are the notes in `~/memory/shared/projects/<project>/` of each project that the folder list does not share.
3. Change the folder list, before `unlink` and not after it.
4. Run `rig mem unlink`, then `rig mem link`. They run for all projects, and make the notes of step 2 private again.
5. For each note of step 2 that is private again and must be shared, run `rig mem scope <note> shared` from `~`, with its path below `~/memory/private/projects/`.
6. Only for a project that is now shared: its notes are still in `~/memory/private/projects/<project>/`. For each note to share, run `rig mem scope <note> shared` from `~`. `scope` takes the note out of the private `MEMORY.md` (see [Index lines](#index-lines)), so first copy its line, or its part of a line, to `~/memory/shared/projects/<project>/MEMORY.md`. Copy no text of a note that stays private.
7. Run `rig mem sync`, and turn the schedule on again.

`sync` refuses while a folder that is not shared is still linked to the shared side.
When a commit that was not pushed holds a note of a project that is now private, `sync` refuses also after the steps. Then do step 3 of [the repair](#sync-the-shared-side).
Text that was pushed before stays in the git history of the remote.

## Sync the shared side

`sync` is for a `~/memory` that is a git repo with a private remote. It syncs these paths only:

- `.gitignore`
- `profile.md`
- `shared/`

Set it up one time. Check first that the remote repo is private.

```sh
git init ~/memory
printf 'private/\n.DS_Store\n' > ~/memory/.gitignore
cd ~/memory
git add .gitignore profile.md shared
git commit -m "Start the notes"
git remote add origin <url>
git push -u origin HEAD
```

The `.gitignore` also ignores `.DS_Store`, a file that the macOS Finder makes in a folder, because `sync` refuses one in `~/memory`.

Then run `rig mem sync`, for example each hour. It commits, fetches, merges and pushes like [`rig thoughts sync`](thoughts.md), with its own lock, state and log in `~/.local/state/rig/mem/sync/`.
With no remote, it prints `no remote` and does nothing.

`sync` refuses with exit code `2` when a tracked, changed, new or not yet pushed path is one of these:

- a path that is not in the list above
- a path below `shared/` that is not shared by the [scope rules](#scope-of-a-note), for example one with a `private` or an `exclude` line
- a note below `shared/` when `private/` has a note with the same project and name, for example when `scope` made it private and Claude then wrote it again. `MEMORY.md` and `README.md` can be on both sides
- a path in a commit that is not pushed, when the path is no longer on disk, for example a note that you committed offline and then deleted or moved
- a link, or a git repo inside `shared/`

It also refuses when it cannot read the folder list, and when a Claude folder links to the shared side but the folder list does not share it. For the second case, see [Change the side of a linked project](#change-the-side-of-a-linked-project).
The deletion of a path that was pushed is not refused, except when a commit that is not pushed also holds the path. This is so when you changed the note offline and then deleted it.
It checks before its commit and again before each push. The error gives the count of bad paths, and no name.

To repair a refused `sync`:

1. Look at `git -C ~/memory status` and `git -C ~/memory log --stat @{upstream}..`. Look also for notes below `~/memory/shared` that your folder list makes private or that `~/memory/private` has too.
2. Move each bad path out of the repo. For a note, run `rig mem scope <note> private` from `~`, because other folders do not see a private note. When `scope` says that the private side already has a note with this name, merge the two texts in the private note. Then delete the shared note and its line in the shared `MEMORY.md`.
3. A commit that was not pushed still holds the path, also when you deleted the note since then. So run `git -C ~/memory reset --soft "$(git -C ~/memory merge-base HEAD @{upstream})"`. It keeps your files and the notes that other machines pushed.
4. Run `rig mem sync` again.

A conflict in `profile.md` or `.gitignore` leaves a `.conflict` copy next to the file. That name is not in the list, so `sync` refuses to push.
Merge the two texts and delete the copy. The merge commit that was not pushed still holds the copy, so also do step 3 and step 4.

A note that you move to the private side with `scope` leaves the shared side, but stays in the git history of the remote.

## Hooks

An agent CLI runs `rig mem hook <word> --cli <name>` and gives it the hook data as JSON on stdin.
The hook reads `cwd`, `session_id` and `hook_event_name` from it.

| Word | What it does |
|---|---|
| `start` | Prints [the profile](#the-profile) when `source` is `startup`, `clear` or `compact`. With `compact`, the session can get each note again. It removes the data of sessions that are more than 30 days old. For Claude, it then [links the note folders](#link-the-notes-of-claude) of new projects. |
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
- The Claude note folder of a project below a `private` path, when it is a real folder and not a link. A link that is in that folder is denied too. A path that goes on through such a link is checked where the link leads.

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
- A path that is joined to a flag, such as `-f/path` or `-C/path`.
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
