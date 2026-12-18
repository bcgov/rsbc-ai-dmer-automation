# Monitoring & Alerts

The alert rules are `infrastructure/bicep/modules/monitor/alerts.bicep`, deployed by
`infrastructure/bicep/monitoring.bicep` with `deployment/<env>/monitoring.parameters.json`. They
implement the catalogue in [`docs/development/services/azure-monitor.md`](../development/services/azure-monitor.md)
("Metrics & alerts"). The rules notify the `ag-rsbc-dmer-<env>-pipeline` Action Group (the
`alertEmailAddresses` parameter), except those listed in `monitoring.portalOnlyAlerts` in
`deployment/<env>/environment.json`, which fire into the portal only. What to do when one fires:
[runbook.md](runbook.md#alerts).

The pipeline apps log one JSON object per line; it arrives in Log Analytics as
`AppTraces.Message`, so the log alerts match the line's `message` and read its fields.

## How often a rule notifies

One incident should not mean an email every evaluation:

- **Stateful** (all metric alerts, and the log alerts marked *stateful* below): one notification
  when the rule fires, one when it resolves.
- **Event** (the log alerts marked *event* below): every new event fires, but the rule notifies at
  most once an hour (`muteActionsDuration`); muted firings still show in the portal.

| Environment | Portal only (`monitoring.portalOnlyAlerts`) |
|---|---|
| TEST | `dead-letter`, `dlq-retrying`, `manual-review-rate`, `fallback-rate` (test batches exceed the daily baselines) |
| PROD | `dead-letter`, `dlq-retrying` |

`dead-letter` duplicates the `dlq-*` alerts. `dlq-retrying` is the pipeline recovering by itself:
a dead letter it can't recover reaches `dlq-needs-triage`, which notifies.

Application Insights also creates a **Failure Anomalies** smart-detector rule for each component,
which emails the subscription's Monitoring Contributor and Reader roles. It overlaps
`function-failures`, so the monitoring step redeclares it disabled for the four pipeline apps.

## Metric alerts

| Rule (`rsbc-dmer-<env>-...`) | Condition | Severity |
|---|---|---|
| `dead-letter` | Any pipeline queue's dead-letter count > 0 (max over 15 min) | Sev 2 |
| `queue-backlog` | A queue's active messages > `queueBacklogThreshold` (500), averaged over 30 min | Sev 3 |
| `postgres-cpu` | PostgreSQL CPU > 80% over 15 min | Sev 2 |
| `postgres-storage` | PostgreSQL storage > 80% | Sev 2 |
| `document-intelligence-throttled` | Document Intelligence `BlockedCalls` (refused for rate/quota) > 0 in 15 min | Sev 3 |

## Log alerts

| Rule (`rsbc-dmer-<env>-...`) | Fires on | Severity | Notifies |
|---|---|---|---|
| `outbox-write-failed` | The Outbox Publisher gave up on a Mercury write (`FAILED`) -- once per row | Sev 1 | event |
| `outbox-backlog` | The sweeper found outcome writes pending past the SLA or retried many times | Sev 1 | stateful |
| `reconciliation-unaccounted` | The daily report found documents in Mercury's DPS queue not accounted for, or couldn't read the whole queue | Sev 1 | event |
| `dlq-needs-triage` | The DLQ Drain sent a document to manual review (`UNKNOWN`: logical error, unknown reason, retries used up) | Sev 2 | event |
| `stalled-document-manual-review` | The sweeper gave up re-publishing a stalled document | Sev 2 | event |
| `driver-evaluation-stuck` | The sweeper gave up on a driver evaluation stuck past the driver SLA (12 h) after `max_republish` (3) re-signals, about 48 h: the driver's documents went to manual review with error outcomes queued. The re-signals themselves don't alert. | Sev 2 | event |
| `reconciliation-not-run` | No daily reconciliation report in the last day | Sev 2 | stateful |
| `function-failures` | More than `functionFailureThreshold` (5) failed invocations on one app in 15 min | Sev 2 | stateful |
| `dlq-retrying` | The DLQ Drain is retrying dead letters (`TRANSIENT`/`PROCESSING`) | Sev 3 | stateful |
| `manual-review-rate` | Daily `MANUAL_REVIEW` count > `manualReviewDailyThreshold` (50; question I-16) | Sev 3 | stateful |
| `fallback-rate` | Daily fallback outcomes > `fallbackDailyThreshold` (20) | Sev 3 | stateful |
| `stage-p95` | A stage's p95 duration over the day > `stageP95SecondsThreshold` (900 s) | Sev 3 | stateful |

The DLQ-drain alerts encode the safety rule operationally: a transient, processing or unknown
dead letter is never resolved by a fallback decision, so it must reach a person; a spike in
fallback outcomes is visible because each is a DMER the AI could not process. See
[DLQ Drain §Failure categorization](../development/stages/10-dlq-drain.md#failure-categorization-the-first-thing-the-drain-does).

## Not covered

- **The external Azure OpenAI gateway (AI Hub)** is not our resource to put a metric alert on, and
  normalization doesn't log its 429s; its throttling shows as manual reviews and stage p95.
- **Container App restarts**: the pipeline runs on Function Apps; there are no Container Apps.

Dashboards/workbooks live in `monitoring/dashboards/` and `monitoring/workbooks/`.
