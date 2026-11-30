"""Comprehensive tests for v1.0.9 audit fixes across client, sensors, history, button, and options."""

from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo
import pytest

from custom_components.techem_energycoach.button import TechemImportHistoryButton
from custom_components.techem_energycoach.client import (
    MeterReading,
    TechemAuthError,
    TechemData,
    TechemEnergyCoachClient,
)
from custom_components.techem_energycoach.config_flow import OptionsFlowHandler
from custom_components.techem_energycoach.const import (
    CONF_ENABLED_METERS,
    CONF_GRANULARITY,
    CONF_INCLUDE_ANNUAL_HISTORY,
    CONF_SCAN_INTERVAL,
    DOMAIN,
    GRANULARITY_BIMONTHLY,
    METER_TYPE_COLD_WATER,
    METER_TYPE_HEAT,
    METER_TYPE_HOT_WATER,
)
from custom_components.techem_energycoach.historical_import import (
    async_import_techem_history,
    build_meter_statistics_timeline,
)
from custom_components.techem_energycoach.sensor import (
    TechemLastReadingDateSensor,
    TechemMeterSensor,
)


def _make_bimonthly_rows(prefix_vals: list[tuple[str, str]]) -> str:
    return "".join(f"<tr><td>{d}</td><td>{v}</td></tr>" for d, v in prefix_vals)


def test_bimonthly_parser_ignores_outer_wrapper_table():
    """Verify nested WebDev layout tables do NOT overwrite eau_chaude with eau_froide."""
    dates = [
        "2026/06/15", "2026/06/30", "2026/07/15", "2026/07/31",
        "2026/08/15", "2026/08/31", "2026/09/15", "2026/09/30",
        "2026/10/15", "2026/10/31", "2026/11/15", "2026/11/30",
    ]
    hot_rows = _make_bimonthly_rows([(d, str(10 + i)) for i, d in enumerate(dates)])
    heat_rows = _make_bimonthly_rows([(d, str(100 + i)) for i, d in enumerate(dates)])
    cold_rows = _make_bimonthly_rows([(d, str(50 + i)) for i, d in enumerate(dates)])

    # Mirrors real Techem WebDev 26 DOM: one outer <div id="page"><table> wrapping all inner leaf tables
    html = f"""
    <html><body>
      <div id="page">
        <table><tr><td>
          <div id="dwwA7">
            <table>
              <tr><td id="tzA11">Eau chaude</td></tr>
              <tr><td><table id="ctzA8">{hot_rows}</table></td></tr>
            </table>
          </div>
          <div id="dwwA40">
            <table>
              <tr><td id="tzA46">Divers</td></tr>
              <tr><td><table id="ctzA42">{heat_rows}</table></td></tr>
            </table>
          </div>
          <div id="dwwA26">
            <table>
              <tr><td id="tzA36">Eau froide</td></tr>
              <tr><td><table id="ctzA27">{cold_rows}</table></td></tr>
            </table>
          </div>
        </td></tr></table>
      </div>
    </body></html>
    """

    client = TechemEnergyCoachClient("u", "p")
    parsed = client._parse_bimonthly_html(html)

    assert set(parsed.keys()) == {"eau_chaude", "eau_froide", "chauffage"}
    assert parsed["eau_chaude"]["2026/11/30"] == 21.0
    assert parsed["eau_froide"]["2026/11/30"] == 61.0
    assert parsed["chauffage"]["2026/11/30"] == 111.0
    assert parsed["eau_chaude"] != parsed["eau_froide"]


def test_fetch_data_detects_m53_dropdown_for_bimonthly():
    """Verify fetch_data dynamically detects M53 on monthly view and sends M53=3 for bimonthly."""
    mock_sess = MagicMock()
    monthly_html = """
    <html><body>
      <form action="/WEBENERGY_OCCUPANTS/MONTHLY_ACT">
        <select name="M53">
          <option value="1">Comparaison</option>
          <option value="2" selected>Totaux mensuels</option>
          <option value="3">Totaux bimensuels</option>
        </select>
      </form>
    </body></html>
    """
    bimonthly_html = "<html><body></body></html>"

    mock_sess.post.side_effect = [
        MagicMock(status_code=200, text=monthly_html),
        MagicMock(status_code=200, text=bimonthly_html),
    ]

    with patch("requests.Session", return_value=mock_sess):
        client = TechemEnergyCoachClient("u", "p")

        def mock_login():
            client._post_action = "https://energycoach.techem.be/LOGIN_ACT"
            return "<html></html>"

        client.login = MagicMock(side_effect=mock_login)
        client._parse_monthly_page = MagicMock(return_value=TechemData(building_info="B"))
        client._parse_bimonthly_html = MagicMock(return_value={})

        client.fetch_data()

        assert mock_sess.post.call_count == 2
        # First POST selects M43=2 (monthly)
        assert mock_sess.post.call_args_list[0].kwargs["data"]["M43"] == "2"
        # Second POST dynamically detected M53 and sent M53=3 (bimonthly)
        second_payload = mock_sess.post.call_args_list[1].kwargs["data"]
        assert second_payload["WD_BUTTON_CLICK_"] == "M53"
        assert second_payload["M53"] == "3"
        # Session is closed after fetch
        assert mock_sess.close.called


def test_parse_monthly_extracts_last_reading_date_and_aggregates_multi_meters():
    """Verify Block 0 Derniers Relevés date extraction and multi-meter family aggregation."""
    block0 = (
        r"\x3CCOLONNES\x3E"
        r'\x3CCOLONNE TITRE="Identifiant" /\x3E'
        r'\x3CCOLONNE TITRE="Code immeuble" /\x3E'
        r'\x3CCOLONNE TITRE="Date relevé" /\x3E'
        r'\x3CCOLONNE TITRE="Type de travail" /\x3E'
        r"\x3C/COLONNES\x3E\x3CLIGNES\x3E"
        r"\x3CLIGNE\x3E\x3CCOLONNE\x3E\x3C/COLONNE\x3E\x3CCOLONNE\x3E\x3C/COLONNE\x3E"
        r"\x3CCOLONNE\x3E27/11/2026\x3C/COLONNE\x3E\x3CCOLONNE\x3E  Derniers Relevés\x3C/COLONNE\x3E\x3C/LIGNE\x3E"
        r"\x3C/LIGNES\x3E"
    )
    empty_block = (
        r"\x3CCOLONNES\x3E\x3CCOLONNE TITRE=\"Compteur\" /\x3E\x3C/COLONNES\x3E\x3CLIGNES\x3E\x3C/LIGNES\x3E"
    )
    two_hot_meters = (
        r"\x3CCOLONNES\x3E"
        r'\x3CCOLONNE TITRE="Compteur" /\x3E'
        r'\x3CCOLONNE TITRE="Localisation" /\x3E'
        r'\x3CCOLONNE TITRE="2026/10" /\x3E'
        r'\x3CCOLONNE TITRE="2026/11" /\x3E'
        r"\x3C/COLONNES\x3E\x3CLIGNES\x3E"
        r"\x3CLIGNE\x3E\x3CCOLONNE\x3E111111\x3C/COLONNE\x3E\x3CCOLONNE\x3ECuisine\x3C/COLONNE\x3E"
        r"\x3CCOLONNE\x3E10\x3C/COLONNE\x3E\x3CCOLONNE\x3E15\x3C/COLONNE\x3E\x3C/LIGNE\x3E"
        r"\x3CLIGNE\x3E\x3CCOLONNE\x3E222222\x3C/COLONNE\x3E\x3CCOLONNE\x3ESalle de bain\x3C/COLONNE\x3E"
        r"\x3CCOLONNE\x3E20\x3C/COLONNE\x3E\x3CCOLONNE\x3E25\x3C/COLONNE\x3E\x3C/LIGNE\x3E"
        r"\x3C/LIGNES\x3E"
    )
    html = f"<html><script>{block0} {empty_block} {two_hot_meters}</script></html>"

    client = TechemEnergyCoachClient("u", "p")
    data = client._parse_monthly_page(html)

    assert data.last_reading_date == "2026-11-27"
    assert "eau_chaude" in data.meters
    hw = data.meters["eau_chaude"]
    assert hw.meter_id == "111111"
    assert hw.location == "Cuisine, Salle de bain"
    assert hw.monthly_consumption == {"2026/10": 30.0, "2026/11": 40.0}
    assert hw.current_value_raw == 40.0
    assert hw.current_value_m3_or_units == 4.0
    assert set(hw.sub_meters.keys()) == {"111111", "222222"}
    assert hw.sub_meters["111111"]["current_value"] == 1.5
    assert hw.sub_meters["222222"]["current_value"] == 2.5


def test_declare_champ_regex_does_not_leak_across_widgets():
    """Verify DeclareChamp parsing is strictly bounded to a single JS statement."""
    html = """
    <script>
      clWDUtil.DeclareChamp("A10", void 0, void 0, void 0, WDChamp, []);
      clWDUtil.DeclareChamp("A19", void 0, void 0, void 0, WDGraphe, [
        {"m_tabValeur": [1745, 1940, 0]},
        {"m_tabValeur": [" 2024", " 2025", " 2026"]}
      ]);
    </script>
    """
    client = TechemEnergyCoachClient("u", "p")
    hist = client._parse_apartment_annual_history(html)

    assert hist["chauffage"] == {2024: 1745.0, 2025: 1940.0}
    # A10 had no m_tabValeur; must NOT steal A19's data!
    assert hist["repartiteur"] == {}


def test_annual_history_timestamp_stays_in_correct_year_for_belgium_cet():
    """Verify annual statements are stamped at 12:00 UTC on Dec 31 so CET (UTC+1) stays in year y."""
    meter = MeterReading(
        meter_id="60828705",
        meter_type=METER_TYPE_HOT_WATER,
        location="Indéfini",
        current_month="2026/11",
        current_value_raw=47.0,
        current_value_m3_or_units=4.7,
        exercise_total_raw=541.0,
        exercise_total_m3_or_units=54.1,
        monthly_consumption={"2025/12": 39.0, "2026/11": 47.0},
    )
    timeline = build_meter_statistics_timeline(
        m_type=METER_TYPE_HOT_WATER,
        meter=meter,
        apartment_annual_history={"eau_chaude": {2024: 21.2, 2025: 29.7}},
        include_annual_history=True,
        granularity=GRANULARITY_BIMONTHLY,
        now=datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc),
    )

    brussels = ZoneInfo("Europe/Brussels")
    dt_2024, delta_2024, _ = timeline[0]
    assert delta_2024 == 21.2
    assert dt_2024.astimezone(brussels).year == 2024
    assert dt_2024.astimezone(brussels).month == 12
    assert dt_2024.astimezone(brussels).day == 31


def test_bimonthly_timeline_skips_future_zero_quinzaine():
    """Verify mid-month import on day 10 skips future day-16 zero quinzaine."""
    meter = MeterReading(
        meter_id="60828705",
        meter_type=METER_TYPE_HOT_WATER,
        location="Indéfini",
        current_month="2026/11",
        current_value_raw=15.0,
        current_value_m3_or_units=1.5,
        exercise_total_raw=15.0,
        exercise_total_m3_or_units=1.5,
        bimonthly_consumption={
            "2026/11/15": 15.0,  # starts Nov 1 (past)
            "2026/11/30": 0.0,   # starts Nov 16 (FUTURE on Nov 10!)
        },
    )
    timeline = build_meter_statistics_timeline(
        m_type=METER_TYPE_HOT_WATER,
        meter=meter,
        include_annual_history=False,
        granularity=GRANULARITY_BIMONTHLY,
        now=datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc),
    )

    assert len(timeline) == 1
    assert timeline[0][0] == datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    assert timeline[0][1] == 1.5


@pytest.mark.asyncio
async def test_short_term_seeding_uses_full_month_live_state_not_second_quinzaine():
    """Verify StatisticsShortTerm is seeded with live full-month state to prevent double-counting."""
    meter = MeterReading(
        meter_id="60828705",
        meter_type=METER_TYPE_HOT_WATER,
        location="Indéfini",
        current_month="2026/11",
        current_value_raw=47.0,
        current_value_m3_or_units=4.7,  # Live sensor value = 2.7 + 2.0 = 4.7 m3!
        exercise_total_raw=47.0,
        exercise_total_m3_or_units=4.7,
        bimonthly_consumption={
            "2026/11/15": 27.0,  # 2.7 m3
            "2026/11/30": 20.0,  # 2.0 m3 (2nd quinzaine only!)
        },
    )
    data = TechemData(building_info="Test", meters={"eau_chaude": meter})

    hass = MagicMock()
    hass.config.components = ["recorder"]
    recorder_mock = MagicMock()

    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder_mock),
        patch("homeassistant.components.recorder.models.StatisticData", side_effect=lambda **kw: kw),
        patch("homeassistant.helpers.entity_registry.async_get", return_value=MagicMock(async_get_entity_id=MagicMock(return_value=None))),
    ):
        await async_import_techem_history(
            hass=hass,
            data=data,
            include_annual_history=False,
            granularity=GRANULARITY_BIMONTHLY,
        )

    assert recorder_mock.async_import_statistics.called
    seed_rows = recorder_mock.async_import_statistics.call_args[0][1]
    assert len(seed_rows) == 1
    # State MUST be 4.7 (full month live state), NOT 2.0 (2nd quinzaine)!
    assert seed_rows[0]["state"] == 4.7
    assert seed_rows[0]["sum"] == 4.7


def test_sensor_month_rollover_steps():
    """Verify month rollover logic captures missed closing delta and forces reset when new >= prev."""
    meter = MeterReading(
        meter_id="60828705",
        meter_type=METER_TYPE_HOT_WATER,
        location="Indéfini",
        current_month="2026/11",
        current_value_raw=48.0,
        current_value_m3_or_units=4.8,
        exercise_total_raw=48.0,
        exercise_total_m3_or_units=4.8,
        monthly_consumption={"2026/11": 48.0},
    )
    coord = MagicMock()
    coord.data = TechemData(
        building_info="Test",
        meters={"eau_chaude": meter},
        last_reading_date="2026-11-27",
    )
    entry = MagicMock()
    entry.entry_id = "e1"
    entry.data = {"username": "u"}

    sensor = TechemMeterSensor(coord, entry, meter, METER_TYPE_HOT_WATER)
    sensor._last_month = "2026/11"
    sensor._last_value = 4.8

    # Case 1: Normal clean decreasing rollover (4.8 finalized at 4.8, Dec starts at 0.2 < 4.8) -> no extra steps!
    m_clean = MeterReading(
        meter_id="60828705",
        meter_type=METER_TYPE_HOT_WATER,
        location="Indéfini",
        current_month="2026/12",
        current_value_raw=2.0,
        current_value_m3_or_units=0.2,
        exercise_total_raw=50.0,
        exercise_total_m3_or_units=5.0,
        monthly_consumption={"2026/11": 48.0, "2026/12": 2.0},
    )
    assert sensor._compute_rollover_steps(m_clean) == []

    # Case 2: Closing month grew from 4.8 -> 5.0 while Dec opened at 0.2 -> must emit [5.0] first!
    m_missed = MeterReading(
        meter_id="60828705",
        meter_type=METER_TYPE_HOT_WATER,
        location="Indéfini",
        current_month="2026/12",
        current_value_raw=2.0,
        current_value_m3_or_units=0.2,
        exercise_total_raw=52.0,
        exercise_total_m3_or_units=5.2,
        monthly_consumption={"2026/11": 50.0, "2026/12": 2.0},
    )
    assert sensor._compute_rollover_steps(m_missed) == [5.0]

    # Case 3: Vacation/low month (0.3) followed by higher opening (0.5 >= 0.3) -> must emit [0.0] reset!
    sensor._last_month = "2026/08"
    sensor._last_value = 0.3
    m_higher = MeterReading(
        meter_id="60828705",
        meter_type=METER_TYPE_HOT_WATER,
        location="Indéfini",
        current_month="2026/09",
        current_value_raw=5.0,
        current_value_m3_or_units=0.5,
        exercise_total_raw=8.0,
        exercise_total_m3_or_units=0.8,
        monthly_consumption={"2026/08": 3.0, "2026/09": 5.0},
    )
    assert sensor._compute_rollover_steps(m_higher) == [0.0]

    # Diagnostic LastReadingDateSensor parses ISO date
    diag = TechemLastReadingDateSensor(coord, entry)
    assert diag.native_value == date(2026, 11, 27)


@pytest.mark.asyncio
async def test_options_flow_rejects_empty_meters():
    """Verify OptionsFlowHandler validates that at least one meter remains enabled."""
    config_entry = MagicMock()
    config_entry.entry_id = "test_entry_id"
    config_entry.options = {CONF_ENABLED_METERS: ["eau_chaude"]}
    config_entry.data = {}

    handler = OptionsFlowHandler(config_entry)
    hass = MagicMock()
    hass.data = {DOMAIN: {}}
    handler.hass = hass

    result = await handler.async_step_init(
        user_input={
            CONF_ENABLED_METERS: [],
            CONF_SCAN_INTERVAL: 86400,
            CONF_INCLUDE_ANNUAL_HISTORY: True,
            CONF_GRANULARITY: GRANULARITY_BIMONTHLY,
        }
    )
    assert result["type"] == "form"
    assert result["errors"]["base"] == "no_meters_selected"


@pytest.mark.asyncio
async def test_import_button_refreshes_coordinator_before_import():
    """Verify clicking the Import History button always fetches fresh data from Techem first."""
    coordinator = MagicMock()
    coordinator.data = TechemData(building_info="Test", meters={})
    coordinator.async_refresh = AsyncMock()
    entry = MagicMock()
    entry.entry_id = "e1"
    entry.data = {"username": "u"}
    entry.options = {}

    btn = TechemImportHistoryButton(coordinator, entry)
    btn.hass = MagicMock()
    btn.async_write_ha_state = MagicMock()

    with patch(
        "custom_components.techem_energycoach.button.async_import_techem_history",
        new=AsyncMock(return_value={"sensor.techem_1_eau_chaude": 24}),
    ):
        await btn.async_press()

    coordinator.async_refresh.assert_awaited_once()
    assert btn.extra_state_attributes["status"] == "success"


@pytest.mark.asyncio
async def test_coordinator_raises_config_entry_auth_failed_on_auth_error():
    """Verify coordinator raises ConfigEntryAuthFailed on TechemAuthError so HA prompts reauth."""
    from homeassistant.exceptions import ConfigEntryAuthFailed
    from custom_components.techem_energycoach.coordinator import TechemCoordinator

    hass = MagicMock()
    hass.async_add_executor_job = AsyncMock(side_effect=TechemAuthError("Bad password"))
    entry = MagicMock()
    entry.options = {}
    entry.data = {"username": "u", "password": "wrong"}

    coord = TechemCoordinator(hass, entry)
    coord.hass = hass

    with pytest.raises(ConfigEntryAuthFailed):
        await coord._async_update_data()

