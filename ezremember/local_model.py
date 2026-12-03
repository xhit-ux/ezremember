import hashlib
import math
import re
from pathlib import Path

import httpx

MODEL = "qwen3-embedding:0.6b"
MANIFEST = Path("manifests/registry.ollama.ai/library/qwen3-embedding/0.6b")
FILES = {
    Path(path): digest
    for digest, path in (line.split() for line in Path(__file__).with_name("model.sha256").read_text().splitlines())
}
MODEL_DIGEST = FILES[MANIFEST]
DIMENSIONS = 512
QUERY_MAX_DISTANCE = 0.65
CHUNK_BYTES = 8192
INSTRUCTION = "Given a user query, retrieve personal memories relevant to that query"
SPEC = {
    "model": MODEL, "digest": MODEL_DIGEST, "dimensions": DIMENSIONS,
    "instruction": INSTRUCTION, "chunking": f"paragraph-sentence-utf8-{CHUNK_BYTES}-1",
}


class ModelUnavailable(Exception):
    pass


class ModelInvalid(ModelUnavailable):
    pass


def sha256(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def verify_model(root):
    for relative, digest in FILES.items():
        path = Path(root) / relative
        if not path.is_file() or sha256(path) != digest:
            raise ValueError(f"模型文件缺失或摘要不符：{relative}")


def chunks(body):
    # 每个 UTF-8 字节至多对应一个输入 Token，长度保留了特殊 Token 的余量。
    start = end = size = 0
    for match in re.finditer(r".+?(?:[。！？!?]+\n*|\.(?:[^\S\n]+|$)|\n+|$)|\n+", body):
        sentence = match.group()
        sentence_size = len(sentence.encode())
        if size and size + sentence_size > CHUNK_BYTES:
            yield start, end, body[start:end]
            start, size = end, 0
        if sentence_size <= CHUNK_BYTES:
            end, size = match.end(), size + sentence_size
            continue
        for character in sentence:
            width = len(character.encode())
            if size + width > CHUNK_BYTES:
                yield start, end, body[start:end]
                start, size = end, 0
            end, size = end + 1, size + width
    if end > start:
        yield start, end, body[start:end]


class LocalModel:
    def __init__(self, url):
        self.url = url.rstrip("/")

    def embed(self, inputs, *, timeout):
        try:
            with httpx.Client(base_url=self.url, timeout=timeout, trust_env=False) as client:
                models = client.get("/api/tags").raise_for_status().json()["models"]
                model = next((item for item in models if item["name"] == MODEL), None)
                if model is None:
                    raise ModelUnavailable("Ollama 模型尚未就绪")
                if model["digest"].removeprefix("sha256:") != MODEL_DIGEST:
                    raise ModelInvalid("Ollama 模型摘要不符")
                reply = client.post("/api/embed", json={
                    "model": MODEL, "input": inputs, "dimensions": DIMENSIONS, "truncate": False,
                    "keep_alive": -1, "options": {"num_ctx": 9216, "num_thread": 4},
                }).raise_for_status().json()
                vectors = reply["embeddings"]
                if reply["model"] != MODEL or len(vectors) != len(inputs):
                    raise ModelInvalid("Ollama 返回错误的模型或向量数量")
                for vector in vectors:
                    if len(vector) != DIMENSIONS or not all(
                        type(number) in (int, float) and math.isfinite(number) and abs(number) <= 1e30
                        for number in vector
                    ) or not any(abs(number) >= 1e-30 for number in vector):
                        raise ModelInvalid("Ollama 返回的向量维度或数值无效")
                return vectors
        except httpx.HTTPError as error:
            raise ModelUnavailable(f"Ollama 请求失败（{type(error).__name__}）") from error
        except (KeyError, TypeError, ValueError) as error:
            raise ModelInvalid("Ollama 响应格式无效") from error

    def probe(self):
        inputs = ["周五需要归还图书。", "The compiler rejected an invalid pointer."]
        batch = self.embed(inputs, timeout=8)
        single = self.embed([inputs[0]], timeout=8)
        if math.dist(batch[0], single[0]) >= math.dist(batch[1], single[0]):
            raise ModelInvalid("Ollama 批量向量顺序验证失败")

    def query(self, text):
        return self.embed([f"Instruct: {INSTRUCTION}\nQuery: {text}"], timeout=5)[0]
