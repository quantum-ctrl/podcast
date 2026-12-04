import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import qqh_downloader as downloader
import qqh_metadata as metadata
import generate_qqh_feed as feed


class QQHTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.audio = self.root / 'audios'
        self.audio.mkdir()
        self.feed_path = self.root / 'feed.xml'
        self.metadata_path = self.root / 'metadata.json'
        self.feed_path.write_text('''<rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:atom="http://www.w3.org/2005/Atom" version="2.0"><channel><title>QQH</title><itunes:author>作者</itunes:author><atom:link href="https://example.com/feed.xml"/><item><guid isPermaLink="false">stable-guid</guid><enclosure url="https://example.com/vol.337-title.mp3"/></item></channel></rss>''')
        self.posts = []
        for number in range(330, 338):
            (self.audio / f'vol.{number}-title.mp3').write_bytes(b'audio')
            self.posts.append({'title': f'vol.{number} title', 'publish_time': 1795734000 - (337-number)*604800, 'post_id': str(number)})
        metadata.save_posts(self.posts, self.metadata_path)

    def generate(self):
        with patch.object(feed, 'audio_duration', return_value='1:28:35'):
            feed.generate_feed(self.audio, self.feed_path, self.metadata_path, 'quantum-ctrl/podcast')

    def test_original_dates_latest_three_and_stable_guids(self):
        self.generate()
        items = ET.parse(self.feed_path).findall('./channel/item')
        self.assertEqual([x.findtext('title') for x in items], ['vol.337-title', 'vol.336-title', 'vol.335-title'])
        self.assertEqual([x.findtext('pubDate') for x in items], [
            'Thu, 26 Nov 2026 23:00:00 +0000',
            'Thu, 19 Nov 2026 23:00:00 +0000',
            'Thu, 12 Nov 2026 23:00:00 +0000'])
        self.assertEqual(items[0].findtext('guid'), 'stable-guid')
        self.assertEqual(len(list(self.audio.iterdir())), 3)
        original = self.feed_path.read_bytes()
        self.generate()
        self.assertEqual(self.feed_path.read_bytes(), original)

    def test_missing_date_aborts_without_changing_feed_or_deleting_audio(self):
        self.metadata_path.write_text('{}')
        original = self.feed_path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'Missing original publication date'):
            self.generate()
        self.assertEqual(self.feed_path.read_bytes(), original)
        self.assertEqual(len(list(self.audio.iterdir())), 8)

    def test_probe_failure_does_not_prune_or_publish(self):
        original = self.feed_path.read_bytes()
        with patch.object(feed, 'audio_duration', side_effect=RuntimeError('bad audio')):
            with self.assertRaises(RuntimeError):
                feed.generate_feed(self.audio, self.feed_path, self.metadata_path)
        self.assertEqual(self.feed_path.read_bytes(), original)
        self.assertEqual(len(list(self.audio.iterdir())), 8)

    def test_incomplete_metadata_preserves_original_date(self):
        original = self.metadata_path.read_bytes()
        metadata.save_posts([{'title': 'vol.337 title', 'publish_time': None}], self.metadata_path)
        self.assertEqual(self.metadata_path.read_bytes(), original)

    def test_list_backfills_dates_for_existing_audio(self):
        post = {**self.posts[-1], 'audio': 'https://example.com/audio.mp3'}
        response = Mock(status_code=200)
        response.json.return_value = {'ec': 200, 'data': {'list': [post]}}
        with patch.object(downloader.requests, 'get', return_value=response), patch.object(downloader, 'save_posts') as save:
            result = downloader.get_latest_audio_info('https://afdian.com/api/list', {})
        self.assertEqual(result, (post['audio'], post['title']))
        save.assert_called_once_with([post])

    def test_xml_and_url_escaping(self):
        path = self.audio / 'vol.338-空 格&标题.mp3'
        path.write_bytes(b'audio')
        metadata.save_posts([{'title': 'vol.338 空 格&标题', 'publish_time': 1796338800}], self.metadata_path)
        self.generate()
        item = ET.parse(self.feed_path).find('./channel/item')
        self.assertEqual(item.findtext('title'), path.stem)
        self.assertIn('%20', item.find('enclosure').get('url'))
        self.assertIn('%26', item.find('enclosure').get('url'))


if __name__ == '__main__':
    unittest.main()
