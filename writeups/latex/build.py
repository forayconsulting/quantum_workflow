"""Build qattest-whitepaper.pdf from ../qattest-whitepaper.md. Needs pandoc and pdflatex."""
import re, subprocess, pathlib, shutil
here = pathlib.Path(__file__).parent
md = (here.parent / "qattest-whitepaper.md").read_text()
abstract = md.split("## Abstract\n", 1)[1].split("\n## ", 1)[0].strip()
body = "## 1. Introduction" + md.split("## 1. Introduction", 1)[1]
body = re.sub(r"^## \d+\. ", "## ", body, flags=re.M)
for h in ("Reproducing the results", "References"):
    body = body.replace(f"## {h}", f"## {h} {{-}}")
body = body.replace("](../", "](https://github.com/forayconsulting/quantum_workflow/blob/master/")
body = re.sub(r"(?<!# The simulated results in )Section (\d+)", r"Section~\1", body)

def tex(src):
    return subprocess.run(["pandoc", "-f", "markdown-implicit_figures+smart", "-t", "latex", "--no-highlight", "--shift-heading-level-by=-1"],
                          input=src, capture_output=True, text=True, check=True).stdout

figs = {"protocol": "figprotocol", "spe": "figspe", "predictions": "figpred", "evidence": "figevidence", "zz": "figzz"}
def fig(m):
    cap = re.sub(r"^Figure \d+\. ", "", m.group(1))
    return ("\n```{=latex}\n\\begin{figure}[!htb]\\centering\\%s\\caption{%s}\\end{figure}\n```\n"
            % (figs[m.group(2)], tex(cap).strip()))
body = re.sub(r"!\[(.*?)\]\(figures/(\w+)\.png\)", fig, body)
out = tex(body)
out = re.sub(r"\[(\d+)\]", r"{[\1]}", out)
(here / "abstract.tex").write_text(tex(abstract))
(here / "body.tex").write_text(out)
for _ in range(2):
    subprocess.run(["pdflatex", "-interaction=nonstopmode", "-halt-on-error", "main.tex"], cwd=here, check=True,
                   capture_output=True)
shutil.copy(here / "main.pdf", here.parent / "qattest-whitepaper.pdf")
