"""Languages and tags of a catalog game, kept up with Steam after it is listed.

A catalog record is read in full only when something is missing, or when its
date or Followers change, which after launch is almost never: on 2026-12-23 the
released games had last been read 53 days ago (median), and Loftia still showed
no Traditional Chinese. The price check reads every game several times a day,
so it asks for these two as well.
"""
from __future__ import annotations

from radar_backend.domain.content import read_support

TAG_LIMIT = 20
LABEL_KEYS = ("language_support", "tags", "tag_ids", "tag_labels_zh_tw", "tag_labels_language",
              "tags_fetch_status", "tags_source", "tag_labels_source", "tags_checked_at")


def changed_languages(record: dict, item: dict) -> dict:
    """Steam's languages when the record says otherwise; an item listing none changes nothing."""
    support = read_support(item)
    known = support["english"] is not None
    return {"language_support": support} if known and support != record.get("language_support") else {}


def tags_changed(record: dict, item: dict) -> bool:
    """Whether Steam lists other tags, or in another order (the page shows the first few)."""
    listed = item.get("tagids")
    listed = [tag for tag in listed if type(tag) is int and tag > 0] if isinstance(listed, list) else []
    ids = record.get("tag_ids") or {}
    known = [ids.get(name) for name in record.get("tags") or []]
    return bool(listed) and list(dict.fromkeys(listed))[:TAG_LIMIT] != known


def valid_labels(fields: object) -> bool:
    """Only languages and tags, in the shape the catalog keeps them."""
    return (isinstance(fields, dict) and set(fields) <= set(LABEL_KEYS)
            and isinstance(fields.get("language_support"), dict) and isinstance(fields.get("tags"), list))
