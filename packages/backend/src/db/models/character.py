"""Character profile and live state ORM models."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Boolean, Float, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column, relationship
from uuid6 import uuid7

from src.db.base import Base


class Character(Base):
    """Static character profile imported from character card YAML."""

    __tablename__ = "characters"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    name: Mapped[str] = mapped_column(String(100))
    age: Mapped[int | None] = mapped_column(Integer)
    occupation: Mapped[str | None] = mapped_column(String(100))
    traits: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    backstory: Mapped[str | None] = mapped_column(Text)
    avatar_url: Mapped[str | None] = mapped_column(String(500))
    voice_preset: Mapped[str | None] = mapped_column(String(100))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), server_default="now()")
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default="now()",
        onupdate=func.now(),
    )

    state: Mapped["CharacterState | None"] = relationship(back_populates="character", uselist=False)


class CharacterState(Base):
    """Authoritative character state stored in PostgreSQL and projected to Redis cache."""

    __tablename__ = "character_states"

    character_id: Mapped[UUID] = mapped_column(ForeignKey("characters.id", ondelete="CASCADE"), primary_key=True)
    location: Mapped[str | None] = mapped_column(String(50))
    stamina: Mapped[int] = mapped_column(Integer, default=80)
    satiety: Mapped[int] = mapped_column(Integer, default=60)
    mood: Mapped[str | None] = mapped_column(String(20))
    mood_valence: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    mood_arousal: Mapped[float] = mapped_column(Float, default=0.35, nullable=False)
    money: Mapped[int] = mapped_column(Integer, default=500)
    inventory: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    current_action: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    action_ends_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    phone_battery: Mapped[int] = mapped_column(Integer, default=75)
    social_energy: Mapped[int] = mapped_column(Integer, default=60)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default="now()",
        onupdate=func.now(),
    )

    character: Mapped[Character] = relationship(back_populates="state")

    __table_args__ = (Index("idx_char_states_location", "location", postgresql_where="location IS NOT NULL"),)
