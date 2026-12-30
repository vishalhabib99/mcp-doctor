"""Build docs/revive.svg from docs/demo/revive.txt: a real run of `mcp-doctor revive shell-gpt`
on 2026-12-30, where uvx picks Python 3.15. The output is unchanged.

    python docs/demo/make_revive.py
"""
from html import escape
from pathlib import Path

HERE = Path(__file__).resolve().parent
W, LH, X, Y, CYCLE = 940, 24, 24, 88, 12.0
FG, DIM, GREEN, RED = "#e6edf3", "#8b949e", "#3fb950", "#f85149"

rows = [([("$ ", GREEN), ("mcp-doctor revive shell-gpt", FG)], 0.2)]
delay = 1.2
for line in (HERE / "revive.txt").read_text().rstrip().splitlines():
    delay += 0.9 if line else 0
    if line.startswith("  as is: "):
        spans = [("  as is: ", DIM), (line[9:], RED)]
    elif line.startswith("WORKS"):
        spans = [("WORKS", GREEN), (line[5:], FG)]
    else:
        spans = [(line, FG if line.startswith("  uv ") else DIM)]
    rows.append((spans, delay))

css, body = [], []
for i, (spans, delay) in enumerate(rows):
    at = delay / CYCLE * 100
    css.append(f"@keyframes r{i}{{0%,{at:.2f}%{{opacity:0}}{at + .01:.2f}%,100%{{opacity:1}}}}"
               f".r{i}{{animation:r{i} {CYCLE}s linear infinite}}")
    row = "".join(f'<tspan fill="{color}">{escape(part)}</tspan>' for part, color in spans)
    body.append(f'<text class="r{i}" x="{X}" y="{Y + LH * i}" xml:space="preserve">{row}</text>')
H = Y + LH * len(rows)

(HERE.parent / "revive.svg").write_text(f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" role="img"
 aria-label="mcp-doctor revive finds that shell-gpt, which crashes on a fresh install, starts once the click package is added">
<style>
text{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;font-size:15px;white-space:pre}}
{"".join(css)}
@media (prefers-reduced-motion: reduce){{*{{animation:none!important}}}}
</style>
<rect width="{W}" height="{H}" rx="12" fill="#0d1117"/>
<rect width="{W}" height="54" rx="12" fill="#161b22"/><rect y="42" width="{W}" height="12" fill="#161b22"/>
<circle cx="26" cy="27" r="6.5" fill="#ff5f57"/><circle cx="48" cy="27" r="6.5" fill="#febc2e"/><circle cx="70" cy="27" r="6.5" fill="#28c840"/>
{"".join(body)}
</svg>
""")
