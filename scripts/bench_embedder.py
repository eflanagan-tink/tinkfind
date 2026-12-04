# ruff: noqa: E501, S311, SIM905  (a measuring script: long fixed French sentences, a seeded shuffle)
"""Measure the bge-m3 embedder on this machine: load time, memory, query latency, chunk throughput.

Run from core/ with the ml extra installed and the model cached (core/README.md, "The bge-m3
embedder"):

    .venv/bin/python ../scripts/bench_embedder.py            # about 4 minutes on 6 CPUs
    .venv/bin/python ../scripts/bench_embedder.py --chunks 24

The numbers move with the machine and its load: close other jobs first, and repeat. Nothing leaves
the machine (offline mode); the texts are fixed French sentences about train travel.
"""

from __future__ import annotations

import argparse
import asyncio
import random
import statistics
import time

SENTENCES = """Vous pouvez changer votre billet en ligne jusqu'à deux heures avant le départ de votre train.
Les frais d'échange dépendent du tarif acheté et de la classe de service choisie lors de la réservation.
Chaque voyageur a droit à deux bagages enregistrés et à un bagage à main de taille réglementaire.
Pour obtenir un remboursement, présentez votre demande dans les trente jours suivant la date du voyage.
Les enfants de onze ans et moins voyagent à moitié prix lorsqu'ils sont accompagnés d'un adulte.
Le service à bord comprend des repas chauds, des boissons et une connexion sans fil gratuite en classe affaires.
En cas de retard de plus d'une heure, vous pouvez demander une compensation sous forme de crédit de voyage.
Les animaux de compagnie sont acceptés dans certains trains, à condition d'être placés dans un sac de transport.
La gare propose des consignes automatiques, des casiers pour vélos et un accès adapté aux personnes à mobilité réduite.
Il est possible de modifier le nom du passager sur un billet jusqu'à vingt-quatre heures avant le départ.
Les cartes de fidélité permettent d'accumuler des points échangeables contre des voyages gratuits ou des surclassements.
Consultez l'horaire de votre trajet et les avis de service avant de vous rendre à la gare le jour du départ.
Les groupes de dix personnes et plus bénéficient de tarifs préférentiels sur présentation d'une réservation préalable.
La politique de confidentialité décrit comment nous recueillons, utilisons et protégeons vos renseignements personnels.
Le train traverse des paysages magnifiques entre les montagnes, les lacs et les forêts de la région.""".split(
    "\n"
)

QUERIES = [
    "changer mon billet",
    "comment obtenir un remboursement",
    "bagages autorisés",
    "tarif enfant",
    "animaux de compagnie dans le train",
    "how to change my ticket",
    "refund policy for delayed trains",
    "baggage allowance",
    "wifi on board",
    "accessibilité en fauteuil roulant",
    "horaire train Montréal Québec",
    "cartes de fidélité points",
    "modifier le nom du passager",
    "retard de plus d'une heure compensation",
    "group booking discount",
    "pet policy",
    "consigne gare bagages",
    "classe affaires repas",
    "politique de confidentialité",
    "service à bord",
    "lost luggage",
    "annuler une réservation",
    "voyage gratuit avec points",
    "can I bring my bike",
    "surclassement",
] * 2  # 50 queries


def rss_mb() -> tuple[float, float]:
    """Current and peak resident memory of this process, in MB (Linux)."""
    values: dict[str, float] = {}
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith(("VmRSS", "VmHWM")):
                values[line.split(":")[0]] = int(line.split()[1]) / 1024
    return values["VmRSS"], values["VmHWM"]


def make_chunk(rng: random.Random, words: int = 256) -> str:
    text: list[str] = []
    while len(text) < words:
        text += rng.choice(SENTENCES).split()
    return "Titre de la page\n\n" + " ".join(text[:words])


async def main(chunks: int) -> None:
    started = time.perf_counter()
    import torch  # imported here: its import time is one of the measurements

    import_seconds = time.perf_counter() - started

    from aisearch.config import Settings
    from aisearch.embedders.bge_m3 import BgeM3Config, BgeM3Embedder

    embedder = BgeM3Embedder.from_settings(Settings(_env_file=None, embedder_offline=True))
    started = time.perf_counter()
    await embedder.warmup()
    load_seconds = time.perf_counter() - started
    loaded_rss, _ = rss_mb()
    print(
        f"import torch and transformers: {import_seconds:.1f} s; model load: {load_seconds:.1f} s"
    )
    print(f"RSS after load: {loaded_rss:.0f} MB; torch threads: {torch.get_num_threads()}")

    for query in QUERIES[:3]:  # warm-up
        await embedder.embed([query], kind="query")
    latencies = []
    for query in QUERIES:
        started = time.perf_counter()
        await embedder.embed([query], kind="query")
        latencies.append((time.perf_counter() - started) * 1000)
    latencies.sort()
    print(
        f"query latency over {len(latencies)}: p50 {statistics.median(latencies):.0f} ms, "
        f"p95 {latencies[int(0.95 * len(latencies)) - 1]:.0f} ms, "
        f"min {latencies[0]:.0f} ms, max {latencies[-1]:.0f} ms"
    )

    rng = random.Random(1)
    texts = [make_chunk(rng) for _ in range(chunks)]
    tokenizer = embedder._encoder._tokenizer  # type: ignore[union-attr]
    tokens = [len(tokenizer(text)["input_ids"]) for text in texts[:20]]
    print(f"chunk size: mean {statistics.mean(tokens):.0f} tokens, max {max(tokens)}")
    for batch_size in (16, 32):
        sized = BgeM3Embedder(
            BgeM3Config(batch_size=batch_size), load_encoder=lambda _config: embedder._encoder
        )
        await sized.embed(texts[:batch_size])  # warm-up
        started = time.perf_counter()
        await sized.embed(texts)
        seconds = time.perf_counter() - started
        print(f"batch {batch_size}: {len(texts) / seconds:.2f} chunks/s over {len(texts)} chunks")
    current, peak = rss_mb()
    print(f"RSS at end: {current:.0f} MB, peak {peak:.0f} MB")
    await embedder.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--chunks", type=int, default=48, help="chunks per throughput run")
    asyncio.run(main(parser.parse_args().chunks))
