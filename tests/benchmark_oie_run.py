"""Explicit Linux scale acceptance, outside pytest collection.

python -m tests.benchmark_oie_run --directory /mnt/holding/<temporary-directory>
Uses the existing HTTP fixture and OpsClient. Never connects to a live server.
"""
import argparse
from dataclasses import asdict
import json
import hashlib
import zipfile
from pathlib import Path
import resource
import time

from ops_metric_harvest.engine import ExportPlan, Inventory
from ops_metric_harvest.oie_fixtures import EPOCH_MS
from ops_metric_harvest.oie_run import RunSettings, ScaleRun, estimate
from ops_metric_harvest.session import Session
from tests.fixtures.oie_http import serve_fixture


def rss_mib():
    # Current resident memory, not just the process high-water mark.
    for line in Path('/proc/self/status').read_text().splitlines():
        if line.startswith('VmRSS:'):
            return int(line.split()[1]) / 1024
    raise RuntimeError('This acceptance command requires Linux /proc')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', required=True)
    parser.add_argument('--objects', type=int, default=5000)
    args = parser.parse_args()
    settings = RunSettings(4, 86400, 3, 1)
    with serve_fixture('large') as (url, fixture, calls, _):
        session = Session(url, retries=3)
        session.login('invented-operator', 'invented-password', 'Local Users')
        inventory = Inventory(session.client)
        # An explicitly chosen fixture scope, not a production selection preset.
        objects = inventory.search(kind='StorageVolume')[:args.objects]
        assert len(objects) == args.objects
        metrics, _, error = inventory.fields(objects[0])
        assert error is None
        selected = metrics[0]
        key = selected['keys'][0]
        metric = {**selected, 'keys': [key]}
        plans = [ExportPlan(obj, (metric,), (), EPOCH_MS-30*86400000, EPOCH_MS, 'NONE', None,
                            args.directory, 'scale', manifest=True) for obj in objects]
        print(json.dumps({'estimate': estimate(plans, settings), 'settings': asdict(settings),
                          'baseline_rss_mib': rss_mib(), 'key': key}), flush=True)
        run = ScaleRun.create(session.client, plans, settings)
        start = time.monotonic()
        snapshots = []
        def progress(value):
            # The HTTP harness's call log is test instrumentation, not app memory.
            # Bound it during this long acceptance run.
            calls.clear()
            if value.completed % 250 == 0 or value.completed == value.total:
                snapshot = {'completed': value.completed, 'samples': value.samples,
                            'rss_mib': rss_mib(), 'elapsed': round(time.monotonic()-start, 3)}
                snapshots.append(snapshot)
                print(json.dumps(snapshot), flush=True)
        result = run.run(session.client, progress=progress)
        elapsed = time.monotonic() - start
        sample_count = result.files['metrics.csv']['rows']
        expected = args.objects * 30 * 24 * 12  # Native five-minute fixture cadence.
        assert sample_count == expected, (sample_count, expected)
        assert result.status == 'COMPLETE'
        assert result.files['coverage.csv']['rows'] == args.objects
        assert all(row['outcome'] == 'returned' and row['samples'] == 8640 for row in run.coverage(latest=True))
        # Independently count emitted fixture records and verify the packaged hash.
        verification_start = time.monotonic()
        digest, line_count = hashlib.sha256(), 0
        with zipfile.ZipFile(result.path) as archive, archive.open('metrics.csv') as data:
            while chunk := data.read(1 << 20):
                digest.update(chunk)
                line_count += chunk.count(b'\n')
        assert line_count - 1 == expected
        assert digest.hexdigest() == result.files['metrics.csv']['sha256']
        verification_seconds = time.monotonic() - verification_start
        warm = [s['rss_mib'] for s in snapshots[1:]]
        # Constant-window memory: no linear accumulation of millions of samples.
        assert not warm or max(warm) - min(warm) < 64, warm
        print(json.dumps({'result': asdict(result), 'elapsed_seconds': elapsed,
                          'samples_per_second': sample_count / elapsed,
                          'objects_per_second': args.objects / elapsed,
                          'peak_rss_mib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
                          'verification_seconds': verification_seconds, 'verified_csv_rows': line_count - 1,
                          'history_calls': fixture.history_calls, 'retry_count': session.client.retry_count,
                          'rss_spread_after_warmup_mib': max(warm)-min(warm) if warm else 0}), flush=True)
        run.close()
        session.logout()


if __name__ == '__main__':
    main()
