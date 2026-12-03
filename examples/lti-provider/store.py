"""
Database for the LTI tool: SQLite by default, PostgreSQL in production.

    DATABASE_URL=sqlite:///lti_data.db                          (default)
    DATABASE_URL=postgresql+psycopg://user:pass@host/dbname

Tables
    platforms  one row per connected LMS (issuer + client_id); this is the tenant
    launches   one row per LTI launch: who, which activity, where to send the grade
    scores     every score a student got, and whether the LMS accepted it
    contents   which platform owns which H5P content (tenant isolation)

Organisations: a platform may belong to an organisation of the H5P server (platforms.org). Content of that
organisation (contents.org) is then shared by all its platforms: each of them sees and edits it. Without an
organisation a platform sees only the content it owns.
    cache      short-lived pylti1p3 data (OIDC state, nonces, launch data)
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import (
    Column, DateTime, Float, ForeignKey, Integer, MetaData, String, Table, Text, UniqueConstraint,
    create_engine, delete, func, inspect, insert, or_, select, text, update,
)

DATABASE_URL = os.environ.get('DATABASE_URL', 'sqlite:///' + os.path.join(os.path.dirname(__file__), 'lti_data.db'))

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
metadata = MetaData()

platforms = Table(
    'platforms', metadata,
    Column('id', Integer, primary_key=True),
    Column('issuer', String(255), nullable=False),
    Column('client_id', String(255), nullable=False),
    Column('name', String(255)),
    Column('auth_login_url', Text, nullable=False),
    Column('auth_token_url', Text, nullable=False),
    Column('auth_audience', Text),
    Column('key_set_url', Text, nullable=False),
    Column('deployment_ids', Text, nullable=False, default='[]'),   # JSON list
    Column('org', String(64)),           # organisation on the H5P server whose content this platform shares
    Column('created_at', DateTime, server_default=func.now()),
    UniqueConstraint('issuer', 'client_id'),
)

launches = Table(
    'launches', metadata,
    Column('launch_id', String(128), primary_key=True),
    Column('platform_id', Integer, ForeignKey('platforms.id'), nullable=False),
    Column('deployment_id', String(255)),
    Column('user_id', String(255), nullable=False),
    Column('resource_link_id', String(255)),
    Column('h5p_content_id', String(64)),
    Column('is_instructor', Integer, nullable=False, default=0),
    Column('ags_claim', Text),            # JSON: scope, lineitems, lineitem
    Column('created_at', DateTime, server_default=func.now()),
)

scores = Table(
    'scores', metadata,
    Column('id', Integer, primary_key=True),
    Column('launch_id', String(128), ForeignKey('launches.launch_id'), nullable=False),
    Column('score', Float, nullable=False),
    Column('max_score', Float, nullable=False),
    Column('sent_to_lms', Integer, nullable=False, default=0),
    Column('error', Text),
    Column('created_at', DateTime, server_default=func.now()),
)

contents = Table(
    'contents', metadata,
    Column('content_id', String(64), primary_key=True),
    Column('platform_id', Integer, ForeignKey('platforms.id'), nullable=False),
    Column('title', Text),
    Column('created_by', String(255)),
    Column('created_at', DateTime, server_default=func.now()),
    Column('org', String(64)),           # organisation on the H5P server; its platforms all share this content
)

# Which content an activity shows, for LMSes without Deep Linking: a teacher opens the activity and picks
# the content in the tool. The key is the activity's resource link, unique within an LMS deployment.
activity_contents = Table(
    'activity_contents', metadata,
    Column('platform_id', Integer, ForeignKey('platforms.id'), primary_key=True),
    Column('deployment_id', String(255), primary_key=True),
    Column('resource_link_id', String(255), primary_key=True),
    Column('content_id', String(64), nullable=False),
    Column('set_by', String(255)),
    Column('set_at', DateTime, server_default=func.now()),
)

cache = Table(
    'cache', metadata,
    Column('key', String(255), primary_key=True),
    Column('value', Text, nullable=False),
    Column('expires_at', Integer, nullable=False),
)


def init_db():
    metadata.create_all(engine)
    # Columns added after the first release: create_all makes new tables only
    with engine.begin() as conn:
        for table in (platforms, contents):
            have = {c['name'] for c in inspect(conn).get_columns(table.name)}
            if 'org' not in have:
                conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN org VARCHAR(64)'))


def _row(result):
    row = result.mappings().first()
    return dict(row) if row else None


# --- Platforms ------------------------------------------------------------------

def find_platform(issuer, client_id=None):
    query = select(platforms).where(platforms.c.issuer == issuer)
    if client_id:
        query = query.where(platforms.c.client_id == client_id)
    with engine.connect() as conn:
        rows = conn.execute(query).mappings().all()
    # Without client_id the issuer must be unambiguous
    return dict(rows[0]) if len(rows) == 1 else None


def get_platform(platform_id):
    with engine.connect() as conn:
        return _row(conn.execute(select(platforms).where(platforms.c.id == platform_id)))


def set_platform_org(platform_id, org):
    with engine.begin() as conn:
        conn.execute(update(platforms).where(platforms.c.id == platform_id).values(org=org or None))


def list_platforms():
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(select(platforms).order_by(platforms.c.id)).mappings()]


def save_platform(issuer, client_id, auth_login_url, auth_token_url, key_set_url,
                  deployment_ids, name=None, auth_audience=None):
    """Add a platform, or update the one with this issuer and client_id. Returns its id."""
    values = dict(name=name, auth_login_url=auth_login_url, auth_token_url=auth_token_url,
                  key_set_url=key_set_url, auth_audience=auth_audience)
    with engine.begin() as conn:
        existing = _row(conn.execute(select(platforms).where(
            platforms.c.issuer == issuer, platforms.c.client_id == client_id)))
        if existing:
            known = json.loads(existing['deployment_ids'])
            values['deployment_ids'] = json.dumps(known + [d for d in deployment_ids if d not in known])
            conn.execute(update(platforms).where(platforms.c.id == existing['id']).values(**values))
            return existing['id']
        values['deployment_ids'] = json.dumps(list(deployment_ids))
        return conn.execute(insert(platforms).values(issuer=issuer, client_id=client_id, **values)).inserted_primary_key[0]


# --- Launches and grades --------------------------------------------------------

def save_launch(**values):
    with engine.begin() as conn:
        conn.execute(delete(launches).where(launches.c.launch_id == values['launch_id']))
        conn.execute(insert(launches).values(**values))


def get_launch(launch_id):
    with engine.connect() as conn:
        return _row(conn.execute(select(launches).where(launches.c.launch_id == launch_id)))


def add_grade(launch_id, score, max_score):
    with engine.begin() as conn:
        return conn.execute(insert(scores).values(
            launch_id=launch_id, score=score, max_score=max_score)).inserted_primary_key[0]


def mark_grade(grade_id, sent, error=None):
    with engine.begin() as conn:
        conn.execute(update(scores).where(scores.c.id == grade_id).values(sent_to_lms=int(sent), error=error))


def unsent_grades():
    """Grades the LMS has not accepted yet, with their launch, oldest first."""
    query = (select(scores.c.id, scores.c.score, scores.c.max_score, launches)
             .join(launches, scores.c.launch_id == launches.c.launch_id)
             .where(scores.c.sent_to_lms == 0).order_by(scores.c.id))
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(query).mappings()]


def purge_older_than(days):
    """Delete launches older than `days` days, with their scores. Returns (launches, scores) deleted."""
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    old = select(launches.c.launch_id).where(launches.c.created_at < cutoff)
    with engine.begin() as conn:
        scores_deleted = conn.execute(delete(scores).where(scores.c.launch_id.in_(old))).rowcount
        launches_deleted = conn.execute(delete(launches).where(launches.c.created_at < cutoff)).rowcount
    return launches_deleted, scores_deleted


# --- Content ownership ----------------------------------------------------------

def _platform_org(conn, platform_id):
    row = _row(conn.execute(select(platforms.c.org).where(platforms.c.id == platform_id)))
    return row['org'] if row else None


def _shared(row, platform_id, platform_org):
    """Whether a platform may use and edit a content row: it owns it, or both belong to the same organisation."""
    return row['platform_id'] == platform_id or bool(platform_org and row['org'] == platform_org)


def claim_content(content_id, platform_id, title, created_by, created_at=None):
    """Record that a platform owns content. Content of another platform is refused, unless both belong to
    the same organisation (then only the title is updated; the first owner stays). New content gets the
    platform's organisation.
    created_at: when the content was made on the H5P server (naive UTC), for content made before it was
    assigned; without it a new row gets the current time."""
    dated = {'created_at': created_at} if created_at else {}
    with engine.begin() as conn:
        org = _platform_org(conn, platform_id)
        owner = _row(conn.execute(select(contents).where(contents.c.content_id == content_id)))
        if owner and not _shared(owner, platform_id, org):
            return False
        if owner:
            conn.execute(update(contents).where(contents.c.content_id == content_id).values(title=title, **dated))
        else:
            conn.execute(insert(contents).values(
                content_id=content_id, platform_id=platform_id, title=title, created_by=created_by, org=org, **dated))
        return True


def add_org_contents(org, platform_id, items):
    """Record the content an organisation has on the H5P server, so its platforms share it.
    items: dicts with id, title and created_at (naive UTC or None). Content not known yet gets platform_id as
    its owner; known content without an organisation gets this one. Returns how many rows were added or changed."""
    changed = 0
    with engine.begin() as conn:
        for item in items:
            row = _row(conn.execute(select(contents).where(contents.c.content_id == str(item['id']))))
            if not row:
                dated = {'created_at': item['created_at']} if item.get('created_at') else {}
                conn.execute(insert(contents).values(content_id=str(item['id']), platform_id=platform_id,
                                                     title=item.get('title'), created_by='admin', org=org, **dated))
                changed += 1
            elif row['org'] is None:
                conn.execute(update(contents).where(contents.c.content_id == row['content_id']).values(org=org))
                changed += 1
    return changed


def platform_contents(platform_id):
    """The content a platform may use: its own, and that of its organisation."""
    with engine.connect() as conn:
        org = _platform_org(conn, platform_id)
        mine = contents.c.platform_id == platform_id
        query = select(contents).where(or_(mine, contents.c.org == org) if org else mine) \
            .order_by(contents.c.created_at.desc())
        return [dict(r) for r in conn.execute(query).mappings()]


def content_owner(content_id):
    with engine.connect() as conn:
        row = _row(conn.execute(select(contents.c.platform_id).where(contents.c.content_id == content_id)))
    return row['platform_id'] if row else None


def may_edit(content_id, platform_id):
    """Whether a platform's teachers may use and edit this content: their platform owns it, or it belongs to
    the platform's organisation."""
    with engine.connect() as conn:
        row = _row(conn.execute(select(contents).where(contents.c.content_id == content_id)))
        return bool(row) and _shared(row, platform_id, _platform_org(conn, platform_id))


# --- Content of an activity (without Deep Linking) ---------------------------------

def activity_content(platform_id, deployment_id, resource_link_id):
    """The content a teacher chose for this activity in the tool, or None."""
    t = activity_contents
    query = select(t.c.content_id).where((t.c.platform_id == platform_id) & (t.c.deployment_id == (deployment_id or ''))
                                         & (t.c.resource_link_id == resource_link_id))
    with engine.connect() as conn:
        row = _row(conn.execute(query))
    return row['content_id'] if row else None


def set_activity_content(platform_id, deployment_id, resource_link_id, content_id, set_by):
    t = activity_contents
    key = (t.c.platform_id == platform_id) & (t.c.deployment_id == (deployment_id or '')) \
        & (t.c.resource_link_id == resource_link_id)
    with engine.begin() as conn:
        conn.execute(delete(t).where(key))
        conn.execute(insert(t).values(platform_id=platform_id, deployment_id=deployment_id or '',
                                      resource_link_id=resource_link_id, content_id=content_id, set_by=set_by))


def set_launch_content(launch_id, content_id):
    with engine.begin() as conn:
        conn.execute(update(launches).where(launches.c.launch_id == launch_id).values(h5p_content_id=content_id))


# --- Cache for pylti1p3 ---------------------------------------------------------

class DbCache:
    """The get/set/delete cache that pylti1p3's CacheDataStorage expects, kept in the database."""
    DEFAULT_SECONDS = 7200

    def get(self, key):
        with engine.connect() as conn:
            row = _row(conn.execute(select(cache).where(cache.c.key == key, cache.c.expires_at > int(time.time()))))
        return json.loads(row['value']) if row else None

    def set(self, key, value, exp=None):
        now = int(time.time())
        with engine.begin() as conn:
            conn.execute(delete(cache).where((cache.c.key == key) | (cache.c.expires_at < now)))
            conn.execute(insert(cache).values(key=key, value=json.dumps(value),
                                              expires_at=now + (exp or self.DEFAULT_SECONDS)))

    def delete(self, key):
        with engine.begin() as conn:
            conn.execute(delete(cache).where(cache.c.key == key))
