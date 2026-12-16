# 0015. Immutable versions; runs pin their version; archive lets runs finish by default

- **Status**: Accepted
- **Context**: Customers and agents edit live automations. A run may wait in a step that the edit removes. The engine code also changes while ~1.2M runs wait, up to 30 days. Blotato pins the version per run and lets waiting runs continue after archive ([API](https://help.blotato.com/rest-api-reference/dm-automations)).

## Decision
- `automation_version` rows are immutable. Publish inserts a version and moves `live_version_id`. Runs keep `version_id` for life (I1).
- Pause and archive (default "let finish"): no new runs; active runs go on to their end.
- Archive "stop now": a `control: cancel` for every active run (`cancelled`, `automation_archived`) and its pending effects. The sweep runs twice: now and after the 5 s config cache TTL. Account disconnected = archive + "stop now".
- **Engine code versioning** is state-based, not replay-based: `advance` reads the committed run row and never re-derives past decisions.
  - A change that is safe for any stored state applies to all runs at their next transition.
  - A change a customer sees, or that changes a stored field's meaning: `run.semantics_rev` is stamped at creation and `advance` branches on it (like Temporal patching). A new `step_state` shape gets `state_v` and a pure upcaster.
  - Rolling deploys: expand and contract. A worker that sees an unknown rev, `state_v` or kind rolls back and leaves the row; alert.
  - A branch is deleted only when no active run uses its rev (pre-deploy query on the replica).

## Why
- A run's meaning must not change under it: the same rule as workflow determinism in Temporal ([workflow definition](https://docs.temporal.io/workflow-definition)) and evolvability in [DDIA](https://dataintensive.net/).
- A contact who already gave an email expects the link. Finishing is the kind default; "stop now" exists for mistakes (wrong link, offensive text).
- Immutable versions are cacheable forever by ID.

## Trade-offs
- A fixed typo does not reach runs already pinned to the old version. "Stop now" + re-trigger is the escape.
- Old versions and old code branches stay as long as runs use them (up to the longest wait).

## Alternatives considered
- Migrate active runs to the new version when step IDs match: useful; risky when semantics change. Deferred.
- Always cancel on archive: surprising for contacts mid-flow.

## Revisit when
- Tenants often need hot fixes for running flows. Then add "migrate runs at step X to version N" with a validator check.
