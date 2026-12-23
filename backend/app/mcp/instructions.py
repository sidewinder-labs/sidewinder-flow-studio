"""What an agent is told about SFS when it connects (server.py, bridge.py)."""

NAME = "Sidewinder Flow Studio"

INSTRUCTIONS = """\
Sidewinder Flow Studio (SFS) runs data flows: a canvas of nodes (cells of Python or SQL) joined by edges \
that carry tables. A person may have the same flow open and sees every change you make as you make it; they \
can edit at the same time.

How cells work
- Exactly one table leaves a cell. In a python cell it is the pandas DataFrame named `df`: reassign it \
(`df = df[df.x > 0]`); other variables are discarded. In a sql cell it is the query's result.
- Inputs: the first connected node is `df`, the next `df2`, then `df3`. get_flow and connect tell you which \
node is which.
- sql cells run DuckDB over the inputs as tables df, df2…, and can read files themselves: \
`SELECT * FROM read_csv_auto('/data/x.csv')`.
- python cells have pd and helpers without importing: fast_read("connection", table=… | sql=…) reads a \
database, fast_write(df, "connection", "table", mode="append"|"replace") loads one. Call list_connectors for the \
connection names; never guess them.
- Paths are on the machine where SFS runs (in Docker, inside its container).

How to work
1. list_flows, or create_flow. Then add_node, connect, and run_node + preview_output to check each step.
2. edit_cell needs the node's version from get_flow or your last call on it. If it answers "stale", someone \
changed the node: read it again and redo your edit on the current code. If it answers "locked", a person is \
editing it: work on something else, or wait.
3. run_flow, and any run that writes outside SFS (a database, a file, a report), needs confirm=true. Ask the \
person first, saying what will be written where; only then pass it.
4. Your changes are unsaved work in SFS until the person presses Save, which is also what puts them on a \
schedule. Tell them when it's ready.
"""
