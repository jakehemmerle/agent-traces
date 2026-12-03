# The application image (ADR 0010): Python 3.13, this package and its locked
# dependencies, Prefect, and gitleaks, for linux/amd64.
#
# - `venv` is a virtual environment built from uv.lock by uv2nix. It holds the
#   runtime dependencies only, not the dev group.
# - `ociImage` streams a Docker image archive. Its entrypoint is
#   `python -m agent_traces.app start`.
# - `incusImage` is the same image converted the way Incus converts an image
#   from an OCI registry: unpacked by umoci, with the runtime `config.json` and
#   a `metadata.yaml` in one tarball and the root filesystem in another. Incus
#   imports the pair with `incus image import` and runs it as an application
#   container.
{
  pkgs,
  pyproject-nix,
  uv2nix,
  pyproject-build-systems,
}:
let
  inherit (pkgs) lib;
  python = pkgs.python313;

  # uv2nix reads the workspace from these two files at evaluation time.
  workspaceRoot = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../pyproject.toml
      ../uv.lock
    ];
  };
  workspace = uv2nix.lib.workspace.loadWorkspace { inherit workspaceRoot; };

  # The package builds from pyproject.toml and src/ only, with an empty
  # README.md as its long description. A change to the docs or the
  # infrastructure therefore leaves the image's bytes, and its name, unchanged.
  packageSource = pkgs.runCommand "agent-traces-source" { } ''
    mkdir -p $out
    cp ${../pyproject.toml} $out/pyproject.toml
    cp -r ${../src} $out/src
    touch $out/README.md
  '';

  pythonSet =
    (pkgs.callPackage pyproject-nix.build.packages { inherit python; }).overrideScope
      (
        lib.composeManyExtensions [
          pyproject-build-systems.overlays.wheel
          (workspace.mkPyprojectOverlay { sourcePreference = "wheel"; })
          (_final: prev: {
            agent-traces = prev.agent-traces.overrideAttrs { src = packageSource; };
          })
        ]
      );

  # The project and its runtime dependencies, without the dev group.
  venv = pythonSet.mkVirtualEnv "agent-traces-env" { agent-traces = [ ]; };

  # gitleaks runs in the scrub stage, and its version is part of the stage
  # version, so it comes from the same nixpkgs as the dev shell's.
  inherit (pkgs) gitleaks;

  ociImage = pkgs.dockerTools.streamLayeredImage {
    name = "agent-traces-app";
    tag = "latest";
    contents = [
      venv
      gitleaks
      pkgs.cacert
      pkgs.bashInteractive
      pkgs.coreutils
    ];
    # Prefect and the scrub stage write temporary files. The process runs as
    # the archive's owner, not root, so /tmp must be world-writable.
    #
    # Incus mounts a disk device on the first start of a container only if its
    # mount point already exists, so the image carries the mount points of
    # app.tf: the secrets volume and the archive.
    extraCommands = ''
      mkdir -m 1777 tmp
      mkdir -p run/secrets srv/archive
    '';
    config = {
      Entrypoint = [
        "${venv}/bin/python"
        "-m"
        "agent_traces.app"
        "start"
      ];
      WorkingDir = "/tmp";
      Env = [
        "PATH=${venv}/bin:${gitleaks}/bin:${pkgs.bashInteractive}/bin:${pkgs.coreutils}/bin"
        "SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
        "HOME=/tmp"
        "USER=agent-traces"
        "PYTHONUNBUFFERED=1"
        "PYTHONDONTWRITEBYTECODE=1"
        "PREFECT_HOME=/tmp/prefect"
        # The server copies its UI here; the package in the Nix store is read-only.
        "PREFECT_UI_STATIC_DIRECTORY=/tmp/prefect/ui"
        # No usage data leaves the server or the client.
        "PREFECT_SERVER_ANALYTICS_ENABLED=false"
        "DO_NOT_TRACK=1"
        # The stages log counts, ids and error classes through these loggers.
        "PREFECT_LOGGING_EXTRA_LOGGERS=agent_traces"
      ];
      Labels = {
        "org.opencontainers.image.title" = "agent-traces-app";
        "org.opencontainers.image.version" = (lib.importTOML ../pyproject.toml).project.version;
      };
    };
  };

  incusImage =
    pkgs.runCommand "agent-traces-app-incus"
      {
        nativeBuildInputs = [
          pkgs.skopeo
          pkgs.umoci
          pkgs.gnutar
          pkgs.gzip
        ];
      }
      ''
        export HOME=$TMPDIR
        ${ociImage} > image.tar
        skopeo --insecure-policy --tmpdir "$TMPDIR" copy docker-archive:image.tar oci:oci:latest
        rm image.tar
        umoci --log error unpack --rootless --image oci:latest bundle
        cat > bundle/metadata.yaml <<'EOF'
        architecture: x86_64
        creation_date: 1
        properties:
          architecture: x86_64
          description: agent-traces application (OCI)
          id: agent-traces-app
          type: oci
        EOF
        mkdir "$out"
        pack() { tar --sort=name --owner=0 --group=0 --numeric-owner --mtime=@1 --format=gnu "$@"; }
        pack -C bundle -cf - config.json metadata.yaml | gzip -n > "$out/metadata.tar.gz"
        pack -C bundle/rootfs -cf - . | gzip -n > "$out/rootfs.tar.gz"
      '';
in
{
  inherit venv ociImage incusImage;
}
