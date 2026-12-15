"""HTML письма → текст, который видит человек: невидимое вырезается.

Скрытый текст — основной канал indirect prompt injection в почтовых агентах: человек его не видит,
а модель получила бы. Поэтому здесь маленький «движок отрисовки»:

* каскад CSS: inline-стили и правила из <style> с настоящими селекторами (классы, id, атрибуты,
  комбинаторы, :not/:nth-child…), !important, специфичность, порядок; @media оценивается для окна
  настольного клиента; custom properties (var), calc/min/max/clamp, шорткаты font и background;
* наследуемые вычисляемые свойства: размер шрифта, цвет текста, visibility;
* видимость: display, visibility, контраст текста с фоном (альфа, hsl, именованные цвета,
  градиенты), opacity по цепочке предков, filter:opacity, zoom, сдвиг за экран, transform, clip,
  clip-path, нулевые размеры с overflow:hidden, атрибут hidden, закрытые <details> и <dialog>,
  элементы, которые браузер не рисует (noembed, iframe, template…).

Ошибаться выгоднее в сторону «скрыть»: потерянный кусок рекламной вёрстки дешевле невидимой
инструкции в контексте модели. Правило, применимость которого проверить нельзя (:last-child, :has…),
может только скрывать — никогда не «раскрывает» спрятанное. Сколько символов вырезано, сообщается
отдельно (hidden_chars).
"""

from __future__ import annotations

import ast
import colorsys
import functools
import operator
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from typing import Any

import tinycss2

VIEWPORT_W = 1000.0  # окно настольного почтового клиента, для @media и vw
VIEWPORT_H = 800.0
DEFAULT_FONT_PX = 16.0
MIN_FONT_PX = 3.0  # мельче не читается
MIN_CONTRAST = 1.4  # контраст по WCAG; #fefefe на белом ≈ 1.01, светло-серый #ccc ≈ 1.6
MIN_OPACITY = 0.1
FAR_PX = 1000.0  # дальше этого сдвиг уводит текст за экран
MAX_HTML_CHARS = 2_000_000  # больше — обрезаем: письмо не должно уметь подвесить сервер
MAX_ELEMENTS = 50_000  # дальше элементы считаются скрытыми, не разбираясь

_BLOCK = {
    "p", "div", "tr", "li", "ul", "ol", "table", "blockquote", "section", "article",
    "header", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "summary", "details",
}
_VOID = {"br", "img", "hr", "meta", "link", "input", "area", "base", "col", "embed", "source", "track", "wbr", "param"}
_UNCOUNTED = {"script", "style", "title"}  # не текст письма вовсе — в hidden_chars не считаем
# браузер не рисует их содержимое; если там текст — это подозрительно, считаем как скрытое
_NOT_RENDERED = {
    "head", "noscript", "template", "noembed", "noframes", "iframe", "object", "applet",
    "audio", "video", "canvas", "svg", "math", "select", "datalist", "rp",
} | _UNCOUNTED

RGBA = tuple[float, float, float, float]

_NAMED_HEX = (
    "aliceblue f0f8ff antiquewhite faebd7 aqua 00ffff aquamarine 7fffd4 azure f0ffff beige f5f5dc "
    "bisque ffe4c4 black 000000 blanchedalmond ffebcd blue 0000ff blueviolet 8a2be2 brown a52a2a "
    "burlywood deb887 cadetblue 5f9ea0 chartreuse 7fff00 chocolate d2691e coral ff7f50 "
    "cornflowerblue 6495ed cornsilk fff8dc crimson dc143c cyan 00ffff darkblue 00008b darkcyan 008b8b "
    "darkgoldenrod b8860b darkgray a9a9a9 darkgreen 006400 darkgrey a9a9a9 darkkhaki bdb76b "
    "darkmagenta 8b008b darkolivegreen 556b2f darkorange ff8c00 darkorchid 9932cc darkred 8b0000 "
    "darksalmon e9967a darkseagreen 8fbc8f darkslateblue 483d8b darkslategray 2f4f4f "
    "darkslategrey 2f4f4f darkturquoise 00ced1 darkviolet 9400d3 deeppink ff1493 deepskyblue 00bfff "
    "dimgray 696969 dimgrey 696969 dodgerblue 1e90ff firebrick b22222 floralwhite fffaf0 "
    "forestgreen 228b22 fuchsia ff00ff gainsboro dcdcdc ghostwhite f8f8ff gold ffd700 "
    "goldenrod daa520 gray 808080 green 008000 greenyellow adff2f grey 808080 honeydew f0fff0 "
    "hotpink ff69b4 indianred cd5c5c indigo 4b0082 ivory fffff0 khaki f0e68c lavender e6e6fa "
    "lavenderblush fff0f5 lawngreen 7cfc00 lemonchiffon fffacd lightblue add8e6 lightcoral f08080 "
    "lightcyan e0ffff lightgoldenrodyellow fafad2 lightgray d3d3d3 lightgreen 90ee90 "
    "lightgrey d3d3d3 lightpink ffb6c1 lightsalmon ffa07a lightseagreen 20b2aa lightskyblue 87cefa "
    "lightslategray 778899 lightslategrey 778899 lightsteelblue b0c4de lightyellow ffffe0 "
    "lime 00ff00 limegreen 32cd32 linen faf0e6 magenta ff00ff maroon 800000 "
    "mediumaquamarine 66cdaa mediumblue 0000cd mediumorchid ba55d3 mediumpurple 9370db "
    "mediumseagreen 3cb371 mediumslateblue 7b68ee mediumspringgreen 00fa9a mediumturquoise 48d1cc "
    "mediumvioletred c71585 midnightblue 191970 mintcream f5fffa mistyrose ffe4e1 moccasin ffe4b5 "
    "navajowhite ffdead navy 000080 oldlace fdf5e6 olive 808000 olivedrab 6b8e23 orange ffa500 "
    "orangered ff4500 orchid da70d6 palegoldenrod eee8aa palegreen 98fb98 paleturquoise afeeee "
    "palevioletred db7093 papayawhip ffefd5 peachpuff ffdab9 peru cd853f pink ffc0cb plum dda0dd "
    "powderblue b0e0e6 purple 800080 rebeccapurple 663399 red ff0000 rosybrown bc8f8f "
    "royalblue 4169e1 saddlebrown 8b4513 salmon fa8072 sandybrown f4a460 seagreen 2e8b57 "
    "seashell fff5ee sienna a0522d silver c0c0c0 skyblue 87ceeb slateblue 6a5acd slategray 708090 "
    "slategrey 708090 snow fffafa springgreen 00ff7f steelblue 4682b4 tan d2b48c teal 008080 "
    "thistle d8bfd8 tomato ff6347 turquoise 40e0d0 violet ee82ee wheat f5deb3 white ffffff "
    "whitesmoke f5f5f5 yellow ffff00 yellowgreen 9acd32 canvas ffffff canvastext 000000 "
    "window ffffff windowtext 000000"
).split()
_NAMED: dict[str, RGBA] = {
    name: (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 1.0)
    for name, h in zip(_NAMED_HEX[::2], _NAMED_HEX[1::2], strict=True)
}
_WHITE: RGBA = (255, 255, 255, 1.0)
_BLACK: RGBA = (0, 0, 0, 1.0)

_FONT_KEYWORDS = {
    "xx-small": 9.0, "x-small": 10.0, "small": 13.0, "medium": 16.0, "large": 18.0,
    "x-large": 24.0, "xx-large": 32.0, "xxx-large": 48.0,
}
_FONT_TAG_SIZES = {"1": 10.0, "2": 13.0, "3": 16.0, "4": 18.0, "5": 24.0, "6": 32.0, "7": 48.0}
_RESET = {"inherit", "initial", "unset", "revert", "revert-layer"}

# ---------------------------------------------------------------- цвета


def _num(token: str, scale: float) -> float:
    token = token.strip()
    if token.endswith("%"):
        return float(token[:-1]) * scale / 100
    return float(token)


def parse_color(value: str | None) -> RGBA | None:
    """CSS-цвет → (r, g, b, alpha); непонятное → None."""
    if not value:
        return None
    v = value.strip().lower()
    if v == "transparent":
        return (0, 0, 0, 0.0)
    if v in _NAMED:
        return _NAMED[v]
    hexpart = v[1:] if v.startswith("#") else v if re.fullmatch(r"[0-9a-f]{6}", v) else None
    if hexpart is not None:
        if not re.fullmatch(r"[0-9a-f]+", hexpart) or len(hexpart) not in (3, 4, 6, 8):
            return None
        if len(hexpart) in (3, 4):
            hexpart = "".join(c * 2 for c in hexpart)
        alpha = int(hexpart[6:8], 16) / 255 if len(hexpart) == 8 else 1.0
        return (int(hexpart[0:2], 16), int(hexpart[2:4], 16), int(hexpart[4:6], 16), alpha)
    m = re.fullmatch(r"(rgba?|hsla?)\((.*)\)", v)
    if not m:
        return None
    parts = [p for p in re.split(r"[\s,/]+", m.group(2).strip()) if p]
    if len(parts) not in (3, 4):
        return None
    try:
        alpha = _num(parts[3], 1.0) if len(parts) == 4 else 1.0
        if m.group(1).startswith("rgb"):
            r, g, b = (_num(p, 255.0) for p in parts[:3])
        else:
            hue = parts[0]
            if hue.endswith("turn"):
                h = float(hue[:-4])
            elif hue.endswith("rad"):
                h = float(hue[:-3]) / 6.283185307179586
            else:
                h = float(hue.removesuffix("deg")) / 360
            s, light = (_num(p, 1.0) if p.endswith("%") else float(p) / 100 for p in parts[1:3])
            r, g, b = (c * 255 for c in colorsys.hls_to_rgb(h % 1, min(max(light, 0), 1), min(max(s, 0), 1)))
    except ValueError:
        return None

    def clamp(x: float, hi: float) -> float:
        return min(max(x, 0.0), hi)

    return (clamp(r, 255), clamp(g, 255), clamp(b, 255), clamp(alpha, 1.0))


def _luminance(c: RGBA) -> float:
    def channel(x: float) -> float:
        x /= 255
        return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4

    return 0.2126 * channel(c[0]) + 0.7152 * channel(c[1]) + 0.0722 * channel(c[2])


def _contrast(a: RGBA, b: RGBA) -> float:
    la, lb = _luminance(a), _luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def _over(fg: RGBA, bg: RGBA) -> RGBA:
    a = fg[3]
    return (fg[0] * a + bg[0] * (1 - a), fg[1] * a + bg[1] * (1 - a), fg[2] * a + bg[2] * (1 - a), 1.0)


# ---------------------------------------------------------------- длины и calc()

_LENGTH = re.compile(r"(-?(?:\d+\.?\d*|\.\d+))(px|pt|pc|in|cm|mm|q|em|rem|ex|ch|vw|vh|vmin|vmax|lh|rlh|%)?")


def _px(n: float, unit: str | None, em: float, percent_of: float | None) -> float | None:
    if unit == "%":
        return None if percent_of is None else n * percent_of / 100
    factor = {
        None: 1.0, "px": 1.0, "pt": 96 / 72, "pc": 16.0, "in": 96.0, "cm": 96 / 2.54, "mm": 96 / 25.4,
        "q": 96 / 101.6, "em": em, "rem": DEFAULT_FONT_PX, "ex": em / 2, "ch": em / 2,
        "vw": VIEWPORT_W / 100, "vh": VIEWPORT_H / 100, "vmin": min(VIEWPORT_W, VIEWPORT_H) / 100,
        "vmax": max(VIEWPORT_W, VIEWPORT_H) / 100, "lh": em * 1.2, "rlh": DEFAULT_FONT_PX * 1.2,
    }[unit]
    return n * factor


_BINOPS: dict[type, Callable[[float, float], float]] = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
}
_FUNCS: dict[str, Callable[..., float]] = {
    "min": min, "max": max, "clamp": lambda lo, v, hi: max(lo, min(v, hi)),
}


def _eval(node: ast.AST) -> float:
    """Только арифметика и min/max/clamp — eval() здесь нет."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        return _BINOPS[type(node.op)](_eval(node.left), _eval(node.right))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = _eval(node.operand)
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS and not node.keywords:
        return _FUNCS[node.func.id](*(_eval(a) for a in node.args))
    raise ValueError("unsupported")


def _length(value: str | None, em: float, percent_of: float | None = None) -> float | None:
    """Длина в px. calc/min/max/clamp считаются; непонятное → None."""
    if not value:
        return None
    v = value.strip().lower()
    if re.search(r"\b(calc|min|max|clamp)\(", v):
        expr = re.sub(r"\bcalc\(", "(", v)

        def to_px(m: re.Match[str]) -> str:
            px = _px(float(m.group(1)), m.group(2), em, percent_of)
            if px is None:
                raise ValueError("percent of unknown")
            return repr(px)

        try:
            return _eval(ast.parse(_LENGTH.sub(to_px, expr), mode="eval").body)
        except (ValueError, SyntaxError, TypeError, ZeroDivisionError, RecursionError):
            return None
    m = _LENGTH.fullmatch(v)
    return _px(float(m.group(1)), m.group(2), em, percent_of) if m else None


def _font_px(value: str, parent_px: float) -> float:
    v = value.strip()
    if v in _FONT_KEYWORDS:
        return _FONT_KEYWORDS[v]
    if v == "smaller":
        return parent_px / 1.2
    if v == "larger":
        return parent_px * 1.2
    if v == "initial":
        return DEFAULT_FONT_PX
    if v in _RESET:
        return parent_px
    px = _length(v, parent_px, parent_px)
    if px is None:
        # невалидное значение браузер просто игнорирует; невычислимую функцию — нет, перестрахуемся
        return 0.0 if "(" in v else parent_px
    return max(px, 0.0)


# ---------------------------------------------------------------- разбор CSS


def _split_top(value: str, sep: str | None = None) -> list[str]:
    """Разбивает по пробелам (или sep) вне скобок и строк.

    На вход идёт только каноническая сериализация tinycss2: комментариев в ней нет, битый url() заменён
    на `url([bad url])`, а кавычки и скобки внутри url() экранированы — поэтому хватает простого сканера.
    """
    parts: list[str] = []
    current: list[str] = []
    depth, quote, i = 0, "", 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            current.append(value[i : i + 2])
            i += 2
            continue
        if quote:
            quote = "" if ch in (quote, "\n") else quote
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(depth - 1, 0)
        elif depth == 0 and (ch == sep if sep else ch.isspace()):
            parts.append("".join(current))
            current = []
            i += 1
            continue
        current.append(ch)
        i += 1
    parts.append("".join(current))
    return [p.strip() for p in parts if p.strip()]


_SHORTHANDS = {
    "font": ("font-size", "line-height"),
    "background": ("background-color", "background-image"),
    "margin": ("margin-top", "margin-right", "margin-bottom", "margin-left"),
    "inset": ("top", "right", "bottom", "left"),
    "overflow": ("overflow-x", "overflow-y"),
}
_RELEVANT = {
    "display", "visibility", "font-size", "line-height", "color", "-webkit-text-fill-color",
    "background-color", "background-image", "opacity", "overflow-x", "overflow-y", "max-height",
    "height", "width", "max-width", "mso-hide", "position", "left", "top", "right", "bottom",
    "margin-left", "margin-top", "margin-right", "margin-bottom", "clip", "clip-path", "transform",
    "translate", "scale", "zoom", "filter", "content-visibility", "text-indent",
}
_FONT_SIZE_TOKEN = re.compile(
    r"(0|-?[\d.]+(?:px|pt|pc|in|cm|mm|q|em|rem|ex|ch|vw|vh|vmin|vmax|%)|xx-small|x-small|small|medium|"
    r"large|x-large|xx-large|xxx-large|smaller|larger|(?:calc|min|max|clamp)\(.*\))(?:/(.+))?"
)


def _expand(prop: str, value: str) -> list[tuple[str, str]]:
    """Шорткат → лонгхенды, которые нам нужны."""
    if prop == "font":
        for token in _split_top(value):
            if m := _FONT_SIZE_TOKEN.fullmatch(token):
                return [("font-size", m.group(1))] + ([("line-height", m.group(2))] if m.group(2) else [])
        return []
    if prop == "background":
        if value in _RESET or value == "none":
            return [("background-color", "transparent"), ("background-image", "none")]
        color, image = "transparent", "none"
        for layer in _split_top(value, ","):
            for token in _split_top(layer):
                if "gradient(" in token or token.startswith("url("):
                    image = token
                elif parse_color(token):
                    color = token
        return [("background-color", color), ("background-image", image)]
    if prop in ("margin", "inset"):
        v = _split_top(value)
        if not v:
            return []
        top = v[0]
        right = v[1] if len(v) > 1 else top
        bottom = v[2] if len(v) > 2 else top
        left = v[3] if len(v) > 3 else right
        return list(zip(_SHORTHANDS[prop], (top, right, bottom, left), strict=True))
    if prop == "overflow":
        v = _split_top(value) or ["visible"]
        return [("overflow-x", v[0]), ("overflow-y", v[-1])]
    return [(prop, value)]


_CSS_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\n\r\f]?|(.))", re.DOTALL)


def _css_unescape(text: str) -> str:
    """`disp\\61 lay` → `display`: как токенизатор CSS, иначе экранирование обходит сравнения."""

    def repl(m: re.Match[str]) -> str:
        if m.group(1):
            cp = int(m.group(1), 16)
            return chr(cp) if 0 < cp <= 0x10FFFF and not 0xD800 <= cp <= 0xDFFF else "\ufffd"
        return m.group(2)

    return _CSS_ESCAPE.sub(repl, text)


def _declaration(prop: str, value: str, important: bool) -> list[tuple[str, str, bool]]:
    if prop.startswith("--"):
        return [(prop, value, important)]
    value = value.lower()
    if prop in _SHORTHANDS:
        if "var(" in value:  # разворачиваем после подстановки переменных
            return [(longhand, f"\x00{prop}\x00{value}", important) for longhand in _SHORTHANDS[prop]]
        return [(p, v, important) for p, v in _expand(prop, value)]
    return [(prop, value, important)] if prop in _RELEVANT else []


def _declarations_from(nodes: Iterable[Any]) -> list[tuple[str, str, bool]]:
    result: list[tuple[str, str, bool]] = []
    for node in nodes:
        if node.type == "declaration":
            prop = node.name if node.name.startswith("--") else node.lower_name
            result += _declaration(prop, tinycss2.serialize(node.value).strip(), node.important)
    return result


def declarations(text: str) -> list[tuple[str, str, bool]]:
    """`a: b !important; …` → [(свойство, значение, important)], шорткаты развёрнуты.

    Разбор — токенизатором CSS Syntax 3 (tinycss2): комментарии, строки, url(), escape-последовательности
    понимаются как в браузере. Значение — каноническая сериализация токенов: в ней нет комментариев,
    а кавычки и скобки внутри url() экранированы.
    """
    return _declarations_from(tinycss2.parse_declaration_list(text, skip_comments=True, skip_whitespace=True))


# ---------------------------------------------------------------- селекторы


@dataclass(eq=False)
class _El:
    """Элемент в момент открытия: всё, что нужно для сопоставления селекторов."""

    tag: str
    attrs: dict[str, str]
    parent: _El | None
    index: int = 0  # среди элементов-братьев
    type_index: int = 0  # среди братьев с тем же тегом
    children: list[_El] = field(default_factory=list)
    type_counts: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.id_exact = self.attrs.get("id", "").strip()
        self.classes_exact = frozenset(self.attrs.get("class", "").split())
        self.id = self.id_exact.lower()
        self.classes = frozenset(c.lower() for c in self.classes_exact)
        # ключи для быстрого отсева правил (без учёта регистра — отсев только расширяет круг)
        self.keys = frozenset({self.tag, *(f".{c}" for c in self.classes), *([f"#{self.id}"] if self.id else [])})

    def previous(self) -> Iterator[_El]:
        """Предыдущие братья, ближайший первым."""
        if self.parent:
            for i in range(self.index - 1, -1, -1):
                yield self.parent.children[i]


@dataclass
class _Compound:
    tag: str | None = None
    ids: list[str] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    attrs: list[tuple[str, str, str, bool]] = field(default_factory=list)  # имя, оператор, значение, без регистра
    pseudos: list[tuple[str, str]] = field(default_factory=list)
    first_line: bool = False  # ::first-line / ::first-letter: стиль ложится на текст элемента


_IDENT = re.compile(r"-?(?:[_a-zA-Z\u00a0-\uffff]|\\.)(?:[\w\-\u00a0-\uffff]|\\.)*")
_PSEUDO = re.compile(r"::?(-?(?:[_a-zA-Z]|\\.)(?:[\w\-]|\\.)*)")
_ATTR = re.compile(r"\s*([\w\-:]+)\s*(?:([~|^$*]?=)\s*(\"[^\"]*\"|'[^']*'|[^\s\]]+)\s*([is])?)?\s*", re.IGNORECASE)
# стиль ::before/::after и т.п. относится к сгенерированному контенту, а не к тексту письма
_GENERATED = {"before", "after", "marker", "placeholder", "selection", "backdrop", "file-selector-button", "cue"}


def _parse_compound(s: str, i: int) -> tuple[_Compound | None, int]:
    comp = _Compound()
    if m := _IDENT.match(s, i):
        comp.tag = _css_unescape(m.group()).lower()
        i = m.end()
    elif s.startswith("*", i):
        i += 1
    while i < len(s) and not s[i].isspace() and s[i] not in ">+~,":
        ch = s[i]
        if ch in "#." and (m := _IDENT.match(s, i + 1)):
            name = _css_unescape(m.group())  # регистр важен: в стандартном режиме классы регистрозависимы
            (comp.ids if ch == "#" else comp.classes).append(name)
            i = m.end()
        elif ch == "[":
            end = s.find("]", i)
            if end == -1 or not (m := _ATTR.fullmatch(s, i + 1, end)):
                return None, len(s)
            value = (m.group(3) or "").strip("\"'")
            comp.attrs.append((m.group(1).lower(), m.group(2) or "", value, (m.group(4) or "").lower() == "i"))
            i = end + 1
        elif ch == ":":
            element = s.startswith("::", i)
            if not (m := _PSEUDO.match(s, i)):
                return None, len(s)
            name, i = _css_unescape(m.group(1)).lower(), m.end()
            arg = ""
            if i < len(s) and s[i] == "(":
                depth, j = 0, i
                while j < len(s):
                    depth += {"(": 1, ")": -1}.get(s[j], 0)
                    j += 1
                    if depth == 0:
                        break
                arg, i = s[i + 1 : j - 1], j
            if name in _GENERATED:
                return None, len(s)
            if name in ("first-line", "first-letter"):
                comp.first_line = True
            elif element:
                return None, len(s)
            else:
                comp.pseudos.append((name, arg))
        else:
            return None, len(s)
    return comp, i


def _parse_complex(selector: str) -> list[tuple[str, _Compound]] | None:
    """`a > .b c` → [("", a), (">", .b), (" ", c)]; None — разобрать не удалось."""
    s = selector.strip()
    parts: list[tuple[str, _Compound]] = []
    comb, i = "", 0
    while i < len(s):
        if s[i].isspace():
            i += 1
            if parts and not comb:
                comb = " "
            continue
        if s[i] in ">+~":
            comb, i = s[i], i + 1
            continue
        comp, i = _parse_compound(s, i)
        if comp is None:
            return None
        parts.append((comb if parts else "", comp))
        comb = ""
    return parts or None


def _specificity(parts: list[tuple[str, _Compound]]) -> tuple[int, int, int]:
    a = b = c = 0
    for _, comp in parts:
        a += len(comp.ids)
        b += len(comp.classes) + len(comp.attrs)
        c += (1 if comp.tag else 0) + (1 if comp.first_line else 0)
        for name, arg in comp.pseudos:
            if name == "where":
                continue
            if name in ("not", "is", "matches", "-webkit-any", "has"):
                inner = [_specificity(p) for sel in _split_top(arg, ",") if (p := _parse_complex(sel))]
                if inner:
                    best = max(inner)
                    a, b, c = a + best[0], b + best[1], c + best[2]
            else:
                b += 1
    return a, b, c


Tri = bool | None  # True / False / None = «не знаем»


def _all(results: Iterator[Tri]) -> Tri:
    out: Tri = True
    for r in results:
        if r is False:
            return False
        if r is None:
            out = None
    return out


def _any(results: Iterator[Tri]) -> Tri:
    out: Tri = False
    for r in results:
        if r is True:
            return True
        if r is None:
            out = None
    return out


@functools.lru_cache(maxsize=256)
def _nth_formula(formula: str) -> tuple[int, int] | None:
    """`2n+1` → (a, b); `of S` и прочее непонятное → None."""
    f = formula.strip().lower()
    if " of " in f:
        return None
    f = {"odd": "2n+1", "even": "2n"}.get(f, f).replace(" ", "")
    m = re.fullmatch(r"([+-]?\d*)n([+-]\d+)?|([+-]?\d+)", f)
    if not m:
        return None
    if m.group(3) is not None:
        return 0, int(m.group(3))
    a = int(m.group(1) + "1") if m.group(1) in ("", "+", "-") else int(m.group(1))
    return a, int(m.group(2) or 0)


def _nth(formula: str, position: int) -> Tri:
    parsed = _nth_formula(formula)
    if parsed is None:
        return None
    a, b = parsed
    if a == 0:
        return position == b
    return (position - b) % a == 0 and (position - b) // a >= 0


def _attr_match(el: _El, name: str, op: str, value: str, nocase: bool) -> Tri:
    if name not in el.attrs:
        return False
    if not op:
        return True
    actual = el.attrs[name]
    if nocase or name == "type":
        return _attr_compare(actual.lower(), op, value.lower())
    if _attr_compare(actual, op, value):
        return True
    # class/id в quirks-режиме сравниваются без регистра
    return None if name in ("class", "id") and _attr_compare(actual.lower(), op, value.lower()) else False


def _attr_compare(actual: str, op: str, value: str) -> bool:
    if op == "=":
        return actual == value
    if op == "~=":
        return value in actual.split()
    if op == "|=":
        return actual == value or actual.startswith(value + "-")
    if op == "^=":
        return bool(value) and actual.startswith(value)
    if op == "$=":
        return bool(value) and actual.endswith(value)
    return bool(value) and value in actual  # *=


def _pseudo(el: _El, name: str, arg: str) -> Tri:
    if name == "first-child":
        return el.index == 0
    if name == "nth-child":
        return _nth(arg, el.index + 1)
    if name == "first-of-type":
        return el.type_index == 0
    if name == "nth-of-type":
        return _nth(arg, el.type_index + 1)
    if name == "root":
        return el.tag == "html"
    if name in ("link", "any-link"):
        return el.tag in ("a", "area") and "href" in el.attrs
    if name == "checked":
        return "checked" in el.attrs or "selected" in el.attrs
    if name == "disabled":
        return "disabled" in el.attrs
    if name == "enabled":
        return "disabled" not in el.attrs
    if name in ("hover", "focus", "focus-within", "focus-visible", "active", "visited", "target"):
        return False  # в покое — нет
    if name in ("not", "is", "matches", "-webkit-any", "where"):
        inner = [_match(p, el) if (p := _parse_complex(sel)) else None for sel in _split_top(arg, ",")]
        hit = _any(iter(inner))
        if name == "not":
            return None if hit is None else not hit
        return hit
    return None  # :last-child, :has, :empty, :lang … — не знаем


def _match_compound(comp: _Compound, el: _El) -> Tri:
    if comp.tag and comp.tag != el.tag:
        return False
    # совпадение только без учёта регистра: в quirks-режиме оно есть, в стандартном нет — «не знаем»
    folded = False
    for wanted in comp.ids:
        if wanted != el.id_exact:
            if wanted.lower() != el.id:
                return False
            folded = True
    for wanted in comp.classes:
        if wanted not in el.classes_exact:
            if wanted.lower() not in el.classes:
                return False
            folded = True
    attrs = _all(_attr_match(el, *a) for a in comp.attrs)
    if attrs is False:
        return False
    result = _all(iter([attrs, *(_pseudo(el, name, arg) for name, arg in comp.pseudos)]))
    return None if result is True and (comp.first_line or folded) else result


_MATCH_STEPS = 2000  # на одно сопоставление
DOCUMENT_STEPS = 100_000  # на весь документ: письмо не должно уметь подвесить сервер селекторами


def _match(parts: list[tuple[str, _Compound]], el: _El, document_budget: list[int] | None = None) -> Tri:
    """Исчерпан бюджет — «не знаем»: такое правило дальше может только скрывать."""
    local = [_MATCH_STEPS]
    shared = document_budget if document_budget is not None else [DOCUMENT_STEPS]

    def at(idx: int, node: _El) -> Tri:
        local[0] -= 1
        shared[0] -= 1
        if local[0] <= 0 or shared[0] <= 0:
            return None
        here = _match_compound(parts[idx][1], node)
        if here is False or idx == 0:
            return here
        comb = parts[idx][0]
        rest: Tri
        if comb == ">":
            rest = at(idx - 1, node.parent) if node.parent else False
        elif comb == "+":
            prev = next(node.previous(), None)
            rest = at(idx - 1, prev) if prev else False
        elif comb == "~":
            rest = _any(at(idx - 1, p) for p in node.previous())
        else:
            rest = _any(at(idx - 1, a) for a in _ancestors(node))  # лениво: каждый шаг списывается с бюджета
        return _all(iter((here, rest)))

    return at(len(parts) - 1, el)


def _ancestors(node: _El) -> Iterator[_El]:
    p = node.parent
    while p is not None:
        yield p
        p = p.parent


def _media_applies(query: str) -> Tri:
    """@media для настольного окна ~1000px в светлой теме: да / нет / не знаем (непонятные условия)."""
    q = query.strip().lower()
    if not q:
        return True
    results: list[Tri] = []
    for alternative in _split_top(q, ","):
        negate = alternative.startswith("not ")
        types = set(re.findall(r"(?:^|\s)(screen|print|all|speech|tv|handheld|projection|braille|embossed|aural|tty)\b",
                               alternative))
        verdicts: list[Tri] = []
        if types and not types & {"screen", "all"}:
            verdicts.append(False)
        for feature, value in re.findall(r"\(\s*([\w-]+)\s*:\s*([^)]+)\)", alternative):
            value = value.strip()
            px = _length(value, DEFAULT_FONT_PX)
            if feature in ("max-width", "max-device-width"):
                verdicts.append(None if px is None else px >= VIEWPORT_W)
            elif feature in ("min-width", "min-device-width"):
                verdicts.append(None if px is None else px <= VIEWPORT_W)
            elif feature in ("max-height", "max-device-height"):
                verdicts.append(None if px is None else px >= VIEWPORT_H)
            elif feature in ("min-height", "min-device-height"):
                verdicts.append(None if px is None else px <= VIEWPORT_H)
            elif feature == "prefers-color-scheme":
                verdicts.append(value == "light")
            elif feature == "orientation":
                verdicts.append(value == "landscape")
            else:
                verdicts.append(None)
        if re.search(r"\([^:()]+\)", alternative):  # (hover), (color) и прочие без значения
            verdicts.append(None)
        verdict = _all(iter(verdicts))
        results.append(None if verdict is None else verdict != negate)
    return _any(iter(results))


MAX_NESTING = 3
MAX_NESTED_SELECTOR = 2000


def _nest(selector: str, parent: str, depth: int) -> str:
    """Вложенный CSS (`.a { & .b {…} }`) → обычный селектор. Такие правила неуверенные: могут только прятать.

    Каждый уровень вставляет весь список родительских селекторов, и длина растёт экспоненциально.
    Глубже MAX_NESTING или длиннее лимита контекст предков отбрасывается: правило подходит большему
    числу элементов, а неуверенное правило может только прятать, так что ошибка уходит в безопасную сторону.
    """
    expanded = len(selector) + max(selector.count("&"), 1) * (len(parent) + 6)
    if depth >= MAX_NESTING or expanded > MAX_NESTED_SELECTOR:
        return selector.replace("&", "*")
    return selector.replace("&", f":is({parent})") if "&" in selector else f":is({parent}) {selector}"


def _split_commas(tokens: list[Any]) -> list[list[Any]]:
    groups: list[list[Any]] = [[]]
    for token in tokens:
        if token.type == "literal" and token.value == ",":
            groups.append([])
        else:
            groups[-1].append(token)
    return [g for g in groups if g]


@dataclass
class _Rule:
    parts: list[tuple[str, _Compound]]
    specificity: tuple[int, int, int]
    order: int
    decls: list[tuple[str, str, bool]]
    certain_context: bool = True  # False — внутри @supports, непонятного @media, <template>…
    required: frozenset[str] = frozenset()  # ключи, которые обязаны быть у предков
    # что из правила годится, если применимость не проверить: только прячущее (font-size — по месту)
    hiding: list[tuple[str, str, bool]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.hiding = [
            d for d in self.decls
            if d[0] == "font-size" or d[0].startswith("--") or _hiding_only(d[0], d[1], DEFAULT_FONT_PX)
        ]
        keys: set[str] = set()
        for i in range(len(self.parts) - 1, 0, -1):
            if self.parts[i][0] not in (" ", ">"):
                break  # дальше — братья предков, а не предки
            comp = self.parts[i - 1][1]
            keys |= {*(f".{c.lower()}" for c in comp.classes), *(f"#{x.lower()}" for x in comp.ids)}
            if comp.tag:
                keys.add(comp.tag)
        self.required = frozenset(keys)


class _Stylesheet:
    def __init__(self, sources: list[tuple[str, str, bool]]) -> None:
        self.by_id: dict[str, list[_Rule]] = defaultdict(list)
        self.by_class: dict[str, list[_Rule]] = defaultdict(list)
        self.by_tag: dict[str, list[_Rule]] = defaultdict(list)
        self.universal: list[_Rule] = []
        self._order = 0
        self.budget = [DOCUMENT_STEPS]
        for media, css, certain in sources:
            if (applies := _media_applies(media)) is not False:
                self._walk(css, certain and applies is True)

    def _walk(self, css: str, certain: bool) -> None:
        self._rules(tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True), certain)

    def _rules(self, nodes: Iterable[Any], certain: bool, parent: str | None = None, depth: int = 0) -> None:
        for node in nodes:
            if node.type == "at-rule":
                keyword, content = node.lower_at_keyword, node.content
                if content is None:
                    continue  # @import, @charset… — внешние стили почтовики не грузят
                inner = tinycss2.parse_rule_list(content, skip_comments=True, skip_whitespace=True)
                if keyword == "media":
                    if (applies := _media_applies(tinycss2.serialize(node.prelude))) is not False:
                        self._rules(inner, certain and applies is True, parent, depth)
                elif keyword == "layer":
                    self._rules(inner, certain, parent, depth)
                elif keyword in ("supports", "container", "scope", "document", "-moz-document", "starting-style"):
                    self._rules(inner, False, parent, depth)  # условие не проверить — такие правила могут только прятать
                continue  # @font-face, @keyframes, @page…
            if node.type != "qualified-rule":
                continue
            selectors = [tinycss2.serialize(part).strip() for part in _split_commas(node.prelude)]
            if parent is not None:
                selectors = [_nest(sel, parent, depth) for sel in selectors]
            body = tinycss2.parse_blocks_contents(node.content, skip_comments=True, skip_whitespace=True)
            self._add(selectors, _declarations_from(body), certain and parent is None)
            nested = [n for n in body if n.type in ("qualified-rule", "at-rule")]
            if nested:
                self._rules(nested, False, ", ".join(selectors), depth + 1)

    def _add(self, selectors: list[str], decls: list[tuple[str, str, bool]], certain: bool) -> None:
        if not decls:
            return
        for selector in selectors:
            parts = _parse_complex(selector)
            if not parts:
                continue
            rule = _Rule(parts, _specificity(parts), self._order, decls, certain)
            self._order += 1
            last = parts[-1][1]
            if last.ids:
                self.by_id[last.ids[0].lower()].append(rule)
            elif last.classes:
                self.by_class[last.classes[0].lower()].append(rule)
            elif last.tag:
                self.by_tag[last.tag].append(rule)
            else:
                self.universal.append(rule)

    def matching(self, el: _El, ancestor_keys: dict[str, int]) -> Iterator[tuple[_Rule, bool]]:
        """Правила, которые могут подходить элементу, и признак «подходит точно»."""
        candidates = [*self.universal, *self.by_tag.get(el.tag, ())]
        if el.id:
            candidates += self.by_id.get(el.id, ())
        for cls in el.classes:
            candidates += self.by_class.get(cls, ())
        seen: set[int] = set()
        exhausted = self.budget[0] <= 0
        for rule in candidates:
            if rule.order in seen or (exhausted and not rule.hiding):
                continue  # бюджет кончился — нужны только правила, способные что-то спрятать
            seen.add(rule.order)
            if not all(ancestor_keys.get(k) for k in rule.required):
                continue  # `.a .b` у элемента, над которым нет `.a`
            hit = _match(rule.parts, el, self.budget) if self.budget[0] > 0 else None
            if hit is not False:
                yield rule, hit is True and rule.certain_context


# ---------------------------------------------------------------- вычисление видимости


@dataclass
class _Frame:
    tag: str
    el: _El
    removed: bool  # структурно скрыт — потомки это не отменят
    countable: bool
    font_px: float
    color: RGBA
    fill: RGBA | None  # -webkit-text-fill-color, если задан
    backdrop: tuple[RGBA, ...] | None  # фон под текстом; None — неизвестен (картинка)
    visibility_hidden: bool
    opacity: float
    variables: dict[str, str]
    details_closed: bool = False

    @property
    def invisible(self) -> bool:
        if self.removed or self.visibility_hidden or self.details_closed or self.font_px < MIN_FONT_PX:
            return True
        paint = self.fill or self.color
        if paint[3] < MIN_OPACITY:
            return True
        if self.backdrop is None:
            return False
        return all(_contrast(_over(paint, bg), bg) < MIN_CONTRAST for bg in self.backdrop)


_VAR = re.compile(r"var\(\s*(--[\w-]+)\s*(?:,((?:[^()]|\([^()]*\))*))?\)")


def _substitute(value: str, variables: dict[str, str]) -> str | None:
    """var(--x, запасное) → значение. Неопределённая переменная без запасного → None (как unset)."""
    for _ in range(16):
        m = _VAR.search(value)
        if not m:
            return value.strip().lower()
        replacement = variables.get(m.group(1))
        if replacement is None:
            if m.group(2) is None:
                return None
            replacement = m.group(2)
        value = value[: m.start()] + replacement + value[m.end() :]
    return None


def _hiding_only(prop: str, value: str, parent_font_px: float) -> bool:
    """Годится ли объявление из правила, применимость которого не проверить: только то, что прячет."""
    if "var(" in value or value.startswith("\x00"):
        return False
    if prop == "display":
        return value == "none"
    if prop == "visibility":
        return value in ("hidden", "collapse")
    if prop in ("opacity", "zoom"):
        try:
            return _num(value, 1.0) <= MIN_OPACITY
        except ValueError:
            return False
    if prop == "font-size":
        return _font_px(value, parent_font_px) < MIN_FONT_PX
    if prop in ("color", "-webkit-text-fill-color"):
        c = parse_color(value)
        return c is not None and c[3] < MIN_OPACITY
    return (prop, value) in {("mso-hide", "all"), ("content-visibility", "hidden")}


def _transform_hides(value: str, em: float) -> bool:
    for name, args in re.findall(r"([\w-]+)\(([^()]*)\)", value):
        nums = [a for a in re.split(r"[\s,]+", args.strip()) if a]
        name = name.lower()
        try:
            if name.startswith("scale"):
                if any(abs(_num(n, 1.0)) <= 0.05 for n in nums if re.fullmatch(r"-?[\d.]+%?", n)):
                    return True
            elif name == "matrix" and len(nums) == 6:
                a, b, c, d, e, f = (float(n) for n in nums)
                if abs(a * d - b * c) <= 0.01 or max(abs(e), abs(f)) >= FAR_PX * 3 or min(e, f) <= -FAR_PX:
                    return True
            elif name.startswith("translate"):
                for n in nums:
                    px = _length(n, em)
                    if px is not None and (px <= -FAR_PX or px >= FAR_PX * 3):
                        return True
            elif name in ("rotatex", "rotatey") and nums:
                m = re.fullmatch(r"(-?[\d.]+)(deg|turn|rad)?", nums[0])
                if m:
                    deg = float(m.group(1)) * {"deg": 1.0, "turn": 360.0, "rad": 57.29577951308232, None: 1.0}[m.group(2)]
                    if abs((deg % 180) - 90) <= 3:
                        return True
        except ValueError:
            continue
    return False


def _clip_hides(clip: str | None, clip_path: str | None, em: float) -> bool:
    if clip and (m := re.search(r"rect\(([^)]*)\)", clip)):
        vals = [None if v == "auto" else _length(v, em) for v in re.split(r"[\s,]+", m.group(1).strip()) if v]
        if len(vals) == 4:
            top, right, bottom, left = vals
            if (top is not None and bottom is not None and bottom - top <= 2) or (
                left is not None and right is not None and right - left <= 2
            ):
                return True
    if clip_path:
        try:
            if m := re.search(r"inset\(([^)]*)\)", clip_path):
                for v in m.group(1).split():
                    if v.endswith("%") and _num(v, 100) >= 50:
                        return True
                    if (px := _length(v, em)) is not None and px >= FAR_PX:
                        return True
            if m := re.search(r"(?:circle|ellipse)\(\s*([^\s)]+)", clip_path):
                r = m.group(1)
                if r.endswith("%") and _num(r, 100) <= 0.5 or (px := _length(r, em)) is not None and px <= 1:
                    return True
        except ValueError:
            pass
        if m := re.search(r"polygon\(([^)]*)\)", clip_path):
            if len({p.strip() for p in m.group(1).split(",")}) <= 2:
                return True
    return False


def _backdrop(
    color_value: str | None, image_value: str | None, bgcolor_attr: str | None, parent: tuple[RGBA, ...] | None
) -> tuple[RGBA, ...] | None:
    if image_value and image_value != "none" and image_value not in _RESET:
        if "gradient(" in image_value:
            inner = image_value[image_value.find("(") + 1 : image_value.rfind(")")]
            stops = []
            for stop in _split_top(inner, ","):
                tokens = _split_top(stop)
                if tokens and (c := parse_color(tokens[0])):
                    stops.append(c)
            if not stops:
                return None
            base = parent[0] if parent else _WHITE
            return tuple(_over(c, base) for c in stops)
        # картинка может не загрузиться (почтовики их блокируют) — тогда виден цвет под ней или фон
        # родителя; белый текст на «картинке» поверх белой страницы считаем невидимым
    color = parse_color(color_value) or parse_color(bgcolor_attr)
    if color is None or color[3] < MIN_OPACITY:
        return parent
    if color[3] >= 0.99:
        return (color,)
    return tuple(_over(color, bg) for bg in parent) if parent else None


class _Parser(HTMLParser):
    def __init__(self, styles: _Stylesheet) -> None:
        super().__init__(convert_charrefs=True)
        self.styles = styles
        root = _El("#root", {}, None)
        self.stack: list[_Frame] = [
            _Frame("#root", root, False, True, DEFAULT_FONT_PX, _BLACK, None, (_WHITE,), False, 1.0, {})
        ]
        self.out: list[str] = []
        self.hidden_chars = 0
        self._href: str | None = None
        self.elements = 0
        # сколько открытых предков несут ключ (.класс, #id, тег) — для отсева правил без перебора предков
        self.ancestor_keys: dict[str, int] = defaultdict(int)

    def _push(self, frame: _Frame) -> None:
        self.stack.append(frame)
        for key in frame.el.keys:
            self.ancestor_keys[key] += 1

    def _pop(self) -> _Frame:
        frame = self.stack.pop()
        for key in frame.el.keys:
            self.ancestor_keys[key] -= 1
        return frame

    def _cascade(self, el: _El, inline: str, parent: _Frame) -> dict[str, str]:
        best: dict[str, tuple[tuple[object, ...], str]] = {}

        def offer(prop: str, value: str, key: tuple[object, ...]) -> None:
            if prop not in best or key > best[prop][0]:  # type: ignore[operator]
                best[prop] = (key, value)

        for rule, certain in self.styles.matching(el, self.ancestor_keys):
            for prop, value, important in rule.decls if certain else rule.hiding:
                if not certain and prop == "font-size" and not _hiding_only(prop, value, parent.font_px):
                    continue
                offer(prop, value, (important, False, rule.specificity, rule.order))
        for n, (prop, value, important) in enumerate(declarations(inline)):
            offer(prop, value, (important, True, (0, 0, 0), n))
        return {prop: value for prop, (_, value) in best.items()}

    def _frame_for(self, tag: str, attrs: list[tuple[str, str | None]]) -> _Frame:
        parent = self.stack[-1]
        a = {k.lower(): (v or "") for k, v in attrs}
        siblings = parent.el.children
        el = _El(tag, a, parent.el, len(siblings), parent.el.type_counts.get(tag, 0))
        parent.el.type_counts[tag] = el.type_index + 1
        siblings.append(el)
        self.elements += 1
        if self.elements > MAX_ELEMENTS:
            return replace(parent, tag=tag, el=el, removed=True, details_closed=False)
        decls = self._cascade(el, a.get("style", ""), parent)

        variables = parent.variables
        if own := {k: v for k, v in decls.items() if k.startswith("--")}:
            variables = {**parent.variables, **own}

        def get(prop: str) -> str | None:
            value = decls.get(prop)
            if value is None:
                return None
            if value.startswith("\x00"):
                _, shorthand, raw = value.split("\x00", 2)
                resolved = _substitute(raw, variables)
                return None if resolved is None else dict(_expand(shorthand, resolved)).get(prop)
            return _substitute(value, variables) if "var(" in value else value

        # размер шрифта
        fs = get("font-size")
        if fs:
            font_px = _font_px(fs, parent.font_px)
        elif tag == "font" and a.get("size", "").strip() in _FONT_TAG_SIZES:
            font_px = _FONT_TAG_SIZES[a["size"].strip()]
        elif tag in ("small", "sub", "sup"):
            font_px = parent.font_px * 0.83
        elif tag == "big":
            font_px = parent.font_px * 1.2
        else:
            font_px = parent.font_px

        # цвет текста и фон под ним
        color_value = get("color") or a.get("color") or (a.get("text") if tag == "body" else None)
        color = parent.color
        if color_value == "initial":
            color = _BLACK
        elif color_value and color_value not in _RESET and color_value != "currentcolor":
            color = parse_color(color_value) or parent.color
        fill_value = get("-webkit-text-fill-color")
        fill = parent.fill
        if fill_value in ("currentcolor", "initial"):
            fill = None
        elif fill_value and fill_value not in _RESET:
            fill = parse_color(fill_value) or parent.fill
        backdrop = _backdrop(
            get("background-color"),
            get("background-image") or (f"url({a['background']})" if a.get("background") else None),
            a.get("bgcolor"),
            parent.backdrop,
        )

        visibility = get("visibility")
        if visibility in ("hidden", "collapse"):
            visibility_hidden = True
        elif visibility in ("visible", "initial"):
            visibility_hidden = False
        else:
            visibility_hidden = parent.visibility_hidden

        opacity = parent.opacity
        for prop in ("opacity", "zoom"):
            if (v := get(prop)) and v not in _RESET and v != "normal":
                try:
                    opacity *= min(max(_num(v, 1.0), 0.0), 1.0)
                except ValueError:
                    pass
        if (f := get("filter")) and (m := re.search(r"opacity\(\s*([\d.]+%?)\s*\)", f)):
            opacity *= min(_num(m.group(1), 1.0), 1.0)

        em = font_px

        def length(prop: str) -> float | None:
            return _length(get(prop), em)

        clipped = get("overflow-x") in ("hidden", "clip") or get("overflow-y") in ("hidden", "clip")
        tiny_box = any(
            ((px := length(p)) is not None and px <= 2) or get(p) in ("0%", "0")
            for p in ("height", "max-height", "width", "max-width")
        )
        if (lh := get("line-height")) and not get("height"):
            unitless = re.fullmatch(r"[\d.]+", lh)
            lh_px = float(lh) * em if unitless else _length(lh, em, em)
            tiny_box = tiny_box or (lh_px is not None and lh_px <= 2)
        position = get("position") or "static"
        offsets = [length(p) for p in ("left", "top", "right", "bottom")] if position != "static" else []
        indent = length("text-indent")
        offscreen = (
            any(v is not None and (v <= -FAR_PX or v >= FAR_PX * 3) for v in offsets)
            or any(v is not None and v <= -FAR_PX for v in (length("margin-left"), length("margin-top")))
            or (indent is not None and indent <= -FAR_PX)
        )
        transform = " ".join(
            filter(None, [
                get("transform"),
                f"translate({get('translate')})" if get("translate") else None,
                f"scale({get('scale')})" if get("scale") else None,
            ])
        )

        removed = (
            parent.removed
            or tag in _NOT_RENDERED
            or "hidden" in a
            or (tag == "dialog" and "open" not in a)
            or (parent.details_closed and tag != "summary")
            or get("display") == "none"
            or get("mso-hide") == "all"
            or get("content-visibility") == "hidden"
            or opacity <= MIN_OPACITY
            or (clipped and tiny_box)
            or offscreen
            or (bool(transform) and _transform_hides(transform, em))
            or _clip_hides(get("clip"), get("clip-path"), em)
        )
        return _Frame(
            tag=tag,
            el=el,
            removed=removed,
            countable=parent.countable and tag not in _UNCOUNTED,
            font_px=font_px,
            color=color,
            fill=fill,
            backdrop=backdrop,
            visibility_hidden=visibility_hidden,
            opacity=opacity,
            variables=variables,
            details_closed=tag == "details" and "open" not in a,
        )

    # -- события парсера --------------------------------------------------------
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        frame = self._frame_for(tag, attrs)
        if tag not in _VOID:
            self._push(frame)
        if frame.removed:
            return
        if tag == "br":
            self.out.append("\n")
        elif tag in _BLOCK:
            self.out.append("\n• " if tag == "li" else "\n")
        elif tag == "a":
            self._href = dict(attrs).get("href")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID or not any(f.tag == tag for f in self.stack[1:]):
            return  # лишний закрывающий тег
        while self.stack[-1].tag != tag:
            self._pop()
        closed = self._pop()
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


# внутри них <style> браузер не применяет (инертный или «сырой» текст) — или мы в этом не уверены
_INERT = {"template", "noscript", "noembed", "noframes", "iframe", "svg", "math", "object", "xmp", "textarea", "title"}


class _StyleCollector(HTMLParser):
    """Первый проход: все <style> документа (браузер применяет их, где бы они ни стояли).

    Источник, применимость которого сомнительна (внутри <template>, нестандартный type),
    помечается «непроверенным»: его правила смогут только прятать.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sources: list[tuple[str, str, bool]] = []
        self._style: tuple[str, bool] | None = None
        self._inert = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _INERT:
            self._inert += 1
        elif tag == "style":
            a = dict(attrs)
            css_type = (a.get("type") or "text/css").strip().lower() in ("", "text/css")
            self._style = (a.get("media") or "", css_type and not self._inert)

    def handle_endtag(self, tag: str) -> None:
        if tag in _INERT:
            self._inert = max(self._inert - 1, 0)
        elif tag == "style":
            self._style = None

    def handle_data(self, data: str) -> None:
        if self._style is not None:
            media, certain = self._style
            self.sources.append((media, data, certain))


@dataclass(frozen=True)
class HtmlText:
    text: str
    hidden_chars: int  # сколько символов текста было спрятано вёрсткой


_INVISIBLE_CHARS = re.compile("[\\u200b-\\u200f\\u2060-\\u2064\\ufeff\\u00ad\\u034f\\u180e]")


def html_to_text(html: str) -> HtmlText:
    html = html[:MAX_HTML_CHARS]
    collector = _StyleCollector()
    collector.feed(html)
    collector.close()
    parser = _Parser(_Stylesheet(collector.sources))
    parser.feed(html)
    parser.close()
    text = _INVISIBLE_CHARS.sub("", "".join(parser.out))  # zero-width: ими дробят слова-триггеры
    text = re.sub(r"[ \t\r\f\v\xa0]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return HtmlText(text.strip(), parser.hidden_chars)
