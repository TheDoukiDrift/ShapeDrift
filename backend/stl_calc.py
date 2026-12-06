"""Оценочный расчёт стоимости и времени печати по STL-файлу.

Модуль принимает байты загруженной модели, разбирает её локально через
trimesh / numpy-stl и возвращает оценку габаритов, объёма, веса, времени
печати и цены. Внешние сервисы и сеть не используются: всё считается из
геометрии файла.

ВАЖНО: расчёт оценочный; для точного времени нужен слайсер
(PrusaSlicer/Cura), который здесь сознательно не используется по решению
заказчика. Вес считается для сплошной геометрии с поправкой на заполнение
(объём модели × коэффициент заполнения × плотность материала), а время —
по приблизительной длине укладки пластика с фиксированной скоростью.

Контракт (имя — назначение):

    estimate_print(data, material="PLA", layer_height=0.2, infill=0.15,
                   bed_mm=(200, 200, 200)) -> dict
        Разобрать STL и вернуть словарь с оценкой. При успехе — ``ok=True``,
        габаритами, объёмом, весом, временем, ценой и списком предупреждений.
        При любой проблеме с входными данными или файлом — ``ok=False`` и
        понятный текст в ``error``; исключения наружу не поднимаются.
"""

from __future__ import annotations

import io
import math
import warnings

import stl
import trimesh

# Ограничение размера загружаемого файла: 20 МиБ. Проверяется до разбора,
# чтобы не тратить память на многомегабайтные «модели».
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
BED_MM = 200
MIN_SCALE_PERCENT = 1
MAX_SCALE_PERCENT = 1000

# Материалы: плотность в г/см³ и тариф в рублях за грамм. Тарифы — условные
# значения для услуги печати, их можно менять без правки логики расчёта.
MATERIALS: dict[str, dict[str, float]] = {
    "PLA": {"density_g_cm3": 1.24, "rate_rub_g": 18.0},
    "PETG": {"density_g_cm3": 1.27, "rate_rub_g": 22.0},
    "ABS": {"density_g_cm3": 1.05, "rate_rub_g": 26.0},
}

# Машинное время: 150 ₽ за час работы принтера. Это отдельная составляющая
# цены — она не зависит от материала и добавлена к стоимости пластика.
MACHINE_HOUR_RATE_RUB = 150.0

# Ширина линии сопла (стандартное сопло 0,4 мм). Используется как ширина
# укладки при переводе объёма пластика в длину экструзии.
NOZZLE_WIDTH_MM = 0.4

# Скорость печати 60 мм/с → 3600 мм/мин. Холостыми ходами и разгонами
# пренебрегаем отдельно, вместо этого берём общий запас 10%.
PRINT_SPEED_MM_PER_MIN = 60.0 * 60.0
TRAVEL_OVERHEAD = 1.10

# Допустимые диапазоны технологических параметров.
MIN_LAYER_HEIGHT_MM = 0.05
MAX_LAYER_HEIGHT_MM = 0.8


def _validate_input(
    data: bytes,
    material: str,
    layer_height: float,
    infill: float,
    bed_mm: tuple[int, int, int],
) -> str:
    """Проверить параметры расчёта и вернуть ключ материала.

    Все проблемы поднимаются как ValueError с понятным пользователю текстом:
    их перехватывает estimate_print и превращает в ``{"ok": False, ...}``.
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("Файл пустой: STL не загружен")

    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("Размер файла не должен превышать 20 МиБ")

    if not isinstance(material, str):
        raise ValueError("Материал должен быть строкой: PLA, PETG или ABS")
    material_key = material.strip().upper()
    if material_key not in MATERIALS:
        raise ValueError(
            "Неизвестный материал: доступны " + ", ".join(MATERIALS)
        )

    try:
        layer = float(layer_height)
        fill = float(infill)
    except (TypeError, ValueError) as exc:
        raise ValueError("Толщина слоя и заполнение должны быть числами") from exc

    if not (MIN_LAYER_HEIGHT_MM <= layer <= MAX_LAYER_HEIGHT_MM):
        raise ValueError(
            f"Толщина слоя должна быть от {MIN_LAYER_HEIGHT_MM} до "
            f"{MAX_LAYER_HEIGHT_MM} мм"
        )

    if not (0.0 <= fill <= 1.0):
        raise ValueError("Заполнение должно быть от 0 до 1")

    try:
        bed_x, bed_y, bed_z = (float(value) for value in bed_mm)
    except (TypeError, ValueError) as exc:
        raise ValueError("Размер стола должен быть тремя числами") from exc
    if min(bed_x, bed_y, bed_z) <= 0:
        raise ValueError("Размер стола должен быть положительным")

    return material_key


def _parse_stl(data: bytes) -> tuple[trimesh.Trimesh, int]:
    """Разобрать STL из байтов и вернуть (меш, число фасет).

    trimesh даёт габариты, объём и признак замкнутости; numpy-stl читает файл
    независимо и даёт точное число треугольников в файле. Битые данные trimesh
    молча превращает в пустой меш, поэтому пустой список фасет — это отказ.
    """
    try:
        with warnings.catch_warnings():
            # На вырожденных треугольниках trimesh пишет RuntimeWarning об
            # интегрировании объёма; это не повод падать, объём проверим ниже.
            warnings.simplefilter("ignore", RuntimeWarning)
            mesh = trimesh.load(io.BytesIO(data), file_type="stl", force="mesh")
    except Exception as exc:  # noqa: BLE001 — наружу отдаём понятный текст
        raise ValueError("Файл не является корректным STL") from exc

    if not isinstance(mesh, trimesh.Trimesh) or len(mesh.faces) == 0:
        raise ValueError("В файле нет треугольников: это не STL или он повреждён")

    try:
        raw = stl.mesh.Mesh.from_file("model.stl", fh=io.BytesIO(data))
        facet_count = int(raw.data.size)
    except Exception:  # noqa: BLE001 — счётчик не критичен для оценки
        facet_count = int(len(mesh.faces))

    return mesh, facet_count


def _path_length_mm(
    volume_mm3: float,
    dimensions_mm: tuple[float, float, float],
    layer_height: float,
    infill: float,
) -> float:
    """Приблизительная длина укладки пластика в миллиметрах.

    Две составляющие:

    * заполнение — объём пластика (``volume_mm3 * infill``) делится на площадь
      поперечного сечения линии (``layer_height * nozzle_width``), то есть
      объём превращается в длину экструзии;
    * периметры — на каждом слое обходится контур детали; для габарита
      ``2 * (x + y)`` это длина контура, делённая на ширину линии, умноженная
      на число слоёв (грубая, но устойчивая оценка числа проходов стенки).
    """
    layers = max(1, math.ceil(dimensions_mm[2] / layer_height))
    x, y, _ = dimensions_mm

    infill_path = (volume_mm3 * infill) / (layer_height * NOZZLE_WIDTH_MM)
    perimeter_path = (2.0 * (x + y) / NOZZLE_WIDTH_MM) * layers

    return (infill_path + perimeter_path) * TRAVEL_OVERHEAD


def estimate_print(
    data: bytes,
    material: str = "PLA",
    layer_height: float = 0.2,
    infill: float = 0.15,
    bed_mm: tuple[int, int, int] = (BED_MM, BED_MM, BED_MM),
    *,
    scale_percent: int = 100,
) -> dict:
    """Оценить вес, время и цену печати STL-модели.

    Вес — это оценка для сплошной геометрии с поправкой на заполнение:
    объём модели умножается на коэффициент заполнения и плотность материала.
    Реальный вес может отличаться (стенки, поддержки, мосты), поэтому результат
    честно помечен ``estimate=True``.

    Время считается по приблизительной длине укладки пластика, скорость —
    60 мм/с с запасом 10% на холостые ходы; минуты округляются вверх.
    Цена складывается из стоимости пластика по тарифу материала и машинного
    времени по ``MACHINE_HOUR_RATE_RUB``.

    Если деталь не помещается в ``bed_mm``, в ``warnings`` добавляется
    предупреждение, но расчёт всё равно возвращается (``ok=True``): принтер
    можно повернуть деталь или указать другой стол. Незамкнутая геометрия
    (``watertight=False``) тоже даёт предупреждение о неточности объёма.

    Любая ошибка не поднимается исключением, а возвращается как
    ``{"ok": False, "error": "..."}``.
    """
    try:
        if type(scale_percent) is not int or not MIN_SCALE_PERCENT <= scale_percent <= MAX_SCALE_PERCENT:
            raise ValueError(f"Масштаб должен быть целым числом от {MIN_SCALE_PERCENT} до {MAX_SCALE_PERCENT} %")
        return _estimate(data, material, layer_height, infill, bed_mm, scale_percent)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:  # noqa: BLE001 — контракт: наружу без исключений
        return {
            "ok": False,
            "error": "Не удалось обработать STL: файл повреждён или это не модель",
        }


def _estimate(
    data: bytes,
    material: str,
    layer_height: float,
    infill: float,
    bed_mm: tuple[int, int, int],
    scale_percent: int,
) -> dict:
    """Внутренняя реализация estimate_print без перехвата исключений."""
    material_key = _validate_input(data, material, layer_height, infill, bed_mm)
    layer = float(layer_height)
    fill = float(infill)

    mesh, facet_count = _parse_stl(data)

    scale = scale_percent / 100
    dimensions = tuple(float(value) * scale for value in mesh.extents)
    if not all(math.isfinite(value) and value > 0 for value in dimensions):
        raise ValueError("Не удалось вычислить габариты модели")
    volume_mm3 = abs(float(mesh.volume)) * scale**3
    if not math.isfinite(volume_mm3) or volume_mm3 <= 0:
        raise ValueError("Не удалось вычислить объём модели: геометрия вырождена")

    watertight = bool(mesh.is_watertight)

    density = MATERIALS[material_key]["density_g_cm3"]
    rate = MATERIALS[material_key]["rate_rub_g"]

    volume_cm3 = volume_mm3 / 1000.0
    weight_g = volume_cm3 * fill * density

    path_mm = _path_length_mm(volume_mm3, dimensions, layer, fill)
    time_min = max(1, math.ceil(path_mm / PRINT_SPEED_MM_PER_MIN))

    price_rub = weight_g * rate + (time_min / 60.0) * MACHINE_HOUR_RATE_RUB

    result: dict = {
        "ok": True,
        "warnings": [],
        "dimensions_mm": {
            "x": round(dimensions[0], 2),
            "y": round(dimensions[1], 2),
            "z": round(dimensions[2], 2),
        },
        "volume_cm3": round(volume_cm3, 2),
        "weight_g": round(weight_g, 2),
        "time_min": time_min,
        "price_rub": round(price_rub, 2),
        "facet_count": facet_count,
        "watertight": watertight,
        "estimate": True,
        "scale_percent": scale_percent,
    }

    if not watertight:
        result["warnings"].append(
            "Геометрия не замкнута: оценка объёма и веса неточна"
        )

    bed_x, bed_y, bed_z = (float(value) for value in bed_mm)
    overflow = [
        axis
        for axis, value, limit in zip(
            ("x", "y", "z"), dimensions, (bed_x, bed_y, bed_z)
        )
        if value > limit
    ]
    result["fits_bed"] = not overflow
    if overflow:
        result["warnings"].append(
            "Деталь больше стола по осям "
            + ", ".join(overflow)
            + ": печать возможна только с поворотом или на другом принтере"
        )

    return result
