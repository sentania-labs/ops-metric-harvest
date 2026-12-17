"""The key lists the package ships for the operator who has none.

``run`` with no ``--metrics`` and no ``--properties`` uses these lists;
``ops-metric-harvest defaults --out DIR`` writes them out for editing.
They are data files of the package, read through ``importlib.resources`` so
they work from a source tree, a wheel, an sdist and the frozen executable
alike - never from a path relative to this file.
"""
from importlib import resources

METRICS = 'metrics.csv'
PROPERTIES = 'properties.csv'
_LISTS = (METRICS, PROPERTIES)


def read(name: str) -> bytes:
    """One shipped list's bytes, exactly as packaged."""
    if name not in _LISTS:
        raise ValueError(f'unknown shipped list: {name}')
    return resources.files(__package__).joinpath(name).read_bytes()


def read_metrics() -> bytes:
    """The shipped metrics list's bytes."""
    return read(METRICS)


def read_properties() -> bytes:
    """The shipped properties list's bytes."""
    return read(PROPERTIES)


__all__ = ['METRICS', 'PROPERTIES', 'read', 'read_metrics', 'read_properties']
