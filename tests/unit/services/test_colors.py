from src.services.plotting import colors
from src.services.plotting.colors import (
    _resolve_team_color,
    get_driver_color,
    get_team_color,
)


class TestLegacyBehaviorUnchanged:
    """Calls without a year must return exactly what the pre-existing hardcoded
    dictionaries returned, so existing plots do not change."""

    def test_get_driver_color_tla(self):
        assert get_driver_color("VER") == "#3671C6"

    def test_get_driver_color_full_name(self):
        assert get_driver_color("Hamilton") == "#E80020"

    def test_get_team_color_alias(self):
        assert get_team_color("mclaren") == "#FF8000"

    def test_get_team_color_full_name(self):
        assert get_team_color("Red Bull Racing") == "#3671C6"

    def test_unknown_driver_is_white_when_not_in_any_year(self):
        assert get_driver_color("ZZZ") == "#FFFFFF"

    def test_unknown_team_is_white_when_not_in_any_year(self):
        assert get_team_color("Not A Team") == "#FFFFFF"


class Test2026Lookups:
    """Drivers/teams only present in the 2026 grid must resolve via teams.json."""

    def test_driver_only_in_2026_data_is_not_white(self):
        # Lindblad (Racing Bulls) has no entry in the legacy hardcoded dict.
        color = get_driver_color("LIN", 2026)
        assert color != "#FFFFFF"

    def test_teammates_get_different_colors(self):
        first = get_driver_color("LAW", 2026)
        second = get_driver_color("LIN", 2026)
        assert first != second
        assert first != "#FFFFFF"
        assert second != "#FFFFFF"

    def test_team_lookup_by_year(self):
        assert get_team_color("Red Bull Racing", 2026) == "#3671C6"

    def test_team_lookup_by_short_name(self):
        assert get_team_color("MCL", 2026) == "#FF8000"

    def test_unknown_driver_for_known_year_is_white(self):
        assert get_driver_color("ZZZ", 2026) == "#FFFFFF"

    def test_unknown_team_for_known_year_is_white(self):
        assert get_team_color("Not A Team", 2026) == "#FFFFFF"


class TestTeamColorFallbackGuard:
    """The white/missing-colour guard is exercised directly against constructed
    entries, since the current teams.json data may not itself contain a white or
    missing colour for these teams."""

    def test_audi_fallback_on_white(self):
        assert _resolve_team_color({"name": "Audi", "color": "#FFFFFF"}) == "#BB0A30"

    def test_audi_fallback_on_missing(self):
        assert _resolve_team_color({"name": "Audi"}) == "#BB0A30"

    def test_cadillac_fallback_on_white(self):
        assert _resolve_team_color({"name": "Cadillac", "color": "#ffffff"}) == "#0B2C5A"

    def test_haas_fallback_on_missing(self):
        assert _resolve_team_color({"name": "Haas", "color": ""}) == "#B6BABD"

    def test_unmapped_team_fallback_is_white(self):
        assert _resolve_team_color({"name": "Some New Team", "color": "#FFFFFF"}) == "#FFFFFF"

    def test_real_color_passes_through_unchanged(self):
        assert _resolve_team_color({"name": "Ferrari", "color": "#E80020"}) == "#E80020"


class TestModuleLoading:
    def test_teams_data_is_cached(self):
        colors._load_teams_data.cache_clear()
        first = colors._load_teams_data()
        second = colors._load_teams_data()
        assert first is second


class TestContrastHelpers:
    """Year-aware lookups lift colours that vanish on the dark canvas; legacy ones do not."""

    def test_legible_on_dark_lifts_a_too_dark_colour(self):
        lifted = colors.legible_on_dark("#42423e")
        assert lifted.lower() != "#42423e"
        assert colors.relative_luminance(lifted) >= colors.MIN_LUMINANCE

    def test_legible_on_dark_leaves_bright_colours_alone(self):
        assert colors.legible_on_dark("#E80020") == "#E80020"

    def test_legible_on_dark_returns_unparsable_unchanged(self):
        assert colors.legible_on_dark("not-a-colour") == "not-a-colour"

    def test_cadillac_2026_is_legible(self):
        color = get_team_color("Cadillac", 2026)
        assert color.lower() != "#42423e"
        assert colors.relative_luminance(color) >= colors.MIN_LUMINANCE

    def test_ferrari_2026_unchanged(self):
        assert get_team_color("Ferrari", 2026) == "#E80020"

    def test_legacy_ferrari_unchanged(self):
        assert get_team_color("Ferrari") == "#E80020"

    def test_color_distance_identical_is_zero(self):
        assert colors.color_distance("#27F4D2", "#27F4D2") == 0

    def test_color_distance_mercedes_vs_silver_is_clear(self):
        assert colors.color_distance("#27F4D2", "#E8ECEF") >= colors.MIN_PAIR_DELTA_E

    def test_color_distance_unparsable_is_inf(self):
        assert colors.color_distance("nope", "#27F4D2") == float("inf")
        assert colors.color_distance("#27F4D2", "") == float("inf")

    def test_pair_colors_identical_mercedes_gets_silver(self):
        assert colors.pair_colors("#27F4D2", "#27F4D2", "Mercedes") == (
            "#27F4D2", colors.TEAMMATE_ALT_COLORS["mercedes"])

    def test_pair_colors_identical_ferrari_gets_yellow(self):
        assert colors.pair_colors("#E80020", "#E80020", "Ferrari") == (
            "#E80020", colors.TEAMMATE_ALT_COLORS["ferrari"])

    def test_pair_colors_distinct_colours_unchanged(self):
        assert colors.pair_colors("#3671C6", "#FF8000", "McLaren") == ("#3671C6", "#FF8000")

    def test_pair_colors_unknown_team_still_separates(self):
        a, b = colors.pair_colors("#3671C6", "#3671C6", "Not A Team")
        assert a == "#3671C6"
        assert colors.color_distance(a, b) >= colors.MIN_PAIR_DELTA_E

    def test_get_driver_team(self):
        assert colors.get_driver_team("RUS", 2026) == "Mercedes"

    def test_get_driver_team_unknown_driver(self):
        assert colors.get_driver_team("ZZZ", 2026) is None

    def test_every_2026_teammate_alt_contrasts_with_the_team_colour(self):
        teams_2026 = colors._load_teams_data()["2026"]
        checked = 0
        for entry in teams_2026:
            alt = colors.TEAMMATE_ALT_COLORS.get(entry["name"].lower())
            if alt is None:
                continue
            base = colors.legible_on_dark(colors._resolve_team_color(entry))
            assert colors.color_distance(base, alt) >= colors.MIN_PAIR_DELTA_E, entry["name"]
            checked += 1
        assert checked >= 8


class TestCanonicalTeam:
    """Official/alternate spellings must resolve to the teams.json name."""

    def test_official_names(self):
        assert colors.canonical_team("Haas F1 Team") == "Haas"
        assert colors.canonical_team("Oracle Red Bull Racing") == "Red Bull Racing"
        assert colors.canonical_team("Red Bull Racing RBPT") == "Red Bull Racing"
        assert colors.canonical_team("Scuderia Ferrari HP") == "Ferrari"
        assert colors.canonical_team("Visa Cash App Racing Bulls F1 Team") == "Racing Bulls"
        assert colors.canonical_team("Visa Cash App RB") == "Racing Bulls"
        assert colors.canonical_team("RB") == "Racing Bulls"
        assert colors.canonical_team("Cadillac F1 Team") == "Cadillac"

    def test_sauber_becomes_audi_from_2026(self):
        for name in ("Kick Sauber", "Stake F1 Team Kick Sauber", "Sauber"):
            assert colors.canonical_team(name, 2025) == "Kick Sauber"
            assert colors.canonical_team(name) == "Kick Sauber"
            assert colors.canonical_team(name, 2026) == "Audi"

    def test_unknown_and_empty_pass_through(self):
        assert colors.canonical_team("Not A Team") == "Not A Team"
        assert colors.canonical_team("") == ""
        assert colors.canonical_team(None) == ""


class TestOfficialNamesNeverWhite:
    def test_haas_official_name_2026(self):
        assert get_team_color("Haas F1 Team", 2026) == "#B6BABD"

    def test_audi_2026(self):
        assert get_team_color("Audi", 2026).upper() == "#FF5226"

    def test_cadillac_2026_is_not_white(self):
        assert get_team_color("Cadillac", 2026) != "#FFFFFF"

    def test_kick_sauber_in_2026_resolves_to_audi_colour(self):
        assert get_team_color("Kick Sauber", 2026) == get_team_color("Audi", 2026)

    def test_kick_sauber_before_2026_keeps_its_green(self):
        assert get_team_color("Stake F1 Team Kick Sauber", 2025) == "#52E252"

    def test_legacy_lookup_handles_new_teams_and_official_names(self):
        assert get_team_color("Haas F1 Team") == "#B6BABD"
        assert get_team_color("Audi") != "#FFFFFF"
        assert get_team_color("Cadillac") != "#FFFFFF"

    def test_unknown_team_is_still_white(self):
        assert get_team_color("Not A Team", 2026) == "#FFFFFF"
        assert get_team_color("", 2026) == "#FFFFFF"
        assert get_team_color(None, 2026) == "#FFFFFF"

    def test_every_listed_team_is_coloured(self):
        for year in (2024, 2025, 2026):
            for entry in colors._load_teams_data()[str(year)]:
                assert get_team_color(entry["name"], year) != "#FFFFFF", (year, entry["name"])

    def test_resolve_team_color_none_colour_uses_fallback(self):
        assert _resolve_team_color({"name": "Audi", "color": None}) == "#BB0A30"

    def test_driver_color_falls_back_to_team(self):
        assert get_driver_color("ZZZ", 2026, team="Haas F1 Team") == "#B6BABD"
        assert get_driver_color("ZZZ", 2026) == "#FFFFFF"


class TestOneColourPerTeam:
    """Every payload answers with the same colour for the same car (Hub audit, Dec 2026)."""

    def test_drivers_share_their_teams_colour_whatever_upstream_sent(self):
        audi = colors.get_team_color("Audi", 2026)
        assert colors.driver_api_color("HUL", "Audi", 2026, "#F50537") == audi
        assert colors.driver_api_color("HUL", None, 2026, "#52E252") == audi
        assert colors.driver_api_color("CAM", "Haas F1 Team", 2026, "#9C9FA2") == colors.get_team_color("Haas", 2026)
        assert colors.driver_api_color("VER", "Red Bull Racing", 2026, "#4781D7") == "#3671C6"

    def test_unknown_team_keeps_the_upstream_colour(self):
        assert colors.driver_api_color("XXX", "Brawn GP", 2026, "B8FD6E") == "#B8FD6E"
        assert colors.driver_api_color("XXX", None, 2026) == "#FFFFFF"

    def test_stored_rows_are_brought_to_the_current_palette(self):
        rows = [{"Driver": "HUL", "Average Throttle (%)": 60.0, "Color": "#52E252"}]
        fresh = colors.refresh_payload_colors("throttle_comparison", rows, 2026)
        assert fresh == [{"Driver": "HUL", "Average Throttle (%)": 60.0, "Color": colors.get_team_color("Audi", 2026)}]
        assert rows[0]["Color"] == "#52E252"

    def test_a_driver_who_changed_teams_keeps_the_colour_stored_then(self):
        racing_bulls = colors.get_team_color("Racing Bulls", 2025)
        rows = [{"Driver": "TSU", "Color": racing_bulls}]     # teams.json lists TSU at Red Bull
        assert colors.refresh_payload_colors("throttle_comparison", rows, 2025) == rows

    def test_nested_driver_list_and_pair_charts(self):
        story = {"drivers": [{"driver": "HUL", "team": "Audi", "color": "#F50537"}], "key_moments": []}
        assert colors.refresh_payload_colors("race_story", story, 2026)["drivers"][0]["color"] == \
            colors.get_team_color("Audi", 2026)
        duel = {"driver1_color": "#E80020", "driver2_color": "#FFD500"}
        assert colors.refresh_payload_colors("corner_duel_HAM_LEC", duel, 2026) is duel

    def test_stored_pairs_are_refreshed_and_stay_apart(self):
        old = {"driver1": "HAM", "driver2": "LEC", "driver1_color": "#E80020", "driver2_color": "#DC143C"}
        fresh = colors.refresh_payload_colors("track_comparison_HAM_LEC", old, 2026)
        assert (fresh["driver1_color"], fresh["driver2_color"]) == ("#E80020", "#FFD500")
        assert colors.refresh_payload_colors("track_comparison_HAM_LEC", fresh, 2026) == fresh
