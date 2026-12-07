#!/usr/bin/env python3
"""Render a phone-friendly replacement bulletin as paginated SVG cards."""

from __future__ import annotations

import argparse
import json
import math
import re
from collections import defaultdict
from datetime import date
from html import escape
from pathlib import Path
from typing import Any


WIDTH = 1080
HEIGHT = 1920
PAGE_PADDING = 56
HEADER_HEIGHT = 184
CARD_GAP = 26
CARD_PADDING = 32
ITEM_HEIGHT = 96


def text(value: Any) -> str:
    return " ".join(str(value or "").split())


def classes_of(record: dict[str, Any]) -> str:
    values = record.get("classNames")
    if not isinstance(values, list):
        values = [record.get("className")]
    return ", ".join(text(value) for value in values if text(value)) or "Класс не указан"


def replacement_details(record: dict[str, Any]) -> tuple[str, str, str]:
    kind = text(record.get("replacementType") or "teacher")
    room = text(record.get("room"))
    if kind == "window":
        return "Окно — занятие не проводится", "", "#a43b42"
    if kind == "late":
        arrival = int(record.get("arrivalLesson") or 0)
        label = f"Класс приходит к {arrival}-му уроку" if arrival else "Поздний приход класса"
        return label, "", "#9a6810"
    if kind == "home":
        return "Класс уходит домой", "", "#a43b42"
    if kind == "group-move":
        return "Перенесены занятия подгрупп", room, "#27679c"
    teacher = text(record.get("replacementTeacher")) or "Учитель не указан"
    subject = text(record.get("replacementSubject") or record.get("subject"))
    label = f"{teacher} · {subject}" if subject else teacher
    return label, room, "#18724a"


def natural_key(value: str) -> list[Any]:
    return [int(part) if part.isdigit() else part.casefold().replace("ё", "е")
            for part in re.split(r"(\d+)", value)]


def collect(data: dict[str, Any], target_date: str) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in data.get("substitutions", []):
        if isinstance(record, dict) and text(record.get("date")) == target_date:
            grouped[text(record.get("absentTeacher")) or "Учитель не указан"].append(record)
    cards = []
    for teacher in sorted(grouped, key=natural_key):
        records = sorted(grouped[teacher], key=lambda item: (
            int(item.get("replacementLesson") or item.get("lesson") or 0),
            natural_key(classes_of(item)),
        ))
        reason = next((text(item.get("absenceReason")) for item in records
                       if text(item.get("absenceReason"))), "")
        cards.append({"teacher": teacher, "reason": reason, "records": records})
    return cards


def card_height(card: dict[str, Any]) -> int:
    return 106 + ITEM_HEIGHT * len(card["records"]) + CARD_PADDING


def paginate(cards: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    available = HEIGHT - HEADER_HEIGHT - PAGE_PADDING
    pages: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    used = 0
    for card in cards:
        records = list(card["records"])
        continued = False
        while records:
            gap = CARD_GAP if current else 0
            remaining_height = available - used - gap
            capacity = max(0, (remaining_height - 106 - CARD_PADDING) // ITEM_HEIGHT)
            if capacity < 1:
                pages.append(current)
                current = []
                used = 0
                continue
            chunk = dict(card, records=records[:capacity], continued=continued)
            current.append(chunk)
            used += gap + card_height(chunk)
            records = records[capacity:]
            continued = True
            if records:
                pages.append(current)
                current = []
                used = 0
    if current:
        pages.append(current)
    return pages or [[]]


def svg_text(x: int, y: int, value: str, size: int, weight: int = 400,
             fill: str = "#14253d", anchor: str = "start") -> str:
    return (f'<text x="{x}" y="{y}" font-family="Arial, sans-serif" font-size="{size}" '
            f'font-weight="{weight}" fill="{fill}" text-anchor="{anchor}">{escape(value)}</text>')


def render_page(cards: list[dict[str, Any]], target_date: str, page: int, total: int) -> str:
    parsed = date.fromisoformat(target_date)
    date_label = parsed.strftime("%d.%m.%Y")
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" viewBox="0 0 {WIDTH} {HEIGHT}">',
        f'<rect width="{WIDTH}" height="{HEIGHT}" fill="#edf3f8"/>',
        '<rect x="0" y="0" width="1080" height="148" fill="#123b67"/>',
        '<rect x="56" y="39" width="70" height="70" fill="none" stroke="#ffe600" stroke-width="9"/>',
        '<path d="M103 39 V70 H126" fill="none" stroke="#ffe600" stroke-width="9" stroke-linejoin="miter"/>',
        svg_text(154, 75, "ЗАМЕНЫ", 42, 700, "#ffffff"),
        svg_text(154, 112, date_label, 28, 400, "#bcd5ed"),
        svg_text(1024, 88, f"{page}/{total}", 28, 700, "#ffffff", "end"),
    ]
    y = HEADER_HEIGHT
    for card in cards:
        height = card_height(card)
        parts.append(f'<rect x="{PAGE_PADDING}" y="{y}" width="{WIDTH - PAGE_PADDING * 2}" height="{height}" rx="24" fill="#ffffff" stroke="#d5e0ea" stroke-width="2"/>')
        parts.append(f'<rect x="{PAGE_PADDING}" y="{y}" width="10" height="{height}" rx="5" fill="#ffe600"/>')
        teacher_label = card["teacher"].upper() + (" · ПРОДОЛЖЕНИЕ" if card.get("continued") else "")
        parts.append(svg_text(PAGE_PADDING + CARD_PADDING, y + 50, teacher_label, 30, 700))
        if card["reason"]:
            parts.append(svg_text(WIDTH - PAGE_PADDING - CARD_PADDING, y + 49, card["reason"], 22, 400, "#68798b", "end"))
        line_y = y + 82
        parts.append(f'<line x1="{PAGE_PADDING + CARD_PADDING}" y1="{line_y}" x2="{WIDTH - PAGE_PADDING - CARD_PADDING}" y2="{line_y}" stroke="#e4ebf1" stroke-width="2"/>')
        item_y = y + 112
        for index, record in enumerate(card["records"]):
            lesson = int(record.get("replacementLesson") or record.get("lesson") or 0)
            classes = classes_of(record)
            subject = text(record.get("subject")) or "Предмет не указан"
            detail, room, color = replacement_details(record)
            parts.append(f'<circle cx="{PAGE_PADDING + 54}" cy="{item_y + 28}" r="25" fill="#eaf1f7"/>')
            parts.append(svg_text(PAGE_PADDING + 54, item_y + 37, str(lesson), 25, 700, "#123b67", "middle"))
            parts.append(svg_text(PAGE_PADDING + 96, item_y + 23, f"{classes} · {subject}", 27, 700))
            detail_value = f"→ {detail}" if text(record.get("replacementType") or "teacher") == "teacher" else detail
            if room:
                detail_value += f" · каб. {room}"
            parts.append(svg_text(PAGE_PADDING + 96, item_y + 65, detail_value, 24, 500, color))
            if index + 1 < len(card["records"]):
                parts.append(f'<line x1="{PAGE_PADDING + 96}" y1="{item_y + 91}" x2="{WIDTH - PAGE_PADDING - CARD_PADDING}" y2="{item_y + 91}" stroke="#edf2f6" stroke-width="2"/>')
            item_y += ITEM_HEIGHT
        y += height + CARD_GAP
    parts.extend([
        svg_text(56, HEIGHT - 30, "Расписание Гимназии №19 · rasp.gymn19.ru", 20, 400, "#718195"),
        svg_text(1024, HEIGHT - 30, "Сформировано автоматически", 20, 400, "#718195", "end"),
        "</svg>",
    ])
    return "\n".join(parts)


def render(source: Path, output: Path, target_date: str) -> list[Path]:
    data = json.loads(source.read_text(encoding="utf-8"))
    cards = collect(data, target_date)
    pages = paginate(cards)
    output.mkdir(parents=True, exist_ok=True)
    result = []
    for index, cards_on_page in enumerate(pages, 1):
        path = output / f"replacements-{target_date}-page-{index}.svg"
        path.write_text(render_page(cards_on_page, target_date, index, len(pages)), encoding="utf-8")
        result.append(path)
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--date", required=True)
    args = parser.parse_args()
    pages = render(args.source, args.output, args.date)
    print(json.dumps({"pages": [str(path) for path in pages]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
