"""Export the completed fast comparison without including partial packet outputs."""
from base64 import b64encode
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

import mistune
from bs4 import BeautifulSoup

BASE = Path(__file__).resolve().parent


def export():
    source = (BASE / "REPORT.md").read_text(encoding="utf-8")
    render = mistune.create_markdown(escape=True, plugins=["table"])
    doc = BeautifulSoup(render(source), "html.parser")
    assert len(doc.find_all("table")) == 4
    chart = doc.find("img")
    assert chart["src"] == "comparison.png"
    chart["src"] = "data:image/png;base64," + b64encode((BASE / chart["src"]).read_bytes()).decode()
    for table in doc.find_all("table"):
        table.wrap(doc.new_tag("div"))
    head = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>256 / 576 GPU | GA8</title>
<style>
body{max-width:960px;margin:2rem auto;padding:0 1rem;font:16px/1.75 system-ui;color:#20272b}
h1{font-size:1.5rem}h2{font-size:1.2rem;margin-top:2rem}
div{overflow-x:auto}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:.4rem .65rem;border-bottom:1px solid #c9d3d2;white-space:nowrap}
th{background:#e6f2ee}img{max-width:100%;height:auto}table,img{break-inside:avoid}
</style><body>"""
    (BASE / "REPORT.html").write_text(head + str(doc) + "</body></html>", encoding="utf-8")
    outputs = "REPORT.md REPORT.html comparison.png profiles.csv traffic.csv summary.csv estimates.csv paths.csv"
    files = [BASE / name for name in outputs.split()]
    for folder in ["inputs", "one_step", "quick"]:
        files.extend(sorted(p for p in (BASE / folder).iterdir() if p.is_file()))
    assert len(list((BASE / "quick").glob("*.csv"))) == 220
    target = BASE / "GA8_results.zip"
    with ZipFile(target, "w", ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(BASE))
    with ZipFile(target) as archive:
        assert archive.testzip() is None
        print(len(archive.namelist()), "files;", target.stat().st_size, "bytes")


if __name__ == "__main__":
    export()
