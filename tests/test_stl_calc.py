"""Тесты оценочного расчёта печати по STL (backend.stl_calc).

Модели создаются в памяти через trimesh, поэтому тесты не зависят от файлов
проекта и сети. Проверяется контракт estimate_print:

    * куб 20×20×20 мм даёт габариты ~20 мм, объём ~8 см³ и вес ~9,92 г для PLA;
    * заполнение масштабирует вес (0,15 ≈ 15% от сплошного);
    * время и цена положительные, незамкнутая геометрия даёт предупреждение;
    * битые данные, слишком большой файл и неизвестный материал — ok=False
      без исключения наружу;
    * деталь больше стола — предупреждение, но расчёт возвращается.
"""

from __future__ import annotations

import pytest
import trimesh

from backend import stl_calc

CUBE_MM = 20.0


def _cube_stl(size_mm: float = CUBE_MM) -> bytes:
    """STL-байты куба с ребром size_mm (trimesh экспортирует двоичный STL)."""
    mesh = trimesh.creation.box(extents=(size_mm, size_mm, size_mm))
    return mesh.export(file_type="stl")


def _open_box_stl(size_mm: float = CUBE_MM) -> bytes:
    """STL-байты куба без одной грани: геометрия не замкнута."""
    mesh = trimesh.creation.box(extents=(size_mm, size_mm, size_mm))
    cropped = trimesh.Trimesh(
        vertices=mesh.vertices, faces=mesh.faces[:-2], process=False
    )
    return cropped.export(file_type="stl")


def test_cube_dimensions_volume_and_weight() -> None:
    result = stl_calc.estimate_print(_cube_stl(), material="PLA", infill=1.0)

    assert result["ok"] is True
    assert result["warnings"] == []
    assert result["dimensions_mm"] == pytest.approx(
        {"x": CUBE_MM, "y": CUBE_MM, "z": CUBE_MM}, abs=0.01
    )
    assert result["volume_cm3"] == pytest.approx(8.0, abs=0.01)
    assert result["weight_g"] == pytest.approx(8.0 * 1.24, abs=0.01)
    assert result["facet_count"] == 12
    assert result["watertight"] is True
    assert result["estimate"] is True


def test_time_and_price_are_positive() -> None:
    result = stl_calc.estimate_print(_cube_stl())

    assert result["ok"] is True
    assert result["time_min"] > 0
    assert isinstance(result["time_min"], int)
    assert result["price_rub"] > 0


def test_scale_changes_dimensions_and_cubic_volume() -> None:
    data = trimesh.creation.box(extents=(40, 30, 20)).export(file_type="stl")
    result = stl_calc.estimate_print(data, scale_percent=50)
    assert result["dimensions_mm"] == {"x": 20, "y": 15, "z": 10}
    assert result["volume_cm3"] == 3
    assert result["fits_bed"] is True
    assert result["price_rub"] < stl_calc.estimate_print(data)["price_rub"]
    assert stl_calc.estimate_print(data, scale_percent=100) == stl_calc.estimate_print(data)


@pytest.mark.parametrize("scale", [0, 1001, float("nan"), 50.5])
def test_invalid_scale_is_rejected(scale) -> None:
    assert stl_calc.estimate_print(_cube_stl(), scale_percent=scale)["ok"] is False


def test_scaled_bed_overflow_can_still_be_estimated() -> None:
    result = stl_calc.estimate_print(_cube_stl(120), scale_percent=200)
    assert result["ok"] is True
    assert result["fits_bed"] is False


def test_infill_scales_weight() -> None:
    solid = stl_calc.estimate_print(_cube_stl(), infill=1.0)
    sparse = stl_calc.estimate_print(_cube_stl(), infill=0.15)

    assert sparse["ok"] is True
    assert sparse["weight_g"] == pytest.approx(solid["weight_g"] * 0.15, rel=0.01)


def test_each_material_is_supported() -> None:
    for name in stl_calc.MATERIALS:
        result = stl_calc.estimate_print(_cube_stl(), material=name)
        assert result["ok"] is True, result.get("error")


def test_broken_data_returns_error_without_exception() -> None:
    result = stl_calc.estimate_print(b"not an stl at all")

    assert result["ok"] is False
    assert result["error"]


def test_empty_data_returns_error() -> None:
    result = stl_calc.estimate_print(b"")

    assert result["ok"] is False
    assert "пустой" in result["error"].lower()


def test_file_over_limit_is_rejected() -> None:
    oversized = b"\x00" * (stl_calc.MAX_UPLOAD_BYTES + 1)

    result = stl_calc.estimate_print(oversized)

    assert result["ok"] is False
    assert "20 МиБ" in result["error"]


def test_unknown_material_is_rejected() -> None:
    result = stl_calc.estimate_print(_cube_stl(), material="TI")

    assert result["ok"] is False
    assert "материал" in result["error"].lower()


def test_layer_height_out_of_range_is_rejected() -> None:
    result = stl_calc.estimate_print(_cube_stl(), layer_height=1.5)

    assert result["ok"] is False
    assert "слоя" in result["error"].lower()


def test_part_larger_than_bed_warns_but_succeeds() -> None:
    result = stl_calc.estimate_print(_cube_stl(300.0))

    assert result["ok"] is True
    assert any("стола" in warning for warning in result["warnings"])


def test_not_watertight_warns_but_succeeds() -> None:
    result = stl_calc.estimate_print(_open_box_stl())

    assert result["ok"] is True
    assert result["watertight"] is False
    assert any("не замкнута" in warning for warning in result["warnings"])
