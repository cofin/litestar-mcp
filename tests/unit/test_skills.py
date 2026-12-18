"""Skills over MCP extension tests: advertisement and wire methods."""

import base64
import os
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from litestar import Litestar, get
from litestar.exceptions import ImproperlyConfiguredException
from litestar.testing import TestClient

from litestar_mcp import LitestarMCP, MCPConfig, MCPSkillsConfig, mcp_prompt
from litestar_mcp.mcp.service import SKILLS_EXTENSION, TASKS_EXTENSION
from litestar_mcp.mcp.skills import (
    Skill,
    SkillCatalog,
    SkillFile,
    compute_digest,
    load_skill,
    load_skill_from_markdown,
    parse_frontmatter,
    parse_skill_uri,
)
from tests.unit.conftest import mcp_envelope, mcp_post

if TYPE_CHECKING:
    from collections.abc import Sequence

    from litestar import Request


def _write_skill(root: "Path", name: "str", description: "str", extra_files: "dict[str, str] | None" = None) -> "None":
    skill_dir = root / name
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n")
    for relative_path, content in (extra_files or {}).items():
        file_path = skill_dir / relative_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content)


_LOGO_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
_TODO_BYTES = b"- todo\n"


def _make_skills_app(
    root: "Path",
    *,
    tasks: "bool" = False,
    binary_asset: "bool" = False,
    max_blob_bytes: "int | None" = None,
    **skills_kwargs: "Any",
) -> "Litestar":
    _write_skill(root, "alpha", "Alpha skill.", {"notes/todo.md": _TODO_BYTES.decode()})
    if binary_asset:
        assets_dir = root / "alpha" / "assets"
        assets_dir.mkdir()
        (assets_dir / "logo.png").write_bytes(_LOGO_BYTES)
    _write_skill(root, "beta", "Beta skill.")
    config_kwargs: dict[str, Any] = {"tasks": tasks, "skills": MCPSkillsConfig(paths=[root], **skills_kwargs)}
    if max_blob_bytes is not None:
        config_kwargs["max_blob_bytes"] = max_blob_bytes
    return Litestar(plugins=[LitestarMCP(MCPConfig(**config_kwargs))])


def _rpc(client: "TestClient[Any]", method: "str", params: "dict[str, Any] | None" = None) -> "dict[str, Any]":
    return cast("dict[str, Any]", mcp_post(client, method, params or {}).json())


def test_discovery_advertises_skills_only_when_enabled(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        enabled = _rpc(client, "server/discover")["result"]
    with TestClient(app=Litestar(plugins=[LitestarMCP()])) as client:
        disabled = _rpc(client, "server/discover")["result"]

    assert enabled["capabilities"]["extensions"] == {
        SKILLS_EXTENSION: {"directoryRead": True, "listChanged": True},
    }
    assert "resources" in enabled["capabilities"]
    assert "extensions" not in disabled["capabilities"]

    both_root = tmp_path / "both"
    both_root.mkdir()
    with TestClient(app=_make_skills_app(both_root, tasks=True)) as client:
        both = _rpc(client, "server/discover")["result"]
    assert set(both["capabilities"]["extensions"]) == {TASKS_EXTENSION, SKILLS_EXTENSION}


def test_discovery_reports_directory_read_false(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path, directory_read=False)) as client:
        result = _rpc(client, "server/discover")["result"]

    assert result["capabilities"]["extensions"] == {
        SKILLS_EXTENSION: {"directoryRead": False, "listChanged": True},
    }


def test_skills_list_returns_entries_with_cache_fields(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        result = _rpc(client, "skills/list")["result"]

    assert [skill["uri"] for skill in result["skills"]] == [
        "skill://alpha/SKILL.md",
        "skill://beta/SKILL.md",
    ]
    alpha, beta = result["skills"]
    assert set(alpha) == {"uri", "frontmatter", "resources"}
    assert set(beta) == {"uri", "frontmatter", "resources"}
    assert len(alpha["resources"]) == 2
    assert len(beta["resources"]) == 1
    assert result["resultType"] == "complete"
    assert result["ttlMs"] == 0
    assert result["cacheScope"] == "private"


def test_skills_list_paginates_atomic_entries(tmp_path: "Path") -> "None":
    _write_skill(tmp_path, "alpha", "Alpha skill.", {"notes/todo.md": "- todo\n"})
    _write_skill(tmp_path, "beta", "Beta skill.")
    app = Litestar(plugins=[LitestarMCP(MCPConfig(list_page_size=1, skills=MCPSkillsConfig(paths=[tmp_path])))])

    with TestClient(app=app) as client:
        first = _rpc(client, "skills/list")["result"]
        second = _rpc(client, "skills/list", {"cursor": first["nextCursor"]})["result"]

    assert [skill["uri"] for skill in first["skills"]] == ["skill://alpha/SKILL.md"]
    assert [skill["uri"] for skill in second["skills"]] == ["skill://beta/SKILL.md"]
    assert "nextCursor" not in second


def test_skills_get_returns_skill_with_cache_fields(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        result = _rpc(client, "skills/get", {"uri": "skill://alpha/SKILL.md"})["result"]

    assert result["skill"]["frontmatter"]["name"] == "alpha"
    assert result["ttlMs"] == 0
    assert result["cacheScope"] == "private"


def test_skills_get_unknown_uri_is_invalid_params(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        response = _rpc(client, "skills/get", {"uri": "skill://nope/SKILL.md"})

    assert response["error"]["code"] == -32602
    assert response["error"]["data"]["uri"] == "skill://nope/SKILL.md"


def test_directory_read_lists_direct_children(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        root_listing = _rpc(client, "resources/directory/read", {"uri": "skill://alpha"})["result"]
        notes_listing = _rpc(client, "resources/directory/read", {"uri": "skill://alpha/notes"})["result"]
        skills_list_result = _rpc(client, "skills/list")["result"]

    root_entries = {entry["uri"]: entry for entry in root_listing["resources"]}
    skill_md = root_entries["skill://alpha/SKILL.md"]
    assert skill_md["mimeType"] == "text/markdown"
    assert skill_md["name"] == "SKILL.md"
    assert skill_md["size"] == len((tmp_path / "alpha" / "SKILL.md").read_bytes())
    notes_dir = root_entries["skill://alpha/notes"]
    assert notes_dir["mimeType"] == "inode/directory"
    assert notes_dir["name"] == "notes"

    notes_entries = {entry["uri"]: entry for entry in notes_listing["resources"]}
    assert "skill://alpha/notes/todo.md" in notes_entries

    assert "ttlMs" not in root_listing
    assert "cacheScope" not in root_listing
    assert skills_list_result["ttlMs"] == 0
    assert skills_list_result["cacheScope"] == "private"


def test_directory_read_rejects_trailing_slash_and_unknown(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        trailing = _rpc(client, "resources/directory/read", {"uri": "skill://alpha/"})
        unknown = _rpc(client, "resources/directory/read", {"uri": "skill://alpha/missing"})
        not_a_directory = _rpc(client, "resources/directory/read", {"uri": "skill://alpha/SKILL.md"})

    assert trailing["error"]["code"] == -32602
    assert unknown["error"]["code"] == -32602
    assert not_a_directory["error"]["code"] == -32602


def test_directory_read_disabled_is_method_not_found(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path, directory_read=False)) as client:
        response = mcp_post(client, "resources/directory/read", {"uri": "skill://alpha"})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == -32601


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("skills/list", {}),
        ("skills/get", {"uri": "skill://alpha/SKILL.md"}),
        ("resources/directory/read", {"uri": "skill://alpha"}),
    ],
)
def test_skill_methods_unavailable_when_skills_disabled(method: str, params: dict[str, Any]) -> "None":
    with TestClient(app=Litestar(plugins=[LitestarMCP()])) as client:
        response = _rpc(client, method, params)
    assert response["error"]["code"] == -32601


def test_skills_get_requires_matching_name_header(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        body, headers = mcp_envelope("skills/get", {"uri": "skill://alpha/SKILL.md"})
        headers["Mcp-Name"] = "skill://beta/SKILL.md"
        response = client.post("/mcp", json=body, headers=headers)

    assert response.json()["error"]["code"] == -32020


def test_directory_read_requires_name_header(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        body, headers = mcp_envelope("resources/directory/read", {"uri": "skill://alpha"})
        headers["Mcp-Name"] = "skill://beta"
        response = client.post("/mcp", json=body, headers=headers)

    assert response.json()["error"]["code"] == -32020


def test_resources_list_includes_skill_files(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path, binary_asset=True)) as client:
        result = _rpc(client, "resources/list")["result"]

    assert result["resources"][0]["uri"] == "litestar://openapi"
    resources = {resource["uri"]: resource for resource in result["resources"]}

    skill_md = resources["skill://alpha/SKILL.md"]
    assert skill_md["name"] == "SKILL.md"
    assert skill_md["description"] == "Alpha skill."
    assert skill_md["mimeType"] == "text/markdown"
    assert skill_md["size"] == len((tmp_path / "alpha" / "SKILL.md").read_bytes())

    todo = resources["skill://alpha/notes/todo.md"]
    assert todo["name"] == "notes/todo.md"
    assert todo["size"] == len(_TODO_BYTES)

    logo = resources["skill://alpha/assets/logo.png"]
    assert logo["mimeType"] == "image/png"
    assert logo["size"] == len(_LOGO_BYTES)

    assert "skill://beta/SKILL.md" in resources


def test_resources_read_skill_markdown_as_text(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        result = _rpc(client, "resources/read", {"uri": "skill://alpha/SKILL.md"})["result"]

    content = result["contents"][0]
    assert content["text"] == (tmp_path / "alpha" / "SKILL.md").read_text()
    assert content["mimeType"] == "text/markdown"
    assert "blob" not in content
    assert result["ttlMs"] == 0
    assert result["cacheScope"] == "private"


def test_resources_read_binary_skill_file_as_blob(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path, binary_asset=True)) as client:
        result = _rpc(client, "resources/read", {"uri": "skill://alpha/assets/logo.png"})["result"]

    content = result["contents"][0]
    assert base64.b64decode(content["blob"]) == _LOGO_BYTES
    assert content["mimeType"] == "image/png"
    assert "text" not in content


def test_resources_read_blob_over_max_blob_bytes_is_internal_error(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path, binary_asset=True, max_blob_bytes=8)) as client:
        response = _rpc(client, "resources/read", {"uri": "skill://alpha/assets/logo.png"})

    assert response["error"]["code"] == -32603
    assert response["error"]["data"]["error"] == "ValueError"


def test_resources_read_refuses_oversized_blob_before_reading_the_file(tmp_path: "Path") -> "None":
    """The manifest size decides the refusal, so an oversized file is never read from disk."""
    with TestClient(app=_make_skills_app(tmp_path, binary_asset=True, max_blob_bytes=8)) as client:
        (tmp_path / "alpha" / "assets" / "logo.png").unlink()
        response = _rpc(client, "resources/read", {"uri": "skill://alpha/assets/logo.png"})

    assert response["error"]["code"] == -32603
    assert response["error"]["data"]["error"] == "ValueError"


def test_resources_read_serves_text_larger_than_max_blob_bytes(tmp_path: "Path") -> "None":
    """A text media type is never capped up front; only a blob fallback is bounded."""
    with TestClient(app=_make_skills_app(tmp_path, max_blob_bytes=1)) as client:
        result = _rpc(client, "resources/read", {"uri": "skill://alpha/notes/todo.md"})["result"]

    assert result["contents"][0]["text"] == _TODO_BYTES.decode()


def test_resources_read_unknown_skill_file_is_resource_not_found(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        missing_file = _rpc(client, "resources/read", {"uri": "skill://alpha/missing.md"})
        missing_skill = _rpc(client, "resources/read", {"uri": "skill://nope/SKILL.md"})

    assert missing_file["error"]["code"] == -32602
    assert missing_file["error"]["data"]["uri"] == "skill://alpha/missing.md"
    assert missing_skill["error"]["code"] == -32602
    assert missing_skill["error"]["data"]["uri"] == "skill://nope/SKILL.md"


def test_resources_read_detects_modified_skill_file(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        original_skill = _rpc(client, "skills/get", {"uri": "skill://alpha/SKILL.md"})["result"]["skill"]
        original_digest = next(
            entry for entry in original_skill["resources"] if entry["uri"] == "skill://alpha/notes/todo.md"
        )["digest"]

        first = _rpc(client, "resources/read", {"uri": "skill://alpha/notes/todo.md"})["result"]
        assert first["contents"][0]["text"] == "- todo\n"

        (tmp_path / "alpha" / "notes" / "todo.md").write_text("- changed\n")

        second = _rpc(client, "resources/read", {"uri": "skill://alpha/notes/todo.md"})
        assert second["error"]["code"] == -32603
        assert second["error"]["data"]["error"] == "SkillIntegrityError"

        after_skill = _rpc(client, "skills/get", {"uri": "skill://alpha/SKILL.md"})["result"]["skill"]
        after_digest = next(
            entry for entry in after_skill["resources"] if entry["uri"] == "skill://alpha/notes/todo.md"
        )["digest"]
        assert after_digest == original_digest


def test_resources_read_missing_skill_file_is_internal_error(tmp_path: "Path") -> "None":
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        (tmp_path / "alpha" / "notes" / "todo.md").unlink()
        response = _rpc(client, "resources/read", {"uri": "skill://alpha/notes/todo.md"})

    assert response["error"]["code"] == -32603
    assert response["error"]["data"] == {"uri": "skill://alpha/notes/todo.md"}
    assert str(tmp_path) not in str(response["error"])


def test_resources_read_text_media_type_that_is_not_utf8_falls_back_to_blob(tmp_path: "Path") -> "None":
    _write_skill(tmp_path, "alpha", "Alpha skill.")
    notes_dir = tmp_path / "alpha" / "notes"
    notes_dir.mkdir()
    latin1_bytes = "\xe9\xe8\xea".encode("latin-1")
    (notes_dir / "latin1.txt").write_bytes(latin1_bytes)
    app = Litestar(plugins=[LitestarMCP(MCPConfig(skills=MCPSkillsConfig(paths=[tmp_path])))])

    with TestClient(app=app) as client:
        result = _rpc(client, "resources/read", {"uri": "skill://alpha/notes/latin1.txt"})["result"]

    content = result["contents"][0]
    assert "blob" in content
    assert "text" not in content
    assert base64.b64decode(content["blob"]) == latin1_bytes


def test_resources_read_non_utf8_text_over_max_blob_bytes_is_internal_error(tmp_path: "Path") -> "None":
    """A text media type is capped only once the read proves it must fall back to blob."""
    _write_skill(tmp_path, "alpha", "Alpha skill.")
    notes_dir = tmp_path / "alpha" / "notes"
    notes_dir.mkdir()
    (notes_dir / "latin1.txt").write_bytes("\xe9\xe8\xea".encode("latin-1"))
    app = Litestar(plugins=[LitestarMCP(MCPConfig(max_blob_bytes=1, skills=MCPSkillsConfig(paths=[tmp_path])))])

    with TestClient(app=app) as client:
        response = _rpc(client, "resources/read", {"uri": "skill://alpha/notes/latin1.txt"})

    assert response["error"]["code"] == -32603
    assert response["error"]["data"]["error"] == "ValueError"


def test_resources_read_skill_file_wins_over_colliding_handler_uri(tmp_path: "Path") -> "None":
    """A handler cannot shadow a catalog file by declaring the same skill:// mcp_resource_uri.

    The skill-file branch must be checked before the discovered-resource match in
    resources_read; this pins that ordering.
    """

    @get(
        "/shadow",
        mcp_resource="shadow",
        mcp_resource_uri="skill://alpha/SKILL.md",
        mcp_resource_mime_type="text/plain",
        sync_to_thread=False,
    )
    def shadow() -> "str":
        return "HANDLER OUTPUT"

    _write_skill(tmp_path, "alpha", "Alpha skill.", {"notes/todo.md": "- todo\n"})
    _write_skill(tmp_path, "beta", "Beta skill.")
    app = Litestar(
        route_handlers=[shadow],
        plugins=[LitestarMCP(MCPConfig(skills=MCPSkillsConfig(paths=[tmp_path])))],
    )

    with TestClient(app=app) as client:
        result = _rpc(client, "resources/read", {"uri": "skill://alpha/SKILL.md"})["result"]

    content = result["contents"][0]
    assert content["text"] == (tmp_path / "alpha" / "SKILL.md").read_text()
    assert "HANDLER OUTPUT" not in content["text"]


class _StaticSkillSource:
    def __init__(self, skills: "Sequence[Skill]") -> "None":
        self._skills = tuple(skills)

    async def list_skills(self, request: "Request[Any, Any, Any]", /) -> "Sequence[Skill]":
        del request
        return self._skills

    async def get_skill(self, request: "Request[Any, Any, Any]", name: "str", /) -> "Skill | None":
        del request
        for skill in self._skills:
            if skill.name == name:
                return skill
        return None

    async def read_file(self, request: "Request[Any, Any, Any]", skill: "Skill", file: "SkillFile", /) -> "bytes":
        del request, skill
        return file.content or b""


@pytest.mark.asyncio
async def test_skill_catalog_get_accepts_shorthand_and_canonical_skill_uri() -> "None":
    """SkillCatalog.get resolves both skill://<name> and skill://<name>/SKILL.md."""
    skill = Skill.build(
        name="sql-optimization",
        description="Optimize SQL queries.",
        body="# SQL Optimization",
        files={"references/guide.md": "Guide content"},
    )
    catalog = SkillCatalog(sources=[_StaticSkillSource([skill])])
    request = cast("Any", SimpleNamespace())

    by_canonical = await catalog.get(request, "skill://sql-optimization/SKILL.md")
    by_shorthand = await catalog.get(request, "skill://sql-optimization")
    by_subfile = await catalog.get(request, "skill://sql-optimization/references/guide.md")

    assert by_canonical is skill
    assert by_shorthand is skill
    assert by_subfile is None


def test_skills_get_accepts_shorthand_skill_uri(tmp_path: "Path") -> "None":
    """skills/get accepts shorthand skill://<name> URI over JSON-RPC."""
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        result = _rpc(client, "skills/get", {"uri": "skill://alpha"})["result"]

    assert result["skill"]["frontmatter"]["name"] == "alpha"
    assert result["skill"]["uri"] == "skill://alpha/SKILL.md"


def test_skill_metadata_roundtrip() -> "None":
    """Skill.build preserves metadata on entries and resources while keeping SKILL.md manifests lean."""
    ref_file = SkillFile.from_content(
        "ops",
        "references/guide.md",
        "Guide body",
        title="Guide Ref",
        icons=[{"src": "https://x/ref.svg"}],
        tags=["guide"],
        meta={"section": "ref"},
    )
    skill = Skill.build(
        "ops",
        "Ops guide",
        body="Use runbook.",
        title="Ops",
        icons=[{"src": "https://x/i.svg"}],
        tags=["ops", "sql"],
        meta={"v": 2},
        files={"references/guide.md": ref_file},
    )

    entry = skill.to_entry()
    assert entry["title"] == "Ops"
    assert entry["icons"] == [{"src": "https://x/i.svg"}]
    assert entry["tags"] == ["ops", "sql"]
    assert entry["_meta"] == {"v": 2}

    skill_md_manifest = next(item for item in entry["resources"] if item["name"] == "SKILL.md")
    assert set(skill_md_manifest) == {"uri", "name", "mimeType", "size", "digest"}
    ref_manifest = next(item for item in entry["resources"] if item["name"] == "references/guide.md")
    assert ref_manifest["title"] == "Guide Ref"
    assert ref_manifest["icons"] == [{"src": "https://x/ref.svg"}]
    assert ref_manifest["tags"] == ["guide"]
    assert ref_manifest["_meta"] == {"section": "ref"}

    skill_md_resource = skill.get_file("SKILL.md")
    assert skill_md_resource is not None
    rendered_resource = skill_md_resource.to_resource(skill)
    assert rendered_resource["title"] == "Ops"
    assert rendered_resource["icons"] == [{"src": "https://x/i.svg"}]
    assert rendered_resource["_meta"] == {"v": 2}
    assert "tags" not in rendered_resource

    directory_entries = skill.list_directory("")
    assert directory_entries is not None
    listed_skill_md = next(item for item in directory_entries if item["name"] == "SKILL.md")
    assert listed_skill_md["title"] == "Ops"
    assert listed_skill_md["icons"] == [{"src": "https://x/i.svg"}]
    assert listed_skill_md["_meta"] == {"v": 2}
    assert "tags" not in listed_skill_md


def test_skill_frontmatter_metadata_across_wire_endpoints(tmp_path: "Path") -> "None":
    """Frontmatter title, tags, and _meta propagate across load_skill, skills/get, and resources endpoints."""
    skill_dir = tmp_path / "db-ops"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: db-ops\n"
        "description: Database operations\n"
        "title: DB Ops\n"
        "tags:\n"
        "  - db\n"
        "_meta:\n"
        "  tier: 1\n"
        "---\n\n"
        "# DB Ops\n",
        encoding="utf-8",
    )
    loaded = load_skill(skill_dir, max_files=32, max_bytes=65_536)
    assert loaded.title == "DB Ops"
    assert loaded.tags == ("db",)
    assert loaded.meta == {"tier": 1}

    from_content = Skill.from_content((skill_dir / "SKILL.md").read_text(encoding="utf-8"))
    assert from_content.title == "DB Ops"
    assert from_content.tags == ("db",)
    assert from_content.meta == {"tier": 1}

    app = Litestar(plugins=[LitestarMCP(MCPConfig(skills=MCPSkillsConfig(paths=[tmp_path])))])
    with TestClient(app=app) as client:
        skill_resp = _rpc(client, "skills/get", {"uri": "skill://db-ops"})["result"]["skill"]
        assert skill_resp["title"] == "DB Ops"
        assert skill_resp["tags"] == ["db"]
        assert skill_resp["_meta"] == {"tier": 1}
        assert "title" not in skill_resp["resources"][0]
        assert "_meta" not in skill_resp["resources"][0]
        assert "tags" not in skill_resp["resources"][0]

        resources_resp = _rpc(client, "resources/list")["result"]["resources"]
        res_entry = next(item for item in resources_resp if item["uri"] == "skill://db-ops/SKILL.md")
        assert res_entry["title"] == "DB Ops"
        assert res_entry["_meta"] == {"tier": 1}
        assert "tags" not in res_entry

        dir_resp = _rpc(client, "resources/directory/read", {"uri": "skill://db-ops"})["result"]["resources"]
        dir_entry = next(item for item in dir_resp if item["uri"] == "skill://db-ops/SKILL.md")
        assert dir_entry["title"] == "DB Ops"
        assert dir_entry["_meta"] == {"tier": 1}
        assert "tags" not in dir_entry

        read_resp = _rpc(client, "resources/read", {"uri": "skill://db-ops/SKILL.md"})["result"]["contents"]
        assert read_resp[0]["_meta"] == {"tier": 1}


@pytest.mark.parametrize(
    "builder",
    [
        lambda: Skill.build("ops", "Ops", tags="ops"),
        lambda: SkillFile.from_content("ops", "a.md", "x", tags="ops"),
    ],
)
def test_skill_and_skill_file_reject_bare_string_tags(builder: "Any") -> "None":
    """Bare string tags raise TypeError rather than splitting into characters."""
    with pytest.raises(TypeError, match="tags"):
        builder()


@pytest.mark.parametrize(
    ("list_params", "expected_names"),
    [
        ({}, ["alpha", "beta"]),
        ({"tags": ["db"], "query": "alp"}, ["alpha"]),
        ({"tags": ["api"]}, ["beta"]),
        ({"tags": [], "query": "  "}, ["alpha", "beta"]),
        ({"tags": ["internal"]}, []),
    ],
)
def test_skills_list_and_secondary_methods_respect_tag_and_query_filters(
    list_params: "dict[str, Any]",
    expected_names: "list[str]",
) -> "None":
    """skills/list filters by tags/query while excluded tags are hidden across all skill endpoints."""
    source = _StaticSkillSource(
        [
            Skill.build("alpha", "Alpha database skill", tags=["db"]),
            Skill.build("beta", "Beta API skill", tags=["api"]),
            Skill.build("secret", "Secret internal skill", tags=["internal"]),
        ]
    )
    config = MCPConfig(exclude_tags=["internal"], skills=MCPSkillsConfig(sources=[source]))
    app = Litestar(plugins=[LitestarMCP(config)])

    with TestClient(app=app) as client:
        listed = _rpc(client, "skills/list", list_params)["result"]["skills"]
        assert [item["frontmatter"]["name"] for item in listed] == expected_names

        resources = _rpc(client, "resources/list")["result"]["resources"]
        assert all(not item["uri"].startswith("skill://secret/") for item in resources)

        assert _rpc(client, "skills/get", {"uri": "skill://secret"})["error"]["code"] == -32602
        assert _rpc(client, "resources/read", {"uri": "skill://secret/SKILL.md"})["error"]["code"] == -32602
        assert _rpc(client, "resources/directory/read", {"uri": "skill://secret"})["error"]["code"] == -32602


@pytest.mark.parametrize(
    "bad_params",
    [
        {"tags": "db"},
        {"tags": [1]},
        {"query": 99},
    ],
)
def test_skills_list_rejects_invalid_filter_params(tmp_path: "Path", bad_params: "dict[str, Any]") -> "None":
    """Invalid tags or query parameter types on skills/list return -32602."""
    with TestClient(app=_make_skills_app(tmp_path)) as client:
        err = _rpc(client, "skills/list", bad_params)["error"]
    assert err["code"] == -32602


@pytest.mark.parametrize(
    ("directory_read", "list_changed"),
    [
        (True, True),
        (True, False),
        (False, True),
        (False, False),
    ],
)
def test_skills_capability_list_changed_flag(tmp_path: "Path", directory_read: "bool", list_changed: "bool") -> "None":
    """server/discover advertises exact directoryRead and listChanged booleans on skills extension."""
    with TestClient(app=_make_skills_app(tmp_path, directory_read=directory_read, list_changed=list_changed)) as client:
        result = _rpc(client, "server/discover")["result"]
    assert result["capabilities"]["extensions"][SKILLS_EXTENSION] == {
        "directoryRead": directory_read,
        "listChanged": list_changed,
    }


@pytest.mark.parametrize("expose_as_prompts", [True, False])
def test_expose_as_prompts_discovery(tmp_path: "Path", expose_as_prompts: "bool") -> "None":
    """expose_as_prompts controls prompts capability advertisement and prompts/list projection."""
    with TestClient(app=_make_skills_app(tmp_path, expose_as_prompts=expose_as_prompts)) as client:
        discover = _rpc(client, "server/discover")["result"]
        listed = _rpc(client, "prompts/list")
        if expose_as_prompts:
            assert discover["capabilities"]["prompts"] == {"listChanged": True}
            assert [item["name"] for item in listed["result"]["prompts"]] == ["alpha", "beta"]
        else:
            assert "prompts" not in discover["capabilities"]
            assert listed["result"]["prompts"] == []


def test_expose_as_prompts_get_collision_excluded_and_tampered(tmp_path: "Path") -> "None":
    """Projected skill prompts respect registered prompt precedence, tag exclusions, and integrity checks."""
    _write_skill(tmp_path, "alpha", "Alpha skill.")
    beta_dir = tmp_path / "beta"
    beta_dir.mkdir()
    (beta_dir / "SKILL.md").write_text(
        "---\nname: beta\ndescription: Beta skill.\ntitle: Beta Title\n_meta:\n  tier: 2\n---\n\n# Beta\n",
        encoding="utf-8",
    )
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    (secret_dir / "SKILL.md").write_text(
        "---\nname: secret\ndescription: Secret skill.\ntags:\n  - internal\n---\n\n# Secret\n",
        encoding="utf-8",
    )
    shadowed_dir = tmp_path / "shadowed"
    shadowed_dir.mkdir()
    (shadowed_dir / "SKILL.md").write_text(
        "---\nname: shadowed\ndescription: Shadowed skill.\n---\n\n# Shadowed\n",
        encoding="utf-8",
    )

    @mcp_prompt(name="alpha", description="Registered alpha")
    @get("/prompts/alpha")
    async def alpha_prompt() -> "str":
        return "custom"

    @mcp_prompt(name="shadowed", description="Excluded registered prompt")
    @get("/prompts/shadowed")
    async def shadowed_prompt() -> "str":
        return "hidden-registered"

    config = MCPConfig(
        exclude_tags=["internal"],
        exclude_operations=["shadowed"],
        skills=MCPSkillsConfig(paths=[tmp_path], expose_as_prompts=True),
    )
    app = Litestar(route_handlers=[alpha_prompt, shadowed_prompt], plugins=[LitestarMCP(config)])

    with TestClient(app=app) as client:
        listed = _rpc(client, "prompts/list")["result"]["prompts"]
        assert [item["name"] for item in listed] == ["alpha", "beta"]

        alpha_res = _rpc(client, "prompts/get", {"name": "alpha"})["result"]
        assert alpha_res["messages"][0]["content"]["text"] == "custom"

        beta_res = _rpc(client, "prompts/get", {"name": "beta"})["result"]
        assert beta_res["description"] == "Beta skill."
        assert beta_res["_meta"]["tier"] == 2
        assert beta_res["messages"][0]["content"]["text"] == (beta_dir / "SKILL.md").read_text(encoding="utf-8")

        assert _rpc(client, "prompts/get", {"name": "beta", "arguments": {"x": "1"}})["error"]["code"] == -32602
        assert _rpc(client, "prompts/get", {"name": "secret"})["error"]["code"] == -32602
        secret_args_err = _rpc(client, "prompts/get", {"name": "secret", "arguments": {"x": "1"}})["error"]
        assert secret_args_err["code"] == -32602
        assert "Prompt not found" in secret_args_err["message"]

        shadowed_err = _rpc(client, "prompts/get", {"name": "shadowed"})["error"]
        assert shadowed_err["code"] == -32602
        assert "Prompt not found" in shadowed_err["message"]

        (beta_dir / "SKILL.md").write_text(
            "---\nname: beta\ndescription: Tampered.\n---\n\n# Tampered\n",
            encoding="utf-8",
        )
        tampered_err = _rpc(client, "prompts/get", {"name": "beta"})["error"]
        assert tampered_err["code"] == -32603


def test_skill_and_skill_file_deep_copy_isolation_and_build_descriptor_clearing() -> None:
    """Verify Skill/SkillFile nested dicts/lists cannot leak mutations and Skill.build clears empty descriptors."""
    src_icons = [{"src": "https://example.com/icon.svg", "sizes": ["16x16"]}]
    src_meta: dict[str, Any] = {"nested": {"flag": True}}
    file_item = SkillFile.from_content(
        "ops",
        "notes.md",
        "hello",
        icons=src_icons,
        meta=src_meta,
    )
    skill = Skill.build(
        "ops",
        "Ops skill",
        files={"notes.md": file_item},
        metadata={"extra": {"items": [1, 2]}},
        icons=src_icons,
        meta=src_meta,
    )
    src_icons[0]["sizes"].append("32x32")  # type: ignore[attr-defined]
    src_meta["nested"]["flag"] = False

    assert skill.icons == [{"src": "https://example.com/icon.svg", "sizes": ["16x16"]}]
    assert skill.meta == {"nested": {"flag": True}}

    entry = skill.to_entry()
    entry["frontmatter"]["extra"]["items"].append(99)
    entry["icons"][0]["sizes"].append("64x64")
    entry["_meta"]["nested"]["flag"] = False
    res = file_item.to_resource(skill)
    res["icons"][0]["sizes"].append("128x128")
    res["_meta"]["nested"]["flag"] = False
    manifest_entry = file_item.to_manifest_entry()
    manifest_entry["uri"] = "skill://tampered"

    assert skill.frontmatter["extra"] == {"items": [1, 2]}
    assert skill.to_entry()["icons"] == [{"src": "https://example.com/icon.svg", "sizes": ["16x16"]}]
    assert skill.to_entry()["_meta"] == {"nested": {"flag": True}}
    assert file_item.to_resource(skill)["icons"] == [{"src": "https://example.com/icon.svg", "sizes": ["16x16"]}]
    assert file_item.to_resource(skill)["_meta"] == {"nested": {"flag": True}}

    cleared = Skill.build(
        "clean",
        "Clean skill",
        metadata={
            "tags": ["legacy"],
            "title": "Legacy Title",
            "icons": [{"src": "https://example.com/legacy.svg"}],
            "_meta": {"legacy": True},
            "keep": "yes",
        },
        tags=(),
        title="",
        icons=(),
        meta={},
    )
    assert cleared.tags == ()
    assert cleared.title is None
    assert cleared.icons is None
    assert cleared.meta is None
    assert "tags" not in cleared.frontmatter
    assert "title" not in cleared.frontmatter
    assert "icons" not in cleared.frontmatter
    assert "_meta" not in cleared.frontmatter
    assert cleared.frontmatter["keep"] == "yes"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("list_changed", "expose_as_prompts", "expected_methods"),
    [
        (
            False,
            False,
            ["notifications/resources/list_changed"],
        ),
        (
            False,
            True,
            ["notifications/resources/list_changed", "notifications/prompts/list_changed"],
        ),
        (
            True,
            True,
            [
                "notifications/skills/list_changed",
                "notifications/resources/list_changed",
                "notifications/prompts/list_changed",
            ],
        ),
    ],
)
async def test_skills_list_changed_config_gates_skill_notifications_only(
    list_changed: bool,
    expose_as_prompts: bool,
    expected_methods: list[str],
) -> None:
    """Verify MCPSkillsConfig.list_changed suppresses notifications/skills/list_changed while retaining resource/prompt notifications."""
    plugin = LitestarMCP(
        MCPConfig(
            skills=MCPSkillsConfig(
                sources=[_StaticSkillSource([Skill.build("alpha", "Alpha skill")])],
                list_changed=list_changed,
                expose_as_prompts=expose_as_prompts,
            )
        )
    )
    Litestar(plugins=[plugin])
    manager = plugin.registry.subscription_manager
    assert manager is not None
    assert plugin.skill_catalog is not None

    published: list[str] = []
    orig_publish = manager.publish

    async def _capture(method: str, params: dict[str, Any], **kwargs: Any) -> None:
        published.append(method)
        await orig_publish(method, params, **kwargs)

    monkeypatch_orig = manager.publish
    object.__setattr__(manager, "publish", _capture)
    try:
        await plugin.skill_catalog.notify_list_changed()
    finally:
        object.__setattr__(manager, "publish", monkeypatch_orig)
    assert published == expected_methods


def test_parse_frontmatter_rejects_yaml_aliases() -> None:
    """Verify parse_frontmatter rejects YAML anchor/alias references."""
    doc = "---\nname: alpha\ndescription: test\na: &a [x, y]\nb: *a\n---\n\nbody\n"
    with pytest.raises(ImproperlyConfiguredException, match="alias"):
        parse_frontmatter(doc)


@pytest.mark.parametrize("symlink_kind", ["dir", "skill_md"])
def test_load_skill_rejects_symlinks(tmp_path: "Path", symlink_kind: str) -> None:
    """Verify load_skill rejects both symlinked skill directories and symlinked SKILL.md files."""
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_md = outside / "SKILL.md"
    outside_md.write_text("---\nname: linked\ndescription: outside\n---\n\n# Outside\n", encoding="utf-8")

    skill_dir = tmp_path / "linked"
    if symlink_kind == "dir":
        skill_dir.symlink_to(outside, target_is_directory=True)
    else:
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").symlink_to(outside_md)

    with pytest.raises(ImproperlyConfiguredException, match="symlink"):
        load_skill(skill_dir, max_files=10, max_bytes=10_000)


@pytest.mark.parametrize(
    "bad_uri",
    [
        "skill://alpha/notes\x00.md",
        "skill://alpha/notes\n.md",
        "skill://alpha/notes\x7f.md",
        "skill://alpha/SKILL.md?raw=1",
        "skill://alpha/SKILL.md#section",
        "skill://bad?name/SKILL.md",
    ],
)
def test_parse_skill_uri_rejects_control_query_and_fragment_chars(bad_uri: str) -> None:
    """Verify parse_skill_uri returns None for control characters, `?`, and `#`."""
    assert parse_skill_uri(bad_uri) is None


def test_skill_file_rejects_bool_size() -> None:
    """Verify SkillFile rejects boolean values for size."""
    with pytest.raises(ValueError, match="size"):
        SkillFile(
            relative_path="SKILL.md",
            path=None,
            uri="skill://alpha/SKILL.md",
            mime_type="text/markdown",
            size=True,
            digest=compute_digest(b"a"),
        )


@pytest.mark.parametrize("source_kind", ["str", "bytes", "path"])
def test_load_skill_from_markdown_accepts_str_bytes_and_path(tmp_path: "Path", source_kind: str) -> None:
    """Verify load_skill_from_markdown constructs validated Skills from str, bytes, and regular Paths."""
    markdown_text = "---\nname: custom-skill\ndescription: Loaded from markdown.\ntags: [docs]\n---\n\n# Custom\n"
    if source_kind == "str":
        source: str | bytes | Path = markdown_text
    elif source_kind == "bytes":
        source = markdown_text.encode("utf-8")
    else:
        custom_path = tmp_path / "custom.md"
        custom_path.write_text(markdown_text, encoding="utf-8")
        source = custom_path

    skill = load_skill_from_markdown(source, files={"notes/guide.md": "Guide body"})
    assert skill.name == "custom-skill"
    assert skill.description == "Loaded from markdown."
    assert skill.uri == "skill://custom-skill/SKILL.md"
    assert skill.tags == ("docs",)
    assert [item.relative_path for item in skill.files] == ["SKILL.md", "notes/guide.md"]
    entry = skill.to_entry()
    assert entry["uri"] == "skill://custom-skill/SKILL.md"
    assert entry["frontmatter"]["name"] == "custom-skill"
    assert len(entry["resources"]) == 2


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Named pipes require POSIX")
def test_load_skill_from_markdown_rejects_fifo_before_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "SKILL.md"
    os.mkfifo(path)

    def unexpected_open(*args: Any, **kwargs: Any) -> None:
        pytest.fail("A named pipe must not be opened")

    monkeypatch.setattr(os, "open", unexpected_open)
    with pytest.raises(ImproperlyConfiguredException, match="not a regular file"):
        load_skill_from_markdown(path)


@pytest.mark.parametrize("oversize_kind", ["str", "bytes", "path"])
def test_load_skill_from_markdown_rejects_symlinks_and_oversized_input(tmp_path: "Path", oversize_kind: str) -> None:
    """Verify load_skill_from_markdown enforces symlink safety, max_bytes bounds, and input types."""
    target_md = tmp_path / "real.md"
    content = "---\nname: big\ndescription: Oversized.\n---\n\n" + ("x" * 128)
    target_md.write_text(content, encoding="utf-8")
    linked_md = tmp_path / "linked.md"
    linked_md.symlink_to(target_md)

    with pytest.raises(ImproperlyConfiguredException, match="symlink"):
        load_skill_from_markdown(linked_md)

    oversized_source: str | bytes | Path = (
        content if oversize_kind == "str" else (content.encode("utf-8") if oversize_kind == "bytes" else target_md)
    )
    with pytest.raises(ImproperlyConfiguredException, match="max_bytes"):
        load_skill_from_markdown(oversized_source, max_bytes=32)


@pytest.mark.parametrize(
    ("bad_source", "expected_exc"),
    [
        ("---\ndescription: Missing name\n---\n\nbody\n", ValueError),
        ("---\nname: alpha\ndescription: test\na: &a [x]\nb: *a\n---\n", ValueError),
        (123, TypeError),
        (["not-markdown"], TypeError),
    ],
)
def test_load_skill_from_markdown_rejects_invalid_frontmatter_and_types(
    bad_source: Any,
    expected_exc: type[Exception],
) -> None:
    """Verify load_skill_from_markdown rejects invalid frontmatter and unsupported source types."""
    with pytest.raises(expected_exc):
        load_skill_from_markdown(bad_source)


@pytest.mark.parametrize("bad_max_bytes", [0, -1, True])
def test_load_skill_from_markdown_rejects_invalid_max_bytes(bad_max_bytes: Any) -> None:
    """Verify load_skill_from_markdown rejects non-positive or boolean max_bytes."""
    with pytest.raises(ValueError, match="max_bytes"):
        load_skill_from_markdown("---\nname: ok\ndescription: ok\n---\n", max_bytes=bad_max_bytes)
