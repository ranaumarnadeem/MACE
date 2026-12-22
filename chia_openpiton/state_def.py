"""chia_openpiton.state_def — result/artifact dataclasses for the OpenPiton nodes.

OpenPiton drives every flow through its own ``sims`` Perl tool, which builds a
simulation model under ``$PITON_ROOT/build/manycore/<build_id>/`` and later
commands read what earlier ones wrote there. That directory is PATH-BASED
state on the worker, so chained calls (configure -> build -> run) must land on
the SAME worker; :class:`~chia_openpiton.openpiton_workspace.OpenPitonWorkspaceNode`
enforces that with a placement group.

Two OpenPiton-specific facts shape these types:

* **Exit code is not success.** An RTL simulation exits 0 whether or not the
  program passed. The verdict comes from the testbench monitor's transcript
  (``Simulation -> PASS (HIT GOOD TRAP)``), so :class:`PitonRunResult` carries a
  tri-state ``verdict`` and derives ``success`` from it, never from ``returncode``.
* **Builds must not collide.** ``sims`` defaults every model to ``rel-0.1``, so
  two configurations in one checkout overwrite each other. :attr:`PitonConfig.key`
  hashes everything that changes the produced model and feeds ``-build_id``.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Literal

# Cores this adapter supports. "pico" (PicoRV32) has a complete upstream
# non-coherent adapter (pico_l15_transducer.v et al.) but no riscv32-unknown-elf
# toolchain exists on this machine or in OpenPiton's own CI; it reuses the
# installed riscv64-unknown-elf-gcc as an rv32ima/ilp32 cross-compiler via
# sims' own -rv32_target_triple override (see PitonConfig.sims_flags).
# "generic" is the generic tile of scripts/patch_openpiton.sh fixes 14-17: an
# RV32 core wired through its own wrapper (tile/generic/rtl/Flist.core says
# which core) to generic_l15_transducer. It uses the same RV32 toolchain.
PitonCore = Literal["ariane", "sparc", "pico", "generic"]
PITON_CORES: tuple[str, ...] = ("ariane", "sparc", "pico", "generic")

# sims simulator selectors (-<sim>_build / -<sim>_run / -sim_type=<sim>).
# Only "vlt" (Verilator) is license-free; the rest need commercial tools.
SimType = Literal["vlt", "vcs", "ncv", "icv", "msm", "riv"]

# The only two values sims accepts for -network_config. Note that leaving it
# unset makes sims default to the string "2d_mesh", which is a THIRD spelling
# that pyhplib.py does not recognise -- so we always pass this explicitly.
NetworkConfig = Literal["2dmesh_config", "xbar_config"]

# Outcome of a simulation, parsed from the transcript. See parse.sim_verdict.
Verdict = Literal["pass", "fail", "timeout", "maxcycles"]

SIM_TYPES: frozenset[str] = frozenset(("vlt", "vcs", "ncv", "icv", "msm", "riv"))

# sims enforces this in Perl: "DIE. x_tiles can be at most 256".
MAX_TILES_PER_AXIS = 256

# Threaded verbatim to -vlt_build_args (see PitonConfig.sims_flags) to enable
# Verilator line coverage. The canonical, single place this literal lives --
# both mace/loop.py and mace/integrator.py import it rather than each
# hardcoding the same sims flag string. Line coverage only (not toggle/user):
# the smaller, cheaper instrumentation, proven end to end against real
# hardware (scripts/local_coverage_1x1_build_test.py) before this was wired
# into the loop at all.
COVERAGE_LINE_FLAG = "-vlt_build_args=--coverage-line"

# Cache geometry defaults, mirroring piton/tools/src/sims/manycore.config.
# Keys are the sims flag suffixes: -config_<key>_size / -config_<key>_associativity.
DEFAULT_CACHES: dict[str, tuple[int, int]] = {
    "l1i": (16384, 4),
    "l1d": (8192, 4),
    "l15": (8192, 4),
    "l2": (65536, 4),
}

# Ariane's L1.5 adapter (core/cache_subsystem/wt_l15_adapter.sv in the Ariane
# submodule) asserts this, but inside `ifndef VERILATOR, so a Verilator build
# of a configuration that breaks it compiles and runs. PitonConfig.way_violations
# checks it, and OpenPitonWorkspaceNode.build refuses such a configuration.
ARIANE_WAY_RULE = "On Ariane, neither the L1D nor the L1I may have more ways than the L1.5."

# No file of OpenPiton asserts this one. The L1.5 (l15_pipeline.v.pyv, "assuming
# l1.5 is bigger or equal to l1d") finds the L1D copy of a line it evicts with
# the index of the line it is fetching. The two indexes agree only when the L1D
# has no more sets than the L1.5; with more, the evicted line stays in the L1D,
# no later invalidation reaches it, and the core reads an old value. The L1I is
# outside the rule: its lines never enter the L1.5, and the L2 invalidates them.
ARIANE_SET_RULE = "On Ariane, the L1D may not have more sets than the L1.5 (sets = size / ways / 16)."

# Line size of Ariane's L1D and of the L1.5.
L1_LINE_BYTES = 16


@dataclass(frozen=True)
class PitonConfig:
    """A resolved OpenPiton configuration and the identity that caches it.

    ``key`` is a content hash of everything that changes the produced model:
    the source revisions, the core, the mesh, the NoC topology, cache geometry,
    RTL defines, extra flags, the Verilator version, and the diff of any file
    edits ``configure`` wrote into the checkout. Two configs with the same key
    produce the same model, so a build may be served from cache; any difference
    yields a different ``build_id`` and therefore a separate model directory.
    ``caches`` always holds all four caches: a partial map is filled in from
    :data:`DEFAULT_CACHES`, so it shares a key with the same map written out.
    A directly constructed config leaves the checkout fields empty, so its key
    misses file edits; ``OpenPitonWorkspaceNode.build`` also checks the
    checkout's source fingerprint before it serves a cached model.
    """

    # sims -sys=<name>: which testbench configuration to build/run. "manycore"
    # (the default) is the full-chip mesh; anything else is a registered
    # OpenPiton unit-test environment (piton/tools/src/sims/<sys>.config,
    # e.g. "ifu_esl_lfsr" -- a single module built alone against a generic
    # test_infrstrct stimulus/check harness, piton/verif/env/<sys>/). The
    # mesh/core/cache fields below are manycore-specific and are only
    # emitted by sims_flags() when sys == "manycore"; a unit-test sys gets
    # just -sys=<name> plus extra_flags.
    sys: str = "manycore"
    core: PitonCore = "ariane"
    x_tiles: int = 1
    y_tiles: int = 1
    network_config: NetworkConfig = "2dmesh_config"
    config_rtl: tuple[str, ...] = ("MINIMAL_MONITORING",)
    caches: dict[str, tuple[int, int]] = field(default_factory=lambda: dict(DEFAULT_CACHES))
    extra_flags: tuple[str, ...] = ()
    # Filled in by configure() on the worker; part of the identity because they
    # change the produced model even when no flag changed.
    source_rev: str = ""
    ariane_rev: str = ""
    verilator_version: str = ""
    # Unified diff of file-level edits configure() wrote into the checkout
    # (e.g. a replacement device address map). "" when the config is flags-only.
    diff: str = ""
    # Digest of the source edits a caller applied to the checkout for this
    # build (see OpenPitonWorkspaceNode.apply_edits); "" for none. It changes
    # the build_id, so an edited build never reuses an unedited model.
    source_edits: str = ""
    # For core="generic": "<name>@<descriptor digest>" of the core descriptor
    # applied to the checkout (chia_openpiton.core_descriptor), so two cores
    # never share a model directory. "" for the other cores.
    generic_core: str = ""

    def __post_init__(self) -> None:
        if self.core not in PITON_CORES:
            raise ValueError(f"core must be one of {', '.join(PITON_CORES)}, got {self.core!r}")
        if self.generic_core and self.core != "generic":
            raise ValueError(f"generic_core is for core='generic', not {self.core!r}")
        for axis, n in (("x_tiles", self.x_tiles), ("y_tiles", self.y_tiles)):
            if not isinstance(n, int) or isinstance(n, bool):
                raise ValueError(f"{axis} must be an int, got {n!r}")
            if not 1 <= n <= MAX_TILES_PER_AXIS:
                raise ValueError(f"{axis} must be 1..{MAX_TILES_PER_AXIS}, got {n}")
        if self.network_config not in ("2dmesh_config", "xbar_config"):
            raise ValueError(
                "network_config must be '2dmesh_config' or 'xbar_config', "
                f"got {self.network_config!r}"
            )
        for name, geom in self.caches.items():
            if name not in DEFAULT_CACHES:
                raise ValueError(
                    f"unknown cache {name!r}; valid: {sorted(DEFAULT_CACHES)}"
                )
            size, assoc = geom
            if size <= 0 or assoc <= 0:
                raise ValueError(f"cache {name} size/associativity must be positive, got {geom}")
        # A cache the map leaves out keeps its default, so fill it in: two
        # configs that build the same model then share a key, and
        # sims_flags() names every cache, as it does for a default config.
        object.__setattr__(
            self, "caches", {**DEFAULT_CACHES, **{name: tuple(geom) for name, geom in self.caches.items()}}
        )

    @property
    def num_tiles(self) -> int:
        return self.x_tiles * self.y_tiles

    def way_violations(self) -> tuple[str, ...]:
        """How this configuration breaks :data:`ARIANE_WAY_RULE`; empty when
        it keeps the rule, and always empty for another core or a unit-test
        ``sys``, which builds no Ariane caches."""
        if self.core != "ariane" or self.sys != "manycore":
            return ()
        l15_ways = self.caches["l15"][1]
        return tuple(
            f"{name} has {self.caches[name][1]} ways, more than the L1.5's {l15_ways}"
            for name in ("l1d", "l1i")
            if self.caches[name][1] > l15_ways
        )

    def set_violations(self) -> tuple[str, ...]:
        """How this configuration breaks :data:`ARIANE_SET_RULE`; empty in
        the cases :meth:`way_violations` is."""
        if self.core != "ariane" or self.sys != "manycore":
            return ()
        l1d, l15 = (size // assoc // L1_LINE_BYTES for size, assoc in (self.caches["l1d"], self.caches["l15"]))
        return (f"l1d has {l1d} sets, more than the L1.5's {l15}",) if l1d > l15 else ()

    def cache_violations(self) -> tuple[str, ...]:
        """Every way this configuration breaks a rule on Ariane's caches."""
        return self.way_violations() + self.set_violations()

    @property
    def key(self) -> str:
        """Stable content hash of this configuration."""
        identity = {
            "sys": self.sys,
            "core": self.core,
            "x_tiles": self.x_tiles,
            "y_tiles": self.y_tiles,
            "network_config": self.network_config,
            "config_rtl": sorted(self.config_rtl),
            "caches": {k: list(v) for k, v in sorted(self.caches.items())},
            "extra_flags": list(self.extra_flags),
            "source_rev": self.source_rev,
            "ariane_rev": self.ariane_rev,
            "verilator_version": self.verilator_version,
            "diff": self.diff,
        }
        # Only when set, so every build_id recorded before this field existed
        # stays the same.
        if self.source_edits:
            identity["source_edits"] = self.source_edits
        if self.generic_core:
            identity["generic_core"] = self.generic_core
        blob = json.dumps(identity, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()

    @property
    def build_id(self) -> str:
        """``-build_id`` value: one model directory per distinct configuration."""
        return f"mace_{self.key[:12]}"

    @property
    def finish_mask(self) -> str:
        """Default ``+finish_mask`` for this mesh: one '1' per tile.

        A multi-tile run only passes when every hart hits the good trap, so the
        mask must have a digit per tile (OpenPiton's CI uses 16 ones for 4x4).
        """
        return "1" * self.num_tiles

    def sims_flags(self) -> tuple[str, ...]:
        """The ``sims`` arguments this configuration implies, in a stable order."""
        flags: list[str] = [f"-sys={self.sys}"]
        if self.sys != "manycore":
            # Mesh/core/cache geometry are manycore concepts (they configure
            # the full-chip build sims' own ifu_esl_lfsr.config-style unit-test
            # environments don't use) -- a non-manycore sys gets only its own
            # -sys= plus whatever extra_flags the caller passed.
            flags.extend(self.extra_flags)
            return tuple(flags)
        flags += [
            f"-x_tiles={self.x_tiles}",
            f"-y_tiles={self.y_tiles}",
            f"-network_config={self.network_config}",
        ]
        if self.core == "ariane":
            flags.append("-ariane")
        elif self.core in ("pico", "generic"):
            flags.append(f"-{self.core}")
            # No riscv32-unknown-elf toolchain exists on this machine (or is
            # apt-packaged for this distro); the installed riscv64-unknown-elf-gcc
            # supports rv32ima/ilp32 via multilib (confirmed:
            # -print-multi-directory resolves cleanly to rv32ia/ilp32, and a
            # real trial assemble+link of a pico diag succeeds). This makes
            # piton/tools/bin/rv32_as invoke that compiler instead of sims'
            # own default of the nonexistent "riscv32-unknown-elf".
            flags.append("-rv32_target_triple=riscv64-unknown-elf")
        for unit in self.config_rtl:
            flags.append(f"-config_rtl={unit}")
        for name in sorted(self.caches):
            size, assoc = self.caches[name]
            flags.append(f"-config_{name}_size={size}")
            flags.append(f"-config_{name}_associativity={assoc}")
        flags.extend(self.extra_flags)
        return tuple(flags)


@dataclass
class PitonBuildArtifact:
    """Result of one ``sims ... -<sim>_build``."""

    success: bool
    returncode: int  # -1 on timeout, or when build() refused the configuration
    config: PitonConfig
    sim_type: str
    model_dir: str  # $PITON_ROOT/build/manycore/<build_id>
    binary_path: str  # <model_dir>/obj_dir/Vcmp_top; "" when the build failed
    wall_time_s: float
    verilator_version: str = ""
    cache_key: str = ""
    failure_reason: str = ""  # parse.build_failure_reason, "way_rule" or "set_rule" when refused, "" on success
    # True when this call skipped `sims` entirely because a prior successful
    # build for the identical config.key already exists on this worker.
    reused: bool = False
    stdout: str = ""  # capped tail
    stderr: str = ""  # capped tail
    # parse.build_errors over the full output of a failed build, since the
    # capped tails above can end in warnings; () on success.
    errors: tuple[str, ...] = ()


@dataclass
class PitonRunResult:
    """Result of one ``sims ... -<sim>_run <test>``.

    ``success`` never consults ``returncode`` alone: the simulator exits 0 on a
    failing program. It requires the transcript verdict to be ``"pass"``.
    """

    success: bool
    returncode: int  # -1 on timeout
    test: str
    sim_type: str
    run_dir: str
    verdict: Verdict | None = None  # None when nothing matched (parse failure)
    # $time stamped on the verdict line. This, not `cycles`, is what these
    # configurations actually report: the status.log regreport writes for them
    # carries no Cyc= field.
    sim_time: int | None = None
    cycles: int | None = None
    exec_cycles: int | None = None
    wall_time_s: float = 0.0
    sim_log_tail: str = ""
    status_log: str = ""
    fake_uart: str = ""  # what the program printed to the UART
    stdout: str = ""
    stderr: str = ""
    # For core="generic": each tile's first request address (parse.first_requests),
    # read from the whole sim.log, since sim_log_tail may not reach back to it.
    first_requests: dict[int, int] = field(default_factory=dict)

    @staticmethod
    def decide(returncode: int, verdict: Verdict | None) -> bool:
        """The one place the pass rule lives."""
        return returncode != -1 and verdict == "pass"


@dataclass(frozen=True)
class DiagEntry:
    """One test from a diaglist group, before it has been run."""

    alias: str
    source: str
    args: tuple[str, ...] = ()


@dataclass
class PitonRegressResult:
    """Result of one regression group (many :class:`PitonRunResult`)."""

    success: bool
    group: str
    sim_type: str
    num_tests: int
    num_failures: int
    results: list[PitonRunResult] = field(default_factory=list)
    results_dir: str = ""
    report: str = ""


@dataclass
class PitonCollectResult:
    """Text files fetched by value from a workspace."""

    base_dir: str
    files: dict[str, str] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)  # over the cap; size shown
    listing: dict[str, int] = field(default_factory=dict)
