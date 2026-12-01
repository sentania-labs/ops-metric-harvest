# Operations Inventory Explorer: CSV schema guide

Schema: `oie-csv/1.0`. This guide is the authority for the CSV files the app writes.
It is written so a reviewer with nothing but the files and this page can join, filter
and aggregate them offline, with no Operations account and no network access.

The machine-readable source of truth for column lists and enum values is
`ops_metric_harvest/oie_contract.py`. Tests assert this guide and that module agree.

## 1. Common rules for every file

- Encoding: UTF-8, no byte-order mark. Line ends are `\n`.
- Comma separated, one header row, RFC 4180 quoting: a field is quoted when it holds a
  comma, a quote, a line break, or a leading or trailing space; quotes inside a field are
  doubled.
- Numbers use `.` as the decimal point, no thousands separators, no exponent where
  avoidable, at full precision.
- Timestamps are RFC 3339 in UTC with milliseconds and `Z`, for example
  `2026-11-30T13:55:00.000Z`. No local time anywhere in a file. Screens may show whole
  seconds; files carry milliseconds.
- A time range includes its start and excludes its end, whatever the API does at the
  edges. The app trims to that, so 24 hours of 5-minute samples is 288 rows, not 289.
- Empty means "no value". A missing sample is a missing row in `metrics.csv`, never a
  zero and never an empty value.
- Spreadsheet safety applies to text columns carrying text set in the source system, and
  to nothing else. A value in one of them whose first character is `=`, `+`, `-`, `@`,
  tab or carriage return is written with a leading apostrophe. Keys, IDs, enums, numbers,
  timestamps and values the app writes itself are never altered. Unguarded text,
  including keys, source IDs and data status, is rejected before writing if it starts
  with one of these characters, including after leading whitespace. Unsafe keys are
  never silently renamed. The guarded columns:
  - `objects.csv`: `name`, `kind_name`, `source_name`, `identifiers`
  - `metrics.csv`: `instance`, `unit`
  - `properties.csv`: `value` (not when `value_kind` is `number`), `source_type`
  - `coverage.csv`: `detail`
- Column order is fixed per file. New columns are added at the end and bump the minor
  version. `schema` in `manifest.json` and the first line of `README.txt` is
  `oie-csv/1.0`.
- `object_id` is the join key in every file. In a normal export it is the resource ID. In
  a share-safe export it is a pseudonymous UUID, the same one in every file.

## 2. `metrics.csv`

One row per returned sample. Key: `pass`, `object_id`, `stat_key`, `timestamp`.

| Column | Type | Notes |
|---|---|---|
| `pass` | integer | 1 for the first run of an export. "Fetch the missing series" writes pass 2 into the same export. |
| `object_id` | UUID | |
| `stat_key` | text | The full key exactly as Operations returns it, instance included. |
| `base_key` | text | The key with its instance removed, for grouping across instances. Same as `stat_key` when there is no instance. Parsing rule to be fixed after checklist D1. |
| `instance` | text | The instance name, empty when there is none. |
| `timestamp` | timestamp | The sample's own time from Operations. |
| `value` | decimal | |
| `unit` | text | As the catalogue supplies it; empty when it supplies none. |
| `rollup` | enum | `NONE`, `AVG`, `MIN`, `MAX`, `SUM`, `LATEST`, `COUNT`: what Operations says it applied. |
| `interval_seconds` | integer | The interval Operations says it used; empty for `NONE`. |
| `conflict` | 0 or 1 | 1 when two fetches returned different values for the same object, key and time. Both rows are kept. Identical duplicates at window edges are written once. |

## 3. `properties.csv`

One row per requested property that the object has. Key: `pass`, `object_id`,
`property_key`.

| Column | Type | Notes |
|---|---|---|
| `pass` | integer | |
| `object_id` | UUID | |
| `property_key` | text | Full key, instance included. |
| `value` | text | Text as returned. Numbers in invariant form. Structured values as compact JSON. |
| `value_kind` | enum | `text`, `number`, `json`, `empty`, `null`. `empty` is a returned empty string; `null` is a key the object has with no value. Both leave `value` empty, and this column tells them apart. |
| `source_type` | text | The catalogue's data type where it supplies one. |
| `observed_at` | timestamp | When this export read the value. |
| `source_timestamp` | timestamp | The time Operations attaches to the value, if any. Meaning to be fixed after checklist E2. |

## 4. `objects.csv`

One row per exported object. Key: `object_id`.

| Column | Type | Notes |
|---|---|---|
| `object_id` | UUID | |
| `name` | text | Share-safe: a pseudonym such as `VirtualMachine-0217`. |
| `kind_key` | text | For example `VirtualMachine`. |
| `kind_name` | text | For example `Virtual Machine`. |
| `adapter_kind_key` | text | |
| `source_id` | text | The adapter instance. Share-safe: a pseudonym. |
| `source_name` | text | Share-safe: `adapter-instance-1`. |
| `selected_as` | enum | `picked` (selected by the operator) or `found_under` (reached by expansion). |
| `identifiers` | JSON | The object's `resourceIdentifiers`. Left out in share-safe. |
| `data_status` | text | What Operations reported at export time. |

## 5. `relationships.csv`

One row per parent-to-child link, as read during this export, where both ends are
exported objects. Key: `parent_id`, `child_id`.

| Column | Type | Notes |
|---|---|---|
| `parent_id` | UUID | Resolves in `objects.csv`. |
| `child_id` | UUID | Resolves in `objects.csv`. |
| `observed_at` | timestamp | Links are a snapshot at this time, not history. |

## 6. `roots.csv`

Root membership, so many-to-many membership survives without repeating any observation.
This is the documented root membership table; it is a sixth file. Key: `root_id`,
`object_id`.

| Column | Type | Notes |
|---|---|---|
| `root_id` | UUID | An object under two roots has two rows. A root is a member of itself at depth 0. |
| `object_id` | UUID | |
| `depth` | integer | Shortest number of levels from that root. |
| `via_unexported` | 0 or 1 | 1 when the only path runs through a kind the operator left out, so `relationships.csv` cannot show the chain. |

Kinds that were followed but not exported are in none of the object-bearing files. That
honours the operator's filter, and it means a chain through such a kind is visible only
as membership in `roots.csv`. `README.txt` says so.

## 7. `coverage.csv`

One row per requested object and field pair. Key: `pass`, `object_id`, `field_type`,
`field_key`.

| Column | Type | Notes |
|---|---|---|
| `pass` | integer | |
| `object_id` | UUID | |
| `field_type` | enum | `metric`, `property`. |
| `field_key` | text | The series key. For an "every instance" selection there is one row per instance found, and one `unsupported` row for an object with none. |
| `outcome` | enum | `returned`, `empty` (the object has the key; no samples in the range, or no value), `unsupported` (the object does not have the key), `denied` (refused, where Operations says so), `failed` (retries exhausted, or the session ended before the pair was requested, the detail then reads session expired), `cancelled` (the operator cancelled before it was fetched). |
| `samples` | integer | Metrics only. |
| `first_timestamp` | timestamp | Actual range returned. |
| `last_timestamp` | timestamp | Actual range returned. |
| `requested_rollup` | enum | |
| `requested_interval_seconds` | integer | |
| `actual_interval_seconds` | integer | The most common spacing between returned samples. |
| `largest_gap_seconds` | integer | The longest spacing. A gap is anything well beyond the actual interval. |
| `conflicts` | integer | Count of conflicting duplicates. |
| `detail` | text | One line for `failed` and `denied`, with names and addresses removed. |

## 8. Packaging

A plain single CSV is the whole output when one file is enough: metrics only from picked
objects, with no expansion, can be saved as a single `metrics.csv`. Anything with
properties, expansion or share-safe is the ZIP. The ZIP is only packaging for several
CSVs.

A run that did not finish cleanly is never named like one that did. While it runs, the
files are in a folder named `<name>.incomplete`. A run that ends `PARTIAL` or `CANCELLED`
is always a ZIP, even when the finished export would have been a single CSV, so that
`coverage.csv` travels with it: the file is `<name>-PARTIAL.zip` or `<name>-CANCELLED.zip`,
the ZIP comment and the first line of `README.txt` carry the status, and `coverage.csv`
holds a `failed`, `denied` or `cancelled` row for every object and field pair that is
missing. `coverage.csv` keeps the rows of every pass as history, and a pair counts as
missing only when its row in the highest pass that covers it is `failed`, `denied` or
`cancelled`, so a later pass that returns a pair clears an earlier failure of that pair.
A `COMPLETE` export has no missing pair, and a `PARTIAL` or `CANCELLED` one has at least
one. An export never overwrites an existing file.

The ZIP also carries:

- `README.txt`: the first line is the schema and the status (`COMPLETE`, `PARTIAL` or
  `CANCELLED`); then what each file is, the join examples, the spreadsheet-safety note,
  and what share-safe changed. A failed relationship query is the second line.
- `manifest.json`: optional and off by default. When on, it holds the schema version, app
  version, status, `stopped_because` when the export stopped early (for example `the
  session expired`), start and end times, Operations version, roots, scope rule, any
  relationship query that failed while resolving the scope, time range, rollup, whether
  identifiers are as in VCF Operations or share-safe, the counts shown in the plan,
  per-file row counts and SHA-256, and the passes.

The CSVs stand on their own without either file. No credentials or tokens appear in any
file. In share-safe mode, the key that maps pseudonyms back to names and resource IDs is
saved on the operator's computer, outside the exports folder, never inside the ZIP.
Free-text values are not pseudonymized and still need review.

## 9. Join examples

- `metrics` to `objects` on `object_id` for name and kind.
- `metrics` to `roots` on `object_id` to group by root. An object under two appears in
  both groups, by design.
- `coverage` filtered to `outcome <> 'returned'` in the highest pass of each pair to see
  what is missing before trusting a total.

## 10. Worked example (invented data)

`objects.csv`

```csv
object_id,name,kind_key,kind_name,adapter_kind_key,source_id,source_name,selected_as,identifiers,data_status
6a2f0000-0000-4000-8000-0000000000a1,web-01,VirtualMachine,Virtual Machine,VMWARE,ai-0001,vc-harbor-01,found_under,"[{""name"":""configId"",""value"":""421"",""encoded"":false}]",Data receiving
```

`metrics.csv`

```csv
pass,object_id,stat_key,base_key,instance,timestamp,value,unit,rollup,interval_seconds,conflict
1,6a2f0000-0000-4000-8000-0000000000a1,cpu|usage_average,cpu|usage_average,,2026-11-30T13:55:00.000Z,17.5,%,AVG,300,0
1,6a2f0000-0000-4000-8000-0000000000a1,guestfilesystem|usage,guestfilesystem|usage,/var,2026-11-30T13:55:00.000Z,4.0,GB,AVG,300,0
```

`properties.csv`

```csv
pass,object_id,property_key,value,value_kind,source_type,observed_at,source_timestamp
1,6a2f0000-0000-4000-8000-0000000000a1,summary|guest|fullName,"Ubuntu 22.04.3 LTS",text,string,2026-11-30T14:02:11.000Z,2026-11-30T14:00:00.000Z
```

`coverage.csv`

```csv
pass,object_id,field_type,field_key,outcome,samples,first_timestamp,last_timestamp,requested_rollup,requested_interval_seconds,actual_interval_seconds,largest_gap_seconds,conflicts,detail
1,6a2f0000-0000-4000-8000-0000000000a1,metric,cpu|usage_average,returned,8640,2026-10-31T14:00:00.000Z,2026-11-30T13:55:00.000Z,AVG,300,300,300,0,
1,6a2f0000-0000-4000-8000-0000000000a1,property,summary|guest|fullName,returned,,,,,,,,0,
```

Note the quoted JSON in `objects.csv`, and that a `property` coverage row leaves the
metric-only columns empty.
