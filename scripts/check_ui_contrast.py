#!/usr/bin/env python3
"""Contrast ratios for the dashboard color tokens in ui/mira/src/index.css.

Body text must reach 4.5:1 and input borders 3:1 on every surface in both
themes. Run it after changing a token; it exits 1 when a pair falls short.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

CSS = Path(__file__).resolve().parents[1] / "ui/mira/src/index.css"


def _blocks(css: str) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for name, selector in (("light", ":root {"), ("dark", ".dark {")):
        start = css.index(selector) + len(selector)
        body = css[start : css.index("\n}", start)]
        out[name] = dict(re.findall(r"--([\w-]+):\s*([^;]+);", body))
    return out


def _rgba(value: str) -> tuple[float, float, float, float]:
    value = value.strip()
    if value.startswith("#"):
        h = value[1:]
        return (*(int(h[i : i + 2], 16) for i in (0, 2, 4)), 1.0)  # type: ignore[return-value]
    m = re.match(r"rgba?\(([^)]+)\)", value)
    if not m:
        raise ValueError(value)
    p = [float(x) for x in m.group(1).split(",")]
    return (p[0], p[1], p[2], p[3] if len(p) > 3 else 1.0)


def _over(fg: tuple[float, float, float, float], bg: tuple[float, ...]) -> tuple[float, ...]:
    a = fg[3]
    return tuple(fg[i] * a + bg[i] * (1 - a) for i in range(3))


def _lum(c: tuple[float, ...]) -> float:
    def f(v: float) -> float:
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2])


def ratio(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    la, lb = sorted((_lum(a), _lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


_GLOW = re.compile(
    r"radial-gradient\(\s*([\d.]+)% ([\d.]+)% at (-?[\d.]+)% (-?[\d.]+)%,\s*"
    r"rgb\(([\d.]+) ([\d.]+) ([\d.]+) / ([\d.]+)\),\s*transparent ([\d.]+)%\s*\)"
)


_GLOW_LIST = re.compile(rf"\s*{_GLOW.pattern}(?:\s*,\s*{_GLOW.pattern})*\s*")


def glow_sample(tok: dict[str, str], theme: str) -> tuple[float, ...]:
    """The hardest point of the ground for text: the darkest in light, the
    lightest in dark, over a 1% grid of the page."""
    # Every layer must be readable: one that is skipped could paint over the rest.
    if not _GLOW_LIST.fullmatch(tok["ground-image"]):
        raise ValueError(f"unreadable --ground-image in the {theme} theme")
    layers = [[float(v) for v in m] for m in _GLOW.findall(tok["ground-image"])]
    ground = _rgba(tok["ground"])[:3]

    def at(x: int, y: int) -> tuple[float, ...]:
        colour: tuple[float, ...] = ground
        # The first gradient listed paints on top.
        for rx, ry, cx, cy, r, g, b, alpha, stop in reversed(layers):
            distance = (((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2) ** 0.5
            faded = alpha * max(0.0, 1 - distance / (stop / 100))
            colour = _over((r, g, b, faded), colour)
        return colour

    points = (at(x, y) for x in range(101) for y in range(101))
    return (min if theme == "light" else max)(points, key=_lum)


def main() -> int:
    themes = _blocks(CSS.read_text())
    surfaces = {
        "light": ["background", "card", "popover", "sidebar", "muted"],
        "dark": ["background", "card", "popover", "sidebar", "muted"],
    }
    failed = False
    for theme, tok in themes.items():
        print(f"== {theme}")
        surf = {n: _rgba(tok[n])[:3] for n in surfaces[theme]}
        surf["ground-glow"] = glow_sample(tok, theme)
        for sname, sc in surf.items():
            rows = []
            for label, key, floor in (
                ("text", "foreground", 4.5),
                ("secondary text", "muted-foreground", 4.5),
                ("link/action", "primary", 4.5),
                ("attention", "attention", 4.5),
                ("input border", "input", 3.0),
            ):
                fg = _rgba(tok[key])
                r = ratio(_over(fg, sc), sc)
                ok = r >= floor
                failed |= not ok
                rows.append(f"{label} {r:.1f}{'' if ok else ' FAIL'}")
            print(f"  on {sname:11s}: " + ", ".join(rows))
            hair = ratio(_over(_rgba(tok["border"]), sc), sc)
            print(f"  {'':14s}(hairline border {hair:.1f}, decorative)")
        b, f = _rgba(tok["button-fill"])[:3], _rgba(tok["button-fill-foreground"])[:3]
        r = ratio(f, b)
        failed |= r < 4.5
        print(f"  filled button ink on fill: {r:.1f}{'' if r >= 4.5 else ' FAIL'}")
        for sname, sc in surf.items():
            print(f"  button fill vs {sname}: {ratio(b, sc):.1f}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
