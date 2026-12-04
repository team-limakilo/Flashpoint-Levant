"""
Generate the kneeboard pages: per-aircraft radio presets, airfields, and
loadout points, and the shared SkyEye pages.

Usage, from the repository root:
    uv run --project Scripts/Kneeboard Scripts/Kneeboard/render_kneeboard.py
    uv run --project Scripts/Kneeboard Scripts/Kneeboard/render_kneeboard.py \\
        --miz PATH
    uv run --project Scripts/Kneeboard Scripts/Kneeboard/render_kneeboard.py \\
        --check  # fail if a page is stale
    uv run --project Scripts/Kneeboard Scripts/Kneeboard/render_kneeboard.py \\
        --force  # rewrite every page

Without --miz, the newest Missions/Flashpoint_Levant_v*.miz is read.

DCS shows the pages in file name order. Per-type pages are in
Missions/repack/KNEEBOARD/<type>/IMAGES/, and pages for every aircraft in
Missions/repack/KNEEBOARD/IMAGES/.

00_Overview.png, for every aircraft, condenses the comms plan frequencies,
every tanker, carrier, and airfield, and the DCT loadout point rules.

01_Comms.png has the Radio presets of the type's blue client slots, each
frequency named from the comms plan (l10n/DEFAULT/CommPlan.png in the .miz),
so a pilot sees only the presets of their aircraft. Types with no mission
presets get the named frequencies of the comms plan instead.

02_Supporting_Assets.png lists the tankers the type can refuel from, the airfields
from the comms plan, and, for naval types, the carriers their slots start on:
tower frequency and Link 4 from the mission, and TACAN and ICLS from the DCT
airbase files in Levant-theater/*/Airbase/.

03_Loadout.png lists the type's DCT payload point limits and the point cost
of each weapon it can load. The limits are read from
Levant-theater/settings/payloadlimits.cfg and players.cfg, and the costs from
restrictedweapons.cfg. The weapons are the ones on the type's pylons in
loadouts.json (written by extract_loadouts.py), less those the mission editor
restricts on the type's slots and those that cost more than the limit.

04_SkyEye_1.png and 04_SkyEye_2.png, for every aircraft, are a crash course
in the SkyEye GCI bot.

Each page stores the SHA-256 of its contents and the fonts in a PNG text
chunk. Only pages whose hash changed are rewritten, so a change to this
script does not rewrite every page. After changing how pages are drawn, run
with --force.
--check compares that hash instead of the pixels, so the check does not depend
on the Pillow or FreeType version.
"""

import argparse
import hashlib
import io
import json
import re
import sys
import zipfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import lupa
import oxipng
from PIL import Image, ImageDraw, ImageFont
from PIL.PngImagePlugin import PngInfo

REPO_DIR = Path(__file__).resolve().parents[2]
RUN_COMMAND = "uv run --project Scripts/Kneeboard Scripts/Kneeboard/render_kneeboard.py"
MISSIONS_DIR = REPO_DIR / "Missions"
THEATER_DIR = REPO_DIR / "Levant-theater"
KNEEBOARD_DIR = MISSIONS_DIR / "repack" / "KNEEBOARD"
PRESETS_PAGE = "01_Comms.png"
SUPPORTING_ASSETS_PAGE = "02_Supporting_Assets.png"
LOADOUT_PAGE = "03_Loadout.png"
PAGES = (PRESETS_PAGE, SUPPORTING_ASSETS_PAGE, LOADOUT_PAGE)
# The overview and SkyEye pages are in the shared KNEEBOARD/IMAGES folder, so
# every aircraft shows them. {} is the page number.
SHARED_IMAGES_DIR = KNEEBOARD_DIR / "IMAGES"
OVERVIEW_PAGE = "00_Overview.png"
SKYEYE_PAGE = "04_SkyEye_{}.png"
# Generated pages under earlier names, removed when the script runs
LEGACY_PAGES = (
    "02_Airfields.png",
    "03_Presets.png",
    "04_Airfields.png",
    "05_Loadout.png",
)
LEGACY_SHARED_PAGES = ("03_SkyEye.png", "03_SkyEye_*.png")
LOADOUTS_FILE = Path(__file__).resolve().parent / "loadouts.json"
SETTINGS_DIR = THEATER_DIR / "settings"
HASH_KEY = "source-sha256"
COALITION = "blue"

# Frequency in kHz to its name in the comms plan
FREQUENCY_NAMES: dict[int, str] = {
    # UHF
    225000: "FARP",
    226500: "CVN-73",
    227500: "CV59/LHA/R07/V2",
    233500: "DARKSTAR",
    233700: "IMAGE",
    237000: "SHELL 1",
    238000: "ARCO 1",
    243000: "GUARD",
    248000: "AKROTIRI ATC",
    249000: "INCRLK/GAZ ATC",
    249500: "INCRLK ATIS",
    253000: "COMMON",
    255000: "SNIPER GCI BOT",
    281500: "SNIPER GCI BOT",
    334500: "TEXACO 1",
    335500: "TEXACO 2",
    355000: "SHELL 2",
    # VHF
    121500: "GUARD",
    133000: "WIZARD",
    134000: "HUMAN GCI",
    135000: "HUMAN GCI",
    136000: "SNIPER GCI BOT",
    # FM
    30000: "COMMON",
    34000: "FARP",
    40000: "SNIPER GCI BOT",
}
# Tactical frequencies are in the comms plan but drawn without a name to keep
# the pages uncluttered: Red N is 260.1 + N UHF, Green N is 130.1 + N VHF, and
# Blue N is 40.1 + N FM
for n in range(1, 21):
    FREQUENCY_NAMES[260100 + n * 1000] = ""
    FREQUENCY_NAMES[130100 + n * 1000] = ""
    FREQUENCY_NAMES[40100 + n * 1000] = ""

FM_MAX_KHZ = 88000
VHF_MAX_KHZ = 225000


def numbered(first: int = 1) -> Callable[[int], str]:
    """Cockpit channel numbers counted from `first`."""
    return lambda index: str(index - 1 + first)


FROM_ONE = numbered()


def oh58d_am(index: int) -> str:
    # Index 1 is the manual (M) channel; indices 2-20 are channels 1-19
    return "M" if index == 1 else str(index - 1)


def oh58d_fm(index: int) -> str:
    # Index 1 is cue (C), 2 is manual (M); indices 3-21 are channels 1-19
    return {1: "C", 2: "M"}.get(index, str(index - 2))


def ajs37(index: int) -> str:
    # FR 22: group channels 100-139, then special channels and guard
    specials = ["S1", "S2", "S3", "E", "F", "G", "H"]
    return str(99 + index) if index <= 40 else specials[index - 41]


@dataclass
class RadioSpec:
    index: int  # index of the radio in the unit's Radio table
    name: str
    channel: Callable[[int], str] = FROM_ONE


@dataclass
class AircraftSpec:
    name: str
    radios: list[RadioSpec]


# Unit type to display name and radios. Radio indices, names, and channel
# numbering follow panelRadio (dcs-docs docs/recipes/comm-plan.md). ADF
# receivers are left out. Types with no radios get a page of the comms plan
# frequencies instead of presets: Flaming Cliffs aircraft have no mission
# presets, and some types have only DCS default presets that are not in the
# comms plan.
AIRCRAFT: dict[str, AircraftSpec] = {
    "A-10A": AircraftSpec("A-10A Thunderbolt II", []),
    "A-10C": AircraftSpec(
        "A-10C Warthog",
        [
            RadioSpec(2, "ARC-164 UHF"),
            RadioSpec(1, "ARC-186 VHF AM"),
            RadioSpec(3, "ARC-186 VHF FM"),
        ],
    ),
    "A-4E-C": AircraftSpec("A-4E Skyhawk", [RadioSpec(1, "ARC-51 UHF")]),
    "AH-64D_BLK_II": AircraftSpec(
        "AH-64D Apache",
        [
            RadioSpec(2, "ARC-164 UHF"),
            RadioSpec(1, "ARC-186 VHF"),
            RadioSpec(3, "ARC-201D FM1"),
            RadioSpec(4, "ARC-201D FM2"),
        ],
    ),
    "AJS37": AircraftSpec("AJS 37 Viggen", [RadioSpec(1, "FR 22", ajs37)]),
    "AV8BNA": AircraftSpec(
        "AV-8B Harrier", [RadioSpec(1, "COMM1 V/UHF"), RadioSpec(2, "COMM2 V/UHF")]
    ),
    "Bf-109K-4": AircraftSpec("Bf 109 K-4", [RadioSpec(1, "FuG 16ZY")]),
    "C-101CC": AircraftSpec("C-101CC Aviojet", [RadioSpec(1, "V/UHF")]),
    "Christen Eagle II": AircraftSpec("Christen Eagle II", [RadioSpec(1, "Radio")]),
    "F-100D": AircraftSpec("F-100D Super Sabre", [RadioSpec(1, "UHF")]),
    "F-104G": AircraftSpec("F-104G Starfighter", [RadioSpec(1, "UHF")]),
    "F-14A-135-GR": AircraftSpec(
        "F-14A Tomcat",
        [RadioSpec(1, "ARC-159 UHF (pilot)"), RadioSpec(2, "ARC-182 V/UHF (RIO)")],
    ),
    "F-14A-135-GR-Early": AircraftSpec(
        "F-14A Tomcat (Early)",
        [RadioSpec(1, "ARC-159 UHF (pilot)"), RadioSpec(2, "ARC-182 V/UHF (RIO)")],
    ),
    "F-14B": AircraftSpec(
        "F-14B Tomcat",
        [RadioSpec(1, "ARC-159 UHF (pilot)"), RadioSpec(2, "ARC-182 V/UHF (RIO)")],
    ),
    "F-15C": AircraftSpec("F-15C Eagle", []),
    "F-15ESE": AircraftSpec(
        "F-15E Strike Eagle",
        [RadioSpec(1, "Radio 1 UHF"), RadioSpec(2, "Radio 2 V/UHF")],
    ),
    "F-16C_50": AircraftSpec(
        "F-16C Viper",
        [RadioSpec(1, "COMM1 ARC-164 UHF"), RadioSpec(2, "COMM2 ARC-222 VHF")],
    ),
    "F-4E-45MC": AircraftSpec(
        "F-4E Phantom II",
        [RadioSpec(1, "ARC-164 UHF"), RadioSpec(2, "Aux UHF receiver")],
    ),
    "F-5E-3": AircraftSpec("F-5E Tiger II", [RadioSpec(1, "ARC-164 UHF")]),
    "F-5E-3_FC": AircraftSpec("F-5E Tiger II (FC)", []),
    "F-86F Sabre": AircraftSpec("F-86F Sabre", [RadioSpec(1, "ARC-27 UHF")]),
    # DCS default presets, not the comms plan
    "F-86F_FC": AircraftSpec("F-86F Sabre (FC)", []),
    "FA-18C_hornet": AircraftSpec(
        "F/A-18C Hornet", [RadioSpec(1, "COMM1 ARC-210"), RadioSpec(2, "COMM2 ARC-210")]
    ),
    "I-16": AircraftSpec("I-16", [RadioSpec(1, "Radio")]),
    "JF-17": AircraftSpec("JF-17 Thunder", [RadioSpec(1, "COMM1 and COMM2")]),
    "Ka-50": AircraftSpec("Ka-50 Black Shark", [RadioSpec(1, "R-828 FM")]),
    "Ka-50_3": AircraftSpec("Ka-50 Black Shark 3", [RadioSpec(1, "R-828 FM")]),
    "L-39ZA": AircraftSpec("L-39ZA Albatros", [RadioSpec(1, "R-832M")]),
    "M-2000C": AircraftSpec(
        "Mirage 2000C", [RadioSpec(1, "UHF"), RadioSpec(2, "V/UHF")]
    ),
    "MB-339A": AircraftSpec(
        "MB-339A", [RadioSpec(1, "Radio 1 UHF"), RadioSpec(2, "Radio 2 V/UHF")]
    ),
    "Mi-24P": AircraftSpec(
        "Mi-24P Hind", [RadioSpec(1, "R-863 V/UHF"), RadioSpec(2, "R-828 FM")]
    ),
    "Mi-8MT": AircraftSpec(
        "Mi-8MTV2 Hip", [RadioSpec(1, "R-863 V/UHF"), RadioSpec(2, "R-828 FM")]
    ),
    "MiG-15bis": AircraftSpec("MiG-15bis", []),
    "MiG-15bis_FC": AircraftSpec("MiG-15bis (FC)", []),
    "MiG-19P": AircraftSpec("MiG-19P Farmer", [RadioSpec(1, "RSIU-4V VHF")]),
    "MiG-21Bis": AircraftSpec("MiG-21bis Fishbed", [RadioSpec(1, "R-832")]),
    "MiG-29 Fulcrum": AircraftSpec(
        "MiG-29 Fulcrum", [RadioSpec(1, "R-862 V/UHF", numbered(0))]
    ),
    "MiG-29A": AircraftSpec("MiG-29A Fulcrum", []),
    "MiG-29S": AircraftSpec("MiG-29S Fulcrum", []),
    "Mirage-F1BE": AircraftSpec(
        "Mirage F1BE",
        [RadioSpec(2, "TRAP-137B UHF"), RadioSpec(1, "TRAP-136 V/UHF")],
    ),
    "Mirage-F1CE": AircraftSpec(
        "Mirage F1CE",
        [RadioSpec(2, "TRAP-137B UHF"), RadioSpec(1, "TRAP-136 V/UHF")],
    ),
    "Mirage-F1EE": AircraftSpec(
        "Mirage F1EE",
        [RadioSpec(2, "TRAP-137B UHF"), RadioSpec(1, "TRAP-136 V/UHF")],
    ),
    # DCS default presets, not the comms plan
    "MosquitoFBMkVI": AircraftSpec("Mosquito FB Mk VI", []),
    "OH58D": AircraftSpec(
        "OH-58D Kiowa Warrior",
        [
            RadioSpec(1, "UHF AM", oh58d_am),
            RadioSpec(2, "VHF AM", oh58d_am),
            RadioSpec(3, "VHF FM1", oh58d_fm),
            RadioSpec(4, "VHF FM2", oh58d_fm),
        ],
    ),
    "SA342L": AircraftSpec("SA342L Gazelle", [RadioSpec(1, "FM")]),
    "SA342M": AircraftSpec("SA342M Gazelle", [RadioSpec(1, "FM")]),
    "SA342Mistral": AircraftSpec("SA342 Mistral Gazelle", [RadioSpec(1, "FM")]),
    "Su-25": AircraftSpec("Su-25 Frogfoot", []),
    "Su-25T": AircraftSpec("Su-25T Frogfoot", []),
    "Su-27": AircraftSpec("Su-27 Flanker", []),
    "Su-33": AircraftSpec("Su-33 Flanker-D", []),
    "UH-1H": AircraftSpec("UH-1H Huey", [RadioSpec(1, "ARC-51BX UHF")]),
}

# Unit type to air refueling system. Types not listed cannot refuel in DCS.
Refueling = Literal["boom", "probe"]
REFUELING: dict[str, Refueling] = {
    "A-10A": "boom",
    "A-10C": "boom",
    "F-15C": "boom",
    "F-15ESE": "boom",
    "F-16C_50": "boom",
    "F-4E-45MC": "boom",
    "A-4E-C": "probe",
    "AV8BNA": "probe",
    "F-14A-135-GR": "probe",
    "F-14A-135-GR-Early": "probe",
    "F-14B": "probe",
    "FA-18C_hornet": "probe",
    "M-2000C": "probe",
    "Mirage-F1CE": "probe",
    "Mirage-F1EE": "probe",
    "Su-33": "probe",
}

# Unit types whose pages list the carriers their slots start on
NAVAL_TYPES = {
    "A-4E-C",
    "AV8BNA",
    "F-14A-135-GR",
    "F-14A-135-GR-Early",
    "F-14B",
    "FA-18C_hornet",
}


@dataclass(frozen=True)
class Tanker:
    callsign: str
    aircraft: str
    refueling: Refueling
    frequency: str
    tacan: str
    track: str
    angels: str
    kias: str


# Tankers from the comms plan (l10n/DEFAULT/CommPlan.png in the .miz),
# which match the orbits in Scripts/FL-Scripts/ODS-BlueAir.lua
TANKERS = [
    Tanker("SHELL 1", "KC-135", "boom", "237.0 AM", "39X", "Gaziantep", "10", "250"),
    Tanker("ARCO 1", "KC-135", "boom", "238.0 AM", "38X", "Cyprus", "20", "300"),
    Tanker("TEXACO 1", "KC-135MPRS", "probe", "334.5 AM", "34X", "Fleet", "17", "300"),
    Tanker("SHELL 2", "KC-130", "probe", "355.0 AM", "33X", "Cyprus", "15", "240"),
    Tanker("TEXACO 2", "S-3B/A-6", "probe", "335.5 AM", "28X", "Fleet", "8", "256"),
]
TANKER_HEADER = ["Callsign", "Aircraft", "Freq", "TACAN", "Track", "Angels", "KIAS"]

# Airfields from the comms plan. "*" marks airfields under enemy control at
# the start of the campaign. A row with an empty name continues the row above.
AIRFIELD_HEADER = ["Airfield", "Freq", "TACAN", "VOR", "ADF", "RWY", "ILS", "HDG"]
AIRFIELDS = [
    ["Incirlik", "249.0 AM", "21X", "", "", "05", "109.3", "055"],
    ["", "", "", "", "", "23", "111.7", "235"],
    ["Incirlik ATIS", "249.5 AM", "", "", "", "", "", ""],
    ["Adana", "249.0 AM", "", "112.70", "395", "05", "108.7", "056"],
    ["Gazipasa", "249.0 AM", "", "", "316", "08", "108.5", "086"],
    ["Gaziantep", "249.0 AM", "36X", "116.70", "432", "28", "109.1", "286"],
    ["Hatay*", "249.0 AM", "", "112.05", "336", "04", "108.9", "044"],
    ["Akrotiri", "248.0 AM", "107X", "", "365", "28", "109.7", "291"],
    ["FARP Lancelot", "225.0 AM", "15X", "", "", "", "", ""],
    ["", "34.0 FM", "", "", "", "", "", ""],
    ["FARP Helena", "225.0 AM", "16X", "", "", "", "", ""],
    ["", "34.0 FM", "", "", "", "", "", ""],
    ["Taftanaz*", "225.0 AM", "40X", "", "", "", "", ""],
]
AIRFIELD_FOOTNOTE = "* Enemy at start of campaign"

# Page size: the kneeboard's 2:3 portrait
PAGE_WIDTH = 1024
PAGE_HEIGHT = 1536
# The 2D kneeboard window draws its controls over the top-left and
# bottom-right corners, so the margins keep text clear of them. The left
# margin also clears the punched holes and the red margin line.
MARGIN_LEFT = 112
MARGIN_RIGHT = 72
MARGIN_TOP = 72
MARGIN_BOTTOM = 96
COLUMN_GAP = 40
CONTENT_WIDTH = PAGE_WIDTH - MARGIN_LEFT - MARGIN_RIGHT
COLUMN_WIDTH = (CONTENT_WIDTH - COLUMN_GAP) // 2

# Courier Prime (SIL Open Font License, Scripts/Kneeboard/fonts/OFL.txt), a typewriter
# face. Every glyph has the same width.
FONT_DIR = Path(__file__).resolve().parent / "fonts"
BODY_FONT = FONT_DIR / "CourierPrime-Regular.ttf"
BOLD_FONT = FONT_DIR / "CourierPrime-Bold.ttf"
FREQ_COLUMN = "Freq"
# Columns right-aligned so decimal points line up
RIGHT_ALIGNED_COLUMNS = {FREQ_COLUMN}
TITLE = "OPERATION DAMASCUS STEEL"
# Appended to the heading of a table that continues in the next column
CONTINUED_SUFFIX = " (cont.)"
SUBTITLE_SEPARATOR = " — "

# oxipng level 2 is 1.7% larger than level 6 on a page, but uses 0.3 s of CPU
# time instead of 6 s spread over every core
OXIPNG_LEVEL = 2

# Body font sizes in pixels, tried largest first. A radio table is split across columns only if the page does not fit at SPLIT_FONT_SIZE
# without it.
MAX_FONT_SIZE = 36
SPLIT_FONT_SIZE = 20
MIN_FONT_SIZE = 14
# Two columns are used if they fit at a font size at most this many pixels
# smaller than one column
TWO_COLUMN_MAX_SHRINK = 3
# Everything is placed on a grid of lines LINE_SPACING times the font size
# apart. The title takes TITLE_LINES lines, and a blank line follows
# each block.
LINE_SPACING = 1.4
TITLE_SCALE = 1.4
TITLE_LINES = 2
CELL_PADDING = 0.5  # of the font size, each side of a cell
BASELINE_RAISE = 0.25  # of the font size, text baseline above the grid line

# Notebook paper
PAPER = (242, 232, 205)
INK = (40, 38, 46)
SUBTITLE_INK = (110, 102, 88)
MARGIN_LINE_COLOR = (214, 120, 115)
MARGIN_LINE_X = 92
LINE_WIDTH = 2
# Seven-hole kneeboard punch, measured from a kneeboard binder photo: nearly
# even spacing, the middle three slightly closer together
HOLE_CENTER_X = 44
HOLE_RADIUS = 18
HOLE_POSITIONS = (0.185, 0.3, 0.415, 0.5, 0.585, 0.7, 0.815)  # of the page height
HOLE_COLOR = (52, 50, 48)
HOLE_EDGE_COLOR = (205, 193, 162)  # the cut edge, below and right of the hole
HOLE_EDGE_OFFSET = 3
# Frequency ink by band, as in the comms plan: red UHF, green VHF, blue FM
UHF_COLOR = (180, 30, 30)
VHF_COLOR = (30, 115, 50)
FM_COLOR = (30, 50, 165)
INKS = (
    INK,
    SUBTITLE_INK,
    MARGIN_LINE_COLOR,
    HOLE_COLOR,
    HOLE_EDGE_COLOR,
    UHF_COLOR,
    VHF_COLOR,
    FM_COLOR,
)
# Anti-aliased edges are snapped to this many shades between the paper and
# each ink. Fewer distinct colors make the PNG about half the size.
INK_SHADES = 3


# Mission reading


def mission_version(path: Path) -> tuple[int, ...]:
    match = re.search(r"_v([\d.]+)\.miz$", path.name)
    if match is None:
        return ()
    return tuple(int(part) for part in match.group(1).split(".") if part)


def newest_mission() -> Path:
    missions = sorted(
        MISSIONS_DIR.glob("Flashpoint_Levant_v*.miz"), key=mission_version
    )
    return missions[-1]


def lua_list(table) -> list:
    if table is None:
        return []
    return [table[i] for i in range(1, len(table) + 1)]


@dataclass(frozen=True)
class Carrier:
    name: str
    frequency: str
    tacan: str
    icls: str
    link4: str


# Pylon number to the launcher CLSIDs the mission editor restricts on it
Restrictions = dict[int, frozenset[str]]


@dataclass
class MissionData:
    # Unit type to radio index to (MHz, modulation) presets
    presets: dict[str, dict[int, list[tuple[float, int]]]]
    # Unit type to the carriers its client slots start on
    carriers: dict[str, list[Carrier]]
    # Unit type to the restrictions of each of its client slots
    restrictions: dict[str, list[Restrictions]] = field(default_factory=dict)

    def common_restrictions(self, unit_type: str) -> Restrictions:
        """The restrictions most of the type's slots have."""
        counts = Counter(
            tuple(sorted(r.items())) for r in self.restrictions.get(unit_type, [])
        )
        if not counts:
            return {}
        most_common, _ = counts.most_common(1)[0]
        return dict(most_common)


def slot_restrictions(unit) -> Restrictions:
    payload = unit.payload
    if payload is None or payload.restricted is None:
        return {}
    restrictions: Restrictions = {}
    for pylon, clsids in payload.restricted.items():
        restrictions[int(pylon)] = frozenset(str(c) for c in clsids.values())
    return restrictions


def read_dct_beacons() -> dict[str, tuple[str, str]]:
    """Airbase name to TACAN and ICLS channel, from the DCT airbase files.
    DCT turns on a carrier's TACAN and ICLS from these at mission start."""
    beacons: dict[str, tuple[str, str]] = {}
    for path in sorted(THEATER_DIR.glob("*/Airbase/*.dct")):
        lua = lupa.LuaRuntime()
        lua.execute(path.read_text())
        definition = lua.globals()
        if definition.tacan is None:
            continue
        icls = "" if definition.icls is None else str(definition.icls)
        beacons[definition.name] = (definition.tacan, icls)
    return beacons


def group_tasks(group) -> list:
    """The route tasks of a group, unwrapped from WrappedAction."""
    tasks = []
    for point in lua_list(group.route.points if group.route else None):
        if point.task is None or point.task.params is None:
            continue
        for task in lua_list(point.task.params.tasks):
            action = task.params.action if task.params else None
            tasks.append(action if action is not None else task)
    return tasks


def read_carriers(mission) -> dict[int, Carrier]:
    """Ship unit ID to carrier data for the blue ships that have a DCT airbase
    file with a TACAN."""
    beacons = read_dct_beacons()
    carriers: dict[int, Carrier] = {}
    for coalition in mission.coalition.values():
        if coalition.name != COALITION:
            continue
        for country in lua_list(coalition.country):
            if country.ship is None:
                continue
            for group in lua_list(country.ship.group):
                tasks = group_tasks(group)
                for unit in lua_list(group.units):
                    if unit.name not in beacons:
                        continue
                    tacan, icls = beacons[unit.name]
                    frequency, _ = format_frequency(
                        unit.frequency / 1e6, unit.modulation
                    )
                    link4 = ""
                    for task in tasks:
                        is_link4 = task.id == "ActivateLink4"
                        if is_link4 and task.params.unitId == unit.unitId:
                            link4 = f"{task.params.frequency / 1e6:.1f}"
                    carriers[unit.unitId] = Carrier(
                        unit.name, frequency, tacan, icls, link4
                    )
    return carriers


def read_mission(miz: Path) -> MissionData:
    """Presets from the first blue client slot of each type, and the carriers
    each type starts on. Prints a warning if slots of one type have different
    presets."""
    with zipfile.ZipFile(miz) as archive:
        source = archive.read("mission").decode("utf-8")
    lua = lupa.LuaRuntime()
    lua.execute(source)
    mission = lua.globals().mission
    carriers = read_carriers(mission)
    data = MissionData({}, {})
    for coalition in mission.coalition.values():
        if coalition.name != COALITION:
            continue
        for country in lua_list(coalition.country):
            for category in ("plane", "helicopter"):
                if country[category] is None:
                    continue
                for group in lua_list(country[category].group):
                    first_point = lua_list(group.route.points)[0]
                    carrier = carriers.get(first_point.linkUnit)
                    for unit in lua_list(group.units):
                        is_client = unit.skill in ("Client", "Player")
                        if not is_client:
                            continue
                        data.restrictions.setdefault(unit.type, []).append(
                            slot_restrictions(unit)
                        )
                        type_carriers = data.carriers.setdefault(unit.type, [])
                        if carrier is not None and carrier not in type_carriers:
                            type_carriers.append(carrier)
                        radios: dict[int, list[tuple[float, int]]] = {}
                        if unit.Radio is not None:
                            for index, radio in unit.Radio.items():
                                channels = lua_list(radio.channels)
                                modulations = lua_list(radio.modulations)
                                modulations += [0] * (len(channels) - len(modulations))
                                radios[index] = list(zip(channels, modulations))
                        known = data.presets.setdefault(unit.type, radios)
                        if known != radios:
                            print(
                                f"warning: {unit.type} slot {unit.name!r} has "
                                "different presets; using the first slot's",
                                file=sys.stderr,
                            )
    for type_carriers in data.carriers.values():
        type_carriers.sort(key=lambda carrier: carrier.name)
    return data


def format_frequency(mhz: float, modulation: int) -> tuple[str, str | None]:
    """The frequency text and name of a preset. The name is None if the
    frequency is not in the comms plan."""
    khz = round(mhz * 1000)
    text = f"{khz / 1000:.3f}".rstrip("0")
    if text.endswith("."):
        text += "0"
    is_fm = modulation == 1 or khz < FM_MAX_KHZ
    text += " FM" if is_fm else " AM"
    return text, FREQUENCY_NAMES.get(khz)


# Rendering, adapted from dcs-docs missions/operation-infinity/render_kneeboard.py


@dataclass
class Table:
    heading: str | None
    header: list[str]
    rows: list[list[str]]
    footnote: str | None = None  # drawn on the line below the last row
    # Radio and loadout tables are kept whole in a column when the page fits,
    # so they can be read top to bottom
    keep_whole: bool = False

    def footnote_after(self, index: int) -> bool:
        is_last_row = index == len(self.rows) - 1
        return is_last_row and self.footnote is not None


@dataclass
class Card:
    title: str  # the aircraft
    subtitle: str  # the page contents
    blocks: list[Table]


CARD_HEADER = ["Ch", "Freq", "Name"]
CARRIER_HEADER = ["Ship", "Freq", "TACAN", "ICLS", "Link 4"]


def build_presets_card(
    unit_type: str, radios: dict[int, list[tuple[float, int]]]
) -> Card:
    spec = AIRCRAFT[unit_type]
    blocks: list[Table] = []
    for radio in spec.radios:
        rows: list[list[str]] = []
        for index, (mhz, modulation) in enumerate(radios[radio.index], start=1):
            text, name = format_frequency(mhz, modulation)
            if name is None:
                print(
                    f"warning: {unit_type} {radio.name} ch {radio.channel(index)}: "
                    f"{text} is not in the comms plan",
                    file=sys.stderr,
                )
            rows.append([radio.channel(index), text, name or ""])
        blocks.append(Table(radio.name, CARD_HEADER, rows, keep_whole=True))
    return Card(spec.name, "Radio Presets", blocks)


FREQUENCIES_HEADER = ["Freq", "Name"]
# Band name and whether a frequency in kHz is in it
BANDS: list[tuple[str, Callable[[int], bool]]] = [
    ("UHF", lambda khz: khz >= VHF_MAX_KHZ),
    ("VHF", lambda khz: FM_MAX_KHZ <= khz < VHF_MAX_KHZ),
    ("FM", lambda khz: khz < FM_MAX_KHZ),
]


# SkyEye GCI bot crash course, from https://github.com/dharmab/skyeye/blob/
# main/docs/PLAYER.md. The frequencies are SNIPER GCI BOT in the comms plan, in
# the order pilots should try them.
SKYEYE_FREQUENCIES_KHZ = [136000, 255000, 281500, 40000]
SKYEYE_SETUP = [
    ["1", "Name in DCS and SRS: Callsign ## | name"],
    ["", "e.g. Mobius 11 | Reaper"],
    ["2", "Tune a SkyEye frequency in SRS"],
    ["3", "Start every call with: Sniper, your callsign"],
    ["4", "Say digits singly: one one, zero six five"],
    ["5", "Say ranges and altitudes normally: twenty five"],
]
# Label and text; the first row is drawn as the table's column header
SKYEYE_HELP = [
    ["Trouble?", "Check the #gci-log channel in the Lima Kilo Discord"],
    ["More info:", "https://github.com/dharmab/skyeye/blob/main/docs/PLAYER.md"],
]
SKYEYE_BROADCASTS = [
    ["THREAT", "Hostile near you"],
    ["MERGED", "Fighter within 3 NM"],
    ["FADED", "Lost radar contact"],
]


@dataclass(frozen=True)
class SkyEyeRequest:
    name: str
    call: str  # what the pilot says, drawn bold
    replies: tuple[str, ...]  # SkyEye's reply, one line per entry


# Replies follow the SkyEye subtitle formats in pkg/composer
SKYEYE_BASIC_REQUESTS = [
    SkyEyeRequest(
        "Radio Check", "Sniper, Mobius 11, radio check", ("Mobius 11, 5 by 5.",)
    ),
    SkyEyeRequest(
        "Bogey Dope",
        "Sniper, Mobius 11, bogey dope",
        ("Mobius 11, threat BRAA 071/13, 17000,", "flank south, hostile, Flanker."),
    ),
    SkyEyeRequest(
        "Picture",
        "Sniper, Mobius 11, picture",
        (
            "Sniper, single group. Group bullseye 192/41,",
            "21000, track south, hostile, Flanker.",
        ),
    ),
]
SKYEYE_MORE_REQUESTS = [
    SkyEyeRequest(
        "Alpha Check",
        "Sniper, Mobius 11, alpha check",
        ("Mobius 11, Sniper, contact, alpha check bullseye 010/122",),
    ),
    SkyEyeRequest(
        "Vector to Tanker",
        "Sniper, Mobius 11, vector to tanker",
        ("Mobius 11, nearest tanker, Shell 1,", "BRA 099/75, 10000, track east"),
    ),
    SkyEyeRequest(
        "Vector to Home Plate",
        "Sniper, Mobius 11, vector to home plate",
        ("Mobius 11, vector to Incirlik Air Base, 045/120",),
    ),
    SkyEyeRequest(
        "Vector to Airfield",
        "Sniper, Mobius 11, vector to Hatay",
        ("Mobius 11, vector to Hatay Airport, 160/45",),
    ),
    SkyEyeRequest(
        "Declare (Bullseye)",
        "Sniper, Mobius 11, declare bullseye one two four, five",
        (
            "Mobius 11, group bullseye 124/5, 7000,",
            "track west, hostile, 2 contacts, Fitter.",
        ),
    ),
    # SkyEye replies with the group's bullseye, not the BRAA in the request
    SkyEyeRequest(
        "Declare (BRAA)",
        "Sniper, Mobius 11, declare BRAA zero nine zero, twenty five",
        (
            "Mobius 11, group bullseye 072/52, 8000,",
            "track north, hostile, Flogger.",
        ),
    ),
    SkyEyeRequest(
        "Snaplock",
        "Sniper, Mobius 11, snaplock one two five, ten, eight thousand",
        (
            "Mobius 11, threat BRAA 125/10, 8000,",
            "hot, hostile, 2 contacts, Flanker.",
        ),
    ),
    SkyEyeRequest(
        "Spiked",
        "Sniper, Mobius 11, spiked zero eight zero",
        (
            "Mobius 11, spike range 35, 16000,",
            "flank northeast, hostile, 2 contacts, Flanker.",
        ),
    ),
]


def skyeye_request_tables(requests: list[SkyEyeRequest]) -> list[Table]:
    """One table per request: the call is the bold column header and the reply
    the rows."""
    return [
        Table(r.name, [r.call], [[line] for line in r.replies], keep_whole=True)
        for r in requests
    ]


def build_skyeye_cards() -> list[Card]:
    frequencies = []
    for khz in SKYEYE_FREQUENCIES_KHZ:
        text, _ = format_frequency(khz / 1000, 0)
        frequencies.append([text])
    setup_blocks = [
        Table("Setup", ["#", "Step"], SKYEYE_SETUP, keep_whole=True),
        Table("Frequencies", [FREQ_COLUMN], frequencies, keep_whole=True),
        Table(
            "Broadcast Calls", ["Call", "Meaning"], SKYEYE_BROADCASTS, keep_whole=True
        ),
        *skyeye_request_tables(SKYEYE_BASIC_REQUESTS),
    ]
    more_blocks = [
        *skyeye_request_tables(SKYEYE_MORE_REQUESTS),
        Table("Help", SKYEYE_HELP[0], SKYEYE_HELP[1:], keep_whole=True),
    ]
    return [
        Card("SkyEye GCI", "Basics", setup_blocks),
        Card("SkyEye GCI", "More Requests", more_blocks),
    ]


def frequency_tables() -> list[Table]:
    """The named frequencies of the comms plan, one table per band. The
    tactical Red, Green, and Blue channels are left out."""
    blocks: list[Table] = []
    named = sorted((khz, name) for khz, name in FREQUENCY_NAMES.items() if name)
    for band, in_band in BANDS:
        rows = []
        for khz, name in named:
            if in_band(khz):
                text, _ = format_frequency(khz / 1000, 0)
                rows.append([text, name])
        blocks.append(Table(band, FREQUENCIES_HEADER, rows, keep_whole=True))
    return blocks


def build_frequencies_card(unit_type: str) -> Card:
    """The comms plan frequencies, for types with no mission presets."""
    return Card(AIRCRAFT[unit_type].name, "Frequencies", frequency_tables())


# How DCT checks loadouts, from Levant-theater/settings and DCT's
# src/dct/systems/loadouts.lua. The first row is drawn as the column header.
LOADOUT_RULES = [
    ["Each weapon costs points, Air-to-Air or Air-to-Ground"],
    ["Cost = points each × number carried"],
    ["e.g. 2 × AIM-54A at 8 points = 16 points"],
    ["Each category's total must not exceed the aircraft's max"],
    ["Guns and weapons not listed are FREE"],
    ["Before takeoff: F10 menu > Check Payload"],
]
TANKER_REFUELING = {"boom": "Boom", "probe": "Drogue"}
# Overview frequencies not in the tanker, carrier, or airfield tables
OVERVIEW_FREQUENCIES_KHZ = [253000, 30000, 134000, 135000, *SKYEYE_FREQUENCIES_KHZ]


def build_overview_card(carriers: list[Carrier]) -> Card:
    """One page for every aircraft: the comms plan frequencies, every tanker,
    carrier and airfield, and the loadout point rules."""
    tanker_rows = [
        [
            t.callsign,
            t.aircraft,
            TANKER_REFUELING[t.refueling],
            t.frequency,
            t.tacan,
            t.track,
            t.angels,
            t.kias,
        ]
        for t in TANKERS
    ]
    tanker_header = TANKER_HEADER[:2] + ["Type"] + TANKER_HEADER[2:]
    carrier_rows = [
        [c.name, c.frequency, c.tacan, c.icls, c.link4 or "-"] for c in carriers
    ]
    frequency_rows = []
    for khz in OVERVIEW_FREQUENCIES_KHZ:
        text, _ = format_frequency(khz / 1000, 0)
        frequency_rows.append([FREQUENCY_NAMES[khz], text])
    blocks = [
        Table("Frequencies", ["Name", FREQ_COLUMN], frequency_rows, keep_whole=True),
        Table("Tankers", tanker_header, tanker_rows),
        Table("Carriers", CARRIER_HEADER, carrier_rows),
        Table("Airfields", AIRFIELD_HEADER, AIRFIELDS, footnote=AIRFIELD_FOOTNOTE),
        Table("Loadout Points", LOADOUT_RULES[0], LOADOUT_RULES[1:], keep_whole=True),
    ]
    return Card("", "Overview", blocks)


def build_supporting_assets_card(unit_type: str, carriers: list[Carrier]) -> Card:
    """Tankers the type can refuel from, the carriers it starts on (naval
    types only), and the airfields."""
    blocks: list[Table] = []
    refueling = REFUELING.get(unit_type)
    if refueling is not None:
        rows = [
            [t.callsign, t.aircraft, t.frequency, t.tacan, t.track, t.angels, t.kias]
            for t in TANKERS
            if t.refueling == refueling
        ]
        heading = "Tankers (boom)" if refueling == "boom" else "Tankers (drogue)"
        blocks.append(Table(heading, TANKER_HEADER, rows))
    is_naval = unit_type in NAVAL_TYPES
    if is_naval and carriers:
        rows = [
            [c.name, c.frequency, c.tacan, c.icls, c.link4 or "-"] for c in carriers
        ]
        blocks.append(Table("Carriers", CARRIER_HEADER, rows))
    blocks.append(
        Table("Airfields", AIRFIELD_HEADER, AIRFIELDS, footnote=AIRFIELD_FOOTNOTE)
    )
    return Card(AIRCRAFT[unit_type].name, "Supporting Assets", blocks)


@dataclass(frozen=True)
class Restriction:
    cost: float
    category: str  # "aa" or "ag"


@dataclass
class PayloadSettings:
    """DCT payload settings from Levant-theater/settings."""

    # Weapon type name to cost and category. Weapons not listed cost nothing.
    restricted: dict[str, Restriction]
    # Category to the default point limit
    default_limits: dict[str, float]
    # Unit type to category to point limit
    type_limits: dict[str, dict[str, float]]

    def limits(self, unit_type: str) -> dict[str, float]:
        return {**self.default_limits, **self.type_limits.get(unit_type, {})}


def read_settings_file(name: str):
    lua = lupa.LuaRuntime()
    lua.execute((SETTINGS_DIR / name).read_text())
    return lua.globals()


def read_payload_settings() -> PayloadSettings:
    restricted = {
        str(name): Restriction(float(entry.cost), str(entry.category))
        for name, entry in read_settings_file(
            "restrictedweapons.cfg"
        ).restrictedweapons.items()
    }
    defaults = read_settings_file("payloadlimits.cfg")
    default_limits = {"aa": float(defaults.aa), "ag": float(defaults.ag)}
    type_limits = {
        str(unit_type): {str(k): float(v) for k, v in limits.items()}
        for unit_type, limits in read_settings_file("players.cfg").payloadlimits.items()
    }
    return PayloadSettings(restricted, default_limits, type_limits)


# Weapons left off the loadout page: training rounds and AI-only stores
NON_ORDNANCE = re.compile(
    r"practice|inert|captive|training|\bTP\b|\bBDU|\bCATM|for A\.I\.", re.IGNORECASE
)
CATEGORY_HEADINGS = {"aa": "Air-to-Air", "ag": "Air-to-Ground"}
# DCT sums the points of every weapon loaded in a category and rejects the
# loadout if the sum exceeds the category's maximum
LOADOUT_HEADER = ["Weapon", "Points each"]


def natural_key(text: str) -> list[str | int]:
    """Sort key comparing digit runs as numbers: GBU-8 sorts before GBU-24.
    Text parts are at even indices and numbers at odd ones, so the key never
    compares a string with a number."""
    parts: list[str | int] = []
    for i, part in enumerate(re.split(r"(\d+)", text.upper())):
        parts.append(int(part) if i % 2 else part)
    return parts


def format_points(points: float) -> str:
    return f"{points:g}"


def available_weapons(
    unit_type: str, loadouts: dict, restrictions: Restrictions
) -> set[str]:
    """Weapon type names on the type's pylons, less the launchers the mission
    editor restricts."""
    weapons: set[str] = set()
    for pylon, clsids in loadouts["aircraft"][unit_type].items():
        restricted = restrictions.get(int(pylon), frozenset())
        for clsid in clsids:
            if clsid not in restricted:
                weapons.update(loadouts["launchers"][clsid]["weapons"])
    return weapons


def build_loadout_card(
    unit_type: str,
    loadouts: dict,
    restrictions: Restrictions,
    settings: PayloadSettings,
) -> Card:
    limits = settings.limits(unit_type)
    # Community mods are not in the datamine, so their pages list every
    # weapon restrictedweapons.cfg costs
    is_known_type = unit_type in loadouts["aircraft"]
    if is_known_type:
        names = available_weapons(unit_type, loadouts, restrictions)
    else:
        names = {name for name, r in settings.restricted.items() if r.cost > 0}

    # Category to label to cost
    costs: dict[str, dict[str, float]] = {"aa": {}, "ag": {}}
    for name in names:
        if name not in loadouts["weapons"]:
            restriction = settings.restricted[name]
            label = name.replace("_", "-")
            if restriction.cost <= limits[restriction.category]:
                costs[restriction.category][label] = restriction.cost
            continue
        weapon = loadouts["weapons"][name]
        label = weapon["label"]
        is_gun = weapon["kind"] == "gun"
        is_non_ordnance = NON_ORDNANCE.search(f"{name} {label}") is not None
        if is_gun or is_non_ordnance:
            continue
        restriction = settings.restricted.get(name)
        if restriction is None:
            restriction = Restriction(0, weapon["kind"])
        is_banned = restriction.cost > limits[restriction.category]
        if is_banned:
            continue
        by_label = costs[restriction.category]
        by_label[label] = max(by_label.get(label, 0), restriction.cost)

    blocks: list[Table] = []
    for category, by_label in costs.items():
        if not by_label:
            continue
        ordered = sorted(by_label.items(), key=lambda item: natural_key(item[0]))
        rows = [
            [label, format_points(cost) if cost else "FREE"] for label, cost in ordered
        ]
        limit = format_points(limits[category])
        heading = f"{CATEGORY_HEADINGS[category]} (Max {limit} Points)"
        blocks.append(Table(heading, LOADOUT_HEADER, rows, keep_whole=True))
    if not is_known_type:
        blocks[-1].footnote = "Weapons not listed are FREE"
    return Card(AIRCRAFT[unit_type].name, "Loadout Points", blocks)


def frequency_color(text: str) -> tuple[int, int, int]:
    if not text:
        return INK
    if text.endswith("FM"):
        return FM_COLOR
    khz = round(float(text.split()[0]) * 1000)
    return VHF_COLOR if khz < VHF_MAX_KHZ else UHF_COLOR


class Fonts:
    def __init__(self, size: int):
        self.size = size
        self.body = ImageFont.truetype(BODY_FONT, size)
        self.bold = ImageFont.truetype(BOLD_FONT, size)
        self.title = ImageFont.truetype(BOLD_FONT, round(size * TITLE_SCALE))
        self.line = round(size * LINE_SPACING)
        self.title_line = TITLE_LINES * self.line
        self.gap = self.line
        self.pad = round(size * CELL_PADDING)
        self.baseline_raise = round(size * BASELINE_RAISE)
        self.body_advance = self.body.getlength("M")
        self.bold_advance = self.bold.getlength("M")
        # Table id to (table, column widths); the table is kept so its id is not
        # reused while the entry exists
        self.widths_cache: dict[int, tuple[Table, list[int]]] = {}

    def cell_font(self, column: str, is_header: bool) -> ImageFont.FreeTypeFont:
        return self.bold if is_header else self.body

    def table_width(self, table: Table) -> float:
        """The width of the cells, the heading, and the footnote. The heading
        of a table that may be split is measured with the continuation
        suffix; split_columns does not split a kept-whole table whose
        continued heading is too wide."""
        widths = [sum(self.column_widths(table))]
        if table.heading is not None:
            suffix = "" if table.keep_whole else CONTINUED_SUFFIX
            widths.append(self.bold_advance * len(table.heading + suffix))
        if table.footnote is not None:
            widths.append(self.body_advance * len(table.footnote))
        return max(widths)

    def column_widths(self, table: Table) -> list[int]:
        """Courier Prime is monospaced in both weights, so a text's width is its
        length times the glyph advance. Measuring each cell with getlength
        made the layout search slow."""
        key = id(table)
        cached = self.widths_cache.get(key)
        if cached is not None and cached[0] is table:
            return cached[1]
        widths = []
        for i, column in enumerate(table.header):
            widest = self.bold_advance * len(column)
            for row in table.rows:
                widest = max(widest, self.body_advance * len(row[i]))
            widths.append(round(widest) + 2 * self.pad)
        self.widths_cache[key] = (table, widths)
        return widths


# A row of a table in a column region: the table, the row index (-1 for the
# column header), and whether the heading is drawn above it
@dataclass
class Row:
    table: Table
    index: int
    heading: bool = False
    continued: bool = False


def column_rows(tables: list[Table]) -> list[Row]:
    rows: list[Row] = []
    for table in tables:
        rows.append(Row(table, -1, heading=table.heading is not None))
        rows.extend(Row(table, i) for i in range(len(table.rows)))
    return rows


def is_last_of_table(column: list[Row], i: int) -> bool:
    is_last_in_column = i + 1 == len(column)
    return is_last_in_column or column[i + 1].table is not column[i].table


def column_height(fonts: Fonts, column: list[Row]) -> int:
    total = 0
    for i, row in enumerate(column):
        total += fonts.line
        if row.heading:
            total += fonts.line
        if row.table.footnote_after(row.index):
            total += fonts.line
        if is_last_of_table(column, i):
            total += fonts.gap
    return total


def split_columns(
    fonts: Fonts, rows: list[Row], split_tables: bool
) -> tuple[list[Row], list[Row], int]:
    """Split rows into two columns of the least height. A table can continue in
    the second column under a repeated heading and column header. A radio
    table is split only with split_tables."""

    best: tuple[list[Row], list[Row], int] | None = None
    for split in range(1, len(rows)):
        first, second = rows[:split], rows[split:]
        if first[-1].index == -1:
            continue  # never leave a header alone at the bottom
        continues_table = second[0].index >= 0
        is_kept_whole = second[0].table.keep_whole
        if continues_table and is_kept_whole and not split_tables:
            continue
        heading = second[0].table.heading or ""
        continued_width = fonts.bold_advance * len(heading + CONTINUED_SUFFIX)
        continued_heading_overflows = continued_width > COLUMN_WIDTH
        if continues_table and continued_heading_overflows:
            continue
        if continues_table:
            table = second[0].table
            has_heading = table.heading is not None
            second = [Row(table, -1, heading=has_heading, continued=True)] + second
        tallest = max(column_height(fonts, first), column_height(fonts, second))
        if best is None or tallest < best[2]:
            best = (first, second, tallest)
    if best is None:
        return rows, [], column_height(fonts, rows)
    return best


@dataclass
class Placed:
    """A block placed on the page: a full-width table or a column region."""

    block: Table | None
    columns: tuple[list[Row], list[Row]] | None
    height: int


# Column layouts: "one" draws every table full width, "mixed" draws tables
# that fit half the page in two columns and the rest full width, and "all"
# draws every radio table in two columns. In "all", other tables (carriers)
# may be full width.
Columns = Literal["one", "mixed", "all"]


def layout(
    card: Card, fonts: Fonts, columns: Columns, split_tables: bool
) -> list[Placed] | None:
    """Place the blocks at one font size, or return None if they do not fit."""
    two_columns = columns != "one"
    header_height = fonts.title_line + fonts.line
    available = PAGE_HEIGHT - MARGIN_TOP - MARGIN_BOTTOM - header_height
    available -= fonts.gap

    def fits_column(block: Table) -> bool:
        return fonts.table_width(block) <= COLUMN_WIDTH

    placed: list[Placed] = []
    region: list[Table] = []

    def close_region() -> None:
        if region:
            rows = column_rows(region)
            first, second, height = split_columns(fonts, rows, split_tables)
            placed.append(Placed(None, (first, second), height))
            region.clear()

    for block in card.blocks:
        if two_columns and fits_column(block):
            region.append(block)
            continue
        if columns == "all" and block.keep_whole:
            return None
        close_region()
        if fonts.table_width(block) > CONTENT_WIDTH:
            return None
        heading_lines = 1 if block.heading else 0
        footnote_lines = 1 if block.footnote else 0
        lines = heading_lines + 1 + len(block.rows) + footnote_lines
        placed.append(Placed(block, None, lines * fonts.line + fonts.gap))
    close_region()

    if sum(p.height for p in placed) > available:
        return None
    return placed


def draw_on_line(
    draw: ImageDraw.ImageDraw,
    fonts: Fonts,
    xy: tuple[float, int],
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: tuple[int, int, int],
    anchor: str = "ls",
) -> None:
    """Draw text above the bottom of the grid line starting at y. anchor is a Pillow text anchor with a baseline ("s") vertical part."""
    x, y = xy
    baseline = y + fonts.line - fonts.baseline_raise
    draw.text((x, baseline), text, font=font, fill=fill, anchor=anchor)


def draw_table_row(
    draw: ImageDraw.ImageDraw, fonts: Fonts, x: int, y: int, table: Table, index: int
) -> None:
    widths = fonts.column_widths(table)
    is_header = index == -1
    texts = table.header if is_header else table.rows[index]
    for column, text, width in zip(table.header, texts, widths, strict=True):
        font = fonts.cell_font(column, is_header)
        is_frequency = column == FREQ_COLUMN and not is_header
        is_right_aligned = column in RIGHT_ALIGNED_COLUMNS and not is_header
        color = frequency_color(text) if is_frequency else INK
        if is_right_aligned:
            xy = (x + width - fonts.pad, y)
            draw_on_line(draw, fonts, xy, text, font, color, anchor="rs")
        else:
            draw_on_line(draw, fonts, (x + fonts.pad, y), text, font, color)
        x += width


def draw_column(
    draw: ImageDraw.ImageDraw, fonts: Fonts, x: int, y: int, column: list[Row]
) -> None:
    for i, row in enumerate(column):
        if row.heading:
            assert row.table.heading is not None
            suffix = CONTINUED_SUFFIX if row.continued else ""
            heading = row.table.heading + suffix
            draw_on_line(draw, fonts, (x, y), heading, fonts.bold, INK)
            y += fonts.line
        draw_table_row(draw, fonts, x, y, row.table, row.index)
        y += fonts.line
        if row.table.footnote_after(row.index):
            draw_footnote(draw, fonts, x, y, row.table)
            y += fonts.line
        if is_last_of_table(column, i):
            y += fonts.gap


def draw_footnote(
    draw: ImageDraw.ImageDraw, fonts: Fonts, x: int, y: int, table: Table
) -> None:
    assert table.footnote is not None
    draw_on_line(draw, fonts, (x, y), table.footnote, fonts.body, SUBTITLE_INK)


def draw_paper(draw: ImageDraw.ImageDraw) -> None:
    """Notebook paper: a red margin line and punched holes."""
    margin_line = (MARGIN_LINE_X, 0, MARGIN_LINE_X, PAGE_HEIGHT)
    draw.line(margin_line, fill=MARGIN_LINE_COLOR, width=LINE_WIDTH)
    for position in HOLE_POSITIONS:
        center_y = round(PAGE_HEIGHT * position)
        for offset, color in ((HOLE_EDGE_OFFSET, HOLE_EDGE_COLOR), (0, HOLE_COLOR)):
            left = HOLE_CENTER_X - HOLE_RADIUS + offset
            top = center_y - HOLE_RADIUS + offset
            box = (left, top, left + 2 * HOLE_RADIUS, top + 2 * HOLE_RADIUS)
            draw.ellipse(box, fill=color)


def draw_page(card: Card, fonts: Fonts, placed: list[Placed]) -> Image.Image:
    image = Image.new("RGB", (PAGE_WIDTH, PAGE_HEIGHT), PAPER)
    draw = ImageDraw.Draw(image)
    draw_paper(draw)
    x = MARGIN_LEFT
    y = MARGIN_TOP
    title_y = y + fonts.title_line - fonts.line
    draw_on_line(draw, fonts, (x, title_y), TITLE, fonts.title, INK)
    y += fonts.title_line
    subtitle = card.subtitle
    if card.title:
        subtitle = card.title + SUBTITLE_SEPARATOR + subtitle
    draw_on_line(draw, fonts, (x, y), subtitle, fonts.body, SUBTITLE_INK)
    y += fonts.line + fonts.gap
    for p in placed:
        if p.columns:
            draw_column(draw, fonts, x, y, p.columns[0])
            draw_column(draw, fonts, x + COLUMN_WIDTH + COLUMN_GAP, y, p.columns[1])
        else:
            block = p.block
            assert block is not None
            line_y = y
            if block.heading:
                draw_on_line(draw, fonts, (x, line_y), block.heading, fonts.bold, INK)
                line_y += fonts.line
            draw_table_row(draw, fonts, x, line_y, block, -1)
            for index in range(len(block.rows)):
                line_y += fonts.line
                draw_table_row(draw, fonts, x, line_y, block, index)
            if block.footnote is not None:
                draw_footnote(draw, fonts, x, line_y + fonts.line, block)
        y += p.height
    return image


def largest_fit(
    card: Card, columns: Columns, split_tables: bool, min_size: int
) -> tuple[Fonts, list[Placed]] | None:
    """The layout at the largest font size that fits, or None."""
    for size in range(MAX_FONT_SIZE, min_size - 1, -1):
        fonts = Fonts(size)
        placed = layout(card, fonts, columns, split_tables)
        if placed is not None:
            return fonts, placed
    return None


def render(card: Card) -> Image.Image:
    """Draw the card at the largest font size that fits, preferring all tables
    in two columns if that costs at most TWO_COLUMN_MAX_SHRINK pixels."""
    passes = [(False, SPLIT_FONT_SIZE), (True, MIN_FONT_SIZE)]
    for split_tables, min_size in passes:
        # Search the two-column layout below min_size, so it can be preferred
        # over a layout that just fits at min_size
        all_columns = largest_fit(card, "all", split_tables, MIN_FONT_SIZE)
        others = [
            fit
            for fit in (
                largest_fit(card, "one", split_tables, min_size),
                largest_fit(card, "mixed", split_tables, min_size),
            )
            if fit is not None
        ]
        # max keeps the first of equal sizes, so one column wins a tie
        best_other = max(others, key=lambda fit: fit[0].size, default=None)
        if all_columns is not None:
            nothing_else_fits = best_other is None
            all_columns_is_close_enough = (
                best_other is not None
                and all_columns[0].size >= best_other[0].size - TWO_COLUMN_MAX_SHRINK
            )
            if nothing_else_fits or all_columns_is_close_enough:
                return draw_page(card, *all_columns)
        if best_other is not None:
            return draw_page(card, *best_other)
    raise ValueError(f"{card.title} does not fit on a page at {MIN_FONT_SIZE} px")


def source_hash(card: Card) -> str:
    digest = hashlib.sha256()
    digest.update(repr(card).encode())
    digest.update(BODY_FONT.read_bytes())
    digest.update(BOLD_FONT.read_bytes())
    return digest.hexdigest()


def ink_palette() -> Image.Image:
    """A palette image of the paper and INK_SHADES shades from the paper to
    each ink, ending at the ink."""
    colors = [PAPER]
    for ink in INKS:
        for step in range(1, INK_SHADES + 1):
            fraction = step / INK_SHADES
            shade = (round(p + (i - p) * fraction) for p, i in zip(PAPER, ink))
            colors.append(tuple(shade))
    flat = [channel for color in colors for channel in color]
    palette = Image.new("P", (1, 1))
    # Unused entries repeat the paper color
    palette.putpalette(flat + list(PAPER) * (256 - len(colors)))
    return palette


def snap_to_inks(image: Image.Image) -> Image.Image:
    """Replace each pixel with the nearest color in ink_palette(). The result
    is RGB: only the pixel values change, not the PNG color type."""
    snapped = image.quantize(palette=ink_palette(), dither=Image.Dither.NONE)
    return snapped.convert("RGB")


def encode_png(image: Image.Image, source_sha256: str) -> bytes:
    """Encode the page as 24-bit RGB PNG, compressed with oxipng. Color type
    and bit depth reductions are off: DCS draws palette PNGs wrongly."""
    info = PngInfo()
    info.add_text(HASH_KEY, source_sha256)
    buffer = io.BytesIO()
    snap_to_inks(image).save(buffer, format="PNG", pnginfo=info)
    return oxipng.optimize_from_memory(
        buffer.getvalue(),
        level=OXIPNG_LEVEL,
        bit_depth_reduction=False,
        color_type_reduction=False,
        palette_reduction=False,
        grayscale_reduction=False,
    )


def stored_hash(path: Path) -> str | None:
    if not path.is_file():
        return None
    with Image.open(path) as image:
        return image.info.get(HASH_KEY)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Render per-aircraft radio preset kneeboard pages."
    )
    parser.add_argument("--miz", type=Path, help="mission file (default: newest)")
    parser.add_argument("--check", action="store_true", help="fail if a page is stale")
    parser.add_argument(
        "--force",
        action="store_true",
        help="rewrite every page, for changes to how pages are drawn",
    )
    args = parser.parse_args()

    miz = args.miz or newest_mission()
    print(f"reading {miz.relative_to(REPO_DIR)}", file=sys.stderr)
    data = read_mission(miz)

    unknown_types = sorted(set(data.presets) - set(AIRCRAFT))
    if unknown_types:
        print(f"no entry in AIRCRAFT: {', '.join(unknown_types)}", file=sys.stderr)
        return 1

    loadouts = json.loads(LOADOUTS_FILE.read_text())
    settings = read_payload_settings()
    # DCT matches the weapon type name exactly, so a misspelled entry costs 0
    unknown_weapons = sorted(set(settings.restricted) - set(loadouts["weapons"]))
    if unknown_weapons:
        print(
            "warning: restrictedweapons.cfg names weapons no kneeboard type "
            f"carries: {', '.join(unknown_weapons)}",
            file=sys.stderr,
        )

    expected_pages: dict[Path, Card] = {}
    # Carriers of every naval type, in first-seen order
    all_carriers = list(
        dict.fromkeys(
            carrier
            for unit_type in sorted(data.carriers)
            for carrier in data.carriers[unit_type]
        )
    )
    expected_pages[SHARED_IMAGES_DIR / OVERVIEW_PAGE] = build_overview_card(
        all_carriers
    )
    for number, card in enumerate(build_skyeye_cards(), start=1):
        expected_pages[SHARED_IMAGES_DIR / SKYEYE_PAGE.format(number)] = card
    for unit_type in sorted(data.presets):
        images = KNEEBOARD_DIR / unit_type / "IMAGES"
        # Types with no mission presets, like Flaming Cliffs types, get the
        # comms plan frequencies instead
        if AIRCRAFT[unit_type].radios:
            presets = data.presets[unit_type]
            expected_pages[images / PRESETS_PAGE] = build_presets_card(
                unit_type, presets
            )
        else:
            expected_pages[images / PRESETS_PAGE] = build_frequencies_card(unit_type)
        carriers = data.carriers[unit_type]
        expected_pages[images / SUPPORTING_ASSETS_PAGE] = build_supporting_assets_card(
            unit_type, carriers
        )
        expected_pages[images / LOADOUT_PAGE] = build_loadout_card(
            unit_type, loadouts, data.common_restrictions(unit_type), settings
        )

    problems: list[str] = []
    for page, card in expected_pages.items():
        current = source_hash(card)
        page_is_current = stored_hash(page) == current
        if page_is_current and not args.force:
            continue
        if args.check:
            problems.append(f"stale or missing: {page.relative_to(REPO_DIR)}")
            continue
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_bytes(encode_png(render(card), current))
        print(page.relative_to(REPO_DIR))

    existing: set[Path] = set()
    for page_name in PAGES + LEGACY_PAGES:
        existing |= set(KNEEBOARD_DIR.glob(f"*/IMAGES/{page_name}"))
    shared_pages = (OVERVIEW_PAGE, SKYEYE_PAGE.format("*"), *LEGACY_SHARED_PAGES)
    for page_name in shared_pages:
        existing |= set(SHARED_IMAGES_DIR.glob(page_name))
    extra = existing - set(expected_pages)
    for path in sorted(extra):
        if args.check:
            problems.append(f"not in the mission: {path.relative_to(REPO_DIR)}")
        else:
            path.unlink()
            print(f"removed {path.relative_to(REPO_DIR)}")

    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(f"Run: {RUN_COMMAND}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
