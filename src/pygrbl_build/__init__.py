import hashlib
import math
import os
from dataclasses import dataclass
from io import BytesIO
from itertools import chain
from pathlib import Path
from typing import Iterable, Iterator, List, Optional, Tuple, Union

from PIL import Image

from . import _l2l_native
from . import _svg
from . import _img2vec
from . import _jarvis
from . import _gcode_parser

__version__ = "1.1.0"

ImageSource = Union[str, os.PathLike, bytes, bytearray, Image.Image]
SvgSource = Union[str, os.PathLike, bytes, bytearray]

__all__ = [
    "__version__",
    "L2LProfile",
    "ImageSource",
    "SvgSource",
    "l2l_gcode",
    "JarvisProfile",
    "jarvis_gcode",
    "SvgProfile",
    "svg_gcode",
    "Img2VectorProfile",
    "img2vector_gcode",
    "Img2SvgProfile",
    "img2svg",
    "get_bounding_box",
    "generate_framing_gcode",
    "write_gcode",
]

# Pixels are "visually gray" when their RGB channels differ less than
# this. Same rule and value as LaserGRBL's TestGrayScale.
_GRAY_MAXDIFF = 20
_GRAY_SAMPLE_STEP = 10


@dataclass(frozen=True)
class L2LProfile:
    """Line-to-Line raster calibration: one material/machine recipe for
    the l2l_gcode algorithm. Frozen and validated: a bad value blows up
    on your laptop at construction time, never in the G-code.

    Each algorithm in the library carries its own *Profile; this one
    holds everything l2l_gcode needs.

    An L2LProfile is the valuable part of your workshop in 10 lines:
    name it, version it, share it.

    Attributes:
        width_mm: Physical width of the engraving in mm. Height follows
            the image's aspect ratio.
        lines_per_mm: Resolution, vertical and horizontal (LaserGRBL's
            "Quality"). 10 lines/mm is roughly 254 DPI.
        feed: Engraving feed rate in mm/min.
        s_min: Laser power (S) for the lightest non-white gray.
        s_max: Laser power (S) for pure black, relative to your $30.
        white_threshold: Grayscale value at or above which a pixel is
            white: skipped entirely, beam off. 250 replicates
            LaserGRBL's WhiteClip=5.
        overscan_mm: Extra travel past row ends with the beam off, to
            accelerate/decelerate outside the ink. 0 (default) is
            LaserGRBL-faithful — it has no overscan; >0 is this
            library's optional improvement.
        bidirectional: Serpentine scan. False scans always
            left-to-right.
        invert: Engrave the negative.
        laser_on: "M4" for dynamic power (requires $32=1) or "M3" for
            constant power.
        offset_x: X offset in mm added to every coordinate.
        offset_y: Y offset in mm added to every coordinate.
        mirror_y: Mirror Y: every Y becomes offset_y - y instead of
            offset_y + y, for machines whose Y grows the other way.
            Offsets and mirror are applied once per column and row,
            so they cost nothing per G-code line.

    Raises:
        TypeError: On construction, if a field has the wrong type.
        ValueError: On construction, if width_mm, lines_per_mm or feed
            are not positive, powers are negative or s_min > s_max,
            white_threshold is outside 1-255, overscan_mm is negative,
            or laser_on is not "M3"/"M4".
    """

    width_mm: float
    lines_per_mm: float = 10.0
    feed: int = 3000
    s_min: int = 0
    s_max: int = 1000
    white_threshold: int = 250
    overscan_mm: float = 0.0
    bidirectional: bool = True
    invert: bool = False
    laser_on: str = "M4"
    offset_x: float = 0.0
    offset_y: float = 0.0
    mirror_y: bool = False

    def __post_init__(self) -> None:
        _check_placement(self)
        for name in ("width_mm", "lines_per_mm", "overscan_mm"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a number, got {type(value).__name__}")
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite, got {value}")
        for name in ("feed", "s_min", "s_max", "white_threshold"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be int, got {type(value).__name__}")
        for name in ("bidirectional", "invert"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be bool")

        if self.width_mm <= 0:
            raise ValueError(f"width_mm must be positive, got {self.width_mm}")
        if self.lines_per_mm <= 0:
            raise ValueError(f"lines_per_mm must be positive, got {self.lines_per_mm}")
        if self.feed <= 0:
            raise ValueError(f"feed must be positive, got {self.feed}")
        if self.s_min < 0:
            raise ValueError(f"s_min must be >= 0, got {self.s_min}")
        if self.s_max < self.s_min:
            raise ValueError(f"s_max ({self.s_max}) must be >= s_min ({self.s_min})")
        if not 1 <= self.white_threshold <= 255:
            raise ValueError(
                f"white_threshold must be in 1-255, got {self.white_threshold}"
            )
        if self.overscan_mm < 0:
            raise ValueError(f"overscan_mm must be >= 0, got {self.overscan_mm}")
        if self.laser_on not in ("M3", "M4"):
            raise ValueError(f"laser_on must be 'M3' or 'M4', got {self.laser_on!r}")


def _ensure_visually_gray(img: Image.Image, source_name: str) -> None:
    """Reject color images, with LaserGRBL's own test.

    Samples every 10th pixel; if any sample's RGB channels differ by 20
    or more, the image is color. Color conversion is your editor's job
    (it does it better than any formula here), and a grayscale-only
    contract removes the last possible preprocessing divergence with
    LaserGRBL.

    Raises:
        ValueError: If the image is color.
    """
    if img.mode in ("L", "LA", "1"):
        return
    rgb = img.convert("RGB").load()
    for y in range(0, img.height, _GRAY_SAMPLE_STEP):
        for x in range(0, img.width, _GRAY_SAMPLE_STEP):
            r, g, b = rgb[x, y]
            maxdiff = max(r, g, b) - min(r, g, b)
            if maxdiff >= _GRAY_MAXDIFF:
                raise ValueError(
                    f"{source_name!r} is a color image (max channel difference "
                    f"{maxdiff} >= {_GRAY_MAXDIFF}). Convert it to grayscale in "
                    "your image editor first: color conversion is editing work, "
                    "and your editor does it better."
                )


def _open_source(source: ImageSource) -> Tuple[Image.Image, str, str]:
    if isinstance(source, Image.Image):
        digest = hashlib.sha256()
        digest.update(source.mode.encode("ascii"))
        digest.update(f"{source.width}x{source.height}".encode("ascii"))
        digest.update(source.tobytes())
        return source, "<Pillow image>", digest.hexdigest()[:12]
    if isinstance(source, (bytes, bytearray)):
        content = bytes(source)
        return Image.open(BytesIO(content)), "<memory>", hashlib.sha256(content).hexdigest()[:12]
    if isinstance(source, (str, os.PathLike)):
        path = Path(source)
        return Image.open(path), path.name, _file_sha256(path)
    raise TypeError("image source must be a path, bytes, bytearray, or PIL.Image.Image")


def _open_svg_source(source: SvgSource) -> Tuple[bytes, str, str]:
    if isinstance(source, (bytes, bytearray)):
        content = bytes(source)
        return content, "<memory>", hashlib.sha256(content).hexdigest()[:12]
    if isinstance(source, os.PathLike):
        path = Path(source)
        content = path.read_bytes()
        return content, path.name, hashlib.sha256(content).hexdigest()[:12]
    if isinstance(source, str):
        if source.lstrip().startswith("<"):
            content = source.encode("utf-8")
            return content, "<memory>", hashlib.sha256(content).hexdigest()[:12]
        path = Path(source)
        content = path.read_bytes()
        return content, path.name, hashlib.sha256(content).hexdigest()[:12]
    raise TypeError("SVG source must be a path, XML string, bytes, or bytearray")


def _open_resized(source: ImageSource, p: L2LProfile) -> Tuple[Image.Image, bool, str, str]:
    """Open, validate and resize.

    The BICUBIC resize is the project's fidelity boundary. Returns the
    resized image (mode "L" or "LA") and whether it carries alpha.

    Raises:
        FileNotFoundError: If a supplied path does not exist.
        ValueError: If the image is color (see _ensure_visually_gray).
    """
    img, source_name, source_hash = _open_source(source)
    _ensure_visually_gray(img, source_name)

    has_alpha = img.mode in ("RGBA", "LA", "PA") or (
        img.mode == "P" and "transparency" in img.info
    )
    # Keep alpha THROUGH the resize, like LaserGRBL (it resizes before
    # GetColor).
    img = img.convert("LA" if has_alpha else "L")

    px_w = max(1, round(p.width_mm * p.lines_per_mm))
    px_h = max(1, round(px_w * img.height / img.width))
    # When the canvas already matches the profile (target == source),
    # skip the resample entirely: identity guaranteed by construction,
    # not inherited from Pillow's degenerate-filter behavior. LaserGRBL
    # is in the same degenerate case there (TargetSize×Quality), so
    # parity holds on both sides.
    if (px_w, px_h) != img.size:
        img = img.resize((px_w, px_h), Image.BICUBIC)
    return img, has_alpha, source_name, source_hash


def _file_sha256(path: Union[str, os.PathLike], chars: int = 12) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:chars]


def _check_placement(profile) -> None:
    for name in ("offset_x", "offset_y"):
        value = getattr(profile, name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"{name} must be a number, got {type(value).__name__}")
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value}")
    if not isinstance(profile.mirror_y, bool):
        raise TypeError("mirror_y must be bool")


def _raster_tables(profile, w: int, h: int, px: float):
    """Every coordinate string, once per column and row: the C engine
    only picks them, so offsets and the Y mirror cost nothing per line.
    """
    ox, oy = profile.offset_x, profile.offset_y
    ys_sign = -1.0 if profile.mirror_y else 1.0
    xs = tuple(f"{ox + i * px:.3f}" for i in range(w + 1))
    ys = tuple(f"{oy + ys_sign * (i * px):.3f}" for i in range(h))
    overscan = profile.overscan_mm
    if overscan > 0:
        xm = tuple(f"{ox + i * px - overscan:.3f}" for i in range(w + 1))
        xp = tuple(f"{ox + i * px + overscan:.3f}" for i in range(w + 1))
    else:
        xm = xp = None
    return xs, ys, xm, xp


def _raster_footer(profile) -> tuple:
    """Beam off and back to the origin, which the offsets move."""
    if profile.offset_x == 0 and profile.offset_y == 0:
        return ("M5", "G0 X0 Y0")
    return ("M5", f"G0 X{profile.offset_x:.3f} Y{profile.offset_y:.3f}")


def _gcode_header(source_name: str, source_hash: str, profile: L2LProfile, w: int, h: int) -> list:
    """The traceability/setup preamble: library version, image hash,
    the complete profile and the modal setup, so any engraved piece can
    be traced back to its exact recipe.
    """
    return [
        f"; pygrbl_build v{__version__}",
        f"; image: {source_name} sha256:{source_hash}",
        f"; profile: {profile}",
        f"; {w}x{h} px @ {profile.lines_per_mm} lines/mm",
        "G90",
        "G21",
        f"{profile.laser_on} S0",
        f"G1 F{profile.feed}",
    ]


def l2l_gcode(source: ImageSource, profile: L2LProfile) -> Iterator[str]:
    """Generate Line-to-Line raster G-code, line by line.

    Lazy generator: pairs naturally with pygrbl_streamer's stream() —
    the full G-code never needs to exist in memory or on disk. Pillow
    opens and resizes (the fidelity boundary), Python preformats every
    numeric string table and the header, and the _l2l_native C engine
    does pixel->power mapping, RLE, serpentine and line assembly. C
    never formats a number — float-formatting parity is structural,
    not coincidental. The image loads at call time; lines are produced
    lazily.

    Output: absolute coordinates (G90), millimeters (G21), origin at
    the engraving's bottom-left, Y growing upward (image top row =
    highest Y). Serpentine scan with run-length-encoded power segments;
    fully blank rows are skipped entirely.

    Args:
        source: Path, encoded image bytes, bytearray, or Pillow image.
            Color images are rejected — convert in your editor first.
            Transparency is honored: transparent = blank.
        profile: The calibration to engrave with.

    Returns:
        Iterator of G-code lines, without trailing newlines.

    Raises:
        FileNotFoundError: If a supplied path does not exist.
        TypeError: If source is not a supported image source.
        ValueError: If the image is color.
    """
    img, has_alpha, source_name, source_hash = _open_resized(source, profile)
    w, h = img.size
    px = 1.0 / profile.lines_per_mm

    # Tuples, not lists: the C iterator caches pointers into these
    # strings and can outlive this frame by hours (it feeds a serial
    # port at engraving speed). Immutable containers make the cached
    # pointers structurally safe.
    XS, YS, XM, XP = _raster_tables(profile, w, h, px)
    SS = tuple(str(v) for v in range(max(profile.s_max, 1) + 1))

    body = _l2l_native.generate(
        img.tobytes(),
        w,
        h,
        2 if has_alpha else 1,
        int(profile.invert),
        255 - profile.white_threshold,
        profile.s_min,
        profile.s_max,
        XS,
        YS,
        SS,
        int(profile.bidirectional),
        XM,
        XP,
    )
    return chain(
        _gcode_header(source_name, source_hash, profile, w, h),
        body,
        _raster_footer(profile),
    )


@dataclass(frozen=True)
class JarvisProfile:
    """Settings for 1-bit Jarvis-Judice-Ninke raster engraving.

    Dots are engraved during horizontal raster moves at ``s_max`` power;
    white pixels use S0. ``lines_per_mm`` controls dot pitch. Grayscale
    settings match LaserGRBL's image import; ``bidirectional`` and
    ``overscan_mm`` follow this library's existing raster conventions.
    ``offset_x``, ``offset_y`` and ``mirror_y`` place the output as in
    L2LProfile.
    """

    width_mm: float
    lines_per_mm: float = 3.0
    feed: int = 3000
    s_max: int = 1000
    white_clip: int = 5
    bidirectional: bool = True
    overscan_mm: float = 0.0
    laser_on: str = "M4"
    formula: str = "simple_average"
    red: int = 100
    green: int = 100
    blue: int = 100
    brightness: int = 100
    contrast: int = 100
    offset_x: float = 0.0
    offset_y: float = 0.0
    mirror_y: bool = False

    def __post_init__(self) -> None:
        _check_placement(self)
        for name in ("width_mm", "lines_per_mm", "overscan_mm"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a number, got {type(value).__name__}")
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite, got {value}")
        for name in ("feed", "s_max", "white_clip", "red", "green", "blue",
                     "brightness", "contrast"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be int, got {type(value).__name__}")
        if not isinstance(self.bidirectional, bool):
            raise TypeError("bidirectional must be bool")
        if self.width_mm <= 0 or self.lines_per_mm <= 0 or self.feed <= 0:
            raise ValueError("width_mm, lines_per_mm and feed must be positive")
        if self.overscan_mm < 0 or self.s_max <= 0:
            raise ValueError("overscan_mm must be >= 0 and s_max must be positive")
        for name in ("white_clip", "red", "green", "blue", "brightness"):
            value = getattr(self, name)
            if not 0 <= value <= 100:
                raise ValueError(f"{name} must be in 0-100, got {value}")
        if self.contrast < 0:
            raise ValueError(f"contrast must be >= 0, got {self.contrast}")
        if self.laser_on not in ("M3", "M4"):
            raise ValueError("laser_on must be 'M3' or 'M4'")
        if self.formula not in ("simple_average", "weight_average",
                                "optical_correct", "custom"):
            raise ValueError(f"unknown grayscale formula: {self.formula!r}")


def jarvis_gcode(source: ImageSource, profile: JarvisProfile) -> Iterator[str]:
    """Generate Jarvis-dithered horizontal raster G-code from an image.

    Accepts a path, encoded image bytes, bytearray, or Pillow image.
    Output lines have no trailing newline. Image work happens at call
    time; the native raster iterator emits the G-code lazily.
    """
    image, source_name, source_hash = _open_source(source)
    dots = _jarvis.prepare(image, profile)
    w, h = dots.size
    px = 1.0 / profile.lines_per_mm
    xs, ys, xm, xp = _raster_tables(profile, w, h, px)
    ss = tuple(str(i) for i in range(profile.s_max + 1))
    body = _l2l_native.generate(
        dots.tobytes(), w, h, 2, 0, 0, 0, profile.s_max,
        xs, ys, ss, int(profile.bidirectional), xm, xp,
    )
    header = [
        f"; pygrbl_build v{__version__}",
        f"; image: {source_name} sha256:{source_hash}",
        f"; profile: {profile}",
        f"; {w}x{h} px @ {profile.lines_per_mm} lines/mm (Jarvis)",
        "G90", "G21", f"{profile.laser_on} S0", f"G1 F{profile.feed}",
    ]
    return chain(header, body, _raster_footer(profile))


_FIRMWARES = ("grbl", "smoothie", "marlin", "vigowork")
_COLOR_FILTERS = ("all", "red", "green", "blue", "black")


@dataclass(frozen=True)
class SvgProfile:
    """SVG vector-engraving calibration: one machine/material recipe for
    the svg_gcode algorithm. Frozen and validated, like L2LProfile.

    The defaults reproduce LaserGRBL's own SVG import defaults, so the
    generated G-code matches what the desktop app would emit for the
    same drawing.

    Attributes:
        feed: Cutting/tracing feed rate in mm/min (LaserGRBL's
            "BorderSpeed").
        s_max: Laser power (S) applied while the beam is down. 255 is
            LaserGRBL's PowerMax default.
        support_pwm: True emits S-word power control (S{s_max} down, S0
            up) — the GRBL diode-laser norm. False toggles the beam with
            the raw laser_on/laser_off commands instead.
        laser_on: "M3" (constant power) or "M4" (dynamic power).
        laser_off: Beam-off command, normally "M5".
        to_mm: Convert SVG user units to millimetres (True) or inches.
        smart_bezier: Adaptive curve flattening (error-bounded). False
            uses the legacy fixed bezier_accuracy segments per curve.
        bezier_accuracy: Segments per curve in legacy mode.
        firmware: "grbl", "smoothie", "marlin" or "vigowork". Only
            "smoothie" changes output (power scaled to 0-1 and repeated
            on G1/G2/G3).
        scale_to_max: Rescale the whole drawing so its largest dimension
            equals max_size_mm.
        max_size_mm: Target largest dimension when scale_to_max is set.
        color_filter: Engrave only strokes/fills of a given color:
            "all", "red", "green", "blue" or "black".
        reduce: Drop G1 moves shorter than reduce_value (point thinning).
        reduce_value: Minimum move length in mm when reduce is set.
        no_arcs: Emit arcs (circles, rounded rects) as G1 line segments
            instead of G2/G3.
        offset_x: X offset in mm added to every coordinate.
        offset_y: Y offset in mm added to every coordinate.

    Raises:
        TypeError: On construction, if a field has the wrong type.
        ValueError: On construction, if feed is not positive, s_max is
            negative, bezier_accuracy or max_size_mm are not positive,
            reduce_value is negative, laser_on is not "M3"/"M4", or
            firmware/color_filter are not recognized.
    """

    feed: int = 1000
    s_max: int = 255
    support_pwm: bool = True
    laser_on: str = "M3"
    laser_off: str = "M5"
    to_mm: bool = True
    smart_bezier: bool = True
    bezier_accuracy: int = 12
    firmware: str = "grbl"
    scale_to_max: bool = False
    max_size_mm: float = 100.0
    color_filter: str = "all"
    reduce: bool = False
    reduce_value: float = 0.1
    no_arcs: bool = False
    offset_x: float = 0.0
    offset_y: float = 0.0

    def __post_init__(self) -> None:
        for name in ("feed", "s_max", "bezier_accuracy"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be int, got {type(value).__name__}")
        for name in ("max_size_mm", "reduce_value", "offset_x", "offset_y"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a number, got {type(value).__name__}")
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite, got {value}")
        for name in ("support_pwm", "to_mm", "smart_bezier", "scale_to_max",
                     "reduce", "no_arcs"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be bool")

        if self.feed <= 0:
            raise ValueError(f"feed must be positive, got {self.feed}")
        if self.s_max < 0:
            raise ValueError(f"s_max must be >= 0, got {self.s_max}")
        if self.bezier_accuracy <= 0:
            raise ValueError(
                f"bezier_accuracy must be positive, got {self.bezier_accuracy}"
            )
        if self.max_size_mm <= 0:
            raise ValueError(f"max_size_mm must be positive, got {self.max_size_mm}")
        if self.reduce_value < 0:
            raise ValueError(f"reduce_value must be >= 0, got {self.reduce_value}")
        if self.laser_on not in ("M3", "M4"):
            raise ValueError(f"laser_on must be 'M3' or 'M4', got {self.laser_on!r}")
        if self.firmware not in _FIRMWARES:
            raise ValueError(
                f"firmware must be one of {_FIRMWARES}, got {self.firmware!r}"
            )
        if self.color_filter not in _COLOR_FILTERS:
            raise ValueError(
                f"color_filter must be one of {_COLOR_FILTERS}, "
                f"got {self.color_filter!r}"
            )


def _svg_header(source_name: str, source_hash: str, profile: SvgProfile) -> list:
    """Traceability/setup preamble: library version, source hash, the
    full profile and the modal setup (absolute, mm, beam off)."""
    return [
        f"; pygrbl_build v{__version__}",
        f"; svg: {source_name} sha256:{source_hash}",
        f"; profile: {profile}",
        "G90",
        "G21",
        f"{profile.laser_on} S0",
    ]


def svg_gcode(source: SvgSource, profile: SvgProfile) -> Iterator[str]:
    """Generate vector G-code from an SVG, line by line.

    Faithful port of LaserGRBL's SVG import: parses paths, basic shapes
    (rect, circle, ellipse, line, polyline, polygon) and nested groups,
    applies their transforms, flattens curves to segments and emits the
    same G-code the desktop app would, including its single-letter move
    comments and modal G-code compression. text/image elements are
    skipped (convert text to paths in your editor first).

    Output: absolute coordinates (G90), millimetres (G21, unless
    to_mm=False), Y flipped so the drawing grows upward, scaled by the
    SVG's width/height/viewBox exactly as LaserGRBL computes it.

    Args:
        source: Path to an SVG file, XML string, bytes, or bytearray.
        profile: The calibration to engrave with.

    Returns:
        Iterator of G-code lines, without trailing newlines.

    Raises:
        FileNotFoundError: If a supplied path does not exist.
        TypeError: If source is not a supported SVG source.
        xml.etree.ElementTree.ParseError: If the file is not valid XML.
    """
    content, source_name, source_hash = _open_svg_source(source)
    body = _svg.convert(content, profile)
    return chain(
        _svg_header(source_name, source_hash, profile),
        body,
        ("M5 S0", "G0 X0 Y0"),
    )


_TURNPOLICIES = ("minority", "majority", "right", "black", "white")
_IMG_FORMULAS = (
    "simple_average", "weight_average", "optical_correct", "custom"
)


@dataclass(frozen=True)
class Img2VectorProfile:
    """Image vector-tracing calibration: one machine/material recipe for
    the img2vector_gcode algorithm. Frozen and validated, like the others.

    This is LaserGRBL's "Vectorize!" mode: the image is reduced to black
    and white, Potrace traces its outlines as closed contours of lines and
    cubic Beziers, and each Bezier is emitted as G2/G3 arcs (or a G1
    fallback). v1 traces outlines only — no interior filling.

    The defaults follow Potrace's classic settings (smooth curves,
    optimization on), which give the best trace out of the box. LaserGRBL's
    own UI defaults differ (smoothing/optimize off → alphamax=0.0,
    opticurve=False); set those explicitly to mimic the desktop app.

    Attributes:
        width_mm: Physical width of the engraving in mm. Height follows the
            image's aspect ratio.
        quality: Tracing resolution in pixels per mm (LaserGRBL's vector
            "Quality"). The bitmap is width_mm*quality px wide; coordinates
            are divided by this to get millimetres. 10 is the desktop
            default.
        feed: Tracing feed rate in mm/min (LaserGRBL's BorderSpeed).
        s_max: Laser power (S) while the beam is down. With support_pwm the
            beam toggles S{s_max}/S0.
        support_pwm: True emits S-word power control (S{s_max} down, S0 up),
            the GRBL diode-laser norm. False toggles with laser_on/laser_off.
        laser_on: "M3" (constant power) or "M4" (dynamic power).
        laser_off: Beam-off command, normally "M5".
        turdsize: Despeckle. Contours with area <= turdsize are dropped.
        turnpolicy: Diagonal-ambiguity rule: "minority", "majority",
            "right", "black" or "white". Potrace's default is "minority".
        alphamax: Corner threshold (0.0-1.334). Higher = rounder corners;
            0.0 makes every vertex a sharp corner.
        opttolerance: Curve-optimization tolerance. Higher = more aggressive
            merging of Beziers.
        opticurve: Run the curve-optimization stage (Potrace's optiCurve).
        formula: Grayscale weights: "simple_average", "weight_average",
            "optical_correct" or "custom". Grayscale inputs are forced to
            "simple_average", exactly like LaserGRBL.
        red, green, blue: Per-channel weights (0-100), only used by "custom".
        brightness: 0-100. 100 = unchanged; lower darkens.
        contrast: 0-100+. Linear channel scale (100 = unchanged).
        white_clip: Near-white clip (0-100). Pixels within this of pure
            white are dropped (treated as background). 0 disables it.
        threshold: Binarization cut 0-100, only applied when use_threshold.
        use_threshold: Apply the threshold cut before tracing. When False
            the gray image still gets binarized by Potrace at R+G+B<382.5.
        offset_x: X offset in mm added to every coordinate.
        offset_y: Y offset in mm added to every coordinate.

    Raises:
        TypeError: On construction, if a field has the wrong type.
        ValueError: On construction, if a numeric field is out of range,
            laser_on is not "M3"/"M4", or turnpolicy/formula are not
            recognized.
    """

    width_mm: float
    quality: float = 10.0
    feed: int = 1000
    s_max: int = 1000
    support_pwm: bool = True
    laser_on: str = "M3"
    laser_off: str = "M5"
    turdsize: int = 2
    turnpolicy: str = "minority"
    alphamax: float = 1.0
    opttolerance: float = 0.2
    opticurve: bool = True
    formula: str = "simple_average"
    red: int = 100
    green: int = 100
    blue: int = 100
    brightness: int = 100
    contrast: int = 100
    white_clip: int = 5
    threshold: int = 50
    use_threshold: bool = False
    offset_x: float = 0.0
    offset_y: float = 0.0

    def __post_init__(self) -> None:
        for name in ("width_mm", "quality", "alphamax", "opttolerance",
                     "offset_x", "offset_y"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a number, got {type(value).__name__}")
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite, got {value}")
        for name in ("feed", "s_max", "turdsize", "red", "green", "blue",
                     "brightness", "contrast", "white_clip", "threshold"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be int, got {type(value).__name__}")
        for name in ("support_pwm", "opticurve", "use_threshold"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be bool")

        if self.width_mm <= 0:
            raise ValueError(f"width_mm must be positive, got {self.width_mm}")
        if self.quality <= 0:
            raise ValueError(f"quality must be positive, got {self.quality}")
        if self.feed <= 0:
            raise ValueError(f"feed must be positive, got {self.feed}")
        if self.s_max < 0:
            raise ValueError(f"s_max must be >= 0, got {self.s_max}")
        if self.turdsize < 0:
            raise ValueError(f"turdsize must be >= 0, got {self.turdsize}")
        if self.alphamax < 0:
            raise ValueError(f"alphamax must be >= 0, got {self.alphamax}")
        if self.opttolerance < 0:
            raise ValueError(f"opttolerance must be >= 0, got {self.opttolerance}")
        for name in ("red", "green", "blue", "brightness", "white_clip",
                     "threshold"):
            value = getattr(self, name)
            if not 0 <= value <= 100:
                raise ValueError(f"{name} must be in 0-100, got {value}")
        if self.contrast < 0:
            raise ValueError(f"contrast must be >= 0, got {self.contrast}")
        if self.laser_on not in ("M3", "M4"):
            raise ValueError(f"laser_on must be 'M3' or 'M4', got {self.laser_on!r}")
        if self.turnpolicy not in _TURNPOLICIES:
            raise ValueError(
                f"turnpolicy must be one of {_TURNPOLICIES}, got {self.turnpolicy!r}"
            )
        if self.formula not in _IMG_FORMULAS:
            raise ValueError(
                f"formula must be one of {_IMG_FORMULAS}, got {self.formula!r}"
            )


def _img2vec_header(source_name: str, source_hash: str, profile: Img2VectorProfile) -> list:
    """Traceability/setup preamble: library version, source hash, the full
    profile and the modal setup (absolute, mm, beam off, feed)."""
    return [
        f"; pygrbl_build v{__version__}",
        f"; image: {source_name} sha256:{source_hash}",
        f"; profile: {profile}",
        "G90",
        "G21",
        f"{profile.laser_on} S0",
        f"G1 F{profile.feed}",
    ]


def img2vector_gcode(source: ImageSource, profile: Img2VectorProfile) -> Iterator[str]:
    """Generate vector G-code by tracing an image's outlines, line by line.

    Faithful port of LaserGRBL's "Vectorize!": the image is reduced to
    black/white (resize, grayscale, white-clip, optional threshold),
    Potrace traces its outlines as closed contours, and each cubic Bezier
    is approximated by biarcs and emitted as G2/G3 arcs (with a G1
    fallback). v1 traces outlines only (no interior filling).

    Output: absolute coordinates (G90), millimetres (G21), Y flipped so the
    drawing grows upward, scaled so width equals width_mm.

    Args:
        source: Path, encoded image bytes, bytearray, or Pillow image. Color
            is reduced to gray with the profile's formula.
        profile: The calibration to engrave with.

    Returns:
        Iterator of G-code lines, without trailing newlines.

    Raises:
        FileNotFoundError: If a supplied path does not exist.
        TypeError: If source is not a supported image source.
    """
    image, source_name, source_hash = _open_source(source)
    body = _img2vec.convert(image, profile)
    return chain(
        _img2vec_header(source_name, source_hash, profile),
        body,
        ("M5 S0", "G0 X0 Y0"),
    )


@dataclass(frozen=True)
class Img2SvgProfile:
    """Image-to-SVG tracing calibration: the trace/binarization recipe for
    the img2svg algorithm. Frozen and validated, like the others.

    Same Potrace pipeline as Img2VectorProfile, but the output is a standard
    vector SVG instead of laser G-code, so it carries only the tracing and
    binarization knobs — no feed, power or laser-mode fields. The traced
    contours are written as one filled <path> with fill-rule="evenodd", so
    inner contours become holes (the filled silhouette potrace.exe produces),
    not just outlines.

    Attributes:
        width_mm: Physical width in mm, written to the SVG's width/height
            (height follows the image's aspect ratio). The traced geometry
            stays in pixel space (viewBox), so this only sets display size.
        quality: Tracing resolution in pixels per mm. The bitmap is
            width_mm*quality px wide; width/height in mm are derived by
            dividing the pixel size back by this.
        turdsize: Despeckle. Contours with area <= turdsize are dropped.
        turnpolicy: Diagonal-ambiguity rule: "minority", "majority",
            "right", "black" or "white". Potrace's default is "minority".
        alphamax: Corner threshold (0.0-1.334). Higher = rounder corners;
            0.0 makes every vertex a sharp corner.
        opttolerance: Curve-optimization tolerance. Higher = more aggressive
            merging of Beziers.
        opticurve: Run the curve-optimization stage (Potrace's optiCurve).
        formula: Grayscale weights: "simple_average", "weight_average",
            "optical_correct" or "custom". Grayscale inputs are forced to
            "simple_average", exactly like LaserGRBL.
        red, green, blue: Per-channel weights (0-100), only used by "custom".
        brightness: 0-100. 100 = unchanged; lower darkens.
        contrast: 0-100+. Linear channel scale (100 = unchanged).
        white_clip: Near-white clip (0-100). Pixels within this of pure
            white are dropped (treated as background). 0 disables it.
        threshold: Binarization cut 0-100, only applied when use_threshold.
        use_threshold: Apply the threshold cut before tracing. When False
            the gray image still gets binarized by Potrace at R+G+B<382.5.

    Raises:
        TypeError: On construction, if a field has the wrong type.
        ValueError: On construction, if a numeric field is out of range, or
            turnpolicy/formula are not recognized.
    """

    width_mm: float
    quality: float = 10.0
    turdsize: int = 2
    turnpolicy: str = "minority"
    alphamax: float = 1.0
    opttolerance: float = 0.2
    opticurve: bool = True
    formula: str = "simple_average"
    red: int = 100
    green: int = 100
    blue: int = 100
    brightness: int = 100
    contrast: int = 100
    white_clip: int = 5
    threshold: int = 50
    use_threshold: bool = False

    def __post_init__(self) -> None:
        for name in ("width_mm", "quality", "alphamax", "opttolerance"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a number, got {type(value).__name__}")
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite, got {value}")
        for name in ("turdsize", "red", "green", "blue", "brightness",
                     "contrast", "white_clip", "threshold"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be int, got {type(value).__name__}")
        for name in ("opticurve", "use_threshold"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be bool")

        if self.width_mm <= 0:
            raise ValueError(f"width_mm must be positive, got {self.width_mm}")
        if self.quality <= 0:
            raise ValueError(f"quality must be positive, got {self.quality}")
        if self.turdsize < 0:
            raise ValueError(f"turdsize must be >= 0, got {self.turdsize}")
        if self.alphamax < 0:
            raise ValueError(f"alphamax must be >= 0, got {self.alphamax}")
        if self.opttolerance < 0:
            raise ValueError(f"opttolerance must be >= 0, got {self.opttolerance}")
        for name in ("red", "green", "blue", "brightness", "white_clip",
                     "threshold"):
            value = getattr(self, name)
            if not 0 <= value <= 100:
                raise ValueError(f"{name} must be in 0-100, got {value}")
        if self.contrast < 0:
            raise ValueError(f"contrast must be >= 0, got {self.contrast}")
        if self.turnpolicy not in _TURNPOLICIES:
            raise ValueError(
                f"turnpolicy must be one of {_TURNPOLICIES}, got {self.turnpolicy!r}"
            )
        if self.formula not in _IMG_FORMULAS:
            raise ValueError(
                f"formula must be one of {_IMG_FORMULAS}, got {self.formula!r}"
            )


def img2svg(source: ImageSource, profile: Img2SvgProfile) -> str:
    """Trace an image's outlines to a standard vector SVG, returned as a str.

    Same Potrace trace as img2vector_gcode (resize, grayscale, white-clip,
    optional threshold, then outline tracing), but the contours are written
    as a filled SVG <path> instead of laser G-code — no biarc/arc stage.
    Inner contours become holes via fill-rule="evenodd", so the result is
    the filled black silhouette, like potrace.exe's own SVG output.

    Output: a complete SVG document. viewBox is in pixels (width_mm*quality);
    width/height carry the physical size in mm. The image keeps its natural
    top-down orientation (no Y-flip, unlike the G-code path).

    Args:
        source: Path, encoded image bytes, bytearray, or Pillow image. Color
            is reduced to gray with the profile's formula.
        profile: The tracing calibration.

    Returns:
        The SVG document as a string (write it with your own open(), or
        encode it — it is not a G-code line iterator).

    Raises:
        FileNotFoundError: If a supplied path does not exist.
        TypeError: If source is not a supported image source.
    """
    image, _, _ = _open_source(source)
    return _img2vec.convert_svg(image, profile)


def get_bounding_box(
    source: Union[str, Path, bytes, bytearray],
) -> Tuple[float, float, float, float]:
    """Compute the (min_x, max_x, min_y, max_y) extent of some G-code.

    The C engine does the parsing either way; this Python wrapper just
    decides whether to open a file or parse bytes already in memory, so
    the G-code never has to exist on disk:

        - bytes / bytearray: parsed directly in memory.
        - Path: always a filesystem path — opened and streamed in C
          (the fast route for huge files).
        - str: a filesystem path when it points to an existing file
          (streamed in C); otherwise treated as raw G-code text and
          parsed in memory. So passing a path string and passing the
          G-code itself both just work.

    Only X and Y are considered (Z is ignored). Rapid moves to the origin
    (lines starting with "G0" that contain X0 and Y0) are skipped, so the
    library's own home moves don't blow the box out to (0, 0).

    Args:
        source: A file path (str/Path) or raw G-code (str/bytes).

    Returns:
        (min_x, max_x, min_y, max_y).

    Raises:
        FileNotFoundError: If source is a Path that does not exist.
        ValueError: If no X/Y coordinates are found.
    """
    if isinstance(source, (bytes, bytearray)):
        return _gcode_parser.get_bounding_box_buffer(source)
    if isinstance(source, Path):
        return _gcode_parser.get_bounding_box(str(source))
    if isinstance(source, str):
        # A real, single-line path is opened (and streamed) in C; anything
        # else is treated as the G-code text itself.
        if "\n" not in source and os.path.isfile(source):
            return _gcode_parser.get_bounding_box(source)
        return _gcode_parser.get_bounding_box_buffer(source.encode())
    raise TypeError(
        f"source must be str, Path or bytes, got {type(source).__name__}"
    )


def generate_framing_gcode(
    min_x: float,
    max_x: float,
    min_y: float,
    max_y: float,
    power: float = 10.0,
    speed: int = 1000,
) -> List[str]:
    """Generate G-code that traces a bounding box (the framing pass).

    Run it before the job so the operator can confirm where the work will
    land on the material. Pair it with get_bounding_box.

    Args:
        min_x, max_x, min_y, max_y: Bounding box coordinates (e.g. from
            get_bounding_box).
        power: Laser power percentage (0-100).
        speed: Feed rate in mm/min.

    Returns:
        List of G-code command strings.

    Raises:
        ValueError: If min >= max on either axis, power is outside 0-100,
            or speed is not positive.
    """
    for name, value in (("min_x", min_x), ("max_x", max_x),
                        ("min_y", min_y), ("max_y", max_y), ("power", power)):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value}")
    if min_x >= max_x:
        raise ValueError(f"min_x ({min_x}) must be less than max_x ({max_x})")
    if min_y >= max_y:
        raise ValueError(f"min_y ({min_y}) must be less than max_y ({max_y})")

    if not (0 <= power <= 100):
        raise ValueError(f"Power must be between 0 and 100, got {power}")
    if speed <= 0:
        raise ValueError(f"Feed rate must be positive, got {speed}")

    return [
        f"G0 X{min_x} Y{min_y}",
        f"M3 S{power:.3f} F{speed}",
        f"G1 Y{max_y}",
        f"G1 X{max_x}",
        f"G1 Y{min_y}",
        f"G1 X{min_x}",
        "M5",
        "G0 X0 Y0",
    ]


def write_gcode(
    lines: Iterable[str],
    output_path: str,
    chunk: int = 200_000,
) -> int:
    """Write G-code lines to a plain text file, batched for speed.

    The path is written verbatim — pick whatever extension you want
    (.nc, .gcode, .g, ...); this helper never renames or appends one.
    Compression, if needed, is the upper layer's job: pass the lines
    to whatever sink you want instead of using this helper.

    Args:
        lines: Iterable of G-code lines (e.g. from l2l_gcode).
        output_path: Destination file path, written verbatim.
        chunk: Lines per write.

    Returns:
        Number of lines written.
    """
    n = 0
    buf = []
    with open(output_path, "w") as f:
        for line in lines:
            buf.append(line)
            if len(buf) >= chunk:
                f.write("\n".join(buf))
                f.write("\n")
                n += len(buf)
                buf.clear()
        if buf:
            f.write("\n".join(buf))
            f.write("\n")
            n += len(buf)
    return n
