"""Small parsers for request input that more than one blueprint needs."""


def form_flag(value):
    """True for a checkbox or switch value that means "on": 1, true, on or
    yes, in any case. A JSON true counts too."""
    return str(value).strip().lower() in ('1', 'true', 'on', 'yes')


#: Most ids one request may name. The gallery sends more in parts.
MAX_IDS = 500


def json_ids(data, key):
    """The list of integer ids under `key` in a parsed JSON body, or None
    when it is missing, empty, not all integers or longer than MAX_IDS.
    Never cut short: the caller would report success for items it left out."""
    ids = data.get(key)
    if not isinstance(ids, list) or not 0 < len(ids) <= MAX_IDS:
        return None
    try:
        return [int(i) for i in ids]
    except (TypeError, ValueError):
        return None
