"""Publish the active Zhuoke season using stable Dedao article IDs."""

import argparse
import json
import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen

from generate_zhuoke_feed import FEED_PATH, enclosure_name
from import_zhuoke_course import Releases, asset_name, prepare_audio
from zhuoke_archive_feed import enclosure_url, itunes, set_episode, set_text, title_key
from zhuoke_courses import COURSES_BY_SLUG, episode_parts, fetch_course
from zhuoke_downloader import ARTICLE_PATH, dedao_post, run_media


COURSE = COURSES_BY_SLUG["technology-5"]
ARTICLE_ID = re.compile(r"[A-Za-z0-9]+")
# 105.mp4 and the named episode 105 have identical encoded and decoded audio.
EPISODE_105_ALIAS = "zhuoke_b93d605547a1ee35e0a233ad85b39218"
ALIAS_QUERY = "?entry=legacy-105"


def season_items(channel):
    return [item for item in channel.findall("item") if item.findtext(itunes("season")) == "5"]


def release_base(repository):
    return f"https://github.com/{repository}/releases/download/{COURSE.tag}/"


def legacy_base(repository):
    return f"https://raw.githubusercontent.com/{repository}/main/audios/zhuoke/"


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


def match_history(items, rows, repository):
    """Match existing RSS entries before any uploads or RSS edits."""
    by_asset = {asset_name(row): row for row in rows}
    by_title = {}
    by_number = {}
    for row in rows:
        number, title = episode_parts(row["title"])
        by_title.setdefault((number or 0, title_key(title)), []).append(row)
        if number:
            by_number.setdefault(number, []).append(row)
    result = []
    issues = []
    seen = set()
    alias = None
    for item in items:
        if item.findtext("guid") == EPISODE_105_ALIAS:
            alias = item
            continue
        title = item.findtext("title", "")
        url = enclosure_url(item)
        if url.startswith(release_base(repository)):
            row = by_asset.get(unquote(urlsplit(url).path.rsplit("/", 1)[-1]))
            matches = [row] if row is not None else []
        elif name := enclosure_name(item, legacy_base(repository)):
            number = episode_key(item)
            # Some legacy entries contain only the episode number in both title and filename.
            if number and title == Path(name).stem == f"{number:03d}":
                matches = by_number.get(number, [])
            else:
                matches = by_title.get((number, title_key(re.sub(r"^\d{3}\s*", "", title))), [])
        else:
            matches = []
        if len(matches) != 1 or matches[0]["enid"] in seen:
            issues.append(f"{title} (no unique catalog match)")
            continue
        row = matches[0]
        if (episode_parts(row["title"])[0] or 0) != episode_key(item):
            issues.append(f"{title} (catalog episode number differs)")
            continue
        try:
            publish_date(row)
        except RuntimeError as error:
            issues.append(str(error))
            continue
        seen.add(row["enid"])
        result.append((item, row))
    if alias is not None:
        candidates = [row for item, row in result if episode_key(item) == 105]
        if len(candidates) == 1 and not episode_key(alias) and enclosure_url(alias).removesuffix(ALIAS_QUERY) in {
            legacy_base(repository) + "105.mp4", release_base(repository) + asset_name(candidates[0]),
        }:
            result.append((alias, candidates[0]))
        else:
            issues.append("105 (could not resolve the verified duplicate audio)")
    if issues:
        raise RuntimeError("Review these season 5 entries:\n" + "\n".join(issues))
    return result


def audio_length(path):
    probe = json.loads(run_media([
        "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
        "stream=codec_name,duration:format=duration", "-of", "json", str(path),
    ]))
    stream = probe["streams"][0]
    duration = float(stream.get("duration") or probe["format"]["duration"])
    if not duration > 0:
        raise ValueError("Invalid audio duration")
    return duration


def verify_audio(path):
    length = audio_length(path)
    run_media(["ffmpeg", "-v", "error", "-nostdin", "-xerror", "-i", str(path),
               "-map", "0:a:0", "-f", "null", "-"])
    return length


def reuse_audio(source_url, target):
    """Reuse an existing file when it can be read and validated."""
    name = unquote(urlsplit(source_url).path.rsplit("/", 1)[-1])
    source = target.with_name("source-" + Path(name).suffix.lower())
    try:
        with urlopen(source_url, timeout=60) as response, source.open("wb") as file:
            shutil.copyfileobj(response, file)
    except HTTPError as error:
        if error.code not in {404, 410}:
            raise RuntimeError(f"Old audio download returned HTTP {error.code}") from None
        return False
    except (URLError, TimeoutError, OSError):
        raise RuntimeError("Could not retrieve the old audio") from None
    try:
        if source.suffix == ".m4a":
            verify_audio(source)
            source.replace(target)
        else:
            expected = audio_length(source)
            command = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(source),
                       "-map", "0:a:0", "-c:a", "copy", "-movflags", "+faststart", str(target)]
            try:
                run_media(command)
            except RuntimeError:
                verify_audio(source)
                command[command.index("copy")] = "aac"
                run_media(command)
            if abs(verify_audio(target) - expected) > 0.25:
                raise ValueError("Audio duration changed during conversion")
        return True
    except (RuntimeError, ValueError, KeyError, IndexError, TypeError, OSError):
        target.unlink(missing_ok=True)
        return False


def prepare_asset(row, old_item, cookie, repository, directory):
    directory.mkdir()
    target = directory / asset_name(row)
    name = enclosure_name(old_item, legacy_base(repository)) if old_item is not None else None
    if name and Path(name).name == name and reuse_audio(legacy_base(repository) + quote(name), target):
        return target, "reused"
    return prepare_audio(COURSE, row, cookie, directory), "downloaded"


def verified_url(asset, repository, *, alias=False):
    url = release_base(repository) + quote(asset["name"])
    if alias:
        url += ALIAS_QUERY
    request = Request(url, headers={"Range": "bytes=0-0"})
    try:
        with urlopen(request, timeout=30) as response:
            if (response.status != 206
                    or response.headers.get("Content-Range") != f"bytes 0-0/{asset['size']}"):
                raise RuntimeError(f"Public audio range check failed for {asset['name']}")
    except (URLError, TimeoutError):
        raise RuntimeError(f"Public audio is unavailable for {asset['name']}") from None
    return url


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


def publish(rows_and_items, cookie, repository, token, tree, channel, path):
    if not rows_and_items:
        return
    for _, row in rows_and_items:
        publish_date(row)
        if not ARTICLE_ID.fullmatch(row.get("enid") or ""):
            raise RuntimeError("Invalid Dedao article ID")
    releases = Releases(repository, token, upload_interval=2)
    release = releases.release(COURSE)
    assets = releases.assets(release)
    missing = {}
    for item, row in rows_and_items:
        name = asset_name(row)
        if name not in assets:
            missing.setdefault(name, (item, row))
    pending = list(missing.values())
    counts = {"existing": len({asset_name(row) for _, row in rows_and_items}) - len(pending),
              "reused": 0, "downloaded": 0}
    print(f"{len(rows_and_items)} episodes checked, {len(pending)} Release assets to prepare.", flush=True)
    with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=4) as pool:
        # Keep at most four local preparations ahead of the upload loop.
        for start in range(0, len(pending), 4):
            batch = pending[start:start + 4]
            prepared = [pool.submit(prepare_asset, row, item, cookie, repository, Path(directory) / row["enid"])
                        for item, row in batch]
            for (_, row), future in zip(batch, prepared):
                try:
                    audio, source = future.result()
                    assets[audio.name] = releases.upload(release, audio)
                    shutil.rmtree(audio.parent)
                    counts[source] += 1
                    print(f"{source}: {row['title']}", flush=True)
                except (RuntimeError, ValueError, OSError) as error:
                    raise RuntimeError(f"{row['title']}: {error}") from None
    releases.publish(release)
    selected = [assets[asset_name(row)] for _, row in rows_and_items]
    def check_asset(pair):
        (item, _), asset = pair
        if item is not None and item.findtext("guid") == EPISODE_105_ALIAS:
            return verified_url(asset, repository, alias=True)
        return verified_url(asset, repository)

    with ThreadPoolExecutor(max_workers=8) as pool:
        urls = list(pool.map(check_asset, zip(rows_and_items, selected)))

    changed = False
    for (item, row), asset, url in zip(rows_and_items, selected, urls):
        date = publish_date(row)
        number, title = episode_parts(row["title"])
        enclosure = {"url": url, "length": str(asset["size"]), "type": "audio/mp4"}
        if item is None:
            item = ET.Element("item")
            set_text(item, "description", COURSE.title)
            set_text(item, itunes("author"), "卓克")
            set_text(item, itunes("duration"), str(int(row["audio"]["duration"])))
            ET.SubElement(item, "guid", {"isPermaLink": "false"}).text = f"dedao-{COURSE.id}-{row['enid']}"
            ET.SubElement(item, "enclosure")
            set_episode(item, COURSE, number, title)
            channel.insert(list(channel).index(season_items(channel)[0]), item)
            changed = True
        if item.findtext("guid") == EPISODE_105_ALIAS:
            title += "（旧条目）"
        if item.findtext("title") != title:
            set_text(item, "title", title)
            changed = True
        if item.findtext("pubDate") != date or item.find("enclosure").attrib != enclosure:
            set_text(item, "pubDate", date)
            item.find("enclosure").attrib = enclosure
            changed = True
    if changed:
        write_feed(tree, channel, path)
    print(f"Verified {len(selected)} public assets and publication dates: {counts}.", flush=True)


def migrate(cookie, repository, token, path=FEED_PATH):
    tree = ET.parse(path)
    channel = tree.getroot().find("channel")
    items = season_items(channel)
    if not items:
        raise RuntimeError("No season 5 entries in the feed")
    pairs = match_history(items, fetch_course(COURSE, cookie), repository)
    publish(pairs, cookie, repository, token, tree, channel, path)


def update(plan, cookie, repository, token, path=FEED_PATH):
    tree = ET.parse(path)
    channel = tree.getroot().find("channel")
    present = {episode_key(item) for item in season_items(channel)}
    pending = []
    for number, row in plan:
        if number in present:
            continue
        if not (row.get("audio") or {}).get("duration"):
            detail = dedao_post(ARTICLE_PATH, {"detail_id": row["enid"]}, cookie)
            row = {**row, "audio": (detail.get("article_info") or {}).get("audio") or {}}
        try:
            if int(row["audio"]["duration"]) <= 0:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise RuntimeError(f"No valid duration for {row['title']}") from None
        pending.append((None, row))
    publish(pending, cookie, repository, token, tree, channel, path)


def rebuild(repository, path=FEED_PATH):
    tree = ET.parse(path)
    channel = tree.getroot().find("channel")
    items = season_items(channel)
    if not items:
        raise RuntimeError("No season 5 entries in the feed")
    for item in items:
        url = enclosure_url(item)
        if not (url.startswith(release_base(repository)) or enclosure_name(item, legacy_base(repository))):
            raise RuntimeError(f"Unexpected season 5 audio URL for {item.findtext('title')}")
    if items != sorted(items, key=episode_key, reverse=True):
        write_feed(tree, channel, path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--migrate", action="store_true")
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
            token = os.environ.pop("GH_TOKEN")
            if args.migrate:
                migrate(cookie, repository, token)
            else:
                update(json.loads(args.from_plan.read_text()), cookie, repository, token)
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
