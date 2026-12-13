"""Import one authorized course into its GitHub Release and existing podcast RSS."""

import argparse
import hashlib
import json
import os
import tempfile
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from zhuoke_archive_feed import legacy_numbered_items, match_legacy, write_course_feed
from zhuoke_courses import COURSES_BY_SLUG, episode_parts, fetch_course
from zhuoke_downloader import ARTICLE_PATH, dedao_post, download_episode, episode_manifest


HAWKING_PILOT = "Ozpeyw8lG6QaXknnEEJRd1ZoA75NLB"
ASSET_FILENAMES = {
    HAWKING_PILOT: "hawking-01.m4a",
    # GitHub returned a persistent filename conflict for the article-ID-only name.
    "yNwelz6kDn0aKeRkbBV7qLAO3Bb51j": "184-yNwelz6kDn0aKeRkbBV7qLAO3Bb51j.m4a",
    # Release filenames collide case-insensitively with vz6E94NYDg2JjQWEOGVL3rAkWQjnwp.
    "vz6E94NYDg2JjQWEoGVL3rAkWQjnwp": "016-vz6E94NYDg2JjQWEoGVL3rAkWQjnwp.m4a",
}


class ReleaseHTTPError(RuntimeError):
    def __init__(self, method, status):
        super().__init__(f"GitHub Releases {method} returned HTTP {status}")
        self.status = status


class Releases:
    def __init__(self, repository, token, *, upload_interval=10):
        self.api = f"https://api.github.com/repos/{repository}/releases"
        self.token = token
        self.next_upload = 0
        self.upload_interval = upload_interval

    def request(self, url, method="GET", data=None, content_type="application/json"):
        host = urlsplit(url)
        if host.scheme != "https" or host.netloc not in {"api.github.com", "uploads.github.com"}:
            raise RuntimeError("Invalid GitHub Releases endpoint")
        if isinstance(data, dict):
            data = json.dumps(data).encode()
        request = Request(url, method=method, data=data, headers={
            "Accept": "application/vnd.github+json", "Content-Type": content_type,
        })
        request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        for attempt in range(4):
            try:
                with urlopen(request, timeout=90) as response:
                    return None if response.status == 204 else json.load(response)
            except HTTPError as error:
                body = error.read(2048).decode(errors="replace").lower()
                throttled = "rate limit" in body or error.code == 429
                if attempt == 3 or error.code not in {403, 429} or not throttled:
                    raise ReleaseHTTPError(method, error.code) from None
                delay = int(error.headers.get("Retry-After", 60 * (2 ** attempt)))
                if error.headers.get("X-RateLimit-Remaining") == "0":
                    reset = int(error.headers.get("X-RateLimit-Reset", 0))
                    delay = max(delay, reset - time.time() + 1)
                print(f"GitHub asked to pause for {int(delay)} seconds.", flush=True)
                time.sleep(delay)

    def list(self, url):
        for page in range(1, 21):
            records = self.request(f"{url}?per_page=100&page={page}")
            yield from records
            if len(records) < 100:
                return
        raise RuntimeError("GitHub Releases pagination exceeded the supported archive size")

    def release(self, course):
        for release in self.list(self.api):
            if release["tag_name"] == course.tag:
                return release
        return self.request(self.api, "POST", {
            "tag_name": course.tag, "target_commitish": "main", "name": course.title,
            "body": f"{course.title}，按得到课程目录归档。", "draft": True, "make_latest": "false",
        })

    def assets(self, release):
        return {asset["name"]: asset for asset in self.list(f"{self.api}/{release['id']}/assets")
                if asset.get("state") == "uploaded" and asset.get("size", 0) > 0}

    def upload(self, release, path):
        url = release["upload_url"].partition("{")[0] + "?" + urlencode({"name": path.name})
        data = path.read_bytes()
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        for attempt in range(4):
            time.sleep(max(0, self.next_upload - time.monotonic()))
            self.next_upload = time.monotonic() + self.upload_interval
            try:
                asset = self.request(url, "POST", data, "audio/mp4")
            except ReleaseHTTPError as error:
                if attempt == 3 or error.status not in {422, 500, 502, 503, 504}:
                    raise
                assets = self.list(f"{self.api}/{release['id']}/assets")
                existing = next((asset for asset in assets if asset["name"] == path.name), None)
                if existing and existing["state"] == "starter":
                    asset_api = f"{self.api}/assets/{existing['id']}"
                    current = self.request(asset_api)
                    if current["name"] == path.name and current["state"] == "starter":
                        self.request(asset_api, "DELETE")
                    else:
                        raise RuntimeError("Release asset changed while checking the incomplete upload") from None
                elif existing:
                    if (existing["state"] == "uploaded" and existing["size"] == len(data)
                            and existing.get("digest") == digest):
                        return existing
                    raise RuntimeError("A completed release asset already owns this name") from None
                print(f"Retrying upload of {path.name} after HTTP {error.status}.", flush=True)
                time.sleep(8 * (2 ** attempt))
                continue
            if (asset["state"] != "uploaded" or asset["size"] != len(data)
                    or asset.get("digest") not in {None, digest}):
                raise RuntimeError("GitHub release asset did not match the verified audio")
            return asset

    def publish(self, release):
        if release["draft"]:
            self.request(f"{self.api}/{release['id']}", "PATCH", {"draft": False, "make_latest": "false"})


def audio_rows(course, rows, cookie):
    audio = []
    text = []
    for row in rows:
        media = row.get("audio") or {}
        if not media.get("mp3_play_url"):
            detail = dedao_post(ARTICLE_PATH, {"detail_id": row["enid"]}, cookie, course_id=course.id)
            detail_row = detail.get("article_info") or {}
            media = detail_row.get("audio") or media
            if not media.get("mp3_play_url"):
                if media.get("duration") or media.get("alias_id") or detail_row.get("audio_alias_ids"):
                    raise RuntimeError(f"{course.slug}: audio metadata is incomplete for {row['title']}")
                text.append(row["title"])
                continue
            row = {**row, "audio": media}
        try:
            stamp = int(row["publish_time"])
            duration = int(media["duration"])
        except (KeyError, TypeError, ValueError):
            raise RuntimeError(f"{course.slug}: no date or duration for {row['title']}") from None
        if stamp <= 0 or duration <= 0:
            raise RuntimeError(f"{course.slug}: invalid date or duration for {row['title']}")
        audio.append({**row, "publish_time": stamp, "audio": {**media, "duration": duration}})
    return audio, text


def asset_name(row):
    return ASSET_FILENAMES.get(row["enid"], f"{row['enid']}.m4a")


def prepare_audio(course, row, cookie, directory):
    number, title = episode_parts(row["title"])
    destination = directory / asset_name(row)
    for attempt in range(2):
        try:
            url, playlist = episode_manifest(row, cookie, course_id=course.id)
            download_episode(str(number or "bonus"), title, url, playlist, destination=destination)
            return destination
        except (RuntimeError, ValueError):
            if attempt:
                raise
            time.sleep(3)


def import_course(course, cookie, repository, token):
    rows, text = audio_rows(course, fetch_course(course, cookie), cookie)
    if not rows:
        raise RuntimeError(f"{course.slug}: no authorized audio was returned")
    for title in text:
        print(f"No audio in article: {title}", flush=True)

    feed_path = Path("feed") / f"{course.feed}.xml"
    existing = ET.parse(feed_path).findall("./channel/item")
    legacy = (match_legacy(rows, legacy_numbered_items(existing, repository))
              if course.slug == "technology-5" else {})
    releases = Releases(repository, token)
    release = releases.release(course)
    assets = releases.assets(release)
    available = {row["enid"]: assets[asset_name(row)] for row in rows if asset_name(row) in assets}
    missing = [row for row in rows if row["enid"] not in available and row["enid"] not in legacy]
    print(f"{course.slug}: {len(rows)} audio, {len(legacy)} in the original feed, "
          f"{len(available)} in the Release, {len(missing)} to download.", flush=True)

    failures = []
    with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=4) as pool:
        pending = [(row, pool.submit(prepare_audio, course, row, cookie, Path(directory))) for row in missing]
        for row, future in pending:
            try:
                path = future.result()
                try:
                    available[row["enid"]] = releases.upload(release, path)
                finally:
                    path.unlink()
                print(f"Archived {course.slug}: {row['title']}", flush=True)
            except (RuntimeError, ValueError, OSError) as error:
                failures.append(row["title"])
                print(f"Could not archive {course.slug}: {row['title']} ({error})", flush=True)

    if available:
        releases.publish(release)
    if available or legacy:
        write_course_feed(feed_path, course, rows, available, repository)
    print(f"{course.slug}: {len(rows) - len(failures)}/{len(rows)} audio entries ready, "
          f"{len(text)} articles without audio.", flush=True)
    if failures:
        raise RuntimeError(f"{course.slug}: {len(failures)} episodes still require a retry")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("course", choices=COURSES_BY_SLUG)
    args = parser.parse_args()
    cookie = os.environ.pop("DEDAO_COOKIE", "").removeprefix("Cookie:").strip()
    if not cookie:
        raise SystemExit("The repository's DEDAO_COOKIE is required to download its purchased courses.")
    try:
        import_course(COURSES_BY_SLUG[args.course], cookie, os.environ["GITHUB_REPOSITORY"], os.environ.pop("GH_TOKEN"))
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
