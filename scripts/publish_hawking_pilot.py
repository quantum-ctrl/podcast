"""Prepare and verify the single Hawking episode used for the Releases pilot."""

import argparse
import json
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

from zhuoke_downloader import LIST_PATH, dedao_post, download_episode, episode_manifest, manifest_duration, run_media


COURSE_ID = "zdev25Ro61ZXRQksOjJNQ4G809xMAw"
ARTICLE_ID = "Ozpeyw8lG6QaXknnEEJRd1ZoA75NLB"
TITLE = "科学成就：奇点定理和霍金辐射"
TAG = "zhuoke-hawking-pilot"
ASSET = "hawking-01.m4a"
ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM = "http://www.w3.org/2005/Atom"
FEED = Path("feed/zhuoke-specials.xml")


class PreserveHeadRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirect = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirect is not None and req.get_method() == "HEAD":
            redirect.method = "HEAD"
        return redirect


def prepare(directory, cookie):
    if not cookie:
        raise RuntimeError("The repository's DEDAO_COOKIE is required for the selected episode.")
    catalog = dedao_post(LIST_PATH, {
        "detail_id": COURSE_ID, "count": 30, "reverse": False, "max_id": 0,
        "chapter_id": "", "include_edge": False, "is_unlearn": False,
        "max_order_num": 0, "since_id": 0, "since_order_num": 0, "unlearn_switch": False,
    }, cookie, course_id=COURSE_ID)
    row = next((row for row in catalog.get("article_list", []) if row.get("enid") == ARTICLE_ID), None)
    if row is None or TITLE not in row.get("title", ""):
        raise RuntimeError("The selected Hawking episode was not found in the purchased course.")

    manifest_url, playlist = episode_manifest(row, cookie, course_id=COURSE_ID)
    download_episode("01", TITLE, manifest_url, playlist, destination=directory / ASSET)
    metadata = {"published_at": row.get("publish_time"), "duration": round(manifest_duration(playlist))}
    (directory / "episode.json").write_text(json.dumps(metadata), encoding="utf-8")


def verify_release(url, size, source_path=None):
    opener = build_opener(PreserveHeadRedirect())
    with opener.open(Request(url, method="HEAD"), timeout=30) as response:
        content_type = response.headers.get_content_type()
        if (response.status != 200 or int(response.headers.get("Content-Length", 0)) != size
                or content_type not in {"audio/mp4", "audio/x-m4a", "application/octet-stream"}):
            raise RuntimeError("Release HEAD did not return a supported media response and the expected length.")
    # GitHub's download redirect can serve a generic MIME type. Verify the bytes and audio below.
    print(f"HEAD 200, {content_type}, {size} bytes.", flush=True)

    for start in (0, size // 2, size - 1024):
        end = start + 1023
        request = Request(url, headers={"Range": f"bytes={start}-{end}"})
        with opener.open(request, timeout=30) as response:
            data = response.read(1025)
            if (response.status != 206 or response.headers.get("Content-Range") != f"bytes {start}-{end}/{size}"
                    or len(data) != 1024):
                raise RuntimeError(f"Release did not honor the byte range {start}-{end}.")
        if source_path is not None:
            with source_path.open("rb") as source:
                source.seek(start)
                if data != source.read(1024):
                    raise RuntimeError(f"Release byte range {start}-{end} did not match the verified audio.")
        print(f"Range {start}-{end}: HTTP 206, {len(data)} bytes.", flush=True)

    for position in (0, 330, 620):
        progress = run_media([
            "ffmpeg", "-v", "error", "-nostdin", "-rw_timeout", "20000000", "-ss", str(position),
            "-i", url, "-map", "0:a:0", "-t", "2", "-progress", "pipe:1", "-f", "null", "-",
        ])
        times = [int(value) for line in progress.splitlines() if line.startswith("out_time_us=")
                 and (value := line.split("=", 1)[1]).isdigit()]
        if max(times, default=0) < 1_900_000:
            raise RuntimeError(f"Could not decode two seconds of Release audio after seeking to {position}s.")
        print(f"Decoded Release audio after seeking to {position}s.", flush=True)


def write_feed(repository, size, metadata):
    github = f"https://github.com/{repository}"
    media_url = f"{github}/releases/download/{TAG}/{ASSET}"
    raw = f"https://raw.githubusercontent.com/{repository}/main"
    timestamp = metadata.get("published_at")
    # The original episode page shows 2019-08-25 16:58 in Beijing time.
    published = (datetime.fromtimestamp(timestamp, timezone.utc) if isinstance(timestamp, int) and timestamp > 0
                 else datetime(2019, 8, 25, 8, 58, tzinfo=timezone.utc))

    ET.register_namespace("itunes", ITUNES)
    ET.register_namespace("atom", ATOM)
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "卓克专题"
    ET.SubElement(channel, "link").text = f"{github}/releases/tag/{TAG}"
    ET.SubElement(channel, "description").text = "卓克专题课程。当前试点为《科学人物课：霍金》。"
    ET.SubElement(channel, "language").text = "zh-cn"
    ET.SubElement(channel, f"{{{ATOM}}}link", {"href": f"{raw}/{FEED.as_posix()}", "rel": "self", "type": "application/rss+xml"})
    ET.SubElement(channel, f"{{{ITUNES}}}author").text = "卓克"
    ET.SubElement(channel, f"{{{ITUNES}}}image", {"href": f"{raw}/feed/zhuoke-specials.png"})
    ET.SubElement(channel, f"{{{ITUNES}}}category", {"text": "Science"})
    ET.SubElement(channel, f"{{{ITUNES}}}explicit").text = "false"
    ET.SubElement(channel, f"{{{ITUNES}}}type").text = "serial"
    ET.SubElement(channel, f"{{{ITUNES}}}block").text = "Yes"

    item = ET.SubElement(channel, "item")
    ET.SubElement(item, "title").text = TITLE
    ET.SubElement(item, "description").text = "《科学人物课：霍金》第 1 讲"
    ET.SubElement(item, "link").text = f"https://www.dedao.cn/course/article?id={ARTICLE_ID}"
    ET.SubElement(item, "guid", {"isPermaLink": "false"}).text = f"dedao-{ARTICLE_ID}"
    ET.SubElement(item, "pubDate").text = format_datetime(published, usegmt=True)
    ET.SubElement(item, "enclosure", {"url": media_url, "length": str(size), "type": "audio/x-m4a"})
    ET.SubElement(item, f"{{{ITUNES}}}season").text = "1"
    ET.SubElement(item, f"{{{ITUNES}}}episode").text = "1"
    ET.SubElement(item, f"{{{ITUNES}}}episodeType").text = "full"
    ET.SubElement(item, f"{{{ITUNES}}}duration").text = str(metadata["duration"])

    ET.indent(rss, space="  ")
    content = ET.tostring(rss, encoding="utf-8", xml_declaration=True) + b"\n"
    if FEED.exists() and FEED.read_bytes() != content:
        raise RuntimeError("An existing specials RSS has different content; refusing to replace it with a pilot.")
    FEED.write_bytes(content)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("prepare", "verify-and-write"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.stage == "prepare":
        prepare(args.directory, os.environ.pop("DEDAO_COOKIE", "").removeprefix("Cookie:").strip())
    else:
        repository = os.environ["GITHUB_REPOSITORY"]
        path = args.directory / ASSET
        size = path.stat().st_size
        verify_release(f"https://github.com/{repository}/releases/download/{TAG}/{ASSET}", size, path)
        metadata = json.loads((args.directory / "episode.json").read_text(encoding="utf-8"))
        write_feed(repository, size, metadata)
