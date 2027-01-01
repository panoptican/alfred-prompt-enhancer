"""Offline process-level regressions; no accounts, notifications or real clipboard.

Run: python3 -m unittest discover -s tests -v
The fixture copies the shipped script, replacing only OS side effects and PATH.
"""
import os
import plistlib
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='prompt-enhancer-test-')
        self.addCleanup(self.cleanup_fixture)
        self.gates = []
        self.root = Path(self.tmp.name)
        self.wf = self.root / 'workflow'
        shutil.copytree(ROOT / 'workflow', self.wf)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.cache = self.root / 'cache'
        self.clip = self.root / 'clipboard'
        self.events = self.root / 'events'
        self.write_bin('osascript', '''#!/usr/bin/python3
import os,sys
with open(os.environ['EVENTS'], 'a') as f: f.write('|'.join(sys.argv[1:])+'\\n')
''')
        self.write_bin('afplay', '#!/bin/sh\nexit 0\n')
        self.write_bin('sleep', '#!/bin/sh\nprintf "%s\\n" "$1" >> "$DELAYS"\n')
        self.write_bin('pbcopy', '''#!/usr/bin/python3
import os,sys
if os.environ.get('COPY_FAIL'): sys.exit(1)
open(os.environ['CLIP'], 'w').write(sys.stdin.read())
''')
        self.cli = self.write_bin('model', '''#!/usr/bin/python3
import os,sys,time,pathlib
if sys.argv[1] == 'auth':
 print('{"loggedIn": false}' if os.environ.get('AUTH_FALSE') else '{"loggedIn": true}')
 sys.exit(1 if os.environ.get('AUTH_FALSE') else 0)
if sys.argv[1] == 'login': sys.exit(0)
pathlib.Path('argv').write_text('\\n'.join(sys.argv[1:]))
pathlib.Path('auto-memory-off').write_text(os.environ.get('CLAUDE_CODE_DISABLE_AUTO_MEMORY', ''))
pathlib.Path('claude-md-off').write_text(os.environ.get('CLAUDE_CODE_DISABLE_CLAUDE_MDS', ''))
sys.stdin.read()
count=pathlib.Path('attempts')
n=int(count.read_text())+1 if count.exists() else 1
count.write_text(str(n))
if os.environ.get('GATE'):
 gate=pathlib.Path(os.environ['GATE'])
 gate.with_suffix('.ready').touch()
 while not gate.exists(): time.sleep(.01)
behavior=os.environ.get('BEHAVIOR','ok')
if behavior == 'hang':
 # A hung CLI with a child, like Node workers; both must die on timeout.
 import signal,subprocess
 if os.environ.get('IGNORE_TERM'): signal.signal(signal.SIGTERM, signal.SIG_IGN)
 child=subprocess.Popen([sys.executable,'-c','import os,signal,time\\nif os.environ.get("IGNORE_TERM"): signal.signal(signal.SIGTERM, signal.SIG_IGN)\\ntime.sleep(600)'])
 pathlib.Path('hung.pids').write_text(f'{os.getpid()} {child.pid}')
 time.sleep(600)
if behavior in ('busy','busy-zero') and n < int(os.environ.get('SUCCEED_AT','3')):
 print('API Error: 529 overloaded')
 sys.exit(0 if behavior == 'busy-zero' else 1)
if behavior == 'failed':
 print('partial text'); sys.exit(1)
if behavior == 'unavailable':
 # Claude Code explains on stdout; Codex in an ERROR: line among progress lines.
 sys.stderr.write('warning: unknown model\\nERROR: The model is not supported.\\nhook: Stop Completed\\n')
 if '--output-last-message' not in sys.argv: print("There's an issue with the selected model.")
 sys.exit(1)
text={'blank':'   \\n\\t', 'empty':'', 'quoted':'Explain the string API Error: in this log.'}.get(behavior,os.environ.get('RESULT','rewritten prompt'))
if '--output-last-message' in sys.argv:
 sys.stderr.write('tokens used\\n3,121\\n')
 pathlib.Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text(text)
else: print(text,end='')
''')
        script = self.wf / 'enhance.zsh'
        source = script.read_text().replace('/usr/bin/osascript', str(self.bin / 'osascript')).replace('/usr/bin/afplay', str(self.bin / 'afplay'))
        source = source.replace('script_path=', f'export PATH="{self.bin}:$PATH"\n\nscript_path=', 1)
        script.write_text(source)
        self.env = dict(os.environ, CLAUDE_BIN=str(self.cli), CODEX_BIN=str(self.cli),
                        ENHANCER_MODE='sonnet-5-6', alfred_workflow_cache=str(self.cache),
                        CLIP=str(self.clip), EVENTS=str(self.events), DELAYS=str(self.root/'delays'))

    def cleanup_fixture(self):
        # Final notification precedes the EXIT trap. Wait for terminal bookkeeping
        # and its lock release before removing files under detached workers.
        for gate in self.gates:
            gate.touch()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            jobs = list(self.cache.glob('job-*/request.md'))
            if all((p.parent/'completed').exists() for p in jobs): break
            time.sleep(.02)
        if (self.cache/'.lock').exists():
            subprocess.run(['/bin/zsh', '-c',
                'zmodload zsh/system; zsystem flock -t 10 -f fd "$1"',
                'fixture-cleanup', str(self.cache/'.lock')], check=True, timeout=12)
        self.tmp.cleanup()

    def write_bin(self, name, source):
        path = self.bin / name
        path.write_text(source)
        path.chmod(0o755)
        return path

    def wait(self, predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if predicate(): return
            time.sleep(.02)
        self.fail('Timed out waiting for worker')

    def launch(self, text='selected text', **env):
        if 'GATE' in env: self.gates.append(Path(env['GATE']))
        return subprocess.run(['/bin/zsh', str(self.wf/'enhance.zsh'), text], cwd=self.root,
                              env=dict(self.env, **env), input='', text=True, capture_output=True, timeout=8)

    def finished(self):
        self.wait(lambda: self.events.exists() and any(x in self.events.read_text() for x in
                   ('|Prompt enhanced\n', '|Prompt enhancement failed\n', '|Prompt enhancement superseded\n')))

    def action_names(self):
        """Mode -> the name of the Universal Action that sets it, without "PE: "."""
        data = plistlib.loads((ROOT/'workflow'/'info.plist').read_bytes())
        objects = {o['uid']: o for o in data['objects']}
        names = {}
        for o in data['objects']:
            if o['type'] != 'alfred.workflow.trigger.universalaction': continue
            for link in data['connections'].get(o['uid'], []):
                mode = objects[link['destinationuid']]['config'].get('variables', {}).get('ENHANCER_MODE')
                if mode: names[mode] = o['config']['name'].removeprefix('PE: ')
        return names

    def test_all_modes(self):
        names = self.action_names()
        for mode in ('opus-5-6','sonnet-5-6','haiku-5-5','fable-5-2','gpt-6.2-sol','gpt-6-luna','gpt-6.3-astra'):
            with self.subTest(mode=mode):
                self.events.unlink(missing_ok=True)
                self.assertEqual(self.launch(ENHANCER_MODE=mode).returncode, 0)
                self.finished()
                self.assertEqual(self.clip.read_text(), 'rewritten prompt')
                # Notifications name the model as the action the user picked did.
                self.assertIn(f'words for {names[mode]} are on your clipboard', self.events.read_text())

    def test_upgraded_modes_use_new_model_and_ignore_old_template_override(self):
        custom = self.root/'templates'
        custom.mkdir()
        # Old mode, new mode, its model ID, the action's name, the template's name for it.
        upgrades = (
            ('opus-5-5', 'opus-5-6', 'claude-opus-5-6', 'Claude Opus 5.6', 'Claude Opus 5.6'),
            ('sonnet-5-5', 'sonnet-5-6', 'claude-sonnet-5-6', 'Claude Sonnet 5.6', 'Claude Sonnet 5.6'),
            ('gpt-6.1-sol', 'gpt-6.2-sol', 'gpt-6.2-sol', 'GPT 6.2 Sol', 'GPT-6.2 Sol'),
            ('gpt-6-astra', 'gpt-6.3-astra', 'gpt-6.3-astra', 'GPT 6.3 Astra', 'GPT-6.3 Astra'),
        )
        names = self.action_names()
        for old, mode, model, action, heading in upgrades:
            with self.subTest(mode=mode):
                self.assertNotIn(old, names)
                self.assertEqual(names[mode], action)
                (custom/f'{old}.md').write_text('Old override')
                self.events.unlink(missing_ok=True)
                before = set(self.cache.glob('job-*'))
                self.assertEqual(self.launch(ENHANCER_MODE=mode, templates_dir=str(custom)).returncode, 0)
                self.finished()
                job, = set(self.cache.glob('job-*')) - before
                args = (job/'argv').read_text().splitlines()
                self.assertEqual(args[args.index('--model') + 1], model)
                request = (job/'request.md').read_text()
                self.assertIn(heading, request)
                self.assertNotIn('Old override', request)

    def claude_args(self):
        self.launch()
        self.finished()
        return next(self.cache.glob('job-*/argv')).read_text().split('\n')

    def test_claude_saves_no_session(self):
        self.assertIn('--no-session-persistence', self.claude_args())

    def test_claude_leaves_no_project_folder(self):
        self.env.pop('CLAUDE_CODE_DISABLE_AUTO_MEMORY', None)
        self.launch()
        self.finished()
        self.assertEqual(next(self.cache.glob('job-*/auto-memory-off')).read_text(), '1')

    def test_claude_ignores_the_users_claude_md(self):
        self.env.pop('CLAUDE_CODE_DISABLE_CLAUDE_MDS', None)
        self.launch()
        self.finished()
        self.assertEqual(next(self.cache.glob('job-*/claude-md-off')).read_text(), '1')

    def test_codex_runs_without_hooks_memories_plugins_or_apps(self):
        self.launch(ENHANCER_MODE='gpt-6-luna')
        self.finished()
        args = next(self.cache.glob('job-*/argv')).read_text().split('\n')
        for feature in ('hooks', 'memories', 'plugins', 'apps'):
            self.assertIn(f'features.{feature}=false', args)

    def test_claude_runs_without_tools_mcp_or_skills(self):
        args = self.claude_args()
        self.assertEqual(args[args.index('--tools') + 1], '')
        self.assertIn('--strict-mcp-config', args)
        self.assertIn('--disable-slash-commands', args)

    def test_success_counts_bracketed_gaps(self):
        prompt = ('Fix [which page?] but keep `items[0]` and read [the docs](https://x.y).\n'
                  '```\nlet pair = [first, second]\n```\n[paste the log here]\n')
        for result, note in ((prompt, ' Fill in 2 bracketed gaps.'),
                             ('Fix [which page?] today.', ' Fill in 1 bracketed gap.'),
                             ('Nothing to fill in: [x] and arr[1].', '')):
            with self.subTest(result=result):
                self.events.unlink(missing_ok=True)
                self.launch(RESULT=result)
                self.finished()
                self.assertIn(f'are on your clipboard.{note}\n', self.events.read_text())

    def test_busy_retry(self):
        self.launch(BEHAVIOR='busy')
        self.finished()
        self.assertTrue(self.clip.exists())
        self.assertEqual((self.root/'delays').read_text().split(), ['10','20'])

    def test_zero_status_busy_retry(self):
        self.launch(BEHAVIOR='busy-zero')
        self.finished()
        self.assertTrue(self.clip.exists())

    def test_retry_exhausted(self):
        self.launch(BEHAVIOR='busy', SUCCEED_AT='9')
        self.finished()
        self.assertFalse(self.clip.exists())
        self.assertEqual(next(self.cache.glob('job-*/attempts')).read_text(), '3')

    def test_failed_partial_is_not_copied(self):
        self.launch(BEHAVIOR='failed')
        self.finished()
        self.assertFalse(self.clip.exists())

    def test_failure_shows_the_cli_reason(self):
        for mode, name, reason in (('sonnet-5-6', 'Claude Sonnet 5.6', "There's an issue with the selected model."),
                                   ('gpt-6.2-sol', 'GPT 6.2 Sol', 'The model is not supported.')):
            with self.subTest(mode=mode):
                self.events.unlink(missing_ok=True)
                self.launch(ENHANCER_MODE=mode, BEHAVIOR='unavailable')
                self.finished()
                self.assertIn(f'\n{name}: {reason}\n', self.events.read_text())

    def test_blank_is_not_copied(self):
        self.launch(BEHAVIOR='blank')
        self.finished()
        self.assertFalse(self.clip.exists())

    def test_quoted_error_is_valid_output(self):
        self.launch(BEHAVIOR='quoted')
        self.finished()
        self.assertTrue(self.clip.exists())

    def test_auth_failure_rejected(self):
        result = self.launch(AUTH_FALSE='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(list(self.cache.glob('job-*')))

    def test_internal_flag_as_selected_text(self):
        self.assertEqual(self.launch('--run').returncode, 0)
        self.finished()
        self.assertTrue(self.clip.exists())

    def test_copy_failure_notifies(self):
        self.launch(COPY_FAIL='1')
        self.finished()
        self.assertIn('Prompt enhancement failed', self.events.read_text())

    def test_relative_cache(self):
        self.launch(alfred_workflow_cache='cache')
        self.finished()
        self.assertTrue(self.clip.exists())

    def test_running_jobs_survive_retention(self):
        gate = self.root/'active'
        self.launch(GATE=str(gate))
        self.wait(lambda: gate.with_suffix('.ready').exists())
        active = next(self.cache.glob('job-*'))
        hour_ago = time.time() - 3600
        os.utime(active, (hour_ago, hour_ago))
        for n in range(20):
            job = self.cache / f'job-20000102-{n}'
            job.mkdir()
            (job/'completed').touch()
        self.launch()
        self.finished()
        survived = active.exists()
        gate.touch()
        self.assertTrue(survived, 'cleanup deleted an active job')
        # The worker writes its marker, then prunes under the same lock, so
        # wait for both instead of counting in between.
        self.wait(lambda: (active/'completed').exists() and
                  len(list(self.cache.glob('job-*/completed'))) <= 20)

    def assert_dead(self, pids):
        def gone(pid):
            try: os.kill(pid, 0)
            except ProcessLookupError: return True
            return False
        self.wait(lambda: all(gone(pid) for pid in pids))

    def test_hung_cli_is_killed(self):
        for mode, name in (('sonnet-5-6', 'Claude Sonnet 5.6'), ('gpt-6.2-sol', 'GPT 6.2 Sol')):
            with self.subTest(mode=mode):
                self.events.unlink(missing_ok=True)
                self.launch(ENHANCER_MODE=mode, BEHAVIOR='hang', ENHANCER_TIMEOUT='1')
                self.finished()
                events = self.events.read_text()
                self.assertIn(f"{name} didn't respond within 1 second", events)
                self.assertFalse(self.clip.exists())
                job = max(self.cache.glob('job-*/hung.pids')).parent
                self.wait(lambda: (job/'completed').exists())
                self.assertEqual((job/'completed').read_text().strip(), 'failed')
                self.assertEqual((job/'attempts').read_text(), '1', 'a timeout is not retried')
                self.assert_dead(int(pid) for pid in (job/'hung.pids').read_text().split())
                for old in self.cache.glob('job-*'): shutil.rmtree(old)

    def test_cli_ignoring_term_is_killed(self):
        self.launch(BEHAVIOR='hang', IGNORE_TERM='1', ENHANCER_TIMEOUT='1')
        self.finished()
        self.assertIn("Claude Sonnet 5.6 didn't respond", self.events.read_text())
        job = next(self.cache.glob('job-*'))
        self.assert_dead([int(pid) for pid in (job/'hung.pids').read_text().split()])

    def test_stale_unfinished_jobs_are_pruned(self):
        stale = self.cache/'job-20000101-000000-stale'
        fresh = self.cache/'job-20000101-000000-fresh'
        for job in (stale, fresh):
            job.mkdir(parents=True)
            (job/'selected.txt').write_text('private text')
        two_days_ago = time.time() - 2*86400
        os.utime(stale, (two_days_ago, two_days_ago))
        self.launch()
        self.finished()
        self.wait(lambda: len(list(self.cache.glob('job-*/completed'))) == 1)
        self.assertFalse(stale.exists(), 'an abandoned job was kept')
        self.assertTrue(fresh.exists(), 'a job that may still be running was deleted')

    def test_latest_accepted_job_owns_clipboard(self):
        older, newer = self.root/'older', self.root/'newer'
        self.launch(GATE=str(older), RESULT='older')
        self.wait(lambda: older.with_suffix('.ready').exists())
        self.launch(GATE=str(newer), RESULT='newer')
        self.wait(lambda: newer.with_suffix('.ready').exists())
        newer.touch()
        self.wait(lambda: self.clip.exists())
        older.touch()
        self.wait(lambda: len(list(self.cache.glob('job-*/output.txt'))) == 2 and
                  all(p.stat().st_size for p in self.cache.glob('job-*/output.txt')))
        self.wait(lambda: len(list(self.cache.glob('job-*/completed'))) == 2)
        self.assertEqual(self.clip.read_text(),'newer')

    def test_newer_failure_still_supersedes_older(self):
        gate = self.root/'older'
        self.launch(GATE=str(gate), RESULT='older')
        self.wait(lambda: gate.with_suffix('.ready').exists())
        self.launch(BEHAVIOR='failed')
        self.finished()
        gate.touch()
        self.wait(lambda: len(list(self.cache.glob('job-*/completed'))) == 2)
        self.assertFalse(self.clip.exists())

    def test_simultaneous_registration(self):
        gate = self.root/'batch'
        self.gates.append(gate)
        processes = [subprocess.Popen(['/bin/zsh', str(self.wf/'enhance.zsh'), str(n)],
                        cwd=self.root, env=dict(self.env, GATE=str(gate)),
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                     for n in range(6)]
        for proc in processes: self.assertEqual(proc.wait(timeout=8),0)
        gate.touch()
        self.wait(lambda: len(list(self.cache.glob('job-*/completed'))) == 6)
        states = [p.read_text().strip() for p in self.cache.glob('job-*/completed')]
        self.assertEqual(states.count('succeeded'),1)
        self.assertEqual(states.count('superseded'),5)

    def test_empty_output_for_both_providers(self):
        for mode in ('sonnet-5-6','gpt-6.2-sol'):
            self.events.unlink(missing_ok=True)
            self.launch(ENHANCER_MODE=mode, BEHAVIOR='empty')
            self.finished()
            self.assertFalse(self.clip.exists())
            self.assertIn(': The model returned nothing.\n', self.events.read_text())

    def test_invalid_requests_do_not_create_jobs(self):
        self.assertNotEqual(self.launch(ENHANCER_MODE='unknown').returncode,0)
        self.assertNotEqual(self.launch('').returncode,0)
        self.assertFalse(list(self.cache.glob('job-*')))

    def test_custom_template_and_settings_are_snapshotted(self):
        custom = self.root/'custom'
        custom.mkdir()
        (custom/'sonnet-5-6.md').write_text('Custom instruction\n{{ABOUT_USER}}\n{{MISHEARD_NAMES}}\n')
        self.launch('literal $text', templates_dir=str(custom), about_you=' designer. ',
                    misheard_names=' Figma. ', effort='invalid')
        self.finished()
        job = next(self.cache.glob('job-*'))
        request = (job/'request.md').read_text()
        self.assertIn('Custom instruction',request)
        self.assertIn('About the user: designer.',request)
        self.assertIn('Names that often come through wrong include Figma.',request)
        self.assertIn('literal $text',request)
        self.assertIn('effort=medium',(job/'job.log').read_text())

    def test_cli_runs_with_its_own_runtime(self):
        # Like an npm CLI under nvm: its env shebang names a runtime that sits
        # only beside the CLI, not on the workflow's PATH.
        folder = self.root/'nodebin'
        folder.mkdir()
        runtime = folder/'fakenode'
        runtime.write_text('#!/bin/sh\nexec /usr/bin/python3 "$@"\n')
        runtime.chmod(0o755)
        cli = folder/'model'
        cli.write_text('#!/usr/bin/env fakenode\n' + self.cli.read_text().split('\n', 1)[1])
        cli.chmod(0o755)
        for mode in ('sonnet-5-6', 'gpt-6.2-sol'):
            with self.subTest(mode=mode):
                self.events.unlink(missing_ok=True)
                self.clip.unlink(missing_ok=True)
                result = self.launch(ENHANCER_MODE=mode, CLAUDE_BIN=str(cli), CODEX_BIN=str(cli))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.finished()
                self.assertEqual(self.clip.read_text(), 'rewritten prompt')

    def test_relative_cli_override(self):
        self.assertEqual(self.launch(CLAUDE_BIN='bin/model').returncode,0)
        self.finished()
        self.assertTrue(self.clip.exists())

    def build(self):
        shutil.copy2(ROOT/'build.sh', self.root/'build.sh')
        return subprocess.run(['/bin/zsh', str(self.root/'build.sh')], capture_output=True, text=True)

    def test_build_rejects_missing_action(self):
        path = self.wf/'info.plist'
        data = plistlib.loads(path.read_bytes())
        data['objects'] = [o for o in data['objects'] if
            o['config'].get('variables',{}).get('ENHANCER_MODE') != 'sonnet-5-6']
        path.write_bytes(plistlib.dumps(data))
        self.assertNotEqual(self.build().returncode,0)

    def test_build_rejects_orphan_template(self):
        (self.wf/'templates'/'unknown.md').write_text('template')
        self.assertNotEqual(self.build().returncode,0)

    def test_build_rejects_reworded_gap_rule(self):
        self.assertEqual(self.build().returncode, 0)
        path = self.wf/'templates'/'opus-5-6.md'
        path.write_text(path.read_text().replace('Use at most three.', 'Use at most five.'))
        result = self.build()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('templates/opus-5-6.md', result.stderr)


if __name__ == '__main__': unittest.main()
