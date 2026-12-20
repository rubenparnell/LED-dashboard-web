"""
Unified registry of display pages driven by the VPS PageDefinition table.

Falls back to DEFAULT_PAGE_BLUEPRINTS only when no database pages are provided yet.
"""

from default_pages import DEFAULT_PAGE_BLUEPRINTS


def _normalize_catalog(catalog_pages: list[dict] | None = None) -> list[dict]:
    source = catalog_pages if catalog_pages else DEFAULT_PAGE_BLUEPRINTS
    normalized: list[dict] = []
    seen = set()
    for p in source:
        pid = p.get("id") or p.get("slug")
        if not pid or pid in seen:
            continue
        seen.add(pid)
        normalized.append({
            "id": pid,
            "slug": pid,
            "id_db": p.get("id_db"),
            "label": p.get("label", pid),
            "sizes": p.get("sizes") or ["large"],
            "default": bool(p.get("default", p.get("is_default", False))),
            "owner_user_id": p.get("owner_user_id"),
            "admin_only": bool(p.get("admin_only", False)),
        })
    return normalized


def get_pages_for_size(size: str | None, catalog_pages: list[dict] | None = None) -> list[dict]:
    board_size = size or "large"
    return [page for page in _normalize_catalog(catalog_pages) if board_size in page["sizes"]]


def get_default_page_ids(size: str | None, catalog_pages: list[dict] | None = None) -> list[str]:
    pages = get_pages_for_size(size, catalog_pages)
    defaults = [page["id"] for page in pages if page.get("default", False)]
    return defaults or [page["id"] for page in pages]


def sanitize_pages(
    submitted_ids: list[str] | None,
    size: str | None,
    catalog_pages: list[dict] | None = None,
) -> list[str]:
    allowed = {page["id"] for page in get_pages_for_size(size, catalog_pages)}
    result: list[str] = []
    if submitted_ids:
        for page_id in submitted_ids:
            pid = str(page_id).strip()
            if pid in allowed and pid not in result:
                result.append(pid)
    return result or get_default_page_ids(size, catalog_pages)


def build_ordered_page_list(
    selected_ids: list[str] | None,
    size: str | None,
    catalog_pages: list[dict] | None = None,
) -> list[dict]:
    pages_for_size = get_pages_for_size(size, catalog_pages)
    by_id = {page["id"]: page for page in pages_for_size}
    valid_selected = sanitize_pages(selected_ids, size, catalog_pages)

    ordered: list[dict] = []
    for pid in valid_selected:
        ordered.append({**by_id[pid], "enabled": True})

    selected_set = set(valid_selected)
    for page in pages_for_size:
        if page["id"] not in selected_set:
            ordered.append({**page, "enabled": False})

    return ordered


def build_manifest(catalog_pages: list[dict]) -> dict:
    total_version = sum(int(p.get("version", 1)) for p in catalog_pages)
    public_pages = [
        {k: v for k, v in p.items() if k not in ("data_source", "id_db", "owner_user_id", "admin_only")}
        for p in catalog_pages
    ]
    return {
        "version": total_version,
        "pages": public_pages,
    }
