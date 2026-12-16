# Headless cluster scope (part 1)

## What this adds

The first part of the headless split: cluster discovery and the scope walk, with
no metrics fetching.

- `ops-metric-harvest clusters` lists every VMWARE cluster Operations holds, with
  the three selector forms (Operations resource ID, `vcenter/cluster-name`,
  `vcenter/object-id`), optionally as a CSV.
- `ops-metric-harvest scope` takes the same sign-in and cluster selectors as the
  planned `run` command and only walks scope: it expands each selected cluster -
  hosts, virtual machines including powered-off ones, templates found through the
  `summary|parentHost` property, the datastores they use - and writes
  `relationships.csv`, `roots.csv`, `vm-crosswalk.csv` (one row per VM) and
  `provenance.json` into the output folder. No metrics, no time series, no
  journal, no resume, no ZIP, no `objects.csv`.

Datastores end the walk: a datastore shared with another cluster never pulls its
VMs in. An object belongs to the first selected cluster in canonical order that
holds it, and every cluster is walked before any template is searched for, so an
observed host always wins over an inferred one whatever the selection order -
selecting A then B writes the same files as B then A. Overlapping clusters that
share a host produce no duplicate rows in any of the three files. A template's
host link from the property is an inference recorded as such in
`provenance.json`, never written as an observed relationship; its datastore links
are walked like any other VM's. Host names match case-insensitively and the CSV
carries the estate's own spelling.

`provenance.json` names the tool and server versions, the selectors used, the
scope status, the inferred template-host links and the object list every ID in
the three files resolves against. A failed cluster query keeps the walk alive:
the cluster is named on stderr, the record says `scope_status: PARTIAL` and the
command exits non-zero, while the healthy clusters' rows still ship. HTTP errors
and timeouts end as one-line errors carrying the status and the failed query -
never a traceback, never a response body, redacted or not.

Passwords come from `--password-env` or a prompt, never from argv. The README
documents exactly these two commands, and a test extracts every documented
command from the README and runs it against the fake API.

The `run` command, day-by-day fetching, the SQLite journal, resume, ZIP
packaging and coverage stay out of this part by design.

## Tests

471 passed, 0 failed (`make check`: lint clean plus the full suite). 24 of them
are headless tests in `tests/test_oie_headless.py`, one per review rule: the
datastore end point (rule 1), shared-host deduplication (rule 2, verified by
mutation - removing the dedup fails it), both property and identifier wire
shapes (rule 3), template fallback with the inferred link in provenance only
(rule 4), observed-beats-inferred under either selection order (rule 5, verified
by mutation), case-insensitive host matching read back from the CSV (rule 6),
PARTIAL on a failed cluster query (rule 7), no server error body on the console
or in any file (rule 8), one-line errors for HTTP failures and timeouts (rule
9), full ID resolution across the three files and the provenance object list
(rule 10, verified by mutation) and the README examples (rule 11). The clustered
fixture estate models two vCenters with a duplicate cluster name, a host and a
datastore shared by two clusters, a template related to an estate host while its
property names another, templates naming hosts outside the estate or in another
case, and a powered-off VM.

## Review record