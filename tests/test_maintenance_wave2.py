"""Wave 2 regressions: isolated files and in-memory services only."""
from dataclasses import asdict, replace
import io
import json
import logging
import tomllib
from unittest.mock import Mock, patch

import pytest

from lightkeeper import __main__ as cli, reviewer
from lightkeeper.engines.base import QuotaError
from lightkeeper.journal import Journal
from lightkeeper.github import GhError
from lightkeeper.models import AnswerV2, Decision, Finding
from lightkeeper.posting import _model_text, render_body
from lightkeeper.reviewer import ReviewerError
from lightkeeper.settings import CommentSettings, RepoSettings, load_settings, save_settings, settings_digest
from tests.helpers import FakeReviewer, HEAD, PENDING_PROD, PLAN_JOB, make_file, make_pr, make_run
from tests.test_lifecycle import APPROVE, LifecycleBase


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_sparse_settings_form_preserves_other_tables_and_explicit_defaults(tmp_path, newline):
    prefix = '# Keep this comment\n[identity]\nlogin = "me"\n[agent]\neffort = "medium" # explicit default\n'
    target = '[repos."org/repo"]\npost = "dry-run" # explicit default\n'
    suffix = '[repos."org/other"]\n# Keep this too\n[screen]\nclock = true\n'
    source = (prefix + target + suffix).replace('\n', newline).encode()
    file = tmp_path / 'settings.toml'
    file.write_bytes(source)
    (tmp_path / 'rules.md').write_text('Review carefully.', encoding='utf-8')
    form = asdict(load_settings(tmp_path).repo('org/repo'))
    form.pop('name')
    form['enabled'] = False
    save_settings(tmp_path, {'repos': {'org/repo': form}}, settings_digest(tmp_path))
    result = file.read_bytes()
    assert result.startswith(prefix.replace('\n', newline).encode())
    assert result.endswith(suffix.replace('\n', newline).encode())
    raw = tomllib.loads(result.decode())
    assert raw['repos']['org/repo'] == {'post': 'dry-run', 'enabled': False}
    assert raw['agent'] == {'effort': 'medium'}
    assert file.stat().st_mode & 0o777 == 0o600
    save_settings(tmp_path, {'screen': asdict(load_settings(tmp_path).screen)}, settings_digest(tmp_path))
    assert file.read_bytes() == result


def test_settings_patch_handles_multiline_values_and_quoted_table_names(tmp_path):
    file = tmp_path / 'settings.toml'
    source = '''[identity]
login = "me"
[agent]
profile = """profiles/
[screen]
"""
[repos.'org/repo'] # quoted header
allowed = [
  "approve", # retain syntax for unchanged keys
  "comment",
]
[screen]
tempo = 1.0
'''
    file.write_text(source, encoding='utf-8')
    (tmp_path / 'rules.md').write_text('Review carefully.', encoding='utf-8')
    save_settings(tmp_path, {'repos': {'org/repo': {'enabled': False}}}, settings_digest(tmp_path))
    assert file.read_text().startswith(source.split('[screen]\ntempo')[0])
    assert file.read_text().endswith('[screen]\ntempo = 1.0\n')
    assert not load_settings(tmp_path).repo('org/repo').enabled


class TickAndGateTests(LifecycleBase):
    def test_rate_limited_item_stops_tick_and_increments_backoff(self):
        self.gh.search_results = [('org/repo', 7), ('org/repo', 8)]
        runner = self.runner()
        for status in ('HTTP 429', 'HTTP 403 secondary rate limit'):
            with self.subTest(status=status), patch.object(runner, 'process_pr', side_effect=GhError(['api'], 1, status)) as process, patch.object(self.gh, 'approval_requests') as discovery:
                for failures in (1, 2):
                    runner.tick()
                    self.assertEqual(runner._tick_failures, failures)
                    self.assertEqual(process.call_count, failures)
                discovery.assert_not_called()
            runner._tick_failures = 0
        with patch.object(runner, 'process_pr', return_value='skip'):
            runner.tick()
        self.assertEqual(runner._tick_failures, 0)

    def test_deployment_new_failure_defers_then_reassesses(self):
        run = make_run()
        self.gh.runs = [run]
        self.gh.pending[(run.repo, run.run_id)] = [PENDING_PROD]
        failed = replace(PLAN_JOB, conclusion='failure')
        model = FakeReviewer([APPROVE, APPROVE])
        runner = self.runner(reviewer=model)
        with patch.object(self.gh, 'jobs', side_effect=[[PLAN_JOB], [failed], [failed], [failed]]) as jobs, patch.object(self.gh, 'previous_success', return_value=None) as baseline:
            self.assertEqual(runner.process_run(run.repo, run.run_id), 'defer')
            self.assertEqual(self.events()[-1], ('defer', 'a job failed during assessment'))
            self.assertEqual(self.gh.writes, [])
            self.assertEqual(baseline.call_count, 1)
            self.assertEqual(runner.process_run(run.repo, run.run_id), 'applied')
            self.assertEqual(jobs.call_count, 4)
        self.assertEqual(model.calls, 2)

    def test_quota_reset_is_capped_and_review_resumes(self):
        runner = self.runner(reviewer=FakeReviewer([APPROVE]))
        for reset in (self.now + 100 * 86400, float('inf')):
            runner._pause_reviewer(ReviewerError('quota', QuotaError('quota', reset_at=reset)))
            self.assertEqual(runner.reviewer_paused_until, self.now + 8 * 86400)
        self.now += 8 * 86400
        self.gh.pr_snapshots[('org/repo', 7)] = [make_pr()]
        runner.tick()
        self.assertEqual(len(self.gh.writes), 1)


@pytest.mark.parametrize('text,expected', [
    ('`unclosed @alice', '`unclosed alice'),
    ('.@alice', '.alice'),
    ('``mismatched @alice`', '``mismatched alice`'),
    ('``@alice ` @bob`` @carol', '``@alice ` @bob`` carol'),
    (r'\`@alice`', r'\`alice`'),
])
def test_mentions_require_closed_matching_code_spans(text, expected):
    assert _model_text(text) == expected


def test_findings_paths_and_urls_cannot_leak_mentions():
    answer = AnswerV2('approve', '', (Finding('important', 'diff', 'Fix this', '` @alice', '.@bob'),), '', why='Safe')
    body = render_body(answer, '{findings}', CommentSettings(disclose=False), RepoSettings('org/repo'),
                       head_sha=HEAD, judgement='a' * 12, engine_label='claude/opus', login='me').body
    assert '@bob' not in body and '(.%40bob)' in body          # the link stays valid and cannot mention
    assert '`` ` @alice ``' in body                             # inert inside a code span


@pytest.mark.parametrize('why,watch', [('<!', '--'), ('--', '>')])
def test_adjacent_placeholders_cannot_assemble_comment_delimiters(why, watch):
    answer = AnswerV2('approve', '', (), '', why=why, watch=watch)
    body = render_body(answer, '<!-- owner comment -->{why}{watch}', CommentSettings(), RepoSettings('org/repo'),
                       head_sha=HEAD, judgement='a' * 12, engine_label='claude/opus', login='me').body
    public, trace = body.rsplit('\n\n', 1)
    assert public.count('<!--') == 1 and public.count('-->') == 1
    assert '<!-- owner comment -->' in public
    assert 'Automated review for @me' in public
    assert trace.startswith('<!-- lightkeeper v2')


def test_core_log_cleaner_flattens_untrusted_lines_and_controls():
    payload = 'title\nforged\x9b31m\u202ehidden\u2066text\u2028next\u2029end'
    assert cli.clean_log_text(payload) == 'title forged31mhiddentext next end'
    record = logging.LogRecord('test', logging.ERROR, __file__, 1, '%s', (payload,), None)
    assert cli.PlainLogFormatter().format(record) == cli.clean_log_text(payload)
    try:
        raise ValueError(payload)
    except ValueError:
        import sys
        record.exc_info = sys.exc_info()
    text = cli.PlainLogFormatter().format(record)
    assert '\nTraceback (most recent call last):\n' in text
    assert text.endswith('ValueError: ' + cli.clean_log_text(payload))


def test_status_escapes_terminal_formatting_without_changing_json():
    value = {'title': '\u202e\x9b雪\nforged'}
    journal = Mock(summary=Mock(return_value=value))
    with patch('sys.stdout', new_callable=io.StringIO) as stdout:
        cli._status(journal)
    assert stdout.getvalue().isascii()
    assert json.loads(stdout.getvalue()) == value
    journal.replay.assert_called_once_with(read_only=True)


@pytest.mark.parametrize('name', ['org/.', 'org/..'])
def test_check_repo_rejects_path_segments_without_api_call(name):
    gh = Mock()
    with pytest.raises(ValueError):
        cli.check_repo(gh, name)
    gh.json.assert_not_called()


def test_rendered_session_file_is_private(tmp_path):
    path = tmp_path / 'rendered.md'
    path.write_text('old', encoding='utf-8')
    path.chmod(0o644)
    cli.Runner._save_rendered(Decision('approve', '', 'ai', data={'session': str(tmp_path)}), '雪')
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.read_text(encoding='utf-8') == '雪'


def test_inline_diff_uses_disk_path_separator():
    assert 'path: docs/readme.md\n' in reviewer._diff((make_file(),))


def test_unused_legacy_entry_points_are_removed_and_old_satisfied_replays(tmp_path):
    for name in ('PR_SCHEMA', 'DEPLOY_SCHEMA', 'parse_pr_answer', 'parse_deploy_answer', 'parse_envelope'):
        assert not hasattr(reviewer, name)
    journal = Journal(tmp_path / 'journal.jsonl')
    assert not hasattr(journal, 'deferred_keys') and not hasattr(journal, '_defer_kind')
    key = ('org/repo', 100, 1, 555)
    journal.append(kind='deployment', key=key, event='satisfied', mode='live', policy='old')
    replay = Journal(journal.path)
    replay.replay(read_only=True)
    assert replay.is_final(key, 'new', 'live', 'changed')


@pytest.mark.parametrize('section,changes,expected', [
    ('agent', {'budget_usd': 5}, {}),
    ('agent', {'effort': 'high'}, {'effort': 'high'}),
    ('comment', {'disclose': False}, {'disclose': False}),
    ('screen', {'clock': True, 'moon': False, 'tempo': .8}, {'moon': False}),
])
def test_sparse_global_form_patches_only_changed_values(tmp_path, section, changes, expected):
    source = '[identity]\nlogin = "me"\n'
    file = tmp_path / 'settings.toml'
    file.write_text(source, encoding='utf-8')
    save_settings(tmp_path, {section: changes}, settings_digest(tmp_path))
    raw = tomllib.loads(file.read_text())
    assert raw.get(section, {}) == expected
    assert set(raw) == ({'identity', section} if expected else {'identity'})
    assert file.read_text().startswith(source)


def test_unchanged_boolean_value_cannot_hide_invalid_type(tmp_path):
    from lightkeeper.settings import SettingsError
    file = tmp_path / 'settings.toml'
    source = '[identity]\nlogin = "me"\n'
    file.write_text(source, encoding='utf-8')
    with pytest.raises(SettingsError):
        save_settings(tmp_path, {'screen': {'clock': 1}}, settings_digest(tmp_path))
    assert file.read_text() == source


@pytest.mark.parametrize('why,watch', [('`@alice`', '``@bob``'), ('@', 'carol')])
def test_assembled_mentions_are_checked_again(why, watch):
    answer = AnswerV2('approve', '', (), '', why=why, watch=watch)
    body = render_body(answer, '{why}{watch}', CommentSettings(disclose=False), RepoSettings('org/repo'),
                       head_sha=HEAD, judgement='a' * 12, engine_label='claude/opus', login='me').body
    # Joining single and double runs leaves neither original code span closed.
    assert '@bob' not in body and '@carol' not in body


def test_multiline_code_mentions_stay_safe_when_closing_span_is_clipped():
    answer = AnswerV2('approve', '`\n@alice\n' + 'x\n' * 3000 + '`', (), '', why='Safe')
    body = render_body(answer, '{summary}', CommentSettings(), RepoSettings('org/repo'),
                       head_sha=HEAD, judgement='a' * 12, engine_label='claude/opus', login='me').body
    assert '@alice' not in body
    assert 'Automated review for @me' in body


def test_empty_placeholder_does_not_change_owner_comment():
    answer = AnswerV2('approve', '', (), '', why='Safe', watch='')
    body = render_body(answer, '<!{watch}-- owner -->{why}', CommentSettings(), RepoSettings('org/repo'),
                       head_sha=HEAD, judgement='a' * 12, engine_label='claude/opus', login='me').body
    assert body.startswith('<!-- owner -->Safe')


@pytest.mark.parametrize('name', ['org/.', 'org/..'])
def test_cli_rejects_path_segments_before_constructing_gh(name):
    with patch.object(cli, 'Gh') as gh, patch('sys.stderr', new_callable=io.StringIO):
        assert cli.main(['--check-repo', name]) == 2
    gh.assert_not_called()


class FurtherTickAndGateTests(LifecycleBase):
    def test_deployment_throttling_stops_discovery_or_remaining_runs(self):
        self.gh.notifications = [('org/repo', 100, '2026-12-01T00:00:00Z'),
                                 ('org/private', 101, '2026-12-01T00:00:00Z')]
        runner = self.runner()
        for stage in ('waiting_runs', 'process_run'):
            with self.subTest(stage=stage), patch.object(self.gh, 'waiting_runs', return_value=[]) as discovery, patch.object(runner, 'process_run', return_value='skip') as process:
                failing = discovery if stage == 'waiting_runs' else process
                failing.side_effect = GhError(['api'], 1, 'HTTP 429')
                self.assertEqual(runner.tick(), {'error': 1})
                self.assertEqual(failing.call_count, 1)
                self.assertEqual(runner._tick_failures, 1)
                self.assertEqual(runner.seen_requests, {})
                if stage == 'waiting_runs':
                    process.assert_not_called()
                runner._tick_failures = 0

    def test_new_failed_job_conclusions_defer_but_existing_failure_is_context(self):
        run = make_run()
        self.gh.runs = [run]
        self.gh.pending[(run.repo, run.run_id)] = [PENDING_PROD]
        runner = self.runner()
        decision = replace(APPROVE, data={'environment_id': PENDING_PROD.env_id, 'failed_jobs': [1]})
        for conclusion in ('failure', 'error', 'timed_out', 'cancelled', 'action_required', 'stale', 'startup_failure'):
            with self.subTest(conclusion=conclusion), patch.object(self.gh, 'jobs', return_value=[replace(PLAN_JOB, job_id=2, conclusion=conclusion)]):
                self.assertEqual(runner._write_gate(run, decision), {'defer': 'a job failed during assessment'})
        self.assertEqual(self.gh.writes, [])
        with patch.object(self.gh, 'jobs', return_value=[replace(PLAN_JOB, conclusion='failure')]):
            self.assertIn('applied', runner._write_gate(run, decision))

    def test_prewrite_jobs_failure_defers_without_losing_assessment(self):
        run = make_run()
        self.gh.runs = [run]
        self.gh.pending[(run.repo, run.run_id)] = [PENDING_PROD]
        model = FakeReviewer([APPROVE])
        runner = self.runner(reviewer=model)
        with patch.object(self.gh, 'jobs', side_effect=[[PLAN_JOB], GhError(['api'], 1, 'HTTP 500'), [PLAN_JOB], [PLAN_JOB]]):
            with self.assertRaises(GhError):
                runner.process_run(run.repo, run.run_id)
            self.assertEqual(self.events()[-1][0], 'defer')
            self.assertEqual(self.gh.writes, [])
            self.assertEqual(runner.process_run(run.repo, run.run_id), 'applied')
        self.assertEqual(model.calls, 1)

    def test_text_and_numeric_quota_resets_are_capped_but_weekly_reset_is_kept(self):
        from lightkeeper.engines.claude import parse_envelope
        for extra in ({'result': 'quota exhausted; resets 2099-12-01T00:00:00Z'},
                      {'result': 'quota exhausted', 'reset_at': self.now + 100 * 86400},
                      {'result': 'quota exhausted', 'reset_at': self.now + 7 * 86400}):
            with self.subTest(extra=extra), self.assertRaises(QuotaError) as caught:
                parse_envelope(json.dumps({'is_error': True, **extra}), now=self.now)
            runner = self.runner()
            runner._pause_reviewer(ReviewerError('quota', caught.exception))
            self.assertEqual(runner.reviewer_paused_until, min(caught.exception.reset_at, self.now + 8 * 86400))
