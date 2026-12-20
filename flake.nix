{
  description = "Personal dev toolbox: app verify runs and the thoughts notes repo.";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "aarch64-darwin" "x86_64-darwin" "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAll (pkgs: {
        default = pkgs.python3Packages.buildPythonApplication {
          pname = "rig";
          version = "0.3.0";
          pyproject = true;
          src = ./.;
          build-system = [ pkgs.python3Packages.setuptools ];
          doCheck = false;
          meta = {
            description = "Personal dev toolbox: app verify runs and the thoughts notes repo.";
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
