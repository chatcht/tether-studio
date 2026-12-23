"""ImageMagick reads and writes. The web process does not depend on Pillow."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from .errors import PipelineError


# Transparent pixels have no color. Empty product cutouts are stored as black, so they are laid on the studio ground before anything reads them.
MATTE = "#f4f4f2"


def magick() -> str:
    path = shutil.which("magick") or shutil.which("convert")
    if not path:
        raise PipelineError("processor", "ImageMagick is not installed.")
    return path


def run(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(args, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as err:
        raise PipelineError("timeout", "Image processing timed out.") from err
    if result.returncode != 0:
        detail = (result.stderr or b"").decode(errors="replace").strip()[:300]
        raise PipelineError("processor", detail or "ImageMagick failed.")
    return result


def sniff_ext(blob: bytes) -> str:
    if blob[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if len(blob) > 12 and blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return ".webp"
    if blob[:6] in {b"GIF87a", b"GIF89a"}:
        return ".gif"
    if len(blob) > 12 and blob[4:8] == b"ftyp":
        return ".heic"
    return ""


def identify(path: Path) -> tuple[int, int]:
    result = run([magick(), str(path), "-auto-orient", "-format", "%w %h", "info:"], timeout=40)
    try:
        width, height = (int(part) for part in result.stdout.split())
    except ValueError as err:
        raise PipelineError("unsupported_format", "Could not read that photo.") from err
    if width < 2 or height < 2:
        raise PipelineError("unsupported_format", "Could not read that photo.")
    return width, height


def draw_scene(path: Path, width: int, height: int, background: str, rectangles: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    command = [magick(), "-size", f"{width}x{height}", f"xc:{background}"]
    for rect in rectangles:
        x, y, rect_w, rect_h, color = rect
        x1 = x + rect_w - 1
        y1 = y + rect_h - 1
        command.extend(["-fill", color, "-draw", f"rectangle {x},{y} {x1},{y1}"])
    command.append(str(path))
    run(command, timeout=40)


def pixel(path: Path, x: int, y: int) -> tuple[int, int, int]:
    fmt = " ".join(
        f"%[fx:int(255*p{{{x},{y}}}.{channel})]"
        for channel in ("r", "g", "b")
    )
    result = run([magick(), str(path), "-format", fmt, "info:"], timeout=20)
    try:
        red, green, blue = (int(part) for part in result.stdout.split())
    except ValueError as err:
        raise PipelineError("processor", "Could not read a pixel.") from err
    return red, green, blue


def analysis_rgb(path: Path, max_edge: int = 640) -> tuple[int, int, int, int, bytes]:
    source_w, source_h = identify(path)
    with tempfile.TemporaryDirectory() as folder:
        resized = Path(folder) / "analysis.png"
        run(
            [
                magick(),
                str(path),
                "-auto-orient",
                *_over_matte(MATTE),
                "-resize",
                f"{max_edge}x{max_edge}>",
                "-colorspace",
                "sRGB",
                str(resized),
            ],
            timeout=40,
        )
        width, height = identify(resized)
        raw = run([magick(), str(resized), "-depth", "8", "rgb:-"], timeout=40).stdout
    expected = width * height * 3
    if len(raw) < expected:
        raise PipelineError("processor", "Could not read the photo for measurement.")
    return source_w, source_h, width, height, raw[:expected]


def paint_white_ground(source: Path) -> Path | None:
    """Return a copy with the studio ground painted white, or None when it should stay."""
    from .segmentation import studio_ground

    _source_w, _source_h, width, height, rgb = analysis_rgb(source, max_edge=1600)
    _mw, _mh, mask_w, mask_h, small = analysis_rgb(source, max_edge=900)
    ground = studio_ground(small, mask_w, mask_h)
    if ground is None:
        return None
    mask = _scaled_ground(ground, mask_w, mask_h, width, height)
    if mask is None:
        return None
    painted = bytearray(rgb)
    for index, amount in enumerate(mask):
        if amount < 8:
            continue
        offset = index * 3
        keep = 255 - amount
        painted[offset] = (rgb[offset] * keep + 255 * amount) // 255
        painted[offset + 1] = (rgb[offset + 1] * keep + 255 * amount) // 255
        painted[offset + 2] = (rgb[offset + 2] * keep + 255 * amount) // 255
    handle = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    dest = Path(handle.name)
    handle.close()
    raw = dest.with_suffix(".rgb")
    raw.write_bytes(painted)
    try:
        run(
            [magick(), "-size", f"{width}x{height}", "-depth", "8", f"rgb:{raw}", str(dest)],
            timeout=60,
        )
    finally:
        raw.unlink(missing_ok=True)
    return dest


def _scaled_ground(ground: bytearray, mask_w: int, mask_h: int, width: int, height: int) -> bytes | None:
    """Scale the ground mask up. A short blur keeps the shoe edge from looking cut out."""
    raw = tempfile.NamedTemporaryFile(suffix=".gray", delete=False)
    path = Path(raw.name)
    raw.write(bytes(255 if flag else 0 for flag in ground))
    raw.close()
    try:
        result = run(
            [
                magick(),
                "-size",
                f"{mask_w}x{mask_h}",
                "-depth",
                "8",
                f"gray:{path}",
                "-filter",
                "Lanczos",
                "-resize",
                f"{width}x{height}!",
                "-blur",
                "0x0.6",
                "-depth",
                "8",
                "gray:-",
            ],
            timeout=40,
        )
    finally:
        path.unlink(missing_ok=True)
    scaled = result.stdout
    if len(scaled) < width * height:
        return None
    return scaled[: width * height]


def render(source: Path, dest: Path, plan: dict, background: tuple[int, int, int], quality: int, composite: bool = False) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    color = "#{:02x}{:02x}{:02x}".format(*background)
    geometry = _geometry(plan["offset_x"], plan["offset_y"])
    overlay = [
        "(",
        str(source),
        "-auto-orient",
        *_over_matte(color),
        "-resize",
        f"{plan['scaled_w']}x{plan['scaled_h']}!",
    ]
    if composite:
        overlay.extend(["-fuzz", "8%", "-transparent", color])
    overlay.append(")")
    command = [
        magick(),
        "-size",
        f"{plan['canvas_w']}x{plan['canvas_h']}",
        f"xc:{color}",
        *overlay,
        "-geometry",
        geometry,
        "-compose",
        "over",
        "-composite",
        "-colorspace",
        "sRGB",
        "-quality",
        str(quality),
        str(dest),
    ]
    run(command, timeout=60)


def write_bytes(blob: bytes, dest: Path, canvas_w: int, canvas_h: int, quality: int) -> None:
    """Fit a generated image onto the canvas without a second reframing pass."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=sniff_ext(blob) or ".png", delete=False) as handle:
        handle.write(blob)
        incoming = Path(handle.name)
    try:
        run(
            [
                magick(),
                str(incoming),
                "-auto-orient",
                "-resize",
                f"{canvas_w}x{canvas_h}",
                "-background",
                "#00000000",
                "-gravity",
                "center",
                "-extent",
                f"{canvas_w}x{canvas_h}",
                "-colorspace",
                "sRGB",
                "-quality",
                str(quality),
                str(dest),
            ],
            timeout=60,
        )
    finally:
        incoming.unlink(missing_ok=True)


def jpeg_preview(path: Path, max_edge: int = 1024) -> bytes:
    result = run(
        [
            magick(),
            str(path),
            "-auto-orient",
            *_over_matte(MATTE),
            "-resize",
            f"{max_edge}x{max_edge}>",
            "-colorspace",
            "sRGB",
            "-quality",
            "85",
            "jpeg:-",
        ],
        timeout=40,
    )
    if len(result.stdout) < 100:
        raise PipelineError("processor", "Could not prepare the photo for the model.")
    return result.stdout


def _over_matte(color: str) -> list[str]:
    return ["-background", color, "-alpha", "remove", "-alpha", "off"]


def _geometry(x: int, y: int) -> str:
    horizontal = f"+{x}" if x >= 0 else str(x)
    vertical = f"+{y}" if y >= 0 else str(y)
    return f"{horizontal}{vertical}"
