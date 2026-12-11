"""The purchased Zhuoke courses and their stable podcast seasons."""

import os
import re
from dataclasses import dataclass

from zhuoke_downloader import LIST_PATH, dedao_post


@dataclass(frozen=True)
class Course:
    slug: str
    id: str
    title: str
    feed: str
    season: int

    @property
    def tag(self):
        # The pilot episode and subsequent Hawking episodes share a release.
        return "zhuoke-hawking-pilot" if self.slug == "hawking" else f"zhuoke-{self.slug}"


TECH = "kjck_podcast"
SPECIALS = "zhuoke-specials"
COURSES = (
    Course("hawking", "zdev25Ro61ZXRQksOjJNQ4G809xMAw", "科学人物课：霍金", SPECIALS, 1),
    Course("von-neumann", "lQr3o4dMw8ZKgdasxEV7N2xDyWeEq1", "科学人物课：冯·诺伊曼", SPECIALS, 2),
    Course("feynman", "mlEA1baQN7WKeRBsoEV8L9OgkryvYw", "科学人物课：费曼", SPECIALS, 3),
    Course("yang", "1w2YlEkp7AMKr5ahMkXy4Zd8oLjg0a", "科学人物课：杨振宁", SPECIALS, 4),
    Course("cryptography", "v12pOMZN7mbJwgMsbpJDrjxdYaGkoE", "卓克·密码学30讲", SPECIALS, 5),
    Course("life-guide", "YxzjL7eA1amV5nOskRJ94yBP5rNQOw", "卓克·生活避坑指南20讲", SPECIALS, 6),
    Course("technology-5", "zdev25Ro61ZXRQksRQJNQ4G809xMAw", "卓克·科技参考5", TECH, 5),
    Course("technology-4", "Ox1El850jp9VaZasbqJZg6MbrdvRBo", "卓克·科技参考4", TECH, 4),
    Course("technology-3", "7A5gvRBmGlWVGdqsrDJZLpj9Mnow63", "卓克·科技参考3", TECH, 3),
    Course("technology-2", "qBr4kj5gLNYKNdPsMEJdemExy36GaA", "卓克·科技参考2", TECH, 2),
    Course("technology-1", "27YMAa9qPv4VMnQs83Jen0RE5dGLlO", "卓克·科技参考", TECH, 1),
    Course("scientific-thinking", "b0rNAzaYOj7VyPMs8pK8P54m6wlk12", "卓克·科学思维课", SPECIALS, 7),
    Course("technology-talk", "pg2x7w4mGy0Xm1pH4mXkbP631aWeBz", "卓老板聊科技", SPECIALS, 8),
)
COURSES_BY_SLUG = {course.slug: course for course in COURSES}
EPISODE_TITLE = re.compile(r"^\s*(\d{1,3})\s*(?:[｜|.．、：:]|\s)\s*(.+)")


def episode_parts(title):
    match = EPISODE_TITLE.match(title)
    if match:
        return int(match[1]), match[2]
    return None, title


def fetch_course(course, cookie):
    cursor = 0
    seen_cursors = {cursor}
    episodes = {}
    while True:
        listing = dedao_post(LIST_PATH, {
            "detail_id": course.id, "count": 30, "reverse": False, "max_id": cursor,
            "chapter_id": "", "include_edge": False, "is_unlearn": False,
            "max_order_num": 0, "since_id": 0, "since_order_num": 0, "unlearn_switch": False,
        }, cookie, course_id=course.id)
        rows = listing.get("article_list")
        if not isinstance(rows, list) or not rows and not episodes:
            raise RuntimeError(f"{course.slug}: missing course directory")
        if not rows:
            return list(episodes.values())
        for row in rows:
            enid = row.get("enid")
            if not isinstance(enid, str) or not re.fullmatch(r"[A-Za-z0-9]+", enid) or not row.get("title"):
                raise RuntimeError(f"{course.slug}: incomplete episode identity")
            episodes[enid] = row
        cursor = rows[-1].get("id")
        if not isinstance(cursor, int) or cursor <= 0 or cursor in seen_cursors:
            raise RuntimeError(f"{course.slug}: pagination did not advance to the next page")
        seen_cursors.add(cursor)


if __name__ == "__main__":
    cookie = os.environ.pop("DEDAO_COOKIE", "").removeprefix("Cookie:").strip()
    if not cookie:
        raise SystemExit("The repository's DEDAO_COOKIE is required to read the course catalog.")
    for course in COURSES:
        rows = fetch_course(course, cookie)
        numbered = sum(episode_parts(row["title"])[0] is not None for row in rows)
        with_audio = [row for row in rows if isinstance(row.get("audio"), dict) and row["audio"].get("mp3_play_url")]
        print(f"{course.slug}: {len(rows)} catalog entries, {numbered} numbered, {len(with_audio)} with an audio URL.", flush=True)
        extras = [row["title"] for row in rows if row not in with_audio]
        if extras:
            print(f"  Entries without a listed audio URL (up to 5): {' | '.join(extras[:5])}", flush=True)
        if with_audio:
            sample = with_audio[0]
            print(f"  Example: {sample['title']}, duration {sample['audio'].get('duration')}, publish_time {sample.get('publish_time')}.", flush=True)
