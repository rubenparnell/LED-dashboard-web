"""
Default blueprint definitions for all standard LED board pages.
Seeded automatically into the PageDefinition database table so admins can edit,
customize, disable, or reorder every page directly from the VPS web studio.
"""

import copy

DEFAULT_PAGE_BLUEPRINTS = [
    {
        "slug": "clock",
        "label": "Clock",
        "sizes": ["large"],
        "refresh_seconds": 1,
        "brightness": 80,
        "is_default": True,
        "screen_off": False,
        "layout": [
            {
                "type": "text",
                "x": 48,
                "y": 14,
                "font": "10x20",
                "colour": "#f67319",
                "align": "center",
                "value": "{{ time_hms }}",
            },
            {
                "type": "text",
                "x": 48,
                "y": 32,
                "font": "4x6",
                "colour": "#0309b6",
                "align": "center",
                "value": "{{ date }}",
            },
        ],
    },
    {
        "slug": "messages",
        "label": "Messages",
        "sizes": ["large"],
        "refresh_seconds": 15,
        "brightness": 100,
        "is_default": True,
        "screen_off": False,
        "layout": [
            {"type": "widget", "widget": "messages_board", "x": 0, "y": 0, "w": 96, "h": 48}
        ],
    },
    {
        "slug": "metro",
        "label": "Metro Departures",
        "sizes": ["large", "small"],
        "refresh_seconds": 30,
        "brightness": 100,
        "is_default": True,
        "screen_off": False,
        "layout": [
            {"type": "widget", "widget": "metro_platform", "slot": 1, "x": 0, "y": 1, "w": 96, "h": 22},
            {"type": "line", "x1": 0, "y1": 24, "x2": 95, "y2": 24, "colour": "#f67319", "width": 1},
            {"type": "widget", "widget": "metro_platform", "slot": 2, "x": 0, "y": 26, "w": 96, "h": 22},
        ],
    },
    {
        "slug": "weather",
        "label": "Weather Forecast",
        "sizes": ["large"],
        "refresh_seconds": 30,
        "brightness": 100,
        "is_default": True,
        "screen_off": False,
        "layout": [
            {"type": "widget", "widget": "weather_columns", "x": 0, "y": 0, "w": 96, "h": 48}
        ],
    },
    {
        "slug": "weather_graph",
        "label": "Weather Graph",
        "sizes": ["large"],
        "refresh_seconds": 30,
        "brightness": 100,
        "is_default": True,
        "screen_off": False,
        "layout": [
            {"type": "widget", "widget": "weather_graph", "x": 0, "y": 0, "w": 96, "h": 48}
        ],
    },
    {
        "slug": "films",
        "label": "Jam Jar Films",
        "sizes": ["large"],
        "refresh_seconds": 30,
        "brightness": 100,
        "is_default": True,
        "screen_off": False,
        "layout": [
            {"type": "widget", "widget": "films_scroller", "x": 0, "y": 0, "w": 96, "h": 48}
        ],
    },
    {
        "slug": "countdown",
        "label": "Countdown",
        "sizes": ["large", "small"],
        "refresh_seconds": 15,
        "brightness": 100,
        "is_default": True,
        "screen_off": False,
        "layout": [
            {"type": "rect", "x": 0, "y": 0, "w": 96, "h": 9, "fill": "#1f2937"},
            {"type": "text", "x": 48, "y": 2, "font": "4x6", "colour": "#06ea31", "align": "center", "value": "{{ countdown_title }}"},
            {"type": "line", "x1": 0, "y1": 10, "x2": 95, "y2": 10, "colour": "#f67319", "width": 1},
            {"type": "text", "x": 48, "y": 15, "font": "10x20", "colour": "#ffffff", "align": "center", "value": "{{ countdown_days }}d {{ countdown_hours }}h"},
            {"type": "text", "x": 48, "y": 39, "font": "4x6", "colour": "#21e3fd", "align": "center", "value": "{{ countdown_mins }}m · {{ countdown_date }} {{ countdown_time }}"},
        ],
    },
    {
        "slug": "link",
        "label": "Link QR Code",
        "sizes": ["large", "small"],
        "refresh_seconds": 3600,
        "brightness": 75,
        "is_default": True,
        "screen_off": False,
        "layout": [
            {"type": "text", "x": 0, "y": 0, "font": "4x6", "colour": "#06ea31", "align": "left", "value": "To change board settings:"},
            {"type": "qr", "x": 0, "y": 7, "size": 33, "value": "{{ link_url }}"},
            {"type": "text", "x": 34, "y": 6, "font": "4x6", "colour": "#06ea31", "align": "left", "value": "Scan QR or visit:"},
            {"type": "text", "x": 34, "y": 12, "font": "4x6", "colour": "#f67319", "align": "left", "value": "{{ link_line_1 }}"},
            {"type": "text", "x": 34, "y": 18, "font": "4x6", "colour": "#f67319", "align": "left", "value": "{{ link_line_2 }}"},
            {"type": "text", "x": 34, "y": 24, "font": "4x6", "colour": "#f67319", "align": "left", "value": "{{ link_line_3 }}"},
            {"type": "text", "x": 34, "y": 30, "font": "4x6", "colour": "#f67319", "align": "left", "value": "{{ link_line_4 }}"},
        ],
    },
    {
        "slug": "off",
        "label": "Screen Off",
        "sizes": ["large", "small"],
        "refresh_seconds": 3600,
        "brightness": 0,
        "is_default": True,
        "screen_off": True,
        "layout": [],
    },
]


def get_default_blueprints_copy() -> list[dict]:
    return copy.deepcopy(DEFAULT_PAGE_BLUEPRINTS)
