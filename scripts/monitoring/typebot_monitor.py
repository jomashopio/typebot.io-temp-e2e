#!/usr/bin/env python3
"""Record Typebot availability and sanitized Nurix failures without sending chat turns."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-directory', type=Path, default=Path('/var/lib/typebot-monitor'))
    parser.add_argument('--log-directory', type=Path, default=Path('/var/log/typebot-monitor'))
    parser.add_argument('--report', action='store_true')
    parser.add_argument('--hours', type=int, default=24)
    arguments = parser.parse_args()
    if arguments.report:
        print(json.dumps(create_report(arguments.state_directory / 'history.sqlite3', arguments.hours), indent=2))
        return

    os.umask(0o077)
    arguments.state_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    arguments.log_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    started_at = datetime.now(timezone.utc)
    probes = [
        lambda: check_http('builder', 'https://typebot-admin.jomashop.com/api/healthz', 'POST', 'health'),
        lambda: check_http('viewer', 'https://chat.jomashop.com/api/healthz', 'GET', 'health'),
        lambda: check_http('login_page', 'https://typebot-admin.jomashop.com/signin', 'GET', 'html'),
        lambda: check_http('login_provider', 'https://typebot-admin.jomashop.com/api/auth/providers', 'GET', 'provider'),
        check_containers,
        check_disk,
        check_firewall_refresh,
        lambda: check_dependency('smtp_authentication', 'builder', SMTP_PROBE),
    ]
    with closing(sqlite3.connect(arguments.state_directory / 'history.sqlite3')) as database, database:
        initialize_database(database)
        previous_nurix_check = database.execute(
            "SELECT MAX(checked_at) FROM checks WHERE target = 'nurix_tls_connectivity'"
        ).fetchone()[0]
        if previous_nurix_check is None or (
            started_at - datetime.fromisoformat(previous_nurix_check)
        ).total_seconds() >= 300:
            probes.append(lambda: check_dependency('nurix_tls_connectivity', 'viewer', NURIX_PROBE))
        with ThreadPoolExecutor(max_workers=10) as executor:
            checks = list(executor.map(lambda probe: probe(), probes))
        checks.append(collect_nurix_errors(database, arguments.log_directory))
        store_checks(database, checks, started_at, arguments.log_directory)
        cutoff = (started_at - timedelta(days=30)).isoformat()
        database.execute('DELETE FROM checks WHERE checked_at < ?', (cutoff,))
        database.execute('DELETE FROM incidents WHERE observed_at < ?', (cutoff,))
        database.execute('DELETE FROM nurix_errors WHERE observed_at < ?', (cutoff,))
    print(json.dumps({
        'checked_at': started_at.isoformat(),
        'checks': len(checks),
        'failed': [check['target'] for check in checks if not check['ok']],
    }))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def check_http(target, url, method, expected_body):
    started_at = time.monotonic()
    try:
        request = urllib.request.Request(url, method=method, headers={'User-Agent': 'Jomashop-Typebot-Uptime/1.0'})
        with urllib.request.build_opener(NoRedirect).open(request, timeout=8) as response:
            body = response.read(65537)
            if expected_body != 'html' and len(body) > 65536:
                raise ValueError('response_too_large')
            valid = response.status == 200
            if expected_body in ('health', 'provider'):
                payload = json.loads(body)
                valid = valid and isinstance(payload, dict)
                if expected_body == 'health':
                    valid = valid and payload.get('status') == 'ok'
                else:
                    valid = valid and isinstance(payload.get('nodemailer'), dict)
            else:
                valid = valid and 'text/html' in response.headers.get('Content-Type', '') and b'<html' in body.lower()
            return {
                'target': target, 'ok': valid,
                'latency_ms': round((time.monotonic() - started_at) * 1000),
                'details': {'http_status': response.status, 'response_valid': valid},
            }
    except Exception as error:
        if isinstance(error, urllib.error.HTTPError):
            error.close()
        return {
            'target': target, 'ok': False,
            'latency_ms': round((time.monotonic() - started_at) * 1000),
            'details': {'error_type': type(error).__name__, **({'http_status': error.code} if isinstance(error, urllib.error.HTTPError) else {})},
        }


def check_containers():
    try:
        result = subprocess.run(
            ['docker', 'inspect', *['nurix-typebot-e2e-' + name + '-1' for name in ('typebot-builder', 'typebot-viewer', 'typebot-db', 'typebot-redis', 'caddy')]],
            capture_output=True, text=True, timeout=8, check=True,
        )
        containers = [{
            'name': container['Name'].lstrip('/'),
            'running': container['State']['Running'],
            'health': container['State'].get('Health', {}).get('Status'),
            'restart_count': container['RestartCount'],
        } for container in json.loads(result.stdout)]
        return {'target': 'containers', 'ok': all(
            container['running'] and container['health'] in (None, 'healthy') for container in containers
        ), 'details': {'containers': containers}}
    except Exception as error:
        return {'target': 'containers', 'ok': False, 'details': {'error_type': type(error).__name__}}


def check_disk():
    usage = shutil.disk_usage('/var/log')
    used_percent = round(100 * usage.used / usage.total, 1)
    return {'target': 'disk_space', 'ok': used_percent < 90, 'details': {
        'used_percent': used_percent, 'free_bytes': usage.free,
    }}


def check_firewall_refresh():
    try:
        result = subprocess.run(
            ['systemctl', 'is-active', 'typebot-clone-egress-refresh.timer'],
            capture_output=True, text=True, timeout=5,
        )
        return {'target': 'firewall_refresh_timer', 'ok': result.returncode == 0, 'details': {
            'active': result.returncode == 0,
        }}
    except Exception as error:
        return {'target': 'firewall_refresh_timer', 'ok': False, 'details': {'error_type': type(error).__name__}}


def check_dependency(target, container, script):
    started_at = time.monotonic()
    try:
        result = subprocess.run(
            ['docker', 'exec', 'nurix-typebot-e2e-typebot-' + container + '-1', 'node', '-e', script],
            capture_output=True, text=True, timeout=15, check=True,
        )
        details = json.loads(result.stdout)
        return {'target': target, 'ok': details['ok'] is True,
                'latency_ms': round((time.monotonic() - started_at) * 1000), 'details': details}
    except Exception as error:
        return {'target': target, 'ok': False,
                'latency_ms': round((time.monotonic() - started_at) * 1000),
                'details': {'error_type': type(error).__name__}}


def initialize_database(database):
    database.executescript('''
        CREATE TABLE IF NOT EXISTS checks (
            checked_at TEXT NOT NULL, target TEXT NOT NULL, ok INTEGER NOT NULL,
            latency_ms INTEGER, details TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS checks_timestamp ON checks(checked_at);
        CREATE INDEX IF NOT EXISTS checks_target_timestamp ON checks(target, checked_at DESC);
        CREATE TABLE IF NOT EXISTS incidents (
            observed_at TEXT NOT NULL, target TEXT NOT NULL, event TEXT NOT NULL, details TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS incidents_timestamp ON incidents(observed_at);
        CREATE TABLE IF NOT EXISTS nurix_errors (
            log_id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, failed_at TEXT NOT NULL,
            details TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS nurix_errors_timestamp ON nurix_errors(observed_at);
    ''')


NURIX_BATCH_SIZE = 500


def collect_nurix_errors(database, log_directory):
    # Reserve time for the other probes and for saving checks before systemd's 50s timeout.
    deadline = time.monotonic() + 20
    inserted = 0
    try:
        log_ids = read_nurix_rows(NURIX_ID_QUERY, deadline)
        known = {row[0] for row in database.execute('SELECT log_id FROM nurix_errors')}
        missing = [log_id for log_id in log_ids if log_id not in known]
        for offset in range(0, len(missing), NURIX_BATCH_SIZE):
            batch = missing[offset:offset + NURIX_BATCH_SIZE]
            for row in read_nurix_rows(NURIX_ERROR_QUERY, deadline, batch):
                event = normalize_nurix_error(row)
                observed_at = datetime.now(timezone.utc).isoformat()
                cursor = database.execute(
                    'INSERT OR IGNORE INTO nurix_errors(log_id, observed_at, failed_at, details) VALUES (?, ?, ?, ?)',
                    (event['log_id'], observed_at, event['failed_at'], json.dumps(event)),
                )
                if cursor.rowcount:
                    try:
                        append_log(log_directory / 'nurix-errors.jsonl', {'observed_at': observed_at, **event})
                    except OSError:
                        database.execute('DELETE FROM nurix_errors WHERE log_id = ?', (event['log_id'],))
                        raise
                    inserted += 1
        return {'target': 'nurix_error_collection', 'ok': inserted == len(missing), 'details': {
            'new_errors': inserted, 'scanned_errors': len(log_ids), 'remaining_errors': len(missing) - inserted,
        }}
    except Exception as error:
        return {'target': 'nurix_error_collection', 'ok': False, 'details': {
            'error_type': type(error).__name__, 'new_errors': inserted,
        }}


def read_nurix_rows(query, deadline, log_ids=None):
    timeout = min(12, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError
    command = [
        'docker', 'exec', '-i', 'nurix-typebot-e2e-typebot-db-1',
        'psql', '-U', 'typebot', '-d', 'typebot', '-X', '-qAt', '-v', 'ON_ERROR_STOP=1',
    ]
    if log_ids is not None:
        command.extend(['-v', 'log_ids=' + json.dumps(log_ids)])
    result = subprocess.run(
        command, input="BEGIN READ ONLY; SET LOCAL statement_timeout = '5s'; SET LOCAL TIME ZONE 'UTC';\n"
        + query + ';\nCOMMIT;\n', capture_output=True, text=True, timeout=timeout, check=True,
    )
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def normalize_nurix_error(row):
    failed_at = datetime.fromisoformat(row['failed_at'])
    if failed_at.tzinfo is None:
        failed_at = failed_at.replace(tzinfo=timezone.utc)
    identifiers = {}
    for entry in row.get('correlation') or []:
        field = {
            'Nurix Session ID': 'nurix_session_id',
            'Nurix Conversation ID': 'nurix_conversation_id',
        }.get(entry.get('name'))
        value = entry.get('value')
        if field and field not in identifiers and isinstance(value, (str, int)) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}', str(value)):
            identifiers[field] = str(value)
    description = row.get('description', '')
    classification = re.fullmatch(r'Nurix Chat request failed(?: with HTTP ([0-9]{3}))? \(([A-Z_]+)\)\.', description)
    return {
        'event': 'nurix_request_failed',
        'log_id': row['log_id'], 'failed_at': failed_at.astimezone(timezone.utc).isoformat(),
        'typebot_id': row['typebot_id'], 'result_id': row['result_id'],
        'operation': {
            'While starting a Nurix Chat session': 'start_session',
            'While sending a Nurix Chat message': 'send_message',
            'While ending a Nurix Chat session': 'end_session',
        }.get(row.get('context'), 'unknown'),
        'http_status': int(classification.group(1)) if classification and classification.group(1) else None,
        'error_code': classification.group(2) if classification else 'UNCLASSIFIED',
        'undocumented_error_response': row.get('undocumented_error_response') is True,
        **identifiers,
    }


def store_checks(database, checks, checked_at, log_directory):
    for check in checks:
        previous = database.execute(
            'SELECT ok, checked_at FROM checks WHERE target = ? ORDER BY checked_at DESC LIMIT 1', (check['target'],)
        ).fetchone()
        database.execute(
            'INSERT INTO checks(checked_at, target, ok, latency_ms, details) VALUES (?, ?, ?, ?, ?)',
            (checked_at.isoformat(), check['target'], int(check['ok']), check.get('latency_ms'), json.dumps(check['details'])),
        )
        if previous is None or bool(previous[0]) != check['ok']:
            event = 'initial_status' if previous is None else 'recovery' if check['ok'] else 'outage'
            details = {**check, 'event': event, 'checked_at': checked_at.isoformat()}
            database.execute(
                'INSERT INTO incidents(observed_at, target, event, details) VALUES (?, ?, ?, ?)',
                (checked_at.isoformat(), check['target'], event, json.dumps(details)),
            )
            append_log(log_directory / 'incidents.jsonl', details)
    append_log(log_directory / 'uptime.jsonl', {'checked_at': checked_at.isoformat(), 'checks': checks})


def append_log(path, value):
    with path.open('a', encoding='utf-8') as output:
        output.write(json.dumps(value, separators=(',', ':')) + '\n')


def create_report(path, hours):
    if hours < 1 or hours > 720:
        raise ValueError('Report hours must be between 1 and 720')
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as database:
        targets = [{
            'target': row[0], 'checks': row[1], 'failed_checks': row[2],
            'sampled_availability_percent': round(100 * (row[1] - row[2]) / row[1], 3),
            'average_latency_ms': round(row[3], 1) if row[3] is not None else None,
            'latest_check': row[4],
        } for row in database.execute('''
            SELECT target, COUNT(*), SUM(1 - ok), AVG(latency_ms), MAX(checked_at)
            FROM checks WHERE checked_at >= ? GROUP BY target ORDER BY target
        ''', (cutoff,))]
        timestamps = [datetime.fromisoformat(row[0]) for row in database.execute('''
            SELECT checked_at FROM checks WHERE target = 'viewer' AND checked_at >= ? ORDER BY checked_at
        ''', (cutoff,))]
        gaps = [{
            'after': previous.isoformat(), 'before': current.isoformat(),
            'seconds': round((current - previous).total_seconds()),
        } for previous, current in zip(timestamps, timestamps[1:]) if (current - previous).total_seconds() > 150]
        incidents = [json.loads(row[0]) for row in database.execute(
            "SELECT details FROM incidents WHERE observed_at >= ? AND event != 'initial_status' ORDER BY observed_at DESC LIMIT 50", (cutoff,)
        )]
        nurix_errors = [json.loads(row[0]) for row in database.execute(
            'SELECT details FROM nurix_errors WHERE observed_at >= ? ORDER BY failed_at DESC LIMIT 50', (cutoff,)
        )]
        return {
            'window_hours': hours, 'targets': targets, 'monitoring_gaps': gaps,
            'last_sample_age_seconds': round((datetime.now(timezone.utc) - timestamps[-1]).total_seconds()) if timestamps else None,
            'incidents': incidents, 'nurix_errors': nurix_errors,
            'note': 'Availability covers recorded samples only. Gaps and stale samples are unknown time. Nurix TLS checks do not prove chat or human escalation works.',
        }


SMTP_PROBE = r'''
const nodemailer = require('/app/node_modules/nodemailer');
const transport = nodemailer.createTransport({
  host: process.env.SMTP_HOST, port: Number(process.env.SMTP_PORT),
  secure: process.env.SMTP_SECURE === 'true', requireTLS: true,
  auth: {user: process.env.SMTP_USERNAME, pass: process.env.SMTP_PASSWORD},
  connectionTimeout: 5000, greetingTimeout: 5000, socketTimeout: 5000,
});
transport.verify().then(() => {
  console.log(JSON.stringify({ok: true, tls_and_authentication: true, email_sent: false}));
}).catch(error => {
  console.log(JSON.stringify({ok: false, code: error.code, command: error.command, response_code: error.responseCode}));
}).finally(() => transport.close());
'''

NURIX_PROBE = r'''
const tls = require('node:tls');
const socket = tls.connect({host: 'api.nuplay.live', port: 443, servername: 'api.nuplay.live', timeout: 5000});
socket.once('secureConnect', () => {
  console.log(JSON.stringify({ok: socket.authorized, tls_version: socket.getProtocol(), chat_request_sent: false}));
  socket.destroy();
});
socket.once('error', error => console.log(JSON.stringify({ok: false, code: error.code})));
socket.once('timeout', () => {console.log(JSON.stringify({ok: false, code: 'TIMEOUT'})); socket.destroy();});
'''

NURIX_LOGS = '''
FROM "Log" l
JOIN "Result" r ON r.id = l."resultId"
JOIN "Typebot" t ON t.id = r."typebotId"
WHERE l.context IN ('While starting a Nurix Chat session', 'While sending a Nurix Chat message', 'While ending a Nurix Chat session')
'''

# Reconcile the full rolling window, including late arrivals and equal timestamps.
NURIX_ID_QUERY = 'SELECT to_json(l.id) ' + NURIX_LOGS + '''
  AND l."createdAt" > NOW() - INTERVAL '7 days'
ORDER BY l."createdAt", l.id
'''

NURIX_ERROR_QUERY = '''
SELECT json_build_object(
    'log_id', l.id, 'failed_at', l."createdAt", 'typebot_id', r."typebotId",
    'result_id', l."resultId", 'context', l.context, 'description', l.description,
    'correlation', (
        SELECT json_agg(json_build_object('name', definition->>'name', 'value', history.value) ORDER BY history.index DESC)
        FROM "SetVariableHistoryItem" history
        JOIN LATERAL jsonb_array_elements(t.variables::jsonb) definition ON definition->>'id' = history."variableId"
        WHERE history."resultId" = l."resultId"
          AND definition->>'name' IN ('Nurix Session ID', 'Nurix Conversation ID')
    ),
    'undocumented_error_response', EXISTS (
        SELECT 1 FROM "SetVariableHistoryItem" history
        JOIN LATERAL jsonb_array_elements(t.variables::jsonb) definition ON definition->>'id' = history."variableId"
        WHERE history."resultId" = l."resultId" AND definition->>'name' = 'Nurix Error Detail'
          AND history.value::text LIKE '%The error response was not in the documented format.%'
    )
)
''' + NURIX_LOGS + '''
  AND l.id IN (SELECT jsonb_array_elements_text(:'log_ids'::jsonb))
ORDER BY l."createdAt", l.id
'''


if __name__ == '__main__':
    main()
