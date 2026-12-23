"""IPA metadata & icon extraction utilities.

Extracts Info.plist metadata (bundleIdentifier, version, buildVersion,
minOSVersion, display name) and the highest-resolution app icon from an
.ipa archive, converting Apple's CgBI-encoded PNGs into standard RGBA PNGs.
"""

from __future__ import annotations

import os
import plistlib
import re
import struct
import zipfile
import zlib
from dataclasses import dataclass
from typing import Iterable, Optional

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
APP_INFO_PLIST_RE = re.compile(r"^Payload/[^/]+\.app/Info\.plist$")


@dataclass
class IPAMetadata:
    bundle_id: str
    display_name: str
    short_version: str
    build_version: str
    min_os_version: str
    icon_bytes: Optional[bytes] = None
    icon_source: Optional[str] = None


def _pack_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _iter_png_chunks(data: bytes) -> Iterable[tuple[bytes, bytes]]:
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("Not a PNG file")
    pos = 8
    total = len(data)
    while pos + 12 <= total:
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        chunk_type = data[pos + 4 : pos + 8]
        chunk_data = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        yield chunk_type, chunk_data
        if chunk_type == b"IEND":
            break


def get_png_dimensions(data: bytes) -> tuple[int, int]:
    """Return (width, height) for both standard PNG and Apple CgBI PNG."""
    try:
        for chunk_type, chunk_data in _iter_png_chunks(data):
            if chunk_type == b"IHDR" and len(chunk_data) >= 8:
                return struct.unpack(">II", chunk_data[:8])
    except Exception:
        pass
    return (0, 0)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _unfilter_scanlines(raw: bytes, width: int, height: int, bpp: int) -> list[bytearray]:
    stride = width * bpp
    rows: list[bytearray] = []
    prev = bytearray(stride)
    for y in range(height):
        row_start = y * (stride + 1)
        ftype = raw[row_start]
        src = raw[row_start + 1 : row_start + 1 + stride]
        recon = bytearray(stride)
        if ftype == 0:  # None
            recon[:] = src
        elif ftype == 1:  # Sub
            for i in range(stride):
                left = recon[i - bpp] if i >= bpp else 0
                recon[i] = (src[i] + left) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                recon[i] = (src[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = recon[i - bpp] if i >= bpp else 0
                recon[i] = (src[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                left = recon[i - bpp] if i >= bpp else 0
                up = prev[i]
                up_left = prev[i - bpp] if i >= bpp else 0
                recon[i] = (src[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"Unsupported PNG filter type: {ftype}")
        rows.append(recon)
        prev = recon
    return rows


def normalize_png(data: bytes) -> bytes:
    """Convert an Apple CgBI PNG into a standard RGBA PNG if needed."""
    if not data.startswith(PNG_SIGNATURE):
        return data

    chunks = list(_iter_png_chunks(data))
    has_cgbi = any(ctype == b"CgBI" for ctype, _ in chunks)
    if not has_cgbi:
        return data

    ihdr_data = None
    idat_parts: list[bytes] = []
    other_chunks: list[tuple[bytes, bytes]] = []

    for ctype, cdata in chunks:
        if ctype == b"CgBI":
            continue
        elif ctype == b"IHDR":
            ihdr_data = cdata
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            continue
        elif ctype not in (b"iDOT",):
            other_chunks.append((ctype, cdata))

    if ihdr_data is None or not idat_parts:
        return data

    width, height, bit_depth, color_type = struct.unpack(">IIBB", ihdr_data[:10])
    # Apple CgBI uses raw deflate (no zlib header/trailer)
    raw = zlib.decompress(b"".join(idat_parts), -15)

    # CgBI applies BGRA channel swap & premultiplied alpha on 8-bit RGB/RGBA pixels
    if bit_depth == 8 and color_type in (2, 6):
        bpp = 4 if color_type == 6 else 3
        stride = width * bpp
        expected = height * (stride + 1)
        if len(raw) == expected:
            rows = _unfilter_scanlines(raw, width, height, bpp)
            out = bytearray()
            for row in rows:
                out.append(0)  # Filter type 0 (None)
                if color_type == 6:
                    for i in range(0, stride, 4):
                        b, g, r, a = row[i], row[i + 1], row[i + 2], row[i + 3]
                        if a == 0:
                            out.extend((0, 0, 0, 0))
                        elif a == 255:
                            out.extend((r, g, b, 255))
                        else:
                            r = min(255, (r * 255 + a // 2) // a)
                            g = min(255, (g * 255 + a // 2) // a)
                            b = min(255, (b * 255 + a // 2) // a)
                            out.extend((r, g, b, a))
                else:
                    for i in range(0, stride, 3):
                        out.extend((row[i + 2], row[i + 1], row[i]))
            recompressed = zlib.compress(bytes(out), level=9)
        else:
            recompressed = zlib.compress(raw, level=9)
    else:
        recompressed = zlib.compress(raw, level=9)

    result = bytearray(PNG_SIGNATURE)
    result.extend(_pack_chunk(b"IHDR", ihdr_data))
    for ctype, cdata in other_chunks:
        result.extend(_pack_chunk(ctype, cdata))
    result.extend(_pack_chunk(b"IDAT", recompressed))
    result.extend(_pack_chunk(b"IEND", b""))
    return bytes(result)


def _collect_icon_prefixes(plist: dict) -> list[str]:
    prefixes: list[str] = []

    def add(value: object) -> None:
        if isinstance(value, str) and value.strip():
            v = value.strip()
            if v not in prefixes:
                prefixes.append(v)

    for icons_key in ("CFBundleIcons", "CFBundleIcons~ipad"):
        icons_dict = plist.get(icons_key)
        if isinstance(icons_dict, dict):
            primary = icons_dict.get("CFBundlePrimaryIcon")
            if isinstance(primary, dict):
                icon_files = primary.get("CFBundleIconFiles")
                if isinstance(icon_files, list):
                    for item in icon_files:
                        add(item)
                add(primary.get("CFBundleIconName"))

    legacy_files = plist.get("CFBundleIconFiles")
    if isinstance(legacy_files, list):
        for item in legacy_files:
            add(item)

    add(plist.get("CFBundleIconFile"))
    add(plist.get("CFBundleIconName"))
    return prefixes


def _pick_best_icon(zf: zipfile.ZipFile, app_dir: str, plist: dict) -> tuple[Optional[bytes], Optional[str]]:
    prefixes = _collect_icon_prefixes(plist)
    root_pngs = [
        name
        for name in zf.namelist()
        if name.startswith(app_dir)
        and "/" not in name[len(app_dir) :]
        and name.lower().endswith(".png")
    ]

    if not root_pngs:
        return None, None

    matched: list[str] = []
    for name in root_pngs:
        base = os.path.basename(name)
        base_no_ext = os.path.splitext(base)[0]
        for prefix in prefixes:
            prefix_no_ext = os.path.splitext(prefix)[0]
            if (
                base == prefix
                or base_no_ext == prefix_no_ext
                or base.startswith(prefix_no_ext)
            ):
                matched.append(name)
                break

    # Fallback: common AppIcon naming in .app root
    if not matched:
        matched = [
            name
            for name in root_pngs
            if os.path.basename(name).lower().startswith(("appicon", "icon"))
        ]

    best_score = (-1, -1, -1)
    best_data: Optional[bytes] = None
    best_name: Optional[str] = None

    for name in matched:
        try:
            raw = zf.read(name)
        except Exception:
            continue
        if not raw.startswith(PNG_SIGNATURE):
            continue
        w, h = get_png_dimensions(raw)
        # Prefer square high-resolution icons, break ties by byte size
        is_square = 1 if (w > 0 and w == h) else 0
        score = (is_square, w * h, len(raw))
        if score > best_score:
            best_score = score
            best_data = raw
            best_name = name

    if best_data is None:
        return None, None

    return normalize_png(best_data), best_name


def parse_ipa(ipa_path: str) -> IPAMetadata:
    """Parse an IPA archive and extract metadata plus normalized PNG icon."""
    with zipfile.ZipFile(ipa_path, "r") as zf:
        info_candidates = [n for n in zf.namelist() if APP_INFO_PLIST_RE.match(n)]
        if not info_candidates:
            # Fallback if archive has non-standard layout
            info_candidates = [n for n in zf.namelist() if n.endswith(".app/Info.plist")]
            info_candidates.sort(key=lambda s: s.count("/"))
        if not info_candidates:
            raise ValueError(f"Info.plist not found in {ipa_path}")

        info_path = info_candidates[0]
        app_dir = os.path.dirname(info_path) + "/"
        plist = plistlib.loads(zf.read(info_path))

        bundle_id = str(plist.get("CFBundleIdentifier") or "").strip()
        if not bundle_id:
            raise ValueError(f"CFBundleIdentifier missing in {info_path}")

        display_name = str(
            plist.get("CFBundleDisplayName")
            or plist.get("CFBundleName")
            or os.path.basename(app_dir.rstrip("/")).removesuffix(".app")
        ).strip()
        short_version = str(plist.get("CFBundleShortVersionString") or "").strip()
        build_version = str(plist.get("CFBundleVersion") or "").strip()
        min_os_version = str(plist.get("MinimumOSVersion") or "").strip()

        icon_bytes, icon_source = _pick_best_icon(zf, app_dir, plist)

        return IPAMetadata(
            bundle_id=bundle_id,
            display_name=display_name,
            short_version=short_version,
            build_version=build_version,
            min_os_version=min_os_version,
            icon_bytes=icon_bytes,
            icon_source=icon_source,
        )
