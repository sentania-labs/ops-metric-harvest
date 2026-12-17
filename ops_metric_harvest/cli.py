"""Launch the window, validate an offline recipe, or run headless cluster exports."""
import argparse
from getpass import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import uuid

from ops_metric_harvest.oie_contract import validate_recipe
from ops_metric_harvest.version import __version__

# Fix 7 (finding 1): the shapes the planner's unit ids and the inventory's
# object ids always have. A resume refuses a saved-plan id outside them:
# slashes, a leading dot or an empty id can name no path the planner made.
_UNIT_ID = re.compile(r'metrics-\d{4}-\d{2}-\d{2}-[A-Za-z0-9_-]+-\d{3}'
                      r'|props[w]?-[A-Za-z0-9_-]+-\d{3}')
_OBJECT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')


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


def _file_digest(path):
    """The sha256 of one file's bytes, read in 64 KiB chunks."""
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _digest_text(text):
    """The sha256 of one string's UTF-8 bytes."""
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _selectors_digest(selectors):
    """The plan-recorded digest of the selection as given: the canonical
    JSON of the raw list, so a resume compares it BEFORE sign-in, with no
    redaction and no server in the loop."""
    return _digest_text(json.dumps(list(selectors or []), sort_keys=True))


def _resume_problems(args, plan):
    """The frozen inputs a resume must match, checked before sign-in: one
    line per mismatched argument, naming it. Fix 4 (finding 3): a field the
    plan does not record is a refusal that names it, never a silent skip -
    an old plan cannot be checked and does not resume."""
    problems = []
    # Fix 3 (finding 10): the server is compared in its NORMALIZED form, the
    # same one the client froze into the plan, so a trailing slash or the
    # /suite-api/api suffix on the command line always matches.
    from ops_metric_harvest.client import normalize_server
    if 'server' not in plan:
        problems.append('the frozen plan does not record --server; start a fresh run.')
    elif normalize_server(args.server) != plan['server']:
        problems.append('--server does not match the frozen plan; start a fresh run.')
    if 'days' not in plan:
        problems.append('the frozen plan does not record --days; start a fresh run.')
    elif plan['days'] != args.days:
        problems.append('--days does not match the frozen plan; start a fresh run.')
    # Fix 2 (finding 2): --no-properties is compared with the plan in BOTH
    # directions: a plan that ran the phase cannot resume with the flag, and
    # a plan that skipped it cannot resume without it.
    if 'properties_source' in plan:
        skipped = plan['properties_source'] == 'none'
        if bool(getattr(args, 'no_properties', False)) != skipped:
            problems.append('--no-properties does not match the frozen plan; '
                            'start a fresh run.')
    # Rule 3: each input's digest is compared against the bytes the plan
    # froze - a user file on disk, or, when the plan used a shipped list, the
    # list THIS tool ships. A named flag against the wrong origin, a missing
    # file, or a changed shipped list is one line naming the flag.
    from ops_metric_harvest import defaults
    for flag, path, key, source_key, reader, label in (
            ('--metrics', args.metrics, 'metrics_sha256', 'metrics_source',
             defaults.read_metrics, 'shipped metrics list'),
            ('--properties', args.properties, 'properties_sha256', 'properties_source',
             defaults.read_properties, 'shipped properties list')):
        if key not in plan:
            problems.append(f'the frozen plan does not record the {flag} digest; '
                            'start a fresh run.')
            continue
        if source_key not in plan:
            problems.append(f'the frozen plan does not record {source_key}; '
                            'start a fresh run.')
            continue
        source = plan[source_key]
        if source == 'none':
            if path:
                problems.append(f'{flag} names a file but the frozen plan skipped '
                                'that phase; start a fresh run.')
            continue
        if source == 'shipped':
            if path:
                problems.append(f'{flag} names a file but the frozen plan used '
                                f'the {label}; start a fresh run.')
                continue
            try:
                digest = hashlib.sha256(reader()).hexdigest()
            except Exception:
                problems.append(f'{flag}: the {label} cannot be read; '
                                'start a fresh run.')
                continue
            if digest != plan[key]:
                problems.append(f'{flag}: the {label} changed since the plan was '
                                'frozen; start a fresh run.')
            continue
        try:
            digest = _file_digest(path) if path else None
        except OSError:
            problems.append(f'{flag}: the file cannot be read; start a fresh run.')
            continue
        if digest != plan[key]:
            problems.append(f'{flag} does not match the frozen plan; start a fresh run.')
    # Fix 2 (finding 6): the selection is compared through the digest the
    # plan froze - before sign-in, like every other comparison.
    if 'selectors_sha256' not in plan:
        problems.append('the frozen plan does not record the --cluster selection; '
                        'start a fresh run.')
    elif plan['selectors_sha256'] != _selectors_digest(args.cluster):
        problems.append('--cluster does not match the frozen plan; start a fresh run.')
    if 'run_started_at' not in plan:
        problems.append('the frozen plan does not record run_started_at; '
                        'start a fresh run.')
    if 'plan_id' not in plan:
        problems.append('the frozen plan does not record plan_id; start a fresh run.')
    if 'tool_version' not in plan:
        problems.append('the frozen plan does not record the tool version; '
                        'start a fresh run.')
    elif str(plan['tool_version']).split('.')[0] != __version__.split('.')[0]:
        problems.append('the tool changed version family since the plan was frozen; '
                        'start a fresh run.')
    return problems


def _source_label(source, file_name, version):
    """Rule 4: which list a phase used, for the manifest and the provenance -
    the shipped list names this tool's version; a user file names its BASE
    name, never its full path."""
    if source == 'shipped':
        return f'shipped (tool {version})'
    if source == 'user':
        return os.path.basename(file_name or '') or 'user file'
    return 'none'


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
    from ops_metric_harvest.client import OpsClientError, SessionExpiredError
    from ops_metric_harvest.oie_batch import (build_coverage, build_plan,
                                              check_wildcard_key, clear_temp_files,
                                              clear_unit_files, discover_stat_keys,
                                              load_metric_fields, package_run,
                                              run_metric_units, run_property_units,
                                              unit_is_done, unit_sidecar)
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
    # Rule 1: the two property flags are opposites - --properties names a
    # file, --no-properties skips the phase. Both together is a usage error,
    # caught before sign-in like every other one.
    if getattr(args, 'no_properties', False) and args.properties:
        print('--no-properties and --properties contradict each other; give one.',
              file=sys.stderr)
        return 1
    from ops_metric_harvest.oie_export import INCOMPLETE_SUFFIX
    # The resume flag: `--resume` finishes an unfinished run in OUT. With no
    # frozen plan to finish it is a usage error - caught before sign-in, like
    # every other one, and it exits 2 to tell a usage error from a failed run.
    # Fix 2 (finding 11): the plan check comes FIRST, before any input file
    # is read: a resume with no plan says nothing to resume even when the
    # metrics file is missing too.
    resume = bool(getattr(args, 'resume', False))
    run_path = os.path.join(out, f'{stem}.run')
    if resume and not os.path.isfile(os.path.join(run_path, 'plan.json')):
        print(f'nothing to resume: {out}/{stem}.run has no plan.json.', file=sys.stderr)
        return 2
    if resume:
        # Fix 7 (finding 1): a symlink anywhere on the resume's write path
        # would send cleanup and packaging somewhere else - refuse before
        # sign-in: STEM.run itself, or its units, statkeys or scope folder.
        for sub in (run_path, os.path.join(run_path, 'units'),
                    os.path.join(run_path, 'statkeys'), os.path.join(run_path, 'scope')):
            if os.path.islink(sub):
                print(f'refusing to resume: {sub} is a symlink; '
                      'a resume never writes through one.', file=sys.stderr)
                return 2
    # Step 3.1: the metrics list is read before signing in. A resume never
    # reads the input files: _resume_problems checks the digests the plan
    # froze against the bytes on disk - or, for a shipped list, against the
    # list this tool ships.
    from ops_metric_harvest import defaults
    fields, property_fields = None, None
    metrics_digest = properties_digest = None
    # Rule 3: which list each phase used, recorded in the plan so a resume
    # knows whether to re-digest a user file or the list this tool ships.
    metrics_source = 'user' if args.metrics else 'shipped'
    properties_source = ('none' if getattr(args, 'no_properties', False)
                         else ('user' if args.properties else 'shipped'))
    # Rule 4: the base names ride in the plan so the manifest and the
    # provenance can name a user file without a path.
    metrics_file = os.path.basename(args.metrics) if args.metrics else None
    properties_file = os.path.basename(args.properties) if args.properties else None
    if not resume:
        # Rule 1: with no --metrics the run fetches the list shipped inside
        # the package; with --properties (or no --properties and no
        # --no-properties) it fetches the shipped properties list.
        # Fix 5 (finding 9): each input is read ONCE - the bytes parsed are
        # the bytes the plan digests, so an edit between parse and digest
        # can never bind the plan to one content and its digest to another.
        if args.metrics:
            try:
                with open(args.metrics, 'rb') as handle:
                    metrics_bytes = handle.read()
            except OSError as exc:
                print(str(exc).splitlines()[0], file=sys.stderr)
                return 1
        else:
            metrics_bytes = defaults.read_metrics()
        try:
            fields = load_metric_fields(args.metrics or defaults.METRICS, data=metrics_bytes)
        except ValueError as exc:
            print(str(exc).splitlines()[0], file=sys.stderr)
            return 1
        metrics_digest = hashlib.sha256(metrics_bytes).hexdigest()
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
        # Batch part 4: the properties list is read and its keys checked with
        # the same contract check, before any folder is created or sign-in
        # happens. --no-properties is the one way to skip the phase.
        if not getattr(args, 'no_properties', False):
            if args.properties:
                try:
                    with open(args.properties, 'rb') as handle:
                        properties_bytes = handle.read()
                except OSError as exc:
                    print(str(exc).splitlines()[0], file=sys.stderr)
                    return 1
            else:
                properties_bytes = defaults.read_properties()
            try:
                property_fields = load_metric_fields(
                    args.properties or defaults.PROPERTIES, keys_header='propertyKeys',
                    data=properties_bytes)
            except ValueError as exc:
                print(str(exc).splitlines()[0], file=sys.stderr)
                return 1
            properties_digest = hashlib.sha256(properties_bytes).hexdigest()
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
    # Fix 1 (finding 4): a resume refuses only a COMPLETE package - the
    # PARTIAL ZIP a stopped run published is the one package a resume
    # REPLACES, so it no longer refuses the run.
    if resume and os.path.lexists(os.path.join(out, f'{stem}.zip')):
        # Follow-up 4: a COMPLETE package is not a stopped run to finish;
        # the refusal names the file and comes before sign-in.
        print(f'This run is already complete: {stem}.zip exists.', file=sys.stderr)
        return 2
    refused = [f'{stem}.zip', f'{stem}-CANCELLED.zip']
    if not resume:
        refused += [f'{stem}-PARTIAL.zip', stem + INCOMPLETE_SUFFIX]
    for name in refused:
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
    plan = None
    resume_state = None
    if resume:
        # Rule 3: the arguments that shape the plan must match what it froze,
        # checked before sign-in like every other usage error - the plan is
        # local, and a refusal must reach no server.
        try:
            with open(os.path.join(run_path, 'plan.json'), encoding='utf-8') as handle:
                plan = json.load(handle)
        except (OSError, ValueError):
            print(f'nothing to resume: {out}/{stem}.run holds an unreadable plan.json.',
                  file=sys.stderr)
            return 2
        problems = _resume_problems(args, plan)
        if problems:
            for problem in problems:
                print(problem, file=sys.stderr)
            return 2
        # Fix 7 (finding 1): unit ids and object ids read from the saved plan
        # must match the patterns the planner and the inventory always make -
        # an id carrying a slash or a dot-dot could direct cleanup or a
        # statkeys cache write outside the run folder.
        for unit in list(plan.get('units') or []) + list(plan.get('prop_units') or []):
            if not _UNIT_ID.fullmatch(str(unit.get('id') or '')):
                print(f'refusing to resume: the frozen plan holds a unit id the '
                      f'planner never made: {unit.get("id")!r}', file=sys.stderr)
                return 2
            for object_id in unit.get('objects') or []:
                if not _OBJECT_ID.fullmatch(str(object_id)):
                    print(f'refusing to resume: the frozen plan holds an object id '
                          f'the inventory never made: {object_id!r}', file=sys.stderr)
                    return 2
        # Fix 2 (finding 6): the saved scope record is checked here too -
        # before sign-in and before ANYTHING is deleted. A resume packages
        # from this frozen scope, never from a re-walk.
        try:
            with open(os.path.join(run_path, 'scope.json'), encoding='utf-8') as handle:
                prepared = json.load(handle)
        except (OSError, ValueError):
            print(f'nothing to resume: {out}/{stem}.run has no saved scope record.',
                  file=sys.stderr)
            return 2
        # Fix 4 (finding 3): the saved scope record belongs to THIS plan or
        # it refuses - a record restored from another run's folder must not
        # lend its scope to this plan's units.
        if not isinstance(prepared, dict) or prepared.get('plan_id') != plan.get('plan_id'):
            print(f'nothing to resume: {out}/{stem}.run has a saved scope record '
                  'that does not belong to this plan.', file=sys.stderr)
            return 2
        # Rule 9: the ORIGINAL start time the plan froze, when it froze
        # one; a plan without it packages without one.
        frozen_start = plan.get('run_started_at')
        run_started_at = int(frozen_start) if frozen_start is not None else None
        # Rules 4, 5 and 6: every comparison is done and nothing can refuse
        # the resume any more, so the deletions happen here - temp files from
        # the interrupted attempt first, then every unit to fetch again from
        # nothing, then STEM.incomplete left by packaging that died, so the
        # resume's own packaging starts from clean ground.
        units_dir = os.path.join(run_path, 'units')
        leftover = os.path.join(out, stem + INCOMPLETE_SUFFIX)
        if os.path.lexists(leftover):
            try:
                if os.path.isdir(leftover) and not os.path.islink(leftover):
                    shutil.rmtree(leftover)
                else:
                    os.unlink(leftover)
            except OSError as exc:
                print(str(exc).splitlines()[0], file=sys.stderr)
                return 1
        clear_temp_files(units_dir)
        clear_temp_files(os.path.join(run_path, 'statkeys'))
        all_units = list(plan['units']) + list(plan.get('prop_units') or [])
        done_units = [unit for unit in all_units
                      if unit_is_done(unit, units_dir, plan['plan_id'])]
        pending_units = [unit for unit in all_units
                         if not unit_is_done(unit, units_dir, plan['plan_id'])]
        for unit in pending_units:
            clear_unit_files(unit, units_dir)
        # Fix 6 (finding 8): the resume count is incremented and written ATOMICALLY
        # AT THE START of the resume, not after collection - an interrupted resume
        # that never packaged still counts. The write uses a temp file + rename, so
        # a crash mid-write leaves either the old count or the new one, never a half.
        counter_path = os.path.join(run_path, 'resumed')
        try:
            with open(counter_path, encoding='utf-8') as handle:
                times = int(handle.read().strip() or 0)
        except (OSError, ValueError):
            times = 0
        times += 1
        fd, tmp = tempfile.mkstemp(dir=run_path, prefix='resumed.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(f'{times}\n')
            os.replace(tmp, counter_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        resume_state = (prepared, done_units, pending_units, times)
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
        # record counts the sign-ins the run made: none. A resume keeps the
        # original run's record: a failed sign-in overwrites nothing.
        if not resume:
            _write_failed_provenance(args, selectors, 'sign-in failed', sign_ins=0)
        return 1
    # The run's one sign-in per expiry: held credentials, no prompt, and the
    # count that every provenance record - FAILED or packaged - carries.
    sign_ins = [1]
    # Follow-up 3: the count covers the WHOLE run - every sign-in of the
    # original attempt and of each resume. It persists in the run folder the
    # way the resumed count does, so an interrupted attempt's sign-ins still
    # count. A fresh run's first write happens once its run folder exists.
    sign_ins_file = os.path.join(run_dir, 'sign_ins')

    def _persist_sign_ins():
        """The count on disk, atomically: a temp file + rename, like the
        resumed counter. A failure here costs the count's durability, never
        the run - the in-memory count still feeds this process's records."""
        try:
            fd, tmp = tempfile.mkstemp(dir=run_dir, prefix='sign_ins.', suffix='.tmp')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    handle.write(f'{sign_ins[0]}\n')
                os.replace(tmp, sign_ins_file)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError:
            pass

    if resume:
        # This process's sign-in just happened: it adds one to the count the
        # run folder holds (a plan with no count yet: this sign-in is it).
        try:
            with open(sign_ins_file, encoding='utf-8') as handle:
                sign_ins[0] = int(handle.read().strip() or 0) + 1
        except (OSError, ValueError):
            pass
        _persist_sign_ins()
    try:
        # Finding 3: the server may reflect credentials back in its metadata.
        # Neither the password nor the held token survives into any file.
        secrets = [s for s in (getattr(client, 'token', None),
                               getattr(args, '_sign_in_password', None)) if s]
        re_sign_in = _build_relogin(client, args, secrets, sign_ins)
        _inner_re_sign_in = re_sign_in

        def re_sign_in():
            # Follow-up 3: every re-sign-in joins the persisted count too.
            _inner_re_sign_in()
            _persist_sign_ins()

        def on_progress(number, total):
            if number % 10 == 0:
                print(f'Fetched {number} of {total} units.')

        def discover_all(the_plan):
            """Key discovery for every object the plan names, once each.

            Batch part 3, step 2: the plan is frozen, so discovery runs once
            per object that appears in a metric unit, before any unit is
            fetched. A valid statkeys cache answers with no request, so a
            resume whose caches survived asks the server nothing. Rule 3's
            guard here too: a discovery replay that returns nothing completes
            no object, so the next expiry earns no sign-in - the expiry
            travels on to the run's failure handling as it always did.
            """
            planned = []
            for unit in the_plan['units']:
                for object_id in unit['objects']:
                    if object_id not in planned:
                        planned.append(object_id)
            discovered = 0
            earned = True
            for object_id in planned:
                try:
                    keys = discover_stat_keys(client, object_id, run_dir, secrets=secrets)
                except SessionExpiredError as expiry:
                    # The same treatment a unit gets: one sign-in and one
                    # replay of THIS object's discovery request. A refusal by
                    # the server must not replace the expiry - the run reports
                    # the ORIGINAL expired request, exactly as a run without
                    # relogin did. A replay that expires again travels on to
                    # the run's failure handling the same way.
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
            return planned, discovered

        units_dir = os.path.join(run_dir, 'units')
        resumed = None
        if resume:
            # Fix 2: every comparison - the selectors included - and the
            # saved-scope check happened before sign-in, and the temp, unit
            # and packaging-junk cleanup already ran. Rule 2: the frozen plan
            # and the saved scope record are the resumed run's whole world -
            # no inventory, no walk, no re-plan.
            prepared, done_units, pending_units, resumed = resume_state
            # Rule 10: one line names what is done and what is still to fetch.
            print(f'resuming: {len(done_units)} units already done, '
                  f'{len(pending_units)} to fetch.')
            planned_objects, discovered = discover_all(plan)
            summary = run_metric_units(
                client,
                {**plan, 'units': [unit for unit in plan['units']
                                   if not unit_is_done(unit, units_dir, plan['plan_id'])]},
                units_dir, progress=on_progress, relogin=re_sign_in)
            # Batch part 4 and Finding 5, as the fresh run: properties after
            # metrics, and nothing at all when the metric phase stopped on an
            # expiry. Only the units without a sidecar are fetched.
            pending_props = [unit for unit in plan.get('prop_units') or []
                             if not unit_is_done(unit, units_dir, plan['plan_id'])]
            if any(cause == "expired" for cause in summary["errors"].values()):
                prop_summary = {"done": 0, "failed": 0, "not_attempted": len(pending_props),
                                "errors": {unit["id"]: "expired" for unit in pending_props}}
            else:
                prop_summary = run_property_units(client, {**plan, 'prop_units': pending_props},
                                                  units_dir, secrets=secrets,
                                                  relogin=re_sign_in)
            # The units already done join the tally; their rows ride in the
            # sidecars the coverage reads, so only metric units add samples.
            done_ids = {unit['id'] for unit in done_units}
            summary['done'] += len(done_units) + prop_summary['done']
            summary['samples'] += sum(
                int((unit_sidecar(unit, units_dir, plan['plan_id']) or {}).get('rows') or 0)
                for unit in plan['units'] if unit['id'] in done_ids)
            summary['failed'] += prop_summary['failed']
            summary['not_attempted'] += prop_summary['not_attempted']
            summary['errors'].update(prop_summary['errors'])
        else:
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
                print(f'{out}/{stem}.run already exists; the run would overwrite it.',
                      file=sys.stderr)
                return 1
            except OSError as exc:
                print(str(exc).splitlines()[0], file=sys.stderr)
                return 1
            # Follow-up 3: the fresh run's sign-in joins the persisted count
            # now that the run folder holds it.
            _persist_sign_ins()
            _clear_stale_scope_files(out, names=(f'{stem}.vm-crosswalk.csv',
                                                 f'{stem}.provenance.json'))
            # Fix 4 (finding 3): a random id binds this plan to every artifact
            # it leaves behind - the saved scope record and every unit
            # sidecar - so a run folder restored from another run's pieces
            # can never pass a resume's checks.
            plan_id = uuid.uuid4().hex
            prepared = walk_scope(client, clusters, payloads, out,
                                  tables_directory=os.path.join(run_dir, 'scope'),
                                  crosswalk_name=f'{stem}.vm-crosswalk.csv')
            # Rule 4: the provenance says which list each phase used -
            # shipped (naming this tool's version) or the user file's base
            # name, never a path.
            provenance = scope_provenance(client, clusters, selectors, prepared)
            provenance['metrics_source'] = _source_label(metrics_source, metrics_file,
                                                         __version__)
            provenance['properties_source'] = _source_label(properties_source,
                                                            properties_file, __version__)
            write_provenance(out, _redact(provenance, secrets),
                             file_name=f'{stem}.provenance.json')
            # The scope record the run saves for itself: `--resume` packages
            # from this frozen scope, never from a re-walk.
            with open(os.path.join(run_dir, 'scope.json'), 'w', encoding='utf-8') as handle:
                json.dump(_redact({**prepared, 'plan_id': plan_id}, secrets), handle,
                          sort_keys=True)
            if prepared['scope_status'] != 'COMPLETE':
                for label in prepared['failed_clusters']:
                    print(f'Scope incomplete for {label}', file=sys.stderr)
            # Step 3.3: the plan is written once, next to the units it names.
            os.makedirs(units_dir)
            plan = build_plan(prepared['object_details'], fields, int(time.time() * 1000),
                              days=args.days, property_fields=property_fields)
            plan['server'], plan['tool_version'] = client.server, __version__
            # What a resume must be checked against: the plan's own id, the
            # original start time, the selection and the two input files'
            # digests.
            plan['plan_id'] = plan_id
            plan['run_started_at'] = run_started_at
            plan['selectors'] = list(selectors)
            # Fix 2 (finding 6): the selection's digest, so a resume compares
            # it before sign-in - no redaction and no server in the loop.
            plan['selectors_sha256'] = _selectors_digest(selectors)
            # Fix 5 (finding 9): the digests of the bytes the run parsed.
            plan['metrics_sha256'] = metrics_digest
            plan['properties_sha256'] = properties_digest
            # Rule 3: the plan records WHICH list each digest came from, so a
            # resume re-digests the shipped list against this tool - never a
            # user file the plan never named.
            plan['metrics_source'] = metrics_source
            plan['properties_source'] = properties_source
            # Rule 4: the base names, so the manifest can name a user file
            # without a path; null when the phase used the shipped list.
            plan['metrics_file'] = metrics_file
            plan['properties_file'] = properties_file
            with open(os.path.join(run_dir, 'plan.json'), 'w', encoding='utf-8') as handle:
                json.dump(_redact(plan, secrets), handle, sort_keys=True)
                handle.write('\n')
            planned_objects, discovered = discover_all(plan)
            summary = run_metric_units(client, plan, units_dir,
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
                prop_summary = run_property_units(client, plan, units_dir,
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
        rows = build_coverage(plan, units_dir, run_dir, summary['errors'])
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
        # Fix 1 (finding 4): a resume REPLACES a stale PARTIAL package. The
        # writer never overwrites, so the old file steps aside just before
        # packaging and is deleted only once the new package is published -
        # a COMPLETE result leaves the PARTIAL gone; a PARTIAL result again
        # publishes over the freed name. A packaging that fails puts it back.
        stale = os.path.join(out, stem + '-PARTIAL.zip')
        hold = stale + '.superseded'
        moved_aside = False
        if resume and os.path.lexists(stale):
            try:
                if os.path.lexists(hold):
                    os.unlink(hold)  # a crashed earlier resume's own leftover
                os.rename(stale, hold)
                moved_aside = True
            except OSError as exc:
                print(str(exc).splitlines()[0], file=sys.stderr)
                return 1
        try:
            result = package_run(out, stem, plan, prepared, selectors, rows,
                                 expired=expired, secrets=secrets,
                                 run_started_at=run_started_at,
                                 run_finished_at=run_finished_at,
                                 sign_ins=sign_ins[0], resumed=resumed)
        except BaseException as exc:
            if moved_aside:
                try:
                    os.rename(hold, stale)
                except OSError:
                    pass
            if isinstance(exc, KeyboardInterrupt):
                raise
            # Finding 8: a raise with an empty message still prints one line -
            # the exception's class name - never a traceback.
            lines = str(exc).splitlines()
            print(lines[0] if lines and lines[0] else exc.__class__.__name__, file=sys.stderr)
            return 1
        if moved_aside:
            try:
                os.unlink(hold)
            except OSError:
                pass
        print(f'packaged: {result.path} ({result.status})')
        # Step 3.6, step 4: exit 0 only on a complete scope with no failed or
        # denied row; empty and unsupported rows are findings, not failures.
        complete = prepared['scope_status'] == 'COMPLETE'
        return 0 if complete and outcomes["failed"] == 0 and outcomes["denied"] == 0 else 1
    except ClusterSelectorError as exc:
        print(str(exc), file=sys.stderr)
        # Finding 9: the record says FAILED, exactly as `scope` does, and
        # counts the sign-ins the run made. A resume keeps the original
        # run's record: a failed resume overwrites nothing.
        if not resume:
            _write_failed_provenance(args, selectors, str(exc), sign_ins=sign_ins[0])
        return 1
    except OpsClientError as exc:
        note = failure_line(exc)
        print(note, file=sys.stderr)
        if not resume:
            _write_failed_provenance(args, selectors, note, sign_ins=sign_ins[0])
        return 1
    finally:
        client.release_token()


def _write_defaults(args):
    """Rule 5: write the two shipped key lists into --out - no server and no
    sign-in. An existing target is a refusal: one line, exit 2, and NOTHING
    on disk changes, not even the file that did not exist yet.

    Fix 3 (findings 3 and 5): both lists are READ before anything is
    written, publication is exclusive (mode xb), and any failure removes the
    files this call created - a retry always starts clean, and a target that
    appears mid-call is never truncated."""
    from ops_metric_harvest import defaults
    try:
        payloads = [(name, defaults.read(name)) for name in (defaults.METRICS,
                                                              defaults.PROPERTIES)]
    except Exception as exc:
        print(str(exc).splitlines()[0] or f'the shipped list cannot be read: {exc}',
              file=sys.stderr)
        return 1
    for name, _payload in payloads:
        target = os.path.join(args.out, name)
        if os.path.lexists(target):
            print(f'{target} already exists; defaults refuses to overwrite.', file=sys.stderr)
            return 2
    written = []
    current = None
    try:
        os.makedirs(args.out, exist_ok=True)
        for (name, payload) in payloads:
            target = os.path.join(args.out, name)
            current = target
            with open(target, 'xb') as handle:
                handle.write(payload)
            written.append(target)
    except FileExistsError:
        # The exclusive create caught a target that appeared after the
        # check: never truncated, and this call's files do not survive.
        for target in written:
            try:
                os.unlink(target)
            except OSError:
                pass
        print(f'{current} already exists; defaults refuses to overwrite.', file=sys.stderr)
        return 2
    except OSError as exc:
        for target in written:
            try:
                os.unlink(target)
            except OSError:
                pass
        print(str(exc).splitlines()[0], file=sys.stderr)
        return 1
    print(f'Wrote {args.out}/' + f' and {args.out}/'.join(name for name, _ in payloads))
    return 0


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
    run.add_argument('--metrics', metavar='FILE',
                     help='CSV headed ResourceKind,statKeys listing what to fetch; '
                          'the shipped list when absent')
    run.add_argument('--properties', metavar='FILE',
                     help='CSV headed ResourceKind,propertyKeys listing latest properties '
                          'to fetch; the shipped list when absent')
    run.add_argument('--no-properties', action='store_true',
                     help='Skip property fetching entirely')
    run.add_argument('--cluster', action='append',
                     help='Resource ID, vcenter/cluster or vcenter/object ID; repeatable')
    run.add_argument('--days', type=int, default=30, help='Days of history to fetch')
    run.add_argument('--name', default='harvest',
                     help='Stem for the run folder and future ZIP names')
    run.add_argument('--resume', action='store_true',
                     help='Finish the unfinished run in OUT: fetch only the units '
                          'without a sidecar, then package as a normal run does')
    defaults = sub.add_parser('defaults', help='Write the shipped key lists to a folder',
                              allow_abbrev=False)
    defaults.add_argument('--out', required=True, help='Folder the two lists are written to')
    args = parser.parse_args(argv)
    if args.command == 'defaults':
        return _write_defaults(args)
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
        # Follow-up 1: Ctrl-C in any phase prints ONE line and exits 130 -
        # never a traceback. Once the plan exists the run can be finished
        # with --resume; before it (the scope walk) there is nothing to
        # resume, so the line says 'Interrupted.' only.
        try:
            return _run(args)
        except KeyboardInterrupt:
            planned = os.path.join(args.out, args.name + '.run', 'plan.json')
            if os.path.exists(planned):
                print('Interrupted. Finish this run with --resume.', file=sys.stderr)
            else:
                print('Interrupted.', file=sys.stderr)
            return 130
    from ops_metric_harvest.gui.app import run_gui
    return run_gui(theme=getattr(args, 'theme', 'light'), screenshot=getattr(args, 'screenshot', None))


if __name__ == '__main__':
    sys.exit(main())
