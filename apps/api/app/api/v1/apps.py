import uuid
from datetime import datetime, timezone
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from app.core.audit import record_audit_event
from app.core.quotas import enforce_workspace_quota
from app.core.rate_limit import check_workspace_rate_limit
from app.core.secret_refs import env_vars_from_config, validate_secret_references
from app.models.quota import QuotaResourceClass
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import Caller, authorize_workspace_access, get_caller
from app.core.db_errors import unexpected_integrity_error, violated_constraint
from app.core.events import OutboxTopic, create_outbox_event
from app.core.idempotency import (
    check_idempotency,
    compute_payload_hash,
    create_idempotency_record,
    get_idempotency_key,
    handle_idempotency_race,
)
from app.core.image_policy import validate_image_policy
from app.core.pagination import decode_cursor, encode_cursor
from app.db.session import get_db
from app.models.application import Application
from app.models.release import Release, ReleaseStatus
from app.models.repository import Repository
from app.models.workspace import WorkspaceRole
from app.schemas.application import (
    ApplicationListResponse,
    ApplicationResponse,
    CreateApplicationRequest,
    DeployReleaseRequest,
    ReleaseListResponse,
    ReleaseResponse,
    RollbackRequest,
    UpdateApplicationRequest,
)
import re
from app.schemas.common import AcceptedOperationResponse
from app.schemas.repository import TriggerBuildRequest

router = APIRouter(tags=["Applications"])


@router.post(
    "/workspaces/{workspace_id}/apps",
    response_model=ApplicationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_application(
    workspace_id: uuid.UUID,
    payload: CreateApplicationRequest,
    caller: Caller = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> ApplicationResponse:
    # Verify caller membership in workspace (requires DEVELOPER)
    await authorize_workspace_access(
        db, caller, workspace_id, min_role=WorkspaceRole.DEVELOPER, not_found_detail="Workspace not found"
    )

    # Check slug uniqueness within workspace
    app_stmt = select(Application).where(
        Application.workspace_id == workspace_id, Application.slug == payload.slug
    )
    existing_app = (await db.execute(app_stmt)).scalar_one_or_none()
    if existing_app:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Application with slug '{payload.slug}' already exists in this workspace",
        )

    if payload.repository_id is not None:
        repo = (
            await db.execute(
                select(Repository).where(
                    Repository.id == payload.repository_id,
                    Repository.workspace_id == workspace_id,
                )
            )
        ).scalar_one_or_none()
        if not repo:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Repository not found in this workspace",
            )

    app = Application(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        name=payload.name,
        slug=payload.slug,
        workload_type=payload.workload_type,
        desired_generation=1,
        repository_id=payload.repository_id,
        dockerfile_path=payload.dockerfile_path,
        context_dir=payload.context_dir,
        git_branch=payload.git_branch,
    )
    db.add(app)
    record_audit_event(
        db=db,
        workspace_id=workspace_id,
        actor_subject=caller.subject,
        action="app.created",
        target_type="APPLICATION",
        target_id=str(app.id),
        details={"slug": app.slug, "workload_type": app.workload_type.value},
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        # The slug pre-check above is not atomic: a concurrent request may have
        # inserted the same slug in between. Report the documented 409 rather
        # than letting the unique violation surface as a 500.
        await db.rollback()
        if violated_constraint(exc) != "uq_application_workspace_slug":
            raise unexpected_integrity_error(exc, "createApplication") from exc
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Application with slug '{payload.slug}' already exists in this workspace",
        ) from exc
    await db.refresh(app)

    return ApplicationResponse(
        id=app.id,
        workspace_id=app.workspace_id,
        name=app.name,
        slug=app.slug,
        workload_type=app.workload_type.value,
        desired_generation=app.desired_generation,
        current_release_id=app.current_release_id,
        repository_id=app.repository_id,
        dockerfile_path=app.dockerfile_path,
        context_dir=app.context_dir,
        git_branch=app.git_branch,
        created_at=app.created_at,
    )


@router.post(
    "/apps/{app_id}/deployments",
    response_model=AcceptedOperationResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def deploy_release(
    request: Request,
    app_id: uuid.UUID,
    payload: DeployReleaseRequest,
    idempotency_key: str = Depends(get_idempotency_key),
    caller: Caller = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> AcceptedOperationResponse:
    # Find application workspace_id without lock to verify existence and ownership
    # (scalar query avoids loading Application entity into ORM identity map before lock)
    ws_stmt = select(Application.workspace_id).where(Application.id == app_id)
    workspace_id = (await db.execute(ws_stmt)).scalar_one_or_none()
    if not workspace_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application not found",
        )

    # Tenant isolation: verify caller membership of application's workspace BEFORE taking row lock
    await authorize_workspace_access(
        db, caller, workspace_id, min_role=WorkspaceRole.DEVELOPER, not_found_detail="Application not found"
    )

    # Image policy check: verify image against approved registry allowlist (Decision D13, ADR-0004 §8)
    validate_image_policy(payload.image_digest)

    # Acquire exclusive row lock for safe generation increment (populate_existing=True ensures fresh entity)
    lock_stmt = (
        select(Application)
        .where(Application.id == app_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    app = (await db.execute(lock_stmt)).scalar_one()

    endpoint = f"/v1/apps/{app_id}/deployments"
    payload_hash = compute_payload_hash(payload)

    # 1. Idempotency Check
    cached_response = await check_idempotency(
        db, workspace_id, endpoint, idempotency_key, payload_hash
    )
    if cached_response:
        return cached_response

    await validate_secret_references(db, workspace_id, payload.env_vars)

    await check_workspace_rate_limit(request, workspace_id, "apps.deploy")
    await enforce_workspace_quota(
        db, workspace_id, QuotaResourceClass.DEPLOYED_SERVICE, application_id=app.id, reserve=True
    )

    # 2. Increment generation & determine release number (MAX(release_number) + 1 under row lock)
    rel_max_stmt = select(func.coalesce(func.max(Release.release_number), 0)).where(
        Release.application_id == app.id
    )
    release_max = (await db.execute(rel_max_stmt)).scalar() or 0
    next_release_number = release_max + 1

    app.desired_generation += 1

    release_id = uuid.uuid4()
    config_data = {
        "port": payload.port,
        "health_path": payload.health_path,
        "env_vars": payload.env_vars,
        "cpu_limit": payload.cpu_limit,
        "memory_limit": payload.memory_limit,
    }

    release = Release(
        id=release_id,
        application_id=app.id,
        workspace_id=workspace_id,
        release_number=next_release_number,
        image_digest=payload.image_digest,
        config_json=config_data,
        status=ReleaseStatus.IMAGE_READY,
    )
    db.add(release)
    record_audit_event(
        db=db,
        workspace_id=workspace_id,
        actor_subject=caller.subject,
        action="app.release.deployed",
        target_type="RELEASE",
        target_id=str(release_id),
        details={
            "application_id": str(app.id),
            "release_number": next_release_number,
            "image_digest": payload.image_digest,
        },
    )

    # 3. Create Outbox Event
    event_id = uuid.uuid4()
    outbox_event = create_outbox_event(
        workspace_id=workspace_id,
        event_id=event_id,
        topic=OutboxTopic.APP_DEPLOYMENT_REQUESTED.value,
        payload={
            "event_id": str(event_id),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "workspace_id": str(workspace_id),
            "application_id": str(app.id),
            "release_id": str(release_id),
            "generation": app.desired_generation,
            "image_digest": payload.image_digest,
            "port": payload.port,
            "health_path": payload.health_path,
        },
        headers={"idempotency_key": idempotency_key},
    )
    db.add(outbox_event)

    # 4. Create Idempotency Record
    idemp_record = create_idempotency_record(
        workspace_id=workspace_id,
        endpoint=endpoint,
        idempotency_key=idempotency_key,
        payload_hash=payload_hash,
        response_code=202,
        operation_id=release_id,
    )
    db.add(idemp_record)

    try:
        await db.commit()
    except IntegrityError as exc:
        return await handle_idempotency_race(
            db, exc, workspace_id, endpoint, idempotency_key, payload_hash
        )

    return AcceptedOperationResponse(
        operation_id=release_id,
        status="ACCEPTED",
        status_url=f"/v1/operations/{release_id}",
    )


@router.post(
    "/apps/{app_id}/rollbacks",
    response_model=AcceptedOperationResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def rollback_release(
    request: Request,
    app_id: uuid.UUID,
    payload: RollbackRequest,
    idempotency_key: str = Depends(get_idempotency_key),
    caller: Caller = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> AcceptedOperationResponse:
    # Find application workspace_id without lock to verify existence and ownership
    # (scalar query avoids loading Application entity into ORM identity map before lock)
    ws_stmt = select(Application.workspace_id).where(Application.id == app_id)
    workspace_id = (await db.execute(ws_stmt)).scalar_one_or_none()
    if not workspace_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application not found",
        )

    # Tenant isolation: verify caller membership of application's workspace BEFORE taking row lock
    await authorize_workspace_access(
        db, caller, workspace_id, min_role=WorkspaceRole.DEVELOPER, not_found_detail="Application not found"
    )

    # Acquire exclusive row lock for safe generation increment (populate_existing=True ensures fresh entity)
    lock_stmt = (
        select(Application)
        .where(Application.id == app_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    app = (await db.execute(lock_stmt)).scalar_one()

    endpoint = f"/v1/apps/{app_id}/rollbacks"
    payload_hash = compute_payload_hash(payload)

    # 1. Idempotency Check
    cached_response = await check_idempotency(
        db, workspace_id, endpoint, idempotency_key, payload_hash
    )
    if cached_response:
        return cached_response

    target_rel_stmt = select(Release).where(
        Release.id == payload.target_release_id, Release.application_id == app.id
    )
    target_rel = (await db.execute(target_rel_stmt)).scalar_one_or_none()
    if not target_rel:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Target release not found for this application",
        )

    await validate_secret_references(
        db, workspace_id, env_vars_from_config(target_rel.config_json)
    )

    await check_workspace_rate_limit(request, workspace_id, "apps.rollback")
    await enforce_workspace_quota(
        db, workspace_id, QuotaResourceClass.DEPLOYED_SERVICE, application_id=app.id, reserve=True
    )

    # 2. Increment generation & determine release number
    app.desired_generation += 1

    rel_max_stmt = select(func.coalesce(func.max(Release.release_number), 0)).where(
        Release.application_id == app.id
    )
    release_max = (await db.execute(rel_max_stmt)).scalar() or 0
    next_release_number = release_max + 1

    new_release_id = uuid.uuid4()
    rollback_release_obj = Release(
        id=new_release_id,
        application_id=app.id,
        workspace_id=workspace_id,
        release_number=next_release_number,
        image_digest=target_rel.image_digest,
        config_json=target_rel.config_json,
        status=ReleaseStatus.IMAGE_READY,
    )
    db.add(rollback_release_obj)
    record_audit_event(
        db=db,
        workspace_id=workspace_id,
        actor_subject=caller.subject,
        action="app.release.rolled_back",
        target_type="RELEASE",
        target_id=str(new_release_id),
        details={
            "application_id": str(app.id),
            "target_release_id": str(target_rel.id),
            "release_number": next_release_number,
        },
    )

    # Extract port and health_path from target release config
    target_config = target_rel.config_json or {}
    port = target_config.get("port", 8080)
    health_path = target_config.get("health_path", "/healthz")

    # 3. Insert outbox event
    event_id = uuid.uuid4()
    outbox_event = create_outbox_event(
        workspace_id=workspace_id,
        event_id=event_id,
        topic=OutboxTopic.APP_DEPLOYMENT_REQUESTED.value,
        payload={
            "event_id": str(event_id),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "workspace_id": str(workspace_id),
            "application_id": str(app.id),
            "release_id": str(new_release_id),
            "generation": app.desired_generation,
            "image_digest": target_rel.image_digest,
            "port": port,
            "health_path": health_path,
            "is_rollback": True,
            "target_release_id": str(target_rel.id),
        },
        headers={"rollback_from": str(target_rel.id), "idempotency_key": idempotency_key},
    )
    db.add(outbox_event)

    # 4. Create Idempotency Record
    idemp_record = create_idempotency_record(
        workspace_id=workspace_id,
        endpoint=endpoint,
        idempotency_key=idempotency_key,
        payload_hash=payload_hash,
        response_code=202,
        operation_id=new_release_id,
    )
    db.add(idemp_record)

    try:
        await db.commit()
    except IntegrityError as exc:
        return await handle_idempotency_race(
            db, exc, workspace_id, endpoint, idempotency_key, payload_hash
        )

    return AcceptedOperationResponse(
        operation_id=new_release_id,
        status="ACCEPTED",
        status_url=f"/v1/operations/{new_release_id}",
    )


@router.get(
    "/apps/{app_id}/releases",
    response_model=ReleaseListResponse,
    status_code=status.HTTP_200_OK,
)
async def list_releases(
    app_id: uuid.UUID,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: Optional[str] = Query(default=None),
    caller: Caller = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> ReleaseListResponse:
    # 1. Look up application
    app_stmt = select(Application).where(Application.id == app_id)
    app = (await db.execute(app_stmt)).scalar_one_or_none()
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application not found",
        )

    # 2. Authorize workspace access (VIEWER or higher)
    await authorize_workspace_access(
        db, caller, app.workspace_id, min_role=WorkspaceRole.VIEWER, not_found_detail="Application not found"
    )

    # 3. Query releases with cursor pagination
    stmt = select(Release).where(Release.application_id == app_id)
    if cursor:
        cursor_ts, cursor_id = decode_cursor(cursor)
        stmt = stmt.where(
            (Release.created_at < cursor_ts)
            | ((Release.created_at == cursor_ts) & (Release.id < cursor_id))
        )

    stmt = stmt.order_by(Release.created_at.desc(), Release.id.desc()).limit(limit + 1)
    releases = (await db.execute(stmt)).scalars().all()

    next_cursor = None
    if len(releases) > limit:
        next_item = releases[limit - 1]
        next_cursor = encode_cursor(next_item.created_at, next_item.id)
        releases = releases[:limit]

    items = [
        ReleaseResponse(
            id=r.id,
            application_id=r.application_id,
            workspace_id=r.workspace_id,
            release_number=r.release_number,
            image_digest=r.image_digest,
            config_json=r.config_json or {},
            status=r.status,
            status_reason=r.status_reason,
            commit_sha=r.commit_sha,
            git_ref=r.git_ref,
            commit_message=r.commit_message,
            build_duration_ms=r.build_duration_ms,
            build_logs=r.build_logs,
            created_at=r.created_at,
        )
        for r in releases
    ]
    return ReleaseListResponse(items=items, next_cursor=next_cursor)


@router.get(
    "/workspaces/{workspace_id}/apps",
    response_model=ApplicationListResponse,
    status_code=status.HTTP_200_OK,
)
async def list_workspace_applications(
    workspace_id: uuid.UUID,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: Optional[str] = Query(default=None),
    caller: Caller = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> ApplicationListResponse:
    # 1. Authorize workspace access (VIEWER or higher)
    await authorize_workspace_access(
        db, caller, workspace_id, min_role=WorkspaceRole.VIEWER, not_found_detail="Workspace not found"
    )

    # 2. Query applications with cursor pagination
    stmt = select(Application).where(Application.workspace_id == workspace_id)
    if cursor:
        cursor_ts, cursor_id = decode_cursor(cursor)
        stmt = stmt.where(
            (Application.created_at < cursor_ts)
            | ((Application.created_at == cursor_ts) & (Application.id < cursor_id))
        )

    stmt = stmt.order_by(Application.created_at.desc(), Application.id.desc()).limit(limit + 1)
    apps = (await db.execute(stmt)).scalars().all()

    next_cursor = None
    if len(apps) > limit:
        next_item = apps[limit - 1]
        next_cursor = encode_cursor(next_item.created_at, next_item.id)
        apps = apps[:limit]

    items = [
        ApplicationResponse(
            id=app.id,
            workspace_id=app.workspace_id,
            name=app.name,
            slug=app.slug,
            workload_type=app.workload_type.value,
            desired_generation=app.desired_generation,
            current_release_id=app.current_release_id,
            repository_id=app.repository_id,
            dockerfile_path=app.dockerfile_path,
            context_dir=app.context_dir,
            git_branch=app.git_branch,
            created_at=app.created_at,
        )
        for app in apps
    ]
    return ApplicationListResponse(items=items, next_cursor=next_cursor)


@router.get(
    "/apps/{app_id}",
    response_model=ApplicationResponse,
    status_code=status.HTTP_200_OK,
)
async def get_application(
    app_id: uuid.UUID,
    caller: Caller = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> ApplicationResponse:
    stmt = select(Application).where(Application.id == app_id)
    app = (await db.execute(stmt)).scalar_one_or_none()
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application not found",
        )

    # Tenant isolation: verify caller membership of application's workspace (VIEWER or higher)
    await authorize_workspace_access(
        db, caller, app.workspace_id, min_role=WorkspaceRole.VIEWER, not_found_detail="Application not found"
    )

    return ApplicationResponse(
        id=app.id,
        workspace_id=app.workspace_id,
        name=app.name,
        slug=app.slug,
        workload_type=app.workload_type.value,
        desired_generation=app.desired_generation,
        current_release_id=app.current_release_id,
        repository_id=app.repository_id,
        dockerfile_path=app.dockerfile_path,
        context_dir=app.context_dir,
        git_branch=app.git_branch,
        created_at=app.created_at,
    )


@router.patch(
    "/apps/{app_id}",
    response_model=ApplicationResponse,
    status_code=status.HTTP_200_OK,
)
async def update_application(
    app_id: uuid.UUID,
    payload: UpdateApplicationRequest,
    caller: Caller = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> ApplicationResponse:
    stmt = select(Application).where(Application.id == app_id)
    app = (await db.execute(stmt)).scalar_one_or_none()
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application not found",
        )

    await authorize_workspace_access(
        db, caller, app.workspace_id, min_role=WorkspaceRole.DEVELOPER, not_found_detail="Application not found"
    )

    if payload.repository_id is not None:
        from app.models.repository import Repository
        repo = (
            await db.execute(
                select(Repository).where(
                    Repository.id == payload.repository_id,
                    Repository.workspace_id == app.workspace_id,
                )
            )
        ).scalar_one_or_none()
        if not repo:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Repository not found in this workspace",
            )
        app.repository_id = payload.repository_id
    elif "repository_id" in payload.model_fields_set and payload.repository_id is None:
        app.repository_id = None

    if payload.name is not None:
        app.name = payload.name
    if payload.dockerfile_path is not None:
        app.dockerfile_path = payload.dockerfile_path
    if payload.context_dir is not None:
        app.context_dir = payload.context_dir
    if payload.git_branch is not None:
        app.git_branch = payload.git_branch

    await db.commit()
    await db.refresh(app)

    return ApplicationResponse(
        id=app.id,
        workspace_id=app.workspace_id,
        name=app.name,
        slug=app.slug,
        workload_type=app.workload_type.value,
        desired_generation=app.desired_generation,
        current_release_id=app.current_release_id,
        repository_id=app.repository_id,
        dockerfile_path=app.dockerfile_path,
        context_dir=app.context_dir,
        git_branch=app.git_branch,
        created_at=app.created_at,
    )


@router.post(
    "/apps/{app_id}/builds",
    response_model=ReleaseResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def trigger_build(
    request: Request,
    app_id: uuid.UUID,
    payload: TriggerBuildRequest,
    caller: Caller = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> ReleaseResponse:
    ws_stmt = select(Application.workspace_id).where(Application.id == app_id)
    workspace_id = (await db.execute(ws_stmt)).scalar_one_or_none()
    if not workspace_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application not found",
        )

    await authorize_workspace_access(
        db, caller, workspace_id, min_role=WorkspaceRole.DEVELOPER, not_found_detail="Application not found"
    )

    lock_stmt = (
        select(Application)
        .where(Application.id == app_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    app = (await db.execute(lock_stmt)).scalar_one()

    if not app.repository_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Application has no connected Git repository",
        )

    rel_max_stmt = select(func.coalesce(func.max(Release.release_number), 0)).where(
        Release.application_id == app.id
    )
    release_max = (await db.execute(rel_max_stmt)).scalar() or 0
    next_release_number = release_max + 1

    commit_sha = payload.commit_sha
    if commit_sha:
        commit_sha = commit_sha.strip()
        if not re.match(r"^[0-9a-fA-F]{7,40}$", commit_sha):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid commit_sha format; expected 7-40 hex characters",
            )
    git_ref = payload.git_ref or app.git_branch or "main"

    await check_workspace_rate_limit(request, app.workspace_id, "apps.build")
    await enforce_workspace_quota(
        db, app.workspace_id, QuotaResourceClass.CONCURRENT_BUILD, reserve=True
    )

    latest_rel_stmt = (
        select(Release)
        .where(Release.application_id == app.id)
        .order_by(Release.release_number.desc())
        .limit(1)
    )
    latest_rel = (await db.execute(latest_rel_stmt)).scalar_one_or_none()
    config_json = (
        dict(latest_rel.config_json)
        if (latest_rel and latest_rel.config_json)
        else {"port": 8080, "health_path": "/healthz"}
    )
    if payload.port is not None:
        config_json["port"] = payload.port
    if payload.health_path is not None:
        config_json["health_path"] = payload.health_path

    await validate_secret_references(
        db, app.workspace_id, env_vars_from_config(config_json)
    )

    release = Release(
        id=uuid.uuid4(),
        application_id=app.id,
        workspace_id=app.workspace_id,
        repository_id=app.repository_id,
        release_number=next_release_number,
        commit_sha=commit_sha,
        git_ref=git_ref,
        commit_message=payload.commit_message or "Manual trigger build",
        image_digest="pending",
        config_json=config_json,
        status=ReleaseStatus.REQUESTED,
    )
    db.add(release)
    record_audit_event(
        db=db,
        workspace_id=app.workspace_id,
        actor_subject=caller.subject,
        action="app.build.triggered",
        target_type="RELEASE",
        target_id=str(release.id),
        details={
            "application_id": str(app.id),
            "release_number": next_release_number,
            "commit_sha": commit_sha,
            "git_ref": git_ref,
        },
    )
    outbox_evt = create_outbox_event(
        workspace_id=app.workspace_id,
        topic=OutboxTopic.APP_BUILD_REQUESTED,
        payload={
            "release_id": str(release.id),
            "application_id": str(app.id),
            "workspace_id": str(app.workspace_id),
            "repository_id": str(app.repository_id),
            "commit_sha": commit_sha,
            "git_ref": git_ref,
            "dockerfile_path": app.dockerfile_path,
            "context_dir": app.context_dir,
        },
    )
    db.add(outbox_evt)
    await db.commit()
    await db.refresh(release)

    return ReleaseResponse(
        id=release.id,
        application_id=release.application_id,
        workspace_id=release.workspace_id,
        release_number=release.release_number,
        image_digest=release.image_digest,
        config_json=release.config_json or {},
        status=release.status,
        status_reason=release.status_reason,
        commit_sha=release.commit_sha,
        git_ref=release.git_ref,
        commit_message=release.commit_message,
        build_duration_ms=release.build_duration_ms,
        build_logs=release.build_logs,
        created_at=release.created_at,
    )


