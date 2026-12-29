"""One SQLite file per knowledge scope. No prompt construction here."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sqlite3
import stat
import time
import unicodedata
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, Field


class KnowledgeEdit(BaseModel):
    key: str | None = None
    title: str | None = None
    content: str | None = None
    tags: list[str] | None = None
    category: str | None = None
    pinned: bool | None = None


class KnowledgeEntry(KnowledgeEdit):
    title: str
    content: str
    category: str = "knowledge"
    pinned: bool = False
    tags: list[str] = Field(default_factory=list)


_SEEDS = [
    ("bessel axicon", "轴锥镜与贝塞尔光束：工作距离和中继",
     "空气中平面入射、底角 α：偏转角 θ=asin(n sin α)−α。入射有效半径 r₁ 至 R 对应轴向区间 r₁/tan θ 至 R/tan θ，焦深约 (R−r₁)/tan θ。J₀² 第一暗环半径 2.405λ/(2π sin θ)，后焦面环半径约 f tan θ。理想 4f 中继横向倍率 |f₂/f₁|，同介质近轴纵向倍率为其平方；单透镜须按共轭距成像，不能将后焦面的角谱环当作物面像。"),
    ("zemax psf huygens", "Zemax 惠更斯 PSF 与 Strehl 校准",
     "本项目轴锥镜校准约定：先用 ≥50 µm 像面窗口，PARAXIAL OPD Mode = 0。按工作 F 数 WFNO 匹配参考衍射尺度，同一波长、瞳振幅与总能量归一化后比较实测与理想峰值。扩大窗口并加密采样验证收敛；50 µm 非普适阈值，贝塞尔束还需报告旁瓣与轴向长度。"),
    ("zemax pop sampling", "瞳面 Nyquist 采样与 POP 传播",
     "介质波长 λ、最大倾角 θ：瞳面步长 Δx < λ/(2 sin θ)，相邻相位差小于 π；边缘留空防 FFT 回卷。近场短距优先角谱法；远距且近轴可用 Fresnel，核对输出采样与窗口。分别加倍网格和扩大窗口，检查能量和主瓣是否稳定。"),
    ("lens aberration", "平凸与消色差透镜方向和球差",
     "平凸镜聚焦准直光时凸面向准直侧，反向扩束亦然。无限共轭正消色差镜通常强曲率面向准直侧，优先按厂商图纸和设计共轭安装。比较正反向边缘光线焦移；缩小入瞳可降低球差但会增加衍射斑。"),
    ("immersion dish", "样品池石英皿壁折射与水浸补偿",
     "会聚光中垂直插入厚 t 的平行石英板替换同厚环境介质，近轴焦点向下游移约 t(1−n环境/n石英)。空气、壁、水逐界面按 Snell 定律追迹；高 NA 时仅平移不能消球差，使用匹配盖玻片厚度的水浸物镜或校正环，并做轴向扫描。"),
    ("gaussian beam", "高斯光束束腰与扩束倍率",
     "以 1/e² 强度半径 w₀、介质波长 λ 计，zR=πw₀²/(M²λ)，w(z)=w₀√(1+(z/zR)²)，远场半角 M²λ/(πw₀)。准直入射薄透镜近轴聚焦 w₀≈M²λf/(πw入)。无焦扩束倍率 |f₂/f₁|，发散角按倒数缩小，检查通光口径。"),
    ("chromatic dispersion", "轴向色差、阿贝数与双胶合选型",
     "Vd=(nd−1)/(nF−nC)。普通正单透镜蓝光焦距较短；薄透镜接触近似下消色差条件 Φ₁/V₁+Φ₂/V₂≈0，Φ₁+Φ₂=1/f。选设计波段覆盖光源的双胶合镜，按实际玻璃、镀膜与共轭复核各波长最佳焦面及二级光谱。"),
    ("alignment troubleshooting", "实验光路对准与异常光斑排查",
     "先用前后两光阑定轴，再逐片插入并记录透射功率、焦前焦后斑形。单侧拖尾查偏心与倾斜彗差；焦前后长轴互换查像散；强环纹查孔径截光。轴锥镜尖端钝化会引入轴上干涉起伏，比较遮挡中心前后的轴向曲线。"),
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_entries(
 id TEXT PRIMARY KEY, key TEXT, title TEXT NOT NULL, content TEXT NOT NULL,
 tags_json TEXT NOT NULL DEFAULT '[]', category TEXT NOT NULL, source TEXT NOT NULL,
 pinned INTEGER NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(title,content,tags_json,category,key);
CREATE TRIGGER IF NOT EXISTS kb_add AFTER INSERT ON kb_entries BEGIN
 INSERT INTO kb_fts(rowid,title,content,tags_json,category,key)
 VALUES(new.rowid,new.title,new.content,new.tags_json,new.category,new.key);
END;
CREATE TRIGGER IF NOT EXISTS kb_edit AFTER UPDATE ON kb_entries BEGIN
 UPDATE kb_fts SET title=new.title,content=new.content,tags_json=new.tags_json,
 category=new.category,key=new.key WHERE rowid=old.rowid;
END;
CREATE TRIGGER IF NOT EXISTS kb_remove AFTER DELETE ON kb_entries BEGIN
 DELETE FROM kb_fts WHERE rowid=old.rowid;
END;
"""


def _norm(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _entry(row):
    item = dict(row)
    item.pop("relevance", None)
    item["tags"] = json.loads(item.pop("tags_json"))
    item["pinned"] = bool(item["pinned"])
    return item


_LINK_REPARSE_TAGS = (
    getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
    getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
)


def _expand_windows_short_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    tail: list[str] = []
    cur = path
    while True:
        try:
            os.lstat(cur)
            break
        except FileNotFoundError:
            if cur == cur.parent:
                return path
            tail.append(cur.name)
            cur = cur.parent
        except OSError:
            return path
    src = str(cur)
    kernel32 = ctypes.windll.kernel32
    size = max(260, len(src) + 64)
    while True:
        buf = ctypes.create_unicode_buffer(size)
        needed = kernel32.GetLongPathNameW(src, buf, size)
        if needed == 0:
            return path
        if needed < size:
            expanded = Path(buf.value)
            for part in reversed(tail):
                expanded = expanded / part
            return expanded
        size = needed + 1


def resolve_no_links(path: str | Path, error_message: str = "Invalid path") -> Path:
    raw = Path(path).absolute()
    if ".." in raw.parts:
        raise ValueError(error_message)
    for cur in (raw, *raw.parents):
        if cur == cur.parent:
            break
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(error_message) from exc
        if stat.S_ISLNK(st.st_mode) or (os.name == "nt" and getattr(st, "st_reparse_tag", 0) in _LINK_REPARSE_TAGS):
            raise ValueError(error_message)
    expected = _expand_windows_short_path(raw)
    resolved = raw.resolve()
    if os.name == "nt":
        if os.path.normcase(str(resolved)) != os.path.normcase(str(expected)):
            raise ValueError(error_message)
    elif resolved != expected:
        raise ValueError(error_message)
    return resolved


class KnowledgeStore:
    def __init__(self, path: Path, *, global_scope=False, vector_scorer=None):
        self.path = resolve_no_links(path, "Invalid knowledge path")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.vector_scorer = vector_scorer
        with self.connect() as db:
            if db.execute("PRAGMA user_version").fetchone()[0]:
                return
            db.executescript(_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0]:
                return
            legacy = self.path.with_name("memory.sqlite")
            if global_scope:
                for tags, title, content in _SEEDS:
                    key = "seed:" + tags.replace(" ", "-")
                    if not db.execute("SELECT 1 FROM kb_entries WHERE key=?", (key,)).fetchone():
                        self._save(db, dict(key=key, title=title, content=content, tags=tags.split(),
                                            category="optics", source="builtin", pinned=False))
            elif legacy.is_file() and legacy.stat().st_size and legacy.resolve() == legacy:
                with closing(sqlite3.connect(legacy.as_uri() + "?mode=ro", uri=True)) as old:
                    rows = old.execute("SELECT id,key,title,content,category,source,pinned,created_at,updated_at FROM memories")
                    db.executemany("""INSERT OR IGNORE INTO kb_entries
                        (id,key,title,content,category,source,pinned,created_at,updated_at)
                        VALUES(?,?,?,?,?,?,?,?,?)""", rows)
            db.execute("PRAGMA user_version=1")

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.create_function("norm", 1, _norm, deterministic=True)
            if self.vector_scorer:
                db.create_function("vector_score", 2, self.vector_scorer)
            yield db

    def tags(self):
        with self.connect() as db:
            return sorted({tag for row in db.execute("SELECT tags_json FROM kb_entries") for tag in json.loads(row[0])})

    def search(self, query="", *, tags=None, category=None, limit=100):
        query = query.strip()[:512]
        filters = ["(? IS NULL OR category=?)"]
        params = [category, category]
        for tag in tags or []:
            filters.append("EXISTS(SELECT 1 FROM json_each(kb_entries.tags_json) WHERE value=?)")
            params.append(tag.strip().lower())
        with self.connect() as db:
            sql = "SELECT * FROM kb_entries"
            order = "pinned DESC, updated_at DESC"
            if query:
                phrase = '"' + query.replace('"', '""') + '"'
                escaped = query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
                # Quoted FTS phrase for untrusted input; LIKE also finds substrings within CJK tokens.
                score = "coalesce(-hits.rank, 0)"
                params.insert(0, phrase)
                if self.vector_scorer:
                    score += " + vector_score(?,title||' '||content)"
                    params.insert(0, query)
                sql = f"""SELECT kb_entries.*, {score} AS relevance FROM kb_entries
                    LEFT JOIN (SELECT rowid AS rid, rank FROM kb_fts WHERE kb_fts MATCH ?) AS hits
                    ON hits.rid=kb_entries.rowid"""
                filters.append("""(relevance>0 OR (title||' '||content||' '||category||' '||tags_json||' '||
                                  coalesce(key,'')) LIKE ? ESCAPE '!')""")
                params.append("%" + escaped + "%")
                order = "pinned DESC, relevance DESC, updated_at DESC"
            where = " AND ".join(filters)
            rows = db.execute(f"{sql} WHERE {where} ORDER BY {order} LIMIT ?", [*params, limit])
            return [_entry(r) for r in rows]

    def get(self, entry_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM kb_entries WHERE id=?", (entry_id,)).fetchone()
            if not row:
                raise KeyError(entry_id)
            return _entry(row)

    def archive(self, facts):
        if not facts:
            return
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for fact in facts:
                data = dict(title=fact[:180], key=None, content=fact, category="knowledge",
                            tags=["compacted", "domain", "project-knowledge"], pinned=False, source="compaction")
                match = self._match(db, data)
                if not match or (match["source"] == "compaction" and match["content"] != fact):
                    self._save(db, data, match)

    def upsert(self, *, source="user", legacy=False, preserve_existing=False, **fields):
        data = KnowledgeEntry.model_validate(fields).model_dump()
        data["source"] = source
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            match = self._match(db, data)
            if match:
                if preserve_existing:
                    return _entry(match)
                data["key"] = data["key"] or match["key"]
                if legacy:
                    data["tags"] = json.loads(match["tags_json"])
            elif legacy:
                oldest = db.execute("""SELECT id,pinned FROM kb_entries WHERE source IN ('ai','user')
                    AND category IN ('goal','constraint','design','finding','preference','note')
                    ORDER BY pinned,updated_at LIMIT 200""").fetchall()
                if len(oldest) == 200:
                    if oldest[0]["pinned"]:
                        raise ValueError("项目已达到 200 条置顶记忆上限")
                    db.execute("DELETE FROM kb_entries WHERE id=?", (oldest[0]["id"],))
            return self._save(db, data, match)

    @staticmethod
    def _match(db, data):
        if data["key"]:
            return db.execute("SELECT * FROM kb_entries WHERE key=?", (data["key"].strip(),)).fetchone()
        return db.execute("SELECT * FROM kb_entries WHERE category=? AND norm(title)=?",
                          (data["category"], _norm(data["title"]))).fetchone()

    def update(self, entry_id, **fields):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM kb_entries WHERE id=?", (entry_id,)).fetchone()
            if not row:
                raise KeyError(entry_id)
            data = KnowledgeEntry.model_validate({**_entry(row), **fields}).model_dump()
            data["source"] = "user"
            if data["key"] and data["key"] != row["key"] and db.execute(
                    "SELECT 1 FROM kb_entries WHERE key=?", (data["key"].strip(),)).fetchone():
                raise ValueError("知识条目 key 已存在")
            return self._save(db, data, row)

    @staticmethod
    def _save(db, data, row=None):
        now = time.time()
        for name, size in (("title", 200), ("content", 1_048_576), ("category", 64), ("key", 160)):
            if name == "key" and data[name] is None:
                continue
            data[name] = data[name].strip()
            if not 0 < len(data[name]) <= size:
                raise ValueError(f"{name} 长度须为 1–{size}")
        tags = sorted({tag.strip().lower() for tag in data.pop("tags") if tag.strip()})
        if len(tags) > 64 or any(len(tag) > 80 for tag in tags):
            raise ValueError("标签过多或过长")
        data.update(id=row["id"] if row else uuid4().hex, tags_json=json.dumps(tags, ensure_ascii=False),
                    created_at=row["created_at"] if row else now, updated_at=now)
        db.execute("""INSERT INTO kb_entries VALUES
            (:id,:key,:title,:content,:tags_json,:category,:source,:pinned,:created_at,:updated_at)
            ON CONFLICT(id) DO UPDATE SET key=:key,title=:title,content=:content,tags_json=:tags_json,
            category=:category,source=:source,pinned=:pinned,updated_at=:updated_at""", data)
        return _entry(data)

    def delete(self, entry_id):
        with self.connect() as db:
            return bool(db.execute("DELETE FROM kb_entries WHERE id=?", (entry_id,)).rowcount)

    def import_file(self, filename, raw):
        file = Path(filename)
        ext = file.suffix.lower()
        if ext == ".pdf":
            if not raw or not raw.lstrip()[:8].startswith(b"%PDF-"):
                raise ValueError("无效 PDF 文件头")
            from .web_catalog import _extract_pdf_text
            text, engine = _extract_pdf_text(raw, max_chars=250_000, max_pages=40)
            if not text.strip():
                raise ValueError("未能从该 PDF 中提取到可读文本（可能为纯扫描图片版，建议作为聊天附件上传给 AI 或先做 OCR）")
            title = file.stem.strip()[:200] or "导入文献"
            body = f"来源文件：{file.name}（提取引擎：{engine}）\n\n{text.strip()}"
            return self.upsert(
                key="lit:pdf:" + hashlib.sha256(raw).hexdigest()[:16],
                preserve_existing=True,
                title=title,
                content=body,
                category="literature",
                tags=["literature", "pdf"],
                source="import",
            )
        if ext not in (".md", ".txt"):
            raise ValueError("只支持 .pdf / .md / .txt")
        return self.upsert(title=file.stem, content=raw.decode("utf-8-sig"), source="import")
