"""
Semantic layer: one vector per message, and search over it.

message_embeddings is the corpus and, via its status/attempts/lease
columns, its own work queue (queue/work_queue.py). embeddings/worker.py's
register_embeddings() registers that queue.

Nothing is imported here: a search process uses `vectors` alone, and the
providers' libraries would cost it seconds of a CPU before it answers.
"""
