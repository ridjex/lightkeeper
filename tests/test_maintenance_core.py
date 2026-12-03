"""Maintenance regressions; every GitHub/model operation is an in-memory fake."""
from dataclasses import replace
import os
import subprocess
from unittest.mock import Mock, patch

from lightkeeper import __main__ as cli
from lightkeeper.commands import Command
from lightkeeper.github import GhError, GhTimeout, parse_approval_requests
from lightkeeper.journal import Journal
from lightkeeper.models import Check, Review, marker_line
from lightkeeper.reviewer import build_deploy_prompt, build_pr_prompt
from lightkeeper.workspace import escape
from tests.helpers import FakeReviewer, HEAD, PENDING_PROD, PLAN_JOB, make_pr, make_run, make_settings
from tests.test_lifecycle import APPROVE, LifecycleBase


class MaintenanceCoreTests(LifecycleBase):
    def deployment(self):
        run = make_run()
        self.gh.runs = [run]
        self.gh.pending[(run.repo, run.run_id)] = [PENDING_PROD]
        self.gh.jobs_by_attempt[(run.repo, run.run_id, run.attempt)] = [PLAN_JOB]
        return run

    def test_discovery_uses_configured_spelling_for_prs_and_deployments(self):
        pr = make_pr(requested_users=(), requested_teams=('reviewers',))
        self.gh.pr_snapshots[(pr.repo, pr.number)] = [pr]
        self.gh.search_results = [('Org/Repo', pr.number), (pr.repo, pr.number), ('other/repo', 9)]
        run = self.deployment()
        self.gh.notifications = parse_approval_requests([{
            'reason': 'approval_requested', 'subject': {'type': 'WorkflowRun'},
            'repository': {'full_name': 'Org/Repo'}, 'updated_at': '2026-12-01T00:00:00Z',
        }])
        reviewer = FakeReviewer([APPROVE, APPROVE])
        runner = self.runner(reviewer=reviewer)
        runner._tick()
        self.assertEqual(len(self.gh.writes), 2)
        self.assertEqual(reviewer.calls, 2)
        self.assertIn((pr.repo, pr.number), runner._searched)
        self.assertNotIn(('Org/Repo', pr.number), runner._searched)
        self.assertTrue(all(rec['key'][0] == pr.repo for rec in self.records()))
        self.assertIn((run.repo, run.run_id), runner.seen_runs)

    def test_direct_processing_maps_case_and_prefers_exact_configured_name(self):
        settings = make_settings(repos=['org/repo', 'Org/Repo'])
        reviewer = FakeReviewer([APPROVE, APPROVE])
        runner = self.runner(settings, reviewer)
        self.gh.pr_snapshots[('org/repo', 7)] = [make_pr()]
        self.gh.pr_snapshots[('Org/Repo', 7)] = [make_pr(repo='Org/Repo')]
        self.assertEqual(runner.process_pr('ORG/REPO', 7), 'applied')
        self.assertEqual(runner.process_pr('Org/Repo', 7), 'applied')
        self.assertEqual([write[1] for write in self.gh.writes], ['org/repo', 'Org/Repo'])
        runner.settings = replace(settings, repos={'org/repo': replace(settings.repo('org/repo'), enabled=False)})
        self.assertFalse(runner._in_scope('Org/Repo'))

    def test_journal_key_under_another_spelling_stays_out_of_scope(self):
        pr = make_pr(repo='Org/Repo')
        self.gh.pr_snapshots[('Org/Repo', 7)] = [pr]
        runner = self.runner(reviewer=FakeReviewer([]))      # settings say org/repo
        self.journal.append(kind='pr', key=('Org/Repo', 7, pr.head_sha), event='unknown', mode='live',
                            policy='p', action='approve', fingerprint=pr.fingerprint)
        runner._tick()                                       # must not raise: only GitHub's answers are mapped
        self.assertEqual(self.gh.writes, [])

    def test_direct_deployment_uses_configured_spelling(self):
        run = self.deployment()
        runner = self.runner(reviewer=FakeReviewer([APPROVE]))
        self.assertEqual(runner.process_run('Org/Repo', run.run_id), 'applied')
        self.assertTrue(all(rec['key'][0] == run.repo for rec in self.records()))

    def test_prewrite_read_failures_defer_and_reuse_assessment_after_replay(self):
        for kind in ('pr', 'deployment'):
            for failure in (GhError(['api'], 1, 'HTTP 404'), GhError(['api'], 1, 'HTTP 500'),
                            GhError(['api'], 1, 'HTTP 429'), GhTimeout(['api'], 30)):
                with self.subTest(kind=kind, failure=failure):
                    # A separate journal prevents one case's applied approval settling the next.
                    self.journal = Journal(self.journal.path.with_name(f'{kind}-{type(failure).__name__}-{getattr(failure, "status", 0)}.jsonl'))
                    reviewer = FakeReviewer([APPROVE])
                    runner = self.runner(reviewer=reviewer)
                    if kind == 'pr':
                        obj = make_pr()
                        key = (obj.repo, obj.number, HEAD)
                        fetch = 'pull_request'
                        def process():
                            return runner.process_pr(obj.repo, obj.number)
                    else:
                        obj = self.deployment()
                        key = (obj.repo, obj.run_id, obj.attempt, PENDING_PROD.env_id)
                        fetch = 'run_by_id'
                        def process():
                            return runner.process_run(obj.repo, obj.run_id)
                    self.gh.writes.clear()
                    with patch.object(self.gh, fetch, side_effect=[obj, failure, obj, obj]):
                        counts = []
                        self.assertEqual(runner._guard((kind, key[0], key[1]), process, counts.append), 'error')
                        self.assertEqual(self.events()[-1][0], 'defer')
                        self.assertFalse(any(event in ('error', 'unknown') for event, _ in self.events()))
                        self.assertEqual(self.gh.writes, [])
                        self.assertEqual(counts, ['error'])
                        if isinstance(failure, GhError) and failure.no_access:
                            self.assertEqual(runner._no_access[(kind, key[0], key[1])], 1)
                        replay = Journal(self.journal.path)
                        replay.replay(read_only=True)
                        runner.journal = replay
                        self.assertEqual(process(), 'applied')
                    self.assertEqual(reviewer.calls, 1)
                    self.assertEqual(len(self.gh.writes), 1)

    def test_pending_environment_read_failure_keeps_deployment_assessment(self):
        run = self.deployment()
        reviewer = FakeReviewer([APPROVE])
        runner = self.runner(reviewer=reviewer)
        with patch.object(self.gh, 'pending_deployments', side_effect=[
                [PENDING_PROD], GhError(['api'], 1, 'HTTP 404'), [PENDING_PROD], [PENDING_PROD]]):
            with self.assertRaises(GhError):
                runner.process_run(run.repo, run.run_id)
            self.assertEqual(self.events()[-1][0], 'defer')
            self.assertEqual(runner.process_run(run.repo, run.run_id), 'applied')
        self.assertEqual(reviewer.calls, 1)

    def test_repeated_prewrite_read_failures_reach_quarantine_without_another_model_call(self):
        pr = make_pr()
        reviewer = FakeReviewer([APPROVE])
        runner = self.runner(reviewer=reviewer)
        failure = GhError(['api'], 1, 'HTTP 404')
        with patch.object(self.gh, 'pull_request', side_effect=[pr, failure] * cli.QUARANTINE_AFTER):
            for attempt in range(cli.QUARANTINE_AFTER):
                outcome = runner._guard(('pr', pr.repo, pr.number),
                                        lambda: runner.process_pr(pr.repo, pr.number), lambda _: None)
                self.assertEqual(outcome, 'quarantined' if attempt + 1 == cli.QUARANTINE_AFTER else 'error')
        self.assertEqual(reviewer.calls, 1)
        self.assertEqual(self.gh.writes, [])
        self.assertFalse(any(event in ('error', 'unknown') for event, _ in self.events()))

    def test_quarantine_requires_consecutive_no_access_answers(self):
        for failure in (GhTimeout(['api'], 30), GhError(['api'], 1, 'HTTP 500'),
                        GhError(['api'], 1, 'HTTP 403 rate limit'), ValueError('bad response')):
            with self.subTest(failure=failure):
                runner = self.runner()
                item = ('pr', 'org/repo', 7)
                no_access = Mock(side_effect=GhError(['api'], 1, 'HTTP 404'))
                for _ in range(cli.QUARANTINE_AFTER - 1):
                    runner._guard(item, no_access, lambda _: None)
                runner._guard(item, Mock(side_effect=failure), lambda _: None)
                self.assertNotIn(item, runner._no_access)
                for _ in range(cli.QUARANTINE_AFTER - 1):
                    self.assertEqual(runner._guard(item, no_access, lambda _: None), 'error')
                self.assertEqual(runner._guard(item, no_access, lambda _: None), 'quarantined')

    def test_successful_repo_check_clears_all_its_no_access_streaks(self):
        runner = self.runner()
        items = [('pr', 'org/repo', 7), ('deployment', 'org/repo', 100), ('pr', 'org/private', 8)]
        runner._no_access = dict.fromkeys(items, 2)
        runner.quarantined.add(items[0])
        self.gh.json = Mock(return_value={'archived': False, 'default_branch': 'main'})
        runner.commands.put(Command('access', 'check_repo', ('org/repo',)))
        runner.drain_commands()
        self.assertEqual(runner._no_access, {items[2]: 2})
        self.assertFalse(runner.quarantined)

    def test_reconciled_comment_preserves_unknown_policy_and_mode(self):
        pr = make_pr(reviews=(Review('me', 'COMMENTED', HEAD, marker_line('opus', 'abcdef', HEAD)),))
        self.gh.pr_snapshots[(pr.repo, pr.number)] = [pr]
        runner = self.runner(make_settings(rules='New rules', mode='dry-run'))
        key = (pr.repo, pr.number, HEAD)
        self.journal.append(kind='pr', key=key, event='unknown', mode='live', policy='old-policy',
                            action='comment', fingerprint=pr.fingerprint)
        runner._journal('pr', key, 'seen', title=pr.title)
        components = self.journal.components[pr.repo]
        self.assertEqual(runner.reconcile_unknown(), 1)
        record = self.records()[-1]
        self.assertEqual((record['event'], record['policy'], record['mode']), ('applied', 'old-policy', 'live'))
        replay = Journal(self.journal.path)
        replay.replay(read_only=True)
        for journal in (self.journal, replay):
            self.assertEqual(journal.components[pr.repo], components)
            self.assertTrue(journal.is_final(key, 'old-policy', 'live', pr.fingerprint))
            self.assertFalse(journal.is_final(key, runner.settings.judgement(pr.repo).hash, 'dry-run', pr.fingerprint))

    def test_notification_passes_raw_text_only_in_child_environment(self):
        title = '-title "quoted" café'
        text = '-message "quoted"\n雪' + 'x' * 300
        with patch('sys.platform', 'darwin'), patch.object(cli.subprocess, 'run',
                return_value=subprocess.CompletedProcess([], 0, '', '')) as child:
            cli.macos_notify(title, text)
            first = child.call_args
            cli.macos_notify('Another title', 'Another message')
            self.assertEqual(first.args[0], child.call_args.args[0])
        args, kwargs = first.args[0], first.kwargs
        self.assertNotIn(title, args)
        self.assertNotIn(text[:240], args)
        self.assertEqual(kwargs['env']['LIGHTKEEPER_NOTIFY_TITLE'], title)
        self.assertEqual(kwargs['env']['LIGHTKEEPER_NOTIFY_TEXT'], text[:240])
        self.assertNotIn('LIGHTKEEPER_NOTIFY_TEXT', os.environ)
        self.assertIn('objectForKey:"LIGHTKEEPER_NOTIFY_TEXT"', ' '.join(args))
        self.assertIn('objectForKey:"LIGHTKEEPER_NOTIFY_TITLE"', ' '.join(args))

    def test_prompt_metadata_cannot_start_new_sections(self):
        name = 'tests\n# Injected name\r\nnext'
        url = 'https://example.invalid/\n# Injected URL'
        check = Check(name, 'completed', 'failure', details_url=url)
        prompt = build_pr_prompt(make_pr(checks=(check,)), [(check, 'failed log')])
        self.assertNotIn('\n# Injected', prompt)
        self.assertEqual(prompt.count(escape(name)), 2)
        self.assertEqual(prompt.count(escape(url)), 2)
        environment = 'prod\n# Injected environment'
        job = replace(PLAN_JOB, name=name)
        prompt = build_deploy_prompt(make_run(), environment, [job], {job.job_id: 'job log'})
        self.assertNotIn('\n# Injected', prompt)
        self.assertEqual(prompt.count(escape(name)), 2)
        self.assertIn(escape(environment), prompt)

    def test_paused_deployment_skips_material_but_applies_stored_assessment(self):
        run = self.deployment()
        reviewer = FakeReviewer([APPROVE])
        runner = self.runner(reviewer=reviewer)
        # The comparison head remains part of finality; only downloading patches is expensive material.
        self.gh.previous_success = Mock(return_value=make_run(run_id=99, head_sha='a' * 40))
        self.gh.compare = Mock(return_value=[])
        self.gh.job_log = Mock(return_value='log')
        self.gh.file_at = Mock(return_value='workflow')
        runner.reviewer_paused_until = self.now + 600
        self.assertEqual(runner.process_run(run.repo, run.run_id), 'defer')
        for fetch in (self.gh.compare, self.gh.job_log, self.gh.file_at):
            fetch.assert_not_called()
        self.assertEqual(reviewer.calls, 0)
        runner.reviewer_paused_until = 0
        with patch.object(runner, '_write_gate', return_value={'defer': 'identity unavailable'}):
            self.assertEqual(runner.process_run(run.repo, run.run_id), 'defer')
        runner.reviewer_paused_until = self.now + 600
        for fetch in (self.gh.compare, self.gh.job_log, self.gh.file_at):
            fetch.reset_mock()
        self.assertEqual(runner.process_run(run.repo, run.run_id), 'applied')
        self.assertEqual(runner.process_run(run.repo, run.run_id), 'final')
        for fetch in (self.gh.compare, self.gh.job_log, self.gh.file_at):
            fetch.assert_not_called()
        self.assertEqual(reviewer.calls, 1)

    def test_wait_ending_events_clear_notification_tag_on_replay(self):
        for event in ('assessment', 'nothing', 'withheld', 'unclear', 'would_approve', 'would_comment', 'would_request_changes'):
            with self.subTest(event=event):
                journal = Journal(self.journal.path.with_name(f'{event}.jsonl'))
                key = ('org/repo', 7, HEAD)
                fields = dict(kind='pr', key=key, mode='dry-run', policy='p')
                journal.append(event='defer', reason='checks still running', **fields)
                journal.append(event='notify', tag='ci-wait', **fields)
                journal.append(event='notify', tag='block-active', **fields)
                self.assertTrue(journal.was_notified(key, 'ci-wait'))
                journal.append(event=event, **fields)
                replay = Journal(journal.path)
                replay.replay(read_only=True)
                for state in (journal, replay):
                    self.assertFalse(state.was_notified(key, 'ci-wait'))
                    self.assertTrue(state.was_notified(key, 'block-active'))
