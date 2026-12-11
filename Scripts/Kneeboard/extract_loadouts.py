"""
Extract the pylons and weapons of each kneeboard aircraft type from the DCS
Lua datamine (https://github.com/Quaggles/dcs-lua-datamine) to
Scripts/Kneeboard/loadouts.json, which render_kneeboard.py reads for the
loadout pages.

Usage, from the repository root:
    uv run --project Scripts/Kneeboard Scripts/Kneeboard/extract_loadouts.py
    uv run --project Scripts/Kneeboard Scripts/Kneeboard/extract_loadouts.py \\
        --datamine PATH

Without --datamine, the latest datamine is cloned into a temporary directory.

The datamine redacts the weapon type in most launcher definitions, so a
launcher's weapon is found from the 3D model of each weapon it carries and
the weapon name in the launcher's display name.
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import lupa

from render_kneeboard import AIRCRAFT, LOADOUTS_FILE, REPO_DIR

DATAMINE_URL = "https://github.com/Quaggles/dcs-lua-datamine.git"
WEAPON_DIRS = ("rockets", "bombs", "torpedoes", "weapons_table/weapons")
UNIT_DIRS = ("db/Units/Planes/Plane", "db/Units/Helicopters/Helicopter")

# Top-level fields of a weapon definition. Nested tables are indented further.
WEAPON_FIELD = re.compile(
    r'^\t(name|model|display_name|user_name|displayName) = "([^"]*)"', re.MULTILINE
)
WEAPON_SHAPE = re.compile(r'^\t\t\tname = "([^"]*)"', re.MULTILINE)
WS_TYPE = re.compile(
    r"^\t(?:ws_type|wsTypeOfWeapon) = (?:<\d+>)?\{ (\d+), (\d+), (\d+)", re.MULTILINE
)
SHELLS_DIR = "weapons_table/weapons/shells"
# Labels are cut at a description (" - 500lb ...", ", 6x ...") and the NATO
# reporting name in parentheses
LABEL_DESCRIPTION = re.compile(r" - .*|, .*| \([^)]*\)")
# The datamine serializes shared tables as <1>{...} and references to them as
# <table 1>; functions as <function 1>
TABLE_LABEL = re.compile(r"<\d+>(?=\{)")
TABLE_REFERENCE = re.compile(r"<(?:table|function) \d+>")
ASSIGNMENT = re.compile(r"^_G(?:\[[^\]]*\])+ = ")


@dataclass
class Weapon:
    labels: set[str] = field(default_factory=set)
    models: set[str] = field(default_factory=set)
    display_name: str = ""
    ws_type: tuple[int, int, int] | None = None
    is_shell: bool = False


class Datamine:
    def __init__(self, root: Path):
        self.root = root / "_G"
        self.lua = lupa.LuaRuntime()
        self.weapons = self.read_weapons()
        self.models: dict[str, set[str]] = defaultdict(set)
        for name, weapon in self.weapons.items():
            for model in weapon.models:
                self.models[model].add(name)
        self.launchers = {}
        for path in (self.root / "launcher").glob("*.lua"):
            launcher = self.load(path)
            self.launchers[str(launcher.CLSID)] = launcher
        self.label_cache: dict[str, set[str]] = {}

    def load(self, path: Path):
        text = path.read_text()
        text = TABLE_LABEL.sub("", text)
        text = TABLE_REFERENCE.sub("nil", text)
        text = ASSIGNMENT.sub("return ", text, count=1)
        return self.lua.execute(text)

    def read_weapons(self) -> dict[str, Weapon]:
        weapons: dict[str, Weapon] = {}
        for directory in WEAPON_DIRS:
            for path in sorted((self.root / directory).rglob("*.lua")):
                text = path.read_text()
                fields = dict(WEAPON_FIELD.findall(text))
                name = fields.get("name")
                if not name:
                    continue
                weapon = weapons.setdefault(name, Weapon())
                if path.is_relative_to(self.root / SHELLS_DIR):
                    weapon.is_shell = True
                for key in ("display_name", "user_name", "displayName"):
                    if key in fields:
                        weapon.labels.add(fields[key])
                if not weapon.display_name:
                    weapon.display_name = fields.get("display_name") or fields.get(
                        "user_name", ""
                    )
                if "model" in fields:
                    weapon.models.add(fields["model"].lower())
                for shape in WEAPON_SHAPE.findall(text):
                    weapon.models.add(shape.lower())
                ws_type = WS_TYPE.search(text)
                if ws_type is not None and weapon.ws_type is None:
                    a, b, c = (int(group) for group in ws_type.groups())
                    weapon.ws_type = (a, b, c)
        return weapons

    def weapons_named_in(self, text: str) -> set[str]:
        """The weapons whose longest label appears in text as a whole word."""
        if text in self.label_cache:
            return self.label_cache[text]
        scored: list[tuple[int, str]] = []
        for name, weapon in self.weapons.items():
            lengths = [len(label) for label in weapon.labels if label_in(label, text)]
            if lengths:
                scored.append((max(lengths), name))
        best = max((score for score, _ in scored), default=0)
        result = {name for score, name in scored if score == best}
        self.label_cache[text] = result
        return result

    def launcher_weapons(self, clsid: str, parents: tuple[str, ...] = ()) -> set[str]:
        launcher = self.launchers.get(clsid)
        if launcher is None or clsid in parents:
            return set()
        ws_type = launcher.wsTypeOfWeapon
        if isinstance(ws_type, str):
            return {ws_type.rsplit(".", 1)[-1]}
        display_name = str(launcher.displayName or "")
        found: set[str] = set()
        elements = launcher.Elements
        if elements is not None:
            for element in elements.values():
                if lupa.lua_type(element) != "table":
                    continue
                if element.payload_CLSID:
                    nested = str(element.payload_CLSID)
                    found |= self.launcher_weapons(nested, (*parents, clsid))
                elif element.ShapeName:
                    by_model = self.models.get(str(element.ShapeName).lower(), set())
                    by_name = self.weapons_named_in(display_name)
                    agreed = by_model & by_name
                    found |= agreed or by_name or by_model
        if not found:
            found = self.weapons_named_in(display_name)
        return found

    def pylons(self, unit_type: str) -> dict[int, list[str]] | None:
        for directory in UNIT_DIRS:
            path = self.root / directory / f"{unit_type}.lua"
            if path.is_file():
                unit = self.load(path)
                pylons: dict[int, list[str]] = {}
                for pylon in (unit.Pylons or {}).values():
                    launchers = (pylon.Launchers or {}).values()
                    pylons[int(pylon.Number)] = [str(item.CLSID) for item in launchers]
                return pylons
        return None


def label_in(label: str, text: str) -> bool:
    pattern = r"(?<![\w-])" + re.escape(label) + r"(?![\w/])"
    return re.search(pattern, text, re.IGNORECASE) is not None


def weapon_kind(weapon: Weapon | None) -> str:
    """aa for air-to-air missiles, gun for shells, ag for the rest. The
    loadout page uses this for weapons not in restrictedweapons.cfg; listed
    weapons use the category there."""
    if weapon is None:
        return "ag"
    if weapon.is_shell:
        return "gun"
    if weapon.ws_type is None:
        return "ag"
    _, level2, level3 = weapon.ws_type
    is_missile = level2 == 4
    # 7 is an air-to-air missile and 34 a MANPADS (Mistral, Igla, Stinger)
    is_air_to_air = is_missile and level3 in (7, 34)
    is_shell = level2 == 6
    if is_air_to_air:
        return "aa"
    if is_shell:
        return "gun"
    return "ag"


def short_label(text: str) -> str:
    return LABEL_DESCRIPTION.sub("", text).strip()


def extract(datamine_dir: Path) -> dict:
    datamine = Datamine(datamine_dir)
    version_file = datamine.root / "__DCS_VERSION__.lua"
    aircraft: dict[str, dict[str, list[str]]] = {}
    launchers: dict[str, dict] = {}
    used_weapons: set[str] = set()
    launcher_labels: dict[str, str] = {}
    missing: list[str] = []
    for unit_type in sorted(AIRCRAFT):
        pylons = datamine.pylons(unit_type)
        if pylons is None:
            missing.append(unit_type)
            continue
        aircraft[unit_type] = {str(n): clsids for n, clsids in sorted(pylons.items())}
        for clsids in pylons.values():
            for clsid in clsids:
                if clsid in launchers:
                    continue
                launcher = datamine.launchers.get(clsid)
                names = sorted(datamine.launcher_weapons(clsid))
                display_name = str(launcher.displayName) if launcher else clsid
                launchers[clsid] = {"name": display_name, "weapons": names}
                used_weapons.update(names)
                # A weapon with no display name is labeled from a launcher that
                # carries only it
                if len(names) == 1:
                    launcher_labels.setdefault(names[0], display_name)
    weapons = {}
    for name in sorted(used_weapons):
        weapon = datamine.weapons.get(name)
        if weapon is not None and weapon.display_name:
            label = weapon.display_name
        else:
            label = launcher_labels.get(name, name)
        weapons[name] = {"label": short_label(label), "kind": weapon_kind(weapon)}
    if missing:
        print(f"not in the datamine: {', '.join(missing)}", file=sys.stderr)
    return {
        "dcs_version": version_file.read_text().strip(),
        "aircraft": aircraft,
        "launchers": dict(sorted(launchers.items())),
        "weapons": weapons,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--datamine", type=Path, help="dcs-lua-datamine checkout")
    args = parser.parse_args()
    if args.datamine is not None:
        data = extract(args.datamine)
    else:
        with tempfile.TemporaryDirectory() as temp:
            checkout = Path(temp) / "dcs-lua-datamine"
            print(f"cloning {DATAMINE_URL}", file=sys.stderr)
            subprocess.run(
                ["git", "clone", "--depth", "1", DATAMINE_URL, str(checkout)],
                check=True,
            )
            data = extract(checkout)
    LOADOUTS_FILE.write_text(json.dumps(data, indent=1, sort_keys=False) + "\n")
    print(LOADOUTS_FILE.relative_to(REPO_DIR))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
