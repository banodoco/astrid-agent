"""Live served release installation primitive for the candidate staged journey.

The caller owns the run root and service cleanup. The served App must already
be available at the supplied URL through the journey's HTTPS intercept.
"""
import json
from pathlib import Path
import urllib.request

from . import ci_journey as journey
from .journey_update_fixture import save_fixture
from .journey_update_start import installed_manifest_bytes
from .journey_update_start import admit_served, export_served


def _get(url):
    request = urllib.request.Request(url, headers={'Cache-Control': 'no-cache'})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=30) as response:
        return response.read()


def install_served(*, app: Path, root: Path, data: Path, evidence: Path, origin: str, served_release: int, served_app_sha: str, agent: Path | None = None):
    """Read served bytes, install their pinned served release source, and verify selected bytes.

    The URL must refer to the currently active journey-controlled hosted App;
    its intercept is owned by the caller and must be cleaned up independently.
    """
    if origin != 'https://astrid.haus':
        raise ValueError('served identity must use the hosted App origin')
    evidence.mkdir(parents=True, exist_ok=True)
    build = _get(origin + '/build.json')
    (evidence / 'served-build.json').write_bytes(build)
    raw = _get(origin + '/install-manifest.json')
    (evidence / 'served-manifest.json').write_bytes(raw)
    observed_app_sha = json.loads(build)['app']
    admitted = admit_served(raw, release=served_release, app=served_app_sha, observed_app=observed_app_sha)
    source = evidence / 'served-source'
    manifest, exported = export_served(app, source, release=served_release, app_sha=served_app_sha, observed_app=observed_app_sha)
    if manifest.read_bytes() != raw:
        raise ValueError('served manifest differs from pinned served release App bytes')
    journey.bootstrap(source, manifest, 'bash', 'install', evidence, root, data, agent)
    version_path, _, version = journey.installation(root, data)
    installed_raw = (Path(version['root']) / 'manifest.json').read_bytes()
    (evidence / 'installed-manifest.json').write_bytes(installed_raw)
    admit_served(installed_raw, release=served_release, app=served_app_sha, observed_app=observed_app_sha)
    if installed_raw != installed_manifest_bytes(raw):
        raise ValueError('installed manifest differs from serialized served served release manifest')
    journey.wait_ready(data)
    discovery = journey.healthy(data)
    if (discovery.get('identity') or {}).get('release') != served_release:
        raise ValueError('live Runtime identity is not served release')
    return {'manifest': raw.decode('utf-8'), 'served_app_sha': served_app_sha,
            'installed': admitted, 'source': exported, 'version_path': str(version_path),
            'discovery': discovery}


def fixture_served(*, root: Path, data: Path, evidence: Path, media: Path):
    """Save the three-media fixture through the selected installed Runtime."""
    _, _, version = journey.installation(root, data)
    observed = save_fixture(version, data, evidence, media)
    read = observed['read']
    return {'project': observed['project'], 'timeline': observed['timeline'],
            'media': ['image', 'video', 'audio'], 'revision': read['head_revision_id'],
            'digest': read['head_content_digest'], 'ids': observed['ids'], 'read': read}
