---
title: Multi-Tenant A2A Routing
---

# Multi-Tenant A2A

`LitestarA2A` supports multi-tenant deployments by reading tenant identifiers from request payloads, URL paths, or HTTP headers. Pair tenant routing with a `context_builder` callback and an owner-scoped task store so tenants stay isolated across every call.

```python title="a2a_http_json_multitenant.py"
--8<-- "docs/examples/snippets/a2a_http_json_multitenant.py:example"
```

Select the **A2A: Multi-Tenant Lanes** tab below to trace how tenant routing and isolation work end to end:

--8<-- "tools/docs/includes/diagram-a2a-interoperability.html"

---

## Resolution Order

On every JSON-RPC or HTTP+JSON request, the plugin checks three sources in order to populate `context.tenant`:

1. **URL path parameter**: Every JSON-RPC and HTTP+JSON route also mounts a tenant-prefixed variant such as `/a2a/{tenant}`. A request whose payload names a different tenant is rejected.
2. **Request payload**: Without a tenant in the URL, the plugin uses a non-empty tenant field from the parsed A2A request message.
3. **Fallback HTTP header**: When neither the payload nor the URL includes a tenant, the plugin checks the header named by `tenant_header` (default X-A2A-Tenant). Set it to None to turn off header fallback.

A2A 0.3 requests have no tenant field, so send the tenant in the URL or the header. On 0.3 HTTP+JSON paths such as `/a2a/v1/message:send`, `v1` is part of the protocol path, so use the header there.

---

## Context Builder

A tenant value sent in a URL, header, or payload is an untrusted claim until your app checks it against the signed-in caller. Register `A2AConfig(context_builder=...)` to verify tenant access before any A2A handler runs.

Before calling your callback, the plugin populates `context.user` from the Litestar request user, sets `context.tenant` to the candidate tenant, and collects requested extensions. Your callback may be sync or async and returns the authoritative `ServerCallContext`.

After the callback returns, the plugin never overwrites the tenant, user, or state values with raw request data. If your callback raises a Litestar authorization or permission exception, clients receive that HTTP status and its headers directly.

See [A2A, Bridges & Transports API](../reference/a2a-and-bridges.md) for full configuration details.

---

## User Identity and Stores

The A2A SDK identifies task and push-config owners using the authenticated user's `user_name` attribute. The plugin wraps the Litestar request user and checks `id`, `sub`, and `username` in order to populate that field.

If a request is authenticated but none of those attributes exist, the user name would be empty and authenticated callers could collide with anonymous tasks. To avoid cross-user leaks, the plugin raises a runtime error unless your callback assigns a custom A2A user with a non-empty name.

The reference app in `docs/examples/a2a_application/main.py` shows a complete setup with workspace authorization and owner-scoped stores:

```python title="docs/examples/a2a_application/main.py"
--8<-- "docs/examples/a2a_application/main.py:82:125"
```

Pass the same `owner_resolver` function to both the task store and the push notification config store:

```python title="docs/examples/a2a_application/main.py"
--8<-- "docs/examples/a2a_application/main.py:226:278"
```

Follow three practices when building multi-tenant A2A stores:

- **Use unambiguous owner keys**: Encoding the tenant and user name as a JSON array avoids key collisions when names contain colons.
- **Share one owner resolver**: Pass the exact same resolver to both `TaskStore` and `PushNotificationConfigStore` so webhooks follow the same tenant boundary as tasks.
- **Keep task IDs globally unique**: Because active streams and push dispatches look up tasks by ID, persistent stores must enforce globally unique IDs and immutable tenant-user ownership. Task lookups check ownership before allowing cancel or subscribe calls.
