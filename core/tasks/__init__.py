"""Celery task infrastructure for the project.

Re-exports the base class and mixins so consumers can import from
``core.tasks`` directly.
"""

from core.tasks.base import Task


__all__: list[str] = [
    "Task",
]
