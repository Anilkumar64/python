from decimal import Decimal


def format_currency(value: Decimal) -> str:
    """Group the last three rupee digits, then pairs (e.g. -12,34,567.89)."""
    integer, fraction = format(value.copy_abs(), ".2f").split(".")
    groups = [integer[-3:]]
    prefix = integer[:-3]
    while prefix:
        groups.append(prefix[-2:])
        prefix = prefix[:-2]
    sign = "-" if value.is_signed() else ""
    return sign + ",".join(reversed(groups)) + "." + fraction
