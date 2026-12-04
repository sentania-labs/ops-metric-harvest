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

## Scope and validation

This sprint implements the single-object workflow in the window. The scope resolver
and the `relationships.csv` and `roots.csv` writers exist as a library interface (see
[scope resolver interface](docs/oie-recipe-and-calls.md#4-scope-resolver-interface)),
but tree browsing, scope review, multiple-object coverage, recursive export in the
window, recipe save/reload and share-safe output remain later work. Export runs through
the bounded, resumable engine described under "Bounded runs and resume" in the CSV
schema guide.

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
