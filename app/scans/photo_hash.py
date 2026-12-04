"""G5 photo reuse (HANDOFF 9.2): exact SHA-256 AND a perceptual hash.

dHash: greyscale, 9x8, one bit per "is this pixel brighter than its right neighbour" = 64 bits.
A new photo is hashed in 8 orientations (4 rotations x mirrored) and compared with every earlier
photo's hash; Hamming distance <= 6 in any orientation = flag (manual review, never a payout).

What this catches: exact copies, re-saved / recompressed / resized copies, brightness or contrast
tweaks, mirrored and rotated copies. What it does NOT reliably catch: a crop of roughly 10% or
more, or heavy edits. Those still face G1-G4 (live code, logger signature, in-app camera only)
and the person reviewing the photo. Hashes are compared against all photos (fine at this scale;
production would index hash bands).

Decoding untrusted images: only the JPEG and PNG parsers are tried; bytes are size-capped before
this (MAX_PHOTO_BYTES) and pixels here; JPEGs decode in draft mode at reduced size.
"""

import io

from PIL import Image

MAX_PIXELS = 25_000_000
NEAR_BITS = 6
Image.MAX_IMAGE_PIXELS = MAX_PIXELS
_ORIENT = (None, Image.Transpose.ROTATE_90, Image.Transpose.ROTATE_180,
           Image.Transpose.ROTATE_270)


class BadImage(ValueError):
    pass


def _bits(g: Image.Image) -> str:
    px = list(g.resize((9, 8), Image.Resampling.LANCZOS).getdata())
    v = 0
    for y in range(8):
        for x in range(8):
            v = (v << 1) | (px[y * 9 + x] > px[y * 9 + x + 1])
    return f"{v:016x}"


def _grey(data: bytes) -> Image.Image:
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG", "PNG"]) as im:
            if im.width * im.height > MAX_PIXELS:
                raise BadImage("photo has too many pixels")
            if im.format == "JPEG":
                im.draft("L", (64, 64))
            g = im.convert("L")
            g.thumbnail((256, 256))
            return g
    except BadImage:
        raise
    except Exception as e:  # noqa: BLE001 - any decoder error = not a real camera image
        raise BadImage("photo must be a readable JPEG or PNG") from e


def dhash(data: bytes) -> str:
    """The stored hash: the photo as taken."""
    return _bits(_grey(data))


def variants(data: bytes) -> list[str]:
    """Hashes of the photo in 8 orientations, to compare with earlier photos."""
    g = _grey(data)
    out = []
    for rot in _ORIENT:
        r = g if rot is None else g.transpose(rot)
        out += [_bits(r), _bits(r.transpose(Image.Transpose.FLIP_LEFT_RIGHT))]
    return out


def low_detail(h: str) -> bool:
    """Almost-uniform images (night shot, white carton face) hash to nearly all-0 or all-1 bits
    and would all look alike: such photos are only checked for exact copies."""
    n = bin(int(h, 16)).count("1")
    return n < 8 or n > 56


def distance(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")
