from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Optional, Union
from urllib.parse import urlsplit

from localizer.application.token_budget import TokenCounter, conservative_token_count
from localizer.config.models import TokenizerSection


logger = logging.getLogger(__name__)
# Transformers replaces its module with a lazy module during its first import.
# A settings check and task preflight use separate counters and can start together.
_TOKENIZER_IMPORT_LOCK = threading.Lock()
_OFFICIAL_HUB_ENDPOINT = "https://huggingface.co"
# Only tokenizer assets and their configuration; never model weights.
_TOKENIZER_PATTERNS = (
    "config.json",
    "tokenizer*.json",
    "tokenizer.model",
    "tokenizer.model.v*",
    "special_tokens_map.json",
    "added_tokens.json",
    "vocab*.json",
    "vocab.txt",
    "vocab.bpe",
    "vocab.model",
    "merges.txt",
    "spiece.model",
    "sentencepiece*.model",
    "chat_template*.jinja",
    "chat_template*.json",
    "*.tiktoken",
)


def _offline_environment() -> bool:
    return any(
        os.environ.get(name, "").strip().upper() in {"1", "ON", "YES", "TRUE"}
        for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
    )


def _is_download_error(error: Exception) -> bool:
    if isinstance(error, OSError):
        return True
    # Hub 0.x uses requests (whose errors inherit OSError); Hub 1.x uses
    # httpx, which can propagate proxy/transport errors without wrapping them.
    try:
        import httpx
    except ImportError:
        return False
    return isinstance(error, httpx.HTTPError)


def _snapshot(config: TokenizerSection, cache_dir: Path, endpoint: str) -> Path:
    from huggingface_hub import snapshot_download

    return Path(snapshot_download(
        repo_id=config.model, revision=config.revision, cache_dir=str(cache_dir),
        endpoint=endpoint, allow_patterns=list(_TOKENIZER_PATTERNS),
        ignore_patterns=["*/*", "*.safetensors", "*.bin", "*.pt", "*.gguf", "*.py"],
    ))


def download_tokenizer_files(config: TokenizerSection, cache_dir: Path) -> None:
    """Fetch only tokenizer artifacts into the Hub's normal model/revision cache."""
    if config.local_files_only or _offline_environment():
        raise ValueError("当前处于离线模式，无法下载分词器。")
    try:
        from huggingface_hub import constants
    except ImportError:
        raise ValueError("请先安装项目的 tokenizer-huggingface 依赖。") from None
    if constants.HF_HUB_OFFLINE:
        raise ValueError("当前处于离线模式，无法下载分词器。")
    try:
        endpoint = constants.ENDPOINT
        try:
            _snapshot(config, cache_dir, endpoint)
        except Exception as exc:
            if urlsplit(endpoint).hostname != "hf-mirror.com" or not _is_download_error(exc):
                raise
            _snapshot(config, cache_dir, _OFFICIAL_HUB_ENDPOINT)
    except PermissionError:
        raise ValueError("无法写入分词器缓存，请检查目录权限。") from None
    except Exception as exc:
        # Hub exceptions often contain signed URLs or authorization details.
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (401, 403, 404):
            raise ValueError("无法访问分词器，请核对仓库 ID、版本和访问权限。") from None
        raise ValueError("分词器下载失败，请检查网络、仓库和缓存目录后重试。") from None


class HuggingFaceTokenCounter:
    """延迟加载、可跨 worker 共享的 Hugging Face Token 计数器。"""

    def __init__(self, config: TokenizerSection, cache_dir: Path) -> None:
        self.config = config
        self.cache_dir = Path(cache_dir)
        self._tokenizer = None
        self._load_error: Optional[BaseException] = None
        self._lock = threading.RLock()

    @property
    def resolved_source(self) -> Union[str, Path]:
        return resolve_tokenizer_source(self.config, self.cache_dir)

    def warm_up(self) -> None:
        """Resolve and load the tokenizer once before translation workers start."""

        self._load()

    def _load(self):
        with self._lock:
            if self._tokenizer is not None:
                return self._tokenizer
            if self._load_error is not None:
                raise RuntimeError(str(self._load_error)) from self._load_error
            try:
                with _TOKENIZER_IMPORT_LOCK:
                    from transformers import AutoTokenizer
            except ImportError as exc:
                raise RuntimeError(
                    "provider.tokenizer is configured but transformers is not installed; "
                    "install game-localizer[tokenizer-huggingface] or remove the tokenizer block"
                ) from exc
            source: Union[str, Path] = self.config.model
            try:
                source = self.resolved_source
                if isinstance(source, Path):
                    # A resolved snapshot is self-contained. Loading the directory
                    # directly avoids Hub endpoint, refs and cache-format differences.
                    self._tokenizer = AutoTokenizer.from_pretrained(
                        str(source),
                        local_files_only=True,
                    )
                else:
                    self.cache_dir.mkdir(parents=True, exist_ok=True)
                    self._tokenizer = self._load_from_hub(AutoTokenizer)
            except Exception as exc:
                message = (
                    "failed to initialize configured tokenizer "
                    f"model={self.config.model!r}, revision={self.config.revision!r}, "
                    f"cache={str(self.cache_dir)!r}, resolved_source={str(source)!r}: {exc}"
                )
                self._load_error = RuntimeError(message)
                raise self._load_error from exc
            return self._tokenizer

    def _load_from_hub(self, auto_tokenizer):
        try:
            return auto_tokenizer.from_pretrained(
                self.config.model,
                revision=self.config.revision,
                cache_dir=str(self.cache_dir),
                local_files_only=self.config.local_files_only or _offline_environment(),
            )
        except Exception as primary_error:
            if not _is_download_error(primary_error):
                raise
            from huggingface_hub import constants

            # Match the endpoint actually used by Transformers. Hub constants
            # are read at import time; changing os.environ here is insufficient
            # and would also race with other projects' workers.
            endpoint = constants.ENDPOINT
            offline = self.config.local_files_only or constants.HF_HUB_OFFLINE
            offline = offline or _offline_environment()
            # hf-mirror is a public mirror of the official Hub. Do not silently
            # redirect private/custom Hub identities to another service.
            if offline or urlsplit(endpoint).hostname != "hf-mirror.com":
                raise
            logger.warning(
                "Tokenizer download from hf-mirror.com failed for %s; "
                "retrying the same model/revision at %s",
                self.config.model,
                _OFFICIAL_HUB_ENDPOINT,
            )
            try:
                snapshot = _snapshot(self.config, self.cache_dir, _OFFICIAL_HUB_ENDPOINT)
                # Load by directory so optional file probes cannot return to
                # the broken mirror after the official download succeeds.
                return auto_tokenizer.from_pretrained(
                    str(snapshot), local_files_only=True
                )
            except Exception as fallback_error:
                raise RuntimeError(
                    "tokenizer mirror download and official fallback both failed; "
                    f"mirror (hf-mirror.com): {primary_error}; "
                    f"official ({_OFFICIAL_HUB_ENDPOINT}): {fallback_error}; "
                    "check connectivity and the tokenizer model/revision, or "
                    "pre-download the exact tokenizer into the configured cache"
                ) from fallback_error

    def __call__(self, text: str) -> int:
        # 自定义 tokenizer 不一定声明线程安全；锁住 encode，保证多 worker 确定性。
        with self._lock:
            tokenizer = self._load()
            return len(tokenizer.encode(text, add_special_tokens=False))


def build_token_counter(
    config: Optional[TokenizerSection], cache_dir: Path
) -> TokenCounter:
    if config is None:
        return conservative_token_count
    if config.type == "huggingface":
        return HuggingFaceTokenCounter(config, cache_dir)
    raise ValueError(f"unsupported tokenizer type: {config.type}")


def warm_up_token_counter(counter: TokenCounter) -> None:
    warm_up = getattr(counter, "warm_up", None)
    if callable(warm_up):
        warm_up()


def resolve_tokenizer_source(
    config: TokenizerSection, cache_dir: Path
) -> Union[str, Path]:
    """Prefer an exact usable local snapshot, otherwise return the Hub model id.

    Hugging Face cache roots can contain several revisions. Merely finding the
    repository directory is insufficient: the configured revision must resolve
    to a snapshot containing tokenizer data. Once resolved, the snapshot path is
    passed directly to Transformers so no endpoint or Hub cache lookup is needed.
    """

    configured_path = Path(config.model).expanduser()
    if configured_path.is_dir():
        return configured_path.resolve(strict=True)

    snapshot = _cached_snapshot(config, Path(cache_dir))
    if snapshot is not None and _has_tokenizer_data(snapshot):
        return snapshot
    if config.local_files_only:
        detail = str(snapshot) if snapshot is not None else "not found"
        raise RuntimeError(
            "configured local tokenizer snapshot is unavailable or incomplete: "
            f"model={config.model!r}, revision={config.revision!r}, "
            f"cache={str(Path(cache_dir))!r}, snapshot={detail!r}; "
            "set provider.tokenizer.local_files_only=false to allow downloads, "
            "pin a cached revision containing tokenizer data or configure a local snapshot path"
        )
    return config.model


def _cached_snapshot(config: TokenizerSection, cache_dir: Path) -> Optional[Path]:
    parts = [part for part in config.model.replace("\\", "/").split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        return None
    repository = Path(cache_dir) / ("models--" + "--".join(parts))
    revision = config.revision or "main"
    snapshot = repository / "snapshots" / revision
    if not snapshot.is_dir():
        reference = repository / "refs" / Path(*revision.split("/"))
        try:
            commit = reference.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return None
        if not commit or any(char not in "0123456789abcdefABCDEF" for char in commit):
            return None
        snapshot = repository / "snapshots" / commit
    if not snapshot.is_dir():
        return None
    try:
        resolved = snapshot.resolve(strict=True)
        resolved.relative_to(repository.resolve(strict=True))
    except (OSError, ValueError):
        return None
    return resolved


def _has_tokenizer_data(snapshot: Path) -> bool:
    tokenizer_files = (
        "tokenizer.json",
        "tokenizer.model",
        "spiece.model",
        "sentencepiece.bpe.model",
        "vocab.json",
        "vocab.txt",
    )
    return (snapshot / "tokenizer_config.json").is_file() and any(
        (snapshot / name).is_file() for name in tokenizer_files
    )
