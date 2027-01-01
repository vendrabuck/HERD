"""Request and answer of a proposed template (ADR 0020, issue #2622).

The answer has no key for a driver or a default, and a field's `secret` is true or null: it
has no way to say that a field holds no secret. Every text in it is the assistant's.
"""

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.device_plan import TEXT_MAX_LENGTH, Mark
from app.services.device_plan_proposal import FieldKind, TemplateProposal, secret_beforehand


class TemplateProposalRequest(BaseModel):
    text: str = Field(min_length=1, max_length=TEXT_MAX_LENGTH)


class ProposedChoice(BaseModel):
    value: str
    marks: list[Mark]


class ProposedField(BaseModel):
    key: str
    label: str
    type: FieldKind
    required: bool
    options: list[ProposedChoice] | None
    secret: Literal[True] | None = Field(
        description="True: surely ask for it as a secret, by its kind or its name. Null: open; "
        "the person has to say whether the field holds a password or another secret."
    )


class ProposedSection(BaseModel):
    name: str
    fields: list[ProposedField]


class ProposalMarks(BaseModel):
    """What to look at in the four texts; empty for one that is not given."""

    name: list[Mark]
    vendor: list[Mark]
    model: list[Mark]
    part_number: list[Mark]


class TemplateProposalResponse(BaseModel):
    """A structure to correct. HERD has stored nothing of it."""

    name: str | None
    vendor: str | None
    model: str | None
    part_number: str | None
    description: str | None
    marks: ProposalMarks
    sections: list[ProposedSection]
    explanation: str = Field(description="The assistant's own words, shown as its words.")
    masked_lines: list[int] = Field(
        description="Lines of the text, from 1, that the assistant got only in part."
    )


def proposal_response(proposal: TemplateProposal) -> TemplateProposalResponse:
    answer = proposal.answer
    given = answer.model_dump(include={"name", "vendor", "model", "part_number"})
    sections = [
        ProposedSection(
            name=section.name,
            fields=[
                ProposedField(
                    key=field.key,
                    label=field.label,
                    type=field.type,
                    required=field.required,
                    options=None
                    if field.options is None
                    else [
                        ProposedChoice(value=option, marks=proposal.marks(option))
                        for option in field.options
                    ],
                    secret=secret_beforehand(field),
                )
                for field in section.fields
            ],
        )
        for section in answer.sections
    ]
    return TemplateProposalResponse(
        **given,
        description=answer.description,
        marks=ProposalMarks(**{key: proposal.marks(text) for key, text in given.items()}),
        sections=sections,
        explanation=proposal.explanation,
        masked_lines=proposal.masked_lines,
    )
