# Move Claude notes and update indexes

[Back to rig mem](mem.md)

## Link the notes of Claude

```sh
rig mem link --dry-run    # count the notes of each project, and change nothing
rig mem link
rig mem unlink
```

`link` moves each note folder of Claude to `~/memory/shared/projects/<project>/` or `~/memory/private/projects/<project>/`, and puts a link in its old place.
Claude then reads and writes the same notes through the link.

- The [scope rules](mem-access.md#scope-of-a-note) for the note folder determine the project’s side. A note with its own `private` line stays private even in a shared project.
- The project name is the Claude folder name without the part for your home folder. The notes of sessions in `~` itself go to `_home`.
- A folder with an `exclude` path stays where it is.
- A folder with no note stays too, unless its project is in `~/memory`. Then the folder gets its link, also when it is missing. So a second `link` finishes one that stopped.
- When the target folder exists, `link` merges the two. It adds to `MEMORY.md` the lines that the target does not have.
- A note that goes to the private side leaves the `MEMORY.md` of its shared project. See [Index lines](#index-lines).
- `link` never writes over a file. When two different notes have one name, it moves nothing in that folder, names both and exits with `2`. It does this on each run until you rename or merge one of them.
- With no folder list, `link` does nothing.
- If the folder list no longer shares a folder that links to shared storage, `link` names it and exits with `2`. It still links the other folders. See [Change the side of a linked project](#change-the-side-of-a-linked-project).

After the install, the start of each Claude session links the note folders of new projects.

A note of a private project is then below `~/memory/private`.
In a folder that sees shared notes only, [the guard](mem-hooks.md#the-guard) denies a tool call that names it, also from the project that wrote it.
This applies to each folder outside the folder list. Its notes are private, so the guard blocks Claude from reading them.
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

`unlink` takes shared notes out of `~/memory/shared`. The next `rig mem sync` removes them from the remote and then from your other machines.
Turn off each schedule of `rig mem sync` before you run `unlink`. When `~/memory` has a remote, `unlink` prints a warning about this.

### Change the side of a linked project

Changing the folder list does not move notes in a linked project. To move them, follow these steps.

1. Turn off each schedule of `rig mem sync`.
2. Write down each note that you made shared with `scope` from a private project, in all projects. These are the notes in `~/memory/shared/projects/<project>/` of each project that the folder list does not share.
3. Change the folder list, before `unlink` and not after it.
4. Run `rig mem unlink`, then `rig mem link`. They run for all projects, and make the notes of step 2 private again.
5. For each note of step 2 that is private again and must be shared, run `rig mem scope <note> shared` from `~`, with its path below `~/memory/private/projects/`.
6. Only for a project that is now shared: its notes are still in `~/memory/private/projects/<project>/`. For each note to share, run `rig mem scope <note> shared` from `~`. `scope` takes the note out of the private `MEMORY.md` (see [Index lines](#index-lines)), so first copy its line, or its part of a line, to `~/memory/shared/projects/<project>/MEMORY.md`. Copy no text of a note that stays private.
7. Run `rig mem sync`, and turn the schedule on again.

`sync` refuses while a folder that is not shared is still linked to the shared side.
If an unpushed commit contains a note from a project you made private, `sync` still refuses the push. Follow step 3 of [sync recovery](mem-sync.md#sync-the-shared-side).
The remote keeps previously pushed text in its Git history.

## Index lines

When `scope` or `link` moves a note to the other side, it takes the note out of each `MEMORY.md` that the note leaves.
`rig mem` silently skips any `MEMORY.md` under an `exclude` path and any private `MEMORY.md` that links to another file.
`link` skips all private indexes. So does `scope` when the current folder cannot see private notes.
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
After a move to private storage, `scope` and `link` report the current line numbers in each shared project index.

```
~/memory/shared/projects/app/MEMORY.md: lines 3, 7 can still tell about a note that went to the private side. Correct them
```

`rig mem` reports a line if any of these conditions apply.

- It holds the file name of the note, without its extension, as a whole word, such as `[[pay]]`, `` `pay.md` `` or `~/notes/pay.md`. Upper and lower case do not matter. `rig mem` also looks without percent codes and without the `\` of Markdown escapes.
- For `scope` only: it holds the `name` of the note from its frontmatter. `link` looks for file names only, because it can run in a folder that cannot read the note.
- The line has a deeper indent than a line where this run removed the note’s link. An intervening line at the original indent or less ends the group. Blank lines do not count.

`rig mem` changes none of these lines, so read and correct them. It prints no text of a line and no name of a note.
These messages do not look in a `MEMORY.md` that is not shared, and do not name it.
The link of a session start names no line.
