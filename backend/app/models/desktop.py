"""Desktop automation settings and least-privilege grants (per user).

Nothing is allowed by default: desktop automation is off until the user turns it on, no folder is
readable until the user adds it, and an application can only be controlled after the user authorizes it
(in Settings, or with "Always allow" on the in-task permission request).
"""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def _uuid() -> str:
    return str(uuid.uuid4())


class DesktopSettings(Base):
    __tablename__ = "desktop_settings"

    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # Screenshots of an app window may be sent to the AI provider only with this switch on.
    allow_visual_fallback: Mapped[bool] = mapped_column(Boolean, default=False)
    # Document text may be sent to the AI provider (e.g. to summarise a PDF) — asked per task when off.
    allow_document_ai: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class FolderGrant(Base):
    __tablename__ = "desktop_folder_grants"
    __table_args__ = (UniqueConstraint("user_id", "path", name="uq_folder_grant_user_path"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    path: Mapped[str] = mapped_column(Text)
    label: Mapped[str] = mapped_column(String(200), default="")
    can_read: Mapped[bool] = mapped_column(Boolean, default=True)
    can_write: Mapped[bool] = mapped_column(Boolean, default=False)
    can_delete: Mapped[bool] = mapped_column(Boolean, default=False)
    can_share: Mapped[bool] = mapped_column(Boolean, default=False)   # attach / upload / send
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AppGrant(Base):
    __tablename__ = "desktop_app_grants"
    __table_args__ = (UniqueConstraint("user_id", "app_id", name="uq_app_grant_user_app"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    app_id: Mapped[str] = mapped_column(String(500))
    name: Mapped[str] = mapped_column(String(300), default="")
    uses: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
