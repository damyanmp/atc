from rich.console import Console

from lib import banner


def test_pixels_fit_canvas():
    rows = banner.pixels()
    assert len(rows) == banner.HEIGHT
    assert banner.HEIGHT % 2 == 0  # two pixel rows per terminal row
    assert all(len(r) == banner.WIDTH for r in rows)


def test_only_palette_colours_used():
    used = {c for r in banner.pixels() for c in r} - {"."}
    assert used <= set(banner.PALETTE)


def test_sprites_do_not_spill_off_canvas():
    # The rightmost sprite must end exactly at the canvas edge.
    assert any(r.rstrip(".") and len(r.rstrip(".")) == banner.WIDTH for r in banner.pixels())


def test_render_dimensions():
    console = Console(width=200, color_system="truecolor", force_terminal=True, record=True)
    console.print(banner.render())
    lines = console.export_text().rstrip("\n").split("\n")
    assert len(lines) == banner.HEIGHT // 2
    assert max(len(line) for line in lines) == banner.WIDTH
