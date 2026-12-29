"""SQLite stock lens catalog & fuzzy lab search service."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from .models import CatalogRef, ElementSpec, SurfaceSegment
from .zmf_parser import ParsedLensRecord, parse_zmf_file, parse_zmx_prescription

DEFAULT_STOCKCAT_DIR = Path(
    os.environ.get("ZEMAX_STOCKCAT_DIR", str(Path.home() / "Documents" / "Zemax" / "Stockcat"))
)
PRIORITY_ZMF_FILES = [
    "THORLABS.ZMF",
    "EDMUND OPTICS.ZMF",
    "DaHeng Optics.ZMF",
    "OPTOSIGMA.ZMF",
    "NEWPORT CORP.ZMF",
    "CVI MELLES GRIOT.ZMF",
    "LINOS PHOTONICS.ZMF",
    "ASPHERICON.ZMF",
    "OPTOTUNE.ZMF",
]

CATEGORY_LABELS_ZH = {
    "axicon": "轴锥镜",
    "plano_convex": "平凸透镜",
    "biconvex": "双凸透镜",
    "plano_concave": "平凹透镜",
    "biconcave": "双凹透镜",
    "meniscus": "弯月透镜",
    "achromat": "消色差双胶合",
    "asphere": "非球面透镜",
    "cylindrical": "柱面透镜",
    "mirror": "反射镜",
    "window": "平板/窗口",
    "other": "其他光学件",
}


def _build_builtin_axicon_records() -> list[ParsedLensRecord]:
    """Curated built-in lab axicon models (singlets + achromatic cemented axicons) for immediate testing."""
    records: list[ParsedLensRecord] = []

    def _single_axicon(
        part_no: str,
        name: str,
        base_deg: float,
        dia_mm: float,
        thick_mm: float,
        glass: str,
        catalogs: list[str],
    ) -> ParsedLensRecord:
        a1 = -math.tan(math.radians(base_deg))
        semi = dia_mm / 2.0
        surfs = [
            SurfaceSegment(
                surf_type="standard",
                thickness_after_mm=thick_mm,
                glass_after=glass,
                semi_dia_mm=semi,
                comment=f"{part_no} Plano",
            ),
            SurfaceSegment(
                surf_type="oddasph",
                asphere_coeffs={"a1": round(a1, 10)},
                semi_dia_mm=semi,
                comment=f"{part_no} Cone {base_deg}deg",
            ),
        ]
        sha = hashlib.sha256(f"builtin:{part_no}".encode("utf-8")).hexdigest()[:16]
        return ParsedLensRecord(
            vendor="OPTICBENCH_LAB",
            part_no=part_no,
            name=name,
            category="axicon",
            shape="axicon",
            num_elements=1,
            efl_mm=None,
            bfl_mm=None,
            diameter_mm=dia_mm,
            center_thickness_mm=thick_mm,
            primary_glass=glass,
            glasses=[glass],
            catalogs=catalogs,
            ref_wavelength_um=0.532,
            wavelengths_um=[0.405, 0.532, 0.660],
            surfaces=surfs,
            supported=True,
            unsupported_reason="",
            fidelity="exact_vendor",
            source_file="builtin_axicon_pack",
            source_sha256=sha,
        )

    # 1-5: Standard single-element UVFS & N-BK7 axicons across common lab angles
    records.extend(
        [
            _single_axicon(
                "OB-AX-UVFS-05D",
                "0.5° 熔石英单片轴锥镜 Ø25.4mm（长无衍射景深）",
                0.5, 25.4, 5.0, "SILICA", ["MISC"],
            ),
            _single_axicon(
                "OB-AX-UVFS-1D",
                "1.0° 熔石英单片轴锥镜 Ø25.4mm（可见/紫外通用）",
                1.0, 25.4, 5.0, "SILICA", ["MISC"],
            ),
            _single_axicon(
                "OB-AX-UVFS-2D",
                "2.0° 熔石英单片轴锥镜 Ø25.4mm（标准贝塞尔测试）",
                2.0, 25.4, 5.44, "SILICA", ["MISC"],
            ),
            _single_axicon(
                "OB-AX-UVFS-5D",
                "5.0° 熔石英单片轴锥镜 Ø25.4mm（紧凑细主瓣）",
                5.0, 25.4, 6.0, "SILICA", ["MISC"],
            ),
            _single_axicon(
                "OB-AX-BK7-10D",
                "10.0° N-BK7 陡角单片轴锥镜 Ø25.4mm（高 NA 光环）",
                10.0, 25.4, 7.0, "N-BK7", ["SCHOTT"],
            ),
        ]
    )

    # 6: 2-element cemented achromatic axicon (CAF2 / BAF2, Ø12.7mm)
    records.append(
        ParsedLensRecord(
            vendor="OPTICBENCH_LAB",
            part_no="OB-AX-ACHRO2-127",
            name="2片消色差胶合轴锥镜 (CaF2/BaF2) Ø12.7mm",
            category="axicon",
            shape="axicon_doublet",
            num_elements=2,
            efl_mm=None,
            bfl_mm=None,
            diameter_mm=12.7,
            center_thickness_mm=10.0,
            primary_glass="CAF2",
            glasses=["CAF2", "BAF2"],
            catalogs=["MISC", "SCHOTT"],
            ref_wavelength_um=0.532,
            wavelengths_um=[0.405, 0.532, 0.660],
            surfaces=[
                SurfaceSegment(surf_type="standard", thickness_after_mm=5.0, glass_after="CAF2", semi_dia_mm=6.35, comment="Achro2 Front"),
                SurfaceSegment(surf_type="oddasph", thickness_after_mm=5.0, glass_after="BAF2", asphere_coeffs={"a1": -0.7494695469}, semi_dia_mm=6.35, comment="Achro2 Cemented Cone"),
                SurfaceSegment(surf_type="oddasph", asphere_coeffs={"a1": -0.1681431909}, semi_dia_mm=6.35, comment="Achro2 Exit Cone"),
            ],
            supported=True,
            unsupported_reason="",
            fidelity="exact_vendor",
            source_file="builtin_axicon_pack",
            source_sha256=hashlib.sha256(b"builtin:OB-AX-ACHRO2-127").hexdigest()[:16],
        )
    )

    # 7: 3-element cemented achromatic axicon (H-FK95N / H-ZF73 / F7, Ø12.7mm)
    records.append(
        ParsedLensRecord(
            vendor="OPTICBENCH_LAB",
            part_no="OB-AX-ACHRO3-127",
            name="3片宽波段消色差胶合轴锥镜 (H-FK95N/H-ZF73/F7) Ø12.7mm",
            category="axicon",
            shape="axicon_triplet",
            num_elements=3,
            efl_mm=None,
            bfl_mm=None,
            diameter_mm=12.7,
            center_thickness_mm=22.71,
            primary_glass="H-FK95N",
            glasses=["H-FK95N", "H-ZF73", "F7"],
            catalogs=["CDGM", "SCHOTT"],
            ref_wavelength_um=0.532,
            wavelengths_um=[0.405, 0.532, 0.660],
            surfaces=[
                SurfaceSegment(surf_type="standard", thickness_after_mm=10.0, glass_after="H-FK95N", semi_dia_mm=6.35, comment="Achro3 Front"),
                SurfaceSegment(surf_type="oddasph", thickness_after_mm=8.70914312, glass_after="H-ZF73", asphere_coeffs={"a1": -0.8945000066}, semi_dia_mm=6.35, comment="Achro3 Cone 1"),
                SurfaceSegment(surf_type="oddasph", thickness_after_mm=4.00000069, glass_after="F7", asphere_coeffs={"a1": -1.1651706671}, semi_dia_mm=6.35, comment="Achro3 Cone 2"),
                SurfaceSegment(surf_type="oddasph", asphere_coeffs={"a1": -0.22028992}, semi_dia_mm=6.35, comment="Achro3 Exit Cone"),
            ],
            supported=True,
            unsupported_reason="",
            fidelity="exact_vendor",
            source_file="builtin_axicon_pack",
            source_sha256=hashlib.sha256(b"builtin:OB-AX-ACHRO3-127").hexdigest()[:16],
        )
    )
    return records


class _AutoCloseConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()


class CatalogDB:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self.ensure_builtin_axicons()

    def ensure_builtin_axicons(self) -> None:
        """Reclassify existing vendor axicons to category='axicon' and seed built-in lab axicons."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE lenses
                SET category = 'axicon'
                WHERE category != 'axicon'
                  AND (UPPER(name) LIKE '%AXICON%' OR name LIKE '%轴锥%' OR surfaces_json LIKE '%"oddasph"%')
                """
            )
            conn.commit()
        self.upsert_records(_build_builtin_axicon_records())

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, factory=_AutoCloseConnection)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lenses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vendor TEXT NOT NULL,
                    part_no TEXT NOT NULL,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    shape TEXT NOT NULL,
                    num_elements INTEGER NOT NULL,
                    efl_mm REAL,
                    bfl_mm REAL,
                    diameter_mm REAL,
                    center_thickness_mm REAL,
                    primary_glass TEXT,
                    glasses_json TEXT NOT NULL,
                    catalogs_json TEXT NOT NULL,
                    ref_wavelength_um REAL,
                    wavelengths_json TEXT NOT NULL,
                    surfaces_json TEXT NOT NULL,
                    supported INTEGER NOT NULL,
                    unsupported_reason TEXT,
                    fidelity TEXT NOT NULL,
                    source_file TEXT,
                    source_sha256 TEXT,
                    UNIQUE(vendor, part_no)
                );
                CREATE INDEX IF NOT EXISTS idx_lenses_cat_efl ON lenses(category, efl_mm, diameter_mm);
                CREATE INDEX IF NOT EXISTS idx_lenses_vendor ON lenses(vendor, supported);
                CREATE INDEX IF NOT EXISTS idx_lenses_part ON lenses(part_no);
                CREATE TABLE IF NOT EXISTS catalog_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    def get_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM catalog_meta WHERE key=?", (key,)).fetchone()
            return str(row[0]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO catalog_meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            conn.commit()

    def non_builtin_count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM lenses WHERE vendor != 'OPTICBENCH_LAB'").fetchone()
            return int(row[0]) if row else 0

    def upsert_records(self, records: list[ParsedLensRecord]) -> tuple[int, int]:
        supported_cnt = 0
        unsupported_cnt = 0
        rows = []
        for r in records:
            if r.supported:
                supported_cnt += 1
            else:
                unsupported_cnt += 1
            rows.append(
                (
                    r.vendor,
                    r.part_no,
                    r.name,
                    r.category,
                    r.shape,
                    r.num_elements,
                    r.efl_mm,
                    r.bfl_mm,
                    r.diameter_mm,
                    r.center_thickness_mm,
                    r.primary_glass,
                    json.dumps(r.glasses, ensure_ascii=False),
                    json.dumps(r.catalogs, ensure_ascii=False),
                    r.ref_wavelength_um,
                    json.dumps(r.wavelengths_um),
                    json.dumps([s.model_dump() for s in r.surfaces], ensure_ascii=False),
                    1 if r.supported else 0,
                    r.unsupported_reason,
                    r.fidelity,
                    r.source_file,
                    r.source_sha256,
                )
            )
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO lenses (
                    vendor, part_no, name, category, shape, num_elements,
                    efl_mm, bfl_mm, diameter_mm, center_thickness_mm,
                    primary_glass, glasses_json, catalogs_json,
                    ref_wavelength_um, wavelengths_json, surfaces_json,
                    supported, unsupported_reason, fidelity, source_file, source_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(vendor, part_no) DO UPDATE SET
                    name=excluded.name,
                    category=excluded.category,
                    shape=excluded.shape,
                    num_elements=excluded.num_elements,
                    efl_mm=excluded.efl_mm,
                    bfl_mm=excluded.bfl_mm,
                    diameter_mm=excluded.diameter_mm,
                    center_thickness_mm=excluded.center_thickness_mm,
                    primary_glass=excluded.primary_glass,
                    glasses_json=excluded.glasses_json,
                    catalogs_json=excluded.catalogs_json,
                    ref_wavelength_um=excluded.ref_wavelength_um,
                    wavelengths_json=excluded.wavelengths_json,
                    surfaces_json=excluded.surfaces_json,
                    supported=excluded.supported,
                    unsupported_reason=excluded.unsupported_reason,
                    fidelity=excluded.fidelity,
                    source_file=excluded.source_file,
                    source_sha256=excluded.source_sha256
                """,
                rows,
            )
        return supported_cnt, unsupported_cnt

    def ingest_zmf(self, zmf_path: Path, vendor: str | None = None) -> dict[str, Any]:
        records = parse_zmf_file(zmf_path, vendor=vendor)
        sup, unsup = self.upsert_records(records)
        return {
            "file": zmf_path.name,
            "vendor": vendor or zmf_path.stem,
            "total": len(records),
            "supported": sup,
            "unsupported": unsup,
        }

    def ingest_zmx_bytes(self, filename: str, raw_bytes: bytes, vendor: str = "USER_CUSTOM") -> dict[str, Any]:
        sha = hashlib.sha256(raw_bytes).hexdigest()
        if raw_bytes.startswith(b"\xff\xfe") or raw_bytes.startswith(b"\xfe\xff"):
            zmx_text = raw_bytes.decode("utf-16", errors="replace")
        else:
            try:
                zmx_text = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError:
                zmx_text = raw_bytes.decode("latin1", errors="replace")
        part_no = Path(filename).stem
        rec = parse_zmx_prescription(
            zmx_text,
            vendor=vendor,
            part_no=part_no,
            source_file=filename,
            source_sha256=sha,
            fidelity="user_zmx",
        )
        self.upsert_records([rec])
        return self.row_to_item(self.get_by_vendor_part(vendor, part_no))  # type: ignore[arg-type]

    @staticmethod
    def _resolve_stockcat_targets(
        stockcat_dir: Path = DEFAULT_STOCKCAT_DIR,
        only_files: list[str] | None = None,
    ) -> list[Path]:
        if not stockcat_dir.exists():
            return []
        targets = (
            [stockcat_dir / name for name in only_files if (stockcat_dir / name).exists()]
            if only_files
            else list(stockcat_dir.glob("*.ZMF"))
        )
        # Skip duplicate mirror catalog if OPTOSIGMA.ZMF is already present
        names_upper = {p.name.upper() for p in targets}
        if "OPTOSIGMA.ZMF" in names_upper:
            targets = [p for p in targets if p.name.upper() != "SIGMA KOKI.ZMF"]
        return sorted(targets, key=lambda p: p.name.upper())

    def ingest_stockcat_dir(
        self,
        stockcat_dir: Path = DEFAULT_STOCKCAT_DIR,
        only_files: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        targets = self._resolve_stockcat_targets(stockcat_dir, only_files)
        if not targets:
            return []

        summary = []
        for zmf_path in targets:
            try:
                summary.append(self.ingest_zmf(zmf_path))
            except Exception as exc:
                summary.append({"file": zmf_path.name, "error": str(exc)})
        return summary

    def auto_ingest_stockcat_once(
        self,
        stockcat_dir: Path = DEFAULT_STOCKCAT_DIR,
        only_files: list[str] | None = None,
    ) -> dict[str, Any]:
        """Auto-ingest stock ZMF catalogs on first run when only built-in axicons exist.

        Persists the sorted file signature only after clean completion or deterministic
        format/corruption errors, so transient I/O errors remain retryable on next startup
        while unchanged corrupt/empty files are not re-parsed on every launch.
        """
        if self.non_builtin_count() > 0:
            return {"skipped": True, "reason": "already_populated", "summary": []}
        targets = self._resolve_stockcat_targets(stockcat_dir, only_files)
        if not targets:
            return {"skipped": True, "reason": "no_stockcat_files", "summary": []}
        sig_entries: list[list[Any]] = []
        for zmf_path in targets:
            try:
                st = zmf_path.stat()
            except OSError as exc:
                return {
                    "skipped": False,
                    "transient_error": True,
                    "summary": [{"file": zmf_path.name, "error": str(exc), "transient": True}],
                }
            sig_entries.append([zmf_path.name.upper(), int(st.st_mtime_ns), int(st.st_size)])
        sig = hashlib.sha256(json.dumps(sig_entries, separators=(",", ":")).encode("utf-8")).hexdigest()
        if self.get_meta("stockcat_auto_ingest_sig") == sig:
            return {"skipped": True, "reason": "unchanged_signature", "signature": sig, "summary": []}

        summary: list[dict[str, Any]] = []
        transient_error = False
        for zmf_path in targets:
            try:
                summary.append(self.ingest_zmf(zmf_path))
            except (OSError, sqlite3.Error) as exc:
                transient_error = True
                summary.append({"file": zmf_path.name, "error": str(exc), "transient": True})
            except Exception as exc:
                summary.append({"file": zmf_path.name, "error": str(exc), "transient": False})

        if not transient_error:
            self.set_meta("stockcat_auto_ingest_sig", sig)
        return {
            "skipped": False,
            "transient_error": transient_error,
            "signature": sig,
            "summary": summary,
        }

    def ingest_catalog_upload(self, filename: str, raw_bytes: bytes, staging_dir: Path) -> dict[str, Any]:
        """Validate the entire upload before writing any model to the catalog."""
        import io
        import zipfile

        remaining = 96 * 1024 * 1024
        count = 0
        models: list[tuple[str, bytes, str]] = []

        def collect(path: str, data: bytes, depth: int) -> None:
            nonlocal remaining, count
            name = Path(path).name
            suffix = Path(name).suffix.lower()
            if not name or ":" in name or Path(name).is_reserved():
                raise ValueError("无效的镜头库文件名")
            if suffix in (".zmf", ".zmx"):
                models.append((name, data, path))
                return
            if suffix != ".zip":
                raise ValueError("仅支持 .zmx、.zmf 或最多嵌套一层的 .zip")
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    count += 1
                    if count > 2000:
                        raise ValueError("压缩包文件数超过 2000")
                    inner = Path(info.filename).name
                    ext = Path(inner).suffix.lower()
                    if inner.startswith(".") or ext not in (".zmf", ".zmx", ".zip"):
                        continue
                    if ext == ".zip" and depth >= 1:
                        raise ValueError("ZIP 最多嵌套一层")
                    limit = min(remaining, {".zmf": 32, ".zmx": 4, ".zip": 96}[ext] * 1024 * 1024)
                    if info.file_size > limit:
                        raise ValueError(f"压缩包成员 {inner} 解压体积超过安全上限")
                    payload = bytearray()
                    with archive.open(info) as stream:
                        while chunk := stream.read(65536):
                            if len(payload) + len(chunk) > limit:
                                raise ValueError("实际解压字节超限")
                            payload.extend(chunk)
                    remaining -= len(payload)
                    collect(path + "/" + info.filename, bytes(payload), depth + 1)

        collect(Path(filename).name, raw_bytes, 0)
        if not models:
            raise ValueError("压缩包中未找到任何 .ZMF 或 .zmx 镜头库文件")
        results: list[dict[str, Any]] = []
        for name, data, path in models:
            if name.lower().endswith(".zmf"):
                staging_dir.mkdir(parents=True, exist_ok=True)
                dest = staging_dir / name
                dest.write_bytes(data)
                results.append(self.ingest_zmf(dest))
                continue
            _vendor_map = {
                "thorlabs": "THORLABS",
                "edmund": "EDMUND OPTICS",
                "asphericon": "ASPHERICON",
                "newport": "NEWPORT CORP",
                "eksma": "EKSMA OPTICS",
                "optosigma": "OPTOSIGMA",
                "linos": "LINOS PHOTONICS",
                "cvi": "CVI MELLES GRIOT",
                "ross": "ROSS OPTICAL",
            }
            brand = re.search(r"thorlabs|edmund|asphericon|newport|eksma|optosigma|linos|cvi|ross", path, re.I)
            vendor = _vendor_map[brand[0].lower()] if brand else "USER_CUSTOM"
            if not brand and re.search(r"(?<![A-Z0-9])(?:AXN?|L[ABCDEFJK]|ACA?|ACL|ALN?|LBF|LAF)\d{3,}", path, re.I):
                vendor = "THORLABS"
            item = self.ingest_zmx_bytes(name, data, vendor=vendor)
            supported = int(bool(item.get("supported")))
            results.append({"file": name, "vendor": vendor, "total": 1,
                            "supported": supported, "unsupported": 1 - supported})

        total_rec = sum(int(r.get("total", 0)) for r in results)
        sup_rec = sum(int(r.get("supported", 0)) for r in results)
        return {
            "files": results,
            "total": total_rec,
            "supported": sup_rec,
            "stats": self.stats(),
        }

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM lenses").fetchone()[0]
            supported = conn.execute("SELECT COUNT(*) FROM lenses WHERE supported=1").fetchone()[0]
            vendors = [
                {"vendor": r[0], "supported": r[1], "total": r[2]}
                for r in conn.execute(
                    "SELECT vendor, SUM(supported), COUNT(*) FROM lenses GROUP BY vendor ORDER BY SUM(supported) DESC"
                ).fetchall()
            ]
            categories = [
                {
                    "category": r[0],
                    "label": CATEGORY_LABELS_ZH.get(r[0], r[0]),
                    "count": r[1],
                }
                for r in conn.execute(
                    "SELECT category, COUNT(*) FROM lenses WHERE supported=1 GROUP BY category ORDER BY COUNT(*) DESC"
                ).fetchall()
            ]
        return {
            "total": total,
            "supported": supported,
            "vendors": vendors,
            "categories": categories,
        }

    def get_by_vendor_part(self, vendor: str, part_no: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM lenses WHERE vendor=? AND part_no=?",
                (vendor, part_no),
            ).fetchone()

    def get_by_id(self, lens_id: int) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM lenses WHERE id=?", (lens_id,)).fetchone()

    def row_to_item(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "vendor": row["vendor"],
            "part_no": row["part_no"],
            "name": row["name"],
            "category": row["category"],
            "category_label": CATEGORY_LABELS_ZH.get(row["category"], row["category"]),
            "shape": row["shape"],
            "num_elements": row["num_elements"],
            "efl_mm": row["efl_mm"],
            "bfl_mm": row["bfl_mm"],
            "diameter_mm": row["diameter_mm"],
            "center_thickness_mm": row["center_thickness_mm"],
            "primary_glass": row["primary_glass"],
            "glasses": json.loads(row["glasses_json"]),
            "catalogs": json.loads(row["catalogs_json"]),
            "ref_wavelength_um": row["ref_wavelength_um"],
            "wavelengths_um": json.loads(row["wavelengths_json"]),
            "surfaces": json.loads(row["surfaces_json"]),
            "supported": bool(row["supported"]),
            "unsupported_reason": row["unsupported_reason"] or "",
            "fidelity": row["fidelity"],
            "source_file": row["source_file"] or "",
            "source_sha256": row["source_sha256"] or "",
        }

    def to_element_spec(
        self,
        row: sqlite3.Row,
        *,
        element_id: str,
        spacing_before_mm: float = 20.0,
    ) -> ElementSpec:
        item = self.row_to_item(row)
        if not item["supported"]:
            raise ValueError(f"元件 {item['vendor']} {item['part_no']} 暂不支持: {item['unsupported_reason']}")
        surfs = [SurfaceSegment(**s) for s in item["surfaces"]]
        kind = "custom_zmx" if item["fidelity"] == "user_zmx" else "stock_zmf"
        return ElementSpec(
            id=element_id,
            name=f"{item['vendor']} {item['part_no']} ({item['category_label']}, f={item['efl_mm']}mm, Ø{item['diameter_mm']}mm)",
            kind=kind,
            fidelity=item["fidelity"],
            catalog_ref=CatalogRef(
                vendor=item["vendor"],
                part_no=item["part_no"],
                source_file=item["source_file"],
                source_sha256=item["source_sha256"],
                ref_wavelength_um=item["ref_wavelength_um"],
                catalog_efl_mm=item["efl_mm"],
                catalog_bfl_mm=item["bfl_mm"],
            ),
            spacing_before_mm=spacing_before_mm,
            surfaces=surfs,
            catalogs=item["catalogs"],
        )

    def search(
        self,
        *,
        category: str | None = None,
        vendor: str | None = None,
        target_efl_mm: float | None = None,
        efl_tol_pct: float = 20.0,
        target_dia_mm: float | None = None,
        dia_tol_mm: float = 3.0,
        query: str | None = None,
        glass: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        clauses = ["supported = 1"]
        params: list[Any] = []
        if category and category != "all":
            clauses.append("category = ?")
            params.append(category)
        if vendor and vendor != "all":
            clauses.append("vendor = ?")
            params.append(vendor)
        if target_efl_mm is not None:
            tol = max(abs(target_efl_mm) * (efl_tol_pct / 100.0), 2.0)
            clauses.append("efl_mm IS NOT NULL AND efl_mm BETWEEN ? AND ?")
            params.extend([target_efl_mm - tol, target_efl_mm + tol])
        if target_dia_mm is not None:
            clauses.append("diameter_mm IS NOT NULL AND diameter_mm BETWEEN ? AND ?")
            params.extend([target_dia_mm - dia_tol_mm, target_dia_mm + dia_tol_mm])
        if glass:
            clauses.append("(UPPER(primary_glass) LIKE ? OR UPPER(glasses_json) LIKE ?)")
            gpat = f"%{glass.strip().upper()}%"
            params.extend([gpat, gpat])
        if query:
            clauses.append("(UPPER(part_no) LIKE ? OR UPPER(name) LIKE ? OR UPPER(vendor) LIKE ?)")
            qpat = f"%{query.strip().upper()}%"
            params.extend([qpat, qpat, qpat])

        where_sql = " AND ".join(clauses)
        # Rank exact part_no matches first, then closeness to target EFL and target diameter
        score_parts = []
        score_params: list[Any] = []
        if query:
            q_upper = query.strip().upper()
            score_parts.append("CASE WHEN UPPER(part_no) = ? THEN 0 WHEN UPPER(part_no) LIKE ? THEN 1 ELSE 2 END")
            score_params.extend([q_upper, f"{q_upper}%"])
        closeness_parts = []
        if target_efl_mm is not None:
            denom = max(abs(target_efl_mm), 1.0)
            closeness_parts.append(f"ABS(COALESCE(efl_mm, 1e9) - ?) / {denom}")
            score_params.append(target_efl_mm)
        if target_dia_mm is not None:
            denom = max(abs(target_dia_mm), 1.0)
            closeness_parts.append(f"0.6 * ABS(COALESCE(diameter_mm, 1e9) - ?) / {denom}")
            score_params.append(target_dia_mm)
        if closeness_parts:
            score_parts.append(" + ".join(closeness_parts))
        order_sql = ", ".join(score_parts) if score_parts else "vendor, part_no"

        sql = f"SELECT * FROM lenses WHERE {where_sql} ORDER BY {order_sql} LIMIT ?"
        with self._connect() as conn:
            rows = conn.execute(sql, params + score_params + [limit]).fetchall()
            # Smart token fallback when LLM passes descriptive multi-word query like "2 degree axicon 25.4"
            # CRITICAL: if query contains an explicit part-number token (e.g. "Thorlabs XYZ-9999" or "CL20650"),
            # require matching that part token rather than falling back to unrelated vendor/category hits.
            if not rows and query:
                stop_words = {
                    "DEGREE", "DEG", "MM", "UM", "NM", "INCH", "LENS", "AXICON", "OPTICAL",
                    "PLANO", "CONVEX", "CONCAVE", "ACHROMAT", "DOUBLET", "SINGLET", "MIRROR",
                    "锥镜", "轴锥镜", "透镜", "平凸", "双胶合", "消色差",
                }
                raw_tokens = [
                    t.strip("°()[].,;:\"'Ø∅")
                    for t in re.split(r"[\s,;/]+", query.strip().upper())
                    if t.strip("°()[].,;:\"'Ø∅")
                ]
                tokens = [t for t in raw_tokens if t not in stop_words]
                spec_or_glass_like = re.compile(
                    r"^(?:\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?(?:MM|UM|NM|DEG|INCH|IN)|"
                    r"F=?\d+(?:\.\d+)?(?:MM)?|"
                    r"(?:N-|S-|H-|L-|D-)?(?:BK7|K5|K9L|SK\d+|SSK\d+|SF\d+(?:HT)?|F\d+(?:HT)?|BAK\d+|BAF\d+|LAK\d+|LAF\d+|LASF\d+|BSL\d+|TIM\d+|TIH\d+|LAH\d+|LAL\d+|ZK\d+M?|ZF\d+A?)|"
                    r"UVFS|FS|CAF2|MGF2|ZNSE|SIO2|AL2O3|B270)$"
                )
                part_tokens = [
                    t for t in tokens
                    if not spec_or_glass_like.fullmatch(t)
                    and re.fullmatch(r"(?=[A-Z0-9-]*[A-Z])(?=[A-Z0-9-]*\d)[A-Z0-9-]{3,}", t)
                ]
                base_clauses = clauses[:-1]  # drop literal query clause
                base_params = params[:-3]
                if part_tokens:
                    and_parts = []
                    tok_params: list[Any] = []
                    for tok in part_tokens[:3]:
                        pat = f"%{tok}%"
                        and_parts.append("(UPPER(part_no) LIKE ? OR UPPER(name) LIKE ?)")
                        tok_params.extend([pat, pat])
                    fb_sql = f"SELECT * FROM lenses WHERE {' AND '.join(base_clauses + and_parts)} ORDER BY {order_sql} LIMIT ?"
                    rows = conn.execute(fb_sql, base_params + tok_params + score_params + [limit]).fetchall()
                else:
                    if tokens:
                        or_parts = []
                        tok_params = []
                        for tok in tokens[:5]:
                            pat = f"%{tok}%"
                            or_parts.append("(UPPER(part_no) LIKE ? OR UPPER(name) LIKE ? OR UPPER(vendor) LIKE ?)")
                            tok_params.extend([pat, pat, pat])
                        fb_sql = f"SELECT * FROM lenses WHERE {' AND '.join(base_clauses + ['(' + ' OR '.join(or_parts) + ')'])} ORDER BY {order_sql} LIMIT ?"
                        rows = conn.execute(fb_sql, base_params + tok_params + score_params + [limit]).fetchall()
                    if not rows and category and category != "all":
                        cat_sql = f"SELECT * FROM lenses WHERE {' AND '.join(base_clauses)} ORDER BY {order_sql} LIMIT ?"
                        rows = conn.execute(cat_sql, base_params + score_params + [limit]).fetchall()
        return [self.row_to_item(r) for r in rows]
