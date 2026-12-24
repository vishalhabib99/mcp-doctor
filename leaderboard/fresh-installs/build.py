#!/usr/bin/env python3
"""Write the results in data.json into index.html, and draw card.png for link previews.

The page is plain HTML with the results in it, so previews, search engines and readers
without JavaScript see them too. Needs Pillow. Run once, on a fresh checkout.
"""

from __future__ import annotations

import datetime
import json
import re
from html import escape
from pathlib import Path

HERE = Path(__file__).resolve().parent
LABEL = {"fails": "Fails", "starts": "Starts", "unsettled": "Not settled"}


def day(iso: str) -> str:
    d = datetime.date.fromisoformat(iso)
    return f"{d:%B} {d.day}, {d.year}"


def anchor(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def is_old(r: dict) -> bool:
    return bool(r["status"] == "starts" and r.get("installed") and r.get("version") and r["installed"] != r["version"])


def headline(servers: list[dict]) -> str:
    n = sum(r["status"] == "fails" for r in servers)
    return f"{n} of the {len(servers)} most-downloaded Python MCP servers {'fails' if n == 1 else 'fail'} on a fresh install"


def legend(servers: list[dict]) -> str:
    count = {s: sum(r["status"] == s for r in servers) for s in LABEL}
    return f"{count['fails']} fail · {count['starts']} start · {count['unsettled']} not settled"


def failure(r: dict) -> str:
    out = [f"<h3>{escape(r['name'])} {escape(r.get('installed') or r.get('version') or '')}</h3>"]
    reason = r["reason"][:1].upper() + r["reason"][1:] + "."
    out.append(f"<p>{escape(' '.join(filter(None, [reason, r.get('note')])))}</p>")
    if r.get("repair"):
        options = escape(", ".join(json.dumps(o) for o in r["repair"]))
        out.append(f'<p class="repair"><strong>It starts with</strong> <code>{options}</code> at the front of <code>args</code>.</p>')
    if r.get("installed"):
        got = f"Installed: {r['name']} {r['installed']}"
        if r.get("version") and r["version"] != r["installed"]:
            got += f" (latest on PyPI is {r['version']})"
        out.append(f'<p class="meta">{escape(got + (", mcp " + r["mcp"] if r.get("mcp") else ""))}.</p>')
    meta = f"{r['downloads']:,} downloads a month · failing here since {day(r['since'])}"
    if r.get("link"):
        meta += f' · <a href="{escape(r["link"])}">{"Reported" if "/issues/" in r["link"] else "Repo"}</a>'
    out.append(f'<p class="meta">{meta}</p>')
    return f'<div class="fail">{"".join(out)}</div>'


def repairable(servers: list[dict]) -> str:
    fails = [r for r in servers if r["status"] == "fails"]
    n = sum(bool(r.get("repair")) for r in fails)
    if not n:
        return ""
    return (f"<p>{n} of these {len(fails)} {'starts' if n == 1 else 'start'} again with a small change to your config. "
            "The command above makes it for you, and we use it to test each repair.</p>")


def row(r: dict) -> str:
    version = escape(r.get("installed") or "")
    if is_old(r):
        on = f" on Python {r['python']}" if r.get("python") else ""
        version += f" (old version{escape(on)}, latest is {escape(r['version'])})"
    key = anchor(r["name"])
    tools = "" if r.get("tools") is None else f"{r['tools']:,}"
    return (f'<tr id="{key}"><td><a href="#{key}">{escape(r["name"])}</a></td>'
            f'<td class="{r["status"]}">{LABEL[r["status"]]}</td><td>{version}</td><td>{tools}</td></tr>')


def page(template: str, data: dict) -> str:
    servers = data["servers"]
    order = sorted(servers, key=lambda r: list(LABEL).index(r["status"]))
    parts = {
        "headline": escape(headline(servers)),
        "date": data["checked"],
        "checked": f" Last check: {day(data['checked'])}.",
        "legend": legend(servers),
        "total": str(len(servers)),
        "dots": "".join(f'<i class="{r["status"]}" title="{escape(r["name"])}"></i>' for r in order),
        "repairable": repairable(servers),
        "fails": "".join(failure(r) for r in servers if r["status"] == "fails") or "<p>None right now.</p>",
        "rows": "".join(row(r) for r in servers),
    }
    return re.sub(r"<!--(\w+)-->", lambda m: parts[m[1]], template)


def card(data: dict, path: Path) -> None:
    from PIL import Image, ImageDraw, ImageFont

    servers = data["servers"]
    image = Image.new("RGB", (1200, 630), "#0d1117")
    draw = ImageDraw.Draw(image)
    n = sum(r["status"] == "fails" for r in servers)
    draw.text((70, 50), f"{n} of {len(servers)}", font=ImageFont.load_default(120), fill="#ff7b72")
    draw.text((70, 200), "popular Python MCP servers fail\non a fresh install", font=ImageFont.load_default(54), fill="#f0f6fc", spacing=14)
    order = sorted(servers, key=lambda r: list(LABEL).index(r["status"]))
    for i, r in enumerate(order):
        x, y = 70 + (i % 25) * 42, 370 + (i // 25) * 42
        box = (x, y, x + 32, y + 32)
        if r["status"] == "unsettled":
            draw.rounded_rectangle(box, 5, outline="#6e7681", width=3)
        else:
            draw.rounded_rectangle(box, 5, fill="#f85149" if r["status"] == "fails" else "#3fb950")
    draw.text((70, 490), "Repair yours:  uvx mcp-server-lint@latest checkup --fix", font=ImageFont.load_default(36), fill="#f0f6fc")
    draw.text((70, 552), f"mcp-doctor · checked {day(data['checked'])}", font=ImageFont.load_default(28), fill="#9198a1")
    image.save(path, optimize=True)


def main() -> None:
    data = json.loads((HERE / "data.json").read_text(encoding="utf-8"))
    index = HERE / "index.html"
    index.write_text(page(index.read_text(encoding="utf-8"), data), encoding="utf-8")
    card(data, HERE / "card.png")


if __name__ == "__main__":
    main()
