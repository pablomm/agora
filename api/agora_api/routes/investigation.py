"""REST endpoints for Agora's investigative journalism extension (`/investigation/*`)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from agora_api.services import investigation

router = APIRouter(prefix="/investigation", tags=["investigation"])


class AlertStatusPatch(BaseModel):
    status: str


class AgentRunRequest(BaseModel):
    prompt: str | None = None
    investigate: bool = True
    async_run: bool = False
    max_scripts: int = Field(default=8, ge=1, le=20)
    max_alerts_to_investigate: int = Field(default=10, ge=0, le=50)


class InvestigateAlertRequest(BaseModel):
    max_sources: int = Field(default=4, ge=1, le=10)


class ScheduleCreateRequest(BaseModel):
    name: str
    job_type: str
    interval_minutes: int = Field(ge=1)
    config: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class SchedulePatchRequest(BaseModel):
    name: str | None = None
    interval_minutes: int | None = Field(default=None, ge=1)
    config: dict[str, Any] | None = None
    enabled: bool | None = None
    run_now: bool | None = None


@router.get("/summary")
def get_summary() -> dict[str, Any]:
    return investigation.get_summary()


@router.get("/coverage")
def get_coverage() -> dict[str, Any]:
    return investigation.get_coverage()


@router.get("/search")
def search(
    q: str = Query("", description="Search query across investigation entities, contracts, subsidies, alerts"),
    kind: str | None = None,
    ccaa: str | None = None,
    limit: int = Query(30, ge=1, le=100),
) -> dict[str, Any]:
    return investigation.search_investigation(q=q, kind=kind, ccaa=ccaa, limit=limit)


@router.get("/contracts")
def list_contracts(
    q: str | None = None,
    ccaa: str | None = None,
    scope: str | None = None,
    organism_id: str | None = None,
    company_id: str | None = None,
    minor_only: bool = False,
    year: int | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    return investigation.list_contracts(
        q=q,
        ccaa=ccaa,
        scope=scope,
        organism_id=organism_id,
        company_id=company_id,
        minor_only=minor_only,
        year=year,
        limit=limit,
        offset=offset,
    )


@router.get("/contracts/{contract_id:path}")
def get_contract_detail(contract_id: str) -> dict[str, Any]:
    return investigation.get_contract_detail(contract_id)


@router.get("/subsidies")
def list_subsidies(
    q: str | None = None,
    ccaa: str | None = None,
    scope: str | None = None,
    organism_id: str | None = None,
    company_id: str | None = None,
    masked_only: bool = False,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    return investigation.list_subsidies(
        q=q,
        ccaa=ccaa,
        scope=scope,
        organism_id=organism_id,
        company_id=company_id,
        masked_only=masked_only,
        limit=limit,
        offset=offset,
    )


@router.get("/boe")
def list_boe(
    q: str | None = None,
    gazette: str | None = None,
    event_type: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    return investigation.list_boe_events(
        q=q,
        gazette=gazette,
        event_type=event_type,
        limit=limit,
        offset=offset,
    )


@router.get("/companies")
def list_companies(
    q: str | None = None,
    status: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    return investigation.list_companies(q=q, status=status, limit=limit, offset=offset)


@router.get("/organisms")
def list_organisms(
    q: str | None = None,
    ccaa: str | None = None,
    admin_level: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    return investigation.list_organisms(
        q=q,
        ccaa=ccaa,
        admin_level=admin_level,
        limit=limit,
        offset=offset,
    )


@router.get("/electoral")
def list_electoral(
    q: str | None = None,
    election_type: str | None = None,
    year: int | None = None,
    territory_id: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    return investigation.list_electoral(
        q=q,
        election_type=election_type,
        year=year,
        territory_id=territory_id,
        limit=limit,
        offset=offset,
    )


@router.get("/officials")
def list_officials(
    q: str | None = None,
    category: str | None = None,
    active_only: bool = False,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    return investigation.list_officials(
        q=q,
        category=category,
        active_only=active_only,
        limit=limit,
        offset=offset,
    )


@router.get("/entities/{kind}/{entity_id:path}")
def get_entity_dossier(kind: str, entity_id: str) -> dict[str, Any]:
    return investigation.get_entity_dossier(kind=kind, entity_id=entity_id)


@router.get("/territories/{territory_id}/summary")
def get_territory_summary(territory_id: str) -> dict[str, Any]:
    return investigation.get_territory_summary(territory_id=territory_id)


@router.get("/links/explore")
def explore_links(
    node_type: str = Query(..., description="organism | company | person | contract | subsidy | territory | boe_event"),
    node_id: str = Query(...),
    max_hops: int = Query(2, ge=1, le=5),
    include_inferred: bool = True,
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    return investigation.explore_links(
        node_type=node_type,
        node_id=node_id,
        max_hops=max_hops,
        include_inferred=include_inferred,
        limit=limit,
    )


@router.get("/alerts")
def list_alerts(
    severity: str | None = None,
    status: str | None = None,
    pattern_type: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    return investigation.list_alerts(
        severity=severity,
        status=status,
        pattern_type=pattern_type,
        limit=limit,
        offset=offset,
    )


@router.post("/alerts/{alert_id:path}/investigate")
def investigate_alert(alert_id: str, body: InvestigateAlertRequest | None = None) -> dict[str, Any]:
    max_sources = body.max_sources if body is not None else 4
    return investigation.investigate_alert_online(alert_id, max_sources=max_sources)


@router.get("/alerts/{alert_id:path}")
def get_alert_detail(alert_id: str) -> dict[str, Any]:
    return investigation.get_alert_detail(alert_id)


@router.patch("/alerts/{alert_id:path}")
def patch_alert(alert_id: str, body: AlertStatusPatch) -> dict[str, Any]:
    return investigation.update_alert_status(alert_id, body.status)


@router.post("/agents/run")
def run_agents(body: AgentRunRequest | None = None) -> dict[str, Any]:
    req = body or AgentRunRequest()
    return investigation.trigger_agent_run(
        prompt=req.prompt,
        investigate=req.investigate,
        async_run=req.async_run,
        max_scripts=req.max_scripts,
        max_alerts_to_investigate=req.max_alerts_to_investigate,
    )


@router.get("/runs")
def list_runs(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    return investigation.list_runs(limit=limit, offset=offset)


@router.get("/runs/{run_id:path}")
def get_run(run_id: str) -> dict[str, Any]:
    return investigation.get_run(run_id)


@router.get("/schedules")
def list_schedules() -> dict[str, Any]:
    return investigation.list_schedules()


@router.post("/schedules")
def create_schedule(body: ScheduleCreateRequest) -> dict[str, Any]:
    return investigation.create_schedule(
        name=body.name,
        job_type=body.job_type,
        interval_minutes=body.interval_minutes,
        config=body.config,
        enabled=body.enabled,
    )


@router.patch("/schedules/{schedule_id:path}")
def patch_schedule(schedule_id: str, body: SchedulePatchRequest) -> dict[str, Any]:
    return investigation.update_schedule(
        schedule_id,
        name=body.name,
        interval_minutes=body.interval_minutes,
        config=body.config,
        enabled=body.enabled,
        run_now=body.run_now,
    )
