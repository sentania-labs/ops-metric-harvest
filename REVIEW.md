BLOCK

Reviewed `origin/main..HEAD` at `40a43a6`. In a scratch copy, `make check` passed lint and all 471 tests. I ran both new README examples against the loopback fake API with real terminal prompts and checked the files and request log. The two-cluster scope completed without a metrics request.

## Rules

| Rule | Result against the fake API | Result when the behavior was reverted in scratch |
| --- | --- | --- |
| 1. Datastore endpoints | Holds. Quay-B keeps the shared datastore and its own VMs. Quay-A-only VMs stay out. | Removing datastore pruning failed the test. |
| 2. Shared-host deduplication | Holds for all three CSVs. The shared host has one membership per cluster, with a single crosswalk row for its VM. | Removing relationship or crosswalk deduplication separately failed the test. Removing only the roots guard passed because the two memberships have distinct root IDs. |
| 3. Wire shapes | Holds for both documented property envelopes and both identifier envelopes. They also worked together in one CLI run. A null sample crashes in either property envelope. | Each of the four single-shape removals failed its test. |
| 4. Template datastore and inferred host | Holds. The crosswalk and relationships contain the datastore, and provenance holds the inferred host link. | Skipping the datastore lookup, dropping inferred links from provenance, and adding an inferred edge to relationships each failed the test. |
| 5. Observed host and selection order | The original two-cluster fixture picks the observed host in both orders. A direct cluster-to-template edge can mask an observed host in another selected scope. Provenance also preserves input order. | Removing the observed-VM exclusion failed the test. The test allows provenance's selector order to differ. |
| 6. Host name case | Holds. The mixed-case property resolves and the crosswalk carries the estate's spelling. | Removing case normalization from the lookup failed the test. |
| 7. Failed cluster query | A cluster-specific 403 exits 1, names the cluster on stderr and records `PARTIAL`. A cluster-specific 401 exits 1 without the cluster name or provenance. | Forcing exit 0 or `COMPLETE` failed the test. Moving the cluster name to stdout passed. Removing the direct query's failure record also passed because the fixture fault hits the independent descendant query too. |
| 8. Error body suppression | Holds for the specified 403s at template lookup and inventory. Both commands expose the sign-in response body on stderr. | Reverting template and inventory suppression separately failed the test. |
| 9. One-line HTTP errors and timeouts | The tested login 503, inventory 403/401 and pre-header timeout each produce one line. A cluster 403 produces multiple lines, and a timeout reading an error body produces a traceback. | Removing each of the login, scope and clusters error handlers separately failed the test. |
| 10. ID resolution | Holds on the three-cluster export. All relationship endpoints, root IDs and VM resource IDs resolve. | Emptying the provenance object list failed the test. |
| 11. README commands | Both new commands ran successfully. The README also documents the existing `gui` and `recipe-check` commands. | Restoring the original README failed the test. Adding more GUI or recipe examples passed. |

## Findings

### High

1. **Sign-in can print credentials and server error text** (`ops_metric_harvest/cli.py:32`, `ops_metric_harvest/client.py:229`). Return a 403 from `POST /auth/token/acquire` with a marker and an echoed fixture password containing a double quote. Both `clusters` and `scope` print the marker and JSON-escaped password on stderr. The client tries to replace the literal password in the serialized body, then the CLI prints the exception.
2. **Explicit HTTP sends sign-in credentials in cleartext** (`ops_metric_harvest/cli.py:29`, `ops_metric_harvest/client.py:98`). Invoke either command with a non-loopback `http://` server. With the transport mocked, the auth POST reached it with the password in the HTTP request body. The GUI already limits plain HTTP to loopback at `ops_metric_harvest/gui/main_window.py:242`.
3. **A template from a different vCenter can be exported under the selected vCenter** (`ops_metric_harvest/oie_headless.py:273`). Give both fake VMWARE adapters the same display name in `GET /adapters`, set the second vCenter template's parent-host name to the first vCenter's `esx-harbor-12`, and select the first Quay-A by resource ID. The command exits 0 and assigns `tpl-harbor-33` to the first vCenter and its host. The candidate filter compares adapter display names even though the vCenter identities differ.
4. **A failed rerun can pair new CSVs with old `COMPLETE` provenance** (`ops_metric_harvest/cli.py:100`, `ops_metric_harvest/oie_headless.py:558`). Export the first vCenter's Quay-A, then export the second vCenter's Quay-A into the same directory while `GET /versions/current` returns 403. The rerun exits 1 after replacing the CSVs. The old provenance remains byte-for-byte and still claims `COMPLETE` for the first vCenter.

### Medium

5. **An unrecognized bulk response can silently erase the walk** (`ops_metric_harvest/client.py:435`, `ops_metric_harvest/oie_scope.py:274`). Return HTTP 200 with `{}` from `POST /resources/bulk/relationships`. Both relationship traversals interpret the missing envelope as an empty list. `scope` exits 0 with `COMPLETE`, a single root row and an empty crosswalk.
6. **Session expiry during a cluster query drops partial reporting** (`ops_metric_harvest/oie_scope.py:231`, `ops_metric_harvest/cli.py:113`). Return 401 for the selected cluster's `CHILD` request after successful inventory. The CLI exits 1 with the endpoint alone on stderr and writes no `PARTIAL` provenance.
7. **An observed template host can disappear from the crosswalk** (`ops_metric_harvest/oie_headless.py:471`, `ops_metric_harvest/oie_headless.py:506`). Add a direct Quay-A-to-`tpl-harbor-34` edge and keep the observed host edge under Quay-B. Select both clusters. The relationships CSV contains the Quay-B host edge, while the sole crosswalk row is assigned to Quay-A with an empty host. The first crosswalk row wins even when a later scope actually has the host evidence.
8. **HTTP failures can produce multiple lines or a traceback** (`ops_metric_harvest/cli.py:102`, `ops_metric_harvest/client.py:229`). A cluster-specific 403 prints two stderr lines and a stdout status line. For a separate timeout reproduction, send 403 headers with a nonzero content length, then stall the body beyond the client timeout. The blocking read inside the HTTP exception handler throws an uncaught `TimeoutError`.
9. **A null property sample crashes either supported envelope** (`ops_metric_harvest/oie_headless.py:233`). Return `values: [null]` for one latest property in a `property-list` entry, then repeat with a `property-content` entry. The parser calls `.get()` on the null sample. Both CLI runs print a traceback and leave no provenance.
10. **`clusters.csv` writes unescaped formula-like names** (`ops_metric_harvest/oie_headless.py:124`, `ops_metric_harvest/oie_csv.py:81`). Give a cluster the fixture name `=1+1` and run `clusters --csv`. The CSV field starts with `=` and can be interpreted as a formula by a spreadsheet. The shared CSV writer already has a text guard.

### Low

11. **A shared host produces duplicate inferred links in provenance** (`ops_metric_harvest/oie_headless.py:494`). Set `tpl-harbor-31`'s parent-host property to the shared `esx-harbor-15` and select Quay-A and Quay-B. The template has one crosswalk row but two identical `inferred_hosts` entries.
12. **Reversing selection changes provenance** (`ops_metric_harvest/oie_headless.py:517`, `ops_metric_harvest/oie_headless.py:559`). Run the two-cluster rule 5 example in both orders and compare `provenance.json`. The selector array follows argument order. When both walks encounter failures, details also follow input order. The test exempts selectors and only compares provenance across successful walks.
13. **The README and its test allow other CLI commands** (`README.md:13`, `README.md:77`, `tests/test_oie_headless.py:725`). The new section covers the two requested commands. The whole README also invokes GUI and recipe checking. The test skips GUI and accepts recipe examples.
14. **New Git metadata contains a non-fixture identity** (commit `40a43a6`, raw object lines 3 and 4). `git log --format='%an %ae %cn %ce' origin/main..HEAD` shows the same username and email domain in all ten commits. The changed source, fixtures and docs did not introduce a real estate hostname, domain, username, IP or object ID.
