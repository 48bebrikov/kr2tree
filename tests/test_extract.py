from kr2tree.extract import apply_drug_flags, dedupe_drug_rules, quote_score
from kr2tree.models import Action, Expr, Rule


def test_quote_score_split_list_item():
    source = (
        "Показания для экстренной госпитализации пациента в неврологическое отделение: "
        "1 Головная боль, сопровождающаяся изменением сознания; "
        "2 Головная боль, сопровождающаяся лихорадкой и менингеальными симптомами; "
        "3 Головная боль с нарастающей очаговой неврологической симптоматикой"
    )
    quote = (
        "Показания для экстренной госпитализации пациента в неврологическое отделение: "
        "2 Головная боль, сопровождающаяся лихорадкой и менингеальными симптомами"
    )
    assert quote_score(quote, source) >= 85
    assert quote_score("кеторолак 999 мг при инсульте ствола", source) < 85
    stitched = (
        "В случае отсутствия технической возможности или наличии медицинских противопоказаний для проведения МРТ, "
        "показано выполнение A06.23.004 Компьютерной томографии головного мозга, "
        "A06.23.004.007 Компьютерной томографии сосудов головного мозга с внутривенным болюсным контрастированием"
    )
    comment = (
        "В случае отсутствия технической возможности или наличии медицинских противопоказаний для проведения МРТ, "
        "показано выполнение A06.23.004 Компьютерной томографии головного мозга, "
        "A06.12.056 Компьютерно-томографической ангиографии сосудов головного мозга, "
        "A06.23.004.007 Компьютерной томографии сосудов головного мозга с внутривенным болюсным контрастированием."
    )
    assert quote_score(stitched, comment) >= 85


def test_drug_flags_from_markers():
    action = Action(text="кеторолак", drug_inn="кеторолак")
    apply_drug_flags(action, "Рекомендуется #кеторолак** 60 мг", "")
    assert action.off_label and action.zhnvlp


def test_dedupe_same_drug_keeps_thesis():
    def r(rid, origin, route="внутрь"):
        return Rule(
            id=rid, block_id="B1", scenario_id="s", section_id="3", polarity="recommended", origin=origin,
            action=Action(text=rid, drug_inn="ибупрофен", dose="400 мг", route=route), quote="q",
            condition_exprs=[Expr(var="attack_severity", op="==", value="mild")],
        )

    rules = [r("R2", "table"), r("R1", "thesis")]
    assert dedupe_drug_rules(rules) == 1
    assert rules[0].duplicate_of == "R1"
    assert rules[1].duplicate_of is None
    nasal = r("R3", "table", route="назально")
    rules.append(nasal)
    assert dedupe_drug_rules(rules) == 0
    assert nasal.duplicate_of is None
