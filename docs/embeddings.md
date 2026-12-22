# Switching the embedding model

The default is `nomic-embed-text` on Ollama 0.33.3. One machine can move to EmbeddingGemma 2 without the others:
sync sends memory text, never vectors, and each server embeds what it receives with its own model.

Do not expect better recall from it. On the 130 cases its format was tuned on it found 47% of the helpful memories in
the top 8 for a situation query (`lessons_recall`) against nomic's 34.5%, but on 1,237 later cases it had never seen
the two tie: 28.2% against 27.3% (difference +0.9, CI -1.4..3.2). Raw prompts gain a little in the top 3 (7.7% against
5.9%, CI of the difference 0.3..3.4). It is not worse, so a machine already on it can stay. See `embedfmt.py`.

## Steps

1. Ollama new enough for the model, still serving nomic. Add `OLLAMA_TAG=0.40.22` (tested; the model needs 0.40.4 or newer) to `.env`, then:

       docker compose up -d ollama
       docker compose exec ollama ollama pull embeddinggemma-2:270m

2. Copy the store into a new collection (the old one is not touched):

       docker exec -i "$(docker compose ps -q lessons)" python - --target lessons_eg2 \
         --model embeddinggemma-2:270m < tools/reembed.py

3. Switch: add `EMBED_MODEL=embeddinggemma-2:270m` and `LESSONS_COLLECTION=lessons_eg2` to `.env`, then
   `docker compose up -d ollama lessons`.

4. Copy what was written during the switch: run step 2 again with `--catch-up`.

The server picks its score thresholds by model (`server.py`, `if FRAMED:`), so nothing else needs setting.

## Rolling back

Remove `EMBED_MODEL` and `LESSONS_COLLECTION` from `.env` and `docker compose up -d ollama lessons`. Memories
written while on the new model are only in the new collection: copy them back by running `tools/reembed.py` with
`--source lessons_eg2 --target lessons --model nomic-embed-text --catch-up`.
