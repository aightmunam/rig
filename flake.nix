{
  description = "Start, drive and check a scratch copy of your app from the command line";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "aarch64-darwin" "x86_64-darwin" "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAll (pkgs: {
        default = pkgs.python314Packages.buildPythonApplication {
          pname = "rig";
          version = "0.5.0";
          pyproject = true;
          src = ./.;
          build-system = [ pkgs.python314Packages.setuptools ];
          doCheck = false;
          meta = {
            description = "Start, drive and check a scratch copy of your app from the command line";
            homepage = "https://github.com/aightmunam/rig";
            license = pkgs.lib.licenses.mit;
            mainProgram = "rig";
          };
          dontWrapPythonPrograms = true;
          postFixup = ''
            buildPythonPath "$out $pythonPath"
            patchPythonScript "$out/bin/rig"
          '';
        };
      });
    };
}
