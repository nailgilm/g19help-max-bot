#!/usr/bin/env python3
"""PNG renderer for replacement bulletins."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from render_cards import (
    CARD_GAP, CARD_PADDING, HEADER_HEIGHT, HEIGHT, ITEM_HEIGHT, PAGE_PADDING, WIDTH,
    card_height, classes_of, collect, paginate, replacement_details, text,
)


FONT_REGULAR = ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "C:/Windows/Fonts/arial.ttf")
FONT_BOLD = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "C:/Windows/Fonts/arialbd.ttf")


@lru_cache(maxsize=32)
def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    for candidate in FONT_BOLD if bold else FONT_REGULAR:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    raise RuntimeError("A Cyrillic TrueType font is required")


def draw_logo(draw: ImageDraw.ImageDraw) -> None:
    yellow = "#ffe600"
    draw.rectangle((56, 39, 126, 109), outline=yellow, width=9)
    draw.line((103, 39, 103, 70, 126, 70), fill=yellow, width=9, joint="curve")


def render_page(cards: list[dict[str, Any]], target_date: str, page: int, total: int, path: Path) -> None:
    image = Image.new("RGB", (WIDTH, HEIGHT), "#edf3f8")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, WIDTH, 148), fill="#123b67")
    draw_logo(draw)
    draw.text((154, 39), "ЗАМЕНЫ", font=font(42, True), fill="#ffffff")
    day, month, year = target_date.split("-")[2], target_date.split("-")[1], target_date.split("-")[0]
    draw.text((154, 88), f"{day}.{month}.{year}", font=font(28), fill="#bcd5ed")
    marker = f"{page}/{total}"
    marker_box = draw.textbbox((0, 0), marker, font=font(28, True))
    draw.text((1024 - (marker_box[2] - marker_box[0]), 60), marker, font=font(28, True), fill="#ffffff")
    y = HEADER_HEIGHT
    for card in cards:
        height = card_height(card)
        draw.rounded_rectangle((PAGE_PADDING, y, WIDTH - PAGE_PADDING, y + height), radius=24,
                               fill="#ffffff", outline="#d5e0ea", width=2)
        draw.rounded_rectangle((PAGE_PADDING, y, PAGE_PADDING + 10, y + height), radius=5, fill="#ffe600")
        teacher_label = card["teacher"].upper() + (" · ПРОДОЛЖЕНИЕ" if card.get("continued") else "")
        draw.text((PAGE_PADDING + CARD_PADDING, y + 19), teacher_label, font=font(30, True), fill="#14253d")
        if card["reason"]:
            reason_font = font(22)
            box = draw.textbbox((0, 0), card["reason"], font=reason_font)
            draw.text((WIDTH - PAGE_PADDING - CARD_PADDING - (box[2] - box[0]), y + 23),
                      card["reason"], font=reason_font, fill="#68798b")
        draw.line((PAGE_PADDING + CARD_PADDING, y + 82, WIDTH - PAGE_PADDING - CARD_PADDING, y + 82),
                  fill="#e4ebf1", width=2)
        item_y = y + 102
        for index, record in enumerate(card["records"]):
            lesson = int(record.get("replacementLesson") or record.get("lesson") or 0)
            draw.ellipse((PAGE_PADDING + 29, item_y + 3, PAGE_PADDING + 79, item_y + 53), fill="#eaf1f7")
            number_font = font(25, True)
            number = str(lesson)
            number_box = draw.textbbox((0, 0), number, font=number_font)
            draw.text((PAGE_PADDING + 54 - (number_box[2] - number_box[0]) / 2, item_y + 9),
                      number, font=number_font, fill="#123b67")
            subject = text(record.get("subject")) or "Предмет не указан"
            draw.text((PAGE_PADDING + 96, item_y), f"{classes_of(record)} · {subject}",
                      font=font(27, True), fill="#14253d")
            detail, room, color = replacement_details(record)
            detail_value = f"→ {detail}" if text(record.get("replacementType") or "teacher") == "teacher" else detail
            if room:
                detail_value += f" · каб. {room}"
            draw.text((PAGE_PADDING + 96, item_y + 40), detail_value, font=font(24), fill=color)
            if index + 1 < len(card["records"]):
                draw.line((PAGE_PADDING + 96, item_y + 80, WIDTH - PAGE_PADDING - CARD_PADDING, item_y + 80),
                          fill="#edf2f6", width=2)
            item_y += ITEM_HEIGHT
        y += height + CARD_GAP
    footer_font = font(20)
    footer = "Расписание Гимназии №19 · rasp.gymn19.ru"
    draw.text((56, HEIGHT - 45), footer, font=footer_font, fill="#718195")
    right = "Сформировано автоматически"
    right_box = draw.textbbox((0, 0), right, font=footer_font)
    draw.text((1024 - (right_box[2] - right_box[0]), HEIGHT - 45), right, font=footer_font, fill="#718195")
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, "PNG", optimize=True)


def render(data: dict[str, Any], output: Path, target_date: str) -> list[Path]:
    pages = paginate(collect(data, target_date))
    result: list[Path] = []
    for index, cards in enumerate(pages, 1):
        path = output / f"replacements-{target_date}-page-{index}.png"
        render_page(cards, target_date, index, len(pages), path)
        result.append(path)
    return result
