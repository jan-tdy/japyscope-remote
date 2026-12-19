"""The controller's main Menu items and the owner-configurable order of them
(Web UI Settings -> Menu order, stored as the `menu_order` setting)."""
from __future__ import annotations

MENU_ORDER_SETTING = "menu_order"

# Default order. Keys are i18n keys and stable identifiers; never renumber
# by position -- navigation resolves a slot with menu_order(...).index(key).
MENU_KEYS = (
    "menu.time_sync", "menu.alignment", "menu.park_toggle", "menu.wifi_access",
    "menu.location", "menu.backlight", "menu.language", "menu.theme",
    "menu.sudo_password", "menu.system", "menu.about", "menu.connection", "menu.layout",
)


def menu_order(raw: str | None) -> tuple[str, ...]:
    """The stored comma-separated order, with unknown or repeated keys
    dropped and any missing ones appended in default order, so every item
    stays reachable whatever was stored."""
    ordered: list[str] = []
    for key in (raw or "").split(","):
        key = key.strip()
        if key in MENU_KEYS and key not in ordered:
            ordered.append(key)
    ordered.extend(key for key in MENU_KEYS if key not in ordered)
    return tuple(ordered)


def serialize_menu_order(order: tuple[str, ...] | list[str]) -> str:
    return ",".join(menu_order(",".join(order)))
