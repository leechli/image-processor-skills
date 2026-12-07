#!/usr/bin/env python3
"""图片有损极限压缩、视觉无损哈希混淆与格式转换 CLI 工具（支持 PNG / JPG / WebP）。

核心引擎：
- PNG  极限有损：pngquant（感知 256 色量化 + 抖动 + Alpha 保留）+ oxipng（多滤波极致无损压包）
- JPG  极限有损：MozJPEG cjpeg（Trellis 网格量化 + 感知量化表 + 渐进式扫描）
- WebP 极限有损：cwebp（-m 6 -af -pass 10 -sharp_yuv 多遍熵优化）
- 无原生二进制时自动优雅回退到 Python Pillow。

默认行为：原地覆盖并自动备份原图到同级时间戳备份目录，支持 --dry-run 预览与 restore 一键回滚。
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import io
import json
import os
import random
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path
from typing import Iterable, Optional

from PIL import Image, ImageChops, ImageOps

SUPPORTED_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
FORMAT_TO_EXT = {"png": ".png", "jpg": ".jpg", "jpeg": ".jpg", "webp": ".webp"}
FORMAT_TO_PIL = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "webp": "WEBP"}
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# PNG 保留的视觉与布局相关辅助块（确保色彩、透明通道、Android .9.png 完整不变）
PNG_KEEP_ANCILLARY = {
    b"tRNS",
    b"gAMA",
    b"cHRM",
    b"sRGB",
    b"iCCP",
    b"sBIT",
    b"bKGD",
    b"pHYs",
    b"npTc",
    b"npOl",
    b"npLb",
}

# 对标 TinyPNG 级别压缩的预设档位
PRESETS: dict[str, dict] = {
    "tiny": {
        "png_quantize": True,
        "png_min_q": 65,
        "png_max_q": 85,
        "png_speed": 1,
        "oxipng_level": "4",
        "jpg_quality": 80,
        "webp_quality": 78,
        "webp_pass": 10,
        "lossless": False,
    },
    "extreme": {
        "png_quantize": True,
        "png_min_q": 45,
        "png_max_q": 75,
        "png_speed": 1,
        "oxipng_level": "max",
        "jpg_quality": 72,
        "webp_quality": 68,
        "webp_pass": 10,
        "lossless": False,
    },
    "balanced": {
        "png_quantize": True,
        "png_min_q": 75,
        "png_max_q": 92,
        "png_speed": 1,
        "oxipng_level": "3",
        "jpg_quality": 86,
        "webp_quality": 85,
        "webp_pass": 6,
        "lossless": False,
    },
    "lossless": {
        "png_quantize": False,
        "png_min_q": 90,
        "png_max_q": 100,
        "png_speed": 1,
        "oxipng_level": "4",
        "jpg_quality": 95,
        "webp_quality": 100,
        "webp_pass": 6,
        "lossless": True,
    },
}


@dataclasses.dataclass
class EnginePaths:
    pngquant: Optional[str] = None
    oxipng: Optional[str] = None
    mozjpeg_cjpeg: Optional[str] = None
    jpegtran: Optional[str] = None
    cwebp: Optional[str] = None


@dataclasses.dataclass
class FileRecord:
    source: str
    output: str
    status: str  # modified | skipped | failed | dry_run
    reason: str = ""
    engine: str = ""
    backup: Optional[str] = None
    replaced_existing_backup: Optional[str] = None
    removed_source: bool = False
    orig_format: str = ""
    new_format: str = ""
    orig_size: int = 0
    new_size: int = 0
    orig_md5: str = ""
    new_md5: str = ""
    orig_sha256: str = ""
    new_sha256: str = ""
    pixel_identical: Optional[bool] = None
    notes: list[str] = dataclasses.field(default_factory=list)


def _find_binary(name: str, extra_candidates: list[str]) -> Optional[str]:
    for cand in extra_candidates:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which(name)


def _is_mozjpeg_cjpeg(path: str) -> bool:
    try:
        proc = subprocess.run([path, "-help"], capture_output=True, text=True, check=False, timeout=5)
        help_text = (proc.stdout or "") + (proc.stderr or "")
        return "-quant-table" in help_text
    except Exception:
        return False


def discover_engines() -> EnginePaths:
    pngquant = _find_binary("pngquant", ["/opt/homebrew/bin/pngquant", "/usr/local/bin/pngquant"])
    oxipng = _find_binary("oxipng", ["/opt/homebrew/bin/oxipng", "/usr/local/bin/oxipng"])
    cwebp = _find_binary("cwebp", ["/opt/homebrew/bin/cwebp", "/usr/local/bin/cwebp"])
    jpegtran = _find_binary(
        "jpegtran",
        [
            "/opt/homebrew/opt/mozjpeg/bin/jpegtran",
            "/usr/local/opt/mozjpeg/bin/jpegtran",
            "/opt/homebrew/bin/jpegtran",
            "/usr/local/bin/jpegtran",
        ],
    )

    mozjpeg_cjpeg: Optional[str] = None
    cjpeg_candidates = [
        "/opt/homebrew/opt/mozjpeg/bin/cjpeg",
        "/usr/local/opt/mozjpeg/bin/cjpeg",
    ]
    which_cjpeg = shutil.which("cjpeg")
    if which_cjpeg and which_cjpeg not in cjpeg_candidates:
        cjpeg_candidates.append(which_cjpeg)
    for cand in cjpeg_candidates:
        if os.path.isfile(cand) and os.access(cand, os.X_OK) and _is_mozjpeg_cjpeg(cand):
            mozjpeg_cjpeg = cand
            break

    return EnginePaths(
        pngquant=pngquant,
        oxipng=oxipng,
        mozjpeg_cjpeg=mozjpeg_cjpeg,
        jpegtran=jpegtran,
        cwebp=cwebp,
    )


def hash_bytes(data: bytes) -> tuple[str, str]:
    return hashlib.md5(data).hexdigest(), hashlib.sha256(data).hexdigest()


def format_size(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    val = float(num)
    for unit in ("KB", "MB", "GB"):
        val /= 1024.0
        if val < 1024.0 or unit == "GB":
            return f"{val:.2f} {unit}"
    return f"{num} B"


def is_ninepatch(path: Path) -> bool:
    return path.name.lower().endswith(".9.png")


def detect_format(data: bytes, path: Path) -> str:
    if data.startswith(PNG_SIGNATURE):
        return "png"
    if data.startswith(b"\xff\xd8"):
        return "jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    ext = path.suffix.lower()
    if ext == ".png":
        return "png"
    if ext in (".jpg", ".jpeg"):
        return "jpg"
    if ext == ".webp":
        return "webp"
    return "unknown"


def parse_hex_color(color_str: str) -> tuple[int, int, int]:
    value = color_str.strip().lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    if len(value) != 6:
        raise ValueError(f"无效的颜色值: {color_str}（示例：#FFFFFF）")
    return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))


def parse_png_quality_range(raw: str) -> tuple[int, int]:
    parts = raw.split("-")
    if len(parts) != 2:
        raise ValueError(f"--png-quality 必须为 MIN-MAX 格式（例如 65-85），收到: {raw}")
    lo, hi = int(parts[0].strip()), int(parts[1].strip())
    if not (0 <= lo <= hi <= 100):
        raise ValueError(f"--png-quality 范围无效: {raw}（需满足 0 <= MIN <= MAX <= 100）")
    return lo, hi


def has_alpha(img: Image.Image) -> bool:
    if img.mode in ("RGBA", "LA", "PA"):
        return True
    if img.mode == "P" and "transparency" in img.info:
        return True
    return False


def get_exif_orientation(img: Image.Image) -> int:
    try:
        exif = img.getexif()
        return int(exif.get(274, 1)) if exif else 1
    except Exception:
        return 1


def is_animated_image(img: Image.Image) -> bool:
    return bool(getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1)


def images_pixel_identical(orig_bytes: bytes, new_bytes: bytes) -> bool:
    with Image.open(io.BytesIO(orig_bytes)) as img1, Image.open(io.BytesIO(new_bytes)) as img2:
        im1 = ImageOps.exif_transpose(img1).convert("RGBA")
        im2 = ImageOps.exif_transpose(img2).convert("RGBA")
        if im1.size != im2.size:
            return False
        diff = ImageChops.difference(im1, im2)
        return diff.getbbox() is None


def verify_decodable(data: bytes, expected_format: str) -> None:
    with Image.open(io.BytesIO(data)) as img:
        img.load()
        actual = (img.format or "").upper()
        expected = FORMAT_TO_PIL[expected_format]
        if actual != expected:
            raise ValueError(f"校验失败：期望格式 {expected}，实际解码为 {actual}")


# ---------------------------------------------------------------------------
# PNG / JPEG / WebP 容器级操作（去元数据 + 视觉无损哈希混淆 + ICC/9patch 保留）
# ---------------------------------------------------------------------------

def build_png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    length = struct.pack(">I", len(payload))
    crc = struct.pack(">I", zlib.crc32(chunk_type + payload) & 0xFFFFFFFF)
    return length + chunk_type + payload + crc


def parse_png_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("不是有效的 PNG 文件")
    pos = 8
    chunks: list[tuple[bytes, bytes]] = []
    total = len(data)
    while pos + 12 <= total:
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        cdata_start = pos + 8
        cdata_end = cdata_start + length
        crc_end = cdata_end + 4
        if crc_end > total:
            raise ValueError("PNG 数据块截断损坏")
        chunks.append((ctype, data[cdata_start:cdata_end]))
        pos = crc_end
        if ctype == b"IEND":
            break
    if not chunks or chunks[-1][0] != b"IEND":
        raise ValueError("PNG 缺少 IEND 结束块")
    return chunks


def inject_png_chunks_before_idat(png_bytes: bytes, extra_chunks: list[tuple[bytes, bytes]]) -> bytes:
    """将指定块（如 iCCP、npTc/npOl/npLb）安全插入到首个 PLTE/IDAT 之前（跳过已存在的同类块）。"""
    if not extra_chunks:
        return png_bytes
    chunks = parse_png_chunks(png_bytes)
    existing_types = {c for c, _ in chunks}
    to_insert = [(ct, cd) for ct, cd in extra_chunks if ct not in existing_types]
    if not to_insert:
        return png_bytes

    out = bytearray(PNG_SIGNATURE)
    inserted = False
    for ctype, cdata in chunks:
        if not inserted and ctype in (b"PLTE", b"IDAT"):
            for ect, ecd in to_insert:
                out.extend(build_png_chunk(ect, ecd))
            inserted = True
        out.extend(build_png_chunk(ctype, cdata))
    return bytes(out)


def extract_png_chunks_by_type(png_bytes: bytes, types: set[bytes]) -> list[tuple[bytes, bytes]]:
    if not png_bytes.startswith(PNG_SIGNATURE):
        return []
    return [(ct, cd) for ct, cd in parse_png_chunks(png_bytes) if ct in types]


def build_png_iccp_chunk(icc_profile: bytes) -> tuple[bytes, bytes]:
    compressed = zlib.compress(icc_profile, level=9)
    return b"iCCP", b"ICC Profile\x00\x00" + compressed


def obfuscate_png_bytes(
    data: bytes,
    *,
    strip_meta: bool = True,
    strip_icc: bool = False,
    obfuscate: bool = True,
) -> bytes:
    chunks = parse_png_chunks(data)
    out = bytearray(PNG_SIGNATURE)
    keep_ancillary = set(PNG_KEEP_ANCILLARY)
    if strip_icc:
        keep_ancillary.discard(b"iCCP")

    for ctype, cdata in chunks:
        if ctype == b"IEND":
            if obfuscate:
                # 在 IEND 前插入标准合规 tEXt 辅助块，所有解码器与 AAPT2 均合法接受且不影响像素
                token = secrets.token_hex(random.randint(12, 24)).encode("ascii")
                out.extend(build_png_chunk(b"tEXt", b"id\x00" + token))
            out.extend(build_png_chunk(ctype, cdata))
            continue

        is_critical = 65 <= ctype[0] <= 90  # 首字母大写为关键块
        if is_critical:
            out.extend(build_png_chunk(ctype, cdata))
        elif not strip_meta:
            if not (strip_icc and ctype == b"iCCP"):
                out.extend(build_png_chunk(ctype, cdata))
        elif ctype in keep_ancillary:
            out.extend(build_png_chunk(ctype, cdata))

    return bytes(out)


def inject_jpeg_icc(jpeg_bytes: bytes, icc_profile: Optional[bytes]) -> bytes:
    """将 ICC 色彩配置按标准 APP2 (ICC_PROFILE) 分片写入 JPEG 的 SOI 之后。"""
    if not icc_profile or not jpeg_bytes.startswith(b"\xff\xd8"):
        return jpeg_bytes
    max_chunk = 65533 - 14  # APP2 最大负载减去 'ICC_PROFILE\x00' (12B) + seq(1B) + total(1B)
    parts = [icc_profile[i : i + max_chunk] for i in range(0, len(icc_profile), max_chunk)]
    total = len(parts)
    if total > 255:
        return jpeg_bytes

    icc_segments = bytearray()
    for idx, part in enumerate(parts, start=1):
        payload = b"ICC_PROFILE\x00" + bytes([idx, total]) + part
        icc_segments.extend(b"\xff\xe2")
        icc_segments.extend(struct.pack(">H", len(payload) + 2))
        icc_segments.extend(payload)

    # 插入在 SOI（或紧随其后的 APP0）之后
    pos = 2
    if pos + 4 <= len(jpeg_bytes) and jpeg_bytes[pos : pos + 2] == b"\xff\xe0":
        app0_len = struct.unpack(">H", jpeg_bytes[pos + 2 : pos + 4])[0]
        pos += 2 + app0_len
    return jpeg_bytes[:pos] + bytes(icc_segments) + jpeg_bytes[pos:]


def run_jpegtran_lossless(
    data: bytes,
    *,
    jpegtran_bin: Optional[str],
    orientation: int = 1,
    optimize: bool = True,
    progressive: bool = False,
    strip_meta: bool = True,
) -> Optional[bytes]:
    if not jpegtran_bin:
        return None

    cmd = [jpegtran_bin]
    cmd.extend(["-copy", "none" if strip_meta else "all"])
    if optimize:
        cmd.append("-optimize")
    if progressive:
        cmd.append("-progressive")

    orient_args = {
        2: ["-flip", "horizontal"],
        3: ["-rotate", "180"],
        4: ["-flip", "vertical"],
        5: ["-transpose"],
        6: ["-rotate", "90"],
        7: ["-transverse"],
        8: ["-rotate", "270"],
    }
    if orientation in orient_args:
        cmd.extend(orient_args[orientation])

    proc = subprocess.run(cmd, input=data, capture_output=True, check=False)
    if proc.returncode == 0 and proc.stdout.startswith(b"\xff\xd8"):
        return proc.stdout
    return None


def obfuscate_jpeg_bytes(
    data: bytes,
    *,
    jpegtran_bin: Optional[str],
    strip_meta: bool = True,
    strip_icc: bool = False,
    obfuscate: bool = True,
    notes: Optional[list[str]] = None,
) -> bytes:
    if not data.startswith(b"\xff\xd8"):
        raise ValueError("不是有效的 JPEG 文件")

    with Image.open(io.BytesIO(data)) as img:
        orientation = get_exif_orientation(img)

    working = data
    keep_app1_for_orientation = False
    if strip_meta and orientation != 1:
        rotated = run_jpegtran_lossless(
            data, jpegtran_bin=jpegtran_bin, orientation=orientation, optimize=False, strip_meta=False
        )
        if rotated is not None:
            working = rotated
            if notes is not None:
                notes.append(f"已通过 jpegtran 无损校正 EXIF 方向 ({orientation})")
        else:
            keep_app1_for_orientation = True
            if notes is not None:
                notes.append(f"保留 APP1 以维持 EXIF 方向 ({orientation})，避免无损模式下画面旋转")

    out = bytearray(b"\xff\xd8")
    pos = 2
    total = len(working)
    saw_sos = False

    while pos < total:
        if working[pos] != 0xFF:
            raise ValueError("JPEG 标记同步异常")
        while pos < total and working[pos] == 0xFF:
            pos += 1
        if pos >= total:
            break

        marker = working[pos]
        pos += 1

        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            out.extend(bytes([0xFF, marker]))
            if marker == 0xD9:
                break
            continue

        if marker == 0xDA:
            if obfuscate:
                token = secrets.token_hex(random.randint(12, 24)).encode("ascii")
                out.extend(b"\xff\xfe")
                out.extend(struct.pack(">H", len(token) + 2))
                out.extend(token)
            out.extend(b"\xff\xda")
            out.extend(working[pos:])
            saw_sos = True
            break

        if pos + 2 > total:
            raise ValueError("JPEG 段长度字段截断")
        seg_len = struct.unpack(">H", working[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > total:
            raise ValueError("JPEG 段内容越界")
        seg_payload = working[pos + 2 : pos + seg_len]
        pos += seg_len

        drop = False
        if strip_meta:
            if marker == 0xFE:
                drop = True
            elif marker == 0xE1:
                drop = not keep_app1_for_orientation
            elif marker == 0xE2:
                if strip_icc and seg_payload.startswith(b"ICC_PROFILE\x00"):
                    drop = True
            elif marker in (0xE0, 0xEE):
                drop = False
            elif 0xE3 <= marker <= 0xEF:
                drop = True
        elif strip_icc and marker == 0xE2 and seg_payload.startswith(b"ICC_PROFILE\x00"):
            drop = True

        if not drop:
            out.extend(bytes([0xFF, marker]))
            out.extend(struct.pack(">H", seg_len))
            out.extend(seg_payload)

    if not saw_sos:
        raise ValueError("JPEG 未找到 SOS 图像数据段")

    return bytes(out)


def build_riff_chunk(fourcc: bytes, payload: bytes) -> bytes:
    chunk = fourcc + struct.pack("<I", len(payload)) + payload
    if len(payload) % 2 == 1:
        chunk += b"\x00"
    return chunk


def parse_webp_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ValueError("不是有效的 WebP 文件")
    chunks: list[tuple[bytes, bytes]] = []
    pos = 12
    total = len(data)
    while pos + 8 <= total:
        fourcc = data[pos : pos + 4]
        size = struct.unpack("<I", data[pos + 4 : pos + 8])[0]
        start = pos + 8
        end = start + size
        if end > total:
            raise ValueError(f"WebP 数据块 {fourcc!r} 越界")
        chunks.append((fourcc, data[start:end]))
        pos = end + (size % 2)
    return chunks


def obfuscate_webp_bytes(
    data: bytes,
    *,
    strip_meta: bool = True,
    strip_icc: bool = False,
    obfuscate: bool = True,
) -> bytes:
    chunks = parse_webp_chunks(data)
    with Image.open(io.BytesIO(data)) as img:
        width, height = img.size
        img_has_alpha = has_alpha(img)

    iccp_chunks: list[bytes] = []
    anim_chunks: list[bytes] = []
    alph_chunks: list[bytes] = []
    image_chunks: list[tuple[bytes, bytes]] = []
    other_meta_chunks: list[tuple[bytes, bytes]] = []

    for fourcc, payload in chunks:
        if fourcc == b"VP8X":
            continue
        elif fourcc == b"ICCP":
            if not strip_icc:
                iccp_chunks.append(payload)
        elif fourcc == b"ANIM":
            anim_chunks.append(payload)
        elif fourcc == b"ALPH":
            alph_chunks.append(payload)
        elif fourcc in (b"VP8 ", b"VP8L", b"ANMF"):
            image_chunks.append((fourcc, payload))
        elif fourcc in (b"EXIF", b"XMP "):
            if not strip_meta:
                other_meta_chunks.append((fourcc, payload))
        else:
            if not strip_meta:
                other_meta_chunks.append((fourcc, payload))

    if not image_chunks:
        raise ValueError("WebP 缺少图像帧数据块")

    xmp_payload: Optional[bytes] = None
    if obfuscate:
        token = secrets.token_hex(random.randint(12, 24))
        xmp_payload = (
            f'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            f'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            f'<rdf:Description rdf:about="" id="{token}"/>'
            f"</rdf:RDF></x:xmpmeta>"
        ).encode("utf-8")
        other_meta_chunks = [(c, p) for c, p in other_meta_chunks if c != b"XMP "]

    has_exif = any(c == b"EXIF" for c, _ in other_meta_chunks)
    has_xmp = xmp_payload is not None or any(c == b"XMP " for c, _ in other_meta_chunks)
    has_iccp = bool(iccp_chunks)
    has_anim = bool(anim_chunks)
    has_alph = bool(alph_chunks) or img_has_alpha

    need_vp8x = has_iccp or has_anim or bool(alph_chunks) or has_exif or has_xmp or bool(other_meta_chunks)

    body = bytearray(b"WEBP")
    if need_vp8x:
        flags = 0
        if has_iccp:
            flags |= 0x20
        if has_alph:
            flags |= 0x10
        if has_exif:
            flags |= 0x08
        if has_xmp:
            flags |= 0x04
        if has_anim:
            flags |= 0x02
        w_minus_1 = (width - 1).to_bytes(3, "little")
        h_minus_1 = (height - 1).to_bytes(3, "little")
        vp8x_payload = struct.pack("<I", flags) + w_minus_1 + h_minus_1
        body.extend(build_riff_chunk(b"VP8X", vp8x_payload))

    for payload in iccp_chunks:
        body.extend(build_riff_chunk(b"ICCP", payload))
    for payload in anim_chunks:
        body.extend(build_riff_chunk(b"ANIM", payload))
    for payload in alph_chunks:
        body.extend(build_riff_chunk(b"ALPH", payload))
    for fourcc, payload in image_chunks:
        body.extend(build_riff_chunk(fourcc, payload))
    for fourcc, payload in other_meta_chunks:
        body.extend(build_riff_chunk(fourcc, payload))
    if xmp_payload is not None:
        body.extend(build_riff_chunk(b"XMP ", xmp_payload))

    return b"RIFF" + struct.pack("<I", len(body)) + bytes(body)


def apply_byte_obfuscation(
    data: bytes,
    fmt: str,
    *,
    jpegtran_bin: Optional[str],
    strip_meta: bool,
    strip_icc: bool,
    obfuscate: bool,
    notes: Optional[list[str]] = None,
) -> bytes:
    if fmt == "png":
        return obfuscate_png_bytes(data, strip_meta=strip_meta, strip_icc=strip_icc, obfuscate=obfuscate)
    if fmt == "jpg":
        return obfuscate_jpeg_bytes(
            data,
            jpegtran_bin=jpegtran_bin,
            strip_meta=strip_meta,
            strip_icc=strip_icc,
            obfuscate=obfuscate,
            notes=notes,
        )
    if fmt == "webp":
        return obfuscate_webp_bytes(data, strip_meta=strip_meta, strip_icc=strip_icc, obfuscate=obfuscate)
    raise ValueError(f"不支持的格式: {fmt}")


# ---------------------------------------------------------------------------
# 极限有损 / 无损压缩与转格式引擎（pngquant + oxipng / MozJPEG / cwebp / Pillow）
# ---------------------------------------------------------------------------

def run_oxipng(png_bytes: bytes, *, oxipng_bin: str, opt_level: str, strip_icc: bool) -> Optional[bytes]:
    with tempfile.TemporaryDirectory(prefix="imgproc_oxi_") as td:
        in_path = Path(td) / "in.png"
        out_path = Path(td) / "out.png"
        in_path.write_bytes(png_bytes)
        strip_mode = "all" if strip_icc else "safe"
        cmd = [oxipng_bin, "-o", opt_level, "--strip", strip_mode, "--quiet", str(in_path), "--out", str(out_path)]
        proc = subprocess.run(cmd, capture_output=True, check=False)
        if proc.returncode == 0 and out_path.exists():
            return out_path.read_bytes()
    return None


def run_pngquant(
    png_bytes: bytes,
    *,
    pngquant_bin: str,
    min_q: int,
    max_q: int,
    speed: int,
    colors: int,
) -> tuple[Optional[bytes], Optional[str]]:
    cmd = [
        pngquant_bin,
        f"--quality={min_q}-{max_q}",
        "--speed",
        str(speed),
        "--strip",
        "--force",
    ]
    if colors < 256:
        cmd.append(str(colors))
    cmd.append("-")

    proc = subprocess.run(cmd, input=png_bytes, capture_output=True, check=False)
    if proc.returncode == 0 and proc.stdout.startswith(PNG_SIGNATURE):
        return proc.stdout, None
    if proc.returncode in (98, 99):
        return None, f"pngquant 无法在不低于质量 {min_q} 下进一步缩小，已自动回退无损优化"
    err = proc.stderr.decode("utf-8", errors="replace").strip()
    return None, f"pngquant 执行跳过 ({proc.returncode}): {err}"


def run_mozjpeg(rgb_img: Image.Image, *, cjpeg_bin: str, quality: int) -> Optional[bytes]:
    ppm_buf = io.BytesIO()
    rgb_img.save(ppm_buf, format="PPM")
    cmd = [
        cjpeg_bin,
        "-quality",
        str(quality),
        "-optimize",
        "-progressive",
        "-quant-table",
        "3",
    ]
    if quality >= 95:
        cmd.extend(["-sample", "1x1"])
    proc = subprocess.run(cmd, input=ppm_buf.getvalue(), capture_output=True, check=False)
    if proc.returncode == 0 and proc.stdout.startswith(b"\xff\xd8"):
        return proc.stdout
    return None


def run_cwebp(
    img: Image.Image,
    *,
    cwebp_bin: str,
    quality: int,
    lossless: bool,
    passes: int,
    icc_profile: Optional[bytes],
    strip_icc: bool,
) -> Optional[bytes]:
    with tempfile.TemporaryDirectory(prefix="imgproc_webp_") as td:
        in_png = Path(td) / "in.png"
        out_webp = Path(td) / "out.webp"
        save_kw: dict = {"format": "PNG", "compress_level": 1}
        if icc_profile and not strip_icc:
            save_kw["icc_profile"] = icc_profile
        img.save(in_png, **save_kw)

        cmd = [cwebp_bin, "-quiet", "-mt", "-m", "6"]
        if lossless:
            cmd.extend(["-lossless", "-z", "9"])
        else:
            cmd.extend(["-q", str(quality), "-af", "-pass", str(passes), "-sharp_yuv"])
        cmd.extend(["-metadata", "none" if strip_icc else "icc"])
        cmd.extend([str(in_png), "-o", str(out_webp)])

        proc = subprocess.run(cmd, capture_output=True, check=False)
        if proc.returncode == 0 and out_webp.exists():
            return out_webp.read_bytes()
    return None


def encode_image(
    orig_bytes: bytes,
    *,
    orig_format: str,
    target_format: str,
    engines: EnginePaths,
    engine_mode: str,  # auto | native | pillow
    jpg_quality: int,
    webp_quality: int,
    webp_pass: int,
    lossless: bool,
    png_quantize: bool,
    png_min_q: int,
    png_max_q: int,
    png_speed: int,
    png_colors: int,
    oxipng_level: str,
    strip_meta: bool,
    strip_icc: bool,
    bg_color: tuple[int, int, int],
    max_width: Optional[int],
    max_height: Optional[int],
    notes: list[str],
) -> tuple[bytes, str]:
    use_native = engine_mode != "pillow"

    # JPG 纯无损优化快速路径
    if (
        orig_format == "jpg"
        and target_format == "jpg"
        and lossless
        and max_width is None
        and max_height is None
    ):
        with Image.open(io.BytesIO(orig_bytes)) as img:
            orientation = get_exif_orientation(img)
            icc_profile = None if strip_icc else img.info.get("icc_profile")
        if use_native and engines.jpegtran:
            optimized = run_jpegtran_lossless(
                orig_bytes,
                jpegtran_bin=engines.jpegtran,
                orientation=orientation,
                optimize=True,
                progressive=True,
                strip_meta=strip_meta,
            )
            if optimized is not None:
                if icc_profile and strip_meta:
                    optimized = inject_jpeg_icc(optimized, icc_profile)
                notes.append("JPG 无损哈夫曼+渐进式优化")
                return optimized, "jpegtran"
        notes.append("JPG 保持原编码仅处理元数据")
        return (
            obfuscate_jpeg_bytes(
                orig_bytes,
                jpegtran_bin=engines.jpegtran,
                strip_meta=strip_meta,
                strip_icc=strip_icc,
                obfuscate=False,
                notes=notes,
            ),
            "pillow",
        )

    # 解码、EXIF 方向校正与可选缩放
    with Image.open(io.BytesIO(orig_bytes)) as raw_img:
        icc_profile = None if strip_icc else raw_img.info.get("icc_profile")
        orientation = get_exif_orientation(raw_img)
        img = ImageOps.exif_transpose(raw_img) if orientation != 1 else raw_img.copy()
        if orientation != 1:
            notes.append(f"已自动校正 EXIF 方向 ({orientation})")

        resized = False
        if max_width or max_height:
            target_w = max_width or img.width
            target_h = max_height or img.height
            if img.width > target_w or img.height > target_h:
                old_size = img.size
                img.thumbnail((target_w, target_h), Image.Resampling.LANCZOS)
                resized = True
                notes.append(f"尺寸缩放 {old_size[0]}x{old_size[1]} -> {img.size[0]}x{img.size[1]}")

        # --- 目标格式：JPG ---
        if target_format == "jpg":
            if has_alpha(img):
                rgba = img.convert("RGBA")
                background = Image.new("RGB", rgba.size, bg_color)
                background.paste(rgba, mask=rgba.getchannel("A"))
                img = background
                notes.append(f"透明通道已按底色 #{bg_color[0]:02X}{bg_color[1]:02X}{bg_color[2]:02X} 合成")
            elif img.mode != "RGB":
                img = img.convert("RGB")

            if use_native and engines.mozjpeg_cjpeg:
                moz_out = run_mozjpeg(img, cjpeg_bin=engines.mozjpeg_cjpeg, quality=jpg_quality)
                if moz_out is not None:
                    if icc_profile:
                        moz_out = inject_jpeg_icc(moz_out, icc_profile)
                    return moz_out, f"mozjpeg(q={jpg_quality})"

            buf = io.BytesIO()
            save_kwargs: dict = {
                "format": "JPEG",
                "quality": jpg_quality,
                "optimize": True,
                "progressive": True,
                "subsampling": 0 if jpg_quality >= 95 else "4:2:0",
            }
            if icc_profile:
                save_kwargs["icc_profile"] = icc_profile
            img.save(buf, **save_kwargs)
            return buf.getvalue(), f"pillow(q={jpg_quality})"

        # --- 目标格式：WebP ---
        if target_format == "webp":
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA" if has_alpha(img) else "RGB")

            if use_native and engines.cwebp:
                cwebp_out = run_cwebp(
                    img,
                    cwebp_bin=engines.cwebp,
                    quality=webp_quality,
                    lossless=lossless,
                    passes=webp_pass,
                    icc_profile=icc_profile,
                    strip_icc=strip_icc,
                )
                if cwebp_out is not None:
                    label = "cwebp(lossless)" if lossless else f"cwebp(q={webp_quality})"
                    return cwebp_out, label

            buf = io.BytesIO()
            save_kwargs = {
                "format": "WEBP",
                "lossless": lossless,
                "quality": 100 if lossless else webp_quality,
                "method": 6,
            }
            if icc_profile:
                save_kwargs["icc_profile"] = icc_profile
            img.save(buf, **save_kwargs)
            label = "pillow(lossless)" if lossless else f"pillow(q={webp_quality})"
            return buf.getvalue(), label

        # --- 目标格式：PNG ---
        if target_format == "png":
            ninepatch_chunks: list[tuple[bytes, bytes]] = []
            orig_iccp_chunks: list[tuple[bytes, bytes]] = []
            if orig_format == "png" and not resized:
                ninepatch_chunks = extract_png_chunks_by_type(orig_bytes, {b"npTc", b"npOl", b"npLb"})
                if not strip_icc:
                    orig_iccp_chunks = extract_png_chunks_by_type(orig_bytes, {b"iCCP"})

            # 准备供原生 PNG 引擎使用的基础 PNG 字节
            if orig_format == "png" and not resized and orientation == 1:
                base_png = orig_bytes
            else:
                if img.mode not in ("RGB", "RGBA", "L", "LA", "P"):
                    img = img.convert("RGBA" if has_alpha(img) else "RGB")
                tmp_buf = io.BytesIO()
                save_kw = {"format": "PNG", "compress_level": 1}
                if icc_profile:
                    save_kw["icc_profile"] = icc_profile
                img.save(tmp_buf, **save_kw)
                base_png = tmp_buf.getvalue()

            used_parts: list[str] = []
            working_png = base_png

            if png_quantize and not lossless:
                if use_native and engines.pngquant:
                    quant_out, warn = run_pngquant(
                        working_png,
                        pngquant_bin=engines.pngquant,
                        min_q=png_min_q,
                        max_q=png_max_q,
                        speed=png_speed,
                        colors=png_colors,
                    )
                    if quant_out is not None:
                        working_png = quant_out
                        used_parts.append(f"pngquant({png_min_q}-{png_max_q})")
                    elif warn:
                        notes.append(warn)
                else:
                    quant_src = img.convert("RGBA") if has_alpha(img) else img.convert("RGB")
                    q_img = quant_src.quantize(colors=png_colors, method=Image.Quantize.FASTOCTREE)
                    q_buf = io.BytesIO()
                    q_kw: dict = {"format": "PNG", "optimize": True, "compress_level": 9}
                    if icc_profile:
                        q_kw["icc_profile"] = icc_profile
                    q_img.save(q_buf, **q_kw)
                    working_png = q_buf.getvalue()
                    used_parts.append(f"pillow-quant({png_colors}c)")

            if use_native and engines.oxipng:
                oxi_out = run_oxipng(
                    working_png,
                    oxipng_bin=engines.oxipng,
                    opt_level=oxipng_level,
                    strip_icc=strip_icc,
                )
                if oxi_out is not None:
                    working_png = oxi_out
                    used_parts.append(f"oxipng(o={oxipng_level})")
            elif not used_parts:
                # 纯 Pillow 无损压包回退
                if img.mode not in ("RGB", "RGBA", "L", "LA", "P"):
                    img = img.convert("RGBA" if has_alpha(img) else "RGB")
                p_buf = io.BytesIO()
                p_kw = {"format": "PNG", "optimize": True, "compress_level": 9}
                if icc_profile:
                    p_kw["icc_profile"] = icc_profile
                img.save(p_buf, **p_kw)
                working_png = p_buf.getvalue()
                used_parts.append("pillow(lossless)")

            # 补回 ICC（防止 pngquant --strip 导致 Display P3 偏色）与 Android .9.png 块
            restore_chunks: list[tuple[bytes, bytes]] = []
            if not strip_icc:
                if orig_iccp_chunks:
                    restore_chunks.extend(orig_iccp_chunks)
                elif icc_profile:
                    restore_chunks.append(build_png_iccp_chunk(icc_profile))
            if ninepatch_chunks:
                restore_chunks.extend(ninepatch_chunks)
            if restore_chunks:
                working_png = inject_png_chunks_before_idat(working_png, restore_chunks)

            return working_png, "+".join(used_parts)

        raise ValueError(f"不支持的目标格式: {target_format}")


# ---------------------------------------------------------------------------
# 文件收集、备份、原子写入与回滚
# ---------------------------------------------------------------------------

def collect_files(
    inputs: list[str],
    *,
    recursive: bool,
    allowed_exts: set[str],
) -> tuple[list[Path], Path]:
    files: list[Path] = []
    resolved_inputs = [Path(p).expanduser().resolve() for p in inputs]
    for p in resolved_inputs:
        if not p.exists():
            raise FileNotFoundError(f"路径不存在: {p}")
        if p.is_file():
            if p.suffix.lower() in allowed_exts:
                files.append(p)
        elif p.is_dir():
            iterator: Iterable[Path] = p.rglob("*") if recursive else p.glob("*")
            for item in iterator:
                if item.is_file() and item.suffix.lower() in allowed_exts:
                    if any(part.startswith(".image_backup_") for part in item.parts):
                        continue
                    files.append(item.resolve())

    unique_files = sorted(set(files))
    if not resolved_inputs:
        base_root = Path.cwd().resolve()
    elif len(resolved_inputs) == 1:
        base_root = resolved_inputs[0] if resolved_inputs[0].is_dir() else resolved_inputs[0].parent
    else:
        common = os.path.commonpath([str(p if p.is_dir() else p.parent) for p in resolved_inputs])
        base_root = Path(common).resolve()
    return unique_files, base_root


def default_backup_dir(inputs: list[str], base_root: Path) -> Path:
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    if len(inputs) == 1:
        single = Path(inputs[0]).expanduser().resolve()
        if single.is_dir():
            return single.parent / f".image_backup_{single.name}_{stamp}"
        return single.parent / f".image_backup_{single.stem}_{stamp}"
    return base_root.parent / f".image_backup_{base_root.name}_{stamp}"


def atomic_write(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".imgproc_", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def copy_to_backup(src: Path, backup_root: Path, base_root: Path, subdir: str = "originals") -> Path:
    try:
        rel = src.relative_to(base_root)
    except ValueError:
        rel = Path(src.name)
    dest = backup_root / subdir / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        stem, suffix = dest.stem, dest.suffix
        idx = 1
        while dest.exists():
            dest = dest.with_name(f"{stem}_{idx}{suffix}")
            idx += 1
    shutil.copy2(src, dest)
    return dest


def parse_ext_filter(ext_arg: Optional[str]) -> set[str]:
    if not ext_arg:
        return set(SUPPORTED_EXTS)
    result: set[str] = set()
    for part in ext_arg.split(","):
        p = part.strip().lower()
        if not p:
            continue
        if not p.startswith("."):
            p = "." + p
        if p == ".jpg":
            result.update({".jpg", ".jpeg"})
        elif p in SUPPORTED_EXTS:
            result.add(p)
        else:
            raise ValueError(f"不支持的扩展名筛选: {part}（仅支持 png, jpg, jpeg, webp）")
    return result


# ---------------------------------------------------------------------------
# 子命令执行逻辑
# ---------------------------------------------------------------------------

def cmd_engines(args: argparse.Namespace) -> int:
    engines = discover_engines()
    data = dataclasses.asdict(engines)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print("本机极限压缩引擎状态：")
    labels = {
        "pngquant": "PNG 感知有损量化 (pngquant)",
        "oxipng": "PNG 极限无损压包 (oxipng)",
        "mozjpeg_cjpeg": "JPG 极限有损压缩 (MozJPEG cjpeg)",
        "jpegtran": "JPG 无损优化/旋转 (jpegtran)",
        "cwebp": "WebP 极限压缩 (cwebp)",
    }
    for k, label in labels.items():
        val = data[k]
        status = f"已就绪 ({val})" if val else "未安装（将回退 Pillow）"
        print(f"- {label}: {status}")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    allowed_exts = parse_ext_filter(args.ext)
    files, _ = collect_files(args.paths, recursive=args.recursive, allowed_exts=allowed_exts)
    results = []

    for path in files:
        raw = path.read_bytes()
        md5_val, sha256_val = hash_bytes(raw)
        fmt = detect_format(raw, path)
        entry: dict = {
            "path": str(path),
            "format": fmt,
            "size": len(raw),
            "size_human": format_size(len(raw)),
            "md5": md5_val,
            "sha256": sha256_val,
            "ninepatch": is_ninepatch(path),
        }
        try:
            with Image.open(io.BytesIO(raw)) as img:
                entry.update(
                    {
                        "width": img.width,
                        "height": img.height,
                        "mode": img.mode,
                        "has_alpha": has_alpha(img),
                        "animated": is_animated_image(img),
                        "orientation": get_exif_orientation(img),
                        "has_exif": bool(img.info.get("exif")),
                        "has_icc": bool(img.info.get("icc_profile")),
                    }
                )
        except Exception as exc:
            entry["error"] = str(exc)
        results.append(entry)

    if args.json:
        print(json.dumps({"count": len(results), "files": results}, ensure_ascii=False, indent=2))
        return 0

    if not results:
        print("未找到支持的 PNG / JPG / WebP 图片。")
        return 0

    total_size = sum(r["size"] for r in results)
    print(f"共检测到 {len(results)} 张图片，总大小 {format_size(total_size)}：\n")
    for r in results:
        flags = []
        if r.get("ninepatch"):
            flags.append(".9.png")
        if r.get("animated"):
            flags.append("动图")
        if r.get("has_alpha"):
            flags.append("透明")
        if r.get("has_exif"):
            flags.append(f"EXIF(dir={r.get('orientation', 1)})")
        if r.get("has_icc"):
            flags.append("ICC")
        flag_str = f" [{', '.join(flags)}]" if flags else ""
        dims = f"{r.get('width', '?')}x{r.get('height', '?')}"
        print(f"- {r['path']}")
        print(
            f"  格式={r['format'].upper()} 尺寸={dims} 模式={r.get('mode', '?')} "
            f"大小={r['size_human']} MD5={r['md5'][:12]}...{flag_str}"
        )
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    backup_dir = Path(args.backup_dir).expanduser().resolve()
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.exists():
        print(f"Error: 备份目录中未找到 manifest.json: {manifest_path}", file=sys.stderr)
        return 1

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    records = manifest.get("records", [])
    restored = 0
    errors = 0

    for rec in records:
        if rec.get("status") != "modified":
            continue
        src = Path(rec["source"])
        out = Path(rec["output"])
        bkp = Path(rec["backup"]) if rec.get("backup") else None
        replaced_bkp = (
            Path(rec["replaced_existing_backup"]) if rec.get("replaced_existing_backup") else None
        )
        try:
            if out != src:
                if replaced_bkp and replaced_bkp.exists():
                    out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(replaced_bkp, out)
                elif out.exists():
                    out.unlink()

            if bkp and bkp.exists():
                src.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bkp, src)
                restored += 1
        except Exception as exc:
            errors += 1
            print(f"[失败] 还原 {src} 出错: {exc}", file=sys.stderr)

    print(f"回滚完成：成功还原 {restored} 个文件，失败 {errors} 个。备份目录保留于: {backup_dir}")
    return 1 if errors else 0


def resolve_compression_settings(args: argparse.Namespace) -> dict:
    preset_name = "lossless" if args.lossless else args.preset
    cfg = dict(PRESETS[preset_name])

    if args.quality is not None:
        q = args.quality
        cfg["jpg_quality"] = q
        cfg["webp_quality"] = q
        cfg["png_max_q"] = q
        cfg["png_min_q"] = max(10, q - 20)

    if args.png_quality is not None:
        lo, hi = parse_png_quality_range(args.png_quality)
        cfg["png_min_q"] = lo
        cfg["png_max_q"] = hi

    if args.png_quantize is not None:
        cfg["png_quantize"] = args.png_quantize

    if cfg["lossless"]:
        cfg["png_quantize"] = False

    cfg["preset_name"] = preset_name
    return cfg


def execute_pipeline(
    args: argparse.Namespace,
    *,
    do_compress: bool,
    do_obfuscate: bool,
    target_format_arg: Optional[str],
    default_keep_smaller: bool,
) -> int:
    allowed_exts = parse_ext_filter(args.ext)
    bg_color = parse_hex_color(args.bg_color)
    cfg = resolve_compression_settings(args)
    engines = discover_engines()

    target_fmt_norm: Optional[str] = None
    if target_format_arg:
        tf = target_format_arg.strip().lower()
        if tf == "jpeg":
            tf = "jpg"
        if tf not in ("png", "jpg", "webp"):
            raise ValueError(f"不支持的目标格式: {target_format_arg}（仅支持 png / jpg / webp）")
        target_fmt_norm = tf

    files, base_root = collect_files(args.paths, recursive=args.recursive, allowed_exts=allowed_exts)
    if not files:
        if args.json:
            print(json.dumps({"summary": {"total": 0}, "records": []}, ensure_ascii=False, indent=2))
        else:
            print("未找到匹配的 PNG / JPG / WebP 图片。")
        return 0

    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else None
    in_place = out_dir is None
    use_backup = in_place and (not args.no_backup) and (not args.dry_run)
    backup_dir: Optional[Path] = None
    if use_backup:
        backup_dir = (
            Path(args.backup_dir).expanduser().resolve()
            if args.backup_dir
            else default_backup_dir(args.paths, base_root)
        )

    keep_smaller = default_keep_smaller if args.keep_smaller is None else args.keep_smaller
    if do_obfuscate or target_fmt_norm is not None:
        if args.keep_smaller is None:
            keep_smaller = False

    strip_meta = not args.keep_meta
    records: list[FileRecord] = []

    for src in files:
        raw = src.read_bytes()
        orig_md5, orig_sha256 = hash_bytes(raw)
        orig_fmt = detect_format(raw, src)
        dest_fmt = target_fmt_norm or orig_fmt

        if out_dir is not None:
            try:
                rel = src.relative_to(base_root)
            except ValueError:
                rel = Path(src.name)
            dest = (out_dir / rel).with_suffix(FORMAT_TO_EXT[dest_fmt] if target_fmt_norm else src.suffix)
        else:
            dest = src.with_suffix(FORMAT_TO_EXT[dest_fmt]) if target_fmt_norm and dest_fmt != orig_fmt else src

        rec = FileRecord(
            source=str(src),
            output=str(dest),
            status="skipped",
            orig_format=orig_fmt,
            new_format=dest_fmt,
            orig_size=len(raw),
            orig_md5=orig_md5,
            orig_sha256=orig_sha256,
        )

        if orig_fmt not in ("png", "jpg", "webp"):
            rec.reason = "无法识别的文件头格式"
            records.append(rec)
            continue

        if is_ninepatch(src):
            if not args.include_ninepatch:
                rec.reason = "默认跳过 Android .9.png（如需处理请加 --include-ninepatch）"
                records.append(rec)
                continue
            if dest_fmt != "png":
                rec.reason = "拒绝将 .9.png 转换为非 PNG 格式（会破坏 NinePatch 拉伸区）"
                records.append(rec)
                continue
            if args.max_width or args.max_height:
                rec.reason = "拒绝缩放 .9.png（会破坏 1px 拉伸标记边框）"
                records.append(rec)
                continue

        try:
            with Image.open(io.BytesIO(raw)) as probe:
                if is_animated_image(probe):
                    rec.reason = "默认跳过多帧动图，避免静态编码丢帧"
                    records.append(rec)
                    continue
        except Exception as exc:
            rec.status = "failed"
            rec.reason = f"原图无法解码: {exc}"
            records.append(rec)
            continue

        format_changed = dest_fmt != orig_fmt
        need_resize = bool(args.max_width or args.max_height)
        need_reencode = do_compress or format_changed or need_resize

        if args.dry_run:
            actions = []
            if format_changed:
                actions.append(f"转格式 {orig_fmt.upper()}->{dest_fmt.upper()}")
            if do_compress:
                actions.append(f"压缩(preset={cfg['preset_name']})")
            if do_obfuscate:
                actions.append("去元数据+改哈希")
            elif strip_meta:
                actions.append("去元数据")
            rec.status = "dry_run"
            rec.reason = " + ".join(actions) if actions else "无操作"
            records.append(rec)
            continue

        try:
            notes: list[str] = []
            used_engine = "byte-level"
            if need_reencode:
                processed, used_engine = encode_image(
                    raw,
                    orig_format=orig_fmt,
                    target_format=dest_fmt,
                    engines=engines,
                    engine_mode=args.engine,
                    jpg_quality=cfg["jpg_quality"],
                    webp_quality=cfg["webp_quality"],
                    webp_pass=cfg["webp_pass"],
                    lossless=cfg["lossless"],
                    png_quantize=cfg["png_quantize"],
                    png_min_q=cfg["png_min_q"],
                    png_max_q=cfg["png_max_q"],
                    png_speed=cfg["png_speed"],
                    png_colors=args.png_colors,
                    oxipng_level=cfg["oxipng_level"],
                    strip_meta=strip_meta,
                    strip_icc=args.strip_icc,
                    bg_color=bg_color,
                    max_width=args.max_width,
                    max_height=args.max_height,
                    notes=notes,
                )
                if do_obfuscate:
                    processed = apply_byte_obfuscation(
                        processed,
                        dest_fmt,
                        jpegtran_bin=engines.jpegtran,
                        strip_meta=strip_meta,
                        strip_icc=args.strip_icc,
                        obfuscate=True,
                        notes=notes,
                    )
                    used_engine += "+obfuscate"
            else:
                # 纯混淆 / 去元数据路径：纯字节级处理，零重编码，像素 100% 一致
                processed = apply_byte_obfuscation(
                    raw,
                    orig_fmt,
                    jpegtran_bin=engines.jpegtran,
                    strip_meta=strip_meta,
                    strip_icc=args.strip_icc,
                    obfuscate=do_obfuscate,
                    notes=notes,
                )

            verify_decodable(processed, dest_fmt)

            new_md5, new_sha256 = hash_bytes(processed)
            if do_obfuscate and new_md5 == orig_md5:
                processed = apply_byte_obfuscation(
                    processed,
                    dest_fmt,
                    jpegtran_bin=engines.jpegtran,
                    strip_meta=strip_meta,
                    strip_icc=args.strip_icc,
                    obfuscate=True,
                    notes=notes,
                )
                verify_decodable(processed, dest_fmt)
                new_md5, new_sha256 = hash_bytes(processed)

            if args.verify_pixels:
                identical = images_pixel_identical(raw, processed)
                rec.pixel_identical = identical
                if not identical:
                    rec.status = "failed"
                    rec.reason = "像素一致性校验未通过（已中止写入以保护原图）"
                    records.append(rec)
                    continue

            if keep_smaller and len(processed) >= len(raw) and dest == src:
                rec.status = "skipped"
                rec.engine = used_engine
                rec.new_size = len(raw)
                rec.new_md5 = orig_md5
                rec.new_sha256 = orig_sha256
                rec.reason = (
                    f"处理后体积未减小 ({format_size(len(raw))} -> {format_size(len(processed))})，已保留原图"
                )
                records.append(rec)
                continue

            if backup_dir is not None:
                bkp_path = copy_to_backup(src, backup_dir, base_root, subdir="originals")
                rec.backup = str(bkp_path)
                if dest != src and dest.exists():
                    replaced_bkp = copy_to_backup(dest, backup_dir, base_root, subdir="replaced_targets")
                    rec.replaced_existing_backup = str(replaced_bkp)

            atomic_write(dest, processed)

            if in_place and dest != src and not args.keep_source:
                src.unlink()
                rec.removed_source = True

            rec.status = "modified"
            rec.engine = used_engine
            rec.new_size = len(processed)
            rec.new_md5 = new_md5
            rec.new_sha256 = new_sha256
            rec.notes = notes
            records.append(rec)

        except Exception as exc:
            rec.status = "failed"
            rec.reason = str(exc)
            records.append(rec)

    modified = [r for r in records if r.status == "modified"]
    skipped = [r for r in records if r.status == "skipped"]
    failed = [r for r in records if r.status == "failed"]
    dry_runs = [r for r in records if r.status == "dry_run"]

    actual_backup_dir: Optional[str] = None
    if backup_dir is not None and modified:
        backup_dir.mkdir(parents=True, exist_ok=True)
        manifest_data = {
            "created_at": dt.datetime.now().isoformat(timespec="seconds"),
            "command": args.command,
            "preset": cfg["preset_name"] if do_compress else None,
            "base_root": str(base_root),
            "records": [dataclasses.asdict(r) for r in records],
        }
        (backup_dir / "manifest.json").write_text(
            json.dumps(manifest_data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        actual_backup_dir = str(backup_dir)

    orig_total = sum(r.orig_size for r in modified)
    new_total = sum(r.new_size for r in modified)
    saved_bytes = orig_total - new_total
    saved_pct = (saved_bytes / orig_total * 100.0) if orig_total > 0 else 0.0

    summary = {
        "command": args.command,
        "preset": cfg["preset_name"] if do_compress else "byte-level",
        "dry_run": args.dry_run,
        "total": len(records),
        "modified": len(modified),
        "skipped": len(skipped),
        "failed": len(failed),
        "orig_total_bytes": orig_total,
        "new_total_bytes": new_total,
        "saved_bytes": saved_bytes,
        "saved_percent": round(saved_pct, 2),
        "backup_dir": actual_backup_dir,
        "out_dir": str(out_dir) if out_dir else None,
    }

    if args.json:
        print(
            json.dumps(
                {"summary": summary, "records": [dataclasses.asdict(r) for r in records]},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print_human_report(summary, records, dry_runs)

    return 1 if failed else 0


def print_human_report(summary: dict, records: list[FileRecord], dry_runs: list[FileRecord]) -> None:
    if summary["dry_run"]:
        print(
            f"[DRY-RUN 预览] 共扫描 {summary['total']} 张，将处理 {len(dry_runs)} 张，"
            f"跳过 {summary['skipped']} 张，异常 {summary['failed']} 张：\n"
        )
        for r in records:
            tag = {"dry_run": "将处理", "skipped": "跳过", "failed": "失败"}.get(r.status, r.status)
            arrow = f" -> {r.output}" if r.output != r.source else ""
            print(f"- [{tag}] {r.source}{arrow} ({format_size(r.orig_size)}) | {r.reason}")
        return

    print(
        f"处理完成（档位: {summary['preset']}）：总计 {summary['total']} 张 | "
        f"成功 {summary['modified']} 张 | 跳过 {summary['skipped']} 张 | 失败 {summary['failed']} 张"
    )
    if summary["modified"] > 0:
        sign = "减少" if summary["saved_bytes"] >= 0 else "增加"
        diff_abs = abs(summary["saved_bytes"])
        pct_abs = abs(summary["saved_percent"])
        print(
            f"体积变化：{format_size(summary['orig_total_bytes'])} -> "
            f"{format_size(summary['new_total_bytes'])}（{sign} {format_size(diff_abs)} / {pct_abs:.2f}%）"
        )
    if summary["backup_dir"]:
        print(f"原图备份：{summary['backup_dir']}")
        print(f"一键回滚：run.sh restore \"{summary['backup_dir']}\"")
    if summary["out_dir"]:
        print(f"输出目录：{summary['out_dir']}")

    print("")
    for r in records:
        if r.status == "modified":
            arrow = f" -> {Path(r.output).name}" if r.output != r.source else ""
            delta_pct = ((r.orig_size - r.new_size) / r.orig_size * 100.0) if r.orig_size > 0 else 0.0
            pct_text = f"-{delta_pct:.1f}%" if delta_pct >= 0 else f"+{abs(delta_pct):.1f}%"
            hash_changed = "哈希已变更" if r.orig_md5 != r.new_md5 else "哈希未变"
            px_str = " | 像素100%一致" if r.pixel_identical is True else ""
            eng_str = f" [{r.engine}]" if r.engine else ""
            note_str = f" | {'; '.join(r.notes)}" if r.notes else ""
            print(
                f"- [成功] {r.source}{arrow}{eng_str}: {format_size(r.orig_size)} -> "
                f"{format_size(r.new_size)} ({pct_text}) | MD5 {r.orig_md5[:8]} -> {r.new_md5[:8]} "
                f"({hash_changed}){px_str}{note_str}"
            )
        elif r.status == "skipped":
            print(f"- [跳过] {r.source}: {r.reason}")
        else:
            print(f"- [失败] {r.source}: {r.reason}")


# ---------------------------------------------------------------------------
# CLI 参数定义
# ---------------------------------------------------------------------------

def add_common_write_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("paths", nargs="+", help="待处理的图片文件或目录路径")
    parser.add_argument(
        "--preset",
        choices=["tiny", "extreme", "balanced", "lossless"],
        default="tiny",
        help="压缩预设档位：tiny（默认，对标 TinyPNG 有损极致压缩）/ extreme / balanced / lossless",
    )
    parser.add_argument(
        "--engine",
        choices=["auto", "native", "pillow"],
        default="auto",
        help="压缩后端：auto（默认，优先 pngquant/oxipng/mozjpeg/cwebp，缺失自动回退 Pillow）/ pillow",
    )
    parser.add_argument("--out-dir", help="输出到独立目录（不修改原图，也不生成备份）")
    parser.add_argument("--backup-dir", help="指定原图备份目录（默认在目标同级自动创建）")
    parser.add_argument("--no-backup", action="store_true", help="原地覆盖时不备份原图")
    parser.add_argument("--dry-run", action="store_true", help="仅预览变更清单，不写盘")
    parser.add_argument(
        "--recursive",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="目录输入时是否递归扫描子目录（默认开启）",
    )
    parser.add_argument("--ext", help="仅处理指定扩展名，逗号分隔，如 png,jpg")
    parser.add_argument("--include-ninepatch", action="store_true", help="允许处理 Android .9.png（默认跳过）")
    parser.add_argument("--quality", type=int, default=None, help="手动覆盖质量 1-100（覆盖预设质量）")
    parser.add_argument("--png-quality", default=None, help="手动指定 pngquant 质量区间，如 65-85")
    parser.add_argument("--lossless", action="store_true", help="强制无损压缩（等价于 --preset lossless）")
    parser.add_argument(
        "--png-quantize",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="是否启用 PNG 感知调色板有损量化（tiny/extreme/balanced 默认开启，可用 --no-png-quantize 关闭）",
    )
    parser.add_argument("--png-colors", type=int, default=256, help="PNG 调色板颜色数 2-256（默认 256）")
    parser.add_argument("--keep-meta", action="store_true", help="保留原始 EXIF/文本元数据（默认剥离）")
    parser.add_argument("--strip-icc", action="store_true", help="同时剥离 ICC 色彩配置（默认保留防偏色）")
    parser.add_argument("--bg-color", default="#FFFFFF", help="透明图转 JPG 时的填充底色（默认 #FFFFFF）")
    parser.add_argument("--keep-source", action="store_true", help="原地转格式时保留旧后缀文件")
    parser.add_argument(
        "--keep-smaller",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="处理后若体积未减小是否跳过覆盖（compress 默认开启，obfuscate/convert 默认关闭）",
    )
    parser.add_argument("--max-width", type=int, help="等比缩放最大宽度（像素，不放大原图）")
    parser.add_argument("--max-height", type=int, help="等比缩放最大高度（像素，不放大原图）")
    parser.add_argument(
        "--verify-pixels",
        action="store_true",
        help="校验处理前后逐像素 100% 一致（不一致则拒绝写入，适用于视觉无损混淆验收）",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="image_processor",
        description="PNG / JPG / WebP 本地有损极致压缩（对标 TinyPNG）、视觉无损哈希混淆与格式转换工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_compress = sub.add_parser("compress", help="有损极致压缩（默认 tiny 档位对标 TinyPNG，自动备份原图）")
    add_common_write_args(p_compress)
    p_compress.add_argument("--obfuscate", action="store_true", help="压缩的同时注入合规随机载荷确保哈希变更")

    p_obf = sub.add_parser("obfuscate", help="仅改文件哈希（去元数据 + 合规随机块，视觉 100% 不变）")
    add_common_write_args(p_obf)
    p_obf.add_argument("--compress", action="store_true", help="混淆的同时执行有损极致压缩")

    p_conv = sub.add_parser("convert", help="PNG / JPG / WebP 互转（默认采用 tiny 极限压缩，可叠加哈希混淆）")
    add_common_write_args(p_conv)
    p_conv.add_argument("--to", required=True, choices=["png", "jpg", "jpeg", "webp"], help="目标格式")
    p_conv.add_argument("--obfuscate", action="store_true", help="转换的同时执行哈希混淆")

    p_proc = sub.add_parser("process", help="组合流水线：按需同时执行转格式、极限压缩与哈希混淆")
    add_common_write_args(p_proc)
    p_proc.add_argument("--to", choices=["png", "jpg", "jpeg", "webp"], help="可选目标格式")
    p_proc.add_argument("--compress", action="store_true", help="执行极限压缩")
    p_proc.add_argument("--obfuscate", action="store_true", help="执行哈希混淆")

    p_insp = sub.add_parser("inspect", help="只读查看图片格式、尺寸、大小、元数据与哈希")
    p_insp.add_argument("paths", nargs="+", help="待检查的图片文件或目录")
    p_insp.add_argument(
        "--recursive",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="目录输入时是否递归扫描子目录（默认开启）",
    )
    p_insp.add_argument("--ext", help="仅检查指定扩展名，逗号分隔，如 png,jpg")
    p_insp.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_eng = sub.add_parser("engines", help="检查本机 pngquant / oxipng / MozJPEG / cwebp 引擎就绪状态")
    p_eng.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_rest = sub.add_parser("restore", help="根据备份目录中的 manifest.json 一键回滚原图")
    p_rest.add_argument("backup_dir", help="备份目录路径")

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "engines":
            return cmd_engines(args)
        if args.command == "inspect":
            return cmd_inspect(args)
        if args.command == "restore":
            return cmd_restore(args)

        if args.quality is not None and not (1 <= args.quality <= 100):
            raise ValueError("--quality 必须在 1 到 100 之间")
        if not (2 <= args.png_colors <= 256):
            raise ValueError("--png-colors 必须在 2 到 256 之间")

        if args.command == "compress":
            return execute_pipeline(
                args,
                do_compress=True,
                do_obfuscate=bool(args.obfuscate),
                target_format_arg=None,
                default_keep_smaller=True,
            )
        if args.command == "obfuscate":
            return execute_pipeline(
                args,
                do_compress=bool(args.compress),
                do_obfuscate=True,
                target_format_arg=None,
                default_keep_smaller=False,
            )
        if args.command == "convert":
            return execute_pipeline(
                args,
                do_compress=True,
                do_obfuscate=bool(args.obfuscate),
                target_format_arg=args.to,
                default_keep_smaller=False,
            )
        if args.command == "process":
            if not (args.to or args.compress or args.obfuscate):
                raise ValueError("process 子命令至少需要指定 --to、--compress 或 --obfuscate 之一")
            return execute_pipeline(
                args,
                do_compress=bool(args.compress or args.to),
                do_obfuscate=bool(args.obfuscate),
                target_format_arg=args.to,
                default_keep_smaller=bool(args.compress and not args.to and not args.obfuscate),
            )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
