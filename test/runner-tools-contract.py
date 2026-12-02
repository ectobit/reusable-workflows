#!/usr/bin/env python3
"""Execute workflow shell steps against isolated tools and fixture projects."""
import os
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]


def workflow(name):
    return yaml.safe_load((ROOT / '.github/workflows' / name).read_text())


def steps(name):
    jobs = workflow(name)['jobs']
    return {s['name']: s for j in jobs.values() for s in j.get('steps', []) if 'name' in s}


class RunnerToolsContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ['PATH'],
                        BUN_VERSION=workflow('frontend-check.yaml')['jobs']['check']['env']['BUN_VERSION'],
                        PLAYWRIGHT_VERSION=workflow('frontend-check.yaml')['jobs']['check']['env']['PLAYWRIGHT_VERSION'],
                        GITHUB_OUTPUT=str(self.root / 'outputs'),
                        TOOL_LOG=str(self.root / 'tool-log'))
        for key in ['BUILDX_BUILDER', 'NODE_PATH', 'PLAYWRIGHT_BROWSERS_PATH', 'RUNNER_PLAYWRIGHT_HOME']:
            self.env.pop(key, None)
        (self.root / 'package.json').write_text(json.dumps({'packageManager': 'bun@' + self.env['BUN_VERSION']}))

    def tool(self, name, script):
        p = self.bin / name
        p.write_text('#!/bin/sh\nset -eu\n' + script)
        p.chmod(0o755)

    def run_step(self, file, name, **env):
        return subprocess.run(['bash', '-eo', 'pipefail', '-c', steps(file)[name]['run']],
                              cwd=self.root, env=dict(self.env, **env),
                              capture_output=True, text=True)

    def test_bun_version_and_project_contract(self):
        self.tool('bun', 'echo "${TEST_BUN_VERSION:-$BUN_VERSION}"\n')
        self.assertEqual(self.run_step('frontend-check.yaml', 'Verify Bun toolchain').returncode, 0)
        for preinstalled in ['false', 'true']:
            result = self.run_step('frontend-check.yaml', 'Verify Bun toolchain',
                                   TEST_BUN_VERSION='1.4.0', PREINSTALLED_TOOLS=preinstalled)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(self.env['BUN_VERSION'], result.stdout)
            self.assertIn('1.4.0', result.stdout)
            self.assertNotIn('Update the runner image', result.stdout)
        (self.root / 'package.json').write_text('{"packageManager":"bun@1.4.0"}')
        result = self.run_step('frontend-check.yaml', 'Verify Bun toolchain')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Update and validate the project toolchain first', result.stderr)

    def test_playwright_rejects_mismatched_locked_version(self):
        module = self.root / 'node_modules/playwright-core'
        module.mkdir(parents=True)
        package = module / 'package.json'
        package.write_text(json.dumps({'version': self.env['PLAYWRIGHT_VERSION']}))
        self.assertEqual(self.run_step('frontend-check.yaml', 'Verify Playwright compatibility',
                                      PREINSTALLED_TOOLS='false').returncode, 0)
        package.write_text('{"version":"1.62.0"}')
        result = self.run_step('frontend-check.yaml', 'Verify Playwright compatibility',
                               PREINSTALLED_TOOLS='false')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('does not match workflow', result.stderr)

    def test_missing_bun_has_actionable_error(self):
        # Bash is already running; an empty PATH makes Bun unavailable.
        result = subprocess.run(['/bin/bash', '-c', steps('frontend-check.yaml')['Verify Bun toolchain']['run']],
                                cwd=self.root, env=dict(self.env, PATH=str(self.bin)),
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"Bun {self.env['BUN_VERSION']} is required", result.stdout)
        self.assertIn('not found', result.stdout)

    def isolated_playwright(self, entry='@playwright/test'):
        packages = {}
        for name in ['@playwright/test', 'playwright', 'playwright-core']:
            directory = self.root / 'store' / name.replace('/', '-')
            directory.mkdir(parents=True, exist_ok=True)
            (directory / 'package.json').write_text(json.dumps(
                {'name': name, 'version': self.env['PLAYWRIGHT_VERSION'], 'main': 'index.js'}))
            packages[name] = directory
        for parent, child in [('@playwright/test', 'playwright'), ('playwright', 'playwright-core')]:
            link = packages[parent] / 'node_modules' / child
            link.parent.mkdir(parents=True, exist_ok=True)
            if not link.is_symlink():
                link.symlink_to(packages[child], target_is_directory=True)
        link = self.root / 'node_modules' / entry
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(packages[entry], target_is_directory=True)
        return packages['playwright-core']

    def test_playwright_resolves_isolated_dependency_chain(self):
        for entry in ['@playwright/test', 'playwright', 'playwright-core']:
            with self.subTest(entry=entry):
                core = self.isolated_playwright(entry)
                result = self.run_step('frontend-check.yaml', 'Verify Playwright compatibility',
                                       PREINSTALLED_TOOLS='false')
                self.assertEqual(result.returncode, 0, result.stderr)
                (core / 'package.json').write_text('{"version":"1.62.0"}')
                result = self.run_step('frontend-check.yaml', 'Verify Playwright compatibility',
                                       PREINSTALLED_TOOLS='false')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('does not match workflow', result.stderr)
            (self.root / 'node_modules' / entry).unlink()

    def test_preinstalled_playwright_checks_runner_and_executables(self):
        core = self.isolated_playwright()
        (core / 'index.js').write_text(
            "const path = require('node:path');\n"
            "module.exports = Object.fromEntries(['chromium', 'webkit'].map(name =>\n"
            "  [name, {executablePath: () => path.join(process.env.PLAYWRIGHT_BROWSERS_PATH, name)}]));\n")
        browsers = self.root / 'browsers'
        browsers.mkdir()
        for name in ['chromium', 'webkit']:
            executable = browsers / name
            executable.write_text('#!/bin/sh\nexit 0\n')
            executable.chmod(0o755)
        home = self.root / 'runner-playwright'
        bundled = home / 'node_modules/playwright-core/package.json'
        bundled.parent.mkdir(parents=True)
        runner_manifest = json.dumps({'version': self.env['PLAYWRIGHT_VERSION']})
        bundled.write_text(runner_manifest)
        env = dict(PREINSTALLED_TOOLS='true', RUNNER_PLAYWRIGHT_HOME=str(home),
                   PLAYWRIGHT_BROWSERS_PATH=str(browsers))
        result = self.run_step('frontend-check.yaml', 'Verify Playwright compatibility', **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        bundled.write_text('{"version":"1.62.0"}')
        result = self.run_step('frontend-check.yaml', 'Verify Playwright compatibility', **env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"Runner Playwright 1.62.0 does not match project {self.env['PLAYWRIGHT_VERSION']}",
                      result.stderr)
        bundled.write_text(runner_manifest)
        result = self.run_step('frontend-check.yaml', 'Verify Playwright compatibility',
                               **dict(env, PLAYWRIGHT_BROWSERS_PATH=''))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Runner must set PLAYWRIGHT_BROWSERS_PATH', result.stderr)
        for name in ['chromium', 'webkit']:
            with self.subTest(browser=name):
                executable = browsers / name
                executable.chmod(0o644)
                result = self.run_step('frontend-check.yaml', 'Verify Playwright compatibility', **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(str(executable), result.stderr)
                executable.chmod(0o755)

    def test_browser_install_uses_resolved_core_cli(self):
        for entry in ['@playwright/test', 'playwright', 'playwright-core']:
            with self.subTest(entry=entry):
                core = self.isolated_playwright(entry)
                (core / 'cli.js').write_text(
                    "require('node:fs').writeFileSync(process.env.TOOL_LOG, JSON.stringify(process.argv.slice(2)));\n"
                    "process.exit(Number(process.env.TEST_INSTALL_STATUS || 0));\n")
                result = self.run_step('frontend-check.yaml', 'Verify Playwright compatibility',
                                       PREINSTALLED_TOOLS='false')
                self.assertEqual(result.returncode, 0, result.stderr)
                outputs = dict(line.split('=', 1) for line in (self.root / 'outputs').read_text().splitlines()) \
                    if (self.root / 'outputs').exists() else {}
                env = dict(PLAYWRIGHT_CLI=outputs.get('cli', ''))
                result = self.run_step('frontend-check.yaml', 'Install Playwright browsers', **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads((self.root / 'tool-log').read_text()),
                                 ['install', '--with-deps', 'chromium', 'webkit'])
                result = self.run_step('frontend-check.yaml', 'Install Playwright browsers',
                                       **env, TEST_INSTALL_STATUS='23')
                self.assertEqual(result.returncode, 23, result.stderr)
            (self.root / 'node_modules' / entry).unlink()

    def test_checks_reject_empty_commands(self):
        for command in ['', ' \t\n ']:
            with self.subTest(command=command):
                result = self.run_step('frontend-check.yaml', 'Run checks', CHECK_COMMAND=command)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('check-command is empty', result.stdout)

    def test_caller_commands_fail_closed(self):
        for step, key in [('Prepare', 'PREPARE_COMMAND'), ('Run checks', 'CHECK_COMMAND'),
                          ('Run repository-root checks', 'ROOT_CHECK_COMMAND')]:
            self.assertEqual(self.run_step('frontend-check.yaml', step, **{key: 'exit 23'}).returncode, 23)
            self.assertNotEqual(self.run_step('frontend-check.yaml', step,
                                             **{key: 'false | true'}).returncode, 0)
            self.assertEqual(self.run_step('frontend-check.yaml', step,
                                          **{key: 'printf "%s" "literal $(printf value)"'}).stdout,
                             'literal value')
        definitions = steps('frontend-check.yaml')
        self.assertNotIn('working-directory', definitions['Run repository-root checks'])
        self.assertEqual(definitions['Run checks']['working-directory'], '${{ inputs.working-directory }}')

    def test_builder_requires_name_and_capabilities(self):
        self.tool('docker', '''printf '%s\n' "$*" >> "$TOOL_LOG"
if [ "$2" = version ]; then echo 'github.com/docker/buildx v0.38.0'; exit 0; fi
printf '%s\n' "$TEST_BUILDER_INFO"
''')
        info = 'Name: fixture\nPlatforms: linux/arm64*, linux/amd64, linux/amd64/v2\n'
        args = dict(REQUESTED_PLATFORMS='linux/amd64,linux/arm64', TEST_BUILDER_INFO=info)
        self.assertNotEqual(self.run_step('buildx.yaml', 'Verify runner builder', **args).returncode, 0)
        args['BUILDX_BUILDER'] = 'fixture-builder'
        result = self.run_step('buildx.yaml', 'Verify runner builder', **args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'outputs').read_text(), 'name=fixture-builder\n')
        args['REQUESTED_PLATFORMS'] = 'linux/s390x'
        self.assertNotEqual(self.run_step('buildx.yaml', 'Verify runner builder', **args).returncode, 0)
        for platforms in ['', ' \t\n ']:
            args['REQUESTED_PLATFORMS'] = platforms
            result = self.run_step('buildx.yaml', 'Verify runner builder', **args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('platforms input is empty', result.stderr)
        log = (self.root / 'tool-log').read_text()
        self.assertNotIn('create', log)
        self.assertNotIn('rm ', log)

    def test_hadolint_preserves_flags_and_failure(self):
        self.tool('hadolint', '''if [ "$1" = --version ]; then echo "Haskell Dockerfile Linter ${TEST_HADOLINT_VERSION:-2.15.1}"; exit "${TEST_VERSION_STATUS:-0}"; fi
printf '%s\n' "$HADOLINT_IGNORE" "$HADOLINT_FAILURE_THRESHOLD" "$@" > "$TOOL_LOG"
exit "${TEST_LINT_STATUS:-0}"
''')
        env = dict(DOCKERFILE='a directory/Dockerfile', HADOLINT_FAILURE_THRESHOLD='warning',
                   HADOLINT_IGNORE='DL3008,SC2086')
        result = self.run_step('buildx.yaml', 'Lint Dockerfile with preinstalled Hadolint', **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'tool-log').read_text().splitlines(),
                         ['DL3008,SC2086', 'warning', 'a directory/Dockerfile'])
        self.assertEqual(self.run_step('buildx.yaml', 'Lint Dockerfile with preinstalled Hadolint',
                                      **env, TEST_LINT_STATUS='1').returncode, 1)
        result = self.run_step('buildx.yaml', 'Lint Dockerfile with preinstalled Hadolint',
                               **env, TEST_HADOLINT_VERSION='99.0.0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('99.0.0', result.stdout)
        self.assertNotEqual(self.run_step('buildx.yaml', 'Lint Dockerfile with preinstalled Hadolint',
                                         **env, TEST_VERSION_STATUS='1').returncode, 0)

    def test_helm_uses_runner_version(self):
        self.tool('helm', 'echo "${TEST_HELM_VERSION:-v4.3.1}"; exit "${TEST_VERSION_STATUS:-0}"\n')
        for version in ['v4.3.1', 'v99.0.0']:
            result = self.run_step('chart.yaml', 'Verify preinstalled Helm', TEST_HELM_VERSION=version)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(version, result.stdout)
        self.assertNotEqual(self.run_step('chart.yaml', 'Verify preinstalled Helm',
                                         TEST_VERSION_STATUS='1').returncode, 0)

    def test_missing_runner_tools_fail(self):
        # Only bash is available: host-installed Helm/Hadolint cannot hide absence.
        (self.bin / 'bash').symlink_to('/bin/bash')
        for file, name in [('chart.yaml', 'Verify preinstalled Helm'),
                           ('buildx.yaml', 'Lint Dockerfile with preinstalled Hadolint')]:
            result = self.run_step(file, name, PATH=str(self.bin))
            self.assertEqual(result.returncode, 127, result.stderr)

    def test_runtime_refresh_controls_cover_every_build_variant(self):
        data = workflow('buildx.yaml')
        inputs = data.get('on', data.get(True))['workflow_call']['inputs']
        self.assertIs(inputs['pull']['default'], False)
        self.assertEqual(inputs['no-cache-filters']['default'], '')
        builds = [step for step in steps('buildx.yaml').values()
                  if step.get('uses', '').startswith('docker/build-push-action@')]
        self.assertEqual(len(builds), 8)
        for step in builds:
            with self.subTest(step=step['name']):
                self.assertEqual(step['with']['pull'], '${{ inputs.pull }}')
                self.assertEqual(step['with']['no-cache-filters'], '${{ inputs.no-cache-filters }}')
                self.assertIn('cache-from', step['with'])
                self.assertNotIn('no-cache', step['with'])

    def test_compatibility_and_security_gates(self):
        for name in ['chart.yaml', 'buildx.yaml', 'frontend-check.yaml']:
            data = workflow(name)
            call = data.get('on', data.get(True))['workflow_call']
            self.assertIs(call['inputs']['preinstalled-tools']['default'], False)
        build = steps('buildx.yaml')
        for name in ['Set up QEMU', 'Set up Docker Buildx']:
            self.assertEqual(build[name]['if'], '${{ !inputs.reuse-runner-builder }}')
        for step in build.values():
            if step.get('uses', '').startswith('docker/build-push-action@'):
                self.assertEqual(step['with']['builder'], '${{ steps.runner-builder.outputs.name }}')
        scan = build['Scan image with Grype']['with']
        self.assertEqual(scan['fail-build'], '${{ inputs.grype-fail-build }}')
        self.assertEqual(scan['severity-cutoff'], '${{ inputs.grype-severity-cutoff }}')
        self.assertEqual(scan['vex'], '${{ inputs.grype-vex }}')
        self.assertIn('always()', build['Upload Grype SARIF artifact']['if'])
        frontend = steps('frontend-check.yaml')
        self.assertEqual(frontend['Install dependencies']['run'], 'bun install --frozen-lockfile')
        self.assertEqual(frontend['Install Playwright browsers']['if'],
                         '${{ inputs.browser-tests && !inputs.preinstalled-tools }}')
        self.assertIn('chromium webkit', frontend['Install Playwright browsers']['run'])
        self.assertIn('always()', frontend['Upload results']['if'])


if __name__ == '__main__':
    unittest.main()
