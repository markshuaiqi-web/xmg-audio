"""自定义唤醒词工具：中文文本 → sherpa KWS 的 keywords.txt。

sherpa 的 KWS 要的格式是「声母、韵母分开，韵母带调」，再跟 `@汉字`：

    m ǎ w éi s ī @马维斯

纯汉字它读不了。转换有两条路（任务卡 T18 需求 1）：

1. 优先用 sherpa 自带的 `sherpa_onnx.text2token(tokens_type="ppinyin")`；
2. 不可用时（本机就没装 sentencepiece，`text2token` 会直接要求 `pip install
   sentencepiece`）改用 `pypinyin` 自行拆分。

为什么第 2 条不是"降级凑合"而是必需：sentencepiece 是编译型依赖，在没装 Xcode
命令行工具的机器上装不上；而唤醒词生成是**离线、一次性**的小功能，为它引入一个
编译依赖不划算。pypinyin 是纯 Python，拆分结果可以做到与 text2token 逐字一致
（`test_wakeword.py` 里有与 `legacy/keywords.txt` 的逐字节比对）。

一个容易踩的坑：`pypinyin` 的 `FINALS_TONE` 要配 `strict=False` 才是
`w éi` 这种「声母+韵母」形式；`strict=True` 会给 `ueí`（带介音的完整韵母），
与 sherpa tokens.txt 里的条目对不上。
"""
from __future__ import annotations

import logging
import os
import re
import threading
from pathlib import Path
from typing import Any

from ..platform import paths

_log = logging.getLogger("xmg.audio.wakeword_tool")

__all__ = [
    "MIN_SAFE_LEN",
    "PhraseError",
    "apply_keywords_atomic",
    "build_keywords_line",
    "conflicts_block_save",
    "encode_phrase",
    "find_conflicts",
    "load_tokens",
    "phrase_key",
    "read_keywords_file",
    "validate_tokens",
    "warn_short",
    "write_keywords",
]

# 少于这么多字就警告误唤醒风险（任务卡 T18 需求 6）
MIN_SAFE_LEN = 4
# 唤醒词文件里 `@` 后面那部分（给人看的原词）
_MARK = "@"
# 只允许中文与常见标点：英文/符号 sherpa 的 ppinyin 转不出来
_CHINESE = re.compile(r"^[\u4e00-\u9fff]+$")
# 单词级 boost / 阈值语法：`马维斯:2.0 #0.3`（需求 3）
_BOOST = re.compile(r"^(?P<word>[^:#\s]+?)\s*(?::(?P<boost>[0-9.]+))?\s*(?:#(?P<thresh>[0-9.]+))?$")


class PhraseError(ValueError):
    """唤醒词不合法（含英文/符号、无法转写等）。"""


def _split_boost(text: str) -> tuple[str, str]:
    """把 `马维斯:2.0 #0.3` 拆成 ("马维斯", ":2.0 #0.3")。

    后缀原样保留并追加到生成的 token 行末尾——sherpa 认这个语法，
    我们自己不要去解释它的数值，原样透传最稳。
    """
    match = _BOOST.match((text or "").strip())
    if not match:
        return (text or "").strip(), ""
    word = match.group("word")
    suffix = ""
    if match.group("boost"):
        suffix += f":{match.group('boost')}"
    if match.group("thresh"):
        suffix += f" #{match.group('thresh')}"
    return word, suffix


def encode_phrase(phrase: str) -> list[str]:
    """中文词 → 拼音 token 列表（声母、韵母分开，韵母带调）。

    先用 sherpa 的 text2token（有 sentencepiece 时），失败再走 pypinyin。
    返回的是**不带 @汉字** 的 token 序列。
    """
    word = (phrase or "").strip()
    if not word:
        raise PhraseError("唤醒词不能为空")
    if not _CHINESE.match(word):
        bad = "".join(ch for ch in word if not _CHINESE.match(ch))
        raise PhraseError(
            f"唤醒词只能包含中文：{word!r} 里的 {bad!r} 无法转成拼音 token"
            "（英文和符号 sherpa 的 KWS 模型不认识）"
        )
    tokens = _encode_with_sherpa(word)
    if tokens:
        return tokens
    return _encode_with_pypinyin(word)


def _encode_with_sherpa(word: str) -> list[str] | None:
    """优先路径：sherpa 的 text2token。缺 sentencepiece 时返回 None。"""
    try:
        import sherpa_onnx as so
    except ImportError:
        return None
    tokens_file = _default_tokens_file()
    if tokens_file is None:
        return None
    try:
        encoded = so.text2token([word], tokens=str(tokens_file), tokens_type="ppinyin")
    except Exception as exc:  # noqa: BLE001 - 缺依赖/模型都退回 pypinyin
        _log.debug("text2token 不可用，改用 pypinyin：%s", exc)
        return None
    if not encoded:
        return None
    return [str(token) for token in encoded[0]]


def _encode_with_pypinyin(word: str) -> list[str]:
    """兜底路径：pypinyin 自行拆分。

    `strict=False` 是关键（见模块 docstring）：这样 `wéi` 会拆成 `w` + `éi`，
    与 sherpa tokens.txt 的条目一致；`strict=True` 会给 `ueí`，校验必然失败。
    """
    try:
        from pypinyin import Style, pinyin
    except ImportError as exc:
        raise PhraseError(
            "无法生成唤醒词：既没有可用的 sherpa text2token（需要 sentencepiece），"
            "也没有安装 pypinyin。请任选其一安装后重试。"
        ) from exc

    initials = pinyin(word, style=Style.INITIALS, heteronym=False, strict=False)
    finals = pinyin(word, style=Style.FINALS_TONE, heteronym=False, strict=False)
    tokens: list[str] = []
    for initial, final in zip(initials, finals, strict=True):
        head = initial[0] if initial else ""
        tail = final[0] if final else ""
        if head:
            tokens.append(head)
        if tail:
            tokens.append(tail)
    if not tokens:
        raise PhraseError(f"无法把 {word!r} 转成拼音 token")
    return tokens


def _default_tokens_file() -> Path | None:
    """找 KWS 模型的 tokens.txt：优先 models/ 下的 kws 目录。"""
    try:
        base = paths.models_dir()
    except Exception:  # noqa: BLE001 - 非 macOS / 测试环境没有 paths
        return None
    if not base.is_dir():
        return None
    for child in sorted(base.glob("sherpa-onnx-kws-*")):
        candidate = child / "tokens.txt"
        if candidate.is_file():
            return candidate
    return None


def load_tokens(tokens_file: str | Path) -> set[str]:
    """读 tokens.txt，返回合法 token 集合（去掉每行末尾的 id）。"""
    path = Path(tokens_file).expanduser()
    tokens: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if len(parts) >= 1 and parts[0]:
            tokens.add(parts[0])
    return tokens


def validate_tokens(tokens: list[str], known: set[str]) -> list[str]:
    """返回不在 tokens.txt 里的 token（空列表表示全合法）。"""
    return [token for token in tokens if token not in known]


def build_keywords_line(phrase: str, *, known: set[str] | None = None) -> str:
    """生成一行 keywords.txt：`m ǎ w éi s ī @马维斯`。

    支持 `:2.0 #0.3` 后缀，原样透传到行尾。
    """
    word, suffix = _split_boost(phrase)
    if not word:
        raise PhraseError("唤醒词不能为空")
    tokens = encode_phrase(word)
    if known is not None:
        missing = validate_tokens(tokens, known)
        if missing:
            raise PhraseError(
                f"唤醒词 {word!r} 里有 token 不在 KWS 模型的 tokens.txt 里："
                f"{' '.join(missing)}。换个说法试试（生僻字/多音字容易缺）。"
            )
    return f"{' '.join(tokens)}{suffix} {_MARK}{word}"


def warn_short(phrase: str) -> str:
    """少于 4 个字返回警告文案，否则返回空串。"""
    word, _ = _split_boost(phrase)
    if len(word) < MIN_SAFE_LEN:
        return f"唤醒词只有 {len(word)} 个字，误唤醒风险高，建议 4 个字以上。"
    return ""


def read_keywords_file(path: str | Path) -> list[str]:
    """读现成的 keywords.txt，返回 `@` 后面的原始词（去掉 boost 后缀）。"""
    result: list[str] = []
    for line in Path(path).expanduser().read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if _MARK in stripped:
            result.append(stripped.rsplit(_MARK, 1)[1].strip())
    return result


# ---------------------------------------------------------------- T08 词表校验


def phrase_key(phrase: str) -> str:
    """比较用的归一化：去掉 boost/阈值后缀与空白。

    增益、阈值只是调参，不改变「KWS 能不能区分这两个词」，
    所以查重必须先剥掉它们，否则 `马维斯` 与 `马维斯:2.0` 会被当成两个词。
    """
    word, _ = _split_boost(phrase)
    return re.sub(r"\s+", "", word)


def find_conflicts(phrases: list[str], *, known: set[str] | None = None) -> dict[str, list[str]]:
    """检查一份候选词表，返回问题分类：

    - `duplicate`：归一化后重复（识别器无法区分，必须拒绝保存）
    - `homophone`：拼音 token 完全相同（同音词，识别器同样分不开，拒绝保存）
    - `similar`：拼音 token 高度重合（提示风险，但允许保存）
    - `token`：含 KWS 模型 tokens.txt 里没有的音素（无法识别）

    空列表合法（删掉最后一条唤醒词）。
    """
    problems: dict[str, list[str]] = {"duplicate": [], "homophone": [], "similar": [], "token": []}
    seen_key: dict[str, str] = {}
    seen_tokens: dict[tuple[str, ...], str] = {}
    encodings: list[tuple[str, tuple[str, ...]]] = []

    for phrase in phrases:
        if not (phrase or "").strip():
            continue
        key = phrase_key(phrase)
        if not key:
            continue
        if key in seen_key:
            problems["duplicate"].append(f"{seen_key[key]} / {key}")
            continue
        seen_key[key] = key

        try:
            tokens = tuple(encode_phrase(phrase))
        except PhraseError as exc:
            problems["token"].append(f"{key}（{exc}）")
            continue

        if known is not None:
            missing = validate_tokens(list(tokens), known)
            if missing:
                problems["token"].append(f"{key}（{' '.join(missing)} 不在 tokens.txt）")
                continue

        if tokens in seen_tokens:
            problems["homophone"].append(f"{seen_tokens[tokens]} / {key}")
            continue
        seen_tokens[tokens] = key
        encodings.append((key, tokens))

    # 相近词：token 集合重合度高但不完全一样
    for index, (word_a, tokens_a) in enumerate(encodings):
        for word_b, tokens_b in encodings[index + 1:]:
            if tokens_a == tokens_b:
                continue
            overlap = len(set(tokens_a) & set(tokens_b)) / max(len(set(tokens_a) | set(tokens_b)), 1)
            if overlap >= 0.75:
                problems["similar"].append(f"{word_a} 与 {word_b}（重合 {overlap:.0%}，易误唤醒）")
    return problems


def conflicts_block_save(problems: dict[str, list[str]]) -> bool:
    """重复、同音、无解音素必须阻止保存；相近词只提示。

    用 `.get()` 而不是下标：调用方可能只关心其中几类
    （例如只做跨身份查重时不传 `token`），缺键不该让保存流程崩掉。
    """
    return bool(
        (problems.get("duplicate") or [])
        or (problems.get("homophone") or [])
        or (problems.get("token") or [])
    )


def apply_keywords_atomic(
    phrases: list[str],
    path: str | Path | None = None,
    *,
    tokens_file: str | Path | None = None,
) -> tuple[Path, list[str]]:
    """先构建新词表，成功后再一起生效；失败保留上一份。

    步骤（任务卡 T08「保存时先构建新词表和路由，再一起生效，失败保留上一份」）：
    1. 校验冲突：重复/同音/无解音素直接拒绝；相近词只返回提示。
    2. 先把整份词表渲染成文本（这一步可能抛错，此时旧文件还没动）。
    3. 原子替换：写临时文件再 `os.replace`，写一半断电也不会留下半份词表。

    返回 `(路径, 风险提示列表)`。
    """
    problems = find_conflicts(list(phrases), known=load_tokens(tokens_file) if tokens_file else None)
    if conflicts_block_save(problems):
        reasons = problems["duplicate"] + problems["homophone"] + problems["token"]
        raise PhraseError("唤醒词冲突，未保存：" + "；".join(reasons))

    known = load_tokens(tokens_file) if tokens_file is not None else None
    lines = [build_keywords_line(phrase, known=known) for phrase in phrases if phrase.strip()]
    target = Path(path).expanduser() if path is not None else paths.data_dir() / "keywords.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    # 先渲染完整再落盘：上面任何一步抛错，旧文件原封不动。
    payload = "\n".join(lines) + "\n"
    temporary = target.with_suffix(".txt.tmp")
    try:
        temporary.write_text(payload, encoding="utf-8")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    _log.info("已原子写入 %d 条唤醒词到 %s", len(lines), target)
    return target, list(problems["similar"])


def write_keywords(
    phrases: list[str],
    path: str | Path | None = None,
    *,
    tokens_file: str | Path | None = None,
) -> Path:
    """生成 keywords.txt 并返回路径。

    `tokens_file` 给了就做 token 校验（推荐）；不给就跳过校验。

    **空列表是合法的**：`xmg wakeword remove` 删掉最后一条时就要写一个空文件
    （sherpa 读到空关键词文件只是不触发，不是错误）。早先在这里抛
    "没有可写入的唤醒词"，导致"删最后一条"这个最正常的操作反而失败。
    """
    known = None
    if tokens_file is not None:
        known = load_tokens(tokens_file)
    lines = [build_keywords_line(phrase, known=known) for phrase in phrases if phrase.strip()]
    target = Path(path).expanduser() if path is not None else paths.data_dir() / "keywords.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _log.info("已写入 %d 条唤醒词到 %s", len(lines), target)
    return target


def watch_hits(
    wake: Any,
    mic: Any,
    *,
    duration: float = 30.0,
    on_hit: Any = None,
    stop_event: threading.Event | None = None,
) -> list[tuple[float, str]]:
    """实时监听麦克风，收集命中；返回 [(相对秒数, 命中词)]。

    `wake`：有 `feed(chunk)` 返回命中词的对象（`audio.wake.WakeWord`）。
    `mic`：可迭代的音频块来源（`audio.input.AudioInput`）。
    抽成函数而不是塞进 CLI，是为了能单测（传替身即可）。
    """
    import time

    stop = stop_event or threading.Event()
    hits: list[tuple[float, str]] = []
    started = time.monotonic()
    try:
        for chunk in mic:
            if stop.is_set():
                break
            elapsed = time.monotonic() - started
            if elapsed >= duration:
                break
            word = wake.feed(chunk)
            if word:
                hits.append((elapsed, word))
                if on_hit is not None:
                    on_hit(elapsed, word)
    finally:
        closer = getattr(mic, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:  # noqa: BLE001 - 关设备失败不影响结果
                _log.debug("关闭麦克风失败")
    return hits
