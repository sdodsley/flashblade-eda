# Changelog

## Unreleased

- `.github/workflows/de-image.yml` builds the decision environment on every
  pull request and checks that `ansible-rulebook` starts and the collections
  resolve inside it. It publishes the image as
  `ghcr.io/sdodsley/flashblade-eda-de` tagged with the commit sha, `latest`
  from `main` and the release tag; `aap_eda_de_registry: ghcr.io/sdodsley`
  makes a site pull it instead of loading an image by hand.
- `playbooks/brief.yml` posts one message on the notifications of the last
  day, grouped and counted. On the platform `FlashBlade - brief` runs it
  daily and reads the notify jobs with a platform token credential the seed
  now creates. With `llm_enabled` a language model gives each group shown
  one label of `brief_labels` (the `llm_chat` module, `tasks/llm_text.yml`);
  an answer outside the list is dropped, the label decides nothing and the
  brief is the same message without it.
- `sessions.yml` notifies repeated failed logins only for the array's
  `failed authentication` records. It matched every session event but
  login and logout, so a client polling the REST API was reported as
  failed logins every half hour.
- `health.yml` pages a blade or drive issue once a day per array, and at
  once when the number of them changes, instead of every hour.
- `prometheus/prometheus.example.yml` sets a three-hour out-of-order
  window instead of 30 minutes. The array replays undelivered pushes up
  to two hours old; a receiver that refuses them leaves those policies
  silent and the array's telemetry target alerts open.
- `telemetry_check.yml` reads the `success` flag of each result of the
  array's target test: a 200 with a failed result is the `pipeline`
  verdict, with the failed test named, not `healthy`.
- `FlashBladeHealthNotOk` no longer fires for a drive bay whose drive is
  unclaimed (health gauge 3); regenerate the receiver's rule file with
  `tools/telemetry_rules.py`.
- `tarpit.yml` leaves a file system matching `contain_exclude_file_systems`
  alone, as the quarantine does. The tarpit did not read the list, so a
  busy Manila share could be given the `eda-tarpit` policy.

## 0.2.3 (2026-12-06)

A post-boot unit that does not wear the activations out. The EDA server
stops retrying an activation after five failed starts and clears that
count only when a disabled activation is enabled; a host reboot adds to
it every time.

- `tools/activation_restart.py` starts an activation by disabling and
  enabling it, which clears the platform's count of failed starts; the
  restart endpoint it used before does not. It leaves an activation the
  worker is still retrying alone instead of starting it in between, and
  `--reset` disables and enables every enabled activation, one at a
  time, to clear the count after a reboot.

## 0.2.2 (2026-12-05)

A seed that never starts what it creates. `aap/seed.yml` creates every
activation disabled and enables them afterwards, one at a time, when
`aap_eda_activations_enabled` is true. Nothing changes for activations
that already exist.

- `ansible.eda.rulebook_activation` creates an activation enabled unless
  its state is `disabled`; created the old way, an activation ran, and
  could act, for the seconds until the seed disabled it.
- `docs/HARDWARE_NOTES.md` records the module's behaviour.

## 0.2.1 (2026-12-02)

Activations that start inside the platform's budget. An activation carries
only the credentials its rulebook uses, because the rule engine decrypts
every injected value before it starts and the activation worker stops a
start that takes longer than sixty seconds. After the upgrade run
`tools/activation_audit.py --recreate`, which makes each activation again
without the credentials its rulebook does not use.

- `aap/seed.yml` attaches the platform credential to every activation, the
  fleet credential where the rulebook polls arrays, the object store
  credential to object audit and the orchestrator credential to capacity
  and replication.
- `tools/activation_audit.py` reports an activation that carries a
  credential its rulebook does not use, and `--recreate` drops it.
- `docs/HARDWARE_NOTES.md` states what a start costs: one decrypt per
  injected credential value, then a few seconds for the rest.

## 0.2.0 (2026-12-01)

Event text is data from the source to the record, and two write actions
wait for the site. The sources and a new event filter keep template
delimiters in event strings inert, the rules hand event fields to the
playbooks as the values they were and accept only well-formed names from a
sender, and the legal hold and the landing ingest are off until switched
on. Rebuild the decision environment, or run `make collection`, before a
rulebook restarts, and set `legal_hold_on_arrival: true` to keep the hold.

- The three event sources emit every string as plain text: a space after
  each template delimiter and the opening of the `#jinja2` and
  `$ANSIBLE_VAULT` headers.
- The new `sdodsley.flashblade_eda.jinja_safe` event filter does the same
  on every stock `ansible.eda` source entry (webhook, Alertmanager, tick).
- An action template that opens with an event field is one expression
  ending in `| pprint`, so a playbook receives the value as it was.
- The playbooks' records keep event text as text (`| string` last; a
  number, a boolean, a list or a dict keeps its type), and a carriage
  return in a detail becomes a space.
- The webhook, Alertmanager and syslog rules pin array names, addresses and
  ids in their conditions; the webhook and Alertmanager rulesets end with a
  rule that logs a request or alert that does not fit.
- `legal_hold_on_arrival` defaults to false, and `landing_enabled` (new,
  default false) gates the landing ingest: an arrival is logged until the
  site turns it on.
- `tools/activation_restart.py` makes at least two passes, ninety seconds
  apart, and does not restart an activation that used its restarts.
- The syslog rulebook notifies an open alert once a day, keyed on its
  first-seen time, instead of at each quarter-hour repeat of its line.
- `docs/HARDWARE_NOTES.md` states the sixty-second start budget of an
  activation and what a start costs; start activations one at a time.

## 0.1.2 (2026-11-17)

Hardening on a shared, containerized platform and the lab array's move to
Purity//FB 4.8.8: the platform tools stop listing activations and survive
a reboot, every REST call picks its version with a floor, and the syslog
alert path parses what a live array writes and grades it by state.

- The seed and `tools/activation_audit.py` read each activation by its full
  name and never list; the audit rides out a busy gateway and reports a
  rulebook whose activation is missing.
- `tools/activation_restart.py` restarts the activations a host reboot
  leaves failed, one at a time, from a user unit after the platform's own.
- `purefb_syslog` parses the alert and audit lines a live array writes,
  including a state of several words and the alert id (`alert_id`).
- The syslog rulebook grades an alert by its state: open at its severity,
  closed at info, closing and waiting to downgrade logged.
- Purity//FB 4.8.8: the telemetry endpoints answer from REST 2.29 up and
  name metrics collections with a resolution each; the telemetry modules,
  playbooks, `tools/telemetry_rules.py` and the rule file follow.
- `tasks/fb_rest.yml` asks for the newest REST version the array serves
  above the endpoint's and the site's floor and says why when none fits;
  `purefb_alert_flag` and `purefb_qos` negotiate the same way.
- The documents state what was verified on 4.6.4 and on 4.8.8.

## 0.1.1 (2026-11-14)

- The documentation describes the tree as it stands: the verification
  record lists each lab test with its result, the design and hardware
  notes no longer refer to build parts or dates, and CONTRIBUTING sets the
  shape of release notes and documents.
- `aap/seed.yml` enforces `aap_eda_activations_enabled` on the FlashBlade
  activations only. The EDA controller ignores the listing's name filter,
  so the previous loop disabled another project's activations on a shared
  controller.

## 0.1.0 (2026-11-13)

Event-Driven Ansible for Everpure FlashBlade: the first release, a
prototype, written against Purity//FB 4.6.4 (REST 2.21) with py-pure-client
1.98.0 and everpure.flashblade 1.29.0 and verified on a FlashBlade//S200,
its Purity//FB 4.5.6 replication peer and a containerized Ansible
Automation Platform 2.7 with the automation orchestrator beside it
([docs/VERIFICATION.md](docs/VERIFICATION.md)).

- Event sources: `purefb_events` (the alerts, audits, sessions, health,
  telemetry, config, posture and replication signals over REST),
  `purefb_syslog` (the management and data-audit syslog layouts) and
  `purefb_object_audit` (the object-audit log bucket, tailed with boto3).
- Eleven modules under `plugins/modules/` for what the collection lacks:
  log targets, audit policies and bucket audit filters, telemetry targets
  and policies, maintenance windows, QoS policies, sessions and locks,
  legal holds, the alert flag and the eradication config.
- Sixteen rulebooks (alerts, change control, config drift, health,
  capacity, user quota, client, maintenance, sessions, syslog, object
  audit, posture, Alertmanager, replication, containment and
  housekeeping) with the FlashArray project's gates: the maintenance
  window, the automation identities, literal throttles, per-site switches
  that fall back to notify, and an approval on every eradication.
- Thirty-five playbooks acting through `everpure.flashblade`, raw REST for
  the endpoints without a module, and S3 for the request, approval and
  receipt objects, the showback ledger and the DR drill markers.
- The Prometheus path: `tools/telemetry_rules.py` generates the alert
  rules from the array's own metric policies, with example receiver and
  Alertmanager configurations under `prometheus/`.
- The platform port: `aap/seed.yml` (the organization, credential types,
  35 job templates, the controller-tier reclaim workflow, three schedules
  and fifteen activations), the execution and decision environment
  images, the generated platform rulebooks, `tools/activation_audit.py`,
  seven orchestrator definitions with `tools/ao_lint.py` and
  `tools/ao_sync.py`, and the Slack approval bot.
- The repository is the collection `sdodsley.flashblade_eda`; `make check`
  runs the linters, the unit tests and a playbook syntax check, as CI
  does. Apache-2.0.
