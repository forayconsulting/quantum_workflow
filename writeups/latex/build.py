"""Build qattest-whitepaper.pdf from ../qattest-whitepaper.md. Needs pandoc and pdflatex."""
import re, subprocess, pathlib, shutil
here = pathlib.Path(__file__).parent
md = (here.parent / "qattest-whitepaper.md").read_text()

def tex(src, *extra):
    return subprocess.run(["pandoc", "-f", "markdown-implicit_figures+smart", "-t", "latex", "--no-highlight",
                           "--shift-heading-level-by=-1", *extra],
                          input=src, capture_output=True, text=True, check=True).stdout.strip()

front, rest = md.split("## In plain terms\n", 1)
lead, body = rest.split("## 1. Introduction", 1)
title = re.search(r"^# (.+)$", front, re.M).group(1)
subtitle = re.search(r"^\*\*(.+)\*\*$", front, re.M).group(1)
standfirst = re.search(r"^\*([^*].+)\*$", front, re.M).group(1)

body = "## 1. Introduction" + body
body = re.sub(r"^## \d+\. ", "## ", body, flags=re.M)
for h in ("Reproducing the results", "References"):
    body = body.replace(f"## {h}", f"## {h} {{-}}")
body = body.replace("](../", "](https://github.com/forayconsulting/quantum_workflow/blob/master/")
body = re.sub(r"(?<!# The simulated results in )Section (\d+)", "Section\u00a0\\1", body)
lead = re.sub(r"Section (\d+)", "Section\u00a0\\1", lead)
# The first words of the paper are set in small caps.
body = body.replace("Over the past several years,", "[Over the past several years,]{.smallcaps}", 1)

# name -> (macro in figures.tex, layout)
figs = {"protocol": ("figprotocol", "widefig"), "spe": ("figspe", "widefig"), "evidence": ("figevidence", "widefig"),
        "predictions": ("figpred", "sidefig"), "zz": ("figzz", "sidefig")}
def fig(m):
    cap = re.sub(r"^Figure \d+\. ", "", m.group(1))
    macro, layout = figs[m.group(2)]
    return "\n```{=latex}\n\\%s{\\%s}{%s}\n```\n" % (layout, macro, tex(cap))
body = re.sub(r"!\[(.*?)\]\(figures/(\w+)\.png\)", fig, body)
out = re.sub(r"\[(\d+(?:, \d+)*)\]", r"{[\1]}", tex(body))

for name, text in (("title", title), ("subtitle", subtitle), ("standfirst", standfirst), ("lead", lead)):
    (here / f"{name}.tex").write_text(tex(text) + "\n")
(here / "body.tex").write_text(out + "\n")
for _ in range(2):
    subprocess.run(["pdflatex", "-interaction=nonstopmode", "-halt-on-error", "main.tex"], cwd=here, check=True,
                   capture_output=True)
shutil.copy(here / "main.pdf", here.parent / "qattest-whitepaper.pdf")
