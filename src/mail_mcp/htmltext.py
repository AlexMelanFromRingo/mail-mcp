"""HTML письма → текст, который видит человек: невидимое вырезается.

Скрытый текст — основной канал indirect prompt injection в почтовых агентах: человек в Gmail
его не видит, а модель получила бы. Вырезаем то, что браузер не показал бы:
display:none, visibility:hidden, opacity:0, font-size 0–1px, нулевая высота с overflow:hidden,
mso-hide:all, атрибут hidden и текст цвета фона (белое на белом). Стили наследуются по дереву,
поэтому скрытый родитель скрывает всё внутри, включая незакрытые теги.

Эвристика сознательно перестраховывается: лучше потерять кусок рекламной вёрстки,
чем передать модели невидимую инструкцию. Сколько символов вырезано — сообщается отдельно.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser

_BLOCK = {
    "p", "div", "tr", "li", "ul", "ol", "table", "blockquote", "section", "article",
    "header", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "hr",
}
_NOT_CONTENT = {"script", "style", "head", "title", "noscript", "template"}  # не атака, просто не текст
_VOID = {"br", "img", "hr", "meta", "link", "input", "area", "base", "col", "embed", "source", "track", "wbr", "param"}

_NAMED = {"white": "#ffffff", "black": "#000000", "transparent": "transparent"}
_SIZE = re.compile(r"^(-?[\d.]+)\s*(px|pt|em|rem|%)?$")
_RGB = re.compile(r"^rgba?\((\d+),(\d+),(\d+)(?:,([\d.]+))?\)$")
_HEX_IN = re.compile(r"#[0-9a-f]{3}(?:[0-9a-f]{3})?\b")


def _color(value: str | None) -> str | None:
    """Нормализует цвет к #rrggbb / 'transparent'; неизвестное → None (сравнивать не будем)."""
    if not value:
        return None
    v = value.strip().lower().replace(" ", "").replace("!important", "")
    if v in _NAMED:
        return _NAMED[v]
    if m := _RGB.match(v):
        r, g, b, alpha = m.groups()
        if alpha is not None and float(alpha) == 0:
            return "transparent"
        return "#{:02x}{:02x}{:02x}".format(int(r), int(g), int(b))
    if re.fullmatch(r"#[0-9a-f]{3}", v):
        return "#" + "".join(c * 2 for c in v[1:])
    if re.fullmatch(r"#[0-9a-f]{6}", v):
        return v
    return None


def _background(value: str | None) -> str | None:
    """Цвет из `background: #fff url(x) no-repeat`; без явного цвета фон считаем неизвестным."""
    if not value:
        return None
    if color := _color(value):
        return color
    first = value.strip().lower().split()[0] if value.strip() else ""
    if color := _color(first):
        return color
    if m := _HEX_IN.search(value.lower()):
        return _color(m.group())
    return None


def _style(attr: str | None) -> dict[str, str]:
    props: dict[str, str] = {}
    for decl in (attr or "").split(";"):
        if ":" in decl:
            key, value = decl.split(":", 1)
            props[key.strip().lower()] = value.strip().lower().replace("!important", "").strip()
    return props


def _font_tiny(value: str | None, parent_tiny: bool) -> bool:
    """Вычисляемый «невидимо мелкий» шрифт. Наследуется, но потомок может его переопределить:
    font-size:0 на обёртке + нормальный размер у детей — обычная вёрстка писем, не сокрытие."""
    if not value or not (m := _SIZE.match(value.strip())):
        return parent_tiny
    number, unit = float(m.group(1)), m.group(2) or "px"
    if number <= 0:
        return True
    if unit in ("em", "%"):
        return parent_tiny  # относительный размер от нулевого родителя остаётся нулевым
    return unit in ("px", "pt") and number < 2


def _zero(value: str | None) -> bool:
    return bool(value) and bool(m := _SIZE.match(value.strip())) and float(m.group(1)) <= 0


@dataclass
class _Frame:
    tag: str
    removed: bool  # структурно скрыт (display:none, opacity:0, обрезка…) — потомки это не отменят
    countable: bool  # считать ли вырезанный текст «скрытым» (script/style — нет)
    color: str | None  # вычисляемые свойства: наследуются, но переопределяются потомками
    background: str | None
    font_tiny: bool
    visibility_hidden: bool

    @property
    def invisible(self) -> bool:
        return (
            self.removed
            or self.font_tiny
            or self.visibility_hidden
            or self.color == "transparent"
            or (self.color is not None and self.color == self.background)
        )


@dataclass(frozen=True)
class HtmlText:
    text: str
    hidden_chars: int  # сколько видимых символов текста было спрятано вёрсткой


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        # по умолчанию: чёрный текст на белом фоне, как в почтовом клиенте
        self.stack: list[_Frame] = [_Frame("#root", False, True, "#000000", "#ffffff", False, False)]
        self.out: list[str] = []
        self.hidden_chars = 0
        self._href: str | None = None

    # -- видимость -------------------------------------------------------------
    def _frame_for(self, tag: str, attrs: list[tuple[str, str | None]]) -> _Frame:
        parent = self.stack[-1]
        a = {k.lower(): v for k, v in attrs}
        css = _style(a.get("style"))

        color = _color(css.get("color") or a.get("color") or (a.get("text") if tag == "body" else None))
        background = _background(css.get("background-color") or css.get("background")) or _color(a.get("bgcolor"))
        if ("background" in css or "background-image" in css) and background is None:
            effective_bg = None  # фон-картинка: цвет фона неизвестен, белый текст может быть видим
        else:
            effective_bg = background or parent.background
        effective_color = color or parent.color

        removed = (
            "hidden" in a
            or css.get("display") == "none"
            or css.get("mso-hide") == "all"
            or (css.get("overflow") == "hidden" and any(
                _zero(css.get(k)) for k in ("max-height", "height", "width", "max-width")
            ))
        )
        try:
            removed = removed or float(css.get("opacity", "1")) <= 0.05
        except ValueError:
            pass
        visibility = css.get("visibility")
        visibility_hidden = visibility in ("hidden", "collapse") if visibility else parent.visibility_hidden

        if tag in _NOT_CONTENT:
            return _Frame(tag, True, False, effective_color, effective_bg, False, False)
        return _Frame(
            tag,
            parent.removed or removed,
            parent.countable,
            effective_color,
            effective_bg,
            _font_tiny(css.get("font-size"), parent.font_tiny),
            visibility_hidden,
        )

    # -- события парсера --------------------------------------------------------
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        frame = self._frame_for(tag, attrs)
        if tag not in _VOID:
            self.stack.append(frame)
        if frame.removed:
            return
        if tag == "br":
            self.out.append("\n")
        elif tag in _BLOCK:
            self.out.append("\n• " if tag == "li" else "\n")
        elif tag == "a":
            self._href = dict(attrs).get("href")

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID or not any(f.tag == tag for f in self.stack[1:]):
            return  # лишний закрывающий тег
        while self.stack[-1].tag != tag:
            self.stack.pop()
        closed = self.stack.pop()
        if closed.removed:
            return
        if tag in _BLOCK:
            self.out.append("\n")
        elif tag == "a" and self._href:
            href, self._href = self._href, None
            # трекинговые ссылки рассылок бывают на килобайты — такие модели не нужны
            if href.startswith(("http", "mailto:")) and len(href) <= 300:
                self.out.append(f" ({href})")

    def handle_data(self, data: str) -> None:
        frame = self.stack[-1]
        if not frame.invisible:
            self.out.append(data)
        elif frame.countable:
            self.hidden_chars += len(data.strip())


def html_to_text(html: str) -> HtmlText:
    parser = _Parser()
    parser.feed(html)
    parser.close()
    text = "".join(parser.out)
    text = re.sub("[\u200b\u200c\u200d\u2060\ufeff\u00ad]", "", text)  # zero-width: ими дробят слова
    text = re.sub(r"[ \t\r\f\v\xa0]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return HtmlText(text.strip(), parser.hidden_chars)
