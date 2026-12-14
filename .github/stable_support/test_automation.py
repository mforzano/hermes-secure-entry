import unittest
from subprocess import CalledProcessError
from unittest.mock import Mock

from automation import UPSTREAM, plan, publication_blocker, publish
from test_policy import BASE

BASE_SHA = 'a' * 40


def releases(endpoint, **kwargs):
    tag = endpoint.rsplit('/', 1)[-1]
    if tag == 'latest':
        tag = 'v0.23.3'
    if '/releases/' in endpoint:
        return {'tag_name': tag, 'draft': False, 'prerelease': False}
    if '/git/ref/tags/' in endpoint:
        return {'object': {'type': 'commit', 'sha': {'v0.23.2': 'b', 'v0.23.3': 'c'}[tag] * 40}}
    raise AssertionError(endpoint)


class AutomationTests(unittest.TestCase):
    def test_split_baseline_retains_exclusions_and_every_admitted_host(self):
        source = b'requires_hermes: ">=0.23.2,<=1.0.0,!=0.23.3,!=0.23.4,!=0.23.5,!=0.23.6"\n'
        tags = ['v0.23.2', 'v1.0.0', 'v1.0.1', 'v1.0.2']

        def api(endpoint):
            tag = endpoint.split('/')[-1]
            if '/releases/' in endpoint:
                return dict(tag_name='v1.0.4' if tag == 'latest' else tag, draft=False, prerelease=False)
            self.assertEqual(endpoint, f'{UPSTREAM}/git/ref/tags/{tag}')
            return {'object': {'type': 'commit', 'sha': str(tags.index(tag)) * 40}}

        for n in (1, 2):
            approved, payload = plan(api, BASE_SHA, source)
            self.assertEqual([h['tag'] for h in approved['hosts']], tags[:2+n])
            self.assertEqual(payload, source.replace(f'<=1.0.{n-1}'.encode(), f'<=1.0.{n}'.encode()))
            self.assertEqual(payload, f'requires_hermes: "{approved["spec"]}"\n'.encode())
            source = payload
        for bad in (source.replace(b',!=0.23.4', b''), source.replace(b'1.0.2', b'1.1.0'),
                    source.replace(b'1.0.2', b'1.0.6')):
            with self.assertRaises(ValueError):
                plan(api, BASE_SHA, bad, requested='v1.0.7')

    def test_plan_resolves_exact_official_commits(self):
        approved, payload = plan(releases, BASE_SHA, BASE)
        self.assertEqual(approved['hosts'], [dict(tag='v0.23.2', sha='b' * 40), dict(tag='v0.23.3', sha='c' * 40)])
        self.assertNotEqual(payload, BASE)

    def test_discovery_catches_up_one_official_patch_at_a_time(self):
        for latest in ('v0.23.5', 'v0.24.0'):
            with self.subTest(latest=latest):
                def api(endpoint):
                    if endpoint == f'{UPSTREAM}/releases/latest':
                        return dict(tag_name=latest, draft=False, prerelease=False)
                    return releases(endpoint)

                approved, _ = plan(api, BASE_SHA, BASE)
                self.assertEqual(approved['tag'], 'v0.23.3')
                self.assertEqual(approved['spec'], '>=0.23.2,<=0.23.3')
                self.assertEqual(approved['hosts'], [dict(tag='v0.23.2', sha='b' * 40),
                                                     dict(tag='v0.23.3', sha='c' * 40)])

    def test_discovery_refuses_missing_or_invalid_exact_next_release(self):
        latest = dict(tag_name='v0.24.0', draft=False, prerelease=False)
        for invalid in (CalledProcessError(1, 'gh'), {**latest, 'tag_name': 'v0.23.4'},
                        {**latest, 'tag_name': 'v0.23.3', 'draft': True},
                        {**latest, 'tag_name': 'v0.23.3', 'prerelease': True}):
            with self.subTest(invalid=invalid):
                next_release = f'{UPSTREAM}/releases/tags/v0.23.3'

                def api(endpoint):
                    if endpoint == f'{UPSTREAM}/releases/latest':
                        return latest
                    if endpoint == next_release:
                        if isinstance(invalid, CalledProcessError):
                            raise invalid
                        return invalid
                    return releases(endpoint)

                fetch = Mock(side_effect=api)
                error = CalledProcessError if isinstance(invalid, CalledProcessError) else ValueError
                with self.assertRaises(error):
                    plan(fetch, BASE_SHA, BASE)
                fetch.assert_called_with(next_release)

    def test_explicit_newer_tag_is_not_reinterpreted_as_next_patch(self):
        api = Mock(side_effect=releases)
        with self.assertRaisesRegex(ValueError, 'Only the next same-minor patch'):
            plan(api, BASE_SHA, BASE, requested='v0.23.5')
        api.assert_called_once_with(f'{UPSTREAM}/releases/tags/v0.23.5')

    def test_publication_recomputes_same_next_patch_when_latest_advances(self):
        approved, _ = plan(releases, BASE_SHA, BASE)
        branch = 'automation/hermes-stable-v0.23.3'

        def api(endpoint, *, paginate=False):
            if endpoint == f'{UPSTREAM}/releases/latest':
                return dict(tag_name='v0.23.5', draft=False, prerelease=False)
            if paginate:
                return [[{'head': {'ref': branch, 'repo': {'full_name': 'mforzano/hermes-secure-entry'}}}]]
            if '/matching-refs/' in endpoint:
                return []
            return releases(endpoint)

        result = publish(api, BASE_SHA, BASE, approved, 'success',
                         'https://github.com/mforzano/hermes-secure-entry/actions/runs/1')
        self.assertEqual(result, 'An automation PR is already open; no new PR.')

    def test_already_supported_skips_tag_resolution(self):
        api = Mock(return_value=dict(tag_name='v0.23.2', draft=False, prerelease=False))
        self.assertIsNone(plan(api, BASE_SHA, BASE))
        api.assert_called_once_with(f'{UPSTREAM}/releases/latest')

    def test_open_bot_pr_or_closed_exact_candidate_blocks_duplicate(self):
        branch = 'automation/hermes-stable-v0.23.3'
        old = 'automation/hermes-stable-v0.23.2'
        self.assertIsNotNone(publication_blocker(branch, {old}, set(), set()))
        self.assertIsNotNone(publication_blocker(branch, set(), {branch}, set()))
        self.assertIsNone(publication_blocker(branch, set(), {old}, set()))

    def test_orphan_branch_is_not_overwritten(self):
        branch = 'automation/hermes-stable-v0.23.3'
        with self.assertRaises(ValueError):
            publication_blocker(branch, set(), set(), {branch})

    def test_unverified_or_stale_plan_performs_no_writes(self):
        api = Mock(side_effect=releases)
        approved, _ = plan(api, BASE_SHA, BASE)
        api.reset_mock()
        for evidence, result in ((approved, 'skipped'), ({**approved, 'base': 'f' * 40}, 'success')):
            with self.subTest(result=result), self.assertRaises(ValueError):
                publish(api, BASE_SHA, BASE, evidence, result, 'https://github.com/mforzano/hermes-secure-entry/actions/runs/1')
        self.assertTrue(all(not call.kwargs for call in api.mock_calls))

    def test_bad_tag_object_is_not_verification_evidence(self):
        def api(endpoint):
            if '/git/ref/' in endpoint:
                return {'object': {'type': 'tree', 'sha': 'b' * 40}}
            return releases(endpoint)
        with self.assertRaises(ValueError):
            plan(api, BASE_SHA, BASE)
