"""Programmatic brand icon generation (PNG, multi-size ICO, and system tray icons)."""

from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw


def _lerp_color(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t_clamped = max(0.0, min(1.0, float(t)))
    return (
        int(round(c1[0] + (c2[0] - c1[0]) * t_clamped)),
        int(round(c1[1] + (c2[1] - c1[1]) * t_clamped)),
        int(round(c1[2] + (c2[2] - c1[2]) * t_clamped)),
    )


def _draw_arc_band(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    radius: float,
    thickness: float,
    start_deg: float,
    end_deg: float,
    color_start: tuple[int, int, int],
    color_end: tuple[int, int, int],
    steps: int = 96,
) -> None:
    """Draw a smooth gradient circular arc with rounded endcaps."""
    half = thickness / 2.0
    for i in range(steps + 1):
        t = i / max(1, steps)
        angle_rad = math.radians(start_deg + (end_deg - start_deg) * t)
        x = cx + radius * math.cos(angle_rad)
        y = cy + radius * math.sin(angle_rad)
        r, g, b = _lerp_color(color_start, color_end, t)
        draw.ellipse((x - half, y - half, x + half, y + half), fill=(r, g, b, 255))


def _draw_arrowhead(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    radius: float,
    tip_deg: float,
    size: float,
    color: tuple[int, int, int],
    clockwise: bool = True,
) -> None:
    """Draw a crisp triangular arrowhead tangent to the ring at `tip_deg`."""
    rad = math.radians(tip_deg)
    # Unit tangent in screen coordinates (y grows downward)
    direction = 1.0 if clockwise else -1.0
    tx = -math.sin(rad) * direction
    ty = math.cos(rad) * direction
    nx = math.cos(rad)
    ny = math.sin(rad)

    tip_x = cx + radius * math.cos(rad) + tx * (size * 0.42)
    tip_y = cy + radius * math.sin(rad) + ty * (size * 0.42)
    base_x = tip_x - tx * size
    base_y = tip_y - ty * size
    wing = size * 0.56

    p1 = (tip_x, tip_y)
    p2 = (base_x + nx * wing, base_y + ny * wing)
    p3 = (base_x - nx * wing, base_y - ny * wing)
    draw.polygon([p1, p2, p3], fill=(color[0], color[1], color[2], 255))


def render_brand_icon(size: int = 256) -> Image.Image:
    """Render the Codex AutoSwitch brand icon at `size`x`size` RGBA with 4x supersampling."""
    ss = 4
    canvas_size = max(64, int(size)) * ss
    img = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))

    # 1. Rounded squircle mask + subtle vertical slate gradient background
    margin = int(canvas_size * 0.055)
    box = (margin, margin, canvas_size - margin, canvas_size - margin)
    corner_r = int(canvas_size * 0.225)

    mask = Image.new("L", (canvas_size, canvas_size), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.rounded_rectangle(box, radius=corner_r, fill=255)

    bg = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    bg_draw = ImageDraw.Draw(bg)
    top_col = (22, 33, 52)     # #162134
    bot_col = (10, 15, 24)     # #0A0F18
    height = max(1, box[3] - box[1])
    for y in range(box[1], box[3] + 1):
        t = (y - box[1]) / height
        col = _lerp_color(top_col, bot_col, t)
        bg_draw.line([(box[0], y), (box[2], y)], fill=(col[0], col[1], col[2], 255))

    # Soft cyan-emerald inner top glow
    glow = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow)
    cx = canvas_size / 2.0
    cy = canvas_size / 2.0
    for step in range(28, 0, -1):
        frac = step / 28.0
        rad = canvas_size * 0.40 * frac
        alpha = int(round(16 * (1.0 - frac)))
        glow_draw.ellipse(
            (cx - rad, cy - canvas_size * 0.06 - rad, cx + rad, cy - canvas_size * 0.06 + rad),
            fill=(56, 189, 248, alpha),
        )
    bg = Image.alpha_composite(bg, glow)
    img.paste(bg, (0, 0), mask)

    draw = ImageDraw.Draw(img)

    # Crisp subtle border around squircle
    border_width = max(2, int(canvas_size * 0.014))
    draw.rounded_rectangle(
        box,
        radius=corner_r,
        outline=(56, 189, 248, 72),
        width=border_width,
    )

    # 2. Dual relay ring arcs (sky/cyan top-right arc + emerald bottom-left arc)
    ring_r = canvas_size * 0.275
    stroke = canvas_size * 0.072

    # Subtle track circle behind arcs
    track_half = stroke * 0.52
    draw.ellipse(
        (cx - ring_r - track_half, cy - ring_r - track_half, cx + ring_r + track_half, cy + ring_r + track_half),
        outline=(148, 163, 184, 34),
        width=int(stroke * 0.72),
    )

    # Top-right cyan arc (clockwise from -145 deg to +15 deg)
    _draw_arc_band(
        draw,
        cx,
        cy,
        ring_r,
        stroke,
        start_deg=-148.0,
        end_deg=8.0,
        color_start=(14, 165, 233),   # #0EA5E9
        color_end=(56, 189, 248),     # #38BDF8
        steps=110,
    )
    _draw_arrowhead(
        draw,
        cx,
        cy,
        ring_r,
        tip_deg=14.0,
        size=stroke * 1.95,
        color=(56, 189, 248),
        clockwise=True,
    )

    # Bottom-left emerald arc (clockwise from +32 deg to +188 deg)
    _draw_arc_band(
        draw,
        cx,
        cy,
        ring_r,
        stroke,
        start_deg=32.0,
        end_deg=188.0,
        color_start=(16, 185, 129),   # #10B981
        color_end=(52, 211, 153),     # #34D399
        steps=110,
    )
    _draw_arrowhead(
        draw,
        cx,
        cy,
        ring_r,
        tip_deg=194.0,
        size=stroke * 1.95,
        color=(52, 211, 153),
        clockwise=True,
    )

    # 3. Central stylized relay diamond/spark emblem
    core_outer = canvas_size * 0.11
    core_inner = canvas_size * 0.056
    diamond_outer = [
        (cx, cy - core_outer),
        (cx + core_outer, cy),
        (cx, cy + core_outer),
        (cx - core_outer, cy),
    ]
    draw.polygon(diamond_outer, fill=(241, 245, 249, 245))
    diamond_inner = [
        (cx, cy - core_inner),
        (cx + core_inner, cy),
        (cx, cy + core_inner),
        (cx - core_inner, cy),
    ]
    draw.polygon(diamond_inner, fill=(14, 165, 233, 255))

    return img.resize((size, size), Image.Resampling.LANCZOS)


def create_tray_icon(
    *,
    watcher_running: bool = False,
    dry_run: bool = False,
    size: int = 64,
) -> Image.Image:
    """Create a system tray icon with an optional live status badge dot."""
    base = render_brand_icon(size=size)
    if not watcher_running:
        return base

    draw = ImageDraw.Draw(base)
    dot_r = max(5, int(round(size * 0.17)))
    cx = size - dot_r - 2
    cy = size - dot_r - 2
    # Dark outer ring for contrast
    ring = max(2, int(round(size * 0.045)))
    draw.ellipse(
        (cx - dot_r - ring, cy - dot_r - ring, cx + dot_r + ring, cy + dot_r + ring),
        fill=(11, 15, 23, 255),
    )
    dot_color = (245, 158, 11, 255) if dry_run else (16, 185, 129, 255)
    draw.ellipse((cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r), fill=dot_color)
    return base


def default_assets_dir() -> Path:
    """Return bundled PyInstaller `_MEIPASS/assets` when frozen, else `<repo_root>/assets`."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "assets"
        if bundled.exists():
            return bundled
    return Path(__file__).resolve().parent.parent.parent / "assets"


def ensure_icon_assets(assets_dir: Optional[Path] = None) -> tuple[Path, Path]:
    """Generate `assets/app_icon.png` (256x256) and multi-size `assets/app_icon.ico` if missing or requested."""
    target_dir = Path(assets_dir) if assets_dir is not None else default_assets_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    png_path = target_dir / "app_icon.png"
    ico_path = target_dir / "app_icon.ico"

    icon_256 = render_brand_icon(size=256)
    icon_256.save(png_path, format="PNG")
    icon_256.save(
        ico_path,
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    return png_path, ico_path


if __name__ == "__main__":
    png, ico = ensure_icon_assets()
    print(f"Generated {png} and {ico}")
