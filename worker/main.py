import os
import time
import json
import hashlib
import re
import requests
import fitz  # PyMuPDF
import xml.etree.ElementTree as ET
from typing import List, Dict, Any, Optional, Tuple
from urllib.parse import urlparse, quote_plus

from fastapi import FastAPI, HTTPException, Request
from supabase import create_client, Client
from openai import OpenAI
from weasyprint import HTML

app = FastAPI()

# ----------------------------
# Env
# ----------------------------
def must_env(name: str) -> str:
    v = os.getenv(name)
    if not v:
        raise RuntimeError(f"Missing env: {name}")
    return v


SUPABASE_URL = must_env("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = must_env("SUPABASE_SERVICE_ROLE_KEY")
WORKER_SECRET = must_env("WORKER_SECRET")
OPENAI_API_KEY = must_env("OPENAI_API_KEY")

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5.1")

# Chunk sizes
MANUAL_CHUNK_SIZE = int(os.getenv("MANUAL_CHUNK_SIZE", "24000"))
EASA_CHUNK_SIZE = int(os.getenv("EASA_CHUNK_SIZE", "24000"))

# Cap reduce inputs
CHECKLIST_MAX_CHARS = int(os.getenv("CHECKLIST_MAX_CHARS", "250000"))

# Web enrichment
WEB_ENRICHMENT = os.getenv("WEB_ENRICHMENT", "true").strip().lower() in ("1", "true", "yes", "on")
WEB_TIMEOUT = int(os.getenv("WEB_TIMEOUT", "12"))
WEB_MAX_SIGNALS = int(os.getenv("WEB_MAX_SIGNALS", "12"))
WEB_MAX_QUERIES = int(os.getenv("WEB_MAX_QUERIES", "6"))
WEB_ALLOW_TRANSPORTSTYRELSEN = os.getenv("WEB_ALLOW_TRANSPORTSTYRELSEN", "false").strip().lower() in ("1", "true", "yes", "on")

WHITELIST_DOMAINS = [
    "easa.europa.eu",
    "eur-lex.europa.eu",
]
if WEB_ALLOW_TRANSPORTSTYRELSEN:
    WHITELIST_DOMAINS.append("transportstyrelsen.se")

# Clients
sb: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
oa = OpenAI(api_key=OPENAI_API_KEY)

# ----------------------------
# Auth
# ----------------------------
def require_worker_secret(req: Request):
    got = req.headers.get("x-worker-secret")
    if got != WORKER_SECRET:
        raise HTTPException(401, "Unauthorized")


# ----------------------------
# Supabase helpers
# ----------------------------
def _extract_signed_url(obj: Any) -> Optional[str]:
    """
    supabase-py/storage3 versions differ. Handle dict/object shapes.
    """
    if obj is None:
        return None

    if isinstance(obj, dict):
        for k in ("signedURL", "signedUrl", "signed_url"):
            if k in obj and isinstance(obj[k], str):
                return obj[k]
        data = obj.get("data")
        if isinstance(data, dict):
            for k in ("signedURL", "signedUrl", "signed_url"):
                if k in data and isinstance(data[k], str):
                    return data[k]
        return None

    for k in ("signedURL", "signedUrl", "signed_url"):
        if hasattr(obj, k):
            v = getattr(obj, k)
            if isinstance(v, str):
                return v
    if hasattr(obj, "data"):
        data = getattr(obj, "data")
        if isinstance(data, dict):
            for k in ("signedURL", "signedUrl", "signed_url"):
                v = data.get(k)
                if isinstance(v, str):
                    return v
    return None


def download_from_supabase(bucket: str, path: str) -> bytes:
    signed = sb.storage.from_(bucket).create_signed_url(path, 60 * 10)
    url = _extract_signed_url(signed)
    if not url:
        raise RuntimeError(f"Failed to create signed URL for {bucket}/{path}")

    r = requests.get(url, timeout=180)
    r.raise_for_status()
    return r.content


def upload_to_supabase(bucket: str, path: str, data: bytes, content_type: str = "application/octet-stream"):
    sb.storage.from_(bucket).upload(
        path,
        data,
        file_options={"contentType": content_type, "upsert": "true"},
    )


# ----------------------------
# Regulations library (reglib)
# ----------------------------
def _normalize_refs(refs: Any) -> List[str]:
    """Normalize reg_refs from jsonb/list/str into a clean lowercase list."""
    if refs is None:
        return []
    if isinstance(refs, str):
        s = refs.strip()
        if not s:
            return []
        try:
            v = json.loads(s)
            refs = v
        except Exception:
            refs = [s]
    if not isinstance(refs, list):
        refs = [refs]
    out: List[str] = []
    for r in refs:
        if r is None:
            continue
        rr = str(r).strip().lower()
        if rr:
            out.append(rr)
    return out


def resolve_reg_sets(package: str, refs: Any, version: Optional[str]) -> List[Dict[str, Any]]:
    """Resolve (package, ref, version/latest) to reg_sets rows."""
    pkg = (package or "").strip().lower()
    if not pkg:
        raise RuntimeError("Missing reg_package")

    ref_list = _normalize_refs(refs)
    if not ref_list:
        raise RuntimeError("Job reg_refs must be a non-empty array")

    ver = (version or "latest").strip().lower()

    rows: List[Dict[str, Any]] = []
    for r in ref_list:
        if ver != "latest":
            q = sb.table("reg_sets").select("*").eq("package", pkg).eq("ref", r).eq("version", ver).single()
        else:
            q = sb.table("reg_sets").select("*").eq("package", pkg).eq("ref", r).eq("is_latest", True).single()

        res = q.execute()
        row = getattr(res, "data", None) if not isinstance(res, dict) else res.get("data")
        if not row:
            raise RuntimeError(f"Reg set not found: package={pkg} ref={r} version={ver}")
        rows.append(row)

    return rows


def download_reglib_text(storage_prefix: str, filename: str) -> str:
    """
    Download a reglib source under storage_prefix and return as plain text.
    Supports .txt/.md, .xml (WordprocessingML), and .pdf.
    """
    prefix = (storage_prefix or "").strip().strip("/")
    if not prefix:
        raise RuntimeError("reg_sets.storage_prefix is empty")

    fn = (filename or "").strip()
    if not fn:
        raise RuntimeError("Missing reg file name")

    path = f"{prefix}/{fn}"
    b = download_from_supabase("reglib", path)

    low = fn.lower()
    if low.endswith(".xml"):
        return extract_word_xml_text(b, max_chars=20_000_000)
    if low.endswith(".pdf"):
        return extract_pdf_text(b, max_pages=8000, max_chars=20_000_000)

    # default text
    return b.decode("utf-8", errors="ignore")


def download_reglib_json(storage_prefix: str, filename: str) -> Dict[str, Any]:
    """Download and parse a JSON file from reglib under storage_prefix."""
    txt = download_reglib_text(storage_prefix, filename)
    try:
        return json.loads(txt)
    except Exception as e:
        raise RuntimeError(f"Failed to parse JSON reglib file {storage_prefix}/{filename}: {e}")


def checklist_json_to_text(obj: Dict[str, Any], org_types: Optional[List[str]] = None) -> str:
    """
    Convert checklist.json structure to plain text lines for the LLM.

    Supports BOTH:
    1) Old format: items[] with {id/ref, requirement}
    2) New format: items[] with {item_id, regulation, title, requirement_text}
    """
    items = obj.get("items", [])
    if not isinstance(items, list):
        return ""

    # Normalize org types for filtering
    org_norm: List[str] = []
    if isinstance(org_types, list):
        for o in org_types:
            if not o:
                continue
            s = str(o).strip().lower().replace("_", "-").replace(" ", "-")
            if s:
                org_norm.append(s)

    def _extract_org_list(val: Any) -> List[str]:
        if val is None:
            return []
        if isinstance(val, dict):
            # Try nested keys
            for k in ("org_types", "org_type", "organization_types", "applies_to", "applicable_to"):
                if k in val:
                    return _extract_org_list(val.get(k))
            return []
        if isinstance(val, list):
            out = []
            for x in val:
                if x is None:
                    continue
                s = str(x).strip().lower().replace("_", "-").replace(" ", "-")
                if s:
                    out.append(s)
            return out
        if isinstance(val, str):
            parts = [p.strip() for p in val.replace(";", ",").split(",")]
            return [p.lower().replace("_", "-").replace(" ", "-") for p in parts if p]
        return []

    def _org_match(allowed: List[str], blocked: List[str]) -> bool:
        # If no org filtering requested, include all
        if not org_norm:
            return True
        allowed_set = set([a for a in allowed if a])
        blocked_set = set([b for b in blocked if b])
        if blocked_set and any(o in blocked_set for o in org_norm):
            return False
        if not allowed_set:
            return True
        if "all" in allowed_set or "any" in allowed_set:
            return True
        return any(o in allowed_set for o in org_norm)

    lines: List[str] = []
    for it in items:
        if not isinstance(it, dict):
            continue

        allowed = _extract_org_list(
            it.get("org_types")
            or it.get("org_type")
            or it.get("organization_types")
            or it.get("applies_to")
            or it.get("applicable_to")
            or it.get("applicability")
        )
        blocked = _extract_org_list(it.get("not_applicable_to") or it.get("excludes"))

        if not _org_match(allowed, blocked):
            continue

        # New format
        item_id = it.get("item_id")
        reg = it.get("regulation")
        title = it.get("title")
        req_text = it.get("requirement_text")

        if item_id and req_text:
            left = str(reg or item_id).strip()
            t = (str(title).strip() + " — ") if title else ""
            lines.append(f"{left}: {t}{str(req_text).strip()}")
            continue

        # Old format
        ref = it.get("id") or it.get("ref")
        req = it.get("requirement")
        if ref and req:
            lines.append(f"{str(ref).strip()}: {str(req).strip()}")

    return "\n".join(lines)


# ----------------------------
# Evidence + PDF parsing
# ----------------------------
def cap_and_dedupe_evidence(items: List[Dict[str, Any]], max_items: int = 260) -> List[Dict[str, Any]]:
    """
    Deduplicate by (kind+text hash), keep order, cap count.
    Keeps other fields (e.g., locator) from the first occurrence.
    """
    seen = set()
    out = []
    for it in items:
        text = (it.get("text") or "").strip()
        kind = (it.get("kind") or "").strip()
        if not text:
            continue
        h = hashlib.sha256((kind + "\n" + text).encode("utf-8")).hexdigest()
        if h in seen:
            continue
        seen.add(h)
        out.append(it)
        if len(out) >= max_items:
            break
    return out


def extract_word_xml_text(xml_bytes: bytes, max_chars: int = 2_000_000) -> str:
    """
    Extract plain text from EASA 'Easy Access' XML that is WordprocessingML
    (Word XML / DOCX-as-XML style). We pull all w:t text nodes and insert
    newlines at paragraph boundaries for readability.
    """
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        # Fallback: decode as text if XML parsing fails
        return xml_bytes.decode("utf-8", errors="ignore")[:max_chars]

    # WordprocessingML namespace (common)
    ns_w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

    parts = []
    total = 0

    # Iterate paragraphs -> keep structure
    for p in root.iter(f"{ns_w}p"):
        # Collect all text runs in paragraph
        tnodes = []
        for t in p.iter(f"{ns_w}t"):
            if t.text:
                tnodes.append(t.text)
        if not tnodes:
            continue
        line = "".join(tnodes).strip()
        if not line:
            continue

        # Add newline per paragraph
        add = line + "\n"
        if total + len(add) > max_chars:
            add = add[: max(0, max_chars - total)]
        parts.append(add)
        total += len(add)
        if total >= max_chars:
            break

    out = "".join(parts).strip()
    if not out:
        # Fallback: pull any text nodes if paragraph traversal failed
        tnodes = [t.text for t in root.iter(f"{ns_w}t") if t.text]
        out = "\n".join([x.strip() for x in tnodes if x.strip()])[:max_chars]
    return out


def extract_pdf_text(pdf_bytes: bytes, max_pages: int = 2000, max_chars: int = 2_000_000) -> str:
    """
    Extract text from PDF using PyMuPDF. Safe caps.
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    parts = []
    total = 0
    pages = min(len(doc), max_pages)
    for i in range(pages):
        txt = doc[i].get_text("text") or ""
        if not txt.strip():
            continue
        if total + len(txt) > max_chars:
            txt = txt[: max(0, max_chars - total)]
        parts.append(txt)
        total += len(txt)
        if total >= max_chars:
            break
    doc.close()
    return "\n".join(parts)

def extract_pdf_text_range(pdf_bytes: bytes, page_start: int, page_end: int, max_chars: int = 200_000) -> str:
    """
    Extract text from a specific page range (1-based, inclusive).
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    total_pages = len(doc)
    start = max(1, page_start)
    end = max(start, page_end)
    start_idx = min(start - 1, total_pages - 1)
    end_idx = min(end - 1, total_pages - 1)

    parts = []
    total = 0
    for i in range(start_idx, end_idx + 1):
        txt = doc[i].get_text("text") or ""
        if not txt.strip():
            continue
        if total + len(txt) > max_chars:
            txt = txt[: max(0, max_chars - total)]
        parts.append(txt)
        total += len(txt)
        if total >= max_chars:
            break
    doc.close()
    return "\n".join(parts)

def truncate(s: str, max_chars: int, label: str) -> str:
    if not s:
        return ""
    if len(s) <= max_chars:
        return s
    return s[:max_chars] + f"\n\n[{label}: TRUNCATED to {max_chars} chars]\n"


def chunk_text(s: str, chunk_size: int) -> List[str]:
    if not s:
        return []
    out = []
    i = 0
    n = len(s)
    while i < n:
        out.append(s[i : i + chunk_size])
        i += chunk_size
    return out

# ----------------------------
# PDF chapter division
# ----------------------------
CHAPTER_RE = re.compile(
    r"^\s*(?:chapter|chap\.|section|sec\.|kapitel)?\s*"
    r"(?P<num>0|[1-9]\d*)(?:\.(?P<sub>\d+))?"
    r"\s*[-–:]\s*(?P<title>.+)$",
    re.IGNORECASE,
)

NUM_TITLE_RE = re.compile(
    r"^\s*(?P<num>0|[1-9]\d*(?:\.\d+)*)\s+[-–:]?\s*(?P<title>.+?)\s*$"
)

def _clean_title(s: str) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip())
    # vanliga skräprader i headers
    s = re.sub(r"(revision|rev\.|issue|effective date)\b.*$", "", s, flags=re.I).strip()
    return s

def _parse_key_and_title(raw_title: str) -> Tuple[Optional[str], str]:
    t = _clean_title(raw_title)
    if not t:
        return None, "Untitled"

    m = CHAPTER_RE.match(t)
    if m:
        num = m.group("num")
        sub = m.group("sub")
        key = f"{num}.{sub}" if sub else str(num)
        return key, _clean_title(m.group("title"))

    m2 = NUM_TITLE_RE.match(t)
    if m2:
        return m2.group("num"), _clean_title(m2.group("title"))

    return None, t

def build_sections_from_outline(doc: fitz.Document) -> Optional[List[Dict[str, Any]]]:
    toc = doc.get_toc(simple=True)  # [[lvl, title, page], ...] page är 1-baserad
    if not toc:
        return None

    # Ta endast nivå 1 som "kapitel". Om PDF har konstig nivåstruktur kan du justera.
    lvl1 = [x for x in toc if len(x) >= 3 and x[0] == 1 and isinstance(x[2], int)]
    if len(lvl1) < 2:
        # Om allt ligger på lvl 2 osv kan du fallbacka:
        lvl_min = min((x[0] for x in toc if len(x) >= 3 and isinstance(x[2], int)), default=None)
        if lvl_min is None:
            return None
        lvl1 = [x for x in toc if len(x) >= 3 and x[0] == lvl_min and isinstance(x[2], int)]

    starts = []
    for lvl, title, page in lvl1:
        p = max(1, min(page, doc.page_count))  # clamp
        key, clean = _parse_key_and_title(title)
        starts.append((p, key, clean, title))

    # Dedupe på startpage
    seen = set()
    uniq = []
    for p, key, clean, raw in sorted(starts, key=lambda x: x[0]):
        if p in seen:
            continue
        seen.add(p)
        uniq.append((p, key, clean))

    if len(uniq) < 1:
        return None

    sections = []
    for i, (p, key, title) in enumerate(uniq):
        start_page = p
        end_page = (uniq[i + 1][0] - 1) if i + 1 < len(uniq) else doc.page_count
        if end_page < start_page:
            continue
        sections.append({
            "section_key": key,                   # kan vara "0"
            "title": title,
            "page_start": start_page,
            "page_end": end_page,
            "source": "outline",
        })
    return sections or None

def build_sections_by_heading_fallback(doc: fitz.Document, max_scan_pages: int = 200) -> Optional[List[Dict[str, Any]]]:
    # Enkel fallback: leta efter rubriker i toppen av sidan som börjar med 0/1/2/.. eller "Chapter 0"
    candidates = []
    scan = min(doc.page_count, max_scan_pages)

    for i in range(scan):
        page = doc.load_page(i)
        text = page.get_text("text") or ""
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        top = lines[:12]  # "top-of-page" heuristik

        hit = None
        for l in top:
            # undvik headers/footers som alltid återkommer (om du vill: spara frekvenser)
            m = CHAPTER_RE.match(l) or NUM_TITLE_RE.match(l)
            if m:
                if m.re is CHAPTER_RE:
                    num = m.group("num")
                    sub = m.group("sub")
                    key = f"{num}.{sub}" if sub else str(num)
                    title = _clean_title(m.group("title"))
                else:
                    key = m.group("num")
                    title = _clean_title(m.group("title"))
                # minimikrav: titel måste vara nåt vettigt
                if title and len(title) >= 3:
                    hit = (i + 1, key, title)  # pdf-sidor är 1-baserade i DB här
                    break

        if hit:
            candidates.append(hit)

    # Dedupe och sort
    seen_pages = set()
    uniq = []
    for p, key, title in sorted(candidates, key=lambda x: x[0]):
        if p in seen_pages:
            continue
        seen_pages.add(p)
        uniq.append((p, key, title))

    if len(uniq) < 2:
        return None

    sections = []
    for idx, (p, key, title) in enumerate(uniq):
        start_page = p
        end_page = (uniq[idx + 1][0] - 1) if idx + 1 < len(uniq) else doc.page_count
        if end_page < start_page:
            continue
        sections.append({
            "section_key": key,
            "title": title,
            "page_start": start_page,
            "page_end": end_page,
            "source": "heading",
        })
    return sections or None


# ----------------------------
# Web enrichment (whitelist only)
# ----------------------------
_REF_RE = re.compile(r"\b[A-Z]{2,5}\.[A-Z]{2,5}\.\d{3}\b")  # e.g. ORO.GEN.200


def _is_whitelisted_url(url: str) -> bool:
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return False
    return any(host == d or host.endswith("." + d) for d in WHITELIST_DOMAINS)


def _http_get_text(url: str, timeout: int) -> str:
    if not _is_whitelisted_url(url):
        raise RuntimeError(f"Non-whitelisted URL blocked: {url}")
    r = requests.get(url, timeout=timeout, headers={"User-Agent": "ReguloWorker/1.0"})
    r.raise_for_status()
    return r.text


def _extract_title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
    if not m:
        return ""
    t = re.sub(r"\s+", " ", m.group(1)).strip()
    return t[:180]


def _build_update_queries(checklist_text: str, max_queries: int) -> List[str]:
    refs = list(dict.fromkeys([m.group(0) for m in _REF_RE.finditer(checklist_text or "")]))
    refs = refs[: max(1, min(len(refs), max_queries))]
    if not refs:
        return ["Easy Access AMC GM ED Decision"]
    return refs


def _easa_search_url(q: str) -> str:
    return f"https://www.easa.europa.eu/en/search?search_api_fulltext={quote_plus(q)}"


def _eurlex_search_url(q: str) -> str:
    return f"https://eur-lex.europa.eu/search.html?text={quote_plus(q)}"


def fetch_update_signals(checklist_text: str) -> List[Dict[str, Any]]:
    """
    Best-effort: fetch small number of "update signals" from whitelisted sources.
    Never fails the job: returns [] on any errors.
    """
    if not WEB_ENRICHMENT:
        return []

    signals: List[Dict[str, Any]] = []
    queries = _build_update_queries(checklist_text, WEB_MAX_QUERIES)

    candidates: List[Tuple[str, str]] = []
    for q in queries:
        candidates.append(("easa_search", _easa_search_url(q)))
        candidates.append(("eurlex_search", _eurlex_search_url(q)))

    candidates = candidates[: max(1, WEB_MAX_QUERIES * 2)]

    for kind, url in candidates:
        if len(signals) >= WEB_MAX_SIGNALS:
            break
        try:
            html = _http_get_text(url, timeout=WEB_TIMEOUT)
            title = _extract_title(html) or f"{kind} result"
            signals.append({
                "kind": "WEB_UPDATE",
                "text": f"{title} — {url}",
                "locator": {"chunk_id": None, "page": None, "section": None}
            })
        except Exception:
            continue

    return cap_and_dedupe_evidence(signals, max_items=WEB_MAX_SIGNALS)


# ----------------------------
# OpenAI calls
# ----------------------------
def _openai_call_json(messages: List[Dict[str, str]]) -> Any:
    resp = oa.chat.completions.create(
        model=OPENAI_MODEL,
        messages=messages,
        temperature=0.1,
        response_format={"type": "json_object"},
    )
    content = resp.choices[0].message.content
    return json.loads(content)


def build_map_prompt(kind: str, chunk: str) -> List[Dict[str, str]]:
    system = (
        "You are a compliance evidence extractor.\n"
        "Extract only concrete, citable evidence.\n"
        "Return JSON with key 'items' as a list of objects: {text}.\n"
        "Keep items short (1-3 sentences), specific, and non-duplicative.\n"
        "Do NOT invent facts.\n"
    )
    user = f"KIND={kind}\n\nTEXT:\n{chunk}\n\nReturn JSON."
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def map_extract(kind: str, full_text: str, chunk_size: int) -> List[Dict[str, Any]]:
    """
    Extract evidence items from text and attach a locator so the UI can open snippets.
    Locator is chunk-based (page is None for now).
    """
    items: List[Dict[str, Any]] = []

    prefix = "x_"
    if kind == "MANUAL":
        prefix = "m_"
    elif kind == "REGULATION":
        prefix = "r_"
    elif kind == "WEB_UPDATE":
        prefix = "w_"

    chunks = chunk_text(full_text, chunk_size)
    for cidx, chunk in enumerate(chunks, 1):
        if not chunk.strip():
            continue

        data = _openai_call_json(build_map_prompt(kind, chunk))
        got = data.get("items", [])
        if isinstance(got, list):
            for it in got:
                if not isinstance(it, dict):
                    continue
                txt = (it.get("text") or "").strip()
                if not txt:
                    continue
                items.append({
                    "kind": kind,
                    "text": txt,
                    "locator": {
                        "chunk_id": f"{prefix}{cidx:04d}",
                        "page": None,
                        "section": None
                    }
                })

    return items


def build_reduce_messages(title: str, checklist_text: str, evidence: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """
    HYBRID reduce:
    - Checklist is contract
    - Evidence items can include:
      - MANUAL: proof for compliance
      - REGULATION: primary uploaded reg text excerpts (primary reference)
      - WEB_UPDATE: update signals ONLY for context, never for status
    """
    system_prompt = (
        "You are an aviation compliance auditor for a SaaS platform.\n"
        "\n"
        "HYBRID RULES (STRICT):\n"
        "- The CHECKLIST is the contract. Do NOT add/remove requirements.\n"
        "- Status decisions MUST be based on MANUAL evidence vs the checklist requirement.\n"
        "- REGULATION evidence helps interpretation only (primary reference), but status still depends on MANUAL.\n"
        "- WEB_UPDATE evidence is CONTEXT ONLY. Never mark Missing/Noncompliant based solely on WEB_UPDATE.\n"
        "- Be conservative. If unclear, prefer Needs review.\n"
        "\n"
        "Return ONLY valid JSON with keys: short_summary, html_body, results.\n"
        "\n"
        "STATUS DEFINITIONS (STRICT):\n"
        "- compliant: Clear, specific MANUAL evidence fulfills the requirement.\n"
        "- partial: Some MANUAL evidence exists but incomplete/outdated/too generic or missing required elements.\n"
        "- needs_review: Evidence is ambiguous OR applicability is uncertain.\n"
        "- missing: No relevant MANUAL evidence supports the requirement.\n"
        "- not_applicable: Clearly not applicable to the selected scope.\n"
        "\n"
        "HTML rules:\n"
        "- html_body MUST be a <table> with <thead> and <tbody>.\n"
        "- Table columns: Reference | Requirement | Status | Evidence | Notes\n"
        "- Evidence must cite evidence item numbers like [E12].\n"
        "- Notes should include 'Regulatory context:' ONLY if there are WEB_UPDATE signals relevant.\n"
        "- Do not include long quotes.\n"
        "\n"
        "Additionally, return 'results' as an array where each row contains:\n"
        "- regulation (string)\n"
        "- title (string)\n"
        "- requirement_text (string)\n"
        "- status (one of: compliant|partial|missing|needs_review|not_applicable)\n"
        "- finding_summary (string)\n"
        "- notes (string)\n"
        "- evidence_refs (array of strings like [\"E3\",\"E7\"]; NO square brackets)\n"
        "- gaps (array of strings)\n"
        "- recommendations (array of strings)\n"
        "Make sure evidence_refs matches the [E#] you cite in html_body.\n"
    )

    ev_lines = []
    for idx, it in enumerate(evidence, 1):
        ev_lines.append(f"[E{idx}] ({it.get('kind','')}) {it.get('text','')}")
    ev_blob = "\n".join(ev_lines)

    user_prompt = (
        f"TITLE:\n{title}\n\n"
        "=== CHECKLIST (requirements) ===\n"
        f"{checklist_text}\n\n"
        "=== EVIDENCE ITEMS (MANUAL / REGULATION / WEB_UPDATE) ===\n"
        f"{ev_blob}\n\n"
        "IMPORTANT:\n"
        "- Use MANUAL items for compliance status.\n"
        "- Use WEB_UPDATE only to add context in Notes (e.g., 'possible update signal').\n"
        "\n"
        "Return JSON: {short_summary: string, html_body: string, results: array}."
    )

    return [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}]


def openai_reduce(title: str, checklist_text: str, evidence: List[Dict[str, Any]]) -> Tuple[str, str, List[Dict[str, Any]]]:
    data = _openai_call_json(build_reduce_messages(title, checklist_text, evidence))
    short_summary = (data.get("short_summary") or "").strip()
    html_body = (data.get("html_body") or "").strip()
    results = data.get("results") or []

    if not html_body.lower().startswith("<table"):
        raise RuntimeError("Reduce did not return an HTML table")

    if not isinstance(results, list):
        results = []

    # Basic normalization: ensure each row has status and evidence_refs list.
    normed: List[Dict[str, Any]] = []
    for r in results:
        if not isinstance(r, dict):
            continue
        st = (r.get("status") or "").strip()
        if st:
            st = st.lower()
        if st not in ("compliant", "partial", "missing", "needs_review", "not_applicable"):
            map_old = {
                "needs update": "partial",
                "needs_update": "partial",
                "need review": "needs_review",
                "needs review": "needs_review",
                "n/a": "not_applicable",
                "na": "not_applicable",
            }
            st = map_old.get(st, "needs_review")
        evr = r.get("evidence_refs")
        if not isinstance(evr, list):
            evr = []
        cleaned = []
        for x in evr:
            if not x:
                continue
            s = str(x).strip()
            s = s.replace("[", "").replace("]", "")
            cleaned.append(s)
        r["evidence_refs"] = cleaned
        r["status"] = st
        normed.append(r)

    return short_summary, html_body, normed


def html_wrap(title: str, inner_table_html: str) -> str:
    safe_title = title.replace("<", "&lt;").replace(">", "&gt;")
    return f"""
<!doctype html>
<html>
  <head>
    <meta charset="utf-8" />
    <title>{safe_title}</title>
    <style>
      body {{ font-family: Arial, sans-serif; padding: 24px; }}
      h1 {{ font-size: 18px; margin: 0 0 16px 0; }}
      h2 {{ font-size: 15px; margin: 16px 0 8px 0; }}
      table {{ width: 100%; border-collapse: collapse; }}
      th, td {{ border: 1px solid #ddd; padding: 8px; vertical-align: top; }}
      th {{ background: #f5f5f5; text-align: left; }}
      .small {{ color: #666; font-size: 12px; }}
      .section {{ margin-top: 12px; }}
    </style>
  </head>
  <body>
    <h1>{safe_title}</h1>
    <div class="small">Hybrid mode: checklist contract + regulation primary + web update signals (context only)</div>
    {inner_table_html}
  </body>
</html>
""".strip()


def handle_manual_ingest(job: Dict[str, Any]):
    job_id = job["id"]
    manual_path = job.get("manual_path")
    if not manual_path:
        raise RuntimeError("manual_ingest job missing manual_path")

    # 1. Hämta manual-raden
    manual = (
        sb.table("manuals")
          .select("*")
          .eq("file_path", manual_path)
          .single()
          .execute()
          .data
    )
    if not manual:
        raise RuntimeError("Manual not found for path")

    # 2. Ladda ner PDF (FRÅN manuals-bucket)
    pdf_bytes = download_from_supabase("manuals", manual_path)
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    page_count = doc.page_count

    # 3) Auto chapter map
    auto_sections = build_sections_from_outline(doc)
    if not auto_sections:
        auto_sections = build_sections_by_heading_fallback(doc)

    # 4) Om allt misslyckas: fallback chunkar (som du har idag)
    sections = []
    if auto_sections:
        for idx, s in enumerate(auto_sections):
            sections.append({
                "manual_id": manual["id"],
                "section_key": s.get("section_key"),
                "title": s["title"],
                "page_start": s["page_start"],
                "page_end": s["page_end"],
                "sort_index": idx,
                "source": s.get("source", "auto"),
            })
    else:
        chunk_size = 20
        sort_index = 0
        for start in range(0, page_count, chunk_size):
            end = min(start + chunk_size - 1, page_count - 1)
            sections.append({
                "manual_id": manual["id"],
                "section_key": None,
                "title": f"Pages {start + 1}–{end + 1}",
                "page_start": start + 1,
                "page_end": end + 1,
                "sort_index": sort_index,
                "source": "chunk",
            })
            sort_index += 1

    if not sections:
        raise RuntimeError("Failed to create any manual sections")

    # 5. Spara sections i DB (ersätt tidigare map)
    sb.table("section_reviews").delete().eq("manual_id", manual["id"]).execute()
    sb.table("manual_sections").delete().eq("manual_id", manual["id"]).execute()

    # Insert nya sections och hämta tillbaka IDs
    ins = sb.table("manual_sections").insert(sections).execute()
    inserted_sections = ins.data or []

    if not inserted_sections:
        raise RuntimeError("Failed to insert manual_sections")

    # 6. Skapa initial progress (general context) – nu har vi riktiga section_id
    reviews = [{
        "manual_id": manual["id"],
        "section_id": s["id"],
        "context_type": "general",
        "context_id": None,
        "manual_version_hash": manual["version_hash"],
        "state": "not_started",
    } for s in inserted_sections]

    if reviews:
        sb.table("section_reviews").insert(reviews).execute()
    else:
        print("[handle_manual_ingest] No reviews to insert (unexpected).")

    # 7. Uppdatera manual status
    mapped_ok = sections and sections[0].get("source") != "chunk"
    sb.table("manuals").update({
        "status": "ready" if mapped_ok else "needs_map",
        "section_count": len(sections),
    }).eq("id", manual["id"]).execute()


    # 8. Markera job klart
    sb.table("jobs").update({
        "status": "done",
    }).eq("id", job_id).execute()


# ----------------------------
# Routes
# ----------------------------
@app.get("/health")
def health():
    return {"ok": True, "model": OPENAI_MODEL, "web_enrichment": WEB_ENRICHMENT, "whitelist": WHITELIST_DOMAINS}

@app.post("/extract-section-text")
def extract_section_text(payload: dict, req: Request):
    require_worker_secret(req)

    manual_path = payload.get("manual_path")
    page_start = payload.get("page_start")
    page_end = payload.get("page_end")

    if not manual_path or not page_start or not page_end:
        raise HTTPException(400, "manual_path, page_start, and page_end required")

    try:
        page_start_i = int(page_start)
        page_end_i = int(page_end)
    except Exception:
        raise HTTPException(400, "page_start/page_end must be integers")

    if page_start_i <= 0 or page_end_i <= 0:
        raise HTTPException(400, "page_start/page_end must be positive")

    pdf_bytes = download_from_supabase("manuals", manual_path)
    text = extract_pdf_text_range(pdf_bytes, page_start_i, page_end_i, max_chars=160_000)

    return {"ok": True, "text": text}


@app.post("/run-job")
def run_job(payload: dict, req: Request):
    require_worker_secret(req)

    job_id = payload.get("jobId")
    if not job_id:
        raise HTTPException(400, "jobId required")

    sb.table("jobs").update({"status": "running", "error_message": None}).eq("id", job_id).execute()

    try:
        job = sb.table("jobs").select("*").eq("id", job_id).single().execute().data
        if not job:
            raise RuntimeError("Job not found")

        # 🔹 NYTT: manual ingest-route
        if job.get("title") == "manual_ingest":
            handle_manual_ingest(job)
            return {"ok": True, "jobId": job_id, "type": "manual_ingest"}
        
        if job["title"] == "chapter_compliance":
            handle_chapter_compliance(job)
            return {"ok": True, "jobId": job_id, "type": "chapter_compliance"}

    
        # 🔹 BEFINTLIG LOGIK – ORÖRD
        manual_path = job.get("manual_path")
        easa_path = job.get("easa_path")
        checklist_path = job.get("checklist_path")

        reg_package = job.get("reg_package")
        reg_refs = job.get("reg_refs")
        reg_version = job.get("reg_version") or "latest"

        if not manual_path:
            raise RuntimeError("Job missing manual_path")

        use_reglib = bool(reg_package) and bool(reg_refs)

        # Download manual PDF (uploads – legacy/compliance mode)
        manual_bytes = download_from_supabase("uploads", manual_path)
        manual_text = extract_pdf_text(manual_bytes, max_pages=5000, max_chars=8_000_000)

        if use_reglib:
            reg_sets = resolve_reg_sets(reg_package, reg_refs, reg_version)

            reg_texts: List[str] = []
            checklist_texts: List[str] = []

            for rs in reg_sets:
                prefix = rs.get("storage_prefix") or ""
                reg_text_path = rs.get("reg_text_path") or "regulation.txt"
                checklist_json_path = rs.get("checklist_path") or "checklist.json"

                reg_txt = download_reglib_text(prefix, reg_text_path)
                chk_obj = download_reglib_json(prefix, checklist_json_path)

                reg_texts.append(reg_txt)
                checklist_texts.append(checklist_json_to_text(chk_obj))

            easa_text = "\n\n".join([t for t in reg_texts if t.strip()])
            checklist_text = "\n\n".join([t for t in checklist_texts if t.strip()])

            if not checklist_text.strip():
                raise RuntimeError("Resolved checklist is empty (check reglib checklist.json items)")
        else:
            if not easa_path or not checklist_path:
                raise RuntimeError("Job missing paths (manual_path/easa_path/checklist_path)")

            easa_bytes = download_from_supabase("uploads", easa_path)
            checklist_bytes = download_from_supabase("uploads", checklist_path)

            easa_text = extract_pdf_text(easa_bytes, max_pages=8000, max_chars=20_000_000)
            checklist_text = extract_pdf_text(checklist_bytes, max_pages=2000, max_chars=2_000_000)

        checklist_text = truncate(checklist_text, CHECKLIST_MAX_CHARS, "CHECKLIST")

        manual_items = map_extract("MANUAL", manual_text, chunk_size=MANUAL_CHUNK_SIZE)
        reg_items = map_extract("REGULATION", easa_text, chunk_size=EASA_CHUNK_SIZE)

        web_items: List[Dict[str, Any]] = fetch_update_signals(checklist_text)
        evidence = cap_and_dedupe_evidence(manual_items + reg_items + web_items)

        evidence_index: Dict[str, Any] = {}
        for idx, ev in enumerate(evidence, 1):
            eid = f"E{idx}"
            evidence_index[eid] = {
                "kind": ev.get("kind"),
                "snippet": ev.get("text"),
                "locator": ev.get("locator") or {"chunk_id": None, "page": None, "section": None},
            }

        title = job.get("title") or "EASA Compliance Review"
        short_summary, html_body, results = openai_reduce(title, checklist_text, evidence)

        report_json = {
            "meta": {
                "job_id": job_id,
                "title": title,
                "web_enrichment": WEB_ENRICHMENT,
                "whitelist": WHITELIST_DOMAINS,
                "reg_package": job.get("reg_package"),
                "reg_refs": job.get("reg_refs"),
                "reg_version": job.get("reg_version"),
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
            "results": results,
        }

        full_html = html_wrap(title, html_body)
        pdf_bytes = HTML(string=full_html).write_pdf()

        owner_id = job.get("owner_id")
        if not owner_id:
            raise RuntimeError("Job missing owner_id")

        report_path = f"u/{owner_id}/jobs/{job_id}/report.pdf"
        upload_to_supabase("reports", report_path, pdf_bytes, content_type="application/pdf")

        signed = sb.storage.from_("reports").create_signed_url(report_path, 60 * 60 * 24 * 7)
        report_url = _extract_signed_url(signed)

        sb.table("jobs").update({
            "status": "done",
            "report_path": report_path,
            "report_signed_url": report_url,
            "short_summary": short_summary,
            "report_json": report_json,
            "evidence_index": evidence_index
        }).eq("id", job_id).execute()

        return {"ok": True, "jobId": job_id, "report_path": report_path}

    except Exception as e:
        sb.table("jobs").update({
            "status": "error",
            "error_message": str(e)
        }).eq("id", job_id).execute()
        raise


def handle_chapter_compliance(job):
    job_id = job.get("id")
    if not job_id:
        raise RuntimeError("Job missing id")

    # NOTE: run_job() sätter redan status=running, men vi lämnar det som-is.
    try:
        # ---------
        # 1) Metadata
        # ---------
        reg_package = (job.get("reg_package") or "").strip().lower()
        reg_refs_raw = job.get("reg_refs")

        # reg_refs kan vara:
        #  - dict: {"page_start":..., "page_end":..., "section_id":..., "scopes":[{package,ref}], "org_types":[...]}
        #  - list: ["part-is", ...] (legacy)
        page_start = None
        page_end = None
        section_id = None
        scopes_raw: List[Any] = []
        org_types: List[str] = []

        if isinstance(reg_refs_raw, dict):
            page_start = reg_refs_raw.get("page_start")
            page_end = reg_refs_raw.get("page_end")
            section_id = reg_refs_raw.get("section_id")

            # stöd om scopes/refs råkar ligga i en nyckel i dict
            maybe_scopes = (
                reg_refs_raw.get("scopes")
                or reg_refs_raw.get("refs")
                or reg_refs_raw.get("items")
                or reg_refs_raw.get("reg_refs")
            )
            if isinstance(maybe_scopes, list):
                scopes_raw = maybe_scopes

            ot = reg_refs_raw.get("org_types") or reg_refs_raw.get("org_type") or []
            if isinstance(ot, list):
                org_types = [str(x).strip().lower() for x in ot if str(x).strip()]
            elif isinstance(ot, str):
                org_types = [ot.strip().lower()] if ot.strip() else []

        elif isinstance(reg_refs_raw, list):
            # legacy format: ["part-is", ...]
            scopes_raw = reg_refs_raw

        elif reg_refs_raw is None:
            scopes_raw = []
        else:
            # om någon råkar skicka en sträng
            s = str(reg_refs_raw).strip()
            scopes_raw = [s] if s else []

        manual_path = job.get("manual_path")
        owner_id = job.get("owner_id")

        if not manual_path:
            raise RuntimeError("Job missing manual_path")
        if not owner_id:
            raise RuntimeError("Job missing owner_id")

        # page_start/page_end kan komma som str -> normalisera till int (om de finns)
        page_start_i = None
        page_end_i = None
        if page_start is not None and page_end is not None:
            try:
                page_start_i = int(page_start)
                page_end_i = int(page_end)
            except Exception:
                raise RuntimeError("Invalid page_start/page_end in job.reg_refs")

            if page_start_i <= 0 or page_end_i <= 0 or page_end_i < page_start_i:
                raise RuntimeError("Invalid page range (page_start/page_end)")

        # Normalize scopes (preserve order)
        def _norm_scope(x: Any) -> Optional[Dict[str, Any]]:
            if isinstance(x, dict):
                pkg = (x.get("package") or reg_package or "").strip().lower()
                ref = (x.get("ref") or x.get("reference") or x.get("id") or "").strip().lower()
                ver = (x.get("version") or "").strip().lower()
            else:
                pkg = (reg_package or "").strip().lower()
                ref = (str(x) if x is not None else "").strip().lower()
                ver = ""
            if not pkg or not ref:
                return None
            return {"package": pkg, "ref": ref, "version": ver or "latest"}

        scopes: List[Dict[str, Any]] = []
        for s in scopes_raw:
            ns = _norm_scope(s)
            if ns:
                scopes.append(ns)

        if not scopes:
            raise RuntimeError("No compliance scopes provided (reg_refs.scopes or reg_refs list)")

        # Om du vill kräva page range (som innan), slå på detta:
        # if page_start_i is None or page_end_i is None:
        #     raise RuntimeError("Missing page_start/page_end (send in reg_refs dict)")


        # ---------
        # 2) Ladda PDF (FRÅN manuals-bucket)
        # ---------
        pdf_bytes = download_from_supabase("manuals", manual_path)

        # ---------
        # 3) Extrahera text endast från vald sida-intervall
        # ---------
        def _extract_pdf_text_range(pdf_bytes_local: bytes, start_page_1: int, end_page_1: int,
                                    max_chars: int = 1_500_000) -> str:
            doc = fitz.open(stream=pdf_bytes_local, filetype="pdf")
            parts = []
            total = 0

            # fitz är 0-indexed
            start_idx = max(0, start_page_1 - 1)
            end_idx = min(len(doc) - 1, end_page_1 - 1)

            for i in range(start_idx, end_idx + 1):
                txt = doc[i].get_text("text") or ""
                if not txt.strip():
                    continue

                if total + len(txt) > max_chars:
                    txt = txt[: max(0, max_chars - total)]
                parts.append(txt)
                total += len(txt)

                if total >= max_chars:
                    break

            doc.close()
            return "\n".join(parts)

        chapter_text = _extract_pdf_text_range(pdf_bytes, page_start_i, page_end_i)

        if not chapter_text.strip():
            raise RuntimeError("No text extracted from selected page range")

        # ---------
        # 4) Bygg evidence-items (kompakt)
        # ---------
        # Vi använder din chunk_text(s, chunk_size) som redan finns
        chunks = chunk_text(chapter_text, 12000)
        evidence = []
        for idx, ch in enumerate(chunks[:60], start=1):  # cap
            evidence.append({
                "id": f"E{idx}",
                "kind": "MANUAL",
                "text": ch,
                "locator": {
                    "page_start": page_start_i,
                    "page_end": page_end_i,
                    "section_id": section_id,
                }
            })

        # ---------
        # 5) OpenAI: skapa report-json (table + results) per scope
        # ---------
        def _resolve_reg_set(pkg: str, ref: str, version: str) -> Dict[str, Any]:
            if version and version != "latest":
                q = sb.table("reg_sets").select("*").eq("package", pkg).eq("ref", ref).eq("version", version).single()
            else:
                q = sb.table("reg_sets").select("*").eq("package", pkg).eq("ref", ref).eq("is_latest", True).single()
            res = q.execute()
            row = getattr(res, "data", None) if not isinstance(res, dict) else res.get("data")
            if not row:
                raise RuntimeError(f"Reg set not found: package={pkg} ref={ref} version={version or 'latest'}")
            return row

        html_sections: List[str] = []
        combined_results: List[Dict[str, Any]] = []
        summary_lines: List[str] = []

        for idx, sc in enumerate(scopes, start=1):
            pkg = sc["package"]
            ref = sc["ref"]
            ver = sc.get("version") or "latest"

            rs = _resolve_reg_set(pkg, ref, ver)
            prefix = rs.get("storage_prefix") or ""
            checklist_json_path = rs.get("checklist_path") or "checklist.json"

            chk_obj = download_reglib_json(prefix, checklist_json_path)
            checklist_text = checklist_json_to_text(chk_obj, org_types)
            if not checklist_text.strip():
                checklist_text = "N/A: No applicable checklist items for selected org types."

            scope_label = f"{pkg.upper()} / {ref.upper()}"
            title = f"Chapter compliance — {scope_label} (pages {page_start_i}-{page_end_i})"

            short_summary, html_body, results = openai_reduce(title, checklist_text, evidence)

            if short_summary:
                summary_lines.append(f"{scope_label}: {short_summary}")

            html_sections.append(
                f"<div class='section'>"
                f"<h2>{scope_label}</h2>"
                f"<div class='small'>Org types: {', '.join(org_types) if org_types else 'All'}</div>"
                f"{html_body}"
                f"</div>"
            )

            if isinstance(results, list):
                for r in results:
                    if isinstance(r, dict):
                        r.setdefault("regulation", scope_label)
                        r.setdefault("scope", scope_label)
                        combined_results.append(r)

        report_title = f"Chapter compliance — {len(scopes)} scopes (pages {page_start_i}-{page_end_i})"
        report_json = {
            "meta": {
                "job_id": job_id,
                "title": report_title,
                "reg_scopes": scopes,
                "org_types": org_types,
                "section_id": section_id,
                "page_start": page_start_i,
                "page_end": page_end_i,
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
            "results": combined_results,
        }

        # ---------
        # 6) Generera PDF report + upload (samma mönster som din befintliga pipeline)
        # ---------
        combined_html = "\n".join(html_sections)
        full_html = html_wrap(report_title, combined_html)
        pdf_report_bytes = HTML(string=full_html).write_pdf()

        report_path = f"u/{owner_id}/jobs/{job_id}/report.pdf"
        upload_to_supabase("reports", report_path, pdf_report_bytes, content_type="application/pdf")

        signed = sb.storage.from_("reports").create_signed_url(report_path, 60 * 60 * 24 * 7)
        report_url = _extract_signed_url(signed)

        # ---------
        # 7) Spara resultat till jobs
        # ---------
        sb.table("jobs").update({
            "status": "done",
            "report_path": report_path,
            "report_signed_url": report_url,
            "short_summary": " | ".join(summary_lines) if summary_lines else None,
            "report_json": report_json,
            # du kan välja att spara evidence_index senare; lämnar tomt nu
        }).eq("id", job_id).execute()

        return

    except Exception as e:
        sb.table("jobs").update({
            "status": "error",
            "error_message": str(e)
        }).eq("id", job_id).execute()
        raise
