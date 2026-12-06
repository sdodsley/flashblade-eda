# Baseline

Desired state per array, one YAML file named after the inventory host
(`<array>.yml`). `example.yml` shows the schema; this directory holds
nothing else. The baseline itself is a separate git repository, checked
out on the EDA host at the path `baseline_dir` names in the vars file
(`/opt/flashblade-eda-baseline` in `vars/example.yml`).
`playbooks/apply_baseline.yml` pulls it when the change control rulebook
receives a signed push webhook, and `playbooks/reconcile.yml` reads it
when an audited out-of-band change needs reverting.

An `<array>.yml` placed in this directory (for a quick hand run with
`-e baseline_dir=$PWD/baseline`, say) is gitignored, so site data is never
committed here. With this directory as `baseline_dir` there is no
`baseline/.git`, so the apply playbook skips the `git pull` and records an
empty `git_head`; use the separate checkout when the push webhook should
fast-forward the baseline before applying it.

Settings the reconcile and apply playbooks manage:

| Key | Module | On audit of |
| --- | --- | --- |
| `ntp_servers` | `everpure.flashblade.purefb_ntp` | `purearray setattr --ntpserver` |
| `dns.domain`, `dns.nameservers` | `everpure.flashblade.purefb_dns` | `puredns setattr` |

Other governed commands (directory services, eradication config, admin
settings, SMTP, syslog, SNMP, alert watchers) are reported with the audit
details but not rewritten: each of those either needs a secret the
baseline must not hold or can lock an administrator out.
