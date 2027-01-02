"""What a log line says of a text that a driver, its package, or a reader of either wrote.

THE owner of one rule (CFG-SBX-13): a log record of this service holds the CLASS of the
failure and the LENGTH of such a text, never the text. Such a text is what a driver
method returned, what its process wrote to stdout and stderr, the message of an
exception it raised, a file of its package, and the message of an exception that a
reader of its answer or of its package raised. A log call that has one at hand passes it
through a function of this module; `tests/unit/test_driver_text_in_logs.py` reads every
log call of the service and fails on one it does not know.

Nothing here decides what a run row stores or what a route answers.
"""

import errno


def length_told(text: object) -> str:
    """How long `text` is: `no text`, `1 character`, `5049 characters`.

    Anything but a string is told as `no text`: a driver's message, output, and answer
    are strings wherever they reach a log call.
    """
    length = len(text) if isinstance(text, str) else 0
    if length == 0:
        return "no text"
    return "1 character" if length == 1 else f"{length} characters"


def failure_told(exc: BaseException) -> str:
    """The class of `exc` and the length of its message: `ValueError, 42 characters`.

    Two numbers an exception carries beside its message are told too: the errno of an
    `OSError`, by its name (`OSError ENOSPC, 31 characters`), and the line of a
    `SyntaxError` (`SyntaxError on line 3, 27 characters`). An exception whose message
    cannot be built is told as having no text.
    """
    try:
        message = str(exc)
    except Exception:
        message = ""
    name = type(exc).__name__
    if isinstance(exc, OSError) and exc.errno in errno.errorcode:
        name = f"{name} {errno.errorcode[exc.errno]}"
    elif isinstance(exc, SyntaxError) and isinstance(exc.lineno, int):
        name = f"{name} on line {exc.lineno}"
    return f"{name}, {length_told(message)}"


def returned_failure_told(result: dict | None, error: str | None) -> str | None:
    """`error`, the error of a failed driver call, as a log line holds it.

    `result` is the sandbox's result of the call, None when the call raised in the
    service. A call that ended in its child (`success` true) failed by what its method
    returned, so `error` is the method's own and is told by its length. Every other
    `error` is text the service wrote (`driver raised <ClassName>`, an exit status, a
    timeout) and is returned as it is.
    """
    if result is None or not result.get("success"):
        return error
    output = result.get("output")
    own = output.get("error") if isinstance(output, dict) else None
    if not own:
        return error
    return f"driver reported failure, its error has {length_told(error)}"
