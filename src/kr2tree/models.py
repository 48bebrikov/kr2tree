"""Модели данных всех этапов пайплайна."""
from __future__ import annotations

from typing import Annotated, Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

# ---------- S1: структура документа ----------


class Section(BaseModel):
    id: str  # "3.2.1", "Приложение Б", "Критерии оценки качества медицинской помощи"
    title: str
    level: int
    numbered: bool
    start: int  # смещения в Document.text
    end: int
    page: int | None = None


class Thesis(BaseModel):
    id: str  # "T017"
    section_id: str
    polarity: Literal["recommended", "not_recommended", "unknown"]
    text: str
    uur: str | None = None  # A / B / C
    udd: str | None = None  # 1..5
    start: int
    end: int
    after_text: str = ""  # комментарий и таблицы до следующего тезиса
    page: int | None = None


class Table(BaseModel):
    id: str  # "6а"
    caption: str
    text: str
    start: int
    page: int | None = None
    cells: list[list[str]] = []
    html_caption: str = ""
    notes: str = ""

    def markdown(self) -> str:
        if not self.cells:
            return self.text
        width = max(map(len, self.cells))
        def line(row):
            escaped = [cell.replace("|", r"\|").replace("\n", "<br>") for cell in row]
            return "| " + " | ".join(escaped + [""] * (width - len(row))) + " |"
        body = [line(self.cells[0]), line(["---"] * width), *(line(row) for row in self.cells[1:])]
        return "\n".join([self.html_caption, "", *body, "", self.notes]).strip()


class QualityCriterion(BaseModel):
    num: int
    group: str | None = None
    text: str


class Document(BaseModel):
    doc_id: str
    title: str
    mkb_codes: list[str] = []
    age_group: str | None = None
    year: str | None = None
    text: str  # нормализованный сплошной текст
    page_offsets: list[int]  # начало каждой страницы в text
    sections: list[Section]
    theses: list[Thesis]
    tables: list[Table]
    abbreviations: dict[str, str]
    quality_criteria: list[QualityCriterion]
    algorithm_text: str | None = None  # Приложение Б

    def page_of(self, offset: int) -> int:
        page = 1
        for i, start in enumerate(self.page_offsets):
            if start <= offset:
                page = i + 1
            else:
                break
        return page

    def section(self, section_id: str) -> Section | None:
        return next((s for s in self.sections if s.id == section_id), None)


# ---------- S2: блоки и сценарии ----------


class Block(BaseModel):
    id: str  # "B017"
    kind: Literal["thesis", "narrative"]
    section_id: str
    section_path: list[str]
    thesis_id: str | None = None
    text: str  # то, что подаётся в LLM
    uur: str | None = None
    udd: str | None = None
    page: int | None = None
    scenario_id: str | None = None


class Scenario(BaseModel):
    id: str  # латиница, snake_case
    name: str
    description: str
    section_ids: list[str]


class ScenarioPlan(BaseModel):
    scenarios: list[Scenario]


# ---------- S3: атомарные правила ----------

ActionType = Literal[
    "diagnostic_test", "consultation", "diagnosis", "drug_therapy", "non_drug_therapy",
    "education", "referral", "follow_up", "other",
]
RuleKind = Literal["general", "alternative", "add_on", "escalation", "assessment"]


class ConditionAtom(BaseModel):
    text: str
    quote: str = ""


class Action(BaseModel):
    type: ActionType = "other"
    text: str
    drug_inn: str | None = None
    dose: str | None = None
    route: str | None = None
    regimen: str | None = None
    zhnvlp: bool = False  # ** - препарат из перечня ЖНВЛП
    off_label: bool = False  # # - применение вне инструкции

    @field_validator("type", mode="before")
    @classmethod
    def _coerce_type(cls, v):
        return v if v in get_args(ActionType) else "other"


class ExtractedRule(BaseModel):
    """Правило в том виде, в каком его возвращает LLM."""

    polarity: Literal["recommended", "not_recommended"]
    kind: RuleKind = "general"
    conditions: list[ConditionAtom] = []
    exceptions: list[ConditionAtom] = []
    action: Action
    uur: str | None = None
    udd: str | None = None
    origin: Literal["thesis", "comment", "table", "narrative"] = "thesis"
    quote: str

    @field_validator("kind", mode="before")
    @classmethod
    def _coerce_kind(cls, v):
        return v if v in get_args(RuleKind) else "general"

    @field_validator("origin", mode="before")
    @classmethod
    def _coerce_origin(cls, v):
        return v if v in ("thesis", "comment", "table", "narrative") else "comment"


class ExtractionResult(BaseModel):
    rules: list[ExtractedRule]


class Rule(ExtractedRule):
    id: str
    block_id: str
    scenario_id: str | None
    section_id: str
    thesis_id: str | None = None
    page: int | None = None
    quote_score: float = 0.0
    # то же правило, извлечённое повторно (тезис и строка таблицы); в дерево не входит
    duplicate_of: str | None = None
    # заполняется на S4
    condition_exprs: list[Expr] = []
    exception_exprs: list[Expr] = []
    condition_formula: Condition | None = None

    @property
    def requirements(self) -> list[Condition]:
        return [self.condition_formula] if self.condition_formula is not None else self.condition_exprs


# ---------- S4: словарь переменных ----------

VarType = Literal["bool", "enum", "number", "set"]
AbsoluteURI = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9+.-]*:[^\s<>]+$")]


class VarValue(BaseModel):
    code: str
    label: str
    ontology_uri: AbsoluteURI | None = None


class Variable(BaseModel):
    name: str
    label: str
    type: VarType
    values: list[VarValue] = []
    unit: str | None = None
    unit_uri: AbsoluteURI | None = None
    definition: str = ""
    ontology_uri: AbsoluteURI | None = None


class ObservationCollection(BaseModel):
    name: str
    label: str
    definition: str = ""


class Vocabulary(BaseModel):
    variables: list[Variable]
    collections: list[ObservationCollection] = []

    def get(self, name: str) -> Variable | None:
        return next((v for v in self.variables if v.name == name), None)


Op = Literal["is_true", "is_false", "in", "not_in", "==", "!=", ">", ">=", "<", "<=", "contains", "not_contains"]


class Expr(BaseModel):
    var: str
    op: Op
    value: Any = None

    @model_validator(mode="before")
    @classmethod
    def _atomic(cls, value):
        if isinstance(value, dict) and "kind" in value:
            raise ValueError("атомарное выражение не содержит kind")
        return value


class AtomMapping(BaseModel):
    atom_id: str
    exprs: list[Expr] = []
    unmapped_reason: str | None = None


class MappingResult(BaseModel):
    mappings: list[AtomMapping]
    new_variables: list[Variable] = []


# ---------- S5: деревья ----------


class Junction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["and", "or"]
    operands: list[Condition] = Field(min_length=2)


class Negation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["not"]
    operand: Condition


class CriterionCount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["count"]
    criteria: list[Condition] = Field(min_length=1)
    min_count: int | None = Field(default=None, ge=0, strict=True)
    max_count: int | None = Field(default=None, ge=0, strict=True)


class ObservationCount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["observations"]
    collection: str
    min_count: int = Field(ge=1, strict=True)
    where: Condition | None = None
    consecutive: bool = False


class SourcedCriterion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["criterion"]
    code: str
    label: str
    source_uri: AbsoluteURI
    page: int = Field(ge=1)
    source_quote: str = ""
    operand: Condition


CompoundCondition = Annotated[
    Junction | Negation | CriterionCount | ObservationCount | SourcedCriterion,
    Field(discriminator="kind"),
]
Condition = Expr | CompoundCondition
BranchCondition = Condition | list[Expr] | Literal["else"]


class Branch(BaseModel):
    label: str
    when: BranchCondition
    node: Node
    source_uri: AbsoluteURI | None = None
    source_text: str | None = None


class DiagnosticOutcome(BaseModel):
    status: Literal["met", "not_met", "insufficient_data"]
    code: str
    classification_uri: AbsoluteURI
    ontology_uri: AbsoluteURI | None = None


class Node(BaseModel):
    type: Literal["decision", "action", "leaf", "ref", "gap"]
    label: str = ""
    # decision
    branches: list[Branch] = []
    on_unknown: Node | None = None
    # action / leaf
    rule_ids: list[str] = []  # action: что делаем; leaf: варианты (альтернативы)
    add_on_rule_ids: list[str] = []
    constraint_rule_ids: list[str] = []
    diagnostic_outcome: DiagnosticOutcome | None = None
    next: Node | None = None  # action
    # ref
    scenario_id: str | None = None


class ScenarioTree(BaseModel):
    scenario_id: str
    title: str
    general_rule_ids: list[str] = []  # применимы ко всем пациентам сценария
    constraint_rule_ids: list[str] = []  # «не рекомендуется» для всего сценария
    root: Node
    diagnostic_checks: list[str] = []
    result_router: str | None = None


class Forest(BaseModel):
    doc_id: str
    title: str
    trees: list[ScenarioTree]
    router: ScenarioTree | None = None


class ChildSpec(BaseModel):
    """Ветвь одного узла. Вложенное дерево сюда не кладётся: decision и продолжение action/ref достраиваются отдельным вызовом."""

    label: str = ""
    when: BranchCondition
    type: Literal["decision", "action", "leaf", "ref", "gap"] = "leaf"
    node_label: str = ""
    rule_ids: list[str] = []
    add_on_rule_ids: list[str] = []
    constraint_rule_ids: list[str] = []
    scenario_id: str | None = None
    has_next: bool = False
    source_uri: AbsoluteURI | None = None
    source_text: str | None = None

    @field_validator("when", mode="before")
    @classmethod
    def _when(cls, v):
        if isinstance(v, dict) and "kind" not in v:
            return [v]
        return v

    @field_validator("type", mode="before")
    @classmethod
    def _type(cls, v):
        return v if v in ("decision", "action", "leaf", "ref", "gap") else "leaf"


class NodeSpec(BaseModel):
    """Один узел дерева. На корне сценария заполняются general_rule_ids и constraint_rule_ids."""

    general_rule_ids: list[str] = []
    constraint_rule_ids: list[str] = []
    type: Literal["decision", "action", "leaf", "ref", "gap"]
    label: str = ""
    branches: list[ChildSpec] = []
    rule_ids: list[str] = []
    add_on_rule_ids: list[str] = []
    constraint_rule_ids: list[str] = []
    scenario_id: str | None = None
    has_next: bool = False

    @field_validator("type", mode="before")
    @classmethod
    def _type(cls, v):
        return v if v in ("decision", "action", "leaf", "ref", "gap") else "gap"


class AssembleResult(BaseModel):
    general_rule_ids: list[str] = []
    constraint_rule_ids: list[str] = []
    root: Node


class RouterResult(BaseModel):
    root: Node


class QCMap(BaseModel):
    num: int
    rule_ids: list[str] = []
    comment: str = ""


class QCMapResult(BaseModel):
    mappings: list[QCMap]


Rule.model_rebuild()
Junction.model_rebuild()
Negation.model_rebuild()
CriterionCount.model_rebuild()
ObservationCount.model_rebuild()
SourcedCriterion.model_rebuild()
Branch.model_rebuild()
Node.model_rebuild()
ChildSpec.model_rebuild()
NodeSpec.model_rebuild()
AssembleResult.model_rebuild()
RouterResult.model_rebuild()
