"""slobindex — offline Wikipedia search over aard2 .slob blobs.

Layers
  core    search / read / hints / langs over a built SQLite index (this package)
  build   slob -> index/<lang>.db, links/<lang>.db, index/vec
  server  warm worker: one JSON request per line (used by the pi extension)

Nothing here depends on pi; the extension is a client.
"""

__version__ = "0.1.0"
