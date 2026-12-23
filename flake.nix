{
  description = "MACE: A Multicore Agentic Co-Design Engine";

  inputs = {
    # Pinned to an exact commit, not a floating channel -- the whole point
    # of packaging this with Nix is reproducibility, which a floating
    # nixpkgs-unstable reference would defeat. Re-pin deliberately, not by
    # accident, if this ever needs to move.
    #
    # The tarball/archive form, not github:NixOS/nixpkgs/<hash> -- that form
    # fetches nixpkgs' entire git history through Nix's git cache, which is
    # real, and really slow (confirmed directly: 25+ minutes, still not
    # done). The archive URL fetches a compressed source snapshot at the
    # exact same commit instead -- identical pin, a fraction of the time.
    #
    # Pinned to nixos-24.11's own exact commit, not a newer/unstable one:
    # confirmed directly that nixpkgs-unstable as of 2026-09 has already
    # dropped python310 entirely (pyproject.toml's own requires-python is
    # ">=3.10,<3.11", and this project has only ever run against 3.10.19 --
    # not something to casually widen as a side effect of packaging). This
    # revision has python310 (3.10.16, close to what's validated).
    nixpkgs.url = "https://github.com/NixOS/nixpkgs/archive/50ab793786d9de88ee30ec4e4c24fb4236fc2674.tar.gz";

    # Verilator specifically comes from a separate, newer pin -- not the
    # python310 nixpkgs above. This project hit two real, independent
    # Verilator bugs, and no single version dodges both:
    #   - a "devel" snapshot build's own verilator_coverage is flatly
    #     broken (faults on --version alone) -- any tagged release fixes
    #     this, including the main pin's own 5.028.
    #   - 5.028 itself hits verilator/verilator#5820 (an internal
    #     "Wide Op w/ no temp" crash in V3EmitCFunc.cpp on a real,
    #     in-range-looking bit-slice assignment this project's RTL
    #     actually contains -- piton/tools/verif/env/manycore/ciop_iob.tmp.v
    #     built via fake_iob_out_data[159:128] = get_cpx_word(0)), fixed
    #     upstream only in 5.036 (2025-04-27). The main pin's nixpkgs
    #     revision predates that fix.
    #
    # Pinned to nixpkgs commit bf22633f5b224fc8891d946c6a4d3b794823b678 --
    # not an arbitrary day's snapshot, but the SPECIFIC, discrete commit
    # whose own message is "verilator: 5.050 -> 5.052"
    # (github.com/NixOS/nixpkgs/commits/bf22633f5b22, found via nixpkgs' own
    # commit history for pkgs/by-name/ve/verilator/package.nix) -- i.e. the
    # exact, re-derivable point where this version was introduced, not a
    # random point downstream of it. Confirmed directly: `nix build` on this
    # commit's verilator pulls the package and its entire closure straight
    # from cache.nixos.org (substitution, not a source rebuild).
    #
    # Deliberately NOT a release-channel commit, after actually trying that
    # first and finding it doesn't clear both bugs above at once:
    #   - nixos-25.05 and its release-25.05 point-release branch: verilator
    #     5.034, still below the 5.036 floor -- hits #5820.
    #   - nixos-25.11 (verilator 5.040) and nixos-26.05 (verilator 5.048):
    #     both clear #5820, but both introduce a DIFFERENT, real regression
    #     found by actually building this project's RTL with them -- their
    #     own shipped verilated.mk sets CFG_CXXFLAGS_PCH = "-x c++-header"
    #     (missing "-c"). Since this project's own CXXFLAGS includes
    #     "-lstdc++", g++ treats the missing "-c" as a request to link, not
    #     just compile, the precompiled header, and fails at that step
    #     ("undefined reference to main") on every single build -- confirmed
    #     directly, not a flake. verilator 5.052 (this pin) ships
    #     CFG_CXXFLAGS_PCH = "-c -x c++-header" (confirmed by grepping the
    #     built package's own verilated.mk), so it doesn't hit this.
    # So: a real tagged release, past the 5.036 floor, past whatever
    # upstream change re-added -c after 5.048, and its own binary-cache
    # coverage confirmed directly -- channel-blessing turned out to be a
    # weaker signal here than actually building this project's RTL with the
    # candidate. Re-validate against real Ariane RTL if this is ever
    # re-pinned again (scripts/local_coverage_1x1_build_test.py is the
    # existing end-to-end check: build + run + coverage-annotate,
    # self-consistent verilator/verilator_coverage versions).
    nixpkgs-verilator.url = "https://github.com/NixOS/nixpkgs/archive/bf22633f5b224fc8891d946c6a4d3b794823b678.tar.gz";

    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, nixpkgs-verilator, flake-utils }:
    flake-utils.lib.eachDefaultSystem (system:
      let
        pkgs = import nixpkgs { inherit system; };
        pkgs-verilator = import nixpkgs-verilator { inherit system; };

        # The exact prebuilt RISC-V toolchain this project already validated
        # against real hardware (cluster/local.yaml's own GCP worker
        # setup_commands, scripts/patch_openpiton.sh) -- fetched directly
        # rather than built from nixpkgs' own cross-compilation sources, so
        # this stays byte-identical to what every real acceptance test in
        # this project has actually run against. autoPatchelfHook rewrites
        # the prebuilt (Ubuntu-built, FHS-assuming) binaries' dynamic loader/
        # rpath to real Nix store paths -- without it they only work by
        # accident, on a host that happens to also have a normal /lib.
        riscvToolchain = pkgs.stdenv.mkDerivation {
          pname = "riscv64-elf-gcc-prebuilt";
          version = "2026.08.27";
          src = pkgs.fetchurl {
            url = "https://github.com/riscv-collab/riscv-gnu-toolchain/releases/download/2026.08.27/riscv64-elf-ubuntu-24.04-gcc.tar.xz";
            # This hash is Nix's own, from a real, complete, verified fetch
            # of this exact URL -- not the one first computed here, which
            # came from a `curl` download that had actually been silently
            # truncated by a timeout (the file *looked* complete by size,
            # but never had its own completion confirmed before the hash
            # was taken -- a real mistake, caught by Nix's own fixed-output
            # hash check refusing to accept it, which is exactly what that
            # check is for).
            sha256 = "sha256-/n2t+Z367lmFW0vl+NSR3GZZO+wpUJDhVaPsUfDRT1Y=";
          };
          nativeBuildInputs = [ pkgs.autoPatchelfHook ];
          # gmp/mpfr/libmpc/zstd: GCC's own arbitrary-precision math and
          # compression deps -- real, found by actually running
          # autoPatchelf, not anticipated up front.
          buildInputs = [
            pkgs.stdenv.cc.cc.lib pkgs.zlib pkgs.ncurses pkgs.expat pkgs.python310
            pkgs.zstd pkgs.gmp pkgs.mpfr pkgs.libmpc
          ];
          # The only remaining unmet deps, also found by running this for
          # real, are for two bundled extras this project has never once
          # invoked: qemu-riscv64/32 (needs glib/gmodule -- simulation here
          # has only ever gone through Verilator, never QEMU) and the
          # bundled riscv64-unknown-elf-gdb (needs libpython3.12, a version
          # mismatch with this project's own pinned 3.10 -- debugging here
          # has only ever gone through sim.log/status.log/trace_hart dumps,
          # never an interactive gdb session). Named explicitly, not a
          # blanket ignore, so a real future dependency gap still fails loud.
          autoPatchelfIgnoreMissingDeps = [
            "libglib-2.0.so.0" "libgmodule-2.0.so.0" "libpython3.12.so.1.0"
          ];
          dontConfigure = true;
          dontBuild = true;
          installPhase = ''
            mkdir -p $out
            cp -r . $out/
          '';
        };
      in
      {
        # Exposed standalone (not just as a devShell buildInput) so a plain
        # conda/system setup -- cluster/local.yaml's openpiton_local worker,
        # which doesn't use this devShell at all -- can still resolve just
        # this one, already-fixed package via `nix build --print-out-paths
        # <this-flake>#verilator`, layering it onto PATH/VERILATOR_ROOT
        # without adopting the whole Nix toolchain. Single source of truth:
        # this is the exact same pkgs-verilator.verilator the devShell uses
        # below, not a third, separately-tracked copy.
        packages.verilator = pkgs-verilator.verilator;

        devShells.default = pkgs.mkShell {
          # Every entry explicitly qualified (pkgs.X / pkgs-verilator.X), not
          # `with pkgs; [...]`: two different nixpkgs revisions are in play
          # here (see the nixpkgs-verilator input comment above for why), and
          # `with pkgs;` would put the MAIN pin's own pkgs.verilator (the
          # unfixed one this whole input exists to avoid) silently in scope
          # under the bare name `verilator` too. A future edit that adds a
          # bare `verilator` line by habit would then silently resolve to
          # the wrong one instead of erroring -- fully qualifying every
          # reference turns that mistake into a hard "undefined variable"
          # eval error instead.
          buildInputs = [
            # Python and pip. CHIA and MACE install into .venv from the
            # shellHook below: CHIA's v1.0.1 release from PyPI, the revision
            # every result used, and MACE editable with its test and eval
            # extras.
            pkgs.python310
            pkgs.python310Packages.pip
            pkgs.python310Packages.virtualenv

            # OpenPiton/Verilator toolchain -- the exact apt package list
            # cluster/local.yaml's own GCP worker setup_commands installs,
            # mapped to nixpkgs equivalents.
            #
            # pkgs-verilator.verilator's own closure (built against its own,
            # newer nixpkgs generation) sits in the same shell as everything
            # else here (the main, older pkgs generation) -- including the
            # compiler this shell puts on PATH (pkgs.stdenv.cc), which is
            # what actually compiles Verilator's generated C++ runtime code
            # against pkgs-verilator's own headers at build time. A real,
            # known-risky Nix pattern (mixing nixpkgs generations in one
            # shell) in the abstract -- but not hypothetical here: a real
            # OpenPiton/Ariane build was run end to end through this exact
            # devShell mechanism (not just --version in isolation) and its
            # generated object files, dependency files, and final linked
            # binary were all inspected directly and found correct, with no
            # ABI/header-version symptom. Re-verify the same way (a real
            # build, not just a version check) if either pin ever moves.
            pkgs-verilator.verilator  # see nixpkgs-verilator input comment above
            pkgs.gawk
            pkgs.gnumake
            pkgs.bison
            pkgs.flex
            pkgs.texinfo
            pkgs.python310Packages.pexpect
            pkgs.libusb1
            pkgs.jdk
            pkgs.zlib
            pkgs.valgrind
            pkgs.tcsh            # csh-compatible; OpenPiton's own scripts assume csh
            pkgs.dtc             # device-tree-compiler
            pkgs.perl
            pkgs.perlPackages.BitVector
            pkgs.libelf
            pkgs.dos2unix
            pkgs.openssh
            pkgs.rsync
            pkgs.git
            pkgs.cacert
            pkgs.xz

            riscvToolchain
          ];

          shellHook = ''
            export RISCV=${riscvToolchain}
            export PATH="$RISCV/bin:$PATH"

            # Pip wheels such as Ray's load libstdc++ and libz from the usual
            # system paths, which Nix's Python does not search, so without this
            # `import ray` fails. The libstdc++ is the one from Verilator's
            # newer nixpkgs pin: it also runs code built against the older one,
            # so Verilator and the models it builds keep working.
            export LD_LIBRARY_PATH="${pkgs.lib.makeLibraryPath [ pkgs-verilator.stdenv.cc.cc.lib pkgs.zlib ]}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

            if [ ! -d .venv ]; then
              # Keep the pip that venv installs. PYTHONPATH points at Nix's
              # pip 24.0, and the script of a newer pip cannot import from it.
              echo "Creating .venv (first run)..."
              python3 -m venv .venv
              source .venv/bin/activate
            else
              source .venv/bin/activate
            fi

            # CHIA and MACE go into .venv, not the Nix closure: CHIA is not a
            # nixpkgs package, and MACE installs editable so source edits take
            # effect. Each is installed only when .venv lacks it, so the first
            # entry downloads them and later entries start at once. `pip show`,
            # not `import`: from the repository root, `import mace` finds the
            # source tree whether or not MACE is installed.
            # CHIA comes from PyPI, where the `chialoops` 1.0.1 wheel holds
            # the same Python files as CHIA's v1.0.1 git tag. A git+https URL would not work:
            # pip then clones CHIA's submodules, and one of them points at a
            # commit its remote no longer serves.
            # MACE_CHIA_SOURCE replaces CHIA's v1.0.1 release with any source
            # pip accepts, such as a local checkout.
            chia_source="''${MACE_CHIA_SOURCE:-chialoops==1.0.1}"
            if ! pip show --quiet chialoops >/dev/null 2>&1; then
              echo "Installing CHIA from $chia_source into .venv..."
              pip install --quiet "$chia_source" \
                || echo "  CHIA did not install; fix the pip error above, then run nix develop again."
            fi
            if ! pip show --quiet mace >/dev/null 2>&1; then
              echo "Installing MACE (editable, with test and eval extras) into .venv..."
              pip install --quiet -e '.[test,eval]' \
                || echo "  MACE did not install; fix the pip error above, then run nix develop again."
            fi

            echo ""
            echo "MACE dev shell ready."
            echo "  Verilator: $(verilator --version 2>&1 | head -1)"
            echo "  RISCV:     $RISCV"

            # A correctly-pinned toolchain alone doesn't build anything --
            # without scripts/patch_openpiton.sh's VM_COVERAGE guard fix
            # applied to the actual OpenPiton checkout, every plain
            # (non-coverage) build still fails at link time with
            # "undefined reference to VerilatedCov::...". A developer who
            # only ever sees this devShell succeed at setup has no reason
            # to suspect that; the other two provisioning paths (GCP
            # setup_commands, the manual apt/system path) both apply the
            # patch as part of getting the toolchain ready, so this is the
            # one place it was silently missing.
            if [ -n "''${PITON_ROOT:-}" ] && [ -f "$PITON_ROOT/piton/tools/verilator/my_top.cpp" ]; then
              if grep -q '^#if VM_COVERAGE$' "$PITON_ROOT/piton/tools/verilator/my_top.cpp" 2>/dev/null; then
                echo "  OpenPiton patch: already applied ($PITON_ROOT)"
              else
                echo "  OpenPiton patch: NOT applied yet -- run this before building:"
                echo "    bash scripts/patch_openpiton.sh \"$PITON_ROOT\""
              fi
            elif [ -n "''${PITON_ROOT:-}" ]; then
              echo "  PITON_ROOT is set ($PITON_ROOT) but no piton/tools/verilator/my_top.cpp found there"
            else
              echo "  Once you have an OpenPiton checkout, patch it before building:"
              echo "    bash scripts/patch_openpiton.sh /path/to/openpiton"
            fi

            # OpenPiton's bw_cpp, which sims runs to read its config, starts
            # with #!/bin/csh, a host path the tcsh above cannot provide.
            if [ ! -x /bin/csh ]; then
              echo "  /bin/csh is missing, so sims cannot read its config. Install csh on the host,"
              echo "  such as with: sudo apt install tcsh"
            fi
          '';
        };
      });
}
