"""Entity-ID slugs: the one place that turns names into ID parts."""

from slugify import slugify


def normalize_name(name: str) -> str:
    """
    Normalize names for entity IDs (Home Assistant standard).

    Transliterates non-ASCII characters (diacritics, umlauts, etc.) to their
    closest ASCII equivalents, lowercases the result and joins tokens with
    underscores. This mirrors how Home Assistant itself derives entity IDs,
    which relies on ``python-slugify`` (see ``homeassistant.util.slugify``),
    so accented characters like ``á``, ``é`` or ``ł`` are transliterated
    instead of being stripped.

    Examples:
        normalize_name("Zażółć gęślą jaźń") -> "zazolc_gesla_jazn"
        normalize_name("Wohnzimmer Büro") -> "wohnzimmer_buro"

    Args:
        name: The name to normalize

    Returns:
        Normalized string suitable for entity IDs. Returns an empty string if
        the input is empty or contains no usable characters.
    """
    if not name:
        return ""

    # ``slugify`` lowercases, transliterates via unidecode, replaces every run
    # of unsupported characters with the separator and trims/collapses them.
    return slugify(name, separator="_")
