-- Three database roles, one per trust boundary.
--
--   triage_agent     The model's tools connect as this role. Read only.
--   triage_executor  Runs an approved fix. The only role that can change
--                    warehouse data.
--   triage_recorder  The control service connects as this role to write
--                    proposals, escalations, approvals and audit events.
--                    It cannot read or change warehouse data.
--
-- The agent never holds the executor or recorder connection. It asks the
-- control service to file a proposal or an escalation, and the service
-- decides whether to write it.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'triage_agent') THEN
        CREATE ROLE triage_agent NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'triage_executor') THEN
        CREATE ROLE triage_executor NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'triage_recorder') THEN
        CREATE ROLE triage_recorder NOLOGIN;
    END IF;
END
$$;

-- Agent: read everything in the warehouse, change nothing.
GRANT USAGE ON SCHEMA source, staging, target, ops TO triage_agent;
GRANT SELECT ON ALL TABLES IN SCHEMA source, staging, target, ops TO triage_agent;

-- Executor: read the warehouse, rewrite staging and target, update the load
-- control table, add run log rows. Source files are never rewritten.
GRANT USAGE ON SCHEMA source, staging, target, ops TO triage_executor;
GRANT SELECT ON ALL TABLES IN SCHEMA source, staging, target, ops TO triage_executor;
GRANT INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA staging, target TO triage_executor;
GRANT UPDATE ON ops.load_control TO triage_executor;
GRANT INSERT ON ops.run_log TO triage_executor;

-- Recorder: no warehouse access. It files proposals, escalations, decisions
-- and audit events. It can never change or remove one, and it cannot mark an
-- approval as used.
GRANT USAGE ON SCHEMA control TO triage_recorder;
GRANT SELECT, INSERT ON control.investigation, control.proposal, control.escalation,
    control.decision, control.audit_event TO triage_recorder;
GRANT SELECT ON control.executed_action TO triage_recorder;
GRANT USAGE ON SEQUENCE control.audit_event_event_id_seq TO triage_recorder;

-- Executor: it can read a proposal and its decision, mark an approval as used,
-- and note what it executed. It cannot create a decision, so it can never
-- approve its own work, and it cannot write audit events.
GRANT USAGE ON SCHEMA control TO triage_executor;
GRANT SELECT ON control.proposal, control.decision TO triage_executor;
GRANT UPDATE (used_at) ON control.decision TO triage_executor;
GRANT SELECT, INSERT ON control.executed_action TO triage_executor;

-- Agent: nothing in the control schema. It cannot see or touch an approval.
