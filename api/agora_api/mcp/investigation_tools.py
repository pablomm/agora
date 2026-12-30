"""Investigative journalism MCP tools registered on Agora's MCP server."""

from __future__ import annotations

from typing import Any, Callable

from agora_api.services import investigation


def register_investigation_tools(tool_decorator: Callable) -> dict[str, Callable]:
    """Register the 7 investigative MCP tools using the server's `@tool` wrapper."""

    @tool_decorator
    def search_investigation(
        query: str,
        kind: str | None = None,
        ccaa: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Search across linked investigative entities (organisms, companies, people, contracts,
        subsidies, BOE/BORME events, electoral candidacies, public officials, and alerts).
        Optional `kind` filter and `ccaa` code ('01'..'19')."""
        return investigation.search_investigation(
            q=query,
            kind=kind,
            ccaa=ccaa,
            limit=max(1, min(int(limit), 100)),
        )

    @tool_decorator
    def get_investigation_dossier(entity_kind: str, entity_id: str) -> dict[str, Any]:
        """Get a complete investigative dossier for an `organism`, `company`, `person`, or
        `territory`, separating verified `direct_links` from `inferred_weak_links` and listing
        contracts, subsidies, BORME roles, electoral candidacies, officials, BOE events, and alerts."""
        return investigation.get_entity_dossier(kind=entity_kind, entity_id=entity_id)

    @tool_decorator
    def explore_weak_links(
        node_type: str,
        node_id: str,
        max_hops: int = 2,
        include_inferred: bool = True,
    ) -> dict[str, Any]:
        """Explore multi-hop relationships around an investigative node (`organism`, `company`,
        `person`, `contract`, `subsidy`, `territory`, `boe_event`), distinguishing `direct` edges
        from `inferred_weak` connections with path and evidence."""
        return investigation.explore_links(
            node_type=node_type,
            node_id=node_id,
            max_hops=max_hops,
            include_inferred=include_inferred,
        )

    @tool_decorator
    def list_investigation_alerts(
        severity: str | None = None,
        status: str | None = None,
        pattern_type: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """List emitted investigative alerts filtered by `severity` (low|medium|high|critical),
        `status` (new|investigated|confirmed|dismissed), or `pattern_type`."""
        return investigation.list_alerts(
            severity=severity,
            status=status,
            pattern_type=pattern_type,
            limit=max(1, min(int(limit), 100)),
        )

    @tool_decorator
    def get_alert_detail(alert_id: str) -> dict[str, Any]:
        """Retrieve full details for an investigative alert: the generated SQL/Python script,
        verified database evidence records (`exists_in_db` + snapshot), and external web sources
        collected during internet research."""
        return investigation.get_alert_detail(alert_id=alert_id)

    @tool_decorator
    def run_investigation_agents(
        prompt: str | None = None,
        investigate: bool = True,
    ) -> dict[str, Any]:
        """Run an agentic investigative sweep over `investigation.sqlite`, generating and executing
        sandboxed SQL/Python scripts, emitting verified alerts, and optionally researching them on
        the internet (`investigate=True`)."""
        return investigation.trigger_agent_run(
            prompt=prompt,
            investigate=investigate,
            async_run=False,
        )

    @tool_decorator
    def investigate_alert_online(alert_id: str) -> dict[str, Any]:
        """Run real-time internet research on an emitted investigative alert, verifying candidate
        URLs and storing HTTP-verified sources and snippets in `alert_web_sources`."""
        return investigation.investigate_alert_online(alert_id=alert_id)

    return {
        "search_investigation": search_investigation,
        "get_investigation_dossier": get_investigation_dossier,
        "explore_weak_links": explore_weak_links,
        "list_investigation_alerts": list_investigation_alerts,
        "get_alert_detail": get_alert_detail,
        "run_investigation_agents": run_investigation_agents,
        "investigate_alert_online": investigate_alert_online,
    }
