"""Tables of the revised IEEE Access paper's supplementary file, from the archived result files.

Writes supplement_tables.tex, which paper/access_rev/supplement.tex reads: every planted fault and what caught it, the
stalled-tile designs, the cache-search baselines that the paper leaves out, and the 12 cache-size rules.

Run from the repo root:
    python scripts/reframe/access_supplement.py paper/access_rev/supplement_tables.tex
"""

from __future__ import annotations

import re
import sys
from collections import Counter
from pathlib import Path

from access_numbers import read
from access_revision import CANNOT, GATE, HIDDEN

FLAGS = "reset value of a decode flag, which the first decode overwrites"
PORT = "coprocessor-port value that the core reads only when a unit is ready"
COMPRESSED = "register of the compressed-ISA logic, which is off"
# Why each of the 40 later faults that survive the stronger gate does (mutation_pico_README.md). The reasons of the
# first 60 are in mutation_pico_survivors.csv.
REASON = {"M004": PORT, "M006": PORT, "M008": COMPRESSED, "M009": COMPRESSED,
          **{i: FLAGS for i in ("M033", "M034", "M035", "M036", "M037")},
          "M012": "drops the reset of mem_valid; Verilator starts it at 0",
          "M002": "the reset that a write to address 0xffffffff triggers", "M027": "counter read", "M028": "counter read",
          "M077": "misaligned-access trap; every program's accesses are aligned"}
METHODS = [("mace", "MACE"), ("tpe_feasible_s2", "TPE, start-up 2"), ("tpe_feasible_s5", "TPE, start-up 5"),
           ("tpe_feasible_s10", "TPE, start-up 10"), ("random_feasible", "Random"),
           ("tpe_plain_s2", "Plain TPE, start-up 2"), ("tpe_plain_s5", "Plain TPE, start-up 5"),
           ("tpe_plain_s10", "Plain TPE, start-up 10"), ("grid18", "Coarse grid of 18")]
CODESIGN = {"Matrix multiply": "codesign/matmul/", "Streaming": "codesign/stream_dot_area95/"}


def tex(text: str) -> str:
    out = "".join({"\\": r"\textbackslash{}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}", "{": r"\{",
                   "}": r"\}"}.get(c, "\\" + c if c in "&%$#_" else c) for c in text)
    return out.replace("<", r"\textless{}").replace(">", r"\textgreater{}").replace("|", r"\textbar{}")


def code(text: str) -> str:
    """*text* in typewriter type that can break after an operator, a comma, a bracket, or a space."""
    parts = re.split(r"(?<=[ ,()\[\]=&|+])", text)
    return r"\texttt{" + r"\allowbreak{}".join(tex(p) for p in parts if p) + "}"


def faults() -> list[str]:
    site = {r["id"]: r for r in read(GATE + "mutation_pico_mutants.csv")}
    sixty = {r["id"]: r for r in read(GATE + "mutation_pico.csv") if r["id"] != "M000"}
    isa = {r["id"]: r for r in read(GATE + "mutation_pico_isa.csv") if r["id"] != "M000"}
    forty = {r["id"]: r for r in read(GATE + "mutation_pico_unseen.csv") if r["id"] != "M000"}
    tile = {r["id"]: r for r in read(GATE + "mutation_pico_tile_tests.csv") if r["stage"] != "control"}
    why = {r["id"]: r["reason"] for r in read(GATE + "mutation_pico_survivors.csv")} | REASON
    rows, tally = [], Counter()
    for i in sorted(sixty | forty):
        first = sixty.get(i) or forty[i]
        if first["status"] == "killed" and (i in sixty or first["killed_by_five"] == "True"):
            kind, by = "five", first["failed_program"]
        else:
            last = tile.get(i) or isa.get(i) or first
            kind, by = ("stronger", last["failed_program"]) if last["status"] == "killed" else ("none", "")
        tally["first 60" if i in sixty else "other 40", kind] += 1
        if kind == "none":
            cls = "cannot change a result" if i in CANNOT else "hidden by the simulator" if i in HIDDEN else "not exercised"
            by = f"None: {cls} ({tex(why[i])})"
        else:
            by = {"five": "Five", "stronger": "Stronger"}[kind] + ": " + code(by)
        s = site[i]
        rows.append(f"{i} & {'1' if i in sixty else '2'} & {s['line']} & {tex(s['region'].replace('_', ' '))} & "
                    f"{code(s['subtype'])} & {code(s['original'])} & {by} \\\\")
    want = {("first 60", "five"): 34, ("first 60", "stronger"): 17, ("first 60", "none"): 9,
            ("other 40", "five"): 12, ("other 40", "stronger"): 14, ("other 40", "none"): 14}
    assert tally == want, tally
    return [r"\newcommand{\FaultRows}{%", *rows, "}"]


def regions() -> list[str]:
    site = {r["id"]: r["region"] for r in read(GATE + "mutation_pico_mutants.csv")}
    five = {r["id"] for r in read(GATE + "mutation_pico.csv") if r["status"] == "killed"} | {
        r["id"] for r in read(GATE + "mutation_pico_unseen.csv") if r["killed_by_five"] == "True"}
    tile = {r["id"]: r["status"] for r in read(GATE + "mutation_pico_tile_tests.csv") if r["stage"] != "control"}
    later = {r["id"]: r["status"] for f in ("mutation_pico_isa.csv", "mutation_pico_unseen.csv") for r in read(GATE + f)}
    now = five | {i for i, s in (later | tile).items() if s == "killed"}
    assert (len(five), len(now)) == (46, 77), (len(five), len(now))
    name = {"alu": "ALU", "load_store": "Load and store"}
    rows = [f"{name.get(g, g.replace('_', ' ').capitalize())} & {n} & {sum(site[i] == g for i in five)} & "
            f"{sum(site[i] == g for i in now)} \\\\" for g, n in Counter(site.values()).most_common()]
    return [r"\newcommand{\RegionRows}{%", *rows, r"\midrule", "All & 100 & 46 & 77 \\\\", "}"]


def stalled() -> list[str]:
    rows = [f"{r['mesh']} & {r['tile_held']} & " + " & ".join(r[k] for k in ("R1", "R2", "R3", "R4")) + r" & reject \\"
            for r in read(GATE + "tile_sweep.csv")]
    assert len(rows) == 20 and all(r["full_verdict"] == "addi.S:timeout" for r in read(GATE + "tile_sweep.csv"))
    return [r"\newcommand{\StalledRows}{%", *rows, "}"]


def searches() -> list[str]:
    out = [r"\newcommand{\SearchRows}{%"]
    for program, folder in CODESIGN.items():
        by = {r["method"]: r for r in read(folder + "summary.csv")}
        out.append(rf"\multicolumn{{7}}{{@{{}}l}}{{\textit{{{program}}}}} \\")
        for key, name in METHODS:
            r = by[key]
            cells = [r["runs"], r["opt_reached"], r["opt_median"] or "--", r["opt@5"],
                     r["1pct_reached"], r["1pct@5"]]
            assert r["opt@20"] == r["opt_reached"] and r["1pct@20"] == r["1pct_reached"]
            out.append(f"{name} & " + " & ".join(cells) + r" \\")
        out.append(r"\addlinespace")
    return [*out[:-1], "}"]


def rules() -> list[str]:
    names = {"l1d": "L1D", "l15": "L1.5", "l2": "L2"}
    pos = [{r["rule"]: f"{r['opt_from']}--{r['opt_to']}" for r in read(folder + "rules.csv")} for folder in CODESIGN.values()]
    assert set(pos[0]) == set(pos[1]) and len(pos[0]) == 12
    rows = []
    for rule in pos[0]:
        size, order = rule.split(": ")
        rows.append(f"{size.capitalize()} & {', '.join(names[c] for c in order.split(', '))} & {pos[0][rule]} & {pos[1][rule]} \\\\")
    return [r"\newcommand{\RuleRows}{%", *rows, "}"]


def main() -> int:
    out = ["% Written by scripts/reframe/access_supplement.py."]
    for part in (faults, regions, stalled, searches, rules):
        out += part()
    Path(sys.argv[1]).write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")
    print("wrote", sys.argv[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
