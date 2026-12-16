"""Save newly published Zhuoke season five episodes to Git and update their RSS."""

import argparse
import json
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import quote

from generate_zhuoke_feed import AUDIO_PATH, FEED_PATH, MEDIA_TYPES, enclosure_name
from zhuoke_archive_feed import itunes, set_episode, set_text
from zhuoke_courses import COURSES_BY_SLUG, episode_parts
from zhuoke_downloader import ARTICLE_PATH, AUDIO_DIR, audio_filename, dedao_post, download_course_audio


COURSE = COURSES_BY_SLUG["technology-5"]
ARTICLE_ID = re.compile(r"[A-Za-z0-9]+")


def season_items(channel):
    return [item for item in channel.findall("item") if item.findtext(itunes("season")) == "5"]


def audio_base(repository):
    return f"https://raw.githubusercontent.com/{repository}/main/{AUDIO_PATH.as_posix()}/"


def publish_date(row):
    try:
        timestamp = int(row["publish_time"])
        if timestamp <= 0:
            raise ValueError
        return format_datetime(datetime.fromtimestamp(timestamp, timezone.utc))
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        raise RuntimeError(f"No valid publication time for {row['title']}") from None


def episode_key(item):
    return int(item.findtext(itunes("episode"), "0"))


def write_feed(tree, channel, path):
    items = channel.findall("item")
    ordered = iter(sorted(season_items(channel), key=episode_key, reverse=True))
    for item in items:
        channel.remove(item)
        channel.append(next(ordered) if item.findtext(itunes("season")) == "5" else item)
    ET.indent(tree, space="  ")
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        temp = Path(directory) / path.name
        with temp.open("wb") as file:
            tree.write(file, encoding="utf-8", xml_declaration=True)
            file.write(b"\n")
        temp.replace(path)


def update(plan, cookie, repository, path=FEED_PATH, audio_dir=AUDIO_DIR):
    if not plan:
        return
    tree = ET.parse(path)
    channel = tree.getroot().find("channel")
    items = season_items(channel)
    if not items:
        raise RuntimeError("No season 5 entries in the feed")
    present = {episode_key(item) for item in items}
    pending = []
    for number, row in plan:
        if number in present:
            continue
        catalog_number, title = episode_parts(row["title"])
        if number != catalog_number or not ARTICLE_ID.fullmatch(row.get("enid") or ""):
            raise RuntimeError(f"Invalid episode identity for {row['title']}")
        date = publish_date(row)
        audio = row.get("audio") or {}
        if not audio.get("duration"):
            detail = dedao_post(ARTICLE_PATH, {"detail_id": row["enid"]}, cookie)
            audio = (detail.get("article_info") or {}).get("audio") or {}
            row = {**row, "audio": audio}
        try:
            duration = int(audio["duration"])
            if duration <= 0:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise RuntimeError(f"No valid duration for {row['title']}") from None
        pending.append((number, title, row, date, duration))
        present.add(number)
    if not pending:
        return

    audio_dir.mkdir(parents=True, exist_ok=True)
    insertion = list(channel).index(items[0])
    with tempfile.TemporaryDirectory(dir=audio_dir) as directory, ThreadPoolExecutor(max_workers=4) as pool:
        downloads = []
        for number, title, row, _, _ in pending:
            prefix = f"{number:03d}"
            audio = Path(directory) / audio_filename(prefix, title)
            future = pool.submit(download_course_audio, prefix, title, row, cookie,
                                 course_id=COURSE.id, destination=audio)
            downloads.append((audio, future))
        for (number, title, row, date, duration), (audio, future) in zip(pending, downloads):
            try:
                future.result()
            except (RuntimeError, ValueError) as error:
                raise RuntimeError(f"Episode {number:03d}: {error}") from None
            item = ET.Element("item")
            set_text(item, "description", COURSE.title)
            set_text(item, itunes("author"), "卓克")
            set_text(item, itunes("duration"), str(duration))
            ET.SubElement(item, "guid", {"isPermaLink": "false"}).text = f"dedao-{COURSE.id}-{row['enid']}"
            ET.SubElement(item, "enclosure", {
                "url": audio_base(repository) + quote(audio.name),
                "length": str(audio.stat().st_size),
                "type": MEDIA_TYPES[audio.suffix],
            })
            set_episode(item, COURSE, number, title)
            set_text(item, "title", title)
            set_text(item, "pubDate", date)
            channel.insert(insertion, item)
        for audio, _ in downloads:
            audio.replace(audio_dir / audio.name)
    write_feed(tree, channel, path)


def rebuild(repository, path=FEED_PATH):
    tree = ET.parse(path)
    channel = tree.getroot().find("channel")
    items = season_items(channel)
    if not items:
        raise RuntimeError("No season 5 entries in the feed")
    for item in items:
        if not enclosure_name(item, audio_base(repository)):
            raise RuntimeError(f"Unexpected season 5 audio URL for {item.findtext('title')}")
    if items != sorted(items, key=episode_key, reverse=True):
        write_feed(tree, channel, path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--from-plan", type=Path)
    mode.add_argument("--rebuild", action="store_true")
    args = parser.parse_args()
    repository = os.environ["GITHUB_REPOSITORY"]
    try:
        if args.rebuild:
            rebuild(repository)
        else:
            cookie = os.environ.pop("DEDAO_COOKIE", "").removeprefix("Cookie:").strip()
            if not cookie:
                raise RuntimeError("DEDAO_COOKIE is required")
            update(json.loads(args.from_plan.read_text()), cookie, repository)
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
