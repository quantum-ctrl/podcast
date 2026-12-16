import json
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import generate_zhuoke_feed as feed
import zhuoke_archive_feed as archive_feed
import zhuoke_downloader as downloader
import zhuoke_season5 as season5
from zhuoke_courses import COURSES_BY_SLUG


def episode_page(*numbers):
    return {"article_list": [{"id": number, "title": f"{number:03d}｜节目"} for number in numbers]}


class ZhuokeDownloadTests(unittest.TestCase):
    def test_paginates_until_archive_and_returns_every_missing_episode(self):
        pages = [episode_page(211, 210, 209), episode_page(208, 207, 206, 205)]
        with patch.object(downloader, "dedao_post", side_effect=pages) as endpoint:
            episodes = downloader.latest_episodes("test-cookie", 205)
        self.assertEqual([number for number, _ in episodes], list(range(206, 212)))
        self.assertEqual([call.args[1]["max_id"] for call in endpoint.call_args_list], [0, 209])

    def test_incomplete_directory_aborts_before_audio_requests(self):
        with (patch.object(downloader, "archived_numbers", return_value={205}),
              patch.object(downloader, "dedao_post", return_value=episode_page(208, 206, 205)),
              patch.object(downloader, "episode_manifest") as manifest):
            with self.assertRaisesRegex(RuntimeError, "skipped episode 207"):
                downloader.download_latest("test-cookie")
        manifest.assert_not_called()

    def test_up_to_date_archive_skips_playback_and_download(self):
        with (patch.object(downloader, "archived_numbers", return_value=set(range(205, 212))),
              patch.object(downloader, "dedao_post", return_value=episode_page(211, 210, 209)),
              patch.object(downloader, "episode_manifest") as manifest,
              patch.object(downloader, "download_episode") as download):
            downloader.download_latest("test-cookie")
        manifest.assert_not_called()
        download.assert_not_called()

    def test_archived_numbers_include_sparse_and_legacy_filenames(self):
        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory) / "audios/zhuoke"
            audio_dir.mkdir(parents=True)
            (audio_dir / "212 新文件.m4a").touch()
            (audio_dir / "213.partial").touch()
            tracked = "209-旧名字.mp4\0" "2102026年节目.mp4\0" "211 标题.mp3\0"
            with (patch.object(downloader, "AUDIO_DIR", audio_dir),
                  patch.object(downloader.subprocess, "run") as git):
                git.return_value.stdout = tracked.encode()
                self.assertEqual(downloader.archived_numbers(), {209, 210, 211, 212})

    def test_mismatched_download_duration_keeps_no_partial_file(self):
        def fake_media(command):
            if command[0] == "ffmpeg":
                Path(command[-1]).write_bytes(b"partial")
                return ""
            return json.dumps({"streams": [{}], "format": {"duration": "4.0"}})

        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            with (patch.object(downloader, "AUDIO_DIR", audio_dir),
                  patch.object(downloader, "run_media", side_effect=fake_media)):
                with self.assertRaisesRegex(RuntimeError, "failed its duration check"):
                    downloader.download_episode("212", "标题", "test-playlist",
                                                "#EXTM3U\n#EXTINF:8.0,\npart.ts\n#EXT-X-ENDLIST\n")
            self.assertEqual(list(audio_dir.iterdir()), [])


class ZhuokeFeedTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.feed_path = self.root / "feed.xml"
        self.feed_path.write_text('''<rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" version="2.0">
<channel><title>卓克</title><link>https://example.com/podcast</link>
<item><title>211旧节目</title><pubDate>Fri, 31 Jul 2026 00:00:00 +0000</pubDate>
<guid isPermaLink="false">original-211</guid>
<link>https://example.com/episode/211?source=old&amp;keep=1</link>
<enclosure url="https://raw.githubusercontent.com/quantum-ctrl/podcast/main/audios/zhuoke/211%E6%97%A7%E8%8A%82%E7%9B%AE.mp4" length="101" type="video/mp4"/>
</item>
<item><title>209 旧节目</title><pubDate>Tue, 28 Jul 2026 17:00:00 +0000</pubDate>
<guid isPermaLink="false">original-209</guid>
<enclosure url="https://raw.githubusercontent.com/quantum-ctrl/podcast/main/audios/zhuoke/209 旧节目.mp4" length="99" type="video/mp4"/>
</item>
</channel></rss>''', encoding="utf-8")

    def make_audio(self, name):
        path = self.root / name
        path.write_bytes(b"audio")
        return path

    def items(self):
        return ET.parse(self.feed_path).findall("./channel/item")

    def test_incremental_update_preserves_original_entries_without_old_audio(self):
        originals = {item.findtext("title"): ET.tostring(item) for item in self.items()}
        newest = self.make_audio("212 空 格&标题.m4a")
        backfill = self.make_audio("210补档.m4a")
        with patch.object(feed, "audio_duration", return_value="0:12:34") as probe:
            self.assertEqual(feed.update_feed([newest, backfill], self.feed_path), 2)
        items = self.items()
        self.assertEqual([item.findtext("title")[:3] for item in items], ["212", "211", "210", "209"])
        self.assertEqual(ET.tostring(items[1]), originals["211旧节目"])
        self.assertEqual(ET.tostring(items[3]), originals["209 旧节目"])
        self.assertEqual(probe.call_count, 2)
        enclosure = items[0].find("enclosure")
        self.assertIn("%20", enclosure.get("url"))
        self.assertIn("%26", enclosure.get("url"))
        self.assertEqual(enclosure.get("length"), "5")

        previous = self.feed_path.read_bytes()
        with patch.object(feed, "audio_duration") as probe:
            self.assertEqual(feed.update_feed([newest, backfill], self.feed_path), 0)
        probe.assert_not_called()
        self.assertEqual(self.feed_path.read_bytes(), previous)

    def test_no_updates_and_failed_probe_leave_rss_untouched(self):
        previous = self.feed_path.read_bytes()
        self.assertEqual(feed.update_feed([], self.feed_path), 0)
        audio = self.make_audio("212节目.m4a")
        with patch.object(feed, "audio_duration", side_effect=RuntimeError("bad audio")):
            with self.assertRaisesRegex(RuntimeError, "bad audio"):
                feed.update_feed([audio], self.feed_path)
        self.assertEqual(self.feed_path.read_bytes(), previous)

    def test_full_rebuild_reuses_existing_encoded_enclosure(self):
        original = ET.tostring(self.items()[0])
        existing = self.make_audio("211旧节目.mp4")
        new = self.make_audio("212节目.m4a")
        with patch.object(feed, "audio_duration", return_value="0:12:34") as probe:
            self.assertEqual(feed.update_feed([existing, new], self.feed_path, rebuild=True), 1)
        probe.assert_called_once_with(new)
        self.assertEqual([item.findtext("title")[:3] for item in self.items()], ["212", "211"])
        self.assertEqual(ET.tostring(self.items()[1]), original)

    def test_multi_season_import_keeps_original_feed_identity(self):
        original_item = self.items()[0]
        original = (original_item.findtext("guid"), original_item.findtext("pubDate"),
                    original_item.find("enclosure").get("url"))
        course = COURSES_BY_SLUG["technology-5"]
        rows = [
            {"enid": "existing", "title": "211｜旧节目", "publish_time": 1700000000, "audio": {"duration": 300}},
            {"enid": "older", "title": "007｜补档", "publish_time": 1690000000, "audio": {"duration": 600}},
        ]
        legacy = archive_feed.match_legacy(rows, self.items())
        self.assertEqual(set(legacy), {"existing"})
        url = "https://github.com/quantum-ctrl/podcast/releases/download/zhuoke-technology-5/older.m4a"
        asset = {"name": "older.m4a", "browser_download_url": url.replace(course.tag, "untagged-draft"), "size": 500}
        archive_feed.write_course_feed(self.feed_path, course, rows, {"older": asset},
                                       "quantum-ctrl/podcast")
        imported = {item.findtext("guid"): item for item in self.items()}
        existing = imported[original[0]]
        self.assertEqual((existing.findtext("guid"), existing.findtext("pubDate"),
                          existing.find("enclosure").get("url")), original)
        self.assertEqual(existing.findtext(archive_feed.itunes("season")), "5")
        self.assertEqual(existing.findtext(archive_feed.itunes("episode")), "211")
        self.assertEqual(len(imported), 3)
        self.assertIn(url, [item.find("enclosure").get("url") for item in imported.values()])
        existing_feed = ET.parse(self.feed_path)
        previous = next(item for item in existing_feed.findall("./channel/item") if item.findtext("title") == "补档")
        previous.find("enclosure").set("url", asset["browser_download_url"])
        existing_feed.write(self.feed_path, encoding="utf-8")
        archive_feed.write_course_feed(self.feed_path, course, rows, {"older": asset}, "quantum-ctrl/podcast")
        self.assertEqual(len(self.items()), 3)
        self.assertIn(url, [item.find("enclosure").get("url") for item in self.items()])

class ZhuokeSeasonFiveTests(unittest.TestCase):
    items = ZhuokeFeedTests.items
    repository = "quantum-ctrl/podcast"

    def setUp(self):
        ZhuokeFeedTests.setUp(self)
        self.audio_dir = self.root / "audios/zhuoke"
        tree = ET.parse(self.feed_path)
        items = tree.findall("./channel/item")
        for item, number in zip(items, (211, 209)):
            archive_feed.set_episode(item, season5.COURSE, number, item.findtext("title"))
        other_season = ET.SubElement(tree.getroot().find("channel"), "item")
        ET.SubElement(other_season, "title").text = "第四季节目"
        ET.SubElement(other_season, season5.itunes("season")).text = "4"
        ET.SubElement(other_season, "enclosure", {
            "url": "https://github.com/quantum-ctrl/podcast/releases/download/zhuoke-technology-4/old.m4a",
            "length": "42", "type": "audio/mp4",
        })
        tree.write(self.feed_path, encoding="utf-8")
        self.row = {"enid": "article212", "title": "212｜新节目", "publish_time": 1700000000,
                    "audio": {"duration": 30}}

    def update(self, plan):
        season5.update(plan, "cookie", self.repository, self.feed_path, self.audio_dir)

    @staticmethod
    def save_audio(number, title, row, cookie, *, course_id, destination):
        destination.write_bytes(b"audio")

    def test_daily_update_saves_audio_and_keeps_catalog_metadata_and_other_seasons(self):
        def serialized(items):
            result = []
            for item in items:
                item.tail = None
                ET.indent(item, space="  ")
                result.append(ET.tostring(item))
            return result

        previous_items = serialized(self.items())
        plan = [(212, self.row), (212, self.row)]
        with patch.object(season5, "download_course_audio", side_effect=self.save_audio) as download:
            self.update(plan)
            before = self.feed_path.read_bytes()
            self.update(plan)
            download.assert_called_once()
            self.assertEqual(download.call_args.args[:2], ("212", "新节目"))

        self.assertEqual(self.feed_path.read_bytes(), before)
        new, *unchanged = self.items()
        self.assertEqual(serialized(unchanged), previous_items)
        self.assertEqual(new.findtext("title"), "新节目")
        self.assertEqual(new.findtext("guid"), f"dedao-{season5.COURSE.id}-article212")
        self.assertEqual(new.findtext("pubDate"), season5.publish_date(self.row))
        self.assertEqual(new.findtext(season5.itunes("duration")), "30")
        self.assertEqual(new.find("enclosure").attrib, {
            "url": season5.audio_base(self.repository) + "212%E6%96%B0%E8%8A%82%E7%9B%AE.m4a",
            "length": "5", "type": "audio/mp4",
        })
        self.assertEqual((self.audio_dir / "212新节目.m4a").read_bytes(), b"audio")

    def test_article_detail_audio_is_reused_by_the_downloader(self):
        audio = {"duration": 30, "mp3_play_url": "test-manifest"}
        detail = {"article_info": {"audio": audio}}
        row = {**self.row, "audio": None}
        with (patch.object(season5, "dedao_post", return_value=detail) as request,
              patch.object(season5, "download_course_audio", side_effect=self.save_audio) as download):
            self.update([(212, row)])
        request.assert_called_once_with(season5.ARTICLE_PATH, {"detail_id": "article212"}, "cookie")
        self.assertEqual(download.call_args.args[2]["audio"], audio)

    def test_empty_plan_does_not_change_feed_or_create_archive_directory(self):
        before = self.feed_path.read_bytes()
        with patch.object(season5, "download_course_audio") as download:
            self.update([])
        download.assert_not_called()
        self.assertEqual(self.feed_path.read_bytes(), before)
        self.assertFalse(self.audio_dir.exists())

    def test_one_failed_download_does_not_publish_any_files_from_the_batch(self):
        before = self.feed_path.read_bytes()
        later = {**self.row, "enid": "article213", "title": "213｜另一集"}

        def download(number, *args, **kwargs):
            if number == "213":
                raise RuntimeError("unavailable")
            self.save_audio(number, *args, **kwargs)

        with patch.object(season5, "download_course_audio", side_effect=download):
            with self.assertRaisesRegex(RuntimeError, "Episode 213: unavailable"):
                self.update([(212, self.row), (213, later)])
        self.assertEqual(self.feed_path.read_bytes(), before)
        self.assertEqual(list(self.audio_dir.iterdir()), [])
