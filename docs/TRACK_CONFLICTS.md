# Track Migration & Conflict Report

Generated deterministically by `scripts/migrate_assets.py`.

## 1. Summary Counts

| Metric | Count |
| --- | ---: |
| Track metadata entries (`data/tracks/metadata.json`) | 260 |
| Raw Python `win` (`track_navi_data_win.json`) | 2 |
| Raw Python `ns` (`track_navi_data_update.json`) | 12 |
| Raw Python `v2` (`track_navi_data_v2.json`) | 257 |
| Raw Python `showroom` (`track_navi_data_showroom.json`) | 141 |
| Raw Python `collector` (`track_nav_data_collector.json`) | 2 |
| Raw Python `ini` (`track_navi_data_ini.ini`) | 1 |
| Internal Python overrides (`win -> ns -> v2 -> showroom -> collector -> ini`) | 3 |
| **Consolidated Python primary tracks** | **412** |
| Reference Rust merged total (`track_navi_data_rust_merged.json`) | 381 |
| Overlapping tracks (Python ∩ Rust) | 370 |
| Python-only tracks (Python \ Rust) | 42 |
| **Rust-only tracks added (`_source: rust_merged`)** | **11** |
| **Final routes in `data/tracks/routes.json`** | **423** |
| Overlapping tracks with differing action arrays (Python vs Rust) | 3 |
| Invalid action tokens cleaned/removed | 5 |
| Empty placeholder tracks in `v2` | 11 |

### Final Track Distribution by Winning `_source`

| `_source` | `need_improve` | Track Count |
| --- | --- | ---: |
| `win` | `true` | 0 |
| `ns` | `true` | 12 |
| `v2` | `false` | 257 |
| `showroom` | `false` | 140 |
| `collector` | `false` | 2 |
| `ini` | `false` | 1 |
| `rust_merged` | `false` | 11 |

## 2. Internal Python Override Resolutions

Priority order: `win -> ns (update) -> v2 -> showroom -> collector -> ini` (later wins).

| Track | Overridden Source | Winning Source | Notes |
| --- | --- | --- | --- |
| `CAREER 6` | `win` | `showroom` | `win` superseded by `showroom` per original selector order |
| `CAREER 2` | `win` | `showroom` | `win` superseded by `showroom` per original selector order |
| `SHOWROOM BMW 4` | `showroom` | `ini` | Preserved `trackcn` (`BMW i8 4阶段`) from `showroom` |

## 3. Rust-Only Tracks Added (11)

Added from `track_navi_data_rust_merged.json` with `_source: "rust_merged"` and `need_improve: false`.

| Track Key | Chinese Name (`trackcn`) | Rust Original `_source` | Actions Present |
| --- | --- | --- | --- |
| `AIRDROPPED` | 空投 | `win` | `L, R` |
| `ALL-INCLUSIVE` | 包罗万象 | `win` | `L, R` |
| `ANCIENT WONDER` | 古老奇观 | `win` | `L, R` |
| `GEZIRA ISLAND` | 杰基拉岛 | `win` | `L` |
| `INDUSTRIAL REVOLUTION` | 工业革命 | `win` | `L, R` |
| `PARIS OF THE EAST` | 东方巴黎 | `win` | `L, R` |
| `PURPLE` | 紫色大道 | `win` | `L, R` |
| `REACH FOR THE SKY` | 触摸天空 | `win` | `L, R` |
| `SLIPPERY WHEN` | 冰寒路滑 | `win` | `L, R` |
| `THE WINDMILLS` | 风车 | `win` | `L, R` |
| `UNDER CONSTRUC` | 建造施工 | `win` | `L, R` |

## 4. Cleaned / Removed Invalid Action Tokens (5)

Every token in `("L","R","X","Y","LL","RR","B","BB","YY-1","YY-2","YY-3")` was validated. Percentage tracks require `0 <= progress <= 100`; distance-based `collector` tracks allow `0 <= progress <= 10000`.

| Track | Source | Action | Index | Removed Token | Reason |
| --- | --- | --- | ---: | --- | --- |
| `GRAVEL GROOVES` | `v2` | `B` | 0 | `'-1-0.109'` | malformed duration token (expected '<progress>-<duration>', got 3 parts): '-1-0.109' |
| `QUANTUM JUMPS` | `v2` | `L` | 2 | `6285` | progress exceeds max (100): 6285 |
| `SHOWROOM FKP 6` | `showroom` | `L` | 0 | `-1` | negative progress value: -1 |
| `SPRINT FINISH` | `v2` | `YY-2` | 14 | `718` | progress exceeds max (100): 718 |
| `WINDMILLS` | `v2` | `LL` | 10 | `289` | progress exceeds max (100): 289 |

### Legacy Non-Action Fields Stripped (58 total, 19 non-empty)

Legacy showroom records contained non-standard keys (`B_YY-1`, `B_YY-2`, `REPEAT_1`) outside `ACTION_ORDER` that the original runtime ignored. They were stripped from `routes.json` to keep the route schema strict.

| Track | Source | Field | Original Value |
| --- | --- | --- | --- |
| `SHOWROOM EM 14` | `showroom` | `B_YY-2` | `[21, 56, 61, 79, 85]` |
| `SHOWROOM EM 15` | `showroom` | `REPEAT_1` | `[61, 62, 63, 64, 65]` |
| `SHOWROOM EM 3` | `showroom` | `B_YY-1` | `[4, 5, 14, 28, 30]` |
| `SHOWROOM EM 3` | `showroom` | `B_YY-2` | `[79]` |
| `SHOWROOM EM 5` | `showroom` | `B_YY-2` | `[66]` |
| `SHOWROOM RS 1` | `showroom` | `B_YY-1` | `[16]` |
| `SHOWROOM RS 1` | `showroom` | `B_YY-2` | `[0, 5, 50, 55, 75]` |
| `SHOWROOM RS 10` | `showroom` | `B_YY-2` | `[53]` |
| `SHOWROOM RS 6` | `showroom` | `B_YY-2` | `[23, 31]` |
| `SHOWROOM RS 7` | `showroom` | `B_YY-1` | `[13, 83]` |
| `SHOWROOM SAL 11` | `showroom` | `B_YY-1` | `[96]` |
| `SHOWROOM SAL 11` | `showroom` | `B_YY-2` | `[89]` |
| `SHOWROOM SAL 12` | `showroom` | `B_YY-2` | `[20]` |
| `SHOWROOM SAL 12` | `showroom` | `REPEAT_1` | `[0, 1]` |
| `SHOWROOM SAL 13` | `showroom` | `B_YY-1` | `[45, 50, 51]` |
| `SHOWROOM SAL 13` | `showroom` | `B_YY-2` | `[29, 30, 47, 80, 81, 95]` |
| `SHOWROOM SAL 13` | `showroom` | `REPEAT_1` | `[0]` |
| `SHOWROOM SAL 16` | `showroom` | `B_YY-1` | `[34]` |
| `SHOWROOM SAL 8` | `showroom` | `B_YY-1` | `[5]` |

## 5. Python vs Rust Action Array Conflicts (3 of 370 overlapping tracks)

Consolidated Python routes are retained as primary in `data/tracks/routes.json`. Each overlapping track whose action arrays differ from `track_navi_data_rust_merged.json` is listed below.

### `LARGE HILL`

- **Python primary `_source`**: `v2` *(empty `{}` stub in Python `v2`)*
- **Rust merged `_source`**: `win`
- **Differing actions**: `L`, `R`

| Action | Python Primary | Rust Merged |
| --- | --- | --- |
| `L` | `[]` | `[10, 11, 13, 14, 29, 30, 44, 45, 48, 49, 50, 51, 64, 65, 72, 73, 75, 76, 86, 87]` |
| `R` | `[]` | `[21, 22, 26, 27, 34, 35, 77, 78, 83, 84, 91, 92]` |

### `ROLLING MOTORWAY`

- **Python primary `_source`**: `v2`
- **Rust merged `_source`**: `v2`
- **Differing actions**: `L`, `R`, `LL`, `B`, `YY-1`, `YY-2`

| Action | Python Primary | Rust Merged |
| --- | --- | --- |
| `L` | `[31, 62]` | `[31, 63]` |
| `R` | `[10, 70, 84]` | `[12]` |
| `LL` | `[30]` | `[]` |
| `B` | `['27-0.92', '42-0.537', '54-1.724', '74-3.367']` | `['26-1.513', '41-0.1', '55-1.671', '77-2.056', '78-1.895']` |
| `YY-1` | `[49]` | `[42]` |
| `YY-2` | `[15, 16, 17, 18, 19, 20, 21, 33, 34, 35, 36, 37, 38, 39, 40, 60, 61, 63, 64, 65, 66, 67, 68, 69, 84, 85, 86, 87, 88, 89, 90, 91, 92, 93, 94, 95, 96, 97, 98, 99]` | `[15, 32, 59, 80, 82, 85, 90, 93, 95]` |

### `WATERSIDE`

- **Python primary `_source`**: `v2`
- **Rust merged `_source`**: `v2`
- **Differing actions**: `L`, `R`, `LL`, `B`, `BB`, `YY-1`, `YY-2`

| Action | Python Primary | Rust Merged |
| --- | --- | --- |
| `L` | `[40, 53, 73]` | `[27, 30, 42, 44, 52, 72]` |
| `R` | `[11]` | `[12, 14]` |
| `LL` | `[]` | `[29]` |
| `B` | `['24-0.069', '37-0.086', '48-0.096', '59-0.07', '68-0.063', '75-0.134']` | `['15-9.688', '56-5.478', '77-0.071', '85-0.22', '94-0.692']` |
| `BB` | `[]` | `[77]` |
| `YY-1` | `[17, 31, 56, 62]` | `[]` |
| `YY-2` | `[71, 72, 79, 80, 81, 82, 83, 84, 85, 86, 87, 88, 89, 90, 91, 92, 93, 94, 95, 96, 97, 98, 99]` | `[3, 69, 80, 87, 98]` |

## 6. Empty Placeholder Tracks in `v2` (11)

The following tracks exist in `track_navi_data_v2.json` with no action tokens (`{}`). Note that `LARGE HILL` has a populated route in `track_navi_data_rust_merged.json` (see Section 5 above); users can override any of these cleanly by dropping a JSON/INI file into `data/tracks/custom/`.

`BOLT OF SPEED`, `BRIDGE VIEW`, `CITY CRUISE`, `LARGE HILL`, `PARIS CIRCLE`, `REVERSE CIRCUIT`, `ROUND THE CITY`, `SKYBORNE ODYSSEY`, `THE CIRCUIT`, `TO THE SEINE`, `URBAN EXODUS`

## 7. Python-Only Tracks (42)

`ACROSS THE HEIGHTS`, `BOLT OF SPEED`, `BRIDGE VIEW`, `BULLET TRAIN SPRINT`, `CASTLE BAY CIRCUIT`, `CITY CRUISE`, `COUNTRYSIDE SPRINT`, `FAST AND COLORFUL`, `FIELDS OF VELOCITY`, `FLYING THROUGH CASCADES`, `FUJI FARM ROUTE`, `GLOOMSPIRE HOLLOW`, `GRAVEL GROOVES`, `HOLI HAVOC`, `INTO THE VALLEY`, `OCEAN VILLAGE RUSH`, `PADDY LOOP`, `PARIS CIRCLE`, `REVERSE CIRCUIT`, `ROCK TERRAIN`, `ROUND THE CITY`, `SEASIDE EXPRESS`, `SHIZOKA BACKGROUND`, `SHOWROOM CON 10`, `SHOWROOM CON 3`, `SHOWROOM CON 4`, `SHOWROOM CON 5`, `SHOWROOM CON 6`, `SHOWROOM CON 7`, `SHOWROOM CON 8`, `SHOWROOM CON 9`, `SKYBORNE ODYSSEY`, `SPICE CIRCUIT`, `TEA RUSH`, `THE CIRCUIT`, `TIGRA TRAIL`, `TO THE SEINE`, `URBAN EXODUS`, `VALLEY RING`, `VALLEY RUSH`, `VILLAGE FESTIVITY RACE`, `WHISPERING FALLS RUN`
