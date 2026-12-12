"""Merge one course into the existing serial podcast without replacing old items."""

import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

from generate_zhuoke_feed import ITUNES, episode_number
from zhuoke_courses import COURSES, SPECIALS, episode_parts


def itunes(name):
    return f"{{{ITUNES}}}{name}"


def set_text(parent, tag, value):
    element = parent.find(tag)
    if element is None:
        element = ET.SubElement(parent, tag)
    element.text = value


def enclosure_url(item):
    enclosure = item.find("enclosure")
    return "" if enclosure is None else enclosure.get("url", "")


def title_key(title):
    title = unicodedata.normalize("NFKC", title)
    return "".join(char.lower() for char in title if char.isalnum()).removeprefix("加餐")


def legacy_numbered_items(items, repository):
    prefix = f"https://raw.githubusercontent.com/{repository}/main/audios/zhuoke/"
    return [item for item in items if enclosure_url(item).startswith(prefix)]


def match_legacy(rows, items):
    """Use the title to disambiguate duplicated prefixes in manually named audio."""
    available = list(items)
    matched = {}
    for row in rows:
        _, title = episode_parts(row["title"])
        matches = [item for item in available
                   if title_key(item.findtext("title", "")[3:]) == title_key(title)]
        if len(matches) == 1:
            matched[row["enid"]] = matches[0]
            available.remove(matches[0])
    for row in rows:
        number, _ = episode_parts(row["title"])
        if not number or row["enid"] in matched:
            continue
        matches = [item for item in available if episode_number(item.findtext("title", "")) == number]
        if len(matches) == 1:
            matched[row["enid"]] = matches[0]
            available.remove(matches[0])
    return matched


def set_episode(item, course, number, title, *, unnumbered_course=False):
    is_trailer = not number and any(label in title for label in ("发刊词", "序言"))
    kind = "trailer" if is_trailer else "full" if number or unnumbered_course else "bonus"
    set_text(item, itunes("season"), str(course.season))
    set_text(item, itunes("episodeType"), kind)
    if number:
        set_text(item, itunes("episode"), str(number))
    else:
        previous = item.find(itunes("episode"))
        if previous is not None:
            item.remove(previous)


def item_order(item):
    kind = item.findtext(itunes("episodeType"), "full")
    try:
        day = parsedate_to_datetime(item.findtext("pubDate", "")).timestamp()
    except (TypeError, ValueError, OverflowError):
        day = 0
    return (-int(item.findtext(itunes("season"), "0")), kind != "trailer",
            int(item.findtext(itunes("episode"), "10000")), day)


def write_course_feed(path, course, rows, available, repository):
    tree = ET.parse(path)
    channel = tree.getroot().find("channel")
    existing = channel.findall("item")
    originals = legacy_numbered_items(existing, repository) if course.slug == "technology-5" else []
    legacy = match_legacy(rows, originals)
    by_url = {enclosure_url(item): item for item in existing}
    by_guid = {item.findtext("guid"): item for item in existing}
    release_base = f"https://github.com/{repository}/releases/download/"
    set_text(channel, itunes("type"), "serial")
    if course.feed == SPECIALS:
        seasons = "、".join(f"第 {c.season} 季 {c.title}" for c in COURSES if c.feed == SPECIALS)
        set_text(channel, "description", f"卓克专题课程。{seasons}。")

    unnumbered_course = not any(episode_parts(row["title"])[0] for row in rows)
    for position, row in enumerate(rows, 1):
        identity = row["enid"]
        number, title = episode_parts(row["title"])
        if unnumbered_course:
            number = position
        item = legacy.get(identity)
        if item is None:
            asset = available.get(identity)
            if asset is None:
                continue
            name = asset["name"]
            url = f"{release_base}{course.tag}/{quote(name)}"
            guid = f"dedao-{course.id}-{identity}"
            item = by_url.get(url)
            if item is None and guid in by_guid:
                item = by_guid[guid]
                current = enclosure_url(item)
                if current.startswith(f"{release_base}untagged-") and urlsplit(current).path.endswith(f"/{quote(name)}"):
                    item.find("enclosure").set("url", url)
            if item is None:
                item = ET.SubElement(channel, "item")
                set_text(item, "title", title)
                set_text(item, "description", course.title)
                set_text(item, itunes("author"), "卓克")
                set_text(item, "pubDate", format_datetime(datetime.fromtimestamp(row["publish_time"], timezone.utc)))
                ET.SubElement(item, "guid", {"isPermaLink": "false"}).text = guid
                ET.SubElement(item, "enclosure", {"url": url, "length": str(asset["size"]), "type": "audio/x-m4a"})
                set_text(item, itunes("duration"), str(row["audio"]["duration"]))
        set_episode(item, course, number, title, unnumbered_course=unnumbered_course)

    for item in originals:
        if item.find(itunes("season")) is None:
            set_episode(item, course, None, item.findtext("title", ""))

    items = channel.findall("item")
    for item in items:
        channel.remove(item)
    channel.extend(sorted(items, key=item_order))
    ET.indent(tree, space="  ")
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        temporary = Path(directory) / path.name
        with temporary.open("wb") as output:
            tree.write(output, encoding="utf-8", xml_declaration=True)
            output.write(b"\n")
        temporary.replace(path)
