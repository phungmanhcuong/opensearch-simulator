# Errors

Errors come back with the status and the error document OpenSearch sends: `{"error": {"root_cause": [...], "type":
..., "reason": ...}, "status": ...}`, with the types and reasons recorded on 2.18, 2.19 and 3.10 for the recorded
cases. opensearch-py raises its usual exceptions for them (`NotFoundError`, `RequestError`, `ConflictError`).

| Situation | Status | Type |
|---|---|---|
| index missing | 404 | `index_not_found_exception` |
| create an index that exists | 400 | `resource_already_exists_exception` |
| a value that does not fit the mapping | 400 | `mapper_parsing_exception` (per item in `_bulk`) |
| a malformed query | 400 | `parsing_exception`, `x_content_parse_exception` |
| a query the shard cannot build | 400 | `search_phase_execution_exception` with a `query_shard_exception` cause |
| a version conflict | 409 | `version_conflict_engine_exception` |
| a component template still in use | 400 | `illegal_argument_exception` |
| an index template naming a missing component template | 400 | `invalid_index_template_exception` |

A request outside the simulator answers 501 with `NotSimulated` in the error (the in-process `Engine` raises
`NotSimulated`).
