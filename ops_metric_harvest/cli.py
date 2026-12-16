"""Launch the window, validate an offline recipe, or run headless cluster exports."""
import argparse
from getpass import getpass
import json
import os
from pathlib import Path
import sys

from ops_metric_harvest.oie_contract import validate_recipe
from ops_metric_harvest.version import __version__


def _plain_http_allowed(server: str) -> bool:
    """The GUI's rule: plain HTTP only for loopback, HTTPS everywhere else."""
    from urllib.parse import urlsplit
    parsed = urlsplit(server if '://' in server else 'https://' + server)
    return parsed.scheme == 'https' or (parsed.scheme == 'http'
                                        and parsed.hostname in ('127.0.0.1', 'localhost', '::1'))


def _connect(args):
    """Log in from the command line: user, password from an env var or a prompt."""
    from ops_metric_harvest.client import OpsClient, OpsClientError
    from ops_metric_harvest.oie_scope import failure_line

    if not _plain_http_allowed(args.server):
        # Refused before any request is sent: sign-in credentials must never
        # travel over plain HTTP to a non-loopback server.
        print("HTTPS is required for VCF Operations; plain HTTP is allowed only "
              "for loopback.", file=sys.stderr)
        return None
    password = None
    if args.password_env:
        password = os.environ.get(args.password_env)
        if password is None:
            print(f"Environment variable {args.password_env} is not set.", file=sys.stderr)
            return None
    user = args.user or input("User name: ").strip()
    if not user:
        print("A user name is required.", file=sys.stderr)
        return None
    if password is None:
        password = getpass("Password: ")
    # Kept in memory only, never in a file: the run redacts it - and the token
    # the server issues - out of anything it writes. The user name rides along
    # so a re-sign-in needs no prompt and no file either.
    args._sign_in_password = password
    args._sign_in_user = user
    client = OpsClient(args.server,
                       verify=not getattr(args, 'insecure', False),
                       ca_bundle=getattr(args, 'ca_bundle', None))
    try:
        client.login(user, password, args.auth_source)
    except OpsClientError as exc:
        status = getattr(exc, 'status', None)
        if status in (401, 403):
            # A rejected sign-in is one line: the status and the step, never
            # the server's response body.
            print(f"HTTP {status} on {getattr(exc, 'method', 'POST')} "
                  f"{getattr(exc, 'path', '/auth/token/acquire')}: sign-in failed",
                  file=sys.stderr)
        else:
            print(failure_line(exc), file=sys.stderr)
        return None
    return client


def _print_table(rows, headers):
    widths = [max(len(str(row[i])) for row in [headers] + rows) if rows else len(headers[i])
              for i in range(len(headers))]
    print("  ".join(str(h).ljust(widths[i]) for i, h in enumerate(headers)))
    for row in rows:
        print("  ".join(str(value).ljust(widths[i]) for i, value in enumerate(row)))


def _clusters(args):
    from ops_metric_harvest.client import OpsClientError
    from ops_metric_harvest.oie_headless import (ClusterSelectorError, list_clusters,
                                                 write_clusters_csv)
    from ops_metric_harvest.oie_scope import failure_line

    client = _connect(args)
    if client is None:
        return 1
    try:
        clusters = list_clusters(client)
        if not clusters:
            print("Operations holds no VMWARE clusters.")
            return 0
        _print_table([[c.vcenter_name, c.cluster_name, c.mo_id, c.resource_id] for c in clusters],
                     ["vCenter", "Cluster", "Object ID", "Operations resource ID"])
        if args.csv:
            write_clusters_csv(args.csv, clusters)
            print(f"Wrote {len(clusters)} rows to {args.csv}")
        return 0
    except ClusterSelectorError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except OpsClientError as exc:
        # A failed request is one line - status and query, never a body.
        print(failure_line(exc), file=sys.stderr)
        return 1
    finally:
        client.release_token()


def _clear_stale_scope_files(directory, names=('relationships.csv', 'roots.csv',
                                               'vm-crosswalk.csv', 'provenance.json')):
    """Remove the previous run's scope files before a new walk starts.

    A failed rerun must never pair fresh CSVs with an old COMPLETE
    provenance.json, so the old record goes before any request is sent.
    ``run`` only clears the files it writes itself (its scope tables now
    live in its own run folder), so a `scope` command's loose files survive.
    """
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        return
    for name in names:
        try:
            os.unlink(os.path.join(directory, name))
        except OSError:
            pass


def _write_failed_provenance(args, selectors, note, sign_ins=None):
    """A provenance.json that says FAILED, for a run that never completed.

    The record is named for the run (``STEM.provenance.json``): a failed run
    never overwrites another run's record in the shared OUT. ``sign_ins`` is
    the run's sign-in count when it has one - a failed run records the
    sign-ins it made, the first one included, exactly as a finished run's
    provenance does.
    """
    from ops_metric_harvest.oie_headless import write_provenance
    # `run` names the record for itself; `scope` has no --name and keeps the
    # plain provenance.json.
    stem = getattr(args, "name", None)
    record = {
        "tool_version": __version__,
        "server": args.server,
        "operations": None,
        "selectors": list(selectors),
        "clusters": [],
        "scope_status": "FAILED",
        "scope_details": [note],
        "failed_clusters": [],
        "inferred_hosts": [],
        "objects": [],
    }
    if sign_ins is not None:
        record["sign_ins"] = sign_ins
    write_provenance(args.out, record,
                     file_name=f'{stem}.provenance.json' if stem else 'provenance.json')


def _scope(args):
    from ops_metric_harvest.client import OpsClientError
    from ops_metric_harvest.oie_headless import (ClusterSelectorError, choose_clusters,
                                                 cluster_inventory, resolve_from,
                                                 scope_provenance, walk_scope, write_provenance)
    from ops_metric_harvest.oie_scope import failure_line

    selectors = list(args.cluster or [])
    _clear_stale_scope_files(args.out)
    client = _connect(args)
    if client is None:
        _write_failed_provenance(args, selectors, "sign-in failed")
        return 1
    try:
        inventory, payloads = cluster_inventory(client)
        if selectors:
            clusters = resolve_from(inventory, selectors)
        else:
            if not sys.stdin.isatty():
                print("No --cluster given and no terminal to pick from.", file=sys.stderr)
                _write_failed_provenance(args, selectors, "no clusters selected")
                return 1
            clusters = choose_clusters(inventory)
            if not clusters:
                print("No clusters selected.", file=sys.stderr)
                _write_failed_provenance(args, selectors, "no clusters selected")
                return 1
        prepared = walk_scope(client, clusters, payloads, args.out)
        write_provenance(args.out, scope_provenance(client, clusters, selectors, prepared))
        if prepared["scope_status"] != "COMPLETE":
            # A failed scope query never lets the run claim COMPLETE: exactly
            # one stderr line per failed cluster - no detail lines, no
            # traceback, no body.
            for label in prepared["failed_clusters"]:
                print(f"Scope incomplete for {label}", file=sys.stderr)
        print(f"{prepared['scope_status']} · {args.out}")
        return 0 if prepared["scope_status"] == "COMPLETE" else 1
    except ClusterSelectorError as exc:
        print(str(exc), file=sys.stderr)
        _write_failed_provenance(args, selectors, str(exc))
        return 1
    except OpsClientError as exc:
        # A failed request - at inventory or scope - is one line: status and
        # query, never a body and never a traceback. The record says FAILED.
        note = failure_line(exc)
        print(note, file=sys.stderr)
        _write_failed_provenance(args, selectors, note)
        return 1
    finally:
        client.release_token()


def _redact(value, secrets):
    """Every occurrence of any secret inside any string value becomes
    [REDACTED]; the implementation lives with the batch module, next to the
    statkeys cache that shares it."""
    from ops_metric_harvest.oie_batch import redact_secrets
    return redact_secrets(value, secrets)


def _build_relogin(client, args, secrets, sign_ins):
    """The run's re-sign-in callback, from the client and the credentials the
    first sign-in already held: no prompt and no file.

    A refusal by the server raises and the caller treats it as the expiry it
    was meant to heal. The new token joins the run's secrets - the old one
    stays, so anything written before the re-sign-in redacts it too - and the
    counter counts every sign-in, the first one included.
    """
    def re_sign_in():
        client.login(args._sign_in_user, args._sign_in_password, args.auth_source)
        token = getattr(client, 'token', None)
        if token and token not in secrets:
            secrets.append(token)
        sign_ins[0] += 1
        # One line per re-sign-in - and nothing that identifies the user,
        # the password or either token.
        print('Session expired; signed in again.')
    return re_sign_in


def _run(args):
    """Walk the scope, plan the batch, and fetch every unit: the headless run."""
    import time
    from typing import List
    from ops_metric_harvest.client import OpsClientError, SessionExpiredError
    from ops_metric_harvest.oie_batch import (build_coverage, build_plan,
                                              check_wildcard_key, discover_stat_keys,
                                              load_metric_fields, package_run,
                                              run_metric_units, run_property_units)
    from ops_metric_harvest.oie_csv import TableWriter
    from ops_metric_harvest.oie_headless import (ClusterSelectorError, choose_clusters,
                                                 cluster_inventory, resolve_from,
                                                 scope_provenance, walk_scope, write_provenance)
    from ops_metric_harvest.oie_scope import failure_line

    # Finding 12: the run clock starts here, before any preflight and any
    # sign-in; the manifest records it next to when the last unit finished.
    run_started_at = int(time.time() * 1000)
    out, stem = args.out, args.name
    # Finding 8: a day count outside 1..366 is a one-line error before
    # anything happens - sign-in included.
    if not 1 <= args.days <= 366:
        print('--days must be between 1 and 366.', file=sys.stderr)
        return 1
    # Finding 10: the writer's stem rule refuses some names; a refused stem
    # is a usage error, caught before sign-in like every other one.
    from ops_metric_harvest.oie_export import _STEM
    if not _STEM.fullmatch(stem):
        print(f'stem {stem!r}: use letters, digits, dot, dash, underscore and space only',
              file=sys.stderr)
        return 1
    # Step 3.1: the metrics file is read before signing in, and an existing
    # output - a previous ZIP of any status or a run folder - is refused.
    try:
        fields = load_metric_fields(args.metrics)
    except (OSError, ValueError) as exc:
        print(str(exc).splitlines()[0], file=sys.stderr)
        return 1
    # Finding 4: every key is checked against the coverage contract before
    # sign-in, so a formula-leading key never reaches a written coverage.csv.
    from ops_metric_harvest.oie_csv import format_row
    for kind in sorted(fields):
        for key in fields[kind]:
            try:
                format_row('coverage.csv', {"pass": 1,
                                            "object_id": "00000000-0000-4000-8000-000000000000",
                                            "field_type": "metric", "field_key": key,
                                            "outcome": "empty"})
            except (ValueError, TypeError) as exc:
                print(f'The metrics file holds an invalid stat key for {kind}: {exc}',
                      file=sys.stderr)
                return 1
    # Batch part 4: the properties file is read and its keys checked with the
    # same contract check, before any folder is created or sign-in happens.
    property_fields = None
    if args.properties:
        try:
            property_fields = load_metric_fields(args.properties, keys_header='propertyKeys')
        except (OSError, ValueError) as exc:
            print(str(exc).splitlines()[0], file=sys.stderr)
            return 1
        for kind in sorted(property_fields):
            for key in property_fields[kind]:
                try:
                    check_wildcard_key(key)  # a malformed wildcard is a usage error, by name
                    format_row('coverage.csv', {"pass": 1,
                                                "object_id": "00000000-0000-4000-8000-000000000000",
                                                "field_type": "property", "field_key": key,
                                                "outcome": "empty"})
                except (ValueError, TypeError) as exc:
                    print(f'The properties file holds an invalid property key for {kind}: {exc}',
                          file=sys.stderr)
                    return 1
    from ops_metric_harvest.oie_export import INCOMPLETE_SUFFIX
    # The resume flag: `--resume` finishes an unfinished run in OUT. With no
    # frozen plan to finish it is a usage error - caught before sign-in, like
    # every other one, and it exits 2 to tell a usage error from a failed run.
    resume = bool(getattr(args, 'resume', False))
    run_path = os.path.join(out, f'{stem}.run')
    if resume and not os.path.isfile(os.path.join(run_path, 'plan.json')):
        print(f'nothing to resume: {out}/{stem}.run has no plan.json.', file=sys.stderr)
        return 2
    for name in (f'{stem}.zip', f'{stem}-PARTIAL.zip', f'{stem}-CANCELLED.zip',
                 *(() if resume else (stem + INCOMPLETE_SUFFIX,))):
        # lexists, not exists: a dangling symlink named STEM.zip still names
        # a path the package would publish over, so it refuses the run.
        if os.path.lexists(os.path.join(out, name)):
            print(f'{out}/{name} already exists; the run would overwrite it.', file=sys.stderr)
            return 1
    if os.path.exists(run_path):
        if not resume:
            # An existing run folder always refuses a fresh run: it may hold
            # fetched data from another run in the shared OUT, and nothing is
            # ever deleted here. A FAILED provenance.json is simply
            # overwritten. `--resume` is how such a folder is finished.
            print(f'{out}/{stem}.run already exists; the run would overwrite it.', file=sys.stderr)
            return 1
    try:
        os.makedirs(out, exist_ok=True)
    except OSError as exc:
        print(str(exc).splitlines()[0], file=sys.stderr)
        return 1
    selectors = list(args.cluster or [])
    run_dir = os.path.join(out, f'{stem}.run')
    client = _connect(args)
    if client is None:
        # Finding 9: as `scope` does, a sign-in failure still records FAILED.
        # No run folder exists yet: a failed attempt blocks no retry. The
        # record counts the sign-ins the run made: none.
        _write_failed_provenance(args, selectors, 'sign-in failed', sign_ins=0)
        return 1
    # The run's one sign-in per expiry: held credentials, no prompt, and the
    # count that every provenance record - FAILED or packaged - carries.
    sign_ins = [1]
    try:
        # Finding 3: the server may reflect credentials back in its metadata.
        # Neither the password nor the held token survives into any file.
        secrets = [s for s in (getattr(client, 'token', None),
                               getattr(args, '_sign_in_password', None)) if s]
        re_sign_in = _build_relogin(client, args, secrets, sign_ins)
        inventory, payloads = cluster_inventory(client)
        if selectors:
            clusters = resolve_from(inventory, selectors)
        else:
            if not sys.stdin.isatty():
                print('No --cluster given and no terminal to pick from.', file=sys.stderr)
                return 1
            clusters = choose_clusters(inventory)
            if not clusters:
                print('No clusters selected.', file=sys.stderr)
                return 1
        # Reserving the run folder comes after sign-in and cluster selection
        # (so a failure before them leaves no folder to block a retry) and
        # before ANY scope file in DIR is written or deleted: a second
        # concurrent run still dies here at the door.
        try:
            os.makedirs(run_dir)
        except FileExistsError:
            print(f'{out}/{stem}.run already exists; the run would overwrite it.', file=sys.stderr)
            return 1
        except OSError as exc:
            print(str(exc).splitlines()[0], file=sys.stderr)
            return 1
        _clear_stale_scope_files(out, names=(f'{stem}.vm-crosswalk.csv',
                                             f'{stem}.provenance.json'))
        prepared = walk_scope(client, clusters, payloads, out,
                              tables_directory=os.path.join(run_dir, 'scope'),
                              crosswalk_name=f'{stem}.vm-crosswalk.csv')
        write_provenance(out, _redact(scope_provenance(client, clusters, selectors, prepared),
                                      secrets),
                         file_name=f'{stem}.provenance.json')
        if prepared['scope_status'] != 'COMPLETE':
            for label in prepared['failed_clusters']:
                print(f'Scope incomplete for {label}', file=sys.stderr)
        # Step 3.3: the plan is written once, next to the units it names.
        os.makedirs(os.path.join(run_dir, 'units'))
        plan = build_plan(prepared['object_details'], fields, int(time.time() * 1000),
                          days=args.days, property_fields=property_fields)
        plan['server'], plan['tool_version'] = client.server, __version__
        with open(os.path.join(run_dir, 'plan.json'), 'w', encoding='utf-8') as handle:
            json.dump(_redact(plan, secrets), handle, sort_keys=True)
            handle.write('\n')

        def on_progress(number, total):
            if number % 10 == 0:
                print(f'Fetched {number} of {total} units.')

        # Batch part 3, step 2: the plan is frozen, so discovery runs once per
        # object that appears in a metric unit, before any unit is fetched.
        planned_objects: List[str] = []
        for unit in plan['units']:
            for object_id in unit['objects']:
                if object_id not in planned_objects:
                    planned_objects.append(object_id)
        discovered = 0
        # Rule 3's guard here too: a discovery replay that returns nothing
        # completes no object, so the next expiry earns no sign-in - the
        # expiry travels on to the run's failure handling as it always did.
        earned = True
        for object_id in planned_objects:
            try:
                keys = discover_stat_keys(client, object_id, run_dir, secrets=secrets)
            except SessionExpiredError as expiry:
                # The same treatment a unit gets: one sign-in and one replay
                # of THIS object's discovery request. A refusal by the server
                # must not replace the expiry - the run reports the ORIGINAL
                # expired request, exactly as a run without relogin did. A
                # replay that expires again travels on to the run's failure
                # handling the same way.
                if not earned:
                    raise
                try:
                    re_sign_in()
                except Exception:
                    raise expiry from None
                earned = False
                keys = discover_stat_keys(client, object_id, run_dir, secrets=secrets)
            if keys is not None:
                discovered += 1
                earned = True
        summary = run_metric_units(client, plan, os.path.join(run_dir, 'units'),
                                   progress=on_progress, relogin=re_sign_in)
        # Batch part 4: the property units are fetched after every metric
        # unit, into the same units folder; their errors join the tally's.
        # Finding 5: when the metric phase stopped on a session expiry the
        # session is gone - no property unit is requested at all.
        if any(cause == "expired" for cause in summary["errors"].values()):
            prop_units = plan.get("prop_units") or []
            prop_summary = {"done": 0, "failed": 0, "not_attempted": len(prop_units),
                            "errors": {unit["id"]: "expired" for unit in prop_units}}
        else:
            prop_summary = run_property_units(client, plan, os.path.join(run_dir, 'units'),
                                              secrets=secrets, relogin=re_sign_in)
        summary['done'] += prop_summary['done']
        summary['failed'] += prop_summary['failed']
        summary['not_attempted'] += prop_summary['not_attempted']
        summary['errors'].update(prop_summary['errors'])
        # The last unit has finished here: the manifest records the moment.
        run_finished_at = int(time.time() * 1000)
        print(f"units: {summary['done']} done, {summary['failed']} failed, "
              f"{summary['not_attempted']} not attempted; samples: {summary['samples']}"
              f"; discovery: {discovered} ok, {len(planned_objects) - discovered} failed")
        # Batch part 3, step 4: one coverage row per planned (object, key) pair,
        # written through the contract's writer, then its tally.
        rows = build_coverage(plan, os.path.join(run_dir, 'units'), run_dir, summary['errors'])
        writer = TableWriter("coverage.csv", os.path.join(run_dir, 'coverage.csv'))
        for row in rows:
            writer.write(**row)
        writer.close()
        outcomes = {"returned": 0, "empty": 0, "unsupported": 0, "failed": 0, "denied": 0}
        for row in rows:
            outcomes[row["outcome"]] += 1
        print(f"coverage: {outcomes['returned']} returned, {outcomes['empty']} empty, "
              f"{outcomes['unsupported']} unsupported, {outcomes['failed']} failed, "
              f"{outcomes['denied']} denied")
        # The finished run is packaged into the deliverable ZIP through the
        # existing ExportWriter - pure disk work, no further server contact.
        # A packaging raise is a one-line cause and exit 1; the run folder
        # stays exactly as it was.
        expired = any(cause == 'expired' for cause in summary['errors'].values())
        try:
            result = package_run(out, stem, plan, prepared, selectors, rows,
                                 expired=expired, secrets=secrets,
                                 run_started_at=run_started_at,
                                 run_finished_at=run_finished_at,
                                 sign_ins=sign_ins[0])
        except Exception as exc:
            # Finding 8: a raise with an empty message still prints one line -
            # the exception's class name - never a traceback.
            lines = str(exc).splitlines()
            print(lines[0] if lines and lines[0] else exc.__class__.__name__, file=sys.stderr)
            return 1
        print(f'packaged: {result.path} ({result.status})')
        # Step 3.6, step 4: exit 0 only on a complete scope with no failed or
        # denied row; empty and unsupported rows are findings, not failures.
        complete = prepared['scope_status'] == 'COMPLETE'
        return 0 if complete and outcomes["failed"] == 0 and outcomes["denied"] == 0 else 1
    except ClusterSelectorError as exc:
        print(str(exc), file=sys.stderr)
        # Finding 9: the record says FAILED, exactly as `scope` does, and
        # counts the sign-ins the run made.
        _write_failed_provenance(args, selectors, str(exc), sign_ins=sign_ins[0])
        return 1
    except OpsClientError as exc:
        note = failure_line(exc)
        print(note, file=sys.stderr)
        _write_failed_provenance(args, selectors, note, sign_ins=sign_ins[0])
        return 1
    finally:
        client.release_token()


def main(argv=None):
    parser = argparse.ArgumentParser(description='Operations Inventory Explorer')
    parser.add_argument('--version', action='version', version=__version__)
    sub = parser.add_subparsers(dest='command')
    gui = sub.add_parser('gui', help='Open Operations Inventory Explorer')
    gui.add_argument('--theme', choices=['light', 'dark'], default='light')
    gui.add_argument('--screenshot')
    recipe = sub.add_parser('recipe-check', help='Check a recipe offline')
    recipe.add_argument('path')
    clusters = sub.add_parser('clusters', help='List the clusters Operations holds',
                              allow_abbrev=False)
    clusters.add_argument('--server', required=True, help='VCF Operations server address')
    clusters.add_argument('--auth-source', help='Authentication source name')
    clusters.add_argument('--user', help='User name; prompted when missing')
    clusters.add_argument('--password-env', help='Read the password from this environment variable')
    clusters.add_argument('--csv', help='Also write the listing to this CSV file')
    clusters.add_argument('--ca-bundle', metavar='FILE',
                          help='Trust this CA bundle file for the server certificate')
    clusters.add_argument('--insecure', action='store_true',
                          help='Skip TLS certificate checks (one warning on stderr)')
    scope = sub.add_parser('scope', help='Walk cluster scope into an output folder',
                           allow_abbrev=False)
    scope.add_argument('--server', required=True, help='VCF Operations server address')
    scope.add_argument('--auth-source', help='Authentication source name')
    scope.add_argument('--user', help='User name; prompted when missing')
    scope.add_argument('--password-env', help='Read the password from this environment variable')
    scope.add_argument('--out', required=True, help='Output folder')
    scope.add_argument('--cluster', action='append',
                       help='Resource ID, vcenter/cluster or vcenter/object ID; repeatable')
    scope.add_argument('--ca-bundle', metavar='FILE',
                      help='Trust this CA bundle file for the server certificate')
    scope.add_argument('--insecure', action='store_true',
                      help='Skip TLS certificate checks (one warning on stderr)')
    run = sub.add_parser('run', help='Walk scope, plan and fetch metric batches',
                         allow_abbrev=False)
    run.add_argument('--server', required=True, help='VCF Operations server address')
    run.add_argument('--auth-source', help='Authentication source name')
    run.add_argument('--user', help='User name; prompted when missing')
    run.add_argument('--password-env', help='Read the password from this environment variable')
    run.add_argument('--ca-bundle', metavar='FILE',
                     help='Trust this CA bundle file for the server certificate')
    run.add_argument('--insecure', action='store_true',
                     help='Skip TLS certificate checks (one warning on stderr)')
    run.add_argument('--out', required=True, help='Output folder')
    run.add_argument('--metrics', required=True, metavar='FILE',
                     help='CSV headed ResourceKind,statKeys listing what to fetch')
    run.add_argument('--properties', metavar='FILE',
                     help='CSV headed ResourceKind,propertyKeys listing latest properties to fetch')
    run.add_argument('--cluster', action='append',
                     help='Resource ID, vcenter/cluster or vcenter/object ID; repeatable')
    run.add_argument('--days', type=int, default=30, help='Days of history to fetch')
    run.add_argument('--name', default='harvest',
                     help='Stem for the run folder and future ZIP names')
    run.add_argument('--resume', action='store_true',
                     help='Finish the unfinished run in OUT: fetch only the units '
                          'without a sidecar, then package as a normal run does')
    args = parser.parse_args(argv)
    if args.command == 'recipe-check':
        try:
            errors = validate_recipe(json.loads(Path(args.path).read_text(encoding='utf-8')))
        except (OSError, ValueError) as exc:
            errors = [str(exc)]
        if errors:
            print('\n'.join(errors), file=sys.stderr)
            return 1
        print('Recipe valid')
        return 0
    if args.command == 'clusters':
        return _clusters(args)
    if args.command == 'scope':
        return _scope(args)
    if args.command == 'run':
        return _run(args)
    from ops_metric_harvest.gui.app import run_gui
    return run_gui(theme=getattr(args, 'theme', 'light'), screenshot=getattr(args, 'screenshot', None))


if __name__ == '__main__':
    sys.exit(main())
