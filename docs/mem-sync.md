# Sync the shared side

[Back to rig mem](mem.md)

`sync` is for a `~/memory` that is a git repo with a private remote. It syncs these paths only:

- `.gitignore`
- `profile.md`
- `shared/`

Start with a new local Git repo and an empty private remote. Replace `<url>` with the remote URL.
Push only `.gitignore` first. Then let `rig mem sync` check the paths before it uploads any notes or profile.

```sh
git init ~/memory
printf 'private/\n.DS_Store\n' >> ~/memory/.gitignore
cd ~/memory
git add .gitignore
git commit -m "Start the notes" --only -- .gitignore
git remote add origin <url>
git push -u origin HEAD
rig mem sync
```

The `.gitignore` also ignores `.DS_Store`, a file that the macOS Finder makes in a folder, because `sync` refuses one in `~/memory`.

Repeat `rig mem sync`, for example each hour. It commits, fetches, merges and pushes like [`rig thoughts sync`](thoughts.md), with its own lock, state and log in `~/.local/state/rig/mem/sync/`.
With no remote, it prints `no remote` and does nothing.

`sync` refuses with exit code `2` when a tracked, changed, new or not yet pushed path is one of these:

- a path that is not in the list above
- a path below `shared/` that is not shared by the [scope rules](mem-access.md#scope-of-a-note), for example one with a `private` or an `exclude` line
- a note under `shared/` with the same project and name as a private note. This can happen when Claude recreates a note after `scope` moves it. Both sides can contain `MEMORY.md` and `README.md`.
- a path in an unpushed commit that no longer exists on disk. For example, you committed a note offline and then moved or deleted it.
- a link, or a git repo inside `shared/`

`sync` also stops if it cannot read the folder list or a Claude folder links to shared storage without permission. See [Change the side of a linked project](mem-link.md#change-the-side-of-a-linked-project).
You can delete a previously pushed path unless an unpushed commit also contains it. This happens when you edit and commit a note offline before deleting it.
It checks before its commit and again before each push. The error gives the count of bad paths, and no name.

To repair a refused `sync`:

1. Look at `git -C ~/memory status` and `git -C ~/memory log --stat @{upstream}..`. Look also for notes below `~/memory/shared` that your folder list makes private or that `~/memory/private` has too.
2. Move each bad path out of the repo. For a note, run `rig mem scope <note> private` from `~`, because other folders do not see a private note. When `scope` says that the private side already has a note with this name, merge the two texts in the private note. Then delete the shared note and its line in the shared `MEMORY.md`.
3. A commit that was not pushed still holds the path, also when you deleted the note since then. So run `git -C ~/memory reset --soft "$(git -C ~/memory merge-base HEAD @{upstream})"`. It keeps your files and the notes that other machines pushed.
4. Run `rig mem sync` again.

A conflict in `profile.md` or `.gitignore` leaves a `.conflict` copy next to the file. That name is not in the list, so `sync` refuses to push.
Merge the two texts and delete the copy. The merge commit that was not pushed still holds the copy, so also do step 3 and step 4.

A note that you move to the private side with `scope` leaves the shared side, but stays in the git history of the remote.
