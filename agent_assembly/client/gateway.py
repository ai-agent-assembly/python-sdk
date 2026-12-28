"""Gateway client for communication with the governance gateway."""

from __future__ import annotations

from typing import Any

import httpx

from agent_assembly.client.dispatch import DispatchToolResult
from agent_assembly.core.audit_sink import AUDIT_SINK_ABSENT, AuditSinkDisposition
from agent_assembly.core.transport_security import require_secure_http_url
from agent_assembly.exceptions import GatewayError


def _flat_string_metadata(metadata: dict[str, Any]) -> dict[str, str]:
    """Reduce edge metadata to the gateway's flat string-to-string contract.

    ``POST /api/v1/topology/edges`` accepts ``metadata_json`` only as a flat JSON
    object of string keys to string values and answers 400 otherwise
    (AAASM-6525). ``EdgeEmitter`` runs ``report_edge`` on a daemon thread that
    logs and swallows errors, so a value the gateway would refuse has to be
    caught here, where the cause is still named, instead of vanishing as a
    silent 400. Scalars are stringified (booleans as JSON ``true``/``false``);
    ``None`` and containers have no faithful string form and are refused.
    """
    flat: dict[str, str] = {}
    for key, value in metadata.items():
        if not isinstance(key, str):
            raise ValueError(f"edge metadata key {key!r} must be a str")
        if isinstance(value, bool):
            flat[key] = "true" if value else "false"
        elif isinstance(value, (int, float, str)):
            flat[key] = str(value)
        else:
            raise ValueError(
                f"edge metadata value for {key!r} must be a str, int, float or bool, "
                f"not {type(value).__name__}: the gateway accepts a flat string map only"
            )
    return flat


class GatewayClient:
    """Client for communicating with the Agent Assembly governance gateway.

    Under the ``observe`` / ``disabled`` postures this object is handed to the
    framework adapters as the governance interceptor unchanged, so its surface is
    also the audit surface — and it has no ``record_result`` and no
    ``on_tool_end``, so the adapters' audit hook does not resolve and no record is
    emitted for a governed tool call. Declared in :attr:`audit_sink`
    (AAASM-5731). ``report_edge`` is topology metadata, not a tool-call audit
    record, and does not close this gap.
    """

    audit_sink: AuditSinkDisposition = AUDIT_SINK_ABSENT

    def __init__(
        self,
        gateway_url: str,
        agent_id: str,
        api_key: str | None = None,
        timeout: int = 30,
        *,
        control_plane_url: str | None = None,
        parent_agent_id: str | None = None,
        team_id: str | None = None,
        delegation_reason: str | None = None,
        spawned_by_tool: str | None = None,
        depth: int | None = None,
        enforcement_mode: str | None = None,
        allow_insecure: bool = False,
    ) -> None:
        """
        Initialize the GatewayClient.

        Args:
            gateway_url: URL of the governance gateway
            agent_id: Unique identifier for the agent
            api_key: Optional API key for authentication
            timeout: Request timeout in seconds
            control_plane_url: Optional URL of the control-plane HTTP API. When
                set, the remaining HTTP routes (``/topology/edges``,
                ``/dispatch_tool``) are issued against it; when ``None`` (the
                default) they fall back to ``gateway_url`` — the backwards-compatible
                single-host OSS dev setup. Agent registration and policy checks
                go through the native gRPC path (ADR 0004), not these HTTP routes.
            parent_agent_id: Parent agent ID for topology tracking
            team_id: Team ID this agent belongs to
            delegation_reason: Human-readable reason for delegation
            spawned_by_tool: Name of the tool that spawned this agent
            depth: Spawn depth in the agent lineage tree
            enforcement_mode: Per-agent governance posture for this agent.
                ``None`` (the default) lets the gateway apply its server-side
                default of live enforcement. Stored for reference; registration
                itself now goes through the native gRPC path (ADR 0004).
            allow_insecure: Permit sending the ``Authorization: Bearer`` API key
                over plaintext ``http://`` to a **non-loopback** host. Off by
                default — a remote ``http://`` base URL with an API key set is
                refused with :class:`ValueError`, because the Bearer credential
                would travel unencrypted (AAASM-3725). Loopback ``http://`` is
                always allowed (local dev gateway).
        """
        self.gateway_url = gateway_url.rstrip("/")
        self.control_plane_url = control_plane_url.rstrip("/") if control_plane_url else None
        self.agent_id = agent_id
        self.api_key = api_key
        self.timeout = timeout
        self.parent_agent_id = parent_agent_id
        self.team_id = team_id
        self.delegation_reason = delegation_reason
        self.spawned_by_tool = spawned_by_tool
        self.depth = depth
        self.enforcement_mode = enforcement_mode
        self.allow_insecure = allow_insecure
        self._client: httpx.Client | None = None

    @property
    def client(self) -> httpx.Client:
        """Get or create the HTTP client.

        The base URL is ``control_plane_url`` when one was supplied, otherwise
        it falls back to ``gateway_url`` (single-host OSS dev).
        """
        if self._client is None:
            base_url = self.control_plane_url or self.gateway_url
            require_secure_http_url(
                base_url,
                has_api_key=bool(self.api_key),
                allow_insecure=self.allow_insecure,
            )
            headers = {}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            self._client = httpx.Client(
                base_url=base_url,
                headers=headers,
                timeout=self.timeout,
            )
        return self._client

    def close(self) -> None:
        """Close the HTTP client."""
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> GatewayClient:
        """Context manager entry."""
        return self

    def __exit__(self, *args: object) -> None:
        """Context manager exit."""
        self.close()

    def __repr__(self) -> str:
        """Return a repr that never reveals the API key.

        The default ``repr`` does not expose ``api_key``, but an explicit one
        guarantees no debug log, traceback frame, or ``repr()`` call leaks the
        credential — only whether a key is set, not its value (AAASM-3642).
        """
        api_key_state = "<redacted>" if self.api_key else "None"
        return f"GatewayClient(gateway_url={self.gateway_url!r}, agent_id={self.agent_id!r}, api_key={api_key_state})"

    def report_edge(
        self,
        source_agent_id: str,
        target_agent_id: str,
        edge_type: str,
        metadata: dict[str, str | int | float | bool] | None = None,
    ) -> dict[str, Any]:
        """
        Report a directed edge between two agents to the topology store.

        Args:
            source_agent_id: ID of the source agent
            target_agent_id: ID of the target agent
            edge_type: Semantic type of the edge (e.g. "messages", "delegates_to")
            metadata: Optional flat map of string keys to scalar values (str, int, float,
                bool) to attach to the edge. Scalars are sent as strings; nested
                dicts/lists and ``None`` are refused because the gateway accepts a flat
                string map only.

        Returns:
            Response data containing the assigned edge id

        Raises:
            ValueError: If ``metadata`` holds a value the gateway cannot accept.
            GatewayError: If the request fails
        """
        import json as _json

        body: dict[str, str] = {
            "source_agent_id": source_agent_id,
            "target_agent_id": target_agent_id,
            "edge_type": edge_type,
        }
        if metadata is not None:
            body["metadata_json"] = _json.dumps(_flat_string_metadata(metadata))
        try:
            response = self.client.post("/topology/edges", json=body)
            response.raise_for_status()
            data: dict[str, Any] = response.json()
            return data
        except httpx.HTTPError as e:
            raise GatewayError(f"Failed to report edge: {e}") from e

    async def dispatch_tool(self, tool_name: str, args: dict[str, Any]) -> DispatchToolResult:
        """
        Dispatch a tool with placeholder-form args (AAASM-1920 Secret Injection).

        The gateway resolves every ``${NAME}`` placeholder in ``args`` against
        its registered ``SecretsStore``, emits a placeholder-form audit entry,
        and returns the resolved args plus the list of substituted names.

        The LLM never observes the resolved credential value: the agent code
        holds the placeholder, Assembly resolves it on the gateway side, and
        the response is forwarded to the tool sink only.

        Args:
            tool_name: Name of the tool to dispatch (e.g. ``"call_database"``).
            args: Placeholder-form args. May contain ``${NAME}`` tokens that
                will be resolved server-side before the tool is invoked.

        Returns:
            ``DispatchToolResult`` with the resolved args + the list of
            placeholder names that were substituted.

        Raises:
            GatewayError: If the request fails for any reason — including a
                422 Unprocessable Entity when ``args`` references a placeholder
                that is not registered in the gateway's ``SecretsStore``.
        """
        body = {"tool": tool_name, "args": args}
        try:
            response = self.client.post("/dispatch_tool", json=body)
            response.raise_for_status()
            data = response.json()
            return DispatchToolResult(
                resolved_args=data.get("resolved_args", {}),
                names_substituted=list(data.get("names_substituted", [])),
            )
        except httpx.HTTPError as e:
            raise GatewayError(f"Failed to dispatch tool {tool_name}: {e}") from e
