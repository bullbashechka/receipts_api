"""Предобработка страницы перед OCR (PRD §6.4): приводит фото к ровному контрастному
изображению документа без фона.

Этапы: поворот по ориентации Tesseract, обрезка по контуру листа, выравнивание перекоса,
оттенки серого с CLAHE и предел длинной стороны. Сбой любого из этих этапов не останавливает
обработку: этап пропускается, берётся результат предыдущего, в лог пишется предупреждение.
Файл, который не декодируется, это ошибка (`ValueError`).

Дополнительно оценивается качество снимка (разрешение, резкость, яркость): плохой снимок
всё равно распознаётся, но страница получает предупреждение (PRD §6.4, решение о подсказке
переснять, пока документ ещё в руках).
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass

import cv2
import numpy as np

import tesseract

logger = logging.getLogger(__name__)

MAX_SIDE = 3000

# Поворот страницы применяется, если уверенность Tesseract не ниже этой (шкала Tesseract).
MIN_ORIENTATION_CONFIDENCE = 2.0

# Лист принимается за документ, если занимает не меньше этой доли кадра.
MIN_SHEET_SHARE = 0.20
# Лист должен быть заметно светлее окружающего фона, иначе «обрезка» срезала бы лишь поля.
MIN_SHEET_CONTRAST = 20

# Перекос исправляется, если его модуль в этих пределах (градусы).
MIN_SKEW = 0.5
MAX_SKEW = 15.0

LOW_RESOLUTION = "Низкое разрешение, точность распознавания снижена"
BLURRY = "Фото нечёткое, по возможности переснимите"

# Порог разрешения: короткая сторона страницы после обрезки (PRD §6.4).
MIN_SHORT_SIDE = 1000
# Резкость: дисперсия лапласиана на изображении, приведённом к длинной стороне 1000 px.
# Чёткий текст даёт сотни и тысячи, размытый снимок единицы. Порог подбирается на тестовом
# наборе (PRD §10.1, категория «плохое» качество).
MIN_SHARPNESS = 40.0
# Яркость: 90-й процентиль серого. Бумага светлая, у тёмного снимка и она тёмная.
MIN_PAPER_BRIGHTNESS = 100


@dataclass(frozen=True)
class Preprocessed:
    png: bytes
    warnings: list[str]


def _decode(png: bytes) -> np.ndarray:
    image = cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("изображение не декодируется")
    return image


def _encode(image: np.ndarray) -> bytes:
    ok, buffer = cv2.imencode(".png", image, [cv2.IMWRITE_PNG_COMPRESSION, 3])
    if not ok:
        raise ValueError("изображение не кодируется в PNG")
    return buffer.tobytes()


def _gray(image: np.ndarray) -> np.ndarray:
    return image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)


def _shrunk(image: np.ndarray, side: int) -> tuple[np.ndarray, float]:
    """Уменьшенная копия с длинной стороной не больше `side` и коэффициент уменьшения."""
    scale = min(1.0, side / max(image.shape[:2]))
    if scale == 1.0:
        return image, 1.0
    return cv2.resize(
        image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA
    ), scale


# --- этапы ---


# Страница, на которой Tesseract нечего оценивать: слишком мала или почти однородна (пустая).
# Для неё он только тратит около секунды и всё равно ответит ошибкой.
MIN_ORIENTATION_SIDE = 200
MIN_ORIENTATION_CONTRAST = 8.0


def _rotate_to_upright(image: np.ndarray) -> np.ndarray:
    small, _ = _shrunk(_gray(image), 1500)
    if (
        min(small.shape[:2]) < MIN_ORIENTATION_SIDE
        or small.std() < MIN_ORIENTATION_CONTRAST
    ):
        return image

    orientation = tesseract.detect_orientation(_encode(small))

    if (
        orientation is None
        or orientation.confidence < MIN_ORIENTATION_CONFIDENCE
        or orientation.rotate == 0
    ):
        return image

    turns = {
        90: cv2.ROTATE_90_CLOCKWISE,
        180: cv2.ROTATE_180,
        270: cv2.ROTATE_90_COUNTERCLOCKWISE,
    }
    return cv2.rotate(image, turns[orientation.rotate])


def _order_corners(points: np.ndarray) -> np.ndarray:
    """Углы четырёхугольника в порядке: левый верхний, правый верхний, правый нижний, левый
    нижний."""
    sums = points.sum(axis=1)
    diffs = np.diff(points, axis=1).ravel()
    return np.array(
        [
            points[np.argmin(sums)],
            points[np.argmin(diffs)],
            points[np.argmax(sums)],
            points[np.argmax(diffs)],
        ],
        dtype=np.float32,
    )


def _find_sheet(gray: np.ndarray) -> np.ndarray | None:
    """Углы наибольшего четырёхугольного контура (Canny и аппроксимация), если он занимает
    не меньше 20% кадра."""
    blurred = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blurred, 50, 150)
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=2)

    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    frame = gray.shape[0] * gray.shape[1]

    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:5]:
        hull = cv2.convexHull(contour)
        perimeter = cv2.arcLength(hull, True)
        approx = cv2.approxPolyDP(hull, 0.02 * perimeter, True)
        if len(approx) != 4:
            continue
        if cv2.contourArea(approx) < MIN_SHEET_SHARE * frame:
            return None
        return approx.reshape(4, 2).astype(np.float32)

    return None


def _brighter_than_surroundings(gray: np.ndarray, corners: np.ndarray) -> bool:
    mask = np.zeros(gray.shape, dtype=np.uint8)
    cv2.fillConvexPoly(mask, corners.astype(np.int32), 255)

    inside = mask > 0
    outside = ~inside
    if outside.mean() < 0.03:
        return False

    return (
        float(gray[inside].mean()) - float(gray[outside].mean()) >= MIN_SHEET_CONTRAST
    )


def _crop_to_document(image: np.ndarray) -> np.ndarray:
    small, scale = _shrunk(image, 1000)
    gray = _gray(small)

    corners = _find_sheet(gray)
    if corners is None or not _brighter_than_surroundings(gray, corners):
        return image

    corners = _order_corners(corners) / scale
    top_left, top_right, bottom_right, bottom_left = corners
    width = int(
        max(
            np.linalg.norm(top_right - top_left),
            np.linalg.norm(bottom_right - bottom_left),
        )
    )
    height = int(
        max(
            np.linalg.norm(bottom_left - top_left),
            np.linalg.norm(bottom_right - top_right),
        )
    )
    if width < 50 or height < 50:
        return image

    target = np.array(
        [[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]],
        dtype=np.float32,
    )
    matrix = cv2.getPerspectiveTransform(corners, target)
    return cv2.warpPerspective(
        image,
        matrix,
        (width, height),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REPLICATE,
    )


def _skew_angle(gray: np.ndarray) -> float:
    """Наклон строк в градусах по минимальному описывающему прямоугольнику тёмных (текстовых)
    пикселей."""
    small, _ = _shrunk(gray, 1000)
    blurred = cv2.GaussianBlur(small, (3, 3), 0)
    _, text = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)

    points = cv2.findNonZero(text)
    if points is None or len(points) < 100:
        return 0.0

    _, _, angle = cv2.minAreaRect(points)
    # Стороны прямоугольника равноправны: наклон это отклонение от ближайшей оси.
    angle = angle % 90
    return angle - 90 if angle > 45 else angle


def _deskew(image: np.ndarray) -> np.ndarray:
    angle = _skew_angle(_gray(image))
    if not MIN_SKEW <= abs(angle) <= MAX_SKEW:
        return image

    height, width = image.shape[:2]
    matrix = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1.0)
    return cv2.warpAffine(
        image,
        matrix,
        (width, height),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REPLICATE,
    )


def _contrast(image: np.ndarray) -> np.ndarray:
    """Оттенки серого и CLAHE, длинная сторона не больше 3000 px."""
    gray = _gray(image)
    gray, _ = _shrunk(gray, MAX_SIDE)
    return cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)


def _stage(
    name: str, step: Callable[[np.ndarray], np.ndarray], image: np.ndarray
) -> np.ndarray:
    try:
        return step(image)
    except Exception:
        # Любой сбой этапа 2-5 (PRD §6.4): пропускаем его и продолжаем с тем, что есть.
        logger.warning(
            "этап предобработки пропущен",
            extra={"stage": f"preprocess.{name}"},
            exc_info=True,
        )
        return image


def quality_warnings(image: np.ndarray) -> list[str]:
    """Предупреждения о качестве снимка. Документ при этом распознаётся."""
    warnings: list[str] = []
    gray = _gray(image)

    if min(gray.shape[:2]) < MIN_SHORT_SIDE:
        warnings.append(LOW_RESOLUTION)

    normalized, _ = _shrunk(gray, 1000)
    sharpness = float(cv2.Laplacian(normalized, cv2.CV_64F).var())
    paper = float(np.percentile(gray, 90))
    if sharpness < MIN_SHARPNESS or paper < MIN_PAPER_BRIGHTNESS:
        warnings.append(BLURRY)

    return warnings


def preprocess_page(png: bytes) -> Preprocessed:
    """Обрабатывает страницу, как она загружена (PNG). ValueError, если это не изображение."""
    image = _decode(png)

    image = _stage("rotate", _rotate_to_upright, image)
    image = _stage("crop", _crop_to_document, image)
    image = _stage("deskew", _deskew, image)

    # Качество оценивается до CLAHE: он усиливает контраст и шум и скрыл бы тёмный снимок.
    try:
        warnings = quality_warnings(image)
    except Exception:
        logger.warning(
            "оценка качества снимка пропущена",
            extra={"stage": "preprocess.quality"},
            exc_info=True,
        )
        warnings = []

    image = _stage("contrast", _contrast, image)
    return Preprocessed(png=_encode(image), warnings=warnings)


def binarize(png: bytes) -> bytes:
    """Адаптивная бинаризация обработанной страницы: дополнительно, только для Tesseract."""
    gray = _gray(_decode(png))
    binary = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 15
    )
    return _encode(binary)
