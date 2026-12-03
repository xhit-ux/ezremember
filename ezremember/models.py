from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator

Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Body = Annotated[str, StringConstraints(min_length=1, max_length=12000)]
Locator = Annotated[str, StringConstraints(min_length=1, max_length=2000)]
Status = Literal["active", "draft", "working", "historical", "retracted"]
Contexts = Annotated[list[Short], Field(max_length=40)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Branch(Input):
    key: Short
    label: Short
    predecessor: UUID | None = None


class Evidence(Input):
    source: Short
    locator: Locator
    text: str | None = Field(default=None, max_length=2_000_000)
    content_base64: str | None = Field(default=None, max_length=12_000_000)
    media_type: Short = "text/plain"
    kind: Short = "message"
    event_at: AwareDatetime | None = None
    metadata: dict = Field(default_factory=dict)


class Vector(Input):
    model: Short
    values: list[float] = Field(min_length=1, max_length=4096)

    @field_validator("values")
    @classmethod
    def cosine_vector(cls, values):
        if not any(abs(value) >= 1e-30 for value in values) or any(abs(value) > 1e30 for value in values):
            raise ValueError("向量必须具有非零长度，且分量可由 PostgreSQL vector 表示")
        return values


class Item(Input):
    body: Body
    kind: Short = "note"
    status: Status = "draft"
    scope: Short | None = None
    contexts: Contexts = Field(default_factory=list)
    evidence_ids: list[Short] = Field(min_length=1, max_length=100)
    memory_id: UUID | None = None
    expected_revision: UUID | None = None
    decision_key: Short | None = None
    effective_at: AwareDatetime | None = None
    reason: Body | None = None
    embedding: Vector | None = None


class Turn(Input):
    branch: UUID
    agent: Short
    session_id: Short
    turn_id: Short
    items: list[Item] = Field(default_factory=list, max_length=100)


class Receipt(Input):
    branch: UUID | None = None
    agent: Short
    session_id: Short
    turn_id: Short


class Merge(Input):
    branch: UUID
    revisions: list[UUID] = Field(min_length=1, max_length=200)


class Abandon(Input):
    branch: UUID
    evidence_id: Short
    reason: Body
    successor: Branch | None = None


class Search(Input):
    query: Short
    retrieval: Literal["auto", "hybrid", "lexical", "semantic"] = "auto"
    branch: UUID | None = None
    scope: Short | None = None
    contexts: Contexts = Field(default_factory=list)
    mode: Literal["current", "history"] = "current"
    broader: bool = False
    as_of: AwareDatetime | None = None
    known_at: AwareDatetime | None = None
    limit: int = Field(default=8, ge=1, le=30)
    max_chars: int = Field(default=4000, ge=100, le=30000)
    embedding: Vector | None = None


class MemoryCursor(Input):
    recorded_at: AwareDatetime
    id: UUID


class ListMemories(Input):
    scope: Short | None = None
    contexts: Contexts = Field(default_factory=list)
    branch: UUID | None = None
    status: Status | None = None
    published: bool | None = None
    recorded_from: AwareDatetime | None = None
    recorded_before: AwareDatetime | None = None
    cursor: MemoryCursor | None = None
    limit: int = Field(default=8, ge=1, le=30)
    max_chars: int = Field(default=2000, ge=100, le=30000)


class Retract(Receipt):
    branch: UUID
    memory_id: UUID
    expected_revision: UUID
    reason: Body
    evidence_ids: list[Short] = Field(min_length=1, max_length=100)


class ReadEvidence(Input):
    id: Short
    offset: int = Field(default=0, ge=0)
    max_chars: int = Field(default=4000, ge=1, le=30000)
    binary: bool = False


Operation = Literal["branch", "evidence", "turn", "receipt", "merge", "abandon", "search",
                    "list_memories", "retract", "read_evidence"]
OPERATIONS = {
    "branch": Branch,
    "evidence": Evidence,
    "turn": Turn,
    "receipt": Receipt,
    "merge": Merge,
    "abandon": Abandon,
    "search": Search,
    "list_memories": ListMemories,
    "retract": Retract,
    "read_evidence": ReadEvidence,
}
