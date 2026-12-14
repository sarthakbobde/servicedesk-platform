"""auto ticket intake tables and columns

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-07 11:00:00
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade():
    op.add_column("ticket_type", sa.Column("intake_enabled", sa.Boolean(), server_default=sa.text("true"),
                                          nullable=False))
    op.add_column("ticket_type", sa.Column("llm_description", sa.Text(), nullable=True))

    op.create_table(
        "intake_field_rule",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ticket_type_id", sa.Integer(), nullable=False),
        sa.Column("field_key", sa.String(length=100), nullable=False),
        sa.Column("label", sa.String(length=200), nullable=False),
        sa.Column("data_type", sa.String(length=20), nullable=False),
        sa.Column("is_mandatory", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("enum_values", JSONType, nullable=True),
        sa.Column("prompt_hint", sa.Text(), nullable=True),
        sa.Column("sort_order", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.CheckConstraint("data_type in ('TEXT','NUMBER','DATE','BOOLEAN','ENUM')",
                           name="ck_intake_field_data_type"),
        sa.ForeignKeyConstraint(["ticket_type_id"], ["ticket_type.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("ticket_type_id", "field_key", name="uq_intake_field_rule"),
    )
    op.create_index("ix_intake_field_rule_ticket_type_id", "intake_field_rule", ["ticket_type_id"])

    op.create_table(
        "inbound_message",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=10), nullable=False),
        sa.Column("external_message_id", sa.String(length=300), nullable=True),
        sa.Column("in_reply_to", sa.String(length=300), nullable=True),
        sa.Column("parent_inbound_message_id", sa.Integer(), nullable=True),
        sa.Column("sender_email", sa.String(length=320), nullable=True),
        sa.Column("sender_display_name", sa.String(length=200), nullable=True),
        sa.Column("sender_user_id", sa.Integer(), nullable=True),
        sa.Column("subject", sa.Text(), nullable=True),
        sa.Column("body_raw", sa.Text(), nullable=False),
        sa.Column("body_masked", sa.Text(), nullable=False),
        sa.Column("pii_map", JSONType, nullable=True),
        sa.Column("payload", JSONType, nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("intent", sa.String(length=30), nullable=True),
        sa.Column("is_abusive", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("intent_confidence", sa.Numeric(5, 4), nullable=True),
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("ticket_type_id", sa.Integer(), nullable=True),
        sa.Column("priority_id", sa.Integer(), nullable=True),
        sa.Column("routing_confidence", sa.Numeric(5, 4), nullable=True),
        sa.Column("extracted_fields", JSONType, nullable=True),
        sa.Column("fields_ok", sa.Boolean(), nullable=True),
        sa.Column("missing_fields", JSONType, nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("review_reason", sa.String(length=30), nullable=True),
        sa.Column("reviewed_by_id", sa.Integer(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_note", sa.Text(), nullable=True),
        sa.Column("ticket_id", sa.Integer(), nullable=True),
        sa.Column("assessment_flags", JSONType, nullable=True),
        sa.Column("retain_until", sa.Date(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("source in ('EMAIL','CHATBOT','WEBHOOK')", name="ck_inbound_source"),
        sa.CheckConstraint(
            "status in ('RECEIVED','PROCESSING','AWAITING_INFO','DISCARDED','TICKET_CREATED',"
            "'LINKED_TO_TICKET','NEEDS_REVIEW','FAILED')",
            name="ck_inbound_status",
        ),
        sa.CheckConstraint(
            "intent is null or intent in ('VALID_ISSUE','SPAM','ADVERTISEMENT','PROMPT_INJECTION',"
            "'NOISE','UNCERTAIN')",
            name="ck_inbound_intent",
        ),
        sa.CheckConstraint(
            "review_reason is null or review_reason in ('UNCERTAIN_INTENT','ABUSIVE_VALID_INTENT',"
            "'UNKNOWN_SENDER','ROUTING_UNRESOLVED','LOW_CONFIDENCE','LLM_FAILED','ASSESSMENT_MISMATCH')",
            name="ck_inbound_review_reason",
        ),
        sa.ForeignKeyConstraint(["parent_inbound_message_id"], ["inbound_message.id"]),
        sa.ForeignKeyConstraint(["sender_user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"]),
        sa.ForeignKeyConstraint(["ticket_type_id"], ["ticket_type.id"]),
        sa.ForeignKeyConstraint(["priority_id"], ["priority.id"]),
        sa.ForeignKeyConstraint(["reviewed_by_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["ticket_id"], ["ticket.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source", "external_message_id", name="uq_inbound_source_ext"),
    )
    op.create_index("ix_inbound_message_in_reply_to", "inbound_message", ["in_reply_to"])
    op.create_index("ix_inbound_message_parent_inbound_message_id", "inbound_message",
                    ["parent_inbound_message_id"])
    op.create_index("ix_inbound_message_sender_user_id", "inbound_message", ["sender_user_id"])
    op.create_index("ix_inbound_message_project_id", "inbound_message", ["project_id"])
    op.create_index("ix_inbound_message_ticket_type_id", "inbound_message", ["ticket_type_id"])
    op.create_index("ix_inbound_message_status", "inbound_message", ["status"])
    op.create_index("ix_inbound_message_ticket_id", "inbound_message", ["ticket_id"])
    op.create_index("ix_inbound_status_received", "inbound_message", ["status", "received_at"])

    op.add_column("ticket", sa.Column("origin", sa.String(length=12), server_default=sa.text("'MANUAL'"),
                                     nullable=False))
    op.add_column("ticket", sa.Column("inbound_message_id", sa.Integer(), nullable=True))
    op.add_column("ticket", sa.Column("source_received_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("ticket", sa.Column("custom_fields", JSONType, nullable=True))
    op.create_check_constraint("ck_ticket_origin", "ticket", "origin in ('MANUAL','AUTOMATED')")
    op.create_foreign_key("fk_ticket_inbound_message_id", "ticket", "inbound_message",
                          ["inbound_message_id"], ["id"])
    op.create_index("ix_ticket_inbound_message_id", "ticket", ["inbound_message_id"])

    op.add_column("ticket_event", sa.Column("inbound_message_id", sa.Integer(), nullable=True))
    op.create_foreign_key("fk_ticket_event_inbound_message_id", "ticket_event", "inbound_message",
                          ["inbound_message_id"], ["id"])
    op.create_index("ix_ticket_event_inbound_message_id", "ticket_event", ["inbound_message_id"])

    op.add_column("notification", sa.Column("inbound_message_id", sa.Integer(), nullable=True))
    op.add_column("notification", sa.Column("channel", sa.String(length=10),
                                           server_default=sa.text("'IN_APP'"), nullable=False))
    op.add_column("notification", sa.Column("to_email", sa.String(length=320), nullable=True))
    op.add_column("notification", sa.Column("provider_message_id", sa.String(length=300), nullable=True))
    op.add_column("notification", sa.Column("delivery_status", sa.String(length=10), nullable=True))
    op.create_check_constraint("ck_notification_channel", "notification", "channel in ('IN_APP','EMAIL')")
    op.create_foreign_key("fk_notification_inbound_message_id", "notification", "inbound_message",
                          ["inbound_message_id"], ["id"])
    op.create_index("ix_notification_inbound_message_id", "notification", ["inbound_message_id"])
    op.create_index("ix_notification_provider_message_id", "notification", ["provider_message_id"])

    op.create_table(
        "llm_run",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("inbound_message_id", sa.Integer(), nullable=True),
        sa.Column("ticket_id", sa.Integer(), nullable=True),
        sa.Column("stage", sa.String(length=20), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("prompt_version", sa.String(length=100), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("request_payload", JSONType, nullable=False),
        sa.Column("response_payload", JSONType, nullable=True),
        sa.Column("finish_status", sa.String(length=20), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("error_text", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("retain_until", sa.Date(), nullable=False),
        sa.CheckConstraint("stage in ('CLASSIFY','EXTRACT','ASSESS')", name="ck_llm_run_stage"),
        sa.CheckConstraint(
            "finish_status in ('SUCCESS','INVALID_JSON','TIMEOUT','RATE_LIMITED','PROVIDER_ERROR','SAFETY_BLOCKED')",
            name="ck_llm_run_finish",
        ),
        sa.ForeignKeyConstraint(["inbound_message_id"], ["inbound_message.id"]),
        sa.ForeignKeyConstraint(["ticket_id"], ["ticket.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("inbound_message_id", "stage", "attempt_no", name="uq_llm_run_attempt"),
    )
    op.create_index("ix_llm_run_inbound_message_id", "llm_run", ["inbound_message_id"])
    op.create_index("ix_llm_run_ticket_id", "llm_run", ["ticket_id"])


def downgrade():
    op.drop_table("llm_run")
    op.drop_index("ix_notification_provider_message_id", table_name="notification")
    op.drop_index("ix_notification_inbound_message_id", table_name="notification")
    op.drop_constraint("fk_notification_inbound_message_id", "notification", type_="foreignkey")
    op.drop_constraint("ck_notification_channel", "notification", type_="check")
    op.drop_column("notification", "delivery_status")
    op.drop_column("notification", "provider_message_id")
    op.drop_column("notification", "to_email")
    op.drop_column("notification", "channel")
    op.drop_column("notification", "inbound_message_id")
    op.drop_index("ix_ticket_event_inbound_message_id", table_name="ticket_event")
    op.drop_constraint("fk_ticket_event_inbound_message_id", "ticket_event", type_="foreignkey")
    op.drop_column("ticket_event", "inbound_message_id")
    op.drop_index("ix_ticket_inbound_message_id", table_name="ticket")
    op.drop_constraint("fk_ticket_inbound_message_id", "ticket", type_="foreignkey")
    op.drop_constraint("ck_ticket_origin", "ticket", type_="check")
    op.drop_column("ticket", "custom_fields")
    op.drop_column("ticket", "source_received_at")
    op.drop_column("ticket", "inbound_message_id")
    op.drop_column("ticket", "origin")
    op.drop_table("inbound_message")
    op.drop_table("intake_field_rule")
    op.drop_column("ticket_type", "llm_description")
    op.drop_column("ticket_type", "intake_enabled")
