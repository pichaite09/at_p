"""Application service for workflow CRUD."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

from sqlalchemy import func, select

from storage.db import DatabaseRuntime
from storage.models import Workflow, WorkflowStep, WorkflowVersion


@dataclass(frozen=True)
class WorkflowPayload:
    name: str
    description: str
    notes: str = ""


@dataclass(frozen=True)
class WorkflowStepPayload:
    step_key: str
    step_type: str
    params_json: str = ""
    timeout_seconds: int | None = None
    retry_limit: int = 0
    on_error: str = ""
    capture_on_failure: bool = True


class WorkflowService:
    def __init__(self, db_runtime: DatabaseRuntime) -> None:
        self.db_runtime = db_runtime

    def list_workflows(self) -> list[Workflow]:
        with self.db_runtime.session_factory() as session:
            return list(session.scalars(select(Workflow).order_by(Workflow.name.asc())))

    def create_workflow(self, payload: WorkflowPayload) -> Workflow:
        with self.db_runtime.session_factory() as session:
            existing = session.scalar(select(Workflow).where(Workflow.name == payload.name.strip()))
            if existing is not None:
                raise ValueError("Workflow name already exists")

            workflow = Workflow(name=payload.name.strip(), description=payload.description.strip() or None)
            session.add(workflow)
            session.flush()

            version = WorkflowVersion(
                workflow_id=workflow.id,
                version_number=1,
                status="active",
                notes=payload.notes.strip() or None,
            )
            session.add(version)
            session.flush()

            workflow.active_version_id = version.id
            session.commit()
            session.refresh(workflow)
            return workflow

    def update_workflow(self, workflow_id: int, payload: WorkflowPayload) -> Workflow:
        with self.db_runtime.session_factory() as session:
            workflow = session.get(Workflow, workflow_id)
            if workflow is None:
                raise ValueError("Workflow not found")

            duplicate = session.scalar(
                select(Workflow).where(Workflow.name == payload.name.strip(), Workflow.id != workflow_id)
            )
            if duplicate is not None:
                raise ValueError("Workflow name already exists")

            next_version = (
                session.scalar(
                    select(func.coalesce(func.max(WorkflowVersion.version_number), 0)).where(
                        WorkflowVersion.workflow_id == workflow_id
                    )
                )
                or 0
            ) + 1

            workflow.name = payload.name.strip()
            workflow.description = payload.description.strip() or None

            version = WorkflowVersion(
                workflow_id=workflow.id,
                version_number=next_version,
                status="active",
                notes=payload.notes.strip() or None,
            )
            session.add(version)
            session.flush()

            workflow.active_version_id = version.id
            session.commit()
            session.refresh(workflow)
            return workflow

    def delete_workflow(self, workflow_id: int) -> None:
        with self.db_runtime.session_factory() as session:
            workflow = session.get(Workflow, workflow_id)
            if workflow is None:
                raise ValueError("Workflow not found")
            session.delete(workflow)
            session.commit()

    def get_active_version_number(self, workflow: Workflow) -> int | None:
        with self.db_runtime.session_factory() as session:
            if workflow.active_version_id is None:
                return None
            version = session.get(WorkflowVersion, workflow.active_version_id)
            return None if version is None else version.version_number

    def get_workflow_steps(self, workflow_id: int) -> list[WorkflowStep]:
        with self.db_runtime.session_factory() as session:
            workflow = session.get(Workflow, workflow_id)
            if workflow is None or workflow.active_version_id is None:
                return []
            version = session.get(WorkflowVersion, workflow.active_version_id)
            return [] if version is None else list(version.steps)

    def get_workflow_step(self, step_id: int) -> WorkflowStep | None:
        with self.db_runtime.session_factory() as session:
            return session.get(WorkflowStep, step_id)

    def add_step_to_active_version(self, workflow_id: int, payload: WorkflowStepPayload) -> WorkflowStep:
        step_key = payload.step_key.strip()
        step_type = payload.step_type.strip()
        if not step_key:
            raise ValueError("Step key is required")
        if not step_type:
            raise ValueError("Step type is required")
        if payload.retry_limit < 0:
            raise ValueError("Retry limit must be zero or greater")
        if payload.timeout_seconds is not None and payload.timeout_seconds <= 0:
            raise ValueError("Timeout must be greater than zero")

        with self.db_runtime.session_factory() as session:
            workflow = session.get(Workflow, workflow_id)
            if workflow is None or workflow.active_version_id is None:
                raise ValueError("Active workflow version not found")

            version = session.get(WorkflowVersion, workflow.active_version_id)
            if version is None:
                raise ValueError("Active workflow version not found")

            max_position = session.scalar(
                select(func.coalesce(func.max(WorkflowStep.position), 0)).where(
                    WorkflowStep.workflow_version_id == version.id
                )
            )
            next_position = int(max_position or 0) + 1

            existing_key = session.scalar(
                select(WorkflowStep).where(
                    WorkflowStep.workflow_version_id == version.id,
                    WorkflowStep.step_key == step_key,
                )
            )
            if existing_key is not None:
                raise ValueError("Step key already exists in the active version")

            step = WorkflowStep(
                workflow_version_id=version.id,
                step_key=step_key,
                position=next_position,
                step_type=step_type,
                params_json=payload.params_json.strip() or None,
                timeout_seconds=payload.timeout_seconds,
                retry_limit=payload.retry_limit,
                on_error=payload.on_error.strip() or None,
                capture_on_failure=1 if payload.capture_on_failure else 0,
            )
            session.add(step)
            session.commit()
            session.refresh(step)
            return step

    def update_step(self, workflow_id: int, step_id: int, payload: WorkflowStepPayload) -> WorkflowStep:
        step_key = payload.step_key.strip()
        step_type = payload.step_type.strip()
        if not step_key:
            raise ValueError("Step key is required")
        if not step_type:
            raise ValueError("Step type is required")
        if payload.retry_limit < 0:
            raise ValueError("Retry limit must be zero or greater")
        if payload.timeout_seconds is not None and payload.timeout_seconds <= 0:
            raise ValueError("Timeout must be greater than zero")

        with self.db_runtime.session_factory() as session:
            workflow = session.get(Workflow, workflow_id)
            if workflow is None or workflow.active_version_id is None:
                raise ValueError("Active workflow version not found")

            step = session.get(WorkflowStep, step_id)
            if step is None or step.workflow_version_id != workflow.active_version_id:
                raise ValueError("Workflow step not found in the active version")

            existing_key = session.scalar(
                select(WorkflowStep).where(
                    WorkflowStep.workflow_version_id == workflow.active_version_id,
                    WorkflowStep.step_key == step_key,
                    WorkflowStep.id != step_id,
                )
            )
            if existing_key is not None:
                raise ValueError("Step key already exists in the active version")

            step.step_key = step_key
            step.step_type = step_type
            step.params_json = payload.params_json.strip() or None
            step.timeout_seconds = payload.timeout_seconds
            step.retry_limit = payload.retry_limit
            step.on_error = payload.on_error.strip() or None
            step.capture_on_failure = 1 if payload.capture_on_failure else 0
            session.commit()
            session.refresh(step)
            return step

    def delete_step(self, workflow_id: int, step_id: int) -> None:
        with self.db_runtime.session_factory() as session:
            workflow = session.get(Workflow, workflow_id)
            if workflow is None or workflow.active_version_id is None:
                raise ValueError("Active workflow version not found")

            step = session.get(WorkflowStep, step_id)
            if step is None or step.workflow_version_id != workflow.active_version_id:
                raise ValueError("Workflow step not found in the active version")

            deleted_position = step.position
            session.delete(step)
            remaining_steps = list(
                session.scalars(
                    select(WorkflowStep)
                    .where(
                        WorkflowStep.workflow_version_id == workflow.active_version_id,
                        WorkflowStep.position > deleted_position,
                    )
                    .order_by(WorkflowStep.position.asc())
                )
            )
            for remaining_step in remaining_steps:
                remaining_step.position -= 1
            session.commit()

    def move_step(self, workflow_id: int, step_id: int, direction: str) -> WorkflowStep:
        normalized_direction = direction.strip().lower()
        if normalized_direction not in {"up", "down"}:
            raise ValueError("direction must be 'up' or 'down'")

        with self.db_runtime.session_factory() as session:
            workflow = session.get(Workflow, workflow_id)
            if workflow is None or workflow.active_version_id is None:
                raise ValueError("Active workflow version not found")

            step = session.get(WorkflowStep, step_id)
            if step is None or step.workflow_version_id != workflow.active_version_id:
                raise ValueError("Workflow step not found in the active version")

            target_position = step.position - 1 if normalized_direction == "up" else step.position + 1
            if target_position <= 0:
                raise ValueError("Step is already at the top")

            neighbor = session.scalar(
                select(WorkflowStep).where(
                    WorkflowStep.workflow_version_id == workflow.active_version_id,
                    WorkflowStep.position == target_position,
                )
            )
            if neighbor is None:
                raise ValueError("Step is already at the end")

            original_position = step.position
            neighbor.position = 0
            session.flush()
            step.position = target_position
            session.flush()
            neighbor.position = original_position
            session.commit()
            session.refresh(step)
            return step

    def export_workflow(self, workflow_id: int, target_path: str | Path) -> Path:
        with self.db_runtime.session_factory() as session:
            workflow = session.get(Workflow, workflow_id)
            if workflow is None or workflow.active_version_id is None:
                raise ValueError("Workflow not found")
            version = session.get(WorkflowVersion, workflow.active_version_id)
            if version is None:
                raise ValueError("Active workflow version not found")

            payload = {
                "workflow": {
                    "name": workflow.name,
                    "description": workflow.description or "",
                    "notes": version.notes or "",
                },
                "active_version": {
                    "version_number": version.version_number,
                    "status": version.status,
                },
                "steps": [
                    {
                        "step_key": step.step_key,
                        "position": step.position,
                        "step_type": step.step_type,
                        "params_json": step.params_json or "",
                        "timeout_seconds": step.timeout_seconds,
                        "retry_limit": step.retry_limit,
                        "on_error": step.on_error or "",
                        "capture_on_failure": bool(step.capture_on_failure),
                    }
                    for step in version.steps
                ],
            }

        output_path = Path(target_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return output_path

    def import_workflow(self, source_path: str | Path) -> Workflow:
        payload = json.loads(Path(source_path).read_text(encoding="utf-8"))
        workflow_payload = payload.get("workflow") or {}
        steps_payload = payload.get("steps") or []

        name = str(workflow_payload.get("name") or "").strip()
        if not name:
            raise ValueError("Imported workflow is missing a name")

        imported_name = name
        existing_names = {workflow.name for workflow in self.list_workflows()}
        suffix = 1
        while imported_name in existing_names:
            suffix += 1
            imported_name = f"{name} (Imported {suffix})"

        workflow = self.create_workflow(
            WorkflowPayload(
                name=imported_name,
                description=str(workflow_payload.get("description") or ""),
                notes=str(workflow_payload.get("notes") or ""),
            )
        )

        sorted_steps = sorted(steps_payload, key=lambda item: int(item.get("position") or 0))
        for step_payload in sorted_steps:
            self.add_step_to_active_version(
                workflow.id,
                WorkflowStepPayload(
                    step_key=str(step_payload.get("step_key") or "").strip(),
                    step_type=str(step_payload.get("step_type") or "").strip(),
                    params_json=str(step_payload.get("params_json") or ""),
                    timeout_seconds=step_payload.get("timeout_seconds"),
                    retry_limit=int(step_payload.get("retry_limit") or 0),
                    on_error=str(step_payload.get("on_error") or ""),
                    capture_on_failure=bool(step_payload.get("capture_on_failure", True)),
                ),
            )
        return workflow

    def duplicate_workflow(self, workflow_id: int) -> Workflow:
        with self.db_runtime.session_factory() as session:
            workflow = session.get(Workflow, workflow_id)
            if workflow is None or workflow.active_version_id is None:
                raise ValueError("Workflow not found")
            version = session.get(WorkflowVersion, workflow.active_version_id)
            if version is None:
                raise ValueError("Active workflow version not found")
            source_name = workflow.name
            source_description = workflow.description or ""
            source_notes = version.notes or ""
            source_steps = [
                WorkflowStepPayload(
                    step_key=step.step_key,
                    step_type=step.step_type,
                    params_json=step.params_json or "",
                    timeout_seconds=step.timeout_seconds,
                    retry_limit=step.retry_limit,
                    on_error=step.on_error or "",
                    capture_on_failure=bool(step.capture_on_failure),
                )
                for step in version.steps
            ]

        duplicate_name = f"{source_name} Copy"
        existing_names = {workflow.name for workflow in self.list_workflows()}
        suffix = 2
        while duplicate_name in existing_names:
            duplicate_name = f"{source_name} Copy {suffix}"
            suffix += 1

        duplicated = self.create_workflow(
            WorkflowPayload(
                name=duplicate_name,
                description=source_description,
                notes=source_notes,
            )
        )
        for step_payload in source_steps:
            self.add_step_to_active_version(duplicated.id, step_payload)
        return duplicated
