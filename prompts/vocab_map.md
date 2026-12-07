Словарь переменных пациента (JSON):
{{vocabulary}}

Переведи каждое условие ниже в **конъюнкцию выражений** над переменными словаря.

Операторы по типу переменной:
- bool: is_true, is_false (value = null);
- enum: ==, != (value = code), in, not_in (value = список code);
- number: >, >=, <, <=, == (value = число в единицах переменной);
- set: contains, not_contains (value = code или список code - «содержит хотя бы один из»).

Правила:
- Используй только переменные и коды из словаря. Если условие невозможно выразить, добавь недостающую переменную в new_variables (в том же формате, что словарь) и используй её.
- Если условие нельзя формализовать в принципе (например, «по решению врача»), верни пустой exprs и заполни unmapped_reason.
- Не теряй смысл: «≥ 8 дней с ГБ в месяц» → {"var": "headache_days_per_month", "op": ">=", "value": 8}; «лёгкий или средний приступ» → {"var": "attack_severity", "op": "in", "value": ["mild", "moderate"]}; «нет противопоказаний к X» → is_false у переменной противопоказаний.

Условия:
{{atoms}}

Формат ответа:
{"mappings": [{"atom_id": "C001", "exprs": [{"var": "attack_severity", "op": "in", "value": ["mild", "moderate"]}], "unmapped_reason": null}],
 "new_variables": []}
