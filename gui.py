#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公众号文章图片下载器 GUI（GNOME / GTK3）。

- 粘贴文章链接（每行一个，可一次粘贴多个）→「下载并合成 PDF」或「只下载图片」
- 设置：尺寸过滤、多线程下载、保存位置
- 缩略图画廊：文件名筛选、全选/取消全选、删除选中、一键转 PDF
- 下载历史：打开 / 重命名 / 删除已生成的 PDF

依赖：curl_cffi、pillow；GTK 用系统 python3-gi（无则自动回退）。
运行：python gui.py
"""

from __future__ import annotations

import contextlib
import io
import os
import queue
import sys
import threading
from pathlib import Path

# ---- GTK 导入：优先 venv 里的 PyGObject，没有就用系统 python3-gi ----
try:
    import gi
except ImportError:  # pragma: no cover
    sys.path.append("/usr/lib/python3/dist-packages")
    import gi

gi.require_version("Gtk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gtk, GdkPixbuf, GLib, Gio  # noqa: E402

from PIL import Image  # noqa: E402

import wechat as wx  # noqa: E402

IMAGE_EXTS = {".webp", ".jpg", ".jpeg", ".png", ".gif", ".avif", ".bmp"}
THUMB_SIZE = 160


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #

class _StdoutPipe:
    """把脚本的 print 输出转发到日志队列 + 缓冲区 + 终端。"""

    def __init__(self, q, buf, real):
        self.q = q
        self.buf = buf
        self.real = real

    def write(self, s):
        if s:
            self.q.put(s)
            self.buf.write(s)
            try:
                self.real.write(s)
            except Exception:
                pass

    def flush(self):
        try:
            self.real.flush()
        except Exception:
            pass


def newest_subdir(root: Path):
    if not root.exists():
        return None
    dirs = [d for d in root.iterdir() if d.is_dir()]
    if not dirs:
        return None
    return max(dirs, key=lambda d: d.stat().st_mtime)


def image_files(folder: Path):
    return sorted(
        p for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS
    )


def list_pdfs(root: Path):
    """列出输出目录下所有 PDF（按修改时间倒序）。"""
    if not root.exists():
        return []
    return sorted(
        (p for p in root.rglob("*.pdf")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def make_pixbuf(path: Path, size: int = THUMB_SIZE):
    """用 Pillow 生成缩略图，再转成 GdkPixbuf。"""
    with Image.open(path) as im:
        im.thumbnail((size, size))
        im = im.convert("RGB")
        w, h = im.size
        raw = im.tobytes("raw", "RGB")
    buf = GLib.Bytes.new(raw)
    return GdkPixbuf.Pixbuf.new_from_bytes(
        buf, GdkPixbuf.Colorspace.RGB, False, 8, w, h, w * 3
    )


def run_download(urls, out_root, make_pdf, filter_size, workers, log_queue, event_queue):
    """后台线程：逐个下载公众号文章，结束后把最后成功目录丢回事件队列。"""
    buf = io.StringIO()
    pipe = _StdoutPipe(log_queue, buf, sys.stdout)
    code = 0
    folders = []
    try:
        with contextlib.redirect_stdout(pipe):
            used = wx.load_existing_folders(out_root)
            results = []
            for index, url in enumerate(urls, 1):
                print(f"\n[{index}/{len(urls)}] {url}", flush=True)
                result = wx.process_article(
                    url, out_root, used,
                    make_pdf=make_pdf, filter_size=filter_size, workers=workers,
                )
                results.append(result)
                if result["ok"]:
                    print(
                        f"[✓] {result['title']}：{result['count']} 张图片"
                        + (f"，PDF：{result['pdf']}" if result.get("pdf") else ""),
                        flush=True,
                    )
                    folders.append(result.get("folder"))
                else:
                    print(f"[x] {result['title']}：{result['error']}", flush=True)

            ok_count = sum(1 for r in results if r["ok"])
            code = 0 if ok_count else 1
            print(f"\n[✓] 完成：{ok_count}/{len(results)} 篇成功", flush=True)
    except Exception as exc:  # pragma: no cover
        code = 1
        log_queue.put(f"\n[x] 异常：{exc}\n")

    folder = Path(folders[-1]) if folders and folders[-1] else None
    event_queue.put(("download", code, folder))


# --------------------------------------------------------------------------- #
# 主窗口
# --------------------------------------------------------------------------- #

class App(Gtk.Window):
    def __init__(self):
        super().__init__(title="公众号文章下载器")
        self.set_default_size(1080, 760)
        self.set_border_width(8)

        self.log_queue = queue.Queue()
        self.event_queue = queue.Queue()
        self.current_folder = None
        self.files = []            # 当前文件夹全部图片（已排序）
        self.path_to_cb = {}       # Path -> Gtk.CheckButton
        self.busy = False
        self._filter_timer = None

        self._build_ui()
        GLib.timeout_add(150, self._poll)

    # ------------------------------------------------------------------ UI

    def _build_ui(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add(root)

        # ---- 顶部：链接 + 选项 ----
        top = Gtk.Frame(label="下载公众号文章")
        root.pack_start(top, False, False, 0)
        grid = Gtk.Grid(column_spacing=8, row_spacing=6)
        grid.set_margin_top(8)
        grid.set_margin_bottom(8)
        grid.set_margin_start(8)
        grid.set_margin_end(8)
        top.add(grid)

        grid.attach(Gtk.Label(label="文章链接："), 0, 0, 1, 1)
        hint = Gtk.Label(label="（每行一个，可一次粘贴多个）")
        hint.set_halign(Gtk.Align.END)
        grid.attach(hint, 2, 0, 1, 1)

        self.links_view = Gtk.TextView()
        self.links_view.set_wrap_mode(Gtk.WrapMode.CHAR)
        links_sw = Gtk.ScrolledWindow()
        links_sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        links_sw.set_size_request(-1, 96)
        links_sw.add(self.links_view)
        grid.attach(links_sw, 0, 1, 3, 1)

        grid.attach(Gtk.Label(label="保存位置："), 0, 2, 1, 1)
        self.out_entry = Gtk.Entry()
        self.out_entry.set_text("downloads")
        grid.attach(self.out_entry, 1, 2, 1, 1)
        self.browse_out_btn = Gtk.Button(label="浏览…")
        self.browse_out_btn.connect("clicked", self._choose_out)
        grid.attach(self.browse_out_btn, 2, 2, 1, 1)

        self.filter_check = Gtk.CheckButton(label="尺寸过滤（自动排除头像/二维码等小图）")
        self.filter_check.set_active(True)
        grid.attach(self.filter_check, 0, 3, 1, 1)
        self.threads_check = Gtk.CheckButton(label="多线程下载（更快）")
        self.threads_check.set_active(True)
        grid.attach(self.threads_check, 1, 3, 2, 1)

        btn_row = Gtk.Box(spacing=6)
        grid.attach(btn_row, 0, 4, 3, 1)

        self.dl_pdf_btn = Gtk.Button(label="下载并合成 PDF")
        self.dl_pdf_btn.get_style_context().add_class("suggested-action")
        self.dl_pdf_btn.connect("clicked", lambda w: self._start_download(True))
        btn_row.pack_start(self.dl_pdf_btn, False, False, 0)

        self.dl_img_btn = Gtk.Button(label="只下载图片")
        self.dl_img_btn.connect("clicked", lambda w: self._start_download(False))
        btn_row.pack_start(self.dl_img_btn, False, False, 0)

        self.history_btn = Gtk.Button(label="下载历史")
        self.history_btn.connect("clicked", self._open_history)
        btn_row.pack_start(self.history_btn, False, False, 0)

        self.open_btn = Gtk.Button(label="打开已有文件夹")
        self.open_btn.connect("clicked", self._open_folder)
        btn_row.pack_start(self.open_btn, False, False, 0)

        # ---- 日志 ----
        log_frame = Gtk.Frame(label="日志")
        root.pack_start(log_frame, False, False, 0)
        self.log_view = Gtk.TextView()
        self.log_view.set_editable(False)
        self.log_view.set_cursor_visible(False)
        log_sw = Gtk.ScrolledWindow()
        log_sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        log_sw.set_size_request(-1, 140)
        log_sw.add(self.log_view)
        log_frame.add(log_sw)

        # ---- 画廊 ----
        gal_frame = Gtk.Frame(label="图片")
        root.pack_start(gal_frame, True, True, 0)
        gal_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        gal_box.set_margin_top(6)
        gal_box.set_margin_bottom(6)
        gal_box.set_margin_start(6)
        gal_box.set_margin_end(6)
        gal_frame.add(gal_box)

        toolbar = Gtk.Box(spacing=6)
        gal_box.pack_start(toolbar, False, False, 0)

        toolbar.pack_start(Gtk.Label(label="筛选："), False, False, 0)
        self.filter_entry = Gtk.Entry()
        self.filter_entry.set_placeholder_text("按文件名关键字筛选")
        self.filter_entry.connect("changed", self._on_filter_changed)
        toolbar.pack_start(self.filter_entry, True, True, 0)

        self.sel_all_btn = Gtk.Button(label="全选")
        self.sel_all_btn.connect("clicked", lambda w: self._set_all(True))
        toolbar.pack_start(self.sel_all_btn, False, False, 0)
        self.sel_none_btn = Gtk.Button(label="取消全选")
        self.sel_none_btn.connect("clicked", lambda w: self._set_all(False))
        toolbar.pack_start(self.sel_none_btn, False, False, 0)
        self.del_btn = Gtk.Button(label="删除选中")
        self.del_btn.connect("clicked", self._delete_selected)
        toolbar.pack_start(self.del_btn, False, False, 0)
        self.pdf_btn = Gtk.Button(label="一键转 PDF")
        self.pdf_btn.connect("clicked", self._start_pdf)
        toolbar.pack_start(self.pdf_btn, False, False, 0)

        self.flowbox = Gtk.FlowBox()
        self.flowbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self.flowbox.set_valign(Gtk.Align.START)
        self.flowbox.set_min_children_per_line(3)
        self.flowbox.set_max_children_per_line(6)
        gal_sw = Gtk.ScrolledWindow()
        gal_sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        gal_sw.add(self.flowbox)
        gal_box.pack_start(gal_sw, True, True, 0)

        # ---- 状态栏 ----
        self.statusbar = Gtk.Statusbar()
        root.pack_start(self.statusbar, False, False, 0)
        self._update_status()

    # ------------------------------------------------------------------ 选择器

    def _choose_out(self, widget):
        dlg = Gtk.FileChooserNative.new(
            "选择输出目录", self, Gtk.FileChooserAction.SELECT_FOLDER, "选择", "取消"
        )
        if dlg.run() == Gtk.ResponseType.ACCEPT:
            self.out_entry.set_text(dlg.get_filename())
        dlg.destroy()

    def _open_folder(self, widget):
        dlg = Gtk.FileChooserNative.new(
            "选择要查看的图片文件夹", self, Gtk.FileChooserAction.SELECT_FOLDER, "打开", "取消"
        )
        if dlg.run() == Gtk.ResponseType.ACCEPT:
            self._load_folder(Path(dlg.get_filename()))
        dlg.destroy()

    # ------------------------------------------------------------------ 下载

    def _get_links(self):
        buf = self.links_view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        links = []
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                links.append(line)
        return links

    def _start_download(self, make_pdf):
        if self.busy:
            return
        links = self._get_links()
        if not links:
            self._warn("请先粘贴至少一个公众号文章链接（每行一个）。")
            return
        out = self.out_entry.get_text().strip() or "downloads"
        filter_size = self.filter_check.get_active()
        workers = 8 if self.threads_check.get_active() else 1

        self._clear_log()
        self._append_log(
            f"[i] 共 {len(links)} 个链接，输出目录：{out}\n"
            f"[i] {'下载并合成 PDF' if make_pdf else '只下载图片'}，"
            f"尺寸过滤={'开' if filter_size else '关'}，线程数={workers}\n"
        )
        self._set_busy(True)
        threading.Thread(
            target=run_download,
            args=(
                links, Path(out), make_pdf, filter_size, workers,
                self.log_queue, self.event_queue,
            ),
            daemon=True,
        ).start()

    def _on_download_done(self, code, folder):
        self._set_busy(False)
        if folder:
            self._load_folder(folder)
            self._append_log(f"\n[✓] 下载结束，已加载：{folder}\n")
        else:
            self._append_log("\n[x] 下载结束，但没有生成目录（可能失败）。\n")
        if code != 0:
            self._warn("下载结束，但部分链接失败，请查看日志。")

    # ------------------------------------------------------------------ PDF

    def _start_pdf(self, widget):
        if not self.current_folder or not self.files:
            self._warn("当前没有图片可转 PDF。")
            return
        pdf_path = self.current_folder / f"{self.current_folder.name}.pdf"
        files = list(self.files)
        self._set_busy(True)

        def work():
            try:
                ok = wx.build_pdf([str(p) for p in files], str(pdf_path))
                self.event_queue.put(("pdf", ok, str(pdf_path)))
            except Exception as exc:  # pragma: no cover
                self.event_queue.put(("pdf", False, str(pdf_path), str(exc)))

        threading.Thread(target=work, daemon=True).start()

    def _on_pdf_done(self, ok, pdf_path, err=None):
        self._set_busy(False)
        if ok:
            dlg = Gtk.MessageDialog(
                self, Gtk.DialogFlags.MODAL, Gtk.MessageType.INFO,
                Gtk.ButtonsType.OK, f"PDF 已生成：\n{pdf_path}",
            )
            dlg.run()
            dlg.destroy()
        else:
            self._warn(f"PDF 生成失败：{err or pdf_path}")

    # ------------------------------------------------------------------ 历史

    def _open_history(self, widget):
        out_root = Path(self.out_entry.get_text().strip() or "downloads")
        pdfs = list_pdfs(out_root)

        dialog = Gtk.Dialog(
            title="下载历史", transient_for=self, flags=0,
        )
        dialog.set_default_size(720, 420)
        dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
        dialog.add_button("删除", Gtk.ResponseType.NO)
        dialog.add_button("重命名", Gtk.ResponseType.APPLY)
        dialog.add_button("打开", Gtk.ResponseType.OK)

        box = dialog.get_content_area()
        box.set_border_width(8)

        if not pdfs:
            box.pack_start(Gtk.Label(label="还没有生成任何 PDF。"), True, True, 0)
        else:
            store = Gtk.ListStore(str, str, str, str)  # 标题, 大小, 时间, 路径
            for p in pdfs:
                try:
                    size = f"{p.stat().st_size / 1024 / 1024:.2f} MB"
                    mtime = _fmt_mtime(p.stat().st_mtime)
                except OSError:
                    size, mtime = "?", "?"
                store.append([p.stem, size, mtime, str(p)])

            view = Gtk.TreeView(model=store)
            for i, title in enumerate(("标题", "大小", "时间")):
                col = Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=i)
                col.set_resizable(True)
                view.append_column(col)
            sw = Gtk.ScrolledWindow()
            sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            sw.add(view)
            box.pack_start(sw, True, True, 0)

        box.show_all()
        selected_path = [None]

        if pdfs:
            def on_selection_changed(sel):
                model, tree_iter = sel.get_selected()
                selected_path[0] = model[tree_iter][3] if tree_iter else None
            view.get_selection().connect("changed", on_selection_changed)

        resp = dialog.run()
        target = selected_path[0] if pdfs else None
        dialog.destroy()

        if not target or not Path(target).exists():
            return
        target = Path(target)

        if resp == Gtk.ResponseType.OK:  # 打开
            _open_path(target)
        elif resp == Gtk.ResponseType.APPLY:  # 重命名
            self._rename_pdf(target)
        elif resp == Gtk.ResponseType.NO:  # 删除
            self._delete_pdf(target)

    def _rename_pdf(self, pdf_path: Path):
        dialog = Gtk.Dialog(
            title="重命名 PDF", transient_for=self, flags=0,
        )
        dialog.add_button("取消", Gtk.ResponseType.CANCEL)
        dialog.add_button("确定", Gtk.ResponseType.OK)
        box = dialog.get_content_area()
        box.set_border_width(8)
        entry = Gtk.Entry()
        entry.set_text(pdf_path.stem)
        box.pack_start(Gtk.Label(label="新标题（不含 .pdf）："), False, False, 4)
        box.pack_start(entry, False, False, 4)
        box.show_all()
        resp = dialog.run()
        new_title = entry.get_text().strip()
        dialog.destroy()
        if resp != Gtk.ResponseType.OK or not new_title:
            return
        try:
            pdf_path.rename(pdf_path.with_name(new_title + ".pdf"))
            self._warn("已重命名。")
        except OSError as exc:
            self._warn(f"重命名失败：{exc}")

    def _delete_pdf(self, pdf_path: Path):
        dlg = Gtk.MessageDialog(
            self, Gtk.DialogFlags.MODAL, Gtk.MessageType.QUESTION,
            Gtk.ButtonsType.YES_NO, f"确定删除：\n{pdf_path.name} 吗？",
        )
        resp = dlg.run()
        dlg.destroy()
        if resp != Gtk.ResponseType.YES:
            return
        try:
            pdf_path.unlink()
            self._warn("已删除。")
        except OSError as exc:
            self._warn(f"删除失败：{exc}")

    # ------------------------------------------------------------------ 画廊

    def _load_folder(self, folder: Path):
        self.current_folder = folder
        self.files = image_files(folder)
        self.filter_entry.set_text("")
        self._refresh_gallery()
        self._set_busy(False)

    def _on_filter_changed(self, entry):
        if self._filter_timer is not None:
            GLib.source_remove(self._filter_timer)
        self._filter_timer = GLib.timeout_add(180, self._run_filter_refresh)

    def _run_filter_refresh(self):
        self._filter_timer = None
        self._refresh_gallery()
        return False

    def _refresh_gallery(self):
        for child in self.flowbox.get_children():
            self.flowbox.remove(child)
        self.path_to_cb = {}

        filt = self.filter_entry.get_text().strip().lower()
        for p in self.files:
            if filt and filt not in p.name.lower():
                continue
            child = Gtk.FlowBoxChild()
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            cb = Gtk.CheckButton()
            cb.set_tooltip_text(p.name)
            box.pack_start(cb, False, False, 0)
            try:
                pb = make_pixbuf(p)
                img = Gtk.Image.new_from_pixbuf(pb)
            except Exception:
                img = Gtk.Label(label="(无法读取)")
            box.pack_start(img, False, False, 0)
            lbl = Gtk.Label(label=p.name)
            lbl.set_line_wrap(True)
            lbl.set_max_width_chars(14)
            box.pack_start(lbl, False, False, 0)
            child.add(box)
            self.flowbox.add(child)
            self.path_to_cb[p] = cb
        self.flowbox.show_all()
        self._update_status()

    def _set_all(self, value):
        for cb in self.path_to_cb.values():
            cb.set_active(value)
        self._update_status()

    def _delete_selected(self, widget):
        paths = [p for p, cb in self.path_to_cb.items() if cb.get_active()]
        if not paths:
            self._warn("没有选中图片。")
            return
        dlg = Gtk.MessageDialog(
            self, Gtk.DialogFlags.MODAL, Gtk.MessageType.QUESTION,
            Gtk.ButtonsType.YES_NO, f"确定删除选中的 {len(paths)} 张图片吗？",
        )
        resp = dlg.run()
        dlg.destroy()
        if resp != Gtk.ResponseType.YES:
            return
        failed = []
        for p in paths:
            try:
                p.unlink()
            except OSError as exc:
                failed.append(f"{p.name}: {exc}")
        if failed:
            self._warn("部分删除失败：\n" + "\n".join(failed))
        self.files = image_files(self.current_folder) if self.current_folder else []
        self._refresh_gallery()

    def _update_status(self):
        total = len(self.files)
        shown = len(self.path_to_cb)
        sel = len([p for p, cb in self.path_to_cb.items() if cb.get_active()])
        folder = str(self.current_folder) if self.current_folder else "（未选择）"
        self.statusbar.push(
            0,
            f"文件夹：{folder}    共 {total} 张 | 显示 {shown} | 选中 {sel}",
        )

    # ------------------------------------------------------------------ 杂项

    def _set_busy(self, busy):
        self.busy = busy
        self.links_view.set_editable(not busy)
        for w in (self.out_entry, self.browse_out_btn, self.filter_check,
                  self.threads_check, self.dl_pdf_btn, self.dl_img_btn,
                  self.history_btn, self.open_btn, self.sel_all_btn,
                  self.sel_none_btn):
            w.set_sensitive(not busy)
        self.pdf_btn.set_sensitive(not busy and bool(self.files))
        self.del_btn.set_sensitive(not busy and bool(self.files))

    def _append_log(self, text):
        buf = self.log_view.get_buffer()
        buf.insert(buf.get_end_iter(), text)
        self.log_view.scroll_to_iter(buf.get_end_iter(), 0.0, False, 0.0, 0.0)

    def _clear_log(self):
        self.log_view.get_buffer().set_text("")

    def _warn(self, text):
        dlg = Gtk.MessageDialog(
            self, Gtk.DialogFlags.MODAL, Gtk.MessageType.WARNING,
            Gtk.ButtonsType.OK, text,
        )
        dlg.run()
        dlg.destroy()

    def _poll(self):
        while True:
            try:
                line = self.log_queue.get_nowait()
                self._append_log(line)
            except queue.Empty:
                break
        while True:
            try:
                ev = self.event_queue.get_nowait()
                if ev[0] == "download":
                    self._on_download_done(ev[1], ev[2])
                elif ev[0] == "pdf":
                    self._on_pdf_done(ev[1], ev[2], ev[3] if len(ev) > 3 else None)
            except queue.Empty:
                break
        return True


def _fmt_mtime(ts):
    import datetime as _dt
    return _dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _open_path(path: Path):
    """用系统默认程序打开文件（PDF 等）。"""
    try:
        Gio.AppInfo.launch_default_for_uri(path.resolve().as_uri(), None)
    except Exception:  # pragma: no cover
        import subprocess
        subprocess.Popen(["xdg-open", str(path)])


def main():
    app = App()
    app.connect("destroy", Gtk.main_quit)
    app.show_all()
    Gtk.main()


if __name__ == "__main__":
    main()
