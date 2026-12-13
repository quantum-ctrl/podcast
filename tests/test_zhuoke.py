import io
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
    make_audio = ZhuokeFeedTests.make_audio
    items = ZhuokeFeedTests.items

    def setUp(self):
        ZhuokeFeedTests.setUp(self)
        tree = ET.parse(self.feed_path)
        for item, number in zip(tree.findall("./channel/item"), (211, 209)):
            archive_feed.set_episode(item, season5.COURSE, number, item.findtext("title"))
        tree.write(self.feed_path, encoding="utf-8")
        self.rows = [
            {"enid": "article211", "title": "211｜旧节目", "publish_time": 1700000000, "audio": {"duration": 30}},
            {"enid": "article209", "title": "209｜旧节目", "publish_time": 1710000000, "audio": {"duration": 30}},
        ]

    def test_migration_reuses_uploaded_assets_and_orders_by_number(self):
        repo = "quantum-ctrl/podcast"
        assets = {season5.asset_name(self.rows[0]): {"name": season5.asset_name(self.rows[0]), "size": 20}}
        path = self.make_audio(season5.asset_name(self.rows[1]))
        assets[path.name] = {"name": path.name, "size": 20}
        with (patch.object(season5, "fetch_course", return_value=self.rows),
              patch.object(season5, "Releases") as client,
              patch.object(season5, "prepare_asset", return_value=(path, "reused")) as prepare,
              patch.object(season5.shutil, "rmtree"),
              patch.object(season5, "verified_url", side_effect=lambda a, r: season5.release_base(r) + a["name"])):
            releases = client.return_value
            releases.assets.return_value = {season5.asset_name(self.rows[0]): assets[season5.asset_name(self.rows[0])]}
            releases.upload.return_value = assets[path.name]
            season5.migrate("cookie", repo, "token", self.feed_path)
            prepare.assert_called_once()
            self.assertEqual(prepare.call_args.args[0]["enid"], "article209")
            releases.assets.return_value = assets
            before = self.feed_path.read_bytes()
            season5.migrate("cookie", repo, "token", self.feed_path)
            season5.rebuild(repo, self.feed_path)
            self.assertEqual(self.feed_path.read_bytes(), before)
            releases.upload.assert_called_once()

        self.assertEqual([i.findtext("guid") for i in self.items()], ["original-211", "original-209"])
        self.assertEqual([i.findtext("pubDate") for i in self.items()], list(map(season5.publish_date, self.rows)))
        self.assertEqual([i.findtext("title") for i in self.items()], ["旧节目", "旧节目"])
        self.assertTrue(all(i.find("enclosure").get("type") == "audio/mp4" for i in self.items()))
        self.assertTrue(all(i.find("enclosure").get("url").startswith(season5.release_base(repo)) for i in self.items()))

    def test_failed_public_link_or_missing_date_keeps_original_feed(self):
        repo = "quantum-ctrl/podcast"
        before = self.feed_path.read_bytes()
        with (patch.object(season5, "fetch_course", return_value=self.rows),
              patch.object(season5, "Releases") as client,
              patch.object(season5, "verified_url", side_effect=RuntimeError("asset unavailable"))):
            client.return_value.assets.return_value = {
                season5.asset_name(row): {"name": season5.asset_name(row), "size": 20} for row in self.rows
            }
            with self.assertRaisesRegex(RuntimeError, "asset unavailable"):
                season5.migrate("cookie", repo, "token", self.feed_path)
            self.assertEqual(self.feed_path.read_bytes(), before)
            self.rows[0].pop("publish_time")
            client.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "No valid publication time"):
                season5.migrate("cookie", repo, "token", self.feed_path)
            client.assert_not_called()

    def test_valid_existing_m4a_is_reused_without_fetching_dedao(self):
        repo = "quantum-ctrl/podcast"
        item = self.items()[0]
        item.find("enclosure").set("url", season5.legacy_base(repo) + "211.m4a")
        with (patch.object(season5, "urlopen", return_value=io.BytesIO(b"audio")),
              patch.object(season5, "verify_audio", return_value=8.0),
              patch.object(season5, "prepare_audio") as download):
            path, source = season5.prepare_asset(self.rows[0], item, "cookie", repo, self.root / "episode")
        self.assertEqual((path.name, path.read_bytes(), source), ("article211.m4a", b"audio", "reused"))
        download.assert_not_called()

    def test_numeric_only_legacy_title_and_filename_require_a_unique_episode_number(self):
        repo = "quantum-ctrl/podcast"
        item = self.items()[0]
        item.find("title").text = "211"
        item.find("enclosure").set("url", season5.legacy_base(repo) + "211.mp4")
        self.assertEqual(season5.match_history([item], self.rows, repo), [(item, self.rows[0])])
        duplicate = {**self.rows[0], "enid": "duplicate"}
        with self.assertRaisesRegex(RuntimeError, "no unique catalog match"):
            season5.match_history([item], self.rows + [duplicate], repo)
        item.find("title").text = "211不一致的节目"
        with self.assertRaisesRegex(RuntimeError, "no unique catalog match"):
            season5.match_history([item], self.rows, repo)

    def test_confirmed_105_alias_shares_release_asset_without_losing_guid(self):
        repo = "quantum-ctrl/podcast"
        item, alias = self.items()
        item.find("title").text = "105OLED适合桌面MiniLED适合客厅"
        item.find(season5.itunes("episode")).text = "105"
        row = {**self.rows[0], "title": "105｜OLED适合桌面，MiniLED适合客厅"}
        alias.find("guid").text = season5.EPISODE_105_ALIAS
        alias.remove(alias.find(season5.itunes("episode")))
        alias.find(season5.itunes("episodeType")).text = "bonus"
        for release_links in (False, True):
            release_url = season5.release_base(repo) + season5.asset_name(row)
            item.find("enclosure").set("url", release_url if release_links else season5.legacy_base(repo) + "105title.mp4")
            alias.find("enclosure").set("url", release_url + season5.ALIAS_QUERY if release_links else season5.legacy_base(repo) + "105.mp4")
            self.assertEqual(season5.match_history([item, alias], [row], repo), [(item, row), (alias, row)])

    def test_daily_release_keeps_catalog_date_and_skips_duplicate_episode(self):
        repo = "quantum-ctrl/podcast"
        row = {**self.rows[0], "enid": "article212", "title": "212｜新节目"}
        asset = {"name": season5.asset_name(row), "size": 20}
        plan = [(212, row)]
        with (patch.object(season5, "Releases") as client,
              patch.object(season5, "verified_url", return_value=season5.release_base(repo) + asset["name"])):
            client.return_value.assets.return_value = {asset["name"]: asset}
            season5.update(plan, "cookie", repo, "token", self.feed_path)
            before = self.feed_path.read_bytes()
            season5.update(plan, "cookie", repo, "token", self.feed_path)
            client.assert_called_once()
            self.assertEqual(self.feed_path.read_bytes(), before)
        self.assertEqual([season5.episode_key(i) for i in self.items()], [212, 211, 209])
        self.assertEqual(self.items()[0].findtext("pubDate"), season5.publish_date(row))
