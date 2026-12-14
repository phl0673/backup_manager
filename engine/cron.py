import re

MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
DAYS = "sun mon tue wed thu fri sat".split()


def valid_field(field, low, high, names=()):
    def number(token):
        if token.lower() in names:
            return names.index(token.lower()) + low
        if re.fullmatch(r"[0-9]{1,2}", token):
            return int(token)
        return -1

    for item in field.split(","):
        span, slash, step = item.partition("/")
        first, dash, last = span.partition("-")
        if slash and (not re.fullmatch(r"[0-9]{1,2}", step) or int(step) == 0
                      or (span != "*" and not dash)):
            return False
        if span == "*":
            if "," in field:
                return False
            continue
        if not low <= number(first) <= number(last if dash else first) <= high:
            return False
    return True


def valid_schedule(value):
    if not re.fullmatch(r"[a-zA-Z0-9*/ ,\t-]+", value):
        return False
    fields = value.split()
    limits = [(0, 59), (0, 23), (1, 31), (1, 12, MONTHS), (0, 7, DAYS)]
    return len(fields) == 5 and all(valid_field(f, *args) for f, args in zip(fields, limits))
