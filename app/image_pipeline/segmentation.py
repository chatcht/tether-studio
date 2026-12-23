"""Subject measurement that does not trust the vision model's coordinates."""
from __future__ import annotations

import tempfile
from collections import deque
from pathlib import Path

from .raster import analysis_rgb, magick, run


def measure(path: Path, trim: bool = False) -> dict:
    source_w, source_h, width, height, rgb = analysis_rgb(path)
    scale_x = source_w / width
    scale_y = source_h / height
    background, std, uniform = _border(rgb, width, height)
    mask, flooded, separable = _mask(rgb, width, height, background, std)
    if separable:
        background = _median_color(rgb, flooded)
    min_area = max(16, int(width * height * 0.02))
    components = _components(mask, width, height, min_area)
    multiple = len(components) >= 2 and components[1]["area"] > components[0]["area"] * 0.45
    if not components:
        box = (0, 0, width, height)
        found = False
        core = box
    else:
        found = True
        box = _subject_box(components)
        core = _core(mask, width, height, box, trim) if trim else box
    source_box = _scale_box(box, scale_x, scale_y)
    source_core = _scale_box(core, scale_x, scale_y)
    touch = 2
    clipped = (
        source_box[0] <= touch
        or source_box[1] <= touch
        or source_box[0] + source_box[2] >= source_w - touch
        or source_box[1] + source_box[3] >= source_h - touch
    )
    return {
        "source_width": source_w,
        "source_height": source_h,
        "found": found,
        "multiple_subjects": multiple,
        "uniform_background": uniform and found,
        "background_separable": separable and found,
        "background_color": list(background),
        "background_std": round(std, 2),
        "bbox": _box_dict(source_box),
        "core_bbox": _box_dict(source_core),
        "width_fraction": source_core[2] / source_w,
        "height_fraction": source_core[3] / source_h,
        "top_fraction": source_core[1] / source_h,
        "bottom_fraction": (source_core[1] + source_core[3]) / source_h,
        "center_x_fraction": (source_core[0] + source_core[2] / 2) / source_w,
        "center_y_fraction": (source_core[1] + source_core[3] / 2) / source_h,
        "margins": {
            "left": source_core[0] / source_w,
            "top": source_core[1] / source_h,
            "right": (source_w - source_core[0] - source_core[2]) / source_w,
            "bottom": (source_h - source_core[1] - source_core[3]) / source_h,
        },
        "anchors": _anchors(source_core, source_w, source_h),
        "source_clipped": clipped and found,
    }


def _subject_box(components: list[dict], anchor: tuple[int, int, int, int] | None = None) -> tuple[int, int, int, int]:
    """A matching pair is one subject. A second piece only counts when it is nearly as large."""
    chosen = []
    limit = components[0]["area"] * 0.40
    for item in components:
        if item["area"] < limit:
            break
        if anchor is not None and not _near(item["box"], anchor):
            continue
        chosen.append(item["box"])
    if not chosen:
        chosen = [components[0]["box"]]
    return _union(chosen)


def _near(box: tuple[int, int, int, int], anchor: tuple[int, int, int, int]) -> bool:
    pad = max(anchor[2], anchor[3], box[2], box[3])
    return _overlaps(
        (box[0] - pad, box[1] - pad, box[2] + pad * 2, box[3] + pad * 2),
        anchor,
    )


def _overlaps(box: tuple[int, int, int, int], other: tuple[int, int, int, int]) -> bool:
    return box[0] < other[0] + other[2] and other[0] < box[0] + box[2] and box[1] < other[1] + other[3] and other[1] < box[1] + box[3]


def _union(boxes: list[tuple[int, int, int, int]]) -> tuple[int, int, int, int]:
    x0 = min(box[0] for box in boxes)
    y0 = min(box[1] for box in boxes)
    x1 = max(box[0] + box[2] for box in boxes)
    y1 = max(box[1] + box[3] for box in boxes)
    return x0, y0, x1 - x0, y1 - y0


def _box_dict(box: tuple[int, int, int, int]) -> dict:
    return {"x": int(box[0]), "y": int(box[1]), "w": int(box[2]), "h": int(box[3])}


def _scale_box(box: tuple[int, int, int, int], scale_x: float, scale_y: float) -> tuple[int, int, int, int]:
    x = int(round(box[0] * scale_x))
    y = int(round(box[1] * scale_y))
    w = max(1, int(round(box[2] * scale_x)))
    h = max(1, int(round(box[3] * scale_y)))
    return x, y, w, h


def _anchors(box: tuple[int, int, int, int], width: int, height: int) -> dict:
    x, y, w, h = box
    return {
        "top": y / height,
        "bottom": (y + h) / height,
        "left": x / width,
        "right": (x + w) / width,
        "center_x": (x + w / 2) / width,
        "center_y": (y + h / 2) / height,
        "head_or_waist": y / height,
        "hem_or_foot": (y + h) / height,
    }


def _border(rgb: bytes, width: int, height: int) -> tuple[tuple[int, int, int], float, bool]:
    band = max(2, min(8, min(width, height) // 20))
    reds: list[int] = []
    greens: list[int] = []
    blues: list[int] = []
    lumas: list[int] = []
    for y in range(height):
        edge_row = y < band or y >= height - band
        for x in range(0, width, 2):
            if not edge_row and band <= x < width - band:
                continue
            index = (y * width + x) * 3
            red, green, blue = rgb[index], rgb[index + 1], rgb[index + 2]
            reds.append(red)
            greens.append(green)
            blues.append(blue)
            lumas.append((red + green + blue) / 3)
    if not lumas:
        return (255, 255, 255), 0.0, False
    color = (_median(reds), _median(greens), _median(blues))
    mean = sum(lumas) / len(lumas)
    std = (sum((value - mean) ** 2 for value in lumas) / len(lumas)) ** 0.5
    return color, std, std < 14


def _median(values: list[int]) -> int:
    ordered = sorted(values)
    return int(ordered[len(ordered) // 2])


def _mask(rgb: bytes, width: int, height: int, background: tuple[int, int, int], std: float) -> tuple[bytearray, bytearray, bool]:
    """Return the subject mask, the background flood, and whether that flood is usable."""
    flooded = _flood(rgb, width, height, background, std)
    total = width * height
    covered = sum(flooded)
    separable = total * 0.08 < covered < total * 0.93
    if not separable:
        return _distance_mask(rgb, width, height, background, std), flooded, False
    mask = bytearray(total)
    for index, flag in enumerate(flooded):
        if not flag:
            mask[index] = 1
    return mask, flooded, True


def studio_ground(rgb: bytes, width: int, height: int) -> bytearray | None:
    """Pixels of a cream or grey studio ground that should become white.

    Pale leather is the same color as the ground, so the shoe is kept by its
    outline rather than by color. A near-white ground is left alone.
    """
    background, _std, _uniform = _border(rgb, width, height)
    if _luma(background) >= 240:
        return None
    ground = _outline_ground(rgb, width, height)
    if ground is None:
        return None
    ground = _drop_shadow(rgb, width, height, ground, background)
    covered = sum(ground)
    total = width * height
    if not (total * 0.08 < covered < total * 0.93):
        return None
    return ground


def _luma(color: tuple[int, int, int]) -> float:
    return (color[0] + color[1] + color[2]) / 3


def _drop_shadow(rgb: bytes, width: int, height: int, ground: bytearray, background: tuple[int, int, int]) -> bytearray:
    """On a dark shoe, the grey halo is ground. A cream shoe is left untouched."""
    total = 0
    dark = 0
    for index, flag in enumerate(ground):
        if flag:
            continue
        offset = index * 3
        if (rgb[offset] + rgb[offset + 1] + rgb[offset + 2]) / 3 < 90:
            dark += 1
        total += 1
    if total == 0 or dark / total < 0.5:
        return ground
    cap = 260
    out = bytearray(ground)
    queue: deque[int] = deque(index for index, flag in enumerate(out) if flag)
    while queue:
        index = queue.popleft()
        x = index % width
        y = index // width
        for neighbor, ok in (
            (index - 1, x > 0),
            (index + 1, x + 1 < width),
            (index - width, y > 0),
            (index + width, y + 1 < height),
        ):
            if not ok or out[neighbor]:
                continue
            if _distance(rgb, neighbor * 3, background) > cap:
                continue
            out[neighbor] = 1
            queue.append(neighbor)
    return out


def _outline_ground(rgb: bytes, width: int, height: int) -> bytearray | None:
    """Ground outside the shoe outline. The outline keeps pale leather that matches the ground."""
    luma = [(rgb[i] + rgb[i + 1] + rgb[i + 2]) / 3 for i in range(0, width * height * 3, 3)]
    magnitude = [0] * (width * height)
    for y in range(1, height - 1):
        row = y * width
        for x in range(1, width - 1):
            index = row + x
            magnitude[index] = abs(luma[index + 1] - luma[index - 1]) + abs(luma[index + width] - luma[index - width])
    barrier = bytearray(1 if magnitude[index] >= 2 else 0 for index in range(width * height))
    for _ in range(2):
        widened = bytearray(barrier)
        for index, flag in enumerate(barrier):
            if not flag:
                continue
            x = index % width
            y = index // width
            if x > 0:
                widened[index - 1] = 1
            if x + 1 < width:
                widened[index + 1] = 1
            if y > 0:
                widened[index - width] = 1
            if y + 1 < height:
                widened[index + width] = 1
        barrier = widened
    ground = bytearray(width * height)
    queue: deque[int] = deque()

    def seed(x: int, y: int) -> None:
        index = y * width + x
        if ground[index] or barrier[index]:
            return
        ground[index] = 1
        queue.append(index)

    for x in range(width):
        seed(x, 0)
        seed(x, height - 1)
    for y in range(height):
        seed(0, y)
        seed(width - 1, y)
    while queue:
        index = queue.popleft()
        x = index % width
        y = index // width
        if x > 0 and not ground[index - 1] and not barrier[index - 1]:
            ground[index - 1] = 1
            queue.append(index - 1)
        if x + 1 < width and not ground[index + 1] and not barrier[index + 1]:
            ground[index + 1] = 1
            queue.append(index + 1)
        if y > 0 and not ground[index - width] and not barrier[index - width]:
            ground[index - width] = 1
            queue.append(index - width)
        if y + 1 < height and not ground[index + width] and not barrier[index + width]:
            ground[index + width] = 1
            queue.append(index + width)
    return _open_subject(ground, width, height)


def _open_subject(ground: bytearray, width: int, height: int) -> bytearray | None:
    """Drop the speckled halo around the outline. The shoe body is wide enough to stay."""
    radius = max(4, round(min(width, height) * 8 / 900))
    mask = bytes(0 if flag else 255 for flag in ground)
    handle = tempfile.NamedTemporaryFile(suffix=".gray", delete=False)
    raw = Path(handle.name)
    handle.write(mask)
    handle.close()
    try:
        result = run(
            [
                magick(),
                "-size",
                f"{width}x{height}",
                "-depth",
                "8",
                f"gray:{raw}",
                "-morphology",
                "Open",
                f"Disk:{radius}",
                "-depth",
                "8",
                "gray:-",
            ],
            timeout=40,
        )
    finally:
        raw.unlink(missing_ok=True)
    opened = result.stdout
    if len(opened) < width * height:
        return None
    cleaned = bytearray(width * height)
    for index, value in enumerate(opened[: width * height]):
        if value < 128:
            cleaned[index] = 1
    return cleaned


def _flood(
    rgb: bytes,
    width: int,
    height: int,
    background: tuple[int, int, int],
    std: float,
    step: int = 8,
    cap: int | None = None,
) -> bytearray:
    """Walk out from the border through a smooth ground. A product edge stops the walk."""
    seed_limit = cap if cap is not None else max(48, step * 2)
    seen = bytearray(width * height)
    queue: deque[int] = deque()

    def seed(x: int, y: int) -> None:
        index = y * width + x
        if seen[index]:
            return
        offset = index * 3
        if _distance(rgb, offset, background) > seed_limit:
            return
        seen[index] = 1
        queue.append(index)

    for x in range(width):
        seed(x, 0)
        seed(x, height - 1)
    for y in range(height):
        seed(0, y)
        seed(width - 1, y)
    while queue:
        index = queue.popleft()
        x = index % width
        y = index // width
        offset = index * 3
        if x > 0:
            _spread(rgb, seen, queue, index - 1, offset, step, cap, background)
        if x + 1 < width:
            _spread(rgb, seen, queue, index + 1, offset, step, cap, background)
        if y > 0:
            _spread(rgb, seen, queue, index - width, offset, step, cap, background)
        if y + 1 < height:
            _spread(rgb, seen, queue, index + width, offset, step, cap, background)
    return seen


def _spread(
    rgb: bytes,
    seen: bytearray,
    queue: deque[int],
    index: int,
    origin: int,
    step: int,
    cap: int | None = None,
    background: tuple[int, int, int] | None = None,
) -> None:
    if seen[index]:
        return
    offset = index * 3
    if _distance(rgb, offset, (rgb[origin], rgb[origin + 1], rgb[origin + 2])) > step:
        return
    if cap is not None and background is not None and _distance(rgb, offset, background) > cap:
        return
    seen[index] = 1
    queue.append(index)


def _drop_specks(ground: bytearray, width: int, height: int) -> bytearray:
    """A disconnected stitch fragment is ground. A second shoe is not."""
    subject = bytearray(0 if flag else 1 for flag in ground)
    seen = bytearray(width * height)
    groups: list[list[int]] = []
    for start, value in enumerate(subject):
        if not value or seen[start]:
            continue
        stack = [start]
        seen[start] = 1
        pixels = []
        while stack:
            pixel = stack.pop()
            pixels.append(pixel)
            x = pixel % width
            y = pixel // width
            if x > 0:
                _push(subject, seen, stack, pixel - 1)
            if x + 1 < width:
                _push(subject, seen, stack, pixel + 1)
            if y > 0:
                _push(subject, seen, stack, pixel - width)
            if y + 1 < height:
                _push(subject, seen, stack, pixel + width)
        groups.append(pixels)
    if not groups:
        return ground
    groups.sort(key=len, reverse=True)
    limit = max(64, int(len(groups[0]) * 0.015))
    out = bytearray(ground)
    for pixels in groups:
        if len(pixels) >= limit:
            continue
        for pixel in pixels:
            out[pixel] = 1
    return out


def _distance(rgb: bytes, offset: int, color: tuple[int, int, int]) -> int:
    return abs(rgb[offset] - color[0]) + abs(rgb[offset + 1] - color[1]) + abs(rgb[offset + 2] - color[2])


def _median_color(rgb: bytes, flooded: bytearray) -> tuple[int, int, int]:
    reds: list[int] = []
    greens: list[int] = []
    blues: list[int] = []
    for index, flag in enumerate(flooded):
        if not flag or index % 4:
            continue
        offset = index * 3
        reds.append(rgb[offset])
        greens.append(rgb[offset + 1])
        blues.append(rgb[offset + 2])
    if not reds:
        return (244, 244, 242)
    return (_median(reds), _median(greens), _median(blues))


def _distance_mask(rgb: bytes, width: int, height: int, background: tuple[int, int, int], std: float) -> bytearray:
    threshold = max(36, int(std * 2.8))
    mask = bytearray(width * height)
    for y in range(height):
        row = y * width
        for x in range(width):
            index = (row + x) * 3
            if _distance(rgb, index, background) > threshold:
                mask[row + x] = 1
    return mask


def _components(mask: bytearray, width: int, height: int, min_area: int) -> list[dict]:
    seen = bytearray(width * height)
    found = []
    for start, value in enumerate(mask):
        if not value or seen[start]:
            continue
        stack = [start]
        seen[start] = 1
        area = 0
        min_x = max_x = start % width
        min_y = max_y = start // width
        while stack:
            pixel = stack.pop()
            area += 1
            x = pixel % width
            y = pixel // width
            if x < min_x:
                min_x = x
            elif x > max_x:
                max_x = x
            if y < min_y:
                min_y = y
            elif y > max_y:
                max_y = y
            if x > 0:
                _push(mask, seen, stack, pixel - 1)
            if x + 1 < width:
                _push(mask, seen, stack, pixel + 1)
            if y > 0:
                _push(mask, seen, stack, pixel - width)
            if y + 1 < height:
                _push(mask, seen, stack, pixel + width)
        if area >= min_area:
            found.append(
                {
                    "area": area,
                    "box": (min_x, min_y, max_x - min_x + 1, max_y - min_y + 1),
                }
            )
    found.sort(key=lambda item: item["area"], reverse=True)
    return found


def _push(mask: bytearray, seen: bytearray, stack: list[int], index: int) -> None:
    if mask[index] and not seen[index]:
        seen[index] = 1
        stack.append(index)


def _core(mask: bytearray, width: int, height: int, box: tuple[int, int, int, int], trim: bool) -> tuple[int, int, int, int]:
    if not trim:
        return box
    radius = max(3, min(width, height) // 80)
    eroded = _erode(mask, width, height, radius)
    components = _components(eroded, width, height, max(8, int(box[2] * box[3] * 0.05)))
    if not components:
        return box
    core = _subject_box(components, box)
    if core[2] * core[3] < box[2] * box[3] * 0.35:
        return box
    x0 = max(box[0], core[0] - radius)
    y0 = max(box[1], core[1] - radius)
    x1 = min(box[0] + box[2], core[0] + core[2] + radius)
    y1 = min(box[1] + box[3], core[1] + core[3] + radius)
    if x1 <= x0 or y1 <= y0:
        return box
    return x0, y0, x1 - x0, y1 - y0


def _erode(mask: bytearray, width: int, height: int, radius: int) -> bytearray:
    span = radius * 2 + 1
    horizontal = bytearray(width * height)
    for y in range(height):
        row = y * width
        count = 0
        for x in range(width + radius):
            if x < width:
                count += mask[row + x]
            left = x - span
            if left >= 0:
                count -= mask[row + left]
            dest = x - radius
            if 0 <= dest < width and x >= span - 1 and count == span:
                horizontal[row + dest] = 1
    vertical = bytearray(width * height)
    for x in range(width):
        count = 0
        for y in range(height + radius):
            if y < height:
                count += horizontal[y * width + x]
            left = y - span
            if left >= 0:
                count -= horizontal[left * width + x]
            dest = y - radius
            if 0 <= dest < height and y >= span - 1 and count == span:
                vertical[dest * width + x] = 1
    return vertical
