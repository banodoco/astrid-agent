import hashlib
import json

import pytest

from scripts.journey_update_inputs import admit_candidate, admit_served


def test_served_inputs_bind_build_release_and_manifest_pins():
    raw = json.dumps({'release': 31, 'agent': {'sha': 'a' * 40}, 'runtime': {'sha': 'b' * 40}}).encode()
    result = admit_served(raw, release=31, app='c' * 40, observed_app='c' * 40)
    assert result == {'release': 31, 'app': 'c' * 40, 'agent': 'a' * 40,
                      'runtime': 'b' * 40, 'manifest_sha256': hashlib.sha256(raw).hexdigest()}
    for args in ({'release': 32, 'app': 'c' * 40, 'observed_app': 'c' * 40},
                 {'release': 31, 'app': 'c' * 40, 'observed_app': 'd' * 40},
                 {'release': True, 'app': 'c' * 40, 'observed_app': 'c' * 40}):
        with pytest.raises(ValueError):
            admit_served(raw, **args)
    for document in ({'release': 31}, {'release': 31, 'agent': {'sha': 'bad'}, 'runtime': {'sha': 'b' * 40}}):
        with pytest.raises(ValueError):
            admit_served(json.dumps(document).encode(), release=31, app='c' * 40, observed_app='c' * 40)


def test_candidate_binds_exact_bytes_pins_and_newer_release():
    manifest = {'release': 32, 'agent': {'sha': 'a' * 40}, 'runtime': {'sha': 'b' * 40}}
    raw = json.dumps(manifest).encode()
    candidate = {'app': 'c' * 40, 'agent': 'a' * 40, 'runtime': 'b' * 40, 'pinokio': 'd' * 40,
                 'manifest_sha256': hashlib.sha256(raw).hexdigest()}
    assert admit_candidate(raw, candidate, served_release=31) == manifest
    for modified, release in ((candidate, 32), ({**candidate, 'agent': 'e' * 40}, 31),
                              ({**candidate, 'pinokio': 'bad'}, 31),
                              ({**candidate, 'manifest_sha256': '0' * 64}, 31)):
        with pytest.raises(ValueError):
            admit_candidate(raw, modified, served_release=release)
