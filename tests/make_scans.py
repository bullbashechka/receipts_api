"""Тестовые «фотографии» чеков и накладных для конвейера распознавания: страница с настоящим
текстом (шрифт DejaVu, есть кириллица и казахские буквы), которую можно повернуть, наклонить,
положить на тёмный стол или снабдить QR-кодом. Всё строится на лету, файлов в репозитории нет,
кроме самого шрифта."""

import io
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

FONTS = Path(__file__).parent / "fonts"

RECEIPT_LINES = [
    'ТОО "Магнум Кэш энд Керри"',
    "БИН 000740001307",
    "РНМ 600400123456  ЗНМ SWK00012345",
    "Чек № 1234567",
    "ФП 9876543210",
    "Дата 15.12.2025 14:32:10",
    "",
    "Молоко 3,2% 1 л",
    "2 x 450,00 = 900,00",
    "Хлеб белый",
    "1 x 150,00 = 150,00",
    "",
    "ИТОГО: 1 050,00",
    "В том числе НДС 12%: 112,50",
    "Оплата: банковская карта",
]

KAZAKH_LINES = [
    "Сатып алу чегі",
    "Әріптер: ә ғ қ ң ө ұ ү һ і",
    "Жиыны: 2 500,00 теңге",
]

Z2_LINES = [
    "НАКЛАДНАЯ НА ОТПУСК ЗАПАСОВ НА СТОРОНУ",
    "Форма З-2",
    "Организация: ТОО Альфа Трейд",
    "ИИН/БИН 000740001307",
    "Номер документа 45",
    "Дата составления 15.12.2025",
    "Наименование: Цемент М400",
    "Подлежит отпуску 10   Отпущено 10",
    "Цена 1 200,00   Сумма с НДС 12 000,00",
    "Итого: 12 000,00",
    "Отпуск разрешил: Директор Иванов И.И.",
    "Запасы получил: Петров П.П.",
]


def font(size: int = 34, name: str = "DejaVuSansMono.ttf") -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / name), size)


def page(
    lines: list[str],
    size: tuple[int, int] = (1000, 1100),
    font_size: int = 34,
    margin: int = 50,
) -> Image.Image:
    """Белая страница с чёрным текстом."""
    image = Image.new("RGB", size, (255, 255, 255))
    draw = ImageDraw.Draw(image)
    face = font(font_size)
    y = margin
    for line in lines:
        draw.text((margin, y), line, fill=(0, 0, 0), font=face)
        y += int(font_size * 1.45)
    return image


def with_qr(image: Image.Image, payload: str, side: int = 220) -> Image.Image:
    """Дописывает QR-код в правый нижний угол страницы."""
    encoder = cv2.QRCodeEncoder.create()
    code = encoder.encode(payload)
    code = cv2.resize(code, (side, side), interpolation=cv2.INTER_NEAREST)
    qr = Image.fromarray(code).convert("RGB")

    out = image.copy()
    out.paste(qr, (out.width - side - 40, out.height - side - 40))
    return out


def rotate(image: Image.Image, degrees: float, fill=(255, 255, 255)) -> Image.Image:
    """Поворот против часовой стрелки с расширением холста (угол в градусах)."""
    return image.rotate(
        degrees, expand=True, fillcolor=fill, resample=Image.Resampling.BICUBIC
    )


def on_dark_table(
    sheet: Image.Image,
    margin: int = 160,
    angle: float = 0.0,
    table=(38, 36, 34),
) -> Image.Image:
    """Лист на тёмном столе, при желании повёрнутый."""
    canvas = Image.new(
        "RGB", (sheet.width + 2 * margin, sheet.height + 2 * margin), table
    )
    canvas.paste(sheet, (margin, margin))
    if angle:
        canvas = canvas.rotate(
            angle, resample=Image.Resampling.BICUBIC, fillcolor=table
        )
    return canvas


def blurred(image: Image.Image, radius: float = 6.0) -> Image.Image:
    from PIL import ImageFilter

    return image.filter(ImageFilter.GaussianBlur(radius))


def darkened(image: Image.Image, factor: float = 0.25) -> Image.Image:
    from PIL import ImageEnhance

    return ImageEnhance.Brightness(image).enhance(factor)


def as_png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def as_jpeg(image: Image.Image, quality: int = 92) -> bytes:
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def as_jpeg_with_orientation(image: Image.Image, orientation: int) -> bytes:
    """JPEG с тегом EXIF Orientation (как снимок с телефона, снятый боком)."""
    exif = Image.Exif()
    exif[0x0112] = orientation
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="JPEG", quality=92, exif=exif)
    return buffer.getvalue()


def skew_angle(image: Image.Image) -> float:
    """Остаточный наклон строк текста в градусах: независимая оценка по профилю проекций
    (угол, при котором строки лучше всего «встают» в горизонтальные полосы)."""
    gray = np.array(image.convert("L"))
    scale = 1000 / max(gray.shape)
    if scale < 1:
        gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    binary = (gray < 128).astype(np.uint8) * 255

    height, width = binary.shape
    center = (width / 2, height / 2)

    best_angle, best_score = 0.0, -1.0
    for tenth in range(-100, 101, 2):
        angle = tenth / 10
        matrix = cv2.getRotationMatrix2D(center, angle, 1.0)
        turned = cv2.warpAffine(binary, matrix, (width, height))
        profile = turned.sum(axis=1).astype(np.float64)
        score = float(np.sum(np.diff(profile) ** 2))
        if score > best_score:
            best_angle, best_score = angle, score
    return best_angle


def text_height(image: Image.Image) -> int:
    """Высота полосы, занятой тёмными пикселями (грубая проверка обрезки)."""
    gray = np.array(image.convert("L"))
    rows = np.where((gray < 128).any(axis=1))[0]
    return int(rows[-1] - rows[0]) if len(rows) else 0
