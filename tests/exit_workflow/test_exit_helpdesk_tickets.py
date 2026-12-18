"""A leaver's IT clearance items as CGB Helpdesk tickets: which items, which category,
and what the item keeps (its title, the things to collect, the ticket)."""

from __future__ import annotations

import uuid

from app.models.exit_workflow import ClearanceItem
from app.services.exit_workflow import helpdesk_tickets as hd
from app.services.onboarding.helpdesk_tasks import with_items

#: CGB Helpdesk's categories, as its options gave them.
CATEGORIES = {
    "Access & Identity": [
        "Password Reset",
        "Account Locked",
        "New User Access",
        "Role / Permission Change",
        "SSO Login Issues",
    ],
    "Hardware": ["Laptop Issue", "Desktop Issue", "Monitor", "Hardware Replacement"],
    "Email & Collaboration": ["Email Not Sending / Receiving", "Outlook / Gmail Issues"],
    "Service Requests": ["New Laptop Request", "Software Installation", "VPN Access"],
}


def _item(department: str, description: str, asset: bool = False) -> ClearanceItem:
    return ClearanceItem(
        department=department,
        description=description,
        asset_assignment_id=uuid.uuid4() if asset else None,
    )


def test_asset_collection_goes_under_hardware_not_a_new_laptop_request() -> None:
    assert hd.pick_category(CATEGORIES, "Collect company assets") == ("Hardware", "")


def test_gmail_deactivation_goes_under_access_not_an_email_fault() -> None:
    assert hd.pick_category(CATEGORIES, "Deactivate work Gmail") == ("Access & Identity", "")


def test_a_sub_category_is_chosen_only_when_it_means_taking_back() -> None:
    categories = {"Hardware": ["Laptop Issue", "Asset Return"]}
    assert hd.pick_category(categories, "Collect laptop") == ("Hardware", "Asset Return")


def test_only_it_items_set_up_by_hr_raise_tickets() -> None:
    assert hd.is_it_item(_item("IT", "Collect company assets"))
    assert hd.is_it_item(_item("it", "Deactivate work Gmail"))
    assert not hd.is_it_item(_item("IT/Admin", "Return LAP-014 Dell", asset=True))
    assert not hd.is_it_item(_item("Finance", "Clear advances"))
    assert not hd.is_it_item(_item("Admin", "ID card"))


def test_title_and_items_are_read_back_from_the_item() -> None:
    description = with_items("Collect company assets", ["LAP-014 Dell", "Charger", "ID card"])
    description += "\n\nIn CGB Helpdesk as ticket #T-12."
    item = _item("IT", description)
    assert hd.title_of(item.description) == "Collect company assets"
    assert hd.items_of(item.description) == ["LAP-014 Dell", "Charger", "ID card"]
    assert hd.ticket_state(item) == {"state": "sent", "ref": "T-12", "reason": None}


def test_a_long_item_list_leaves_room_for_the_ticket_note() -> None:
    limit = hd.DESCRIPTION_LIMIT - hd.NOTE_ROOM
    text = with_items(
        "Collect company assets", [f"Item number {n}" for n in range(60)], limit=limit
    )
    assert text is not None and len(text) <= limit
    assert text.endswith("…")


def test_duplicate_and_blank_items_are_dropped() -> None:
    assert with_items("Provision laptop", ["Laptop", " ", "laptop ", "Laptop"]) == (
        "Provision laptop\n\nItems: Laptop, laptop"
    )


def test_a_joiners_own_list_replaces_the_checklists() -> None:
    checklist = "Hand over on day one.\n\nItems: Laptop, Mouse"
    assert with_items(checklist, ["Laptop", "Headset"]) == (
        "Hand over on day one.\n\nItems: Laptop, Headset"
    )
