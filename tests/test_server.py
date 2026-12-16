import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('limits', Path(__file__).parents[1] / 'server.py')
limits = importlib.util.module_from_spec(spec)
spec.loader.exec_module(limits)

NOW = 1577836800

def row(provider='codex'):
    return {'provider':provider, 'usage':{'updatedAt':'2020-01-01T00:00:00Z',
        'primary':{'windowMinutes':300,'usedPercent':25,'resetsAt':'2020-01-01T05:00:00Z'},
        'secondary':{'windowMinutes':10080,'usedPercent':50,'resetsAt':'2020-01-08T00:00:00Z'},
        'identity':{'access_token':'SECRET'}, 'accountEmail':'private@example.com'},
        'credits':{'otherSecret':'SECRET'}}

class Tests(unittest.TestCase):
    def test_allowlist_and_correct_windows(self):
        data = limits.normalize(row(),'codex',NOW)
        self.assertEqual(data['windows']['fiveHour']['usedPercent'],25)
        self.assertEqual(data['windows']['weekly']['usedPercent'],50)
        self.assertNotIn('SECRET',json.dumps(data))
        self.assertNotIn('private@example.com',json.dumps(data))

    def test_unknown_window_is_unavailable(self):
        data = row()
        data['usage']['secondary']['windowMinutes']=43200
        result=limits.normalize(data,'codex',NOW)
        self.assertIsNone(result['windows']['weekly'])

    def test_bad_percentage_never_becomes_zero(self):
        for value in [None,True,'13',float('nan'),101,-1]:
            data=row();data['usage']['primary']['usedPercent']=value
            result=limits.normalize(data,'codex',NOW)
            self.assertIsNone(result['windows']['fiveHour'])

    def test_missing_reset_retains_usage(self):
        data=row();data['usage']['primary']['resetsAt']='bad'
        self.assertIsNone(limits.normalize(data,'codex',NOW)['windows']['fiveHour']['resetsAt'])

    def test_invalid_time_and_future_rejected(self):
        for value in ['2020-01-01T00:00:00','bad','2099-01-01T00:00:00Z']:
            data=row();data['usage']['updatedAt']=value
            with self.assertRaises(ValueError):limits.normalize(data,'codex',NOW)

    def test_failure_preserves_success_and_marks_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            collector=limits.Collector(Path(directory))
            self.assertEqual(collector.snapshot(NOW)['providers'][0]['status'],'unavailable')
            collector.good['codex']=limits.normalize(row(),'codex',NOW)
            self.assertEqual(collector.snapshot(NOW)['providers'][1]['status'],'fresh')
            collector.errors['codex']='auth'
            item=collector.snapshot(NOW)['providers'][1]
            self.assertEqual(item['status'],'stale')
            self.assertEqual(item['windows']['fiveHour']['usedPercent'],25)
            collector.errors.clear()
            self.assertEqual(collector.snapshot(NOW+901)['providers'][1]['status'],'stale')

    def test_reset_due_marks_recent_data_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            collector=limits.Collector(Path(directory))
            data=row()
            data['usage']['primary']['resetsAt']='2020-01-01T00:00:30Z'
            collector.good['codex']=limits.normalize(data,'codex',NOW)
            self.assertEqual(collector.snapshot(NOW+31)['providers'][1]['status'],'stale')

    def test_restart_cache_remains_valid_and_private(self):
        with tempfile.TemporaryDirectory() as directory:
            collector=limits.Collector(Path(directory))
            with patch.object(limits,'fetch',side_effect=lambda p:(limits.normalize(row(p),p,NOW),None)):
                collector.refresh()
            cache=Path(directory)/'last-good.json'
            self.assertEqual(cache.stat().st_mode & 0o777,0o600)
            self.assertNotIn('SECRET',cache.read_text())
            saved=limits.Collector(Path(directory))
            self.assertEqual(saved.snapshot(NOW)['providers'][0]['status'],'fresh')

    def test_manual_refresh_coalescing(self):
        with tempfile.TemporaryDirectory() as directory:
            collector=limits.Collector(Path(directory))
            collector.last_attempt=time.monotonic()
            self.assertFalse(collector.request_refresh())
            collector.last_attempt=0
            self.assertTrue(collector.request_refresh())
            collector.refreshing=True
            self.assertFalse(collector.request_refresh())

    def test_claude_cli_fallback_only_for_auth(self):
        from subprocess import CompletedProcess
        expired={'provider':'claude','error':{'message':'Claude OAuth token expired. SECRET'}}
        calls=[]
        def fake(args,**kwargs):
            calls.append(args)
            return CompletedProcess(args,0,json.dumps([expired if len(calls)==1 else row('claude')]),'')
        with patch.object(limits.subprocess,'run',side_effect=fake):
            data,error=limits.fetch('claude')
        self.assertIsNone(error)
        self.assertEqual(data['id'],'claude')
        self.assertEqual([c[c.index('--source')+1] for c in calls],['oauth','cli'])

    def test_go_api_and_monthly_window(self):
        data = row('opencodego')
        data['usage']['tertiary'] = {'windowMinutes': 43200, 'usedPercent': 12,
                                     'resetsAt': '2020-02-01T00:00:00Z'}
        with patch.object(limits.subprocess, 'run') as run:
            run.return_value.stdout = json.dumps([data])
            item, error = limits.fetch('opencodego')
            self.assertIsNone(error)
            args = run.call_args.args[0]
            self.assertEqual(args[args.index('--source') + 1], 'api')
            self.assertEqual(item['windows']['monthly']['usedPercent'], 12)
            self.assertNotIn('SECRET', json.dumps(item))
            run.return_value.stdout = json.dumps([{'provider': 'opencodego',
                'error': {'message': 'No OpenCode Go API key configured. SECRET'}}])
            self.assertEqual(limits.fetch('opencodego'), (None, 'auth'))
        data['usage']['tertiary']['windowMinutes'] = 300
        self.assertIsNone(limits.normalize(data, 'opencodego', NOW)['windows']['monthly'])
        data['provider'] = 'codex'
        self.assertNotIn('monthly', limits.normalize(data, 'codex', NOW)['windows'])

    def test_enabled_providers_only(self):
        for value in ('', 'codex,unknown', 'claude,claude'):
            with self.assertRaises(ValueError):
                limits.active_providers(value)
        active = limits.active_providers('codex, opencodego')
        def read(provider):
            data = row(provider)
            data['usage']['tertiary'] = {'windowMinutes': 43200, 'usedPercent': 17}
            return limits.normalize(data, provider, NOW), None
        with tempfile.TemporaryDirectory() as directory, patch.object(limits, 'PROVIDERS', active):
            state = Path(directory)
            (state / 'last-good.json').write_text(json.dumps({'claude': read('claude')[0]}))
            collector = limits.Collector(state)
            self.assertEqual(collector.good, {})
            with patch.object(limits, 'fetch', side_effect=read) as fetch:
                collector.refresh()
                self.assertCountEqual([call.args[0] for call in fetch.call_args_list], active)
            saved = limits.Collector(state).snapshot(NOW)['providers']
            self.assertEqual([item['id'] for item in saved], list(active))
            self.assertEqual(saved[1]['windows']['monthly']['usedPercent'], 17)

    def test_reset_allowlist(self):
        data = row()
        data['usage']['codexResetCredits'] = {'availableCount': 2, 'credits': [
            {'status': 'available', 'expires_at': '2020-01-08T00:00:00Z', 'id': 'SECRET', 'title': 'SECRET'},
            {'status': 'used', 'expires_at': '2020-01-09T00:00:00Z'},
            {'status': 'available', 'expires_at': 'bad'}]}
        result = limits.normalize(data, 'codex', NOW)
        self.assertEqual(result['savedResets'], {'availableCount': 2, 'expiresAt': ['2020-01-08T00:00:00Z', None]})
        self.assertNotIn('SECRET', json.dumps(result))
        data['provider'] = 'claude'
        self.assertIsNone(limits.normalize(data, 'claude', NOW)['savedResets'])

    def test_reset_count_unknown_vs_zero(self):
        self.assertIsNone(limits.saved_resets(None))
        for value in [True, -1, '2', 1.5, None, 2**53]:
            self.assertIsNone(limits.saved_resets({'availableCount': value}))
        self.assertEqual(limits.saved_resets({'availableCount': 0}), {'availableCount': 0, 'expiresAt': []})

    def test_reset_cache_allowlist(self):
        with tempfile.TemporaryDirectory() as directory:
            collector = limits.Collector(Path(directory))
            data = row()
            data['usage']['codexResetCredits'] = {'availableCount': 1, 'credits': [
                {'status': 'available', 'expires_at': '2020-01-08T00:00:00Z', 'id': 'SECRET'}]}
            with patch.object(limits, 'fetch', side_effect=lambda p: (limits.normalize({**data, 'provider': p}, p, NOW), None)):
                collector.refresh()
            saved = limits.Collector(Path(directory))
            self.assertEqual(saved.good['codex']['savedResets']['availableCount'], 1)
            self.assertNotIn('SECRET', (Path(directory)/'last-good.json').read_text())

    def test_real_data_contract(self):
        location=os.environ.get('LIVE_USAGE_JSON')
        if not location:self.skipTest('Set LIVE_USAGE_JSON for an optional private probe')
        live=Path(location)
        for data in json.loads(live.read_text()):
            self.assertFalse(data.get('error'))
            normalized=limits.normalize(data,data['provider'])
            for window in normalized['windows'].values():self.assertIsNotNone(window)
            self.assertEqual(set(normalized),{'id','lastSuccess','windows','savedResets'})

if __name__=='__main__':unittest.main()
