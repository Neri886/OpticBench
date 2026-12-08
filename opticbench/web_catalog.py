"""Web optical search, vendor page scraping, and online ZMX/ZMF/datasheet lens import."""

from __future__ import annotations

import base64
import hashlib
import html
import io
import ipaddress
import os
import re
import socket
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse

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
_EDMUND_PART_RE = re.compile(r"#?(\d{2}-\d{3})\b")
_MODEL_LINK_RE = re.compile(
    r'href\s*=\s*["\']([^"\']+(?:\.zmx|\.zmf|zemax[^"\']*\.zip|optical[^"\']*\.zip)[^"\']*)["\']',
    re.IGNORECASE,
)


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        if _is_forbidden_ip(ip_obj.ipv4_mapped):
            return True
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    )


def _resolve_and_validate_public_url(url: str) -> tuple[str, str, int, str]:
    """Validate URL scheme/host and resolve DNS once, returning (url, host, port, pinned_public_ip)."""
    u = (url or "").strip()
    parsed = urlparse(u)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"仅允许公开的 http/https 链接，收到: {url}")
    host = (parsed.hostname or "").lower()
    if not host or host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("出于安全策略，禁止抓取本机或内网地址。")
    default_port = 443 if parsed.scheme == "https" else 80
    port = parsed.port or default_port

    try:
        ip = ipaddress.ip_address(host)
        if _is_forbidden_ip(ip):
            raise ValueError("出于安全策略，禁止抓取私网或保留 IP 地址。")
        return u, host, port, str(ip)
    except ValueError as exc:
        if "禁止抓取" in str(exc):
            raise

    # Domain name — resolve once, validate EVERY returned IP, and pin the verified address
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"无法解析目标域名 {host}，已拦截外联请求。") from exc
    if not infos:
        raise ValueError(f"域名 {host} 未返回任何可用地址，已拦截。")
    pinned_ip: str | None = None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if _is_forbidden_ip(ip):
            raise ValueError("出于安全策略，域名解析到内网/保留地址，已拦截。")
        if pinned_ip is None:
            pinned_ip = str(ip)
    assert pinned_ip is not None
    return u, host, port, pinned_ip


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


def _safe_stream_get(
    url: str,
    *,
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
            current, host, port, pinned_ip = _resolve_and_validate_public_url(current)
            pinned_url, req_headers, extensions = _build_pinned_request(current, host, port, pinned_ip)
            req = cli.build_request("GET", pinned_url, headers=req_headers, extensions=extensions)
            r = cli.send(req, stream=True, follow_redirects=False)
            try:
                if r.status_code in (301, 302, 303, 307, 308):
                    loc = r.headers.get("location")
                    if not loc:
                        raise ValueError("重定向响应缺少 Location 头。")
                    current = urljoin(current, loc.strip())
                    continue
                r.raise_for_status()
                cl = r.headers.get("content-length")
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    raise ValueError(f"远程文件声明体积超过上限（{max_bytes // (1024 * 1024)} MB），已拒绝下载。")
                buf = bytearray()
                for chunk in r.iter_bytes(chunk_size=65536):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise ValueError(f"远程文件流式读取超过上限（{max_bytes // (1024 * 1024)} MB），已中止。")
                ct = (r.headers.get("content-type") or "").lower()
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


def _extract_model_links(raw_html: str, base_url: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for m in _MODEL_LINK_RE.finditer(raw_html):
        href = html.unescape(m.group(1)).strip()
        abs_url = urljoin(base_url, href)
        if abs_url not in seen and abs_url.startswith(("http://", "https://")):
            seen.add(abs_url)
            found.append(abs_url)
    # Also scan generic hrefs mentioning zemax & download/file
    for m in re.finditer(r'href\s*=\s*["\']([^"\']+)["\']', raw_html, re.IGNORECASE):
        href = html.unescape(m.group(1)).strip()
        hl = href.lower()
        if any(k in hl for k in (".zmx", ".zmf")) or ("zemax" in hl and any(k in hl for k in (".zip", "download", "doc", "file"))):
            abs_url = urljoin(base_url, href)
            if abs_url not in seen and abs_url.startswith(("http://", "https://")):
                seen.add(abs_url)
                found.append(abs_url)
    return found[:12]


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


def _search_via_github(query: str, max_results: int) -> list[dict[str, Any]]:
    with httpx.Client(
        timeout=12.0,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "OpticBench-Harness/1.0"},
    ) as client:
        r = client.get(
            "https://api.github.com/search/repositories",
            params={"q": query, "per_page": min(max_results, 6)},
        )
        if r.status_code != 200:
            return []
        data = r.json()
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
    with httpx.Client(timeout=18.0, headers=_DEFAULT_HEADERS, follow_redirects=True) as client:
        r = client.get(url)
        r.raise_for_status()
        page = r.text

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
    with httpx.Client(timeout=15.0, headers=_DEFAULT_HEADERS, follow_redirects=True) as client:
        r = client.get(url)
        if r.status_code != 200:
            return []
        page = r.text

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
        try:
            hits = fn(search_q, max_n)
            if hits:
                results = hits
                provider_used = pname
                break
        except Exception as exc:
            errors.append(f"{pname}: {exc}")

    hints = _vendor_candidate_hints(q)
    seen_urls = {r["url"] for r in results}
    for h in hints:
        if h["url"] not in seen_urls:
            results.append(h)
            seen_urls.add(h["url"])

    return {
        "ok": bool(results),
        "query": q,
        "effective_query": search_q,
        "provider": provider_used or ("vendor_hint" if results else "none"),
        "count": len(results),
        "results": results[: max_n + 2],
        "errors": errors if not results else [],
    }


def web_fetch_page(url: str, *, max_chars: int = 7000) -> dict[str, Any]:
    """Fetch a public webpage with hop-by-hop SSRF validation and strict 2 MB streaming limit."""
    final_url, ct, enc, raw_bytes = _safe_stream_get(url, max_bytes=2 * 1024 * 1024, timeout_s=20.0)
    if final_url.lower().endswith((".zmx", ".zmf", ".zip")) or "application/zip" in ct:
        return {
            "ok": True,
            "url": final_url,
            "content_type": ct,
            "is_binary_model": True,
            "model_links": [final_url],
            "text_preview": f"该链接为光学模型文件（{len(raw_bytes)} 字节），请直接调用 download_and_import_lens 导入镜头库。",
        }

    text_html = raw_bytes.decode(enc, errors="replace")
    model_links = _extract_model_links(text_html, final_url)
    clean_text = _strip_html(text_html)
    return {
        "ok": True,
        "url": final_url,
        "content_type": ct,
        "is_binary_model": False,
        "model_links": model_links,
        "text_preview": clean_text[: max(500, min(int(max_chars), 12000))],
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

    # Case 1: ZIP archive containing .zmx / .zmf files
    if ext == ".zip" or "zip" in ct or raw[:2] == b"PK":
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
    if ext == ".zmf":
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
    if ext == ".zmx" or _looks_like_zmx_bytes(raw):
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
    if "html" in ct or b"<html" in raw[:1024].lower():
        text_html = raw.decode(enc, errors="replace")
        model_links = _extract_model_links(text_html, final_url)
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
            }
        return {
            "ok": False,
            "error": "该网页中未找到直接的 .zmx/.zmf/.zip 下载链接。建议先用 web_fetch_page 读取该页面的曲率/厚/材料参数，再调用 import_lens_from_datasheet 入库。",
            "page_url": final_url,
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
                thickness_mm=float(center_thickness_mm),
                material=material,
                semi_diameter_mm=sd,
                comment=f"{p_clean} plane front",
            ),
            SurfaceSegment(
                surf_type="oddasph",
                radius_mm=None,
                thickness_mm=0.0,
                material="AIR",
                semi_diameter_mm=sd,
                asphere_coeffs={"1": c1},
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
                thickness_mm=float(center_thickness_mm),
                material=material,
                semi_diameter_mm=sd,
                conic=float(conic_1),
                comment=f"{p_clean} S1",
            ),
            SurfaceSegment(
                surf_type="standard",
                radius_mm=r2_mm,
                thickness_mm=float(center_thickness_2_mm),
                material=material_2,
                semi_diameter_mm=sd,
                comment=f"{p_clean} S2 cemented",
            ),
            SurfaceSegment(
                surf_type="standard",
                radius_mm=r3_mm,
                thickness_mm=0.0,
                material="AIR",
                semi_diameter_mm=sd,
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
                thickness_mm=float(center_thickness_mm),
                material=material,
                semi_diameter_mm=sd,
                conic=float(conic_1),
                comment=f"{p_clean} S1",
            ),
            SurfaceSegment(
                surf_type="standard",
                radius_mm=r2_mm,
                thickness_mm=0.0,
                material="AIR",
                semi_diameter_mm=sd,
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
