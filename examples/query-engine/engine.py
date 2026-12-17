"""A deliberately simple baseline. A query is one requested key."""


def totals(rows: list[tuple[int, int]], keys: list[int]) -> list[int]:
    """Return each key's total in request order, including duplicates and missing keys."""
    return [sum(value for key, value in rows if key == wanted) for wanted in keys]
