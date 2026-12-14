# ADR-003: Keep Discovery Caches Outside Tox Environments

## Status

Proposed

## Date

2026-12-14

## Context

The generated `XDG_CACHE_HOME` points inside the tox environment directory.
Virtualenv can populate that cache during interpreter discovery, before tox
creates its environment ownership record. Tox 4.68.4 rejects the resulting
nonempty directory because it has no usable `.tox-info.json`.

## Decision

**We will place each generated cache at
`<env_dir parent>/.tox-ansible/cache/<env_name>`.**

The cache remains isolated by environment, including when `env_dir` is customized.
Generating configuration does not create the cache directory itself. Tox keeps
control of environment creation and its ownership checks remain enabled.

## Alternatives Considered

### Keep caches inside the environment and force recreation

This retains the old path but bypasses the ownership check rather than avoiding
premature writes. It also needlessly recreates environments on repeated runs.

### Use a shared global cache

This avoids premature environment writes but removes the cache isolation the
plugin currently provides.

## Consequences

### Positive

- Interpreter discovery can cache results without populating an unowned environment.
- Generated environments retain separate caches.
- No dependency pin or ownership-check bypass is needed.

### Negative

- Removing only an environment directory no longer removes its cache. Remove the
  corresponding `.tox-ansible/cache/<env_name>` directory to reset that cache.

## Implementation Notes

- Update the generated `set_env` and the documented environment examples.
- Cover each generated environment type and distinct custom environment paths.
- Exercise interpreter discovery with coverage enabled and disabled, and retain
  the existing full ADE workflow test as the end-to-end check.
- The developer reported that the local test suite and lint checks passed.

## Related Decisions

None.

## References

- Failing CI: https://github.com/ansible/tox-ansible/actions/runs/49182916788
- Tox ownership check: https://github.com/tox-dev/tox/blob/4.68.4/src/tox/tox_env/api.py

## Revision History

| Date | Change |
|------|--------|
| 2026-12-14 | Initial proposal; local tests and lint passed as reported by the developer |

---
*Generated with AI assistance: Codex / GPT-6 (OpenAI)*
