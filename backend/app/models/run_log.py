from datetime import UTC, datetime

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class RunLog(Base):
    """What one run did, node by node, and what its code printed. The run's own
    line is in run_history; this is kept for a flow's latest runs only."""
    __tablename__ = "run_logs"

    run_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    flow_id: Mapped[str] = mapped_column(String(36), index=True)
    actor: Mapped[str | None] = mapped_column(String(128))        # user | agent:<name>
    results: Mapped[str | None] = mapped_column(Text)             # JSON list, one per node
    output: Mapped[str | None] = mapped_column(Text)              # JSON: node id → printed text
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
