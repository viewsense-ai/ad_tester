"""Provider-neutral ranking boundary. The controller owns navigation and verification."""
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field


class CandidateChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_id: str = Field(max_length=20)
    reason: str = Field(max_length=200)


class CandidateRanking(BaseModel):
    model_config = ConfigDict(extra="forbid")
    articles: list[CandidateChoice] = Field(default_factory=list, max_length=60)
    categories: list[CandidateChoice] = Field(default_factory=list, max_length=60)


class NavigationAssistant(Protocol):
    async def rank_candidates(self, candidates, metadata) -> CandidateRanking:
        ...


def validate_ranking(ranking, candidates):
    ranking = CandidateRanking.model_validate(ranking)
    known = {candidate["candidate_id"]: candidate for candidate in candidates}
    seen = set()
    for choice in ranking.articles + ranking.categories:
        if choice.candidate_id not in known or choice.candidate_id in seen:
            raise ValueError("Unknown or duplicate candidate ID")
        seen.add(choice.candidate_id)
    return ranking


def ordered_candidates(candidates, ranking=None):
    articles = sorted([c for c in candidates if c["kind"] == "article"], key=lambda c: -c["score"])
    categories = sorted([c for c in candidates if c["kind"] == "category"], key=lambda c: -c["score"])
    if ranking:
        known = {candidate["candidate_id"]: candidate for candidate in candidates}
        article_ids = [choice.candidate_id for choice in ranking.articles]
        category_ids = [choice.candidate_id for choice in ranking.categories]
        # Strong structural evidence cannot be reversed by the model.
        article_ids = [key for key in article_ids if not (known[key]["kind"] == "category" and known[key]["score"] >= 6)]
        category_ids = [key for key in category_ids if not (known[key]["kind"] == "article" and known[key]["score"] >= 4)]
        chosen = set(article_ids + category_ids)
        articles = [known[key] for key in article_ids] + [c for c in articles if c["candidate_id"] not in chosen]
        categories = [known[key] for key in category_ids] + [c for c in categories if c["candidate_id"] not in chosen]
    return articles, categories
