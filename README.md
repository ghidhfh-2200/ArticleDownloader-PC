# 公众号文章图片下载器

下载微信公众号文章里的全部图片并合成 PDF，附带一个 GNOME 桌面图形界面。

## 用途

- 下载单篇或多篇公众号文章里的全部图片（无需登录、无需浏览器）。
- 图片按文章标题分文件夹保存，并生成 `manifest.json` 记录。
- 把每篇文章的图片按顺序合成一个多页 PDF。
- 尺寸过滤：自动排除头像、二维码等与正文主体尺寸不一致的图片（只影响 PDF 选图，不删除文件）。
- 提供 GTK3 图形界面：粘贴链接、多线程下载、缩略图画廊（筛选 / 删除 / 一键转 PDF）、下载历史。

## 技术栈

| 组件 | 技术 |
|---|---|
| 页面抓取 | [curl_cffi](https://github.com/lexiforest/curl_cffi)（Chrome TLS 指纹模拟）+ [lxml](https://lxml.de/) |
| 图片下载 | curl_cffi（带 Referer / User-Agent，并发线程池） |
| PDF 合成 | [Pillow](https://python-pillow.org/) |
| 图形界面 | GTK3（[PyGObject](https://pygobject.readthedocs.io/)） |
| 运行环境 | Python 3.14 |

## 原理

公众号文章是服务端渲染的静态页：正文位于 `#js_content`，图片懒加载地址写在
`<img data-src="...">`，图片 CDN 为 `mmbiz.qpic.cn`。直接拉取 HTML、解析所有
图片地址、带 Referer 下载即可，不依赖浏览器。

## 项目结构

| 文件 | 说明 |
|---|---|
| `wechat.py` | 核心下载器（纯 HTTP，无浏览器） |
| `gui.py` | GNOME / GTK3 图形界面 |
| `test.py` | 小红书笔记下载器（独立模块，基于 Scrapling 无头浏览器） |

## 命令行用法

```bash
# 单篇
python wechat.py --url "https://mp.weixin.qq.com/s/xxxx"

# 批量（txt 每行一个链接，# 开头为注释）
python wechat.py --txt urls.txt --workers 8

# 只下图片、关闭尺寸过滤
python wechat.py --url "https://mp.weixin.qq.com/s/xxxx" --no-pdf --no-filter-size
```

参数：`--url`、`--txt`、`--out`（默认 `downloads`）、`--workers`（默认 4）、
`--no-pdf`、`--no-filter-size`。

## 图形界面

```bash
python gui.py
```

GUI 功能：多行粘贴链接 → 「下载并合成 PDF」或「只下载图片」；尺寸过滤、多线程开关；
保存位置；下载历史（打开 / 重命名 / 删除 PDF）；缩略图画廊（文件名筛选、全选 / 取消全选 /
删除选中、一键转 PDF）。

## 依赖

```bash
pip install curl_cffi lxml pillow
```

图形界面需要系统包（Debian / Ubuntu）：

```bash
apt install python3-gi gir1.2-gtk-3.0
```

`test.py`（小红书）额外需要：

```bash
pip install 'scrapling[fetchers]'
patchright install chromium
```

## 输出结构

```
downloads/
  <文章标题>/
    01.jpg
    02.png
    ...
    <文章标题>.pdf
    manifest.json
```
