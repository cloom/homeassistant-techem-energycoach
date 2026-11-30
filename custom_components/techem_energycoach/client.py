"""API Client for Techem EnergyCoach portal (energycoach.techem.be).

Uses lightweight HTTP session requests to navigate WebDev 26 forms
and extract XML-encoded table datasets without headless browser overhead.
"""

from __future__ import annotations

import re
import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

import requests
from bs4 import BeautifulSoup

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://energycoach.techem.be"
LOGIN_URL = f"{BASE_URL}/WEBENERGY_OCCUPANTS/"


class TechemError(Exception):
    """Base exception for Techem EnergyCoach."""


class TechemAuthError(TechemError):
    """Authentication failed."""


class TechemConnectionError(TechemError):
    """Network connection failed."""


class TechemParseError(TechemError):
    """Failed to parse portal response."""


@dataclass
class MeterReading:
    """Represents a meter and its consumption data."""

    meter_id: str
    meter_type: str  # eau_chaude, eau_froide, chauffage, repartiteur
    location: str
    current_month: str
    current_value_raw: float  # hL for water, units for heat
    current_value_m3_or_units: float  # converted m3 for water, units for heat
    exercise_total_raw: float
    exercise_total_m3_or_units: float
    monthly_consumption: dict[str, float] = field(default_factory=dict)
    bimonthly_consumption: dict[str, float] = field(default_factory=dict)
    building_average: dict[str, float] = field(default_factory=dict)
    sub_meters: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class TechemData:
    """Represents all data fetched from Techem EnergyCoach."""

    building_info: str
    meters: dict[str, MeterReading] = field(default_factory=dict)
    annual_history: list[dict[str, Any]] = field(default_factory=list)
    apartment_annual_history: dict[str, dict[int, float]] = field(default_factory=dict)
    last_reading_date: str | None = None


class TechemEnergyCoachClient:
    """Client for Techem EnergyCoach occupant portal."""

    def __init__(self, username: str, password: str, timeout: int = 25) -> None:
        """Initialize client."""
        self.username = username
        self.password = password
        self.timeout = timeout
        self._init_session()
        self._post_action: str | None = None
        self._post_login_html: str | None = None

    def _init_session(self) -> None:
        """Initialize requests session with standard headers."""
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
        })

    def login(self) -> str:
        """Authenticate against Techem portal and return post-login HTML."""
        try:
            # 1. GET landing page to obtain the dynamic session action URL
            r1 = self.session.get(LOGIN_URL, timeout=self.timeout)
            if r1.status_code != 200:
                raise TechemConnectionError(
                    f"Failed to load login page: HTTP {r1.status_code}"
                )

            soup1 = BeautifulSoup(r1.text, "html.parser")
            form1 = soup1.find("form")
            if not form1 or not form1.get("action"):
                raise TechemParseError("Login form not found")

            action1 = form1.get("action", "")
            if "END_PAGE" in r1.text or "Impossible to Connect" in r1.text or "END_PAGE" in action1:
                raise TechemConnectionError(
                    "Techem portal server is temporarily unavailable (reported 'Impossible to Connect On Server Data')"
                )

            post_url = BASE_URL + action1 if action1.startswith("/") else action1

            # 2. POST credentials
            login_data = {
                "WD_JSON_PROPRIETE_": '{"m_oProprietesSecurisees":{}}',
                "WD_BUTTON_CLICK_": "A14",
                "WD_ACTION_": "",
                "A34": "1",  # Language: 1 = Belgique - FR
                "A8": self.username,
                "A10": self.password,
                "A28": "1",  # Accept terms checkbox
                "A54": "_NN:Mozilla/5.0 _NO: 1 _NP: 1 _NT: 1 _NV: 124",
            }

            r2 = self.session.post(post_url, data=login_data, timeout=self.timeout)
            if r2.status_code != 200:
                raise TechemConnectionError(
                    f"Login submission failed: HTTP {r2.status_code}"
                )

            if "invalide" in r2.text.lower() and "mot de passe" in r2.text.lower():
                raise TechemAuthError("Invalid Techem username or password!")

            if "END_PAGE" in r2.text or "Impossible to Connect" in r2.text:
                raise TechemConnectionError(
                    "Techem portal session terminated unexpectedly (END_PAGE: 'Impossible to Connect On Server Data')"
                )

            soup2 = BeautifulSoup(r2.text, "html.parser")
            if (
                soup2.find("input", attrs={"name": "A8"})
                and soup2.find("input", attrs={"name": "A10"})
                and not soup2.find("select", attrs={"name": "M43"})
            ):
                raise TechemAuthError("Invalid Techem username or password!")

            form2 = soup2.find("form")
            if not form2:
                raise TechemParseError("Post-login page not found")

            action2 = form2.get("action", "")
            if "END_PAGE" in action2:
                raise TechemConnectionError(
                    "Techem portal redirected to END_PAGE after credentials submission"
                )

            self._post_action = BASE_URL + action2 if action2.startswith("/") else action2
            self._post_login_html = r2.text
            return r2.text

        except requests.RequestException as err:
            raise TechemConnectionError(f"Communication error with Techem: {err}") from err

    def fetch_data(self) -> TechemData:
        """Fetch monthly totals and parse all meter consumption datasets."""
        # Always re-authenticate for every poll cycle because Techem WebDev 26
        # sessions expire after ~20 minutes of inactivity. Reusing a stale session
        # causes daily coordinator updates to fail until Home Assistant is restarted.
        self._post_action = None
        self._post_login_html = None
        try:
            self.session.close()
        except Exception:
            pass
        self._init_session()

        try:
            self.login()
            assert self._post_action is not None

            # 1. Sequential POST to select M43=2 (Totaux mensuels)
            mensuel_data = {
                "WD_JSON_PROPRIETE_": '{"m_oProprietesSecurisees":{}}',
                "WD_BUTTON_CLICK_": "M43",
                "WD_ACTION_": "",
                "M43": "2",
            }
            resp = self.session.post(self._post_action, data=mensuel_data, timeout=self.timeout)
            if resp.status_code != 200:
                raise TechemConnectionError(
                    f"Failed to fetch monthly totals: HTTP {resp.status_code}"
                )

            # Update post_action to latest form action from monthly view
            # and dynamically detect the data-type dropdown name (M53 on monthly view, M43 on initial view)
            soup_m = BeautifulSoup(resp.text, "html.parser")
            form_m = soup_m.find("form")
            if form_m and form_m.get("action"):
                act_m = form_m.get("action")
                self._post_action = BASE_URL + act_m if act_m.startswith("/") else act_m

            bimonthly_select_name = "M53"
            for sel in soup_m.find_all("select"):
                if sel.find("option", attrs={"value": "3"}):
                    detected = sel.get("name") or sel.get("id")
                    if detected:
                        bimonthly_select_name = str(detected)
                        break

            data = self._parse_monthly_page(resp.text)

            # Extract certified occupant apartment annual statements from post-login HTML
            if self._post_login_html:
                data.apartment_annual_history = self._parse_apartment_annual_history(
                    self._post_login_html
                )
                for y in sorted({
                    y
                    for m_dict in data.apartment_annual_history.values()
                    for y in m_dict.keys()
                }):
                    data.annual_history.append({
                        "date": f"31/12/{y}",
                        "type": "Relevé rép & eau",
                        "eau_chaude": str(data.apartment_annual_history.get("eau_chaude", {}).get(y, 0.0)),
                        "eau_froide": str(data.apartment_annual_history.get("eau_froide", {}).get(y, 0.0)),
                        "chauffage": str(data.apartment_annual_history.get("chauffage", {}).get(y, 0.0)),
                        "repartiteur": str(data.apartment_annual_history.get("repartiteur", {}).get(y, 0.0)),
                    })

            # 2. Sequential POST to select bimonthly 15-day view (value=3 on M53/M43) if available
            try:
                bimonthly_results = self._fetch_bimonthly_data(select_name=bimonthly_select_name)
                for m_type, bimonthly_vals in bimonthly_results.items():
                    if m_type in data.meters:
                        data.meters[m_type].bimonthly_consumption = bimonthly_vals
            except Exception as err:
                _LOGGER.debug("Bimonthly data unavailable or ignored: %s", err)

            return data

        except requests.RequestException as err:
            self._post_action = None
            raise TechemConnectionError(f"Error fetching Techem data: {err}") from err
        except Exception:
            self._post_action = None
            raise
        finally:
            self._post_action = None
            try:
                self.session.close()
            except Exception:
                pass


    def _parse_apartment_annual_history(self, html: str) -> dict[str, dict[int, float]]:
        """Extract certified annual statements for occupant apartment from login/comparaison page."""
        results: dict[str, dict[int, float]] = {
            "eau_chaude": {},
            "eau_froide": {},
            "chauffage": {},
            "repartiteur": {},
        }
        soup = BeautifulSoup(html, "html.parser")

        # 1. Parse table#A8 (Eau chaude in hL -> 0.1 m3) and table#A16 (Eau froide in hL -> 0.1 m3)
        def parse_table_hl(tbl_id: str) -> dict[int, float]:
            res: dict[int, float] = {}
            # In WebDev 26, rows have id="A8_1", "A8_2" or table has id="ctzA8" / "A8"
            rows = soup.find_all("tr", id=re.compile(rf"^{tbl_id}_\d+"))
            if not rows:
                tbl = soup.find(id=re.compile(rf"(^|ctz){tbl_id}$"))
                if tbl:
                    rows = tbl.find_all("tr")
            for tr in rows:
                tds = tr.find_all("td")
                if len(tds) >= 2:
                    yr_str = re.sub(r"[^\d]", "", tds[0].get_text())
                    val_str = re.sub(r"[^\d.]", "", tds[1].get_text().replace(",", "."))
                    if yr_str and val_str:
                        try:
                            y = int(yr_str)
                            v = float(val_str)
                            if 1990 <= y <= 2100 and v > 0:
                                res[y] = round(v * 0.1, 3)
                        except ValueError:
                            pass
            return res

        results["eau_chaude"] = parse_table_hl("A8")
        results["eau_froide"] = parse_table_hl("A16")

        # 2. Parse heating (A19) and any other meters from SVG chart desc if present
        for m in re.finditer(r'<desc id=\"(A\d+)-desc-0\">(.*?)</desc>', html):
            cid, content = m.groups()
            parsed: dict[int, float] = {}
            for ym in re.finditer(r"(\d{4})\s*=\s*([\d.]+)", content):
                y, val = int(ym.group(1)), float(ym.group(2))
                if 1990 <= y <= 2100 and val > 0:
                    parsed[y] = val
            if cid == "A12" and parsed:
                results["eau_chaude"] = {y: round(v * 0.1, 3) for y, v in parsed.items()}
            elif cid == "A13" and parsed:
                results["eau_froide"] = {y: round(v * 0.1, 3) for y, v in parsed.items()}
            elif cid == "A19" and parsed:
                results["chauffage"] = parsed
            elif cid == "A10" and parsed:
                results["repartiteur"] = parsed

        # 3. Parse from DeclareChamp calls if not already populated
        # A12 = Eau chaude (hL -> 0.1 m3), A13 = Eau froide (hL -> 0.1 m3),
        # A19 = Chauffage (unités), A10 = Répartiteur (unités)
        dc_mapping = [
            ("A12", "eau_chaude", 0.1),
            ("A13", "eau_froide", 0.1),
            ("A19", "chauffage", 1.0),
            ("A10", "repartiteur", 1.0),
        ]
        for cid, meter_key, scale in dc_mapping:
            if not results[meter_key]:
                # Bound search strictly to this DeclareChamp statement (up to ';')
                stmt_m = re.search(
                    rf'DeclareChamp\(\"{cid}\"[^;]*',
                    html,
                    re.DOTALL,
                )
                if stmt_m:
                    stmt = stmt_m.group(0)
                    tab_matches = re.findall(r'\"m_tabValeur\":\s*\[([^\]]*)\]', stmt)
                    if len(tab_matches) >= 2:
                        val_str, cat_str = tab_matches[0], tab_matches[1]
                        try:
                            vals = [
                                float(x.strip()) for x in val_str.split(",") if x.strip()
                            ]
                        except ValueError:
                            vals = []
                        cats = [
                            re.sub(r"[^\d]", "", c)
                            for c in cat_str.split(",")
                            if re.sub(r"[^\d]", "", c)
                        ]
                        for c_yr, v in zip(cats, vals):
                            if c_yr and v > 0:
                                y = int(c_yr)
                                if 1990 <= y <= 2100:
                                    results[meter_key][y] = round(v * scale, 3)

        return results


    def _parse_monthly_page(self, html: str) -> TechemData:
        """Parse raw HTML and embedded XML tables from Techem monthly view."""
        soup = BeautifulSoup(html, "html.parser")

        # Extract building / apartment info
        building_info = ""
        for tr in soup.find_all("tr"):
            txt = tr.get_text()
            if "Immeuble" in txt and "Appartement" in txt:
                raw_info = " ".join(tr.stripped_strings)
                # Clean up web portal artifacts like 'Déconnexion', user account ID, etc.
                if "Immeuble" in raw_info:
                    m = re.search(r"(Immeuble\s+\d+.*)", raw_info)
                    if m:
                        raw_info = m.group(1)
                building_info = re.sub(r"\s+", " ", raw_info).strip()
                break

        # Extract XML tables encoded inside WebDev JavaScript strings
        raw_blocks = re.findall(
            r"(?:\\\\x3C|\\x3C)COLONNES(?:\\\\x3E|\\x3E).*?(?:\\\\x3C|\\x3C)/LIGNES(?:\\\\x3E|\\x3E)",
            html,
            re.DOTALL,
        )

        if not raw_blocks:
            if "END_PAGE" in html or "Impossible to Connect" in html:
                raise TechemConnectionError(
                    "Techem portal session expired or server error encountered during data fetch"
                )
            raise TechemParseError("No meter data tables found in Techem monthly response")

        # In Techem EnergyCoach WebDev 26:
        # Block 0: HISINDEX (building-wide co-ownership totals + latest reading date)
        # Block 1: Sub-metering / Heat cost allocators (Répartiteur)
        # Block 2: Hot Water (Eau chaude)
        # Block 3: Cold Water (Eau froide)
        # Block 4: Heating (Divers / Chauffage)
        block_types = ["repartiteur", "eau_chaude", "eau_froide", "chauffage"]

        data = TechemData(building_info=building_info)
        meter_block_idx = 0

        for idx, block in enumerate(raw_blocks):
            clean_block = (
                block.replace(r"\\x3C", "<")
                .replace(r"\x3C", "<")
                .replace(r"\\x3E", ">")
                .replace(r"\x3E", ">")
                .replace(r'\\\"', '"')
                .replace(r'\"', '"')
                .replace(r"\\xa0", " ")
                .replace(r"\xa0", " ")
            )
            wrapped = f"<TABLE>{clean_block}</TABLE>"
            try:
                root = ET.fromstring(wrapped)
            except Exception as err:
                _LOGGER.warning("Failed to parse XML block #%s: %s", idx, err)
                continue

            titles = [c.get("TITRE", "") for c in root.findall("./COLONNES/COLONNE")]
            rows = [[c.text for c in r.findall("./COLONNE")] for r in root.findall("./LIGNES/LIGNE")]

            if idx == 0:
                # Block 0 is HISINDEX (building-wide co-ownership totals), NOT individual occupant consumption.
                # However, its "Derniers Relevés" row carries the exact date of the latest tele-reading (typically J-3).
                date_col_idx = 2
                for t_idx, title in enumerate(titles):
                    if "date" in title.lower():
                        date_col_idx = t_idx
                        break
                for r in rows:
                    row_text = " ".join(c for c in r if c).lower()
                    if "derniers relev" in row_text and len(r) > date_col_idx and r[date_col_idx]:
                        dm = re.match(r"^\s*(\d{2})/(\d{2})/(\d{4})\s*$", r[date_col_idx])
                        if dm:
                            data.last_reading_date = f"{dm.group(3)}-{dm.group(2)}-{dm.group(1)}"
                            break
                continue

            m_type = block_types[meter_block_idx] if meter_block_idx < len(block_types) else f"meter_{meter_block_idx}"
            meter_block_idx += 1

            is_water = "eau" in m_type
            parsed_meters: list[dict[str, Any]] = []

            for r in rows:
                if len(r) >= 3 and r[0] and r[0].strip().isdigit():
                    meter_id = r[0].strip()
                    location = (r[1] or "Indéfini").strip()
                    months = titles[2:len(r)]
                    monthly_vals: dict[str, float] = {}

                    for m_title, val_str in zip(months, r[2:]):
                        if m_title and val_str is not None:
                            try:
                                monthly_vals[m_title] = float(
                                    val_str.replace(",", ".").replace(" ", "")
                                )
                            except ValueError:
                                pass

                    parsed_meters.append({
                        "meter_id": meter_id,
                        "location": location,
                        "months": months,
                        "monthly_vals": monthly_vals,
                    })

            if not parsed_meters:
                continue

            primary = parsed_meters[0]
            months = primary["months"]
            combined_monthly: dict[str, float] = {}
            for m_title in months:
                if any(m_title in pm["monthly_vals"] for pm in parsed_meters):
                    combined_monthly[m_title] = round(
                        sum(pm["monthly_vals"].get(m_title, 0.0) for pm in parsed_meters),
                        3,
                    )

            latest_month = months[-1] if months else ""
            latest_raw = combined_monthly.get(latest_month, 0.0)
            exercise_total_raw = sum(combined_monthly.values())

            # For water: convert hL (hectoliters) to m3 (1 hL = 0.1 m3)
            # For heat / allocators: keep raw units
            latest_converted = latest_raw * 0.1 if is_water else latest_raw
            total_converted = exercise_total_raw * 0.1 if is_water else exercise_total_raw

            sub_meters: dict[str, dict[str, Any]] = {}
            if len(parsed_meters) > 1:
                combined_location = ", ".join(
                    dict.fromkeys(pm["location"] for pm in parsed_meters)
                )
                for pm in parsed_meters:
                    pm_raw = pm["monthly_vals"].get(latest_month, 0.0)
                    sub_meters[pm["meter_id"]] = {
                        "location": pm["location"],
                        "current_value": round(pm_raw * 0.1, 3) if is_water else pm_raw,
                        "current_value_raw": pm_raw,
                    }
            else:
                combined_location = primary["location"]

            data.meters[m_type] = MeterReading(
                meter_id=primary["meter_id"],
                meter_type=m_type,
                location=combined_location,
                current_month=latest_month,
                current_value_raw=latest_raw,
                current_value_m3_or_units=round(latest_converted, 3),
                exercise_total_raw=exercise_total_raw,
                exercise_total_m3_or_units=round(total_converted, 3),
                monthly_consumption=combined_monthly,
                sub_meters=sub_meters,
            )

        return data

    def _fetch_bimonthly_data(self, select_name: str = "M53") -> dict[str, dict[str, float]]:
        """Fetch and parse semi-monthly (15-day) consumption tables via value=3 on M53/M43."""
        if not self._post_action:
            return {}

        bimonthly_post = {
            "WD_JSON_PROPRIETE_": '{"m_oProprietesSecurisees":{}}',
            "WD_BUTTON_CLICK_": select_name,
            "WD_ACTION_": "",
            select_name: "3",
        }
        resp = self.session.post(self._post_action, data=bimonthly_post, timeout=self.timeout)
        if resp.status_code != 200:
            return {}

        return self._parse_bimonthly_html(resp.text)

    def _parse_bimonthly_html(self, html: str) -> dict[str, dict[str, float]]:
        """Parse 24-period bimonthly leaf HTML tables from Techem without outer-wrapper cross-contamination."""
        soup = BeautifulSoup(html, "html.parser")
        tables: list[tuple[str, list[tuple[str, float]]]] = []

        header_keywords = ("eau chaude", "eau froide", "divers", "chauffage", "partiteur")

        for t in soup.find_all("table"):
            # Skip outer layout wrapper tables that contain nested data tables;
            # scraping wrapper tables merges all meters' rows and overwrites earlier meters.
            if t.find("table"):
                continue

            rows: list[tuple[str, float]] = []
            for tr in t.find_all("tr"):
                cells = [c.get_text().strip() for c in tr.find_all(["td", "th"])]
                if len(cells) == 2 and re.match(r"^\d{4}/\d{2}/\d{2}$", cells[0]):
                    clean_val = re.sub(r"[^\d.]", "", cells[1].replace(",", "."))
                    try:
                        rows.append((cells[0], float(clean_val)))
                    except ValueError:
                        pass

            if len(rows) >= 12:
                prev = t.find_previous(
                    lambda el: el.name in ["td", "div", "span", "p", "th", "h1", "h2", "h3", "h4"]
                    and not el.find("table")
                    and len(el.get_text(strip=True)) < 60
                    and any(kw in el.get_text(strip=True).lower() for kw in header_keywords)
                )
                h_text = prev.get_text(strip=True) if prev else ""
                tables.append((h_text, rows))

        meter_data: dict[str, dict[str, float]] = {}
        for h, rows in tables:
            m_type = None
            h_lower = h.lower()
            if "chaude" in h_lower:
                m_type = "eau_chaude"
            elif "froide" in h_lower:
                m_type = "eau_froide"
            elif "divers" in h_lower or "chauffage" in h_lower:
                m_type = "chauffage"
            elif "partiteur" in h_lower:
                m_type = "repartiteur"

            if m_type and m_type not in meter_data:
                meter_data[m_type] = dict(rows)

        return meter_data

