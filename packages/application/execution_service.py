"""Application service for creating and running workflow executions."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from application.config import AppConfig
from storage.db import DatabaseRuntime
from storage.models import (
    Artifact,
    Device,
    ExecutionControl,
    ExecutionLog,
    ExecutionStepRun,
    Workflow,
    WorkflowExecution,
    WorkflowStep,
    WorkflowVersion,
)


@dataclass(frozen=True)
class ExecutionLogItem:
    log_id: int
    level: str
    message: str
    created_at: datetime | None
    step_run_id: int | None
    error_code: str | None = None
    error_category: str | None = None


@dataclass(frozen=True)
class ExecutionStepRunItem:
    step_run_id: int
    step_index: int
    step_key: str | None
    step_type: str
    status: str
    retry_count: int
    started_at: datetime | None
    finished_at: datetime | None
    duration_ms: int | None
    error_message: str | None
    error_code: str | None = None
    error_category: str | None = None


@dataclass(frozen=True)
class ArtifactItem:
    artifact_id: int
    execution_id: int
    step_run_id: int | None
    artifact_type: str
    file_path: str
    mime_type: str | None
    description: str | None
    created_at: datetime | None


@dataclass(frozen=True)
class ExecutionCreateResult:
    execution: WorkflowExecution
    step_count: int


@dataclass(frozen=True)
class ExecutionRunResult:
    execution_id: int
    status: str
    completed_steps: int
    total_steps: int
    error_message: str | None = None
    error_code: str | None = None
    error_category: str | None = None


@dataclass(frozen=True)
class ExecutionProgressEvent:
    execution_id: int
    status: str
    message: str
    completed_steps: int
    total_steps: int
    current_step_index: int = 0
    step_run_id: int | None = None
    step_key: str | None = None
    step_type: str | None = None
    error_message: str | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class StructuredExecutionError:
    code: str
    category: str
    message: str
    retryable: bool
    details: dict[str, Any]


@dataclass(frozen=True)
class ExecutionListItem:
    execution_id: int
    status: str
    workflow_name: str
    workflow_version_number: int | None
    device_serial: str | None
    trigger_source: str
    current_step_index: int
    step_count: int
    created_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    error_message: str | None
    error_code: str | None = None
    error_category: str | None = None


class ExecutionService:
    def __init__(self, config: AppConfig, db_runtime: DatabaseRuntime) -> None:
        self.config = config
        self.db_runtime = db_runtime
        self._u2_module = None

    def cancel_execution(self, execution_id: int) -> ExecutionListItem:
        with self.db_runtime.session_factory() as session:
            execution = session.get(WorkflowExecution, execution_id)
            if execution is None:
                raise ValueError("Execution not found")
            if execution.status in {"succeeded", "failed", "cancelled", "timed_out"}:
                raise ValueError(f"Execution is already finished: {execution.status}")

            control = self._get_or_create_control(session, execution.id)
            control.cancel_requested = 1
            control.cancel_requested_at = datetime.utcnow()

            if execution.status == "created":
                finished_at = datetime.utcnow()
                execution.status = "cancelled"
                execution.finished_at = finished_at
                execution.error_message = "Cancelled by operator before start."
                for step_run in execution.step_runs:
                    if step_run.status == "pending":
                        step_run.status = "cancelled"
                        step_run.finished_at = finished_at
                if execution.device is not None:
                    execution.device.current_execution_id = None
                    if execution.device.status == "busy":
                        execution.device.status = "idle"
                self._append_log(
                    session,
                    execution_id=execution.id,
                    level="WARNING",
                    message="Execution cancelled before start by operator.",
                )
            else:
                execution.status = "cancel_requested"
                self._append_log(
                    session,
                    execution_id=execution.id,
                    level="WARNING",
                    message="Cancellation requested by operator. The runner will stop after the current step.",
                )
            session.commit()

        refreshed = self.get_execution(execution_id)
        if refreshed is None:
            raise ValueError("Execution not found after cancellation")
        return refreshed

    def list_executions(self, *, limit: int = 200) -> list[ExecutionListItem]:
        with self.db_runtime.session_factory() as session:
            stmt = (
                select(WorkflowExecution)
                .options(
                    selectinload(WorkflowExecution.workflow),
                    selectinload(WorkflowExecution.workflow_version),
                    selectinload(WorkflowExecution.device),
                    selectinload(WorkflowExecution.step_runs),
                )
                .order_by(WorkflowExecution.created_at.desc(), WorkflowExecution.id.desc())
                .limit(limit)
            )
            executions = list(session.scalars(stmt))

            return [
                ExecutionListItem(
                    execution_id=execution.id,
                    status=execution.status,
                    workflow_name=(
                        execution.workflow.name
                        if execution.workflow is not None
                        else f"Workflow #{execution.workflow_id}"
                    ),
                    workflow_version_number=(
                        execution.workflow_version.version_number if execution.workflow_version is not None else None
                    ),
                    device_serial=execution.device.serial if execution.device is not None else None,
                    trigger_source=execution.trigger_source,
                    current_step_index=execution.current_step_index,
                    step_count=len(execution.step_runs),
                    created_at=execution.created_at,
                    started_at=execution.started_at,
                    finished_at=execution.finished_at,
                    error_message=execution.error_message,
                    error_code=self._execution_error_summary(execution).get("error_code"),
                    error_category=self._execution_error_summary(execution).get("error_category"),
                )
                for execution in executions
            ]

    def list_execution_logs(self, execution_id: int, *, limit: int = 300) -> list[ExecutionLogItem]:
        with self.db_runtime.session_factory() as session:
            stmt = (
                select(ExecutionLog)
                .where(ExecutionLog.execution_id == execution_id)
                .order_by(ExecutionLog.created_at.asc(), ExecutionLog.id.asc())
                .limit(limit)
            )
            logs = list(session.scalars(stmt))
            return [
                ExecutionLogItem(
                    log_id=log.id,
                    level=log.level,
                    message=log.message,
                    created_at=log.created_at,
                    step_run_id=log.step_run_id,
                    error_code=self._decode_log_error(log).get("error_code"),
                    error_category=self._decode_log_error(log).get("error_category"),
                )
                for log in logs
            ]

    def list_execution_step_runs(self, execution_id: int, *, limit: int = 500) -> list[ExecutionStepRunItem]:
        with self.db_runtime.session_factory() as session:
            stmt = (
                select(ExecutionStepRun)
                .where(ExecutionStepRun.execution_id == execution_id)
                .order_by(ExecutionStepRun.step_index.asc(), ExecutionStepRun.id.asc())
                .limit(limit)
            )
            runs = list(session.scalars(stmt))
            return [
                ExecutionStepRunItem(
                    step_run_id=run.id,
                    step_index=run.step_index,
                    step_key=run.step_key,
                    step_type=run.step_type,
                    status=run.status,
                    retry_count=run.retry_count,
                    started_at=run.started_at,
                    finished_at=run.finished_at,
                    duration_ms=run.duration_ms,
                    error_message=run.error_message,
                    error_code=self._decode_step_run_error(run).get("error_code"),
                    error_category=self._decode_step_run_error(run).get("error_category"),
                )
                for run in runs
            ]

    def get_execution(self, execution_id: int) -> ExecutionListItem | None:
        with self.db_runtime.session_factory() as session:
            stmt = (
                select(WorkflowExecution)
                .options(
                    selectinload(WorkflowExecution.workflow),
                    selectinload(WorkflowExecution.workflow_version),
                    selectinload(WorkflowExecution.device),
                    selectinload(WorkflowExecution.step_runs),
                )
                .where(WorkflowExecution.id == execution_id)
            )
            execution = session.scalar(stmt)
            if execution is None:
                return None
            return ExecutionListItem(
                execution_id=execution.id,
                status=execution.status,
                workflow_name=execution.workflow.name if execution.workflow is not None else f"Workflow #{execution.workflow_id}",
                workflow_version_number=(execution.workflow_version.version_number if execution.workflow_version is not None else None),
                device_serial=execution.device.serial if execution.device is not None else None,
                trigger_source=execution.trigger_source,
                current_step_index=execution.current_step_index,
                step_count=len(execution.step_runs),
                created_at=execution.created_at,
                started_at=execution.started_at,
                finished_at=execution.finished_at,
                error_message=execution.error_message,
                error_code=self._execution_error_summary(execution).get("error_code"),
                error_category=self._execution_error_summary(execution).get("error_category"),
            )

    def list_execution_artifacts(self, execution_id: int, *, limit: int = 200) -> list[ArtifactItem]:
        with self.db_runtime.session_factory() as session:
            stmt = (
                select(Artifact)
                .where(Artifact.execution_id == execution_id)
                .order_by(Artifact.created_at.asc(), Artifact.id.asc())
                .limit(limit)
            )
            artifacts = list(session.scalars(stmt))
            return [
                ArtifactItem(
                    artifact_id=artifact.id,
                    execution_id=artifact.execution_id,
                    step_run_id=artifact.step_run_id,
                    artifact_type=artifact.artifact_type,
                    file_path=artifact.file_path,
                    mime_type=artifact.mime_type,
                    description=artifact.description,
                    created_at=artifact.created_at,
                )
                for artifact in artifacts
            ]

    def rerun_execution(
        self,
        execution_id: int,
        *,
        progress_callback: Callable[[ExecutionProgressEvent], None] | None = None,
    ) -> ExecutionRunResult:
        with self.db_runtime.session_factory() as session:
            execution = session.get(WorkflowExecution, execution_id)
            if execution is None:
                raise ValueError("Execution not found")
            if execution.device_id is None:
                raise ValueError("Execution has no device assigned")
            new_execution = self.create_execution(workflow_id=execution.workflow_id, device_id=execution.device_id)
        return self.run_execution(new_execution.execution.id, progress_callback=progress_callback)

    def retry_failed_execution(
        self,
        execution_id: int,
        *,
        progress_callback: Callable[[ExecutionProgressEvent], None] | None = None,
    ) -> ExecutionRunResult:
        execution = self.get_execution(execution_id)
        if execution is None:
            raise ValueError("Execution not found")
        if execution.status not in {"failed", "cancelled", "timed_out", "orphaned"}:
            raise ValueError(f"Retry is only available for failed/cancelled executions, got: {execution.status}")
        return self.rerun_execution(execution_id, progress_callback=progress_callback)

    def recover_stale_executions(self, *, stale_after_seconds: float = 90.0) -> list[int]:
        cutoff = datetime.utcnow() - timedelta(seconds=max(1.0, stale_after_seconds))
        recovered_ids: list[int] = []
        with self.db_runtime.session_factory() as session:
            stmt = (
                select(WorkflowExecution)
                .options(
                    selectinload(WorkflowExecution.device),
                    selectinload(WorkflowExecution.control),
                    selectinload(WorkflowExecution.step_runs),
                )
                .where(
                    WorkflowExecution.status.in_(["running", "cancel_requested"]),
                    WorkflowExecution.updated_at <= cutoff,
                )
            )
            executions = list(session.scalars(stmt))
            for execution in executions:
                orphaned_at = datetime.utcnow()
                execution.status = "orphaned"
                execution.finished_at = orphaned_at
                execution.error_message = "Execution became stale and was marked orphaned for recovery."
                if execution.device is not None:
                    execution.device.current_execution_id = None
                    if execution.device.status == "busy":
                        execution.device.status = "idle"
                for step_run in execution.step_runs:
                    if step_run.status == "running":
                        step_run.status = "orphaned"
                        step_run.finished_at = orphaned_at
                        step_run.error_message = "Runner stopped unexpectedly; step marked orphaned."
                        step_run.output_json = json.dumps(
                            {
                                "error": {
                                    "code": "RUNNER_STALE",
                                    "category": "recovery",
                                    "retryable": True,
                                }
                            },
                            ensure_ascii=False,
                        )
                self._append_log(
                    session,
                    execution_id=execution.id,
                    level="WARNING",
                    message="Execution was marked orphaned after exceeding the stale runner timeout.",
                    context={"error_code": "RUNNER_STALE", "recoverable": True},
                )
                recovered_ids.append(execution.id)
            session.commit()
        return recovered_ids

    def resume_execution(
        self,
        execution_id: int,
        *,
        progress_callback: Callable[[ExecutionProgressEvent], None] | None = None,
    ) -> ExecutionRunResult:
        with self.db_runtime.session_factory() as session:
            stmt = (
                select(WorkflowExecution)
                .options(
                    selectinload(WorkflowExecution.device),
                    selectinload(WorkflowExecution.control),
                    selectinload(WorkflowExecution.step_runs).selectinload(ExecutionStepRun.workflow_step),
                )
                .where(WorkflowExecution.id == execution_id)
            )
            execution = session.scalar(stmt)
            if execution is None:
                raise ValueError("Execution not found")
            if execution.status not in {"failed", "timed_out", "orphaned", "cancel_requested"}:
                raise ValueError(f"Execution is not resumable from status: {execution.status}")
            if execution.device is None:
                raise ValueError("Execution has no device assigned")
            self._prepare_execution_for_resume(session, execution, reason="Execution resumed from the last completed checkpoint.")
            session.commit()
        return self.run_execution(execution_id, progress_callback=progress_callback)

    def export_execution_report(self, execution_id: int) -> Path:
        execution = self.get_execution(execution_id)
        if execution is None:
            raise ValueError("Execution not found")

        step_runs = self.list_execution_step_runs(execution_id)
        logs = self.list_execution_logs(execution_id)
        artifacts = self.list_execution_artifacts(execution_id)

        report_dir = self.config.artifact_dir / f"execution_{execution_id}"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / f"execution-report-{execution_id}.md"

        lines: list[str] = [
            f"# Execution Report #{execution.execution_id}",
            "",
            "## Summary",
            f"- Status: `{execution.status}`",
            f"- Workflow: `{execution.workflow_name}`",
            f"- Version: `{execution.workflow_version_number or '-'}`",
            f"- Device: `{execution.device_serial or '-'}`",
            f"- Trigger: `{execution.trigger_source}`",
            f"- Progress: `{execution.current_step_index}/{execution.step_count}`",
            f"- Created: `{self._format_report_datetime(execution.created_at)}`",
            f"- Started: `{self._format_report_datetime(execution.started_at)}`",
            f"- Finished: `{self._format_report_datetime(execution.finished_at)}`",
            f"- Error: `{execution.error_message or '-'}`",
            "",
            "## Step Runs",
        ]

        if step_runs:
            for step_run in step_runs:
                lines.extend(
                    [
                        f"- Step {step_run.step_index}: `{step_run.step_key or '-'}` / `{step_run.step_type}`",
                        f"  - Status: `{step_run.status}`",
                        f"  - Retry: `{step_run.retry_count}`",
                        f"  - Started: `{self._format_report_datetime(step_run.started_at)}`",
                        f"  - Finished: `{self._format_report_datetime(step_run.finished_at)}`",
                        f"  - Duration ms: `{step_run.duration_ms if step_run.duration_ms is not None else '-'}`",
                        f"  - Error: `{step_run.error_message or '-'}`",
                    ]
                )
        else:
            lines.append("- No step runs recorded.")

        lines.extend(["", "## Logs"])
        if logs:
            for log in logs:
                step_ref = f" step_run={log.step_run_id}" if log.step_run_id is not None else ""
                lines.append(
                    f"- `{self._format_report_datetime(log.created_at)}` `{log.level}`{step_ref}: {log.message}"
                )
        else:
            lines.append("- No logs recorded.")

        lines.extend(["", "## Artifacts"])
        if artifacts:
            for artifact in artifacts:
                lines.extend(
                    [
                        f"- Artifact #{artifact.artifact_id}: `{artifact.artifact_type}`",
                        f"  - File: `{artifact.file_path}`",
                        f"  - MIME: `{artifact.mime_type or '-'}`",
                        f"  - Step run: `{artifact.step_run_id if artifact.step_run_id is not None else '-'}`",
                        f"  - Description: `{artifact.description or '-'}`",
                        f"  - Created: `{self._format_report_datetime(artifact.created_at)}`",
                    ]
                )
        else:
            lines.append("- No artifacts recorded.")

        report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return report_path

    def export_failure_diagnostics(self, execution_id: int) -> Path:
        execution = self.get_execution(execution_id)
        if execution is None:
            raise ValueError("Execution not found")

        step_runs = self.list_execution_step_runs(execution_id)
        logs = self.list_execution_logs(execution_id)
        artifacts = self.list_execution_artifacts(execution_id)

        diagnostics = {
            "execution": {
                "execution_id": execution.execution_id,
                "status": execution.status,
                "workflow": execution.workflow_name,
                "workflow_version": execution.workflow_version_number,
                "device": execution.device_serial,
                "trigger": execution.trigger_source,
                "progress": {
                    "current_step_index": execution.current_step_index,
                    "step_count": execution.step_count,
                },
                "timestamps": {
                    "created_at": self._format_report_datetime(execution.created_at),
                    "started_at": self._format_report_datetime(execution.started_at),
                    "finished_at": self._format_report_datetime(execution.finished_at),
                },
                "error": {
                    "message": execution.error_message,
                    "code": execution.error_code,
                    "category": execution.error_category,
                },
            },
            "failed_step_runs": [
                {
                    "step_index": step_run.step_index,
                    "step_key": step_run.step_key,
                    "step_type": step_run.step_type,
                    "status": step_run.status,
                    "retry_count": step_run.retry_count,
                    "duration_ms": step_run.duration_ms,
                    "started_at": self._format_report_datetime(step_run.started_at),
                    "finished_at": self._format_report_datetime(step_run.finished_at),
                    "error_message": step_run.error_message,
                    "error_code": step_run.error_code,
                    "error_category": step_run.error_category,
                }
                for step_run in step_runs
                if step_run.status in {"failed", "timed_out", "cancelled", "orphaned"}
                or step_run.error_code
                or step_run.error_category
            ],
            "error_logs": [
                {
                    "created_at": self._format_report_datetime(log.created_at),
                    "level": log.level,
                    "step_run_id": log.step_run_id,
                    "message": log.message,
                    "error_code": log.error_code,
                    "error_category": log.error_category,
                }
                for log in logs
                if log.level in {"ERROR", "WARNING"} or log.error_code or log.error_category
            ],
            "artifacts": [
                {
                    "artifact_id": artifact.artifact_id,
                    "artifact_type": artifact.artifact_type,
                    "file_path": artifact.file_path,
                    "mime_type": artifact.mime_type,
                    "step_run_id": artifact.step_run_id,
                    "description": artifact.description,
                    "created_at": self._format_report_datetime(artifact.created_at),
                }
                for artifact in artifacts
            ],
        }

        report_dir = self.config.artifact_dir / f"execution_{execution_id}"
        report_dir.mkdir(parents=True, exist_ok=True)
        diagnostics_path = report_dir / f"failure-diagnostics-{execution_id}.json"
        diagnostics_path.write_text(json.dumps(diagnostics, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return diagnostics_path

    def create_execution(self, *, workflow_id: int, device_id: int) -> ExecutionCreateResult:
        with self.db_runtime.session_factory() as session:
            workflow = session.get(Workflow, workflow_id)
            if workflow is None:
                raise ValueError("Workflow not found")
            if workflow.active_version_id is None:
                raise ValueError("Workflow has no active version")

            version = session.get(WorkflowVersion, workflow.active_version_id)
            if version is None:
                raise ValueError("Workflow active version not found")
            if not version.steps:
                raise ValueError("Workflow has no steps in the active version")

            device = session.get(Device, device_id)
            if device is None:
                raise ValueError("Device not found")
            if device.status in {"offline", "disabled", "error"}:
                raise ValueError(f"Device is not available: {device.status}")

            snapshot_steps = [
                {
                    "position": step.position,
                    "step_key": step.step_key,
                    "step_type": step.step_type,
                    "params_json": step.params_json,
                    "timeout_seconds": step.timeout_seconds,
                    "retry_limit": step.retry_limit,
                    "on_error": step.on_error,
                    "capture_on_failure": bool(step.capture_on_failure),
                }
                for step in version.steps
            ]

            execution = WorkflowExecution(
                workflow_id=workflow.id,
                workflow_version_id=version.id,
                device_id=device.id,
                status="created",
                current_step_index=0,
                trigger_source="manual",
                workflow_snapshot_json=json.dumps(snapshot_steps, ensure_ascii=False),
            )
            session.add(execution)
            session.flush()
            session.add(ExecutionControl(execution_id=execution.id, cancel_requested=0))

            for step in version.steps:
                session.add(
                    ExecutionStepRun(
                        execution_id=execution.id,
                        workflow_step_id=step.id,
                        step_index=step.position,
                        step_key=step.step_key,
                        step_type=step.step_type,
                        status="pending",
                    )
                )

            self._append_log(
                session,
                execution_id=execution.id,
                level="INFO",
                message=f"Execution created for workflow '{workflow.name}' on device '{device.serial}'",
                context={
                    "workflow_id": workflow.id,
                    "workflow_version_id": version.id,
                    "device_id": device.id,
                    "device_serial": device.serial,
                },
            )

            session.commit()
            session.refresh(execution)
            return ExecutionCreateResult(execution=execution, step_count=len(version.steps))

    def create_step_execution(self, *, workflow_id: int, workflow_step_id: int, device_id: int) -> ExecutionCreateResult:
        with self.db_runtime.session_factory() as session:
            workflow = session.get(Workflow, workflow_id)
            if workflow is None:
                raise ValueError("Workflow not found")
            if workflow.active_version_id is None:
                raise ValueError("Workflow has no active version")

            version = session.get(WorkflowVersion, workflow.active_version_id)
            if version is None:
                raise ValueError("Workflow active version not found")

            step = session.get(WorkflowStep, workflow_step_id)
            if step is None or step.workflow_version_id != version.id:
                raise ValueError("Selected step was not found in the active workflow version")

            device = session.get(Device, device_id)
            if device is None:
                raise ValueError("Device not found")
            if device.status in {"offline", "disabled", "error"}:
                raise ValueError(f"Device is not available: {device.status}")

            snapshot_step = {
                "position": 1,
                "original_position": step.position,
                "step_key": step.step_key,
                "step_type": step.step_type,
                "params_json": step.params_json,
                "timeout_seconds": step.timeout_seconds,
                "retry_limit": step.retry_limit,
                "on_error": step.on_error,
                "capture_on_failure": bool(step.capture_on_failure),
            }

            execution = WorkflowExecution(
                workflow_id=workflow.id,
                workflow_version_id=version.id,
                device_id=device.id,
                status="created",
                current_step_index=0,
                trigger_source="manual_step",
                workflow_snapshot_json=json.dumps([snapshot_step], ensure_ascii=False),
            )
            session.add(execution)
            session.flush()
            session.add(ExecutionControl(execution_id=execution.id, cancel_requested=0))

            session.add(
                ExecutionStepRun(
                    execution_id=execution.id,
                    workflow_step_id=step.id,
                    step_index=1,
                    step_key=step.step_key,
                    step_type=step.step_type,
                    status="pending",
                )
            )

            self._append_log(
                session,
                execution_id=execution.id,
                level="INFO",
                message=f"Single-step execution created for workflow '{workflow.name}' step '{step.step_key}' on device '{device.serial}'",
                context={
                    "workflow_id": workflow.id,
                    "workflow_version_id": version.id,
                    "workflow_step_id": step.id,
                    "device_id": device.id,
                    "device_serial": device.serial,
                },
            )

            session.commit()
            session.refresh(execution)
            return ExecutionCreateResult(execution=execution, step_count=1)

    def run_execution(
        self,
        execution_id: int,
        *,
        progress_callback: Callable[[ExecutionProgressEvent], None] | None = None,
    ) -> ExecutionRunResult:
        with self.db_runtime.session_factory() as session:
            stmt = (
                select(WorkflowExecution)
                .options(
                    selectinload(WorkflowExecution.workflow),
                    selectinload(WorkflowExecution.device),
                    selectinload(WorkflowExecution.control),
                    selectinload(WorkflowExecution.step_runs).selectinload(ExecutionStepRun.workflow_step),
                )
                .where(WorkflowExecution.id == execution_id)
            )
            execution = session.scalar(stmt)
            if execution is None:
                raise ValueError("Execution not found")
            if execution.device is None:
                raise ValueError("Execution has no device assigned")
            if execution.status not in {"created", "failed", "timed_out", "orphaned", "cancel_requested"}:
                raise ValueError(f"Execution is not runnable from status: {execution.status}")
            if not execution.step_runs:
                raise ValueError("Execution has no step runs")

            device = execution.device
            control = execution.control or self._get_or_create_control(session, execution.id)
            if execution.status in {"failed", "timed_out", "orphaned", "cancel_requested"}:
                self._prepare_execution_for_resume(
                    session,
                    execution,
                    reason=f"Execution resumed from status '{execution.status}'.",
                )
            self._ensure_device_ready(session, execution.id, device.serial, wait_timeout=8.0)
            if control.cancel_requested:
                return self._mark_execution_cancelled(
                    session,
                    execution=execution,
                    device=device,
                    completed_steps=self._progress_count(execution.step_runs),
                    total_steps=len(execution.step_runs),
                    message="Execution cancelled before runner start.",
                    progress_callback=progress_callback,
                )
            execution.status = "running"
            execution.started_at = datetime.utcnow()
            execution.finished_at = None
            execution.error_message = None
            execution.current_step_index = self._progress_count(execution.step_runs)
            control.cancel_requested = 0
            device.current_execution_id = execution.id
            device.status = "busy"
            self._append_log(session, execution_id=execution.id, level="INFO", message="Execution runner started.")
            session.commit()
            self._emit_progress(
                progress_callback,
                execution_id=execution.id,
                status="running",
                message="Execution runner started.",
                completed_steps=self._progress_count(execution.step_runs),
                total_steps=len(execution.step_runs),
                current_step_index=execution.current_step_index,
            )

            completed_steps = self._progress_count(execution.step_runs)
            total_steps = len(execution.step_runs)
            ignored_failures = 0
            ordered_step_runs = list(execution.step_runs)
            step_run_by_key = {
                step.step_key: step
                for step in ordered_step_runs
                if step.step_key
            }
            step_run_by_index = {step.step_index: step for step in ordered_step_runs}
            pointer = 0
            transition_budget = max(total_steps * 10, 50)

            while pointer < len(ordered_step_runs):
                if transition_budget <= 0:
                    execution.status = "failed"
                    execution.finished_at = datetime.utcnow()
                    execution.error_message = "Execution stopped after exceeding the branch/loop safety limit."
                    device.current_execution_id = None
                    device.status = "idle"
                    self._append_log(
                        session,
                        execution_id=execution.id,
                        level="ERROR",
                        message=execution.error_message,
                    )
                    self._mark_unreached_steps_skipped(
                        session,
                        execution=execution,
                        reason="Not reached because the workflow exceeded the loop safety limit.",
                    )
                    completed_steps = self._progress_count(ordered_step_runs)
                    session.commit()
                    self._emit_progress(
                        progress_callback,
                        execution_id=execution.id,
                        status="failed",
                        message=execution.error_message,
                        completed_steps=completed_steps,
                        total_steps=total_steps,
                        current_step_index=execution.current_step_index,
                        error_message=execution.error_message,
                    )
                    return ExecutionRunResult(
                        execution_id=execution.id,
                        status=execution.status,
                        completed_steps=completed_steps,
                        total_steps=total_steps,
                        error_message=execution.error_message,
                    )

                transition_budget -= 1
                step_run = ordered_step_runs[pointer]
                if step_run.status in {"succeeded", "skipped"}:
                    pointer += 1
                    continue
                step_params = self._step_run_params(step_run)
                step_retry_limit = self._step_retry_limit(step_run)
                on_error_policy = self._step_on_error_policy(step_run)
                attempt_index = 0

                session.refresh(control)
                if control.cancel_requested:
                    return self._mark_execution_cancelled(
                        session,
                        execution=execution,
                        device=device,
                        completed_steps=completed_steps,
                        total_steps=total_steps,
                        message="Execution cancelled before starting the next step.",
                        progress_callback=progress_callback,
                    )

                if self._should_skip_step(
                    step_params.get("run_if"),
                    execution=execution,
                    current_step_run=step_run,
                    step_run_by_key=step_run_by_key,
                    step_run_by_index=step_run_by_index,
                    device_serial=device.serial,
                ):
                    self._mark_step_skipped(
                        session,
                        execution=execution,
                        step_run=step_run,
                        reason="Step skipped because run_if evaluated to false.",
                        output_payload={"skipped_by_condition": True},
                    )
                    completed_steps = self._progress_count(ordered_step_runs)
                    self._emit_progress(
                        progress_callback,
                        execution_id=execution.id,
                        status="running",
                        message=f"Skipped step #{step_run.step_index}.",
                        completed_steps=completed_steps,
                        total_steps=total_steps,
                        current_step_index=step_run.step_index,
                        step_run_id=step_run.id,
                        step_key=step_run.step_key,
                        step_type=step_run.step_type,
                    )
                    pointer = self._resolve_next_pointer(
                        step_run=step_run,
                        output_payload={"skipped": True},
                        succeeded=True,
                        skipped=True,
                        current_pointer=pointer,
                        ordered_step_runs=ordered_step_runs,
                        step_run_by_key=step_run_by_key,
                        step_run_by_index=step_run_by_index,
                    )
                    continue

                next_pointer = pointer + 1
                while True:
                    step_started_at = datetime.utcnow()
                    step_run.status = "running"
                    step_run.started_at = step_started_at
                    step_run.finished_at = None
                    step_run.duration_ms = None
                    step_run.error_message = None
                    execution.current_step_index = step_run.step_index
                    self._append_log(
                        session,
                        execution_id=execution.id,
                        level="INFO",
                        message=(
                            f"Starting step #{step_run.step_index}: {step_run.step_key or step_run.step_type}"
                            if attempt_index == 0
                            else f"Retry {attempt_index}/{step_retry_limit} for step #{step_run.step_index}: {step_run.step_key or step_run.step_type}"
                        ),
                        step_run_id=step_run.id,
                    )
                    session.commit()
                    self._emit_progress(
                        progress_callback,
                        execution_id=execution.id,
                        status="running",
                        message=(
                            f"Starting step #{step_run.step_index}: {step_run.step_key or step_run.step_type}"
                            if attempt_index == 0
                            else f"Retrying step #{step_run.step_index} ({attempt_index}/{step_retry_limit})"
                        ),
                        completed_steps=completed_steps,
                        total_steps=total_steps,
                        current_step_index=step_run.step_index,
                        step_run_id=step_run.id,
                        step_key=step_run.step_key,
                        step_type=step_run.step_type,
                    )

                    try:
                        self._ensure_device_ready(session, execution.id, device.serial, wait_timeout=3.0)
                        step_timeout = self._step_timeout_seconds(step_run)
                        started_monotonic = time.monotonic()
                        duration_ms, output_payload = self._execute_step(
                            session,
                            execution=execution,
                            device=device,
                            step_run=step_run,
                        )
                        elapsed_seconds = max(0.0, time.monotonic() - started_monotonic)
                        if step_timeout is not None and elapsed_seconds > step_timeout:
                            raise TimeoutError(
                                f"Step exceeded timeout budget ({elapsed_seconds:.2f}s > {step_timeout:.2f}s)."
                            )
                    except Exception as exc:
                        if str(exc) == "__cancel_requested__":
                            return self._mark_execution_cancelled(
                                session,
                                execution=execution,
                                device=device,
                                completed_steps=completed_steps,
                                total_steps=total_steps,
                                message=f"Execution cancelled during step #{step_run.step_index}.",
                                progress_callback=progress_callback,
                            )

                        error_info = self._classify_step_exception(exc)
                        step_finished_at = datetime.utcnow()
                        step_run.finished_at = step_finished_at
                        step_run.duration_ms = int((step_finished_at - step_started_at).total_seconds() * 1000)
                        step_run.status = "timed_out" if error_info.category == "timeout" else "failed"
                        step_run.error_message = error_info.message
                        step_run.output_json = json.dumps({"error": self._error_payload(error_info)}, ensure_ascii=False)
                        step_run.retry_count = attempt_index
                        session.flush()
                        self._append_log(
                            session,
                            execution_id=execution.id,
                            level="ERROR",
                            message=f"Step #{step_run.step_index} failed on attempt {attempt_index + 1}: {error_info.message}",
                            step_run_id=step_run.id,
                            context={"error": self._error_payload(error_info)},
                        )

                        is_last_attempt = attempt_index >= step_retry_limit or not error_info.retryable
                        if is_last_attempt and self._should_capture_failure(step_run):
                            self._capture_step_failure_artifact(
                                session,
                                execution=execution,
                                device=device,
                                step_run=step_run,
                                error_message=error_info.message,
                            )

                        if not is_last_attempt:
                            attempt_index += 1
                            step_run.retry_count = attempt_index
                            step_run.status = "pending"
                            self._append_log(
                                session,
                                execution_id=execution.id,
                                level="WARNING",
                                message=f"Retrying step #{step_run.step_index} ({attempt_index}/{step_retry_limit}) after failure.",
                                step_run_id=step_run.id,
                            )
                            session.commit()
                            self._emit_progress(
                                progress_callback,
                                execution_id=execution.id,
                                status="running",
                                message=f"Retrying step #{step_run.step_index} after failure.",
                                completed_steps=completed_steps,
                                total_steps=total_steps,
                                current_step_index=step_run.step_index,
                                step_run_id=step_run.id,
                                step_key=step_run.step_key,
                                step_type=step_run.step_type,
                                error_message=error_info.message,
                                error_code=error_info.code,
                            )
                            self._interruptible_sleep(session, execution.id, 0.4)
                            continue

                        if on_error_policy == "continue":
                            ignored_failures += 1
                            self._append_log(
                                session,
                                execution_id=execution.id,
                                level="WARNING",
                                message=f"Step #{step_run.step_index} failed and was ignored due to on_error=continue.",
                                step_run_id=step_run.id,
                            )
                            session.commit()
                            completed_steps = self._progress_count(ordered_step_runs)
                            self._emit_progress(
                                progress_callback,
                                execution_id=execution.id,
                                status="running",
                                message=f"Step #{step_run.step_index} failed and was ignored.",
                                completed_steps=completed_steps,
                                total_steps=total_steps,
                                current_step_index=step_run.step_index,
                                step_run_id=step_run.id,
                                step_key=step_run.step_key,
                                step_type=step_run.step_type,
                                error_message=error_info.message,
                                error_code=error_info.code,
                            )
                            next_pointer = self._resolve_next_pointer(
                                step_run=step_run,
                                output_payload={"failed": True, "error_message": error_info.message, "error_code": error_info.code},
                                succeeded=False,
                                skipped=False,
                                current_pointer=pointer,
                                ordered_step_runs=ordered_step_runs,
                                step_run_by_key=step_run_by_key,
                                step_run_by_index=step_run_by_index,
                            )
                            break

                        execution.status = "timed_out" if error_info.category == "timeout" else "failed"
                        execution.finished_at = step_finished_at
                        execution.error_message = error_info.message
                        device.current_execution_id = None
                        device.status = "idle"
                        self._mark_unreached_steps_skipped(
                            session,
                            execution=execution,
                            reason="Not reached because execution stopped on failure.",
                        )
                        completed_steps = self._progress_count(ordered_step_runs)
                        session.commit()
                        self._emit_progress(
                            progress_callback,
                            execution_id=execution.id,
                            status="failed",
                            message=f"Step #{step_run.step_index} failed.",
                            completed_steps=completed_steps,
                            total_steps=total_steps,
                            current_step_index=step_run.step_index,
                            step_run_id=step_run.id,
                            step_key=step_run.step_key,
                            step_type=step_run.step_type,
                            error_message=execution.error_message,
                            error_code=error_info.code,
                        )
                        return ExecutionRunResult(
                            execution_id=execution.id,
                            status=execution.status,
                            completed_steps=completed_steps,
                            total_steps=total_steps,
                            error_message=execution.error_message,
                            error_code=error_info.code,
                            error_category=error_info.category,
                        )

                    step_finished_at = datetime.utcnow()
                    step_run.finished_at = step_finished_at
                    step_run.duration_ms = duration_ms
                    step_run.output_json = json.dumps(output_payload, ensure_ascii=False) if output_payload else None
                    step_run.status = "succeeded"
                    step_run.retry_count = attempt_index
                    self._append_log(
                        session,
                        execution_id=execution.id,
                        level="INFO",
                        message=f"Completed step #{step_run.step_index} in {duration_ms} ms.",
                        step_run_id=step_run.id,
                        context=output_payload,
                    )
                    session.commit()
                    completed_steps = self._progress_count(ordered_step_runs)
                    self._emit_progress(
                        progress_callback,
                        execution_id=execution.id,
                        status="running",
                        message=f"Completed step #{step_run.step_index}.",
                        completed_steps=completed_steps,
                        total_steps=total_steps,
                        current_step_index=step_run.step_index,
                        step_run_id=step_run.id,
                        step_key=step_run.step_key,
                        step_type=step_run.step_type,
                    )
                    session.refresh(control)
                    if control.cancel_requested:
                        return self._mark_execution_cancelled(
                            session,
                            execution=execution,
                            device=device,
                            completed_steps=completed_steps,
                            total_steps=total_steps,
                            message="Execution cancelled after the current step finished.",
                            progress_callback=progress_callback,
                        )
                    next_pointer = self._resolve_next_pointer(
                        step_run=step_run,
                        output_payload=output_payload,
                        succeeded=True,
                        skipped=False,
                        current_pointer=pointer,
                        ordered_step_runs=ordered_step_runs,
                        step_run_by_key=step_run_by_key,
                        step_run_by_index=step_run_by_index,
                    )
                    break

                pointer = next_pointer

            self._mark_unreached_steps_skipped(
                session,
                execution=execution,
                reason="Not reached due to workflow branching.",
            )
            completed_steps = total_steps
            execution.status = "succeeded_with_errors" if ignored_failures else "succeeded"
            execution.current_step_index = total_steps
            execution.finished_at = datetime.utcnow()
            execution.error_message = (
                f"Completed with {ignored_failures} ignored step failure(s)."
                if ignored_failures
                else None
            )
            device.current_execution_id = None
            device.status = "idle"
            self._append_log(
                session,
                execution_id=execution.id,
                level="INFO" if ignored_failures == 0 else "WARNING",
                message=(
                    "Execution runner completed successfully."
                    if ignored_failures == 0
                    else f"Execution runner completed with {ignored_failures} ignored step failure(s)."
                ),
            )
            session.commit()
            self._emit_progress(
                progress_callback,
                execution_id=execution.id,
                status=execution.status,
                message=(
                    "Execution completed successfully."
                    if ignored_failures == 0
                    else f"Execution completed with {ignored_failures} ignored step failure(s)."
                ),
                completed_steps=completed_steps,
                total_steps=total_steps,
                current_step_index=total_steps,
                error_message=execution.error_message,
            )

            return ExecutionRunResult(
                execution_id=execution.id,
                status=execution.status,
                completed_steps=completed_steps,
                total_steps=total_steps,
                error_message=execution.error_message,
            )

    def run_execution_placeholder(self, execution_id: int) -> ExecutionRunResult:
        return self.run_execution(execution_id)

    def _get_or_create_control(self, session, execution_id: int) -> ExecutionControl:
        control = session.get(ExecutionControl, execution_id)
        if control is None:
            control = ExecutionControl(execution_id=execution_id, cancel_requested=0)
            session.add(control)
            session.flush()
        return control

    def _prepare_execution_for_resume(self, session, execution: WorkflowExecution, *, reason: str) -> None:
        control = execution.control or self._get_or_create_control(session, execution.id)
        control.cancel_requested = 0
        execution.finished_at = None
        execution.error_message = None
        execution.status = "created"
        completed = 0
        for step_run in execution.step_runs:
            if step_run.status in {"succeeded", "skipped"}:
                completed += 1
                continue
            if step_run.status in {"running", "failed", "timed_out", "cancelled", "orphaned"}:
                step_run.status = "pending"
                step_run.started_at = None
                step_run.finished_at = None
                step_run.duration_ms = None
                step_run.error_message = None
                step_run.output_json = None
            elif step_run.status not in {"pending"}:
                step_run.status = "pending"
                step_run.started_at = None
                step_run.finished_at = None
                step_run.duration_ms = None
                step_run.error_message = None
                step_run.output_json = None
        execution.current_step_index = completed
        self._append_log(
            session,
            execution_id=execution.id,
            level="INFO",
            message=reason,
            context={"recovery": True, "completed_steps": completed},
        )
        session.flush()

    def _mark_execution_cancelled(
        self,
        session,
        *,
        execution: WorkflowExecution,
        device: Device,
        completed_steps: int,
        total_steps: int,
        message: str,
        progress_callback: Callable[[ExecutionProgressEvent], None] | None,
    ) -> ExecutionRunResult:
        finished_at = datetime.utcnow()
        execution.status = "cancelled"
        execution.finished_at = finished_at
        execution.error_message = message
        device.current_execution_id = None
        device.status = "idle"
        for step_run in execution.step_runs:
            if step_run.status == "running":
                step_run.status = "cancelled"
                step_run.finished_at = finished_at
                step_run.error_message = message
            if step_run.status == "pending":
                step_run.status = "cancelled"
                step_run.finished_at = finished_at
        self._append_log(session, execution_id=execution.id, level="WARNING", message=message)
        session.commit()
        self._emit_progress(
            progress_callback,
            execution_id=execution.id,
            status="cancelled",
            message=message,
            completed_steps=completed_steps,
            total_steps=total_steps,
            current_step_index=execution.current_step_index,
            error_message=message,
        )
        return ExecutionRunResult(
            execution_id=execution.id,
            status="cancelled",
            completed_steps=completed_steps,
            total_steps=total_steps,
            error_message=message,
        )

    def _mark_step_skipped(
        self,
        session,
        *,
        execution: WorkflowExecution,
        step_run: ExecutionStepRun,
        reason: str,
        output_payload: dict[str, Any] | None = None,
    ) -> None:
        finished_at = datetime.utcnow()
        step_run.status = "skipped"
        step_run.started_at = step_run.started_at or finished_at
        step_run.finished_at = finished_at
        step_run.duration_ms = 0
        step_run.error_message = reason
        step_run.output_json = json.dumps(output_payload, ensure_ascii=False) if output_payload else None
        execution.current_step_index = step_run.step_index
        self._append_log(
            session,
            execution_id=execution.id,
            level="INFO",
            message=f"Skipped step #{step_run.step_index}: {reason}",
            step_run_id=step_run.id,
            context=output_payload,
        )
        session.commit()

    def _mark_unreached_steps_skipped(
        self,
        session,
        *,
        execution: WorkflowExecution,
        reason: str,
    ) -> None:
        changed = False
        for step_run in execution.step_runs:
            if step_run.status == "pending":
                step_run.status = "skipped"
                step_run.finished_at = execution.finished_at or datetime.utcnow()
                step_run.duration_ms = 0
                step_run.error_message = reason
                changed = True
        if changed:
            session.flush()

    def _step_run_params(self, step_run: ExecutionStepRun) -> dict[str, Any]:
        if step_run.workflow_step is None:
            return {}
        return self._parse_step_params(step_run.workflow_step.params_json)

    def _should_skip_step(
        self,
        condition_spec: Any,
        *,
        execution: WorkflowExecution,
        current_step_run: ExecutionStepRun,
        step_run_by_key: dict[str, ExecutionStepRun],
        step_run_by_index: dict[int, ExecutionStepRun],
        device_serial: str,
    ) -> bool:
        if condition_spec is None:
            return False
        return not self._evaluate_condition(
            condition_spec,
            execution=execution,
            current_step_run=current_step_run,
            step_run_by_key=step_run_by_key,
            step_run_by_index=step_run_by_index,
            device_serial=device_serial,
        )

    def _evaluate_condition(
        self,
        condition_spec: Any,
        *,
        execution: WorkflowExecution,
        current_step_run: ExecutionStepRun,
        step_run_by_key: dict[str, ExecutionStepRun],
        step_run_by_index: dict[int, ExecutionStepRun],
        device_serial: str,
    ) -> bool:
        if condition_spec is None:
            return True
        if isinstance(condition_spec, bool):
            return condition_spec
        if isinstance(condition_spec, (int, float)):
            return bool(condition_spec)
        if isinstance(condition_spec, str):
            normalized = condition_spec.strip().lower()
            if normalized in {"true", "always", "yes"}:
                return True
            if normalized in {"false", "never", "no"}:
                return False
            if normalized == "previous_succeeded":
                previous = step_run_by_index.get(current_step_run.step_index - 1)
                return previous is not None and previous.status == "succeeded"
            if normalized == "previous_failed":
                previous = step_run_by_index.get(current_step_run.step_index - 1)
                return previous is not None and previous.status == "failed"
            raise ValueError(f"Unsupported condition string: {condition_spec}")
        if not isinstance(condition_spec, dict):
            raise ValueError("Condition spec must be a boolean, string, or object")

        if "all" in condition_spec:
            return all(
                self._evaluate_condition(
                    item,
                    execution=execution,
                    current_step_run=current_step_run,
                    step_run_by_key=step_run_by_key,
                    step_run_by_index=step_run_by_index,
                    device_serial=device_serial,
                )
                for item in condition_spec.get("all") or []
            )
        if "any" in condition_spec:
            return any(
                self._evaluate_condition(
                    item,
                    execution=execution,
                    current_step_run=current_step_run,
                    step_run_by_key=step_run_by_key,
                    step_run_by_index=step_run_by_index,
                    device_serial=device_serial,
                )
                for item in condition_spec.get("any") or []
            )
        if "not" in condition_spec:
            return not self._evaluate_condition(
                condition_spec.get("not"),
                execution=execution,
                current_step_run=current_step_run,
                step_run_by_key=step_run_by_key,
                step_run_by_index=step_run_by_index,
                device_serial=device_serial,
            )

        checks: list[bool] = []
        target_step = self._resolve_condition_target(
            condition_spec,
            current_step_run=current_step_run,
            step_run_by_key=step_run_by_key,
            step_run_by_index=step_run_by_index,
        )
        if target_step is not None:
            if "status" in condition_spec:
                checks.append(target_step.status == str(condition_spec["status"]).strip().lower())
            if "status_in" in condition_spec:
                expected_statuses = {
                    str(item).strip().lower()
                    for item in (condition_spec.get("status_in") or [])
                }
                checks.append(target_step.status in expected_statuses)
            if "succeeded" in condition_spec:
                checks.append((target_step.status == "succeeded") is bool(condition_spec["succeeded"]))
            if "failed" in condition_spec:
                checks.append((target_step.status == "failed") is bool(condition_spec["failed"]))
            if "skipped" in condition_spec:
                checks.append((target_step.status == "skipped") is bool(condition_spec["skipped"]))

            if any(key in condition_spec for key in {"output_key", "equals", "not_equals", "truthy", "falsy", "contains", "in"}):
                target_output = self._decode_step_output(target_step)
                output_value: Any = target_output
                if "output_key" in condition_spec:
                    output_value = self._extract_nested_value(target_output, str(condition_spec["output_key"]))
                if "equals" in condition_spec:
                    checks.append(output_value == condition_spec["equals"])
                if "not_equals" in condition_spec:
                    checks.append(output_value != condition_spec["not_equals"])
                if condition_spec.get("truthy") is True:
                    checks.append(bool(output_value))
                if condition_spec.get("falsy") is True:
                    checks.append(not bool(output_value))
                if "contains" in condition_spec:
                    needle = condition_spec["contains"]
                    if isinstance(output_value, (list, tuple, set)):
                        checks.append(needle in output_value)
                    else:
                        checks.append(str(needle) in str(output_value))
                if "in" in condition_spec:
                    checks.append(output_value in (condition_spec.get("in") or []))
            elif not any(
                key in condition_spec
                for key in {"current_focus_contains", "screen_on", "app_running", "network_ready", "execution_status"}
            ):
                checks.append(target_step.status == "succeeded")

        if "current_focus_contains" in condition_spec:
            checks.append(str(condition_spec["current_focus_contains"]).lower() in self._current_focus(device_serial).lower())
        if "screen_on" in condition_spec:
            checks.append(self._screen_is_on(device_serial) is bool(condition_spec["screen_on"]))
        if "app_running" in condition_spec:
            checks.append(self._package_running(device_serial, str(condition_spec["app_running"])))
        if "network_ready" in condition_spec:
            checks.append((self._network_ready(device_serial) is not None) is bool(condition_spec["network_ready"]))
        if "execution_status" in condition_spec:
            checks.append(execution.status == str(condition_spec["execution_status"]).strip().lower())

        if not checks:
            raise ValueError(f"Unsupported condition object: {condition_spec}")
        return all(checks)

    def _resolve_condition_target(
        self,
        condition_spec: dict[str, Any],
        *,
        current_step_run: ExecutionStepRun,
        step_run_by_key: dict[str, ExecutionStepRun],
        step_run_by_index: dict[int, ExecutionStepRun],
    ) -> ExecutionStepRun | None:
        if condition_spec.get("step_key") or condition_spec.get("step"):
            return step_run_by_key.get(str(condition_spec.get("step_key") or condition_spec.get("step")))
        if condition_spec.get("step_index") is not None:
            try:
                return step_run_by_index.get(int(condition_spec["step_index"]))
            except (TypeError, ValueError):
                raise ValueError("step_index in condition must be numeric")
        if any(key in condition_spec for key in {"status", "status_in", "output_key", "equals", "not_equals", "truthy", "falsy", "contains", "in", "succeeded", "failed", "skipped"}):
            return step_run_by_index.get(current_step_run.step_index - 1)
        return None

    def _resolve_next_pointer(
        self,
        *,
        step_run: ExecutionStepRun,
        output_payload: dict[str, Any] | None,
        succeeded: bool,
        skipped: bool,
        current_pointer: int,
        ordered_step_runs: list[ExecutionStepRun],
        step_run_by_key: dict[str, ExecutionStepRun],
        step_run_by_index: dict[int, ExecutionStepRun],
    ) -> int:
        params = self._step_run_params(step_run)
        target: Any = None
        if succeeded and step_run.step_type == "goto":
            target = params.get("target_step")
        elif succeeded and output_payload and output_payload.get("__next_step__") is not None:
            target = output_payload.get("__next_step__")
        elif succeeded and output_payload and isinstance(output_payload.get("matched"), bool):
            target = params.get("next_if_true") if output_payload.get("matched") else params.get("next_if_false")
        elif skipped:
            target = params.get("next_on_skip")
        elif succeeded:
            target = params.get("next_on_success") or params.get("next_step")
        else:
            target = params.get("next_on_failure")

        if target in (None, "", 0):
            return current_pointer + 1

        target_pointer = self._target_to_pointer(
            target,
            ordered_step_runs=ordered_step_runs,
            step_run_by_key=step_run_by_key,
            step_run_by_index=step_run_by_index,
        )
        return current_pointer + 1 if target_pointer is None else target_pointer

    def _target_to_pointer(
        self,
        target: Any,
        *,
        ordered_step_runs: list[ExecutionStepRun],
        step_run_by_key: dict[str, ExecutionStepRun],
        step_run_by_index: dict[int, ExecutionStepRun],
    ) -> int | None:
        if target is None:
            return None
        resolved_step: ExecutionStepRun | None = None
        if isinstance(target, (int, float)):
            resolved_step = step_run_by_index.get(int(target))
        else:
            text = str(target).strip()
            if not text:
                return None
            if text.isdigit():
                resolved_step = step_run_by_index.get(int(text))
            else:
                resolved_step = step_run_by_key.get(text)
        if resolved_step is None:
            raise ValueError(f"Branch target not found: {target}")
        for pointer, step_run in enumerate(ordered_step_runs):
            if step_run.id == resolved_step.id:
                return pointer
        return None

    @staticmethod
    def _decode_step_output(step_run: ExecutionStepRun) -> Any:
        if not step_run.output_json:
            return None
        try:
            return json.loads(step_run.output_json)
        except Exception:
            return None

    @staticmethod
    def _extract_nested_value(payload: Any, key_path: str) -> Any:
        current = payload
        for segment in key_path.split("."):
            if isinstance(current, dict):
                current = current.get(segment)
            else:
                return None
        return current

    @staticmethod
    def _progress_count(step_runs: list[ExecutionStepRun]) -> int:
        return sum(1 for step_run in step_runs if step_run.status in {"succeeded", "skipped", "failed"})

    def _emit_progress(
        self,
        progress_callback: Callable[[ExecutionProgressEvent], None] | None,
        *,
        execution_id: int,
        status: str,
        message: str,
        completed_steps: int,
        total_steps: int,
        current_step_index: int = 0,
        step_run_id: int | None = None,
        step_key: str | None = None,
        step_type: str | None = None,
        error_message: str | None = None,
        error_code: str | None = None,
    ) -> None:
        if progress_callback is None:
            return
        progress_callback(
            ExecutionProgressEvent(
                execution_id=execution_id,
                status=status,
                message=message,
                completed_steps=completed_steps,
                total_steps=total_steps,
                current_step_index=current_step_index,
                step_run_id=step_run_id,
                step_key=step_key,
                step_type=step_type,
                error_message=error_message,
                error_code=error_code,
            )
        )

    def _raise_if_cancel_requested(self, session, execution_id: int) -> None:
        control = session.get(ExecutionControl, execution_id)
        if control is not None:
            session.refresh(control)
        if control is not None and control.cancel_requested:
            raise RuntimeError("__cancel_requested__")

    def _interruptible_sleep(self, session, execution_id: int, seconds: float, *, poll_interval: float = 0.2) -> None:
        deadline = time.time() + max(0.0, seconds)
        while time.time() < deadline:
            self._raise_if_cancel_requested(session, execution_id)
            remaining = max(0.0, deadline - time.time())
            time.sleep(min(poll_interval, remaining))

    @staticmethod
    def _error_payload(error: StructuredExecutionError) -> dict[str, Any]:
        return {
            "code": error.code,
            "category": error.category,
            "message": error.message,
            "retryable": error.retryable,
            "details": error.details,
        }

    def _classify_step_exception(self, exc: Exception) -> StructuredExecutionError:
        if isinstance(exc, TimeoutError):
            return StructuredExecutionError(
                code="STEP_TIMEOUT",
                category="timeout",
                message=str(exc) or "Step exceeded its timeout budget.",
                retryable=True,
                details={"exception_type": exc.__class__.__name__},
            )
        if isinstance(exc, subprocess.TimeoutExpired):
            return StructuredExecutionError(
                code="ADB_TIMEOUT",
                category="timeout",
                message=f"ADB command exceeded timeout: {' '.join(exc.cmd) if exc.cmd else 'adb'}",
                retryable=True,
                details={"timeout": exc.timeout, "exception_type": exc.__class__.__name__},
            )
        if isinstance(exc, FileNotFoundError):
            return StructuredExecutionError(
                code="ADB_NOT_FOUND",
                category="infrastructure",
                message="ADB executable was not found. Check the configured ADB path.",
                retryable=False,
                details={"exception_type": exc.__class__.__name__},
            )
        if isinstance(exc, subprocess.CalledProcessError):
            stderr = (exc.stderr or exc.stdout or "").strip()
            return StructuredExecutionError(
                code="ADB_COMMAND_FAILED",
                category="device",
                message=stderr or "ADB command failed.",
                retryable=True,
                details={"returncode": exc.returncode, "exception_type": exc.__class__.__name__},
            )
        if isinstance(exc, ValueError):
            return StructuredExecutionError(
                code="STEP_CONFIG_ERROR",
                category="configuration",
                message=str(exc) or "Step configuration is invalid.",
                retryable=False,
                details={"exception_type": exc.__class__.__name__},
            )
        message = str(exc) or exc.__class__.__name__
        if "not ready" in message.lower():
            return StructuredExecutionError(
                code="DEVICE_NOT_READY",
                category="device",
                message=message,
                retryable=True,
                details={"exception_type": exc.__class__.__name__},
            )
        return StructuredExecutionError(
            code="STEP_RUNTIME_ERROR",
            category="runtime",
            message=message,
            retryable=True,
            details={"exception_type": exc.__class__.__name__},
        )

    def _ensure_device_ready(self, session, execution_id: int, serial: str, *, wait_timeout: float = 0.0) -> dict[str, Any]:
        deadline = time.time() + max(0.0, wait_timeout)
        last_error = ""
        while True:
            self._raise_if_cancel_requested(session, execution_id)
            try:
                state = self._run_adb(serial, ["get-state"], timeout_seconds=5.0).strip().lower()
                if state == "device":
                    return {"device_state": state}
                last_error = state or "unknown"
            except Exception as exc:
                last_error = str(exc)
            if time.time() >= deadline:
                raise RuntimeError(f"Device '{serial}' is not ready: {last_error or 'unknown state'}")
            self._interruptible_sleep(session, execution_id, 0.5)

    def _capture_step_failure_artifact(
        self,
        session,
        *,
        execution: WorkflowExecution,
        device: Device,
        step_run: ExecutionStepRun,
        error_message: str,
    ) -> Artifact | None:
        try:
            artifact = self._adb_take_screenshot(
                session,
                execution_id=execution.id,
                device_serial=device.serial,
                step_run=step_run,
                params={"filename": f"step_{step_run.step_index}_failure.png"},
                timeout_seconds=self._step_timeout_seconds(step_run),
            )
            artifact.description = f"Auto-captured after step failure: {error_message}"
            self._append_log(
                session,
                execution_id=execution.id,
                level="INFO",
                message=f"Captured failure screenshot for step #{step_run.step_index}.",
                step_run_id=step_run.id,
                context={"artifact_id": artifact.id, "artifact_path": artifact.file_path},
            )
            session.flush()
            return artifact
        except Exception as exc:
            self._append_log(
                session,
                execution_id=execution.id,
                level="WARNING",
                message=f"Failed to capture failure screenshot for step #{step_run.step_index}: {exc}",
                step_run_id=step_run.id,
            )
            session.flush()
            return None

    def _execute_step(
        self,
        session,
        *,
        execution: WorkflowExecution,
        device: Device,
        step_run: ExecutionStepRun,
    ) -> tuple[int, dict[str, Any] | None]:
        step_type = step_run.step_type.strip().lower()
        params = self._parse_step_params(step_run.workflow_step.params_json if step_run.workflow_step else None)
        step_timeout = self._step_timeout_seconds(step_run)

        started = time.perf_counter()
        if step_type == "sleep":
            seconds = self._coerce_sleep_seconds(params)
            self._interruptible_sleep(session, execution.id, seconds)
            return int((time.perf_counter() - started) * 1000), {"seconds": seconds}

        if step_type == "launch_app":
            package = str(params.get("package") or params.get("package_name") or "").strip()
            activity = str(params.get("activity") or "").strip()
            if not package:
                raise ValueError("launch_app requires 'package' in params_json")
            self._adb_launch_app(device.serial, package, activity or None, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), {"package": package, "activity": activity or None}

        if step_type == "launch_if_not_running":
            package = str(params.get("package") or params.get("package_name") or "").strip()
            activity = str(params.get("activity") or "").strip()
            if not package:
                raise ValueError("launch_if_not_running requires 'package' in params_json")
            current = self._current_focus(device.serial)
            if package in current and (not activity or activity in current):
                return int((time.perf_counter() - started) * 1000), {
                    "package": package,
                    "activity": activity or None,
                    "already_running": True,
                    "current_focus": current,
                }
            self._adb_launch_app(device.serial, package, activity or None, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), {
                "package": package,
                "activity": activity or None,
                "already_running": False,
            }

        if step_type == "take_screenshot":
            artifact = self._adb_take_screenshot(
                session,
                execution_id=execution.id,
                device_serial=device.serial,
                step_run=step_run,
                params=params,
                timeout_seconds=step_timeout,
            )
            return int((time.perf_counter() - started) * 1000), {"artifact_path": artifact.file_path, "artifact_id": artifact.id}

        if step_type == "tap":
            self._tap(device.serial, params, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), self._tap_result_payload(params)

        if step_type == "double_tap":
            payload = self._double_tap(
                session,
                execution.id,
                device.serial,
                params,
                timeout_seconds=step_timeout,
            )
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "long_press":
            payload = self._long_press(device.serial, params, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "input_text":
            text_value = self._input_text(device.serial, params, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), {"text": text_value}

        if step_type == "swipe":
            payload = self._swipe(device.serial, params, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "pull_to_refresh":
            payload = self._pull_to_refresh(device.serial, params, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "scroll_to_top":
            payload = self._scroll_to_top(device.serial, params, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "scroll_to_bottom":
            payload = self._scroll_to_bottom(device.serial, params, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "scroll_until_text":
            payload = self._scroll_until_text(
                session,
                execution.id,
                device.serial,
                params,
                default_timeout=step_timeout,
            )
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "keyevent":
            keycode = self._keyevent(device.serial, params, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), {"keycode": keycode}

        if step_type == "back":
            keycode = self._keyevent(device.serial, {"keycode": "BACK"}, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), {"keycode": keycode}

        if step_type == "home":
            keycode = self._keyevent(device.serial, {"keycode": "HOME"}, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), {"keycode": keycode}

        if step_type == "ensure_on_home":
            payload = self._ensure_on_home(
                session,
                execution.id,
                device.serial,
                params,
                default_timeout=step_timeout,
            )
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "open_recents":
            keycode = self._keyevent(device.serial, {"keycode": "APP_SWITCH"}, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), {"keycode": keycode}

        if step_type == "stop_app":
            package = str(params.get("package") or params.get("package_name") or "").strip()
            if not package:
                raise ValueError("stop_app requires 'package' in params_json")
            self._adb_force_stop(device.serial, package, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), {"package": package}

        if step_type == "close_app":
            package = str(params.get("package") or params.get("package_name") or "").strip()
            if not package:
                raise ValueError("close_app requires 'package' in params_json")
            self._adb_force_stop(device.serial, package, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), {"package": package, "closed": True}

        if step_type == "reopen_app":
            package = str(params.get("package") or params.get("package_name") or "").strip()
            activity = str(params.get("activity") or "").strip()
            settle_seconds = float(params.get("settle_seconds", 0.6))
            if not package:
                raise ValueError("reopen_app requires 'package' in params_json")
            self._adb_force_stop(device.serial, package, timeout_seconds=step_timeout)
            self._interruptible_sleep(session, execution.id, max(0.1, settle_seconds))
            self._adb_launch_app(device.serial, package, activity or None, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), {
                "package": package,
                "activity": activity or None,
                "reopened": True,
            }

        if step_type == "clear_app_data":
            package = str(params.get("package") or params.get("package_name") or "").strip()
            if not package:
                raise ValueError("clear_app_data requires 'package' in params_json")
            payload = self._adb_clear_app_data(device.serial, package, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "wait_for_device":
            payload = self._ensure_device_ready(
                session,
                execution.id,
                device.serial,
                wait_timeout=self._coerce_timeout_seconds(params, default_seconds=step_timeout or 10.0),
            )
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "wait_for_network":
            payload = self._wait_for_network(
                session,
                execution.id,
                device.serial,
                params,
                default_timeout=step_timeout,
            )
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "wait_for_idle":
            payload = self._wait_for_idle(
                session,
                execution.id,
                device.serial,
                params,
                default_timeout=step_timeout,
            )
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "wait_for_screen_on":
            payload = self._wait_for_screen_on(
                session,
                execution.id,
                device.serial,
                params,
                default_timeout=step_timeout,
            )
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "wait_for_package":
            payload = self._wait_for_package(
                session,
                execution.id,
                device.serial,
                params,
                default_timeout=step_timeout,
            )
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "wait_for_selector":
            payload = self._wait_for_selector(session, execution.id, device.serial, params, default_timeout=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "wait_for_text":
            payload = self._wait_for_text(session, execution.id, device.serial, params, default_timeout=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "assert_exists":
            payload = self._assert_exists(device.serial, params, default_timeout=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "wait_for_gone":
            payload = self._wait_for_gone(session, execution.id, device.serial, params, default_timeout=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "wait_for_element_gone":
            payload = self._wait_for_gone(session, execution.id, device.serial, params, default_timeout=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "wait_for_activity":
            payload = self._wait_for_activity(session, execution.id, device.serial, params, default_timeout=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "assert_activity":
            payload = self._assert_activity(device.serial, params)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "is_app_running":
            payload = self._is_app_running(device.serial, params)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "assert_text":
            payload = self._assert_text(device.serial, params, default_timeout=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "open_notification":
            payload = self._open_notification(device.serial, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "open_quick_settings":
            payload = self._open_quick_settings(device.serial, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "wake_device":
            payload = self._wake_device(
                session,
                execution.id,
                device.serial,
                params,
                default_timeout=step_timeout,
            )
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "unlock_screen":
            payload = self._unlock_screen(
                session,
                execution.id,
                device.serial,
                params,
                default_timeout=step_timeout,
            )
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "close_keyboard":
            payload = self._close_keyboard(device.serial, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "toggle_wifi":
            payload = self._toggle_wifi(
                session,
                execution.id,
                device.serial,
                params,
                default_timeout=step_timeout,
            )
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "toggle_mobile_data":
            payload = self._toggle_mobile_data(
                session,
                execution.id,
                device.serial,
                params,
                default_timeout=step_timeout,
            )
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "set_orientation":
            payload = self._set_orientation(device.serial, params, timeout_seconds=step_timeout)
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "airplane_mode":
            payload = self._set_airplane_mode(
                session,
                execution.id,
                device.serial,
                params,
                default_timeout=step_timeout,
            )
            return int((time.perf_counter() - started) * 1000), payload

        if step_type == "branch":
            condition = params.get("condition")
            if condition is None:
                raise ValueError("branch requires 'condition' in params_json")
            step_run_by_key = {
                item.step_key: item
                for item in execution.step_runs
                if item.step_key
            }
            step_run_by_index = {item.step_index: item for item in execution.step_runs}
            matched = self._evaluate_condition(
                condition,
                execution=execution,
                current_step_run=step_run,
                step_run_by_key=step_run_by_key,
                step_run_by_index=step_run_by_index,
                device_serial=device.serial,
            )
            return int((time.perf_counter() - started) * 1000), {"matched": matched}

        if step_type == "goto":
            target = params.get("target_step")
            if target in {None, ""}:
                raise ValueError("goto requires 'target_step' in params_json")
            return int((time.perf_counter() - started) * 1000), {"__next_step__": target}

        if step_type in {"fail", "placeholder_fail", "error"}:
            raise RuntimeError("Forced failure for testing step type")

        self._interruptible_sleep(session, execution.id, 0.1)
        return int((time.perf_counter() - started) * 1000), {"mode": "placeholder", "step_type": step_type}

    def _tap(self, serial: str, params: dict[str, Any], *, timeout_seconds: float | None = None) -> None:
        x = params.get("x")
        y = params.get("y")
        if x is not None and y is not None:
            self._run_adb(
                serial,
                ["shell", "input", "tap", str(int(float(x))), str(int(float(y)))],
                timeout_seconds=timeout_seconds,
            )
            return
        selector = params.get("selector") or params.get("resource_id") or params.get("text")
        if selector:
            device = self._connect_uiautomator2(serial)
            if device is None:
                raise ValueError("tap with selector requires uiautomator2 to be installed")
            self._uiautomator2_tap(device, params)
            return
        raise ValueError("tap requires either x/y or a selector")

    def _long_press(self, serial: str, params: dict[str, Any], *, timeout_seconds: float | None = None) -> dict[str, Any]:
        x = self._required_int(params, "x")
        y = self._required_int(params, "y")
        duration_ms = int(params.get("duration_ms", 700))
        self._run_adb(
            serial,
            ["shell", "input", "swipe", str(x), str(y), str(x), str(y), str(duration_ms)],
            timeout_seconds=timeout_seconds,
        )
        return {"x": x, "y": y, "duration_ms": duration_ms, "mode": "adb"}

    def _double_tap(
        self,
        session,
        execution_id: int,
        serial: str,
        params: dict[str, Any],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        interval_ms = int(params.get("interval_ms", 120))
        self._tap(serial, params, timeout_seconds=timeout_seconds)
        self._interruptible_sleep(session, execution_id, max(0.01, interval_ms / 1000.0))
        self._tap(serial, params, timeout_seconds=timeout_seconds)
        payload = self._tap_result_payload(params)
        payload["interval_ms"] = interval_ms
        payload["mode"] = "adb-double-tap" if payload.get("mode") == "adb" else "uiautomator2-double-tap"
        return payload

    def _input_text(self, serial: str, params: dict[str, Any], *, timeout_seconds: float | None = None) -> str:
        text_value = str(params.get("text") or "")
        if not text_value:
            raise ValueError("input_text requires 'text' in params_json")
        selector = params.get("selector") or params.get("resource_id") or params.get("text_contains")
        if selector:
            device = self._connect_uiautomator2(serial)
            if device is None:
                raise ValueError("input_text with selector requires uiautomator2 to be installed")
            self._uiautomator2_set_text(device, params, text_value)
            return text_value
        escaped_text = self._escape_adb_text(text_value)
        if params.get("tap_first"):
            tap_x = params.get("x")
            tap_y = params.get("y")
            if tap_x is None or tap_y is None:
                raise ValueError("input_text tap_first requires x and y coordinates")
            self._run_adb(
                serial,
                ["shell", "input", "tap", str(int(float(tap_x))), str(int(float(tap_y)))],
                timeout_seconds=timeout_seconds,
            )
        self._run_adb(serial, ["shell", "input", "text", escaped_text], timeout_seconds=timeout_seconds)
        return text_value

    def _swipe(self, serial: str, params: dict[str, Any], *, timeout_seconds: float | None = None) -> dict[str, Any]:
        start_x = self._required_int(params, "start_x")
        start_y = self._required_int(params, "start_y")
        end_x = self._required_int(params, "end_x")
        end_y = self._required_int(params, "end_y")
        duration_ms = int(params.get("duration_ms", 300))
        self._run_adb(
            serial,
            ["shell", "input", "swipe", str(start_x), str(start_y), str(end_x), str(end_y), str(duration_ms)],
            timeout_seconds=timeout_seconds,
        )
        return {"start_x": start_x, "start_y": start_y, "end_x": end_x, "end_y": end_y, "duration_ms": duration_ms, "mode": "adb"}

    def _pull_to_refresh(self, serial: str, params: dict[str, Any], *, timeout_seconds: float | None = None) -> dict[str, Any]:
        start_x = int(params.get("start_x", params.get("x", 540)))
        start_y = int(params.get("start_y", 900))
        end_x = int(params.get("end_x", start_x))
        end_y = int(params.get("end_y", 1500))
        duration_ms = int(params.get("duration_ms", 350))
        return self._swipe(
            serial,
            {
                "start_x": start_x,
                "start_y": start_y,
                "end_x": end_x,
                "end_y": end_y,
                "duration_ms": duration_ms,
            },
            timeout_seconds=timeout_seconds,
        )

    def _scroll_to_top(self, serial: str, params: dict[str, Any], *, timeout_seconds: float | None = None) -> dict[str, Any]:
        start_x = int(params.get("start_x", params.get("x", 540)))
        start_y = int(params.get("start_y", 900))
        end_x = int(params.get("end_x", start_x))
        end_y = int(params.get("end_y", 1500))
        duration_ms = int(params.get("duration_ms", 320))
        return self._swipe(
            serial,
            {
                "start_x": start_x,
                "start_y": start_y,
                "end_x": end_x,
                "end_y": end_y,
                "duration_ms": duration_ms,
            },
            timeout_seconds=timeout_seconds,
        )

    def _scroll_to_bottom(self, serial: str, params: dict[str, Any], *, timeout_seconds: float | None = None) -> dict[str, Any]:
        start_x = int(params.get("start_x", params.get("x", 540)))
        start_y = int(params.get("start_y", 1500))
        end_x = int(params.get("end_x", start_x))
        end_y = int(params.get("end_y", 700))
        duration_ms = int(params.get("duration_ms", 320))
        return self._swipe(
            serial,
            {
                "start_x": start_x,
                "start_y": start_y,
                "end_x": end_x,
                "end_y": end_y,
                "duration_ms": duration_ms,
            },
            timeout_seconds=timeout_seconds,
        )

    def _scroll_until_text(
        self,
        session,
        execution_id: int,
        serial: str,
        params: dict[str, Any],
        *,
        default_timeout: float | None = None,
    ) -> dict[str, Any]:
        expected = str(params.get("text") or params.get("contains_text") or "").strip()
        if not expected:
            raise ValueError("scroll_until_text requires 'text' or 'contains_text'")
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 12.0)
        start_x = int(params.get("start_x", params.get("x", 540)))
        start_y = int(params.get("start_y", 1500))
        end_x = int(params.get("end_x", start_x))
        end_y = int(params.get("end_y", 700))
        duration_ms = int(params.get("duration_ms", 350))
        pause_seconds = float(params.get("pause_seconds", 0.5))
        max_scrolls = int(params.get("max_scrolls", 8))

        deadline = time.time() + timeout_seconds
        scrolls = 0
        while time.time() < deadline and scrolls <= max_scrolls:
            self._raise_if_cancel_requested(session, execution_id)
            xml = self._dump_ui_xml(serial)
            if expected in xml:
                return {
                    "matched": True,
                    "text": expected,
                    "scrolls": scrolls,
                    "mode": "adb-dump",
                }
            if scrolls == max_scrolls:
                break
            self._swipe(
                serial,
                {
                    "start_x": start_x,
                    "start_y": start_y,
                    "end_x": end_x,
                    "end_y": end_y,
                    "duration_ms": duration_ms,
                },
                timeout_seconds=default_timeout,
            )
            scrolls += 1
            self._interruptible_sleep(session, execution_id, pause_seconds)
        raise TimeoutError(f"Text '{expected}' was not found after {scrolls} scroll(s)")

    def _keyevent(self, serial: str, params: dict[str, Any], *, timeout_seconds: float | None = None) -> str:
        keycode = str(params.get("keycode") or params.get("key") or "").strip()
        if not keycode:
            raise ValueError("keyevent requires 'keycode' in params_json")
        self._run_adb(serial, ["shell", "input", "keyevent", keycode], timeout_seconds=timeout_seconds)
        return keycode

    def _wait_for_selector(self, session, execution_id: int, serial: str, params: dict[str, Any], *, default_timeout: float | None = None) -> dict[str, Any]:
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 10.0)
        selector_present = any(params.get(name) for name in ("resource_id", "text", "text_contains", "description", "xpath", "selector"))
        if selector_present:
            device = self._connect_uiautomator2(serial)
            if device is None:
                raise ValueError("wait_for_selector with selector requires uiautomator2 to be installed")
            locator = self._uiautomator2_locator(device, params)
            deadline = time.time() + timeout_seconds
            while time.time() < deadline:
                self._raise_if_cancel_requested(session, execution_id)
                remaining = max(0.0, min(0.5, deadline - time.time()))
                if locator.wait(timeout=remaining):
                    return {"matched": True, "mode": "uiautomator2", "timeout_seconds": timeout_seconds}
            raise TimeoutError(f"Selector did not appear within {timeout_seconds} seconds")
        contains_text = str(params.get("contains_text") or "").strip()
        if contains_text:
            deadline = time.time() + timeout_seconds
            while time.time() < deadline:
                self._raise_if_cancel_requested(session, execution_id)
                xml = self._dump_ui_xml(serial)
                if contains_text in xml:
                    return {"matched": True, "mode": "adb-dump", "timeout_seconds": timeout_seconds, "contains_text": contains_text}
                self._interruptible_sleep(session, execution_id, 0.5)
            raise TimeoutError(f"Text '{contains_text}' did not appear within {timeout_seconds} seconds")
        raise ValueError("wait_for_selector requires a selector or contains_text")

    def _wait_for_text(self, session, execution_id: int, serial: str, params: dict[str, Any], *, default_timeout: float | None = None) -> dict[str, Any]:
        expected = str(params.get("text") or params.get("contains_text") or "").strip()
        if not expected:
            raise ValueError("wait_for_text requires 'text' or 'contains_text'")
        payload = dict(params)
        if "contains_text" not in payload and "text" in payload:
            payload["contains_text"] = expected
        return self._wait_for_selector(
            session,
            execution_id,
            serial,
            payload,
            default_timeout=default_timeout,
        )

    def _assert_exists(self, serial: str, params: dict[str, Any], *, default_timeout: float | None = None) -> dict[str, Any]:
        timeout_seconds = float(params.get("timeout_seconds", params.get("timeout", default_timeout or 0.5)))
        explicit_selector_present = any(params.get(name) for name in ("resource_id", "text_contains", "description", "xpath", "selector"))
        if explicit_selector_present:
            device = self._connect_uiautomator2(serial)
            if device is None:
                raise ValueError("assert_exists with selector requires uiautomator2 to be installed")
            locator = self._uiautomator2_locator(device, params)
            try:
                if locator.wait(timeout=timeout_seconds):
                    return {"matched": True, "mode": "uiautomator2", "timeout_seconds": timeout_seconds}
            except Exception:
                pass
            raise AssertionError("Expected selector was not found")
        contains_text = str(params.get("contains_text") or params.get("text") or "").strip()
        if contains_text:
            device = self._connect_uiautomator2(serial)
            if device is not None and params.get("text"):
                try:
                    locator = self._uiautomator2_locator(device, {"text": contains_text})
                    if locator.wait(timeout=timeout_seconds):
                        return {"matched": True, "mode": "uiautomator2", "text": contains_text, "timeout_seconds": timeout_seconds}
                except Exception:
                    pass
            xml = self._dump_ui_xml(serial)
            if contains_text in xml:
                return {"matched": True, "mode": "adb-dump", "text": contains_text}
            raise AssertionError(f"Expected text '{contains_text}' was not found in current UI")
        raise ValueError("assert_exists requires a selector or contains_text/text")

    def _wait_for_gone(self, session, execution_id: int, serial: str, params: dict[str, Any], *, default_timeout: float | None = None) -> dict[str, Any]:
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 10.0)
        deadline = time.time() + timeout_seconds
        selector_present = any(params.get(name) for name in ("resource_id", "text", "text_contains", "description", "xpath", "selector"))
        if selector_present:
            device = self._connect_uiautomator2(serial)
            if device is None:
                raise ValueError("wait_for_gone with selector requires uiautomator2 to be installed")
            locator = self._uiautomator2_locator(device, params)
            while time.time() < deadline:
                self._raise_if_cancel_requested(session, execution_id)
                try:
                    if not locator.exists:
                        return {"matched": True, "mode": "uiautomator2", "timeout_seconds": timeout_seconds}
                except Exception:
                    return {"matched": True, "mode": "uiautomator2", "timeout_seconds": timeout_seconds}
                self._interruptible_sleep(session, execution_id, 0.5)
            raise TimeoutError(f"Selector still exists after {timeout_seconds} seconds")
        contains_text = str(params.get("contains_text") or params.get("text") or "").strip()
        if contains_text:
            while time.time() < deadline:
                self._raise_if_cancel_requested(session, execution_id)
                xml = self._dump_ui_xml(serial)
                if contains_text not in xml:
                    return {"matched": True, "mode": "adb-dump", "timeout_seconds": timeout_seconds, "text": contains_text}
                self._interruptible_sleep(session, execution_id, 0.5)
            raise TimeoutError(f"Text '{contains_text}' still exists after {timeout_seconds} seconds")
        raise ValueError("wait_for_gone requires a selector or contains_text/text")

    def _wait_for_activity(self, session, execution_id: int, serial: str, params: dict[str, Any], *, default_timeout: float | None = None) -> dict[str, Any]:
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 10.0)
        activity = str(params.get("activity") or "").strip()
        package = str(params.get("package") or "").strip()
        if not activity and not package:
            raise ValueError("wait_for_activity requires 'activity' or 'package'")
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            self._raise_if_cancel_requested(session, execution_id)
            current = self._current_focus(serial)
            if activity and activity in current:
                return {"matched": True, "mode": "adb-dumpsys", "current_focus": current}
            if package and package in current:
                return {"matched": True, "mode": "adb-dumpsys", "current_focus": current}
            self._interruptible_sleep(session, execution_id, 0.5)
        raise TimeoutError(f"Activity/package did not match within {timeout_seconds} seconds")

    def _wait_for_network(
        self,
        session,
        execution_id: int,
        serial: str,
        params: dict[str, Any],
        *,
        default_timeout: float | None = None,
    ) -> dict[str, Any]:
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 15.0)
        poll_seconds = min(1.0, max(0.25, float(params.get("poll_seconds", 0.8))))
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            self._raise_if_cancel_requested(session, execution_id)
            payload = self._network_ready(serial, timeout_seconds=min(5.0, timeout_seconds))
            if payload is not None:
                payload["timeout_seconds"] = timeout_seconds
                return payload
            self._interruptible_sleep(session, execution_id, poll_seconds)
        raise TimeoutError(f"Network did not become ready within {timeout_seconds} seconds")

    def _wait_for_idle(
        self,
        session,
        execution_id: int,
        serial: str,
        params: dict[str, Any],
        *,
        default_timeout: float | None = None,
    ) -> dict[str, Any]:
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 5.0)
        settle_seconds = min(2.0, max(0.2, float(params.get("settle_seconds", 0.5))))
        device = self._connect_uiautomator2(serial)
        if device is not None and hasattr(device, "wait_idle"):
            try:
                device.wait_idle(timeout=int(timeout_seconds * 1000))
                return {"idle": True, "mode": "uiautomator2", "timeout_seconds": timeout_seconds}
            except Exception:
                pass
        deadline = time.time() + timeout_seconds
        last_focus = ""
        stable_since = time.time()
        while time.time() < deadline:
            self._raise_if_cancel_requested(session, execution_id)
            current_focus = self._current_focus(serial)
            if current_focus == last_focus and current_focus.strip():
                if time.time() - stable_since >= settle_seconds:
                    return {"idle": True, "mode": "adb-dumpsys", "current_focus": current_focus}
            else:
                last_focus = current_focus
                stable_since = time.time()
            self._interruptible_sleep(session, execution_id, 0.25)
        raise TimeoutError(f"Device did not reach an idle state within {timeout_seconds} seconds")

    def _wait_for_screen_on(
        self,
        session,
        execution_id: int,
        serial: str,
        params: dict[str, Any],
        *,
        default_timeout: float | None = None,
    ) -> dict[str, Any]:
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 6.0)
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            self._raise_if_cancel_requested(session, execution_id)
            if self._screen_is_on(serial, timeout_seconds=timeout_seconds):
                return {"screen_on": True, "mode": "adb-dumpsys", "timeout_seconds": timeout_seconds}
            self._interruptible_sleep(session, execution_id, 0.3)
        raise TimeoutError(f"Screen did not turn on within {timeout_seconds} seconds")

    def _wait_for_package(
        self,
        session,
        execution_id: int,
        serial: str,
        params: dict[str, Any],
        *,
        default_timeout: float | None = None,
    ) -> dict[str, Any]:
        package = str(params.get("package") or params.get("package_name") or "").strip()
        if not package:
            raise ValueError("wait_for_package requires 'package' in params_json")
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 8.0)
        match_mode = str(params.get("match_mode") or "running").strip().lower()
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            self._raise_if_cancel_requested(session, execution_id)
            in_focus = package.lower() in self._current_focus(serial).lower()
            is_running = self._package_running(serial, package)
            if match_mode == "focus" and in_focus:
                return {"matched": True, "package": package, "mode": "focus"}
            if match_mode == "either" and (in_focus or is_running):
                return {"matched": True, "package": package, "mode": "focus" if in_focus else "running"}
            if match_mode == "running" and is_running:
                return {"matched": True, "package": package, "mode": "running"}
            self._interruptible_sleep(session, execution_id, 0.4)
        raise TimeoutError(f"Package '{package}' did not match mode '{match_mode}' within {timeout_seconds} seconds")

    def _assert_activity(self, serial: str, params: dict[str, Any]) -> dict[str, Any]:
        activity = str(params.get("activity") or "").strip()
        package = str(params.get("package") or "").strip()
        if not activity and not package:
            raise ValueError("assert_activity requires 'activity' or 'package'")
        current = self._current_focus(serial)
        if activity and activity in current:
            return {"matched": True, "mode": "adb-dumpsys", "current_focus": current, "activity": activity}
        if package and package in current:
            return {"matched": True, "mode": "adb-dumpsys", "current_focus": current, "package": package}
        raise AssertionError(f"Current activity did not match. Focus: {current}")

    def _is_app_running(self, serial: str, params: dict[str, Any]) -> dict[str, Any]:
        package = str(params.get("package") or params.get("package_name") or "").strip()
        if not package:
            raise ValueError("is_app_running requires 'package' in params_json")
        running = self._package_running(serial, package)
        if not running:
            raise AssertionError(f"App is not running: {package}")
        return {"running": True, "package": package, "mode": "adb-shell"}

    def _ensure_on_home(
        self,
        session,
        execution_id: int,
        serial: str,
        params: dict[str, Any],
        *,
        default_timeout: float | None = None,
    ) -> dict[str, Any]:
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 6.0)
        expected_package = str(params.get("package") or "launcher").strip().lower()
        self._keyevent(serial, {"keycode": "HOME"}, timeout_seconds=default_timeout)
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            self._raise_if_cancel_requested(session, execution_id)
            current = self._current_focus(serial).lower()
            if expected_package in current or "launcher" in current:
                return {"matched": True, "current_focus": current, "mode": "adb-dumpsys"}
            self._interruptible_sleep(session, execution_id, 0.4)
        raise TimeoutError("Home screen did not become active within timeout")

    def _assert_text(self, serial: str, params: dict[str, Any], *, default_timeout: float | None = None) -> dict[str, Any]:
        expected = str(params.get("text") or params.get("contains_text") or "").strip()
        if not expected:
            raise ValueError("assert_text requires 'text' or 'contains_text'")
        timeout_seconds = float(params.get("timeout_seconds", params.get("timeout", default_timeout or 0.5)))
        explicit_selector_present = any(params.get(name) for name in ("resource_id", "text_contains", "description", "xpath", "selector"))
        if explicit_selector_present:
            device = self._connect_uiautomator2(serial)
            if device is None:
                raise ValueError("assert_text with selector requires uiautomator2 to be installed")
            locator = self._uiautomator2_locator(device, params)
            exists = False
            try:
                exists = bool(locator.wait(timeout=timeout_seconds))
            except Exception:
                exists = False
            if not exists:
                raise AssertionError(f"Expected selector for text '{expected}' was not found")
            info_text = ""
            if hasattr(locator, "get_text"):
                try:
                    info_text = locator.get_text() or ""
                except Exception:
                    info_text = ""
            if not info_text:
                try:
                    info = locator.info or {}
                    info_text = str(info.get("text") or "")
                except Exception:
                    info_text = ""
            if info_text and expected not in info_text:
                raise AssertionError(f"Expected text '{expected}' not found in selector text '{info_text}'")
            return {"matched": True, "mode": "uiautomator2", "text": info_text or expected}
        if params.get("text"):
            device = self._connect_uiautomator2(serial)
            if device is not None:
                locator = self._uiautomator2_locator(device, {"text": expected})
                try:
                    if locator.wait(timeout=timeout_seconds):
                        return {"matched": True, "mode": "uiautomator2", "text": expected}
                except Exception:
                    pass
        xml = self._dump_ui_xml(serial)
        if expected not in xml:
            raise AssertionError(f"Expected text '{expected}' not found in current UI")
        return {"matched": True, "mode": "adb-dump", "text": expected}

    def _open_notification(self, serial: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        try:
            self._run_adb(serial, ["shell", "cmd", "statusbar", "expand-notifications"], timeout_seconds=timeout_seconds)
            return {"opened": True, "mode": "adb-cmd"}
        except subprocess.CalledProcessError:
            self._run_adb(serial, ["shell", "input", "keyevent", "83"], timeout_seconds=timeout_seconds)
            return {"opened": True, "mode": "adb-keyevent", "keycode": "83"}

    def _open_quick_settings(self, serial: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        try:
            self._run_adb(serial, ["shell", "cmd", "statusbar", "expand-settings"], timeout_seconds=timeout_seconds)
            return {"opened": True, "mode": "adb-cmd"}
        except subprocess.CalledProcessError:
            self._run_adb(serial, ["shell", "cmd", "statusbar", "expand-notifications"], timeout_seconds=timeout_seconds)
            return {"opened": True, "mode": "adb-fallback-notifications"}

    def _wake_device(
        self,
        session,
        execution_id: int,
        serial: str,
        params: dict[str, Any],
        *,
        default_timeout: float | None = None,
    ) -> dict[str, Any]:
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 6.0)
        was_on = self._screen_is_on(serial, timeout_seconds=timeout_seconds)
        if not was_on:
            self._keyevent(serial, {"keycode": "WAKEUP"}, timeout_seconds=timeout_seconds)
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            self._raise_if_cancel_requested(session, execution_id)
            if self._screen_is_on(serial, timeout_seconds=timeout_seconds):
                return {"woken": not was_on, "screen_on": True, "mode": "adb-dumpsys"}
            self._interruptible_sleep(session, execution_id, 0.3)
        raise TimeoutError("Device screen did not wake within timeout")

    def _unlock_screen(
        self,
        session,
        execution_id: int,
        serial: str,
        params: dict[str, Any],
        *,
        default_timeout: float | None = None,
    ) -> dict[str, Any]:
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 8.0)
        wake_payload = self._wake_device(
            session,
            execution_id,
            serial,
            {"timeout_seconds": timeout_seconds},
            default_timeout=timeout_seconds,
        )
        start_x = int(float(params.get("start_x", params.get("x", 540))))
        start_y = int(float(params.get("start_y", 1600)))
        end_x = int(float(params.get("end_x", start_x)))
        end_y = int(float(params.get("end_y", 500)))
        duration_ms = int(float(params.get("duration_ms", 250)))
        self._swipe(
            serial,
            {
                "start_x": start_x,
                "start_y": start_y,
                "end_x": end_x,
                "end_y": end_y,
                "duration_ms": duration_ms,
            },
            timeout_seconds=timeout_seconds,
        )
        settle_seconds = min(1.5, max(0.1, float(params.get("settle_seconds", 0.5))))
        self._interruptible_sleep(session, execution_id, settle_seconds)
        pin = str(params.get("pin") or params.get("password") or "").strip()
        if pin:
            self._input_text(serial, {"text": pin}, timeout_seconds=timeout_seconds)
            self._keyevent(serial, {"keycode": "ENTER"}, timeout_seconds=timeout_seconds)
            self._interruptible_sleep(session, execution_id, min(1.5, settle_seconds))
        return {
            "unlocked": True,
            "mode": "adb-swipe",
            "screen_on": True,
            "wake": wake_payload,
            "used_pin": bool(pin),
        }

    def _close_keyboard(self, serial: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        keycode = self._keyevent(serial, {"keycode": "BACK"}, timeout_seconds=timeout_seconds)
        return {"closed": True, "mode": "adb-keyevent", "keycode": keycode}

    def _toggle_wifi(
        self,
        session,
        execution_id: int,
        serial: str,
        params: dict[str, Any],
        *,
        default_timeout: float | None = None,
    ) -> dict[str, Any]:
        enabled = self._coerce_enabled(params, default=True)
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 8.0)
        action = "enable" if enabled else "disable"
        self._run_adb(serial, ["shell", "svc", "wifi", action], timeout_seconds=timeout_seconds)
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            self._raise_if_cancel_requested(session, execution_id)
            current = self._wifi_enabled(serial, timeout_seconds=timeout_seconds)
            if current == enabled:
                return {"enabled": enabled, "mode": "adb-svc"}
            self._interruptible_sleep(session, execution_id, 0.4)
        raise TimeoutError(f"Wi-Fi did not switch to {'enabled' if enabled else 'disabled'} within {timeout_seconds} seconds")

    def _toggle_mobile_data(
        self,
        session,
        execution_id: int,
        serial: str,
        params: dict[str, Any],
        *,
        default_timeout: float | None = None,
    ) -> dict[str, Any]:
        enabled = self._coerce_enabled(params, default=True)
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 8.0)
        action = "enable" if enabled else "disable"
        self._run_adb(serial, ["shell", "svc", "data", action], timeout_seconds=timeout_seconds)
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            self._raise_if_cancel_requested(session, execution_id)
            current = self._mobile_data_enabled(serial, timeout_seconds=timeout_seconds)
            if current == enabled:
                return {"enabled": enabled, "mode": "adb-svc"}
            self._interruptible_sleep(session, execution_id, 0.4)
        raise TimeoutError(f"Mobile data did not switch to {'enabled' if enabled else 'disabled'} within {timeout_seconds} seconds")

    def _set_orientation(self, serial: str, params: dict[str, Any], *, timeout_seconds: float | None = None) -> dict[str, Any]:
        orientation_value, orientation_name = self._coerce_orientation(params.get("orientation", "portrait"))
        if orientation_value is None:
            self._run_adb(serial, ["shell", "settings", "put", "system", "accelerometer_rotation", "1"], timeout_seconds=timeout_seconds)
            return {"orientation": "auto", "mode": "adb-settings"}
        self._run_adb(serial, ["shell", "settings", "put", "system", "accelerometer_rotation", "0"], timeout_seconds=timeout_seconds)
        self._run_adb(serial, ["shell", "settings", "put", "system", "user_rotation", str(orientation_value)], timeout_seconds=timeout_seconds)
        return {"orientation": orientation_name, "rotation": orientation_value, "mode": "adb-settings"}

    def _set_airplane_mode(
        self,
        session,
        execution_id: int,
        serial: str,
        params: dict[str, Any],
        *,
        default_timeout: float | None = None,
    ) -> dict[str, Any]:
        enabled = self._coerce_enabled(params, default=True)
        timeout_seconds = self._coerce_timeout_seconds(params, default_seconds=default_timeout or 8.0)
        state_value = "1" if enabled else "0"
        state_text = "true" if enabled else "false"
        self._run_adb(serial, ["shell", "settings", "put", "global", "airplane_mode_on", state_value], timeout_seconds=timeout_seconds)
        self._run_adb(
            serial,
            ["shell", "am", "broadcast", "-a", "android.intent.action.AIRPLANE_MODE", "--ez", "state", state_text],
            timeout_seconds=timeout_seconds,
        )
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            self._raise_if_cancel_requested(session, execution_id)
            current = self._airplane_mode_enabled(serial, timeout_seconds=timeout_seconds)
            if current == enabled:
                return {"enabled": enabled, "mode": "adb-settings-broadcast"}
            self._interruptible_sleep(session, execution_id, 0.4)
        raise TimeoutError(f"Airplane mode did not switch to {'enabled' if enabled else 'disabled'} within {timeout_seconds} seconds")

    def _adb_launch_app(self, serial: str, package: str, activity: str | None, *, timeout_seconds: float | None = None) -> None:
        if activity:
            component = f"{package}/{activity}" if "/" not in activity else activity
            self._run_adb(serial, ["shell", "am", "start", "-n", component], timeout_seconds=timeout_seconds)
            return
        self._run_adb(serial, ["shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1"], timeout_seconds=timeout_seconds)

    def _adb_force_stop(self, serial: str, package: str, *, timeout_seconds: float | None = None) -> None:
        self._run_adb(serial, ["shell", "am", "force-stop", package], timeout_seconds=timeout_seconds)

    def _adb_clear_app_data(self, serial: str, package: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        output = self._run_adb(serial, ["shell", "pm", "clear", package], timeout_seconds=timeout_seconds)
        if "success" not in output.lower():
            raise RuntimeError(output or f"Failed to clear app data for {package}")
        return {"package": package, "cleared": True, "output": output}

    def _adb_take_screenshot(self, session, *, execution_id: int, device_serial: str, step_run: ExecutionStepRun, params: dict[str, Any], timeout_seconds: float | None = None) -> Artifact:
        artifacts_dir = self.config.artifact_dir / f"execution_{execution_id}"
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        basename = str(params.get("filename") or f"step_{step_run.step_index}_screenshot.png")
        target_path = artifacts_dir / basename
        result = subprocess.run(
            [self.config.adb_path, "-s", device_serial, "exec-out", "screencap", "-p"],
            check=True,
            capture_output=True,
            timeout=timeout_seconds if timeout_seconds and timeout_seconds > 0 else None,
        )
        target_path.write_bytes(result.stdout)
        artifact = Artifact(
            execution_id=execution_id,
            step_run_id=step_run.id,
            artifact_type="screenshot",
            file_path=str(target_path),
            mime_type="image/png",
            description="ADB screenshot captured by execution runner",
            metadata_json=json.dumps({"device_serial": device_serial}, ensure_ascii=False),
        )
        session.add(artifact)
        session.flush()
        return artifact

    def _dump_ui_xml(self, serial: str) -> str:
        device = self._connect_uiautomator2(serial)
        if device is not None:
            try:
                return device.dump_hierarchy() or ""
            except Exception:
                pass
        result = subprocess.run([self.config.adb_path, "-s", serial, "exec-out", "uiautomator", "dump", "/dev/tty"], capture_output=True, text=True)
        return (result.stdout or "") + (result.stderr or "")

    def _current_focus(self, serial: str) -> str:
        return self._run_adb(serial, ["shell", "dumpsys", "window", "windows"])

    def _screen_is_on(self, serial: str, *, timeout_seconds: float | None = None) -> bool:
        output = self._run_adb(serial, ["shell", "dumpsys", "power"], timeout_seconds=timeout_seconds)
        lowered = output.lower()
        return (
            "display power: state=on" in lowered
            or "mwakefulness=awake" in lowered
            or "mholdingdisplaysuspendblocker=true" in lowered
        )

    def _network_ready(self, serial: str, *, timeout_seconds: float | None = None) -> dict[str, Any] | None:
        try:
            dumpsys = self._run_adb(serial, ["shell", "dumpsys", "connectivity"], timeout_seconds=timeout_seconds)
            lowered = dumpsys.lower()
            if "validated" in lowered or "state: connected" in lowered or "connected=true" in lowered:
                return {"connected": True, "mode": "adb-dumpsys"}
        except Exception:
            pass
        try:
            ping_result = self._run_adb(
                serial,
                ["shell", "ping", "-c", "1", "-W", "2", "8.8.8.8"],
                timeout_seconds=timeout_seconds,
            )
            lowered_ping = ping_result.lower()
            if "1 received" in lowered_ping or "ttl=" in lowered_ping or "bytes from" in lowered_ping:
                return {"connected": True, "mode": "adb-ping"}
        except Exception:
            pass
        return None

    def _wifi_enabled(self, serial: str, *, timeout_seconds: float | None = None) -> bool | None:
        try:
            output = self._run_adb(serial, ["shell", "dumpsys", "wifi"], timeout_seconds=timeout_seconds)
        except Exception:
            return None
        lowered = output.lower()
        if "wifi is enabled" in lowered or "enabled: true" in lowered or "wifienabled=true" in lowered:
            return True
        if "wifi is disabled" in lowered or "enabled: false" in lowered or "wifienabled=false" in lowered:
            return False
        return None

    def _mobile_data_enabled(self, serial: str, *, timeout_seconds: float | None = None) -> bool | None:
        commands = [
            ["shell", "settings", "get", "global", "mobile_data"],
            ["shell", "settings", "get", "global", "mobile_data1"],
        ]
        for adb_args in commands:
            try:
                output = self._run_adb(serial, adb_args, timeout_seconds=timeout_seconds).strip().lower()
            except Exception:
                continue
            if output in {"1", "true"}:
                return True
            if output in {"0", "false"}:
                return False
        try:
            output = self._run_adb(serial, ["shell", "dumpsys", "telephony.registry"], timeout_seconds=timeout_seconds)
        except Exception:
            return None
        lowered = output.lower()
        if "mdataenabled=true" in lowered:
            return True
        if "mdataenabled=false" in lowered:
            return False
        return None

    def _airplane_mode_enabled(self, serial: str, *, timeout_seconds: float | None = None) -> bool | None:
        try:
            output = self._run_adb(serial, ["shell", "settings", "get", "global", "airplane_mode_on"], timeout_seconds=timeout_seconds).strip().lower()
        except Exception:
            return None
        if output in {"1", "true"}:
            return True
        if output in {"0", "false"}:
            return False
        return None

    def _package_running(self, serial: str, package: str) -> bool:
        try:
            output = self._run_adb(serial, ["shell", "pidof", package], timeout_seconds=3.0)
            if output.strip():
                return True
        except Exception:
            pass
        try:
            output = self._run_adb(serial, ["shell", "dumpsys", "activity", "processes"], timeout_seconds=3.0)
            if package.lower() in output.lower():
                return True
        except Exception:
            pass
        return package.lower() in self._current_focus(serial).lower()

    def _run_adb(self, serial: str, adb_args: list[str], *, timeout_seconds: float | None = None) -> str:
        result = subprocess.run(
            [self.config.adb_path, "-s", serial, *adb_args],
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout_seconds if timeout_seconds and timeout_seconds > 0 else None,
        )
        return result.stdout.strip() or result.stderr.strip()

    def _connect_uiautomator2(self, serial: str):
        if self._u2_module is None:
            if importlib.util.find_spec("uiautomator2") is None:
                return None
            import uiautomator2 as u2  # type: ignore
            self._u2_module = u2
        return self._u2_module.connect(serial)

    @staticmethod
    def _uiautomator2_locator(device: Any, params: dict[str, Any]) -> Any:
        if params.get("resource_id"):
            return device(resourceId=str(params["resource_id"]))
        if params.get("text"):
            return device(text=str(params["text"]))
        if params.get("text_contains"):
            return device(textContains=str(params["text_contains"]))
        if params.get("description"):
            return device(description=str(params["description"]))
        if params.get("xpath"):
            return device.xpath(str(params["xpath"]))
        if params.get("selector"):
            selector = params["selector"]
            if isinstance(selector, dict):
                return device(**selector)
            raise ValueError("selector must be an object when using uiautomator2")
        raise ValueError("No supported selector provided for uiautomator2")

    def _uiautomator2_tap(self, device: Any, params: dict[str, Any]) -> None:
        locator = self._uiautomator2_locator(device, params)
        locator.click()

    def _uiautomator2_set_text(self, device: Any, params: dict[str, Any], text_value: str) -> None:
        locator = self._uiautomator2_locator(device, params)
        if hasattr(locator, "set_text"):
            locator.set_text(text_value)
            return
        locator.click()
        device.send_keys(text_value, clear=params.get("clear_first", True))

    @staticmethod
    def _parse_step_params(raw: str | None) -> dict[str, Any]:
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid step params_json: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("step params_json must decode to a JSON object")
        return parsed

    @staticmethod
    def _coerce_sleep_seconds(params: dict[str, Any]) -> float:
        candidate = params.get("seconds", params.get("duration_seconds", params.get("sleep_seconds", 1.0)))
        try:
            seconds = float(candidate)
        except (TypeError, ValueError) as exc:
            raise ValueError("sleep step requires numeric 'seconds'") from exc
        if seconds < 0:
            raise ValueError("sleep step seconds must be zero or greater")
        return seconds

    @staticmethod
    def _coerce_timeout_seconds(params: dict[str, Any], *, default_seconds: float = 10.0) -> float:
        candidate = params.get("timeout_seconds", params.get("timeout", default_seconds))
        try:
            seconds = float(candidate)
        except (TypeError, ValueError) as exc:
            raise ValueError("timeout_seconds must be numeric") from exc
        if seconds <= 0:
            raise ValueError("timeout_seconds must be greater than zero")
        return seconds

    @staticmethod
    def _step_retry_limit(step_run: ExecutionStepRun) -> int:
        source = step_run.workflow_step.retry_limit if step_run.workflow_step is not None else 0
        try:
            return max(0, int(source or 0))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _step_timeout_seconds(step_run: ExecutionStepRun) -> float | None:
        source = step_run.workflow_step.timeout_seconds if step_run.workflow_step is not None else None
        if source is None:
            return None
        try:
            value = float(source)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    @staticmethod
    def _step_on_error_policy(step_run: ExecutionStepRun) -> str:
        if step_run.workflow_step is None or not step_run.workflow_step.on_error:
            return "stop"
        return str(step_run.workflow_step.on_error).strip().lower() or "stop"

    @staticmethod
    def _should_capture_failure(step_run: ExecutionStepRun) -> bool:
        if step_run.workflow_step is None:
            return False
        return bool(step_run.workflow_step.capture_on_failure)

    @staticmethod
    def _required_int(params: dict[str, Any], key: str) -> int:
        value = params.get(key)
        if value is None:
            raise ValueError(f"Missing required param: {key}")
        try:
            return int(float(value))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Param '{key}' must be numeric") from exc

    @staticmethod
    def _coerce_enabled(params: dict[str, Any], *, default: bool = True) -> bool:
        raw = params.get("enabled", default)
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in {"1", "true", "yes", "on", "enable", "enabled"}:
            return True
        if text in {"0", "false", "no", "off", "disable", "disabled"}:
            return False
        raise ValueError("enabled must be a boolean-like value")

    @staticmethod
    def _coerce_orientation(raw: Any) -> tuple[int | None, str]:
        if raw is None:
            return 0, "portrait"
        text = str(raw).strip().lower()
        mapping: dict[str, tuple[int | None, str]] = {
            "portrait": (0, "portrait"),
            "landscape": (1, "landscape"),
            "reverse_portrait": (2, "reverse_portrait"),
            "reverse_landscape": (3, "reverse_landscape"),
            "auto": (None, "auto"),
            "0": (0, "portrait"),
            "1": (1, "landscape"),
            "2": (2, "reverse_portrait"),
            "3": (3, "reverse_landscape"),
        }
        if text not in mapping:
            raise ValueError("orientation must be portrait, landscape, reverse_portrait, reverse_landscape, or auto")
        return mapping[text]

    @staticmethod
    def _escape_adb_text(text_value: str) -> str:
        return text_value.replace(" ", "%s").replace("&", "\\&").replace("(", "\\(").replace(")", "\\)").replace("<", "\\<").replace(">", "\\>").replace(";", "\\;").replace("|", "\\|").replace("'", "\\'").replace('"', '\\"')

    @staticmethod
    def _format_report_datetime(value: datetime | None) -> str:
        return value.strftime("%Y-%m-%d %H:%M:%S") if value is not None else "-"

    @staticmethod
    def _tap_result_payload(params: dict[str, Any]) -> dict[str, Any]:
        if params.get("x") is not None and params.get("y") is not None:
            return {"x": params.get("x"), "y": params.get("y"), "mode": "adb"}
        return {"mode": "uiautomator2"}

    @staticmethod
    def _decode_step_run_error(step_run: ExecutionStepRun) -> dict[str, str | None]:
        if not step_run.output_json:
            return {"error_code": None, "error_category": None}
        try:
            payload = json.loads(step_run.output_json)
        except Exception:
            return {"error_code": None, "error_category": None}
        if not isinstance(payload, dict):
            return {"error_code": None, "error_category": None}
        error_payload = payload.get("error")
        if not isinstance(error_payload, dict):
            return {"error_code": None, "error_category": None}
        return {
            "error_code": str(error_payload.get("code")) if error_payload.get("code") is not None else None,
            "error_category": str(error_payload.get("category")) if error_payload.get("category") is not None else None,
        }

    @staticmethod
    def _decode_log_error(log: ExecutionLog) -> dict[str, str | None]:
        if not log.context_json:
            return {"error_code": None, "error_category": None}
        try:
            payload = json.loads(log.context_json)
        except Exception:
            return {"error_code": None, "error_category": None}
        if not isinstance(payload, dict):
            return {"error_code": None, "error_category": None}
        error_payload = payload.get("error")
        if isinstance(error_payload, dict):
            return {
                "error_code": str(error_payload.get("code")) if error_payload.get("code") is not None else None,
                "error_category": str(error_payload.get("category")) if error_payload.get("category") is not None else None,
            }
        return {
            "error_code": str(payload.get("error_code")) if payload.get("error_code") is not None else None,
            "error_category": str(payload.get("error_category")) if payload.get("error_category") is not None else None,
        }

    def _execution_error_summary(self, execution: WorkflowExecution) -> dict[str, str | None]:
        for step_run in reversed(list(execution.step_runs)):
            decoded = self._decode_step_run_error(step_run)
            if decoded.get("error_code") or decoded.get("error_category"):
                return decoded
        return {"error_code": None, "error_category": None}

    def _append_log(self, session, *, execution_id: int, level: str, message: str, step_run_id: int | None = None, context: dict | None = None) -> None:
        session.add(ExecutionLog(execution_id=execution_id, step_run_id=step_run_id, level=level, message=message, context_json=json.dumps(context, ensure_ascii=False) if context is not None else None))


