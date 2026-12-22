import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from package_openai_plugin import SOURCES, build, collect, validate


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.files = collect()

    def change(self, path, change):
        data = json.loads(self.files[path])
        change(data)
        self.files[path] = json.dumps(data).encode()
        if path == '.codex-plugin/plugin.json':
            portable = {k: v for k, v in data.items()
                        if k not in ('skills', 'mcpServers', 'interface')}
            portable = json.loads(json.dumps(portable))
            portable['$schema'] = 'https://agent-plugins.org/schemas/1.0.0/plugin.schema.json'
            portable['extensions']['com.openai']['interface'] = data['interface']
            self.files['plugin.json'] = json.dumps(portable).encode()
        elif path == '.mcp.json':
            self.files['mcp.json'] = json.dumps({
                '$schema': 'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json', **data
            }).encode()

    def test_archive_is_curated_and_reproducible(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = build(Path(directory), self.files)
            original = archive.read_bytes()
            self.assertEqual(build(Path(directory), self.files).read_bytes(), original)
            with zipfile.ZipFile(archive) as zipped:
                self.assertEqual(set(zipped.namelist()), set(SOURCES))
                self.assertEqual(zipped.read('skills/slash-markets-kite-data/SKILL.md'),
                                 self.files['skills/slash-markets-kite-data/SKILL.md'])

    def test_rejects_extra_secret_file(self):
        self.files['.env'] = b'SYNTHETIC=not-a-real-secret'
        with self.assertRaises(ValueError):
            validate(self.files)

    def test_rejects_auth_headers(self):
        self.change('.mcp.json', lambda d: d['mcpServers']['slash-markets'].update(
            headers={'Authorization': 'Bearer synthetic'}))
        with self.assertRaises(ValueError):
            validate(self.files)

    def test_rejects_reviewer_credentials(self):
        self.change('.codex-plugin/plugin.json', lambda d:
                    d['extensions']['com.openai']['review'].update(test_credentials='synthetic'))
        with self.assertRaises(ValueError):
            validate(self.files)

    def test_rejects_escaping_asset(self):
        self.change('.codex-plugin/plugin.json', lambda d:
                    d['interface'].update(logo='../outside.png'))
        with self.assertRaises(ValueError):
            validate(self.files)

    def test_rejects_missing_skill(self):
        del self.files['skills/slash-markets-kite-data/SKILL.md']
        with self.assertRaises(ValueError):
            validate(self.files)

    def test_rejects_overlong_listing(self):
        self.change('.codex-plugin/plugin.json', lambda d:
                    d['interface'].update(shortDescription='a' * 31))
        with self.assertRaises(ValueError):
            validate(self.files)

    def test_rejects_staging_endpoint(self):
        self.change('.mcp.json', lambda d: d['mcpServers']['slash-markets'].update(
            url='https://staging-kite-mcp.slash.markets/'))
        with self.assertRaises(ValueError):
            validate(self.files)

    def test_rejects_missing_portable_schema(self):
        self.change('plugin.json', lambda d: d.pop('$schema'))
        with self.assertRaisesRegex(ValueError, 'schema'):
            validate(self.files)

    def test_rejects_unsynchronized_manifest(self):
        self.change('plugin.json', lambda d: d.update(version='0.2.1'))
        with self.assertRaisesRegex(ValueError, 'manifests differ'):
            validate(self.files)

    def test_rejects_public_app_bindings(self):
        self.change('plugin.json', lambda d: d.update(apps='./.app.json'))
        with self.assertRaises(ValueError):
            validate(self.files)

    def test_rejects_invalid_category(self):
        self.change('.codex-plugin/plugin.json', lambda d:
                    d['interface'].update(category='finance'))
        with self.assertRaisesRegex(ValueError, 'category'):
            validate(self.files)

    def test_rejects_whitespace_duplicate_prompts(self):
        self.change('.codex-plugin/plugin.json', lambda d:
                    d['interface'].update(defaultPrompt=['Show my holdings.', 'Show  my holdings.']))
        with self.assertRaisesRegex(ValueError, 'Duplicate prompts'):
            validate(self.files)

    def test_rejects_listing_logo_below_256(self):
        import struct
        png = self.files['assets/icon.png']
        self.files['assets/icon.png'] = png[:16] + struct.pack('>II', 128, 128) + png[24:]
        with self.assertRaisesRegex(ValueError, 'Icon dimensions'):
            validate(self.files)


if __name__ == '__main__':
    unittest.main()
