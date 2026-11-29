"""Base class for all Celery tasks in the project.

Exposes :class:`Task`, an abstract ``celery.Task`` subclass that provides:

* Automatic retry with exponential backoff on **retryable** failures.
  Retryability is decided by the exception itself, via the
  :attr:`~core.exceptions.base.BaseAppException.is_retryable` flag — not
  by a hard-coded list of exception types. This lets each error
  definition declare its own retry semantics (e.g. ``DatabaseError`` is
  retryable, ``BusinessError`` is not), and keeps the base task free of
  knowledge about every concrete category.
* Domain-error awareness: any :class:`~core.exceptions.base.BaseAppException`
  with ``is_retryable=False`` is treated as a *permanent* failure and is
  **not** retried — retrying would not change the outcome (e.g. "user
  not found", "invalid verification code", "insufficient permissions").
* A single ``run_task()`` hook that subclasses implement, keeping the
  Celery plumbing (retry, error classification) in one place.

Subclasses should override :meth:`run_task`, not :meth:`run`.
"""

from abc import ABC, abstractmethod
from typing import Any, Generic, TypeVar

from celery import Task as CTask
from celery.exceptions import Ignore, MaxRetriesExceededError, Retry

from core.exceptions.base import BaseAppException


ReturnType = TypeVar("ReturnType")


class Task(ABC, CTask, Generic[ReturnType]):
    """Abstract base class for all project Celery tasks.

    Subclasses must set :attr:`name` (the task's dotted path) and
    implement :meth:`run_task`. They should **not** override
    :meth:`run` — the base class owns retry and error classification.

    Retry policy:

    * **Permanent** — any :class:`~core.exceptions.base.BaseAppException`
      with ``is_retryable=False`` (the default for most categories:
      ``BusinessError``, ``ValidationError``, ``DomainError``,
      ``AuthError``, ``HttpError``, ``AppError``, ...) is logged and the
      task is marked as ignored. No retry is attempted.
    * **Retryable** — any :class:`~core.exceptions.base.BaseAppException`
      with ``is_retryable=True`` (e.g. ``DatabaseError``,
      ``ExternalError``, ``SystemError`` when their definitions declare
      it) is retried with exponential backoff, up to :attr:`max_retries`.
    * **Unknown** — any non-``BaseAppException`` exception is treated as
      retryable: it likely stems from infrastructure (network, disk,
      memory) that a retry may resolve. If a specific unknown exception
      is known to be permanent, catch it inside :meth:`run_task` and
      re-raise it as a ``BaseAppException`` with ``is_retryable=False``.

    Attributes:
        max_retries: Maximum number of retry attempts. Defaults to 3.
        retry_backoff: Base delay (seconds) for exponential backoff.
            Defaults to 60 (i.e. 60s, 120s, 240s, ...).
        retry_backoff_max: Maximum delay between retries. Defaults to 600.
        retry_jitter: Whether to add random jitter to backoff. Defaults
            to ``True`` — prevents thundering-herd retries.
        acks_late: Acknowledge the message only after the task completes.
            Defaults to ``True`` — a crashed worker will not silently
            lose the task.
        reject_on_worker_lost: Requeue the task if the worker dies.
            Defaults to ``True`` — combined with ``acks_late``, this
            gives at-least-once delivery.
    """

    max_retries: int = 3
    retry_backoff: int = 60
    retry_backoff_max: int = 600
    retry_jitter: bool = True
    acks_late: bool = True
    reject_on_worker_lost: bool = True

    # Subclasses may override to customise the log level for retries.
    retry_log_level: str = "warning"

    def run(self, *args: Any, **kwargs: Any) -> ReturnType | None:
        """Celery entry point.

        Wraps :meth:`run_task` with retry and error classification. Do
        **not** override this method in subclasses; override
        :meth:`run_task` instead.

        Classification order:

        1. :class:`~celery.exceptions.Retry` — re-raised untouched, so
           Celery's retry machinery can process it.
        2. :class:`~celery.exceptions.MaxRetriesExceededError` — the
           retry budget is exhausted; the task is marked as ignored.
        3. :class:`~core.exceptions.base.BaseAppException` — retried if
           ``exc.is_retryable`` is ``True``, otherwise ignored.
        4. Any other ``Exception`` — treated as retryable (unknown
           infrastructure failures).

        Args:
            *args: Positional arguments forwarded to :meth:`run_task`.
            **kwargs: Keyword arguments forwarded to :meth:`run_task`.

        Returns:
            The value returned by :meth:`run_task`, or ``None`` if the
            task was retried or failed permanently.
        """
        try:
            result = self.run_task(*args, **kwargs)
        except Retry:
            # Re-raise Celery's retry signal untouched.
            raise
        except MaxRetriesExceededError as exc:
            raise Ignore() from exc
        except BaseAppException as exc:
            if exc.is_retryable:
                raise self.retry(exc=exc) from exc
            raise Ignore() from exc
        except Exception as exc:
            # Unknown failure: treat as transient — it likely stems from
            # infrastructure (network, disk, memory) that a retry may
            # resolve. If a specific unknown exception is known to be
            # permanent, add it to a subclass's ``_permanent_exceptions``
            # or handle it inside ``run_task``.
            raise self.retry(exc=exc) from exc
        else:
            return result

    @abstractmethod
    def run_task(self, *args: Any, **kwargs: Any) -> ReturnType:
        """Implement the task's actual work here.

        Subclasses **must** override this method. The base class handles
        retry and error classification.

        Whether the task is retried on failure is decided by the
        exception raised here:

        * Raise a :class:`~core.exceptions.base.BaseAppException` with
          ``is_retryable=False`` (e.g. ``BusinessError``,
          ``ValidationError``, ``DomainError``) for **permanent**
          failures. The task will be ignored, not retried.
        * Raise a :class:`~core.exceptions.base.BaseAppException` with
          ``is_retryable=True`` (e.g. ``DatabaseError``,
          ``ExternalError``, ``SystemError`` when their definitions
          declare it) for **retryable** failures. The task will be
          retried with exponential backoff.
        * Raise any other exception for an unknown failure. It is
          treated as retryable.

        Args:
            *args: Positional arguments from the Celery message.
            **kwargs: Keyword arguments from the Celery message.

        Returns:
            The task's result, which Celery stores in the result backend.

        Raises:
            BusinessError: On a permanent, domain-level failure.
            ValidationError: Same as ``BusinessError`` — permanent.
            DomainError: Same — permanent.
            DatabaseError: On a retryable database failure.
            ExternalError: On a retryable external-service failure.
            SystemError: On a retryable system failure.
            Exception: Any other exception is treated as retryable.
        """
