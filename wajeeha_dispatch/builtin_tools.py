"""Built-in tools (run inside the app, no external program needed).

Add your own: write a function f(ctx) -> str and register it with @builtin("name"), or just drop a config in
configs/ that points at an external program. ctx has: inputs (list of paths), input (first path), args, out_dir.
"""
from __future__ import annotations

import os
import re
import zipfile

from . import archives
from .textclean import html_to_text
from .tools import ToolError
from .util import ext_of, safe_name, unique_path

BUILTINS: dict = {}


def builtin(name: str):
    def deco(fn):
        BUILTINS[name] = fn
        return fn
    return deco


def builtin_names() -> set:
    return set(BUILTINS)


def _pil():
    try:
        from PIL import Image, ImageOps  # type: ignore
        return Image, ImageOps
    except ImportError as exc:
        raise ToolError("image tools need Pillow (pip install Pillow)") from exc


def _out(ctx, stem: str, ext: str) -> str:
    return unique_path(ctx.out_dir, safe_name(stem + ext))


@builtin("image_convert")
def image_convert(ctx) -> str:
    Image, ImageOps = _pil()
    fmt = str(ctx.args.get("format", "png")).lower().lstrip(".")
    fmt = {"jpeg": "jpg"}.get(fmt, fmt)
    pil_format = {"jpg": "JPEG", "png": "PNG", "webp": "WEBP", "bmp": "BMP", "gif": "GIF", "tiff": "TIFF", "tif": "TIFF"}.get(fmt)
    if not pil_format:
        raise ToolError(f"unsupported target format '{fmt}'")
    quality = int(ctx.args.get("quality", 90))
    try:
        with Image.open(ctx.input) as img:
            img = ImageOps.exif_transpose(img)
            if pil_format == "JPEG" and img.mode not in ("RGB", "L"):
                background = Image.new("RGB", img.size, (255, 255, 255))
                rgba = img.convert("RGBA")
                background.paste(rgba, mask=rgba.split()[-1])
                img = background
            elif pil_format in ("BMP",) and img.mode == "RGBA":
                img = img.convert("RGB")
            stem = os.path.splitext(os.path.basename(ctx.input))[0]
            target = _out(ctx, stem, "." + fmt)
            save_kwargs = {"quality": quality} if pil_format in ("JPEG", "WEBP") else {}
            img.save(target, pil_format, **save_kwargs)
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"cannot convert image: {exc}")
    return f"converted to {os.path.basename(target)}"


@builtin("image_to_icon")
def image_to_icon(ctx) -> str:
    Image, ImageOps = _pil()
    raw = str(ctx.args.get("sizes", "16,32,48,256"))
    sizes = sorted({int(s) for s in re.findall(r"\d+", raw) if 8 <= int(s) <= 256}) or [16, 32, 48, 256]
    try:
        with Image.open(ctx.input) as img:
            img = ImageOps.exif_transpose(img).convert("RGBA")
            side = max(img.size)
            square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
            square.paste(img, ((side - img.width) // 2, (side - img.height) // 2))
            stem = os.path.splitext(os.path.basename(ctx.input))[0]
            target = _out(ctx, stem, ".ico")
            square.save(target, format="ICO", sizes=[(s, s) for s in sizes])
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"cannot create icon: {exc}")
    return f"created {os.path.basename(target)} ({', '.join(str(s) for s in sizes)} px)"


def _docx_text(path: str) -> str:
    try:
        with zipfile.ZipFile(path) as zf:
            xml = zf.read("word/document.xml").decode("utf-8", "replace")
    except (KeyError, zipfile.BadZipFile) as exc:
        raise ToolError(f"not a valid .docx: {exc}")
    paragraphs = []
    for para in re.findall(r"<w:p[ >].*?</w:p>", xml, flags=re.S):
        para = para.replace("<w:tab/>", "\t").replace("<w:br/>", "\n")
        text = "".join(re.findall(r"<w:t[^>]*>(.*?)</w:t>", para, flags=re.S))
        text = (text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
                .replace("&quot;", '"').replace("&apos;", "'"))
        paragraphs.append(text)
    return "\n\n".join(p for p in paragraphs if p.strip())


def _pdf_text(path: str) -> str:
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError as exc:
        raise ToolError("PDF text extraction needs pypdf (pip install pypdf)") from exc
    try:
        reader = PdfReader(path)
        if reader.is_encrypted:
            raise ToolError("the PDF is password-protected")
        pages = [(p.extract_text() or "").strip() for p in reader.pages]
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"cannot read PDF: {exc}")
    text = "\n\n".join(p for p in pages if p)
    if not text.strip():
        raise ToolError("no text found in the PDF (it may be a scan)")
    return text


@builtin("text_extract")
def text_extract(ctx) -> str:
    ext = ext_of(ctx.input)
    fmt = str(ctx.args.get("format", "md")).lower()
    if ext == ".docx":
        text = _docx_text(ctx.input)
    elif ext == ".pdf":
        text = _pdf_text(ctx.input)
    elif ext in (".html", ".htm"):
        with open(ctx.input, "r", encoding="utf-8", errors="replace") as fh:
            text = html_to_text(fh.read())
    elif ext in (".txt", ".md", ".csv", ".json", ".xml", ".log", ".rtf"):
        with open(ctx.input, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    else:
        raise ToolError(f"cannot extract text from {ext or 'this file type'}")
    target = _out(ctx, os.path.splitext(os.path.basename(ctx.input))[0], "." + ("txt" if fmt == "txt" else "md"))
    with open(target, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text.strip() + "\n")
    return f"extracted {len(text):,} characters to {os.path.basename(target)}"


@builtin("create_zip")
def create_zip(ctx) -> str:
    name = safe_name(str(ctx.args.get("name") or "files"), default="files")
    if name.lower().endswith(".zip"):
        name = name[:-4]
    target = unique_path(ctx.out_dir, name + ".zip")
    archives.create_zip(ctx.inputs, target)
    return f"zipped {len(ctx.inputs)} file(s) into {os.path.basename(target)}"


@builtin("extract_archive")
def extract_archive(ctx) -> str:
    notes: list = []
    try:
        files = archives.extract_archive(ctx.input, ctx.out_dir, ctx.limits or archives.Limits(), notes)
    except archives.ArchiveError as exc:
        raise ToolError(str(exc))
    return f"extracted {len(files)} file(s)"
