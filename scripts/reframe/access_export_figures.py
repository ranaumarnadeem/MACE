"""Each figure of the IEEE Access paper as its own vector PDF, for upload as separate figure files.

Builds paper/access/figures_export.tex, which ships every figure as a page cut to the figure, and splits it into
paper/access/figures/pdf/fig<N>_<name>.pdf in the paper's figure order. A page that holds a raster image fails the
run, so every exported figure is vector paths and text.

Run, in WSL, from the repo root (needs latexmk on PATH and PyMuPDF):
    python3 scripts/reframe/access_export_figures.py
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pymupdf

PAPER = Path(__file__).resolve().parents[2] / "paper" / "access"
OUT = PAPER / "figures" / "pdf"
MM = 25.4 / 72


def main() -> int:
    subprocess.run(["latexmk", "-pdf", "-interaction=nonstopmode", "-halt-on-error", "figures_export.tex"],
                   cwd=PAPER, check=True, stdout=subprocess.DEVNULL)
    names = re.findall(r"^\\exportfig\{(\w+)\}", (PAPER / "figures_export.tex").read_text(), flags=re.M)
    src = pymupdf.open(PAPER / "figures_export.pdf")
    assert src.page_count == len(names), (src.page_count, names)
    OUT.mkdir(parents=True, exist_ok=True)
    for i, (name, page) in enumerate(zip(names, src), start=1):
        images = page.get_images(full=True)
        assert not images, f"{name}: {len(images)} raster images"
        dst = pymupdf.open()
        dst.insert_pdf(src, from_page=i - 1, to_page=i - 1)
        path = OUT / f"fig{i}_{name.removeprefix('fig_')}.pdf"
        dst.save(path, garbage=4, deflate=True)
        print(f"{path.relative_to(PAPER)}: {page.rect.width * MM:.0f} x {page.rect.height * MM:.0f} mm, "
              f"{len(page.get_drawings())} vector paths, {len(page.get_fonts())} embedded fonts, no raster images")
    return 0


if __name__ == "__main__":
    sys.exit(main())
