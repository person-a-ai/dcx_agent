from pydantic import BaseModel, Field, field_validator

from app.services.conformal import DEFAULT_ALPHA, validate_alpha


class CrawlRequest(BaseModel):
    sid: str = "s_unknown"
    bk: str = ""
    keywords: list[str] = []
    target: int = 50000
    dateFrom: str = ""
    dateTo: str = ""
    cafes: str | list = ""
    excludeCafes: str | list = ""
    adFilter: str | list = ""
    mode: str = "api_only"          # "api_only" | "api_crawl4ai"
    cookies: str | None = None      # Naver login cookies for Crawl4AI


class PreprocessRequest(BaseModel):
    sid: str = "s_unknown"
    extraFilter: str = ""
    excludeCafes: list[str] = []


class TrainRequest(BaseModel):
    sid: str = "s_unknown"
    bk: str = ""
    problemDef: str = ""
    alpha: float = Field(default=DEFAULT_ALPHA, strict=True)

    @field_validator("alpha")
    @classmethod
    def check_alpha(cls, value: float) -> float:
        validate_alpha(value)
        return value


class ClusterRequest(BaseModel):
    sid: str = "s_unknown"
    num_clusters: int = 0


class ClusterRefineRequest(BaseModel):
    sid: str = "s_unknown"
    bk: str = ""
    keepClusters: str | list = ""
    mergeClusters: str | list = ""


class EmbedRequest(BaseModel):
    sid: str = "s_unknown"


class PersonaRequest(BaseModel):
    sid: str = "s_unknown"
    bk: str = ""
    problemDef: str = ""


class SessionSaveRequest(BaseModel):
    sid: str = "s_unknown"
    # Keep declaration fields open-ended; known_insights is normalized on save
    # so malformed optional input never rejects the entire session request.
    data: dict = Field(default_factory=dict)


class SearchRequest(BaseModel):
    sid: str = "s0"
    query: str = ""
    top_k: int = 10


class ChatRequest(BaseModel):
    sid: str = "s0"
    query: str = ""
    pipeline_context: str = ""


class InsightChatRequest(BaseModel):
    sid: str = "s0"
    query: str = ""
    bk: str = ""


class KeywordGenRequest(BaseModel):
    sid: str = ""
    bk: str = ""
    problemDef: str = ""
    existingKeywords: list[str] = []
    round: int = 1
    ages: list[str] = []
    ageRange: list[str] = []
    gens: list[str] = []


class ScoreKeywordsRequest(BaseModel):
    bk: str = ""
    keywords: list[dict] = []  # [{"kw": "...", "cat": "..."}]


class SuggestWordsRequest(BaseModel):
    bk: str = ""
    problemDef: str = ""
    category: str = ""
    existingKeywords: list[str] = []
