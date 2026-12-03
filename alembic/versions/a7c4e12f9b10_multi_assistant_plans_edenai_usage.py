"""multi_assistant_plans_edenai_usage

Revision ID: a7c4e12f9b10
Revises: 9e0b589b4b28
Create Date: 2026-12-01 22:05:00.000000

"""
from collections.abc import Sequence
from datetime import UTC, datetime
import uuid

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c4e12f9b10"
down_revision: str | Sequence[str] | None = "9e0b589b4b28"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Adiciona tabela plans, suporte multi-assistente em assistant_configs e usage_counters."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    now_dt = datetime.now(UTC)

    # 1. Tabela de Planos
    op.create_table(
        "plans",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("code", sa.String(length=50), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("price_cents", sa.Integer(), nullable=False),
        sa.Column("max_assistants", sa.Integer(), nullable=False),
        sa.Column("billing_cycle_days", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_plans_code"), "plans", ["code"], unique=True)

    single_plan_id = str(uuid.uuid4())
    duo_plan_id = str(uuid.uuid4())
    plans_tbl = sa.table(
        "plans",
        sa.column("id", sa.String),
        sa.column("code", sa.String),
        sa.column("display_name", sa.String),
        sa.column("price_cents", sa.Integer),
        sa.column("max_assistants", sa.Integer),
        sa.column("billing_cycle_days", sa.Integer),
        sa.column("is_active", sa.Boolean),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )
    op.bulk_insert(
        plans_tbl,
        [
            {
                "id": single_plan_id,
                "code": "single",
                "display_name": "Plano 1 Assistente",
                "price_cents": 1990,
                "max_assistants": 1,
                "billing_cycle_days": 30,
                "is_active": True,
                "created_at": now_dt,
            },
            {
                "id": duo_plan_id,
                "code": "duo",
                "display_name": "Plano 2 Assistentes",
                "price_cents": 3590,
                "max_assistants": 2,
                "billing_cycle_days": 30,
                "is_active": True,
                "created_at": now_dt,
            },
        ],
    )

    # 2. Adiciona plan_id em tenants e faz backfill para "single"
    with op.batch_alter_table("tenants") as batch_op:
        batch_op.add_column(sa.Column("plan_id", sa.String(length=36), nullable=True))
        batch_op.create_index(op.f("ix_tenants_plan_id"), ["plan_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_tenants_plan_id_plans", "plans", ["plan_id"], ["id"], ondelete="SET NULL"
        )

    op.execute(
        sa.text("UPDATE tenants SET plan_id = :pid WHERE plan_id IS NULL").bindparams(
            pid=single_plan_id
        )
    )

    # 3. Adiciona plan_id em payments
    with op.batch_alter_table("payments") as batch_op:
        batch_op.add_column(sa.Column("plan_id", sa.String(length=36), nullable=True))
        batch_op.create_index(op.f("ix_payments_plan_id"), ["plan_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_payments_plan_id_plans", "plans", ["plan_id"], ["id"], ondelete="SET NULL"
        )

    # 4. Relaxa constraint 1:1 de assistant_configs e adiciona slot_index / is_active
    existing_ac_indexes = {idx["name"] for idx in inspector.get_indexes("assistant_configs")}
    with op.batch_alter_table("assistant_configs") as batch_op:
        if "ix_assistant_configs_tenant_id" in existing_ac_indexes:
            batch_op.drop_index("ix_assistant_configs_tenant_id")
        batch_op.add_column(
            sa.Column("slot_index", sa.Integer(), server_default="1", nullable=False)
        )
        batch_op.add_column(
            sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False)
        )
        batch_op.create_index("ix_assistant_configs_tenant_id", ["tenant_id"], unique=False)
        batch_op.create_unique_constraint("uq_assistant_tenant_slot", ["tenant_id", "slot_index"])

    op.execute(sa.text("UPDATE assistant_configs SET slot_index = 1, is_active = :val").bindparams(val=True))

    # 5. Garante saas_settings caso banco tenha sido criado apenas via Alembic
    if not inspector.has_table("saas_settings"):
        op.create_table(
            "saas_settings",
            sa.Column("key", sa.String(length=100), nullable=False),
            sa.Column("value", sa.Text(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("key"),
        )

    # 6. Tabela de contadores de uso (controle Eden AI por ciclo)
    op.create_table(
        "usage_counters",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("tenant_id", sa.String(length=36), nullable=False),
        sa.Column("assistant_id", sa.String(length=36), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("requests_count", sa.Integer(), nullable=False),
        sa.Column("tokens_estimated", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["assistant_id"], ["assistant_configs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("assistant_id", "period_start", "period_end", name="uq_usage_assistant_period"),
    )
    op.create_index(op.f("ix_usage_counters_assistant_id"), "usage_counters", ["assistant_id"], unique=False)
    op.create_index(op.f("ix_usage_counters_tenant_id"), "usage_counters", ["tenant_id"], unique=False)


def downgrade() -> None:
    """Reverte schema multi-assistente, usage_counters e plans preservando slot 1."""
    op.drop_index(op.f("ix_usage_counters_tenant_id"), table_name="usage_counters")
    op.drop_index(op.f("ix_usage_counters_assistant_id"), table_name="usage_counters")
    op.drop_table("usage_counters")

    # Mantém apenas slot 1 antes de restaurar o índice unique(tenant_id)
    op.execute(sa.text("DELETE FROM assistant_configs WHERE slot_index > 1"))
    with op.batch_alter_table("assistant_configs") as batch_op:
        batch_op.drop_constraint("uq_assistant_tenant_slot", type_="unique")
        batch_op.drop_index("ix_assistant_configs_tenant_id")
        batch_op.drop_column("is_active")
        batch_op.drop_column("slot_index")
        batch_op.create_index("ix_assistant_configs_tenant_id", ["tenant_id"], unique=True)

    with op.batch_alter_table("payments") as batch_op:
        batch_op.drop_constraint("fk_payments_plan_id_plans", type_="foreignkey")
        batch_op.drop_index(op.f("ix_payments_plan_id"))
        batch_op.drop_column("plan_id")

    with op.batch_alter_table("tenants") as batch_op:
        batch_op.drop_constraint("fk_tenants_plan_id_plans", type_="foreignkey")
        batch_op.drop_index(op.f("ix_tenants_plan_id"))
        batch_op.drop_column("plan_id")

    op.drop_index(op.f("ix_plans_code"), table_name="plans")
    op.drop_table("plans")
