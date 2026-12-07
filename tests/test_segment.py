from collections import Counter
from pathlib import Path

import pytest

from kr2tree.blocks import build_blocks
from kr2tree.segment import segment_pdf

PDF = Path(__file__).resolve().parents[1] / "data" / "raw" / "KR295_4.pdf"


@pytest.fixture(scope="module")
def doc():
    if not PDF.exists():
        pytest.skip("нет пилотной КР")
    return segment_pdf(PDF, "KR295_4")


def test_title_page(doc):
    assert doc.title == "Мигрень"
    assert "G43.0" in doc.mkb_codes
    assert doc.year == "2024"


def test_sections_follow_toc(doc):
    ids = [s.id for s in doc.sections]
    for sid in ["2", "2.5.1", "3.2.1", "3.2.3", "3.5", "7.1", "Приложение Б", "Критерии оценки качества медицинской помощи"]:
        assert sid in ids
    starts = [s.start for s in doc.sections]
    assert starts == sorted(starts)


def test_theses(doc):
    assert len(doc.theses) == 72
    pol = Counter(t.polarity for t in doc.theses)
    assert pol["unknown"] == 0
    assert pol["not_recommended"] == 5
    assert all(t.uur in {"A", "B", "C"} and t.udd in set("12345") for t in doc.theses)
    assert all(t.text for t in doc.theses)


def test_list_item_theses_inherit_lead_in(doc):
    items = [t for t in doc.theses if t.section_id == "3.2.3" and "#хлорпромазина" in t.text]
    assert items and items[0].text.startswith("Рекомендуется у пациентов с МС")


def test_bullet_before_uur_artifact(doc):
    t = next(t for t in doc.theses if "домперидона" in t.text)
    assert t.text.startswith("Рекомендуется") and t.uur == "C"


def test_tables_abbreviations_quality(doc):
    assert {"3а", "5", "6а", "6в", "8"} <= {t.id for t in doc.tables}
    assert doc.abbreviations["ГБ"] == "головная боль"
    assert len(doc.quality_criteria) == 18
    assert doc.quality_criteria[0].text.startswith("Выполнен расспрос")
    assert doc.algorithm_text and "сигналов опасности" in doc.algorithm_text


def test_blocks(doc):
    blocks = build_blocks(doc)
    assert sum(b.kind == "thesis" for b in blocks) == 72
    b = next(b for b in blocks if b.thesis_id and "кеторолак" in b.text.split("\n")[1])
    assert b.section_id == "3.2.2"
    assert any("Таблица 7" in b.text for b in blocks if b.section_id == "3.2.3")
