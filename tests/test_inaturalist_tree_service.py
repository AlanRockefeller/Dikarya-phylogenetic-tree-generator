"""
Unit tests for inaturalist_tree_service.py

These tests cover the source-tip label formatter used by the iNaturalist
tree flow. They avoid network access by exercising the pure helper
functions directly.
"""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from flask import Flask


SERVICE_PATH = os.path.join(os.path.dirname(__file__), "../app/services/inaturalist_tree_service.py")
spec = importlib.util.spec_from_file_location("inaturalist_tree_service", SERVICE_PATH)
inaturalist_tree_service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inaturalist_tree_service)


build_inat_source_display_name = inaturalist_tree_service._build_inat_source_display_name
build_inat_job_title = inaturalist_tree_service._build_inat_job_title
extract_inat_genus = inaturalist_tree_service._extract_inat_genus
extract_genus_from_inat_tip = inaturalist_tree_service._extract_genus_from_inat_tip
find_observation_source_tip_name = inaturalist_tree_service._find_observation_source_tip_name
maybe_add_inat_its_sequence = inaturalist_tree_service._maybe_add_inat_its_sequence
select_mycomap_its_result_url = inaturalist_tree_service._select_mycomap_its_result_url
source_display_label_for_tip = inaturalist_tree_service._source_display_label_for_tip
from app.services.tree_edit_service import rename_tip


def test_reconcile_defers_failed_export_while_mycomap_search_is_running(tmp_path):
    """An absent queue position does not mean an API-reported search is ready."""
    job = SimpleNamespace(metrics={
        "mycomap_blast_url": "https://mycomap.com/genetics/blast-search/r42/",
        "mycomap_blast_rerun": {
            "ncbi_fallback_local_only": True, "ncbi_download_failed": True,
        },
    })
    database = MagicMock()
    query = MagicMock()
    query.get.return_value = job
    status = {"queue_position": None, "status": "running", "source": "api"}
    with (
        patch("app.create_app", return_value=Flask(__name__)),
        patch("app.extensions.db", database),
        patch("app.models.Job", SimpleNamespace(query=query)),
        patch("app.services.log_context.bind_background_context"),
        patch("app.services.log_context.background_user_identity", return_value="test"),
        patch("app.services.mycomap_service.resolve_mycomap_result_reference",
              return_value={"provider": "com", "result_id": "42"}),
        patch("app.services.mycomap_service.get_mycomap_ncbi_queue_status",
              return_value=status),
        patch("app.services.mycomap_service.fetch_mycomap_fasta") as fetch,
        patch.object(inaturalist_tree_service, "_schedule_ncbi_recheck") as schedule,
    ):
        result = inaturalist_tree_service.reconcile_delayed_ncbi_results.__wrapped__("test-job")

    assert result["status"] == "still_waiting"
    assert job.metrics["mycomap_blast_rerun"]["ncbi_status"] == "queued"
    fetch.assert_not_called()
    schedule.assert_called_once()


def test_terminal_ncbi_warnings_drop_retry_notices():
    warnings = [
        "MycoMap NCBI download is being retried.",
        "MycoMap's NCBI export failed; Dikarya will retry hourly.",
        "MycoMap NCBI results are still queued; Dikarya will check hourly.",
        "Another useful warning.",
    ]
    assert inaturalist_tree_service._without_transient_ncbi_warnings(warnings) == [
        "Another useful warning."
    ]


class TestInaturalistTreeInputParsing(unittest.TestCase):
    def test_observation_url_accepts_a_sentence_period(self):
        parsed = inaturalist_tree_service.parse_inaturalist_tree_input(
            "http://www.inaturalist.org/observations/188948264."
        )

        self.assertEqual(parsed["type"], "single_observation")
        self.assertEqual(parsed["observation_id"], 188948264)
        self.assertEqual(
            parsed["normalized"],
            "https://www.inaturalist.org/observations/188948264",
        )

    def test_period_is_only_ignored_at_the_end_of_an_observation_url(self):
        parsed = inaturalist_tree_service.parse_inaturalist_tree_input(
            "https://www.inaturalist.org/observations/188948264./activity"
        )

        self.assertNotEqual(parsed["type"], "single_observation")

    def test_observation_url_accepts_question_marks_and_tracking_query(self):
        for url in (
            "https://www.inaturalist.org/observations/188948264?",
            "https://www.inaturalist.org/observations/188948264???",
            "https://www.inaturalist.org/observations/188948264?fbclid=facebook-junk",
        ):
            with self.subTest(url=url):
                parsed = inaturalist_tree_service.parse_inaturalist_tree_input(url)
                self.assertEqual(parsed["type"], "single_observation")
                self.assertEqual(parsed["observation_id"], 188948264)

    def test_input_rejections_have_safe_diagnostic_codes(self):
        with self.assertRaises(inaturalist_tree_service.InatTreeError) as raised:
            inaturalist_tree_service.parse_inaturalist_tree_input(
                "https://example.com/observations/188948264"
            )

        self.assertEqual(raised.exception.failure_code, "inat_tree_foreign_url")

    def test_not_found_preview_logs_the_exact_user_input(self):
        private_input = "private-user-name"
        with (
            patch.object(
                inaturalist_tree_service,
                "parse_inaturalist_tree_input",
                return_value={
                    "type": "user_candidate",
                    "source": "observations_path",
                    "value": private_input,
                },
            ),
            patch.object(
                inaturalist_tree_service,
                "resolve_inaturalist_user_or_project",
                return_value={"type": "not_found", "message": private_input},
            ),
            self.assertLogs(inaturalist_tree_service.logger, level="WARNING") as logs,
        ):
            result = inaturalist_tree_service.preview_inaturalist_tree_input(
                private_input
            )

        self.assertEqual(result["type"], "not_found")
        output = "\n".join(logs.output)
        self.assertIn("event=inat_tree.preview_not_found", output)
        self.assertIn("input_type=user_candidate", output)
        self.assertIn("input_source=observations_path", output)
        self.assertIn(f"input='{private_input}'", output)

    def test_browser_recognizes_the_same_sentence_period_url_as_single(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        template = (
            Path(__file__).resolve().parents[1]
            / "app" / "templates" / "sequence_entry.html"
        ).read_text(encoding="utf-8")
        start = template.index("    function isValidInaturalistInput(value) {")
        end = template.index("    function getInaturalistBlastLimit", start)
        script = template[start:end] + (
            "\nconsole.log(JSON.stringify([\n"
            "isLikelyInaturalistTreeInput('http://www.inaturalist.org/observations/188948264.'),\n"
            "isSingleInaturalistObservationInput('http://www.inaturalist.org/observations/188948264.'),\n"
            "isSingleInaturalistObservationInput('http://www.inaturalist.org/observations/188948264./activity'),\n"
            "isSingleInaturalistObservationInput('https://www.inaturalist.org/observations/188948264?'),\n"
            "isSingleInaturalistObservationInput('https://www.inaturalist.org/observations/188948264???'),\n"
            "isSingleInaturalistObservationInput('https://www.inaturalist.org/observations/188948264?fbclid=facebook-junk'),\n"
            "isDirectInaturalistSequenceSearchInput('https://www.inaturalist.org/observations?taxon_id=63839&field:DNA%20Barcode%20ITS='),\n"
            "isDirectInaturalistSequenceSearchInput('https://www.inaturalist.org/observations?user_id=alan'),\n"
            "isDirectInaturalistSequenceSearchInput('https://www.inaturalist.org/observations?project_id=123')\n"
            "]));\n"
        )
        proc = subprocess.run(
            [node, "-e", script], capture_output=True, text=True, check=True,
        )

        self.assertEqual(
            json.loads(proc.stdout),
            [True, True, False, True, True, True, True, False, False],
        )

    def test_every_tree_submission_carries_the_inaturalist_source_url(self):
        template = (
            Path(__file__).resolve().parents[1]
            / "app" / "templates" / "sequence_entry.html"
        ).read_text(encoding="utf-8")
        self.assertEqual(
            template.count(
                "inat_source_url: getInaturalistSourceUrlForPayload()"
            ),
            # MycoMap One-Click/Thorough (one shared handler), Build Quick Tree,
            # Build Thorough Tree and the advanced form.
            4,
        )


class TestInaturalistScopeFilters(unittest.TestCase):
    """An /observations search URL keeps its filters through to the query."""

    FUNDIS_URL = (
        "https://www.inaturalist.org/observations?nelat=37.95347465741656"
        "&nelng=-122.06832514367187&project_id=ca-fundis-umbrella&subview=map"
        "&swlat=37.75042145460574&swlng=-122.2940941789375"
    )

    def test_project_url_keeps_map_area_and_drops_view_params(self):
        parsed = inaturalist_tree_service.parse_inaturalist_tree_input(self.FUNDIS_URL)

        self.assertEqual(parsed["type"], "project_candidate")
        self.assertEqual(parsed["value"], "ca-fundis-umbrella")
        self.assertEqual(parsed["filters"], {
            "nelat": "37.95347465741656",
            "nelng": "-122.06832514367187",
            "swlat": "37.75042145460574",
            "swlng": "-122.2940941789375",
        })
        self.assertNotIn("ignored_filters", parsed)

        with patch.object(
            inaturalist_tree_service, "_lookup_inaturalist_project_exact",
            return_value={"id": 12345, "slug": "ca-fundis-umbrella",
                          "display_name": "CA FunDiS"},
        ):
            resolved = inaturalist_tree_service.resolve_inaturalist_user_or_project(
                parsed, preferred_type="project",
            )
        scope = resolved["scope"]
        self.assertEqual(scope["query_params"], {
            "project_id": 12345,
            "nelat": "37.95347465741656",
            "nelng": "-122.06832514367187",
            "swlat": "37.75042145460574",
            "swlng": "-122.2940941789375",
        })
        self.assertEqual(scope["display_name"], "CA FunDiS (map area filter)")

    def test_user_id_url_keeps_filters(self):
        parsed = inaturalist_tree_service.parse_inaturalist_tree_input(
            "https://www.inaturalist.org/observations?user_id=alan&place_id=14"
            "&d1=2024-01-01&d2=2024-12-31&verifiable=any"
        )
        self.assertEqual(parsed["source"], "observations_user_id")
        self.assertEqual(
            parsed["filters"], {"place_id": "14", "d1": "2024-01-01", "d2": "2024-12-31"},
        )
        scope = inaturalist_tree_service._scope_from_user({"login": "alan"}, parsed)
        self.assertEqual(scope["query_params"], {
            "user_login": "alan", "place_id": "14",
            "d1": "2024-01-01", "d2": "2024-12-31",
        })
        self.assertEqual(scope["display_name"], "alan (place, date filters)")

    def test_unlisted_params_are_never_forwarded_but_are_reported(self):
        parsed = inaturalist_tree_service.parse_inaturalist_tree_input(
            "https://www.inaturalist.org/observations?project_id=fungi"
            "&per_page=1000&order_by=random&id_above=5&iconic_taxa=Fungi"
            "&field:Phylogenetic+Tree=x&taxon_id=47170"
        )
        self.assertEqual(parsed["filters"], {"taxon_id": "47170"})
        self.assertEqual(
            sorted(parsed["ignored_filters"]),
            ["field:Phylogenetic Tree", "iconic_taxa", "id_above"],
        )
        scope = inaturalist_tree_service._scope_from_project(
            {"id": 7, "slug": "fungi", "display_name": "Fungi"}, parsed,
        )
        self.assertEqual(scope["query_params"], {"project_id": 7, "taxon_id": "47170"})

    def test_malformed_filter_values_are_refused_not_dropped(self):
        for query in (
            "nelat=abc&nelng=1&swlat=1&swlng=1",
            "nelat=95&nelng=1&swlat=1&swlng=1",
            "nelat=37.9&nelng=-122.0",
            "d1=2024-02-31",
            "place_id=14;drop",
            "quality_grade=research,bogus",
            "month=13",
            # str.isdigit() accepts these; int() does not, or iNaturalist would not.
            "month=%C2%B2",
            "year=%D9%A2%D9%A0%D9%A2%D9%A4",
            "place_id=%D9%A3",
            "lat=37.9",
        ):
            with self.subTest(query=query):
                with self.assertRaises(inaturalist_tree_service.InatTreeError) as raised:
                    inaturalist_tree_service.parse_inaturalist_tree_input(
                        f"https://www.inaturalist.org/observations?project_id=x&{query}"
                    )
                self.assertEqual(
                    raised.exception.failure_code, "inat_tree_url_filter_invalid",
                )

    def test_projects_path_url_carries_no_filters(self):
        parsed = inaturalist_tree_service.parse_inaturalist_tree_input(
            "https://www.inaturalist.org/projects/fungi?nelat=1"
        )
        self.assertNotIn("filters", parsed)


class TestScopeKeysetPagination(unittest.TestCase):
    """Scope paging walks by id_above, never by page number."""

    def _page(self, ids, field):
        return {
            "total_results": 99999,
            "results": [
                {"id": i, "ofvs": [{"name": field, "value": "x"}]} for i in ids
            ],
        }

    def test_walks_by_id_above_until_a_short_page(self):
        field = inaturalist_tree_service.MYCOMAP_BLAST_FIELD_NAME
        per_page = inaturalist_tree_service.MAX_PER_PAGE
        pages = [
            self._page(range(1, per_page + 1), field),
            self._page(range(per_page + 1, 2 * per_page + 1), field),
            self._page([5000, 5001], field),
        ]
        urls = []

        def fake_request(url, **_kwargs):
            urls.append(url)
            return pages[len(urls) - 1]

        scope = {"query_params": {"project_id": 1, "nelat": "37.9"}}
        with patch.object(inaturalist_tree_service, "_http_request", side_effect=fake_request):
            found = inaturalist_tree_service._collect_scope_observations_with_field(
                scope, field,
            )

        self.assertEqual(len(urls), 3)
        self.assertEqual(len(found), 2 * per_page + 2)
        queries = [
            inaturalist_tree_service.urllib.parse.parse_qs(
                inaturalist_tree_service.urllib.parse.urlsplit(u).query,
                keep_blank_values=True,
            )
            for u in urls
        ]
        for query in queries:
            self.assertNotIn("page", query)
            self.assertEqual(query["order_by"], ["id"])
            self.assertEqual(query["order"], ["asc"])
            self.assertEqual(query["nelat"], ["37.9"])
            self.assertEqual(query[f"field:{field}"], [""])
        self.assertNotIn("id_above", queries[0])
        self.assertEqual(queries[1]["id_above"], [str(per_page)])
        self.assertEqual(queries[2]["id_above"], [str(2 * per_page)])

    def test_stops_on_empty_page_and_on_a_page_that_does_not_advance(self):
        field = inaturalist_tree_service.MYCOMAP_BLAST_FIELD_NAME
        per_page = inaturalist_tree_service.MAX_PER_PAGE
        full = self._page(range(1, per_page + 1), field)
        with patch.object(
            inaturalist_tree_service, "_http_request",
            side_effect=[full, {"results": []}],
        ) as request:
            inaturalist_tree_service._collect_scope_observations_with_field(
                {"query_params": {}}, field,
            )
        self.assertEqual(request.call_count, 2)

        # iNaturalist ignoring id_above would hand back the same page forever.
        with patch.object(
            inaturalist_tree_service, "_http_request", side_effect=[full, full, full],
        ) as request:
            inaturalist_tree_service._collect_scope_observations_with_field(
                {"query_params": {}}, field,
            )
        self.assertEqual(request.call_count, 2)

    def test_scope_too_large_fails_before_paging(self):
        scope = {"type": "project", "display_name": "CA FunDiS",
                 "query_params": {"project_id": 1}}
        limit = inaturalist_tree_service.MAX_SCOPE_FIELD_OBSERVATIONS
        with patch.object(
            inaturalist_tree_service, "_http_request",
            side_effect=[{"total_results": limit * 3},
                         {"total_results": limit + 1}],
        ) as request:
            with self.assertRaises(inaturalist_tree_service.InatTreeError) as raised:
                inaturalist_tree_service.count_tree_eligible_observations(scope)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(raised.exception.failure_code, "inat_tree_scope_too_large")
        self.assertIn("CA FunDiS", str(raised.exception))
        for call in request.call_args_list:
            self.assertIn("per_page=1", call.args[0])


class TestMycoMapResultSelection(unittest.TestCase):
    ITS_URL = (
        "https://mycomap.com/genetics/blast-search/"
        "153574698-psilocybe-r70829/"
    )
    LSU_URL = (
        "https://mycomap.com/genetics/blast-search/"
        "amaj12-psilocybe-lsu-r70831/"
    )

    def test_single_link_keeps_existing_behavior_without_title_lookup(self):
        fetch_title = MagicMock(side_effect=AssertionError("must not fetch"))

        selected = select_mycomap_its_result_url(
            self.LSU_URL, title_fetcher=fetch_title,
        )

        self.assertEqual(selected, self.LSU_URL)
        fetch_title.assert_not_called()

    def test_first_unlabelled_result_remains_the_default(self):
        fetch_title = MagicMock(
            return_value="153574698 psilocybe - BLAST Search - MycoMap Beta"
        )

        selected = select_mycomap_its_result_url(
            f"{self.ITS_URL} {self.LSU_URL}", title_fetcher=fetch_title,
        )

        self.assertEqual(selected, self.ITS_URL)
        fetch_title.assert_called_once_with(self.ITS_URL)

    def test_later_its_result_replaces_an_explicit_first_lsu_result(self):
        fetch_title = MagicMock(
            return_value="153574698 psilocybe - BLAST Search - MycoMap Beta"
        )

        selected = select_mycomap_its_result_url(
            f"{self.LSU_URL}\n{self.ITS_URL}", title_fetcher=fetch_title,
        )

        self.assertEqual(selected, self.ITS_URL)
        # LSU was explicit in the first URL. Only the unlabelled later result
        # needed a title lookup.
        fetch_title.assert_called_once_with(self.ITS_URL)

    def test_explicit_later_its_wins_over_an_earlier_unlabelled_fallback(self):
        unknown_url = "https://mycomap.com/genetics/blast-search/specimen-r70000/"
        explicit_its_url = (
            "https://mycomap.com/genetics/blast-search/"
            "specimen-dna-barcode-its-r70001/"
        )
        fetch_title = MagicMock(return_value="Specimen - BLAST Search")

        selected = select_mycomap_its_result_url(
            f"{self.LSU_URL}, {unknown_url}; {explicit_its_url}",
            title_fetcher=fetch_title,
        )

        self.assertEqual(selected, explicit_its_url)
        fetch_title.assert_called_once_with(unknown_url)

    def test_first_explicit_its_does_not_inspect_additional_links(self):
        explicit_its_url = (
            "https://mycomap.com/genetics/blast-search/"
            "specimen-dna-barcode-its-r70001/"
        )
        fetch_title = MagicMock(side_effect=AssertionError("must not fetch"))

        selected = select_mycomap_its_result_url(
            f"{explicit_its_url} {self.LSU_URL}", title_fetcher=fetch_title,
        )

        self.assertEqual(selected, explicit_its_url)
        fetch_title.assert_not_called()

    def test_other_explicit_fungal_locus_also_triggers_the_search(self):
        tef_url = (
            "https://mycomap.com/genetics/blast-search/"
            "specimen-tef1-alpha-r70002/"
        )
        explicit_its_url = (
            "https://mycomap.com/genetics/blast-search/"
            "specimen-its-r70003/"
        )

        selected = select_mycomap_its_result_url(
            f"{tef_url} {explicit_its_url}",
        )

        self.assertEqual(selected, explicit_its_url)


class TestInaturalistTreeSourceLabel(unittest.TestCase):
    def test_job_title_uses_tagged_species_genus(self):
        observation = {
            "ofvs": [
                {
                    "name": "Tagged NZ Fungal Species",
                    "value": "Viridopsathyra sp. 'Monro Beach (PDD 107303)'",
                },
            ],
            "taxon": {"name": "Psathyrellaceae", "rank": "family"},
        }

        genus = extract_inat_genus(observation)

        self.assertEqual(genus, "Viridopsathyra")
        self.assertEqual(
            build_inat_job_title(110793649, genus),
            "iNat # 110793649 - Viridopsathyra → Phylogenetic Tree",
        )

    def test_genus_uses_named_taxonomy_ancestor_for_section(self):
        observation = {
            "taxon": {
                "name": "Pseudofirmae",
                "rank": "section",
                "ancestors": [
                    {"name": "Hygrophoraceae", "rank": "family"},
                    {"name": "Hygrocybe", "rank": "genus"},
                ],
            },
        }

        self.assertEqual(extract_inat_genus(observation), "Hygrocybe")

    def test_genus_can_fall_back_to_source_tip(self):
        genus = extract_genus_from_inat_tip(
            "OQ225633 iNat360921334 Laccaria proxima voucher DAVFP:29730",
            360921334,
        )

        self.assertEqual(genus, "Laccaria")

    def test_source_label_uses_species_and_location(self):
        observation = {
            "taxon": {"name": "Daldinia loculata"},
            "place_guess": "Albuquerque, New Mexico, US",
        }

        label = build_inat_source_display_name(observation, 238849364)

        self.assertEqual(label, "iNat238849364 Daldinia loculata New Mexico US")

    def test_source_label_preserves_full_region_name(self):
        observation = {
            "taxon": {"name": "Daldinia loculata"},
            "place_guess": "New Mexico, NM, United States",
        }

        label = build_inat_source_display_name(observation, 238849364)

        self.assertEqual(label, "iNat238849364 Daldinia loculata New Mexico US")

    def test_source_label_prefers_species_override(self):
        observation = {
            "ofvs": [
                {"name": "Species Name Override", "value": "Amanita muscaria"},
            ],
            "taxon": {"name": "Amanita cf. muscaria"},
            "private_place_guess": "Ketchikan, Alaska, United States",
        }

        label = build_inat_source_display_name(observation, 123456789)

        self.assertEqual(label, "iNat123456789 Amanita muscaria Alaska US")

    def test_source_tip_prefers_raw_mycomap_label_over_synthetic_inat_label(self):
        sequences = [
            {"name": "iNat238849364 (observation DNA Barcode ITS)"},
            {"name": "HFSONT56_ITS4-7_04_E1-DIK-A55-238849364-Daldinia_-1 ric=405 - 531373"},
        ]

        name = find_observation_source_tip_name(sequences, 238849364)

        self.assertEqual(
            name,
            "HFSONT56_ITS4-7_04_E1-DIK-A55-238849364-Daldinia_-1 ric=405 - 531373",
        )

    def test_source_tip_dedupes_exact_accession_and_inat_records(self):
        its = "ACGT" * 30
        observation = {
            "ofvs": [
                {"name": "DNA Barcode ITS", "value": its},
            ],
        }
        sequences = [
            {
                "name": "PX375095 iNat317417169 Sarcosphaera sp. 'KM7' Colorado US",
                "sequence": its,
            },
            {
                "name": "iNat317417169 Sarcosphaera sp. 'KM7' Colorado US",
                "sequence": its,
            },
            {
                "name": "Other exact hit",
                "sequence": its,
            },
        ]

        added, matched = maybe_add_inat_its_sequence(observation, 317417169, sequences)

        self.assertIsNone(added)
        self.assertEqual(
            matched,
            "PX375095 iNat317417169 Sarcosphaera sp. 'KM7' Colorado US",
        )
        self.assertEqual(len(sequences), 2)
        self.assertEqual(
            sequences[0]["name"],
            "PX375095 iNat317417169 Sarcosphaera sp. 'KM7' Colorado US",
        )
        self.assertEqual(sequences[1]["name"], "Other exact hit")

    def test_source_tip_dedupes_terminally_trimmed_inat_barcode(self):
        its = "ACGT" * 30
        source_name = (
            "iNat148840430 Merismodes sp. 'CA02' "
            "Lakeport California US RiC 140"
        )
        observation = {
            "ofvs": [
                {"name": "DNA Barcode ITS", "value": its},
            ],
        }
        sequences = [
            {
                "name": source_name,
                "sequence": f"GTCG{its}AGGTGGGACTACCCGCTGAACTT",
            },
        ]

        added, matched = maybe_add_inat_its_sequence(
            observation, 148840430, sequences
        )

        self.assertIsNone(added)
        self.assertEqual(matched, source_name)
        self.assertEqual(len(sequences), 1)

    def test_source_display_label_preserves_accession(self):
        label = source_display_label_for_tip(
            "PX375095 iNat317417169 Sarcosphaera sp. 'KM7' Colorado US",
            "iNat317417169 Sarcosphaera sp. 'KM7' Grand Mesa US",
            317417169,
        )

        self.assertEqual(
            label,
            "PX375095 iNat317417169 Sarcosphaera sp. 'KM7' Grand Mesa US",
        )

    def test_rename_tip_updates_visible_name_and_display_name(self):
        tree_json = {
            "tree_structure": {
                "name": "old tip",
                "original_name": "old tip",
            }
        }

        rename_tip(tree_json, "old tip", "new tip")

        node = tree_json["tree_structure"]
        self.assertEqual(node["name"], "new tip")
        self.assertEqual(node["display_name"], "new tip")
        self.assertEqual(tree_json["renames"]["old tip"], "new tip")

    def test_ncbi_rebuild_validates_before_queueing(self):
        """The NCBI grace period must never run in the HTTP request process."""
        class FakeSession:
            def __init__(self):
                self.added = []
                self.commit_count = 0

            def add(self, record):
                self.added.append(record)

            def commit(self):
                self.commit_count += 1

        class FakeJob:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        fake_session = FakeSession()
        fake_db = type("FakeDb", (), {"session": fake_session})()

        def enqueue_preparation(_job_params, **kwargs):
            return kwargs["job_id"]

        with (
            patch.object(inaturalist_tree_service, "parse_single_observation_input", return_value=123456789),
            patch.object(
                inaturalist_tree_service,
                "fetch_observation",
                return_value={"ofvs": [{"name": "DNA Barcode ITS", "value": "ACGT" * 100}]},
            ),
            patch("app.extensions.db", fake_db),
            patch("app.models.Job", FakeJob),
            patch("app.workers.queue.enqueue_job", side_effect=enqueue_preparation) as enqueue_job,
        ):
            result = inaturalist_tree_service.create_job_from_inat_observation(
                "123456789",
                rebuild_ncbi_blast=True,
            )

        self.assertEqual(result["status"], "queued")
        self.assertTrue(result["mycomap_ncbi_blast_rebuild_requested"])
        self.assertEqual(len(fake_session.added), 1)
        self.assertEqual(fake_session.added[0].id, result["job_id"])
        self.assertEqual(fake_session.added[0].status, "queued")
        self.assertEqual(enqueue_job.call_args.kwargs["job_id"], result["job_id"])
        # Timeout selection is centralized in enqueue_job so this path gets the
        # same general/RAxML allowance as every other submission path.
        self.assertNotIn("job_timeout", enqueue_job.call_args.kwargs)

    def test_local_refresh_validates_before_queueing(self):
        """The automatic local rerun must not run in the HTTP request process."""
        class FakeSession:
            def __init__(self):
                self.added = []

            def add(self, record):
                self.added.append(record)

            def commit(self):
                pass

        class FakeJob:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        fake_session = FakeSession()
        fake_db = type("FakeDb", (), {"session": fake_session})()

        with (
            patch.object(inaturalist_tree_service, "parse_single_observation_input", return_value=123456789),
            patch.object(
                inaturalist_tree_service,
                "fetch_observation",
                return_value={"ofvs": [{"name": "DNA Barcode ITS", "value": "ACGT" * 100}]},
            ),
            patch("app.extensions.db", fake_db),
            patch("app.models.Job", FakeJob),
            patch(
                "app.workers.queue.enqueue_job",
                side_effect=lambda _params, **kwargs: kwargs["job_id"],
            ) as enqueue_job,
        ):
            result = inaturalist_tree_service.create_job_from_inat_observation("123456789")

        queued_params = enqueue_job.call_args.args[0]
        self.assertEqual(result["status"], "queued")
        self.assertFalse(result["mycomap_local_blast_rebuilt"])
        self.assertFalse(result["mycomap_ncbi_blast_rebuild_requested"])
        self.assertFalse(queued_params["_inat_tree_preparation"]["rebuild_ncbi_blast"])
        self.assertEqual(len(fake_session.added), 1)

    def test_preparation_payload_names_the_engine_for_the_queue_timeout(self):
        """The RQ timeout is fixed at enqueue, from the top-level tree_method."""
        from app.workers.queue import resolve_job_timeout

        class FakeSession:
            def add(self, record):
                pass

            def commit(self):
                pass

        class FakeJob:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        fake_db = type("FakeDb", (), {"session": FakeSession()})()
        queued = {}
        for thorough in (False, True):
            with (
                patch.object(inaturalist_tree_service, "parse_single_observation_input", return_value=123456789),
                patch.object(
                    inaturalist_tree_service,
                    "fetch_observation",
                    return_value={"ofvs": [{"name": "DNA Barcode ITS", "value": "ACGT" * 100}]},
                ),
                patch("app.extensions.db", fake_db),
                patch("app.models.Job", FakeJob),
                patch(
                    "app.workers.queue.enqueue_job",
                    side_effect=lambda _params, **kwargs: kwargs["job_id"],
                ) as enqueue_job,
            ):
                inaturalist_tree_service.create_job_from_inat_observation(
                    "123456789", thorough_tree=thorough,
                )
            queued[thorough] = enqueue_job.call_args.args[0]

        self.assertEqual(queued[False]["tree_method"], "iqtree_fast")
        self.assertEqual(queued[True]["tree_method"], "iqtree")
        self.assertTrue(queued[True]["_inat_tree_preparation"]["thorough_tree"])
        without_engine = {k: v for k, v in queued[True].items() if k != "tree_method"}
        self.assertGreater(
            int(resolve_job_timeout(queued[True]).rstrip("s")),
            int(resolve_job_timeout(without_engine).rstrip("s")),
        )

    def test_local_rerun_failure_falls_back_to_saved_results(self):
        from app.services.mycomap_service import MycoMapRerunError

        with patch(
            "app.services.mycomap_service.rerun_mycomap_blast",
            side_effect=MycoMapRerunError("temporary outage"),
        ):
            details = inaturalist_tree_service._refresh_mycomap_blast_results(
                "42",
                rebuild_ncbi_blast=False,
                mycomap_local_limit=50,
                mycomap_ncbi_limit=100,
            )

        self.assertEqual(details["local_status"], "failed")
        self.assertEqual(details["local_error"], "temporary outage")
        self.assertIn("saved MycoMap results", details["warnings"][0])

    def test_unreachable_mycomap_stops_before_replacing_a_legacy_link(self):
        # A legacy do=results link that cannot be resolved because MycoMap did not
        # answer must not fall through to creating a new search, which would also
        # overwrite the observation's saved link on iNaturalist.
        legacy_url = ("https://mycomap.com/index.php?app=genbank&module=genbank"
                      "&controller=blast&do=results&db=42&id=123")

        def unreachable(url, warnings=None, max_status_checks=None):
            if warnings is not None:
                warnings.append("MycoMap BLAST list for record 123 could not be read")
            return None

        with (
            patch.object(inaturalist_tree_service, "fetch_observation", return_value={"id": 123456789}),
            patch.object(inaturalist_tree_service, "extract_observation_field_value",
                         return_value=legacy_url),
            patch("app.services.mycomap_service.resolve_legacy_mycomap_results_url",
                  side_effect=unreachable),
            patch.object(inaturalist_tree_service, "_create_mycomap_blast_from_observation",
                         side_effect=AssertionError("nothing may be created")),
            patch.object(inaturalist_tree_service, "_reuse_existing_mycomap_blast",
                         side_effect=AssertionError("nothing may be reused or written")),
        ):
            with self.assertRaises(inaturalist_tree_service.InatTreeError) as caught:
                inaturalist_tree_service.prepare_inat_tree_job(123456789)
        # 503 + mycomap_unavailable is what the worker defers on rather than
        # failing the job.
        self.assertEqual(caught.exception.status, 503)
        self.assertTrue(caught.exception.details.get("mycomap_unavailable"))
        self.assertIn("nothing was created", str(caught.exception))

    def test_saved_org_link_is_used_without_creating_a_com_search(self):
        org_url = "https://mycomap.org/admin/blast-results/332221330/761935"
        with (
            patch.object(inaturalist_tree_service, "fetch_observation_for_job",
                         return_value={"id": 332221330}),
            patch.object(inaturalist_tree_service, "_resolve_inat_genus",
                         return_value="Mycena"),
            patch.object(inaturalist_tree_service, "extract_observation_field_value",
                         return_value=org_url),
            patch("app.services.mycomap_service.resolve_mycomap_result_reference",
                  return_value={"provider": "org", "result_id": "627080", "url": org_url}),
            patch.object(inaturalist_tree_service, "_refresh_mycomap_blast_results",
                         return_value={"provider": "org", "result_id": "627080"}) as refresh,
            patch("app.api.routes.gather_mycomap_sequences_for_queue",
                  return_value=(None, ({"error": "upstream unavailable"}, 502))) as gather,
            patch.object(inaturalist_tree_service, "_create_mycomap_blast_from_observation",
                         side_effect=AssertionError("must not create .com search")),
            patch.object(inaturalist_tree_service, "_reuse_existing_mycomap_blast",
                         side_effect=AssertionError("must not replace saved link")),
        ):
            with self.assertRaises(inaturalist_tree_service.InatTreeError) as caught:
                inaturalist_tree_service.prepare_inat_tree_job(332221330)
        self.assertEqual(caught.exception.status, 503)
        self.assertTrue(caught.exception.details["mycomap_unavailable"])
        self.assertEqual(refresh.call_args.kwargs["mycomap_url"], org_url)
        self.assertEqual(gather.call_args.args[0], org_url)

    def test_queued_legacy_replacement_keeps_its_com_search(self):
        org_url = "https://mycomap.org/admin/blast-results/332221330/761935"
        com_url = "https://mycomap.com/genetics/blast-search/r42/"
        details = {"created_mycomap_url": com_url, "auto_created": False}
        with (
            patch.object(inaturalist_tree_service, "fetch_observation_for_job",
                         return_value={"id": 332221330}),
            patch.object(inaturalist_tree_service, "_resolve_inat_genus",
                         return_value="Mycena"),
            patch.object(inaturalist_tree_service, "extract_observation_field_value",
                         return_value=org_url),
            patch("app.api.routes.gather_mycomap_sequences_for_queue",
                  return_value=(None, ({"error": "done"}, 404))) as gather,
            patch("app.services.mycomap_org_service.resolve_result_id",
                  side_effect=AssertionError("old job must use its com search")),
        ):
            with self.assertRaises(inaturalist_tree_service.InatTreeError):
                inaturalist_tree_service.prepare_inat_tree_job(
                    332221330, skip_mycomap_refresh=True,
                    mycomap_rerun_details=details,
                )
        self.assertEqual(gather.call_args.args[0], com_url)

    def test_ncbi_rerun_returns_before_saved_results_are_fetched(self):
        mycomap_url = "https://mycomap.com/genetics/blast-search/c01-inat123456789-r42"
        rerun_details = {
            "local_status": "completed",
            "local_limit": 50,
            "ncbi_limit": 100,
            "ncbi": {"status_code": 202},
            "warnings": [],
        }
        with (
            patch.object(inaturalist_tree_service, "fetch_observation", return_value={"id": 123456789}),
            patch.object(
                inaturalist_tree_service,
                "extract_observation_field_value",
                return_value=mycomap_url,
            ),
            patch.object(
                inaturalist_tree_service,
                "_refresh_mycomap_blast_results",
                return_value=rerun_details,
            ),
            patch("app.services.mycomap_service.validate_mycomap_url", return_value="42"),
            patch(
                "app.api.routes.gather_mycomap_sequences_for_queue",
                side_effect=AssertionError("NCBI results must be fetched after the delayed retry"),
            ),
        ):
            prepared = inaturalist_tree_service.prepare_inat_tree_job(
                123456789,
                rebuild_ncbi_blast=True,
                defer_after_ncbi_rerun=True,
            )

        self.assertEqual(prepared["status"], "waiting_for_ncbi")
        self.assertEqual(prepared["mycomap_rerun_details"], rerun_details)

    def test_preview_accepts_its_when_mycomap_url_is_missing(self):
        observation = {
            "id": 123456789,
            "ofvs": [{"name": "DNA Barcode ITS", "value": "ACGT" * 40}],
        }
        with (
            patch.object(
                inaturalist_tree_service,
                "parse_inaturalist_tree_input",
                return_value={"type": "single_observation", "observation_id": 123456789},
            ),
            patch.object(
                inaturalist_tree_service, "fetch_observation", return_value=observation
            ),
        ):
            preview = inaturalist_tree_service.preview_inaturalist_tree_input("123456789")

        self.assertEqual(preview["eligible_tree_count"], 1)
        self.assertTrue(preview["has_dna_barcode_its"])
        self.assertTrue(preview["will_create_mycomap_blast"])
        self.assertIn("start a Mycomap BLAST", preview["message"])

    def test_preview_offers_recreation_when_tree_and_source_exist(self):
        observation = {
            "id": 123456789,
            "ofvs": [
                {
                    "name": "Mycomap BLAST Results",
                    "value": "https://mycomap.com/genetics/blast-search/r42/",
                },
                {
                    "name": "Phylogenetic Tree",
                    "value": "https://dikarya.us/job/old-tree/view",
                },
            ],
        }
        with (
            patch.object(
                inaturalist_tree_service,
                "parse_inaturalist_tree_input",
                return_value={"type": "single_observation", "observation_id": 123456789},
            ),
            patch.object(
                inaturalist_tree_service, "fetch_observation", return_value=observation
            ),
        ):
            preview = inaturalist_tree_service.preview_inaturalist_tree_input("123456789")

        self.assertEqual(preview["eligible_tree_count"], 0)
        self.assertTrue(preview["has_phylogenetic_tree"])
        self.assertEqual(
            preview["phylogenetic_tree_url"],
            "https://dikarya.us/job/old-tree/view",
        )
        self.assertTrue(preview["can_recreate_phylogenetic_tree"])
        self.assertIn("replace the field's current URL", preview["message"])

    def test_tree_preparation_requires_recreation_consent_for_existing_tree(self):
        observation = {
            "id": 123456789,
            "ofvs": [
                {
                    "name": "Phylogenetic Tree",
                    "value": "https://dikarya.us/job/old-tree/view",
                },
            ],
        }
        with patch.object(
            inaturalist_tree_service, "fetch_observation", return_value=observation
        ):
            with self.assertRaises(inaturalist_tree_service.InatTreeError) as raised:
                inaturalist_tree_service.create_job_from_inat_observation("123456789")

        self.assertEqual(raised.exception.status, 409)
        self.assertIn("Replace existing tree URL", str(raised.exception))

    def test_missing_mycomap_url_creates_blast_and_updates_inaturalist(self):
        observation = {
            "id": 123456789,
            "ofvs": [{"name": "DNA Barcode ITS", "value": "ACGT" * 40}],
        }
        created = {
            "blast_id": "42",
            "url": "https://mycomap.com/genetics/blast-search/r42/",
            "local_limit": 50,
            "ncbi_limit": 100,
        }
        with (
            patch.object(
                inaturalist_tree_service, "fetch_observation", return_value=observation
            ),
            patch(
                "app.services.mycomap_service.create_mycomap_blast",
                return_value=created,
            ) as create_blast,
            patch(
                "app.services.mycomap_service.find_mycomap_blast_by_title",
                return_value=None,
            ),
            patch.object(
                inaturalist_tree_service,
                "set_observation_field_value",
                return_value={"id": 99},
            ) as set_field,
            patch(
                "app.api.routes.gather_mycomap_sequences_for_queue",
                side_effect=AssertionError("tree input must wait for NCBI results"),
            ),
        ):
            prepared = inaturalist_tree_service.prepare_inat_tree_job(123456789)

        self.assertEqual(prepared["status"], "waiting_for_ncbi")
        self.assertTrue(prepared["mycomap_rerun_details"]["auto_created"])
        create_blast.assert_called_once()
        set_field.assert_called_once_with(
            123456789,
            inaturalist_tree_service.MYCOMAP_BLAST_FIELD_NAME,
            created["url"],
        )

    def test_missing_mycomap_url_reuses_existing_exact_title(self):
        observation = {
            "id": 378687760,
            "ofvs": [{"name": "DNA Barcode ITS", "value": "ACGT" * 40}],
        }
        existing = {
            "blast_id": "590133",
            "url": (
                "https://mycomap.com/genetics/blast-search/"
                "inat378687760-dna-barcode-its-r590133/"
            ),
        }
        with (
            patch.object(
                inaturalist_tree_service, "fetch_observation", return_value=observation
            ),
            patch(
                "app.services.mycomap_service.find_mycomap_blast_by_title",
                return_value=existing,
            ),
            patch(
                "app.services.mycomap_service.create_mycomap_blast",
                side_effect=AssertionError("an existing search must not be duplicated"),
            ),
            patch.object(
                inaturalist_tree_service,
                "set_observation_field_value",
                return_value={"id": 100},
            ) as set_field,
        ):
            prepared = inaturalist_tree_service.prepare_inat_tree_job(378687760)

        self.assertEqual(prepared["status"], "waiting_for_ncbi")
        self.assertTrue(
            prepared["mycomap_rerun_details"]["local"]["reused_existing"]
        )
        set_field.assert_called_once_with(
            378687760,
            inaturalist_tree_service.MYCOMAP_BLAST_FIELD_NAME,
            existing["url"],
        )

    def test_accepted_blast_waits_for_result_page_without_resubmitting(self):
        observation = {
            "id": 365269897,
            "ofvs": [{"name": "DNA Barcode ITS", "value": "ACGT" * 40}],
        }
        pending = {
            "auto_created": True,
            "creation_pending": True,
            "creation_discovery_attempt": 1,
            "created_title": "iNat365269897 DNA Barcode ITS",
            "created_mycomap_url": "",
            "ncbi_poll_attempt": 0,
        }
        with (
            patch(
                "app.services.mycomap_service.find_mycomap_blast_by_title",
                return_value=None,
            ),
            patch(
                "app.services.mycomap_service.create_mycomap_blast",
                side_effect=AssertionError("an accepted search must not be resubmitted"),
            ),
        ):
            details = (
                inaturalist_tree_service._create_mycomap_blast_from_observation(
                    observation,
                    365269897,
                    pending_creation_details=pending,
                )
            )

        self.assertTrue(details["creation_pending"])
        self.assertEqual(details["creation_discovery_attempt"], 2)

    def test_pending_job_id_resolves_verified_result_page(self):
        observation = {
            "id": 346029217,
            "ofvs": [{"name": "DNA Barcode ITS", "value": "ACGT" * 40}],
        }
        pending = {
            "auto_created": True,
            "creation_pending": True,
            "creation_pending_job_id": "668497",
        }
        result_url = (
            "https://mycomap.com/genetics/blast-search/"
            "inat346029217-dna-barcode-its-r668497/"
        )
        with (
            patch("app.services.mycomap_service.find_mycomap_blast_by_known_id",
                  return_value={"blast_id": "668497", "url": result_url}) as by_id,
            patch("app.services.mycomap_service.create_mycomap_blast",
                  side_effect=AssertionError("the search must not be duplicated")),
            patch.object(inaturalist_tree_service, "set_observation_field_value",
                         return_value={"id": 1}),
        ):
            details = inaturalist_tree_service._create_mycomap_blast_from_observation(
                observation, 346029217, pending_creation_details=pending
            )

        self.assertEqual(details["created_blast_id"], "668497")
        self.assertEqual(details["created_mycomap_url"], result_url)
        self.assertFalse(details.get("creation_pending"))
        self.assertTrue(by_id.call_args.kwargs["verify_title"])

    def test_unresolved_job_id_stays_a_job_id(self):
        observation = {
            "id": 346029217,
            "ofvs": [{"name": "DNA Barcode ITS", "value": "ACGT" * 40}],
        }
        pending = {
            "auto_created": True,
            "creation_pending": True,
            "creation_pending_job_id": "668497",
        }
        with (
            patch("app.services.mycomap_service.find_mycomap_blast_by_known_id",
                  return_value=None),
            patch("app.services.mycomap_service.find_mycomap_blast_by_title",
                  return_value=None),
            patch("app.services.mycomap_service.get_mycomap_ncbi_queue_position",
                  return_value=None),
            patch("app.services.mycomap_service.create_mycomap_blast",
                  side_effect=AssertionError("the search must not be duplicated")),
        ):
            details = inaturalist_tree_service._create_mycomap_blast_from_observation(
                observation, 346029217, pending_creation_details=pending
            )

        self.assertEqual(details["creation_pending_job_id"], "668497")
        self.assertNotIn("creation_pending_blast_id", details)

    def test_auto_created_blast_waits_until_ncbi_results_exist(self):
        mycomap_url = "https://mycomap.com/genetics/blast-search/r42/"
        details = {
            "auto_created": True,
            "created_mycomap_url": mycomap_url,
            "ncbi_poll_attempt": 0,
            "warnings": [],
        }
        with (
            patch.object(
                inaturalist_tree_service,
                "fetch_observation",
                return_value={
                    "id": 123456789,
                    "taxon": {"name": "Amanita muscaria", "rank": "species"},
                },
            ),
            patch.object(
                inaturalist_tree_service,
                "extract_observation_field_value",
                return_value=mycomap_url,
            ),
            patch("app.services.mycomap_service.validate_mycomap_url", return_value="42"),
            patch(
                "app.services.mycomap_service.get_mycomap_ncbi_result_count",
                return_value=(0, []),
            ),
            patch(
                "app.services.mycomap_service.get_mycomap_ncbi_queue_status",
                return_value={"queue_position": None, "status": None, "rid": None, "source": None},
            ),
            patch(
                "app.api.routes.gather_mycomap_sequences_for_queue",
                side_effect=AssertionError("tree input must wait for an NCBI hit"),
            ),
        ):
            prepared = inaturalist_tree_service.prepare_inat_tree_job(
                123456789,
                skip_mycomap_refresh=True,
                mycomap_rerun_details=details,
            )

        self.assertEqual(prepared["status"], "waiting_for_ncbi")
        self.assertEqual(prepared["inat_genus"], "Amanita")
        self.assertEqual(
            prepared["notes"],
            "iNat # 123456789 - Amanita → Phylogenetic Tree",
        )
        self.assertEqual(prepared["mycomap_rerun_details"]["ncbi_poll_attempt"], 1)
        self.assertEqual(prepared["mycomap_rerun_details"]["ncbi_status"], "waiting")

    def test_auto_created_blast_builds_tree_after_ncbi_results_exist(self):
        mycomap_url = "https://mycomap.com/genetics/blast-search/r42/"
        details = {
            "auto_created": True,
            "created_mycomap_url": mycomap_url,
            "local_limit": 50,
            "ncbi_limit": 100,
            "ncbi_poll_attempt": 1,
            "warnings": [],
        }
        payload = {
            "sequences": [
                {"name": "AB123456 Example one", "sequence": "ACGT" * 40},
                {"name": "CD123456 Example two", "sequence": "TGCA" * 40},
            ]
        }
        with (
            patch.object(
                inaturalist_tree_service,
                "fetch_observation",
                return_value={"id": 123456789},
            ),
            patch.object(
                inaturalist_tree_service,
                "extract_observation_field_value",
                return_value=mycomap_url,
            ),
            patch("app.services.mycomap_service.validate_mycomap_url", return_value="42"),
            patch(
                "app.services.mycomap_service.get_mycomap_ncbi_result_count",
                return_value=(2, []),
            ),
            patch(
                "app.services.mycomap_service.get_mycomap_ncbi_queue_status",
                return_value={"queue_position": None, "status": None, "rid": None, "source": None},
            ),
            patch(
                "app.api.routes.gather_mycomap_sequences_for_queue",
                return_value=(payload, None),
            ),
        ):
            prepared = inaturalist_tree_service.prepare_inat_tree_job(
                123456789,
                skip_mycomap_refresh=True,
                mycomap_rerun_details=details,
            )

        self.assertEqual(prepared["job_params"]["input_type"], "pasted_sequence")
        self.assertTrue(prepared["metrics"]["mycomap_blast_auto_created"])
        self.assertTrue(prepared["metrics"]["mycomap_ncbi_blast_rebuilt"])
        self.assertIn(">AB123456 Example one", prepared["job_params"]["sequence"])

    def test_failed_ncbi_export_marks_local_tree_for_recheck(self):
        mycomap_url = "https://mycomap.com/genetics/blast-search/r42/"
        payload = {
            "sequences": [
                {"name": "Local one", "sequence": "ACGT" * 40},
                {"name": "Local two", "sequence": "TGCA" * 40},
            ],
            "failed_sources": ["ncbi"], "pending_sources": [],
        }
        with (
            patch.object(inaturalist_tree_service, "fetch_observation",
                         return_value={"id": 123456789}),
            patch.object(inaturalist_tree_service, "extract_observation_field_value",
                         return_value=mycomap_url),
            patch("app.api.routes.gather_mycomap_sequences_for_queue",
                  return_value=(payload, None)),
        ):
            prepared = inaturalist_tree_service.prepare_inat_tree_job(
                123456789, skip_mycomap_refresh=True,
            )
        rerun = prepared["metrics"]["mycomap_blast_rerun"]
        self.assertTrue(rerun["ncbi_fallback_local_only"])
        self.assertTrue(rerun["ncbi_download_failed"])
        self.assertIn("retry hourly", prepared["metrics"]["mycomap_refresh_warnings"][0])

    def test_auto_created_blast_uses_queue_position_without_probing_fasta(self):
        details = {
            "auto_created": True,
            "created_mycomap_url": "https://mycomap.com/genetics/blast-search/r42/",
            "ncbi_poll_attempt": 0,
            "warnings": [],
        }
        with (
            patch(
                "app.services.mycomap_service.get_mycomap_ncbi_queue_status",
                return_value={"queue_position": 2741, "status": "queued", "rid": None, "source": "api"},
            ),
            patch(
                "app.services.mycomap_service.get_mycomap_ncbi_result_count",
                side_effect=AssertionError("queued NCBI export must not be fetched"),
            ),
            patch(
                "app.services.mycomap_service.get_mycomap_local_result_count",
                return_value=(0, []),
            ),
        ):
            ready, updated = (
                inaturalist_tree_service._check_auto_created_mycomap_ncbi_results(
                    "42", details,
                    mycomap_url=details["created_mycomap_url"],
                )
            )

        self.assertFalse(ready)
        self.assertEqual(updated["ncbi_status"], "queued")
        self.assertEqual(updated["ncbi_queue_position"], 2741)

    def test_deep_queue_builds_from_available_local_hits_immediately(self):
        details = {
            "auto_created": True,
            "created_mycomap_url": "https://mycomap.com/genetics/blast-search/r42/",
            "ncbi_poll_attempt": 0,
            "warnings": [],
        }
        with (
            patch(
                "app.services.mycomap_service.get_mycomap_ncbi_queue_status",
                return_value={"queue_position": 2741, "status": "queued", "rid": None, "source": "api"},
            ),
            patch(
                "app.services.mycomap_service.get_mycomap_ncbi_result_count",
                side_effect=AssertionError("queued NCBI export must not be fetched"),
            ),
            patch(
                "app.services.mycomap_service.get_mycomap_local_result_count",
                return_value=(50, []),
            ),
        ):
            ready, updated = (
                inaturalist_tree_service._check_auto_created_mycomap_ncbi_results(
                    "42", details,
                    mycomap_url=details["created_mycomap_url"],
                )
            )

        self.assertTrue(ready)
        self.assertTrue(updated["ncbi_fallback_local_only"])
        self.assertIn("position 2741", updated["warnings"][-1])

    def test_batch_admission_returns_successful_ids_after_one_failure(self):
        collected = {
            "observations": [{"id": 101}, {"id": 102}, {"id": 103}],
            "skipped_existing_tree_count": 0,
            "skipped_missing_mycomap_count": 0,
        }

        def create_one(raw_input, **_kwargs):
            if raw_input == "102":
                raise inaturalist_tree_service.InatTreeError("Unable to queue observation 102.")
            return {"job_id": f"job-{raw_input}"}

        with (
            patch.object(inaturalist_tree_service, "parse_inaturalist_tree_input", return_value={}),
            patch.object(
                inaturalist_tree_service,
                "resolve_inaturalist_user_or_project",
                return_value={
                    "type": "project",
                    "scope": {"type": "project", "value": "example"},
                },
            ),
            patch.object(
                inaturalist_tree_service,
                "_collect_tree_eligible_observations",
                return_value=collected,
            ),
            patch.object(
                inaturalist_tree_service,
                "create_job_from_inat_observation",
                side_effect=create_one,
            ),
        ):
            result = inaturalist_tree_service.create_jobs_from_inat_scope(
                "example",
                resolved_type="project",
            )

        self.assertEqual(result["job_ids"], ["job-101", "job-103"])
        self.assertEqual(result["queued_count"], 2)
        self.assertEqual(result["failed_count"], 1)
        self.assertTrue(result["partial"])
        self.assertEqual(result["failed_observations"][0]["observation_id"], 102)
        self.assertIn("2 bulk tree jobs", result["message"])

    def _run_batch_with_budget(self, budget_seconds, created):
        collected = {
            "observations": [{"id": 101}, {"id": 102}],
            "skipped_existing_tree_count": 0,
            "skipped_missing_mycomap_count": 0,
        }

        def create_one(raw_input, **_kwargs):
            created.append(raw_input)
            return {"job_id": f"job-{raw_input}"}

        with (
            patch.object(inaturalist_tree_service, "BATCH_QUEUE_TIME_BUDGET_SECONDS", budget_seconds),
            patch.object(inaturalist_tree_service, "parse_inaturalist_tree_input", return_value={}),
            patch.object(
                inaturalist_tree_service,
                "resolve_inaturalist_user_or_project",
                return_value={
                    "type": "project",
                    "scope": {"type": "project", "value": "example"},
                },
            ),
            patch.object(
                inaturalist_tree_service,
                "_collect_tree_eligible_observations",
                return_value=collected,
            ),
            patch.object(
                inaturalist_tree_service,
                "create_job_from_inat_observation",
                side_effect=create_one,
            ),
        ):
            return inaturalist_tree_service.create_jobs_from_inat_scope(
                "example",
                resolved_type="project",
            )

    def test_batch_that_runs_out_of_time_before_queueing_anything_fails(self):
        created = []
        with self.assertRaises(inaturalist_tree_service.InatTreeError) as caught:
            self._run_batch_with_budget(-1, created)
        self.assertEqual(created, [])
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.details["not_queued_count"], 2)
        self.assertIn("ran out of time", str(caught.exception))

    def test_batch_that_runs_out_of_time_partway_returns_a_partial_result(self):
        clock = [0.0]
        created = []

        def create_one(raw_input, **_kwargs):
            created.append(raw_input)
            clock[0] += 1.0  # each queued job spends a second
            return {"job_id": f"job-{raw_input}"}

        collected = {
            "observations": [{"id": 101}, {"id": 102}, {"id": 103}],
            "skipped_existing_tree_count": 0,
            "skipped_missing_mycomap_count": 0,
        }
        with (
            patch.object(inaturalist_tree_service, "BATCH_QUEUE_TIME_BUDGET_SECONDS", 0.5),
            patch.object(inaturalist_tree_service.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(inaturalist_tree_service, "parse_inaturalist_tree_input", return_value={}),
            patch.object(
                inaturalist_tree_service,
                "resolve_inaturalist_user_or_project",
                return_value={
                    "type": "project",
                    "scope": {"type": "project", "value": "example"},
                },
            ),
            patch.object(
                inaturalist_tree_service,
                "_collect_tree_eligible_observations",
                return_value=collected,
            ),
            patch.object(
                inaturalist_tree_service,
                "create_job_from_inat_observation",
                side_effect=create_one,
            ),
        ):
            result = inaturalist_tree_service.create_jobs_from_inat_scope(
                "example",
                resolved_type="project",
            )

        self.assertEqual(created, ["101"])
        self.assertEqual(result["queued_count"], 1)
        self.assertEqual(result["not_queued_count"], 2)
        self.assertTrue(result["partial"])
        self.assertIn("2 more eligible observations were not queued", result["message"])

    def test_batch_within_budget_queues_everything(self):
        created = []
        result = self._run_batch_with_budget(240, created)
        self.assertEqual(result["queued_count"], 2)
        self.assertEqual(result["not_queued_count"], 0)
        self.assertFalse(result["partial"])


if __name__ == "__main__":
    unittest.main()
