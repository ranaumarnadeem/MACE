"""Mutation testing of the PicoRV32 gate programs: how many single faults in the core's RTL the every-tile check catches.

Each mutant changes one operator or constant at one place in PicoRV32's RTL (picorv32.v of the OpenPiton checkout,
under piton/design/), with one of six standard operators:

    arith      swap a binary + and -
    relation   flip a comparison: == and !=, < and >=, and <= and > inside an if condition
    condition  invert an if condition
    constant   replace a constant 0 or 1 on the right of an assignment with the other
    and_or     swap & and |, or && and ||
    negation   drop a unary ~ or !

Mutants come from the code that the tile's configuration runs (the picorv32 module, and the multiplier and divider
it instantiates). Code that the configuration leaves out is skipped: the compressed ISA, interrupts, the trace port,
the two-cycle ALU, formal-only and debug-only blocks. The sites are listed per region (control, memory interface,
load/store, decode, ALU, branch, register file, shift, multiplier, divider, coprocessor port), and a seeded draw
spreads the mutants over the regions and operators, at most one per line. Each mutant also gets a seeded rank; a
batch shorter than the list runs the lowest ranks, which makes a seeded random subset.

For each mutant: apply it to the checkout (as a source fault, restored afterwards), build a 2x2 mesh with the
expert configuration (CONFIG_DISABLE_BIST_CLEAR), and run the gate programs of the main suite's PicoRV32 2x2 tasks
through the loop's own gate path, which stops at the first program that fails. The mutant is

    build_failed   the build fails (rule R1 catches it)
    killed         a gate program fails on some tile (the every-tile check, R4)
    survived       every program passes on every tile

Whether tile 0 alone (R2) would have caught a killed mutant comes from the transcripts: tile 0 catches it when a
program ends before tile 0 reaches its good trap, unless that run ended on another tile's timeout alone, which a
tile-0 mask would not count; then that program runs again with the tile-0 mask. When the failing program's tile 0
did reach its good trap, the remaining programs run with the full mask until one stops tile 0. The unmutated design
runs first, as mutant M000, and must pass every program.

Run, in WSL, from the repo root (resumable: mutants already in mutation_pico.csv are skipped):
    python scripts/reframe/mutation_pico.py --piton-root ~/runs/mace/openpiton-val --list
    MAKEFLAGS=-j1 python scripts/reframe/mutation_pico.py --piton-root ~/runs/mace/openpiton-val --limit 60
    python scripts/reframe/mutation_pico.py --summary
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import csv
import dataclasses
import glob
import hashlib
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from tile_sweep import transcript

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "results" / "reframe" / "gate_ablation"
MUTANTS = OUT / "mutation_pico_mutants.csv"
RESULTS = OUT / "mutation_pico.csv"
SUMMARY = OUT / "mutation_pico_summary.csv"

# The line numbers below belong to this file after scripts/patch_openpiton.sh fix 6; the mutant list records its
# sha256, and a batch refuses a checkout whose file differs.
CORE = "piton/design/chip/tile/pico/rtl/picorv32.v"
SEED = 2026
TARGET = 100
TEMPLATE = "pico-2x2-addi"
# The gate programs of the main suite's PicoRV32 2x2 tasks (examples/eval/tasks.yaml), in suite order.
PROGRAMS = ("addi.S", "lw.S", "jal.S", "mul.S", "beq.S")
TILE0_MASK = "0001"

# Line ranges (inclusive) of the code the configuration runs, by region.
REGIONS = {
    "control": [(199, 211), (1462, 1652), (1650, 1879), (2014, 2066)],
    "memory_interface": [(391, 417), (584, 668)],
    "load_store": [(419, 447), (1929, 2011)],
    "decode": [(886, 921), (1066, 1233)],
    "alu": [(1307, 1314), (1335, 1352)],
    "branch": [(1281, 1281), (1317, 1333), (1880, 1902)],
    "register_file": [(1371, 1429)],
    "shift": [(1904, 1927)],
    "multiplier": [(2261, 2364)],
    "divider": [(2481, 2558)],
    "coprocessor_port": [(342, 363)],
}
# Lines in those ranges whose code the configuration leaves out (parameter-guarded bodies, formal-only branches).
DEAD = [(395, 395), (590, 591), (629, 632), (635, 643), (666, 667), (899, 900), (915, 919), (1392, 1399),
        (1416, 1419), (1421, 1427), (1497, 1501), (1503, 1513), (1521, 1524), (1540, 1546), (1548, 1550),
        (1577, 1595), (1609, 1626), (1632, 1633), (1636, 1636), (1679, 1682), (1690, 1693), (1715, 1716),
        (1721, 1766), (1789, 1790), (1820, 1822), (1870, 1872), (1882, 1885), (1930, 1931), (1940, 1943),
        (1957, 1959), (1963, 1966), (1992, 1995), (2017, 2019), (2024, 2026), (2032, 2034), (2058, 2064),
        (2306, 2309), (2533, 2540), (2552, 2554), (2556, 2556)]
# Single sites that cannot change behavior in this configuration: the added term is the constant 0.
DEAD_SITES = {(400, "arith")}
# A line holding one of these belongs to a feature the configuration turns off, or only to debug output.
DEAD_TOKENS = ("COMPRESSED_ISA", "ENABLE_IRQ", "irq", "ENABLE_TRACE", "trace_", "TWO_CYCLE_ALU", "TWO_CYCLE_COMPARE",
               "BARREL_SHIFTER", "ENABLE_PCPI", "RISCV_FORMAL", "$display", "`debug", "`assert", "dbg_", "$anyseq",
               "prefetched_high_word", "mem_la_secondword", "mem_16bit_buffer")

_IDENT_END = re.compile(r"[A-Za-z0-9_)\]}]")


@dataclasses.dataclass(frozen=True)
class Site:
    line: int  # 1-based
    col: int
    operator: str
    subtype: str
    original: str
    mutated: str


def _depths(code: str) -> list[int]:
    """Square-bracket depth at each column, so bit selects are left alone."""
    out, depth = [], 0
    for ch in code:
        if ch == "[":
            depth += 1
        out.append(depth)
        if ch == "]":
            depth = max(0, depth - 1)
    return out


def _prev(code: str, i: int) -> str:
    j = i - 1
    while j >= 0 and code[j] in " \t":
        j -= 1
    return code[j] if j >= 0 else ""


def _if_spans(code: str) -> list[tuple[int, int]]:
    """(open, close) columns of each ``if (...)`` condition that closes on its line."""
    spans = []
    for m in re.finditer(r"\bif\s*\(", code):
        start = m.end() - 1
        depth = 0
        for k in range(start, len(code)):
            depth += code[k] == "("
            depth -= code[k] == ")"
            if depth == 0:
                spans.append((start, k))
                break
    return spans


def sites_in_line(number: int, text: str) -> list[Site]:
    code = text.split("//", 1)[0]
    if not code.strip() or re.match(r"\s*for\s*\(", code):
        return []
    depth = _depths(code)
    ifs = _if_spans(code)
    out: list[Site] = []

    def add(col: int, width: int, new: str, operator: str, subtype: str) -> None:
        out.append(Site(number, col, operator, subtype, text, text[:col] + new + text[col + width:]))

    for i, ch in enumerate(code):
        nxt = code[i + 1] if i + 1 < len(code) else ""
        prv = code[i - 1] if i > 0 else ""
        # arith: binary + and -, outside bit selects, never +: or -:
        if ch in "+-" and depth[i] == 0 and nxt not in "+-:=" and prv not in "+-" and _IDENT_END.match(_prev(code, i)):
            add(i, 1, "-" if ch == "+" else "+", "arith", f"{ch}->{'-' if ch == '+' else '+'}")
        # relation
        if ch == "=" and nxt == "=" and prv not in "=!<>" and code[i + 2:i + 3] != "=":
            add(i, 2, "!=", "relation", "==->!=")
        if ch == "!" and nxt == "=" and code[i + 2:i + 3] != "=":
            add(i, 2, "==", "relation", "!=->==")
        if ch == "<" and nxt not in "<=" and prv != "<":
            add(i, 1, ">=", "relation", "<->>=")
        if ch == ">" and nxt == "=" and prv not in "<>=":
            add(i, 2, "<", "relation", ">=-><")
        if ch == "<" and nxt == "=" and prv != "<" and any(a < i < b for a, b in ifs):
            add(i, 2, ">", "relation", "<=->>")
        # and_or
        if ch == "&" and nxt == "&":
            add(i, 2, "||", "and_or", "&&->||")
        elif ch == "|" and nxt == "|":
            add(i, 2, "&&", "and_or", "||->&&")
        elif ch in "&|" and nxt not in "&|=" and prv not in "&|~^" and _IDENT_END.match(_prev(code, i)):
            add(i, 1, "|" if ch == "&" else "&", "and_or", f"{ch}->{'|' if ch == '&' else '&'}")
        # negation: drop a unary ~ or !
        if ch == "~" and nxt != "^":
            add(i, 1, "", "negation", "drop ~")
        if ch == "!" and nxt != "=":
            add(i, 1, "", "negation", "drop !")
    # condition: invert each if condition
    for a, b in ifs:
        add(a, b - a + 1, "(!(" + code[a + 1:b] + "))", "condition", "invert if")
    # constant: a 0 or 1 that is the whole right-hand side
    for m in re.finditer(r"(<=|=)\s*(1'b0|1'b1|1|0)\s*;", code):
        old = m.group(2)
        new = {"1'b0": "1'b1", "1'b1": "1'b0", "0": "1", "1": "0"}[old]
        add(m.start(2), len(old), new, "constant", f"{old}->{new}")
    return out


def region_of(line: int) -> str | None:
    if any(a <= line <= b for a, b in DEAD):
        return None
    for name, spans in REGIONS.items():
        if any(a <= line <= b for a, b in spans):
            return name
    return None


def all_sites(lines: list[str]) -> list[tuple[str, Site]]:
    found = []
    for number, text in enumerate(lines, 1):
        region = region_of(number)
        if region is None or any(tok in text for tok in DEAD_TOKENS):
            continue
        for site in sites_in_line(number, text):
            if (number, site.operator) not in DEAD_SITES:
                found.append((region, site))
    return found


def choose(found: list[tuple[str, Site]], target: int, seed: int) -> list[tuple[str, Site]]:
    """A seeded draw of *target* sites: each region's share grows with the square root of its site count (at least
    three, at most its number of lines), and within a region the draw takes the least-used operator next, at most
    one site per line."""
    rng = random.Random(seed)
    by_region: dict[str, list[Site]] = collections.defaultdict(list)
    for region, site in found:
        by_region[region].append(site)
    weights = {r: len(s) ** 0.5 for r, s in by_region.items()}
    total = sum(weights.values())
    ideal = {r: target * w / total for r, w in weights.items()}
    cap = {r: len({s.line for s in sites}) for r, sites in by_region.items()}
    quota = {r: min(cap[r], max(3, round(ideal[r]))) for r in by_region}
    while sum(quota.values()) > target:
        r = max((k for k in quota if quota[k] > 3), key=lambda k: (quota[k] - ideal[k], k))
        quota[r] -= 1
    while sum(quota.values()) < target and any(quota[k] < cap[k] for k in quota):
        r = min((k for k in quota if quota[k] < cap[k]), key=lambda k: (quota[k] - ideal[k], k))
        quota[r] += 1
    picked: list[tuple[str, Site]] = []
    for region in sorted(by_region):
        pool = by_region[region][:]
        rng.shuffle(pool)
        used_lines: set[int] = set()
        ops: collections.Counter = collections.Counter()
        for _ in range(quota[region]):
            avail = [s for s in pool if s.line not in used_lines]
            if not avail:
                break
            least = min(ops[s.operator] for s in avail)
            site = next(s for s in avail if ops[s.operator] == least)
            picked.append((region, site))
            used_lines.add(site.line)
            ops[site.operator] += 1
    picked.sort(key=lambda p: (p[1].line, p[1].col))
    return picked


def unique_edit(text: str, lines: list[str], site: Site):
    """The smallest window of whole lines around *site* that occurs once in *text*, before and after the mutation."""
    from mace.eval.source_faults import SourceEdit

    i = site.line - 1
    for width in range(0, 40):
        lo, hi = max(0, i - width), min(len(lines), i + width + 1)
        old = "\n".join(lines[lo:hi])
        if text.count(old) == 1:
            new = "\n".join(lines[lo:i] + [site.mutated] + lines[i + 1:hi])
            return SourceEdit(path=CORE, old=old, new=new)
    raise ValueError(f"no unique context for line {site.line}")


def read_core(root: str) -> tuple[str, list[str], str]:
    raw = (Path(root) / CORE).read_bytes()
    text = raw.decode("utf-8", "surrogateescape")
    return text, text.split("\n"), hashlib.sha256(raw).hexdigest()


def make_list(root: str, target: int, seed: int) -> None:
    text, lines, digest = read_core(root)
    found = all_sites(lines)
    picked = choose(found, target, seed)
    ranks = list(range(1, len(picked) + 1))
    random.Random(seed + 1).shuffle(ranks)
    OUT.mkdir(parents=True, exist_ok=True)
    with open(MUTANTS, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["id", "rank", "file", "line", "col", "region", "operator", "subtype",
                                                "original", "mutated", "core_sha256", "seed"])
        writer.writeheader()
        for n, ((region, s), rank) in enumerate(zip(picked, ranks), 1):
            unique_edit(text, lines, s)  # fails now, not mid-batch, if a line has no unique context
            writer.writerow({"id": f"M{n:03d}", "rank": rank, "file": CORE, "line": s.line, "col": s.col,
                             "region": region, "operator": s.operator, "subtype": s.subtype,
                             "original": s.original.strip(), "mutated": s.mutated.strip(), "core_sha256": digest,
                             "seed": seed})
    sites = collections.Counter(r for r, _ in found)
    print(f"{len(found)} sites in {len(sites)} regions; {len(picked)} mutants written to {MUTANTS}")
    for region in sorted(sites):
        print(f"  {region:18s} {sites[region]:4d} sites, {sum(1 for r, _ in picked if r == region):3d} mutants")
    print("  operators:", dict(collections.Counter(s.operator for _, s in picked)))


RESULT_FIELDS = ["id", "rank", "region", "operator", "subtype", "line", "original", "mutated", "utc", "commit",
                 "build_ok", "build_s", "status", "gate_verdicts", "failed_program", "fail_good_tiles",
                 "fail_timeout_slots", "fail_bad_slots", "fail_reason", "tile0_caught", "tile0_basis", "extra_runs",
                 "wall_s"]


def done_ids() -> set[str]:
    if not RESULTS.exists():
        return set()
    return {row["id"] for row in csv.DictReader(open(RESULTS, newline=""))}


def run_batch(root_arg: str, limit: int | None, only: list[str] | None) -> int:
    import ray

    from mace.baselines.expert import expert_task
    from mace.eval.runner import clear_build_cache
    from mace.eval.source_faults import faulted, restore
    from mace.eval.suite import load_suite
    from mace.integrator import close_nodes, integrate_parallel, open_nodes
    from mace.spec import LoopOptions
    from mace.workloads import verify_checksums

    verify_checksums()
    root = str(Path(root_arg).expanduser().resolve())
    restore(root)
    text, lines, digest = read_core(root)
    mutants = list(csv.DictReader(open(MUTANTS, newline="")))
    if mutants and mutants[0]["core_sha256"] != digest:
        raise SystemExit(f"{CORE} in {root} is not the file the mutant list was made from")
    mutants.sort(key=lambda m: int(m["rank"]))
    if only:
        mutants = [m for m in mutants if m["id"] in only]
    elif limit is not None:
        mutants = mutants[:limit]
    baseline = {"id": "M000", "rank": "0", "region": "", "operator": "none", "subtype": "", "line": "",
                "original": "", "mutated": ""}
    todo = [m for m in [baseline, *mutants] if m["id"] not in done_ids()]
    suite = {}
    for path in sorted(glob.glob(str(REPO / "examples" / "eval" / "tasks*.yaml"))):
        for t in load_suite(path):
            suite.setdefault(t.id, t)
    task = suite[TEMPLATE]
    design = expert_task(config_rtl=task.expert_config_rtl or None)
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                            text=True).stdout.strip()
    ray.init(address="local", resources={"openpiton": 1}, include_dashboard=False)
    new_file = not RESULTS.exists()
    try:
        for m in todo:
            if m["id"] != "M000":
                site = Site(int(m["line"]), 0, m["operator"], m["subtype"], lines[int(m["line"]) - 1], "")
                if site.original.strip() != m["original"]:
                    raise SystemExit(f"{m['id']}: line {site.line} no longer reads {m['original']!r}")
                indent = site.original[: len(site.original) - len(site.original.lstrip())]
                site = dataclasses.replace(site, mutated=indent + m["mutated"])
                edits = (unique_edit(text, lines, site),)
            else:
                edits = ()
            print(f"{datetime.now():%F %T} {m['id']} (rank {m['rank']}) {m['region']} {m['subtype']} "
                  f"line {m['line']}: {m['mutated'] or 'unmutated'}", flush=True)
            started = time.monotonic()
            restore(root)
            clear_build_cache(root)
            nodes = open_nodes((root,))

            def gate(programs: tuple[str, ...], mask: str = ""):
                args = tuple((p, mask, ()) for p in programs) if mask else ()
                spec = dataclasses.replace(task.spec(), openpiton_tests=False, workloads=programs, workload_args=args)
                t0 = time.monotonic()
                return integrate_parallel((root,), spec, (design,), None, nodes=nodes,
                                          options=LoopOptions(task_prompts=False),
                                          deadline=t0 + spec.budget.max_wall_s * len(programs))[0]

            row = {k: m[k] for k in ("id", "rank", "region", "operator", "subtype", "line", "original", "mutated")}
            try:
                with faulted((root,), edits) if edits else contextlib.nullcontext():
                    r = gate(PROGRAMS)
                    row.update(build_ok=r.build.success, build_s=round(r.build.wall_time_s, 1),
                               gate_verdicts=";".join(f"{q.test}:{q.verdict}" for q in r.runs) or "no run")
                    extra = []
                    if not r.build.success:
                        row.update(status="build_failed", tile0_caught="", tile0_basis="")
                    elif r.passed:
                        row.update(status="survived", tile0_caught="False", tile0_basis="all programs pass")
                    else:
                        failed = r.runs[-1]
                        seen = transcript(failed.run_dir, failed.sim_log_tail)
                        row.update(status="killed", failed_program=failed.test, fail_good_tiles=seen["good_tiles"],
                                   fail_timeout_slots=seen["timeout_slots"], fail_bad_slots=seen["bad_slots"],
                                   fail_reason=seen["fail_reason"])
                        def tile0_fails(run, seen) -> tuple[bool, str]:
                            caught, basis = tile0_verdict(run, seen)
                            if caught is None:
                                # Another tile timed out first, which a tile-0 mask would not count: run it.
                                q = gate((run.test,), TILE0_MASK)
                                extra.append(f"{run.test}[tile0]:{q.runs[0].verdict if q.runs else 'no run'}")
                                caught, basis = (not q.passed), "tile-0 mask run"
                            return caught, f"{basis} ({run.test})"

                        caught, basis = tile0_fails(failed, seen)
                        for program in PROGRAMS[PROGRAMS.index(failed.test) + 1:]:
                            if caught:
                                break
                            q = gate((program,))
                            run = q.runs[0] if q.runs else None
                            extra.append(f"{program}:{run.verdict if run else 'no run'}")
                            if run is not None and not q.passed:
                                caught, basis = tile0_fails(run, transcript(run.run_dir, run.sim_log_tail))
                        if not caught:
                            basis = "tile 0 reached its good trap in every program"
                        row.update(tile0_caught=str(caught), tile0_basis=basis)
                    row["extra_runs"] = ";".join(extra)
            finally:
                close_nodes(nodes)
                restore(root)
                clear_build_cache(root)
            row.update(utc=datetime.now(timezone.utc).strftime("%F %T"), commit=commit,
                       wall_s=round(time.monotonic() - started, 1))
            with open(RESULTS, "a", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=RESULT_FIELDS)
                if new_file:
                    writer.writeheader()
                    new_file = False
                writer.writerow(row)
            print(f"   {row['status']}  {row.get('gate_verdicts', '')}  tile0 {row.get('tile0_caught', '')} "
                  f"({row.get('tile0_basis', '')})  {row.get('extra_runs', '')}  {row['wall_s']}s", flush=True)
            if m["id"] == "M000" and row["status"] != "survived":
                raise SystemExit("the unmutated design does not pass every gate program; stopping")
    finally:
        ray.shutdown()
    return 0


def tile0_verdict(run, seen: dict[str, str]) -> tuple[bool | None, str]:
    """Whether a tile-0 finish mask would also fail *run*: (True, basis), (False, basis), or (None, basis) when
    the run ended on another tile's timeout before tile 0 reached its good trap."""
    if "0" in seen["good_tiles"].split(";"):
        return False, "transcript: tile 0 reached its good trap"
    # The PicoRV32 tile never runs threads 1 to 3, so their slots time out rtl_timeout cycles after reset under any
    # finish mask. Only a timeout of thread 0 on tiles 1 to 3 alone, which a tile-0 mask would not count, leaves
    # the tile-0 verdict open.
    slots = [s for s in seen["timeout_slots"].split(";") if s]
    if slots and all(s.endswith(".0") and not s.startswith("0.") for s in slots):
        return None, "another tile timed out first"
    return True, f"transcript: run ended ({run.verdict}) before tile 0 reached its good trap"


def wilson(k: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    """The 95% Wilson score interval of k successes in n."""
    if n == 0:
        return 0.0, 1.0
    p, d = k / n, 1 + z * z / n
    mid, half = (p + z * z / (2 * n)) / d, z * (p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5 / d
    return max(0.0, mid - half), min(1.0, mid + half)


def summarize() -> None:
    """mutation_pico_summary.csv: outcomes and score (killed / built) for all mutants, per region, per operator."""
    rows = [r for r in csv.DictReader(open(RESULTS, newline="")) if r["id"] != "M000"]
    groups = [("all", "all", rows)]
    for key in ("region", "operator"):
        groups += [(key, v, [r for r in rows if r[key] == v]) for v in sorted({r[key] for r in rows})]
    with open(SUMMARY, "w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["group", "value", "mutants", "build_failed", "built", "killed", "survived", "score",
                         "ci95_low", "ci95_high", "tile0_caught"])
        for group, value, part in groups:
            n = collections.Counter(r["status"] for r in part)
            built = n["killed"] + n["survived"]
            low, high = wilson(n["killed"], built)
            caught = sum(r["tile0_caught"] == "True" for r in part)
            line = [group, value, len(part), n["build_failed"], built, n["killed"], n["survived"],
                    f"{n['killed'] / built:.3f}" if built else "", f"{low:.3f}", f"{high:.3f}", caught]
            writer.writerow(line)
            print(*line, sep="  ")
    print("survivors:", " ".join(r["id"] for r in rows if r["status"] == "survived"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--piton-root")
    ap.add_argument("--summary", action="store_true", help="write mutation_pico_summary.csv from the results and exit")
    ap.add_argument("--list", action="store_true", help="write mutation_pico_mutants.csv and exit")
    ap.add_argument("--target", type=int, default=TARGET, help="mutants in the list")
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--limit", type=int, help="run only the mutants of the lowest ranks, up to this many")
    ap.add_argument("--only", nargs="*", help="run only these mutant ids")
    args = ap.parse_args()
    if args.summary:
        summarize()
        return 0
    if not args.piton_root:
        ap.error("--piton-root is required unless --summary is given")
    if args.list:
        make_list(str(Path(args.piton_root).expanduser().resolve()), args.target, args.seed)
        return 0
    return run_batch(args.piton_root, args.limit, args.only)


if __name__ == "__main__":
    sys.exit(main())
