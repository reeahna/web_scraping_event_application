"""Every main page fits phone, tablet and desktop screens in real browsers.

Starts the app on a local port, fills it with realistic data (long titles,
several events, a signed-in member with saved events and alerts, an admin),
then opens each page at several screen sizes and fails if anything makes the
page scroll sideways, the most common way a layout breaks on a phone, or is
cut off at the right edge (style.css clips sideways overflow on html and
body, so a too-wide element is hidden rather than scrollable).

On phone and tablet sizes it also checks what a finger has to hit: every link,
button and form field is at least 24 by 24 CSS pixels or has room around it
(WCAG 2.2 AA, 2.5.8 Target Size), and no two of them overlap. It repeats the
checks with the menus and filter panels open, since an open menu is where a
phone layout usually breaks.

Browsers: Chromium by default. LAYOUT_BROWSERS="chromium,firefox,webkit" runs
the same checks in Firefox and WebKit (Safari's engine), which CI does in its
`browsers` job. A browser that is not installed is skipped, not failed.
LAYOUT_SCREENSHOT_DIR=<dir> also saves a full-page screenshot of every page at
every size, for a person to look over.
"""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core.permissions import REGISTERED_USER, SUPER_ADMINISTRATOR
from app.models.user_engagement import SavedEvent
from app.services.notifications import SEVERITY_INFO, notify
from tests.browser_support import BROWSERS, launch, session_cookie

playwright_api = pytest.importorskip("playwright.sync_api")

# Phones (portrait and landscape), iPads (portrait and landscape, mini/Air
# and Pro), laptops and a wide monitor. Named so a failure and a screenshot
# say which one.
VIEWPORTS = {
    "phone-320": (320, 640),
    "phone-390": (390, 844),
    "phone-landscape-844": (844, 390),
    "ipad-portrait-768": (768, 1024),
    "ipad-air-portrait-820": (820, 1180),
    "ipad-landscape-1024": (1024, 768),
    "ipad-pro-portrait-1024": (1024, 1366),
    "ipad-air-landscape-1180": (1180, 820),
    "laptop-1280": (1280, 800),
    "desktop-1440": (1440, 900),
    "wide-1920": (1920, 1080),
}

LONG_WORD = "Supercalifragilisticexpialidocious-Interdisciplinary-Symposium"


@pytest.fixture
def layout_data(make_city, make_website, make_event, make_user, db_session):
    city = make_city(
        name="Ann Arbor",
        slug="ann-arbor",
        timezone="America/Detroit",
        state_or_region="MI",
        country="US",
        universities=["University of Michigan"],
    )
    make_city(name="East Lansing", slug="east-lansing", state_or_region="MI", country="US")
    website = make_website(
        city,
        name="University Calendar",
        base_url="https://events.example.edu",
        is_active=True,
        approved_pattern={"pattern_name": "static_html"},
        source_display_name="University Calendar",
    )
    today = datetime.now(UTC).date()
    events = []
    titles = [
        "Jazz Night at the Union",
        f"{LONG_WORD} on Climate, Cities and the Future of Transit in the Great Lakes Region",
        "Farmers Market",
        "Film Screening: A Very Long Title That Wraps Across Several Lines on a Phone",
        "Open Mic",
        "Career Fair",
    ]
    for i, title in enumerate(titles):
        events.append(
            make_event(
                city,
                title=title,
                canonical_url=f"https://events.example.edu/e/{i}",
                website=website,
                start_date=today + timedelta(days=i + 1),
                end_date=today + timedelta(days=i + 1),
                venue=f"Michigan League Ballroom, Room {100 + i}" if i % 2 else LONG_WORD,
                address="911 N University Ave, Ann Arbor, MI 48109",
                description=("A long description of the event. " * 20) + LONG_WORD,
            )
        )
    # A past saved event exercises the "expired" section of Saved.
    past = make_event(
        city,
        title="Last Week's Lecture",
        canonical_url="https://events.example.edu/e/past",
        website=website,
        start_date=today - timedelta(days=7),
    )

    member = make_user(email="member@example.com", role_name=REGISTERED_USER)
    admin = make_user(email="admin@example.com", role_name=SUPER_ADMINISTRATOR)
    for event in (events[0], events[1], past):
        db_session.add(SavedEvent(user_id=member.id, event_id=event.id))
    db_session.commit()
    for event in events[:3]:
        notify(
            db_session,
            notification_type="user_alert",
            severity=SEVERITY_INFO,
            title=f"New: {event.title}"[:255],
            message=f"{event.title} was added in Ann Arbor",
            recipients=[member],
            dedup_fingerprint=f"layout:{event.id}",
            related_resource_type="event",
            related_resource_id=event.id,
            action_url=f"/events/{event.id}",
        )
    # More than one page of admin notifications, so the inbox shows its pager.
    for i in range(55):
        notify(
            db_session,
            notification_type="test_event",
            severity=("error", "warning", SEVERITY_INFO)[i % 3],
            title=f"Website check {i}: {LONG_WORD}"[:255],
            message="Preview found no valid events. " + LONG_WORD,
            recipients=[admin],
            dedup_fingerprint=f"layout:admin:{i}",
            action_url=f"/admin/websites/{website.id}",
        )
    # A town suggestion with a note, a possible duplicate and a matching town,
    # so its review page shows every section.
    from app.models.suggestion import Suggestion, SuggestionNote

    suggestion = Suggestion(
        user_id=member.id, kind="town", title="Ann Arbor", region="Michigan",
        university="University of Michigan", details=("Calendars: " + LONG_WORD + "\n") * 3,
        source_url="https://example.com/" + LONG_WORD,
        public_reply="We're adding it this month. " + LONG_WORD,
    )
    db_session.add_all([
        suggestion,
        Suggestion(kind="town", title="Ann Arbor", region="MI", university="UMich",
                   contact_email="visitor@example.com"),
    ])
    db_session.commit()
    db_session.add(SuggestionNote(suggestion_id=suggestion.id, author_id=admin.id,
                                  body="Checked the city calendar. " + LONG_WORD))
    db_session.commit()
    return {"city": city, "event": events[1], "suggestion": suggestion}


# Reports what pokes past the right edge, so a failure names the element.
# Run on every page, not only when the page is wider than the screen: with
# overflow-x: clip on html and body, a too-wide element is cut off without
# making the page scroll.
_OVERFLOW_JS = """
() => {
  const width = document.documentElement.clientWidth;
  const scroll = document.documentElement.scrollWidth;
  const culprits = [];
  const sticksOut = (el) => {
    const r = el.getBoundingClientRect();
    return r.width > 2 && r.height > 2 && r.right > width + 1;
  };
  const scrollsInOwnBox = (el) => {
    for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) {
      const ox = getComputedStyle(p).overflowX;
      if (ox !== 'visible') return true;
    }
    return false;
  };
  const name = (el) => {
    const cls = typeof el.className === 'string' && el.className.trim()
      ? '.' + el.className.trim().split(/\\s+/).join('.') : '';
    return el.tagName.toLowerCase() + cls;
  };
  // Content of a closed <details> still reports a layout box in some
  // engines; checkVisibility() says whether it is actually shown.
  const shown = (el) => !el.checkVisibility || el.checkVisibility({visibilityProperty: true});
  for (const el of document.querySelectorAll('body *')) {
    if (!sticksOut(el) || scrollsInOwnBox(el) || !shown(el)) continue;
    const style = getComputedStyle(el);
    if (style.position === 'fixed' || style.visibility === 'hidden') continue;
    // Name the innermost things that stick out, with two ancestors for context.
    if ([...el.children].some(sticksOut)) continue;
    const path = [el.parentElement?.parentElement, el.parentElement, el]
      .filter((e) => e && e !== document.body).map(name).join(' > ');
    culprits.push(`${path} (right edge ${Math.round(el.getBoundingClientRect().right)}px)`);
    if (culprits.length >= 4) break;
  }
  return {width, scroll, culprits};
}
"""

# Everything a finger has to hit, measured on the page as it stands. A target
# smaller than 24 by 24 passes if a 24px circle around its centre touches no
# other target (the spacing exception of WCAG 2.5.8). A link inside a line of
# text is exempt, as WCAG allows. A checkbox or radio inside its label is
# measured as the label, since a tap anywhere on the label works.
_TAP_JS = """
() => {
  const MIN = 24;
  const selector = 'a[href], button, input:not([type=hidden]), select, textarea, '
    + 'summary, [role=button], [role=option]';
  const name = (el) => {
    const text = (el.getAttribute('aria-label') || el.textContent || el.value || '')
      .trim().replace(/\\s+/g, ' ').slice(0, 30);
    const cls = typeof el.className === 'string' && el.className.trim()
      ? '.' + el.className.trim().split(/\\s+/)[0] : '';
    return `${el.tagName.toLowerCase()}${cls}${text ? ` "${text}"` : ''}`;
  };
  const targets = [];
  const seen = new Set();
  for (const raw of document.querySelectorAll(selector)) {
    let el = raw;
    if (raw.matches('input[type=checkbox], input[type=radio]')) {
      const label = raw.closest('label');
      if (label) el = label;
    }
    if (seen.has(el)) continue;
    seen.add(el);
    if (el.checkVisibility && !el.checkVisibility({visibilityProperty: true})) continue;
    const style = getComputedStyle(el);
    if (style.pointerEvents === 'none') continue;
    if (el.closest('[inert], [aria-hidden=true]')) continue;
    const r = el.getBoundingClientRect();
    // Not rendered, or visually hidden for screen readers only.
    if (r.width <= 2 || r.height <= 2) continue;
    if (el.tagName === 'A' && style.display === 'inline') continue;
    targets.push({el, r, small: r.width < MIN - 0.5 || r.height < MIN - 0.5});
  }
  const related = (a, b) => a.el.contains(b.el) || b.el.contains(a.el);
  // An open menu, and the header stuck to the top of a scrolled page, are
  // layers drawn over the page on purpose: they cover what lies under them.
  // Only targets in the same layer are compared for overlap.
  const layer = (el) => {
    for (let p = el; p && p !== document.body; p = p.parentElement) {
      const pos = getComputedStyle(p).position;
      if (pos === 'absolute' || pos === 'fixed' || pos === 'sticky') return p;
    }
    return null;
  };
  const centre = (t) => [t.r.left + t.r.width / 2, t.r.top + t.r.height / 2];
  const distToRect = ([x, y], r) => Math.hypot(
    Math.max(r.left - x, 0, x - r.right), Math.max(r.top - y, 0, y - r.bottom));
  const small = [];
  const overlaps = [];
  for (const t of targets) {
    if (!t.small) continue;
    const c = centre(t);
    const crowded = targets.find((o) => o !== t && !related(t, o)
      && layer(t.el) === layer(o.el) && (o.small
      ? Math.hypot(c[0] - centre(o)[0], c[1] - centre(o)[1]) < MIN - 0.5
      : distToRect(c, o.r) < MIN / 2 - 0.5));
    if (crowded) {
      small.push(`${name(t.el)} is ${Math.round(t.r.width)}x${Math.round(t.r.height)}px, `
        + `too close to ${name(crowded.el)}`);
    }
  }
  for (let i = 0; i < targets.length; i++) {
    for (let j = i + 1; j < targets.length; j++) {
      const a = targets[i], b = targets[j];
      if (related(a, b) || layer(a.el) !== layer(b.el)) continue;
      const w = Math.min(a.r.right, b.r.right) - Math.max(a.r.left, b.r.left);
      const h = Math.min(a.r.bottom, b.r.bottom) - Math.max(a.r.top, b.r.top);
      if (w > 2 && h > 2) overlaps.push(`${name(a.el)} overlaps ${name(b.el)}`);
    }
  }
  return {small: small.slice(0, 6), overlaps: overlaps.slice(0, 6)};
}
"""

# Opens the folded-away panels a page has: the account menu, the town filters
# and the hide-categories panel inside them.
_OPEN_PANELS_JS = """
() => {
  const panels = document.querySelectorAll(
    'details.account-menu, details.filter-more, details.filter-exclude');
  panels.forEach((d) => { d.open = true; });
  return panels.length;
}
"""

_STUCK_HEADER_JS = """
() => {
  // Admin pages use <header class="site-header admin-header">; name both so
  // the check keeps finding the admin header even if its classes change.
  const header = document.querySelector('.admin-header, .site-header');
  if (!header) return null;
  const pos = getComputedStyle(header).position;
  const tall = header.getBoundingClientRect().height;
  if ((pos === 'sticky' || pos === 'fixed') && tall > window.innerHeight) {
    return `the header is ${Math.round(tall)}px tall and stuck to the top of a `
      + `${window.innerHeight}px screen, so its last links cannot be reached`;
  }
  return null;
}
"""

# Touch screens, where tap size matters: every phone and iPad size.
TOUCH = tuple(name for name in VIEWPORTS if name.startswith(("phone", "ipad")))


def _check(page, label: str, touch: bool) -> list[str]:
    problems = []
    result = page.evaluate(_OVERFLOW_JS)
    if result["scroll"] > result["width"] + 1:
        problems.append(
            f"{label}: page is {result['scroll']}px wide in a "
            f"{result['width']}px screen ({'; '.join(result['culprits'])})"
        )
    elif result["culprits"]:
        problems.append(
            f"{label}: cut off at the right edge of a {result['width']}px screen "
            f"({'; '.join(result['culprits'])})"
        )
    if touch:
        taps = page.evaluate(_TAP_JS)
        problems.extend(f"{label}: tap target {p}" for p in taps["small"])
        problems.extend(f"{label}: {p}" for p in taps["overlaps"])
    return problems


def _check_admin_menus(page, label: str, touch: bool) -> list[str]:
    """Open each admin menu in turn (behind the Menu button on a phone) and
    check the page with it open."""
    problems = []
    toggle = page.locator(".admin-nav-toggle")
    if toggle.is_visible():
        toggle.click()
        problems += _check(page, f"{label} [Menu open]", touch)
        # A header stuck to the top that is taller than the screen can never
        # show its last links, however far the page scrolls.
        stuck = page.evaluate(_STUCK_HEADER_JS)
        if stuck:
            problems.append(f"{label} [Menu open]: {stuck}")
    triggers = page.locator(".admin-nav-trigger")
    for i in range(triggers.count()):
        trigger = triggers.nth(i)
        trigger.click()
        problems += _check(page, f"{label} [{trigger.inner_text().strip()} menu open]", touch)
        page.keyboard.press("Escape")
    # Park the pointer away from the menus: otherwise it rests on the last
    # trigger, and a pointer-hover opens that menu on every later page.
    page.mouse.move(1, page.viewport_size["height"] - 1)
    return problems


@pytest.mark.parametrize("browser_name", BROWSERS)
def test_pages_fit_every_screen(browser_name, live_server, layout_data, client, login):
    city, event = layout_data["city"], layout_data["event"]
    public = ["/", f"/city/{city.slug}", f"/events/{event.id}", "/auth/login",
              "/privacy", "/terms", "/suggest", "/feedback", "/no-such-page"]
    member_pages = ["/", f"/city/{city.slug}", f"/events/{event.id}", "/account",
                    "/account/saved", "/account/inbox", "/account/alerts", "/suggest",
                    "/feedback"]
    admin_pages = ["/admin", "/admin/cities", f"/admin/cities/{city.id}",
                   "/admin/websites", "/admin/events", f"/admin/events/{event.id}",
                   "/admin/event-categories", "/admin/notifications",
                   "/admin/notifications?status=unread&severity=error&page=1",
                   "/admin/notifications?page=2", "/admin/scheduler",
                   "/admin/suggestions",
                   f"/admin/suggestions/{layout_data['suggestion'].id}"]
    visits = (
        [("guest", None, p) for p in public]
        + [("member", "member@example.com", p) for p in member_pages]
        + [("admin", "admin@example.com", p) for p in admin_pages]
    )
    cookies = {
        who: session_cookie(client, login, email)
        for who, email, _ in visits
        if email
    }

    shots = os.environ.get("LAYOUT_SCREENSHOT_DIR")
    shot_dir = Path(shots) / browser_name if shots else None
    if shot_dir:
        shot_dir.mkdir(parents=True, exist_ok=True)

    problems: list[str] = []
    with playwright_api.sync_playwright() as pw:
        browser = launch(pw, browser_name)
        try:
            for vp_name, (width, height) in VIEWPORTS.items():
                for who in ("guest", "member", "admin"):
                    context = browser.new_context(viewport={"width": width, "height": height})
                    if who in cookies:
                        cookie = cookies[who]
                        context.add_cookies([{**cookie, "url": live_server}])
                    page = context.new_page()
                    errors: list[str] = []
                    page.on("pageerror", lambda exc, errors=errors: errors.append(str(exc)))
                    touch = vp_name in TOUCH
                    for _, _, path in (v for v in visits if v[0] == who):
                        page.goto(live_server + path, wait_until="load")
                        label = f"{browser_name} {vp_name} {who} {path}"
                        problems += _check(page, label, touch)
                        if page.evaluate(_OPEN_PANELS_JS):
                            problems += _check(page, f"{label} [panels open]", touch)
                        if path == "/admin":
                            problems += _check_admin_menus(page, label, touch)
                        if shot_dir:
                            # Query strings become part of the name; "?" and "&" are not
                            # allowed in uploaded CI artifact file names.
                            slug = re.sub(r"[/?&=]", "_", path.strip("/")) or "home"
                            page.screenshot(
                                path=str(shot_dir / f"{vp_name}--{who}--{slug}.png"),
                                full_page=True,
                            )
                    problems.extend(
                        f"{browser_name} {vp_name} {who}: script error {e}" for e in errors
                    )
                    context.close()
        finally:
            browser.close()

    assert not problems, "Layout problems:\n" + "\n".join(problems)



@pytest.mark.parametrize("browser_name", BROWSERS)
def test_open_admin_menu_stays_reachable_on_a_small_phone(
    browser_name, live_server, layout_data, client, login
):
    """The expanded admin header is taller than a small phone screen, so it
    stops sticking while the phone menu is open; and the stuck-header check
    catches it if it does not: forcing it back to sticky is reported."""
    cookie = session_cookie(client, login, "admin@example.com")
    with playwright_api.sync_playwright() as pw:
        browser = launch(pw, browser_name)
        try:
            context = browser.new_context(viewport={"width": 320, "height": 640})
            context.add_cookies([{**cookie, "url": live_server}])
            page = context.new_page()
            page.goto(live_server + "/admin", wait_until="load")
            page.locator(".admin-nav-toggle").click()
            header = page.locator("header.admin-header")
            assert header.bounding_box()["height"] > 640
            assert page.evaluate(_STUCK_HEADER_JS) is None

            page.add_style_tag(content=".admin-header { position: sticky !important; }")
            reported = page.evaluate(_STUCK_HEADER_JS)
            assert reported and "cannot be reached" in reported
            context.close()
        finally:
            browser.close()


# Reports how the Suggestions table fits: whether the page itself scrolls
# sideways, and whether the table's own box (the .table-scroll wrapper, or the
# table itself on a phone) is narrower than the table and so scrolls inside.
_SUGGESTIONS_TABLE_JS = """
() => {
  const table = document.querySelector('.admin-body table');
  const wrapper = table.closest('.table-scroll');
  const scrolls = (el) => el && el.scrollWidth > el.clientWidth + 1
    && ['auto', 'scroll'].includes(getComputedStyle(el).overflowX);
  return {
    pageScrollsSideways: document.documentElement.scrollWidth > window.innerWidth + 1,
    tableScrollsInside: scrolls(wrapper) || scrolls(table),
    rows: table.querySelectorAll('tbody tr').length,
  };
}
"""

# True when `el` is on screen and is what a tap at its centre would hit.
_REACHABLE_JS = """
(el) => {
  const r = el.getBoundingClientRect();
  if (r.width === 0 || r.height === 0) return false;
  if (r.left < 0 || r.right > window.innerWidth + 1) return false;
  const x = r.left + r.width / 2, y = r.top + r.height / 2;
  const hit = document.elementFromPoint(x, y);
  return !!hit && (hit === el || el.contains(hit));
}
"""


@pytest.mark.parametrize("browser_name", BROWSERS)
@pytest.mark.parametrize(
    "screen", ["phone-320", "phone-390", "phone-landscape-844", "ipad-portrait-768"]
)
def test_suggestions_table_scrolls_inside_its_box(
    browser_name, screen, live_server, layout_data, client, login
):
    """With suggestions listed, the admin Suggestions page never scrolls
    sideways on a narrow screen, upright or turned sideways. On a phone each
    suggestion is a card; on a wider screen where the table is still wider than
    the screen it scrolls inside its own box. Every filter and every row's
    status menu, Save button and Notes link can still be reached."""
    width, height = VIEWPORTS[screen]
    cookie = session_cookie(client, login, "admin@example.com")
    with playwright_api.sync_playwright() as pw:
        browser = launch(pw, browser_name)
        try:
            context = browser.new_context(viewport={"width": width, "height": height})
            context.add_cookies([{**cookie, "url": live_server}])
            page = context.new_page()
            page.goto(live_server + "/admin/suggestions?status=all", wait_until="load")

            fit = page.evaluate(_SUGGESTIONS_TABLE_JS)
            assert fit["rows"] >= 2, "the layout data should list suggestions"
            assert not fit["pageScrollsSideways"], f"{screen}: the page scrolls sideways"
            if width <= 640:
                # On a phone each suggestion is its own card, so nothing
                # needs to scroll sideways, not even inside the table's box.
                assert not fit["tableScrollsInside"], f"{screen}: the cards scroll sideways"
            elif width <= 768:
                # Five columns cannot fit this narrow a screen, so the table
                # must be scrolling inside its box rather than being cut off.
                assert fit["tableScrollsInside"], f"{screen}: the table does not scroll"

            controls = page.locator(
                "form.filter-bar select, form.filter-bar button, "
                "form.suggestion-status-form select, form.suggestion-status-form button, "
                "form.suggestion-status-form a"
            )
            assert controls.count() >= 3 + 3 * fit["rows"]
            for i in range(controls.count()):
                control = controls.nth(i)
                control.scroll_into_view_if_needed()
                assert control.evaluate(_REACHABLE_JS), (
                    f"{screen}: cannot reach {control.evaluate('e => e.outerHTML')[:80]}"
                )
            context.close()
        finally:
            browser.close()


# How one admin list is laid out: whether its header row shows, how each row
# is displayed, whether any row pokes past the screen, and, for a stack-table,
# which labelled cells have lost their label.
_ADMIN_LIST_JS = """
() => {
  const table = document.querySelector('.admin-body table');
  const rows = [...table.querySelectorAll('tbody tr')];
  const head = table.querySelector('thead').getBoundingClientRect();
  const unlabelled = [];
  for (const td of table.querySelectorAll('td[data-label]')) {
    const before = getComputedStyle(td, '::before').content;
    if (!before || before === 'none' || before === 'normal' || before === '""') {
      unlabelled.push(td.dataset.label);
    }
  }
  return {
    stack: table.classList.contains('stack-table'),
    headShown: head.width > 1 && head.height > 1,
    rowDisplays: [...new Set(rows.map((r) => getComputedStyle(r).display))],
    rows: rows.length,
    widest: Math.max(...rows.map((r) => r.getBoundingClientRect().right)),
    screen: document.documentElement.clientWidth,
    pageScrollsSideways: document.documentElement.scrollWidth > window.innerWidth + 1,
    labelled: table.querySelectorAll('td[data-label]').length,
    unlabelled: unlabelled.slice(0, 4),
  };
}
"""

# Like _REACHABLE_JS, but measured on the first line box: a long link that
# wraps onto several lines has a bounding box whose centre can fall in the gap
# between its lines, while a tap on any of its words works.
_FIRST_LINE_REACHABLE_JS = """
(el) => {
  const r = el.getClientRects()[0];
  if (!r || r.width === 0 || r.height === 0) return false;
  if (r.left < 0 || r.right > window.innerWidth + 1) return false;
  const hit = document.elementFromPoint(r.left + Math.min(r.width / 2, 8), r.top + r.height / 2);
  return !!hit && (hit === el || el.contains(hit));
}
"""

# The four busiest admin lists and what a person must be able to tap on each.
_BUSY_ADMIN_LISTS = {
    "/admin/websites": "td.stack-title a",
    "/admin/events": "td.stack-title a",
    "/admin/suggestions?status=all": "td.stack-title a, form.suggestion-status-form select, "
    "form.suggestion-status-form button, form.suggestion-status-form a",
    "/admin/notifications": "td form button",
}


@pytest.mark.parametrize("browser_name", BROWSERS)
@pytest.mark.parametrize("screen", ["phone-320", "phone-390", "desktop-1440"])
def test_busy_admin_lists_are_cards_on_a_phone(
    browser_name, screen, live_server, layout_data, client, login
):
    """On a phone, Websites, Events, Suggestions and Notifications show each
    row as a stacked entry that fits the screen, with every value labelled and
    the row's links and buttons reachable. On a desktop they stay tables."""
    width, height = VIEWPORTS[screen]
    phone = width <= 640
    cookie = session_cookie(client, login, "admin@example.com")
    with playwright_api.sync_playwright() as pw:
        browser = launch(pw, browser_name)
        try:
            context = browser.new_context(viewport={"width": width, "height": height})
            context.add_cookies([{**cookie, "url": live_server}])
            page = context.new_page()
            for path, targets in _BUSY_ADMIN_LISTS.items():
                page.goto(live_server + path, wait_until="load")
                where = f"{browser_name} {screen} {path}"
                shape = page.evaluate(_ADMIN_LIST_JS)
                assert shape["rows"] >= 1, f"{where}: the layout data should list rows"
                if not phone:
                    assert shape["headShown"], f"{where}: the column headings are hidden"
                    assert shape["rowDisplays"] == ["table-row"], f"{where}: {shape}"
                    continue
                assert not shape["pageScrollsSideways"], f"{where}: the page scrolls sideways"
                assert not shape["headShown"], f"{where}: the column headings still show"
                assert "table-row" not in shape["rowDisplays"], f"{where}: rows are not stacked"
                assert shape["widest"] <= shape["screen"] + 1, (
                    f"{where}: a row reaches {shape['widest']}px on a {shape['screen']}px screen"
                )
                if path != "/admin/notifications":
                    assert shape["stack"] and shape["labelled"] >= shape["rows"], where
                    assert not shape["unlabelled"], f"{where}: no label on {shape['unlabelled']}"
                controls = page.locator(targets)
                assert controls.count() >= shape["rows"], where
                for i in range(controls.count()):
                    control = controls.nth(i)
                    control.scroll_into_view_if_needed()
                    assert control.evaluate(_FIRST_LINE_REACHABLE_JS), (
                        f"{where}: cannot reach {control.evaluate('e => e.outerHTML')[:80]}"
                    )
            context.close()
        finally:
            browser.close()
