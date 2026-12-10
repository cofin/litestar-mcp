All commands run under the Litestar CLI `mcp` group:

```bash
litestar --app app:app mcp <command> [OPTIONS]
```

| Command | Category | Summary |
| --- | --- | --- |
| [`litestar mcp stdio`](#litestar-mcp-stdio) | Transports & Proxies | Serve this Litestar app's MCP endpoint to a local stdio client in-process. |
| [`litestar mcp bridge`](#litestar-mcp-bridge) | Transports & Proxies | Proxy local stdio JSON-RPC to this Litestar app's MCP endpoint. |
| [`litestar mcp export-tool-spec`](#litestar-mcp-export-tool-spec) | Specification & Schema Export | Export the MCP tools/list specification as formatted JSON. |
| [`litestar mcp export-aistudio`](#litestar-mcp-export-aistudio) | Specification & Schema Export | Export a Google AI Studio Build compatible React/Vite project from this MCP app. |
| [`litestar mcp validate`](#litestar-mcp-validate) | Specification & Schema Export | Validate MCP tool schemas, annotations, description bounds, and OAuth readiness. |
| [`litestar mcp list-tools`](#litestar-mcp-list-tools) | Discovery & Interactive Execution | List all available MCP tools. |
| [`litestar mcp list-resources`](#litestar-mcp-list-resources) | Discovery & Interactive Execution | List all available MCP resources. |
| [`litestar mcp list-skills`](#litestar-mcp-list-skills) | Discovery & Interactive Execution | List all available MCP skills. |
| [`litestar mcp run`](#litestar-mcp-run) | Discovery & Interactive Execution | Run a discovered MCP tool by name. |

## Transports & Proxies

Commands for serving the Litestar application over in-process stdio or proxying stdio JSON-RPC frames to a remote Streamable HTTP endpoint.

### litestar mcp stdio

Serve this Litestar app's MCP endpoint to a local stdio client in-process.

```bash
litestar mcp stdio [OPTIONS]
```

**Options**

| Option | Type | Default | Description |
| --- | --- | --- | --- |
| `--header` | `text` | `None` | Static HTTP header as 'Name: value'. |
| `--bearer-env` | `text` | `None` | Environment variable containing the bearer token. |
| `--bearer-cmd` | `text` | `None` | Command whose stdout returns the bearer token. |
| `--header-name` | `text` | `"Authorization"` | Header used for bearer tokens. |
| `--token-prefix` | `text` | `"Bearer "` | Prefix prepended to bearer token values. |
| `--sse-read-timeout` | `float` | `300.0` | Subscription stream read timeout in seconds. |
| `--max-message-size` | `integer` | `16777216` | Maximum bytes for one JSON-RPC message, from stdin or from the server. Use -1 to disable the limit. |

### litestar mcp bridge

Proxy local stdio JSON-RPC to this Litestar app's MCP endpoint.

```bash
litestar mcp bridge [OPTIONS]
```

**Options**

| Option | Type | Default | Description |
| --- | --- | --- | --- |
| `--endpoint` | `text` | `None` | Full MCP Streamable HTTP endpoint URL. Overrides --base-url and the app's MCPConfig.base_path. |
| `--base-url` | `text` | `None` | Base URL of the already-running Litestar app. Defaults to LITESTAR_HOST/LITESTAR_PORT or http://127.0.0.1:8000. |
| `--header` | `text` | `None` | Static HTTP header as 'Name: value'. |
| `--bearer-env` | `text` | `None` | Environment variable containing the bearer token. |
| `--bearer-cmd` | `text` | `None` | Command whose stdout returns the bearer token. |
| `--header-name` | `text` | `"Authorization"` | Header used for bearer tokens. |
| `--token-prefix` | `text` | `"Bearer "` | Prefix prepended to bearer token values. |
| `--timeout` | `float` | `30.0` | HTTP connect/write/pool timeout in seconds. |
| `--sse-read-timeout` | `float` | `300.0` | SSE stream read timeout in seconds. Use 0 for no quiet-period timeout. |
| `--max-message-size` | `integer` | `16777216` | Maximum bytes for one JSON-RPC message, from stdin or from the server. Use -1 to disable the limit. |

## Specification & Schema Export

Commands for exporting deterministic MCP tool manifests and validating description length bounds in CI pipelines.

### litestar mcp export-tool-spec

Export the MCP tools/list specification as formatted JSON.

```bash
litestar mcp export-tool-spec [OPTIONS]
```

**Options**

| Option | Type | Default | Description |
| --- | --- | --- | --- |
| `--output`, `-o` | `Path` | `None` | Write the exported tool specification JSON to this file instead of stdout. |
| `--indent` | `integer` | `2` | Number of spaces for JSON indentation. |
| `--strict-bounds`, `--no-strict-bounds` | `bool` | `False` | Validate tool, parameter, and output field description lengths against bounds. |

### litestar mcp export-aistudio

Export a Google AI Studio Build compatible React/Vite project from this MCP app.

```bash
litestar mcp export-aistudio [OPTIONS]
```

**Options**

| Option | Type | Default | Description |
| --- | --- | --- | --- |
| `--output`, `-o` | `Path` | *required* | Target directory or .zip archive path for the exported Google AI Studio Build project. |
| `--format` | `Choice` | `"auto"` | Export output format (auto infers zip when --output ends with .zip). (Choices: `auto`, `dir`, `zip`) |
| `--app-name` | `text` | `None` | Optional display name override for metadata.json and package.json. |
| `--description` | `text` | `None` | Optional description override for metadata.json and README.md. |
| `--overwrite`, `--no-overwrite` | `bool` | `False` | Overwrite an existing archive or write into a non-empty directory. |

### litestar mcp validate

Validate MCP tool schemas, annotations, description bounds, and OAuth readiness.

```bash
litestar mcp validate [OPTIONS]
```

**Options**

| Option | Type | Default | Description |
| --- | --- | --- | --- |
| `--json` | `bool` | `False` | Emit the readiness report as formatted JSON. |
| `--strict` | `bool` | `False` | Treat readiness warnings as errors and exit non-zero. |
| `--require-oauth` | `bool` | `False` | Fail validation when MCPConfig.oauth is not configured. |
| `--require-annotations` | `bool` | `False` | Fail validation when any tool omits core ToolAnnotations hints. |
| `--max-tool-name-length` | `integer` | `256` | Maximum allowed tool name length in characters. |
| `--max-tool-description-length` | `integer` | `None` | Override maximum tool description length in characters. |
| `--max-param-description-length` | `integer` | `None` | Override maximum input parameter description length in characters. |
| `--max-output-field-description-length` | `integer` | `None` | Override maximum output field description length in characters. |

## Discovery & Interactive Execution

Commands for inspecting discovered MCP tools, resources, and skills or invoking a tool directly from the terminal.

### litestar mcp list-tools

List all available MCP tools.

```bash
litestar mcp list-tools
```

### litestar mcp list-resources

List all available MCP resources.

```bash
litestar mcp list-resources
```

### litestar mcp list-skills

List all available MCP skills.

```bash
litestar mcp list-skills [OPTIONS]
```

**Options**

| Option | Type | Default | Description |
| --- | --- | --- | --- |
| `--tag` | `text` | `None` | Filter skills by tag. |
| `--query` | `text` | `None` | Filter skills by substring query. |

### litestar mcp run

Run a discovered MCP tool by name.

```bash
litestar mcp run
```
