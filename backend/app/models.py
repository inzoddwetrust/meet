"""Tables of the backend."""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Base of every ORM model; its metadata is the target of migrations."""
