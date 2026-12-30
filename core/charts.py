"""
Графики статистики продаж (Pillow).

На картинке от 1 до 4 величин: продажи (шт), выручка (после комиссии Playerok),
траты на поднятия и «чистыми» (выручка минус возвраты, Премиум и поднятия). Рублёвые величины
рисуются вместе в одной панели на общей шкале, «Продажи, шт» — в отдельной верхней
панели с общей осью времени (всего не более двух панелей). Где данных нет (None) —
заштрихованная область «нет данных». Тёмно-синий фон с огоньками, шапка
«Seal Playerok Bot» и, по желанию, ник аккаунта.

Pillow импортируется только при рисовании: без него бот работает, а кнопка
графика сообщает, что библиотеки нет.
"""
import io
import math
import os
import random
from datetime import datetime, timedelta, timezone

import paths


SCALE = 2                       # рисуем в 2 раза крупнее и уменьшаем — сглаживание
WIDTH, HEIGHT = 1280, 900

# Цвета (тёмная тема)
BG_TOP = (9, 18, 44)
BG_BOTTOM = (8, 26, 66)
GLOW = (40, 120, 255)
BOKEH = (150, 215, 255)
SURFACE = (11, 21, 46)          # #0b152e — фон панелей
SURFACE_ALPHA = 215             # панели чуть прозрачные — огоньки фона едва видны
BORDER = (140, 190, 255, 40)
GRID = (34, 50, 86)
BASELINE = (72, 92, 132)
INK = (239, 239, 239)
INK_SECONDARY = (156, 163, 175)
SERIES_COUNT = (51, 140, 237)    # #338ced
SERIES_SUM = (231, 102, 36)      # #e76624
SERIES_RAISES = (152, 135, 239)  # #9887ef
SERIES_NET = (0, 168, 136)       # #00a888
# Цвет закреплён за величиной. Рублёвые величины хорошо различимы
# на фоне панели — их можно ставить вместе в одну панель.
METRIC_STYLES = {
    "count": {"name": "Продажи", "unit": "шт", "color": SERIES_COUNT, "integer": True},
    "sum": {"name": "Выручка", "unit": "₽", "color": SERIES_SUM, "integer": False},
    "raises": {"name": "Поднятия", "unit": "₽", "color": SERIES_RAISES, "integer": False},
    "net": {"name": "Чистыми", "unit": "₽", "color": SERIES_NET, "integer": False},
}
EMPTY_TEXTS = {
    "count": "Нет продаж за этот период",
    "sum": "Нет продаж за этот период",
    "raises": "Бот не тратил на поднятия в этот период",
    "net": "Ни продаж, ни трат за этот период",
}

FONT_REGULAR = os.path.join(paths.FONTS_DIR, "DejaVuSans.ttf")
FONT_BOLD = os.path.join(paths.FONTS_DIR, "DejaVuSans-Bold.ttf")
AVATAR_FILE = os.path.join(paths.BOT_IMAGES_DIR, "chart_avatar.jpg")

BOT_TITLE = "Seal Playerok Bot"


# Выбор в меню графика: какие величины рисовать и показывать ли ник аккаунта
PREFS_FILE = paths.CHART_PREFS_FILE
DEFAULT_PREFS = {"metrics": ["count", "sum", "net"], "show_account": True}
MAX_METRICS = 4


def load_prefs() -> dict:
    import json
    prefs = dict(DEFAULT_PREFS)
    try:
        with open(PREFS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return prefs
    if isinstance(raw, dict):
        metrics = [m for m in raw.get("metrics") or [] if m in METRIC_STYLES]
        metrics = list(dict.fromkeys(metrics))[:MAX_METRICS]
        if metrics:
            prefs["metrics"] = metrics
        if isinstance(raw.get("show_account"), bool):
            prefs["show_account"] = raw["show_account"]
    return prefs


def save_prefs(prefs: dict) -> None:
    import json
    os.makedirs(os.path.dirname(PREFS_FILE), exist_ok=True)
    tmp = PREFS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"metrics": prefs["metrics"], "show_account": bool(prefs["show_account"])}, f, ensure_ascii=False)
    os.replace(tmp, PREFS_FILE)


def toggle_metric(prefs: dict, key: str) -> str | None:
    """Включает/выключает величину. Возвращает текст ошибки, если нельзя."""
    metrics = list(prefs["metrics"])
    if key in metrics:
        if len(metrics) == 1:
            return "Оставьте хотя бы одну величину"
        metrics.remove(key)
    else:
        if len(metrics) >= MAX_METRICS:
            return f"Можно выбрать не больше {MAX_METRICS} величин — сначала снимите одну"
        metrics.append(key)
    # порядок как в меню, чтобы цвета и панели не зависели от порядка нажатий
    prefs["metrics"] = [m for m in METRIC_STYLES if m in metrics]
    return None


class ChartUnavailable(Exception):
    """Pillow не установлен."""


def _pil():
    try:
        from PIL import Image, ImageChops, ImageDraw, ImageFont
    except ImportError as e:
        raise ChartUnavailable(
            "Для графиков нужна библиотека Pillow. Она ставится сама при запуске бота, "
            "или вручную: pip install pillow"
        ) from e
    return Image, ImageChops, ImageDraw, ImageFont


def is_available() -> bool:
    try:
        _pil()
        return True
    except ChartUnavailable:
        return False


# ---------------------------------------------------------------------------
# Текст и числа
# ---------------------------------------------------------------------------

def _supported(ch: str) -> bool:
    code = ord(ch)
    return (
        0x20 <= code <= 0x7E
        or 0xA0 <= code <= 0x24F
        or 0x400 <= code <= 0x4FF
        or 0x2010 <= code <= 0x2027
        or 0x2030 <= code <= 0x203A
        or ch in "₽№←↑→↓−"
    )


def clean_text(text: str) -> str:
    """Убирает символы, которых нет в шрифте (смайлики и т.п.), чтобы не было квадратиков."""
    cleaned = "".join(ch if _supported(ch) else " " for ch in str(text or ""))
    return " ".join(cleaned.split())


def format_int(value: float) -> str:
    return f"{int(round(value)):,}".replace(",", " ")


def format_money(value: float) -> str:
    value = round(float(value), 2)
    if abs(value - round(value)) < 0.005:
        return format_int(value)
    whole, frac = f"{value:,.2f}".split(".")
    return whole.replace(",", " ") + "," + frac


def nice_ticks(max_value: float, integer: bool, count: int = 4) -> list[float]:
    """Круглые деления шкалы от 0 до чуть больше максимума."""
    if max_value <= 0:
        max_value = 1.0 if integer else 100.0
    raw = max_value / count
    magnitude = 10 ** math.floor(math.log10(raw))
    step = magnitude
    for factor in (1, 2, 2.5, 5, 10):
        step = factor * magnitude
        if step >= raw:
            break
    if integer:
        step = max(1, math.ceil(step))
    top = step * math.ceil(max_value / step)
    ticks = []
    value = 0.0
    while value <= top + step * 1e-9:
        ticks.append(round(value, 6))
        value += step
    return ticks


def nice_range(low: float, high: float, integer: bool, count: int = 4) -> list[float]:
    """Деления шкалы, включающие 0, от минимума (если он отрицательный) до максимума."""
    low, high = min(0.0, low), max(0.0, high)
    if low == 0 and high == 0:
        return nice_ticks(0, integer, count)
    if low == 0:
        return nice_ticks(high, integer, count)
    span = high - low
    raw = span / count
    magnitude = 10 ** math.floor(math.log10(raw))
    step = magnitude
    for factor in (1, 2, 2.5, 5, 10):
        step = factor * magnitude
        if step >= raw:
            break
    if integer:
        step = max(1, math.ceil(step))
    bottom = step * math.floor(low / step)
    top = step * math.ceil(high / step)
    ticks, value = [], bottom
    while value <= top + step * 1e-9:
        ticks.append(round(value, 6))
        value += step
    return ticks


def label_indices(n: int, max_labels: int = 12) -> list[int]:
    """Какие подписи оси X показывать, чтобы они не налезали друг на друга."""
    if n <= 0:
        return []
    step = max(1, math.ceil(n / max_labels))
    indices = list(range(0, n, step))
    if n - 1 not in indices:
        # последняя подпись всегда видна; если она близко к предыдущей — заменяет её
        if n - 1 - indices[-1] < step and len(indices) > 1:
            indices[-1] = n - 1
        else:
            indices.append(n - 1)
    return indices


# ---------------------------------------------------------------------------
# Рисование
# ---------------------------------------------------------------------------

class _Canvas:
    def __init__(self):
        Image, ImageChops, ImageDraw, ImageFont = _pil()
        self.Image, self.ImageChops, self.ImageDraw, self.ImageFont = Image, ImageChops, ImageDraw, ImageFont
        self.w, self.h = WIDTH * SCALE, HEIGHT * SCALE
        self.img = Image.new("RGBA", (self.w, self.h), BG_TOP + (255,))
        self._fonts: dict[tuple[bool, int], object] = {}
        self._gradient_background()
        self.draw = ImageDraw.Draw(self.img, "RGBA")

    def s(self, value: float) -> int:
        return int(round(value * SCALE))

    def font(self, size: int, bold: bool = False):
        key = (bold, size)
        if key not in self._fonts:
            path = FONT_BOLD if bold else FONT_REGULAR
            try:
                self._fonts[key] = self.ImageFont.truetype(path, self.s(size))
            except OSError:
                try:
                    self._fonts[key] = self.ImageFont.load_default(size=self.s(size))
                except TypeError:
                    self._fonts[key] = self.ImageFont.load_default()
        return self._fonts[key]

    def _gradient_background(self):
        """Тёмно-синий градиент, мягкие пятна света и размытые «огоньки» — слабо, чтобы не мешать данным."""
        from PIL import ImageFilter

        top, bottom = BG_TOP, BG_BOTTOM
        column = self.Image.new("RGBA", (1, self.h))
        for y in range(self.h):
            t = y / max(1, self.h - 1)
            column.putpixel((0, y), tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)) + (255,))
        self.img = column.resize((self.w, self.h))

        # Рисуем эффекты в уменьшенном слое: размытие дешевле, а мягкость та же
        k = 4
        sw, sh = self.w // k, self.h // k
        rng = random.Random(1717)

        glow = self.Image.new("L", (sw, sh), 0)
        gd = self.ImageDraw.Draw(glow)
        for cx, cy, r, a in ((0.85, 0.0, 0.42, 150), (0.1, 1.0, 0.4, 110), (0.5, 0.45, 0.55, 40)):
            gd.ellipse((sw * cx - sw * r, sh * cy - sw * r, sw * cx + sw * r, sh * cy + sw * r), fill=a)
        glow = glow.filter(ImageFilter.GaussianBlur(sw * 0.12))
        tint = self.Image.new("RGBA", (sw, sh), GLOW + (0,))
        tint.putalpha(glow)
        self.img.alpha_composite(tint.resize((self.w, self.h), self.Image.BILINEAR))

        # Огоньки: крупные размытые и мелкие чёткие
        soft = self.Image.new("L", (sw, sh), 0)
        sd = self.ImageDraw.Draw(soft)
        for _ in range(26):
            x, y = rng.uniform(0, sw), rng.uniform(0, sh)
            r = rng.uniform(2.5, 7)
            sd.ellipse((x - r, y - r, x + r, y + r), fill=rng.randint(40, 110))
        soft = soft.filter(ImageFilter.GaussianBlur(2.2))
        sparks = self.Image.new("L", (self.w, self.h), 0)
        pd = self.ImageDraw.Draw(sparks)
        for _ in range(70):
            x, y = rng.uniform(0, self.w), rng.uniform(0, self.h)
            r = rng.uniform(1.2, 3.2) * SCALE / 2
            pd.ellipse((x - r, y - r, x + r, y + r), fill=rng.randint(70, 170))
        sparks = sparks.filter(ImageFilter.GaussianBlur(1.2))
        lights = self.ImageChops.lighter(soft.resize((self.w, self.h), self.Image.BILINEAR), sparks)
        layer = self.Image.new("RGBA", (self.w, self.h), BOKEH + (0,))
        layer.putalpha(lights)
        self.img.alpha_composite(layer)

    def text(self, xy, text, size, fill=INK, bold=False, anchor="la"):
        self.draw.text((self.s(xy[0]), self.s(xy[1])), text, font=self.font(size, bold), fill=fill, anchor=anchor)

    def text_width(self, text, size, bold=False) -> float:
        return self.draw.textlength(text, font=self.font(size, bold)) / SCALE

    def fit(self, text, size, max_width, bold=False) -> str:
        if self.text_width(text, size, bold) <= max_width:
            return text
        while text and self.text_width(text + "…", size, bold) > max_width:
            text = text[:-1]
        return text.rstrip() + "…"

    def rounded(self, box, radius, fill, outline=None):
        x0, y0, x1, y1 = (self.s(v) for v in box)
        self.draw.rounded_rectangle((x0, y0, x1, y1), radius=self.s(radius), fill=fill,
                                    outline=outline, width=self.s(1) if outline else 0)

    def avatar(self, xy, size):
        if not os.path.exists(AVATAR_FILE):
            return False
        try:
            photo = self.Image.open(AVATAR_FILE).convert("RGBA")
        except Exception:
            return False
        w, h = photo.size
        side = min(w, h)
        top = max(0, int((h - side) * 0.25))
        photo = photo.crop(((w - side) // 2, top, (w - side) // 2 + side, top + side))
        d = self.s(size)
        photo = photo.resize((d, d), self.Image.LANCZOS)
        mask = self.Image.new("L", (d, d), 0)
        self.ImageDraw.Draw(mask).ellipse((0, 0, d - 1, d - 1), fill=255)
        ring = self.s(2)
        x, y = self.s(xy[0]), self.s(xy[1])
        self.draw.ellipse((x - ring, y - ring, x + d + ring, y + d + ring), fill=SERIES_COUNT + (255,))
        self.img.paste(photo, (x, y), mask)
        return True

    def png(self) -> bytes:
        final = self.img.resize((WIDTH, HEIGHT), self.Image.LANCZOS).convert("RGB")
        buffer = io.BytesIO()
        final.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()


def _segments(values: list) -> list[tuple[int, int]]:
    """Непрерывные участки с данными: [(начало, конец), ...] включительно."""
    runs, start = [], None
    for i, v in enumerate(values):
        if v is not None and start is None:
            start = i
        if v is None and start is not None:
            runs.append((start, i - 1))
            start = None
    if start is not None:
        runs.append((start, len(values) - 1))
    return runs


def _gaps(values_list: list[list]) -> list[tuple[int, int]]:
    """Участки, где нет данных ни у одной величины панели."""
    n = len(values_list[0]) if values_list else 0
    merged = [None if all(vals[i] is None for vals in values_list) else 0 for i in range(n)]
    runs, start = [], None
    for i, v in enumerate(merged):
        if v is None and start is None:
            start = i
        if v is not None and start is not None:
            runs.append((start, i - 1))
            start = None
    if start is not None:
        runs.append((start, n - 1))
    return runs


def _hatch(c: _Canvas, box, label: str | None):
    """Заштрихованная область «нет данных»."""
    x0, y0, x1, y1 = (c.s(v) for v in box)
    w, h = max(1, x1 - x0), max(1, y1 - y0)
    layer = c.Image.new("RGBA", (w, h), (255, 255, 255, 8))
    d = c.ImageDraw.Draw(layer)
    step = c.s(14)
    for x in range(-h, w, step):
        d.line((x, h, x + h, 0), fill=(255, 255, 255, 22), width=c.s(1.2))
    c.img.alpha_composite(layer, dest=(x0, y0))
    c.draw = c.ImageDraw.Draw(c.img, "RGBA")
    if label and (box[2] - box[0]) >= c.text_width(label, 15) + 16:
        c.text(((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), label, 15, fill=INK_SECONDARY, anchor="mm")


def _panel(c: _Canvas, box, metrics: list[dict], labels: list[str], show_x_labels: bool,
           no_data_text: str = "нет данных"):
    """
    Панель с 1–2 величинами одной единицы. metrics: [{key, values}], values — числа или None.
    """
    x0, y0, x1, y1 = box
    c.rounded(box, 18, SURFACE + (SURFACE_ALPHA,), outline=BORDER)
    styles = [METRIC_STYLES[m["key"]] for m in metrics]
    unit = styles[0]["unit"]
    integer = all(st["integer"] for st in styles)
    fmt = format_int if integer else format_money

    # Шапка панели: цветная метка + название + итог периода по каждой величине
    if len(metrics) >= 4:
        name_size, total_size, item_gap, name_gap = 14, 13, 14, 6
    elif len(metrics) >= 3:
        name_size, total_size, item_gap, name_gap = 16, 15, 20, 8
    else:
        name_size, total_size, item_gap, name_gap = 19, 17, 34, 12
    hx = x0 + 24
    for m, st in zip(metrics, styles):
        known = [v for v in m["values"] if v is not None]
        total = f"{fmt(sum(known))} {st['unit']}" if known else "нет данных"
        c.draw.ellipse((c.s(hx), c.s(y0 + 25), c.s(hx + 12), c.s(y0 + 37)), fill=st["color"] + (255,))
        name = f"{st['name']}, {st['unit']}" if len(metrics) == 1 else st["name"]
        y_name = y0 + (23 if len(metrics) >= 4 else (22 if len(metrics) >= 3 else 20))
        y_tot = y0 + (24 if len(metrics) >= 4 else (23 if len(metrics) >= 3 else 22))
        c.text((hx + 18, y_name), name, name_size, fill=INK, bold=True)
        hx += 18 + c.text_width(name, name_size, bold=True) + name_gap
        c.text((hx, y_tot), total, total_size, fill=INK_SECONDARY)
        hx += c.text_width(total, total_size) + item_gap
    if len(metrics) > 1:
        c.text((x1 - 24, y0 + 22), unit, 17, fill=INK_SECONDARY, anchor="ra")

    plot_left, plot_right = x0 + 86, x1 - 30
    plot_top, plot_bottom = y0 + 72, y1 - (44 if show_x_labels else 26)
    known_all = [v for m in metrics for v in m["values"] if v is not None]
    low = min(known_all) if known_all else 0.0
    high = max(known_all) if known_all else 0.0
    # запас сверху/снизу, чтобы пик не упирался в край панели
    ticks = nice_range(low * 1.12, high * 1.12, integer)
    bottom_value, top_value = ticks[0], ticks[-1]
    if top_value == bottom_value:
        top_value = bottom_value + 1

    def ypos(v):
        return plot_bottom - (plot_bottom - plot_top) * ((v - bottom_value) / (top_value - bottom_value))

    n = len(labels)

    def xpos(i):
        if n <= 1:
            return (plot_left + plot_right) / 2
        return plot_left + (plot_right - plot_left) * i / (n - 1)

    half = (plot_right - plot_left) / (2 * max(1, n - 1)) if n > 1 else (plot_right - plot_left) / 2

    # Сетка и шкала
    for tick in ticks:
        y = ypos(tick)
        line_color = BASELINE if tick == 0 else GRID
        c.draw.line((c.s(plot_left), c.s(y), c.s(plot_right), c.s(y)), fill=line_color + (255,),
                    width=c.s(1.5 if tick == 0 else 1))
        if known_all:
            c.text((plot_left - 14, y), fmt(tick), 15, fill=INK_SECONDARY, anchor="rm")

    if show_x_labels:
        for i in label_indices(n, 12 if n <= 31 else 10):
            anchor = "ma"
            if n > 1 and i == 0:
                anchor = "la"
            elif n > 1 and i == n - 1:
                anchor = "ra"
            c.text((xpos(i), plot_bottom + 14), labels[i], 15, fill=INK_SECONDARY, anchor=anchor)

    # «Нет данных»
    for start, end in _gaps([m["values"] for m in metrics]):
        left = max(plot_left, xpos(start) - half)
        right = min(plot_right, xpos(end) + half)
        whole = start == 0 and end == n - 1
        _hatch(c, (left, plot_top - 8, right, plot_bottom), no_data_text if not whole else None)
        if whole:
            c.text(((plot_left + plot_right) / 2, (plot_top + plot_bottom) / 2), no_data_text,
                   17, fill=INK, anchor="mm")
            return

    # Несколько линий, а данных нет только у одной — полоса с подписью сверху участка
    if len(metrics) > 1:
        panel_gaps = _gaps([m["values"] for m in metrics])
        for m, st in zip(metrics, styles):
            for start, end in _gaps([m["values"]]):
                if any(gs <= start and end <= ge for gs, ge in panel_gaps):
                    continue
                left = max(plot_left, xpos(start) - half)
                right = min(plot_right, xpos(end) + half)
                _hatch(c, (left, plot_top - 10, right, plot_top + 16), None)
                label = f"{st['name']}: нет данных"
                if right - left >= c.text_width(label, 14) + 30:
                    cx = (left + right) / 2
                    lw = c.text_width(label, 14)
                    dot = cx - lw / 2 - 12
                    c.draw.ellipse((c.s(dot - 5), c.s(plot_top + 3 - 5), c.s(dot + 5), c.s(plot_top + 3 + 5)),
                                   fill=st["color"] + (255,))
                    c.text((cx, plot_top + 3), label, 14, fill=INK_SECONDARY, anchor="mm")

    if not any(v for v in known_all):
        text = EMPTY_TEXTS[metrics[0]["key"]] if len(metrics) == 1 else "За этот период — нули"
        c.text(((plot_left + plot_right) / 2, (plot_top + plot_bottom) / 2), text, 18, fill=INK_SECONDARY,
               anchor="mm")
        return

    zero_y = ypos(0)
    left_px, top_px = c.s(plot_left), c.s(plot_top)
    width, height = c.s(plot_right) - left_px + 1, c.s(plot_bottom) - top_px + 1
    for index, (m, st) in enumerate(zip(metrics, styles)):
        color = st["color"]
        values = m["values"]
        for start, end in _segments(values):
            points = [(c.s(xpos(i)), c.s(ypos(values[i]))) for i in range(start, end + 1)]
            if len(points) > 1:
                # Заливка до нуля: от полупрозрачного цвета к прозрачному (у последующих линий — мягче)
                strength = 60 if index == 0 else (30 if index == 1 else 18)
                alpha = c.Image.new("L", (1, height))
                for y in range(height):
                    alpha.putpixel((0, y), int(strength * (1 - y / max(1, height - 1))))
                alpha = alpha.resize((width, height))
                mask = c.Image.new("L", (width, height), 0)
                base = c.s(zero_y) - top_px
                polygon = [(points[0][0] - left_px, base)] + [(x - left_px, y - top_px) for x, y in points] + \
                          [(points[-1][0] - left_px, base)]
                c.ImageDraw.Draw(mask).polygon(polygon, fill=255)
                fill_layer = c.Image.new("RGBA", (width, height), color + (0,))
                fill_layer.putalpha(c.ImageChops.multiply(alpha, mask))
                c.img.alpha_composite(fill_layer, dest=(left_px, top_px))
                c.draw = c.ImageDraw.Draw(c.img, "RGBA")
                c.draw.line(points, fill=color + (255,), width=c.s(3), joint="curve")

    # Точки и подпись пика (у нескольких линий — пик только первой, остальные подписаны в шапке)
    radius, ring = 4.5, 2
    for index, (m, st) in enumerate(zip(metrics, styles)):
        values = m["values"]
        known = [(i, v) for i, v in enumerate(values) if v is not None]
        peak = max(known, key=lambda kv: kv[1]) if known else None
        if peak is not None and peak[1] <= 0:
            low_point = min(known, key=lambda kv: kv[1])
            peak = low_point if low_point[1] < 0 else None
        peak_index = peak[0] if peak else None
        isolated = {i for s_, e_ in _segments(values) if s_ == e_ for i in (s_,)}
        show_all = n <= 31
        for i, v in known:
            if not (i == peak_index or i in isolated or (show_all and v != 0)):
                continue
            x, y = c.s(xpos(i)), c.s(ypos(v))
            r = radius + (1.5 if i == peak_index else 0)
            c.draw.ellipse((x - c.s(r + ring), y - c.s(r + ring), x + c.s(r + ring), y + c.s(r + ring)),
                           fill=SURFACE + (255,))
            c.draw.ellipse((x - c.s(r), y - c.s(r), x + c.s(r), y + c.s(r)), fill=st["color"] + (255,))
        if peak_index is None or index > 0:
            continue
        value = values[peak_index]
        px, py = xpos(peak_index), ypos(value)
        f = format_int if st["integer"] else format_money
        label = f"{f(value)} {st['unit']} · {labels[peak_index]}"
        lw = c.text_width(label, 15, bold=True)
        lx = min(max(px, plot_left + lw / 2), plot_right - lw / 2)
        if value >= 0:
            # над точкой, а если там шапка панели — под ней
            ly = py - 14 if py - 14 - 22 >= y0 + 50 else py + 32
        else:
            ly = py + 32 if py + 32 <= plot_bottom else py - 14
        pad_x, pad_y = 8, 5
        c.rounded((lx - lw / 2 - pad_x, ly - 17 - pad_y, lx + lw / 2 + pad_x, ly + pad_y - 1), 8,
                  (8, 14, 30, 235))
        c.text((lx, ly), label, 15, fill=INK, bold=True, anchor="ms")


def _layout(metrics: list[dict]) -> list[list[dict]]:
    """Группирует величины по единицам: «Продажи, шт» в верхней панели, все рублёвые (₽) — в нижней (макс. 2 панели)."""
    count_group = [m for m in metrics if METRIC_STYLES[m["key"]]["unit"] == "шт"]
    rub_group = [m for m in metrics if METRIC_STYLES[m["key"]]["unit"] != "шт"]
    panels: list[list[dict]] = []
    if count_group:
        panels.append(count_group)
    if rub_group:
        panels.append(rub_group)
    return panels


def render_chart(title: str, period_text: str, labels: list[str], metrics: list[dict],
                 top_line: str | None = None, account_name: str | None = None,
                 generated_at: datetime | None = None, no_data_text: str = "нет данных") -> bytes:
    """
    PNG-график. metrics — от 1 до 4 величин: [{"key": "count|sum|raises|net", "values": [...]}],
    в values None означает «нет данных». top_line — строка под итогами (например, топ товар).
    """
    if not 1 <= len(metrics) <= MAX_METRICS:
        raise ValueError(f"Нужно от 1 до {MAX_METRICS} величин")
    for m in metrics:
        if m["key"] not in METRIC_STYLES:
            raise ValueError(f"Неизвестная величина: {m['key']}")
        if len(m["values"]) != len(labels):
            raise ValueError("Длина values должна совпадать с labels")
    c = _Canvas()
    margin = 40

    # Шапка: тюлень + название бота (+ ник), справа — период
    has_avatar = c.avatar((margin, 30), 52)
    head_x = margin + (70 if has_avatar else 0)
    c.text((head_x, 34), BOT_TITLE, 22, fill=INK, bold=True)
    subtitle = "статистика продаж"
    account = clean_text(account_name or "")
    if account:
        subtitle += f" · {account}"
    c.text((head_x, 62), c.fit(subtitle, 16, 560), 16, fill=INK_SECONDARY)
    c.text((WIDTH - margin, 36), clean_text(period_text), 17, fill=INK_SECONDARY, anchor="ra")
    c.text((WIDTH - margin, 62), "время московское", 15, fill=INK_SECONDARY, anchor="ra")

    # Заголовок, итоги выбранных величин, доп. строка
    title = clean_text(title) or "Статистика"
    c.text((margin, 112), c.fit(title, 30, WIDTH - 2 * margin, bold=True), 30, fill=INK, bold=True)
    parts = []
    for m in metrics:
        st = METRIC_STYLES[m["key"]]
        known = [v for v in m["values"] if v is not None]
        f = format_int if st["integer"] else format_money
        parts.append(f"{st['name']}: {f(sum(known))} {st['unit']}" if known else f"{st['name']}: нет данных")
    totals_line = c.fit(" · ".join(parts), 18, WIDTH - 2 * margin)
    c.text((margin, 158), totals_line, 18, fill=INK_SECONDARY)
    top = 200
    if top_line:
        c.text((margin, 186), c.fit(clean_text(top_line), 17, WIDTH - 2 * margin), 17, fill=INK_SECONDARY)
        top = 224

    gap = 18
    bottom = HEIGHT - 52
    panels = _layout(metrics)
    panel_h = (bottom - top - gap * (len(panels) - 1)) / len(panels)
    for index, group in enumerate(panels):
        y0 = top + index * (panel_h + gap)
        _panel(c, (margin, y0, WIDTH - margin, y0 + panel_h), group, labels,
               show_x_labels=index == len(panels) - 1, no_data_text=no_data_text)

    now_msk = datetime.now(timezone(timedelta(hours=3))).replace(tzinfo=None)
    stamp = (generated_at or now_msk).strftime("%d.%m.%Y %H:%M")
    c.text((WIDTH - margin, HEIGHT - 20), f"Сформировано {stamp} МСК", 14, fill=INK_SECONDARY, anchor="rs")
    return c.png()


def render_sales_chart(title: str, period_text: str, labels: list[str], counts: list[int],
                       sums: list[float], generated_at: datetime | None = None,
                       account_name: str | None = None) -> bytes:
    """Продажи и выручка — две панели (как раньше)."""
    return render_chart(title, period_text, labels,
                        [{"key": "count", "values": list(counts)}, {"key": "sum", "values": list(sums)}],
                        account_name=account_name, generated_at=generated_at)
