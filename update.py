import hashlib
import io
import json
import os
import plistlib
import re
import urllib.request
import urllib.error
import http.client
import socket
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RETRY_STATUSES = {408, 429, 500, 502, 503, 504}


def fetch(url):
    """Retry transient failures only; never retry bad IPA/checksum data."""
    headers = {'User-Agent': 'IPA-source-updater'}
    if url.startswith('https://api.github.com/') and os.getenv('GITHUB_TOKEN'):
        headers['Authorization'] = 'Bearer ' + os.environ['GITHUB_TOKEN']
    for attempt in range(3):
        delay = 2 ** attempt
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            retry = exc.code in RETRY_STATUSES
            # GitHub rate limiting may return 403 rather than 429.
            retry = retry or (exc.code == 403 and (
                exc.headers.get('X-RateLimit-Remaining') == '0'
                or exc.headers.get('Retry-After') is not None))
            retry_after = exc.headers.get('Retry-After', '')
            if retry_after.isdigit():
                delay = min(60, max(delay, int(retry_after)))
            exc.close()
            if not retry or attempt == 2:
                raise
        except (urllib.error.URLError, socket.timeout, ConnectionError,
                http.client.IncompleteRead, http.client.RemoteDisconnected):
            if attempt == 2:
                raise
        print(f'Network retry {attempt + 1}/2 in {delay}s', flush=True)
        time.sleep(delay)


def write_summary(results, status):
    text = '\n'.join(['## IPA source update', f'Status: {status}', '', *results]) + '\n'
    print(text, flush=True)
    if os.getenv('GITHUB_STEP_SUMMARY'):
        try:
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as report:
                report.write(text)
        except OSError as exc:
            print(f'::warning::Could not write job summary: {exc}')


def build_entry(config):
    repo = config['repo']
    if config.get('release_tag'):
        release = json.loads(fetch(f"https://api.github.com/repos/{repo}/releases/tags/{config['release_tag']}"))
    else:
        release = json.loads(fetch(f'https://api.github.com/repos/{repo}/releases/latest'))
    candidates = [a for a in release['assets'] if re.fullmatch(config['asset_pattern'], a['name'])]
    if len(candidates) != 1:
        raise RuntimeError(f'Expected exactly one unsigned IPA, got {len(candidates)}')
    asset = candidates[0]
    data = fetch(asset['browser_download_url'])
    if len(data) != asset['size']:
        raise RuntimeError('IPA size mismatch')
    checksum_asset = next((a for a in release['assets'] if a['name'] == 'SHA256SUMS'), None)
    digest = hashlib.sha256(data).hexdigest()
    verified = False
    if config.get('require_sha256sums'):
        if checksum_asset is None:
            raise RuntimeError('Release has no SHA256SUMS')
        expected = None
        for line in fetch(checksum_asset['browser_download_url']).decode().splitlines():
            fields = line.split(maxsplit=1)
            if len(fields) == 2 and fields[1].lstrip('*') == asset['name']:
                expected = fields[0].lower()
        if expected != digest:
            raise RuntimeError('SHA256 verification failed')
        verified = True
    elif asset.get('digest'):
        if asset['digest'] != 'sha256:' + digest:
            raise RuntimeError('GitHub asset digest mismatch')
        verified = True
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        paths = [n for n in archive.namelist() if re.fullmatch(r'Payload/[^/]+\.app/Info\.plist', n)]
        if len(paths) != 1:
            raise RuntimeError('Expected one main app Info.plist')
        info = plistlib.loads(archive.read(paths[0]))
    version = str(info['CFBundleShortVersionString'])
    # Never infer a version/build from the release tag or asset filename.
    build = info.get('CFBundleVersion')
    build = str(build) if build is not None else None
    if not build:
        print(f"::warning::{config['name']}: IPA has no CFBundleVersion; buildVersion omitted")
    date = release['published_at']
    icon = config['icon_url']
    entry = {
        'name': config['name'],
        'bundleIdentifier': info['CFBundleIdentifier'],
        'developerName': repo.split('/')[0],
        'localizedDescription': config.get('description', 'Official GitHub release. Sign before installation.'),
        'iconURL': icon,
        'version': version,
        'versionDate': date,
        'downloadURL': asset['browser_download_url'],
        'size': len(data),
        'versions': [{
            'version': version, 'date': date,
            **({'buildVersion': build} if build else {}),
            'downloadURL': asset['browser_download_url'], 'size': len(data),
            **({'minOSVersion': info['MinimumOSVersion']} if info.get('MinimumOSVersion') else {})
        }]
    }
    print(json.dumps({'name': config['name'], 'tag': release['tag_name'],
                      'version': version, 'buildVersion': build,
                      'bundleIdentifier': info['CFBundleIdentifier'],
                      'size': len(data), 'sha256': digest, 'checksumVerified': verified}))
    return entry


def main():
    configs = json.loads((ROOT / 'apps.json').read_text())
    previous_path = ROOT / 'source.json'
    previous = json.loads(previous_path.read_text()) if previous_path.exists() else {'apps': []}
    old = {app['name']: app for app in previous['apps']}
    entries = []
    failures = []
    results = []
    for config in configs:
        print(f"Checking {config['name']}...", flush=True)
        try:
            entry = build_entry(config)
            entries.append(entry)
            current = entry.get('versions', [{}])[0]
            results.append(f"- {config['name']}: OK — {entry['version']} "
                           f"(build {current.get('buildVersion', 'unknown')})")
        except Exception as exc:
            failures.append(config['name'])
            print(f"::warning::{config['name']}: {exc}")
            if config['name'] not in old:
                results.append(f"- {config['name']}: FAILED — no previous entry")
                write_summary(results, 'FAILED; source left unchanged')
                raise RuntimeError(f"No previous entry for {config['name']}; source left unchanged") from exc
            entries.append(old[config['name']])
            results.append(f"- {config['name']}: FALLBACK — previous entry retained")
    if len(failures) == len(configs):
        write_summary(results, 'FAILED; source left unchanged')
        raise RuntimeError('All app updates failed; source left unchanged')
    source = {
        'name': 'IPA',
        'identifier': 'community.moviepilot.github.source',
        'subtitle': 'Unofficial feed for official GitHub releases',
        'iconURL': 'https://avatars.githubusercontent.com/u/72665660?v=4',
        'apps': entries, 'news': []
    }
    target = ROOT / 'source.json'
    tmp = ROOT / 'source.json.tmp'
    tmp.write_text(json.dumps(source, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(target)
    write_summary(results, f"{len(configs) - len(failures)} OK, {len(failures)} fallback; source saved")


if __name__ == '__main__':
    main()
