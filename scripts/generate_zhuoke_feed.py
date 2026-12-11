"""Update Zhuoke RSS using new audio and retain the original entries."""

import argparse
import hashlib
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
AUDIO_PATH = Path("audios/zhuoke")
FEED_PATH = ROOT / "feed/kjck_podcast.xml"
ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"
BASE_DATE = datetime(2026, 1, 1, tzinfo=timezone.utc)
MEDIA_TYPES = {".m4a": "audio/mp4", ".mp3": "audio/mpeg", ".mp4": "video/mp4"}
for prefix, namespace in (
    ("itunes", ITUNES),
    ("atom", "http://www.w3.org/2005/Atom"),
    ("podcast", "https://podcastindex.org/namespace/1.0"),
):
    ET.register_namespace(prefix, namespace)


def episode_number(title):
    prefix = re.match(r"^[0-9]{3}", title)
    return int(prefix[0]) if prefix else -1


def audio_duration(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
         "default=noprint_wrappers=1:nokey=1", str(path)],
        check=True, capture_output=True, text=True, timeout=30,
    )
    seconds = round(float(result.stdout.strip()))
    if seconds <= 0:
        raise ValueError(f"Invalid audio duration for {path.name}")
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def enclosure_name(item, base_url):
    url = item.find("enclosure")
    if url is not None:
        host = urlsplit(url.get("url", ""))
        base = urlsplit(base_url)
        if host.netloc == base.netloc and host.path.startswith(base.path):
            return unquote(host.path.removeprefix(base.path))
    return None


def new_item(path, base_url, author, used_dates, *, serial=False):
    duration = audio_duration(path)
    date = BASE_DATE + timedelta(days=episode_number(path.stem))
    while format_datetime(date) in used_dates:
        date += timedelta(seconds=1)
    pub_date = format_datetime(date)
    used_dates.add(pub_date)

    item = ET.Element("item")
    ET.SubElement(item, "title").text = path.stem
    ET.SubElement(item, f"{{{ITUNES}}}author").text = author
    ET.SubElement(item, "pubDate").text = pub_date
    ET.SubElement(item, "enclosure", {
        "url": base_url + quote(path.name),
        "length": str(path.stat().st_size),
        "type": MEDIA_TYPES[path.suffix.lower()],
    })
    ET.SubElement(item, f"{{{ITUNES}}}duration").text = duration
    # Match the previous shell generator's hash of the quoted title.
    ET.SubElement(item, "guid", {"isPermaLink": "false"}).text = (
        "zhuoke_" + hashlib.md5(f'"{path.stem}"'.encode()).hexdigest()
    )
    if serial:
        ET.SubElement(item, f"{{{ITUNES}}}season").text = "5"
        number = episode_number(path.stem)
        kind = "full" if number > 0 else "trailer" if "发刊词" in path.stem else "bonus"
        ET.SubElement(item, f"{{{ITUNES}}}episodeType").text = kind
        if number > 0:
            ET.SubElement(item, f"{{{ITUNES}}}episode").text = str(number)
    ET.indent(item, space="\t")
    item.tail = "\n"
    return item


def update_feed(paths, feed_path=FEED_PATH, repository="quantum-ctrl/podcast", rebuild=False):
    files = sorted({path for path in paths if path.is_file() and path.suffix.lower() in MEDIA_TYPES})
    if not files:
        if rebuild:
            raise ValueError("No Zhuoke audio found; refusing to publish an empty feed")
        return 0

    base_url = f"https://raw.githubusercontent.com/{repository}/main/{AUDIO_PATH.as_posix()}/"
    tree = ET.parse(feed_path)
    channel = tree.getroot().find("channel")
    if channel is None:
        raise ValueError("The Zhuoke RSS has no channel")
    existing = channel.findall("item")
    by_name = {enclosure_name(item, base_url): item for item in existing}
    used_dates = {item.findtext("pubDate") for item in existing}
    author = channel.findtext(f"{{{ITUNES}}}author") or "卓克"
    serial = channel.findtext(f"{{{ITUNES}}}type") == "serial"
    additions = {path.name: new_item(path, base_url, author, used_dates, serial=serial)
                 for path in files if path.name not in by_name}
    if not rebuild and not additions:
        return 0

    if rebuild:
        names = {path.name for path in files}
        items = [item for item in existing if enclosure_name(item, base_url) in names
                 or enclosure_name(item, base_url) is None]
    else:
        items = list(existing)
    items.extend(additions.values())
    items.sort(key=lambda item: (
        int(item.findtext(f"{{{ITUNES}}}season", "5")),
        int(item.findtext(f"{{{ITUNES}}}episode")) if item.findtext(f"{{{ITUNES}}}episode") else
        episode_number(item.findtext("title", "")),
    ), reverse=True)
    if items == existing:
        return 0
    for item in existing:
        channel.remove(item)
    channel.extend(items)

    with tempfile.TemporaryDirectory(dir=feed_path.parent) as directory:
        temporary = Path(directory) / feed_path.name
        with temporary.open("wb") as output:
            tree.write(output, encoding="utf-8", xml_declaration=True)
            output.write(b"\n")
        temporary.replace(feed_path)
    return len(additions)


def untracked_audio():
    names = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard", "-z", "--", AUDIO_PATH.as_posix()],
        cwd=ROOT,
    ).decode("utf-8")
    return [ROOT / name for name in names.split("\0") if name]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rebuild", action="store_true", help="reconcile RSS with the full audio archive")
    args = parser.parse_args()
    repo = os.environ.get("GITHUB_REPOSITORY", "quantum-ctrl/podcast")
    paths = (ROOT / AUDIO_PATH).iterdir() if args.rebuild else untracked_audio()
    count = update_feed(paths, repository=repo, rebuild=args.rebuild)
    print(f"Added {count} new Zhuoke RSS entr{'y' if count == 1 else 'ies'}.")
