"""Generate QQH RSS with original publication dates and retain three episodes.

The existing feed supplies channel metadata and stable episode GUIDs. Audio
creation/modification times and Git import dates are deliberately never used
as publication dates. Missing source dates abort before rewriting or pruning.
"""

import hashlib
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from qqh_metadata import ROOT, METADATA_PATH, load_metadata, publication_time

FEED_PATH = ROOT / 'feed' / 'qqh_podcast.xml'
AUDIO_DIR = ROOT / 'audios' / 'qqh'
KEEP_EPISODES = 3
ITUNES = 'http://www.itunes.com/dtds/podcast-1.0.dtd'
for prefix, uri in (
    ('itunes', ITUNES),
    ('atom', 'http://www.w3.org/2005/Atom'),
    ('podcast', 'https://podcastindex.org/namespace/1.0'),
):
    ET.register_namespace(prefix, uri)


def episode_number(path):
    match = re.match(r'vol\.(\d+)(?:\D|$)', path.stem, re.IGNORECASE)
    if not match:
        raise ValueError(f'Unrecognized QQH episode filename: {path.name}')
    return int(match.group(1))


def audio_duration(path):
    result = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
         '-of', 'default=noprint_wrappers=1:nokey=1', str(path)],
        check=True, capture_output=True, text=True,
    )
    seconds = round(float(result.stdout.strip()))
    return f'{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}'


def generate_feed(audio_dir=AUDIO_DIR, feed_path=FEED_PATH, metadata_path=METADATA_PATH, repository=None):
    metadata = load_metadata(metadata_path)
    files = sorted(audio_dir.glob('*.mp3'), key=episode_number, reverse=True)
    selected = files[:KEEP_EPISODES]
    if not selected:
        raise ValueError('No QQH audio found; refusing to publish an empty feed')

    tree = ET.parse(feed_path)
    channel = tree.getroot().find('channel')
    old_items = {}
    for item in channel.findall('item'):
        enclosure = item.find('enclosure')
        if enclosure is not None:
            name = Path(unquote(urlsplit(enclosure.get('url')).path)).name
            old_items[name] = item
        channel.remove(item)

    repository = repository or os.environ.get('GITHUB_REPOSITORY', 'quantum-ctrl/podcast')
    base_url = f'https://raw.githubusercontent.com/{repository}/main'
    channel.find('{http://www.w3.org/2005/Atom}link').set('href', f'{base_url}/feed/qqh_podcast.xml')
    for path in selected:
        try:
            timestamp = publication_time(metadata[path.name]['publish_time'])
        except (KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
            raise ValueError(f'Missing original publication date for {path.name}; refresh Afdian metadata first') from exc
        item = ET.SubElement(channel, 'item')
        ET.SubElement(item, 'title').text = path.stem
        ET.SubElement(item, f'{{{ITUNES}}}author').text = channel.findtext(f'{{{ITUNES}}}author')
        ET.SubElement(item, 'pubDate').text = format_datetime(datetime.fromtimestamp(timestamp, timezone.utc))
        ET.SubElement(item, 'enclosure', {
            'url': f'{base_url}/audios/qqh/{quote(path.name)}',
            'length': str(path.stat().st_size),
            'type': 'audio/mpeg',
        })
        ET.SubElement(item, f'{{{ITUNES}}}duration').text = audio_duration(path)
        old = old_items.get(path.name)
        # Match the previous shell generator's hash of the quoted title.
        guid = old.findtext('guid') if old is not None else None
        ET.SubElement(item, 'guid', {'isPermaLink': 'false'}).text = guid or (
            'qqh_' + hashlib.md5(f'"{path.stem}"'.encode()).hexdigest()
        )

    ET.indent(tree, space='  ')
    temporary = feed_path.with_suffix('.xml.tmp')
    tree.write(temporary, encoding='utf-8', xml_declaration=True)
    temporary.replace(feed_path)
    # Only prune after every retained episode and the new feed are validated.
    for path in files[KEEP_EPISODES:]:
        path.unlink()
    print(f'Generated {feed_path}: {len(selected)} episodes; removed {len(files) - len(selected)} older audio files')


if __name__ == '__main__':
    generate_feed()
