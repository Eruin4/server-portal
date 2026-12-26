#!/usr/bin/python3
"""eruinserver tailnet portal: landing page with port shortcuts and a Hermes cron viewer.

Loopback only; `tailscale serve` publishes it at https://eruinserver.your-tailnet.ts.net/ and the
apps themselves on their own HTTPS ports (see SERVICES). Every request needs Tailscale-User-Login.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
from threading import Lock
import re
import socket
import subprocess
import shutil
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger('eruin-portal')

# name, tailnet HTTPS port (tailscale serve), local target host, port, note
SERVICES = [
    {'id': 'multiagent', 'name': 'Agent Exchange', 'desc': 'multiagent-viz', 'port': 8444, 'host': '127.0.0.1', 'target': 8899},
    {'id': 'vtuber', 'name': 'VTuber', 'desc': 'Open-LLM-VTuber', 'port': 8443, 'host': '127.0.0.1', 'target': 12393},
    {'id': 'pelican', 'name': 'Pelican', 'desc': '게임 서버 패널', 'port': 8445, 'host': '192.168.0.3', 'target': 8090},
]
# Services that run on this machine, checked locally (same probes as minipc-ops telemetry-push, plus the
# apps it does not cover). The miniserver control page shows only miniserver's own checks.
HEALTH = [
    ('hermes', 'Hermes', 'unit', 'hermes-gateway.service'),
    ('kingogpt', 'KingoGPT', 'http', 'http://127.0.0.1:8000/health'),
    ('voice', '음성 GPU', 'unit', 'voice-gpu.service'),
    ('vtuber', 'VTuber', 'http', 'http://127.0.0.1:12393/'),
    ('multiagent', 'Agent Exchange', 'unit', 'agent-exchange.service'),
    ('pelican', 'Pelican 패널', 'http', 'http://192.168.0.3:8090/up'),
    ('wings', 'Pelican Wings', 'tcp', ('192.168.0.3', 8080)),
    ('dns', 'DNS .3 (보조)', 'tcp', ('192.168.0.3', 53)),
    ('dashboard', '서버 지표', 'http', 'http://127.0.0.1:8088/health'),
    ('minipc-tunnel', 'miniPC 터널', 'http', 'http://127.0.0.1:8091/health'),
]
MIN_ROOT_FREE = 2 * 1024 ** 3
# User units the page may control. Hermes uses KingoGPT and voice-gpu, so those only get restart.
UNITS = {
    'vtuber': {'name': 'VTuber', 'unit': 'vtuber.service', 'actions': ('start', 'stop', 'restart'),
               'note': 'KingoGPT · 음성 GPU 사용'},
    'kingogpt': {'name': 'KingoGPT', 'unit': 'kingogpt-api.service', 'actions': ('restart',),
                 'note': 'Hermes · VTuber가 사용 — 재시작만'},
    'voice': {'name': '음성 GPU', 'unit': 'voice-gpu.service', 'actions': ('restart',),
              'note': 'Hermes · VTuber가 사용 — 재시작만'},
    'claude': {'name': 'Claude Remote Control', 'unit': 'claude-remote-control.service',
               'actions': ('start', 'stop', 'restart'),
               'note': 'claude.ai/code에서 이 서버 사용 — 끄면 진행 중인 원격 세션도 끝남'},
    'codex': {'name': 'Codex Remote Control', 'unit': 'codex-remote-control.service',
              'actions': ('start', 'stop', 'restart'),
              'note': 'ChatGPT 앱의 Codex에서 이 서버 사용 · 끄면 원격 연결 종료'},
}
CODEX_CONTROL_LOCK = Lock()
MAX_BODY = 256
JOB_ID = re.compile(r'^[0-9a-f]{6,32}$')
JOB_FIELDS = ('id', 'name', 'schedule_display', 'enabled', 'state', 'last_run_at', 'last_status', 'next_run_at',
              'last_error', 'last_delivery_error', 'failure_streak', 'paused_at', 'paused_reason')
MAX_OUTPUT = 65536
# OS housekeeping timers that are not part of any project.
TIMER_NOISE = re.compile(r'^(ubuntu-insights|launchpadlib|update-notifier|snap)')


def run(*args):
    return subprocess.run(list(args), capture_output=True, text=True, timeout=10)


def user_timers(runner=run):
    """Project timers of this user's systemd manager, with the last run's result."""
    timers = json.loads(runner('systemctl', '--user', 'list-timers', '--all', '-o', 'json').stdout or '[]')
    out = []
    for t in timers:
        if TIMER_NOISE.match(t.get('unit', '')):
            continue
        service = t.get('activates') or ''
        props = {}
        for line in runner('systemctl', '--user', 'show', service, '-p', 'Description', '-p', 'Result',
                           '-p', 'ExecMainStatus', '-p', 'ActiveState').stdout.splitlines():
            key, _, value = line.partition('=')
            props[key] = value
        usec = lambda v: v / 1e6 if isinstance(v, (int, float)) and v > 0 else None
        out.append({'unit': t.get('unit'), 'service': service, 'desc': props.get('Description'),
                    'next': usec(t.get('next')), 'last': usec(t.get('last')),
                    'result': props.get('Result'), 'exit': props.get('ExecMainStatus'), 'active': props.get('ActiveState')})
    return out


def crontab(runner=run):
    lines = runner('crontab', '-l').stdout.splitlines()
    entries = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#') or re.match(r'^[A-Za-z_]+=', line):
            continue
        parts = line.split(None, 5 if not line.startswith('@') else 1)
        if line.startswith('@') and len(parts) == 2:
            entries.append({'schedule': parts[0], 'command': parts[1]})
        elif len(parts) == 6:
            entries.append({'schedule': ' '.join(parts[:5]), 'command': parts[5]})
    return entries


class Config:
    def __init__(self, env=os.environ):
        self.port = int(env.get('PORTAL_PORT', '8770'))
        self.allowed = {v.strip().lower() for v in env.get('PORTAL_ALLOWED_LOGINS', '').split(',') if v.strip()}
        self.cron_dir = Path(env.get('HERMES_CRON_DIR', Path.home() / '.hermes/cron'))


def reachable(host, port, timeout=0.8):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def http_ok(url, timeout=2):
    try:
        with urllib.request.build_opener(NoRedirect).open(url, timeout=timeout) as resp:
            return resp.status == 200
    except (OSError, ValueError, urllib.error.URLError):
        return False


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def health(probe=reachable, http=http_ok, runner=run, disk=shutil.disk_usage):
    def one(item):
        cid, label, kind, arg = item
        try:
            if kind == 'unit':
                up = runner('systemctl', '--user', 'is-active', arg).stdout.strip() in ('active', 'reloading')
            elif kind == 'http':
                up = http(arg)
            else:
                up = probe(*arg)
        except (OSError, subprocess.SubprocessError):
            up = False
        return {'id': cid, 'name': label, 'status': 'up' if up else 'down'}

    with ThreadPoolExecutor(len(HEALTH)) as pool:
        checks = list(pool.map(one, HEALTH))
    try:
        free = disk('/').free
        checks.append({'id': 'disk', 'name': '디스크', 'status': 'warn' if free < MIN_ROOT_FREE else 'up',
                       'detail': f'여유 {free / 1024 ** 3:.0f} GiB'})
    except OSError:
        checks.append({'id': 'disk', 'name': '디스크', 'status': 'unknown'})
    return {'ok': True, 'checks': checks}


def outside_remote_control(main_pid, runner=run):
    """PIDs of `claude remote-control` processes not started by the unit (e.g. one left in a terminal).

    Only one may serve ~ at a time, so the unit cannot start while such a process runs."""
    pids = []
    for line in runner('pgrep', '-u', str(os.getuid()), '-a', '-f', 'claude remote-control').stdout.splitlines():
        pid, _, cmd = line.partition(' ')
        argv = cmd.split()
        if pid.isdigit() and pid != main_pid and len(argv) >= 2 and argv[0].endswith('claude') and argv[1] == 'remote-control':
            pids.append(int(pid))
    return pids


def unit_states(runner=run):
    out = []
    for uid, u in UNITS.items():
        props = dict(line.split('=', 1) for line in runner(
            'systemctl', '--user', 'show', u['unit'], '-p', 'ActiveState,SubState,UnitFileState,MainPID').stdout.splitlines() if '=' in line)
        item = {'id': uid, 'name': u['name'], 'note': u['note'], 'actions': list(u['actions']),
                'active': props.get('ActiveState', 'unknown'), 'sub': props.get('SubState'),
                'boot': props.get('UnitFileState')}
        if uid == 'claude':
            item['outside'] = len(outside_remote_control(props.get('MainPID', '0'), runner))
        out.append(item)
    return out


def unit_action(uid, action, runner=run):
    # --no-block: voice-gpu can take minutes to become ready; the page polls the state instead.
    unit = UNITS[uid]['unit']
    if uid == 'codex':
        command = {'start': ('enable', '--now'), 'stop': ('disable', '--now'),
                   'restart': ('try-restart',)}[action]
        with CODEX_CONTROL_LOCK:
            result = runner('systemctl', '--user', '--no-block', *command, unit)
    else:
        result = runner('systemctl', '--user', '--no-block', action, unit)
    return result.returncode == 0


def services(probe=reachable):
    return [{k: s[k] for k in ('id', 'name', 'desc', 'port')} | {'up': probe(s['host'], s['target'])} for s in SERVICES]


def latest_output(cron_dir, job_id):
    folder = cron_dir / 'output' / job_id
    try:
        files = sorted((p for p in folder.iterdir() if p.is_file()), key=lambda p: p.name)
    except OSError:
        return None
    return files[-1] if files else None


def cron_jobs(cron_dir):
    data = json.loads((cron_dir / 'jobs.json').read_text())
    jobs = []
    for job in data.get('jobs', []):
        item = {k: job.get(k) for k in JOB_FIELDS}
        for key in ('last_error', 'last_delivery_error'):
            if isinstance(item[key], str) and len(item[key]) > 400:
                item[key] = item[key][:400] + '…'
        out = latest_output(cron_dir, str(job.get('id', ''))) if JOB_ID.match(str(job.get('id', ''))) else None
        item['latest_output'] = out.name if out else None
        jobs.append(item)
    return {'ok': True, 'updated_at': data.get('updated_at'), 'jobs': jobs}


def cron_output(cron_dir, job_id):
    if not JOB_ID.match(job_id):
        return None
    out = latest_output(cron_dir, job_id)
    if not out:
        return None
    data = out.read_bytes()[:MAX_OUTPUT]
    return {'ok': True, 'file': out.name, 'truncated': out.stat().st_size > MAX_OUTPUT,
            'text': data.decode('utf-8', 'replace')}


class App:
    def __init__(self, config, probe=reachable, runner=run, http=http_ok, disk=shutil.disk_usage):
        self.config, self.probe, self.runner, self.http, self.disk = config, probe, runner, http, disk
        self.page = (ROOT / 'index.html').read_bytes()

    def dispatch(self, method, path, headers, body=b''):
        def js(status, value):
            return status, 'application/json', json.dumps(value, ensure_ascii=False).encode()

        login = (headers.get('Tailscale-User-Login') or '').strip().lower()
        if not login or login not in self.config.allowed:
            return js(403, {'ok': False, 'error': 'forbidden'})
        path = path.split('?', 1)[0]
        if method == 'POST':
            return self.post(path, headers, body, login, js)
        if method != 'GET':
            return js(405, {'ok': False, 'error': 'method-not-allowed'})
        if body:
            return js(400, {'ok': False, 'error': 'unexpected-body'})
        if path in ('/', '/cron'):
            return 200, 'text/html; charset=utf-8', self.page
        if path == '/api/services':
            return js(200, {'ok': True, 'services': services(self.probe)})
        if path == '/api/health':
            return js(200, health(self.probe, self.http, self.runner, self.disk))
        if path == '/api/units':
            try:
                return js(200, {'ok': True, 'units': unit_states(self.runner)})
            except (OSError, subprocess.SubprocessError):
                return js(503, {'ok': False, 'error': 'systemd-unavailable'})
        if path == '/api/cron':
            try:
                return js(200, cron_jobs(self.config.cron_dir))
            except (OSError, ValueError):
                return js(503, {'ok': False, 'error': 'cron-unreadable'})
        if path == '/api/schedules':
            try:
                timers = user_timers(self.runner)
            except (OSError, ValueError, subprocess.SubprocessError):
                timers = None
            try:
                cron = crontab(self.runner)
            except (OSError, subprocess.SubprocessError):
                cron = None
            return js(200, {'ok': True, 'timers': timers, 'crontab': cron})
        m = re.fullmatch(r'/api/cron/([^/]+)/output', path)
        if m:
            out = cron_output(self.config.cron_dir, m[1])
            return js(200, out) if out else js(404, {'ok': False, 'error': 'no-output'})
        return js(404, {'ok': False, 'error': 'not-found'})

    def post(self, path, headers, body, login, js):
        # CSRF: custom header + JSON forces a CORS preflight, which is never granted; plus same-origin fetch metadata.
        if headers.get('X-Control') != '1' or not (headers.get('Content-Type') or '').startswith('application/json'):
            return js(403, {'ok': False, 'error': 'csrf'})
        if headers.get('Sec-Fetch-Site') not in (None, 'same-origin'):
            return js(403, {'ok': False, 'error': 'csrf'})
        m = re.fullmatch(r'/api/units/([a-z]+)', path)
        if not m or m[1] not in UNITS:
            return js(404, {'ok': False, 'error': 'not-found'})
        try:
            payload = json.loads(body)
        except ValueError:
            return js(400, {'ok': False, 'error': 'invalid-json'})
        if not isinstance(payload, dict) or set(payload) != {'action'} or payload['action'] not in UNITS[m[1]]['actions']:
            return js(400, {'ok': False, 'error': 'invalid-action'})
        LOG.info('%s %s %s', login, payload['action'], UNITS[m[1]]['unit'])
        try:
            ok = unit_action(m[1], payload['action'], self.runner)
        except (OSError, subprocess.SubprocessError):
            ok = False
        return js(202, {'ok': True}) if ok else js(502, {'ok': False, 'error': 'systemctl-failed'})


class Handler(BaseHTTPRequestHandler):
    app = None
    server_version = 'eruin-portal'
    sys_version = ''

    def _handle(self, method):
        length = self.headers.get('Content-Length', '0')
        if not length.isdigit() or int(length) > MAX_BODY:
            status, ctype, data = 413, 'application/json', b'{"ok":false,"error":"body"}'
        else:
            body = self.rfile.read(int(length)) if int(length) else b''
            try:
                status, ctype, data = self.app.dispatch(method, self.path, self.headers, body)
            except Exception:
                LOG.exception('request failed')
                status, ctype, data = 500, 'application/json', b'{"ok":false,"error":"internal"}'
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Security-Policy',
                         "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._handle('GET')

    def do_POST(self):
        self._handle('POST')

    def log_message(self, fmt, *args):
        LOG.debug(fmt, *args)


def main():
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s', stream=sys.stderr)
    config = Config()
    if not config.allowed:
        sys.exit('PORTAL_ALLOWED_LOGINS is empty; refusing to start.')
    Handler.app = App(config)
    server = ThreadingHTTPServer(('127.0.0.1', config.port), Handler)
    server.daemon_threads = True
    LOG.info('listening on 127.0.0.1:%d', config.port)
    server.serve_forever()


if __name__ == '__main__':
    main()
