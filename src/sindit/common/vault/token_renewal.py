"""Background renewal of the backend's HashiCorp Vault token (B9.8a,
decision 55).

The backend authenticates to HashiCorp Vault with one token from the
environment (``HASHICORP_TOKEN``). A periodic token expires unless it is
renewed within its period, and other tokens expire at the end of their TTL.
:class:`VaultTokenRenewer` reads the token's TTL with ``lookup_self`` and
renews it with ``renew_self`` once a fraction of that TTL has passed (the
renewal's answer has the next TTL), in a
daemon thread that the app starts at startup and stops at shutdown. A token
that cannot be renewed or does not expire is left alone. Nothing here logs
the token or Vault's answers (they hold the token and its accessor); a
failure is logged with ``log_error`` (types and HTTP status only).
"""

import threading
import time

from sindit.util.log import log_error, logger

# Renew once this fraction of the token's remaining TTL has passed: right
# after a renewal the TTL is the token's period (or its TTL increment), so a
# periodic token is renewed twice per period.
RENEW_FRACTION = 0.5
# Never wait less than this between two renewals, so a token whose TTL can no
# longer grow (its maximum TTL is near) is not renewed in a busy loop. Short:
# a longer floor would let a token with little TTL left expire meanwhile.
MIN_WAIT = 1.0
# Waits after 1, 2, 3, ... failures in a row (the last one repeats), each
# shortened to a fraction of the TTL left, as far as it is known.
RETRY_DELAYS = (5.0, 15.0, 30.0, 60.0)
# How long stop() waits for the thread (it may be in a request to Vault).
STOP_TIMEOUT = 5.0


class VaultTokenRenewer:
    """Renews the token of an ``hvac.Client`` in the background.

    :meth:`start` starts a daemon thread (again after :meth:`stop`), which
    calls :meth:`step` until it returns ``None`` or :meth:`stop` is called.
    """

    def __init__(
        self,
        client,
        *,
        fraction: float = RENEW_FRACTION,
        min_wait: float = MIN_WAIT,
        retry_delays: tuple[float, ...] = RETRY_DELAYS,
        clock=time.monotonic,
    ):
        self._client = client
        self._fraction = fraction
        self._min_wait = min_wait
        self._retry_delays = retry_delays
        self._clock = clock
        self._lock = threading.Lock()
        # One step at a time: a thread stopped during a request to Vault may
        # still finish its step after a new thread has started (B9.8a).
        self._step_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        # Whether the next step renews (the first one only looks up the TTL).
        self._renew_due = False
        self._failures = 0
        # When the token expires (clock time), from the last TTL read.
        self._expires_at: float | None = None
        self._left_alone_logged = False

    def start(self) -> None:
        """Start the renewal thread unless one runs and is not stopping.

        A thread still in a request to Vault after :meth:`stop` gave up
        waiting for it ends after that request; a new one is started."""
        with self._lock:
            if (
                self._thread is not None
                and self._thread.is_alive()
                and not self._stop.is_set()
            ):
                return
            self._stop = stop = threading.Event()
            self._thread = threading.Thread(
                target=self._run,
                args=(stop,),
                name="vault-token-renewal",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = STOP_TIMEOUT) -> None:
        """Stop the renewal thread and wait up to *timeout* seconds for it."""
        with self._lock:
            self._stop.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def _run(self, stop: threading.Event) -> None:
        with self._step_lock:
            if stop.is_set():
                return
            # Time has passed since an earlier thread's steps: look up first.
            self._renew_due = False
            self._failures = 0
        while not stop.is_set():
            delay = self.step()
            if delay is None or stop.wait(delay):
                return

    def step(self) -> float | None:
        """Renew the token if a renewal is due, else look up its TTL. Return
        the seconds to wait before the next step, or ``None`` when the token
        is left alone (not renewable, or no expiry)."""
        with self._step_lock:
            return self._step()

    def _step(self) -> float | None:
        token = self._client.auth.token
        ttl = None
        try:
            if self._renew_due:
                answer = token.renew_self()
                logger.debug("HashiCorp Vault token renewed")
                # The renewal's answer has the new TTL; a lookup only if not.
                auth = answer.get("auth") if isinstance(answer, dict) else None
                if isinstance(auth, dict) and float(auth.get("lease_duration") or 0):
                    ttl = float(auth["lease_duration"])
                    renewable = bool(auth.get("renewable"))
            if ttl is None:
                data = token.lookup_self()["data"]
                ttl = float(data.get("ttl") or 0)
                renewable = bool(data.get("renewable"))
        except Exception as e:  # noqa: BLE001 - hvac and requests raise various
            self._failures += 1
            log_error(
                "HashiCorp Vault token renewal failed (attempt %d), retried",
                e,
                self._failures,
            )
            return self._retry_delay()
        self._failures = 0
        if ttl <= 0 or not renewable:
            self._log_left_alone(ttl, renewable)
            return None
        self._renew_due = True
        self._expires_at = self._clock() + ttl
        return self._wait_within(ttl)

    def _wait_within(self, ttl: float) -> float:
        """A fraction of *ttl*, at least the minimum wait unless that would
        reach the expiry."""
        wait = max(self._min_wait, ttl * self._fraction)
        return wait if wait < ttl else ttl * self._fraction

    def _retry_delay(self) -> float:
        delay = self._retry_delays[min(self._failures, len(self._retry_delays)) - 1]
        if self._expires_at is not None:
            left = self._expires_at - self._clock()
            if left > 0:
                delay = min(delay, self._wait_within(left))
        return delay

    def _log_left_alone(self, ttl: float, renewable: bool) -> None:
        if self._left_alone_logged:
            return
        self._left_alone_logged = True
        if ttl <= 0:
            logger.info("HashiCorp Vault token does not expire; it is not renewed")
        else:
            logger.info(
                "HashiCorp Vault token is not renewable; it expires in %d s", ttl
            )
