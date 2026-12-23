"""Bank and holding logos: fetched server-side once, checked, cached in the DB, served from /api/.../logo.

The page never loads an image from anywhere but this server: the CSP img-src stays first-party (plus Plaid's
merchant/category hosts it already had). Every fetch is https only (redirects too), 5 s, at most 256 KB, and the
bytes must be a real image of an image content type (never SVG), at least 16 px, and not blank.

Banks (`institutions`): Plaid's free /institutions/get_by_id with optional metadata (logo, colour, url) first.
When it has no logo: the bank's own apple-touch-icon, else its largest <link rel=icon>, else /favicon.ico, from
the url Plaid gives. Otherwise the row keeps no logo and the page draws initials in the bank's primary colour; the
daily `finance sync` looks such a bank up again once a day (INSTITUTION_RETRY_DAYS, so a network blip at connect time
heals the next day), and a logo once found is kept. Alpaca's icon (alpaca.py) is retried on the same schedule.
Holdings (`security_logos`): financialmodelingprep.com/image-stock/<TICKER>.png for stocks, ETFs and funds.
A miss is remembered and retried after 30 days; network trouble is not a miss (the next run tries again).
"""

from __future__ import annotations

import base64
import binascii
import http.client
import logging
import os
import re
import sqlite3
import struct
import threading
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass
from datetime import date, timedelta
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import quote, urljoin, urlsplit

from .db import now
from .plaid import PlaidClient

log = logging.getLogger(__name__)

MAX_BYTES = 256 * 1024
TIMEOUT = 5.0
MIN_PX = 16
MAX_PX = 1024          # bigger than any logo; also bounds the blank check's work
MISS_RETRY_DAYS = 30
INSTITUTION_RETRY_DAYS = 1   # a bank (or Alpaca) drawn with initials: tried again by the next day's run, never sooner
MAX_ICON_TRIES = 4     # icon URLs tried per bank site, after its home page
USER_AGENT = "hermes-finance/0.1 (logo cache; one fetch per bank or ticker)"
FMP_URL = "https://financialmodelingprep.com/image-stock/{}.png"
# The vendors in the Add account chooser (owner decision 2026-11-15): their own site icon, fetched server-side and
# cached here, served at /api/institutions/<id>/logo. No logo file is committed; the page falls back to initials.
VENDOR_LOGOS = {
    "ins_hf_simplefin": ("SimpleFIN", "https://www.simplefin.org/", "HERMES_SIMPLEFIN"),
    "ins_hf_plaid": ("Plaid", "https://plaid.com/", "HERMES_PLAID"),
    "ins_hf_enablebanking": ("Enable Banking", "https://enablebanking.com/", "HERMES_ENABLEBANKING"),
}
# European banks (Enable Banking's directory). Their logos come from one place only, resized there: most are a symbol
# beside a word, and square_logo keeps the symbol, so they are asked for wide enough to leave it sharp.
BRANDS = ("enablebanking.com", "/brands/")
BRAND_RESIZE = "-/format/png/-/resize/416x/"
BANK_PREFIX = "ins_eb_"
WIDE = 1.6             # wider than this can't be read in a round icon: only its symbol is kept (square_logo)
MAX_CUT_PX = 416 * 416  # the largest picture square_logo takes apart
_VENDOR_LOCK = threading.Lock()
_VENDOR_RUNNING: set[str] = set()
INSTITUTION_ID = re.compile(r"ins_[A-Za-z0-9_]{1,40}")
TICKER = re.compile(r"[A-Z0-9][A-Z0-9.\-]{0,11}")
COLOR = re.compile(r"#[0-9a-fA-F]{6}")
LOGO_TYPES = {"equity", "etf", "mutual fund"}   # Plaid security.type values that have a company/fund logo
# content type -> the magic bytes its data must start with
MAGIC = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/webp": (b"RIFF",),
    "image/x-icon": (b"\x00\x00\x01\x00",),
}
ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg", "image/vnd.microsoft.icon": "image/x-icon",
           "image/ico": "image/x-icon", "image/icon": "image/x-icon", "image/x-ico": "image/x-icon"}


class LogoError(Exception):
    """A definite no: not https, too big, not an image, blank, a 404..."""


class FetchError(LogoError):
    """The network itself failed (timeout, DNS, refused connection): worth trying again later."""


@dataclass
class Response:
    status: int
    content_type: str
    body: bytes
    url: str


Fetch = Callable[[str], Response]


# --- fetching -----------------------------------------------------------------------------------------

def _https(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url.strip())
        parts.port  # noqa: B018 - ValueError on a malformed port
    except ValueError:
        return False
    return (parts.scheme == "https" and bool(parts.hostname) and parts.username is None
            and parts.password is None)


def _is_brand(url: Any) -> bool:
    """Is this an address in Enable Banking's bank logo folder, and nothing cleverer?"""
    if not _https(url) or not url.isascii() or re.search(r"[\s\\?#]|%2e|%2f|%5c|/\.\.?(/|$)", url, re.I):
        return False
    parts = urlsplit(url)
    return parts.netloc.lower() == BRANDS[0] and parts.path.startswith(BRANDS[1]) and len(url) <= 500


class HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 4

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _https(newurl):
            raise LogoError(f"refused a redirect off https ({str(newurl)[:80]})")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class BrandRedirect(HttpsOnlyRedirect):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_brand(newurl):
            raise LogoError("refused a redirect off the bank logo folder")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(HttpsOnlyRedirect)
_BRAND_OPENER = urllib.request.build_opener(BrandRedirect)


def _open(req: urllib.request.Request, timeout: float):
    """The one place that touches the network."""
    return (_BRAND_OPENER if _is_brand(req.full_url) else _OPENER).open(req, timeout=timeout)


def http_get(url: str, timeout: float = TIMEOUT, max_bytes: int = MAX_BYTES) -> Response:
    """GET an https URL (redirects must stay on https). An image over `max_bytes` is an error; an HTML page is cut
    off there instead (only its <head> matters). An HTTP error status comes back as a Response."""
    if not _https(url):
        raise LogoError(f"https only: {str(url)[:80]!r}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "image/png,image/*;q=0.9,text/html;q=0.5"})
    try:
        resp = _open(req, timeout)
    except urllib.error.HTTPError as e:
        ctype = e.headers.get("Content-Type", "") if e.headers else ""
        e.close()
        return Response(e.code, ctype, b"", url)
    except LogoError:
        raise
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise FetchError(f"{urlsplit(url).hostname}: {type(e).__name__}") from None
    with resp:
        final = resp.geturl() or url
        if not _https(final):
            raise LogoError("ended up off https")
        ctype = resp.headers.get("Content-Type", "")
        page = "html" in ctype.lower()
        length = (resp.headers.get("Content-Length") or "").strip()
        if not page and length.isdigit() and int(length) > max_bytes:
            raise LogoError(f"over {max_bytes // 1024} KB")
        try:
            body = resp.read(max_bytes + 1)
        except (http.client.HTTPException, OSError) as e:
            raise FetchError(f"{urlsplit(url).hostname}: {type(e).__name__}") from None
        if len(body) > max_bytes:
            if not page:
                raise LogoError(f"over {max_bytes // 1024} KB")
            body = body[:max_bytes]
        return Response(getattr(resp, "status", 200), ctype, body, final)


# --- image checks -------------------------------------------------------------------------------------

def sniff(body: bytes) -> str | None:
    """The image type the bytes really are (PNG, JPEG, GIF, WebP, ICO), or None."""
    for ctype, magics in MAGIC.items():
        if any(body.startswith(m) for m in magics):
            if ctype == "image/webp" and body[8:12] != b"WEBP":
                continue
            return ctype
    return None


def _png_size(body: bytes) -> tuple[int, int]:
    if len(body) < 33 or body[12:16] != b"IHDR":
        raise LogoError("not a readable PNG")
    return struct.unpack(">II", body[16:24])


def _jpeg_size(body: bytes) -> tuple[int, int]:
    i = 2
    while i + 9 < len(body):
        if body[i] != 0xFF:
            raise LogoError("not a readable JPEG")
        marker = body[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg = struct.unpack(">H", body[i + 2:i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", body[i + 5:i + 9])
            return w, h
        i += 2 + seg
    raise LogoError("not a readable JPEG")


def _webp_size(body: bytes) -> tuple[int, int]:
    kind = body[12:16]
    if kind == b"VP8X" and len(body) >= 30:
        return 1 + int.from_bytes(body[24:27], "little"), 1 + int.from_bytes(body[27:30], "little")
    if kind == b"VP8L" and len(body) >= 25:
        b = int.from_bytes(body[21:25], "little")
        return 1 + (b & 0x3FFF), 1 + ((b >> 14) & 0x3FFF)
    if kind == b"VP8 " and len(body) >= 30:
        return int.from_bytes(body[26:28], "little") & 0x3FFF, int.from_bytes(body[28:30], "little") & 0x3FFF
    raise LogoError("not a readable WebP")


def _ico_entries(body: bytes) -> list[tuple[int, int, bytes]]:
    """(width, height, image bytes) for each image in an .ico."""
    if len(body) < 6:
        raise LogoError("not a readable ICO")
    n = struct.unpack("<H", body[4:6])[0]
    if not 0 < n <= 64 or len(body) < 6 + 16 * n:
        raise LogoError("not a readable ICO")
    out = []
    for k in range(n):
        w, h, _, _, _, _, size, offset = struct.unpack("<BBBBHHII", body[6 + 16 * k:22 + 16 * k])
        data = body[offset:offset + size]
        if len(data) != size or not size:
            raise LogoError("not a readable ICO")
        out.append((w or 256, h or 256, data))
    return out


def image_size(kind: str, body: bytes) -> tuple[int, int]:
    if kind == "image/png":
        return _png_size(body)
    if kind == "image/jpeg":
        return _jpeg_size(body)
    if kind == "image/gif":
        if len(body) < 10:
            raise LogoError("not a readable GIF")
        return struct.unpack("<HH", body[6:10])
    if kind == "image/webp":
        return _webp_size(body)
    w, h, _ = max(_ico_entries(body), key=lambda e: e[0] * e[1])
    return w, h


def _png_open(body: bytes):
    """(width, height, depth, colour type, bytes per pixel, palette, its alphas, the rows unfiltered one by one), or None
    for a PNG this reader can't decode (interlaced, 16-bit). LogoError when this image itself is over MAX_PX: an .ico can
    claim another size for it, and a second IHDR could too, so the header has to be first and the only one."""
    pos, idat, head, palette, alphas = 8, [], None, None, b""
    while pos + 8 <= len(body):
        n = struct.unpack(">I", body[pos:pos + 4])[0]
        kind, data = body[pos + 4:pos + 8], body[pos + 8:pos + 8 + n]
        if (kind == b"IHDR") != (pos == 8) or (pos == 8 and len(data) != 13):
            raise LogoError("not a readable PNG")
        pos += 12 + n
        if kind == b"IHDR":
            head = struct.unpack(">IIBBBBB", data)
            if not min(head[:2]):
                raise LogoError("not a readable PNG")
            if max(head[:2]) > MAX_PX:
                raise LogoError(f"too large for a logo ({head[0]}x{head[1]})")
        elif kind == b"PLTE":
            palette = data
        elif kind == b"tRNS":
            alphas = data
        elif kind == b"IDAT":
            idat.append(data)
        elif kind == b"IEND":
            break
    if not head or not idat:
        raise LogoError("not a readable PNG")
    width, height, depth, ctype, _, _, interlace = head
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype)
    if channels is None or interlace or depth not in (1, 2, 4, 8):
        return None
    bits = depth * channels
    stride = (width * bits + 7) // 8
    bpp = max(1, bits // 8)
    try:
        raw = zlib.decompressobj().decompress(b"".join(idat), height * (stride + 1) + 1)
    except zlib.error:
        raise LogoError("not a readable PNG") from None
    if len(raw) < height * (stride + 1):
        raise LogoError("not a readable PNG")
    return width, height, depth, ctype, bpp, palette, alphas, _png_rows(raw, height, stride, bpp)


def _png_rows(raw: bytes, height: int, stride: int, bpp: int):
    prev = bytearray(stride)
    for y in range(height):
        f = raw[y * (stride + 1)]
        line = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        if f:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                if f == 1:
                    line[i] = (line[i] + a) & 255
                elif f == 2:
                    line[i] = (line[i] + b) & 255
                elif f == 3:
                    line[i] = (line[i] + ((a + b) >> 1)) & 255
                elif f == 4:
                    c = prev[i - bpp] if i >= bpp else 0
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        yield line
        prev = line


def png_blank(body: bytes) -> bool:
    """True when every pixel is the same colour (or fully transparent). Images this checker can't decode count as not
    blank."""
    png = _png_open(body)
    if png is None:
        return False
    _, _, depth, ctype, bpp, palette, alphas, lines = png
    seen = set()
    for line in lines:
        if depth < 8:  # several pixels per byte: every byte (but the padded last one) the same, one value in it
            mask = (1 << depth) - 1
            for v in set(line[:-1]) or {line[-1]}:
                seen.add(v)
                if len({(v >> sh) & mask for sh in range(0, 8, depth)}) > 1:
                    return False
        elif ctype in (4, 6):
            for i in range(0, len(line), bpp):
                px = bytes(line[i:i + bpp])
                seen.add(b"T" if px[-1] == 0 else px)
        elif ctype == 3 and palette:
            # one ink on a clear ground is one colour with two alphas (SEB's logo), and that isn't blank
            seen.update(b"T" if alphas[v:v + 1] == b"\0" else palette[3 * v:3 * v + 3] for v in set(line))
        else:
            for i in range(0, len(line), bpp):
                seen.add(bytes(line[i:i + bpp]))
        if len(seen) > 1:
            return False
    return True


def _bounds(points) -> tuple[int, int, int, int]:
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs) + 1, max(ys) + 1


def _joined(ink: list[list[bool]], x: int) -> set[tuple[int, int]]:
    """Every inked (x, y) that touches the ink in column x: one letter, also where the next one reaches over it."""
    todo = [(x, y) for y, row in enumerate(ink) if row[x]]
    seen = set(todo)
    while todo:
        x, y = todo.pop()
        for at in ((x + dx, y + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)):
            if at not in seen and 0 <= at[1] < len(ink) and 0 <= at[0] < len(ink[0]) and ink[at[1]][at[0]]:
                seen.add(at)
                todo.append(at)
    return seen


def _mark(ink: list[list[bool]]) -> set[tuple[int, int]]:
    """The inked (x, y) of a wide logo's symbol: the piece at either end that stands apart from the word. A logo that is
    only a word gives its first letter. Empty: nothing here fits a round icon."""
    height = len(ink)
    runs, start = [], None      # the stretches of columns that hold ink
    for x, on in enumerate([any(col) for col in zip(*ink)] + [False]):
        if on and start is None:
            start = x
        elif not on and start is not None:
            runs.append((start, x))
            start = None
    if not runs:
        return set()
    gaps = [b[0] - a[1] for a, b in zip(runs, runs[1:])]

    def piece(first: int, last: int) -> set[tuple[int, int]]:
        return {(x, y) for y, row in enumerate(ink) for x in range(runs[first][0], runs[last][1]) if row[x]}

    def fits(points: set[tuple[int, int]], low: float, tall: float) -> bool:
        x0, y0, x1, y1 = _bounds(points)
        return low <= (x1 - x0) / (y1 - y0) <= WIDE and y1 - y0 >= tall * height

    found = []
    for i, gap in enumerate(gaps):      # a symbol stands further from the word than the word's letters from each other
        for first, last, rest in ((0, i, gaps[i + 1:]), (i + 1, len(runs) - 1, gaps[:i])):
            usual = max(1, sorted(rest)[len(rest) // 2]) if rest else 1
            if (gap >= .12 * height and (gap >= 1.8 * usual or gap >= 1.25 * max(rest))
                    and runs[last][1] - runs[first][0] <= WIDE * height and fits(points := piece(first, last), .6, .85)):
                found.append((gap / usual, -i, points))
    if found:
        return max(found, key=lambda f: f[:2])[2]
    for letter in (piece(0, 0), _joined(ink, runs[0][0])):
        if fits(letter, .3, .5):
            return letter
    return set()


def square_logo(body: bytes) -> bytes:
    """A European bank's logo as every bank's round icon needs it. Most are a symbol beside a word, too wide to read in a
    circle: those become the symbol alone. LogoError when there's nothing to cut out: the page then draws initials."""
    kind = sniff(body) or ""
    width, height = image_size(kind, body)
    if width <= WIDE * height:
        return body
    png = _png_open(body) if kind == "image/png" and width * height <= MAX_CUT_PX else None
    if png is None or png[2] != 8 or png[3] not in (2, 3, 6):
        raise LogoError(f"too wide for a round icon ({width}x{height})")
    _, _, _, ctype, _, palette, alphas, lines = png
    if ctype == 6:
        rows = [bytes(line) for line in lines]
    elif ctype == 2:
        rows = [b"".join(bytes(line[i:i + 3]) + b"\xff" for i in range(0, len(line), 3)) for line in lines]
    else:
        table = [(palette or b"")[3 * v:3 * v + 3] + (alphas[v:v + 1] or b"\xff") for v in range(256)]
        table = [px if len(px) == 4 else bytes(4) for px in table]
        rows = [b"".join(map(table.__getitem__, line)) for line in lines]
    ink = [[row[i + 3] > 40 and min(row[i:i + 3]) < 236 for i in range(0, 4 * width, 4)] for row in rows]
    mark = _mark(ink)
    if not mark:
        raise LogoError(f"too wide for a round icon ({width}x{height})")
    x0, y0, x1, y1 = _bounds(mark)
    raw = b"".join(b"\0" + b"".join(bytes(4) if ink[y][x] and (x, y) not in mark else rows[y][4 * x:4 * x + 4]
                                    for x in range(x0, x1)) for y in range(y0, y1))
    cut = _png(x1 - x0, y1 - y0, raw)
    check_image("image/png", cut)          # a sliver or a plain block is no logo either
    return cut


def _png(width: int, height: int, raw: bytes) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (MAGIC["image/png"][0] + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def check_image(content_type: str, body: bytes) -> str:
    """The real image type of `body` when it's a usable logo, else LogoError. The content type must be an image
    type and the bytes must really be an image (the sniffed type wins: favicons are often served mislabelled)."""
    declared = (content_type or "").split(";")[0].strip().lower()
    declared = ALIASES.get(declared, declared)
    if declared not in MAGIC:
        raise LogoError(f"not an image type ({declared or 'none'})")
    if len(body) > MAX_BYTES:
        raise LogoError(f"over {MAX_BYTES // 1024} KB")
    kind = sniff(body)
    if kind is None:
        raise LogoError("not an image")
    try:
        w, h = image_size(kind, body)
    except (struct.error, IndexError):
        raise LogoError("not a readable image") from None
    if min(w, h) < MIN_PX:
        raise LogoError(f"too small ({w}x{h})")
    if max(w, h) > MAX_PX:
        raise LogoError(f"too large for a logo ({w}x{h})")
    png = best_png(kind, body)
    if png is not None and png_blank(png):
        raise LogoError("blank")
    return kind


def best_png(kind: str, body: bytes) -> bytes | None:
    """The PNG to keep: the image itself, or the largest PNG inside an .ico (None when there isn't one)."""
    if kind == "image/png":
        return body
    if kind == "image/x-icon":
        pngs = [e for e in _ico_entries(body) if e[2].startswith(MAGIC["image/png"][0])]
        if pngs:
            return max(pngs, key=lambda e: e[0] * e[1])[2]
    return None


def usable(content_type: str, body: bytes) -> bytes:
    """check_image, then the bytes to store (an .ico's PNG when it has one)."""
    kind = check_image(content_type, body)
    return best_png(kind, body) or body


def retry_due(fetched_at: str | None, days: int, today: date) -> bool:
    """Is a cached miss (last tried at `fetched_at`) due another try? By date, so a daily run always gets its retry
    and a run later the same day never does; no try yet is due."""
    return (fetched_at or "")[:10] <= (today - timedelta(days=days)).isoformat()


def utc_today() -> date:
    """Today in UTC: the calendar `fetched_at` (db.now) is written in."""
    return date.fromisoformat(now()[:10])


def fetch_image(fetch: Fetch, url: str) -> bytes:
    r = fetch(url)
    if r.status != 200:
        raise LogoError(f"HTTP {r.status}")
    return usable(r.content_type, r.body)


# --- bank sites ---------------------------------------------------------------------------------------

class _IconLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[set[str], str, str, str]] = []

    def handle_starttag(self, tag, attrs):
        if tag != "link":
            return
        a = {k.lower(): (v or "").strip() for k, v in attrs}
        rels = set(a.get("rel", "").lower().split())
        if rels & {"icon", "apple-touch-icon", "apple-touch-icon-precomposed"} and a.get("href"):
            self.links.append((rels, a["href"], a.get("sizes", "").lower(), a.get("type", "").lower()))


def _side(sizes: str, default: int) -> int:
    found = [int(w) for w, h in re.findall(r"(\d+)x(\d+)", sizes)]
    return max(found) if found else default


def icon_candidates(page_url: str, text: str) -> list[str]:
    """Icon URLs to try, best first: apple-touch-icon(s), then <link rel=icon> by size, then /favicon.ico."""
    parser = _IconLinks()
    try:
        parser.feed(text)
    except Exception:  # a broken page just yields fewer links
        pass
    touch, icons = [], []
    for rels, href, sizes, typ in parser.links:
        if "svg" in typ or href.lower().split("?")[0].endswith(".svg"):
            continue
        if rels & {"apple-touch-icon", "apple-touch-icon-precomposed"}:
            touch.append((_side(sizes, 180), href))
        else:
            icons.append((_side(sizes, 16), href))
    ordered = [h for _, h in sorted(touch, key=lambda t: -t[0])] + [h for _, h in sorted(icons, key=lambda t: -t[0])]
    out = []
    for href in ordered + ["/favicon.ico"]:
        url = urljoin(page_url, href)
        if _https(url) and url not in out:
            out.append(url)
    return out


def site_icon(fetch: Fetch, site_url: str) -> bytes:
    """The bank's own icon, from its home page's <link> tags or /favicon.ico. LogoError when none is usable."""
    base = site_url.strip()
    if base.lower().startswith("http://"):
        base = "https://" + base[7:]
    if not _https(base):
        raise LogoError("no https site")
    text = ""
    try:
        page = fetch(base)
        if page.status == 200 and "html" in page.content_type.lower():
            text = page.body.decode("utf-8", "replace")
            base = page.url or base
    except FetchError:
        pass  # still try /favicon.ico
    last = LogoError("no icon")
    for url in icon_candidates(base, text)[:MAX_ICON_TRIES]:
        try:
            return fetch_image(fetch, url)
        except LogoError as e:
            last = e
    raise LogoError(f"no usable icon ({last})")


# --- institutions -------------------------------------------------------------------------------------

def refresh_institution(conn: sqlite3.Connection, client: PlaidClient, institution_id: str,
                        fetch: Fetch | None = None) -> dict[str, Any]:
    """Look one bank up (free; never creates an Item), pick its logo, and store the row. Plaid errors propagate."""
    fetch = fetch or http_get
    inst = client.institutions_get_by_id(institution_id).get("institution") or {}
    name = inst.get("name") if isinstance(inst.get("name"), str) else None
    color = inst.get("primary_color") if isinstance(inst.get("primary_color"), str) and \
        COLOR.fullmatch(inst["primary_color"]) else None
    url = inst.get("url") if isinstance(inst.get("url"), str) else None
    logo, source, note = None, "none", ""
    if inst.get("logo"):
        try:
            logo = usable("image/png", base64.b64decode(inst["logo"], validate=True))   # documented: a base64 PNG
            source = "plaid"
        except (binascii.Error, ValueError, LogoError) as e:
            note = f"Plaid's logo is unusable ({e})"
    if logo is None and url:
        try:
            logo, source = site_icon(fetch, url), "site"
        except LogoError as e:
            note = f"{note + '; ' if note else ''}site icon: {e}"
    with conn:
        conn.execute(
            """INSERT INTO institutions (institution_id, name, logo_png, logo_source, primary_color, url, fetched_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(institution_id) DO UPDATE SET name=excluded.name, logo_png=excluded.logo_png,
                   logo_source=excluded.logo_source, primary_color=excluded.primary_color, url=excluded.url,
                   fetched_at=excluded.fetched_at""",
            (institution_id, name, logo, source, color, url, now()))
    return {"institution_id": institution_id, "name": name, "source": source, "color": color, "note": note,
            "error": None}


def refresh_institutions(conn: sqlite3.Connection, client: PlaidClient, fetch: Fetch | None = None,
                         missing_only: bool = False) -> list[dict]:
    """Every connected bank, once. A failure for one bank is reported and leaves its old row alone.
    missing_only (the daily `finance sync`): only the banks with no logo stored (or no row: the lookup failed when it was
    connected) whose last try is INSTITUTION_RETRY_DAYS old; a failed lookup then still counts as that day's try."""
    rows = conn.execute(
        """SELECT i.institution_id, MIN(i.created_at) AS first, n.logo_png IS NOT NULL AS has_logo, n.fetched_at
           FROM items i LEFT JOIN institutions n USING (institution_id)
           WHERE i.removed_at IS NULL AND i.provider = 'plaid' AND i.institution_id IS NOT NULL GROUP BY i.institution_id ORDER BY first""")
    today = utc_today()
    ids = [r["institution_id"] for r in rows
           if not missing_only or (not r["has_logo"] and retry_due(r["fetched_at"], INSTITUTION_RETRY_DAYS, today))]
    out = []
    for iid in ids:
        try:
            out.append(refresh_institution(conn, client, iid, fetch))
        except Exception as e:  # PlaidError, a DB hiccup: the next bank still gets its turn
            log.warning("institution lookup failed for %s: %s", iid, e)
            if missing_only:  # (the row has no logo: only its try date moves)
                with conn:
                    conn.execute("INSERT INTO institutions (institution_id, logo_source, fetched_at) VALUES (?, 'none', ?) "
                                 "ON CONFLICT(institution_id) DO UPDATE SET fetched_at=excluded.fetched_at", (iid, now()))
            out.append({"institution_id": iid, "name": None, "source": None, "color": None, "note": "",
                        "error": f"{type(e).__name__}: {e}"})
    return out


def institutions_payload(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """What the page needs to draw each bank: a logo exists (and its version for the URL) or a colour."""
    return [{"institution_id": r["institution_id"], "name": r["name"], "logo": r["has_logo"] == 1,
             "source": r["logo_source"], "v": re.sub(r"\D", "", r["fetched_at"] or "")[:14] or "0",
             "color": r["primary_color"] if isinstance(r["primary_color"], str) and COLOR.fullmatch(r["primary_color"])
             else None}
            for r in conn.execute("SELECT institution_id, name, logo_png IS NOT NULL AS has_logo, logo_source, "
                                  "primary_color, fetched_at FROM institutions ORDER BY institution_id")]


def institution_logo(conn: sqlite3.Connection, institution_id: str) -> tuple[str, bytes] | None:
    if not INSTITUTION_ID.fullmatch(institution_id or ""):
        return None
    r = conn.execute("SELECT logo_png FROM institutions WHERE institution_id = ? AND logo_png IS NOT NULL",
                     (institution_id,)).fetchone()
    kind = sniff(r[0]) if r else None
    return (kind, r[0]) if kind else None


# --- European banks -------------------------------------------------------------------------------------

def brand_url(url: Any) -> str | None:
    """The small version of a bank's logo address from the directory, or None for any other address. The finished address
    is the one that is checked, so _open always takes the opener that stays in the bank logo folder."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    if re.search(r"[?#\\\x00-\x1f]", url):      # quote() would turn these into a harmless-looking path
        return None
    url = quote(url, safe=":/%-._~!$&'()*+,;=@")
    small = url.rstrip("/") + "/" + BRAND_RESIZE
    return small if _is_brand(url) and "/-/" not in url and _is_brand(small) else None


def bank_logo(url: Any, fetch: Fetch | None = None) -> bytes:
    """One European bank's logo, ready for the round icon. LogoError: another host, no usable image, or Enable Banking is
    switched off."""
    small = brand_url(url)
    if small is None:
        raise LogoError("not in the bank logo folder")
    if _vendor_off("HERMES_ENABLEBANKING"):
        raise LogoError("Enable Banking is off")
    r = (fetch or http_get)(small)
    if not _is_brand(r.url):
        raise LogoError("ended up outside the bank logo folder")
    if r.status != 200:
        raise LogoError(f"HTTP {r.status}")
    return square_logo(usable(r.content_type, r.body))


def save_bank_logo(conn: sqlite3.Connection, institution_id: str, name: str, url: Any, body: bytes | None) -> None:
    """Keep a connected bank's logo. With none, the row remembers its address for the next day's try, and a logo stored
    before stays."""
    with conn:
        conn.execute(
            """INSERT INTO institutions (institution_id, name, logo_png, logo_source, primary_color, url, fetched_at)
               VALUES (?,?,?,?,NULL,?,?)
               ON CONFLICT(institution_id) DO UPDATE SET name=excluded.name, url=COALESCE(excluded.url, url),
                   logo_png=COALESCE(excluded.logo_png, logo_png), fetched_at=excluded.fetched_at,
                   logo_source=CASE WHEN excluded.logo_png IS NULL THEN logo_source ELSE excluded.logo_source END""",
            (institution_id, name, body, "site" if body else "none", url if brand_url(url) else None, now()))


def retry_bank_logos(conn: sqlite3.Connection, fetch: Fetch | None = None, today: date | None = None) -> None:
    """The daily sync's second try for a connected European bank that is still drawn with initials."""
    if _vendor_off("HERMES_ENABLEBANKING"):
        return
    today = today or utc_today()
    for r in conn.execute("""SELECT DISTINCT n.institution_id, n.name, n.url, n.fetched_at FROM institutions n
                             JOIN items i USING (institution_id) WHERE i.provider = 'enablebanking'
                             AND i.removed_at IS NULL AND n.logo_png IS NULL AND n.url IS NOT NULL""").fetchall():
        if retry_due(r["fetched_at"], INSTITUTION_RETRY_DAYS, today):
            try:
                body = bank_logo(r["url"], fetch)
            except LogoError as e:
                log.info("no logo for %s: %s", r["institution_id"], e)
                body = None
            save_bank_logo(conn, r["institution_id"], r["name"], r["url"], body)


# --- the chooser's vendors -----------------------------------------------------------------------------

def _vendor_off(switch: str) -> bool:
    return (os.environ.get(switch) or "").strip().lower() == "off"


def refresh_vendor_logo(conn: sqlite3.Connection, institution_id: str, fetch: Fetch | None = None) -> dict[str, Any]:
    """One vendor's own site icon (logos.site_icon: a real image, never SVG), stored like a bank's row."""
    if institution_id not in VENDOR_LOGOS:
        raise LogoError(f"not a vendor logo row: {institution_id}")
    name, site, switch = VENDOR_LOGOS[institution_id]
    if _vendor_off(switch):
        return {"institution_id": institution_id, "name": name, "source": None, "skipped": "off", "error": None}
    png, source, note = None, "none", ""
    try:
        png, source = site_icon(fetch or http_get, site), "site"
    except LogoError as e:
        note = str(e)
    with conn:
        conn.execute(
            """INSERT INTO institutions (institution_id, name, logo_png, logo_source, primary_color, url, fetched_at)
               VALUES (?,?,?,?,NULL,?,?)
               ON CONFLICT(institution_id) DO UPDATE SET name=excluded.name, logo_png=excluded.logo_png,
                   logo_source=excluded.logo_source, url=excluded.url, fetched_at=excluded.fetched_at""",
            (institution_id, name, png, source, site, now()))
    return {"institution_id": institution_id, "name": name, "source": source, "skipped": None, "error": note or None}


def _vendor_due(conn: sqlite3.Connection, institution_id: str, today: date) -> bool:
    row = conn.execute("SELECT logo_png IS NOT NULL, fetched_at FROM institutions WHERE institution_id = ?",
                       (institution_id,)).fetchone()
    return not row or (not row[0] and retry_due(row[1], INSTITUTION_RETRY_DAYS, today))


def _vendor_worker(db_path, ids: list[str]) -> None:
    conn = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=10)
        for iid in ids:
            try:
                refresh_vendor_logo(conn, iid)
            except Exception as e:   # one fetch never breaks the other, and nothing reaches a request
                log.info("vendor logo failed for %s: %s", iid, e)
            finally:
                with _VENDOR_LOCK:
                    _VENDOR_RUNNING.discard(iid)
    except Exception:
        log.exception("vendor logo fetch failed")
    finally:
        if conn is not None:
            conn.close()


def ensure_vendor_logos(conn: sqlite3.Connection, fetch: Fetch | None = None, today: date | None = None,
                        background: bool = False, db_path=None, force: bool = False) -> list[dict[str, Any]]:
    """Make sure every chooser logo has a cache row. Missing (or a miss at least a day old) is fetched; with
    `background`, a daemon thread does it on its own connection so a page request never waits on a site. The switches
    are the same ones their provider uses (VENDOR_LOGOS names them; =off): a test never touches a vendor."""
    today = today or utc_today()
    todo = [iid for iid in VENDOR_LOGOS
            if not _vendor_off(VENDOR_LOGOS[iid][2]) and (force or _vendor_due(conn, iid, today))]
    if not todo:
        return []
    if background and db_path is not None:
        scheduled = []
        with _VENDOR_LOCK:
            for iid in todo:
                if iid not in _VENDOR_RUNNING:
                    _VENDOR_RUNNING.add(iid)
                    scheduled.append(iid)
        if scheduled:
            threading.Thread(target=_vendor_worker, args=(db_path, scheduled), daemon=True,
                             name="vendor-logos").start()
        return [{"institution_id": iid, "scheduled": True} for iid in scheduled]
    return [refresh_vendor_logo(conn, iid, fetch) for iid in todo]


# --- holdings -----------------------------------------------------------------------------------------

def logo_ticker(ticker: str | None, security_type: str | None) -> str | None:
    """The ticker to look up, or None: cash, crypto, unknown types and odd or empty tickers get letters."""
    if not ticker or (security_type or "").strip().lower() not in LOGO_TYPES:
        return None
    t = ticker.strip().upper()
    return t if TICKER.fullmatch(t) else None


def refresh_security_logos(conn: sqlite3.Connection, fetch: Fetch | None = None, today: date | None = None,
                           force: bool = False) -> dict[str, Any]:
    """Fetch the logo of each held stock/ETF/fund not cached yet (or whose miss is 30+ days old; all with force)."""
    fetch = fetch or http_get
    stamp = now() if today is None else f"{today.isoformat()}T00:00:00Z"
    today = today or date.today()
    cached = {r["ticker"]: r for r in conn.execute("SELECT ticker, png IS NOT NULL AS hit, fetched_at FROM security_logos")}
    tickers = sorted({t for t in (logo_ticker(r[0], r[1]) for r in
                                  conn.execute("SELECT ticker_symbol, security_type FROM holdings")) if t})
    out: dict[str, Any] = {"found": [], "missed": [], "cached": [], "error": None}
    for t in tickers:
        c = cached.get(t)
        if c is not None and not force and (c["hit"] or not retry_due(c["fetched_at"], MISS_RETRY_DAYS, today)):
            out["cached"].append(t)
            continue
        try:
            png, source = fetch_image(fetch, FMP_URL.format(t)), "fmp"
        except FetchError as e:  # the network, not the answer: nothing recorded, the next run tries again
            out["error"] = str(e)
            break
        except LogoError as e:
            png, source = None, "none"
            log.info("no logo for %s: %s", t, e)
        with conn:
            conn.execute("INSERT INTO security_logos (ticker, png, source, fetched_at) VALUES (?,?,?,?) "
                         "ON CONFLICT(ticker) DO UPDATE SET png=excluded.png, source=excluded.source, "
                         "fetched_at=excluded.fetched_at", (t, png, source, stamp))
        out["found" if png else "missed"].append(t)
    return out


def security_logo(conn: sqlite3.Connection, ticker: str) -> tuple[str, bytes] | None:
    if not TICKER.fullmatch(ticker or ""):
        return None
    r = conn.execute("SELECT png FROM security_logos WHERE ticker = ? AND png IS NOT NULL", (ticker,)).fetchone()
    kind = sniff(r[0]) if r else None
    return (kind, r[0]) if kind else None
