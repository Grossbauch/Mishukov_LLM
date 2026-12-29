import re
from fractions import Fraction
from math import isfinite


def number(value: Fraction) -> int | float:
    if value.denominator == 1:
        return value.numerator
    try:
        result = float(value)
    except OverflowError:
        raise ValueError("Слишком большое значение балла.") from None
    if not isfinite(result) or result == 0:
        raise ValueError("Балл вне диапазона представимых чисел.")
    return result


def parse_points(value: str) -> int | float:
    value = value.strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError("Введи неотрицательное число, например 1,25.")
    exact = Fraction(value)
    result = number(exact)
    if Fraction(str(result)) != exact:
        raise ValueError("Слишком много значащих цифр.")
    return result


def point_sum(values):
    return number(sum((Fraction(str(value)) for value in values), Fraction()))


def calculate(grades, points, *, solvers=None, multiplier=1, bonus=0):
    if solvers is not None and (type(solvers) is not int or solvers < 1):
        raise ValueError("Число решивших должно быть положительным целым.")
    shared = any(g.get("divide_by_solvers") for g in grades)
    if solvers is not None and not shared:
        raise ValueError("В этой рубрике нет критерия с делением на число решивших.")
    if points.keys() != {g["criterion_id"] for g in grades}:
        raise ValueError("Набор критериев расходится с исходной оценкой.")
    components = {}
    subtotal = Fraction()
    for grade in grades:
        key = grade["criterion_id"]
        value = points[key]
        if not 0 <= value <= grade["maximum"]:
            raise ValueError(f"{key}: балл должен быть от 0 до {grade['maximum']}.")
        if grade.get("divide_by_solvers") and solvers is None:
            components[key] = None
            continue
        divisor = solvers if grade.get("divide_by_solvers") else 1
        weighted = Fraction(str(value)) / divisor
        components[key] = str(weighted)
        subtotal += weighted

    pending = shared and solvers is None
    total = subtotal * Fraction(str(multiplier)) + Fraction(str(bonus))
    return {"points": points, "raw_total": point_sum(points.values()), "components": components,
            "solvers": solvers, "multiplier": multiplier, "bonus": bonus,
            "status": "awaiting_solvers" if pending else "graded",
            "total": None if pending else number(total), "exact_total": None if pending else str(total)}
