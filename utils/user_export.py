"""Formatting helpers for private admin exports of users with phone numbers."""

from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from io import BytesIO
from pathlib import Path
from typing import Any


def _user_name(user: dict[str, Any]) -> str:
    name = " ".join(
        str(value).strip()
        for value in (user.get("first_name"), user.get("last_name"))
        if str(value or "").strip()
    )
    return name or "غير مسجل"


def _username(user: dict[str, Any]) -> str:
    username = str(user.get("username") or "").strip().lstrip("@")
    return f"@{username}" if username else "غير مسجل"


def build_users_txt(users: list[dict[str, Any]], generated_at: datetime | None = None) -> bytes:
    """Return a readable UTF-8, numbered directory of users with saved phones."""
    timestamp = (generated_at or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "قائمة المستخدمين الذين لديهم رقم هاتف محفوظ",
        f"تاريخ الإنشاء: {timestamp}",
        f"عدد المستخدمين: {len(users)}",
        "=" * 48,
        "",
    ]
    if not users:
        lines.append("لا يوجد مستخدمون لديهم أرقام محفوظة.")
    for index, user in enumerate(users, start=1):
        lines.extend(
            [
                f"المستخدم رقم {index}",
                f"الاسم: {_user_name(user)}",
                f"اسم المستخدم: {_username(user)}",
                f"معرّف المستخدم: {int(user['user_id'])}",
                f"رقم الهاتف: {str(user.get('phone') or '').strip()}",
                "",
                "-" * 48,
                "",
            ]
        )
    return ("\n".join(lines).rstrip() + "\n").encode("utf-8")


def build_users_pdf(users: list[dict[str, Any]], generated_at: datetime | None = None) -> bytes:
    """Create a numbered Arabic PDF directory with a clear card per user."""
    import arabic_reshaper
    from bidi.algorithm import get_display
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font_path = Path(__file__).resolve().parents[1] / "assets" / "Amiri-Regular.ttf"
    if not font_path.is_file():
        raise FileNotFoundError(f"Arabic PDF font is missing: {font_path}")
    font_name = "BBBAmiri"
    if font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(font_name, str(font_path)))

    def rtl_markup(text: str) -> str:
        shaped = arabic_reshaper.reshape(str(text))
        return escape(get_display(shaped, base_dir="R"))

    output = BytesIO()
    timestamp = (generated_at or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M UTC")
    doc = SimpleDocTemplate(
        output,
        pagesize=A4,
        rightMargin=42,
        leftMargin=42,
        topMargin=48,
        bottomMargin=42,
        title="Users with saved phone numbers",
        author="Bot admin export",
    )
    base = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ArabicExportTitle",
        parent=base["Title"],
        fontName=font_name,
        fontSize=19,
        leading=27,
        textColor=colors.HexColor("#29212A"),
        alignment=TA_CENTER,
        spaceAfter=5,
    )
    subtitle_style = ParagraphStyle(
        "ArabicExportSubtitle",
        parent=base["Normal"],
        fontName=font_name,
        fontSize=10,
        leading=16,
        textColor=colors.HexColor("#655A66"),
        alignment=TA_CENTER,
    )
    card_style = ParagraphStyle(
        "ArabicExportCard",
        parent=base["Normal"],
        fontName=font_name,
        fontSize=12,
        leading=19,
        textColor=colors.HexColor("#28232A"),
        alignment=TA_RIGHT,
    )
    number_style = ParagraphStyle(
        "ArabicExportNumber",
        parent=card_style,
        fontSize=13,
        leading=20,
        textColor=colors.HexColor("#A44278"),
    )

    story = [
        Paragraph(rtl_markup("قائمة المستخدمين ذوي أرقام الهاتف"), title_style),
        Paragraph(rtl_markup(f"عدد المستخدمين: {len(users)}  |  تاريخ الإنشاء: {timestamp}"), subtitle_style),
        Spacer(1, 18),
    ]
    if not users:
        story.append(Paragraph(rtl_markup("لا يوجد مستخدمون لديهم أرقام محفوظة."), card_style))
    for index, user in enumerate(users, start=1):
        username = _username(user)
        username_display = (
            f"\u202A{username}\u202C" if username != "غير مسجل" else username
        )
        display_name = _user_name(user)
        phone_ltr = f"\u202A{str(user.get('phone') or '').strip()}\u202C"
        rows = [
            [Paragraph(rtl_markup(f"المستخدم رقم {index}"), number_style)],
            [Paragraph(rtl_markup(f"الاسم: {display_name}  |  اسم المستخدم: {username_display}"), card_style)],
            [Paragraph(rtl_markup(f"معرّف المستخدم: {int(user['user_id'])}"), card_style)],
            [Paragraph(rtl_markup(f"رقم الهاتف: {phone_ltr}"), card_style)],
        ]
        card = Table(rows, colWidths=[doc.width], hAlign="CENTER")
        card.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FBF7FA")),
                    ("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor("#D6B5CB")),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.5, colors.HexColor("#E7D5E0")),
                    ("LEFTPADDING", (0, 0), (-1, -1), 12),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 12),
                    ("TOPPADDING", (0, 0), (-1, -1), 4),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ]
            )
        )
        story.append(KeepTogether([card, Spacer(1, 10)]))

    def footer(canvas, _document) -> None:
        canvas.saveState()
        canvas.setFont(font_name, 8)
        footer_text = rtl_markup(f"قائمة خاصة — صفحة {canvas.getPageNumber()}")
        canvas.drawRightString(A4[0] - 42, 22, footer_text)
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()
