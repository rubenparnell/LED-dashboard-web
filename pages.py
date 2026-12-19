"""
Central registry of built-in and custom display pages available on LED boards.

Built-in pages live in AVAILABLE_PAGES below.
Admin-created custom pages are stored in the PageDefinition database table and
merged dynamically via the optional `custom_pages` argument on the helpers below.
"""

AVAILABLE_PAGES = [
    {"id": "clock", "label": "Clock", "sizes": ["large"], "default": True},
    {"id": "messages", "label": "Messages", "sizes": ["large"], "default": True},
    {"id": "metro", "label": "Metro Departures", "sizes": ["large", "small"], "default": True},
    {"id": "weather", "label": "Weather Forecast", "sizes": ["large"], "default": True},
    {"id": "weather_graph", "label": "Weather Graph", "sizes": ["large"], "default": True},
    {"id": "films", "label": "Jam Jar Films", "sizes": ["large"], "default": True},
    {"id": "link", "label": "Link QR Code", "sizes": ["large", "small"], "default": True},
    {"id": "off", "label": "Screen Off", "sizes": ["large", "small"], "default": True},
]

BUILTIN_PAGE_IDS = {page["id"] for page in AVAILABLE_PAGES}


def _all_pages(custom_pages: list[dict] | None = None) -> list[dict]:
    merged = list(AVAILABLE_PAGES)
    if custom_pages:
        for cp in custom_pages:
            pid = cp.get("id") or cp.get("slug")
            if not pid or pid in BUILTIN_PAGE_IDS:
                continue
            merged.append({
                "id": pid,
                "label": cp.get("label", pid),
                "sizes": cp.get("sizes") or ["large"],
                "default": False,
                "custom": True,
            })
    return merged


def get_pages_for_size(size: str | None, custom_pages: list[dict] | None = None) -> list[dict]:
    """Return available page definitions for the given board size."""
    board_size = size or "large"
    return [page for page in _all_pages(custom_pages) if board_size in page["sizes"]]


def get_default_page_ids(size: str | None, custom_pages: list[dict] | None = None) -> list[str]:
    """Return the default ordered list of page IDs for a board size."""
    return [page["id"] for page in get_pages_for_size(size, custom_pages) if page.get("default", True)]


def sanitize_pages(
    submitted_ids: list[str] | None,
    size: str | None,
    custom_pages: list[dict] | None = None,
) -> list[str]:
    """
    Validate and deduplicate a submitted list of page IDs while preserving order.
    Falls back to the default pages for the board size if none are valid.
    """
    allowed = {page["id"] for page in get_pages_for_size(size, custom_pages)}
    result: list[str] = []
    if submitted_ids:
        for page_id in submitted_ids:
            pid = str(page_id).strip()
            if pid in allowed and pid not in result:
                result.append(pid)
    return result or get_default_page_ids(size, custom_pages)


def build_ordered_page_list(
    selected_ids: list[str] | None,
    size: str | None,
    custom_pages: list[dict] | None = None,
) -> list[dict]:
    """
    Build the full list of pages for the settings UI:
      1. Enabled pages first, in the user's saved order
      2. Disabled pages after, in the registry order
    Each item is a copy of the page definition with an `enabled` boolean.
    """
    pages_for_size = get_pages_for_size(size, custom_pages)
    by_id = {page["id"]: page for page in pages_for_size}
    valid_selected = sanitize_pages(selected_ids, size, custom_pages)

    ordered: list[dict] = []
    for pid in valid_selected:
        ordered.append({**by_id[pid], "enabled": True})

    selected_set = set(valid_selected)
    for page in pages_for_size:
        if page["id"] not in selected_set:
            ordered.append({**page, "enabled": False})

    return ordered


def build_manifest(custom_pages: list[dict]) -> dict:
    """Build the versioned manifest broadcast to all boards via retained MQTT."""
    max_version = max((int(p.get("version", 1)) for p in custom_pages), default=0)
    return {
        "version": max_version,
        "pages": custom_pages,
    }
