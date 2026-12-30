"""Bundle a page with d3 and three.js, and see in the browser that it runs together with Plotly and JSROOT."""

import subprocess
import sys
from pathlib import Path
from tempfile import mkdtemp

from playwright.sync_api import sync_playwright
from plotly.graph_objects import Bar, Figure

SCRIPT = """
import {select} from "d3";
import {Scene} from "three";
select("body").append("b").text(`${new Scene().type} ${typeof JSROOT.draw}`);
"""
WEB = Path("/opt/web/node_modules")

here = Path(mkdtemp())
(here / "page.js").write_text(SCRIPT)
bundle = [
    str(WEB / "@esbuild/linux-x64/bin/esbuild"),
    str(here / "page.js"),
    "--bundle",
    "--minify",
]
script = subprocess.run(
    bundle, env={"NODE_PATH": str(WEB)}, check=True, stdout=subprocess.PIPE, text=True
).stdout
plot = Figure(Bar(y=[1, 3, 2])).to_html(full_html=False)
jsroot = Path(sys.prefix, "js/build/jsroot.js").read_text()
page = here / "page.html"
page.write_text(
    f"<body>{plot}<script>{jsroot}</script><script>{script}</script></body>"
)

with sync_playwright() as play:
    browser = play.chromium.launch()
    tab = browser.new_page()
    tab.goto(page.as_uri())
    assert tab.locator("b").inner_text() == "Scene function"
    assert tab.locator(".barlayer path").count() == 3
    print("Chromium", browser.version)
