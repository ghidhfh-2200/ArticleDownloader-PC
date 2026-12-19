#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载微信公众号文章里的全部图片（纯 HTTP，无需浏览器、无需登录）。

公众号文章是服务端渲染的静态页：正文在 ``#js_content`` 里，图片懒加载地址在
``<img data-src="...">``，图片 CDN 是 ``mmbiz.qpic.cn``。所以直接用 curl_cffi
拉 HTML，再用 lxml 解析出所有图片地址，带 Referer 下载即可，完全脱离 Chrome。

用法
----
    python wechat.py --url "https://mp.weixin.qq.com/s/xxxx"
    python wechat.py --txt urls.txt          # 每行一个链接，# 开头是注释

输出
----
    downloads/<文章标题>/01.jpg  02.png  ...  manifest.json

依赖：``pip install 'scrapling[fetchers]'``（含 curl_cffi / lxml）
"""

from __future__ import annotations

import argparse
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

try:
    from curl_cffi import requests as curl_requests
except ImportError:  # pragma: no cover
    raise SystemExit("缺少 curl_cffi：pip install 'scrapling[fetchers]'") from None

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

from lxml import html as lxml_html  # noqa: E402

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
INVALID_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


# --------------------------------------------------------------------------- #
# 抓取页面
# --------------------------------------------------------------------------- #

def _html_headers():
    return {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }


def fetch_article(url):
    """拉取文章 HTML，返回 (标题, 图片URL列表, 最终URL)。"""
    resp = curl_requests.get(url, headers=_html_headers(), impersonate="chrome", timeout=60)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")

    tree = lxml_html.fromstring(resp.content)

    # 标题：优先 #activity-name，退回 rich_media_title / <title>
    title = ""
    for xp in (
        '//h1[@id="activity-name"]',
        '//h1[contains(@class,"rich_media_title")]',
        '//title',
    ):
        nodes = tree.xpath(xp)
        if nodes:
            t = "".join(nodes[0].itertext()).strip()
            if t:
                title = t
                break
    if not title:
        title = "文章"

    # 全部图片：data-src（懒加载真实地址）优先，src 兜底，相对地址解析成绝对
    urls, seen = [], set()
    for img in tree.xpath("//img"):
        for attr in ("data-src", "src", "data-original", "data-echo"):
            value = (img.get(attr) or "").strip()
            if not value:
                continue
            absolute = urljoin(resp.url, value)
            if absolute.startswith(("http://", "https://")) and absolute not in seen:
                seen.add(absolute)
                urls.append(absolute)

    return title, urls, resp.url


# --------------------------------------------------------------------------- #
# 下载
# --------------------------------------------------------------------------- #

def looks_like_image(data):
    if not data:
        return False
    return (
        (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        or data[:8] == b"\x89PNG\r\n\x1a\n"
        or data[:2] == b"\xff\xd8"
        or data[:6] in (b"GIF87a", b"GIF89a")
        or data[4:12] in (b"ftypavif", b"ftypavis")
    )


def guess_extension(data, content_type):
    ctype = (content_type or "").lower()
    if (data[:4] == b"RIFF" and data[8:12] == b"WEBP") or "webp" in ctype:
        return "webp"
    if data[:8] == b"\x89PNG\r\n\x1a\n" or "png" in ctype:
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a") or "gif" in ctype:
        return "gif"
    if data[4:12] in (b"ftypavif", b"ftypavis") or "avif" in ctype:
        return "avif"
    return "jpg"


def build_pdf(image_paths, pdf_path):
    """把图片按顺序合成一个多页 PDF（对应 Pillow 版）。"""
    if Image is None:
        print("[!] 缺少 Pillow，无法生成 PDF：pip install pillow")
        return False
    pages = []
    try:
        for path in image_paths:
            with Image.open(path) as image:
                image.load()
                if image.mode in ("RGBA", "LA") or (
                    image.mode == "P" and "transparency" in image.info
                ):
                    rgba = image.convert("RGBA")
                    background = Image.new("RGB", rgba.size, (255, 255, 255))
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    pages.append(background)
                else:
                    pages.append(image.convert("RGB"))
        if not pages:
            return False
        pages[0].save(
            pdf_path, "PDF", resolution=150.0, save_all=True, append_images=pages[1:]
        )
        return True
    except Exception as exc:
        print(f"[!] PDF 生成失败：{exc}")
        return False


def filter_images_by_size(files, label=""):
    """尺寸过滤：按「少数服从多数」返回与总体尺寸一致的主体图。

    不删除任何文件，只返回“主体内容图”列表（用于决定 PDF 选哪些；
    头像/广告/二维码等与主体尺寸偏差大的图会被排除在 PDF 之外）。
    """
    if len(files) <= 2:
        return files
    if Image is None:
        return files
    areas = []
    for f in files:
        try:
            with Image.open(f) as image:
                areas.append((f, image.width * image.height))
        except Exception:
            continue
    if len(areas) <= 2:
        return files

    sorted_areas = sorted(area for _, area in areas)
    median = sorted_areas[len(sorted_areas) // 2]
    keep = [f for f, area in areas if median / 2 <= area <= median * 2]
    removed = [f for f, area in areas if not (median / 2 <= area <= median * 2)]
    if removed:
        prefix = f"[{label}] " if label else ""
        print(
            f"{prefix}尺寸过滤：{len(removed)} 张与主体尺寸不一致"
            f"（{', '.join(f.name for f in removed)}，不放进 PDF，文件仍保留）",
            flush=True,
        )
    return keep


def download_images(urls, out_dir, referer, label="", workers=4):
    out_dir.mkdir(parents=True, exist_ok=True)
    saved = []
    total = len(urls)
    prefix = f"[{label}] " if label else ""

    def fetch_one(url):
        """返回 (bytes, content_type)；失败返回 (None, 原因)。"""
        try:
            r = curl_requests.get(
                url,
                headers={
                    "User-Agent": DEFAULT_UA,
                    "Referer": referer,
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                },
                impersonate="chrome",
                timeout=60,
            )
            if r.status_code == 200:
                return r.content, r.headers.get("content-type", "")
            return None, f"HTTP {r.status_code}"
        except Exception as exc:
            return None, str(exc)

    workers = max(1, workers)
    if workers == 1:
        results = [fetch_one(url) for url in urls]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(fetch_one, urls))

    saved = []
    for index, (url, (data, content_type)) in enumerate(zip(urls, results), 1):
        if not data:
            print(f"{prefix}({index}/{total}) 下载失败（{content_type}）", flush=True)
            continue
        if not ((content_type or "").startswith("image/") or looks_like_image(data)):
            print(
                f"{prefix}({index}/{total}) 跳过（不是图片：{content_type or 'unknown'}）",
                flush=True,
            )
            continue

        file_index = len(saved) + 1
        filename = f"{file_index:02d}.{guess_extension(data, content_type)}"
        (out_dir / filename).write_bytes(data)
        saved.append(
            {
                "index": file_index,
                "file": filename,
                "url": url,
                "content_type": content_type,
                "bytes": len(data),
            }
        )
        print(
            f"{prefix}({index}/{total}) {filename:<8} {len(data) / 1024:>8.1f} KB",
            flush=True,
        )

    return saved


# --------------------------------------------------------------------------- #
# 目录命名
# --------------------------------------------------------------------------- #

def safe_name(text, fallback):
    name = INVALID_FILENAME_RE.sub("_", text or "")
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    if len(name) > 80:
        name = name[:80].rstrip()
    if name:
        return name
    fallback = INVALID_FILENAME_RE.sub("_", fallback or "article").strip() or "article"
    return fallback


def article_slug(url):
    parsed = urlsplit(url)
    sn = re.search(r"(?:^|&)sn=([^&]+)", parsed.query)
    if sn:
        return sn.group(1)
    parts = [part for part in parsed.path.split("/") if part]
    if parts:
        return parts[-1]
    return url.replace("https://", "").replace("http://", "").replace("/", "_")


def load_existing_folders(out_root):
    used = {}
    if not out_root.exists():
        return used
    for child in out_root.iterdir():
        if not child.is_dir():
            continue
        article_id = ""
        manifest = child / "manifest.json"
        if manifest.exists():
            try:
                article_id = (
                    json.loads(manifest.read_text(encoding="utf-8")).get("article_id")
                    or ""
                )
            except Exception:
                article_id = ""
        used[child.name.casefold()] = article_id
    return used


def allocate_folder(out_root, title, article_id, used):
    base = safe_name(title, article_slug(article_id))
    candidate = base
    index = 2
    while True:
        key = candidate.casefold()
        owner = used.get(key)
        if owner is None or owner == article_id:
            used[key] = article_id
            return out_root / candidate
        candidate = f"{base} ({index})"
        index += 1


def read_urls_from_txt(path):
    file_path = Path(path)
    if not file_path.is_file():
        raise SystemExit(f"[x] 找不到 URL 文件：{file_path}")

    text = None
    for encoding in ("utf-8-sig", "utf-8", "gbk"):
        try:
            text = file_path.read_text(encoding=encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise SystemExit(f"[x] 无法识别文件编码：{file_path}")

    urls = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.search(r"https?://[^\s<>\"']+", line)
        if match:
            urls.append(match.group(0).rstrip("),;"))
    return urls


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #

def process_article(url, out_root, used, make_pdf=True, filter_size=True, workers=4):
    """抓一篇公众号文章：下载图片 → 尺寸过滤 → 合成 PDF。"""
    label = article_slug(url)
    try:
        title, urls, final_url = fetch_article(url)
    except Exception as exc:
        return {
            "article_id": url,
            "title": label,
            "ok": False,
            "count": 0,
            "pdf": None,
            "folder": None,
            "error": str(exc),
        }

    if not urls:
        return {
            "article_id": url,
            "title": title,
            "ok": False,
            "count": 0,
            "pdf": None,
            "folder": None,
            "error": "没有找到图片（文章可能已删除或结构变化）",
        }

    folder = allocate_folder(out_root, title, url, used)
    print(f"[i] 标题：{title}，图片 {len(urls)} 张 -> {folder.name}", flush=True)

    saved = download_images(urls, folder, referer=final_url, label=title, workers=workers)

    # 尺寸过滤：只影响 PDF 选哪些图，不删除文件
    pdf_files = [folder / item["file"] for item in saved]
    if filter_size:
        pdf_files = filter_images_by_size(pdf_files, label=title)

    # 合成 PDF
    pdf_name = None
    if make_pdf and pdf_files:
        pdf_name = f"{folder.name}.pdf"
        if build_pdf(pdf_files, folder / pdf_name):
            print(f"[{title}] PDF 已生成：{pdf_name}", flush=True)
        else:
            pdf_name = None

    manifest = {
        "article_id": url,
        "page_url": final_url,
        "title": title,
        "downloaded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "count": len(saved),
        "pdf": pdf_name,
        "pdf_image_count": len(pdf_files),
        "images": saved,
    }
    (folder / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    return {
        "article_id": url,
        "title": title,
        "ok": bool(saved),
        "count": len(saved),
        "pdf": pdf_name,
        "folder": str(folder),
        "error": None if saved else "图片地址找到了但一张都没下载成功",
    }


def run(args, out_root):
    if args.txt:
        urls = read_urls_from_txt(args.txt)
        if not urls:
            print(f"[x] {args.txt} 里没有找到链接")
            return 1
    else:
        urls = [args.url]

    used = load_existing_folders(out_root)
    results = []

    for index, url in enumerate(urls, 1):
        if args.txt:
            print(f"\n[{index}/{len(urls)}] {url}", flush=True)
        result = process_article(
            url,
            out_root,
            used,
            make_pdf=not getattr(args, "no_pdf", False),
            filter_size=not getattr(args, "no_filter_size", False),
            workers=getattr(args, "workers", 4),
        )
        results.append(result)
        if result["ok"]:
            print(
                f"[✓] {result['title']}：{result['count']} 张图片"
                + (f"，PDF：{result['pdf']}" if result["pdf"] else ""),
                flush=True,
            )
        else:
            print(f"[x] {result['title']}：{result['error']}", flush=True)

    ok = [r for r in results if r["ok"]]
    print(f"\n[✓] 完成：{len(ok)}/{len(results)} 篇成功")
    print(f"    输出目录：{out_root.resolve()}")
    return 0 if ok else 1


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="下载公众号文章里的全部图片并合成 PDF（纯 HTTP，无需浏览器）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--url", help="公众号文章链接（单篇）")
    parser.add_argument("--txt", help="批量模式：每行一个文章链接的 txt 文件")
    parser.add_argument("--out", default="downloads", help="图片保存目录")
    parser.add_argument("--workers", type=int, default=4, help="图片下载并发线程数")
    parser.add_argument("--no-pdf", action="store_true", help="只下载图片，不合成 PDF")
    parser.add_argument(
        "--no-filter-size", action="store_true", help="关闭尺寸过滤（保留所有图）"
    )
    args = parser.parse_args(argv)
    if not args.txt and not args.url:
        parser.error("请用 --url 指定文章链接，或用 --txt 批量下载")
    if args.workers < 1:
        parser.error("--workers 必须 >= 1")
    return args


def main(argv=None):
    args = parse_args(argv)
    return run(args, Path(args.out))


if __name__ == "__main__":
    raise SystemExit(main())
