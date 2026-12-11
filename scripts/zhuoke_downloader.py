"""Catch up the podcast archive with newly published Zhuoke episodes."""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from playwright.sync_api import TimeoutError as BrowserTimeout
from playwright.sync_api import sync_playwright


COURSE_ID = "zdev25Ro61ZXRQksRQJNQ4G809xMAw"
# The article reader exposes the full course directory in its sidebar.
DIRECTORY_URL = "https://www.dedao.cn/course/article?id=Mr9mzb36pP4JL5oDQnXkWqB2EYNegL"
AUDIO_DIR = Path(__file__).resolve().parents[1] / "audios" / "zhuoke"
TITLE = re.compile(r"^\s*([0-9]{3})｜([^\n]+)", re.MULTILINE)
MANIFEST = re.compile(r"https://m\.igetget\.com/ddmedia/public/v1/m3u8/\d+/\d+/m\.m3u8")
ARCHIVE_BASELINE = 205


def latest_titles(page, archived_through):
    response = page.goto(DIRECTORY_URL, wait_until="domcontentloaded", timeout=60_000)
    if not response or not response.ok:
        raise RuntimeError(f"Dedao course page returned HTTP {response.status if response else 'unknown'}.")
    try:
        page.locator(f'a[href*="id={COURSE_ID}"]').first.wait_for(timeout=25_000)
    except BrowserTimeout:
        signed_in = page.evaluate("() => window.__INITIAL_STATE__?.isLogin ?? null")
        raise RuntimeError(f"Dedao article reader did not show the expected course (isLogin={signed_in}).") from None
    print("Opened the course directory in the article reader.", flush=True)
    try:
        page.locator(".course-filter").click(timeout=20_000)
    except BrowserTimeout:
        raise RuntimeError("The course directory did not show the sort control.") from None
    try:
        page.get_by_text("倒序", exact=True).filter(visible=True).click(timeout=15_000)
    except BrowserTimeout:
        raise RuntimeError("The course sort menu did not show a descending option.") from None
    page.wait_for_function(
        r"""() => {
            const numbers = [...document.querySelectorAll('li')]
                .map(row => row.innerText?.match(/^\s*([0-9]{3})｜/m))
                .filter(Boolean).slice(0, 2).map(match => Number(match[1]));
            return numbers.length === 2 && numbers[0] > numbers[1];
        }""",
        timeout=30_000,
    )
    rows = page.locator("li").filter(has_text=TITLE)
    print("Verified that the course directory is sorted newest first.", flush=True)
    while True:
        episodes = dict(TITLE.search(text).groups() for text in rows.all_inner_texts())
        newest = max(map(int, episodes))
        absent = {f"{number:03d}" for number in range(archived_through + 1, newest + 1)} - episodes.keys()
        if not absent:
            return [(number, title) for number, title in episodes.items() if int(number) > archived_through]

        next_number = f"{max(map(int, absent)):03d}｜"
        page.locator(".course-schedule .ps").evaluate("element => { element.scrollTop = element.scrollHeight; }")
        page.locator("li").filter(has_text=re.compile(rf"^\s*{next_number}", re.MULTILINE)).first.wait_for(timeout=15_000)


def episode_manifest(page, number):
    prefix = f"{number}｜"
    page.locator("li").filter(has_text=re.compile(rf"^\s*{prefix}", re.MULTILINE)).first.click()
    page.wait_for_function("prefix => document.title.startsWith(prefix)", arg=prefix)
    player = page.context.new_page()
    try:
        player.goto(page.url, wait_until="domcontentloaded", timeout=60_000)
        with player.expect_response(
            lambda response: response.ok and MANIFEST.fullmatch(response.url), timeout=30_000
        ) as playback:
            player.locator("button.dd-audio-icon").click(timeout=30_000)
        response = playback.value
        return response.url, response.text()
    finally:
        player.close()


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


def download_episode(number, title, url, playlist):
    # Match the archive's numbered filenames and keep XML/URL punctuation out of the filename.
    safe_title = "".join(character for character in title if character.isalnum())
    destination = AUDIO_DIR / f"{number}{safe_title}.m4a"
    expected = manifest_duration(playlist)
    with tempfile.TemporaryDirectory(dir=AUDIO_DIR) as directory:
        temporary = Path(directory) / "episode.m4a"
        run_media([
            "ffmpeg", "-v", "error", "-nostdin", "-rw_timeout", "20000000", "-i", url,
            "-map", "0:a:0", "-c:a", "copy", "-metadata", f"title={title}", str(temporary),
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


def archived_numbers():
    numbers = set()
    paths = [path for path in AUDIO_DIR.iterdir() if path.is_file()]
    archive = subprocess.run(
        ["git", "ls-tree", "-r", "-z", "--name-only", "HEAD:audios/zhuoke"],
        cwd=AUDIO_DIR.parents[1], capture_output=True, check=True,
    ).stdout.decode("utf-8")
    paths.extend(Path(name) for name in archive.split("\0") if name)
    for path in paths:
        prefix = re.match(r"^[0-9]{3}", path.name)
        if prefix and path.suffix.lower() in {".m4a", ".mp3", ".mp4"}:
            numbers.add(int(prefix[0]))
    return numbers


def download_latest(cookie_header):
    cookies = []
    for item in cookie_header.removeprefix("Cookie:").split(";"):
        name, separator, value = item.strip().partition("=")
        if separator and name:
            cookies.append({"name": name, "value": value, "url": "https://www.dedao.cn/", "secure": True})
    if not cookies:
        raise RuntimeError("Set the DEDAO_COOKIE repository secret to the Cookie header from a signed-in www.dedao.cn request.")

    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    archived = archived_numbers()
    archived_through = ARCHIVE_BASELINE
    while archived_through + 1 in archived:
        archived_through += 1
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 1920, "height": 1080}, locale="zh-CN")
        context.add_cookies(cookies)
        page = context.new_page()
        try:
            episodes = latest_titles(page, archived_through)
        except BrowserTimeout:
            raise RuntimeError("Could not verify the complete course directory. Check the login session and list pagination.") from None
        if not episodes:
            print(f"Archive already covers the latest numbered episode (through {archived_through:03d}).")
        else:
            print("Found numbered episodes: " + ", ".join(number for number, _ in episodes), flush=True)
        for number, title in episodes:
            if int(number) in archived:
                continue
            try:
                url, playlist = episode_manifest(page, number)
            except BrowserTimeout:
                raise RuntimeError(f"Episode {number} did not load a playable audio stream. Check the course access and session.") from None
            download_episode(number, title, url, playlist)


if __name__ == "__main__":
    try:
        download_latest(os.environ.pop("DEDAO_COOKIE", ""))
    except (RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
