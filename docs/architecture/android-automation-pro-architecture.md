# Android Automation Pro Architecture

## 1. Document Overview

This document defines the revised target architecture for Android Automation Pro.

The system is now redesigned as a `single-machine desktop application` operated through a `Python UI`. All core functions run on one computer and control Android devices connected to that same machine.

Primary goals:

- Keep the first implementation simple and fast to build
- Remove distributed-system complexity
- Let one operator control workflows, schedules, devices, and executions from a single desktop app
- Support one or more Android devices connected locally through ADB
- Preserve a clean future path to split into services later if scale requires it

## 2. Design Principles

The revised architecture follows these principles:

- Single-machine first
- Local state is authoritative
- UI and runtime are separate layers inside one application
- One device can run only one active execution at a time
- Prefer deterministic local execution over network orchestration
- Keep workflow runtime, scheduler, and device control modular
- Make failure diagnosis easy through local logs and artifacts

## 3. Architecture Summary

The recommended architecture is:

- `Python Desktop App` as the main operator interface
- `Application Service Layer` inside the same process or same local app package
- `Workflow Runtime` for execution state management
- `Scheduler` for local timed jobs
- `Device Manager` for ADB/uiautomator2 integration
- `SQLite` as the local system of record for MVP
- Local filesystem storage for screenshots, logs, and artifacts

Recommended UI technology:

- `PySide6` for the desktop UI

Recommended backend/runtime technology:

- `Python 3.11+`
- `SQLAlchemy`
- `SQLite`
- `uiautomator2`
- `ADB`

## 4. System Components

### 4.1 Desktop UI

The Desktop UI is the operator-facing application.

Responsibilities:

- Manage workflows
- Manage connected devices
- Start and stop workflow executions
- Configure schedules
- View logs, status, and execution history
- Manage local account and secret data

Recommended technology:

- `PySide6`

### 4.2 Application Service Layer

This layer coordinates UI requests and domain logic.

Responsibilities:

- Validate commands from UI
- Persist application state
- Start executions
- Cancel executions
- Coordinate scheduler and runtime modules
- Expose read models for the UI

This layer replaces the previous API server.

### 4.3 Workflow Runtime

The Workflow Runtime executes workflow definitions against a selected local device.

Responsibilities:

- Create execution records
- Advance steps in order
- Track status and progress
- Apply retry and timeout rules
- Record logs and failure details
- Capture screenshots and artifacts

### 4.4 Scheduler

The Scheduler runs inside the desktop application as a background local service.

Responsibilities:

- Evaluate scheduled jobs
- Create execution requests when schedules become due
- Prevent duplicate local dispatch
- Respect device availability rules

This replaces the previous worker and queue dispatch flow.

### 4.5 Device Manager

The Device Manager is the local integration layer for Android devices.

Responsibilities:

- Discover devices through ADB
- Track online and offline state
- Open automation sessions with uiautomator2
- Provide device actions to the workflow runtime
- Enforce single active execution per device

### 4.6 Data Layer

The Data Layer contains:

- `SQLite` for local relational state
- Local filesystem storage for artifacts and exports

Optional for later:

- `PostgreSQL` upgrade path when moving beyond single-machine use

## 5. High-Level Topology

```mermaid
graph TD
    UI["Python Desktop UI"] --> APP["Application Service Layer"]
    APP --> DB["SQLite"]
    APP --> SCH["Local Scheduler"]
    APP --> RT["Workflow Runtime"]
    RT --> DEV["Device Manager"]
    DEV --> ANDROID["Android Devices via ADB/uiautomator2"]
    RT --> ART["Local Artifact Storage"]
```

## 6. Internal Module Boundaries

The application should be organized into modules even though it runs on one machine.

Recommended modules:

- `ui`
- `application`
- `devices`
- `workflows`
- `executions`
- `scheduler`
- `accounts`
- `artifacts`
- `storage`
- `observability`
- `security`

Dependency rules:

- `ui` depends on `application`, never directly on low-level device code
- `application` coordinates domain modules
- `executions` may depend on `workflows`, `devices`, and `artifacts`
- `scheduler` may depend on `executions`, `devices`, and `workflows`
- `devices` encapsulates ADB and uiautomator2 integration
- `storage` provides DB and filesystem persistence services

## 7. Core Domain Concepts

### 7.1 Device

A Device is an Android device attached to the same machine.

Key properties:

- `serial`
- `name`
- `status`
- `labels`
- `last_seen_at`
- `current_execution_id`

Invariant:

- One device may run only one active execution at a time

### 7.2 Workflow

A Workflow is a reusable local automation definition.

Key properties:

- `name`
- `description`
- `version`
- `ordered steps`
- `validation rules`

### 7.3 Execution

An Execution is one run of a workflow on one selected device.

Key properties:

- workflow snapshot
- assigned device
- status
- current step index
- timestamps
- error details
- artifacts

### 7.4 Schedule

A Schedule defines when a workflow should be started by the local scheduler.

Key properties:

- workflow target
- optional device target or label selector
- next run time
- timezone-aware schedule settings
- enabled flag

### 7.5 Account

An Account represents platform-specific credentials or metadata used during automation.

Key properties:

- platform
- identifier
- encrypted secret data
- metadata

## 8. Workflow Runtime Model

### 8.1 Workflow Definition Model

The first implementation should support:

- linear steps
- limited conditional handling
- step timeout
- step retry policy
- failure capture policy

Recommended step schema:

- `id`
- `type`
- `params`
- `timeout_seconds`
- `retry_policy`
- `on_error`
- `capture_on_failure`

Supported MVP step types:

- `launch_app`
- `tap`
- `input_text`
- `wait_for_element`
- `assert_element`
- `swipe`
- `sleep`
- `take_screenshot`
- `adb_shell_limited`
- `finish`

### 8.2 Workflow Versioning

Rules:

- Editing a workflow affects only future executions
- Running executions keep an immutable snapshot
- Restoring a previous workflow creates a new active version

## 9. Execution Lifecycle

### 9.1 Execution State Machine

Recommended statuses:

- `created`
- `waiting_for_device`
- `running`
- `cancel_requested`
- `succeeded`
- `failed`
- `cancelled`
- `timed_out`

### 9.2 Cancellation

Cancellation is cooperative.

Flow:

1. Operator clicks cancel in the UI
2. Application marks execution as `cancel_requested`
3. Runtime stops at a safe interruption point
4. Device lock is released
5. Execution becomes `cancelled`

### 9.3 Recovery

Recovery scenarios:

- App restarts while an execution was active
- Device disconnects during execution
- Step exceeds timeout
- Runtime throws an unhandled error

Recovery policy for MVP:

- Mark interrupted executions as `failed` or `timed_out`
- Release device lock if safe
- Preserve logs and artifacts
- Do not auto-resume after app restart in the first version

## 10. Device Coordination

### 10.1 Device Discovery

The application should scan local ADB devices on startup and periodically during runtime.

### 10.2 Device Status Model

Recommended statuses:

- `offline`
- `idle`
- `busy`
- `error`
- `disabled`

### 10.3 Device Locking

Locking is local and application-controlled.

Rules:

- A device receives only one active execution at a time
- Lock is created when execution starts
- Lock is released on terminal execution state
- Scheduler must not start work on a busy device

### 10.4 Device Selection

MVP selection strategies:

- explicit device
- label match
- first available healthy device

## 11. Persistence Model

### 11.1 Database Strategy

Use `SQLite` for MVP because the application runs on one machine and does not need networked database coordination.

Store in SQLite:

- devices
- workflows
- workflow versions
- workflow steps
- schedules
- executions
- execution step runs
- execution logs
- accounts
- artifact metadata

### 11.2 Artifact Storage

Store large files on the local filesystem, such as:

- screenshots
- exported reports
- failure dumps
- optional videos

The database stores metadata and file paths only.

## 12. Security Model

### 12.1 Local User Access

For MVP, support a simplified local-user model.

Options:

- single local operator profile
- or local app login with password

Recommended MVP choice:

- single local operator mode first, then local password protection if needed

### 12.2 Secret Management

Rules:

- secrets are encrypted before storage
- plaintext secrets are never written to logs
- encryption key is stored outside the database, for example in local app config or OS-protected storage

### 12.3 Scope of Security for MVP

Not required in the first local version:

- multi-user RBAC
- distributed auth
- agent credentials
- remote token rotation

## 13. Error Handling and Reliability

### 13.1 Error Classes

Errors should be classified into:

- `transient`
- `recoverable`
- `permanent`
- `operator_required`

### 13.2 Retry Policy

Retry should be defined per step and per execution.

Retry dimensions:

- step retry
- execution retry on the same device
- optional re-run on another local device if allowed

### 13.3 Failure Evidence

On important failures, capture:

- screenshot
- current step
- current package/activity if available
- recent execution logs
- device serial

## 14. Observability

### 14.1 Logging

All runtime modules should emit structured local logs.

Required fields where applicable:

- `execution_id`
- `workflow_id`
- `device_serial`
- `step_id`
- `schedule_id`

### 14.2 Metrics

For MVP, local metrics may be derived from the database and logs instead of a full metrics backend.

Minimum operational views:

- execution success rate
- execution duration
- device offline frequency
- most common failure types

## 15. Storage and Retention

Recommended retention policy for MVP:

- execution logs: 30 days
- screenshots and temporary artifacts: 14 to 30 days
- summary history: longer retention if local disk allows

A local maintenance task should clean old artifacts and logs.

## 16. Deployment Model

### 16.1 MVP Deployment

The MVP runs on one Windows machine and includes:

- Python desktop UI
- local runtime modules
- SQLite database file
- local artifact directory
- ADB and uiautomator2 tooling

### 16.2 Packaging Strategy

Recommended packaging options:

- run from source during development
- package as a desktop executable later using a Python packaging tool such as PyInstaller

## 17. Implementation Roadmap

### Stage 0: Foundation

- create project structure
- set up desktop UI shell
- set up SQLite and migration path
- set up logging and config
- set up local artifact directories

### Stage 1: Devices

- local ADB discovery
- device inventory
- device status model
- device lock mechanism

### Stage 2: Workflow Core

- workflow definitions and versions
- local runtime engine
- execution state machine
- step logging
- failure screenshots

### Stage 3: UI Operations

- workflow editor screens
- device dashboard
- execution history and log viewer
- manual run and cancel actions

### Stage 4: Scheduling and Accounts

- local schedule engine
- account storage and encryption
- automatic scheduled execution

### Stage 5: Hardening

- retention jobs
- improved error handling
- reporting views
- local auth if needed
- executable packaging

## 18. Recommended Repository Layout

```text
/apps
  /desktop
/packages
  /application
  /devices
  /workflows
  /executions
  /scheduler
  /accounts
  /storage
  /security
  /observability
/docs
  /architecture
  /adr
```

## 19. ADRs To Create Next

- ADR-001: Single-Machine Desktop Architecture
- ADR-002: PySide6 as UI Framework
- ADR-003: SQLite as MVP System of Record
- ADR-004: Local Scheduler Instead of Queue and Worker
- ADR-005: Local Device Locking Model
- ADR-006: Local Secret Encryption Strategy

## 20. Key Invariants

The implementation must preserve these invariants:

- SQLite is the source of truth for local state
- one device can have only one active execution at a time
- running executions use immutable workflow snapshots
- UI does not call low-level ADB logic directly
- secrets are never stored or logged in plaintext
- scheduler must not dispatch work to a busy device

## 21. Open Questions

These questions can be resolved during detailed design:

- whether to use single local user mode or local password-protected mode for MVP
- whether videos should be stored in MVP or screenshots are sufficient
- whether schedules should support cron syntax or a simpler interval model first

## 22. Conclusion

This revised architecture removes unnecessary distributed complexity and fits the new requirement much better: one machine, one Python UI, local execution, and direct Android control. It should be faster to build, easier to debug, and much more practical for an initial working release.
