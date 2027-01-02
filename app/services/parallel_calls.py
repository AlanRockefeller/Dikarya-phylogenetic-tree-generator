"""Run one slow network call beside the code that will need its answer.

Alan 12/31/26 - A MycoMap import asked four things one after another and waited
11-13 seconds, most of it for the type-specimen search, which needs nothing but
the BLAST id. A call started here runs on its own daemon thread, so an import
that ends early never waits for it. Its log lines carry the starting thread's
context (request, user, job); it has no Flask request or app context.
"""

import threading

from app.services.log_context import in_current_log_context


class ParallelCall:
    """``ParallelCall(fn, *args, **kwargs).result()`` is ``fn(*args, **kwargs)``."""

    def __init__(self, fn, *args, **kwargs):
        self._value = None
        self._error = None
        self._done = threading.Event()
        call = in_current_log_context(fn)

        def run():
            try:
                self._value = call(*args, **kwargs)
            except BaseException as exc:  # raised again in result()
                self._error = exc
            finally:
                self._done.set()

        try:
            threading.Thread(target=run, name=f"parallel-{getattr(fn, '__name__', 'call')}",
                             daemon=True).start()
        except RuntimeError:  # no thread to be had: do it here, as before
            run()

    def result(self, timeout=None):
        """The call's value, or its exception. TimeoutError if it is still running."""
        if not self._done.wait(timeout):
            raise TimeoutError("the parallel call has not finished")
        if self._error is not None:
            raise self._error
        return self._value
