"""Catch up the podcast archive with newly published Zhuoke episodes."""

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen


COURSE_ID = "zdev25Ro61ZXRQksRQJNQ4G809xMAw"
ORIGIN = "https://www.dedao.cn"
LIST_PATH = "/api/pc/bauhinia/pc/class/purchase/article_list"
ARTICLE_PATH = "/pc/bauhinia/pc/article/info"
AUDIO_DIR = Path(__file__).resolve().parents[1] / "audios" / "zhuoke"
TITLE = re.compile(r"^\s*([0-9]{3})\s*[｜|]\s*(.+)")
MANIFEST = re.compile(r"https://m\.igetget\.com/ddmedia/public/v1/m3u8/\d+/\d+/m\.m3u8")
ARCHIVE_BASELINE = 205
ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"


def dedao_post(path, payload, cookie_header, *, course_id=COURSE_ID):
    request = Request(
        ORIGIN + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": ORIGIN,
            "Referer": f"{ORIGIN}/course/detail?id={course_id}",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        },
    )
    request.add_unredirected_header("Cookie", cookie_header)
    try:
        with urlopen(request, timeout=30) as response:
            result = json.load(response)
    except (URLError, TimeoutError, ValueError) as error:
        status = getattr(error, "code", type(error).__name__)
        raise RuntimeError(f"Dedao {path} request failed ({status}).") from None
    code = result.get("h", {}).get("c")
    if code != 0 or not isinstance(result.get("c"), dict):
        raise RuntimeError(f"Dedao {path} did not return authorized data (code {code}).")
    return result["c"]


def latest_episodes(cookie_header, archived_through):
    cursor = 0
    seen_cursors = {cursor}
    episodes = {}
    while True:
        directory = dedao_post(LIST_PATH, {
            "detail_id": COURSE_ID, "count": 30, "reverse": True, "max_id": cursor,
            "chapter_id": "", "include_edge": False, "is_unlearn": False,
            "max_order_num": 0, "since_id": 0, "since_order_num": 0, "unlearn_switch": False,
        }, cookie_header)
        rows = directory.get("article_list")
        if not isinstance(rows, list) or not rows:
            raise RuntimeError("Dedao returned an empty or incomplete course directory.")

        page_numbers = []
        for row in rows:
            title = TITLE.match(row.get("title") or "")
            if title:
                number = int(title[1])
                page_numbers.append(number)
                episodes[number] = row
        if not cursor and (len(page_numbers) < 2 or page_numbers[0] <= page_numbers[1]):
            raise RuntimeError("Dedao did not return the latest episodes in descending order.")

        if page_numbers and min(page_numbers) <= archived_through:
            newest = max(episodes)
            if newest < archived_through:
                raise RuntimeError("Dedao directory is older than the local archive.")
            required = range(archived_through + 1, newest + 1)
            absent = set(required) - episodes.keys()
            if absent:
                raise RuntimeError(f"Dedao directory skipped episode {min(absent):03d}.")
            return [(number, episodes[number]) for number in required]

        next_cursor = rows[-1].get("id")
        if not isinstance(next_cursor, int) or next_cursor <= 0 or next_cursor in seen_cursors:
            raise RuntimeError("Dedao directory pagination did not advance to older episodes.")
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def episode_manifest(row, cookie_header, *, course_id=COURSE_ID):
    audio = row.get("audio") or {}
    if not MANIFEST.fullmatch(audio.get("mp3_play_url") or ""):
        if not row.get("enid"):
            raise RuntimeError("Dedao did not return an article ID for the episode.")
        detail = dedao_post(ARTICLE_PATH, {"detail_id": row["enid"]}, cookie_header, course_id=course_id)
        audio = (detail.get("article_info") or {}).get("audio") or {}
    url = audio.get("mp3_play_url") or ""
    if not MANIFEST.fullmatch(url):
        raise RuntimeError("Dedao did not return an authorized HLS URL for the episode.")
    try:
        with urlopen(url, timeout=30) as response:
            return url, response.read().decode("utf-8")
    except (URLError, TimeoutError, ValueError):
        raise RuntimeError("Could not load the episode's authorized audio playlist.") from None


def manifest_duration(playlist):
    durations = [float(seconds) for seconds in re.findall(r"(?m)^#EXTINF:([\d.]+),", playlist)]
    if not durations or "#EXT-X-ENDLIST" not in playlist.splitlines():
        raise ValueError("The player did not return a complete VOD playlist.")
    return sum(durations)


def run_media(command):
    try:
        return subprocess.run(command, capture_output=True, check=True, text=True, timeout=300).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise RuntimeError(f"{command[0]} could not read or validate the complete audio.") from None


def audio_filename(number, title):
    # Match the archive's numbered filenames and keep XML/URL punctuation out of the filename.
    safe_title = "".join(character for character in title if character.isalnum())
    return f"{number}{safe_title}.m4a"


def download_episode(number, title, url, playlist, *, destination=None):
    destination = destination or AUDIO_DIR / audio_filename(number, title)
    expected = manifest_duration(playlist)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        temporary = Path(directory) / "episode.m4a"
        run_media([
            "ffmpeg", "-v", "error", "-nostdin", "-rw_timeout", "20000000", "-i", url,
            "-map", "0:a:0", "-c:a", "copy", "-movflags", "+faststart",
            "-metadata", f"title={title}", str(temporary),
        ])
        probe = json.loads(run_media([
            "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
            "stream=codec_type:format=duration", "-of", "json", str(temporary),
        ]))
        if not probe.get("streams") or abs(float(probe["format"]["duration"]) - expected) > 0.25:
            raise RuntimeError(f"Episode {number} failed its duration check.")
        run_media(["ffmpeg", "-v", "error", "-nostdin", "-xerror", "-i", str(temporary), "-f", "null", "-"])
        temporary.replace(destination)
    print(f"Saved {destination.name}", flush=True)


def download_course_audio(number, title, row, cookie, *, course_id, destination):
    for attempt in range(2):
        try:
            url, playlist = episode_manifest(row, cookie, course_id=course_id)
            download_episode(number, title, url, playlist, destination=destination)
            return
        except (RuntimeError, ValueError):
            if attempt:
                raise
            time.sleep(3)


def archived_numbers():
    numbers = set()
    paths = [path for path in AUDIO_DIR.glob("*") if path.is_file()]
    archive = subprocess.run(
        ["git", "ls-tree", "-r", "-z", "--name-only", "HEAD:audios/zhuoke"],
        cwd=AUDIO_DIR.parents[1], capture_output=True, check=True,
    ).stdout.decode("utf-8")
    paths.extend(Path(name) for name in archive.split("\0") if name)
    for path in paths:
        prefix = re.match(r"^[0-9]{3}", path.name)
        if prefix and path.suffix.lower() in {".m4a", ".mp3", ".mp4"}:
            numbers.add(int(prefix[0]))
    feed_path = AUDIO_DIR.parents[1] / "feed/kjck_podcast.xml"
    if feed_path.is_file():
        for item in ET.parse(feed_path).findall("./channel/item"):
            episode = item.findtext(f"{ITUNES}episode", "")
            if (item.findtext(f"{ITUNES}season") == "5" and episode.isdecimal()
                    and item.findtext(f"{ITUNES}episodeType", "full") == "full"):
                numbers.add(int(episode))
    return numbers


def missing_episodes(cookie_header):
    cookie_header = cookie_header.removeprefix("Cookie:").strip()
    if not cookie_header:
        raise RuntimeError("Set the DEDAO_COOKIE repository secret to the Cookie header from a signed-in www.dedao.cn request.")

    archived = archived_numbers()
    archived_through = ARCHIVE_BASELINE
    while archived_through + 1 in archived:
        archived_through += 1
    episodes = [(number, row) for number, row in latest_episodes(cookie_header, archived_through)
                if number not in archived]
    if not episodes:
        print(f"Archive already covers the latest numbered episode (through {archived_through:03d}).")
    else:
        print("Found numbered episodes: " + ", ".join(f"{number:03d}" for number, _ in episodes), flush=True)
    return episodes


def download_episodes(episodes, cookie_header):
    for number, row in episodes:
        try:
            url, playlist = episode_manifest(row, cookie_header)
            download_episode(f"{number:03d}", TITLE.match(row["title"])[2], url, playlist)
        except (RuntimeError, ValueError) as error:
            raise RuntimeError(f"Episode {number:03d}: {error}") from None


def download_latest(cookie_header):
    download_episodes(missing_episodes(cookie_header), cookie_header.removeprefix("Cookie:").strip())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", type=Path, help="write the missing episodes to a temporary plan")
    mode.add_argument("--from-plan", type=Path, help="download the episodes from a temporary plan")
    args = parser.parse_args()
    cookie = os.environ.pop("DEDAO_COOKIE", "").removeprefix("Cookie:").strip()
    try:
        if not cookie:
            raise RuntimeError("Set the DEDAO_COOKIE repository secret before running the downloader.")
        if args.plan:
            episodes = missing_episodes(cookie)
            plan = [(number, {key: row.get(key) for key in ("enid", "title", "audio", "publish_time")})
                    for number, row in episodes]
            args.plan.write_text(json.dumps(plan), encoding="utf-8")
        elif args.from_plan:
            download_episodes(json.loads(args.from_plan.read_text(encoding="utf-8")), cookie)
        else:
            download_latest(cookie)
    except (RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
