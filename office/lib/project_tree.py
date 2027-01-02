"""Which projects a project is under, and which are under it: the one field `parent_ref`, read both ways."""
import json


def above(conn, ref):
    """The projects this one is under, nearest first."""
    out = []
    while (row := conn.execute("SELECT parent_ref FROM projects WHERE project_ref=?", (ref,)).fetchone()) and row[0] and row[0] not in out:
        ref = row[0]
        out.append(ref)
    return out


def under(conn, refs):
    """These projects and every project under them."""
    return {ref for (ref,) in conn.execute(
        "WITH RECURSIVE under(ref) AS (SELECT value FROM json_each(?) UNION"
        " SELECT project_ref FROM projects JOIN under ON parent_ref=ref) SELECT ref FROM under", (json.dumps(sorted(refs)),))} if refs else set()
