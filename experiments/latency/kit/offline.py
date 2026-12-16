"""Make a standalone, printable copy of the two reports with all charts embedded."""
import base64
from pathlib import Path
import mistune
from bs4 import BeautifulSoup

ROOT=Path(__file__).resolve().parent
OUT=ROOT/"AIDC_Latency.html"
STYLE="""
body{margin:0 auto;max-width:1000px;padding:20px 5% 80px;color:#182435;font:16px/1.8 system-ui,"Microsoft YaHei",sans-serif;overflow-wrap:anywhere}
h1,h2{line-height:1.42;color:#14394f}h1{font-size:1.85rem}h2{font-size:1.4rem;margin-top:2.2em}
article+article{margin-top:3em;border-top:3px solid #08776b;padding-top:2em}
img{width:100%;height:auto;display:block}table{width:100%;border-collapse:collapse;line-height:1.5;font-size:.9rem;font-variant-numeric:tabular-nums}
td,th{padding:.6em .5em;text-align:right;border-bottom:1px solid #c5d4dd}th{background:#e4f0ef;color:#123f43}
td:first-child,th:first-child{text-align:left}tbody tr:nth-child(even){background:#f4f7f9}section{overflow-x:auto}
li{margin:.6em 0}@media(max-width:650px){table{min-width:580px}h1{font-size:1.5rem}}
@media print{body{font-size:10pt;padding:0}article+article{break-before:page}h1,h2{break-after:avoid}table{font-size:8pt}tr,table,img{break-inside:avoid}section{overflow:visible}}
"""
md=mistune.create_markdown(escape=True,plugins=["table"])
doc=BeautifulSoup('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>AIDC 时延实验：训练回放与通信对照</title></head><body></body></html>',"html.parser")
style=doc.new_tag("style")
style.string=STYLE
doc.head.append(style)
for i,src in enumerate([ROOT/"local/REPORT.md",ROOT/"REPORT.md"]):
    fragment=BeautifulSoup(md(src.read_text()),"html.parser")
    if i:
        fragment.p.decompose()
        fragment.h1.string="附录：第一批固定路径与缩量对照"
    for link in fragment.find_all("a"):link.unwrap()
    for figure in fragment.find_all("img"):
        path=(src.parent/figure["src"]).resolve()
        assert path.is_relative_to(ROOT) and path.suffix==".png"
        figure["src"]="data:image/png;base64,"+base64.b64encode(path.read_bytes()).decode("ascii")
    for tbl in fragment.find_all("table"):
        tbl.wrap(doc.new_tag("section"))
    article=doc.new_tag("article")
    article.append(fragment)
    doc.body.append(article)
OUT.write_text(str(doc),encoding="utf-8")
check=BeautifulSoup(OUT.read_text(),"html.parser")
assert len(check.find_all("img"))==8 and len(check.find_all("table"))>=12
assert not check.select("a,script,iframe,link")
for image in check.find_all("img"):
    assert base64.b64decode(image["src"].split(",",1)[1],validate=True).startswith(b"\x89PNG")
print(OUT.name,len(check.find_all("table")),"tables,",len(check.find_all("img")),"charts,",OUT.stat().st_size,"bytes")
