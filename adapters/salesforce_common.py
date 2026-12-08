from services.errors import DocumentError


def json_type(value):
    if value is None:
        return "null"
    return {bool: "a boolean", str: "a string", list: "an array",
            dict: "an object"}.get(type(value), "a number")


def invalid(message):
    raise DocumentError("INVALID_REQUEST", message)


def get(obj, path):
    for key in path.split("."):
        if obj is None:
            return None
        if not isinstance(obj, dict):
            invalid(f"Expected an object while reading {path}.")
        obj = obj.get(key)
    return obj


def scalar(obj, path):
    value = get(obj, path)
    if isinstance(value, (dict, list)):
        invalid(f"{path} must be a scalar value. Received {json_type(value)}.")
    return value


def fields(obj, mapping):
    return {
        key: value
        for key, path in mapping.items()
        if (value := scalar(obj, path)) is not None
    }


def joined(obj, keys, separator):
    values = [scalar(obj, k) for k in keys.split()]
    if any(v is not None and not isinstance(v, str) for v in values):
        invalid("Expected text in a Salesforce name or address.")
    return separator.join(v.strip() for v in values if v and v.strip()) or None


def items(obj, path, limit):
    values = get(obj, path)
    if values is None:
        return []
    if not isinstance(values, list) or any(not isinstance(v, dict) for v in values):
        invalid(f"{path} must be an array of objects.")
    if len(values) > limit:
        invalid("The Salesforce array exceeds the document capacity.")
    return values
