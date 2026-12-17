"""The shipped key lists travel with the package everywhere it is built.

The guard the shipped lists could never be missing from a deliverable: the
wheel/sdist package data and the PyInstaller build both name them, and the
only way the code reads them is ``importlib.resources`` - never a path
relative to the source tree.
"""
import tomllib


def test_the_shipped_lists_are_package_data_everywhere():
    root = __import__('pathlib').Path(__file__).resolve().parent.parent
    pyproject = tomllib.loads((root / 'pyproject.toml').read_text(encoding='utf-8'))
    package_data = pyproject['tool']['setuptools']['package-data']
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
