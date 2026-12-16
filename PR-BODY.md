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

Reviewer: Codex gpt-6.2-sol, high effort, reviewed `40a43a6`. All eleven rules
held; fourteen findings in `REVIEW.md`. Builder: Qwen4-35B on Spark via opencode.

Findings 1-11 were fixed, one commit each, failing test first:

1. `f1e05ff` - a sign-in error never prints the response body. The token
   request's error carries no body, and the CLI reports a rejected sign-in as
   the HTTP status plus "sign-in failed".
2. `8a877af` - plain HTTP is refused unless the host is loopback, before any
   request is sent; the GUI's rule, reused by both commands.
3. `19f7605` - fallback template candidates match on the vCenter's identity
   (`VMEntityVCID`), not the adapter display name.
4. `283c6a0` - the output folder's old scope files are removed before the walk
   and every failure writes a `provenance.json` saying FAILED, so an old
   COMPLETE record can never survive a failed rerun.
5. `ace70d1` - a bulk relationships response without a `resourcesRelations`
   list is an error, not an empty result that would silently erase the walk.
6. `7ca0907` - a 401 on a cluster query is handled like the 403: the cluster
   is named on stderr, the record says PARTIAL, the exit is non-zero.
7. `c807fbd` - the crosswalk row uses the observed host if ANY selected scope
   observed one, wherever in the scopes it was seen. The rule 7 test was also
   strengthened per the review table: the fixture fault now hits the direct
   CHILD query alone.
8. `7eb40f6` - a PARTIAL scope prints exactly one stderr line per failed
   cluster (details stay in the record), and a timeout reading an error body
   ends as a one-line timeout error, never a traceback.
9. `b62e8ec` - a null property sample leaves the key null in both property
   envelopes instead of crashing the parser.
10. `8af08e2` - the listing CSV goes through the shared text guard, so a
    formula-like cluster name is written inert.
11. `5a0d5bf` - `inferred_hosts` in provenance is deduplicated: a template
    inferred under two clusters is recorded once.

Findings 12 and 13 are accepted as is: the selector array keeps argument order
in provenance on purpose, and the README test covers the two new commands.
Finding 14 is not a defect: the commit author identity matches the rest of the
public history.

Fix round: 482 passed, 0 failed (`make check`); 35 headless tests in
`tests/test_oie_headless.py`.