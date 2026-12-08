---
title: Configuration (Quick Reference)
parent: Wiki
nav_order: 21
description: >-
  Minimal config snippet. For the full reference, see the Configuration Guide.
permalink: /wiki/configuration/
canonical: configuration-guide/index.md
---

# Configuration — Quick Reference

> **Full reference:** **[Configuration Guide](configuration-guide/index.md)**
> (YAML schema, environment variables, provider setup, common patterns).

## Minimal `nano.yml`

```yaml
# ~/.soothe/config/nano.yml
providers:
  - name: openai
    provider_type: openai
    api_key: "${OPENAI_API_KEY}"

router_profiles:
  - name: default
    router:
      default: "openai:gpt-4o-mini"
      fast: "openai:gpt-4o-mini"
      think: "openai:o3"

active_router_profile: default

persistence:
  default_backend: sqlite  # or postgresql
```

> Top-level `router:` was removed — use `router_profiles` + `active_router_profile`.
> Templates: `config/templates/nano.yml` (nano-owned) and `config/templates/soothe.yml` (host overlay).

## Next Steps

- **[YAML Reference](configuration-guide/yaml-reference.md)** — Every config key
- **[Environment Variables](configuration-guide/environment-variables.md)** — `SOOTHE_*` vars
- **[Provider Setup](configuration-guide/provider-setup.md)** — LLM providers, vector stores
- **[Common Patterns](configuration-guide/common-patterns.md)** — Real-world examples
