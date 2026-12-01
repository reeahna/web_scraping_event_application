import re

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.search import LIKE_ESCAPE, contains_pattern
from app.models.city import City
from app.models.city_university import CityUniversity
from app.schemas.city import CityCreate, CityUpdate


def _set_universities(city: City, names: list[str]) -> None:
    """Replace a town's schools with `names`, keeping rows that already match.

    Reusing the existing row for an unchanged name keeps its id stable, so a
    plain edit elsewhere on the form does not churn these rows.
    """
    wanted = []
    for name in names:
        cleaned = name.strip()
        if cleaned and cleaned not in wanted:
            wanted.append(cleaned)

    existing = {u.name: u for u in city.universities}
    city.universities = [
        existing.get(name) or CityUniversity(name=name) for name in wanted
    ]


def create_city(db: Session, data: CityCreate) -> City:
    values = data.model_dump()
    universities = values.pop("universities", [])
    city = City(**values)
    _set_universities(city, universities)
    db.add(city)
    db.commit()
    db.refresh(city)
    return city


def update_city(db: Session, city: City, data: CityUpdate) -> City:
    values = data.model_dump()
    universities = values.pop("universities", [])
    for field, value in values.items():
        setattr(city, field, value)
    _set_universities(city, universities)
    db.commit()
    db.refresh(city)
    return city


def get_city(db: Session, city_id: int) -> City | None:
    return db.get(City, city_id)


def get_city_by_slug(db: Session, slug: str) -> City | None:
    return db.query(City).filter(City.slug == slug).first()


def get_city_by_slug_ignoring_case(db: Session, slug: str) -> City | None:
    """The town whose slug matches `slug` apart from letter case, so a link
    typed as /city/BLOOMINGTON can be redirected to its canonical URL."""
    return (
        db.query(City)
        .filter(func.lower(City.slug) == slug.lower())
        .order_by(City.id)
        .first()
    )


def active_cities_named_by_short_slug(db: Session, slug: str) -> list[City]:
    """Active towns whose slug is `slug` plus a two-letter state, so a link
    typed as /city/bloomington can find /city/bloomington-in. Two towns of one
    name in different states (Bloomington IN and IL) both come back, and the
    caller must not guess between them."""
    short = slug.strip().lower()
    # Letters, digits and hyphens only, which also keeps LIKE's % and _ out.
    if not re.fullmatch(r"[a-z0-9-]{1,200}", short):
        return []
    candidates = (
        db.query(City)
        .filter(City.is_active.is_(True), func.lower(City.slug).like(f"{short}-__"))
        .order_by(City.id)
        .all()
    )
    return [c for c in candidates if re.fullmatch(r"[a-z]{2}", c.slug.lower()[len(short) + 1:])]


def get_city_by_name(db: Session, name: str) -> City | None:
    """Case-insensitive lookup, so "Ithaca" and "ithaca" count as one town."""
    return db.query(City).filter(func.lower(City.name) == name.strip().lower()).first()


def list_cities(db: Session, *, active_only: bool = True) -> list[City]:
    query = db.query(City)
    if active_only:
        query = query.filter(City.is_active.is_(True))
    return query.order_by(City.name).all()


def search_public_cities(db: Session, *, query: str | None = None) -> list[City]:
    """Active cities matching a free-text query, for the public city chooser.

    Matches the town, the school and the state, because a visitor is as likely
    to think "Lehigh" or "Indiana" as "Bethlehem" or "Bloomington".
    """
    statement = db.query(City).filter(City.is_active.is_(True))
    term = (query or "").strip()
    if term:
        like = contains_pattern(term)
        # A correlated EXISTS rather than a join, so a town with two schools
        # matching the term still comes back once.
        matches_school = (
            select(CityUniversity.id)
            .where(
                CityUniversity.city_id == City.id,
                CityUniversity.name.ilike(like, escape=LIKE_ESCAPE),
            )
            .exists()
        )
        statement = statement.filter(
            or_(
                City.name.ilike(like, escape=LIKE_ESCAPE),
                City.state_or_region.ilike(like, escape=LIKE_ESCAPE),
                matches_school,
            )
        )
    return statement.order_by(City.name).all()


def search_cities(
    db: Session,
    *,
    query: str | None = None,
    status: str = "all",
    page: int = 1,
    per_page: int = 20,
) -> tuple[list[City], int]:
    """Search/filter/paginate cities for the admin list page."""
    q = db.query(City)
    if query:
        like = contains_pattern(query)
        q = q.filter(
            or_(
                City.name.ilike(like, escape=LIKE_ESCAPE),
                City.slug.ilike(like, escape=LIKE_ESCAPE),
            )
        )
    if status == "active":
        q = q.filter(City.is_active.is_(True))
    elif status == "inactive":
        q = q.filter(City.is_active.is_(False))

    total = q.count()
    page = max(page, 1)
    items = q.order_by(City.name).offset((page - 1) * per_page).limit(per_page).all()
    return items, total


def count_cities(db: Session, *, active: bool | None = None) -> int:
    q = db.query(City)
    if active is not None:
        q = q.filter(City.is_active.is_(active))
    return q.count()
