"""Optional autoencoder embedding builder (128d).

Requires PyTorch. If torch is not installed, gracefully returns empty dict.
Usage:
    from features.autoencoder import build_nn_embeddings
    vectors, dim = build_nn_embeddings(conn)
"""
from __future__ import annotations

import logging
import sqlite3

import numpy as np

from config import AUTOENCODER_BATCH_SIZE, AUTOENCODER_DIM, AUTOENCODER_EPOCHS

log = logging.getLogger(__name__)

# Fixed input dimensions (genre=200, keyword=500, metadata=65)
GENRE_DIM = 200
KEYWORD_DIM = 500
METADATA_DIM = 65
INPUT_DIM = GENRE_DIM + KEYWORD_DIM + METADATA_DIM  # 765


def _from_blob(blob: bytes | None, expected_dim: int) -> np.ndarray:
    """Deserialize BLOB to float32 array, pad/truncate to expected_dim."""
    if blob is None:
        return np.zeros(expected_dim, dtype=np.float32)
    arr = np.frombuffer(blob, dtype=np.float32).copy()
    if len(arr) >= expected_dim:
        return arr[:expected_dim]
    padded = np.zeros(expected_dim, dtype=np.float32)
    padded[: len(arr)] = arr
    return padded


def _load_training_data(conn: sqlite3.Connection) -> tuple[list[str], np.ndarray]:
    """Load and concatenate genre + keyword + metadata vectors for all titles."""
    rows = conn.execute("""
        SELECT tconst, genre_vector, keyword_vector, metadata_vector
        FROM title_features
        WHERE genre_vector IS NOT NULL
    """).fetchall()

    if not rows:
        return [], np.array([])

    tconsts = []
    data = []
    for r in rows:
        gv = _from_blob(r["genre_vector"], GENRE_DIM)
        kv = _from_blob(r["keyword_vector"], KEYWORD_DIM)
        mv = _from_blob(r["metadata_vector"], METADATA_DIM)
        data.append(np.concatenate([gv, kv, mv]))
        tconsts.append(r["tconst"])

    return tconsts, np.array(data, dtype=np.float32)


def build_nn_embeddings(conn: sqlite3.Connection) -> tuple[dict[str, np.ndarray], int]:
    """Train autoencoder and extract 128d bottleneck embeddings.

    Architecture: 765 → 256(ReLU, BN) → 128 → 256(ReLU) → 765(MSE)
    Returns (vectors_dict, dim) or ({}, 0) if torch unavailable.
    """
    try:
        import torch
        import torch.nn as nn
        from torch.utils.data import DataLoader, TensorDataset
    except ImportError:
        log.warning("PyTorch not installed — skipping autoencoder embeddings.")
        return {}, 0

    # Fix the seed so the embedding space (weight init + training order) is
    # reproducible across runs, matching TruncatedSVD's random_state=42
    # elsewhere in the feature pipeline.
    torch.manual_seed(42)

    dim = AUTOENCODER_DIM

    # Load data
    tconsts, data = _load_training_data(conn)
    if len(tconsts) < 100:
        log.warning("Too few titles (%d) for autoencoder training; skipping.", len(tconsts))
        return {}, 0

    log.info("Training autoencoder on %d titles (input=%d → bottleneck=%d)...",
             len(tconsts), INPUT_DIM, dim)

    # Define autoencoder
    class Autoencoder(nn.Module):
        def __init__(self):
            super().__init__()
            self.encoder = nn.Sequential(
                nn.Linear(INPUT_DIM, 256),
                nn.BatchNorm1d(256),
                nn.ReLU(),
                nn.Linear(256, dim),
            )
            self.decoder = nn.Sequential(
                nn.Linear(dim, 256),
                nn.ReLU(),
                nn.Linear(256, INPUT_DIM),
            )

        def forward(self, x):
            z = self.encoder(x)
            return self.decoder(z), z

    # Training
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model = Autoencoder().to(device)
    optimizer = torch.optim.Adam(model.parameters(), lr=1e-3)
    criterion = nn.MSELoss()

    tensor_data = torch.from_numpy(data).to(device)
    dataset = TensorDataset(tensor_data)
    loader = DataLoader(dataset, batch_size=AUTOENCODER_BATCH_SIZE, shuffle=True)

    model.train()
    for epoch in range(AUTOENCODER_EPOCHS):
        total_loss = 0.0
        for (batch,) in loader:
            optimizer.zero_grad()
            reconstructed, _ = model(batch)
            loss = criterion(reconstructed, batch)
            loss.backward()
            optimizer.step()
            total_loss += loss.item() * batch.size(0)

        avg_loss = total_loss / len(tconsts)
        if (epoch + 1) % 10 == 0 or epoch == 0:
            log.info("  Epoch %d/%d — MSE loss: %.6f", epoch + 1, AUTOENCODER_EPOCHS, avg_loss)

    # Extract embeddings
    model.eval()
    with torch.no_grad():
        _, embeddings = model(tensor_data)
        embeddings = embeddings.cpu().numpy()

    # L2 normalize
    norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    embeddings = embeddings / norms

    vectors: dict[str, np.ndarray] = {}
    for i, t in enumerate(tconsts):
        vectors[t] = embeddings[i].astype(np.float32)

    log.info("Built autoencoder embeddings for %d titles (dim=%d, final_loss=%.6f)",
             len(vectors), dim, avg_loss)
    return vectors, dim
