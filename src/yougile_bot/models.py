from pydantic import BaseModel, ConfigDict, Field


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=300)
    reason: str = Field(min_length=1, max_length=1200)
    comment: str = Field(min_length=1, max_length=3000)


class Stickers(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: str | None
    parent: str | None
    source: str | None

    def normalize(self, catalog):
        for field, name in zip(("project", "parent", "source"), self.values(), strict=True):
            choices = {v.casefold(): v for v in catalog[name]["states"]}
            setattr(self, field, choices.get((getattr(self, field) or "").strip().casefold()))

    def values(self):
        return {"Project": self.project, "Parent": self.parent, "Источник": self.source}


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=6000)
    candidates: list[Candidate] = Field(max_length=5)
    stickers: Stickers
