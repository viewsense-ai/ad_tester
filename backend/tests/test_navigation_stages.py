import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import ValidationError

from app.config import Settings
from app.recovery_schemas import AccessAdvice
from app.services.gemini_assistant import GeminiAssistant, provider_schema
from app.services.navigation_assistant import CandidateRanking
from tests.test_ad_search import IMAGE, document
from tests.test_recovery import RecoveryFixture


class StageOutcomeTests(RecoveryFixture):
    def home(self, two_articles=False):
        links='<article><h2><a href="/a1">First article</a></h2></article>'
        if two_articles:
            links+='<article><h2><a href="/a2">Second article</a></h2></article>'
        links+='<nav><a href="/section">Section</a></nav>'
        self.pages["/"]=document(placement=False,links=links)
        self.responses["/a1"]=[{"status":403,"body":"Access denied"}]
        self.pages["/section"]=document(IMAGE,metadata='<script type="application/ld+json">{"@type":"CollectionPage"}</script>')

    def test_one_article_denial_still_allows_category_in_same_context(self):
        self.home()
        result,image=self.run_search()
        self.assertEqual(result["status"],"found")
        self.assertEqual(self.visits,["/","/a1","/section"])
        self.assertEqual(result["stage_summary"]["category"]["status"],"attempted")
        self.assertEqual(len({a["context_id"] for a in result["attempts"]}),1)

    def test_repeated_denials_skip_unvisited_categories_with_explicit_policy_reason(self):
        self.home(two_articles=True)
        self.responses["/a2"]=[{"status":403,"body":"Access denied"}]
        result,image=self.run_search()
        category=result["stage_summary"]["category"]
        self.assertEqual(self.visits,["/","/a1","/a2"])
        self.assertEqual(category["reason_code"],"host_access_restriction")
        self.assertEqual(category["status"],"skipped")
        self.assertEqual(category["attempt_count"],0)
        self.assertGreater(category["candidates_discovered"],0)
        self.assertFalse(any(a["page_type"]=="category" for a in result["attempts"]))

    def test_absent_categories_are_not_labeled_blocked(self):
        self.pages["/"]=document(placement=False)
        result,image=self.run_search()
        self.assertEqual(result["stage_summary"]["category"]["reason_code"],"no_candidates")
        self.assertEqual(result["stage_summary"]["category"]["candidates_discovered"],0)

    def test_configured_zero_category_limit_is_explicit(self):
        self.home()
        self.settings.ad_max_categories=0
        result,image=self.run_search()
        self.assertEqual(result["stage_summary"]["category"]["reason_code"],"stage_disabled")

    def test_page_time_limit_is_not_reported_as_host_blocking(self):
        self.home()
        self.settings.ad_page_timeout_seconds=0.03
        result,image=self.run_search()
        category=result["stage_summary"]["category"]
        self.assertNotEqual(category["reason_code"],"host_access_restriction")
        if category["status"]=="skipped":
            self.assertEqual(category["reason_code"],"page_time_budget")
        else:
            # Completed homepage discovery permits later stages despite its timeout.
            self.assertGreater(category["attempt_count"],0)

    def test_home_target_found_skips_category_without_claiming_access_failure(self):
        self.pages["/"]=document(IMAGE)
        result,image=self.run_search()
        self.assertEqual(result["stage_summary"]["category"]["reason_code"],"target_already_found")


class GeminiWireSchemaTests(unittest.IsolatedAsyncioTestCase):
    def client(self,text):
        assistant=SimpleNamespace(models=SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(name="verified-model")),generate_content=AsyncMock(return_value=SimpleNamespace(text=text))))
        client=MagicMock()
        client.aio.__aenter__=AsyncMock(return_value=assistant)
        client.aio.__aexit__=AsyncMock(return_value=False)
        return client,assistant

    def test_wire_schema_removes_only_rejected_constraints(self):
        schema=provider_schema(CandidateRanking)
        wire=json.dumps(schema)
        self.assertNotIn("additionalProperties",wire)
        self.assertNotIn("maxItems",wire)
        self.assertIn("maxLength",wire)
        self.assertIn("candidate_id",wire)
        original=json.dumps(CandidateRanking.model_json_schema())
        self.assertIn("additionalProperties",original)
        self.assertIn("maxItems",original)

    def test_local_extra_field_and_count_limits_are_still_enforced(self):
        with self.assertRaises(ValidationError):
            CandidateRanking.model_validate({"articles":[],"categories":[],"invented":"url"})
        with self.assertRaises(ValidationError):
            CandidateRanking.model_validate({"articles":[{"candidate_id":"c1","reason":"ok"}]*61})
        with self.assertRaises(ValidationError):
            AccessAdvice.model_validate({"classification":"accessible","recommended_action":"continue","reason":"ok","extra":"not allowed"})

    async def test_ranking_uses_compatible_schema_and_validates_known_ids(self):
        client,api=self.client('{"articles":[{"candidate_id":"c1","reason":"Observed article"}],"categories":[]}')
        settings=Settings(_env_file=None)
        candidates=[{"candidate_id":"c1","url":"https://publisher.example/a1","text":"Article","hints":[]}]
        with patch("google.genai.Client",return_value=client):
            ranking=await GeminiAssistant(settings).rank_candidates(candidates,{})
        self.assertEqual(ranking.articles[0].candidate_id,"c1")
        config=api.models.generate_content.await_args.kwargs["config"]
        self.assertEqual(config.response_mime_type,"application/json")
        self.assertNotIn("additionalProperties",json.dumps(config.response_schema))
        client.close.assert_called_once()

    async def test_invented_candidate_is_rejected_and_client_closes(self):
        client,api=self.client('{"articles":[{"candidate_id":"invented","reason":"bad"}]}')
        with patch("google.genai.Client",return_value=client):
            with self.assertRaises(ValueError):
                await GeminiAssistant(Settings(_env_file=None)).rank_candidates([{"candidate_id":"c1","url":"https://publisher.example/a1","text":"Article","hints":[]}],{})
        client.close.assert_called_once()

    async def test_ranking_request_is_bounded_to_the_navigation_budget(self):
        client, api = self.client('{"articles":[],"categories":[]}')
        settings = Settings(_env_file=None, ad_max_articles=3, ad_max_categories=2)
        candidates = [{"candidate_id": f"c{i}", "url": f"https://publisher.example/a{i}", "text": "Article", "hints": []} for i in range(60)]
        with patch("google.genai.Client", return_value=client):
            await GeminiAssistant(settings).rank_candidates(candidates, {})
        config = api.models.generate_content.await_args.kwargs["config"]
        self.assertIn("best 3 article candidates and 2 category candidates", config.system_instruction)
        self.assertIn("Do not classify or list every link", config.system_instruction)
        self.assertEqual(config.max_output_tokens, 3000)

    async def test_ranking_over_budget_is_rejected_without_exposing_text(self):
        client, api = self.client('{"articles":[{"candidate_id":"c1","reason":"one"},{"candidate_id":"c2","reason":"two"}],"categories":[]}')
        assistant = GeminiAssistant(Settings(_env_file=None, ad_max_articles=1))
        candidates = [{"candidate_id": key, "url": "https://publisher.example/a", "text": "Article", "hints": []} for key in ("c1", "c2")]
        with patch("google.genai.Client", return_value=client), self.assertRaises(ValueError):
            await assistant.rank_candidates(candidates, {})
        self.assertEqual(assistant.last_ranking_diagnostics["validation"], "too_many_choices")

    async def test_access_classifier_uses_same_schema_adapter(self):
        client,api=self.client('{"classification":"unknown","recommended_action":"report_blocked","reason":"Insufficient evidence"}')
        with patch("google.genai.Client",return_value=client):
            advice=await GeminiAssistant(Settings(_env_file=None)).classify_access({"http_status":200})
        self.assertEqual(advice.classification,"unknown")
        self.assertNotIn("additionalProperties",json.dumps(api.models.generate_content.await_args.kwargs["config"].response_schema))
