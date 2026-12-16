"""8-bit pixel-art banner for `atc init`: a control tower
built on a server rack, ATC, and a terminal prompt.

Sprites are small grids of palette characters composed onto one canvas,
then rendered two pixel rows per terminal row with the upper-half block
(fg = top pixel, bg = bottom pixel) so pixels come out roughly square.
"""

from __future__ import annotations

from rich.style import Style
from rich.text import Text

# NES-ish palette. "." is transparent.
PALETTE: dict[str, str] = {
    "K": "#3c3c3c",  # ground / antenna
    "D": "#7c7c7c",  # tower shadow
    "G": "#bcbcbc",  # tower
    "W": "#fcfcfc",  # white
    "C": "#3cbcfc",  # glass
    "B": "#0058f8",  # glass, dark
    "R": "#f83800",  # beacon
    "Y": "#f8b800",  # lettering
    "O": "#ac7c00",  # lettering shadow
}

# Control-tower cab sitting on a server rack: atc runs the homelab.
TOWER = [
    "......R......",
    "......K......",
    "....DGGGG....",
    "...BCCCCCC...",
    "...BWCWCWC...",
    "...BCCCCCC...",
    "....DGGGG....",
    "...DDDDDDD...",
    "...DGGGGCD...",
    "...DDDDDDD...",
    "...DGGGGCD...",
    "...DDDDDDD...",
    "...DGGGGYD...",
    "...DDDDDDD...",
    "...DGGGGCD...",
    "KKKKKKKKKKKKK",
]

# Terminal window with a ">_" prompt: it's a command-line tool.
TERMINAL = [
    "GGGGGGGGGGGG",
    "GRGYGCGGGGGG",
    "KKKKKKKKKKKK",
    "KCKKKKKKKKKK",
    "KKCKKKKKKKKK",
    "KCKKYYYKKKKK",
    "KKKKKKKKKKKK",
]

# 5x7 pixel font, drawn at 2x.
FONT: dict[str, list[str]] = {
    "A": [".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"],
    "T": ["#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."],
    "C": [".####", "#....", "#....", "#....", "#....", "#....", ".####"],
}

WIDTH = 71
HEIGHT = 16


def _scale(glyph: list[str], k: int, ch: str) -> list[str]:
    out = []
    for row in glyph:
        line = "".join((ch if c == "#" else ".") * k for c in row)
        out.extend([line] * k)
    return out


def _stamp(canvas: list[list[str]], sprite: list[str], x: int, y: int) -> None:
    for dy, row in enumerate(sprite):
        for dx, c in enumerate(row):
            if c != "." and 0 <= y + dy < len(canvas) and 0 <= x + dx < len(canvas[0]):
                canvas[y + dy][x + dx] = c


def pixels() -> list[str]:
    """The composed banner as rows of palette characters."""
    canvas = [["."] * WIDTH for _ in range(HEIGHT)]
    _stamp(canvas, TOWER, 0, 0)
    x = 17
    for letter in "ATC":
        _stamp(canvas, _scale(FONT[letter], 2, "O"), x + 1, 2)  # drop shadow
        _stamp(canvas, _scale(FONT[letter], 2, "Y"), x, 1)
        x += 13
    _stamp(canvas, TERMINAL, 59, 5)
    return ["".join(r) for r in canvas]


def render() -> Text:
    """Rich Text of the banner, HEIGHT/2 terminal rows tall, WIDTH cols wide."""
    rows = pixels()
    text = Text()
    for top, bottom in zip(rows[0::2], rows[1::2], strict=True):
        for t, b in zip(top, bottom, strict=True):
            fg, bg = PALETTE.get(t), PALETTE.get(b)
            if fg is None and bg is None:
                text.append(" ")
            elif fg is None:
                text.append("▄", Style(color=bg))
            else:
                text.append("▀", Style(color=fg, bgcolor=bg))
        text.append("\n")
    text.rstrip()
    return text
