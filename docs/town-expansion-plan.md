# College-town expansion plan

Status: proposal (December 19, 2026). Nothing in this plan is approved. Each
town still needs the owner's individual approval under
[town-onboarding.md](town-onboarding.md), and every source stays inactive until
then.

This plan ranks the town packages that are waiting for a decision, proposes the
order to add them in, and lists the gates each one has to pass first. It covers
Days 54, 55, 57 to 68 and 71. Columbia, SC (Day 56, Push only) and the towns
already onboarded (Lawrence and Manhattan, KS) are out of scope.

## Gate before any town is added

Adding a town adds scheduled imports, events and import history rows. On
December 18 the 1 GB data disk filled up, mostly with repeated import history
rows, and every import stopped. So no town goes ahead until all of these hold:

1. Imports are running again: the scheduler heartbeat is fresh and the last
   24 hours of scheduled runs succeeded.
2. The provenance fix (PR #187, write import history only on change) is merged
   and deployed, and its retention cleanup is done, as the owner approved.
3. The data disk has at least 30% free after that cleanup. This means real
   filesystem headroom on the disk (for example `df` on the mount, about 300 MB
   free on the 1 GB disk), not free pages inside the SQLite file (the freelist),
   which the filesystem cannot use until the file is compacted. If the cleanup
   cannot safely give space back to the filesystem, no town is onboarded.
4. The existing deployment gate in the runbook passes: memory headroom, no recent
   restarts, one healthy scheduler leader, startup sweeps done, no other deploy
   underway.
5. The previous town has had two days of clean scheduled runs and its onboarding
   report is posted.

One town at a time, each approved by name. A town that adds more than about
800 upcoming events goes in a week of its own, with a disk and memory check
before the next town.

## How the towns were ranked

| Factor | What counts |
|---|---|
| College-town fit | Bulletin is a college-town site. A town where the campus is a large part of local life ranks above a big metro where the campus is one of many. |
| Feed quality | Structured feeds (Localist, LiveWhale, Simpleview, The Events Calendar, ICS) are cheap to keep running. Hand-built HTML card configs break when a site changes. |
| Volume risk | Expected upcoming events, from feed counts where measured. Bigger towns cost more disk, memory and labeling. |
| Known problems | Dates without a year, pages built by script, overlapping campus calendars, metro-wide guides that need heavy filtering. |

Volume figures are upcoming events found in the research or measured on
December 19, 2026 through the public Localist API (`/api/2/events?days=60`).
They are estimates; the onboarding preview gives the real count.

## Proposed stages

### Stage 1: small, structured towns (first two, one at a time)

| Order | Town | Sources | Expected volume | Why first | Watch for |
|---|---|---|---|---|---|
| 1 | Norman, OK (Day 55) | 4: OU Engage and School of Music (LiveWhale group feeds), Sam Noble Museum (The Events Calendar), Visit Norman (Simpleview) | about 470 through May (394 Engage, 76 music) plus museum and Visit Norman | Every source is a structured feed already used elsewhere in Bulletin. No hand-built configs. | The whole OU calendar is too large to fetch, so only group feeds are used. Visit Norman may repeat OU events. |
| 2 | Stillwater, OK (Day 71) | 3: OSU Events (Localist), Prairie Arts Center (Localist place), Visit Stillwater (Simpleview) | about 350 OSU events per 60 days, 113 Visit Stillwater listings per 60 days | All structured. Fewest sources to maintain. | Prairie Arts Center is part of the OSU calendar, so it may be Not approved as a duplicate. Some Visit Stillwater weekly listings started years ago. |

### Stage 2: medium towns with mostly structured campus feeds

| Order | Town | Sources | Expected volume | Notes |
|---|---|---|---|---|
| 3 | Ames, IA (Day 68) | 7 | low (most sources list a handful of events) | Good campus mix. ISU calendar, Iowa State Center and the music department are HTML pages, so expect hand-built configs. Central Iowa Symphony is a season page and may be Unsupported. |
| 4 | Knoxville, TN (Day 57) | 8 | about 260 UT Knoxville events per 60 days plus venues | UT Localist is a clean feed. Pilot Light has no year on its dates and will likely fail. Knoxville Symphony lists a few out-of-town concerts. |
| 5 | Columbia, MO (Day 54) | 10 | about 1,200: Mizzou LiveWhale 765 upcoming, MU Engage ICS 371, Stephens Localist 69 per 60 days | Strong package, but the largest in this stage: run Mizzou and Engage in separate weeks. The Blue Note and Rose Music Hall share an operator and may duplicate each other. |
| 6 | Boulder, CO (Day 66) | 6 | about 660 CU Boulder events per 60 days plus venues | CU Localist includes academic deadlines, which the filters should drop. Venues are HTML pages. |

### Stage 3: towns that need cleanup before approval

These have overlapping campus calendars, platforms not yet checked, or thin town
coverage. Each should get a short source-list revision (a new package and
checksum) before it is put up for approval.

| Town | Sources | Issues to fix in the package |
|---|---|---|
| Waco, TX (Day 63) | 8 | Baylor Student Activities and Student Life likely overlap; School of Music may repeat the all-university calendar. The library LibCal feed has about 300 events. Keep one student feed. |
| Provo, UT (Day 64) | 6 | BYU Events, BYU Arts and School of Music may overlap; the BYU calendar platform is unknown (no Localist API). |
| College Station, TX (Day 59) | 4 | Only two town sources; Texas A&M calendar platform unknown. Look for Bryan and College Station city or library calendars. |
| Tempe, AZ (Day 62) | 8 | ASU Events covers four campuses, so the out-of-town filter matters. Tempe Marketplace (shopping center) is low value; consider dropping it. |
| Tucson, AZ (Day 61) | 6 | Pima County Library includes branches outside Tucson; Fox Tucson has no year on its dates. |

### Stage 4: big metros, re-scope before approval

| Town | Sources | Concern |
|---|---|---|
| Austin, TX (Day 58) | 8 | UT Austin alone is about 780 events per 60 days. Do512 is a metro-wide nightlife guide. Blanton, Long Center and Paramount have no year on their dates. |
| Nashville, TN (Day 60) | 6 | Tourist venues (Ryman, Country Music Hall of Fame) dominate; Anchor Link runs months ahead. |
| Cincinnati, OH (Day 65) | 8 | CityBeat covers Northern Kentucky; CCM dates have no year; Fountain Square repeats hours entries. |
| Houston, TX (Day 67) | 5 | Only 1 campus source of 5 (already noted by the owner); Houston Press is metro-wide. |

For these, the proposal is to rebuild each package around the campus and the
neighborhood next to it (for example UT Austin plus West Campus and Hyde Park
venues), drop metro-wide guides, and resubmit as a new package. They should come
after every town in stages 1 to 3.

## Upkeep estimate

| Stage | Towns | Sources | Structured feeds | Likely hand-built HTML configs |
|---|---|---|---|---|
| 1 | 2 | 7 | 7 | 0 |
| 2 | 4 | 31 | 8 | 23 |
| 3 | 5 | 32 | about 3 | about 29 |
| 4 | 4 | 27 | 7 | 20 |

Hand-built configs are the main ongoing cost: they break when a site redesigns
and show up in the daily repair runs. The counts come from the platform column
of the research spreadsheet; "Other/unknown" and plain WordPress pages are
counted as hand-built.

## What stays with the owner

- Approving each town by name (Full pipeline or Push only).
- Approving any revised package and its new checksum.
- Deciding whether Stage 4 towns are rebuilt or dropped.
- Anything about the data disk, retention or paid services.

The daily town prep routine keeps researching new towns and logs each package as
Waiting on the owner. It does not push or onboard anything while the gate above
is closed.
