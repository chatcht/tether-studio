"""Synthetic studio frames used to check scale before any live catalog run."""
from __future__ import annotations

from pathlib import Path

from .raster import draw_scene

# Each scene is one composition the pipeline has to tell apart.
SCENES = (
    {
        "name": "full-body-tight",
        "composition": "full_body_model",
        "size": (900, 1400),
        "background": "#d5d5d5",
        "rectangles": [(210, 60, 480, 1260, "#242424")],
    },
    {
        "name": "full-body-loose",
        "composition": "full_body_model",
        "size": (900, 1400),
        "background": "#d5d5d5",
        "rectangles": [(270, 280, 360, 820, "#242424")],
    },
    {
        "name": "full-body-white",
        "composition": "full_body_model",
        "size": (900, 1400),
        "background": "#f7f7f7",
        "rectangles": [(210, 60, 480, 1260, "#242424")],
    },
    {
        "name": "waist-down",
        "composition": "waist_down_model",
        "size": (900, 1300),
        "background": "#cfcfcf",
        "rectangles": [(250, 40, 400, 1100, "#1e1e1e")],
    },
    {
        "name": "neck-down-top",
        "composition": "neck_down_tops",
        "size": (1000, 1400),
        "background": "#d8d8d8",
        "rectangles": [(150, 80, 700, 900, "#2a2a2a")],
    },
    {
        "name": "flat-garment",
        "composition": "flat_garment",
        "size": (1000, 1400),
        "background": "#e4e4e4",
        "rectangles": [(150, 200, 700, 900, "#333333")],
    },
    {
        "name": "bag-with-strap",
        "composition": "bag",
        "size": (1200, 1200),
        "background": "#e6e6e6",
        "rectangles": [(40, 480, 230, 14, "#111111"), (250, 280, 500, 620, "#202020")],
    },
    {
        "name": "footwear",
        "composition": "footwear",
        "size": (1400, 1000),
        "background": "#dedede",
        "rectangles": [(300, 320, 800, 360, "#222222")],
    },
    {
        "name": "ring",
        "composition": "ring_small_jewelry",
        "size": (1400, 1400),
        "background": "#f2f2f2",
        "rectangles": [(350, 350, 700, 700, "#111111")],
    },
    {
        "name": "necklace",
        "composition": "necklace_long_jewelry",
        "size": (800, 1400),
        "background": "#ececec",
        "rectangles": [(300, 150, 200, 1100, "#1a1a1a")],
    },
    {
        "name": "detail-buckle",
        "composition": "detail_macro",
        "size": (1000, 1000),
        "background": "#d0d0d0",
        "rectangles": [(420, 420, 160, 160, "#111111")],
    },
    {
        "name": "editorial-left",
        "composition": "editorial_lifestyle",
        "size": (1200, 1600),
        "background": "#9a9a9a",
        "rectangles": [(40, 400, 280, 500, "#202020")],
    },
)


def write_benchmark(directory: Path) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    for scene in SCENES:
        path = directory / f"{scene['name']}.png"
        width, height = scene["size"]
        draw_scene(path, width, height, scene["background"], scene["rectangles"])
        paths.append(path)
    return paths
