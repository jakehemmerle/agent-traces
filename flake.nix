{
  description = "agent-traces development shell and application image";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";
    # uv2nix builds the image's Python environment from uv.lock (ADR 0010).
    pyproject-nix = {
      url = "github:pyproject-nix/pyproject.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    uv2nix = {
      url = "github:pyproject-nix/uv2nix";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    pyproject-build-systems = {
      url = "github:pyproject-nix/build-system-pkgs";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.uv2nix.follows = "uv2nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    {
      nixpkgs,
      pyproject-nix,
      uv2nix,
      pyproject-build-systems,
      ...
    }:
    let
      systems = [
        "aarch64-darwin"
        "x86_64-linux"
      ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
      image = import ./nix/image.nix {
        pkgs = nixpkgs.legacyPackages.x86_64-linux;
        inherit pyproject-nix uv2nix pyproject-build-systems;
      };
    in
    {
      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          packages = [
            pkgs.python313
            pkgs.uv
            pkgs.opentofu
            pkgs.postgresql_17
            pkgs.gitleaks
            pkgs.rclone
          ];
        };
      });

      # The application image is linux/amd64 only. Build it on gpu.
      packages.x86_64-linux = {
        app-venv = image.venv;
        app-oci-image = image.ociImage;
        app-incus-image = image.incusImage;
      };
    };
}
