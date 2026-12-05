from datetime import UTC, datetime

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class FlowState(Base):
    """Values a flow keeps between runs (get_state / set_state in node code),
    e.g. the watermark of an incremental load. Written only by runs that succeed."""
    __tablename__ = "flow_state"

    project_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    flow_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    value: Mapped[str] = mapped_column(Text)                      # JSON, dates tagged (app.engine.flow_state)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC).replace(tzinfo=None))
