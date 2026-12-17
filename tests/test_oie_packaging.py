"""The shipped key lists travel with the package everywhere it is built.

The guard the shipped lists could never be missing from a deliverable: the
wheel/sdist package data and the PyInstaller build both name them, and the
only way the code reads them is ``importlib.resources`` - never a path
relative to the source tree.
"""
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10, the supported floor: no tomllib
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:
        tomllib = None


def _package_data_without_toml(text):
    """The [tool.setuptools.package-data] mapping parsed with NO TOML
    library: the few one-line ``key = [...]`` entries of the section, which
    is all the pyproject carries and all this guard needs."""
    data = {}
    section = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith('['):
            section = stripped == '[tool.setuptools.package-data]'
            continue
        if not section or not stripped or stripped.startswith('#'):
            continue
        key, _, rest = stripped.partition('=')
        key = key.strip()
        rest = rest.strip()
        assert key.startswith(('"', "'")) and rest.startswith('[') and rest.endswith(']'), \
            f'cannot parse the one-line entry: {stripped!r}'
        quote = key[0]
        data[key[1:-1]] = [part.strip().strip(quote) for part in rest[1:-1].split(',')
                           if part.strip()]
    return data


def _package_data(text):
    if tomllib is not None:
        return tomllib.loads(text)['tool']['setuptools']['package-data']
    return _package_data_without_toml(text)


def test_the_shipped_lists_are_package_data_everywhere():
    root = __import__('pathlib').Path(__file__).resolve().parent.parent
    package_data = _package_data((root / 'pyproject.toml').read_text(encoding='utf-8'))
    # The defaults subpackage is a package of its own and must carry its CSVs.
    assert package_data.get('ops_metric_harvest.defaults'), \
        'the wheel/sdist do not carry the shipped lists'
    assert any(pattern.endswith('.csv') for pattern in package_data['ops_metric_harvest.defaults'])
    # The frozen executable mirrors it, the way oie_calls.json is included.
    spec = (root / 'packaging' / 'ops-metric-harvest.spec').read_text(encoding='utf-8')
    assert 'ops_metric_harvest.defaults' in spec, \
        'the PyInstaller build does not carry the shipped lists'


def test_the_shipped_lists_are_read_through_importlib_resources():
    from importlib import resources
    from ops_metric_harvest import defaults
    # The reader the whole tool uses goes through importlib.resources, so a
    # wheel install or a frozen exe reads the same bytes as a source tree -
    # read here the same way, and through the tool's own reader.
    for name in (defaults.METRICS, defaults.PROPERTIES):
        packaged = resources.files(defaults).joinpath(name).read_bytes()
        assert packaged == defaults.read(name)
        assert packaged.startswith(b'ResourceKind,')


def test_the_packaging_guard_reads_pyproject_on_the_python_310_floor():
    """Fix 4 (finding 6): the module imports on Python 3.10, the supported
    floor, where neither tomllib nor tomli exists: the fallback parses the
    one-line package-data entries with no TOML library, and where a library
    IS available both paths agree."""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    text = (root / 'pyproject.toml').read_text(encoding='utf-8')
    parsed = _package_data(text)
    assert parsed['ops_metric_harvest.defaults'] == ['*.csv']
    fallback = _package_data_without_toml(text)
    assert fallback == parsed
