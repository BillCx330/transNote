## What changed

<!-- Describe the change and the user-visible effect. -->

## Why

<!-- Link the issue or explain the problem this solves. -->

## Checks

- [ ] `pytest` passes
- [ ] `node --check` passes for changed frontend files
- [ ] No `data/`, `notes/`, `secrets/`, `config.yaml`, cookies, API keys, or course content

## Cache and invalidation

- [ ] No pipeline behavior change
- [ ] `prompt_version`, `agent_version`, or the stage fingerprint was updated if needed
- [ ] Existing artifacts remain valid, or the migration path is documented
