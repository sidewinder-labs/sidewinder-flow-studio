import json, uuid, base64
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.config import settings
from app.models.connection import Connection


def _fernet() -> Fernet:
    key = settings.SECRET_KEY.encode()[:32].ljust(32, b"0")
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt(s: str) -> str:
    return _fernet().encrypt(s.encode()).decode()


BROKEN_URL_PREFIX = "sfs-broken://"


class CredentialError(ValueError):
    """A stored credential exists but cannot be used (wrong SECRET_KEY etc)."""


def decrypt(s: str) -> str:
    try:
        return _fernet().decrypt(s.encode()).decode()
    except InvalidToken:
        raise CredentialError(
            "its stored password can't be decrypted — SECRET_KEY has changed since "
            "it was saved. Edit the connection and re-enter the password, or restore "
            "the original SECRET_KEY in .env."
        ) from None


# ── Options (extra_params) with secret values encrypted at rest ──────────────
# Stored JSON keeps non-secret values as they are and wraps each secret value
# as {"$enc": "<fernet token>"}, with the same key as passwords.

_ENC = "$enc"


def _raw_extras(conn) -> dict:
    raw = getattr(conn, "extra_params", None)
    return json.loads(raw) if raw else {}


def read_extras(conn) -> dict:
    """The connection's options with secrets decrypted, for building engines.
    Raises CredentialError when a secret can't be decrypted."""
    out = {}
    for k, v in _raw_extras(conn).items():
        if isinstance(v, dict) and _ENC in v:
            try:
                v = _fernet().decrypt(v[_ENC].encode()).decode()
            except InvalidToken:
                raise CredentialError(
                    f"its stored option '{k}' can't be decrypted — SECRET_KEY has changed since "
                    "it was saved. Edit the connection and re-enter it, or restore the original "
                    "SECRET_KEY in .env.") from None
        out[k] = v
    return out


def _secret_key(key: str, dialect: str | None) -> bool:
    """Secret by name (secret_keys) or declared `secret` by a plugin connection type."""
    from app.engine.registry import secret_fields
    from app.services.secret_keys import is_secret
    return is_secret(key) or key in secret_fields(dialect)


def _sealed(v) -> bool:
    return isinstance(v, dict) and _ENC in v


def _seal(extras: dict, dialect: str | None = None) -> str | None:
    """Options dict → stored JSON, encrypting secret values not yet encrypted."""
    out = {}
    for k, v in extras.items():
        if v in (None, ""):
            continue
        if _secret_key(k, dialect) and not _sealed(v):
            v = {_ENC: encrypt(str(v))}
        out[k] = v
    return json.dumps(out, sort_keys=True) if out else None


def options(conn) -> dict:
    raw = getattr(conn, "options", None)
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def needs(conn) -> dict:
    """Credentials an imported connection still lacks: {"password": bool, "extras": [names]}."""
    n = options(conn).get("needs") or {}
    return {"password": bool(n.get("password")), "extras": list(n.get("extras") or [])}


def needs_credentials(conn) -> bool:
    n = needs(conn)
    return n["password"] or bool(n["extras"])


def public(conn) -> dict:
    """What the API returns: never a password or a secret option's value —
    only the names of the secret options that are set."""
    raw = _raw_extras(conn)
    hidden = {k for k, v in raw.items() if _sealed(v) or _secret_key(k, conn.dialect)}
    return {
        "id": conn.id, "name": conn.name, "dialect": conn.dialect,
        "host": conn.host, "port": conn.port, "database": conn.database, "username": conn.username,
        "extra_params": {k: v for k, v in raw.items() if k not in hidden} or None,
        "secret_extras": sorted(hidden),
        "has_password": bool(conn.password_enc),
        "browser": browser_settings(conn),
        "needs": needs(conn),
        "needs_credentials": needs_credentials(conn),
    }


BROWSER_DEFAULTS = {"show_partitions": False, "show_views": True, "show_system": False,
                    "include_schemas": [], "exclude_schemas": []}


def browser_settings(conn) -> dict:
    """Explore's table browser settings for this connection over the defaults."""
    b = options(conn).get("browser") or {}
    return {**BROWSER_DEFAULTS, **{k: v for k, v in b.items() if k in BROWSER_DEFAULTS}}


def _set_options(conn, **parts) -> None:
    o = options(conn)
    for k, v in parts.items():
        if v is None:
            o.pop(k, None)
        else:
            o[k] = v
    conn.options = json.dumps(o, sort_keys=True) if o else None


def encrypt_plaintext_extras(sync_conn) -> int:
    """One-time migration (run at startup, idempotent): encrypt secret option
    values stored before options were encrypted. Returns how many rows changed."""
    import sqlalchemy as sa
    from app.services.secret_keys import is_secret
    rows = sync_conn.execute(sa.text("SELECT id, extra_params FROM connections "
                                     "WHERE extra_params IS NOT NULL")).fetchall()
    changed = 0
    for cid, raw in rows:
        try:
            extras = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(extras, dict):
            continue
        if any(is_secret(k) and not (isinstance(v, dict) and _ENC in v) and v not in (None, "")
               for k, v in extras.items()):
            sync_conn.execute(sa.text("UPDATE connections SET extra_params = :e WHERE id = :i"),
                              {"e": _seal(extras), "i": cid})
            changed += 1
    return changed


def view(conn: Connection):
    """The connection as its type's builders see it: plain values, the password
    and secret options decrypted (CredentialError if they can't be)."""
    from app.connectors import ConnView
    return ConnView(host=conn.host, port=conn.port, database=conn.database, username=conn.username,
                    password=decrypt(conn.password_enc) if conn.password_enc else "",
                    extras=read_extras(conn))


def _db_type(conn: Connection):
    from app import connectors
    t = connectors.get(conn.dialect)
    if t is None:
        raise ValueError(connectors.missing_message(conn.name, conn.dialect))
    return t


def build_url(conn: Connection) -> str:
    """The SQLAlchemy URL, from the connection type's url builder (the field
    conventions per type are in app.connectors.builtin and the editor's hints).
    For a storage type, a display URL such as adls://account/container."""
    return _db_type(conn).url(view(conn))


def get_storage_options(conn: Connection) -> dict:
    """Credentials for fsspec / delta-rs, for a storage connection (ADLS)."""
    t = _db_type(conn)
    return t.storage_options(view(conn)) if t.storage_options else {}


def get_connect_args(conn: Connection) -> dict:
    """Options that don't belong in the URL (Trino: http_scheme, verify, auth)."""
    t = _db_type(conn)
    return t.connect_args(view(conn)) if t.connect_args else {}


def get_write_options(conn: Connection) -> dict:
    """What the type's fast_write loader needs beyond the URL (StarRocks' HTTP
    port for Stream Load), or for a storage type its account and container."""
    t = _db_type(conn)
    return t.write_options(view(conn)) if t.write_options else {}


async def list_connections(db: AsyncSession):
    r = await db.execute(select(Connection).order_by(Connection.name))
    return r.scalars().all()


async def get_connection(db: AsyncSession, conn_id: str):
    return await db.get(Connection, conn_id)


async def create_connection(db: AsyncSession, data: dict) -> Connection:
    conn = Connection(
        id=str(uuid.uuid4()),
        name=data["name"],
        dialect=data["dialect"],
        host=data.get("host"),
        port=data.get("port"),
        database=data.get("database"),
        username=data.get("username"),
        password_enc=encrypt(data["password"]) if data.get("password") else None,
        extra_params=_seal(data.get("extra_params") or {}, data["dialect"]),
    )
    if data.get("browser") or data.get("needs"):
        _set_options(conn, browser=data.get("browser") or None,
                     needs=data.get("needs") if (data.get("needs") or {}).get("password")
                     or (data.get("needs") or {}).get("extras") else None)
    db.add(conn)
    await db.commit()
    await db.refresh(conn)
    return conn


async def delete_connection(db: AsyncSession, conn_id: str) -> bool:
    r = await db.execute(delete(Connection).where(Connection.id == conn_id))
    await db.commit()
    return r.rowcount > 0


def merge_extras(conn, incoming: dict | None, clear: list[str]) -> str | None:
    """Options after an edit. The client never sees secret values, so a secret
    option it doesn't send is kept (like a blank password); one it sends with a
    value replaces the stored one; names in `clear` are removed. With incoming
    None, only `clear` applies."""
    current = _raw_extras(conn)
    if incoming is None:
        merged = dict(current)
    else:
        merged = {k: v for k, v in current.items() if _sealed(v) or _secret_key(k, conn.dialect)}
        merged.update({k: v for k, v in incoming.items() if v not in (None, "")})
    for k in clear:
        merged.pop(k, None)
    return _seal(merged, conn.dialect)


def _settle_needs(conn) -> None:
    """Clear what an imported connection lacked once it has been entered."""
    n = needs(conn)
    if not (n["password"] or n["extras"]):
        return
    have = _raw_extras(conn)
    left = {"password": n["password"] and not conn.password_enc,
            "extras": [k for k in n["extras"] if k not in have]}
    _set_options(conn, needs=left if (left["password"] or left["extras"]) else None)


async def update_connection(db: AsyncSession, conn_id: str, data: dict) -> Connection | None:
    conn = await db.get(Connection, conn_id)
    if not conn:
        return None
    if "name" in data:     conn.name = data["name"]
    if "dialect" in data:  conn.dialect = data["dialect"]
    if "host" in data:     conn.host = data.get("host")
    if "port" in data:     conn.port = data.get("port")
    if "database" in data: conn.database = data.get("database")
    if "username" in data: conn.username = data.get("username")
    # Only replace the password if a new non-empty one was supplied
    if data.get("password"):
        conn.password_enc = encrypt(data["password"])
    if "extra_params" in data or data.get("clear_secrets"):
        conn.extra_params = merge_extras(conn, data.get("extra_params", None), data.get("clear_secrets") or [])
    if "browser" in data:
        _set_options(conn, browser=data["browser"] or None)
    _settle_needs(conn)
    await db.commit()
    await db.refresh(conn)
    return conn


TEST_TIMEOUT_S = 20


async def test_connection(conn: Connection) -> dict:
    """Try the connection. The attempt runs in a worker thread with an overall
    time limit: drivers block while connecting, and a host that silently drops
    packets (a firewall) would otherwise hold the whole backend until the
    network gives up."""
    import asyncio

    from fastapi.concurrency import run_in_threadpool

    if needs_credentials(conn):
        return {"ok": False, "error": connection_maps([conn])["broken"][conn.name]}
    from app.engine.registry import connection_type
    ctype = connection_type(conn.dialect)
    # Everything read from the ORM object is read here, in the request: the
    # worker thread only gets plain values.
    if ctype is not None:
        if ctype["test"] is None:
            return {"ok": False, "error": f"{ctype['label']} connections have no test."}
        work = lambda f=_fields(conn, ctype): _plugin_test(ctype, f)        # noqa: E731
    else:
        from app import connectors
        dtype = connectors.get(conn.dialect)
        if dtype is None:
            return {"ok": False, "error": connectors.missing_message(conn.name, conn.dialect)}
        ok, why = dtype.available()
        if not ok:
            return {"ok": False, "error": connectors.missing_message(conn.name, conn.dialect)}
        try:
            v = view(conn)
            if dtype.test is not None:
                work = lambda: dtype.test(v)                                 # noqa: E731
            else:
                url, ca = dtype.url(v), (dtype.connect_args(v) if dtype.connect_args else {})
                work = lambda: _sql_test(url, ca)                            # noqa: E731
        except CredentialError as exc:
            # Report the real cause instead of a 500 from the Test button
            return {"ok": False, "error": f"Connection '{conn.name}': {exc}"}
    try:
        return await asyncio.wait_for(run_in_threadpool(work), TEST_TIMEOUT_S)
    except asyncio.TimeoutError:
        where = f"{conn.host}:{conn.port}" if conn.host else conn.name
        hint = (" SFS runs in Docker here: a firewall on this machine can block its traffic to "
                "host.docker.internal." if (conn.host or "") == "host.docker.internal" else "")
        return {"ok": False, "error": f"No answer from {where} within {TEST_TIMEOUT_S} s. Check that the "
                                      f"database is running and that SFS can reach it.{hint}"}


def _plugin_test(ctype: dict, fields: dict) -> dict:
    try:
        ok, message = ctype["test"](fields)
    except Exception as exc:                           # a plugin's test must not 500 the button
        ok, message = False, f"{type(exc).__name__}: {exc}"
    return {"ok": bool(ok), "error": None if ok else str(message), "message": str(message or "")}



def _sql_test(url, ca: dict) -> dict:
    import sqlalchemy as sa
    try:
        # Some dialects reject connect_timeout — retry without it.
        # Merge dialect-specific connect_args (e.g. Trino auth/verify/scheme).
        try:
            eng = sa.create_engine(url, connect_args={**ca, "connect_timeout": 5})
            with eng.connect() as c:
                c.execute(sa.text("SELECT 1"))
        except TypeError:
            eng = sa.create_engine(url, connect_args=ca)
            with eng.connect() as c:
                c.execute(sa.text("SELECT 1"))
        eng.dispose()
        return {"ok": True, "error": None}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ── Plugin connection types at run time ──────────────────────────────────────

def _fields(conn, ctype: dict) -> dict:
    """A plugin connection's field values, secrets decrypted and defaults applied."""
    values = read_extras(conn)
    out = {}
    for f in ctype["fields"]:
        v = values.get(f["key"], f.get("default"))
        if f.get("type") == "number" and v not in (None, ""):
            try:
                v = float(v); v = int(v) if v == int(v) else v
            except (TypeError, ValueError):
                pass
        if f.get("type") == "boolean" and isinstance(v, str):
            v = v.strip().lower() in ("1", "true", "yes", "on")
        out[f["key"]] = v
    return out


_sync_engines: dict = {}


def _metadata_engine():
    import sqlalchemy as sa
    url = settings.METADATA_DB_URL.replace("sqlite+aiosqlite", "sqlite")
    if url not in _sync_engines:
        _sync_engines[url] = sa.create_engine(url)
    return _sync_engines[url]


def connection_names() -> set[str]:
    from sqlalchemy import select as _select
    from sqlalchemy.orm import Session
    with Session(_metadata_engine()) as s:
        return set(s.execute(_select(Connection.name)).scalars())


def limit_maps(maps: dict) -> dict:
    """The connections a run may use: one its person may not stays in the maps
    as unusable, so only a node that asks for it fails, saying why."""
    from app.auth.access import access, refusal
    a = access()
    if not a.limited:
        return maps
    out = {k: dict(v) if isinstance(v, dict) else v for k, v in maps.items()}
    for name in out["dialects"]:
        if not a.can("connections.use", connection=name):
            why = refusal("connections.use", connection=name)
            out["urls"][name] = BROKEN_URL_PREFIX + why
            out["broken"][name] = why
            for m in ("storage", "cargs", "write_opts"):
                out[m].pop(name, None)
    return out


def plugin_connection(name: str, dialect: str | None = None) -> dict:
    """{"name", "dialect", **fields} of one connection, for plugin engines at run
    time (RegistryAPI.get_connection). Read when a node asks, so a broken
    connection only fails the nodes that use it."""
    from sqlalchemy import select as _select
    from sqlalchemy.orm import Session
    from app.engine.registry import connection_type
    if not name:
        raise ValueError("No connection chosen: pick one in the node's Connection field.")
    from app.auth.access import access, refusal
    if not access().can("connections.use", connection=name):
        raise ValueError(refusal("connections.use", connection=name))
    with Session(_metadata_engine()) as s:
        conn = s.execute(_select(Connection).where(Connection.name == name)).scalar_one_or_none()
        if conn is None:
            raise ValueError(f"Connection '{name}' not found. Add it in Meta → Connections.")
        if dialect and conn.dialect != dialect:
            want = (connection_type(dialect) or {}).get("label", dialect)
            raise ValueError(f"Connection '{name}' is a {conn.dialect} connection; this node needs {want}.")
        if needs_credentials(conn):
            raise ValueError(connection_maps([conn])["broken"][name])
        ctype = connection_type(conn.dialect)
        try:
            fields = _fields(conn, ctype) if ctype else {
                **read_extras(conn), "host": conn.host, "port": conn.port, "database": conn.database,
                "username": conn.username, "password": decrypt(conn.password_enc) if conn.password_enc else None}
        except CredentialError as exc:
            raise ValueError(f"Connection '{name}' is unusable: {exc}") from None
        return {"name": conn.name, "dialect": conn.dialect, **fields}


def connection_maps(conns) -> dict:
    """Build every per-connection map a run needs, isolating failures.

    A connection whose credentials can't be used (most often: SECRET_KEY changed
    since it was saved) must not break flows that never touch it. Such a
    connection gets a sentinel URL carrying the reason; the error is raised only
    if a node actually asks for it.
    """
    urls: dict[str, str] = {}
    dialects: dict[str, str] = {}
    cargs: dict[str, dict] = {}
    storage: dict[str, dict] = {}
    write_opts: dict[str, dict] = {}
    broken: dict[str, str] = {}
    from app import connectors
    from app.engine.registry import connection_type
    for c in conns:
        dialects[c.name] = c.dialect
        ctype = connection_type(c.dialect)
        if ctype is not None and not needs_credentials(c):
            # Not a database: get_engine() on it explains instead of failing obscurely
            urls[c.name] = (BROKEN_URL_PREFIX + f"Connection '{c.name}' is a {ctype['label']} connection, "
                            "not a SQL database. Use it in the nodes made for it.")
            continue
        if needs_credentials(c):
            n = needs(c)
            what = " and ".join(filter(None, ["its password" if n["password"] else "",
                                              ", ".join(n["extras"]) if n["extras"] else ""]))
            reason = (f"Connection '{c.name}' was imported without {what}. "
                      "Edit it in Meta → Connections and enter the credentials.")
            urls[c.name] = BROKEN_URL_PREFIX + reason
            broken[c.name] = reason
            continue
        dtype = connectors.get(c.dialect)
        if dtype is None or not dtype.available()[0]:
            # A type this SFS doesn't have (a connector not installed): the
            # connection is kept, and only a node that uses it fails, saying why.
            reason = connectors.missing_message(c.name, c.dialect)
            urls[c.name] = BROKEN_URL_PREFIX + reason
            broken[c.name] = reason
            continue
        try:
            v = view(c)
            urls[c.name] = dtype.url(v) if dtype.url else f"{c.dialect}://{c.host or ''}"
        except Exception as exc:
            reason = f"Connection '{c.name}' is unusable: {exc}"
            urls[c.name] = BROKEN_URL_PREFIX + reason
            broken[c.name] = reason
            continue
        try:
            cargs[c.name] = dtype.connect_args(v) if dtype.connect_args else {}
        except Exception:
            cargs[c.name] = {}
        try:
            if dtype.write_options:
                write_opts[c.name] = dtype.write_options(v)
        except Exception:
            write_opts[c.name] = {}
        if dtype.kind == "storage":
            try:
                storage[c.name] = dtype.storage_options(v)
            except Exception as exc:
                broken[c.name] = f"Connection '{c.name}' is unusable: {exc}"
    return {"urls": urls, "dialects": dialects, "cargs": cargs,
            "storage": storage, "write_opts": write_opts, "broken": broken}
