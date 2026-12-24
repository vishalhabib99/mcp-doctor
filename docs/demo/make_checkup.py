"""Build docs/checkup.svg from docs/demo/checkup.txt: a real run of
`mcp-doctor checkup --config mcp.json --fix` on 2026-12-24, answered with "y". The config
held three published servers as they install that day: office-powerpoint-mcp-server,
serper-mcp-server (with a made-up key) and mcp-server-time. Two things were changed in the
output: the backup's folder is shown as the default one, and the token total and the
"something wrong?" link are left out.

    python docs/demo/make_checkup.py
"""
import re
from html import escape
from pathlib import Path

HERE = Path(__file__).resolve().parent
COMMAND = "mcp-doctor checkup --config mcp.json --fix"
W, CH, LH, X, Y, CYCLE = 940, 8.13, 21, 24, 84, 16.0
FG, DIM, GREEN = "#e6edf3", "#8b949e", "#3fb950"
LABELS = {"BROKEN": "#f85149", "WARNING": "#d29922", "UP, LOGIN": "#58a6ff", "OK": GREEN}

lines = (HERE / "checkup.txt").read_text().rstrip().splitlines()
H = Y + LH * (len(lines) + 1) + 14
css, body = [], []


def text(y, spans, delay):
    """One row, hidden until `delay` seconds into the loop. Without motion, all rows show."""
    at = delay / CYCLE * 100
    name = f"r{len(css)}"
    css.append(f"@keyframes {name}{{0%,{at:.2f}%{{opacity:0}}{at + .01:.2f}%,100%{{opacity:1}}}}"
               f".{name}{{animation:{name} {CYCLE}s linear infinite}}")
    row = "".join(f'<tspan fill="{color}">{escape(part)}</tspan>' for part, color in spans)
    body.append(f'<text class="{name}" x="{X}" y="{y}" xml:space="preserve">{row}</text>')


text(Y, [("$ ", GREEN), (COMMAND, FG)], 0.2)
delay = 1.4
for i, line in enumerate(lines, 1):
    label = next((name for name in LABELS if line.startswith(name + " ")), None)
    if label:
        delay += 0.55
        name, facts = re.fullmatch(r"(.*?)((?:  \(.*\))?)", line[len(label):]).groups()
        spans = [(label, LABELS[label]), (name, FG), (facts, DIM)]
    elif line.strip().startswith("Fix: "):
        spans = [(line[:line.index("Fix: ") + 5], GREEN), (line[line.index("Fix: ") + 5:], FG)]
    elif ": works with " in line:
        delay += 0.9
        name, how = line.split(": works with ")
        spans = [(name, FG), (": works", GREEN), (" with " + how, DIM)]
    elif line.startswith(("Trying", "To add", "Make these", "Repaired")):
        delay += 0.9
        spans = [(line, GREEN if line.startswith("Repaired") else FG)]
    else:
        spans = [(line, FG if line.startswith(" ") else DIM)]
    if line:
        text(Y + LH * i, spans, delay)
    assert X + len(line) * CH < W - 10, f"too long for the frame: {line}"

(HERE.parent / "checkup.svg").write_text(f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" role="img"
 aria-label="mcp-doctor checkup --fix finds two broken MCP servers, starts each one with a repair to prove it works, asks, and then repairs both">
<style>
text{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;font-size:13.5px;white-space:pre}}
{"".join(css)}
@media (prefers-reduced-motion: reduce){{*{{animation:none!important}}}}
</style>
<rect width="{W}" height="{H}" rx="12" fill="#0d1117"/>
<rect width="{W}" height="54" rx="12" fill="#161b22"/><rect y="42" width="{W}" height="12" fill="#161b22"/>
<circle cx="26" cy="27" r="6.5" fill="#ff5f57"/><circle cx="48" cy="27" r="6.5" fill="#febc2e"/><circle cx="70" cy="27" r="6.5" fill="#28c840"/>
<text x="94" y="32" fill="{DIM}">repair my broken MCP servers</text>
{"".join(body)}
</svg>
""")
