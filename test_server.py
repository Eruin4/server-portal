import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import server

OWNER = 'owner@example.com'


def fake_runner(args_map):
    def run(*args):
        for key, out in args_map.items():
            if args[:len(key)] == key:
                return subprocess.CompletedProcess(args, 0, out, '')
        return subprocess.CompletedProcess(args, 1, '', 'nope')
    return run


class Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cron = Path(self.tmp.name)
        (cron / 'output/abc123').mkdir(parents=True)
        (cron / 'output/abc123/2026-01-01.md').write_text('old')
        (cron / 'output/abc123/2026-02-01.md').write_text('newest output')
        (cron / 'jobs.json').write_text(json.dumps({'updated_at': 'x', 'jobs': [
            {'id': 'abc123', 'name': 'iCampus', 'schedule_display': '0 8 * * *', 'enabled': True, 'last_status': 'error',
             'last_error': 'E' * 1000, 'prompt': 'SECRET PROMPT'}]}))
        config = server.Config({'PORTAL_ALLOWED_LOGINS': OWNER, 'HERMES_CRON_DIR': str(cron)})
        runner = fake_runner({
            ('systemctl', '--user', 'list-timers'): json.dumps([
                {'unit': 'pelican-weekly-backup.timer', 'activates': 'pelican-weekly-backup.service', 'next': 2_000_000, 'last': 1_000_000},
                {'unit': 'ubuntu-insights-upload.timer', 'activates': 'x.service', 'next': 0, 'last': 0}]),
            ('systemctl', '--user', 'show'): 'Description=Back up Pelican\nResult=success\nExecMainStatus=0\nActiveState=inactive\n',
            ('systemctl', '--user', 'is-active', 'hermes-gateway.service'): 'active\n',
            ('systemctl', '--user', 'show', 'vtuber.service'): 'ActiveState=inactive\nSubState=dead\nUnitFileState=disabled\n',
            ('systemctl', '--user', '--no-block'): '',
            ('crontab', '-l'): '# comment\nMAILTO=""\n43 3 * * 0 /x/cleanup.sh --all\n@reboot /x/boot.sh\n',
        })
        self.calls = []
        inner = runner
        def runner(*args):
            self.calls.append(args)
            return inner(*args)
        self.app = server.App(config, probe=lambda h, p: p in (8899, 53), runner=runner,
                              http=lambda url: url.endswith('/up'), disk=lambda p: type('U', (), {'free': 10 * 1024 ** 3}))

    def tearDown(self):
        self.tmp.cleanup()

    def get(self, path, login=OWNER, method='GET'):
        status, _, data = self.app.dispatch(method, path, {'Tailscale-User-Login': login})
        return status, (json.loads(data) if data[:1] == b'{' else data)

    def post(self, path, payload, **extra):
        headers = {'Tailscale-User-Login': OWNER, 'X-Control': '1', 'Content-Type': 'application/json',
                   'Sec-Fetch-Site': 'same-origin'} | extra
        status, _, data = self.app.dispatch('POST', path, {k: v for k, v in headers.items() if v is not None},
                                            json.dumps(payload).encode())
        return status, json.loads(data)

    def test_units_list(self):
        units = {u['id']: u for u in self.get('/api/units')[1]['units']}
        self.assertEqual(units['vtuber']['active'], 'inactive')
        self.assertEqual(units['kingogpt']['actions'], ['restart'])

    def test_unit_actions(self):
        self.assertEqual(self.post('/api/units/vtuber', {'action': 'start'})[0], 202)
        self.assertIn(('systemctl', '--user', '--no-block', 'start', 'vtuber.service'), self.calls)
        # Hermes depends on these: no stop.
        self.assertEqual(self.post('/api/units/kingogpt', {'action': 'stop'})[0], 400)
        self.assertEqual(self.post('/api/units/voice', {'action': 'restart'})[0], 202)
        self.assertEqual(self.post('/api/units/hermes', {'action': 'restart'})[0], 404)
        self.assertEqual(self.post('/api/units/vtuber', {'action': 'start', 'x': 1})[0], 400)

    def test_unit_csrf(self):
        self.assertEqual(self.post('/api/units/vtuber', {'action': 'stop'}, **{'X-Control': None})[0], 403)
        self.assertEqual(self.post('/api/units/vtuber', {'action': 'stop'}, **{'Content-Type': 'text/plain'})[0], 403)
        self.assertEqual(self.post('/api/units/vtuber', {'action': 'stop'}, **{'Sec-Fetch-Site': 'cross-site'})[0], 403)
        status, _, _ = self.app.dispatch('POST', '/api/units/vtuber', {'X-Control': '1'}, b'{}')
        self.assertEqual(status, 403)   # no tailnet identity
        self.assertFalse([c for c in self.calls if '--no-block' in c])

    def test_identity_required(self):
        self.assertEqual(self.get('/', login='')[0], 403)
        self.assertEqual(self.get('/', login='x@example.com')[0], 403)
        self.assertEqual(self.get('/')[0], 200)
        self.assertEqual(self.get('/api/cron', method='PUT')[0], 405)

    def test_services(self):
        d = self.get('/api/services')[1]
        up = {s['id']: s['up'] for s in d['services']}
        self.assertEqual(up, {'multiagent': True, 'vtuber': False, 'pelican': False})
        self.assertNotIn('host', d['services'][0])

    def test_health(self):
        d = self.get('/api/health')[1]
        st = {c['id']: c['status'] for c in d['checks']}
        self.assertEqual(st['hermes'], 'up')        # unit active
        self.assertEqual(st['voice'], 'down')       # systemctl fails -> down
        self.assertEqual(st['pelican'], 'up')       # http ok
        self.assertEqual(st['kingogpt'], 'down')
        self.assertEqual(st['dns'], 'up')           # tcp ok
        self.assertEqual(st['wings'], 'down')
        self.assertEqual(st['disk'], 'up')
        self.assertEqual(len(d['checks']), len(server.HEALTH) + 1)

    def test_cron_summary_hides_prompt_and_truncates(self):
        d = self.get('/api/cron')[1]
        job = d['jobs'][0]
        self.assertNotIn('prompt', job)
        self.assertLessEqual(len(job['last_error']), 401)
        self.assertEqual(job['latest_output'], '2026-02-01.md')

    def test_cron_output(self):
        self.assertEqual(self.get('/api/cron/abc123/output')[1]['text'], 'newest output')
        self.assertEqual(self.get('/api/cron/..%2f..%2fetc/output')[0], 404)
        self.assertEqual(self.get('/api/cron/ffffff/output')[0], 404)

    def test_schedules(self):
        d = self.get('/api/schedules')[1]
        self.assertEqual([t['unit'] for t in d['timers']], ['pelican-weekly-backup.timer'])
        self.assertEqual((d['timers'][0]['last'], d['timers'][0]['result']), (1.0, 'success'))
        self.assertEqual(d['crontab'], [{'schedule': '43 3 * * 0', 'command': '/x/cleanup.sh --all'},
                                        {'schedule': '@reboot', 'command': '/x/boot.sh'}])


if __name__ == '__main__':
    unittest.main()
