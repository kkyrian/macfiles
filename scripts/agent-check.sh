#!/bin/sh
# Build the fixed-date fixture and print truth, or run six fresh sessions per model.
set -eu
case "${1:---dry-run}" in
  --dry-run|--run) mode=${1:---dry-run} ;;
  *) echo 'Usage: scripts/agent-check.sh [--dry-run|--run]' >&2; exit 2 ;;
esac
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$repo"
export TZ=America/Chicago
exec uv run python - "$mode" <<'PY'
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from macfiles.demo import demo_ground_truth

truth = demo_ground_truth(date(2026, 12, 10))
with tempfile.TemporaryDirectory(prefix='macfiles-agent-check-', dir='/private/tmp') as work:
    root = Path(work) / 'files'
    subprocess.run(['uv', 'run', 'macfiles', 'demo', str(root), '--today', truth['today']], check=True)
    prompts = [f"Your Mac's files are at {root}. Today is Thursday, December 10, 2026, in Chicago. {c['question']}" for c in truth['checks']]
    for index, prompt in enumerate(prompts, 1):
        print(f'{index}. {prompt}', flush=True)
    print('Ground truth (never supplied to the agents):', flush=True)
    print(json.dumps(truth, indent=2), flush=True)
    if sys.argv[1] == '--dry-run':
        print('Dry run complete. The temporary fixture is removed on exit.')
        sys.exit(0)
    for program in ('claude', 'codex'):
        if not shutil.which(program):
            sys.exit(f'Missing headless agent CLI: {program}')
    # A new process/session for each question, outside the repository; no skill or truth in prompts.
    # Save stdout externally if release evidence is needed. Scoring requires checking citations
    # and use of source dates too, so the harness makes no automatic pass claim.
    for model in ('haiku', 'sonnet', 'codex'):
        for index, prompt in enumerate(prompts, 1):
            session = Path(work) / f'{model}-{index}'
            session.mkdir()
            if model == 'codex':
                argv = ['codex', 'exec', '--model', 'gpt-6.1-sol', '--ignore-user-config', '--ignore-rules',
                        '--enable', 'skip_host_skill_discovery', '--disable', 'plugins', '--disable', 'remote_plugin',
                        '-c', 'project_doc_max_bytes=0', '--ephemeral', '--skip-git-repo-check', '--sandbox', 'read-only', '-C', str(session), prompt]
            else:
                argv = ['claude', '-p', '--model', model, '--safe-mode', '--disable-slash-commands',
                        '--setting-sources', '', '--strict-mcp-config', '--no-session-persistence',
                        '--tools', 'Read,Grep,Glob', '--allowedTools', 'Read,Grep,Glob',
                        '--add-dir', str(root), '--', prompt]
            print(f'\n=== {model}: question {index} ===', flush=True)
            subprocess.run(argv, cwd=session, check=True, timeout=600)
    print('Grade against the truth above: Sonnet 6/6, Codex 6/6, Haiku at least 5/6. Require file citations and source dates.')
PY
