"""configurable intake check rules

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-11 17:20:00
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade():
    op.create_table(
        "intake_check_rule",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("scope_type", sa.String(length=10), nullable=False),
        sa.Column("scope_id", sa.Integer(), nullable=True),
        sa.Column("sort_order", sa.Integer(), server_default=sa.text("10"), nullable=False),
        sa.Column("code", sa.String(length=60), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("decision_type", sa.String(length=10), nullable=False),
        sa.Column("polarity", sa.String(length=10), server_default=sa.text("'INCLUDE'"), nullable=False),
        sa.Column("allow_override", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("config_json", JSONType, nullable=False),
        sa.Column("on_match_action", sa.String(length=20), server_default=sa.text("'CONTINUE'"), nullable=False),
        sa.Column("on_mismatch_action", sa.String(length=20), server_default=sa.text("'NEEDS_REVIEW'"),
                  nullable=False),
        sa.Column("review_reason_code", sa.String(length=40), nullable=True),
        sa.Column("overrides_rule_id", sa.Integer(), nullable=True),
        sa.Column("override_mode", sa.String(length=20), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by_id", sa.Integer(), nullable=True),
        sa.Column("updated_by_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("scope_type in ('GLOBAL','PROJECT','TEAM')", name="ck_check_rule_scope_type"),
        sa.CheckConstraint(
            "(scope_type='GLOBAL' AND scope_id IS NULL) OR (scope_type<>'GLOBAL' AND scope_id IS NOT NULL)",
            name="ck_check_rule_scope_id",
        ),
        sa.CheckConstraint("decision_type in ('BOOL','CHOICE')", name="ck_check_rule_decision_type"),
        sa.CheckConstraint("polarity in ('INCLUDE','EXCLUDE')", name="ck_check_rule_polarity"),
        sa.CheckConstraint(
            "on_match_action in ('CONTINUE','DISCARD','NEEDS_REVIEW','SET_FLAG')",
            name="ck_check_rule_on_match",
        ),
        sa.CheckConstraint(
            "on_mismatch_action in ('CONTINUE','DISCARD','NEEDS_REVIEW','SET_FLAG')",
            name="ck_check_rule_on_mismatch",
        ),
        sa.CheckConstraint(
            "override_mode is null or override_mode in "
            "('DISABLE','REPLACE_CONFIG','REPLACE_ACTIONS','REPLACE_ALL')",
            name="ck_check_rule_override_mode",
        ),
        sa.ForeignKeyConstraint(["overrides_rule_id"], ["intake_check_rule.id"]),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["updated_by_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_intake_check_rule_scope", "intake_check_rule",
                    ["scope_type", "scope_id", "is_active", "sort_order"])
    op.create_index("ix_intake_check_rule_overrides", "intake_check_rule", ["overrides_rule_id"])

    op.add_column("inbound_message", sa.Column("classification_outcome", sa.String(length=30), nullable=True))
    op.add_column("inbound_message", sa.Column("classification_flags", JSONType, nullable=True))
    op.add_column("inbound_message", sa.Column("classification_trace", JSONType, nullable=True))
    op.add_column("inbound_message", sa.Column("route_candidates", JSONType, nullable=True))
    op.add_column("inbound_message", sa.Column("route_passed", JSONType, nullable=True))
    op.alter_column("inbound_message", "review_reason", type_=sa.String(length=40), existing_type=sa.String(30))
    op.drop_constraint("ck_inbound_review_reason", "inbound_message", type_="check")
    op.create_check_constraint(
        "ck_inbound_review_reason",
        "inbound_message",
        "review_reason is null or review_reason in ("
        "'UNCERTAIN_INTENT','ABUSIVE_VALID_INTENT','UNKNOWN_SENDER','ROUTING_UNRESOLVED',"
        "'LOW_CONFIDENCE','LLM_FAILED','ASSESSMENT_MISMATCH','AMBIGUOUS_ROUTE','RULE_FAIL',"
        "'NO_CANDIDATE_PASSED','CHECK_ERROR','DOMAIN_BLOCKED')",
    )
    op.create_check_constraint(
        "ck_inbound_classification_outcome",
        "inbound_message",
        "classification_outcome is null or classification_outcome in "
        "('CONTINUE_EXTRACT','DISCARDED','NEEDS_REVIEW','FAILED')",
    )

    op.alter_column("llm_run", "stage", type_=sa.String(length=30), existing_type=sa.String(20))
    op.drop_constraint("ck_llm_run_stage", "llm_run", type_="check")
    op.create_check_constraint(
        "ck_llm_run_stage",
        "llm_run",
        "stage in ('CLASSIFY','EXTRACT','ASSESS','ROUTE','CLASSIFY_LOCKED') "
        "or stage like 'CLASSIFY_TEAM_%'",
    )


def downgrade():
    # New stages must be cleared before restoring the narrower check constraint.
    op.execute(
        "DELETE FROM llm_run WHERE stage IN ('ROUTE','CLASSIFY_LOCKED') "
        "OR stage LIKE 'CLASSIFY_TEAM_%'"
    )
    op.drop_constraint("ck_llm_run_stage", "llm_run", type_="check")
    op.create_check_constraint(
        "ck_llm_run_stage",
        "llm_run",
        "stage in ('CLASSIFY','EXTRACT','ASSESS')",
    )
    op.alter_column("llm_run", "stage", type_=sa.String(length=20), existing_type=sa.String(30))

    op.drop_constraint("ck_inbound_classification_outcome", "inbound_message", type_="check")
    op.drop_constraint("ck_inbound_review_reason", "inbound_message", type_="check")
    op.execute(
        "UPDATE inbound_message SET review_reason = NULL WHERE review_reason IN "
        "('AMBIGUOUS_ROUTE','RULE_FAIL','NO_CANDIDATE_PASSED','CHECK_ERROR','DOMAIN_BLOCKED')"
    )
    op.create_check_constraint(
        "ck_inbound_review_reason",
        "inbound_message",
        "review_reason is null or review_reason in ('UNCERTAIN_INTENT','ABUSIVE_VALID_INTENT',"
        "'UNKNOWN_SENDER','ROUTING_UNRESOLVED','LOW_CONFIDENCE','LLM_FAILED','ASSESSMENT_MISMATCH')",
    )
    op.alter_column("inbound_message", "review_reason", type_=sa.String(length=30), existing_type=sa.String(40))
    op.drop_column("inbound_message", "route_passed")
    op.drop_column("inbound_message", "route_candidates")
    op.drop_column("inbound_message", "classification_trace")
    op.drop_column("inbound_message", "classification_flags")
    op.drop_column("inbound_message", "classification_outcome")
    op.drop_index("ix_intake_check_rule_overrides", table_name="intake_check_rule")
    op.drop_index("ix_intake_check_rule_scope", table_name="intake_check_rule")
    op.drop_table("intake_check_rule")
