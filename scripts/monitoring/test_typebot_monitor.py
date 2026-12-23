import importlib.util
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

spec = importlib.util.spec_from_file_location('typebot_monitor', Path(__file__).with_name('typebot_monitor.py'))
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.directory = Path(self.temporary_directory.name)

    def test_http_200_with_invalid_health_body_is_an_outage(self):
        response = fake_response(b'{"status":"broken"}')
        with patch.object(monitor.urllib.request, 'build_opener') as opener:
            opener.return_value.open.return_value = response
            check = monitor.check_http('viewer', 'https://example.test/health', 'GET', 'health')
        self.assertFalse(check['ok'])
        self.assertEqual(check['details']['http_status'], 200)

    def test_valid_health_response_is_healthy(self):
        with patch.object(monitor.urllib.request, 'build_opener') as opener:
            opener.return_value.open.return_value = fake_response(b'{"status":"ok"}')
            check = monitor.check_http('viewer', 'https://example.test/health', 'GET', 'health')
        self.assertTrue(check['ok'])

    def test_large_login_page_can_be_checked_without_reading_its_full_body(self):
        with patch.object(monitor.urllib.request, 'build_opener') as opener:
            opener.return_value.open.return_value = fake_response(b'<html>' + b'a' * 100000, 'text/html')
            check = monitor.check_http('login_page', 'https://example.test/signin', 'GET', 'html')
        self.assertTrue(check['ok'])

    def test_redirect_is_rejected_and_http_failure_is_recorded(self):
        self.assertIsNone(monitor.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://other.test'))
        with patch.object(monitor.urllib.request, 'build_opener') as opener:
            opener.return_value.open.side_effect = urllib.error.HTTPError('https://example.test', 502, 'Bad Gateway', {}, None)
            check = monitor.check_http('viewer', 'https://example.test/health', 'GET', 'health')
        self.assertFalse(check['ok'])
        self.assertEqual(check['details'], {'error_type': 'HTTPError', 'http_status': 502})

    def test_nurix_error_preserves_correlation_without_customer_content(self):
        event = monitor.normalize_nurix_error({
            **error_row(),
            'customer_message': 'private-chat-sentinel',
            'api_key': 'api-key-sentinel',
            'correlation': [
                {'name': 'Nurix Conversation ID', 'value': '2000002900'},
                {'name': 'Nurix Conversation ID', 'value': 'old-id'},
                {'name': 'Nurix Session ID', 'value': 'private@example.test'},
                {'name': 'Customer Message', 'value': 'private-chat-sentinel'},
            ],
        })
        self.assertEqual(event['http_status'], 500)
        self.assertEqual(event['failed_at'], '2026-11-04T13:02:24.819000+00:00')
        self.assertEqual(event['nurix_conversation_id'], '2000002900')
        self.assertTrue(event['undocumented_error_response'])
        self.assertNotIn('nurix_session_id', event)
        self.assertNotIn('private-chat-sentinel', json.dumps(event))
        self.assertNotIn('api-key-sentinel', json.dumps(event))
        self.assertNotIn('private@example.test', json.dumps(event))

    def test_large_windows_fetch_only_missing_details_and_do_not_duplicate_errors(self):
        ids = [f'log-{i}' for i in range(1000)]
        batches = []

        def respond(command, *, input, **kwargs):
            self.assertIn('BEGIN READ ONLY', input)
            if monitor.NURIX_ID_QUERY in input:
                self.assertIn("INTERVAL '7 days'", input)
                self.assertNotIn('LIMIT', input.upper())
                return query_output(ids)
            self.assertIn(":'log_ids'", input)
            batch = json.loads(command[-1].removeprefix('log_ids='))
            batches.append(batch)
            return query_output([{**error_row(), 'log_id': log_id} for log_id in batch])

        with closing(sqlite3.connect(self.directory / 'history.sqlite3')) as database, database:
            monitor.initialize_database(database)
            with patch.object(monitor.subprocess, 'run', side_effect=respond):
                first = monitor.collect_nurix_errors(database, self.directory)
                self.assertTrue(first['ok'], first)
                self.assertEqual(first['details'], {'new_errors': 1000, 'scanned_errors': 1000, 'remaining_errors': 0})
                ids[:0] = ['older-arrival', 'another-late-error']
                ids.extend(f'new-{i}' for i in range(1001))
                second = monitor.collect_nurix_errors(database, self.directory)
                third = monitor.collect_nurix_errors(database, self.directory)
            self.assertTrue(second['ok'], second)
            self.assertEqual(second['details']['new_errors'], 1003)
            self.assertTrue(third['ok'], third)
            self.assertEqual(third['details'], {'new_errors': 0, 'scanned_errors': 2003, 'remaining_errors': 0})
            self.assertEqual([len(batch) for batch in batches], [500, 500, 500, 500, 3])
            self.assertEqual(database.execute('SELECT COUNT(*) FROM nurix_errors').fetchone()[0], len(ids))
        lines = (self.directory / 'nurix-errors.jsonl').read_text().splitlines()
        self.assertCountEqual([json.loads(line)['log_id'] for line in lines], ids)

    def test_interrupted_backfill_retries_only_the_unfinished_batch(self):
        ids = ['log-1', 'log-2']
        with closing(sqlite3.connect(':memory:')) as database, database:
            monitor.initialize_database(database)
            with patch.object(monitor, 'NURIX_BATCH_SIZE', 1), patch.object(monitor.subprocess, 'run', side_effect=[
                query_output(ids), query_output([error_row()]),
                monitor.subprocess.TimeoutExpired(['psql', 'sensitive-sentinel'], 12),
                query_output(ids), query_output([{**error_row(), 'log_id': 'log-2'}]),
            ]) as run:
                first = monitor.collect_nurix_errors(database, self.directory)
                second = monitor.collect_nurix_errors(database, self.directory)
            self.assertFalse(first['ok'])
            self.assertEqual(first['details'], {'error_type': 'TimeoutExpired', 'new_errors': 1})
            self.assertTrue(second['ok'], second)
            self.assertEqual(run.call_args.args[0][-1], 'log_ids=["log-2"]')
            self.assertEqual(len((self.directory / 'nurix-errors.jsonl').read_text().splitlines()), 2)

    def test_missing_details_and_failed_writes_remain_retryable(self):
        with closing(sqlite3.connect(':memory:')) as database, database:
            monitor.initialize_database(database)
            with patch.object(monitor.subprocess, 'run', side_effect=[
                query_output(['log-1']), query_output([]),
                query_output(['log-1']), query_output([error_row()]),
                query_output(['log-1']), query_output([error_row()]),
            ]):
                incomplete = monitor.collect_nurix_errors(database, self.directory)
                self.assertFalse(incomplete['ok'])
                self.assertEqual(incomplete['details']['remaining_errors'], 1)
                with patch.object(monitor, 'append_log', side_effect=OSError('sensitive-sentinel')):
                    failed = monitor.collect_nurix_errors(database, self.directory)
                self.assertFalse(failed['ok'])
                self.assertEqual(failed['details']['error_type'], 'OSError')
                recovered = monitor.collect_nurix_errors(database, self.directory)
                self.assertTrue(recovered['ok'])
                self.assertEqual(recovered['details']['new_errors'], 1)

    def test_empty_window_needs_only_one_query(self):
        with closing(sqlite3.connect(':memory:')) as database, database:
            monitor.initialize_database(database)
            with patch.object(monitor.subprocess, 'run', return_value=query_output([])) as run:
                check = monitor.collect_nurix_errors(database, self.directory)
            self.assertTrue(check['ok'])
            self.assertEqual(check['details']['scanned_errors'], 0)
            run.assert_called_once()

    def test_expired_query_budget_stops_before_starting_another_process(self):
        with closing(sqlite3.connect(':memory:')) as database, database:
            monitor.initialize_database(database)
            with (
                patch.object(monitor.time, 'monotonic', side_effect=[0, 0, 21]),
                patch.object(monitor.subprocess, 'run', return_value=query_output(['log-1'])) as run,
            ):
                check = monitor.collect_nurix_errors(database, self.directory)
            self.assertFalse(check['ok'])
            self.assertEqual(check['details']['error_type'], 'TimeoutError')
            run.assert_called_once()

    def test_unchanged_outages_do_not_repeat_incident_events(self):
        started_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        with closing(sqlite3.connect(self.directory / 'history.sqlite3')) as database, database:
            monitor.initialize_database(database)
            for index, healthy in enumerate((True, False, False, True)):
                monitor.store_checks(database, [{'target': 'viewer', 'ok': healthy, 'latency_ms': 10, 'details': {}}], started_at + timedelta(minutes=index), self.directory)
            events = [row[0] for row in database.execute('SELECT event FROM incidents ORDER BY observed_at')]
        self.assertEqual(events, ['initial_status', 'outage', 'recovery'])

    def test_report_marks_monitoring_gaps_as_unknown(self):
        started_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        with closing(sqlite3.connect(self.directory / 'history.sqlite3')) as database, database:
            monitor.initialize_database(database)
            for minutes, healthy in ((0, True), (1, False), (6, True)):
                monitor.store_checks(database, [{'target': 'viewer', 'ok': healthy, 'latency_ms': 10, 'details': {}}], started_at + timedelta(minutes=minutes), self.directory)
        report = monitor.create_report(self.directory / 'history.sqlite3', 24)
        self.assertEqual(report['targets'][0]['sampled_availability_percent'], 66.667)
        self.assertEqual(report['monitoring_gaps'][0]['seconds'], 300)
        self.assertGreater(report['last_sample_age_seconds'], 200)
        self.assertEqual([event['event'] for event in report['incidents']], ['recovery', 'outage'])

    def test_smtp_runs_every_minute_while_nurix_keeps_its_own_interval(self):
        def healthy(target, *_):
            return {'target': target, 'ok': True, 'details': {}}

        with (
            patch('sys.argv', ['monitor', '--state-directory', str(self.directory),
                               '--log-directory', str(self.directory)]),
            patch.object(monitor, 'check_http', side_effect=healthy),
            patch.object(monitor, 'check_containers', return_value=healthy('containers')),
            patch.object(monitor, 'check_disk', return_value=healthy('disk_space')),
            patch.object(monitor, 'check_firewall_refresh', return_value=healthy('firewall_refresh_timer')),
            patch.object(monitor, 'collect_nurix_errors', return_value=healthy('nurix_error_collection')),
            patch.object(monitor, 'check_dependency', side_effect=healthy),
            patch.object(monitor, 'datetime', wraps=datetime) as clock,
            patch('builtins.print'),
        ):
            for minute in (0, 1, 5):
                clock.now.return_value = datetime(2026, 12, 14, 12, minute, tzinfo=timezone.utc)
                monitor.main()
        with closing(sqlite3.connect(self.directory / 'history.sqlite3')) as database:
            counts = dict(database.execute('SELECT target, COUNT(*) FROM checks GROUP BY target'))
        self.assertEqual(counts['smtp_authentication'], 3)
        self.assertEqual(counts['nurix_tls_connectivity'], 2)

    def test_dependency_probe_failures_are_sanitized(self):
        with patch.object(monitor.subprocess, 'run', side_effect=monitor.subprocess.CalledProcessError(1, ['node'], stderr='password-sentinel')):
            check = monitor.check_dependency('smtp_authentication', 'builder', monitor.SMTP_PROBE)
        self.assertFalse(check['ok'])
        self.assertNotIn('password-sentinel', json.dumps(check))


def fake_response(body, content_type='application/json'):
    response = MagicMock()
    response.__enter__.return_value = response
    response.status = 200
    response.headers = {'Content-Type': content_type}
    response.read.side_effect = lambda limit: body[:limit]
    return response


def query_output(rows):
    return MagicMock(stdout=''.join(json.dumps(row) + '\n' for row in rows))


def error_row():
    return {
        'log_id': 'log-1', 'failed_at': '2026-11-04T13:02:24.819Z',
        'typebot_id': 'typebot-1', 'result_id': 'result-1',
        'context': 'While sending a Nurix Chat message',
        'description': 'Nurix Chat request failed with HTTP 500 (SERVER_ERROR).',
        'undocumented_error_response': True,
        'correlation': [{'name': 'Nurix Conversation ID', 'value': '2000002900'}],
    }


if __name__ == '__main__':
    unittest.main()
