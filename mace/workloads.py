"""mace.workloads -- frozen gate C programs and their integrity check.

These .c files are the loop's pass/fail oracle (see mace.spec.MaceSpec.
workloads): whether the design under test still "works" is decided entirely
by whether building and running one comes back with verdict == "pass". An
agent that could edit its own oracle could make every task look like it
passed, so these are checksummed and meant to be verified before a run
starts -- the same reasoning any CI's test-integrity check is for.

Each program is real, buildable RISC-V C using OpenPiton's own testbench
conventions (argv[0][0]/argv[0][1] for hart id/count; see an OpenPiton
checkout's piton/verif/diag/assembly/include/riscv/ariane/util.h), not
pseudocode -- sims compiles them itself via -asm_diag_root pointed at this
directory. In Verilator simulation, barrier_atomic.c has passed on 2x2 and
4x4 Ariane meshes, scatter_gather.c and matmul.c on 2x2, and
producer_consumer.c on 1x1.

In barrier_atomic.c, producer_consumer.c, and scatter_gather.c, every
shared value is written with ATOMIC_OP and read back with
ATOMIC_FETCH_OP, never a plain load or store of anything another hart (or,
empirically, even the same hart through an array element) might have just
written: measured on real hardware, plain volatile access to an array
element was not reliably visible across a write and a same-hart read a few
instructions later, though the same value through ATOMIC_FETCH_OP always
was. A plain *scalar* (non-array) variable accessed the same way was fine,
but rather than trust which cases happen to work, those three go through
the atomic path uniformly. matmul.c needs none of it: its matrices are
compile-time constants, and each hart checks a result in the register
that accumulated it and stores nothing. matmul_scaled.c shares only a
print-turn counter, touched with atomics; its other stores go to its own
stack. Each program also
needs a larger-than-default ``rtl_timeout`` -- see RECOMMENDED_RTL_TIMEOUT.

stale_lines.c checks the caches and no spec has to name it. The other
programs can all pass on a design whose L1D returns old values: they share
data through atomics, which the L2 serves, or share nothing. It reads another
hart's update with a plain load, after evicting the line from the L1.5.
:func:`gate_programs` adds it to the gate of every multi-tile Ariane design
whose caches differ from the defaults.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

from chia_openpiton.state_def import DEFAULT_CACHES, PitonConfig

if TYPE_CHECKING:
    from mace.spec import MaceSpec

WORKLOADS_DIR = Path(__file__).parent / "workloads"
CHECKSUMS_FILE = WORKLOADS_DIR / "CHECKSUMS"

# Measured on real 1x1 Ariane hardware: the adapter's default (sims' own
# default, 50000 cycles) was enough for barrier_atomic.c and
# scatter_gather.c but cut producer_consumer.c off mid-printf. 1000000
# matches what OpenPiton's own ariane_tile1_simple regression group already
# uses for hello_world.c/accu_test.c/amo_align.c on the same mesh size, so
# it is the one value proven to be enough for everything in this directory.
# Scale up for a larger mesh, the same way that group's own multi-tile
# sibling groups do.
RECOMMENDED_RTL_TIMEOUT = 1_000_000

# Finds an L1D that keeps a line its L1.5 evicted (see the module docstring).
COHERENCE_PROGRAM = "stale_lines.c"


def gate_programs(spec: MaceSpec, config: PitonConfig) -> tuple[str, ...]:
    """The programs *config* must pass: *spec*'s gate workloads, then
    :data:`COHERENCE_PROGRAM` on a multi-tile Ariane design whose caches
    differ from the defaults. One tile has no other core to update a line."""
    changed = config.core == "ariane" and config.sys == "manycore" and config.caches != DEFAULT_CACHES
    if not changed or config.num_tiles == 1 or COHERENCE_PROGRAM in spec.workloads:
        return spec.workloads
    return (*spec.workloads, COHERENCE_PROGRAM)


def compute_checksums(workloads_dir: Path = WORKLOADS_DIR) -> dict[str, str]:
    """sha256 of every ``*.c`` file in *workloads_dir*, by filename."""
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(workloads_dir.glob("*.c"))
    }


def read_checksums(checksums_file: Path = CHECKSUMS_FILE) -> dict[str, str]:
    """Parse a ``sha256sum``-format CHECKSUMS file into ``{filename: hexdigest}``.

    Tolerates both the text-mode (two spaces) and binary-mode (space then
    ``*``) separators ``sha256sum`` can emit, so ``sha256sum -c CHECKSUMS``
    also works as an independent, non-Python check of the same file.
    """
    checksums: dict[str, str] = {}
    for line in checksums_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        digest, name = line.split(maxsplit=1)
        checksums[name.strip().lstrip("*")] = digest.strip()
    return checksums


def verify_checksums(
    workloads_dir: Path = WORKLOADS_DIR, checksums_file: Path = CHECKSUMS_FILE
) -> None:
    """Raise if any ``*.c`` file's content doesn't match CHECKSUMS.

    Also raises if a file is missing from CHECKSUMS or CHECKSUMS names a
    file that isn't there -- either one means the two have drifted, which
    is exactly the state this check exists to catch.

    Raises:
        ValueError: On a checksum mismatch or a set-of-files mismatch.
    """
    actual = compute_checksums(workloads_dir)
    expected = read_checksums(checksums_file)
    if actual.keys() != expected.keys():
        missing = sorted(expected.keys() - actual.keys())
        extra = sorted(actual.keys() - expected.keys())
        raise ValueError(
            f"workloads and CHECKSUMS disagree on which files exist "
            f"(missing: {missing}, unexpected: {extra})"
        )
    mismatched = sorted(name for name in actual if actual[name] != expected[name])
    if mismatched:
        raise ValueError(f"checksum mismatch for: {mismatched}")
