"""Вложения: текст для модели, картинки, сохранение на диск, файлы для исходящих.

Текст вложений — такой же недоверенный ввод, как тело письма, и в документах его тоже прячут:
в DOCX — скрытые прогоны (w:vanish), белый или микроскопический шрифт; в XLSX — скрытые листы,
строки и столбцы; в PPTX — скрытые фигуры и слайды; в PDF — невидимый режим отрисовки (Tr 3) не
поверх скана, белый текст не на тёмном фоне, крошечный шрифт и текст за пределами страницы. Всё это
вырезается и учитывается в hidden_chars. Фильтр — лучшее усилие, а не граница безопасности: текст на
картинке он не видит вовсе. Границу держат ограничения на действия (подтверждение отправки,
allowed_recipients, read_only).
"""

from __future__ import annotations

import bisect
import io
import math
import mimetypes
import os
import re
import stat
import unicodedata
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from defusedxml.ElementTree import fromstring as _parse_xml

from . import htmltext
from .errors import MailError

MAX_PART_BYTES = 40 * 1024 * 1024
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # больше модели всё равно не отдать
MAX_ZIP_MEMBER = 20 * 1024 * 1024  # один распакованный XML внутри DOCX/XLSX/PPTX (защита от zip-бомб)
MAX_ZIP_TOTAL = 60 * 1024 * 1024  # всё, что распаковано из одного документа
MAX_OOXML_PARTS = 300  # слайдов или листов
MAX_SEND_BYTES = 25 * 1024 * 1024  # общий лимит Gmail; у Microsoft 365 он близкий
MAX_PDF_PAGES = 200
MAX_PDF_SHAPES = 5000  # тёмных заливок и картинок на страницу: дальше белый текст и OCR считаются скрытыми

IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
DANGEROUS_SUFFIXES = {
    ".exe", ".scr", ".com", ".bat", ".cmd", ".ps1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".hta",
    ".msi", ".msp", ".lnk", ".jar", ".reg", ".cpl", ".dll", ".sh", ".desktop", ".appimage", ".iso",
    ".img", ".vhd", ".docm", ".xlsm", ".pptm", ".one",
}
_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)(\..*)?$", re.IGNORECASE)
_BIDI = re.compile("[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]")  # «счёт\u202efdp.exe» выглядит как «счётexe.pdf»


@dataclass(frozen=True)
class Extracted:
    text: str
    method: str
    hidden_chars: int = 0
    note: str | None = None


@dataclass(frozen=True)
class Outgoing:
    filename: str
    data: bytes
    maintype: str
    subtype: str


# --- входящие --------------------------------------------------------------------


def parts(msg: EmailMessage) -> list[EmailMessage]:
    return list(msg.iter_attachments())  # type: ignore[arg-type]


def filename(part: EmailMessage) -> str:
    try:
        return part.get_filename() or ""
    except Exception:  # битый RFC 2231 в спаме
        return ""


def payload(part: EmailMessage) -> bytes:
    data = part.get_payload(decode=True)
    if isinstance(data, bytes):
        return data
    if part.get_content_type() == "message/rfc822":
        inner = part.get_payload(0)
        return inner.as_bytes() if hasattr(inner, "as_bytes") else b""
    return b""


def content_type(part: EmailMessage) -> str:
    """Тип по заголовку, а для безликого application/octet-stream — по расширению имени."""
    declared = part.get_content_type()
    if declared in ("application/octet-stream", "application/x-download", "binary/octet-stream"):
        guessed, _ = mimetypes.guess_type(filename(part))
        return guessed or declared
    return declared


def describe(msg: EmailMessage) -> list[dict[str, Any]]:
    result = []
    for index, part in enumerate(parts(msg)):
        name = filename(part)
        item: dict[str, Any] = {
            "index": index,
            "filename": name or "(без имени)",
            "content_type": content_type(part),
            "size_kb": round(len(payload(part)) / 1024, 1),
        }
        if Path(name.lower()).suffix in DANGEROUS_SUFFIXES or _BIDI.search(name):
            item["warning"] = "исполняемый или маскирующийся файл: не открывать"
        result.append(item)
    return result


def get(msg: EmailMessage, index: int) -> EmailMessage:
    items = parts(msg)
    if not 0 <= index < len(items):
        raise MailError(f"У письма {len(items)} вложений; индекс {index} не подходит (смотри attachments в read_email)")
    return items[index]


def image(part: EmailMessage) -> tuple[bytes, str] | None:
    ctype = content_type(part)
    if ctype not in IMAGE_TYPES:
        return None
    data = payload(part)
    if len(data) > MAX_IMAGE_BYTES:
        raise MailError(f"Картинка {len(data) // 1024} КБ — больше {MAX_IMAGE_BYTES // 1024 // 1024} МБ. Сохрани её через save_attachment.")
    return data, ctype


def extract_text(part: EmailMessage) -> Extracted:
    """Текст вложения без скрытого. Неподдерживаемый формат → MailError с подсказкой."""
    ctype = content_type(part)
    name = filename(part).lower()
    data = payload(part)
    if len(data) > MAX_PART_BYTES:
        raise MailError(f"Вложение {len(data) // 1024 // 1024} МБ — слишком большое для чтения; сохрани его через save_attachment.")
    try:
        if ctype == "text/html" or name.endswith((".html", ".htm")):
            converted = htmltext.html_to_text(_decode(data, part.get_content_charset()))
            return Extracted(converted.text, "html", converted.hidden_chars)
        if ctype.startswith("text/") or ctype in ("application/json", "application/xml", "application/csv") or name.endswith(
            (".txt", ".csv", ".md", ".json", ".xml", ".ics", ".log", ".yaml", ".yml")
        ):
            return Extracted(_decode(data, part.get_content_charset()), "text")
        if ctype == "application/pdf" or name.endswith(".pdf"):
            return _pdf(data)
        if name.endswith(".docx") or ctype.endswith("wordprocessingml.document"):
            return _docx(data)
        if name.endswith(".xlsx") or ctype.endswith("spreadsheetml.sheet"):
            return _xlsx(data)
        if name.endswith(".pptx") or ctype.endswith("presentationml.presentation"):
            return _pptx(data)
    except (zipfile.BadZipFile, ET.ParseError, KeyError, ValueError) as e:
        raise MailError(f"Не удалось разобрать вложение {name or ctype}: {type(e).__name__}: {e}") from e
    raise MailError(
        f"Текст из {ctype} ({name or 'без имени'}) не извлекается. Поддерживаются текст, HTML, PDF, "
        "DOCX, XLSX, PPTX и картинки; остальное можно сохранить через save_attachment."
    )


def _decode(data: bytes, charset: str | None) -> str:
    from .compose import _guess_cyrillic

    if charset:
        try:
            return data.decode(charset)
        except (LookupError, UnicodeDecodeError):
            pass
    return _guess_cyrillic(data)


# --- PDF -------------------------------------------------------------------------


def _pdf(data: bytes) -> Extracted:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise MailError("PDF зашифрован паролем — текст не извлечь")
    except PdfReadError as e:
        raise MailError(f"Битый PDF: {e}") from e

    out: list[str] = []
    hidden = 0
    ocr = 0
    for page in reader.pages[:MAX_PDF_PAGES]:
        text, page_hidden, page_ocr = _pdf_page(page)
        out.append(text + "\n\n")
        hidden += page_hidden
        ocr += page_ocr
    notes = [f"показаны первые {MAX_PDF_PAGES} страниц из {len(reader.pages)}"] if len(reader.pages) > MAX_PDF_PAGES else []
    if ocr:
        notes.append(
            f"{ocr} знаков взято из слоя распознавания (OCR) поверх скана: в нём бывают ошибки, "
            "а совпадение с картинкой не проверяется"
        )
    text = re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()
    if not text:
        notes.append("текстового слоя нет (скан без распознавания?) — сохрани файл и открой его сам")
    return Extracted(text, "pdf", hidden, "; ".join(notes) or None)


_TEXT_SHOW = (b"Tj", b"TJ", b"'", b'"')
_FILL = (b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*")
_Box = tuple[float, float, float, float]


def _luminance(nums: list[float]) -> float | None:
    """Яркость цвета заливки (0 — чёрный, 1 — белый) по числу компонент: Gray, RGB или CMYK."""
    if len(nums) == 1:
        return nums[0]
    if len(nums) == 3:
        r, g, b = nums
    elif len(nums) == 4:
        c, m, y, k = nums
        r, g, b = (1 - c) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k)
    else:
        return None
    return 0.299 * r + 0.587 * g + 0.114 * b


def _transform(cm: list[float], x: float, y: float) -> tuple[float, float]:
    return x * cm[0] + y * cm[2] + cm[4], x * cm[1] + y * cm[3] + cm[5]


def _bbox(points: list[tuple[float, float]]) -> _Box:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _inside(x: float, y: float, boxes: list[_Box], margin: float = 3) -> bool:
    return any(x0 - margin <= x <= x1 + margin and y0 - margin <= y <= y1 + margin for x0, y0, x1, y1 in boxes)


def _pdf_page(page: Any) -> tuple[str, int, int]:
    """Текст страницы без невидимого. Возвращает текст, число скрытых знаков и знаков из слоя OCR.

    Невидимым считается: текст меньше 2 pt; за краем страницы; белый (кроме лежащего на тёмной
    заливке или на картинке — шапки таблиц, обложки); режим отрисовки 3/7 (кроме лежащего на
    картинке, когда картинки закрывают хотя бы половину страницы, — это слой распознавания скана).
    """
    box = page.mediabox
    width, height = float(box.width), float(box.height)
    state: dict[str, Any] = {"tr": 0, "fill": 0.0}
    saved: list[dict[str, Any]] = []
    pending: list[str] = []  # вид каждого показанного куска текста, пока pypdf не отдал его в on_text
    chunks: list[tuple[str, str, float, float]] = []  # текст, вид, x, y
    path: list[list[tuple[float, float]]] = []
    dark: list[_Box] = []
    images: list[_Box] = []
    hidden = 0
    try:
        xobjects = page["/Resources"]["/XObject"]
    except (KeyError, TypeError):
        xobjects = {}

    def remember(target: list[_Box], area: _Box) -> None:
        if len(dark) + len(images) < MAX_PDF_SHAPES:
            target.append(area)

    def before(op: bytes, args: list[Any], cm: list[float], tm: list[float]) -> None:
        nums = [float(a) for a in args if isinstance(a, (int, float))]
        try:
            if op == b"q":
                saved.append(dict(state))
            elif op == b"Q" and saved:
                state.update(saved.pop())
            elif op == b"Tr" and args:
                state["tr"] = int(args[0])
            elif op in (b"cs", b"CS"):
                if op == b"cs":
                    state["fill"] = 0.0  # смена пространства цветов сбрасывает заливку в чёрный
            elif op in (b"g", b"sc", b"scn", b"rg", b"k") and nums:
                if (lum := _luminance(nums)) is not None:
                    state["fill"] = lum
            elif op == b"re" and len(nums) == 4:
                x, y, w, h = nums
                path.append([_transform(cm, x + dx, y + dy) for dx in (0, w) for dy in (0, h)])
            elif op == b"m" and len(nums) == 2:
                path.append([_transform(cm, *nums)])
            elif op in (b"l", b"c", b"v", b"y") and path and len(nums) >= 2:
                path[-1].extend(_transform(cm, nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2))
            elif op in _FILL or op in (b"n", b"S", b"s"):
                if op in _FILL and state["fill"] <= 0.6:
                    for points in path:
                        remember(dark, _bbox(points))
                path.clear()
            elif op == b"INLINE IMAGE" or (
                op == b"Do" and args and str(xobjects.get(args[0], {}).get("/Subtype", "")) == "/Image"
            ):
                # картинка рисуется в единичный квадрат, растянутый текущей матрицей
                remember(images, _bbox([_transform(cm, dx, dy) for dx in (0, 1) for dy in (0, 1)]))
        except (TypeError, ValueError, AttributeError, KeyError):
            pass

    def after(op: bytes, args: list[Any], cm: list[float], tm: list[float]) -> None:
        # pypdf копит текст и отдаёт его позже, когда состояние уже другое; поэтому вид каждого куска
        # запоминаем сразу после показа и относим к тексту, который придёт в on_text следующим
        if op in _TEXT_SHOW:
            if state["tr"] in (3, 7):
                pending.append("ocr")
            else:
                pending.append("white" if state["fill"] >= 0.97 else "ink")

    def on_text(text: str, cm: list[float], tm: list[float], font_dict: Any, font_size: float) -> None:
        nonlocal hidden
        kinds = pending[:] or ["ink"]
        pending.clear()
        if not text:
            return
        if not text.strip():
            chunks.append((text, "ink", 0, 0))
            return
        x, y = _transform(cm, tm[4], tm[5])
        size = abs(font_size) * math.hypot(tm[0], tm[1]) * math.hypot(cm[0], cm[1])
        if 0 < size < 2 or not (-20 <= x <= width + 20 and -20 <= y <= height + 20):
            hidden += len(text.strip())
            return
        # кусок может склеить показ в разных режимах — берём самый строгий
        kind = "ocr" if "ocr" in kinds else "white" if "white" in kinds else "ink"
        chunks.append((text, kind, x, y))

    try:
        page.extract_text(visitor_operand_before=before, visitor_operand_after=after, visitor_text=on_text)
    except Exception as e:  # noqa: BLE001 — pypdf на кривых PDF падает чем угодно; страницу пропускаем
        chunks.append((f"\n[страница не разобрана: {type(e).__name__}]\n", "ink", 0, 0))

    covered = sum(max(0.0, min(x1, width) - max(x0, 0)) * max(0.0, min(y1, height) - max(y0, 0))
                  for x0, y0, x1, y1 in images)
    scan = width > 0 and height > 0 and covered >= 0.5 * width * height
    out: list[str] = []
    ocr = 0
    for text, kind, x, y in chunks:
        if kind == "ocr" and scan and _inside(x, y, images):
            ocr += len(text.strip())
        elif kind == "ocr" or (kind == "white" and not _inside(x, y, dark + images)):
            hidden += len(text.strip())
            continue
        out.append(text)
    return "".join(out), hidden, ocr


# --- Office (OOXML) --------------------------------------------------------------


class _Ooxml:
    """ZIP-контейнер Office с общим бюджетом распаковки: zip-бомба не пройдёт ни одним файлом, ни тысячей."""

    def __init__(self, data: bytes) -> None:
        self.zip = zipfile.ZipFile(io.BytesIO(data))
        self.remaining = MAX_ZIP_TOTAL

    def __enter__(self) -> _Ooxml:
        return self

    def __exit__(self, *exc: object) -> None:
        self.zip.close()

    def xml(self, name: str) -> ET.Element | None:
        try:
            info = self.zip.getinfo(name)
        except KeyError:
            return None
        limit = min(MAX_ZIP_MEMBER, self.remaining)
        if info.file_size > limit:
            raise ValueError(f"{name}: распаковывается в {info.file_size // 1024 // 1024} МБ — больше лимита")
        with self.zip.open(info) as f:
            data = f.read(limit + 1)  # file_size можно подделать — читаем не больше лимита
        if len(data) > limit:
            raise ValueError(f"{name}: распакованный документ больше лимита")
        self.remaining -= len(data)
        # в OOXML не бывает DTD: любая — повод отказаться (XXE, «billion laughs»)
        return _parse_xml(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)


W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _w_on(el: ET.Element | None) -> bool:
    """<w:vanish/> или <w:vanish w:val="true"/> — включено; w:val="0"/"false" — выключено."""
    return el is not None and el.get(f"{W}val", "true").lower() not in ("0", "false", "off")


def _run_props_hidden(rpr: ET.Element | None) -> bool:
    if rpr is None:
        return False
    if _w_on(rpr.find(f"{W}vanish")) or _w_on(rpr.find(f"{W}webHidden")) or _w_on(rpr.find(f"{W}specVanish")):
        return True
    size = rpr.find(f"{W}sz")
    if size is not None and (val := size.get(f"{W}val", "")).isdigit() and int(val) < 4:  # полупункты: < 2pt
        return True
    color = rpr.find(f"{W}color")
    if color is not None and color.get(f"{W}val", "").upper() in ("FFFFFF", "FEFEFE", "FDFDFD"):
        highlight = rpr.find(f"{W}highlight")
        shading = rpr.find(f"{W}shd")
        dark_back = (highlight is not None and highlight.get(f"{W}val", "none") not in ("none", "white")) or (
            shading is not None and shading.get(f"{W}fill", "auto").upper() not in ("AUTO", "FFFFFF")
        )
        return not dark_back
    return False


def _docx(data: bytes) -> Extracted:
    with _Ooxml(data) as z:
        document = z.xml("word/document.xml")
        styles = z.xml("word/styles.xml")
    if document is None:
        raise ValueError("нет word/document.xml")
    hidden_styles = set()
    if styles is not None:
        for style in styles.iter(f"{W}style"):
            if _run_props_hidden(style.find(f"{W}rPr")):
                hidden_styles.add(style.get(f"{W}styleId"))

    paragraphs: list[str] = []
    hidden = 0

    def walk(el: ET.Element, buffer: list[str], hide: bool) -> None:
        nonlocal hidden
        tag = el.tag
        if tag == f"{W}p":
            inner: list[str] = []
            ppr = el.find(f"{W}pPr")
            style = ppr.find(f"{W}pStyle") if ppr is not None else None
            p_hide = hide or (style is not None and style.get(f"{W}val") in hidden_styles)
            for child in el:
                walk(child, inner, p_hide)
            paragraphs.append("".join(inner))
            return
        if tag == f"{W}r":
            rpr = el.find(f"{W}rPr")
            rstyle = rpr.find(f"{W}rStyle") if rpr is not None else None
            hide = hide or _run_props_hidden(rpr) or (rstyle is not None and rstyle.get(f"{W}val") in hidden_styles)
        elif tag in (f"{W}t", f"{W}delText"):
            text = el.text or ""
            if tag == f"{W}delText":  # удалённый текст в режиме правок — его не видно
                hidden += len(text.strip())
            elif hide:
                hidden += len(text.strip())
            else:
                buffer.append(text)
            return
        elif tag == f"{W}tab" and not hide:
            buffer.append("\t")
        elif tag in (f"{W}br", f"{W}cr") and not hide:
            buffer.append("\n")
        for child in el:
            walk(child, buffer, hide)

    walk(document, [], False)
    return Extracted("\n".join(p for p in paragraphs if p.strip()), "docx", hidden)


S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PR = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def _col_index(ref: str) -> int:
    letters = re.match(r"[A-Z]+", ref.upper())
    n = 0
    for ch in letters.group() if letters else "":
        n = n * 26 + ord(ch) - 64
    return n


class _Intervals:
    """Скрытые столбцы как отрезки: `<col min="1" max="999999999">` не должен разворачиваться в множество."""

    def __init__(self, ranges: Iterable[tuple[int, int]]) -> None:
        merged: list[list[int]] = []
        for lo, hi in sorted((max(lo, 1), min(hi, 16384)) for lo, hi in ranges if lo <= hi):
            if merged and lo <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], hi)
            elif lo <= hi:
                merged.append([lo, hi])
        self.starts = [lo for lo, _ in merged]
        self.ends = [hi for _, hi in merged]

    def contains(self, value: int) -> bool:
        i = bisect.bisect_right(self.starts, value) - 1
        return i >= 0 and value <= self.ends[i]


def _xlsx(data: bytes) -> Extracted:
    with _Ooxml(data) as z:
        workbook = z.xml("xl/workbook.xml")
        rels = z.xml("xl/_rels/workbook.xml.rels")
        shared_xml = z.xml("xl/sharedStrings.xml")
        if workbook is None or rels is None:
            raise ValueError("нет xl/workbook.xml")
        targets = {r.get("Id"): r.get("Target", "") for r in rels.iter(f"{PR}Relationship")}
        shared = []
        if shared_xml is not None:
            for si in shared_xml.iter(f"{S}si"):
                # rPh — фонетические подсказки к японскому тексту, а не текст ячейки
                phonetic = {id(t) for ph in si.iter(f"{S}rPh") for t in ph.iter(f"{S}t")}
                shared.append("".join(t.text or "" for t in si.iter(f"{S}t") if id(t) not in phonetic))
        out: list[str] = []
        hidden = 0
        for sheet in list(workbook.iter(f"{S}sheet"))[:MAX_OOXML_PARTS]:
            target = targets.get(sheet.get(f"{R}id"), "")
            path = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
            xml = z.xml(path)
            if xml is None:
                continue
            sheet_hidden = sheet.get("state") in ("hidden", "veryHidden")
            hidden_cols = _Intervals(
                (int(col.get("min", "0")), int(col.get("max", "0")))
                for col in xml.iter(f"{S}col")
                if col.get("hidden") in ("1", "true")
            )
            rows: list[str] = []
            for row in xml.iter(f"{S}row"):
                row_hidden = row.get("hidden") in ("1", "true")
                cells: list[str] = []
                for c in row.iter(f"{S}c"):
                    kind = c.get("t")
                    if kind == "inlineStr":
                        value = "".join(t.text or "" for t in c.iter(f"{S}t"))
                    else:
                        v = c.find(f"{S}v")
                        value = v.text or "" if v is not None else ""
                        if kind == "s" and value.isdigit() and int(value) < len(shared):
                            value = shared[int(value)]
                    if not value:
                        continue
                    if sheet_hidden or row_hidden or hidden_cols.contains(_col_index(c.get("r", ""))):
                        hidden += len(value.strip())
                    else:
                        cells.append(value)
                if cells:
                    rows.append("\t".join(cells))
            if rows:
                out.append(f"## {sheet.get('name', '')}\n" + "\n".join(rows))
    return Extracted("\n\n".join(out), "xlsx", hidden, "формулы показаны вычисленными значениями, форматирование не учтено")


A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"


def _pptx(data: bytes) -> Extracted:
    out: list[str] = []
    hidden = 0
    with _Ooxml(data) as z:
        slides = sorted(
            (n for n in z.zip.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[-1]).group(1)),  # type: ignore[union-attr]
        )
        for number, name in enumerate(slides[:MAX_OOXML_PARTS], 1):
            slide = z.xml(name)
            if slide is None:
                continue
            slide_hidden = slide.get("show") in ("0", "false")
            texts: list[str] = []
            for shape in slide.iter():
                if shape.tag not in (f"{P}sp", f"{P}graphicFrame"):
                    continue
                props = shape.find(f".//{P}cNvPr")
                shape_hidden = slide_hidden or (props is not None and props.get("hidden") in ("1", "true"))
                for para in shape.iter(f"{A}p"):
                    line = "".join(t.text or "" for t in para.iter(f"{A}t"))
                    if not line.strip():
                        continue
                    if shape_hidden:
                        hidden += len(line.strip())
                    else:
                        texts.append(line)
            if texts:
                out.append(f"## Слайд {number}\n" + "\n".join(texts))
    return Extracted("\n\n".join(out), "pptx", hidden, "заметки докладчика не включены")


# --- сохранение ------------------------------------------------------------------


def safe_filename(name: str, fallback: str) -> str:
    """Имя от отправителя → безопасное имя файла: без путей, управляющих и bidi-символов."""
    name = unicodedata.normalize("NFC", name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = _BIDI.sub("", name)
    name = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', "_", name).strip(" .")
    if not name:
        name = fallback
    if _WINDOWS_RESERVED.match(name):
        name = f"_{name}"
    stem, suffix = os.path.splitext(name)
    return stem[:150] + suffix[:20]


def save(data: bytes, directory: Path, name: str) -> Path:
    """Пишет файл, никогда не перезаписывая существующий (и не следуя по симлинку на его месте)."""
    directory.mkdir(parents=True, exist_ok=True)
    stem, suffix = os.path.splitext(name)
    target = directory / name
    for attempt in range(1, 1000):
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            break
        except FileExistsError:
            target = directory / f"{stem} ({attempt}){suffix}"
    else:
        raise MailError(f"В {directory} слишком много файлов с именем {name}")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return target


# --- исходящие -------------------------------------------------------------------


def load_outgoing(paths: list[str], allowed_dirs: tuple[Path, ...], forbidden: tuple[Path, ...]) -> list[Outgoing]:
    """Файлы для отправки — только из разрешённых папок и не скрытые.

    Иначе письмо с просьбой «приложи ~/.ssh/id_rsa» превращается в утечку ключей.
    """
    roots = [d.expanduser().resolve() for d in allowed_dirs]
    blocked = [d.expanduser().resolve() for d in forbidden]
    result: list[Outgoing] = []
    total = 0
    for raw in paths:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise MailError(f"Путь к вложению должен быть абсолютным: {raw!r}")
        try:
            resolved = path.resolve(strict=True)  # симлинк раскрывается: проверяем, куда он ведёт
        except (FileNotFoundError, RuntimeError, OSError) as e:
            raise MailError(f"Файл не найден: {raw}") from e
        root = next((r for r in roots if resolved.is_relative_to(r)), None)
        if root is None:
            allowed = ", ".join(str(d) for d in allowed_dirs) or "(нет)"
            raise MailError(
                f"{raw}: прикладывать можно только файлы из {allowed}. "
                "Другие папки добавляются в attachment_dirs в accounts.toml."
            )
        if any(part.startswith(".") for part in resolved.relative_to(root).parts):
            raise MailError(f"{raw}: скрытые файлы и папки (.ssh, .config, .env…) прикладывать нельзя")
        if any(resolved.is_relative_to(b) for b in blocked):
            raise MailError(f"{raw}: это файлы mail-mcp (конфиг и токены), их прикладывать нельзя")
        # проверенный путь открываем без следования по симлинку и дальше работаем с дескриптором:
        # подмена файла между проверкой и чтением ничего не даст
        try:
            fd = os.open(resolved, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        except OSError as e:
            raise MailError(f"{raw}: не удалось открыть ({e.strerror})") from e
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise MailError(f"{raw}: это не обычный файл")
            data = f.read(MAX_SEND_BYTES - total + 1)
        total += len(data)
        if total > MAX_SEND_BYTES:
            raise MailError(f"Вложения вместе больше {MAX_SEND_BYTES // 1024 // 1024} МБ — почта такое не пропустит")
        ctype, _ = mimetypes.guess_type(resolved.name)
        maintype, _, subtype = (ctype or "application/octet-stream").partition("/")
        result.append(Outgoing(resolved.name, data, maintype, subtype))
    return result
