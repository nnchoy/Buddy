#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""生成 Buddy 应用图标（纯 Python，不需要 Pillow）。

画面：深蓝紫渐变圆盘 + 中心白点 + 向右扩散的三道声波弧，
对应"语音助手"这个身份。输出 assets/buddy-256.png 与 assets/buddy.ico。

重生成：python bin/make-icon.py
"""
import os
import struct
import zlib

import numpy as np

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_PNG = os.path.join(BASE, "assets", "buddy-256.png")
OUT_ICO = os.path.join(BASE, "assets", "buddy.ico")
SIZE = 256


def write_png(path: str, rgba: np.ndarray) -> None:
    h, w, _ = rgba.shape
    raw = b"".join(b"\x00" + rgba[y].tobytes() for y in range(h))
    comp = zlib.compress(raw, 9)

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", comp)
    png += chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)


def write_ico(path: str, png_path: str) -> None:
    """单张 256x256 PNG 直接塞进 ICO 容器（Vista 起支持 PNG 压缩条目）。"""
    with open(png_path, "rb") as f:
        png = f.read()
    header = struct.pack("<HHH", 0, 1, 1)                    # reserved, type=icon, count
    entry = struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png), 22)
    with open(path, "wb") as f:
        f.write(header + entry + png)


def build() -> np.ndarray:
    yy, xx = np.mgrid[0:SIZE, 0:SIZE].astype(np.float32)
    cx, cy = 124.0, 128.0
    dx, dy = xx - cx, yy - cy
    r = np.hypot(dx, dy)

    # 圆盘 + 抗锯齿边缘
    disc = np.clip((112.0 - r) / 1.6, 0.0, 1.0)

    # 对角渐变：蓝 -> 紫
    t = np.clip((xx + yy) / (2.0 * SIZE), 0.0, 1.0)
    c1, c2 = np.array([79, 124, 255]), np.array([126, 77, 255])
    grad = c1[None, None, :] + (c2 - c1)[None, None, :] * t[..., None]

    # 顶部高光
    hl = np.clip((92.0 - np.hypot(dx + 6, dy + 26)) / 60.0, 0.0, 1.0) * 0.16
    rgb = grad * (1 - hl[..., None]) + 255.0 * hl[..., None]

    ang = np.degrees(np.arctan2(dy, dx))
    right = np.abs(ang) <= 46.0

    # 三道声波弧 + 中心点，都是白色
    white = np.zeros((SIZE, SIZE), dtype=np.float32)
    for rad, width in ((34.0, 7.5), (56.0, 7.5), (78.0, 7.5)):
        band = np.exp(-((r - rad) ** 2) / (2.0 * (width / 2.3) ** 2)) * right
        white = np.maximum(white, band.astype(np.float32))
    white = np.maximum(white, np.clip((16.0 - r) / 1.4, 0.0, 1.0))

    rgb = rgb * (1 - white[..., None]) + 255.0 * white[..., None]
    alpha = disc * 255.0

    out = np.zeros((SIZE, SIZE, 4), dtype=np.uint8)
    out[..., :3] = np.clip(rgb, 0, 255).astype(np.uint8)
    out[..., 3] = np.clip(alpha, 0, 255).astype(np.uint8)
    return out


if __name__ == "__main__":
    img = build()
    write_png(OUT_PNG, img)
    write_ico(OUT_ICO, OUT_PNG)
    print(f"PNG {os.path.getsize(OUT_PNG)} bytes -> {OUT_PNG}")
    print(f"ICO {os.path.getsize(OUT_ICO)} bytes -> {OUT_ICO}")
