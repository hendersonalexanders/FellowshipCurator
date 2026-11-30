"""The models the app can download, and which one suits a given computer.

All three are Qwen3-VL (Apache 2.0), picked by a bake-off against hand-checked event lists:
8B found 100% of events with 99% of dates right, 4B 97% / 94%, 2B 88% / 68%. Files are
pinned to a Hugging Face commit and checked against their SHA-256 after download.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from fellowship_curator.llm.hardware import Hardware

GB = 1_000_000_000
GIB = 1024**3  # how Windows reports memory


class Tier(StrEnum):
    LIGHT = "Light"
    STANDARD = "Standard"
    LARGE = "Large"


@dataclass(frozen=True, slots=True)
class ModelFile:
    name: str
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class ModelSpec:
    id: str
    display_name: str
    tier: Tier
    repo: str
    revision: str  # Hugging Face commit, so the files can never change under us
    weights: ModelFile
    projector: ModelFile  # the vision part ("mmproj")
    blurb: str
    # Bake-off: share of 179 hand-checked events found, and found with the right dates.
    found_pct: int = 0
    dates_pct: int = 0

    @property
    def folder(self) -> str:
        return self.repo.split("/")[1]

    @property
    def files(self) -> tuple[ModelFile, ModelFile]:
        return self.weights, self.projector

    @property
    def download_size(self) -> int:
        return self.weights.size + self.projector.size

    def url(self, file: ModelFile) -> str:
        return f"https://huggingface.co/{self.repo}/resolve/{self.revision}/{file.name}"


MODELS: tuple[ModelSpec, ...] = (
    ModelSpec(
        id="qwen3vl-2b",
        display_name="Qwen3-VL 2B",
        tier=Tier.LIGHT,
        repo="Qwen/Qwen3-VL-2B-Instruct-GGUF",
        revision="52d6c8ffea26cc873ac5ad116f8631268d7eb503",
        weights=ModelFile(
            "Qwen3VL-2B-Instruct-Q4_K_M.gguf", 1_107_409_952,
            "089d75c52f4b7ffc56ba998ffc50aae89fcafc755f9e7208aacca281dca6c2ae",
        ),
        projector=ModelFile(
            "mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf", 445_053_216,
            "f9a68fabba69c3b81e153367b2c7521030b0fa8bb0de400c9599c8e6725f9c82",
        ),
        blurb="Fastest and smallest. Misses more events and gets more dates wrong, "
              "so expect to fix more in the preview.",
        found_pct=88,
        dates_pct=68,
    ),
    ModelSpec(
        id="qwen3vl-4b",
        display_name="Qwen3-VL 4B",
        tier=Tier.STANDARD,
        repo="Qwen/Qwen3-VL-4B-Instruct-GGUF",
        revision="1cd86afb9a95c410a6038ab3b40d8b578c892266",
        weights=ModelFile(
            "Qwen3VL-4B-Instruct-Q4_K_M.gguf", 2_497_281_664,
            "66358cb18bb6b3b1b6675aa412c7a88ef01d228f481184d13668e5201c730a0a",
        ),
        projector=ModelFile(
            "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf", 453_974_304,
            "30ba2c7dd3127a4561b6cba9d13d0f711c91bdb38742e2f56d73c8cb596bd06d",
        ),
        blurb="Good balance. Rarely misses an event; occasionally misreads a date.",
        found_pct=97,
        dates_pct=94,
    ),
    ModelSpec(
        id="qwen3vl-8b",
        display_name="Qwen3-VL 8B",
        tier=Tier.LARGE,
        repo="Qwen/Qwen3-VL-8B-Instruct-GGUF",
        revision="f982a07559d4a2f6c8744d840bf6fccab30eea96",
        weights=ModelFile(
            "Qwen3VL-8B-Instruct-Q4_K_M.gguf", 5_027_784_800,
            "67d1659bfe71b89d50b45a4ad1a9e5b997e5bb16ce5da66a6a6167abd569e9e2",
        ),
        projector=ModelFile(
            "mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf", 752_289_728,
            "c6ba85508d82f42590e6eb77d5340369ab6fecf107a7561d809523d8aa5f3bfd",
        ),
        blurb="Most accurate. Best with a graphics card that has 10 GB or more.",
        found_pct=100,
        dates_pct=99,
    ),
)

BY_ID = {m.id: m for m in MODELS}

# Video memory a model needs to run entirely on the graphics card (weights + vision part +
# working memory for one image at the app's context size), with some headroom.
_GPU_NEEDS = {"qwen3vl-2b": 3 * GB, "qwen3vl-4b": 6 * GB, "qwen3vl-8b": 10 * GB}
# System memory to run on the processor without starving the rest of the computer.
_RAM_NEEDS = {"qwen3vl-2b": 6 * GB, "qwen3vl-4b": 14 * GB, "qwen3vl-8b": 24 * GB}


# Seconds to read a 30-event list, measured on a fast desktop (RTX 3090 Ti / Ryzen 9 7950X).
# Typical computers are slower, so estimates span this to 3x it.
_GPU_SECONDS = {"qwen3vl-2b": 10, "qwen3vl-4b": 18, "qwen3vl-8b": 25}
_CPU_SECONDS = {"qwen3vl-2b": 110, "qwen3vl-4b": 340, "qwen3vl-8b": 370}
SLOWER_COMPUTER = 3


def runs_on_gpu(spec: ModelSpec, hw: Hardware) -> bool:
    gpu = hw.best_dedicated_gpu
    return gpu is not None and gpu.memory >= _GPU_NEEDS[spec.id]


def rough_estimate(spec: ModelSpec, hw: Hardware) -> tuple[float, float]:
    """(fastest, slowest) likely seconds for a 30-event list on this computer, before a
    speed check has measured it."""
    base = (_GPU_SECONDS if runs_on_gpu(spec, hw) else _CPU_SECONDS)[spec.id]
    return base, base * SLOWER_COMPUTER


def needs(spec: ModelSpec) -> str:
    return (f"Runs best with {_GPU_NEEDS[spec.id] / GB:.0f} GB of video memory, or "
            f"{_RAM_NEEDS[spec.id] / GB:.0f} GB of memory without a graphics card")


@dataclass(frozen=True, slots=True)
class Recommendation:
    model: ModelSpec
    reason: str


def recommend(hw: Hardware) -> Recommendation:
    gpu = hw.best_dedicated_gpu
    if gpu is not None:
        for spec in reversed(MODELS):  # biggest that fits
            if gpu.memory >= _GPU_NEEDS[spec.id]:
                return Recommendation(
                    spec, f"Your {gpu.name} has {gpu.memory / GIB:.0f} GB of video memory, "
                          f"enough to run {spec.display_name} entirely on the graphics card.",
                )
    # No usable graphics card: the processor does the work. 8B is barely more accurate
    # than 4B there but needs far more memory, so Standard is the ceiling.
    for spec in (BY_ID["qwen3vl-4b"], BY_ID["qwen3vl-2b"]):
        if hw.ram >= _RAM_NEEDS[spec.id]:
            note = (" Expect a couple of minutes for a small flyer and longer for a long list."
                    if spec.tier is Tier.STANDARD else "")
            return Recommendation(
                spec, f"No graphics card with enough memory was found, so the processor will "
                      f"do the work. With {hw.ram / GIB:.0f} GB of memory, "
                      f"{spec.display_name} is the best fit.{note}",
            )
    return Recommendation(
        BY_ID["qwen3vl-2b"],
        f"This computer has {hw.ram / GIB:.0f} GB of memory, which is tight. The light model "
        "is the only one likely to run; close other apps while parsing.",
    )


def fits(spec: ModelSpec, hw: Hardware) -> str | None:
    """A warning if `spec` will probably struggle on this hardware, else None."""
    gpu = hw.best_dedicated_gpu
    if gpu is not None and gpu.memory >= _GPU_NEEDS[spec.id]:
        return None
    if hw.ram < _RAM_NEEDS[spec.id]:
        return (f"Needs about {_RAM_NEEDS[spec.id] / GB:.0f} GB of memory without a graphics "
                "card; this computer may run out.")
    if spec.tier is Tier.LARGE:
        return "Without a big graphics card this one is slow."
    return None
