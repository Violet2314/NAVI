"""A suggestion is a proposal, never a tool-execution authorization."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class OpportunityDecision(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    action: Literal['notify', 'defer', 'store', 'abstain']
    reason: str = Field(min_length=1, max_length=400)
    helpfulness: float = Field(default=0, ge=0, le=1)
    suggested_task: str = Field(default='', max_length=300)
    user_benefit: str = Field(default='', max_length=500)
    evidence_ids: list[str] = Field(default_factory=list, max_length=5)
    defer_seconds: int = Field(default=60, ge=15, le=900)

    @model_validator(mode='after')
    def grounded_proposal(self):
        if self.action in {'notify', 'store'} and not (
            self.suggested_task.strip() and self.user_benefit.strip() and self.evidence_ids
        ):
            raise ValueError('A proposal needs an actionable suggestion, benefit, and evidence references')
        return self
