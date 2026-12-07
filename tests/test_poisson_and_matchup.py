"""Unit tests for the Poisson probability engine, Venue-Split model, FPLJoe parser, and SKILL routing."""

import math
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import fpl_cli  # noqa: E402


class PoissonProbabilityTests(unittest.TestCase):
    def test_clean_sheet_prob_matches_exp_minus_lambda(self):
        self.assertAlmostEqual(fpl_cli.clean_sheet_prob(1.51215), math.exp(-1.51215), places=6)
        self.assertAlmostEqual(fpl_cli.clean_sheet_prob(0.92), math.exp(-0.92), places=6)

    def test_match_outcome_probs_sum_to_one_and_respect_symmetry(self):
        phw, pdr, paw, top3 = fpl_cli.match_outcome_probs(1.4, 1.4)
        self.assertAlmostEqual(phw + pdr + paw, 1.0, places=6)
        self.assertAlmostEqual(phw, paw, places=6)
        self.assertEqual(len(top3), 3)
        self.assertEqual((top3[0][0], top3[0][1]), (1, 1))

    def test_match_outcome_probs_favors_higher_lambda_team(self):
        phw, pdr, paw, _ = fpl_cli.match_outcome_probs(2.2, 0.8)
        self.assertAlmostEqual(phw + pdr + paw, 1.0, places=6)
        self.assertGreater(phw, paw)
        self.assertGreater(phw, 0.65)


class VenueSplitAndFallbackTests(unittest.TestCase):
    def _sample_boot_and_fixtures(self):
        teams = [
            {"id": 1, "name": "Arsenal", "short_name": "ARS"},
            {"id": 2, "name": "Leaky Away", "short_name": "LKA"},
            {"id": 3, "name": "Manchester City", "short_name": "MCI"},
            {"id": 4, "name": "Manchester United", "short_name": "MUN"},
        ]
        # Realistic 11-player-per-team FPL elements: each player accrues full team xGC (~11x team total when summed!)
        # Team 1 (ARS): ~0.8 xGC/match over 6 matches = 4.8 xGC per starter (52.8 summed across 11 starters)
        # Team 2 (LKA): ~2.0 xGC/match over 6 matches = 12.0 xGC per starter (132.0 summed across 11 starters)
        elements = []
        team_xg_total = {1: 12.0, 2: 7.0, 3: 11.0, 4: 8.0}
        team_xgc_per_player = {1: 4.8, 2: 12.0, 3: 6.0, 4: 8.5}
        for tid in (1, 2, 3, 4):
            for slot in range(11):
                elements.append({
                    "team": tid,
                    "expected_goals": f"{team_xg_total[tid] / 11.0:.4f}",
                    "expected_goals_conceded": f"{team_xgc_per_player[tid]:.4f}",
                    "minutes": 540,  # 6 matches * 90 mins each -> mins90 = 66
                })

        fixtures = []
        finished_pairs = [
            (1, 2, 3, 0), (1, 3, 2, 0), (1, 4, 2, 1), (1, 2, 2, 0),
            (2, 3, 2, 1), (2, 4, 1, 1), (3, 2, 2, 1), (4, 2, 3, 1),
            (3, 1, 1, 2), (4, 1, 0, 1), (3, 4, 1, 0), (4, 3, 0, 0),
        ]
        for idx, (h, a, hs, as_) in enumerate(finished_pairs, start=1):
            fixtures.append({
                "event": idx,
                "finished": True,
                "team_h": h,
                "team_a": a,
                "team_h_score": hs,
                "team_a_score": as_,
                "team_h_difficulty": 3,
                "team_a_difficulty": 3,
            })
        fixtures.append({
            "event": 13,
            "finished": False,
            "team_h": 1,
            "team_a": 2,
            "team_h_score": None,
            "team_a_score": None,
            "team_h_difficulty": 2,
            "team_a_difficulty": 5,
        })
        return {"teams": teams, "elements": elements}, fixtures

    def test_xgc_not_inflated_in_local_poisson_model(self):
        boot, fixtures = self._sample_boot_and_fixtures()
        teams_map = {t["id"]: t for t in boot["teams"]}
        vm = fpl_cli.build_venue_team_model(boot, fixtures)

        # Defense strength for strong defensive team (ARS) must be <= 1.1, never 2-5x inflated
        self.assertLess(vm["def_home"][1], 1.1)
        self.assertLess(vm["def_away"][1], 1.1)

        lh, la, phc, pac, _, _, _, _, src = fpl_cli.resolve_match_projection(
            13, 1, 2, teams_map, vm, joe_data=None
        )
        self.assertEqual(src, "Local-Poisson")
        self.assertGreater(lh, la)
        # Ensure projections aren't slammed into the 4.50 ceiling by 11x xGC inflation
        self.assertLess(lh, 3.5)
        self.assertLess(la, 1.5)
        self.assertAlmostEqual(phc, math.exp(-la), places=6)
        self.assertAlmostEqual(pac, math.exp(-lh), places=6)

    def test_xcs_formatting_is_consistent_and_never_percent_over_100(self):
        self.assertEqual(fpl_cli._fmt_xcs(0.40), "0.40xCS")
        self.assertEqual(fpl_cli._fmt_xcs(0.85), "0.85xCS")
        self.assertEqual(fpl_cli._fmt_xcs(1.12), "1.12xCS")

    def test_falls_back_to_local_when_ext_model_values_unparseable(self):
        boot, fixtures = self._sample_boot_and_fixtures()
        teams_map = {t["id"]: t for t in boot["teams"]}
        vm = fpl_cli.build_venue_team_model(boot, fixtures)
        joe_ext = {
            "sharp_fix": {},
            "ext_teams": {
                "ARS": {"goals": [None] * 12 + ["abc"], "cs": [None] * 12 + [0.45]},
                "LKA": {"goals": [None] * 12 + [0.80], "cs": [None] * 12 + [0.12]},
            },
            "split_fdr": {},
        }
        _, _, _, _, _, _, _, _, src = fpl_cli.resolve_match_projection(
            13, 1, 2, teams_map, vm, joe_data=joe_ext
        )
        self.assertEqual(src, "Local-Poisson")

    def test_resolve_club_accepts_common_full_names(self):
        teams_map = {
            1: {"id": 1, "name": "Man City", "short_name": "MCI"},
            2: {"id": 2, "name": "Man Utd", "short_name": "MUN"},
            3: {"id": 3, "name": "Spurs", "short_name": "TOT"},
            4: {"id": 4, "name": "Nott'm Forest", "short_name": "NFO"},
            5: {"id": 5, "name": "Newcastle", "short_name": "NEW"},
        }
        cases = {
            "Manchester City": 1,
            "Manchester United": 2,
            "Man United": 2,
            "Tottenham": 3,
            "Tottenham Hotspur": 3,
            "Nottingham Forest": 4,
            "Newcastle United": 5,
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(fpl_cli._resolve_club(teams_map, query), expected)

    def test_resolve_club_alias_does_not_match_absent_club(self):
        teams_map = {1: {"id": 1, "name": "Arsenal", "short_name": "ARS"}}
        with self.assertRaises(ValueError):
            fpl_cli._resolve_club(teams_map, "Manchester City")

    def test_resolve_club_disambiguation(self):
        boot, _ = self._sample_boot_and_fixtures()
        teams_map = {t["id"]: t for t in boot["teams"]}

        self.assertEqual(fpl_cli._resolve_club(teams_map, "ars"), 1)
        self.assertEqual(fpl_cli._resolve_club(teams_map, "Arsenal"), 1)
        self.assertEqual(fpl_cli._resolve_club(teams_map, "Leaky"), 2)

        with self.assertRaises(ValueError) as ctx:
            fpl_cli._resolve_club(teams_map, "Manchester")
        self.assertIn("Ambiguous club", str(ctx.exception))
        self.assertIn("MCI", str(ctx.exception))
        self.assertIn("MUN", str(ctx.exception))

        with self.assertRaises(ValueError):
            fpl_cli._resolve_club(teams_map, "NonExistentFC")

    def test_fallback_note_helper(self):
        self.assertIn("fpljoe.com unavailable", fpl_cli._projection_fallback_note(None, ["Local-Poisson"]))
        self.assertIn("Local-Poisson", fpl_cli._projection_fallback_note({"sharp_fix": {}}, ["Local-Poisson"]))
        self.assertIsNone(fpl_cli._projection_fallback_note({"sharp_fix": {}}, ["FPLJoe-Sharp"]))


class FplJoeParserTests(unittest.TestCase):
    def test_parse_fpljoe_payload_full_schema(self):
        sample_payload = {
            "latestSnapshotTs": "2026-12-07T06:30:50Z",
            "fixtureDifficulty": {
                "teams": [
                    {"teamId": 5, "abbreviation": "ARS"},
                    {"teamId": 2, "abbreviation": "BOU"},
                ],
                "split": {
                    "attack": {
                        "teams": [
                            {"teamId": 5, "fixtureDifficulty": {"home": 5, "away": 5}},
                            {"teamId": 2, "fixtureDifficulty": {"home": 3, "away": 4}},
                        ]
                    },
                    "defense": {
                        "teams": [
                            {"teamId": 5, "fixtureDifficulty": {"home": 4, "away": 5}},
                            {"teamId": 2, "fixtureDifficulty": {"home": 2, "away": 4}},
                        ]
                    },
                },
            },
            "projectionsByPeriod": {
                "15": {
                    "fixtures": [
                        {
                            "homeTeamCode": "ARS",
                            "awayTeamCode": "BOU",
                            "lambdaHome": 1.90,
                            "lambdaAway": 0.92,
                            "pHomeCs": 0.40,
                            "pAwayCs": 0.15,
                            "homeFixtureDifficulty": 3,
                            "awayFixtureDifficulty": 5,
                        }
                    ]
                },
                "17": {
                    "fixtures": [
                        {
                            "homeTeamCode": "ARS",
                            "awayTeamCode": "BOU",
                            "lambdaHome": None,
                            "lambdaAway": None,
                        }
                    ]
                },
            },
            "supplementalProjectionModels": {
                "pl-v1.1": {
                    "teams": [
                        {"teamId": 5, "goals": [None] * 16 + [2.15], "cleanSheets": [None] * 16 + [0.42]},
                        {"teamId": 2, "goals": [None] * 16 + [1.05], "cleanSheets": [None] * 16 + [0.18]},
                    ]
                }
            },
        }
        parsed = fpl_cli.parse_fpljoe_payload(sample_payload)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["snapshot_ts"], "2026-12-07T06:30:50Z")
        self.assertIn((15, "ARS", "BOU"), parsed["sharp_fix"])
        self.assertNotIn((17, "ARS", "BOU"), parsed["sharp_fix"])
        self.assertEqual(parsed["sharp_fix"][(15, "ARS", "BOU")]["lam_h"], 1.90)
        self.assertEqual(parsed["ext_teams"]["ARS"]["goals"][16], 2.15)
        self.assertEqual(parsed["split_fdr"][("attack", "BOU", "home")], 3)
        self.assertEqual(parsed["split_fdr"][("defense", "BOU", "home")], 2)

    def test_parse_fpljoe_payload_invalid_input(self):
        self.assertIsNone(fpl_cli.parse_fpljoe_payload(None))
        self.assertIsNone(fpl_cli.parse_fpljoe_payload(["not", "a", "dict"]))

    def test_parse_fpljoe_payload_skips_malformed_numeric_rows(self):
        raw = {
            "fixtureDifficulty": {
                "teams": [
                    {"teamId": 1, "abbreviation": "ARS"},
                    {"teamId": 2, "abbreviation": "BOU"},
                ],
                "split": {
                    "defense": {
                        "teams": [
                            {"teamId": 1, "fixtureDifficulty": {"home": "N/A", "away": 3}},
                        ]
                    }
                },
            },
            "projectionsByPeriod": {
                "15": {
                    "fixtures": [
                        {"homeTeamCode": "ARS", "awayTeamCode": "BOU", "lambdaHome": "abc", "lambdaAway": 1.0},
                        {"homeTeamCode": "BOU", "awayTeamCode": "ARS", "lambdaHome": 1.2, "lambdaAway": 0.8},
                    ]
                }
            },
        }
        parsed = fpl_cli.parse_fpljoe_payload(raw)
        self.assertIsNotNone(parsed)
        self.assertNotIn((15, "ARS", "BOU"), parsed["sharp_fix"])
        self.assertIn((15, "BOU", "ARS"), parsed["sharp_fix"])
        self.assertNotIn(("defense", "ARS", "home"), parsed["split_fdr"])
        self.assertEqual(parsed["split_fdr"][("defense", "ARS", "away")], 3)

    def test_get_fpljoe_data_returns_none_when_payload_parse_raises(self):
        with patch.object(fpl_cli, "fetch_json_cached", return_value=({"schema": "drifted"}, False)), \
                patch.object(fpl_cli, "parse_fpljoe_payload", side_effect=ValueError("bad schema")):
            self.assertIsNone(fpl_cli.get_fpljoe_data("2026/27"))


class SkillDocRoutingTests(unittest.TestCase):
    def test_skill_md_triggers_and_references_disambiguated(self):
        skill_md = (ROOT_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("matchups and Home/Away venue splits", skill_md)
        self.assertIn("Fixture odds / clean sheets / home-away form / H2H record", skill_md)
        self.assertIn("mini-league H2H", skill_md)
        self.assertIn("Local-Poisson", skill_md)
        matchup_line = next(line for line in skill_md.splitlines() if "fpl_cli.py\" matchup" in line)
        self.assertIn("strategy-and-chips.md", matchup_line)
        self.assertNotIn("data-protocols.md", matchup_line)

    def test_reference_docs_stay_simple_and_consistent(self):
        data_protocols = (ROOT_DIR / "references" / "data-protocols.md").read_text(encoding="utf-8")
        self.assertNotIn("Poisson grid", data_protocols)
        self.assertNotIn("Bayesian-Shrunk", data_protocols)

        strategy = (ROOT_DIR / "references" / "strategy-and-chips.md").read_text(encoding="utf-8")
        self.assertIn("model estimates", strategy)

        new_season = (ROOT_DIR / "references" / "new-season-guide.md").read_text(encoding="utf-8")
        self.assertIn("league-average priors", new_season)

        readme = (ROOT_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn("clean-sheet chance this Gameweek", readme)
        self.assertIn("tests/", readme)


if __name__ == "__main__":
    unittest.main()
