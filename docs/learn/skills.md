---
title: Agent Skills
---

# Agent Skills

Agent Skills publish versioned runbooks and reference files that models and operators read on demand. You can serve static folders from disk, load tenant-scoped skills dynamically, or bundle executable tools and prompts in a `SkillController`.

## Static Skills

Create a folder containing a `SKILL.md` file whose frontmatter name matches the folder name:

```markdown title="skills/hello-skill/SKILL.md"
---
name: hello-skill
title: Hello Runbook
description: Greets the user and explains how this server exposes skills.
tags:
  - onboarding
  - ops
---

# Hello Runbook

Read `reference.md` for endpoint details before running diagnostic tools.
```

Point `MCPSkillsConfig(paths=[...])` at the parent directory and pass it to `MCPConfig`:

```python title="configuration_skills.py"
--8<-- "docs/examples/snippets/configuration_skills.py:example"
```

## Layout and Integrity

Each configured path is scanned one level deep for child folders containing a regular `SKILL.md` file. All regular files inside a skill folder are hashed with SHA-256 and exposed under `skill://<name>/<relative_path>`.

```text
skills/
  hello-skill/
    SKILL.md
    reference.md
    scripts/
      verify.py
```

Dotfiles and symlinks are skipped automatically. Pass `exclude_skills` on `MCPSkillsConfig` or `FilesystemSkillSource` to skip specific folder names before scanning, hashing, or duplicate-name checks across roots, which lets internal agents and public MCP endpoints share one skills directory safely. Startup fails with a configuration error if a path is missing, the skill file is a symlink, frontmatter is invalid, two non-excluded skills share a name, or a folder exceeds `max_files_per_skill` or `max_bytes_per_skill`.

Every file read verifies bytes against the recorded size and SHA-256 digest. If a file changes on disk after startup, the server rejects the read with an error instead of returning altered bytes.

## Filtering and Prompts

Frontmatter accepts optional title, tags, icons, and meta fields. Clients can filter skill listings by tags or substring query, and global tag and operation filters apply automatically.

Set `expose_as_prompts=True` to project every visible skill into the prompt catalog as a zero-argument prompt. Keep `list_changed=True` (the default) to notify subscribed clients whenever the catalog changes.

Litestar MCP registers `SkillCatalog` as an app-wide Litestar dependency named `skill_catalog`. Its methods work with or without an active HTTP request, so routes, startup hooks, background jobs, and CLI commands can share one catalog:

```python title="skills_prompts_and_catalog.py"
--8<-- "docs/examples/snippets/skills_prompts_and_catalog.py:example"
```

When shared code needs active MCP metadata, call `MCPRequestContext.from_request(request)` (or inject `mcp_context: NamedDependency[MCPRequestContext]` on route handlers) to read the current context during an MCP call or `None` outside one.

## Dynamic Skill Sources

Implement the `SkillSource` protocol (`list_skills`, `get_skill`, and `read_file`) to load skills from a database, object store, or tenant policy. Build in-memory entries with `Skill.build` and `SkillFile.from_content`:

```python
from typing import Any

from litestar import Request
from litestar_mcp import Skill, SkillFile


class WorkspaceSkillSource:
    """Serve skills filtered by the caller's workspace header."""

    async def list_skills(self, request: Request[Any, Any, Any]) -> list[Skill]:
        group = request.headers.get("x-workspace-group", "public")
        if group != "platform":
            return []
        return [
            Skill.build(
                name="platform-runbook",
                description="Incident checklist for platform engineers.",
                body="Verify service health before rolling back.",
            )
        ]

    async def get_skill(self, request: Request[Any, Any, Any], name: str) -> Skill | None:
        skills = await self.list_skills(request)
        return next((item for item in skills if item.name == name), None)

    async def read_file(self, request: Request[Any, Any, Any], skill: Skill, file: SkillFile) -> bytes:
        del request, skill
        if file.content is not None:
            return file.content
        raise FileNotFoundError(file.relative_path)
```

See the full runnable app with lazy auxiliary files in `docs/examples/skills_dynamic/main.py`. When both static paths and dynamic sources are configured, filesystem skills run first and earlier sources win on duplicate names.

!!! important "Keep cache scope private for caller-filtered skills"
    Leave `cache_scope="private"` whenever a custom skill source checks headers, user identity, or tenant context so shared caches never leak entries across callers.

## SkillController and CLI

Inspect configured skills from your terminal with optional tag and query filters:

```bash
litestar --app app:app mcp list-skills --tag ops --query runbook
```

Remote Python clients can also browse skills through `MCPStreamableHTTPClient` using its skill listing, lookup, and directory read methods.

When you want executable tools, prompt templates, grounding instructions, and shared guards in one Python class, subclass `SkillController`:

```python title="docs/examples/agent/coffee_shop_agent.py"
--8<-- "docs/examples/agent/coffee_shop_agent.py:24:68"
```

One skill controller can mount on your MCP server, bind directly to `Agent(skills=[...])`, and project metadata onto A2A Agent Cards.

## Next Steps

- [Plugin and Configuration Reference](../reference/plugin-and-config.md): All skill config options and defaults.
- [Controllers, Skills and Content Reference](../reference/skills.md): Complete skill source, model, and controller APIs.
- [Prompts and Prompt Controllers](prompts.md): Prompt return shapes and explicit precedence rules.
