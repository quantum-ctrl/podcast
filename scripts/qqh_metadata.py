"""Persist Afdian publication dates separately from mutable audio file metadata."""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
METADATA_PATH = ROOT / 'feed' / 'qqh_metadata.json'


def publication_time(value):
    """Validate Afdian's Unix timestamp; never substitute download/Git time."""
    if isinstance(value, bool):
        raise ValueError('Invalid publication timestamp')
    timestamp = int(value)
    if timestamp <= 0:
        raise ValueError('Invalid publication timestamp')
    datetime.fromtimestamp(timestamp, timezone.utc)
    return timestamp


def load_metadata(path=METADATA_PATH):
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def save_posts(posts, path=METADATA_PATH):
    metadata = load_metadata(path)
    for post in posts:
        title = post.get('title')
        if not isinstance(title, str) or not title.strip():
            continue
        try:
            timestamp = publication_time(post.get('publish_time'))
        except (ValueError, TypeError, OverflowError, OSError):
            # Incomplete detail responses must not erase a known original date.
            continue
        metadata[sanitize_filename(title.strip()) + '.mp3'] = {
            'post_id': post.get('post_id'),
            'publish_time': timestamp,
        }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    temporary.replace(path)


def sanitize_filename(filename):
    """
    Removes invalid characters from a string to make it a valid filename.
    Also, renames the file to the desired format: vol.XXX-RestOfTitle.mp3
    """
    # First, sanitize invalid characters
    sanitized = re.sub(r'[\\/*?:"<>|]', "", filename)

    # Attempt to reformat the filename
    match = re.search(r'.*?(vol\.\d+)\s*(.*)', sanitized, re.IGNORECASE)
    if match:
        vol_part = match.group(1)
        rest_of_title = match.group(2).strip()
        if rest_of_title:
            reformatted_filename = f"{vol_part}-{rest_of_title}"
        else:
            reformatted_filename = f"{vol_part}"
    else:
        reformatted_filename = sanitized

    # Limit filename length to avoid OS errors
    return (reformatted_filename[:200] + '...') if len(reformatted_filename) > 200 else reformatted_filename
