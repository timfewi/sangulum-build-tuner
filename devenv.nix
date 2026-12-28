{ inputs, pkgs, ... }:
let
  system = pkgs.stdenv.hostPlatform.system;
  version = "0.0.25";
  release =
    {
      x86_64-linux = {
        arch = "x86_64";
        hash = "sha256-DF6Qh37aKhdFANvgLzezWwxedxp+YJGbPrQstRf9foQ=";
      };
      aarch64-linux = {
        arch = "arm64";
        hash = "sha256-aKDdCfQ4buijnEEghX4BX8lK+hgwypg0G7eg+ylLIkk=";
      };
    }
    .${system} or (throw "No Blood ${version} release configured for ${system}");
  blood = pkgs.stdenvNoCC.mkDerivation {
    pname = "blood";
    inherit version;
    src = pkgs.fetchurl {
      url = "https://github.com/anomalyco/blood/releases/download/v${version}/blood-${version}-linux-${release.arch}.tar.gz";
      inherit (release) hash;
    };
    sourceRoot = ".";
    nativeBuildInputs = [ pkgs.autoPatchelfHook ];
    dontStrip = true;
    dontAutoPatchelf = true;
    installPhase = ''
      mkdir -p "$out/bin" "$out/libexec/blood"
      cp -r blood std-store share LICENSE THIRD-PARTY-NOTICES.md UNICODE-LICENSE.txt "$out/libexec/blood/"
      ln -s "$out/libexec/blood/blood" "$out/bin/blood"
    '';
    postFixup = ''
      autoPatchelf "$out/libexec/blood/blood"
    '';
  };
in
{
  devenv.latestVersion = "2.4.0";

  env.BLOOD_CC = "${pkgs.clang}/bin/clang";
  env.BLOOD_STD_STORE = "${blood}/libexec/blood/std-store";
  enterShell = ''
    export PATH="$DEVENV_ROOT/build:$PATH"
  '';

  packages = [
    blood
    inputs.project-check.packages.${system}.project-check
    pkgs.age
    pkgs.bashInteractive
    pkgs.clang
    pkgs.coreutils
    pkgs.deadnix
    pkgs.findutils
    pkgs.git
    pkgs.gnutar
    pkgs.husky
    pkgs.jq
    pkgs.just
    pkgs.nix
    pkgs.nixfmt
    pkgs.biome
    pkgs.python3
    pkgs.ripgrep
    pkgs.secretspec
    pkgs.shfmt
    pkgs.sops
    pkgs.statix
  ]
  ++ pkgs.lib.optional (inputs ? tabula) inputs.tabula.packages.${system}.tabula;
}
