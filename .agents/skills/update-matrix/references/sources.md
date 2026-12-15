# Matrix sources

## URLs

1. Community ansible-core support matrix:
   https://docs.ansible.com/projects/ansible/latest/reference_appendices/release_and_maintenance.html#ansible-core-support-matrix
2. Red Hat Ansible Automation Platform life cycle:
   https://access.redhat.com/support/policy/updates/ansible-automation-platform

## Worked example (illustrative)

Suppose the community matrix shows (simplified):

| Core | Status | Control-node Python |
|------|--------|---------------------|
| 2.22 | Maintained | 3.13–3.15 |
| 2.21 | Maintained | 3.12–3.14 |
| 2.20 | Maintained | 3.12–3.14 |
| 2.19 | EOL | 3.11–3.13 |
| 2.18 | EOL | 3.11–3.13 |
| 2.16 | EOL | 3.10–3.12 |

And AAP still lists **2.16** as platform default and **2.18** and **2.20** as
supported EE streams for supported AAP minors.

tox-ansible Python floor/ceiling: **3.11–3.15**.

**Upstream `ENV_LIST` fragment** (non-EOL only + milestone/devel):

```text
galaxy
{integration, molecule, sanity, unit}-py3.12-{2.20, 2.21}
{integration, molecule, sanity, unit}-py3.13-{2.20, 2.21, 2.22, milestone, devel}
{integration, molecule, sanity, unit}-py3.14-{2.20, 2.21, 2.22, milestone, devel}
{integration, molecule, sanity, unit}-py3.15-{2.22, milestone, devel}
```

**`DOWNSTREAM_EXTRA`** (AAP cores not already in upstream; Hub cert Python
floor **3.12+**):

```text
{integration, sanity, unit}-py3.12-{2.16, 2.18}
{integration, sanity, unit}-py3.13-{2.18}
```

Notes:

- No `py3.11` × `2.16` / `2.18` in extras — valid as control nodes on the
  community table, but below Hub/partner cert Python minimum (3.12).
- No `py3.14` × `2.16` / `2.18` (outside those cores’ control-node Python).
- No `2.20+` in extras (already in upstream).
- With `downstream = true`, partners get 2.16/2.18 **and** still run 2.20+ /
  milestone / devel unless they `skip` them.
