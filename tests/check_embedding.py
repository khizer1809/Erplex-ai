"""Checks that the embedding service answers. Run from the project folder: python tests/check_embedding.py"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from embeddings import embed_documents

start = time.time()
vector = embed_documents(["Column `city`: the city where the company is located."])[0]   # a made-up sample
print(f"OK: {len(vector)} numbers in {time.time() - start:.1f} s")
