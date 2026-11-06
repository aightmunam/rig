# rig

rig launches, drives and checks one local scratch instance of the app in a checkout.
Each repo keeps its recipe in `~/.agents/verify/<repo>/rig.toml`.
Run `rig --help` for the commands and `rig <command> --help` for an example of each.

## Build

```sh
nix build
./result/bin/rig --help
```

rig needs Python 3.11 or newer and only the standard library.

## Test

```sh
python3 -m unittest discover -s tests -t . -v
```

To run the suite against a built rig, set `RIG_BIN`:

```sh
RIG_BIN=$PWD/result/bin/rig python3 -m unittest discover -s tests -t . -v
```

## Install from dotfiles

Add the flake input to `home-manager/flake.nix`:

```nix
rig.url = "git+ssh://git@github.com/aightmunam/rig?ref=refs/tags/v0.1.0";
```

Then add `inputs.rig.packages.${system}.default` to `home.packages`.
Do not use `pkgs.rig`: nixpkgs has a different tool with that name.
Nix fetches this private repo over SSH, so load your GitHub SSH key first.
