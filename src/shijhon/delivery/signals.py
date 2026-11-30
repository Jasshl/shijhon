"""What an attempt at an add-on ends with besides audio: the exceptions routing passes
along (no audio, a link that broke, a failure, a timeout, a wait at the add-on's limits,
a cooldown, a refusal), and how they are classed.
"""

from __future__ import annotations


class NoSource(Exception):
    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons) or "no enabled source")
        self.reasons = reasons


class PinBroken(Exception):
    """The pinned representation is gone and the request is not at byte zero."""


class _Reacquire(Exception):
    """A continuing DASH request now needs its own upstream admission."""

    def __init__(self, reason: str, *, resolve: bool = False) -> None:
        super().__init__(reason)
        self.resolve = resolve


class _Changed(Exception):
    """Expired or changed representation; ``status``: the link's HTTP answer (403, 410,
    412), None when it served another file."""

    waited = 0.0  # seconds its request waited at the add-on's limits: not its time

    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason)
        self.status = status


class _Failed(Exception):
    waited = 0.0  # seconds its request waited at the add-on's limits: not its time


class _TimedOut(_Failed):
    pass


class _Paced(_TimedOut):
    """The request's time ran out while it waited for its turn at the add-on's limits (its
    requests a second, its audio openings at once) - or after it had waited there for
    more than a moment, which the add-on then did not have: a timeout for the routing, and
    nothing the add-on did - not its failure, nothing toward a cooldown or among its
    recorded attempts, and a client's retry asks it again."""


class _Joining(_TimedOut):
    """The attempt's time ran out while its DASH link was being joined, and the join goes
    on (up to the client's wait cap) or has just kept its file: a timeout as any other for
    the routing - but the link is kept, and a client's retry asks that add-on again, so that
    it gets the joined file at once or waits for the same join. ``again``: an earlier
    request's time ran out on the same join (a primary's timeout counts once a join)."""

    def __init__(self, reason: str, *, again: bool = False) -> None:
        super().__init__(reason)
        self.again = again


class _Preparing(_TimedOut):
    """The add-on was still preparing the song (an HTTP 503 with a ``Retry-After``): not
    ready in time. It is recorded among its attempts, as one without audio; no error, and no
    failure for the song that a client's retry - or a routing that continues this one -
    would pass the add-on over for: by then the song may be ready. ``waited_out``: the
    attempt waited for it until its time ran out (or until less was left than the next
    wait) - a timeout for the routing (an attempt used, a primary's timeout); else its first
    answer named a longer time than was left, and the routing moved on at once (no attempt
    used, nothing toward the primary's timeouts)."""

    def __init__(self, reason: str, *, waited_out: bool) -> None:
        super().__init__(reason)
        self.waited_out = waited_out


class _SignIn(_Failed):
    """The add-on said its operator must sign in again (``needs_sign_in``): no error of its
    own - it is passed over for a while, and shown as needing sign-in."""


class _Cooling(_Failed):
    """The source was not asked: it answered "too many requests" a while ago, and the time it
    named has not passed. Nothing it failed at now: no failure of its own, no attempt
    used - the routing goes on to the next source."""


class _Limited(_Failed):
    """The source answered "too many requests" (its lookup, its link, its audio): a failed
    attempt as any other for the routing, and it is left alone for its ``Retry-After`` -
    but nothing about the song: a background preparation asks it again after that time."""


class _Error(_Failed):
    """The source answered with an error (an HTTP 5xx), a malformed answer, or not at all
    (no connection, an unexpected failure): counted toward its cooldown, unlike a
    timeout, a refusal or a miss."""


class _Left(Exception):
    """A request left another request's link: that request's race went on without it."""


class _Other(Exception):
    """Another request's link turned out to link another file than the one a continuing
    play started with: not that play's (the link itself is fine and stays)."""


class _Wrong(_Failed):
    """The source delivered another recording: its length is not the catalog's."""


class _Unusable(_Failed):
    """The link's audio is not for playing, and nothing went wrong at the add-on: a DASH
    manifest of a kind Shijhon does not play (live, protected, another codec, too large),
    or a preview. Like another recording it uses no attempt and counts toward no cooldown;
    unlike one it is not remembered: the add-on is asked again after the retry window."""


class _Refused(_Failed):
    """The request refused the audio (``Deliverer.open``'s ``accept``: below the listener's
    minimum quality, say), and nothing went wrong at the add-on: like another recording it
    uses no attempt and counts toward no cooldown - but the link stays (it may do for
    another request), nothing is remembered, and a client's retry asks the add-on again."""


class _Missing(Exception):
    """The source does not have the track (not counted as an attempt). ``absent``: it said
    so (not found), rather than refusing or lacking the resource."""

    waited = 0.0  # seconds its request waited at the add-on's limits: not its time

    def __init__(self, reason: str, *, absent: bool = False) -> None:
        super().__init__(reason)
        self.absent = absent


class _Shared(NoSource):
    """The answer of another request's failed routing of the song, shared."""


def _paced(exc: BaseException) -> bool:
    """The request's time ran out at the add-on's limits, not at the add-on."""
    return isinstance(exc, _Paced)


def _spared(exc: BaseException) -> bool:
    """Nothing the add-on did: it never had the request's time (``_Paced``), was not
    asked (``_Cooling``), the request refused its audio by its own terms (``_Refused``),
    or its operator must sign in again (``_SignIn``) - no attempt of its own to measure,
    and no failure for the song that a client's retry would skip it for."""
    return isinstance(exc, (_Paced, _Cooling, _Refused, _SignIn))


def _unfinished(exc: BaseException) -> bool:
    """No failure for the song that a client's retry would skip the add-on for: nothing it
    did (``_spared``), it is still joining the song's DASH link (``_Joining``), or it was
    still preparing the song (``_Preparing``)."""
    return _spared(exc) or isinstance(exc, (_Joining, _Preparing))


def _kept(exc: BaseException) -> bool:
    """The link stays: its audio was not asked for in time (``_Paced``), its DASH join
    goes on (``_Joining``), or the request refused its audio by its own terms
    (``_Refused``: it may do for another)."""
    return isinstance(exc, (_Paced, _Joining, _Refused))
