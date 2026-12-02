# Wysłanie zmian do maziggy/bambuddy

Zmiana jest podzielona na **dwa PR-y**, bo CONTRIBUTING wymaga „jedna funkcja na PR”:

| Gałąź (lokalnie) | Commit | Zawartość |
|---|---|---|
| `feature/hide-filament-presets` | `0e904fad` | ukrywanie presetów + „Ukryj wbudowane” |
| `feature/ams-color-palette` | `f35b693c` | edytowalna paleta kolorów (na bazie powyższej) |

Obie gałęzie wychodzą od `upstream/dev` (f23e8095). Nie są jeszcze wypchnięte.

## Kolejność (wymagana przez CONTRIBUTING)

1. **Załóż dwa issue** (teksty niżej) i poczekaj, aż maintainer je przypisze.
   PR bez przypisanego issue jest zamykany.
2. Uzupełnij numer issue w CHANGELOG obu gałęzi: `(#NNNN, requested and contributed by @mteden-dev)`.
3. Wypchnij gałęzie do forka i otwórz PR-y do **`dev`** (najpierw ukrywanie, potem paletę).
4. Zrób zrzuty ekranu przed/po (wymagane przy zmianach UI).
5. Otwórz PR do `maziggy/bambuddy-wiki` (szkic niżej) i podlinkuj go w obu PR-ach.

---

## Issue 1

**Title:** `[Feature]: Hide filament presets in Configure AMS Slot`

**Problem or Use Case**

Signed in to Bambu Cloud, the preset list in Configure AMS Slot holds every filament preset on the account. Mine has more than 2,400 (Profiles → Bambu Cloud), most of them presets for printers or materials I never use, plus the built-in fallback names. Search helps, but the list stays mostly noise, and there is no way to hide an entry without deleting it from Bambu Cloud.

**Proposed Solution**

- An eye button on each preset row hides that preset from the picker; hidden presets can be shown again ("Show hidden (n)") to unhide one.
- A "Hide built-in presets" checkbox leaves out the built-in fallback tier.
- The preset a slot is set to always stays listed, marked hidden.
- Stored per install (settings `hidden_filament_presets`, `hide_builtin_filament_presets`), so every user and SpoolBuddy see the same list; only `settings:update` can change it. Served via `/settings/ui-flags`, not the public `/ui-preferences`.
- Nothing is deleted from Bambu Cloud, Orca Cloud or local profiles.

**Alternatives Considered**

- Deleting presets in Bambu Studio: destructive, and many are presets I still want in the slicer.
- #3174 (opt out of cloud profiles entirely) is broader: I want the cloud presets, just not all of them.
- #3157/#3172 filter by inventory in the slicing selectors; this is the AMS slot picker and a manual choice.

**Contribution:** ✅ I have a working implementation with tests and would open the PR.

## Issue 2

**Title:** `[Feature]: Editable quick colours (with hex on hover) in Configure AMS Slot`

**Problem or Use Case**

The quick-colour swatches in Configure AMS Slot are a fixed set of 32 colours, and the tooltip shows only the name. To give a slot exactly the hex Bambu Studio uses for my filament, I have to look it up and type it each time. I can't add my own frequently used colours, hide ones I never use, or change their order.

**Proposed Solution**

- Hovering a swatch shows its name and hex (e.g. "Orange #FFA500"); the colour catalog swatches show their hex too.
- An "Edit colors" editor (settings:update only): add the current colour, rename, recolour, reorder (drag or arrows), hide behind the + button, remove, restore defaults.
- Stored per install in the setting `ams_color_palette` (JSON; empty = today's defaults), served via `/settings/ui-flags`.

**Alternatives Considered**

Typing the hex every time; the colour catalog (it lists brand colours, not my own palette).

**Contribution:** ✅ Implementation ready, builds on the preset-hiding PR (same modal).

---

## PR 1 (feature/hide-filament-presets → dev)

**Title:** `AMS slot picker: hide filament presets (#NNNN)`

```markdown
## Description

Lets users hide filament presets they never use from the Configure AMS Slot picker, and leave out the built-in fallback tier. With Bambu Cloud connected the list can hold thousands of presets.

## Related Issue

Fixes #NNNN

## Documentation

**Companion docs PRs**:
- Wiki: maziggy/bambuddy-wiki#___

- [x] Docs PR(s) linked above

## Type of Change

- [x] New feature (non-breaking change that adds functionality)

## Changes Made

- Eye button on each preset row (users with `settings:update`), "Show hidden (n)" / "Collapse hidden presets" toggle, "Hide built-in presets" checkbox.
- New settings `hidden_filament_presets` (JSON array of picker IDs: cloud setting_id, `local_<id>`, `orca_<id>`, `builtin_<filament_id>`) and `hide_builtin_filament_presets`, validated in `AppSettingsUpdate`; served via `/settings/ui-flags` (not the public `/ui-preferences`, since the IDs include private presets).
- Hiding is applied after the tier de-duplication, so hiding a cloud preset does not bring its built-in twin back; it runs in its own memo, so selecting a row does not rebuild the list.
- The slot's selected preset always stays listed, marked hidden.
- Controls are disabled until the hidden list has loaded (each change rewrites the whole list).
- The kiosk and regular layouts duplicated the preset list markup; both now use one renderer, since both need the hide button.
- `applySavedUiSettings` helper: writes the saved values into both `['settings']` and `['ui-settings']` caches and invalidates them.
- Strings in all 16 locales.

## Screenshots

<!-- before / after: preset list with hide buttons, "Show hidden (n)", built-in checkbox -->

## Testing

- [x] I have tested this on my local machine (and on my Raspberry Pi install)
- [x] I have tested with my printer model: <!-- e.g. X1C, P1S -->

New tests: `test_hidden_filament_presets.py` (validator), `test_hidden_filament_presets_api.py` (round trip, `/ui-flags`, not on `/ui-preferences`, 422), `hiddenFilamentPresets.test.ts`, `ConfigureAmsSlotModalHiddenPresets.test.tsx` (hide/unhide, built-in twin, checkbox, selected preset, not before load, no `settings:update`, no `settings:read`). `test_settings_ui_flags_3023.py` field set updated.

Ran: ruff check + format, basedpyright (0 errors), `npm run typecheck`, `lint`, `check:knip`, `check:i18n`, full vitest and full pytest. The only failures also fail on a clean `dev` checkout on my machine (macOS-specific network/fd tests, FTP timing, `lazyPage` on Node 26, `PrintersPageCardScale`, a flaky `EmbeddedCameraContext` test).

## Checklist

- [x] My code follows the project's coding style
- [x] I have commented my code where necessary
- [x] My changes generate no new warnings
- [x] I have tested my changes thoroughly
```

## PR 2 (feature/ams-color-palette → dev)

**Title:** `AMS slot picker: edit the quick colours (#NNNN)`

```markdown
## Description

Makes the quick-colour swatches in Configure AMS Slot editable and shows each swatch's hex on hover, so a slot can be given exactly the hex the slicer uses.

**Builds on #PR1** (same modal and the `applySavedUiSettings` helper); until that is merged this PR also shows its commit. Only the last commit is new.

## Related Issue

Fixes #NNNN

## Documentation

- Wiki: maziggy/bambuddy-wiki#___
- [x] Docs PR(s) linked above

## Type of Change

- [x] New feature (non-breaking change that adds functionality)

## Changes Made

- New `AmsColorPalette` component replacing the two duplicated quick-colour blocks (kiosk and regular layout). Hover/focus shows "Name #HEX".
- Editor for users with `settings:update`: add the current colour, rename, recolour, reorder (drag or arrows), hide behind +, remove, restore defaults. It stays disabled until the stored palette has loaded, so a save cannot overwrite it with the defaults.
- New setting `ams_color_palette` (JSON array of `{name, hex, hidden?}`, max 200; empty = defaults = the previous basic + extended colours), validated in `AppSettingsUpdate`, served via `/settings/ui-flags`.
- Colour catalog swatches show their hex in the tooltip.
- Strings in all 16 locales.

## Screenshots

<!-- before / after: hover readout, editor -->

## Testing

New tests: `test_ams_color_palette.py`, `test_ams_color_palette_api.py`, `amsColorPalette.test.ts`, `AmsColorPalette.test.tsx` (defaults, hover hex, pick, stored order, edit/reorder/hide/save, restore defaults, no editor before load or without `settings:update`). Same full-suite runs as PR 1.

## Checklist

- [x] My code follows the project's coding style
- [x] I have commented my code where necessary
- [x] My changes generate no new warnings
- [x] I have tested my changes thoroughly
```

---

## Wiki (maziggy/bambuddy-wiki, `docs/features/ams.md`)

Gotowy zmieniony plik:
[UPSTREAM_WIKI_ams.md](UPSTREAM_WIKI_ams.md) (cały plik `docs/features/ams.md` po zmianach)

Zmiany:
- nowa sekcja **Hiding Presets** (przed „Which K Profiles Are Offered”), do PR 1;
- „Color Picker Features” uzupełnione o podgląd hexa i nowa sekcja **Editing the Quick Colours**, do PR 2.
