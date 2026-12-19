"""
Central registry of display pages available on LED boards.

To add a new page later, append a dict to AVAILABLE_PAGES below with:
  - id:     mode key expected by the Raspberry Pi firmware (must match MODES in departureBoard/config.py)
  - label:  friendly name shown on the website settings page
  - sizes:  board sizes that support this page ("large", "small")
  - default: True to enable by default on newly created/unconfigured boards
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


def get_pages_for_size(size: str | None) -> list[dict]:
    """Return available page definitions for the given board size."""
    board_size = size or "large"
    return [page for page in AVAILABLE_PAGES if board_size in page["sizes"]]


def get_default_page_ids(size: str | None) -> list[str]:
    """Return the default ordered list of page IDs for a board size."""
    return [page["id"] for page in get_pages_for_size(size) if page.get("default", True)]


def sanitize_pages(submitted_ids: list[str] | None, size: str | None) -> list[str]:
    """
    Validate and deduplicate a submitted list of page IDs while preserving order.
    Falls back to the default pages for the board size if none are valid.
    """
    allowed = {page["id"] for page in get_pages_for_size(size)}
    result: list[str] = []
    if submitted_ids:
        for page_id in submitted_ids:
            pid = str(page_id).strip()
            if pid in allowed and pid not in result:
                result.append(pid)
    return result or get_default_page_ids(size)


def build_ordered_page_list(selected_ids: list[str] | None, size: str | None) -> list[dict]:
    """
    Build the full list of pages for the settings UI:
      1. Enabled pages first, in the user's saved order
      2. Disabled pages after, in the default registry order
    Each item is a copy of the page definition with an `enabled` boolean.
    """
    pages_for_size = get_pages_for_size(size)
    by_id = {page["id"]: page for page in pages_for_size}
    valid_selected = sanitize_pages(selected_ids, size)

    ordered: list[dict] = []
    for pid in valid_selected:
        ordered.append({**by_id[pid], "enabled": True})

    selected_set = set(valid_selected)
    for page in pages_for_size:
        if page["id"] not in selected_set:
            ordered.append({**page, "enabled": False})

    return ordered
