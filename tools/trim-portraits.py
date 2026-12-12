"""把下载的立绘裁掉四周白边，输出成与现有立绘一致的规格。

现有 avatars/*.webp 都是「白底 + 已裁边」的 RGB 图，角色卡槽位按半身取景，
所以新图也必须先裁掉白边，否则角色在卡里会明显偏小。
"""
import sys
from pathlib import Path

from PIL import Image, ImageChops

ROOT = Path(r"E:\AI\桌面仪表\avatars")


def content_bbox(im: Image.Image, tol: int = 12):
    """返回去掉近白边后的内容框；整张都近白则返回 None。"""
    rgb = im.convert("RGB")
    # 用纯白底做差分，容差吸收 JPEG/WebP 压缩噪声
    bg = Image.new("RGB", rgb.size, (255, 255, 255))
    diff = ImageChops.difference(rgb, bg).convert("L")
    mask = diff.point(lambda v: 255 if v > tol else 0)
    return mask.getbbox()


def process(path: Path, pad_ratio: float = 0.015) -> str:
    im = Image.open(path)
    src_size = im.size

    # 有 alpha 就先用 alpha 裁，没有就按白底裁
    bbox = None
    if im.mode in ("RGBA", "LA"):
        a = im.getchannel("A")
        if a.getextrema()[0] < 250:
            bbox = a.getbbox()
    if bbox is None:
        bbox = content_bbox(im)
    if bbox is None:
        return "skip（整张近白）"

    w, h = im.size
    pad = int(round(min(w, h) * pad_ratio))
    left = max(0, bbox[0] - pad)
    top = max(0, bbox[1] - pad)
    right = min(w, bbox[2] + pad)
    bottom = min(h, bbox[3] + pad)

    out = im.crop((left, top, right, bottom))
    # 统一成 RGB 白底（与现有立绘一致，避免 webp 透明区在深色卡片上发黑）
    if out.mode in ("RGBA", "LA"):
        bg = Image.new("RGB", out.size, (255, 255, 255))
        bg.paste(out, mask=out.getchannel("A"))
        out = bg
    else:
        out = out.convert("RGB")

    out.save(path, "WEBP", quality=92, method=6)
    return "crop %s -> %s（裁掉 %.0f%% 面积）" % (
        src_size, out.size,
        100 * (1 - (out.size[0] * out.size[1]) / (w * h)),
    )


def main():
    files = sorted(ROOT.glob("portrait_*.webp"))
    if not files:
        print("没有找到 portrait_*.webp")
        return 1
    for f in files:
        try:
            print("%-34s %s" % (f.name, process(f)))
        except Exception as exc:
            print("%-34s ERROR %s" % (f.name, exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
