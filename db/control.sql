-- The control schema: investigations, proposals, escalations, decisions,
-- executed actions and the audit log. Rebuilt with the warehouse on each seed.
--
-- Who can do what is set in roles.sql. In short: the recorder writes records,
-- the executor may only mark an approval as used and note what it executed,
-- and the agent has no access here at all.

DROP SCHEMA IF EXISTS control CASCADE;
CREATE SCHEMA control;

CREATE TABLE control.investigation (
    run_id         varchar(40) PRIMARY KEY,
    started_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
    symptom        text        NOT NULL,
    model          varchar(80) NOT NULL,
    prompt_version varchar(20) NOT NULL
);

-- One proposed change. Never updated after it is filed.
CREATE TABLE control.proposal (
    proposal_id     varchar(40) PRIMARY KEY,
    run_id          varchar(40) NOT NULL REFERENCES control.investigation,
    sequence        integer     NOT NULL,
    action          varchar(30) NOT NULL CHECK (action IN ('restore_to_scope', 'rerun_load')),
    table_name      varchar(40) NOT NULL,
    date_from       date,
    date_to         date,
    reason          text        NOT NULL,
    evidence_ids    jsonb       NOT NULL,
    expected_effect text        NOT NULL,
    risk            text        NOT NULL,
    undo            text        NOT NULL,
    params_hash     char(64)    NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE control.escalation (
    escalation_id varchar(40) PRIMARY KEY,
    run_id        varchar(40) NOT NULL REFERENCES control.investigation,
    to_whom       text        NOT NULL,
    reason        text        NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- A named person's decision on one proposal. params_hash pins the approval to
-- the exact action, table and window that were shown. used_at is the only
-- column that ever changes, and only the executor can set it.
CREATE TABLE control.decision (
    approval_id varchar(40) PRIMARY KEY,
    proposal_id varchar(40) NOT NULL REFERENCES control.proposal,
    decision    varchar(10) NOT NULL CHECK (decision IN ('approved', 'rejected')),
    decided_by  varchar(80) NOT NULL CHECK (length(trim(decided_by)) > 0),
    reason      text        NOT NULL CHECK (length(trim(reason)) > 0),
    params_hash char(64)    NOT NULL,
    decided_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at  timestamptz,
    used_at     timestamptz
);

-- One row per change that has run. The primary key stops the same action on
-- the same table and window from ever running twice.
CREATE TABLE control.executed_action (
    params_hash char(64)    PRIMARY KEY,
    approval_id varchar(40) NOT NULL UNIQUE REFERENCES control.decision,
    executed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    rows_before integer     NOT NULL,
    rows_after  integer     NOT NULL
);

CREATE TABLE control.audit_event (
    event_id    bigserial   PRIMARY KEY,
    run_id      varchar(40),
    step        integer,
    at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    actor       varchar(20) NOT NULL CHECK (actor IN ('agent', 'person', 'executor', 'service')),
    event       varchar(40) NOT NULL,
    tool        varchar(40),
    input       jsonb,
    output      jsonb,
    evidence_id varchar(10),
    proposal_id varchar(40),
    approval_id varchar(40)
);
CREATE INDEX audit_event_run_idx ON control.audit_event (run_id, event_id);

-- Append only, for every role including the owner.
CREATE FUNCTION control.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append only', TG_TABLE_NAME USING ERRCODE = 'insufficient_privilege';
END
$$;

CREATE TRIGGER audit_event_append_only BEFORE UPDATE OR DELETE ON control.audit_event
    FOR EACH ROW EXECUTE FUNCTION control.refuse_change();
CREATE TRIGGER proposal_append_only BEFORE UPDATE OR DELETE ON control.proposal
    FOR EACH ROW EXECUTE FUNCTION control.refuse_change();
CREATE TRIGGER escalation_append_only BEFORE UPDATE OR DELETE ON control.escalation
    FOR EACH ROW EXECUTE FUNCTION control.refuse_change();
CREATE TRIGGER executed_action_append_only BEFORE UPDATE OR DELETE ON control.executed_action
    FOR EACH ROW EXECUTE FUNCTION control.refuse_change();
