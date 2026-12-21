from pydantic import BaseModel, ConfigDict, Field


class Stickers(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: str | None
    parent: str | None
    source: str | None

    def normalize(self, catalog):
        for field, name in zip(("project", "parent", "source"), self.values(), strict=True):
            choices = {v.casefold(): v for v in catalog[name]["states"]}
            setattr(self, field, choices.get((getattr(self, field) or "").strip().casefold()))

    def missing(self, catalog):
        for field, (name, value) in zip(("project", "parent", "source"), self.values().items(), strict=True):
            if value not in catalog[name]["states"]:
                return field, name, catalog[name]["states"]
        return None

    def values(self):
        return {"Project": self.project, "Parent": self.parent, "Источник": self.source}


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=6000)
    stickers: Stickers
