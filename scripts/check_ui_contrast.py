#!/usr/bin/env python3
"""Contrast ratios for the dashboard color tokens in ui/mira/src/index.css.

Body text must reach 4.5:1 and input borders 3:1 on every surface in both
themes. Amber text (4.5:1) and amber lines (3:1) are held to the surfaces they
are drawn on: paper, cards, and the washes behind them. Run it after changing a
token; it exits 1 when a pair falls short.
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
    # A token may name another one: `--tone-agent: var(--attention-text)`.
    for tok in out.values():
        for key, value in tok.items():
            chain = [key]
            while m := re.fullmatch(r"var\(--([\w-]+)\)", value.strip()):
                if m.group(1) in chain:
                    raise ValueError("token cycle: " + " -> ".join([*chain, m.group(1)]))
                chain.append(m.group(1))
                value = tok[m.group(1)]
            tok[key] = value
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


def main() -> int:
    themes = _blocks(CSS.read_text())
    # The sage chrome carries a faint green glow at the top left; measure it too.
    extra = {"light": {"chrome-glow": "#cfe1d6"}, "dark": {}}
    surfaces = {
        "light": ["background", "card", "popover", "sidebar", "muted"],
        "dark": ["background", "card", "popover", "sidebar", "muted"],
    }
    failed = False
    for theme, tok in themes.items():
        print(f"== {theme}")
        surf = {n: _rgba(tok[n])[:3] for n in surfaces[theme]}
        surf.update({k: _rgba(v)[:3] for k, v in extra[theme].items()})
        for sname, sc in surf.items():
            rows = []
            for label, key, floor in (
                ("text", "foreground", 4.5),
                ("secondary text", "muted-foreground", 4.5),
                ("link/action", "primary", 4.5),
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
        card = surf["card"]
        for label, key, back, floor in (
            *(("amber text", "attention-text", n, 4.5) for n in ("background", "card", "muted")),
            *(("amber line", "attention-line", n, 3.0) for n in ("background", "card", "muted")),
            ("agent pill", "tone-agent", "tone-agent-fill", 4.5),
            ("warning edge", "warn-edge", "warn-fill", 3.0),
            ("ink on amber", "attention-ink", "attention", 4.5),
        ):
            under = _over(_rgba(tok[back]), card)
            r = ratio(_over(_rgba(tok[key]), under), under)
            failed |= r < floor
            print(f"  {label} on {back}: {r:.1f}{'' if r >= floor else ' FAIL'}")
        b, f = _rgba(tok["button-fill"])[:3], _rgba(tok["button-fill-foreground"])[:3]
        r = ratio(f, b)
        failed |= r < 4.5
        print(f"  filled button ink on fill: {r:.1f}{'' if r >= 4.5 else ' FAIL'}")
        for sname, sc in surf.items():
            print(f"  button fill vs {sname}: {ratio(b, sc):.1f}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
