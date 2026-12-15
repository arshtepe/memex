"""Replication between servers, independent of what is being replicated.

  engine     the operation log, hybrid clock and merge. Records are flat dicts of fields; how each field merges comes
             from the Rules the application passes to engine.configure().
  transport  identity keys, the pairing code, signed requests and certificate-pinned HTTPS to peers.
  worker     trades operations with every paired peer in the background.
  routes     the /sync/* HTTP routes.

Nothing in this package knows about memories, mem0 or Qdrant. The application supplies three things: the Rules,
a materialize(record_id, fields | None) function that writes a merged record into its store, and calls to
engine.record_put / record_update / record_delete for its own writes. For the memory store that is memory_sync.py.
"""
