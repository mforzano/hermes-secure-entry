"""Pure policy for bounded, one-patch Hermes support proposals."""
import re

VERSION = r'(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})'
GATE = re.compile(rb'^requires_hermes: "([^"\r\n]+)"(?=\r?$)', re.MULTILINE)
MAX_HOSTS = 8
LEGACY = '0.23.2'
EXCLUSIONS = ',!=0.23.3,!=0.23.4,!=0.23.5,!=0.23.6'
EXCLUSIONS_1_1 = EXCLUSIONS + ''.join(f',!=1.0.{n}' for n in range(1, 9)) + ',!=1.1.0'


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
    # Retained hosts and published exclusions are fixed for each reviewed train.
    for floor, retained, excluded in (
        ((1, 0, 0), (LEGACY,), EXCLUSIONS),
        ((1, 1, 1), (LEGACY, '1.0.0'), EXCLUSIONS_1_1),
    ):
        split = re.fullmatch(re.escape(f'>={LEGACY},<=') + f'({VERSION})' + re.escape(excluded), spec)
        if split:
            upper = _version(split[1])
            if (upper[:2] != floor[:2] or upper < floor
                    or upper[2] - floor[2] + 1 + len(retained) > MAX_HOSTS):
                raise ValueError('Unexpected split baseline or too many hosts')
            return gate, floor, upper, retained, excluded
    equal = re.fullmatch(f'==({VERSION})', spec)
    bounded = re.fullmatch(f'>=({VERSION}),<=({VERSION})', spec)
    if not (equal or bounded):
        raise ValueError('Existing requires_hermes is outside the automation policy')
    lo, hi = (equal[1], equal[1]) if equal else bounded.groups()
    lower, upper = [_version(v) for v in (lo, hi)]
    if lower[:2] != upper[:2] or lower > upper or upper[2] - lower[2] >= MAX_HOSTS:
        raise ValueError('Existing support must be a bounded contiguous same-minor patch series')
    return gate, lower, upper, (), ''


def _version(version):
    return tuple(map(int, version.split('.')))


def discovery_tag(data, latest):
    """Use latest as a ceiling, never as permission to skip an untested patch."""
    _, _, upper, _, _ = _support_range(data)
    if _version(latest[1:]) <= upper:
        return latest
    major, minor, patch = upper
    return f'v{major}.{minor}.{patch + 1}'


def proposal(data, tag):
    stable_tag({'tag_name': tag, 'draft': False, 'prerelease': False})
    gate, lower, upper, retained, exclusions = _support_range(data)
    candidate = _version(tag[1:])
    if lower <= candidate <= upper or tag[1:] in retained:
        return None
    if candidate[:2] != upper[:2] or candidate[2] != upper[2] + 1:
        raise ValueError('Only the next same-minor patch is eligible; gaps and downgrades require review')
    if candidate[2] - lower[2] + 1 + len(retained) > MAX_HOSTS:
        raise ValueError('Candidate exceeds the hosted verification budget; review manually')
    prefix = f'{lower[0]}.{lower[1]}'
    versions = [*retained, *(f'{prefix}.{n}' for n in range(lower[2], candidate[2] + 1))]
    spec = f'>={versions[0]},<={tag[1:]}{exclusions}'.encode('ascii')
    return data[:gate.start(1)] + spec + data[gate.end(1):], versions
