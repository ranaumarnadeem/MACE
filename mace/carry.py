"""mace.carry -- when the RTL edits of a task whose build failed stay applied for the next iteration.

A design with two build errors in separate files fails twice. The agent's first fix builds past the first error
and the build stops at the second. The loop carries edits only from a build that succeeded, so it dropped that
fix and the next iteration fixed the first error again. :func:`decide` keeps an edit set when the build shows the
edits did their job: the first error moved, and no error is new in a file the edits touched.

``MACE_CARRY_FAILED_EDITS=0`` turns the rule off, which reproduces the loop as it ran before; it is on by default.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

# A Verilator error, or a C++ compiler error from the model's make step (see chia_openpiton.parse.build_errors).
_VERILATOR = re.compile(r"^%Error(?:-[A-Z]+)?: (?P<path>[^:\s]+):(?P<line>\d+)(?::\d+)?: (?P<message>.*)$")
_COMPILER = re.compile(r"^\s*(?P<path>\S+?):(?P<line>\d+):\d+:\s*(?:fatal )?error:\s*(?P<message>.*)$")
_UNDEFINED = re.compile(r"(?:Can't find definition of [a-z ]+: |Member )'(?P<name>[^']+)'")
_HINT = re.compile(r" \(names in .*\)$")


@dataclass(frozen=True)
class BuildError:
    """One build error: where it is and what it says. *name* is the undefined name, when the error names one."""

    path: str
    line: int
    message: str
    name: str = ""

    @property
    def signature(self) -> tuple[str, str]:
        """The error without its line, which an edit above it moves."""
        return (self.path, self.message)

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.message}"


@dataclass(frozen=True)
class CarryDecision:
    """What :func:`decide` chose, and the facts it chose from."""

    carry: bool
    reason: str
    before: BuildError | None
    after: BuildError | None


def enabled() -> bool:
    """False only when ``MACE_CARRY_FAILED_EDITS`` is ``0``."""
    return os.environ.get("MACE_CARRY_FAILED_EDITS", "1").strip().lower() not in ("0", "false", "no", "off")


def parse_error(line: str) -> BuildError | None:
    """The error in one line of a build's error list, or None for a line that names no file."""
    m = _VERILATOR.match(line) or _COMPILER.match(line)
    if not m:
        return None
    message = _HINT.sub("", m.group("message")).strip()
    undefined = _UNDEFINED.search(message)
    return BuildError(m.group("path"), int(m.group("line")), message, undefined.group("name") if undefined else "")


def parse_errors(lines: tuple[str, ...]) -> tuple[BuildError, ...]:
    """The errors of a build, in order, as the build reported them."""
    return tuple(e for e in (parse_error(line) for line in lines) if e is not None)


def touches(error: BuildError, files: set[str]) -> bool:
    """Whether *error* is in one of the edited *files* (paths relative to the checkout). An error's path is
    usually absolute, so it matches on the path's end."""
    return any(error.path == f or error.path.endswith("/" + f) for f in files)


def moved(before: BuildError, after: BuildError, files: set[str]) -> bool:
    """Whether the first error of a build is not the one the build had before: another file, line, or name.

    An edit in the error's own file can shift the line of an error it did not fix, so there a changed line
    counts only when the message changed too."""
    if before.path != after.path or before.name != after.name:
        return True
    if before.line == after.line:
        return False
    return before.message != after.message or not touches(after, files)


def decide(
    edits: dict[str, str], before: tuple[BuildError, ...] | None, after: tuple[BuildError, ...]
) -> CarryDecision:
    """Whether to carry *edits*, the RTL edits of a task whose build failed with the errors *after*.

    *before* is the errors of the build of the iteration before, or None when that iteration built but failed
    later, or when there was no such iteration. The edits are carried when

    * the first error moved, meaning it differs from the previous first error in file, line, or undefined name
      (a changed line in an edited file counts only with a changed message, see :func:`moved`); and
    * no error in *after* that lies in an edited file is new, meaning absent from *before* by file and message.

    Without *before*, no error may lie in an edited file at all. A build with no parsable error drops the edits.
    """
    files = set(edits)
    first_before = before[0] if before else None
    if not after:
        return CarryDecision(False, "the build reported no error that names a file", first_before, None)
    first_after = after[0]
    if before is None:
        inside = [e for e in after if touches(e, files)]
        if inside:
            return CarryDecision(False, f"an error lies in an edited file: {inside[0]}", None, first_after)
        return CarryDecision(True, "no earlier errors to compare; none lies in an edited file", None, first_after)
    if not before:
        return CarryDecision(False, "the earlier build reported no error to compare", None, first_after)
    if not moved(first_before, first_after, files):
        return CarryDecision(False, "the first error did not move", first_before, first_after)
    known = {e.signature for e in before}
    new = next((e for e in after if touches(e, files) and e.signature not in known), None)
    if new is not None:
        return CarryDecision(False, f"a new error lies in an edited file: {new}", first_before, first_after)
    return CarryDecision(True, "the first error moved and no error is new in an edited file", first_before, first_after)
