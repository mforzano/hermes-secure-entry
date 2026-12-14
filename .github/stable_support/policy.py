"""Pure policy for bounded, one-patch Hermes support proposals."""
import re

VERSION = r'(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})'
GATE = re.compile(rb'^requires_hermes: "([^"\r\n]+)"(?=\r?$)', re.MULTILINE)
MAX_HOSTS = 8
LEGACY = '0.23.2'
EXCLUSIONS = ',!=0.23.3,!=0.23.4,!=0.23.5,!=0.23.6'


def stable_tag(release, expected=None):
    tag = release.get('tag_name')
    if (type(tag) is not str or not re.fullmatch('v' + VERSION, tag)
            or release.get('draft') is not False or release.get('prerelease') is not False
            or (expected is not None and tag != expected)):
        raise ValueError('Expected an exact, published official stable vMAJOR.MINOR.PATCH release')
    return tag


def _support_range(data):
    gate = GATE.search(data)
    if gate is None or data.count(b'requires_hermes') != 1:
        raise ValueError('Expected one canonical requires_hermes declaration')
    spec = gate[1].decode('ascii')
    # Only the reviewed legacy baseline can accompany the 1.0 patch train.
    split = re.fullmatch(re.escape(f'>={LEGACY},<=') + f'({VERSION})' + re.escape(EXCLUSIONS), spec)
    if split:
        upper = _version(split[1])
        if upper[:2] != (1, 0) or upper[2] + 2 > MAX_HOSTS:
            raise ValueError('Unexpected split baseline or too many hosts')
        return gate, '1.0.0', (1, 0, 0), upper, True
    equal = re.fullmatch(f'==({VERSION})', spec)
    bounded = re.fullmatch(f'>=({VERSION}),<=({VERSION})', spec)
    if not (equal or bounded):
        raise ValueError('Existing requires_hermes is outside the automation policy')
    lo, hi = (equal[1], equal[1]) if equal else bounded.groups()
    lower, upper = [_version(v) for v in (lo, hi)]
    if lower[:2] != upper[:2] or lower > upper or upper[2] - lower[2] >= MAX_HOSTS:
        raise ValueError('Existing support must be a bounded contiguous same-minor patch series')
    return gate, lo, lower, upper, False


def _version(version):
    return tuple(map(int, version.split('.')))


def discovery_tag(data, latest):
    """Use latest as a ceiling, never as permission to skip an untested patch."""
    _, _, _, upper, _ = _support_range(data)
    if _version(latest[1:]) <= upper:
        return latest
    major, minor, patch = upper
    return f'v{major}.{minor}.{patch + 1}'


def proposal(data, tag):
    stable_tag({'tag_name': tag, 'draft': False, 'prerelease': False})
    gate, lo, lower, upper, split = _support_range(data)
    candidate = _version(tag[1:])
    if lower <= candidate <= upper or (split and tag == 'v' + LEGACY):
        return None
    if candidate[:2] != upper[:2] or candidate[2] != upper[2] + 1:
        raise ValueError('Only the next same-minor patch is eligible; gaps and downgrades require review')
    if candidate[2] - lower[2] + 1 + int(split) > MAX_HOSTS:
        raise ValueError('Candidate exceeds the hosted verification budget; review manually')
    prefix = '.'.join(lo.split('.')[:2])
    versions = [f'{prefix}.{n}' for n in range(lower[2], candidate[2] + 1)]
    if split:
        versions.insert(0, LEGACY)
    spec = f'>={versions[0]},<={tag[1:]}{EXCLUSIONS if split else ""}'.encode('ascii')
    return data[:gate.start(1)] + spec + data[gate.end(1):], versions
