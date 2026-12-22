"""The IEEE Access paper for Overleaf, in two forms.

paper/overleaf/ (zipped to paper/mace_access_overleaf.zip) is the project to submit. It holds the support files of the
IEEE Access LaTeX template, unchanged, and the paper's own files:
- access.tex: the paper in one file, named as in the template. The preamble, sections, and tables are inlined, the
  number macros are replaced by their values, and comments are removed.
- references.bib: the bibliography, without its comment lines.
- fig1.pdf, fig2.pdf, ...: the figures, one vector PDF each, from access_export_figures.py (run that first after
  changing a figure).

paper/overleaf_main.tex is the same paper as one file to paste over main.tex in the authors' working Overleaf project.
That project holds figures.pdf (one page per figure) and no references.bib, so this file embeds the bibliography and
reads the figures as pages. It also loads soul, for the authors' highlights.

The sources in paper/access/ stay the master copy; rerun this after editing them. Run, in WSL, from the repo root:
    python3 scripts/reframe/access_overleaf.py
"""

from __future__ import annotations

import re
import shutil
import sys
import zipfile
from pathlib import Path

PAPER = Path(__file__).resolve().parents[2] / "paper" / "access"
OUT = PAPER.parent / "overleaf"
ZIP = PAPER.parent / "mace_access_overleaf.zip"
PASTE = PAPER.parent / "overleaf_main.tex"
# The template's support files (ACCESS_latex_template_20260513 less its sample paper and images); the t1* font, map,
# and font definition files are added by template_files().
TEMPLATE = ["IEEEtran.bst", "IEEEtran.cls", "ieeeaccess.cls", "spotcolor.sty", "bullet.png", "logo.png",
            "notaglinelogo.png"]
NUMBERS = ["numbers", "numbers_reframe", "numbers_figures"]
DEF = re.compile(r"^\\newcommand\{\\([A-Za-z]+)\}\{(.*)\}$")


def template_files() -> list[str]:
    return TEMPLATE + sorted(p.name for p in PAPER.glob("t1*") if p.suffix in (".fd", ".map", ".pfb", ".tfm"))


def cut(text: str, start: str, end: str) -> str:
    """*text* without the span from the line that starts with *start* through the next line that starts with *end*."""
    i = text.index("\n" + start) + 1
    j = text.index("\n" + end, i) + 1
    j = text.index("\n", j) + 1
    return text[:i] + text[j:]


def expand(text: str) -> str:
    """Inline every \\input of a section or table file, recursively."""
    def sub(m: re.Match) -> str:
        return expand((PAPER / f"{m.group(1)}.tex").read_text().rstrip("\n"))
    return re.sub(r"^\\input\{((?:sec|tables)/[\w]+)\}$", sub, text, flags=re.M)


def inline(text: str, defs: dict[str, str]) -> str:
    """*text* with each macro of *defs* replaced by its value, with the {} or spaces that TeX drops after it."""
    pat = re.compile(r"\\(" + "|".join(sorted(defs, key=len, reverse=True)) + r")(?![A-Za-z])(?:\{\}| *)")
    while True:
        new = pat.sub(lambda m: defs[m.group(1)], text)
        if new == text:
            return new
        text = new


def strip_comments(text: str) -> str:
    """*text* without comments, typeset the same: a comment line goes, and a comment after text keeps its % only
    where no space comes before it."""
    out = []
    for line in text.split("\n"):
        m = re.search(r"(?<!\\)%", line)
        if m is None:
            out.append(line)
        elif line[:m.start()].strip():
            head = line[:m.start()]
            out.append(head.rstrip() if head != head.rstrip() else head + "%")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out))


def main() -> int:
    figs = re.findall(r"^\\exportfig\{(\w+)\}", (PAPER / "figures_export.tex").read_text(), flags=re.M)

    pre = (PAPER / "preamble.tex").read_text()
    # The pgf packages and their fixes: the figures are PDF files here.
    pre = cut(pre, r"\let\accessyear\year", r"\makeatother")
    pre = cut(pre, r"\pgfplotsset{", "}")
    pre = cut(pre, "% Chart colors", r"\definecolor{cAxis}")
    for line in [r"\graphicspath{{figures/}}", r"\newcommand{\sys}{MACE}"] + [rf"\input{{{n}}}" for n in NUMBERS]:
        assert line + "\n" in pre, line
        pre = pre.replace(line + "\n", "")
    assert "pgf" not in pre and "tikz" not in pre, pre

    defs = {"sys": "MACE"}
    for n in NUMBERS:
        for line in (PAPER / f"{n}.tex").read_text().splitlines():
            if line.startswith("%") or not line.strip():
                continue
            m = DEF.match(line)
            assert m, line
            defs[m.group(1)] = m.group(2)

    main_tex = (PAPER / "main.tex").read_text()
    body = main_tex[main_tex.index(r"\documentclass"):]
    body = expand(body.replace(r"\input{preamble}", pre.rstrip("\n")))
    body = strip_comments(inline(body, defs))
    left = sorted(k for k in defs if re.search(rf"\\{k}(?![A-Za-z])", body))
    assert not left, left

    def figures(template: str) -> str:
        """*body* with each \\input of a figure replaced by *template*, which takes the figure's number."""
        def fig(m: re.Match) -> str:
            return template.format(figs.index(m.group(1)) + 1)
        out, n = re.subn(r"^\\input\{figures/(\w+)\}$", fig, body, flags=re.M)
        assert n == len(figs), (n, figs)
        assert r"\input{" not in out, "an \\input was not inlined"
        return out

    bib = "\n".join(l for l in (PAPER / "references.bib").read_text().splitlines() if not l.lstrip().startswith("%"))
    bib = re.sub(r"\n{3,}", "\n\n", bib).strip("\n") + "\n"

    files = {"access.tex": figures(r"\includegraphics{{fig{}}}"), "references.bib": bib}
    copies = {f"fig{i}.pdf": PAPER / "figures" / "pdf" / f"fig{i}_{name.removeprefix('fig_')}.pdf"
              for i, name in enumerate(figs, 1)}
    copies |= {f: PAPER / f for f in template_files()}
    OUT.mkdir(parents=True, exist_ok=True)
    for p in OUT.iterdir():
        if p.name not in files and p.name not in copies:
            p.unlink()
    for name, text in files.items():
        (OUT / name).write_text(text)
    for name, src in copies.items():
        shutil.copyfile(src, OUT / name)
    names = sorted(files) + sorted(copies)
    with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED) as z:
        for name in names:
            z.write(OUT / name, name)

    paste = figures(r"\includegraphics[page={}]{{figures.pdf}}").replace(r"\usepackage{url}" + "\n",
                                                                         r"\usepackage{url}" + "\n" + r"\usepackage{soul}" + "\n")
    PASTE.write_text("\\begin{filecontents*}[overwrite]{references.bib}\n" + bib + "\\end{filecontents*}\n\n" + paste)
    print(f"{OUT}: access.tex ({(OUT / 'access.tex').stat().st_size // 1024} KB), references.bib, {len(figs)} figures, "
          f"{len(template_files())} template files; {ZIP.name} ({ZIP.stat().st_size // 1024} KB); {PASTE.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
