"""Project-scoped binary storage. User filenames are display metadata only."""
import base64
import csv
import hashlib
import io
import json
import re
import time
from pathlib import Path
from threading import RLock
from uuid import uuid4

from .compare import atomic_json
from .web_catalog import _extract_pdf_text

MAX_BYTES = 15 * 1024 * 1024
INLINE_BYTES = 8 * 1024 * 1024
_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".bmp": "image/bmp", ".tif": "image/tiff", ".tiff": "image/tiff",
    ".webp": "image/webp", ".gif": "image/gif", ".csv": "text/csv",
    ".tsv": "text/tab-separated-values", ".txt": "text/plain", ".md": "text/markdown",
    ".json": "application/json", ".pdf": "application/pdf", ".zmx": "text/plain",
}
_MAGIC = {"image/png": (b"\x89PNG\r\n\x1a\n",), "image/jpeg": (b"\xff\xd8\xff",),
          "image/bmp": (b"BM",), "image/tiff": (b"II*\0", b"MM\0*"),
          "image/gif": (b"GIF87a", b"GIF89a"), "image/webp": (b"RIFF",)}


def _validate_image(data, mime):
    if not data.startswith(_MAGIC[mime]) or (mime == "image/webp" and data[8:12] != b"WEBP"):
        raise ValueError("图片格式与扩展名不匹配")


def _decode(data):
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _preview(data, ext, kind):
    if kind == "pdf":
        return _extract_pdf_text(data, max_chars=4000, max_pages=8)[0]
    if kind == "image":
        return ""
    text = _decode(data)
    if kind != "csv":
        return text[:4000]
    rows = csv.reader(io.StringIO(text), delimiter="\t" if ext == ".tsv" else ",")
    try:
        header = next(rows, [])
        sample, count = [], 0
        for count, row in enumerate(rows, 1):
            if count <= 30:
                sample.append(" | ".join(row)[:110])
    except csv.Error as exc:
        raise ValueError(f"CSV: {exc}") from exc
    return f"rows: {count}\nheader: {' | '.join(header)[:500]}\n" + "\n".join(sample)


class AttachmentStore:
    def __init__(self, root: Path, lock=None):
        self.root = Path(root).resolve()
        self.lock = lock or RLock()

    def _path(self, pid, name):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", pid):
            raise ValueError("Invalid project ID")
        if name != "index.json" and not re.fullmatch("[0-9a-f]{32}", name):
            raise ValueError("Invalid attachment ID")
        path = self.root / pid / "attachments" / name
        if path.resolve() != path:
            raise ValueError("Invalid attachment path")
        return path

    def list(self, project_id):
        with self.lock:
            path = self._path(project_id, "index.json")
            return json.loads(path.read_text("utf8")) if path.exists() else []

    @staticmethod
    def describe(name, data):
        if not name or len(name.encode()) > 240 or re.search(r'[\x00-\x1f\x7f\\/:*?"<>|]', name):
            raise ValueError("Invalid filename")
        ext = Path(name).suffix.lower()
        mime = _TYPES.get(ext)
        if not mime or name.startswith(".") or name != name.strip() or Path(name).is_reserved():
            raise ValueError("不支持该文件名或类型")
        if not 0 < len(data) <= MAX_BYTES:
            raise ValueError("附件须非空且不超过 15 MB")
        if mime in _MAGIC:
            _validate_image(data, mime)
            kind = "image"
        else:
            if ext == ".pdf" and not data.lstrip().startswith(b"%PDF-"):
                raise ValueError("无效 PDF 文件头")
            kind = {".csv": "csv", ".tsv": "csv", ".zmx": "zmx", ".pdf": "pdf"}.get(ext, "text")
        return dict(name=name, media_type=mime, kind=kind, size_bytes=len(data),
                    sha256=hashlib.sha256(data).hexdigest(), preview_text=_preview(data, ext, kind))

    def upload(self, project_id, name, data):
        item = dict(id=uuid4().hex, created_at=time.time(), **self.describe(name, data))
        with self.lock:
            items = self.list(project_id)
            if len(items) >= 60:
                raise ValueError("每个项目最多 60 个附件")
            path = self._path(project_id, item["id"])
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as fp:
                fp.write(data)
            try:
                atomic_json(self._path(project_id, "index.json"), items + [item])
            except Exception:
                path.unlink()
                raise
        return item

    def get(self, project_id, att_id):
        if not re.fullmatch("[0-9a-f]{32}", att_id):
            raise ValueError("Invalid attachment ID")
        for item in self.list(project_id):
            if item["id"] == att_id:
                return item
        raise KeyError("未找到项目附件")

    def content(self, project_id, att_id):
        with self.lock:
            item = self.get(project_id, att_id)
            path = self._path(project_id, att_id)
            if not path.is_file() or path.stat().st_size > MAX_BYTES:
                raise ValueError("附件丢失或过大")
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != item["sha256"]:
                raise ValueError("附件校验失败")
            if item["kind"] == "image":
                _validate_image(data, item["media_type"])
            return item, data

    def to_image_data_url(self, project_id, att_id):
        item, data = self.content(project_id, att_id)
        if item["kind"] != "image" or len(data) > INLINE_BYTES:
            raise ValueError("仅支持不超过 8 MB 的图片输入")
        return f"data:{item['media_type']};base64," + base64.b64encode(data).decode("ascii")

    def text(self, project_id, att_id):
        item, data = self.content(project_id, att_id)
        if item["kind"] == "image":
            raise ValueError("图片不支持文本读取")
        if item["kind"] == "pdf":
            return _extract_pdf_text(data, max_chars=1_000_000, max_pages=40)[0]
        return _decode(data)

    def delete(self, project_id, att_id):
        with self.lock:
            self.get(project_id, att_id)
            path = self._path(project_id, att_id)
            items = [a for a in self.list(project_id) if a["id"] != att_id]
            atomic_json(self._path(project_id, "index.json"), items)
            path.unlink(missing_ok=True)
