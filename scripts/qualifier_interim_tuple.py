#!/usr/bin/env python3
"""Build a LOCAL-ONLY diagnostic R16 tuple in disposable clones; never publish it."""
import argparse
import hashlib
import json
import subprocess
from pathlib import Path


def run(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, text=True, stdout=subprocess.PIPE).stdout.strip()


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--workspace', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True, help='new, empty output directory')
    a = p.parse_args()
    w, out = a.workspace.resolve(strict=True), a.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    repos = {name: w / ('astrid-' + name) for name in ('agent', 'app', 'runtime', 'dev')}
    refs = {name: run('git', '-C', str(path), 'rev-parse', '--verify',
                      ('origin/release/16/plan-31' if name == 'dev' else 'release/16/main') + '^{commit}')
            for name, path in repos.items()}
    clones = {}
    for name in ('agent', 'app', 'dev'):
        dest = out / name
        run('git', 'clone', '--quiet', '--no-hardlinks', str(repos[name]), str(dest))
        run('git', 'checkout', '--quiet', '--detach', refs[name], cwd=dest)
        run('git', 'config', 'user.name', 'Qualifier scratch', cwd=dest)
        run('git', 'config', 'user.email', 'qualifier-scratch@invalid', cwd=dest)
        clones[name] = dest
    agent, app, dev = (clones[x] for x in ('agent', 'app', 'dev'))
    run('python3', str(agent / 'scripts/regenerate_runtime_pins.py'), '--runtime-sha', refs['runtime'],
        '--agent-sha', refs['agent'], '--runtime-checkout', str(repos['runtime']),
        '--agent-checkout', str(agent), '--app-checkout', str(app), '--apply')
    run('git', 'add', '-A', cwd=agent)
    run('git', 'commit', '--quiet', '--allow-empty', '-m', 'Scratch: align Runtime pins', cwd=agent)
    aligned_agent = run('git', 'rev-parse', 'HEAD', cwd=agent)
    manifest_path = app / 'public/install-manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['agent']['sha'] = aligned_agent
    manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
    run('git', 'add', '-A', cwd=app)
    run('git', 'commit', '--quiet', '--allow-empty', '-m', 'Scratch: align Runtime pins', cwd=app)
    aligned_app = run('git', 'rev-parse', 'HEAD', cwd=app)
    payload = {'version': '0.1.0', 'kind': 'minor', 'required': manifest['required'],
               'app': aligned_app, 'agent': aligned_agent, 'runtime': refs['runtime'],
               'runtime_schema_digest': manifest['runtime']['schema_digest'], 'tools': manifest['tools'],
               **{k: manifest[k] for k in ('packs', 'vibecomfy', 'lifecycle') if k in manifest},
               'versions': {**{str(i): f'0.0.{i}' for i in range(1, 16)}, '16': '0.1.0'}}
    record = dev / 'releases/16.md'
    # A scratch Final fixture, not the real release record or an approval.
    record.write_text('# Release 16 — Scratch diagnostic\n\n**Release:** 16\n**State:** Final\n**Kind:** minor\n\n## Publication\n\n```json\n' + json.dumps(payload, indent=2) + '\n```\n')
    run('git', 'add', 'releases/16.md', cwd=dev)
    run('git', 'commit', '--quiet', '-m', 'Scratch: diagnostic release record', cwd=dev)
    source = run('git', 'rev-parse', 'HEAD', cwd=dev)
    run('python3', 'scripts/release_record.py', 'check', '16', cwd=dev)
    run('python3', 'scripts/release_record.py', 'render', '16', '--source', source, '--out', str(manifest_path), cwd=dev)
    run('git', 'add', 'public/install-manifest.json', cwd=app)
    run('git', 'commit', '--quiet', '-m', 'Scratch: rendered diagnostic manifest', cwd=app)
    app_manifest_commit = run('git', 'rev-parse', 'HEAD', cwd=app)
    run('python3', 'scripts/release_record.py', 'verify', '16', '--source', source, '--app', str(app), '--ref', app_manifest_commit, cwd=dev)
    changed = {}
    for name, repo, base in (('agent', agent, refs['agent']), ('app', app, refs['app'])):
        paths = run('git', 'diff', '--name-only', base, 'HEAD', cwd=repo).splitlines()
        changed[name] = {path: sha(repo / path) for path in paths if (repo / path).is_file()}
    output = {'changed_file_sha256': changed, 'manifest': json.loads(manifest_path.read_text()),
              'classification': 'interim diagnostic; local scratch commits only', 'input_heads': refs,
              'aligned_agent': aligned_agent, 'aligned_app': aligned_app, 'scratch_record': source,
              'scratch_app_manifest_commit': app_manifest_commit, 'manifest_sha256': sha(manifest_path),
              'agent_runtime_lock_sha256': sha(agent / 'runtime.lock.json'),
              'agent_packaged_runtime_lock_sha256': sha(agent / 'astrid/resources/runtime.lock.json'),
              'app_runtime_lock_sha256': sha(app / 'runtime.lock.json'),
              'release_record_sha256': sha(record), 'renderer_sha256': sha(dev / 'scripts/release_record.py')}
    (out / 'tuple.json').write_text(json.dumps(output, indent=2) + '\n')
    print(json.dumps(output, indent=2))


if __name__ == '__main__':
    main()
