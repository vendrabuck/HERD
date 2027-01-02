"""Why ai-orchestrator's `POST /internal/classify-purpose` gave no classification: the
closed set of words its 429, 502, and 503 answers carry as `reason`, beside `detail`
(AI-PURPOSE-14).

Its one reader is reservations, which decides by the word whether the refusal belongs to
the reservation asked about, or says that nothing could be asked at all (RES-PURPOSE-6,
RES-PURPOSE-7). The status cannot say it: a 502 is an answer that cannot be used as well as
an error of the provider. A word added here needs its row in reservations'
`_OUTCOME_OF_REASON`, and a test there fails without one.
"""

from enum import StrEnum


class PurposeRefusal(StrEnum):
    # A model request of this ask was answered, or ran out of time.
    ANSWER_UNUSABLE = "answer_unusable"
    ANSWER_CUT = "answer_cut"
    MODEL_TIMEOUT = "model_timeout"
    # The owner's daily quota is spent: no model was asked, and it ends with the day.
    OWNER_QUOTA = "owner_quota"
    # The provider refused the request itself. That is this reservation's own (a prompt longer
    # than the context window) or everybody's (a setting the endpoint does not take), and the
    # status does not say which.
    REQUEST_REFUSED = "request_refused"
    # ai-orchestrator itself failed before it asked a model (its database, its connection
    # pool): nothing was spent, and nothing says that the reservation had a part in it.
    FAILED_BEFORE_ASKING = "failed_before_asking"
    # No model request of this ask was answered, for a reason no reservation has a part in.
    NOT_CONFIGURED = "not_configured"
    PROVIDER_UNREACHABLE = "provider_unreachable"
    PROVIDER_ERROR = "provider_error"
