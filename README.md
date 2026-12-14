# Cook'n 8 → Mealie migration

Moves recipes from the legacy **DVO Cook'n 8 / Cook'n 99** desktop program
(FoxPro database) into **Mealie** (tested with v3.33.0) by repackaging them in
the format Mealie's built-in **"DVO Cook'n X3"** migrator imports. Mealie itself
is not modified.

```
cookn data/Cook'n/RECIPE8.DBF …  ──convert──▶  cookn-mealie-import.zip  ──Mealie "DVO Cook'n X3" migration──▶  Mealie
                                               cookn-mealie-import.manifest.json  ──verify──▶  pass/fail report
```

## What's in this folder

| Path | Purpose |
| --- | --- |
| `cookn8_to_mealie.py` | Converter and helper CLI: `convert`, `upload`, `finalize`, `verify` |
| `test_cookn8_to_mealie.py` | Unit tests for the parsing rules |
| `requirements.txt` | Python dependencies (`dbfread`, `Pillow`) |
| `cookn data/Cook'n/` | Copy of the old Cook'n 8 install. The recipe data is here. |
| `cookn data/Cook'n9/` | Cook'n 9 program files only (no recipe data; ignored) |
| `build/` | Generated import zip and manifest |

### Source data used

| File | Contents |
| --- | --- |
| `RECIPE8.DBF` + `RECIPE8.FPT` | 787 recipes: name, description, instructions, servings, and up to 50 ingredient slots (`QUANn`, `UNITn`, `INGRn`, `1INFOn` prefix, `2INFOn` suffix) |
| `Book.dbf`, `Chapter.dbf` | 2 books and 49 chapters; each recipe belongs to a chapter |
| `Food.dbf`, `Unit.dbf` | Food and unit names referenced by ingredient slots |
| `Cook'n Recipe Organizer/pictures/*.bmp` | Recipe photos, referenced by each recipe's `MEDIA` field (204 recipes have one) |

## Prerequisites

* Python 3.10+.
* A running Mealie instance and an account that can run Data Migrations. For
  the dev environment, start it with `docker compose up -d`
* *Optional* For the scripted steps (`upload` / `finalize` / `verify`): a Mealie API token.
  In Mealie, open **Profile → API Tokens**, create a token, and export it:

  ```bash
  export MEALIE_URL=http://localhost:9925
  export MEALIE_TOKEN=<token>
  ```

  Note you can build the zip files upload without an API token; the token is only needed for automatic upload, verification.

## Step-by-step

### 1. Set up (once)

```bash
cd ~/bin/cooknconvert
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest test_cookn8_to_mealie   # optional sanity check
```

### 2. Back up Mealie (recommended)

**Settings → Backups → Create**. If the import has to be redone, restore this
backup first. Re-importing on top of existing recipes creates duplicates such as
"Guacamole (1)".

### 3. Convert the Cook'n data

```bash
.venv/bin/python cookn8_to_mealie.py convert "cookn data folder" -o build/cookn-mealie-import.zip
```

You can pass the folder containing `RECIPE8.DBF` or any parent folder. Expected output:

```
Books: 2  Chapters: 49  Recipes: 787
Units: 42  Foods: 768  Ingredient lines: 6995 (...)
Wrote build/cookn-mealie-import.zip (17.7 MB) and build/cookn-mealie-import.manifest.json
```

Options:

| Option | Effect |
| --- | --- |
| `--full-book-names` | Keep full book names in categories. By default "The DVO.com Cookbook -- A Tasty Collection…" is shortened to "DVO.com Cookbook". |
| `--book-name 2="Mom's Recipes"` | Rename a book by its Cook'n UID (repeatable) |
| `--no-images` | Skip photos |
| `--jpeg-quality`, `--max-image-size` | Control image conversion (BMP → JPEG; defaults 90 and 1600 px) |

### 4. Import into Mealie

Choose **one** of these:

**A. Scripted (recommended; fully repeatable)**

```bash
.venv/bin/python cookn8_to_mealie.py upload build/cookn-mealie-import.zip --tag
```

This posts the zip to Mealie's migration API, prints the migration report, and
runs `finalize` automatically. It takes about 2–5 minutes. It refuses to run if
Mealie already contains recipes (override with `--force`). `--tag` adds a
`cookn` tag to every imported recipe.

**B. Through the Mealie web UI**

1. Go to **Settings → Data Migrations** (`/group/migrations`).
2. Under **Choose Migration Type**, select **DVO Cook'n X3**.
3. Click **Upload**, pick `build/cookn-mealie-import.zip`, and click **Submit**.
   Wait for the report row under *Previous Migrations* to say **Success**.
4. Mealie's importer title-cases category names ("Cook'N", "Stacy'S"). Restore
   the originals with:

   ```bash
   .venv/bin/python cookn8_to_mealie.py finalize build/cookn-mealie-import.manifest.json
   ```

   Option A runs this step for you. Skip it if you don't mind the title-casing.

   Note: in v3.33.0 the UI's "Tag all recipes with cookn tag" checkbox did not
   apply the tag in testing. Use option A with `--tag` if you need the tag.

### 5. Verify

```bash
.venv/bin/python cookn8_to_mealie.py verify build/cookn-mealie-import.manifest.json --deep
```

`verify` checks that every Cook'n recipe exists in Mealie with the right
category and photo. With `--deep`, it also checks that ingredient and step
counts match the converted data. Expected:

```
Source recipes: 787; recipes in Mealie: 787
Verification PASSED: every Cook'n recipe is present with matching categories, images, ingredient and step counts.
```

Any problem is listed and the command exits non-zero.

## How Cook'n data maps to Mealie

| Cook'n 8 | Mealie |
| --- | --- |
| Book + Chapter | One category, "`<Book> - <Chapter>`", e.g. "Stacy's Collection - Desserts". Use Mealie **Cookbooks** to group categories by book. |
| Recipe name | Name. Duplicate names get a Mealie suffix: "Guacamole (1)". |
| `DESCRIP` | Description. Column gaps become " · ". |
| `PREP: 10 MIN`, `COOK/BAKE/GRILL…: 15 MIN` in the description | Prep time / cook time. STAND/MARINATE times are not counted. |
| `SERVE` | Servings |
| Instructions | One step per non-blank line, with old "1." numbering removed |
| `MEDIA` picture (`.bmp`) | Recipe photo, converted to JPEG |
| Ingredient: qty + unit + food + prefix/suffix text | Structured Mealie ingredient (quantity, unit, food, note). Mealie reuses its own matching units/foods (exact unit name, ≥95% fuzzy food match) and creates the rest. |
| Package units such as `2 (15-ounce) can tomato sauce` | `30 ounces tomato sauce (2 cans)`. The real measure (ounce, pound, liter) becomes the unit and the package count becomes the note. |
| Ranges (`2 to 3`, `3-4`), headings (`Sauce:`, `CRUST`), unit with no quantity (`dash salt`), free text | Note-only ingredient line containing the original text, so nothing is lost to Mealie's single-number quantities |
| `1-1/2`, `1 /2`, `1//8` | Fixed to `1 1/2`, `1/2`, `1/8` |
| "..........Click the Edit tab…" (Cook'n UI hints) | Dropped |
| Brand, nutrition tables, Week/Year menus, shopping categories | Not migrated. These tables are empty, or unused by any recipe, in this data set. |

### Known data quirks (kept as-is)

* 14 ingredient lines in *Collection* use `11/2` where the instructions
  imply `1 1/2`. They are imported verbatim as note-only lines rather than
  guessed. Edit them in Mealie if desired.
* Some instructions contain nutrition facts, "Together Time" activities, and
  copyright lines from the original cookbooks. They appear as extra steps.

## Re-running from scratch

1. In Mealie, **Settings → Backups**, restore the backup taken in step 2. This
   removes the imported recipes, categories, foods, and units, along with
   anything else changed since that backup, such as cookbooks you created.
2. Run steps 3–5 again.

## How the archive is built (for maintainers)

Mealie's `CooknMigrator` (`mealie/services/migrations/cookn.py`) reads
`temp_*.dsv` files. Columns are separated by `||||` and rows by `!@#%^&*()`.
The converter writes these files:

| File | Columns |
| --- | --- |
| `temp_cookBook_desc.dsv` | ID, TITLE |
| `temp_chapter_desc.dsv` | ID, PARENT (book), TITLE |
| `temp_recipe.dsv` | ID, SERVES ("N servings"), PREPTIME, COOKTIME (minutes), INSTRUCTIONS (pre-numbered "1. …" lines) |
| `temp_recipe_desc.dsv` | ID, PARENT (chapter), TITLE, DESCRIPTION |
| `temp_ingredient.dsv` | ID, PARENT_ID, DISPLAY_ORDER, AMOUNT_QTY_STRING, AMOUNT_UNIT, INGREDIENT_FOOD_ID, BRAND_ID, PRE_QUALIFIER, POST_QUALIFIER (full note) |
| `temp_unit.dsv` / `temp_food.dsv` | ID, NAME, PLURAL_NAME[, ABBREVIATION]. Only units and foods that recipes use are included. |
| `temp_brand.dsv` | header only (required by the migrator) |
| `temp_media.dsv` + `img_r<uid>.jpg` | ID (file name), ENTITY_ID (recipe), MEDIA_CONTENT_TYPE |

IDs carry a prefix (`b`, `c`, `r`, `u`, `f`, `i`) because the migrator looks up
images by entity ID across books, chapters, and recipes. The manifest
(`*.manifest.json`) records each recipe's expected category, ingredient count,
step count, and image flag for `verify`.
