# Operations Inventory Explorer

A native Lattice desktop window for finding one object in VCF Operations, inspecting
its metrics and properties, and exporting CSV files. This is the next step of
`ops-metric-harvest`; the package and executable names remain unchanged.

## Run

Python 3.10 or later:

```sh
python -m pip install -e '.[dev]'
ops-metric-harvest gui
```

Running `ops-metric-harvest` without a command also opens the window. Settings offers
light and dark themes, the request timeout, the number of request attempts, the
number of concurrent requests and the stats query window.
Timeout and attempts take effect at the next log in; concurrency and window apply to new exports.

## One object, from log in to export

1. Type the VCF Operations FQDN or IP. Use the system trust store or select a PEM CA
   bundle. Read authentication sources, then log in with a user name and password.
   VCF single sign-on and pasted tokens are not supported. An untrusted certificate
   can be inspected and trusted until log out; its SHA-256 thumbprint is shown before
   trust is granted. Hostname and validity checks remain enabled.
2. In Inventory, search by name or resource ID across resource kinds and adapter
   instances. Select one row. Selected objects shows its full resource ID, collection
   status, parents and child count. Duplicate names remain distinct objects.
3. Open Metrics and Properties. The lists contain fields actually reported by that
   object, labelled from its resource kind catalogue. Aggregate and instance metrics
   have separate rows. Check fields to export. Select a metric row and click Preview
   last 6 hours to fetch history. Property preview shows the current value and the
   timestamp returned by VCF Operations.
4. Open Export plan. Review the series and property counts, UTC range (exclusive To),
   rollup, folder and output name. NONE requests the stored samples. Estimates with an
   unknown stored interval are labelled unknown. Properties use current values and a
   property-only export makes no history call.
5. Export. The result shows each requested series or property, returned samples,
   interval and range, plus file row counts. Show in folder opens the saved output.

Queries run independently and can be cancelled. Navigation and already loaded data
remain available. Cancellation takes effect after an in-flight request returns;
request timeout and attempts are in Settings. Failed queries identify the object and
HTTP reason and offer Retry. An adapter-instance query failure leaves resource-kind
filters usable. A property query failure leaves discovered metrics available for
selection, preview and export. Export cancellation keeps returned data, marks unqueried
pairs cancelled, and saves a clearly named partial ZIP. An expired session stops
further export requests, marks the unrequested pairs failed with the detail `session
expired`, and saves a `-PARTIAL.zip` whose read-me and manifest say it stopped because
the session expired. The window then offers Log in and resume, which fetches only the
failed, denied and cancelled pairs into the next pass.
Log out releases the token and clears temporary certificate trust.

## Files

The authoritative [CSV schema guide](docs/oie-csv-schema-guide.md) describes the
columns, joins, UTC timestamps, empty values and spreadsheet-safety rules.

- `metrics.csv`: returned samples only, with the full stat key and instance.
- `properties.csv`: current values, preserving null, empty, numeric and structured values.
- `objects.csv`: optional object identity and collection status.
- `coverage.csv`: an outcome for every requested series and property.
- ZIP exports include `README.txt`; `manifest.json` is optional.

Metrics alone, with objects and manifest unchecked, produces a plain `metrics.csv`.
Other combinations produce a ZIP. Output never overwrites an existing file. Failed
or expired output uses `-PARTIAL.zip`; output the operator cancelled uses
`-CANCELLED.zip`. The result names the failure; coverage details omit names and
addresses. Credentials and tokens are held
in memory and never written to exports.

The CLI also checks a recipe offline:

```sh
ops-metric-harvest recipe-check examples/sample-recipe.json
```

See [recipe format and API calls](docs/oie-recipe-and-calls.md). Saving and opening
recipes in the window is not implemented in this sprint.

## Headless cluster scope

Without the window, the CLI lists the clusters Operations holds and walks their
scope into an output folder:

```sh
ops-metric-harvest clusters --server ops.example.test --csv clusters.csv
ops-metric-harvest scope --server ops.example.test --out ./scope-out \
    --cluster vc-1/cluster-1 --cluster vc-2/cluster-2
ops-metric-harvest defaults --out ./key-lists
ops-metric-harvest run --server ops.example.test --out ./harvest-out \
    --cluster vc-1/cluster-1 --days 2
```

`clusters` prints vCenter, cluster name, managed object ID and Operations resource ID;
`--csv` is optional and writes the same table to a file. Every VMWARE object carries a
`VMEntityVCID` and `VMEntityObjectID`, so each row gives the three selector forms:
the Operations resource ID, `vcenter/cluster-name`, or `vcenter/object-id`. A bare
cluster name resolves only when no other vCenter holds that name; an ambiguous or
missing selector is an error that lists the candidates. With no `--cluster`, `scope`
shows a numbered list and takes numbers until the operator is done.

`scope` expands each selected cluster: its hosts, its virtual machines including
powered-off ones, its templates (Operations relates templates to no host; the
`summary|parentHost` property finds them, a template whose parent host is not in the
estate stays out, and an observed host always wins over an inferred one), the
datastores its hosts and VMs use - datastores end the walk, so a datastore shared with
another cluster never pulls that cluster's VMs in - and the vSAN cluster object under
the second adapter kind. It writes `relationships.csv`, `roots.csv` and
`vm-crosswalk.csv` (one row per virtual machine, with vCenter, cluster, host, power
state, template flag and datastores; see the CSV schema guide) and `provenance.json`
naming the tool and Operations versions, the selectors used, the scope status, the
inferred template-host links, the objects a VM deleted in vCenter left out of the
files (`not_existing`, counted per cluster) and the object list every file ID resolves
against. It fetches no metrics. A failed cluster query names the cluster on stderr, records
`scope_status: PARTIAL` and exits non-zero. Passwords come from `--password-env NAME`
or an interactive prompt; there is no `--password` argument. Both commands take
`--ca-bundle FILE` to trust a private CA and `--insecure` to skip certificate checks
(one warning on stderr).

`run` does the same walk, then fetches metrics. With neither `--metrics` nor
`--properties` it fetches the key lists the package ships;
`ops-metric-harvest defaults --out DIR` writes the shipped `metrics.csv` and
`properties.csv` to DIR for editing and refuses to overwrite an existing file:
exit 0 when it wrote both, exit 2 when any target already exists and it wrote
nothing.
`--metrics FILE` replaces the metrics list: a CSV headed `ResourceKind,statKeys`
whose first cell on a line is a resource kind and every cell after it is one stat
key, kept exactly as written - keys hold `|`, `:` and spaces, as in
`virtualDisk:Aggregate of all instances|commandsAveraged_average`. Blank lines and
cells are skipped. The run with `--metrics FILE` also fetches the shipped properties;
`--no-properties` restores the earlier behaviour of metrics alone.
It walks the scope exactly as `scope` does, writes the same four
scope files, then plans the fetch: objects sort by ID and cut into chunks under a
200,000-sample budget, one chunk per UTC day per kind is one unit, `--days N` days back
from today at midnight UTC. The plan lands once in `./harvest-out/harvest.run/plan.json`
with the server, the tool version and which key list each phase used, and every unit
is fetched into `harvest.run/units/` as one `metrics-<day>-<kind>-<chunk>.csv` plus a
JSON sidecar with its row count, sha256 and per-object stats. A unit that fails is
counted and the run goes on; an expired session is answered with one sign-in on the
credentials the run already holds and a replay of the failed request, and it
stops the run only if that sign-in fails, leaving the rest not attempted. When the last unit
finishes the run publishes `harvest.zip`: one consolidated `metrics.csv` (and one
`properties.csv` when the run fetched properties - the ZIP holds the consolidated
files, not the per-unit ones), the scope files, `coverage.csv`, a read-me and
`manifest.json`, which names
the key lists the run used - the shipped list with its tool version, or a user
file by base name. A run that stopped on a failed unit or an incomplete scope
publishes `harvest-PARTIAL.zip` instead, and its read-me and manifest say why.
`--resume` finishes a stopped run in the same folder: it re-checks the frozen
plan - server, `--days`, the `--cluster` selection and both key lists - fetches
only the units without a sidecar or whose CSV fails its sidecar checksum, then
packages the run exactly as an
uninterrupted one would. The shipped lists are re-digested against the tool the
resume runs, so a newer tool whose shipped list changed refuses the resume,
naming the list and the flag; a user file must match byte for byte. Mid-run, an expired
session signs the run in again with the same credentials it already holds - no
prompt, no file - and every sign-in is counted in the manifest and the
provenance. `--name STEM` renames the stem; a run refuses to start when the
stem's ZIPs or run folder already exist.

`run --properties FILE` adds latest-property fetches; with neither `--properties`
nor `--no-properties` the run fetches the shipped properties list, and
`--no-properties` skips property fetching entirely. `--properties FILE` together
with `--no-properties` is a usage error. The properties file has the same shape
as the metrics file, headed `ResourceKind,propertyKeys`, the first cell a resource
kind and every cell after it one property key, kept exactly as written. Its keys are
validated with the same contract check before sign-in. The plan gains one
`props-<kind>-<chunk>` unit per chunk of at most 100 objects of that kind, after every
metric unit; the units are fetched after all the metrics units into the same
`harvest.run/units/` folder as one `props-<kind>-<chunk>.csv` of current values plus a
JSON sidecar, and the units tally counts both kinds. `coverage.csv` carries one row per
requested (object, property key): `returned`, `empty` or `unsupported`, or `denied` or
`failed` when that unit did not come back, with every metric column left empty.

## Scope and validation

This sprint implements the single-object workflow in the window. The scope resolver
and the `relationships.csv` and `roots.csv` writers back both the window's library
interface (see
[scope resolver interface](docs/oie-recipe-and-calls.md#4-scope-resolver-interface))
and the headless `scope` command above, but tree browsing, scope review in the
window, recipe save/reload and share-safe output remain later work. Export runs
through the bounded, resumable engine described under "Bounded runs and resume" in
the CSV schema guide.

The previous Excel, JSON, wide-CSV and text-table exporters, collection groups,
name-list selection, starter metrics, CLI collect commands and wizard screens are
removed. Tag `v0.1.0` retains the previous tool. No default adapter kind is assumed by
the window or engine.

```sh
make lint
make test
```

Tests exercise the real Qt window against a loopback HTTP bridge to the invented
Harbor fixture server, then validate the saved CSVs against the schema. Fixture IDs
are stable UUIDs at the public API boundary; internal scenario aliases remain
available to focused fixture tests. No live VCF Operations validation is claimed.
The instance-key parsing rule remains provisional pending API checklist D1.

Lattice supplies the vendored native theme. The Telegraf Helper and Content Factory
Migrator informed the session, trust and task-flow design. See
[packaging](packaging/README.md) for existing build tooling; signing and release
validation are outside this sprint.
