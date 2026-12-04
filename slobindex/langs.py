"""Which languages are indexed — the one fact a model cannot know."""
import sqlite3

from .core import dbs


def langs():
    """Which languages are searchable — the one fact a model cannot know.

    Counts come from the `meta` table (`complete:<vol>`), which the build wrote per volume:
    `SELECT count(*) FROM refs` would scan 5.6 GB (de) / 9.3 GB (en) on every call for a
    number nobody needs live.
    """
    out: dict[str, dict] = {}
    for db, lg in dbs():
        vols, n = [], 0
        try:
            con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
            meta = dict(con.execute("SELECT name, value FROM meta").fetchall())
            con.close()
        except sqlite3.Error:
            meta = {}
        for name, value in meta.items():
            if name.startswith("lang:"):
                vols.append(name[5:])
            elif name.startswith("complete:"):
                try:
                    n += int(value)
                except ValueError:
                    pass
        out.setdefault(lg, {"articles": 0, "volumes": []})
        out[lg]["articles"] += n
        out[lg]["volumes"] += sorted(vols)
    return {"languages": sorted(out), "per_language": out}
