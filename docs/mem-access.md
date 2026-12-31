# Note locations and access

[Back to rig mem](mem.md)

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
It skips links at `<name>` and `memory` and finds notes through their real project folders.
When such a link leads to a folder outside `~/.claude/projects` and `~/memory`, its notes are in no result.
It never reads `MEMORY.md` or `README.md` as a note.

A note can appear in the `MEMORY.md` of its own folder or any ancestor up to the project root.
The link in the line is the path from the folder of that `MEMORY.md`, for example `(sub/note.md)`.

## Scope of a note

`rig mem` takes the first rule that fits:

1. Below an `exclude` path: never read.
2. Below `~/memory/private` or a `private` path: private.
3. Below `~/memory/shared`: shared.
4. In a Claude note folder of a `shared` path, or of a folder below it: shared.
5. All else: private.

Claude replaces each `/` with `-`. Rule 4 cannot always distinguish a subfolder from a sibling with a longer name.
When `~/x/app` is `shared` and `~/x/app-secret` is not in the list, the Claude notes of `~/x/app-secret` count as shared.
Add the line `private ~/x/app-secret` to keep them private.

`rig mem` treats pages in `~/thoughts` as shared unless they fall under a `private` path or inside a private Claude note folder.

When a note or a page is a link, the rules apply to the place of the link and to its target.
It is never read when one of the two is below an `exclude` path, and it is private when one of the two is private.
A file that has a shared path and a private link to it is in the list one time, with its shared path.

## Limit of the Claude folder names

Claude names a note folder after its project path, in Unicode form NFC, with each character outside `A-Z`, `a-z` and `0-9` changed to `-`.
A character above U+FFFF, such as most emoji, gives two `-`.
A name of more than 200 characters is cut to its first 200, and gets `-` and a hash of the path. `rig mem` uses the same rule.
The name `-home-me-code-diary-tools` can stand for `~/code/diary-tools`, `~/code/diary/tools` or `~/code/diary.tools`.
When a name fits a `private` or `scratch` path and also a `shared` path, `rig mem` takes it as private.
So a shared project whose name starts with the name of a private folder, plus `-`, counts as private.

A hash hides the rest of a cut name. If the listed name spans at least 200 characters, the prefix alone cannot identify a subfolder.
When the first 200 characters match, `rig mem` favors private storage.

- For a `private` or `scratch` path, the cut name counts as below it.
- For a `shared` path, only the name of that path counts. So a folder below such a path is private.

For shorter names, `rig mem` treats a cut name as a subfolder if it starts with the listed name followed by `-`.

## What check reports

`rig mem check` changes nothing. It reports notes with missing `~/` paths and notes absent from their project indexes.
For pages in `~/thoughts/global/*/page-map.md`, it compares the last edit with the "Checked" date.
Without `~/.agents/bin/atl`, the note checks still run. Each page reports `could not be read` and the command exits with `2`.
