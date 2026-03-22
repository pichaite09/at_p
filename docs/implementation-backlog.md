# Android Automation Pro Implementation Backlog

## 1. Document Purpose

This backlog translates the revised single-machine architecture into implementation work that can be started immediately.

Primary reference:

- [Architecture Baseline](D:\android_pro\docs\architecture\android-automation-pro-architecture.md)

## 2. Backlog Structure

This backlog uses:

- `Epic`: major delivery area
- `Task`: buildable unit of work
- `Depends on`: prerequisite work
- `Acceptance Criteria`: minimum completion condition

Priority levels:

- `P0`: required for MVP foundation
- `P1`: important after the core works
- `P2`: defer safely until later

Status defaults:

- `Todo`

## 3. Recommended Delivery Order

1. Desktop foundation
2. Local storage and config
3. Device discovery and control
4. Workflow definition and runtime
5. Operator UI screens
6. Scheduling and local accounts
7. Hardening and packaging

## 4. Epic A: Desktop Foundation

### A1. Create project structure

- Priority: `P0`
- Status: `Todo`
- Depends on: none
- Tasks:
  - Create `/apps/desktop`
  - Create `/packages/application`
  - Create `/packages/devices`
  - Create `/packages/workflows`
  - Create `/packages/executions`
  - Create `/packages/scheduler`
  - Create `/packages/accounts`
  - Create `/packages/storage`
  - Create `/packages/security`
  - Create `/packages/observability`
  - Create `/docs/adr`
- Acceptance Criteria:
  - Repository structure matches the revised architecture

### A2. Bootstrap desktop app shell

- Priority: `P0`
- Status: `Todo`
- Depends on: `A1`
- Tasks:
  - Create PySide6 app entrypoint
  - Create main window shell
  - Create navigation placeholder
  - Add startup logging
- Acceptance Criteria:
  - Desktop application launches successfully

### A3. Repository metadata

- Priority: `P0`
- Status: `Todo`
- Depends on: `A1`
- Tasks:
  - Create `.gitignore`
  - Create `README.md`
  - Create local environment example file
- Acceptance Criteria:
  - Project has minimum onboarding and ignore rules

## 5. Epic B: Local Storage and Configuration

### B1. Configuration module

- Priority: `P0`
- Status: `Todo`
- Depends on: `A1`
- Tasks:
  - Load local config
  - Define paths for database and artifact storage
  - Define ADB path configuration
- Acceptance Criteria:
  - Application can load configuration deterministically

### B2. SQLite storage setup

- Priority: `P0`
- Status: `Todo`
- Depends on: `A1`
- Tasks:
  - Configure SQLAlchemy for SQLite
  - Add migration setup
  - Create base model utilities
- Acceptance Criteria:
  - Database file initializes correctly
  - Migrations can be applied locally

### B3. Local artifact storage

- Priority: `P0`
- Status: `Todo`
- Depends on: `B1`
- Tasks:
  - Create artifact directories
  - Create file path conventions
  - Add helper utilities for screenshots and logs
- Acceptance Criteria:
  - Artifacts can be stored locally in predictable paths

### B4. Structured local logging

- Priority: `P0`
- Status: `Todo`
- Depends on: `A2`
- Tasks:
  - Add structured logger
  - Add execution and device log fields
  - Write logs to local file
- Acceptance Criteria:
  - Desktop app and runtime emit readable structured logs

## 6. Epic C: Device Management

### C1. Device data model

- Priority: `P0`
- Status: `Todo`
- Depends on: `B2`
- Tasks:
  - Create `devices` table
  - Add status fields
  - Add optional labels support
- Acceptance Criteria:
  - Devices can be persisted locally

### C2. ADB discovery integration

- Priority: `P0`
- Status: `Todo`
- Depends on: `B1`
- Tasks:
  - Integrate ADB device listing
  - Parse connected device states
  - Map discovery output to local device records
- Acceptance Criteria:
  - Application can discover connected Android devices

### C3. Device refresh service

- Priority: `P0`
- Status: `Todo`
- Depends on: `C1`, `C2`
- Tasks:
  - Scan devices on startup
  - Refresh devices periodically
  - Update offline and online status
- Acceptance Criteria:
  - Device inventory stays in sync with local ADB state

### C4. Device lock model

- Priority: `P0`
- Status: `Todo`
- Depends on: `C1`
- Tasks:
  - Add `current_execution_id`
  - Add lock acquisition logic
  - Add lock release logic
- Acceptance Criteria:
  - One device cannot run multiple active executions at the same time

### C5. uiautomator2 session manager

- Priority: `P0`
- Status: `Todo`
- Depends on: `C2`
- Tasks:
  - Open session for a device
  - Reconnect when possible
  - Close and clean up session on completion
- Acceptance Criteria:
  - Runtime can control a connected device through a stable session interface

## 7. Epic D: Workflow Definitions

### D1. Workflow schema

- Priority: `P0`
- Status: `Todo`
- Depends on: `B2`
- Tasks:
  - Create `workflows` table
  - Create `workflow_versions` table
  - Create `workflow_steps` table
- Acceptance Criteria:
  - Workflows and versions are persisted in SQLite

### D2. Workflow validation

- Priority: `P0`
- Status: `Todo`
- Depends on: `D1`
- Tasks:
  - Validate allowed step types
  - Validate parameters
  - Validate timeout and retry settings
- Acceptance Criteria:
  - Invalid workflow definitions cannot be saved

### D3. Workflow application services

- Priority: `P0`
- Status: `Todo`
- Depends on: `D1`, `D2`
- Tasks:
  - Create workflow
  - Update workflow
  - List workflows
  - Restore older version as a new active version
- Acceptance Criteria:
  - Workflows can be managed without mutating execution history

## 8. Epic E: Execution Runtime

### E1. Execution data model

- Priority: `P0`
- Status: `Todo`
- Depends on: `B2`, `D1`, `C1`
- Tasks:
  - Create `workflow_executions` table
  - Create `execution_step_runs` table
  - Create `execution_logs` table
  - Create `artifacts` table
- Acceptance Criteria:
  - Execution state and history persist locally

### E2. Execution state machine

- Priority: `P0`
- Status: `Todo`
- Depends on: `E1`
- Tasks:
  - Implement allowed states
  - Implement transition guards
  - Implement terminal-state lock release behavior
- Acceptance Criteria:
  - Invalid transitions are rejected

### E3. Runtime engine core

- Priority: `P0`
- Status: `Todo`
- Depends on: `D2`, `E2`, `C5`
- Tasks:
  - Execute steps sequentially
  - Track current step index
  - Apply timeout and retry rules
  - Record logs during execution
- Acceptance Criteria:
  - A workflow can run on one local device from start to finish

### E4. Step executor implementations

- Priority: `P0`
- Status: `Todo`
- Depends on: `E3`
- Tasks:
  - Implement `launch_app`
  - Implement `tap`
  - Implement `input_text`
  - Implement `wait_for_element`
  - Implement `assert_element`
  - Implement `swipe`
  - Implement `sleep`
  - Implement `take_screenshot`
- Acceptance Criteria:
  - MVP step types run on a real device

### E5. Cancellation flow

- Priority: `P0`
- Status: `Todo`
- Depends on: `E3`
- Tasks:
  - Add cancel request handling
  - Stop execution at safe boundaries
  - Release device lock
- Acceptance Criteria:
  - Operator can cancel a running execution safely

### E6. Failure evidence capture

- Priority: `P1`
- Status: `Todo`
- Depends on: `E4`, `B3`
- Tasks:
  - Capture screenshot on failure
  - Save artifact metadata
  - Attach evidence to execution record
- Acceptance Criteria:
  - Failures preserve useful evidence for diagnosis

## 9. Epic F: Desktop UI

### F1. Device dashboard

- Priority: `P0`
- Status: `Todo`
- Depends on: `C3`, `A2`
- Tasks:
  - List devices
  - Show device status
  - Show current execution state
- Acceptance Criteria:
  - Operator can inspect local devices in the UI

### F2. Workflow management screens

- Priority: `P0`
- Status: `Todo`
- Depends on: `D3`, `A2`
- Tasks:
  - List workflows
  - Create workflow form
  - Edit workflow form
  - Show version history
- Acceptance Criteria:
  - Operator can manage workflows in the UI

### F3. Execution screens

- Priority: `P0`
- Status: `Todo`
- Depends on: `E1`, `A2`
- Tasks:
  - Execution list view
  - Execution detail view
  - Log viewer
  - Manual run action
  - Cancel action
- Acceptance Criteria:
  - Operator can start, inspect, and cancel executions from the UI

### F4. Status refresh loop

- Priority: `P1`
- Status: `Todo`
- Depends on: `F1`, `F3`
- Tasks:
  - Periodically refresh device and execution views
  - Keep UI responsive during active execution
- Acceptance Criteria:
  - UI remains usable while background work is running

## 10. Epic G: Scheduling

### G1. Schedule data model

- Priority: `P1`
- Status: `Todo`
- Depends on: `B2`, `D1`
- Tasks:
  - Create `schedules` table
  - Add target workflow fields
  - Add next-run and enabled fields
- Acceptance Criteria:
  - Schedules can be stored locally

### G2. Local scheduler engine

- Priority: `P1`
- Status: `Todo`
- Depends on: `G1`, `E2`, `C4`
- Tasks:
  - Scan due schedules
  - Start executions when eligible
  - Prevent duplicate dispatch
  - Skip busy devices
- Acceptance Criteria:
  - Scheduled runs start locally and safely

### G3. Schedule UI

- Priority: `P1`
- Status: `Todo`
- Depends on: `G1`, `A2`
- Tasks:
  - Schedule list
  - Schedule create/edit form
  - Bind workflow and device selection
- Acceptance Criteria:
  - Operator can manage schedules from the desktop app

## 11. Epic H: Accounts and Secrets

### H1. Account data model

- Priority: `P1`
- Status: `Todo`
- Depends on: `B2`
- Tasks:
  - Create `accounts` table
  - Add metadata fields
  - Add encrypted secret field or related table
- Acceptance Criteria:
  - Accounts can be stored without plaintext secrets

### H2. Local encryption service

- Priority: `P1`
- Status: `Todo`
- Depends on: `H1`
- Tasks:
  - Encrypt secrets before persistence
  - Decrypt only when needed for execution
  - Prevent logging plaintext data
- Acceptance Criteria:
  - Local secrets are encrypted at rest

### H3. Account UI

- Priority: `P1`
- Status: `Todo`
- Depends on: `H1`, `A2`
- Tasks:
  - List accounts
  - Create/edit account form
  - Mask sensitive values
- Acceptance Criteria:
  - Operator can manage local account data safely

## 12. Epic I: Reliability and Maintenance

### I1. Recovery on application restart

- Priority: `P1`
- Status: `Todo`
- Depends on: `E2`
- Tasks:
  - Detect unfinished executions at startup
  - Mark them failed or timed out based on policy
  - Release stale device locks
- Acceptance Criteria:
  - App restart does not leave the system in a broken locked state

### I2. Retention jobs

- Priority: `P2`
- Status: `Todo`
- Depends on: `B3`, `E1`
- Tasks:
  - Clean old logs
  - Clean old screenshots
  - Keep summary records if configured
- Acceptance Criteria:
  - Local disk usage remains controlled

### I3. Reporting views

- Priority: `P2`
- Status: `Todo`
- Depends on: `E1`
- Tasks:
  - Build local summary queries
  - Show execution success and duration trends
- Acceptance Criteria:
  - Operator can review local performance trends

### I4. Packaging

- Priority: `P2`
- Status: `Todo`
- Depends on: `A2`, `B1`, `B2`
- Tasks:
  - Package desktop app for Windows
  - Include config and startup guidance
- Acceptance Criteria:
  - Application can be run without development tooling

## 13. Sprint-Oriented Starting Slice

Start with this first implementation slice:

- `A1` Create project structure
- `A2` Bootstrap desktop app shell
- `B1` Configuration module
- `B2` SQLite storage setup
- `B3` Local artifact storage
- `B4` Structured local logging
- `C1` Device data model
- `C2` ADB discovery integration
- `C3` Device refresh service
- `C4` Device lock model
- `D1` Workflow schema
- `D2` Workflow validation
- `E1` Execution data model
- `E2` Execution state machine
- `E3` Runtime engine core

This slice creates the smallest viable local automation foundation.

## 14. MVP Definition

The MVP is complete when the following are true:

- The desktop app launches on one machine
- Connected Android devices appear in the UI
- A workflow can be created and saved locally
- A manual execution can run on one selected device
- Logs and execution history are visible locally
- Failures capture enough evidence to debug
- Cancelling an execution releases the device lock safely
- Scheduled runs can trigger locally without duplicate dispatch

## 15. Immediate Next Actions

1. Create the new single-machine project structure
2. Bootstrap the PySide6 desktop app
3. Set up SQLite and local artifact storage
4. Implement device discovery and device locking
5. Implement workflow runtime and manual execution

This order aligns with the new requirement: one machine, one Python UI, local execution.
