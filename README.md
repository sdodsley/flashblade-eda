# flashblade-eda

Event-Driven Ansible for Everpure FlashBlade.

A FlashArray tells you what happened to a volume. A FlashBlade tells you
who did it, from where, to which file or object, and can push that itself.
This project turns a FlashBlade's alert log, audit and session logs,
hardware and LLDP view, space and performance history, per-client
performance and quota state into `ansible-rulebook` events and acts on
them through the `everpure.flashblade` collection. No Pure1, no Fusion and
no external monitoring stack are required. It is the sibling of
[flasharray-eda](https://github.com/sdodsley/flasharray-eda) and reuses
its plugin skeleton, rulebook conventions, approval paths and notify
playbook.

Status: a prototype, not a supported product. Everything in the tree is built,
unit-tested and verified on a FlashBlade//S200 running Purity//FB 4.6.4 and
4.8.8 (REST 2.21 and 2.30), its Purity//FB 4.5.6 replication peer and a
containerized Ansible Automation Platform 2.7 with the automation orchestrator
beside it. [docs/VERIFICATION.md](docs/VERIFICATION.md) has the lab exit
tests, their results and what the lab cannot show.

The diagram shows the transports the design uses. Four are built: REST pull,
management syslog, the object-audit tail and OTLP push into a Prometheus
receiver with Alertmanager. Kafka waits for Purity//FB 4.10 (see the roadmap
at the end of this page).

```mermaid
flowchart LR
  subgraph fb["FlashBlade"]
    rest["REST<br/>alerts, audits, sessions, hardware, LLDP,<br/>space and performance history, clients, quotas, links"]
    mlog["management syslog<br/>purity.alert / purity.audit / purity.test"]
    dlog["data-audit syslog<br/>user, client_ip, path, op_name, result"]
    oaud["object audit<br/>CloudTrail objects in a log bucket"]
    kafka["object notifications<br/>Kafka topic (4.10)"]
    otlp["OTLP push<br/>telemetry targets (4.6.4)"]
  end
  subgraph rb["ansible-rulebook"]
    ev["purefb_events"]
    sl["purefb_syslog"]
    oa["purefb_object_audit"]
    kf["ansible.eda.kafka (4.10)"]
    am["ansible.eda.alertmanager"]
    rules["rulebooks: gates, switches, approvals"]
  end
  prom["Prometheus OTLP receiver<br/>+ Alertmanager"]
  pb["playbooks: everpure.flashblade"]
  rest -->|poll| ev --> rules
  mlog --> sl --> rules
  dlog --> sl
  oaud -->|boto3 tail| oa --> rules
  kafka --> kf --> rules
  otlp --> prom -->|webhook| am --> rules
  rules -->|run_playbook| pb -->|"grow, quota, LED, QoS, window, key disable, legal hold, re-attach, revert, ask"| fb
```

## Quick start

Requirements:

- Python 3.9+ and Java 17+ (for ansible-rulebook).
- ansible-rulebook 1.3.x and ansible-core 2.17 are the tested versions;
  `requirements.txt` holds the minimums.
- `everpure.flashblade` >= 1.29.0 and `ansible.eda` >= 2.13.0
  (`requirements.yml`).
- py-pure-client >= 1.98.0, and boto3 >= 1.26 for the object-audit source and
  the S3 task file.
- Prometheus 3.x with its OTLP receiver and Alertmanager, only for the
  telemetry path ([prometheus/README.md](prometheus/README.md)).

The code is written against Purity//FB 4.6.4 and 4.8.8 (REST 2.21 and 2.30).
Some features have their own floor:

- The maintenance-window gate needs 4.5.2 (REST 2.16) and reads false on
  anything older.
- Object audit needs 4.6.3 (REST 2.20).
- Telemetry targets and metric policies are served on REST 2.21. The modules
  reach them over REST directly, because the SDK names them from FB_2_29 only.

```
python3 -m venv venv && . venv/bin/activate
make deps                                   # pip install -r requirements.txt; ansible-galaxy collection install -r requirements.yml; make collection
cp env.example ~/.flashblade-eda.env        # URLs and tokens for the arrays, the FB_A_S3_* keys of the object side, APPROVAL_TOKEN, GIT_WEBHOOK_SECRET; optional AO_CLIENT_*, SLACK_WEBHOOK_URL; chmod 600
cp vars/example.yml vars/local-lab.yml      # edit: arrays, absolute paths (alert_log, request_dir, baseline_dir), baselines, thresholds, switches
cp inventory/example.yml inventory/local-lab.yml
./run.sh extensions/eda/rulebooks/alerts.yml -v
```

The repository is the collection `sdodsley.flashblade_eda` (`galaxy.yml` at
the root), and ansible-rulebook resolves the project's plugins from the
installed collection by FQCN: the event sources
`sdodsley.flashblade_eda.purefb_events`,
`sdodsley.flashblade_eda.purefb_syslog` and
`sdodsley.flashblade_eda.purefb_object_audit`, the event filter
`sdodsley.flashblade_eda.jinja_safe` on the stock sources, the eleven array
modules under `plugins/modules/` (`sdodsley.flashblade_eda.purefb_log_target`
and its siblings), the `llm_chat` module beside them and the filters of the
brief under `plugins/filter/`. `make collection`, which `make deps` runs last,
builds the tarball into `build/` and installs it under `./collections`;
[docs/PACKAGING.md](docs/PACKAGING.md) has the details.

`run.sh` sources `env.sh`, which:

- loads `~/.flashblade-eda.env` (override with `FBEDA_ENV`);
- activates `./venv` (`FBEDA_VENV`), or else expects `ansible-rulebook` on the
  PATH and says so;
- puts `./collections` (when that directory exists) and
  `~/.ansible/collections` on `ANSIBLE_COLLECTIONS_PATH`, where the FQCN names
  resolve from;
- defaults `FBEDA_VARS` to `vars/local-lab.yml` and `FBEDA_INVENTORY` to
  `inventory/local-lab.yml`.

`run.sh` then starts the rulebook and passes `APPROVAL_TOKEN` and
`GIT_WEBHOOK_SECRET` to ansible-rulebook with `--env-vars` when they are set.
That is how the webhook rulesets read them: `{{ APPROVAL_TOKEN }}` in a
rulebook is an environment variable, not a vars-file key.

Four things to get right on the first run:

- **Arrays.** The example vars and inventory name two arrays, `fb-a` and
  `fb-b`. Either fill in both the `FB_A_*` and `FB_B_*` pairs in the env
  file, or remove `fb-b` from `purefb_arrays` and from the inventory. The
  source plugin refuses to start when a listed array's environment
  variables are empty.
- **Paths.** `alert_log` and `request_dir` default under `/var`
  (`/var/log/flashblade-eda/alerts.log`, `/var/lib/flashblade-eda/requests`),
  which needs root or a directory created and chowned beforehand; for a
  local run point them at a directory the rulebook user can write.
  `baseline_dir` (default `/opt/flashblade-eda-baseline`) is a separate
  checkout of the baseline repository, not this tree.
- **Credentials.** Tokens and URLs reach the plugin through
  `api_token_env` / `fb_url_env` and the playbooks through the inventory's
  `lookup('env', ...)` into `fb_url` and `api_token`, so no vars file holds
  a secret. Give the polling token a `readonly` role; the plugin only
  issues GETs. The remediation playbooks use the inventory credential,
  which should be a dedicated service account named in `automation_users`.
- **Object store.** The object side needs an account, three buckets and
  three users on the array ([docs/HARDWARE_NOTES.md](docs/HARDWARE_NOTES.md),
  "Object audit") and their keys in the env file: `FB_A_S3_ENDPOINT` (the
  data VIP), `FB_A_S3_ACCESS_KEY` / `FB_A_S3_SECRET_KEY` (the read-only
  tail user) and `FB_A_S3_STATE_ACCESS_KEY` / `FB_A_S3_STATE_SECRET_KEY`
  (the state user that writes the cursor copy, the request objects and the
  receipts). `object_audit_arrays` and `object_store` in the vars file name
  those variables; nothing reads a key from a vars file or a command line.

## What it does

| Rulebook | Source | Fires on | Action |
| --- | --- | --- | --- |
| `alerts.yml` | alerts | alert opened, severity raised, closed | routes through the alert-code runbook map (`alert_runbooks`: notify, ticket, or per-code tasks under `playbooks/runbooks/<code>.yml`) with the array's own action text and KB link, then sets the alert's `flagged` bit as the handled marker; already-open alerts arrive as `initial` and are logged |
| `change_control.yml` | audits, webhook | a governed command (`governed_commands`) by anyone but the automation account; a destructive subcommand by a human; a signed git push | NTP and DNS reconciled from the baseline files and the user reported; everything else and every human destroy notified with user, address, interface, command, subcommand and arguments; the automation's own change logged |
| `config_drift.yml` | config | NTP, DNS, directory service, eradication delay and manual eradication, admin lockout and password settings, SSO, Active Directory join, missing data-audit syslog target vs the baseline keys | NTP and DNS reapplied (`purefb_ntp`, `purefb_dns`); the rest notify |
| `health.yml` | health | hardware component whose status is an issue; LAG degraded (status, or `lag_speed` under the sum of its ports); blade or drive issues; component recovered; remote assist, maintenance window | hardware issue outside a window: identify LED (`purefb_hardware`) with the component's LLDP neighbour (switch, port) in the record; inside a window: logged; LAG degraded: critical notify naming the switch ports; blade and drive issues: critical notify once a day per array, and again when their number changes; recovery: notify |
| `capacity.yml` | telemetry, webhook | used % over `capacity_risk_pct`; days-to-full from the array's 7-day space history under `capacity_days_to_full_warning`; a file system at `fs_quota_grow_pct` of a hard quota; an approval (bearer token) | approval request listing pending-eradication file systems, buckets and snapshots and the top growers; reclaim only when approved; `grow_fs.yml` grows a hard-limited file system by `fs_grow_step_pct` up to `fs_grow_max_bytes` behind `fs_auto_grow`, and asks above the cap; with `s3_requests_enabled` both requests are also written to `<log_bucket>/requests/<id>.json` for the S3 approval inbox of `object_audit.yml` |
| `object_audit.yml` | purefb_object_audit, audits | a canary object read by a key not in `canary_readers`; a honey-suffixed key touched; a landing marker (`_SUCCESS`, `manifest.json`) written under a landing prefix; an object written under an evidence prefix; an approval object written under `approvals/` in the log bucket; an access-denied storm, an error storm or a mass delete in one log object; the log bucket at `log_bucket_quota_warn_pct` of its quota; no log object for `stale_rotations` rotations; a bucket without an enabled audit policy, a disabled policy or a member bucket without a filter; a human `purepolicy`, `purelog` or `purebucket` change to the audit configuration (audits signal) | `canary.yml` disables the key (`PATCH /object-store-access-keys enabled false`) behind `canary_auto_disable_key`, else notify critical; honey and mass delete notify critical; `landing.yml` records the dataset and, behind `landing_enabled`, runs `landing_command` with the dataset, writer and source address in its environment; `lock_on_arrival.yml` puts a legal hold on the object behind `legal_hold_on_arrival` (off by default); `s3_approval.yml` runs the proposed action of a request whose approval a key in `approval_keys` wrote and leaves a receipt; `s3_anomaly.yml` notifies critical and disables the top key behind `anomaly_auto_disable_key`; `auditor_guard.yml` raises the log bucket quota by `log_bucket_quota_step_pct` within `log_bucket_quota_max_bytes` (0 = notify only) and re-attaches the policy, log target and filters from `audit_baseline` behind `audit_auto_reattach`, else records what it would do, naming the human when there is one; a stale log pages when `audit_log_expected_continuous` |
| `posture.yml` | posture | a public bucket; a world-open NFS export rule (client `*`, `rw`); an access key older than `key_max_age_days`; a certificate within `cert_warn_days` of expiry; a bucket without audit coverage; an SMB share policy granting Everyone full control | `posture_revert.yml` blocks public access (`purefb_bucket block_public_access`) behind `posture_auto_revert`, else notify warning; `renew_certificate.yml` renews a certificate the array issued to itself for `certs_renew_days` with `purefb_certs` behind `certs_auto_renew` (a CA-issued or external one is recorded as needing a human); the rest notify, once a day per array |
| `quota_user.yml` | alerts (1106, 1107) | a user or group quota alert opened or updated | `user_quota.yml` reads the quota and usage for that file system and user, notifies, and behind `auto_raise_user_quota` raises it by `user_quota_step_pct` up to `user_quota_max_bytes` (`purefb_userquota`, `purefb_groupquota`) |
| `client.yml` | telemetry | array write latency at `baseline_latency_ratio` times the same half hour last week and one NFS or SMB client holding `client_min_share_pct` of ops for `client_consecutive_polls`; a file system holding `qos_cap_min_share_pct` in the same state; a capped file system normal for `qos_lift_normal_polls` | the client's IP mapped to an inventory host and read-only diagnostics run there behind `client_actions_enabled`; a QoS policy `eda-cap-<fs>` created and assigned behind `qos_auto_cap`; the cap lifted |
| `contain.yml` | telemetry, webhook | one client holding `contain_min_share_pct` of the array's ops for `contain_consecutive_polls` polls while array write latency is at `baseline_latency_ratio` times last week's (`baseline_known`); a file system holding that share for that long with no cap on it; a tarpitted file system normal for `contain_release_normal_polls`; `{array, action, client, file_system}` under the bearer token on `locks_port` | `quarantine_client.yml` downgrades the client to read-only behind `ir_auto_contain` (its legacy `nfs.rules` entry rewritten from `rw` to `ro`, or an export-policy rule `client <ip> permission ro` inserted before the policy's first rule), else notify critical; a client in `contain_exclude_clients` or one of the array's own addresses is refused and `contain_exclude_file_systems` are skipped; `tarpit.yml` creates the QoS policy `eda-tarpit` at `tarpit_ops_per_sec` and assigns it behind `ir_auto_tarpit` (a file system already carrying a policy, or one matching `contain_exclude_file_systems`, is recorded and left alone), and lifts it when the file system is calm; the webhook quarantines or releases a client, breaks a dead client's sessions and locks (`release_locks.yml` through `purefb_fs_session`, the approver named in the record) and applies or lifts the tarpit by hand |
| `replication.yml` | replication | an array connection whose status is not `connected`, and its return; a replica link paused; a link whose status is outside `replication_ok_statuses` or whose lag is over `replication_lag_warn_s`, escalating after `replication_escalate_polls` polls; a link recovered; the per-poll summary | notify at critical for a connection down (once an hour per array and remote), at warning for an unhealthy or lagging link (1-hour throttle per link), critical once escalated (6-hour throttle); `replication_resume.yml` resumes a paused bucket link (`purefb_bucket_replica paused: false`, the link's target and credential read first) behind `replication_auto_resume`, else notify; a connection back and a link recovered are logged; the summary is logged at debug |
| `maintenance.yml` | webhook, audits | `{array, action: open, extend or close, hours}` under the bearer token; a window a human opened (`puremaintenance` in the audit stream) | `maintenance_window.yml` posts, re-posts or deletes the array's one window; the human window is logged |
| `sessions.yml` | sessions, alerts (1140, 1123) | a login from outside `admin_cidrs`; `failed_login_count` failed authentications by one user from one address; the superuser-password-login and default-password alerts | notify |
| `syslog.yml` | purefb_syslog | `purity.alert`, `purity.audit` and `purity.test` lines pushed by the array; data-audit JSON records when a `data-audit` syslog target points here | fast notification seconds after the fact (an alert at its severity while open, a notice at info when it closes); the REST plugin owns every action |
| `alertmanager.yml` | ansible.eda.alertmanager | alerts from `prometheus/flashblade.rules.yml` on the array's OTLP push, by `alertname`: `FlashBladeTelemetrySilent`, `FlashBladeHealthNotOk`, `FlashBladeCapacityHigh`, `FlashBladeLatencyHigh`, `FlashBladeConnectorErrors`, `FlashBladeReplicationStalled`, any other firing alert, every resolved one | `telemetry_check.yml` tells a pipeline fault from a dead array or a dead receiver (the array's own `GET /telemetry-targets/test`, the management VIP, `prometheus_url`) and records its `verdict`; health not ok notifies critical; capacity high raises a capacity request (`capacity_request.yml`, mirrored to S3 when `s3_requests_enabled`); latency, connector errors and a stalled replication notify warning; other firing alerts notify at their severity label (default warning); resolved alerts notify info |
| `housekeeping.yml` | ansible.eda.tick | every `housekeeping_interval` seconds (default 3600) | `selftest.yml` checks REST, the state bucket, the audit policy, the telemetry target and Prometheus (`selftest_checks`; one record, critical when a check failed); `showback.yml` writes the day's ledger `<showback_prefix><date>/<array>.json` (file systems, buckets, accounts, totals) to `showback_bucket` once a day; `dr_drill.yml` runs the drills listed in `dr_drills` at `dr_drill_hour` UTC, once a day per file system (promote the replica on the peer, wait, read it, demote; a critical record on any failure, the demote in an always block) |

Three kinds of gate decide what an event may do.

**Maintenance windows.** `maintenance_active` comes from one cached
`/maintenance-windows` read per array and is false where the endpoint is
absent. It travels on alert, audit, session, health, hardware, config, posture
and replication events (the summary, each replica link and each connection
event) and holds back the alert runbooks, the reconcile and the identify LED.
Telemetry events carry no flag, so the file system grow, the client
diagnostics, the QoS cap, the quarantine and the tarpit also run inside a
window. The array itself keeps routing the alert codes it exempts from a
window (1101, 1106 and 1107 among them), so the quota rules fire inside one
too.

**The automation's own changes.** `automation_users`, plus the
`pure/py-pure-client` user agent (reported as `automation_agent`), keeps the
audit-driven rules from reacting to the automation's own changes. On S3 events
`by_automation` does the same for records written by `automation_keys` (the
tail and state keys by default).

**Switches.** Twelve per-site switches fall back to notify when off:
`fs_auto_grow`, `auto_raise_user_quota`, `client_actions_enabled`,
`qos_auto_cap`, `canary_auto_disable_key`, `anomaly_auto_disable_key`,
`audit_auto_reattach`, `posture_auto_revert`, `ir_auto_contain`,
`ir_auto_tarpit`, `replication_auto_resume` and `certs_auto_renew`. Two more
are off until the site turns them on: `legal_hold_on_arrival` (a hold only
adds protection and the array audits it back) and `landing_enabled` (the
ingest command; an arrival is logged otherwise). The reapply, the reconcile
and the identify LED have no switch. Breaking a client's locks and sessions
has no automatic path, only the approval webhook on `locks_port`.
`orchestrator_enabled` hands the capacity and paused-link decisions to the
automation orchestrator ("Orchestrator handoff" below), and
`s3_requests_enabled` adds the S3 approval inbox to the request paths.

Every record a playbook writes to the alert log carries `time`, `kind`,
`severity` and `array`, and every notification also reaches Slack when a
webhook is configured ("Notifications" below).

## Layout

```
galaxy.yml, meta/runtime.yml           the repository root is the collection sdodsley.flashblade_eda (docs/PACKAGING.md)
extensions/eda/plugins/event_source/   purefb_events.py (REST pull, eight signals), purefb_syslog.py (push),
                                       purefb_object_audit.py (boto3 tail of the object-audit log bucket)
extensions/eda/plugins/event_filter/   jinja_safe.py (on the stock ansible.eda sources: keeps template delimiters in
                                       event strings inert, as the project's own sources do themselves)
extensions/eda/rulebooks/              one rulebook per domain (table above), sources named by FQCN, every stock
                                       source filtered by jinja_safe
extensions/eda/rulebooks/platform/     the platform variants (run_job_template, no webhook or tick rulesets), generated by
                                       tools/platform_rulebooks.py and run as activations on the platform
plugins/modules/                       purefb_log_target, purefb_audit_policy, purefb_bucket_audit_filter (the object-audit
                                       configuration), purefb_telemetry_target, purefb_telemetry_policy, purefb_maintenance,
                                       purefb_qos, purefb_fs_session, purefb_legal_hold, purefb_alert_flag, purefb_eradication:
                                       what the collection has no module for yet
                                       llm_chat: one answer from a language model, held to a fixed list for the labels of the brief
plugins/filter/                        brief.py: the notifications of a window grouped, counted and labelled (playbooks/brief.yml)
playbooks/                             notify, alert_runbook (+ runbooks/<code>.yml), flag_alert, identify_led, reconcile,
                                       apply_baseline, remediate_ntp, remediate_dns, capacity_request/reclaim,
                                       orchestrator_post, grow_fs, user_quota, client_diagnose, qos_cap, qos_lift,
                                       maintenance_window, session_check, canary, s3_anomaly, landing, lock_on_arrival,
                                       s3_approval, auditor_guard, posture_revert, telemetry_setup, telemetry_check,
                                       quarantine_client, tarpit, release_locks, replication_resume, dr_drill
                                       (+ tasks/dr_drill_one.yml, one drill), showback, selftest, renew_certificate, brief
                                       (+ tasks/brief_label_one.yml, one group's label),
                                       tasks/resolve_array.yml (the array's URL and token), tasks/fb_rest.yml (one raw
                                       REST call for the endpoints the collection has no module for), tasks/s3_object.yml
                                       (one S3 get, head, put or legal hold with the keys read from the environment),
                                       tasks/llm_text.yml (one answer from a language model, or none)
prometheus/                            flashblade.rules.yml (generated from the lab array's twelve metric policies),
                                       prometheus.example.yml (the OTLP receiver, no scrape jobs), alertmanager.example.yml
                                       (routing to the EDA listener), README.md (how the array pushes, how to run the
                                       receiver and Alertmanager, the ssh tunnel, the generator, the silence rule)
orchestrator/                          workflow definitions for the automation orchestrator (two EDA routes, four day-2
                                       forms, the scheduled drill) and job_templates.txt (orchestrator/README.md)
aap/                                   seed.yml, vars, inventory, the credential type JSON and the execution and decision
                                       environment definitions that build the platform objects (aap/README.md)
decision-environment/                  Containerfile and ansible-builder definition on ansible-rulebook v1.3.2; both build and
                                       install the collection (`make de`)
slack/approval_bot.py                  Slack Socket Mode bot: approval cards with Approve and Reject buttons for the
                                       orchestrator and the controller (slack/README.md)
tools/telemetry_rules.py               writes prometheus/flashblade.rules.yml from an array's /telemetry-metrics-policies/rules
tools/platform_rulebooks.py            writes extensions/eda/rulebooks/platform/ from the standalone rulebooks
tools/activation_audit.py              compares every FlashBlade activation's extra vars with the site vars and, with
                                       --recreate, recreates the drifted ones (aap/README.md, "Checking the activations")
tools/activation_restart.py            starts the FlashBlade activations that stay down once the EDA API answers
                                       again, after a host reboot, and with --reset clears the platform's count
                                       of failed starts (aap/README.md, "After a host reboot")
tools/ao_lint.py, tools/ao_sync.py     offline linter for the definitions (`make lint-ao`); import into an orchestrator
baseline/                              schema of the git baseline (README); the real <array>.yml files live in a separate checkout
vars/example.yml, inventory/example.yml  copy to vars/local-<site>.yml and inventory/local-<site>.yml (gitignored)
env.example, env.sh, run.sh            env file template, shared environment setup, launcher
tests/                                 unit/ (no array needed: fake SDK, boto3 and requests clients, in-process fakes for the
                                       orchestrator API, the controller and Slack), mock_orchestrator.py, fixtures (events,
                                       an Alertmanager payload, the generator's listing and golden rule file, one bad
                                       definition per lint rule), replay rulebooks, e2e_sources.sh (everything it writes
                                       goes under tests/out/)
docs/                                  DESIGN.md (design and scope), VERIFICATION.md (the lab exit tests), HARDWARE_NOTES.md
                                       (array, rulebook and platform behaviour), ORCHESTRATOR.md (the handoff contract),
                                       PACKAGING.md (the collection, its build and the decision environment)
Makefile                               `make check` runs what CI runs; `make collection` builds and installs the collection;
                                       `make de` builds the decision environment image
requirements.txt, requirements.yml     Python packages and the two collections (everpure.flashblade >= 1.29.0)
```

## The source plugins

`purefb_events` polls one or more arrays with py-pure-client and emits plain
fact events; policy lives in the rulebooks. `arrays` is a list, or a JSON
string that decodes to one so that a platform credential can inject it as a
single variable. One instance can run several signals, each on its own
`<signal>_interval`, and every REST call is bounded by `request_timeout`
(default 30 s). The client is built for the REST version the array serves
(2.21 on 4.6.4, 2.30 on 4.8.8) and the code calls nothing that version lacks:

| Signal | Endpoints | Events |
| --- | --- | --- |
| alerts | `/alerts` (state != closed, with an unfiltered fallback), diffed locally; FlashBlade has no `/alerts/events` and its alerts are open or closed, nothing else | `purefb_alert` with transition initial / opened / updated / closed, code, severity, component, summary, action, KB link, `flagged`, `variables`, `age_s`, `resolved_after_s`, `severity_raised` |
| audits | `/audits` newest N, cut at a local time cursor | `purefb_audit` with user, `user_agent`, `ip_address`, `user_interface`, command, subcommand, arguments, `by_automation`, `automation_agent`, `destructive` |
| sessions | `/sessions`, cursor on `start_time` | `purefb_session` with event, `event_count`, user, location, method, interface |
| health | `/hardware`, `/blades`, `/drives`, `/link-aggregation-groups`, `/hardware-connectors`, `/network-interfaces/neighbors` (LLDP, cached), `/maintenance-windows`, `/support`, `/arrays` | `purefb_health` (issue lists and counts, LAGs, blade and drive counts, window list, remote assist, open alerts), `purefb_hardware` per issue with its LLDP neighbour, `purefb_hardware_recovered`, `purefb_lag` on degradation and recovery with the member ports and their switch ports |
| telemetry | `/arrays/space` (+ 7-day history, by type), `/file-systems` and `/buckets` space (growth tracked across polls), `/arrays/performance` (+ same half hour last week), `/arrays/nfs-specific-performance`, `/arrays/clients/performance`, `/file-systems/performance` and `/buckets/performance` top N (plus anything whose QoS policy starts with `eda-cap-` or is `eda-tarpit`), destroyed objects | `purefb_capacity` (days_to_full, file system and object store growth, pending eradication counts, top growers, drr_drop, snapshot_surge), `purefb_fs_quota` per file system at `fs_quota_warn_pct` of a hard quota, `purefb_array_performance` (baseline ratios, write_surge), `purefb_client_performance` (ops share and streaks per client address; the array names a row `address:port` and the plugin splits them into `client` and `client_port`), `purefb_fs_performance` and `purefb_bucket_performance` (ops share, `eda_capped` for any `eda-cap-*` policy, `eda_tarpit` for the `eda-tarpit` policy) |
| config | `/arrays`, `/dns`, `/directory-services`, `/active-directory`, `/admins/settings`, `/sso/saml2/idps`, `/syslog-servers`, `/smtp-servers`, `/alert-watchers`, `/support` | `purefb_config` (csv fields for the list values, `syslog_data_audit_servers_csv`, `ad_joined`, eradication and admin settings) |
| posture | `/buckets` (`public_status`, `public_access_config`), `/audit-object-store-policies` and their members, `/nfs-export-policies/rules` and the legacy `nfs.rules` of each file system, `/object-store-access-keys`, `/certificates`, the SMB share policies' rules; each read optional, so an array without the endpoint reports an empty list | `purefb_posture` once per poll with `public_buckets`, `uncovered_buckets` (not a member of an enabled audit policy, minus `coverage_exclude` and destroyed buckets), `world_open_exports` (client `*` with `rw`, minus `posture_exclude_file_systems`), `old_keys` older than `key_max_age_days`, `disabled_key_count`, `expiring_certs` within `cert_warn_days`, `smb_everyone_full_control`, a count for each list, `issue_count`, `purity_version` |
| replication | `/array-connections`, `/targets` (S3 replication targets), `/file-system-replica-links`, `/bucket-replica-links`; each read optional, so an array without the endpoint reports an empty list | `purefb_replication` once per poll with the connections (`remote`, `status`, `type`, `version`, `replication_addresses`, `management_address`, `encrypted`, `throttled`), `connections_down` (status not `connected`), the S3 targets and `targets_down`, `fs_links` and `bucket_links` (`status`, `status_details`, `direction`, `paused`, `lag_ms`, `recovery_point_age_s`, `policies`, the bucket backlog), `links_unhealthy` (status outside `replication_ok_statuses`), `links_paused`, `links_lagging` (over `replication_lag_warn_s`), `max_lag_ms`, `issue_count`, `maintenance_active`; `purefb_replica_link` per link with an issue (not ok, paused or lagging) and once more on recovery, with `kind` (file_system or bucket), `local`, `remote`, `remote_object`, `unhealthy`, `lagging`, `paused`, `recovered`, `consecutive_issue_polls` and `escalate` at `replication_escalate_polls`; `purefb_array_connection` per connection whose status changed since the last poll (every connection on the first) with `status`, `previous_status` and `connected` |

Every event carries `array`. Alert, audit, session, health, hardware, config,
posture and replication events also carry `maintenance_active` ("What it does"
above). A poll failure arrives as `purefb_poll_error` with a consecutive count
and an `escalate` flag at `poll_error_escalate`, and polling continues. A
signal name the plugin does not know is refused at start-up. The plugin
docstring has the full argument and field lists.

`purefb_object_audit` tails the log bucket an object-audit policy writes into.
It uses boto3 against the array's data VIP (path-style addressing;
`verify_ssl` defaults to false for the array's self-signed certificate) with
the read-only tail key named by `s3_access_key_env` / `s3_secret_key_env`.
py-pure-client is used only when `api_token_env` is given, for the policy,
log-target and bucket reads behind the health event.

The log objects are keyed
`<array id>/<log_name_prefix>/<yyyy>/<mm>/<dd>/<HHMMSS>.A<authority>.<sequence>.log`.
`HHMMSS` is the start of the rotation window. Each authority (blade partition)
that had records in a window writes one object seconds after the window
closes, and an idle window writes none. Lexical order of the keys is time
order. Each object is plain NDJSON: one CloudTrail-style record per line, no
gzip and no `Records` wrapper.

The plugin lists with `StartAfter` from a floor `late_windows` rotations back,
so it picks up late authorities of a window it has already seen, and skips the
keys it has seen. It emits:

- for each record of a new object, oldest first, one `purefb_s3_event` with
  the record's fields (`bucket`, `key`, `event_name`, `access_key_id`, `user`,
  `source_ip`, `error_code`, `version_id`, `log_object`) and the booleans the
  rules test (`canary`, `canary_allowed`, `landing` with `dataset`,
  `evidence`, `honey`, `approval` and `request` with `request_id`, `denied`,
  `delete`, `by_automation`);
- for each object, one `purefb_s3_rollup` (counts by event name, access key,
  source address and error code; `error_storm`, `denied_storm`,
  `mass_delete`);
- once per poll, one `purefb_audit_health` with the newest log object's age
  and `stale`, the log bucket's used bytes against its quota, the audit
  policies with their log targets and members, `uncovered_buckets`,
  `members_without_filters` and `healthy`. The REST-derived fields read empty
  without a token, and `rest_available` says so.

The cursor (the last key and the seen keys of the retained windows) is a file
under `cursor_dir`, written atomically, plus a copy at
`cursors/object_audit/<array>.json` in `state_bucket` when the state key is
given. `replay_objects` N re-emits the newest N objects at start-up, for
tests. Latency is one rotation (5 minutes on the lab array) plus seconds,
until Kafka at 4.10.

`purefb_syslog` listens on UDP and TCP for what the array's syslog servers
send and emits one event per line, named by kind: `purefb_syslog_alert`,
`purefb_syslog_audit`, `purefb_syslog_test`, `purefb_syslog_other`,
`purefb_file_event` and, from the sliding windows over the file events,
`purefb_file_activity`. What a line holds depends on the `services` of the
FlashBlade syslog server that sent it:

- **`management`:** the line is one of the Purity layouts, and the listener
  parses two of them into fields. `purity.alert` is
  `<SEVERITY> <State> - <array>: (Alert ID: <uuid>) <subject> [<code>]`, the
  state one or more words, with the `Severity:`, `State:`,
  `First Seen UTC Time:`, `Array Name:`, `Suggested Action:` and
  `Knowledge Base Article:` fields in the detail. `purity.audit` is `Adding
  audit entry. GUID=..., ID=..., Time=..., User=..., Location=...,
  UI=CLI|GUI|REST, Command=..., Subcommand=..., Arguments=...`.
- **`data-audit`:** each line is one JSON object (`pf: fb`, `user`,
  `client_ip`, `proto`, `fs`, `path`, `op_name`, `result`; up to 128 KB per
  line), which the listener emits as `purefb_file_event`. It tallies deletes,
  create+delete pairs and extension-changing renames per file system, user and
  client, and emits `purefb_file_activity` once a window crosses a threshold.
  A FlashArray sends the same JSON with `pf: fa`, so one parser serves both.

`allowed_sources` restricts the senders the listener accepts (empty = any),
and `hostnames` maps an array's own name or its syslog hostname to the
inventory name. On the array, `everpure.flashblade.purefb_syslog` creates the
server with `tcp://<eda host>:5140` and the services it should carry.

The project's own sources emit every string of an event as plain text, and
every stock `ansible.eda` source entry (webhook, Alertmanager, tick) runs the
`jinja_safe` event filter
(`extensions/eda/plugins/event_filter/jinja_safe.py`), which does the same for
text that comes from outside the array. It puts a space after each template
delimiter (`{{`, `{%`, `{#`, after the `#` of `#jinja2` and the `$` of
`$ANSIBLE_VAULT`) in every string of the event, keys and nested values
included, so event text is data when a playbook renders it: an alert summary,
a syslog line, an object key, a webhook body or an LLDP neighbour name is
reported as text and never evaluated. Numbers, booleans and null are
unchanged, the names FlashBlade allows carry no brace, and applying the filter
twice changes nothing. The rules hand event text to the playbooks as text and
the playbooks keep it as text in their records.

The push path needs no plugin of this repository:

- `purefb_telemetry_target` points the array's OTLP push at a Prometheus 3.x
  OTLP receiver. The endpoint is `<host>:9090/api/v1/otlp/v1/metrics` without
  a scheme, the transport is `otlp-http-protobuf-without-tls` for a plain
  receiver and the `source` is one of the array's data VIPs.
- `purefb_telemetry_policy` attaches the target to the twelve built-in metric
  policies.
- `telemetry_setup.yml` does both and then runs the array's own delivery test
  (`GET /telemetry-targets/test`).
- `tools/telemetry_rules.py` reads the array's
  `/telemetry-metrics-policies/rules` and writes
  `prometheus/flashblade.rules.yml`. Each policy gets one
  `FlashBladeTelemetrySilent` alert on `absent_over_time` of its first metric
  over twice its resolution or `telemetry_silence_minutes`, whichever is
  longer; the two per-client policies get none, because they push nothing
  while no client is active. The file also holds `FlashBladeHealthNotOk`,
  `FlashBladeCriticalAlertOpen`, `FlashBladeCapacityHigh`,
  `FlashBladeLatencyHigh`, `FlashBladeConnectorErrors` and
  `FlashBladeReplicationStalled`.

Every alert carries an `array_name` label copied from the `device_name`
resource attribute Prometheus promotes, because a rulebook condition cannot
index a label by a variable name. An array names itself there by its own host
name, not by its inventory name (`fb-a`), so `telemetry_array_names` in the
vars file maps the device name to the inventory name. Alertmanager posts the
alerts to `ansible.eda.alertmanager`, and `alertmanager.yml` runs the same
playbooks as the pull path.

With push there is no `up == 0`: silence is the signal, and
`telemetry_check.yml` decides whether the array, the receiver or the path
between them went quiet by asking all three.
[prometheus/README.md](prometheus/README.md) has the receiver, Alertmanager
and reverse-tunnel set-up.

## State without tags

FlashBlade has no tags on file systems or buckets, so nothing from the
FlashArray project's `eda` tag namespace carries over. State that must survive
a rulebook restart lives on the array as a name or a bit, or in a file:

- The QoS cap is a policy named `eda-cap-<file system>`, which the telemetry
  signal reads back as `eda_capped`. The tarpit is the one policy
  `eda-tarpit`, read back as `eda_tarpit`.
- A handled alert has its `flagged` bit set.
- A quarantined client is its export-policy rule
  `client == <ip>, permission ro`, or its legacy `nfs.rules` entry turned
  `ro`.
- The approval request is a file under `request_dir`.
- The maintenance window is itself the state.

The rest lives in the design's two buckets in the account `eda`:

- `eda-state` (versioning only) holds the tail's cursor copy at
  `cursors/object_audit/<array>.json`, the daily showback ledger under
  `showback/<date>/<array>.json` and the DR drill markers under
  `showback/dr/<date>-<file system>.json` that stop a second drill the same
  day. It is not Object-Locked, because the cursor is rewritten every poll.
- `eda-log` (versioning plus Object Lock in governance mode, a default
  retention of 90 days in production and 1 day on the lab, a soft quota) holds
  the audit log objects under `<array id>/audit_/`, the request objects under
  `requests/<id>.json` (written by `grow_fs.yml` and `capacity_request.yml`
  when `s3_requests_enabled`), the approvals under `approvals/<id>.json` and
  the receipts `s3_approval.yml` writes under `receipts/<id>.json`. An audit
  filter on `s3:PutObject` under `approvals/` and `requests/` makes the
  approver's own PutObject the provenance.

The demo's data bucket, `eda-data`, is Object-Locked without a default
retention so that `lock_on_arrival.yml` can hold single objects.

## Notifications

Every rule that notifies runs `playbooks/notify.yml`, which appends a record
to the alert log and, when `SLACK_WEBHOOK_URL` is set, posts the same record
to a Slack incoming webhook. The alert runbook map is the exception:
`alert_runbook.yml` writes its own ticket or notify record and posts nothing.
The webhook URL comes from the env file or, on the platform, from the
`Slack webhook - flashblade-eda` credential on the notify template.

The post carries an icon for the severity, the severity, the subject with the
array named once, and the detail on the next line, escaped for Slack. Only
records at or above `slack_min_severity` are posted (an extra var, else
`SLACK_MIN_SEVERITY` in the environment, else warning). A failed post is
reported in the job and never fails the notification: the alert log is the
record, Slack is the pager.

On the platform `aap/seed.yml` also creates the notification template
`Slack - flashblade-eda` (bot token, `chat:write`), which posts job failures
and the controller-tier workflow's approval events with their links into the
platform. `slack/approval_bot.py` puts the pending orchestrator and controller
approvals in the channel as cards with Approve and Reject buttons ("Slack"
below, [slack/README.md](slack/README.md)).

The rulesets that listen on the network are bound and authenticated
differently (see also [SECURITY.md](SECURITY.md)):

- **Approvals, maintenance windows and containment** (`approval_port`,
  default 5001; `maintenance_port`, default 5003; `locks_port`, default
  5004): the POST must carry `Authorization: Bearer $APPROVAL_TOKEN`. On
  `locks_port` the body is `{array, action, client, file_system}` with
  `action` one of `quarantine` or `release` (`quarantine_client.yml`),
  `release_locks` (`release_locks.yml`: the client's sessions and locks,
  `file_system` optional) or `tarpit` or `lift` (`tarpit.yml`,
  `file_system` required). Lock breaking has no automatic path; this
  webhook is its only entry. A body is accepted only when its fields are
  well-formed: `array` and `approver` as plain names (letters, digits,
  `_`, `.`, `-`), `file_system` as a file system name, `client` as an IPv4
  or IPv6 address and `request_id` as an id; a request that does not fit
  is logged by the ruleset's last rule and starts nothing.

      curl -s -X POST http://<eda host>:5001/endpoint \
        -H "Authorization: Bearer $APPROVAL_TOKEN" -H 'Content-Type: application/json' \
        -d '{"request_id": "<array>-<digits>", "approve": true, "approver": "jane", "action": "eradicate_pending"}'
      curl -s -X POST http://<eda host>:5003/endpoint \
        -H "Authorization: Bearer $APPROVAL_TOKEN" -H 'Content-Type: application/json' \
        -d '{"array": "fb-a", "action": "open", "hours": 2}'
      curl -s -X POST http://<eda host>:5004/endpoint \
        -H "Authorization: Bearer $APPROVAL_TOKEN" -H 'Content-Type: application/json' \
        -d '{"array": "fb-a", "action": "release_locks", "client": "192.0.2.10", "approver": "jane"}'

- **Alertmanager** (`alertmanager_host`, `alertmanager_port`, default
  5002, path `/alerts`): `ansible.eda.alertmanager` has no token option.
  Bind it to an interface only Alertmanager can reach, or keep it on
  loopback and let Alertmanager post through a reverse ssh tunnel from the
  receiver host (`ssh -R 5002:localhost:5002 <receiver host>`,
  [prometheus/README.md](prometheus/README.md)); on the platform the
  activation runs with host networking and `alertmanager_port` is the
  platform host's port, so admit Alertmanager's address at the host
  firewall or put an event stream that authenticates in front.
- **Git push** (`webhook_port`, default 5000): the POST must carry GitHub's
  `X-Hub-Signature-256: sha256=<hex HMAC-SHA256 of the exact body>` made
  with `GIT_WEBHOOK_SECRET`; GitHub adds it when the webhook has a secret.
- **Syslog** (`syslog_host`, `syslog_port`, default 5140):
  `syslog_allowed_sources` lists the addresses or CIDR prefixes the listener
  accepts (empty = any). It is a filter, not authentication, which is one
  reason `syslog.yml` only notifies.

One approval path listens on nothing. With `s3_requests_enabled` the request
is also an object in the log bucket, and a PutObject of `approvals/<id>.json`
(`{"approve": true, "approver": "jane", "action": "grow_fs"}`) by a key in
`approval_keys` reaches `s3_approval.yml` through the audit record of that
write, with the writer's key, user and address attached by the array. When
`approval_keys` is empty, any key of the account that is not an automation key
may approve.

### The brief

`playbooks/brief.yml` posts one message on the notifications of the last
`brief_hours` hours (24). Notifications that say the same thing about the
same array at the same severity are one group; a count that opens the
subject is left out of the comparison, an alert code or a name is not. The
message is a headline with the totals and one line per group for the first
`brief_groups_shown` groups: its count, when it was first and last sent and
whether it is still being sent. A window without notifications is posted
only with `brief_post_when_empty`.

Standalone the notifications are the notify records of the alert log, and
the playbook runs by hand or from cron. On the platform they are the
controller's `FlashBlade - notify` jobs of the window, read with a platform
token, and the schedule `FlashBlade - brief (daily)` launches it.

With `llm_enabled` a language model labels the groups. Each group shown ends
with `; label: <name>`, one of `brief_labels` (hardware, capacity,
replication, access, configuration, monitoring, other), and the message
says the labels are the model's reading. `playbooks/tasks/llm_text.yml`
asks a server that speaks the Ollama API (`llm_url`, `llm_model`) through
the `llm_chat` module:

- **Every number comes from the playbook.** Counts, times, the order of the
  groups and whether the brief is posted do not depend on a label.
- **A label can only be one of the list.** The model is asked once per
  group and sees that group's severity and subject, nothing of the others.
  The request carries the list as the only answers the server accepts, the
  module checks the answer against it and the playbook compares it with the
  list again; anything else is dropped and the line stands without a label.
  A notification's text can at most earn its own group a wrong label.
- **A label decides nothing.** No rule, approval or module reads it.
- **What the model reads is data.** It travels inside a block the system
  message declares to be recorded data, and no credential is sent.
- **No free text from the model is shown.** A model asked to word the
  groups now and then gets a state wrong, shortens an array's name and
  repeats a sentence planted in a notification's subject
  ([docs/HARDWARE_NOTES.md](docs/HARDWARE_NOTES.md), "Language model").
- **A prompt goes whole or not at all.** One too long for
  `llm_max_prompt_chars` or for the model's context is refused, not trimmed.
- **The model is optional at every run.** Off, slow, failing or silent, the
  brief is the same message without labels, a server that fails is asked
  once, and the brief record in the alert log says what happened (`labels`,
  `model_outcome`). `llm_enabled` is off by default.

## Decision environment and Ansible Automation Platform

`decision-environment/` holds a Containerfile and an ansible-builder
definition, both on `quay.io/ansible/ansible-rulebook:v1.3.2`, that produce
the same image. `make de` builds it, and CI builds it, smoke-runs it and
publishes it as `ghcr.io/sdodsley/flashblade-eda-de`
([docs/PACKAGING.md](docs/PACKAGING.md), "Published image"). The image holds:

- the collection `sdodsley.flashblade_eda`, built from the checkout at image
  build time, with `everpure.flashblade` and `ansible.eda`;
- py-pure-client 1.98 or newer, boto3 and requests
  (`decision-environment/requirements.txt`);
- the rulebooks and playbooks as plain files under `/opt/flashblade-eda`, for
  runs that name them by path;
- `/var/log/flashblade-eda` and
  `/var/lib/flashblade-eda/{requests,object_audit}`, owned by the image's
  user: the defaults of `alert_log` and `request_dir`, and a `cursor_dir` for
  the object-audit tail.

The image is self-contained for standalone `ansible-rulebook` runs, with no
`--source-dir`: a container runs one rulebook with `vars/`, `inventory/` and
the baseline checkout mounted and the credentials in its environment
([docs/PACKAGING.md](docs/PACKAGING.md)).

`aap/Containerfile.ee` is its counterpart for the jobs: the supported
execution environment base with py-pure-client, boto3, `everpure.flashblade`
and this repository built and installed as the collection. The jobs need the
collection because the playbooks call `sdodsley.flashblade_eda.purefb_*`
modules and a project checkout is not a collections path.
`aap/execution-environment.yml` and `aap/decision-environment.yml` are the
ansible-builder definitions of both images on the supported bases.

EDA Controller activations pass no `--source-dir` and resolve custom event
sources only from the collections installed in the decision environment.
Because the rulebooks name theirs by FQCN, an activation on this image
resolves `purefb_events`, `purefb_syslog`, `purefb_object_audit` and the
`jinja_safe` filter from the collection it carries.

On the platform the rulebooks run as the generated variants under
`extensions/eda/rulebooks/platform/` (`tools/platform_rulebooks.py`, checked
by a unit test). They hold the same rules, with three differences:

- `run_playbook` becomes `run_job_template` against the seeded job templates
  in `aap_organization`.
- The webhook rulesets are left out: capacity approvals, git push, maintenance
  windows and containment approvals. On the platform those arrive through the
  controller-tier workflow, the orchestrator, the S3 inbox and event streams.
- `housekeeping.yml` is left out altogether, because three controller
  schedules launch the selftest, the showback and the DR drill.

That leaves fifteen platform rulebooks, one activation each: alertmanager,
alerts, capacity, change_control, client, config_drift, contain, health,
maintenance, object_audit, posture, quota_user, replication, sessions and
syslog. Only the alertmanager and syslog activations bind a port. Activations
run with host networking, so `alertmanager_port` and `syslog_port` in the site
vars are the platform host's ports.

`aap/seed.yml` creates the platform objects, idempotently and never deleting.
[aap/README.md](aap/README.md), "What it creates", lists each one with its
inputs; in outline:

- the organization `FlashBlade`, the inventory `FlashBlades`, the project
  `FlashBlade EDA` on the controller and the EDA side, and the execution
  environment `FlashBlade EDA EE`;
- the credential types and their credentials, filled from the environment
  variables `aap/vars/example.yml` names: `FlashBlade API` (one credential per
  array, for launches that pin an array), `FlashBlade fleet` (one credential
  that carries every array as a JSON list, attached to every job template and
  to the activations whose rulebook polls an array), `FlashBlade object store`
  (below), `Orchestrator service account` and `Slack webhook` (defined exactly
  as the sibling project defines them, so that either seed is idempotent
  against the other), the platform user the `run_job_template` actions launch
  as, a platform token for the brief and, for a private repository, a source
  control token;
- 36 job templates `FlashBlade - <playbook words>`, one per playbook, which
  prompt for extra vars, credentials and a limit;
- the controller-tier workflow
  `FlashBlade - capacity reclaim (controller tier)`: request, a human approval
  node, reclaim, and notify on rejection or failure;
- the daily schedules `FlashBlade - DR drill (nightly)`,
  `FlashBlade - showback (daily)`, `FlashBlade - selftest (daily)` and
  `FlashBlade - brief (daily)`;
- the notification template `Slack - flashblade-eda`, when a bot token and
  channel are set;
- on the EDA side, the decision environment `FlashBlade EDA DE`, the
  credentials again and one activation `FlashBlade rulebook - <name>` per
  platform rulebook.

An activation's extra vars are the site vars file (`FBEDA_VARS`, else
`vars/example.yml`) laid over `vars/example.yml`, minus the keys the
credentials inject (`purefb_arrays`, `config_arrays`, and `orchestrator_url`
when the orchestrator credential is attached) and the brief's settings,
which only its job template reads, plus `aap_organization`. The
seed creates the activations disabled and, when `aap_eda_activations_enabled`
is true, enables them ten seconds apart. It refuses example placeholders,
keeps every secret under `no_log`, and reports the EDA credentials as changed
on every run because the platform does not read them back.

The `FlashBlade object store` type carries one array's REST pair, S3 endpoint,
tail key and state key, and injects them as the `FB_OBJ_*` environment
variables. The platform site vars name those variables in
`object_audit_arrays` and `object_store`, so the object-audit source and
`tasks/s3_object.yml` read them exactly as they read the `FB_A_S3_*` names of
a standalone run. There is one credential `FlashBlade object store - <array>`
per entry of `aap_object_stores`; the first is attached to the S3-side
templates and to the object-audit activation. Because the variable names are
fixed, an activation or a template carries one such credential, and the
object-audit rulebook runs as one activation per object-store array
([aap/README.md](aap/README.md), "The object store credential";
[docs/HARDWARE_NOTES.md](docs/HARDWARE_NOTES.md), "Containerized platform").

`tools/activation_audit.py` compares the extra vars of every
`FlashBlade rulebook - *` activation with what the seed would render from the
site vars, and flags example placeholders and activations that are disabled or
not running. It exits 1 when anything is wrong. With `--recreate` it deletes
and recreates the drifted activations with the same project, rulebook,
decision environment, credentials and enabled flag. An activation keeps the
rulebook and the extra vars it was created with, so this is how a changed rule
or a new vars key reaches the platform ([aap/README.md](aap/README.md),
"Checking the activations").

### Orchestrator handoff

With `orchestrator_enabled: true` in the vars file, two rules hand their
events to the automation orchestrator instead of acting locally:

- the capacity-at-risk rule, whose approval gates the reclaim
  (`orchestrator_paths.capacity`, `fb_capacity`);
- the paused replica link rule, whose approval gates the resume
  (`orchestrator_paths.replication`, `fb_replication`).

With the switch off, the request file and the local resume behind
`replication_auto_resume` run unchanged.

`playbooks/orchestrator_post.yml` obtains a client-credentials token and posts
a `flashblade-eda/1` envelope to the route's EDA trigger; the approval and the
action then run in the orchestrator. `AO_CLIENT_ID` / `AO_CLIENT_SECRET` come
from the environment, forwarded by `run.sh`, or on the platform from the
`Orchestrator service account - flashblade-eda` credential. Every attempt is
recorded in the alert log, and a refusal never fails the rule. With
`orchestrator_fallback_local: true`, a capacity handoff that produced no
execution raises the local request instead.

`orchestrator/` holds seven definitions:

- `capacity_reclaim_approval.json`: request, approval, then reclaim, through
  `FlashBlade - capacity request` and `FlashBlade - capacity reclaim`;
- `replication_paused_approval.json`: a one-hour approval, then
  `FlashBlade - replication resume`;
- the day-2 forms `day2_grow_fs.json`, `day2_identify_led.json`,
  `day2_qos_cap.json` and `day2_quarantine_client.json`;
- `dr_drill_schedule.json`: a scheduled trigger that launches
  `FlashBlade - DR drill` with `dr_drill_force: true` and pages when a drill
  fails.

`orchestrator/job_templates.txt` lists every template a platform rulebook or a
definition launches. `tools/ao_lint.py` lints the definitions offline
(`make lint-ao`), and `tools/ao_sync.py` imports them into an orchestrator,
filling the `REPLACE_AT_SYNC` placeholders.
[docs/ORCHESTRATOR.md](docs/ORCHESTRATOR.md) has the contract, the vars and
the mock (`tests/mock_orchestrator.py`) the unit test runs against;
[orchestrator/README.md](orchestrator/README.md) has the definitions, the
record format and what each template publishes.

### Slack

Notifications reach the channel on the platform as they do standalone
("Notifications" above). Deciding from the channel is the job of
`slack/approval_bot.py` ([slack/README.md](slack/README.md)): a Socket Mode
bot that polls the orchestrator's and the controller's approval queues, posts
each pending approval as a card with Approve and Reject buttons, and carries
the click back with the Slack user's name. It acts under identities of its
own: an orchestrator user in the `approvers` group the definitions name, and a
platform user with the approve role on the workflow.

Slack spreads a click over every open Socket Mode connection of one app. A
site that also runs the FlashArray sibling therefore runs one bot, from either
repository, pointed at both systems, with identities that hold the approve
role on both organizations' workflows.

## Tests

`make check` needs no array, and GitHub Actions runs the same on every push.
It runs:

- black, pyflakes and yamllint over the plugins, the modules, `tools/`,
  `slack/` and the tests;
- `make lint-ao`: the orchestrator definitions through `tools/ao_lint.py`
  against `orchestrator/job_templates.txt`;
- the unit tests (`python -m pytest tests/unit`);
- a playbook syntax check.

The unit tests stub `boto3` when it is not installed. They cover:

- **`purefb_events`**, driven by a fake SDK client: the alert diff and
  transitions, the audit and session cursors, the health issue sets and LAG
  degradation with the LLDP cache, days-to-full from seven points, the quota
  threshold, the client share streaks, the config csv fields, the posture
  lists, the replication summary, link streaks, escalation and recovery, and
  the poll-error streaks.
- **`purefb_object_audit`**, driven by a fake boto3 client: the key floor,
  late authorities, the cursor restart, `replay_objects`, every derived
  boolean, the rollup storms, the health fields with and without REST, a bad
  line and a listing failure.
- **The eleven modules**, driven by a fake AnsibleModule and client, with a
  `requests` stub for the REST-only modules: create, no-change, update,
  delete, check mode and the validation errors.
- **The rule generator**, run against a fixture listing and compared with a
  golden rule file.
- **Static checks:** every rulebook validates against ansible-rulebook's own
  schema, every lowercase variable a rulebook references is documented in
  `vars/example.yml`, every playbook a rule runs exists, and the notify
  playbook and the `set_stats` artifacts are checked.
- **`test_platform_rulebooks.py`:** the generator's output matches the
  committed files under `extensions/eda/rulebooks/platform/`,
  `housekeeping.yml` produces none, every template a platform rule launches is
  listed in `orchestrator/job_templates.txt`, and the rules survive the
  conversion unchanged but for the action.
- **`test_activation_audit.py`:** the audit's expected-vars recipe, its
  placeholder detection and the recreate path, against a fake controller.
- **`test_activation_restart.py`:** which activations the post-boot tool waits
  for, starts and leaves alone, against a fake EDA API.
- **`test_de_image_workflow.py`:** the workflow that builds and publishes the
  decision environment image: its triggers, token permissions, image name,
  smoke run and tags.
- **`test_llm_chat.py`, `test_brief_filter.py`, `test_brief_playbook.py`:** the
  model client against a model server in a thread (every outcome, the
  cleaning of the answer, an answer held to a format), the grouping,
  counting and labelling of the brief, and
  `brief.yml` run against a fake model, Slack webhook and controller
  (skipped without `ansible-playbook`).
- **`test_orchestrator_bridge.py`:** `orchestrator_post.yml` against
  `tests/mock_orchestrator.py` (skipped without `ansible-playbook`).
- **`test_ao_lint.py`:** every linter rule with a fixture under
  `tests/fixtures/orchestrator/`, and that every `${node.artifacts.key}` a
  definition reads is published by that template's playbook.
- **`test_ao_sync.py`:** the create, update, publish, dry-run and check paths
  against an in-process mock of the orchestrator API.
- **`test_approval_bot.py`:** the cards, the decision routing and both
  approval APIs, with a fake HTTP function and a fake Slack client.
- **`test_playbook_artifacts.py`:** also that `aap/seed.yml` carries every job
  template name, that every credential type JSON under `aap/files/` parses and
  that the seed's rulebook glob matches the platform directory.

`tests/replay_*.yml` are copies of the live rules, driven by
`ansible.eda.generic` from the fixtures under `tests/fixtures/`:

- alerts, a blade and a LAG fault, days to full and a client's share;
- for the object side, a canary hit, a landing marker, an evidence put, a
  denied-storm rollup and a quota health event;
- `tests/replay_posture.yml`: a posture event with every finding kind;
- `tests/replay_replication.yml`: a connection down, a paused bucket link, a
  lagging link that escalates and a recovery;
- `tests/replay_alertmanager.yml`: a `FlashBladeTelemetrySilent` firing, a
  `FlashBladeCapacityHigh` firing and a resolved alert, in Alertmanager's
  shape;
- `tests/replay_contain.yml`: a client hog, a hogging file system and a calm
  capped file system.

ansible-rulebook has no include, so the copies must stay rule-for-rule
identical to the real rulebooks, throttles included; the unit test fails when
they drift.

`tests/e2e_sources.sh` runs against a live array and never creates, destroys
or resizes anything. It runs the rulebooks with `--print-events` for a fixed
time each and counts the event names, opens and closes a one-hour maintenance
window to see `maintenance_active` flip, replays the hardware fixture to light
and clear an identify LED, and runs the audits signal directly. The script
sources `env.sh`, reads the array credentials from the environment variables
named by `A_URL_ENV` / `A_TOKEN_ENV` (default `FB_A_URL` / `FB_A_TOKEN`), and
derives its own vars file, `tests/out/vars_test.yml`, from `FBEDA_VARS` with
`alert_log` and `request_dir` rewritten under `tests/out/`. The quota, grow
and client exit tests need a scratch file system and a load generator;
[docs/VERIFICATION.md](docs/VERIFICATION.md) lists them with their state.

## Roadmap

What is built runs on Purity//FB 4.6.4 and 4.8.8. What follows needs a newer
release or further work; the reasoning is in [docs/DESIGN.md](docs/DESIGN.md).

- **Purity//FB 4.8.0** (served by the lab array, not built yet): NFS
  file-access audit, which makes honeyfiles, an inbox folder and per-user
  access storms observable over the data-audit syslog.
- **Purity//FB 4.8.6:** per-rule telemetry resolution, which the array exposes
  and no rulebook raises yet.
- **Purity//FB 4.10:** object notifications to Kafka. `ansible.eda.kafka`
  takes the bucket tail's place behind the same event filter, and the canary
  latency drops from one log rotation to seconds.
- Reclaim candidates beyond pending eradication: snapshot sprawl and versioned
  buckets without a lifecycle rule.
- The eleven modules moving into `everpure.flashblade`
  ([docs/PACKAGING.md](docs/PACKAGING.md)).

## Related

- Blog post: "Your FlashBlade already knows who did it" (to follow; the
  FlashArray post is
  https://theansibleguy.com/your-flasharray-is-already-an-event-source/).
- Sibling: https://github.com/sdodsley/flasharray-eda
- Collection: https://github.com/Everpure-Ansible/FlashBlade-Collection
  (module bugs go there, not here)
- Rulebook docs: https://docs.ansible.com/projects/rulebook/en/latest/

## Licence

Apache 2.0, see [LICENSE](LICENSE).
