#!/usr/bin/env python3
"""Convert a legacy Cook'n 8 / Cook'n 99 (DVO) recipe database into an archive that
Mealie's built-in "DVO Cook'n X3" migrator can import, and optionally upload/verify it.

Cook'n 8 stores its data in FoxPro tables (RECIPE8.DBF/.FPT, Chapter.dbf, Book.dbf,
Food.dbf, Unit.dbf) plus BMP pictures. Mealie's Cook'n migrator expects the newer
Cook'n X3 "DSV" export (temp_*.dsv files). This script translates one into the other.

Subcommands:
  convert  Build the import .zip from a Cook'n 8 data folder.
  upload   POST the .zip to Mealie's migration API (same as the UI "Submit" button).
  verify   Check every source recipe exists in Mealie with its ingredients and image.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
import uuid
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from dbfread import DBF

COL_SEP = "||||"
ROW_SEP = "!@#%^&*()"
ENCODING = "cp1252"
MAX_INGREDIENTS = 50
PICTURES_SUBDIR = Path("Cook'n Recipe Organizer") / "pictures"

# Words that are adjectives rather than countable units, so they get no plural form.
NO_PLURAL = {"whole", "medium", "small", "large", "dozen"}
IRREGULAR_PLURALS = {"loaf": "loaves", "leaf": "leaves", "half": "halves"}
MASS_UNITS = {"ounce": Fraction(1), "oz": Fraction(1), "pound": Fraction(16), "lb": Fraction(16)}

_FRACTION = r"\d+/\d+"
_NUMBER = rf"(?:\d+\s+{_FRACTION}|{_FRACTION}|\d+(?:\.\d+)?|\.\d+)"
CLEAN_QTY_RE = re.compile(rf"^{_NUMBER}$")
PACKAGE_UNIT_RE = re.compile(r"^\((?P<size>[^)]+)\)\s*(?P<container>[A-Za-z ]+)$")
SIZE_PART_RE = re.compile(rf"({_NUMBER})\s*-\s*(ounce|oz|pound|lb|liter)\b")
NUMBERED_STEP_RE = re.compile(r"^\d+\s*[.)]\s+")
# Cook'n-specific UI hints (e.g. "....Click the Edit tab and select this entry...") are dropped.
JUNK_LINE_RE = re.compile(r"Click the Edit tab", re.IGNORECASE)
TIME_LABEL_RE = re.compile(
    r"\b(PREP(?:ARATION)?(?:\s+TIME)?|COOK|BAKE|BROIL|GRILL|ROAST|MICROWAVE|FRY|SIMMER)\s*:\s*"
    r"((?:\d+\s*(?:HRS?|HOURS?)\b\s*)?(?:\d+\s*(?:MIN(?:UTE)?S?)\b)?)",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- helpers


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    text = value.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    # The DSV delimiters must never appear inside a value.
    return text.replace("|", "/").replace(ROW_SEP, "")


def pluralize(word: str) -> str:
    if not word or word.lower() in NO_PLURAL or not word[-1].isalpha():
        return word
    if word.lower() in IRREGULAR_PLURALS:
        return IRREGULAR_PLURALS[word.lower()]
    if re.search(r"(s|sh|ch|x|z)$", word):
        return word + "es"
    if re.search(r"[^aeiou]y$", word):
        return word[:-1] + "ies"
    return word + "s"


def parse_qty(text: str) -> Fraction | None:
    """Parse a clean single quantity ("2", "1 1/2", "3/4", "1.5"). Returns None otherwise."""
    if not CLEAN_QTY_RE.match(text):
        return None
    total = Fraction(0)
    for part in text.split():
        if "/" in part:
            num, den = part.split("/")
            if int(den) == 0:
                return None
            frac = Fraction(int(num), int(den))
            # Improper fractions are ambiguous typos ("11/2" usually means "1 1/2", "4 41/2" means
            # "4-4 1/2"), so refuse them rather than guess; the line is kept verbatim as a note.
            if frac >= 1:
                return None
            total += frac
        else:
            total += Fraction(part)
    return total


def is_plural_qty(qty: str) -> bool:
    """True if any side of a quantity or range ("2", "1 1/2", "1 to 2", "3-4") exceeds one."""
    sides = re.split(r"\s*(?:\bto\b|\bor\b|-)\s*", qty)
    return any((value := parse_qty(side.strip())) is not None and value > 1 for side in sides)


def normalize_qty(raw: str) -> str:
    """Fix common Cook'n quantity typos so Mealie parses them correctly."""
    q = re.sub(r"\s+", " ", raw.replace("\xa0", " ")).strip()
    q = re.sub(r"(\d)\s*/+\s*(\d)", r"\1/\2", q)  # "1 /2", "1//8" -> "1/2", "1/8"
    q = re.sub(r"(?<![/\d])(\d+)-(\d+/\d+)$", r"\1 \2", q)  # "1-1/2" -> "1 1/2" (not "1/2-3/4")
    return q


def format_qty(value: Fraction) -> str:
    if value.denominator == 1:
        return str(value.numerator)
    if value.denominator in (2, 3, 4, 8, 16):
        whole, rem = divmod(value.numerator, value.denominator)
        frac = f"{rem}/{value.denominator}"
        return f"{whole} {frac}" if whole else frac
    return f"{float(value):.3f}".rstrip("0").rstrip(".")


def parse_minutes(text: str) -> int:
    hours = re.search(r"(\d+)\s*(?:HRS?|HOURS?)", text, re.IGNORECASE)
    mins = re.search(r"(\d+)\s*MIN", text, re.IGNORECASE)
    return (int(hours.group(1)) * 60 if hours else 0) + (int(mins.group(1)) if mins else 0)


def parse_times(description: str) -> tuple[int, int]:
    """Extract (prep, cook) minutes from text such as 'PREP: 10 MIN   BAKE: 1 HR 5 MIN'."""
    prep = cook = 0
    for match in TIME_LABEL_RE.finditer(description):
        minutes = parse_minutes(match.group(2))
        if match.group(1).upper().startswith("PREP"):
            prep += minutes
        else:
            cook += minutes
    return prep, cook


def clean_description(text: str) -> str:
    lines = [re.sub(r"\s{3,}", " · ", line.strip()) for line in clean_text(text).split("\n")]
    return "\n".join(lines).strip()


def split_steps(instructions: str) -> list[str]:
    """One step per non-empty line, with any existing "1." / "2)" numbering removed."""
    steps = []
    for line in clean_text(instructions).split("\n"):
        line = re.sub(r"[ \t]+", " ", line).strip()
        line = NUMBERED_STEP_RE.sub("", line)
        if line:
            steps.append(line)
    return steps


def short_book_name(name: str) -> str:
    """'The DVO.com Cookbook -- A Tasty Collection...' -> 'DVO.com Cookbook'."""
    short = name.split(" -- ")[0].strip()
    return re.sub(r"^the\s+", "", short, flags=re.IGNORECASE) or name


def find_data_dir(source: Path) -> Path:
    if (source / "RECIPE8.DBF").exists():
        return source
    for candidate in sorted(source.rglob("*")):
        if candidate.name.upper() == "RECIPE8.DBF":
            return candidate.parent
    raise SystemExit(f"Could not find RECIPE8.DBF under {source}")


def table(data_dir: Path, name: str) -> list[dict]:
    path = next((p for p in data_dir.iterdir() if p.name.lower() == f"{name.lower()}.dbf"), None)
    if path is None:
        raise SystemExit(f"Missing {name}.dbf in {data_dir}")
    return [dict(r) for r in DBF(str(path), encoding=ENCODING, char_decode_errors="replace")]


# --------------------------------------------------------------------------- model


@dataclass
class Ingredient:
    qty: str = ""
    unit_id: str = ""
    food_id: str = ""
    note: str = ""
    text: str = ""  # human-readable original line, used for verification/report


@dataclass
class Recipe:
    uid: int
    chapter_uid: int
    name: str
    description: str
    serves: str
    prep: int
    cook: int
    steps: list[str]
    ingredients: list[Ingredient]
    image: Path | None


@dataclass
class CooknData:
    books: dict[int, str]
    chapters: dict[int, tuple[int, str]]
    recipes: list[Recipe]
    units: dict[str, tuple[str, str, str]] = field(default_factory=dict)  # id -> name, plural, abbrev
    foods: dict[str, tuple[str, str]] = field(default_factory=dict)  # id -> name, plural
    stats: Counter = field(default_factory=Counter)


class Converter:
    def __init__(self, data_dir: Path, book_names: dict[int, str], short_names: bool):
        self.data_dir = data_dir
        self.unit_rows = {r["UID"]: r for r in table(data_dir, "Unit")}
        self.food_rows = {r["UID"]: r for r in table(data_dir, "Food")}
        self.book_names = book_names
        self.short_names = short_names
        self.units: dict[str, tuple[str, str, str]] = {}
        self.foods: dict[str, tuple[str, str]] = {}
        self.stats: Counter = Counter()
        self.pictures = {}
        pictures_dir = data_dir / PICTURES_SUBDIR
        if pictures_dir.is_dir():
            self.pictures = {p.stem.strip().lower(): p for p in pictures_dir.iterdir() if p.is_file()}

    def use_unit(self, uid: int) -> str:
        row = self.unit_rows[uid]
        name = row["NAME"].strip()
        unit_id = f"u{uid}"
        self.units[unit_id] = (name, pluralize(name), row["ABBREV"].strip())
        return unit_id

    def base_unit(self, name: str) -> str:
        uid = next(u for u, r in self.unit_rows.items() if r["NAME"].strip().lower() == name)
        return self.use_unit(uid)

    def use_food(self, uid: int) -> str:
        row = self.food_rows[uid]
        food_id = f"f{uid}"
        self.foods[food_id] = (row["NAME"].strip(), row["PLURAL"].strip())
        return food_id

    def split_package(self, unit_name: str, qty: Fraction | None):
        """'(15-ounce) can' x2 -> (30, base unit id, '2 cans'). None if not a package unit."""
        match = PACKAGE_UNIT_RE.match(unit_name)
        if not match:
            return None
        parts = SIZE_PART_RE.findall(match.group("size"))
        leftover = SIZE_PART_RE.sub("", match.group("size")).strip()
        if not parts or leftover:
            return None
        units = {u for _, u in parts}
        if units <= set(MASS_UNITS):
            size = sum(parse_qty(n) * MASS_UNITS[u] for n, u in parts)
            base = "ounce" if len(units) > 1 or units & {"ounce", "oz"} else "pound"
            if base == "pound":
                size /= 16
        elif units == {"liter"} and len(parts) == 1:
            size, base = parse_qty(parts[0][0]), "liter"
        else:
            return None
        count = qty if qty else Fraction(1)
        container = match.group("container").strip()
        noun = container if count <= 1 else pluralize(container)
        return size * count, self.base_unit(base), f"({format_qty(count)} {noun})"

    def convert_ingredient(self, rec: dict, i: int) -> Ingredient | None:
        raw_qty = clean_text(rec[f"QUAN{i}"]).strip()
        unit_uid, food_uid = rec[f"UNIT{i}"], rec[f"INGR{i}"]
        pre = clean_text(rec[f"1INFO{i}"]).strip(" ,")
        post = clean_text(rec[f"2INFO{i}"]).strip(" ,")
        if not (raw_qty or unit_uid or food_uid or pre or post):
            return None

        unit_row, food_row = self.unit_rows.get(unit_uid), self.food_rows.get(food_uid)
        unit_name = unit_row["NAME"].strip() if unit_row else ""
        food_name = food_row["NAME"].strip() if food_row else ""
        qty_str = normalize_qty(raw_qty)
        qty = parse_qty(qty_str) if qty_str else None

        if is_plural_qty(qty_str):
            unit_text = pluralize(unit_name)
            food_text = (food_row["PLURAL"].strip() if food_row else "") or food_name
        else:
            unit_text, food_text = unit_name, food_name
        text = " ".join(p for p in (raw_qty, unit_text, pre, food_text, post) if p)
        text = re.sub(r"\s+", " ", text)
        if JUNK_LINE_RE.search(text):
            self.stats["cookn_ui_lines_dropped"] += 1
            return None
        # Mealie hides the unit when there is no quantity ("dash salt" shows as "salt").
        unit_without_qty = unit_name and not qty and not PACKAGE_UNIT_RE.match(unit_name)
        if (qty_str and qty is None) or not (unit_name or food_name) or unit_without_qty:
            # Ranges ("2 to 3"), headings ("Sauce:") and free-text lines become note-only lines
            # so nothing is lost to Mealie's single-number quantity parser.
            self.stats["note_only_lines"] += 1
            return Ingredient(note=text, text=text)

        ing = Ingredient(text=text)
        package_note = ""
        if unit_name:
            package = self.split_package(unit_name, qty)
            if package:
                qty, ing.unit_id, package_note = package
                self.stats["package_units_split"] += 1
            else:
                ing.unit_id = self.use_unit(unit_uid)
        if food_name:
            ing.food_id = self.use_food(food_uid)
        ing.qty = format_qty(qty) if qty else ""
        ing.note = ", ".join(p for p in (package_note, pre, post) if p)
        self.stats["structured_lines"] += 1
        return ing

    def find_picture(self, media: str | None) -> Path | None:
        # MEDIA looks like 'c:\ORGAN\Holiday||' -> picture 'Holiday.bmp'
        first = (media or "").split("|")[0].strip()
        if not first:
            return None
        name = re.split(r"[\\/]", first)[-1].lower()
        # Names can contain dots ("Ch. 1 - Pizza"), so try the full name before stripping a suffix.
        picture = self.pictures.get(name) or self.pictures.get(Path(name).stem.strip())
        self.stats["images_found" if picture else "images_missing"] += 1
        return picture

    def run(self) -> CooknData:
        books = {}
        for row in table(self.data_dir, "Book"):
            name = row["NAME"].strip()
            if row["UID"] in self.book_names:
                name = self.book_names[row["UID"]]
            elif self.short_names:
                name = short_book_name(name)
            books[row["UID"]] = clean_text(name)
        chapters = {r["UID"]: (r["BOOK_UID"], clean_text(r["NAME"]).strip()) for r in table(self.data_dir, "Chapter")}

        recipes = []
        for rec in table(self.data_dir, "RECIPE8"):
            description = clean_description(rec["DESCRIP"])
            prep, cook = parse_times(description)
            if rec["PREPTIME"] or rec["COOKTIME"]:
                prep, cook = int(rec["PREPTIME"] or 0), int(rec["COOKTIME"] or 0)
            ingredients = [ing for i in range(1, MAX_INGREDIENTS + 1) if (ing := self.convert_ingredient(rec, i))]
            recipes.append(
                Recipe(
                    uid=rec["UID"],
                    chapter_uid=rec["CHAP_UID"],
                    name=clean_text(rec["NAME"]).strip(),
                    description=description,
                    serves=f"{int(rec['SERVE'])} servings" if rec["SERVE"] else "",
                    prep=prep,
                    cook=cook,
                    steps=split_steps(rec["INSTRUC"]),
                    ingredients=ingredients,
                    image=self.find_picture(rec["MEDIA"]),
                )
            )
        return CooknData(books, chapters, recipes, self.units, self.foods, self.stats)


# --------------------------------------------------------------------------- DSV writer


def dsv(headers: list[str], rows: list[list]) -> bytes:
    def cell(value) -> str:
        # Mealie's parser maps the delimiters to \x06/\x07, so none of these may appear in a value.
        text = clean_text(str(value))
        return text.replace("\x06", " ").replace("\x07", " ")

    lines = [COL_SEP.join(headers)] + [COL_SEP.join(cell(v) for v in row) for row in rows]
    return ROW_SEP.join(lines).encode("utf-8")


def to_jpeg(path: Path, quality: int, max_side: int) -> bytes:
    from PIL import Image

    with Image.open(path) as img:
        img = img.convert("RGB")
        img.thumbnail((max_side, max_side))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=quality, optimize=True)
        return out.getvalue()


def write_archive(data: CooknData, output: Path, images: bool, quality: int, max_side: int) -> None:
    recipe_rows, desc_rows, ingredient_rows, media_rows = [], [], [], []
    ingredient_seq = 0
    for r in data.recipes:
        rid = f"r{r.uid}"
        # Number every step explicitly so Mealie's parser keeps exactly these step boundaries.
        instructions = "\n".join(f"{n}. {s}" for n, s in enumerate(r.steps, 1))
        recipe_rows.append([rid, r.serves, r.prep, r.cook, instructions])
        desc_rows.append([rid, f"c{r.chapter_uid}", r.name, r.description])
        for order, ing in enumerate(r.ingredients, 1):
            ingredient_seq += 1
            ingredient_rows.append([f"i{ingredient_seq}", rid, order, ing.qty, ing.unit_id, ing.food_id, "", "", ing.note])
        if images and r.image:
            media_rows.append([f"img_{rid}.jpg", rid, "image/jpeg"])

    tables = {
        "temp_cookBook_desc": (["ID", "TITLE"], [[f"b{k}", v] for k, v in data.books.items()]),
        "temp_chapter_desc": (["ID", "PARENT", "TITLE"], [[f"c{k}", f"b{b}", t] for k, (b, t) in data.chapters.items()]),
        "temp_recipe": (["ID", "SERVES", "PREPTIME", "COOKTIME", "INSTRUCTIONS"], recipe_rows),
        "temp_recipe_desc": (["ID", "PARENT", "TITLE", "DESCRIPTION"], desc_rows),
        "temp_ingredient": (
            ["ID", "PARENT_ID", "DISPLAY_ORDER", "AMOUNT_QTY_STRING", "AMOUNT_UNIT", "INGREDIENT_FOOD_ID",
             "BRAND_ID", "PRE_QUALIFIER", "POST_QUALIFIER"],
            ingredient_rows,
        ),
        "temp_unit": (["ID", "NAME", "PLURAL_NAME", "ABBREVIATION"], [[k, *v] for k, v in data.units.items()]),
        "temp_food": (["ID", "NAME", "PLURAL_NAME"], [[k, *v] for k, v in data.foods.items()]),
        "temp_brand": (["ID", "NAME"], []),
        "temp_media": (["ID", "ENTITY_ID", "MEDIA_CONTENT_TYPE"], media_rows),
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, (headers, rows) in tables.items():
            zf.writestr(f"{name}.dsv", dsv(headers, rows))
        if images:
            for r in data.recipes:
                if r.image:
                    zf.writestr(f"img_r{r.uid}.jpg", to_jpeg(r.image, quality, max_side), zipfile.ZIP_STORED)


def write_manifest(data: CooknData, path: Path, images: bool) -> None:
    """Machine-readable list of what was exported; `verify` compares Mealie against it."""
    manifest = {
        "recipes": [
            {
                "uid": r.uid,
                "name": r.name,
                "category": f"{data.books[data.chapters[r.chapter_uid][0]]} - {data.chapters[r.chapter_uid][1]}",
                "ingredients": len(r.ingredients),
                "steps": len(r.steps),
                "has_image": images and r.image is not None,
            }
            for r in data.recipes
        ]
    }
    path.write_text(json.dumps(manifest, indent=1, ensure_ascii=False), encoding="utf-8")


# --------------------------------------------------------------------------- Mealie API


def api(base_url: str, token: str, path: str, data: bytes | None = None, content_type: str | None = None,
        method: str | None = None):
    req = urllib.request.Request(f"{base_url.rstrip('/')}/api/{path}", data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/json")
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=1800) as resp:
            return json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e:
        raise SystemExit(f"Mealie API {path} failed: HTTP {e.code} {e.read().decode(errors='replace')[:500]}")


def get_token(args) -> str:
    token = args.token or os.environ.get("MEALIE_TOKEN")
    if not token:
        raise SystemExit("Provide a Mealie API token with --token or the MEALIE_TOKEN environment variable.")
    return token


def load_manifest(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["recipes"]


def finalize(url: str, token: str, manifest: list[dict]) -> None:
    """Mealie's importer title-cases category names ("Cook'N", "Stacy'S"); restore the originals."""
    wanted = {r["category"].lower(): r["category"] for r in manifest}
    renamed = 0
    for cat in api(url, token, "organizers/categories?perPage=-1")["items"]:
        target = wanted.get(cat["name"].lower())
        if target and cat["name"] != target:
            body = json.dumps({"name": target}).encode()
            api(url, token, f"organizers/categories/{cat['id']}", body, "application/json", method="PUT")
            renamed += 1
    print(f"Finalize: restored the original capitalisation of {renamed} categories.")


def cmd_upload(args) -> None:
    token = get_token(args)
    existing = api(args.url, token, "recipes?perPage=1")["total"]
    if existing and not args.force:
        raise SystemExit(
            f"Mealie already has {existing} recipes; re-importing creates duplicates. Use --force to proceed anyway."
        )
    boundary = uuid.uuid4().hex
    fields = {"migration_type": "cookn", "add_migration_tag": "true" if args.tag else "false"}
    body = io.BytesIO()
    for key, value in fields.items():
        body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
    body.write(
        f'--{boundary}\r\nContent-Disposition: form-data; name="archive"; filename="{args.archive.name}"\r\n'
        "Content-Type: application/zip\r\n\r\n".encode()
    )
    body.write(args.archive.read_bytes())
    body.write(f"\r\n--{boundary}--\r\n".encode())
    print(f"Uploading {args.archive} to {args.url} (this takes several minutes)...")
    report = api(args.url, token, "groups/migrations", body.getvalue(), f"multipart/form-data; boundary={boundary}")
    entries = report.get("entries") or api(args.url, token, f"groups/reports/{report['id']}").get("entries", [])
    failures = [e for e in entries if not e.get("success")]
    print(f"Migration report: status={report.get('status')}, entries={len(entries)}, failures={len(failures)}")
    for e in failures[:20]:
        print(f"  FAIL: {e.get('message')} {e.get('exception')}")
    if failures or report.get("status") != "success":
        raise SystemExit("Migration did not fully succeed; see the report in Mealie > Data Migrations.")

    manifest_path = args.manifest or args.archive.with_suffix(".manifest.json")
    if manifest_path.exists():
        finalize(args.url, token, load_manifest(manifest_path))
    else:
        print(f"No manifest at {manifest_path}; skipping category finalize.")


def cmd_finalize(args) -> None:
    finalize(args.url, get_token(args), load_manifest(args.manifest))


def cmd_verify(args) -> None:
    token = get_token(args)
    manifest = load_manifest(args.manifest)
    summaries = api(args.url, token, "recipes?perPage=-1")["items"]
    by_key: dict[tuple[str, str], list[dict]] = {}
    for s in summaries:
        # Mealie renames recipes whose slug collides ("Guacamole" -> "Guacamole (1)").
        names = {s["name"], re.sub(r" \(\d+\)$", "", s["name"])}
        for cat in s.get("recipeCategory") or [{"name": ""}]:
            for name in names:
                by_key.setdefault((name, cat["name"].lower()), []).append(s)

    problems = []
    used: set[str] = set()
    for src in manifest:
        candidates = by_key.get((src["name"], src["category"].lower()), [])
        recipe = next((r for r in candidates if r["slug"] not in used and r["name"] == src["name"]), None) or next(
            (r for r in candidates if r["slug"] not in used), None
        )
        if not recipe:
            problems.append(f"MISSING: {src['name']!r} [{src['category']}]")
            continue
        used.add(recipe["slug"])
        if not any(c["name"] == src["category"] for c in recipe.get("recipeCategory", [])):
            problems.append(f"CATEGORY CASE: {src['name']!r} is not in {src['category']!r} (run `finalize`)")
        if src["has_image"] and not recipe.get("image"):
            problems.append(f"NO IMAGE: {src['name']!r}")
        if args.deep:
            full = api(args.url, token, f"recipes/{recipe['slug']}")
            got_ing = len(full.get("recipeIngredient") or [])
            got_steps = len(full.get("recipeInstructions") or [])
            if got_ing != src["ingredients"]:
                problems.append(f"INGREDIENTS {src['name']!r}: expected {src['ingredients']}, got {got_ing}")
            if got_steps != src["steps"]:
                problems.append(f"STEPS {src['name']!r}: expected {src['steps']}, got {got_steps}")

    print(f"Source recipes: {len(manifest)}; recipes in Mealie: {len(summaries)}")
    for p in problems:
        print("  " + p)
    if problems:
        raise SystemExit(f"Verification FAILED with {len(problems)} problem(s).")
    detail = " with matching categories, images, ingredient and step counts." if args.deep else " (use --deep for more)."
    print("Verification PASSED: every Cook'n recipe is present" + detail)


def cmd_convert(args) -> None:
    data_dir = find_data_dir(args.source)
    book_names = {}
    for item in args.book_name or []:
        uid, _, name = item.partition("=")
        book_names[int(uid)] = name
    data = Converter(data_dir, book_names, short_names=not args.full_book_names).run()
    write_archive(data, args.output, images=not args.no_images, quality=args.jpeg_quality, max_side=args.max_image_size)
    manifest = args.output.with_suffix(".manifest.json")
    write_manifest(data, manifest, images=not args.no_images)

    print(f"Read Cook'n data from: {data_dir}")
    print(f"Books: {len(data.books)}  Chapters: {len(data.chapters)}  Recipes: {len(data.recipes)}")
    print(f"Units: {len(data.units)}  Foods: {len(data.foods)}  Ingredient lines: "
          f"{sum(len(r.ingredients) for r in data.recipes)} ({dict(data.stats)})")
    print(f"Wrote {args.output} ({args.output.stat().st_size / 1e6:.1f} MB) and {manifest}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("convert", help="build the Mealie import zip from Cook'n 8 data")
    p.add_argument("source", type=Path, help="Cook'n data folder (containing RECIPE8.DBF, or a parent of it)")
    p.add_argument("-o", "--output", type=Path, default=Path("cookn-mealie-import.zip"))
    p.add_argument("--full-book-names", action="store_true", help="don't shorten book names in categories")
    p.add_argument("--book-name", action="append", metavar="UID=NAME", help="override a book's name (repeatable)")
    p.add_argument("--no-images", action="store_true")
    p.add_argument("--jpeg-quality", type=int, default=90)
    p.add_argument("--max-image-size", type=int, default=1600, help="longest image side in pixels")
    p.set_defaults(func=cmd_convert)

    for name, func, help_text in (
        ("upload", cmd_upload, "upload the zip via Mealie's migration API, then finalize"),
        ("finalize", cmd_finalize, "restore exact category names after a UI import"),
        ("verify", cmd_verify, "verify the import against the manifest"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--url", default=os.environ.get("MEALIE_URL", "http://localhost:9925"))
        p.add_argument("--token", help="Mealie API token (or set MEALIE_TOKEN)")
        p.set_defaults(func=func)
    sub.choices["upload"].add_argument("archive", type=Path)
    sub.choices["upload"].add_argument("--tag", action="store_true", help="tag recipes with 'cookn'")
    sub.choices["upload"].add_argument("--force", action="store_true", help="upload even if recipes already exist")
    sub.choices["upload"].add_argument("--manifest", type=Path, help="default: <archive>.manifest.json")
    sub.choices["finalize"].add_argument("manifest", type=Path)
    sub.choices["verify"].add_argument("manifest", type=Path)
    sub.choices["verify"].add_argument("--deep", action="store_true", help="also compare ingredient/step counts")

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    sys.exit(main())
