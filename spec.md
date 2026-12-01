# Operations Inventory Explorer

The approved single-object implementation replaces the earlier Metrics Explorer
wizard. The implemented task and current limits are documented in [README.md](README.md).

The frozen file and API definitions are maintained in:

- [CSV schema guide](docs/oie-csv-schema-guide.md)
- [Recipe format and API call list](docs/oie-recipe-and-calls.md)

The current window has three areas: Inventory, Metrics and Properties, and Export.
It uses one session, user name/password authentication, per-object field discovery,
explicit preview queries, and the streaming CSV writers. One selected object is the
entire export scope. Properties-only exports make no history call.

The former exporter formats, collection groups, name-list selection, starter metrics,
CLI collect and wizard screens are retired together. The old specification and
implementation remain available at tag `v0.1.0`.
