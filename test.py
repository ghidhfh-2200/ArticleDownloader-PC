#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载小红书笔记图片，并转换成每篇笔记的 PDF。

功能
----
- 单篇：直接传笔记链接，下载图片并生成 PDF。
- 批量：从 txt 逐行读取笔记链接，一篇笔记一个下载线程，图片按笔记名称
  分文件夹保存，最后在每篇笔记的文件夹里生成同名 PDF。

连接方式
--------
默认用 Scrapling 的 ``StealthySession`` 启动一个**无头 stealth Chromium**，
不再依赖「已经开着的 Chrome」或 CDP。登录态保存在持久 profile 里
（``~/.cache/scrapling-xhs``），首次在 headful 模式登录一次后即可复用：

    # 首次：有头登录一次
    python test.py --url <笔记链接> --headful
    # 之后：无头直接跑（cookie 已存在 profile 里）
    python test.py --url <笔记链接>
    python test.py --txt urls.txt --workers 4

需要时仍可用 ``--cdp`` 连已打开的 Chrome 兜底。首次使用前先装浏览器：

    patchright install chromium

输出结构
--------
    downloads/
      <笔记名称>/
        01.webp
        02.webp
        ...
        <笔记名称>.pdf
        manifest.json

txt 格式：每行一个链接，空行和 # 开头的行会被忽略。

依赖：``pip install 'scrapling[fetchers]' pillow``
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

try:
    from scrapling.fetchers import RemoteSession, StealthySession
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        f"缺少依赖：{exc}\n请先安装：pip install 'scrapling[fetchers]' pillow"
    ) from exc

try:
    from curl_cffi import requests as curl_requests
except ImportError:  # pragma: no cover
    curl_requests = None

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

# 单篇链接没有默认值，必须用 --url 指定
NOTE_URL = ""
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
NOTE_ID_RE = re.compile(r"/(?:explore|discovery/item)/([0-9a-fA-F]{24})")
INVALID_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


# --------------------------------------------------------------------------- #
# 页面数据提取
# --------------------------------------------------------------------------- #

JS_NOTE_IMAGES = r"""
() => {
  const scope =
    document.querySelector('#noteContainer') ||
    document.querySelector('.note-container') ||
    document.querySelector('.note-detail') ||
    document.querySelector('#noteSlideBox') ||
    document.body;

  const badAncestor = (el) => {
    for (let cur = el; cur && cur !== scope; cur = cur.parentElement) {
      const cls = typeof cur.className === 'string' ? cur.className : '';
      const id = cur.id || '';
      if (/(comment|recommend|related|thumb|avatar|sidebar|feed)/i.test(cls + ' ' + id)) {
        return true;
      }
    }
    return false;
  };

  const bigEnough = (img) => {
    const naturalWidth = img.naturalWidth || 0;
    const rect = img.getBoundingClientRect();
    return naturalWidth >= 300 && (rect.width >= 180 || rect.width === 0);
  };

  let candidates = Array.from(
    scope.querySelectorAll(
      '.note-slider .swiper-slide img, #noteSlideBox .swiper-slide img, ' +
      '.media-container .swiper-slide img, .swiper-slide img'
    )
  ).filter((img) => !badAncestor(img) && bigEnough(img));

  if (!candidates.length) {
    candidates = Array.from(scope.querySelectorAll('img')).filter(
      (img) => !badAncestor(img) && bigEnough(img)
    );
  }

  const urls = [];
  for (const img of candidates) {
    for (const value of [
      img.currentSrc,
      img.src,
      img.getAttribute('data-src'),
      img.getAttribute('data-original'),
    ]) {
      if (value && /^https?:\/\//.test(value)) {
        urls.push(value.replace(/&amp;/g, '&').trim());
      }
    }
  }
  return [...new Set(urls)];
}
"""

JS_INITIAL_STATE = """
() => {
  try {
    return window.__INITIAL_STATE__ || window.__INITIAL_SSR_STATE__ || null;
  } catch (error) {
    return null;
  }
}
"""

JS_SCROLL_AND_LOAD = """
() => {
  // 1) 滚到底触发整页懒加载（长图文/评论等）
  for (let i = 0; i < 4; i++) {
    window.scrollBy(0, document.body ? document.body.scrollHeight : 10000);
  }
  // 2) 笔记图片轮播：把没加载的懒图 src 用 data-src 填上，强制加载
  const root = document.querySelector(
    '#noteContainer, .note-container, .note-detail, #noteSlideBox'
  ) || document;
  root.querySelectorAll('img').forEach((img) => {
    if (!img.src || img.src.startsWith('data:')) {
      const lazy = img.getAttribute('data-src')
        || img.getAttribute('data-original')
        || img.getAttribute('data-lazy-src');
      if (lazy) {
        img.src = lazy;
      }
    }
  });
  // 3) 给轮播发几次右方向键，触发切图加载
  for (let i = 0; i < 20; i++) {
    window.dispatchEvent(new KeyboardEvent('keydown', {
      key: 'ArrowRight', code: 'ArrowRight', bubbles: true,
    }));
  }
  window.scrollTo(0, 0);
}
"""


def normalize_url(value):
    """把各种写法的图片地址规范成 http(s) URL，无法处理时返回 None。"""
    if not isinstance(value, str):
        return None
    url = value.strip().replace("&amp;", "&")
    if url.startswith("//"):
        url = "https:" + url
    host = (urlsplit(url).hostname or "").lower()
    if url.startswith("http://") and (
        host.endswith("xhscdn.com") or host.endswith("xiaohongshu.com")
    ):
        # 小红书的 CDN 走 https 更稳；其他域名保持原样
        url = "https://" + url[len("http://") :]
    if not url.startswith(("https://", "http://")):
        return None
    if (urlsplit(url).path or "/") in ("", "/"):
        return None  # 只有域名、没有图片路径的脏数据
    return url


def is_note_image(url):
    """判断是不是笔记正文图片（排除头像、表情、站点静态资源等）。"""
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        return False
    if any(tag in host for tag in ("avatar", "emoji", "fe-static", "sns-emoji")):
        return False
    return (
        "sns-webpic" in host
        or "sns-img" in host
        or host == "ci.xiaohongshu.com"
    )


def dedupe_key(url):
    """同一张图的去重键。

    小红书 CDN 的默认图/预览图只是目录哈希和 ``!nd_*`` 后缀不同，
    图片 ID（最后一段）是一样的；按图片 ID 去重，避免把同一页下载两次。
    """
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    name = parsed.path.rsplit("/", 1)[-1].split("!")[0]
    if "xhscdn.com" in host and name:
        return name
    return parsed.path.split("!")[0] or url


def image_quality(url):
    """给同一张图的不同清晰度打分，保留最高清的版本。"""
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    if "!" not in name:
        return 3  # 原图
    if "!nd_dft" in name:
        return 2  # 默认清晰度
    if "!nd_prv" in name:
        return 0  # 预览图
    return 1


def images_from_note_node(note):
    """按 imageList 顺序取图，每个 item 只取一个地址（默认图优先）。"""
    found = []
    if not isinstance(note, dict):
        return found

    for item in note.get("imageList") or []:
        if not isinstance(item, dict):
            continue
        picked = None
        for key in ("urlDefault", "url", "masterUrl", "urlPre"):
            url = item.get(key)
            if isinstance(url, str) and url.startswith(("http://", "https://", "//")):
                picked = url
                break
        if picked is None:
            # 没有常规字段时才退回 infoList 里的第一个地址
            for info in item.get("infoList") or []:
                if isinstance(info, dict):
                    url = info.get("url")
                    if isinstance(url, str) and url.startswith(
                        ("http://", "https://", "//")
                    ):
                        picked = url
                        break
        if picked:
            found.append(picked)
    return found


def current_note(state, note_id):
    """只认当前笔记 ID，绝不回退到别的笔记。"""
    if not isinstance(state, dict):
        return None

    note = state.get("note")
    detail_map = note.get("noteDetailMap") if isinstance(note, dict) else None
    if isinstance(detail_map, dict):
        entry = detail_map.get(note_id)
        if isinstance(entry, dict):
            candidate = entry.get("note") or entry
            if isinstance(candidate, dict):
                return candidate
    return None


def images_from_state(state, note_id):
    """只取当前笔记的 imageList，不递归其它笔记/推荐流。"""
    note = current_note(state, note_id)
    if note:
        return images_from_note_node(note)
    return []


def note_title_from_state(state, note_id):
    note = current_note(state, note_id)
    if note:
        title = note.get("title")
        if isinstance(title, str) and title.strip():
            return title.strip()
    return ""


def read_initial_state(page):
    """读取页面里的 __INITIAL_STATE__（三层兜底）。

    patchright 的 page.evaluate 跑在隔离世界里，读不到页面脚本定义的
    window 变量；CDP 在某些环境下也可能失败。所以最后从页面 HTML 里直接
    解析 SSR 注入的 `window.__INITIAL_STATE__ = {...}`，最稳。
    """
    # 1) page.evaluate（隔离世界，通常拿到 None）
    try:
        state = page.evaluate(JS_INITIAL_STATE)
        if state:
            return state
    except Exception:
        pass

    # 2) CDP 默认执行上下文
    try:
        cdp = page.context.new_cdp_session(page)
        try:
            result = cdp.send(
                "Runtime.evaluate",
                {
                    "expression": (
                        "JSON.stringify(window.__INITIAL_STATE__"
                        " || window.__INITIAL_SSR_STATE__ || null)"
                    ),
                    "returnByValue": True,
                },
            )
        finally:
            cdp.detach()
        value = (result.get("result") or {}).get("value")
        if value and value != "null":
            return json.loads(value)
    except Exception as exc:
        print(f"[!] CDP 读取 __INITIAL_STATE__ 失败：{exc}")

    # 3) 从 HTML 里解析 SSR 注入的状态
    try:
        state = read_state_from_html(page.content())
        if state:
            return state
    except Exception as exc:
        print(f"[!] 从 HTML 解析 __INITIAL_STATE__ 失败：{exc}")
    return None


def read_state_from_html(html):
    """从 HTML 里截取 `window.__INITIAL_STATE__ = {...}` 并解析成 dict。"""
    for marker in ("window.__INITIAL_STATE__", "window.__INITIAL_SSR_STATE__"):
        idx = html.find(marker)
        if idx == -1:
            continue
        brace = html.find("{", idx)
        if brace == -1:
            continue
        depth = 0
        end = -1
        for i in range(brace, len(html)):
            if html[i] == "{":
                depth += 1
            elif html[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end == -1:
            continue
        snippet = html[brace:end]
        # 把 JS 里可能出现的特殊值换成合法 JSON
        snippet = re.sub(r"\bundefined\b", "null", snippet)
        snippet = re.sub(r"\bNaN\b", "null", snippet)
        snippet = re.sub(r"\bInfinity\b", "null", snippet)
        snippet = snippet.replace("\\/", "/")
        try:
            return json.loads(snippet)
        except Exception:
            continue
    return None


def collect_image_urls(page, note_id, include_all=False, state=None):
    """提取当前笔记的图片，按 imageList 顺序 + DOM 补全。

    state 里的 imageList 是最准的（顺序就是笔记顺序），但有些长笔记的图
    是懒加载、state 可能不完整。所以：先滚动触发懒加载，再把 state 和
    DOM（限定在笔记轮播内）合并去重——既能补全，又不会混入推荐流/评论图。
    """
    if state is None:
        state = read_initial_state(page)

    raw = []
    state_count = 0
    if state:
        state_urls = images_from_state(state, note_id)
        state_count = len(state_urls)
        raw.extend(state_urls)

    # 滚动 + 强制懒加载，再从笔记容器里补 DOM 图
    try:
        page.evaluate(JS_SCROLL_AND_LOAD)
        page.wait_for_timeout(800)
        dom_urls = page.evaluate(JS_NOTE_IMAGES) or []
    except Exception as exc:
        print(f"[!] 读取 DOM 图片失败：{exc}")
        dom_urls = []

    if state is not None:
        print(
            f"[i] state 读取成功：imageList {state_count} 张；DOM 补 {len(dom_urls)} 张",
            flush=True,
        )
    else:
        print(
            "[!] state 读取失败（evaluate/CDP/HTML 都拿不到），只用 DOM 兜底",
            flush=True,
        )
    raw.extend(dom_urls)

    result = select_best_urls(raw, include_all)
    if state_count and len(result) < state_count:
        print(
            f"[!] 去重后只有 {len(result)} 张，比 state 的 {state_count} 少"
            "（可能是预览图/默认图重复被合并）",
            flush=True,
        )
    return result


def select_best_urls(raw, include_all=False):
    """按图片 ID 去重，并保留同一张图里清晰度最高的 URL。"""
    best, order = {}, []
    for value in raw:
        url = normalize_url(value)
        if not url:
            continue
        if not include_all and not is_note_image(url):
            continue
        key = dedupe_key(url)
        score = image_quality(url)
        if key not in best:
            order.append(key)
            best[key] = (score, url)
        elif score > best[key][0]:
            best[key] = (score, url)
    return [best[key][1] for key in order]


# --------------------------------------------------------------------------- #
# 下载 / PDF
# --------------------------------------------------------------------------- #

def looks_like_image(data):
    """粗略判断返回内容是不是图片，避免把 HTML 错误页存成 .jpg。"""
    if len(data) < 12:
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


def download_one(url, headers, cookies, attempts=2):
    """下载单个图片，返回 (bytes, content_type)；失败返回 (None, 原因)。"""
    if curl_requests is None:
        return None, "缺少 curl_cffi"

    last_error = None
    for attempt in range(attempts):
        try:
            response = curl_requests.get(
                url,
                headers=headers,
                cookies=cookies,
                impersonate="chrome",
                timeout=60,
            )
            if response.status_code == 200:
                return response.content, response.headers.get("content-type", "")
            last_error = f"HTTP {response.status_code}"
        except Exception as exc:
            last_error = str(exc)
        if attempt + 1 < attempts:
            time.sleep(0.5)
    return None, last_error


def download_images(urls, out_dir, headers, cookies, label=""):
    """下载一组图片；每个笔记线程独立调用。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    saved = []
    total = len(urls)
    prefix = f"[{label}] " if label else ""

    for index, url in enumerate(urls, 1):
        data, content_type = download_one(url, headers, cookies)
        if not data:
            print(f"{prefix}({index}/{total}) 下载失败（{content_type}）", flush=True)
            continue

        if not (
            (content_type or "").startswith("image/") or looks_like_image(data)
        ):
            print(
                f"{prefix}({index}/{total}) 跳过（不是图片，可能是防盗链/错误页："
                f"{content_type or 'unknown'}）",
                flush=True,
            )
            continue

        if len(data) < 1024:
            print(
                f"{prefix}({index}/{total}) 跳过（只有 {len(data)} 字节，"
                "疑似 1x1 占位图/空图）",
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


def build_pdf(image_paths, pdf_path):
    """把图片按顺序合成一个多页 PDF。"""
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
            pdf_path,
            "PDF",
            resolution=150.0,
            save_all=True,
            append_images=pages[1:],
        )
        return True
    except Exception as exc:
        print(f"[!] PDF 生成失败：{exc}")
        return False


# --------------------------------------------------------------------------- #
# 目录命名
# --------------------------------------------------------------------------- #

def safe_name(text, fallback):
    """把标题转成安全的文件夹名。"""
    name = INVALID_FILENAME_RE.sub("_", text or "")
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    if len(name) > 80:
        name = name[:80].rstrip()
    if name:
        return name
    fallback = INVALID_FILENAME_RE.sub("_", fallback or "note").strip() or "note"
    return fallback


def load_existing_folders(out_root):
    """读取输出目录里已有的文件夹，避免同名笔记互相覆盖。"""
    used = {}
    if not out_root.exists():
        return used
    for child in out_root.iterdir():
        if not child.is_dir():
            continue
        note_id = ""
        manifest = child / "manifest.json"
        if manifest.exists():
            try:
                note_id = (
                    json.loads(manifest.read_text(encoding="utf-8")).get("note_id")
                    or ""
                )
            except Exception:
                note_id = ""
        used[child.name.casefold()] = note_id
    return used


def allocate_note_folder(out_root, title, note_id, used):
    """按笔记标题分配文件夹；重名时追加序号。"""
    base = safe_name(title, note_id)
    candidate = base
    index = 2
    while True:
        key = candidate.casefold()
        owner = used.get(key)
        if owner is None or owner == note_id:
            used[key] = note_id
            return out_root / candidate
        candidate = f"{base} ({index})"
        index += 1


# --------------------------------------------------------------------------- #
# 单篇处理（在线程里跑）
# --------------------------------------------------------------------------- #

def process_note(job):
    """下载一篇笔记的图片、生成 PDF、写 manifest。"""
    out_dir = job["out_dir"]
    out_dir.mkdir(parents=True, exist_ok=True)
    label = job["title"] or job["note_id"]

    # 重跑同一篇笔记时先清掉旧图/旧 PDF，避免残留文件
    if out_dir.exists():
        for old in out_dir.iterdir():
            if old.is_file() and old.suffix.lower() in (
                ".webp", ".jpg", ".jpeg", ".png", ".gif", ".avif", ".pdf"
            ):
                try:
                    old.unlink()
                except OSError:
                    pass
        try:
            (out_dir / "manifest.json").unlink()
        except OSError:
            pass

    print(f"[{label}] 开始下载 {len(job['urls'])} 张图片……", flush=True)
    saved = download_images(
        job["urls"], out_dir, job["headers"], job["cookies"], label
    )

    if not saved:
        try:
            out_dir.rmdir()
        except OSError:
            pass
        return {
            "note_id": job["note_id"],
            "title": label,
            "folder": out_dir.name,
            "ok": False,
            "count": 0,
            "pdf": None,
            "error": "没有下载到有效图片",
        }

    pdf_name = None
    if job["make_pdf"]:
        pdf_name = f"{out_dir.name}.pdf"
        if build_pdf([out_dir / item["file"] for item in saved], out_dir / pdf_name):
            print(f"[{label}] PDF 已生成：{pdf_name}", flush=True)
        else:
            pdf_name = None

    manifest = {
        "note_id": job["note_id"],
        "page_url": job["page_url"],
        "title": label,
        "downloaded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "count": len(saved),
        "pdf": pdf_name,
        "images": saved,
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    return {
        "note_id": job["note_id"],
        "title": label,
        "folder": out_dir.name,
        "ok": True,
        "count": len(saved),
        "pdf": pdf_name,
        "error": None,
    }


# --------------------------------------------------------------------------- #
# Chrome / 页面
# --------------------------------------------------------------------------- #

def chrome_profile_dirs():
    """Chrome 默认用户数据目录（可能有多个候选）。"""
    override = os.environ.get("CHROME_USER_DATA_DIR")
    if override:
        yield Path(override).expanduser()
        return

    home = Path.home()
    if sys.platform == "darwin":
        yield home / "Library/Application Support/Google/Chrome"
    elif os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            yield Path(local) / "Google/Chrome/User Data"
    else:
        yield home / ".config/google-chrome"
        yield home / ".config/chromium"


def parse_devtools_active_port(path):
    """解析 chrome://inspect 授权后写下的 DevToolsActivePort，返回 ws 地址。"""
    try:
        lines = [
            line.strip()
            for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except OSError:
        return None
    if len(lines) < 2:
        return None

    port, ws_path = lines[0], lines[1]
    if not port.isdigit() or not 0 < int(port) < 65536:
        return None
    if not ws_path.startswith("/devtools/browser/"):
        return None
    return f"ws://127.0.0.1:{port}{ws_path}"


def port_open(host, port, timeout=1.0):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def read_cdp_version(cdp_url):
    """GET /json/version；传统调试端口返回 Chrome 信息，不可用时返回 None。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(cdp_url.rstrip("/") + "/json/version", timeout=2) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except Exception:
        return None


def discover_cdp():
    """优先 chrome://inspect 授权出来的日常 Chrome，再退回 9222。"""
    for profile in chrome_profile_dirs():
        ws_url = parse_devtools_active_port(profile / "DevToolsActivePort")
        if ws_url:
            port = urlsplit(ws_url).port
            if port and port_open("127.0.0.1", port):
                return ws_url, f"日常 Chrome（chrome://inspect，{profile}）"

    if read_cdp_version("http://127.0.0.1:9222"):
        return "http://127.0.0.1:9222", "127.0.0.1:9222"
    return None, None


def resolve_cdp(value):
    """决定连哪个 CDP 端点：显式参数 > 自动发现。"""
    if value:
        return value, value

    cdp_url, source = discover_cdp()
    if cdp_url:
        return cdp_url, source

    raise SystemExit(
        "[x] 没有找到可连接的 Chrome。\n\n"
        "    推荐（Chrome 144+，直接用日常 Chrome 的 cookie，不用新 profile、不用重新登录）：\n"
        "      1) 在 Chrome 打开 chrome://inspect/#remote-debugging\n"
        "      2) 勾选 “Allow remote debugging for this browser instance”\n"
        "      3) 保持 Chrome 打开，重新运行本脚本；弹授权框时点“允许”\n\n"
        "    备选（Chrome < 144，或不想每次点授权；独立 profile 首次需登录一次）：\n"
        "      google-chrome --remote-debugging-port=9222 \\\n"
        '                    --user-data-dir="$HOME/.chrome-debug" \\\n'
        "                    --remote-allow-origins='*'\n\n"
        "    也可以显式指定：--cdp ws://127.0.0.1:<端口>/devtools/browser/<id>"
    )


def check_cdp(cdp_url):
    """确认 CDP 端点可访问；返回 'ws' 或 'http' 连接模式。"""
    if cdp_url.startswith(("ws://", "wss://")):
        host = urlsplit(cdp_url).hostname or "127.0.0.1"
        port = urlsplit(cdp_url).port
        if not port or not port_open(host, port):
            raise SystemExit(
                f"[x] 连不上 {cdp_url} 的调试端口。\n"
                "    如果 Chrome 已重启，请重新打开 chrome://inspect/#remote-debugging，"
                "或重新运行脚本以读取新的 DevToolsActivePort。"
            )
        return "ws"

    info = read_cdp_version(cdp_url)
    if not info:
        raise SystemExit(
            f"[x] 无法连接 {cdp_url}\n"
            "    如果用的是 chrome://inspect 授权模式，不要指定 --cdp，让脚本自动发现；\n"
            "    如果是独立调试目录，确认 Chrome 已用 --remote-debugging-port 启动。"
        )
    print(f"[i] 已连接 Chrome：{info.get('Browser', 'unknown')}")
    return "http"


def extract_note_id(url):
    match = NOTE_ID_RE.search(url)
    if match:
        return match.group(1)
    parts = [part for part in urlsplit(url).path.split("/") if part]
    return parts[-1] if parts else "note"


def find_open_note_page(context, note_id):
    """在 Chrome 已打开的标签页里找目标笔记。"""
    try:
        pages = context.pages
    except Exception:
        return None
    for page in pages:
        try:
            url = page.url or ""
            path = urlsplit(url).path
            if note_id in path and "/login" not in path and "website-login" not in path:
                return page
        except Exception:
            continue
    return None


def wait_for_note(page):
    """等笔记内容出现（已加载好的标签页会立刻返回）。"""
    try:
        page.wait_for_function(
            "() => !!window.__INITIAL_STATE__"
            " || !!document.querySelector('img[src*=\"sns-webpic\"]')"
            " || !!document.querySelector('img[src*=\"sns-img\"]')"
            " || document.images.length > 2",
            timeout=15_000,
        )
    except Exception:
        pass
    page.wait_for_timeout(1200)


def collect_cookies(context):
    """取 Chrome 里小红书相关的 cookie，供图片 CDN 下载使用。"""
    jar = {}
    try:
        for item in context.cookies():
            domain = (item.get("domain") or "").lower()
            name = item.get("name")
            value = item.get("value")
            if (
                name
                and value is not None
                and (
                    "xiaohongshu.com" in domain
                    or "xhscdn.com" in domain
                )
            ):
                jar[name] = value
    except Exception:
        pass
    return jar


def build_headers(user_agent):
    return {
        "User-Agent": user_agent or DEFAULT_UA,
        "Referer": "https://www.xiaohongshu.com/",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }


def page_user_agent(page):
    try:
        return page.evaluate("() => navigator.userAgent") or DEFAULT_UA
    except Exception:
        return DEFAULT_UA


def note_title(page, state, note_id):
    title = note_title_from_state(state, note_id)
    if not title:
        try:
            title = page.title()
        except Exception:
            title = ""
    title = re.sub(r"\s*-\s*小红书\s*$", "", title or "").strip()
    return title or note_id


def scrape_note(session, url, note_id, include_all=False):
    """抓一篇笔记，返回 (data, error)。headless 用 fetch，CDP 用新标签页。"""
    if isinstance(session, RemoteSession):
        return _scrape_via_page(session, url, note_id, include_all)
    return _scrape_via_fetch(session, url, note_id, include_all)


def _scrape_via_fetch(session, url, note_id, include_all):
    """StealthySession：session.fetch 导航 + page_action 提取。"""
    result = {}

    def grab(page):
        try:
            wait_for_note(page)
            if "/login" in page.url or "website-login" in page.url:
                result["__error__"] = "被重定向到登录/安全验证页"
                return
            resolved_id = extract_note_id(page.url) or note_id
            state = read_initial_state(page)
            result["note_id"] = resolved_id
            result["title"] = note_title(page, state, resolved_id)
            result["urls"] = collect_image_urls(
                page, resolved_id, include_all, state=state
            )
            result["page_url"] = url
            result["user_agent"] = page_user_agent(page)
        except Exception as exc:  # pragma: no cover
            result["__error__"] = str(exc)

    try:
        session.fetch(
            url,
            page_action=grab,
            network_idle=False,
            load_dom=True,
            timeout=60_000,
        )
    except Exception as exc:  # pragma: no cover
        return None, str(exc)

    if "__error__" in result:
        return None, result["__error__"]
    return result, None


def _scrape_via_page(session, url, note_id, include_all):
    """RemoteSession(CDP 兜底)：新开标签页导航 + 提取。"""
    context = session.context
    if context is None:
        return None, "拿不到默认浏览器上下文"
    page = context.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        wait_for_note(page)
        if "/login" in page.url or "website-login" in page.url:
            return None, "被重定向到登录/安全验证页"
        resolved_id = extract_note_id(page.url) or note_id
        state = read_initial_state(page)
        return {
            "note_id": resolved_id,
            "title": note_title(page, state, resolved_id),
            "urls": collect_image_urls(page, resolved_id, include_all, state=state),
            "page_url": url,
            "user_agent": page_user_agent(page),
        }, None
    except Exception as exc:
        return None, str(exc)
    finally:
        try:
            page.close()
        except Exception:
            pass


def read_urls_from_txt(path):
    """从 txt 读取链接：每行一个，忽略空行和 # 注释。"""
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
# 单篇 / 批量流程
# --------------------------------------------------------------------------- #

def open_session(args):
    """headless(默认) 用 StealthySession；--cdp 用 RemoteSession 兜底。"""
    if getattr(args, "cdp", None):
        print(f"[i] 使用 CDP 连已打开的 Chrome：{args.cdp}")
        return RemoteSession(cdp_url=args.cdp, new_context=False)

    profile = Path(
        getattr(args, "profile", None) or "~/.cache/scrapling-xhs"
    ).expanduser()
    headful = bool(getattr(args, "headful", False))
    kwargs = {
        "headless": not headful,
        "user_data_dir": str(profile),
        "timeout": 60_000,
    }
    if getattr(args, "no_sandbox", False):
        kwargs["extra_flags"] = ["--no-sandbox"]
    print(f"[i] 无头 stealth 浏览器：headless={not headful}，profile={profile}")
    return StealthySession(**kwargs)


def session_cookies(session):
    """从当前会话的浏览器上下文取小红书 cookie，供 CDN 下载。"""
    try:
        return collect_cookies(session.context)
    except Exception:
        return {}


def run_login(args):
    """有头打开小红书，等待用户手动登录，把登录态存进 profile。"""
    profile = Path(
        getattr(args, "profile", None) or "~/.cache/scrapling-xhs"
    ).expanduser()
    kwargs = {"headless": False, "user_data_dir": str(profile), "timeout": 60_000}
    if getattr(args, "no_sandbox", False):
        kwargs["extra_flags"] = ["--no-sandbox"]

    print(f"[i] 打开浏览器（profile={profile}）")
    print("[i] 请在窗口里登录小红书，登录完成后脚本会自动退出（最多等 5 分钟）。")
    with StealthySession(**kwargs) as session:
        session.fetch(
            "https://www.xiaohongshu.com/",
            network_idle=False,
            load_dom=True,
            wait=300_000,
            timeout=60_000,
        )
    print(f"[i] 登录态已保存到：{profile}")
    return 0


def run_single(args, out_root):
    note_id = extract_note_id(args.url)
    print(f"[i] 笔记 ID：{note_id}")

    with open_session(args) as session:
        data, error = scrape_note(session, args.url, note_id, args.all_images)
        if error:
            print(f"[x] {error}")
            return 1
        if not data["urls"]:
            print("[!] 没有找到图片（未登录/不可见/页面结构变化）")
            return 1

        print(f"[i] 笔记标题：{data['title']}")
        print(f"[i] 收集到 {len(data['urls'])} 张图片")

        used = load_existing_folders(out_root)
        folder = allocate_note_folder(out_root, data["title"], data["note_id"], used)
        print(f"[i] 保存目录：{folder}")

        result = process_note(
            {
                "note_id": data["note_id"],
                "title": data["title"],
                "page_url": data["page_url"],
                "urls": data["urls"],
                "out_dir": folder,
                "headers": build_headers(data["user_agent"]),
                "cookies": session_cookies(session),
                "make_pdf": not args.no_pdf,
            }
        )

        if not result["ok"]:
            print(f"[x] {result['error']}")
            return 1

        print(
            f"\n[✓] 完成：{result['count']} 张图片"
            + (f"，PDF：{result['pdf']}" if result["pdf"] else "")
            + f"\n    目录：{folder.resolve()}"
        )
        return 0


def run_batch(args, out_root):
    urls = read_urls_from_txt(args.txt)
    if not urls:
        print(f"[x] {args.txt} 里没有找到链接")
        return 1

    entries, seen = [], set()
    for url in urls:
        nid = extract_note_id(url)
        if nid in seen:
            continue
        seen.add(nid)
        entries.append((url, nid))

    workers = max(1, args.workers)
    print(f"[i] 共 {len(entries)} 个笔记，{workers} 个下载线程")

    used = load_existing_folders(out_root)
    failures = []
    results = []

    with open_session(args) as session:
        cookies = session_cookies(session)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = []
            for index, (url, nid) in enumerate(entries, 1):
                print(f"\n[{index}/{len(entries)}] 解析 {url}", flush=True)
                data, error = scrape_note(
                    session, url, nid, include_all=args.all_images
                )
                if error:
                    print(f"  [x] {error}", flush=True)
                    failures.append((nid, error))
                    if args.delay:
                        time.sleep(args.delay)
                    continue
                if not data["urls"]:
                    print("  [x] 没有找到图片（未登录/不可见/页面结构变化）", flush=True)
                    failures.append((nid, "没有找到图片"))
                    if args.delay:
                        time.sleep(args.delay)
                    continue

                note_id = data["note_id"]  # 短链跳转后的真实 ID
                folder = allocate_note_folder(
                    out_root, data["title"], note_id, used
                )
                print(
                    f"  [i] 标题：{data['title']}，图片 {len(data['urls'])} 张"
                    f" -> {folder.name}",
                    flush=True,
                )
                futures.append(
                    pool.submit(
                        process_note,
                        {
                            "note_id": note_id,
                            "title": data["title"],
                            "page_url": data["page_url"],
                            "urls": data["urls"],
                            "out_dir": folder,
                            "headers": build_headers(data["user_agent"]),
                            "cookies": cookies,
                            "make_pdf": not args.no_pdf,
                        },
                    )
                )
                if args.delay:
                    time.sleep(args.delay)

            for future in as_completed(futures):
                try:
                    result = future.result()
                except Exception as exc:
                    failures.append(("?", str(exc)))
                    print(f"  [x] 线程异常：{exc}", flush=True)
                    continue
                results.append(result)
                if result["ok"]:
                    print(
                        f"[✓] {result['title']}：{result['count']} 张图片"
                        + (f"，PDF：{result['pdf']}" if result["pdf"] else ""),
                        flush=True,
                    )
                else:
                    failures.append((result["title"], result["error"]))
                    print(f"[x] {result['title']}：{result['error']}", flush=True)

    ok = [item for item in results if item["ok"]]
    print(f"\n[✓] 批量完成：{len(ok)}/{len(entries)} 篇成功")
    if failures:
        print("[!] 失败列表：")
        for name, error in failures:
            print(f"    - {name}：{error}")
    print(f"    输出目录：{out_root.resolve()}")
    return 0 if ok else 1


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="下载小红书笔记图片并生成 PDF（默认无头 stealth 浏览器）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--url", default=NOTE_URL, help="单篇笔记链接")
    parser.add_argument("--txt", help="批量模式：每行一个笔记链接的 txt 文件")
    parser.add_argument(
        "--workers", type=int, default=4, help="批量模式下同时下载的笔记线程数"
    )
    parser.add_argument(
        "--delay", type=float, default=1.0, help="批量模式下两次打开笔记页的间隔（秒）"
    )
    parser.add_argument(
        "--no-pdf", action="store_true", help="不生成 PDF，只下载图片"
    )
    parser.add_argument("--out", default="downloads", help="图片和 PDF 保存目录")
    parser.add_argument(
        "--all-images",
        action="store_true",
        help="不过滤图片域名（调试用；仍只取当前笔记）",
    )
    parser.add_argument(
        "--headful",
        action="store_true",
        help="用有头浏览器（调试用）",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="有头打开小红书并等待手动登录，登录态存进 profile",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="浏览器用户数据目录（保存登录态），默认 ~/.cache/scrapling-xhs",
    )
    parser.add_argument(
        "--no-sandbox",
        action="store_true",
        help="给无头浏览器加 --no-sandbox（容器/root 环境用）",
    )
    parser.add_argument(
        "--cdp",
        default=os.environ.get("CDP_URL"),
        help="显式用 CDP 连已打开的 Chrome（兜底，非默认）",
    )
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers 必须 >= 1")
    if args.delay < 0:
        parser.error("--delay 不能为负数")
    return args


def main(argv=None):
    args = parse_args(argv)
    if getattr(args, "login", False):
        return run_login(args)
    out_root = Path(args.out)
    if args.txt:
        return run_batch(args, out_root)
    if not args.url:
        raise SystemExit(
            "[x] 请用 --url <笔记链接> 指定单篇，或用 --txt urls.txt 批量下载"
        )
    return run_single(args, out_root)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        message = str(exc)
        if "connect_over_cdp" in message and "Timeout" in message:
            print(
                "[x] 连接 Chrome 超时：如果 Chrome 弹出了“允许远程调试”的授权框，"
                "请点“允许”后再运行。"
            )
            raise SystemExit(1) from exc
        raise
