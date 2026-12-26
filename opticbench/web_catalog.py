"""Web optical search, vendor page scraping, and online ZMX/ZMF/datasheet lens import."""

from __future__ import annotations

import base64
import hashlib
import html
import io
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, quote_plus, unquote, urljoin, urlparse

if __name__ != "__main__":
    import httpx

    from .catalog import CatalogDB
    from .models import SurfaceSegment
    from .zmf_parser import ParsedLensRecord, _classify_category, _estimate_paraxial_efl_bfl


_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_THORLABS_PART_RE = re.compile(
    r"\b((?:LA|LB|LC|LD|LE|LF|AC|ACA|AL|ALN|ACL|AX|AXN|LJ|LK|LBF|LAF|N-BK7)[A-Z0-9-]{2,14})\b",
    re.IGNORECASE,
)
_EDMUND_PART_RE = re.compile(r"(?<![A-Za-z0-9-])#?(\d{2}-\d{3})(?![A-Za-z0-9-])")
_MODEL_LINK_RE = re.compile(
    r'(?:href|data-href|data-url|url)\s*[:=]\s*["\']([^"\']+(?:\.zmx|\.zmf|zemax[^"\']*\.zip|optical[^"\']*\.zip)[^"\']*)["\']',
    re.IGNORECASE,
)
_RAW_MODEL_URL_RE = re.compile(
    r'["\']((?:https?:\\?/\\?/|\\?/)[^"\'\s<>]{3,300}?(?:\.zmx|\.zmf|zemax[^"\'\s<>]*\.zip|optical[^"\'\s<>]*\.zip)(?:\?[^"\'\s<>]*)?)["\']',
    re.IGNORECASE,
)
_PDF_URL_RE = re.compile(
    r'["\']((?:https?:\\?/\\?/|\\?/)[^"\'\s<>]{3,300}?\.pdf(?:\?[^"\'\s<>]*)?)["\']',
    re.IGNORECASE,
)
_OPTICAL_SPEC_KEYWORDS = (
    "radius", "curvature", "focal length", "efl", "bfl", "center thickness",
    "edge thickness", "substrate", "material", "glass", "diameter", "conic",
    "r1", "r2", "n-bk7", "bk7", "uvfs", "fused silica", "caf2", "znse",
    "曲率", "焦距", "厚度", "材料", "玻璃", "口径", "基底",
)
_GLASS_HINT_RE = re.compile(
    r"\b(N-BK7|BK7|N-SF11|N-SF6HT|N-SF5|N-LAK22|N-LASF9|N-BAF10|N-SK16|N-SSK8|FUSED\s*SILICA|UVFS|CAF2|ZNSE|MGF2|SAPPHIRE|SILICON|GERMANIUM|H-K9L|H-ZF\d+[A-Z]?|B270|D263)\b",
    re.IGNORECASE,
)


_FAKE_IP_V4_NET = ipaddress.IPv4Network("198.18.0.0/15")
_CGNAT = ipaddress.IPv4Network("100.64.0.0/10")


def _is_fake_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (getattr(ip_obj, "ipv4_mapped", None) or ip_obj) in _FAKE_IP_V4_NET


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_fake_ip: bool = False) -> bool:
    ip_obj = getattr(ip_obj, "ipv4_mapped", None) or ip_obj
    if _is_fake_ip(ip_obj):
        return not allow_fake_ip
    return bool(
        ip_obj in _CGNAT
        or ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    )


def _resolve_and_validate_public_url(url: str) -> tuple[str, str, int, str]:
    """Validate URL scheme/host and resolve DNS once, returning (url, host, port, pinned_public_ip)."""
    u = (url or "").strip()
    if len(u) > 8192 or re.search(r"[\x00-\x20\x7f]", u):
        raise ValueError("无效 URL")
    parsed = urlparse(u)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"仅允许公开的 http/https 链接，收到: {url}")
    host = (parsed.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
    if parsed.username is not None or "\\" in parsed.netloc:
        raise ValueError("不允许带凭据或歧义的 URL。")
    if not host or host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("出于安全策略，禁止抓取本机或内网地址。")
    default_port = 443 if parsed.scheme == "https" else 80
    if parsed.port == 0 or "%" in host or parsed.netloc.endswith(":"):
        raise ValueError("无效 URL")
    port = parsed.port or default_port

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host) or re.fullmatch(r"(?:0x[0-9a-f]+|\d+)(?:\.(?:0x[0-9a-f]+|\d+))*", host):
            raise ValueError("仅允许公开域名。")
    else:
        if _is_forbidden_ip(ip, allow_fake_ip=False):
            raise ValueError("出于安全策略，禁止抓取私网或保留 IP 地址。")
        return u, host, port, str(ip)

    # Domain name — resolve once, validate EVERY returned IP, and pin the verified address
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"无法解析目标域名 {host}，已拦截外联请求。") from exc
    if not infos:
        raise ValueError(f"域名 {host} 未返回任何可用地址，已拦截。")
    pinned_ip = None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if _is_forbidden_ip(ip, allow_fake_ip=True):
            raise ValueError("出于安全策略，域名解析到内网/保留地址，已拦截。")
        if pinned_ip is None or _is_fake_ip(pinned_ip):
            pinned_ip = ip
    assert pinned_ip is not None
    return u, host, port, str(pinned_ip)


def _validate_public_url(url: str) -> str:
    u, _, _, _ = _resolve_and_validate_public_url(url)
    return u


def _build_pinned_request(url: str, host: str, port: int, pinned_ip: str) -> tuple[str, dict[str, str], dict[str, Any]]:
    """Rewrite request target to connect directly to `pinned_ip` while preserving Host & TLS SNI."""
    parsed = urlparse(url)
    default_port = 443 if parsed.scheme == "https" else 80
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    pinned_netloc = f"{ip_host}:{port}" if port != default_port else ip_host
    path = parsed.path or "/"
    pinned_url = f"{parsed.scheme}://{pinned_netloc}{path}"
    if parsed.query:
        pinned_url += f"?{parsed.query}"

    host_header = f"{host}:{port}" if port != default_port else host
    req_headers = {**_DEFAULT_HEADERS, "Host": host_header}
    extensions: dict[str, Any] = {}
    if parsed.scheme == "https":
        extensions["sni_hostname"] = host
    return pinned_url, req_headers, extensions


_network_pool = ThreadPoolExecutor(max_workers=12)
_network_slots = threading.BoundedSemaphore(12)


def _safe_stream_get(url: str, *, max_bytes: int, timeout_s: float = 20.0,
                     max_redirects: int = 5, client=None):
    # Also bound caller wait during DNS and blocking socket reads.
    deadline = time.monotonic() + timeout_s
    if timeout_s <= 0 or not _network_slots.acquire(timeout=timeout_s):
        raise httpx.TimeoutException("网络请求繁忙")
    future = _network_pool.submit(_stream_until, url, deadline=deadline, max_bytes=max_bytes,
                                  timeout_s=timeout_s, max_redirects=max_redirects, client=client)
    future.add_done_callback(lambda _: _network_slots.release())
    try:
        return future.result(timeout=max(0, deadline - time.monotonic()))
    except (FutureTimeout, TimeoutError) as exc:
        raise httpx.TimeoutException("网络请求超过总时限") from exc


def _stream_until(
    url: str,
    *,
    deadline: float,
    max_bytes: int,
    timeout_s: float = 20.0,
    max_redirects: int = 5,
    client: httpx.Client | None = None,
) -> tuple[str, str, str, bytes]:
    """Fetch a public URL with DNS-pinned SSRF protection, hop-by-hop redirect checks & streaming byte cap."""
    current = (url or "").strip()
    own_client = client is None
    cli = client or httpx.Client(timeout=timeout_s, headers=_DEFAULT_HEADERS, follow_redirects=False)
    try:
        for _ in range(max_redirects + 1):
            if time.monotonic() >= deadline:
                raise TimeoutError("请求超时")
            current, host, port, pinned_ip = _resolve_and_validate_public_url(current)
            if _is_fake_ip(ipaddress.ip_address(pinned_ip)):
                # A TUN synthetic address is a routing token, not the TLS endpoint.
                req = cli.build_request("GET", current, headers=_DEFAULT_HEADERS)
            else:
                pinned_url, req_headers, extensions = _build_pinned_request(current, host, port, pinned_ip)
                req = cli.build_request("GET", pinned_url, headers=req_headers, extensions=extensions)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("请求超时")
            req.headers["Accept-Encoding"] = "identity"
            req.extensions["timeout"] = httpx.Timeout(remaining).as_dict()
            r = cli.send(req, stream=True, follow_redirects=False)
            try:
                if r.status_code in (301, 302, 303, 307, 308):
                    loc = r.headers.get("location")
                    if not loc:
                        raise ValueError("重定向响应缺少 Location 头。")
                    current = urljoin(current, loc.strip())
                    continue
                r.raise_for_status()
                ct = (r.headers.get("content-type") or "").lower()
                if ct.split(";")[0].strip() in ("text/html", "application/xhtml+xml"):
                    max_bytes = min(max_bytes, 2 * 1024 * 1024)
                if r.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("不接受压缩响应")
                cl = r.headers.get("content-length")
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    raise ValueError(f"远程文件声明体积超过上限（{max_bytes // (1024 * 1024)} MB），已拒绝下载。")
                buf = bytearray()
                chunks = (r.content,) if r.is_stream_consumed else r.iter_raw()
                for chunk in chunks:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("请求超时")
                    if len(chunk) > max_bytes - len(buf):
                        raise ValueError("远程文件流式读取超过上限")
                    buf.extend(chunk)
                enc = r.encoding or "utf-8"
                return current, ct, enc, bytes(buf)
            finally:
                r.close()
        raise ValueError(f"重定向次数超过上限（{max_redirects} 跳），已中止。")
    finally:
        if own_client:
            cli.close()


def _read_zip_member_bounded(
    zf: zipfile.ZipFile,
    member_name: str,
    *,
    max_member_bytes: int,
    max_remaining_total: int,
) -> bytes:
    """Stream-extract a ZIP member with per-member and cumulative decompressed byte caps (anti zip-bomb)."""
    info = zf.getinfo(member_name)
    limit = min(max_member_bytes, max_remaining_total)
    if limit <= 0:
        raise ValueError("ZIP 累计解压字节已达到安全上限。")
    if info.file_size > limit:
        raise ValueError(f"ZIP 成员 {Path(member_name).name} 声明解压体积超限，已拒绝。")
    buf = bytearray()
    with zf.open(info, "r") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > limit:
                raise ValueError(f"ZIP 成员 {Path(member_name).name} 实际解压体积超限（疑似压缩炸弹），已中止。")
    return bytes(buf)


def _decode_bing_redirect(href: str) -> str:
    """Unwrap Bing `/ck/a?...&u=a1<base64>` click redirect links cleanly."""
    if "/ck/a" not in href:
        return href
    try:
        qs = parse_qs(urlparse(href).query)
        u_vals = qs.get("u") or []
        if u_vals:
            raw = u_vals[0]
            if raw.startswith("a1"):
                raw = raw[2:]
            pad = "=" * ((4 - len(raw) % 4) % 4)
            decoded = base64.urlsafe_b64decode(raw + pad).decode("utf-8", errors="ignore")
            if decoded.startswith(("http://", "https://")):
                return decoded
    except Exception:
        pass
    return href


def _strip_html(raw_html: str) -> str:
    cleaned = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw_html, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<(br|p|div|li|tr|h[1-6])[^>]*>", "\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"[ \t\r\f\v]+", " ", cleaned)
    cleaned = re.sub(r"\n\s*\n+", "\n", cleaned)
    return cleaned.strip()


def _unescape_embedded_url(raw_u: str) -> str:
    s = html.unescape(raw_u or "").strip()
    s = s.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")
    return s


def _extract_model_links(raw_html: str, base_url: str) -> list[str]:
    """Scan HTML attributes AND embedded script/JSON strings for .zmx / .zmf / Zemax .zip links."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw_href: str) -> None:
        href = _unescape_embedded_url(raw_href)
        if not href:
            return
        abs_url = urljoin(base_url, href)
        if abs_url not in seen and abs_url.startswith(("http://", "https://")):
            seen.add(abs_url)
            found.append(abs_url)

    for m in _MODEL_LINK_RE.finditer(raw_html):
        _add(m.group(1))
    for m in _RAW_MODEL_URL_RE.finditer(raw_html):
        _add(m.group(1))
    # Also scan generic hrefs mentioning zemax & download/file
    for m in re.finditer(r'href\s*=\s*["\']([^"\']+)["\']', raw_html, re.IGNORECASE):
        href = _unescape_embedded_url(m.group(1))
        hl = href.lower()
        if any(k in hl for k in (".zmx", ".zmf")) or ("zemax" in hl and any(k in hl for k in (".zip", "download", "doc", "file"))):
            _add(href)
    return found[:12]


def _extract_pdf_links(raw_html: str, base_url: str) -> list[str]:
    """Extract likely datasheet/drawing PDF links from HTML attributes and embedded JSON."""
    scored: list[tuple[int, str]] = []
    seen: set[str] = set()
    for m in _PDF_URL_RE.finditer(raw_html):
        href = _unescape_embedded_url(m.group(1))
        abs_url = urljoin(base_url, href)
        if abs_url in seen or not abs_url.startswith(("http://", "https://")):
            continue
        seen.add(abs_url)
        low = abs_url.lower()
        # Prioritize datasheet / drawing / spec PDFs over generic catalogs/policies
        score = 2
        if any(k in low for k in ("spec", "datasheet", "drawing", "autocad", "zemax", "lens", "thorcat", "document")):
            score = 0
        elif any(k in low for k in ("privacy", "terms", "rohs", "reach", "cert", "manual", "safety")):
            score = 5
        scored.append((score, abs_url))
    scored.sort(key=lambda x: (x[0], len(x[1])))
    return [u for _, u in scored[:8]]


def _collect_optical_json_lines(obj: Any, out: list[str], *, path: str = "", depth: int = 0) -> None:
    if depth > 7 or len(out) >= 80:
        return
    if isinstance(obj, dict):
        # Detect typical spec row dicts like {"name": "Radius of Curvature R1", "value": "77.3 mm"}
        k_low = {str(k).lower(): k for k in obj.keys()}
        name_k = next((k_low[c] for c in ("name", "label", "property", "spec", "title", "key") if c in k_low), None)
        val_k = next((k_low[c] for c in ("value", "val", "text", "specvalue", "content") if c in k_low), None)
        if name_k is not None and val_k is not None:
            nk = str(obj.get(name_k) or "").strip()
            vv = obj.get(val_k)
            if nk and isinstance(vv, (str, int, float)) and str(vv).strip():
                joined = f"{nk}: {vv}"
                if any(kw in joined.lower() for kw in _OPTICAL_SPEC_KEYWORDS):
                    out.append(joined[:180])
        for k, v in obj.items():
            ks = str(k)
            if isinstance(v, (str, int, float)):
                sv = str(v).strip()
                if sv and len(sv) <= 220:
                    comb = f"{ks}: {sv}"
                    if any(kw in comb.lower() for kw in _OPTICAL_SPEC_KEYWORDS):
                        out.append(comb[:200])
            elif isinstance(v, (dict, list)):
                _collect_optical_json_lines(v, out, path=f"{path}.{ks}" if path else ks, depth=depth + 1)
    elif isinstance(obj, list):
        for item in obj[:60]:
            _collect_optical_json_lines(item, out, path=path, depth=depth + 1)


def _extract_embedded_json_specs(raw_html: str) -> list[str]:
    """Extract optical specification lines hidden in JSON-LD, __NEXT_DATA__, or inline script JSON."""
    candidates: list[str] = []
    # 1. JSON-LD blocks
    for m in re.finditer(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        raw_html,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        candidates.append(m.group(1).strip())
    # 2. Next.js / Nuxt / Redux embedded state blocks
    for m in re.finditer(
        r'<script[^>]*id=["\'](?:__NEXT_DATA__|__NUXT_DATA__)["\'][^>]*>(.*?)</script>',
        raw_html,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        candidates.append(m.group(1).strip())
    for m in re.finditer(
        r'(?:__INITIAL_STATE__|__PRELOADED_STATE__|productSpecs|specifications)\s*=\s*(\{.*?\});',
        raw_html,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        if len(m.group(1)) <= 400_000:
            candidates.append(m.group(1).strip())

    lines: list[str] = []
    for raw_json in candidates[:8]:
        if not raw_json or len(raw_json) > 600_000:
            continue
        try:
            parsed = json.loads(raw_json)
        except Exception:
            continue
        _collect_optical_json_lines(parsed, lines)

    # Deduplicate preserving order
    dedup: list[str] = []
    seen: set[str] = set()
    for ln in lines:
        norm = re.sub(r"\s+", " ", ln).strip()
        if norm and norm not in seen:
            seen.add(norm)
            dedup.append(norm)
    return dedup[:40]


def _extract_optical_hints(text: str) -> dict[str, Any]:
    """Heuristically highlight candidate optical prescription numbers & glass materials in text."""
    if not text:
        return {}
    hints: dict[str, Any] = {}
    glasses: list[str] = []
    for m in _GLASS_HINT_RE.finditer(text):
        g = re.sub(r"\s+", " ", m.group(1).upper()).strip()
        if g not in glasses:
            glasses.append(g)
    if glasses:
        hints["materials"] = glasses[:8]

    patterns = {
        "efl_matches": r"(?:EFL|Effective\s+Focal\s+Length|Focal\s+Length|焦距)\s*[:=]?\s*([+-]?\d+(?:\.\d+)?\s*(?:mm|cm))",
        "radius_matches": r"(?:Radius\s+of\s+Curvature|R1|R2|R3|曲率半径)\s*[:=]?\s*(?:R\d\s*[:=]?\s*)?([+-]?\d+(?:\.\d+)?\s*mm|∞|inf(?:inity)?|flat|plano)",
        "thickness_matches": r"(?:Center\s+Thickness|CT|中心厚度)\s*[:=]?\s*(\d+(?:\.\d+)?\s*mm)",
        "diameter_matches": r"(?:Diameter|Outer\s+Diameter|口径|直径)\s*[:=]?\s*[ØΦ]?\s*(\d+(?:\.\d+)?\s*(?:mm|inch|\"))",
    }
    for key, pat in patterns.items():
        vals: list[str] = []
        for m in re.finditer(pat, text, flags=re.IGNORECASE):
            v = re.sub(r"\s+", " ", m.group(0)).strip()
            if v not in vals:
                vals.append(v)
        if vals:
            hints[key] = vals[:6]
    return hints


def _extract_pdf_text_fallback(raw_pdf: bytes, max_chars: int = 12000, max_pages: int = 12, stats=None) -> str:
    """Zero-dependency pure-Python best-effort PDF text extractor (supports uncompressed & FlateDecode streams)."""
    chunks: list[str] = []

    def _decode_pdf_str(s: bytes) -> str:
        # Unescape basic PDF literal string escapes
        out = bytearray()
        i = 0
        n = len(s)
        while i < n:
            b = s[i]
            if b == 92 and i + 1 < n:  # backslash
                nxt = s[i + 1]
                esc_map = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
                if nxt in esc_map:
                    out.append(esc_map[nxt])
                    i += 2
                    continue
                if nxt in (40, 41, 92):
                    out.append(nxt)
                    i += 2
                    continue
            out.append(b)
            i += 1
        return out.decode("latin-1", errors="ignore")

    left = max_chars

    def append(text):
        nonlocal left
        chunks.append(text[:left])
        left -= len(text) + 1
        return left <= 0

    def _scan_content(content: bytes) -> None:
        # Match literal text operators: (text) Tj or [(text) -20 (text2)] TJ
        for m in re.finditer(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)\s*Tj", content):
            txt = _decode_pdf_str(m.group(1)).strip()
            if txt and append(txt):
                return
        for m in re.finditer(rb"\[(.*?)\]\s*TJ", content, flags=re.DOTALL):
            parts = [_decode_pdf_str(sm.group(1)) for sm in re.finditer(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)", m.group(1))]
            joined = "".join(parts).strip()
            if joined and append(joined):
                return

    budget = 8 * 1024 * 1024
    # Without a page tree, conservatively count each stream against the page budget.
    count = 0
    limited = False
    pos = 0
    stream_start = re.compile(rb"\bstream\r?\n")
    while sm := stream_start.search(raw_pdf, pos):
        if count >= max_pages or budget <= 0 or left <= 0:
            limited = True
            break
        count += 1
        pos = raw_pdf.find(b"endstream", sm.end())
        if pos < 0:
            limited = True
            break
        body = raw_pdf[sm.end():pos]
        pos += len(b"endstream")
        try:
            decoder = zlib.decompressobj()
            decoded = decoder.decompress(body, budget)
            limited |= not decoder.eof
        except zlib.error:
            decoded = body[:budget]
            limited |= len(body) > budget
        budget -= len(decoded)
        _scan_content(decoded)
    if stats is not None:
        # Stream count is not a page count; do not claim unknown coverage.
        stats.update(pages_extracted=None, total_pages=None, extraction_truncated=limited or left <= 0)

    text = "\n".join(chunks)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()[:max_chars]


def _pdf_worker(raw, cap, limit):
    def read(engine, total, extract):
        text = ""
        for i in range(min(total, limit)):
            try:
                page = (extract(i) or "").strip()
            except Exception:
                if not text:
                    raise
                return text, engine, dict(pages_extracted=i, total_pages=total, extraction_truncated=True)
            if page:
                text += ("\n" if text else "") + page[:cap + 1 - len(text)]
                if len(text) >= cap:
                    break
        if text:
            return text[:cap], engine, dict(pages_extracted=i + 1, total_pages=total,
                                            extraction_truncated=i + 1 < total or len(text) > cap)

    if b"/Page" in raw or b"/ObjStm" in raw:
        for engine in ("pypdf", "PyPDF2", "fitz", "pdfplumber"):
            try:
                mod = __import__(engine)
                if engine == "fitz":
                    with mod.open(stream=raw, filetype="pdf") as doc:
                        result = read("pymupdf", len(doc), lambda i: doc[i].get_text("text"))
                elif engine == "pdfplumber":
                    with mod.open(io.BytesIO(raw)) as doc:
                        result = read(engine, len(doc.pages), lambda i: doc.pages[i].extract_text())
                else:
                    pages = mod.PdfReader(io.BytesIO(raw)).pages
                    result = read(engine, len(pages), lambda i: pages[i].extract_text())
                if result:
                    return result
            except Exception:
                continue
    stats = {}
    text = _extract_pdf_text_fallback(raw, cap, limit, stats)
    return text, "builtin_fallback", stats


_pdf_slots = threading.BoundedSemaphore(2)


def _extract_pdf_text(raw_pdf: bytes, max_chars: int = 12000, max_pages: int = 12, *, stats=None):
    if len(raw_pdf) > 16 * 1024 * 1024 or not raw_pdf.lstrip().startswith(b"%PDF-"):
        raise ValueError("无效或过大的 PDF")
    if getattr(sys, "frozen", False):
        raise ValueError("当前打包环境无法启动独立 PDF 提取进程")
    if not _pdf_slots.acquire(timeout=8):
        raise ValueError("PDF 处理繁忙")
    try:
        proc = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), str(max(1, min(max_chars, 1_000_000))),
             str(max(1, min(max_pages, 120)))], input=raw_pdf, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=8, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        text, engine, info = json.loads(proc.stdout)
        if stats is not None:
            stats.update(info)
        return text, engine
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        raise ValueError("PDF 提取超时或失败") from exc
    finally:
        _pdf_slots.release()


if __name__ == "__main__":
    print(json.dumps(_pdf_worker(sys.stdin.buffer.read(), int(sys.argv[1]), int(sys.argv[2]))))
    sys.exit()


def _detect_empty_or_js_shell(clean_text: str, raw_html: str, embedded_specs: list[str], model_links: list[str]) -> tuple[bool, bool]:
    """Return (is_js_shell, is_bot_blocked) for fetched HTML pages."""
    low_text = (clean_text or "").lower()
    low_html = (raw_html or "")[:20000].lower()

    bot_markers = (
        "just a moment...",
        "checking your browser",
        "attention required! | cloudflare",
        "cf-browser-verification",
        "access denied",
        "verify you are human",
        "captcha",
        "pardon our interruption",
    )
    is_bot_blocked = any(m in low_text or m in low_html for m in bot_markers)

    js_markers = (
        "enable javascript",
        "javascript is required",
        "please turn on javascript",
        "you need to enable javascript",
    )
    has_optical_signal = bool(model_links or embedded_specs or _extract_optical_hints(clean_text))
    is_js_shell = (not has_optical_signal) and (
        len(clean_text.strip()) < 350 or any(m in low_text for m in js_markers)
    )
    return is_js_shell, is_bot_blocked


def _search_via_tavily(query: str, max_results: int) -> list[dict[str, Any]]:
    key = os.environ.get("TAVILY_API_KEY", "").strip()
    if not key:
        return []
    with httpx.Client(timeout=15.0) as client:
        r = client.post(
            "https://api.tavily.com/search",
            json={"api_key": key, "query": query, "max_results": max_results, "search_depth": "basic"},
        )
        r.raise_for_status()
        data = r.json()
    out: list[dict[str, Any]] = []
    for item in data.get("results") or []:
        url = str(item.get("url") or "")
        if not url:
            continue
        out.append(
            {
                "title": str(item.get("title") or url),
                "url": url,
                "snippet": str(item.get("content") or "")[:280],
                "source": "tavily",
                "is_direct_model": url.lower().endswith((".zmx", ".zmf", ".zip")),
            }
        )
    return out


def _search_via_serper(query: str, max_results: int) -> list[dict[str, Any]]:
    key = os.environ.get("SERPER_API_KEY", "").strip()
    if not key:
        return []
    with httpx.Client(timeout=15.0) as client:
        r = client.post(
            "https://google.serper.dev/search",
            headers={"X-API-KEY": key, "Content-Type": "application/json"},
            json={"q": query, "num": max_results},
        )
        r.raise_for_status()
        data = r.json()
    out: list[dict[str, Any]] = []
    for item in (data.get("organic") or [])[:max_results]:
        url = str(item.get("link") or "")
        if not url:
            continue
        out.append(
            {
                "title": str(item.get("title") or url),
                "url": url,
                "snippet": str(item.get("snippet") or "")[:280],
                "source": "serper",
                "is_direct_model": url.lower().endswith((".zmx", ".zmf", ".zip")),
            }
        )
    return out


def _search_via_brave(query: str, max_results: int) -> list[dict[str, Any]]:
    key = os.environ.get("BRAVE_API_KEY", "").strip()
    if not key:
        return []
    with httpx.Client(timeout=15.0) as client:
        r = client.get(
            "https://api.search.brave.com/res/v1/web/search",
            headers={"X-Subscription-Token": key, "Accept": "application/json"},
            params={"q": query, "count": max_results},
        )
        r.raise_for_status()
        data = r.json()
    out: list[dict[str, Any]] = []
    for item in ((data.get("web") or {}).get("results") or [])[:max_results]:
        url = str(item.get("url") or "")
        if not url:
            continue
        out.append(
            {
                "title": str(item.get("title") or url),
                "url": url,
                "snippet": str(item.get("description") or "")[:280],
                "source": "brave",
                "is_direct_model": url.lower().endswith((".zmx", ".zmf", ".zip")),
            }
        )
    return out


_GITHUB_REPOS = (("mjhoptics", "ray-optics", "master"), ("HarrisonKramer", "optiland", "master"))
_TREE_CACHE: dict[str, tuple[float, list[str]]] = {}
_TREE_LOCK = threading.Lock()


def _search_via_github(query: str, max_results: int) -> list[dict[str, Any]]:
    token = os.getenv("GITHUB_TOKEN", "").strip()
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "OpticBench-Harness/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    direct: dict[str, dict[str, Any]] = {}

    def add(path: str) -> None:
        if path.lower().endswith((".zmx", ".zmf")):
            url = "https://raw.githubusercontent.com/" + quote(path)
            direct[url] = {"title": path.rsplit("/", 1)[-1], "url": url, "source": "github_zmx",
                           "snippet": path, "is_direct_model": True}

    with httpx.Client(timeout=5.0, headers=headers) as client:
        def api(path: str, **params: Any) -> dict[str, Any]:
            try:
                resp = client.get("https://api.github.com/" + path, params=params)
                if resp.status_code == 200:
                    return resp.json()
            except (httpx.HTTPError, ValueError):
                pass
            return {}

        def tree(repo: tuple[str, str, str]) -> list[str]:
            owner, name, branch = repo
            key = f"{owner}/{name}/{branch}"
            with _TREE_LOCK:
                expires, paths = _TREE_CACHE.get(key, (0, []))
                if time.monotonic() < expires:
                    return paths
            data = api(f"repos/{owner}/{name}/git/trees/{branch}", recursive=1)
            paths = [key + "/" + item["path"] for item in data.get("tree", [])
                     if item.get("type", "blob") == "blob" and item.get("path", "").lower().endswith((".zmx", ".zmf"))]
            with _TREE_LOCK:
                _TREE_CACHE[key] = (time.monotonic() + (3600 if data else 60), paths)
            return paths

        terms = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", query.lower())
        terms = [s for s in terms if s not in {"zmx", "zmf", "zemax", "optical"}]
        parts = [s for s in terms if any(c.isdigit() for c in s)]
        if token:
            code_q = " ".join(parts or terms) + " extension:zmx"
            for item in api("search/code", q=code_q, per_page=max_results).get("items", []):
                match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/blob/(.+)", item.get("html_url", ""))
                if match:
                    add(unquote(match[1] + "/" + match[2]))
        if not direct and terms:
            with ThreadPoolExecutor(max_workers=2) as pool:
                for paths in pool.map(tree, _GITHUB_REPOS):
                    for path in paths:
                        relative = path.split("/", 3)[-1].lower()
                        if any(term in relative for term in (parts or terms)):
                            add(path)
        if direct:
            return list(direct.values())[:max_results]
        data = api("search/repositories", q=query, per_page=min(max_results, 6))
    out: list[dict[str, Any]] = []
    for repo in (data.get("items") or [])[:max_results]:
        url = str(repo.get("html_url") or "")
        if not url:
            continue
        out.append(
            {
                "title": f"GitHub: {repo.get('full_name')}",
                "url": url,
                "snippet": str(repo.get("description") or "开源光学 / Zemax 仓库")[:260],
                "source": "github",
                "is_direct_model": False,
            }
        )
    return out


def _search_via_searxng(query: str, max_results: int) -> list[dict[str, Any]]:
    base = os.environ.get("SEARXNG_URL", "").strip().rstrip("/")
    if not base:
        return []
    with httpx.Client(timeout=15.0, headers=_DEFAULT_HEADERS) as client:
        r = client.get(f"{base}/search", params={"q": query, "format": "json"})
        r.raise_for_status()
        data = r.json()
    out: list[dict[str, Any]] = []
    for item in (data.get("results") or [])[:max_results]:
        url = str(item.get("url") or "")
        if not url:
            continue
        out.append(
            {
                "title": str(item.get("title") or url),
                "url": url,
                "snippet": str(item.get("content") or "")[:280],
                "source": "searxng",
                "is_direct_model": url.lower().endswith((".zmx", ".zmf", ".zip")),
            }
        )
    return out


def _search_via_bing(query: str, max_results: int) -> list[dict[str, Any]]:
    url = f"https://cn.bing.com/search?q={quote_plus(query)}&count={max(10, max_results + 4)}"
    with httpx.Client(timeout=5.0, headers=_DEFAULT_HEADERS, follow_redirects=True) as client:
        r = client.get(url)
        if r.status_code != 200:
            return []
        page = r.text
        if 'id="b_captcha"' in page or 'id="challenge-form"' in page:
            return []

    results: list[dict[str, Any]] = []
    blocks = re.findall(r'<li class="b_algo"[^>]*>(.*?)</li>', page, flags=re.IGNORECASE | re.DOTALL)
    for blk in blocks:
        link_m = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', blk, flags=re.IGNORECASE | re.DOTALL)
        if not link_m:
            continue
        href = _decode_bing_redirect(html.unescape(link_m.group(1)))
        title = _strip_html(link_m.group(2))
        snip_m = re.search(r'<div class="b_caption"[^>]*>(.*?)</div>', blk, flags=re.IGNORECASE | re.DOTALL)
        snippet = _strip_html(snip_m.group(1))[:260] if snip_m else ""
        if not href.startswith(("http://", "https://")):
            continue
        results.append(
            {
                "title": title or href,
                "url": href,
                "snippet": snippet,
                "source": "bing",
                "is_direct_model": href.lower().endswith((".zmx", ".zmf", ".zip")),
            }
        )
        if len(results) >= max_results:
            break
    return results


def _search_via_ddg(query: str, max_results: int) -> list[dict[str, Any]]:
    url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"
    with httpx.Client(timeout=5.0, headers=_DEFAULT_HEADERS, follow_redirects=True) as client:
        r = client.get(url)
        if r.status_code != 200:
            return []
        page = r.text
        if 'id="b_captcha"' in page or 'id="challenge-form"' in page:
            return []

    results: list[dict[str, Any]] = []
    for m in re.finditer(
        r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
        page,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        href = html.unescape(m.group(1))
        if "uddg=" in href:
            qs = parse_qs(urlparse(href).query)
            if qs.get("uddg"):
                href = unquote(qs["uddg"][0])
        title = _strip_html(m.group(2))
        if not href.startswith(("http://", "https://")):
            continue
        results.append(
            {
                "title": title or href,
                "url": href,
                "snippet": "",
                "source": "duckduckgo",
                "is_direct_model": href.lower().endswith((".zmx", ".zmf", ".zip")),
            }
        )
        if len(results) >= max_results:
            break
    return results


def _vendor_candidate_hints(query: str) -> list[dict[str, Any]]:
    """Generate direct vendor product/Zemax URL hints when a part number is recognized."""
    hints: list[dict[str, Any]] = []
    for m in _THORLABS_PART_RE.finditer(query):
        part = m.group(1).upper()
        if part in ("N-BK7",):
            continue
        hints.append(
            {
                "title": f"Thorlabs China 产品页 — {part}",
                "url": f"https://www.thorlabschina.cn/thorproduct.cfm?partnumber={part}",
                "snippet": f"Thorlabs 官方中文产品页（通常内含 {part}-Zemax(ZMX).zip 下载链接与详细处方参数）。",
                "source": "vendor_hint",
                "is_direct_model": False,
            }
        )
        hints.append(
            {
                "title": f"Thorlabs Global 产品页 — {part}",
                "url": f"https://www.thorlabs.com/thorproduct.cfm?partnumber={part}",
                "snippet": f"Thorlabs 国际产品页（含 {part} Zemax 处方下载）。",
                "source": "vendor_hint",
                "is_direct_model": False,
            }
        )
        break
    for m in _EDMUND_PART_RE.finditer(query):
        part = m.group(1)
        hints.append(
            {
                "title": f"Edmund Optics China — #{part}",
                "url": f"https://www.edmundoptics.cn/search/?criteria={part}",
                "snippet": f"Edmund Optics 中文站检索 #{part}（产品页常提供 Zemax .zmx 文件与完整曲率/材料参数）。",
                "source": "vendor_hint",
                "is_direct_model": False,
            }
        )
        break
    return hints


_PROVIDER_COOLDOWN_UNTIL: dict[str, float] = {}
_COOLDOWN_LOCK = threading.Lock()


def _clear_search_cooldowns() -> None:
    with _COOLDOWN_LOCK:
        _PROVIDER_COOLDOWN_UNTIL.clear()


def web_search_optics(
    query: str,
    *,
    max_results: int = 6,
    optics_bias: bool = True,
) -> dict[str, Any]:
    """Search the web for optical component models (.zmx/.zmf) and lens datasheets."""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "搜索关键词不能为空。", "results": []}

    search_q = q
    if optics_bias and not any(k in q.lower() for k in ("zmx", "zemax", "lens", "透镜", "锥镜", "axicon", "optics", "thorlabs", "edmund")):
        search_q = f"{q} Zemax zmx optical lens"

    max_n = max(1, min(int(max_results), 12))
    errors: list[str] = []
    results: list[dict[str, Any]] = []
    provider_used = ""

    providers = [
        ("tavily", _search_via_tavily),
        ("serper", _search_via_serper),
        ("brave", _search_via_brave),
        ("searxng", _search_via_searxng),
        ("bing", _search_via_bing),
        ("duckduckgo", _search_via_ddg),
        ("github", _search_via_github),
    ]
    for pname, fn in providers:
        free_search = pname in ("bing", "duckduckgo")
        if free_search:
            with _COOLDOWN_LOCK:
                if _PROVIDER_COOLDOWN_UNTIL.get(pname, 0) > time.monotonic():
                    continue
        try:
            hits = fn(q if pname == "github" else search_q, max_n)
            if hits:
                results = hits
                provider_used = pname
                break
        except Exception as exc:
            errors.append(f"{pname}: {exc}")
        if free_search:
            with _COOLDOWN_LOCK:
                _PROVIDER_COOLDOWN_UNTIL[pname] = time.monotonic() + 120.0

    hints = _vendor_candidate_hints(q)
    seen_urls = {r["url"] for r in results}

    # If a specific part number is recognized and no direct .zmx/.zmf/.zip/.pdf hit was found yet,
    # also probe GitHub public optical repositories for that exact part number's .zmx prescription.
    has_direct_doc = any(
        r.get("is_direct_model") or str(r.get("url") or "").lower().endswith(".pdf")
        for r in results
    )
    if results and not has_direct_doc and provider_used != "github":
        part_m = _THORLABS_PART_RE.search(q) or _EDMUND_PART_RE.search(q) or re.search(r"\b(\d{5,}-[A-Za-z]+)\b", q)
        if part_m:
            part_tok = part_m.group(1).upper()
            if part_tok != "N-BK7":
                try:
                    gh_hits = _search_via_github(f"{part_tok} zmx", 4)
                    for gh in gh_hits:
                        if gh["url"] not in seen_urls:
                            results.insert(0, gh)
                            seen_urls.add(gh["url"])
                except Exception:
                    pass

    for h in hints:
        if h["url"] not in seen_urls:
            results.append(h)
            seen_urls.add(h["url"])

    return {
        "ok": bool(results),
        "query": q,
        "effective_query": search_q,
        "search_note": "实时检索无结果，可能受限流或未配置搜索 API 密钥；以下仅为厂商链接提示，未验证型号。"
        if hints and not provider_used else "",
        "provider": provider_used or ("vendor_hint" if results else "none"),
        "count": len(results),
        "results": results[: max_n + 4],
        "errors": errors if not results else [],
    }


def _build_manual_assist(url: str, *, reason: str, part_no: str | None = None,
                         vendor: str | None = None) -> dict[str, Any] | None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme not in ("http", "https") or not host or parsed.username is not None:
        return None
    brands = {
        "Thorlabs": ("thorlabs.com", "thorlabschina.cn", "thorlabs.co.jp"),
        "Edmund Optics": ("edmundoptics.com", "edmundoptics.cn"),
        "Newport": ("newport.com",), "Asphericon": ("asphericon.com",), "OptoSigma": ("optosigma.com",),
    }
    brand = next((name for name, domains in brands.items()
                  if any(host == d or host.endswith("." + d) for d in domains)), None)
    catalog_url = label = None
    if brand == "Thorlabs":
        catalog_url = "https://www.thorlabs.com/software_pages/ViewSoftwarePage.cfm?Code=Zemax"
        label = "Thorlabs 官方完整 Zemax 镜头库下载页"
    elif brand == "Edmund Optics":
        catalog_url = "https://www.edmundoptics.com/knowledge-center/technical-documentation/zemax-lens-catalog/"
        label = "Edmund Optics 官网"
    path = unquote(parsed.path + "?" + parsed.query)
    match = _EDMUND_PART_RE.search(path) or _THORLABS_PART_RE.search(path)
    return {
        "vendor": brand or vendor or host, "part_no": part_no or (match.group(1) if match else None),
        "product_url": url, "catalog_url": catalog_url, "catalog_label": label, "reason": reason,
        "instructions": "请在浏览器中核对官网和型号，下载 .zmx / .zmf / .zip 后点击导入。",
    }


def _web_error(url: str, exc: httpx.HTTPError, *, fetch: bool = False,
               vendor: str | None = None, part_no: str | None = None) -> dict[str, Any]:
    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    blocked = status in (403, 429, 503)
    reason = f"HTTP {status}" if status else f"网络请求失败（{type(exc).__name__}）"
    result: dict[str, Any] = {"ok": False, "url": url, "status_code": status, "error": reason}
    if blocked:
        result["is_bot_blocked"] = True
        result["hint"] = f"{reason}：站点限制访问或暂不可用，请用浏览器手动下载，不要绕过验证。"
        if fetch:
            result.update(ok=True, model_links=[], pdf_links=[], is_binary_model=False, is_js_shell=False)
            del result["error"]
    if blocked or not fetch:
        result["manual_assist"] = _build_manual_assist(url, reason=reason, vendor=vendor, part_no=part_no)
    return result


def web_fetch_page(
    url: str,
    *,
    max_chars: int = 7000,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch a public webpage or static PDF datasheet with DNS-pinned SSRF guard and structured extraction."""
    try:
        is_likely_pdf = urlparse((url or "").strip()).path.lower().endswith(".pdf")
        cap_bytes = 10 * 1024 * 1024 if is_likely_pdf else 3 * 1024 * 1024
        final_url, ct, enc, raw_bytes = _safe_stream_get(url, max_bytes=cap_bytes, timeout_s=22.0, client=client)
    except httpx.HTTPError as exc:
        return _web_error(url, exc, fetch=True)
    except ValueError as exc:
        return {"ok": False, "url": url, "error": str(exc)}

    # Case A: Binary optical model (.zmx/.zmf/.zip)
    is_html = "html" in ct or b"<html" in raw_bytes[:1024].lower()
    if not is_html and (final_url.lower().endswith((".zmx", ".zmf", ".zip"))
                        or "application/zip" in ct or _looks_like_zmx_bytes(raw_bytes)):
        return {
            "ok": True,
            "url": final_url,
            "content_type": ct,
            "is_binary_model": True,
            "is_pdf": False,
            "model_links": [final_url],
            "pdf_links": [],
            "text_preview": f"该链接为光学模型文件（{len(raw_bytes)} 字节），请直接调用 download_and_import_lens 导入镜头库。",
        }

    # Case B: Static PDF datasheet / engineering drawing
    if not is_html and (final_url.lower().endswith(".pdf") or "application/pdf" in ct or raw_bytes[:5] == b"%PDF-"):
        lim = max(500, min(int(max_chars), 12000))
        try:
            pdf_text, extractor = _extract_pdf_text(raw_bytes, max_chars=lim)
        except ValueError as exc:
            return {"ok": False, "url": final_url, "error": str(exc)}
        opt_hints = _extract_optical_hints(pdf_text)
        out_pdf: dict[str, Any] = {
            "ok": True,
            "url": final_url,
            "content_type": ct or "application/pdf",
            "is_binary_model": False,
            "is_pdf": True,
            "pdf_extractor": extractor,
            "model_links": [],
            "pdf_links": [final_url],
            "optical_hints": opt_hints,
            "text_preview": pdf_text[:lim],
        }
        if not pdf_text.strip():
            out_pdf["hint"] = "该 PDF 可能是扫描图片版或加密字体编码，纯文本提取为空；建议用户直接查看图纸并粘贴 R1/R2/CT/材料参数，或从官网下载 .zmx 导入。"
        return out_pdf

    # Case C: HTML webpage — extract embedded JSON specs, model links & PDF links BEFORE stripping <script>
    text_html = raw_bytes.decode(enc, errors="replace")
    model_links = _extract_model_links(text_html, final_url)
    pdf_links = _extract_pdf_links(text_html, final_url)
    embedded_specs = _extract_embedded_json_specs(text_html)
    clean_text = _strip_html(text_html)
    is_js_shell, is_bot_blocked = _detect_empty_or_js_shell(clean_text, text_html, embedded_specs, model_links)

    lim = max(500, min(int(max_chars), 12000))
    combined_preview = clean_text
    if embedded_specs:
        spec_block = "【页面内嵌结构化规格字段】\n" + "\n".join(embedded_specs)
        combined_preview = f"{spec_block}\n\n【网页可见正文】\n{clean_text}" if clean_text else spec_block

    opt_hints = _extract_optical_hints(combined_preview)
    hint = ""
    if model_links:
        hint = f"已从页面源码/脚本中发现 {len(model_links)} 个 Zemax 模型下载链接，请优先调用 download_and_import_lens 导入。"
    elif pdf_links and (is_js_shell or not opt_hints):
        hint = f"网页正文为动态渲染壳或缺少完整曲率表，但发现了 {len(pdf_links)} 个静态 PDF 规格书/图纸链接，请优先调用 web_fetch_page 读取首个 PDF 链接。"
    elif is_bot_blocked:
        hint = f"该页面触发了站点反爬或人机验证（{final_url}），禁止绕过；请改搜 GitHub/PDF 规格书，或直接把该官方链接发给用户手动下载 .zmx/.zip 拖入左侧导入框。"
    elif is_js_shell:
        hint = f"该页面为 JS 动态渲染空壳，纯 HTTP 无法拿到完整曲率/厚度/材料表；建议改搜该型号的 .zmx / PDF 规格书，或直接请用户打开 {final_url} 下载 Zemax(.zmx/.zip) 导入，或粘贴曲率/厚度/材料参数由 import_lens_from_datasheet 入库。"

    return {
        "ok": True,
        "url": final_url,
        "content_type": ct,
        "is_binary_model": False,
        "is_pdf": False,
        "is_js_shell": is_js_shell,
        "is_bot_blocked": is_bot_blocked,
        "model_links": model_links,
        "pdf_links": pdf_links,
        "embedded_specs": embedded_specs[:20],
        "optical_hints": opt_hints,
        "hint": hint,
        "manual_assist": _build_manual_assist(final_url, reason=hint)
        if (is_js_shell or is_bot_blocked) and not model_links else None,
        "text_preview": combined_preview[:lim],
    }


def _looks_like_zmx_bytes(raw: bytes) -> bool:
    sample = raw[:4096]
    # Handle UTF-16LE/BE Zemax files as well as UTF-8/ASCII
    for enc in ("utf-8", "utf-16", "latin-1"):
        try:
            txt = sample.decode(enc, errors="ignore")
            if ("SURF" in txt and ("CURV" in txt or "DISZ" in txt or "UNIT" in txt)) or txt.lstrip().startswith("VERS"):
                return True
        except Exception:
            continue
    return False


def download_and_import_lens(
    catalog: CatalogDB,
    url: str,
    *,
    vendor: str | None = None,
    part_no: str | None = None,
    staging_dir: Path | None = None,
    _depth: int = 0,
) -> dict[str, Any]:
    """Download a .zmx / .zmf / .zip (or vendor product page containing a model link) and persist to CatalogDB."""
    if _depth > 2:
        return {"ok": False, "error": "重定向或网页模型链接追踪层数超限。"}

    try:
        final_url, ct, enc, raw = _safe_stream_get(url, max_bytes=16 * 1024 * 1024, timeout_s=25.0)
    except httpx.HTTPError as exc:
        return _web_error(url, exc, vendor=vendor, part_no=part_no)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    parsed_path = urlparse(final_url).path
    filename = Path(parsed_path).name or (f"{part_no}.zmx" if part_no else "web_lens.zmx")
    ext = Path(filename).suffix.lower()

    # Infer vendor from hostname if omitted
    host = (urlparse(final_url).hostname or "").lower()
    inferred_vendor = (vendor or "").strip().upper()
    if not inferred_vendor:
        if "thorlabs" in host:
            inferred_vendor = "THORLABS"
        elif "edmundoptics" in host:
            inferred_vendor = "EDMUND OPTICS"
        elif "asphericon" in host:
            inferred_vendor = "ASPHERICON"
        elif "newport" in host or "mks" in host:
            inferred_vendor = "NEWPORT"
        elif "eksma" in host:
            inferred_vendor = "EKSMA OPTICS"
        elif "rossoptical" in host:
            inferred_vendor = "ROSS OPTICAL"
        else:
            inferred_vendor = "WEB_IMPORT"

    is_html = "html" in ct or b"<html" in raw[:1024].lower()

    # Case 1: ZIP archive containing .zmx / .zmf files
    if not is_html and (ext == ".zip" or "zip" in ct or raw[:2] == b"PK"):
        try:
            zf = zipfile.ZipFile(io.BytesIO(raw))
        except zipfile.BadZipFile:
            return {"ok": False, "error": "下载的文件不是有效的 ZIP 压缩包。"}

        candidates = [
            name for name in zf.namelist()
            if not name.endswith("/") and name.lower().endswith((".zmx", ".zmf"))
        ]
        if not candidates:
            return {"ok": False, "error": "ZIP 压缩包内未找到 .zmx 或 .zmf 光学模型文件。"}

        # Prioritize file matching part_no if specified
        if part_no:
            p_low = part_no.lower()
            candidates.sort(key=lambda n: (0 if p_low in Path(n).name.lower() else 1, len(n)))

        imported_items: list[dict[str, Any]] = []
        total_extracted = 0
        max_total_extract = 16 * 1024 * 1024
        max_member_extract = 4 * 1024 * 1024
        for inner_name in candidates[:8]:
            try:
                inner_bytes = _read_zip_member_bounded(
                    zf,
                    inner_name,
                    max_member_bytes=max_member_extract,
                    max_remaining_total=max_total_extract - total_extracted,
                )
            except ValueError as z_exc:
                return {"ok": False, "error": str(z_exc)}
            total_extracted += len(inner_bytes)
            inner_fname = Path(inner_name).name
            if inner_fname.lower().endswith(".zmx") and _looks_like_zmx_bytes(inner_bytes):
                item = catalog.ingest_zmx_bytes(inner_fname, inner_bytes, vendor=inferred_vendor)
                imported_items.append(item)
            elif inner_fname.lower().endswith(".zmf") and staging_dir is not None:
                staging_dir.mkdir(parents=True, exist_ok=True)
                tmp_zmf = staging_dir / inner_fname
                tmp_zmf.write_bytes(inner_bytes)
                res = catalog.ingest_zmf(tmp_zmf, vendor=inferred_vendor)
                imported_items.append({"zmf_import": res, "filename": inner_fname})

        if not imported_items:
            return {"ok": False, "error": "压缩包内的模型文件无法解析为有效 Zemax 处方。"}
        primary = imported_items[0]
        return {
            "ok": True,
            "source_url": final_url,
            "imported_count": len(imported_items),
            "item": primary,
            "items": imported_items[:5],
            "message": f"已从在线压缩包解析并永久入库 {len(imported_items)} 个光学模型。",
        }

    # Case 2: Direct .zmf binary catalog
    if not is_html and ext == ".zmf":
        if staging_dir is None:
            staging_dir = Path("data/web_downloads")
        staging_dir.mkdir(parents=True, exist_ok=True)
        zmf_path = staging_dir / filename
        zmf_path.write_bytes(raw)
        res = catalog.ingest_zmf(zmf_path, vendor=inferred_vendor)
        return {
            "ok": True,
            "source_url": final_url,
            "zmf_result": res,
            "message": f"已在线下载并导入 ZMF 镜头库（新增/更新 {res.get('inserted', 0)} 个元件）。",
        }

    # Case 3: Direct .zmx prescription file
    if not is_html and (ext == ".zmx" or _looks_like_zmx_bytes(raw)):
        if not _looks_like_zmx_bytes(raw):
            return {"ok": False, "error": "链接返回的内容不是有效的 Zemax (.zmx) 文本处方（可能是登录页或 404）。"}
        save_name = f"{part_no}.zmx" if (part_no and not filename.lower().endswith(".zmx")) else filename
        item = catalog.ingest_zmx_bytes(save_name, raw, vendor=inferred_vendor)
        return {
            "ok": True,
            "source_url": final_url,
            "imported_count": 1,
            "item": item,
            "message": f"已下载并永久加入本地元件库：{item.get('vendor')} {item.get('part_no')}。",
        }

    # Case 4: HTML vendor page → auto-discover .zmx / .zmf / Zemax .zip link inside page!
    if is_html:
        text_html = raw.decode(enc, errors="replace")
        model_links = _extract_model_links(text_html, final_url)
        _, blocked = _detect_empty_or_js_shell(_strip_html(text_html), text_html, [], model_links)
        if blocked:
            return {
                "ok": False, "is_bot_blocked": True, "page_url": final_url,
                "error": "站点要求浏览器验证，请手动下载后导入。",
                "manual_assist": _build_manual_assist(final_url, reason="站点验证", vendor=vendor, part_no=part_no),
            }
        if model_links:
            # Prefer .zmx > zemax.zip > .zmf
            model_links.sort(
                key=lambda u: (
                    0 if u.lower().endswith(".zmx") else (1 if "zemax" in u.lower() and ".zip" in u.lower() else 2),
                    len(u),
                )
            )
            last_err = ""
            for murl in model_links[:3]:
                try:
                    sub = download_and_import_lens(
                        catalog,
                        murl,
                        vendor=inferred_vendor,
                        part_no=part_no,
                        staging_dir=staging_dir,
                        _depth=_depth + 1,
                    )
                    if sub.get("ok"):
                        sub["discovered_from_page"] = final_url
                        return sub
                    last_err = str(sub.get("error") or "")
                except Exception as exc:
                    last_err = str(exc)
            return {
                "ok": False,
                "error": f"在网页中发现了 {len(model_links)} 个疑似模型链接，但下载解析均失败（{last_err}）。可改用 web_fetch_page 读取规格后调用 import_lens_from_datasheet 入库。",
                "model_links": model_links[:5],
                "manual_assist": _build_manual_assist(final_url, reason="网页未提供可直接下载的模型", vendor=vendor, part_no=part_no),
            }
        pdf_links = _extract_pdf_links(text_html, final_url)
        return {
            "ok": False,
            "error": (
                f"该网页中未找到直接的 .zmx/.zmf/.zip 下载链接"
                f"{f'，但发现了 {len(pdf_links)} 个 PDF 规格书/图纸链接' if pdf_links else ''}。"
                "建议先用 web_fetch_page 读取内嵌规格或 PDF 规格书，再调用 import_lens_from_datasheet 入库；若为 JS 动态页，请向用户提供此官方链接由其下载 .zmx 拖入导入。"
            ),
            "page_url": final_url,
            "manual_assist": _build_manual_assist(final_url, reason="网页未提供可直接下载的模型", vendor=vendor, part_no=part_no),
            "pdf_links": pdf_links[:5],
        }

    return {"ok": False, "error": f"无法识别该链接的文件类型（Content-Type: {ct}）。"}


def import_lens_from_datasheet(
    catalog: CatalogDB,
    *,
    vendor: str,
    part_no: str,
    lens_type: str,
    diameter_mm: float,
    material: str = "N-BK7",
    center_thickness_mm: float = 4.0,
    r1_mm: float | None = None,
    r2_mm: float | None = None,
    r3_mm: float | None = None,
    material_2: str | None = None,
    center_thickness_2_mm: float | None = None,
    base_angle_deg: float | None = None,
    conic_1: float = 0.0,
    conic_2: float = 0.0,
    efl_mm: float | None = None,
    source_url: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """Create a verified catalog record from datasheet prescription parameters and persist to CatalogDB."""
    import math

    v_clean = (vendor or "WEB_DATASHEET").strip().upper()
    p_clean = (part_no or "").strip().upper()
    if not p_clean:
        return {"ok": False, "error": "型号 part_no 不能为空。"}
    if diameter_mm <= 0 or center_thickness_mm <= 0:
        return {"ok": False, "error": "口径 diameter_mm 与中心厚度 center_thickness_mm 必须为正数。"}

    sd = float(diameter_mm) / 2.0
    lt = (lens_type or "singlet").strip().lower()
    surfaces: list[SurfaceSegment] = []

    if lt == "axicon":
        if base_angle_deg is None or base_angle_deg <= 0 or base_angle_deg >= 60:
            return {"ok": False, "error": "轴锥镜必须提供有效底角 base_angle_deg（0°~60°）。"}
        c1 = -math.tan(math.radians(float(base_angle_deg)))
        surfaces = [
            SurfaceSegment(
                surf_type="standard",
                radius_mm=None,
                thickness_after_mm=float(center_thickness_mm),
                glass_after=material,
                semi_dia_mm=sd,
                comment=f"{p_clean} plane front",
            ),
            SurfaceSegment(
                surf_type="oddasph",
                radius_mm=None,
                thickness_after_mm=None,
                glass_after=None,
                semi_dia_mm=sd,
                asphere_coeffs={"a1": c1},
                comment=f"{p_clean} conical back α={base_angle_deg}°",
            ),
        ]
        category = "axicon"
    elif lt == "doublet":
        if not material_2 or not center_thickness_2_mm:
            return {"ok": False, "error": "双胶合透镜需提供 material_2 与 center_thickness_2_mm。"}
        surfaces = [
            SurfaceSegment(
                surf_type="standard",
                radius_mm=r1_mm,
                thickness_after_mm=float(center_thickness_mm),
                glass_after=material,
                semi_dia_mm=sd,
                conic=float(conic_1),
                comment=f"{p_clean} S1",
            ),
            SurfaceSegment(
                surf_type="standard",
                radius_mm=r2_mm,
                thickness_after_mm=float(center_thickness_2_mm),
                glass_after=material_2,
                semi_dia_mm=sd,
                comment=f"{p_clean} S2 cemented",
            ),
            SurfaceSegment(
                surf_type="standard",
                radius_mm=r3_mm,
                thickness_after_mm=None,
                glass_after=None,
                semi_dia_mm=sd,
                conic=float(conic_2),
                comment=f"{p_clean} S3",
            ),
        ]
        category = "achromat"
    else:
        # Singlet / meniscus / plano-convex / biconvex / asphere
        surfaces = [
            SurfaceSegment(
                surf_type="standard",
                radius_mm=r1_mm,
                thickness_after_mm=float(center_thickness_mm),
                glass_after=material,
                semi_dia_mm=sd,
                conic=float(conic_1),
                comment=f"{p_clean} S1",
            ),
            SurfaceSegment(
                surf_type="standard",
                radius_mm=r2_mm,
                thickness_after_mm=None,
                glass_after=None,
                semi_dia_mm=sd,
                conic=float(conic_2),
                comment=f"{p_clean} S2",
            ),
        ]
        category = _classify_category(p_clean, surfaces)

    est_efl, est_bfl = _estimate_paraxial_efl_bfl(surfaces)
    final_efl = float(efl_mm) if efl_mm is not None else est_efl
    src_label = (source_url or "web_datasheet").strip()
    sha = hashlib.sha256(f"{v_clean}:{p_clean}:{src_label}".encode("utf-8")).hexdigest()[:16]

    glasses_list = [material, material_2] if material_2 else [material]
    glass_summary = "/".join(glasses_list)
    rec = ParsedLensRecord(
        vendor=v_clean,
        part_no=p_clean,
        name=description or f"{v_clean} {p_clean} ({category})",
        category=category,
        shape=lt,
        num_elements=2 if lt == "doublet" else 1,
        efl_mm=round(final_efl, 4) if final_efl is not None else None,
        bfl_mm=round(est_bfl, 4) if est_bfl is not None else None,
        diameter_mm=round(float(diameter_mm), 4),
        center_thickness_mm=round(
            float(center_thickness_mm) + float(center_thickness_2_mm or 0.0), 4
        ),
        primary_glass=material,
        glasses=glasses_list,
        catalogs=["SCHOTT", "CDGM", "OHARA"],
        ref_wavelength_um=0.5876,
        wavelengths_um=[0.5876],
        surfaces=surfaces,
        supported=True,
        unsupported_reason="",
        fidelity="exact_vendor",
        source_file=src_label[:200],
        source_sha256=sha,
    )
    catalog.upsert_records([rec])
    row = catalog.get_by_vendor_part(v_clean, p_clean)
    if row is None:
        return {"ok": False, "error": "入库后未能读回记录。"}
    item = catalog.row_to_item(row)
    return {
        "ok": True,
        "item": item,
        "message": f"已按规格书参数永久入库：{v_clean} {p_clean}（Ø{diameter_mm}mm, {glass_summary}）。",
    }
