import unittest

from policy import proposal, stable_tag

BASE = b'name: secure-entry\nversion: 0.5.19\nrequires_hermes: "==0.23.2"\nprovides_tools: []\n'


class PolicyTests(unittest.TestCase):
    def test_generated_manifest_and_registration_agree_on_exact_versions(self):
        import importlib.util
        from pathlib import Path
        import sys
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        root = Path(__file__).resolve().parents[2]
        with TemporaryDirectory() as tmp:
            entry = Path(tmp) / '__init__.py'
            entry.write_bytes((root / '__init__.py').read_bytes())
            spec = importlib.util.spec_from_file_location('candidate', entry)
            assert spec and spec.loader
            plugin = importlib.util.module_from_spec(spec)
            host = SimpleNamespace()
            service = SimpleNamespace(Service=Mock())
            with patch.dict(sys.modules, {'candidate': plugin, 'candidate.secure_entry.service': service,
                                          'hermes_cli.plugins_manifest': host, 'hermes_constants': Mock()}):
                spec.loader.exec_module(plugin)
                data = BASE.replace(b'==0.23.2', b'>=0.23.2,<=1.0.0,!=0.23.3,!=0.23.4,!=0.23.5,!=0.23.6')
                versions = ['0.23.2', '1.0.0']
                for n in range(7):
                    if n:
                        data, versions = proposal(data, f'v1.0.{n}')
                    (entry.parent / 'plugin.yaml').write_bytes(data)
                    for version in versions + ['0.23.3', '0.23.7', '0.24.0', 'unknown',
                                               f'1.0.{n}rc1', f'1.0.{n+1}', '1.1.0']:
                        host.running_hermes_version = lambda: version
                        ctx = Mock()
                        ctx.get_config.side_effect = LookupError('reached configuration')
                        expected = LookupError if version in versions else RuntimeError
                        with self.subTest(n=n, version=version), self.assertRaises(expected):
                            plugin.register(ctx)
                for invalid in (data.replace(b'1.0.6', b'1.0.7'), data.replace(b',!=0.23.4', b''), data + data):
                    (entry.parent / 'plugin.yaml').write_bytes(invalid)
                    host.running_hermes_version = lambda: '1.0.0'
                    with self.assertRaises(RuntimeError):
                        plugin.register(Mock())
                # The next 1.1 patch proposal must activate all three retained
                # official tags and the new patch, never a gap or prerelease.
                latest = BASE.replace(
                    b'==0.23.2',
                    b'>=0.23.2,<=1.1.1,!=0.23.3,!=0.23.4,!=0.23.5,!=0.23.6,'
                    b'!=1.0.1,!=1.0.2,!=1.0.3,!=1.0.4,!=1.0.5,!=1.0.6,!=1.0.7,!=1.0.8,!=1.1.0',
                )
                candidate, versions = proposal(latest, 'v1.1.2')
                (entry.parent / 'plugin.yaml').write_bytes(candidate)
                for version in versions + ['0.23.7', '0.24.0', '1.0.8', '1.0.9', '1.1.0',
                                           '1.1.2rc1', '1.1.3', 'unknown']:
                    host.running_hermes_version = lambda: version
                    ctx = Mock()
                    ctx.get_config.side_effect = LookupError('reached configuration')
                    expected = LookupError if version in versions else RuntimeError
                    with self.subTest(version=version), self.assertRaises(expected):
                        plugin.register(ctx)
                for invalid in (candidate.replace(b'<=1.1.2', b'<=1.1.7'),
                                candidate.replace(b',!=1.1.0', b''), candidate + candidate):
                    (entry.parent / 'plugin.yaml').write_bytes(invalid)
                    host.running_hermes_version = lambda: '1.1.1'
                    with self.assertRaisesRegex(RuntimeError, 'Unexpected Secure Entry Hermes compatibility'):
                        plugin.register(Mock())
                service.Service.assert_not_called()

    def test_reviewed_1_1_train_preserves_older_hosts_and_excluded_gaps(self):
        from policy import discovery_tag

        spec = (b'>=0.23.2,<=1.1.1,!=0.23.3,!=0.23.4,!=0.23.5,!=0.23.6,'
                b'!=1.0.1,!=1.0.2,!=1.0.3,!=1.0.4,!=1.0.5,!=1.0.6,!=1.0.7,!=1.0.8,!=1.1.0')
        data = BASE.replace(b'==0.23.2', spec)
        self.assertEqual(discovery_tag(data, 'v1.2.0'), 'v1.1.2')
        candidate, versions = proposal(data, 'v1.1.2')
        self.assertEqual(candidate, data.replace(b'<=1.1.1', b'<=1.1.2'))
        self.assertEqual(versions, ['0.23.2', '1.0.0', '1.1.1', '1.1.2'])
        for admitted in ('v0.23.2', 'v1.0.0', 'v1.1.1'):
            self.assertIsNone(proposal(data, admitted))
        for gap in ('v0.23.7', 'v1.0.8', 'v1.1.0', 'v1.1.3', 'v1.2.0'):
            with self.subTest(gap=gap), self.assertRaises(ValueError):
                proposal(data, gap)
        with self.assertRaises(ValueError):
            proposal(data.replace(b'<=1.1.1', b'<=1.1.6'), 'v1.1.7')

    def test_adjacent_patch_changes_only_gate(self):
        manifest, versions = proposal(BASE, 'v0.23.3')
        self.assertEqual(manifest, BASE.replace(b'==0.23.2', b'>=0.23.2,<=0.23.3'))
        self.assertEqual(versions, ['0.23.2', '0.23.3'])

    def test_extension_rechecks_all_previously_admitted_patches(self):
        manifest, _ = proposal(BASE, 'v0.23.3')
        _, versions = proposal(manifest, 'v0.23.4')
        self.assertEqual(versions, ['0.23.2', '0.23.3', '0.23.4'])

    def test_already_supported_is_noop(self):
        self.assertIsNone(proposal(BASE, 'v0.23.2'))
        manifest, _ = proposal(BASE, 'v0.23.3')
        self.assertIsNone(proposal(manifest, 'v0.23.2'))

    def test_no_gaps_minor_changes_downgrades_or_prereleases(self):
        for tag in ('v0.23.4', 'v0.24.0', 'v1.23.3', 'v0.23.1', 'v0.23.3rc1', 'v0.23.03', 'unknown', 'v0.23.3\n'):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                proposal(BASE, tag)

    def test_noncanonical_or_duplicate_manifest_gate_is_refused(self):
        for data in (BASE.replace(b'==0.23.2', b'>=0.23.2'), BASE + b'requires_hermes: "==0.23.2"\n',
                     BASE.replace(b'version:', b'"requires_hermes": "==0.23.6"\nversion:'),
                     BASE.replace(b'==0.23.2', b'>=0.22.0,<=0.23.2')):
            with self.subTest(data=data), self.assertRaises(ValueError):
                proposal(data, 'v0.23.3')

    def test_matrix_budget_does_not_silently_drop_supported_hosts(self):
        with self.assertRaises(ValueError):
            proposal(BASE.replace(b'==0.23.2', b'>=0.23.2,<=0.23.9'), 'v0.23.10')

    def test_release_metadata_must_be_explicit_and_match_requested_tag(self):
        release = dict(tag_name='v0.23.3', draft=False, prerelease=False)
        self.assertEqual(stable_tag(release, 'v0.23.3'), 'v0.23.3')
        for change in (dict(draft=True), dict(prerelease=True), dict(draft=None), dict(tag_name='v0.23.4')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                stable_tag(release | change, 'v0.23.3')

    def test_crlf_and_other_manifest_bytes_are_preserved(self):
        data = BASE.replace(b'\n', b'\r\n')
        actual, _ = proposal(data, 'v0.23.3')
        self.assertEqual(actual, data.replace(b'==0.23.2', b'>=0.23.2,<=0.23.3'))
