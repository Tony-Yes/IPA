import io
import json
import plistlib
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch, MagicMock
import hashlib
import urllib.error
import http.client
import os
import update

class IsolatedTestCase(unittest.TestCase):
    def setUp(self):
        # Unit tests must not pollute the real Actions job summary.
        env = patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': ''})
        env.start()
        self.addCleanup(env.stop)


class FeedTests(IsolatedTestCase):
    def test_configured_apps_are_generated_from_real_plist(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            z.writestr('Payload/Test.app/Info.plist', plistlib.dumps({
                'CFBundleIdentifier': 'test.bundle', 'CFBundleShortVersionString': '1.2',
                'MinimumOSVersion': '15.0'}))
        data = buf.getvalue()
        release = {'tag_name': 'v1.2', 'published_at': '2026-01-01T00:00:00Z',
                   'assets': [{'name': 'test-ios.ipa', 'size': len(data),
                               'browser_download_url': 'https://example.com/test.ipa'}]}
        config = [{'name': n, 'repo': 'test/' + n, 'asset_pattern': r'.*-ios\.ipa',
                   'icon_url': 'https://example.com/icon.png'} for n in ['One', 'Two']]
        def fetch(url):
            return json.dumps(release).encode() if 'api.github.com' in url else data
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'apps.json').write_text(json.dumps(config))
            with patch.object(update, 'ROOT', root), patch.object(update, 'fetch', fetch):
                update.main()
            apps = json.loads((root / 'source.json').read_text())['apps']
            self.assertEqual([a['name'] for a in apps], ['One', 'Two'])
            self.assertEqual(apps[1]['bundleIdentifier'], 'test.bundle')
            self.assertEqual(apps[1]['versions'][0]['minOSVersion'], '15.0')

    def test_failed_app_preserves_previous_entry(self):
        configs = [{'name': 'One'}, {'name': 'Two'}]
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'apps.json').write_text(json.dumps(configs))
            (root / 'source.json').write_text(json.dumps({'apps': [{'name': 'Two', 'version': 'old'}]}))
            def build(config):
                if config['name'] == 'Two':
                    raise RuntimeError('network failure')
                return {'name': 'One', 'version': 'new'}
            with patch.object(update, 'ROOT', root), patch.object(update, 'build_entry', build):
                update.main()
            apps = json.loads((root / 'source.json').read_text())['apps']
            self.assertEqual(apps, [{'name': 'One', 'version': 'new'}, {'name': 'Two', 'version': 'old'}])

class UpdateRegressionTests(IsolatedTestCase):
    def make_release(self, build='8'):
        info = {'CFBundleIdentifier': 'test.melox', 'CFBundleShortVersionString': '1.4.1'}
        if build is not None:
            info['CFBundleVersion'] = build
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as archive:
            archive.writestr('Payload/MeloX.app/Info.plist', plistlib.dumps(info))
        data = buf.getvalue()
        release = {'tag_name': 'v1.4.1.8', 'published_at': '2026-01-01T00:00:00Z',
                   'assets': [{'name': 'test.ipa', 'size': len(data),
                               'browser_download_url': 'https://example.com/test.ipa',
                               'digest': 'sha256:' + hashlib.sha256(data).hexdigest()}]}
        config = {'name': 'MeloX', 'repo': 'test/MeloX', 'asset_pattern': r'test\.ipa',
                  'icon_url': 'https://example.com/icon.png'}
        return config, release, data

    def build(self, config, release, data):
        with patch.object(update, 'fetch', side_effect=[json.dumps(release).encode(), data]):
            return update.build_entry(config)

    def test_real_version_and_string_build_not_tag(self):
        for build in ['8', '008', 8]:
            with self.subTest(build=build):
                entry = self.build(*self.make_release(build))
                self.assertEqual(entry['version'], '1.4.1')
                self.assertEqual(entry['versions'][0]['version'], '1.4.1')
                self.assertEqual(entry['versions'][0]['buildVersion'], str(build))
                self.assertNotIn('buildVersion', entry)

    def test_missing_build_is_not_invented(self):
        entry = self.build(*self.make_release(None))
        self.assertNotIn('buildVersion', entry['versions'][0])

    def test_size_and_digest_mismatch_rejected(self):
        for field, value in [('size', 0), ('digest', 'sha256:wrong')]:
            with self.subTest(field=field):
                config, release, data = self.make_release()
                release['assets'][0][field] = value
                with self.assertRaises(RuntimeError):
                    self.build(config, release, data)

    def test_required_checksum(self):
        config, release, data = self.make_release()
        config['require_sha256sums'] = True
        with self.assertRaisesRegex(RuntimeError, 'no SHA256SUMS'):
            self.build(config, release, data)
        release['assets'].append({'name': 'SHA256SUMS', 'browser_download_url': 'https://example.com/sums'})
        for digest in [hashlib.sha256(data).hexdigest(), 'wrong']:
            with patch.object(update, 'fetch', side_effect=[json.dumps(release).encode(), data,
                              (digest + '  test.ipa\n').encode()]):
                if digest == 'wrong':
                    with self.assertRaisesRegex(RuntimeError, 'SHA256 verification failed'):
                        update.build_entry(config)
                else:
                    self.assertEqual(update.build_entry(config)['version'], '1.4.1')

    def test_transient_network_retry_then_success(self):
        errors = [urllib.error.HTTPError('https://example.com', code, '', {}, None)
                  for code in [408, 429, 500, 502, 503, 504]]
        errors += [urllib.error.URLError('temporary'), TimeoutError(),
                   http.client.IncompleteRead(b'partial', 99), ConnectionResetError()]
        for error in errors:
            with self.subTest(error=repr(error)):
                response = MagicMock()
                response.__enter__.return_value.read.return_value = b'ok'
                with patch.object(update.urllib.request, 'urlopen', side_effect=[error, response]) as call, \
                        patch.object(update.time, 'sleep') as wait:
                    self.assertEqual(update.fetch('https://example.com'), b'ok')
                    self.assertEqual(call.call_count, 2)
                    wait.assert_called_once_with(1)

    def test_permanent_error_no_retry_and_exhaustion(self):
        for code, attempts in [(401, 1), (403, 1), (404, 1), (503, 3)]:
            with self.subTest(code=code):
                error = urllib.error.HTTPError('https://example.com', code, '', {}, None)
                with patch.object(update.urllib.request, 'urlopen', side_effect=error) as call, \
                        patch.object(update.time, 'sleep') as wait:
                    with self.assertRaises(urllib.error.HTTPError):
                        update.fetch('https://example.com')
                    self.assertEqual(call.call_count, attempts)
                    self.assertEqual(wait.call_count, attempts - 1)

    def test_rate_limit_retry_is_bounded(self):
        error = urllib.error.HTTPError('https://example.com', 403, '',
                                      {'Retry-After': '999'}, None)
        with patch.object(update.urllib.request, 'urlopen', side_effect=error), \
                patch.object(update.time, 'sleep') as wait:
            with self.assertRaises(urllib.error.HTTPError):
                update.fetch('https://example.com')
            self.assertEqual([c.args[0] for c in wait.call_args_list], [60, 60])

    def test_all_failed_or_missing_fallback_leaves_source_unchanged(self):
        for old_apps in [[{'name': 'One', 'version': 'old'}], []]:
            with self.subTest(old_apps=old_apps), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                (root / 'apps.json').write_text(json.dumps([{'name': 'One'}]))
                original = json.dumps({'apps': old_apps})
                (root / 'source.json').write_text(original)
                with patch.object(update, 'ROOT', root), \
                        patch.object(update, 'build_entry', side_effect=RuntimeError('offline')):
                    with self.assertRaises(RuntimeError):
                        update.main()
                self.assertEqual((root / 'source.json').read_text(), original)
                self.assertFalse((root / 'source.json.tmp').exists())

    def test_step_summary_is_written(self):
        with tempfile.TemporaryDirectory() as d:
            report = Path(d) / 'summary.md'
            with patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(report)}):
                update.write_summary(['- One: FALLBACK'], '1 fallback')
            self.assertIn('FALLBACK', report.read_text())


if __name__ == '__main__':
    unittest.main()
